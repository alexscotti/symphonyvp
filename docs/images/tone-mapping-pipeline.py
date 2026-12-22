#!/usr/bin/env python3
"""Render tone-mapping-pipeline.png, the diagram in docs/tone-mapping.md.

Needs Python Playwright with Chromium. Edit the layout below and rerun:
python3 docs/images/tone-mapping-pipeline.py
"""
import os
from playwright.sync_api import sync_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "tone-mapping-pipeline.png")

W, H = 760, 518
LINE = "#c9c7bd"
TEXT = "#1f1e1b"
SUB = "#55534d"

parts = []


def box(x, y, w, h, title, sub, fill="#ffffff", stroke=LINE, dash=False, sw=1.2):
    d = ' stroke-dasharray="5 4"' if dash else ""
    parts.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="7" '
                 f'fill="{fill}" stroke="{stroke}" stroke-width="{sw}"{d}/>')
    cx = x + w / 2
    lines = sub if isinstance(sub, list) else [sub]
    top = y + h / 2 - (len(lines) * 14) / 2 - 2
    parts.append(f'<text x="{cx}" y="{top}" class="t">{title}</text>')
    for i, s in enumerate(lines):
        parts.append(f'<text x="{cx}" y="{top + 17 + i * 14}" class="s">{s}</text>')


def line(x1, y1, x2, y2):
    parts.append(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{LINE}" stroke-width="1.2"/>')


def arrow(x1, y1, x2, y2):
    parts.append(f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" stroke="{LINE}" '
                 f'stroke-width="1.2" marker-end="url(#a)"/>')


# Columns: main pipeline on the left, metadata on the right.
LX, LW = 20, 400
RX, RW = 452, 288
TOPY, TOPH = 46, 50
GAP = 14

# Top row, left: inputs measured from the picture.
iw = (LW - GAP) / 2
box(LX, TOPY, iw, TOPH, "HDR10", "measured peak")
box(LX + iw + GAP, TOPY, iw, TOPH, "LLDV", "mapped by the player")
# Top row, right: inputs carrying dynamic metadata.
rw = (RW - GAP) / 2
box(RX, TOPY, rw, TOPH, "HDR10+", "scene figures, curve")
box(RX + rw + GAP, TOPY, rw, TOPH, "Dolby Vision", "L1 shot figures, trims, bars")

# Main column.
STEPS = [
    ("1 Measure", "128-bin max(R,G,B) histogram gives peak and average", {}),
    ("2 Smooth and cut", "Low-pass over Smoothing frames, reset at a scene cut", {}),
    ("3 Look-ahead (default 150 ms, can be off)", "Prepares for highlights, switches on the cut frame",
     {"dash": True}),
    ("4 Curve", "libplacebo, Dolby's own or the film's own, onto Display Peak",
     {"fill": "#e6eef8", "stroke": "#2f74d0", "sw": 2}),
    ("5 Apply and output", "149-point gain in linear light, then gamut and gamma", {}),
]
SY, SH, SG = 134, 50, 28
ys = []
for i, (t, s, kw) in enumerate(STEPS):
    y = SY + i * (SH + SG)
    ys.append(y)
    box(LX, y, LW, SH, t, s, **kw)
    if i:
        arrow(LX + LW / 2, y - SG, LX + LW / 2, y - 1)

# Left inputs merge down into Measure.
bus = TOPY + TOPH + 17
c1, c2 = LX + iw / 2, LX + iw + GAP + iw / 2
line(c1, TOPY + TOPH, c1, bus)
line(c2, TOPY + TOPH, c2, bus)
line(c1, bus, c2, bus)
arrow(LX + LW / 2, bus, LX + LW / 2, SY - 1)

# Metadata box beside Smooth and cut; DV and HDR10+ arrow straight down into it.
my, mh = ys[1] - 8, SH + 16
box(RX, my, RW, mh, "Metadata", ["Shot peak, exact cuts, curve, trims", "HDR10+, Dolby Vision"],
    fill="#ecebe7")
rc = (RX + rw / 2, RX + rw + GAP + rw / 2)
for cx in rc:
    arrow(cx, TOPY + TOPH, cx, my - 1)
# ... and they are measured too: the bus runs on under them into Measure.
line(rc[0], bus, rc[1], bus)
arrow(rc[0], bus, c2 + 1, bus)
arrow(RX, ys[1] + SH / 2, LX + LW + 1, ys[1] + SH / 2)
# ... and its curve and trims into the Curve step.
mx, cy = RX + RW / 2, ys[3] + SH / 2
line(mx, my + mh, mx, cy)
arrow(mx, cy, LX + LW + 2, cy)

svg = f'''<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">
<defs><marker id="a" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7"
 orient="auto-start-reverse"><path d="M0,1 L9,5 L0,9 z" fill="{LINE}"/></marker></defs>
<style>
text {{ font-family: Inter, -apple-system, "Helvetica Neue", sans-serif; text-anchor: middle; }}
.h {{ font-size: 14.5px; font-weight: 600; fill: {TEXT}; text-anchor: start; }}
.t {{ font-size: 12px; font-weight: 600; fill: {TEXT}; }}
.s {{ font-size: 10.5px; fill: {SUB}; }}
</style>
<rect width="100%" height="100%" fill="#ffffff"/>
<text x="{LX}" y="28" class="h">Every HDR input ends in the same per-frame curve engine</text>
{"".join(parts)}
</svg>'''

with sync_playwright() as p:
    b = p.chromium.launch()
    pg = b.new_page(viewport={"width": W, "height": H}, device_scale_factor=2)
    pg.set_content(f'<html><body style="margin:0">{svg}</body></html>')
    pg.screenshot(path=OUT)
    b.close()
print(OUT)
