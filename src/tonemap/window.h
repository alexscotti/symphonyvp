/* SPDX-License-Identifier: GPL-2.0-or-later */
/* window.h - the measurement window: which part of the frame the VD1
 * histogram counts (whole, without the black bars, a manual window), the bar
 * search and its probes. Included once by tonemap_main.c, which declares the
 * module parameters, and by the host test (tests/tonemap_logic_test.c), which
 * emulates kernel patch 0003. The includer provides
 * vp_hdr_hist_window_set/get (patch 0003) and vp_frame_size (the frame the
 * histogram is counted on, VPP_PREBLEND_H_SIZE). */
#ifndef VP_WINDOW_H
#define VP_WINDOW_H

static uint window_mode = 1;
static char window[48];
static char picture[48] = "";
static char bars[48] = "";
static char bars_state[48] = "off";
static char crop[48] = "";
static char crop_seen[48] = "";
#ifndef VP_ASPECT_H
static const char *crop_now(void)	/* aspect.h: the placed frame's crop while it places them */
{
	return crop;
}
#endif
static u32 crop_t, crop_l, crop_b, crop_r;
static bool flip;			/* rows searched from the bottom (crop_t > crop_b) */

#define PROBE_EVERY	12	/* one probe in this many frames while searching */
#define CHECK_EVERY	48	/* and once the bars are found (each costs ~3 frames) */
#define PROBE_ROWS	8	/* thickness of a verification band */
#define SUB_BAND_PCT	15	/* mode 2: the bottom of the picture left out */
#define GROW_DIV	40	/* the band inside the picture's edge: 1/40 of the frame */

enum probe_kind { P_NONE, P_TOP, P_LEFT, P_TOP_OK, P_BOTTOM_L, P_BOTTOM_R,
		  P_LEFT_OK, P_RIGHT_T, P_RIGHT_B, P_GROW_T, P_GROW_L };

static struct {
	u32 w, h;			/* the part shown (from a whole-frame histogram) */
	u32 fw, fh;			/* the frame: that plus the crop */
	u32 top, left;			/* confirmed bars (bottom = top, right = left) */
	bool bottom_ok, right_ok;	/* the mirrored bar checked black */
	u32 lo, hi;			/* binary search interval */
	enum probe_kind searching;	/* P_TOP / P_LEFT while a search runs */
	enum probe_kind probe;		/* the probe in flight */
	u32 pw[4];			/* its window */
	unsigned int since;		/* frames since the last probe */
	unsigned int verify;		/* rotates the checks */
	unsigned int mismatch;		/* frames the hardware counted another window */
} lb;

/* All counts of the window above the black bins are noise: a black band. */
static bool band_black(const int *hist, u32 pixels)
{
	u32 lit = 0;
	int i;

	for (i = 3; i < VP_TM_BINS; i++)
		lit += hist[i] > 0 ? hist[i] : 0;
	return lit <= max_t(u32, 16, pixels / 2000);
}

/* A window's rows mirrored (the search runs from the bottom). */
static void mirror_rows(u32 *pw)
{
	u32 vs = pw[2], ve = pw[3];

	if (!flip)
		return;
	pw[2] = lb.h - 1 - ve;
	pw[3] = lb.h - 1 - vs;
}

static void picture_window(u32 *pw)
{
	u32 top = lb.top, bottom = lb.bottom_ok ? lb.top : 0;
	u32 left = lb.left, right = lb.right_ok ? lb.left : 0;

	pw[0] = left;
	pw[1] = lb.w - 1 - right;
	pw[2] = top;
	pw[3] = lb.h - 1 - bottom;
	if (window_mode == 4) {		/* the bars found, the whole frame measured */
		pw[0] = 0; pw[1] = lb.w - 1; pw[2] = 0; pw[3] = lb.h - 1;
		return;
	}
	mirror_rows(pw);
	if (window_mode == 2)		/* the subtitle band: always the bottom */
		pw[3] -= (pw[3] - pw[2]) * SUB_BAND_PCT / 100;
}

