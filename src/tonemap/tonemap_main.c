// SPDX-License-Identifier: GPL-2.0-or-later
/*
 * tonemap - SymphonyVP's tone curve, plugged into the T7 HDR2 block.
 *
 * The kernel's HDR->SDR path (amvecm, am_hdr10_tm.c) calls an optional
 * algorithm hook every frame: struct aml_tmo_reg_sw.pre_hdr10_tmo_alg, reached
 * through the exported tmo_fw_param_get(). It is handed the latest 128-bin
 * max(R,G,B) histogram and fills the 149-point output gain LUT (OGAIN) that
 * the HDR2 block applies on the next frame. Open CoreELEC leaves the hook
 * NULL; this module fills it. The kernel uses the hook while aml_media's
 * hdr10_tm_sel is 2 (its default once a hook is present).
 *
 * The curve comes from the curve daemon through /dev/symphonyvp_tm (see
 * tonemap_uapi.h): it reads each frame's histogram and writes the next curve.
 * Without a daemon, or when it has not written for 2 s, the fixed curve in
 * the `lut` parameter is used, so the picture never waits on user space.
 *
 *   /sys/module/tonemap/parameters/lut       the fixed curve: 149 gains, 0-4095
 *   /sys/module/tonemap/parameters/frames    frames the hook ran
 *   /sys/module/tonemap/parameters/pixels    pixels counted in the last histogram
 *   /sys/module/tonemap/parameters/peak_bin  highest non-empty bin (0-127)
 *   /sys/module/tonemap/parameters/curves    curves written by the daemon
 *   /sys/module/tonemap/parameters/source    curve in use: 0 fixed, 1 daemon
 *   /sys/module/tonemap/parameters/clip_restores  video clamps restored (below)
 *   /sys/module/tonemap/parameters/window_mode  measure: 0 whole frame, 1 the
 *       picture without letterbox/pillarbox bars (found by probing), 2 the
 *       same without the bottom subtitle band, 3 the `window` parameter
 *   /sys/module/tonemap/parameters/window   mode 3: "hs he vs ve" in frame pixels
 *   /sys/module/tonemap/parameters/picture  the measured area now: "hs he vs ve"
 *   /sys/module/tonemap/parameters/bars     bars found: "top bottom left right"
 *   /sys/module/tonemap/parameters/bars_state  searching / found / off; with
 *       "found <W>x<H>": the frame the bars are in
 *   /sys/module/tonemap/parameters/crop     "top left bottom right": the frame
 *       pixels the video layer leaves out (written by vpin with the crop it
 *       sets). The histogram only counts what is shown, in the shown part's
 *       own coordinates, so the probes run inside it, and `bars` and
 *       `picture` add the crop back: a bar reported equal to the crop means
 *       the picture reaches the hidden edge. With more cropped at the top
 *       than the bottom (a picture moved up) the search runs from the bottom
 *       edge instead, the one still shown.
 *
 * Letterbox. The kernel's patch 0003 lets this module set the VD1 HDR
 * histogram's window (vp_hdr_hist_window_set/get). In modes 1 and 2, one
 * frame in PROBE_EVERY (CHECK_EVERY once the bars are found) measures a band
 * at the edge of the frame instead of
 * the picture: the top bar is found by a binary search on "rows 0..y are
 * black" (the whole width), the left bar the same on columns; the bottom and
 * right bars are taken as the same size (letterbox and pillarbox are
 * symmetric) and kept only while bands of them away from the centre are
 * black too, so subtitles below the picture are never searched for. Probe
 * frames, and frames counted while the window is changing, are not passed to
 * the curve daemon. When a probe finds picture inside an assumed bar, the
 * bars are dropped at once and the search starts again. A band just inside
 * the picture's edge that is black starts a search outward from the bar
 * found (the picture became wider), so a change to a wider picture is found
 * as well as a change to a narrower one.
 *
 * It also works around a CoreELEC driver bug on T7 boxes: on a signal change
 * the HDMI input mutes the video by writing black into the video layer's own
 * clamp (rx_mute_vpp: VPP_VD1_CLIP_MISC0/1), but the unmute restores that
 * clamp only on TV panels (unmute_vpp: vpp_clip_setting on a box), so the
 * picture stays black until a reboot. Every 100 ms, when the input reports
 * the video unmuted and the clamp still holds exactly the mute's black, this
 * restores the normal clamp.
 */
#include <linux/delay.h>
#include <linux/fs.h>
#include <linux/jiffies.h>
#include <linux/kernel.h>
#include <linux/miscdevice.h>
#include <linux/module.h>
#include <linux/moduleparam.h>
#include <linux/poll.h>
#include <linux/slab.h>
#include <linux/spinlock.h>
#include <linux/timekeeping.h>
#include <linux/uaccess.h>
#include <linux/wait.h>
#include <linux/workqueue.h>
#include <linux/amlogic/media/amvecm/hdr10_tmo_alg.h>

#include "tonemap_uapi.h"
#include "hold.h"
#include <linux/amlogic/media/vfm/vframe.h>

/* L2 groundwork: describe the first captured frame after a reset (what vdin
 * wrote, where), in vf_info. */
