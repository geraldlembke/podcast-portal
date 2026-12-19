"""Import eines bestehenden Podcasts aus seinem RSS-Feed (zum Beispiel von Podigee).

Übernommen werden: Podcast-Angaben, Cover, alle Folgen mit Audio, Titel, Untertitel, Beschreibung, Shownotes,
Nummer, Staffel, Typ, Veröffentlichungsdatum, Folgen-GUID, Cover, Kapitel und Transkripte.
Die GUID bleibt gleich, damit Spotify, Apple und Amazon die Folgen nach dem Umzug nicht doppelt zeigen.
"""
import html as _html
import ipaddress
import json
import re
import shutil
import socket
import subprocess
import threading
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlparse, urljoin

import httpx
from defusedxml import ElementTree as ET
from sqlalchemy import select

from . import config, audio
from .db import SessionLocal
from .models import Podcast, Episode, now

NS = {"itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd", "content": "http://purl.org/rss/1.0/modules/content/",
      "podcast": "https://podcastindex.org/namespace/1.0", "atom": "http://www.w3.org/2005/Atom"}
MAX_FILE_MB = 1500

_lock = threading.Lock()
STATE: dict[int, dict] = {}


class ImportError_(RuntimeError):
    pass


# ---------------- Netz ----------------
def _check_host(url: str):
    """Nur öffentliche Adressen abrufen, damit der Server nicht auf interne Dienste zugreift."""
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ImportError_("Bitte eine Adresse mit http:// oder https:// angeben.")
    try:
        infos = socket.getaddrinfo(u.hostname, None)
    except OSError:
        raise ImportError_(f"Die Adresse {u.hostname} ist nicht erreichbar.")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise ImportError_("Diese Adresse ist nicht öffentlich und wird nicht abgerufen.")


def _client() -> httpx.Client:
    return httpx.Client(follow_redirects=True, timeout=httpx.Timeout(60, connect=20),
                        headers={"User-Agent": "PodcastPortal-Import/1.0"},
                        event_hooks={"request": [lambda r: _check_host(str(r.url))]})


def fetch_bytes(url: str, limit_mb: int = 20) -> bytes:
    with _client() as c, c.stream("GET", url) as r:
        if r.status_code >= 400:
            raise ImportError_(f"{url} antwortet mit Fehler {r.status_code}.")
        data = bytearray()
        for chunk in r.iter_bytes():
            data += chunk
            if len(data) > limit_mb * 1024 * 1024:
                raise ImportError_("Die Datei ist zu groß.")
        return bytes(data)


def fetch_file(url: str, dest: Path) -> int:
    size = 0
    with _client() as c, c.stream("GET", url) as r:
        if r.status_code >= 400:
            raise ImportError_(f"Audio nicht abrufbar (Fehler {r.status_code}).")
        with open(dest, "wb") as f:
            for chunk in r.iter_bytes(1024 * 1024):
                size += len(chunk)
                if size > MAX_FILE_MB * 1024 * 1024:
                    raise ImportError_("Die Audiodatei ist größer als 1,5 GB.")
                f.write(chunk)
    return size


