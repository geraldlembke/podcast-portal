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




def _idx():
    return {"chunks": [{"kind": "Transkript", "eid": 1, "ptitle": "P", "etitle": "E", "text": "Glück entsteht im Alltag viel Glück", "ostart": 10.0, "oend": 40.0,
                        "tf": {"glück": 2}, "len": 3, "boost": 1.0}], "df": {"glück": 1}, "avg": 3}


def _fake(monkeypatch, texts):
    calls = []

    class R:
        status_code = 200
        def __init__(self, t): self.t = t
        def json(self): return {"content": [{"type": "text", "text": self.t}], "stop_reason": "end_turn"}

    def post(*a, **k):
        calls.append(1)
        return R(texts[min(len(calls) - 1, len(texts) - 1)])
    monkeypatch.setattr(chat.httpx, "post", post)
    return calls


def test_audio_plan_zeilenumbrueche_im_text(monkeypatch):
    satz = "Glück entsteht im Alltag.\n\nEs wächst mit kleinen Schritten. " * 3
    _fake(monkeypatch, ['```json\n{"summary": "' + satz + '", "clips": [1]}\n```'])
    plan = chat.audio_plan("k", "m", "Was ist Glück", _idx())
    assert len(plan["summary"]) > 80 and plan["clips"][0]["eid"] == 1


def test_audio_plan_antwort_ohne_json(monkeypatch):
    _fake(monkeypatch, ["Glück entsteht im Alltag und wächst mit kleinen Schritten. " * 3])
    plan = chat.audio_plan("k", "m", "Was ist Glück", _idx())
    assert len(plan["summary"]) > 80 and plan["clips"]


def test_audio_plan_zweiter_versuch(monkeypatch):
    calls = _fake(monkeypatch, ["Hm.", json.dumps({"summary": "Glück entsteht im Alltag. " * 6, "clips": [1]})])
    plan = chat.audio_plan("k", "m", "Was ist Glück", _idx())
    assert len(calls) == 2 and plan["clips"]


def test_clean_summary_entfernt_json_reste():
    from app.chat import clean_summary
    assert clean_summary('{"summary": "Glück entsteht im Alltag.", "clips": [1]}') == "Glück entsteht im Alltag."
    assert clean_summary('```json\n{"summary": "Glück entsteht im Alltag. Mehr dazu.') == "Glück entsteht im Alltag. Mehr dazu."
    assert clean_summary("Ganz normaler Text.") == "Ganz normaler Text."
