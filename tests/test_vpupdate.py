#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for src/vpapi/vpupdate.py (A/B slot updates) and /api/update, on a
pretend box (temporary /flash and /storage).

  python3 tests/test_vpupdate.py
"""
import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'src', 'vpapi'))
import vpapi  # noqa: E402
import vpupdate as U  # noqa: E402


def tar_bytes(files):
    """An uncompressed tar of {name: bytes}; names with '/' make directories."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w') as t:
        dirs = set()
        for name, data in files.items():
            parts = name.split('/')
            for i in range(1, len(parts)):
                d = '/'.join(parts[:i])
                if d not in dirs:
                    dirs.add(d)
                    ti = tarfile.TarInfo(d); ti.type = tarfile.DIRTYPE; ti.mode = 0o755
                    t.addfile(ti)
            ti = tarfile.TarInfo(name); ti.size = len(data); ti.mode = 0o644
            t.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def make_update(version, product='symphonyvp-cube', dtb=b'DTB', tamper=None, extra=None, drop=None, symphony=True):
    m = {'MANIFEST': f'PRODUCT={product}\nVERSION={version}\nKERNEL=ours\n'.encode(),
         'kernel.img': f'kernel {version}'.encode() * 100,
         'SYSTEM': f'system {version}'.encode() * 1000,
         'dtb.img': dtb,
         'vp.tar': tar_bytes({'.vp/VERSION': version.encode(), '.vp/units/symphonyvp-api.service': b'[Unit]\n'})}
    if symphony:
        m['symphony.tar'] = tar_bytes({'.symphony/current/EXT_VERSION': version.encode()})
    if extra:
        m.update(extra)
    sums = ''.join(f'{hashlib.sha256(v).hexdigest()}  {k}\n' for k, v in m.items())
    m['SHA256SUMS'] = sums.encode()
    if tamper:
        m[tamper] = m[tamper] + b'x'
    for k in drop or ():
        m.pop(k)
    return tar_bytes(m)


class PretendBox:
    """A box running `slot` with version `version` installed the old way (no
    LAYERS for its slot), like a box installed before per-slot layers."""

    def __init__(self, slot='B', version='v1'):
        self.tmp = tempfile.TemporaryDirectory()
        r = self.tmp.name
        self.flash, self.storage = os.path.join(r, 'flash'), os.path.join(r, 'storage')
        os.makedirs(self.flash); os.makedirs(os.path.join(self.storage, '.vp', 'units'))
        os.makedirs(os.path.join(self.storage, '.symphony', 'current'))
        self.cmdline = os.path.join(r, 'cmdline')
        self.boot(slot)
        for s in 'AB':
            self.put(f'kernel_{s}.img', b'old kernel ' + s.encode())
            self.put(f'SYSTEM_{s}', b'old system ' + s.encode())
            self.put(f'SLOT_{s}.manifest', f'VERSION=v0{s}\n'.encode())
        self.put(f'SLOT_{slot}.manifest', f'VERSION={version}\n'.encode())
        self.put('slot.ini', f'vpslot={slot}\n'.encode())
        self.put('dtb.img', b'DTB')
        self.write(os.path.join(self.storage, '.vp', 'VERSION'), version.encode())
        self.write(os.path.join(self.storage, '.symphony', 'current', 'EXT_VERSION'), version.encode())
        self.reboots = []
        self.hung_panic = os.path.join(r, 'hung_task_panic')
        self.write(self.hung_panic, b'1\n')
        self.box = U.Box(flash=self.flash, storage=self.storage, cmdline=self.cmdline, remount=False,
                         hung_panic=self.hung_panic,
                         reboot=lambda: self.reboots.append(1))

    def boot(self, slot, reason='normal'):
        self.write(self.cmdline, f'BOOT_IMAGE=kernel_{slot}.img SYSTEM_IMAGE=SYSTEM_{slot} quiet vp_reboot_mode={reason} x='.encode() + b'\x80\xff')

    def put(self, name, data):
        self.write(os.path.join(self.flash, name), data)

    def write(self, path, data):
        with open(path, 'wb') as f:
            f.write(data)

    def read(self, path):
        with open(path, 'rb') as f:
            return f.read()

    def vp_version(self):
        return self.read(os.path.join(self.storage, '.vp', 'VERSION')).decode()

    def close(self):
        self.tmp.cleanup()


