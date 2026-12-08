#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for src/vpapi/light.py (light modulation's level choosers) and a
tools/lightsim run on a synthetic recording (needs Docker and src/vpd/build).

  python3 tests/test_light.py
"""
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'src', 'vpapi'))
import light  # noqa: E402


def film(*scenes, rate=24):
    """Frames from (seconds, omax) scenes, a cut at each scene's first frame."""
    out, t = [], 0.0
    for secs, omax in scenes:
        for i in range(int(secs * rate)):
            out.append({'t': t, 'omax': omax(i) if callable(omax) else omax, 'cut': int(i == 0 and t > 0)})
            t += 1 / rate
    return out


class ChooserTest(unittest.TestCase):
    def test_floor(self):
        self.assertAlmostEqual(light.floor_for(300), 20 / 300)
        self.assertEqual(light.floor_for(15), 1.0, 'a display dimmer than the floor: nothing to gain')
        self.assertEqual(light.floor_for(1000, 0.3), 0.3, "the device's own floor")

    def test_oracle_takes_each_scene_at_its_brightest(self):
        f = film((3, 0.2), (3, lambda i: 0.9 if i == 40 else 0.3), (3, 1.0))
        lv = light.oracle(f, 0.1, headroom=1.0)
        self.assertEqual((lv[0], lv[72 + 10], lv[-1]), (0.2, 0.9, 1.0))
        s = light.stats(f, lv)
        self.assertEqual((s['rises'], s['falls'], s['changes_inside_scenes'], s['compressed_share']), (2, 0, 0, 0))

    def test_level_without_omax_and_mostly_gaps(self):
        self.assertEqual(light.need({'level': 0.5}, 1.0), 0.5, 'a frame with a level needs no omax')
        # most frame gaps 0 or over a second (several recordings joined): no IndexError
        f = [{'t': t, 'omax': 0.5, 'cut': 0} for t in (0, 0, 0, 5, 5, 5, 10, 10.04)]
        s = light.stats(f, [0.5] * len(f))
        self.assertIn('rises', s)

    def test_online_rises_in_time_and_falls_only_at_cuts(self):
        f = film((3, 1.0), (3, lambda i: 0.9 if i == 40 else 0.3), (3, 0.25))
        lv = light.online(f, 0.1, window=10, headroom=1.0, hysteresis=0.1, min_hold_s=1)
        self.assertEqual(lv[71], 1.0)
        self.assertEqual(lv[72], 0.3, 'falls at the cut, to what the window needs')
        self.assertEqual(lv[72 + 29], 0.3)
        self.assertEqual(lv[72 + 30], 0.9, 'a bright frame 10 frames ahead: rises inside the scene')
        self.assertEqual(lv[72 + 60], 0.9, 'and holds (falls only at a cut)')
        self.assertEqual(light.stats(f, lv)['compressed_share'], 0, 'never below a frame it shows')
        self.assertEqual(lv[144], 0.25, 'next cut')
        f2 = film((3, 0.2), (3, lambda i: 0.8 if i >= 30 else 0.2))
        lv2 = light.online(f2, 0.1, window=10, headroom=1.0)
        self.assertEqual(lv2[72 + 19], 0.2)
        self.assertEqual(lv2[72 + 20], 0.8, 'rises 10 frames before the bright frame')
        self.assertEqual(light.stats(f2, lv2)['changes_inside_scenes'], 1)

    def test_hysteresis_min_hold_and_steps(self):
        f = film((3, 0.5), (0.5, 0.47), (1, 0.2), (0.5, 0.1))
        lv = light.online(f, 0.05, window=5, headroom=1.0, hysteresis=0.1, min_hold_s=2)
        self.assertEqual(lv[0], 0.5, 'starts at what the first frames need')
        self.assertEqual(lv[72], 0.5, 'not 10% lower: held')
        self.assertEqual(lv[84], 0.2)
        self.assertEqual(lv[-1], 0.2, 'held for less than 2 s: not lowered')
        self.assertEqual(light.quantise(0.31, [0.25, 0.5, 0.75, 1.0], 0.25), 0.5, 'rounded up')
        self.assertEqual(light.quantise(0.1, None, 0.26), 0.26)

    def test_online_falls_slowly_inside_a_scene(self):
        f = film((4, lambda i: 1.0 if i < 24 else 0.25))
        lv = light.online(f, 0.1, window=5, headroom=1.0, fall_rate=1.0)
        self.assertEqual(lv[18], 1.0, 'the bright second, and the window before it ends')
        self.assertAlmostEqual(lv[24 + 24], 0.5, delta=0.03, msg='one stop a second')
        self.assertAlmostEqual(lv[-1], 0.25, delta=0.01)
        self.assertEqual(light.online(f, 0.1, window=5, headroom=1.0)[-1], 1.0, 'fall_rate 0: only at cuts')

    def test_level_from_a_lower_percentile_compresses(self):
        f = [dict(x, level=0.25) for x in film((2, 0.5))]
        lv = light.oracle(f, 0.1, headroom=1.0)
        self.assertEqual(lv[0], 0.25)
        s = light.stats(f, lv)
        self.assertAlmostEqual(s['compressed_share'], 1.0)
        self.assertAlmostEqual(s['compressed_stops_mean'], 1.0)

    def test_area(self):
        f = {'n': 1000, 'yb': [[900, 0.2], [90, 0.5], [10, 1.0]]}
        share, loss = light.area(f, 0.6)
        self.assertAlmostEqual(share, 0.01)
        self.assertAlmostEqual(loss, 0.01 * math.log2(1 / 0.6))
        self.assertEqual(light.area(f, 0.4)[0], 0.1)
        self.assertIsNone(light.area({'t': 0}, 0.5))

    def test_stats(self):
        f = film((2, 0.5), (2, 0.25))
        s = light.stats(f, light.oracle(f, 0.1, headroom=1.0))
        self.assertAlmostEqual(s['black_gain_stops'], 1.5, places=2)
        self.assertAlmostEqual(s['share_at_half_or_less'], 1.0)


