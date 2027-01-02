// SPDX-License-Identifier: GPL-2.0-or-later
/*
 * pass.c - Source Direct (part of tonemap.ko; the formats are in pass_math.h).
 *
 * The picture goes to the display in the format it came in, with the film's
 * own metadata, resized and placed by the box but not tone mapped. What this
 * file does of that, as each frame goes to the video layer (hold.c, the
 * video layer's vsync, interrupt context):
 *
 * Standard ("TV-led") Dolby Vision (pass_dv, set by the capture's starter):
 *   the chip's Dolby core 3 is put behind the video processing, in its
 *   output mode 1: it packs the 12-bit I P T picture into the tunnel and
 *   puts the frame's own metadata into it (dvmeta.c read it from the frame;
 *   its level 5 is rewritten for the picture's place in the output). The
 *   display is told with the Dolby packet (the transmitter's own function).
 *   The kernel passes the picture through its HDR block untouched but for
 *   one matrix (kernel patch 0029, vp_ipt 2).
 *   Nothing of Dolby's is used: the core is a block of the chip, driven by
 *   the registers the kernel's own driver writes, with values measured on
 *   the Cube (2026-12-27: of its 26 colour registers the mode uses a scale
 *   and three offsets). The core need not have the Dolby module loaded.
 *
 * HDR10+ (pass_hp, set while such an input is to be sent on):
 *   the packet the source sent with a frame (the receiver hands it on with
 *   the frame, kernel patch 0016) goes out with that frame, through the
 *   transmitter's own function. The picture is HDR10 and is passed on by the
 *   kernel's own handling.
 *
 * Low latency Dolby Vision (pass_ll, set by the capture's starter for such an
 *   input): the picture is PQ video and goes on as any picture does; the
 *   source's own Dolby packet goes out with it, through the transmitter's
 *   function, and the kernel sends no HDR packet of its own meanwhile
 *   (vp_pkt_none, kernel patch 0033).
 *
 * Every picture (pass_exact, set with Processing on Bypass): the video
 *   layer's brightness and contrast stage is out of the path (VPP_VADJ1_MISC
 *   below): it cuts off what is blacker than video black. And the samples
 *   are no longer called full range for the video path, which would make
 *   limited range of them: they go out as they are, and the display is told
 *   their range, and that they are RGB when they are (pass_cs, from the
 *   capture's starter, which has vdin store them unconverted): the AVI
 *   InfoFrame through the kernel's vp_tx_avi (patch 0032).
 *
 *   /sys/module/tonemap/parameters/pass_ll     1: a low latency Dolby Vision input's packet goes out
 *   /sys/module/tonemap/parameters/pass_cs     the output's colour format for the display's packets:
 *                                              0 RGB, 1 4:2:2, 2 4:4:4, 3 4:2:0, -1 not known
 *   /sys/module/tonemap/parameters/pass_can    what this kernel can: bit 0 the AVI InfoFrame, bit 1
 *                                              no packets of its own
 *   /sys/module/tonemap/parameters/pass_exact  1: samples below video black are kept
 *   /sys/module/tonemap/parameters/pass_dv     1: a standard Dolby Vision picture goes out as one
 *   /sys/module/tonemap/parameters/pass_hp     1: an HDR10+ input's packets go out with its frames
 *   /sys/module/tonemap/parameters/pass_osd    what the box draws over the picture (vpin): kept in the
 *                                              active area a Dolby Vision picture's metadata names
 *   /sys/module/tonemap/parameters/pass_dither 1: the output's dither left on, to compare
 *   /sys/module/tonemap/parameters/pass_state  what is being sent
 */
#include <linux/kernel.h>
#include <linux/module.h>
#include <linux/moduleparam.h>
#include <linux/string.h>
#include <linux/amlogic/media/vfm/vframe.h>
#include <linux/amlogic/media/vout/vinfo.h>
#include <linux/amlogic/media/vout/vout_notify.h>

#include "tonemap_uapi.h"
#include "hold.h"
#include "pass_math.h"

