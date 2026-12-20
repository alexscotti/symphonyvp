// SPDX-License-Identifier: GPL-2.0-or-later
/*
 * rec.c - the frame recorder (part of tonemap.ko; a test instrument).
 *
 * For every frame the hold takes from vdin, while rec_on is 1, the mean Y,
 * Cb and Cr of up to 8 rectangles of the picture, with the frame's sequence
 * number and the time it arrived. A Cube used to look at another box's
 * output (its HDMI input) then gives an unbroken frame-by-frame record of
 * any length: frame counters (drops and repeats), the frame a cut changes
 * the picture, how a level settles. Written 2026-12-18 for the second Cube
 * of the living-room rig (the box under test's output into this one).
 *
 *   /sys/module/tonemap/parameters/rec_on     1: record; 0 (default): off
 *   /sys/module/tonemap/parameters/rec_rects  "x,y,w,h;x,y,w,h;..." in the
 *       frame's own pixels (scaled for the 4K small copy), at most 8
 *   /sys/module/tonemap/parameters/rec_step   1: every pixel; 2 (default):
 *       every other pixel of every other line
 *   /sys/module/tonemap/parameters/rec_state  "rec N skip S lost L kind K WxH"
 *   /proc/tonemap_rec   the records not read yet, one a line, at most 2000 a
 *       read (read again until empty); writing anything clears the ring:
 *       "<seq> <ns> <kind> <Y Cb Cr> x n", means in 10-bit codes x 100
 *
 * Kinds of frame (what vdin stores):
 *   p  plain 10-bit 4:2:2 (1080p and below): 5 bytes a pixel pair, in 8-byte
 *      words stored last byte first, 40 bits big-endian: Y0 Cb Y1 Cr
 *   t  the 12-bit tunnel (kernel patch 0013): 3 bytes a pixel, C Y M,
 *      the same word order; even pixels Cb (tun_cr_first 0), odd Cr. At 4K
 *      its copy at a third of the width (1280x540, capture.c's tun_copy_ok),
 *      the same bytes; the frame vp0 sends at 2160p50 and 60 (12-bit 4:2:2)
 *   d  the 4K small copy (vdin's double write, 960x540, 8 bits, 4:2:2):
 *      the lane order capture.c's dw_order gives (default V Y U Y)
 */
#include <linux/dma-direction.h>
#include <linux/kernel.h>
#include <linux/kthread.h>
#include <linux/mm.h>
#include <linux/module.h>
#include <linux/sched/clock.h>
#include <linux/moduleparam.h>
#include <linux/mutex.h>
#include <linux/proc_fs.h>
#include <linux/sched.h>
#include <linux/seq_file.h>
#include <linux/slab.h>
#include <linux/spinlock.h>
#include <linux/timekeeping.h>
#include <linux/uaccess.h>
#include <linux/vmalloc.h>
#include <linux/wait.h>
#include <linux/amlogic/media/vfm/vframe.h>
#include <linux/amlogic/media/codec_mm/codec_mm.h>

#include "hold.h"
#include "capture_math.h"

#ifndef VIDTYPE_EXT_VP_TUNNEL
#define VIDTYPE_EXT_VP_TUNNEL 0x8000	/* kernel patch 0013 */
#endif

static uint rec_on;
module_param(rec_on, uint, 0644);
MODULE_PARM_DESC(rec_on, "record each frame's rectangle means: 1 on, 0 off");
static char rec_rects[160] = "";
module_param_string(rec_rects, rec_rects, sizeof(rec_rects), 0644);
MODULE_PARM_DESC(rec_rects, "x,y,w,h;... in frame pixels, at most 8");
static uint rec_step = 2;
module_param(rec_step, uint, 0644);
MODULE_PARM_DESC(rec_step, "1: every pixel; 2: every other pixel of every other line");
static uint rec_dw_order = 2;
module_param(rec_dw_order, uint, 0644);
MODULE_PARM_DESC(rec_dw_order, "the 4K small copy's lanes: 0 YUYV, 1 UYVY, 2 VYUY, 3 YVYU");
/* 1: <ns> is when vdin began writing the frame (its input vsync, the frame
 * starting to arrive: vf->ready_clock[0], sched_clock, put on ktime's
 * clock), so two boxes in a chain, their clocks lined up, give the first
 * box's delay from input to output. 0: when the video layer took it. */
