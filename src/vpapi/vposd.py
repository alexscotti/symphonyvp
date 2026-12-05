#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""vposd - the on-screen menu, driven by the Cube's remote.

Reads the remote's keys from the kernel's input devices (the paired
Bluetooth remote, and the IR receiver for an unpaired one), keeps the menu's
state, changes settings through the box's own HTTP API (the same one the web
page uses: nothing here is private), and draws the menu with Pillow into
/run/symphonyvp/osd, which vpin copies onto the graphics layer over the video
("x y w h\\n" then w*h B G R A pixels; "0 0 0 0" clears it).

Keys: Menu opens and closes the menu; Up/Down move; Left/Right change the
setting (OK too, and OK runs an action or opens More); Back goes back, then
closes; Play/Pause starts or ends a Compare. The menu closes by itself after
the Menu Timeout setting with no key. Drawn small, at the bottom of the
picture and inside it (never in its black bars). While the picture is
bypassed (Processing: Bypass, or a Compare) a BYPASS tag stays in its top
left corner, menu open or not.

On-screen messages (vpapi's /api/osd: text a controller shows in a named
area for a while) are drawn from /run/symphonyvp/osd_draw.json, under the
menu.

  vposd.py [--api http://127.0.0.1:80] [--run-dir /run/symphonyvp]
"""
import argparse
import json
import os
import select
import struct
import sys
import time
import urllib.request

from PIL import Image, ImageDraw, ImageFont

EV_KEY = 1
KEY_UP, KEY_DOWN, KEY_LEFT, KEY_RIGHT = 103, 108, 105, 106
KEY_OK = {28, 96, 352, 353}          # ENTER, KPENTER, OK, SELECT
KEY_BACK = {1, 158}                  # ESC, BACK
KEY_MENU = {139, 127, 46}            # MENU, COMPOSE (some remotes); 46: Menu over IR (CoreELEC's
                                     # remote-config rewrites 139 to 46)
KEY_PLAYPAUSE = {164, 207, 119}      # PLAYPAUSE, PLAY, PAUSE
SKIP_DEVICES = ('cec_input', 'input_hdmirx', 'vad_keypad')
EVENT = struct.Struct('llHHi')

# The system's own fonts (Kodi's skin copy of NotoSans is a reduced font that
# draws wrong letters).
FONTS = ('/usr/share/fonts/liberation/LiberationSans-Regular.ttf',
         '/usr/share/kodi/media/Fonts/DejaVuSans.ttf')
VISIBLE_ROWS = 8
MAIN_KEYS = ('brightness', 'display_peak', 'knee', 'curve')


# ---- the box's API ------------------------------------------------------------

class Api:
    def __init__(self, base):
        self.base = base.rstrip('/')

    def call(self, method, path, body=None):
        req = urllib.request.Request(self.base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=4) as r:
            return json.loads(r.read() or b'null')


# ---- input -------------------------------------------------------------------

def input_devices():
    """{'/dev/input/eventN': name} for every key device but the HDMI ones."""
    out, name, handlers = {}, None, ''
    try:
        lines = open('/proc/bus/input/devices').read().splitlines() + ['']
    except OSError:
        return out
    for line in lines:
        if line.startswith('N:'):
            name = line.split('=', 1)[1].strip().strip('"')
        elif line.startswith('H:'):
            handlers = line
        elif not line.strip():
            if name and name not in SKIP_DEVICES:
                for w in handlers.split():
                    w = w.split('=')[-1]
                    if w.startswith('event'):
                        out['/dev/input/' + w] = name
            name, handlers = None, ''
    return out


class Keys:
    """Key presses from every remote device, opened as they appear."""

    def __init__(self):
        self.fds = {}            # path -> fd
        self.names = {}          # path -> device name
        self.scanned = 0.0
        self.menu_by_ir = False  # the last Menu press came by infrared

    def scan(self):
        now = time.monotonic()
        if now - self.scanned < 2:
            return
        self.scanned = now
        for path, name in input_devices().items():
            if path not in self.fds:
                try:
                    self.fds[path] = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                    self.names[path] = name
                    print(f'vposd: keys from {path} ({name})', flush=True)
                except OSError:
                    pass

    def read(self, timeout):
        """Key codes pressed (and auto-repeated) within `timeout` seconds."""
        self.scan()
        if not self.fds:
            time.sleep(timeout)
            return []
        r, _, _ = select.select(list(self.fds.values()), [], [], timeout)
        keys = []
        for path, fd in list(self.fds.items()):
            if fd not in r:
                continue
            try:
                data = os.read(fd, EVENT.size * 64)
            except OSError:              # the Bluetooth remote went away
                os.close(fd)
                del self.fds[path]
                continue
            for i in range(0, len(data) - EVENT.size + 1, EVENT.size):
                _, _, typ, code, value = EVENT.unpack_from(data, i)
                if typ == EV_KEY and value in (1, 2):
                    keys.append((code, value == 2))
                    if code in KEY_MENU and value == 1:
                        self.menu_by_ir = self.names.get(path, '').startswith('ir_')
        return keys


# ---- the menu -----------------------------------------------------------------

def fmt_number(entry, v):
    unit = entry.get('unit') or ''
    s = ('%+g' % v) if entry['key'] == 'brightness' and v else '%g' % v
    return f'{s} {unit}'.strip()


def label_of(entry, v):
    if entry['type'] == 'choice':
        for val, lab in entry['choices']:
            if val == v:
                return lab
        return str(v)
    if entry['type'] == 'number' and isinstance(v, (int, float)):
        return fmt_number(entry, v)
    return str(v)


def step(entry, v, up):
    """The next value of a schema entry (choices wrap; numbers stop at the ends)."""
    if entry['type'] == 'choice':
        vals = [c[0] for c in entry['choices']]
        i = vals.index(v) if v in vals else 0
        return vals[(i + (1 if up else -1)) % len(vals)]
    if entry.get('stops'):
        stops = sorted(entry['stops'])
        nxt = [s for s in stops if (s > v if up else s < v)]
        return (min(nxt) if up else max(nxt)) if nxt else v
    st = entry.get('step') or 1
    return round(min(entry['max'], max(entry['min'], v + (st if up else -st))), 6)


class Menu:
    def __init__(self, api):
        self.api = api
        self.open = False
        self.page = 'main'               # main / more
        self.sel = 0
        self.top = 0
        self.schema = None
        self.settings = None
        self.status = {}
        self.message = ''
        self.remote = None               # GET /api/remote, read when the menu opens
        self.pairing = False             # Pair remote started from this menu
        self.by_ir = False               # opened from a remote sending infrared (not on Bluetooth)

    def refresh(self, remote=False):
        self.schema = self.schema or self.api.call('GET', '/api/schema')
        self.settings = self.api.call('GET', '/api/settings')
        if remote:
            self.read_remote()

    def read_remote(self):
        try:
            self.remote = self.api.call('GET', '/api/remote')
        except (OSError, ValueError) as e:
            print(f'vposd: /api/remote: {e!r}', flush=True)
            self.remote = None

    def pair_label(self):
        """The Pair remote row's value: what the search is doing."""
        r = self.remote or {}
        msg = r.get('message') or ''
        if self.pairing and any(p.get('connected') for p in r.get('paired') or []):
            return 'paired'
        if r.get('scanning_s'):
            return 'pairing...' if msg.startswith('Pairing') else f"hold Home 10 s ({r['scanning_s']})"
        if not self.pairing:
            return 'start'
        if r.get('paired'):
            return 'paired'
        return 'failed: OK to retry' if 'failed' in msg else 'none found: OK to retry'

    def pair_lines(self):
        """The pairing page's instructions, from what the search is doing."""
        r = self.remote or {}
        msg = r.get('message') or ''
        again = ['OK: search again, then hold Home', 'for 10 seconds.  Back: close.']
        if r.get('scanning_s'):
            if msg.startswith('Pairing'):
                return ['Remote found.', 'Pairing: keep the remote close.']
            return ["Hold the remote's Home button", 'for 10 seconds, close to the Cube.', '',
                    f"Searching: {r['scanning_s']} s left"]
        if any(p.get('connected') for p in r.get('paired') or []) and 'failed' not in msg:
            return ['Remote paired.', 'It now works from anywhere in the room:',
                    'no need to point it at the box.', '', 'Back: close.']
        if 'failed' in msg:
            return ['Pairing failed.', ''] + again
        return ['No remote found.', ''] + again

    def start_pairing(self):
        self.pairing = True
        self.page, self.sel, self.top = 'pair', 0, 0
        if (self.remote or {}).get('scanning_s'):
            return                       # a search is running: show it
        self.remote = dict(self.remote or {}, **self.api.call('POST', '/api/remote/scan', {'replace': True}))

    def show_pair(self):
        """Pair remote is offered when the menu was opened by infrared (the remote in
        hand is not on Bluetooth, whatever the box remembers: a remote reset on its own
        side still shows here as paired, and BlueZ may connect it for a moment), or
        while no remote is paired at all."""
        r = self.remote or {}
        return self.pairing or self.by_ir or not r.get('paired')

    def profile(self):
        return next(p for p in self.settings['profiles'] if p['id'] == self.settings['active_profile'])

    def rows(self):
        """[(label, value label, kind, data)] for the page."""
        prof = self.profile()
        by_key = {e['key']: e for e in self.schema['profile']}
        proc_by_key = {e['key']: e for e in self.schema['processor']}
        if self.page == 'pair':
            return []
        if self.page == 'more':
            return [(e['label'], label_of(e, prof.get(e['key'])), 'profile', e)
                    for e in self.schema['profile'] if e['type'] in ('choice', 'number')]
        rows = [('Profile', prof['name'], 'active', None)]
        rows += [(by_key[k]['label'], label_of(by_key[k], prof.get(k)), 'profile', by_key[k])
                 for k in MAIN_KEYS if k in by_key]
        pe = proc_by_key.get('processing')
        if pe:
            rows.append((pe['label'], label_of(pe, self.settings['processor'].get('processing')), 'processor', pe))
        left = self.status.get('compare_s') or 0
        rows.append(('Compare', f'bypass {int(left + 0.99)} s' if left > 0 else 'start', 'compare', None))
        if self.show_pair():
            rows.append(('Pair remote', self.pair_label(), 'pair', None))
        rows.append(('More settings', '', 'more', None))
        return rows

    def change(self, up):
        label, _, kind, entry = self.rows()[self.sel]
        prof = self.profile()
        if kind == 'profile':
            self.settings = self.api.call('PATCH', f"/api/profiles/{prof['id']}",
                                          {entry['key']: step(entry, prof.get(entry['key']), up)})
        elif kind == 'processor':
            cur = self.settings['processor'].get(entry['key'])
            self.settings = self.api.call('PATCH', '/api/processor', {entry['key']: step(entry, cur, up)})
        elif kind == 'active':
            ids = [p['id'] for p in self.settings['profiles']]
            i = ids.index(prof['id'])
            self.settings = self.api.call('POST', '/api/active', {'id': ids[(i + (1 if up else -1)) % len(ids)]})
        elif kind == 'compare':
            self.compare()
        elif kind == 'pair' and up:
            self.start_pairing()
        elif kind == 'more':
            self.page, self.sel, self.top = 'more', 0, 0

    def compare(self):
        on = (self.status.get('compare_s') or 0) > 0
        self.status.update(self.api.call('POST', '/api/compare', {'seconds': 0 if on else 30}))

    def move(self, down):
        n = len(self.rows())
        if not n:
            return
        self.sel = (self.sel + (1 if down else -1)) % n
        if self.sel < self.top:
            self.top = self.sel
        elif self.sel >= self.top + VISIBLE_ROWS:
            self.top = self.sel - VISIBLE_ROWS + 1

    def back(self):
        if self.page == 'pair':
            self.open = False
        elif self.page != 'main':
            self.page, self.sel, self.top = 'main', 0, 0
        else:
            self.open = False


# ---- drawing --------------------------------------------------------------------

def read_pattern(path):
    """The test pattern vpapi asked for (None: none, or it has ended)."""
    try:
        with open(path) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return None
    return d if d.get('until', 0) > time.time() else None


def draw_pattern(img, p):
    """A test pattern filling the image (levels are % of full code value)."""
    W, H = img.size
    d = ImageDraw.Draw(img)
    v = lambda pct: int(round(255 * pct / 100))
    kind, level = p['kind'], p.get('level', 100)
    if kind == 'field':
        d.rectangle([0, 0, W, H], fill=(v(level),) * 3 + (255,))
    elif kind == 'window':
        d.rectangle([0, 0, W, H], fill=(0, 0, 0, 255))
        f = (p.get('size', 10) / 100) ** 0.5
        w, h = W * f, H * f
        d.rectangle([(W - w) / 2, (H - h) / 2, (W + w) / 2, (H + h) / 2], fill=(v(level),) * 3 + (255,))
    elif kind == 'ramp':
        for i in range(21):
            g = v(i * 5)
            d.rectangle([i * W / 21, 0, (i + 1) * W / 21, H], fill=(g, g, g, 255))
    elif kind == 'bars':
        c = v(75)
        bars = [(c, c, c), (c, c, 0), (0, c, c), (0, c, 0), (c, 0, c), (c, 0, 0), (0, 0, c), (0, 0, 0)]
        for i, rgb in enumerate(bars):
            d.rectangle([i * W / 8, 0, (i + 1) * W / 8, H], fill=rgb + (255,))


def read_messages(path):
    """The on-screen messages vpapi publishes (osd_draw.json): each an area's
    definition plus its text and `until` (0: until cleared). Ended ones are left out."""
    try:
        with open(path) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return []
    now = time.time()
    return [m for m in d if isinstance(m, dict) and m.get('text') and (not m.get('until') or m['until'] > now)]


def rgba(hexcolor, opacity=100):
    h = hexcolor.lstrip('#')
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16), int(round(255 * opacity / 100)))