# ---------------- Umwandlung ----------------
def html_to_text(s: str) -> str:
    """Einfaches HTML in lesbaren Text mit Listenstrichen und Absätzen umwandeln."""
    if not s:
        return ""
    s = re.sub(r"(?is)<(script|style).*?</\1>", "", s)
    s = re.sub(r"(?is)<a\s[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>",
               lambda m: m.group(2) if re.sub(r"<[^>]+>", "", m.group(2)).strip() == m.group(1) else f"{m.group(2)} ({m.group(1)})", s)
    s = re.sub(r"(?i)<li[^>]*>", "\n- ", s)
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    s = re.sub(r"(?i)</(p|div|h[1-6]|ul|ol|blockquote)>", "\n\n", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = _html.unescape(s).replace("\xa0", " ")
    s = re.sub(r"[ \t]+\n", "\n", s)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


def _txt(el, path):
    x = el.find(path, NS)
    return (x.text or "").strip() if x is not None and x.text else ""


def _int(s):
    try:
        return int(str(s).strip())
    except (TypeError, ValueError):
        return None


def _bool(s) -> bool:
    return str(s).strip().lower() in ("true", "yes", "explicit")


def _date(s: str) -> datetime | None:
    try:
        d = parsedate_to_datetime(s)
    except (TypeError, ValueError):
        return None
    if d.tzinfo:
        d = d.astimezone(timezone.utc).replace(tzinfo=None)
    return d


def _secs(s: str) -> float | None:
    """„1:02:03“, „12:30“ oder „95“ in Sekunden."""
    try:
        t = 0.0
        for p in s.strip().split(":"):
            t = t * 60 + float(p.replace(",", "."))
        return t
    except ValueError:
        return None


def parse_cues(text: str) -> list[dict]:
    """WebVTT oder SRT in Abschnitte [{start, end, text}] zerlegen."""
    segs = []
    for block in re.split(r"\n\s*\n", text.replace("\r", "").strip()):
        lines = [l for l in block.split("\n") if l.strip()]
        for i, l in enumerate(lines):
            m = re.match(r"\s*([\d:.,]+)\s*-->\s*([\d:.,]+)", l)
            if m:
                body = " ".join(re.sub(r"<[^>]+>", "", x).strip() for x in lines[i + 1:]).strip()
                a, b = _secs(m.group(1)), _secs(m.group(2))
                if body and a is not None and b is not None:
                    segs.append({"start": a, "end": b, "text": body})
                break
    return segs


def parse_json_transcript(data: dict) -> list[dict]:
    segs = []
    for s in data.get("segments", []):
        body = (s.get("body") or "").strip()
        if body:
            segs.append({"start": float(s.get("startTime", 0)), "end": float(s.get("endTime", 0)), "text": body})
    return segs


def parse_feed(xml: bytes) -> tuple[dict, list[dict]]:
    try:
        root = ET.fromstring(xml)
    except Exception:
        raise ImportError_("Das ist kein gültiger Podcast-Feed (kein lesbares XML).")
    ch = root.find("channel")
    if ch is None:
        raise ImportError_("Das ist kein Podcast-Feed (kein <channel>).")
    img = ch.find("itunes:image", NS)
    cat = ch.find("itunes:category", NS)
    owner = ch.find("itunes:owner", NS)
    info = {
        "title": _txt(ch, "title"), "subtitle": _txt(ch, "itunes:subtitle"),
        "description": html_to_text(_txt(ch, "itunes:summary") or _txt(ch, "description")),
        "author": _txt(ch, "itunes:author"), "owner_email": _txt(owner, "itunes:email") if owner is not None else "",
        "language": _txt(ch, "language")[:2].lower(), "website": _txt(ch, "link"), "copyright": _txt(ch, "copyright"),
        "explicit": _bool(_txt(ch, "itunes:explicit")), "type": _txt(ch, "itunes:type"),
        "keywords": _txt(ch, "itunes:keywords"), "category": cat.get("text", "") if cat is not None else "",
        "cover": (img.get("href") if img is not None else "") or _txt(ch, "image/url"),
    }
    items = []
    for it in ch.findall("item"):
        enc = it.find("enclosure")
        iimg = it.find("itunes:image", NS)
        guid = _txt(it, "guid") or (enc.get("url") if enc is not None else "")
        trans = [(t.get("url"), (t.get("type") or "").lower()) for t in it.findall("podcast:transcript", NS) if t.get("url")]
        chap = it.find("podcast:chapters", NS)
        items.append({
            "guid": guid, "title": _txt(it, "title"), "subtitle": _txt(it, "itunes:subtitle"),
            "summary": html_to_text(_txt(it, "itunes:summary")),
            "description": html_to_text(_txt(it, "description")),
            "content": html_to_text(_txt(it, "content:encoded")),
            "audio": enc.get("url") if enc is not None else "", "date": _date(_txt(it, "pubDate")),
            "number": _int(_txt(it, "itunes:episode")), "season": _int(_txt(it, "itunes:season")),
            "type": (_txt(it, "itunes:episodeType") or "full").lower(), "explicit": _bool(_txt(it, "itunes:explicit")),
            "author": _txt(it, "itunes:author"), "keywords": _txt(it, "itunes:keywords"), "link": _txt(it, "link"),
            "cover": iimg.get("href") if iimg is not None else "",
            "transcripts": trans, "chapters": chap.get("url") if chap is not None else "",
        })
    return info, items


def _save_cover(data: bytes, dest: Path) -> bool:
    tmp = dest.with_suffix(".src")
    tmp.write_bytes(data)
    try:
        r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(tmp), "-q:v", "2", "-frames:v", "1", str(dest)],
                           capture_output=True)
        return r.returncode == 0 and dest.exists()
    finally:
        tmp.unlink(missing_ok=True)


