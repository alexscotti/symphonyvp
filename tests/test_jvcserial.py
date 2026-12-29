#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for src/vpapi/jvcserial.py: the box's own light controller on a
simulated JVC (a pseudo terminal for the wire's framing; a fake wire for the
controller).

  python3 tests/test_jvcserial.py
"""
import json
import os
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'src', 'vpapi'))
import jvcserial  # noqa: E402
import vpapi  # noqa: E402


class Projector:
    """A lamp JVC: power, picture mode, each mode's aperture mode and value."""

    def __init__(self):
        self.power, self.pm = b'1', '0C'
        self.modes = {'0C': ['1', -3], '0D': ['2', 0]}     # picture mode: [PMDI, PMLA]
        self.log, self.refuse, self.silent = [], set(), False

    def answer(self, kind, body):
        """(data or None for no answer) to a command, as Wire.command gives it."""
        self.log.append((kind + body).decode('ascii', 'replace'))
        if self.silent:
            return None
        cmd, arg = body[:4], body[4:]
        m = self.modes[self.pm]
        if body[:2] == b'PW':
            return self.power if kind == b'?' else b''
        if body[:2] == b'MD':
            return b'ILAFPJ -- XHP3'
        if self.power != b'1' or cmd in self.refuse or cmd in (b'PMDC', b'PMCV'):
            return None
        if kind == b'?':
            if cmd == b'PMPM':
                return b'PM' + self.pm.encode()
            if cmd == b'PMDI':
                return b'PM' + m[0].encode()
            if cmd == b'PMLA':
                return None if m[0] != '0' else b'PM' + jvcserial.numeric(m[1])   # greyed out in Auto
        elif cmd == b'PMDI':
            m[0] = arg.decode()
            return b''
        elif cmd == b'PMLA':
            v = jvcserial.numeric_value(arg)
            if not -15 <= v <= 0:
                return None
            m[1] = v
            return b''
        return None


class FakeWire:
    def __init__(self, pj, path='/dev/ttyUSB0'):
        self.pj, self.path, self.closed = pj, path, False

    def command(self, kind, body, timeout=1.0, on_sent=None):
        if self.closed:
            raise OSError('closed')
        if on_sent:
            on_sent()
        return self.pj.answer(kind, body)

    def close(self):
        self.closed = True


TABLE = [[-15, 0.25], [0, 1.0]]


class Rig:
    def __init__(self, test, table=TABLE, ports=('/dev/ttyUSB0',)):
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.tmp.cleanup)
        self.run = os.path.join(self.tmp.name, 'run')
        os.makedirs(self.run)
        self.now = [1000.0]
        self.pj = Projector()
        self.light = vpapi.Light(self.run, clock=lambda: self.now[0])
        self.mode = 'on'
        self.ports = list(ports)
        self.path = os.path.join(self.tmp.name, 'light_serial.json')
        if table:
            with open(self.path, 'w') as f:
                json.dump({'table': table}, f)
        self.said, self.take_after = [], 0
        self.sl = self.make()

    def make(self):
        sl = jvcserial.SerialLight(self.light, lambda: (self.mode, 150), self.path, ports=lambda: list(self.ports),
                                   wire=lambda p: FakeWire(self.pj, p), clock=lambda: self.now[0],
                                   log=lambda *a, **k: self.said.append(a[0]))
        sl.TAKE_AFTER_S = self.take_after
        self.light.serial = sl
        return sl

    def want(self, share):
        with open(os.path.join(self.run, 'light_wanted'), 'w') as f:
            f.write(f'{share:.4f} {self.now[0]:.3f}\n')

    def steps(self, n=1, dt=0.3):
        for _ in range(n):
            self.sl.step()
            self.now[0] += dt

    def kept(self):
        with open(self.path) as f:
            return json.load(f)

    def applied(self):
        with open(os.path.join(self.run, 'light_applied')) as f:
            return [float(x) for x in f.read().split()]


class WireTest(unittest.TestCase):
    """The framing, against a JVC at the other end of a pseudo terminal."""

    def setUp(self):
        self.master, slave = os.openpty()
        self.wire = jvcserial.Wire(os.ttyname(slave))
        os.close(slave)
        self.addCleanup(self.wire.close)
        self.addCleanup(os.close, self.master)

    def serve(self, *answers):
        got = []

        def run():
            for a in answers:
                buf = b''
                while not buf.endswith(b'\n'):
                    buf += os.read(self.master, 64)
                got.append(buf)
                os.write(self.master, a)
        t = threading.Thread(target=run, daemon=True)
        t.start()
        return got, t

    def test_operation(self):
        sent = []
        got, t = self.serve(b'\x06\x89\x01PM\n')
        self.assertEqual(self.wire.command(b'!', b'PMLA' + jvcserial.numeric(-7), on_sent=lambda: sent.append(1)), b'')
        t.join(1)
        self.assertEqual((got, sent), ([b'!\x89\x01PMLAFFF9\n'], [1]))

    def test_reference(self):
        got, t = self.serve(b'\x06\x89\x01PM\n@\x89\x01PMFFF4\n')
        self.assertEqual(jvcserial.numeric_value(self.wire.command(b'?', b'PMLA')), -12)
        t.join(1)
        self.assertEqual(got, [b'?\x89\x01PMLA\n'])

    def test_answer_in_pieces_and_noise(self):
        got, t = self.serve(b'\x06\x89\x01ZZ\n\x06\x89\x01P')
        threading.Timer(0.05, os.write, (self.master, b'W\n@\x89\x01PW1\n')).start()
        self.assertEqual(self.wire.command(b'?', b'PW'), b'1')

    def test_silence(self):
        self.serve()
        threading.Thread(target=lambda: os.read(self.master, 64), daemon=True).start()
        self.assertIsNone(self.wire.command(b'?', b'PW', timeout=0.05))
        self.serve(b'\x06\x89\x01PM\n')                       # acknowledged, never answered
        self.assertIsNone(self.wire.command(b'?', b'PMLA', timeout=0.1))


