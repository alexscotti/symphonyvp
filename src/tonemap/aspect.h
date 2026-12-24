/* SPDX-License-Identifier: GPL-2.0-or-later */
/* aspect.h - aspect ratio switching on the frame (part of tonemap.ko; included
 * once by tonemap_main.c after fbars.h).
 *
 * Every captured frame's bars (fbars.h reads each one while aspect_hold is
 * set, a standard Dolby Vision frame's too: its intensity)
 * go through aspect_math.h's decision while the frame is still in the
 * look-ahead hold. A new ratio is taken from its first frame once it has held
 * for aspect_hold frames (twice that when it brings more bars), so with a
 * look-ahead longer than that the frame where the film changes ratio has not
 * been shown yet. A shorter look-ahead cuts the hold to the frames read
 * before a frame is shown (hold_ahead: the depth and one; 2 at least for
 * more bars): the ratio is taken on what it has, still before its first
 * frame is shown. As the hold hands each frame to the video layer
 * (hold_frame_out), the frame is named the placement for its ratio (kernel
 * patch 0023, vp_place_set: the crop, the window, the screen mode), and the
 * video layer lays out that frame with it: the picture changes on the frame
 * the film does.
 *
 *   aspect_hold   frames a new ratio must hold (0: off; vpapi, from the
 *                 Aspect Ratio Switching setting)
 *   aspect_slow   frames in a row for a ratio that comes on without a cut
 *   aspect_narrow 1: from a picture filling the frame to a narrower one too
 *                 (vpapi, Switch to Narrower Ratios); 0: never
 *   aspect_place  the placements, from vpin: "<gen>;<r> <ct> <cl> <cb> <cr>
 *                 <x> <y> <w> <h> <mode>;..." (r: ratio x100; crop in source
 *                 pixels, top left bottom right; window in output pixels;
 *                 mode the video layer's screen mode); empty: none
 *   aspect_now    "<ratio> <first frame> <frame shown>": the ratio of the
 *                 frame shown and the frame it started on (0: none decided)
 *   aspect_next   "<switches> <first frame> <ratio> <frame shown> <shown>":
 *                 the newest switch decided (how many so far, the captured
 *                 frame it starts on, its ratio; 0 0 0: none), and the last
 *                 frame handed to the video layer (<shown> 0: none yet). A
 *                 switch whose first frame is after the frame shown is still
 *                 in the look-ahead: it shows <first frame> - <frame shown>
 *                 frames from now (a masking controller starts early on it)
 *   aspect_stats  counts: frames read, switches, frames placed, unplaced
 *   aspect_reads  the last ASP_READS readings, oldest first: "<seq> <t> <b>
 *                 <l> <r> <et> <eb> <el> <er>" a line (the bars, and how
 *                 much of the picture's edge beside each is lit, 0-255),
 *                 "<seq> black" for a black frame
 *
 * A frame of a ratio with no placement, or with switching off, is shown with
 * the video layer's own placement (vpin's). */
#ifndef VP_ASPECT_H
#define VP_ASPECT_H

#include "aspect_math.h"

static char crop[48];			/* window.h: vpin's crop */

#define VP_PLACE_PROVIDER 0x5650	/* kernel patch 0023 */
void vp_place_set(u32 tag, const int *crop, const int *win, u32 wide);

static uint aspect_hold;
static uint aspect_slow = 144;
static uint aspect_narrow;
static char aspect_now[48] = "0 0 0";

static DEFINE_SPINLOCK(asp_lock);
static struct asp_state asp;
static u32 asp_last_seq;
static bool asp_have_seq;
#define ASP_RING 16
static struct { u32 from, ratio; } asp_sw[ASP_RING];
static unsigned int asp_sw_n;		/* switches kept (newest at asp_sw_n - 1, mod ASP_RING) */
static unsigned long asp_reads, asp_switches, asp_placed, asp_unplaced;
#define ASP_READS 128
static struct { u32 seq; u16 t, b, l, r; u8 edge[4]; bool black; } asp_rd[ASP_READS];

/* the placements: ratio -> tag (0: none) and its crop, for the measuring window */
/* 13: the standard ratios vpapi knows. Their tags take the kernel's slots
 * 0-12 and 16-28; gs.c has the rest. */
