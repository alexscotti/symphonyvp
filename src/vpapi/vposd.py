#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""vposd - the on-screen menu, driven by the Cube's remote.

Reads the remote's keys from the kernel's input devices (the paired
Bluetooth remote, and the IR receiver for an unpaired one), keeps the menu's
state, changes settings through the box's own HTTP API (the same one the web
page uses: nothing here is private), and draws the menu with Pillow into
/run/symphonyvp/osd, which vpin copies onto the graphics layer over the video
("x y w h\\n" then w*h B G R A pixels; "0 0 0 0" clears it).

The pages follow the web page: the first has the Dashboard's controls and a
row for each tab (Dashboard, Tune, Profiles, Setup, Display, System), whose
rows are the web page's, in its sections. The Dashboard is drawn, not rows:
the web page's readings and its two charts from /api/status, every second,
in a wider panel; the Menu Timeout leaves it up. Keys: Menu opens and closes the menu; Up/Down
move; Left/Right change the setting (OK too, and OK opens a page or runs an
action; Delete and Restart want a second OK); Back goes back, then closes;
Play/Pause starts or ends a Compare. The menu closes by itself after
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
import urllib.error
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

    DEV_DIR = '/dev/input'

    def __init__(self):
        self.fds = {}            # path -> fd
        self.names = {}          # path -> device name
        self.scanned = 0.0
        self.dev_mtime = None    # /dev/input's mtime at the last scan
        self.menu_by_ir = False  # the last Menu press came by infrared

    def _dev_mtime(self):
        try:
            return os.stat(self.DEV_DIR).st_mtime_ns
        except OSError:
            return None

    def scan(self):
        """Open new key devices. Rescans at once when /dev/input changes: a Bluetooth
        remote's device appears only when its first connection after boot is set up, and
        the press after that one must not be lost to a 2 s wait. Every 2 s regardless."""
        now, mtime = time.monotonic(), self._dev_mtime()
        if now - self.scanned < 2 and mtime == self.dev_mtime:
            return
        self.scanned, self.dev_mtime = now, mtime
        for path, name in input_devices().items():
            if path not in self.fds:
                try:
                    self.fds[path] = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                    self.names[path] = name
                    print(f'vposd: keys from {path} ({name})', flush=True)
                except OSError:
                    self.dev_mtime = None    # not openable yet: look again next time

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
                unit = entry.get('unit')
                return f'{lab} {unit}' if unit and lab.replace('.', '').replace(',', '').isdigit() else lab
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


# The pages, in the web page's order and with its names. Setup's sections are
# the web page's Setup cards (processor groups); Tune's are the schema's groups.
PAGES = (('dashboard', 'Dashboard'), ('tune', 'Tune'), ('profiles', 'Profiles'), ('setup', 'Setup'),
         ('display', 'Display'), ('system', 'System'))
SETUP_SECTIONS = (('PROCESSING', 'Processing'), ('AUDIO', 'Audio'), ('INPUT', 'Input EDID'), ('SCREEN', 'Screen'),
                  ('SCALING', 'Scaling'), ('3D', '3D'), ('LIGHT', 'Projector light'))
PATTERN_KINDS = (('window', 'Window'), ('field', 'Full field'), ('ramp', 'Grey ramp'),
                 ('bars', 'Colour bars'))
PATTERN_LEVEL = {'key': 'level', 'type': 'number', 'min': 0, 'max': 100, 'step': 5, 'unit': '%'}
PATTERN_SIZE = {'key': 'size', 'type': 'choice', 'unit': '%',
                'choices': [[v, f'{v} %'] for v in (1, 2, 5, 10, 18, 25, 50, 100)]}
CONFIRM = 'OK again to confirm'
UNSELECTABLE = ('header', 'info')
# Kinds Left/Right change; the others only answer OK.
STEPPED = ('profile', 'processor', 'active', 'pattern')


def visible(entry, values):
    """The schema's `when`: an entry shows only while those settings have those values."""
    for k, v in (entry.get('when') or {}).items():
        if (values.get(k) not in v) if isinstance(v, list) else values.get(k) != v:
            return False
    return True


