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
 * vdin reads the packets itself as the frame arrives (CRC checked) and keeps
 * the payload with the buffer; the hold asks for it as it takes each frame
 * (VFRAME_EVENT_RECEIVER_GET_AUX_DATA to "dv_vdin"). When the picture's own
 * bits give no payload, that one is used: the stored picture can arrive
 * without them while vdin read them whole (read_frame).
 *
 *   /sys/module/tonemap/parameters/dv_meta          1: read; 0 (default): off
 *   /sys/module/tonemap/parameters/dv_meta_state    "ok N bad M run R size S last E WxH other O m P hw H"
 *       frames with whole metadata, without, the frames without in a row now,
 *       the last payload's size, the last failure (dvmeta_math.h's DVM_E_),
 *       the frame size, frames not read because they were described another
 *       way, where M was last found (dvmeta_math.h's DVM_M_), and of the
 *       whole ones those whose payload is vdin's own reading (below)
 *   /sys/module/tonemap/parameters/dv_meta_payload  the last good payload, hex
 *   /sys/module/tonemap/parameters/dv_meta_grab     1: keep the next frame read
 *       without whole metadata, 2: the next with; 0 again once kept
 *   /proc/tonemap_dvtop  the kept frame's top lines as vdin stored them (the
 *       lines read, `stride` bytes each), for working out a source's layout
 */
#include <linux/dma-direction.h>
#include <linux/kernel.h>
#include <linux/kthread.h>
#include <linux/mm.h>
#include <linux/module.h>
#include <linux/moduleparam.h>
#include <linux/mutex.h>
#include <linux/proc_fs.h>
#include <linux/uaccess.h>
#include <linux/vmalloc.h>
#include <linux/sched.h>
#include <linux/slab.h>
#include <linux/spinlock.h>
#include <linux/string.h>
#include <linux/wait.h>
#include <linux/amlogic/media/vfm/vframe.h>
#include <linux/amlogic/media/vfm/vframe_provider.h>
#include <linux/amlogic/media/codec_mm/codec_mm.h>

#include "tonemap_uapi.h"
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

static uint dv_meta_grab;
module_param(dv_meta_grab, uint, 0644);
MODULE_PARM_DESC(dv_meta_grab, "keep the next frame's top lines for /proc/tonemap_dvtop: 1 one without whole metadata, 2 one with");
#define DV_GRAB_MAX (128 * 1024)
static u8 *grab;			/* the kept top lines */
static size_t grab_len;

/* vdin's provider for a Dolby Vision input, and the size its answer has when
 * no packet of the frame had a right CRC (vdin_ctl.c, vdin_dolby_buffer_update) */
#define VDIN_DV_PROVIDER "dv_vdin"
#define DVM_HW_BAD 4
#define DV_PENDING 8
static struct dv_pend {
	unsigned long phys;
	u32 stride, w, h, seq;
	int hw_size;			/* the receiver's own reading of it: payload bytes, 0 none */
	u8 hw[DVM_MAX_PAYLOAD];
} pending[DV_PENDING];			/* captured frames not read yet, oldest first */
static u8 *hw_now;			/* the thread's copy of the frame being read's hw */
static unsigned int p_head, p_count;
#define DV_L1_RING 64
static struct {
	u32 seq;
	u32 w, h;			/* the frame the metadata's bars are in */
	struct dvm_info d;
} l1_of[DV_L1_RING];			/* what each read frame's metadata says, by its capture count */
static struct dvm_info newest;		/* the last good frame's */
/* each read frame's payload itself, by its capture count (pass.c sends it on) */
#define DV_PAY_RING 64
struct dv_pay {
	u32 seq, size, w, h;
	u8 b[DVM_MAX_PAYLOAD];
};
static struct dv_pay *pay_of;
static u32 pay_newest;			/* the slot of the last good frame's, +1; 0 none */
static DEFINE_SPINLOCK(m_lock);
static DECLARE_WAIT_QUEUE_HEAD(m_wait);
static DEFINE_MUTEX(job_lock);		/* held while a frame is read (dvmeta_flush) */
static struct task_struct *worker;
static unsigned long n_ok, n_bad, n_run, n_other;	/* n_other: frames described another way */
static unsigned long n_hw;		/* of n_ok, frames whose payload is the receiver's reading */
static u8 *pkts, *payload;
static u32 m_pos = DVM_M_PARITY;	/* how the last good frame was read (the thread's) */
static const u32 m_ways[] = { DVM_M_PARITY, DVM_M_RGB, DVM_M_YCC, DVM_M_RGB | DVM_M_PLAIN, DVM_M_YCC | DVM_M_PLAIN };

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

		struct provider_aux_req_s req = { .vf = vf };

		p->phys = c->phy_addr;
		p->stride = c->width;
		p->w = vf->width;
		p->h = vf->height;
		p->seq = seq;
		/* The receiver's own reading of this frame's metadata (vdin reads
		 * the packets as they arrive, CRC checked, and keeps the payload
		 * by buffer until the buffer is written again): a payload, or 4
		 * bytes when no packet had a right CRC, or nothing. Taken only
		 * from a frame vdin did not mark bad (dv_crc_sts, set from its
		 * check as the frame is handed on: false when the packets'
		 * CRC or shape was wrong, in one case with a size left that
		 * is not 4). Stock vdin leaves it true, and the buffer's last
		 * payload in place, on a frame it did not read as standard
		 * Dolby Vision at all; nothing on the frame tells that case:
		 * kernel patch 0024 leaves such a frame with no payload. */
		p->hw_size = 0;
		vf_notify_provider_by_name(VDIN_DV_PROVIDER, VFRAME_EVENT_RECEIVER_GET_AUX_DATA, &req);
		if (vf->dv_crc_sts && req.aux_buf && req.aux_size > DVM_HW_BAD &&
		    req.aux_size <= DVM_MAX_PAYLOAD) {
			memcpy(p->hw, req.aux_buf, req.aux_size);
			p->hw_size = req.aux_size;
		}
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
#ifdef VP_EXT_TVLED
	vf->ext_signal_type &= ~VP_EXT_TVLED;
