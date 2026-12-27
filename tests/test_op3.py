from datetime import date

import httpx

from app import op3

_Client = httpx.Client


def _mit(monkeypatch, handler):
    monkeypatch.setattr(op3.httpx, "Client", lambda **kw: _Client(transport=httpx.MockTransport(handler), **kw))
    op3._CACHE.clear()


def test_zaehlt_und_ordnet_folgen_zu(monkeypatch):
    def handler(req):
        assert req.headers["authorization"] == "Bearer t"
        if "/shows/" in req.url.path:
            return httpx.Response(200, json={"showUuid": "ab", "statsPageUrl": "https://op3.dev/show/ab",
                                             "episodes": [{"id": "e1", "itemGuid": "g1"}]})
        if "continuationToken" not in req.url.params:
            return httpx.Response(200, json={"rows": [{"time": "2026-12-20T10:00:00.000Z", "episodeId": "e1"}],
                                             "continuationToken": "x"})
        return httpx.Response(200, json={"rows": [{"time": "2026-12-21T10:00:00.000Z"}]})
    _mit(monkeypatch, handler)
    out = op3.downloads("t", "guid", date(2026, 12, 1))
    assert (out["total"], out["per_guid"], out["partial"]) == (2, {"g1": 1}, False)
    assert out["first"].date() == date(2026, 12, 20)


def test_fehler_brechen_die_seite_nicht(monkeypatch):
    _mit(monkeypatch, lambda req: httpx.Response(404))
    assert "noch nicht" in op3.downloads("t", "guid", date(2026, 12, 1))["error"]
    _mit(monkeypatch, lambda req: httpx.Response(500))
    assert "nicht erreichbar" in op3.downloads("t", "guid", date(2026, 12, 1))["error"]
