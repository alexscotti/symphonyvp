/* SPDX-License-Identifier: GPL-2.0-or-later */
/* fbars.h - the input's black bars for a 12-bit tunnel input (4:2:2) and for
 * a compressed (4K) one, read from the stored frame. Included once by
 * tonemap_main.c after inbars.h, whose in_bars / in_state / in_cycles it
 * publishes into.
 *
 * The capture side's histogram counts a frame's first byte a pixel as luma;
 * a tunnel frame (kernel patch 0013) stores the receiver's bytes, chroma
 * first (capture.c), so the histogram sees chroma there. Its luma is the
 * second byte of each pixel, three bytes a pixel in 8-byte words stored last
 * byte first (tun_at). A frame stored whole (1080p and smaller) is read
 * directly; a compressed one (larger) through its copy at a third of the
 * width (capture.c's tun_copy_ok), the bars scaled back to the frame.
 *
 * One frame in FB_EVERY is handed to the thread "vp_bars" when it is idle
 * (interrupt context only records where the frame is). The frame may have
 * been given back to vdin and written again while it is read: a reading then
 * mixes two frames of the same picture, which the aspect report's smoothing
 * absorbs. */
#ifndef VP_FBARS_H
#define VP_FBARS_H

#include <linux/kthread.h>
#include <linux/mm.h>
#include <linux/mutex.h>
#include <linux/amlogic/media/codec_mm/codec_mm.h>
#include "capture_math.h"
#include "fbars_math.h"

#ifndef VIDTYPE_EXT_VP_TUNNEL
#define VIDTYPE_EXT_VP_TUNNEL 0x8000	/* kernel patch 0013 */
#endif
#define FB_EVERY	6		/* 4 readings a second at 24p */

enum fb_kind { FB_TUN, FB_DW, FB_P10 };
static struct fb_job {
	unsigned long phys;
	enum fb_kind kind;		/* the tunnel's 3 bytes a pixel, the 4:2:2 copy's 2, or
					 * a whole 10-bit 4:2:2 frame's 5 a pixel pair */
	u32 seq;			/* the captured frame's count (aspect.h) */
	u32 stride, w, h;		/* the stored picture read: bytes a line, pixels, lines */
	u32 fw, fh;			/* the frame */
	bool quiet;			/* a standard Dolby Vision frame: for aspect.h only */
} fb_job;
static bool fb_pending;
static DEFINE_SPINLOCK(fb_lock);
static DECLARE_WAIT_QUEUE_HEAD(fb_wait);
static DEFINE_MUTEX(fb_job_lock);	/* held while a frame is read (fbars_flush) */
static struct task_struct *fb_worker;
static unsigned int fb_count;
static unsigned long fb_done, fb_black, fb_skip;
static u64 fb_ns;

struct fb_ctx {
	const u8 *base;
	u32 stride;
	u32 y0, y1;			/* the 4:2:2 copy's luma lanes */
};

static unsigned int fb_luma(void *c, u32 x, u32 y)
{
	const struct fb_ctx *f = c;

	return f->base[(size_t)y * f->stride + tun_at(x * 3 + 1)];
}

static unsigned int fb_luma_dw(void *c, u32 x, u32 y)
{
	const struct fb_ctx *f = c;

	return f->base[(size_t)y * f->stride + (x & ~1u) * 2 + (x & 1 ? f->y1 : f->y0)];
}

/* A whole 10-bit 4:2:2 frame (1080p and smaller, not compressed;
 * capture_math.h's p10_px): luma's top 8 bits. Until 2026-12-20 this read
 * the pair's 40 bits the other way round and took Cb and Cr for luma (512
 * in a black bar: not black). */
static unsigned int fb_luma_p10(void *c, u32 x, u32 y)
{
	const struct fb_ctx *f = c;
	u32 l, cb, cr;

	p10_px(f->base + (size_t)y * f->stride, x, &l, &cb, &cr);
	return l >> 2;
}

