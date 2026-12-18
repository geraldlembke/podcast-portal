import json
import re
import shutil
import threading
import unicodedata
from datetime import datetime, timezone, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request, Depends, Form, UploadFile, File, BackgroundTasks, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, Response, PlainTextResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, func
from sqlalchemy.orm import Session

from . import config, audio, feed, security, tracking
from .db import SessionLocal, init_db
from .models import (Organization, User, Membership, Podcast, Asset, Episode, AdInsertion, Setting, now)

BASE = Path(__file__).parent
TZ = ZoneInfo(config.TIMEZONE)
from contextlib import asynccontextmanager


@asynccontextmanager
async def lifespan(_app):
    _startup()
    yield


app = FastAPI(title="Podcast-Portal", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
templates = Jinja2Templates(directory=BASE / "templates")
ROLES = {"viewer": 1, "editor": 2, "owner": 3}
AUDIO_EXT = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".mp4"}


def _startup():
    init_db()
    # Folgen, die beim Neustart mitten in der Verarbeitung waren, als fehlerhaft markieren
    with SessionLocal() as db:
        for e in db.scalars(select(Episode).where(Episode.proc_status == "processing")):
            e.proc_status = "error"
            e.proc_message = "Die Verarbeitung wurde durch einen Neustart unterbrochen. Bitte neu berechnen."
        for e in db.scalars(select(Episode).where(Episode.transcript_status == "processing")):
            e.transcript_status = "error"
        db.commit()


# ---------------- Hilfen ----------------

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def to_berlin(dt: datetime | None, fmt="%d.%m.%Y %H:%M") -> str:
    if not dt:
        return ""
    return dt.replace(tzinfo=timezone.utc).astimezone(TZ).strftime(fmt)


def to_input(dt: datetime | None) -> str:
    return to_berlin(dt, "%Y-%m-%dT%H:%M")


def from_input(s: str) -> datetime | None:
    if not s:
        return None
    return datetime.strptime(s, "%Y-%m-%dT%H:%M").replace(tzinfo=TZ).astimezone(timezone.utc).replace(tzinfo=None)


def fmt_time(sec: float | None) -> str:
    s = int(round(sec or 0))
    return f"{s // 3600}:{(s % 3600) // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def parse_time(s: str) -> float | None:
    s = (s or "").strip().replace(",", ".")
    if not s:
        return None
    parts = s.split(":")
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return None
    t = 0.0
    for n in nums:
        t = t * 60 + n
    return t


def slugify(text: str) -> str:
    text = text.replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("Ä", "Ae").replace("Ö", "Oe") \
        .replace("Ü", "Ue").replace("ß", "ss")
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:80] or "folge"


def ep_state(e: Episode) -> str:
    if e.status == "scheduled" and e.publish_at and e.publish_at <= now():
        return "published"
    return e.status


templates.env.filters.update(berlin=to_berlin, tinput=to_input, mmss=fmt_time, md=feed.md_lite)
templates.env.globals.update(ep_state=ep_state, BASE_URL=config.BASE_URL, feed=feed, tracking=tracking)


def render(request: Request, name: str, status_code: int = 200, **ctx):
    ctx.setdefault("user", getattr(request.state, "user", None))
    ctx["msg"] = request.query_params.get("msg", "")
    ctx["err"] = request.query_params.get("err", "")
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


def go(url: str, msg: str = "", err: str = "") -> RedirectResponse:
    from urllib.parse import quote
    q = ""
    if msg:
        q = f"{'&' if '?' in url else '?'}msg={quote(msg)}"
    if err:
        q = f"{'&' if '?' in url else '?'}err={quote(err)}"
    return RedirectResponse(url + q, status_code=303)


@app.middleware("http")
async def guard(request: Request, call_next):
    if request.method == "POST" and not security.csrf_ok(request):
        return PlainTextResponse("Anfrage von fremder Seite abgelehnt.", status_code=403)
    return await call_next(request)


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    uid = security.read_cookie(request.cookies.get(security.COOKIE))
    user = db.get(User, uid) if uid else None
    if not user:
        raise security.NeedLogin()
    request.state.user = user
    return user


@app.exception_handler(security.NeedLogin)
async def need_login(request: Request, exc):
    with SessionLocal() as db:
        none = db.scalar(select(func.count()).select_from(User)) == 0
    return RedirectResponse("/setup" if none else "/login", status_code=303)


def user_orgs(db: Session, user: User) -> list[tuple[Organization, str]]:
    if user.is_admin:
        return [(o, "owner") for o in db.scalars(select(Organization).order_by(Organization.name))]
    return [(m.org, m.role) for m in db.scalars(select(Membership).where(Membership.user_id == user.id))]


def role_in(db: Session, user: User, org_id: int) -> str | None:
    if user.is_admin:
        return "owner"
    m = db.scalar(select(Membership).where(Membership.user_id == user.id, Membership.org_id == org_id))
    return m.role if m else None


def need_podcast(db: Session, user: User, pid: int, level: str = "viewer") -> Podcast:
    p = db.get(Podcast, pid)
    r = role_in(db, user, p.org_id) if p else None
    if not p or not r or ROLES[r] < ROLES[level]:
        raise HTTPException(404, "Podcast nicht gefunden")
    return p


def need_episode(db: Session, user: User, eid: int, level: str = "viewer") -> Episode:
    e = db.get(Episode, eid)
    if not e:
        raise HTTPException(404, "Folge nicht gefunden")
    need_podcast(db, user, e.podcast_id, level)
    return e


