#!/usr/bin/env python3
"""Tests for avrdelay.py: the picture's delay told to the AVR, by EDID and by CEC.

  python3 tests/test_avrdelay.py
"""
import contextlib
import io
import os
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'src', 'vpapi'))
sys.path.insert(0, HERE)
import avrdelay as A  # noqa: E402
import edid as E  # noqa: E402
import edidedit as X  # noqa: E402
import tvpower  # noqa: E402
import vpapi  # noqa: E402
from test_edid import BUILTIN, SAMSUNG, TV21  # noqa: E402


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


class FiguresTest(unittest.TestCase):
    def test_encoding(self):
        for ms, n in ((0, 1), (4, 3), (271, 137), (500, 251), (900, 251), (-5, 1)):
            self.assertEqual(A.encode_ms(ms), n, ms)
        self.assertEqual([A.decode_ms(n) for n in (0, 1, 137, 251, 252, 255, None)],
                         [None, 0, 272, 500, None, None, None])

    def test_a_change_is_taken_once_it_holds(self):
        c = Clock()
        d = A.EdidDelay(c)
        self.assertEqual(d.follow(271), 271, 'the first at once')
        self.assertEqual(d.follow(260), 271, 'too small to be worth a black picture')
        self.assertEqual(d.follow(192), 271)
        c.t += 2
        self.assertEqual(d.follow(271), 271, 'back before it held')
        c.t += 2
        self.assertEqual(d.follow(192), 271, 'counted from its return')
        c.t += 3
        self.assertEqual(d.follow(192), 192)

    def test_a_source_that_flaps_is_not_chased(self):
        c = Clock()
        d = A.EdidDelay(c)
        d.follow(271)
        seen = []
        for i in range(8):
            for _ in range(2):
                got = d.follow(192 if i % 2 == 0 else 271)
                c.t += 3
            seen.append(got)
        self.assertEqual(sum(a != b for a, b in zip([271] + seen, seen)), 3)
        c.t += 60
        want = 192 if d.ms == 271 else 271
        d.follow(want)
        c.t += 3
        self.assertEqual(d.follow(want), want, 'after the minute')


class EdidLatencyTest(unittest.TestCase):
    def test_written_and_read_back(self):
        for name, raw in (('built-in', BUILTIN), ('SAMSUNG', SAMSUNG), ('TV21', TV21)):
            new = X.set_video_latency(raw, 272)
            E.validate(new)
            self.assertEqual(X.video_latency_ms(new), 272, name)
            self.assertEqual(E.summary(new)['modes'], E.summary(raw)['modes'], name)
            self.assertEqual(E.summary(new)['hdr'], E.summary(raw)['hdr'], name)
            h = X._hdmi_vsdb(X.parse(X.to_json(new)))
            self.assertEqual((h['latency_present'], h['i_latency_present']), (True, False), name)
            self.assertIsNotNone(A.decode_ms(h['audio_latency']), name)
            self.assertEqual(X.set_video_latency(new, 272), new, 'the same again: nothing changes')

    def test_no_hdmi_block(self):
        obj = X.parse(X.to_json(SAMSUNG))
        for ext in X.cta_exts(obj):
            ext['data_blocks'] = [b for b in ext['data_blocks'] if b.get('kind') != 'hdmi']
            ext['padding'] = ''
        with self.assertRaisesRegex(X.EditError, 'no HDMI block'):
            X.set_video_latency(X.normalize(obj)[0], 100)


class InputEdidDelayTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name
        self.builtin = os.path.join(self.dir, 'builtin.bin')
        with open(self.builtin, 'wb') as f:
            f.write(BUILTIN)
        self.display, self.loads, self.clock = SAMSUNG, [], Clock()
        self.start()

    def start(self):
        self.store = vpapi.Store(os.path.join(self.dir, 'settings.json'), os.path.join(self.dir, 'run'),
                                 kernel_params=os.path.join(self.dir, 'params'))
        self.x = vpapi.InputEdid(self.store, self.dir, self.builtin, read_display=lambda: self.display,
                                 loader=self.loads.append)
        self.x.delay.clock = self.clock
        self.store.mono = self.clock
        self.store.on_change = self.x.refresh
        self.own = X.video_latency_ms(SAMSUNG)

    def set(self, **k):
        self.store.change(lambda d: d['processor'].update(k))

    def told(self):
        return X.video_latency_ms(self.loads[-1])

    def test_off_and_with_the_sound_through_the_box(self):
        self.x.refresh()
        plain = self.loads[-1]
        self.set(avr_delay='edid')
        self.assertEqual(self.loads, [plain], 'Audio on: the box holds the sound itself')
        self.set(audio='off')
        self.assertEqual(self.told(), self.own + 272, '4 frames and the box\'s 2.5 at 24 fps: 271, in steps of 2')
        self.assertEqual(self.x.delay_view, {'state': 'active', 'ms': self.own + 271})
        self.set(avr_delay='off')
        self.assertEqual(self.loads[-1], plain)
        self.assertIsNone(self.x.delay_view)

    def test_the_displays_own_latency_is_added(self):
        self.display = X.set_video_latency(SAMSUNG, 40)
        self.x.refresh()
        self.set(audio='off', avr_delay='edid')
        self.assertEqual(self.x.delay_view['ms'], 311)

    def test_fixed_does_not_follow_the_rate(self):
        self.set(audio='off', avr_delay='edid')
        n = len(self.loads)
        for rate in (59.94, 23.976, 50):
            self.store.follow_rate(rate)
            for _ in range(3):
                self.x.refresh()
                self.clock.t += 5
        self.assertEqual(len(self.loads), n)
        self.set(lookahead_ms=50)
        self.assertEqual(len(self.loads), n + 1, 'a setting: at once')

    def test_follow_the_rate(self):
        self.store.follow_rate(23.976)
        self.store.follow_present(True)
        self.clock.t += vpapi.INPUT_STEADY_S
        self.set(audio='off', avr_delay='edid', avr_delay_rate='follow')
        n, film = len(self.loads), self.told()
        self.store.follow_rate(24.0)
        self.x.refresh()
        self.store.follow_rate(59.94)
        self.x.refresh()
        self.assertEqual(len(self.loads), n, 'not yet')
        self.clock.t += 3
        self.x.refresh()
        self.assertEqual(len(self.loads), n + 1)
        self.assertLess(self.told(), film - 60)

    def test_the_input_going_away_for_the_announcement_asks_for_no_other(self):
        """A 60 Hz SDR input with Auto Low Latency: nothing held, a small
        figure. Announcing the input takes it away, and it is SDR again only
        after SDR_READINGS: the figure worked out meanwhile is the held one.
        Taken, it announced the input again, for ever."""
        sdr60 = {'present': True, 'eotf': 'SDR', 'rate': 59.94, 'colorimetry': 'bt709', 'three_d': False,
                 'frame_packed': False, 'dolby_vision': False, 'hdr10plus': False}
        gone = {'present': False}

        def second(sig):
            self.store.follow_rate(sig.get('rate'))
            self.store.follow_sdr(sig)
            self.store.follow_present(bool(sig.get('present')))
            self.x.refresh()
            self.clock.t += 1
        self.set(audio='off', avr_delay='edid', avr_delay_rate='follow', sdr_low_latency='60hz')
        for _ in range(12):
            second(sdr60)
        self.assertTrue(self.store.sdr_low_latency(), '(the input is one Auto Low Latency takes)')
        n, small = len(self.loads), self.told()
        self.assertLess(small, self.own + 30, 'nothing held')
        for _ in range(8):                      # the announcement: no input
            second(gone)
        for _ in range(20):                     # back, and SDR again after a few readings
            second(sdr60)
        self.assertEqual((len(self.loads), self.told()), (n, small), 'the same figure: not announced again')
        self.store.follow_rate(23.976)          # a film: a real change is still followed
        film = {'present': True, 'eotf': 'PQ', 'rate': 23.976}
        for _ in range(12):
            second(film)
        self.assertEqual(len(self.loads), n + 1)
        self.assertGreater(self.told(), small + 200)

    def test_a_restart_does_not_announce_the_input(self):
        self.store.follow_rate(59.94)
        self.set(audio='off', avr_delay='edid', avr_delay_rate='follow')
        n = len(self.loads)
        self.start()
        self.assertEqual(self.store.avr_delay(), 'edid')
        self.x.refresh()
        self.store.follow_rate(59.94)
        self.x.refresh()
        self.assertEqual(len(self.loads), n)

    def test_strict_and_no_room(self):
        self.set(audio='off', avr_delay='edid', edid_mode='follow_strict')
        self.assertEqual(self.loads[-1], SAMSUNG)
        self.assertEqual(self.x.delay_view['state'], 'strict')
        self.assertIn('strict', self.x.state['note'])

    def test_longer_than_hdmi_can_say(self):
        self.set(audio='off', avr_delay='edid', lookahead_unit='frames', lookahead=24)
        self.assertEqual(self.told(), 500)


class Wire:
    """A CEC adapter: `tv` answers on address 0."""
    def __init__(self, tv=False):
        self.tv, self.sent, self.inbox, self.closed, self.claimed = tv, [], [], False, None

    def __call__(self):
        self.closed = False
        return self

    def send(self, f):
        self.sent.append(bytes(f))
        return self.tv or len(f) > 1

    def claim(self, a):
        self.claimed = a

    def read(self, timeout):
        return self.inbox.pop(0) if self.inbox else None

    def close(self):
        self.closed, self.claimed = True, None


