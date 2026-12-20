/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Host checks of tonemap.ko's measurement window (src/tonemap/window.h)
 * against an emulation of kernel patch 0003 (tonemap_host/window_shim.h) and
 * a picture with black bars. Built and run by tests/test_tonemap_logic.py;
 * one line per check, "ok <name>" or "FAIL <name>: <why>". */
#include <stdlib.h>
#include "window_shim.h"
#include "window.h"

static int fails;
#define CHECK(name, cond, ...) do { if (cond) printf("ok %s\n", name); \
	else { fails++; printf("FAIL %s: ", name); printf(__VA_ARGS__); printf("\n"); } } while (0)

/* the picture as shown (the crop already off): black bars in shown pixels */
static u32 bar_t, bar_b, bar_l, bar_r;

/* one frame: get_hist, then the module's hook; 1 when it published */
static int step(void)
{
	int hist[VP_TM_BINS] = { 0 };
	u32 x0 = emu.cur[0], x1 = emu.cur[1], y0 = emu.cur[2], y1 = emu.cur[3], lit = 0, all;
	u32 px0 = bar_l, px1 = emu.w - 1 - bar_r, py0 = bar_t, py1 = emu.h - 1 - bar_b;

	emu_get_hist();
	x0 = emu.cur[0]; x1 = emu.cur[1]; y0 = emu.cur[2]; y1 = emu.cur[3];
	all = (x1 - x0 + 1) * (y1 - y0 + 1);
	if (max(x0, px0) <= min(x1, px1) && max(y0, py0) <= min(y1, py1))
		lit = (min(x1, px1) - max(x0, px0) + 1) * (min(y1, py1) - max(y0, py0) + 1);
	hist[64] = (int)lit;
	hist[0] = (int)(all - lit);
	return measure_window(hist, all);
}

/* frames until one is published (n at most); -1 if none */
static int until_published(int n)
{
	for (int i = 0; i < n; i++)
		if (step())
			return i;
	return -1;
}

static void reset(u32 w, u32 h)
{
	memset(&emu, 0, sizeof(emu));
	memset(&lb, 0, sizeof(lb));
	emu.w = w; emu.h = h;
	bar_t = bar_b = bar_l = bar_r = 0;
	window_mode = 1;
	crop[0] = crop_seen[0] = 0;
	crop_t = crop_l = crop_b = crop_r = 0;
	flip = false;
}

static void settle(int frames)
{
	for (int i = 0; i < frames; i++)
		step();
}