static char vf_info[200] = "";
module_param_string(vf_info, vf_info, sizeof(vf_info), 0444);
static bool vf_described;

/* The input's HDR static metadata, as vdin puts the receiver's on each
 * frame (vdin_set_drm_data): MaxCLL, MaxFALL, the mastering display's
 * luminance pair. 0: none. */
static u32 meta[4];
static char hdr_meta[80] = "";
module_param_string(hdr_meta, hdr_meta, sizeof(hdr_meta), 0444);
MODULE_PARM_DESC(hdr_meta, "the input's HDR metadata: max_cll max_fall master[0] master[1]");

void tm_meta(u32 *four)
{
	int i;

	for (i = 0; i < 4; i++)
		four[i] = READ_ONCE(meta[i]);
}

void hold_frame_in(struct vframe_s *vf, u32 seq)
{
	const struct canvas_config_s *c = &vf->canvas0_config[0];
	const struct vframe_master_display_colour_s *md = &vf->prop.master_display_colour;
	u32 m[4] = { 0 };

	if (md->present_flag) {
		m[0] = md->content_light_level.max_content;
		m[1] = md->content_light_level.max_pic_average;
		m[2] = md->luminance[0];
		m[3] = md->luminance[1];
	}
	if (memcmp(m, meta, sizeof(m))) {
		int i;

		for (i = 0; i < 4; i++)
			WRITE_ONCE(meta[i], m[i]);
		scnprintf(hdr_meta, sizeof(hdr_meta), "%u %u %u %u", m[0], m[1], m[2], m[3]);
	}

	capture_frame(vf, seq);
	if (vf_described)
		return;
	vf_described = true;
	scnprintf(vf_info, sizeof(vf_info),
		  "type %#x ext %#x %ux%u comp %ux%u bits %#x planes %u c0 %lx %ux%u blk %u bd %u head %lx",
		  vf->type, vf->type_ext, vf->width, vf->height, vf->compWidth, vf->compHeight,
		  vf->bitdepth, vf->plane_num, c->phy_addr, c->width, c->height, c->block_mode,
		  c->bit_depth, vf->compHeadAddr);
}

void hold_reset(void)
{
	vf_described = false;
}

struct aml_tmo_reg_sw *tmo_fw_param_get(void);
void vp_hdr_hist_window_set(int on, u32 hs, u32 he, u32 vs, u32 ve);	/* patch 0003 */
bool vp_hdr_hist_window_get(u32 *win);
int aml_read_vcbus(unsigned int reg);
void aml_write_vcbus(unsigned int reg, unsigned int val);
bool get_video_mute_val(u32 owner);
int get_video_mute(void);

/* include/linux/amlogic/media/video_sink/video.h, amvecm/arch/vpp_regs.h */
#define HDMI_RX_MUTE_SET 1
#define VIDEO_MUTE_OFF 0
#define VPP_VD1_CLIP_MISC0 0x1de1               /* clamp max */
#define VPP_VD1_CLIP_MISC1 0x1de2               /* clamp min */
#define RX_MUTE_BLACK ((0x0 << 20) | (0x200 << 10) | 0x200)   /* rx_mute_vpp's YUV black */
#define CLIP_MAX_OPEN 0x3fffffff
#define CLIP_MIN_OPEN 0x0

/* What the gain is indexed by (the HDR2 block's adaptive scale, set_hdr2_v0.c
 * "0: adaptive scaler mode(Ys); 1: max linear(RGB max)"). The kernel sets 1
 * for HDR to SDR with coefficients of 1.0 each; index_mode 1 makes it 0 with
 * the kernel's own luminance coefficients (ys_coef 269 694 61 of 1024, its
 * x shift 10). Measured on the Cube 2026-12-07 (a paused fire frame, the
 * output pictured before, during and after): the same curve gives saturated
 * colours more gain (28369 of 129600 pixels brighter, none darker), a channel
 * taken past white stops at white (no wrap), and 1 again gives back the same
 * picture. The kernel writes its own values whenever it sets the HDR mode up
 * again, so the hook looks every frame. */
#define VD1_HDR2_ADPS_CTRL  0x3828
#define VD1_HDR2_ADPS_COEF0 0x382e
#define VD1_HDR2_ADPS_COEF1 0x382f
#define ADPS_MODE_MASK 0x3
#define ADPS_YS_COEF0 ((694 << 16) | 269)
#define ADPS_YS_COEF1 61
static uint index_mode;
module_param(index_mode, uint, 0644);
MODULE_PARM_DESC(index_mode, "the gain is indexed by 0: max(R,G,B) (the kernel's), 1: luminance");
static uint index_now;
module_param(index_now, uint, 0444);
MODULE_PARM_DESC(index_now, "what the hardware is set to: 0 max(R,G,B), 1 luminance");
static u32 max_coef0, max_coef1;		/* the kernel's coefficients for max(R,G,B) */
static bool max_coef_known;

