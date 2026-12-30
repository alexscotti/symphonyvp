/* SPDX-License-Identifier: GPL-2.0-or-later */
/* aspect_math.h - the picture's aspect ratio, frame by frame, decided inside
 * the look-ahead (aspect.h): pure, so the host test runs it on lists of bars
 * (tests/data/bars_*.txt).
 *
 * Each captured frame's bars (fbars.h) are a reading: the picture is the frame
 * less the top and bottom bars, and less the left and right ones (a pillarbox
 * is centred too: sides that differ are the smaller one twice). The top and
 * bottom bars are a film's when they are the same (within 1/ASP_EVEN of the
 * height). Bars that differ are no ratio: a subtitle in the bottom bar of a
 * 2.40 film can read 2.20 with the two added, and a 16:9 picture dark along
 * its foot for a shot can read 1.85 or 1.90. So a picture its source has moved
 * up or down is not followed here (vpapi's vote on the bars still finds it). A
 * reading within ASP_SNAP of a standard film ratio is that ratio, and within
 * ASP_STICK of the ratio now it is the ratio now (2.39 and 2.40 are a row
 * apart at 1080). Anything else (a subtitle in a bar, a dark scene reaching
 * into one) is no ratio: it changes nothing and ends a candidate. A black
 * frame (a fade, the black between two shots) and a frame not read change
 * nothing either.
 *
 * A film changes ratio at a cut: from one frame to the next the bars jump (or
 * black frames come between). A dark scene reaching into the bars moves them a
 * row or two a frame. So a new ratio becomes a candidate only on a jump: the
 * bars at least ASP_JUMP of the frame from the last frame read, or a black
 * frame before it. A ratio with FEWER bars than the one taken needs no jump:
 * picture where the bars were is no bars, whenever it shows (a dark shot taken
 * for a wider ratio may brighten without a cut). It is taken once it has read
 * the same for `hold` frames (twice that when the new ratio has more bars: a
 * dark scene is more likely to look like bars appearing than like bars going),
 * and from the candidate's FIRST frame: inside the look-ahead that frame has
 * not been shown yet. A ratio that comes on without a jump is taken after
 * `slow` frames in a row, from the first of them. The first ratio of a picture
 * is taken after `hold` frames, from its first frame.
 *
 * A film that starts with a subtitle in its bottom bar has no even bars until
 * the text goes. While no ratio is taken, the top bar alone then says it: a
 * bar beside a lit edge, deeper than the bottom one, that stands still for
 * `slow` frames with no picture in it, is taken as both (ASP_TOP_MIN and
 * wider: a narrower film's bars have no room for text). Even bars, whenever
 * they show, are taken first, as above.
 *
 * Once a ratio is taken, one with deeper top and bottom bars needs both of
 * them deeper: one alone is a dark edge or a player's overlay on it.
 *
 * From a picture that fills the frame (16:9) to a narrower one (a pillarbox:
 * 1.66, 1.37, 1.33) no ratio is taken unless `narrow` says so: the dark sides
 * of a 16:9 picture read as one far more often than a film turns narrower. The
 * first ratio of a picture is taken whatever it is. */
#ifndef VP_ASPECT_MATH_H
#define VP_ASPECT_MATH_H

/* standard ratios, x100 */
static const u32 asp_known[] = { 133, 137, 166, 178, 185, 190, 200, 220, 235, 239, 240, 255, 276 };
#define ASP_N_KNOWN	(sizeof(asp_known) / sizeof(asp_known[0]))
#define ASP_SNAP	12	/* per mille */
#define ASP_STICK	6	/* per mille */
#define ASP_EVEN	100	/* top and bottom bars the same, or one none, within 1/100 of the height */
#define ASP_SAME	270	/* a ratio being watched: its bars stay within 1/270 of the frame (4 rows at 1080) */
#define ASP_EDGE	51	/* a bar's picture edge is lit along at least 1/5 of it (of 255) */
#define ASP_TOP_MIN	200	/* the narrowest ratio the top bar alone may say (x100) */
#define ASP_JUMP	40
#define ASP_WIPE	32	/* bars that move 1/20 of the frame over this many frames: a wipe, as a cut */
#define ASP_BACK	32	/* readings after a cut in which a new ratio may still start */	/* the bars moved by at least 1/40 of the frame: a cut */

