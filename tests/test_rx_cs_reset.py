#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Run the stable-signal reset branch from patch 0022 with traced register I/O."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


@unittest.skipUnless(shutil.which('cc'), 'needs a C compiler')
class ReceiverResetTest(unittest.TestCase):
    def test_stable_transitions(self):
        patch = (Path(__file__).resolve().parents[1] /
                 'image/patches/kernel/0022-hdmirx-core-reset-on-422.patch')
        added = '\n'.join(line[1:] for line in patch.read_text().splitlines()
                          if line.startswith('+') and not line.startswith('+++'))
        branch = added[added.index('if (vp_rx_cs_reset'):]
        source = r'''
#include <assert.h>
#include <stdbool.h>
typedef unsigned char u8;
enum { CHIP_ID_T7 = 7, E_COLOR_YUV422 = 1, YUV444 = 2, VP_CS_NONE = 255,
       TOP_SW_RESET = 0, SCDCS_TMDS_CONFIG_SCDC_IVCRX = 0x320 };
static struct { int chip_id; } rx_info = { CHIP_ID_T7 };
static struct { struct { int colorspace; } pre; struct { int sig_stable_cnt; } var; } rx[4];
static unsigned char vp_ready_cs[4] = {255, 255, 255, 255};
static bool vp_rx_cs_reset = true;
static int vp_rx_cs_resets, active, config, writes, reads, delays;
#define rx_pr(...) ((void)0)
static inline int hdmirx_rd_cor(int reg, int port) {
    assert(port == active && reg == 0x320);
    reads++;
    return config;
}
static void hdmirx_wr_top(int reg, int value, int port) {
    assert(port == active && reg == TOP_SW_RESET && value == 1 - writes);
    writes++;
}
static void udelay(int us) { assert(us == 1 && writes == 1); delays++; }
static void stable(int port, int cs, int tmds, int reset, int sample) {
    int before = vp_rx_cs_resets, ready = 0;
    active = port;
    config = tmds;
    reads = writes = delays = 0;
    rx[port].pre.colorspace = cs;
    rx[port].var.sig_stable_cnt = 10;
    do {
''' + branch + r'''
        ready = 1;
    } while (0);
    assert(ready == !reset && writes == 2 * reset && delays == reset);
    assert(vp_rx_cs_resets == before + reset && reads == sample);
    assert(vp_ready_cs[port] == cs);
    if (reset) assert(!rx[port].var.sig_stable_cnt);
}
int main(void) {
    stable(0, E_COLOR_YUV422, 0, 0, 0);
    stable(1, YUV444, 0, 0, 0);
    const int skip[] = {3, 1, 2, 0x83};
    for (int i = 0; i < 4; i++) {
        stable(0, YUV444, 0, 0, 0);
        stable(0, E_COLOR_YUV422, skip[i], 0, 1);
        stable(0, E_COLOR_YUV422, 0, 0, 0);
    }
    stable(1, E_COLOR_YUV422, 0, 1, 1);
    stable(1, E_COLOR_YUV422, 0, 0, 0);
    stable(0, YUV444, 3, 0, 0);
    stable(0, E_COLOR_YUV422, 0, 1, 1);
    stable(0, YUV444, 0, 0, 0);
    stable(0, E_COLOR_YUV422, 0x80, 1, 1);
    stable(0, YUV444, 0, 0, 0);
    vp_rx_cs_reset = false;
    stable(0, E_COLOR_YUV422, 0, 0, 0);
    vp_rx_cs_reset = true;
    stable(0, E_COLOR_YUV422, 0, 0, 0);
    rx_info.chip_id = 6;
    stable(0, YUV444, 0, 0, 0);
    stable(0, E_COLOR_YUV422, 0, 0, 0);
}
'''
        with tempfile.TemporaryDirectory() as d:
            exe = Path(d) / 'rx'
            subprocess.run(['cc', '-std=c11', '-x', 'c', '-', '-o', exe],
                           input=source, text=True, check=True)
            subprocess.run([exe], cwd=d, check=True)


if __name__ == '__main__':
    unittest.main()
