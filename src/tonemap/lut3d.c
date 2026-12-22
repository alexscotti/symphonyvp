// SPDX-License-Identifier: GPL-2.0-or-later
/*
 * lut3d.c - the output's 3D LUT (part of tonemap.ko).
 *
 * The T7's video post-processing has a 17 x 17 x 17 table after the HDR
 * block (VPP_LUT3D_*, amvecm/amve.c vpp_set_lut3d: the kernel's own use of it
 * is for TV panels and is off on a box). Measured on the Cube 2026-12-07
 * through the kernel's debug commands: a table of one colour replaced the
 * whole picture, the identity table gave back the same picture, and the
 * table's three values are Y' Cb Cr of the output signal (a table of
 * "4095 0 0" came out bright green, "0 0 4095" red).
 *
 * The daemon writes a table (struct vp_tm_lut3d) that maps the tone mapped
 * BT.2020 picture into the display's gamut. It applies to everything the
 * output shows, so it is kept on only while frames are being tone mapped
 * (the hook is being called): for SDR passed through, the box's menu over
 * SDR, or Bypass, it is off. The RAM is written through its address and
 * data ports (per point: Cb and Cr in one word, then Y'). Turned on, the
 * first table follows the kernel's sequence (the table off, one frame's
 * wait, the RAM written, the table on); while it is on, a new table is
 * written between two frames with the table left on (lut3d_hot, below):
 * the kernel's sequence there showed 3-4 frames without the table and more
 * with parts of both (measured 2026-12-18, the picture captured on a
 * second box).
 *
 * A table for a frame to come (VP_TM_LUT3D_SEQ: a shot's chroma weight)
 * waits here; the hook says which frame is shown (lut3d_shown, the vsync
 * path) and a work loads the table one frame before its own (lut3d_early):
 * the write waits for the next hook, which times it for the end of its frame.
 *
 *   /sys/module/tonemap/parameters/lut3d_state   what it is doing
 */
#include <linux/delay.h>
#include <linux/jiffies.h>
#include <linux/kernel.h>
#include <linux/module.h>
#include <linux/io.h>
#include <linux/of.h>
#include <linux/of_address.h>
#include <linux/rcupdate.h>
#include <linux/hrtimer.h>
#include <linux/atomic.h>
#include <linux/wait.h>
#include <linux/timekeeping.h>
#include <linux/moduleparam.h>
#include <linux/mutex.h>
#include <linux/slab.h>
#include <linux/workqueue.h>

#include "tonemap_uapi.h"
#include "hold.h"
#include "lut3d_math.h"

int aml_read_vcbus(unsigned int reg);
void aml_write_vcbus(unsigned int reg, unsigned int val);

/* amvecm/arch/vpp_regs.h */
#define VPP_LUT3D_CTRL		0x39d0	/* bit 0: on; bits 6:4: extend (the kernel sets 7) */
#define VPP_LUT3D_CBUS2RAM_CTRL	0x39d1
#define VPP_LUT3D_RAM_ADDR	0x39d2
#define VPP_LUT3D_RAM_DATA	0x39d3

static DEFINE_MUTEX(lut_lock);
static u16 *table;		/* the daemon's, VP_TM_LUT3D_POINTS * 3; NULL: none */
static bool want;		/* the daemon wants it on */
static bool loaded;		/* the RAM holds `table` */
static bool ours_on;		/* we turned the table on */
static unsigned long n_loads;

/* Tables for frames to come, oldest first (lut_lock). */
#define WAITING 4
#define WAIT_MAX_MS 2000	/* a frame that is never shown (a seek): loaded then */
static struct {
	u16 *t;			/* NULL: no table from that frame on */
	u32 seq;
	unsigned long at;
} waiting[WAITING];
static int n_waiting;
static u32 next_seq;		/* waiting[0].seq, for the hook */
static bool have_next;
/* A table taken as its own frame is shown lands a frame after that frame's
 * gains, and one taken a frame before lands with them. Measured on the Cube
 * 2026-12-22 (2160p24, gains and table both switched every 10 frames, 150
 * pictures of the output, 7 lines of each): with 1, no line had one frame's
 * gains with another's table; with 0, 11 % had, the one frame in 10. An
 * output that shows each frame more than once (24p at 60 Hz) was not
 * measured: it can get the table a refresh early. */
