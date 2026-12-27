"""Hörertracking: eigene Abrufzählung mit Bot-Filter, plus Import der Zahlen aus Spotify, Apple & Co."""
import csv
import hashlib
import io
import re
from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import select, func
from sqlalchemy.orm import Session

from . import config
from .models import Download, ExternalStat, Episode, now

BOT_PATTERNS = re.compile(
    r"bot|crawl|spider|slurp|curl/|wget|python-requests|python-urllib|aiohttp|httpx|go-http-client|java/|okhttp/\d.*scan|"
    r"libwww|headless|phantomjs|monitor|uptime|pingdom|statuscake|ahrefs|semrush|mj12|facebookexternalhit|"
    r"slackbot|whatsapp|telegrambot|discordbot|linkedinbot|twitterbot|preview|validator|feedvalidator|"
    r"podbase|podtrac|chartable|castos|buzzsprout|podigee-|feedburner|rssapi|feedly|inoreader|newsblur", re.I)

APPS = [
    (r"AppleCoreMedia|Podcasts/|iTunes|itms|Apple ?Podcasts|CFNetwork.*Podcasts", "Apple Podcasts"),
    (r"Spotify", "Spotify"),
    (r"Overcast", "Overcast"),
    (r"PocketCasts|Pocket Casts", "Pocket Casts"),
    (r"Castro", "Castro"),
    (r"Castbox", "Castbox"),
    (r"Podcast ?Addict", "Podcast Addict"),
    (r"AntennaPod", "AntennaPod"),
    (r"Amazon ?Music|AmazonMusic|Audible", "Amazon Music"),
    (r"YouTubeMusic|YouTube Music|com\.google\.android\.apps\.youtube\.music", "YouTube Music"),
    (r"Deezer", "Deezer"),
    (r"Podimo", "Podimo"),
    (r"Podcast ?Republic", "Podcast Republic"),
    (r"Fountain|Podverse|Breez", "Podcasting 2.0 Apps"),
    (r"Mozilla|Chrome|Safari|Firefox|Edg/", "Browser / Web-Player"),
]


# Spotify auf einem Gerät (Handy, Rechner, Auto, Lautsprecher). Kommt so ein Abruf bei uns an, hat ein Hörer die Datei
# direkt geholt. Die kurze Kennung "Spotify/1.0" ist Spotifys eigener Server, der eine Kopie für seinen Speicher zieht.
SPOTIFY_GERAET = re.compile(r"Android|iOS|OSX|Macintosh|Windows|Win32|Linux|Polestar|Volvo|^Spotify-Lite|^spotify_|Spotify/\S+ \S+/\d+ \(", re.I)


def classify(ua: str) -> tuple[str, bool]:
    if not ua or len(ua) < 4:
        return "Unbekannt", True
    # Echte Podcast-Apps vor dem Bot-Muster prüfen, weil manche Apps "preview" o. Ä. im Namen führen
    for pat, name in APPS[:-1]:
        if re.search(pat, ua, re.I):
            return name, False
    if BOT_PATTERNS.search(ua):
        return "Bot / Dienst", True
    for pat, name in APPS[-1:]:
        if re.search(pat, ua, re.I):
            return name, False
    return "Sonstige", False


def visitor_hash(ip: str, ua: str, day: date) -> str:
    """Hash aus Tagessalz, IP und Gerätekennung. Die IP selbst wird nicht gespeichert. Am nächsten Tag ändert sich der Hash."""
    salt = f"{config.secret()}:{day.isoformat()}"
    return hashlib.sha256(f"{salt}|{ip}|{ua}".encode()).hexdigest()[:32]


def parse_range_start(header: str | None) -> int:
    if not header:
        return 0
    m = re.match(r"bytes=(\d*)-", header.strip())
    return int(m.group(1)) if m and m.group(1) else 0


IAB_SECONDS = 60          # so viel Audio muss mindestens übertragen worden sein
FALLBACK_BYTES_PER_SEC = 16000  # 128 kbit/s, falls Länge oder Größe der Folge fehlen


def min_bytes(episode: Episode) -> int:
    """Bytes, die für 60 Sekunden Audio fließen müssen. Bei kürzeren Folgen fast die ganze Datei."""
    dur, size = episode.duration or 0, episode.final_bytes or 0
    if dur > 0 and size > 0:
        return max(1, int(size * min(IAB_SECONDS, dur) / dur * 0.97))
    return IAB_SECONDS * FALLBACK_BYTES_PER_SEC


def begin_audio(db: Session, *, podcast_id: int, episode_id: int, ip: str, ua: str) -> int:
    """Legt den Abruf an, bevor die Datei fließt. Ob er zählt, steht erst fest, wenn bekannt ist, wie viel ankam."""
    ua = (ua or "")[:300]
    app, is_bot = classify(ua)
    ts = now()
    reason = "bot" if is_bot else "spotify" if app == "Spotify" and not SPOTIFY_GERAET.search(ua) else "offen"
    d = Download(ts=ts, podcast_id=podcast_id, episode_id=episode_id, kind="audio", visitor=visitor_hash(ip, ua, ts.date()),
                 user_agent=ua, app=app, is_bot=is_bot, range_start=0, counted=False, reason=reason)
    db.add(d)
    db.commit()
    return d.id


