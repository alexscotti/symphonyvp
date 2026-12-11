// SPDX-License-Identifier: GPL-2.0-or-later
/*
 * dvmeta.c - the metadata inside a standard ("TV-led") Dolby Vision input
 * (part of tonemap.ko; the format is in dvmeta_math.h).
 *
 * With dv_meta set (the capture's starter sets it for an input the receiver
 * calls Dolby Vision, not low latency), each captured frame is marked to be
 * shown as what it is (dvmeta_mark) and its top lines are read from vdin's
 * buffer by a kernel thread and the metadata packets checked. That answers:
 * does the picture arrive whole? A source that damages it (dvmeta_math.h)
 * gives no packet with a right CRC, and the starter then has the source start
 * its output again. The payload of the last good frame is kept: the starter
 * takes the picture's two matrices from it. Each good frame's level 1 (the
 * shot's min, max and average) is kept by frame for the records sent to the
 * daemon, and the frame is measured for the look-ahead (capture.c's
 * capture_dv), in this thread, so the measurement carries the frame's own
 * figures.
 *
 * Where the frame is: for this input vdin hands on a plain frame, one plane,
 * not compressed, holding the picture as it arrived, three bytes a pixel
 * (measured on the Cube 2026-12-10: 3840x2160, 11520 bytes a line, whole
 * 8-byte words; other sizes have not been seen, and a frame whose lines are
 * not whole words, or that is described another way, is left alone). vdin
 * offers these frames as "dv_vdin", not "vdin0": the capture's starter puts
 * the hold in that path too (vfm "dvhdmiin").
 *
 *   /sys/module/tonemap/parameters/dv_meta          1: read; 0 (default): off
 *   /sys/module/tonemap/parameters/dv_meta_state    "ok N bad M run R size S last E WxH other O m P"
 *       frames with whole metadata, without, the frames without in a row now,
 *       the last payload's size, the last failure (dvmeta_math.h's DVM_E_),
 *       the frame size, frames not read because they were described another
 *       way, where M was last found (dvmeta_math.h's DVM_M_)
 *   /sys/module/tonemap/parameters/dv_meta_payload  the last good payload, hex
 */
#include <linux/dma-direction.h>
#include <linux/kernel.h>
#include <linux/kthread.h>
#include <linux/mm.h>
#include <linux/module.h>
#include <linux/moduleparam.h>
#include <linux/sched.h>
#include <linux/slab.h>
#include <linux/spinlock.h>
#include <linux/string.h>
#include <linux/wait.h>
#include <linux/amlogic/media/vfm/vframe.h>
#include <linux/amlogic/media/codec_mm/codec_mm.h>

#include "hold.h"
#include "dvmeta_math.h"

static uint dv_meta;
module_param(dv_meta, uint, 0644);
MODULE_PARM_DESC(dv_meta, "read the metadata of a standard Dolby Vision input: 1 on, 0 off (default)");
#ifndef VIDTYPE_EXT_VP_TUNNEL
#define VIDTYPE_EXT_VP_TUNNEL 0x8000	/* kernel patch 0013 */
#endif
static char dv_meta_state[96] = "idle";
module_param_string(dv_meta_state, dv_meta_state, sizeof(dv_meta_state), 0444);
static char dv_meta_payload[2 * DVM_MAX_PAYLOAD + 1] = "";
module_param_string(dv_meta_payload, dv_meta_payload, sizeof(dv_meta_payload), 0444);

#define DV_PENDING 8
static struct dv_pend {
	unsigned long phys;
	u32 stride, w, h, seq;
} pending[DV_PENDING];			/* captured frames not read yet, oldest first */
static unsigned int p_head, p_count;
#define DV_L1_RING 64
static struct {
	u32 seq, v[3];
	u32 bars[4];			/* level 5: left right top bottom */
	bool has_bars;
} l1_of[DV_L1_RING];			/* each read frame's levels 1 and 5, by its capture count */
static DEFINE_SPINLOCK(m_lock);
static DECLARE_WAIT_QUEUE_HEAD(m_wait);
static struct task_struct *worker;
static unsigned long n_ok, n_bad, n_run, n_other;	/* n_other: frames described another way */
static u8 *pkts, *payload;
static u32 l1[3];			/* the last good frame's level 1 (min, max, average); 0: none */
static u32 m_pos = DVM_M_RGB;		/* where the last good frame had M (the thread's) */

