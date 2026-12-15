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
 * SDR, or Bypass, it is off. The load follows the kernel's sequence: the
 * table off, one frame's wait, the RAM written through its address and data
 * ports (per point: Cb and Cr in one word, then Y'), the table on.
 *
 * A table for a frame to come (VP_TM_LUT3D_SEQ: a shot's chroma weight)
 * waits here; the hook says which frame is shown (lut3d_shown, the vsync
 * path) and a work loads the table when its frame is.
 *
 *   /sys/module/tonemap/parameters/lut3d_state   what it is doing
 */
#include <linux/delay.h>
#include <linux/jiffies.h>
#include <linux/kernel.h>
#include <linux/module.h>
#include <linux/moduleparam.h>
#include <linux/mutex.h>
#include <linux/slab.h>
#include <linux/workqueue.h>

#include "tonemap_uapi.h"
#include "hold.h"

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
static u32 shown_now;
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

/* lut_lock held; may sleep. */
static void hw_load_and_on(void)
{
	u32 ctl = aml_read_vcbus(VPP_LUT3D_CTRL);
	int i;

	if (!loaded) {
		aml_write_vcbus(VPP_LUT3D_CTRL, ctl & ~1u);
		usleep_range(16000, 17000);
		aml_write_vcbus(VPP_LUT3D_CBUS2RAM_CTRL, 1);
		aml_write_vcbus(VPP_LUT3D_RAM_ADDR, 0);
		for (i = 0; i < VP_TM_LUT3D_POINTS; i++) {
			aml_write_vcbus(VPP_LUT3D_RAM_DATA,
					((u32)(table[i * 3 + 1] & 0xfff) << 16) | (table[i * 3 + 2] & 0xfff));
			aml_write_vcbus(VPP_LUT3D_RAM_DATA, table[i * 3] & 0xfff);
		}
		aml_write_vcbus(VPP_LUT3D_CBUS2RAM_CTRL, 0);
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
	       ((shown && (s32)(shown - waiting[n].seq) >= 0) ||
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

/* tonemap_main.c, the hook (the vsync path): the captured frame shown now. */
void lut3d_shown(u32 seq)
{
	WRITE_ONCE(shown_now, seq);
	if (seq && READ_ONCE(have_next) && (s32)(seq - READ_ONCE(next_seq)) >= 0)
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
}