static uint lut3d_early = 1;
module_param(lut3d_early, uint, 0644);
MODULE_PARM_DESC(lut3d_early, "A table for a frame to come is taken this many frames before it is shown (1; 0: as it is shown)");
static u32 shown_now;
static uint lut3d_write_us;
module_param(lut3d_write_us, uint, 0444);
static uint lut3d_hot = 1;
module_param(lut3d_hot, uint, 0644);
MODULE_PARM_DESC(lut3d_hot, "1 (default): a new table is written while the table stays on, in the vsync path; 0: the kernel's way (table off a frame)");
/* A table to write from the vsync path: vs_pending 1 while it waits, 2 once
 * the hook has timed its write (vs_timer), 0 when written. Written between
 * two frames (see lut3d_lead_us) no frame is shown with part old, part new
 * table, and the table stays on. */
static u16 *vs_table, *vs_table_mem;
static atomic_t vs_pending = ATOMIC_INIT(0);
static DECLARE_WAIT_QUEUE_HEAD(vs_wait);
static unsigned long n_vsync_loads;
module_param(n_vsync_loads, ulong, 0444);
static unsigned long lut3d_timed;	/* tables loaded at their frame */
module_param(lut3d_timed, ulong, 0444);
static char lut3d_state[64] = "none";
module_param_string(lut3d_state, lut3d_state, sizeof(lut3d_state), 0444);

static void state(const char *what)
{
	scnprintf(lut3d_state, sizeof(lut3d_state), "%s (loads %lu)", what, n_loads);
}

static void hw_off(void)
{
	aml_write_vcbus(VPP_LUT3D_CTRL, aml_read_vcbus(VPP_LUT3D_CTRL) & ~1u);
	ours_on = false;
}

/* The video registers mapped here too (the device tree's codec_io "vcbus",
 * as the kernel's register_map.c maps them), for the table's 9826 writes
 * without a barrier each: aml_write_vcbus is writel (68 ns a write
 * measured, 670 us a table, which ran 2-3 lines into the picture from the
 * vsync path); checked against aml_read_vcbus before use. */
static void __iomem *vcbus;

static void vcbus_map(void)
{
	struct device_node *np = of_find_node_by_path("/codec_io");
	struct resource res;
	int i;

	if (!np)
		return;
	i = of_property_match_string(np, "reg-names", "vcbus");
	if (i >= 0 && !of_address_to_resource(np, i, &res) && res.start)
		vcbus = ioremap(res.start, resource_size(&res));
	of_node_put(np);
	if (vcbus && readl(vcbus + (VPP_LUT3D_CTRL << 2)) != (u32)aml_read_vcbus(VPP_LUT3D_CTRL)) {
		pr_warn("tonemap: video registers not where expected, tables written the slow way\n");
		iounmap(vcbus);
		vcbus = NULL;
	}
}