static uint pass_dv;
module_param(pass_dv, uint, 0644);
MODULE_PARM_DESC(pass_dv, "Source Direct: a standard Dolby Vision picture goes out as one: 1 on, 0 off (default)");
static uint pass_hp;
module_param(pass_hp, uint, 0644);
MODULE_PARM_DESC(pass_hp, "Source Direct: an HDR10+ input's packets go out with its frames: 1 on, 0 off (default)");
static uint pass_exact;
module_param(pass_exact, uint, 0644);
MODULE_PARM_DESC(pass_exact, "Bypass: samples below video black are kept: 1 on, 0 off (default)");
static uint pass_ll;
module_param(pass_ll, uint, 0644);
MODULE_PARM_DESC(pass_ll, "Source Direct: a low latency Dolby Vision input's packet goes out: 1 on, 0 off (default)");
static uint pass_dither;
module_param(pass_dither, uint, 0644);
MODULE_PARM_DESC(pass_dither, "the output's dither left as the kernel sets it, to compare: 1 left, 0 taken off (default)");
static uint pass_osd[6];
static int pass_osd_n;
module_param_array(pass_osd, uint, &pass_osd_n, 0644);
MODULE_PARM_DESC(pass_osd, "what the box draws over the picture, from vpin: x,y,width,height in the graphics layer's pixels, then the layer's width,height (a width of 0: nothing)");
static int pass_cs = -1;
module_param(pass_cs, int, 0644);
MODULE_PARM_DESC(pass_cs, "the output's colour format for the display's packets: 0 RGB, 1 4:2:2, 2 4:4:4, 3 4:2:0, -1 not known (default)");
static uint pass_can;
module_param(pass_can, uint, 0444);
MODULE_PARM_DESC(pass_can, "what the kernel can: bit 0 the AVI InfoFrame set (vp_tx_avi), bit 1 no packets of its own (vp_pkt_none)");
static char pass_state[160] = "off";
module_param_string(pass_state, pass_state, sizeof(pass_state), 0444);
MODULE_PARM_DESC(pass_state, "Source Direct: what is being sent");

int VSYNC_WR_MPEG_REG(u32 adr, u32 val);
u32 VSYNC_RD_MPEG_REG(u32 adr);
int aml_read_vcbus(unsigned int reg);
void aml_write_vcbus(unsigned int reg, unsigned int val);

/* Dolby core 3 on the T7 (the kernel's amdv_hw.c, dv_core3_set) */
#define CORE3 0x3600
#define CORE3_MODE (CORE3 + 0x01)		/* 1: I P T 12 bits, tunnelled */
#define CORE3_DM (CORE3 + 0x06)			/* 26 colour registers */
#define CORE3_DM_N 26
#define CORE3_DM_SCALE 12			/* 0x1000 is one (0xfff takes a code off every sample) */
#define CORE3_DM_OFF_I 13			/* the three samples' offsets */
#define CORE3_MD (CORE3 + 0x24)			/* the metadata's words */
#define CORE3_MD_DONE (CORE3 + 0x03)
#define CORE3_CLKGATE (CORE3 + 0xf0)
#define CORE3_SWAP0 (CORE3 + 0xf1)		/* bit 0: the core on */
#define CORE3_DIAG (CORE3 + 0xf8)
#define VPP_AMDV_CTRL 0x1d93			/* bit 3: core 3 in the output path */
#define CORE3_HOLD 0x10				/* lines (the kernel's vsize_hold) */
/* The video layer's brightness and contrast stage (bits 0 and 1: on). On, it
 * keeps the first sample at or above 256 of 4096, video black: right for
 * luma, and it took every I below that up to it (measured 2026-12-27: I equal
 * on 45 % of a frame's pixels with it on, on all of them with it off). */
#define VPP_VADJ1_MISC 0x3280

/* The transmitter's last stage (VPU_HDMI_DITH_CNTL, the kernel's
 * hdmitx21_dither_config): bit 4 dithers an 8-bit output. The kernel sets it
 * at every 8-bit mode set unless its own Dolby Vision is on, which ours
 * never is: read set with a standard Dolby Vision picture going out
 * (2027-01-01, 0x410, with Source Direct and with Bypass). The tunnel's
 * bytes are data, not samples, and Bypass sends samples on as they are. */
#define VPU_HDMI_DITH_CNTL 0x27fc
#define DITH_EN (1u << 4)

