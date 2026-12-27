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
 *       same without the bottom subtitle band, 3 the `window` parameter,
 *       4 the whole frame, with the bars still found (for vpapi's aspect
 *       ratio report: `bars` and `bars_state` as in mode 1)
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
#include "gs_math.h"
#include "sat_math.h"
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

/* The input picture's black bars, for every input, tone mapped or not:
 * found with the capture side's luma histogram (inbars.h), or for a 12-bit
 * tunnel input, whose luma that histogram does not see, read from the stored
 * frame (fbars.h). */
#include <linux/amlogic/media/registers/register_map.h>
#define VDIN0_HIST_CTRL		0x1230	/* pow 6:5, source 4:2, window 1, read 0 */
#define VDIN0_HIST_H		0x1231
#define VDIN0_HIST_V		0x1232
#define VDIN0_HIST_SRC_VSC	1	/* the vertical scaler's output: rows counted right */

static void inbars_window(u32 hs, u32 he, u32 vs, u32 ve)
{
	u32 area = (he - hs) * (ve - vs), rec = 0xffff << 3, pow = 0, c;

	while (area > rec && pow < 3) {		/* as the driver's vdin_set_histogram */
		pow++;
		rec <<= 1;
	}
	c = aml_read_vcbus(VDIN0_HIST_CTRL) & ~((3u << 5) | (7u << 2));
	aml_write_vcbus(VDIN0_HIST_CTRL, c | (pow << 5) | (VDIN0_HIST_SRC_VSC << 2) | 3);
	aml_write_vcbus(VDIN0_HIST_H, (hs << 16) | he);
	aml_write_vcbus(VDIN0_HIST_V, (vs << 16) | ve);
}

#include "inbars.h"
#include "aspect.h"
#include "fbars.h"
module_param(in_search, uint, 0644);
MODULE_PARM_DESC(in_search, "find the input's black bars: 1 on, 0 off");
module_param(in_black_code, uint, 0644);
MODULE_PARM_DESC(in_black_code, "8-bit luma at or above which a pixel is not black");
module_param(in_eye, uint, 0644);
MODULE_PARM_DESC(in_eye, "a frame packed 3D input's eye height in lines, from vpin (0: not frame packed)");
module_param_string(in_bars, in_bars, sizeof(in_bars), 0444);
MODULE_PARM_DESC(in_bars, "the input's black bars: top bottom left right WxH");
module_param_string(in_state, in_state, sizeof(in_state), 0444);
module_param(in_cycles, uint, 0444);
static char in_stats[160] = "";
module_param_string(in_stats, in_stats, sizeof(in_stats), 0444);
MODULE_PARM_DESC(in_stats, "the bar search's counts: histogram probes, frames read");
static unsigned int in_n;

static void in_bars_frame(const struct vframe_s *vf, u32 seq)
{
	const struct vframe_hist_s *h = &vf->prop.hist;
	/* frame packed 3D (vpin's in_eye): the first eye (inbars.h) */
	u32 eye = ib_eye(READ_ONCE(in_eye), vf->height), ih = eye ? eye : vf->height;
	bool usable = !(vf->type & VIDTYPE_INTERLACE) && ih <= vf->width;

	if (dvmeta_takes((struct vframe_s *)vf)) {
		/* standard Dolby Vision: nothing for the histogram to count as
		 * luma; the tone mapper's bars (the ones its picture names) are
		 * the ones reported (vpapi). For aspect ratio switching each
		 * frame's intensity is read from memory (fbars.h). */
		if (READ_ONCE(aspect_hold))
			fbars_frame((struct vframe_s *)vf, seq, true);
		inbars_frame(vf->width, vf->height, false, 0, h->gamma);
		scnprintf(in_state, sizeof(in_state), "dv %ux%u", vf->width, vf->height);
		in_bars[0] = 0;
		return;
	}
	if (fbars_frame((struct vframe_s *)vf, seq, false))		/* a tunnel frame: read from memory */
		usable = false;
	inbars_frame(vf->width, ih, usable, h->pixel_sum, h->gamma);
	if (++in_n % 24 == 0)
		scnprintf(in_stats, sizeof(in_stats),
			  "histogram: probes %lu taken %lu rewritten %lu; frames read %lu black %lu skipped %lu avg %llu us",
			  ib.writes, ib.taken, ib.stale, fb_done, fb_black, fb_skip,
			  fb_done ? div64_u64(fb_ns, fb_done * 1000) : 0);
}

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

	in_bars_frame(vf, seq);
	hp_frame(vf, seq);
	capture_frame(vf, seq);
	rec_frame(vf, seq);
	dvmeta_frame(vf, seq);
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
	asp_reset();
	dvmeta_reset();
	hp_reset();
	pass_reset();
	lock_reset();
}