#define ASP_PLACES 13
static struct asp_place {
	u32 ratio, tag;
	int crop[4], win[4];
	u32 mode;
} asp_places[ASP_PLACES];
static unsigned int asp_n_places;
static u32 asp_gen;
static char aspect_place[ASP_PLACES * 64] = "";

/* the frame shown: its ratio and tag, and the crop the measuring window uses */
static u32 asp_shown_ratio, asp_shown_tag;
static u32 asp_out_seq;			/* the last frame handed to the video layer */
static bool asp_have_out;
static char crop_placed[48] = "";
static bool crop_is_placed;

static bool asp_seq_after(u32 a, u32 b)		/* a later than b */
{
	return (s32)(a - b) > 0;
}

/* fbars.h's thread: captured frame `seq`'s reading. */
static void asp_feed(u32 seq, const struct asp_reading *rd)
{
	unsigned long flags;
	u32 from = 0, r;

	spin_lock_irqsave(&asp_lock, flags);
	if (asp_have_seq && !asp_seq_after(seq, asp_last_seq)) {
		spin_unlock_irqrestore(&asp_lock, flags);
		return;
	}
	asp_have_seq = true;
	asp_last_seq = seq;
	{
		unsigned int k = asp_reads % ASP_READS;

		asp_rd[k].seq = seq;
		asp_rd[k].black = rd->black;
		asp_rd[k].t = rd->t;
		asp_rd[k].b = rd->b;
		asp_rd[k].l = rd->l;
		asp_rd[k].r = rd->r;
		memcpy(asp_rd[k].edge, rd->edge, sizeof(asp_rd[k].edge));
	}
	asp_reads++;
	r = asp_step(&asp, seq, rd, READ_ONCE(aspect_hold), hold_ahead(), READ_ONCE(aspect_slow),
		     READ_ONCE(aspect_narrow) != 0, &from);
	if (r) {
		asp_sw[asp_sw_n % ASP_RING].from = from;
		asp_sw[asp_sw_n % ASP_RING].ratio = r;
		asp_sw_n++;
		asp_switches++;
	}
	spin_unlock_irqrestore(&asp_lock, flags);
}

/* The ratio decided for captured frame `seq` (0: none). Called with asp_lock. */
static u32 asp_ratio_for_locked(u32 seq)
{
	unsigned int i, n = min_t(unsigned int, asp_sw_n, ASP_RING);

	for (i = 1; i <= n; i++) {
		unsigned int k = (asp_sw_n - i) % ASP_RING;

		if (!asp_seq_after(asp_sw[k].from, seq))
			return asp_sw[k].ratio;
	}
	return 0;
}

static void asp_reset(void)
{
	unsigned long flags;

	spin_lock_irqsave(&asp_lock, flags);
	memset(&asp, 0, sizeof(asp));
	asp_have_seq = false;
	asp_sw_n = 0;
	asp_shown_ratio = asp_shown_tag = 0;
	asp_have_out = false;
	crop_is_placed = false;
	spin_unlock_irqrestore(&asp_lock, flags);
	scnprintf(aspect_now, sizeof(aspect_now), "0 0 0");
}

/* hold.c, interrupt context: frame `seq` goes to the video layer now. */
void hold_frame_out(struct vframe_s *vf, u32 seq)
{
	unsigned long flags;
	u32 r = 0, tag = 0, from = 0;
	unsigned int i;
	bool changed;

	spin_lock_irqsave(&asp_lock, flags);
	asp_out_seq = seq;
	asp_have_out = true;
	if (READ_ONCE(aspect_hold)) {
		r = asp_ratio_for_locked(seq);
		for (i = 0; r && i < asp_n_places; i++)
			if (asp_places[i].ratio == r) {
				tag = asp_places[i].tag;
				break;
			}
	}
	if (tag) {
		memset(&vf->pic_mode, 0, sizeof(vf->pic_mode));
		vf->pic_mode.provider = (enum pic_mode_provider_e)VP_PLACE_PROVIDER;
		vf->pic_mode.custom_ar = tag;
		vf->pic_mode.screen_mode = 0xff;
		asp_placed++;
	} else {
		if ((int)vf->pic_mode.provider == VP_PLACE_PROVIDER)
			memset(&vf->pic_mode, 0, sizeof(vf->pic_mode));
		if (r)
			asp_unplaced++;
	}
	changed = r != asp_shown_ratio || tag != asp_shown_tag;
	if (changed) {
		asp_shown_ratio = r;
		asp_shown_tag = tag;
		crop_is_placed = tag != 0;
		if (tag)
			scnprintf(crop_placed, sizeof(crop_placed), "%d %d %d %d", asp_places[i].crop[0],
				  asp_places[i].crop[1], asp_places[i].crop[2], asp_places[i].crop[3]);
	}
	if (r) {
		unsigned int n = min_t(unsigned int, asp_sw_n, ASP_RING), j;

		for (j = 1; j <= n; j++) {
			unsigned int k = (asp_sw_n - j) % ASP_RING;

			if (!asp_seq_after(asp_sw[k].from, seq)) {
				from = asp_sw[k].from;
				break;
			}
		}
	}
	spin_unlock_irqrestore(&asp_lock, flags);
	scnprintf(aspect_now, sizeof(aspect_now), "%u %u %u", r, from, seq);
}

