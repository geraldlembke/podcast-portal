"""Suchmaschinen- und KI-Sichtbarkeit: Metadaten, strukturierte Daten, Sitemap, robots.txt, llms.txt, Markdown-Fassungen."""
import hashlib
import html
import json
import re
from datetime import timezone
from xml.sax.saxutils import escape

from . import config, feed
from .models import Podcast, Episode

ADMIN_PREFIXES = ("/podcasts", "/episodes", "/einstellungen", "/login", "/logout", "/setup", "/preview", "/assets")


def url(path: str = "") -> str:
    return config.BASE_URL + path


def short(text: str, n: int = 160) -> str:
    t = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text or "")).strip()
    if len(t) <= n:
        return t
    cut = t[:n].rsplit(" ", 1)[0].rstrip(",;:.-–")
    return cut + "…"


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
        if e.authors or p.author:
            d["author"] = {"@type": "Person", "name": e.authors or p.author}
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
    if p.author:
        d["author"] = {"@type": "Person", "name": p.author}
    if feed.cover_url(p):
        d["image"] = feed.cover_url(p)
    if p.keywords:
        d["keywords"] = p.keywords
    if p.website:
        d["sameAs"] = [p.website]
    if eps:
        d["episode"] = [episode_ld(p, e, full=False) for e in eps[:30]]
    return d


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
        lines.append(f"Mit: {e.authors or p.author}")
    if e.tags:
        lines.append(f"Themen: {e.tags}")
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
        meta.append(f"Mit: {p.author}")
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


def robots_txt() -> str:
    disallow = "\n".join(f"Disallow: {p}" for p in ADMIN_PREFIXES)
    return (f"User-agent: *\nAllow: /\n{disallow}\nDisallow: /media/\nDisallow: /api/\n\n"
            f"# Suchmaschinen und KI-Assistenten dürfen die öffentlichen Seiten lesen und zitieren.\n"
            f"Sitemap: {url('/sitemap.xml')}\n")


def sitemap_xml(pods: list[tuple[Podcast, list[Episode]]]) -> str:
    out = ['<?xml version="1.0" encoding="UTF-8"?>', '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
           f"<url><loc>{escape(url('/'))}</loc><changefreq>daily</changefreq><priority>1.0</priority></url>",
           f"<url><loc>{escape(url('/ueber'))}</loc><changefreq>monthly</changefreq><priority>0.5</priority></url>"]
    for p, eps in pods:
        last = iso(eps[0].publish_at) if eps else ""
        out.append(f"<url><loc>{escape(feed.page_url(p))}</loc>" + (f"<lastmod>{last}</lastmod>" if last else "")
                   + "<changefreq>weekly</changefreq><priority>0.9</priority></url>")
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


def llms_txt(site: str, intro: str, pods: list[tuple[Podcast, list[Episode]]], about: list[tuple[str, str]] | None = None) -> str:
    lines = [f"# {site}", "", f"> {short(intro, 300) or site}", "",
             "Alle Folgen haben eine Beschreibung, Kapitel und ein vollständiges Transkript. "
             "Jede Folge gibt es auch als reinen Text (Markdown).", ""]
    if about:
        lines += [f"## Über das Podcast-Studio", ""]
        for q, a in about:
            lines += [f"### {q}", "", a, ""]
    for p, eps in pods:
        lines += [f"## {p.title}", "", f"{short(p.description or p.subtitle, 300)}", "",
                  f"- [Podcast-Seite]({feed.page_url(p)})", f"- [Podcast als Text]({feed.page_url(p)}/podcast.md)", f"- [RSS-Feed]({url('/feed/' + p.slug + '.xml')})", ""]
        for e in eps:
            lines.append(f"- [{e.title}]({feed.page_url(p, e)}/episode.md): {short(e.description or e.summary, 200)}")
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
