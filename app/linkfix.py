"""Verwaiste Links in Shownotes: ersetzen oder entfernen, ohne die Texte in der Datenbank zu ändern.

Stand der Linkprüfung: 29.12.2026. Gilt für Webseite und Feed (beide laufen durch feed.md_lite).
"""
import re

BASIS = "https://gerald-lembke.de/"
KONTAKT = BASIS + "keynote/#kontakt"

# Adresse (ohne https://, www. und Schrägstrich am Ende, klein) -> neue Adresse
ERSETZEN = {
    "gerald-lembke.de/kontakt": KONTAKT,
    "gerald-lembke.de/keynote/wie-ki-tools-bei-mitarbeitern-zu-erschoepfungen-fuehren": BASIS + "keynote/ki-weiterbildung-mitarbeiter/",
    "calendly.com/gerald-lembke/strategiegespraech": KONTAKT,
    "rednermappe.gerald-lembke.de": BASIS + "keynote/",
    "amazon.de/verzockte-zukunft-potenzial-generation-verspielen": BASIS + "buecher",
    "youtube.com/c/geraldlembkekünstliche": "https://www.youtube.com/@GeraldLembke",
    "kortex-notebooklm.com/(chrom-extension)": "https://www.kortex-notebooklm.com/",
    "respeecher.com/-": "https://www.respeecher.com/",
    "stifterverband.org/sites/default/files/2025-01/ki-kompetenzenindeutschen_unternehmen.pdf":
        "https://www.stifterverband.org/sites/default/files/2025-01/ki-kompetenzen_in_deutschen_unternehmen.pdf",
}

# Adressen, die es nicht mehr gibt und für die nichts passt
ENTFERNEN = {
    "gerald-lembke.de/zukunft",
    "learn.xyz",
    "supertools.therundown.ai/gpts",
    "seotraininglondon.org/chart-gpt3-google-sheets",
    "apps.apple.com/us/app/id1659285044",
    "zdnet.com/article/metas-latest-a-i-model-will-make-content-available-in-hundreds-of-languages",
    "magicstudio.com/pic2prompt",
    "t1p.de/heinz-kamp",
    "modernworkannounce.event.microsoft.com/?ranmid=24542",
    "hu.ma.ne/aipin",
    "chatgpt-prompt-splitter.jjdiaz.dev",
    "chatgpt4search.com",
    "stockai",
    "der-rhetoriktrainer.de",
    "der-rhetoriktrainer.de/virtual-reality-rhetoriktraining",
    "dialogify.io/blog/de/wo-ki-im-b2b-auf-empathie-trifft",
    "dialogify.io/blog/de/der-erste-ai-concierge-im-hotel-matterhorn-focus",
    "dialogify.io/blog/de/der-erste-ai-weinsommelier-integriert-mit-shopify",
    "rethinking-business.de",
    "coaching.ju.mp",
    "magdableckmann.at/7-goldene-online-regeln",
    "magdableckmann.at/masterclass-webinare-ohne-lampenfieber",
    "amazon.de/oculus-",
    "insightsforprofessionals.com/de-de/it/analytics/top-business-intelligence-mistakes",
    "wuv.de/archiv/darum-will-blackwood-seven-keine-mediaagentur-mehr-sein",
    "wuv.de/suche/scaffold?addsearch=künstliche+intelligenz",
    "hubpost.mediaworx.com",
    "visualmakers.de/tool/webflow",
    "visualmakers.de/tool/softr",
    "visualmakers.de/tool/workato",
    "mmnews.de/aktuelle-presse/170244-umfrage-mehrheit-fuerchtet-digitale-angriffe-auf-bundestagswahl",
    "performance.one/erkenntnisse/kann-kuenstliche-intelligenz-die-kreativen-ersetzen",
    "achtsame-wirtschaft.de/startseite.html",
    "achtsame-wirtschaft.de/mindful-business-commitment.html",
    "strategyand.pwc.com/de/de/presse/2019/digitale-stagnation.html",
    "mein-digitalberater.de/mini-class",
    "dhpreneur.de",
    "mc-rn.de",
    "dgps.de/index.php?id=143&amp;tx_ttnews%5btt_news%5d=1829&amp;chash=40f4fcf6ddaffc629b9370f6e6232dbf",
    "dgps.de/index.php?id=143&tx_ttnews%5btt_news%5d=1829&chash=40f4fcf6ddaffc629b9370f6e6232dbf",
    "swr.de/swr2/wissen/so-veraendert-die-corona-pandemie-das-studium-an-einer-dualen-100.html",
    "amazon.de/education-future-bildung-gelingendes-leben",
    "oreilly.de/buecher/120037/-storytelling.html",
    "beltz.de/fileadmin/beltz/leseproben/978-3-407-86557-1.pdf",
    "www2.deloitte.com/content/dam/deloitte/at/documents/consulting/at-deloitte-fluktuationsstudie-2019.pdf",
    "vimeo.com/keynotesgeraldlembke/review/385034291/fc6dc7cb5b",
    "bertelsmann-stiftung.de/fileadmin/files/bst/publikationen/grauepublikationen/studie_wb_children_s_worlds_2019.pdf",
    "focus.de/gesundheit/news/kommunikat-i-o-n-die-",
}

# Abgeschnittene Adressen (enden auf …)
ABGESCHNITTEN = {"calendly.com/gerald-lembke/": KONTAKT}

# Ganze Zeile streichen, weil sonst nur die Überschrift des Angebots stehen bliebe
ZEILE_STREICHEN = ("gerald-lembke.de/zukunft",)


def _schluessel(url: str) -> str:
    return re.sub(r"^https?://(www\.)?", "", url, flags=re.I).rstrip("/").lower()


def trenne(url: str) -> tuple[str, str]:
    """Löst Satzzeichen und überzählige Klammern vom Ende der Adresse: (Adresse, Rest)."""
    tiefe = 0
    for i, z in enumerate(url):
        if z == "(":
            tiefe += 1
        elif z == ")":
            if not tiefe:
                return trenne(url[:i])[0], url[len(trenne(url[:i])[0]):]
            tiefe -= 1
    kurz = re.sub(r"(?:[.,:;!?'\u201c\u201d\u201e]|&quot;|&#x27;|&gt;)+$", "", url)
    return kurz, url[len(kurz):]


def pruefe(url: str) -> str | None:
    """Liefert die gültige Adresse oder None, wenn der Link weg soll."""
    k = _schluessel(url)
    if url.endswith("\u2026"):
        return next((neu for anfang, neu in ABGESCHNITTEN.items() if k.startswith(anfang)), None)
    if k in ENTFERNEN:
        return None
    return ERSETZEN.get(k, url)


def zeilen(text: str) -> str:
    return "\n".join(z for z in text.split("\n")
                     if not any(a in z.lower() and z.lstrip().startswith("+++") and z.count("http") == 1 for a in ZEILE_STREICHEN))