def local_address():
    """This box's address on the network (for the web page), or ''."""
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sk:
            sk.connect(('10.255.255.255', 1))       # no packet is sent: picks the route
            return sk.getsockname()[0]
    except OSError:
        return ''


class Menu:
    def __init__(self, api):
        self.api = api
        self.open = False
        self.page = 'main'               # main, a page of PAGES, or pair
        self.sel = 0
        self.top = 0
        self.stack = []                  # (page, sel, top) to go back to
        self.schema = None
        self.settings = None
        self.status = {}
        self.message = ''
        self.armed = None                # the row label waiting for a second OK
        self.pattern = {'kind': 'window', 'level': 100, 'size': 10}
        self.remote = None               # GET /api/remote, read when the menu opens
        self.pairing = False             # Pair remote started from this menu
        self.by_ir = False               # opened from a remote sending infrared (not on Bluetooth)

    def refresh(self, remote=False):
        self.schema = self.schema or self.api.call('GET', '/api/schema')
        self.address = local_address()
        self.settings = self.api.call('GET', '/api/settings')
        if remote:
            self.read_remote()
        self.clamp()

    def clamp(self):
        """The selection on a row that exists and can be selected (another
        client's change can take rows away under it)."""
        rows = self.rows()
        self.sel = min(self.sel, max(0, len(rows) - 1))
        if rows and rows[self.sel][2] in UNSELECTABLE:
            self.sel = next((i for i in range(self.sel, -1, -1) if rows[i][2] not in UNSELECTABLE),
                            self.first_selectable())
        # the page stays full (fewer rows below: it moves up) and shows the selection
        self.top = max(0, min(self.top, self.sel, len(rows) - VISIBLE_ROWS))
        if self.sel >= self.top + VISIBLE_ROWS:
            self.top = self.sel - VISIBLE_ROWS + 1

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
        if self.page != 'pair':
            self.stack.append((self.page, self.sel, self.top))
        self.page, self.sel, self.top = 'pair', 0, 0
        if (self.remote or {}).get('scanning_s'):
            return                       # a search is running: show it
        self.remote = dict(self.remote or {}, **self.api.call('POST', '/api/remote/scan', {'replace': True}))

    def show_pair(self):
        """Pair remote is offered on the first page when the menu was opened by infrared
        (the remote in hand is not on Bluetooth, whatever the box remembers: a remote
        reset on its own side still shows here as paired, and BlueZ may connect it for
        a moment), or while no remote is paired at all. Setup always has it."""
        r = self.remote or {}
        return self.pairing or self.by_ir or not r.get('paired')

    def profile(self):
        return next(p for p in self.settings['profiles'] if p['id'] == self.settings['active_profile'])

    def title(self):
        if self.page == 'main':
            return f"SymphonyVP: {self.profile()['name']}"
        name = dict(PAGES).get(self.page, '')
        return f"{name}: {self.profile()['name']}" if self.page in ('tune', 'dashboard') else name

    def armed_value(self, label, value):
        return CONFIRM if self.armed == label else value

    # Rows: (label, value label, kind, data). Kinds: header and info (not
    # selectable); profile / processor / pattern (a setting: Left/Right or OK
    # step it); active (the active profile); page (opens one); and actions.
    def rows(self):
        prof = self.profile()
        proc = self.settings['processor']
        proc_by_key = {e['key']: e for e in self.schema['processor']}
        if self.page in ('pair', 'dashboard'):
            return []                    # drawn, not rows
        if self.page == 'main':
            rows = [('Profile', prof['name'], 'active', None)]
            pe = proc_by_key.get('processing')
            if pe:
                rows.append((pe['label'], label_of(pe, proc.get('processing')), 'processor', pe))
            left = self.status.get('compare_s') or 0
            rows.append(('Compare', f'bypass {int(left + 0.99)} s' if left > 0 else 'start', 'compare', None))
            rows += [(name, '>', 'page', key) for key, name in PAGES]
            if self.show_pair():
                rows.append(('Pair remote', self.pair_label(), 'pair', None))
            return rows
        if self.page == 'tune':
            rows = [('Undo', '' if self.settings.get('can_undo') else 'nothing to undo', 'undo', None)]
            groups = self.schema.get('groups') or sorted({e['group'] for e in self.schema['profile']})
            for g in groups:
                es = [e for e in self.schema['profile'] if e['group'] == g
                      and e['type'] in ('choice', 'number') and visible(e, prof)]
                if es:
                    rows.append((g.title(), '', 'header', None))
                    rows += [(e['label'], label_of(e, prof.get(e['key'])), 'profile', e) for e in es]
            return rows
        if self.page == 'profiles':
            rows = [(p['name'], 'active' if p['id'] == prof['id'] else 'use', 'use', p['id'])
                    for p in self.settings['profiles']]
            rows.append(('New profile', f"copy of {prof['name']}", 'new', None))
            if len(self.settings['profiles']) > 1:
                rows.append((f"Delete {prof['name']}", self.armed_value('delete', ''), 'delete', None))
            rows.append(('Undo', '' if self.settings.get('can_undo') else 'nothing to undo', 'undo', None))
            return rows
        if self.page == 'setup':
            rows = []
            for g, name in SETUP_SECTIONS:
                es = [e for e in self.schema['processor'] if e['group'] == g
                      and e['type'] in ('choice', 'number') and visible(e, proc)]
                if es:
                    rows.append((name, '', 'header', None))
                    rows += [(e['label'], label_of(e, proc.get(e['key'])), 'processor', e) for e in es]
            rows.append(('Remote', '', 'header', None))
            rows.append(('Pair remote', self.pair_label(), 'pair', None))
            return rows
        if self.page == 'display':
            pt = self.pattern
            kind = {'key': 'kind', 'type': 'choice', 'choices': [list(c) for c in PATTERN_KINDS]}
            rows = [('Test patterns', '', 'header', None),
                    ('Pattern', label_of(kind, pt['kind']), 'pattern', kind)]
            if pt['kind'] in ('window', 'field'):
                rows.append(('Level', label_of(PATTERN_LEVEL, pt['level']), 'pattern', PATTERN_LEVEL))
            if pt['kind'] == 'window':
                rows.append(('Window size', label_of(PATTERN_SIZE, pt['size']), 'pattern', PATTERN_SIZE))
            rows.append(('Show', 'Back ends it', 'show', None))
            rows.append(('Black field', '', 'black', None))
            return rows
        if self.page == 'system':
            addr = getattr(self, 'address', '')
            return [('Box', '', 'header', None),
                    ('Version', str(self.status.get('version') or 'unknown'), 'info', None),
                    ('Web page', f'http://{addr}' if addr else 'no network', 'info', None),
                    ('Maintenance', '', 'header', None),
                    ('Restart', self.armed_value('restart', ''), 'restart', None)]
        return []

    def call(self, method, path, body=None):
        """An API call whose refusal (e.g. Custom EDID with none uploaded) is shown
        in the menu's title line instead of ending the key press."""
        try:
            return self.api.call(method, path, body)
        except urllib.error.HTTPError as e:
            try:
                self.message = json.loads(e.read() or b'{}').get('error') or f'refused ({e.code})'
            except ValueError:
                self.message = f'refused ({e.code})'
            return None

    def change(self, up, ok=True):
        """Left/Right (ok False) step a setting; OK steps it too, and runs an action."""
        rows = self.rows()
        if not rows:
            return
        label, _, kind, data = rows[self.sel]
        prof = self.profile()
        armed, self.armed = self.armed, None
        r = None
        if kind == 'profile':
            r = self.call('PATCH', f"/api/profiles/{prof['id']}",
                          {data['key']: step(data, prof.get(data['key']), up)})
        elif kind == 'processor':
            cur = self.settings['processor'].get(data['key'])
            r = self.call('PATCH', '/api/processor', {data['key']: step(data, cur, up)})
        elif kind == 'active':
            ids = [p['id'] for p in self.settings['profiles']]
            i = ids.index(prof['id'])
            r = self.call('POST', '/api/active', {'id': ids[(i + (1 if up else -1)) % len(ids)]})
        elif kind == 'pattern':
            self.pattern[data['key']] = step(data, self.pattern[data['key']], up)
        elif not ok:
            return                       # actions answer OK only
        elif kind == 'compare':
            self.compare()
        elif kind == 'pair':
            self.start_pairing()
        elif kind == 'page':
            self.stack.append((self.page, self.sel, self.top))
            self.page, self.sel, self.top = data, 0, 0
            self.sel = self.first_selectable()
        elif kind == 'undo':
            r = self.call('POST', '/api/undo', {})
        elif kind == 'use':
            r = self.call('POST', '/api/active', {'id': data})
        elif kind == 'new':
            r = self.call('POST', '/api/profiles', {'copy_from': prof['id']})
            if r and r.get('created'):
                r = self.call('POST', '/api/active', {'id': r['created']}) or r
        elif kind in ('delete', 'restart'):
            if armed != kind:
                self.armed = kind        # a second OK does it
            elif kind == 'delete':
                r = self.call('DELETE', f"/api/profiles/{prof['id']}")
                self.sel = 0
            else:
                self.call('POST', '/api/reboot', {})
                self.message = 'restarting'
        elif kind in ('show', 'black'):
            body = dict(self.pattern) if kind == 'show' else {'kind': 'field', 'level': 0}
            if self.call('PUT', '/api/pattern', body) is not None:
                self.open = False        # nothing over the pattern; Back ends it
        if isinstance(r, dict) and 'profiles' in r:
            self.settings = r
        self.sel = min(self.sel, max(0, len(self.rows()) - 1))

    def compare(self):
        on = (self.status.get('compare_s') or 0) > 0
        self.status.update(self.api.call('POST', '/api/compare', {'seconds': 0 if on else 30}))

    def first_selectable(self):
        rows = self.rows()
        return next((i for i, r in enumerate(rows) if r[2] not in UNSELECTABLE), 0)

    def move(self, down):
        rows = self.rows()
        n = len(rows)
        if not n or all(r[2] in UNSELECTABLE for r in rows):
            return
        self.armed = None
        while True:
            self.sel = (self.sel + (1 if down else -1)) % n
            if rows[self.sel][2] not in UNSELECTABLE:
                break
        # Scroll to keep the row in view, with its section's header when it is the first.
        want = self.sel - 1 if self.sel > 0 and rows[self.sel - 1][2] == 'header' else self.sel
        if self.sel == self.first_selectable():
            self.top = 0
        elif want < self.top:
            self.top = want
        elif self.sel >= self.top + VISIBLE_ROWS:
            self.top = self.sel - VISIBLE_ROWS + 1

    def back(self):
        self.armed = None
        if self.page == 'pair':
            self.open = False            # the instructions page closes the menu
            if self.stack:
                self.page, self.sel, self.top = self.stack.pop()
        elif self.stack:
            self.page, self.sel, self.top = self.stack.pop()
        else:
            self.open = False


