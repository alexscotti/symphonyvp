// SPDX-License-Identifier: GPL-2.0-or-later
/*
 * gs.c - the GPU scaler's kernel side (part of tonemap.ko).
 *
 * The video layer's scaler has four lines to resize a picture's height with.
 * With `gs` set, a frame about to be enlarged in height is first given to a
 * daemon (vpscale, on the GPU) while it waits in the look-ahead hold: the
 * daemon makes the picture's shown lines at the output's height, eight lines
 * a tap, into a buffer of its own, and the hold hands the video layer that
 * picture in the frame's place, with a placement that shows it line for
 * line. The width is left to the video layer's scaler (eight taps), and the
 * out frame is stored as the capture stores a frame (10-bit 4:2:2), so the
 * video layer reads it as it reads any captured frame.
 *
 * Nothing waits for the GPU: a frame whose picture is not ready when the
 * video layer asks for it, or whose placement changed meanwhile, goes out as
 * captured, resized by the video layer as without this. After such a frame no
 * work is given out for a while (gs_math.h, gs_next_pause), and a frame the
 * GPU has not the time for at its rate is not given out at all (gs_fits).
 *
 * Not taken: frames stored compressed, the 12-bit tunnel's, standard Dolby
 * Vision, 3D, interlaced, a stretch that is not linear, a picture not made
 * taller, and anything with fewer than GS_AHEAD frames held.
 *
 *   /dev/symphonyvp_gs                       the daemon's (tonemap_uapi.h)
 *   /sys/module/tonemap/parameters/gs        1: on
 *   /sys/module/tonemap/parameters/gs_state  counts, and why the last frame was not taken
 */
#include <linux/kernel.h>
#include <linux/module.h>
#include <linux/moduleparam.h>
#include <linux/spinlock.h>
#include <linux/slab.h>
#include <linux/fs.h>
#include <linux/file.h>
#include <linux/poll.h>
#include <linux/wait.h>
#include <linux/uaccess.h>
#include <linux/miscdevice.h>
#include <linux/dma-buf.h>
#include <linux/dma-mapping.h>
#include <linux/scatterlist.h>
#include <linux/jiffies.h>
#include <linux/workqueue.h>
#include <linux/amlogic/media/vfm/vframe.h>
#include <linux/amlogic/media/vout/vinfo.h>
#include <linux/amlogic/media/vout/vout_notify.h>

#include "hold.h"
#include "gs_math.h"
#include "tonemap_uapi.h"

MODULE_IMPORT_NS(DMA_BUF);

#define GS_SRCS 64
#define GS_JOBS 16
#define VP_PLACE_PROVIDER 0x5650	/* kernel patch 0023 */
void vp_place_set(u32 tag, const int *crop, const int *win, u32 wide);

static uint gs;
module_param(gs, uint, 0644);
MODULE_PARM_DESC(gs, "1: frames made taller are resized by the scaling daemon (GPU)");

enum { OUT_NONE, OUT_FREE, OUT_BUSY, OUT_LATE, OUT_READY, OUT_SHOWN };

static struct gs_out {
	int state;
	struct dma_buf *buf;
	struct dma_buf_attachment *att;
	struct sg_table *sgt;
	phys_addr_t phys;
	size_t bytes;
	u32 seq, gen;
	struct gs_plan plan;
	u32 tag;
	bool orphan;			/* shown, and its buffer is to be let go when it comes back */
	struct vframe_s vf;		/* what the video layer is handed */
	struct vframe_s *orig;		/* the captured frame it stands for */
} outs[VP_GS_OUTS];

static struct { phys_addr_t phys; size_t bytes; } srcs[GS_SRCS];
static unsigned int n_srcs;

static struct vp_gs_job jobs[GS_JOBS];
static unsigned int j_head, j_count;
static DEFINE_SPINLOCK(gs_lock);
static DECLARE_WAIT_QUEUE_HEAD(gs_wait);
static struct file *client;
static u32 gen = 1;
static u32 sched_seq;			/* the newest frame considered */
static bool have_sched;
static u32 pick_seq;			/* the frame decided last (hold_peek, then hold_get) */
static struct gs_out *pick_out;
static bool have_pick;
static unsigned long pause_until;
static u32 pause_ms;
static unsigned long need_at;
static struct device *gs_dev;