/* hold.c, as vdin registers or unregisters (process context, may sleep): the
 * threads that read frames from memory drop the ones waiting and finish the
 * one in hand. Each takes only its own lock; none is held here. */
void hold_frames_gone(void)
{
	capture_flush();
	dvmeta_flush();
	fbars_flush();
	rec_flush();
}

struct aml_tmo_reg_sw *tmo_fw_param_get(void);
void vp_hdr_hist_window_set(int on, u32 hs, u32 he, u32 vs, u32 ve);	/* patch 0003 */
bool vp_hdr_hist_window_get(u32 *win);
void vp_oe_with_gains(const int *lut);				/* patch 0025 */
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
static bool index_ours;			/* the luminance mode now is the module's, not the kernel's */

static void index_apply(bool luma)
{
	u32 ctrl = aml_read_vcbus(VD1_HDR2_ADPS_CTRL);
	bool is_luma = (ctrl & ADPS_MODE_MASK) == 0;

	if (!is_luma && (ctrl & ADPS_MODE_MASK) != 1)
		return;				/* neither of the two modes: not ours to touch */
	if (!is_luma) {
		index_ours = false;		/* the kernel's mode (again) */
		if (!max_coef_known) {		/* the kernel's own, to put back */
			max_coef0 = aml_read_vcbus(VD1_HDR2_ADPS_COEF0);
			max_coef1 = aml_read_vcbus(VD1_HDR2_ADPS_COEF1);
			max_coef_known = true;
		}
	}
	if (luma && !is_luma) {
		aml_write_vcbus(VD1_HDR2_ADPS_COEF0, ADPS_YS_COEF0);
		aml_write_vcbus(VD1_HDR2_ADPS_COEF1, ADPS_YS_COEF1);
		aml_write_vcbus(VD1_HDR2_ADPS_CTRL, ctrl & ~ADPS_MODE_MASK);
		index_ours = true;
		is_luma = true;
	} else if (!luma && is_luma && index_ours && max_coef_known) {
		/* only a mode this module set is put back: one the kernel set
		 * itself is the kernel's to keep */
		aml_write_vcbus(VD1_HDR2_ADPS_COEF0, max_coef0);
		aml_write_vcbus(VD1_HDR2_ADPS_COEF1, max_coef1);
		aml_write_vcbus(VD1_HDR2_ADPS_CTRL, (ctrl & ~ADPS_MODE_MASK) | 1);
		index_ours = false;
		is_luma = false;
	}
	WRITE_ONCE(index_now, is_luma ? 1 : 0);	/* what the hardware is set to, not what was asked */
}

/* A standard Dolby Vision picture's saturation (the curve record's sat): P and
 * T in the HDR block's input matrix times sat (sat_math.h). Written with the
 * vsync's other registers, so it takes effect with the frame's gain. The
 * kernel writes its own matrix whenever it sets the HDR mode up again, so the
 * hook looks every frame while a saturation is in force: registers that are
 * not what the module wrote are the kernel's own, the ones to scale. Any
 * other input: the kernel's matrix, as it is. */
u32 VSYNC_RD_MPEG_REG(u32 adr);
int VSYNC_WR_MPEG_REG(u32 adr, u32 val);
#define VD1_HDR2_MATRIXI_COEF00_01 0x3802	/* ... to COEF22, 0x3806 */
static uint sat_force;
module_param(sat_force, uint, 0644);
MODULE_PARM_DESC(sat_force, "a standard Dolby Vision picture's saturation, 4096 as it is, whatever the curve says (0: the curve's)");
static uint sat_now = VP_TM_SAT_ONE;
module_param(sat_now, uint, 0444);
MODULE_PARM_DESC(sat_now, "the saturation the input matrix is set to (4096: the kernel's matrix)");
static uint sat_writes;
module_param(sat_writes, uint, 0444);
MODULE_PARM_DESC(sat_writes, "frames at which the input matrix was written");
static u32 sat_base[SAT_REGS], sat_wrote[SAT_REGS];
static bool sat_ours;				/* the matrix in the registers is a scaled one */

