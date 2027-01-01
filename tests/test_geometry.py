#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for the picture placement (crop, window, stretch): vpapi's Geometry,
/api/geometry, the Screen (/api/screen: screen ratio, image shift, anamorphic
lens, for the aspect ratio a controller sets or the box detects) and the scaling and 3D settings' kernel writes. vpin
applies the placement (the video layer); that part is checked on the box.

  python3 tests/test_geometry.py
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


class GeometryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = os.path.join(self.tmp.name, 'settings')
        self.run = os.path.join(self.tmp.name, 'run')

    def tearDown(self):
        self.tmp.cleanup()

    def run_file(self):
        with open(os.path.join(self.run, 'geometry')) as f:
            return f.read().split()

    def test_default_is_untouched(self):
        g = vpapi.Geometry(self.settings, self.run)
        self.assertEqual((g.view()['shift'], g.view()['zoom'], g.view()['source']), (0.0, 1.0, 'manual'))
        self.assertEqual(self.run_file(), 'crop 0.0 0.0 0.0 0.0 window 0.0 0.0 1.0 1.0 stretch 1'.split())

    def test_crop(self):
        g = vpapi.Geometry(self.settings, self.run)
        g.set({'crop': {'top': 0.02, 'bottom': 0.02}})
        g.set({'crop': {'left': 0.01}})                    # edges given are changed, the rest kept
        self.assertEqual(g.view()['crop'], {'top': 0.02, 'left': 0.01, 'bottom': 0.02, 'right': 0.0})
        self.assertEqual(self.run_file()[:5], ['crop', '0.02', '0.01', '0.02', '0.0'])
        self.assertEqual(vpapi.Geometry(self.settings, self.run).view()['manual']['crop']['left'], 0.01)
        for bad in ({'crop': {'top': 0.3}}, {'crop': {'middle': 0.1}}, {'crop': {'top': -0.1}}):
            with self.assertRaises(ValueError):
                g.set(bad)

    def test_set_keep_and_restart(self):
        g = vpapi.Geometry(self.settings, self.run)
        g.set({'shift': 0.096})
        g.set({'zoom': 0.97})                       # one at a time is fine
        self.assertEqual((g.view()['shift'], g.view()['zoom']), (0.096, 0.97))
        self.assertEqual(self.run_file()[6:10], ['0.015', '0.111', '0.97', '0.97'])
        m = vpapi.Geometry(self.settings, self.run).view()['manual']
        self.assertEqual((m['shift'], m['zoom']), (0.096, 0.97), 'kept across a restart')
        g.set_auto(vpapi.placement(window=vpapi.window_for(0.05, 1.0)))
        self.assertEqual((g.view()['shift'], g.view()['source']), (0.05, 'screen'), 'the screen takes precedence')
        g.set_auto(None)
        self.assertEqual((g.view()['shift'], g.view()['source']), (0.096, 'manual'), 'and hands back')

    def test_refused(self):
        g = vpapi.Geometry(self.settings, self.run)
        for bad in ({'shift': 0.6}, {'zoom': 0.4}, {'zoom': 1.2}, {'shift': 'down'}, {'shift': True}):
            with self.assertRaises(ValueError):
                g.set(bad)
        self.assertEqual((g.view()['manual']['shift'], g.view()['manual']['zoom']), (0.0, 1.0), 'nothing changed')

    def test_api(self):
        srv = vpapi.Server(('127.0.0.1', 0), vpapi.Handler)
        srv.geometry = vpapi.Geometry(self.settings, self.run)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]

        def call(method, body=None):
            req = urllib.request.Request(f'http://127.0.0.1:{port}/api/geometry', method=method,
                                         data=json.dumps(body).encode() if body is not None else None)
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read())
        try:
            code, v = call('PUT', {'shift': -0.05, 'zoom': 0.97})
            self.assertEqual((code, v['shift'], v['zoom']), (200, -0.05, 0.97))
            m = call('GET')[1]['manual']
            self.assertEqual((m['shift'], m['zoom']), (-0.05, 0.97))
            self.assertEqual(call('PUT', {'shift': 2})[0], 400)
        finally:
            srv.shutdown()
            srv.server_close()


class ScreenTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.tm = os.path.join(d, 'tonemap')
        os.makedirs(self.tm)
        self.store = vpapi.Store(os.path.join(d, 'settings.json'), os.path.join(d, 'run'),
                                 kernel_params=os.path.join(d, 'params'), tonemap_params=self.tm)
        self.geo = vpapi.Geometry(d, os.path.join(d, 'run'))
        self.screen = vpapi.Screen(self.store, self.geo)

    def tearDown(self):
        self.tmp.cleanup()

    def mode(self, mode='ratio', **kw):
        self.store.change(lambda d: d['processor'].update(screen_mode=mode, **kw))

    def shift(self, st):
        x, y, w, h = st['placement']['window']
        return y + h / 2 - 0.5

    def old_shift(self, picture, reference, align, trim_pct=0, zoom_pct=100):
        """The old Image Shift mode's shift: the picture's lower (upper) edge,
        zoomed, on the reference picture's, plus the trim."""
        h = lambda r: 1.0 if abs(r / (16 / 9) - 1) < 0.01 else min(1.0, (16 / 9) / r)
        hp = h(picture) * zoom_pct / 100
        edge = (h(reference) - hp) / 2
        return (edge if align == 'bottom' else -edge) + trim_pct / 100 * hp

    def test_refreshes_do_not_cross(self):
        # GET /api/screen reads the settings, a change turns the Screen off, and
        # only then does the first one hand its placement on: the change's is last
        self.mode('ratio', screen_ratio=2.4)
        self.screen.set_client({'picture_ratio': 2.39})
        self.assertIsNotNone(self.geo.auto)
        inside, go, state = threading.Event(), threading.Event(), self.screen.state

        def slow_state():
            st = state()
            if not inside.is_set():
                inside.set()
                go.wait(5)
            return st
        self.screen.state = slow_state
        first = threading.Thread(target=self.screen.refresh)
        first.start()
        self.assertTrue(inside.wait(5))
        self.mode('off')
        second = threading.Thread(target=self.screen.refresh)
        second.start()
        time.sleep(0.2)
        go.set()
        first.join(5)
        second.join(5)
        self.assertIsNone(self.geo.auto, 'the Screen is off: no placement of the earlier state left')

    def test_shift_is_the_old_image_shift(self):
        for picture, ref, align, trim, zoom in ((2.39, 1.9, 'bottom', 0, 100), (2.39, 1.78, 'top', 0, 100),
                                                (1.78, 1.78, 'bottom', 0, 100), (1.78, 1.78, 'bottom', 0, 97),
                                                (2.39, 1.9, 'bottom', 0.5, 100), (1.78, 2.39, 'bottom', 0, 100),
                                                (2.76, 2.39, 'top', -1, 95)):
            self.mode(screen_ratio=ref, screen_shift=align, screen_narrower='full',
                      screen_trim=trim, screen_zoom=zoom)
            self.screen.set_client({'picture_ratio': picture})
            st = self.screen.state()
            self.assertAlmostEqual(self.shift(st), self.old_shift(picture, ref, align, trim, zoom), places=4,
                                   msg=f'{picture} on {ref} {align} trim {trim} zoom {zoom}')
            x, y, w, h = st['placement']['window']
            self.assertAlmostEqual(w * (16 / 9) / h, max(picture, 16 / 9) if picture > 1.8 else 16 / 9,
                                   places=2, msg='never distorted')

    def test_off_leaves_the_manual_geometry(self):
        self.mode('off', screen_shift='bottom', screen_zoom=95)         # a controller's own placement
        self.screen.set_client({'picture_ratio': 2.39})
        self.assertIsNone(self.screen.state()['placement'])
        self.assertEqual(self.geo.view()['source'], 'manual')

    def test_no_ratio_set_is_the_whole_frame(self):
        self.mode()
        st = self.screen.state()
        self.assertEqual((st['source'], self.shift(st)), ('frame', 0.0))

    def test_controller_ratio(self):
        self.mode(screen_ratio=1.9, screen_shift='bottom')
        v = self.screen.set_client({'picture_ratio': 2.39})
        self.assertEqual(v['source'], 'controller')
        self.assertAlmostEqual(v['geometry']['shift'], ((16 / 9) / 1.9 - (16 / 9) / 2.39) / 2, places=4)
        with self.assertRaises(ValueError):
            self.screen.set_client({'picture_ratio': 7})
        self.assertEqual(self.screen.set_client({'picture_ratio': None})['source'], 'frame')

    def test_anamorphic(self):
        self.mode('anamorphic', screen_lens=1.33)
        self.screen.set_client({'picture_ratio': 2.39})
        pl = self.screen.state()['placement']
        c = (1 - (16 / 9) / 2.39) / 2
        self.assertAlmostEqual(pl['crop'][0], c, places=4)
        self.assertEqual((pl['crop'][1], pl['crop'][3]), (0, 0))
        x, y, w, h = pl['window']
        # the window's real shape through the lens equals the shown input's
        self.assertAlmostEqual(1.33 * w * (16 / 9) / h, (16 / 9) / (1 - 2 * c), places=3)
        self.assertAlmostEqual(max(w, h), 1.0)
        self.screen.set_client({'picture_ratio': 16 / 9})
        x, y, w, h = self.screen.state()['placement']['window']
        self.assertAlmostEqual(w, 1 / 1.33, places=4)               # 16:9 on a 2.37 screen: pillarboxed
        self.assertAlmostEqual(h, 1.0, places=4)

    def test_ratio_16x9_screen_stretch_and_panorama(self):
        self.mode('ratio', screen_ratio=1.78, screen_narrower='stretch')
        self.screen.set_client({'picture_ratio': 4 / 3})
        pl = self.screen.state()['placement']
        self.assertAlmostEqual(pl['crop'][1], (1 - 0.75) / 2, places=4)
        self.assertEqual((pl['window'], pl['stretch']), ([0, 0, 1, 1], 1))
        self.mode('ratio', screen_narrower='panorama')
        self.assertEqual(self.screen.state()['placement']['stretch'], 4)
        self.mode('ratio', screen_narrower='pillarbox')
        pl = self.screen.state()['placement']
        self.assertEqual(pl['window'], [0.125, 0, 0.75, 1])         # as it came
        self.screen.set_client({'picture_ratio': 2.39})                 # letterbox: as it came
        pl = self.screen.state()['placement']
        c = (1 - (16 / 9) / 2.39) / 2
        self.assertAlmostEqual(pl['window'][1], c, places=4)
        self.assertAlmostEqual(pl['crop'][0], c, places=4)

    def band(self, s):
        hb = (16 / 9) / s
        return (1 - hb) / 2, hb

    def test_ratio_wide_screen(self):
        y0, hb = self.band(2.4)
        self.mode('ratio', screen_ratio=2.4)                            # pillarbox, the default
        pl = self.screen.state()['placement']                           # no ratio: the 16:9 frame
        x, y, w, h = pl['window']
        self.assertEqual((pl['crop'], pl['stretch']), ([0, 0, 0, 0], 1))
        self.assertAlmostEqual(y, y0, places=4)
        self.assertAlmostEqual(h, hb, places=4)
        self.assertAlmostEqual(w * (16 / 9) / h, 16 / 9, places=3)    # undistorted
        self.assertAlmostEqual(x + w / 2, 0.5)
        self.screen.set_client({'picture_ratio': 2.4})                  # the screen's: as it came
        x, y, w, h = self.screen.state()['placement']['window']
        self.assertEqual([round(v, 4) for v in (x, y, w, h)], [0, round(y0, 4), 1, round(hb, 4)])
        self.screen.set_client({'picture_ratio': 2.76})                 # wider: letterboxed in the band
        x, y, w, h = self.screen.state()['placement']['window']
        self.assertAlmostEqual(h, (16 / 9) / 2.76, places=4)
        self.assertAlmostEqual(y + h / 2, 0.5)
        self.screen.set_client({'picture_ratio': 1.85})
        self.mode('ratio', screen_narrower='stretch')
        pl = self.screen.state()['placement']
        self.assertEqual([round(v, 4) for v in pl['window']], [0, round(y0, 4), 1, round(hb, 4)])
        self.assertAlmostEqual(pl['crop'][0], (1 - (16 / 9) / 1.85) / 2, places=4)
        self.mode('ratio', screen_narrower='zoom')
        pl = self.screen.state()['placement']
        self.assertEqual([round(v, 4) for v in pl['window']], [0, round(y0, 4), 1, round(hb, 4)])
        kept = 1 - pl['crop'][0] - pl['crop'][2]
        self.assertAlmostEqual((16 / 9) / kept, 2.4, places=3)          # the middle 2.40 of it
        self.screen.set_client({'picture_ratio': 4 / 3})
        pl = self.screen.state()['placement']
        kept_w, kept_h = 1 - 2 * pl['crop'][1], 1 - 2 * pl['crop'][0]
        self.assertAlmostEqual(kept_w / kept_h * 16 / 9, 2.4, places=3)

    def test_shift_bottom_on_a_ratio_screen(self):
        y0, hb = self.band(2.4)
        self.mode('ratio', screen_ratio=2.4, screen_shift='bottom')
        self.screen.set_client({'picture_ratio': 2.76})
        st = self.screen.state()
        x, y, w, h = st['placement']['window']
        self.assertAlmostEqual(y + h, y0 + hb, places=4)                 # on the screen's lower edge
        hp = (16 / 9) / 2.76                                             # the controller's own shift
        self.assertAlmostEqual(self.shift(st), (hb - hp) / 2, places=4)  # to a 2.40 base picture
        self.assertEqual(w, 1.0)
        for r in (2.4, 2.39, 16 / 9, 4 / 3):                             # the screen's height or near it,
            self.screen.set_client({'picture_ratio': r})                 # pillarboxed: on the edge too
            x, y, w, h = self.screen.state()['placement']['window']
            self.assertAlmostEqual(y + h, y0 + hb, places=4, msg=r)
        self.mode('ratio', screen_shift='off')
        self.screen.set_client({'picture_ratio': 2.76})
        self.assertAlmostEqual(self.shift(self.screen.state()), 0, places=4)
        self.mode('anamorphic', screen_lens=1.33, screen_shift='bottom', screen_zoom=97)
        x, y, w, h = self.screen.state()['placement']['window']
        self.assertAlmostEqual(y + h, 1.0, places=4)                     # the screen's own lower edge
        self.assertAlmostEqual(w, 0.97, places=4)

    def test_anamorphic_narrower(self):
        self.mode('anamorphic', screen_lens=1.33, screen_narrower='stretch')
        pl = self.screen.state()['placement']                           # 16:9 on a 2.37 screen
        self.assertEqual(pl['window'], [0, 0, 1, 1])
        self.mode('anamorphic', screen_narrower='zoom')
        pl = self.screen.state()['placement']
        kept = 1 - pl['crop'][0] - pl['crop'][2]
        self.assertAlmostEqual(pl['window'][2], 1.0)
        self.assertAlmostEqual(kept, 1 / 1.33, places=3)

    def test_detected_ratio(self):
        self.mode('ratio', screen_ratio=2.4, screen_narrower='stretch')
        self.screen.follow_aspect({'state': 'detected', 'ratio': 1.85})
        st = self.screen.state()
        self.assertEqual((st['source'], st['picture_ratio']), ('detected', 1.85))
        self.assertEqual(self.geo.view()['source'], 'screen')
        self.assertGreater(self.geo.view()['crop']['top'], 0)
        self.screen.follow_aspect({'state': 'cropped', 'ratio': None})   # the Screen's own crop: kept
        self.assertEqual(self.screen.state()['source'], 'detected')
        self.screen.set_client({'picture_ratio': 2.39})                  # a controller's wins
        self.assertEqual(self.screen.state()['source'], 'controller')
        self.screen.set_client({'picture_ratio': None})
        self.screen.follow_aspect({'state': 'searching', 'ratio': None})
        self.assertEqual(self.screen.state()['source'], 'frame')

    def test_measure_follows_the_profile_only(self):
        with open(os.path.join(self.tm, 'window_mode'), 'w') as f:
            f.write('1\n')
        self.mode()
        self.store.change(lambda d: d['profiles'][0].update(measure='frame'))
        with open(os.path.join(self.tm, 'window_mode')) as f:
            self.assertEqual(f.read().strip(), '4', 'the whole frame, the bars still found')


