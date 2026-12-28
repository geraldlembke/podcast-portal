from datetime import datetime

from fastapi.testclient import TestClient

from app import keynotes
from app.db import SessionLocal
from app.main import app
from app.models import Episode, Organization, Podcast


def test_zuordnung():
    passt = Episode(title="KI im Mittelstand einführen", description="", tags="")
    passt_tag = Episode(title="Folge 12", description="", tags="KI im Unternehmen")
    fremd = Episode(title="Lernen lernen mit KI", description="Wie Kinder lesen", tags="digitales lernen")
    assert keynotes.for_episode(passt)[0]["slug"] == "ki-strategie-mittelstand"
    assert keynotes.for_episode(passt_tag)[0]["slug"] == "ki-strategie-mittelstand"
    assert keynotes.for_episode(fremd) == []
    assert keynotes.for_topic("digitale-transformation") and not keynotes.for_topic("digitale-fitness")


def test_seiten():
    with TestClient(app) as c:
        with SessionLocal() as db:
            o = Organization(name="KnTest"); db.add(o); db.flush()
            p = Podcast(org_id=o.id, title="Kn (Test)", slug="kntest"); db.add(p); db.flush()
            for i, (t, tags) in enumerate([("KI-Strategie im Mittelstand", "mittelstand"), ("Lesen lernen", "digitales lernen")]):
                db.add(Episode(podcast_id=p.id, title=t, permalink=f"{i}-x", status="published", proc_status="done",
                               audio_final="x.mp3", publish_at=datetime(2026, 1, 5 + i), tags=tags))
            db.commit()
        url = keynotes.KEYNOTES[0]["url"]
        a = c.get("/p/kntest/0-x").text
        b = c.get("/p/kntest/1-x").text
        assert "Dazu als Keynote" in a and url in a
        assert "Dazu als Keynote" not in b
        assert url in b and keynotes.KEYNOTE_HUB in b   # Fußzeile auf jeder Seite