int main(void)
{
	u32 t, l, b, r, fw, fh;

	/* K2: a frame that grows is learned again */
	reset(1920, 1080);
	settle(400);
	emu.w = 3840; emu.h = 2160;
	{
		int n = until_published(10), i;
		for (i = 0; i < 20 && !(lb.w == 3840 && lb.h == 2160 && n >= 0); i++)
			n = until_published(10);
		CHECK("frame_grows", lb.w == 3840 && lb.h == 2160 && n >= 0, "learned %ux%u, published after %d", lb.w, lb.h, n);
	}

	/* K3: a probe in flight when the frame shrinks */
	reset(3840, 2160);
	bar_t = bar_b = 280;
	settle(1500);
	CHECK("bars_found", lb.top >= 270 && lb.top <= 280 && lb.searching == P_NONE, "top %u searching %d", lb.top, lb.searching);
	{
		int i;
		for (i = 0; i < 400 && lb.probe == P_NONE; i++)
			step();
		emu.w = 1920; emu.h = 1080; bar_t = bar_b = 140;
		int n = until_published(RELEARN_AFTER + 60);
		CHECK("probe_then_shrink", n >= 0, "nothing published within %d frames (why %s)", RELEARN_AFTER + 60, window_state);
	}

	/* K4: bars with the search from the bottom (crop top > crop bottom) */
	reset(3840, 2160 - 280);
	strcpy(crop, "280 0 0 0");
	bar_b = 280;
	settle(1500);
	tm_bars(&t, &l, &b, &r, &fw, &fh);
	{
		unsigned int bt = 0, bb = 0, bl = 0, br = 0;
		sscanf(bars, "%u %u %u %u", &bt, &bb, &bl, &br);
		CHECK("flip_bars", t == bt && b == bb && t == 280 && b >= 270 && b <= 280,
		      "tm_bars t %u b %u; bars \"%s\"", t, b, bars);
	}

	/* K5: no stale bars once the window mode leaves them */
	reset(3840, 2160);
	bar_t = bar_b = 280;
	settle(1500);
	window_mode = 0;
	step();
	tm_bars(&t, &l, &b, &r, &fw, &fh);
	CHECK("mode0_no_bars", t == 0 && b == 0 && l == 0 && r == 0, "%u %u %u %u", t, b, l, r);
	window_mode = 1;
	settle(1500);
	tm_bars(&t, &l, &b, &r, &fw, &fh);
	CHECK("mode1_bars_again", t >= 270 && t <= 280, "top %u", t);
	strcpy(window, "0 99 0 99");
	window_mode = 3;
	settle(5);
	tm_bars(&t, &l, &b, &r, &fw, &fh);
	CHECK("mode3_no_bars", t == 0 && b == 0, "%u %u", t, b);

	/* mode 4: the bars found and reported, the whole frame measured */
	reset(3840, 2160);
	bar_t = bar_b = 280;
	window_mode = 4;
	settle(1500);
	{
		unsigned int bt = 0, bb = 0, bl = 9, br = 9, w = 0, h = 0;
		int n;

		sscanf(bars, "%u %u %u %u", &bt, &bb, &bl, &br);
		CHECK("mode4_bars_found", bt >= 270 && bt <= 280 && bb == bt && bl == 0 && br == 0 &&
		      sscanf(bars_state, "found %ux%u", &w, &h) == 2 && w == 3840 && h == 2160,
		      "bars \"%s\" state \"%s\"", bars, bars_state);
		for (n = 0; n < 100 && (lb.probe != P_NONE || !step()); n++)
			;
		CHECK("mode4_whole_frame_measured", !strcmp(picture, "0 3839 0 2159"), "picture \"%s\"", picture);
		tm_bars(&t, &l, &b, &r, &fw, &fh);
		CHECK("mode4_capture_whole", t == 0 && b == 0 && l == 0 && r == 0 && fw == 0, "%u %u %u %u", t, b, l, r);
	}

	/* K10a: from a manual window back to bars: the frame, not the window, is learned */
	window_mode = 1;
	{
		bool partial = false;
		for (int i = 0; i < 30; i++) {
			step();
			if (lb.w && lb.w != 3840)
				partial = true;
		}
		CHECK("manual_then_bars", !partial && lb.w == 3840, "learned %ux%u", lb.w, lb.h);
	}
	/* bars the picture names itself: taken at once, checked as found ones are */
	reset(3840, 2160);
	bar_t = bar_b = 280;
	settle(3);			/* the frame learned, the search hardly begun */
	bars_given(0, 0, 280, 280, 3840, 2160);
	{
		int n = until_published(6);
		tm_bars(&t, &l, &b, &r, &fw, &fh);
		CHECK("given_at_once", n >= 0 && t == 280 && b == 280 && l == 0 && r == 0 && lb.searching == P_NONE,
		      "published after %d, bars %u %u %u %u, searching %d", n, t, b, l, r, lb.searching);
		int pub = 0;
		for (int i = 0; i < 480; i++) {		/* 20 s: the checks agree, nothing is searched again */
			bars_given(0, 0, 280, 280, 3840, 2160);
			pub += step();
		}
		tm_bars(&t, &l, &b, &r, &fw, &fh);
		CHECK("given_stays", t == 280 && b == 280 && lb.searching == P_NONE && pub > 400, "bars %u %u, searching %d, published %d of 480", t, b, lb.searching, pub);
	}
	/* a wrong one (the picture is taller than named): the checks find picture
	 * inside the bar and the search takes over; the same wrong value is not taken again */
	reset(3840, 2160);
	bar_t = bar_b = 140;
	settle(3);
	for (int i = 0; i < 3000; i++) {
		bars_given(0, 0, 280, 280, 3840, 2160);
		step();
	}
	tm_bars(&t, &l, &b, &r, &fw, &fh);
	CHECK("given_wrong_corrected", t >= 130 && t <= 140 && lb.searching == P_NONE, "top %u searching %d", t, lb.searching);
	/* the picture names new bars (another shot's): taken at once again */
	bar_t = bar_b = 0;
	bars_given(0, 0, 0, 0, 3840, 2160);
	step(); step(); step();
	tm_bars(&t, &l, &b, &r, &fw, &fh);
	CHECK("given_changes", t == 0 && b == 0, "bars %u %u", t, b);
	/* not taken: uneven bars, a crop, absurd ones; the search finds them */
	reset(3840, 2160);
	bar_t = bar_b = 280;
	settle(3);
	bars_given(0, 0, 100, 280, 3840, 2160);
	CHECK("given_uneven_left_to_search", lb.top == 0 && lb.searching != P_NONE, "top %u searching %d", lb.top, lb.searching);
	bars_given(0, 0, 900, 900, 3840, 2160);
	CHECK("given_absurd_left_to_search", lb.top == 0, "top %u", lb.top);
	settle(1500);
	tm_bars(&t, &l, &b, &r, &fw, &fh);
	CHECK("given_refused_then_found", t >= 270 && t <= 280, "top %u", t);
	reset(3840, 2160 - 280);
	strcpy(crop, "280 0 0 0");
	bar_b = 280;
	settle(3);
	bars_given(0, 0, 280, 280, 3840, 2160);
	CHECK("given_with_crop_left_to_search", lb.top == 0, "top %u", lb.top);
	/* the bars are named in the source's frame, the window is in the output's:
	 * a 2160p picture's 276 rows shown at 1080p are 138 */
	reset(1920, 1080);
	bar_t = bar_b = 138;
	settle(3);
	bars_given(0, 0, 276, 276, 3840, 2160);
	{
		int n = until_published(6), pub = 0;

		tm_bars(&t, &l, &b, &r, &fw, &fh);
		CHECK("given_scaled_to_output", n >= 0 && t == 138 && b == 138 && lb.searching == P_NONE,
		      "published after %d, bars %u %u, searching %d", n, t, b, lb.searching);
		for (int i = 0; i < 480; i++) {		/* the checks agree: not searched again */
			bars_given(0, 0, 276, 276, 3840, 2160);
			pub += step();
		}
		tm_bars(&t, &l, &b, &r, &fw, &fh);
		CHECK("given_scaled_stays", t == 138 && b == 138 && lb.searching == P_NONE && pub > 400,
		      "bars %u %u, searching %d, published %d of 480", t, b, lb.searching, pub);
	}
	/* a pillarbox the same way, and a frame of unknown size left to the search */
	reset(1920, 1080);
	bar_l = bar_r = 240;
	settle(3);
	bars_given(480, 480, 0, 0, 3840, 2160);
	CHECK("given_scaled_columns", lb.left == 240 && lb.searching == P_NONE, "left %u searching %d", lb.left, lb.searching);
	reset(1920, 1080);
	bar_t = bar_b = 138;
	settle(3);
	bars_given(0, 0, 138, 138, 0, 0);
	CHECK("given_no_size_left_to_search", lb.top == 0 && lb.searching != P_NONE, "top %u searching %d", lb.top, lb.searching);
	return fails != 0;
}