def wrap(text, font, width, lines, measure):
    """`text` in at most `lines` lines no wider than `width` (None: no limit);
    a line the text breaks itself ("\n") starts a new one. The last line ends
    in "..." when the text is longer."""
    out = []
    for para in text.split('\n'):
        if width is None or measure(para, font) <= width:
            out.append(para.rstrip())         # fits: exactly as sent (a macro's spacing kept)
            continue
        words, cur = para.split(), ''
        for w in words:
            t = f'{cur} {w}' if cur else w
            if width is None or measure(t, font) <= width or not cur:
                cur = t
            else:
                out.append(cur)
                cur = w
        out.append(cur)
    if len(out) > lines:
        out = out[:lines]
        last = out[-1]
        while last and width is not None and measure(last + '...', font) > width:
            last = last[:-1]
        out[-1] = last.rstrip() + '...'
    return out


def message_box(m, area, u, measure, font):
    """Where a message goes: (box x0, y0, x1, y1, [(x, y, line)]). `area` is
    the rectangle it lives in (the picture, or the screen), u the scale from
    1080 lines, measure(text, font) a line's width."""
    ax0, ay0, ax1, ay1 = area
    aw, ah = ax1 - ax0, ay1 - ay0
    pad, fs = m['padding'] * u, m['font_size'] * u
    line_h = fs * 1.25
    inner_max = (m['width'] / 100 * aw - 2 * pad) if m['width'] else aw - 2 * pad - 2 * m['x'] / 100 * aw
    inner_max = max(fs, inner_max)
    lines = wrap(m['text'], font, inner_max, m['lines'], measure)
    widest = max(measure(t, font) for t in lines)
    inner_w = inner_max if m['width'] else min(inner_max, widest)
    bw, bh = inner_w + 2 * pad, len(lines) * line_h + 2 * pad
    a = m['anchor']
    dx, dy = m['x'] / 100 * aw, m['y'] / 100 * ah
    if a.endswith('left') or a == 'left':
        x0 = ax0 + dx
    elif a.endswith('right') or a == 'right':
        x0 = ax1 - dx - bw
    else:
        x0 = ax0 + (aw - bw) / 2
    if a.startswith('top'):
        y0 = ay0 + dy
    elif a.startswith('bottom'):
        y0 = ay1 - dy - bh
    else:
        y0 = ay0 + (ah - bh) / 2
    out = []
    for i, t in enumerate(lines):
        tw = measure(t, font)
        tx = {'left': x0 + pad, 'right': x0 + bw - pad - tw}.get(m['align'], x0 + (bw - tw) / 2)
        out.append((tx, y0 + pad + i * line_h + (line_h - fs) / 2, t))
    return x0, y0, x0 + bw, y0 + bh, out


