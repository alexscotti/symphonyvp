// SPDX-License-Identifier: GPL-2.0-or-later
/*
 * capture.c - look-ahead L2: each frame measured when it is CAPTURED (part of
 * tonemap.ko).
 *
 * On T7 the capture side (vdin0) has no HDR2 histogram, but vdin writes, next
 * to the compressed frame the video layer shows, a small uncompressed copy of
 * it (its "double write": 960x540, 4:2:2, 8 bits, one plane; measured on the
 * Cube 2026-12-05 with vf_info). As a frame enters the look-ahead hold, a
 * kernel thread reads that copy (capture_step 2, the default: every other
 * pixel pair of every other line; 1: every pixel), converts each pixel from
 * BT.2020 limited-range Y'CbCr to R'G'B' (still PQ) and counts max(R',G',B')
 * into 128 bins of PQ: the same histogram the HDR2 block makes when the frame
 * is shown. With capture_luma, a quarter of the pixels (every other pair of
 * every other line) also go into a second histogram, of luminance: R'G'B' to
 * light (pq_tables.h), Y = 0.2627 R + 0.6780 G + 0.0593 B, and the PQ bin of
 * Y, for a gain indexed by luminance. The black bars the display-side search
 * found are left out. The same pixels' bins are also averaged in 16 x 9 zones
 * of the picture (VP_TM_ZONES): where the picture changed, for vpd's cut
 * detection (a cut changes the zones everywhere at once; a pan, a truck
 * entering or a flare changes some, or over several frames).
 *
 * Measured on the Cube 2026-12-07 (4K24 HDR10 in, a paused frame of 2568
 * nits): a frame takes 2.6 ms at step 2 and 9.1 ms at step 1, and the
 * luminance histogram 3.2 ms more. The 99.995 % peak against the HDR2
 * block's of the same picture: 0.959 at step 2, 0.977 at step 1.
 * The result goes to the daemon as a VP_TM_CAPTURED record, N frames before
 * the frame is shown.
 *
 *   /sys/module/tonemap/parameters/capture_hist   1 (default): measure; 0: off
 *   /sys/module/tonemap/parameters/capture_step   2 (default) or 1, above
 *   /sys/module/tonemap/parameters/capture_luma   1: the luminance histogram too
 *   /sys/module/tonemap/parameters/capture_state  frames measured, skipped, ms
 *   /sys/module/tonemap/parameters/dw_order       byte order of the 4:2:2
 *       copy: 0 Y U Y V, 1 U Y V Y, 2 V Y U Y (default: measured on the Cube
 *       2026-12-05, the Oppo's blue menu: lanes 1 and 3 equal (luma), lane 2
 *       the higher chroma (Cb, blue)), 3 Y V Y U
 *   /sys/module/tonemap/parameters/tun_cr_first   the 12-bit tunnel's copy
 *       (below): 0 (default) even pixels carry Cb, 1 Cr
 *   /sys/module/tonemap/parameters/dw_lanes       the four byte lanes' means
 *       on the last frame (to check dw_order on a live picture: luma lanes
 *       vary with the picture, chroma lanes sit near 128 on grey)
 *
 * The 12-bit tunnel (kernel patch 0013, frames marked VIDTYPE_EXT_VP_TUNNEL):
 * the frame is stored as the receiver packed it, 8-bit 4:4:4, and the copy is
 * of those bytes, three a pixel in 8-byte words stored last byte first: the
 * chroma sample's top 8 bits, luma's top 8 bits, the low nibbles (not used).
 * vdin makes that copy a third of the width from pixels of one kind, so
 * chroma is Cb and Cr on alternate pixels: a 4:2:2 picture again, read as
 * pixel pairs (measured on the Cube 2026-12-08).
 */
#include <linux/delay.h>
#include <linux/dma-direction.h>
#include <linux/kernel.h>
#include <linux/kthread.h>
#include <linux/math64.h>
#include <linux/mm.h>
#include <linux/module.h>
#include <linux/moduleparam.h>
#include <linux/mutex.h>
#include <linux/sched.h>
#include <linux/spinlock.h>
#include <linux/timekeeping.h>
#include <linux/wait.h>
#include <linux/amlogic/media/vfm/vframe.h>
#include <linux/amlogic/media/codec_mm/codec_mm.h>

#include "tonemap_uapi.h"
#include "hold.h"
#include "capture_math.h"
#include "dvmeta_math.h"

