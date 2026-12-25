"""Automatik im Hintergrund: Für jede Folge aller Podcasts entsteht zuerst das Transkript und daraus die Kapitel.
Das gilt für Folgen, die schon da sind, und für alle neuen (Import und Upload). Vorhandene Kapitel bleiben unberührt."""
import json
import os
import re
import threading
import time
from pathlib import Path

INTERVAL = 120  # Sekunden zwischen zwei Durchgängen
_tried_chapters: set[int] = set()
_started = False


def enabled() -> bool:
    return os.environ.get("AUTO_PIPELINE", "1") != "0"


def start():
    global _started
    if _started or not enabled():
        return
    _started = True
    threading.Thread(target=_loop, name="autopilot", daemon=True).start()


def _loop():
    time.sleep(20)
    while True:
        try:
            run_once()
        except Exception:
            pass
        try:
            from . import autofragen
            autofragen.run()
        except Exception:
            pass
        try:
            from . import kurzfragen
            kurzfragen.run()
        except Exception:
            pass
        time.sleep(INTERVAL)


def parse_chapter_lines(text: str, parse_time) -> list[dict]:
    out = []
    for line in text.splitlines():
        m = re.match(r"\s*([\d:.,]+)\s+(.+)", line)
        if m and (t := parse_time(m.group(1))) is not None:
            out.append({"start": t, "title": m.group(2).strip().strip("„“\"")[:80]})
    return sorted(out, key=lambda c: c["start"])


def next_job():
    """Liefert ("transcript"|"chapters", episode_id) oder None."""
    from sqlalchemy import select
    from .db import SessionLocal
    from .models import Episode
    from .main import get_setting
    with SessionLocal() as db:
        key = get_setting(db, "anthropic_api_key")
        eps = [e for e in db.scalars(select(Episode).order_by(Episode.id))
               if e.proc_status == "done" and e.audio_orig and Path(e.audio_orig).exists()]
        # Kapitel zuerst: Das geht in Sekunden und braucht nur das vorhandene Transkript.
        # Die Transkription dauert pro Folge lange und hält die Kapitel sonst tagelang auf.
        if key:
            for e in eps:
                if (e.transcript_status == "done" and e.segments and not e.chapter_list
                        and e.id not in _tried_chapters):
                    return ("chapters", e.id)
        for e in eps:
            if e.transcript_status == "none" and not e.segments:
                return ("transcript", e.id)
    return None


def run_once(limit: int = 50):
    from . import ai, transcribe
    from .db import SessionLocal
    from .models import Episode
    from .main import get_setting, parse_time, embed_chapters
    for _ in range(limit):
        job = next_job()
        if not job:
            return
        kind, eid = job
        if kind == "transcript":
            transcribe.run_for_episode(eid)
            with SessionLocal() as db2:
                e2 = db2.get(Episode, eid)
                if e2 and e2.transcript_status == "done":
                    _announce(e2)
            continue
        _tried_chapters.add(eid)
        with SessionLocal() as db:
            e = db.get(Episode, eid)
            p = e.podcast
            try:
                text = ai.generate(get_setting(db, "anthropic_api_key"), get_setting(db, "ai_model", ai.DEFAULT_MODEL), "kapitel",
                                   podcast_title=p.title, podcast_desc=p.description, style=p.ai_style,
                                   episode_title=e.title, segments=e.segments)
            except Exception:
                continue
            chapters = parse_chapter_lines(text, parse_time)
            if len(chapters) < 2:
                continue
            e.chapters = json.dumps(chapters, ensure_ascii=False)
            embed_chapters(e)
            db.commit()
            _announce(e)


def _announce(e):
    """Meldet die Folgenseite an Bing & Co. (IndexNow), sobald Kapitel oder Transkript neu sind."""
    import asyncio
    from . import feed, seo
    try:
        asyncio.run(seo.ping_indexnow([feed.page_url(e.podcast, e), feed.page_url(e.podcast, e) + "/episode.md", seo.url("/llms-full.txt")]))
    except Exception:
        pass
