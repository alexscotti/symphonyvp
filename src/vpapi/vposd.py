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
Play/Pause starts or ends a Compare; Fast-forward held for a second switches
Processing between On and Bypass, with a note in the picture's corner. The menu closes by itself after
the Menu Timeout setting with no key. Drawn small, at the bottom of the
picture and inside it (never in its black bars). During a Compare a BYPASS
tag stays in its top left corner, menu open or not. (Not with Processing on
Bypass: nothing is drawn on a picture that is to go out as it came.)

On-screen messages (vpapi's /api/osd: text a controller shows in a named
area for a while) are drawn from /run/symphonyvp/osd_draw.json, under the
menu.

Controller pages (vpapi's /api/menu: pages a controller publishes) are read
from /run/symphonyvp/menu_pages.json. A page marked root has a door on the
first page; a page opened by the API closes on Back. What happens on them
(a change, an action, a door, the menu opening and closing, and a key of
the Cube's remote while the menu is closed) is reported to vpapi
(POST /api/menu/report). Keys, opens and closes from a controller arrive on
the unix socket /run/symphonyvp/menu.sock, served in the same loop as the
remote's keys, and are answered there: one JSON line in, one out.

  vposd.py [--api http://127.0.0.1:80] [--run-dir /run/symphonyvp] [--fonts DIR]...
"""
import argparse
import json
import os
import queue
import select
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.request

from PIL import Image, ImageDraw, ImageFilter, ImageFont

import fonts

EV_KEY = 1
KEY_UP, KEY_DOWN, KEY_LEFT, KEY_RIGHT = 103, 108, 105, 106
KEY_OK = {28, 96, 352, 353}          # ENTER, KPENTER, OK, SELECT
KEY_BACK = {1, 158}                  # ESC, BACK
KEY_MENU = {139, 127, 46}            # MENU, COMPOSE (some remotes); 46: Menu over IR (CoreELEC's
                                     # remote-config rewrites 139 to 46)
KEY_PLAYPAUSE = {164, 207, 119}      # PLAYPAUSE, PLAY, PAUSE
KEY_FASTFORWARD = {208, 159}         # FASTFORWARD, FORWARD
# Fast-forward held this long switches Processing between On and Bypass. Held,
# not pressed: the switch announces the input again (the picture is gone for
# a few seconds), which a key touched by mistake must not do.
HOLD_S = 1.0
NOTE_S = 4.0                         # how long the note that says so stays


class Hold:
    """A key held down: told each event of the key (value 1 pressed, 2
    repeated by the device, 0 released), says once that it was held HOLD_S,
    at the first repeat after that long or, from a device that repeats
    nothing, at the release."""

    def __init__(self):
        self.since, self.fired = None, False

    def event(self, value, now):
        if value == 1:
            self.since, self.fired = now, False
            return False
        if self.since is None or self.fired or now - self.since < HOLD_S:
            if value == 0:
                self.since = None
            return False
        self.fired = True
        if value == 0:
            self.since = None
        return True


SKIP_DEVICES = ('cec_input', 'input_hdmirx', 'vad_keypad')
EVENT = struct.Struct('llHHi')

VISIBLE_ROWS = 8                     # rows a page shows at once (a row's note line counts as NOTE_SHARE of a row)
NOTE_SHARE = 28 / 46                 # a note line's height, as a share of a row's
# Keys by name: what a controller sends (POST /api/menu/key) and what the
# Cube's remote is reported as while the menu is closed.
KEY_CODES = {'up': KEY_UP, 'down': KEY_DOWN, 'left': KEY_LEFT, 'right': KEY_RIGHT, 'ok': 352, 'back': 158,
             'menu': 139}


def key_name(code):
    for name, codes in (('up', {KEY_UP}), ('down', {KEY_DOWN}), ('left', {KEY_LEFT}), ('right', {KEY_RIGHT}),
                        ('ok', KEY_OK), ('back', KEY_BACK), ('menu', KEY_MENU), ('playpause', KEY_PLAYPAUSE)):
        if code in codes:
            return name
    return None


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
        self.hold = Hold()       # Fast-forward held
        self.held = []           # sources ("ir", "bluetooth") whose Fast-forward was held, since the last read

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

    def read(self, timeout, extra=()):
        """Key codes pressed (and auto-repeated) within `timeout` seconds, as
        (code, repeat, source): source "ir" or "bluetooth". `extra`: other
        files to wait on (the menu socket); those ready are left in self.ready."""
        self.scan()
        self.ready = []
        waits = list(self.fds.values()) + list(extra)
        if not waits:
            time.sleep(timeout)
            return []
        r, _, _ = select.select(waits, [], [], timeout)
        self.ready = [f for f in extra if f in r]
        self.held = []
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
                if typ == EV_KEY and code in KEY_FASTFORWARD and self.hold.event(value, time.monotonic()):
                    self.held.append('ir' if self.names.get(path, '').startswith('ir_') else 'bluetooth')
                if typ == EV_KEY and value in (1, 2):
                    keys.append((code, value == 2,
                                 'ir' if self.names.get(path, '').startswith('ir_') else 'bluetooth'))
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
# Kinds the cursor skips: section headers, readings, and a controller's grey
# (disabled) rows.
UNSELECTABLE = ('header', 'info', 'off')
# Kinds Left/Right change; the others only answer OK. o_step: a controller's
# choice or number row.
STEPPED = ('profile', 'processor', 'active', 'pattern', 'o_step')
# The box's own words on controller pages (in English, like the rest of its menu).
NOT_APPLIED = 'Not applied'
UNAVAILABLE = 'Unavailable'
WAITING = '...'


def is_number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def owner_value_text(row, v):
    """A controller row's value as words: its option's label, a number with its unit."""
    if row['type'] == 'choice':
        return next((o['label'] for o in row.get('options') or [] if o['value'] == v), str(v))
    if row['type'] == 'number' and is_number(v):
        return f"{v:g} {row.get('unit') or ''}".strip()
    return '' if v is None else str(v)


def owner_step(row, v, up):
    """The next value of a controller row (choices wrap; numbers stop at the ends)."""
    if row['type'] == 'choice':
        vals = [o['value'] for o in row['options']]
        i = vals.index(v) if v in vals else (-1 if up else 0)
        return vals[(i + (1 if up else -1)) % len(vals)]
    v = v if is_number(v) else row['min']
    st = row.get('step') or 1
    return round(min(row['max'], max(row['min'], v + (st if up else -st))), 6)


def row_state(row, now):
    """What a controller row shows: (value, pending, note). A change waits for
    the owner's answer until its `until`; past it the row shows the owner's
    value again, with "Not applied"."""
    p = row.get('pending')
    if p and p.get('until', 0) > now:
        return p.get('value'), True, row.get('note')
    if p:
        return row.get('value'), False, NOT_APPLIED
    return row.get('value'), False, row.get('note')


def rows_in_view(rows, top):
    """How many rows from `top` fit in the menu's height: VISIBLE_ROWS rows,
    less the room the note lines under them take (at least one)."""
    room, n = float(VISIBLE_ROWS), 0
    for r in rows[top:]:
        need = 1 + (NOTE_SHARE if isinstance(r[3], dict) and r[3].get('note') else 0)
        if n and need > room + 1e-9:
            break
        room -= need
        n += 1
    return n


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
        # Controller pages (vpapi's menu_pages.json): page is ('owner', owner, name) on one.
        self.pages_path = None
        self.pages_sig = None
        self.ext = {}                    # owner -> {name: page}
        self.ext_removed = {}            # 'owner/name' -> why it went (lease, api)
        self.pages_boot = None           # vpapi's boot_id, from the same file
        self.door_wait = None            # a door to a page not published yet: waiting for it
        self.closed_reason = None        # why the menu last closed, for the report (None: a key)
        self.crash = None                # GET /api/restart's restart: the box restarted itself
        self.crash_email = ''
        self.crash_shown = None          # the restart whose page opened by itself (once)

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
        self.top = max(0, min(self.top, self.sel))
        while self.top > 0 and rows_in_view(rows, self.top - 1) >= len(rows) - self.top + 1:
            self.top -= 1
        while self.sel >= self.top + rows_in_view(rows, self.top):
            self.top += 1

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
        # A remote that still counts itself paired with another box (the Fire
        # TV it came from) does not offer itself: holding Home finds nothing.
        reset = ['A remote paired with another Fire TV',
                 'is not found. Reset it: hold Left, Menu',
                 'and Back together for 12 seconds, wait',
                 'a minute, then search again. Keep that',
                 'Fire TV switched off while you pair.', '']
        if 'failed' in msg:
            return ['Pairing failed.', ''] + reset + again
        return ['No remote found.', ''] + reset + again

    def start_pairing(self):
        self.pairing = True
        if self.page != 'pair':
            self.stack.append((self.page, self.sel, self.top))
        self.page, self.sel, self.top = 'pair', 0, 0
        if (self.remote or {}).get('scanning_s'):
            return                       # a search is running: show it
        self.remote = dict(self.remote or {}, **self.api.call('POST', '/api/remote/scan', {'replace': True}))

    # ---- the box restarted itself (vpapi's Restarts)

    def read_crash(self):
        try:
            v = self.api.call('GET', '/api/restart') or {}
        except (OSError, ValueError) as e:
            print(f'vposd: /api/restart: {e!r}', flush=True)
            v = {}
        self.crash, self.crash_email = v.get('restart'), v.get('email') or ''

    def show_crash_first(self):
        """On opening the menu: a restart nobody has seen here opens its page
        first (once); Back goes on to the menu, which keeps a row for it."""
        c = self.crash
        if c and c.get('id') != self.crash_shown:
            self.crash_shown = c['id']
            self.stack = [('main', 0, 0)]
            self.page, self.sel, self.top = 'crash', 0, 0

    def crash_lines(self):
        c = self.crash or {}
        when = time.strftime(' on %d %b at %H:%M', time.localtime(c['time'])) if c.get('time') else ''
        addr = f'http://{self.address}/#system' if getattr(self, 'address', '') else 'the box\'s web page, System'
        return [f'The box restarted itself{when}:', f"{c.get('why', '')}.", '',
                'Please send its support bundle to', self.crash_email, '',
                f'In a browser open {addr}', 'and press Download support bundle.', '',
                'OK: sent, hide this.   Back: the menu.']

    def dismiss_crash(self):
        if self.crash:
            try:
                v = self.api.call('POST', '/api/restart/dismiss', {'id': self.crash['id']}) or {}
                self.crash = v.get('restart')
            except (OSError, ValueError) as e:
                print(f'vposd: dismiss: {e!r}', flush=True)
                self.crash = None
        self.back()

    def show_pair(self):
        """Pair remote is offered on the first page when the menu was opened by infrared
        (the remote in hand is not on Bluetooth, whatever the box remembers: a remote
        reset on its own side still shows here as paired, and BlueZ may connect it for
        a moment), or while no remote is paired at all. Setup always has it."""
        r = self.remote or {}
        return self.pairing or self.by_ir or not r.get('paired')

    def profile(self):
        return next(p for p in self.settings['profiles'] if p['id'] == self.settings['active_profile'])

    # ---- controller pages

    def is_owner(self, page=None):
        page = self.page if page is None else page
        return isinstance(page, tuple) and page[0] == 'owner'

    def owner_page(self, page=None):
        """The controller page (a dict from menu_pages.json), or None."""
        page = self.page if page is None else page
        if not self.is_owner(page):
            return None
        return (self.ext.get(page[1]) or {}).get(page[2])

    def load_pages(self, force=False):
        """Read menu_pages.json when it has changed. True when read."""
        if not self.pages_path:
            return False
        try:
            st = os.stat(self.pages_path)
            sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            sig = None
        if sig == self.pages_sig and not force:
            return False
        self.pages_sig = sig
        try:
            with open(self.pages_path) as f:
                d = json.load(f)
        except (OSError, ValueError):
            d = {}
        self.ext = d.get('owners') or {} if isinstance(d, dict) else {}
        self.pages_boot = d.get('boot_id') if isinstance(d, dict) else None
        self.ext_removed = d.get('removed') or {} if isinstance(d, dict) else {}
        return True

    def close(self, reason='key'):
        self.open = False
        self.closed_reason = reason
        self.armed = self.door_wait = None

    def enter(self, page):
        """Open a page from this one (Back returns here)."""
        self.stack.append((self.page, self.sel, self.top))
        self.page, self.sel, self.top = page, 0, 0
        self.sel = self.first_selectable()

    def open_owner(self, owner, name):
        """Open straight onto a controller page (from the API): Back closes it."""
        self.page, self.sel, self.top, self.stack = ('owner', owner, name), 0, 0, []
        self.pairing, self.armed, self.door_wait = False, None, None
        self.sel = self.first_selectable()
        self.open = True

    def open_dashboard(self):
        """Open straight onto the Dashboard (from the API): Back closes it."""
        self.page, self.sel, self.top, self.stack = 'dashboard', 0, 0, []
        self.pairing, self.armed, self.door_wait, self.by_ir = False, None, None, False
        self.open = True

    def check_pages(self):
        """After the pages are read: the page shown gone (its owner's lease
        ended, or the owner removed it) closes the menu; a page a door waits
        for opens when it arrives."""
        if not self.open:
            return
        if self.is_owner() and self.owner_page() is None:
            self.close(self.ext_removed.get(f'{self.page[1]}/{self.page[2]}', 'api'))
            return
        w = self.door_wait
        # (past its wait the row says Unavailable and the user has moved on: a page
        # that comes then opens at the next OK on its door, not by itself)
        if w and w['from'] == self.page and w['until'] > time.time() \
                and self.owner_page(('owner', w['owner'], w['target'])) is not None:
            self.door_wait = None
            self.enter(('owner', w['owner'], w['target']))
        if self.settings is not None or self.is_owner():
            self.clamp()

    def shown(self):
        """(open, owner, page) as vpapi reports it: owner and page are None on
        the box's own pages, but for the Dashboard (page "dashboard")."""
        if not self.open:
            return (False, None, None)
        if self.page == 'dashboard':
            return (True, None, 'dashboard')
        return (True, self.page[1], self.page[2]) if self.is_owner() else (True, None, None)

    def page_lang(self):
        return (self.owner_page() or {}).get('lang')

    def page_message(self):
        return (self.owner_page() or {}).get('message') or ''

    def root_doors(self):
        """A door on the first page to each controller page marked root."""
        out = []
        for owner, pages in self.ext.items():
            for name, p in pages.items():
                if p.get('root'):
                    out.append((p.get('title') or name, '>', 'door',
                                {'owner': owner, 'target': name, 'on': None, 'lang': p.get('lang'),
                                 'key': f'root:{owner}/{name}', 'note': None, 'pending': False}))
        return out

    def owner_rows(self):
        page = self.owner_page()
        if not page:
            return []
        owner, name = self.page[1], self.page[2]
        now = time.time()
        kinds = {'choice': 'o_step', 'number': 'o_step', 'info': 'info', 'door': 'door', 'action': 'o_action'}
        out = []
        for r in page.get('rows') or []:
            typ, pending, note = r.get('type'), False, r.get('note')
            if typ not in kinds:
                continue
            if typ in ('choice', 'number', 'info'):
                v, pending, note = row_state(r, now)
                text = (r['value_label'] if r.get('value_label') and not pending and v == r.get('value')
                        else owner_value_text(r, v))
                if pending:
                    text = f'{text} {WAITING}'
            elif typ == 'door':
                text = '>'
                w = self.door_wait
                if w and w['from'] == self.page and w['row'] == r['id']:
                    text = WAITING if w['until'] > now else UNAVAILABLE
            else:
                text = r.get('confirm') if self.armed == ('o', owner, name, r['id']) else ''
            data = {'owner': owner, 'on': name, 'row': r, 'lang': page.get('lang'), 'key': r['id'],
                    'note': note, 'pending': pending}
            if typ == 'door':
                data['target'] = r.get('page')
            out.append((r.get('label') or '', text or '', kinds[typ] if r.get('enabled', True) else 'off', data))
        return out

    def owner_change(self, kind, data, up, ok, armed):
        """Left/Right or OK on a controller row: a change, a door, an action."""
        row = data.get('row') or {}
        if kind == 'o_step':
            shown, _, _ = row_state(row, time.time())
            new = owner_step(row, shown, up)
            if new != shown and self.call('POST', '/api/menu/report',
                                          {'type': 'change', 'owner': data['owner'], 'page': data['on'],
                                           'row': row['id'], 'value': new}) is not None:
                self.load_pages(force=True)
            return
        if not ok:
            return
        if kind == 'door':
            target = ('owner', data['owner'], data['target'])
            if self.owner_page(target) is not None:
                self.door_wait = None
                self.enter(target)
            elif data.get('on'):                  # a door to a page the owner has not published
                if self.call('POST', '/api/menu/report', {'type': 'door', 'owner': data['owner'],
                                                          'page': data['on'], 'row': row['id']}) is not None:
                    wait = (self.owner_page() or {}).get('pending_s') or 5
                    self.door_wait = {'owner': data['owner'], 'target': data['target'], 'from': self.page,
                                      'row': row['id'], 'until': time.time() + wait}
        elif kind == 'o_action':
            key = ('o', data['owner'], data['on'], row['id'])
            if row.get('confirm') and armed != key:
                self.armed = key                  # a second OK does it
            else:
                self.call('POST', '/api/menu/report', {'type': 'action', 'owner': data['owner'],
                                                       'page': data['on'], 'row': row['id']})

    def title(self):
        if self.is_owner():
            return (self.owner_page() or {}).get('title') or self.page[2]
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
        if self.is_owner():
            return self.owner_rows()
        prof = self.profile()
        proc = self.settings['processor']
        proc_by_key = {e['key']: e for e in self.schema['processor']}
        if self.page in ('pair', 'dashboard', 'crash'):
            return []                    # drawn, not rows
        if self.page == 'main':
            rows = [('Box restarted itself', 'send logs', 'crash', None)] if self.crash else []
            rows.append(('Profile', prof['name'], 'active', None))
            pe = proc_by_key.get('processing')
            if pe:
                rows.append((pe['label'], label_of(pe, proc.get('processing')), 'processor', pe))
            left = self.status.get('compare_s') or 0
            rows.append(('Compare', f'bypass {int(left + 0.99)} s' if left > 0 else 'start', 'compare', None))
            rows += [(name, '>', 'page', key) for key, name in PAGES]
            if self.show_pair():
                rows.append(('Pair remote', self.pair_label(), 'pair', None))
            return rows + self.root_doors()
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
        armed, self.armed = self.armed, None
        if kind in UNSELECTABLE:
            return                       # a page with nothing to select
        if kind in ('o_step', 'door', 'o_action'):
            self.owner_change(kind, data, up, ok, armed)
            self.sel = min(self.sel, max(0, len(self.rows()) - 1))
            return
        prof = self.profile()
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
        elif kind == 'crash':
            self.enter('crash')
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
        while self.sel >= self.top + rows_in_view(rows, self.top):
            self.top += 1

    def back(self):
        self.armed = self.door_wait = None
        if self.page == 'pair':
            self.close('key')            # the instructions page closes the menu
            if self.stack:
                self.page, self.sel, self.top = self.stack.pop()
            return
        while self.stack:
            self.page, self.sel, self.top = self.stack.pop()
            if not self.is_owner() or self.owner_page() is not None:
                return                   # (a controller page gone meanwhile is passed over)
        self.close('key')                # the first page, or a page the API opened: Back closes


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


def source_text(src):
    """The source as the Dashboard names it: a player that follows the box
    (paired) by its own name, any other by what its SPD InfoFrame says; None
    when it says nothing."""
    if not src:
        return None
    if src.get('paired'):
        return f"{src.get('player') or src.get('product') or 'a player'}, paired"
    return ' '.join(x for x in (src.get('vendor'), src.get('product')) if x) or None


def hdr_format(i):
    """The input's kind in the words on a disc's case: Dolby Vision (which of
    its two kinds), HDR10+, HDR10, HLG or SDR."""
    if i.get('lldv'):
        return 'Dolby Vision low latency'
    if i.get('dolby_vision'):
        return 'Dolby Vision'
    eotf = i.get('eotf') or '?'
    if eotf == 'PQ':
        return 'HDR10+' if i.get('hdr10plus') else 'HDR10'
    return eotf


def dashboard_model(status, profile_name):
    """What the Dashboard shows, every number written and every chart point
    placed in 0..1 of its plot (as the web page's Dashboard)."""
    s = status or {}
    i = s.get('input') or {}
    if i.get('present'):
        rate = i.get('rate')
        inp = [('HDR format', hdr_format(i)),
               ('Signal', f"{i.get('width')}x{i.get('height')} {('%g' % rate) if rate else '?'} Hz"),
               ('Format', f"{i.get('colour_format') or '?'}, {i.get('depth') or '?'}-bit")]
        if i.get('max_cll'):
            inp.append(('MaxCLL', f"{fmt_nits(i['max_cll'])} nits"))
        if source_text(i.get('source')):
            inp.append(('Source', source_text(i.get('source'))))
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


# The light_timing pattern: a patch on grey (the grey shows the light, the
# patch the picture) that vpin fills with one colour or the other at the moment
# vpapi names (run/light_flip), since a whole layer takes too long to draw.
TIMING_GREY = 55                         # %
TIMING_COLOURS = ((205, 120, 0), (0, 110, 255))      # full light, low light


def timing_rect(W, H):
    """The patch: x, y, w, h."""
    w, h = int(W * 0.4) & ~1, int(H * 0.4) & ~1
    return (W - w) // 2 & ~1, (H - h) // 2, w, h


def levels_rect(W, H):
    w, h = int(W * 0.18) & ~1, int(H * 0.24) & ~1
    return (W - w) // 2 & ~1, (H - h) // 2, w, h


def timing_text(W, H, kind='light_timing'):
    """What vpin needs of the patch: its place and its two colours (ARGB)."""
    return ('%d %d %d %d' % (levels_rect if kind == 'light_levels' else timing_rect)(W, H) +
            ''.join(' ff%02x%02x%02x' % c for c in TIMING_COLOURS) + '\n')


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
    elif kind == 'light_timing':
        g = v(TIMING_GREY)
        d.rectangle([0, 0, W, H], fill=(g, g, g, 255))
        x, y, w, h = timing_rect(W, H)
        d.rectangle([x, y, x + w - 1, y + h - 1], fill=TIMING_COLOURS[0] + (255,))
    elif kind == 'light_levels':
        d.rectangle([0, 0, W, H], fill=(v(level),) * 3 + (255,))
        x, y, w, h = levels_rect(W, H)
        d.rectangle([x, y, x + w - 1, y + h - 1], fill=tuple(round(c * level / 100) for c in TIMING_COLOURS[0]) + (255,))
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


# The OSD layer is drawn as sRGB. The chip turns it into Y'CbCr with BT.709's
# matrix whatever the output carries and blends it over the picture
# unconverted (measured 2026-12-18 with a second box capturing the output):
# over an HDR10 output #ffffff went out as code 937 of a PQ signal, 9600 nits,
# the display's brightest; #ff0000 went out as BT.709 red in a BT.2020 signal;
# and with the 3D table on (it maps the BT.2020 picture into the display's
# gamut, after the blend) the layer was mapped as if it were BT.2020. So the
# layer is encoded here for the signal it goes into: BT.2020 primaries, and
# for HDR10 PQ with the layer's white at OSD_GRAPHICS_WHITE (BT.2408's
# graphics white), no brighter than the Display Peak the box maps to.
OSD_GRAPHICS_WHITE = 203
OSD_GAMMA = 2.2                          # the layer's colours are for a gamma 2.2 display
LUT3D_STATE = '/sys/module/tonemap/parameters/lut3d_state'
_M709_2020 = ((0.627404, 0.329283, 0.043313), (0.069097, 0.919540, 0.011362), (0.016391, 0.088013, 0.895595))


def _ycc(kr, kb):
    kg = 1 - kr - kb
    return ((kr, kg, kb),
            (-kr / (2 - 2 * kb), -kg / (2 - 2 * kb), 0.5),
            (0.5, -kg / (2 - 2 * kr), -kb / (2 - 2 * kr)))


def _mul(a, b):
    if isinstance(b[0], tuple):
        return tuple(tuple(sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3)) for i in range(3))
    return tuple(sum(a[i][k] * b[k] for k in range(3)) for i in range(3))


def _inv(m):
    (a, b, c), (d, e, f), (g, h, i) = m
    det = a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)
    return ((( e * i - f * h) / det, -(b * i - c * h) / det, ( b * f - c * e) / det),
            (-(d * i - f * g) / det, ( a * i - c * g) / det, -(a * f - c * d) / det),
            (( d * h - e * g) / det, -(a * h - b * g) / det, ( a * e - b * d) / det))


# R'G'B' for the chip's BT.709 matrix that give the BT.2020 matrix's Y'CbCr
_FIX_2020 = _mul(_inv(_ycc(0.2126, 0.0722)), _ycc(0.2627, 0.0593))


def osd_encoding(status, lut_state_path=LUT3D_STATE):
    """How the layer is encoded for the output now: None (as drawn: BT.709
    SDR), ('sdr2020',) (BT.2020 SDR, or the 3D table mapping the gamut, which
    takes the picture as that; not a table that is on for a film's trims only,
    the engine's gamut then bt2020), or ('pq', white nits) for an HDR10 output."""
    out = status.get('output') or {}
    if out.get('signal') == 'HDR10':
        eng = status.get('engine') or {}
        peak = eng.get('display_peak') if status.get('processing') != 'bypass' else None
        return ('pq', min(OSD_GRAPHICS_WHITE, peak) if peak and peak > 0 else OSD_GRAPHICS_WHITE)
    if out.get('colorimetry') == 'BT.2020':
        return ('sdr2020',)
    try:
        lut_on = open(lut_state_path).read().startswith('on')
    except OSError:
        lut_on = False
    if (status.get('engine') or {}).get('gamut') == 'bt2020':
        lut_on = False
    return ('sdr2020',) if lut_on else None


def osd_colour(c, enc):
    """An sRGB colour (three 0..1) as the R'G'B' to put in the layer for `enc`."""
    if not enc:
        return tuple(c)
    lin = _mul(_M709_2020, tuple(max(0.0, x) ** OSD_GAMMA for x in c))
    if enc[0] == 'pq':
        e = tuple(pq(max(0.0, x) * enc[1]) for x in lin)
    else:
        e = tuple(max(0.0, x) ** (1 / OSD_GAMMA) for x in lin)
    return tuple(min(1.0, max(0.0, x)) for x in _mul(_FIX_2020, e))


_osd_luts = {}


def encode_layer(img, enc):
    """The RGBA layer `img` encoded for `enc` (osd_encoding); alpha kept."""
    if not enc:
        return img
    if enc not in _osd_luts:
        _osd_luts[enc] = ImageFilter.Color3DLUT.generate(33, lambda r, g, b: osd_colour((r, g, b), enc))
    rgb = img.convert('RGB').filter(_osd_luts[enc])
    return Image.merge('RGBA', (*rgb.split(), img.getchannel('A')))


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
    def __init__(self, run_dir, font_dirs=()):
        self.path = os.path.join(run_dir, 'osd')
        self.pattern_path = os.path.join(run_dir, 'pattern.json')
        self.timing_path = os.path.join(run_dir, 'osd_timing')
        self.messages_path = os.path.join(run_dir, 'osd_draw.json')
        self.size_path = os.path.join(run_dir, 'osd_size')
        self.lut_state_path = LUT3D_STATE
        self.font_dirs = fonts.search_dirs(font_dirs)
        self.font_path = fonts.latin_path(self.font_dirs)
        self.lang_paths = {}             # language -> font file
        self.fonts = {}
        self.last = None
        self.note = None                 # (text, until: monotonic time): a line in the picture's corner

    def font_path_for(self, lang=None):
        """The font file a page in `lang` is drawn in: zh and ja their region
        fonts, anything else the Latin fonts."""
        k = fonts.lang_key(lang)
        if k not in self.lang_paths:
            self.lang_paths[k] = fonts.path_for(k, self.font_dirs)
        return self.lang_paths[k]

    def font(self, px, lang=None):
        path = self.font_path_for(lang) if lang else self.font_path
        if (path, px) not in self.fonts:
            self.fonts[(path, px)] = ImageFont.truetype(path, px) if path else ImageFont.load_default()
        return self.fonts[(path, px)]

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
            s = geo.get('shift3d', geo.get('shift')) or 0
            s = 0 if abs(s) > 1 / 3 else s
            return 0, max(0, s * H), W, min(H, H + s * H)
        g = geo.get('window') or {}
        c = geo.get('crop') or {}
        gx, gw = g.get('x', 0), g.get('width', 1)
        panel = geo.get('panel')
        if panel and H:                 # a window on the display panel: onto this output (as vpin)
            k = (W / H) / panel
            if abs(k - 1) > 1e-4:
                gx, gw = (gx - (1 - k) / 2) / k, gw / k
        x0, y0 = gx * W, g.get('y', 0) * H
        x1, y1 = x0 + gw * W, y0 + g.get('height', 1) * H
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
        left = status.get('compare_s') or 0
        bypass = left > 0
        note = self.note[0] if self.note and self.note[1] > time.monotonic() else None
        pattern = read_pattern(self.pattern_path)
        messages = read_messages(self.messages_path)
        # a test pattern is signal levels: never encoded
        enc = None if pattern else osd_encoding(status, self.lut_state_path)
        # Only draw again when something drawn has changed.
        sig = repr((W, H, (x0, y0, x1, y1), bypass, note, messages, enc,
                    int((status.get('compare_s') or 0) + 0.99),
                    pattern and {k: pattern[k] for k in ('kind', 'level', 'size') if k in pattern},
                    show_menu and (menu.page, menu.sel, menu.top, menu.message, menu.rows(),
                                   menu.title(), menu.page_message(), menu.page_lang(),
                                   menu.profile()['name'],
                                   menu.pair_lines() if menu.page == 'pair' else None,
                                   menu.crash_lines() if menu.page == 'crash' else None,
                                   dashboard_model(status, menu.profile()['name'])
                                   if menu.page == 'dashboard' else None)))
        if sig == getattr(self, 'sig', None):
            return
        self.sig = sig
        img = None
        if show_menu or bypass or note or pattern or messages:
            img = Image.new('RGBA', (W, H), (0, 0, 0, 0))
            if pattern:
                draw_pattern(img, pattern)
                x0, y0, x1, y1 = 0, 0, W, H
            d = ImageDraw.Draw(img)
            u = H / 1080                                   # sizes for 1080 lines, scaled
            if bypass:
                text = f'BYPASS {int(left + 0.99)} s'
                f = self.font(int(26 * u))
                tw = d.textlength(text, font=f)
                bx, by = x0 + 24 * u, y0 + 20 * u
                d.rectangle([bx, by, bx + tw + 24 * u, by + 40 * u], fill=(180, 30, 30, 230))
                d.text((bx + 12 * u, by + 5 * u), text, font=f, fill=(255, 255, 255, 255))
            if note:
                f = self.font(int(26 * u))
                tw = d.textlength(note, font=f)
                bx, by = x0 + 24 * u, y0 + (68 if bypass else 20) * u
                d.rectangle([bx, by, bx + tw + 24 * u, by + 40 * u], fill=(16, 18, 24, 230))
                d.text((bx + 12 * u, by + 5 * u), note, font=f, fill=(255, 255, 255, 255))
            for m in messages:
                self.draw_message(d, m, u, (x0, y0, x1, y1) if m.get('within') == 'picture' else (0, 0, W, H))
            if show_menu:
                self.draw_menu(d, menu, u, x0, y1, x1)
        bbox = img.getbbox() if img else None
        if not bbox:
            data = b'0 0 0 0\n'
        else:
            x, y = bbox[0] & ~1, bbox[1]
            crop = encode_layer(img.crop((x, y, bbox[2], bbox[3])), enc)
            data = f'{x} {y} {crop.width} {crop.height}\n'.encode() + crop.tobytes('raw', 'BGRA')
        timing = pattern and pattern.get('kind') in ('light_timing', 'light_levels') and not show_menu
        if not timing:                   # before the layer: vpin draws the patch over it
            try:
                os.unlink(self.timing_path)
            except FileNotFoundError:
                pass
        if data != self.last:
            self.last = data
            self.replace(self.path, data)
        if timing:
            self.replace(self.timing_path, timing_text(W, H, pattern['kind']).encode())

    @staticmethod
    def replace(path, data):
        with open(path + '.tmp', 'wb') as f:
            f.write(data)
        os.replace(path + '.tmp', path)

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

    def draw_crash(self, d, menu, u, px0, py1, px1):
        """The box restarted itself: what happened and where to send the logs."""
        lines = menu.crash_lines()
        f, fs = self.font(int(30 * u)), self.font(int(22 * u))
        line_h, pad, title_h = int(42 * u), int(22 * u), int(44 * u)
        need = max(d.textlength(t, font=f) for t in lines) + 2 * pad
        width = int(min(max(760 * u, need), px1 - px0 - 40 * u))
        height = title_h + len(lines) * line_h + pad
        x = int((px0 + px1 - width) / 2)
        y = int(py1 - 40 * u - height)
        d.rounded_rectangle([x, y, x + width, y + height], radius=int(14 * u), fill=(16, 18, 24, 225))
        d.text((x + pad, y + int(10 * u)), 'SymphonyVP: the box restarted itself', font=fs, fill=(240, 170, 90, 255))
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
        if menu.page == 'crash':
            self.draw_crash(d, menu, u, px0, py1, px1)
            return
        if menu.page == 'dashboard':
            self.draw_dashboard(d, dashboard_model(menu.status, menu.profile()['name']), menu.title(),
                                u, px0, py1, px1)
            return
        rows = menu.rows()
        lang = menu.page_lang()                        # a controller page's language picks its font
        # The box's own font sets the rows' height and baseline; a controller's
        # words are drawn on that baseline in their language's font. What the box
        # itself writes (">", "...", "< >", Unavailable, Not applied) is in its own font.
        bf, bfs, bfn = self.font(int(30 * u)), self.font(int(22 * u)), self.font(int(21 * u))
        fs = self.font(int(22 * u), lang)
        row_h, note_h, pad = int(46 * u), int(28 * u), int(18 * u)
        width = int(min(760 * u, px1 - px0 - 40 * u))
        vis = rows[menu.top:menu.top + rows_in_view(rows, menu.top)]
        title_h = int(44 * u)
        page_msg = menu.page_message()
        msg_h = int(36 * u) if page_msg else 0
        notes = [bool(isinstance(data, dict) and data.get('note')) for _, _, _, data in vis]
        heights = [row_h + (note_h if n else 0) for n in notes]
        height = title_h + msg_h + sum(heights) + pad
        x = int((px0 + px1 - width) / 2)
        y = int(py1 - 40 * u - height)
        grey, dim, amber = (110, 114, 126, 255), (150, 156, 172, 255), (240, 170, 90, 255)
        d.rounded_rectangle([x, y, x + width, y + height], radius=int(14 * u), fill=(16, 18, 24, 215))
        title = menu.title()
        top_base = y + baseline(bfs, int(10 * u), int(30 * u))
        if menu.message:
            mw = d.textlength(menu.message, font=bfs)
            d.text((x + width - pad - mw, top_base), menu.message, font=bfs, fill=amber, anchor='ls')
            title = fit(title, fs, width - 3 * pad - mw, d)
        d.text((x + pad, top_base), title, font=fs, fill=(170, 176, 190, 255), anchor='ls')
        if page_msg:                                   # the controller's line, in the menu itself
            d.text((x + pad, y + title_h + baseline(bfs, 0, msg_h - int(8 * u))),
                   fit(page_msg, fs, width - 2 * pad, d), font=fs, fill=amber, anchor='ls')
        ry = y + title_h + msg_h
        base_row = baseline(bf, 0, row_h - int(4 * u))
        base_note = baseline(bfn, row_h - int(8 * u), note_h)
        for i, (label, value, kind, data) in enumerate(vis):
            data = data if isinstance(data, dict) else {}
            f = self.font(int(30 * u), lang)
            fl = self.font(int(30 * u), data.get('lang') or lang)    # a root door: its page's language
            h = heights[i]
            base = ry + base_row
            if kind == 'header':                       # a section, as the web page's card titles
                d.text((x + pad, ry + baseline(bfs, int(14 * u), int(30 * u))), label.upper(), font=bfs,
                       fill=(140, 170, 230, 255), anchor='ls')
                ry += h
                continue
            if menu.top + i == menu.sel and kind not in UNSELECTABLE:
                d.rounded_rectangle([x + 6 * u, ry, x + width - 6 * u, ry + h - 4 * u],
                                    radius=int(8 * u), fill=(60, 110, 200, 235))
            off = kind == 'off'                        # a controller's disabled row: grey, skipped
            segs = value_segments(value, kind, data, f, bf, kind in STEPPED and menu.top + i == menu.sel)
            room = width - 2 * pad - 24 * u
            if value:
                room = max(room * 0.6, room - seg_width(d, segs) - 30 * u)
            label = fit(label, fl, room, d)
            d.text((x + pad, base), label, font=fl, fill=grey if off else (255, 255, 255, 255), anchor='ls')
            if segs:
                segs = fit_segments(d, segs, width - 2 * pad - d.textlength(label, font=fl) - 24 * u)
                colour = (160, 166, 180, 255) if kind == 'info' else grey if off else \
                    dim if data.get('pending') else (230, 232, 238, 255)
                vx = x + width - pad - seg_width(d, segs)
                for t, sf in segs:
                    d.text((vx, base), t, font=sf, fill=colour, anchor='ls')
                    vx += d.textlength(t, font=sf)
            if notes[i]:
                note = data['note']
                fn = bfn if note == NOT_APPLIED else self.font(int(21 * u), data.get('lang') or lang)
                d.text((x + pad + int(4 * u), ry + base_note), fit(note, fn, width - 2 * pad, d),
                       font=fn, fill=amber if note == NOT_APPLIED else (180, 186, 200, 255), anchor='ls')
            ry += h


def baseline(font, top, height):
    """The baseline that centres a line of `font` (its ascent and descent, so
    the same for every text) in `height` pixels from `top`."""
    try:
        asc, desc = font.getmetrics()
    except AttributeError:
        asc, desc = 10, 3
    return int(top + (height - asc - desc) / 2 + asc)


BOX_WORDS = ('>', WAITING, UNAVAILABLE)


def value_segments(value, kind, data, font, box_font, arrows):
    """A row's value as (text, font) pieces: what the box writes in its own font,
    a controller's words in the page's."""
    if not value:
        return []
    if kind == 'door' or value in BOX_WORDS:
        segs = [(value, box_font)]
    elif data.get('pending') and value.endswith(' ' + WAITING):
        segs = [(value[:-len(WAITING) - 1], font), (' ' + WAITING, box_font)]
    else:
        segs = [(value, font)]
    return [('< ', box_font)] + segs + [(' >', box_font)] if arrows else segs


def seg_width(d, segs):
    return sum(d.textlength(t, font=f) for t, f in segs)


def fit_segments(d, segs, room):
    """The value's pieces in `room` pixels: the controller's words are cut first."""
    if seg_width(d, segs) <= room:
        return segs
    i = max(range(len(segs)), key=lambda k: d.textlength(segs[k][0], font=segs[k][1]))
    other = seg_width(d, segs) - d.textlength(segs[i][0], font=segs[i][1])
    t, f = segs[i]
    return segs[:i] + [(fit(t, f, max(0, room - other), d), f)] + segs[i + 1:]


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


class Poller:
    """vpapi's status, settings and remote list, read by a thread of its own
    (every second, and at once when woken), so the loop, and with it the
    controller socket, never waits on an HTTP call for them."""

    def __init__(self, api, period=1.0):
        self.api, self.period = api, period
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.want_remote = threading.Event()
        self.fresh = {}                  # what was read since the loop last took it
        self.got = {}                    # the last of each, kept
        self.stopped = False
        threading.Thread(target=self.run, daemon=True, name='poller').start()

    def stop(self):
        self.stopped = True
        self.wake.set()

    def run(self):
        while not self.stopped:
            started = time.monotonic()
            for key, path, when in (('schema', '/api/schema', lambda: 'schema' not in self.got),
                                    ('status', '/api/status', lambda: True),
                                    ('settings', '/api/settings', lambda: True),
                                    ('remote', '/api/remote', self.want_remote.is_set)):
                if not when():
                    continue
                if key == 'remote':
                    self.want_remote.clear()
                try:
                    v = self.api.call('GET', path)
                except (OSError, ValueError) as e:
                    print(f'vposd: {path}: {e!r}', flush=True)
                    continue
                with self.lock:
                    self.got[key] = v
                    self.fresh[key] = (v, started)
            self.wake.wait(self.period)
            self.wake.clear()

    def take(self):
        """{key: (value, when its read started)} read since the last take."""
        with self.lock:
            out, self.fresh = self.fresh, {}
        return out

    def last(self, key):
        with self.lock:
            return self.got.get(key)


class Runner:
    """The loop: the remote's keys, the controller socket, the Menu Timeout,
    the controller pages, drawing. HTTP reads run in the Poller, and key
    reports in a sender thread, so a controller's request on the socket is
    answered at once."""

    def __init__(self, api, run_dir, keys=None, painter=None, font_dirs=(), poller=None):
        self.api, self.run_dir = api, run_dir
        self.poller = poller if poller is not None else Poller(api)
        self.outbox = queue.Queue(32)    # key reports, sent by their own thread
        threading.Thread(target=self.send_reports, daemon=True, name='reports').start()
        self.keys = keys if keys is not None else Keys()
        self.menu = Menu(api)
        self.menu.pages_path = os.path.join(run_dir, 'menu_pages.json')
        self.painter = painter if painter is not None else Painter(run_dir, font_dirs)
        self.last_key = 0.0
        # What vpapi was last told the menu shows. None: nothing yet. Starting,
        # vposd has no menu up, whatever vpapi last heard: the first tell()
        # reports it closed, reason "restart".
        self.told = None
        self.boot = None                 # the vpapi it was told to (its boot_id)
        self.sock = None
        self.listen(os.path.join(run_dir, 'menu.sock'))

    def close(self):
        """Stop (tests): the Poller, and the socket."""
        self.poller.stop()
        if self.sock:
            self.sock.close()

    def listen(self, path):
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError as e:
            print(f'vposd: {path}: {e!r}', flush=True)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.bind(path)
            self.sock.listen(8)
            self.sock.setblocking(False)
        except OSError as e:             # keys from controllers will not work; the remote still does
            print(f'vposd: menu socket {path}: {e!r}', flush=True)
            self.sock = None

    def report(self, body):
        """True when vpapi has it (or answered it with a refusal: no use sending again)."""
        try:
            self.api.call('POST', '/api/menu/report', body)
            return True
        except urllib.error.HTTPError as e:
            print(f'vposd: report {body.get("type")}: {e!r}', flush=True)
            return True
        except (OSError, ValueError) as e:
            print(f'vposd: report {body.get("type")}: {e!r}', flush=True)
            return False

    def report_later(self, body):
        """A report nothing waits for (a key of the remote): sent by the sender
        thread; dropped when vpapi is so slow that 32 wait already."""
        try:
            self.outbox.put_nowait(body)
        except queue.Full:
            print(f'vposd: report {body.get("type")} dropped (vpapi slow)', flush=True)

    def send_reports(self):
        while True:
            self.report(self.outbox.get())

    def toggle_bypass(self):
        """Fast-forward held: Processing to Bypass, or back to On, and a note
        in the picture's corner saying which. Nothing while the box does not
        answer."""
        m = self.menu
        try:
            m.refresh()
            now = 'on' if (m.settings or {}).get('processor', {}).get('processing') == 'bypass' else 'bypass'
            self.api.call('PATCH', '/api/processor', {'processing': now})
            m.refresh()
        except Exception as e:
            print(f'vposd: bypass by the remote: {e!r}', flush=True)
            return
        self.painter.note = ('Bypass on' if now == 'bypass' else 'Bypass off', time.monotonic() + NOTE_S)
        print(f'vposd: Fast-forward held: Processing {now}', flush=True)

    def tell(self):
        """Report the menu opening, showing another page, or closing (and
        why). Sent again at the next step when vpapi did not get it."""
        if self.told is None:
            if not self.report({'type': 'closed', 'reason': 'restart'}):
                return
            self.told = (False, None, None)
        now = self.menu.shown()
        if now == self.told:
            return
        before = self.told
        if not now[0]:
            reason = self.menu.closed_reason or 'key'
            if self.report({'type': 'closed', 'reason': reason}):
                self.told, self.menu.closed_reason = now, None
        elif self.report({'type': 'opened' if not before[0] else 'showing', 'owner': now[1], 'page': now[2]}):
            self.told = now

    def timed_out(self, now):
        """The Menu Timeout: no key for that long closes the menu (the Dashboard stays)."""
        m = self.menu
        if m.open and m.page != 'dashboard' and now - self.last_key > timeout_s(m):
            m.close('timeout')
            return True
        return False

    def press(self, code, repeat, source=None):
        """A key of the Cube's remote (source "ir" or "bluetooth") or from a
        controller (source None)."""
        m = self.menu
        if not repeat:
            print(f'vposd: key {code} (menu {"open" if m.open else "closed"}, row {m.sel})', flush=True)
        if source and not m.open and not repeat and key_name(code):
            self.report_later({'type': 'key', 'key': key_name(code), 'source': source})
        self.last_key = time.monotonic()
        m.message = ''
        if code in KEY_BACK and not repeat and not m.open:
            # Back with no menu up ends a test pattern. Here, before the keys a
            # closed menu does not take are dropped below: the same lines at
            # the end were never reached with the menu closed, so Back ended
            # a pattern only from an open menu.
            try:
                os.unlink(os.path.join(self.run_dir, 'pattern.json'))
            except FileNotFoundError:
                pass
        if code in KEY_MENU and not repeat:
            if m.open:
                m.close('key')
            else:
                m.page, m.sel, m.top, m.stack = 'main', 0, 0, []
                m.pairing, m.armed, m.door_wait = False, None, None
                m.by_ir = self.keys.menu_by_ir if source else False
                m.refresh(remote=True)          # the box not answering: the menu stays closed
                m.load_pages()
                m.read_crash()
                m.show_crash_first()
                m.open = True
                print(f'vposd: menu rows {[r[0] for r in m.rows()]}', flush=True)
        elif m.settings is None and not m.open and code not in KEY_PLAYPAUSE:
            return
        elif code in KEY_PLAYPAUSE and not repeat:
            m.refresh()
            m.compare()
        elif not m.open:
            return
        elif m.page == 'pair':
            if code in KEY_OK and not repeat:
                m.start_pairing()
            elif code in KEY_BACK and not repeat:
                m.back()
        elif m.page == 'crash':
            if code in KEY_OK and not repeat:
                m.dismiss_crash()
            elif code in KEY_BACK and not repeat:
                m.back()
        elif code == KEY_UP:
            m.move(False)
        elif code == KEY_DOWN:
            m.move(True)
        elif code in (KEY_LEFT, KEY_RIGHT):
            m.change(code == KEY_RIGHT, ok=False)
        elif code in KEY_OK and not repeat:
            m.change(True)
        elif code in KEY_BACK and not repeat:
            m.back()
        if code in KEY_BACK and not repeat and not m.open:
            try:
                os.unlink(os.path.join(self.run_dir, 'pattern.json'))     # Back ends a test pattern
            except FileNotFoundError:
                pass

    def inject(self, name):
        """A key from a controller: taken by the open menu ("used"), or not
        ("closed"). The Menu Timeout is checked first, here, so a key is never
        both refused and taken."""
        if name not in KEY_CODES:
            return {'error': f'no key {name!r}'}
        self.timed_out(time.monotonic())
        self.tell()
        if not self.menu.open:
            # A test pattern is the box's own picture, with no menu over it: a
            # controller's keys are the pattern's while it shows, and Back ends
            # it, as the Cube's remote does (press). Without this a controller
            # that started the pattern from the menu could not end it, and its
            # keys went to whatever is under the pattern.
            if read_pattern(os.path.join(self.run_dir, 'pattern.json')):
                if name == 'back':
                    self.press(KEY_CODES[name], False)
                return {'used': True}
            return {'closed': True}
        self.press(KEY_CODES[name], False)
        self.tell()
        return {'used': True}

    def api_open(self, which):
        """POST /api/menu/open: a controller page, the Dashboard ({"box":
        "dashboard"}), or (None) the first page."""
        m = self.menu
        # From what the Poller read (no HTTP while vpapi waits for the answer),
        # unless nothing has been read yet.
        m.schema = m.schema or self.poller.last('schema')
        m.settings = self.poller.last('settings') or m.settings
        if m.schema is None or m.settings is None:
            m.refresh()
        if which is None:
            m.remote = self.poller.last('remote') or m.remote
            self.poller.want_remote.set()
            self.poller.wake.set()
        m.load_pages()
        if which is None:
            m.page, m.sel, m.top, m.stack = 'main', 0, 0, []
            m.pairing, m.armed, m.door_wait, m.by_ir = False, None, None, False
            m.open = True
        elif which.get('box') == 'dashboard':
            m.status = self.poller.last('status') or m.status
            m.open_dashboard()
        else:
            owner, name = which.get('owner'), which.get('page')
            if m.owner_page(('owner', owner, name)) is None:
                m.load_pages(force=True)
                if m.owner_page(('owner', owner, name)) is None:
                    return {'error': f'no page {owner}/{name}'}
            m.open_owner(owner, name)
        m.message = ''
        self.last_key = time.monotonic()
        if self.told is not None:
            self.told = (False, None, None)  # an open from the API is always reported as one
        self.tell()
        return {'open': True}

    def api_close(self, reason='api'):
        if self.menu.open:
            self.menu.close(reason)
        self.tell()
        return {'closed': True}

    def serve_all(self):
        """Every request waiting on the menu socket (never blocks)."""
        while self.sock and self.serve():
            pass

    def serve(self):
        """One request on the menu socket: a JSON line in, a JSON line out.
        False when none was waiting."""
        try:
            conn, _ = self.sock.accept()
        except OSError:
            return False
        with conn:
            try:
                conn.settimeout(2)
                buf = b''
                while not buf.endswith(b'\n') and len(buf) < 8192:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                req = json.loads(buf or b'{}')
                if 'key' in req:
                    out = self.inject(req['key'])
                elif 'open' in req:
                    out = self.api_open(req['open'])
                elif 'close' in req:
                    out = self.api_close()
                else:
                    out = {'error': 'key, open or close'}
            except (OSError, ValueError, LookupError, TypeError, AttributeError) as e:
                out = {'error': repr(e)}
            try:
                conn.sendall(json.dumps(out).encode() + b'\n')
            except OSError:
                pass
        return True

    def apply_polled(self):
        """What the Poller read: the status always; settings (another client
        may have changed one) unless read before this box's own last key, which
        may have changed them since; the remote list."""
        m = self.menu
        got = self.poller.take()
        if 'status' in got:
            m.status = got['status'][0] or {}
        if 'schema' in got:
            m.schema = m.schema or got['schema'][0]
        if 'settings' in got and got['settings'][1] >= self.last_key:
            m.settings = got['settings'][0]
            m.address = local_address()
            if m.open and m.schema is not None:
                m.clamp()
        if 'remote' in got:
            m.remote = got['remote'][0]

    def step(self, timeout=0.25):
        m = self.menu
        pressed = self.keys.read(timeout, [self.sock] if self.sock else [])
        if self.sock and self.sock in self.keys.ready:
            self.serve_all()
        for code, repeat, source in pressed:
            self.press(code, repeat, source)
            self.tell()
            self.serve_all()
        held = getattr(self.keys, 'held', None)
        if held:
            self.toggle_bypass()
            self.keys.held = []
        if pressed or held:
            self.poller.wake.set()              # the status after the key, soon
        self.apply_polled()
        now = time.monotonic()
        if m.pairing and (m.remote or {}).get('scanning_s'):
            self.last_key = now                 # open through the search, and a while after
        self.timed_out(now)
        if m.load_pages():
            if m.pages_boot != self.boot:
                if self.boot is not None:
                    self.told = (False, None, None)   # vpapi restarted: tell the new one what shows
                self.boot = m.pages_boot
            m.check_pages()
        elif m.door_wait:
            m.check_pages()
        self.tell()
        if m.open and (m.pairing or m.remote is None):
            self.poller.want_remote.set()       # the search's countdown, even while Home is held
        self.serve_all()
        self.painter.draw(m, m.status, m.open and m.settings is not None)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--api', default='http://127.0.0.1:80')
    ap.add_argument('--run-dir', default='/run/symphonyvp')
    ap.add_argument('--fonts', action='append', default=[], metavar='DIR',
                    help='another directory to look for fonts in (also: SYMPHONYVP_FONTS)')
    a = ap.parse_args()
    r = Runner(Api(a.api), a.run_dir, font_dirs=a.fonts)
    print('vposd: started', flush=True)
    while True:
        try:
            r.step(0.25)
        except (OSError, ValueError, LookupError, TypeError, StopIteration) as e:
            r.menu.message = 'not answering'
            if r.menu.settings is None and not r.menu.is_owner():
                r.menu.open = False             # nothing to draw a menu from
            print(f'vposd: {e!r}', flush=True)
            time.sleep(1)


if __name__ == '__main__':
    sys.exit(main())
