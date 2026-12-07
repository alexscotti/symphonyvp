#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""vpd's curve for one source peak and average, through `vpd --dump-curve`
(the aarch64 build, run in an arm64 container; skipped without Docker or a
build of src/vpd/out). Each LUT point: the input (nits), the gain, the signal
and the light a display of the profile's gamma, white and black makes of it.

  Brightness re-maps: brighter compresses the highlights more and clips none;
  darker lowers the picture.
  Display black is counted once: gamma 2.2 and 2.4 show the same light as
  BT.1886 near black.
  Gains below 64 (attenuation): with the output curve scaled, the highlights
  above 10000 / out_scale nits keep their steps (gain_min 64: all white).

  python3 tests/test_vpd_curve.py
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, '..', 'src', 'vpd', 'out')


@unittest.skipUnless(shutil.which('docker') and os.path.exists(os.path.join(OUT, 'bin', 'vpd')),
                     'needs Docker and src/vpd/build')
class CurveTest(unittest.TestCase):
    def dump(self, peak, avg, **settings):
        with tempfile.TemporaryDirectory() as d:
            shutil.copy(os.path.join(OUT, 'bin', 'vpd'), d)
            shutil.copytree(os.path.join(OUT, 'lib'), os.path.join(d, 'lib'))
            with open(os.path.join(d, 'e.conf'), 'w') as f:
                f.write(''.join(f'{k}={v}\n' for k, v in settings.items()))
            r = subprocess.run(['docker', 'run', '--rm', '--platform', 'linux/arm64', '-v', f'{d}:/w', '-w', '/w',
                                'debian:bookworm-slim', 'sh', '-c',
                                f'LD_LIBRARY_PATH=/w/lib ./vpd --dump-curve {peak},{avg} --config e.conf'],
                               capture_output=True, text=True, timeout=300)
            self.assertEqual(r.returncode, 0, r.stderr)
        rows = [json.loads(line) for line in r.stdout.splitlines()]
        return rows[0], [p for p in rows[1:] if 'x' in p]

    @staticmethod
    def at(points, nits):
        """The display's light at the LUT point nearest `nits` of input."""
        return min(points, key=lambda p: abs(p['x'] - nits))['nits']

    def test_monotonic(self):
        for settings in ({}, {'brightness': 1}, {'brightness': -1}, {'gamma': '2.4'}, {'gamma': 'bt1886'},
                         {'display_peak': 50}):
            _, pts = self.dump(1000, 20, **settings)
            out = [p['nits'] for p in pts]
            # the gain is a whole number: at white a step of it is up to 0.5 % of the light
            self.assertTrue(all(b >= a * 0.995 - 1e-3 for a, b in zip(out, out[1:])), settings)

    def test_brightness_remaps(self):
        _, flat = self.dump(1000, 20, display_peak=200)
        _, up = self.dump(1000, 20, display_peak=200, brightness=1)
        _, down = self.dump(1000, 20, display_peak=200, brightness=-1)
        # brighter: the midtones rise, and the highlights below the peak stay apart and below white
        self.assertGreater(self.at(up, 20), 1.3 * self.at(flat, 20))
        self.assertLess(self.at(up, 600), self.at(up, 900) - 2)
        self.assertLess(self.at(up, 600), 195)
        self.assertAlmostEqual(self.at(up, 1000), 200, delta=2)
        # darker: lower everywhere, and the scene's peak still reaches white (500 nits > the display's 200)
        self.assertLess(self.at(down, 20), 0.8 * self.at(flat, 20))
        self.assertAlmostEqual(self.at(down, 1000), 200, delta=2)

    def test_display_black_once(self):
        ref = self.dump(1000, 20, display_peak=200, display_black=0.005, gamma='bt1886')[1]
        for gamma in ('2.2', '2.4'):
            pts = self.dump(1000, 20, display_peak=200, display_black=0.005, gamma=gamma)[1]
            for nits in (0.01, 0.02, 0.05, 0.2, 1, 20, 500):
                want = self.at(ref, nits)
                self.assertAlmostEqual(self.at(pts, nits), want, delta=max(0.02 * want, 0.001),
                                       msg=f'gamma {gamma} at {nits} nits')

    def test_black_zero_is_the_kernels_table(self):
        # no black, no scale: gamma 2.2 is the kernel's own curve; the picture is as before
        pts = self.dump(1000, 20, display_peak=200, display_black=0, gamma='2.2')[1]
        self.assertAlmostEqual(self.at(pts, 1000), 200, delta=1)
        self.assertLess(self.at(pts, 0.01), 0.02)

    def test_gain_floor(self):
        # light modulation on: the output curve is scaled for the 20-nit floor (out_scale 7.85),
        # so white sits at 1274 nits of its input: the highlights above it need gains below 64
        head, pts = self.dump(4000, 50, display_peak=100, light=1)
        self.assertAlmostEqual(head['out_scale'], 7.85, delta=0.01)
        self.assertLess(self.at(pts, 1500), self.at(pts, 2500) - 1)
        self.assertLess(self.at(pts, 2500), self.at(pts, 4000) - 1)
        self.assertAlmostEqual(self.at(pts, 4000), 100, delta=3)   # a gain near 20: steps of 2.5 %
        # gain_min 64 (the engine before): white from 1274 nits up
        _, old = self.dump(4000, 50, display_peak=100, light=1, gain_min=64)
        self.assertEqual(self.at(old, 1500), self.at(old, 2500))
        # a display above 157 nits without light modulation never needed them: the same curve
        _, a = self.dump(4000, 50, display_peak=200)
        _, b = self.dump(4000, 50, display_peak=200, gain_min=64)
        self.assertEqual([p['gain'] for p in a], [p['gain'] for p in b])

if __name__ == '__main__':
    unittest.main(verbosity=1)