class PanelTest(unittest.TestCase):
    """A 17:9 panel (a 4096 x 2160 projector panel): the Screen in the panel's
    fractions, Balanced, the whole frame for a controller's menus, and the 3D
    shift. The rig this was made for: a 1.78 screen masked to the panel's
    1.90, the lens zoomed so the 4096 columns fill its width, every picture's
    lower edge on the panel's."""
    P = 4096 / 2160

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.run = os.path.join(d, 'run')
        self.store = vpapi.Store(os.path.join(d, 'settings.json'), self.run,
                                 kernel_params=os.path.join(d, 'params'), tonemap_params=os.path.join(d, 'tm'))
        self.geo = vpapi.Geometry(d, self.run)
        self.screen = vpapi.Screen(self.store, self.geo, self.run)
        self.store.on_change = self.screen.refresh

    def tearDown(self):
        self.tmp.cleanup()

    def set(self, **kw):
        self.store.change(lambda d: d['processor'].update(**kw))

    def masked_panel(self, **kw):
        self.set(screen_panel='17:9', screen_mode='ratio', screen_ratio=1.9, screen_shift='bottom', **kw)

    def win(self, ratio=None):
        if ratio is not None:
            self.screen.set_client({'picture_ratio': ratio})
        return self.screen.state()['placement']

    def run_line(self):
        with open(os.path.join(self.run, 'geometry')) as f:
            return f.read().split()

    def near(self, got, want):
        for g, w in zip(got, want):
            self.assertAlmostEqual(g, w, places=4, msg=f'{got} != {want}')

    def test_default_panel_is_16x9_and_unchanged(self):
        self.assertEqual(self.store.data['processor']['screen_panel'], '16:9')
        self.screen.refresh()
        self.assertEqual(self.run_line(), 'crop 0.0 0.0 0.0 0.0 window 0.0 0.0 1.0 1.0 stretch 1'.split())
        with open(os.path.join(self.run, 'panel')) as f:
            self.assertEqual(f.read(), '16:9\n')

    def test_manual_on_17x9_is_the_frame_1to1(self):
        self.set(screen_panel='17:9')
        k = (16 / 9) / self.P
        line = self.run_line()
        self.assertEqual(line[:6], 'crop 0.0 0.0 0.0 0.0 window'.split())
        self.assertAlmostEqual(float(line[6]), (1 - k) / 2, places=4)
        self.assertAlmostEqual(float(line[8]), k, places=4)            # 3840 of 4096: not stretched
        self.assertEqual((line[7], line[9]), ('0.0', '1.0'))
        self.assertEqual(line[12:14], ['panel', str(round(self.P, 6))])
        with open(os.path.join(self.run, 'panel')) as f:
            self.assertEqual(f.read(), '17:9\n')
        self.geo.set({'shift': 0.05})                                   # still the 16:9 frame's fractions
        self.assertAlmostEqual(self.geo.view()['shift'], 0.05, places=4)

    def test_scope_fills_the_4096_width_on_the_lower_edge(self):
        self.masked_panel()
        for r in (1.9, 2.0, 2.2, 2.35, 2.39, 2.76):
            x, y, w, h = self.win(r)['window']
            self.assertAlmostEqual(w, 1.0, places=4, msg=r)             # all 4096 columns
            self.assertAlmostEqual(h, min(1.0, self.P / r), places=3, msg=r)
            self.assertAlmostEqual(y + h, 1.0, places=4, msg=r)          # the lower edge on the panel's
        # what the JVC's Zoom did: the 16:9 frame 4096 x 2304, 72 rows cut top and bottom
        pl = self.win(2.39)
        rows = pl['window'][3] * 2160
        self.assertAlmostEqual(rows, 2160 * self.P / 2.39, places=0)

    def test_narrower_on_the_1_90_screen(self):
        k = (16 / 9) / self.P
        self.masked_panel(screen_narrower='pillarbox')
        self.near(self.win(16 / 9)['window'], [(1 - k) / 2, 0, k, 1])
        x, y, w, h = self.win(1.85)['window']                           # full height, 3995 wide: no crop
        self.assertAlmostEqual(h, 1.0, places=4)
        self.assertAlmostEqual(w * 4096, 1.85 * 2160, delta=2)
        self.masked_panel(screen_narrower='zoom')                            # Cropped: the JVC's Zoom
        pl = self.win(16 / 9)
        self.assertEqual([round(v, 4) for v in pl['window']], [0, 0, 1, 1])
        self.assertAlmostEqual(pl['crop'][0], 72 / 2304, places=4)
        self.masked_panel(screen_narrower='balanced', screen_balanced=97)    # Balanced
        pl = self.win(16 / 9)
        x, y, w, h = pl['window']
        self.assertAlmostEqual(w, 0.97, places=4)                        # ~1.5 % black each side
        self.assertAlmostEqual(h, 1.0, places=4)
        self.assertAlmostEqual(pl['crop'][0], (1 - 1 / (self.P / (16 / 9) * 0.97)) / 2, places=4)
        self.assertGreater(pl['crop'][0], 0.015)                          # ~1.7 % cut top and bottom
        self.assertAlmostEqual(w * self.P / h, (16 / 9) / (1 - 2 * pl['crop'][0]), places=3, msg='undistorted')
        x, y, w, h = self.win(1.85)['window']                           # 1.85 fits the height shrunk:
        self.assertAlmostEqual(h, 1.0, places=4)                         # never smaller than pillarboxed
        self.assertAlmostEqual(w * 4096, 1.85 * 2160, delta=2)
        self.masked_panel(screen_narrower='balanced', screen_balanced=90)    # small enough to show it all:
        pl = self.win(16 / 9)                                            # pillarboxed
        self.assertEqual(pl['crop'][0], 0)
        self.near(pl['window'], [(1 - (16 / 9) / self.P) / 2, 0, (16 / 9) / self.P, 1])

    def test_whole_frame_for_a_controllers_menus(self):
        k = (16 / 9) / self.P
        self.masked_panel(screen_narrower='zoom')
        self.screen.set_client({'picture_ratio': 2.39})
        v = self.screen.set_client({'whole_frame': True})
        self.assertEqual((v['source'], v['whole_frame']), ('whole_frame', True))
        pl = self.screen.state()['placement']
        self.assertEqual(pl['crop'], [0, 0, 0, 0])                       # never cropped
        self.near(pl['window'], [(1 - k) / 2, 0, k, 1])
        self.assertEqual(self.screen.placements(), [], 'one placement for every frame')
        v = self.screen.set_client({'whole_frame': False})
        self.assertEqual((v['source'], v['picture_ratio']), ('controller', 2.39), 'the ratio kept')
        with self.assertRaises(ValueError):
            self.screen.set_client({'whole_frame': 1})
        with self.assertRaises(ValueError):
            self.screen.set_client({})

    def test_3d_shift(self):
        self.masked_panel()
        for r in (2.39, 2.35, 1.85):
            pl = self.win(r)
            bar = (1 - (16 / 9) / r) / 2
            self.assertAlmostEqual(pl['shift3d'], bar, places=4, msg=r)  # line for line, lower edge on the panel's
        self.assertEqual(self.win(16 / 9)['shift3d'], 0)
        self.screen.set_client({'whole_frame': True})
        self.assertEqual(self.screen.state()['placement']['shift3d'], 0)
        self.screen.set_client({'whole_frame': False})
        self.set(screen_shift='off')
        self.assertEqual(self.win(2.39)['shift3d'], 0)
        self.set(screen_panel='16:9', screen_ratio=2.4, screen_shift='bottom')   # a 2.40 band of a 16:9 panel
        hb = (16 / 9) / 2.4
        bar = (1 - (16 / 9) / 2.76) / 2
        self.assertAlmostEqual(self.win(2.76)['shift3d'], (1 + hb) / 2 - (1 - bar), places=4)
        self.assertIn('shift3d', self.run_line())

    def test_3d_film_found_by_its_bars_is_shifted(self):
        # A frame packed 3D film (issue 2026-12-26): a 1.78 screen, Image
        # Shift Bottom, no controller. tonemap.ko reports the first eye's bars
        # at the eye's size; no look-ahead ratio for 3D frames (aspect_now 0).
        self.set(screen_mode='ratio', screen_ratio=1.78, screen_shift='bottom')
        self.tm = os.path.join(self.tmp.name, 'tm')
        os.makedirs(self.tm, exist_ok=True)
        aspect = vpapi.Aspect(tonemap_params=self.tm)
        for k, v in (('aspect_hold', '24'), ('aspect_now', '0 0 0'), ('in_state', 'found 1920x1080'),
                     ('in_bars', '138 137 0 0 1920x1080')):
            with open(os.path.join(self.tm, k), 'w') as f:
                f.write(v + '\n')
        for t in range(8):
            with open(os.path.join(self.tm, 'in_cycles'), 'w') as f:
                f.write(f'{t + 1}\n')
            self.screen.follow_aspect(aspect.update(now=100 + t))
        st = self.screen.state()
        self.assertEqual((st['source'], st['picture_ratio']), ('detected', 2.39))
        self.assertAlmostEqual(st['placement']['shift3d'], (1 - (16 / 9) / 2.39) / 2, places=4)

    def film_then_menu(self, playing, film_3d=True):
        """A 2.39 film, then a 1080p menu the player draws inside `visible`
        (Kodi, paired). Returns (the ratio in the film, the Screen's state at
        the end, the menu's bars at the end)."""
        self.set(screen_mode='ratio', screen_ratio=1.78, screen_shift='bottom')
        self.tm = os.path.join(self.tmp.name, 'tm')
        os.makedirs(self.tm, exist_ok=True)
        aspect = vpapi.Aspect(tonemap_params=self.tm)
        cycle = 0

        def second(t, b, packed):
            nonlocal cycle
            cycle += 1
            for k, v in (('aspect_hold', '4'), ('aspect_now', '0 0 0'), ('in_state', 'found 1920x1080'),
                         ('in_bars', f'{t} {b} 0 0 1920x1080'), ('in_cycles', str(cycle)),
                         ('in_eye', '1080' if packed else '0')):
                with open(os.path.join(self.tm, k), 'w') as f:
                    f.write(v + '\n')
            self.screen.follow_aspect(aspect.update(now=100 + cycle))
            return vpapi.visible_rect(self.screen.state()['placement'], frame_packing=packed)
        self.screen.follow_source(True)
        for _ in range(10):
            second(138, 138, film_3d)
        film = self.screen.state()['picture_ratio']
        self.screen.follow_source(playing)
        # the menu is first drawn in the band the film had
        vis = vpapi.visible_rect(self.screen.state()['placement'])
        for _ in range(30):
            top = round(vis['y'] * 1080)
            bottom = 1080 - round((vis['y'] + vis['height']) * 1080)
            vis = second(top, bottom, False)
        return film, self.screen.state(), (top, bottom)

    def test_a_menu_drawn_in_the_films_band_does_not_keep_its_ratio(self):
        # a user's report, 2026-12-31: back from a 2.39 3D film Kodi's menu
        # stayed at 2.39, too low on the screen (Image Shift Bottom)
        for film_3d in (True, False):
            film, st, bars = self.film_then_menu(False, film_3d=film_3d)
            self.assertEqual(film, 2.39)
            self.assertEqual((st['source'], st['picture_ratio'], bars), ('player_menus', 1.778, (0, 0)), film_3d)
            self.assertEqual(self.screen.placements(), [], 'no frame is placed as a film\'s')
        self.screen.follow_source(True)
        self.assertNotEqual(self.screen.state()['source'], 'player_menus', 'the next film: its own ratio')
        self.screen.follow_source(False)
        self.screen.set_client({'picture_ratio': 2.0})
        self.assertEqual(self.screen.state()['source'], 'controller', 'a controller\'s ratio comes first')

    def test_from_3d_to_2d_the_ratio_is_searched_again(self):
        # a player that says nothing of what it plays, its menu a whole frame:
        # the 3D film's ratio goes with the 3D picture, at the same frame size
        self.tm = os.path.join(self.tmp.name, 'tm')
        os.makedirs(self.tm, exist_ok=True)
        aspect = vpapi.Aspect(tonemap_params=self.tm)

        def second(n, bars, eye):
            for k, v in (('in_state', 'found 1920x1080'), ('in_bars', f'{bars} 1920x1080'), ('in_cycles', str(n)),
                         ('in_eye', eye)):
                with open(os.path.join(self.tm, k), 'w') as f:
                    f.write(v + '\n')
            return aspect.update(now=100 + n)
        for n in range(8):
            st = second(n, '138 138 0 0', '1080')
        self.assertEqual((st['state'], st['ratio']), ('detected', 2.39))
        self.assertEqual(second(8, '0 0 0 0', '0')['state'], 'searching')
        for n in range(9, 15):
            st = second(n, '0 0 0 0', '0')
        self.assertEqual((st['state'], st['ratio']), ('detected', 1.78))

    def test_follow_wider_for_a_mixed_film(self):
        # a film mixing 1.78 and scope: the controller says 1.78 (Balanced), and
        # the frames found wider are placed as their own ratio: the ones as wide
        # as the 1.9 screen full width, with the lower edge on the screen's
        # (Shift bottom)
        self.masked_panel(screen_narrower='balanced', screen_balanced=97)
        base = self.win(16 / 9)
        self.assertEqual(self.screen.placements(), [], 'a controller\'s ratio alone: one placement')
        v = self.screen.set_client({'follow_wider': True})
        self.assertEqual((v['source'], v['follow_wider']), ('controller', True))
        self.assertEqual(self.screen.state()['placement'], base, 'every other frame: the controller\'s')
        pl = self.screen.placements()
        self.assertEqual([r for r, _ in pl], [1.85, 1.9, 2.0, 2.2, 2.35, 2.39, 2.4, 2.55, 2.76], 'wider than 1.78')
        proc = self.store.data['processor']
        for r, q in pl:
            self.assertEqual(q, vpapi.screen_placement('ratio', r, proc), r)
            x, y, w, h = q['window']
            if r >= 1.9:
                self.assertAlmostEqual(w, 1.0, places=4, msg=r)           # the screen's width
                self.assertAlmostEqual(y + h, 1.0, places=4, msg=r)       # shifted: the lower edge on the screen's
        with open(os.path.join(self.run, 'placements')) as f:
            self.assertEqual([int(l.split()[0]) for l in f.read().splitlines()],
                             [round(r * 100) for r, _ in pl], 'handed on to vpin')
        self.screen.set_client({'picture_ratio': 2.39})                  # a scope film's ratio: wider ones only
        self.assertEqual([r for r, _ in self.screen.placements()], [2.55, 2.76])  # 2.40 is 2.39's picture
        self.screen.set_client({'picture_ratio': 16 / 9, 'whole_frame': True})   # the controller's menus
        self.assertEqual(self.screen.placements(), [])
        self.screen.set_client({'whole_frame': False})
        self.assertEqual(len(self.screen.placements()), 9)
        self.set(aspect_switch='off')
        self.assertEqual(self.screen.placements(), [], 'switching off: none')
        self.set(aspect_switch='normal')
        self.screen.set_client({'follow_wider': False})
        self.assertEqual(self.screen.placements(), [])
        self.screen.set_client({'picture_ratio': None, 'follow_wider': True})     # no controller ratio:
        self.assertEqual(len(self.screen.placements()), len(vpapi.KNOWN_RATIOS))  # every ratio, as before
        with self.assertRaises(ValueError):
            self.screen.set_client({'follow_wider': 1})

    def test_follow_wider_on_a_scope_screen(self):
        # a 2.40 screen: the 2.35 scenes of a 1.78 film fill the width, their bars cropped
        self.set(screen_mode='ratio', screen_ratio=2.4)
        self.screen.set_client({'picture_ratio': 16 / 9, 'follow_wider': True})
        pl = dict(self.screen.placements())
        self.assertIn(2.35, pl)
        self.assertGreater(pl[2.35]['window'][2], 0.97, 'nearly the screen\'s width')
        self.assertGreater(pl[2.35]['crop'][0], 0.1, 'its bars cropped')
        self.assertLess(self.screen.state()['placement']['window'][2], 0.76, 'the 1.78 frames: pillarboxed')

    def test_wider_shift_off_centres_the_wider_frames(self):
        self.masked_panel(screen_narrower='balanced', screen_balanced=97)
        base = self.win(16 / 9)
        v = self.screen.set_client({'follow_wider': True, 'wider_shift': False})
        self.assertEqual((v['follow_wider'], v['wider_shift']), (True, False))
        self.assertEqual(self.screen.state()['placement'], base, 'the base placement: unchanged')
        proc = dict(self.store.data['processor'], screen_shift='off')
        pl = self.screen.placements()
        self.assertEqual([r for r, _ in pl], [1.85, 1.9, 2.0, 2.2, 2.35, 2.39, 2.4, 2.55, 2.76], 'still wider')
        for r, q in pl:
            self.assertEqual(q, vpapi.screen_placement('ratio', r, proc), r)
            x, y, w, h = q['window']
            if r >= 1.9:
                self.assertAlmostEqual(w, 1.0, places=4, msg=r)           # still the screen's width
            self.assertAlmostEqual(y + h / 2, 0.5, places=4, msg=r)       # centred, not shifted
        self.screen.set_client({'wider_shift': True})
        x, y, w, h = dict(self.screen.placements())[2.39]['window']
        self.assertAlmostEqual(y + h, 1.0, places=4, msg='shifted again')
        with self.assertRaises(ValueError):
            self.screen.set_client({'wider_shift': 'no'})

    def test_placements_carry_the_panel(self):
        self.masked_panel()
        self.screen.set_client({'picture_ratio': None})
        with open(os.path.join(self.run, 'placements')) as f:
            lines = [l.split() for l in f.read().splitlines()]
        self.assertTrue(lines)
        for l in lines:
            self.assertEqual(l[13:], ['panel', str(round(self.P, 6))])