/* window.h: the crop of the frame shown (the placement's, else vpin's `crop`). */
static const char *crop_now(void)
{
	static char crop_gs[48];
	int c[4];

	if (gs_shown_frame(c)) {	/* the GPU scaler's frame: only its sides are cropped */
		scnprintf(crop_gs, sizeof(crop_gs), "%d %d %d %d", c[0], c[1], c[2], c[3]);
		return crop_gs;
	}
	return READ_ONCE(crop_is_placed) ? crop_placed : crop;
}

/* gs.c (hold.h): how captured frame `seq` is placed when it is shown: as
 * hold_frame_out decides, a ratio's placement while those are in use, else
 * the video layer's own (vpin's crop and window). */
static char layer_window[64];
bool tm_place_for(u32 seq, int *crop4, int *win4, u32 *mode)
{
	unsigned long flags;
	unsigned int i;
	bool found = false;
	int x0, y0, x1, y1;
	u32 r;

	spin_lock_irqsave(&asp_lock, flags);
	if (READ_ONCE(aspect_hold)) {
		r = asp_ratio_for_locked(seq);
		for (i = 0; r && i < asp_n_places; i++)
			if (asp_places[i].ratio == r) {
				memcpy(crop4, asp_places[i].crop, sizeof(asp_places[i].crop));
				memcpy(win4, asp_places[i].win, sizeof(asp_places[i].win));
				*mode = asp_places[i].mode;
				found = true;
				break;
			}
	}
	spin_unlock_irqrestore(&asp_lock, flags);
	if (found)
		return true;
	if (sscanf(crop, "%d %d %d %d", &crop4[0], &crop4[1], &crop4[2], &crop4[3]) != 4)
		return false;
	if (sscanf(layer_window, "%d %d %d %d %u", &x0, &y0, &x1, &y1, mode) != 5 || x1 < x0 || y1 < y0)
		return false;
	win4[0] = x0;
	win4[1] = y0;
	win4[2] = x1 - x0 + 1;
	win4[3] = y1 - y0 + 1;
	return true;
}

/* aspect_place written: the placements, each set in the kernel under a new tag. */
static int aspect_place_set(const char *val, const struct kernel_param *kp)
{
	struct asp_place p[ASP_PLACES];
	unsigned int n = 0, gen;
	const char *s = val;
	unsigned long flags;
	int used;

	if (strlen(val) >= sizeof(aspect_place))
		return -EINVAL;
	if (sscanf(s, "%u;%n", &gen, &used) == 1)	/* vpin's count: ours is used */
		s += used;
	gen = ++asp_gen;
	while (*s && *s != '\n' && n < ASP_PLACES) {
		int crop[4], win[4];
		u32 ratio, mode;

		if (sscanf(s, "%u %d %d %d %d %d %d %d %d %u%n", &ratio, &crop[0], &crop[1], &crop[2], &crop[3],
			   &win[0], &win[1], &win[2], &win[3], &mode, &used) != 10)
			return -EINVAL;
		s += used;
		if (*s == ';')
			s++;
		p[n].ratio = ratio;
		/* two banks of slots, so the frames still naming the last ones keep them */
		p[n].tag = (gen << 8) | (n + (gen & 1 ? 16 : 0));
		memcpy(p[n].crop, crop, sizeof(crop));
		memcpy(p[n].win, win, sizeof(win));
		p[n].mode = mode;
		vp_place_set(p[n].tag, crop, win, mode);
		n++;
	}
	spin_lock_irqsave(&asp_lock, flags);
	memcpy(asp_places, p, sizeof(p[0]) * n);
	asp_n_places = n;
	spin_unlock_irqrestore(&asp_lock, flags);
	strscpy(aspect_place, val, sizeof(aspect_place));
	return 0;
}

