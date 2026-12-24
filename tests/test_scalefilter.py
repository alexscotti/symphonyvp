#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""The video scaler's filter tables (src/vpapi/scalefilter.py)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'src', 'vpapi'))
import scalefilter as sf


class Rows(unittest.TestCase):
    def test_every_row_sums_to_one_and_fits_11_bits(self):
        for make in (sf.vertical_rows, sf.horizontal_rows):
            for sharp in range(sf.SHARP_MAX + 1):
                rows = make(sharp)
                self.assertEqual(len(rows), sf.PHASES)
                for r in rows:
                    self.assertEqual(sum(r), sf.ONE, (make.__name__, sharp, r))
                    self.assertTrue(all(-1024 <= c <= 1023 for c in r))

    def test_phase_0_is_the_pixel_itself_and_phase_half_is_its_own_mirror(self):
        for make, taps in ((sf.vertical_rows, 4), (sf.horizontal_rows, 8)):
            for sharp in (0, 5, 10):
                rows = make(sharp)
                want = [0] * taps
                want[taps // 2 - 1] = sf.ONE
                self.assertEqual(rows[0], want)
                self.assertEqual(rows[-1], rows[-1][::-1])

    def test_sharpness_0_is_the_kernels_own_kind(self):
        # the kernel's 7-bit bicubic at phase 1/2 is (-8, 72, 72, -8) / 128: Catmull-Rom
        self.assertEqual(sf.vertical_rows(0)[-1], [-32, 288, 288, -32])
        # Lanczos a=4 at phase 1/2, to the 11-bit step
        ideal = sf.kernel_rows(sf.lanczos(4), 8)[-1]
        for got, want in zip(sf.horizontal_rows(0)[-1], ideal):
            self.assertAlmostEqual(got / sf.ONE, want, delta=1.5 / sf.ONE)

    def test_sharper_keeps_more_fine_detail_and_overshoots_more(self):
        kept = [sf.kept(sf.vertical_rows(s), 0.33) for s in range(sf.SHARP_MAX + 1)]
        over = [sf.overshoot(sf.vertical_rows(s)) for s in range(sf.SHARP_MAX + 1)]
        for a, b in zip(kept, kept[1:]):
            self.assertGreaterEqual(b[0], a[0] - 1e-3)
            self.assertGreaterEqual(b[1], a[1] - 1e-3)
        for a, b in zip(over, over[1:]):
            self.assertGreaterEqual(b, a - 1e-3)
        # the figures the settings' help texts quote
        self.assertAlmostEqual(kept[0][0], 0.85, delta=0.015)
        self.assertAlmostEqual(kept[10][0], 0.96, delta=0.015)
        self.assertAlmostEqual(kept[10][1], 0.93, delta=0.015)
        self.assertAlmostEqual(over[0], 0.074, delta=0.01)
        self.assertAlmostEqual(over[10], 0.143, delta=0.01)
        h0, h10 = sf.horizontal_rows(0), sf.horizontal_rows(10)
        self.assertAlmostEqual(sf.kept(h0, 0.40)[0], 0.90, delta=0.015)
        self.assertAlmostEqual(sf.kept(h10, 0.40)[0], 0.97, delta=0.015)
        self.assertLess(sf.overshoot(h10), 0.15)

    def test_a_flat_field_stays_flat(self):
        for make in (sf.vertical_rows, sf.horizontal_rows):
            mean, least = sf.kept(make(10), 0.0)
            self.assertAlmostEqual(mean, 1.0)
            self.assertAlmostEqual(least, 1.0)


class Words(unittest.TestCase):
    def test_vertical_layout(self):
        """Two words a phase, (c0 << 16) | c1 then (c2 << 16) | c3, 11 bits
        each: the layout seen working on the box (2026-12-24)."""
        w = sf.table_words(sf.vertical_rows(0))
        self.assertEqual(len(w), 68)
        self.assertEqual(w[:2], [4, 0x4021])
        # the first three phases of the table loaded on the box that day
        self.assertEqual([hex(x) for x in w[2:8]],
                         ['0x200', '0x0', '0x7fc0200', '0x40000', '0x7f801ff', '0x90000'])

    def test_horizontal_layout(self):
        rows = sf.horizontal_rows(3)
        w = sf.table_words(rows)
        self.assertEqual(len(w), 134)
        self.assertEqual(w[:2], [8, 0x4021])

        def s11(v):
            return v - 2048 if v & 0x400 else v
        for p in (0, 1, 17, 32):
            got = []
            for part in (0, 1):                 # taps 0-3 of every phase, then taps 4-7
                a, b = w[2 + part * 66 + 2 * p], w[2 + part * 66 + 2 * p + 1]
                got += [s11(a >> 16), s11(a & 0x7ff), s11(b >> 16), s11(b & 0x7ff)]
            self.assertEqual(got, rows[p])

    def test_param_text_is_as_the_kernel_shows_an_array(self):
        v, h = sf.tables(8, 0)
        self.assertEqual(len(v.split(',')), 68)
        self.assertEqual(len(h.split(',')), 134)
        self.assertTrue(v.startswith('4,16417,512,0,'))
        self.assertNotIn(' ', v)


if __name__ == '__main__':
    unittest.main()