/* the placements the out frames name: slots the aspect placements leave free
 * (aspect.h uses 0-12 and 16-28 of the kernel's 32) */
static const u8 place_slots[] = { 13, 14, 15, 29, 30, 31 };
static struct { int crop[4], win[4]; u32 mode, tag; } places[ARRAY_SIZE(place_slots)];
static unsigned int place_next;
static u32 place_gen;

static unsigned long n_jobs, n_done, n_shown, n_late, n_moved, n_full, n_us;
static char why[40] = "off";
static bool gs_shown;			/* the frame the video layer took last was an out frame */
static int gs_shown_crop[4];
static s32 gs_shown_y0;			/* ... and how its lines lie on the captured frame's (the plan's) */
static u32 gs_shown_step, gs_shown_out_h, gs_shown_src_h;

static int gs_state_get(char *buf, const struct kernel_param *kp)
{
	return scnprintf(buf, PAGE_SIZE,
			 "client %d jobs %lu done %lu shown %lu late %lu moved %lu full %lu mean_us %lu last: %s\n",
			 READ_ONCE(client) ? 1 : 0, n_jobs, n_done, n_shown, n_late, n_moved, n_full,
			 n_done ? n_us / n_done : 0, why);
}

static const struct kernel_param_ops gs_state_ops = { .get = gs_state_get };
module_param_cb(gs_state, &gs_state_ops, NULL, 0444);

static void say(const char *s)
{
	strscpy(why, s, sizeof(why));
}

/* ---- the captured frames' memory as dma-bufs ---- */

struct gs_srcbuf { phys_addr_t phys; size_t bytes; };

static struct sg_table *src_map(struct dma_buf_attachment *a, enum dma_data_direction dir)
{
	struct gs_srcbuf *b = a->dmabuf->priv;
	struct sg_table *sgt = kzalloc(sizeof(*sgt), GFP_KERNEL);
	int ret;

	if (!sgt)
		return ERR_PTR(-ENOMEM);
	ret = sg_alloc_table(sgt, 1, GFP_KERNEL);
	if (ret) {
		kfree(sgt);
		return ERR_PTR(ret);
	}
	sg_set_page(sgt->sgl, pfn_to_page(PHYS_PFN(b->phys)), b->bytes, 0);
	/* written by the capture hardware, read by the GPU: no CPU copy to sync */
	ret = dma_map_sgtable(a->dev, sgt, dir, DMA_ATTR_SKIP_CPU_SYNC);
	if (ret) {
		sg_free_table(sgt);
		kfree(sgt);
		return ERR_PTR(ret);
	}
	return sgt;
}

static void src_unmap(struct dma_buf_attachment *a, struct sg_table *sgt, enum dma_data_direction dir)
{
	dma_unmap_sgtable(a->dev, sgt, dir, DMA_ATTR_SKIP_CPU_SYNC);
	sg_free_table(sgt);
	kfree(sgt);
}

static void src_release(struct dma_buf *d)
{
	kfree(d->priv);
}

static int src_mmap(struct dma_buf *d, struct vm_area_struct *vma)
{
	struct gs_srcbuf *b = d->priv;
	unsigned long len = vma->vm_end - vma->vm_start;

	if (vma->vm_pgoff || len > b->bytes || (vma->vm_flags & VM_WRITE))
		return -EINVAL;
	vma->vm_page_prot = pgprot_writecombine(vma->vm_page_prot);
	return remap_pfn_range(vma, vma->vm_start, PHYS_PFN(b->phys), len, vma->vm_page_prot);
}

static const struct dma_buf_ops src_ops = {
	.map_dma_buf = src_map,
	.unmap_dma_buf = src_unmap,
	.release = src_release,
	.mmap = src_mmap,
};

