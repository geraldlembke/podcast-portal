"""RSS-Feed mit Apple-Tags und Podcast-Namespace (Transkript, Kapitel). Die GUID jeder Folge bleibt für immer gleich."""
import html
import json
import re
from datetime import timezone
from email.utils import format_datetime
from xml.etree import ElementTree as ET

from . import config, linkfix
from .models import Podcast, Episode, now

NS = {
    "itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd",
    "content": "http://purl.org/rss/1.0/modules/content/",
    "atom": "http://www.w3.org/2005/Atom",
    "podcast": "https://podcastindex.org/namespace/1.0",
    "psc": "http://podlove.org/simple-chapters",
}
for k, v in NS.items():
    ET.register_namespace(k, v)


def _t(parent, tag, text=None, **attrs):
    prefix, _, name = tag.partition(":")
    el = ET.SubElement(parent, f"{{{NS[prefix]}}}{name}" if name else tag, {k: str(v) for k, v in attrs.items()})
    if text is not None:
        el.text = str(text)
    return el


def md_lite(text: str) -> str:
    """Kleine Umwandlung von Klartext in HTML: Absätze, Aufzählungen, **fett**, Links."""
    out, in_list = [], False
    for block in re.split(r"\n{2,}", linkfix.zeilen(text or "").strip()):
        lines = [l for l in block.split("\n") if l.strip()]
        if lines and all(re.match(r"\s*[-•*]\s+", l) for l in lines):
            out.append("<ul>" + "".join(f"<li>{_inline(re.sub(r'^\s*[-•*]\s+', '', l))}</li>" for l in lines) + "</ul>")
        elif lines:
            out.append("<p>" + "<br>".join(_inline(l) for l in lines) + "</p>")
    return "\n".join(out)


def _link(m) -> str:
    """Satzzeichen bleiben außerhalb des Links, verwaiste Adressen werden ersetzt oder gestrichen."""
    url, rest = linkfix.trenne(m.group(1))
    if m.group(1).endswith(")") and "(" in m.group(1) and linkfix.pruefe(m.group(1)) != m.group(1):
        url, rest = m.group(1), ""  # z. B. ".../(Chrom-Extension)"
    neu = linkfix.pruefe(url)
    return rest if neu is None else f'<a href="{neu}">{neu}</a>{rest}'


def _inline(s: str) -> str:
    s = html.escape(s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"(https?://[^\s<]+)", _link, s)
    return s


OP3_PREFIX = "https://op3.dev/e/"


def media_url(podcast: Podcast, ep: Episode, op3: bool = False) -> str:
    url = f"{config.BASE_URL}/media/{podcast.slug}/{ep.guid}.mp3"
    if op3 and url.startswith("https://"):
        # OP3 zählt mit und leitet den Hörer an unseren Server weiter
        return OP3_PREFIX + url[len("https://"):]
    return url


def page_url(podcast: Podcast, ep: Episode | None = None) -> str:
    base = f"{config.BASE_URL}/p/{podcast.slug}"
    return f"{base}/{ep.permalink}" if ep else base


def cover_url(podcast: Podcast, ep: Episode | None = None) -> str:
    if ep and ep.cover_path:
        return f"{config.BASE_URL}/cover/{podcast.slug}/{ep.guid}.jpg"
    if podcast.cover_path:
        return f"{config.BASE_URL}/cover/{podcast.slug}.jpg"
    return ""


def fmt_duration(sec: float) -> str:
    s = int(round(sec))
    return f"{s // 3600:02d}:{(s % 3600) // 60:02d}:{s % 60:02d}"


def published_episodes(podcast: Podcast) -> list[Episode]:
    n = now()
    eps = [e for e in podcast.episodes if e.audio_final and e.proc_status == "done" and e.publish_at
           and e.status in ("published", "scheduled") and e.publish_at <= n]
    return sorted(eps, key=lambda e: e.publish_at, reverse=True)


def chapters_json(ep: Episode) -> dict:
    chs = [{"startTime": round(c["start"], 1), "title": c["title"]} for c in ep.final_chapters]
    return {"version": "1.2.0", "chapters": chs}


def full_name(names: str) -> str:
    """Anzeige von Autorennamen: "Gerald" allein wird "Gerald Lembke", ein "und" zwischen Namen wird "&"."""
    n = (names or "").strip()
    if n == "Gerald":
        return "Gerald Lembke"
    return re.sub(r"\s+und\s+", " & ", n)


def _people(names: str) -> list[str]:
    """Zerlegt "Sonja & Gerald" oder "Gerald und Sonja" in einzelne Namen."""
    return [n.strip() for n in re.split(r"\s*(?:&|,|\bund\b|\band\b)\s*", names or "") if n.strip()]