static void ram_write(const u16 *t)
{
	u64 t0 = ktime_get_ns();
	int i;

	aml_write_vcbus(VPP_LUT3D_CBUS2RAM_CTRL, 1);
	aml_write_vcbus(VPP_LUT3D_RAM_ADDR, 0);
	if (vcbus) {
		void __iomem *data = vcbus + (VPP_LUT3D_RAM_DATA << 2);

		for (i = 0; i < VP_TM_LUT3D_POINTS; i++) {
			writel_relaxed(((u32)(t[i * 3 + 1] & 0xfff) << 16) | (t[i * 3 + 2] & 0xfff), data);
			writel_relaxed(t[i * 3] & 0xfff, data);
		}
		wmb();		/* all of it in before the RAM is handed back */
	} else {
		for (i = 0; i < VP_TM_LUT3D_POINTS; i++) {
			aml_write_vcbus(VPP_LUT3D_RAM_DATA,
					((u32)(t[i * 3 + 1] & 0xfff) << 16) | (t[i * 3 + 2] & 0xfff));
			aml_write_vcbus(VPP_LUT3D_RAM_DATA, t[i * 3] & 0xfff);
		}
	}
	aml_write_vcbus(VPP_LUT3D_CBUS2RAM_CTRL, 0);
	lut3d_write_us = (ktime_get_ns() - t0) / 1000;
}

/* lut_lock held (may sleep). */
static void hw_load_and_on(void)
{
	u32 ctl = aml_read_vcbus(VPP_LUT3D_CTRL);

	if (!loaded) {
		bool done = false;

		if (READ_ONCE(lut3d_hot) && (ctl & 1) && vs_table) {
			/* on already: the new table from the vsync path */
			memcpy(vs_table, table, sizeof(u16) * VP_TM_LUT3D_POINTS * 3);
			atomic_set(&vs_pending, 1);
			done = wait_event_timeout(vs_wait, !atomic_read(&vs_pending),
						  msecs_to_jiffies(250)) > 0;
			/* no vsync in time (nothing shown): written here */
			if (!done && atomic_cmpxchg(&vs_pending, 1, 0) != 1) {
				/* the hook took it after all: its timer writes it */
				wait_event(vs_wait, !atomic_read(&vs_pending));
				done = true;
			}
		}
		if (!done) {
			aml_write_vcbus(VPP_LUT3D_CTRL, ctl & ~1u);
			usleep_range(16000, 17000);
			ram_write(table);
		}
		loaded = true;
		n_loads++;
	}
	aml_write_vcbus(VPP_LUT3D_CTRL, (ctl & 0xFFFFFF8E) | 1 | (0x7 << 4));
	ours_on = true;
}

/* lut_lock held. */
static void waiting_drop(int n)
{
	int i;

	for (i = 0; i < n; i++)
		kfree(waiting[i].t);
	for (i = n; i < n_waiting; i++)
		waiting[i - n] = waiting[i];
	n_waiting -= n;
	WRITE_ONCE(have_next, n_waiting > 0);
	if (n_waiting)
		WRITE_ONCE(next_seq, waiting[0].seq);
}

/* The tables whose frames are shown (or never were): the last of them is the
 * table now. `load`: frames are being tone mapped, load it now (else the
 * tick does, when they are). */
static void waiting_take(bool load)
{
	u32 shown = READ_ONCE(shown_now);
	int n = 0;

	mutex_lock(&lut_lock);
	while (n < n_waiting &&
	       (lut3d_due(shown, waiting[n].seq, READ_ONCE(lut3d_early)) ||
		time_after(jiffies, waiting[n].at + msecs_to_jiffies(WAIT_MAX_MS))))
		n++;
	if (n) {
		kfree(table);
		table = waiting[n - 1].t;
		waiting[n - 1].t = NULL;
		waiting_drop(n);
		want = table != NULL;
		loaded = false;
		lut3d_timed++;
		if (!want) {
			if (ours_on)
				hw_off();
			state("none");
		} else if (load) {
			hw_load_and_on();
			state("on");
		}
	}
	mutex_unlock(&lut_lock);
}

static void load_fn(struct work_struct *w)
{
	waiting_take(true);
}
static DECLARE_WORK(load_work, load_fn);

/* The output encoder's line now, read as video_hw_cut.c get_cur_enc_line
 * does on T7 (ENCP: VPU_VENCP_STAT bits 28:16, offset by the VENC mux). */