static long src_fd(u32 id)
{
	DEFINE_DMA_BUF_EXPORT_INFO(exp);
	struct gs_srcbuf *b;
	struct dma_buf *d;
	unsigned long flags;
	int fd;

	b = kzalloc(sizeof(*b), GFP_KERNEL);
	if (!b)
		return -ENOMEM;
	spin_lock_irqsave(&gs_lock, flags);
	if (id < n_srcs) {
		b->phys = srcs[id].phys;
		b->bytes = srcs[id].bytes;
	}
	spin_unlock_irqrestore(&gs_lock, flags);
	if (!b->bytes || !pfn_valid(PHYS_PFN(b->phys))) {
		kfree(b);
		return -ENOENT;
	}
	exp.ops = &src_ops;
	exp.size = b->bytes;
	exp.flags = O_RDONLY | O_CLOEXEC;
	exp.priv = b;
	d = dma_buf_export(&exp);
	if (IS_ERR(d)) {
		kfree(b);
		return PTR_ERR(d);
	}
	fd = dma_buf_fd(d, O_RDONLY | O_CLOEXEC);
	if (fd < 0)
		dma_buf_put(d);
	return fd;
}

/* The source buffer of this address, long enough for `bytes`. gs_lock held. */
static int src_id_locked(phys_addr_t phys, size_t bytes)
{
	unsigned int i;

	for (i = 0; i < n_srcs; i++)
		if (srcs[i].phys == phys) {
			if (srcs[i].bytes < bytes)
				return -1;	/* the same memory, a larger picture: after the next reset */
			return i;
		}
	if (n_srcs >= GS_SRCS)
		return -1;
	srcs[n_srcs].phys = phys;
	srcs[n_srcs].bytes = bytes;
	return n_srcs++;
}

/* ---- the out buffers ---- */

static void out_release(struct dma_buf *buf, struct dma_buf_attachment *att, struct sg_table *sgt)
{
	if (!buf)
		return;
	if (sgt)
		dma_buf_unmap_attachment(att, sgt, DMA_BIDIRECTIONAL);
	if (att)
		dma_buf_detach(buf, att);
	dma_buf_put(buf);
}

static long out_set(const struct vp_gs_out *u)
{
	struct dma_buf *buf = NULL, *old_buf;
	struct dma_buf_attachment *att = NULL, *old_att;
	struct sg_table *sgt = NULL, *old_sgt;
	struct gs_out *o;
	unsigned long flags;
	phys_addr_t phys = 0;
	size_t bytes = 0;

	if (u->idx >= VP_GS_OUTS)
		return -EINVAL;
	if (u->fd >= 0) {
		buf = dma_buf_get(u->fd);
		if (IS_ERR(buf))
			return PTR_ERR(buf);
		att = dma_buf_attach(buf, gs_dev);
		if (IS_ERR(att)) {
			dma_buf_put(buf);
			return PTR_ERR(att);
		}
		sgt = dma_buf_map_attachment(att, DMA_BIDIRECTIONAL);
		if (IS_ERR(sgt)) {
			dma_buf_detach(buf, att);
			dma_buf_put(buf);
			return PTR_ERR(sgt);
		}
		/* the video layer reads a frame from one address on */
		if (sgt->orig_nents != 1 || sgt->sgl->length < buf->size) {
			out_release(buf, att, sgt);
			return -EXDEV;
		}
		phys = sg_phys(sgt->sgl);
		bytes = buf->size;
	}
	o = &outs[u->idx];
	spin_lock_irqsave(&gs_lock, flags);
	if (o->state != OUT_NONE && o->state != OUT_FREE) {
		spin_unlock_irqrestore(&gs_lock, flags);
		out_release(buf, att, sgt);
		return -EBUSY;
	}
	old_buf = o->buf;
	old_att = o->att;
	old_sgt = o->sgt;
	o->buf = buf;
	o->att = att;
	o->sgt = sgt;
	o->phys = phys;
	o->bytes = bytes;
	o->state = buf ? OUT_FREE : OUT_NONE;
	spin_unlock_irqrestore(&gs_lock, flags);
	out_release(old_buf, old_att, old_sgt);
	return 0;
}

