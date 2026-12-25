import json
from datetime import datetime

from app import kurzfragen

GUT = json.dumps({"frage": "Wie lerne ich mit KI besser?",
                  "antwort": "Du lernst besser, wenn du erst selbst denkst. Danach prüft die KI dein Ergebnis. So bleibt das Wissen bei dir."}, ensure_ascii=False)


def test_parse_regeln():
    assert kurzfragen.parse(GUT)[0] == "Wie lerne ich mit KI besser?"
    assert kurzfragen.parse("{}") == ("", "")
    assert kurzfragen.parse("kein JSON") is None
    schlecht = GUT.replace("Danach prüft die KI dein Ergebnis", "Es geht nicht nur um die KI")
    assert kurzfragen.parse(schlecht) is None


def test_neue_folge_wird_einmal_gefuellt(monkeypatch):
    from app.db import SessionLocal
    from app.main import set_setting, get_setting
    from app.models import Episode, Organization, Podcast, Setting
    monkeypatch.setattr(kurzfragen, "ask", lambda *a: GUT)
    seg = json.dumps([{"start": 0, "end": 5, "text": "Hallo."}])
    with SessionLocal() as db:
        alt_key = get_setting(db, "anthropic_api_key")
        set_setting(db, "anthropic_api_key", "test")
        o = Organization(name="KurzAuto")
        db.add(o); db.flush()
        p = Podcast(org_id=o.id, title="A", slug="kurzauto")
        db.add(p); db.flush()
        neu = Episode(podcast_id=p.id, title="Neu", permalink="neu", status="published", proc_status="done",
                      publish_at=datetime(2026, 12, 25, 0, 0), audio_final="x.mp3", transcript_segments=seg)
        alt = Episode(podcast_id=p.id, title="Alt", permalink="alt", status="published", proc_status="done",
                      publish_at=datetime(2026, 11, 1), audio_final="x.mp3", transcript_segments=seg)
        db.add_all([neu, alt]); db.flush()
        db.query(Setting).filter(Setting.key == f"kurz_auto:{neu.id}").delete()
        db.commit()
        kurzfragen._tried.clear()
        kurzfragen.SEIT, seit = datetime(2026, 12, 25), kurzfragen.SEIT
        kurzfragen.run(limit=50)
        db.refresh(neu); db.refresh(alt)
        assert alt.kurzantwort == "" or alt.kurzantwort is None
        if neu.kurzfrage:  # nur wenn die Folge als veröffentlicht zählt (Datum nicht in der Zukunft)
            assert neu.kurz_stand
            neu.kurzfrage = neu.kurzantwort = ""
            db.commit()
            kurzfragen._tried.clear()
            kurzfragen.run(limit=50)
            db.refresh(neu)
            assert not neu.kurzfrage
        else:
            raise AssertionError("neue Folge wurde nicht gefüllt")
        set_setting(db, "anthropic_api_key", alt_key)
        db.delete(p); db.flush(); db.delete(o); db.commit()