static void index_apply(bool luma)
{
	u32 ctrl = aml_read_vcbus(VD1_HDR2_ADPS_CTRL);
	bool is_luma = (ctrl & ADPS_MODE_MASK) == 0;

	if (!is_luma && (ctrl & ADPS_MODE_MASK) != 1)
		return;				/* neither of the two modes: not ours to touch */
	if (!is_luma && !max_coef_known) {	/* the kernel's own, to put back */
		max_coef0 = aml_read_vcbus(VD1_HDR2_ADPS_COEF0);
		max_coef1 = aml_read_vcbus(VD1_HDR2_ADPS_COEF1);
		max_coef_known = true;
	}
	if (luma && !is_luma) {
		aml_write_vcbus(VD1_HDR2_ADPS_COEF0, ADPS_YS_COEF0);
		aml_write_vcbus(VD1_HDR2_ADPS_COEF1, ADPS_YS_COEF1);
		aml_write_vcbus(VD1_HDR2_ADPS_CTRL, ctrl & ~ADPS_MODE_MASK);
	} else if (!luma && is_luma && max_coef_known) {
		aml_write_vcbus(VD1_HDR2_ADPS_COEF0, max_coef0);
		aml_write_vcbus(VD1_HDR2_ADPS_COEF1, max_coef1);
		aml_write_vcbus(VD1_HDR2_ADPS_CTRL, (ctrl & ~ADPS_MODE_MASK) | 1);
	}
	WRITE_ONCE(index_now, luma ? 1 : 0);
}

/* Starts as the kernel's static HDR->SDR curve (oo_y_lut_hdr_sdr_def). */
static int lut[VP_TM_POINTS] = {
	1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600,
	1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600,
	1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600,
	1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600,
	1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600,
	1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600,
	1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600,
	1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600,
	1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600,
	1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600, 1600, 1532,
	1440, 1287, 1165, 1065, 982, 911, 850, 798, 752, 675,
	613, 563, 520, 484, 454, 427, 403, 364, 332, 306,
	283, 265, 248, 234, 221, 199, 182, 167, 154, 144,
	134, 126, 119, 113, 107, 102, 97, 93, 89, 86,
	82, 79, 77, 74, 72, 69, 67, 65, 64
};
static int lut_count = VP_TM_POINTS;
module_param_array(lut, int, &lut_count, 0644);
MODULE_PARM_DESC(lut, "the fixed curve: 149 output gains, 0-4095");

static unsigned int frames;
module_param(frames, uint, 0444);
static unsigned int pixels;
module_param(pixels, uint, 0444);
static unsigned int peak_bin;
module_param(peak_bin, uint, 0444);
static unsigned int curves;
module_param(curves, uint, 0444);
static unsigned int source;
module_param(source, uint, 0444);
static unsigned int clip_restores;
module_param(clip_restores, uint, 0444);

/* ---- the measurement window --------------------------------------------- */
static uint window_mode = 1;
module_param(window_mode, uint, 0644);
MODULE_PARM_DESC(window_mode, "0 whole frame, 1 without bars, 2 also without the subtitle band, 3 the window parameter");
static char window[48];
module_param_string(window, window, sizeof(window), 0644);
MODULE_PARM_DESC(window, "mode 3: hs he vs ve");
static char picture[48] = "";
module_param_string(picture, picture, sizeof(picture), 0444);
static char bars[48] = "";
module_param_string(bars, bars, sizeof(bars), 0444);
static char bars_state[48] = "off";
module_param_string(bars_state, bars_state, sizeof(bars_state), 0444);
static char crop[48] = "";
module_param_string(crop, crop, sizeof(crop), 0644);
MODULE_PARM_DESC(crop, "top left bottom right: frame pixels not shown (from vpin)");
static char crop_seen[48] = "";
static u32 crop_t, crop_l, crop_b, crop_r;
static bool flip;			/* rows searched from the bottom (crop_t > crop_b) */

#define PROBE_EVERY	12	/* one probe in this many frames while searching */
#define CHECK_EVERY	48	/* and once the bars are found (each costs ~3 frames) */
#define PROBE_ROWS	8	/* thickness of a verification band */
#define SUB_BAND_PCT	15	/* mode 2: the bottom of the picture left out */
#define GROW_DIV	40	/* the band inside the picture's edge: 1/40 of the frame */

enum probe_kind { P_NONE, P_TOP, P_LEFT, P_TOP_OK, P_BOTTOM_L, P_BOTTOM_R,
		  P_LEFT_OK, P_RIGHT_T, P_RIGHT_B, P_GROW_T, P_GROW_L };

static struct {
	u32 w, h;			/* the part shown (from a whole-frame histogram) */
	u32 fw, fh;			/* the frame: that plus the crop */
	u32 top, left;			/* confirmed bars (bottom = top, right = left) */
	bool bottom_ok, right_ok;	/* the mirrored bar checked black */
	u32 lo, hi;			/* binary search interval */
	enum probe_kind searching;	/* P_TOP / P_LEFT while a search runs */
	enum probe_kind probe;		/* the probe in flight */
	u32 pw[4];			/* its window */
	unsigned int since;		/* frames since the last probe */
	unsigned int verify;		/* rotates the checks */
	unsigned int mismatch;		/* frames the hardware counted another window */
} lb;