#endif
	if (!READ_ONCE(dv_meta) || (vf->type & VIDTYPE_COMPRESS))
		return;
#ifdef VP_EXT_TVLED
	/* Unlike the shared 4:2:2 tunnel flag, this survives an IPT change
	 * as evidence that this particular frame was unpacked as Dolby. */
	vf->ext_signal_type |= VP_EXT_TVLED;
#endif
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

	n_ok = n_bad = n_run = n_other = n_hw = 0;
	spin_lock_irqsave(&m_lock, flags);
	p_head = p_count = 0;
	memset(l1_of, 0, sizeof(l1_of));
	memset(&newest, 0, sizeof(newest));
	if (pay_of)
		memset(pay_of, 0, DV_PAY_RING * sizeof(*pay_of));
	pay_newest = 0;
	spin_unlock_irqrestore(&m_lock, flags);
	scnprintf(dv_meta_state, sizeof(dv_meta_state), "idle");
}

static void read_frame(unsigned long phys, u32 stride, u32 w, u32 h, u32 seq, int hw_size)
{
	u32 lines = dvm_lines(w, DVM_MAX_PKTS), n, i;
	u8 *base;
	int r;

	if ((stride & 7) || !lines || lines > h || !pfn_valid(PHYS_PFN(phys)))
		return;
	base = page_address(pfn_to_page(PHYS_PFN(phys)));
	if (!base)
		return;
	/* what vdin wrote, not what an earlier read of this buffer left in the cache */
	codec_mm_dma_flush(base, stride * lines, DMA_FROM_DEVICE);
	/* where M was last found and how its bits were sent first, then the
	 * other ways (dvmeta_math.h) */
	n = dvm_extract(base, stride, w, lines, m_pos, pkts, DVM_MAX_PKTS);
	r = dvm_assemble(pkts, n, payload, DVM_MAX_PAYLOAD);
	for (i = 0; r < 0 && i < ARRAY_SIZE(m_ways); i++) {
		int r2;

		if (m_ways[i] == m_pos)
			continue;
		n = dvm_extract(base, stride, w, lines, m_ways[i], pkts, DVM_MAX_PKTS);
		r2 = dvm_assemble(pkts, n, payload, DVM_MAX_PAYLOAD);
		if (r2 > 0) {
			r = r2;
			m_pos = m_ways[i];
		}
	}
	/* Not in the picture's bits: the receiver's own reading of the frame.
	 * vdin reads every packet as it arrives (CRC checked) and then stores a
	 * picture whose low bits no longer carry them:
	 * vdin can read the metadata whole on every frame while not one packet
	 * is in the stored frame's lines, in any bit or position. Before this the
	 * picture counted as damaged, the input was re-announced and the
	 * readings stood still until the source went away.
	 * vdin checks the first and the last packet's CRC only: a payload of
	 * three or more that lost a middle one comes with its full size and
	 * the bytes after the hole out of place, so it is taken only when its
	 * blocks end where it does (dvm_whole). */
	if (r < 0 && hw_size > 0 && hw_size <= DVM_MAX_PAYLOAD && dvm_whole(hw_now, hw_size)) {
		memcpy(payload, hw_now, hw_size);
		r = hw_size;
		n_hw++;
	}
	/* still the same frame? (shown and given back, vdin may be writing the next into it) */
	if (!hold_is_queued(seq) && r < 0)
		return;
	if (grab && READ_ONCE(dv_meta_grab) == (r > 0 ? 2 : 1) && stride * lines <= DV_GRAB_MAX) {
		memcpy(grab, base, stride * lines);
		WRITE_ONCE(grab_len, stride * lines);
		WRITE_ONCE(dv_meta_grab, 0);
	}
	if (r > 0) {
		n_ok++;
		n_run = 0;
		bin2hex(dv_meta_payload, payload, r);
		dv_meta_payload[2 * r] = 0;
		{
			struct dvm_info d;
			s32 ma[9], mg[9], mo[3];
			unsigned long flags;

			dvm_info_of(payload, r, &d);
			spin_lock_irqsave(&m_lock, flags);
			newest = d;
			l1_of[seq % DV_L1_RING].seq = seq;
			l1_of[seq % DV_L1_RING].w = w;
			l1_of[seq % DV_L1_RING].h = h;
			l1_of[seq % DV_L1_RING].d = d;
			if (pay_of) {
				struct dv_pay *y = &pay_of[seq % DV_PAY_RING];

				y->seq = seq;
				y->size = r;
				y->w = w;
				y->h = h;
				memcpy(y->b, payload, r);
				pay_newest = seq % DV_PAY_RING + 1;
			}
			spin_unlock_irqrestore(&m_lock, flags);
			/* the look-ahead's measurement of this frame, with its own figures */
			if (dvm_matrices(payload, r, ma, mg) == 0 && dvm_offsets(payload, r, mo) == 0)
				capture_dv(phys, stride, w, h, seq, ma, mg, mo, &d);
		}
	} else {
		n_bad++;
		n_run++;
	}
	scnprintf(dv_meta_state, sizeof(dv_meta_state), "ok %lu bad %lu run %lu size %d last %d %ux%u other %lu m %u hw %lu",
		  n_ok, n_bad, n_run, r > 0 ? r : 0, r > 0 ? 0 : r, w, h, n_other, m_pos, n_hw);
}