static const struct kernel_param_ops aspect_place_ops = {
	.set = aspect_place_set,
	.get = param_get_string,
};
static struct kparam_string aspect_place_str = { .maxlen = sizeof(aspect_place), .string = aspect_place };
module_param_cb(aspect_place, &aspect_place_ops, &aspect_place_str, 0644);
MODULE_PARM_DESC(aspect_place, "placements by ratio, from vpin: <gen>;<r> <crop t l b r> <window x y w h> <mode>;...");

static int aspect_stats_get(char *buf, const struct kernel_param *kp)
{
	return scnprintf(buf, PAGE_SIZE, "read %lu switches %lu placed %lu unplaced %lu\n",
			 asp_reads, asp_switches, asp_placed, asp_unplaced);
}

static const struct kernel_param_ops aspect_stats_ops = { .get = aspect_stats_get };

static int aspect_reads_get(char *buf, const struct kernel_param *kp)
{
	unsigned long n, i, flags;
	int len = 0;

	spin_lock_irqsave(&asp_lock, flags);
	n = min_t(unsigned long, asp_reads, ASP_READS);
	for (i = asp_reads - n; i < asp_reads && len < PAGE_SIZE - 40; i++) {
		unsigned int k = i % ASP_READS;

		if (asp_rd[k].black)
			len += scnprintf(buf + len, PAGE_SIZE - len, "%u black\n", asp_rd[k].seq);
		else
			len += scnprintf(buf + len, PAGE_SIZE - len, "%u %u %u %u %u %u %u %u %u\n", asp_rd[k].seq,
					 asp_rd[k].t, asp_rd[k].b, asp_rd[k].l, asp_rd[k].r, asp_rd[k].edge[0],
					 asp_rd[k].edge[1], asp_rd[k].edge[2], asp_rd[k].edge[3]);
	}
	spin_unlock_irqrestore(&asp_lock, flags);
	return len;
}

static const struct kernel_param_ops aspect_reads_ops = { .get = aspect_reads_get };

static int aspect_next_get(char *buf, const struct kernel_param *kp)
{
	unsigned long flags;
	u32 from = 0, ratio = 0, out;
	unsigned int n;
	bool have_out;

	spin_lock_irqsave(&asp_lock, flags);
	n = asp_sw_n;
	if (n) {
		from = asp_sw[(n - 1) % ASP_RING].from;
		ratio = asp_sw[(n - 1) % ASP_RING].ratio;
	}
	out = asp_out_seq;
	have_out = asp_have_out;
	spin_unlock_irqrestore(&asp_lock, flags);
	return scnprintf(buf, PAGE_SIZE, "%u %u %u %u %u\n", n, from, ratio, out, have_out ? 1 : 0);
}

static const struct kernel_param_ops aspect_next_ops = { .get = aspect_next_get };
module_param_cb(aspect_next, &aspect_next_ops, NULL, 0444);
MODULE_PARM_DESC(aspect_next, "the newest switch decided (count, first frame, ratio x100) and the frame shown (seq, 1 once one has)");
module_param_cb(aspect_reads, &aspect_reads_ops, NULL, 0444);
module_param_cb(aspect_stats, &aspect_stats_ops, NULL, 0444);
module_param(aspect_hold, uint, 0644);
MODULE_PARM_DESC(aspect_hold, "aspect ratio switching: frames a new ratio holds before it is taken (0 off)");
module_param(aspect_narrow, uint, 0644);
MODULE_PARM_DESC(aspect_narrow, "1: a picture that fills the frame may turn narrower (a pillarbox); 0: never");
module_param(aspect_slow, uint, 0644);
MODULE_PARM_DESC(aspect_slow, "frames in a row for a ratio that comes on without a cut");
module_param_string(aspect_now, aspect_now, sizeof(aspect_now), 0444);
MODULE_PARM_DESC(aspect_now, "ratio x100 of the frame shown, the frame it started on, the frame shown");

#endif
