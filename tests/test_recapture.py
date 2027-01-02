#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Exercise 0037 with measured recapture gaps, HDMI resets and genuine loss."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


@unittest.skipUnless(shutil.which('cc'), 'needs a C compiler')
class RecaptureTest(unittest.TestCase):
    def test_ipt_update_during_programming(self):
        patch = (Path(__file__).resolve().parents[1] /
                 'image/patches/kernel/0031-sdr-into-the-output-format.patch').read_text()
        added = [line[1:] for line in patch.splitlines() if line.startswith('+')]
        sample = '\n'.join(line for line in added if 'READ_ONCE(vp_ipt_seq)' in line)
        check = next(i for i, line in enumerate(added) if '!= cur_vp_ipt_seq' in line)
        ack = next(i for i, line in enumerate(added) if 'cur_vp_ipt_seq =' in line)
        source = r'''
#include <assert.h>
typedef unsigned int uint;
enum { VD1_PATH, VD2_PATH, SIG_HDR_MODE };
#define READ_ONCE(x) (x)
static uint vp_ipt_seq = 1, cur_vp_ipt_seq;
static int refresh(int vd_path, int retune) {
    int signal_change_flag = 0;
''' + sample + '\n' + '\n'.join(added[check:check+2]) + r'''
    if (retune) vp_ipt_seq++;
''' + '\n'.join(added[ack-1:ack+1]) + r'''
    return signal_change_flag;
}
int main(void) {
    assert(refresh(VD1_PATH, 1));
    assert(!refresh(VD2_PATH, 0));
    assert(refresh(VD1_PATH, 0));
    assert(!refresh(VD1_PATH, 0));
}
'''
        with tempfile.TemporaryDirectory() as d:
            exe = Path(d) / 'ipt'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Werror', '-x', 'c', '-', '-o', exe],
                           input=source, text=True, check=True)
            subprocess.run([exe], check=True)

    def test_packet_gate(self):
        patch = (Path(__file__).resolve().parents[1] /
                 'image/patches/kernel/0037-sdr-recapture-label.patch').read_text()
        code = patch.split('+static uint last_sdr_out', 1)[1].split('\n void hdmi_packet_process', 1)[0]
        gate = 'static uint last_sdr_out' + '\n'.join(line.removeprefix('+') for line in code.splitlines())
        dvmeta = (Path(__file__).resolve().parents[1] / 'src/tonemap/dvmeta.c').read_text()
        mark = dvmeta[dvmeta.index('void dvmeta_mark('):].split('\n}', 1)[0] + '\n}'
        defines = '\n'.join(line[1:] for line in patch.splitlines() if line.startswith('+#define VP_EXT_TVLED'))
        root = Path(__file__).resolve().parents[1]
        vpin = (root / 'src/vpin/vpin.c').read_text()
        apply = vpin[vpin.index('#define VP_IPT '):vpin.index('\n}', vpin.index('static void ipt_apply(')) + 2]
        driver = patch.split('+++ b/common_drivers/drivers/media/vin/tvin/vdin/vdin_drv.c')[1]
        start = '\n'.join(line[1:] for line in driver.split(' \t\tif (devp->parm.port !=', 1)[0].splitlines()
                          if line.startswith((' ', '+')))
        # 0037 moves packet cache declarations to file scope.
        packet = (root / 'image/patches/kernel/0010-hdr10-out.patch').read_text()
        hdr = packet[packet.index('+\t\tif (force_sdr_out == 4 && colormetry'):].split('\n+\t\t}', 1)[0]
        hdr = '\n'.join(line[1:] for line in hdr.splitlines()) + '\n}'
        helper = patch[patch.index('+bool vp_restore_sdr2020(',
                                   patch.index('+++ b/common_drivers/drivers/media/vout/hdmitx21/')):]
        helper = '\n'.join(line[1:] for line in helper.split('\n+#endif', 1)[0].splitlines())
        body = packet[packet.index(' \t\tif (vd_signal.signal_type == SIGNAL_SDR &&'):].split(' \t\tnotify_vd_signal', 1)[0]
        dedup = '\n'.join(line[1:] for line in body.splitlines() if not line.startswith('-'))
        # Apply the two cache updates to the original packet writer.
        lines = patch.splitlines()
        for i, line in enumerate(lines):
            if line.startswith('+') and line[1:].strip() == 'vp_idle_map = vp_sdr_map;':
                before, after = lines[i-1][1:], lines[i+1][1:]
                old = '\n'.join((before, after))
                self.assertIn(old, dedup)
                dedup = dedup.replace(old, '\n'.join((before, line[1:], after)))
        source = r'''
#include <assert.h>
#include <errno.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
typedef unsigned int uint;
typedef unsigned int u32;
enum { VMODE_LCD = 1, VMODE_DUMMY_ENCP };
enum vd_path_e { VD1_PATH, VD2_PATH, VD3_PATH };
enum vpp_index_e { VPP_TOP0, VPP_TOP1 };
enum { BT709, BT2020, SIGNAL_SDR, SIGNAL_INVALID };
enum { VFRAME_SOURCE_TYPE_HDMI = 1 };
enum { VIDTYPE_EXT_VP_TUNNEL = 0x8000 };
enum { VIDTYPE_COMPRESS = 1 };
struct vframe_s {
    int source_type, signal_type;
    struct { unsigned size; } vsif;
    int type_ext, type;
    unsigned ext_signal_type;
    struct { struct { int present_flag; } master_display_colour; } prop;
};
#define READ_ONCE(x) (x)
static uint dv_meta;
''' + defines + '\n' + mark + r'''
static struct vframe_s picture = {VFRAME_SOURCE_TYPE_HDMI, 16 << 8, {0}};
static uint restores;
static int force_sdr_out = 1, switch_policy, pq_packets;
static uint vp_sdr_map = 123, vp_oe_seq = 1, vp_pkt_again, vp_pkt_none, vp_ipt;
static uint *changed, new_value;
static uint vp_hdr10_out[4] = {600, 50, 600, 0};
#define DEFINE_SPINLOCK(name) int name
#define spin_lock_irqsave(lock, flags) do { assert(!*(lock)); (flags) = 0; *(lock) = 1; } while (0)
#define spin_unlock_irqrestore(lock, flags) do { assert(*(lock) && !(flags)); *(lock) = 0; \
    if ((lock) == &vp_idle_lock && switch_policy) { force_sdr_out = switch_policy; switch_policy = 0; } \
    if ((lock) == &vp_idle_lock && changed) { *changed = new_value; changed = NULL; } \
} while (0)
static int vp_idle_lock;
enum { T_BT709 = 1, C_BT2020 = 9, T_SMPTE_ST_2084 = 16 };
struct master_display_info_s {
    uint present_flag, features, primaries[3][2], white_point[2], luminance[2], max_content, max_frame_average;
};
static struct master_display_info_s drm_config_data;
static void hdmitx_set_drm_pkt(struct master_display_info_s *data) {
    assert(!vp_idle_lock);
    struct master_display_info_s vp_md;
    bool vp_hdr10 = false;
    uint colormetry = (data->features >> 30) & 1;
    uint hdr_transfer_feature = (data->features >> 8) & 255;
    uint hdr_color_feature = (data->features >> 16) & 255;
''' + hdr + r'''
    if (vp_hdr10) {
        assert(hdr_transfer_feature == 16 && drm_config_data.max_content == 600);
        pq_packets++;
        return;
    }
    assert(data->features == 0x7509010a && !data->present_flag);
    restores++;
}
struct device { void (*fresh_tx_hdr_pkt)(struct master_display_info_s *); } tx = {hdmitx_set_drm_pkt};
struct vinfo_s { struct device *vout_device; int mode; } info = {&tx};
struct hdmitx_dev {
    struct { int edid_spinlock, ready; } tx_comm;
    int hdr_transfer_feature, hdr_color_feature, colormetry;
} hdmi = {{0, 1}};
static struct hdmitx_dev *get_hdmitx21_device(void) { return &hdmi; }
enum { CONF_AVI_BT2020, SET_AVI_BT2020 };
static uint clears;
static void hdmi_drm_infoframe_set(void *data) {
    assert(!data && !vp_idle_lock && hdmi.tx_comm.edid_spinlock);
    clears++;
}
static void hdmi_avi_infoframe_config(int conf, int value) {
    assert(!vp_idle_lock && hdmi.tx_comm.edid_spinlock && clears == restores + 1);
    assert(conf == CONF_AVI_BT2020 && value == SET_AVI_BT2020);
    assert(hdmi.hdr_transfer_feature == T_BT709 && hdmi.hdr_color_feature == C_BT2020);
    restores++;
}
''' + helper + r'''
static unsigned long jiffies;
#define HZ 1000
#define time_after_eq(a,b) ((long)((a)-(b)) >= 0)
#define time_before(a,b) ((long)((a)-(b)) < 0)
#define IS_HDMI_SRC(port) ((port) >= 1 && (port) <= 4)
#define VDIN_FLAG_DEC_STARTED 1
#define pr_err(...) ((void)0)
#define mutex_unlock(lock) ((void)0)
#define vdin_start_dec(dev) result
void vp_idle_restart(void);
static void attempt(int index, int hdmi, int result) {
    int ret;
    struct dev { int index; struct { int port; } parm; int flags; } dev = {index, {hdmi}}, *devp = &dev;
    do {
''' + start + r'''
    } while (0);
    assert(!!dev.flags == !result && !vp_idle_lock);
}
#define started(index, hdmi) attempt(index, hdmi, 0)
static int output_format = BT2020, last_signal_type = SIGNAL_SDR;
static int target_format[3], on[3], dv;
static int is_video_layer_on(int i) { return on[i]; }
static int is_meson_t7_cpu(void) { return 1; }
static int is_amdv_on(void) { return dv; }
static int get_hdr_policy(void) { return 1; }
''' + gate + r'''
static uint input_seq, sends;
static bool supported = true;
#define access(path, mode) (strcmp(path, VP_IPT_SEQ) || supported ? 0 : -1)
static int read_file(const char *, char *, size_t);
static void write_file(const char *, const char *);
''' + apply + r'''
static int read_file(const char *path, char *text, size_t size) {
    assert(!strcmp(path, VP_IPT_SEQ) || !strcmp(path, VP_OE_SEQ));
    snprintf(text, size, "%u", !strcmp(path, VP_IPT_SEQ) ? input_seq : vp_oe_seq);
    return 0;
}
static void write_file(const char *path, const char *text) {
    if (!strcmp(path, VP_IPT)) vp_ipt = atoi(text);
    if (!strcmp(path, VP_IPT_SEQ)) input_seq = atoi(text);
    if (!strcmp(path, VP_OE_SEQ)) vp_oe_seq = atoi(text);
}
#define f_h(packet) (sends++)
static void send_sdr(uint features) {
    static uint last_hdr10_out[4];
    struct { uint features; } send_info = {features};
    struct { int signal_type; } vd_signal = {SIGNAL_SDR};
''' + dedup + r'''
}
static enum vd_path_e release_path;
#define idle(p) vp_idle_packet(&info, p, VPP_TOP0, true, NULL, NULL)
#define poll() vp_idle_packet(&info, VD1_PATH, VPP_TOP0, true, &release_path, NULL)
static void real(int target) {
    dv_meta = vp_ipt != 0;
    picture.type_ext = 0;
    dvmeta_mark(&picture);
    target_format[VD1_PATH] = target;
    assert(!vp_idle_packet(&info, VD1_PATH, VPP_TOP0, false, NULL, &picture));
    target_format[VD1_PATH] = BT709;
}
int main(int argc, char **argv) {
    int gaps[] = {1017,767,983,1083};
    assert(!idle(VD1_PATH)); /* no prior mapped packet */
    last_sdr_out = 1; last_oe_seq = vp_oe_seq;
    if (argc != 2 || strcmp(argv[1], "resend"))
        send_sdr(0x7509010a);
    if (argc == 2) {
        if (!strcmp(argv[1], "ownership")) {
            uint *fields[] = {&vp_sdr_map, &vp_pkt_none, &vp_pkt_again, &vp_ipt};
            uint values[] = {0, 1, 1, 2};
            for (int i = 0; i < 4; i++) {
                assert(idle(VD1_PATH));
                vp_oe_seq++;
                changed = fields[i];
                new_value = values[i];
                assert(!poll() && !changed && !restores && !clears);
                assert(poll() == (i == 0 || i == 2) && !vp_idle_held);
                *fields[i] = i ? 0 : 123;
                send_sdr(0x7509010a);
            }
            return 0;
        }
        if (!strcmp(argv[1], "pattern")) {
            assert(vp_idle_map == vp_sdr_map && sends == 1);
            assert(idle(VD1_PATH));
            vp_sdr_map = 0; /* ending a pattern with SDR Input set to Source */
            assert(poll() && !vp_idle_held && !restores);
            send_sdr(0x7509010a); /* native BT.2020 */
            assert(!vp_idle_map && !idle(VD1_PATH) && sends == 2);
            vp_sdr_map = 123; /* new pattern, same label */
            send_sdr(0x7509010a);
            assert(vp_idle_map == vp_sdr_map && idle(VD1_PATH) && sends == 2);
            return 0;
        }
        if (!strcmp(argv[1], "ready")) {
            assert(idle(VD1_PATH));
            vp_oe_seq++;
            hdmi.tx_comm.ready = 0;
            assert(!poll() && !poll() && !restores && !clears);
            jiffies = 7999;
            hdmi.tx_comm.ready = 1;
            assert(!poll() && !poll() && restores == 1 && clears == 1);
            jiffies++;
            assert(poll() && !poll() && restores == 1);
            return 0;
        }
        if (!strcmp(argv[1], "policy")) {
            assert(idle(VD1_PATH));
            vp_oe_seq++;
            switch_policy = 4; /* supported HDR10 setting after gate, before TX */
            assert(!poll() && force_sdr_out == 4);
            assert(!pq_packets && !restores && !clears && !drm_config_data.features);
            assert(poll() && !vp_idle_held);
            struct master_display_info_s real_frame = {.features = 0x7509010a};
            tx.fresh_tx_hdr_pkt(&real_frame);
            assert(pq_packets == 1); /* ordinary HDR10 conversion still works */
            return 0;
        }
        if (!strcmp(argv[1], "delayed")) {
            assert(idle(VD1_PATH));
            jiffies = 1900; started(0, 1);
            jiffies = 2200; started(0, 2);
            jiffies = 2300; assert(!poll() && vp_idle_held);
            jiffies = 7999; assert(!poll());
            jiffies = 8000; assert(poll() && !poll());
            last_signal_type = SIGNAL_SDR;
            jiffies = 0;
            vp_sdr_map = vp_idle_map = 0;
            picture.vsif.size = 32;
            real(BT2020);
            assert(idle(VD1_PATH));
            jiffies = 1900; started(0, 1);
            jiffies = 2200; started(0, 2);
            jiffies = 2300; assert(!poll() && vp_idle_held);
            jiffies = 5199; attempt(0, 1, -EFAULT);
            assert(!poll() && vp_idle_held);
            jiffies = 5200; started(0, 1);
            assert(poll() && !vp_idle_held && !poll());
            started(0, 1);
            assert(!poll() && !vp_idle_held);
            return 0;
        }
        if (!strcmp(argv[1], "loss")) {
            jiffies = 100; started(0, 1);
            jiffies = 500; assert(idle(VD2_PATH));
            jiffies = 8499; attempt(0, 1, -EFAULT);
            assert(!poll());
            jiffies = 8500; assert(poll() && !poll());
            return 0;
        }
        if (!strcmp(argv[1], "panasonic")) {
            /* Network timings from STOP_DEC; disc timings conservatively
             * include the gap from the last real VD1 frame. Last row adds
             * a late picture beyond the initial eight-second window. */
            const int runs[][3] = {{3919, 0, 4575}, {3356, 0, 3747},
                                   {3263, 7334, 7992}, {6503, 7156, 7825},
                                   {3263, 7334, 10333}};
            for (size_t i = 0; i < sizeof(runs) / sizeof(runs[0]); i++) {
                jiffies = 0;
                real(BT2020);
                assert(idle(VD1_PATH));
                for (int t = 1; t <= runs[i][2]; t++) {
                    jiffies = t;
                    if (t == runs[i][0] || t == runs[i][1]) started(0, 1);
                    assert(!poll() && vp_idle_held);
                }
                real(BT2020);
                assert(!vp_idle_held);
            }
            jiffies = 0;
            assert(idle(VD2_PATH));
            jiffies = 6328; started(0, 1);
            jiffies = 9327; assert(!poll() && idle(VD1_PATH));
            jiffies++; assert(poll() && !poll());
            return 0;
        }
        if (!strcmp(argv[1], "retune")) {
            jiffies = ~0UL - 1000;
            assert(idle(VD1_PATH));
            jiffies += 1400; started(0, 1);
            jiffies += 617;
            assert(!poll() && vp_idle_held);
            jiffies += 5982; assert(!poll());
            jiffies++; assert(poll() && !poll());
            last_signal_type = SIGNAL_SDR;
            real(BT2020);
            /* UHD: two successful starts before a 2.135 s gap. */
            jiffies = 0;
            assert(idle(VD1_PATH));
            jiffies = 525; started(0, 1);
            assert(!poll());
            jiffies = 1475; started(0, 1);
            assert(!poll());
            jiffies = 2135;
            assert(!poll() && vp_idle_held);
            real(BT2020);
            assert(!vp_idle_held);
            /* LLDV: multiple starts; rapid changes continue past 3.233 s. */
            picture.vsif.size = 32;
            real(BT2020);
            assert(idle(VD2_PATH));
            for (int i = 0; i < 8; i++) {
                jiffies += 900;
                started(0, 1);
                assert(!poll() && idle(VD1_PATH));
            }
            jiffies += 2999;
            started(1, 1); started(0, 0);
            assert(!poll() && idle(VD2_PATH));
            jiffies++;
            assert(poll() && !poll() && !restores);
            return 0;
        }
        if (!strcmp(argv[1], "expired")) {
            jiffies = 700;
            started(0, 1); /* pre-hold event must not count */
            assert(idle(VD1_PATH));
            jiffies += 8001;
            started(0, 1);
            vp_oe_seq++;
            assert(poll() && !restores && !poll());
            return 0;
        }
        if (!strcmp(argv[1], "mode")) {
            vp_oe_seq++; /* reset before the first fake */
            assert(idle(VD2_PATH) && restores == 1);
            assert(!poll() && idle(VD1_PATH) && restores == 1);
            vp_oe_seq++;
            assert(!poll() && !poll() && restores == 2);
            real(BT2020);
            send_sdr(0x7509010a);
            send_sdr(0x7509010a);
            assert(sends == 2);
            assert(idle(VD1_PATH));
            force_sdr_out = 3;
            vp_oe_seq++;
            assert(poll() && restores == 2 && !vp_idle_held);
            return 0;
        }
        if (!strcmp(argv[1], "resend")) {
            send_sdr(0x7509010a);
            ipt_apply(0); /* unknown boot state */
            assert(vp_oe_seq == 2);
            send_sdr(0x7509010a);
            ipt_apply(1);
            ipt_apply(1);
            send_sdr(0x7509010a);
            assert(sends == 2 && input_seq == 2);
            for (int i = 1; i <= 2; i++) {
                vp_oe_seq += i;
                send_sdr(0x7509010a);
                send_sdr(0x7509010a);
                assert(sends == 2 + i);
            }
            send_sdr(0x35010101);
            assert(sends == 5);
            ipt_apply(2);
            ipt_apply(1);
            ipt_apply(2);
            ipt_apply(0);
            assert(vp_oe_seq == 9 && input_seq == 2);
            supported = false;
            ipt_apply(1);
            ipt_apply(1);
            ipt_apply(0);
            assert(vp_oe_seq == 12 && input_seq == 2);
            return 0;
        }
        if (!strcmp(argv[1], "entry") || !strcmp(argv[1], "retry") ||
            !strcmp(argv[1], "source") || !strcmp(argv[1], "reset")) {
            bool source = !strcmp(argv[1], "source");
            ipt_on = 0;
            if (source) {
                vp_sdr_map = vp_idle_map = 0;
                picture.vsif.size = 32;
            }
            real(BT2020);
            assert(idle(VD1_PATH));
            jiffies += 500;
            ipt_apply(1);
            assert(!poll() && vp_idle_held);
            if (!strcmp(argv[1], "reset")) {
                vp_oe_seq++; /* actual mode reset while IPT is active */
                assert(!poll() && vp_idle_held && restores == 1);
                jiffies = 8000;
                assert(poll() && !vp_idle_held && !poll() && restores == 1);
                return 0;
            }
            jiffies += 1200;
            ipt_apply(strcmp(argv[1], "retry") != 0);
            assert(!poll() && idle(VD1_PATH));
            assert(last_oe_seq == vp_oe_seq && input_seq == 2);
            jiffies += source ? 1300 : 6300;
            assert(poll() && !vp_idle_held && !poll());
            return 0;
        }
        if (argv[1][0] == 'm') {
            real(BT2020);
            target_format[VD1_PATH] = BT2020;
            assert(idle(VD2_PATH));
            jiffies += 7999;
            target_format[VD1_PATH] = BT709;
            assert(idle(VD1_PATH));
            jiffies++;
            assert(poll() && release_path == VD1_PATH && !poll());
            return 0;
        }
        vp_sdr_map = vp_idle_map = 0;
        vp_ipt = 1;
        real(BT2020);
        vp_ipt = 0;
        target_format[VD1_PATH] = BT2020;
        if (argv[1][0] == 'p') {
            assert(idle(VD2_PATH));
            jiffies += 3000;
            assert(vp_idle_packet(&info, VD2_PATH, VPP_TOP0, true, &release_path, NULL));
            assert(release_path == VD2_PATH && !poll());
            return 0;
        }
        struct vframe_s replay = picture;
        assert(!vp_idle_packet(&info, VD1_PATH, VPP_TOP0, false, NULL, &replay));
        target_format[VD1_PATH] = BT709;
        assert(idle(VD1_PATH));
        jiffies += 2999;
        assert(!poll());
        jiffies++;
        assert(poll() && !poll());
        last_signal_type = SIGNAL_SDR;
        /* A recycled tunnel carrying ordinary HDR10 is not Dolby. */
        dv_meta = 0;
        vp_ipt = 1;
        dvmeta_mark(&picture);
        target_format[VD1_PATH] = BT2020;
        assert(!vp_idle_packet(&info, VD1_PATH, VPP_TOP0, false, NULL, &picture));
        target_format[VD1_PATH] = BT709;
        assert(!idle(VD1_PATH));
        return 0;
    }
    for (int i = 0; i < 4; i++) {
        assert(idle(VD1_PATH));
        jiffies += gaps[i];
        assert(!poll() && idle(VD2_PATH));
        real(BT2020);
        assert(!vp_idle_held);
    }
    vp_sdr_map = vp_idle_map = 0;
    assert(!idle(VD1_PATH));
    for (int mapped = 0; mapped <= 1; mapped++) {
        vp_sdr_map = vp_idle_map = mapped;
        vp_ipt = 1;
        real(BT2020);
        vp_ipt = 0;
        assert(idle(VD1_PATH));
        jiffies += 2367;
        assert(!poll() && idle(VD2_PATH));
        jiffies += mapped ? 5633 : 633;
        assert(poll() && !vp_idle_held);
        last_signal_type = SIGNAL_SDR;
    }
    vp_sdr_map = vp_idle_map = 0;
    vp_ipt = 1;
    real(BT2020);
    vp_ipt = 0;
    target_format[VD1_PATH] = BT2020; /* VD2 goes idle before VD1 */
    assert(idle(VD2_PATH));
    jiffies += 500;
    target_format[VD1_PATH] = BT709;
    assert(idle(VD1_PATH));
    jiffies += 2500;
    assert(poll() && !vp_idle_held && release_path == VD1_PATH);
    last_signal_type = SIGNAL_SDR;
    vp_ipt = 1;
    real(BT2020);
    vp_ipt = 0;
    target_format[VD1_PATH] = BT2020;
    assert(idle(VD2_PATH));
    jiffies += 3000;
    assert(poll() && !vp_idle_held && release_path == VD2_PATH);
    target_format[VD1_PATH] = BT709;
    last_signal_type = SIGNAL_SDR;
    /* No Source hold for HDR10, native SDR, or either passthrough. */
    real(BT2020);
    assert(!idle(VD1_PATH));
    picture.signal_type = 1 << 8;
    real(BT2020);
    assert(!idle(VD1_PATH));
    picture.signal_type = 16 << 8;
    picture.vsif.size = 32;
    vp_pkt_none = 1;
    real(BT2020);
    vp_pkt_none = 0;
    assert(!idle(VD1_PATH));
    vp_ipt = 2;
    real(BT2020);
    vp_ipt = 0;
    assert(!idle(VD1_PATH));
    real(BT2020); /* LLDV as PQ, no IPT */
    assert(idle(VD2_PATH));
    jiffies += 2999;
    assert(!poll() && idle(VD1_PATH));
    picture.vsif.size = 0;
    real(BT709);
    assert(!vp_idle_held && !idle(VD1_PATH));
    vp_ipt = 1;
    real(BT2020);
    assert(idle(VD1_PATH));
    vp_ipt = 0;
    jiffies += 2367;
    assert(!poll() && idle(VD2_PATH));
    real(BT709);
    assert(!vp_idle_held && !idle(VD1_PATH));
    vp_sdr_map = vp_idle_map = 123;
    int dv_gaps[] = {2334, 2251, 2367, 1901, 2017};
    for (int i = 0; i < 5; i++) {
        vp_ipt = 1;
        real(BT2020);
        assert(idle(VD1_PATH));
        jiffies += 100;
        assert(!poll());
        vp_ipt = 0; /* input matrices change, HDMI sequence does not */
        jiffies += dv_gaps[i] - 100;
        assert(!poll() && idle(VD2_PATH));
        real(BT2020);
    }
    vp_ipt = 1;
    real(BT2020);
    assert(idle(VD1_PATH));
    jiffies += 7999;
    assert(!poll() && idle(VD1_PATH));
    jiffies++;
    assert(poll() && !vp_idle_held && !poll());
    vp_ipt = 0;
    last_signal_type = SIGNAL_SDR;
    jiffies = ~0UL - 900;
    assert(idle(VD2_PATH));
    jiffies += 7999;
    assert(idle(VD1_PATH) && !poll());
    jiffies++;
    assert(poll() && !vp_idle_held && !poll());
    output_format = BT709;
    assert(!idle(VD1_PATH));
    output_format = BT2020;
    last_signal_type = SIGNAL_SDR;
    assert(!vp_idle_packet(&info, VD1_PATH, VPP_TOP1, true, NULL, NULL));
    for (int i = 0; i < 3; i++) {
        assert(idle(VD1_PATH));
        on[i] = 1;
        assert(!poll() && !vp_idle_held);
        assert(!idle(VD1_PATH) && !idle(VD2_PATH));
        on[i] = 0;
    }
    for (int i = 2; i <= 4; i++) {
        force_sdr_out = i;
        assert(!idle(VD1_PATH));
    }
    force_sdr_out = 1;
#define cancel(field, value, restore, send) do { \
    assert(idle(VD1_PATH)); field = value; \
    assert(poll() == send && !vp_idle_held && last_signal_type == SIGNAL_INVALID); \
    field = restore; last_signal_type = SIGNAL_SDR; \
} while (0)
    cancel(vp_sdr_map, 0, 123, true);
    cancel(vp_sdr_map, 124, 123, true);
    cancel(vp_pkt_none, 1, 0, false);
    cancel(vp_pkt_again, 1, 0, true);
    cancel(vp_ipt, 2, 0, false);
    cancel(dv, 1, 0, false);
    cancel(tx.fresh_tx_hdr_pkt, NULL, hdmitx_set_drm_pkt, true);
    cancel(force_sdr_out, 0, 1, true);
}
'''
        with tempfile.TemporaryDirectory() as d:
            exe = Path(d) / 'recapture'
            subprocess.run(['cc', '-std=c11', '-Wall', '-Werror', '-x', 'c', '-', '-o', exe],
                           input=source, text=True, check=True)
            for args in ([], ['mapped'], ['poll'], ['replay'], ['entry'], ['source'],
                         ['retry'], ['reset'], ['resend'], ['retune'], ['expired'], ['mode'],
                         ['delayed'], ['loss'], ['policy'], ['ready'], ['panasonic'], ['pattern'], ['ownership']):
                with self.subTest(args=args):
                    subprocess.run([exe, *args], check=True)