/* All counts of the window above the black bins are noise: a black band. */
static bool band_black(const int *hist, u32 pixels)
{
	u32 lit = 0;
	int i;

	for (i = 3; i < VP_TM_BINS; i++)
		lit += hist[i] > 0 ? hist[i] : 0;
	return lit <= max_t(u32, 16, pixels / 2000);
}

/* A window's rows mirrored (the search runs from the bottom). */
static void mirror_rows(u32 *pw)
{
	u32 vs = pw[2], ve = pw[3];

	if (!flip)
		return;
	pw[2] = lb.h - 1 - ve;
	pw[3] = lb.h - 1 - vs;
}

static void picture_window(u32 *pw)
{
	u32 top = lb.top, bottom = lb.bottom_ok ? lb.top : 0;
	u32 left = lb.left, right = lb.right_ok ? lb.left : 0;

	pw[0] = left;
	pw[1] = lb.w - 1 - right;
	pw[2] = top;
	pw[3] = lb.h - 1 - bottom;
	mirror_rows(pw);
	if (window_mode == 2)		/* the subtitle band: always the bottom */
		pw[3] -= (pw[3] - pw[2]) * SUB_BAND_PCT / 100;
}

static void probe_window(enum probe_kind k, u32 *pw)
{
	u32 w = lb.w, h = lb.h, mid = (lb.lo + lb.hi + 1) / 2;

	pw[0] = 0; pw[1] = w - 1; pw[2] = 0; pw[3] = h - 1;
	switch (k) {
	case P_TOP:	pw[3] = mid - 1; break;				/* rows 0..mid-1 */
	case P_LEFT:	pw[1] = mid - 1; break;
	case P_TOP_OK:	pw[3] = lb.top - 1; break;
	case P_BOTTOM_L: pw[2] = h - lb.top; pw[1] = w / 4; break;	/* away from the centre */
	case P_BOTTOM_R: pw[2] = h - lb.top; pw[0] = w - 1 - w / 4; break;
	case P_LEFT_OK:	pw[1] = lb.left - 1; break;
	case P_RIGHT_T:	pw[0] = w - lb.left; pw[3] = h / 4; break;
	case P_RIGHT_B:	pw[0] = w - lb.left; pw[2] = h - 1 - h / 4; break;
	case P_GROW_T:	pw[2] = lb.top; pw[3] = lb.top + max_t(u32, PROBE_ROWS, h / GROW_DIV) - 1; break;
	case P_GROW_L:	pw[0] = lb.left; pw[1] = lb.left + max_t(u32, PROBE_ROWS, w / GROW_DIV) - 1; break;
	default: break;
	}
	mirror_rows(pw);
}

static void bars_reset(void)
{
	lb.top = lb.left = 0;
	lb.bottom_ok = lb.right_ok = false;
	lb.searching = P_TOP;
	lb.lo = 0;
	lb.hi = lb.h / 3;		/* wider than 2.76:1 is not a film */
	lb.probe = P_NONE;
}

/* The next probe, or P_NONE when nothing needs one this time. */
static enum probe_kind next_probe(void)
{
	if (lb.searching == P_TOP || lb.searching == P_LEFT) {
		if (lb.lo < lb.hi)
			return lb.searching;
		if (lb.searching == P_TOP) {
			lb.top = lb.lo < PROBE_ROWS ? 0 : lb.lo;
			lb.searching = P_LEFT;
			lb.lo = lb.left;	/* 0 after a reset; outward from it after a grow */
			lb.hi = lb.w / 4;	/* narrower than 1.33:1 in 16:9 is not a film */
			if (lb.lo >= lb.hi)
				lb.lo = 0;
			return P_LEFT;
		}
		lb.left = lb.lo < PROBE_ROWS ? 0 : lb.lo;
		lb.searching = P_NONE;
	}
	/* checks, in turn */
	switch (lb.verify++ % 8) {
	case 6: return lb.top + max_t(u32, PROBE_ROWS, lb.h / GROW_DIV) < lb.h / 3 ? P_GROW_T : P_NONE;
	case 7: return lb.left + max_t(u32, PROBE_ROWS, lb.w / GROW_DIV) < lb.w / 4 ? P_GROW_L : P_NONE;
	case 0: return lb.top ? P_TOP_OK : P_NONE;
	case 1: return lb.top ? P_BOTTOM_L : P_NONE;
	case 2: return lb.top ? P_BOTTOM_R : P_NONE;
	case 3: return lb.left ? P_LEFT_OK : P_NONE;
	case 4: return lb.left ? P_RIGHT_T : P_NONE;
	default: return lb.left ? P_RIGHT_B : P_NONE;
	}
}