#define PASS_AGAIN 48				/* frames between two sendings of an unchanged packet */

static bool dv_on;				/* core 3 is in the path */
static u32 vadj_was;				/* VPP_VADJ1_MISC's two bits as they were found */
static u32 dv_words;				/* metadata words written last */
static u32 dv_since;				/* frames since the Dolby packet was sent */
static unsigned long dv_frames, dv_newest, dv_none, dv_big;
static u32 dv_bars[4];
static u8 dv_pay[DVM_MAX_PAYLOAD];
static u32 dv_w[PASS_MD_WORDS];

static bool hp_on;				/* an HDR10+ packet is being sent */
static u8 hp_last[24];
static u32 hp_since, hp_gone;
static unsigned long hp_frames, hp_sent;

static uint *pkt_again;				/* the kernel's vp_pkt_again (patch 0029), when it has one */
static uint *pkt_none;				/* ... vp_pkt_none (patch 0033) */
static void (*tx_avi)(int cs, int q, int yq);	/* ... vp_tx_avi (patch 0032) */

static bool ll_on;				/* a low latency Dolby packet is being sent */
static u8 ll_last[10];
static u32 ll_since, ll_gone;
static unsigned long ll_frames, ll_sent;

static u32 in_full;				/* the frames taken from vdin are full range (pass_mark) */
static bool avi_on;				/* the AVI InfoFrame is ours */
static int avi_cs, avi_full;
static u32 avi_since;
static unsigned long avi_sent;

static struct vout_device_s *tx(const struct vinfo_s **vi)
{
	const struct vinfo_s *v = get_current_vinfo();

	if (vi)
		*vi = v;
	return v && v->mode == VMODE_HDMI ? v->vout_device : NULL;
}

/* The kernel sends its own packets for the picture again (the ones a Dolby or
 * HDR10+ packet's end took away: the colorimetry, the HDR one). */
static void kernel_packets_again(void)
{
	if (pkt_again)
		WRITE_ONCE(*pkt_again, 1);
}

static void dv_packet(bool on)
{
	struct vout_device_s *dev = tx(NULL);
	struct dv_vsif_para para;

	if (!dev || !dev->fresh_tx_vsif_pkt)
		return;
	if (!on) {
		dev->fresh_tx_vsif_pkt(EOTF_T_NULL, YUV422_BIT12, NULL, true);
		kernel_packets_again();
		return;
	}
	memset(&para, 0, sizeof(para));
	para.vers.ver2.dobly_vision_signal = 1;	/* the display maps: not low latency */
	dev->fresh_tx_vsif_pkt(EOTF_T_DOLBYVISION, RGB_8BIT, &para, false);
}

/* The brightness and contrast stage out of the path: at the start, and
 * whenever the kernel turns it on again. */
static void vadj_off(void)
{
	u32 vadj = VSYNC_RD_MPEG_REG(VPP_VADJ1_MISC);

	if (vadj & 3) {
		vadj_was |= vadj & 3;
		VSYNC_WR_MPEG_REG(VPP_VADJ1_MISC, vadj & ~3u);
	}
}

static void vadj_back(void)
{
	if (vadj_was)
		VSYNC_WR_MPEG_REG(VPP_VADJ1_MISC, VSYNC_RD_MPEG_REG(VPP_VADJ1_MISC) | vadj_was);
	vadj_was = 0;
}

/* The output's dither off: at the start, and whenever a mode set turns it
 * on again. */
static u32 dith_was;				/* the register as we left it, 0: not ours */

static void dith_off(void)
{
	u32 d = aml_read_vcbus(VPU_HDMI_DITH_CNTL);

	if (d & DITH_EN) {
		dith_was = d & ~DITH_EN;
		aml_write_vcbus(VPU_HDMI_DITH_CNTL, dith_was);
	}
}

/* ... and on again, unless a mode set has written the register since (its
 * value is then the new mode's: no dither for a deeper output). */
static void dith_back(void)
{
	if (dith_was && aml_read_vcbus(VPU_HDMI_DITH_CNTL) == dith_was)
		aml_write_vcbus(VPU_HDMI_DITH_CNTL, dith_was | DITH_EN);
	dith_was = 0;
}

