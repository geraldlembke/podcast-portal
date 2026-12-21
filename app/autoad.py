"""Werbung automatisch nach dem Jingle: Der Vorspann wird am Ton wiedererkannt, dahinter kommt der Spot.
Gilt für neue und für vorhandene Folgen. Die Originalaufnahme bleibt unverändert."""
import shutil
import subprocess
import threading
import time
from pathlib import Path

from . import audio, config

SR = 8000
SEED_SLUG = "jeder-kann-ki-der-ki-news-talk-mit-gerald-und-christopher"
SEED_FLAG = "seed_autoad_kinews"


def _pcm(path: Path, seconds: float):
    import numpy as np
    p = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-t", f"{seconds:.3f}", "-i", str(path), "-vn",
                        "-ac", "1", "-ar", str(SR), "-f", "f32le", "-"], capture_output=True)
    if p.returncode != 0 or not p.stdout:
        raise audio.AudioError("Audio nicht lesbar: " + p.stderr.decode(errors="replace")[-300:])
    return np.frombuffer(p.stdout, dtype=np.float32).astype(np.float64)


def find_jingle_end(orig: Path, jingle: Path, min_score: float = 0.6) -> float | None:
    """Sekunde in der Aufnahme, an der der Vorspann endet. None, wenn er am Anfang nicht vorkommt.
    Die Vorlage darf hinten etwas Stille enthalten; verglichen wird ohne die letzten 4,5 Sekunden."""
    import numpy as np
    ref = _pcm(jingle, 90)
    tpl = ref[:len(ref) - int(4.5 * SR)] if len(ref) > 12 * SR else ref
    sig = _pcm(orig, len(ref) / SR + 10)
    if len(tpl) < SR or len(sig) < len(tpl):
        return None
    n = 1 << (len(sig) + len(tpl)).bit_length()
    corr = np.fft.irfft(np.fft.rfft(sig, n) * np.conj(np.fft.rfft(tpl, n)), n)[:len(sig) - len(tpl) + 1]
    total = np.concatenate(([0.0], np.cumsum(sig * sig)))
    energy = total[len(tpl):] - total[:-len(tpl)]
    score = corr / np.sqrt(np.maximum(energy * np.dot(tpl, tpl), 1e-9))
    k = int(np.argmax(score))
    return round(k / SR + len(ref) / SR, 2) if score[k] >= min_score else None


def find_pause(orig: Path, lo: float = 180.0, hi: float = 300.0) -> float | None:
    """Sekunde einer Sprechpause zwischen lo und hi (Standard: Minute 3 bis 5).
    Gesucht wird das Ende eines Satzes: Stille von mindestens 0,35 s, bevorzugt die längste.
    Geschnitten wird in der Mitte der Pause. None, wenn die Aufnahme dafür zu kurz ist oder keine Pause hat."""
    import re
    dur = audio.probe_duration(orig)
    hi = min(hi, dur - 20)
    if hi - lo < 10:
        return None
    for noise, min_len in ((-38, 0.5), (-34, 0.35), (-30, 0.25)):
        p = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-ss", f"{lo - 5:.2f}", "-t", f"{hi - lo + 10:.2f}",
                            "-i", str(orig), "-vn", "-af", f"silencedetect=n={noise}dB:d={min_len}", "-f", "null", "-"],
                           capture_output=True)
        text = p.stderr.decode(errors="replace")
        starts = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", text)]
        ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", text)]
        best = None
        for a, b in zip(starts, ends):
            a, b = a + lo - 5, b + lo - 5
            mid = (a + b) / 2
            if lo <= mid <= hi and (best is None or b - a > best[0]):
                best = (b - a, mid)
        if best:
            return round(best[1], 2)
    return None