static int dvmeta_thread(void *arg)
{
	while (!kthread_should_stop()) {
		unsigned long flags, phys = 0;
		u32 stride = 0, w = 0, h = 0, seq = 0;
		int hw_size = 0;
		bool have;

		wait_event_interruptible(m_wait, p_count || kthread_should_stop());
		mutex_lock(&job_lock);		/* before the frame is taken: dvmeta_flush */
		spin_lock_irqsave(&m_lock, flags);
		have = p_count > 0;
		if (have) {
			struct dv_pend *p = &pending[p_head];

			phys = p->phys; stride = p->stride; w = p->w; h = p->h; seq = p->seq;
			hw_size = p->hw_size;
			if (hw_size > 0)
				memcpy(hw_now, p->hw, hw_size);
			p_head = (p_head + 1) % DV_PENDING;
			p_count--;
		}
		spin_unlock_irqrestore(&m_lock, flags);
		if (have)
			read_frame(phys, stride, w, h, seq, hw_size);
		mutex_unlock(&job_lock);
	}
	return 0;
}

/* hold.c, process context (may sleep): vdin is about to free its frames. The
 * frames waiting are not read and the one being read (and measured:
 * capture_dv) is waited for; see capture_flush. */
void dvmeta_flush(void)
{
	unsigned long flags;

	spin_lock_irqsave(&m_lock, flags);
	p_head = p_count = 0;
	spin_unlock_irqrestore(&m_lock, flags);
	mutex_lock(&job_lock);
	mutex_unlock(&job_lock);
}

/* tonemap_main.c: what captured frame `seq`'s metadata says, into a record
 * (the frame being shown: with frames held, the newest read is a later one,
 * of another shot near a cut); the newest when `seq` is not known (0, or read
 * too long ago); nothing while there is no such input or its metadata is not
 * read whole. */
void dvmeta_fill(u32 seq, struct vp_tm_frame *r)
{
	bool on = READ_ONCE(dv_meta) && !n_run;
	struct dvm_info d;
	unsigned long flags;

	spin_lock_irqsave(&m_lock, flags);
	if (!on)
		memset(&d, 0, sizeof(d));
	else if (seq && l1_of[seq % DV_L1_RING].seq == seq)
		d = l1_of[seq % DV_L1_RING].d;
	else
		d = newest;
	spin_unlock_irqrestore(&m_lock, flags);
	dvm_fill(r, &d);
}

