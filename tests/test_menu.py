#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for controller menus: vpapi's pages, leases, the pending rule and
the event stream (/api/menu*, /api/events), vposd's drawing of a
controller page and what it does with keys, and the two together over the
menu socket.

The rendering test draws a controller page in English, Russian, Spanish,
Chinese and Japanese to PNG files (kept, for a look) and checks that every
character of the page is in the font the page is drawn in. It needs the
fonts: Noto Sans CJK SC and JP Regular and a Latin font (DejaVuSans.ttf or
LiberationSans-Regular.ttf), in $SYMPHONYVP_FONTS or ~/symphonyvp-build/fonts;
it is skipped without them. The PNGs go to $SYMPHONYVP_TEST_OUT, else
<tmp>/symphonyvp-tests.

  python3 tests/test_menu.py
"""
import json
import os
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'src', 'vpapi'))
import fonts  # noqa: E402
import vpapi  # noqa: E402

try:
    import vposd  # noqa: E402  (needs Pillow)
except ImportError:
    vposd = None

FONT_DIR = os.environ.get('SYMPHONYVP_FONTS', '').split(':')[0] or \
    os.path.expanduser('~/symphonyvp-build/fonts')


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


def choice(rid='hdr', value='auto', **kw):
    return dict({'id': rid, 'type': 'choice', 'label': 'HDR output', 'value': value,
                 'options': [{'value': 'auto', 'label': 'Auto'}, {'value': 'hdr10', 'label': 'HDR10'},
                             {'value': 'sdr', 'label': 'SDR'}]}, **kw)


def page(rows=None, **kw):
    return dict({'title': 'CoreELEC', 'rows': rows if rows is not None else [choice()]}, **kw)


class MenusTest(unittest.TestCase):
    """vpapi's side, with its own clock."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.run = os.path.join(self.tmp.name, 'run')
        self.clock = Clock()
        self.m = vpapi.Menus(self.run, clock=self.clock, font_dirs=[])

    def tearDown(self):
        self.tmp.cleanup()

    def file(self):
        with open(os.path.join(self.run, 'menu_pages.json')) as f:
            return json.load(f)

    def row(self, owner='symphony', name='root', rid='hdr'):
        return next(r for r in self.file()['owners'][owner][name]['rows'] if r['id'] == rid)

    def change(self, value, owner='symphony', name='root', rid='hdr'):
        return self.m.report({'type': 'change', 'owner': owner, 'page': name, 'row': rid, 'value': value})['seq']

    def test_pages_and_view(self):
        v = self.m.view()
        self.assertEqual((v['open'], v['owner'], v['page'], v['owners'], v['seq']), (False, None, None, {}, 0))
        self.assertEqual(len(v['boot_id']), 32)
        self.assertEqual(v['langs'][:3], ['en', 'ru', 'es'])
        self.assertNotIn('zh', v['langs'], 'no CJK font found: not offered')
        self.m.put_page('symphony', 'root', page(root=True, lang='en'))
        v = self.m.put_page('symphony', 'audio', page(title='Audio'))
        self.assertEqual(v['owners'], {'symphony': ['root', 'audio']})
        p = self.file()['owners']['symphony']['root']
        self.assertEqual((p['title'], p['root'], p['lang'], p['pending_s'], p['ack']), ('CoreELEC', True, 'en', 5, 0))
        self.assertEqual(self.file()['boot_id'], v['boot_id'])
        self.m.put_page('symphony', 'root', page(title='Oppo'))           # replaced
        self.assertEqual(self.file()['owners']['symphony']['root']['title'], 'Oppo')
        self.assertFalse(self.file()['owners']['symphony']['root']['root'])

    def test_boot_id_is_new_each_start(self):
        self.assertNotEqual(self.m.boot_id, vpapi.Menus(self.run, font_dirs=[]).boot_id)

    def test_langs_follow_the_fonts(self):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, 'NotoSansJP-Regular.otf'), 'w').close()
            langs = vpapi.Menus(self.run, font_dirs=[d]).view()['langs']
        self.assertIn('ja', langs)
        self.assertNotIn('zh', langs)

    def test_refused(self):
        bad = [page(rows=[{'id': 'x', 'type': 'slider', 'label': 'x'}]),
               page(rows=[{'id': 'x', 'type': 'choice', 'label': 'x', 'value': 1, 'options': []}]),
               page(rows=[{'id': 'x', 'type': 'number', 'label': 'x', 'value': 1, 'min': 5, 'max': 1}]),
               page(rows=[{'id': 'x', 'type': 'door', 'label': 'x', 'page': 'a/b'}]),
               page(rows=[choice(), choice()]),
               page(pending_s=0), page(pending_s=61), page(ack=True), page(ack=-1), page(lang='zh CN'),
               page(root='yes'), page(message='x' * 201), page(title=''), 'rows']
        for b in bad:
            with self.assertRaises(ValueError, msg=repr(b)[:80]):
                self.m.put_page('symphony', 'root', b)
        for owner, name in (('bad owner', 'root'), ('symphony', 'a b')):
            with self.assertRaises(ValueError):
                self.m.put_page(owner, name, page())
        with self.assertRaises(ValueError):
            self.m.lease('symphony', {'lease_s': 4})
        self.assertEqual(self.m.view()['owners'], {}, 'nothing kept')

    def test_unknown_fields_are_left_out(self):
        self.m.put_page('symphony', 'root', page(rows=[choice(close_page=True)], extra=1))
        self.assertNotIn('close_page', self.row())
        self.assertNotIn('extra', self.file()['owners']['symphony']['root'])

    def test_lease_ends_and_takes_the_pages(self):
        self.m.put_page('symphony', 'root', page())
        self.m.put_page('homeassistant', 'lights', page())
        self.assertEqual(self.m.lease('homeassistant', {'lease_s': 300})['lease_s'], 300)
        self.clock.t += 59
        self.m.put_page('symphony', 'audio', page())                   # renews symphony's lease
        self.clock.t += 59
        self.assertEqual(set(self.m.view()['owners']), {'symphony', 'homeassistant'}, '59 s after the PUT')
        self.m.lease('symphony', {})                                    # renews, keeps its length
        self.clock.t += 61
        self.m.expire()
        self.assertEqual(set(self.m.view()['owners']), {'homeassistant'})
        self.assertEqual(self.file()['removed'], {'symphony/root': 'lease', 'symphony/audio': 'lease'})
        self.clock.t += 200
        self.m.expire()
        self.assertEqual(self.m.view()['owners'], {})
        self.assertEqual(self.file()['removed'], {'homeassistant/lights': 'lease'},
                         'why a page went is kept a while, for vposd')

    def test_delete(self):
        self.m.put_page('symphony', 'root', page())
        self.m.put_page('symphony', 'audio', page())
        self.assertEqual(self.m.delete('symphony', 'audio')['owners'], {'symphony': ['root']})
        self.assertEqual(self.file()['removed'], {'symphony/audio': 'api'})
        with self.assertRaises(KeyError):
            self.m.delete('symphony', 'audio')
        self.assertEqual(self.m.delete('symphony')['owners'], {})
        with self.assertRaises(KeyError):
            self.m.delete('symphony')
        self.m.put_page('symphony', 'audio', page())
        self.assertNotIn('symphony/audio', self.file()['removed'], 'published again')

    def test_pending_and_ack_order(self):
        self.m.put_page('symphony', 'root', page(pending_s=10))
        s1 = self.change('hdr10')
        p = self.row()['pending']
        self.assertEqual((p['value'], p['seq']), ('hdr10', s1))
        self.assertAlmostEqual(p['until'], self.clock.t + 10)
        s2 = self.change('sdr')                                          # a second step, before an answer
        self.assertGreater(s2, s1)
        self.m.put_page('symphony', 'root', page(rows=[choice(value='hdr10')], ack=s1, pending_s=10))
        self.assertEqual(self.row()['value'], 'hdr10', "the owner's value is kept")
        self.assertEqual(self.row()['pending']['value'], 'sdr', 'an old ack leaves the newer pending value alone')
        self.m.put_page('symphony', 'root', page(rows=[choice(value='sdr')], ack=s2, pending_s=10))
        self.assertNotIn('pending', self.row(), 'the newest ack is the truth')
        self.assertEqual(self.row()['value'], 'sdr')

    def test_put_without_ack_keeps_pending(self):
        self.m.put_page('symphony', 'root', page())
        self.change('hdr10')
        self.m.put_page('symphony', 'root', page(message='busy'))
        self.assertEqual(self.row()['pending']['value'], 'hdr10')
        self.assertEqual(self.file()['owners']['symphony']['root']['message'], 'busy')

    def test_pending_revert(self):
        self.m.put_page('symphony', 'root', page(pending_s=2))
        self.change('hdr10')
        r = self.row()
        if vposd:
            self.assertEqual(vposd.row_state(r, self.clock.t + 1.9), ('hdr10', True, None))
            self.assertEqual(vposd.row_state(r, self.clock.t + 2.1), ('auto', False, vposd.NOT_APPLIED),
                             "back to the owner's value, Not applied")
        self.clock.t += 5
        s = self.m.view()['seq']
        self.m.put_page('symphony', 'root', page(rows=[choice(value='hdr10')], ack=s))
        self.assertNotIn('pending', self.row(), 'a late answer clears it')

    def test_change_checked(self):
        rows = [choice(), choice('locked', enabled=False),
                {'id': 'vol', 'type': 'number', 'label': 'Level', 'value': 5, 'min': 0, 'max': 10},
                {'id': 'info', 'type': 'info', 'label': 'Version', 'value': '21.2'}]
        self.m.put_page('symphony', 'root', page(rows=rows))
        for rid, value in (('hdr', 'dv'), ('locked', 'sdr'), ('vol', 11), ('vol', True), ('info', 'x')):
            with self.assertRaises(ValueError, msg=rid):
                self.change(value, rid=rid)
        with self.assertRaises(KeyError):
            self.change('sdr', rid='nope')
        with self.assertRaises(KeyError):
            self.change('sdr', name='nope')
        self.assertEqual(self.m.view()['seq'], 0, 'no event for a refused change')
        self.change(10, rid='vol')

    def test_events(self):
        self.m.put_page('symphony', 'root', page(rows=[choice(), {'id': 'more', 'type': 'door', 'label': 'More',
                                                                  'page': 'more'},
                                                       {'id': 'go', 'type': 'action', 'label': 'Go'}]))
        boot = self.m.boot_id
        self.m.report({'type': 'opened', 'owner': 'symphony', 'page': 'root'})
        self.assertEqual(self.m.view()['owner'], 'symphony')
        self.m.report({'type': 'showing', 'owner': None, 'page': None})        # no event: state only
        self.change('sdr')
        self.m.report({'type': 'door', 'owner': 'symphony', 'page': 'root', 'row': 'more'})
        self.m.report({'type': 'action', 'owner': 'symphony', 'page': 'root', 'row': 'go'})
        self.m.report({'type': 'closed', 'reason': 'timeout'})
        self.m.report({'type': 'key', 'key': 'playpause', 'source': 'bluetooth'})
        e = self.m.events_since(0, boot)
        self.assertEqual([x['type'] for x in e['events']],
                         ['menu_opened', 'change', 'door', 'action', 'menu_closed', 'key'])
        self.assertEqual([x['seq'] for x in e['events']], [1, 2, 3, 4, 5, 6])
        ev = {x['type']: x for x in e['events']}
        self.assertEqual({k: ev['door'][k] for k in ('owner', 'page', 'row', 'target')},
                         {'owner': 'symphony', 'page': 'root', 'row': 'more', 'target': 'more'})
        self.assertEqual((ev['change']['row'], ev['change']['value']), ('hdr', 'sdr'))
        self.assertEqual(ev['menu_closed']['reason'], 'timeout')
        self.assertEqual((ev['key']['key'], ev['key']['source']), ('playpause', 'bluetooth'))
        self.assertEqual([x['seq'] for x in self.m.events_since(4, boot)['events']], [5, 6], 'since')
        self.assertEqual(self.m.view()['seq'], 6, 'GET /api/menu: the newest seq')
        t = time.monotonic()
        stale = self.m.events_since(0, 'another-boot', timeout=5)
        self.assertLess(time.monotonic() - t, 1, 'a stale boot_id answers at once')
        self.assertEqual((stale['boot_id'], stale['seq'], stale['events']), (boot, 6, []))
        t = time.monotonic()
        self.assertEqual(self.m.events_since(6, boot, timeout=0.3)['events'], [])
        self.assertGreater(time.monotonic() - t, 0.25, 'waits for the timeout')

    def test_a_visible_event_each_time_the_seen_part_of_the_frame_changes(self):
        self.m.follow_visible({'x': 0.0, 'y': 0.1296, 'width': 1.0, 'height': 0.7407})
        self.m.follow_visible(None)
        evs = self.m.events_since(0)['events']
        self.assertEqual([e['type'] for e in evs], ['visible', 'visible'])
        self.assertEqual({k: evs[0][k] for k in ('x', 'y', 'width', 'height')},
                         {'x': 0.0, 'y': 0.1296, 'width': 1.0, 'height': 0.7407})
        self.assertEqual([evs[1][k] for k in ('x', 'y', 'width', 'height')], [None] * 4)

    def test_vposd_restart_closes_only_what_was_open(self):
        self.m.report({'type': 'closed', 'reason': 'restart'})
        self.assertEqual(self.m.events_since(0)['events'], [], 'nothing was open: no event')
        self.m.report({'type': 'opened', 'owner': None, 'page': None})
        self.m.report({'type': 'closed', 'reason': 'restart'})
        e = self.m.events_since(0)['events']
        self.assertEqual([(x['type'], x.get('reason')) for x in e], [('menu_opened', None), ('menu_closed', 'restart')])
        self.assertFalse(self.m.view()['open'])

    def test_a_silent_menu_answers_503_in_time(self):
        """vposd accepts the connection but does not answer: vpapi gives up
        before a controller's 6 s HTTP timeout, with 503 (not 409, not used)."""
        lsn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        lsn.bind(self.m.sock_path)
        lsn.listen(4)
        srv = vpapi.Server(('127.0.0.1', 0), vpapi.Handler)
        srv.menus = self.m
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            req = urllib.request.Request(f'http://127.0.0.1:{srv.server_address[1]}/api/menu/key', method='POST',
                                         data=b'{"key": "ok"}')
            t = time.monotonic()
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(req, timeout=10)
            took = time.monotonic() - t
            self.assertEqual(cm.exception.code, 503)
            self.assertIn('not answering', json.loads(cm.exception.read())['error'])
            self.assertLess(took, 4, 'well inside 6 s')
            self.assertGreaterEqual(took, vpapi.MENU_SOCKET_TIMEOUT_S - 0.1)
            os.unlink(self.m.sock_path)
            with self.assertRaises(vpapi.MenuUnavailable):           # no vposd at all: 503 too
                self.m.key({'key': 'ok'})
        finally:
            srv.shutdown()
            srv.server_close()
            lsn.close()

    def test_long_poll_wakes_on_an_event(self):
        threading.Timer(0.2, lambda: self.m.report({'type': 'key', 'key': 'up', 'source': 'ir'})).start()
        t = time.monotonic()
        e = self.m.events_since(0, None, timeout=10)
        self.assertLess(time.monotonic() - t, 5)
        self.assertEqual([x['type'] for x in e['events']], ['key'])

    def test_the_ring_keeps_256(self):
        for _ in range(300):
            self.m.report({'type': 'key', 'key': 'up', 'source': 'ir'})
        e = self.m.events_since(0)['events']
        self.assertEqual((len(e), e[0]['seq'], e[-1]['seq']), (256, 45, 300))


