#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for on-screen messages: vpapi's Osd (/api/osd: areas, show, clear)
and vposd's layout of a message in its area. The drawing itself (Pillow on
the graphics layer) is checked on the box.

  python3 tests/test_osd.py
"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'src', 'vpapi'))
import vpapi  # noqa: E402

try:
    import vposd  # noqa: E402  (needs Pillow)
except ImportError:
    vposd = None


class OsdTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = os.path.join(self.tmp.name, 'settings')
        self.run = os.path.join(self.tmp.name, 'run')

    def tearDown(self):
        self.tmp.cleanup()

    def draw(self):
        with open(os.path.join(self.run, 'osd_draw.json')) as f:
            return json.load(f)

    def osd(self):
        """A box with the two areas a controller might define."""
        o = vpapi.Osd(self.settings, self.run)
        o.set_area('info', {})
        o.set_area('volume', {'anchor': 'bottom-right', 'seconds': 3})
        return o

    def test_a_new_box_has_no_area(self):
        o = vpapi.Osd(self.settings, self.run)
        self.assertEqual(o.view()['areas'], [])
        self.assertEqual(self.draw(), [])
        with self.assertRaisesRegex(ValueError, "no area named 'info': define it first"):
            o.show({'area': 'info', 'text': 'x'})
        with self.assertRaisesRegex(ValueError, 'which area'):
            o.show({'text': 'x'})
        info = o.set_area('info', {})['areas'][0]
        self.assertEqual((info['anchor'], info['seconds'], info['within'], info['font_size']),
                         ('top-left', 5.0, 'picture', 34.0), 'the defaults of a new area')

    def test_show_replace_clear(self):
        o = self.osd()
        v = o.show({'area': 'info', 'text': '-32.5dB   2.39:1   4K HDR10'})
        self.assertEqual(v['showing']['info']['text'], '-32.5dB   2.39:1   4K HDR10')
        self.assertAlmostEqual(v['showing']['info']['left_s'], 5, delta=0.5)
        o.show({'area': 'info', 'text': 'newer', 'seconds': 30})
        v = o.show({'area': 'volume', 'text': '-30', 'seconds': 0})
        self.assertEqual(v['showing']['info']['text'], 'newer', 'replaced')
        self.assertAlmostEqual(v['showing']['info']['left_s'], 30, delta=0.5, msg='clock restarted')
        self.assertIsNone(v['showing']['volume']['left_s'], 'until cleared')
        d = {m['name']: m for m in self.draw()}
        self.assertEqual((d['volume']['text'], d['volume']['until'], d['volume']['anchor']),
                         ('-30', 0, 'bottom-right'))
        self.assertNotIn('volume', o.show({'area': 'volume', 'text': ''})['showing'], 'empty text clears')
        self.assertEqual(o.clear()['showing'], {})
        self.assertEqual(self.draw(), [])

    def test_ends_by_itself(self):
        o = self.osd()
        o.show({'area': 'info', 'text': 'brief', 'seconds': 0.2})
        time.sleep(0.3)
        self.assertEqual(o.view()['showing'], {})

    def test_refused(self):
        o = self.osd()
        for bad in ({'area': 'nope', 'text': 'x'}, {'area': 'info', 'text': 5}, {'area': 'info', 'text': 'x' * 401},
                    {'area': 'info', 'text': 'x', 'seconds': -1}, {'area': 'info', 'text': 'x', 'seconds': True}, 'text'):
            with self.assertRaises(ValueError):
                o.show(bad)
        for name, bad in (('Bad Name', {}), ('a', {'anchor': 'middle'}), ('a', {'font_size': 4}),
                          ('a', {'text_color': 'red'}), ('a', {'colour': '#ffffff'}), ('a', {'opacity': 101})):
            with self.assertRaises(ValueError):
                o.set_area(name, bad)
        self.assertEqual(len(o.view()['areas']), 2, 'nothing added')

    def test_define_change_delete_and_keep(self):
        o = vpapi.Osd(self.settings, self.run)
        o.set_area('title', {'anchor': 'top', 'font_size': 48, 'background': '#000000', 'opacity': 0,
                             'lines': 2, 'width': 60, 'align': 'center', 'seconds': 8})
        o.set_area('title', {'text_color': '#FFCC00'})          # fields given change, the rest kept
        a = {x['name']: x for x in vpapi.Osd(self.settings, self.run).view()['areas']}['title']
        self.assertEqual((a['font_size'], a['text_color'], a['lines'], a['seconds']), (48.0, '#ffcc00', 2, 8.0))
        o.show({'area': 'title', 'text': 'Lawrence of Arabia'})
        self.assertAlmostEqual(o.view()['showing']['title']['left_s'], 8, delta=0.5, msg="the area's own time")
        o.delete_area('title')
        self.assertNotIn('title', [x['name'] for x in o.view()['areas']])
        self.assertEqual(self.draw(), [], 'its message goes with it')
        with self.assertRaises(KeyError):
            o.delete_area('title')

    def test_factory_reset(self):
        o = self.osd()
        o.show({'area': 'info', 'text': 'x', 'seconds': 0})
        o.reset()
        o2 = vpapi.Osd(self.settings, self.run)
        self.assertEqual((o2.view()['areas'], o2.view()['showing']), ([], {}))
        self.assertEqual(self.draw(), [])

    def test_api(self):
        srv = vpapi.Server(('127.0.0.1', 0), vpapi.Handler)
        srv.osd = vpapi.Osd(self.settings, self.run)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]

        def call(method, path, body=None):
            req = urllib.request.Request(f'http://127.0.0.1:{port}{path}', method=method,
                                         data=json.dumps(body).encode() if body is not None else None)
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())
        try:
            self.assertEqual(call('PUT', '/api/osd/areas/corner', {'anchor': 'top-right'})[0], 200)
            code, v = call('POST', '/api/osd/show', {'area': 'corner', 'text': 'hello'})
            self.assertEqual((code, v['showing']['corner']['text']), (200, 'hello'))
            self.assertEqual(call('POST', '/api/osd/show', {'area': 'nowhere', 'text': 'x'})[0], 400)
            self.assertEqual(call('PUT', '/api/osd/areas/corner', {'anchor': 'up'})[0], 400)
            self.assertEqual(call('DELETE', '/api/osd/show')[1]['showing'], {})
            self.assertEqual(call('DELETE', '/api/osd/areas/corner')[0], 200)
            self.assertEqual(call('DELETE', '/api/osd/areas/corner')[0], 404)
            self.assertEqual(call('GET', '/api/osd')[1]['areas'], [])
        finally:
            srv.shutdown()
            srv.server_close()


