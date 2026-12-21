"""Audio-Zusammenfassung: Sprachausgabe (ElevenLabs), Kontakte und Mails (Brevo)."""
from urllib.parse import quote

import httpx

ELEVEN_URL = "https://api.elevenlabs.io/v1/text-to-speech/{voice}?output_format=mp3_44100_128"
BREVO = "https://api.brevo.com/v3"
DEFAULT_VOICE = "GSjvVOT4K3MvmratUEaq"  # „Gerald Referenz Okt 2026“


class AudioError(RuntimeError):
    pass


def speak(api_key: str, voice_id: str, text: str) -> bytes:
    try:
        r = httpx.post(ELEVEN_URL.format(voice=voice_id or DEFAULT_VOICE), headers={"xi-api-key": api_key, "content-type": "application/json"},
                       json={"text": text, "model_id": "eleven_multilingual_v2", "language_code": "de"}, timeout=180)
    except httpx.HTTPError as ex:
        raise AudioError(f"ElevenLabs nicht erreichbar: {ex}")
    if r.status_code >= 400 or not r.content:
        raise AudioError(f"ElevenLabs lieferte Fehler {r.status_code}: {r.text[:200]}")
    return r.content


def _brevo(key: str, method: str, path: str, body: dict | None = None) -> httpx.Response:
    try:
        return httpx.request(method, BREVO + path, headers={"api-key": key, "accept": "application/json", "content-type": "application/json"},
                             json=body, timeout=30)
    except httpx.HTTPError as ex:
        raise AudioError(f"Brevo nicht erreichbar: {ex}")


def add_contact(key: str, email: str, list_id: int):
    r = _brevo(key, "POST", "/contacts", {"email": email, "listIds": [list_id], "updateEnabled": True})
    if r.status_code >= 400:
        raise AudioError(f"Brevo-Kontakt: Fehler {r.status_code} {r.text[:200]}")


def delete_contact(key: str, email: str):
    r = _brevo(key, "DELETE", "/contacts/" + quote(email, safe=""))
    if r.status_code >= 400 and r.status_code != 404:
        raise AudioError(f"Brevo-Löschung: Fehler {r.status_code}")


def newsletter_optin(key: str, email: str, list_id: int, template_id: int, redirect: str):
    r = _brevo(key, "POST", "/contacts/doubleOptinConfirmation",
               {"email": email, "includeListIds": [list_id], "templateId": template_id, "redirectionUrl": redirect})
    if r.status_code >= 400:
        raise AudioError(f"Brevo-Bestätigungsmail: Fehler {r.status_code} {r.text[:200]}")


def send_result(key: str, sender_email: str, sender_name: str, to: str, question: str, link: str):
    text = (f"Guten Tag,\n\nhier ist Ihre Audio-Zusammenfassung zur Frage:\n„{question}“\n\n"
            f"Anhören oder herunterladen:\n{link}\n\n"
            "Sie hören zuerst eine kurze gesprochene Zusammenfassung, danach die passenden Originalstellen aus den Gesprächen.\n"
            "Der Link gilt 30 Tage. Danach löschen wir die Datei und Ihre E-Mail-Adresse, sofern Sie nicht dem Newsletter zugestimmt haben.\n\n"
            "Podcast-Studio, Prof. Dr. Gerald Lembke\nhttps://podcast-studio.eu\n")
    html = "<p>" + text.replace("&", "&amp;").replace("<", "&lt;").replace("\n\n", "</p><p>").replace("\n", "<br>") + "</p>"
    html = html.replace(link, f'<a href="{link}">{link}</a>')
    r = _brevo(key, "POST", "/smtp/email", {"sender": {"email": sender_email, "name": sender_name or "Podcast-Studio"}, "to": [{"email": to}],
                                            "subject": "Ihre Audio-Zusammenfassung vom Podcast-Studio", "textContent": text, "htmlContent": html})
    if r.status_code >= 400:
        raise AudioError(f"Brevo-Versand: Fehler {r.status_code} {r.text[:200]}")
