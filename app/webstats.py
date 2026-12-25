"""Besucher-Tracking der öffentlichen Website: Aufrufe, Web-Player, Klicks, Quellen, KI-Crawler. Ohne Cookies, ohne IP-Speicherung."""
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from sqlalchemy import select, func
from sqlalchemy.orm import Session

from . import feed, tracking
from .models import Event, Download, ExternalStat, Podcast, Episode, now

BERLIN = ZoneInfo("Europe/Berlin")
KINDS = {"view", "leave", "play", "listen", "progress", "click"}
PUBLIC_PREFIXES = ("/p/", "/themen", "/fragen", "/ueber", "/impressum", "/datenschutz")
CAP_PER_VISITOR = 800  # Ereignisse pro Gerät und Tag, gegen Missbrauch

AI_BOTS = [
    (r"GPTBot", "GPTBot (OpenAI, Training)"), (r"OAI-SearchBot", "OAI-SearchBot (ChatGPT-Suche)"),
    (r"ChatGPT-User", "ChatGPT-User (Nutzerfrage)"), (r"ClaudeBot|anthropic-ai", "ClaudeBot (Anthropic)"),
    (r"Claude-User|Claude-Web|Claude-SearchBot", "Claude (Nutzerfrage/Suche)"),
    (r"PerplexityBot", "PerplexityBot"), (r"Perplexity-User", "Perplexity (Nutzerfrage)"),
    (r"Google-Extended|GoogleOther", "Google (KI/Extended)"), (r"Googlebot", "Googlebot"),
    (r"bingbot|BingPreview", "Bingbot"), (r"Applebot", "Applebot"), (r"Bytespider", "Bytespider (ByteDance)"),
    (r"CCBot", "CCBot (Common Crawl)"), (r"Amazonbot", "Amazonbot"), (r"meta-externalagent|FacebookBot", "Meta KI"),
    (r"DuckDuckBot", "DuckDuckBot"), (r"YandexBot", "YandexBot"), (r"cohere-ai", "Cohere"),
    (r"MistralAI-User", "Mistral"), (r"Diffbot", "Diffbot"), (r"DuckAssistBot", "DuckAssist"),
]
AI_RE = [(re.compile(p, re.I), n) for p, n in AI_BOTS]

SEARCH = ("google.", "bing.", "duckduckgo.", "ecosia.", "startpage.", "yahoo.", "qwant.", "brave.com", "search.")
AI = ("chatgpt.com", "chat.openai.com", "openai.com", "perplexity.ai", "claude.ai", "gemini.google.com", "copilot.microsoft.com",
      "you.com", "grok.com", "mistral.ai", "meta.ai", "deepseek.com", "kagi.com")
SOCIAL = ("linkedin.com", "lnkd.in", "facebook.com", "fb.com", "instagram.com", "t.co", "twitter.com", "x.com", "youtube.com",
          "youtu.be", "xing.com", "threads.net", "reddit.com", "whatsapp.com", "telegram.org", "t.me", "mastodon", "bsky.app", "tiktok.com")
PODAPPS = ("spotify.com", "podcasts.apple.com", "apple.com", "amazon.", "deezer.com", "podigee")


def bot_name(ua: str) -> str | None:
    for rx, name in AI_RE:
        if rx.search(ua or ""):
            return name
    return None


def device_of(ua: str) -> tuple[str, str]:
    u = ua or ""
    dev = "tablet" if re.search(r"iPad|Tablet|Android(?!.*Mobile)", u) else "mobil" if re.search(r"Mobi|iPhone|Android", u) else "desktop"
    br = ("Edge" if "Edg/" in u else "Opera" if re.search(r"OPR/|Opera", u) else "Samsung" if "SamsungBrowser" in u else
          "Firefox" if re.search(r"Firefox|FxiOS", u) else "Chrome" if re.search(r"Chrome|CriOS", u) else
          "Safari" if "Safari" in u else "Sonstige")
    return dev, br


def ki_host(host: str) -> bool:
    return any(host == a or host.endswith("." + a) for a in AI)


def classify_ref(ref: str, own_host: str, utm: str = "") -> tuple[str, str]:
    if utm:
        # ChatGPT hängt an seine Links utm_source=chatgpt.com an: das ist ein Besuch aus der KI, keine Kampagne.
        quelle = utm.lower().removeprefix("www.")
        if ki_host(quelle):
            return "ki", quelle[:80]
        return "kampagne", utm[:80]
    try:
        host = (urlparse(ref).hostname or "").lower().removeprefix("www.")
    except ValueError:
        host = ""
    if not host:
        return "direkt", ""
    if own_host and (host == own_host or host.endswith("." + own_host)):
        return "intern", ""
    if any(host == a or host.endswith("." + a) or host.startswith(a) for a in AI):
        return "ki", host[:80]
    if any(s in host for s in SEARCH):
        return "suche", host[:80]
    if any(host == s or host.endswith("." + s) for s in SOCIAL):
        return "social", host[:80]
    if any(s in host for s in PODAPPS):
        return "podcast-app", host[:80]
    return "sonstige", host[:80]