static void probe_result(bool black)
{
	u32 mid = (lb.lo + lb.hi + 1) / 2;

	switch (lb.probe) {
	case P_TOP:
	case P_LEFT:
		if (black)
			lb.lo = mid;		/* the bar reaches at least mid */
		else
			lb.hi = mid - 1;
		break;
	case P_TOP_OK:
	case P_LEFT_OK:
		if (!black)			/* picture inside a bar: start again */
			bars_reset();
		break;
	case P_BOTTOM_L:
		lb.bottom_ok = black;
		break;
	case P_BOTTOM_R:
		lb.bottom_ok = lb.bottom_ok && black;
		break;
	case P_RIGHT_T:
		lb.right_ok = black;
		break;
	case P_RIGHT_B:
		lb.right_ok = lb.right_ok && black;
		break;
	case P_GROW_T:			/* black inside the edge: search outward */
		if (black) {
			lb.searching = P_TOP;
			lb.lo = lb.top;
			lb.hi = lb.h / 3;
			lb.bottom_ok = false;
		}
		break;
	case P_GROW_L:
		if (black) {
			lb.searching = P_LEFT;
			lb.lo = lb.left;
			lb.hi = lb.w / 4;
			lb.right_ok = false;
		}
		break;
	default:
		break;
	}
	lb.probe = P_NONE;
}

/* Per frame: true when this frame's histogram is the picture's (publish it). */
/* Why the last frame was or was not published (window_state, window_why):
 * read-only diagnostics, measured 2026-12-06 when publishing stopped after
 * an SDR clip. */
enum { W_WHOLE, W_MANUAL, W_NEW_CROP, W_NOT_FRESH, W_LEARN_NOT_WHOLE, W_LEARNED, W_FRAME_GREW,
       W_PROBE_WAIT, W_PROBE_DONE, W_NOT_WANTED, W_RELEARN, W_PUBLISHED, W_N };
#define RELEARN_AFTER 48		/* frames the hardware counts another window: ~2 s at 24 Hz */
static const char *const w_names[W_N] = { "whole", "manual", "new_crop", "not_fresh", "learn_not_whole",
	"learned", "frame_grew", "probe_wait", "probe_done", "not_wanted", "relearn", "published" };
static unsigned long w_count[W_N];
static char window_state[200] = "";
module_param_string(window_state, window_state, sizeof(window_state), 0444);
MODULE_PARM_DESC(window_state, "the last frame: why, hardware window (fresh), wanted window, learned frame");

static int window_why_get(char *buf, const struct kernel_param *kp)
{
	int n = 0, i;

	for (i = 0; i < W_N; i++)
		n += scnprintf(buf + n, PAGE_SIZE - n, "%s%s %lu", i ? ", " : "", w_names[i], w_count[i]);
	return n + scnprintf(buf + n, PAGE_SIZE - n, "\n");
}
static const struct kernel_param_ops window_why_ops = { .get = window_why_get };
module_param_cb(window_why, &window_why_ops, NULL, 0444);
MODULE_PARM_DESC(window_why, "frames by why they were or were not published, since load");