class TableTest(unittest.TestCase):
    def test_rounds_up(self):
        t = jvcserial.Table(TABLE)
        self.assertEqual((t.value_for(1.0), t.value_for(0.25), t.value_for(0.1)), (0, -15, -15))
        self.assertEqual(t.value_for(0.51), -9)               # -10 gives 0.5: not enough
        self.assertGreaterEqual(t.share(t.value_for(0.51)), 0.51)

    def test_refused(self):
        for bad in ([[0, 1]], [[0, 1], [-1, 1]], [[0, 1.2], [-1, 0.5]], [[0, 1], [-5, 0.5], [-3, 0.2]], 'x'):
            with self.assertRaises(ValueError):
                jvcserial.Table(bad)
        for bad in ({'class': 'lamp'}, {'range': [0]}, {'range': [-5, 0], 'table': TABLE}, {'max_step': -1}, []):
            with self.assertRaises(ValueError):
                jvcserial.check_config(bad)


class ControllerTest(unittest.TestCase):
    def test_no_adaptor_then_found(self):
        r = Rig(self, ports=())
        r.steps()
        self.assertEqual((r.sl.state, r.sl.active(), r.light.view('on')['controller']), ('none', False, None))
        r.ports.append('/dev/ttyUSB0')
        r.steps()
        c = r.light.view('on')['controller']
        self.assertEqual((c['kind'], c['port'], c['model'], c['calibrated']), ('serial', '/dev/ttyUSB0', 'ILAFPJ -- XHP3', True))

    def test_waits_for_a_network_controller_to_let_go(self):
        r = Rig(self, ports=())
        r.take_after = 10.0
        r.sl = r.make()
        r.ports.append('/dev/ttyUSB0')
        r.want(0.5)
        r.steps(10)                                            # 3 s: seen as the controller, nothing written
        self.assertTrue(r.light.view('on')['controller'])
        self.assertEqual(r.pj.modes['0C'], ['1', -3])
        r.steps(30)
        r.want(0.5)
        r.steps(3)
        self.assertEqual(r.pj.modes['0C'], ['0', -10])

    def test_silent_projector(self):
        r = Rig(self)
        r.pj.silent = True
        r.steps()
        self.assertEqual((r.sl.state, r.sl.active()), ('silent', False))
        self.assertIn('cross', r.sl.note)

    def test_drives_and_gives_back(self):
        r = Rig(self)
        r.want(0.5)
        r.steps()
        self.assertEqual(r.pj.modes['0C'][0], '0', 'the dynamic aperture off')
        self.assertEqual(r.sl.cls, 'iris')
        self.assertEqual(r.kept()['saved'], {'0C': ['1', -3]}, 'its own setting kept on storage')
        # -3 to -10 (0.5): at most 4 units a command, each reported as it goes out with its path
        self.assertEqual(r.pj.modes['0C'][1], -7)
        a = r.applied()
        self.assertEqual((a[0], a[1] - a[2], a[3]), (0.65, 0.0, 1000.0), 'applied from the send, 4 units of 250 ms')
        self.assertEqual(a[4:], [0.8, 0.75, 0.7, 0.65])
        r.steps()
        self.assertEqual((r.pj.modes['0C'][1], r.applied()[0], r.applied()[3]), (-10, 0.5, 750.0))
        r.want(1.0)                                            # a brighter scene
        r.steps(3)
        self.assertEqual((r.pj.modes['0C'][1], r.applied()[0], r.sl.state), (0, 1.0, 'driving'))
        r.mode = 'off'
        r.steps(30)
        self.assertEqual(r.pj.modes['0C'], ['1', -3], 'given back: its value, then its mode')
        self.assertEqual((r.kept()['saved'], r.sl.state), ({}, 'ready'))

    def test_never_below_the_lowest(self):
        r = Rig(self)
        r.want(0.05)
        r.steps(6)
        self.assertEqual((r.pj.modes['0C'][1], r.applied()[0]), (-15, 0.25))

    def test_wanted_gone_stale(self):
        r = Rig(self)
        r.want(0.5)
        r.steps(3)
        r.steps(40)                                            # vpd stopped writing
        self.assertEqual(r.pj.modes['0C'], ['1', -3])

    def test_no_table(self):
        r = Rig(self, table=None)
        r.want(0.5)
        r.steps(3)
        self.assertIn('no light table', r.sl.note)
        self.assertEqual(r.pj.modes['0C'], ['1', -3], 'nothing touched')
        r.sl.configure({'table': TABLE})
        r.now[0] += 10
        r.want(0.5)
        r.steps(3)
        self.assertEqual(r.pj.modes['0C'][1], -10)

    def test_refused_value(self):
        r = Rig(self)
        r.want(0.5)
        r.steps()
        r.pj.refuse.add(b'PMLA')
        r.steps()
        self.assertEqual((r.sl.current, r.sl.target, r.applied()[0]), (-7, -7, 0.65), 'the level it stays at is told')
        self.assertIn('not acknowledged', r.sl.note)

    def test_picture_mode_changes(self):
        r = Rig(self)
        r.want(0.5)
        r.steps(3)
        r.pj.pm = '0D'                                         # Symphony changed it: the projector shows 0D's own
        r.now[0] += 3
        r.want(0.5)
        r.steps(4)
        self.assertEqual(r.pj.modes['0D'], ['0', -10], 'taken again in the new mode')
        self.assertEqual(r.kept()['saved'], {'0C': ['1', -3], '0D': ['2', 0]})
        r.mode = 'off'
        r.steps(30)
        self.assertEqual(r.pj.modes['0D'], ['2', 0])
        self.assertEqual(r.pj.modes['0C'], ['0', -10], '0C is not showing: left alone')
        r.pj.pm = '0C'
        r.steps(12)
        self.assertEqual((r.pj.modes['0C'], r.kept()['saved']), (['1', -3], {}), 'paid when it shows again')

    def test_owed_after_a_restart(self):
        r = Rig(self)
        r.want(0.5)
        r.steps(3)
        r.sl = r.make()                                        # the box restarted with the light down
        r.mode = 'off'
        r.steps(12)
        self.assertEqual((r.pj.modes['0C'], r.kept()['saved']), (['1', -3], {}))

    def test_taken_again_keeps_what_was_owed(self):
        r = Rig(self)
        r.want(0.5)
        r.steps(3)
        r.sl = r.make()
        r.want(0.5)
        r.steps(3)
        self.assertEqual(r.sl.saved, ('1', -3), "not the box's own -10 and off")

    def test_projector_off_and_adaptor_pulled(self):
        r = Rig(self)
        r.want(0.5)
        r.steps(3)
        r.pj.power = b'2'
        r.now[0] += 3
        n = len(r.pj.log)
        r.want(0.5)
        r.steps(3)
        self.assertEqual((r.sl.state, r.sl.enabled), ('standby', False))
        self.assertFalse([c for c in r.pj.log[n:] if c.startswith('!')], 'nothing written to a projector that is off')
        r.pj.power = b'1'
        r.now[0] += 3
        r.want(0.5)
        r.steps(3)
        self.assertEqual((r.sl.state, r.sl.saved), ('driving', ('1', -3)))
        r.sl.jvc.wire.closed = True
        r.ports.clear()
        r.now[0] += 3
        r.want(0.5)
        r.steps()
        self.assertEqual((r.sl.state, r.sl.active()), ('none', False))

    def test_light_levels_hold_and_table(self):
        r = Rig(self)
        r.mode = 'off'
        lv = r.light.levels
        lv.hold = 0
        r.steps()
        self.assertEqual((lv.at, lv.positions, lv.shares[0], lv.shares[-1]), (0, list(range(0, -16, -1)), 1.0, 0.25))
        self.assertEqual(r.pj.modes['0C'], ['0', 0])
        lv.hold = 9
        r.steps()
        self.assertEqual((lv.at, r.pj.modes['0C'][1], r.sl.state), (9, -9, 'holding'))
        self.assertFalse(os.path.exists(os.path.join(r.run, 'light_applied')), 'a hold is no applied level')
        lv.hold = None
        lv.set_table({'shares': [round(1 - 0.04 * i, 4) for i in range(16)]})
        r.steps(2)
        self.assertEqual(r.pj.modes['0C'], ['1', -3], 'the test over: given back')
        cfg = r.kept()
        self.assertEqual((cfg['table'][5], cfg['table_before'], lv.table['taken']), ([-5, 0.8], TABLE, True))

    def test_hold_without_a_table(self):
        r = Rig(self, table=None)
        r.mode = 'off'
        r.light.levels.hold = 3
        r.steps()
        self.assertEqual((r.light.levels.at, r.light.levels.shares, r.pj.modes['0C'][1]), (3, [], -3))

    def test_hold_fails(self):
        r = Rig(self)
        r.pj.refuse.add(b'PMDI')
        r.light.levels.hold = 0
        r.steps()
        self.assertTrue(r.light.levels.error)


if __name__ == '__main__':
    unittest.main()
