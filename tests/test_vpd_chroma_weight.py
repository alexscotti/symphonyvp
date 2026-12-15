#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""vpd's 3D table for a Dolby Vision trim's chroma weight, through
`vpd --dump-lut3d` with a figure given by hand (the aarch64 build, run in an
arm64 container; skipped without Docker or a build of src/vpd/out).

A colour goes through the table as the hardware reads it and is taken to
light by the display's gamma and to I P T by the matrices the module's
Dolby Vision input uses: its intensity is 1 + a x chroma times what it was,
P and T as they were.

  python3 tests/test_vpd_chroma_weight.py
"""
import json
import math
import os
import shutil
import subprocess
import unittest

from test_vpd_gamut import OUT, through

PEAK, G = 140.0, 2.4
M1, M2, C1, C2, C3 = 2610 / 16384, 2523 / 4096 * 128, 3424 / 4096, 2413 / 4096 * 32, 2392 / 4096 * 32
IPT2LMS = [[1, 100 / 1024, 210 / 1024], [1, -117 / 1024, 136 / 1024], [1, 33 / 1024, -693 / 1024]]
LMS2RGB = [[6632 / 2048, -4762 / 2048, 178 / 2048], [-1473 / 2048, 3846 / 2048, -325 / 2048], [-6 / 2048, -146 / 2048, 2200 / 2048]]


def inv(m):
    (a, b, c), (d, e, f), (g, h, i) = m
    det = a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)
    return [[(e * i - f * h) / det, (c * h - b * i) / det, (b * f - c * e) / det],
            [(f * g - d * i) / det, (a * i - c * g) / det, (c * d - a * f) / det],
            [(d * h - e * g) / det, (b * g - a * h) / det, (a * e - b * d) / det]]


def mul(m, v):
    return [sum(x * y for x, y in zip(row, v)) for row in m]


def pq(n):
    x = (max(n, 0) / 10000) ** M1
    return ((C1 + C2 * x) / (1 + C3 * x)) ** M2


def ipt(sig):
    """A BT.2020 signal on the display (gamma 2.4, PEAK nits, black 0) as I P T."""
    lin = [PEAK * min(1, max(0, v)) ** G for v in sig]
    return mul(inv(IPT2LMS), [pq(x) for x in mul(inv(LMS2RGB), lin)])


COLOURS = [[0.7, 0.3, 0.25], [0.3, 0.6, 0.3], [0.25, 0.3, 0.7], [0.7, 0.65, 0.25], [0.3, 0.65, 0.7], [0.6, 0.3, 0.6],
           [0.75, 0.55, 0.45], [0.4, 0.2, 0.15], [0.15, 0.3, 0.2], [0.5, 0.45, 0.4], [0.3, 0.3, 0.45]]


@unittest.skipUnless(shutil.which('docker') and os.path.exists(os.path.join(OUT, 'bin', 'vpd')),
                     'needs Docker and src/vpd/build')
class ChromaWeightTest(unittest.TestCase):
    cache = {}

    def lut(self, a, gamut='bt2020'):
        if (a, gamut) not in self.cache:
            r = subprocess.run(['docker', 'run', '--rm', '--platform', 'linux/arm64', '-v', f'{OUT}:/w', '-w', '/w',
                                'debian:bookworm-slim', 'sh', '-c',
                                f'./bin/vpd --dump-lut3d 1 --gamut {gamut} --gamut-map clip --gamma 2.4 '
                                f'--display-peak {PEAK} --display-black 0 --trim-cw {a}'],
                               capture_output=True, text=True, timeout=300)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.cache[(a, gamut)] = json.loads(r.stdout)
        return self.cache[(a, gamut)]

    def test_none_needs_no_table(self):
        self.assertEqual(self.lut(0)['on'], 0)

    def test_intensity_by_chroma(self):
        for a in (0.145, -0.145, 0.3, -0.4):
            lut = self.lut(a)
            self.assertEqual(lut['on'], 1)
            for c in COLOURS:
                i0, p0, t0 = ipt(c)
                i1, p1, t1 = ipt(through(lut, c))
                want = 1 + a * math.hypot(p0, t0)
                # 17 points an axis: within 0.006 of the intensity (the whole effect here is up to 0.07)
                self.assertAlmostEqual(i1 / i0, want, delta=0.006, msg=f'a {a} colour {c}')
                self.assertAlmostEqual(p1, p0, delta=0.004, msg=f'a {a} colour {c}')
                self.assertAlmostEqual(t1, t0, delta=0.004, msg=f'a {a} colour {c}')

    def test_grey_is_untouched(self):
        for a in (0.3, -0.4):
            for v in [i / 20 for i in range(21)]:
                for got in through(self.lut(a), [v, v, v]):
                    self.assertAlmostEqual(got, v, delta=0.002, msg=f'a {a} grey {v}')

    def test_before_the_gamut(self):
        """With a table for the display's gamut too: the chroma weight first, then that table."""
        cw, p3, both = self.lut(0.3), self.lut(0, 'p3'), self.lut(0.3, 'p3')
        for c in COLOURS:
            want = through(p3, through(cw, c))
            for got, w in zip(through(both, c), want):
                self.assertAlmostEqual(got, w, delta=0.01, msg=str(c))


if __name__ == '__main__':
    unittest.main()
