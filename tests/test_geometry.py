#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for the picture placement (crop, window, stretch): vpapi's Geometry,
/api/geometry, the Screen (/api/screen: image shift, anamorphic lens,
stretch, panorama, for the aspect ratio a controller sets) and the scaling and 3D settings' kernel writes. vpin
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

    def mode(self, mode='shift', **kw):
        self.store.change(lambda d: d['processor'].update(screen_mode=mode, **kw))

    def shift(self, st):
        x, y, w, h = st['placement']['window']
        return y + h / 2 - 0.5

    def test_formula(self):
        h = lambda r: (16 / 9) / r
        shift, zoom = vpapi.screen_geometry(2.39, 1.9, 'bottom', 0, 100)
        self.assertAlmostEqual(shift, (h(1.9) - h(2.39)) / 2)
        self.assertAlmostEqual(vpapi.screen_geometry(2.39, 1.78, 'top', 0, 100)[0], -(1 - h(2.39)) / 2)
        self.assertAlmostEqual(vpapi.screen_geometry(1.78, 1.78, 'bottom', 0, 100)[0], 0)
        shift, zoom = vpapi.screen_geometry(1.78, 1.78, 'bottom', 0, 97)
        self.assertAlmostEqual((shift, zoom), ((1 - 0.97) / 2, 0.97), msg='zoomed: the lower edge stays put')

    def test_off_leaves_the_manual_geometry(self):
        self.screen.set_client({'picture_ratio': 2.39})
        self.assertIsNone(self.screen.state()['placement'])
        self.assertEqual(self.geo.view()['source'], 'manual')

    def test_no_ratio_set_is_the_whole_frame(self):
        self.mode()
        st = self.screen.state()
        self.assertEqual((st['source'], self.shift(st)), ('frame', 0.0))

    def test_controller_ratio(self):
        self.mode(screen_reference=1.9, screen_trim=0.5)
        v = self.screen.set_client({'picture_ratio': 2.39})
        self.assertEqual(v['source'], 'controller')
        hp = (16 / 9) / 2.39
        self.assertAlmostEqual(v['geometry']['shift'], ((16 / 9) / 1.9 - hp) / 2 + 0.005 * hp, places=4)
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

    def test_stretch_and_panorama(self):
        self.mode('stretch')
        self.screen.set_client({'picture_ratio': 4 / 3})
        pl = self.screen.state()['placement']
        self.assertAlmostEqual(pl['crop'][1], (1 - 0.75) / 2, places=4)
        self.assertEqual((pl['window'], pl['stretch']), ([0, 0, 1, 1], 1))
        self.mode('panorama')
        self.assertEqual(self.screen.state()['placement']['stretch'], 4)
        self.screen.set_client({'picture_ratio': 2.39})                 # letterbox: nothing to stretch
        self.assertEqual(self.screen.state()['placement']['crop'], [0, 0, 0, 0])

    def test_measure_follows_the_profile_only(self):
        with open(os.path.join(self.tm, 'window_mode'), 'w') as f:
            f.write('1\n')
        self.mode()
        self.store.change(lambda d: d['profiles'][0].update(measure='frame'))
        with open(os.path.join(self.tm, 'window_mode')) as f:
            self.assertEqual(f.read().strip(), '4', 'the whole frame, the bars still found')


class AspectTest(unittest.TestCase):
    """The aspect ratio found from the bars: reported only (Aspect)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tm = os.path.join(self.tmp.name, 'tonemap')
        os.makedirs(self.tm)
        self.frames = 0
        self.aspect = vpapi.Aspect(tonemap_params=self.tm)

    def tearDown(self):
        self.tmp.cleanup()

    def tm_set(self, state, bars, crop='0 0 0 0', count=True):
        if count:
            self.frames += 24
        for k, v in (('bars_state', state), ('bars', bars), ('frames', str(self.frames)), ('crop', crop)):
            with open(os.path.join(self.tm, k), 'w') as f:
                f.write(v + '\n')

    def at(self, now, *a, **kw):
        self.tm_set(*a, **kw)
        return self.aspect.update(now=now)

    def test_snap(self):
        self.assertEqual(vpapi.snap_ratio(3840 / 1600), 2.4)
        self.assertEqual(vpapi.snap_ratio(3840 / 1606), 2.39)
        self.assertEqual(vpapi.snap_ratio(1.5), None)

    def test_nothing_measured_is_unavailable(self):
        st = self.aspect.update(now=100)
        self.assertEqual((st['state'], st['ratio']), ('unavailable', None))
        self.assertEqual(self.at(101, 'off', '')['state'], 'unavailable', 'the bar search is off')

    def test_detected_after_it_is_stable(self):
        st = self.at(100, 'found 3840x2160', '280 280 0 0')       # 3840x1600: 2.40
        self.assertEqual((st['state'], st['ratio'], st['measured']), ('searching', None, 2.4))
        self.assertEqual(st['frame'], {'width': 3840, 'height': 2160})
        self.assertEqual(st['bars'], {'top': 280, 'bottom': 280, 'left': 0, 'right': 0})
        st = self.at(103.5, 'found 3840x2160', '280 280 0 0')
        self.assertEqual((st['state'], st['ratio'], st['since_s']), ('detected', 2.4, 0.0))
        self.assertEqual(self.aspect.view()['ratio'], 2.4)
        self.assertEqual(self.at(104, 'searching 3840x2160', '0 0 0 0')['ratio'], 2.4, 'a new search: held')
        self.assertEqual(self.at(105, 'found 3840x2160', '0 0 0 0')['ratio'], 2.4, 'a brief 16:9 reading: held')
        self.assertEqual(self.at(106, 'found 3840x2160', '600 600 0 0')['ratio'], 2.4,
                         'not a film ratio (a dark scene): held')
        self.at(107, 'found 3840x2160', '0 0 0 0')
        st = self.at(110.5, 'found 3840x2160', '0 0 0 0')
        self.assertEqual((st['state'], st['ratio']), ('detected', 1.78), 'opened up to 16:9')

    def test_pillarbox(self):
        self.at(100, 'found 1920x1080', '0 0 240 240')
        self.assertEqual(self.at(104, 'found 1920x1080', '0 0 240 240')['ratio'], 1.33)

    def test_measurement_that_stops_is_unavailable(self):
        self.at(100, 'found 3840x2160', '280 280 0 0')
        self.at(104, 'found 3840x2160', '280 280 0 0')
        st = self.at(107, 'found 3840x2160', '280 280 0 0', count=False)   # frames stopped (an SDR input)
        self.assertEqual((st['state'], st['ratio'], st['frame']), ('unavailable', None, None))

    def test_a_new_frame_searches_again(self):
        self.at(100, 'found 3840x2160', '280 280 0 0')
        self.at(104, 'found 3840x2160', '280 280 0 0')
        st = self.at(105, 'found 1920x1080', '140 140 0 0')
        self.assertEqual((st['state'], st['ratio']), ('searching', None))

    def test_a_crop_on_both_sides_hides_the_picture(self):
        self.at(100, 'found 3840x2160', '280 280 0 0')
        self.at(104, 'found 3840x2160', '280 280 0 0')
        st = self.at(105, 'found 3840x2160', '280 280 0 0', crop='270 0 270 0')
        self.assertEqual((st['state'], st['ratio']), ('cropped', None))
        st = self.at(106, 'found 3840x2160', '300 280 0 0', crop='300 0 0 0')   # one side (a shift): seen
        self.assertEqual(st['state'], 'searching')
        self.assertEqual(st['measured'], 2.4, 'the bar on the side not cropped')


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


if __name__ == '__main__':
    unittest.main(verbosity=1)
