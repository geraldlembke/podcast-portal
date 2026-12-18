"""KI-Texte über die Anthropic-API. Der Schlüssel steht nur in der Datenbank auf dem eigenen Server."""
import httpx

API_URL = "https://api.anthropic.com/v1/messages"
DEFAULT_MODEL = "claude-sonnet-5-5"
MAX_TRANSCRIPT_CHARS = 120_000


class AIError(RuntimeError):
    pass


BASE_RULES = """Du schreibst Texte für einen Podcast. Schreibe klar, konkret und natürlich auf Deutsch.
Nutze kurze Sätze und keine Fachbegriffe, die niemand versteht. Erfinde nichts: Nenne nur Inhalte, die im Transkript vorkommen.
Vermeide Gegenüberstellungen nach dem Muster „nicht X, sondern Y“ oder „nicht nur X, sondern auch Y“ und Sätze wie „Das ist kein A, das ist B“.
Keine Emojis, keine Floskeln wie „In dieser Folge tauchen wir ein“. Gib nur den verlangten Text aus, ohne Einleitung und ohne Anführungszeichen drumherum."""

TASKS = {
    "titel": "Schreibe einen Titel für diese Folge: eine starke Aussage aus dem Gespräch, die neugierig macht, höchstens 70 Zeichen. Nur der Titel.",
    "untertitel": "Schreibe einen Untertitel für diese Folge in einem Satz mit höchstens 140 Zeichen. Nur der Untertitel.",
    "beschreibung": "Schreibe die Beschreibung der Folge für die Hörer-Apps: ein kurzer Einstieg (2 Sätze), dann eine Liste der Themen mit je einer Zeile, die mit „- “ beginnt, dann ein Satz zum Mitmachen. Insgesamt höchstens 1200 Zeichen.",
    "shownotes": "Schreibe ausführliche Shownotes: kurze Zusammenfassung in 3 bis 4 Sätzen, dann die Themen als Liste mit „- “ und je ein bis zwei Sätzen, dann ein Abschnitt „Zum Ausprobieren“ mit konkreten Anregungen aus der Folge. Nur Inhalte aus dem Transkript.",
    "schlagworte": "Nenne 8 bis 10 passende Schlagworte für diese Folge, durch Komma getrennt, ohne Hashtags. Nur die Liste.",
    "kapitel": "Teile die Folge in 5 bis 12 Kapitel. Schreibe jede Zeile als „m:ss Titel“ (Zeit aus den Zeitmarken des Transkripts, erste Zeile 0:00, Titel höchstens 50 Zeichen). Nur die Zeilen.",
    "social": "Schreibe einen Beitragstext für LinkedIn und Instagram zu dieser Folge: eine starke erste Zeile, 3 bis 5 kurze Zeilen, am Ende ein Hinweis zum Anhören. 2 bis 4 passende Hashtags. Höchstens 900 Zeichen.",
}


def _ts(sec: float) -> str:
    s = int(sec)
    return f"{s // 60}:{s % 60:02d}"


def transcript_for_prompt(segments: list[dict]) -> str:
    txt = "\n".join(f"[{_ts(s['start'])}] {s['text']}" for s in segments)
    return txt[:MAX_TRANSCRIPT_CHARS]


def generate(api_key: str, model: str, what: str, *, podcast_title: str, podcast_desc: str, style: str,
             episode_title: str, segments: list[dict], hint: str = "") -> str:
    if what not in TASKS:
        raise AIError("Unbekannte Aufgabe.")
    if not api_key:
        raise AIError("Es ist noch kein API-Schlüssel hinterlegt. Trage ihn unter Einstellungen ein.")
    if not segments:
        raise AIError("Es gibt noch kein Transkript. Erstelle zuerst das Transkript im gleichnamigen Reiter.")
    system = BASE_RULES + (f"\n\nSchreibstil dieses Podcasts:\n{style}" if style.strip() else "")
    user = (f"Podcast: {podcast_title}\n{podcast_desc}\n\nArbeitstitel der Folge: {episode_title}\n\n"
            f"Transkript mit Zeitmarken:\n{transcript_for_prompt(segments)}\n\nAufgabe: {TASKS[what]}"
            + (f"\n\nZusätzlicher Hinweis: {hint}" if hint else ""))
    try:
        r = httpx.post(API_URL, headers={"x-api-key": api_key, "anthropic-version": "2023-06-01",
                                          "content-type": "application/json"},
                       json={"model": model or DEFAULT_MODEL, "max_tokens": 2000, "system": system,
                             "messages": [{"role": "user", "content": user}]}, timeout=120)
    except httpx.HTTPError as ex:
        raise AIError(f"Keine Verbindung zur KI: {ex}")
    if r.status_code == 401:
        raise AIError("Der API-Schlüssel wird nicht akzeptiert. Bitte prüfe ihn unter Einstellungen.")
    if r.status_code == 400 and "credit" in r.text.lower():
        raise AIError("Das Guthaben im Anthropic-Konto ist aufgebraucht. Bitte unter Billing aufladen.")
    if r.status_code >= 400:
        raise AIError(f"Die KI meldet einen Fehler ({r.status_code}): {r.text[:300]}")
    parts = r.json().get("content", [])
    return "".join(p.get("text", "") for p in parts if p.get("type") == "text").strip()


def check_key(api_key: str, model: str) -> str:
    """Schickt eine winzige Anfrage an die KI und gibt bei Erfolg einen kurzen Hinweis zurück."""
    if not api_key:
        raise AIError("Es ist noch kein API-Schlüssel hinterlegt.")
    try:
        r = httpx.post(API_URL, headers={"x-api-key": api_key, "anthropic-version": "2023-06-01",
                                          "content-type": "application/json"},
                       json={"model": model or DEFAULT_MODEL, "max_tokens": 16,
                             "messages": [{"role": "user", "content": "Antworte nur mit dem Wort: bereit"}]}, timeout=30)
    except httpx.HTTPError as ex:
        raise AIError(f"Keine Verbindung zur KI: {ex}")
    if r.status_code == 401:
        raise AIError("Der API-Schlüssel wird nicht akzeptiert.")
    if r.status_code == 404:
        raise AIError(f"Das Modell „{model or DEFAULT_MODEL}“ wurde nicht gefunden. Bitte den Modellnamen prüfen.")
    if r.status_code == 400 and "credit" in r.text.lower():
        raise AIError("Der Schlüssel ist gültig, aber das Guthaben im Anthropic-Konto ist aufgebraucht.")
    if r.status_code >= 400:
        raise AIError(f"Die KI meldet einen Fehler ({r.status_code}): {r.text[:200]}")
    parts = r.json().get("content", [])
    answer = "".join(p.get("text", "") for p in parts if p.get("type") == "text").strip()
    return f"Der Schlüssel funktioniert. Antwort der KI: „{answer}“"