_cap: dict = {"day": None, "n": Counter()}
_map: dict = {"at": 0.0, "eps": {}, "pods": {}}


def _lookup(db: Session) -> dict:
    """slug -> id und (slug, permalink|guid) -> (Podcast-ID, Folgen-ID), kurz zwischengespeichert."""
    import time
    if time.time() - _map["at"] > 300 or not _map["pods"]:
        pods, eps = {}, {}
        for p in db.scalars(select(Podcast)):
            pods[p.slug] = p.id
            for e in p.episodes:
                eps[(p.slug, e.permalink)] = (p.id, e.id)
                eps[(p.slug, e.guid)] = (p.id, e.id)
        _map.update(at=time.time(), pods=pods, eps=eps)
    return _map


def resolve(db: Session, path: str, src: str = "") -> tuple[int | None, int | None]:
    m = _lookup(db)
    if src and "/" in src:
        slug, guid = src.split("/", 1)
        hit = m["eps"].get((slug, guid.removesuffix(".mp3")))
        if hit:
            return hit
    parts = [x for x in path.split("/") if x]
    if len(parts) >= 3 and parts[0] == "p":
        hit = m["eps"].get((parts[1], parts[2]))
        if hit:
            return hit
    if len(parts) >= 2 and parts[0] == "p":
        return m["pods"].get(parts[1]), None
    return None, None


def ingest(db: Session, body: dict, ip: str, ua: str, own_host: str) -> bool:
    """Nimmt ein Ereignis aus dem Browser an. Bots, ungültige Pfade und Vielfrager werden verworfen."""
    kind = str(body.get("k", ""))
    path = str(body.get("path", ""))[:200].split("?")[0].split("#")[0]
    if kind not in KINDS or not path.startswith("/") or not (path == "/" or path.startswith(PUBLIC_PREFIXES)):
        return False
    _, is_bot = tracking.classify(ua)
    if is_bot or bot_name(ua):
        return False
    ts = now()
    vis = tracking.visitor_hash(ip, ua, ts.date())
    if _cap["day"] != ts.date():
        _cap.update(day=ts.date(), n=Counter())
    _cap["n"][vis] += 1
    if _cap["n"][vis] > CAP_PER_VISITOR:
        return False
    pid, eid = resolve(db, path, str(body.get("src", "")))
    dev, br = device_of(ua)
    ref_kind = ref_host = ""
    if kind == "view":
        ref_kind, ref_host = classify_ref(str(body.get("ref", "")), own_host, str(body.get("utm", "")))

    def num(x, hi):
        try:
            return max(0, min(int(float(x)), hi))
        except (TypeError, ValueError):
            return 0
    db.add(Event(ts=ts, kind=kind, path=path, podcast_id=pid, episode_id=eid, visitor=vis, label=str(body.get("l", ""))[:120],
                 value=num(body.get("v"), 86400), value2=num(body.get("w"), 100000), ref_kind=ref_kind, ref_host=ref_host,
                 device=dev, browser=br))
    db.commit()
    return True


def record_bot(db: Session, path: str, name: str, status: int = 200) -> None:
    """Erfolgreiche Abrufe als „bot“, Fehlercodes getrennt als „boterr“ (Code in value)."""
    pid, eid = resolve(db, path)
    db.add(Event(ts=now(), kind="bot" if status < 400 else "boterr", path=path[:200], podcast_id=pid, episode_id=eid,
                 label=name[:120], value=status))
    db.commit()


# ---------- Auswertung ----------

def _berlin_day(ts: datetime) -> date:
    return ts.replace(tzinfo=ZoneInfo("UTC")).astimezone(BERLIN).date()


def _titles(db: Session) -> dict:
    """Pfad -> (Titel, Art, Podcast-Titel, Folgen-ID)"""
    from . import hubs
    t = {"/": ("Startseite", "Start", "", None), "/themen": ("Themen", "Themen", "", None), "/fragen": ("Fragen", "Fragen", "", None),
         "/ueber": ("Über uns", "Info", "", None), "/impressum": ("Impressum", "Info", "", None), "/datenschutz": ("Datenschutz", "Info", "", None)}
    pods = []
    for p in db.scalars(select(Podcast)):
        eps = feed.published_episodes(p)
        pods.append((p, eps))
        t[f"/p/{p.slug}"] = (p.title, "Podcast", p.title, None)
        for e in p.episodes:
            t[f"/p/{p.slug}/{e.permalink}"] = (e.title, "Folge", p.title, e.id)
    for top in hubs.TOPICS:
        t[f"/themen/{top['slug']}"] = (top["title"], "Thema", "", None)
    return t


