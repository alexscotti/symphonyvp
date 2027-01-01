#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""vpin's pure decisions on the host: tests/vpin_logic_test.c compiled with the
host's cc against src/vpin/logic.h. Skipped without a C compiler. (The rest of
vpin talks to the box's devices and is checked on the box.)

  python3 tests/test_vpin_logic.py
"""
import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, '..', 'src', 'vpin')


def cc():
    return shutil.which('cc') or shutil.which('gcc') or shutil.which('clang')


@unittest.skipUnless(cc(), 'needs a C compiler')
class VpinLogicTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as d:
            exe = os.path.join(d, 't')
            subprocess.run([cc(), '-O2', '-std=gnu11', '-Wall', '-Wextra', '-Werror', '-I', SRC,
                            os.path.join(HERE, 'vpin_logic_test.c'), '-o', exe], check=True)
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

    def test_rates(self):
        self.check('lock_dip', 'lock_missing', 'lock_film', 'lock_mixed', 'lock_rising', 'lock_slow', 'lock_partial',
                   'lock_ub820', 'lock_recovery', 'lock_watch_handoff', 'lock_no_loop', 'lock_whole', 'lock_other')
        self.check('rate_class', 'rate_60_not_fractional', 'median3', 'rate_watch_measured_60', 'rate_watch_three', 'rate_watch_steady', 'rate_watch_unknown_start', 'rate_watch_unknown_twice', 'rate_watch_unknown_in_a_row',
                   'rate_watch_never_read', 'rate_watch_lines', 'rate_watch_low_dips', 'rate_watch_to_fractional',
                   'rate_watch_low_dips_24', 'rate_watch_to_whole')

    def test_frame_packing_needs_a_rate(self):
        with open(os.path.join(SRC, 'vpin.c')) as f:
            code = f.read()
        start = code.index('static int set_3d(')
        source = r'''
#include <assert.h>
#include "logic.h"
static int out_3d, writes;
static double left_3d_at;
#define STEREO "stereo"
#define TX_CONFIG "config"
#define read_file(path, text, len) ((void)0)
#define logf_(...) ((void)0)
#define now_s() 1.0
static int display_has_fp(int h, int rate) { return h == 1080 && rate_class(rate, NULL) == 24; }
static int write_file(const char *path, const char *text) {
    assert(!strcmp(path, TX_CONFIG));
    assert(!strcmp(text, writes ? "3doff" : "3dfp"));
    writes++;
    return 0;
}
''' + code[start:code.index('\n}', start) + 2] + r'''
int main(void) {
    assert(!set_3d(1080, 0, 1) && !writes);
    assert(set_3d(1080, 2397, 1) && out_3d);
    assert(!set_3d(1080, 2400, 1) && out_3d);
    assert(!set_3d(1080, 0, 1) && out_3d && writes == 1);
    assert(!set_3d(1080, 2397, 1) && out_3d && writes == 1);
    assert(set_3d(0, 2400, 1) && !out_3d && writes == 2);
}
'''
        with tempfile.TemporaryDirectory() as d:
            exe = os.path.join(d, 'fp')
            subprocess.run([cc(), '-std=gnu11', '-Wall', '-Werror', '-I', SRC, '-x', 'c', '-', '-o', exe],
                           input=source, text=True, check=True)
            subprocess.run([exe], check=True)

    def test_rate_polls_keep_bypass_colour(self):
        with open(os.path.join(SRC, 'vpin.c')) as f:
            code = f.read()
        field = code.index('static int rx_field(')
        start = code.index('static char rx[2048];', code.index('int main('))
        end = code.index('\n', code.index('in_depth = rx[0]', start))
        source = r'''
#include <assert.h>
#include <time.h>
#include "logic.h"
#define RX_INFO "rx"
#define nanosleep(delay, rem) ((void)(delay))
#define fp_eye_height(fmt, lines) 0
static int reads;
static int read_file(const char *path, char *buf, size_t len) {
    const char *sample[] = {
        "Hactive: 1920\nVactive: 1080\nColor Space: 0-RGB\nColor Depth: 10\nFrame Rate: 2396\n",
        "Frame Rate: 2396\n", "", "Color Space: 1-YUV422\n", "", ""
    };
    assert(reads < LOCK_SAMPLES);
    snprintf(buf, len, "%s", sample[reads++]);
    return 0;
}
''' + code[field:code.index('\n}', field) + 2] + r'''
int main(void) {
    int src_w, src_h, cap_fp, cap_422, in_space, in_depth, watched_lines = 0;
''' + code[start:end] + r'''
    assert(reads == 6 && rate == 2397 && src_w == 1920 && src_h == 1080);
    assert(!cap_fp && !cap_422 && !interlaced && in_space == 0 && in_depth == 10);
    assert(!raw_input(1, 1, in_space, 1, 0));
    assert(!raw_input(1, 1, -1, 0, 1));
}
'''
        with tempfile.TemporaryDirectory() as d:
            exe = os.path.join(d, 'rx')
            subprocess.run([cc(), '-std=gnu11', '-Wall', '-Werror', '-I', SRC, '-x', 'c', '-', '-o', exe],
                           input=source, text=True, check=True)
            subprocess.run([exe], check=True)

    def test_input_colour(self):
        self.check('input_colour')

    def test_3d_422_flag(self):
        self.check('fp422_cycle', 'fp422_444_never')

    def test_relock(self):
        self.check('relock_standby_never', 'relock_backoff', 'relock_reset_by_no_clock', 'relock_capturing')

    def test_dolby_vision_damaged_picture(self):
        self.check('dv_kind', 'dv_matrices', 'dv_matrices_ipt_offsets', 'dv_matrices_short', 'dv_matrices_ycc', 'dv_matrices_ycc_offsets', 'dv_matrices_bad_offset', 'dvfix_whole_never', 'dvfix_other_input_never', 'dvfix_first_at_2s',
                   'dvfix_tries_then_said_once', 'dvfix_good_after_retry', 'dvfix_slow_start',
                   'dvfix_left_after_other_input', 'dvfix_left_after_whole_clip',
                   'dvfix_one_try_across_other_input', 'dvfix_again_after_absence')

    def test_frame_packing_layout(self):
        self.check('fp_layout')

    def test_interlaced_output_height(self):
        self.check('out_height_interlaced')

    def test_tunnel(self):
        self.check('tunnel_422', 'tunnel_422_copy_width')

    def test_colour_depth(self):
        self.check('tx_attr_depths', 'tx_attr_automatic')

    def test_file_change_stamps(self):
        self.check('fstamp_first_and_made', 'fstamp_each_field', 'fstamp_not_summed', 'fstamp_gone_and_back')

    def test_colour_files_first_seen(self):
        self.check('tx_ask_no_file_is_automatic', 'tx_ask_changes')

    def test_waiting_lines(self):
        self.check('waiting_flips_quiet', 'waiting_said')

    def test_menu_cleared_inside_the_buffer(self):
        self.check('osd_clear_clipped')

    def test_placements_line(self):
        self.check('placements_line_parses')

    def test_gpu_scaler_storage(self):
        self.check('store_whole')

    def test_low_latency_after_standard_dolby_vision(self):
        self.check('lldv_after_standard')

    def test_bypass(self):
        self.check('tx_attr_input', 'bypass_key', 'exact_input', 'keep_444', 'deep_444', 'raw_input', 'attr_cs', 'told_cs', 'pass_lldv', 'out_wide', 'whole_frames')

    def test_source_direct(self):
        self.check('pass_dv')
        self.check('direct_has')
        self.check('hdr_direct')
        self.check('ipt_mode')



if __name__ == '__main__':
    unittest.main(verbosity=1)