/* ---- work for the daemon ---- */

static void job_push_locked(const struct vp_gs_job *j)
{
	if (j_count >= GS_JOBS) {
		n_full++;
		return;
	}
	jobs[(j_head + j_count) % GS_JOBS] = *j;
	j_count++;
	wake_up(&gs_wait);
}

static u32 place_tag_locked(const int *crop, const int *win, u32 mode)
{
	unsigned int i;

	for (i = 0; i < ARRAY_SIZE(places); i++)
		if (places[i].tag && places[i].mode == mode && !memcmp(places[i].crop, crop, sizeof(places[i].crop)) &&
		    !memcmp(places[i].win, win, sizeof(places[i].win)))
			return places[i].tag;
	i = place_next;
	place_next = (place_next + 1) % ARRAY_SIZE(places);
	memcpy(places[i].crop, crop, sizeof(places[i].crop));
	memcpy(places[i].win, win, sizeof(places[i].win));
	places[i].mode = mode;
	places[i].tag = (++place_gen << 8) | place_slots[i];
	vp_place_set(places[i].tag, crop, win, mode);
	return places[i].tag;
}

/* May this frame's picture be made by the daemon? Its plan, if so. */
static bool gs_plan_for(struct vframe_s *vf, u32 seq, struct gs_plan *pl)
{
	const struct canvas_config_s *c = &vf->canvas0_config[0];
	const struct vinfo_s *vi = get_current_vinfo();
	int crop[4], win[4];
	u32 mode;

	if (vf->type & (VIDTYPE_COMPRESS | VIDTYPE_INTERLACE | VIDTYPE_MVC | VIDTYPE_SCATTER)) {
		say("stored compressed, interlaced or 3D");
		return false;
	}
	if ((vf->type_ext & VIDTYPE_EXT_VP_TUNNEL) || dvmeta_takes(vf)) {
		say("the 12-bit tunnel or Dolby Vision");
		return false;
	}
	if (!(vf->type & VIDTYPE_VIU_422) || (vf->bitdepth & BITDEPTH_YMASK) != BITDEPTH_Y10 ||
	    !(vf->bitdepth & FULL_PACK_422_MODE) || vf->plane_num != 1 || !c->phy_addr || c->block_mode ||
	    c->width < vf->width * 5 / 2 || (c->width & 3)) {
		say("not stored as 10-bit 4:2:2");
		return false;
	}
	if (!vi || !vi->width || !vi->height || !tm_place_for(seq, crop, win, &mode)) {
		say("no placement");
		return false;
	}
	if (!gs_plan(vf->width, vf->height, c->width, crop, win, mode, vi->width, vi->height, pl)) {
		say("not made taller");
		return false;
	}
	return true;
}

