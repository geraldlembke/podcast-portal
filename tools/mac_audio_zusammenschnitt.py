#!/usr/bin/env python3
"""Schneidet die Audio-Zusammenfassungen des Podcast Studios auf diesem Mac zusammen und schickt die MP3 ans Portal.
Ablauf je Auftrag: gesprochene Einleitung laden, Originalausschnitte aus den Folgen schneiden, alles mit kurzen Pausen verbinden, hochladen.
Das Portal verschickt danach die E-Mail.
Start: PORTAL_KEY=psu_... python3 mac_audio_zusammenschnitt.py   (Schlüssel aus Einstellungen, Upload-Schlüssel)
Mit WATCH=1 läuft das Skript weiter und fragt alle 60 Sekunden nach neuen Aufträgen. Voraussetzung: ffmpeg (brew install ffmpeg).
Beenden jederzeit mit Strg+C. Ein angefangener Auftrag wird freigegeben."""
import json, os, shutil, subprocess, sys, tempfile, time, urllib.request
from pathlib import Path

BASE = os.environ.get("PORTAL_URL", "https://podcast-studio.eu").rstrip("/")
KEY = os.environ.get("PORTAL_KEY", "").strip()
WATCH = os.environ.get("WATCH", "") == "1"
if not KEY:
    sys.exit("Bitte den Schlüssel setzen: PORTAL_KEY=psu_... python3 mac_audio_zusammenschnitt.py")
if not shutil.which("ffmpeg"):
    sys.exit("ffmpeg fehlt. Installation: brew install ffmpeg")
H = {"Authorization": "Bearer " + KEY}


def call(path, data=None, method=None, raw=None, ctype="application/json"):
    body = raw if raw is not None else (json.dumps(data).encode() if data is not None else None)
    req = urllib.request.Request(BASE + path, headers={**H, "Content-Type": ctype} if body is not None else H, data=body, method=method)
    with urllib.request.urlopen(req, timeout=300) as r:
        return json.loads(r.read())


def download(url, dest):
    with urllib.request.urlopen(urllib.request.Request(url, headers=H), timeout=600) as r, open(dest, "wb") as f:
        while chunk := r.read(1 << 20):
            f.write(chunk)


def ff(*args):
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args], check=True)


def build(job, tmp: Path) -> bytes:
    parts, cache = [], {}
    intro = tmp / "intro.mp3"
    download(job["intro_url"], intro)
    w = tmp / "p0.wav"
    ff("-i", str(intro), "-ac", "1", "-ar", "44100", str(w))
    parts.append(w)
    gap = tmp / "gap.wav"
    ff("-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-t", "0.9", str(gap))
    for i, c in enumerate(job["clips"], 1):
        src = cache.get(c["eid"])
        if not src:
            src = cache[c["eid"]] = tmp / f"ep{c['eid']}.audio"
            download(c["audio_url"], src)
        w = tmp / f"p{i}.wav"
        ff("-ss", str(c["start"]), "-to", str(c["end"]), "-i", str(src), "-af", "afade=t=in:d=0.15,afade=t=out:st=%.2f:d=0.4" % max(0.1, c["end"] - c["start"] - 0.4),
           "-ac", "1", "-ar", "44100", str(w))
        parts += [gap, w]
    if job.get("outro_url"):  # Handlungsempfehlung und Werbeslot, gesprochen; ältere Aufträge haben keinen
        outro = tmp / "outro.mp3"
        download(job["outro_url"], outro)
        w = tmp / "pend.wav"
        ff("-i", str(outro), "-ac", "1", "-ar", "44100", str(w))
        parts += [gap, w]
    lst = tmp / "list.txt"
    lst.write_text("".join(f"file '{p}'\n" for p in parts))
    out = tmp / "out.mp3"
    ff("-f", "concat", "-safe", "0", "-i", str(lst), "-c:a", "libmp3lame", "-b:a", "128k", str(out))
    return out.read_bytes()


def main():
    done = 0
    while True:
        job = call("/api/audio-jobs/next")
        if not job.get("id"):
            if WATCH:
                time.sleep(60)
                continue
            print(f"Fertig. {done} Aufträge übertragen.")
            return
        print(f"[{time.strftime('%H:%M')}] Auftrag {job['id']}: {len(job['clips'])} Ausschnitte", flush=True)
        try:
            with tempfile.TemporaryDirectory() as t:
                mp3 = build(job, Path(t))
            print("   ", call(f"/api/audio-jobs/{job['id']}/result", method="POST", raw=mp3, ctype="audio/mpeg"), flush=True)
            done += 1
        except KeyboardInterrupt:
            call(f"/api/audio-jobs/{job['id']}/release", {}, "POST")
            raise
        except Exception as ex:
            print("    Fehler:", ex, flush=True)
            call(f"/api/audio-jobs/{job['id']}/release?fail=1", {}, "POST")
            time.sleep(10)


if __name__ == "__main__":
    main()
