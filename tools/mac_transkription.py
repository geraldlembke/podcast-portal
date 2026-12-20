#!/usr/bin/env python3
"""Transkribiert Folgen des Podcast Studios auf diesem Mac (kostenlos, lokal) und schickt die Transkripte ans Portal.
Start: PORTAL_KEY=psu_... python3 mac_transkription.py   (Schlüssel aus Einstellungen, Upload-Schlüssel)
Beenden jederzeit mit Strg+C. Angefangene Folgen werden freigegeben."""
import json, os, sys, tempfile, time, urllib.request

BASE = os.environ.get("PORTAL_URL", "https://podcast-studio.eu").rstrip("/")
KEY = os.environ.get("PORTAL_KEY", "").strip()
MODEL = os.environ.get("WHISPER_MODEL", "mlx-community/whisper-large-v3-turbo")
if not KEY:
    sys.exit("Bitte den Schlüssel setzen: PORTAL_KEY=psu_... python3 mac_transkription.py")
H = {"Authorization": "Bearer " + KEY}


def call(path, data=None, method=None):
    req = urllib.request.Request(BASE + path, headers={**H, "Content-Type": "application/json"} if data is not None else H,
                                 data=json.dumps(data).encode() if data is not None else None, method=method)
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read())


def main():
    import mlx_whisper
    done = 0
    while True:
        job = call("/api/transcribe/next")
        if not job.get("id"):
            print(f"Fertig. {done} Folgen übertragen.")
            return
        eid = job["id"]
        print(f"[{time.strftime('%H:%M')}] {job['title']}", flush=True)
        try:
            with tempfile.NamedTemporaryFile(suffix=".audio") as f:
                req = urllib.request.Request(job["audio_url"], headers=H)
                with urllib.request.urlopen(req, timeout=600) as r:
                    while chunk := r.read(1 << 20):
                        f.write(chunk)
                f.flush()
                res = mlx_whisper.transcribe(f.name, path_or_hf_repo=MODEL, language=job.get("language") or "de")
            segs = [{"start": s["start"], "end": s["end"], "text": s["text"]} for s in res["segments"]]
            print("   ", call(f"/api/transcribe/{eid}", {"segments": segs}), flush=True)
            done += 1
        except KeyboardInterrupt:
            call(f"/api/transcribe/{eid}/release", {}, "POST")
            raise
        except Exception as ex:
            print("    Fehler:", ex, flush=True)
            call(f"/api/transcribe/{eid}/release?fail=1", {}, "POST")
            time.sleep(30)


if __name__ == "__main__":
    main()