static uint rec_tin;
module_param(rec_tin, uint, 0644);
MODULE_PARM_DESC(rec_tin, "the time recorded: 0 the video layer took the frame, 1 it began arriving");
static char rec_state[96] = "off";
module_param_string(rec_state, rec_state, sizeof(rec_state), 0444);

#define RECTS 8
#define PEND 16
#define RING 16384
#define READ_MAX 2000
#define REC_LINE 256	/* a record's line is at most 202 bytes (8 rectangles) */

enum { K_PLAIN, K_TUN, K_DW };
static const char kind_ch[] = "ptd";

struct pend {
	unsigned long phys;
	u32 stride, w, h, fw, fh, seq;
	u64 ns;
	u8 kind;
};
struct rec {
	u32 seq;
	u64 ns;
	u8 kind, n;
	u32 m[RECTS][3];	/* 10-bit code x 100 */
};

static struct pend pend[PEND];
static unsigned int p_head, p_count;
static DEFINE_SPINLOCK(p_lock);
static DECLARE_WAIT_QUEUE_HEAD(p_wait);
static DEFINE_MUTEX(job_lock);		/* held while a frame is read (rec_flush) */
static struct task_struct *worker;

static struct rec *ring;
static u64 r_written, r_read;		/* records ever written / read */
static DEFINE_SPINLOCK(r_lock);
static unsigned long n_skip, n_lost;
static u8 last_kind;
static u32 last_w, last_h;

/* hold.c via hold_frame_in, interrupt context */
void rec_frame(struct vframe_s *vf, u32 seq)
{
	const struct canvas_config_s *c = &vf->canvas0_config[0];
	unsigned long flags;
	u8 kind;

	if (!READ_ONCE(rec_on) || !ring)
		return;
	if (vf->plane_num != 1 || !c->phy_addr || c->block_mode || !vf->width || !vf->height) {
		n_skip++;
		return;
	}
	if (vf->type & VIDTYPE_COMPRESS) {
		if (vf->type_ext & VIDTYPE_EXT_VP_TUNNEL) {
			/* the tunnel's copy at a third of the width: its 3 bytes a pixel */
			if (!tun_copy_ok(vf->compWidth, vf->width, c->width)) {
				n_skip++;
				return;
			}
			kind = K_TUN;
		} else if (c->width < vf->width * 2) {	/* the small copy: 2 bytes a pixel */
			n_skip++;
			return;
		} else {
			kind = K_DW;
		}
	} else if (c->width == vf->width * 3) {
		kind = K_TUN;
	} else if ((vf->type & VIDTYPE_VIU_422) && p10_frame_ok(vf->bitdepth, vf->width, c->width)) {
		/* by the frame's own description: vdin rounds a line up, so a
		 * 720 wide frame's is not 5 bytes a pair exactly */
		kind = K_PLAIN;
	} else {
		n_skip++;
		return;
	}
	spin_lock_irqsave(&p_lock, flags);
	if (p_count < PEND) {
		struct pend *p = &pend[(p_head + p_count) % PEND];

		p->phys = c->phy_addr;
		p->stride = c->width;
		p->w = vf->width;
		p->h = vf->height;
		/* the frame's own size (the small copy is a quarter of it) */
		p->fw = vf->compWidth ? vf->compWidth : vf->width;
		p->fh = vf->compHeight ? vf->compHeight : vf->height;
		p->seq = seq;
		p->ns = ktime_get_ns();
		if (READ_ONCE(rec_tin) && vf->ready_clock[0] > 0)
			p->ns -= sched_clock() - vf->ready_clock[0];
		p->kind = kind;
		p_count++;
	} else {
		n_lost++;
	}
	spin_unlock_irqrestore(&p_lock, flags);
	wake_up(&p_wait);
}