/* hold.c, hold_lock held: frame `seq` will be shown within GS_AHEAD frames. */
void gs_frame_ahead(struct vframe_s *vf, u32 seq)
{
	const struct canvas_config_s *c = &vf->canvas0_config[0];
	struct vp_gs_job j = { .version = VP_GS_VERSION };
	struct gs_plan pl;
	struct gs_out *o = NULL;
	unsigned long flags;
	unsigned int i;
	size_t need;
	int id;

	if (!READ_ONCE(gs)) {
		say("off");
		return;
	}
	spin_lock_irqsave(&gs_lock, flags);
	if (have_sched && (s32)(seq - sched_seq) <= 0)
		goto out;			/* considered already */
	sched_seq = seq;
	have_sched = true;
	if (!client) {
		say("no daemon");
		goto out;
	}
	if (time_before(jiffies, pause_until)) {
		say("paused after a late frame");
		goto out;
	}
	if (hold_ahead() < GS_AHEAD + 1) {
		say("too few frames held");
		goto out;
	}
	if (!gs_plan_for(vf, seq, &pl))
		goto out;
	if (!gs_fits(vf->width, &pl, vf->duration)) {
		say("too many pixels a second for the GPU");
		goto out;
	}
	need = (size_t)pl.out_stride * pl.out_h;
	for (i = 0; i < VP_GS_OUTS; i++)
		if (outs[i].state == OUT_FREE && outs[i].bytes >= need) {
			o = &outs[i];
			break;
		}
	if (!o) {
		bool any = false;

		for (i = 0; i < VP_GS_OUTS; i++)
			any |= outs[i].state != OUT_NONE && outs[i].bytes >= need;
		if (any) {
			say("no out buffer free");
			n_full++;
		} else if (time_after(jiffies, need_at + HZ / 2)) {
			need_at = jiffies;
			j.kind = VP_GS_NEED;
			j.gen = gen;
			j.out_bytes = need;
			job_push_locked(&j);
			say("out buffers asked for");
		}
		goto out;
	}
	id = src_id_locked(c->phy_addr & PAGE_MASK,
			   PAGE_ALIGN((c->phy_addr & ~PAGE_MASK) + (size_t)c->width * vf->height));
	if (id < 0) {
		say("no source buffer slot");
		goto out;
	}
	j.kind = VP_GS_JOB;
	j.gen = gen;
	j.seq = seq;
	j.src_id = id;
	j.src_off = c->phy_addr & ~PAGE_MASK;
	j.src_w = vf->width;
	j.src_h = vf->height;
	j.src_stride = c->width;
	j.src_type = vf->type;
	j.src_bits = vf->bitdepth;
	j.y0 = pl.y0;
	j.step = pl.step;
	j.out_idx = o - outs;
	j.out_w = pl.out_w;
	j.out_h = pl.out_h;
	j.out_stride = pl.out_stride;
	j.out_bytes = need;
	if (j_count >= GS_JOBS) {
		n_full++;
		say("the daemon is not reading");
		goto out;
	}
	o->state = OUT_BUSY;
	o->seq = seq;
	o->gen = gen;
	o->plan = pl;
	o->orphan = false;
	job_push_locked(&j);
	n_jobs++;
	say("given out");
out:
	spin_unlock_irqrestore(&gs_lock, flags);
}

/* The out frame: the captured frame with its picture in the out buffer, the
 * shown lines only, stored the same way (10-bit 4:2:2, full pack). */
static void out_frame(struct gs_out *o, struct vframe_s *vf)
{
	struct vframe_s *s = &o->vf;
	struct canvas_config_s *c = &s->canvas0_config[0];

	*s = *vf;
	s->height = s->compHeight = o->plan.out_h;
	s->canvas0Addr = s->canvas1Addr = (u32)-1;
	c->phy_addr = o->phys;
	c->width = o->plan.out_stride;
	c->height = o->plan.out_h;
	memset(&s->pic_mode, 0, sizeof(s->pic_mode));
	s->pic_mode.provider = (enum pic_mode_provider_e)VP_PLACE_PROVIDER;
	s->pic_mode.custom_ar = o->tag;
	s->pic_mode.screen_mode = 0xff;
	o->orig = vf;
}

/* hold.c, hold_lock held: the video layer is offered (final false) or takes
 * (final true) captured frame `seq`. The frame to hand it: the out frame if
 * its picture is ready and still placed as planned, else `vf` itself. What
 * was offered is what is taken. */
struct vframe_s *gs_pick(struct vframe_s *vf, u32 seq, bool final)
{
	struct gs_out *o = NULL;
	struct gs_plan now;
	unsigned long flags;
	unsigned int i;