static uint capture_step = 2;
module_param(capture_step, uint, 0644);
MODULE_PARM_DESC(capture_step, "max(R,G,B) from 1: every pixel, 2: every other pixel pair of every other line");
static uint capture_luma;
module_param(capture_luma, uint, 0644);
MODULE_PARM_DESC(capture_luma, "the luminance histogram too: 1 on, 0 off (default)");
static uint capture_hist = 1;
module_param(capture_hist, uint, 0644);
MODULE_PARM_DESC(capture_hist, "measure frames when captured (look-ahead): 1 on, 0 off");
/* A whole frame's samples (capture_math.h, p10_block): 0, a block's mean, as
 * vdin's small copy has it (the default); 1, a pixel pair of the frame
 * itself, from the middle of each block: thin bright detail at its own
 * level, as a standard Dolby Vision frame is read (capture_dv). For
 * measuring the one against the other on the box. */
static uint capture_whole;
module_param(capture_whole, uint, 0644);
MODULE_PARM_DESC(capture_whole, "a whole frame's samples: 0 each block's mean (default), 1 a pixel pair of the frame itself");
static uint dw_order = 2;
module_param(dw_order, uint, 0644);
MODULE_PARM_DESC(dw_order, "the 4:2:2 copy's byte order: 0 YUYV, 1 UYVY, 2 VYUY, 3 YVYU");

/* Byte positions of Y0 U Y1 V in a pixel pair, by dw_order. */
static const u8 lanes_of[4][4] = {
	{ 0, 1, 2, 3 },		/* Y U Y V */
	{ 1, 0, 3, 2 },		/* U Y V Y */
	{ 1, 2, 3, 0 },		/* V Y U Y */
	{ 0, 3, 2, 1 },		/* Y V Y U */
};
void capture_dw_luma(u32 *y0, u32 *y1)
{
	const u8 *ln = lanes_of[min_t(uint, READ_ONCE(dw_order), 3)];

	*y0 = ln[0];
	*y1 = ln[2];
}

static uint tun_cr_first;
module_param(tun_cr_first, uint, 0644);
MODULE_PARM_DESC(tun_cr_first, "the 12-bit tunnel's copy: 0 even pixels carry Cb, 1 Cr");
#ifndef VIDTYPE_EXT_VP_TUNNEL
#define VIDTYPE_EXT_VP_TUNNEL 0x8000	/* kernel patch 0013 */
#endif
static char capture_state[96] = "idle";
module_param_string(capture_state, capture_state, sizeof(capture_state), 0444);
static char dw_lanes[64] = "";
module_param_string(dw_lanes, dw_lanes, sizeof(dw_lanes), 0444);

/* Zone sums for one frame (the zones of the area measured). */
struct zacc {
	u32 sum[VP_TM_ZONES], n[VP_TM_ZONES];
	u32 x0, xw, y0, yh;	/* the area: first pixel, width; first line, height */
};
static void zacc_init(struct zacc *z, u32 x0, u32 x1, u32 y0, u32 y1)
{
	memset(z, 0, sizeof(*z));
	z->x0 = x0;
	z->xw = x1 > x0 ? x1 - x0 : 1;
	z->y0 = y0;
	z->yh = y1 > y0 ? y1 - y0 : 1;
}
static inline unsigned int zacc_row(const struct zacc *z, u32 y)
{
	return min_t(u32, (y - z->y0) * VP_TM_ZY / z->yh, VP_TM_ZY - 1) * VP_TM_ZX;
}
static inline void zacc_add(struct zacc *z, unsigned int row, u32 x, unsigned int bin)
{
	unsigned int i = row + min_t(u32, (x - z->x0) * VP_TM_ZX / z->xw, VP_TM_ZX - 1);

	z->sum[i] += bin;
	z->n[i]++;
}
/* The zones into a record (zeroed), for a frame measured over `now`. When that
 * is another area than the frame before's (`last`: each measuring thread's
 * own, taken as records are sent), the zones are of another grid: compared
 * with the frame before's every one of them moved, which vpd read as a cut
 * (2.39 bars found or lost: the top and bottom rows between picture and
 * black). Such a frame goes without zones and says so (area_new); vpd then
 * decides it and the three frames either side by the histogram, as it did
 * before there were zones. */
