/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Host checks of vpin's pure decisions (src/vpin/logic.h). Built and run by
 * tests/test_vpin_logic.py; one line per check, "ok <name>" or
 * "FAIL <name>: <why>". */
#include <stdlib.h>
#include <math.h>
#include "logic.h"

static int fails;
#define CHECK(name, cond, ...) do { if (cond) printf("ok %s\n", name); \
	else { fails++; printf("FAIL %s: ", name); printf(__VA_ARGS__); printf("\n"); } } while (0)

static int first_rate(const int *samples, int n)
{
	for (int i = 3; i <= n; i++) {
		int rate = lock_rate(samples, i, 0);
		if (rate)
			return rate;
	}
	return 0;
}

int main(void)
{
	{	/* rate classes */
		static const int in[] = { 2397, 2398, 2400, 2500, 2997, 3000, 5000, 5994, 6000, 11988 };
		static const int rate[] = { 24, 24, 24, 25, 30, 30, 50, 60, 60, 60 };
		static const int frac[] = { 1, 1, 0, 0, 1, 0, 0, 1, 0, 0 };
		int bad = -1;
		for (int i = 0; i < 10; i++) {
			int f, r = rate_class(in[i], &f);
			if (r != rate[i] || f != frac[i])
				bad = i;
		}
		CHECK("rate_class", bad < 0, "%d", bad >= 0 ? in[bad] : 0);
	}
	{	/* a 60.00 source reads 5998 and 5999 (measured): 60, not 59.94; lone low readings */
		int f1, f2, f3;
		rate_class(5998, &f1); rate_class(5999, &f2); rate_class(5994, &f3);
		CHECK("rate_60_not_fractional", !f1 && !f2 && f3, "%d %d %d", f1, f2, f3);
		CHECK("median3", median3(5998, 5987, 5999) == 5998 && median3(5987, 5999, 5998) == 5998 &&
		      median3(5994, 5994, 5980) == 5994, "%d", median3(5998, 5987, 5999));
		struct rate_watch w;
		static const int seq[] = { 5998, 5999, 5998, 5987, 5999, 5998, 5999, 5988, 5998, 5999, 5999, 5998 };
		int n = 0;
		rate_watch_start(&w, 5998, 1080);
		for (int i = 0; i < 12; i++)
			n += rate_watch_step(&w, seq[i], 1080);
		CHECK("rate_watch_measured_60", n == 0, "%d restarts", n);
	}
	{	/* frame packing layouts: the second eye's first line, the packed total */
		static const int vd[] = { 1080, 720, 576, 480 }, vt[] = { 1125, 750, 625, 525 };
		static const int eye2[] = { 1125, 750, 625, 525 }, total[] = { 2205, 1470, 1201, 1005 };
		int bad = -1;
		for (int i = 0; i < 4; i++) {
			int e, g;
			fp_layout(vd[i], vt[i], &e, &g);
			if (e + g != eye2[i] || 2 * e + g != total[i])
				bad = i;
		}
		CHECK("fp_layout", bad < 0, "%d", bad >= 0 ? vd[bad] : 0);
	}
	{	/* the transmitter's colour depth */
		char a[16];
		int ok = tx_attr_string(8, 0, "1080p24hz", a, sizeof(a)) && !strcmp(a, "444,8bit");
		ok = ok && tx_attr_string(10, 0, "1080p24hz", a, sizeof(a)) && !strcmp(a, "444,10bit");
		ok = ok && tx_attr_string(12, 0, "2160p60hz", a, sizeof(a)) && !strcmp(a, "422,12bit");
		ok = ok && tx_attr_string(10, 0, "2160p50hz", a, sizeof(a)) && !strcmp(a, "422,12bit");
		ok = ok && tx_attr_string(10, 0, "2160p24hz", a, sizeof(a)) && !strcmp(a, "444,10bit");
		CHECK("tx_attr_depths", ok, "%s", a);
		/* 4:2:2 asked for: 4:2:2 at the link's 12 bits, whatever the depth and mode */
		ok = tx_attr_string(0, 1, "2160p24hz", a, sizeof(a)) && !strcmp(a, "422,12bit");
		ok = ok && tx_attr_string(8, 1, "1080p24hz", a, sizeof(a)) && !strcmp(a, "422,12bit");
		ok = ok && tx_attr_string(12, 1, "2160p24hz", a, sizeof(a)) && !strcmp(a, "422,12bit");
		ok = ok && tx_attr_string(10, 1, "2160p60hz", a, sizeof(a)) && !strcmp(a, "422,12bit");
		CHECK("tx_attr_422", ok, "%s", a);
		int asked = tx_attr_string(0, 0, "2160p24hz", a, sizeof(a));
		CHECK("tx_attr_automatic", !asked && !strcmp(a, "\n"), "asked %d, '%s' (a write of length 0 never reaches the driver)", asked, a);
	}
	{	/* Bypass: the output in the input's own format */
		char a[16];
		int ok = tx_attr_input(1, 8, "2160p24hz", a, sizeof(a)) && !strcmp(a, "422,12bit");
		ok = ok && tx_attr_input(0, 8, "1080p60hz", a, sizeof(a)) && !strcmp(a, "444,8bit");
		ok = ok && tx_attr_input(2, 10, "2160p24hz", a, sizeof(a)) && !strcmp(a, "444,10bit");
		ok = ok && tx_attr_input(3, 10, "2160p60hz", a, sizeof(a)) && !strcmp(a, "420,10bit");
		ok = ok && tx_attr_input(3, 8, "1080p60hz", a, sizeof(a)) && !strcmp(a, "444,8bit");
		ok = ok && !tx_attr_input(-1, 0, "1080p60hz", a, sizeof(a)) && !strcmp(a, "\n");
		CHECK("tx_attr_input", ok, "%s", a);
		CHECK("bypass_key", !bypass_key(0, 2, 8) && bypass_key(1, 2, 8) && bypass_key(1, 2, 8) == bypass_key(1, 0, 8) &&
		      bypass_key(1, 2, 8) != bypass_key(1, 2, 10) && bypass_key(1, 1, 8) == bypass_key(1, 1, 12) &&
		      bypass_key(1, 1, 12) != bypass_key(1, 2, 12) && bypass_key(1, -1, 0), "%d", bypass_key(1, 2, 8));
		CHECK("exact_input", exact_input(1, 0) && !exact_input(1, 1) && !exact_input(0, 0) && !exact_input(0, 1), "%d", 0);
		CHECK("keep_444", keep_444(1, 0, 1080, 0, 0) && keep_444(1, 2, 1080, 0, 0) && keep_444(1, 2, 2160, 0, 0) &&
		      !keep_444(1, 1, 1080, 0, 0) && !keep_444(1, 3, 2160, 0, 0) && !keep_444(0, 0, 1080, 0, 0) &&
		      !keep_444(1, 2, 2205, 1080, 0) && !keep_444(1, 2, 540, 0, 1), "%d", 0);
		CHECK("deep_444", deep_444(1, 10, 2160) && deep_444(1, 12, 2160) && !deep_444(1, 8, 2160) &&
		      !deep_444(1, 12, 1080) && !deep_444(0, 12, 2160), "%d", 0);
		CHECK("raw_input", raw_input(1, 3, 1, 0, 0) && raw_input(1, 1, 0, 1, 1) && !raw_input(1, 1, 0, 1, 0) &&
		      !raw_input(1, 1, 0, 0, 1) && !raw_input(1, 2, 2, 1, 1) && !raw_input(0, 3, 2, 1, 1), "%d", 0);
		CHECK("attr_cs", attr_cs("rgb,8bit") == 0 && attr_cs("422,12bit") == 1 && attr_cs("444,10bit") == 2 &&
		      attr_cs("420,10bit") == 3 && attr_cs("\n") == -1 && attr_cs("10bit") == -1, "%d", attr_cs("\n"));
		CHECK("told_cs", told_cs(2, 1) == 0 && told_cs(2, 0) == 2 && told_cs(1, 1) == 1 && told_cs(-1, 1) == -1, "%d", 0);
		CHECK("pass_lldv", pass_lldv(1, 1, 1, 3) && pass_lldv(1, 1, 0, 2) && !pass_lldv(2, 1, 1, 3) &&
		      !pass_lldv(1, 0, 1, 3) && !pass_lldv(1, 1, -1, 3) && !pass_lldv(1, 1, 1, 1), "%d", 0);
		CHECK("out_wide", out_wide(0, 1, 1920, 1080) && !out_wide(0, 0, 4096, 2160) && !out_wide(1, 1, 3840, 2160) &&
		      out_wide(1, 0, 4096, 2160) && !out_wide(0, -1, 4096, 2160), "%d", 0);
		CHECK("whole_frames", whole_frames(1, 0, 100) && !whole_frames(0, 0, 100) && whole_frames(0, 98, 100) &&
		      !whole_frames(0, 90, 100), "%d", 0);
	}
	{	/* the old menu cleared on a smaller buffer: nothing past it */
		enum { W = 1920, H = 1080, P = W * 4, GUARD = 4096 };
		uint8_t *buf = malloc((size_t)P * H + GUARD);
		memset(buf, 0xab, (size_t)P * H + GUARD);
		osd_clear(buf, P, W, H, 0, 100, 3840, 2000);
		int touched = 0;
		for (int i = 0; i < GUARD; i++)
			touched |= buf[(size_t)P * H + i] != 0xab;
		CHECK("osd_clear_clipped", !touched && buf[(size_t)P * 100] == 0 && buf[(size_t)P * 99] == 0xab,
		      "guard bytes touched %d", touched);
		free(buf);
	}
	{	/* the light timing patch: filled inside its rectangle and the buffer only */
		enum { W = 16, H = 8 };
		uint32_t buf[W * (H + 1)];
		int in = 0, out = 0;

		memset(buf, 0, sizeof(buf));
		osd_fill((uint8_t *)buf, W * 4, W, H, 12, 5, 20, 20, 0xff0000ffu);
		for (int i = 0; i < W * (H + 1); i++) {
			int inside = i % W >= 12 && i / W >= 5 && i / W < H;
			in += inside && buf[i] == 0xff0000ffu;
			out += !inside && buf[i] != 0;
		}
		CHECK("osd_fill_clipped", in == 4 * 3 && !out, "%d inside, %d outside", in, out);
		long due = flip_sleep_ns(100.015, 100.0, 0.020);
		CHECK("flip_in_this_wait", due > 14900000 && due < 15100000, "%ld", due);
		CHECK("flip_past_is_now", flip_sleep_ns(99.0, 100.0, 0.020) == 0, "%ld", flip_sleep_ns(99.0, 100.0, 0.020));
		CHECK("flip_later", flip_sleep_ns(100.5, 100.0, 0.020) == -1, "%ld", flip_sleep_ns(100.5, 100.0, 0.020));
	}
	{
		int dip[] = {2394, 2394, 2394, 2399};
		int film[] = {2394, 2397, 2398, 2397, 2398, 2397};
		int mixed[] = {6000, 2394, 0, 2400};
		int rising[] = {2394, 2397, 2398, 2400};
		int slow[] = {2394, 2397, 2398, 2398, 2398, 2400};
		int low[] = {2396, 2396, 2396, 2396, 2396, 2396};
		int ub820[] = {2396, 2392, 2396, 2396, 2397, 2396};
		int ramp[] = {2396, 2397, 2398, 2398, 2398, 2399};
		int weak[] = {2396, 0, -1, 2392, 0, 2394};
		int pair[] = {2396, 0, 2397, -1, 0, 0};
		int repeated[] = {2396, 2396, 0, 0, 0, 0};
		int dips[] = {2394, 2394, 2394, 2394, 2394, 2394};
		int partial[] = {5994, 0, -1, 0, 0, 0};
		int stable[] = {2398, 2397, 2398};
		int missing[] = {2394, 0, 0};
		int whole[] = {2397, 2400, 2398};
		int other[] = {5994, 5993, 5994};
		CHECK("lock_dip", !first_rate(dip, 3) && first_rate(dip, 4) == 2399,
		      "%d", first_rate(dip, 3));
		CHECK("lock_missing", !first_rate(missing, 3), "%d", first_rate(missing, 3));
		CHECK("lock_film", first_rate(film, 3) == 0 && first_rate(film, 6) == 2397 &&
		      first_rate(stable, 3) == 2397, "%d", first_rate(film, 3));
		CHECK("lock_mixed", !first_rate(mixed, 3) && first_rate(mixed, 4) == 2400,
		      "%d", first_rate(mixed, 3));
		CHECK("lock_rising", !first_rate(rising, 3) && first_rate(rising, 4) == 2400,
		      "%d", first_rate(rising, 3));
		CHECK("lock_slow", !first_rate(slow, 5) && first_rate(slow, 6) == 2400,
		      "%d", first_rate(slow, 6));
		CHECK("lock_partial", first_rate(partial, 6) == 5994, "%d", first_rate(partial, 6));
		CHECK("lock_ub820", first_rate(low, 6) == 2397 && first_rate(ub820, 6) == 2397 &&
		      !first_rate(pair, 5) && first_rate(pair, 6) == 2397 &&
		      !first_rate(repeated, 5) && first_rate(repeated, 6) == 2397 &&
		      !first_rate(ramp, 5) && first_rate(ramp, 6) == 2399 && first_rate(weak, 6) == 2400,
		      "low %d mixed %d rising %d sparse %d", first_rate(low, 6), first_rate(ub820, 6),
		      first_rate(ramp, 6), first_rate(weak, 6));
		struct rate_watch rw = {0};
		for (int start = 0; start < 2; start++)
			rate_watch_start(&rw, first_rate(dips, 6), 2205);
		int restarts = 0;
		for (int i = 0; i < RATE_LOW_ROW; i++)
			restarts += rate_watch_step(&rw, 2397 + i % 2, 2205);
		CHECK("lock_recovery", rw.rate_x100 == 2400 && !rw.blind && restarts == 1,
		      "rate %d blind %d restarts %d", rw.rate_x100, rw.blind, restarts);
		int hint = watched_film_lines(&rw, 2398, 2205);
		CHECK("lock_watch_handoff", hint == 2205 && !watched_film_lines(&rw, 2398, 1080) &&
		      lock_rate(dips, 6, hint == 2205) == 2397 && lock_rate(whole, 3, 1) == 2400,
		      "%d", hint);
		rate_watch_start(&rw, lock_rate(dips, 6, hint == 2205), 2205);
		for (int i = 0; i < 2 * RATE_LOW_ROW; i++)
			restarts += rate_watch_step(&rw, 2396, 2205);
		CHECK("lock_no_loop", restarts == 1, "%d", restarts);
		CHECK("lock_whole", first_rate(whole, 3) == 2400, "%d", first_rate(whole, 3));
		CHECK("lock_other", first_rate(other, 3) == 5994, "%d", first_rate(other, 3));
	}
	{	/* the rate watch: three readings in a row */
		struct rate_watch w;
		rate_watch_start(&w, 2397, 1080);
		int r1 = rate_watch_step(&w, 2400, 1080), r2 = rate_watch_step(&w, 2400, 1080);
		int r3 = rate_watch_step(&w, 2400, 1080);
		CHECK("rate_watch_three", !r1 && !r2 && r3, "%d %d %d", r1, r2, r3);
		rate_watch_start(&w, 2397, 1080);
		int n = 0;
		for (int i = 0; i < 100; i++)
			n += rate_watch_step(&w, i % 2 ? 2397 : 2398, 1080);
		n += rate_watch_step(&w, 2400, 1080) + rate_watch_step(&w, 2397, 1080) + rate_watch_step(&w, 2400, 1080);
		CHECK("rate_watch_steady", n == 0, "%d restarts", n);
		/* nothing read at the start: three readings in a row start the capture
		 * again (the output was not matched); once, not start after start */
		rate_watch_start(&w, 0, 0);
		r1 = rate_watch_step(&w, 2400, 1080); r2 = rate_watch_step(&w, 2400, 1080);
		r3 = rate_watch_step(&w, 2400, 1080);
		CHECK("rate_watch_unknown_start", !r1 && !r2 && r3, "%d %d %d", r1, r2, r3);
		rate_watch_start(&w, 2400, 0);
		n = 0;
		for (int i = 0; i < 10; i++)
			n += rate_watch_step(&w, 2400, 1080);
		CHECK("rate_watch_unknown_twice", n == 0, "%d restarts", n);
		rate_watch_start(&w, 2400, 1080);
		rate_watch_start(&w, 0, 1080);
		r1 = rate_watch_step(&w, 2400, 1080); r2 = rate_watch_step(&w, 0, 1080);
		r3 = rate_watch_step(&w, 2400, 1080);
		int r4 = rate_watch_step(&w, 2400, 1080), r5 = rate_watch_step(&w, 2400, 1080);
		CHECK("rate_watch_unknown_in_a_row", !r1 && !r2 && !r3 && !r4 && r5, "%d %d %d %d %d", r1, r2, r3, r4, r5);
		rate_watch_start(&w, 0, 0);
		n = 0;
		for (int i = 0; i < 10; i++)
			n += rate_watch_step(&w, 0, 0);
		CHECK("rate_watch_never_read", n == 0, "%d restarts", n);
		rate_watch_start(&w, 6000, 1080);
		rate_watch_step(&w, 6000, 2160); rate_watch_step(&w, 6000, 2160);
		CHECK("rate_watch_lines", rate_watch_step(&w, 6000, 2160), "no restart");
		{
			/* a whole rate read low: the receiver's own dips, as measured on a
			 * 60.00 Hz input (three and more in a row among them): no restart;
			 * a source that goes to 59.94 for good: after RATE_LOW_ROW */
			static const int dips[] = { 5998, 5987, 5988, 5993, 5999, 5990, 5987, 5996, 5994, 5995, 5988, 5998,
						    5987, 5987, 5987, 5987, 5987, 5987, 5987, 5987, 5987, 5987, 5987, 5999 };
			int at = 0;

			rate_watch_start(&w, 5998, 1080);
			n = 0;
			for (int i = 0; i < 24; i++)
				n += rate_watch_step(&w, dips[i], 1080);
			CHECK("rate_watch_low_dips", n == 0, "%d restarts", n);
			for (int i = 1; i <= 20 && !at; i++)
				if (rate_watch_step(&w, 5994, 1080))
					at = i;
			CHECK("rate_watch_to_fractional", at == RATE_LOW_ROW, "at %d", at);
			rate_watch_start(&w, 2400, 1080);
			n = 0;
			for (int i = 0; i < 11; i++)
				n += rate_watch_step(&w, 2390, 1080);
			CHECK("rate_watch_low_dips_24", n == 0 && rate_watch_step(&w, 2397, 1080), "%d", n);
			/* up from the /1.001 rate: three, as before (it never reads high) */
			rate_watch_start(&w, 5994, 1080);
			r1 = rate_watch_step(&w, 5998, 1080); r2 = rate_watch_step(&w, 5999, 1080);
			CHECK("rate_watch_to_whole", !r1 && !r2 && rate_watch_step(&w, 5998, 1080), "%d %d", r1, r2);
		}
	}
	CHECK("tunnel_422", tunnel_422(1, 0, 0, 3840, 2160) && !tunnel_422(0, 0, 0, 3840, 2160) &&
	      !tunnel_422(1, 1080, 0, 1920, 2205) && !tunnel_422(1, 0, 1, 1920, 540),
	      "%d %d %d %d", tunnel_422(1, 0, 0, 3840, 2160), tunnel_422(0, 0, 0, 3840, 2160),
	      tunnel_422(1, 1080, 0, 1920, 2205), tunnel_422(1, 0, 1, 1920, 540));
	/* a small copy is kept above 1920x1080, and keeps the chroma only at a third of the width */
	CHECK("tunnel_422_copy_width", !tunnel_422(1, 0, 0, 4096, 2160) && !tunnel_422(1, 0, 0, 2560, 1440) &&
	      tunnel_422(1, 0, 0, 1920, 1080) && tunnel_422(1, 0, 0, 1280, 720) && tunnel_422(1, 0, 0, 0, 0),
	      "%d %d %d %d %d", tunnel_422(1, 0, 0, 4096, 2160), tunnel_422(1, 0, 0, 2560, 1440),
	      tunnel_422(1, 0, 0, 1920, 1080), tunnel_422(1, 0, 0, 1280, 720), tunnel_422(1, 0, 0, 0, 0));
	CHECK("out_height_interlaced", out_height(540, 1) == 1080 && out_height(240, 1) == 480 &&
	      out_height(1080, 0) == 1080 && out_height(2160, 0) == 2160, "%d %d", out_height(540, 1), out_height(240, 1));
	{	/* 3D arriving as 4:2:2: flag it, keep it through the re-announce, clear it after 5 s of 2D */
		struct early e = { 0 };
		int a = early_step(&e, 0, 0);			/* nothing captured */
		int b = early_step(&e, 1, 0);			/* captured, no look-ahead: on */
		int c = early_step(&e, 1, 0);
		int d = early_step(&e, 1, 21);			/* a film's look-ahead: off */
		int g = early_step(&e, 1, 0), h = early_stop(&e);	/* on, then a restart of the capture */
		int i = early_stop(&e), j = early_step(&e, 1, 0);	/* nothing to clear twice; on again after the start */
		int k = early_step(&e, 0, 0);			/* the input gone */

		CHECK("early_step", a == 0 && b == 1 && c == 0 && d == -1 && g == 1 && h == 1 && i == 0 && j == 1 && k == -1,
		      "%d %d %d %d %d %d %d %d %d", a, b, c, d, g, h, i, j, k);
	}
	{	/* vdin's mode 2 only while the picture is early and the clock has read held for 5 passes */
		struct early e = { 0 };
		int n, up = 0, a, b, c, d, f, g;

		a = early_ahead(&e, 1);				/* not early: nothing */
		early_step(&e, 1, 0);
		for (n = 0; n < 4; n++)
			up += early_ahead(&e, 1);
		early_ahead(&e, 0);				/* one pass not held: counted again */
		for (n = 0; n < 4; n++)
			up += early_ahead(&e, 1);
		b = early_ahead(&e, 1);				/* the fifth in a row: forced */
		c = early_ahead(&e, 1);
		for (n = 0, d = 0; n < 5; n++)
			d += early_ahead(&e, 0);		/* the rates apart for 5 passes: vdin's own choice */
		for (n = 0; n < 5; n++)
			early_ahead(&e, 1);
		f = early_step(&e, 1, 24);			/* a film's look-ahead while forced: -2 */
		early_step(&e, 1, 0);
		for (n = 0; n < 5; n++)
			early_ahead(&e, 1);
		g = early_stop(&e);				/* a restart of the capture while forced: 2 */
		CHECK("early_ahead", a == 0 && up == 0 && b == 1 && c == 0 && d == -1 && f == -2 && g == 2 && !e.ahead && !e.on,
		      "%d %d %d %d %d %d %d", a, up, b, c, d, f, g);
	}
	{
		/* AVI C in bits 8-11, EC in 12-15; EC counts only with C 3 */
		CHECK("input_colour", !strcmp(input_colour(0), "none") && !strcmp(input_colour(0x6000), "none") &&
		      !strcmp(input_colour(0x100), "bt601") && !strcmp(input_colour(0x200), "bt709") &&
		      !strcmp(input_colour(0x6200), "bt709") && !strcmp(input_colour(0x1300), "xvycc709") &&
		      !strcmp(input_colour(0x5300), "bt2020") && !strcmp(input_colour(0x6300), "bt2020") &&
		      !strcmp(input_colour(0x7300), "other"), "%s", input_colour(0x6300));
	}
	{
		struct present p = { 0 };
		int a = present_step(&p, 1, 10);		/* a picture: said */
		int b = present_step(&p, 1, 11);
		int c = present_step(&p, 0, 12);		/* a mode change: out for 2 s, nothing said */
		int d = present_step(&p, 0, 14), e = present_step(&p, 1, 14.1);
		int f = present_step(&p, 0, 20), g = present_step(&p, 0, 22.9);	/* gone: said after 3 s, once */
		int h = present_step(&p, 0, 23), i = present_step(&p, 0, 500);
		int j = present_step(&p, 1, 501);		/* back */
		struct present q = { 0 };			/* started with no signal */
		int k = present_step(&q, 0, 5), l = present_step(&q, 0, 8.1);
		CHECK("present_step", a == 1 && b == -1 && c == -1 && d == -1 && e == -1 && f == -1 && g == -1 &&
		      h == 0 && i == -1 && j == 1 && k == -1 && l == 0,
		      "%d %d %d %d %d %d %d %d %d %d %d %d", a, b, c, d, e, f, g, h, i, j, k, l);
	}
	{
		struct fp422 f = { 0 };
		int a = fp422_step(&f, 1, 1, 1, 100);		/* 3D 4:2:2 captured: set */
		int b = fp422_step(&f, 0, 0, 0, 101);		/* the re-announce: capture restarts */
		int c = fp422_step(&f, 1, 1, 0, 103);		/* 3D 4:4:4 now: kept */
		int d = fp422_step(&f, 1, 0, 0, 200);		/* 2D */
		int e = fp422_step(&f, 1, 0, 0, 203);
		int g = fp422_step(&f, 1, 1, 0, 204);		/* 3D again within 5 s: kept */
		int h = fp422_step(&f, 1, 0, 0, 300), i = fp422_step(&f, 1, 0, 0, 305.5);
		CHECK("fp422_cycle", a == 1 && !b && !c && !d && !e && !g && !h && i == -1 && !f.flagged,
		      "%d %d %d %d %d %d %d %d", a, b, c, d, e, g, h, i);
		struct fp422 z = { 0 };
		int n = 0;
		for (int t = 0; t < 50; t++)
			n += fp422_step(&z, 1, t % 2, 0, 1000 + t) != 0;	/* 2D and 3D 4:4:4 only */
		CHECK("fp422_444_never", n == 0, "%d", n);
	}
	{	/* the relock watchdog */
		struct relock r = { 0 };
		int n = 0;
		/* standby, measured: clock 0 or tens of kHz, status unstable/no signal: never */
		for (int i = 0; i < 300; i++)
			n += relock_step(&r, 0, 0, i % 7 == 0 ? 62500 : 0, i, 15);
		CHECK("relock_standby_never", n == 0, "%d re-announces", n);
		/* a source driving the link, never locking: at 15 s, then 15/15, then every 60 */
		struct relock s2 = { 0 };
		int at[8], k = 0;
		for (int t = 0; t <= 200 && k < 8; t++)		/* seconds after 1000: the box's clock is never 0 */
			if (relock_step(&s2, 0, 0, 148500000, 1000 + t, 15))
				at[k++] = t;
		CHECK("relock_backoff", k >= 5 && at[0] == 15 && at[1] == 30 && at[2] == 45 && at[3] == 105 && at[4] == 165,
		      "%d: %d %d %d %d %d", k, at[0], at[1], at[2], at[3], at[4]);
		/* the clock lost (source off) resets the backoff */
		relock_step(&s2, 0, 0, 0, 1201, 15);
		int again = 0;
		for (int t = 202; t <= 230; t++)
			if (relock_step(&s2, 0, 0, 148500000, 1000 + t, 15)) { again = t; break; }
		CHECK("relock_reset_by_no_clock", again == 217, "first again at %d", again);
		/* capturing: nothing */
		struct relock s3 = { 0 };
		n = 0;
		for (int t = 0; t < 100; t++)
			n += relock_step(&s3, 1, 1, 148500000, t, 15);
		CHECK("relock_capturing", n == 0, "%d", n);
	}
	{	/* which Dolby Vision the receiver names */
		CHECK("dv_kind", dv_kind("DolbyVision-Std") == 2 && dv_kind("DolbyVision-Lowlatency\n") == 1 &&
		      dv_kind("SDR") == 0 && dv_kind("HDR10-GAMMA_ST2084") == 0 && dv_kind("") == 0 && dv_kind(NULL) == 0,
		      "%d %d %d", dv_kind("DolbyVision-Std"), dv_kind("DolbyVision-Lowlatency"), dv_kind("SDR"));
	}
	{	/* the picture's matrices from its metadata (the payload read on the Cube) */
		static const unsigned char pay[50] = {
			0x00, 0x00, 0x20, 0x02, 0x03, 0x1f, 0x06, 0x91, 0x20, 0x02, 0xfc, 0x5b, 0x04, 0x43,
			0x20, 0x02, 0x01, 0x0b, 0xea, 0x57, 0x00, 0x00, 0x00, 0x00, 0x08, 0x00, 0x00, 0x00,
			0x08, 0x00, 0x00, 0x00, 0x42, 0xb8, 0xfe, 0xa4, 0xfe, 0xa4, 0xfe, 0xa4, 0x42, 0xb8,
			0xfe, 0xa4, 0xfe, 0xa4, 0xfe, 0xa4, 0x42, 0xb8,
		};
		static const int want_in[9] = { 1024, 100, 210, 1024, -117, 136, 1024, 33, -693 };
		static const int want_g[9] = { 6632, -4762, 178, -1473, 3846, -325, -6, -146, 2200 };
		int in[9], g[9], pre[3], r = dv_matrices(pay, sizeof(pay), in, g, pre);
		CHECK("dv_matrices", r == 0 && !memcmp(in, want_in, sizeof(in)) && !memcmp(g, want_g, sizeof(g)),
		      "%d: in %d %d %d .. %d, gmut %d %d %d .. %d", r, in[0], in[1], in[2], in[8], g[0], g[1], g[2], g[8]);
		CHECK("dv_matrices_ipt_offsets", pre[0] == 0 && pre[1] == -512 && pre[2] == -512, "%d %d %d", pre[0], pre[1], pre[2]);
		CHECK("dv_matrices_short", dv_matrices(pay, 49, in, g, pre) == -1 && dv_matrices(NULL, 50, in, g, pre) == -1, "a short payload taken");
		{	/* a picture sent as Y Cb Cr (a 71-byte payload from a player that sends the
			 * film's own format): Y Cb Cr -> R' G' B', a second matrix that is one, black at 1/16 */
			static const unsigned char ycc[71] = {
				0x00, 0x00, 0x25, 0x66, 0x00, 0x00, 0x35, 0xea, 0x25, 0x66, 0xf9, 0xfc, 0xeb, 0x1c,
				0x25, 0x66, 0x44, 0xca, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x08, 0x00, 0x00, 0x00,
				0x08, 0x00, 0x00, 0x00, 0x1c, 0x36, 0x22, 0x43, 0x01, 0x86, 0x0a, 0x5e, 0x30, 0x8e,
				0x05, 0x14, 0x00, 0x00, 0x01, 0xa6, 0x3e, 0x5a, 0xff, 0xff, 0x00, 0x00, 0x00, 0x00,
				0x00, 0x00, 0x00, 0x00, 0x0c, 0x00, 0x01, 0x01, 0x00, 0x07, 0x0c, 0x07, 0x00, 0x2a,
				0x00,
			};
			static const int ycc_in[9] = { 1197, 0, 1725, 1197, -193, -669, 1197, 2201, 0 };
			static const int one[9] = { 2048, 0, 0, 0, 2048, 0, 0, 0, 2048 };
			unsigned char bad[71];

			r = dv_matrices(ycc, sizeof(ycc), in, g, pre);
			CHECK("dv_matrices_ycc", r == 0 && !memcmp(in, ycc_in, sizeof(in)) && !memcmp(g, one, sizeof(g)),
			      "%d: in %d %d %d .. %d, gmut %d %d %d .. %d", r, in[0], in[1], in[2], in[8], g[0], g[1], g[2], g[8]);
			CHECK("dv_matrices_ycc_offsets", pre[0] == -64 && pre[1] == -512 && pre[2] == -512, "%d %d %d", pre[0], pre[1], pre[2]);
			memcpy(bad, ycc, sizeof(bad));
			bad[24] = 0x20;		/* an offset of 2: none such, the I P T ones */
			dv_matrices(bad, sizeof(bad), in, g, pre);
			CHECK("dv_matrices_bad_offset", pre[0] == 0 && pre[1] == -512 && pre[2] == -512, "%d %d %d", pre[0], pre[1], pre[2]);
		}
	}
	{	/* the damaged-picture watchdog; 5 steps a second, 24 frames a second */
		struct dvfix d = { 0 };
		int n = 0, r;
		/* a whole picture from the first frame: nothing, ever */
		for (int i = 0; i < 500; i++)
			n += dvfix_step(&d, 1, 1, i * 5, 0, 1000 + i * 0.2) != DVFIX_NONE;
		CHECK("dvfix_whole_never", n == 0, "%d", n);
		/* other inputs (the counts are another capture's leftovers): nothing */
		struct dvfix o = { 0 };
		n = 0;
		for (int i = 0; i < 500; i++)
			n += dvfix_step(&o, 1, 0, 0, 5000, 1000 + i * 0.2) != DVFIX_NONE;
		CHECK("dvfix_other_input_never", n == 0, "%d", n);
		/* damaged: not before 2 s and 24 frames, then one re-announce */
		struct dvfix b = { 0 };
		double at = 0;
		n = 0;
		for (int i = 0; i < 25; i++) {		/* 5 s of one capture */
			r = dvfix_step(&b, 1, 1, 0, i * 5, 1000 + i * 0.2);
			if (r == DVFIX_REANNOUNCE && !n++)
				at = i * 0.2;
		}
		CHECK("dvfix_first_at_2s", at >= 2.0 && at < 2.3 && b.tries >= 1, "at %.1f, tries %d", at, b.tries);
		/* the usual course: each re-announce drops the signal for 6 s, the next
		 * start is damaged again: DVFIX_TRIES tries, then it is said once and left */
		struct dvfix c = { 0 };
		int ann = 0, gave = 0, good = 0;
		double t = 1000;
		for (int round = 0; round < 8; round++) {
			for (int i = 0; i < 30; i++, t += 0.2)		/* capturing, damaged */
				switch (dvfix_step(&c, 1, 1, 0, i * 5, t)) {
				case DVFIX_REANNOUNCE: ann++; i = 30; break;
				case DVFIX_GAVE_UP: gave++; break;
				case DVFIX_GOOD: good++; break;
				}
			for (int i = 0; i < 30; i++, t += 0.2)		/* 6 s without a capture */
				dvfix_step(&c, 0, 0, 0, 0, t);
		}
		CHECK("dvfix_tries_then_said_once", ann == DVFIX_TRIES && gave == 1 && good == 0, "%d re-announces, said %d, good %d", ann, gave, good);
		/* the second start comes whole: said once, counted from nothing again */
		struct dvfix g = { 0 };
		ann = gave = good = 0;
		t = 1000;
		for (int i = 0; i < 30; i++, t += 0.2)
			if (dvfix_step(&g, 1, 1, 0, i * 5, t) == DVFIX_REANNOUNCE) { ann++; break; }
		for (int i = 0; i < 30; i++, t += 0.2)
			dvfix_step(&g, 0, 0, 0, 0, t);
		for (int i = 0; i < 100; i++, t += 0.2)
			good += dvfix_step(&g, 1, 1, 1 + i * 5, 0, t) == DVFIX_GOOD;
		CHECK("dvfix_good_after_retry", ann == 1 && good == 1 && g.tries == 0, "%d %d tries %d", ann, good, g.tries);
		/* a few damaged frames at the start of a whole picture (the first frames
		 * of a capture): no re-announce */
		struct dvfix e = { 0 };
		n = 0;
		for (int i = 0; i < 100; i++)
			n += dvfix_step(&e, 1, 1, i < 3 ? 0 : (i - 3) * 5, i < 3 ? i * 5 : 10, 1000 + i * 0.2) != DVFIX_NONE;
		CHECK("dvfix_slow_start", n == 0, "%d", n);
		/* given up, then another kind of input, then damaged again: left alone
		 * (a disc alternating clips without metadata with other ones) */
		ann = 0;
		for (int i = 0; i < 10; i++, t += 0.2)
			dvfix_step(&c, 1, 0, 0, 0, t);
		for (int i = 0; i < 30; i++, t += 0.2)
			ann += dvfix_step(&c, 1, 1, 0, i * 5, t) != DVFIX_NONE;
		CHECK("dvfix_left_after_other_input", ann == 0, "%d", ann);
		/* given up, then a whole clip, then a damaged one: still left alone */
		ann = 0;
		for (int i = 0; i < 30; i++, t += 0.2)
			ann += dvfix_step(&c, 1, 1, 1 + i * 5, 0, t) != DVFIX_NONE;
		for (int i = 0; i < 30; i++, t += 0.2)
			dvfix_step(&c, 0, 0, 0, 0, t);		/* 6 s between clips */
		for (int i = 0; i < 30; i++, t += 0.2)
			ann += dvfix_step(&c, 1, 1, 0, i * 5, t) != DVFIX_NONE;
		CHECK("dvfix_left_after_whole_clip", ann == 0, "%d", ann);
		/* the try made, an SDR clip, then damaged again: given up, no second try */
		struct dvfix h = { 0 };
		ann = gave = 0;
		t = 1000;
		for (int i = 0; i < 30; i++, t += 0.2)
			if (dvfix_step(&h, 1, 1, 0, i * 5, t) == DVFIX_REANNOUNCE) { ann++; break; }
		for (int i = 0; i < 30; i++, t += 0.2)
			dvfix_step(&h, 1, 0, 0, 0, t);
		for (int i = 0; i < 30; i++, t += 0.2)
			switch (dvfix_step(&h, 1, 1, 0, i * 5, t)) {
			case DVFIX_REANNOUNCE: ann++; break;
			case DVFIX_GAVE_UP: gave++; break;
			}
		CHECK("dvfix_one_try_across_other_input", ann == 1 && gave == 1, "%d re-announces, said %d", ann, gave);
		/* given up, the source away for 20 s (off, or another one), damaged again: tried again */
		struct dvfix f = { .tries = DVFIX_TRIES, .gave_up = 1 };
		ann = 0;
		for (int i = 0; i < 110; i++, t += 0.2)
			dvfix_step(&f, 0, 0, 0, 0, t);
		for (int i = 0; i < 30; i++, t += 0.2)
			ann += dvfix_step(&f, 1, 1, 0, i * 5, t) == DVFIX_REANNOUNCE;
		CHECK("dvfix_again_after_absence", ann >= 1, "%d", ann);
	}
	{	/* the status of a standard Dolby Vision picture (dv_word) */
		CHECK("dv_word_none", dv_word(0, 1, 5, 0, 0) == 0 && dv_word(1, 0, 5, 0, 0) == 0 && dv_word(1, 1, 0, 30, 0) == 0,
		      "%d %d %d", dv_word(0, 1, 5, 0, 0), dv_word(1, 0, 5, 0, 0), dv_word(1, 1, 0, 30, 0));
		CHECK("dv_word_ok", dv_word(1, 1, 5, 0, 0) == 1 && dv_word(1, 1, 5, DV_LOST_RUN - 1, 0) == 1, "ok");
		CHECK("dv_word_damaged", dv_word(1, 1, 0, 500, 1) == 2, "%d", dv_word(1, 1, 0, 500, 1));
		/* a disc's opening clip whole, then none in the menu and the film */
		CHECK("dv_word_stopped", dv_word(1, 1, 285, 1304, 0) == 3 && dv_word(1, 1, 285, DV_LOST_RUN, 0) == 3,
		      "%d", dv_word(1, 1, 285, 1304, 0));
		CHECK("dv_word_again", dv_word(1, 1, 286, 0, 0) == 1, "%d", dv_word(1, 1, 286, 0, 0));
	}
	{	/* the video layer's metadata check (dv_crc_mask) */
		CHECK("dv_crc_off_tvled", dv_crc_mask(2, 1, 1) == 0x82, "%x", dv_crc_mask(2, 1, 1));
		CHECK("dv_crc_on_other_input", dv_crc_mask(0x82, 1, 0) == 2 && dv_crc_mask(0x82, 0, 1) == 2, "other");
		CHECK("dv_crc_other_bits", dv_crc_mask(0x1102, 1, 1) == 0x1182 && dv_crc_mask(0x1182, 0, 0) == 0x1102, "bits");
	}
	{	/* a file's change stamp: each field by itself */
		struct fstamp f = { 0 };
		int first = fstamp_step(&f, 0, 0, 0, 0, 0), still = fstamp_step(&f, 0, 0, 0, 0, 0);
		int made = fstamp_step(&f, 1, 100, 4000000, 2, 7), same = fstamp_step(&f, 1, 100, 4000000, 2, 7);
		CHECK("fstamp_first_and_made", first && !still && made && !same, "%d %d %d %d", first, still, made, same);
		/* written again in the same tick, by rename: only the inode tells */
		int ino = fstamp_step(&f, 1, 100, 4000000, 2, 8), size = fstamp_step(&f, 1, 100, 4000000, 3, 8);
		int nsec = fstamp_step(&f, 1, 100, 8000000, 3, 8), sec = fstamp_step(&f, 1, 101, 8000000, 3, 8);
		CHECK("fstamp_each_field", ino && size && nsec && sec, "%d %d %d %d", ino, size, nsec, sec);
		/* a sum of the fields would call these two the same */
		fstamp_step(&f, 1, 100, 5, 10, 1);
		CHECK("fstamp_not_summed", fstamp_step(&f, 1, 100, 10, 5, 1), "same");
		int gone = fstamp_step(&f, 0, 0, 0, 0, 0), back = fstamp_step(&f, 1, 100, 10, 5, 1);
		CHECK("fstamp_gone_and_back", gone && back, "%d %d", gone, back);
	}
	{	/* what the colour depth and format files ask: no file is the driver's own choice */
		CHECK("tx_ask_no_file_is_automatic", tx_ask("", "") == tx_ask("0\n", "auto\n"), "%d %d",
		      tx_ask("", ""), tx_ask("0\n", "auto\n"));
		CHECK("tx_ask_changes", tx_ask("", "") != tx_ask("12\n", "auto\n") &&
		      tx_ask("", "") != tx_ask("0\n", "422\n") && tx_ask("10\n", "auto\n") != tx_ask("12\n", "auto\n") &&
		      tx_ask("12\n", "auto\n") != tx_ask("12\n", "422\n"), "alike");
	}
	{	/* "waiting" lines: not for a sleeping source's flips between no signal and unstable */
		CHECK("waiting_flips_quiet", !waiting_say(0, 1, 1), "said");
		CHECK("waiting_said", waiting_say(1, 1, 1) && waiting_say(0, 1, 0) && waiting_say(0, 0, 1) &&
		      waiting_say(0, 0, 0), "quiet");
	}
	{	/* the Panel: mode names, the file, the attr at 4096 x 2160 */
		char m[32], a[32];
		mode_name(m, sizeof(m), 2160, 24, 1);
		CHECK("mode_name_wide", !strcmp(m, "smpte24hz"), "%s", m);
		mode_name(m, sizeof(m), 1080, 24, 1);
		CHECK("mode_name_wide_1080", !strcmp(m, "1080p24hz"), "%s", m);
		mode_name(m, sizeof(m), 2160, 60, 0);
		CHECK("mode_name_16x9", !strcmp(m, "2160p60hz"), "%s", m);
		CHECK("panel_wide", panel_wide("17:9\n") == 1 && panel_wide("16:9\n") == 0 && panel_wide("") == -1,
		      "%d %d %d", panel_wide("17:9\n"), panel_wide("16:9\n"), panel_wide(""));
		tx_attr_string(12, 0, "smpte60hz", a, sizeof(a));
		CHECK("attr_smpte60_422", !strcmp(a, "422,12bit"), "%s", a);
		tx_attr_string(12, 0, "smpte24hz", a, sizeof(a));
		CHECK("attr_smpte24_444", !strcmp(a, "444,12bit"), "%s", a);
	}
	{	/* placements: the old line, panel and shift3d, out of range */
		struct placement q;
		int ok = parse_placement("crop 0.0 0.0 0.0 0.0 window 0.0 0.1 1.0 0.8 stretch 1\n", &q);
		CHECK("placement_old", ok && q.panel == 0 && !q.has_shift3d && q.h == 0.8, "%d", ok);
		ok = parse_placement("crop 0.1 0 0.1 0 window 0 0.2 1 0.79 stretch 1 panel 1.896296 shift3d 0.1276\n", &q);
		CHECK("placement_panel_shift3d", ok && q.panel > 1.89 && q.has_shift3d && q.shift3d == 0.1276,
		      "%d %f %f", ok, q.panel, q.shift3d);
		CHECK("placement_bad_panel", !parse_placement("crop 0 0 0 0 window 0 0 1 1 stretch 1 panel 7", &q), "");
		CHECK("placement_bad_shift3d", !parse_placement("crop 0 0 0 0 window 0 0 1 1 stretch 1 shift3d 0.9", &q), "");
		CHECK("placement_bad", !parse_placement("crop 0.5 0 0.5 0 window 0 0 1 1 stretch 1", &q), "");
	}
	{	/* a panel window onto the output */
		double P = 4096.0 / 2160, x = 0, w = 1;
		panel_to_output(P, 4096, 2160, &x, &w);			/* 4096 out: as it is */
		CHECK("panel_to_4096", x == 0 && w == 1, "%f %f", x, w);
		x = 0; w = 1;
		panel_to_output(P, 3840, 2160, &x, &w);			/* the whole panel past a 3840 output */
		CHECK("panel_to_3840_whole", fabs(x + 128.0 / 3840) < 1e-6 && fabs(w - 4096.0 / 3840) < 1e-6, "%f %f", x, w);
		x = 128.0 / 4096; w = 3840.0 / 4096;
		panel_to_output(P, 3840, 2160, &x, &w);			/* the panel's middle 3840: the output */
		CHECK("panel_to_3840_middle", fabs(x) < 1e-6 && fabs(w - 1) < 1e-6, "%f %f", x, w);
		x = 0.2; w = 0.5;
		panel_to_output(0, 3840, 2160, &x, &w);			/* no panel: the output's own */
		CHECK("panel_none", x == 0.2 && w == 0.5, "%f %f", x, w);
	}
	{
		/* the placements line, read back the way tonemap.ko's aspect_place_set does */
		char out[256], msg[300];
		const char *s;
		int crop[4] = { 280, 0, 280, 0 }, none[4] = { 0, 0, 0, 0 }, used = 0, got = 0;
		unsigned int gen, r;
		int c[4], w[4], mode;
		size_t u = 0;

		u = placements_add(out, sizeof(out), u, 0, 178, none, 448, 0, 3200, 2160, 1);
		u = placements_add(out, sizeof(out), u, 1, 240, crop, 0, 226, 4096, 1707, 1);
		snprintf(msg, sizeof(msg), "%u;%s", 7u, out);
		s = msg;
		if (sscanf(s, "%u;%n", &gen, &used) == 1)
			s += used;
		while (*s && sscanf(s, "%u %d %d %d %d %d %d %d %d %d%n", &r, &c[0], &c[1], &c[2], &c[3], &w[0], &w[1],
				    &w[2], &w[3], &mode, &used) == 10) {
			s += used;
			if (*s == ';')
				s++;
			got++;
		}
		CHECK("placements_line_parses", got == 2 && !*s && r == 240 && c[0] == 280 && w[3] == 1707, "'%s': %d read, left '%s'",
		      msg, got, s);
	}
	/* the GPU scaler's storage (whole frames, 10 bits): only with that
	 * setting, and never for 3D or Dolby Vision, which keep theirs */
	CHECK("store_whole", store_whole("gpu\n", 0, 0, 0) && !store_whole("hardware\n", 0, 0, 0) && !store_whole("", 0, 0, 0) &&
	      !store_whole("gpu\n", 1080, 0, 0) && !store_whole("gpu\n", 0, 1, 0) && !store_whole("gpu\n", 0, 2, 0) &&
	      !store_whole("gpu\n", 0, 0, 1), "wrong");
	/* low latency Dolby Vision straight after standard: announced again; nothing else */
	CHECK("lldv_after_standard", lldv_after_standard(1, 2) && !lldv_after_standard(1, 1) && !lldv_after_standard(1, 0) &&
	      !lldv_after_standard(2, 1) && !lldv_after_standard(0, 2) && !lldv_after_standard(2, 2), "wrong");
	/* Source Direct: a standard Dolby Vision input is passed on only when the
	 * setting asks and the kernel and the module both can */
	CHECK("pass_dv", pass_dv(1, 1, 1, 1) && !pass_dv(0, 1, 1, 1) && !pass_dv(1, 0, 1, 1) &&
	      !pass_dv(1, 1, 0, 1) && !pass_dv(1, 1, 1, 0), "wrong");
	CHECK("direct_has", direct_has("dv\n", "dv") && direct_has("dv hdr10plus\n", "dv") &&
	      direct_has("dv hdr10plus\n", "hdr10plus") && direct_has("hdr10plus\n", "hdr10plus") &&
	      !direct_has("hdr10plus\n", "dv") && !direct_has("dv\n", "hdr10plus") && !direct_has("none\n", "dv") &&
	      !direct_has("", "dv") && !direct_has("dvx\n", "dv"), "wrong");
	CHECK("hdr_direct", hdr_direct("dv hdr10plus\n", "HDR10Plus-VSIF") && !hdr_direct("hdr10\n", "HDR10Plus-VSIF") &&
	      hdr_direct("hdr10\n", "HDR10-GAMMA_ST2084") && !hdr_direct("hdr10plus\n", "HDR10-GAMMA_ST2084") &&
	      !hdr_direct("dv hdr10plus hdr10\n", "SDR") && !hdr_direct("hdr10\n", "HDR10-GAMMA_HLG") &&
	      !hdr_direct("none\n", "HDR10-GAMMA_ST2084"), "wrong");
	CHECK("ipt_mode", ipt_mode(0, 0) == 0 && ipt_mode(0, 1) == 0 && ipt_mode(1, 0) == 1 && ipt_mode(1, 1) == 2, "wrong");
	return fails != 0;
}