def _pick_transcript(trans: list[tuple[str, str]]) -> tuple[str, str] | None:
    for want in ("vtt", "srt", "json"):
        for url, typ in trans:
            if want in typ or url.lower().split("?")[0].endswith("." + want):
                return url, want
    return None


def _unique_permalink(db, pid: int, base: str) -> str:
    from .main import slugify
    base, i, perma = slugify(base), 2, slugify(base)
    taken = set(db.scalars(select(Episode.permalink).where(Episode.podcast_id == pid)))
    while perma in taken:
        perma, i = f"{base}-{i}", i + 1
    return perma


# ---------------- Ablauf ----------------
def _log(pid: int, msg: str):
    STATE[pid]["log"].append(msg)
    STATE[pid]["log"] = STATE[pid]["log"][-200:]


def start_state(pid: int, url: str):
    STATE[pid] = {"status": "running", "url": url, "total": 0, "done": 0, "new": 0, "skipped": 0, "failed": 0,
                  "log": [], "started": now(), "finished": None}


def run_import(pid: int, url: str, publish: bool = True):
    """Läuft im Hintergrund. Jede Folge einzeln: ein Fehler stoppt nicht den Rest."""
    if STATE.get(pid, {}).get("status") != "running":
        start_state(pid, url)
    st = STATE[pid]
    with _lock, SessionLocal() as db:
        try:
            p = db.get(Podcast, pid)
            _log(pid, "Feed wird geladen …")
            info, items = parse_feed(fetch_bytes(url, 30))
            st["total"] = len(items)
            _log(pid, f"{len(items)} Folgen im Feed gefunden.")
            _apply_podcast(db, p, info, url)
            items.sort(key=lambda i: i["date"] or datetime(1970, 1, 1))
            next_no = 0
            for n, it in enumerate(items, 1):
                label = it["title"] or it["guid"] or f"Folge {n}"
                try:
                    res = _import_episode(db, p, it, publish, n)
                    st["new" if res == "new" else "skipped"] += 1
                    _log(pid, f"{'Übernommen' if res == 'new' else 'Schon vorhanden'}: {label}")
                except Exception as ex:
                    db.rollback()
                    st["failed"] += 1
                    _log(pid, f"FEHLER bei „{label}“: {str(ex)[:200]}")
                st["done"] = n
            st["status"] = "done"
            _log(pid, f"Fertig: {st['new']} übernommen, {st['skipped']} schon vorhanden, {st['failed']} mit Fehler.")
        except ImportError_ as ex:
            st["status"] = "error"
            _log(pid, f"FEHLER: {ex}")
        except Exception as ex:
            st["status"] = "error"
            _log(pid, f"FEHLER: {str(ex)[:300]}")
        finally:
            st["finished"] = now()


def _apply_podcast(db, p: Podcast, info: dict, feed_url: str):
    """Leere Felder des Podcasts füllen. Was du schon eingetragen hast, bleibt."""
    for field, key in (("subtitle", "subtitle"), ("description", "description"), ("author", "author"),
                       ("owner_email", "owner_email"), ("website", "website"), ("copyright", "copyright"),
                       ("keywords", "keywords"), ("category", "category")):
        if info.get(key) and not getattr(p, field):
            setattr(p, field, info[key] if field in ("description", "keywords") else info[key][:300])
    if info.get("language") and p.language in ("", "de") and len(info["language"]) == 2:
        p.language = info["language"]
    if info.get("type") in ("episodic", "serial"):
        p.podcast_type = info["type"]
    if info.get("explicit"):
        p.explicit = True
    if info.get("cover") and not p.cover_path:
        try:
            dest = config.DATA_DIR / "covers" / f"podcast-{p.id}.jpg"
            if _save_cover(fetch_bytes(info["cover"], 10), dest):
                p.cover_path = str(dest)
        except Exception:
            pass
    db.commit()