def get_setting(db: Session, key: str, default: str = "") -> str:
    s = db.get(Setting, key)
    return s.value if s else default


def set_setting(db: Session, key: str, value: str):
    s = db.get(Setting, key)
    if s:
        s.value = value
    else:
        db.add(Setting(key=key, value=value))
    db.commit()


def unique_slug(db: Session, model_col, base: str, extra=None) -> str:
    slug, i = base, 2
    while db.scalar(select(func.count()).select_from(model_col.class_).where(model_col == slug, *(extra or []))):
        slug = f"{base}-{i}"
        i += 1
    return slug


def save_upload(up: UploadFile, dest: Path, max_mb: int = config.MAX_UPLOAD_MB) -> int:
    size = 0
    with open(dest, "wb") as f:
        while chunk := up.file.read(1024 * 1024):
            size += len(chunk)
            if size > max_mb * 1024 * 1024:
                f.close()
                dest.unlink(missing_ok=True)
                raise HTTPException(413, f"Die Datei ist größer als {max_mb} MB.")
            f.write(chunk)
    return size


def save_cover(up: UploadFile, dest: Path):
    """Cover als JPEG speichern. Podcast-Verzeichnisse verlangen 1400 bis 3000 Pixel, quadratisch."""
    tmp = dest.with_suffix(".upload")
    save_upload(up, tmp, 10)
    try:
        import subprocess
        probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                "stream=width,height", "-of", "csv=p=0", str(tmp)], capture_output=True, text=True)
        w, h = (int(x) for x in probe.stdout.strip().split(",")[:2])
        if w != h or w < 1400 or w > 3000:
            raise ValueError(f"Das Bild ist {w}×{h} Pixel. Erlaubt sind quadratische Bilder von 1400×1400 bis 3000×3000.")
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(tmp), "-q:v", "2", "-frames:v", "1", str(dest)],
                       check=True)
    except (ValueError, IndexError) as ex:
        tmp.unlink(missing_ok=True)
        raise HTTPException(400, str(ex) if isinstance(ex, ValueError) and "Pixel" in str(ex) else "Das Bild ist nicht lesbar.")
    tmp.unlink(missing_ok=True)
    if dest.stat().st_size > 2 * 1024 * 1024:
        dest.unlink()
        raise HTTPException(400, "Das Cover ist größer als 2 MB.")


# ---------------- Anmeldung ----------------

@app.get("/setup", response_class=HTMLResponse)
def setup_form(request: Request, db: Session = Depends(get_db)):
    if db.scalar(select(func.count()).select_from(User)):
        return go("/login")
    return render(request, "setup.html")


@app.post("/setup")
def setup_do(email: str = Form(...), name: str = Form(""), password: str = Form(...), org_name: str = Form(...),
             db: Session = Depends(get_db)):
    if db.scalar(select(func.count()).select_from(User)):
        raise HTTPException(403)
    if len(password) < 10:
        return go("/setup", err="Das Passwort braucht mindestens 10 Zeichen.")
    u = User(email=email.strip().lower(), name=name.strip(), password_hash=security.hash_password(password), is_admin=True)
    o = Organization(name=org_name.strip())
    db.add_all([u, o])
    db.flush()
    db.add(Membership(user_id=u.id, org_id=o.id, role="owner"))
    db.commit()
    r = go("/")
    r.set_cookie(security.COOKIE, security.make_cookie(u.id), httponly=True, samesite="lax", max_age=security.MAX_AGE)
    return r


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    return render(request, "login.html")


@app.post("/login")
def login_do(email: str = Form(...), password: str = Form(...), db: Session = Depends(get_db)):
    u = db.scalar(select(User).where(User.email == email.strip().lower()))
    if not u or not security.check_password(password, u.password_hash):
        return go("/login", err="E-Mail oder Passwort stimmt nicht.")
    r = go("/")
    r.set_cookie(security.COOKIE, security.make_cookie(u.id), httponly=True, samesite="lax", max_age=security.MAX_AGE)
    return r


@app.post("/logout")
def logout():
    r = go("/login")
    r.delete_cookie(security.COOKIE)
    return r


# ---------------- Podcasts ----------------