# ---- drawing --------------------------------------------------------------------

# The Dashboard (the web page's first tab) over the film: what comes in, what
# goes out, the readings now and the two charts, from GET /api/status (read
# every second while the menu is open).
_PQ_M1, _PQ_M2 = 2610 / 16384, 2523 / 4096 * 128
_PQ_C1, _PQ_C2, _PQ_C3 = 3424 / 4096, 2413 / 4096 * 32, 2392 / 4096 * 32
NIT_TICKS = (0.1, 1, 10, 100, 1000, 10000)


def pq(nits):
    """Nits to PQ (0..1): the charts' x axis, even steps in perceived brightness."""
    y = (max(nits, 0) / 10000) ** _PQ_M1
    return ((_PQ_C1 + _PQ_C2 * y) / (1 + _PQ_C3 * y)) ** _PQ_M2


def fmt_nits(n):
    if n is None:
        return '?'
    return f'{round(n):,}' if n >= 100 else f'{n:.0f}' if n >= 10 else f'{n:.1f}' if n >= 1 else f'{n:.2f}'


def dashboard_model(status, profile_name):
    """What the Dashboard shows, every number written and every chart point
    placed in 0..1 of its plot (as the web page's Dashboard)."""
    s = status or {}
    i = s.get('input') or {}
    if i.get('present'):
        transfer = ('PQ (Dolby Vision low latency)' if i.get('lldv')
                    else (i.get('eotf') or '?') + (' (Dolby Vision)' if i.get('dolby_vision') else ''))
        rate = i.get('rate')
        inp = [('Signal', f"{i.get('width')}x{i.get('height')} {('%g' % rate) if rate else '?'} Hz"),
               ('Format', f"{i.get('colour_format') or '?'}, {i.get('depth') or '?'}-bit"),
               ('Transfer', transfer)]
        if i.get('max_cll'):
            inp.append(('MaxCLL', f"{fmt_nits(i['max_cll'])} nits"))
    else:
        inp = [('Signal', 'none')]
    o = s.get('output') or {}
    la = s.get('lookahead') or {}
    out = [('Mode', o.get('mode') or '?'),
           ('Format', f"{o['colour_format']}, {o.get('depth')}-bit" if o.get('colour_format') else '?'),
           ('Signal', o.get('signal') or '?'),
           ('Picture delay', f"{la['ms']} ms (look-ahead)" if la.get('frames') else 'none')]
    eng = s.get('engine') if s.get('engine_running') else None
    tiles = [('Profile', profile_name)]
    charts = []
    if eng:
        tiles += [('Measured peak', f"{fmt_nits(eng.get('smoothed_peak_nits'))} nits"),
                  ('Frame peak', f"{fmt_nits(eng.get('frame_peak_nits'))} nits"),
                  ('Frame average', f"{fmt_nits(eng.get('frame_avg_nits'))} nits"),
                  ('Display white', f"{fmt_nits(eng.get('display_peak'))} nits"),
                  ('Frames', f"{eng.get('fps', 0):.1f}/s, {eng.get('lost') or 0} lost")]
        ticks = [(round(pq(n), 4), f'{n / 1000:g}k' if n >= 1000 else f'{n:g}') for n in NIT_TICKS]
        hist = eng.get('hist') or []
        if hist:
            # Bin 0 (black, letterbox bars too) is left out of the scale.
            total = sum(hist) or 1
            share = [n / total for n in hist]
            y_max = -(-max([0.001] + share[1:]) * 100 // 2) * 2 / 100     # up to the next 2 %
            n = len(hist)
            charts.append({'title': 'Picture brightness this frame', 'kind': 'bars', 'x_ticks': ticks,
                           'y_ticks': [(f, f'{f * y_max * 100:.{1 if y_max < 0.1 else 0}f}%') for f in (0, 0.5, 1)],
                           'bars': [(k / n, 1 / n, min(v, y_max) / y_max) for k, v in enumerate(share) if k and v > 0]})
        xs, ys = eng.get('lut_in_nits') or [], eng.get('lut_out') or []
        if xs and ys:
            charts.append({'title': 'Tone curve: output for each input brightness', 'kind': 'line',
                           'x_ticks': ticks, 'y_ticks': [(f, f'{round(f * 100)}%') for f in (0, 0.5, 1)],
                           'points': [(pq(x), max(0.0, min(1.0, y))) for x, y in zip(xs, ys) if x > 0]})
    notice = ''
    if not i.get('present'):
        notice = 'No input signal'
    elif not eng:
        notice = 'The curve engine is not running: the fixed curve is in use'
    if s.get('processing') == 'bypass':
        left = s.get('compare_s') or 0
        notice = f'Bypassed for {int(left + 0.99)} s (Compare)' if left > 0 else 'Processing is bypassed'
    return {'sections': [('Input', inp), ('Output', out)], 'tiles': tiles, 'charts': charts, 'notice': notice}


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
        geo = status.get('geometry') or {}
        if (status.get('output') or {}).get('frame_packing'):
            # Frame packing out: vpin shows each eye line for line and applies the
            # shift only (none above a third of the height); W x H is one eye.
            s = geo.get('shift') or 0
            s = 0 if abs(s) > 1 / 3 else s
            return 0, max(0, s * H), W, min(H, H + s * H)
        g = geo.get('window') or {}
        c = geo.get('crop') or {}
        x0, y0 = g.get('x', 0) * W, g.get('y', 0) * H
        x1, y1 = x0 + g.get('width', 1) * W, y0 + g.get('height', 1) * H
        m = status.get('measured') or {}
        bars = m.get('bars') or {}
        fw = (m.get('right', 0) or 0) + 1 + (bars.get('right') or 0)
        fh = (m.get('bottom', 0) or 0) + 1 + (bars.get('bottom') or 0)
        # The window shows the frame less the crop. The bars are in whole-frame
        # pixels (tonemap adds the crop back): only what is left of a bar after
        # the crop is in the window.
        ct, cb, cl, cr = ((c.get(k) or 0) * n for k, n in (('top', fh), ('bottom', fh), ('left', fw), ('right', fw)))
        if fh > 1 and fw > 1 and fh - ct - cb > 0 and fw - cl - cr > 0:
            sy, sx = (y1 - y0) / (fh - ct - cb), (x1 - x0) / (fw - cl - cr)
            y0, y1 = y0 + max(0, (bars.get('top') or 0) - ct) * sy, y1 - max(0, (bars.get('bottom') or 0) - cb) * sy
            x0, x1 = x0 + max(0, (bars.get('left') or 0) - cl) * sx, x1 - max(0, (bars.get('right') or 0) - cr) * sx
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
                                   menu.pair_lines() if menu.page == 'pair' else None,
                                   dashboard_model(status, menu.profile()['name'])
                                   if menu.page == 'dashboard' else None)))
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

    def draw_dashboard(self, d, model, title, u, px0, py1, px1):
        """The Dashboard: a wider panel at the bottom of the picture."""
        f, fs, ft = self.font(int(24 * u)), self.font(int(22 * u)), self.font(int(17 * u))
        pad, line = int(24 * u), int(32 * u)
        width = int(min(1500 * u, px1 - px0 - 40 * u))
        charts = model['charts']
        height = int((390 + (240 if charts else 0)) * u)
        x = int((px0 + px1 - width) / 2)
        y = int(py1 - 40 * u - height)
        white, grey, blue = (255, 255, 255, 255), (160, 166, 180, 255), (140, 170, 230, 255)
        grid, mark = (70, 76, 90, 255), (240, 110, 90, 255)
        d.rounded_rectangle([x, y, x + width, y + height], radius=int(14 * u), fill=(16, 18, 24, 225))
        d.text((x + pad, y + int(10 * u)), title, font=fs, fill=(170, 176, 190, 255))
        if model['notice']:
            nw = d.textlength(model['notice'], font=fs)
            d.text((x + width - pad - nw, y + int(10 * u)), model['notice'], font=fs, fill=(240, 170, 90, 255))
        # Left: Input and Output; right: the readings (the web page's tiles).
        cy = y + int(52 * u)
        for name, rows in model['sections']:
            d.text((x + pad, cy), name.upper(), font=fs, fill=blue)
            cy += line
            for label, value in rows:
                d.text((x + pad, cy), label, font=f, fill=grey)
                d.text((x + pad + int(190 * u), cy), value, font=f, fill=white)
                cy += line
            cy += int(12 * u)
        rx, cy = x + width // 2 + pad, y + int(52 * u)
        for label, value in model['tiles']:
            d.text((rx, cy), label, font=f, fill=grey)
            vw = d.textlength(value, font=f)
            d.text((x + width - pad - vw, cy), value, font=f, fill=white)
            cy += line
        # The two charts, side by side.
        cw = (width - 3 * pad) // 2
        for k, c in enumerate(charts[:2]):
            cx0 = x + pad + k * (cw + pad)
            ty = y + int(394 * u)
            d.text((cx0, ty), c['title'], font=fs, fill=grey)
            px_0, px_1 = cx0 + int(60 * u), cx0 + cw - int(8 * u)
            py_0, py_1 = ty + int(36 * u), y + height - int(40 * u)
            X = lambda v: px_0 + v * (px_1 - px_0)
            Y = lambda v: py_1 - v * (py_1 - py_0)
            for v, label in c['x_ticks']:
                d.line([X(v), py_0, X(v), py_1], fill=grid)
                lw = d.textlength(label, font=ft)
                d.text((X(v) - lw / 2, py_1 + int(6 * u)), label, font=ft, fill=grey)
            d.text((cx0, py_1 + int(6 * u)), 'nits', font=ft, fill=grey)
            for v, label in c['y_ticks']:
                d.line([px_0, Y(v), px_1, Y(v)], fill=grid)
                lw = d.textlength(label, font=ft)
                d.text((px_0 - int(6 * u) - lw, Y(v) - int(10 * u)), label, font=ft, fill=grey)
            if c['kind'] == 'bars':
                for bx, bw, bh in c['bars']:
                    d.rectangle([X(bx) + 1, Y(bh), max(X(bx) + 2, X(bx + bw) - 1), py_1], fill=mark)
            else:
                d.line([(X(a), Y(b)) for a, b in c['points']], fill=mark, width=max(2, int(3 * u)), joint='curve')

    def draw_menu(self, d, menu, u, px0, py1, px1):
        if menu.page == 'pair':
            self.draw_pairing(d, menu, u, px0, py1, px1)
            return
        if menu.page == 'dashboard':
            self.draw_dashboard(d, dashboard_model(menu.status, menu.profile()['name']), menu.title(),
                                u, px0, py1, px1)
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
        d.text((x + pad, y + int(10 * u)), menu.title(), font=fs, fill=(170, 176, 190, 255))
        if menu.message:
            mw = d.textlength(menu.message, font=fs)
            d.text((x + width - pad - mw, y + int(10 * u)), menu.message, font=fs, fill=(240, 170, 90, 255))
        for i, (label, value, kind, _) in enumerate(vis):
            ry = y + title_h + i * row_h
            if kind == 'header':                       # a section, as the web page's card titles
                d.text((x + pad, ry + int(14 * u)), label.upper(), font=fs, fill=(140, 170, 230, 255))
                continue
            if menu.top + i == menu.sel:
                d.rounded_rectangle([x + 6 * u, ry, x + width - 6 * u, ry + row_h - 4 * u],
                                    radius=int(8 * u), fill=(60, 110, 200, 235))
            d.text((x + pad, ry + int(6 * u)), label, font=f, fill=(255, 255, 255, 255))
            if value:
                arrows = kind in STEPPED and menu.top + i == menu.sel
                room = width - 2 * pad - d.textlength(label, font=f) - 24 * u
                v = fit(f'< {value} >' if arrows else value, f, room, d)
                vw = d.textlength(v, font=f)
                colour = (160, 166, 180, 255) if kind == 'info' else (230, 232, 238, 255)
                d.text((x + width - pad - vw, ry + int(6 * u)), v, font=f, fill=colour)


