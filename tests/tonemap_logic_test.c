/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Host checks of tonemap.ko's pure arithmetic (src/tonemap/capture_math.h).
 * Built and run by tests/test_tonemap_logic.py; prints one line per check,
 * "ok <name>" or "FAIL <name>: <why>". */
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include "capture_math.h"

static int fails;
#define CHECK(name, cond, ...) do { if (cond) printf("ok %s\n", name); \
	else { fails++; printf("FAIL %s: ", name); printf(__VA_ARGS__); printf("\n"); } } while (0)

/* the same conversion in real numbers */
static int bin_real(int y, int u, int v)
{
	double Y = (y - 16) * 299.0, Cb = (u - 128) * 293.0, Cr = (v - 128) * 293.0;
	double r = Y + Cr * 96639 / 65536, g = Y - Cb * 10784 / 65536 - Cr * 37444 / 65536, b = Y + Cb * 123299 / 65536;
	double m = fmax(r, fmax(g, b));
	return (int)(fmin(fmax(m, 0), 65535)) >> 9;
}

int main(void)
{
	long off = 0, n = 0;
	int worst = 0, wy = 0, wu = 0, wv = 0;

	for (int y = 16; y <= 235; y++)
		for (int u = 16; u <= 240; u++)
			for (int v = 16; v <= 240; v++) {
				int r, g, b, d;
				rgb_of(y, u, v, &r, &g, &b);
				d = abs((int)bin_of(r, g, b) - bin_real(y, u, v));
				n++;
				if (d > 1)
					off++;
				if (d > worst) { worst = d; wy = y; wu = u; wv = v; }
			}
	CHECK("rgb_every_legal_code", off == 0, "%ld of %ld codes more than 1 bin off (worst %d at %d,%d,%d)",
	      off, n, worst, wy, wu, wv);
	{
		int r, g, b;
		rgb_of(200, 60, 128, &r, &g, &b);
		CHECK("rgb_saturated_blue", bin_of(r, g, b) == 113, "bin %u", bin_of(r, g, b));
		rgb_of(210, 16, 146, &r, &g, &b);	/* yellow */
		CHECK("rgb_yellow", abs((int)bin_of(r, g, b) - bin_real(210, 16, 146)) <= 1,
		      "bin %u, real %d", bin_of(r, g, b), bin_real(210, 16, 146));
		rgb_of(81, 90, 240, &r, &g, &b);	/* red */
		CHECK("rgb_red", abs((int)bin_of(r, g, b) - bin_real(81, 90, 240)) <= 1, "bin %u, real %d",
		      bin_of(r, g, b), bin_real(81, 90, 240));
	}
	{	/* the tunnel's copy: 8-byte words, last byte first */
		CHECK("tun_at word 0", tun_at(0) == 7 && tun_at(7) == 0 && tun_at(3) == 4, "%u %u %u", tun_at(0), tun_at(7), tun_at(3));
		CHECK("tun_at word 1", tun_at(8) == 15 && tun_at(9) == 14 && tun_at(15) == 8, "%u %u %u", tun_at(8), tun_at(9), tun_at(15));
		CHECK("tun_at line end", tun_at(3839) == 3832, "%u", tun_at(3839));
		CHECK("tun_copy third", tun_copy_ok(3840, 1280, 3840), "3840 -> 1280 refused");
		CHECK("tun_copy quarter", !tun_copy_ok(4096, 1024, 3072) && !tun_copy_ok(3840, 960, 2880), "a quarter taken");
		CHECK("tun_copy shape", !tun_copy_ok(3840, 1280, 3832) && !tun_copy_ok(3840, 1280, 3844) &&
		      !tun_copy_ok(3, 1, 8) && !tun_copy_ok(0, 0, 0), "a short, unaligned or odd copy taken");
	}

	{
		u32 y0, y1, x0, x1;
		bar_rows(0, 0, 5000, 0, 3840, 2160, 960, 540, &y0, &y1, &x0, &x1);	/* bottom > frame */
		CHECK("bars_never_wrap", y0 <= y1 && y1 <= 540 && x0 <= x1 && x1 <= 960, "%u %u %u %u", y0, y1, x0, x1);
		bar_rows(280, 0, 280, 0, 3840, 2160, 960, 540, &y0, &y1, &x0, &x1);
		CHECK("bars_scaled", y0 == 70 && y1 == 470 && x0 == 0 && x1 == 960, "%u %u %u %u", y0, y1, x0, x1);
		bar_rows(9000, 9000, 9000, 9000, 3840, 2160, 960, 540, &y0, &y1, &x0, &x1);
		CHECK("bars_absurd_whole", y0 == 0 && y1 == 540 && x0 == 0 && x1 == 960, "%u %u %u %u", y0, y1, x0, x1);
		bar_rows(0, 0, 0, 0, 0, 0, 960, 540, &y0, &y1, &x0, &x1);
		CHECK("bars_unknown_frame", y0 == 0 && y1 == 540 && x0 == 0 && x1 == 960, "%u %u %u %u", y0, y1, x0, x1);
	}
	return fails != 0;
}
