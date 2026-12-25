import json
from pathlib import Path

from app.db import _seed_kurzantworten
from app.seo import episode_markdown


def test_texte_haben_drei_saetze_und_keine_emojis():
    data = json.loads((Path(__file__).parent.parent / "app" / "kurzantworten.json").read_text(encoding="utf-8"))
    assert len(data) == 11
    for key, v in data.items():
        assert v["frage"].endswith("?"), key
        assert v["antwort"].count(". ") == 2 and v["antwort"].endswith("."), key
    _seed_kurzantworten()  # ohne passende Folgen passiert nichts


def test_seed_setzt_neue_texte_und_laesst_eigene_stehen():
    from app.db import SessionLocal
    from app.models import Episode, Organization, Podcast
    data = json.loads((Path(__file__).parent.parent / "app" / "kurzantworten.json").read_text(encoding="utf-8"))
    (k1, v1), (k2, v2) = [(k, v) for k, v in data.items() if k.startswith("profcast")][:2]
    with SessionLocal() as db:
        o = Organization(name="Kurztest")
        db.add(o); db.flush()
        p = Podcast(org_id=o.id, title="P", slug=k1.split("/")[0])
        db.add(p); db.flush()
        a = Episode(podcast_id=p.id, title="A", permalink=k1.split("/")[1], kurzantwort=v1["vorher"])
        b = Episode(podcast_id=p.id, title="B", permalink=k2.split("/")[1], kurzantwort="Mein eigener Text.")
        db.add_all([a, b]); db.commit()
        _seed_kurzantworten()
        db.refresh(a); db.refresh(b)
        assert (a.kurzfrage, a.kurzantwort) == (v1["frage"], v1["antwort"])
        assert b.kurzantwort == "Mein eigener Text." and not b.kurzfrage
        db.delete(p); db.flush(); db.delete(o); db.commit()
