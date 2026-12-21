import shutil
import subprocess
from pathlib import Path

import app.main as main
from app import audio, autoad, config
from app.db import SessionLocal, init_db
from app.models import Episode, Organization, Podcast, Setting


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

    done = []
    while (eid := autoad.next_pending()) and len(done) < 5:
        main.process_episode(eid)
        done.append(eid)
    assert sorted(done) == sorted(ids)
    with SessionLocal() as db:
        a, b = db.get(Episode, ids[0]), db.get(Episode, ids[1])
        assert a.auto_ad == spot and b.auto_ad == -spot
        assert a.proc_status == b.proc_status == "done"
        assert abs(a.duration - 40) < 0.5 and abs(b.duration - 40) < 0.5  # 36 s + 4 s Spot / unverändert 40 s
        assert abs(a.to_final(25.0) - 29.0) < 0.3
        db.get(Podcast, a.podcast_id).auto_ad_asset_id = 0  # ausschalten: Spot wird wieder entfernt
        db.commit()
    assert autoad.next_pending() == ids[0]
    main.process_episode(ids[0])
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
