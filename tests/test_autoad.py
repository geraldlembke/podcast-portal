import shutil
import subprocess
from pathlib import Path

import app.main as main
from app import audio, autoad, config
from app.db import SessionLocal, init_db
from app.models import Asset, Episode, Organization, Podcast, Setting


def _noise(path: Path, seconds: float, seed: int, volume: float = 0.3):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"anoisesrc=d={seconds}:r=44100:a={volume}:seed={seed}", str(path)], check=True)


def _join(out: Path, *parts: Path):
    cmd = ["ffmpeg", "-v", "error", "-y"]
    for p in parts:
        cmd += ["-i", str(p)]
    subprocess.run(cmd + ["-filter_complex", f"concat=n={len(parts)}:v=0:a=1", "-b:a", "128k", str(out)], check=True)


def test_werbung_nach_dem_jingle(tmp_path):
    init_db()
    for name, secs, seed in (("jingle", 16, 1), ("talk", 20, 2), ("anders", 20, 3), ("spot", 4, 4)):
        _noise(tmp_path / f"{name}.wav", secs, seed)
    folge, fremd = tmp_path / "folge.mp3", tmp_path / "fremd.mp3"
    _join(folge, tmp_path / "jingle.wav", tmp_path / "talk.wav")
    _join(fremd, tmp_path / "anders.wav", tmp_path / "talk.wav")
    assert abs(autoad.find_jingle_end(folge, tmp_path / "jingle.wav") - 16) < 0.3
    assert autoad.find_jingle_end(fremd, tmp_path / "jingle.wav") is None

    with SessionLocal() as db:
        org = Organization(name="Werbetest")
        db.add(org)
        db.flush()
        p = Podcast(org_id=org.id, slug=autoad.SEED_SLUG, title="KI News Talk")
        db.add(p)
        db.flush()
        ids = []
        (config.DATA_DIR / "audio" / "final").mkdir(parents=True, exist_ok=True)
        for src in (folge, fremd):
            e = Episode(podcast_id=p.id, title=src.stem, permalink=src.stem, proc_status="done")
            db.add(e)
            db.flush()
            final = config.DATA_DIR / "audio" / "final" / f"{e.guid}.mp3"
            shutil.copyfile(src, final)
            e.audio_orig, e.audio_final = str(src), str(final)
            ids.append(e.id)
        db.commit()
    autoad.seed()
    with SessionLocal() as db:  # im Test ersetzt das Rauschen die echte Vorlage und den Spot
        p = db.get(Episode, ids[0]).podcast
        amap = {a.id: a for a in p.assets}
        shutil.copyfile(tmp_path / "jingle.wav", amap[p.auto_ad_jingle_id].path)
        shutil.copyfile(tmp_path / "spot.wav", amap[p.auto_ad_asset_id].path)
        spot = p.auto_ad_asset_id
        # Standard-Intro und -Outro dürfen an eine fertige Folge nicht noch einmal angehängt werden
        for kind, src in (("intro", "spot"), ("outro", "spot")):
            a = Asset(podcast_id=p.id, kind=kind, name=kind, path=str(tmp_path / f"{src}.wav"))
            db.add(a)
            db.flush()
            setattr(p, f"{kind}_asset_id", a.id)
        db.commit()

    done = []
    while (eid := autoad.next_pending()) and len(done) < 5:
        main.process_episode(eid)
        done.append(eid)
    assert sorted(done) == sorted(ids)
    with SessionLocal() as db:
        a, b = db.get(Episode, ids[0]), db.get(Episode, ids[1])
        assert a.auto_ad == spot and b.auto_ad == -spot
        assert a.proc_status == b.proc_status == "done"
        assert abs(a.duration - 40) < 0.5  # 36 s + 4 s Spot, ohne Intro und Outro
        assert abs(b.duration - 48) < 0.5  # ohne Jingle: 40 s mit Intro und Outro je 4 s, ohne Spot
        assert abs(a.to_final(25.0) - 29.0) < 0.3
        # Rohaufnahme ohne Jingle, Jingle kommt aus dem Intro: Werbung direkt nach dem Intro
        intro = next(x for x in b.podcast.assets if x.kind == "intro")
        intro.path = str(tmp_path / "jingle.wav")
        b.auto_ad = 0
        db.commit()
    main.process_episode(ids[1])
    with SessionLocal() as db:
        a, b = db.get(Episode, ids[0]), db.get(Episode, ids[1])
        assert b.auto_ad == spot and abs(b.duration - 64) < 0.5  # 16 Intro + 4 Spot + 40 + 4 Outro
        db.get(Podcast, a.podcast_id).auto_ad_asset_id = 0  # ausschalten
        db.commit()
    assert autoad.next_pending() is None  # „keine“: vorhandene Folgen werden nicht angefasst
    main.process_episode(ids[0])  # neu berechnet ohne Werbung, Intro und Outro trotzdem nicht doppelt
    with SessionLocal() as db:
        assert abs(db.get(Episode, ids[0]).duration - 36) < 0.5
    assert autoad.next_pending() is None
    with SessionLocal() as db:  # aufräumen, die anderen Tests teilen sich die Datenbank
        p = db.get(Episode, ids[0]).podcast
        org = p.org
        db.delete(p)
        db.delete(org)
        db.delete(db.get(Setting, autoad.SEED_FLAG))
        db.commit()


def test_sprechpause_zwischen_minute_3_und_5(tmp_path):
    for name, secs, seed in (("a", 150, 5), ("b", 70, 6), ("c", 60, 7)):
        _noise(tmp_path / f"{name}.wav", secs, seed)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-t", "0.8",
                    str(tmp_path / "stille.wav")], check=True)
    kurz_pause = tmp_path / "pause_kurz.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-t", "0.4",
                    str(kurz_pause)], check=True)
    lang, ohne = tmp_path / "lang.mp3", tmp_path / "ohne.mp3"
    # Pause bei 150 s (zu früh), Pause bei 220 s (0,8 s) und bei 280 s (0,4 s): die längste im Fenster gewinnt
    _join(lang, tmp_path / "a.wav", tmp_path / "stille.wav", tmp_path / "b.wav", tmp_path / "stille.wav",
          tmp_path / "c.wav", kurz_pause, tmp_path / "c.wav")
    t = autoad.find_pause(lang)
    assert t is not None and abs(t - (150.8 + 70 + 0.4)) < 0.7
    _noise(tmp_path / "x.wav", 100, 8)
    _join(ohne, tmp_path / "x.wav")
    assert autoad.find_pause(ohne) is None  # zu kurz für das Fenster
