#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""vpaudio's pure decisions on the host: tests/vpaudio_logic_test.c compiled
with the host's cc against src/vpaudio/logic.h. Skipped without a C compiler.
(The rest of vpaudio talks to the box's sound devices and is checked on the box.)

  python3 tests/test_vpaudio_logic.py
"""
import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, '..', 'src', 'vpaudio')


def cc():
    return shutil.which('cc') or shutil.which('gcc') or shutil.which('clang')


@unittest.skipUnless(cc(), 'needs a C compiler')
class VpaudioLogicTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as d:
            exe = os.path.join(d, 't')
            subprocess.run([cc(), '-O2', '-std=gnu11', '-Wall', '-Wextra', '-Werror', '-I', SRC,
                            os.path.join(HERE, 'vpaudio_logic_test.c'), '-o', exe, '-lm'], check=True)
            out = subprocess.run([exe], capture_output=True, text=True, timeout=60).stdout
        cls.results = {}
        for line in out.splitlines():
            word, _, rest = line.partition(' ')
            name, _, why = rest.partition(': ')
            cls.results[name] = (word, why)

    def test_no_check_fails(self):
        """Every check the C program ran, listed in a test below or not."""
        self.assertTrue(self.results, 'no check ran')
        self.assertEqual({n: why for n, (word, why) in self.results.items() if word != 'ok'}, {})

    def check(self, *names):
        for n in names:
            with self.subTest(n):
                self.assertIn(n, self.results, 'the check did not run')
                self.assertEqual(self.results[n][0], 'ok', self.results[n][1])

    def test_nothing_failed(self):
        self.assertEqual([n for n, (w, _) in self.results.items() if w != 'ok'], [])

    def test_bitstream_detection(self):
        self.check('detect_pcm', 'detect_ac3_first_burst', 'detect_ac3', 'detect_split_reads',
                   'detect_holds_through_a_gap', 'detect_back_to_pcm', 'detect_types',
                   'detect_pause_keeps_kind', 'detect_unknown_type')

    def test_stuck_capture(self):
        self.check('stuck_hbr_without_a_burst', 'stuck_waits_longer_each_time',
                   'stuck_never_with_a_bitstream', 'stuck_never_plain_pcm')

    def test_output_route(self):
        self.check('route_stereo', 'route_stereo_high_rate', 'route_ac3', 'route_dts', 'route_eac3',
                   'route_multichannel', 'route_truehd', 'route_dtshd_ma', 'route_hbr_unknown_yet',
                   'channels_hbr_no_count', 'channels_counted', 'channels_bitstream_no_count')

    def test_ring(self):
        self.check('delay_frames', 'ring_push', 'ring_peek', 'ring_wrap_push', 'ring_full', 'ring_order', 'ring_clear')

    def test_clock_servo(self):
        self.check('servo_holds_drift', 'servo_drift_never_far', 'servo_holds_negative_drift',
                   'servo_takes_up_an_offset', 'servo_coarse_clock', 'servo_limit', 'servo_limit_negative',
                   'frame_longer_no_jump', 'frame_shorter_no_jump',
                   'frame_longer_taken_up', 'frame_shorter_taken_up')

    def test_a_moved_delay(self):
        self.check('retarget_frame_playing', 'retarget_new_start', 'retarget_offset', 'retarget_far')


if __name__ == '__main__':
    unittest.main(verbosity=1)
