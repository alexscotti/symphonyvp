/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Host checks of src/tonemap/fbars_math.h (the bars of a tunnel frame, read
 * from memory) on synthetic luma. Built and run by tests/test_tonemap_logic.py. */
#include <stdio.h>
#include <string.h>
#include "linux/types.h"
#include "fbars_math.h"

static int fails;
#define CHECK(name, cond, ...) do { if (cond) printf("ok %s\n", name); \
	else { fails++; printf("FAIL %s: ", name); printf(__VA_ARGS__); printf("\n"); } } while (0)

static u32 W = 1920, H = 1080, px0, px1, py0, py1, sub[4];
static int sub_on, dark, soft;

static unsigned int luma(void *c, u32 x, u32 y)
{
	if (sub_on && x >= sub[0] && x < sub[1] && y >= sub[2] && y < sub[3])
		return 235;
	if (dark || x < px0 || x >= px1 || y < py0 || y >= py1)
		return 16;
	if (soft && (y == py0 || y == py1 - 1))		/* the border row: a few samples lit */
		return x % 400 < 12 ? 60 : 16;
	return 40 + (x * 7 + y * 3) % 150;
}

static int bars_are(u32 t, u32 b, u32 l, u32 r)
{
	u32 v[4] = { 0 };

	return fb_bars(luma, NULL, W, H, 4, 8, 28, v) && v[0] == t && v[1] == b && v[2] == l && v[3] == r;
}

int main(void)
{
	px0 = 0; px1 = 1920; py0 = 140; py1 = 940;
	CHECK("fb_letterbox", bars_are(140, 140, 0, 0), "");
	py0 = 280; py1 = 1080;				/* shifted down: all the black on top */
	CHECK("fb_shifted", bars_are(280, 0, 0, 0), "");
	py0 = 140; py1 = 940; sub_on = 1; sub[0] = 700; sub[1] = 1200; sub[2] = 1000; sub[3] = 1040;
	CHECK("fb_subtitle_in_bar", bars_are(140, 40, 0, 0), "");
	sub_on = 0;
	px0 = 240; px1 = 1680; py0 = 0; py1 = 1080;
	CHECK("fb_pillarbox", bars_are(0, 0, 240, 240), "");
	{
		/* the picture's edges: a film's lit along all of them; text on black along little */
		u32 v[4], e[4];

		px0 = 240; px1 = 1680; py0 = 0; py1 = 1080;
		fb_bars(luma, NULL, W, H, 4, 8, 28, v);
		fb_edges(luma, NULL, W, H, 4, 8, 28, v, e);
		CHECK("fb_edges_film", e[2] > 240 && e[3] > 240, "%u %u", e[2], e[3]);
		dark = 1; sub_on = 1; sub[0] = 700; sub[1] = 1200; sub[2] = 300; sub[3] = 700;	/* a block of text */
		fb_bars(luma, NULL, W, H, 4, 8, 28, v);
		fb_edges(luma, NULL, W, H, 4, 8, 28, v, e);
		CHECK("fb_edges_text", v[0] == 300 && e[0] > 0 && e[0] < 80, "top %u edge %u", v[0], e[0]);
		dark = 0; sub_on = 0;
	}
	{
		/* a soft border: the picture's first row hardly lit, the next ones all */
		u32 v[4], e[4];

		px0 = 0; px1 = 1920; py0 = 140; py1 = 940; soft = 1;
		fb_bars(luma, NULL, W, H, 4, 8, 28, v);
		fb_edges(luma, NULL, W, H, 4, 8, 28, v, e);
		CHECK("fb_edges_soft_border", v[0] == 140 && e[0] > 240 && e[1] > 240, "top %u edges %u %u", v[0], e[0], e[1]);
		soft = 0;
	}
	dark = 1;
	{
		u32 v[4];
		CHECK("fb_all_black", !fb_bars(luma, NULL, W, H, 4, 8, 28, v), "");
	}
	return fails != 0;
}
