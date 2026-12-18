"""Transkription mit faster-whisper, läuft auf dem eigenen Server (CPU). Das Modell wird beim ersten Mal heruntergeladen."""
import json
import os
import threading
from pathlib import Path

from . import config

MODEL_NAME = os.environ.get("WHISPER_MODEL", "medium")
_model = None
_lock = threading.Lock()


def _get_model():
    global _model
    if _model is None:
        from faster_whisper import WhisperModel  # erst bei Bedarf laden, spart Start-Zeit und Speicher
        _model = WhisperModel(MODEL_NAME, device="cpu", compute_type="int8",
                              download_root=str(config.DATA_DIR / "models"),
                              cpu_threads=int(os.environ.get("WHISPER_THREADS", "0")) or 0)
    return _model


def _decode(path: Path):
    """Audio mit ffmpeg in 16-kHz-Mono lesen. Das ist unabhängig vom Dateiformat und von der Version der Whisper-Bibliothek."""
    import subprocess
    import numpy as np
    p = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", "16000",
                        "-f", "f32le", "-"], capture_output=True)
    if p.returncode != 0 or not p.stdout:
        raise RuntimeError("Audio nicht lesbar: " + p.stderr.decode(errors="replace")[-300:])
    return np.frombuffer(p.stdout, dtype=np.float32)


def transcribe_file(path: Path, language: str = "de") -> list[dict]:
    with _lock:
        model = _get_model()
        segs, _info = model.transcribe(_decode(path), language=language or None, vad_filter=True, beam_size=5)
        return [{"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text.strip()} for s in segs if s.text.strip()]


def run_for_episode(eid: int):
    from .db import SessionLocal
    from .models import Episode
    with SessionLocal() as db:
        e = db.get(Episode, eid)
        if not e or not e.audio_orig:
            return
        e.transcript_status = "processing"
        db.commit()
        try:
            segs = transcribe_file(Path(e.audio_orig), e.podcast.language)
            e.transcript_segments = json.dumps(segs, ensure_ascii=False)
            e.transcript_status = "done" if segs else "error"
        except Exception:
            e.transcript_status = "error"
        db.commit()