bool dvmeta_active(void)
{
	return READ_ONCE(dv_meta) != 0;
}

/* pass.c (the video layer's vsync): captured frame `seq`'s payload, or the
 * newest read when that frame's is not known; nothing while the metadata is
 * not read whole. */
u32 dvmeta_payload_of(u32 seq, u8 *out, u32 cap, u32 *w, u32 *h, bool *exact)
{
	const struct dv_pay *y = NULL;
	unsigned long flags;
	u32 size = 0;

	*exact = false;
	if (!READ_ONCE(dv_meta) || !pay_of || n_run)
		return 0;
	spin_lock_irqsave(&m_lock, flags);
	if (seq && pay_of[seq % DV_PAY_RING].seq == seq && pay_of[seq % DV_PAY_RING].size) {
		y = &pay_of[seq % DV_PAY_RING];
		*exact = true;
	} else if (pay_newest) {
		y = &pay_of[pay_newest - 1];
	}
	if (y && y->size && y->size <= cap) {
		size = y->size;
		*w = y->w;
		*h = y->h;
		memcpy(out, y->b, size);
	}
	spin_unlock_irqrestore(&m_lock, flags);
	return size;
}

/* tonemap_main.c (the vsync path): the bars the shown frame names, and the
 * frame they are in (the source's, w x h pixels). */
bool dvmeta_bars_of(u32 seq, u32 *four, u32 *w, u32 *h)
{
	unsigned long flags;
	bool have = false;

	if (!READ_ONCE(dv_meta) || !seq)
		return false;
	spin_lock_irqsave(&m_lock, flags);
	if (l1_of[seq % DV_L1_RING].seq == seq && l1_of[seq % DV_L1_RING].d.has_bars) {
		memcpy(four, l1_of[seq % DV_L1_RING].d.bars, 4 * sizeof(u32));
		*w = l1_of[seq % DV_L1_RING].w;
		*h = l1_of[seq % DV_L1_RING].h;
		have = true;
	}
	spin_unlock_irqrestore(&m_lock, flags);
	return have;
}

static ssize_t dvtop_read(struct file *f, char __user *buf, size_t n, loff_t *pos)
{
	return simple_read_from_buffer(buf, n, pos, grab, READ_ONCE(grab_len));
}

static const struct proc_ops dvtop_ops = {
	.proc_read = dvtop_read,
	.proc_lseek = default_llseek,
};

/* /proc/tonemap_dvtop and its buffer away (the entry first: a read in
 * flight ends before the buffer goes). */
static void grab_free(void)
{
	if (!grab)
		return;
	remove_proc_entry("tonemap_dvtop", NULL);
	vfree(grab);
	grab = NULL;
}

int dvmeta_init(void)
{
	grab = vzalloc(DV_GRAB_MAX);
	if (grab && !proc_create("tonemap_dvtop", 0444, NULL, &dvtop_ops)) {
		vfree(grab);
		grab = NULL;
	}
	pkts = kmalloc(DVM_MAX_PKTS * DVM_PKT, GFP_KERNEL);
	payload = kmalloc(DVM_MAX_PAYLOAD, GFP_KERNEL);
	hw_now = kmalloc(DVM_MAX_PAYLOAD, GFP_KERNEL);
	pay_of = vzalloc(DV_PAY_RING * sizeof(*pay_of));	/* without it nothing is passed on */
	if (!pkts || !payload || !hw_now) {
		/* the module does not load: its /proc entry must not stay */
		grab_free();
		kfree(pkts);
		kfree(payload);
		kfree(hw_now);
		pkts = payload = hw_now = NULL;
		vfree(pay_of);
		pay_of = NULL;
		return -ENOMEM;
	}
	worker = kthread_run(dvmeta_thread, NULL, "vp_dvmeta");
	if (IS_ERR(worker)) {
		int e = PTR_ERR(worker);

		worker = NULL;
		grab_free();
		kfree(pkts);
		kfree(payload);
		kfree(hw_now);
		pkts = payload = hw_now = NULL;
		vfree(pay_of);
		pay_of = NULL;
		return e;
	}
	return 0;
}

void dvmeta_exit(void)
{
	if (worker)
		kthread_stop(worker);
	worker = NULL;
	grab_free();
	kfree(pkts);
	kfree(payload);
	kfree(hw_now);
	pkts = payload = hw_now = NULL;
	vfree(pay_of);
	pay_of = NULL;
}