class AspectSwitchTest(unittest.TestCase):
    """Aspect Ratio Switching: tonemap.ko's aspect_hold, the placements file
    vpin hands on, and the ratio tonemap.ko decides."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.tm, self.run = os.path.join(d, 'tonemap'), os.path.join(d, 'run')
        os.makedirs(self.tm)
        with open(os.path.join(self.tm, 'aspect_hold'), 'w') as f:
            f.write('0\n')
        self.store = vpapi.Store(os.path.join(d, 'settings.json'), self.run,
                                 kernel_params=os.path.join(d, 'params'), tonemap_params=self.tm)
        self.geo = vpapi.Geometry(d, self.run)
        self.screen = vpapi.Screen(self.store, self.geo, self.run)
        self.store.on_change = self.screen.refresh

    def tearDown(self):
        self.tmp.cleanup()

    def tmread(self, name):
        with open(os.path.join(self.tm, name)) as f:
            return f.read().strip()

    def tmwrite(self, **kv):
        for k, v in kv.items():
            with open(os.path.join(self.tm, k), 'w') as f:
                f.write(v + '\n')

    def placements(self):
        with open(os.path.join(self.run, 'placements')) as f:
            return [l.split() for l in f.read().splitlines()]

    def test_hold_follows_the_setting_while_the_screen_is_on(self):
        self.assertEqual(self.store.data['processor']['aspect_switch'], 'normal', 'the default')
        self.assertEqual(self.tmread('aspect_hold'), '0', 'Screen off: no switching')
        self.store.change(lambda d: d['processor'].update(screen_mode='ratio'))
        self.assertEqual(self.tmread('aspect_hold'), '4')
        for setting, frames in (('instant', '1'), ('fast', '2'), ('careful', '8'), ('off', '0'),
                                ('normal', '4')):
            self.store.change(lambda d: d['processor'].update(aspect_switch=setting))
            self.assertEqual(self.tmread('aspect_hold'), frames, setting)
        self.store.change(lambda d: d['processor'].update(screen_mode='off'))
        self.assertEqual(self.tmread('aspect_hold'), '0')

    def test_placements_are_written_whole(self):
        self.store.change(lambda d: d['processor'].update(screen_mode='ratio', screen_ratio=2.4))
        self.screen.refresh()
        run = os.path.dirname(self.screen.placements_path)
        self.assertEqual([n for n in os.listdir(run) if n.startswith('placements')], ['placements'],
                         'a file of its own for each write, renamed: none left behind')

    def test_placements_one_per_standard_ratio(self):
        self.screen.refresh()
        self.assertEqual(self.placements(), [], 'Screen off: none')
        self.store.change(lambda d: d['processor'].update(screen_mode='ratio', screen_ratio=2.4))
        pl = self.placements()
        self.assertEqual([int(x[0]) for x in pl], [round(r * 100) for r in vpapi.KNOWN_RATIOS])
        by = {int(x[0]): x for x in pl}
        for r in (1.78, 2.4):
            want = vpapi.screen_placement('ratio', r, self.store.data['processor'])
            got = by[round(r * 100)]
            self.assertEqual(got[1], 'crop')
            self.assertEqual([float(v) for v in got[2:6]], want['crop'])
            self.assertEqual([float(v) for v in got[7:11]], want['window'])
            self.assertEqual(int(got[12]), want['stretch'])
        self.screen.set_client({'picture_ratio': 2.0})
        self.assertEqual(self.placements(), [], "a controller's ratio: every frame the one way")
        self.screen.set_client({'picture_ratio': None})
        self.assertEqual(len(self.placements()), len(vpapi.KNOWN_RATIOS))
        self.store.change(lambda d: d['processor'].update(aspect_switch='off'))
        self.assertEqual(self.placements(), [], 'switching off')

    def test_dolby_vision_takes_the_lookahead_ratio(self):
        # a standard Dolby Vision input: its frames read too, decided ahead, seen through the crop
        aspect = vpapi.Aspect(tonemap_params=self.tm)
        self.tmwrite(in_state='dv 3840x2160', bars_state='found 3840x2160', bars='280 280 0 0', frames='10',
                     crop='280 0 280 0', aspect_hold='4', aspect_now='240 50 60')
        st = aspect.update(now=100)
        self.assertEqual((st['state'], st['ratio'], st['source']), ('detected', 2.4, 'lookahead'))
        self.tmwrite(aspect_now='178 900 905', frames='11')
        st = aspect.update(now=101)
        self.assertEqual((st['state'], st['ratio'], st['source']), ('detected', 1.78, 'lookahead'),
                         'the picture opens up behind the crop: found, not "cropped"')
        self.tmwrite(aspect_now='0 0 0', frames='12')                # none decided: the search again
        st = aspect.update(now=102)
        self.assertEqual(st['state'], 'cropped')

    def test_aspect_takes_the_lookahead_ratio(self):
        aspect = vpapi.Aspect(tonemap_params=self.tm)
        self.tmwrite(in_state='found 3840x2160', in_bars='280 280 0 0 3840x2160', in_cycles='1',
                     aspect_hold='8', aspect_now='0 0 0')
        st = aspect.update(now=100)
        self.assertEqual((st['state'], st['source']), ('searching', 'input'), 'none decided yet: the vote')
        self.tmwrite(aspect_now='240 1274 1300', in_cycles='2')
        st = aspect.update(now=101)
        self.assertEqual((st['state'], st['ratio'], st['source']), ('detected', 2.4, 'lookahead'))
        self.assertEqual(st['bars'], {'top': 280, 'bottom': 280, 'left': 0, 'right': 0}, 'the bars still reported')
        self.tmwrite(aspect_now='178 9336 9340', in_bars='0 0 0 0 3840x2160', in_cycles='3')
        st = aspect.update(now=102)
        self.assertEqual((st['ratio'], st['source']), (1.78, 'lookahead'), 'at once, no vote')
        self.screen.follow_aspect(st)
        self.assertEqual(self.screen.state()['picture_ratio'], 1.78)
        self.tmwrite(aspect_hold='0', in_cycles='4')
        st = aspect.update(now=103)
        self.assertEqual((st['state'], st['source']), ('searching', 'input'), 'switching off: the vote again')


class PlacementTest(unittest.TestCase):
    """The `placement` event: which placement the frames get, told when a
    switch is decided in the look-ahead (coming) and when its first frame is
    shown (shown), for a masking controller."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.tm, self.run = os.path.join(d, 'tm'), os.path.join(d, 'run')
        os.makedirs(self.tm)
        self.store = vpapi.Store(os.path.join(d, 'settings.json'), self.run,
                                 kernel_params=os.path.join(d, 'params'), tonemap_params=self.tm)
        self.geo = vpapi.Geometry(d, self.run)
        self.screen = vpapi.Screen(self.store, self.geo, self.run)
        self.store.on_change = self.screen.refresh
        self.store.change(lambda dd: dd['processor'].update(
            screen_panel='17:9', screen_mode='ratio', screen_ratio=1.9, screen_shift='bottom',
            screen_narrower='balanced', screen_balanced=97))
        # a film mixing 1.78 and scope: 1.78 from the controller, the wider frames as their own
        self.screen.set_client({'picture_ratio': 16 / 9, 'follow_wider': True})
        self.pl = vpapi.Placement(self.screen, tonemap_params=self.tm)
        self.pl.rate = 24
        self.tmwrite(aspect_hold='4', aspect_next='0 0 0 0 0', aspect_now='0 0 0')

    def tearDown(self):
        self.tmp.cleanup()

    def tmwrite(self, **kv):
        for k, v in kv.items():
            with open(os.path.join(self.tm, k), 'w') as f:
                f.write(v + '\n')

    def test_placed_ratios_follow_the_screen(self):
        self.assertEqual(sorted(self.screen.placed), [185, 190, 200, 220, 235, 239, 240, 255, 276])
        self.screen.set_client({'follow_wider': False})
        self.assertEqual(self.screen.placed, frozenset())

    def test_a_scope_scene_and_back(self):
        self.assertEqual(self.pl.poll(), [{'phase': 'shown', 'ratio': None, 'placed_ratio': None,
                                           'frames': 0, 'in_ms': 0}], 'the first poll: what is shown')
        self.tmwrite(aspect_next='1 100 178 90 1', aspect_now='0 0 90')
        self.assertEqual(self.pl.poll(), [], '1.78 coming: the Screen\'s own placement, nothing changes')
        self.tmwrite(aspect_next='1 100 178 100 1', aspect_now='178 100 100')
        self.assertEqual(self.pl.poll(), [], '1.78 shown: the same placement as none')
        # the cut to scope is decided 20 frames before it is shown
        self.tmwrite(aspect_next='2 500 239 480 1', aspect_now='178 100 480')
        ev = self.pl.poll()
        self.assertEqual(ev, [{'phase': 'coming', 'ratio': 2.39, 'placed_ratio': 2.39,
                               'frames': 20, 'in_ms': 833}])
        self.assertEqual(self.pl.poll(), [], 'told once')
        self.tmwrite(aspect_next='2 500 239 500 1', aspect_now='239 500 500')
        ev = self.pl.poll()
        self.assertEqual([(e['phase'], e['placed_ratio'], e['frames']) for e in ev], [('shown', 2.39, 0)])
        # and back to 1.78, decided ahead too
        self.tmwrite(aspect_next='3 900 178 880 1', aspect_now='239 500 880')
        ev = self.pl.poll()
        self.assertEqual([(e['phase'], e['ratio'], e['placed_ratio'], e['frames']) for e in ev],
                         [('coming', 1.78, None, 20)])
        self.tmwrite(aspect_next='3 900 178 900 1', aspect_now='178 900 900')
        self.assertEqual([(e['phase'], e['ratio']) for e in self.pl.poll()], [('shown', 1.78)])
        self.assertEqual(self.pl.last['ratio'], 1.78, 'the last shown, for GET /api/menu')

    def test_ratios_with_the_same_placement_tell_nothing(self):
        self.tmwrite(aspect_next='1 100 178 100 1', aspect_now='178 100 100')
        self.pl.poll()
        self.tmwrite(aspect_next='2 300 166 280 1', aspect_now='178 100 280')
        self.assertEqual(self.pl.poll(), [], '1.66: not wider, the Screen\'s own placement, as 1.78')
        self.tmwrite(aspect_next='2 300 166 300 1', aspect_now='166 300 300')
        self.assertEqual(self.pl.poll(), [])

    def test_no_look_ahead_tells_shown_only(self):
        self.tmwrite(aspect_next='1 100 239 100 1', aspect_now='239 100 100')
        self.assertEqual([e['phase'] for e in self.pl.poll()], ['shown'])

    def test_the_counters_wrap(self):
        self.tmwrite(aspect_next='1 5 239 4294967290 1', aspect_now='178 1 4294967290')
        ev = [e for e in self.pl.poll() if e['phase'] == 'coming']
        self.assertEqual(ev[0]['frames'], 11)

    def test_switching_off(self):
        self.tmwrite(aspect_next='1 100 239 100 1', aspect_now='239 100 100')
        self.pl.poll()
        self.tmwrite(aspect_hold='0')
        self.assertEqual(self.pl.poll(), [{'phase': 'shown', 'ratio': None, 'placed_ratio': None,
                                           'frames': 0, 'in_ms': 0}])
        self.assertEqual(self.pl.poll(), [])

    def test_a_pattern_event_when_one_starts_and_ends(self):
        menus = vpapi.Menus(self.run)
        seq = menus.view()['seq']
        self.assertIsNone(menus.view()['pattern'])
        menus.follow_pattern(None)
        menus.follow_pattern('window')
        menus.follow_pattern('window')
        menus.follow_pattern(None)
        ev = menus.events_since(seq)['events']
        self.assertEqual([(e['type'], e['kind']) for e in ev], [('pattern', 'window'), ('pattern', None)])

    def test_the_menus_send_it_at_once(self):
        menus = vpapi.Menus(self.run)
        seq = menus.view()['seq']
        menus.follow_placement([{'phase': 'coming', 'ratio': 1.78, 'placed_ratio': None,
                                 'frames': 20, 'in_ms': 833}])
        ev = menus.events_since(seq)['events']
        self.assertEqual([(e['type'], e['phase']) for e in ev], [('placement', 'coming')])
        self.assertIsNone(menus.view()['placement'], 'coming is not what is shown')
        menus.follow_placement([{'phase': 'shown', 'ratio': 1.78, 'placed_ratio': None,
                                 'frames': 0, 'in_ms': 0}])
        self.assertEqual(menus.view()['placement']['phase'], 'shown')


