/* SPDX-License-Identifier: GPL-2.0-or-later */
/* inbars.h - the black bars of the INPUT picture, found with the capture
 * side's own luma histogram (vdin0 VDIN_HIST_*), for every input: SDR, HDR,
 * any format, whether or not the picture is tone mapped, and before any crop
 * or placement. Reported only (vpapi's aspect ratio); nothing here changes
 * the picture: nothing on the capture path reads that histogram.
 *
 * Measured on the Cube 2026-12-13 (1080p RGB input): with the histogram fed
 * from the vertical scaler's output (VDIN_HIST_CTRL bits 4:2 = 1) a window
 * "hs he vs ve" counts columns hs..he-1 and rows vs..ve-1, exactly: its pixel
 * count is (he - hs) * (ve - vs). Fed from matrix1's input (the driver's
 * default here) the rows are not counted right (a window starting below row 1
 * counts nothing), so the source is set with the window.
 *
 * The search: one window a probe; a probe's result is taken from the first
 * frame, at least the second after the window was written, whose pixel count
 * is the window's exactly (so a frame counted while the window changed is
 * never taken). A band is black when at most 1/1000 of its pixels are at or
 * above code in_black_code (8-bit luma; limited-range black is 16). Each
 * cycle: the whole frame (all black: a fade, nothing measured), then each
 * edge's bar: the deepest band from that edge that is black (the bottom and
 * right ones not counting the frame's last row and column), up to a third of
 * the height (top, bottom) or a quarter of the width (left, right). An edge
 * whose last bar still holds (that band black, a band a little deeper not)
 * takes 2 probes; otherwise a binary search (about 10).
 *
 * A 12-bit tunnel input (4:2:2) stores chroma where this histogram reads
 * luma (measured on the Cube 2026-12-13: a film's bars read 128): fbars.h
 * reads those frames instead.
 *
 * A frame packed 3D input (both eyes and the space between them in one frame,
 * taller than wide) is searched in its first eye (the windows stay in the top
 * of the frame) and reported at the eye's size, so its bars make the film's
 * ratio as a 2D picture's do. vpin says which input is one (in_eye: the eye's
 * lines, from the receiver's signal format, written at each capture start);
 * any other frame taller than wide is not searched. Until 2026-12-26 no frame
 * taller than wide was: a 3D film had no ratio, and the Screen's shift left
 * it centred.
 *
 * The includer provides inbars_window(hs, he, vs, ve) (programs the window,
 * ends exclusive) and calls inbars_frame() for every captured frame. */
#ifndef VP_INBARS_H
#define VP_INBARS_H

#define IB_BINS		64	/* the histogram: 64 bins of 4 codes */
#define IB_SKIP		1	/* frames after a write never taken */
#define IB_STALE	12	/* frames without the window's count: write it again */

enum ib_edge { IB_WHOLE, IB_TOP, IB_BOTTOM, IB_LEFT, IB_RIGHT, IB_EDGES };

static uint in_search = 1;		/* 0: the window is left alone */
static uint in_black_code = 28;
static uint in_eye;			/* vpin: a frame packed input's eye height (0: not one) */
static char in_bars[64] = "";		/* "top bottom left right WxH" (bar sizes, pixels) */
static char in_state[64] = "off";	/* off / searching WxH / found WxH / black WxH */
static uint in_cycles;			/* cycles completed */

static struct {
	u32 w, h;			/* the frame */
	enum ib_edge edge;		/* the edge being measured */
	u32 lo, hi;			/* binary search: band lo is black, hi+1 not */
	int verify;			/* 0: searching; 1, 2: checking prev */
	u32 prev[IB_EDGES];		/* the last cycle's bars */
	bool have_prev;
	u32 cur[IB_EDGES];		/* this cycle's */
	u32 win[4];			/* the window in flight */
	u32 band;			/* its depth */
	unsigned int since;		/* frames since it was written */
	bool in_flight;
	unsigned long writes, taken, stale;
} ib;

/* The eye height to search a frame of h lines by: vpin's in_eye when the
 * frame is two such eyes and the space between them (at most an eighth of an
 * eye: 45 lines at 1080p and 480p, 30 at 720p, 49 at 576p), else 0: not a
 * frame packed frame (in_eye left from another input, or not written yet). */
static u32 ib_eye(u32 eye, u32 h)
{
	return eye && h > 2 * eye && h - 2 * eye <= eye / 8 ? eye : 0;
}

static u32 ib_limit(enum ib_edge e)
{
	return e == IB_TOP || e == IB_BOTTOM ? ib.h / 3 : ib.w / 4;
}

/* The band of depth k from edge e (the whole frame for IB_WHOLE). The last
 * column and row are never in a window (an end is at most the frame's last
 * pixel, as the driver's own full window), so the bottom and right bands end
 * one short of the edge. */
static void ib_band(enum ib_edge e, u32 k, u32 *win)
{
	u32 W = ib.w - 1, H = ib.h - 1;

	win[0] = 0; win[1] = W; win[2] = 0; win[3] = H;
	switch (e) {
	case IB_TOP:	win[3] = k; break;
	case IB_BOTTOM:	win[2] = H - k; break;
	case IB_LEFT:	win[1] = k; break;
	case IB_RIGHT:	win[0] = W - k; break;
	default: break;
	}
}

static void ib_probe(enum ib_edge e, u32 k)
{
	ib.edge = e;
	ib.band = k;
	ib_band(e, k, ib.win);
	inbars_window(ib.win[0], ib.win[1], ib.win[2], ib.win[3]);
	ib.since = 0;
	ib.in_flight = true;
	ib.writes++;
}