static void dv_stop(void)
{
	if (!dv_on)
		return;
	VSYNC_WR_MPEG_REG(VPP_AMDV_CTRL, VSYNC_RD_MPEG_REG(VPP_AMDV_CTRL) & ~8u);
	VSYNC_WR_MPEG_REG(CORE3_SWAP0, 0);
	dv_on = false;
	dv_words = 0;
	dv_packet(false);
}

/* Core 3 programmed for this frame: the kernel's own sequence, with our
 * values. w x h: the output frame. */
static void dv_core3(u32 w, u32 h, const u32 *md, u32 n)
{
	u32 i;

	VSYNC_WR_MPEG_REG(CORE3_CLKGATE, 0);
	VSYNC_WR_MPEG_REG(CORE3 + 0xf2, ((w + 0xc0) << 16) | (h + 0x40 + CORE3_HOLD * 2));
	VSYNC_WR_MPEG_REG(CORE3 + 0xf3, (w << 16) | h);
	VSYNC_WR_MPEG_REG(CORE3 + 0xf4, (0x80 << 16) | CORE3_HOLD);
	VSYNC_WR_MPEG_REG(CORE3 + 0xf5, (0x04 << 16) | CORE3_HOLD);
	VSYNC_WR_MPEG_REG(CORE3 + 0xf6, 0);
	VSYNC_WR_MPEG_REG(CORE3 + 0xf7, 0x10000000);
	VSYNC_WR_MPEG_REG(CORE3 + 5, 7);
	VSYNC_WR_MPEG_REG(CORE3 + 4, 4);
	VSYNC_WR_MPEG_REG(CORE3 + 4, 2);
	VSYNC_WR_MPEG_REG(CORE3 + 2, 1);
	VSYNC_WR_MPEG_REG(CORE3_MODE, 1);
	VSYNC_WR_MPEG_REG(CORE3_MODE, 1);
	if (!dv_on)
		for (i = 0; i < CORE3_DM_N; i++)
			VSYNC_WR_MPEG_REG(CORE3_DM + i, i == CORE3_DM_SCALE ? 0x1000 :
					  i == CORE3_DM_OFF_I + 1 || i == CORE3_DM_OFF_I + 2 ? 0x800 : 0);
	for (i = 0; i < n; i++)
		VSYNC_WR_MPEG_REG(CORE3_MD + i, md[i]);
	for (; i < dv_words || (!dv_on && i < PASS_MD_WORDS); i++)
		VSYNC_WR_MPEG_REG(CORE3_MD + i, 0);
	dv_words = n;
	VSYNC_WR_MPEG_REG(CORE3_MD_DONE, 1);
	VSYNC_WR_MPEG_REG(CORE3_DIAG, 0);
	VSYNC_WR_MPEG_REG(CORE3_SWAP0, 1);
	if (!dv_on)
		VSYNC_WR_MPEG_REG(VPP_AMDV_CTRL, VSYNC_RD_MPEG_REG(VPP_AMDV_CTRL) | 8);
}