class AspectTest(unittest.TestCase):
    """The aspect ratio found from the bars: reported only (Aspect)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tm = os.path.join(self.tmp.name, 'tonemap')
        os.makedirs(self.tm)
        self.frames = self.cycles = 0
        self.aspect = vpapi.Aspect(tonemap_params=self.tm)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, **kv):
        for k, v in kv.items():
            with open(os.path.join(self.tm, k), 'w') as f:
                f.write(v + '\n')

    def inp(self, now, bars, size='1920x1080', state='found', count=True):
        """tonemap.ko's input bar search: bars "top bottom left right"."""
        if count:
            self.cycles += 1
        self.write(in_state=f'{state} {size}', in_bars=f'{bars} {size}', in_cycles=str(self.cycles))
        return self.aspect.update(now=now)

    def dv(self, now, state, bars, crop='0 0 0 0', count=True):
        """The tone mapper's bars, for a standard Dolby Vision input."""
        if count:
            self.frames += 24
        self.write(bars_state=state, bars=bars, frames=str(self.frames), crop=crop, in_state='dv 3840x2160')
        return self.aspect.update(now=now)

    def test_snap(self):
        self.assertEqual(vpapi.snap_ratio(3840 / 1600), 2.4)
        self.assertEqual(vpapi.snap_ratio(3840 / 1606), 2.39)
        self.assertEqual(vpapi.snap_ratio(1.5), None)

    def test_nothing_measured_is_unavailable(self):
        st = self.aspect.update(now=100)
        self.assertEqual((st['state'], st['ratio'], st['source']), ('unavailable', None, None))
        self.write(in_state='off')
        self.assertEqual(self.aspect.update(now=101)['state'], 'unavailable')

    def run_inp(self, t0, seconds, bars, **kw):
        st = None
        for t in range(seconds):
            st = self.inp(t0 + t, bars, **kw)
        return st

    def test_detected_once_it_has_the_votes(self):
        st = self.run_inp(100, 4, '140 140 0 0')                # 1920x800: 2.40
        self.assertEqual((st['state'], st['ratio'], st['measured'], st['source']), ('searching', None, 2.4, 'input'))
        self.assertEqual(st['frame'], {'width': 1920, 'height': 1080})
        self.assertEqual(st['bars'], {'top': 140, 'bottom': 140, 'left': 0, 'right': 0})
        st = self.inp(104, '140 140 0 0')
        self.assertEqual((st['state'], st['ratio'], st['since_s']), ('detected', 2.4, 0.0))
        self.assertEqual(self.aspect.view()['ratio'], 2.4)

    def test_a_picture_moved_down_by_its_source(self):
        st = self.run_inp(100, 5, '280 0 0 0')                  # all the black on top
        self.assertEqual(st['ratio'], 2.4)

    def test_a_dark_scene_does_not_move_it(self):
        self.run_inp(100, 6, '140 140 0 0')
        st = self.run_inp(106, 4, '300 300 0 0')               # deeper bars: no standard ratio
        self.assertEqual(st['ratio'], 2.4)
        st = self.run_inp(110, 3, '160 165 0 0')               # 2.55: a stray standard one
        self.assertEqual(st['ratio'], 2.4, 'outvoted')

    def test_subtitles_in_a_bar(self):
        self.run_inp(100, 6, '140 140 0 0')
        for t in range(106, 126):                               # subtitles on and off
            st = self.inp(t, '140 49 0 0' if t % 3 else '140 140 0 0')
        self.assertEqual(st['ratio'], 2.4)

    def test_a_film_that_starts_with_subtitles_in_a_bar(self):
        for t in range(100, 111):                               # 2.35, the text's foot moving
            st = self.inp(t, f'131 {62 + t % 8} 0 0')
        self.assertEqual((st['state'], st['ratio']), ('searching', None))
        st = self.inp(111, '131 66 0 0')
        self.assertEqual((st['state'], st['ratio']), ('detected', 2.35))
        st = self.run_inp(112, 20, '0 0 0 0')                   # wrong after all: the vote puts it right
        self.assertEqual(st['ratio'], 1.78)

    def test_even_bars_come_before_the_top_one_alone(self):
        self.run_inp(100, 6, '131 66 0 0')
        self.assertEqual(self.run_inp(106, 5, '131 130 0 0')['ratio'], 2.35)

    def test_the_top_bar_alone_is_not_enough(self):
        for bars in ('131 0 0 0',                               # dark along the top, or moved down
                     '66 131 0 0',                              # dark along the foot
                     '34 21 0 0',                               # too shallow for text
                     '131 66 200 200'):                         # dark at the sides too
            self.aspect = vpapi.Aspect(tonemap_params=self.tm)
            st = self.run_inp(100, 60, bars)
            self.assertNotEqual(st['ratio'], 2.35, bars)
            self.assertNotEqual(st['ratio'], 1.9, bars)
        self.aspect = vpapi.Aspect(tonemap_params=self.tm)
        for t in range(100, 160):                               # picture in the bar now and then
            st = self.inp(t, '131 66 0 0' if t % 10 else '40 66 0 0')
        self.assertEqual(st['ratio'], None)

    def test_subtitles_that_read_as_a_ratio(self):
        self.run_inp(100, 6, '140 140 0 0')
        st = self.run_inp(106, 30, '140 67 0 0')                # the two bars add up to 2.20
        self.assertEqual((st['ratio'], st['measured']), (2.4, None))

    def test_a_dark_edge_on_one_side_is_no_bar(self):
        st = self.run_inp(100, 5, '0 13 0 0')                   # 1.80: a 16:9 picture dark at its foot
        self.assertEqual(st['ratio'], 1.78)
        st = self.run_inp(105, 5, '13 13 0 0')                  # 1.82: no standard ratio, no votes
        self.assertEqual(st['ratio'], 1.78)
        st = self.run_inp(105, 5, '0 0 0 16')                   # one side: no pillarbox
        self.assertEqual(st['ratio'], 1.78)

    def test_the_ratio_changes(self):
        self.run_inp(100, 6, '140 140 0 0')
        st = self.run_inp(106, 5, '0 0 0 0')
        self.assertEqual(st['ratio'], 2.4, 'not yet the votes')
        st = self.run_inp(111, 3, '0 0 0 0')
        self.assertEqual(st['ratio'], 1.78, 'opened up')

    def test_a_row_either_way_does_not_change_it(self):
        self.run_inp(100, 6, '140 140 0 0')                     # 2.400
        st = self.run_inp(106, 15, '139 139 0 0')               # 2.394: nearer 2.39
        self.assertEqual(st['ratio'], 2.4)

    def test_pillarbox(self):
        self.assertEqual(self.run_inp(100, 5, '0 0 240 240')['ratio'], 1.33)

    def test_black_and_searching_hold(self):
        self.run_inp(100, 6, '140 140 0 0')
        self.assertEqual(self.inp(106, '140 140 0 0', state='black')['ratio'], 2.4)
        self.assertEqual(self.inp(107, '140 140 0 0', state='searching')['ratio'], 2.4)

    def test_a_new_frame_searches_again(self):
        self.run_inp(100, 6, '140 140 0 0')
        st = self.inp(106, '280 280 0 0', size='3840x2160')
        self.assertEqual((st['state'], st['ratio']), ('searching', None))

    def test_dolby_vision_takes_the_tone_mappers_bars(self):
        self.dv(100, 'found 3840x2160', '280 280 0 0')
        st = self.dv(103.5, 'found 3840x2160', '280 280 0 0')
        self.assertEqual((st['state'], st['ratio'], st['source']), ('detected', 2.4, 'tonemap'))
        st = self.dv(107, 'found 3840x2160', '280 280 0 0', count=False)   # measurement stopped
        self.assertEqual((st['state'], st['ratio'], st['frame']), ('unavailable', None, None))

    def test_dolby_vision_crop_on_both_sides_hides_the_picture(self):
        self.dv(100, 'found 3840x2160', '280 280 0 0')
        self.dv(104, 'found 3840x2160', '280 280 0 0')
        st = self.dv(105, 'found 3840x2160', '280 280 0 0', crop='270 0 270 0')
        self.assertEqual((st['state'], st['ratio']), ('cropped', None))
        st = self.dv(106, 'found 3840x2160', '300 280 0 0', crop='300 0 0 0')
        self.assertEqual((st['state'], st['measured']), ('searching', 2.4))


class KernelSettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.params, self.video, self.run = (os.path.join(d, x) for x in ('params', 'video', 'run'))
        for x in (self.params, self.video):
            os.makedirs(x)
        for name, v in (('horz_scaler_filter_8tap', '255'), ('vert_scaler_filter', '255'),
                        ('super_scaler', 'N'), ('force_sdr_out', '1'), ('hdr10_tm_sel', '2')):
            with open(os.path.join(self.params, name), 'w') as f:
                f.write(v + '\n')
        with open(os.path.join(self.video, 'force_property_change'), 'w') as f:
            f.write('0\n')
        self.store = vpapi.Store(os.path.join(d, 'settings.json'), self.run, kernel_params=self.params,
                                 tonemap_params=os.path.join(d, 'tm'), video_class=self.video)

    def tearDown(self):
        self.tmp.cleanup()

    def read(self, d, name):
        with open(os.path.join(d, name)) as f:
            return f.read().strip()

    def test_scaling(self):
        self.assertEqual(self.read(self.video, 'force_property_change'), '0', 'auto: untouched')
        self.store.change(lambda d: d['processor'].update(scaling='lanczos', super_resolution='on'))
        self.assertEqual((self.read(self.params, 'horz_scaler_filter_8tap'), self.read(self.params, 'vert_scaler_filter'),
                          self.read(self.params, 'super_scaler')), ('2', '0', '1'))
        self.assertEqual(self.read(self.video, 'force_property_change'), '1', 'the scaler reloads')
        self.store.change(lambda d: d['processor'].update(scaling='auto'))
        self.assertEqual(self.read(self.params, 'horz_scaler_filter_8tap'), '255')

    def scaler_files(self, hstep, vstep):
        """A kernel with the forced-table parameters, its scaler at these phase steps."""
        for name, v in (('test_pps_v_coef', '2,33' + ',0' * 66), ('test_pps_h_coef_8tap', '8,33' + ',0' * 132),
                        ('force_pps_vcoef_update', '0'), ('force_pps_hcoef_update', '0')):
            with open(os.path.join(self.params, name), 'w') as f:
                f.write(v + '\n')
        with open(os.path.join(self.video, 'load_pps_coefs'), 'w') as f:
            f.write('0\n')
        self.steps(hstep, vstep)

    def steps(self, hstep, vstep):
        with open(os.path.join(self.video, 'video_state'), 'w') as f:
            f.write(f'video_input_w 1920.\nhscale phase step 0x{hstep:x}.\nvscale phase step 0x{vstep:x}.\n')

    def forced(self):
        return (self.read(self.params, 'force_pps_vcoef_update'), self.read(self.params, 'force_pps_hcoef_update'))

    def test_custom_scaling_loads_its_tables_for_an_enlargement(self):
        self.scaler_files(0xe66640, 0xe66640)                # 1.11x both ways
        self.store.change(lambda d: d['processor'].update(scaling='custom', scaling_sharpness_v=10,
                                                          scaling_sharpness_h=2))
        v, h = vpapi.scalefilter.tables(10, 2)
        self.assertEqual(self.read(self.params, 'test_pps_v_coef'), v)
        self.assertEqual(self.read(self.params, 'test_pps_h_coef_8tap'), h)
        self.assertEqual(self.forced(), ('1', '1'))
        self.assertEqual(self.read(self.video, 'load_pps_coefs'), '1')
        self.assertEqual(self.read(self.video, 'force_property_change'), '1')
        self.assertEqual((self.read(self.params, 'horz_scaler_filter_8tap'), self.read(self.params, 'vert_scaler_filter')),
                         ('255', '255'), "the kernel's choice stays its own under the forced tables")
        # a new sharpness: new tables, loaded
        for name in ('load_pps_coefs', 'force_property_change'):
            with open(os.path.join(self.video, name), 'w') as f:
                f.write('0\n')
        self.store.change(lambda d: d['processor'].update(scaling_sharpness_v=3))
        self.assertEqual(self.read(self.params, 'test_pps_v_coef'), vpapi.scalefilter.tables(3, 2)[0])
        self.assertEqual(self.read(self.video, 'load_pps_coefs'), '1')
        self.assertEqual(self.read(self.video, 'force_property_change'), '1')
        # back to Automatic: nothing forced
        self.store.change(lambda d: d['processor'].update(scaling='auto'))
        self.assertEqual(self.forced(), ('0', '0'))

    def test_custom_scaling_follows_the_resize(self):
        self.scaler_files(1 << 24, 1 << 24)                  # shown at its own size
        self.store.change(lambda d: d['processor'].update(scaling='custom'))
        self.assertEqual(self.forced(), ('0', '0'), 'no resize: nothing forced')
        self.steps(1 << 24, 0xc00000)                        # stretched down only (a lens)
        self.store.follow_scaler()
        self.assertEqual(self.forced(), ('1', '1'), 'both tables: the axes share the precision switch')
        self.assertEqual(self.read(self.video, 'force_property_change'), '1')
        self.steps(2 << 24, 2 << 24)                         # a 2160p picture on a 1080p output
        self.store.follow_scaler()
        self.assertEqual(self.forced(), ('0', '0'), "a shrink gets the kernel's filters")
        self.steps(0xc00000, 0x1400000)                      # wider and shorter at once
        self.store.follow_scaler()
        self.assertEqual(self.forced(), ('0', '0'))
        with open(os.path.join(self.video, 'video_state'), 'w') as f:
            f.write('no video\n')
        self.store.follow_scaler()
        self.assertEqual(self.forced(), ('0', '0'))

    def test_custom_scaling_on_a_kernel_without_the_tables(self):
        self.steps(0xe66640, 0xe66640)
        self.store.change(lambda d: d['processor'].update(scaling='custom'))
        self.assertFalse(os.path.exists(os.path.join(self.params, 'force_pps_vcoef_update')))
        self.assertEqual(self.read(self.params, 'horz_scaler_filter_8tap'), '255')

    def test_follow_scaler_leaves_the_other_choices_alone(self):
        self.store.change(lambda d: d['processor'].update(scaling='auto'))
        self.scaler_files(0xe66640, 0xe66640)
        with open(os.path.join(self.video, 'force_property_change'), 'w') as f:
            f.write('0\n')
        self.store.follow_scaler()
        self.assertEqual(self.read(self.video, 'force_property_change'), '0')

    def test_gpu_scaler_setting(self):
        tm = os.path.join(self.tmp.name, 'tm')
        os.makedirs(tm, exist_ok=True)
        with open(os.path.join(tm, 'gs'), 'w') as f:
            f.write('0\n')
        self.store.change(lambda d: d['processor'].update(scaler='hardware', lookahead_unit='frames', lookahead=12))
        self.assertEqual(self.read(self.run, 'scaler'), 'hardware')
        self.assertEqual(self.read(tm, 'gs'), '0')
        self.assertEqual(self.store.lookahead_frames(24), 12)
        self.store.change(lambda d: d['processor'].update(scaler='gpu', gpu_sharpness=7))
        self.assertEqual(self.read(self.run, 'scaler'), 'gpu', 'vpin stores frames whole')
        self.assertEqual(self.read(self.run, 'scale.conf'), 'sharpness=7')
        self.assertEqual(self.read(tm, 'gs'), '1')
        self.assertEqual(self.store.lookahead_frames(24), 12)
        # less look-ahead than the GPU scaler needs: held as set, and the chip resizes
        chip = lambda: (self.read(self.run, 'scaler'), self.read(tm, 'gs'))
        for unit, value, frames in (('frames', 0, 0), ('frames', 2, 2), ('time', 0, 0), ('time', 50, 1), ('time', 100, 2)):
            key = 'lookahead' if unit == 'frames' else 'lookahead_ms'
            self.store.change(lambda d: d['processor'].update({'lookahead_unit': unit, key: value}))
            self.assertEqual(self.store.lookahead_frames(24), frames, (unit, value))
            self.assertEqual(chip(), ('hardware', '0'), (unit, value))
        # the input's rate does not change how frames are stored
        self.store.follow_rate(59.94)
        self.assertEqual(self.store.lookahead_frames(), 6)
        self.assertEqual(chip(), ('hardware', '0'))
        for unit, value in (('frames', 4), ('time', 150)):
            key = 'lookahead' if unit == 'frames' else 'lookahead_ms'
            self.store.change(lambda d: d['processor'].update({'lookahead_unit': unit, key: value}))
            for rate in (23.976, 24, 25, 50, 59.94, 60):
                self.store.follow_rate(rate)
                self.assertGreaterEqual(self.store.lookahead_frames(), vpapi.GPU_SCALER_FRAMES, (unit, rate))
                self.assertEqual(chip(), ('gpu', '1'), (unit, rate))
        # Bypass and Low Latency: no look-ahead, so no GPU scaler
        self.store.change(lambda d: d['processor'].update(processing='bypass'))
        self.assertEqual(self.store.lookahead_frames(24), 0)
        self.assertEqual(self.read(tm, 'gs'), '0')
        self.store.change(lambda d: d['processor'].update(processing='on'))
        self.assertEqual(self.read(tm, 'gs'), '1')
        self.store.low_latency({'seconds': 30})
        self.assertEqual(self.store.lookahead_frames(24), 0)
        self.store.write_kernel()
        self.assertEqual(chip(), ('gpu', '0'), 'frames stay stored whole: the capture is not started again')
        self.store.low_latency({'seconds': 0})
        self.store.change(lambda d: d['processor'].update(scaler='hardware'))
        self.assertEqual((self.read(self.run, 'scaler'), self.read(tm, 'gs')), ('hardware', '0'))

    def test_scaler_status(self):
        tm = os.path.join(self.tmp.name, 'tm')
        os.makedirs(tm, exist_ok=True)
        os.makedirs(self.run, exist_ok=True)
        self.assertEqual(vpapi.scaler_view('hardware', self.run, tm), {'setting': 'hardware'})
        with open(os.path.join(tm, 'gs_state'), 'w') as f:
            f.write('client 1 jobs 7745 done 7738 shown 7734 late 3 moved 2 full 0 mean_us 10205 last: given out\n')
        with open(os.path.join(self.run, 'scale.json'), 'w') as f:
            f.write('{"frames": 424, "mean_ms": 6.39, "max_ms": 19.75, "sharpness": 0.0, "last": "x"}')
        self.assertEqual(vpapi.scaler_view('gpu', self.run, tm),
                         {'setting': 'gpu', 'lookahead_short': False, 'daemon': True, 'given': 7745, 'made': 7738, 'shown': 7734, 'late': 3,
                          'moved': 2, 'mean_ms': 10.2, 'last': 'given out', 'sharpness': 0.0, 'max_ms': 19.75})
        self.assertTrue(vpapi.scaler_view('gpu', self.run, tm, short=True)['lookahead_short'])

    def test_edge_smoothing_bit(self):
        reg = os.path.join(self.tmp.name, 'pq_reg_rw')
        with open(reg, 'w') as f:
            f.write('')
        s = vpapi.Store(os.path.join(self.tmp.name, 'settings.json'), self.run, kernel_params=self.params,
                        tonemap_params=os.path.join(self.tmp.name, 'tm'), video_class=self.video, pq_reg=reg)
        s.write_kernel()
        self.assertEqual(open(reg).read(), 'bw 3e64 0 0 1\n', 'off: the bit the chip starts with is cleared')
        with open(reg, 'w') as f:
            f.write('')
        s.write_kernel()
        self.assertEqual(open(reg).read(), '', 'written once')
        s.change(lambda d: d['processor'].update(super_resolution='on', edge_smoothing='on'))
        self.assertEqual(open(reg).read(), 'bw 3e64 1 0 1\n')

    def test_sdr_input(self):
        for name in ('vp_sdr_map', 'vp_sdr_eo', 'vp_sdr_oe'):
            with open(os.path.join(self.params, name), 'w') as f:
                f.write('0\n')

        def put(**kw):
            self.store.change(lambda d: next(p for p in d['profiles'] if p['id'] == d['active_profile']).update(kw))
            return self.read(self.params, 'vp_sdr_map')
        self.assertEqual(put(), '0', 'as it came: the default')
        sdr = put(sdr_input='output')
        self.assertNotEqual(sdr, '0')
        self.assertEqual(self.read(self.params, 'force_sdr_out'), '1')
        self.assertEqual(self.read(self.params, 'vp_sdr_oe').split(',')[-1], '4095', 'white stays white')
        self.assertEqual(put(output_mode='sdr2020_p3'), sdr, 'the same BT.2020 signal')
        self.assertNotEqual(put(output_mode='sdr2020', display_gamma='2.4'), sdr, 'new curves are loaded')
        self.assertEqual(put(output_mode='sdr709'), '0', 'BT.709 already')
        put(output_mode='hdr10', display_peak=1000)
        self.assertEqual(self.read(self.params, 'vp_sdr_oe').split(',')[-1], str(round(4095 * vpapi.sdrmap.pq(203))))
        put(display_peak=100)
        self.assertEqual(self.read(self.params, 'vp_sdr_oe').split(',')[-1], str(round(4095 * vpapi.sdrmap.pq(100))),
                         'no brighter than the display')

    def test_a_test_pattern_goes_out_in_the_output_format(self):
        for name in ('vp_sdr_map', 'vp_sdr_eo', 'vp_sdr_oe'):
            with open(os.path.join(self.params, name), 'w') as f:
                f.write('0\n')
        showing = [False]
        self.store.pattern_showing = lambda: showing[0]

        def write():
            with self.store.lock:
                self.store.write_kernel()
            return self.read(self.params, 'vp_sdr_map')
        self.assertEqual(write(), '0', 'SDR Input as it came, no pattern')
        showing[0] = True
        self.assertNotEqual(write(), '0', 'an SDR input is in the output format while the pattern shows')
        self.assertEqual(self.read(self.params, 'force_sdr_out'), '1')
        showing[0] = False
        self.assertEqual(write(), '0', 'and as SDR Input says once it has ended')
        self.store.change(lambda d: next(p for p in d['profiles'] if p['id'] == d['active_profile'])
                          .update(output_mode='sdr709'))
        showing[0] = True
        self.assertEqual(write(), '0', 'BT.709 out: it is that already')

    def test_bypass_places_nothing(self):
        """Bypass: the whole picture 1:1 whatever the Screen, the manual values
        and a controller ask; all back with it off. Not in a Compare."""
        geo = vpapi.Geometry(self.tmp.name, self.run)
        geo.set({'shift': 0.1, 'zoom': 0.9})
        scr = vpapi.Screen(self.store, geo, self.run)
        self.store.change(lambda d: d['processor'].update(screen_mode='ratio', screen_ratio=2.4))
        scr.set_client({'picture_ratio': 2.39})
        line = lambda: self.read(self.run, 'geometry')
        placed = line()
        self.store.compare({'seconds': 30})
        scr.refresh()
        self.assertEqual(line(), placed)
        self.store.compare({'seconds': 0})
        self.store.change(lambda d: d['processor'].update(processing='bypass'))
        scr.refresh()
        self.assertEqual(line(), 'crop 0.0 0.0 0.0 0.0 window 0.0 0.0 1.0 1.0 stretch 1')
        self.assertEqual((geo.view()['source'], scr.placements()), ('bypass', []))
        self.store.change(lambda d: d['processor'].update(screen_mode='off'))
        scr.refresh()
        self.assertEqual(geo.view()['zoom'], 1.0, 'the manual values too')
        self.store.change(lambda d: d['processor'].update(processing='on', screen_mode='ratio'))
        scr.refresh()
        self.assertEqual(line(), placed)

    def test_bypass_and_compare(self):
        self.assertEqual((self.read(self.params, 'force_sdr_out'), self.read(self.params, 'hdr10_tm_sel')), ('1', '2'))
        self.store.change(lambda d: d['processor'].update(processing='bypass'))
        self.assertEqual((self.read(self.params, 'force_sdr_out'), self.read(self.params, 'hdr10_tm_sel')), ('0', '1'),
                         'bypass: the stock HDR handling and the chip\'s own curve')
        self.assertEqual(self.store.processing_view()['processing'], 'bypass')
        self.store.change(lambda d: d['processor'].update(processing='on'))
        self.assertEqual(self.read(self.params, 'force_sdr_out'), '1')
        v = self.store.compare({'seconds': 0.3})
        self.assertEqual((v['processing'], v['setting']), ('bypass', 'on'))
        self.assertEqual(self.read(self.params, 'hdr10_tm_sel'), '1')
        time.sleep(0.6)
        self.assertEqual((self.read(self.params, 'force_sdr_out'), self.read(self.params, 'hdr10_tm_sel')), ('1', '2'),
                         'compare ends by itself')
        self.store.compare({'seconds': 30})
        self.assertEqual(self.store.compare({'seconds': 0})['processing'], 'on', '0 ends it at once')
        for bad in ({'seconds': 500}, {'seconds': 'x'}, {'seconds': True}):
            with self.assertRaises(ValueError):
                self.store.compare(bad)

    def test_stereo(self):
        self.assertEqual(self.read(self.run, 'stereo'), 'auto')
        self.store.change(lambda d: d['processor'].update(stereo='2d'))
        self.assertEqual(self.read(self.run, 'stereo'), '2d')



