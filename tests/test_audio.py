import json

from app import chat, audioshare, main
from app.models import AudioJob
from app.db import SessionLocal


def test_audio_plan_waehlt_ausschnitte(monkeypatch):
    idx = {"chunks": [{"kind": "Transkript", "eid": 1, "ptitle": "P", "etitle": "E", "text": "Glück entsteht im Alltag viel Glück", "ostart": 10.0, "oend": 40.0,
                       "tf": {"glück": 2}, "len": 3, "boost": 1.0}], "df": {"glück": 1}, "avg": 3}

    class R:
        status_code = 200
        def json(self):
            return {"content": [{"type": "text", "text": json.dumps({"summary": "Glück entsteht im Alltag. " * 6, "clips": [1, 9]})}]}
    monkeypatch.setattr(chat.httpx, "post", lambda *a, **k: R())
    plan = chat.audio_plan("k", "m", "Was ist Glück", idx)
    assert plan["clips"] == [{"eid": 1, "start": 9.7, "end": 40.3, "title": "E", "podcast": "P"}]
    assert "Glück" in plan["summary"]