struct asp_reading {
	bool known;		/* false: not read (changes nothing) */
	bool black;		/* the whole frame black */
	u32 w, h;		/* the frame */
	u32 t, b, l, r;		/* its bars */
	u8 edge[4];		/* how much of the picture's edge beside each is lit, 1-255
				 * (fbars_math.h); 0: not measured */
};

struct asp_state {
	u32 cur, cur_from;	/* the ratio taken (x100; 0 none) and the frame it starts on */
	u32 cand, cand_from, cand_n;
	u32 slow_r, slow_from, slow_n;
	bool have_prev, prev_black;
	u32 pt, pb, pl, pr;	/* the last reading's bars */
	u32 cb[4], sb[4];	/* the bars the candidate and the slow one started on */
	u32 ub[4];		/* the bars of the ratio taken */
	u32 wb[ASP_WIPE][4], wn;	/* the last ASP_WIPE readings' bars, a ring (wn: how many so far) */
	bool cand_more;		/* the candidate has more bars than the ratio taken */
	u32 top_t, top_from, top_n;	/* no ratio yet: the top bar watched alone, its first frame, how many */
	u32 cand_gap;		/* frames in a row that neither count for it nor end it */
	/* the readings since the last jump (none of them the ratio taken), while
	 * they are at most ASP_BACK: a new ratio may start on any of them */
	u32 jn;			/* how many (ASP_BACK + 1: too long ago, or none) */
	u32 jseq[ASP_BACK], jb[ASP_BACK][4];
};

/* Are a reading's bars the ones in `at` (top bottom left right), each within
 * ASP_SAME of the frame? */
static inline bool asp_same_b(const u32 *b, u32 w, u32 h, const u32 *at)
{
	struct asp_reading q = { .w = w, .h = h, .t = b[0], .b = b[1], .l = b[2], .r = b[3] }, *rd = &q;

	u32 tv = rd->h / ASP_SAME > 2 ? rd->h / ASP_SAME : 2, th = rd->w / ASP_SAME > 2 ? rd->w / ASP_SAME : 2;
	u32 dt = rd->t > at[0] ? rd->t - at[0] : at[0] - rd->t, db = rd->b > at[1] ? rd->b - at[1] : at[1] - rd->b;
	u32 dl = rd->l > at[2] ? rd->l - at[2] : at[2] - rd->l, dr = rd->r > at[3] ? rd->r - at[3] : at[3] - rd->r;

	return dt <= tv && db <= tv && dl <= th && dr <= th;
}

/* Does a reading have more bars than `at`: any of them deeper (beyond
 * ASP_SAME)? Not by the ratios: a scope picture dark at both sides reads
 * 2.20, nearer the frame's ratio than 2.35, with more of the frame black. */
static inline bool asp_deeper_b(const u32 *b, u32 w, u32 h, const u32 *at)
{
	struct asp_reading q = { .w = w, .h = h, .t = b[0], .b = b[1], .l = b[2], .r = b[3] }, *rd = &q;

	u32 tv = rd->h / ASP_SAME > 2 ? rd->h / ASP_SAME : 2, th = rd->w / ASP_SAME > 2 ? rd->w / ASP_SAME : 2;

	return rd->t > at[0] + tv || rd->b > at[1] + tv || rd->l > at[2] + th || rd->r > at[3] + th;
}

/* Is a reading no evidence against bars `at`: none of its bars shallower
 * (beyond ASP_SAME)? A dark shot reads deeper bars than the film has; picture
 * where a bar should be is evidence. */
static inline bool asp_within(const u32 *bars, u32 w, u32 h, const u32 *at)
{
	u32 tv = h / ASP_SAME > 2 ? h / ASP_SAME : 2, th = w / ASP_SAME > 2 ? w / ASP_SAME : 2;

	return bars[0] + tv >= at[0] && bars[1] + tv >= at[1] && bars[2] + th >= at[2] && bars[3] + th >= at[3];
}

/* Are the bars that are new against `at` (deeper, beyond ASP_SAME) beside
 * edges lit along too little of them? A film's picture is lit along most of
 * its edge in most frames. Text or a logo on black, and the dark sides of a
 * shot, are lit along little: opening titles on black can read as a pillarbox,
 * and would be taken as the picture's first ratio. The top and bottom bars are
 * judged together, and the two sides: one edge of the pair lit is a film's (a
 * dark film's picture is often black along one edge). An edge not measured (0)
 * passes. */
