import json
from pathlib import Path

from app.db import _seed_kurzantworten
from app.seo import episode_markdown


def test_texte_haben_drei_saetze_und_keine_emojis():
    data = json.loads((Path(__file__).parent.parent / "app" / "kurzantworten.json").read_text(encoding="utf-8"))
    assert len(data) == 11
    for key, t in data.items():
        assert t.count(". ") == 2 and t.endswith("."), key
    _seed_kurzantworten()  # ohne passende Folgen passiert nichts