static void sat_apply(u32 want)
{
	u32 now[SAT_REGS], out[SAT_REGS], force = READ_ONCE(sat_force);
	bool wrote = false;
	int i;

	want = dvmeta_active() ? sat_clamp(force ? force : want) : VP_TM_SAT_ONE;
	if (want == VP_TM_SAT_ONE && !sat_ours)
		return;
	for (i = 0; i < SAT_REGS; i++)
		now[i] = VSYNC_RD_MPEG_REG(VD1_HDR2_MATRIXI_COEF00_01 + i);
	if (!sat_ours || memcmp(now, sat_wrote, sizeof(now)))
		memcpy(sat_base, now, sizeof(now));	/* the kernel's own (again) */
	sat_matrix(sat_base, want, out);
	for (i = 0; i < SAT_REGS; i++)
		if (out[i] != now[i]) {
			VSYNC_WR_MPEG_REG(VD1_HDR2_MATRIXI_COEF00_01 + i, out[i]);
			wrote = true;
		}
	memcpy(sat_wrote, out, sizeof(out));
	sat_ours = want != VP_TM_SAT_ONE;
	if (wrote)
		WRITE_ONCE(sat_writes, sat_writes + 1);
	WRITE_ONCE(sat_now, want);
}

/* The HDR block's chroma gain table, loadable by hand (not used for the
 * picture). The kernel loads its own table and leaves it off on this path
 * (set_hdr2_v0.c, set_c_gain: VD1_HDR2_CTRL bit 0 enables it, bit 12 picks the
 * index), and switches it off again whenever it sets the HDR mode up, so the
 * hook looks every frame.
 *   cg_lut   the 65 numbers
 *   cg_mode  0 the kernel's state (left alone; a table the module switched on
 *            is switched off), 1 on, indexed by luminance, 2 on, by max(R,G,B)
 * Measured on the Cube 2026-12-14 (a paused UHD Blu-ray frame, standard Dolby
 * Vision in, the output pictured with wb_capture):
 *   - a number is the pixel's colour around its luminance times n / 0x400:
 *     0x3ff everywhere is the picture bit for bit as with the table off,
 *     0x200 0.503 of the chroma, 0x600 1.40 (some of it clipped), 0 grey;
 *     luminance within 1 %, grey pixels untouched;
 *   - by luminance, entry k is for the SOURCE's luminance, before the gain,
 *     at PQ k / 64 (a table of 1.0 below entry k and 0 from it, the gain flat:
 *     the picture turns grey from PQ 0.196 0.264 0.326 0.384 0.443 0.501
 *     0.563 0.620 for k / 64 = 0.188 to 0.625 in steps of 0.0625; with the
 *     gain doubled the step stays at the same source light);
 *   - by max(R,G,B) the axis is another, far more compressed (k = 32 all
 *     grey, k = 48 grey from about half of white): not measured further.
 */
#define VD1_HDR2_CTRL 0x3800
#define VD1_CGAIN_LUT_ADDR_PORT 0x3822
#define VD1_CGAIN_LUT_DATA_PORT 0x3823
#define CG_POINTS 65
static int cg_lut[CG_POINTS] = { [0 ... CG_POINTS - 1] = 0x3ff };
static int cg_n = CG_POINTS;
module_param_array(cg_lut, int, &cg_n, 0644);
MODULE_PARM_DESC(cg_lut, "measuring: the chroma gain table (65 numbers)");
static uint cg_mode;
module_param(cg_mode, uint, 0644);
MODULE_PARM_DESC(cg_mode, "measuring: the chroma gain table 0 as the kernel leaves it, 1 on by luminance, 2 on by max(R,G,B)");
static uint cg_loads;
module_param(cg_loads, uint, 0444);
MODULE_PARM_DESC(cg_loads, "times the chroma gain table was loaded");
static int cg_loaded[CG_POINTS];
static bool cg_ours;