static inline bool asp_weak(const struct asp_reading *rd, const u32 *bar, const u32 *at)
{
	u32 tv = rd->h / ASP_SAME > 2 ? rd->h / ASP_SAME : 2, th = rd->w / ASP_SAME > 2 ? rd->w / ASP_SAME : 2;
	u32 tol[4] = { tv, tv, th, th };
	unsigned int k;

	for (k = 0; k < 4; k += 2) {
		bool deeper = bar[k] > at[k] + tol[k] || bar[k + 1] > at[k + 1] + tol[k + 1];
		u32 best = rd->edge[k] > rd->edge[k + 1] ? rd->edge[k] : rd->edge[k + 1];

		if (deeper && rd->edge[k] && rd->edge[k + 1] && best < ASP_EDGE)
			return true;
	}
	return false;
}

/* Of the top and bottom bars, is one deeper than in `at` (beyond ASP_SAME)
 * and the other not? A film's bars are centred, so a narrower band of picture
 * deepens both. One alone is the picture dark along that edge, or a player's
 * overlay on it (a title strip shown while paused): 281 and 263 rows of a
 * 2.35 film at 2160 are even enough to read 2.39. An overlay the player
 * places by the ratio this box reports would move with each switch, and
 * switch it back. */
static inline bool asp_one_deeper(const u32 *b, u32 h, const u32 *at)
{
	u32 tv = h / ASP_SAME > 2 ? h / ASP_SAME : 2;

	return (b[0] > at[0] + tv) != (b[1] > at[1] + tv);
}

static inline void asp_bars_of(const struct asp_reading *rd, u32 *at)
{
	at[0] = rd->t; at[1] = rd->b; at[2] = rd->l; at[3] = rd->r;
}

/* |a / b - 1| in per mille */
static inline u32 asp_off(u32 a, u32 b)
{
	return a > b ? (a - b) * 1000 / b : (b - a) * 1000 / b;
}

/* The reading's ratio x1000; 0: no picture. */
static inline u32 asp_ratio1000(const struct asp_reading *rd)
{
	u32 near = rd->l < rd->r ? rd->l : rd->r, far = rd->l < rd->r ? rd->r : rd->l;
	u32 wide = rd->w / ASP_EVEN > 2 ? rd->w / ASP_EVEN : 2;
	/* a pillarbox is centred: sides that differ are the smaller one twice
	 * (a 16:9 picture dark at one side is still 16:9, not no ratio at all) */
	u32 side = far - near <= wide ? near + far : 2 * near;
	u32 even = rd->h / ASP_EVEN > 2 ? rd->h / ASP_EVEN : 2;
	u32 lo = rd->t < rd->b ? rd->t : rd->b, hi = rd->t < rd->b ? rd->b : rd->t;
	u32 pw, ph;

	if (rd->t + rd->b >= rd->h || side >= rd->w)
		return 0;
	if (hi - lo > even)			/* not centred: one edge of the picture is dark */
		return 0;
	pw = rd->w - side;
	ph = rd->h - rd->t - rd->b;
	return (u32)((u64)pw * 1000 / ph);
}

/* The standard ratio (x100) a ratio x1000 is, `cur` first (ASP_STICK); 0: none. */
static inline u32 asp_snap(u32 r1000, u32 cur)
{
	u32 best = 0, best_off = ~0u;
	unsigned int i;

	if (!r1000)
		return 0;
	if (cur && asp_off(r1000, cur * 10) <= ASP_STICK)
		return cur;
	for (i = 0; i < ASP_N_KNOWN; i++) {
		u32 o = asp_off(r1000, asp_known[i] * 10);

		if (o < best_off) {
			best_off = o;
			best = asp_known[i];
		}
	}
	return best_off <= ASP_SNAP ? best : 0;
}


static inline u32 asp_absdiff(u32 a, u32 b)
{
	return a > b ? a - b : b - a;
}

/* The ratio (x100) the top bar alone says, the bottom one being shallower (a
 * subtitle in it): the picture less the top bar twice. 0: none. A bottom bar
 * of nothing is no subtitle: a picture moved down by its source, or one dark
 * along its top. */
static inline u32 asp_top_ratio(const struct asp_reading *rd)
{
	u32 even = rd->h / ASP_EVEN > 2 ? rd->h / ASP_EVEN : 2;
	u32 th = rd->w / ASP_SAME > 2 ? rd->w / ASP_SAME : 2;
	struct asp_reading q = *rd;
	u32 r;

	if (rd->b <= even || rd->t <= rd->b + even || (rd->l < rd->r ? rd->l : rd->r) > th)
		return 0;
	if (rd->edge[0] && rd->edge[0] < ASP_EDGE)
		return 0;
	q.b = q.t;
	q.l = q.r = 0;
	r = asp_snap(asp_ratio1000(&q), 0);
	return r >= ASP_TOP_MIN ? r : 0;
}

