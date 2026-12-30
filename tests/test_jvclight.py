#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for src/vpapi/jvclight.py: the box's own light controller on a
simulated JVC (a pseudo terminal and a local socket for the wires' framing; a
fake wire for the controller).

  python3 tests/test_jvclight.py
"""
import hashlib
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'src', 'vpapi'))
import jvc_login  # noqa: E402
import jvclight  # noqa: E402
import jvcnet  # noqa: E402
import vpapi  # noqa: E402


class Projector:
    """A lamp JVC: power, picture mode, each mode's aperture mode and value."""

    def __init__(self):
        self.power, self.pm = b'1', '0C'
        self.modes = {'0C': ['1', -3], '0D': ['2', 0]}     # picture mode: [PMDI, PMLA]
        self.log, self.refuse, self.silent, self.moves = [], set(), False, []
        self.meanwhile = None                                  # called while a move is not acknowledged yet

    def answer(self, kind, body):
        """(data or None for no answer) to a command, as Wire.command gives it: what
        follows the header, as an RS500 answers (its PMPM: 40 89 01 "PM" "0C" 0A)."""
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
                return self.pm.encode()
            if cmd == b'PMDI':
                return m[0].encode()
            if cmd == b'PMLA':
                return None if m[0] != '0' else jvclight.numeric(m[1])   # greyed out in Auto
        elif cmd == b'PMDI':
            m[0] = arg.decode()
            return b''
        elif cmd == b'PMLA':
            v = jvclight.numeric_value(arg)
            if not -15 <= v <= 0:
                return None
            m[1] = v
            return b''
        return None


class FakeWire:
    """now: the clock, for an iris that acknowledges a move 0.23 s a unit late (slow)."""

    def __init__(self, pj, path='/dev/ttyUSB0', now=None, slow=0.0):
        self.pj, self.path, self.closed, self.now, self.slow = pj, path, False, now, slow

    def command(self, kind, body, timeout=1.0, on_sent=None, waiting=None):
        if self.closed:
            raise OSError('closed')
        if on_sent:
            on_sent()
        if kind == b'!' and body[:4] == b'PMLA' and self.slow:
            v = jvclight.numeric_value(body[4:])
            self.pj.moves.append((round(self.now[0], 3), v))
            until = self.now[0] + self.slow * abs(v - self.pj.modes[self.pj.pm][1])
            while self.now[0] < until:
                self.now[0] += 0.02
                if self.pj.meanwhile:
                    self.pj.meanwhile()
                if waiting:
                    waiting()
        return self.pj.answer(kind, body)

    def close(self):
        self.closed = True


TABLE = [[-15, 0.25], [0, 1.0]]


