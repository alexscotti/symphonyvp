#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""vpd's 3D table that maps the tone mapped BT.2020 picture into the display's
gamut, through `vpd --dump-lut3d` (the aarch64 build, run in an arm64
container; skipped without Docker or a build of src/vpd/out).

The table is 17 points an axis on the output's Y'CbCr signal (12 bits, limited
range). A colour goes through it here as the hardware reads it, between the
8 points around it, and the result is decoded as the display will: BT.2020
for gamut p3 (the signal stays BT.2020), BT.709 for gamut bt709.

  python3 tests/test_vpd_gamut.py
"""
import itertools
import json
import os
import shutil
import subprocess
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, '..', 'src', 'vpd', 'out')
N, G = 17, 2.2
K = {'bt2020': (0.2627, 0.0593), 'bt709': (0.2126, 0.0722)}
# BT.709 light -> BT.2020 light (ITU-R BT.2087)
M709_2020 = ((0.6274, 0.3293, 0.0433), (0.0691, 0.9195, 0.0114), (0.0164, 0.0880, 0.8956))


def enc(sig, matrix):
    kr, kb = K[matrix]
    y = kr * sig[0] + (1 - kr - kb) * sig[1] + kb * sig[2]
    return [256 + 3504 * y, 2048 + 3584 * (sig[2] - y) / (2 * (1 - kb)), 2048 + 3584 * (sig[0] - y) / (2 * (1 - kr))]


def dec(code, matrix):
    kr, kb = K[matrix]
    y, cb, cr = (code[0] - 256) / 3504, (code[1] - 2048) / 3584, (code[2] - 2048) / 3584
    r, b = y + 2 * (1 - kr) * cr, y + 2 * (1 - kb) * cb
    return [r, (y - kr * r - kb * b) / (1 - kr - kb), b]


def through(lut, sig2020):
    """A BT.2020 signal through the table: the signal the display decodes."""
    idx = [min(N - 1 - 1e-9, max(0, c / 256)) for c in enc(sig2020, 'bt2020')]
    i0 = [int(x) for x in idx]
    f = [x - i for x, i in zip(idx, i0)]
    out = [0.0, 0.0, 0.0]
    for dy, db, dr in itertools.product((0, 1), repeat=3):
        w = (f[0] if dy else 1 - f[0]) * (f[1] if db else 1 - f[1]) * (f[2] if dr else 1 - f[2])
        k = (((i0[0] + dy) * N + i0[1] + db) * N + i0[2] + dr) * 3
        for c in range(3):
            out[c] += w * lut['data'][k + c]
    return dec(out, 'bt709' if lut['gamut'] == 'bt709' else 'bt2020')


def as2020(sig709):
    """A BT.709 signal's colour as a BT.2020 signal (gamma 2.2)."""
    lin = [v ** G for v in sig709]
    return [max(0.0, sum(m * x for m, x in zip(row, lin))) ** (1 / G) for row in M709_2020]


@unittest.skipUnless(shutil.which('docker') and os.path.exists(os.path.join(OUT, 'bin', 'vpd')),
                     'needs Docker and src/vpd/build')
class GamutTest(unittest.TestCase):
    cache = {}

    def lut(self, gamut, how='clip'):
        if (gamut, how) not in self.cache:
            r = subprocess.run(['docker', 'run', '--rm', '--platform', 'linux/arm64', '-v', f'{OUT}:/w', '-w', '/w',
                                'debian:bookworm-slim', 'sh', '-c',
                                f'./bin/vpd --dump-lut3d 1 --gamut {gamut} --gamut-map {how} '
                                '--display-peak 200 --display-black 0'], capture_output=True, text=True, timeout=300)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.cache[(gamut, how)] = json.loads(r.stdout)
        return self.cache[(gamut, how)]

    def test_bt2020_needs_no_table(self):
        self.assertEqual(self.lut('bt2020')['on'], 0)

    def test_grey_is_untouched(self):
        for gamut, how in itertools.product(('p3', 'bt709'), ('clip', 'relative', 'perceptual', 'saturation')):
            lut = self.lut(gamut, how)
            self.assertEqual(lut['on'], 1)
            for v in [i / 20 for i in range(21)]:
                for got in through(lut, [v, v, v]):
                    self.assertAlmostEqual(got, v, delta=0.002, msg=f'{gamut} {how} grey {v}')

    def test_bt709_is_encoded_as_bt709(self):
        lut = self.lut('bt709', 'clip')
        # everyday colours, given as BT.709 signals, come out as themselves, as near as 17 points an
        # axis allow for a conversion between two encodings (measured: up to 0.024 of the signal here;
        # the BT.2020 signal's P3 table below is within 0.02 everywhere inside)
        for c in ([0.8, 0.55, 0.45], [0.5, 0.5, 0.4], [0.35, 0.45, 0.3], [0.6, 0.6, 0.7], [0.2, 0.25, 0.3]):
            for got, want in zip(through(lut, as2020(c)), c):
                self.assertAlmostEqual(got, want, delta=0.03, msg=str(c))
        # BT.709's own primaries stay primaries (17 points an axis: the small channels are not exact)
        for i, c in enumerate(([1, 0, 0], [0, 1, 0], [0, 0, 1])):
            got = through(lut, as2020(c))
            self.assertGreater(got[i], 0.95)
            self.assertTrue(all(got[j] < 0.2 for j in range(3) if j != i), f'{c} -> {got}')
        # BT.2020's primaries, outside BT.709, end on BT.709's
        for i, c in enumerate(([1, 0, 0], [0, 1, 0], [0, 0, 1])):
            got = through(lut, c)
            self.assertGreater(got[i], 0.95)
            self.assertTrue(all(abs(got[j]) < 0.06 for j in range(3) if j != i), f'{c} -> {got}')

    def test_p3_keeps_what_fits_and_the_signal_stays_bt2020(self):
        lut = self.lut('p3', 'clip')
        worst = 0
        for c in itertools.product((0.1, 0.3, 0.5, 0.7, 0.9), repeat=3):   # all inside BT.709, so inside P3
            sig = as2020(c)
            worst = max(worst, max(abs(a - b) for a, b in zip(through(lut, sig), sig)))
        self.assertLess(worst, 0.02, 'colours inside P3 are not changed')
        # BT.2020 green is outside P3: it comes out less saturated, still as a BT.2020 signal
        got = through(lut, [0, 1, 0])
        self.assertGreater(got[0], 0.3)
        self.assertGreater(got[1], 0.9)

    def test_every_function_gives_a_valid_table(self):
        for how in ('perceptual', 'softclip', 'relative', 'saturation', 'desaturate', 'darken', 'clip'):
            lut = self.lut('p3', how)
            self.assertEqual((lut['on'], len(lut['data'])), (1, N ** 3 * 3), how)
            self.assertTrue(all(0 <= v <= 4095 for v in lut['data']), how)
            for c in ([1, 0, 0], [0, 1, 0], [0, 0, 1], [0, 1, 1], [1, 0, 1], [1, 1, 0], [1, 1, 1], [0, 0, 0]):
                got = through(lut, c)
                self.assertTrue(all(-0.05 <= v <= 1.05 for v in got), f'{how}: {c} -> {got}')


if __name__ == '__main__':
    unittest.main(verbosity=1)