class Painter:
    def __init__(self, run_dir):
        self.path = os.path.join(run_dir, 'osd')
        self.pattern_path = os.path.join(run_dir, 'pattern.json')
        self.messages_path = os.path.join(run_dir, 'osd_draw.json')
        self.size_path = os.path.join(run_dir, 'osd_size')
        self.font_path = next((f for f in FONTS if os.path.exists(f)), None)
        self.fonts = {}
        self.last = None

    def font(self, px):
        if px not in self.fonts:
            self.fonts[px] = (ImageFont.truetype(self.font_path, px) if self.font_path
                              else ImageFont.load_default())
        return self.fonts[px]

    def layer_size(self):
        try:
            w, h = (int(x) for x in open(self.size_path).read().split())
            return w, h
        except (OSError, ValueError):
            return 1920, 1080

    @staticmethod
    def picture_area(status, W, H):
        """The picture's rectangle on the output (x0, y0, x1, y1): the video
        window, less the black bars the box measured (HDR input)."""
        g = (status.get('geometry') or {}).get('window') or {}
        x0, y0 = g.get('x', 0) * W, g.get('y', 0) * H
        x1, y1 = x0 + g.get('width', 1) * W, y0 + g.get('height', 1) * H
        m = status.get('measured') or {}
        bars = m.get('bars') or {}
        fw = (m.get('right', 0) or 0) + 1 + (bars.get('right') or 0)
        fh = (m.get('bottom', 0) or 0) + 1 + (bars.get('bottom') or 0)
        if fh > 1 and fw > 1:
            sy, sx = (y1 - y0) / fh, (x1 - x0) / fw
            y0, y1 = y0 + (bars.get('top') or 0) * sy, y1 - (bars.get('bottom') or 0) * sy
            x0, x1 = x0 + (bars.get('left') or 0) * sx, x1 - (bars.get('right') or 0) * sx
        return max(0, x0), max(0, y0), min(W, x1), min(H, y1)

    def draw(self, menu, status, show_menu):
        W, H = self.layer_size()
        x0, y0, x1, y1 = self.picture_area(status, W, H)
        bypass = status.get('processing') == 'bypass'
        pattern = read_pattern(self.pattern_path)
        messages = read_messages(self.messages_path)
        # Only draw again when something drawn has changed.
        sig = repr((W, H, (x0, y0, x1, y1), bypass, messages,
                    int((status.get('compare_s') or 0) + 0.99),
                    pattern and {k: pattern[k] for k in ('kind', 'level', 'size') if k in pattern},
                    show_menu and (menu.page, menu.sel, menu.top, menu.message, menu.rows(),
                                   menu.profile()['name'],
                                   menu.pair_lines() if menu.page == 'pair' else None)))
        if sig == getattr(self, 'sig', None):
            return
        self.sig = sig
        img = None
        if show_menu or bypass or pattern or messages:
            img = Image.new('RGBA', (W, H), (0, 0, 0, 0))
            if pattern:
                draw_pattern(img, pattern)
                x0, y0, x1, y1 = 0, 0, W, H
            d = ImageDraw.Draw(img)
            u = H / 1080                                   # sizes for 1080 lines, scaled
            if bypass:
                left = status.get('compare_s') or 0
                text = f'BYPASS {int(left + 0.99)} s' if left > 0 else 'BYPASS'
                f = self.font(int(26 * u))
                tw = d.textlength(text, font=f)
                bx, by = x0 + 24 * u, y0 + 20 * u
                d.rectangle([bx, by, bx + tw + 24 * u, by + 40 * u], fill=(180, 30, 30, 230))
                d.text((bx + 12 * u, by + 5 * u), text, font=f, fill=(255, 255, 255, 255))
            for m in messages:
                self.draw_message(d, m, u, (x0, y0, x1, y1) if m.get('within') == 'picture' else (0, 0, W, H))
            if show_menu:
                self.draw_menu(d, menu, u, x0, y1, x1)
        bbox = img.getbbox() if img else None
        if not bbox:
            data = b'0 0 0 0\n'
        else:
            x, y = bbox[0] & ~1, bbox[1]
            crop = img.crop((x, y, bbox[2], bbox[3]))
            data = f'{x} {y} {crop.width} {crop.height}\n'.encode() + crop.tobytes('raw', 'BGRA')
        if data == self.last:
            return
        self.last = data
        tmp = self.path + '.tmp'
        with open(tmp, 'wb') as f:
            f.write(data)
        os.replace(tmp, self.path)

    def draw_message(self, d, m, u, area):
        f = self.font(max(8, int(m['font_size'] * u)))
        x0, y0, x1, y1, lines = message_box(m, area, u, lambda t, font: d.textlength(t, font=font), f)
        if m['opacity'] > 0:
            d.rounded_rectangle([x0, y0, x1, y1], radius=int(m['radius'] * u),
                                fill=rgba(m['background'], m['opacity']))
        for tx, ty, t in lines:
            d.text((tx, ty), t, font=f, fill=rgba(m['text_color']))

    def draw_pairing(self, d, menu, u, px0, py1, px1):
        """The pairing page: what to press on the remote, and how the search goes."""
        lines = menu.pair_lines()
        f, fs = self.font(int(30 * u)), self.font(int(22 * u))
        line_h, pad, title_h = int(42 * u), int(22 * u), int(44 * u)
        width = int(min(760 * u, px1 - px0 - 40 * u))
        height = title_h + len(lines) * line_h + pad
        x = int((px0 + px1 - width) / 2)
        y = int(py1 - 40 * u - height)
        d.rounded_rectangle([x, y, x + width, y + height], radius=int(14 * u), fill=(16, 18, 24, 215))
        d.text((x + pad, y + int(10 * u)), 'SymphonyVP: pair the remote', font=fs, fill=(170, 176, 190, 255))
        for i, t in enumerate(lines):
            d.text((x + pad, y + title_h + i * line_h), t, font=f, fill=(255, 255, 255, 255))

    def draw_menu(self, d, menu, u, px0, py1, px1):
        if menu.page == 'pair':
            self.draw_pairing(d, menu, u, px0, py1, px1)
            return
        rows = menu.rows()
        f, fs = self.font(int(30 * u)), self.font(int(22 * u))
        row_h, pad = int(46 * u), int(18 * u)
        width = int(min(760 * u, px1 - px0 - 40 * u))
        vis = rows[menu.top:menu.top + VISIBLE_ROWS]
        title_h = int(44 * u)
        height = title_h + len(vis) * row_h + pad
        x = int((px0 + px1 - width) / 2)
        y = int(py1 - 40 * u - height)
        d.rounded_rectangle([x, y, x + width, y + height], radius=int(14 * u), fill=(16, 18, 24, 215))
        prof = menu.profile()['name']
        title = 'SymphonyVP' + (': more settings' if menu.page == 'more' else f': {prof}')
        d.text((x + pad, y + int(10 * u)), title, font=fs, fill=(170, 176, 190, 255))
        if menu.message:
            mw = d.textlength(menu.message, font=fs)
            d.text((x + width - pad - mw, y + int(10 * u)), menu.message, font=fs, fill=(240, 170, 90, 255))
        for i, (label, value, kind, _) in enumerate(vis):
            ry = y + title_h + i * row_h
            if menu.top + i == menu.sel:
                d.rounded_rectangle([x + 6 * u, ry, x + width - 6 * u, ry + row_h - 4 * u],
                                    radius=int(8 * u), fill=(60, 110, 200, 235))
            d.text((x + pad, ry + int(6 * u)), label, font=f, fill=(255, 255, 255, 255))
            if value:
                arrows = kind in ('profile', 'processor', 'active') and menu.top + i == menu.sel
                v = f'< {value} >' if arrows else value
                vw = d.textlength(v, font=f)
                d.text((x + width - pad - vw, ry + int(6 * u)), v, font=f, fill=(230, 232, 238, 255))