static void dv_frame(struct vframe_s *vf, u32 seq)
{
	const struct vinfo_s *vi;
	struct vout_device_s *dev = tx(&vi);
	u32 size, sw = 0, sh = 0, src_bars[4] = { 0, 0, 0, 0 }, bars[4], n, mode = 0;
	int crop[4] = { 0, 0, 0, 0 }, win[4];
	bool exact;

	if (!dev || !vi->width || !vi->height) {
		dv_stop();
		return;
	}
	size = dvmeta_payload_of(seq, dv_pay, sizeof(dv_pay), &sw, &sh, &exact);
	if (!size) {			/* none read yet: the picture waits for its first */
		dv_none++;
		return;
	}
	if (!exact)
		dv_newest++;
	/* the picture's place in the output frame */
	win[0] = 0;
	win[1] = 0;
	win[2] = vi->width;
	win[3] = vi->height;
	if (!tm_place_for(seq, crop, win, &mode)) {
		memset(crop, 0, sizeof(crop));
		win[0] = 0;
		win[1] = 0;
		win[2] = vi->width;
		win[3] = vi->height;
	}
	dvm_level(dv_pay, size, 5, src_bars, 4);
	if (sw && sh && pass_area(src_bars, sw, sh, crop, win, vi->width, vi->height, bars)) {
		u32 osd[6], s2;
		int i;

		/* ... and what the box draws is inside it (pass_math.h) */
		for (i = 0; i < 6; i++)
			osd[i] = READ_ONCE(pass_osd[i]);
		if (READ_ONCE(pass_osd_n) == 6)
			pass_area_osd(bars, osd, vi->width, vi->height);
		s2 = pass_set_l5(dv_pay, size, sizeof(dv_pay), bars);

		if (s2) {
			size = s2;
			memcpy(dv_bars, bars, sizeof(dv_bars));
		}
	}
	n = pass_md_words(dv_pay, size, dv_w, PASS_MD_WORDS);
	if (!n) {			/* more than the core holds: the frame before's stays */
		dv_big++;
		if (!dv_on)
			return;
	} else {
		dv_core3(vi->width, vi->height, dv_w, n);
	}
	if (!dv_on || ++dv_since >= PASS_AGAIN) {
		dv_packet(true);
		dv_since = 0;
	}
	dv_on = true;
	dv_frames++;
	tm_pass_bars(seq, vf->width, vf->height);
}

static void hp_stop(void)
{
	struct vout_device_s *dev = tx(NULL);

	if (!hp_on)
		return;
	hp_on = false;
	if (dev && dev->fresh_tx_hdr10plus_pkt)
		dev->fresh_tx_hdr10plus_pkt(HDR10_PLUS_DISABLE_VSIF, NULL);
	kernel_packets_again();
}

static void hp_frame_out(struct vframe_s *vf)
{
	struct vout_device_s *dev = tx(NULL);
	struct hdr10plus_para para;
	struct pass_hp f;
	u8 now[24];
	int i;

	if (!dev || !dev->fresh_tx_hdr10plus_pkt) {
		hp_on = false;
		return;
	}
	if (!pass_hp_fields((const u8 *)&vf->prop.hdr10p_data, &f)) {
		/* frames without one: the packet ends after half a second of them */
		if (hp_on && ++hp_gone >= 12)
			hp_stop();
		return;
	}
	hp_gone = 0;
	hp_frames++;
	pass_hp_bytes(&f, now);
	if (hp_on && !memcmp(now, hp_last, sizeof(now)) && ++hp_since < PASS_AGAIN)
		return;
	memset(&para, 0, sizeof(para));
	para.application_version = f.version;
	para.targeted_max_lum = f.target;
	para.average_maxrgb = f.avg;
	for (i = 0; i < 9; i++) {
		para.distribution_values[i] = f.dist[i];
		para.bezier_curve_anchors[i] = f.anchor[i];
	}
	para.num_bezier_curve_anchors = f.anchors;
	para.knee_point_x = f.knee_x;
	para.knee_point_y = f.knee_y;
	para.graphics_overlay_flag = f.overlay;
	para.no_delay_flag = f.no_delay;
	dev->fresh_tx_hdr10plus_pkt(HDR10_PLUS_ENABLE_VSIF, &para);
	memcpy(hp_last, now, sizeof(hp_last));
	hp_since = 0;
	hp_on = true;
	hp_sent++;
}

static void ll_stop(void)
{
	struct vout_device_s *dev = tx(NULL);

	if (!ll_on)
		return;
	ll_on = false;
	if (pkt_none)
		WRITE_ONCE(*pkt_none, 0);
	if (dev && dev->fresh_tx_vsif_pkt)
		dev->fresh_tx_vsif_pkt(EOTF_T_NULL, YUV422_BIT12, NULL, true);
	kernel_packets_again();
}

