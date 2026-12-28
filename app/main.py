import mimetypes
from urllib.parse import quote
mimetypes.add_type("image/webp", ".webp")  # schlanke Container kennen den Dateityp nicht
import json
import re
import shutil
import threading
import unicodedata
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request, Depends, Form, UploadFile, File, BackgroundTasks, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse, Response, PlainTextResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, func
from sqlalchemy.orm import Session

from . import legal, config, audio, audioshare, feed, security, tracking, seo, hubs, webstats, chat as chatmod
from . import op3 as op3_api
from .db import SessionLocal, init_db
from . import autoad
from . import keynotes
from .models import (Organization, User, Membership, Podcast, Asset, Episode, AdInsertion, Setting, AudioJob, EpisodeRating, EpisodeComment, now)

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
templates.env.filters["fullname"] = feed.full_name


def _verlinke_namen(text: str):
    """Setzt im (maskierten) Text Kompetenz-Radar als Link zu kompetenz-radar.de und Podcastthemen als Link zur Seite Themen."""
    from markupsafe import Markup, escape
    out = str(escape(text)).replace("Kompetenz-Radar", '<a href="https://kompetenz-radar.de" rel="noopener">Kompetenz-Radar</a>')
    return Markup(out.replace("Podcastthemen", '<a href="/themen">Podcastthemen</a>'))


templates.env.filters["verlinke"] = _verlinke_namen
templates.env.globals["topic_color"] = hubs.color
templates.env.globals["pod_color"] = hubs.pod_color
templates.env.globals["keynotes_all"] = keynotes.KEYNOTES
templates.env.globals["keynote_hub"] = keynotes.KEYNOTE_HUB
# Versionsanhang, damit Browser nach einem Update die neuen Stile und Skripte laden
templates.env.globals["asset_v"] = str(int(max((BASE / "static" / f).stat().st_mtime for f in ("style.css", "track.js", "chat.js"))))


def _is_new(dt) -> bool:
    """Folge der letzten 60 Tage: bekommt das Abzeichen Neu."""
    if not dt:
        return False
    d = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return timedelta(0) <= datetime.now(timezone.utc) - d <= timedelta(days=60)


templates.env.globals["is_new"] = _is_new
ROLES = {"viewer": 1, "editor": 2, "owner": 3}
AUDIO_EXT = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".mp4"}


def _startup():
    init_db()
    from . import autopilot
    autopilot.start()
    from . import berichte
    berichte.start()
    # Podcast-Bestellungen, die ein Neustart beim Vorbereiten unterbrochen hat: frische neu anstoßen, ältere als gescheitert markieren
    with SessionLocal() as db:
        fresh = []
        for j in db.scalars(select(AudioJob).where(AudioJob.status == "planning")):
            if j.created > now() - timedelta(hours=1):
                fresh.append(j.id)
            else:
                j.status, j.error = "failed", "Durch einen Neustart unterbrochen."
        db.commit()
    for jid in fresh:
        threading.Thread(target=_audio_prepare, args=(jid,), daemon=True).start()
    # Folgen, die beim Neustart mitten in der Verarbeitung waren, als fehlerhaft markieren
    with SessionLocal() as db:
        for e in db.scalars(select(Episode).where(Episode.proc_status == "processing")):
            e.proc_status = "error"
            e.proc_message = "Die Verarbeitung wurde durch einen Neustart unterbrochen. Bitte neu berechnen."
        for e in db.scalars(select(Episode).where(Episode.transcript_status == "processing")):
            e.transcript_status = "error"
        db.commit()
        # Einmalig (20.12.2026): neuer Text auf der Über-Seite auch dort, wo der alte Standardtext in den Einstellungen gespeichert ist
        if not db.get(Setting, "about_text_v1"):
            s = db.get(Setting, "site_about")
            if s and s.value:
                alt = ("Das Podcast-Studio ist die Website mit den Podcasts von Prof. Dr. Gerald Lembke. Er ist Professor an der DHBW Mannheim, "
                       "leitet das Steinbeis Transferzentrum Digitale Medien und Kommunikation in Weinheim und arbeitet seit über 35 Jahren mit digitalen Medien.")
                neu = DEFAULT_ABOUT.split("\n", 2)[1]
                s.value = s.value.replace(alt, neu).replace("Welche Themen gibt es?\nDie Podcasts behandeln ", "Welche Themen gibt es?\nDie Podcastthemen behandeln ")
            db.add(Setting(key="about_text_v1", value="1"))
            db.commit()
        if not db.get(Setting, "about_text_v2"):   # wie v1, aber mit Windows-Zeilenumbrüchen aus dem Eingabefeld
            s = db.get(Setting, "site_about")
            if s and s.value:
                s.value = re.sub(r"(Welche Themen gibt es\?\r?\n)Die Podcasts behandeln ", r"\1Die Podcastthemen behandeln ", s.value)
            db.add(Setting(key="about_text_v2", value="1"))
            db.commit()
        # Einmalig: Standard-Organisationen anlegen (nur wenn schon ein Konto existiert)
        if db.scalar(select(func.count()).select_from(User)) and not db.get(Setting, "seed_orgs_v1"):
            have = {o.name.lower() for o in db.scalars(select(Organization))}
            admin = db.scalar(select(User).where(User.is_admin.is_(True)).order_by(User.id))
            for name in ("DHBW", "Kompetenz-Radar", "Privat", "MMK-Medienprojekte"):
                if name.lower() not in have:
                    o = Organization(name=name)
                    db.add(o)
                    db.flush()
                    if admin:
                        db.add(Membership(user_id=admin.id, org_id=o.id, role="owner"))
            db.add(Setting(key="seed_orgs_v1", value="1"))
            db.commit()
        if db.get(Setting, "seed_orgs_v1") and not db.get(Setting, "seed_orgs_v2"):
            for o in db.scalars(select(Organization).where(func.lower(Organization.name) == "privat")):
                if not db.get(Setting, f"org_{o.id}_visible"):
                    db.add(Setting(key=f"org_{o.id}_visible", value="0"))
            db.add(Setting(key="seed_orgs_v2", value="1"))
            db.commit()
    try:
        autoad.seed()
        autoad.seed_profcast()
        autoad.reset_once()
    except Exception as ex:  # die Einrichtung darf den Start nicht verhindern
        print("Einrichtung Werbung nach dem Jingle:", ex, flush=True)
    autoad.start(process_episode)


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


def _bot_protokoll(request: Request, status: int, typ: str) -> None:
    """Hält fest, was Suchmaschinen und KI-Dienste abrufen (ohne IP-Adresse)."""
    path = request.url.path
    if request.method != "GET" or path.startswith(seo.ADMIN_PREFIXES):
        return
    name = webstats.bot_name(request.headers.get("user-agent", ""))
    if not name:
        return
    seite = status == 200 and path != "/robots.txt" and typ.startswith(("text/html", "text/markdown", "text/plain", "text/vtt"))
    if not seite and status < 400:
        return
    try:
        with SessionLocal() as bdb:
            webstats.record_bot(bdb, path, name, status)
    except Exception:
        pass


def _alte_adresse(path: str) -> str | None:
    """Neue Adresse einer umbenannten Folge, sonst None."""
    teile = path.split("/")  # ["", "p", podcast, folge, ...]
    if len(teile) < 4:
        return None
    with SessionLocal() as db:
        p = db.scalar(select(Podcast).where(Podcast.slug == teile[2]))
        if not p:
            return None
        s = db.get(Setting, f"alt:{p.id}:{teile[3]}"[:100])
        e = db.get(Episode, int(s.value)) if s and s.value.isdigit() else None
        if not e or e.podcast_id != p.id or e.permalink == teile[3]:
            return None
        teile[3] = e.permalink
        return "/".join(teile)


@app.middleware("http")
async def guard(request: Request, call_next):
    if request.method == "POST" and not security.csrf_ok(request):
        return PlainTextResponse("Anfrage von fremder Seite abgelehnt.", status_code=403)
    try:
        resp = await call_next(request)
    except Exception:
        _bot_protokoll(request, 500, "")
        raise
    if resp.status_code == 404 and request.method in ("GET", "HEAD") and request.url.path.startswith("/p/"):
        neu = _alte_adresse(request.url.path)
        if neu:
            q = f"?{request.url.query}" if request.url.query else ""
            resp = RedirectResponse(neu + q, status_code=301)
    if request.url.path.startswith(seo.ADMIN_PREFIXES):
        resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    else:
        _bot_protokoll(request, resp.status_code, resp.headers.get("content-type", ""))
    return resp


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
def home(request: Request, db: Session = Depends(get_db)):
    uid = security.read_cookie(request.cookies.get(security.COOKIE))
    user = db.get(User, uid) if uid else None
    if not user:
        if not db.scalar(select(func.count()).select_from(User)):
            return go("/setup")
        return public_index(request, db)
    request.state.user = user
    orgs = user_orgs(db, user)
    pods = []
    for o, role in orgs:
        pods += [(p, role) for p in db.scalars(select(Podcast).where(Podcast.org_id == o.id).order_by(Podcast.title))]
    r = render(request, "podcasts.html", pods=pods, orgs=orgs)
    r.headers["X-Robots-Tag"] = "noindex, nofollow"
    return r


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


