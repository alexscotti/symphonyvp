# SPDX-License-Identifier: GPL-2.0-or-later
"""Bluetooth remotes for the on-screen menu: list, find, pair, forget.

Uses BlueZ's bluetoothctl (CoreELEC runs bluetoothd). A scan runs for
SCAN_S seconds; meanwhile every device found that offers the HID service
(a remote, a keyboard) is listed, and an Amazon remote (USB vendor 0x0171 in
its modalias, the Fire TV remotes) is paired, trusted and connected by itself.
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
AMAZON = re.compile(r'Modalias:\s*usb:v0171', re.I)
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


def devices(which=''):
    """MACs bluetoothctl knows (`Paired`: only those)."""
    out = btctl('devices', *([which] if which else []))
    return [m.group(1) for m in re.finditer(r'^Device\s+(\S+)\s', out, re.M) if MAC.match(m.group(1))]


class Remotes:
    def __init__(self):
        self.lock = threading.Lock()
        self.scan_until = 0.0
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
            found = [{'mac': m, 'name': d.get('alias') or d.get('name') or m, 'amazon': d['amazon']}
                     for m, d in self.found.items() if d['hid'] and d.get('paired') != 'yes']
            return {'paired': paired, 'scanning_s': round(left), 'found': found, 'message': self.message}

    def scan(self):
        """Look for remotes for SCAN_S seconds (in the background)."""
        with self.lock:
            if self.scan_until > time.monotonic():
                return self.view_nolock()
            self.scan_until = time.monotonic() + SCAN_S
            self.found = {}
            self.message = 'Hold the remote\'s Home button for 10 seconds.'
        threading.Thread(target=self._scan, daemon=True, name='remote-scan').start()
        return self.view()

    def view_nolock(self):
        return {'scanning_s': round(max(0.0, self.scan_until - time.monotonic())), 'message': self.message}

    def _scan(self):
        btctl('pairable', 'on')
        proc = None
        try:
            proc = subprocess.Popen(['bluetoothctl', '--timeout', str(SCAN_S), 'scan', 'on'],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            seen = set(devices())
            while time.monotonic() < self.scan_until:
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
                self.scan_until = 0.0
            if proc and proc.poll() is None:
                proc.terminate()

    def pair(self, mac):
        if not MAC.match(mac or ''):
            raise ValueError('mac: a Bluetooth address')
        with self.lock:
            self.message = f'Pairing {mac}...'
        out = btctl('--timeout', '25', '--agent', 'NoInputNoOutput', 'pair', mac, timeout=30)
        ok = 'Pairing successful' in out or info(mac).get('paired') == 'yes'
        if ok:
            btctl('trust', mac)
            btctl('--timeout', '10', 'connect', mac, timeout=15)
        name = info(mac).get('alias') or mac
        with self.lock:
            self.message = f'{name} paired.' if ok else f'{name}: pairing failed (hold Home for 10 s and try again).'
            self.found.pop(mac, None)
        return self.view()

    def forget(self, mac):
        if not MAC.match(mac or ''):
            raise ValueError('mac: a Bluetooth address')
        btctl('remove', mac)
        with self.lock:
            self.message = 'Remote removed.'
        return self.view()
