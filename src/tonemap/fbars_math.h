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
