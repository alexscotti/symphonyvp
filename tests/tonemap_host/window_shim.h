/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Host stand-ins for what src/tonemap/window.h takes from the kernel, and an
 * emulation of kernel patch 0003 (the VD1 histogram window): a request is
 * clamped to the frame with min(req, size - 1), a change is programmed and
 * that frame's read skipped (not fresh). */
#ifndef VP_HOST_WINDOW_SHIM_H
#define VP_HOST_WINDOW_SHIM_H
#include <stdio.h>
#include <string.h>
#include "linux/types.h"
#include "tonemap_uapi.h"
typedef unsigned int uint;
#define READ_ONCE(x) (x)
#define scnprintf(buf, n, ...) ({ int _r = snprintf(buf, n, __VA_ARGS__); \
	_r < 0 ? 0 : _r >= (int)(n) ? (int)(n) - 1 : _r; })

static struct {
	u32 w, h;			/* the frame the histogram is counted on */
	int req_on;
	u32 req[4];
	u32 reg_h, reg_v;		/* programmed: start << 16 | end */
	u32 cur[4];
	bool fresh;
} emu;

static void vp_hdr_hist_window_set(int on, u32 hs, u32 he, u32 vs, u32 ve)
{
	emu.req_on = on; emu.req[0] = hs; emu.req[1] = he; emu.req[2] = vs; emu.req[3] = ve;
}

static bool vp_hdr_hist_window_get(u32 *win)
{
	memcpy(win, emu.cur, sizeof(emu.cur));
	return emu.fresh;
}

static bool vp_frame_size(u32 *w, u32 *h)
{
	*w = emu.w; *h = emu.h;
	return emu.w && emu.h;
}

/* get_hist, once a frame, before the module's hook */
static void emu_get_hist(void)
{
	u32 vh = emu.w - 1, vv = emu.h - 1;

	if (emu.req_on) {
		u32 hs = min(emu.req[0], emu.w - 1), he = min(emu.req[1], emu.w - 1);
		u32 vs = min(emu.req[2], emu.h - 1), ve = min(emu.req[3], emu.h - 1);
		if (hs <= he && vs <= ve) {
			vh = hs << 16 | he;
			vv = vs << 16 | ve;
		}
	}
	if (emu.reg_h != vh || emu.reg_v != vv) {
		emu.reg_h = vh; emu.reg_v = vv;
		emu.fresh = false;
		return;
	}
	emu.cur[0] = vh >> 16; emu.cur[1] = vh & 0xffff; emu.cur[2] = vv >> 16; emu.cur[3] = vv & 0xffff;
	emu.fresh = true;
}
/* gs.c: no frame of the GPU scaler's is shown in these tests */
#include "gs_math.h"
static inline bool gs_shown_map(s32 *y0, u32 *step, u32 *out_h, u32 *src_h) { return false; }

#endif