def fit(text, font, room, d):
    """`text` cut to `room` pixels, ending in "..." when cut."""
    if d.textlength(text, font=font) <= room:
        return text
    while text and d.textlength(text + '...', font=font) > room:
        text = text[:-1]
    return text.rstrip() + '...'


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
                    if menu.open:
                        menu.open = False
                    else:
                        menu.page, menu.sel, menu.top, menu.stack = 'main', 0, 0, []
                        menu.pairing, menu.armed = False, None
                        menu.by_ir = keys.menu_by_ir
                        menu.refresh(remote=True)      # the box not answering: the menu stays closed
                        menu.open = True
                        print(f'vposd: menu rows {[r[0] for r in menu.rows()]}', flush=True)
                elif menu.settings is None and not menu.open and code not in KEY_PLAYPAUSE:
                    continue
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
                    menu.change(code == KEY_RIGHT, ok=False)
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
            # The Dashboard stays up until Back or Menu: it is for watching.
            if menu.open and menu.page != 'dashboard' and now - last_key > timeout_s(menu):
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
        except (OSError, ValueError, LookupError, TypeError, StopIteration) as e:
            menu.message = 'not answering'
            if menu.settings is None:
                menu.open = False               # nothing to draw a menu from
            print(f'vposd: {e!r}', flush=True)
            time.sleep(1)


if __name__ == '__main__':
    sys.exit(main())
