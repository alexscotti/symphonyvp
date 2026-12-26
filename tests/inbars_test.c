/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Host checks of tonemap.ko's input bar search (src/tonemap/inbars.h) against
 * an emulation of vdin0's luma histogram as measured on the Cube: a window
 * "hs he vs ve" counts columns hs..he-1 and rows vs..ve-1; the frame counted
 * while the window is written is a mixture (a count matching neither); the
 * bins are counts >> (3 + pow). Built and run by tests/test_tonemap_logic.py;
 * one line per check, "ok <name>" or "FAIL <name>: <why>". */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "linux/types.h"
typedef unsigned int uint;
#define READ_ONCE(x) (x)
#define scnprintf(buf, n, ...) ({ int _r = snprintf(buf, n, __VA_ARGS__); \
	_r < 0 ? 0 : _r >= (int)(n) ? (int)(n) - 1 : _r; })

static struct {
	u32 w[4];			/* the window counted */
	bool written;			/* a write since the last frame */
} emu;

static void inbars_window(u32 hs, u32 he, u32 vs, u32 ve)
{
	emu.w[0] = hs; emu.w[1] = he; emu.w[2] = vs; emu.w[3] = ve;
	emu.written = true;
}

#include "inbars.h"

static int fails;
#define CHECK(name, cond, ...) do { if (cond) printf("ok %s\n", name); \
	else { fails++; printf("FAIL %s: ", name); printf(__VA_ARGS__); printf("\n"); } } while (0)

/* the picture: lit inside [px0,px1) x [py0,py1), black elsewhere; a lit
 * subtitle box sub (x0 x1 y0 y1) when sub_on; all black when dark */
static u32 W = 1920, H = 1080, px0, px1, py0, py1;
static u32 sub[4];
static bool sub_on, dark;

static u32 overlap(u32 a0, u32 a1, u32 b0, u32 b1)
{
	u32 lo = a0 > b0 ? a0 : b0, hi = a1 < b1 ? a1 : b1;

	return hi > lo ? hi - lo : 0;
}

static void frame(void)
{
	unsigned short bins[64] = { 0 };
	u32 area = (emu.w[1] - emu.w[0]) * (emu.w[3] - emu.w[2]), lit = 0, pow = 0, rec = 0xffff << 3, pix;

	while (area > rec && pow < 3) {
		pow++;
		rec <<= 1;
	}
	if (!dark) {
		lit = overlap(emu.w[0], emu.w[1], px0, px1) * overlap(emu.w[2], emu.w[3], py0, py1);
		if (sub_on)
			lit += overlap(emu.w[0], emu.w[1], sub[0], sub[1]) * overlap(emu.w[2], emu.w[3], sub[2], sub[3]);
	}
	bins[40] = (unsigned short)(lit >> (3 + pow));
	bins[4] = (unsigned short)((area - lit) >> (3 + pow));
	pix = emu.written ? area + 7 : area;	/* the frame counted across the write */
	emu.written = false;
	inbars_frame(W, H, true, pix, bins);
}

static void run(int n)
{
	for (int i = 0; i < n; i++)
		frame();
}

static void picture(u32 x0, u32 x1, u32 y0, u32 y1)
{
	px0 = x0; px1 = x1; py0 = y0; py1 = y1;
}

static bool bars_are(u32 t, u32 b, u32 l, u32 r)
{
	unsigned int bt, bb, bl, br, w, h;

	return sscanf(in_bars, "%u %u %u %u %ux%u", &bt, &bb, &bl, &br, &w, &h) == 6 &&
	       bt == t && bb == b && bl == l && br == r && w == W && h == H;
}

int main(void)
{
	unsigned int c;

	/* 2.40 in 1080: 140 rows each side */
	picture(0, 1920, 140, 940);
	run(400);
	CHECK("letterbox", bars_are(140, 139, 0, 0) && !strncmp(in_state, "found", 5),
	      "bars \"%s\" state \"%s\"", in_bars, in_state);
	c = in_cycles;
	run(60);
	CHECK("held_bars_cheap", in_cycles >= c + 2, "cycles %u -> %u in 60 frames", c, in_cycles);

	/* a subtitle in the bottom bar: that bar measured short, the top not */
	sub_on = true; sub[0] = 600; sub[1] = 1300; sub[2] = 980; sub[3] = 1030;
	run(200);
	CHECK("subtitle_bottom_only", bars_are(140, 49, 0, 0), "bars \"%s\"", in_bars);
	sub_on = false;

	/* opens up to 16:9: the bars go at once */
	picture(0, 1920, 0, 1080);
	run(200);
	CHECK("opens_up", bars_are(0, 0, 0, 0), "bars \"%s\"", in_bars);

	/* 4:3 pillarbox */
	picture(240, 1680, 0, 1080);
	run(400);
	CHECK("pillarbox", bars_are(0, 0, 240, 239), "bars \"%s\"", in_bars);

	/* a black frame: kept, state black */
	dark = true;
	run(40);
	CHECK("black_frame", !strncmp(in_state, "black", 5) && bars_are(0, 0, 240, 239),
	      "state \"%s\" bars \"%s\"", in_state, in_bars);
	dark = false;
	run(100);
	CHECK("after_black", !strncmp(in_state, "found", 5), "state \"%s\"", in_state);

	/* a new frame size starts again */
	W = 3840; H = 2160;
	picture(0, 3840, 280, 1880);
	run(600);
	CHECK("new_size", bars_are(280, 279, 0, 0), "bars \"%s\"", in_bars);

	/* frame packed 3D, 1080p: 2.40 in each eye (138 rows a side), the second
	 * eye after the 45-line space. Searched in the first eye, at its size. */
	{
		u32 eye = ib_eye(1080, 2205);

		W = 1920; H = eye;
		picture(0, 1920, 138, 942);
		sub_on = true; sub[0] = 0; sub[1] = 1920; sub[2] = 1125 + 138; sub[3] = 1125 + 942;
		run(600);
		CHECK("frame_packed_first_eye", eye == 1080 && bars_are(138, 137, 0, 0) && !strncmp(in_state, "found 1920x1080", 15),
		      "eye %u bars \"%s\" state \"%s\"", eye, in_bars, in_state);
		CHECK("frame_packed_sizes", ib_eye(720, 1470) == 720 && ib_eye(576, 1201) == 576 && ib_eye(480, 1005) == 480,
		      "eye heights");
		/* not told (0), a 2D frame with an eye left from the input before, a
		 * frame of the packed height nobody called packed */
		CHECK("frame_packed_only_when_told", !ib_eye(0, 2205) && !ib_eye(1080, 1080) && !ib_eye(480, 1080) &&
		      !ib_eye(1080, 2160) && !ib_eye(720, 2205), "ib_eye");
		sub_on = false;
	}

	/* a window never counted: written again, nothing taken from it */
	{
		unsigned long st = ib.stale, tk = ib.taken;

		for (int i = 0; i < 40; i++) {
			emu.written = true;	/* every frame counted across a write */
			frame();
		}
		CHECK("never_counted", ib.taken == tk && ib.stale > st, "taken %lu->%lu stale %lu->%lu",
		      tk, ib.taken, st, ib.stale);
	}

	/* off: no window written */
	in_search = 0;
	run(2);
	emu.written = false;
	run(20);
	CHECK("off", !emu.written && !strcmp(in_state, "off") && in_bars[0] == 0, "state \"%s\"", in_state);
	return fails != 0;
}
