/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Host checks of src/tonemap/gs_math.h (the GPU scaler's plan for a frame).
 * Built and run by tests/test_tonemap_logic.py. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "linux/types.h"
#include "gs_math.h"

static int fails;
#define CHECK(name, cond, ...) do { if (cond) printf("ok %s\n", name); \
	else { fails++; printf("FAIL %s: ", name); printf(__VA_ARGS__); printf("\n"); } } while (0)

int main(void)
{
	struct gs_plan p, q;
	int crop[4] = { 54, 96, 54, 96 }, win[4] = { 0, 0, 1920, 1080 };
	int none[4] = { 0, 0, 0, 0 };
	bool ok;

	/* the box's own test (2026-12-24): a 1080p frame cropped 5 % a side, shown whole screen */
	memset(&p, 0, sizeof(p));
	ok = gs_plan(1920, 1080, 4800, crop, win, GS_MODE_LINEAR, 1920, 1080, &p);
	CHECK("gs_crop_taller", ok && p.out_w == 1920 && p.out_h == 1080 && p.out_stride == 4800 &&
	      p.step == (972u << 16) / 1080 && p.crop[0] == 0 && p.crop[1] == 96 && p.crop[2] == 0 && p.crop[3] == 96 &&
	      p.win[0] == 0 && p.win[1] == 0 && p.win[2] == 1920 && p.win[3] == 1080 && p.mode == GS_MODE_LINEAR,
	      "ok %d out %ux%u step %u", ok, p.out_w, p.out_h, p.step);
	/* out line 0's centre: source line 54 + 0.45 - 0.5 */
	CHECK("gs_first_line", ok && abs(p.y0 - (int)(53.95 * 65536)) <= 2, "y0 %d", p.y0);
	/* the last out line's centre is as far above the crop's end */
	{
		double last = p.y0 / 65536.0 + 1079 * (p.step / 65536.0);
		CHECK("gs_last_line", last > 1025.03 && last < 1025.07, "last %f", last);
	}
	/* shown at its own size, or made smaller: the video layer's */
	CHECK("gs_same_size", !gs_plan(1920, 1080, 4800, none, win, GS_MODE_LINEAR, 1920, 1080, &q), "taken");
	{
		int small[4] = { 0, 0, 1920, 540 };
		CHECK("gs_smaller", !gs_plan(1920, 1080, 4800, none, small, GS_MODE_LINEAR, 1920, 1080, &q), "taken");
	}
	/* a stretch that is not linear (panorama), a crop that leaves nothing */
	CHECK("gs_nonlinear", !gs_plan(1920, 1080, 4800, crop, win, 4, 1920, 1080, &q), "taken");
	{
		int all[4] = { 540, 0, 530, 0 };
		CHECK("gs_no_picture", !gs_plan(1920, 1080, 4800, all, win, GS_MODE_LINEAR, 1920, 1080, &q), "taken");
	}
	/* a 2160p frame on a 17:9 panel: the window is taller than the screen
	 * (2304 lines at y -72): only the lines on the screen are made */
	{
		int w17[4] = { 0, -72, 4096, 2304 };
		double first, last;

		ok = gs_plan(3840, 2160, 9600, none, w17, GS_MODE_LINEAR, 4096, 2160, &p);
		first = p.y0 / 65536.0;
		last = first + 2159 * (p.step / 65536.0);
		CHECK("gs_window_past_the_screen", ok && p.out_h == 2160 && p.win[1] == 0 && p.win[3] == 2160 &&
		      p.win[0] == 0 && p.win[2] == 4096 && first > 67.4 && first < 67.6 && last > 2091.4 && last < 2091.6,
		      "ok %d out_h %u win %d %d first %f last %f", ok, p.out_h, p.win[1], p.win[3], first, last);
		/* the time: 24 and 25 frames a second fit, 30 and 60 do not */
		CHECK("gs_2160p24_fits", gs_fits(3840, &p, 4004) && gs_fits(3840, &p, 3840), "cost %u us", gs_cost_us(3840, &p));
		CHECK("gs_2160p30_does_not", !gs_fits(3840, &p, 3200) && !gs_fits(3840, &p, 1600), "cost %u us", gs_cost_us(3840, &p));
		CHECK("gs_rate_unknown_taken", gs_fits(3840, &p, 0), "refused");
	}
	/* 1080p at 60: the crop test, and made 2160 lines tall for a 17:9 panel */
	{
		int w17[4] = { 0, 0, 4096, 2160 };

		gs_plan(1920, 1080, 4800, crop, win, GS_MODE_LINEAR, 1920, 1080, &p);
		CHECK("gs_1080p60_fits", gs_fits(1920, &p, 1600), "cost %u us", gs_cost_us(1920, &p));
		ok = gs_plan(1920, 1080, 4800, none, w17, GS_MODE_LINEAR, 4096, 2160, &p);
		CHECK("gs_1080p60_doubled_fits", ok && p.out_h == 2160 && gs_fits(1920, &p, 1600), "ok %d cost %u us", ok,
		      gs_cost_us(1920, &p));
	}
	/* an odd count of lines on the screen: an even one is made */
	{
		int odd[4] = { 0, 1, 1920, 1079 }, top[4] = { 100, 0, 100, 0 };

		ok = gs_plan(1920, 1080, 4800, top, odd, GS_MODE_LINEAR, 1920, 1080, &p);
		CHECK("gs_even_lines", ok && p.out_h == 1078 && p.win[3] == 1078, "ok %d out_h %u", ok, p.out_h);
	}
	/* bars found on an out frame, in the captured frame's lines: the crop test's
	 * plan (54 lines cropped top and bottom of 1080, shown 1080 tall) with no
	 * bars is the crop itself; 100 out lines of bar at the top are 90 more */
	{
		u32 t = 0, b = 0;

		gs_plan(1920, 1080, 4800, crop, win, GS_MODE_LINEAR, 1920, 1080, &p);
		gs_bars_to_source(p.y0, p.step, p.out_h, 1080, &t, &b);
		CHECK("gs_bars_crop", t == 54 && b == 54, "%u %u", t, b);
		t = 100; b = 0;
		gs_bars_to_source(p.y0, p.step, p.out_h, 1080, &t, &b);
		CHECK("gs_bars_top", t == 144 && b == 54, "%u %u", t, b);
		t = 0; b = 5000;
		gs_bars_to_source(p.y0, p.step, p.out_h, 1080, &t, &b);
		CHECK("gs_bars_absurd", t <= 1080 && b <= 1080 && t + b <= 1080, "%u %u", t, b);
	}
	/* the pause after a late frame: it doubles while they keep coming, and starts over after a calm */
	CHECK("gs_pause", gs_next_pause(0, 0) == 1000 && gs_next_pause(1000, 500) == 2000 &&
	      gs_next_pause(16000, 0) == 32000 && gs_next_pause(32000, 9000) == 32000 &&
	      gs_next_pause(32000, 10001) == 1000, "wrong");
	return fails != 0;
}