def _import_episode(db, p: Podcast, it: dict, publish: bool, order: int) -> str:
    if not it["audio"]:
        raise ImportError_("Die Folge hat keine Audiodatei im Feed.")
    source_guid = it["guid"] or it["audio"]
    guid = source_guid
    if len(guid) > 40:  # Dateiname und Adresse brauchen eine kurze Kennung; der Feed behält die Original-GUID
        import hashlib
        guid = hashlib.sha1(guid.encode()).hexdigest()
    existing = db.scalar(select(Episode).where(Episode.guid == guid))
    if existing:
        if guid != source_guid and not existing.source_guid:
            existing.source_guid = source_guid  # nachtragen für früher importierte Folgen
            db.commit()
        return "skipped"
    title = it["title"] or f"Folge {order}"
    number = it["number"] or order
    perma = _unique_permalink(db, p.id, (urlparse(it["link"]).path.rstrip("/").split("/")[-1] if it["link"] else "") or title)
    # Podigee liefert die Beschreibung kurz und die Shownotes lang; was fehlt, wird aus dem anderen gefüllt.
    description = it["summary"] or it["description"]
    shownotes = it["content"] if it["content"] and it["content"] != description else ""
    orig = config.DATA_DIR / "audio" / "orig" / f"{guid}.mp3"
    final = config.DATA_DIR / "audio" / "final" / f"{guid}.mp3"
    try:
        fetch_file(it["audio"], orig)
        dur = audio.probe_duration(orig)
    except Exception:
        orig.unlink(missing_ok=True)
        raise
    shutil.copyfile(orig, final)
    e = Episode(podcast_id=p.id, guid=guid, source_guid=source_guid if guid != source_guid else "", title=title[:300], subtitle=it["subtitle"][:500], description=description,
                shownotes=shownotes, episode_type=it["type"] if it["type"] in ("full", "trailer", "bonus") else "full",
                number=number, season=it["season"], permalink=perma, tags=it["keywords"],
                authors=(it["author"] or p.author)[:300], explicit=it["explicit"] or p.explicit,
                audio_orig=str(orig), audio_final=str(final), duration=dur, final_bytes=final.stat().st_size,
                proc_status="done", proc_message="Importiert. Die Datei ist so übernommen, wie sie veröffentlicht war.",
                timeline=json.dumps([{"orig": 0.0, "final": 0.0}]))
    pub = it["date"] or now()
    if publish:
        e.publish_at, e.status = pub, ("published" if pub <= now() else "scheduled")
    else:
        e.publish_at, e.status = pub, "draft"
    # Folgen-Cover
    if it["cover"]:
        try:
            dest = config.DATA_DIR / "covers" / f"episode-{guid}.jpg"
            if _save_cover(fetch_bytes(it["cover"], 10), dest):
                e.cover_path = str(dest)
        except Exception:
            pass
    # Kapitel
    if it["chapters"]:
        try:
            data = json.loads(fetch_bytes(it["chapters"], 5))
            e.chapters = json.dumps([{"start": float(c["startTime"]), "title": c.get("title", "")}
                                     for c in data.get("chapters", []) if "startTime" in c], ensure_ascii=False)
        except Exception:
            pass
    # Transkript
    pick = _pick_transcript(it["transcripts"])
    if pick:
        try:
            raw = fetch_bytes(pick[0], 10).decode("utf-8", "replace")
            segs = parse_json_transcript(json.loads(raw)) if pick[1] == "json" else parse_cues(raw)
            if segs:
                e.transcript_segments, e.transcript_status = json.dumps(segs, ensure_ascii=False), "done"
        except Exception:
            pass
    db.add(e)
    db.commit()
    return "new"