class Rig:
    def __init__(self, test, table=TABLE, ports=('/dev/ttyUSB0',), slow=0.0, delay=150, **config):
        self.slow, self.delay = slow, delay
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.tmp.cleanup)
        self.run = os.path.join(self.tmp.name, 'run')
        os.makedirs(self.run)
        self.now = [1000.0]
        self.pj = Projector()
        self.light = vpapi.Light(self.run, clock=lambda: self.now[0])
        self.light.delay = lambda: self.delay
        self.mode = 'on'
        self.ports = list(ports)
        self.path = os.path.join(self.tmp.name, 'light_projector.json')
        if table:
            with open(self.path, 'w') as f:
                json.dump(dict({'table': table}, **config), f)
        self.said, self.take_after = [], 0
        self.sl = self.make()

    def make(self):
        sl = jvclight.JvcLight(self.light, lambda: (self.mode, self.delay), self.path, ports=lambda: list(self.ports),
                                   wire=lambda p: FakeWire(self.pj, p, self.now, self.slow), clock=lambda: self.now[0],
                                   log=lambda *a, **k: self.said.append(a[0]))
        sl.TAKE_AFTER_S = self.take_after
        self.light.jvc = sl
        return sl

    def want(self, share, deep=0, at=0.0):
        with open(os.path.join(self.run, 'light_wanted'), 'w') as f:
            f.write(f'{share:.4f} {self.now[0]:.3f} {deep} {at:.3f}\n')

    def play(self, seconds, share, deep=0, at=0.0):
        """As run() does it, vpd asking for `share` all the while: the reports of new levels."""
        end, out = self.now[0] + seconds, []
        told = self.light.set_applied

        def listen(body, delay):
            if not out or out[-1][1] != body['applied']:
                out.append((round(self.now[0] - body.get('age_ms', 0) / 1000, 2), body['applied']))
            told(body, delay)
        self.light.set_applied = listen
        while self.now[0] < end:
            self.want(share, deep, at)
            nap = self.sl.step()                               # (the clock moves in it too)
            self.now[0] += nap or 0.001
        self.light.set_applied = told
        return out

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
        self.wire = jvclight.Wire(os.ttyname(slave))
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
        self.assertEqual(self.wire.command(b'!', b'PMLA' + jvclight.numeric(-7), on_sent=lambda: sent.append(1)), b'')
        t.join(1)
        self.assertEqual((got, sent), ([b'!\x89\x01PMLAFFF9\n'], [1]))

    def test_reference(self):
        got, t = self.serve(b'\x06\x89\x01PM\n@\x89\x01PMFFF4\n')
        self.assertEqual(jvclight.numeric_value(self.wire.command(b'?', b'PMLA')), -12)
        t.join(1)
        self.assertEqual(got, [b'?\x89\x01PMLA\n'])

    def test_answer_in_pieces_and_noise(self):
        got, t = self.serve(b'\x06\x89\x01ZZ\n\x06\x89\x01P')
        threading.Timer(0.05, os.write, (self.master, b'W\n@\x89\x01PW1\n')).start()
        self.assertEqual(self.wire.command(b'?', b'PW'), b'1')

    def test_something_else_done_while_it_waits(self):
        got, t = self.serve(b'')
        n = []

        def waiting():
            n.append(1)
            if len(n) == 3:
                os.write(self.master, b'\x06\x89\x01PM\n')
        self.assertEqual(self.wire.command(b'!', b'PMLA0000', 5.0, None, waiting), b'')
        self.assertEqual(len(n), 3)

    def test_silence(self):
        self.serve()
        threading.Thread(target=lambda: os.read(self.master, 64), daemon=True).start()
        self.assertIsNone(self.wire.command(b'?', b'PW', timeout=0.05))
        self.serve(b'\x06\x89\x01PM\n')                       # acknowledged, never answered
        self.assertIsNone(self.wire.command(b'?', b'PMLA', timeout=0.1))


