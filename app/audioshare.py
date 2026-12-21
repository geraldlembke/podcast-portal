"""Audio-Zusammenfassung: Sprachausgabe (ElevenLabs), Kontakte und Mails (Brevo)."""
import base64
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
                       json={"text": text, "model_id": "eleven_multilingual_v2", "language_code": "de", "voice_settings": VOICE_SETTINGS}, timeout=180)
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


# Lebendigere Sprechweise: weniger Stabilität lässt die Betonung stärker schwanken, Stil und Sprecher-Verstärkung betonen die Stimme
VOICE_SETTINGS = {"stability": 0.32, "similarity_boost": 0.8, "style": 0.5, "use_speaker_boost": True, "speed": 1.0}
INTRO_GREETING = ("Ich bin Gerald Lembke. Vielen Dank für die Frage in deinem Podcast-Studio. Dazu gibt es einiges an Material. "
                  "Zunächst meine Zusammenfassung und anschließend die originalen Tonaufnahmen.")
INTRO_BRIDGE = "Soweit von mir die Zusammenfassung zu deiner Frage. Höre jetzt einige ausgewählte originale Zitate aus den Podcasts."
OUTRO_SLOT = ("Das war dein persönlicher Podcast aus meinem Wissen. Alle Folgen findest du auf podcast-studio.eu. "
              "Wenn du Unterstützung bei KI und Digitalisierung in deinem Unternehmen suchst, lade mich gern zu einem Vortrag oder einer Beratung ein. "
              "Ich bin Gerald Lembke. Bis zum nächsten Mal.")
AUDIO_TEMPLATE_ID = 240  # Brevo-Vorlage „Podcast-Studio: Audio-Zusammenfassung“ (Portal-Design)
MAX_ATTACH = 2_800_000  # Bytes; Brevo erlaubt höchstens 4 MB je Mail, Base64 braucht ein Drittel mehr


def send_result(key: str, sender_email: str, sender_name: str, to: str, question: str, link: str, mp3: bytes | None = None, mp3_link: str = ""):
    sender = {"email": sender_email, "name": sender_name or "Podcast-Studio"}
    attach = [{"content": base64.b64encode(mp3).decode(), "name": "Audio-Zusammenfassung.mp3"}] if mp3 and len(mp3) <= MAX_ATTACH else None
    body = {"sender": sender, "to": [{"email": to}], "templateId": AUDIO_TEMPLATE_ID, "params": {"FRAGE": question, "LINK": link, "MP3": mp3_link or link, "ANHANG": "ja" if attach else ""}}
    if attach:
        body["attachment"] = attach
    r = _brevo(key, "POST", "/smtp/email", body)
    if r.status_code in (400, 404):  # Vorlage fehlt oder ist ungültig: schlichter Text als Rückfall
        text = (f"Guten Tag,\n\nhier ist Ihre Audio-Zusammenfassung als Link und Anhang zu Ihrer Frage auf podcast-studio.eu:\n„{question}“\n\n"
                f"Jetzt anhören:\n{link}\n\n"
                "Der Link gilt 30 Tage. Danach löschen wir die Datei.\n\n"
                "Viel Vergnügen und Erfolg,\nProf. Dr. Gerald Lembke\n")
        html = "<p>" + text.replace("&", "&amp;").replace("<", "&lt;").replace("\n\n", "</p><p>").replace("\n", "<br>") + "</p>"
        html = html.replace(link, f'<a href="{link}">{link}</a>')
        body = {"sender": sender, "to": [{"email": to}], "subject": "Ihre Audio-Zusammenfassung vom Podcast-Studio", "textContent": text, "htmlContent": html}
        if attach:
            body["attachment"] = attach
        r = _brevo(key, "POST", "/smtp/email", body)
    if r.status_code >= 400:
        raise AudioError(f"Brevo-Versand: Fehler {r.status_code} {r.text[:200]}")