def portal_stats(db: Session, days: int = 30) -> dict:
    today = now().date()
    start = today - timedelta(days=days - 1)
    prev_start = start - timedelta(days=days)
    since = datetime.combine(prev_start, datetime.min.time())
    rows = list(db.execute(select(Event.ts, Event.kind, Event.path, Event.episode_id, Event.podcast_id, Event.visitor, Event.label,
                                  Event.value, Event.value2, Event.ref_kind, Event.ref_host, Event.device, Event.browser)
                           .where(Event.ts >= since)))
    cur = [r for r in rows if r.ts.date() >= start]
    prev = [r for r in rows if r.ts.date() < start]
    ds = [start + timedelta(days=i) for i in range(days)]
    titles = _titles(db)

    def kpis(rs):
        views = [r for r in rs if r.kind == "view"]
        leave = [r for r in rs if r.kind == "leave"]
        plays = [r for r in rs if r.kind == "play"]
        listen_s = sum(r.value for r in rs if r.kind == "listen")
        return {"views": len(views), "visitors": len({(r.ts.date(), r.visitor) for r in views}),
                "avg_time": round(sum(r.value for r in leave) / len(views)) if views else 0,
                "plays": len(plays), "listen_h": round(listen_s / 3600, 1),
                "clicks": sum(1 for r in rs if r.kind == "click"), "bots": sum(1 for r in rs if r.kind == "bot")}
    k, kp = kpis(cur), kpis(prev)

    per_day_v, per_day_u, per_day_p = defaultdict(int), defaultdict(set), defaultdict(int)
    for r in cur:
        d = r.ts.date()
        if r.kind == "view":
            per_day_v[d] += 1
            per_day_u[d].add(r.visitor)
        elif r.kind == "play":
            per_day_p[d] += 1

    # Seiten
    pg = defaultdict(lambda: {"views": 0, "vis": set(), "secs": 0, "scroll": [], "plays": 0})
    for r in cur:
        if r.kind == "view":
            pg[r.path]["views"] += 1
            pg[r.path]["vis"].add(r.visitor)
        elif r.kind == "leave":
            pg[r.path]["secs"] += r.value
            if r.value2:
                pg[r.path]["scroll"].append(r.value2)
        elif r.kind == "play":
            pg[r.path]["plays"] += 1
    pages = []
    for path, v in pg.items():
        ti = titles.get(path) or (path, "Sonstige", "", None)
        pages.append({"path": path, "title": ti[0], "type": ti[1], "podcast": ti[2], "views": v["views"], "visitors": len(v["vis"]),
                      "avg_time": round(v["secs"] / v["views"]) if v["views"] else 0,
                      "scroll": round(sum(v["scroll"]) / len(v["scroll"])) if v["scroll"] else 0, "plays": v["plays"]})
    pages.sort(key=lambda x: -x["views"])
    types = defaultdict(lambda: {"views": 0, "visitors": 0})
    for p in pages:
        types[p["type"]]["views"] += p["views"]
    types = sorted(((a, b["views"]) for a, b in types.items()), key=lambda x: -x[1])

    # Folgen
    since_dt = datetime.combine(start, datetime.min.time())
    dl = Counter(e for (e,) in db.execute(select(Download.episode_id).where(
        Download.counted.is_(True), Download.ts >= since_dt, Download.episode_id.is_not(None))))
    plat = Counter()
    for eid, plays in db.execute(select(ExternalStat.episode_id, ExternalStat.plays).where(ExternalStat.day >= start)):
        plat[eid] += plays
    ev = defaultdict(lambda: {"views": 0, "plays": 0, "listen": 0, "p25": 0, "p75": 0, "p100": 0, "vis": set()})
    for r in cur:
        if not r.episode_id:
            continue
        x = ev[r.episode_id]
        if r.kind == "view" and r.path.count("/") >= 2:
            x["views"] += 1
            x["vis"].add(r.visitor)
        elif r.kind == "play":
            x["plays"] += 1
        elif r.kind == "listen":
            x["listen"] += r.value
        elif r.kind == "progress":
            if r.value == 25:
                x["p25"] += 1
            elif r.value == 75:
                x["p75"] += 1
            elif r.value >= 100:
                x["p100"] += 1
    episodes = []
    limit_new = now() - timedelta(days=14)
    for p in db.scalars(select(Podcast)):
        for e in feed.published_episodes(p):
            x = ev.get(e.id) or {"views": 0, "plays": 0, "listen": 0, "p25": 0, "p75": 0, "p100": 0, "vis": set()}
            episodes.append({"id": e.id, "title": e.title, "podcast": p.title, "slug": p.slug, "perma": e.permalink,
                             "date": e.publish_at, "new": e.publish_at >= limit_new, "views": x["views"], "visitors": len(x["vis"]),
                             "plays": x["plays"], "hours": round(x["listen"] / 3600, 1),
                             "avg_min": round(x["listen"] / x["plays"] / 60, 1) if x["plays"] else 0,
                             "done75": round(100 * x["p75"] / x["plays"]) if x["plays"] else None,
                             "downloads": dl.get(e.id, 0), "platform": plat.get(e.id, 0),
                             "score": x["views"] + x["plays"] + dl.get(e.id, 0) + plat.get(e.id, 0)})
    top_eps = sorted(episodes, key=lambda x: (-x["score"], -x["views"]))[:15]
    weak = sorted([e for e in episodes if not e["new"]], key=lambda x: (x["score"], x["date"]))[:15]
    dead = sum(1 for e in episodes if not e["new"] and e["score"] == 0)

    # Podcasts
    podc = defaultdict(lambda: {"views": 0, "plays": 0, "listen": 0})
    for r in cur:
        if r.podcast_id:
            q = podc[r.podcast_id]
            if r.kind == "view":
                q["views"] += 1
            elif r.kind == "play":
                q["plays"] += 1
            elif r.kind == "listen":
                q["listen"] += r.value
    pods_out = []
    pod_dl = Counter(p for (p,) in db.execute(select(Download.podcast_id).where(Download.counted.is_(True), Download.ts >= since_dt)))
    for p in db.scalars(select(Podcast).order_by(Podcast.title)):
        q = podc.get(p.id) or {"views": 0, "plays": 0, "listen": 0}
        pods_out.append({"title": p.title, "views": q["views"], "plays": q["plays"], "hours": round(q["listen"] / 3600, 1),
                         "downloads": pod_dl.get(p.id, 0)})

    # Quellen, Geräte
    src = Counter(r.ref_kind or "direkt" for r in cur if r.kind == "view")
    hosts = Counter((r.ref_kind, r.ref_host) for r in cur if r.kind == "view" and r.ref_host)
    dev = Counter(r.device for r in cur if r.kind == "view")
    brow = Counter(r.browser for r in cur if r.kind == "view")
    hours = Counter(r.ts.replace(tzinfo=ZoneInfo("UTC")).astimezone(BERLIN).hour for r in cur if r.kind == "view")
    wdays = Counter(_berlin_day(r.ts).weekday() for r in cur if r.kind == "view")

    # Klicks, Fragen
    clicks = Counter(r.label for r in cur if r.kind == "click")
    labels = {"dock-frage": "Leiste: Frage an Gerald stellen", "dock-keynote": "Leiste: Keynote anfragen", "mailto": "E-Mail-Link",
              "ki-frage": "KI-Suche: Frage gestellt", "sprache": "Spracheingabe genutzt", "fragen-suche": "Fragenseite: Suche genutzt",
              "teilen-linkedin": "Teilen auf LinkedIn", "cta-vortrag": "Hinweis auf Vortrag", "kapitel": "Kapitel angeklickt",
              "weiter-folge": "Nächste Folge (Weiterspielen)", "tel": "Telefon-Link"}
    actions = []
    qcount = defaultdict(lambda: Counter())
    for lab, n in clicks.items():
        if ":" in lab and lab.split(":")[0] in ("frage-auf", "frage-folge", "frage-probe", "frage-teilen", "frage-bestellen"):
            a, qid = lab.split(":", 1)
            qcount[qid][a] += n
        elif lab.startswith("ext:"):
            actions.append((f"Externer Link: {lab[4:]}", n))
        else:
            actions.append((labels.get(lab, lab), n))
    actions.sort(key=lambda x: -x[1])

    bots = Counter(r.label for r in cur if r.kind == "bot")
    bot_pages = Counter(r.path for r in cur if r.kind == "bot")
    return {"days": ds, "k": k, "kp": kp, "series_views": [per_day_v.get(d, 0) for d in ds],
            "series_vis": [len(per_day_u.get(d, ())) for d in ds], "series_plays": [per_day_p.get(d, 0) for d in ds],
            "pages": pages[:30], "types": types, "top_eps": top_eps, "weak_eps": weak, "dead": dead, "n_eps": len(episodes),
            "podcasts": pods_out, "sources": src.most_common(), "hosts": [(a, h, n) for (a, h), n in hosts.most_common(12)],
            "devices": dev.most_common(), "browsers": brow.most_common(), "hours": [hours.get(h, 0) for h in range(24)],
            "weekdays": [wdays.get(i, 0) for i in range(7)], "actions": actions[:20], "qcount": qcount, "bots": bots.most_common(),
            "bot_pages": [(titles.get(p, (p,))[0], p, n) for p, n in bot_pages.most_common(8)],
            "has_data": bool(rows), "first": db.scalar(select(func.min(Event.ts)))}