static void zacc_put(const struct zacc *z, struct vp_tm_frame *r, struct cap_area *last,
		     const struct cap_area *now)
{
	unsigned int i;

	if (cap_area_new(last, now)) {
		r->area_new = 1;
		return;
	}
	for (i = 0; i < VP_TM_ZONES; i++)
		r->zone[i] = z->n[i] ? (u16)div_u64((u64)z->sum[i] * VP_TM_ZONE_ONE, z->n[i]) : 0;
	r->zones = VP_TM_ZONES;
}

#define PENDING 8
static struct pend {
	unsigned long phys;
	u32 stride, w, h;		/* bytes a line, pixels, lines */
	u32 seq;
	bool tunnel;			/* three bytes a pixel, the 12-bit tunnel's */
	bool p10;			/* the whole frame, 10-bit 4:2:2 (capture_math.h's p10_px) */
	bool quick;			/* ... above 30 frames a second: every other block */
} pending[PENDING];
static unsigned int p_head, p_count;
static DEFINE_SPINLOCK(p_lock);
static DECLARE_WAIT_QUEUE_HEAD(p_wait);
static DEFINE_MUTEX(job_lock);		/* held while a frame is read (capture_flush) */
static struct task_struct *worker;
static unsigned long n_done, n_skip;
static u64 ns_total;

/* hold.c, interrupt context: a captured frame, if it carries the copy. */
void capture_frame(struct vframe_s *vf, u32 seq)
{
	const struct canvas_config_s *c = &vf->canvas0_config[0];
	bool tunnel = (vf->type_ext & VIDTYPE_EXT_VP_TUNNEL) && (vf->type & VIDTYPE_VIU_444);
	unsigned long flags;
	bool p10;

	if (!READ_ONCE(capture_hist))
		return;
	if (dvmeta_takes(vf))		/* a standard Dolby Vision frame: capture_dv, from dvmeta.c */
		return;
	/* A frame stored whole and not compressed (10-bit 4:2:2: a 1080p input,
	 * or any with the GPU scaler on, which has vpin turn compression off)
	 * carries no small copy: the frame itself is measured, at the copy's
	 * density. Until 2026-12-24 such a frame was not measured at all. */
	p10 = !tunnel && !(vf->type & VIDTYPE_COMPRESS) && (vf->type & VIDTYPE_VIU_422) &&
	      p10_frame_ok(vf->bitdepth, vf->width, c->width);
	/* the copy: one plane, linear; 4:2:2, 2 bytes a pixel, or the tunnel's 3
	 * (tun_copy_ok: only the copy at a third of the width) */
	if (vf->plane_num != 1 || !c->phy_addr || c->block_mode || !vf->width || !vf->height ||
	    (!p10 && (!(vf->type & VIDTYPE_COMPRESS) ||
		      (tunnel ? !tun_copy_ok(vf->compWidth, vf->width, c->width) :
				c->width < vf->width * 2 || !(vf->type & VIDTYPE_VIU_422))))) {
		n_skip++;
		return;
	}
	spin_lock_irqsave(&p_lock, flags);
	if (p_count < PENDING) {
		struct pend *p = &pending[(p_head + p_count) % PENDING];

		p->phys = c->phy_addr;
		p->stride = c->width;
		p->w = vf->width;
		p->h = vf->height;
		p->seq = seq;
		p->tunnel = tunnel;
		p->p10 = p10;
		/* a 2160p frame read whole takes 24 ms (seen on the Cube): at 50 or
		 * 60 a second every other block of every other row is read */
		p->quick = p10 && vf->width >= 3840 && vf->duration && vf->duration < 96000 / 31;
		p_count++;
	} else {
		n_skip++;
	}
	spin_unlock_irqrestore(&p_lock, flags);
	wake_up(&p_wait);
}

