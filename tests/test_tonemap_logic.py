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
        cls.results = {}
        for src in ('tonemap_logic_test.c', 'tonemap_window_test.c', 'inbars_test.c', 'fbars_test.c',
                    'aspect_test.c', 'gs_test.c'):
            exe = os.path.join(cls.tmp.name, src[:-2])
            subprocess.run([cc(), '-O2', '-fwrapv', '-std=gnu11',  # the kernel's -fno-strict-overflow
                            '-Wall', '-Werror', '-Wno-unused-function', '-Wno-unused-variable',
                            '-I', os.path.join(HERE, 'tonemap_host'), '-I', SRC,
                            os.path.join(HERE, src), '-o', exe, '-lm'], check=True)
            r = subprocess.run([exe], capture_output=True, text=True, timeout=300,
                               env=dict(os.environ, VP_TEST_DATA=os.path.join(HERE, 'data')))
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

    def test_gpu_scaler_plan(self):
        for n in ('gs_crop_taller', 'gs_first_line', 'gs_last_line', 'gs_same_size', 'gs_smaller', 'gs_nonlinear',
                  'gs_no_picture', 'gs_window_past_the_screen', 'gs_2160p24_fits', 'gs_2160p30_does_not',
                  'gs_rate_unknown_taken', 'gs_1080p60_fits', 'gs_1080p60_doubled_fits', 'gs_even_lines', 'gs_pause',
                  'gs_bars_crop', 'gs_bars_top', 'gs_bars_absurd'):
            with self.subTest(n):
                self.check(n)

    def test_colour_conversion_does_not_overflow(self):
        for n in ('rgb_every_legal_code', 'rgb_fine_grey_exact', 'tun_px_12_bits', 'rgb_saturated_blue', 'rgb_yellow', 'rgb_red'):
            with self.subTest(n):
                self.check(n)

    def test_bars_scaled_to_the_copy(self):
        for n in ('bars_never_wrap', 'bars_scaled', 'bars_absurd_whole', 'bars_unknown_frame'):
            with self.subTest(n):
                self.check(n)


    def test_aspect_switching(self):
        for n in ('asp_snap_scope', 'asp_snap_full_frame', 'asp_snap_sticks', 'asp_snap_none', 'asp_pillarbox',
                  'asp_one_side_no_pillarbox',
                  'film_open_hold1', 'film_open_hold2', 'film_open_hold4', 'film_open_hold8',
                  'film_close_hold1', 'film_close_hold2', 'film_close_hold4', 'film_close_hold8',
                  'film_dark_hold1', 'film_dark_hold2', 'film_dark_hold4', 'film_dark_hold8',
                  'asp_subtitle_in_bar', 'asp_subtitle_reads_220', 'asp_no_narrower_from_full', 'asp_narrower_when_asked', 'asp_first_ratio_may_be_narrow',
                  'asp_wider_from_narrow', 'asp_moving_edges_no_bars', 'asp_uneven_sides_smaller_twice', 'asp_one_edge_of_the_pair_lit', 'asp_full_frame_dark_side',
                  'asp_wipe_is_a_cut', 'asp_dark_first_shot', 'asp_titles_on_black_first', 'asp_lit_edges_are_bars', 'asp_dark_shot_alone', 'asp_sides_in_scope_are_more_bars', 'asp_uneven_bars_no_ratio', 'asp_black_not_counted', 'asp_black_inside_candidate', 'asp_candidate_stick',
                  'asp_slow_without_jump', 'asp_opens_without_jump', 'asp_off',
                  'asp_strip_reads_239', 'asp_strip_at_the_top', 'asp_strip_at_the_foot',
                  'asp_both_deeper_still_taken', 'asp_strip_no_loop', 'asp_strip_from_the_start'):
            with self.subTest(n):
                self.check(n)

    def test_tunnel_copy(self):
        for n in ('tun_at word 0', 'tun_at word 1', 'tun_at line end',
                  'tun_copy third', 'tun_copy quarter', 'tun_copy shape',
                  'tun_edge_takes_the_same_surface', 'tun_edge_either_order', 'tun_thin_stroke_no_colour_borrowed',
                  'tun_own_sample_kept', 'tun_area_colour_kept', 'tun_smaller_of_two'):
            with self.subTest(n):
                self.check(n)

    def test_whole_10_bit_frame(self):
        for n in ('p10_patch', 'p10_pair', 'p10_line_end', 'p10_frame_round_trip', 'p10_letterbox_bars',
                  'p10_ok_1080', 'p10_ok_720_padded', 'p10_not_8_bit', 'p10_not_packed', 'p10_line_too_short',
                  'p10_odd_shapes', 'p10_pair_is_p10_px', 'p10_block_of_one', 'p10_block_means'):
            with self.subTest(n):
                self.check(n)

    def test_measured_area_and_record(self):
        for n in ('area_first_frame_not_new', 'area_bars_found', 'area_bars_lost', 'area_other_copy', 'record_layout'):
            with self.subTest(n):
                self.check(n)

    def test_receiver_payload_whole(self):
        for n in ('dvm_whole_real', 'dvm_whole_cut', 'dvm_whole_longer', 'dvm_whole_hole', 'dvm_whole_other_tail'):
            with self.subTest(n):
                self.check(n)

    def test_lut_write_timing(self):
        for n in ('vsp_unknown_not_steady', 'vsp_24', 'vsp_odd_interval_not_steady',
                  'vsp_odd_interval_not_averaged', 'vsp_steady_again', 'vsp_rate_change',
                  'vsp_odd_interval_60', 'vsp_pause_not_steady', 'vsp_after_pause', 'vsp_first_odd_waits', 'vsp_first_odd_corrected'):
            with self.subTest(n):
                self.check(n)

    def test_no_check_fails(self):
        """Every check the C programs ran, named in a test below or not: a
        check nobody listed must not be able to fail unseen (2026-12-27:
        lock_early_every_start had failed since it was written)."""
        self.assertTrue(self.results, 'no check ran')
        failed = {n: why for n, (word, why) in self.results.items() if word != 'ok'}
        self.assertEqual(failed, {})

    def test_source_direct(self):
        for n in ('pass_words', 'pass_words_round_trip', 'pass_words_limits', 'pass_area_same',
                  'pass_area_shrunk', 'pass_area_cropped', 'pass_area_clipped', 'pass_area_nothing',
                  'pass_l5_rewritten', 'pass_l5_second_payload', 'pass_l5_not_a_payload',
                  'pass_hp_fields', 'pass_hp_same_bytes', 'pass_hp_bad_sum',
                  'pass_ll_same_bytes', 'pass_ll_l11', 'pass_ll_standard_not', 'pass_ll_other_oui'):
            with self.subTest(n):
                self.check(n)

    def test_tvled_metadata(self):
        for n in ('dvm_crc_check_value', 'dvm_lines', 'dvm_intact_packets', 'dvm_intact_payload',
                  'dvm_damaged_copy', 'dvm_no_first', 'dvm_too_few', 'dvm_short', 'dvm_bad_shape',
                  'dvm_averaged', 'dvm_black', 'dvm_ycc_wrong_order', 'dvm_ycc_payload', 'dvm_bad_order',
                  'dvm_level1', 'dvm_level5', 'dvm_level_absent', 'dvm_level_cut', 'dvm_info', 'dvm_fill', 'dvm_fill_no_bars', 'dvm_fill_empty_range', 'dvm_l8', 'dvm_l8_lengths', 'dvm_l8_short', 'dvm_info_short',
                  'dvm_matrices', 'dvm_matrices_short', 'dvm_offsets_ipt', 'dvm_pixel_bins', 'dvm_pixel_black', 'dvm_pixel_white',
                  'dvm_matrices_ycc', 'dvm_offsets_ycc', 'dvm_pixel_bins_ycc', 'dvm_pixel_ycc_needs_its_offset',
                  'dvm_pixel_ycc_black', 'dvm_offsets_bad',
                  'dvm_parity_0', 'dvm_parity_1', 'dvm_parity_2', 'dvm_parity_3', 'dvm_parity_4',
                  'dvm_picture_not_by_lowest_bit'):
            with self.subTest(n):
                self.check(n)

    def test_saturation_matrix(self):
        for n in ('sat_one_is_the_matrix', 'sat_half', 'sat_099', 'sat_up', 'sat_coef_limits', 'sat_clamp',
                  'sat_other_bits_kept'):
            with self.subTest(n):
                self.check(n)

    def test_window(self):
        for n in ('frame_grows', 'bars_found', 'probe_then_shrink', 'flip_bars', 'mode0_no_bars',
                  'mode1_bars_again', 'mode3_no_bars', 'mode4_bars_found', 'mode4_whole_frame_measured',
                  'mode4_capture_whole', 'manual_then_bars',
                  'given_at_once', 'given_stays', 'given_wrong_corrected', 'given_changes',
                  'given_uneven_left_to_search', 'given_absurd_left_to_search',
                  'given_refused_then_found', 'given_with_crop_left_to_search',
                  'given_scaled_to_output', 'given_scaled_stays', 'given_scaled_columns',
                  'given_no_size_left_to_search'):
            with self.subTest(n):
                self.check(n)

    def test_input_bars(self):
        for n in ('letterbox', 'held_bars_cheap', 'subtitle_bottom_only', 'opens_up', 'pillarbox',
                  'black_frame', 'after_black', 'new_size', 'frame_packed_first_eye', 'frame_packed_sizes', 'frame_packed_only_when_told',
                  'never_counted', 'off'):
            with self.subTest(n):
                self.check(n)

    def test_tunnel_frame_bars(self):
        for n in ('fb_letterbox', 'fb_shifted', 'fb_subtitle_in_bar', 'fb_pillarbox', 'fb_all_black',
                  'fb_edges_film', 'fb_edges_text', 'fb_edges_soft_border'):
            with self.subTest(n):
                self.check(n)

    def test_output_clock_held_to_the_input(self):
        for n in ('lock_period', 'lock_wrap', 'lock_setpoint', 'lock_same_rate', 'lock_trim_slew', 'lock_frac_100ppm',
                  'lock_frac_minus', 'lock_frac_none', 'lock_frac_low_end', 'lock_frac_high_end',
                  'lock_holds_every_start', 'lock_setpoint_early', 'lock_err_early', 'lock_early_every_start'):
            with self.subTest(n):
                self.check(n)


if __name__ == '__main__':
    unittest.main(verbosity=1)