@unittest.skipIf(vposd is None, 'Pillow not installed')
class DelayEventTest(unittest.TestCase):
    """The `delay` event: the picture's delay, for an AVR's lip sync."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = Clock()
        self.m = vpapi.Menus(os.path.join(self.tmp.name, 'run'), clock=self.clock, font_dirs=[])

    def tearDown(self):
        self.tmp.cleanup()

    def delays(self):
        return [e for e in self.m.events_since(0)['events'] if e['type'] == 'delay']

    def test_waits_for_the_figure_to_settle(self):
        self.m.follow_delay(1125, 1000, 24, 23.976, 'on', 0)
        self.assertEqual(self.delays(), [])
        self.assertIsNone(self.m.view()['delay'])
        self.clock.t += 1
        self.m.follow_delay(175, 50, 3, 59.94, 'on', 0)      # passing through another rate
        self.clock.t += 1.5
        self.m.follow_delay(175, 50, 3, 59.94, 'on', 0)
        self.assertEqual(self.delays(), [])          # 1.5 s at 175: not yet
        self.clock.t += 1
        self.m.follow_delay(175, 50, 3, 59.94, 'on', 0)
        ev = self.delays()
        self.assertEqual(len(ev), 1)
        self.assertEqual((ev[0]['picture_ms'], ev[0]['lookahead_ms'], ev[0]['lookahead_frames'], ev[0]['rate']),
                         (175, 50, 3, 59.94))
        self.assertEqual(self.m.view()['delay']['picture_ms'], 175)

    def test_one_event_per_change(self):
        for _ in range(5):
            self.m.follow_delay(1125, 1000, 24, 23.976, 'on', 0)
            self.clock.t += 1
        self.assertEqual(len(self.delays()), 1)
        for _ in range(4):
            self.m.follow_delay(125, 0, 0, 23.976, 'on', 0)   # a low-latency hold
            self.clock.t += 1
        self.assertEqual([e['picture_ms'] for e in self.delays()], [1125, 125])

    def test_audio_setting_and_offset(self):
        for _ in range(3):
            self.m.follow_delay(200, 150, 9, 60.0, 'on', 0)
            self.clock.t += 1
        for _ in range(3):
            self.m.follow_delay(200, 150, 9, 60.0, 'off', 0)    # the sound no longer goes through the box
            self.clock.t += 1
        for _ in range(3):
            self.m.follow_delay(200, 150, 9, 60.0, 'off', -20)
            self.clock.t += 1
        ev = self.delays()
        self.assertEqual([(e['audio'], e['audio_offset']) for e in ev], [('on', 0), ('off', 0), ('off', -20)])
        self.assertEqual(self.m.view()['delay']['audio'], 'off')
        self.assertEqual(self.m.view()['delay']['audio_offset'], -20)


@unittest.skipIf(vposd is None, 'Pillow not installed')
class OutputEventTest(unittest.TestCase):
    """The `output` event: the video output, for a display's picture mode."""

    SDR = {'mode': '2160p23hz', 'depth': 10, 'colour_format': '444', 'signal': 'SDR',
           'colorimetry': 'BT2020', 'frame_packing': False}
    HDR = dict(SDR, signal='SMPTE-ST-2084')
    FILM = {'present': True, 'eotf': 'PQ', 'dolby_vision': False, 'lldv': False, 'hdr10plus': False,
            'frame_packed': False, 'max_cll': 1000, 'max_fall': 400, 'mastering_peak': 4000,
            'mastering_black': 0.005}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = Clock()
        self.m = vpapi.Menus(os.path.join(self.tmp.name, 'run'), clock=self.clock, font_dirs=[])

    def tearDown(self):
        self.tmp.cleanup()

    def outputs(self):
        return [e for e in self.m.events_since(0)['events'] if e['type'] == 'output']

    def hold(self, signal, mode, seconds=3, inp=FILM):
        for _ in range(seconds):
            self.m.follow_output(signal, mode, inp)
            self.clock.t += 1

    def test_waits_for_the_output_to_settle(self):
        self.m.follow_output(dict(self.SDR, mode='1080p60hz'), 'sdr2020', self.FILM)   # passing through
        self.clock.t += 1
        self.m.follow_output(self.SDR, 'sdr2020', self.FILM)
        self.clock.t += 1.5
        self.m.follow_output(self.SDR, 'sdr2020', self.FILM)
        self.assertEqual(self.outputs(), [])
        self.assertIsNone(self.m.view()['output'])
        self.clock.t += 1
        self.m.follow_output(self.SDR, 'sdr2020', self.FILM)
        ev = self.outputs()
        self.assertEqual(len(ev), 1)
        self.assertEqual((ev[0]['mode'], ev[0]['signal'], ev[0]['output_mode']), ('2160p23hz', 'SDR', 'sdr2020'))
        self.assertEqual(self.m.view()['output']['mode'], '2160p23hz')

    def test_one_event_per_change(self):
        self.hold(self.SDR, 'sdr2020', 5)
        self.hold(self.HDR, 'hdr10')
        self.hold(dict(self.HDR, mode='2160p24hz'), 'hdr10')
        self.assertEqual([(e['mode'], e['output_mode']) for e in self.outputs()],
                         [('2160p23hz', 'sdr2020'), ('2160p23hz', 'hdr10'), ('2160p24hz', 'hdr10')])

    def test_the_input_with_it(self):
        self.hold(self.SDR, 'sdr2020')
        self.hold(self.SDR, 'sdr2020', inp=dict(self.FILM, mastering_peak=1000))   # another film, same output
        self.hold(self.SDR, 'sdr2020', inp={'present': False})
        ev = self.outputs()
        self.assertEqual([e['input']['mastering_peak'] for e in ev], [4000, 1000, None])
        self.assertEqual(ev[0]['input']['eotf'], 'PQ')
        self.assertEqual(ev[2]['input'], {k: None for k in vpapi.OUTPUT_EVENT_INPUT} | {'present': False})
        self.assertEqual(self.m.view()['output']['input']['present'], False)

    def test_the_input_says_hdr10plus_and_3d(self):
        self.hold(self.HDR, 'hdr10')
        self.hold(self.HDR, 'hdr10', inp=dict(self.FILM, hdr10plus=True))      # same output, an HDR10+ film
        self.hold(dict(self.SDR, frame_packing=True), 'sdr2020',
                  inp=dict(self.FILM, eotf='SDR', frame_packed=True))
        ev = self.outputs()
        self.assertEqual([(e['input']['hdr10plus'], e['input']['frame_packed']) for e in ev],
                         [(False, False), (True, False), (False, True)])

    def test_independent_of_the_delay_event(self):
        for _ in range(3):
            self.m.follow_delay(175, 50, 3, 59.94, 'on', 0)
            self.m.follow_output(self.SDR, 'sdr2020', self.FILM)
            self.clock.t += 1
        types = [e['type'] for e in self.m.events_since(0)['events']]
        self.assertEqual(sorted(types), ['delay', 'output'])


