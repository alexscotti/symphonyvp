# SPDX-License-Identifier: GPL-2.0-or-later
"""Bluetooth remotes for the on-screen menu: list, find, pair, forget.

Uses BlueZ's bluetoothctl (CoreELEC runs bluetoothd). A scan runs for
SCAN_S seconds; meanwhile every device found that offers the HID service
(a remote, a keyboard) is listed, and an Amazon remote (Amazon's id 0x0171,
in its modalias or in its advertised manufacturer data: the Fire TV remotes)
is paired, trusted and connected by itself.
Any other device is paired only when asked (POST /api/remote/pair), so a
neighbour's keyboard is never taken by accident. A paired, trusted remote
reconnects by itself after a restart.
"""
import re
import subprocess
import threading
import time

SCAN_S = 60
HID_UUID = '00001812-0000-1000-8000-00805f9b34fb'
AMAZON = re.compile(r'Modalias:\s*usb:v0171|ManufacturerData\.Key:\s*0x0171\b', re.I)
MAC = re.compile(r'^([0-9A-F]{2}:){5}[0-9A-F]{2}$')
ANSI = re.compile(r'\x1b\[[0-9;]*m')


def btctl(*args, timeout=10):
    try:
        r = subprocess.run(['bluetoothctl', *args], capture_output=True, text=True, timeout=timeout + 5)
        return ANSI.sub('', r.stdout)
    except (OSError, subprocess.TimeoutExpired):
        return ''


def info(mac):
    out = btctl('info', mac)
    d = {'mac': mac}
    for key in ('Name', 'Alias', 'Paired', 'Bonded', 'Trusted', 'Connected', 'Icon'):
        m = re.search(rf'^\s*{key}:\s*(.+)$', out, re.M)
        if m:
            d[key.lower()] = m.group(1).strip()
    d['hid'] = HID_UUID in out
    d['amazon'] = bool(AMAZON.search(out))
    return d


INPUT_DEVICES = '/proc/bus/input/devices'


def has_input(mac):
    """Whether the kernel has an input device for the remote (its keys reach the box)."""
    try:
        with open(INPUT_DEVICES) as f:
            return f'u: uniq={mac.lower()}' in f.read().lower()
    except OSError:
        return False


def ready(mac, wait_s):
    """Wait up to wait_s for the remote's input device."""
    end = time.monotonic() + wait_s
    while time.monotonic() < end:
        if has_input(mac):
            return True
        time.sleep(0.5)
    return has_input(mac)


def devices(which=''):
    """MACs bluetoothctl knows (`Paired`: only those)."""
    out = btctl('devices', *([which] if which else []))
    return [m.group(1) for m in re.finditer(r'^Device\s+(\S+)\s', out, re.M) if MAC.match(m.group(1))]


# What a search that paired nothing says: the usual reason is a remote that
# still counts itself paired with another box, which does not offer itself.
NONE_FOUND = ('No remote found. A remote that is paired with another Fire TV is not found: reset it '
              '(hold Left, Menu and Back together for 12 seconds), wait a minute and search again, '
              'with that Fire TV switched off.')