@app.get("/", response_class=HTMLResponse)
def home(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    orgs = user_orgs(db, user)
    pods = []
    for o, role in orgs:
        pods += [(p, role) for p in db.scalars(select(Podcast).where(Podcast.org_id == o.id).order_by(Podcast.title))]
    return render(request, "podcasts.html", pods=pods, orgs=orgs)


@app.post("/podcasts/new")
def podcast_new(title: str = Form(...), org_id: int = Form(...), user: User = Depends(current_user),
                db: Session = Depends(get_db)):
    r = role_in(db, user, org_id)
    if not r or ROLES[r] < ROLES["editor"]:
        raise HTTPException(403)
    slug = unique_slug(db, Podcast.slug, slugify(title))
    p = Podcast(org_id=org_id, title=title.strip(), slug=slug, author=user.name or "", owner_email=user.email)
    db.add(p)
    db.commit()
    return go(f"/podcasts/{p.id}/allgemein", msg="Podcast angelegt. Bitte Angaben ergänzen.")


PODCAST_TABS = [("episoden", "Episoden"), ("allgemein", "Allgemein"), ("audio", "Audio"), ("import", "Import"),
                ("intro-outro", "Intro & Outro"), ("feeds", "Feeds"), ("web-player", "Web-Player"), ("team", "Team")]


def podcast_ctx(request, db, user, p, tab, **extra):
    role = role_in(db, user, p.org_id)
    return dict(podcast=p, tab=tab, tabs=PODCAST_TABS, can_edit=ROLES[role] >= ROLES["editor"],
                is_owner=role == "owner", **extra)


@app.get("/podcasts/{pid}", response_class=HTMLResponse)
def podcast_home(pid: int):
    return go(f"/podcasts/{pid}/episoden")


@app.get("/podcasts/{pid}/episoden", response_class=HTMLResponse)
def podcast_episodes(request: Request, pid: int, q: str = "", user: User = Depends(current_user),
                     db: Session = Depends(get_db)):
    p = need_podcast(db, user, pid)
    eps = [e for e in p.episodes if q.lower() in e.title.lower()] if q else list(p.episodes)
    return render(request, "podcast_episodes.html", **podcast_ctx(request, db, user, p, "episoden", episodes=eps, q=q))


@app.get("/podcasts/{pid}/{tab}", response_class=HTMLResponse)
def podcast_tab(request: Request, pid: int, tab: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if tab not in {t for t, _ in PODCAST_TABS} | {"analytics"}:
        raise HTTPException(404)
    p = need_podcast(db, user, pid)
    ctx = podcast_ctx(request, db, user, p, tab)
    if tab == "team":
        ctx["members"] = list(db.scalars(select(Membership).where(Membership.org_id == p.org_id)))
    if tab == "intro-outro":
        ctx["assets"] = {k: [a for a in p.assets if a.kind == k] for k in ("intro", "outro", "ad")}
    if tab == "import":
        from . import importer
        ctx["imp"] = importer.STATE.get(pid)
    if tab == "analytics":
        days = int(request.query_params.get("tage", "30"))
        ctx.update(stats=tracking.podcast_stats(db, p.id, days), days=days)
    return render(request, f"podcast_{tab.replace('-', '_')}.html", **ctx)


@app.post("/podcasts/{pid}/allgemein")
def podcast_save(pid: int, title: str = Form(...), subtitle: str = Form(""), description: str = Form(""),
                 author: str = Form(""), owner_email: str = Form(""), language: str = Form("de"),
                 category: str = Form(""), podcast_type: str = Form("episodic"), explicit: str = Form(""),
                 website: str = Form(""), copyright: str = Form(""), keywords: str = Form(""),
                 ai_style: str = Form(""),
                 cover: UploadFile | None = File(None), user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = need_podcast(db, user, pid, "editor")
    p.ai_style = ai_style.strip()
    p.title, p.subtitle, p.description = title.strip(), subtitle.strip(), description.strip()
    p.author, p.owner_email, p.language = author.strip(), owner_email.strip(), language.strip() or "de"
    p.category, p.podcast_type, p.explicit = category.strip(), podcast_type, bool(explicit)
    p.website, p.copyright, p.keywords = website.strip(), copyright.strip(), keywords.strip()
    if cover and cover.filename:
        dest = config.DATA_DIR / "covers" / f"{p.guid}.jpg"
        try:
            save_cover(cover, dest)
            p.cover_path = str(dest)
        except HTTPException as ex:
            db.commit()
            return go(f"/podcasts/{pid}/allgemein", err=ex.detail)
    db.commit()
    return go(f"/podcasts/{pid}/allgemein", msg="Gespeichert.")


@app.post("/podcasts/{pid}/import")
def podcast_import(pid: int, bg: BackgroundTasks, feed_url: str = Form(...), publish: str = Form(""),
                   user: User = Depends(current_user), db: Session = Depends(get_db)):
    from . import importer
    p = need_podcast(db, user, pid, "editor")
    url = feed_url.strip()
    if importer.STATE.get(pid, {}).get("status") == "running":
        return go(f"/podcasts/{pid}/import", err="Es läuft schon ein Import. Bitte warte, bis er fertig ist.")
    try:
        importer._check_host(url)
    except importer.ImportError_ as ex:
        return go(f"/podcasts/{pid}/import", err=str(ex))
    importer.start_state(p.id, url)
    bg.add_task(importer.run_import, p.id, url, bool(publish))
    return go(f"/podcasts/{pid}/import", msg="Der Import läuft. Diese Seite aktualisiert sich selbst.")


@app.post("/podcasts/{pid}/audio")
def podcast_audio_save(pid: int, normalize: str = Form(""), target_lufs: float = Form(-16.0),
                       bitrate_kbps: int = Form(128), user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = need_podcast(db, user, pid, "editor")
    p.normalize, p.target_lufs, p.bitrate_kbps = bool(normalize), max(-30.0, min(-10.0, target_lufs)), \
        bitrate_kbps if bitrate_kbps in (64, 96, 128, 160, 192) else 128
    db.commit()
    return go(f"/podcasts/{pid}/audio", msg="Gespeichert. Gilt für Folgen, die ab jetzt berechnet werden.")


@app.post("/podcasts/{pid}/assets")
def asset_upload(pid: int, kind: str = Form(...), name: str = Form(""), file: UploadFile = File(...),
                 user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = need_podcast(db, user, pid, "editor")
    ext = Path(file.filename or "").suffix.lower()
    if kind not in ("intro", "outro", "ad") or ext not in AUDIO_EXT:
        return go(f"/podcasts/{pid}/intro-outro", err="Bitte eine Audiodatei (mp3, wav, m4a …) hochladen.")
    a = Asset(podcast_id=p.id, kind=kind, name=name.strip() or Path(file.filename).stem, path="")
    db.add(a)
    db.flush()
    dest = config.DATA_DIR / "assets" / f"{p.id}_{a.id}{ext}"
    save_upload(file, dest, 100)
    try:
        a.duration = audio.probe_duration(dest)
    except audio.AudioError as ex:
        dest.unlink(missing_ok=True)
        db.rollback()
        return go(f"/podcasts/{pid}/intro-outro", err=str(ex))
    a.path = str(dest)
    db.commit()
    return go(f"/podcasts/{pid}/intro-outro", msg=f"„{a.name}“ hochgeladen.")


@app.post("/podcasts/{pid}/assets/{aid}/delete")
def asset_delete(pid: int, aid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = need_podcast(db, user, pid, "editor")
    a = db.get(Asset, aid)
    if a and a.podcast_id == p.id:
        if p.intro_asset_id == a.id:
            p.intro_asset_id = None
        if p.outro_asset_id == a.id:
            p.outro_asset_id = None
        Path(a.path).unlink(missing_ok=True)
        db.delete(a)
        db.commit()
    return go(f"/podcasts/{pid}/intro-outro", msg="Gelöscht.")


@app.post("/podcasts/{pid}/intro-outro")
def intro_outro_save(pid: int, intro_asset_id: str = Form(""), outro_asset_id: str = Form(""),
                     user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = need_podcast(db, user, pid, "editor")
    ids = {a.id for a in p.assets}
    p.intro_asset_id = int(intro_asset_id) if intro_asset_id.isdigit() and int(intro_asset_id) in ids else None
    p.outro_asset_id = int(outro_asset_id) if outro_asset_id.isdigit() and int(outro_asset_id) in ids else None
    db.commit()
    return go(f"/podcasts/{pid}/intro-outro", msg="Gespeichert. Gilt für Folgen, die ab jetzt berechnet werden.")


@app.post("/podcasts/{pid}/team/add")
def team_add(pid: int, email: str = Form(...), name: str = Form(""), password: str = Form(""), role: str = Form("editor"),
             user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = need_podcast(db, user, pid, "owner")
    if role not in ROLES:
        role = "editor"
    u = db.scalar(select(User).where(User.email == email.strip().lower()))
    if not u:
        if len(password) < 10:
            return go(f"/podcasts/{pid}/team", err="Neue Nutzer brauchen ein Passwort mit mindestens 10 Zeichen.")
        u = User(email=email.strip().lower(), name=name.strip(), password_hash=security.hash_password(password))
        db.add(u)
        db.flush()
    if not db.scalar(select(Membership).where(Membership.user_id == u.id, Membership.org_id == p.org_id)):
        db.add(Membership(user_id=u.id, org_id=p.org_id, role=role))
    db.commit()
    return go(f"/podcasts/{pid}/team", msg="Gespeichert.")


@app.post("/podcasts/{pid}/team/{mid}/remove")
def team_remove(pid: int, mid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = need_podcast(db, user, pid, "owner")
    m = db.get(Membership, mid)
    if m and m.org_id == p.org_id and m.user_id != user.id:
        db.delete(m)
        db.commit()
    return go(f"/podcasts/{pid}/team", msg="Entfernt.")


# ---------------- Folgen ----------------

EPISODE_TABS = [("medien", "Medien-Dateien"), ("allgemein", "Allgemein"), ("transkript", "Transkript"),
                ("kapitel", "Kapitelmarken"), ("feeds", "Feeds"), ("social", "Social"),
                ("audio-insertion", "Audio-Insertion"), ("seo", "SEO")]


def episode_ctx(db, user, e, tab, **extra):
    p = e.podcast
    role = role_in(db, user, p.org_id)
    s = tracking.episode_stats(db, e.id, 30)
    return dict(episode=e, podcast=p, tab=tab, tabs=EPISODE_TABS, can_edit=ROLES[role] >= ROLES["editor"],
                quick=s, **extra)


@app.post("/podcasts/{pid}/episoden/new")
def episode_new(pid: int, title: str = Form("Neue Folge"), user: User = Depends(current_user),
                db: Session = Depends(get_db)):
    p = need_podcast(db, user, pid, "editor")
    number = (db.scalar(select(func.max(Episode.number)).where(Episode.podcast_id == p.id)) or 0) + 1
    base = slugify(title)
    perma, i = base, 2
    while db.scalar(select(func.count()).select_from(Episode).where(Episode.podcast_id == p.id, Episode.permalink == perma)):
        perma, i = f"{base}-{i}", i + 1
    e = Episode(podcast_id=p.id, title=title.strip() or "Neue Folge", number=number, permalink=perma,
                authors=p.author, explicit=p.explicit)
    db.add(e)
    db.commit()
    return go(f"/episodes/{e.id}/medien", msg="Folge angelegt. Lade jetzt die Aufnahme hoch.")


@app.get("/episodes/{eid}", response_class=HTMLResponse)
def episode_home(eid: int):
    return go(f"/episodes/{eid}/allgemein")


@app.get("/episodes/{eid}/{tab}", response_class=HTMLResponse)
def episode_tab(request: Request, eid: int, tab: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if tab not in {t for t, _ in EPISODE_TABS} | {"analytics"}:
        raise HTTPException(404)
    e = need_episode(db, user, eid)
    ctx = episode_ctx(db, user, e, tab)
    if tab == "audio-insertion":
        ctx["ads"] = [a for a in e.podcast.assets if a.kind == "ad"]
        ctx["ins"] = {i.asset_id: i for i in e.insertions}
    if tab == "analytics":
        days = int(request.query_params.get("tage", "30"))
        ctx.update(stats=tracking.episode_stats(db, e.id, days), days=days)
    if tab == "kapitel":
        ctx["chapter_text"] = "\n".join(f"{fmt_time(c.get('start', 0))} {c.get('title', '')}" for c in e.chapter_list)
    return render(request, f"episode_{tab.replace('-', '_')}.html", **ctx)


@app.post("/episodes/{eid}/allgemein")
def episode_save(eid: int, title: str = Form(...), subtitle: str = Form(""), description: str = Form(""),
                 summary: str = Form(""), shownotes: str = Form(""), episode_type: str = Form("full"),
                 number: int = Form(1), season: str = Form(""), permalink: str = Form(""), tags: str = Form(""),
                 authors: str = Form(""), explicit: str = Form(""), cover: UploadFile | None = File(None),
                 user: User = Depends(current_user), db: Session = Depends(get_db)):
    e = need_episode(db, user, eid, "editor")
    e.title, e.subtitle, e.description = title.strip(), subtitle.strip(), description.strip()
    e.summary, e.shownotes = summary.strip(), shownotes.strip()
    e.episode_type = episode_type if episode_type in ("full", "trailer", "bonus") else "full"
    e.number, e.season = number, int(season) if season.strip().isdigit() else None
    e.tags, e.authors, e.explicit = tags.strip(), authors.strip(), bool(explicit)
    perma = slugify(permalink or title)
    if perma != e.permalink:
        clash = db.scalar(select(func.count()).select_from(Episode).where(
            Episode.podcast_id == e.podcast_id, Episode.permalink == perma, Episode.id != e.id))
        if clash:
            db.rollback()
            return go(f"/episodes/{eid}/allgemein", err="Dieser Permalink ist schon vergeben.")
        e.permalink = perma
    if cover and cover.filename:
        dest = config.DATA_DIR / "covers" / f"{e.guid}.jpg"
        try:
            save_cover(cover, dest)
            e.cover_path = str(dest)
        except HTTPException as ex:
            db.commit()
            return go(f"/episodes/{eid}/allgemein", err=ex.detail)
    db.commit()
    return go(f"/episodes/{eid}/allgemein", msg="Gespeichert.")


# ---- Medien und Verarbeitung ----

_proc_lock = threading.Semaphore(1)  # eine Berechnung gleichzeitig, schont den Server


def process_episode(eid: int):
    with _proc_lock, SessionLocal() as db:
        e = db.get(Episode, eid)
        if not e or not e.audio_orig:
            return
        p = e.podcast
        e.proc_status, e.proc_message = "processing", ""
        db.commit()
        work = config.DATA_DIR / "audio" / "parts" / e.guid
        try:
            if work.exists():
                shutil.rmtree(work)
            amap = {a.id: a for a in p.assets}
            intro = Path(amap[p.intro_asset_id].path) if p.intro_asset_id in amap else None
            outro = Path(amap[p.outro_asset_id].path) if p.outro_asset_id in amap else None
            pre = [Path(i.asset.path) for i in e.insertions if i.position == "pre"]
            post = [Path(i.asset.path) for i in e.insertions if i.position == "post"]
            mid = [(Path(i.asset.path), i.at_seconds or 0.0) for i in e.insertions if i.position == "mid"]
            out = config.DATA_DIR / "audio" / "final" / f"{e.guid}.mp3"
            tmp = out.with_suffix(".tmp.mp3")
            res = audio.build_episode(Path(e.audio_orig), tmp, work, intro=intro, outro=outro, pre=pre, mid=mid,
                                      post=post, normalize=p.normalize, target=p.target_lufs, bitrate=p.bitrate_kbps,
                                      title=e.title, artist=p.author or p.title)
            tmp.replace(out)
            e.audio_final, e.duration, e.final_bytes = str(out), res.duration, out.stat().st_size
            e.timeline = json.dumps([{"orig": q.orig_start, "final": q.final_start} for q in res.parts if q.kind == "main"])
            e.proc_status = "done"
            e.proc_message = f"Fertig: {fmt_time(res.duration)}, {e.final_bytes / 1e6:.1f} MB."
        except Exception as ex:  # Fehler sichtbar machen statt still zu scheitern
            e.proc_status, e.proc_message = "error", str(ex)[:1500]
        finally:
            shutil.rmtree(work, ignore_errors=True)
        db.commit()


@app.post("/episodes/{eid}/medien")
def episode_upload(eid: int, bg: BackgroundTasks, file: UploadFile = File(...), user: User = Depends(current_user),
                   db: Session = Depends(get_db)):
    e = need_episode(db, user, eid, "editor")
    ext = Path(file.filename or "").suffix.lower()
    if ext not in AUDIO_EXT:
        return go(f"/episodes/{eid}/medien", err="Bitte eine Audiodatei hochladen (mp3, wav, m4a, flac, ogg).")
    dest = config.DATA_DIR / "audio" / "orig" / f"{e.guid}{ext}"
    for old in dest.parent.glob(f"{e.guid}.*"):
        old.unlink()
    save_upload(file, dest)
    try:
        audio.probe_duration(dest)
    except audio.AudioError as ex:
        dest.unlink(missing_ok=True)
        return go(f"/episodes/{eid}/medien", err=str(ex))
    e.audio_orig = str(dest)
    e.proc_status = "processing"
    db.commit()
    bg.add_task(process_episode, e.id)
    return go(f"/episodes/{eid}/medien", msg="Hochgeladen. Die Folge wird berechnet.")


@app.post("/episodes/{eid}/rebuild")
def episode_rebuild(eid: int, bg: BackgroundTasks, back: str = Form("medien"), user: User = Depends(current_user),
                    db: Session = Depends(get_db)):
    e = need_episode(db, user, eid, "editor")
    if not e.audio_orig:
        return go(f"/episodes/{eid}/medien", err="Es gibt noch keine Aufnahme.")
    e.proc_status = "processing"
    db.commit()
    bg.add_task(process_episode, e.id)
    return go(f"/episodes/{eid}/{back}", msg="Die Folge wird neu berechnet.")


@app.post("/episodes/{eid}/audio-insertion")
async def insertion_save(request: Request, eid: int, bg: BackgroundTasks, user: User = Depends(current_user),
                         db: Session = Depends(get_db)):
    e = need_episode(db, user, eid, "editor")
    form = await request.form()
    for i in list(e.insertions):
        db.delete(i)
    db.flush()
    order = 0
    bad = ""
    for a in [a for a in e.podcast.assets if a.kind == "ad"]:
        if not form.get(f"use_{a.id}"):
            continue
        pos = form.get(f"pos_{a.id}", "pre")
        if pos not in ("pre", "mid", "post"):
            continue
        at = parse_time(form.get(f"at_{a.id}", ""))
        if pos == "mid":
            if at is None or at <= 0 or (e.duration and at >= e.duration):
                bad = f"Für „{a.name}“ fehlt eine gültige Zeit für die Mitte der Folge (zum Beispiel 12:30)."
                continue
        order += 1
        db.add(AdInsertion(episode_id=e.id, asset_id=a.id, position=pos, at_seconds=at if pos == "mid" else None,
                           position_order=order))
    db.commit()
    if bad:
        return go(f"/episodes/{eid}/audio-insertion", err=bad)
    if form.get("rebuild") and e.audio_orig:
        e.proc_status = "processing"
        db.commit()
        bg.add_task(process_episode, e.id)
        return go(f"/episodes/{eid}/audio-insertion", msg="Gespeichert. Die Folge wird mit den Spots neu berechnet.")
    return go(f"/episodes/{eid}/audio-insertion", msg="Gespeichert. Noch nicht eingebaut: „Neu berechnen“ drücken.")


# ---- Veröffentlichen ----

@app.post("/episodes/{eid}/publish")
def episode_publish(eid: int, mode: str = Form("now"), publish_at: str = Form(""), user: User = Depends(current_user),
                    db: Session = Depends(get_db)):
    e = need_episode(db, user, eid, "editor")
    if e.proc_status != "done" or not e.audio_final:
        return go(f"/episodes/{eid}/medien", err="Die Folge kann erst veröffentlicht werden, wenn die Audiodatei fertig berechnet ist.")
    if not e.title.strip():
        return go(f"/episodes/{eid}/allgemein", err="Es fehlt ein Titel.")
    if mode == "schedule":
        t = from_input(publish_at)
        if not t:
            return go(f"/episodes/{eid}/allgemein", err="Bitte Datum und Uhrzeit angeben.")
        e.publish_at, e.status = t, "scheduled"
    else:
        e.publish_at, e.status = now(), "published"
    db.commit()
    return go(f"/episodes/{eid}/allgemein", msg="Veröffentlicht." if mode != "schedule" else "Geplant.")


@app.post("/episodes/{eid}/withdraw")
def episode_withdraw(eid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    e = need_episode(db, user, eid, "editor")
    e.status, e.publish_at = "draft", None
    db.commit()
    return go(f"/episodes/{eid}/allgemein", msg="Zurückgezogen. Die Folge ist nicht mehr im Feed.")


@app.post("/episodes/{eid}/delete")
def episode_delete(eid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    e = need_episode(db, user, eid, "owner")
    pid = e.podcast_id
    for f in (e.audio_orig, e.audio_final, e.cover_path):
        if f:
            Path(f).unlink(missing_ok=True)
    db.delete(e)
    db.commit()
    return go(f"/podcasts/{pid}/episoden", msg="Folge gelöscht.")


# ---- Kapitel, Transkript (von Hand), Social, SEO ----

@app.post("/episodes/{eid}/kapitel")
def chapters_save(eid: int, chapters: str = Form(""), user: User = Depends(current_user), db: Session = Depends(get_db)):
    e = need_episode(db, user, eid, "editor")
    out = []
    for line in chapters.splitlines():
        m = re.match(r"\s*([\d:.,]+)\s+(.+)", line)
        if m and (t := parse_time(m.group(1))) is not None:
            out.append({"start": t, "title": m.group(2).strip()})
    e.chapters = json.dumps(sorted(out, key=lambda c: c["start"]), ensure_ascii=False)
    db.commit()
    return go(f"/episodes/{eid}/kapitel", msg=f"{len(out)} Kapitel gespeichert. Die Zeiten beziehen sich auf die Originalaufnahme und werden bei Spots automatisch verschoben.")


@app.post("/episodes/{eid}/transkript")
def transcript_save(eid: int, text: str = Form(""), user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Von Hand bearbeiteter Text. Zeilen im Format „0:12 Satz“ behalten ihre Zeit, andere werden gleichmäßig verteilt."""
    e = need_episode(db, user, eid, "editor")
    old = e.segments
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    segs = []
    for i, l in enumerate(lines):
        m = re.match(r"\[?(\d+:\d{2}(?::\d{2})?)\]?\s+(.*)", l)
        if m:
            segs.append({"start": parse_time(m.group(1)), "text": m.group(2)})
        else:
            start = old[i]["start"] if i < len(old) else (segs[-1]["start"] + 4 if segs else 0)
            segs.append({"start": start, "text": l})
    for i, s in enumerate(segs):
        s["end"] = segs[i + 1]["start"] if i + 1 < len(segs) else s["start"] + 4
    e.transcript_segments = json.dumps(segs, ensure_ascii=False)
    e.transcript_status = "done" if segs else "none"
    db.commit()
    return go(f"/episodes/{eid}/transkript", msg="Transkript gespeichert.")


@app.post("/episodes/{eid}/social")
def social_save(eid: int, social_text: str = Form(""), user: User = Depends(current_user), db: Session = Depends(get_db)):
    e = need_episode(db, user, eid, "editor")
    e.social_text = social_text.strip()
    db.commit()
    return go(f"/episodes/{eid}/social", msg="Gespeichert.")


@app.post("/episodes/{eid}/seo")
def seo_save(eid: int, seo_title: str = Form(""), seo_description: str = Form(""), user: User = Depends(current_user),
             db: Session = Depends(get_db)):
    e = need_episode(db, user, eid, "editor")
    e.seo_title, e.seo_description = seo_title.strip(), seo_description.strip()
    db.commit()
    return go(f"/episodes/{eid}/seo", msg="Gespeichert.")


# ---- Statistik: Import aus Spotify / Apple ----

@app.post("/episodes/{eid}/stats/import")
def stats_import(eid: int, source: str = Form(...), file: UploadFile | None = File(None), day: str = Form(""),
                 plays: str = Form(""), user: User = Depends(current_user), db: Session = Depends(get_db)):
    e = need_episode(db, user, eid, "editor")
    if source not in ("spotify", "apple", "amazon", "other"):
        raise HTTPException(400)
    try:
        if file and file.filename:
            vals = tracking.parse_stats_csv(file.file.read().decode("utf-8", errors="replace"))
        elif day and plays.strip().isdigit():
            vals = [(datetime.strptime(day, "%Y-%m-%d").date(), int(plays))]
        else:
            return go(f"/episodes/{eid}/analytics", err="Bitte eine Datei auswählen oder Tag und Zahl eintragen.")
    except ValueError as ex:
        return go(f"/episodes/{eid}/analytics", err=str(ex))
    if not vals:
        return go(f"/episodes/{eid}/analytics", err="In der Datei wurden keine Zeilen mit Datum und Zahl gefunden.")
    n = tracking.save_external(db, e.id, source, vals)
    return go(f"/episodes/{eid}/analytics", msg=f"{n} Tageswerte übernommen.")


# ---------------- Öffentlich: Feed, Medien, Seiten ----------------

def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "")


def public_podcast(db: Session, slug: str) -> Podcast:
    p = db.scalar(select(Podcast).where(Podcast.slug == slug))
    if not p:
        raise HTTPException(404)
    return p


def public_episode(db: Session, p: Podcast, perma: str) -> Episode:
    e = next((x for x in feed.published_episodes(p) if x.permalink == perma), None)
    if not e:
        raise HTTPException(404)
    return e


@app.get("/feed/{slug}.xml")
def public_feed(request: Request, slug: str, db: Session = Depends(get_db)):
    p = public_podcast(db, slug)
    tracking.record(db, podcast_id=p.id, episode_id=None, kind="feed", ip=client_ip(request),
                    ua=request.headers.get("user-agent", ""))
    return Response(feed.build_feed(p), media_type="application/rss+xml; charset=utf-8")


@app.api_route("/media/{slug}/{guid}.mp3", methods=["GET", "HEAD"])
def public_media(request: Request, slug: str, guid: str, db: Session = Depends(get_db)):
    p = public_podcast(db, slug)
    e = db.scalar(select(Episode).where(Episode.guid == guid, Episode.podcast_id == p.id))
    if not e or not e.audio_final or e not in feed.published_episodes(p) or not Path(e.audio_final).exists():
        raise HTTPException(404)
    if request.method == "GET":
        tracking.record(db, podcast_id=p.id, episode_id=e.id, kind="audio", ip=client_ip(request),
                        ua=request.headers.get("user-agent", ""), range_header=request.headers.get("range"))
    return FileResponse(e.audio_final, media_type="audio/mpeg", filename=f"{e.permalink}.mp3",
                        content_disposition_type="inline")


@app.get("/cover/{slug}.jpg")
def public_cover(slug: str, db: Session = Depends(get_db)):
    p = public_podcast(db, slug)
    if not p.cover_path or not Path(p.cover_path).exists():
        raise HTTPException(404)
    return FileResponse(p.cover_path, media_type="image/jpeg")


@app.get("/cover/{slug}/{guid}.jpg")
def public_ep_cover(slug: str, guid: str, db: Session = Depends(get_db)):
    p = public_podcast(db, slug)
    e = db.scalar(select(Episode).where(Episode.guid == guid, Episode.podcast_id == p.id))
    if not e or not e.cover_path or not Path(e.cover_path).exists():
        raise HTTPException(404)
    return FileResponse(e.cover_path, media_type="image/jpeg")


@app.get("/p/{slug}", response_class=HTMLResponse)
def public_page(request: Request, slug: str, db: Session = Depends(get_db)):
    p = public_podcast(db, slug)
    return render(request, "public_podcast.html", podcast=p, episodes=feed.published_episodes(p))


@app.get("/p/{slug}/{perma}", response_class=HTMLResponse)
def public_episode_page(request: Request, slug: str, perma: str, db: Session = Depends(get_db)):
    p = public_podcast(db, slug)
    return render(request, "public_episode.html", podcast=p, episode=public_episode(db, p, perma))


@app.get("/p/{slug}/{perma}/transcript.vtt")
def public_vtt(slug: str, perma: str, db: Session = Depends(get_db)):
    p = public_podcast(db, slug)
    return Response(feed.transcript_vtt(public_episode(db, p, perma).segments), media_type="text/vtt; charset=utf-8")


@app.get("/p/{slug}/{perma}/transcript.srt")
def public_srt(slug: str, perma: str, db: Session = Depends(get_db)):
    p = public_podcast(db, slug)
    return Response(feed.transcript_srt(public_episode(db, p, perma).segments), media_type="application/x-subrip; charset=utf-8")


@app.get("/p/{slug}/{perma}/chapters.json")
def public_chapters(slug: str, perma: str, db: Session = Depends(get_db)):
    p = public_podcast(db, slug)
    e = public_episode(db, p, perma)
    tl = json.loads(e.timeline or "[]")

    def mapper(t: float) -> float:
        best = None
        for part in tl:
            if part["orig"] is not None and part["orig"] <= t + 1e-6:
                best = part
        return best["final"] + (t - best["orig"]) if best else t
    return JSONResponse(feed.chapters_json(e, mapper), media_type="application/json+chapters")


@app.get("/healthz")
def healthz():
    return {"ok": True}


# ---------------- Vorhören, Export, KI, Transkription, Einstellungen ----------------

@app.get("/preview/episode/{eid}.mp3")
def preview_episode(eid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    e = need_episode(db, user, eid)
    if not e.audio_final or not Path(e.audio_final).exists():
        raise HTTPException(404)
    return FileResponse(e.audio_final, media_type="audio/mpeg")


@app.get("/assets/{aid}/preview")
def preview_asset(aid: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    a = db.get(Asset, aid)
    if not a:
        raise HTTPException(404)
    need_podcast(db, user, a.podcast_id)
    return FileResponse(a.path)


@app.get("/episodes/{eid}/export/{fmt}")
def transcript_export(eid: int, fmt: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    e = need_episode(db, user, eid)
    if fmt == "txt":
        return Response(e.transcript_text, media_type="text/plain; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{e.permalink}.txt"'})
    if fmt in ("srt", "vtt"):
        body = feed.transcript_srt(e.segments) if fmt == "srt" else feed.transcript_vtt(e.segments)
        return Response(body, media_type="text/plain; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="{e.permalink}.{fmt}"'})
    raise HTTPException(404)


@app.post("/episodes/{eid}/transkript/erstellen")
def transcript_start(eid: int, bg: BackgroundTasks, user: User = Depends(current_user), db: Session = Depends(get_db)):
    from . import transcribe
    e = need_episode(db, user, eid, "editor")
    if not e.audio_orig:
        return go(f"/episodes/{eid}/transkript", err="Lade zuerst die Aufnahme hoch.")
    e.transcript_status = "processing"
    db.commit()
    bg.add_task(transcribe.run_for_episode, e.id)
    return go(f"/episodes/{eid}/transkript", msg="Das Transkript wird erstellt.")


@app.post("/episodes/{eid}/ki", response_class=HTMLResponse)
def ai_suggest(request: Request, eid: int, what: str = Form(...), user: User = Depends(current_user),
               db: Session = Depends(get_db)):
    from . import ai
    e = need_episode(db, user, eid, "editor")
    p = e.podcast
    tab = {"kapitel": "kapitel", "social": "social"}.get(what, "allgemein")
    try:
        text = ai.generate(get_setting(db, "anthropic_api_key"), get_setting(db, "ai_model", ai.DEFAULT_MODEL), what,
                           podcast_title=p.title, podcast_desc=p.description, style=p.ai_style,
                           episode_title=e.title, segments=e.segments)
    except ai.AIError as ex:
        return go(f"/episodes/{eid}/{tab}", err=str(ex))
    ctx = episode_ctx(db, user, e, tab)
    if what == "kapitel":
        ctx["draft_chapters"] = text
    elif what == "social":
        ctx["draft_social"] = text
    else:
        ctx["draft"] = {what: text}
    return templates.TemplateResponse(request, f"episode_{tab}.html", {
        **ctx, "user": user, "msg": "Vorschlag erzeugt. Bitte prüfen und danach speichern.", "err": ""})


@app.get("/einstellungen", response_class=HTMLResponse)
def settings_page(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    key = get_setting(db, "anthropic_api_key")
    return render(request, "settings.html", key_hint=("…" + key[-4:]) if key else "", model=get_setting(db, "ai_model", "claude-sonnet-5-5"),
                  whisper=__import__("os").environ.get("WHISPER_MODEL", "medium"))


@app.post("/einstellungen")
def settings_save(api_key: str = Form(""), model: str = Form(""), user: User = Depends(current_user),
                  db: Session = Depends(get_db)):
    if not user.is_admin:
        raise HTTPException(403)
    if api_key.strip():
        set_setting(db, "anthropic_api_key", api_key.strip())
    if model.strip():
        set_setting(db, "ai_model", model.strip())
    return go("/einstellungen", msg="Gespeichert.")


@app.post("/einstellungen/schluessel-testen")
def settings_key_test(user: User = Depends(current_user), db: Session = Depends(get_db)):
    from . import ai
    if not user.is_admin:
        raise HTTPException(403)
    try:
        text = ai.check_key(get_setting(db, "anthropic_api_key"), get_setting(db, "ai_model", "claude-sonnet-5-5"))
    except ai.AIError as ex:
        return go("/einstellungen", err=str(ex))
    return go("/einstellungen", msg=text)


@app.post("/einstellungen/schluessel-loeschen")
def settings_key_delete(user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not user.is_admin:
        raise HTTPException(403)
    set_setting(db, "anthropic_api_key", "")
    return go("/einstellungen", msg="Schlüssel entfernt.")