static int parse_rects(u32 r[RECTS][4])
{
	char buf[sizeof(rec_rects)];
	char *s = buf, *tok;
	int n = 0;

	strscpy(buf, rec_rects, sizeof(buf));
	while (n < RECTS && (tok = strsep(&s, ";")) != NULL) {
		if (sscanf(tok, "%u,%u,%u,%u", &r[n][0], &r[n][1], &r[n][2], &r[n][3]) == 4 &&
		    r[n][2] && r[n][3])
			n++;
	}
	return n;
}

/* One pixel's Y, Cb, Cr in 12-bit units (10-bit codes x 4). */
static void px(const struct pend *p, const u8 *row, u32 x, u32 *y, u32 *cb, u32 *cr)
{
	if (p->kind == K_PLAIN) {
		p10_px(row, x, y, cb, cr);
		*y *= 4;
		*cb *= 4;
		*cr *= 4;
	} else if (p->kind == K_TUN) {
		u32 a = x & ~1u, k;
		u32 c[2], yy[2];

		for (k = 0; k < 2; k++) {
			u8 cc = row[tun_at((a + k) * 3)], yb = row[tun_at((a + k) * 3 + 1)];
			u8 m = row[tun_at((a + k) * 3 + 2)];

			yy[k] = (u32)yb << 4 | (m & 15);
			c[k] = (u32)cc << 4 | (m >> 4);
		}
		*y = yy[x & 1];
		*cb = c[0];
		*cr = c[1];
	} else {
		static const u8 lanes[4][4] = {
			{ 0, 1, 2, 3 }, { 1, 0, 3, 2 }, { 1, 2, 3, 0 }, { 0, 3, 2, 1 },
		};
		const u8 *ln = lanes[min_t(uint, READ_ONCE(rec_dw_order), 3)];
		const u8 *m = row + (x & ~1u) * 2;

		*y = (u32)m[x & 1 ? ln[2] : ln[0]] * 16;
		*cb = (u32)m[ln[1]] * 16;
		*cr = (u32)m[ln[3]] * 16;
	}
}

static void measure(const struct pend *p)
{
	u32 r[RECTS][4];
	int n = parse_rects(r), i;
	u32 step = READ_ONCE(rec_step) == 1 ? 1 : 2;
	struct rec out = { .seq = p->seq, .ns = p->ns, .kind = p->kind, .n = n };
	unsigned long flags;
	u8 *base;

	if (!pfn_valid(PHYS_PFN(p->phys))) {
		n_skip++;
		return;
	}
	base = page_address(pfn_to_page(PHYS_PFN(p->phys)));
	if (!base) {
		n_skip++;
		return;
	}
	for (i = 0; i < n; i++) {
		/* frame pixels to this buffer's (the small copy is smaller) */
		u32 x0 = r[i][0] * p->w / p->fw, y0 = r[i][1] * p->h / p->fh;
		u32 x1 = min((r[i][0] + r[i][2]) * p->w / p->fw, p->w);
		u32 y1 = min((r[i][1] + r[i][3]) * p->h / p->fh, p->h);
		u64 s[3] = { 0 }, cnt = 0;
		u32 x, y;

		if (x1 <= x0)
			x1 = min(x0 + 1, p->w);
		if (y1 <= y0)
			y1 = min(y0 + 1, p->h);
		for (y = y0; y < y1; y += step) {
			const u8 *row = base + (size_t)y * p->stride;

			/* what vdin wrote, not an earlier read's cache lines */
			codec_mm_dma_flush((void *)row, p->stride, DMA_FROM_DEVICE);
			for (x = x0; x < x1; x += step) {
				u32 a, b, c;

				px(p, row, x, &a, &b, &c);
				s[0] += a;
				s[1] += b;
				s[2] += c;
				cnt++;
			}
		}
		for (x = 0; x < 3; x++)		/* 12-bit units to 10-bit x 100 */
			out.m[i][x] = cnt ? (u32)div64_u64(s[x] * 25 + cnt / 2, cnt) : 0;
	}
	spin_lock_irqsave(&r_lock, flags);
	ring[r_written % RING] = out;
	r_written++;
	if (r_written - r_read > RING)
		r_read = r_written - RING;	/* the oldest overwritten */
	spin_unlock_irqrestore(&r_lock, flags);
	last_kind = p->kind;
	last_w = p->fw;
	last_h = p->fh;
	scnprintf(rec_state, sizeof(rec_state), "rec %llu skip %lu lost %lu kind %c %ux%u",
		  r_written, n_skip, n_lost, kind_ch[last_kind], last_w, last_h);
}

