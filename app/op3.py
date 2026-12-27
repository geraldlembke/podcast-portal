"""OP3-Zahlen als Gegenprobe: liest die Downloads eines Podcasts bei op3.dev ab.

Sie werden neben die eigene Messung gestellt und nie damit verrechnet.
"""
import time
from datetime import date, datetime

import httpx

API = "https://op3.dev/api/1"
_CACHE: dict = {}


def _abfragen(token: str, guid: str, since: date) -> dict:
    with httpx.Client(headers={"Authorization": f"Bearer {token}"}, timeout=8.0) as client:
        r = client.get(f"{API}/shows/{guid}", params={"episodes": "include"})
        if r.status_code == 404:
            return {"error": "OP3 kennt diesen Podcast noch nicht. Das dauert nach dem Einbau einige Tage."}
        if r.status_code in (401, 403):
            return {"error": "OP3 lehnt den Zugangsschlüssel ab. Bitte in den Einstellungen neu eintragen."}
        r.raise_for_status()
        show = r.json()
        item_guid = {e["id"]: e.get("itemGuid") for e in show.get("episodes") or []}
        total, per_guid, first, token_next = 0, {}, None, None
        for _ in range(10):  # höchstens 200.000 Zeilen
            params = {"start": since.isoformat(), "limit": 20000, "format": "json"}
            if token_next:
                params["continuationToken"] = token_next
            r = client.get(f"{API}/downloads/show/{show['showUuid']}", params=params)
            r.raise_for_status()
            data = r.json()
            for row in data.get("rows") or []:
                total += 1
                g = item_guid.get(row.get("episodeId"))
                if g:
                    per_guid[g] = per_guid.get(g, 0) + 1
                if first is None or row["time"] < first:
                    first = row["time"]
            token_next = data.get("continuationToken")
            if not token_next:
                break
    return {"total": total, "per_guid": per_guid, "url": show.get("statsPageUrl", ""),
            "partial": bool(token_next),
            "first": datetime.fromisoformat(first[:19]) if first else None}


def downloads(token: str, guid: str, since: date) -> dict:
    """Ergebnis eine Stunde merken, Fehler zwei Minuten. Die Seite darf nie an OP3 scheitern."""
    key = (token, guid, since)
    hit = _CACHE.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    try:
        out = _abfragen(token, guid, since)
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        out = {"error": "OP3 ist gerade nicht erreichbar. Bitte später neu laden."}
    _CACHE[key] = (time.monotonic() + (120 if "error" in out else 3600), out)
    return out