static void measure(const struct pend *p)
{
	struct vp_tm_frame *r;
	struct zacc *z;
	u8 *base;
	u32 t, l, bot, rt, fw, fh, y0, y1, x0, x1, x, y, pixels = 0;
	u64 lane[4] = { 0 }, lanes_n = 0, t0 = ktime_get_ns();
	u32 step = READ_ONCE(capture_step) == 2 || p->quick ? 2 : 1;
	bool luma = READ_ONCE(capture_luma);
	const u8 *ln = lanes_of[min_t(uint, READ_ONCE(dw_order), 3)];
	int yi = ln[0], ui = ln[1], y2 = ln[2], vi = ln[3];
	bool cr_first = READ_ONCE(tun_cr_first);
	bool own = READ_ONCE(capture_whole) == 1;
	/* a whole frame is read in blocks, a pair of the small copy's pixels each
	 * (capture_math.h, p10_block): 3 pixel pairs by 4 lines for 2160p, 2 by 2
	 * for 1080p, the pair itself below */
	u32 bp = !p->p10 ? 1 : p->w >= 3840 ? 3 : p->w >= 1920 ? 2 : 1;	/* pairs a block */
	u32 k = !p->p10 ? 1 : p->w >= 3840 ? 4 : p->w >= 1920 ? 2 : 1;	/* lines a block */

	if (!pfn_valid(PHYS_PFN(p->phys))) {
		n_skip++;
		return;
	}
	base = page_address(pfn_to_page(PHYS_PFN(p->phys)));
	if (!base) {
		n_skip++;
		return;
	}
	r = kzalloc(sizeof(*r), GFP_KERNEL);
	z = kmalloc(sizeof(*z), GFP_KERNEL);
	if (!r || !z) {
		kfree(r);
		kfree(z);
		return;
	}
	/* what vdin wrote, not what an earlier read of this buffer left in the cache */
	if (!p->p10)
		codec_mm_dma_flush(base, p->stride * p->h, DMA_FROM_DEVICE);

	/* the bars found on the shown frames, scaled to the copy */
	tm_bars(&t, &l, &bot, &rt, &fw, &fh);
	bar_rows(t, l, bot, rt, fw, fh, p->w, p->h, &y0, &y1, &x0, &x1);
	zacc_init(z, x0, x1, y0, y1);
	if (p->p10) {
		x0 &= ~1u;
		yi = 0; ui = 1; y2 = 2; vi = 3;
	}
	for (y = y0; y < y1; y += step * k) {
		const u8 *row = base + (size_t)y * p->stride;
		bool luma_row = luma && !(((y - y0) / k) & 1);
		unsigned int zrow = zacc_row(z, y);

		if (p->p10)	/* the lines read: this one and the block's others */
			codec_mm_dma_flush((void *)row, (size_t)p->stride * min_t(u32, k, y1 - y), DMA_FROM_DEVICE);
		for (x = x0; x + 1 < x1; x += 2 * step * bp) {	/* a pixel pair: Y0 Y1 with one Cb Cr */
			const u8 *m = row + x * 2;
			u8 tun[4];
			u16 blk[4] = { 0, 0, 0, 0 };
			int cr, cg, cb;

			int c0 = 0, c1 = 0, cp = 0, cn = 0, yp = 0, yn = 0, ty0 = 0, ty1 = 0;

			if (p->tunnel) {	/* the pair as Y0 Cb Y1 Cr, 12 bits */
				tun_px(row, x, &c0, &ty0);
				tun_px(row, x + 1, &c1, &ty1);
				/* the samples of the other kind either side (tun_rgb) */
				cp = c1; yp = ty1; cn = c0; yn = ty0;
				if (x)
					tun_px(row, x - 1, &cp, &yp);
				if (x + 2 < p->w)
					tun_px(row, x + 2, &cn, &yn);
				/* the lanes' means: the top 8 bits */
				tun[0] = ty0 >> 4;
				tun[1] = (cr_first ? c1 : c0) >> 4;
				tun[2] = ty1 >> 4;
				tun[3] = (cr_first ? c0 : c1) >> 4;
				m = tun; yi = 0; ui = 1; y2 = 2; vi = 3;
				tun_rgb(ty0, c0, c1, ty1, cp, yp, cr_first, &cr, &cg, &cb);
			} else {
				if (p->p10) {	/* a pair of the copy's pixels, as Y0 Cb Y1 Cr, 10 bits */
					u32 kk = min_t(u32, k, y1 - y);

					if (own)	/* the pair in the middle of the block, as it is */
						p10_block(row + (size_t)(kk / 2) * p->stride, p->stride, x + 2 * (bp / 2), 1, 1, blk);
					else
						p10_block(row, p->stride, x, bp, kk, blk);
					rgb_fine(2 * blk[0], 2 * blk[1], 2 * blk[3], &cr, &cg, &cb);
				} else {
					rgb_of(m[yi], m[ui], m[vi], &cr, &cg, &cb);
				}
			}
			{
				unsigned int b = bin_of(cr, cg, cb);

				r->hist[b]++;
				zacc_add(z, zrow, x, b);
			}
			if (luma_row && !(((x - x0) / bp) & 2))
				r->lhist[lbin_of(cr, cg, cb)]++;
			if (p->tunnel)
				tun_rgb(ty1, c1, c0, ty0, cn, yn, !cr_first, &cr, &cg, &cb);
			else if (p->p10)
				rgb_fine(2 * blk[2], 2 * blk[1], 2 * blk[3], &cr, &cg, &cb);
			else
				rgb_of(m[y2], m[ui], m[vi], &cr, &cg, &cb);
			{
				unsigned int b = bin_of(cr, cg, cb);

				r->hist[b]++;
				zacc_add(z, zrow, x + 1, b);
			}
			if (luma_row && !(((x - x0) / bp) & 2))
				r->lhist[lbin_of(cr, cg, cb)]++;
			pixels += 2;
			if ((y & 31) == 0 && !p->p10) {
				lane[0] += m[0]; lane[1] += m[1]; lane[2] += m[2]; lane[3] += m[3];
				lanes_n++;
			}
		}
		cond_resched();
	}
	/* still the same frame? (a hold this short may have shown it and given
	 * it back; vdin may then have written a new frame into the buffer) */
	if (!hold_is_queued(p->seq)) {
		n_skip++;
		kfree(r);
		kfree(z);
		return;
	}
	{
		static struct cap_area last;	/* this thread's (vp_capture) */
		const struct cap_area now = { p->w, p->h, x0, x1, y0, y1 };

		zacc_put(z, r, &last, &now);
	}
	kfree(z);
	r->version = VP_TM_VERSION;
	r->frame = p->seq;
	r->time_ns = ktime_get_ns();
	r->kind = VP_TM_CAPTURED;
	r->seq = p->seq;
	r->pixels = pixels;
	tm_meta(&r->max_cll);
	hp_fill(p->seq, r);
	tm_queue_captured(r);
	kfree(r);
	n_done++;
	ns_total += ktime_get_ns() - t0;
	if (lanes_n)
		scnprintf(dw_lanes, sizeof(dw_lanes), "%llu %llu %llu %llu",
			  div64_u64(lane[0], lanes_n), div64_u64(lane[1], lanes_n),
			  div64_u64(lane[2], lanes_n), div64_u64(lane[3], lanes_n));
	scnprintf(capture_state, sizeof(capture_state), "measured %lu skipped %lu avg %llu us last %llu us %ux%u",
		  n_done, n_skip, div64_u64(ns_total, n_done * 1000), div64_u64(ktime_get_ns() - t0, 1000), p->w, p->h);
}

