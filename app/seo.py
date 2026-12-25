"""Suchmaschinen- und KI-Sichtbarkeit: Metadaten, strukturierte Daten, Sitemap, robots.txt, llms.txt, Markdown-Fassungen."""
import hashlib
import html
import json
import re
from datetime import timezone
from xml.sax.saxutils import escape

from . import config, feed, hubs
from .models import Podcast, Episode

PERSON_NAME = "Prof. Dr. Gerald Lembke"
PERSON_ID = "https://gerald-lembke.de/#person"
PERSON_URL = "https://gerald-lembke.de/"
PERSON_SAMEAS = [
    "https://de.linkedin.com/in/lembke",
    "https://www.youtube.com/@GeraldLembke",
    "https://www.facebook.com/ProfDrGeraldLembke",
    "https://www.xing.com/profile/Gerald_Lembke/portfolio",
    "https://gerald-lembke.de/",
]
KR_URL = "https://kompetenz-radar.de"

ADMIN_PREFIXES = ("/podcasts", "/episodes", "/einstellungen", "/login", "/logout", "/setup", "/preview", "/assets")


def url(path: str = "") -> str:
    return config.BASE_URL + path


def short(text: str, n: int = 160) -> str:
    t = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text or "")).strip()
    if len(t) <= n:
        return t
    # lieber am Satzende kuerzen, damit Beschreibungen nicht mitten im Satz abbrechen
    ends = [m.end() for m in re.finditer(r"[.!?](?=\s|$)", t[:n])]
    if ends and ends[-1] >= n * 0.5:
        return t[:ends[-1]].strip()
    cut = t[:n].rsplit(" ", 1)[0].rstrip(",;:.-–")
    return cut + "…"


TITEL_MAX = 65


def kurzname(titel: str) -> str:
    """„PROFCAST (Über Digitale Transformation)“ -> „PROFCAST“, „Der KI-News-Talk (…)“ -> „KI-News-Talk“."""
    t = re.sub(r"\s*\([^)]*\)", "", titel or "")
    t = re.split(r"\s+[–—]\s+", t)[0]
    return re.sub(r"^(Der|Die|Das)\s+", "", t).strip(" .–—-") or (titel or "")


def page_title(haupt: str, zusatz: str = "", trenner: str = " | ") -> str:
    """Hängt den Zusatz nur an, wenn der Titel dann noch in die Trefferliste passt und er nicht schon drinsteht."""
    haupt = (haupt or "").strip()
    norm = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())
    if not zusatz or norm(zusatz) in norm(haupt) or len(haupt) + len(trenner) + len(zusatz) > TITEL_MAX:
        return haupt
    return haupt + trenner + zusatz


def meta_description(p: Podcast, e: Episode) -> str:
    """Eigene Angabe, sonst die Kurzantwort, sonst die Beschreibung. Sehr knappe Texte werden ergänzt."""
    if e.seo_description:
        return short(e.seo_description)
    if e.kurzantwort:
        return short(e.kurzantwort)
    texte = [short(t) for t in (e.description, e.summary, e.shownotes) if t]
    text = next((t for t in texte if len(t) >= 70), max(texte, key=len, default=""))
    if len(text) >= 70:
        return text
    basis = text or e.title.strip()
    if basis[-1] not in ".!?…":
        basis += "."
    return short(f"{basis} Folge aus dem Podcast {kurzname(p.title)} mit Gerald Lembke, mit Transkript zum Nachlesen.")


