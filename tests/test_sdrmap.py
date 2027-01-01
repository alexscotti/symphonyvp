#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""The curves that map SDR into the output's format (src/vpapi/sdrmap.py), run
through the kernel patch's matrices as the chip does."""
import os
from pathlib import Path
import re
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'src', 'vpapi'))
import sdrmap as S  # noqa: E402

M = [[v / 2048 for v in r] for r in ((1285, 674, 89), (142, 1883, 23), (34, 180, 1834))]    # the kernel's ncl_709_2020


def chip(rgb, eo, oe):
    lin = [S.line(S.EO_X, [S.eo_light(c) for c in eo], v) for v in rgb]
    return [S.line(S.OE_X, oe, sum(m * x for m, x in zip(r, lin))) for r in M]


class SdrMapTest(unittest.TestCase):
    def test_t7_limited_grey_ramp(self):
        # Project the observed +1 code capture bias separately from the chip.
        patch = (Path(__file__).resolve().parents[1] / 'image/patches/kernel' /
                 '0031-sdr-into-the-output-format.patch').read_text()
        row = [230, 594, 52]
        for i, value in re.findall(r'hdr_mtx_param\.mtx_out\[([012])\] = (\d+);', patch):
            row[int(i)] = int(value)
        for args in (('2.2', 200), ('2.4', 100), ('bt1886', 100, 0.05)):
            eo, oe = S.curves(*args)
            for step in (1, 4):  # 10-bit and expanded 8-bit legal levels
                levels = range(64, 941, step)
                ramp = []
                for y in levels:
                    x = (y - 64) * 1192 / 1024**2
                    rgb = chip([x] * 3, eo, oe)
                    ramp.append(64 + sum(a * b for a, b in zip(row, rgb)) / 4096)
                self.assertTrue(all(a < b for a, b in zip(ramp, ramp[1:])))
                self.assertLessEqual(ramp[-1], 940)
                # Unbiased model sanity bound; white remains about two codes low.
                self.assertLessEqual(max(abs(v - y) for v, y in zip(ramp, levels)), 2.0)
                # Absolute capture gate with the measured bias, not a differential.
                self.assertLessEqual(max(abs(v + 1 - y) for v, y in zip(ramp, levels)), 1.5)

    def test_axes(self):
        self.assertEqual((len(S.EO_X), len(S.OE_X), S.EO_X[-1]), (143, 149, 1.0))
        self.assertEqual(S.eo_code(1 / 1024), 360448, "the kernel's own identity table's second point")
        self.assertEqual(S.eo_code(1), 0x7ffff)

    def test_grey_comes_back(self):
        for args in (('2.2', 200), ('2.4', 100), ('bt1886', 100, 0.05), ('bt1886', 200, 0)):
            eo, oe = S.curves(*args)
            self.assertEqual((eo, oe), (sorted(eo), sorted(oe)))
            self.assertTrue(all(0 <= v <= 0x7ffff for v in eo) and all(0 <= v <= 4095 for v in oe))
            worst = max(abs(chip([k / 1023] * 3, eo, oe)[0] - 4095 * k / 1023) for k in range(1024))
            self.assertLess(worst, 1.6, f'{args}: 12-bit codes')

    def test_colours(self):
        eo, oe = S.curves('2.2', 200)
        for rgb in ((1, 0, 0), (0, 1, 0), (0, 0, 1), (0.8, 0.5, 0.4), (0.1, 0.05, 0.2)):
            want = [4095 * sum(m * v ** 2.2 for m, v in zip(r, rgb)) ** (1 / 2.2) for r in M]
            for a, b in zip(chip(rgb, eo, oe), want):
                self.assertLess(abs(a - b), 6, rgb)

    def test_pq(self):
        eo, oe = S.curves('2.4', 1000, pq_white=203)
        self.assertAlmostEqual(chip([1] * 3, eo, oe)[0] / 4095, 0.5807, 3)       # BT.2408: 58 %
        for v in (0.1, 0.25, 0.5, 0.75):
            self.assertLess(abs(chip([v] * 3, eo, oe)[0] - 4095 * S.pq(203 * v ** 2.4)), 6, v)

    def test_token(self):
        a, b = S.curves('2.2', 200), S.curves('2.4', 200)
        self.assertEqual(S.token(*a), S.token(*S.curves('2.2', 200)))
        self.assertNotEqual(S.token(*a), S.token(*b))
        self.assertTrue(0 < S.token(*a) < 2 ** 32)


if __name__ == '__main__':
    unittest.main()