static void cg_apply(void)
{
	u32 mode = READ_ONCE(cg_mode), ctrl, want;
	int i;

	if (!mode && !cg_ours)
		return;
	ctrl = VSYNC_RD_MPEG_REG(VD1_HDR2_CTRL);
	if (!mode || cg_n != CG_POINTS) {		/* as the kernel leaves it: off, by luminance */
		VSYNC_WR_MPEG_REG(VD1_HDR2_CTRL, ctrl & ~(1u | 1u << 12));
		cg_ours = false;
		return;
	}
	want = (ctrl & ~(1u << 12)) | (mode == 2 ? 1u << 12 : 0) | 1;
	if (!cg_ours || want != ctrl || memcmp(cg_loaded, cg_lut, sizeof(cg_loaded))) {
		memcpy(cg_loaded, cg_lut, sizeof(cg_loaded));
		VSYNC_WR_MPEG_REG(VD1_CGAIN_LUT_ADDR_PORT, 0);
		for (i = 0; i < CG_POINTS / 2; i++)
			VSYNC_WR_MPEG_REG(VD1_CGAIN_LUT_DATA_PORT,
					  ((u32)cg_loaded[i * 2 + 1] << 16) + (u32)cg_loaded[i * 2]);
		VSYNC_WR_MPEG_REG(VD1_CGAIN_LUT_DATA_PORT, (u32)cg_loaded[CG_POINTS - 1]);
		VSYNC_WR_MPEG_REG(VD1_HDR2_CTRL, want);
		WRITE_ONCE(cg_loads, cg_loads + 1);
		cg_ours = true;
	}
}

