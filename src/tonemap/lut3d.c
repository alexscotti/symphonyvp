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
 *   /sys/module/tonemap/parameters/lut3d_state   what it is doing
 */
#include <linux/delay.h>
#include <linux/kernel.h>
#include <linux/module.h>
#include <linux/moduleparam.h>
#include <linux/mutex.h>
#include <linux/slab.h>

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
	mutex_lock(&lut_lock);
	if (ours_on)
		hw_off();
	kfree(table);
	table = NULL;
	want = false;
	mutex_unlock(&lut_lock);
}