@unittest.skipIf(vposd is None, 'Pillow not installed')
class AspectEventTest(unittest.TestCase):
    """The `aspect` event: the ratio found from the bars, reported only."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = Clock()
        self.m = vpapi.Menus(os.path.join(self.tmp.name, 'run'), clock=self.clock, font_dirs=[])

    def tearDown(self):
        self.tmp.cleanup()

    def events(self):
        return [e for e in self.m.events_since(0)['events'] if e['type'] == 'aspect']

    def hold(self, state, ratio, seconds=3, measured=None):
        for _ in range(seconds):
            self.m.follow_aspect({'state': state, 'ratio': ratio, 'measured': measured, 'bars': None,
                                  'frame': None, 'since_s': None})
            self.clock.t += 1

    def test_one_event_per_change(self):
        self.assertIsNone(self.m.view()['aspect'])
        self.hold('searching', None)
        self.hold('detected', 2.39, measured=2.38)
        self.hold('detected', 2.39, measured=2.4)             # the raw reading moves: no event
        self.hold('detected', 1.78)
        self.hold('unavailable', None)
        self.assertEqual([(e['state'], e['ratio']) for e in self.events()],
                         [('searching', None), ('detected', 2.39), ('detected', 1.78), ('unavailable', None)])
        self.assertEqual(self.m.view()['aspect'], {'state': 'unavailable', 'ratio': None})

    def test_waits_to_settle(self):
        self.hold('detected', 2.39, seconds=1)
        self.hold('detected', 1.85, seconds=2)
        self.assertEqual(self.events(), [])
        self.hold('detected', 1.85, seconds=1)
        self.assertEqual([e['ratio'] for e in self.events()], [1.85])


class OwnerPageMenuTest(unittest.TestCase):
    """vposd's menu on controller pages, from vpapi's file (in this process)."""

    SETTINGS = {'profiles': [{'id': 'p1', 'name': 'Film'}], 'active_profile': 'p1', 'processor': {}}

    class Api:
        """vpapi as vposd calls it, for the parts these tests use."""
        def __init__(self, menus):
            self.menus, self.calls = menus, []

        def call(self, method, path, body=None):
            self.calls.append((method, path, body))
            if path == '/api/menu/report':
                return self.menus.report(body)
            if path == '/api/schema':
                return {'profile': vpapi.PROFILE_SCHEMA, 'processor': vpapi.PROCESSOR_SCHEMA}
            if path == '/api/settings':
                return OwnerPageMenuTest.SETTINGS
            if path == '/api/remote':
                return {'paired': [{'mac': 'x', 'connected': True}]}
            raise AssertionError(path)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.clock = Clock()
        self.clock.t = time.time()
        self.menus = vpapi.Menus(self.tmp.name, clock=self.clock, font_dirs=[])
        self.api = self.Api(self.menus)
        self.m = vposd.Menu(self.api)
        self.m.pages_path = self.menus.path
        self.m.refresh(remote=True)

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, name='root', **kw):
        self.menus.put_page('symphony', name, page(**kw))
        self.m.load_pages()
        self.m.check_pages()

    def events(self):
        return [(e['type'], e.get('row') or e.get('reason')) for e in self.menus.events_since(0)['events']]

    ROWS = [choice(note='Applies at the next film'),
            {'id': 'vol', 'type': 'number', 'label': 'Level', 'value': 9, 'min': 0, 'max': 10, 'unit': 'dB'},
            {'id': 'ver', 'type': 'info', 'label': 'Version', 'value': '21.2', 'value_label': 'v21.2'},
            choice('locked', enabled=False, note='Not while playing'),
            {'id': 'more', 'type': 'door', 'label': 'More', 'page': 'more'},
            {'id': 'restart', 'type': 'action', 'label': 'Apply now', 'confirm': 'Restart the film from here?'},
            {'id': 'go', 'type': 'action', 'label': 'Go'}]

    def labels(self):
        return [r[0] for r in self.m.rows()]

    def test_root_door_on_the_first_page_and_back(self):
        self.put(root=True, rows=self.ROWS)
        self.put('hidden')
        self.m.open = True
        rows = self.m.rows()
        self.assertEqual(rows[-1][:3], ('CoreELEC', '>', 'door'), "after the box's own rows")
        self.assertNotIn('hidden', self.labels())
        self.m.sel = len(rows) - 1
        self.m.change(True)
        self.assertEqual(self.m.page, ('owner', 'symphony', 'root'))
        self.assertEqual(self.m.title(), 'CoreELEC')
        self.assertEqual(self.labels()[self.m.sel], 'HDR output', 'the cursor on the first row it can take')
        self.m.back()
        self.assertEqual((self.m.page, self.m.open, self.m.sel), ('main', True, len(rows) - 1),
                         'Back returns to the first page')

    def test_opened_from_the_api_back_closes(self):
        self.put(rows=self.ROWS)
        self.m.open_owner('symphony', 'root')
        self.put('more', rows=[choice('x')])
        self.m.sel = self.labels().index('More')
        self.m.change(True)
        self.assertEqual(self.m.page, ('owner', 'symphony', 'more'), 'a door inside works as usual')
        self.m.back()
        self.assertEqual(self.m.page, ('owner', 'symphony', 'root'))
        self.m.back()
        self.assertFalse(self.m.open)
        self.assertEqual(self.m.closed_reason, 'key')

    def test_rows_grey_notes_cursor(self):
        self.put(rows=self.ROWS)
        self.m.open_owner('symphony', 'root')
        rows = self.m.rows()
        kinds = [r[2] for r in rows]
        self.assertEqual(kinds, ['o_step', 'o_step', 'info', 'off', 'door', 'o_action', 'o_action'])
        self.assertEqual([r[1] for r in rows[:3]], ['Auto', '9 dB', 'v21.2'])
        self.assertEqual(rows[0][3]['note'], 'Applies at the next film')
        seen = set()
        for _ in range(10):
            self.m.move(True)
            seen.add(self.labels()[self.m.sel])
        self.assertEqual(seen, {'HDR output', 'Level', 'More', 'Apply now', 'Go'}, 'grey and info rows skipped')

    def test_change_is_pending_then_answered(self):
        self.put(rows=self.ROWS)
        self.m.open_owner('symphony', 'root')
        self.m.change(True, ok=False)                          # Right on HDR output
        self.assertEqual(self.m.rows()[0][1], 'HDR10 ...', 'shown at once, marked pending')
        self.assertTrue(self.m.rows()[0][3]['pending'])
        self.m.change(True, ok=False)                          # held: steps from the pending value
        self.assertEqual(self.m.rows()[0][1], 'SDR ...')
        ch = [e for e in self.menus.events_since(0)['events'] if e['type'] == 'change']
        self.assertEqual([e['value'] for e in ch], ['hdr10', 'sdr'], 'each step its own change')
        self.put(rows=[choice(value='hdr10')] + self.ROWS[1:], ack=ch[0]['seq'])
        self.assertEqual(self.m.rows()[0][1], 'SDR ...', 'an old ack leaves it pending')
        self.put(rows=[choice(value='sdr')] + self.ROWS[1:], ack=ch[1]['seq'])
        self.assertEqual(self.m.rows()[0][1], 'SDR')
        self.m.sel = 1
        self.m.change(True, ok=False)
        self.m.change(True, ok=False)                          # 10 is the end: no change past it
        self.assertEqual([e['value'] for e in self.menus.events_since(0)['events'] if e['type'] == 'change'][2:],
                         [10])

    def test_pending_revert_after_pending_s(self):
        self.put(rows=self.ROWS, pending_s=1)
        self.m.open_owner('symphony', 'root')
        self.m.change(False, ok=False)
        self.assertEqual(self.m.rows()[0][1], 'SDR ...')
        time.sleep(1.1)
        r = self.m.rows()[0]
        self.assertEqual((r[1], r[3]['note'], r[3]['pending']), ('Auto', 'Not applied', False))

    def test_action_with_and_without_confirm(self):
        self.put(rows=self.ROWS)
        self.m.open_owner('symphony', 'root')
        self.m.sel = self.labels().index('Apply now')
        self.m.change(True)
        self.assertEqual(self.m.rows()[self.m.sel][1], 'Restart the film from here?')
        self.assertNotIn(('action', 'restart'), self.events(), 'one OK only asks')
        self.m.change(True)
        self.assertIn(('action', 'restart'), self.events())
        self.m.sel = self.labels().index('Go')
        self.m.change(True, ok=False)
        self.assertNotIn(('action', 'go'), self.events(), 'Left/Right do not run an action')
        self.m.change(True)
        self.assertIn(('action', 'go'), self.events())

    def test_door_to_a_missing_page(self):
        self.put(rows=self.ROWS, pending_s=1)
        self.m.open_owner('symphony', 'root')
        self.m.sel = self.labels().index('More')
        self.m.change(True)
        door = [e for e in self.menus.events_since(0)['events'] if e['type'] == 'door']
        self.assertEqual((door[0]['row'], door[0]['target']), ('more', 'more'))
        self.assertEqual(self.m.rows()[self.m.sel][1], '...')
        time.sleep(1.1)
        self.assertEqual(self.m.rows()[self.m.sel][1], 'Unavailable')
        self.m.change(True)                                    # asks again
        self.put('more', rows=[choice('x')])                   # it comes: the door opens
        self.assertEqual(self.m.page, ('owner', 'symphony', 'more'))
        self.m.back()
        self.assertEqual(self.m.page, ('owner', 'symphony', 'root'))

    def test_lease_ending_with_the_menu_open(self):
        self.put(rows=self.ROWS)
        self.m.open_owner('symphony', 'root')
        self.clock.t += 61
        self.menus.expire()
        self.assertTrue(self.m.load_pages())
        self.m.check_pages()
        self.assertEqual((self.m.open, self.m.closed_reason), (False, 'lease'))

    def test_page_removed_with_the_menu_open(self):
        self.put(rows=self.ROWS)
        self.m.open_owner('symphony', 'root')
        self.menus.delete('symphony', 'root')
        self.m.load_pages()
        self.m.check_pages()
        self.assertEqual((self.m.open, self.m.closed_reason), (False, 'api'))

    def test_notes_take_room_in_the_page(self):
        rows = [choice(f'r{k}', note='Applies at the next film') for k in range(12)]
        self.put(rows=rows)
        self.m.open_owner('symphony', 'root')
        n = vposd.rows_in_view(self.m.rows(), 0)
        self.assertEqual(n, 4, 'eight rows high: four rows, each with its note')
        for _ in range(12):
            self.m.move(True)
            self.assertTrue(self.m.top <= self.m.sel < self.m.top + vposd.rows_in_view(self.m.rows(), self.m.top))
        self.put(rows=[choice(f'r{k}') for k in range(12)])
        self.assertEqual(vposd.rows_in_view(self.m.rows(), 0), vposd.VISIBLE_ROWS)

    def test_page_message_and_lang(self):
        self.put(rows=self.ROWS, message='Could not set it: the player is busy', lang='ja')
        self.m.open_owner('symphony', 'root')
        self.assertEqual((self.m.page_message(), self.m.page_lang()), ('Could not set it: the player is busy', 'ja'))
        self.put(rows=self.ROWS)
        self.assertEqual(self.m.page_message(), '', 'until the next PUT')


@unittest.skipIf(vposd is None, 'Pillow not installed')
class HoldForBypassTest(unittest.TestCase):
    """Fast-forward held a second switches Processing between On and Bypass."""

    def test_held_a_second_once(self):
        h = vposd.Hold()
        self.assertEqual([h.event(1, 10.0), h.event(2, 10.5), h.event(2, 10.9), h.event(2, 11.0), h.event(2, 11.3),
                          h.event(0, 11.5)], [False, False, False, True, False, False], 'at the first repeat past 1 s')
        self.assertEqual([h.event(1, 20.0), h.event(0, 20.3)], [False, False], 'a touch')
        self.assertEqual([h.event(1, 30.0), h.event(0, 31.2)], [False, True], 'no repeats: at the release')
        self.assertEqual([h.event(2, 40.0), h.event(0, 41.5)], [False, False], 'no press seen')

    def test_switches_and_says_so(self):
        class Api:
            def __init__(self):
                self.processing, self.calls = 'on', []

            def call(self, method, path, body=None):
                self.calls.append((method, path, body))
                if path == '/api/schema':
                    return {'profile': vpapi.PROFILE_SCHEMA, 'processor': vpapi.PROCESSOR_SCHEMA}
                if path == '/api/processor':
                    self.processing = body['processing']
                if path in ('/api/settings', '/api/processor'):
                    s = json.loads(json.dumps(OwnerPageMenuTest.SETTINGS))
                    s['processor']['processing'] = self.processing
                    return s
                return {'seq': 1} if path == '/api/menu/report' else {}
        api, keys = Api(), FakeKeys()
        with tempfile.TemporaryDirectory() as d:
            r = vposd.Runner(api, d, keys=keys)
            try:
                r.step(0.01)
                self.assertNotIn('PATCH', [c[0] for c in api.calls], 'nothing held')
                keys.held = ['ir']
                r.step(0.01)
                self.assertEqual((api.processing, r.painter.note[0], keys.held), ('bypass', 'Bypass on', []))
                keys.held = ['bluetooth']
                r.step(0.01)
                self.assertEqual((api.processing, r.painter.note[0]), ('on', 'Bypass off'))
                api.call = lambda *a: (_ for _ in ()).throw(OSError('no box'))
                keys.held = ['ir']
                r.step(0.01)
                self.assertEqual(r.painter.note[0], 'Bypass off', 'the box not answering: nothing said')
            finally:
                r.close()


@unittest.skipIf(vposd is None, 'Pillow not installed')
class SlowVpapiTest(unittest.TestCase):
    """vposd answers the menu socket at once, whatever vpapi's HTTP is doing:
    status, settings and the remote are read by the Poller, key reports sent
    by their own thread."""

    class Api:
        def __init__(self, slow_status=0, slow_report=0):
            self.slow_status, self.slow_report, self.calls = slow_status, slow_report, []

        def call(self, method, path, body=None):
            self.calls.append((method, path, body))
            if path == '/api/status':
                time.sleep(self.slow_status)
                return {}
            if path == '/api/menu/report':
                if body.get('type') == 'key':
                    time.sleep(self.slow_report)
                return {'seq': 1}
            if path == '/api/schema':
                return {'profile': vpapi.PROFILE_SCHEMA, 'processor': vpapi.PROCESSOR_SCHEMA}
            if path == '/api/settings':
                return OwnerPageMenuTest.SETTINGS
            if path == '/api/remote':
                return {'paired': [{'mac': 'x', 'connected': True}]}
            if path == '/api/compare':
                return {'processing': 'bypass', 'compare_s': 30}
            raise AssertionError(path)

        def reports(self):
            return [c[2] for c in self.calls if c[1] == '/api/menu/report']

    def start(self, api):
        self.tmp = tempfile.TemporaryDirectory()
        self.keys = FakeKeys()
        self.runner = vposd.Runner(api, self.tmp.name, keys=self.keys)
        self.stop = False

        def loop():
            while not self.stop:
                self.runner.step(0.05)
        self.thread = threading.Thread(target=loop, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.stop = True
        self.thread.join(5)
        self.runner.close()
        self.tmp.cleanup()

    def ask(self, msg):
        t = time.monotonic()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sk:
            sk.settimeout(10)
            sk.connect(os.path.join(self.tmp.name, 'menu.sock'))
            sk.sendall(json.dumps(msg).encode() + b'\n')
            out = json.loads(sk.makefile().readline())
        return out, time.monotonic() - t

    def test_reports_restart_at_start(self):
        api = self.Api()
        self.start(api)
        time.sleep(0.3)
        self.assertEqual(api.reports()[0], {'type': 'closed', 'reason': 'restart'})

    def test_a_test_pattern_takes_the_controller_keys_and_back_ends_it(self):
        api = self.Api()
        self.start(api)
        time.sleep(0.3)
        path = os.path.join(self.tmp.name, 'pattern.json')
        with open(path, 'w') as f:
            json.dump({'kind': 'window', 'level': 100, 'size': 10, 'until': time.time() + 60}, f)
        self.assertEqual(self.ask({'key': 'down'})[0], {'used': True}, 'not for what is under the pattern')
        self.assertTrue(os.path.exists(path), 'only Back ends it')
        self.assertEqual(self.ask({'key': 'back'})[0], {'used': True})
        self.assertFalse(os.path.exists(path), 'Back ends the pattern')
        self.assertEqual(self.ask({'key': 'back'})[0], {'closed': True}, 'no pattern, no menu: not taken')

    def test_socket_answers_while_status_is_slow(self):
        api = self.Api(slow_status=3)
        self.start(api)
        time.sleep(0.3)                                      # the Poller is now inside a 3 s status read
        for msg, want in (({'key': 'up'}, {'closed': True}), ({'open': None}, {'open': True}),
                          ({'key': 'down'}, {'used': True}), ({'close': 'api'}, {'closed': True})):
            out, took = self.ask(msg)
            self.assertEqual(out, want, msg)
            self.assertLess(took, 0.5, f'{msg}: answered at once ({took:.2f} s)')

    def test_key_reports_do_not_hold_up_compare(self):
        api = self.Api(slow_report=2)
        self.start(api)
        time.sleep(0.2)
        t = time.monotonic()
        self.runner.press(164, False, 'ir')                  # Play/Pause with the menu closed
        self.assertLess(time.monotonic() - t, 0.5, 'the Compare does not wait for the report')
        self.assertIn(('POST', '/api/compare', {'seconds': 30}), api.calls)
        for _ in range(50):
            if {'type': 'key', 'key': 'playpause', 'source': 'ir'} in api.reports():
                break
            time.sleep(0.1)
        self.assertIn({'type': 'key', 'key': 'playpause', 'source': 'ir'}, api.reports(), 'sent, later')
        for _ in range(40):                                  # vpapi stuck: the queue drops, never blocks
            self.runner.report_later({'type': 'key', 'key': 'up', 'source': 'ir'})
        self.assertLessEqual(self.runner.outbox.qsize(), 32)


class FakeKeys:
    """The remote: keys a test queues, and the menu socket waited on as vposd does."""
    menu_by_ir = False

    def __init__(self):
        self.queue, self.ready = [], []

    def read(self, timeout, extra=()):
        r = select.select(list(extra), [], [], timeout)[0] if extra else []
        self.ready = [f for f in extra if f in r]
        out, self.queue = self.queue, []
        return out


@unittest.skipIf(vposd is None, 'Pillow not installed')
class ControllerApiTest(unittest.TestCase):
    """A real vpapi (as on a box, without the EDID) and vposd's loop in this
    process, talking over the menu socket: what a controller sees."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.rundir = os.path.join(cls.tmp.name, 'run')
        os.makedirs(cls.rundir)
        with socket.socket() as sk:
            sk.bind(('127.0.0.1', 0))
            cls.port = sk.getsockname()[1]
        cls.proc = subprocess.Popen(
            [sys.executable, os.path.join(HERE, '..', 'src', 'vpapi', 'vpapi.py'), '--port', str(cls.port),
             '--settings', os.path.join(cls.tmp.name, 'st', 'settings.json'), '--run-dir', cls.rundir, '--no-edid'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                cls.call('GET', '/api/menu')
                break
            except OSError:
                time.sleep(0.1)
        cls.keys = FakeKeys()
        cls.runner = vposd.Runner(vposd.Api(f'http://127.0.0.1:{cls.port}'), cls.rundir, keys=cls.keys)
        cls.stop = False

        def loop():
            while not cls.stop:
                try:
                    cls.runner.step(0.05)
                except Exception as e:                 # as vposd's main loop: keep going
                    print(f'runner: {e!r}', flush=True)
                    time.sleep(0.1)
        cls.thread = threading.Thread(target=loop, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.stop = True
        cls.thread.join(5)
        cls.runner.close()
        cls.proc.terminate()
        cls.proc.wait()
        cls.tmp.cleanup()

    @classmethod
    def call(cls, method, path, body=None):
        req = urllib.request.Request(f'http://127.0.0.1:{cls.port}{path}', method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def setUp(self):
        self.call('POST', '/api/menu/close', {})
        self.call('DELETE', '/api/menu/pages/symphony')
        self.seq = self.call('GET', '/api/menu')[1]['seq']
        self.runner.last_key = time.monotonic()

    def events(self, wait=2):
        code, e = self.call('GET', f'/api/events?since={self.seq}&timeout={wait}')
        self.assertEqual(code, 200)
        return e['events']

    def wait_for(self, typ, timeout=3):
        end = time.monotonic() + timeout
        seen = []
        while time.monotonic() < end:
            seen += self.events(0.5)
            if seen:
                self.seq = seen[-1]['seq']
            hit = [e for e in seen if e['type'] == typ]
            if hit:
                return hit[0]
        self.fail(f'no {typ} event (saw {[e["type"] for e in seen]})')

    def put(self, **kw):
        code, v = self.call('PUT', '/api/menu/pages/symphony/root', page(**kw))
        self.assertEqual(code, 200, v)
        return v

    def test_keys_closed_open_and_back(self):
        self.put(rows=OwnerPageMenuTest.ROWS)
        code, v = self.call('POST', '/api/menu/key', {'key': 'down'})
        self.assertEqual((code, v['error']), (409, 'the menu is closed'))
        self.assertEqual(self.call('POST', '/api/menu/key', {'key': 'jump'})[0], 400)
        code, v = self.call('POST', '/api/menu/open', {'owner': 'symphony', 'page': 'root'})
        self.assertEqual((code, v['open'], v['owner'], v['page']), (200, True, 'symphony', 'root'))
        self.assertEqual(self.events()[0]['type'], 'menu_opened')
        self.seq = self.call('GET', '/api/menu')[1]['seq']
        self.assertEqual(self.call('POST', '/api/menu/key', {'key': 'right'}), (200, {'used': True}))
        e = [x for x in self.events() if x['type'] == 'change']
        self.assertEqual((e[0]['owner'], e[0]['page'], e[0]['row'], e[0]['value']),
                         ('symphony', 'root', 'hdr', 'hdr10'))
        self.put(rows=[choice(value='hdr10')] + OwnerPageMenuTest.ROWS[1:], ack=e[0]['seq'])
        self.assertEqual(self.call('POST', '/api/menu/key', {'key': 'back'}), (200, {'used': True}))
        self.assertEqual(self.wait_for('menu_closed')['reason'], 'key', 'opened by the API: Back closes')
        self.assertEqual(self.call('POST', '/api/menu/key', {'key': 'up'})[0], 409)
        self.assertFalse(self.call('GET', '/api/menu')[1]['open'])

    def test_open_missing_page_and_close(self):
        self.assertEqual(self.call('POST', '/api/menu/open', {'owner': 'symphony', 'page': 'nope'})[0], 404)
        code, v = self.call('POST', '/api/menu/open', {})
        self.assertEqual((code, v['open'], v['owner']), (200, True, None), "the box's first page")
        code, v = self.call('POST', '/api/menu/close', {})
        self.assertEqual((code, v['open']), (200, False))
        self.assertEqual(self.wait_for('menu_closed')['reason'], 'api')

    def test_open_the_dashboard(self):
        code, v = self.call('POST', '/api/menu/open', {'page': 'dashboard'})
        self.assertEqual((code, v['open'], v['owner'], v['page']), (200, True, None, 'dashboard'))
        e = self.wait_for('menu_opened')
        self.assertEqual((e['owner'], e['page']), (None, 'dashboard'))
        self.assertEqual(self.runner.menu.page, 'dashboard')
        self.runner.last_key = time.monotonic() - 3600         # the Menu Timeout leaves the Dashboard up
        self.assertFalse(self.runner.timed_out(time.monotonic()))
        self.assertEqual(self.call('POST', '/api/menu/key', {'key': 'back'}), (200, {'used': True}))
        self.assertEqual(self.wait_for('menu_closed')['reason'], 'key', 'opened by the API: Back closes')
        self.assertFalse(self.call('GET', '/api/menu')[1]['open'])
        self.assertEqual(self.call('POST', '/api/menu/open', {'page': 'tune'})[0], 404,
                         'the Dashboard is the only box page opened by name')

    def test_key_racing_the_menu_timeout(self):
        self.put()
        self.call('POST', '/api/menu/open', {'owner': 'symphony', 'page': 'root'})
        self.wait_for('menu_opened')
        self.runner.last_key = time.monotonic() - 3600         # the Menu Timeout is due, not yet acted on
        code, _ = self.call('POST', '/api/menu/key', {'key': 'right'})
        self.assertEqual(code, 409, 'refused, and not taken')
        self.assertEqual(self.wait_for('menu_closed')['reason'], 'timeout')
        self.assertFalse([e for e in self.events(0.2) if e['type'] == 'change'])

    def test_timeout_closes_an_owner_page(self):
        self.put()
        self.call('POST', '/api/menu/open', {'owner': 'symphony', 'page': 'root'})
        self.wait_for('menu_opened')
        self.runner.last_key = time.monotonic() - 3600
        self.assertEqual(self.wait_for('menu_closed')['reason'], 'timeout')

    def test_remote_keys_while_closed_are_reported(self):
        self.keys.queue.append((vposd.KEY_UP, False, 'bluetooth'))
        e = self.wait_for('key')
        self.assertEqual((e['key'], e['source']), ('up', 'bluetooth'))
        self.keys.queue.append((vposd.KEY_UP, True, 'bluetooth'))       # a repeat: not reported
        self.keys.queue.append((164, False, 'ir'))                        # Play/Pause: a Compare, and reported
        e = self.wait_for('key')
        self.assertEqual((e['key'], e['source']), ('playpause', 'ir'))
        self.call('POST', '/api/compare', {'seconds': 0})

    def test_lease_and_delete_with_the_menu_open(self):
        self.put()
        self.call('POST', '/api/menu/open', {'owner': 'symphony', 'page': 'root'})
        self.wait_for('menu_opened')
        self.assertEqual(self.call('DELETE', '/api/menu/pages/symphony/root')[0], 200)
        self.assertEqual(self.wait_for('menu_closed')['reason'], 'api')
        self.assertEqual(self.call('DELETE', '/api/menu/pages/symphony/root')[0], 404)
        self.assertEqual(self.call('POST', '/api/menu/lease/symphony', {'lease_s': 2})[0], 400)
        self.assertEqual(self.call('POST', '/api/menu/lease/symphony', {'lease_s': 5})[1]['lease_s'], 5)

    def test_report_is_for_the_box_only_and_checked(self):
        code, v = self.call('POST', '/api/menu/report', {'type': 'change', 'owner': 'x', 'page': 'y', 'row': 'z'})
        self.assertEqual(code, 404, v)

    def test_stale_boot_id(self):
        boot = self.call('GET', '/api/menu')[1]['boot_id']
        t = time.monotonic()
        code, e = self.call('GET', '/api/events?since=5&boot_id=old&timeout=30')
        self.assertLess(time.monotonic() - t, 5)
        self.assertEqual((code, e['boot_id'], e['events']), (200, boot, []))
        self.assertEqual(self.call('GET', '/api/events?since=x')[0], 400)


# ---- rendering ------------------------------------------------------------------

def glyph_checker(path):
    """has(ch) for the font file: fontTools' character map when installed,
    else Pillow, comparing the character's drawing with the font's .notdef box."""
    try:
        from fontTools.ttLib import TTFont
        font = TTFont(path, lazy=True)
        cmap = font.getBestCmap()
        font.close()
        return lambda ch: ord(ch) in cmap, 'fontTools'
    except ImportError:
        from PIL import ImageFont
        f = ImageFont.truetype(path, 40)
        notdef = bytes(f.getmask('\U0010FFFD'))
        return lambda ch: bytes(f.getmask(ch)) != notdef, 'Pillow'


PAGES = {
    'en': ('CoreELEC', 'Could not set it: the player is busy',
           ['HDR output', 'Audio delay', 'Version', 'Refresh rate', 'Audio', 'Apply now'],
           ['Auto', 'HDR10', 'SDR'], 'Applies at the next film', 'Not while playing', 'Restart the film from here?'),
    'ru': ('Настройки плеера', 'Не удалось применить: плеер занят',
           ['Вывод HDR', 'Задержка звука', 'Версия', 'Частота обновления', 'Звук', 'Применить сейчас'],
           ['Авто', 'HDR10', 'SDR'], 'Применится со следующего фильма', 'Не во время воспроизведения',
           'Перезапустить фильм с этого места?'),
    'es': ('Ajustes del reproductor', 'No se pudo aplicar: el reproductor está ocupado',
           ['Salida HDR', 'Retardo de audio', 'Versión', 'Frecuencia de actualización', 'Audio', 'Aplicar ahora'],
           ['Automático', 'HDR10', 'SDR'], 'Se aplica en la próxima película', 'No durante la reproducción',
           '¿Reiniciar la película desde aquí?'),
    'zh': ('播放器设置', '无法设置：播放器正忙',
           ['HDR10 输出', '音频延迟', '版本', '刷新率', '音频', '立即应用'],
           ['自动', 'HDR10', 'SDR'], '下一部影片生效', '播放时不可更改', '从这里重新开始播放影片？'),
    'ja': ('プレーヤー設定', '設定できません：プレーヤーが使用中です',
           ['HDR 出力', '音声の遅延', 'バージョン', 'リフレッシュレート', '音声', '今すぐ適用'],
           ['自動', 'HDR10', 'SDR'], '次の作品から適用', '再生中は変更できません', 'ここから再生し直しますか？'),
}


def lang_page(lang):
    title, message, labels, opts, note, locked, confirm = PAGES[lang]
    rows = [{'id': 'hdr', 'type': 'choice', 'label': labels[0], 'value': 'auto', 'note': note,
             'options': [{'value': v, 'label': lab} for v, lab in zip(('auto', 'hdr10', 'sdr'), opts)]},
            {'id': 'delay', 'type': 'number', 'label': labels[1], 'value': 40, 'min': -200, 'max': 200,
             'step': 10, 'unit': 'ms'},
            {'id': 'ver', 'type': 'info', 'label': labels[2], 'value': '21.2'},
            {'id': 'rate', 'type': 'choice', 'label': labels[3], 'value': 'auto', 'enabled': False, 'note': locked,
             'options': [{'value': 'auto', 'label': opts[0]}]},
            {'id': 'audio', 'type': 'door', 'label': labels[4], 'page': 'audio'},
            {'id': 'apply', 'type': 'action', 'label': labels[5], 'confirm': confirm}]
    return {'title': title, 'lang': lang, 'root': True, 'message': message, 'rows': rows}


@unittest.skipIf(vposd is None, 'Pillow not installed')
@unittest.skipUnless(all(os.path.isfile(os.path.join(FONT_DIR, n)) for n in fonts.CJK.values())
                     and fonts.latin_path([FONT_DIR]),
                     f'fonts not in {FONT_DIR} (see the docstring)')
class RenderTest(unittest.TestCase):
    OUT = os.environ.get('SYMPHONYVP_TEST_OUT') or os.path.join(tempfile.gettempdir(), 'symphonyvp-tests')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.menus = vpapi.Menus(self.tmp.name, font_dirs=[FONT_DIR])
        self.api = OwnerPageMenuTest.Api(self.menus)
        self.m = vposd.Menu(self.api)
        self.m.pages_path = self.menus.path
        self.m.refresh(remote=True)
        self.painter = vposd.Painter(self.tmp.name, font_dirs=[FONT_DIR])
        os.makedirs(self.OUT, exist_ok=True)

    def tearDown(self):
        self.tmp.cleanup()

    def png(self, name):
        """vposd's output (BGRA over the picture) on a grey picture, as a PNG."""
        from PIL import Image
        with open(os.path.join(self.tmp.name, 'osd'), 'rb') as f:
            x, y, w, h = map(int, f.readline().split())
            data = f.read()
        self.assertGreater(w * h, 0, 'something drawn')
        layer = Image.frombytes('RGBA', (w, h), data, 'raw', 'BGRA')
        pic = Image.new('RGBA', (1920, 1080), (90, 100, 110, 255))
        pic.alpha_composite(layer, (x, y))
        path = os.path.join(self.OUT, f'menu-{name}.png')
        pic.convert('RGB').save(path)
        return path

    def test_the_fonts_a_language_gets(self):
        self.assertEqual(os.path.basename(self.painter.font_path_for('zh')), 'NotoSansSC-Regular.otf')
        self.assertEqual(os.path.basename(self.painter.font_path_for('zh-CN')), 'NotoSansSC-Regular.otf')
        self.assertEqual(os.path.basename(self.painter.font_path_for('ja')), 'NotoSansJP-Regular.otf')
        for lang in ('en', 'ru', 'es', None):
            self.assertIn(os.path.basename(self.painter.font_path_for(lang)), fonts.LATIN_NAMES)
        self.assertIn('zh', self.menus.view()['langs'])
        self.assertIn('ja', self.menus.view()['langs'])

    def test_owner_page_in_five_languages(self):
        for lang in PAGES:
            self.menus.put_page('symphony', 'root', lang_page(lang))
            self.m.load_pages()
            self.m.open_owner('symphony', 'root')
            self.m.change(True, ok=False)                   # the first row pending
            self.m.sel = 5
            self.m.change(True)                             # the action asks: its confirm words shown
            rows = self.m.rows()
            self.assertTrue(rows[0][3]['pending'])
            self.assertEqual(rows[5][1], PAGES[lang][6])
            self.painter.sig = None
            self.painter.draw(self.m, {}, True)
            path = self.png(lang)
            font = self.painter.font_path_for(self.m.page_lang())
            has, how = glyph_checker(font)
            texts = [self.m.title(), self.m.page_message()]
            for label, value, _, data in rows:
                texts += [label, value, data.get('note') or '']
            missing = sorted({ch for t in texts for ch in t if not ch.isspace() and not has(ch)})
            self.assertEqual(missing, [], f'{lang}: characters without a glyph in {os.path.basename(font)} '
                                          f'(checked with {how}); picture {path}')
            self.menus.delete('symphony')
            self.m.close()

    def test_root_doors_draw_in_their_own_language(self):
        for lang in ('zh', 'ja', 'ru'):
            self.menus.put_page(f'o{lang}', 'root', lang_page(lang))
        self.m.load_pages()
        self.m.page, self.m.open = 'main', True
        doors = [r for r in self.m.rows() if r[2] == 'door']
        self.assertEqual([d[0] for d in doors], [PAGES[k][0] for k in ('zh', 'ja', 'ru')])
        for label, _, _, data in doors:
            has, _ = glyph_checker(self.painter.font_path_for(data['lang']))
            self.assertTrue(all(has(ch) for ch in label if not ch.isspace()), label)
        self.m.move(False)                                  # up from the first row: the last, in view
        self.painter.draw(self.m, {}, True)
        self.png('first-page')


if __name__ == '__main__':
    unittest.main(verbosity=1)