static u32 enc_line(void)
{
	static const u32 off[4] = { 0, 0x600, 0x800, 0 };

	return (aml_read_vcbus(0x1ced + off[aml_read_vcbus(0x271a) & 3]) >> 16) & 0x1fff;
}
static uint lut3d_line_start, lut3d_line_end;
module_param(lut3d_line_start, uint, 0444);
MODULE_PARM_DESC(lut3d_line_start, "Encoder line when the last vsync-path table write began");
module_param(lut3d_line_end, uint, 0444);
MODULE_PARM_DESC(lut3d_line_end, "Encoder line when it ended");

/* When the vsync-path table is written. The RAM is read by the VPP as it
 * makes the picture, not by the encoder as it sends it: measured 2026-12-18
 * on vp0 (1080p, 1125 lines, the picture on lines 42-1121) with the table
 * swapped every few seconds and the picture captured on vp1, the VPP was
 * still on the frame's last lines until 260 us (24p) / 310 us (60p) before
 * the encoder's frame ends, and on the next frame's first lines 160 us
 * (60p) / 550 us (24p) after. The write (240 us) goes in that gap: from the
 * hook one frame earlier a timer starts it lut3d_lead_us before the frame
 * ends. 0: in the hook itself (it runs 2-8 lines into the frame, which the
 * VPP is on by then: lines 0-3 came out wrong at 60p every time). */
static uint lut3d_lead_us = 170;
module_param(lut3d_lead_us, uint, 0644);
MODULE_PARM_DESC(lut3d_lead_us, "Vsync-path table write: microseconds before the frame's end it begins (0: at the hook)");
#define ENCP_VIDEO_MAX_LNCNT	0x1bae
static struct hrtimer vs_timer;
static u64 hook_ns;
static struct vs_period period;	/* the output's frame period (lut3d_math.h) */
static u32 vs_at;		/* the line the timer's write begins on */

static void vs_write(const u16 *t)
{
	lut3d_line_start = enc_line();
	ram_write(t);
	lut3d_line_end = enc_line();
	n_vsync_loads++;
	atomic_set(&vs_pending, 0);
	wake_up(&vs_wait);
}

static enum hrtimer_restart vs_timer_fn(struct hrtimer *t)
{
	u32 total = (aml_read_vcbus(ENCP_VIDEO_MAX_LNCNT) & 0x1fff) + 1;
	u32 at = READ_ONCE(vs_at);
	u64 until = ktime_get_ns() + 500000;
	const u16 *vt = READ_ONCE(vs_table);
	u32 l;

	/* fired a little early on purpose: the last lines to `at` waited here */
	while ((l = enc_line()) < at && l > total / 2 && ktime_get_ns() < until)
		cpu_relax();
	if (vt)
		vs_write(vt);
	return HRTIMER_NORESTART;
}

/* tonemap_main.c, the hook (the vsync path): the captured frame shown now. */
void lut3d_shown(u32 seq)
{
	u64 now = ktime_get_ns();
	const u16 *vt = READ_ONCE(vs_table);
	u32 lead_us = READ_ONCE(lut3d_lead_us);

	if (hook_ns)
		vsp_step(&period, now - hook_ns);
	hook_ns = now;
	/* a timed write waits for a vsync at which the period is known and the
	 * output still runs at it (after a rate change: two frames). The
	 * loader gives up after 250 ms and loads the kernel's way. */
	if (vt && atomic_read(&vs_pending) &&
	    (!lead_us || vsp_steady(&period)) &&
	    atomic_cmpxchg(&vs_pending, 1, 2) == 1) {
		u32 total = (aml_read_vcbus(ENCP_VIDEO_MAX_LNCNT) & 0x1fff) + 1;
		u32 cur = enc_line();
		u64 frame_ns = period.ns;

		if (lead_us && frame_ns && cur < total / 2) {
			u64 line_ns = div_u64(frame_ns, total);
			u32 lead = min_t(u64, div_u64((u64)lead_us * 1000, line_ns), total / 2);

			WRITE_ONCE(vs_at, total - lead);
			/* 3 lines early, the rest spun in the timer */
			hrtimer_start(&vs_timer, ns_to_ktime((total - lead - 3 - cur) * line_ns),
				      HRTIMER_MODE_REL_HARD);
		} else {
			vs_write(vt);
		}
	}
	WRITE_ONCE(shown_now, seq);
	if (READ_ONCE(have_next) && lut3d_due(seq, READ_ONCE(next_seq), READ_ONCE(lut3d_early)))
		schedule_work(&load_work);
}