static void probe_window(enum probe_kind k, u32 *pw)
{
	u32 w = lb.w, h = lb.h, mid = (lb.lo + lb.hi + 1) / 2;

	pw[0] = 0; pw[1] = w - 1; pw[2] = 0; pw[3] = h - 1;
	switch (k) {
	case P_TOP:	pw[3] = mid - 1; break;				/* rows 0..mid-1 */
	case P_LEFT:	pw[1] = mid - 1; break;
	case P_TOP_OK:	pw[3] = lb.top - 1; break;
	case P_BOTTOM_L: pw[2] = h - lb.top; pw[1] = w / 4; break;	/* away from the centre */
	case P_BOTTOM_R: pw[2] = h - lb.top; pw[0] = w - 1 - w / 4; break;
	case P_LEFT_OK:	pw[1] = lb.left - 1; break;
	case P_RIGHT_T:	pw[0] = w - lb.left; pw[3] = h / 4; break;
	case P_RIGHT_B:	pw[0] = w - lb.left; pw[2] = h - 1 - h / 4; break;
	case P_GROW_T:	pw[2] = lb.top; pw[3] = lb.top + max_t(u32, PROBE_ROWS, h / GROW_DIV) - 1; break;
	case P_GROW_L:	pw[0] = lb.left; pw[1] = lb.left + max_t(u32, PROBE_ROWS, w / GROW_DIV) - 1; break;
	default: break;
	}
	mirror_rows(pw);
}

static void bars_reset(void)
{
	lb.top = lb.left = 0;
	lb.bottom_ok = lb.right_ok = false;
	lb.searching = P_TOP;
	lb.lo = 0;
	lb.hi = lb.h / 3;		/* wider than 2.76:1 is not a film */
	lb.probe = P_NONE;
}

/* Bars the picture names itself (a standard Dolby Vision picture's metadata,
 * level 5: left right top bottom in pixels of the source's frame, sw x sh),
 * taken at once instead of searched for: the search needs some 20 probes of 12 frames each. Taken only
 * when they change, so what the checks below correct stands until the picture
 * says otherwise; the checks go on as for bars the search found (picture
 * inside a bar: searched again; black inside the edge: searched outward). Not
 * taken, and the search left to it: before the frame is learned, with a crop
 * (the search runs on the part shown), bars that are not the same on both
 * sides (the search's own limit) or wider than it would find.
 *
 * The window is in the histogram's frame, which is the output's: a 2160p
 * picture shown at 1080p names bars of 276 rows that are 138 there. They are
 * scaled to it (rounded down: a row of bar left in the window is black).
 * Unscaled, 276 passed for bars of the 1080 rows and the window left out
 * rows of picture until a check found picture in the bar. */
static u32 given[6];
static bool given_have;

static void bars_given(u32 l, u32 r, u32 t, u32 b, u32 sw, u32 sh)
{
	if (given_have && given[0] == l && given[1] == r && given[2] == t && given[3] == b &&
	    given[4] == sw && given[5] == sh)
		return;
	if (!lb.w)
		return;			/* asked again once the frame is learned */
	given_have = true;
	given[0] = l; given[1] = r; given[2] = t; given[3] = b; given[4] = sw; given[5] = sh;
	if (crop_t || crop_b || crop_l || crop_r || t != b || l != r || !sw || !sh)
		return;
	t = (u32)((u64)t * lb.h / sh);
	l = (u32)((u64)l * lb.w / sw);
	if (t >= lb.h / 3 || l >= lb.w / 4)
		return;
	lb.top = t;
	lb.left = l;
	lb.bottom_ok = t > 0;
	lb.right_ok = l > 0;
	lb.searching = P_NONE;
	lb.probe = P_NONE;
	lb.since = 0;
}

/* Nothing names the bars (another input): the next ones named are new. */
static void bars_not_given(void)
{
	given_have = false;
}