def iso(dt) -> str:
    return dt.replace(tzinfo=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else ""


def iso_duration(sec: float) -> str:
    s = int(round(sec or 0))
    h, m, x = s // 3600, (s % 3600) // 60, s % 60
    return "PT" + (f"{h}H" if h else "") + (f"{m}M" if m or h else "") + f"{x}S"


def clock(sec: float) -> str:
    s = int(round(sec or 0))
    return f"{s // 3600}:{(s % 3600) // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def ld(obj) -> str:
    """JSON-LD als sicherer Skript-Inhalt."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")


def paragraphs(segments: list[dict]) -> list[dict]:
    """Fasst die kurzen Transkript-Abschnitte zu lesbaren Absätzen zusammen."""
    out, cur = [], None
    for s in segments:
        text = (s.get("text") or "").strip()
        if not text:
            continue
        if cur and (s["start"] - cur["end"] > 1.5 or len(cur["text"]) > 450):
            out.append(cur)
            cur = None
        if cur is None:
            cur = {"start": s["start"], "end": s["end"], "text": text}
        else:
            cur["text"] += " " + text
            cur["end"] = s["end"]
    if cur:
        out.append(cur)
    return out


def indexnow_key() -> str:
    return hashlib.sha256(("indexnow:" + config.secret()).encode()).hexdigest()[:32]


# ---------- Strukturierte Daten ----------

def person_ld() -> dict:
    """Immer dieselbe Person mit festem @id, damit Suchmaschinen und KI-Assistenten "Gerald" eindeutig zuordnen."""
    return {"@type": "Person", "@id": PERSON_ID, "name": PERSON_NAME, "url": PERSON_URL,
            "jobTitle": "Professor für Digitale Medien, Keynote Speaker", "sameAs": PERSON_SAMEAS}


def org_ld(name: str = "Podcast Studio") -> dict:
    return {"@type": "Organization", "@id": url("/#organization"), "name": name, "url": url("/"),
            "founder": {"@id": PERSON_ID}, "parentOrganization": {"@type": "Organization", "name": "Kompetenz-Radar", "url": KR_URL}}


def author_ld(names: str):
    """Gerald verweist auf den festen Personen-Knoten, weitere Namen bleiben einfache Personen."""
    if not names:
        return None
    people = [{"@id": PERSON_ID} if n.lower().startswith("gerald") else {"@type": "Person", "name": n} for n in feed._people(names)]
    return people[0] if len(people) == 1 else people


def episode_ld(p: Podcast, e: Episode, full: bool = True) -> dict:
    page = feed.page_url(p, e)
    d = {
        "@type": "PodcastEpisode",
        "@id": page + "#episode",
        "url": page,
        "name": e.title,
        "description": short(e.description or e.summary or e.title, 500),
        "datePublished": iso(e.publish_at),
        "inLanguage": p.language,
        "timeRequired": iso_duration(e.duration),
        "associatedMedia": {"@type": "AudioObject", "contentUrl": feed.media_url(p, e), "encodingFormat": "audio/mpeg",
                            "duration": iso_duration(e.duration), "name": e.title},
        "partOfSeries": {"@type": "PodcastSeries", "@id": feed.page_url(p) + "#podcast", "name": p.title, "url": feed.page_url(p)},
    }
    if e.episode_type == "full":
        d["episodeNumber"] = e.number
    if e.season:
        d["partOfSeason"] = {"@type": "PodcastSeason", "seasonNumber": e.season}
    img = feed.cover_url(p, e)
    if img:
        d["image"] = img
    if e.tags:
        d["keywords"] = e.tags
    if full:
        if e.kurzfrage and e.kurzantwort:
            d["abstract"] = e.kurzantwort
            d["mainEntity"] = {"@type": "Question", "@id": page + "#kurz", "name": e.kurzfrage, "answerCount": 1,
                               "acceptedAnswer": {"@type": "Answer", "text": e.kurzantwort, "url": page + "#kurz-h",
                                                  "author": {"@id": url("/#person")}}}
        a = author_ld(e.authors or p.author)
        if a:
            d["author"] = a
        chs = e.final_chapters
        if chs:
            d["hasPart"] = [{"@type": "Clip", "name": c.get("title", ""), "startOffset": int(float(c.get("start", 0))),
                             "url": f"{page}#t={int(float(c.get('start', 0)))}"} for c in chs]
        if e.segments:
            d["encoding"] = [{"@type": "MediaObject", "contentUrl": page + "/transcript.vtt", "encodingFormat": "text/vtt"}]
    return d


def podcast_ld(p: Podcast, eps: list[Episode]) -> dict:
    page = feed.page_url(p)
    d = {
        "@type": "PodcastSeries",
        "@id": page + "#podcast",
        "url": page,
        "name": p.title,
        "description": short(p.description or p.subtitle or p.title, 500),
        "inLanguage": p.language,
        "webFeed": f"{config.BASE_URL}/feed/{p.slug}.xml",
        "genre": p.category,
    }
    a = author_ld(p.author)
    if a:
        d["author"] = a
    d["publisher"] = {"@id": url("/#organization")}
    if feed.cover_url(p):
        d["image"] = feed.cover_url(p)
    if p.keywords:
        d["keywords"] = p.keywords
    if p.website:
        d["sameAs"] = [p.website]
    if eps:
        d["episode"] = [episode_ld(p, e, full=False) for e in eps[:30]]
    return d


def collection_ld(name: str, page: str, items: list[tuple[str, str]]) -> dict:
    return {"@type": "CollectionPage", "@id": page + "#collection", "url": page, "name": name, "inLanguage": "de",
            "isPartOf": {"@id": url("/#website")},
            "mainEntity": {"@type": "ItemList", "numberOfItems": len(items), "itemListElement": [
                {"@type": "ListItem", "position": i, "name": n, "url": u} for i, (n, u) in enumerate(items[:200], 1)]}}


def faq_ld(page: str, items: list[tuple[str, str, str]]) -> dict:
    """FAQPage aus (Frage, Antwort, Link zur Stelle in der Folge). Nur Fragen mit echter Antwort."""
    return {"@type": "FAQPage", "@id": page + "#faq", "url": page, "inLanguage": "de",
            "mainEntity": [{"@type": "Question", "name": q, "url": u,
                            "acceptedAnswer": {"@type": "Answer", "text": a, "url": u}} for q, a, u in items]}


def breadcrumb_ld(items: list[tuple[str, str]]) -> dict:
    return {"@type": "BreadcrumbList", "itemListElement": [
        {"@type": "ListItem", "position": i, "name": n, "item": u} for i, (n, u) in enumerate(items, 1)]}


def graph(*nodes) -> str:
    return ld({"@context": "https://schema.org", "@graph": list(nodes)})


# ---------- Maschinenlesbare Texte ----------

def episode_markdown(p: Podcast, e: Episode) -> str:
    lines = [f"# {e.title}", "",
             f"Podcast: {p.title}" + (f" · Folge {e.number}" if e.episode_type == "full" else ""),
             f"Veröffentlicht: {e.publish_at.strftime('%d.%m.%Y') if e.publish_at else ''} · Dauer: {clock(e.duration)}",
             f"Webseite: {feed.page_url(p, e)}", f"Audio: {feed.media_url(p, e)}"]
    if e.authors or p.author:
        lines.append(f"Mit: {feed.full_name(e.authors or p.author)}")
    if e.tags:
        lines.append(f"Themen: {e.tags}")
    if e.kurzantwort:
        stand = f", Stand: {e.kurz_stand[8:10]}.{e.kurz_stand[5:7]}.{e.kurz_stand[:4]}" if e.kurz_stand else ""
        lines += ["", "## Kurz gefragt", "", *([f"### {e.kurzfrage}", ""] if e.kurzfrage else []), e.kurzantwort.strip(), "", f"Prof. Dr. Gerald Lembke{stand}"]
    lines += ["", "## Worum geht es und was lerne ich", "", (e.description or e.summary or "").strip()]
    if e.shownotes:
        lines += ["", "## Shownotes", "", e.shownotes.strip()]
    if e.final_chapters:
        lines += ["", "## Kapitel", ""]
        lines += [f"- {clock(float(c.get('start', 0)))} {c.get('title', '')}" for c in e.final_chapters]
    if e.segments:
        lines += ["", "## Transkript", ""]
        lines += [f"[{clock(x['start'])}] {x['text']}" for x in paragraphs(e.final_segments)]
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def podcast_markdown(p: Podcast, eps: list[Episode]) -> str:
    lines = [f"# {p.title}", ""]
    if p.subtitle:
        lines += [p.subtitle.strip(), ""]
    meta = [f"Webseite: {feed.page_url(p)}", f"RSS-Feed: {url('/feed/' + p.slug + '.xml')}", f"Sprache: {p.language}"]
    if p.author:
        meta.append(f"Mit: {feed.full_name(p.author)}")
    if p.category:
        meta.append(f"Kategorie: {p.category}")
    if p.keywords:
        meta.append(f"Themen: {p.keywords}")
    if p.website:
        meta.append(f"Weitere Seite: {p.website}")
    lines += meta + ["", "## Über den Podcast", "", (p.description or p.subtitle or p.title).strip(), "", "## Folgen", ""]
    for e in eps:
        lines.append(f"- [{e.title}]({feed.page_url(p, e)}/episode.md) ({e.publish_at.strftime('%d.%m.%Y') if e.publish_at else ''}): "
                     f"{short(e.description or e.summary, 200)}")
    return "\n".join(lines).strip() + "\n"


AI_BOTS = ("GPTBot", "OAI-SearchBot", "ChatGPT-User", "PerplexityBot", "ClaudeBot", "Claude-SearchBot",
           "Claude-User", "Google-Extended", "Applebot-Extended")


def robots_txt() -> str:
    """Alle Crawler (auch KI-Assistenten) dürfen die öffentlichen Seiten und die Audiodateien lesen.
    Jede eigene Gruppe wiederholt die Sperren für den Verwaltungsbereich, denn ein Crawler liest nur seine eigene Gruppe."""
    rules = "\n".join([f"Disallow: {p}" for p in ADMIN_PREFIXES] + ["Disallow: /api/"])
    groups = ["User-agent: *\nContent-Signal: search=yes, ai-input=yes, ai-train=yes\nAllow: /\n" + rules]
    for bot in AI_BOTS:
        groups.append(f"User-agent: {bot}\nAllow: /\n{rules}")
    return ("\n\n".join(groups) + "\n\n"
            "# Suchmaschinen und KI-Assistenten dürfen die öffentlichen Seiten, Transkripte und Audiodateien lesen und zitieren.\n"
            f"Sitemap: {url('/sitemap.xml')}\n")


def sitemap_xml(pods: list[tuple[Podcast, list[Episode]]]) -> str:
    newest = max((eps[0].publish_at for _, eps in pods if eps), default=None)
    lm = f"<lastmod>{iso(newest)}</lastmod>" if newest else ""
    out = ['<?xml version="1.0" encoding="UTF-8"?>', '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
           f"<url><loc>{escape(url('/'))}</loc>{lm}<changefreq>daily</changefreq><priority>1.0</priority></url>",
           f"<url><loc>{escape(url('/ueber'))}</loc>{lm}<changefreq>monthly</changefreq><priority>0.5</priority></url>"]
    live = hubs.live_topics(pods)
    if live:
        out.append(f"<url><loc>{escape(url('/themen'))}</loc>{lm}<changefreq>weekly</changefreq><priority>0.7</priority></url>")
        for t, items in live:
            out.append(f"<url><loc>{escape(url('/themen/' + t['slug']))}</loc><lastmod>{iso(items[0][1].publish_at)}</lastmod>"
                       "<changefreq>weekly</changefreq><priority>0.7</priority></url>")
    if pods:
        out.append(f"<url><loc>{escape(url('/mypodcast'))}</loc>{lm}<changefreq>monthly</changefreq><priority>0.8</priority></url>")
    if hubs.questions(pods):
        out.append(f"<url><loc>{escape(url('/fragen'))}</loc>{lm}<changefreq>weekly</changefreq><priority>0.7</priority></url>")
    for p, eps in pods:
        last = iso(eps[0].publish_at) if eps else ""
        out.append(f"<url><loc>{escape(feed.page_url(p))}</loc>" + (f"<lastmod>{last}</lastmod>" if last else "")
                   + "<changefreq>weekly</changefreq><priority>0.9</priority></url>")
        if len(eps) > hubs.ARCHIVE_ABOVE:
            for y, _ in hubs.years(eps):
                ye = [e for e in eps if e.publish_at.year == y]
                out.append(f"<url><loc>{escape(feed.page_url(p) + '/archiv/' + str(y))}</loc><lastmod>{iso(ye[0].publish_at)}</lastmod>"
                           "<changefreq>monthly</changefreq><priority>0.6</priority></url>")
        for e in eps:
            out.append(f"<url><loc>{escape(feed.page_url(p, e))}</loc><lastmod>{iso(e.publish_at)}</lastmod>"
                       "<changefreq>monthly</changefreq><priority>0.8</priority></url>")
    out.append("</urlset>")
    return "\n".join(out)


def about_blocks(text: str) -> list[tuple[str, str]]:
    """Zerlegt den Text „Über die Website“ in (Frage, Antwort). Absätze trennt eine Leerzeile, die erste Zeile ist die Überschrift."""
    out = []
    for block in re.split(r"\n\s*\n", (text or "").strip()):
        lines = [l.strip() for l in block.strip().splitlines() if l.strip()]
        if len(lines) >= 2:
            out.append((lines[0], " ".join(lines[1:])))
    return out


LLMS_EPISODES = 8


def llms_txt(site: str, intro: str, pods: list[tuple[Podcast, list[Episode]]], about: list[tuple[str, str]] | None = None) -> str:
    """Kurzer Wegweiser für KI-Assistenten: Einleitung, die Podcasts und je Podcast die neuesten Folgen.
    Alle Folgen stehen auf den Podcast-Seiten (podcast.md) und im Gesamttext."""
    lines = [f"# {site}", "", f"> {short(intro, 300) or site}", "",
             f"Die Podcasts stammen von {PERSON_NAME} ({PERSON_URL}). Alle Folgen haben eine Beschreibung, Kapitel und ein "
             "vollständiges Transkript. Jede Folge gibt es auch als reinen Text (Markdown).", ""]
    if about:
        lines += ["## Über das Podcast-Studio", ""]
        for q, a in about:
            lines += [f"### {q}", "", a, ""]
    live = hubs.live_topics(pods)
    if live:
        lines += ["## Themen und Fragen", ""]
        lines += [f"- [{t['title']}]({url('/themen/' + t['slug'])}): {len(items)} Folgen" for t, items in live]
        if hubs.questions(pods):
            lines.append(f"- [Fragen aus den Podcasts]({url('/fragen')}): Fragen, die in den Folgen beantwortet werden, mit Sprung zur Stelle")
        lines.append("")
    kurz = sorted((x for p, eps in pods for x in ((p, e) for e in eps) if x[1].kurzfrage and x[1].kurzantwort),
                  key=lambda x: x[1].publish_at, reverse=True)[:40]
    if kurz:
        lines += ["## Kurz gefragt", ""]
        lines += [f"- [{e.kurzfrage}]({feed.page_url(p, e)}/episode.md): {e.kurzantwort}" for p, e in kurz]
        lines.append("")
    lines += ["## MyPodcast", "", f"- [MyPodcast]({url('/mypodcast')}): Persönliche Audio-Zusammenfassung zu einer eigenen Frage, erstellt aus den Gesprächen aller Podcasts, mit Originalstellen", ""]
    lines += ["## Podcasts", ""]
    for p, eps in pods:
        lines.append(f"- [{p.title}]({feed.page_url(p)}/podcast.md): {short(p.description or p.subtitle, 200)} ({len(eps)} Folgen)")
    lines.append("")
    for p, eps in pods:
        lines += [f"## {p.title}", "", f"- [Podcast-Seite]({feed.page_url(p)})", f"- [Podcast als Text]({feed.page_url(p)}/podcast.md)",
                  f"- [RSS-Feed]({url('/feed/' + p.slug + '.xml')})", ""]
        for e in eps[:LLMS_EPISODES]:
            lines.append(f"- [{e.title}]({feed.page_url(p, e)}/episode.md): {short(e.description or e.summary, 160)}")
        if len(eps) > LLMS_EPISODES:
            lines.append(f"- Alle {len(eps)} Folgen: [{p.title} als Text]({feed.page_url(p)}/podcast.md)")
        lines.append("")
    return "\n".join(lines).strip() + "\n\n## Optional\n\n- [Gesamttext aller Folgen](" + url("/llms-full.txt") + ")\n"


def llms_full(pods: list[tuple[Podcast, list[Episode]]]) -> str:
    parts = []
    for p, eps in pods:
        parts.append(podcast_markdown(p, eps))
        for e in eps:
            parts.append(episode_markdown(p, e))
    return "\n\n---\n\n".join(parts)


async def ping_indexnow(urls: list[str]):
    """Meldet neue oder geänderte Adressen an Bing, Yandex & Co. (IndexNow)."""
    import httpx
    if not urls or "localhost" in config.BASE_URL or "127.0.0.1" in config.BASE_URL:
        return
    host = config.BASE_URL.split("//", 1)[-1]
    body = {"host": host, "key": indexnow_key(), "keyLocation": url(f"/indexnow-{indexnow_key()}.txt"), "urlList": urls[:100]}
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            await c.post("https://api.indexnow.org/indexnow", json=body)
    except Exception:
        pass