/* dvmeta.c's thread: a standard Dolby Vision frame measured. It has no small
 * copy: the stored picture itself is read (three bytes a pixel in 8-byte words
 * stored last byte first: chroma's top 8 bits, luma's, the low nibbles; even
 * pixels carry P, odd ones T), as many pixels as of the copy (capture_step 2:
 * every 8th line and every 8th pixel pair of a 3840x2160 frame), each to light
 * and its max(R,G,B) and luminance bins (dvmeta_math.h), with the frame's own
 * matrices `a` and `g` and offsets `off`. `d`: what the frame's metadata says,
 * sent along. */
void capture_dv(unsigned long phys, u32 stride, u32 w, u32 h, u32 seq,
		const s32 *a, const s32 *g, const s32 *off, const struct dvm_info *d)
{
	struct vp_tm_frame *r;
	struct zacc *z;
	u8 *base;
	u32 t, l, bot, rt, fw, fh, y0, y1, x0, x1, x, y, pixels = 0, n_row = 0;
	u64 t0 = ktime_get_ns();
	u32 step = READ_ONCE(capture_step) == 2 ? 2 : 1;
	u32 ys = max_t(u32, 1, h / 540) * step, xs = 2 * max_t(u32, 1, w / 960) * step;
	bool luma = READ_ONCE(capture_luma);

	if (!READ_ONCE(capture_hist))
		return;
	if (!w || !h || stride < w * 3 || (stride & 7) || !pfn_valid(PHYS_PFN(phys))) {
		n_skip++;
		return;
	}
	base = page_address(pfn_to_page(PHYS_PFN(phys)));
	if (!base) {
		n_skip++;
		return;
	}
	r = kzalloc(sizeof(*r), GFP_KERNEL);
	z = kmalloc(sizeof(*z), GFP_KERNEL);
	if (!r || !z) {
		kfree(r);
		kfree(z);
		return;
	}
	tm_bars(&t, &l, &bot, &rt, &fw, &fh);
	bar_rows(t, l, bot, rt, fw, fh, w, h, &y0, &y1, &x0, &x1);
	zacc_init(z, x0, x1, y0, y1);
	for (y = y0; y < y1; y += ys, n_row++) {
		const u8 *row = base + (size_t)y * stride;
		bool luma_row = luma && !(n_row & 1);
		u32 n_pair = 0;
		unsigned int zrow = zacc_row(z, y);

		/* what vdin wrote, not what an earlier read of this line left in the cache */
		codec_mm_dma_flush((void *)row, stride, DMA_FROM_DEVICE);
		for (x = x0; x + 1 < x1; x += xs, n_pair++) {
			u32 c0 = row[tun_at(x * 3)], i0 = row[tun_at(x * 3 + 1)], m0 = row[tun_at(x * 3 + 2)];
			u32 c1 = row[tun_at(x * 3 + 3)], i1 = row[tun_at(x * 3 + 4)], m1 = row[tun_at(x * 3 + 5)];
			int p12 = (c0 << 4) | (m0 >> 4), t12 = (c1 << 4) | (m1 >> 4);
			unsigned int b, lb;

			dvm_pixel_bins(a, g, off, (i0 << 4) | (m0 & 15), p12, t12, &b, &lb);
			r->hist[b]++;
			zacc_add(z, zrow, x, b);
			if (luma_row && !(n_pair & 1))
				r->lhist[lb]++;
			dvm_pixel_bins(a, g, off, (i1 << 4) | (m1 & 15), p12, t12, &b, &lb);
			r->hist[b]++;
			zacc_add(z, zrow, x + 1, b);
			if (luma_row && !(n_pair & 1))
				r->lhist[lb]++;
			pixels += 2;
		}
		cond_resched();
	}
	/* still the same frame? (see measure) */
	if (!hold_is_queued(seq)) {
		n_skip++;
		kfree(r);
		kfree(z);
		return;
	}
	{
		static struct cap_area last;	/* this thread's (vp_dvmeta) */
		const struct cap_area now = { w, h, x0, x1, y0, y1 };

		zacc_put(z, r, &last, &now);
	}
	kfree(z);
	r->version = VP_TM_VERSION;
	r->frame = seq;
	r->time_ns = ktime_get_ns();
	r->kind = VP_TM_CAPTURED;
	r->seq = seq;
	r->pixels = pixels;
	tm_meta(&r->max_cll);
	dvm_fill(r, d);
	hp_fill(seq, r);
	tm_queue_captured(r);
	kfree(r);
	n_done++;
	ns_total += ktime_get_ns() - t0;
	scnprintf(capture_state, sizeof(capture_state), "measured %lu skipped %lu avg %llu us last %llu us %ux%u (the frame)",
		  n_done, n_skip, div64_u64(ns_total, n_done * 1000), div64_u64(ktime_get_ns() - t0, 1000), w, h);
}