/* The next probe, or P_NONE when nothing needs one this time. */
static enum probe_kind next_probe(void)
{
	if (lb.searching == P_TOP || lb.searching == P_LEFT) {
		if (lb.lo < lb.hi)
			return lb.searching;
		if (lb.searching == P_TOP) {
			lb.top = lb.lo < PROBE_ROWS ? 0 : lb.lo;
			lb.searching = P_LEFT;
			lb.lo = lb.left;	/* 0 after a reset; outward from it after a grow */
			lb.hi = lb.w / 4;	/* narrower than 1.33:1 in 16:9 is not a film */
			if (lb.lo >= lb.hi)
				lb.lo = 0;
			return P_LEFT;
		}
		lb.left = lb.lo < PROBE_ROWS ? 0 : lb.lo;
		lb.searching = P_NONE;
	}
	/* checks, in turn */
	switch (lb.verify++ % 8) {
	case 6: return lb.top + max_t(u32, PROBE_ROWS, lb.h / GROW_DIV) < lb.h / 3 ? P_GROW_T : P_NONE;
	case 7: return lb.left + max_t(u32, PROBE_ROWS, lb.w / GROW_DIV) < lb.w / 4 ? P_GROW_L : P_NONE;
	case 0: return lb.top ? P_TOP_OK : P_NONE;
	case 1: return lb.top ? P_BOTTOM_L : P_NONE;
	case 2: return lb.top ? P_BOTTOM_R : P_NONE;
	case 3: return lb.left ? P_LEFT_OK : P_NONE;
	case 4: return lb.left ? P_RIGHT_T : P_NONE;
	default: return lb.left ? P_RIGHT_B : P_NONE;
	}
}

static void probe_result(bool black)
{
	u32 mid = (lb.lo + lb.hi + 1) / 2;

	switch (lb.probe) {
	case P_TOP:
	case P_LEFT:
		if (black)
			lb.lo = mid;		/* the bar reaches at least mid */
		else
			lb.hi = mid - 1;
		break;
	case P_TOP_OK:
	case P_LEFT_OK:
		if (!black)			/* picture inside a bar: start again */
			bars_reset();
		break;
	case P_BOTTOM_L:
		lb.bottom_ok = black;
		break;
	case P_BOTTOM_R:
		lb.bottom_ok = lb.bottom_ok && black;
		break;
	case P_RIGHT_T:
		lb.right_ok = black;
		break;
	case P_RIGHT_B:
		lb.right_ok = lb.right_ok && black;
		break;
	case P_GROW_T:			/* black inside the edge: search outward */
		if (black) {
			lb.searching = P_TOP;
			lb.lo = lb.top;
			lb.hi = lb.h / 3;
			lb.bottom_ok = false;
		}
		break;
	case P_GROW_L:
		if (black) {
			lb.searching = P_LEFT;
			lb.lo = lb.left;
			lb.hi = lb.w / 4;
			lb.right_ok = false;
		}
		break;
	default:
		break;
	}
	lb.probe = P_NONE;
}

/* Per frame: true when this frame's histogram is the picture's (publish it). */
/* Why the last frame was or was not published (window_state, window_why):
 * read-only diagnostics, measured 2026-12-06 when publishing stopped after
 * an SDR clip. */
enum { W_WHOLE, W_MANUAL, W_NEW_CROP, W_NOT_FRESH, W_LEARN_NOT_WHOLE, W_LEARNED, W_FRAME_CHANGED,
       W_PROBE_WAIT, W_PROBE_DONE, W_NOT_WANTED, W_RELEARN, W_PUBLISHED, W_N };
#define RELEARN_AFTER 48		/* frames the hardware counts another window: ~2 s at 24 Hz */
static const char *const w_names[W_N] = { "whole", "manual", "new_crop", "not_fresh", "learn_not_whole",
	"learned", "frame_changed", "probe_wait", "probe_done", "not_wanted", "relearn", "published" };
static unsigned long w_count[W_N];
static char window_state[200] = "";


/* The bars in frame pixels, top bottom left right as shown: with flip the
 * searched edge (lb.top) is the bottom one. */
static void bars_frame(u32 *t, u32 *b, u32 *l, u32 *r)
{
	u32 near = READ_ONCE(lb.top), far = READ_ONCE(lb.bottom_ok) ? near : 0;

	*t = (flip ? far : near) + crop_t;
	*b = (flip ? near : far) + crop_b;
	*l = READ_ONCE(lb.left) + crop_l;
	*r = (READ_ONCE(lb.right_ok) ? READ_ONCE(lb.left) : 0) + crop_r;
}

