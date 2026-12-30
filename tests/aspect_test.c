/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Host checks of src/tonemap/aspect_math.h (the aspect ratio decided frame by
 * frame inside the look-ahead) on lists of bars at 960x540, the size the box
 * reads (tests/data/bars_*), and on synthetic ones. Built and run by tests/test_tonemap_logic.py. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "linux/types.h"
#include "aspect_math.h"

static int fails;
#define CHECK(name, cond, ...) do { if (cond) printf("ok %s\n", name); \
	else { fails++; printf("FAIL %s: ", name); printf(__VA_ARGS__); printf("\n"); } } while (0)

#define MAXF 400
static struct asp_reading film[MAXF];
static int n_film;

static int load(const char *name)
{
	char path[512], line[64];
	const char *dir = getenv("VP_TEST_DATA");
	FILE *f;

	snprintf(path, sizeof(path), "%s/%s", dir ? dir : "tests/data", name);
	f = fopen(path, "r");
	n_film = 0;
	if (!f)
		return 0;
	while (n_film < MAXF && fgets(line, sizeof(line), f)) {
		struct asp_reading *r = &film[n_film++];

		memset(r, 0, sizeof(*r));
		r->known = true;
		r->w = 960;
		r->h = 540;
		if (!strncmp(line, "black", 5))
			r->black = true;
		else
			sscanf(line, "%u %u", &r->t, &r->b);
	}
	fclose(f);
	return n_film;
}

/* Every switch over the loaded film: up to 8 (ratio, from, decided at). */
static int run(u32 hold, u32 ahead, u32 slow, u32 *ratio, u32 *from, u32 *at)
{
	struct asp_state s;
	int i, n = 0;

	memset(&s, 0, sizeof(s));
	for (i = 0; i < n_film && n < 8; i++) {
		u32 f, r = asp_step(&s, i, &film[i], hold, ahead, slow, false, &f);

		if (r) {
			ratio[n] = r;
			from[n] = f;
			at[n++] = i;
		}
	}
	return n;
}

static int first_of(const char *what)	/* the first frame whose line reads `what` */
{
	int i;

	for (i = 0; i < n_film; i++) {
		char s[32];

		if (film[i].black)
			snprintf(s, sizeof(s), "black");
		else
			snprintf(s, sizeof(s), "%u %u", film[i].t, film[i].b);
		if (!strcmp(s, what))
			return i;
	}
	return -1;
}