	spin_lock_irqsave(&gs_lock, flags);
	if (have_pick && pick_seq == seq) {
		o = pick_out;
		goto decided;
	}
	for (i = 0; i < VP_GS_OUTS; i++) {
		struct gs_out *x = &outs[i];

		if (x->state != OUT_BUSY && x->state != OUT_READY)
			continue;
		if (x->gen == gen && x->seq == seq) {
			o = x;
			continue;
		}
		if (x->gen != gen || (s32)(x->seq - seq) < 0) {	/* a frame that was never shown */
			x->state = x->state == OUT_BUSY ? OUT_LATE : OUT_FREE;
		}
	}
	if (o && o->state == OUT_BUSY) {
		o->state = OUT_LATE;
		o = NULL;
		n_late++;
		pause_ms = gs_next_pause(pause_ms, time_after(jiffies, pause_until) ?
					 jiffies_to_msecs(jiffies - pause_until) : 0);
		pause_until = jiffies + msecs_to_jiffies(pause_ms);
		say("late");
	}
	if (o && (!READ_ONCE(gs) || !gs_plan_for(vf, seq, &now) || memcmp(&now, &o->plan, sizeof(now)))) {
		o->state = OUT_FREE;
		o = NULL;
		n_moved++;
		say("placed anew since it was given out");
	}
	if (o) {
		o->tag = place_tag_locked(o->plan.crop, o->plan.win, o->plan.mode);
		out_frame(o, vf);
	}
	pick_seq = seq;
	pick_out = o;
	have_pick = true;
decided:
	if (o && final) {
		/* hold_frame_out has set the captured frame's own placement by now */
		o->state = OUT_SHOWN;
		n_shown++;
		memcpy(gs_shown_crop, o->plan.crop, sizeof(gs_shown_crop));
		gs_shown_y0 = o->plan.y0;
		gs_shown_step = o->plan.step;
		gs_shown_out_h = o->plan.out_h;
		gs_shown_src_h = vf->height;
	}
	if (final) {
		WRITE_ONCE(gs_shown, o != NULL);
		have_pick = false;
	}
	spin_unlock_irqrestore(&gs_lock, flags);
	return o ? &o->vf : vf;
}

/* Out buffers whose daemon is gone, come back from the video layer: let go
 * in process context (a dma-buf's release may sleep). */
static struct { struct dma_buf *buf; struct dma_buf_attachment *att; struct sg_table *sgt; } dead[VP_GS_OUTS];

static void dead_work_fn(struct work_struct *w)
{
	unsigned long flags;
	unsigned int i;

	for (i = 0; i < VP_GS_OUTS; i++) {
		struct dma_buf *buf;
		struct dma_buf_attachment *att;
		struct sg_table *sgt;

		spin_lock_irqsave(&gs_lock, flags);
		buf = dead[i].buf;
		att = dead[i].att;
		sgt = dead[i].sgt;
		dead[i].buf = NULL;
		spin_unlock_irqrestore(&gs_lock, flags);
		out_release(buf, att, sgt);
	}
}
static DECLARE_WORK(dead_work, dead_work_fn);

/* hold.c: the video layer gives a frame back. The captured frame to return
 * to the capture: the one an out frame stood for, or `vf` itself. */
struct vframe_s *gs_put(struct vframe_s *vf)
{
	struct vframe_s *orig = vf;
	unsigned long flags;
	unsigned int i;
	bool work = false;

	spin_lock_irqsave(&gs_lock, flags);
	for (i = 0; i < VP_GS_OUTS; i++) {
		struct gs_out *o = &outs[i];

		if (vf != &o->vf)
			continue;
		orig = o->orig;
		if (o->state == OUT_SHOWN) {
			o->state = OUT_FREE;
			if (o->orphan) {
				dead[i].buf = o->buf;
				dead[i].att = o->att;
				dead[i].sgt = o->sgt;
				o->buf = NULL;
				o->att = NULL;
				o->sgt = NULL;
				o->bytes = 0;
				o->state = OUT_NONE;
				o->orphan = false;
				work = true;
			}
		}
		break;
	}
	spin_unlock_irqrestore(&gs_lock, flags);
	if (work)
		schedule_work(&dead_work);
	return orig;
}