def finish_audio(download_id: int, bytes_sent: int, range_start: int = 0) -> None:
    """Trägt nach, wie viele Bytes ankamen, und entscheidet nach den IAB-Regeln, ob der Abruf zählt.
    Mehrere Teilabrufe desselben Geräts am selben Tag werden zusammengerechnet. Pro Folge, Gerät und Tag zählt es einmal."""
    from .db import SessionLocal
    with SessionLocal() as db:
        d = db.get(Download, download_id)
        if not d:
            return
        d.bytes_sent, d.range_start = max(0, bytes_sent), range_start
        if d.reason == "offen":
            ep = db.get(Episode, d.episode_id)
            already = db.scalar(select(func.count()).select_from(Download).where(
                Download.episode_id == d.episode_id, Download.visitor == d.visitor, Download.counted.is_(True)))
            if already:
                d.reason = "doppelt"
            else:
                total = db.scalar(select(func.coalesce(func.sum(Download.bytes_sent), 0)).where(
                    Download.episode_id == d.episode_id, Download.visitor == d.visitor, Download.kind == "audio",
                    Download.reason.in_(["offen", "kurz"]))) or 0
                if ep and total >= min_bytes(ep):
                    d.counted, d.reason = True, "gezaehlt"
                else:
                    d.reason = "kurz"
        db.commit()


def record_feed(db: Session, *, podcast_id: int, ip: str, ua: str) -> None:
    ua = (ua or "")[:300]
    app, is_bot = classify(ua)
    ts = now()
    db.add(Download(ts=ts, podcast_id=podcast_id, episode_id=None, kind="feed", visitor=visitor_hash(ip, ua, ts.date()),
                    user_agent=ua, app=app, is_bot=is_bot, reason="bot" if is_bot else ""))
    db.commit()


# ---------- Auswertung ----------

# Downloads (eigene Messung nach IAB-Regeln) und Plattformdaten (Wiedergaben aus Spotify, Apple, Amazon)
# sind verschiedene Größen und werden nie addiert.
SOURCE_NAMES = {"spotify": "Spotify", "apple": "Apple Podcasts", "amazon": "Amazon Music", "other": "Sonstige"}


def _days(n: int) -> list[date]:
    today = now().date()
    return [today - timedelta(days=i) for i in range(n - 1, -1, -1)]


def episode_stats(db: Session, episode_id: int, days: int = 30) -> dict:
    return _stats(db, [episode_id], days)


def podcast_stats(db: Session, podcast_id: int, days: int = 30) -> dict:
    ids = [e for (e,) in db.execute(select(Episode.id).where(Episode.podcast_id == podcast_id))]
    out = _stats(db, ids, days)
    since = datetime.combine(now().date() - timedelta(days=days - 1), datetime.min.time())
    feed = db.scalar(select(func.count(func.distinct(Download.visitor))).where(
        Download.podcast_id == podcast_id, Download.kind == "feed", Download.is_bot.is_(False), Download.ts >= since))
    out["feed_visitors"] = feed or 0
    per_ep = []
    for e in db.scalars(select(Episode).where(Episode.podcast_id == podcast_id).order_by(Episode.number.desc())):
        s = _stats(db, [e.id], days)
        per_ep.append({"episode": e, "downloads": s["downloads"], "platform": s["platform_total"],
                       "all_time": s["all_time"]})
    out["per_episode"] = per_ep
    return out


def _stats(db: Session, episode_ids: list[int], days: int) -> dict:
    ds = _days(days)
    since = datetime.combine(ds[0], datetime.min.time())
    per_day: dict[date, int] = defaultdict(int)
    apps: dict[str, int] = defaultdict(int)
    plat_day: dict[date, int] = defaultdict(int)
    plat_src: dict[str, int] = defaultdict(int)
    funnel = {"requests": 0, "counted": 0, "bot": 0, "kurz": 0, "doppelt": 0, "spotify": 0, "offen": 0}
    all_time = 0
    if episode_ids:
        for ts, app in db.execute(select(Download.ts, Download.app).where(
                Download.episode_id.in_(episode_ids), Download.counted.is_(True), Download.ts >= since)):
            per_day[ts.date()] += 1
            apps[app] += 1
        all_time = db.scalar(select(func.count()).select_from(Download).where(
            Download.episode_id.in_(episode_ids), Download.counted.is_(True))) or 0
        for reason, counted, n in db.execute(select(Download.reason, Download.counted, func.count()).where(
                Download.episode_id.in_(episode_ids), Download.kind == "audio", Download.ts >= since
        ).group_by(Download.reason, Download.counted)):
            funnel["requests"] += n
            if counted:
                funnel["counted"] += n
            elif reason in funnel:
                funnel[reason] += n
        for day, src, plays in db.execute(select(ExternalStat.day, ExternalStat.source, ExternalStat.plays).where(
                ExternalStat.episode_id.in_(episode_ids), ExternalStat.day >= ds[0])):
            plat_day[day] += plays
            plat_src[src] += plays
    return {
        "days": ds,
        "series": [per_day.get(d, 0) for d in ds],
        "plat_series": [plat_day.get(d, 0) for d in ds],
        "downloads": sum(per_day.values()), "platform_total": sum(plat_day.values()), "all_time": all_time,
        "funnel": funnel,
        "apps": sorted(apps.items(), key=lambda x: -x[1]),
        "platforms": sorted(plat_src.items(), key=lambda x: -x[1]),
    }


