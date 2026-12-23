/* SPDX-License-Identifier: GPL-2.0-or-later */
/* fbars_math.h - the black bars of a stored frame, from its luma read
 * sparsely (fbars.c: the 12-bit tunnel's frames, whose luma the capture
 * side's histogram does not see). Pure: the reader is a callback, so the host
 * test runs it on a synthetic frame.
 *
 * A row is black when at most FB_NOISE of its samples (every FB_XSTEP-th
 * pixel, the whole width) are at or above `black` (8-bit luma; limited-range
 * black is 16); a column the same on every FB_YSTEP-th row between the top
 * and bottom bars found. Each bar is the run of black rows (columns) from its
 * edge, up to a third of the height (a quarter of the width). A frame whose
 * middle row and column are black is all black (a fade): no bars. */
#ifndef VP_FBARS_MATH_H
#define VP_FBARS_MATH_H

#define FB_NOISE	1

typedef unsigned int (*fb_luma_fn)(void *ctx, u32 x, u32 y);

static inline bool fb_row_black(fb_luma_fn luma, void *ctx, u32 w, u32 y, u32 xstep, u32 black)
{
	u32 x, lit = 0;

	for (x = xstep / 2; x < w; x += xstep)
		if (luma(ctx, x, y) >= black && ++lit > FB_NOISE)
			return false;
	return true;
}

static inline bool fb_col_black(fb_luma_fn luma, void *ctx, u32 x, u32 y0, u32 y1, u32 ystep, u32 black)
{
	u32 y, lit = 0;

	for (y = y0 + ystep / 2; y < y1; y += ystep)
		if (luma(ctx, x, y) >= black && ++lit > FB_NOISE)
			return false;
	return true;
}

/* How much of a row (a column) is lit, 0-255: the samples at or above `black`. */
static inline u32 fb_row_lit(fb_luma_fn luma, void *ctx, u32 w, u32 y, u32 xstep, u32 black)
{
	u32 x, lit = 0, n = 0;

	for (x = xstep / 2; x < w; x += xstep, n++)
		lit += luma(ctx, x, y) >= black;
	return n ? lit * 255 / n : 0;
}

static inline u32 fb_col_lit(fb_luma_fn luma, void *ctx, u32 x, u32 y0, u32 y1, u32 ystep, u32 black)
{
	u32 y, lit = 0, n = 0;

	for (y = y0 + ystep / 2; y < y1; y += ystep, n++)
		lit += luma(ctx, x, y) >= black;
	return n ? lit * 255 / n : 0;
}

#define FB_EDGE_DEEP	3

/* The picture's edges: how much of its first row inside the top bar, its
 * last above the bottom one and its first and last columns is lit (0-255
 * each: edge[4], top bottom left right). A film's picture is lit along most
 * of an edge in most frames; text or a logo on black, and a dark shot's
 * edge, along little of it. `bars` as fb_bars gave them. */
static inline void fb_edges(fb_luma_fn luma, void *ctx, u32 w, u32 h, u32 xstep, u32 ystep,
			    u32 black, const u32 *bars, u32 *edge)
{
	u32 t = bars[0], b = bars[1], l = bars[2], r = bars[3];

	u32 k, i, v;

	/* The most lit of the FB_EDGE_DEEP rows (columns) from the edge inward:
	 * the first one may be the bar's soft border, half a row of picture
	 * (The Dark Knight 29:12, the copy's rows 4 of the frame's: bottom bar
	 * 276 instead of 280 and that row lit along 1 of 255, on every other
	 * frame of a scope scene, which the look-ahead then took 24 s late). */
	edge[0] = edge[1] = edge[2] = edge[3] = 0;
	for (i = 0; i < FB_EDGE_DEEP; i++) {
		if (t + i < h && (v = fb_row_lit(luma, ctx, w, t + i, xstep, black)) > edge[0])
			edge[0] = v;
		if (b + i < h && (v = fb_row_lit(luma, ctx, w, h - 1 - b - i, xstep, black)) > edge[1])
			edge[1] = v;
		if (l + i < w && (v = fb_col_lit(luma, ctx, l + i, t, h - b, ystep, black)) > edge[2])
			edge[2] = v;
		if (r + i < w && (v = fb_col_lit(luma, ctx, w - 1 - r - i, t, h - b, ystep, black)) > edge[3])
			edge[3] = v;
	}
	for (k = 0; k < 4; k++)		/* 0 is "not measured" to aspect_math.h */
		if (!edge[k])
			edge[k] = 1;
}

/* bars[4]: top bottom left right (pixels of this frame); false: all black. */
static inline bool fb_bars(fb_luma_fn luma, void *ctx, u32 w, u32 h, u32 xstep, u32 ystep,
			   u32 black, u32 *bars)
{
	u32 t = 0, b = 0, l = 0, r = 0;

	if (fb_row_black(luma, ctx, w, h / 2, xstep, black) &&
	    fb_col_black(luma, ctx, w / 2, 0, h, ystep, black))
		return false;
	while (t < h / 3 && fb_row_black(luma, ctx, w, t, xstep, black))
		t++;
	while (b < h / 3 && fb_row_black(luma, ctx, w, h - 1 - b, xstep, black))
		b++;
	while (l < w / 4 && fb_col_black(luma, ctx, l, t, h - b, ystep, black))
		l++;
	while (r < w / 4 && fb_col_black(luma, ctx, w - 1 - r, t, h - b, ystep, black))
		r++;
	bars[0] = t; bars[1] = b; bars[2] = l; bars[3] = r;
	return true;
}

#endif