static int rec_thread(void *arg)
{
	while (!kthread_should_stop()) {
		struct pend p;
		unsigned long flags;
		bool have = false;

		wait_event_interruptible(p_wait, p_count || kthread_should_stop());
		mutex_lock(&job_lock);		/* before the frame is taken: rec_flush */
		spin_lock_irqsave(&p_lock, flags);
		if (p_count) {
			p = pend[p_head];
			p_head = (p_head + 1) % PEND;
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

/* hold.c, process context (may sleep): vdin is about to free its frames. The
 * frames waiting are not read (counted lost) and the one being read is
 * waited for: after this no frame's memory is touched. */
void rec_flush(void)
{
	unsigned long flags;

	spin_lock_irqsave(&p_lock, flags);
	n_lost += p_count;
	p_head = p_count = 0;
	spin_unlock_irqrestore(&p_lock, flags);
	mutex_lock(&job_lock);
	mutex_unlock(&job_lock);
}

static int rec_show(struct seq_file *m, void *v)
{
	unsigned long flags;
	int k = 0, i;

	/* A record is taken only while its line is sure to fit: when a line
	 * does not, seq_file throws the buffer away and calls this again, and
	 * the records already taken were lost (6 or more rectangles, a
	 * line of more than the 128 bytes the buffer allowed each). */
	while (k < READ_MAX && m->size - m->count >= REC_LINE) {
		struct rec r;

		spin_lock_irqsave(&r_lock, flags);
		if (r_read >= r_written) {
			spin_unlock_irqrestore(&r_lock, flags);
			break;
		}
		r = ring[r_read % RING];
		r_read++;
		spin_unlock_irqrestore(&r_lock, flags);
		seq_printf(m, "%u %llu %c", r.seq, r.ns, kind_ch[r.kind]);
		for (i = 0; i < r.n; i++)
			seq_printf(m, " %u %u %u", r.m[i][0], r.m[i][1], r.m[i][2]);
		seq_putc(m, '\n');
		k++;
	}
	return 0;
}

static int rec_open(struct inode *inode, struct file *file)
{
	return single_open_size(file, rec_show, NULL, READ_MAX * REC_LINE);
}

static ssize_t rec_write(struct file *file, const char __user *buf, size_t len, loff_t *off)
{
	unsigned long flags;

	spin_lock_irqsave(&r_lock, flags);
	r_read = r_written;
	spin_unlock_irqrestore(&r_lock, flags);
	return len;
}

static const struct proc_ops rec_ops = {
	.proc_open = rec_open,
	.proc_read = seq_read,
	.proc_lseek = seq_lseek,
	.proc_release = single_release,
	.proc_write = rec_write,
};

int rec_init(void)
{
	ring = vzalloc(sizeof(*ring) * RING);
	if (!ring)
		return -ENOMEM;
	if (!proc_create("tonemap_rec", 0644, NULL, &rec_ops)) {
		vfree(ring);
		ring = NULL;
		return -ENOMEM;
	}
	worker = kthread_run(rec_thread, NULL, "tonemap_rec");
	if (IS_ERR(worker)) {
		int e = PTR_ERR(worker);

		worker = NULL;
		remove_proc_entry("tonemap_rec", NULL);
		vfree(ring);
		ring = NULL;
		return e;
	}
	return 0;
}

void rec_exit(void)
{
	WRITE_ONCE(rec_on, 0);
	if (worker)
		kthread_stop(worker);
	worker = NULL;
	if (!ring)		/* rec_init failed: no entry to remove */
		return;
	remove_proc_entry("tonemap_rec", NULL);
	vfree(ring);
	ring = NULL;
}
