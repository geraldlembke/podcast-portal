"""Sammelseiten: Themen (aus den Schlagwörtern der Folgen), Jahresarchive und Fragen aus den Kapiteln.
Alles entsteht aus den vorhandenen Folgendaten, es werden keine Texte erfunden."""
import hashlib
import json
import re
from functools import lru_cache
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import object_session

from .models import Podcast, Episode, Setting

MIN_TOPIC = 5          # eine Themenseite entsteht erst ab so vielen Folgen (kein dünner Inhalt)
ARCHIVE_ABOVE = 40     # ab so vielen Folgen zeigt die Podcast-Seite nur die neuesten und verweist auf die Jahresseiten
RECENT = 20

# Die Schlagwörter der Folgen sind frei getippt. Mehrere Schreibweisen gehören zu einem Thema.
TOPICS = [
    {"slug": "kuenstliche-intelligenz", "title": "Künstliche Intelligenz",
     "intro": "Folgen zu Künstlicher Intelligenz: ChatGPT und andere KI-Werkzeuge, KI im Unternehmen, im Marketing und im Lernen.",
     "tags": ["künstliche intelligenz", "kuenstliche intelligenz", "ki", "ai", "chatgpt", "ki-tools", "ki-toolparty", "toolparty",
              "openai", "ki im unternehmen", "ki-marketing", "microsoft"]},
    {"slug": "digitale-transformation", "title": "Digitale Transformation",
     "intro": "Folgen zur Digitalisierung von Unternehmen: Veränderung im Mittelstand, Change Management und der Weg zu digitalen Arbeitsweisen.",
     "tags": ["digitale transformation", "digitalisierung", "change management", "mittelstand"]},
    {"slug": "marketing", "title": "Digitales Marketing",
     "intro": "Folgen zu Marketing im Netz: Online-Marketing, digitale Kanäle und Werkzeuge für die Kundenansprache.",
     "tags": ["marketing", "digitales marketing", "online-marketing"]},
    {"slug": "fuehrung-und-arbeit", "title": "Führung und Zukunft der Arbeit",
     "intro": "Folgen zu Führung im digitalen Zeitalter: Digital Leadership, New Work und die Zukunft der Arbeit.",
     "tags": ["new work", "leadership", "digital leadership", "digitale führung", "zukunft der arbeit"]},
    {"slug": "lernen-und-bildung", "title": "Digitales Lernen und Bildung",
     "intro": "Folgen zu Bildung und Lernen mit digitalen Medien.",
     "tags": ["digitale bildung", "digitales lernen"]},
    {"slug": "digitale-fitness", "title": "Digitale Fitness",
     "intro": "Folgen zur Frage, wie Menschen im digitalen Alltag fit und handlungsfähig bleiben.",
     "tags": ["digitale fitness"]},
]


def tagset(e: Episode) -> set[str]:
    return {t.strip().lower() for t in (e.tags or "").split(",") if t.strip()}


def all_eps(pods: list[tuple[Podcast, list[Episode]]]) -> list[tuple[Podcast, Episode]]:
    out = [(p, e) for p, eps in pods for e in eps]
    return sorted(out, key=lambda x: x[1].publish_at, reverse=True)


def topic_eps(topic: dict, pods) -> list[tuple[Podcast, Episode]]:
    want = set(topic["tags"])
    return [(p, e) for p, e in all_eps(pods) if tagset(e) & want]


def live_topics(pods) -> list[tuple[dict, list[tuple[Podcast, Episode]]]]:
    """Themen mit genug Folgen, das größte zuerst."""
    out = [(t, items) for t in TOPICS if len(items := topic_eps(t, pods)) >= MIN_TOPIC]
    return sorted(out, key=lambda x: -len(x[1]))


def topics_of(e: Episode, pods) -> list[dict]:
    tags = tagset(e)
    return [t for t, _ in live_topics(pods) if tags & set(t["tags"])]


def years(eps: list[Episode]) -> list[tuple[int, int]]:
    """(Jahr, Anzahl), neuestes Jahr zuerst."""
    c: dict[int, int] = {}
    for e in eps:
        c[e.publish_at.year] = c.get(e.publish_at.year, 0) + 1
    return sorted(c.items(), reverse=True)


