from app.feed import md_lite


def test_satzzeichen_bleiben_draussen():
    h = md_lite("Mehr (https://optimeil.de/) und https://reclaim.ai/: hier.")
    assert 'href="https://optimeil.de/"' in h and 'href="https://reclaim.ai/"' in h
    assert h.count("<a ") == 2 and "</a>)" in h
    w = md_lite("https://en.wikipedia.org/wiki/Anonymous_(hacker_group))")
    assert 'href="https://en.wikipedia.org/wiki/Anonymous_(hacker_group)"' in w


def test_ersetzen_und_entfernen():
    h = md_lite("Kontakt https://gerald-lembke.de/kontakt/ \n+++ COACHING  https://gerald-lembke.de/zukunft \nWeg: https://www.learn.xyz/ Ende https://www.amazon.de/Verzockte-Zukun\u2026")
    assert 'href="https://gerald-lembke.de/keynote/#kontakt"' in h
    assert "zukunft" not in h.lower() and "COACHING" not in h
    assert "learn.xyz" not in h and "Verzockte-Zukun" not in h
    assert "Weg:" in h and "Ende" in h
    assert 'href="https://www.kortex-notebooklm.com/"' in md_lite("https://www.kortex-notebooklm.com/(Chrom-Extension)")