static bool measure_window_do(const int *hist, u32 pixels, u32 *cur, u32 *want, int *why)
{
	bool fresh = vp_hdr_hist_window_get(cur);
	unsigned int m = READ_ONCE(window_mode);

	if (m == 0 || m > 4) {
		vp_hdr_hist_window_set(0, 0, 0, 0, 0);
		lb.w = 0;
		scnprintf(picture, sizeof(picture), "whole frame");
		bars[0] = 0;
		scnprintf(bars_state, sizeof(bars_state), "off");
		*why = W_WHOLE;
		return true;
	}
	if (m == 3) {
		unsigned int hs, he, vs, ve;

		lb.w = 0;			/* no bars: learned again on the way back */
		if (sscanf(window, "%u %u %u %u", &hs, &he, &vs, &ve) == 4 && hs <= he && vs <= ve) {
			vp_hdr_hist_window_set(1, hs, he, vs, ve);
			scnprintf(picture, sizeof(picture), "%u %u %u %u", cur[0], cur[1], cur[2], cur[3]);
		} else {
			vp_hdr_hist_window_set(0, 0, 0, 0, 0);
		}
		*why = fresh ? W_MANUAL : W_NOT_FRESH;
		return fresh;
	}
	if (strncmp(crop_now(), crop_seen, sizeof(crop_seen))) {	/* a new crop: learn again */
		unsigned int t = 0, l = 0, b = 0, r = 0;

		memcpy(crop_seen, crop_now(), sizeof(crop_seen));
		crop_seen[sizeof(crop_seen) - 1] = 0;
		if (sscanf(crop_seen, "%u %u %u %u", &t, &l, &b, &r) != 4 ||
		    t > 8191 || l > 8191 || b > 8191 || r > 8191)	/* past any frame: none */
			t = l = b = r = 0;
		crop_t = t; crop_l = l; crop_b = b; crop_r = r;
		flip = t > b;
		lb.w = 0;
		vp_hdr_hist_window_set(0, 0, 0, 0, 0);
		*why = W_NEW_CROP;
		return false;
	}
	if (!fresh) {
		*why = W_NOT_FRESH;
		return false;			/* the window is changing */
	}
	if (lb.w == 0) {			/* learn the frame from a whole-frame count */
		u32 fw, fh;

		vp_hdr_hist_window_set(0, 0, 0, 0, 0);
		if (cur[0] != 0 || cur[2] != 0 ||
		    (vp_frame_size(&fw, &fh) && (cur[1] + 1 != fw || cur[3] + 1 != fh))) {
			*why = W_LEARN_NOT_WHOLE;	/* an earlier window still counted */
			return false;
		}
		lb.w = cur[1] + 1;		/* the part shown (the crop is already off) */
		lb.h = cur[3] + 1;
		lb.fw = lb.w + crop_l + crop_r;
		lb.fh = lb.h + crop_t + crop_b;
		bars_reset();
		given_have = false;	/* a frame learned again: the picture's own bars taken again */
		*why = W_LEARNED;
		return true;
	}
	{
		/* The frame changed size (a new signal, another output mode): the
		 * hardware clamps a request only down, so a frame that grew would
		 * keep counting the old part of it for ever. */
		u32 fw, fh;

		if (vp_frame_size(&fw, &fh) && (fw != lb.w || fh != lb.h)) {
			lb.w = 0;
			lb.probe = P_NONE;
			lb.mismatch = 0;
			vp_hdr_hist_window_set(0, 0, 0, 0, 0);
			*why = W_FRAME_CHANGED;
			return false;
		}
	}
	if (lb.probe != P_NONE) {
		if (memcmp(cur, lb.pw, 4 * sizeof(u32))) {
			/* a probe the hardware never counts (the frame shrank under
			 * it): learn again rather than wait for it for ever */
			if (++lb.mismatch >= RELEARN_AFTER) {
				lb.mismatch = 0;
				lb.w = 0;
				lb.probe = P_NONE;
				vp_hdr_hist_window_set(0, 0, 0, 0, 0);
				*why = W_RELEARN;
				return false;
			}
			*why = W_PROBE_WAIT;
			return false;		/* not counted with the probe yet */
		}
		lb.mismatch = 0;
		probe_result(band_black(hist, pixels));
		picture_window(want);
		vp_hdr_hist_window_set(1, want[0], want[1], want[2], want[3]);
		*why = W_PROBE_DONE;
		return false;			/* a probe's count is not the picture */
	}
	picture_window(want);
	if (memcmp(cur, want, 4 * sizeof(u32))) {
		/* The hardware keeps counting another window than the one asked
		 * for: the frame it measures changed size under us (the output went
		 * to a smaller mode: its window stops at that mode's last line;
		 * 2026-12-06 "hw 0 3839 280 1079; want 0 3839 280 1879" for good).
		 * Learn the frame again rather than wait for it for ever. */
		if (++lb.mismatch >= RELEARN_AFTER) {
			lb.mismatch = 0;
			lb.w = 0;
			vp_hdr_hist_window_set(0, 0, 0, 0, 0);
			*why = W_RELEARN;
			return false;
		}
		vp_hdr_hist_window_set(1, want[0], want[1], want[2], want[3]);
		*why = W_NOT_WANTED;
		return false;
	}
	lb.mismatch = 0;
	scnprintf(picture, sizeof(picture), "%u %u %u %u", cur[0] + crop_l, cur[1] + crop_l,
		  cur[2] + crop_t, cur[3] + crop_t);
	{
		u32 t, b, l, r;

		bars_frame(&t, &b, &l, &r);
		scnprintf(bars, sizeof(bars), "%u %u %u %u", t, b, l, r);
	}
	if (lb.searching != P_NONE)
		scnprintf(bars_state, sizeof(bars_state), "searching %ux%u", lb.fw, lb.fh);
	else
		scnprintf(bars_state, sizeof(bars_state), "found %ux%u", lb.fw, lb.fh);
	if (++lb.since >= (lb.searching != P_NONE ? PROBE_EVERY : CHECK_EVERY)) {
		enum probe_kind k = next_probe();

		lb.since = 0;
		if (k != P_NONE) {
			lb.probe = k;
			probe_window(k, lb.pw);
			vp_hdr_hist_window_set(1, lb.pw[0], lb.pw[1], lb.pw[2], lb.pw[3]);
		}
	}
	*why = W_PUBLISHED;
	return true;
}