def build_feed(podcast: Podcast, moved: bool = False, op3: bool = False) -> bytes:
    rss = ET.Element("rss", {"version": "2.0"})
    ch = ET.SubElement(rss, "channel")
    ET.SubElement(ch, "title").text = podcast.title
    ET.SubElement(ch, "link").text = page_url(podcast)
    ET.SubElement(ch, "description").text = podcast.description or podcast.title
    ET.SubElement(ch, "language").text = podcast.language
    if podcast.copyright:
        ET.SubElement(ch, "copyright").text = podcast.copyright
    ET.SubElement(ch, "generator").text = "Podcast-Portal"
    _t(ch, "atom:link", href=f"{config.BASE_URL}/feed/{podcast.slug}.xml", rel="self", type="application/rss+xml")
    if moved:  # Umzug von einem anderen Hoster: Hinweis für Apple Podcasts auf die neue Adresse
        _t(ch, "itunes:new-feed-url", f"{config.BASE_URL}/feed/{podcast.slug}.xml")
    eps = published_episodes(podcast)
    if eps:
        ET.SubElement(ch, "lastBuildDate").text = format_datetime(eps[0].publish_at.replace(tzinfo=timezone.utc))
    _t(ch, "itunes:author", full_name(podcast.author) or podcast.title)
    if podcast.copyright:
        _t(ch, "podcast:license", podcast.copyright)
    for name in _people(podcast.author):
        attrs = {"role": "host"}
        if name.lower().startswith("gerald"):
            attrs["href"] = "https://gerald-lembke.de/"
        _t(ch, "podcast:person", name, **attrs)
    _t(ch, "itunes:summary", podcast.description or podcast.title)
    if podcast.subtitle:
        _t(ch, "itunes:subtitle", podcast.subtitle)
    _t(ch, "itunes:explicit", "true" if podcast.explicit else "false")
    _t(ch, "itunes:type", podcast.podcast_type)
    own = _t(ch, "itunes:owner")
    _t(own, "itunes:name", full_name(podcast.author) or podcast.title)
    if podcast.owner_email:
        _t(own, "itunes:email", podcast.owner_email)
    if podcast.keywords:
        _t(ch, "itunes:keywords", podcast.keywords)
    _t(ch, "itunes:category", text=podcast.category)
    if cover_url(podcast):
        _t(ch, "itunes:image", href=cover_url(podcast))
        img = ET.SubElement(ch, "image")
        ET.SubElement(img, "url").text = cover_url(podcast)
        ET.SubElement(img, "title").text = podcast.title
        ET.SubElement(img, "link").text = page_url(podcast)
    _t(ch, "podcast:guid", podcast.guid)

    for e in eps:
        it = ET.SubElement(ch, "item")
        ET.SubElement(it, "title").text = e.title
        ET.SubElement(it, "link").text = page_url(podcast, e)
        ET.SubElement(it, "description").text = e.description or e.summary or e.title
        shown = e.shownotes or e.summary
        if shown:
            ET.SubElement(it, f"{{{NS['content']}}}encoded").text = md_lite(shown)
        ET.SubElement(it, "guid", isPermaLink="false").text = e.source_guid or e.guid
        ET.SubElement(it, "pubDate").text = format_datetime(e.publish_at.replace(tzinfo=timezone.utc))
        ET.SubElement(it, "enclosure", url=media_url(podcast, e, op3), length=str(e.final_bytes), type="audio/mpeg")
        _t(it, "itunes:title", e.title)
        if e.subtitle:
            _t(it, "itunes:subtitle", e.subtitle)
        _t(it, "itunes:summary", e.description or e.summary or e.title)
        _t(it, "itunes:duration", fmt_duration(e.duration))
        _t(it, "itunes:episodeType", e.episode_type)
        if e.episode_type == "full" or podcast.podcast_type == "serial":
            _t(it, "itunes:episode", e.number)
        if e.season:
            _t(it, "itunes:season", e.season)
            _t(it, "podcast:season", e.season)
        _t(it, "itunes:explicit", "true" if (e.explicit or podcast.explicit) else "false")
        if e.authors:
            _t(it, "itunes:author", full_name(e.authors))
        if e.tags:
            _t(it, "itunes:keywords", e.tags)
        if cover_url(podcast, e):
            _t(it, "itunes:image", href=cover_url(podcast, e))
        if e.segments:
            _t(it, "podcast:transcript", url=f"{page_url(podcast, e)}/transcript.vtt", type="text/vtt", language=podcast.language)
            _t(it, "podcast:transcript", url=f"{page_url(podcast, e)}/transcript.srt", type="application/x-subrip", language=podcast.language)
        if e.chapter_list:
            _t(it, "podcast:chapters", url=f"{page_url(podcast, e)}/chapters.json", type="application/json+chapters")
            # Podlove Simple Chapters: Spotify liest Kapitel von fremden Hostern in diesem Format
            psc = _t(it, "psc:chapters", version="1.2")
            for c in e.final_chapters:
                _t(psc, "psc:chapter", start=_ts(c["start"], False), title=c["title"])
    ET.indent(rss)
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(rss, encoding="utf-8")


def _ts(sec: float, comma: bool) -> str:
    ms = int(round(sec * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}{',' if comma else '.'}{ms:03d}"


def transcript_vtt(segments: list[dict]) -> str:
    out = ["WEBVTT", ""]
    for s in segments:
        out += [f"{_ts(s['start'], False)} --> {_ts(s['end'], False)}", s["text"].strip(), ""]
    return "\n".join(out)


def transcript_srt(segments: list[dict]) -> str:
    out = []
    for i, s in enumerate(segments, 1):
        out += [str(i), f"{_ts(s['start'], True)} --> {_ts(s['end'], True)}", s["text"].strip(), ""]
    return "\n".join(out)