/* tonemap_main.c, the device's write: a table from the daemon. */
int lut3d_set(const struct vp_tm_lut3d *l)
{
	u16 *t = NULL;

	if (l->flags & VP_TM_LUT3D_ON) {
		t = kmemdup(l->data, sizeof(l->data), GFP_KERNEL);
		if (!t)
			return -ENOMEM;
	}
	mutex_lock(&lut_lock);
	if (l->flags & VP_TM_LUT3D_SEQ) {
		if (n_waiting == WAITING) {	/* the newest waiting gives way */
			kfree(waiting[WAITING - 1].t);
			n_waiting--;
		}
		waiting[n_waiting].t = t;
		waiting[n_waiting].seq = l->seq;
		waiting[n_waiting].at = jiffies;
		n_waiting++;
		WRITE_ONCE(next_seq, waiting[0].seq);
		WRITE_ONCE(have_next, true);
		/* due already (it comes about a frame before its own): not left
		 * to the next hook, which could only time it for a frame later */
		if (lut3d_due(READ_ONCE(shown_now), waiting[0].seq, READ_ONCE(lut3d_early)))
			schedule_work(&load_work);
		mutex_unlock(&lut_lock);
		return 0;
	}
	waiting_drop(n_waiting);
	kfree(table);
	table = t;
	want = t != NULL;
	loaded = false;
	if (!want && ours_on)
		hw_off();
	state(want ? "table set" : "none");
	mutex_unlock(&lut_lock);
	return 0;
}

/* tonemap_main.c, every 100 ms (a workqueue: may sleep): are frames being
 * tone mapped now? */
void lut3d_tick(bool tone_mapping)
{
	if (READ_ONCE(have_next))	/* one whose frame was never shown */
		waiting_take(false);
	mutex_lock(&lut_lock);
	if (want && tone_mapping) {
		if (!loaded || !ours_on || !(aml_read_vcbus(VPP_LUT3D_CTRL) & 1)) {
			hw_load_and_on();
			state("on");
		}
	} else if (ours_on) {
		hw_off();
		state(want ? "off: nothing tone mapped" : "none");
	}
	mutex_unlock(&lut_lock);
}

int lut3d_init(void)
{
	hrtimer_init(&vs_timer, CLOCK_MONOTONIC, HRTIMER_MODE_REL_HARD);
	vs_timer.function = vs_timer_fn;
	vcbus_map();
	vs_table_mem = kcalloc(VP_TM_LUT3D_POINTS * 3, sizeof(u16), GFP_KERNEL);
	WRITE_ONCE(vs_table, vs_table_mem);
	return vs_table_mem ? 0 : -ENOMEM;
}

void lut3d_exit(void)
{
	WRITE_ONCE(have_next, false);
	cancel_work_sync(&load_work);
	mutex_lock(&lut_lock);
	waiting_drop(n_waiting);
	if (ours_on)
		hw_off();
	kfree(table);
	table = NULL;
	want = false;
	mutex_unlock(&lut_lock);
	atomic_set(&vs_pending, 0);
	WRITE_ONCE(vs_table, NULL);
	synchronize_rcu();	/* a vsync still in lut3d_shown finishes */
	hrtimer_cancel(&vs_timer);	/* and a write it timed */
	kfree(vs_table_mem);
	if (vcbus)
		iounmap(vcbus);
	vcbus = NULL;
}