/* The step a held bar is checked with: a band this much deeper is not black. */
static u32 ib_step(enum ib_edge e)
{
	u32 d = e == IB_TOP || e == IB_BOTTOM ? ib.h : ib.w;

	return d / 270 > 2 ? d / 270 : 2;	/* 4 rows at 1080 */
}

/* Start measuring edge e: check the last bar, or search. */
static void ib_start_edge(enum ib_edge e)
{
	ib.edge = e;
	if (e == IB_WHOLE) {
		ib_probe(IB_WHOLE, 0);
		return;
	}
	if (ib.have_prev && ib.prev[e] + ib_step(e) <= ib_limit(e)) {
		ib.verify = 1;
		if (ib.prev[e] == 0) {		/* nothing to check black: go to the deeper band */
			ib.verify = 2;
			ib_probe(e, ib_step(e));
		} else {
			ib_probe(e, ib.prev[e]);
		}
		return;
	}
	ib.verify = 0;
	ib.lo = 0;
	ib.hi = ib_limit(e);
	ib_probe(e, (ib.lo + ib.hi + 1) / 2);
}

static void ib_reset(u32 w, u32 h)
{
	memset(&ib, 0, sizeof(ib));
	ib.w = w;
	ib.h = h;
	in_bars[0] = 0;
	scnprintf(in_state, sizeof(in_state), "searching %ux%u", w, h);
	ib_start_edge(IB_WHOLE);
}

static void ib_next_edge(void)
{
	if (ib.edge < IB_RIGHT) {
		ib_start_edge(ib.edge + 1);
		return;
	}
	memcpy(ib.prev, ib.cur, sizeof(ib.prev));
	ib.have_prev = true;
	scnprintf(in_bars, sizeof(in_bars), "%u %u %u %u %ux%u",
		  ib.cur[IB_TOP], ib.cur[IB_BOTTOM], ib.cur[IB_LEFT], ib.cur[IB_RIGHT], ib.w, ib.h);
	scnprintf(in_state, sizeof(in_state), "found %ux%u", ib.w, ib.h);
	in_cycles++;
	ib_start_edge(IB_WHOLE);
}

/* A probe's answer: the band is black or not. */
static void ib_result(bool black)
{
	enum ib_edge e = ib.edge;

	ib.in_flight = false;
	if (e == IB_WHOLE) {
		if (black) {			/* nothing to measure: look again */
			scnprintf(in_state, sizeof(in_state), "black %ux%u", ib.w, ib.h);
			ib_probe(IB_WHOLE, 0);
			return;
		}
		ib_start_edge(IB_TOP);
		return;
	}
	if (ib.verify == 1) {			/* the last bar: still black? */
		if (black) {
			ib.verify = 2;
			ib_probe(e, ib.prev[e] + ib_step(e));
		} else {
			ib.verify = 0;		/* the picture reaches into it: search */
			ib.lo = 0;
			ib.hi = ib.prev[e] - 1;
			if (ib.lo >= ib.hi) {
				ib.cur[e] = ib.lo == ib.hi ? ib.lo : 0;
				ib_next_edge();
			} else {
				ib_probe(e, (ib.lo + ib.hi + 1) / 2);
			}
		}
		return;
	}
	if (ib.verify == 2) {			/* and a little deeper, not? */
		if (!black) {
			ib.cur[e] = ib.prev[e];
			ib_next_edge();
		} else {			/* the bar grew: search from there */
			ib.verify = 0;
			ib.lo = ib.band;
			ib.hi = ib_limit(e);
			if (ib.lo >= ib.hi) {
				ib.cur[e] = ib.lo;
				ib_next_edge();
			} else {
				ib_probe(e, (ib.lo + ib.hi + 1) / 2);
			}
		}
		return;
	}
	if (black)
		ib.lo = ib.band;
	else
		ib.hi = ib.band - 1;
	if (ib.lo >= ib.hi) {
		ib.cur[e] = ib.lo;
		ib_next_edge();
	} else {
		ib_probe(e, (ib.lo + ib.hi + 1) / 2);
	}
}

/* Every captured frame: its size and the histogram counted on it (pixels
 * counted, the 64 bins). */
static void inbars_frame(u32 w, u32 h, bool usable, u32 pixels, const unsigned short *bins)
{
	u32 expect, lit = 0, tot = 0, i, first;

	if (!READ_ONCE(in_search) || !usable || w < 64 || h < 64) {
		if (ib.w) {
			memset(&ib, 0, sizeof(ib));
			in_bars[0] = 0;
			scnprintf(in_state, sizeof(in_state), "off");
		}
		return;
	}
	if (w != ib.w || h != ib.h) {
		ib_reset(w, h);
		return;
	}
	if (!ib.in_flight)
		return;
	if (++ib.since <= IB_SKIP)
		return;
	expect = (ib.win[1] - ib.win[0]) * (ib.win[3] - ib.win[2]);
	if (pixels != expect) {
		if (ib.since > IB_STALE) {	/* never counted: write it again */
			ib.stale++;
			inbars_window(ib.win[0], ib.win[1], ib.win[2], ib.win[3]);
			ib.since = 0;
		}
		return;
	}
	first = READ_ONCE(in_black_code) / 4;
	for (i = 0; i < IB_BINS; i++) {
		tot += bins[i];
		if (i >= first)
			lit += bins[i];
	}
	ib.taken++;
	ib_result((u64)lit * 1000 <= tot);
}

#endif
