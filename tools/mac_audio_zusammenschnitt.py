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


MUSIK = Path(__file__).resolve().parent / "musik" / "iron-tower.mp3"  # eigener Song „Iron Tower“, liegt nur auf diesem Mac


def dauer(f):
    import re
    r = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(f)], capture_output=True, text=True)
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", r.stderr)
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def mit_musik(speech, out, intro):
    """Legt den Song unter die Sprache. Einstieg: Musik allein, dann leise unter der Stimme, am Ende ausgeblendet.
    Abschluss: leise unter der Stimme, nach dem letzten Wort noch einmal laut, dann ausgeblendet."""
    d = dauer(speech)
    if intro:
        lead, tail = 3.5, 2.0
        total = lead + d + tail
        vol = "0.12+0.43*clip((%.2f-t)/1.0,0,1)" % (lead - 0.5)
        sp = "adelay=%d,apad" % int(lead * 1000)
        ss = "0"
        fin = ""
    else:
        lead, tail = 0.0, 7.0
        total = d + tail
        vol = "0.12+0.43*clip((t-%.2f)/1.2,0,1)" % max(0.0, d - 0.3)
        sp = "apad"
        ss = "45"
        fin = "afade=t=in:d=1.0,"
    fc = ("[1:a]aformat=sample_rates=44100:channel_layouts=mono,%svolume='%s':eval=frame,afade=t=out:st=%.2f:d=2.5[m];"
          "[0:a]aformat=sample_rates=44100:channel_layouts=mono,%s[s];"
          "[s][m]amix=inputs=2:duration=longest:normalize=0,atrim=0:%.2f,alimiter=limit=0.95[o]") % (fin, vol, total - 2.5, sp, total)
    ff("-i", str(speech), "-ss", ss, "-i", str(MUSIK), "-filter_complex", fc, "-map", "[o]", "-ac", "1", "-ar", "44100", str(out))


def stinger(out, off):
    """Drei Sekunden Musik als Übergang zwischen zwei Originalausschnitten."""
    ff("-ss", str(off), "-t", "5", "-i", str(MUSIK), "-af", "afade=t=in:d=0.4,afade=t=out:st=3.8:d=1.2,volume=0.8", "-ac", "1", "-ar", "44100", str(out))


def build(job, tmp: Path):
    """Gibt (mp3-Bytes, Abschnitte) zurück. Die Abschnitte (Name, Startsekunde) zeichnet die Hörseite als anklickbaren Balken."""
    parts, cache, labels = [], {}, {}
    intro = tmp / "intro.mp3"
    download(job["intro_url"], intro)
    w = tmp / "p0.wav"
    if MUSIK.exists():
        mit_musik(intro, w, True)
    else:
        ff("-i", str(intro), "-ac", "1", "-ar", "44100", str(w))
    parts.append(w)
    labels[w] = ("summary", "Summary")
    gap = tmp / "gap.wav"
    ff("-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-t", "0.9", str(gap))
    if job.get("ad_url"):  # Werbeclip aus den Portal-Einstellungen, zwischen Management Summary und Originalen
        try:
            adsrc = tmp / "werbung.src"
            download(job["ad_url"], adsrc)
            adw = tmp / "werbung.wav"
            ff("-i", str(adsrc), "-ac", "1", "-ar", "44100", str(adw))
            parts += [gap, adw]
            labels[gap] = labels[adw] = ("ad", "Werbung")
        except Exception as ex:
            print("    Werbeclip übersprungen:", ex, flush=True)
    for i, c in enumerate(job["clips"], 1):
        src = cache.get(c["eid"])
        if not src:
            src = cache[c["eid"]] = tmp / f"ep{c['eid']}.audio"
            download(c["audio_url"], src)
        w = tmp / f"p{i}.wav"
        ff("-ss", str(c["start"]), "-to", str(c["end"]), "-i", str(src), "-af", "afade=t=in:d=0.15,afade=t=out:st=%.2f:d=0.4" % max(0.1, c["end"] - c["start"] - 0.4),
           "-ac", "1", "-ar", "44100", str(w))
        if i > 1 and MUSIK.exists():
            st = tmp / f"st{i}.wav"
            stinger(st, 40 + 9 * (i % 8))
            parts += [st, w]
            labels[st] = labels[w] = ("clip%d" % i, "Zitat")
        else:
            g = tmp / f"gap{i}.wav"
            shutil.copy(gap, g)
            parts += [g, w]
            labels[g] = labels[w] = ("clip%d" % i, "Zitat")
    if job.get("outro_url"):  # Handlungsempfehlung, gesprochen; ältere Aufträge haben keinen
        outro = tmp / "outro.mp3"
        download(job["outro_url"], outro)
        w = tmp / "pend.wav"
        if MUSIK.exists():
            mit_musik(outro, w, False)
        else:
            ff("-i", str(outro), "-ac", "1", "-ar", "44100", str(w))
        g = tmp / "gapend.wav"
        shutil.copy(gap, g)
        parts += [g, w]
        labels[g] = labels[w] = ("advice", "Tipp")
    lst = tmp / "list.txt"
    lst.write_text("".join(f"file '{p}'\n" for p in parts))
    out = tmp / "out.mp3"
    ff("-f", "concat", "-safe", "0", "-i", str(lst), "-c:a", "libmp3lame", "-b:a", "128k", str(out))
    sections, t = [], 0.0
    for p in parts:  # Die Pause oder der Übergang vor einem Ausschnitt gehört zu ihm
        kind, label = labels.get(p, (None, None))
        if kind is None:  # Pause nach der Zusammenfassung ohne Werbung: gehört zur Zusammenfassung
            kind, label = ("summary", "Summary")
        if not sections or sections[-1]["id"] != kind:
            sections.append({"id": kind, "label": label, "start": round(t, 1)})
        t += dauer(p)
    return out.read_bytes(), {"sections": sections, "total": round(t, 1)}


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
                mp3, info = build(job, Path(t))
            H["X-Sections"] = json.dumps(info)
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
