"""Draw points tables as a PNG (Pillow only, no system fonts needed)."""
from __future__ import annotations

import io

from PIL import Image, ImageDraw, ImageFont

BG, HEAD, ZEBRA, TEXT, MUTED = "#101826", "#1f6feb", "#172236", "#e8eefc", "#7d8aa6"
QUAL, DQ_COL, GOLD = "#1b4d3e", "#5a2a2a", "#f2c14e"
COLS = ["#", "Team", "P", "W", "L", "T", "Pts", "Def", "NRR"]


def _font(size: int, bold: bool = False):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:                                   # very old Pillow: fixed small font
        return ImageFont.load_default()


def render_tables(title: str, subtitle: str, groups: list[tuple[str, list[dict], int | None]],
                  champion: str | None = None) -> bytes:
    """groups: [(heading, rows, qualify)], rows as made by Service.stage_table. -> PNG bytes."""
    f_title, f_head, f_row, f_small = _font(30), _font(20), _font(22), _font(17)
    pad, row_h, head_h = 24, 40, 38
    probe = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    names = [r["team"] + ("  (DQ)" if r["dq"] else "") for _, rows, _ in groups for r in rows] + ["Team"]
    team_w = int(max(probe.textlength(n, font=f_row) for n in names)) + 24
    num_w = {"#": 44, "P": 46, "W": 46, "L": 46, "T": 46, "Pts": 64, "Def": 70, "NRR": 76}
    widths = [num_w["#"], max(team_w, 150)] + [num_w[c] for c in COLS[2:]]
    width = pad * 2 + sum(widths)
    width = max(width, int(probe.textlength(title, font=f_title)) + pad * 2)
    height = pad + 44 + 26 + 10
    for heading, rows, _ in groups:
        height += (30 if heading else 0) + head_h + row_h * len(rows) + 18
    height += (46 if champion else 0) + pad - 10
    img = Image.new("RGB", (width, height), BG)
    d = ImageDraw.Draw(img)
    y = pad
    d.text((pad, y), title, font=f_title, fill=TEXT)
    y += 44
    d.text((pad, y), subtitle, font=f_small, fill=MUTED)
    y += 36
    for heading, rows, qualify in groups:
        if heading:
            d.text((pad, y), heading, font=f_head, fill=GOLD)
            y += 30
        d.rectangle([pad, y, width - pad, y + head_h], fill=HEAD)
        x = pad
        for c, w in zip(COLS, widths):
            tx = x + 10 if c == "Team" else x + w - 10 - d.textlength(c, font=f_head) if c != "#" else x + 10
            d.text((tx, y + 8), c, font=f_head, fill="white")
            x += w
        y += head_h
        for i, r in enumerate(rows):
            fill = DQ_COL if r["dq"] else QUAL if qualify and i < qualify else ZEBRA if i % 2 == 0 else BG
            d.rectangle([pad, y, width - pad, y + row_h], fill=fill)
            vals = [str(i + 1), r["team"] + ("  (DQ)" if r["dq"] else ""), r["p"], r["w"], r["l"], r["t"], r["pts"],
                    (f"{r['deficit']:+d}" if r["deficit"] else "0"), (f"{r['nrr']:+d}" if r["nrr"] else "0")]
            x = pad
            for c, w, v in zip(COLS, widths, vals):
                v = str(v)
                col = MUTED if r["dq"] else TEXT
                tx = x + 10 if c in ("#", "Team") else x + w - 10 - d.textlength(v, font=f_row)
                d.text((tx, y + 7), v, font=f_row, fill=col)
                x += w
            y += row_h
        y += 18
    if champion:
        d.text((pad, y), f"Champion: {champion}", font=f_head, fill=GOLD)
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()