VPD = os.path.join(HERE, '..', 'src', 'vpd', 'out', 'bin', 'vpd')


@unittest.skipUnless(shutil.which('docker') and os.path.exists(VPD), 'needs Docker and src/vpd/build')
class LightsimTest(unittest.TestCase):
    def test_a_dark_then_a_bright_scene(self):
        with tempfile.TemporaryDirectory() as d:
            rec = os.path.join(d, 'rec.jsonl')
            with open(rec, 'w') as f:
                f.write(json.dumps({'settings': {'curve': 'spline', 'display_peak': 300, 'display_black': 0.005,
                                                 'smoothing': 20, 'scene_low': 1, 'scene_high': 3}}) + '\n')
                for i in range(240):
                    h = [0] * 128
                    if i < 120:
                        h[30], h[50] = 1000000, 5000          # dark: ~5 and ~60 nits
                    else:
                        h[60], h[90] = 1000000, 5000          # bright: ~100 and ~1600 nits
                    f.write(json.dumps({'f': i, 't': i / 24, 'h': h}) + '\n')
            out = os.path.join(d, 'frames.jsonl')
            r = subprocess.run([sys.executable, os.path.join(HERE, '..', 'tools', 'lightsim'), rec,
                                '--frames', out], capture_output=True, text=True, timeout=600)
            self.assertEqual(r.returncode, 0, r.stderr)
            with open(out) as fh:
                fr = [json.loads(l) for l in fh]
        self.assertLess(fr[60]['omax'], 0.4, 'the dark scene uses little of the display')
        self.assertGreater(fr[200]['omax'], 0.9, 'the bright one all of it')
        self.assertLess(fr[60]['online'], 0.5)
        self.assertEqual(fr[200]['online'], 1.0)
        self.assertIn('black', r.stdout)

    def run_sim(self, frames_hist, *args):
        with tempfile.TemporaryDirectory() as d:
            rec = os.path.join(d, 'rec.jsonl')
            with open(rec, 'w') as f:
                f.write(json.dumps({'settings': {'curve': 'spline', 'display_peak': 100}}) + '\n')
                for i, h in enumerate(frames_hist):
                    f.write(json.dumps({'f': i, 't': i / 24, 'h': h}) + '\n')
            out = os.path.join(d, 'frames.jsonl')
            r = subprocess.run([sys.executable, os.path.join(HERE, '..', 'tools', 'lightsim'), rec,
                                '--frames', out, *args], capture_output=True, text=True, timeout=600)
            self.assertEqual(r.returncode, 0, r.stderr)
            with open(out) as fh:
                return [json.loads(l) for l in fh]

    def test_a_few_pixels_compress_a_large_area_does_not(self):
        few, many = [0] * 128, [0] * 128
        few[40], few[80] = 1000000, 200           # 0.02% of the frame at ~700 nits
        many[40], many[80] = 800000, 200000       # 20% of it
        fr = self.run_sim([few] * 24 + [many] * 24, '--max-area', '1', '--strength', '1')
        self.assertLess(fr[12]['level'], 0.5, 'a few bright pixels: compressed, the light comes down')
        self.assertGreater(fr[36]['level'], 0.9, 'a large bright area: kept, the light stays up')
        self.assertAlmostEqual(fr[12]['screen_compressed'], 200 / 1000200, places=5,
                               msg='the few pixels above the level: the share of the screen compressed')

    def test_max_area_keeps_a_wide_slightly_bright_area(self):
        wide = [0] * 128
        wide[60], wide[62] = 700000, 300000       # 30% of the frame a little above the rest (~85 vs ~70 nits)
        fr = self.run_sim([wide] * 24, '--max-area', '1', '--strength', '5', '--headroom', '1')
        self.assertLess(fr[12]['screen_compressed'], 0.01, 'more than 1% of the screen: kept, the light stays up')
        fr = self.run_sim([wide] * 24, '--max-area', '50', '--strength', '5', '--headroom', '1')
        self.assertGreater(fr[12]['screen_compressed'], 0.2, 'a 50% limit lets it compress')

    def test_a_frame_below_the_curves_peak_floor(self):
        """The curve never reads a peak below ~92 nits (libplacebo's floor); the
        light needs the frame's own: 40 nits on a 100-nit display is 0.4."""
        with tempfile.TemporaryDirectory() as d:
            rec = os.path.join(d, 'rec.jsonl')
            with open(rec, 'w') as f:
                f.write(json.dumps({'settings': {'curve': 'spline', 'display_peak': 100}}) + '\n')
                for i in range(48):
                    h = [0] * 128
                    h[30], h[50] = 1000000, 5000             # ~5 and ~40 nits
                    f.write(json.dumps({'f': i, 't': i / 24, 'h': h}) + '\n')
            out = os.path.join(d, 'frames.jsonl')
            r = subprocess.run([sys.executable, os.path.join(HERE, '..', 'tools', 'lightsim'), rec,
                                '--frames', out], capture_output=True, text=True, timeout=600)
            self.assertEqual(r.returncode, 0, r.stderr)
            with open(out) as fh:
                fr = [json.loads(l) for l in fh]
        self.assertLess(fr[24]['omax'], 0.5, "the frame's own peak, not the curve's 92-nit floor")


if __name__ == '__main__':
    unittest.main(verbosity=1)