/* tonemap_main.c: was the frame the video layer took last an out frame? Its crop then. */
bool gs_shown_frame(int *crop)
{
	unsigned long flags;
	bool shown;

	spin_lock_irqsave(&gs_lock, flags);
	shown = gs_shown;
	if (shown && crop)
		memcpy(crop, gs_shown_crop, sizeof(gs_shown_crop));
	spin_unlock_irqrestore(&gs_lock, flags);
	return shown;
}

/* window.h: the frame shown is an out frame, `out_h` lines made from the
 * captured frame's `src_h`: out line j's centre lies on captured line
 * (y0 + j * step) / 65536. What is found on the shown frame (the picture's
 * bars) is in out lines; the captured frames are measured in their own. */
bool gs_shown_map(s32 *y0, u32 *step, u32 *out_h, u32 *src_h)
{
	unsigned long flags;
	bool shown;

	spin_lock_irqsave(&gs_lock, flags);
	shown = gs_shown;
	if (shown) {
		*y0 = gs_shown_y0;
		*step = gs_shown_step;
		*out_h = gs_shown_out_h;
		*src_h = gs_shown_src_h;
	}
	spin_unlock_irqrestore(&gs_lock, flags);
	return shown;
}

/* hold.c: the hold was emptied; `gone`: the capture stopped and frees its
 * frames (the video layer has let go of every frame it had; process context).
 * Then the out buffers are let go too, and the daemon told to close its
 * side: they come out of the memory the capture takes its own buffers from,
 * and a capture started with them still held got three buffers fewer
 * (seen 2026-12-24, back on the chip's scaler). They are asked for again
 * when the next frame needs them. */
void gs_reset(bool gone)
{
	struct vp_gs_job j = { .version = VP_GS_VERSION, .kind = VP_GS_RESET };
	struct dma_buf *buf[VP_GS_OUTS] = { NULL };
	struct dma_buf_attachment *att[VP_GS_OUTS];
	struct sg_table *sgt[VP_GS_OUTS];
	unsigned long flags;
	unsigned int i;

	spin_lock_irqsave(&gs_lock, flags);
	gen++;
	have_sched = have_pick = false;
	gs_shown = false;
	for (i = 0; i < VP_GS_OUTS; i++) {
		struct gs_out *o = &outs[i];

		if (o->state == OUT_NONE)
			continue;
		if (!gone) {
			if (o->state == OUT_BUSY)
				o->state = OUT_LATE;
			else if (o->state == OUT_READY)
				o->state = OUT_FREE;
			continue;
		}
		buf[i] = o->buf;
		att[i] = o->att;
		sgt[i] = o->sgt;
		o->buf = NULL;
		o->att = NULL;
		o->sgt = NULL;
		o->bytes = 0;
		o->orphan = false;
		o->state = OUT_NONE;
	}
	if (gone) {
		n_srcs = 0;
		j_head = j_count = 0;
		need_at = jiffies - HZ;
		j.gen = gen;
		if (client)
			job_push_locked(&j);
	}
	spin_unlock_irqrestore(&gs_lock, flags);
	for (i = 0; i < VP_GS_OUTS; i++)
		out_release(buf[i], att[i], sgt[i]);
}

/* ---- the device ---- */

static int gs_open(struct inode *inode, struct file *f)
{
	unsigned long flags;
	int ret = 0;

	spin_lock_irqsave(&gs_lock, flags);
	if (client)
		ret = -EBUSY;
	else
		client = f;
	j_head = j_count = 0;
	spin_unlock_irqrestore(&gs_lock, flags);
	return ret;
}

static int gs_release(struct inode *inode, struct file *f)
{
	struct dma_buf *buf[VP_GS_OUTS] = { NULL };
	struct dma_buf_attachment *att[VP_GS_OUTS];
	struct sg_table *sgt[VP_GS_OUTS];
	unsigned long flags;
	unsigned int i;

	spin_lock_irqsave(&gs_lock, flags);
	client = NULL;
	j_head = j_count = 0;
	for (i = 0; i < VP_GS_OUTS; i++) {
		struct gs_out *o = &outs[i];

		if (o->state == OUT_SHOWN) {	/* the video layer has it: let go when it comes back */
			o->orphan = true;
			continue;
		}
		buf[i] = o->buf;
		att[i] = o->att;
		sgt[i] = o->sgt;
		o->buf = NULL;
		o->att = NULL;
		o->sgt = NULL;
		o->bytes = 0;
		o->state = OUT_NONE;
	}
	spin_unlock_irqrestore(&gs_lock, flags);
	for (i = 0; i < VP_GS_OUTS; i++)
		out_release(buf[i], att[i], sgt[i]);
	return 0;
}