static bool measure_window_do(const int *hist, u32 pixels, u32 *cur, u32 *want, int *why)
{
	bool fresh = vp_hdr_hist_window_get(cur);
	unsigned int m = READ_ONCE(window_mode);

	if (m == 0 || m > 3) {
		vp_hdr_hist_window_set(0, 0, 0, 0, 0);
		lb.w = 0;
		scnprintf(picture, sizeof(picture), "whole frame");
		bars[0] = 0;
		scnprintf(bars_state, sizeof(bars_state), "off");
		*why = W_WHOLE;
		return true;
	}
	if (m == 3) {
		unsigned int hs, he, vs, ve;

		if (sscanf(window, "%u %u %u %u", &hs, &he, &vs, &ve) == 4 && hs <= he && vs <= ve) {
			vp_hdr_hist_window_set(1, hs, he, vs, ve);
			scnprintf(picture, sizeof(picture), "%u %u %u %u", cur[0], cur[1], cur[2], cur[3]);
		} else {
			vp_hdr_hist_window_set(0, 0, 0, 0, 0);
		}
		*why = fresh ? W_MANUAL : W_NOT_FRESH;
		return fresh;
	}
	if (strncmp(crop, crop_seen, sizeof(crop_seen))) {	/* a new crop: learn again */
		unsigned int t = 0, l = 0, b = 0, r = 0;

		memcpy(crop_seen, crop, sizeof(crop_seen));
		crop_seen[sizeof(crop_seen) - 1] = 0;
		if (sscanf(crop_seen, "%u %u %u %u", &t, &l, &b, &r) != 4 ||
		    t > 8191 || l > 8191 || b > 8191 || r > 8191)	/* past any frame: none */
			t = l = b = r = 0;
		crop_t = t; crop_l = l; crop_b = b; crop_r = r;
		flip = t > b;
		lb.w = 0;
		vp_hdr_hist_window_set(0, 0, 0, 0, 0);
		*why = W_NEW_CROP;
		return false;
	}
	if (!fresh) {
		*why = W_NOT_FRESH;
		return false;			/* the window is changing */
	}
	if (lb.w == 0) {			/* learn the frame from a whole-frame count */
		vp_hdr_hist_window_set(0, 0, 0, 0, 0);
		if (cur[0] != 0 || cur[2] != 0) {
			*why = W_LEARN_NOT_WHOLE;
			return false;
		}
		lb.w = cur[1] + 1;		/* the part shown (the crop is already off) */
		lb.h = cur[3] + 1;
		lb.fw = lb.w + crop_l + crop_r;
		lb.fh = lb.h + crop_t + crop_b;
		bars_reset();
		*why = W_LEARNED;
		return true;
	}
	if (cur[1] >= lb.w || cur[3] >= lb.h) {	/* the frame grew: a new signal */
		lb.w = 0;
		*why = W_FRAME_GREW;
		return false;
	}
	if (lb.probe != P_NONE) {
		if (memcmp(cur, lb.pw, 4 * sizeof(u32))) {
			*why = W_PROBE_WAIT;
			return false;		/* not counted with the probe yet */
		}
		probe_result(band_black(hist, pixels));
		picture_window(want);
		vp_hdr_hist_window_set(1, want[0], want[1], want[2], want[3]);
		*why = W_PROBE_DONE;
		return false;			/* a probe's count is not the picture */
	}
	picture_window(want);
	if (memcmp(cur, want, 4 * sizeof(u32))) {
		/* The hardware keeps counting another window than the one asked
		 * for: the frame it measures changed size under us (the output went
		 * to a smaller mode: its window stops at that mode's last line;
		 * 2026-12-06 "hw 0 3839 280 1079; want 0 3839 280 1879" for good).
		 * Learn the frame again rather than wait for it for ever. */
		if (++lb.mismatch >= RELEARN_AFTER) {
			lb.mismatch = 0;
			lb.w = 0;
			vp_hdr_hist_window_set(0, 0, 0, 0, 0);
			*why = W_RELEARN;
			return false;
		}
		vp_hdr_hist_window_set(1, want[0], want[1], want[2], want[3]);
		*why = W_NOT_WANTED;
		return false;
	}
	lb.mismatch = 0;
	scnprintf(picture, sizeof(picture), "%u %u %u %u", cur[0] + crop_l, cur[1] + crop_l,
		  cur[2] + crop_t, cur[3] + crop_t);
	{
		u32 near = lb.top, far = lb.bottom_ok ? lb.top : 0;	/* searched edge, other edge */

		scnprintf(bars, sizeof(bars), "%u %u %u %u", (flip ? far : near) + crop_t,
			  (flip ? near : far) + crop_b, lb.left + crop_l,
			  (lb.right_ok ? lb.left : 0) + crop_r);
	}
	if (lb.searching != P_NONE)
		scnprintf(bars_state, sizeof(bars_state), "searching %ux%u", lb.fw, lb.fh);
	else
		scnprintf(bars_state, sizeof(bars_state), "found %ux%u", lb.fw, lb.fh);
	if (++lb.since >= (lb.searching != P_NONE ? PROBE_EVERY : CHECK_EVERY)) {
		enum probe_kind k = next_probe();

		lb.since = 0;
		if (k != P_NONE) {
			lb.probe = k;
			probe_window(k, lb.pw);
			vp_hdr_hist_window_set(1, lb.pw[0], lb.pw[1], lb.pw[2], lb.pw[3]);
		}
	}
	*why = W_PUBLISHED;
	return true;
}

static bool measure_window(const int *hist, u32 pixels)
{
	u32 cur[4] = { 0 }, want[4] = { 0 };
	int why = W_PUBLISHED;
	bool fresh_now;
	bool ok = measure_window_do(hist, pixels, cur, want, &why);

	fresh_now = why != W_NOT_FRESH;
	w_count[why]++;
	scnprintf(window_state, sizeof(window_state),
		  "%s; hw %u %u %u %u%s; want %u %u %u %u; learned %ux%u (frame %ux%u); probe %d; mode %u",
		  w_names[why], cur[0], cur[1], cur[2], cur[3], fresh_now ? "" : " (not fresh)",
		  want[0], want[1], want[2], want[3], lb.w, lb.h, lb.fw, lb.fh, lb.probe, READ_ONCE(window_mode));
	return ok;
}

static struct aml_tmo_reg_sw *tmo;

/* Shared between the hook (vsync, interrupt context) and the device. */
static DEFINE_SPINLOCK(state_lock);
static DECLARE_WAIT_QUEUE_HEAD(frame_wait);
static u32 client_gain[VP_TM_POINTS];		/* the newest curve */
static unsigned long client_at;                /* jiffies of the last write */
static bool client_valid;

/* The records for the daemon, in order (shown and captured frames). */
static struct vp_tm_frame queue[VP_TM_QUEUE];
static u32 queue_wr;				/* records ever queued */
static uint dropped;
module_param(dropped, uint, 0444);
MODULE_PARM_DESC(dropped, "records a slow reader lost");

/* Tagged curves (look-ahead): kept by the captured frame they are for. */
#define TAGGED 64
static struct { u32 seq; u32 gain[VP_TM_POINTS]; } tagged[TAGGED];
static unsigned long tagged_at;			/* jiffies of the last tagged write */
static uint curves_exact, curves_fallback;
module_param(curves_exact, uint, 0444);
MODULE_PARM_DESC(curves_exact, "frames shown with their own tagged curve");
module_param(curves_fallback, uint, 0444);
MODULE_PARM_DESC(curves_fallback, "frames shown with the newest curve, theirs not there yet");

static u32 clamp_gain(long v)
{
	return clamp_t(long, v, 0, VP_TM_GAIN_MAX);
}

/* A record for the daemon (state_lock held). */
static void queue_record(const struct vp_tm_frame *r)
{
	queue[queue_wr % VP_TM_QUEUE] = *r;
	queue_wr++;
}