int main(void)
{
	static const u32 holds[] = { 1, 2, 4, 8 };
	u32 ratio[8], from[8], at[8];
	unsigned int k;
	int n, i0;

	CHECK("asp_snap_scope", asp_snap(asp_ratio1000(&(struct asp_reading){ true, false, 960, 540, 70, 70, 0, 0 }), 0) == 240,
	      "%u", asp_snap(asp_ratio1000(&(struct asp_reading){ true, false, 960, 540, 70, 70, 0, 0 }), 0));
	CHECK("asp_snap_full_frame", asp_snap(asp_ratio1000(&(struct asp_reading){ true, false, 3840, 2160, 0, 0, 0, 0 }), 0) == 178, "");
	CHECK("asp_snap_sticks", asp_snap(2395, 240) == 240 && asp_snap(2395, 0) == 239, "%u %u", asp_snap(2395, 240), asp_snap(2395, 0));
	CHECK("asp_snap_none", asp_snap(2050, 0) == 0 && asp_snap(3310, 0) == 0, "");
	CHECK("asp_pillarbox", asp_snap(asp_ratio1000(&(struct asp_reading){ true, false, 1920, 1080, 0, 0, 240, 240 }), 0) == 133, "");
	CHECK("asp_one_side_no_pillarbox", asp_snap(asp_ratio1000(&(struct asp_reading){ true, false, 1920, 1080, 0, 0, 240, 0 }), 0) == 178 &&
	      asp_snap(asp_ratio1000(&(struct asp_reading){ true, false, 1920, 1080, 0, 0, 1, 3 }), 0) == 178, "");

	/* 2.40 opening titles, dark shots reaching into the bottom bar,
	 * black, then the IMAX picture (1.78) from its first frame */
	if (!load("bars_imax_open.txt")) {
		CHECK("film_open_data", 0, "tests/data/bars_imax_open.txt missing");
	} else {
		i0 = first_of("0 0");
		for (k = 0; k < 4; k++) {
			char name[64];

			n = run(holds[k], 24, 144, ratio, from, at);
			snprintf(name, sizeof(name), "film_open_hold%u", holds[k]);
			CHECK(name, n == 2 && ratio[0] == 240 && from[0] == 0 && ratio[1] == 178 && (int)from[1] == i0 &&
			      (int)at[1] == i0 + (int)holds[k] - 1,
			      "%d switches; first %u from %u; second %u from %u at %u (IMAX from %d)", n, n ? ratio[0] : 0,
			      n ? from[0] : 0, n > 1 ? ratio[1] : 0, n > 1 ? from[1] : 0, n > 1 ? at[1] : 0, i0);
		}
	}
	/* the IMAX picture, then 2.40 from one frame to the next (more
	 * bars: twice the hold) */
	if (!load("bars_imax_close.txt")) {
		CHECK("film_close_data", 0, "missing");
	} else {
		i0 = first_of("70 70");
		for (k = 0; k < 4; k++) {
			char name[64];

			n = run(holds[k], 24, 144, ratio, from, at);
			snprintf(name, sizeof(name), "film_close_hold%u", holds[k]);
			CHECK(name, n == 2 && ratio[0] == 178 && ratio[1] == 240 && (int)from[1] == i0 &&
			      (int)at[1] == i0 + 2 * (int)holds[k] - 1,
			      "%d switches; second %u from %u at %u (2.40 from %d)", n, n > 1 ? ratio[1] : 0,
			      n > 1 ? from[1] : 0, n > 1 ? at[1] : 0, i0);
		}
	}
	/* a dark scene reaching into the 2.40 bars: no switch */
	if (!load("bars_dark.txt")) {
		CHECK("film_dark_data", 0, "missing");
	} else {
		for (k = 0; k < 4; k++) {
			char name[64];

			n = run(holds[k], 24, 144, ratio, from, at);
			snprintf(name, sizeof(name), "film_dark_hold%u", holds[k]);
			CHECK(name, n == 1 && ratio[0] == 240, "%d switches; last %u from %u", n, n ? ratio[n - 1] : 0,
			      n ? from[n - 1] : 0);
		}
	}

	/* a look-ahead shorter than the hold: the hold is cut to it (1 at least,
	 * 2 for more bars), so the ratio is still taken on its first frame's way
	 * out */
	if (load("bars_imax_close.txt")) {
		static const u32 aheads[] = { 0, 1, 2, 4, 8, 16 };

		i0 = first_of("70 70");
		for (k = 0; k < 6; k++) {
			char name[64];
			int need = aheads[k] < 2 ? 2 : aheads[k] < 16 ? (int)aheads[k] : 16;	/* more bars: 2 at least */

			n = run(8, aheads[k], 144, ratio, from, at);
			snprintf(name, sizeof(name), "film_close_careful_ahead%u", aheads[k]);
			CHECK(name, n == 2 && ratio[1] == 240 && (int)from[1] == i0 && (int)at[1] == i0 + need - 1,
			      "%d switches; second %u from %u at %u (2.40 from %d)", n, n > 1 ? ratio[1] : 0,
			      n > 1 ? from[1] : 0, n > 1 ? at[1] : 0, i0);
		}
	}
	if (load("bars_imax_open.txt")) {		/* fewer bars: 1 frame is enough */
		static const u32 aheads[] = { 0, 1, 2, 4 };

		i0 = first_of("0 0");
		for (k = 0; k < 4; k++) {
			char name[64];
			int need = aheads[k] ? (int)aheads[k] : 1;

			n = run(4, aheads[k], 144, ratio, from, at);
			snprintf(name, sizeof(name), "film_open_normal_ahead%u", aheads[k]);
			CHECK(name, n == 2 && ratio[1] == 178 && (int)from[1] == i0 && (int)at[1] == i0 + need - 1,
			      "%d switches; second %u from %u at %u (IMAX from %d)", n, n > 1 ? ratio[1] : 0,
			      n > 1 ? from[1] : 0, n > 1 ? at[1] : 0, i0);
		}
	}
	if (load("bars_dark.txt")) {
		static const u32 aheads[] = { 0, 1, 2, 3, 4 };

		for (k = 0; k < 5; k++) {
			char name[64];

			n = run(4, aheads[k], 144, ratio, from, at);
			snprintf(name, sizeof(name), "film_dark_normal_ahead%u", aheads[k]);
			CHECK(name, n == 1 && ratio[0] == 240, "%d switches; last %u from %u", n, n ? ratio[n - 1] : 0,
			      n ? from[n - 1] : 0);
		}
	}

	/* synthetic, 1080p */
	{
		struct asp_state s;
		struct asp_reading scope = { true, false, 1920, 1080, 140, 140, 0, 0 };
		struct asp_reading full = { true, false, 1920, 1080, 0, 0, 0, 0 };
		struct asp_reading sub = { true, false, 1920, 1080, 140, 40, 0, 0 };	/* a subtitle in the bottom bar */
		struct asp_reading black = { true, false, 1920, 1080, 0, 0, 0, 0 };
		struct asp_reading none = { false };
		u32 f = 0, got = 0, i, seq = 0;

		black.black = true;
		/* a subtitle in a bar for a long time: never a switch */
		memset(&s, 0, sizeof(s));
		for (i = 0; i < 20; i++)
			asp_step(&s, seq++, &scope, 8, 24, 144, false, &f);
		for (i = 0; i < 400; i++)
			got |= asp_step(&s, seq++, &sub, 8, 24, 144, false, &f);
		CHECK("asp_subtitle_in_bar", s.cur == 240 && !got, "cur %u got %u", s.cur, got);
		/* a subtitle in the bottom bar that ends where the two bars add up
		 * to 2.20 (57 to 78 rows above the foot at 1080): bars that are
		 * neither the same nor all on one side are no ratio */
		{
			struct asp_reading sub220 = { true, false, 1920, 1080, 140, 67, 0, 0 };
			struct asp_reading down = { true, false, 1920, 1080, 280, 0, 0, 0 };	/* moved down by its source */
			u32 b;

			got = 0;
			for (b = 57; b <= 78; b++) {
				sub220.b = b;
				memset(&s, 0, sizeof(s));
				seq = 0;
				for (i = 0; i < 20; i++)
					asp_step(&s, seq++, &scope, 4, 24, 144, false, &f);
				for (i = 0; i < 400; i++)
					got |= asp_step(&s, seq++, &sub220, 4, 24, 144, false, &f);
			}
			CHECK("asp_subtitle_reads_220", !got, "got %u", got);
			CHECK("asp_uneven_bars_no_ratio", asp_ratio1000(&sub220) == 0 && asp_ratio1000(&down) == 0 &&
			      asp_snap(asp_ratio1000(&(struct asp_reading){ true, false, 1920, 1080, 136, 144, 0, 0 }), 0) == 240, "");
		}
		/* black frames and frames not read inside a candidate: counted neither way */
		memset(&s, 0, sizeof(s));
		seq = 0;
		for (i = 0; i < 20; i++)
			asp_step(&s, seq++, &scope, 8, 24, 144, false, &f);
		got = 0;
		for (i = 0; i < 4; i++)
			got |= asp_step(&s, seq++, &full, 8, 24, 144, false, &f);
		asp_step(&s, seq++, &black, 8, 24, 144, false, &f);
		asp_step(&s, seq++, &none, 8, 24, 144, false, &f);
		for (i = 0; i < 3; i++)
			got |= asp_step(&s, seq++, &full, 8, 24, 144, false, &f);
		CHECK("asp_black_not_counted", !got && s.cur == 240, "got %u", got);
		got = asp_step(&s, seq++, &full, 8, 24, 144, false, &f);
		CHECK("asp_black_inside_candidate", got == 178 && f == 20, "got %u from %u", got, f);
		/* a new ratio whose bar reads a row apart frame by frame
		 * (2.40 / 2.39): one candidate */
		{
			struct asp_reading row = scope;
			u32 when = 0;

			memset(&s, 0, sizeof(s));
			seq = 0;
			for (i = 0; i < 20; i++)
				asp_step(&s, seq++, &full, 8, 24, 144, false, &f);
			got = 0;
			for (i = 0; i < 40 && !got; i++, seq++) {
				row.b = i & 1 ? 138 : 140;
				got = asp_step(&s, seq, &row, 8, 24, 144, false, &f);
				when = seq;
			}
			CHECK("asp_candidate_stick", got == 240 && f == 20 && when == 35,
			      "got %u from %u at %u", got, f, when);
		}
		/* a ratio that comes on without a jump: taken after `slow` frames */
		{
			struct asp_reading creep = scope;
			u32 when = 0;

			memset(&s, 0, sizeof(s));
			seq = 0;
			for (i = 0; i < 20; i++)
				asp_step(&s, seq++, &scope, 8, 24, 144, false, &f);
			for (creep.t = 140; creep.t > 0; creep.t -= 2, creep.b -= 2)	/* opens up slowly */
				asp_step(&s, seq++, &creep, 8, 24, 144, false, &f);
			creep.t = creep.b = 0;
			got = 0;
			for (i = 0; i < 200 && !got; i++, seq++) {
				got = asp_step(&s, seq, &creep, 8, 24, 144, false, &f);
				when = seq;
			}
			/* bars that move are no candidate; once they stand, fewer bars need no cut */
			CHECK("asp_opens_without_jump", got == 178 && when - f == 7, "got %u from %u at %u", got, f, when);
		}
		/* more bars without a cut or a wipe (2.35 to 2.40: the bars 9 rows
		 * deeper each): only after `slow` frames */
		{
			struct asp_reading s235 = { true, false, 1920, 1080, 131, 131, 0, 0 };
			u32 when = 0;

			memset(&s, 0, sizeof(s));
			seq = 0;
			for (i = 0; i < 20; i++)
				asp_step(&s, seq++, &s235, 8, 24, 144, false, &f);
			got = 0;
			for (i = 0; i < 200 && !got; i++, seq++) {
				got = asp_step(&s, seq, &scope, 8, 24, 144, false, &f);
				when = seq;
			}
			CHECK("asp_slow_without_jump", got == 240 && when - f == 143, "got %u from %u at %u", got, f, when);
		}
		/* a picture that fills the frame never turns narrower by its dark
		 * sides, unless asked; a picture's first ratio may be a pillarbox */
		{
			struct asp_reading pillar = { true, false, 1920, 1080, 0, 0, 240, 240 };

			memset(&s, 0, sizeof(s));
			seq = 0; got = 0;
			for (i = 0; i < 20; i++)
				asp_step(&s, seq++, &full, 4, 24, 144, false, &f);
			for (i = 0; i < 400; i++)
				got |= asp_step(&s, seq++, &pillar, 4, 24, 144, false, &f);
			CHECK("asp_no_narrower_from_full", !got && s.cur == 178, "got %u cur %u", got, s.cur);
			for (i = 0; i < 4; i++)
				asp_step(&s, seq++, &full, 4, 24, 144, true, &f);
			for (i = 0; i < 8 && !got; i++)			/* more bars: twice the hold */
				got = asp_step(&s, seq++, &pillar, 4, 24, 144, true, &f);
			CHECK("asp_narrower_when_asked", got == 133, "got %u", got);
			memset(&s, 0, sizeof(s));
			got = 0;
			for (i = 0; i < 8 && !got; i++)
				got = asp_step(&s, seq++, &pillar, 4, 24, 144, false, &f);
			CHECK("asp_first_ratio_may_be_narrow", got == 133, "got %u", got);
			got = 0;
			for (i = 0; i < 8 && !got; i++)
				got = asp_step(&s, seq++, &full, 4, 24, 144, false, &f);
			CHECK("asp_wider_from_narrow", got == 178, "got %u", got);
		}
		/* dark edges that move with the picture are no bars */
		{
			struct asp_reading drift = { true, false, 1920, 1080, 0, 0, 79, 65 };
			struct asp_reading uneven = { true, false, 1920, 1080, 0, 0, 140, 2 };

			memset(&s, 0, sizeof(s));
			seq = 0; got = 0;
			for (i = 0; i < 20; i++)
				asp_step(&s, seq++, &full, 4, 24, 144, true, &f);
			for (i = 0; i < 300; i++) {
				drift.l = 60 + (i * 7) % 20; drift.r = 80 - (i * 7) % 20;
				got |= asp_step(&s, seq++, &drift, 4, 24, 144, true, &f);
			}
			CHECK("asp_moving_edges_no_bars", !got, "got %u", got);
			CHECK("asp_uneven_sides_smaller_twice", asp_snap(asp_ratio1000(&uneven), 0) == 178, "%u", asp_ratio1000(&uneven));
		}
		/* a scope picture dark at both sides reads 2.20: more bars, not fewer,
		 * so never without a cut nor on 4 frames */
		{
			struct asp_reading dark = { true, false, 3840, 2160, 263, 263, 115, 115 };
			struct asp_reading sc = { true, false, 3840, 2160, 263, 263, 0, 0 };

			memset(&s, 0, sizeof(s));
			seq = 0; got = 0;
			for (i = 0; i < 20; i++)
				asp_step(&s, seq++, &sc, 4, 24, 144, true, &f);
			for (i = 0; i < 7; i++)
				got |= asp_step(&s, seq++, &dark, 4, 24, 144, true, &f);
			CHECK("asp_sides_in_scope_are_more_bars", !got && s.cur == 235, "got %u", got);
		}
		/* a scope scene from a cut into a dark shot: deeper
		 * and uneven bars first, clean frames with darker ones between, no
		 * cut after the first; taken from the cut's frame, inside the look-ahead */
		{
			struct asp_reading sc = { true, false, 3840, 2160, 263, 263, 0, 0 };
			struct asp_reading deep = { true, false, 3840, 2160, 350, 263, 0, 0 };
			struct asp_reading f4k = { true, false, 3840, 2160, 0, 0, 0, 0 };
			u32 when = 0, cut;

			memset(&s, 0, sizeof(s));
			seq = 0; got = 0;
			for (i = 0; i < 30; i++)
				asp_step(&s, seq++, &f4k, 4, 24, 144, false, &f);
			cut = seq;
			for (i = 0; i < 40 && !got; i++, seq++) {
				got = asp_step(&s, seq, i < 3 || i == 9 ? &deep : &sc, 4, 24, 144, false, &f);
				when = seq;
			}
			CHECK("asp_dark_first_shot", got == 235 && f == cut && when == cut + 11, "got %u from %u at %u (cut %u)",
			      got, f, when, cut);
			/* and the dark shot alone, for good: nothing */
			memset(&s, 0, sizeof(s));
			seq = 0; got = 0;
			for (i = 0; i < 30; i++)
				asp_step(&s, seq++, &f4k, 4, 24, 144, false, &f);
			for (i = 0; i < 300; i++)
				got |= asp_step(&s, seq++, &deep, 4, 24, 144, false, &f);
			CHECK("asp_dark_shot_alone", !got, "got %u", got);
		}
		/* titles on black as a picture's first frames: bars
		 * at the sides beside edges hardly lit are no ratio; the same bars
		 * beside a lit edge are (a pillarboxed film) */
		{
			struct asp_reading titles = { true, false, 1920, 1080, 0, 0, 73, 76, { 149, 149, 11, 17 } };
			struct asp_reading pillar = { true, false, 1920, 1080, 0, 0, 240, 240, { 250, 240, 200, 180 } };

			memset(&s, 0, sizeof(s));
			seq = 0; got = 0;
			for (i = 0; i < 400; i++)
				got |= asp_step(&s, seq++, &titles, 4, 24, 144, false, &f);
			CHECK("asp_titles_on_black_first", !got && !s.cur, "got %u", got);
			for (i = 0; i < 8 && !got; i++)
				got = asp_step(&s, seq++, &pillar, 4, 24, 144, false, &f);
			CHECK("asp_lit_edges_are_bars", got == 133, "got %u", got);
		}
		/* A scope scene from a cut, the picture black along its
		 * foot (one edge of the pair lit): bars. A 16:9 scene dark at one side:
		 * fewer bars, at once. A wipe into scope, the bars a few rows a frame:
		 * taken as from a cut */
		{
			struct asp_reading f4k = { true, false, 3840, 2160, 0, 0, 0, 0, { 200, 200, 200, 200 } };
			struct asp_reading sc = { true, false, 3840, 2160, 263, 263, 0, 0, { 113, 36, 85, 52 } };
			struct asp_reading side = { true, false, 3840, 2160, 0, 0, 0, 51, { 196, 170, 28, 3 } };
			struct asp_reading wipe = f4k;
			u32 when = 0, cut;

			memset(&s, 0, sizeof(s));
			seq = 0; got = 0;
			for (i = 0; i < 30; i++)
				asp_step(&s, seq++, &f4k, 4, 24, 144, false, &f);
			cut = seq;
			for (i = 0; i < 40 && !got; i++, seq++) {
				got = asp_step(&s, seq, &sc, 4, 24, 144, false, &f);
				when = seq;
			}
			CHECK("asp_one_edge_of_the_pair_lit", got == 235 && f == cut && when == cut + 7, "got %u from %u at %u", got, f, when);
			cut = seq; got = 0;
			for (i = 0; i < 40 && !got; i++, seq++) {
				side.r = 30 + (i * 13) % 40;
				got = asp_step(&s, seq, &side, 4, 24, 144, false, &f);
				when = seq;
			}
			CHECK("asp_full_frame_dark_side", got == 178 && when <= cut + 4, "got %u from %u at %u (cut %u)", got, f, when, cut);
			for (i = 0; i < 30; i++)
				asp_step(&s, seq++, &f4k, 4, 24, 144, false, &f);
			got = 0;
			for (i = 0; i < 12; i++) {			/* the wipe: 22 rows a frame */
				wipe.t = wipe.b = (i + 1) * 22 > 263 ? 263 : (i + 1) * 22;
				asp_step(&s, seq++, &wipe, 4, 24, 144, false, &f);
			}
			cut = seq;
			for (i = 0; i < 60 && !got; i++, seq++) {
				got = asp_step(&s, seq, &sc, 4, 24, 144, false, &f);
				when = seq;
			}
			CHECK("asp_wipe_is_a_cut", got == 235 && when <= cut + 8, "got %u from %u at %u (wipe ended %u)", got, f, when, cut);
		}
		/* a film that starts with a subtitle in its bottom bar: the top bar
		 * alone, after `slow` frames, darker frames between not counted; even
		 * bars at once; not beside an edge hardly lit, nor with picture in the
		 * bar now and then, nor a bar too shallow for text */
		{
			struct asp_reading st = { true, false, 1920, 1080, 131, 66, 0, 0, { 200, 30, 200, 200 } };
			struct asp_reading even = { true, false, 1920, 1080, 131, 130, 0, 0, { 200, 200, 200, 200 } };
			struct asp_reading deep = { true, false, 1920, 1080, 200, 66, 0, 0, { 200, 30, 200, 200 } };
			struct asp_reading lit = { true, false, 1920, 1080, 40, 66, 0, 0, { 200, 30, 200, 200 } };
			struct asp_reading dim = st, thin = st;
			u32 when = 0;

			memset(&s, 0, sizeof(s));
			seq = 0; got = 0;
			for (i = 0; i < 400 && !got; i++, seq++) {
				st.b = 62 + i / 40 % 8;
				got = asp_step(&s, seq, i % 50 == 49 ? &deep : &st, 4, 24, 144, false, &f);
				when = seq;
			}
			CHECK("asp_starts_with_a_subtitle", got == 235 && f == 0 && when == 145, "got %u from %u at %u", got, f, when);
			got = 0;
			for (i = 0; i < 100; i++)
				got |= asp_step(&s, seq++, i < 50 ? &even : &st, 4, 24, 144, false, &f);
			CHECK("asp_subtitle_gone_same_ratio", !got && s.cur == 235, "got %u", got);
			for (i = 0; i < 4; i++)
				got |= asp_step(&s, seq++, &full, 4, 24, 144, false, &f);
			CHECK("asp_top_alone_put_right", got == 178, "got %u", got);

			memset(&s, 0, sizeof(s));
			seq = 0; got = 0;
			for (i = 0; i < 50; i++)
				asp_step(&s, seq++, &st, 4, 24, 144, false, &f);
			for (i = 0; i < 4; i++)
				got |= asp_step(&s, seq++, &even, 4, 24, 144, false, &f);
			CHECK("asp_even_bars_first", got == 235 && f == 50, "got %u from %u", got, f);

			dim.edge[0] = 20;
			thin.t = 34; thin.b = 21;
			got = 0;
			memset(&s, 0, sizeof(s));
			for (i = 0; i < 600; i++)
				got |= asp_step(&s, i, &dim, 4, 24, 144, false, &f);
			memset(&s, 0, sizeof(s));
			for (i = 0; i < 600; i++)
				got |= asp_step(&s, i, &thin, 4, 24, 144, false, &f);
			memset(&s, 0, sizeof(s));
			for (i = 0; i < 600; i++)
				got |= asp_step(&s, i, i % 100 == 99 ? &lit : &st, 4, 24, 144, false, &f);
			CHECK("asp_top_alone_not_enough", !got, "got %u", got);
		}
		/* a paused 2.35 film, the player's title strip on the picture's top
		 * edge (as recorded: 281 and 263 rows, which read 2.39): no switch,
		 * at either edge, also after a cut; both bars deeper is one. The
		 * strip follows the ratio reported, 30 frames later: no loop, from
		 * a picture first read with the strip on it too */
		{
			struct asp_reading sc = { true, false, 3840, 2160, 263, 263, 0, 0, { 255, 255, 220, 225 } };
			struct asp_reading top = { true, false, 3840, 2160, 281, 263, 0, 0, { 13, 255, 222, 232 } };
			struct asp_reading foot = { true, false, 3840, 2160, 263, 281, 0, 0, { 255, 13, 222, 232 } };
			struct asp_reading both = { true, false, 3840, 2160, 277, 277, 0, 0, { 255, 255, 220, 225 } };
			struct asp_reading blk = { true, true, 3840, 2160, 0, 0, 0, 0 };
			u32 k2, sw, placed, moved;

			CHECK("asp_strip_reads_239", asp_snap(asp_ratio1000(&top), 235) == 239, "%u", asp_ratio1000(&top));
			for (k2 = 0; k2 < 4; k2++) {
				memset(&s, 0, sizeof(s));
				seq = 0; got = 0;
				for (i = 0; i < 30; i++)
					asp_step(&s, seq++, &sc, 4, 24, 144, false, &f);
				if (k2 & 2)
					asp_step(&s, seq++, &blk, 4, 24, 144, false, &f);
				for (i = 0; i < 1000; i++)
					got |= asp_step(&s, seq++, k2 & 1 ? &foot : &top, 4, 24, 144, false, &f);
				CHECK(k2 & 1 ? "asp_strip_at_the_foot" : "asp_strip_at_the_top", !got && s.cur == 235, "got %u", got);
			}
			for (i = 0; i < 200 && !got; i++)
				got = asp_step(&s, seq++, &both, 4, 24, 144, false, &f);
			CHECK("asp_both_deeper_still_taken", got == 239 && i == 144, "got %u after %u", got, i);
			for (k2 = 0; k2 < 2; k2++) {	/* the loop; k2: the strip there from the start */
				memset(&s, 0, sizeof(s));
				placed = k2 ? 235 : 0; moved = 0; sw = 0;
				for (i = 0; i < 2000; i++) {
					got = asp_step(&s, i, placed == 235 ? &top : &sc, 4, 24, 144, false, &f);
					if (got) {
						sw++;
						moved = i;
					}
					if (sw && i == moved + 30)
						placed = s.cur;
				}
				CHECK(k2 ? "asp_strip_from_the_start" : "asp_strip_no_loop", sw == (k2 ? 2 : 1) && s.cur == 235,
				      "%u switches, cur %u", sw, s.cur);
			}
		}
		/* off */
		memset(&s, 0, sizeof(s));
		got = 0;
		for (i = 0; i < 300; i++)
			got |= asp_step(&s, i, i < 100 ? &scope : &full, 0, 24, 144, false, &f);
		CHECK("asp_off", !got && !s.cur, "got %u", got);
	}
	return fails != 0;
}
