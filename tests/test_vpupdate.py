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
        self.box = U.Box(flash=self.flash, storage=self.storage, cmdline=self.cmdline, remount=False,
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
