import json
from datetime import datetime

from fastapi.testclient import TestClient

from app import seo
from app.db import SessionLocal, _rename_neue_episode
from app.main import app
from app.models import Episode, Organization, Podcast


def test_titel():
    assert seo.kurzname("PROFCAST (Über Digitale Transformation)") == "PROFCAST"
    assert seo.kurzname("Der KI-News-Talk (Über Künstliche Intelligenz)") == "KI-News-Talk"
    assert seo.kurzname("X-Change – (Über Alt & Jung)") == "X-Change"
    assert seo.page_title("Kurzer Titel", "PROFCAST") == "Kurzer Titel | PROFCAST"
    assert seo.page_title("x" * 60, "PROFCAST") == "x" * 60


def test_umbenennen_weiterleiten_und_schema():
    with TestClient(app, follow_redirects=False) as c:
        with SessionLocal() as db:
            o = Organization(name="GeoTest")
            db.add(o); db.flush()
            p = Podcast(org_id=o.id, title="Geo (Test)", slug="geotest")
            db.add(p); db.flush()
            e = Episode(podcast_id=p.id, title="Über KI im Alltag", permalink="7-neue-episode", status="published",
                        proc_status="done", audio_final="x.mp3", publish_at=datetime(2026, 1, 5),
                        kurzfrage="Was bringt KI im Alltag?", kurzantwort="KI spart dir Zeit. Du prüfst das Ergebnis. So bleibst du sicher.")
            db.add(e); db.commit()
        _rename_neue_episode()
        r = c.get("/p/geotest/7-neue-episode/episode.md")
        assert r.status_code == 301 and r.headers["location"] == "/p/geotest/7-ueber-ki-im-alltag/episode.md"
        page = c.get("/p/geotest/7-ueber-ki-im-alltag").text
        assert "<title>Über KI im Alltag | Geo</title>" in page
        ld = page.split('application/ld+json">')[1].split("</script>")[0]
        assert any(n.get("mainEntity", {}).get("name") == "Was bringt KI im Alltag?" for n in json.loads(ld)["@graph"])
        assert 'content="KI spart dir Zeit.' in page
        assert "- [Was bringt KI im Alltag?](" in c.get("/llms.txt").text
        assert c.get("/p/geotest/gibt-es-nicht").status_code == 404
        with SessionLocal() as db:
            p = db.query(Podcast).filter_by(slug="geotest").one()
            o = db.get(Organization, p.org_id)
            db.delete(p); db.flush(); db.delete(o); db.commit()