static void ll_frame_out(struct vframe_s *vf)
{
	struct vout_device_s *dev = tx(NULL);
	int cs = READ_ONCE(pass_cs);
	struct dv_vsif_para para;
	struct pass_ll f;
	u8 now[10];

	if (!dev || !dev->fresh_tx_vsif_pkt || !pkt_none || cs < 0 || cs > 3) {
		ll_stop();
		return;
	}
	if (!pass_ll_fields(vf->vsif.addr, vf->vsif.addr ? vf->vsif.size : 0, &f)) {
		/* frames without one: the packet ends after half a second of them */
		if (ll_on && ++ll_gone >= 12)
			ll_stop();
		return;
	}
	ll_gone = 0;
	ll_frames++;
	pass_ll_bytes(&f, now);
	if (ll_on && !memcmp(now, ll_last, sizeof(now)) && ++ll_since < PASS_AGAIN)
		return;
	memset(&para, 0, sizeof(para));
	if (f.l11) {
		para.ver2_l11_flag = 1;
		para.vers.ver2_l11.low_latency = 1;
		para.vers.ver2_l11.dobly_vision_signal = f.signal;
		para.vers.ver2_l11.src_dm_version = f.dm_version;
		para.vers.ver2_l11.eff_tmax_PQ_hi = f.tmax_hi;
		para.vers.ver2_l11.auxiliary_MD_present = f.aux_md;
		para.vers.ver2_l11.backlt_ctrl_MD_present = f.backlight;
		para.vers.ver2_l11.eff_tmax_PQ_low = f.tmax_lo;
		para.vers.ver2_l11.auxiliary_runmode = f.aux[0];
		para.vers.ver2_l11.auxiliary_runversion = f.aux[1];
		para.vers.ver2_l11.auxiliary_debug0 = f.aux[2];
		para.vers.ver2_l11.content_type = f.content;
		para.vers.ver2_l11.content_sub_type = f.sub;
		para.vers.ver2_l11.intended_white_point = f.white;
		para.vers.ver2_l11.crf = f.crf;
		para.vers.ver2_l11.l11_byte2 = f.l11_2;
		para.vers.ver2_l11.l11_byte3 = f.l11_3;
	} else {
		para.vers.ver2.low_latency = 1;
		para.vers.ver2.dobly_vision_signal = f.signal;
		para.vers.ver2.src_dm_version = f.dm_version;
		para.vers.ver2.eff_tmax_PQ_hi = f.tmax_hi;
		para.vers.ver2.auxiliary_MD_present = f.aux_md;
		para.vers.ver2.backlt_ctrl_MD_present = f.backlight;
		para.vers.ver2.eff_tmax_PQ_low = f.tmax_lo;
		para.vers.ver2.auxiliary_runmode = f.aux[0];
		para.vers.ver2.auxiliary_runversion = f.aux[1];
		para.vers.ver2.auxiliary_debug0 = f.aux[2];
	}
	WRITE_ONCE(*pkt_none, 1);
	/* (the function tells the display the colour format and limited range too) */
	dev->fresh_tx_vsif_pkt(EOTF_T_LL_MODE, cs == 0 ? RGB_10_12BIT : cs == 1 ? YUV422_BIT12 : YUV444_10_12BIT,
			       &para, false);
	memcpy(ll_last, now, sizeof(ll_last));
	ll_since = 0;
	ll_on = true;
	ll_sent++;
}

/* hold.c, as a frame is taken from vdin (interrupt context). With pass_exact
 * its samples go out as they are: the video path is not to make limited
 * range of full, so the frame is not called full range for it, and what it
 * was is kept for the display (avi_frame). Not a standard Dolby Vision
 * frame, which dvmeta.c labels. */
void pass_mark(struct vframe_s *vf)
{
	if (!READ_ONCE(pass_exact) || !tx_avi || dvmeta_active())
		return;
	WRITE_ONCE(in_full, (vf->signal_type >> 25) & 1);
	vf->signal_type &= ~(1u << 25);
}

/* The display told what the samples are: RGB or not, and their range. Again
 * every PASS_AGAIN frames: the kernel writes the packet too, when the
 * picture's format changes. When it ends, the ranges the driver starts a
 * mode with (limited); the colour format is the starter's to put back, with
 * a mode set. */
static void avi_frame(void)
{
	int cs = READ_ONCE(pass_cs), full = READ_ONCE(in_full);

	if (!READ_ONCE(pass_exact) || !tx_avi || dv_on || ll_on || cs < 0 || cs > 3) {
		if (avi_on && tx_avi && !dv_on && !ll_on)
			tx_avi(-1, 1, 0);
		avi_on = false;
		return;
	}
	if (avi_on && cs == avi_cs && full == avi_full && ++avi_since < PASS_AGAIN)
		return;
	if (cs == 0)
		tx_avi(0, full ? 2 : 1, -1);
	else
		tx_avi(cs, -1, full ? 1 : 0);
	avi_on = true;
	avi_cs = cs;
	avi_full = full;
	avi_since = 0;
	avi_sent++;
}