static ssize_t gs_read(struct file *f, char __user *ubuf, size_t len, loff_t *off)
{
	struct vp_gs_job j;
	unsigned long flags;
	int ret;

	if (len < sizeof(j))
		return -EINVAL;
	for (;;) {
		spin_lock_irqsave(&gs_lock, flags);
		if (j_count) {
			j = jobs[j_head];
			j_head = (j_head + 1) % GS_JOBS;
			j_count--;
			spin_unlock_irqrestore(&gs_lock, flags);
			break;
		}
		spin_unlock_irqrestore(&gs_lock, flags);
		if (f->f_flags & O_NONBLOCK)
			return -EAGAIN;
		ret = wait_event_interruptible(gs_wait, READ_ONCE(j_count) > 0);
		if (ret)
			return ret;
	}
	if (copy_to_user(ubuf, &j, sizeof(j)))
		return -EFAULT;
	return sizeof(j);
}

static __poll_t gs_poll(struct file *f, poll_table *wait)
{
	poll_wait(f, &gs_wait, wait);
	return READ_ONCE(j_count) ? EPOLLIN | EPOLLRDNORM : 0;
}

static long gs_ioctl(struct file *f, unsigned int cmd, unsigned long arg)
{
	void __user *p = (void __user *)arg;
	unsigned long flags;

	switch (cmd) {
	case VP_GS_IOC_SRC: {
		u32 id;

		if (copy_from_user(&id, p, sizeof(id)))
			return -EFAULT;
		return src_fd(id);
	}
	case VP_GS_IOC_OUT: {
		struct vp_gs_out u;

		if (copy_from_user(&u, p, sizeof(u)))
			return -EFAULT;
		return out_set(&u);
	}
	case VP_GS_IOC_DONE: {
		struct vp_gs_done d;
		struct gs_out *o;

		if (copy_from_user(&d, p, sizeof(d)))
			return -EFAULT;
		if (d.out_idx >= VP_GS_OUTS)
			return -EINVAL;
		o = &outs[d.out_idx];
		spin_lock_irqsave(&gs_lock, flags);
		if (o->state == OUT_LATE) {
			o->state = OUT_FREE;
		} else if (o->state == OUT_BUSY && o->seq == d.seq && o->gen == d.gen) {
			o->state = d.gen == gen ? OUT_READY : OUT_FREE;
			n_done++;
			n_us += d.us;
		}
		spin_unlock_irqrestore(&gs_lock, flags);
		return 0;
	}
	}
	return -ENOTTY;
}

static const struct file_operations gs_fops = {
	.owner = THIS_MODULE,
	.open = gs_open,
	.release = gs_release,
	.read = gs_read,
	.poll = gs_poll,
	.unlocked_ioctl = gs_ioctl,
	.compat_ioctl = gs_ioctl,
};

static struct miscdevice gs_misc = {
	.minor = MISC_DYNAMIC_MINOR,
	.name = "symphonyvp_gs",
	.fops = &gs_fops,
	.mode = 0600,
};

int gs_init(void)
{
	int ret = misc_register(&gs_misc);

	if (ret)
		return ret;
	gs_dev = gs_misc.this_device;
	/* an out buffer's exporter maps it for this device: it only gives its address */
	dma_coerce_mask_and_coherent(gs_dev, DMA_BIT_MASK(64));
	return 0;
}

void gs_exit(void)
{
	misc_deregister(&gs_misc);
	flush_work(&dead_work);
	dead_work_fn(NULL);
}