class TableTest(unittest.TestCase):
    def test_rounds_up(self):
        t = jvclight.Table(TABLE)
        self.assertEqual((t.value_for(1.0), t.value_for(0.25), t.value_for(0.1)), (0, -15, -15))
        self.assertEqual(t.value_for(0.51), -9)               # -10 gives 0.5: not enough
        self.assertGreaterEqual(t.share(t.value_for(0.51)), 0.51)

    def test_refused(self):
        for bad in ([[0, 1]], [[0, 1], [-1, 1]], [[0, 1.2], [-1, 0.5]], [[0, 1], [-5, 0.5], [-3, 0.2]], 'x'):
            with self.assertRaises(ValueError):
                jvclight.Table(bad)
        for bad in ({'class': 'lamp'}, {'range': [0]}, {'range': [-5, 0], 'table': TABLE}, {'max_step': -1}, []):
            with self.assertRaises(ValueError):
                jvclight.check_config(bad)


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
        # -3 to -10 (0.5), announced first, then in one command
        self.assertEqual(r.pj.modes['0C'][1], -3)
        a = r.applied()
        self.assertEqual((a[0], round(a[2] - a[1], 3)), (0.5, 0.05), 'told before it goes out')
        r.steps()
        self.assertEqual((r.pj.modes['0C'][1], r.applied()[0], len(r.applied())), (-10, 0.5, 3))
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
        r.steps(3)
        r.pj.refuse.add(b'PMLA')
        r.want(0.8)
        r.steps(3)
        self.assertEqual((r.sl.ctl.current, r.sl.ctl.target, r.applied()[0]), (-10, -10, 0.5), 'the level it stays at is told')
        self.assertIn('not acknowledged', r.sl.view()['note'])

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
        self.assertEqual(r.sl.ctl.saved, ('1', -3), "not the box's own -10 and off")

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
        self.assertEqual((r.sl.state, r.sl.ctl.saved), ('driving', ('1', -3)))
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
        r.steps(2)
        self.assertEqual((lv.at, lv.positions, lv.shares[0], lv.shares[-1]), (0, list(range(0, -16, -1)), 1.0, 0.25))
        self.assertEqual(r.pj.modes['0C'], ['0', 0])
        lv.hold = 9
        r.steps(2)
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
        r.steps(2)
        self.assertEqual((r.light.levels.at, r.light.levels.shares, r.pj.modes['0C'][1]), (3, [], -3))

    # The JVC RS500 as filmed: deaf for 0.23 s a unit after a command, a second
    # iris past -11, 95 ms slower to leave full light.
    RS500 = {'open_slack_ms': 95, 'fast_limit': -11, 'deep_open_ms': 450}
    LEVELS = [[-15, 0.27], [-11, 0.5], [0, 1.0]]

    def rs500(self):
        r = Rig(self, table=self.LEVELS, slow=0.23, delay=-190, **self.RS500)
        r.play(12, 1.0)
        self.assertEqual(r.sl.state, 'driving')
        r.pj.moves.clear()
        return r

    def test_one_move_in_time_for_its_cut(self):
        r = self.rs500()
        t = r.now[0]
        cut = t + 0.4                                          # the picture's change is to begin here
        told = r.play(4, 0.3, at=cut)
        self.assertEqual(len(r.pj.moves), 1, 'one jump of the light, and not into the second iris')
        when, value = r.pj.moves[0]
        self.assertEqual(value, -11)
        # Light Delay -190: the light's command 190 ms after the picture; 95 ms sooner from full light
        self.assertAlmostEqual(when, cut + 0.19 - 0.095, delta=0.021)
        self.assertEqual(told, [(round(cut + 0.19, 2), 0.5)], 'told once, for when the light moves')

    def test_the_next_level_is_told_while_the_iris_is_deaf(self):
        r = self.rs500()
        heard, told = [], r.light.set_applied
        r.light.set_applied = lambda body, delay: (heard.append((r.now[0], body)), told(body, delay))
        r.pj.meanwhile = lambda: r.want(1.0)                   # the scene brightens before the acknowledgement
        r.want(0.3)
        while len(r.pj.moves) < 1:
            r.want(0.3)
            r.steps(dt=0.02)
        sent = r.pj.moves[0][0]
        self.assertAlmostEqual(r.now[0], sent + 0.23 * 11, delta=0.05)
        when, body = next((t, b) for t, b in heard if t > sent and b['applied'] == 1.0)
        self.assertLess(when, sent + 0.1, 'told at once, not after the acknowledgement')
        r.pj.meanwhile = None
        r.play(2, 1.0)
        self.assertEqual([v for _, v in r.pj.moves], [-11, 0])
        self.assertGreaterEqual(r.pj.moves[1][0], sent + 0.23 * 11, 'sent once it can be heard')
        self.assertAlmostEqual(r.pj.moves[1][0], when - body['age_ms'] / 1000, delta=0.03)

    def test_a_black_picture_takes_the_second_iris(self):
        r = self.rs500()
        r.play(8, 0.143, deep=1)
        self.assertEqual(r.pj.modes['0C'][1], -15)
        self.assertEqual([v for _, v in r.pj.moves], [-3, -6, -9, -12, -15], 'in small commands: it may have to be back soon')
        r.pj.moves.clear()
        r.play(5, 1.0)
        self.assertEqual([v for _, v in r.pj.moves], [0])

    def test_a_new_configuration_is_used_at_once(self):
        r = self.rs500()
        r.play(4, 0.3)
        self.assertEqual(r.pj.modes['0C'][1], -11)
        r.sl.configure({'fast_limit': -8})
        r.play(6, 0.3)
        self.assertEqual((r.pj.modes['0C'][1], r.kept()['saved']), (-8, {'0C': ['1', -3]}))
        r.mode = 'off'
        r.steps(30)
        self.assertEqual(r.pj.modes['0C'], ['1', -3])

    def test_a_setting_it_cannot_read_is_left_alone(self):
        for cmd, bad in ((b'PMPM', b''), (b'PMDI', b''), (b'PMDI', b'??')):
            r = Rig(self)
            answer = r.pj.answer
            r.pj.answer = lambda kind, body: bad if kind == b'?' and body[:4] == cmd else answer(kind, body)
            r.want(0.5)
            r.steps(3)
            self.assertEqual((r.pj.modes['0C'], r.sl.enabled), (['1', -3], False))

    def test_hold_fails(self):
        r = Rig(self)
        r.pj.refuse.add(b'PMDI')
        r.light.levels.hold = 0
        r.steps()
        self.assertTrue(r.light.levels.error)