/* hold.c, interrupt context: a captured frame. */
void dvmeta_frame(struct vframe_s *vf, u32 seq)
{
	const struct canvas_config_s *c = &vf->canvas0_config[0];
	unsigned long flags;

	if (!READ_ONCE(dv_meta))
		return;
	if ((vf->type & VIDTYPE_COMPRESS) || vf->plane_num != 1 || !c->phy_addr || c->block_mode ||
	    !vf->width || !vf->height || c->width < vf->width * 3 || c->height < vf->height) {
		n_other++;
		return;
	}
	spin_lock_irqsave(&m_lock, flags);
	if (p_count < DV_PENDING) {
		struct dv_pend *p = &pending[(p_head + p_count) % DV_PENDING];

		p->phys = c->phy_addr;
		p->stride = c->width;
		p->w = vf->width;
		p->h = vf->height;
		p->seq = seq;
		p_count++;
	} else {
		n_other++;		/* the thread is behind: this frame goes unread */
	}
	spin_unlock_irqrestore(&m_lock, flags);
	wake_up(&m_wait);
}

/* capture.c: a frame this file reads and measures (dvmeta_frame's test). */
bool dvmeta_takes(struct vframe_s *vf)
{
	const struct canvas_config_s *c = &vf->canvas0_config[0];

	return READ_ONCE(dv_meta) && !(vf->type & VIDTYPE_COMPRESS) && vf->plane_num == 1 &&
	       c->phy_addr && !c->block_mode && vf->width && vf->height &&
	       c->width >= vf->width * 3 && c->height >= vf->height;
}

/* hold.c, as a frame is taken from vdin (interrupt context): shown as what it
 * is. The frame is marked as the 12-bit tunnel's (kernel patch 0013: a Dolby
 * core unpacks it to 12 bits) and labelled PQ / BT.2020 as the kernel's
 * vp_lldv labels a low-latency input, so the HDR10 path takes it. Its samples
 * are I, P and T: the HDR block's matrices for that are the starter's to set
 * (kernel patch 0015, vp_ipt). */
void dvmeta_mark(struct vframe_s *vf)
{
	if (!READ_ONCE(dv_meta) || (vf->type & VIDTYPE_COMPRESS))
		return;
	vf->type_ext |= VIDTYPE_EXT_VP_TUNNEL;
	vf->prop.master_display_colour.present_flag = false;
	vf->signal_type |= (1 << 29);
	vf->signal_type &= ~(1 << 25);
	vf->signal_type = (9 << 16) | (vf->signal_type & ~0xFF0000);
	vf->signal_type = (16 << 8) | (vf->signal_type & ~0xFF00);
	vf->signal_type = (9 << 0) | (vf->signal_type & ~0xFF);
}

/* The hold was emptied (a new signal): the counts start again. */
void dvmeta_reset(void)
{
	unsigned long flags;

	n_ok = n_bad = n_run = n_other = 0;
	spin_lock_irqsave(&m_lock, flags);
	p_head = p_count = 0;
	memset(l1_of, 0, sizeof(l1_of));
	l1[0] = l1[1] = l1[2] = 0;
	spin_unlock_irqrestore(&m_lock, flags);
	scnprintf(dv_meta_state, sizeof(dv_meta_state), "idle");
}

static void read_frame(unsigned long phys, u32 stride, u32 w, u32 h, u32 seq)
{
	u32 lines = dvm_lines(w, DVM_MAX_PKTS), n;
	u8 *base;
	int r;

	if ((stride & 7) || !lines || lines > h || !pfn_valid(PHYS_PFN(phys)))
		return;
	base = page_address(pfn_to_page(PHYS_PFN(phys)));
	if (!base)
		return;
	/* what vdin wrote, not what an earlier read of this buffer left in the cache */
	codec_mm_dma_flush(base, stride * lines, DMA_FROM_DEVICE);
	/* where M was last found first, then the other place (dvmeta_math.h) */
	n = dvm_extract(base, stride, w, lines, m_pos, pkts, DVM_MAX_PKTS);
	r = dvm_assemble(pkts, n, payload, DVM_MAX_PAYLOAD);
	if (r < 0) {
		u32 other = m_pos == DVM_M_RGB ? DVM_M_YCC : DVM_M_RGB;
		int r2;

		n = dvm_extract(base, stride, w, lines, other, pkts, DVM_MAX_PKTS);
		r2 = dvm_assemble(pkts, n, payload, DVM_MAX_PAYLOAD);
		if (r2 > 0) {
			r = r2;
			m_pos = other;
		}
	}
	/* still the same frame? (shown and given back, vdin may be writing the next into it) */
	if (!hold_is_queued(seq) && r < 0)
		return;
	if (r > 0) {
		n_ok++;
		n_run = 0;
		bin2hex(dv_meta_payload, payload, r);
		dv_meta_payload[2 * r] = 0;
		{
			u32 v[3] = { 0, 0, 0 }, v5[4] = { 0, 0, 0, 0 };
			s32 ma[9], mg[9];
			unsigned long flags;
			bool has5 = dvm_level(payload, r, 5, v5, 4) == 4;

			if (dvm_level(payload, r, 1, v, 3) != 3)
				v[0] = v[1] = v[2] = 0;
			spin_lock_irqsave(&m_lock, flags);
			l1[0] = v[0];
			l1[1] = v[1];
			l1[2] = v[2];
			l1_of[seq % DV_L1_RING].seq = seq;
			memcpy(l1_of[seq % DV_L1_RING].v, v, sizeof(v));
			memcpy(l1_of[seq % DV_L1_RING].bars, v5, sizeof(v5));
			l1_of[seq % DV_L1_RING].has_bars = has5;
			spin_unlock_irqrestore(&m_lock, flags);
			/* the look-ahead's measurement of this frame, with its own figures */
			if (dvm_matrices(payload, r, ma, mg) == 0)
				capture_dv(phys, stride, w, h, seq, ma, mg, v);
		}
	} else {
		n_bad++;
		n_run++;
	}
	scnprintf(dv_meta_state, sizeof(dv_meta_state), "ok %lu bad %lu run %lu size %d last %d %ux%u other %lu m %u",
		  n_ok, n_bad, n_run, r > 0 ? r : 0, r > 0 ? 0 : r, w, h, n_other, m_pos);
}