/* At unload: the kernel's matrix back, if the one there is still the module's. */
static void sat_restore(void)
{
	int i;

	if (!sat_ours)
		return;
	for (i = 0; i < SAT_REGS; i++)
		if ((u32)aml_read_vcbus(VD1_HDR2_MATRIXI_COEF00_01 + i) != sat_wrote[i])
			return;
	for (i = 0; i < SAT_REGS; i++)
		aml_write_vcbus(VD1_HDR2_MATRIXI_COEF00_01 + i, sat_base[i]);
	sat_ours = false;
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

/* ---- the measurement window (window.h) ------------------------------------ */
#define VPP_PREBLEND_H_SIZE 0x1d20	/* get_hist's frame for VD1: width 12:0, height 28:16 */

static bool frame_check = true;
module_param(frame_check, bool, 0644);
MODULE_PARM_DESC(frame_check, "read the frame's size each frame (a changed one is learned again); 0: never");

/* The frame the VD1 histogram is counted on now, as get_hist reads it
 * (false: not known, or frame_check off). */
static bool vp_frame_size(u32 *w, u32 *h)
{
	u32 s;

	if (!READ_ONCE(frame_check))
		return false;
	s = aml_read_vcbus(VPP_PREBLEND_H_SIZE);

	*w = s & 0x1fff;
	*h = (s >> 16) & 0x1fff;
	return *w && *h;
}

#include "window.h"

module_param(window_mode, uint, 0644);
MODULE_PARM_DESC(window_mode, "0 whole frame, 1 without bars, 2 also without the subtitle band, 3 the window parameter, 4 whole frame with the bars found");
module_param_string(window, window, sizeof(window), 0644);
MODULE_PARM_DESC(window, "mode 3: hs he vs ve");
module_param_string(picture, picture, sizeof(picture), 0444);
module_param_string(bars, bars, sizeof(bars), 0444);
module_param_string(bars_state, bars_state, sizeof(bars_state), 0444);
module_param_string(layer_window, layer_window, sizeof(layer_window), 0644);
MODULE_PARM_DESC(layer_window, "the video layer's own window and screen mode, from vpin: x0 y0 x1 y1 mode (output pixels)");
module_param_string(crop, crop, sizeof(crop), 0644);
MODULE_PARM_DESC(crop, "top left bottom right: frame pixels not shown (from vpin)");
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

static struct aml_tmo_reg_sw *tmo;

/* Shared between the hook (vsync, interrupt context) and the device. */
static DEFINE_SPINLOCK(state_lock);
static DECLARE_WAIT_QUEUE_HEAD(frame_wait);
static u32 client_gain[VP_TM_POINTS];		/* the newest curve */
static u32 client_sat = VP_TM_SAT_ONE;		/* ... and its saturation */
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
static struct { u32 seq; u32 sat; u32 gain[VP_TM_POINTS]; } tagged[TAGGED];
static unsigned long tagged_at;			/* jiffies of the last tagged write */
static uint curves_exact, curves_fallback;
module_param(curves_exact, uint, 0444);
MODULE_PARM_DESC(curves_exact, "frames shown with their own tagged curve");
module_param(curves_fallback, uint, 0444);
MODULE_PARM_DESC(curves_fallback, "frames shown with the newest curve, theirs not there yet");
/* The last such frame, to tell the kinds of miss apart (seen 2026-12-15:
 * every frame for minutes, the cause not found): the newest tagged curve
 * behind the frame shown means the curves come late by that many frames;
 * at or past it, this one frame's curve was never made. */
/* Does a frame's curve land on that frame? With blink N the frames whose
 * capture number divides by N are shown with half their gain; with the
 * kernel's vp_hist_sel on 6 (patch 0017) the histogram in each shown record
 * is counted after the gain, so the records say which frame went dark. */
static uint blink;
module_param(blink, uint, 0644);
MODULE_PARM_DESC(blink, "timing tests: one frame in this many shown with half its gain (0: off)");
/* ... and blink_log: the last BLINK_LOG refreshes, oldest first, each
 * "frame:luma sum:pixels" as the kernel measured the processed picture into
 * the frame being shown (hold_shown_stat), while blink is set. */
#define BLINK_LOG 96
static struct {
	u32 seq, sum, pix;
} blog[BLINK_LOG];
static unsigned int blog_n;
static DEFINE_SPINLOCK(blog_lock);

static int blink_log_get(char *buf, const struct kernel_param *kp)
{
	unsigned long flags;
	unsigned int i, n;
	int len = 0;

	spin_lock_irqsave(&blog_lock, flags);
	n = min_t(unsigned int, blog_n, BLINK_LOG);
	for (i = 0; i < n && len < PAGE_SIZE - 40; i++) {
		unsigned int at = (blog_n - n + i) % BLINK_LOG;

		len += scnprintf(buf + len, PAGE_SIZE - len, "%u:%u:%u ", blog[at].seq, blog[at].sum, blog[at].pix);
	}
	spin_unlock_irqrestore(&blog_lock, flags);
	len += scnprintf(buf + len, PAGE_SIZE - len, "\n");
	return len;
}

static const struct kernel_param_ops blink_log_ops = { .get = blink_log_get };
module_param_cb(blink_log, &blink_log_ops, NULL, 0444);
MODULE_PARM_DESC(blink_log, "timing tests: frame:luma sum:pixels of the last refreshes");
/* The output curve to load with a frame's gains (struct vp_tm_oe), under
 * state_lock: waiting for the frame `oe_seq` (oe_tagged) or for the next
 * untagged curve (oe_armed once it has come). */
static int oe_lut[VP_TM_OE_POINTS];
static bool oe_waiting, oe_tagged, oe_armed;
static u32 oe_seq;
static unsigned long oe_at;
static uint oe_loads, oe_late;
module_param(oe_loads, uint, 0444);
MODULE_PARM_DESC(oe_loads, "output curves loaded with a frame's gains");
module_param(oe_late, uint, 0444);
MODULE_PARM_DESC(oe_late, "... of them loaded late (their frame not seen in VP_TM_OE_LATE_MS)");
static uint miss_shown, miss_slot, miss_newest, tagged_newest;
module_param(miss_shown, uint, 0444);
MODULE_PARM_DESC(miss_shown, "the last frame shown without its own curve (captured frame number)");
module_param(miss_slot, uint, 0444);
MODULE_PARM_DESC(miss_slot, "... the frame whose curve was in its place");
module_param(miss_newest, uint, 0444);
MODULE_PARM_DESC(miss_newest, "... the newest frame a tagged curve had come for");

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

/* Runs in the video vsync path: no sleeping, no allocation. */
/* pass.c (the video layer's vsync): Source Direct passes a standard Dolby
 * Vision picture on. Nothing is tone mapped then, so the hook that reports
 * such a picture's bars does not run: the bars the frame shown names (none:
 * the whole frame, w x h) are reported here the way the hook reports them
 * (bars, bars_state, frames), for the aspect ratio report. */
void tm_pass_bars(u32 seq, u32 w, u32 h)
{
	u32 named[4] = { 0, 0, 0, 0 }, nw = w, nh = h;
	unsigned long flags;

	if (!dvmeta_bars_of(seq, named, &nw, &nh)) {
		memset(named, 0, sizeof(named));
		nw = w;
		nh = h;
	}
	if (!nw || !nh)
		return;
	spin_lock_irqsave(&state_lock, flags);
	scnprintf(bars, sizeof(bars), "%u %u %u %u", named[2], named[3], named[0], named[1]);
	scnprintf(bars_state, sizeof(bars_state), "found %ux%u", nw, nh);
	spin_unlock_irqrestore(&state_lock, flags);
	WRITE_ONCE(frames, frames + 1);
}

static void vp_tone_curve(struct aml_tmo_reg_sw *reg, u32 *gain, int *hist)
{
	unsigned long flags;
	unsigned int total = 0, top = 0, src;
	u32 sat;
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
		else {
			curves_fallback++;
			miss_shown = shown;
			miss_slot = tagged[shown % TAGGED].seq;
			miss_newest = tagged_newest;
		}
	}
	for (i = 0; i < VP_TM_POINTS; i++)
		gain[i] = own ? tagged[shown % TAGGED].gain[i] :
			  use_client ? client_gain[i] : clamp_gain(READ_ONCE(lut[i]));
	if (oe_waiting) {	/* an output curve to go with these gains */
		bool late = time_after(jiffies, oe_at + msecs_to_jiffies(VP_TM_OE_LATE_MS));
		bool now = oe_tagged ? shown && (s32)(shown - oe_seq) >= 0 : oe_armed;

		if (now || late) {
			vp_oe_with_gains(oe_lut);	/* written with this frame's gains */
			oe_waiting = false;
			oe_loads++;
			if (!now)
				oe_late++;
		}
	}
	if (READ_ONCE(blink)) {		/* timing tests: the processed picture, refresh by refresh */
		u32 q, sum, pix;

		if (hold_shown_stat(&q, &sum, &pix)) {
			unsigned long f2;

			spin_lock_irqsave(&blog_lock, f2);
			blog[blog_n % BLINK_LOG].seq = q;
			blog[blog_n % BLINK_LOG].sum = sum;
			blog[blog_n % BLINK_LOG].pix = pix;
			blog_n++;
			spin_unlock_irqrestore(&blog_lock, f2);
		}
	}
	/* timing tests: one frame in `blink` shown with half its gain */
	if (READ_ONCE(blink) > 1 && shown && shown % READ_ONCE(blink) == 0)
		for (i = 0; i < VP_TM_POINTS; i++)
			gain[i] = max_t(u32, gain[i] / 2, 1);
	sat = own ? tagged[shown % TAGGED].sat : use_client ? client_sat : VP_TM_SAT_ONE;
	src = own ? 2 : use_client;

	for (i = 0; i < VP_TM_BINS; i++) {
		u32 n = hist && hist[i] > 0 ? hist[i] : 0;

		total += n;
		if (n)
			top = i;
	}
	{
		u32 named[4], nw, nh;

		/* a standard Dolby Vision picture names its own bars (window.h) */
		if (dvmeta_bars_of(shown, named, &nw, &nh))
			bars_given(named[0], named[1], named[2], named[3], nw, nh);
		else if (!dvmeta_active())
			bars_not_given();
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
		memset(r->zone, 0, sizeof(r->zone));
		r->zones = 0;
		r->area_new = 0;
		tm_meta(&r->max_cll);
		dvmeta_fill(shown, r);
		hp_fill(shown, r);
		r->pixels = total;
		queue_wr++;
	}
	spin_unlock_irqrestore(&state_lock, flags);

	sat_apply(sat);
	cg_apply();
	lut3d_shown(shown);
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

	/* the record has no padding: every byte copied out is a field's */
	BUILD_BUG_ON(sizeof(*f) != offsetofend(struct vp_tm_frame, dv_l8));
	if (len < sizeof(*f))
		return -EINVAL;
	if (!newer_frame(file)) {
		if (file->f_flags & O_NONBLOCK)
			return -EAGAIN;
		if (wait_event_interruptible(frame_wait, newer_frame(file)))
			return -ERESTARTSYS;
	}
	/* zeroed: a struct assignment need not copy padding, and what is copied
	 * out is the whole of it */
	f = kzalloc(sizeof(*f), GFP_KERNEL);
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
	if (len == sizeof(struct vp_tm_oe)) {	/* the output curve, with a frame's gains */
		struct vp_tm_oe *o = memdup_user(buf, len);

		if (IS_ERR(o))
			return PTR_ERR(o);
		if (o->version != VP_TM_VERSION) {
			kfree(o);
			return -EINVAL;
		}
		spin_lock_irqsave(&state_lock, flags);
		for (i = 0; i < VP_TM_OE_POINTS; i++)
			oe_lut[i] = clamp_t(s32, o->lut[i], 0, 4095);
		oe_tagged = (o->flags & VP_TM_OE_SEQ) && o->seq;
		oe_seq = o->seq;
		oe_armed = false;
		oe_at = jiffies;
		oe_waiting = true;
		spin_unlock_irqrestore(&state_lock, flags);
		kfree(o);
		return len;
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
	client_sat = sat_clamp(c->sat);
	client_at = jiffies;
	client_valid = true;
	if (oe_waiting && !oe_tagged && !((c->flags & VP_TM_CURVE_SEQ) && c->seq))
		oe_armed = true;	/* the output curve goes with these gains */
	if ((c->flags & VP_TM_CURVE_SEQ) && c->seq) {	/* for one captured frame */
		tagged[c->seq % TAGGED].seq = c->seq;
		tagged_newest = c->seq;
		tagged[c->seq % TAGGED].sat = client_sat;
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
	ret = dvmeta_init();
	if (ret) {
		capture_exit();
		misc_deregister(&tm_dev);
		return ret;
	}
	ret = fbars_init();
	if (ret) {
		dvmeta_exit();
		capture_exit();
		misc_deregister(&tm_dev);
		return ret;
	}
	ret = gs_init();
	if (ret) {
		fbars_exit();
		dvmeta_exit();
		capture_exit();
		misc_deregister(&tm_dev);
		return ret;
	}
	ret = hold_init();
	if (ret) {
		gs_exit();
		fbars_exit();
		dvmeta_exit();
		capture_exit();
		misc_deregister(&tm_dev);
		return ret;
	}
	/* without it a new 3D LUT is loaded the kernel's way (off a frame) */
	if (lut3d_init())
		pr_warn("tonemap: 3D LUT tables loaded the slow way\n");
	/* the frame recorder is a test instrument: the box works without it */
	if (rec_init())
		pr_warn("tonemap: no frame recorder\n");
	/* without it the output's clock runs free of the input's, as before */
	if (lock_init())
		pr_warn("tonemap: the output's clock is not held to the input's\n");
	pass_init();
	WRITE_ONCE(tmo->pre_hdr10_tmo_alg, vp_tone_curve);
	schedule_delayed_work(&clip_work, 0);
	pr_info("tonemap: hooked; " VP_TM_DEVICE " ready\n");
	return 0;
}

static void __exit tonemap_exit(void)
{
	cancel_delayed_work_sync(&clip_work);
	lock_exit();
	lut3d_exit();
	hold_exit();
	pass_exit();		/* after the hold: no frame goes out any more */
	gs_exit();
	rec_exit();
	fbars_exit();
	dvmeta_exit();
	capture_exit();
	WRITE_ONCE(tmo->pre_hdr10_tmo_alg, NULL);
	/* Let a vsync already inside the hook finish before the code goes
	 * away, and before what it sets is put back: it asks for a window and
	 * writes the index, the matrix and the chroma gain table again. */
	msleep(200);
	vp_hdr_hist_window_set(0, 0, 0, 0, 0);	/* the whole frame again */
	index_apply(false);			/* and the kernel's index */
	sat_restore();				/* and its matrix */
	if (cg_ours)				/* and its chroma gain table off */
		aml_write_vcbus(VD1_HDR2_CTRL, aml_read_vcbus(VD1_HDR2_CTRL) & ~(1u | 1u << 12));
	misc_deregister(&tm_dev);
	pr_info("tonemap: unhooked\n");
}

module_init(tonemap_init);
module_exit(tonemap_exit);
MODULE_DESCRIPTION("SymphonyVP tone curve for the Amlogic HDR2 block");
MODULE_LICENSE("GPL");