static bool measure_window(const int *hist, u32 pixels)
{
	u32 cur[4] = { 0 }, want[4] = { 0 };
	int why = W_PUBLISHED;
	bool fresh_now;
	bool ok = measure_window_do(hist, pixels, cur, want, &why);

	fresh_now = why != W_NOT_FRESH;
	w_count[why]++;
	scnprintf(window_state, sizeof(window_state),
		  "%s; hw %u %u %u %u%s; want %u %u %u %u; learned %ux%u (frame %ux%u); probe %d; mode %u",
		  w_names[why], cur[0], cur[1], cur[2], cur[3], fresh_now ? "" : " (not fresh)",
		  want[0], want[1], want[2], want[3], lb.w, lb.h, lb.fw, lb.fh, lb.probe, READ_ONCE(window_mode));
	return ok;
}

/* capture.c: the bars the measurement leaves out, in frame pixels. */
void tm_bars(u32 *t, u32 *l, u32 *b, u32 *r, u32 *fw, u32 *fh)
{
	if (!READ_ONCE(lb.w) || READ_ONCE(window_mode) == 4) {
		/* no bars known now (whole frame, manual, learning), or the whole
		 * frame measured although they are found (mode 4) */
		*t = *l = *b = *r = *fw = *fh = 0;
		return;
	}
	bars_frame(t, b, l, r);
	*fw = READ_ONCE(lb.fw);
	*fh = READ_ONCE(lb.fh);
	{
		/* found on a frame the GPU scaler made: in the captured frame's lines */
		s32 y0;
		u32 step, out_h, src_h;

		if (gs_shown_map(&y0, &step, &out_h, &src_h) && *fh == out_h) {
			gs_bars_to_source(y0, step, out_h, src_h, t, b);
			*fh = src_h;
		}
	}
}

#endif