/* hold.c, as frame `seq` goes to the video layer (interrupt context). */
void pass_frame_out(struct vframe_s *vf, u32 seq)
{
	static u32 said;

	if (READ_ONCE(pass_dv) && dvmeta_active())
		dv_frame(vf, seq);
	else
		dv_stop();
	if (READ_ONCE(pass_hp) && !dv_on)
		hp_frame_out(vf);
	else
		hp_stop();
	if (READ_ONCE(pass_ll) && !dv_on)
		ll_frame_out(vf);
	else
		ll_stop();
	avi_frame();
	if (dv_on || READ_ONCE(pass_exact))
		vadj_off();
	else
		vadj_back();
	if ((dv_on || READ_ONCE(pass_exact)) && !READ_ONCE(pass_dither))
		dith_off();
	else
		dith_back();
	if (said++ % 24)
		return;
	if (dv_on)
		scnprintf(pass_state, sizeof(pass_state),
			  "dolby vision: frames %lu newest %lu waited %lu too big %lu words %u bars %u %u %u %u",
			  dv_frames, dv_newest, dv_none, dv_big, dv_words,
			  dv_bars[0], dv_bars[1], dv_bars[2], dv_bars[3]);
	else if (hp_on)
		scnprintf(pass_state, sizeof(pass_state), "hdr10+: frames %lu sent %lu: %*phN",
			  hp_frames, hp_sent, (int)sizeof(hp_last), hp_last);
	else if (ll_on)
		scnprintf(pass_state, sizeof(pass_state), "dolby vision low latency: frames %lu sent %lu: %*phN",
			  ll_frames, ll_sent, (int)sizeof(ll_last), ll_last);
	else if (avi_on)
		scnprintf(pass_state, sizeof(pass_state), "as it came: colour format %d %s range, told %lu times",
			  avi_cs, avi_full ? "full" : "limited", avi_sent);
	else
		scnprintf(pass_state, sizeof(pass_state), "off");
}

/* tonemap_main.c: the hold was emptied (a new signal): the counts start again.
 * What is on stays until the next frame says otherwise. */
void pass_reset(void)
{
	dv_frames = dv_newest = dv_none = dv_big = 0;
	hp_frames = hp_sent = 0;
	hp_gone = 0;
	ll_frames = ll_sent = 0;
	ll_gone = 0;
}

void pass_init(void)
{
	pkt_again = (uint *)__symbol_get("vp_pkt_again");
	pkt_none = (uint *)__symbol_get("vp_pkt_none");
	tx_avi = (void (*)(int, int, int))__symbol_get("vp_tx_avi");
	pass_can = (tx_avi ? 1 : 0) | (pkt_none ? 2 : 0);
}

/* The module goes: core 3 out of the path and the packets ended, at once (no
 * vsync of ours comes any more). */
void pass_exit(void)
{
	if (dv_on) {
		aml_write_vcbus(VPP_AMDV_CTRL, aml_read_vcbus(VPP_AMDV_CTRL) & ~8u);
		aml_write_vcbus(CORE3_SWAP0, 0);
		dv_on = false;
		dv_packet(false);
	}
	if (vadj_was)
		aml_write_vcbus(VPP_VADJ1_MISC, aml_read_vcbus(VPP_VADJ1_MISC) | vadj_was);
	vadj_was = 0;
	dith_back();
	hp_stop();
	ll_stop();
	if (avi_on && tx_avi)
		tx_avi(-1, 1, 0);
	avi_on = false;
	if (pkt_again)
		__symbol_put("vp_pkt_again");
	pkt_again = NULL;
	if (pkt_none) {
		WRITE_ONCE(*pkt_none, 0);
		__symbol_put("vp_pkt_none");
	}
	pkt_none = NULL;
	if (tx_avi)
		__symbol_put("vp_tx_avi");
	tx_avi = NULL;
}
