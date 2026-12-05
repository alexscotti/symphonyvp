#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for remote.py's check that a paired remote's keys reach the box.

  python3 tests/test_remote.py
"""
import os
import sys
import tempfile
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


if __name__ == '__main__':
    unittest.main(verbosity=1)
