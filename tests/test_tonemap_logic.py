#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""tonemap.ko's pure arithmetic and logic on the host: tests/tonemap_logic_test.c
compiled with the host's cc against src/tonemap's headers (kernel types and
helpers from tests/tonemap_host). Skipped without a C compiler.

  python3 tests/test_tonemap_logic.py
"""
import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, '..', 'src', 'tonemap')


def cc():
    return shutil.which('cc') or shutil.which('gcc') or shutil.which('clang')


@unittest.skipUnless(cc(), 'needs a C compiler')
class TonemapLogicTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        exe = os.path.join(cls.tmp.name, 't')
        subprocess.run([cc(), '-O2', '-fwrapv', '-std=gnu11',  # the kernel's -fno-strict-overflow
                        '-Wall', '-Werror', '-Wno-unused-function',
                        '-I', os.path.join(HERE, 'tonemap_host'), '-I', SRC,
                        os.path.join(HERE, 'tonemap_logic_test.c'), '-o', exe, '-lm'], check=True)
        r = subprocess.run([exe], capture_output=True, text=True, timeout=300)
        cls.results = {}
        for line in r.stdout.splitlines():
            word, _, rest = line.partition(' ')
            name, _, why = rest.partition(': ')
            cls.results[name] = (word, why)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def check(self, name):
        self.assertIn(name, self.results, 'the check did not run')
        word, why = self.results[name]
        self.assertEqual(word, 'ok', why)

    def test_colour_conversion_does_not_overflow(self):
        for n in ('rgb_every_legal_code', 'rgb_saturated_blue', 'rgb_yellow', 'rgb_red'):
            with self.subTest(n):
                self.check(n)

    def test_bars_scaled_to_the_copy(self):
        for n in ('bars_never_wrap', 'bars_scaled', 'bars_absurd_whole', 'bars_unknown_frame'):
            with self.subTest(n):
                self.check(n)


if __name__ == '__main__':
    unittest.main(verbosity=1)
