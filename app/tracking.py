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


def record(db: Session, *, podcast_id: int, episode_id: int | None, kind: str, ip: str, ua: str,
           range_header: str | None = None) -> Download:
    ua = (ua or "")[:300]
    app, is_bot = classify(ua)
    ts = now()
    vis = visitor_hash(ip, ua, ts.date())
    start = parse_range_start(range_header)
    counted = False
    # Spotify lädt die Datei nur zum Zwischenspeichern, die Hörer kommen aus dem Import
    if kind == "audio" and not is_bot and start == 0 and app != "Spotify":
        day_start = datetime.combine(ts.date(), datetime.min.time())
        exists = db.scalar(select(func.count()).select_from(Download).where(
            Download.episode_id == episode_id, Download.visitor == vis, Download.counted.is_(True),
            Download.ts >= day_start))
        counted = not exists
    d = Download(ts=ts, podcast_id=podcast_id, episode_id=episode_id, kind=kind, visitor=vis, user_agent=ua,
                 app=app, is_bot=is_bot, range_start=start, counted=counted)
    db.add(d)
    db.commit()
    return d


# ---------- Auswertung ----------

# Spotify und "Sonstige" kommen aus dem Import und werden zu den eigenen Zahlen addiert.
# Apple und Amazon werden bei uns schon gemessen, ihre Importzahlen dienen nur dem Abgleich.
ADDITIVE = {"spotify", "other"}
COMPARE = {"apple", "amazon"}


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
        per_ep.append({"episode": e, "own": s["own_total"], "external": s["external_total"], "total": s["total"],
                       "all_time_own": s["all_time_own"]})
    out["per_episode"] = per_ep
    return out


def _stats(db: Session, episode_ids: list[int], days: int) -> dict:
    ds = _days(days)
    since = datetime.combine(ds[0], datetime.min.time())
    own_day: dict[date, int] = defaultdict(int)
    apps: dict[str, int] = defaultdict(int)
    ext_day: dict[date, int] = defaultdict(int)
    ext_src: dict[str, int] = defaultdict(int)
    compare: dict[str, int] = defaultdict(int)
    all_time_own = 0
    bots = 0
    if episode_ids:
        for ts, app in db.execute(select(Download.ts, Download.app).where(
                Download.episode_id.in_(episode_ids), Download.counted.is_(True), Download.ts >= since)):
            own_day[ts.date()] += 1
            apps[app] += 1
        all_time_own = db.scalar(select(func.count()).select_from(Download).where(
            Download.episode_id.in_(episode_ids), Download.counted.is_(True))) or 0
        bots = db.scalar(select(func.count()).select_from(Download).where(
            Download.episode_id.in_(episode_ids), Download.kind == "audio", Download.is_bot.is_(True),
            Download.ts >= since)) or 0
        for day, src, plays in db.execute(select(ExternalStat.day, ExternalStat.source, ExternalStat.plays).where(
                ExternalStat.episode_id.in_(episode_ids), ExternalStat.day >= ds[0])):
            if src in COMPARE:
                compare[src] += plays
                continue
            ext_day[day] += plays
            ext_src[src] += plays
    own_total = sum(own_day.values())
    ext_total = sum(ext_day.values())
    return {
        "days": ds,
        "own_series": [own_day.get(d, 0) for d in ds],
        "ext_series": [ext_day.get(d, 0) for d in ds],
        "own_total": own_total, "external_total": ext_total, "total": own_total + ext_total,
        "all_time_own": all_time_own, "bots_filtered": bots,
        "apps": sorted(apps.items(), key=lambda x: -x[1]),
        "sources": sorted(ext_src.items(), key=lambda x: -x[1]),
        "compare": sorted(compare.items(), key=lambda x: -x[1]),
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