def seed() -> None:
    """Richtet die Werbung für den KI News Talk einmalig ein. Danach gilt, was in der Verwaltung eingestellt ist."""
    from sqlalchemy import select
    from .db import SessionLocal
    from .models import Asset, Podcast, Setting
    with SessionLocal() as db:
        if db.get(Setting, SEED_FLAG):
            return
        p = db.scalar(select(Podcast).where(Podcast.slug == SEED_SLUG))
        if not p:
            return
        made = {}
        for kind, name, file in (("vorspann", "Vorspann KI News Talk", "jingle-ki-news-talk.mp3"),
                                 ("ad", "Werbung PROFCAST", "werbung-profcast.mp3")):
            a = Asset(podcast_id=p.id, kind=kind, name=name, path="")
            db.add(a)
            db.flush()
            dest = config.DATA_DIR / "assets" / f"{p.id}_{a.id}.mp3"
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(Path(__file__).parent / "seed" / file, dest)
            a.path, a.duration = str(dest), audio.probe_duration(dest)
            made[kind] = a.id
        p.auto_ad_asset_id, p.auto_ad_jingle_id = made["ad"], made["vorspann"]
        db.add(Setting(key=SEED_FLAG, value="1"))
        db.commit()


PROF_SLUG = "profcast-die-digitalitaets-werkstatt"
PROF_FLAG = "seed_autoad_profcast_tuerspalt"


def seed_profcast() -> None:
    """Einmalig: Der Türspalt-Spot läuft in allen PROFCAST-Folgen. Danach gilt, was in der Verwaltung eingestellt ist."""
    from sqlalchemy import select
    from .db import SessionLocal
    from .models import Asset, Podcast, Setting
    with SessionLocal() as db:
        if db.get(Setting, PROF_FLAG):
            return
        p = db.scalar(select(Podcast).where(Podcast.slug == PROF_SLUG))
        if not p:
            return
        a = Asset(podcast_id=p.id, kind="ad", name="Werbung Türspalt", path="")
        db.add(a)
        db.flush()
        dest = config.DATA_DIR / "assets" / f"{p.id}_{a.id}.mp3"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(Path(__file__).parent / "seed" / "werbung-tuerspalt.mp3", dest)
        a.path, a.duration = str(dest), audio.probe_duration(dest)
        if not p.auto_ad_asset_id:
            p.auto_ad_asset_id = a.id
        db.add(Setting(key=PROF_FLAG, value="1"))
        db.commit()


def reset_once() -> None:
    """Einmalig: Der erste Durchlauf hat Intro und Outro doppelt angehängt. Alle Folgen neu berechnen."""
    from sqlalchemy import update
    from .db import SessionLocal
    from .models import Episode, Setting
    with SessionLocal() as db:
        if db.get(Setting, "autoad_reset_1"):
            return
        db.execute(update(Episode).where(Episode.auto_ad != 0).values(auto_ad=0))
        db.add(Setting(key="autoad_reset_1", value="1"))
        db.commit()


def next_pending() -> int | None:
    """Die nächste vorhandene Folge, der die eingestellte Werbung noch fehlt.
    Bei „keine“ passiert nichts: Bereits eingebaute Werbung bleibt in den alten Folgen."""
    from sqlalchemy import select, func
    from .db import SessionLocal
    from .models import Episode, Podcast
    wanted = func.coalesce(Podcast.auto_ad_asset_id, 0)
    with SessionLocal() as db:
        return db.scalar(
            select(Episode.id).join(Podcast, Episode.podcast_id == Podcast.id)
            .where(Episode.proc_status == "done", Episode.audio_orig != "",
                   wanted > 0, func.coalesce(Episode.auto_ad, 0) != wanted,
                   func.coalesce(Episode.auto_ad, 0) != -wanted)
            .order_by(Episode.publish_at.desc()).limit(1))


def _loop(process) -> None:
    time.sleep(20)
    while True:
        try:
            eid = next_pending()
            if eid:
                process(eid)
                time.sleep(2)
                continue
        except Exception as ex:
            print("Werbung nach dem Jingle:", ex, flush=True)
        time.sleep(60)


def start(process) -> None:
    threading.Thread(target=_loop, args=(process,), name="autoad", daemon=True).start()