# ---- main loop ------------------------------------------------------------------

def timeout_s(menu):
    try:
        return float(menu.settings['processor'].get('osd_timeout', 10))
    except (TypeError, ValueError, KeyError):
        return 10.0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--api', default='http://127.0.0.1:80')
    ap.add_argument('--run-dir', default='/run/symphonyvp')
    a = ap.parse_args()
    api, keys = Api(a.api), Keys()
    menu, painter = Menu(api), Painter(a.run_dir)
    last_key = 0.0
    status_at = 0.0
    pair_at = 0.0
    print('vposd: started', flush=True)
    while True:
        try:
            pressed = keys.read(0.25)
            now = time.monotonic()
            for code, repeat in pressed:
                if not repeat:
                    print(f'vposd: key {code} (menu {"open" if menu.open else "closed"}, row {menu.sel})', flush=True)
                last_key = now
                menu.message = ''
                if code in KEY_MENU and not repeat:
                    menu.open = not menu.open
                    if menu.open:
                        menu.refresh(remote=True)
                        menu.page, menu.sel, menu.top = 'main', 0, 0
                        menu.pairing = False
                        menu.by_ir = keys.menu_by_ir
                        print(f'vposd: menu rows {[r[0] for r in menu.rows()]}', flush=True)
                elif code in KEY_PLAYPAUSE and not repeat:
                    menu.refresh()
                    menu.compare()
                elif not menu.open:
                    continue
                elif menu.page == 'pair':
                    if code in KEY_OK and not repeat:
                        menu.start_pairing()
                    elif code in KEY_BACK and not repeat:
                        menu.back()
                elif code == KEY_UP:
                    menu.move(False)
                elif code == KEY_DOWN:
                    menu.move(True)
                elif code in (KEY_LEFT, KEY_RIGHT):
                    if menu.rows()[menu.sel][2] not in ('compare', 'more', 'pair'):
                        menu.change(code == KEY_RIGHT)
                elif code in KEY_OK and not repeat:
                    menu.change(True)
                elif code in KEY_BACK and not repeat:
                    menu.back()
            if pressed and any(c in KEY_BACK for c, _ in pressed) and not menu.open:
                try:
                    os.unlink(os.path.join(a.run_dir, 'pattern.json'))     # Back ends a test pattern
                except FileNotFoundError:
                    pass
            if menu.pairing and (menu.remote or {}).get('scanning_s'):
                last_key = now                  # open through the search, and a while after
            if menu.open and now - last_key > timeout_s(menu):
                menu.open = False
            if menu.open and menu.pairing and now - pair_at >= 1:
                pair_at = now                   # the search's countdown, even while Home is held
                menu.read_remote()
            if pressed or now - status_at > 1:
                status_at = now
                try:
                    menu.status = api.call('GET', '/api/status') or {}
                except OSError:
                    pass
                if menu.open and not pressed:
                    menu.refresh(remote=menu.remote is None)   # another client may have changed a setting
            painter.draw(menu, menu.status, menu.open and menu.settings is not None)
        except (OSError, ValueError, KeyError, StopIteration) as e:
            menu.message = 'not answering'
            print(f'vposd: {e!r}', flush=True)
            time.sleep(1)


if __name__ == '__main__':
    sys.exit(main())