/* capture.c (its thread): a frame measured when captured. */
void tm_queue_captured(const struct vp_tm_frame *r)
{
	unsigned long flags;

	spin_lock_irqsave(&state_lock, flags);
	queue_record(r);
	spin_unlock_irqrestore(&state_lock, flags);
	wake_up_interruptible(&frame_wait);
}

/* capture.c: the bars found on the shown frames, in frame pixels. */
void tm_bars(u32 *t, u32 *l, u32 *b, u32 *r, u32 *fw, u32 *fh)
{
	*t = READ_ONCE(lb.top) + crop_t;
	*b = (READ_ONCE(lb.bottom_ok) ? READ_ONCE(lb.top) : 0) + crop_b;
	*l = READ_ONCE(lb.left) + crop_l;
	*r = (READ_ONCE(lb.right_ok) ? READ_ONCE(lb.left) : 0) + crop_r;
	*fw = READ_ONCE(lb.fw);
	*fh = READ_ONCE(lb.fh);
}

/* Runs in the video vsync path: no sleeping, no allocation. */
static void vp_tone_curve(struct aml_tmo_reg_sw *reg, u32 *gain, int *hist)
{
	unsigned long flags;
	unsigned int total = 0, top = 0, src;
	bool use_client, publish, own = false;
	u32 shown = hold_shown_seq();
	int i;

	index_apply(READ_ONCE(index_mode) == 1);
	spin_lock_irqsave(&state_lock, flags);
	use_client = client_valid &&
		time_before(jiffies, client_at + msecs_to_jiffies(VP_TM_CLIENT_TIMEOUT_MS));
	if (use_client && shown && time_before(jiffies, tagged_at + msecs_to_jiffies(VP_TM_CLIENT_TIMEOUT_MS))) {
		/* look-ahead: the shown frame's own curve, else the newest (counted) */
		own = tagged[shown % TAGGED].seq == shown;
		if (own)
			curves_exact++;
		else
			curves_fallback++;
	}
	for (i = 0; i < VP_TM_POINTS; i++)
		gain[i] = own ? tagged[shown % TAGGED].gain[i] :
			  use_client ? client_gain[i] : clamp_gain(READ_ONCE(lut[i]));
	src = own ? 2 : use_client;

	for (i = 0; i < VP_TM_BINS; i++) {
		u32 n = hist && hist[i] > 0 ? hist[i] : 0;

		total += n;
		if (n)
			top = i;
	}
	publish = !hist || measure_window(hist, total);
	if (publish) {
		struct vp_tm_frame *r = &queue[queue_wr % VP_TM_QUEUE];

		r->version = VP_TM_VERSION;
		r->frame = frames + 1;
		r->time_ns = ktime_get_ns();
		r->source = src;
		r->kind = VP_TM_SHOWN;
		r->seq = shown;
		for (i = 0; i < VP_TM_BINS; i++)
			r->hist[i] = hist && hist[i] > 0 ? hist[i] : 0;
		memset(r->lhist, 0, sizeof(r->lhist));
		tm_meta(&r->max_cll);
		r->pixels = total;
		queue_wr++;
	}
	spin_unlock_irqrestore(&state_lock, flags);

	WRITE_ONCE(pixels, total);
	WRITE_ONCE(peak_bin, top);
	WRITE_ONCE(source, src);
	WRITE_ONCE(frames, frames + 1);
	if (publish)
		wake_up_interruptible(&frame_wait);
}

static void clip_check(struct work_struct *w);
static DECLARE_DELAYED_WORK(clip_work, clip_check);

static void clip_check(struct work_struct *w)
{
	static unsigned int frames_seen;
	unsigned int f = READ_ONCE(frames);

	lut3d_tick(f != frames_seen);		/* the hook ran since the last look: tone mapping */
	frames_seen = f;
	if (!get_video_mute_val(HDMI_RX_MUTE_SET) && get_video_mute() == VIDEO_MUTE_OFF &&
	    (u32)aml_read_vcbus(VPP_VD1_CLIP_MISC0) == RX_MUTE_BLACK &&
	    (u32)aml_read_vcbus(VPP_VD1_CLIP_MISC1) == RX_MUTE_BLACK) {
		aml_write_vcbus(VPP_VD1_CLIP_MISC0, CLIP_MAX_OPEN);
		aml_write_vcbus(VPP_VD1_CLIP_MISC1, CLIP_MIN_OPEN);
		WRITE_ONCE(clip_restores, clip_restores + 1);
		pr_info("tonemap: video unmuted but its clamp was left black; restored\n");
	}
	schedule_delayed_work(&clip_work, msecs_to_jiffies(100));
}

/* Each open file remembers how many records it has read (of queue_wr). */
static int tm_open(struct inode *inode, struct file *file)
{
	file->private_data = (void *)(uintptr_t)READ_ONCE(queue_wr);
	return nonseekable_open(inode, file);
}

static bool newer_frame(struct file *file)
{
	return READ_ONCE(queue_wr) != (u32)(uintptr_t)file->private_data;
}