class KeptTest(unittest.TestCase):
    def test_one_bad_part_costs_itself_only(self):
        raw = {'table': TABLE, 'password': 'secret', 'max_step': 'many',
               'saved': {'0C': ['1', -3], '0D': ['2', 'x'], '0E': None}}
        said = []
        cfg = jvclight.read_config(raw, lambda *a, **k: said.append(a[0]))
        self.assertEqual((cfg['table'], cfg['password'], cfg['saved']),
                         (jvclight.check_config({'table': TABLE})['table'], 'secret', {'0C': ['1', -3]}))
        self.assertNotIn('max_step', cfg)
        self.assertIn('max_step', said[0])

    def test_announced_then_gone_out(self):
        """The level is told again when its command has gone out, with that moment."""
        r = Rig(self, delay=-90)                 # a lead of 290 ms
        r.steps(3)
        told, real = [], r.light.set_applied
        r.light.set_applied = lambda body, delay: (told.append(dict(body)), real(body, delay))[1]
        r.play(3, 0.5)
        new = [b for b in told if b['applied'] < 1]
        self.assertEqual([b['planned'] for b in new[:2]], [True, False])
        self.assertLess(new[0]['age_ms'], 0)
        self.assertGreaterEqual(new[1]['age_ms'], 0)


class NetProjector:
    """The control port of a Projector on a local socket: one connection at a time."""

    def __init__(self, pj, want=b'PJREQ'):
        self.pj, self.want, self.logins, self.open, self.conn = pj, want, [], 0, None
        self.sock = socket.create_server(('127.0.0.1', 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            self.open, self.conn = 1, c
            try:
                self.talk(c)
            except OSError:
                pass
            c.close()
            self.open = 0

    def talk(self, c):
        c.sendall(b'PJ_OK')
        while True:
            got = c.recv(200)
            if not got:
                return
            self.logins.append(got)
            c.sendall(b'PJACK' if got == self.want else b'PJNAK')
            if got == self.want:
                break
        buf = b''
        while True:
            got = c.recv(200)
            if not got:
                return
            buf += got
            while b'\n' in buf:
                f, buf = buf.split(b'\n', 1)
                kind, body = f[:1], f[3:]
                d = self.pj.answer(kind, body)
                if d is not None:
                    c.sendall(b'\x06\x89\x01' + body[:2] + b'\n')
                    if kind == b'?':
                        c.sendall(b'@\x89\x01' + body[:2] + d + b'\n')


HASHED = b'PJREQ_' + hashlib.sha256(b'12345678JVCKWPJ').hexdigest().encode()


class NetWireTest(unittest.TestCase):
    def wire(self, want=b'PJREQ', password=None):
        n = NetProjector(Projector(), want)
        self.addCleanup(n.sock.close)
        w = jvcnet.NetWire('127.0.0.1', jvc_login.Login(password), n.port)
        self.addCleanup(w.close)
        return n, w

    def test_commands(self):
        n, w = self.wire()
        sent = []
        self.assertEqual(w.command(b'?', b'PW'), b'1')
        self.assertEqual(w.command(b'!', b'PMDI0', on_sent=lambda: sent.append(1)), b'')
        self.assertEqual(w.command(b'!', b'PMLA' + jvclight.numeric(-7)), b'')
        self.assertEqual((n.pj.modes['0C'], sent), (['0', -7], [1]))
        self.assertIsNone(w.command(b'?', b'PMCV', 0.1), 'not known to it: no answer')
        self.assertEqual(w.command(b'?', b'PW'), b'1', 'and the next is answered')

    def test_password_plain_then_hashed(self):
        n, w = self.wire(HASHED, '12345678')
        self.assertEqual(n.logins, [b'PJREQ_12345678', HASHED])
        with self.assertRaises(jvc_login.LoginError):
            self.wire(HASHED, 'wrong')
        with self.assertRaises(jvc_login.LoginError):
            self.wire(HASHED)

    def test_connected_again_after_the_projector_closed(self):
        n, w = self.wire()
        n.conn.shutdown(socket.SHUT_RDWR)
        time.sleep(0.1)
        self.assertEqual(w.command(b'?', b'PW'), b'1')
        self.assertEqual(len(n.logins), 2)

    def test_found_by_mac(self):
        arp = ('IP address HW type Flags HW address Mask Device\n'
               '192.0.2.40 0x1 0x2 E0:DA:DC:01:02:03 * eth0\n192.0.2.7 0x1 0x2 00:80:88:01:02:03 * eth0\n'
               '192.0.2.9 0x1 0x2 00:11:22:01:02:03 * eth0\n198.51.100.4 0x1 0x2 e0:da:dc:01:02:03 * eth1\n')
        self.assertEqual(jvcnet.jvcs_in(arp, '192.0.2.'), [('192.0.2.7', '00:80:88:01:02:03'), ('192.0.2.40', 'e0:da:dc:01:02:03')])


class NetControllerTest(unittest.TestCase):
    def rig(self, network='192.0.2.5', found=(), refuse=None, **config):
        r = Rig(self, ports=(), network=network, **config)
        r.tried, r.wires = [], []

        def wire(host, login):
            r.tried.append(host)
            if refuse:
                raise refuse
            r.wires.append(FakeWire(r.pj, host, r.now, 0))
            return r.wires[-1]
        r.sl.net_wire, r.sl.discover = wire, lambda: list(found)
        return r

    def test_off_by_default(self):
        r = self.rig(network='off')
        r.play(20, 0.5)
        self.assertEqual((r.tried, r.sl.state, r.pj.log), ([], 'none', []))

    def test_connected_only_while_the_light_is_wanted(self):
        r = self.rig()
        r.mode = 'off'
        r.steps(20)
        self.assertEqual((r.tried, r.sl.state), ([], 'ready'))
        r.mode = 'on'
        r.play(4, 0.5)
        self.assertEqual(r.tried, [], 'another controller is given a chance first')
        r.play(6, 0.5)
        self.assertEqual((r.tried, r.pj.modes['0C'], r.sl.state), (['192.0.2.5'], ['0', -10], 'driving'))
        c = r.light.view('on')['controller']
        self.assertEqual((c['kind'], c['port']), ('network', '192.0.2.5'))
        r.mode = 'off'
        r.steps(40)
        self.assertEqual((r.pj.modes['0C'], r.sl.active(), r.wires[-1].closed), (['1', -3], False, True), 'given back, and let go of')

    def test_a_projector_in_standby_is_left_alone(self):
        """Turned off while the box held its light: the setting is owed, and
        a JVC's one connection is not taken every few seconds for it."""
        r = self.rig()
        r.play(12, 0.5)
        self.assertEqual(r.sl.state, 'driving')
        r.sl.TAKE_AFTER_S = 10.0
        r.pj.power, r.mode, n = b'0', 'off', len(r.tried)
        r.steps(2000, 0.3)                       # ten minutes
        self.assertEqual(r.kept()['saved'], {'0C': ['1', -3]}, 'still owed')
        self.assertLessEqual(len(r.tried) - n, 4, 'after 1, 2, 4, 8 minutes')
        r.steps(24000, 0.3)                      # two hours more
        self.assertLessEqual(len(r.tried) - n, 9, 'then every hour')
        r.pj.power = b'1'
        r.steps(12100, 0.3)
        self.assertEqual((r.pj.modes['0C'], r.kept().get('saved')), (['1', -3], {}), 'on again: put back')
        n = len(r.tried)
        r.steps(2000, 0.3)
        self.assertEqual(len(r.tried), n, 'nothing owed: not asked at all')

    def test_not_beside_another_controller(self):
        r = self.rig()
        for _ in range(20):
            r.light.other_at = r.now[0]
            r.play(1, 0.5)
        self.assertEqual((r.tried, r.sl.note), ([], 'another controller drives the light'))
        r.play(20, 0.5)
        self.assertEqual(r.sl.state, 'driving', 'it stopped reporting')

    def test_found_on_the_lan(self):
        r = self.rig(network='auto', found=[('192.0.2.9', 'e0:da:dc:00:00:09')])
        r.play(10, 0.5)
        self.assertEqual((r.tried, r.sl.state), (['192.0.2.9'], 'driving'))
        r = self.rig(network='auto')
        r.play(10, 0.5)
        self.assertIn('no JVC', r.sl.note)

    def test_found_again_at_a_new_address(self):
        r = self.rig(network='auto')
        at = ['192.0.2.9']
        wire = r.sl.net_wire

        def here(host, login):
            if host != at[0]:
                r.tried.append(host)
                raise ConnectionRefusedError(111, 'refused')
            return wire(host, login)
        r.sl.net_wire, r.sl.discover = here, lambda: [(at[0], 'e0:da:dc:00:00:09')]
        r.play(10, 0.5)
        self.assertEqual((r.sl.port, r.sl.state), ('192.0.2.9', 'driving'))
        r.mode = 'off'
        r.steps(40)
        r.now[0] += 3600
        at[0] = '192.0.2.77'                                   # a new lease between two films
        r.mode = 'on'
        r.play(20, 0.5)
        self.assertEqual((r.sl.port, r.sl.state), ('192.0.2.77', 'driving'))
        r.sl.jvc.wire.closed = True                            # and in the middle of one
        at[0] = '192.0.2.78'
        t = r.now[0]
        while r.sl.port != '192.0.2.78' and r.now[0] < t + 200:
            r.play(1, 0.5)
        self.assertLess(r.now[0] - t, 70)
        self.assertEqual(r.sl.state, 'driving')

    def look(self, r, **body):
        out = []
        t = threading.Thread(target=lambda: out.append(r.sl.look_for(body, 5)))
        t.start()
        while t.is_alive():
            r.sl.step()
            time.sleep(0.01)
        return out[0]['found']

    def test_the_one_chosen_of_two(self):
        r = self.rig(network='off', found=[('192.0.2.7', '00:80:88:00:00:07'), ('192.0.2.9', 'e0:da:dc:00:00:09')])
        found = self.look(r)
        self.assertEqual([(x['address'], x['model'], x['class'], x['power'], x['error']) for x in found],
                         [(ip, 'ILAFPJ -- XHP3', 'iris', True, None) for ip in ('192.0.2.7', '192.0.2.9')])
        self.assertTrue(all(w.closed for w in r.wires), 'none held')
        r.sl.configure({'network': 'auto', 'mac': found[1]['mac']})
        self.assertEqual(r.sl.view()['preset']['config']['fast_limit'], -11)
        r.play(10, 0.5)
        self.assertEqual((r.sl.port, r.sl.state), ('192.0.2.9', 'driving'), 'not the first that answers')
        r.mode = 'off'
        r.steps(40)
        r.sl.discover = lambda: [('192.0.2.7', '00:80:88:00:00:07')]
        r.sl.found = None
        r.now[0] += 100
        r.mode = 'on'
        r.play(10, 0.5)
        self.assertEqual((r.sl.active(), r.sl.note), (False, 'the projector chosen is not on the network'), 'and never the other')

    def test_look_at_one_address_that_does_not_answer(self):
        r = self.rig(network='off', refuse=ConnectionRefusedError(111, 'refused'))
        self.assertIn('busy', self.look(r, address='192.0.2.5')[0]['error'])
        with self.assertRaises(ValueError):
            r.sl.look_for({'address': 'a b'}, 1)

    def test_presets_are_ones_it_takes(self):
        for model, q in jvclight.PRESETS.items():
            self.assertEqual(jvclight.check_config(q['config'])['table'], q['config']['table'], model)
            for k, v in q['settings'].items():
                self.assertEqual(vpapi.check_value(vpapi.PROC_BY_KEY[k], v), v)

    def test_password_refused(self):
        r = self.rig(refuse=jvc_login.LoginError('not accepted'), password='secret12')
        r.play(50, 0.5)
        self.assertEqual(len(r.tried), 1, 'not tried over and over')
        v = r.sl.view()
        self.assertIn('not accepted', v['note'])
        self.assertNotIn('secret12', json.dumps(v))
        self.assertTrue(v['has_password'])
        r.sl.configure({'password': 'another1'})
        r.play(10, 0.5)
        self.assertEqual(len(r.tried), 2, 'a new one at once')

    def test_owed_is_paid_without_the_light_wanted(self):
        r = self.rig()
        r.play(10, 0.5)
        fresh, wire = r.make(), r.sl.net_wire                  # the box restarted with the light down
        fresh.net_wire, r.sl = wire, fresh
        r.mode = 'off'
        r.steps(20)
        self.assertEqual((r.pj.modes['0C'], r.sl.active(), r.kept()['saved']), (['1', -3], False, {}))

    def test_projector_off_and_no_table(self):
        r = self.rig()
        r.pj.power = b'0'
        r.play(12, 0.5)
        self.assertEqual((r.sl.state, r.sl.active()), ('standby', False), 'its connection is not held while it is off')
        r = self.rig()
        r.sl.cfg.pop('table')
        r.play(8, 0.5)
        self.assertEqual((r.sl.active(), r.pj.modes['0C']), (False, ['1', -3]))
        self.assertIn('no light table', r.sl.note)

    def test_turned_off_while_it_drives(self):
        r = self.rig()
        r.play(10, 0.5)
        n = len(r.said)
        r.sl.configure({'network': 'off'})
        r.play(5, 0.5)
        self.assertEqual((r.pj.modes['0C'], r.sl.active(), r.sl.state), (['1', -3], False, 'none'))
        self.assertEqual(len([x for x in r.said[n:] if 'given back' in x or 'taken' in x]), 1, 'once')

    def test_refused_configuration(self):
        for bad in ({'network': 5}, {'network': 'a b'}, {'network': ''}, {'password': 'x' * 65}, {'password': 7}):
            with self.assertRaises(ValueError):
                jvclight.check_config(bad)


if __name__ == '__main__':
    unittest.main()