@lru_cache(maxsize=1)
def _answers() -> dict:
    """Kurze Antworten zu Kapitelfragen, aus den Transkripten der Folgen verfasst (app/antworten.json).
    Schlüssel: "podcast-slug/folgen-permalink", dann die Kapitelfrage. Fehlt ein Eintrag, gibt es keine Antwort."""
    try:
        return json.loads((Path(__file__).parent / "antworten.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def _clock(sec: int) -> str:
    h, r = divmod(int(sec), 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _auto(pods) -> dict:
    """Automatisch erzeugte Fragen neuer Folgen (autofragen.py), je Folgen-Nummer."""
    db = next((object_session(e) for _, eps in pods for e in eps), None)
    if db is None:
        return {}
    out = {}
    for s in db.scalars(select(Setting).where(Setting.key.like("autofragen:%"))):
        try:
            out[int(s.key.split(":", 1)[1])] = json.loads(s.value or "[]")
        except ValueError:
            pass
    return out


def questions(pods) -> list[dict]:
    """Kapitelüberschriften, die eine Frage sind. Jede führt an die Stelle in der Folge.
    app/antworten.json kann je Frage eine neu formulierte Frage ("q"), eine Kurzantwort aus dem Transkript ("a"),
    einen Hinweis auf einen passenden Vortrag ("cta") oder "hide" enthalten. "topic" legt das Thema nach dem Inhalt fest, sonst gilt das erste passende Schlagwort der Folge."""
    answers = _answers()
    live = [t for t, _ in live_topics(pods)]
    auto = _auto(pods)
    out = []
    for p, eps in pods:
        for e in eps:
            mine = answers.get(f"{p.slug}/{e.permalink}", {})
            tags = tagset(e)
            topic = next((t for t in live if tags & set(t["tags"])), None)
            bytopic = {t["slug"]: t for t in live}
            extra = {_norm(x["q"]): x for x in auto.get(e.id, [])}
            chapters = list(e.final_chapters or [])
            known = {_norm(c.get("title")) for c in chapters}
            chapters += [{"title": k, "start": x["t"]} for k, x in extra.items() if k not in known]
            for c in chapters:
                title = _norm(c.get("title"))
                if not (title.endswith("?") and len(title) > 12):
                    continue
                entry = mine.get(title)
                if isinstance(entry, str):   # alte Form: nur die Antwort
                    entry = {"a": entry}
                entry = entry or ({"a": extra[title]["a"]} if title in extra else {})
                if entry.get("hide"):
                    continue
                t = int(float(c.get("start", 0)))
                out.append({"id": hashlib.sha1(f"{p.slug}/{e.permalink}/{title}".encode()).hexdigest()[:8],
                            "podcast": p, "episode": e, "q": entry.get("q") or title, "t": t, "time": _clock(t),
                            "answer": entry.get("a"), "cta": entry.get("cta"),
                            "topic": bytopic.get(entry.get("topic")) or topic})
    return out


# Akzentfarben je Thema (Seitenteile, Karten, Chips und Kurve nutzen dieselben)
COLORS = {"kuenstliche-intelligenz": "#2563eb", "digitale-transformation": "#7c3aed", "fuehrung-und-arbeit": "#ea7a12",
          "marketing": "#db2777", "lernen-und-bildung": "#16a34a", "digitale-fitness": "#0891b2", "tuerspalt": "#be185d"}


def color(slug: str) -> str:
    return COLORS.get(slug, "#64748b")


# Farben der vier Podcasts: kräftig und gut unterscheidbar (Fortschrittslinie, Kacheln, Podcast- und Folgenseiten)
POD_COLORS = {"profcast-die-digitalitaets-werkstatt": "#2563ff", "jeder-kann-ki-der-ki-news-talk-mit-gerald-und-christopher": "#ff8a00",
              "tuerspalt": "#ff2d87", "x-change-gerald-s-world": "#00b8a9"}


def pod_color(slug: str) -> str:
    return POD_COLORS.get(slug, "#64748b")