class OsdMessagesTest(OsdTest):
    def test_deleting_an_area_takes_what_it_shows(self):
        o = self.osd()
        o.show({'area': 'info', 'text': 'old', 'seconds': 0})
        o.delete_area('info')
        self.assertEqual(o.view()['showing'], {})
        self.assertEqual(self.draw(), [])
        o.set_area('info', {})
        self.assertEqual(o.view()['showing'], {}, 'a new area of the same name starts empty')

    def test_text_keeps_its_leading_spaces(self):
        o = self.osd()
        o.show({'area': 'info', 'text': '  indented  ', 'seconds': 0})
        self.assertEqual(o.view()['showing']['info']['text'], '  indented')
        o.show({'area': 'info', 'text': '   '})
        self.assertNotIn('info', o.view()['showing'], 'blank text clears the area')


@unittest.skipIf(vposd is None, 'Pillow not installed')
@unittest.skipIf(vposd is None, 'needs Pillow')
class OsdEncodingTest(unittest.TestCase):
    """The layer encoded for the signal it is blended into (the chip uses
    BT.709's matrix on it and does not convert it for HDR)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.lut = os.path.join(self.tmp.name, 'lut3d_state')

    def tearDown(self):
        self.tmp.cleanup()

    def enc(self, signal='SDR', colorimetry='BT.709', lut='none', processing='on', peak=None):
        with open(self.lut, 'w') as f:
            f.write(lut + '\n')
        st = {'output': {'signal': signal, 'colorimetry': colorimetry}, 'processing': processing}
        if peak:
            st['engine'] = {'display_peak': peak}
        return vposd.osd_encoding(st, self.lut)

    def test_which(self):
        self.assertIsNone(self.enc(), 'BT.709 SDR, no table: as drawn')
        self.assertEqual(self.enc(lut='on (loads 2)'), ('sdr2020',), 'the table takes the picture as BT.2020')
        for gamut, want in (('bt709', ('sdr2020',)), ('bt2020', None)):
            with open(self.lut, 'w') as f:
                f.write('on (loads 2)\n')
            self.assertEqual(vposd.osd_encoding({'output': {'signal': 'SDR', 'colorimetry': 'BT.709'},
                                                 'engine': {'gamut': gamut}}, self.lut), want,
                             "a table on for a film's trims only maps no gamut")
        self.assertEqual(self.enc(colorimetry='BT.2020'), ('sdr2020',))
        self.assertEqual(self.enc('HDR10', 'BT.2020', peak=1000), ('pq', 203), 'graphics white')
        self.assertEqual(self.enc('HDR10', 'BT.2020', peak=140), ('pq', 140), 'no brighter than the Display Peak')
        self.assertEqual(self.enc('HDR10', 'BT.2020', processing='bypass', peak=140), ('pq', 203),
                         'Bypass: the display maps the picture, BT.2408 white')

    def test_colours(self):
        c = lambda rgb, enc: [round(x * 255, 1) for x in vposd.osd_colour(rgb, enc)]
        self.assertEqual(c((1, 0, 0), None), [255, 0, 0])
        self.assertEqual(c((1, 1, 1), ('sdr2020',)), [255, 255, 255], 'neutrals unchanged')
        self.assertEqual(c((0.5, 0.5, 0.5), ('sdr2020',)), [127.5, 127.5, 127.5])
        # BT.709 red in a BT.2020 signal, through the chip's BT.709 matrix:
        # the BT.2020 Y'CbCr of (0.6274, 0.0691, 0.0164) linear
        r = vposd.osd_colour((1, 0, 0), ('sdr2020',))
        y = 0.2126 * r[0] + 0.7152 * r[1] + 0.0722 * r[2]
        self.assertAlmostEqual(y, 0.2627 * 0.6274 ** (1 / 2.2) + 0.6780 * 0.0691 ** (1 / 2.2)
                               + 0.0593 * 0.0164 ** (1 / 2.2), places=3)
        self.assertEqual(c((1, 1, 1), ('pq', 203)), [148.1] * 3, "PQ of 203 nits: 0.5807")
        self.assertEqual(c((0, 0, 0), ('pq', 203)), [0, 0, 0])

    def test_layer(self):
        from PIL import Image
        img = Image.new('RGBA', (4, 1), (255, 255, 255, 128))
        img.putpixel((1, 0), (0, 0, 0, 0))
        self.assertIs(vposd.encode_layer(img, None), img)
        out = vposd.encode_layer(img, ('pq', 203))
        self.assertEqual(out.getpixel((0, 0)), (148, 148, 148, 128), 'alpha kept')
        self.assertEqual(out.getpixel((1, 0)), (0, 0, 0, 0))


class PictureAreaTest(unittest.TestCase):
    """The picture's rectangle on a 1920x1080 output for a 3840x2160 frame of a
    2.39 film (277-line bars), as the OSD's `within: picture` uses it."""
    W, H = 1920, 1080

    def area(self, window=(0, 0, 1, 1), crop=None, bars=(277, 277, 0, 0), frame_packing=False, shift=None):
        x, y, w, h = window
        t, b, l, r = bars
        geo = {'window': {'x': x, 'y': y, 'width': w, 'height': h},
               'crop': dict({'top': 0, 'bottom': 0, 'left': 0, 'right': 0}, **(crop or {})),
               'shift': shift if shift is not None else round(y + h / 2 - 0.5, 5)}
        st = {'geometry': geo, 'output': {'frame_packing': frame_packing},
              'measured': {'left': l, 'right': 3839 - r, 'top': t, 'bottom': 2159 - b,
                           'bars': {'top': t, 'bottom': b, 'left': l, 'right': r}}}
        return [round(v) for v in vposd.Painter.picture_area(st, self.W, self.H)]

    def test_letterboxed(self):
        self.assertEqual(self.area()[1::2], [138, 942])

    def test_anamorphic_crop_is_not_taken_twice(self):
        c = 0.12808
        self.assertEqual(self.area(window=(0, 6 / 1080, 1, 1068 / 1080), crop={'top': c, 'bottom': c})[1::2],
                         [6, 1074])

    def test_manual_crop(self):
        self.assertEqual(self.area(crop={'top': 0.1})[1::2], [34, 926])

    def test_stretch_with_pillarbox_cropped(self):
        c = 484 / 3840
        self.assertEqual(self.area(bars=(0, 0, 484, 484), crop={'left': c, 'right': c})[0::2], [0, 1920])

    def test_frame_packing_is_one_eye(self):
        c = 0.12808
        self.assertEqual(self.area(window=(0, 6 / 1080, 1, 1068 / 1080), crop={'top': c, 'bottom': c},
                                   frame_packing=True), [0, 0, 1920, 1080])
        self.assertEqual(self.area(frame_packing=True, shift=0.05), [0, 54, 1920, 1080])

    def test_frame_packing_takes_the_3d_shift(self):
        st = {'geometry': {'shift': 0.02, 'shift3d': 0.1}, 'output': {'frame_packing': True}}
        self.assertEqual([round(v) for v in vposd.Painter.picture_area(st, 1920, 1080)], [0, 108, 1920, 1080])

    def test_a_panel_window_on_a_narrower_output(self):
        # a 17:9 panel's middle 3840 columns, shown on a 3840 x 2160 output: all of it
        P = 4096 / 2160
        geo = {'window': {'x': 128 / 4096, 'y': 0, 'width': 3840 / 4096, 'height': 1}, 'crop': {}, 'panel': P}
        st = {'geometry': geo, 'output': {}}
        self.assertEqual([round(v) for v in vposd.Painter.picture_area(st, 3840, 2160)], [0, 0, 3840, 2160])
        # on a 4096 x 2160 output: the window as it is
        self.assertEqual([round(v) for v in vposd.Painter.picture_area(st, 4096, 2160)], [128, 0, 3968, 2160])


