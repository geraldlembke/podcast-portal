"""Umzug von einem anderen Hoster: Prüfliste für den neuen Feed, die Folgen kurz vor dem Wechsel und die Weiterleitung."""
import httpx
from defusedxml import ElementTree as ET

from . import feed, importer


def _row(status: str, title: str, detail: str = "") -> dict:
    return {"status": status, "title": title, "detail": detail}  # status: ok | warn | fail


def own_feed_checks(p, eps) -> tuple[list[dict], dict]:
    rows = []
    try:
        root = ET.fromstring(feed.build_feed(p, moved=True))
        ch = root.find("channel")
    except Exception:
        return [_row("fail", "Der neue Feed ist kein gültiges XML.")], {}
    rows.append(_row("ok", "Der neue Feed ist gültiges XML."))
    missing = [n for n, v in (("Titel", p.title), ("Beschreibung", p.description), ("Autor", p.author),
                              ("Sprache", p.language), ("Kategorie", p.category), ("Cover", p.cover_path)) if not v]
    rows.append(_row("fail" if missing else "ok", "Pflichtangaben des Podcasts" if not missing else
                     "Es fehlen Angaben: " + ", ".join(missing), "Zu ergänzen unter „Allgemein“." if missing else ""))
    if not eps:
        rows.append(_row("fail", "Der neue Feed enthält noch keine veröffentlichten Folgen.", "Zuerst den Import aus dem alten Feed starten."))
        return rows, {}
    rows.append(_row("ok", f"Der neue Feed enthält {len(eps)} veröffentlichte Folgen."))
    bad = [e.title for e in eps if not e.final_bytes or not e.guid]
    rows.append(_row("fail" if bad else "ok", "Jede Folge hat Audiodatei und Kennung (GUID)." if not bad
                     else "Folgen ohne Audiodatei oder Kennung: " + ", ".join(bad[:5])))
    try:  # erste Audiodatei öffentlich abrufbar?
        with importer._client() as c:
            r = c.head(feed.media_url(p, eps[0]))
        okm = r.status_code < 400
        rows.append(_row("ok" if okm else "fail", "Die Audiodatei der neuesten Folge ist öffentlich abrufbar." if okm
                         else f"Die Audiodatei der neuesten Folge antwortet mit Fehler {r.status_code}."))
    except Exception as ex:
        rows.append(_row("warn", "Die Audiodatei der neuesten Folge konnte nicht abgerufen werden.", str(ex)[:160]))
    return rows, {(e.source_guid or e.guid): e.title for e in eps}


def old_feed_checks(old_url: str, new_url: str, new_guids: dict) -> list[dict]:
    rows = []
    if not old_url:
        return [_row("warn", "Die Adresse des alten Feeds fehlt.", "Trage sie oben ein, dann vergleiche ich die Folgen und prüfe die Weiterleitung.")]
    # 1) Leitet die alte Adresse weiter?
    try:
        with httpx.Client(follow_redirects=False, timeout=20, headers={"User-Agent": "PodcastPortal-Check/1.0"},
                          event_hooks={"request": [lambda r: importer._check_host(str(r.url))]}) as c:
            r = c.get(old_url)
        loc = r.headers.get("location", "")
        if r.status_code in (301, 308) and loc.rstrip("/") == new_url.rstrip("/"):
            rows.append(_row("ok", "Die alte Adresse leitet dauerhaft (301) auf den neuen Feed weiter."))
        elif r.status_code in (301, 308):
            rows.append(_row("warn", "Die alte Adresse leitet dauerhaft weiter, aber auf eine andere Adresse.", loc))
        elif r.status_code in (302, 303, 307):
            rows.append(_row("warn", f"Die alte Adresse leitet nur vorläufig weiter ({r.status_code}).",
                             "Apps und Verzeichnisse brauchen eine dauerhafte Weiterleitung (301)."))
        elif r.status_code < 400:
            rows.append(_row("warn", "Die alte Adresse liefert noch den alten Feed. Die Weiterleitung ist noch nicht eingerichtet.",
                             "Richte sie beim bisherigen Hoster ein, sobald alle Prüfungen oben grün sind."))
        else:
            rows.append(_row("fail", f"Die alte Adresse antwortet mit Fehler {r.status_code}."))
    except importer.ImportError_ as ex:
        rows.append(_row("fail", str(ex)))
        return rows
    except Exception as ex:
        rows.append(_row("fail", "Die alte Adresse ist nicht erreichbar.", str(ex)[:160]))
        return rows
    # 2) Folgen und Kennungen vergleichen (Folgen des alten Feeds; folgt Weiterleitungen)
    try:
        info, items = importer.parse_feed(importer.fetch_bytes(old_url))
    except Exception as ex:
        rows.append(_row("warn", "Der alte Feed konnte nicht gelesen werden, die Folgen sind nicht verglichen.", str(ex)[:160]))
        return rows
    old = {i["guid"]: i["title"] for i in items if i["guid"]}
    if rows and rows[0]["status"] == "ok" and not old:
        return rows
    if not old:
        rows.append(_row("warn", "Der alte Feed enthält keine Folgen."))
        return rows
    gone = [t for g, t in old.items() if g not in new_guids]
    extra = [t for g, t in new_guids.items() if g not in old]
    if gone:
        rows.append(_row("fail", f"{len(gone)} Folge(n) des alten Feeds fehlen oder haben eine andere Kennung (GUID).",
                         "Sonst erscheinen sie in den Apps doppelt oder gar nicht: " + "; ".join(gone[:5])))
    else:
        rows.append(_row("ok", f"Alle {len(old)} Folgen des alten Feeds sind mit gleicher Kennung (GUID) im neuen Feed."))
    if extra:
        rows.append(_row("warn", f"{len(extra)} Folge(n) gibt es nur im neuen Feed.", "; ".join(extra[:5])))
    return rows