static int dvmeta_thread(void *arg)
{
	while (!kthread_should_stop()) {
		unsigned long flags, phys = 0;
		u32 stride = 0, w = 0, h = 0, seq = 0;
		bool have;

		wait_event_interruptible(m_wait, p_count || kthread_should_stop());
		spin_lock_irqsave(&m_lock, flags);
		have = p_count > 0;
		if (have) {
			struct dv_pend *p = &pending[p_head];

			phys = p->phys; stride = p->stride; w = p->w; h = p->h; seq = p->seq;
			p_head = (p_head + 1) % DV_PENDING;
			p_count--;
		}
		spin_unlock_irqrestore(&m_lock, flags);
		if (have)
			read_frame(phys, stride, w, h, seq);
	}
	return 0;
}

/* tonemap_main.c: the picture's own figures for the shot (level 1) into three
 * u32 (dv_min, dv_max, dv_avg of struct vp_tm_frame); 0 while there is no
 * such input or its metadata is not read whole. */
void dvmeta_l1(u32 *three)
{
	bool on = READ_ONCE(dv_meta) && !n_run;
	unsigned long flags;
	int i;

	spin_lock_irqsave(&m_lock, flags);
	for (i = 0; i < 3; i++)
		three[i] = on ? l1[i] : 0;
	spin_unlock_irqrestore(&m_lock, flags);
}

/* The same for captured frame `seq` (the frame being shown: with frames held,
 * the newest read is a later one, of another shot near a cut); the newest
 * when `seq` is not known (0, or read too long ago). */
void dvmeta_l1_of(u32 seq, u32 *three)
{
	bool on = READ_ONCE(dv_meta) && !n_run;
	unsigned long flags;
	int i;

	spin_lock_irqsave(&m_lock, flags);
	if (on && seq && l1_of[seq % DV_L1_RING].seq == seq)
		for (i = 0; i < 3; i++)
			three[i] = l1_of[seq % DV_L1_RING].v[i];
	else
		for (i = 0; i < 3; i++)
			three[i] = on ? l1[i] : 0;
	spin_unlock_irqrestore(&m_lock, flags);
}

bool dvmeta_active(void)
{
	return READ_ONCE(dv_meta) != 0;
}

/* tonemap_main.c (the vsync path): the bars the shown frame names. */
bool dvmeta_bars_of(u32 seq, u32 *four)
{
	unsigned long flags;
	bool have = false;

	if (!READ_ONCE(dv_meta) || !seq)
		return false;
	spin_lock_irqsave(&m_lock, flags);
	if (l1_of[seq % DV_L1_RING].seq == seq && l1_of[seq % DV_L1_RING].has_bars) {
		memcpy(four, l1_of[seq % DV_L1_RING].bars, 4 * sizeof(u32));
		have = true;
	}
	spin_unlock_irqrestore(&m_lock, flags);
	return have;
}

int dvmeta_init(void)
{
	pkts = kmalloc(DVM_MAX_PKTS * DVM_PKT, GFP_KERNEL);
	payload = kmalloc(DVM_MAX_PAYLOAD, GFP_KERNEL);
	if (!pkts || !payload) {
		kfree(pkts);
		kfree(payload);
		pkts = payload = NULL;
		return -ENOMEM;
	}
	worker = kthread_run(dvmeta_thread, NULL, "vp_dvmeta");
	if (IS_ERR(worker)) {
		int e = PTR_ERR(worker);

		worker = NULL;
		kfree(pkts);
		kfree(payload);
		pkts = payload = NULL;
		return e;
	}
	return 0;
}

void dvmeta_exit(void)
{
	if (worker)
		kthread_stop(worker);
	worker = NULL;
	kfree(pkts);
	kfree(payload);
	pkts = payload = NULL;
}
