from datetime import date

from fastapi.testclient import TestClient

from app import berichte, webstats
from app.db import SessionLocal
from app.main import app
from app.models import Event


def test_chatgpt_utm_zaehlt_als_ki():
    assert webstats.classify_ref("", "podcast-studio.eu", "chatgpt.com") == ("ki", "chatgpt.com")
    assert webstats.classify_ref("", "podcast-studio.eu", "newsletter") == ("kampagne", "newsletter")


def test_monatsbericht_zeigt_ki_abrufe_und_fehler():
    ua = {"User-Agent": "Mozilla/5.0 (compatible; GPTBot/1.2)"}
    with TestClient(app) as client:
        client.get("/llms.txt", headers=ua)
        client.get("/gibt-es-nicht", headers=ua)
    with SessionLocal() as db:
        arten = {(e.kind, e.path, e.value) for e in db.query(Event).filter(Event.path.in_(["/llms.txt", "/gibt-es-nicht"]))}
        assert ("bot", "/llms.txt", 200) in arten and ("boterr", "/gibt-es-nicht", 404) in arten
        heute = date.today()
        naechster = date(heute.year + (heute.month == 12), heute.month % 12 + 1, 1)
        html = berichte.bericht_monat(db, naechster)[1]
    for text in ("Was KI-Systeme lesen", "GPTBot", "/gibt-es-nicht", "<b>404</b>", "perplexity.ai"):
        assert text in html
