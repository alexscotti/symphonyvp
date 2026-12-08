#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for remote.py's check that a paired remote's keys reach the box.

  python3 tests/test_remote.py
"""
import os
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'src', 'vpapi'))
import remote  # noqa: E402

# /proc/bus/input/devices on the Cube with the remote connected (2026-12-05)
DEVICES = '''I: Bus=0005 Vendor=0171 Product=0427 Version=0069
N: Name="AR"
P: Phys=cc:22:93:70:f7:45
S: Sysfs=/devices/virtual/misc/uhid/0005:0171:0427.001C/input/input37
U: Uniq=8c:2a:85:74:90:d1
H: Handlers=sysrq kbd event8
'''


class HasInputTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile('w', delete=False)
        self.tmp.write(DEVICES)
        self.tmp.close()
        self.saved, remote.INPUT_DEVICES = remote.INPUT_DEVICES, self.tmp.name

    def tearDown(self):
        remote.INPUT_DEVICES = self.saved
        os.unlink(self.tmp.name)

    def test_the_remote_by_its_address(self):
        self.assertTrue(remote.has_input('8C:2A:85:74:90:D1'), 'as BlueZ writes it, upper case')
        self.assertTrue(remote.has_input('8c:2a:85:74:90:d1'))
        self.assertFalse(remote.has_input('8C:2A:85:74:90:D2'))

    def test_no_file(self):
        remote.INPUT_DEVICES = '/nonexistent'
        self.assertFalse(remote.has_input('8C:2A:85:74:90:D1'))


class PairingStateTest(unittest.TestCase):
    """A remote found late in the search is still being paired when the
    search's time is up: the search counts as running, and another one (the
    menu's OK on "none found") neither starts nor removes it."""

    def setUp(self):
        self.saved = {k: getattr(remote, k) for k in ('btctl', 'devices', 'info', 'has_input', 'SCAN_S')}
        self.removed, self.release = [], threading.Event()
        remote.btctl = lambda *a, **k: self.removed.append(a[1]) if a[0] == 'remove' else ''
        remote.devices = lambda which='': ['8C:2A:85:74:90:D1'] if which == 'Paired' else []
        remote.info = lambda mac: {'hid': True, 'paired': 'yes'}
        remote.has_input = lambda mac: False
        remote.SCAN_S = 0.2
        self.r = remote.Remotes()
        self.r._pair = lambda mac: self.release.wait(5)
        self.r._scan = lambda me: None

    def tearDown(self):
        self.release.set()
        for k, v in self.saved.items():
            setattr(remote, k, v)

    def test_pairing_keeps_the_search_running(self):
        self.r.scan_until = time.monotonic() + 0.2
        t = threading.Thread(target=self.r.pair, args=('8C:2A:85:74:90:D1',))
        t.start()
        time.sleep(0.4)                                # the search's time is up, the pairing is not
        v = self.r.view()
        self.assertTrue(v['pairing'])
        self.assertGreaterEqual(v['scanning_s'], 1)
        self.r.scan(replace=True)
        self.assertEqual(self.removed, [], 'the remote being paired is not removed')
        self.release.set()
        t.join()
        self.assertFalse(self.r.view()['pairing'])

    def test_bad_addresses(self):
        for mac in (None, 5, ['x'], 'nope'):
            with self.assertRaises(ValueError):
                self.r.pair(mac)
            with self.assertRaises(ValueError):
                self.r.forget(mac)


if __name__ == '__main__':
    unittest.main(verbosity=1)