/* One frame's reading. Returns the ratio taken (x100) when it changes, with
 * *from the frame it starts on; 0 otherwise. hold 0: never. `ahead`: the
 * frames read before a frame is shown (hold.c's hold_ahead); a hold longer
 * than that is cut to it (1 at least, 2 for more bars), so the ratio is
 * still taken before its first frame is shown, on what the look-ahead has,
 * rather than after it. */
static inline u32 asp_step(struct asp_state *s, u32 seq, const struct asp_reading *rd,
			   u32 hold, u32 ahead, u32 slow, bool narrow, u32 *from)
{
	u32 r, r1000, need, move, now[4];
	bool jump, more;

	if (!hold || !rd->known || !rd->w || !rd->h)
		return 0;
	if (rd->black) {
		s->prev_black = true;
		return 0;
	}
	move = asp_absdiff(rd->t, s->pt) + asp_absdiff(rd->b, s->pb) +
	       asp_absdiff(rd->l, s->pl) + asp_absdiff(rd->r, s->pr);
	jump = !s->have_prev || s->prev_black || move * ASP_JUMP >= rd->h;
	s->have_prev = true;
	s->prev_black = false;
	s->pt = rd->t; s->pb = rd->b; s->pl = rd->l; s->pr = rd->r;
	asp_bars_of(rd, now);
	{
		/* sides that differ: the smaller one twice (asp_ratio1000), so
		 * the dark side of a picture, which moves, is no bar that moves */
		u32 wide = rd->w / ASP_EVEN > 2 ? rd->w / ASP_EVEN : 2;
		u32 near = now[2] < now[3] ? now[2] : now[3], far = now[2] < now[3] ? now[3] : now[2];

		if (far - near > wide)
			now[2] = now[3] = near;
	}
	/* A film may wipe from one ratio to the next, the bars moving a few
	 * rows a frame and never a jump: the bars against those of ASP_WIPE
	 * frames ago. A dark scene reaching into the bars moves them less. */
	{
		u32 *old = s->wb[s->wn % ASP_WIPE];

		if (s->wn >= ASP_WIPE) {
			u32 far_move = asp_absdiff(now[0], old[0]) + asp_absdiff(now[1], old[1]) +
				       asp_absdiff(now[2], old[2]) + asp_absdiff(now[3], old[3]);

			if (far_move * (ASP_JUMP / 2) >= rd->h)
				jump = true;
		}
		memcpy(old, now, sizeof(now));
		s->wn++;
	}

	r1000 = asp_ratio1000(rd);
	r = asp_snap(r1000, s->cur);
	/* a ratio being watched holds a reading within ASP_STICK of it, as the
	 * one taken does (a bar a row deeper on every other frame) */
	if (r && r != s->cur) {
		if (s->cand && asp_off(r1000, s->cand * 10) <= ASP_STICK)
			r = s->cand;
		else if (s->slow_r && asp_off(r1000, s->slow_r * 10) <= ASP_STICK)
			r = s->slow_r;
	}
	/* the frame filled, and a narrower picture: not taken (unless asked for) */
	if (!narrow && r && r < s->cur && s->cur == asp_snap((u32)((u64)rd->w * 1000 / rd->h), 0))
		r = 0;

	/* bars beside an edge hardly lit are no reading of a ratio (a candidate
	 * they fit is kept, as by any darker frame) */
	if (r && r != s->cur) {
		static const u32 none[4];

		if (asp_weak(rd, now, s->cur ? s->ub : none))
			r = 0;
	}

	/* top and bottom bars, one deeper and the other still the ratio taken's:
	 * a dark edge of the same picture (asp_one_deeper) */
	if (r && r != s->cur && s->cur && asp_one_deeper(now, rd->h, s->ub))
		r = 0;

	/* No ratio yet, and a subtitle in the bottom bar: the top bar alone. A
	 * reading with picture in the bar watched ends it; a darker one does not. */
	if (!s->cur && slow) {
		u32 tv = rd->h / ASP_SAME > 2 ? rd->h / ASP_SAME : 2, top = asp_top_ratio(rd);

		if (s->top_n && rd->t + tv < s->top_t)
			s->top_n = 0;
		if (top && !s->top_n) {
			s->top_t = rd->t;
			s->top_from = seq;
		}
		if (top && asp_absdiff(rd->t, s->top_t) <= tv && ++s->top_n >= slow) {
			*from = s->top_from;
			s->ub[0] = s->ub[1] = s->top_t;
			s->ub[2] = s->ub[3] = 0;
			s->cur = top;
			s->cur_from = *from;
			s->cand = s->cand_n = 0;
			s->slow_r = s->slow_n = 0;
			s->top_n = 0;
			s->jn = ASP_BACK + 1;
			return top;
		}
	}

	/* The readings since the last cut. A new ratio's first shot may be dark
	 * (deeper bars, uneven ones: no ratio), so the ratio may start on any of
	 * the first ASP_BACK readings after the cut, not only on its frame (a
	 * scope scene from a cut into a dark shot, its first clean frame a few
	 * frames in and no cut after it). A reading of the ratio
	 * taken ends that. */
	if (r && r == s->cur)
		s->jn = ASP_BACK + 1;
	else if (jump && s->jn > ASP_BACK)	/* a cut soon after one: the same run */
		s->jn = 0;
	if (s->jn < ASP_BACK) {
		s->jseq[s->jn] = seq;
		memcpy(s->jb[s->jn], now, sizeof(now));
		s->jn++;
	} else {
		s->jn = ASP_BACK + 1;
	}

	/* The candidate. A film's bars stand still: the dark edges of a picture
	 * that add up to a ratio move with it, a column or a row a
	 * frame. A reading that is not its bars but shows no picture where
	 * they are (a darker frame: deeper bars) neither counts nor ends it, for
	 * as many frames in a row as it needs; picture inside its bars, or the
	 * ratio taken again, ends it. */
	if (s->cand) {
		need = s->cand_more ? 2 * hold : hold;
		if (r == s->cand && asp_same_b(now, rd->w, rd->h, s->cb)) {
			s->cand_n++;
			s->cand_gap = 0;
		} else if (r != s->cur && asp_within(now, rd->w, rd->h, s->cb) && ++s->cand_gap <= need) {
			;
		} else {
			s->cand = s->cand_n = 0;
		}
	}
	if (!r || r == s->cur) {
		if (r)
			s->cand = s->cand_n = 0;
		s->slow_r = s->slow_n = 0;
		return 0;
	}
	more = s->cur && asp_deeper_b(now, rd->w, rd->h, s->ub);
	/* a new one: after a cut; or with fewer bars than the ratio taken at
	 * any time (picture where the bars were is no bars) */
	if (!s->cand && (jump || s->jn <= ASP_BACK || !more)) {
		s->cand = r;
		s->cand_from = seq;
		s->cand_n = 1;
		s->cand_gap = 0;
		s->cand_more = more;
		memcpy(s->cb, now, sizeof(now));
		/* more bars: from the cut's first frame, if every reading since
		 * then showed no picture in them */
		if (more && s->jn <= ASP_BACK) {
			u32 k = s->jn - 1;

			while (k > 0 && asp_within(s->jb[k - 1], rd->w, rd->h, s->cb))
				k--;
			s->cand_from = s->jseq[k];
		}
	}
	if (s->slow_r == r && asp_same_b(now, rd->w, rd->h, s->sb)) {
		s->slow_n++;
	} else {
		s->slow_r = r;
		s->slow_from = seq;
		s->slow_n = 1;
		memcpy(s->sb, now, sizeof(now));
	}
	need = s->cand && s->cand_more ? 2 * hold : hold;
	/* never more than the look-ahead holds; but more bars never on one
	 * frame alone: one frame of a dark shot can read as a wider ratio */
	if (need > ahead)
		need = max_t(u32, ahead, s->cand && s->cand_more ? 2 : 1);
	if (s->cand == r && s->cand_n >= need) {
		*from = s->cand_from;
		memcpy(s->ub, s->cb, sizeof(s->ub));
	} else if (slow && s->slow_n >= slow) {
		*from = s->slow_from;
		memcpy(s->ub, s->sb, sizeof(s->ub));
	} else {
		return 0;
	}
	s->cur = r;
	s->cur_from = *from;
	s->cand = s->cand_n = 0;
	s->slow_r = s->slow_n = 0;
	s->jn = ASP_BACK + 1;
	return r;
}

#endif
