"""Teilen-Karte: Bild (1200 x 630) mit Frage und Kurzantwort für LinkedIn und andere Netzwerke."""
from __future__ import annotations

import io
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

STATIC = Path(__file__).parent / "static"
W, H = 1200, 630
NAVY, NAVY2, GOLD, WHITE, SOFT = (21, 29, 68), (38, 52, 110), (255, 215, 122), (255, 255, 255), (207, 216, 230)


def _font(name: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(STATIC / "fonts" / name), size)


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, width: int, max_lines: int) -> list[str]:
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if draw.textlength(t, font=font) <= width:
            cur = t
            continue
        lines.append(cur)
        cur = w
    lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        last = lines[-1]
        while last and draw.textlength(last + " …", font=font) > width:
            last = last.rsplit(" ", 1)[0] if " " in last else last[:-1]
        lines[-1] = last + " …"
    return lines


@lru_cache(maxsize=256)
def card_png(question: str, answer: str) -> bytes:
    img = Image.new("RGB", (W, H), NAVY)
    px = img.load()
    for y in range(H):   # weicher Verlauf von oben links nach unten rechts
        for x in range(0, W, 4):
            t = (x / W + y / H) / 2
            c = tuple(int(NAVY[i] + (NAVY2[i] - NAVY[i]) * t) for i in range(3))
            for dx in range(4):
                px[min(W - 1, x + dx), y] = c
    portrait = Image.open(STATIC / "gerald-lembke.webp").convert("RGB")
    pw = 400
    scale = H / portrait.height
    portrait = portrait.resize((int(portrait.width * scale), H), Image.LANCZOS)
    left = max(0, (portrait.width - pw) // 2 - 40)
    img.paste(portrait.crop((left, 0, left + pw, H)), (0, 0))
    d = ImageDraw.Draw(img)
    x0, width = pw + 60, W - pw - 120
    d.text((x0, 52), "ANTWORT AUS DEM PODCAST", font=_font("Inter-Bold.otf", 22), fill=GOLD)
    qfont, afont = _font("Inter-Bold.otf", 46), _font("Inter-Regular.otf", 29)
    y = 100
    for line in _wrap(d, question, qfont, width, 4):
        d.text((x0, y), line, font=qfont, fill=WHITE)
        y += 58
    y += 18
    for line in _wrap(d, answer, afont, width, 4):
        d.text((x0, y), line, font=afont, fill=SOFT)
        y += 40
    d.text((x0, H - 62), "podcast-studio.eu  ·  Prof. Dr. Gerald Lembke", font=_font("Inter-Bold.otf", 24), fill=WHITE)
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()