/* A whole 10-bit 4:2:2 frame, read only for aspect ratio switching (the
 * histogram's search finds its bars otherwise). */
static bool fb_p10(const struct vframe_s *vf)
{
	const struct canvas_config_s *c = &vf->canvas0_config[0];

	return READ_ONCE(aspect_hold) && !(vf->type & VIDTYPE_COMPRESS) && (vf->type & VIDTYPE_VIU_422) &&
	       !(vf->type_ext & VIDTYPE_EXT_VP_TUNNEL) && p10_frame_ok(vf->bitdepth, vf->width, c->width);
}

/* Interrupt context: a tunnel or compressed frame, if it is to be read (every
 * frame while aspect ratio switching is on: aspect.h decides on each).
 * true: it is one (the histogram's search is not for it).
 *
 * `dv`: a standard (TV-led) Dolby Vision frame. It is stored the tunnel's
 * way, whole, and the byte read as luma there is its intensity (I of I, P,
 * T: capture.c's capture_dv reads the same byte for the tone mapper), black
 * in a bar as luma is. Read only for aspect ratio switching: in_bars and
 * in_state stay the tone mapper's ("dv", tonemap_main.c). */
static bool fbars_frame(struct vframe_s *vf, u32 seq, bool dv)
{
	const struct canvas_config_s *c = &vf->canvas0_config[0];
	struct fb_job j;
	unsigned long flags;

	bool tunnel = dv || ((vf->type_ext & VIDTYPE_EXT_VP_TUNNEL) && (vf->type & VIDTYPE_VIU_444));
	bool p10 = !tunnel && fb_p10(vf);

	if (!tunnel && !p10 && !(vf->type & VIDTYPE_COMPRESS))
		return false;
	if (++fb_count % (READ_ONCE(aspect_hold) ? 1 : FB_EVERY))
		return true;
	if (vf->plane_num != 1 || !c->phy_addr || c->block_mode || !vf->width || !vf->height ||
	    (vf->type & VIDTYPE_INTERLACE) || vf->height > vf->width) {
		fb_skip++;
		return true;
	}
	j.phys = c->phy_addr;
	j.stride = c->width;
	j.w = vf->width;
	j.h = vf->height;
	j.seq = seq;
	j.quiet = dv;
	j.kind = tunnel ? FB_TUN : p10 ? FB_P10 : FB_DW;
	if (j.kind == FB_P10) {				/* the whole frame */
		j.fw = vf->width;
		j.fh = vf->height;
	} else if (j.kind == FB_DW) {			/* the 4:2:2 copy */
		if (!(vf->type & VIDTYPE_VIU_422) || c->width < vf->width * 2) {
			fb_skip++;
			return true;
		}
		j.fw = vf->compWidth ? vf->compWidth : vf->width;
		j.fh = vf->compHeight ? vf->compHeight : vf->height;
	} else if (vf->type & VIDTYPE_COMPRESS) {	/* the copy at a third of the width */
		if (!tun_copy_ok(vf->compWidth, vf->width, c->width)) {
			fb_skip++;
			return true;
		}
		j.fw = vf->compWidth;
		j.fh = vf->compHeight ? vf->compHeight : vf->height;
	} else {
		if (c->width < vf->width * 3) {
			fb_skip++;
			return true;
		}
		j.fw = vf->width;
		j.fh = vf->height;
	}
	spin_lock_irqsave(&fb_lock, flags);
	if (!fb_pending) {
		fb_job = j;
		fb_pending = true;
	}
	spin_unlock_irqrestore(&fb_lock, flags);
	wake_up(&fb_wait);
	return true;
}