PODCAST_TABS = [("episoden", "Episoden"), ("allgemein", "Allgemein"), ("audio", "Audio"), ("import", "Import"), ("umzug", "Umzug"),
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


@app.get("/analytics", response_class=HTMLResponse)
def analytics_overview(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    days = int(request.query_params.get("tage", "30"))
    pods = []
    for o, role in user_orgs(db, user):
        pods += list(db.scalars(select(Podcast).where(Podcast.org_id == o.id).order_by(Podcast.title)))
    ids = [e for (e,) in db.execute(select(Episode.id).where(Episode.podcast_id.in_([p.id for p in pods])))] if pods else []
    rows = [{"podcast": p, **{k: v for k, v in tracking.podcast_stats(db, p.id, days).items()
                              if k in ("downloads", "platform_total", "all_time", "feed_visitors")}} for p in pods]
    return render(request, "analytics_overview.html", stats=tracking._stats(db, ids, days), days=days, rows=rows)


@app.post("/api/ev")
async def api_event(request: Request, db: Session = Depends(get_db)):
    """Ereignisse aus dem Browser (Aufruf, Wiedergabe, Klick). Kein Cookie, keine IP-Speicherung; DNT und GPC werden beachtet."""
    if request.headers.get("dnt") == "1" or request.headers.get("sec-gpc") == "1":
        return Response(status_code=204)
    if is_own_visit(request, db):  # eigene Besuche (angemeldet oder eigene IP) zählen nicht
        return Response(status_code=204)
    try:
        body = json.loads((await request.body())[:2000] or b"{}")
        if isinstance(body, dict):
            webstats.ingest(db, body, client_ip(request), request.headers.get("user-agent", ""), request.url.hostname or "")
    except Exception:
        pass
    return Response(status_code=204)


@app.get("/analytics/portal", response_class=HTMLResponse)
def analytics_portal(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    days = int(request.query_params.get("tage", "30"))
    days = days if days in (7, 30, 90, 365) else 30
    s = webstats.portal_stats(db, days)
    qs = {q["id"]: q for q in hubs.questions(live_podcasts(db))}
    topq = []
    for qid, c in s["qcount"].items():
        q = qs.get(qid)
        if q:
            topq.append({"q": q["q"], "podcast": q["podcast"].title, "opened": c["frage-auf"], "listen": c["frage-folge"],
                         "probe": c["frage-probe"], "order": c["frage-bestellen"], "share": c["frage-teilen"], "sum": sum(c.values())})
    topq.sort(key=lambda x: -x["sum"])
    return render(request, "analytics_portal.html", s=s, days=days, topq=topq[:15], first=s["first"])


@app.get("/analytics/bericht", response_class=HTMLResponse)
def bericht_vorschau(art: str = "vier", user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Vorschau der E-Mail-Berichte im Browser (ohne Versand)."""
    if not user.is_admin:
        raise HTTPException(403)
    from . import berichte
    heute = datetime.now(berichte.BERLIN).date()
    if art == "monat":
        return HTMLResponse(berichte.bericht_monat(db, (heute.replace(day=28) + timedelta(days=4)).replace(day=1))[1])
    return HTMLResponse(berichte.bericht_vier(db, heute + timedelta(days=1))[1])


@app.get("/analytics/portal.csv")
def analytics_portal_csv(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    import csv, io
    days = int(request.query_params.get("tage", "30"))
    s = webstats.portal_stats(db, days if days in (7, 30, 90, 365) else 30)
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["Folge", "Podcast", "Seitenaufrufe", "Web-Starts", "Stunden gehört", "Downloads (IAB)", "Plattform-Wiedergaben"])
    for e in sorted(s["top_eps"] + s["weak_eps"], key=lambda x: -x["score"]):
        w.writerow([e["title"], e["podcast"], e["views"], e["plays"], str(e["hours"]).replace(".", ","), e["downloads"], e["platform"]])
    return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": "attachment; filename=portal-auswertung.csv"})


@app.get("/podcasts/{pid}/{tab}", response_class=HTMLResponse)
def podcast_tab(request: Request, pid: int, tab: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if tab not in {t for t, _ in PODCAST_TABS} | {"analytics"}:
        raise HTTPException(404)
    p = need_podcast(db, user, pid)
    ctx = podcast_ctx(request, db, user, p, tab)
    if tab == "allgemein":
        ctx["orgs"] = [o for o, r in user_orgs(db, user) if ROLES[r] >= ROLES["editor"] or o.id == p.org_id]
    if tab == "team":
        ctx["members"] = list(db.scalars(select(Membership).where(Membership.org_id == p.org_id)))
    if tab == "intro-outro":
        ctx["assets"] = {k: [a for a in p.assets if a.kind == k] for k in ("intro", "outro", "ad", "vorspann")}
    if tab == "import":
        from . import importer
        ctx["imp"] = importer.STATE.get(pid)
    if tab == "umzug":
        ctx.update(old_feed=get_setting(db, f"pod_{p.id}_old_feed"), moved=get_setting(db, f"pod_{p.id}_moved") == "1",
                   new_feed=f"{config.BASE_URL}/feed/{p.slug}.xml", checks=None)
    if tab == "analytics":
        days = int(request.query_params.get("tage", "30"))
        ctx.update(stats=tracking.podcast_stats(db, p.id, days), days=days,
                   op3=get_setting(db, f"pod_{p.id}_op3") == "1")
        token = get_setting(db, "op3_token")
        ctx["has_op3_token"] = bool(token)
        if ctx["op3"] and token:
            since = ctx["stats"]["days"][0]
            data = op3_api.downloads(token, p.guid, since)
            if data.get("first"):
                # Fairer Vergleich: die eigene Zahl ab dem Tag, ab dem OP3 Daten hat
                ab = data["first"].date()
                data = {**data, "own_since": sum(n for d, n in zip(ctx["stats"]["days"], ctx["stats"]["series"]) if d >= ab)}
            ctx["op3data"] = data
    return render(request, f"podcast_{tab.replace('-', '_')}.html", **ctx)


@app.post("/podcasts/{pid}/umzug", response_class=HTMLResponse)
def podcast_move(request: Request, pid: int, old_feed: str = Form(""), moved: str = Form(""), action: str = Form("speichern"),
                 user: User = Depends(current_user), db: Session = Depends(get_db)):
    from . import migration
    p = need_podcast(db, user, pid, "editor")
    set_setting(db, f"pod_{pid}_old_feed", old_feed.strip())
    set_setting(db, f"pod_{pid}_moved", "1" if moved else "0")
    new_feed = f"{config.BASE_URL}/feed/{p.slug}.xml"
    checks = None
    if action == "pruefen":
        rows, guids = migration.own_feed_checks(p, feed.published_episodes(p))
        if guids or not rows or rows[-1]["status"] != "fail":
            rows += migration.old_feed_checks(old_feed.strip(), new_feed, guids)
        checks = rows
    ctx = podcast_ctx(request, db, user, p, "umzug", old_feed=old_feed.strip(), moved=bool(moved), new_feed=new_feed, checks=checks)
    return render(request, "podcast_umzug.html", saved=checks is None, **ctx)


@app.post("/podcasts/{pid}/allgemein")
def podcast_save(pid: int, title: str = Form(...), subtitle: str = Form(""), description: str = Form(""),
                 author: str = Form(""), owner_email: str = Form(""), language: str = Form("de"),
                 category: str = Form(""), podcast_type: str = Form("episodic"), explicit: str = Form(""),
                 website: str = Form(""), copyright: str = Form(""), keywords: str = Form(""),
                 apple_url: str = Form(""), spotify_url: str = Form(""), deezer_url: str = Form(""), amazon_url: str = Form(""),
                 ai_style: str = Form(""), org_id: int | None = Form(None),
                 cover: UploadFile | None = File(None), user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = need_podcast(db, user, pid, "editor")
    if org_id and org_id != p.org_id:
        r = role_in(db, user, org_id)
        if not db.get(Organization, org_id) or not r or ROLES[r] < ROLES["editor"]:
            return go(f"/podcasts/{pid}/allgemein", err="Für diese Organisation fehlt dir die Berechtigung.")
        p.org_id = org_id
    p.ai_style = ai_style.strip()
    p.title, p.subtitle, p.description = title.strip(), subtitle.strip(), description.strip()
    p.author, p.owner_email, p.language = author.strip(), owner_email.strip(), language.strip() or "de"
    p.category, p.podcast_type, p.explicit = category.strip(), podcast_type, bool(explicit)
    p.website, p.copyright, p.keywords = website.strip(), copyright.strip(), keywords.strip()
    for attr, val in (("apple_url", apple_url), ("spotify_url", spotify_url), ("deezer_url", deezer_url), ("amazon_url", amazon_url)):
        val = val.strip()
        setattr(p, attr, val if val.startswith("https://") else "")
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


@app.get("/podcasts/{pid}/stats/vorlage.csv")
def stats_vorlage(pid: int, request: Request, db: Session = Depends(get_db), user: User = Depends(current_user)):
    need_podcast(db, user, pid)
    from fastapi.responses import Response
    eps = db.query(Episode).filter(Episode.podcast_id == pid).order_by(Episode.number).all()
    rows = ["Folge;Datum;Wiedergaben"] + [f"{e.title};{datetime.utcnow().date().isoformat()};0" for e in eps]
    return Response("\ufeff" + "\n".join(rows) + "\n", media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="plattformzahlen-vorlage.csv"'})


@app.post("/podcasts/{pid}/stats/import")
def podcast_stats_import(pid: int, source: str = Form(...), file: UploadFile | None = File(None), episode_id: str = Form(""),
                         user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = need_podcast(db, user, pid, "editor")
    back = f"/podcasts/{pid}/analytics"
    if source not in ("spotify", "apple", "amazon", "other"):
        raise HTTPException(400)
    if not (file and file.filename):
        return go(back, err="Bitte eine Exportdatei auswählen.")
    text = file.file.read().decode("utf-8", errors="replace")
    eps = list(db.scalars(select(Episode).where(Episode.podcast_id == p.id)))
    try:
        by_ep, missed, has_title = tracking.parse_stats_by_episode(text, eps)
        if has_title:
            if not by_ep:
                return go(back, err="Die Folgentitel in der Datei passen zu keiner Folge dieses Podcasts.")
            n = sum(tracking.save_external(db, eid_, source, vals) for eid_, vals in by_ep.items())
            hint = f" {missed} Zeilen ließen sich keiner Folge zuordnen." if missed else ""
            return go(back, msg=f"{n} Tageswerte für {len(by_ep)} Folge{'' if len(by_ep) == 1 else 'n'} übernommen.{hint}")
        target = next((e for e in eps if str(e.id) == episode_id), None) or (eps[0] if len(eps) == 1 else None)
        if target is None:
            return go(back, err="Die Datei enthält keine Folgenspalte. Bitte wähle die Folge aus.")
        vals = tracking.parse_stats_csv(text)
    except ValueError as ex:
        return go(back, err=str(ex))
    if not vals:
        return go(back, err="In der Datei wurden keine Zeilen mit Datum und Zahl gefunden.")
    n = tracking.save_external(db, target.id, source, vals)
    return go(back, msg=f"{n} Tageswerte für „{target.title}“ übernommen.")


def _token_hash(tok: str) -> str:
    import hashlib
    return hashlib.sha256(tok.encode()).hexdigest()


@app.post("/einstellungen/upload-schluessel", response_class=HTMLResponse)
def upload_key_new(user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not user.is_admin:
        raise HTTPException(403)
    import secrets
    tok = "psu_" + secrets.token_urlsafe(32)
    set_setting(db, "stats_upload_token", _token_hash(tok))
    return HTMLResponse(
        "<!doctype html><meta charset=utf-8><title>Upload-Schlüssel</title><body style='font-family:sans-serif;max-width:680px;margin:40px auto;padding:0 16px'>"
        "<h1>Neuer Upload-Schlüssel</h1><p>Er wird nur jetzt angezeigt. Der alte Schlüssel gilt nicht mehr.</p>"
        f"<p><code style='word-break:break-all;background:#eef;padding:8px;display:block'>{tok}</code></p>"
        "<p>Er erlaubt nur das Hochladen von Plattformzahlen (CSV) und sonst nichts.</p><p><a href='/einstellungen'>Zurück</a></p>")


@app.post("/api/stats-upload")
def api_stats_upload(request: Request, podcast: str = Form(...), source: str = Form(...), file: UploadFile = File(...),
                     db: Session = Depends(get_db)):
    import hmac
    auth = request.headers.get("authorization", "")
    stored = get_setting(db, "stats_upload_token")
    tok = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not stored or not tok or not hmac.compare_digest(_token_hash(tok), stored):
        return JSONResponse({"ok": False, "error": "Schlüssel ungültig"}, status_code=401)
    if source not in ("spotify", "apple", "amazon", "other"):
        return JSONResponse({"ok": False, "error": "Quelle unbekannt"}, status_code=400)
    p = db.scalar(select(Podcast).where(Podcast.slug == podcast)) or (db.get(Podcast, int(podcast)) if podcast.isdigit() else None)
    if not p:
        return JSONResponse({"ok": False, "error": "Podcast nicht gefunden"}, status_code=404)
    text = file.file.read(5_000_000).decode("utf-8", errors="replace")
    eps = list(db.scalars(select(Episode).where(Episode.podcast_id == p.id)))
    try:
        by_ep, missed, has_title = tracking.parse_stats_by_episode(text, eps)
        if has_title:
            n = sum(tracking.save_external(db, eid_, source, vals) for eid_, vals in by_ep.items())
        elif len(eps) == 1:
            n = tracking.save_external(db, eps[0].id, source, tracking.parse_stats_csv(text))
        else:
            return JSONResponse({"ok": False, "error": "Keine Folgenspalte in der Datei"}, status_code=422)
    except ValueError as ex:
        return JSONResponse({"ok": False, "error": str(ex)}, status_code=422)
    return JSONResponse({"ok": True, "tageswerte": n, "nicht_zugeordnet": missed if has_title else 0})


def _api_auth(request: Request, db: Session) -> bool:
    import hmac
    auth = request.headers.get("authorization", "")
    stored = get_setting(db, "stats_upload_token")
    tok = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    return bool(stored and tok and hmac.compare_digest(_token_hash(tok), stored))


_DENY = JSONResponse({"ok": False, "error": "Schlüssel ungültig"}, status_code=401)


@app.get("/api/transcribe/next")
def api_transcribe_next(request: Request, db: Session = Depends(get_db)):
    """Gibt einer externen Transkription (zum Beispiel auf dem eigenen Mac) die nächste Folge ohne Transkript und merkt sie vor.
    Es beginnt bei der neuesten Folge, der Server selbst arbeitet von der ältesten aus."""
    if not _api_auth(request, db):
        return _DENY
    eps = [e for e in db.scalars(select(Episode).order_by(Episode.id.desc()))
           if e.proc_status == "done" and e.audio_orig and Path(e.audio_orig).exists() and not e.segments]
    # erst Folgen ohne Versuch, danach noch einmal die fehlgeschlagenen
    for wanted in ("none", "error"):
        for e in eps:
            if e.transcript_status != wanted:
                continue
            e.transcript_status = "processing"
            db.commit()
            return {"ok": True, "id": e.id, "title": e.title, "language": e.podcast.language or "de",
                    "audio_url": str(request.base_url).rstrip("/") + f"/api/transcribe/{e.id}/audio"}
    return {"ok": True, "id": None}


@app.get("/api/transcribe/{eid}/audio")
def api_transcribe_audio(eid: int, request: Request, db: Session = Depends(get_db)):
    if not _api_auth(request, db):
        return _DENY
    e = db.get(Episode, eid)
    if not e or not e.audio_orig or not Path(e.audio_orig).exists():
        raise HTTPException(404)
    return FileResponse(e.audio_orig)


@app.post("/api/transcribe/{eid}")
async def api_transcribe_save(eid: int, request: Request, db: Session = Depends(get_db)):
    if not _api_auth(request, db):
        return _DENY
    e = db.get(Episode, eid)
    if not e:
        raise HTTPException(404)
    data = await request.json()
    segs = [{"start": round(float(x["start"]), 2), "end": round(float(x.get("end", x["start"])), 2), "text": str(x["text"]).strip()}
            for x in data.get("segments", []) if str(x.get("text", "")).strip()]
    if not segs:
        e.transcript_status = "none"
        db.commit()
        return JSONResponse({"ok": False, "error": "Keine Segmente"}, status_code=422)
    e.transcript_segments, e.transcript_status = json.dumps(segs, ensure_ascii=False), "done"
    db.commit()
    return {"ok": True, "segmente": len(segs)}


@app.post("/api/transcribe/{eid}/release")
def api_transcribe_release(eid: int, request: Request, db: Session = Depends(get_db)):
    if not _api_auth(request, db):
        return _DENY
    e = db.get(Episode, eid)
    if e and e.transcript_status == "processing" and not e.segments:
        e.transcript_status = "error" if request.query_params.get("fail") else "none"
        db.commit()
    return {"ok": True}


@app.post("/podcasts/{pid}/analytics/op3")
def podcast_op3(pid: int, op3: str = Form(""), user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = need_podcast(db, user, pid, "editor")
    set_setting(db, f"pod_{p.id}_op3", "1" if op3 else "0")
    return go(f"/podcasts/{pid}/analytics", msg="OP3 ist eingeschaltet. Der Feed enthält jetzt das OP3-Präfix." if op3
              else "OP3 ist ausgeschaltet. Der Feed zeigt wieder die direkte Audio-Adresse.")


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
    if kind not in ("intro", "outro", "ad", "vorspann") or ext not in AUDIO_EXT:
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
        if p.auto_ad_asset_id == a.id:
            p.auto_ad_asset_id = 0
        if p.auto_ad_jingle_id == a.id:
            p.auto_ad_jingle_id = 0
        Path(a.path).unlink(missing_ok=True)
        db.delete(a)
        db.commit()
    return go(f"/podcasts/{pid}/intro-outro", msg="Gelöscht.")


@app.post("/podcasts/{pid}/intro-outro")
def intro_outro_save(pid: int, intro_asset_id: str = Form(""), outro_asset_id: str = Form(""),
                     auto_ad_asset_id: str = Form(""), auto_ad_jingle_id: str = Form(""),
                     user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = need_podcast(db, user, pid, "editor")
    ids = {a.id for a in p.assets}
    p.intro_asset_id = int(intro_asset_id) if intro_asset_id.isdigit() and int(intro_asset_id) in ids else None
    p.outro_asset_id = int(outro_asset_id) if outro_asset_id.isdigit() and int(outro_asset_id) in ids else None
    kinds = {a.id: a.kind for a in p.assets}
    pick = lambda v, kind: int(v) if v.isdigit() and kinds.get(int(v)) == kind else 0
    p.auto_ad_asset_id, p.auto_ad_jingle_id = pick(auto_ad_asset_id, "ad"), pick(auto_ad_jingle_id, "vorspann")
    db.commit()
    return go(f"/podcasts/{pid}/intro-outro", msg="Gespeichert. Die Werbung nach dem Jingle gilt auch für vorhandene Folgen, "
                                                  "sie werden im Hintergrund neu berechnet.")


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
                 kurzantwort: str | None = Form(None), kurzfrage: str | None = Form(None),
                 user: User = Depends(current_user), db: Session = Depends(get_db)):
    e = need_episode(db, user, eid, "editor")
    if kurzantwort is not None:
        neu = ((kurzfrage or "").strip()[:200], kurzantwort.strip())
        if neu != (e.kurzfrage or "", e.kurzantwort or ""):
            e.kurzfrage, e.kurzantwort = neu
            e.kurz_stand = datetime.now(ZoneInfo("Europe/Berlin")).strftime("%Y-%m-%d")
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
        if e.status in ("published", "scheduled"):
            set_setting(db, f"alt:{e.podcast_id}:{e.permalink}"[:100], str(e.id))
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


def embed_chapters(e: Episode) -> None:
    """Schreibt die Kapitelmarken als ID3-Kapitel in die fertige MP3 (Apple Podcasts, Overcast, Pocket Casts lesen sie dort)."""
    if not e.audio_final or not Path(e.audio_final).exists():
        return
    try:
        audio.write_id3_chapters(Path(e.audio_final), [(c["start"], c["title"]) for c in e.final_chapters], e.duration or 0.0)
        e.final_bytes = Path(e.audio_final).stat().st_size
    except Exception as ex:  # Kapitel sind eine Zugabe: ein Fehler hier darf die Folge nicht blockieren
        e.proc_message = f"Kapitelmarken konnten nicht in die Datei geschrieben werden: {str(ex)[:300]}"


def process_episode(eid: int):
    with _proc_lock, SessionLocal() as db:
        e = db.get(Episode, eid)
        if not e or not e.audio_orig:
            return
        p = e.podcast
        # Eine veröffentlichte Folge bleibt während der Berechnung mit der bisherigen Datei im Feed.
        live = e.proc_status == "done" and bool(e.audio_final) and Path(e.audio_final).exists()
        wanted = p.auto_ad_asset_id or 0
        if not live:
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
            normalize, target, keep_main = p.normalize, p.target_lufs, False
            applied, note, after_intro = 0, "", []
            jingle = amap.get(p.auto_ad_jingle_id)
            cut = autoad.find_jingle_end(Path(e.audio_orig), Path(jingle.path)) if jingle else None
            if cut is not None:
                # Der Vorspann steckt schon in der Aufnahme: Die Folge ist fertig produziert,
                # Intro und Outro werden nicht noch einmal angehängt.
                intro = outro = None
            if wanted in amap:
                if cut is not None:
                    if not any(i.asset_id == wanted for i in e.insertions):
                        mid.append((Path(amap[wanted].path), cut))
                    applied, note = wanted, f" Werbung nach dem Jingle bei {fmt_time(cut)}."
                elif intro and (not jingle or autoad.find_jingle_end(intro, Path(jingle.path)) is not None):
                    after_intro = [Path(amap[wanted].path)]
                    applied, note = wanted, " Werbung nach dem Intro."
                else:
                    pause = autoad.find_pause(Path(e.audio_orig))
                    if pause is not None:
                        if not any(i.asset_id == wanted for i in e.insertions):
                            mid.append((Path(amap[wanted].path), pause))
                        applied, note = wanted, f" Werbung in einer Sprechpause bei {fmt_time(pause)}."
                    else:
                        applied, note = -wanted, " Werbung nicht eingebaut: weder Jingle noch Sprechpause zwischen Minute 3 und 5 gefunden."
                if applied > 0:
                    loud = float(audio.measure_loudness(Path(e.audio_orig), target)["input_i"])
                    if not normalize or abs(loud - target) <= 3:
                        keep_main, target = True, max(-30.0, min(-9.0, loud))
            res = audio.build_episode(Path(e.audio_orig), tmp, work, intro=intro, outro=outro, pre=pre, mid=mid,
                                      post=post, normalize=normalize, target=target, bitrate=p.bitrate_kbps,
                                      title=e.title, artist=p.author or p.title, keep_main=keep_main, after_intro=after_intro,
                                      trim=e.trim_start or 0.0, trim_end=e.trim_end or 0.0)
            tmp.replace(out)
            e.audio_final, e.duration, e.final_bytes = str(out), res.duration, out.stat().st_size
            e.timeline = json.dumps([{"orig": q.orig_start, "final": q.final_start} for q in res.parts if q.kind == "main"])
            e.proc_status, e.auto_ad = "done", applied
            embed_chapters(e)
            if e.trim_end:
                note += " Altes Outro entfernt."
            e.proc_message = f"Fertig: {fmt_time(res.duration)}, {e.final_bytes / 1e6:.1f} MB.{note}"
        except Exception as ex:  # Fehler sichtbar machen statt still zu scheitern
            e.proc_status, e.proc_message = "done" if live else "error", str(ex)[:1500]
            if live:
                e.auto_ad = -wanted if wanted else 0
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


@app.post("/admin/rebuild-ends")
def rebuild_ends(bg: BackgroundTasks, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Berechnet alle Folgen mit gekürztem Ende nacheinander neu (überspringt fertige). Eine Berechnung läuft immer allein."""
    todo = [e for e in db.query(Episode).filter(Episode.trim_end > 0).order_by(Episode.id).all()
            if e.audio_orig and "Altes Outro entfernt" not in (e.proc_message or "") and need_episode(db, user, e.id, "editor")]
    for e in todo:
        bg.add_task(process_episode, e.id)
    return go("/", msg=f"{len(todo)} Folgen werden nacheinander neu berechnet.")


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
def episode_publish(eid: int, bg: BackgroundTasks, mode: str = Form("now"), publish_at: str = Form(""),
                    user: User = Depends(current_user), db: Session = Depends(get_db)):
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
        bg.add_task(seo.ping_indexnow, [feed.page_url(e.podcast, e), feed.page_url(e.podcast), seo.url("/sitemap.xml")])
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
    embed_chapters(e)
    db.commit()
    return go(f"/episodes/{eid}/kapitel", msg=f"{len(out)} Kapitel gespeichert und in die Audiodatei geschrieben. Die Zeiten beziehen sich auf die Originalaufnahme und werden bei Spots automatisch verschoben.")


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


def _ip_key(ip: str) -> str:
    """IPv6-Adressen wechseln hinten ständig (Datenschutz-Adressen), darum zählt nur die vordere Hälfte (/64)."""
    ip = (ip or "").strip().lower()
    if ":" in ip:
        try:
            import ipaddress
            return str(ipaddress.ip_network(ip + "/64", strict=False).network_address)
        except ValueError:
            return ip
    return ip


def own_ip_keys(db: Session) -> set[str]:
    return {_ip_key(x) for x in re.split(r"[\s,;]+", get_setting(db, "stats_own_ips")) if x.strip()}


def is_own_visit(request: Request, db: Session, cookie: bool = True) -> bool:
    """Eigene Besuche (angemeldet oder von einer eingetragenen IP) bleiben aus allen Zahlen heraus."""
    if cookie and security.read_cookie(request.cookies.get(security.COOKIE)):
        return True
    keys = own_ip_keys(db)
    return bool(keys) and _ip_key(client_ip(request)) in keys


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


class CountingFileResponse(FileResponse):
    """Liefert die Datei aus und zählt, wie viele Bytes wirklich beim Hörer ankamen. Bricht die App früher ab, steht die kleinere Zahl im Protokoll."""

    def __init__(self, path, download_id: int, range_start: int, **kw):
        super().__init__(path, **kw)
        self._did, self._start = download_id, range_start

    async def __call__(self, scope, receive, send):
        sent = 0

        async def counting_send(message):
            nonlocal sent
            if message["type"] == "http.response.body":
                sent += len(message.get("body", b""))
            await send(message)

        try:
            await super().__call__(scope, receive, counting_send)
        finally:
            try:
                tracking.finish_audio(self._did, sent, self._start)
            except Exception:  # Zählung darf die Auslieferung nie stören
                pass


@app.api_route("/feed/{slug}.xml", methods=["GET", "HEAD"])
def public_feed(request: Request, slug: str, db: Session = Depends(get_db)):
    p = public_podcast(db, slug)
    # HEAD: Verzeichnisse wie RTL+ prüfen so die Erreichbarkeit; das zählt nicht als Feed-Abruf
    if request.method == "GET" and not is_own_visit(request, db, cookie=False):
        tracking.record_feed(db, podcast_id=p.id, ip=client_ip(request), ua=request.headers.get("user-agent", ""))
    return Response(feed.build_feed(p, moved=get_setting(db, f"pod_{p.id}_moved") == "1",
                                    op3=get_setting(db, f"pod_{p.id}_op3") == "1"), media_type="application/rss+xml; charset=utf-8")


@app.api_route("/media/{slug}/{guid}.mp3", methods=["GET", "HEAD"])
def public_media(request: Request, slug: str, guid: str, db: Session = Depends(get_db)):
    p = public_podcast(db, slug)
    e = db.scalar(select(Episode).where(Episode.guid == guid, Episode.podcast_id == p.id))
    if not e or not e.audio_final or e not in feed.published_episodes(p) or not Path(e.audio_final).exists():
        raise HTTPException(404)
    if request.method != "GET":
        return FileResponse(e.audio_final, media_type="audio/mpeg", filename=f"{e.permalink}.mp3",
                            content_disposition_type="inline")
    if is_own_visit(request, db, cookie=False):  # Abrufe von der eigenen IP werden nicht gezählt
        return FileResponse(e.audio_final, media_type="audio/mpeg", filename=f"{e.permalink}.mp3", content_disposition_type="inline")
    did = tracking.begin_audio(db, podcast_id=p.id, episode_id=e.id, ip=client_ip(request),
                               ua=request.headers.get("user-agent", ""))
    return CountingFileResponse(e.audio_final, did, tracking.parse_range_start(request.headers.get("range")),
                                media_type="audio/mpeg", filename=f"{e.permalink}.mp3", content_disposition_type="inline")


@app.api_route("/cover/{slug}.jpg", methods=["GET", "HEAD"])
def public_cover(slug: str, db: Session = Depends(get_db)):
    p = public_podcast(db, slug)
    if not p.cover_path or not Path(p.cover_path).exists():
        raise HTTPException(404)
    return FileResponse(p.cover_path, media_type="image/jpeg")


@app.api_route("/cover/{slug}/{guid}.jpg", methods=["GET", "HEAD"])
def public_ep_cover(slug: str, guid: str, db: Session = Depends(get_db)):
    p = public_podcast(db, slug)
    e = db.scalar(select(Episode).where(Episode.guid == guid, Episode.podcast_id == p.id))
    if not e or not e.cover_path or not Path(e.cover_path).exists():
        raise HTTPException(404)
    return FileResponse(e.cover_path, media_type="image/jpeg")


def site_info(db: Session) -> dict:
    return {"name": get_setting(db, "site_name") or "Podcast Studio", "intro": get_setting(db, "site_intro") or DEFAULT_INTRO,
            "about": seo.about_blocks(get_setting(db, "site_about") or DEFAULT_ABOUT),
            "google_verify": get_setting(db, "google_verify"), "bing_verify": get_setting(db, "bing_verify")}


def org_public(db: Session, o: Organization) -> dict:
    """Öffentliche Angaben einer Organisation (Kategorie auf der Startseite). Sichtbar, solange nicht abgeschaltet."""
    return {"visible": get_setting(db, f"org_{o.id}_visible", "1") != "0",
            "title": get_setting(db, f"org_{o.id}_title") or o.name,
            "text": get_setting(db, f"org_{o.id}_text")}


DEFAULT_TITLE = "Prof. Dr. Gerald Lembke: Keynote Speaker und Berater für KI"
DEFAULT_INTRO = "Lerne aus mehr als 12 Jahren Podcasts zu: Digitale Transformation, KI, Lernen und Glücks- und Beziehungsforschung für Jung und Alt"


DEFAULT_ABOUT = """Was ist das Podcast-Studio?
Podcast Studio ist ein Projekt von Kompetenz-Radar. Im Podcast-Studio finden sich die moderierten Podcasts von und mit Prof. Dr. Gerald Lembke. Er ist Professor an der DHBW Mannheim und leitet dort den Studiengang Digitale Medien - Medienmanagement und Kommunikation. Zudem leitet er das Steinbeis Transferzentrum Digitale Medien und Kommunikation und berät Unternehmen in ihrer digitalen Transformation mit konkreten Projektumsetzungen. Er ist einer der bekanntesten Keynote-Speaker zur digitalen Transformation.

Welche Themen gibt es?
Die Podcastthemen behandeln den Einsatz von digitalen Medien und KI, die digitale Transformation in Unternehmen, Lehre und Studium sowie Glück und Beziehungen. Der Blickwinkel ist der des „Digitalen Realisten“: Technik soll dem Menschen dienen.

Welche Podcasts gibt es?
Aktuell läuft „Türspalt“, ein Gespräch von Gerald Lembke und der Diplom-Psychologin Sonja über Glück und Beziehungen. Weitere Podcasts folgen und erscheinen in Kategorien.

Wie kann ich die Folgen hören und nachlesen?
Jede Folge lässt sich auf der Website abspielen und über ihre Kapitel ansteuern. Das Transkript steht unter jeder Folge und als Download (VTT, SRT, Markdown) bereit. Hören kannst du über Apple Podcasts, Spotify oder jede Podcast-App mit dem RSS-Feed.

Darf ich die Inhalte zitieren?
Ja. Bitte nenne dabei den Podcast, den Folgentitel und die Adresse der Seite."""


DEFAULT_SUGGESTIONS = """Wie gelingt die digitale Transformation in einem Unternehmen?
Wo hilft Künstliche Intelligenz im Alltag wirklich weiter?
Wie lerne ich mit KI am besten Neues?
Was sagt Sonja über Glück und ein gutes Leben?"""


def chat_config(db: Session) -> dict:
    def num(key, default):
        v = get_setting(db, key).strip()
        return int(v) if v.isdigit() else default
    return {"enabled": get_setting(db, "chat_enabled", "1") != "0" and bool(get_setting(db, "anthropic_api_key")),
            "model": get_setting(db, "chat_model") or chatmod.DEFAULT_CHAT_MODEL,
            "per_visitor": num("chat_limit_visitor", 10), "total": num("chat_limit_total", 300),
            "suggestions": [x.strip() for x in (get_setting(db, "chat_suggestions") or DEFAULT_SUGGESTIONS).splitlines() if x.strip()][:6]}


def live_podcasts(db: Session) -> list[tuple[Podcast, list[Episode]]]:
    out = []
    for p in db.scalars(select(Podcast).order_by(Podcast.title)):
        eps = feed.published_episodes(p)
        if eps:
            out.append((p, eps))
    return out


def public_render(request: Request, name: str, db: Session, seo_data: dict, lang: str = "de", **ctx):
    ctx.update(site=site_info(db), seo=seo_data, lang=lang, user=None)
    if "has_chat" not in ctx:
        ctx["has_chat"] = bool(chat_config(db)["enabled"] and live_podcasts(db))
    ctx["audio_on"] = bool(ctx["has_chat"] and audio_config(db)["enabled"])
    ctx["audio_nl"] = bool(ctx["audio_on"] and audio_config(db)["nl_list"] and audio_config(db)["doi"])
    r = templates.TemplateResponse(request, name, ctx)
    r.headers["Cache-Control"] = "public, max-age=300"
    return r


def public_index(request: Request, db: Session):
    site = site_info(db)
    pods = live_podcasts(db)
    if len(pods) >= 2:  # Podcasts ausgeblendeter Organisationen erscheinen hier nicht
        vis = {o.id for o in db.scalars(select(Organization)) if org_public(db, o)["visible"]}
        pods = [(p, eps) for p, eps in pods if p.org_id in vis]
    desc = get_setting(db, "site_meta") or site["intro"] or ("Podcasts: " + ", ".join(p.title for p, _ in pods) if pods else site["name"])
    nodes = [{"@type": "WebSite", "@id": seo.url("/#website"), "name": site["name"], "url": seo.url("/"),
              "description": seo.short(desc, 300), "inLanguage": "de", "publisher": {"@id": seo.url("/#organization")}},
             seo.org_ld(site["name"]), seo.person_ld()]
    if pods:
        nodes.append({"@type": "ItemList", "itemListElement": [
            {"@type": "ListItem", "position": i, "url": feed.page_url(p), "name": p.title} for i, (p, _) in enumerate(pods, 1)]})
    data = {"title": get_setting(db, "site_title") or DEFAULT_TITLE, "description": seo.short(desc), "canonical": seo.url("/"),
            "image": feed.cover_url(pods[0][0]) if pods else "", "jsonld": seo.graph(*nodes),
            "feeds": [(seo.url(f"/feed/{p.slug}.xml"), p.title) for p, _ in pods]}
    cc = chat_config(db)
    # Frage neben dem Porträt: wechselt alle 21 Tage, immer eine beantwortete Frage aus den neuesten Folgen
    answered = [q for q in hubs.questions(pods) if q["answer"]]
    answered.sort(key=lambda q: q["episode"].publish_at, reverse=True)   # stabil: Kapitelreihenfolge bleibt
    newest, pool = [], []
    for q in answered:
        if q["episode"].id not in newest:
            if len(newest) >= 10:
                continue
            newest.append(q["episode"].id)
        pool.append(q)
    today = datetime.now(ZoneInfo("Europe/Berlin")).date()
    phase = max(0, (today - date(2026, 12, 20)).days) // 21
    # drei Fragen: alle 21 Tage rückt eine neue an die erste Stelle, die bisherigen rutschen nach hinten, die dritte fällt weg
    picks = []
    for k in range(min(3, len(pool))):
        i = (phase - k) % len(pool)
        if i not in picks:
            picks.append(i)
    hero_qs = [{"q": pool[i]["q"], "id": pool[i]["id"]} for i in picks]
    per_year: dict[int, int] = {}
    for _, eps in pods:
        for e in eps:
            per_year[e.publish_at.year] = per_year.get(e.publish_at.year, 0) + 1
    years_strip, run = [], 0
    total = sum(per_year.values()) or 1
    for y, n in sorted(per_year.items()):
        run += n   # laufende Summe aller Folgen: die Kurve steigt von selbst jedes Jahr
        years_strip.append({"year": y, "n": n, "cum": run, "y": round(6 + 58 * (1 - run / total), 1)})
    return public_render(request, "public_index.html", db, data, pods=pods, hero_qs=hero_qs, years_strip=years_strip,
                         years_total=sum(per_year.values()), chat=cc if (cc["enabled"] and pods) else None)


@app.get("/ueber", response_class=HTMLResponse)
def ueber(request: Request, db: Session = Depends(get_db)):
    site = site_info(db)
    nodes = []
    if site["about"]:
        nodes.append({"@type": "FAQPage", "mainEntity": [
            {"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}} for q, a in site["about"]]})
    data = {"title": "Über das Podcast-Studio – " + site["name"], "description": seo.short(site["about"][0][1]) if site["about"] else site["name"],
            "canonical": seo.url("/ueber"), "jsonld": seo.graph(*nodes) if nodes else ""}
    return public_render(request, "public_about.html", db, data)


@app.post("/api/chat")
async def api_chat(request: Request, db: Session = Depends(get_db)):
    cc = chat_config(db)
    pods = live_podcasts(db)
    if not cc["enabled"] or not pods:
        return JSONResponse({"error": "Der Chat ist gerade nicht verfügbar."}, status_code=503)
    try:
        body = await request.json()
        question = str(body.get("question", "")).strip()[:500]
        hist = [{"role": str(h.get("role")), "content": str(h.get("content", ""))} for h in (body.get("history") or [])[-6:]
                if isinstance(h, dict)]
    except Exception:
        return JSONResponse({"error": "Ungültige Anfrage."}, status_code=400)
    if len(question) < 3:
        return JSONResponse({"error": "Bitte stelle eine Frage."}, status_code=400)
    vis = tracking.visitor_hash(client_ip(request), request.headers.get("user-agent", ""), datetime.now(timezone.utc).date())
    ok, why, left = chatmod.check_and_count(vis, cc["per_visitor"], cc["total"])
    if not ok:
        return JSONResponse({"error": why}, status_code=429)
    idx = chatmod.get_index(pods)
    from starlette.concurrency import run_in_threadpool
    try:
        res = await run_in_threadpool(chatmod.answer, get_setting(db, "anthropic_api_key"), cc["model"], question, hist, idx)
    except chatmod.ChatError as ex:
        return JSONResponse({"error": str(ex)}, status_code=502)
    res["left"] = left
    return JSONResponse(res, headers={"Cache-Control": "no-store"})


@app.post("/api/chat/stream")
async def api_chat_stream(request: Request, db: Session = Depends(get_db)):
    cc = chat_config(db)
    pods = live_podcasts(db)
    if not cc["enabled"] or not pods:
        return JSONResponse({"error": "Der Chat ist gerade nicht verfügbar."}, status_code=503)
    try:
        body = await request.json()
        question = str(body.get("question", "")).strip()[:500]
        hist = [{"role": str(h.get("role")), "content": str(h.get("content", ""))} for h in (body.get("history") or [])[-6:]
                if isinstance(h, dict)]
    except Exception:
        return JSONResponse({"error": "Ungültige Anfrage."}, status_code=400)
    if len(question) < 3:
        return JSONResponse({"error": "Bitte stelle eine Frage."}, status_code=400)
    vis = tracking.visitor_hash(client_ip(request), request.headers.get("user-agent", ""), datetime.now(timezone.utc).date())
    ok, why, left = chatmod.check_and_count(vis, cc["per_visitor"], cc["total"])
    if not ok:
        return JSONResponse({"error": why}, status_code=429)
    idx = chatmod.get_index(pods)
    key, model = get_setting(db, "anthropic_api_key"), cc["model"]

    def events():
        try:
            for ev in chatmod.answer_stream(key, model, question, hist, idx):
                if ev.get("t") == "done":
                    ev["left"] = left
                yield "data: " + json.dumps(ev, ensure_ascii=False) + "\n\n"
        except chatmod.ChatError as ex:
            yield "data: " + json.dumps({"t": "error", "error": str(ex)}, ensure_ascii=False) + "\n\n"
        except Exception:
            yield "data: " + json.dumps({"t": "error", "error": "Das hat leider nicht geklappt."}, ensure_ascii=False) + "\n\n"
    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


# ---------------- Audio-Zusammenfassung ----------------
AUDIO_DIR = config.DATA_DIR / "audioshare"
AUDIO_DIR.mkdir(parents=True, exist_ok=True)
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,200}\.[A-Za-z]{2,}$")


def audio_config(db: Session) -> dict:
    g = lambda k: get_setting(db, k).strip()
    ready = all(g(k) for k in ("anthropic_api_key", "elevenlabs_api_key", "brevo_api_key", "brevo_sender_email"))
    num = lambda k, d: int(g(k)) if g(k).isdigit() else d
    return {"enabled": ready and g("audio_enabled") != "0", "voice": audioshare.DEFAULT_VOICE,
            "list": num("brevo_list_id", 45), "nl_list": num("brevo_newsletter_list_id", 0), "doi": num("brevo_doi_template_id", 0),
            "per_visitor": num("audio_limit_visitor", 3), "total": num("audio_limit_total", 40)}


AD_FILE = AUDIO_DIR / "werbung.mp3"


def audio_ad(db: Session) -> dict:
    """Werbeclip für den Zusammenschnitt: Datei, Name und Schalter (aktiv/passiv) aus den Einstellungen."""
    has = AD_FILE.exists()
    return {"has": has, "on": has and get_setting(db, "audio_ad_on", "1") != "0", "name": get_setting(db, "audio_ad_name"),
            "size": AD_FILE.stat().st_size if has else 0, "updated": get_setting(db, "audio_ad_updated")}


def audio_cleanup(db: Session):
    """Aufträge nach 30 Tagen: nur die Audio-Dateien löschen. Die Adresse bleibt in der Brevo-Liste, im Portal wird sie aus dem Auftrag entfernt."""
    limit = now() - timedelta(days=30)
    for j in db.scalars(select(AudioJob).where(AudioJob.created < limit, AudioJob.status != "expired")):
        for f in (AUDIO_DIR / f"{j.token}.mp3", AUDIO_DIR / f"{j.token}-intro.mp3", AUDIO_DIR / f"{j.token}-outro.mp3"):
            f.unlink(missing_ok=True)
        j.status, j.email, j.summary, j.advice, j.clips = "expired", "", "", "", "[]"
        db.commit()


def _audio_prepare(job_id: int):
    """Läuft im Hintergrund: Ausschnitte wählen, Einleitung sprechen lassen, Kontakt anlegen. Danach wartet der Auftrag auf den Mac."""
    with SessionLocal() as db:
        j = db.get(AudioJob, job_id)
        if not j:
            return
        cfg = audio_config(db)
        try:
            plan = chatmod.audio_plan(get_setting(db, "anthropic_api_key"), chat_config(db)["model"], j.question, chatmod.get_index(live_podcasts(db)))
            mp3 = audioshare.speak(get_setting(db, "elevenlabs_api_key").strip(), cfg["voice"], " ".join((audioshare.INTRO_GREETING, audioshare.INTRO_SUMMARY_TITLE, plan["summary"], audioshare.INTRO_BRIDGE_AD if audio_ad(db)["on"] else audioshare.INTRO_BRIDGE)))
            (AUDIO_DIR / f"{j.token}-intro.mp3").write_bytes(mp3)
            slot = get_setting(db, "audio_slot_text").strip()  # optionaler Schlusssatz, leer ist Standard
            try:  # Abschluss: Handlungsempfehlung (plus optionaler Schlusssatz); fehlt er, bleibt der Zusammenschnitt ohne
                outro_text = (((audioshare.ADVICE_TITLE + " " + plan["advice"] + " ") if plan.get("advice") else "") + slot).strip()
                if outro_text:
                    (AUDIO_DIR / f"{j.token}-outro.mp3").write_bytes(audioshare.speak(get_setting(db, "elevenlabs_api_key").strip(), cfg["voice"], outro_text))
            except Exception as ex:
                print(f"[audio] Abschluss nicht erzeugt: {ex}", flush=True)
            j.summary, j.advice, j.clips, j.status = plan["summary"], plan.get("advice", ""), json.dumps(plan["clips"], ensure_ascii=False), "pending"
            db.commit()
        except Exception as ex:
            j.status, j.error = "failed", str(ex)[:500]
            db.commit()
            return
        key = get_setting(db, "brevo_api_key").strip()
        try:
            audioshare.add_contact(key, j.email, cfg["list"])
            if j.newsletter and cfg["nl_list"] and cfg["doi"] and not db.scalar(select(AudioJob.id).where(AudioJob.email == j.email, AudioJob.newsletter == True, AudioJob.id < j.id).limit(1)):  # noqa: E712
                audioshare.newsletter_optin(key, j.email, cfg["nl_list"], cfg["doi"], config.BASE_URL + "/")
        except Exception as ex:
            j.mail_error = str(ex)[:500]
            db.commit()


@app.post("/api/audio-auftrag")
async def api_audio_job(request: Request, background: BackgroundTasks, db: Session = Depends(get_db)):
    cfg = audio_config(db)
    if not cfg["enabled"]:
        return JSONResponse({"error": "Die Audio-Zusammenfassung ist gerade nicht verfügbar."}, status_code=503)
    try:
        body = await request.json()
        question = str(body.get("question", "")).strip()[:500]
        email = str(body.get("email", "")).strip()[:200]
        consent, newsletter, trap = bool(body.get("consent")), bool(body.get("newsletter")), str(body.get("website", "")).strip()
    except Exception:
        return JSONResponse({"error": "Ungültige Anfrage."}, status_code=400)
    if trap:
        return JSONResponse({"ok": True, "message": "Danke."})  # Spam-Falle: stillschweigend ignorieren
    if len(question) < 3:
        return JSONResponse({"error": "Bitte stelle zuerst eine Frage."}, status_code=400)
    if not EMAIL_RE.match(email):
        return JSONResponse({"error": "Bitte gib eine gültige E-Mail-Adresse ein."}, status_code=400)
    if not consent:
        return JSONResponse({"error": "Bitte bestätige den Datenschutzhinweis."}, status_code=400)
    vis = tracking.visitor_hash(client_ip(request), request.headers.get("user-agent", ""), datetime.now(timezone.utc).date())
    day = now().replace(hour=0, minute=0, second=0, microsecond=0)
    if cfg["total"] and db.scalar(select(func.count()).select_from(AudioJob).where(AudioJob.created >= day)) >= cfg["total"]:
        return JSONResponse({"error": "Für heute sind keine Audio-Zusammenfassungen mehr möglich. Morgen geht es weiter."}, status_code=429)
    if cfg["per_visitor"] and db.scalar(select(func.count()).select_from(AudioJob).where(AudioJob.created >= day, AudioJob.visitor == vis)) >= cfg["per_visitor"]:
        return JSONResponse({"error": f"Du hast heute {cfg['per_visitor']} Audio-Zusammenfassungen angefordert. Morgen geht es weiter."}, status_code=429)
    import secrets
    j = AudioJob(token=secrets.token_urlsafe(24), email=email, question=question, newsletter=newsletter and bool(cfg["nl_list"] and cfg["doi"]), visitor=vis)
    db.add(j)
    db.commit()
    audio_cleanup(db)
    background.add_task(_audio_prepare, j.id)
    return JSONResponse({"ok": True, "job": j.token, "message": "Danke. Die Audio-Zusammenfassung wird erstellt und kommt in einigen Minuten per E-Mail."},
                        headers={"Cache-Control": "no-store"})


@app.get("/api/audio-status/{token}")
def api_audio_status(token: str, db: Session = Depends(get_db)):
    """Fortschritt für den Balken auf der Seite. Gibt nur Stufe und Prozent zurück, keine Inhalte."""
    j = db.scalar(select(AudioJob).where(AudioJob.token == token))
    h = {"Cache-Control": "no-store"}
    if not j:
        return JSONResponse({"status": "unknown", "percent": 0, "label": ""}, status_code=404, headers=h)
    def since(t):
        return max(0.0, (now() - t).total_seconds()) if t else 0.0
    if j.status == "planning":
        pct, label = min(45, 8 + since(j.created) * 0.9), "Die KI sucht die passenden Stellen und schreibt die Zusammenfassung"
    elif j.status == "pending":
        pct, label = 50, "Die Tonmischung wartet auf ihren Platz"
    elif j.status == "processing":
        pct, label = min(92, 55 + since(j.claimed) * 0.6), "Ihre Stimme und die Originalzitate werden zusammengeschnitten"
    elif j.status == "done":
        pct, label = 100, "Fertig. Die E-Mail mit Ihrem Link ist unterwegs"
    elif j.status == "failed":
        pct, label = 100, "Das hat leider nicht geklappt. Bitte versuche es später noch einmal."
    else:
        pct, label = 100, ""
    return JSONResponse({"status": j.status, "percent": int(pct), "label": label}, headers=h)


# ---------------- Bewertung und Kommentare unter den Folgen ----------------
URL_RE = re.compile(r"https?://|www\.", re.I)


def _public_ep_by_guid(db: Session, guid: str) -> Episode:
    e = db.scalar(select(Episode).where(Episode.guid == guid))
    if not e or e not in feed.published_episodes(e.podcast):
        raise HTTPException(404)
    return e


def _mail_ready(db: Session) -> dict | None:
    key, sender = get_setting(db, "brevo_api_key").strip(), get_setting(db, "brevo_sender_email").strip()
    if not (key and sender):
        return None
    return {"key": key, "sender": sender, "name": get_setting(db, "brevo_sender_name").strip() or "Podcast-Studio"}


def _comment_cleanup(db: Session):
    """Unbestätigte Kommentare verfallen nach 7 Tagen, die Adresse wird dabei mitgelöscht."""
    old = now() - timedelta(days=7)
    for c in db.scalars(select(EpisodeComment).where(EpisodeComment.status == "unconfirmed", EpisodeComment.created < old)):
        db.delete(c)
    db.commit()


@app.get("/api/folge/{guid}/reaktionen")
def api_reactions(guid: str, vid: str = "", db: Session = Depends(get_db)):
    e = _public_ep_by_guid(db, guid)
    up = db.scalar(select(func.count()).select_from(EpisodeRating).where(EpisodeRating.episode_id == e.id, EpisodeRating.value == 1)) or 0
    down = db.scalar(select(func.count()).select_from(EpisodeRating).where(EpisodeRating.episode_id == e.id, EpisodeRating.value == -1)) or 0
    mine = 0
    if vid:
        r = db.scalar(select(EpisodeRating).where(EpisodeRating.episode_id == e.id, EpisodeRating.vid == vid[:40]))
        mine = r.value if r else 0
    cs = db.scalars(select(EpisodeComment).where(EpisodeComment.episode_id == e.id, EpisodeComment.status == "published").order_by(EpisodeComment.created)).all()
    ok = bool(_mail_ready(db))
    nl = bool(audio_config(db)["nl_list"] and audio_config(db)["doi"])
    return JSONResponse({"up": up, "down": down, "mine": mine, "comments_on": ok, "newsletter": nl,
                         "comments": [{"name": c.name, "body": c.body, "date": c.created.replace(tzinfo=timezone.utc).astimezone(ZoneInfo("Europe/Berlin")).strftime("%d.%m.%Y"),
                                       "reply": c.reply} for c in cs]}, headers={"Cache-Control": "no-store"})


@app.post("/api/folge/{guid}/bewertung")
async def api_rate(guid: str, request: Request, db: Session = Depends(get_db)):
    e = _public_ep_by_guid(db, guid)
    try:
        body = await request.json()
        vid, value = str(body.get("vid", ""))[:40], int(body.get("value", 0))
    except Exception:
        return JSONResponse({"error": "Ungültige Anfrage."}, status_code=400)
    if len(vid) < 16 or value not in (-1, 0, 1):
        return JSONResponse({"error": "Ungültige Anfrage."}, status_code=400)
    r = db.scalar(select(EpisodeRating).where(EpisodeRating.episode_id == e.id, EpisodeRating.vid == vid))
    if r is None and value != 0:
        # Bremse gegen Massenstimmen: höchstens 30 neue Bewertungen je Gerät und Tag
        vis = tracking.visitor_hash(client_ip(request), request.headers.get("user-agent", ""), datetime.now(timezone.utc).date())
        key = f"rate_{vis}"
        day = now().strftime("%Y%m%d")
        cnt = get_setting(db, key)
        n = int(cnt.split(":")[1]) if cnt.startswith(day + ":") and cnt.split(":")[1].isdigit() else 0
        if n >= 30:
            return JSONResponse({"error": "Für heute reicht es. Morgen geht es weiter."}, status_code=429)
        set_setting(db, key, f"{day}:{n + 1}")
        db.add(EpisodeRating(episode_id=e.id, vid=vid, value=value))
    elif r is not None:
        if value == 0:
            db.delete(r)
        else:
            r.value = value
    db.commit()
    return api_reactions(guid, vid, db)


@app.post("/api/folge/{guid}/kommentar")
async def api_comment(guid: str, request: Request, background: BackgroundTasks, db: Session = Depends(get_db)):
    e = _public_ep_by_guid(db, guid)
    mail = _mail_ready(db)
    if not mail:
        return JSONResponse({"error": "Kommentare sind gerade nicht möglich."}, status_code=503)
    try:
        body = await request.json()
        name, email, text = str(body.get("name", "")).strip()[:80], str(body.get("email", "")).strip()[:200], str(body.get("body", "")).strip()[:2000]
        consent, newsletter, trap = bool(body.get("consent")), bool(body.get("newsletter")), str(body.get("website", "")).strip()
    except Exception:
        return JSONResponse({"error": "Ungültige Anfrage."}, status_code=400)
    if trap:
        return JSONResponse({"ok": True, "message": "Danke."})
    if len(name) < 2:
        return JSONResponse({"error": "Bitte gib deinen Namen oder einen Vornamen an."}, status_code=400)
    if not EMAIL_RE.match(email):
        return JSONResponse({"error": "Bitte gib eine gültige E-Mail-Adresse ein. Sie wird nicht veröffentlicht."}, status_code=400)
    if len(text) < 3:
        return JSONResponse({"error": "Bitte schreibe einen Kommentar."}, status_code=400)
    if len(URL_RE.findall(text)) > 2:
        return JSONResponse({"error": "Bitte nicht mehr als zwei Links im Kommentar."}, status_code=400)
    if not consent:
        return JSONResponse({"error": "Bitte bestätige den Datenschutzhinweis."}, status_code=400)
    vis = tracking.visitor_hash(client_ip(request), request.headers.get("user-agent", ""), datetime.now(timezone.utc).date())
    day = now().replace(hour=0, minute=0, second=0, microsecond=0)
    if db.scalar(select(func.count()).select_from(EpisodeComment).where(EpisodeComment.created >= day, EpisodeComment.visitor == vis)) >= 5 or \
       db.scalar(select(func.count()).select_from(EpisodeComment).where(EpisodeComment.created >= day, EpisodeComment.email == email)) >= 5:
        return JSONResponse({"error": "Für heute sind das genug Kommentare. Morgen geht es weiter."}, status_code=429)
    import secrets
    c = EpisodeComment(episode_id=e.id, token=secrets.token_urlsafe(24), name=name, email=email, body=text,
                       newsletter=newsletter and bool(audio_config(db)["nl_list"] and audio_config(db)["doi"]), visitor=vis)
    db.add(c)
    db.commit()
    _comment_cleanup(db)
    link = f"{config.BASE_URL}/kommentar/bestaetigen/{c.token}"
    msg = (f"Guten Tag {name},\n\nvielen Dank für Ihren Kommentar zur Folge „{e.title}“ im Podcast {e.podcast.title}.\n\n"
           f"Damit er erscheint, bestätigen Sie bitte Ihre E-Mail-Adresse mit einem Klick:\n{link}\n\n"
           "Ihre Adresse wird nicht veröffentlicht. Wenn Sie nichts geschrieben haben, ignorieren Sie diese Mail einfach. "
           "Der Kommentar wird dann nach 7 Tagen samt Adresse gelöscht.\n\nViele Grüße\nProf. Dr. Gerald Lembke\n")
    try:
        audioshare.send_plain(mail["key"], mail["sender"], mail["name"], email, "Bitte bestätigen Sie Ihren Kommentar", msg)
    except Exception as ex:
        db.delete(c)
        db.commit()
        print(f"[kommentar] Mail nicht gesendet: {ex}", flush=True)
        return JSONResponse({"error": "Die Bestätigungsmail konnte nicht gesendet werden. Bitte versuche es später noch einmal."}, status_code=502)
    return JSONResponse({"ok": True, "message": "Danke. Wir haben dir eine E-Mail geschickt. Mit dem Klick auf den Link darin erscheint dein Kommentar."},
                        headers={"Cache-Control": "no-store"})


@app.get("/kommentar/bestaetigen/{token}")
def comment_confirm(token: str, db: Session = Depends(get_db)):
    c = db.scalar(select(EpisodeComment).where(EpisodeComment.token == token))
    if not c:
        raise HTTPException(404)
    e = c.episode
    target = feed.page_url(e.podcast, e) + "?kommentar=ok#kommentare"
    if c.status == "unconfirmed":
        c.status, c.confirmed_at = "published", now()
        db.commit()
        cfg = audio_config(db)
        mail = _mail_ready(db)
        if mail:
            try:
                audioshare.add_contact(mail["key"], c.email, cfg["list"])
                if c.newsletter and cfg["nl_list"] and cfg["doi"]:
                    audioshare.newsletter_optin(mail["key"], c.email, cfg["nl_list"], cfg["doi"], feed.page_url(e.podcast, e))
            except Exception as ex:
                print(f"[kommentar] Brevo: {ex}", flush=True)
    return RedirectResponse(target, status_code=303)


@app.get("/kommentare", response_class=HTMLResponse)
def comments_admin(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    cs = db.scalars(select(EpisodeComment).where(EpisodeComment.status != "unconfirmed").order_by(EpisodeComment.created.desc()).limit(200)).all()
    pending = db.scalar(select(func.count()).select_from(EpisodeComment).where(EpisodeComment.status == "unconfirmed")) or 0
    rows = db.execute(select(Episode.id, Episode.title, EpisodeRating.value, func.count()).join(EpisodeRating, EpisodeRating.episode_id == Episode.id)
                      .group_by(Episode.id, Episode.title, EpisodeRating.value)).all()
    rat: dict = {}
    for eid, title, val, n in rows:
        d = rat.setdefault(eid, {"title": title, "up": 0, "down": 0})
        d["up" if val == 1 else "down"] += n
    ratings = sorted(rat.items(), key=lambda kv: kv[1]["up"] + kv[1]["down"], reverse=True)[:30]
    return render(request, "comments.html", comments=cs, pending=pending, ratings=ratings, page_url=feed.page_url)


@app.post("/kommentare/{cid}")
def comment_action(cid: int, action: str = Form(...), reply: str = Form(""), user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = db.get(EpisodeComment, cid)
    if not c:
        raise HTTPException(404)
    if action == "delete":
        db.delete(c)
    elif action == "hide":
        c.status = "hidden"
    elif action == "show":
        c.status = "published"
    elif action == "reply":
        c.reply, c.reply_at = reply.strip()[:2000], now() if reply.strip() else None
    db.commit()
    return go("/kommentare", msg="Gespeichert.")


@app.get("/audio/{token}.mp3")
def audio_download(token: str, db: Session = Depends(get_db)):
    j = db.scalar(select(AudioJob).where(AudioJob.token == token))
    f = AUDIO_DIR / f"{token}.mp3"
    if not j or j.status != "done" or not f.exists():
        raise HTTPException(404)
    return FileResponse(f, media_type="audio/mpeg", filename="podcast-studio-audio-zusammenfassung.mp3",
                        headers={"Cache-Control": "private, no-store", "X-Robots-Tag": "noindex"})


def _audio_sections(j):
    try:
        d = json.loads(j.sections or "{}")
        return d if d.get("sections") else None
    except Exception:
        return None


@app.get("/audio/{token}", response_class=HTMLResponse)
def audio_page(token: str, request: Request, db: Session = Depends(get_db)):
    """Hörseite zum Link in der Mail: Player, Frage, Text und Handlungsempfehlung. Nicht für Suchmaschinen."""
    j = db.scalar(select(AudioJob).where(AudioJob.token == token))
    if not j or j.status != "done" or not (AUDIO_DIR / f"{token}.mp3").exists():
        raise HTTPException(404)
    data = {"title": "Dein MyPodcast", "description": "Deine persönliche Audio-Zusammenfassung vom Podcast Studio.", "canonical": seo.url("/mypodcast"), "robots": "noindex,nofollow"}
    srcs, seen = [], set()
    for c in json.loads(j.clips or "[]"):
        e = db.get(Episode, c.get("eid"))
        if e and e.id not in seen and e.podcast and e.permalink:
            seen.add(e.id)
            srcs.append({"title": e.title, "podcast": e.podcast.title, "url": f"/p/{e.podcast.slug}/{e.permalink}#t={int(c.get('start', 0))}"})
    r = public_render(request, "public_audio.html", db, data, job=j, srcs=srcs, summary_text=chatmod.clean_summary(j.summary), sections=_audio_sections(j))
    r.headers["X-Robots-Tag"] = "noindex"
    r.headers["Cache-Control"] = "private, no-store"
    return r


@app.get("/api/audio-jobs/next")
def api_audio_next(request: Request, db: Session = Depends(get_db)):
    """Für den Mac: der nächste Auftrag mit Einleitung und Ausschnittsliste. Hängende Aufträge (über 30 Minuten) werden wieder freigegeben."""
    if not _api_auth(request, db):
        return _DENY
    for j in db.scalars(select(AudioJob).where(AudioJob.status == "processing", AudioJob.claimed < now() - timedelta(minutes=30))):
        j.status = "pending"
    db.commit()
    j = db.scalar(select(AudioJob).where(AudioJob.status == "pending").order_by(AudioJob.id))
    if not j:
        return {"ok": True, "id": None}
    j.status, j.claimed = "processing", now()
    db.commit()
    base = str(request.base_url).rstrip("/")
    clips = [{**c, "audio_url": f"{base}/api/transcribe/{c['eid']}/audio"} for c in json.loads(j.clips or "[]")]
    out = {"ok": True, "id": j.id, "intro_url": f"{base}/api/audio-jobs/{j.id}/intro", "clips": clips}
    if (AUDIO_DIR / f"{j.token}-outro.mp3").exists():
        out["outro_url"] = f"{base}/api/audio-jobs/{j.id}/outro"
    if audio_ad(db)["on"]:  # Werbeclip zwischen Management Summary und den Originalen; der Mac lädt ihn bei jedem Auftrag neu
        out["ad_url"] = f"{base}/api/audio-ad"
    return out


@app.get("/api/audio-ad")
def api_audio_ad(request: Request, db: Session = Depends(get_db)):
    if not _api_auth(request, db):
        return _DENY
    if not audio_ad(db)["on"]:
        raise HTTPException(404)
    return FileResponse(AD_FILE, media_type="audio/mpeg")


@app.get("/api/audio-jobs/{jid}/intro")
def api_audio_intro(jid: int, request: Request, db: Session = Depends(get_db)):
    if not _api_auth(request, db):
        return _DENY
    j = db.get(AudioJob, jid)
    f = AUDIO_DIR / f"{j.token}-intro.mp3" if j else None
    if not j or not f.exists():
        raise HTTPException(404)
    return FileResponse(f, media_type="audio/mpeg")


@app.get("/api/audio-jobs/{jid}/outro")
def api_audio_outro(jid: int, request: Request, db: Session = Depends(get_db)):
    if not _api_auth(request, db):
        return _DENY
    j = db.get(AudioJob, jid)
    f = AUDIO_DIR / f"{j.token}-outro.mp3" if j else None
    if not j or not f.exists():
        raise HTTPException(404)
    return FileResponse(f, media_type="audio/mpeg")


@app.post("/api/audio-jobs/{jid}/result")
async def api_audio_result(jid: int, request: Request, db: Session = Depends(get_db)):
    """Der Mac liefert die fertige MP3 (Body). Das Portal speichert sie und schickt die Mail."""
    if not _api_auth(request, db):
        return _DENY
    j = db.get(AudioJob, jid)
    if not j or j.status != "processing":
        raise HTTPException(404)
    data = await request.body()
    if len(data) < 2000 or len(data) > 80 * 1024 * 1024:
        return JSONResponse({"ok": False, "error": "Datei unplausibel"}, status_code=422)
    (AUDIO_DIR / f"{j.token}.mp3").write_bytes(data)
    try:  # Abschnittszeiten für den Balken auf der Hörseite
        sec = json.loads(request.headers.get("x-sections") or "{}")
        if isinstance(sec.get("sections"), list) and sec["sections"]:
            j.sections = json.dumps({"sections": [{"id": str(x["id"])[:20], "label": str(x["label"])[:20], "start": float(x["start"])} for x in sec["sections"]][:30], "total": float(sec.get("total") or 0)})
    except Exception:
        pass
    j.status, j.done_at = "done", now()
    db.commit()
    cfg = audio_config(db)
    try:
        audioshare.send_result(get_setting(db, "brevo_api_key").strip(), get_setting(db, "brevo_sender_email").strip(),
                               get_setting(db, "brevo_sender_name").strip(), j.email, j.question, f"{config.BASE_URL}/audio/{j.token}", data, f"{config.BASE_URL}/audio/{j.token}.mp3")
        j.mailed_at, j.mail_error = now(), ""
    except Exception as ex:
        j.mail_error = str(ex)[:500]
    db.commit()
    return {"ok": True, "mailed": bool(j.mailed_at)}


@app.post("/api/audio-jobs/{jid}/release")
def api_audio_release(jid: int, request: Request, db: Session = Depends(get_db)):
    if not _api_auth(request, db):
        return _DENY
    j = db.get(AudioJob, jid)
    if j and j.status == "processing":
        j.status = "failed" if request.query_params.get("fail") else "pending"
        if j.status == "failed":
            j.error = "Zusammenschnitt auf dem Mac fehlgeschlagen"
        db.commit()
    return {"ok": True}


@app.post("/einstellungen/audio")
def settings_audio(audio_enabled: str = Form(""), elevenlabs_api_key: str = Form(""), elevenlabs_voice_id: str = Form(""),
                   brevo_api_key: str = Form(""), brevo_sender_email: str = Form(""), brevo_sender_name: str = Form(""),
                   brevo_list_id: str = Form("45"), brevo_newsletter_list_id: str = Form(""), brevo_doi_template_id: str = Form(""),
                   audio_limit_visitor: str = Form("3"), audio_limit_total: str = Form("40"),
                   user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not user.is_admin:
        raise HTTPException(403)
    set_setting(db, "audio_enabled", "1" if audio_enabled else "0")
    for k, v in (("elevenlabs_api_key", elevenlabs_api_key), ("brevo_api_key", brevo_api_key)):
        if v.strip():  # leere Felder lassen den gespeicherten Schlüssel unverändert
            set_setting(db, k, v.strip())
    num = lambda v, d: v.strip() if v.strip().isdigit() else d
    for k, v in (("elevenlabs_voice_id", elevenlabs_voice_id.strip()), ("brevo_sender_email", brevo_sender_email.strip()),
                 ("brevo_sender_name", brevo_sender_name.strip()), ("brevo_list_id", num(brevo_list_id, "45")),
                 ("brevo_newsletter_list_id", num(brevo_newsletter_list_id, "")), ("brevo_doi_template_id", num(brevo_doi_template_id, "")),
                 ("audio_limit_visitor", num(audio_limit_visitor, "3")), ("audio_limit_total", num(audio_limit_total, "40"))):
        set_setting(db, k, v)
    return go("/einstellungen", msg="Audio-Einstellungen gespeichert.")


@app.post("/einstellungen/audio-werbung")
def settings_audio_ad(ad_on: str = Form(""), ad_file: UploadFile | None = File(None), user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Werbeclip für die Audio-Zusammenfassung: hochladen oder ersetzen, aktiv oder passiv schalten."""
    if not user.is_admin:
        raise HTTPException(403)
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    msg = "Werbeclip-Einstellung gespeichert."
    if ad_file is not None and ad_file.filename:
        if Path(ad_file.filename).suffix.lower() not in (".mp3", ".wav", ".m4a"):
            return go("/einstellungen", msg="Bitte eine MP3-, WAV- oder M4A-Datei wählen.")
        tmp = AUDIO_DIR / "werbung.upload"
        n = save_upload(ad_file, tmp, 20)
        if n < 2000:
            tmp.unlink(missing_ok=True)
            return go("/einstellungen", msg="Die Datei ist zu klein oder leer.")
        tmp.replace(AD_FILE)  # der Mac wandelt jedes Format selbst um
        set_setting(db, "audio_ad_name", Path(ad_file.filename).name[:120])
        set_setting(db, "audio_ad_updated", now().strftime("%Y-%m-%d %H:%M"))
        msg = "Werbeclip gespeichert. Er gilt ab dem nächsten Zusammenschnitt."
    set_setting(db, "audio_ad_on", "1" if ad_on else "0")
    return go("/einstellungen", msg=msg)


@app.post("/einstellungen/audio-werbung-entfernen")
def settings_audio_ad_remove(user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not user.is_admin:
        raise HTTPException(403)
    AD_FILE.unlink(missing_ok=True)
    set_setting(db, "audio_ad_name", "")
    return go("/einstellungen", msg="Werbeclip entfernt.")


@app.get("/einstellungen/audio-werbung.mp3")
def settings_audio_ad_play(user: User = Depends(current_user)):
    if not user.is_admin or not AD_FILE.exists():
        raise HTTPException(404)
    return FileResponse(AD_FILE, media_type="audio/mpeg")


@app.get("/p/{slug}", response_class=HTMLResponse)
def public_page(request: Request, slug: str, db: Session = Depends(get_db)):
    p = public_podcast(db, slug)
    eps = feed.published_episodes(p)
    crumbs = seo.breadcrumb_ld([(site_info(db)["name"], seo.url("/")), (p.title, feed.page_url(p))])
    data = {"title": seo.page_title(seo.page_title(seo.kurzname(p.title), "Podcast von Gerald Lembke", " – "), p.subtitle or "", ": "),
            "description": seo.short(p.description or p.subtitle or p.title), "canonical": feed.page_url(p),
            "image": feed.cover_url(p), "jsonld": seo.graph(seo.podcast_ld(p, eps), seo.person_ld(), seo.org_ld(site_info(db)["name"]), crumbs),
            "markdown": feed.page_url(p) + "/podcast.md", "feeds": [(seo.url(f"/feed/{p.slug}.xml"), p.title)]}
    long = len(eps) > hubs.ARCHIVE_ABOVE
    return public_render(request, "public_podcast.html", db, data, lang=p.language, podcast=p,
                         episodes=eps[:hubs.RECENT] if long else eps, total=len(eps), years=hubs.years(eps) if long else [])


@app.get("/p/{slug}/archiv/{year}", response_class=HTMLResponse)
def public_archive(request: Request, slug: str, year: int, db: Session = Depends(get_db)):
    p = public_podcast(db, slug)
    eps = [e for e in feed.published_episodes(p) if e.publish_at.year == year]
    if not eps:
        raise HTTPException(404)
    page = f"{feed.page_url(p)}/archiv/{year}"
    crumbs = seo.breadcrumb_ld([(site_info(db)["name"], seo.url("/")), (p.title, feed.page_url(p)), (f"Folgen {year}", page)])
    coll = seo.collection_ld(f"{p.title}: Folgen aus {year}", page, [(e.title, feed.page_url(p, e)) for e in eps])
    data = {"title": f"{seo.kurzname(p.title)}: {len(eps)} Folgen aus {year}",
            "description": seo.short(f"Alle {len(eps)} Folgen von {p.title} aus dem Jahr {year} mit Beschreibung, Kapiteln und Transkript. " + (p.subtitle or "")),
            "canonical": page, "jsonld": seo.graph(coll, crumbs)}
    return public_render(request, "public_archive.html", db, data, lang=p.language, podcast=p, episodes=eps, year=year,
                         years=hubs.years(feed.published_episodes(p)))


@app.get("/themen", response_class=HTMLResponse)
def public_topics(request: Request, db: Session = Depends(get_db)):
    live = hubs.live_topics(live_podcasts(db))
    if not live:
        raise HTTPException(404)
    crumbs = seo.breadcrumb_ld([(site_info(db)["name"], seo.url("/")), ("Themen", seo.url("/themen"))])
    coll = seo.collection_ld("Themen der Podcasts", seo.url("/themen"), [(t["title"], seo.url("/themen/" + t["slug"])) for t, _ in live])
    data = {"title": "Podcast-Themen: KI, Digitale Transformation, Führung",
            "description": "Alle Themen im Überblick: " + ", ".join(t["title"] for t, _ in live) + ". Jedes Thema führt zu den passenden Podcast-Folgen.",
            "canonical": seo.url("/themen"), "jsonld": seo.graph(coll, crumbs)}
    hidden = {"marketing", "lernen-und-bildung", "digitale-fitness"}
    cards = [{"href": "/themen/" + t["slug"], "title": t["title"], "intro": t["intro"], "count": len(items), "p": items[0][0], "e": items[0][1]}
             for t, items in live if t["slug"] not in hidden]
    for p, eps in live_podcasts(db):
        if p.slug == "tuerspalt":
            newest = max(eps, key=lambda e: e.publish_at)
            cards.insert(min(3, len(cards)), {"href": "/p/" + p.slug, "title": p.title, "intro": "Der Podcast von Gerald Lembke und der Psychologin Sonja über Glück und Beziehungen.",
                                              "count": len(eps), "p": p, "e": newest})
    return public_render(request, "public_topics.html", db, data, cards=cards)


@app.get("/themen/{slug}", response_class=HTMLResponse)
def public_topic(request: Request, slug: str, db: Session = Depends(get_db)):
    pods = live_podcasts(db)
    hit = next(((t, items) for t, items in hubs.live_topics(pods) if t["slug"] == slug), None)
    if not hit:
        raise HTTPException(404)
    t, items = hit
    page = seo.url("/themen/" + slug)
    crumbs = seo.breadcrumb_ld([(site_info(db)["name"], seo.url("/")), ("Themen", seo.url("/themen")), (t["title"], page)])
    coll = seo.collection_ld(f"{t['title']}: Podcast-Folgen", page, [(e.title, feed.page_url(p, e)) for p, e in items])
    data = {"title": seo.page_title(f"{t['title']}: {len(items)} Podcast-Folgen", "Gerald Lembke"),
            "description": seo.short(t["intro"] + f" {len(items)} Folgen mit Transkript."), "canonical": page,
            "jsonld": seo.graph(coll, crumbs)}
    others = [x for x, _ in hubs.live_topics(pods) if x["slug"] != slug]
    counts: dict[int, dict] = {}
    for p, _e in items:
        counts.setdefault(p.id, {"p": p, "n": 0})["n"] += 1
    covers = sorted(counts.values(), key=lambda c: -c["n"])   # Podcasts mit den meisten Folgen zu diesem Thema zuerst
    return public_render(request, "public_topic.html", db, data, topic=t, items=items, others=others, covers=covers,
                         keynotes=keynotes.for_topic(slug))


def _frage_nach_id(db: Session, qid: str):
    qs = hubs.questions(live_podcasts(db))
    return next((q for q in qs if q["id"] == qid and q["answer"]), None)


@app.api_route("/fragen/{qid}/karte.png", methods=["GET", "HEAD"])
def frage_karte(qid: str, db: Session = Depends(get_db)):
    q = _frage_nach_id(db, qid)
    if not q:
        raise HTTPException(404)
    from . import sharecard
    return Response(sharecard.card_png(q["q"], q["answer"]), media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.api_route("/fragen/{qid}", methods=["GET", "HEAD"], response_class=HTMLResponse)
def frage_einzeln(request: Request, qid: str, db: Session = Depends(get_db)):
    """Teilbare Einzelseite einer Antwort: liefert LinkedIn & Co. Titel, Text und Bild. Nicht für Suchmaschinen gedacht."""
    q = _frage_nach_id(db, qid)
    if not q:
        raise HTTPException(404)
    page = seo.url(f"/fragen/{qid}")
    data = {"title": seo.page_title(q["q"], "Podcast Studio"), "description": seo.short(q["answer"], 200), "canonical": page,
            "image": seo.url(f"/fragen/{qid}/karte.png"), "robots": "noindex,follow", "jsonld": ""}
    return public_render(request, "public_question.html", db, data, q=q, link=f"{feed.page_url(q['podcast'], q['episode'])}#t={q['t']}")


@app.get("/mypodcast", response_class=HTMLResponse)
def public_mypodcast(request: Request, frage: str = "", db: Session = Depends(get_db)):
    pods = live_podcasts(db)
    cc = chat_config(db)
    if not (cc["enabled"] and pods):
        raise HTTPException(404)
    page = seo.url("/mypodcast")
    n_eps = sum(len(eps) for _, eps in pods)
    crumbs = seo.breadcrumb_ld([(site_info(db)["name"], seo.url("/")), ("MyPodcast", page)])
    web = {"@type": "WebPage", "@id": page + "#webpage", "url": page, "name": "MyPodcast: Dein persönlicher Podcast aus Geralds Wissen",
           "description": "Stelle eine Frage und erhalte per E-Mail eine gesprochene Zusammenfassung mit Originalstellen aus allen Podcasts von Prof. Dr. Gerald Lembke.",
           "inLanguage": "de", "isPartOf": {"@id": seo.url("/#website")}, "breadcrumb": {"@id": page + "#breadcrumb"}}
    crumbs["@id"] = page + "#breadcrumb"
    data = {"title": "MyPodcast: Dein persönlicher Podcast aus Geralds Wissen",
            "description": f"Frage stellen, Audio erhalten: MyPodcast fasst die Antwort aus {n_eps} Folgen von Prof. Dr. Gerald Lembke zusammen, gesprochen und mit Originalstellen, per E-Mail.",
            "canonical": page, "jsonld": seo.graph(web, crumbs)}
    # /mypodcast?frage=<id>: Frage von der Startseite oder der Fragenseite ist schon eingetragen
    q = next((x for x in hubs.questions(pods) if x["id"] == frage), None) if frage else None
    link = f"{feed.page_url(q['podcast'], q['episode'])}#t={q['t']}" if q else ""
    return public_render(request, "public_mypodcast.html", db, data, n_eps=n_eps, n_pods=len(pods), suggestions=cc["suggestions"][:4], q=q, link=link)


@app.get("/fragen", response_class=HTMLResponse)
def public_questions(request: Request, db: Session = Depends(get_db)):
    pods = live_podcasts(db)
    qs = hubs.questions(pods)
    if not qs:
        raise HTTPException(404)
    page = seo.url("/fragen")
    qs.sort(key=lambda q: (q["episode"].publish_at, q["episode"].id), reverse=True)  # stabil: Kapitelreihenfolge bleibt
    answered = [q for q in qs if q["answer"]]
    open_qs = [q for q in qs if not q["answer"]]
    for q in answered:
        q["share"] = quote(seo.url(f"/fragen/{q['id']}"), safe="")
    groups, seen = [], {}
    for q in answered:
        key = q["topic"]["slug"] if q["topic"] else "weitere"
        if key not in seen:
            seen[key] = {"slug": key, "topic": q["topic"], "title": q["topic"]["title"] if q["topic"] else "Weitere Fragen", "qs": []}
            groups.append(seen[key])
        seen[key]["qs"].append(q)
    groups.sort(key=lambda g: (g["topic"] is None, -len(g["qs"])))
    pod_list = [p for p, _ in pods if any(q["podcast"].id == p.id for q in qs)]
    link = lambda q: f"{feed.page_url(q['podcast'], q['episode'])}#t={q['t']}"
    crumbs = seo.breadcrumb_ld([(site_info(db)["name"], seo.url("/")), ("Fragen", page)])
    coll = seo.collection_ld("Fragen aus den Podcasts", page, [(q["q"], link(q)) for q in qs])
    nodes = [coll, crumbs]
    if answered:
        nodes.append(seo.faq_ld(page, [(q["q"], q["answer"], link(q)) for q in answered]))
    data = {"title": "Fragen zu KI, Digitalisierung und Lernen | Podcast Studio",
            "description": f"{len(answered)} Fragen zu KI, Digitalisierung und Lernen mit kurzer Antwort von Prof. Dr. Gerald Lembke und Team. Jede Antwort führt an die Stelle im Podcast.",
            "canonical": page, "jsonld": seo.graph(*nodes)}
    return public_render(request, "public_questions.html", db, data, groups=groups, open_qs=open_qs, pod_list=pod_list,
                         total=len(qs), answered=len(answered))


@app.get("/p/{slug}/podcast.md")
def public_podcast_md(slug: str, db: Session = Depends(get_db)):
    p = public_podcast(db, slug)
    return Response(seo.podcast_markdown(p, feed.published_episodes(p)), media_type="text/markdown; charset=utf-8",
                    headers={"Cache-Control": "public, max-age=300"})


@app.get("/p/{slug}/{perma}", response_class=HTMLResponse)
def public_episode_page(request: Request, slug: str, perma: str, db: Session = Depends(get_db)):
    p = public_podcast(db, slug)
    e = public_episode(db, p, perma)
    page = feed.page_url(p, e)
    crumbs = seo.breadcrumb_ld([(site_info(db)["name"], seo.url("/")), (p.title, feed.page_url(p)), (e.title, page)])
    chapters = e.final_chapters
    data = {"title": seo.page_title(e.seo_title or e.title, seo.kurzname(p.title)), "canonical": page, "og_type": "article",
            "description": seo.meta_description(p, e),
            "image": feed.cover_url(p, e) or feed.cover_url(p), "published": seo.iso(e.publish_at),
            "jsonld": seo.graph(seo.episode_ld(p, e), seo.person_ld(), crumbs), "markdown": page + "/episode.md",
            "feeds": [(seo.url(f"/feed/{p.slug}.xml"), p.title)]}
    alle = feed.published_episodes(p)
    more = [x for x in alle if x.id != e.id][:5]
    pos = next((i for i, x in enumerate(alle) if x.id == e.id), None)
    next_ep = alle[pos - 1] if pos else None   # nächste Folge = die neuere (die Liste beginnt mit der neuesten)
    return public_render(request, "public_episode.html", db, data, lang=p.language, podcast=p, episode=e, next_ep=next_ep,
                         chapters=chapters, paras=seo.paragraphs(e.final_segments), more=more,
                         topics=hubs.topics_of(e, live_podcasts(db)), keynotes=keynotes.for_episode(e))


@app.get("/p/{slug}/{perma}/teilen/{net}")
def public_episode_share(slug: str, perma: str, net: str, db: Session = Depends(get_db)):
    from urllib.parse import quote
    p = public_podcast(db, slug)
    e = public_episode(db, p, perma)
    page = quote(feed.page_url(p, e), safe="")
    txt = quote(f"{e.title} – {p.title}", safe="")
    targets = {
        "whatsapp": f"https://wa.me/?text={txt}%20{page}",
        "linkedin": f"https://www.linkedin.com/sharing/share-offsite/?url={page}",
    }
    if net not in targets:
        raise HTTPException(404)
    return RedirectResponse(targets[net], status_code=302, headers={"Cache-Control": "no-store"})


@app.get("/p/{slug}/{perma}/episode.md")
def public_episode_md(slug: str, perma: str, db: Session = Depends(get_db)):
    p = public_podcast(db, slug)
    return Response(seo.episode_markdown(p, public_episode(db, p, perma)), media_type="text/markdown; charset=utf-8",
                    headers={"Cache-Control": "public, max-age=300"})


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return FileResponse(Path(__file__).parent / "static" / "favicon.ico", media_type="image/x-icon",
                        headers={"Cache-Control": "public, max-age=604800"})


@app.get("/robots.txt")
def robots():
    return PlainTextResponse(seo.robots_txt(), headers={"Cache-Control": "public, max-age=3600"})


@app.get("/sitemap.xml")
def sitemap(db: Session = Depends(get_db)):
    return Response(seo.sitemap_xml(live_podcasts(db)), media_type="application/xml; charset=utf-8",
                    headers={"Cache-Control": "public, max-age=900"})


@app.get("/llms.txt")
def llms(db: Session = Depends(get_db)):
    site = site_info(db)
    return PlainTextResponse(seo.llms_txt(site["name"], site["intro"], live_podcasts(db), site["about"]), media_type="text/plain; charset=utf-8",
                             headers={"Cache-Control": "public, max-age=900"})


@app.get("/llms-full.txt")
def llms_full(db: Session = Depends(get_db)):
    return PlainTextResponse(seo.llms_full(live_podcasts(db)), media_type="text/plain; charset=utf-8",
                             headers={"Cache-Control": "public, max-age=900"})


@app.get("/indexnow-{key}.txt")
def indexnow_file(key: str):
    if key != seo.indexnow_key():
        raise HTTPException(404)
    return PlainTextResponse(key)


@app.get("/impressum", response_class=HTMLResponse)
def impressum(request: Request, db: Session = Depends(get_db)):
    data = {"title": "Impressum – " + site_info(db)["name"], "description": "Impressum", "canonical": seo.url("/impressum"),
            "robots": "noindex,follow"}
    return public_render(request, "public_legal.html", db, data, heading="Impressum", text=get_setting(db, "impressum") or legal.IMPRESSUM)


@app.get("/datenschutz", response_class=HTMLResponse)
def datenschutz(request: Request, db: Session = Depends(get_db)):
    data = {"title": "Datenschutz – " + site_info(db)["name"], "description": "Datenschutzerklärung",
            "canonical": seo.url("/datenschutz"), "robots": "noindex,follow"}
    return public_render(request, "public_legal.html", db, data, heading="Datenschutz", text=get_setting(db, "datenschutz") or legal.DATENSCHUTZ)


@app.get("/p/{slug}/{perma}/transcript.vtt")
def public_vtt(slug: str, perma: str, db: Session = Depends(get_db)):
    p = public_podcast(db, slug)
    return Response(feed.transcript_vtt(public_episode(db, p, perma).final_segments), media_type="text/vtt; charset=utf-8")


@app.get("/p/{slug}/{perma}/transcript.srt")
def public_srt(slug: str, perma: str, db: Session = Depends(get_db)):
    p = public_podcast(db, slug)
    return Response(feed.transcript_srt(public_episode(db, p, perma).final_segments), media_type="application/x-subrip; charset=utf-8")


@app.get("/p/{slug}/{perma}/chapters.json")
def public_chapters(slug: str, perma: str, db: Session = Depends(get_db)):
    p = public_podcast(db, slug)
    e = public_episode(db, p, perma)
    return JSONResponse(feed.chapters_json(e), media_type="application/json+chapters")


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
        body = feed.transcript_srt(e.final_segments) if fmt == "srt" else feed.transcript_vtt(e.final_segments)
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
    orgs = [(o, len(o.podcasts)) for o in db.scalars(select(Organization).order_by(Organization.name))] if user.is_admin else []
    return render(request, "settings.html", base_url=config.BASE_URL, own_ips=get_setting(db, "stats_own_ips"), my_ip=client_ip(request), has_op3_token=bool(get_setting(db, "op3_token")), orgs=orgs, orgpub={o.id: org_public(db, o) for o, _ in orgs}, web={**{k: get_setting(db, k) for k in ("site_name","site_intro","site_meta","google_verify","bing_verify","impressum","datenschutz")}, "site_about": get_setting(db, "site_about") or DEFAULT_ABOUT}, audiojobs=list(db.scalars(select(AudioJob).order_by(AudioJob.id.desc()).limit(8))), audiocfg={**audio_config(db), "ad": audio_ad(db), "has_eleven": bool(get_setting(db, "elevenlabs_api_key")), "has_brevo": bool(get_setting(db, "brevo_api_key")), "on": get_setting(db, "audio_enabled", "1") != "0", "sender": get_setting(db, "brevo_sender_email"), "sender_name": get_setting(db, "brevo_sender_name"), "nl_list": get_setting(db, "brevo_newsletter_list_id"), "doi": get_setting(db, "brevo_doi_template_id")}, chatcfg={**chat_config(db), "on": get_setting(db, "chat_enabled", "1") != "0", "suggestions_text": get_setting(db, "chat_suggestions") or DEFAULT_SUGGESTIONS}, key_hint=("…" + key[-4:]) if key else "", model=get_setting(db, "ai_model", "claude-sonnet-5-5"),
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


@app.post("/einstellungen/op3")
def settings_op3(token: str = Form(""), remove: str = Form(""), user: User = Depends(current_user),
                 db: Session = Depends(get_db)):
    if not user.is_admin:
        raise HTTPException(403)
    if remove:
        set_setting(db, "op3_token", "")
        return go("/einstellungen", msg="OP3-Schlüssel entfernt.")
    if not token.strip():
        return go("/einstellungen", msg="Kein Schlüssel eingetragen. Es wurde nichts geändert.")
    set_setting(db, "op3_token", token.strip())
    return go("/einstellungen", msg="OP3-Schlüssel gespeichert.")


@app.post("/einstellungen/eigene-ips")
def settings_own_ips(request: Request, ips: str = Form(""), add_current: str = Form(""), user: User = Depends(current_user),
                     db: Session = Depends(get_db)):
    if not user.is_admin:
        raise HTTPException(403)
    items = [x for x in re.split(r"[\s,;]+", ips) if x.strip()]
    if add_current and client_ip(request) and client_ip(request) not in items:
        items.append(client_ip(request))
    set_setting(db, "stats_own_ips", "\n".join(dict.fromkeys(items)))
    return go("/einstellungen", msg="Eigene IP-Adressen gespeichert. Ihre Aufrufe zählen ab jetzt nicht mehr.")


@app.post("/einstellungen/website")
def settings_website(site_name: str = Form(""), site_intro: str = Form(""), site_meta: str = Form(""), site_about: str = Form(""), google_verify: str = Form(""),
                     bing_verify: str = Form(""), impressum: str = Form(""), datenschutz: str = Form(""),
                     user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not user.is_admin:
        raise HTTPException(403)
    for k, v in (("site_name", site_name), ("site_intro", site_intro), ("site_meta", site_meta), ("site_about", site_about), ("google_verify", google_verify),
                 ("bing_verify", bing_verify), ("impressum", impressum), ("datenschutz", datenschutz)):
        set_setting(db, k, v.strip())
    return go("/einstellungen", msg="Website-Angaben gespeichert.")


@app.post("/einstellungen/chat")
def settings_chat(chat_enabled: str = Form(""), chat_model: str = Form(""), chat_limit_visitor: str = Form("10"),
                  chat_limit_total: str = Form("300"), chat_suggestions: str = Form(""),
                  user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not user.is_admin:
        raise HTTPException(403)
    set_setting(db, "chat_enabled", "1" if chat_enabled else "0")
    set_setting(db, "chat_model", chat_model.strip())
    set_setting(db, "chat_limit_visitor", chat_limit_visitor.strip() if chat_limit_visitor.strip().isdigit() else "10")
    set_setting(db, "chat_limit_total", chat_limit_total.strip() if chat_limit_total.strip().isdigit() else "300")
    set_setting(db, "chat_suggestions", chat_suggestions.strip())
    return go("/einstellungen", msg="Chat-Einstellungen gespeichert.")


@app.post("/einstellungen/organisation-neu")
def org_new(name: str = Form(...), user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not user.is_admin:
        raise HTTPException(403)
    name = name.strip()
    if not name:
        return go("/einstellungen", err="Bitte einen Namen eingeben.")
    if db.scalar(select(func.count()).select_from(Organization).where(func.lower(Organization.name) == name.lower())):
        return go("/einstellungen", err="Diese Organisation gibt es schon.")
    o = Organization(name=name)
    db.add(o)
    db.flush()
    db.add(Membership(user_id=user.id, org_id=o.id, role="owner"))
    db.commit()
    return go("/einstellungen", msg=f"Organisation „{name}“ angelegt.")


@app.post("/einstellungen/organisation-umbenennen")
def org_rename(org_id: int = Form(...), name: str = Form(...), user: User = Depends(current_user),
               db: Session = Depends(get_db)):
    if not user.is_admin:
        raise HTTPException(403)
    o = db.get(Organization, org_id)
    if not o or not name.strip():
        return go("/einstellungen", err="Das hat nicht geklappt.")
    o.name = name.strip()
    db.commit()
    return go("/einstellungen", msg="Umbenannt.")


@app.post("/einstellungen/organisation-oeffentlich")
def org_public_save(org_id: int = Form(...), title: str = Form(""), text: str = Form(""), visible: str = Form(""),
                    user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not user.is_admin:
        raise HTTPException(403)
    o = db.get(Organization, org_id)
    if not o:
        return go("/einstellungen", err="Das hat nicht geklappt.")
    set_setting(db, f"org_{o.id}_visible", "1" if visible else "0")
    set_setting(db, f"org_{o.id}_title", title.strip())
    set_setting(db, f"org_{o.id}_text", text.strip())
    return go("/einstellungen", msg=f"Öffentliche Angaben für „{o.name}“ gespeichert.")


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