class PatternTest(unittest.TestCase):
    def test_set_view_clear(self):
        with tempfile.TemporaryDirectory() as d:
            pat = vpapi.Pattern(d)
            self.assertEqual(pat.view(), {'kind': None})
            v = pat.set({'kind': 'window', 'level': 50})
            self.assertEqual((v['kind'], v['level'], v['size']), ('window', 50.0, 10.0))
            self.assertGreater(v['left_s'], 800)
            for bad in ({'kind': 'spiral'}, {'kind': 'field', 'level': 120}, {'kind': 'window', 'size': 0}):
                with self.assertRaises(ValueError):
                    pat.set(bad)
            self.assertEqual(pat.clear(), {'kind': None})



class VisibleTest(unittest.TestCase):
    """Where the incoming frame lands: visible_rect, picture_rect, Visible."""

    @staticmethod
    def defaults():
        with tempfile.TemporaryDirectory() as d:
            return dict(vpapi.Store(os.path.join(d, 's', 'settings.json'), os.path.join(d, 'run')).data['processor'])

    def test_the_whole_frame_when_nothing_is_cropped(self):
        self.assertEqual(vpapi.visible_rect(vpapi.placement()),
                         {'x': 0.0, 'y': 0.0, 'width': 1.0, 'height': 1.0})

    def test_a_crop_is_not_seen(self):
        pl = vpapi.placement(crop=(0.1, 0, 0.1, 0))
        self.assertEqual(vpapi.visible_rect(pl), {'x': 0.0, 'y': 0.1, 'width': 1.0, 'height': 0.8})

    def test_what_the_window_puts_past_the_output_is_not_seen(self):
        # moved down by a tenth: the frame's last tenth is below the output
        pl = vpapi.placement(window=(0, 0.1, 1, 1))
        self.assertEqual(vpapi.visible_rect(pl), {'x': 0.0, 'y': 0.0, 'width': 1.0, 'height': 0.9})

    def test_a_scope_screen_shows_the_band_a_16_9_frame_zoomed_puts_on_it(self):
        proc = dict(self.defaults(), screen_mode='ratio', screen_ratio=2.4, screen_narrower='zoom')
        rect, _ = vpapi.screen_rect('ratio', proc)
        # a 2.40 film: its bars cropped, the picture on the whole screen
        v = vpapi.visible_rect(vpapi.screen_placement('ratio', 2.4, proc), rect)
        self.assertAlmostEqual(v['height'], vpapi.FRAME_RATIO / 2.4, places=2)
        self.assertAlmostEqual(v['y'] + v['height'] / 2, 0.5, places=3)
        self.assertEqual((v['x'], v['width']), (0.0, 1.0))
        # a 16:9 frame zoomed to the screen's width: the same band of it is seen
        z = vpapi.visible_rect(vpapi.screen_placement('ratio', vpapi.FRAME_RATIO, proc), rect)
        self.assertAlmostEqual(z['height'], v['height'], places=2)
        # pillarboxed: all of it
        proc['screen_narrower'] = 'pillarbox'
        p = vpapi.visible_rect(vpapi.screen_placement('ratio', vpapi.FRAME_RATIO, proc), rect)
        self.assertEqual(p, {'x': 0.0, 'y': 0.0, 'width': 1.0, 'height': 1.0})

    def test_a_16_9_screen_shows_a_scope_film_s_bars_too(self):
        proc = dict(self.defaults(), screen_mode='ratio', screen_ratio=1.78)
        rect, _ = vpapi.screen_rect('ratio', proc)
        v = vpapi.visible_rect(vpapi.screen_placement('ratio', 2.4, proc), rect)
        # the bars are cropped by the placement: what is seen is the picture
        self.assertAlmostEqual(v['height'], vpapi.FRAME_RATIO / 2.4, places=2)

    def test_a_16_9_output_on_a_17_9_panel_sends_its_middle_only(self):
        pl = vpapi.placement(window=(0, 0, 1, 1), panel=4096 / 2160)
        self.assertEqual(vpapi.visible_rect(pl)['width'], 1.0)
        v = vpapi.visible_rect(pl, output_wide=False)
        self.assertAlmostEqual(v['width'], 3840 / 4096, places=3)
        self.assertAlmostEqual(v['x'], (1 - 3840 / 4096) / 2, places=3)

    def test_frame_packing_moves_the_eye_by_the_3d_shift_only(self):
        pl = vpapi.placement(crop=(0.1, 0, 0.1, 0), window=(0, 0.2, 1, 0.8), shift3d=0.1)
        v = vpapi.visible_rect(pl, frame_packing=True)
        self.assertEqual(v, {'x': 0.0, 'y': 0.0, 'width': 1.0, 'height': 0.9})
        # on a scope screen: the band, moved against the shift
        v = vpapi.visible_rect(pl, (0, 0.125, 1, 0.75), frame_packing=True)
        self.assertEqual(v, {'x': 0.0, 'y': 0.025, 'width': 1.0, 'height': 0.75})

    def test_nothing_seen(self):
        self.assertIsNone(vpapi.visible_rect(vpapi.placement(window=(0, 0, 1, 1)), (0, 2, 1, 1)))

    def test_the_picture_is_what_is_seen_less_the_measured_bars(self):
        whole = {'x': 0.0, 'y': 0.0, 'width': 1.0, 'height': 1.0}
        m = {'left': 0, 'right': 3839, 'top': 280, 'bottom': 1879,
             'bars': {'top': 280, 'bottom': 280, 'left': 0, 'right': 0}}
        p = vpapi.picture_rect(whole, m)
        self.assertEqual(p, {'x': 0.0, 'y': round(280 / 2160, 4), 'width': 1.0, 'height': round(1600 / 2160, 4)})
        self.assertIsNone(vpapi.picture_rect(whole, None))
        self.assertIsNone(vpapi.picture_rect(whole, {'left': 0, 'right': 9, 'top': 0, 'bottom': 9}))
        self.assertIsNone(vpapi.picture_rect(None, m))

    def test_visible_follows_the_screen_and_tells_each_change_once(self):
        with tempfile.TemporaryDirectory() as d:
            store = vpapi.Store(os.path.join(d, 's', 'settings.json'), os.path.join(d, 'run'))
            geo = vpapi.Geometry(os.path.join(d, 's'), os.path.join(d, 'run'))
            screen = vpapi.Screen(store, geo, os.path.join(d, 'run'))
            out = {'frame_packing': False, 'mode': '2160p24hz'}
            vis = vpapi.Visible(store, geo, screen, output=lambda: out, clock=lambda: 0.0)
            self.assertEqual(vis.poll(), {'x': 0.0, 'y': 0.0, 'width': 1.0, 'height': 1.0})
            self.assertIs(vis.poll(), vis.UNSET)
            store.data['processor'].update(screen_mode='ratio', screen_ratio=2.4, screen_narrower='zoom')
            screen.refresh()
            v = vis.poll()
            self.assertAlmostEqual(v['height'], vpapi.FRAME_RATIO / 2.4, places=2)
            self.assertIs(vis.poll(), vis.UNSET)
            # a controller's ratio: the picture of that ratio fills the screen
            screen.set_client({'picture_ratio': 2.4})
            self.assertAlmostEqual(vis.view()['height'], vpapi.FRAME_RATIO / 2.4, places=2)

if __name__ == '__main__':
    unittest.main(verbosity=1)