class UpdateFileTest(unittest.TestCase):
    def check(self, data, msg):
        with tempfile.NamedTemporaryFile() as f:
            f.write(data); f.flush()
            with self.assertRaises(U.UpdateError) as c:
                U.read_update(f.name)
            self.assertIn(msg, str(c.exception))

    def test_good(self):
        with tempfile.NamedTemporaryFile() as f:
            f.write(make_update('v2')); f.flush()
            man, members = U.read_update(f.name)
        self.assertEqual(man['VERSION'], 'v2')

    def test_refused(self):
        self.check(b'hello', 'not an update file')
        self.check(make_update('v2', product='other'), 'for other')
        self.check(make_update('v2', tamper='SYSTEM'), 'SYSTEM is damaged')
        self.check(make_update('v2', drop=['kernel.img']), 'no kernel.img')
        self.check(make_update('v2', extra={'evil.sh': b'x'}), "'evil.sh'")


class HealthTest(unittest.TestCase):
    def run_health(self, samples, need=3, timeout=100):
        t, it = [0], iter(samples)
        def sample(box):
            v = next(it)
            if isinstance(v, Exception):
                raise v
            return v
        def sleep(s):
            t[0] += s
        ok, why = U.healthy(None, 'v2', timeout=timeout, step=5, need=need, sample=sample,
                            clock=lambda: t[0], sleep=sleep)
        return ok, why, t[0]

    def test_steady(self):
        ok, _, took = self.run_health([('v2', 'active', 'NRestarts=0 NRestarts=0')] * 3)
        self.assertTrue(ok)
        self.assertEqual(took, 10, 'three samples, 5 s apart')

    def test_one_good_sample_is_not_enough(self):
        # an input service that starts, stops and is started again reads active now and then
        loop = [('v2', 'active', 'NRestarts=%d NRestarts=0' % (i // 2)) for i in range(40)]
        ok, why, _ = self.run_health(loop)
        self.assertFalse(ok)
        self.assertIn('restarted', why)
        flap = [('v2', 'active', 'n'), ('v2', 'activating', 'n')] * 20
        ok, why, _ = self.run_health(flap)
        self.assertFalse(ok)
        self.assertIn('activating', why)

    def test_late_but_steady(self):
        s = [OSError('refused')] * 4 + [('v1', 'active', 'n')] + [('v2', 'active', 'n')] * 3
        ok, _, took = self.run_health(s)
        self.assertTrue(ok)
        self.assertEqual(took, 35)

    def test_inside_the_unit_timeout(self):
        # the default: 30 s of good samples, and no more than 180 s in all (the unit allows 300)
        self.assertEqual((U.HEALTH_SAMPLES - 1) * 5, 30)
        ok, _, took = self.run_health([('v2', 'failed', 'n')] * 100, need=U.HEALTH_SAMPLES, timeout=180)
        self.assertFalse(ok)
        self.assertEqual(took, 180)


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.b = PretendBox('B', 'v1')
        self.u = U.Updater(self.b.box)

    def tearDown(self):
        self.b.close()

    def install(self, data):
        p = self.u.receive(io.BytesIO(data), len(data))
        self.u.install(p, reboot=False)

    def test_install_into_the_other_slot(self):
        self.install(make_update('v2'))
        f = self.b.flash
        self.assertEqual(self.b.read(os.path.join(f, 'kernel_A.img')), b'kernel v2' * 100)
        self.assertEqual(self.b.read(os.path.join(f, 'SYSTEM_A')), b'system v2' * 1000)
        self.assertEqual(self.b.read(os.path.join(f, 'kernel_B.img')), b'old kernel B', 'running slot untouched')
        self.assertEqual(self.b.box.next_slot(), 'A')
        self.assertEqual(self.b.box.trial(), {'trial': 'A', 'previous': 'B', 'version': 'v2'})
        self.assertEqual(self.b.read(os.path.join(f, 'trial.ini')), b'vptrial=A\nvpprevious=B\nvpversion=v2\n')
        self.assertTrue(os.path.exists(os.path.join(f, 'LAYERS_B.tar')), "the running slot's software kept")
        self.assertEqual(self.b.vp_version(), 'v2')
        self.assertEqual(self.b.box.layers_version(), 'v2')
        self.assertFalse(os.path.exists(self.b.box.stage), 'upload removed')
        self.assertEqual(self.u.state['phase'], 'rebooting')

    def test_start_up_picture(self):
        self.install(make_update('v2', extra={'oemsplash-1080.png': b'PNG notes'}))
        self.assertEqual(self.b.read(os.path.join(self.b.flash, 'oemsplash-1080.png')), b'PNG notes')

    def test_dtb_change_refused(self):
        with self.assertRaises(U.UpdateError):
            self.install(make_update('v2', dtb=b'OTHER'))
        self.assertEqual(self.b.box.next_slot(), 'B')
        self.assertEqual(self.u.state['phase'], 'failed')
        self.install(make_update('v2'))               # the lock was released

    def test_one_at_a_time(self):
        data = make_update('v2')
        self.u.receive(io.BytesIO(data), len(data))
        with self.assertRaises(U.UpdateError):
            self.u.receive(io.BytesIO(data), len(data))

    def test_short_upload(self):
        data = make_update('v2')
        with self.assertRaises(U.UpdateError):
            self.u.receive(io.BytesIO(data[:1000]), len(data))
        self.install(data)

    def test_trial_kept(self):
        self.install(make_update('v2'))
        self.b.boot('A')
        self.assertEqual(U.sync(self.b.box)[:13], 'layers match ')
        r = U.check(self.b.box, health=lambda box, v: (True, ''))
        self.assertEqual(r, 'v2 kept')
        self.assertIsNone(self.b.box.trial())
        self.assertEqual(self.b.box.next_slot(), 'A')
        self.assertEqual(self.b.box.last_result()['result'], 'ok')
        self.assertEqual(self.b.reboots, [])

    def test_trial_fails_goes_back(self):
        self.install(make_update('v2'))
        self.b.boot('A')
        U.check(self.b.box, health=lambda box, v: (False, 'no answer'))
        self.assertEqual(self.b.box.next_slot(), 'B')
        self.assertEqual(self.b.vp_version(), 'v1', "the previous slot's software is back")
        self.assertEqual(self.b.reboots, [1])
        self.assertEqual(self.b.box.last_result()['result'], 'failed')

    def test_new_kernel_did_not_load(self):
        self.install(make_update('v2'))
        self.b.boot('B', 'kernel_panic')               # the bootloader fell back
        self.assertIn('did not boot (its kernel stopped with a panic)', U.check(self.b.box, health=lambda box, v: (True, '')))
        self.assertIn('panic', self.b.box.last_result()['message'])
        self.assertIsNone(self.b.box.trial())
        U.sync(self.b.box)                             # B's own software back, once
        self.assertEqual(self.b.vp_version(), 'v1')
        self.assertEqual(self.b.reboots, [1])
        self.assertEqual(U.sync(self.b.box)[:13], 'layers match ')

    def test_fallback_then_layers_restart_keeps_the_previous_slot(self):
        self.install(make_update('v2'))
        self.b.boot('B', 'cold_boot')                  # power cut during the trial
        U.sync(self.b.box)                             # first thing at boot
        self.assertEqual(self.b.box.next_slot(), 'B', 'the restart sync makes must not start the trial again')
        self.assertIsNone(self.b.box.trial())
        self.assertEqual(self.b.vp_version(), 'v1')
        self.assertEqual(self.b.reboots, [1])
        self.assertIn('switched off and on', self.b.box.last_result()['message'])
        self.b.boot('B')
        self.assertEqual(U.check(self.b.box, health=lambda box, v: (True, '')), 'no update on trial')

    def test_failed_trial_repoints_the_slot_before_closing_the_trial(self):
        # a power cut between the two must not leave the failed slot next with no trial
        self.install(make_update('v2'))
        self.b.boot('A')
        seen, real = [], os.remove
        def remove(path):
            if path.endswith('trial.ini'):
                seen.append(self.b.box.next_slot())
            real(path)
        os.remove = remove
        try:
            U.check(self.b.box, health=lambda box, v: (False, 'no answer'))
        finally:
            os.remove = real
        self.assertEqual(seen, ['B'], 'slot.ini named the previous slot when trial.ini went')
        self.assertTrue(self.b.box.failed('A'))

    def test_power_cut_after_the_slot_is_repointed(self):
        # check got as far as slot.ini: the bootloader starts B, the trial still names A
        self.install(make_update('v2'))
        self.b.box.set_next('B')
        self.b.boot('B', 'cold_boot')
        U.sync(self.b.box)
        self.assertIsNone(self.b.box.trial())
        self.assertEqual((self.b.box.next_slot(), self.b.vp_version()), ('B', 'v1'))
        self.assertTrue(self.b.box.failed('A'))

    def test_go_back_to_a_failed_version_is_a_trial(self):
        self.install(make_update('v2'))
        self.b.boot('A')
        U.check(self.b.box, health=lambda box, v: (False, 'no answer'))
        self.b.boot('B'); U.sync(self.b.box)
        self.assertIsNone(self.b.box.trial())
        self.u.go_back(reboot=False)                   # to the version that failed
        self.assertEqual(self.b.box.next_slot(), 'A')
        self.assertEqual(self.b.box.trial(), {'trial': 'A', 'previous': 'B', 'version': 'v2'})
        self.b.boot('B', 'kernel_panic')               # it fails again: the bootloader comes back
        U.sync(self.b.box)
        self.assertEqual((self.b.box.next_slot(), self.b.vp_version()), ('B', 'v1'))
        self.u.go_back(reboot=False)                   # and once more, this time it comes up
        self.b.boot('A')
        self.assertEqual(U.check(self.b.box, health=lambda box, v: (True, '')), 'v2 kept')
        self.assertFalse(self.b.box.failed('A'))
        self.b.boot('A'); U.sync(self.b.box)
        self.u.go_back(reboot=False)                   # B never failed: no trial
        self.assertIsNone(self.b.box.trial())

    def test_go_back_right_after_an_install_keeps_its_trial(self):
        self.install(make_update('v2'))                # its restart is still to come
        self.u.go_back(reboot=False)
        self.assertEqual(self.b.box.next_slot(), 'A')
        self.assertEqual(self.b.box.trial(), {'trial': 'A', 'previous': 'B', 'version': 'v2'})

    def test_go_back_from_a_version_on_trial_closes_the_trial(self):
        self.install(make_update('v2'))
        self.b.boot('A')
        self.u.go_back(reboot=False)
        self.assertEqual(self.b.box.next_slot(), 'B')
        self.assertIsNone(self.b.box.trial())

    def test_install_closes_a_trial_nobody_settled_before_it_writes(self):
        # check died: trial.ini still names the running slot, and a start from power-on
        # would go to the other slot, the one this install takes apart
        self.install(make_update('v2'))
        self.b.boot('A')
        self.b.box.uptime = lambda: 4000
        state = []
        real = self.u.copy_verified
        def copy(t, member, dest):
            state.append((self.b.box.trial(), self.b.box.next_slot()))
            real(t, member, dest)
        self.u.copy_verified = copy
        self.install(make_update('v3'))
        self.assertEqual(state[0], (None, 'A'), 'no trial, and the running slot next, while slot B is written')
        self.assertEqual(self.b.box.trial(), {'trial': 'B', 'previous': 'A', 'version': 'v3'})

    def test_install_names_the_running_slot_while_it_writes(self):
        self.b.box.set_next('A')                       # as tools/vpdeploy --no-reboot leaves it
        state = []
        real = self.u.copy_verified
        def copy(t, member, dest):
            state.append(self.b.box.next_slot())
            real(t, member, dest)
        self.u.copy_verified = copy
        self.install(make_update('v2'))
        self.assertEqual(state[0], 'B')
        self.assertEqual(self.b.box.next_slot(), 'A')

    def test_install_forgets_that_the_slot_failed(self):
        self.install(make_update('v2'))
        self.b.boot('A')
        U.check(self.b.box, health=lambda box, v: (False, 'no answer'))
        self.b.boot('B'); U.sync(self.b.box)
        self.install(make_update('v3'))
        self.assertFalse(os.path.exists(os.path.join(self.b.flash, 'SLOT_A.failed')))

    def test_read_back_differs(self):
        # the stick does not hold what was written: nothing is switched, the running slot stays
        real = U.read_back
        U.read_back = lambda path: 'no'
        try:
            with self.assertRaises(U.UpdateError) as c:
                self.install(make_update('v2'))
        finally:
            U.read_back = real
        self.assertIn('did not read back', str(c.exception))
        self.assertEqual(self.b.box.next_slot(), 'B')
        self.assertIsNone(self.b.box.trial())
        self.assertEqual([n for n in os.listdir(self.b.flash) if n.startswith('LAYERS') or n.endswith('.vpnew')], [],
                         'nothing that did not read back is kept')

    def test_layers_are_read_back(self):
        real, seen = U.read_back, []
        def rb(path):
            seen.append(os.path.basename(path))
            return real(path)
        U.read_back = rb
        try:
            self.install(make_update('v2'))
        finally:
            U.read_back = real
        self.assertIn('LAYERS_A.tar.tmp', seen)
        self.assertIn('LAYERS_B.tar.tmp', seen, "the running slot's snapshot too")
        with tarfile.open(os.path.join(self.b.flash, 'LAYERS_A.tar')) as t:
            self.assertIn('.vp/VERSION', t.getnames())

    def hung(self):
        return self.b.read(self.b.hung_panic).strip()

    def test_no_hung_task_panic_from_the_upload_to_the_end(self):
        # a slow stick blocks writeback for over a minute: that must not restart the box
        seen, real = [], self.u.copy_verified
        def cv(*a):
            seen.append(self.hung())
            return real(*a)
        self.u.copy_verified = cv
        data = make_update('v2')
        p = self.u.receive(io.BytesIO(data), len(data))
        self.assertEqual(self.hung(), b'0', 'off between the upload and the install')
        self.u.install(p, reboot=False)
        self.assertEqual(seen, [b'0', b'0'])
        self.assertEqual(self.hung(), b'1', 'on again')

    def test_hung_task_panic_back_after_a_failure(self):
        data = make_update('v2')
        with self.assertRaises(U.UpdateError):         # the upload stops
            self.u.receive(io.BytesIO(data[:1000]), len(data))
        self.assertEqual(self.hung(), b'1')
        with self.assertRaises(U.UpdateError):         # the install fails
            self.install(make_update('v2', dtb=b'OTHER'))
        self.assertEqual(self.hung(), b'1')
        with self.assertRaises(U.UpdateError):         # no space
            self.u.begin(1 << 60)
        self.assertEqual(self.hung(), b'1')
        with self.assertRaises(U.UpdateError):         # nothing to go back to
            self.u.go_back(reboot=False)
        self.assertEqual(self.hung(), b'1')
        self.u.begin(10)
        self.u.abandon('no thread')
        self.assertEqual(self.hung(), b'1')

    def test_a_refused_second_update_leaves_the_first_ones_hold(self):
        self.u.begin(10)
        with self.assertRaises(U.UpdateError):
            self.u.begin(10)
        self.assertEqual(self.hung(), b'0')

    def test_hung_task_panic_off_stays_off(self):
        self.b.write(self.b.hung_panic, b'0\n')        # symphonyvp-watchdog stopped
        self.install(make_update('v2'))
        self.assertEqual(self.hung(), b'0')

    def test_no_hung_task_detector(self):
        os.remove(self.b.hung_panic)
        self.install(make_update('v2'))
        self.assertEqual(self.u.state['phase'], 'rebooting')
        self.assertFalse(os.path.exists(self.b.hung_panic))

    def test_written_to_the_stick_as_it_goes(self):
        real, every, n = os.fsync, U.SYNC_EVERY, []
        os.fsync = lambda fd: (n.append(os.fstat(fd).st_size), real(fd))
        U.SYNC_EVERY = 2 << 20
        try:
            with open(os.path.join(self.b.tmp.name, 'big'), 'wb') as fh:
                out = U._Paced(fh)
                for _ in range(5):
                    out.write(b'x' * (1 << 20))
                out.sync()
            self.assertEqual(n, [2 << 20, 4 << 20, 5 << 20])
            n.clear()
            self.install(make_update('v2', extra={'SYSTEM': b's' * (5 << 20)}))
            # both the upload and SYSTEM reach the disk in steps
            self.assertGreaterEqual(n.count(2 << 20), 2)
            self.assertGreaterEqual(n.count(4 << 20), 2)
        finally:
            os.fsync, U.SYNC_EVERY = real, every
        self.assertEqual(os.path.getsize(os.path.join(self.b.flash, 'SYSTEM_A')), 5 << 20)

    def test_go_back_and_forth(self):
        self.install(make_update('v2'))
        self.b.boot('A'); U.check(self.b.box, health=lambda box, v: (True, ''))
        self.u.go_back(reboot=False)
        self.assertEqual(self.b.box.next_slot(), 'B')
        self.assertEqual(self.b.vp_version(), 'v1')
        self.b.boot('B')
        self.assertEqual(U.sync(self.b.box)[:13], 'layers match ')
        self.u.go_back(reboot=False)
        self.assertEqual(self.b.vp_version(), 'v2')

    def test_failed_software_change_leaves_the_box_on_its_version(self):
        real = self.b.box.apply_layers
        calls = []

        def once(tar, ver):
            calls.append(ver)
            if len(calls) == 1:
                raise OSError(28, 'No space left on device')
            return real(tar, ver)
        self.b.box.apply_layers = once
        with self.assertRaises(OSError):
            self.install(make_update('v2'))
        self.assertEqual(self.b.box.next_slot(), 'B', 'still set to start what it runs')
        self.assertIsNone(self.b.box.trial())
        self.assertEqual(self.b.vp_version(), 'v1')
        self.assertEqual(self.u.state['phase'], 'failed')
        self.assertEqual(U.sync(self.b.box)[:13], 'layers match ')
        self.assertEqual(self.b.reboots, [])

    def test_cut_before_the_switch(self):
        # the power goes after the new software is in /storage, before trial.ini and slot.ini
        real = self.b.box.write_text

        def cut(path, text):
            if path.endswith('trial.ini'):
                raise KeyboardInterrupt('power cut')
            return real(path, text)
        self.b.box.write_text = cut
        with self.assertRaises(KeyboardInterrupt):
            self.install(make_update('v2'))
        self.b.box.write_text = real
        self.assertEqual(self.b.box.next_slot(), 'B')
        self.b.boot('B')
        self.assertIn('restored', U.sync(self.b.box))
        self.assertEqual(self.b.vp_version(), 'v1')
        self.assertEqual(self.b.reboots, [1])
        self.assertEqual(U.sync(self.b.box)[:13], 'layers match ')

    def test_cut_inside_the_software_change(self):
        real = self.b.box.install_units
        self.b.box.install_units = lambda: (_ for _ in ()).throw(KeyboardInterrupt('power cut'))
        with self.assertRaises(KeyboardInterrupt):
            self.install(make_update('v2'))
        self.b.box.install_units = real
        self.assertEqual(self.b.box.layers_version(), 'changing')
        self.b.boot('B')
        self.assertIn('restored', U.sync(self.b.box))
        self.assertEqual(self.b.vp_version(), 'v1')

    def test_go_back_that_fails_changes_nothing(self):
        self.install(make_update('v2'))
        self.b.boot('A'); U.check(self.b.box, health=lambda box, v: (True, ''))
        real = self.b.box.apply_layers
        calls = []

        def once(tar, ver):
            calls.append(ver)
            if len(calls) == 1:
                raise OSError(28, 'No space left on device')
            return real(tar, ver)
        self.b.box.apply_layers = once
        with self.assertRaises(U.UpdateError):
            self.u.go_back(reboot=False)
        self.assertEqual(self.b.box.next_slot(), 'A')
        self.assertEqual(self.b.vp_version(), 'v2')
        self.u.go_back(reboot=False)
        self.assertEqual(self.b.box.next_slot(), 'B')
        self.assertEqual(self.b.vp_version(), 'v1')

    def test_not_enough_space(self):
        import shutil
        real = shutil.disk_usage
        shutil.disk_usage = lambda p: real(p)._replace(free=1 << 20)
        try:
            data = make_update('v2')
            with self.assertRaisesRegex(U.UpdateError, 'not enough space'):
                self.u.receive(io.BytesIO(data), len(data))
        finally:
            shutil.disk_usage = real
        self.assertEqual(self.b.box.next_slot(), 'B')
        self.install(make_update('v2'))                # the lock was released

    def test_no_install_while_on_trial(self):
        self.install(make_update('v2'))
        self.b.boot('A')                               # started; vpupdate check has not kept it yet
        self.b.box.uptime = lambda: 60
        data = make_update('v3')
        with self.assertRaisesRegex(U.UpdateError, 'still being checked'):
            self.u.receive(io.BytesIO(data), len(data))
        self.assertEqual(self.b.read(os.path.join(self.b.flash, 'kernel_B.img')), b'old kernel B',
                         'the fallback slot is untouched')

    def test_update_without_symphony_layer_keeps_it(self):
        self.install(make_update('v2', symphony=False))
        p = os.path.join(self.b.storage, '.symphony', 'current', 'EXT_VERSION')
        self.assertEqual(self.b.read(p), b'v1')


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.b = PretendBox('B', 'v1')
        d = os.path.join(self.b.tmp.name, 'settings')
        self.srv = vpapi.Server(('127.0.0.1', 0), vpapi.Handler)
        self.srv.store = vpapi.Store(os.path.join(d, 'settings.json'), os.path.join(d, 'run'),
                                     kernel_params=os.path.join(d, 'params'))
        self.srv.updater = U.Updater(self.b.box)
        self.srv.live = vpapi.Live(os.path.join(d, 'run'), 'v1')
        self.srv.web_dir = d
        self.srv.version = 'v1'
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close(); self.b.close()

    def call(self, method, path, data=None):
        req = urllib.request.Request(f'http://127.0.0.1:{self.port}{path}', method=method, data=data)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_upload_and_install(self):
        code, s = self.call('GET', '/api/update')
        self.assertEqual((code, s['running_slot'], s['slots']['B']['version']), (200, 'B', 'v1'))
        self.assertEqual(self.call('POST', '/api/update', b'junk')[0], 202, 'accepted, then checked')
        for _ in range(50):
            s = self.call('GET', '/api/update')[1]
            if s['progress']['phase'] == 'failed':
                break
            time.sleep(0.1)
        self.assertIn('not an update file', s['progress']['message'])
        code, s = self.call('POST', '/api/update', make_update('v2'))
        self.assertEqual(code, 202)
        for _ in range(50):
            s = self.call('GET', '/api/update')[1]
            if s['progress']['phase'] in ('rebooting', 'failed'):
                break
            time.sleep(0.1)
        self.assertEqual(s['progress']['phase'], 'rebooting', s['progress'])
        self.assertEqual((s['next_slot'], s['slots']['A']['version']), ('A', 'v2'))
        time.sleep(2.3)
        self.assertEqual(self.b.reboots, [1])

    def test_a_stalled_upload_gives_the_lock_back(self):
        import socket
        os.environ['VPAPI_UPLOAD_TIMEOUT'] = '1'
        try:
            sk = socket.create_connection(('127.0.0.1', self.port))
            sk.sendall(b'POST /api/update HTTP/1.1\r\nHost: x\r\nContent-Length: 100000\r\n\r\n' + b'x' * 1000)
            time.sleep(1.5)
            self.assertEqual(self.call('GET', '/api/update')[1]['progress']['phase'], 'failed')
            sk.close()
            self.assertEqual(self.call('POST', '/api/update', make_update('v2'))[0], 202)
        finally:
            del os.environ['VPAPI_UPLOAD_TIMEOUT']

    def test_a_refused_upload_is_heard(self):
        import http.client
        self.srv.updater.lock.acquire()                # an update in progress
        try:
            c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=10)
            c.request('POST', '/api/update', body=b'x' * (8 << 20))
            r = c.getresponse()
            self.assertEqual(r.status, 409)
            self.assertIn(b'in progress', r.read())
        finally:
            self.srv.updater.lock.release()

    def test_go_back_needs_layers(self):
        code, s = self.call('POST', '/api/update/goback')
        self.assertEqual(code, 409)
        self.assertIn('predates', s['error'])


if __name__ == '__main__':
    unittest.main(verbosity=1)