static int capture_thread(void *arg)
{
	while (!kthread_should_stop()) {
		struct pend p;
		unsigned long flags;
		bool have = false;

		wait_event_interruptible(p_wait, p_count || kthread_should_stop());
		mutex_lock(&job_lock);		/* before the frame is taken: capture_flush */
		spin_lock_irqsave(&p_lock, flags);
		if (p_count) {
			p = pending[p_head];
			p_head = (p_head + 1) % PENDING;
			p_count--;
			have = true;
		}
		spin_unlock_irqrestore(&p_lock, flags);
		if (have)
			measure(&p);
		mutex_unlock(&job_lock);
	}
	return 0;
}

/* hold.c, process context (may sleep): vdin is about to free its frames. A
 * frame is read by its address, and reading starts with a cache flush of
 * its memory, which must still be vdin's: the frames waiting are not read
 * (counted skipped) and the one being read is waited for. */
void capture_flush(void)
{
	unsigned long flags;

	spin_lock_irqsave(&p_lock, flags);
	n_skip += p_count;
	p_head = p_count = 0;
	spin_unlock_irqrestore(&p_lock, flags);
	mutex_lock(&job_lock);
	mutex_unlock(&job_lock);
}

int capture_init(void)
{
	worker = kthread_run(capture_thread, NULL, "vp_capture");
	return IS_ERR(worker) ? PTR_ERR(worker) : 0;
}

void capture_exit(void)
{
	if (!IS_ERR_OR_NULL(worker))
		kthread_stop(worker);
	worker = NULL;
}