class CecTest(unittest.TestCase):
    def setUp(self):
        self.on, self.ms, self.shown, self.wire, self.clock = True, 271, b'x', Wire(), Clock()
        self.c = A.CecDelay(lambda: self.on, lambda: self.ms, lambda: self.shown, self.wire, self.clock)
        out = contextlib.redirect_stdout(io.StringIO())
        out.__enter__()
        self.addCleanup(out.__exit__, None, None, None)

    def ask(self, *frame):
        self.wire.sent.clear()
        self.wire.inbox.append(bytes(frame))
        self.c.step()
        return self.wire.sent

    def test_claims_the_tvs_address_and_says_the_delay(self):
        self.c.step()
        self.assertEqual(self.wire.sent, [b'\xf0', b'\x0f\x84\0\0\0', b'\x0f\xa8\0\0\x89\0'])
        self.assertEqual(self.wire.claimed, 0)
        self.assertEqual(self.c.view(), {'state': 'active', 'ms': 271, 'requests': 0, 'last_request': None})

    def test_answers_an_avr(self):
        self.c.step()
        self.assertEqual(self.ask(0x5F, 0xA7, 0, 0), [b'\x0f\xa8\0\0\x89\0'])
        v = self.c.view()
        self.assertEqual((v['requests'], v['last_request']['from'], v['last_request']['ms']), (1, 5, 271))
        self.assertEqual(self.ask(0x5F, 0xA7, 0x10, 0), [], 'another device\'s')
        self.assertEqual(self.ask(0x50, 0x83), [b'\x0f\x84\0\0\0'])
        self.assertEqual(self.ask(0x50, 0x46), [b'\x05\x47SymphonyVP'])
        self.assertEqual(self.ask(0x50, 0x8F), [b'\x05\x90\0'])
        self.assertEqual(self.ask(0x50, 0x9F), [b'\x05\x9e\x06'])
        self.assertEqual(self.ask(0x50, 0xA5), [b'\x0f\xa6\x06\x80\0\0'])
        self.assertEqual(self.ask(0x50, 0xC0), [b'\x05\0\xc0\0'], 'no ARC')
        for quiet in ((0x50,), (0x50, 0x36), (0x40, 0x04), (0x50, 0, 0xA8, 0), (0x4F, 0x82, 0x10, 0), (0x5F, 0x36)):
            self.assertEqual(self.ask(*quiet), [], quiet)

    def test_a_change_is_said_once_it_holds(self):
        self.c.step()
        self.wire.sent.clear()
        self.ms = 273
        self.c.step()
        self.clock.t += 5
        self.c.step()
        self.assertEqual(self.wire.sent, [], 'too small')
        self.ms = 192
        self.c.step()
        self.assertEqual(self.wire.sent, [])
        self.clock.t += 1
        self.c.step()
        self.assertEqual(self.wire.sent, [b'\x0f\xa8\0\0\x61\0'])

    def test_past_the_longest_it_is_said_once(self):
        self.ms = 1100
        self.c.step()
        self.wire.sent.clear()
        for _ in range(4):
            self.c.step()
            self.clock.t += 2
        self.assertEqual(self.wire.sent, [])
        self.assertEqual(self.c.view()['ms'], 500)

    def test_a_tv_keeps_its_address(self):
        self.wire.tv = True
        self.c.step()
        self.assertEqual((self.c.state, self.wire.sent, self.wire.closed), ('tv_present', [b'\xf0'], True))
        self.c.step()
        self.assertEqual(len(self.wire.sent), 1, 'not asked again at once')
        self.wire.tv = False
        self.clock.t += 61
        self.c.step()
        self.assertEqual(self.c.state, 'active')
        self.ask(0x0F, 0x84, 0, 0, 0)
        self.assertEqual((self.c.state, self.wire.closed), ('tv_present', True), 'a TV that came on later')

    def test_another_display_is_given_the_chance(self):
        self.c.step()
        self.shown = b'y'
        self.c.step()
        self.assertEqual((self.c.state, self.wire.closed), ('waiting', True))
        self.c.step()
        self.assertTrue(self.wire.closed)
        self.clock.t += 11
        self.c.step()
        self.assertEqual(self.c.state, 'active')

    def test_off_and_no_adapter(self):
        self.c.step()
        self.on = False
        self.c.step()
        self.assertEqual((self.c.state, self.wire.closed), ('off', True))

        def none():
            raise OSError('no adapter')
        self.on, self.c.opener = True, none
        self.c.step()
        self.assertEqual((self.c.state, self.c.view()['error']), ('no_cec', 'no adapter'))

    def test_the_tv_commands_get_the_adapter(self):
        threading.Thread(target=self.c.run, daemon=True).start()
        for _ in range(200):
            if self.c.state == 'active':
                break
            threading.Event().wait(0.01)
        seen = []
        tv = tvpower.TvPower(lambda cmd: seen.append(self.wire.closed) or '', self.c.released)
        tv.view()
        self.assertEqual(seen, [True])
        for _ in range(200):
            if not self.wire.closed:
                break
            threading.Event().wait(0.01)
        self.assertFalse(self.wire.closed, 'taken again after')
        self.on = False


if __name__ == '__main__':
    unittest.main()