class Remotes:
    def __init__(self):
        self.lock = threading.Lock()
        self.scan_until = 0.0
        self.scan_id = 0                 # the search now: an older one's thread changes nothing
        self.pairing = None              # the mac being paired (a search counts as running meanwhile)
        self.found = {}                  # mac -> info, this scan
        self.message = ''

    def view(self):
        paired = []
        for mac in devices('Paired'):
            d = info(mac)
            if d['hid']:
                paired.append({'mac': mac, 'name': d.get('alias') or d.get('name') or mac,
                               'connected': d.get('connected') == 'yes'})
        with self.lock:
            left = max(0.0, self.scan_until - time.monotonic())
            if self.pairing:
                left = max(left, 1.0)    # the search is not over while its remote is being paired
            found = [{'mac': m, 'name': d.get('alias') or d.get('name') or m, 'amazon': d['amazon']}
                     for m, d in self.found.items() if d['hid'] and d.get('paired') != 'yes']
            return {'paired': paired, 'scanning_s': max(round(left), 1 if left else 0), 'found': found,
                    'pairing': bool(self.pairing), 'message': self.message}

    def scan(self, replace=False):
        """Look for remotes for SCAN_S seconds (in the background). replace: first
        forget paired remotes whose keys do not reach the box (the on-screen menu, used from a
        remote sending IR: a remote reset on its side leaves a stale pairing here, and
        a stale pairing keeps it from pairing again)."""
        with self.lock:
            running = self.scan_until > time.monotonic() or bool(self.pairing)
            if not running:
                self.scan_id += 1                       # ours from here: a second request sees it running
                me = self.scan_id
                self.scan_until = time.monotonic() + SCAN_S
                self.found = {}
                self.message = 'Hold the remote\'s Home button for 10 seconds.'
        if running:                                     # the search going on, as GET /api/remote shows it
            return self.view()
        if replace:
            for mac in devices('Paired'):
                d = info(mac)
                if d['hid'] and not has_input(mac):     # "connected" does not tell: BlueZ
                    btctl('remove', mac)                # connects a stale one for a moment
        threading.Thread(target=self._scan, args=(me,), daemon=True, name='remote-scan').start()
        return self.view()

    def _scan(self, me):
        btctl('pairable', 'on')
        proc = None
        try:
            proc = subprocess.Popen(['bluetoothctl', '--timeout', str(SCAN_S), 'scan', 'on'],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            seen = set(devices())
            while time.monotonic() < self.scan_until and me == self.scan_id:
                time.sleep(2)
                for mac in devices():
                    if mac in seen and mac in self.found:
                        continue
                    d = info(mac)
                    seen.add(mac)
                    if not d['hid'] or d.get('paired') == 'yes':
                        continue
                    with self.lock:
                        self.found[mac] = d
                    if d['amazon']:
                        self.pair(mac)
                        return
        finally:
            with self.lock:
                if me == self.scan_id:
                    self.scan_until = 0.0
                    # nothing was paired or tried, and nothing is listed to pair by hand
                    if self.message.startswith('Hold the remote') and not self.found:
                        self.message = NONE_FOUND
            if proc and proc.poll() is None:
                proc.terminate()

    def pair(self, mac):
        if not isinstance(mac, str) or not MAC.match(mac):
            raise ValueError('mac: a Bluetooth address')
        with self.lock:
            if self.pairing and self.pairing != mac:
                raise ValueError('another remote is being paired')
            self.pairing = mac
            self.message = f'Pairing {mac}...'
        try:
            self._pair(mac)
        finally:
            with self.lock:
                self.pairing = None
        return self.view()

    def _pair(self, mac):
        # bluetoothctl's agent must stay for the whole pairing: the remote's HID service
        # is read while it runs, and stopping it at "Paired: yes" left the remote with
        # no keys (2026-12-05). It stays until its --timeout; the pairing counts as done
        # as soon as the remote's keys reach the box (its input device appears).
        proc = subprocess.Popen(['bluetoothctl', '--timeout', '25', '--agent', 'NoInputNoOutput', 'pair', mac],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        threading.Thread(target=proc.wait, daemon=True).start()       # reaped when it ends
        end = time.monotonic() + 30
        ok = False
        while time.monotonic() < end and not ok and proc.poll() is None:
            time.sleep(0.5)
            ok = has_input(mac)
        if not ok and info(mac).get('paired') == 'yes':
            btctl('--timeout', '10', 'connect', mac, timeout=15)
            ok = ready(mac, 10)
        if ok:
            btctl('trust', mac)
        name = info(mac).get('alias') or mac
        with self.lock:
            self.message = f'{name} paired.' if ok else f'{name}: pairing failed (hold Home for 10 s and try again).'
            self.found.pop(mac, None)

    def forget(self, mac):
        if not isinstance(mac, str) or not MAC.match(mac):
            raise ValueError('mac: a Bluetooth address')
        btctl('remove', mac)
        with self.lock:
            self.message = 'Remote removed.'
        return self.view()