static void fb_measure(const struct fb_job *j)
{
	struct fb_ctx f;
	struct asp_reading rd = { 0 };
	u32 bars[4], ys = max_t(u32, 2, j->h / 135);	/* 8 at 1080 */
	u64 t0 = ktime_get_ns();
	u8 *base;

	if (!pfn_valid(PHYS_PFN(j->phys)) || !(base = page_address(pfn_to_page(PHYS_PFN(j->phys))))) {
		fb_skip++;
		return;
	}
	/* what vdin wrote, not what an earlier read left in the cache */
	codec_mm_dma_flush(base, (size_t)j->stride * j->h, DMA_FROM_DEVICE);
	f.base = base;
	f.stride = j->stride;
	capture_dw_luma(&f.y0, &f.y1);
	rd.known = true;
	rd.w = j->fw;
	rd.h = j->fh;
	if (!fb_bars(j->kind == FB_DW ? fb_luma_dw : j->kind == FB_P10 ? fb_luma_p10 : fb_luma, &f, j->w, j->h,
		     max_t(u32, 2, j->w / 480), ys, READ_ONCE(in_black_code), bars)) {
		fb_black++;
		if (!j->quiet)
			scnprintf(in_state, sizeof(in_state), "black %ux%u", j->fw, j->fh);
		rd.black = true;
		asp_feed(j->seq, &rd);
		return;
	}
	{
		u32 edge[4], k;

		fb_edges(j->kind == FB_DW ? fb_luma_dw : j->kind == FB_P10 ? fb_luma_p10 : fb_luma, &f, j->w, j->h,
			 max_t(u32, 2, j->w / 480), ys, READ_ONCE(in_black_code), bars, edge);
		for (k = 0; k < 4; k++)
			rd.edge[k] = edge[k];
	}
	if (j->fw != j->w || j->fh != j->h) {		/* the copy: back to the frame */
		bars[0] = bars[0] * j->fh / j->h;
		bars[1] = bars[1] * j->fh / j->h;
		bars[2] = bars[2] * j->fw / j->w;
		bars[3] = bars[3] * j->fw / j->w;
	}
	rd.t = bars[0];
	rd.b = bars[1];
	rd.l = bars[2];
	rd.r = bars[3];
	asp_feed(j->seq, &rd);
	if (!j->quiet) {
		scnprintf(in_bars, sizeof(in_bars), "%u %u %u %u %ux%u", bars[0], bars[1], bars[2], bars[3], j->fw, j->fh);
		scnprintf(in_state, sizeof(in_state), "found %ux%u", j->fw, j->fh);
		WRITE_ONCE(in_cycles, in_cycles + 1);
	}
	fb_done++;
	fb_ns += ktime_get_ns() - t0;
}

static int fb_thread(void *arg)
{
	while (!kthread_should_stop()) {
		struct fb_job j;
		unsigned long flags;
		bool have = false;

		wait_event_interruptible(fb_wait, fb_pending || kthread_should_stop());
		mutex_lock(&fb_job_lock);	/* before the frame is taken: fbars_flush */
		spin_lock_irqsave(&fb_lock, flags);
		if (fb_pending) {
			j = fb_job;
			have = true;
		}
		spin_unlock_irqrestore(&fb_lock, flags);
		if (have && (READ_ONCE(in_search) || READ_ONCE(aspect_hold)))
			fb_measure(&j);
		spin_lock_irqsave(&fb_lock, flags);
		fb_pending = false;
		spin_unlock_irqrestore(&fb_lock, flags);
		mutex_unlock(&fb_job_lock);
	}
	return 0;
}

/* Process context (may sleep): vdin is about to free its frames. The frame
 * waiting is not read and the one being read is waited for; see capture.c's
 * capture_flush. */
static void fbars_flush(void)
{
	unsigned long flags;

	spin_lock_irqsave(&fb_lock, flags);
	fb_pending = false;
	spin_unlock_irqrestore(&fb_lock, flags);
	mutex_lock(&fb_job_lock);
	mutex_unlock(&fb_job_lock);
}

static int fbars_init(void)
{
	fb_worker = kthread_run(fb_thread, NULL, "vp_bars");
	return IS_ERR(fb_worker) ? PTR_ERR(fb_worker) : 0;
}

static void fbars_exit(void)
{
	if (!IS_ERR_OR_NULL(fb_worker))
		kthread_stop(fb_worker);
	fb_worker = NULL;
}

#endif