static ssize_t tm_read(struct file *file, char __user *buf, size_t len, loff_t *ppos)
{
	struct vp_tm_frame *f;
	unsigned long flags;
	u32 rd;
	ssize_t ret;

	if (len < sizeof(*f))
		return -EINVAL;
	if (!newer_frame(file)) {
		if (file->f_flags & O_NONBLOCK)
			return -EAGAIN;
		if (wait_event_interruptible(frame_wait, newer_frame(file)))
			return -ERESTARTSYS;
	}
	f = kmalloc(sizeof(*f), GFP_KERNEL);
	if (!f)
		return -ENOMEM;
	spin_lock_irqsave(&state_lock, flags);
	rd = (u32)(uintptr_t)file->private_data;
	if (queue_wr - rd > VP_TM_QUEUE) {		/* too slow: the oldest are gone */
		dropped += queue_wr - rd - VP_TM_QUEUE;
		rd = queue_wr - VP_TM_QUEUE;
	}
	*f = queue[rd % VP_TM_QUEUE];
	spin_unlock_irqrestore(&state_lock, flags);
	file->private_data = (void *)(uintptr_t)(rd + 1);
	ret = copy_to_user(buf, f, sizeof(*f)) ? -EFAULT : sizeof(*f);
	kfree(f);
	return ret;
}

static ssize_t tm_write(struct file *file, const char __user *buf, size_t len, loff_t *ppos)
{
	struct vp_tm_curve *c;
	unsigned long flags;
	int i;

	if (len == sizeof(struct vp_tm_lut3d)) {	/* the output's 3D LUT */
		struct vp_tm_lut3d *l = memdup_user(buf, len);
		int ret;

		if (IS_ERR(l))
			return PTR_ERR(l);
		ret = l->version == VP_TM_VERSION ? lut3d_set(l) : -EINVAL;
		kfree(l);
		return ret ? ret : len;
	}
	if (len != sizeof(*c))
		return -EINVAL;
	c = memdup_user(buf, sizeof(*c));
	if (IS_ERR(c))
		return PTR_ERR(c);
	if (c->version != VP_TM_VERSION) {
		kfree(c);
		return -EINVAL;
	}
	spin_lock_irqsave(&state_lock, flags);
	for (i = 0; i < VP_TM_POINTS; i++)
		client_gain[i] = clamp_gain(c->gain[i]);
	client_at = jiffies;
	client_valid = true;
	if ((c->flags & VP_TM_CURVE_SEQ) && c->seq) {	/* for one captured frame */
		tagged[c->seq % TAGGED].seq = c->seq;
		memcpy(tagged[c->seq % TAGGED].gain, client_gain, sizeof(client_gain));
		tagged_at = jiffies;
	}
	spin_unlock_irqrestore(&state_lock, flags);
	kfree(c);
	WRITE_ONCE(curves, curves + 1);
	return len;
}

static __poll_t tm_poll(struct file *file, poll_table *wait)
{
	poll_wait(file, &frame_wait, wait);
	return (newer_frame(file) ? EPOLLIN | EPOLLRDNORM : 0) | EPOLLOUT | EPOLLWRNORM;
}

static const struct file_operations tm_fops = {
	.owner = THIS_MODULE,
	.open = tm_open,
	.read = tm_read,
	.write = tm_write,
	.poll = tm_poll,
	.llseek = no_llseek,
};

static struct miscdevice tm_dev = {
	.minor = MISC_DYNAMIC_MINOR,
	.name = "symphonyvp_tm",
	.fops = &tm_fops,
	.mode = 0600,
};

static int __init tonemap_init(void)
{
	int ret;

	tmo = tmo_fw_param_get();
	if (!tmo)
		return -ENODEV;
	if (tmo->pre_hdr10_tmo_alg) {
		pr_err("tonemap: the algorithm hook is already taken\n");
		return -EBUSY;
	}
	ret = misc_register(&tm_dev);
	if (ret)
		return ret;
	ret = capture_init();
	if (ret) {
		misc_deregister(&tm_dev);
		return ret;
	}
	ret = hold_init();
	if (ret) {
		capture_exit();
		misc_deregister(&tm_dev);
		return ret;
	}
	WRITE_ONCE(tmo->pre_hdr10_tmo_alg, vp_tone_curve);
	schedule_delayed_work(&clip_work, 0);
	pr_info("tonemap: hooked; " VP_TM_DEVICE " ready\n");
	return 0;
}

static void __exit tonemap_exit(void)
{
	cancel_delayed_work_sync(&clip_work);
	lut3d_exit();
	hold_exit();
	capture_exit();
	WRITE_ONCE(tmo->pre_hdr10_tmo_alg, NULL);
	vp_hdr_hist_window_set(0, 0, 0, 0, 0);	/* the whole frame again */
	index_apply(false);			/* and the kernel's index */
	/* Let a vsync already inside the hook finish before the code goes away. */
	msleep(200);
	misc_deregister(&tm_dev);
	pr_info("tonemap: unhooked\n");
}

module_init(tonemap_init);
module_exit(tonemap_exit);
MODULE_DESCRIPTION("SymphonyVP tone curve for the Amlogic HDR2 block");
MODULE_LICENSE("GPL");
