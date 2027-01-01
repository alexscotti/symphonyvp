#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""The curves that map SDR into the output's format (src/vpapi/sdrmap.py), run
through the kernel patch's matrices as the chip does."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'src', 'vpapi'))
import sdrmap as S  # noqa: E402

M = [[v / 2048 for v in r] for r in ((1285, 674, 89), (142, 1883, 23), (34, 180, 1834))]    # the kernel's ncl_709_2020


def chip(rgb, eo, oe):
    lin = [S.line(S.EO_X, [S.eo_light(c) for c in eo], v) for v in rgb]
    return [S.line(S.OE_X, oe, sum(m * x for m, x in zip(r, lin))) for r in M]


class SdrMapTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which('cc'), 'needs a C compiler')
    def test_hdmi_sdr_policy(self):
        patch = (Path(__file__).resolve().parents[1] / 'image/patches/kernel' /
                 '0031-sdr-into-the-output-format.patch').read_text()
        branch = patch[patch.index('+\t\tcase HDRTYPE_SDR:'):]
        branch = '\n'.join(line[1:] for line in branch.split(' \t\tdefault:', 1)[0].splitlines())
        mark = patch[patch.index('+\tvf->ext_signal_type &= ~VP_EXT_'):]
        mark = '\n'.join(line[1:] for line in mark.split('\n ', 1)[0].splitlines())
        source = r'''
#include <assert.h>
#include <stddef.h>
static const void *memchr_inv(const void *data, int value, size_t n) {
    const unsigned char *p = data;
    for (size_t i = 0; i < n; i++) if (p[i] != value) return p + i;
    return NULL;
}
''' + re.search(r'^\+(#define VP_EXT_SDR2020_YCC.*)$', patch, re.M).group(1) + r'''
_Static_assert((VP_EXT_SDR2020_YCC & 0xffff) == 0, "reserved AVI and FMM bits");
#define IS_HDMI_SRC(port) ((port) == 1)
enum { HDR_STATE_NULL, TVIN_YUV422, TVIN_YUV444, TVIN_YUV420, TVIN_RGB444 };
enum { EOTF_SDR, EOTF_HDR, EOTF_PQ, EOTF_HLG };
static struct metadata { int present_flag; } meta, *vf_dp = &meta;
static struct device {
    struct { int port; } parm;
    struct { int color_format, dolby_vision;
             struct { int hdr_state; struct { int eotf; } hdr_data; } hdr_info;
             struct { int cuva_on; } cuva_info;
             struct { int hdr10p_on; } hdr10p_info; } prop;
    struct { int dv_flag; } dv;
} dev, *devp = &dev;
enum { VD1_PATH, VD2_PATH, HDRTYPE_SDR, PROC_SDR_VP_MAP,
       PROC_BYPASS, BT709, BT2020, VFRAME_SOURCE_TYPE_HDMI };
static int vp_sdr_map = 1, force_sdr_out = 1, vp_ipt, vp_pkt_none, t7 = 1;
static int is_meson_t7_cpu(void) { return t7; }
static struct frame { int source_type, ext_signal_type; struct { int size; } vsif;
                      struct { unsigned char hdr10p_data[32]; } prop; }
    picture = {.source_type = VFRAME_SOURCE_TYPE_HDMI}, *vf = &picture;
static int sdr_process_mode[2], target_format[2], vd_path;
static void capture(int avi) {
    vf->ext_signal_type = (vf->ext_signal_type & ~0xff00) | avi;
''' + mark + r'''
}
static void check(int format, int avi, int mode, int target) {
    if (vf) capture(avi);
    sdr_process_mode[vd_path] = PROC_BYPASS;
    target_format[vd_path] = BT709;
    switch (format) {
''' + branch + r'''
    }
    assert(sdr_process_mode[vd_path] == mode && target_format[vd_path] == target);
}
int main(void) {
    dev.parm.port = 1;
    dev.prop.color_format = TVIN_YUV422;
    check(HDRTYPE_SDR, 0x0200, PROC_SDR_VP_MAP, BT2020);
    check(HDRTYPE_SDR, 0x6300, PROC_BYPASS, BT2020);
    check(HDRTYPE_SDR, 0x0200, PROC_SDR_VP_MAP, BT2020);
    dev.prop.color_format = TVIN_YUV444;
    check(HDRTYPE_SDR, 0x6300, PROC_BYPASS, BT2020);
    dev.prop.color_format = TVIN_RGB444;
    check(HDRTYPE_SDR, 0x6300, PROC_SDR_VP_MAP, BT2020);
    dev.prop.color_format = TVIN_YUV420;
    check(HDRTYPE_SDR, 0x6300, PROC_BYPASS, BT2020);
    dev.prop.hdr_info.hdr_state = 1;
    check(HDRTYPE_SDR, 0x6300, PROC_SDR_VP_MAP, BT2020);
    meta.present_flag = 1;
    check(HDRTYPE_SDR, 0x6300, PROC_BYPASS, BT2020);
    dev.prop.hdr_info.hdr_data.eotf = EOTF_HLG;
    check(HDRTYPE_SDR, 0x6300, PROC_SDR_VP_MAP, BT2020);
    dev.prop.hdr_info.hdr_data.eotf = EOTF_PQ;
    check(HDRTYPE_SDR, 0x6300, PROC_SDR_VP_MAP, BT2020);
    dev.prop.hdr_info.hdr_state = HDR_STATE_NULL;
    meta.present_flag = 0;
    dev.parm.port = 0;
    check(HDRTYPE_SDR, 0x6300, PROC_SDR_VP_MAP, BT2020);
    dev.parm.port = 1;
    dev.prop.cuva_info.cuva_on = 1;
    check(HDRTYPE_SDR, 0x6300, PROC_SDR_VP_MAP, BT2020);
    dev.prop.cuva_info.cuva_on = 0;
    dev.prop.dolby_vision = 1;
    check(HDRTYPE_SDR, 0x6300, PROC_SDR_VP_MAP, BT2020);
    dev.prop.dolby_vision = 0;
    dev.dv.dv_flag = 1;
    check(HDRTYPE_SDR, 0x6300, PROC_SDR_VP_MAP, BT2020);
    dev.dv.dv_flag = 0;
    picture.prop.hdr10p_data[4] = 0x8b;
    check(HDRTYPE_SDR, 0x6300, PROC_SDR_VP_MAP, BT2020);
    picture.prop.hdr10p_data[4] = 0;
    check(HDRTYPE_SDR, 0x6300, PROC_BYPASS, BT2020);
    vp_ipt = 1;
    check(HDRTYPE_SDR, 0x6300, PROC_SDR_VP_MAP, BT2020);
    vp_ipt = 0;
    vp_pkt_none = 1;
    check(HDRTYPE_SDR, 0x6300, PROC_SDR_VP_MAP, BT2020);
    vp_pkt_none = 0;
    vf = 0;
    check(HDRTYPE_SDR, 0, PROC_SDR_VP_MAP, BT2020);
    vf = &picture;
    check(HDRTYPE_SDR, 0x6200, PROC_SDR_VP_MAP, BT2020);
    check(HDRTYPE_SDR, 0x5300, PROC_SDR_VP_MAP, BT2020);
    t7 = 0;
    check(HDRTYPE_SDR, 0x6300, PROC_SDR_VP_MAP, BT2020);
    t7 = 1;
    picture.source_type = 0;
    check(HDRTYPE_SDR, 0x6300, PROC_SDR_VP_MAP, BT2020);
    picture.source_type = VFRAME_SOURCE_TYPE_HDMI;
    picture.vsif.size = 1;
    check(HDRTYPE_SDR, 0x6300, PROC_SDR_VP_MAP, BT2020);
    picture.vsif.size = 0;
    force_sdr_out = 4;
    check(HDRTYPE_SDR, 0x6300, PROC_SDR_VP_MAP, BT2020);
    force_sdr_out = 0;
    check(HDRTYPE_SDR, 0x6300, PROC_BYPASS, BT709);
    force_sdr_out = 1;
    vd_path = VD2_PATH;
    check(HDRTYPE_SDR, 0x6300, PROC_BYPASS, BT709);
    vd_path = VD1_PATH;
    vp_sdr_map = 0;
    for (int fmt = TVIN_YUV422; fmt <= TVIN_YUV420; fmt++) {
        dev.prop.color_format = fmt;
        check(HDRTYPE_SDR, 0x0200, PROC_BYPASS, BT709);
        check(HDRTYPE_SDR, 0x6300, PROC_BYPASS, BT2020);
        check(HDRTYPE_SDR, 0x0200, PROC_BYPASS, BT709);
    }
    force_sdr_out = 0;
    check(HDRTYPE_SDR, 0x6300, PROC_BYPASS, BT709);
    force_sdr_out = 1;
    dev.prop.color_format = TVIN_RGB444;
    check(HDRTYPE_SDR, 0x6300, PROC_BYPASS, BT709);
}
'''
        with tempfile.TemporaryDirectory() as d:
            exe = Path(d) / 'policy'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Werror', '-x', 'c', '-', '-o', exe],
                           input=source, text=True, check=True)
            subprocess.run([exe], check=True)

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