class FakeApi:
    """vpapi as the menu sees it: settings, and a remote list with a search."""
    def __init__(self, paired):
        self.remote = {'paired': paired, 'scanning_s': 0, 'found': [], 'message': ''}
        self.calls = []

    def call(self, method, path, body=None):
        self.calls.append((method, path) if body is None else (method, path, body))
        if path == '/api/schema':
            return {'profile': vpapi.PROFILE_SCHEMA, 'processor': vpapi.PROCESSOR_SCHEMA}
        if path == '/api/settings':
            return {'profiles': [{'id': 'p1', 'name': 'Film'}], 'active_profile': 'p1', 'processor': {}}
        if path == '/api/remote':
            return dict(self.remote)
        if path == '/api/remote/scan':
            self.remote.update(scanning_s=60, message="Hold the remote's Home button for 10 seconds.")
            return {'scanning_s': 60, 'message': self.remote['message']}
        raise AssertionError(path)


@unittest.skipIf(vposd is None, 'Pillow not installed')
class PairFromMenuTest(unittest.TestCase):
    def menu(self, paired):
        m = vposd.Menu(FakeApi(paired))
        m.refresh(remote=True)
        return m

    def row(self, m):
        return next(((r[1], i) for i, r in enumerate(m.rows()) if r[2] == 'pair'), None)

    def test_offered_only_while_no_remote_is_paired(self):
        self.assertIsNone(self.row(self.menu([{'mac': 'AA:BB:CC:DD:EE:FF', 'name': 'r', 'connected': True}])))
        self.assertEqual(self.row(self.menu([]))[0], 'start')
        stale = self.menu([{'mac': 'AA:BB:CC:DD:EE:FF', 'name': 'r', 'connected': True}])
        self.assertIsNone(self.row(stale), 'opened over Bluetooth: not offered')
        stale.by_ir = True
        self.assertEqual(self.row(stale)[0], 'start', 'opened by infrared: offered, whatever the box remembers')
        stale.sel = self.row(stale)[1]
        stale.change(True)
        self.assertIn(('POST', '/api/remote/scan', {'replace': True}), stale.api.calls)

    def test_ok_starts_the_search_and_follows_it(self):
        m = self.menu([])
        m.sel = self.row(m)[1]
        m.change(True)
        self.assertIn(('POST', '/api/remote/scan', {'replace': True}), m.api.calls)
        self.assertEqual(m.page, 'pair', 'the instructions page')
        self.assertEqual(m.pair_lines()[:2], ["Hold the remote's Home button", 'for 10 seconds, close to the Cube.'])
        self.assertEqual(m.pair_lines()[-1], 'Searching: 60 s left')
        self.assertEqual(self.row(m), None, 'no rows on the instructions page')
        m.move(True)                                    # no rows: nothing to move to
        m.start_pairing()
        self.assertEqual(m.api.calls.count(('POST', '/api/remote/scan', {'replace': True})), 1, 'not restarted while searching')
        m.api.remote.update(message='Pairing AA:BB:CC:DD:EE:FF...')
        m.refresh(remote=True)
        self.assertEqual(m.pair_lines()[0], 'Remote found.')
        m.api.remote.update(paired=[{'mac': 'AA:BB:CC:DD:EE:FF', 'name': 'r', 'connected': True}])
        m.refresh(remote=True)
        self.assertEqual(m.pair_lines()[0], 'Remote found.', 'paired only once the box has checked its keys')
        m.api.remote.update(scanning_s=0, message='Remote paired.',
                            paired=[{'mac': 'AA:BB:CC:DD:EE:FF', 'name': 'r', 'connected': True}])
        m.refresh(remote=True)
        self.assertEqual(m.pair_lines()[0], 'Remote paired.')
        m.back()
        self.assertFalse(m.open, 'Back closes the instructions page')
        m.page = 'main'
        self.assertEqual(self.row(m)[0], 'paired', 'the result stays in view')

    def test_nothing_found_or_failed(self):
        m = self.menu([])
        m.sel = self.row(m)[1]
        m.change(True)
        m.api.remote.update(scanning_s=0, message="Hold the remote's Home button for 10 seconds.")
        m.refresh(remote=True)
        self.assertEqual(m.pair_lines()[0], 'No remote found.')
        self.assertIn('Left, Menu', ' '.join(m.pair_lines()), 'how to reset a remote another box holds')
        self.assertLessEqual(max(len(t) for t in m.pair_lines()), 40, 'the lines fit the page')
        m.api.remote.update(message='r: pairing failed (hold Home for 10 s and try again).')
        m.refresh(remote=True)
        self.assertEqual(m.pair_lines()[0], 'Pairing failed.')
        m.start_pairing()
        self.assertEqual(m.api.calls.count(('POST', '/api/remote/scan', {'replace': True})), 2, 'OK searches again')