# ---------- Import von Spotify / Apple ----------

DATE_FORMATS = ("%Y-%m-%d", "%d.%m.%Y", "%m/%d/%Y", "%d/%m/%Y", "%Y/%m/%d", "%b %d, %Y", "%d %b %Y")
DATE_COLS = ("date", "datum", "day", "tag")
PLAY_COLS = ("plays", "streams", "starts", "wiedergaben", "downloads", "listeners", "hörer", "views", "anzahl")


def _to_date(s: str) -> date | None:
    s = s.strip().split("T")[0].split(" ")[0] if re.match(r"\d{4}-\d{2}-\d{2}", s.strip()) else s.strip()
    for f in DATE_FORMATS:
        try:
            return datetime.strptime(s, f).date()
        except ValueError:
            pass
    return None


def parse_stats_csv(text: str) -> list[tuple[date, int]]:
    """Liest eine Exportdatei aus Spotify for Creators oder Apple Podcasts Connect. Gesucht werden eine Datums- und eine Zahlenspalte."""
    text = text.lstrip("\ufeff")
    try:
        dialect = csv.Sniffer().sniff(text[:2000], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    rows = list(csv.reader(io.StringIO(text), dialect))
    if not rows:
        return []
    head = [h.strip().lower() for h in rows[0]]
    di = next((i for i, h in enumerate(head) if any(c in h for c in DATE_COLS)), None)
    pi = next((i for i, h in enumerate(head) if any(c in h for c in PLAY_COLS)), None)
    if di is None or pi is None:
        raise ValueError("Die Datei braucht eine Spalte mit Datum und eine mit Wiedergaben (zum Beispiel „Date“ und „Plays“).")
    out: dict[date, int] = defaultdict(int)
    for r in rows[1:]:
        if len(r) <= max(di, pi):
            continue
        d = _to_date(r[di])
        num = re.sub(r"[^\d]", "", r[pi])
        if d and num:
            out[d] += int(num)
    return sorted(out.items())


TITLE_COLS = ("episode", "folge", "title", "titel")


def parse_stats_by_episode(text: str, episodes: list) -> tuple[dict[int, list[tuple[date, int]]], int, bool]:
    """Wie parse_stats_csv, ordnet aber Zeilen über eine Spalte mit Folgentitel (oder Nummer) den Folgen zu.
    Gibt (Werte je Folge-ID, Zahl der nicht zugeordneten Zeilen, Datei hat eine Titelspalte) zurück."""
    text = text.lstrip("\ufeff")
    try:
        dialect = csv.Sniffer().sniff(text[:2000], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    rows = list(csv.reader(io.StringIO(text), dialect))
    if not rows:
        return {}, 0, False
    head = [h.strip().lower() for h in rows[0]]
    ti = next((i for i, h in enumerate(head) if any(c in h for c in TITLE_COLS)), None)
    if ti is None:
        return {}, 0, False
    di = next((i for i, h in enumerate(head) if any(c in h for c in DATE_COLS)), None)
    pi = next((i for i, h in enumerate(head) if any(c in h for c in PLAY_COLS)), None)
    if di is None or pi is None:
        raise ValueError("Die Datei braucht eine Spalte mit Datum und eine mit Wiedergaben (zum Beispiel „Date“ und „Plays“).")
    out: dict[int, dict[date, int]] = defaultdict(lambda: defaultdict(int))
    missed = 0
    for r in rows[1:]:
        if len(r) <= max(di, pi, ti):
            continue
        d, num, name = _to_date(r[di]), re.sub(r"[^\d]", "", r[pi]), r[ti].strip().lower()
        if not (d and num and name):
            continue
        ep = next((e for e in episodes if e.title.strip().lower() == name), None) or \
            next((e for e in episodes if name in e.title.strip().lower() or e.title.strip().lower() in name), None)
        if ep is None:
            missed += 1
            continue
        out[ep.id][d] += int(num)
    return {k: sorted(v.items()) for k, v in out.items()}, missed, True


def save_external(db: Session, episode_id: int, source: str, values: list[tuple[date, int]]) -> int:
    n = 0
    for d, plays in values:
        row = db.scalar(select(ExternalStat).where(ExternalStat.episode_id == episode_id,
                                                   ExternalStat.source == source, ExternalStat.day == d))
        if row:
            row.plays = plays
        else:
            db.add(ExternalStat(episode_id=episode_id, source=source, day=d, plays=plays))
        n += 1
    db.commit()
    return n
