"""Keynote-Seiten (Pillar-Seiten) auf gerald-lembke.de/keynote.

Eine neue Pillar-Seite wird nur hier eingetragen. Sie erscheint dann
- im Fuß jeder öffentlichen Seite,
- unter jeder Folge, deren Schlagwörter, Titel oder Beschreibung zum Thema passen,
- auf den Themenseiten, deren Thema zur Keynote gehört.
"""
import re

from .models import Episode

KEYNOTE_HUB = "https://gerald-lembke.de/keynote/"
MAX_PER_EPISODE = 2

KEYNOTES = [
    {
        "slug": "ki-strategie-mittelstand",
        "url": "https://gerald-lembke.de/keynote/ki-strategie-mittelstand/",
        "title": "KI-Strategie im Mittelstand",
        "teaser": "Warum die meisten KI-Piloten keinen Ertrag bringen und was die erfolgreichen Unternehmen anders machen.",
        # Schlagwörter der Folgen (wie in hubs.TOPICS, kleingeschrieben)
        "tags": ["ki im unternehmen", "mittelstand", "digitale transformation", "change management", "ki-strategie"],
        # Wörter in Titel oder Beschreibung einer Folge
        "words": r"mittelstand|ki-strategie|strategie|im unternehmen|unternehmen|einführ|pilotprojekt|roadmap|business case|roi\b",
        # Themenseiten (hubs.TOPICS slug), auf denen die Keynote erscheint
        "topics": ["kuenstliche-intelligenz", "digitale-transformation"],
    },
]


def _tags(e: Episode) -> set[str]:
    return {t.strip().lower() for t in (e.tags or "").split(",") if t.strip()}


def score(k: dict, e: Episode) -> int:
    """Wie gut eine Folge zur Keynote passt: Schlagwort zählt doppelt, Treffer in Titel oder Beschreibung einfach."""
    s = 2 * len(_tags(e) & set(k["tags"]))
    text = f"{e.title or ''} {e.description or ''} {e.subtitle or ''}".lower()
    if re.search(k["words"], text):
        s += 1
    return s


def for_episode(e: Episode) -> list[dict]:
    hits = [(score(k, e), i, k) for i, k in enumerate(KEYNOTES)]
    hits = [h for h in hits if h[0] > 0]
    hits.sort(key=lambda h: (-h[0], h[1]))
    return [k for _, _, k in hits[:MAX_PER_EPISODE]]


def for_topic(slug: str) -> list[dict]:
    return [k for k in KEYNOTES if slug in k["topics"]]