@unittest.skipIf(vposd is None, 'Pillow not installed')
class MenuPagesTest(unittest.TestCase):
    """The menu's pages against a real vpapi (run as on a box, without the EDID)."""

    @classmethod
    def setUpClass(cls):
        import socket
        import subprocess
        cls.tmp = tempfile.TemporaryDirectory()
        with socket.socket() as sk:
            sk.bind(('127.0.0.1', 0))
            port = sk.getsockname()[1]
        cls.proc = subprocess.Popen(
            [sys.executable, os.path.join(HERE, '..', 'src', 'vpapi', 'vpapi.py'), '--port', str(port),
             '--settings', os.path.join(cls.tmp.name, 'st', 'settings.json'),
             '--run-dir', os.path.join(cls.tmp.name, 'run'), '--no-edid'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.api = vposd.Api(f'http://127.0.0.1:{port}')
        for _ in range(50):
            try:
                cls.api.call('GET', '/api/status')
                break
            except OSError:
                time.sleep(0.1)

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        cls.proc.wait()
        cls.tmp.cleanup()

    def setUp(self):
        self.m = vposd.Menu(self.api)
        self.m.refresh(remote=True)
        self.m.open = True

    def labels(self):
        return [r[0] for r in self.m.rows()]

    def go(self, label):
        self.m.sel = self.labels().index(label)
        self.m.change(True)

    def test_first_page_mirrors_the_web_page(self):
        self.assertEqual(self.labels()[:9], ['Profile', 'Processing', 'Compare', 'Dashboard', 'Tune',
                                             'Profiles', 'Setup', 'Display', 'System'])
        self.go('Setup')
        self.assertEqual(self.m.page, 'setup')
        heads = [r[0] for r in self.m.rows() if r[2] == 'header']
        self.assertEqual(heads, ['Processing', 'Audio', 'Input EDID', 'Screen', 'Scaling', '3D', 'Projector light', 'Remote'])
        self.m.back()
        self.assertEqual((self.m.page, self.labels()[self.m.sel]), ('main', 'Setup'), 'Back returns to the row')
        self.m.back()
        self.assertFalse(self.m.open)

    def test_tune_follows_the_schema_and_its_when(self):
        self.go('Tune')
        rows = self.m.rows()
        heads = [r[0] for r in rows if r[2] == 'header']
        self.assertEqual(heads[0], 'Display')
        self.assertNotEqual(rows[self.m.sel][2], 'header', 'starts on a setting, not a header')
        self.m.sel = self.labels().index('Mode')       # Dynamics: dynamic shows its own settings
        before = set(self.labels())
        while self.m.profile()['mode'] != 'fixed':
            self.m.change(True, ok=False)
        after = set(self.labels())
        self.assertIn('Fixed Source Peak', after - before)
        self.assertIn('Smoothing', before - after)

    def test_rows_taken_away_keep_the_selection_in_range(self):
        # another client turns Projector light off while the last Setup row is selected
        self.api.call('PATCH', '/api/processor', {'light_mode': 'on'})
        try:
            self.m.refresh()
            self.go('Setup')
            n = len(self.m.rows())
            self.m.sel = n - 1
            self.api.call('PATCH', '/api/processor', {'light_mode': 'off'})
            self.m.refresh()
            rows = self.m.rows()
            self.assertLess(len(rows), n)
            self.assertLess(self.m.sel, len(rows))
            self.assertNotIn(rows[self.m.sel][2], vposd.UNSELECTABLE)
            self.assertLessEqual(self.m.top, self.m.sel)
            self.assertLess(self.m.sel, self.m.top + vposd.VISIBLE_ROWS)
        finally:
            self.api.call('PATCH', '/api/processor', {'light_mode': 'off'})

    def test_move_skips_headers_and_scrolls(self):
        self.go('Setup')
        rows = self.m.rows()
        for _ in range(len(rows) + 2):
            self.m.move(True)
            self.assertNotIn(self.m.rows()[self.m.sel][2], ('header', 'info'))
            self.assertTrue(self.m.top <= self.m.sel < self.m.top + vposd.VISIBLE_ROWS)

    def test_profiles_new_use_delete(self):
        self.go('Profiles')
        first = self.m.profile()['name']
        self.go('New profile')
        self.assertEqual(self.m.profile()['name'], f'{first} copy', 'the copy becomes active')
        self.go(first)
        self.assertEqual(self.m.profile()['name'], first)
        self.go(f'{first} copy')
        self.go(f'Delete {first} copy')
        self.assertEqual(len(self.m.settings['profiles']), 2, 'one OK only asks')
        self.assertEqual(self.m.rows()[self.m.sel][1], vposd.CONFIRM)
        self.m.change(True)
        self.assertEqual([p['name'] for p in self.m.settings['profiles']], [first])

    def test_setup_changes_a_box_setting(self):
        self.go('Setup')
        rows = self.m.rows()
        self.m.sel = next(i for i, r in enumerate(rows) if r[2] == 'processor' and r[3]['key'] == 'edid_mode')
        self.m.change(True, ok=False)
        self.assertEqual(self.m.settings['processor']['edid_mode'], 'follow_strict')
        self.m.change(False, ok=False)
        self.assertEqual(self.m.settings['processor']['edid_mode'], 'follow')

    def test_refusal_shows_in_the_menu(self):
        self.assertIsNone(self.m.call('PATCH', '/api/processor', {'edid_mode': 'nonsense'}))
        self.assertTrue(self.m.message, 'the box says why, in the title line')

    def test_test_pattern(self):
        self.go('Display')
        self.m.sel = self.labels().index('Level')
        self.m.change(False, ok=False)
        self.assertEqual(self.m.pattern['level'], 95)
        self.go('Show')
        self.assertFalse(self.m.open, 'the menu closes over a pattern')
        p = self.api.call('GET', '/api/pattern')
        self.assertEqual((p['kind'], p['level'], p['size']), ('window', 95, 10))
        self.api.call('DELETE', '/api/pattern')

    def test_dashboard_page(self):
        self.go('Dashboard')
        self.assertEqual((self.m.page, self.m.rows()), ('dashboard', []), 'drawn, not rows')
        self.assertTrue(self.m.title().startswith('Dashboard: '))
        self.m.move(True)
        self.m.change(True)                                 # nothing to move to or change
        self.assertEqual(self.m.page, 'dashboard')
        self.m.back()
        self.assertEqual((self.m.page, self.labels()[self.m.sel]), ('main', 'Dashboard'))

    def test_no_input_follows_held_output(self):
        st = {'input': {'present': False}, 'output': {'signal': 'SDR', 'colorimetry': 'BT.2020'}}
        self.m.page, self.m.status = 'dashboard', st
        self.assertEqual(vposd.dashboard_model(st, 'Film')['notice'], 'No input signal')
        with tempfile.TemporaryDirectory() as d:
            p = vposd.Painter(d)
            p.lut_state_path = os.path.join(d, 'lut3d_state')
            self.assertEqual(vposd.osd_encoding(st, p.lut_state_path), ('sdr2020',))
            p.draw(self.m, st, True)
            held = p.last
            st['output']['colorimetry'] = 'BT.709'
            self.assertIsNone(vposd.osd_encoding(st, p.lut_state_path))
            p.draw(self.m, st, True)
            self.assertNotEqual(p.last, held)
            st['output']['colorimetry'] = 'BT.2020'
            p.draw(self.m, st, True)
            self.assertEqual(p.last, held)

    def test_dashboard_draws_over_the_picture(self):
        import math
        st = {'input': {'present': True, 'width': 3840, 'height': 2160, 'rate': 23.976, 'eotf': 'PQ',
                        'colour_format': 'YUV422', 'depth': 12},
              'output': {'mode': '2160p24hz', 'colour_format': 'YUV422', 'depth': 12, 'signal': 'SDR'},
              'engine_running': True,
              'engine': {'smoothed_peak_nits': 850, 'frame_peak_nits': 900, 'frame_avg_nits': 12.3,
                         'display_peak': 200, 'fps': 23.976, 'lost': 0,
                         'hist': [3000] + [int(400 * math.exp(-((k - 60) / 14) ** 2)) for k in range(1, 128)],
                         'lut_in_nits': [0, 1, 100, 1000, 10000], 'lut_out': [0, 0.01, 0.5, 0.95, 1.0]}}
        self.m.page, self.m.status = 'dashboard', st
        with tempfile.TemporaryDirectory() as d:
            p = vposd.Painter(d)
            p.draw(self.m, st, True)
            with open(os.path.join(d, 'osd'), 'rb') as f:
                x, y, w, h = map(int, f.readline().split())
        self.assertGreater(w * h, 0, 'something drawn')

    def test_light_timing_pattern(self):
        with tempfile.TemporaryDirectory() as d:
            p = vposd.Painter(d)
            pat, timing = os.path.join(d, 'pattern.json'), os.path.join(d, 'osd_timing')
            with open(pat, 'w') as f:
                json.dump({'kind': 'light_timing', 'until': time.time() + 60}, f)
            p.draw(self.m, {}, False)
            with open(timing) as f:
                x, y, w, h, full, low = f.read().split()
            x, y, w, h = int(x), int(y), int(w), int(h)
            self.assertEqual((x + w / 2, y + h / 2), (960, 540), 'centred')
            self.assertNotEqual(full, low)
            with open(os.path.join(d, 'osd'), 'rb') as f:
                self.assertEqual(f.readline(), b'0 0 1920 1080\n', 'the whole screen')
                px = f.read()
            at = lambda cx, cy: px[(cy * 1920 + cx) * 4:][:4][::-1].hex()
            self.assertEqual((at(x, y), at(x + w - 1, y + h - 1)), (full, full), 'the patch as at full light')
            grey = at(0, 0)
            self.assertEqual((at(x - 1, y), at(x + w, y), at(x, y - 1), at(x, y + h)), (grey,) * 4, 'on grey')
            os.unlink(pat)
            p.draw(self.m, {}, False)
            self.assertFalse(os.path.exists(timing), 'gone with the pattern')

    def test_light_levels_pattern(self):
        with tempfile.TemporaryDirectory() as d:
            p = vposd.Painter(d)
            with open(os.path.join(d, 'pattern.json'), 'w') as f:
                json.dump({'kind': 'light_levels', 'level': 122 * 100 / 255, 'until': time.time() + 60}, f)
            p.draw(self.m, {}, False)
            with open(os.path.join(d, 'osd_timing')) as f:
                x, y, w, h = map(int, f.read().split()[:4])
            self.assertEqual((x + w / 2, y + h / 2), (960, 540), 'the patch vpin fills')
            with open(os.path.join(d, 'osd'), 'rb') as f:
                f.readline()
                self.assertEqual(f.read(4), bytes([122, 122, 122, 255]))

    def test_system(self):
        self.go('System')
        rows = self.m.rows()
        self.assertIn(('Version', 'info'), [(r[0], r[2]) for r in rows])
        self.go('Restart')
        self.assertEqual(self.m.rows()[self.m.sel][1], vposd.CONFIRM, 'asks; the second OK would restart')
        self.m.move(True)
        self.assertIsNone(self.m.armed, 'moving away disarms it')


@unittest.skipIf(vposd is None, 'Pillow not installed')
class DoorWaitTest(unittest.TestCase):
    """A door to a page its owner has not published: the menu waits for it,
    for the page's pending_s and no longer."""

    def menu(self, pages):
        m = vposd.Menu(FakeApi([]))
        m.ext = {'sym': pages}
        m.open_owner('sym', 'root')
        m.door_wait = {'owner': 'sym', 'target': 'more', 'from': m.page, 'row': 'more', 'until': time.time() + 5}
        return m

    ROOT = {'title': 'Root', 'rows': [{'id': 'more', 'type': 'door', 'label': 'More', 'page': 'more', 'enabled': True}]}
    MORE = {'title': 'More', 'rows': [{'id': 'x', 'type': 'action', 'label': 'X', 'enabled': True}]}

    def test_the_page_comes_in_time(self):
        m = self.menu({'root': self.ROOT})
        m.ext['sym']['more'] = self.MORE
        m.check_pages()
        self.assertEqual(m.page, ('owner', 'sym', 'more'))
        self.assertIsNone(m.door_wait)

    def test_the_page_comes_after_unavailable(self):
        m = self.menu({'root': self.ROOT})
        m.door_wait['until'] = time.time() - 1
        self.assertEqual(m.rows()[0][1], 'Unavailable')
        m.ext['sym']['more'] = self.MORE
        m.check_pages()
        self.assertEqual(m.page, ('owner', 'sym', 'root'), 'the menu is not pulled into a page it gave up on')
        m.change(True)                                 # OK on the door: it is there now
        self.assertEqual(m.page, ('owner', 'sym', 'more'))


class CrashApi(FakeApi):
    """FakeApi with a restart the box made by itself."""
    def __init__(self):
        super().__init__([{'mac': 'AA:BB:CC:DD:EE:FF', 'name': 'r', 'connected': True}])
        self.restart = {'id': '0002-watchdog_reboot', 'reason': 'watchdog_reboot', 'time': 1765682502,
                        'why': 'it stopped responding, and the watchdog restarted it'}

    def call(self, method, path, body=None):
        if path == '/api/restart':
            self.calls.append((method, path))
            return {'restart': self.restart, 'email': 'alexscotti@gmail.com'}
        if path == '/api/restart/dismiss':
            self.calls.append((method, path, body))
            self.restart = None
            return {'restart': None, 'email': 'alexscotti@gmail.com'}
        return super().call(method, path, body)


@unittest.skipIf(vposd is None, 'Pillow not installed')
class CrashPageTest(unittest.TestCase):
    def opened(self, api):
        m = vposd.Menu(api)
        m.page, m.sel, m.top, m.stack = 'main', 0, 0, []
        m.refresh(remote=True)
        m.read_crash()
        m.show_crash_first()
        m.open = True
        return m

    def test_opens_first_once_then_a_row(self):
        api = CrashApi()
        m = self.opened(api)
        self.assertEqual((m.page, m.rows()), ('crash', []), 'its page first, drawn not rows')
        lines = m.crash_lines()
        self.assertTrue(lines[0].startswith('The box restarted itself on '))
        self.assertIn('alexscotti@gmail.com', lines)
        self.assertTrue(any('/#system' in t for t in lines))
        m.back()
        self.assertEqual((m.page, m.open), ('main', True), 'Back: the menu')
        self.assertEqual(m.rows()[0][:3], ('Box restarted itself', 'send logs', 'crash'))
        m.show_crash_first()
        self.assertEqual(m.page, 'main', 'not again by itself')
        m.sel = 0
        m.change(True)
        self.assertEqual(m.page, 'crash', 'the row opens it')
        with tempfile.TemporaryDirectory() as d:
            p = vposd.Painter(d)
            p.draw(m, {}, True)
            with open(os.path.join(d, 'osd'), 'rb') as f:
                x, y, w, h = map(int, f.readline().split())
        self.assertGreater(w * h, 0, 'drawn')
        m.dismiss_crash()
        self.assertIn(('POST', '/api/restart/dismiss', {'id': '0002-watchdog_reboot'}), api.calls)
        self.assertEqual(m.page, 'main')
        self.assertNotIn('crash', [r[2] for r in m.rows()], 'the row goes')

    def test_no_restart_no_page(self):
        api = CrashApi()
        api.restart = None
        m = self.opened(api)
        self.assertEqual(m.page, 'main')
        self.assertEqual(m.rows()[0][0], 'Profile')


@unittest.skipIf(vposd is None, 'Pillow not installed')
class DashboardModelTest(unittest.TestCase):
    def status(self, **kw):
        st = {'input': {'present': True, 'width': 3840, 'height': 2160, 'rate': 23.976, 'eotf': 'PQ',
                        'colour_format': 'YUV422', 'depth': 12},
              'output': {'mode': '2160p24hz', 'colour_format': 'YUV422', 'depth': 12, 'signal': 'SDR'},
              'lookahead': {'frames': 2, 'ms': 83}, 'engine_running': True,
              'engine': {'smoothed_peak_nits': 850.4, 'frame_peak_nits': 900, 'frame_avg_nits': 12.34,
                         'display_peak': 200, 'fps': 23.976, 'lost': 1,
                         'hist': [500] + [(k % 7) * 100 for k in range(1, 128)],
                         'lut_in_nits': [0, 0.1, 1, 100, 10000], 'lut_out': [0, 0.001, 0.01, 0.5, 1.0]}}
        st.update(kw)
        return st

    def test_the_source_is_named_and_a_player_that_follows_the_box_reads_paired(self):
        st = self.status()
        st['input'] = dict(st['input'], source={'vendor': 'Broadcom', 'product': 'Videocore', 'type': 9,
                                                'paired': False, 'player': None})
        self.assertIn(('Source', 'Broadcom Videocore'), vposd.dashboard_model(st, 'Film')['sections'][0][1])
        st['input']['source'] = {'vendor': 'Symphony', 'product': 'CE-0123456789ab', 'type': 0,
                                 'paired': True, 'player': 'Symphony CoreELEC'}
        self.assertIn(('Source', 'Symphony CoreELEC, paired'), vposd.dashboard_model(st, 'Film')['sections'][0][1])
        st['input']['source'] = None
        self.assertNotIn('Source', [k for k, _ in vposd.dashboard_model(st, 'Film')['sections'][0][1]])
        self.assertEqual(vposd.source_text({'paired': True, 'product': 'CE-1'}), 'CE-1, paired')

        m = vposd.dashboard_model(self.status(), 'Film')
        self.assertEqual(m['sections'][0], ('Input', [('HDR format', 'HDR10'), ('Signal', '3840x2160 23.976 Hz'),
                                                      ('Format', 'YUV422, 12-bit')]))
        named = lambda **kw: vposd.hdr_format(dict({'eotf': 'PQ'}, **kw))
        self.assertEqual([named(), named(hdr10plus=True), named(dolby_vision=True),
                          named(dolby_vision=True, lldv=True), named(eotf='HLG'), named(eotf='SDR')],
                         ['HDR10', 'HDR10+', 'Dolby Vision', 'Dolby Vision low latency', 'HLG', 'SDR'])
        self.assertIn(('Picture delay', '83 ms (look-ahead)'), m['sections'][1][1])
        self.assertEqual(m['tiles'][:2], [('Profile', 'Film'), ('Measured peak', '850 nits')])
        self.assertIn(('Frame average', '12 nits'), m['tiles'])
        self.assertEqual(m['notice'], '')

    def test_charts_are_placed_in_the_plot(self):
        hist, curve = vposd.dashboard_model(self.status(), 'Film')['charts']
        self.assertTrue(all(b[0] > 0 for b in hist['bars']), 'black (bin 0) is left out')
        self.assertTrue(all(0 <= v <= 1 for b in hist['bars'] for v in b))
        self.assertTrue(0.5 < max(b[2] for b in hist['bars']) <= 1, 'the scale is the next 2 % up')
        self.assertEqual(len(curve['points']), 4, '0 nits has no place on a PQ axis')
        self.assertAlmostEqual(curve['points'][-1][0], 1.0)
        self.assertAlmostEqual(vposd.pq(100), 0.5081, places=3)
        self.assertEqual([t[1] for t in curve['x_ticks']], ['0.1', '1', '10', '100', '1k', '10k'])

    def test_notices(self):
        m = vposd.dashboard_model(self.status(input={'present': False}, engine_running=False), 'Film')
        self.assertEqual((m['notice'], m['charts']), ('No input signal', []))
        m = vposd.dashboard_model(self.status(engine_running=False), 'Film')
        self.assertIn('not running', m['notice'])
        m = vposd.dashboard_model(self.status(processing='bypass', compare_s=12.2), 'Film')
        self.assertEqual(m['notice'], 'Bypassed for 13 s (Compare)')


@unittest.skipIf(vposd is None, 'Pillow not installed')
class LayoutTest(unittest.TestCase):
    """message_box, with a font where every character is 10 px wide."""
    measure = staticmethod(lambda t, font: 10 * len(t))

    def area(self, **kw):
        a = vpapi.osd_area('t', kw)
        return a

    def test_top_left_inside_the_picture(self):
        m = dict(self.area(padding=10, x=1, y=2), text='abcde')
        x0, y0, x1, y1, lines = vposd.message_box(m, (0, 140, 1920, 940), 1, self.measure, None)
        self.assertEqual((x0, y0), (19.2, 140 + 16))
        self.assertEqual(x1 - x0, 50 + 20, 'as wide as the text')
        self.assertEqual(lines[0][0], x0 + 10)

    def test_bottom_right_and_centre(self):
        m = dict(self.area(anchor='bottom-right', x=0, y=0, padding=0, font_size=40), text='ab')
        x0, y0, x1, y1, _ = vposd.message_box(m, (0, 0, 1000, 500), 1, self.measure, None)
        self.assertEqual((x1, y1), (1000, 500))
        m = dict(self.area(anchor='center', padding=0, width=50, align='right'), text='ab')
        x0, y0, x1, y1, lines = vposd.message_box(m, (0, 0, 1000, 500), 1, self.measure, None)
        self.assertEqual((x0, x1), (250, 750), 'fixed width, centred')
        self.assertEqual(lines[0][0], 750 - 20, 'text right-aligned in it')

    def test_wrap_and_cut(self):
        m = dict(self.area(width=10, padding=0, lines=2), text='one two three four five six')
        _, _, _, _, lines = vposd.message_box(m, (0, 0, 1000, 500), 1, self.measure, None)
        self.assertEqual([t for _, _, t in lines], ['one two', 'three f...'])
        m = dict(self.area(lines=3), text='a\nb')
        self.assertEqual([t for _, _, t in vposd.message_box(m, (0, 0, 1000, 500), 1, self.measure, None)[4]],
                         ['a', 'b'], 'a line break of its own')
        m = dict(self.area(), text='-32.5dB   2.39:1')
        self.assertEqual(vposd.message_box(m, (0, 0, 1000, 500), 1, self.measure, None)[4][0][2],
                         '-32.5dB   2.39:1', 'spacing kept')

    def test_scales_with_the_output(self):
        m = dict(self.area(padding=10, font_size=40), text='x')
        a = vposd.message_box(m, (0, 0, 1920, 1080), 1, self.measure, None)
        b = vposd.message_box(m, (0, 0, 3840, 2160), 2, self.measure, None)
        self.assertEqual(b[3] - b[1], 2 * (a[3] - a[1]))


@unittest.skipIf(vposd is None, 'Pillow not installed')
class KeyDeviceScanTest(unittest.TestCase):
    """A Bluetooth remote's device appears only once its first connection after boot is set
    up; the next press must reach the menu, not wait out the 2 s rescan (lost a press)."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.devices = {}
        self.orig = (vposd.input_devices, vposd.Keys.DEV_DIR)
        vposd.input_devices = lambda: dict(self.devices)
        vposd.Keys.DEV_DIR = self.dir

    def tearDown(self):
        vposd.input_devices, vposd.Keys.DEV_DIR = self.orig

    def add(self, name):
        path = os.path.join(self.dir, name)
        open(path, 'w').close()
        self.devices[path] = name
        st = os.stat(self.dir)                       # make the mtime step even on coarse clocks
        os.utime(self.dir, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        return path

    def test_new_device_opened_without_waiting(self):
        k = vposd.Keys()
        ir = self.add('event7')
        k.scan()
        self.assertIn(ir, k.fds)
        bt = self.add('event8')
        k.scan()                                      # well inside 2 s of the last scan
        self.assertIn(bt, k.fds)

    def test_unchanged_dir_is_not_rescanned(self):
        k = vposd.Keys()
        k.scan()
        self.devices['/nonexistent/event9'] = 'ghost'  # listed but dir unchanged
        calls = []
        vposd.input_devices = lambda: calls.append(1) or dict(self.devices)
        k.scan()
        self.assertEqual(calls, [])

    def test_unopenable_device_is_retried(self):
        k = vposd.Keys()
        self.devices[os.path.join(self.dir, 'event9')] = 'late'   # listed, node not there yet
        k.scan()
        self.assertEqual(k.fds, {})
        open(os.path.join(self.dir, 'event9'), 'w').close()
        k.scan()
        self.assertEqual(list(k.names.values()), ['late'])


if __name__ == '__main__':
    unittest.main(verbosity=1)
