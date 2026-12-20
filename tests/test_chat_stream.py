import json

from app import chat


class FakeResp:
    status_code = 200

    def __init__(self, events):
        self.events = events

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def iter_lines(self):
        for ev in self.events:
            yield "event: x"
            yield "data: " + json.dumps(ev)


def _delta(t):
    return {"type": "content_block_delta", "delta": {"type": "text_delta", "text": t}}


def test_answer_stream_liefert_teile_und_ende(monkeypatch):
    monkeypatch.setattr(chat, "_prepare", lambda q, h, i: ("sys", [{"role": "user", "content": q}], []))
    evs = [_delta("Hallo "), _delta("Welt."), _delta("\nFOLGEFRAGEN: A | B"), {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}]
    monkeypatch.setattr(chat.httpx, "stream", lambda *a, **k: FakeResp(evs))
    out = list(chat.answer_stream("k", "m", "Frage?", [], {"eps": []}))
    assert [e["t"] for e in out] == ["delta", "delta", "delta", "done"]
    assert out[-1]["answer"] == "Hallo Welt." and out[-1]["followups"] == ["A", "B"]


def test_answer_stream_leer_faellt_auf_normale_antwort_zurueck(monkeypatch):
    monkeypatch.setattr(chat, "_prepare", lambda q, h, i: ("sys", [], []))
    monkeypatch.setattr(chat.httpx, "stream", lambda *a, **k: FakeResp([{"type": "message_delta", "delta": {"stop_reason": "max_tokens"}}]))
    monkeypatch.setattr(chat, "answer", lambda *a, **k: {"answer": "ok", "sources": [], "cards": [], "followups": []})
    out = list(chat.answer_stream("k", "m", "Frage?", [], {"eps": []}))
    assert out[-1]["t"] == "done" and out[-1]["answer"] == "ok" and out[-1]["replace"] is True
