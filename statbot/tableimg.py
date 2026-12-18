"""Draw points tables as a PNG in a TV-graphic style (Pillow only, no system fonts needed).

Put your own logo at assets/logo.png (any size, transparent PNG is best) and it appears in the top-left corner.
"""
from __future__ import annotations

import io

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from .stats import ROOT

W = 1000
NAVY, BLUE, GREEN, GOLD = (16, 36, 82), (31, 90, 190), (24, 140, 84), (242, 193, 78)
WHITE, INK, GREY = (255, 255, 255), (18, 30, 62), (120, 130, 150)
LOGO = ROOT / "assets" / "logo.png"


def _font(size: int):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:                                   # very old Pillow: fixed small font
        return ImageFont.load_default()


def _bold(d, xy, text, font, fill, anchor="la", stroke=1):
    d.text(xy, text, font=font, fill=fill, anchor=anchor, stroke_width=stroke, stroke_fill=fill)


def _fit(d, text, font_size, max_w, min_size=14):
    size = font_size
    while size > min_size and d.textlength(text, font=_font(size)) > max_w:
        size -= 1
    return _font(size)


def _background(w: int, h: int) -> Image.Image:
    """A night-match backdrop: dark sky, floodlight glows, a green pitch glow at the bottom."""
    img = Image.new("RGB", (w, h))
    px = ImageDraw.Draw(img)
    for y in range(h):                                  # sky to grass gradient
        t = y / max(h - 1, 1)
        px.line([(0, y), (w, y)], fill=(int(10 + 12 * t), int(22 + 70 * t * t), int(48 + 10 * t)))
    glow = Image.new("RGB", (w, h), (0, 0, 0))
    g = ImageDraw.Draw(glow)
    for cx in (60, w - 60):                             # floodlights
        g.ellipse([cx - 90, -60, cx + 90, 120], fill=(170, 190, 230))
    g.ellipse([-w // 3, h - 160, w + w // 3, h + 220], fill=(40, 130, 70))     # pitch
    glow = glow.filter(ImageFilter.GaussianBlur(70))
    img = Image.blend(img, Image.composite(glow, img, Image.new("L", (w, h), 255)), 0.55)
    return img.convert("RGBA")


def _panel(img: Image.Image, box, radius=18, fill=(244, 247, 252, 245), shadow=True):
    x0, y0, x1, y1 = box
    if shadow:
        sh = Image.new("RGBA", img.size, (0, 0, 0, 0))
        ImageDraw.Draw(sh).rounded_rectangle([x0 + 3, y0 + 6, x1 + 3, y1 + 6], radius, fill=(0, 0, 0, 120))
        img.alpha_composite(sh.filter(ImageFilter.GaussianBlur(6)))
    ImageDraw.Draw(img).rounded_rectangle(box, radius, fill=fill, outline=(200, 210, 228, 255), width=2)


def render_tables(data: dict) -> bytes:
    """data as made by Service.table_data: tournament, stage, subtitle, groups [(heading, rows, qualify)], champion."""
    groups = data["groups"]
    probe = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    pad, row_h, head_h = 40, 58, 46
    height = 40 + 84 + 18 + 44 + 12 + 38 + 26
    for heading, rows, _ in groups:
        height += (44 if heading else 0) + head_h + 8 + (row_h + 10) * len(rows) + 10
    height += 70
    img = _background(W, height)

    # title block
    y = 36
    _panel(img, (pad + 40, y, W - pad - 40, y + 84), radius=14)
    d = ImageDraw.Draw(img)
    _bold(d, (W // 2, y + 42), "POINTS TABLE", _font(50), INK, anchor="mm", stroke=2)
    if LOGO.exists():
        try:
            logo = Image.open(LOGO).convert("RGBA")
            logo.thumbnail((92, 92))
            img.alpha_composite(logo, (pad - 6, y - 4))
        except Exception:                                # a broken logo file must never break the table
            pass
    y += 84 + 14
    stage = f"{data.get('tournament', '')} · {data['stage']}".strip(" ·").upper() if data.get("tournament") else data["stage"].upper()
    d = ImageDraw.Draw(img)
    pill = (pad + 110, y, W - pad - 110, y + 44)
    d.rounded_rectangle(pill, 22, fill=BLUE, outline=(150, 190, 255), width=2)
    _bold(d, (W // 2, y + 22), stage, _fit(d, stage, 24, pill[2] - pill[0] - 40), WHITE, anchor="mm")
    y += 44 + 10
    bar = (pad + 150, y, W - pad - 150, y + 36)
    d.rounded_rectangle(bar, 12, fill=(236, 241, 250), outline=(200, 210, 228), width=2)
    sub = data["subtitle"].upper()
    d.text((W // 2, y + 18), sub, font=_fit(d, sub, 18, bar[2] - bar[0] - 30), fill=INK, anchor="mm")
    y += 36 + 22

    cols = ["#", "TEAM", "P", "W", "L", "T", "PTS", "DEF", "NRR"]
    widths = [64, 0, 62, 62, 62, 62, 84, 84, 90]
    widths[1] = W - 2 * pad - sum(widths)
    for heading, rows, qualify in groups:
        if heading:
            _bold(d, (pad + 6, y + 20), heading.upper(), _font(26), GOLD, anchor="lm")
            y += 44
        d.rounded_rectangle([pad, y, W - pad, y + head_h], 10, fill=NAVY, outline=(70, 95, 150), width=2)
        x = pad
        for c, w in zip(cols, widths):
            if c == "TEAM":
                _bold(d, (x + 20, y + head_h // 2), c, _font(22), WHITE, anchor="lm")
            else:
                _bold(d, (x + w // 2, y + head_h // 2), c, _font(22), WHITE, anchor="mm")
            x += w
        y += head_h + 8
        for i, r in enumerate(rows):
            dq = bool(r["dq"])
            top = y
            d.rounded_rectangle([pad, top, W - pad, top + row_h], 12, fill=(222, 224, 230) if dq else (246, 248, 252),
                                outline=(190, 198, 214), width=2)
            x = pad
            vals = [str(i + 1), r["team"].upper() + ("  (DQ)" if dq else ""), r["p"], r["w"], r["l"], r["t"], r["pts"],
                    f"{r['deficit']:+d}" if r["deficit"] else "0", f"{r['nrr']:+d}" if r["nrr"] else "0"]
            for c, w, v in zip(cols, widths, vals):
                v = str(v)
                if c == "#":
                    col = GREEN if (qualify and i < qualify and not dq) else (GREY if dq else BLUE)
                    d.rounded_rectangle([x + 8, top + 8, x + w - 6, top + row_h - 8], 8, fill=col)
                    _bold(d, (x + (w + 2) // 2, top + row_h // 2), v, _font(28), WHITE, anchor="mm")
                elif c == "TEAM":
                    f = _fit(d, v, 28, w - 30)
                    _bold(d, (x + 20, top + row_h // 2), v, f, GREY if dq else INK, anchor="lm")
                else:
                    if c == "PTS":
                        d.rounded_rectangle([x + 4, top + 5, x + w - 4, top + row_h - 5], 8, fill=(218, 226, 242))
                    _bold(d, (x + w // 2, top + row_h // 2), v, _font(28), GREY if dq else INK, anchor="mm")
                x += w
            y += row_h + 10
        y += 10

    q = max((qq or 0) for _, _, qq in groups)
    if data.get("champion"):
        text, fill, ink = f"CHAMPION: {data['champion'].upper()}", GOLD, INK
    elif q:
        each = " OF EACH GROUP" if any(h for h, _, _ in groups) else ""
        text, fill, ink = f"TOP {q}{each} QUALIFY FOR THE NEXT STAGE (GREEN)", (236, 241, 250), INK
    else:
        text, fill, ink = None, None, None
    if text:
        box = (pad + 60, y, W - pad - 60, y + 46)
        d.rounded_rectangle(box, 14, fill=fill, outline=(200, 210, 228), width=2)
        _bold(d, (W // 2, y + 23), text, _fit(d, text, 22, box[2] - box[0] - 30), ink, anchor="mm")
    out = io.BytesIO()
    img.convert("RGB").save(out, format="PNG")
    return out.getvalue()
