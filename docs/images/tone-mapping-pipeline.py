#!/usr/bin/env python3
"""Render tone-mapping-pipeline.png, the diagram in docs/tone-mapping.md.

Needs Python Playwright with Chromium. Edit the layout below and rerun:
python3 docs/images/tone-mapping-pipeline.py
"""
import os
from playwright.sync_api import sync_playwright

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "tone-mapping-pipeline.png")

W, H = 760, 590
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


# Columns: the seven steps on the left, what feeds step 4 on the right.
LX, LW = 20, 440
RX, RW = 520, 220
CHIP = {"fill": "#e6eef8", "stroke": "#2f74d0", "sw": 1.6}
CPU = {"fill": "#ffffff", "stroke": "#8f8c80", "sw": 1.2}
STEPS = [
    ("1 Capture", "The HDMI input writes the frame to memory", CHIP),
    ("2 Hold", "The frame waits, so the ones after it are known", CPU),
    ("3 Measure", "128-bin histogram, 16 x 9 zones, the film's metadata", CPU),
    ("4 Decide", ["Cuts, then the peak and average to use, then the curve", "(libplacebo, Dolby's own or the film's own): 149 gains"], CPU),
    ("5 Load", "The frame's own gains, in the vsync that shows it", CPU),
    ("6 Apply", "Every pixel times its gain in linear light, then gamma", CHIP),
    ("7 Check", "The chip's own histogram of the whole picture", CHIP),
]
SY, SG = 78, 22
ys, hs = [], []
y = SY
for i, (t, s, kw) in enumerate(STEPS):
    h = 62 if isinstance(s, list) else 48
    ys.append(y)
    hs.append(h)
    box(LX, y, LW, h, t, s, **kw)
    if i:
        arrow(LX + LW / 2, y - SG, LX + LW / 2, y - 1)
    y += h + SG

# Legend.
for x, kw, name in ((LX, CHIP, "Video chip"), (LX + 110, CPU, "CPU (software)")):
    parts.append(f'<rect x="{x}" y="46" width="14" height="14" rx="3" fill="{kw["fill"]}" '
                 f'stroke="{kw["stroke"]}" stroke-width="{kw["sw"]}"/>')
    parts.append(f'<text x="{x + 21}" y="57" class="s" style="text-anchor:start">{name}</text>')

# The film's metadata, from Measure into Decide.
mid = [y0 + h / 2 for y0, h in zip(ys, hs)]
my, mh = ys[2] - 14, 76
box(RX, my, RW, mh, "Metadata", ["HDR10+: scene peak, cuts, curve", "Dolby Vision: shot figures, cuts,", "trims, bars"],
    fill="#ecebe7")
arrow(LX + LW, mid[2], RX - 1, mid[2])
line(RX + RW / 2, my + mh, RX + RW / 2, mid[3] - 10)
arrow(RX + RW / 2, mid[3] - 10, LX + LW + 2, mid[3] - 10)
# What the samples missed, from Check back to Decide.
fx = LX + LW + 36
line(LX + LW, mid[6], fx, mid[6])
line(fx, mid[6], fx, mid[3] + 14)
arrow(fx, mid[3] + 14, LX + LW + 2, mid[3] + 14)
parts.append(f'<text x="{fx + 12}" y="{mid[5] - 6}" class="s" style="text-anchor:start">What the samples missed is</text>')
parts.append(f'<text x="{fx + 12}" y="{mid[5] + 8}" class="s" style="text-anchor:start">added to the scene\'s peak</text>')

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
<text x="{LX}" y="28" class="h">Software chooses the curve for each frame, the chip applies it</text>
{"".join(parts)}
</svg>'''

with sync_playwright() as p:
    b = p.chromium.launch()
    pg = b.new_page(viewport={"width": W, "height": H}, device_scale_factor=2)
    pg.set_content(f'<html><body style="margin:0">{svg}</body></html>')
    pg.screenshot(path=OUT)
    b.close()
print(OUT)
