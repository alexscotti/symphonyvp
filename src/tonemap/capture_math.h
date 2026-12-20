/* SPDX-License-Identifier: GPL-2.0-or-later */
/* capture_math.h - capture.c's pure arithmetic: a 4:2:2 pixel to R'G'B', its
 * PQ bins, and the bars scaled to the copy. No kernel calls: the host test
 * (tests/test_tonemap_logic.py) compiles it with shims for the kernel's
 * types and min/max/clamp/fls. */
#ifndef VP_CAPTURE_MATH_H
#define VP_CAPTURE_MATH_H
#include "pq_tables.h"
#include "tonemap_uapi.h"

/* BT.2020 limited range, 8 bits, to R'G'B' in 1/65536 (PQ signal). */
static inline void rgb_of(int y, int u, int v, int *r, int *g, int *b)
{
	int Y = (y - 16) * 299, Cb = (u - 128) * 293, Cr = (v - 128) * 293;

	/* Cr * 96639 and Cb * 123299 pass 2^31 from |v - 128| >= 76 and
	 * |u - 128| >= 60 (legal chroma reaches 112): 64 bits */
	*r = Y + (int)(((s64)Cr * 96639) >> 16);
	*g = Y - ((Cb * 10784) >> 16) - ((Cr * 37444) >> 16);
	*b = Y + (int)(((s64)Cb * 123299) >> 16);
}

/* One pixel of the 12-bit tunnel's copy to R'G'B'. The copy keeps every third
 * pixel of the frame, so a pixel brings one chroma sample of its own (`own`,
 * Cr when `own_cr`) and not the other: that is its neighbours' in the copy
 * (`a`, `b`, their luma `ya`, `yb`), from pixels 3 to the side, which across
 * an edge are of another colour: white text on an AM9's LLDV menu
 * (2026-12-19) read as up to 1300 nits of blue at its edges, with luma at
 * 300 and the frame's own histogram at 600. A neighbour's sample is taken
 * only when its luma is within TUN_NEAR of this pixel's (the same surface),
 * of two the one giving the smaller max(R',G',B'); with neither, the other
 * colour difference is taken as none. Blue rests on Cb alone and red on Cr,
 * so each pixel still measures its own one exactly. On film (Bullet Train,
 * 10 frames) the share of pixels above 200-500 nits was the same with and
 * without the rule. */
#define TUN_NEAR 8
static inline void tun_rgb(int y, int own, int a, int ya, int b, int yb, bool own_cr,
			   int *r, int *g, int *bl)
{
	int r2, g2, b2, best = -1;

	if (abs(ya - y) <= TUN_NEAR) {
		rgb_of(y, own_cr ? a : own, own_cr ? own : a, r, g, bl);
		best = max(*r, max(*g, *bl));
	}
	if (abs(yb - y) <= TUN_NEAR) {
		rgb_of(y, own_cr ? b : own, own_cr ? own : b, &r2, &g2, &b2);
		if (best < 0 || max(r2, max(g2, b2)) < best) {
			*r = r2;
			*g = g2;
			*bl = b2;
			best = 0;
		}
	}
	if (best < 0)
		rgb_of(y, own_cr ? 128 : own, own_cr ? own : 128, r, g, bl);
}

/* The 12-bit tunnel's copy is stored in 8-byte words, last byte first: where
 * byte p of a line is. */
static inline unsigned int tun_at(unsigned int p)
{
	return (p & ~7u) | (7 - (p & 7));
}

/* A whole 10-bit 4:2:2 frame (1080p and smaller, not compressed): a pixel
 * pair in 5 bytes, in 8-byte words stored last byte first; as 40 bits from
 * the top bit: Y0 Cb Y1 Cr, 10 bits each. Measured on the Cube 2026-12-18
 * (full-frame patches from a pattern generator through a first box in
 * Bypass, the frame copied out of memory: limited RGB 512/300/800 read Y 385
 * Cb 737 Cr 600 in the first, second and fourth field). Pixel x of a line:
 * its Y, and its pair's Cb and Cr, 10-bit codes. */
static inline void p10_px(const u8 *row, u32 x, u32 *y, u32 *cb, u32 *cr)
{
	u32 o = (x / 2) * 5;
	u64 v = 0;
	int i;

	for (i = 0; i < 5; i++)
		v = v << 8 | row[tun_at(o + i)];
	*y = (u32)((x & 1 ? v >> 10 : v >> 30) & 1023);
	*cb = (u32)((v >> 20) & 1023);
	*cr = (u32)(v & 1023);
}

/* Is a stored 4:2:2 frame that one? By what vdin says of it (the frame's
 * bitdepth: 10-bit luma, bit 1 "full pack": vframe.h's BITDEPTH_Y10 and
 * FULL_PACK_422_MODE), not by its line being exactly 5 bytes a pair: vdin
 * rounds a line up to 64 bytes, so a 720 wide frame's is 1856, not 1800.
 * `w` pixels, `stride` bytes a line: an even width, whole 8-byte words. */
static inline bool p10_frame_ok(u32 bitdepth, u32 w, u32 stride)
{
	return (bitdepth & 0x2) && ((bitdepth >> 8) & 3) == 2 &&
	       w && !(w & 1) && stride >= w / 2 * 5 && !(stride & 7);
}

/* Can a tunnelled frame's small copy be measured? Only the one made at a
 * third of the frame's width (`comp_w`; the copy `w` pixels, `stride` bytes a
 * line): its pixels are Cb and Cr in turn. At any other ratio (a quarter: a
 * width that is not a multiple of 6) each is an average of both, and read as
 * Cb and Cr it gave wrong colours. Whole 8-byte words a line, an even number
 * of pixels. */
static inline bool tun_copy_ok(u32 comp_w, u32 w, u32 stride)
{
	return w && !(w & 1) && comp_w == w * 3 && stride >= w * 3 && !(stride & 7);
}

/* max(R',G',B') -> PQ bin 0-127. */
static inline unsigned int bin_of(int r, int g, int b)
{
	return clamp(max(r, max(g, b)), 0, 65535) >> 9;
}

/* The PQ bin of the pixel's luminance (BT.2020: 0.2627 R + 0.6780 G +
 * 0.0593 B, here in 1/65536). The bin is looked up by the light's bit length
 * and its next 4 bits, then stepped to the exact one. */
static inline unsigned int lbin_of(int r, int g, int b)
{
	u32 light = (u32)(((u64)pq_lin[clamp(r, 0, 65535) >> 8] * 17216 + (u64)pq_lin[clamp(g, 0, 65535) >> 8] * 44433 +
			   (u64)pq_lin[clamp(b, 0, 65535) >> 8] * 3887) >> 16);
	unsigned int e, bin;

	if (!light)
		return 0;
	e = fls(light);
	bin = pq_cell_bin[e * 16 + ((e >= 5 ? light >> (e - 5) : light << (5 - e)) & 15)];
	while (bin < VP_TM_BINS - 1 && pq_bin_floor[bin + 1] <= light)
		bin++;
	return bin;
}

/* The part of a stored picture (w x h) a captured frame was measured over
 * (bar_rows' answer). */
struct cap_area {
	u32 w, h, x0, x1, y0, y1;
};

/* Is `now` another area than the frame before's (`last`, which becomes
 * `now`)? The first frame's is not. The bars come from the search on the
 * shown frames: they are found some seconds into a film, dropped while the
 * frame is learned again, and move with a crop. A frame measured over another
 * area differs from the one before in every zone and in its histogram's
 * black, with the picture the same. */
static inline bool cap_area_new(struct cap_area *last, const struct cap_area *now)
{
	bool is_new = last->w && (last->w != now->w || last->h != now->h || last->x0 != now->x0 ||
				  last->x1 != now->x1 || last->y0 != now->y0 || last->y1 != now->y1);

	*last = *now;
	return is_new;
}

/* The rows and columns of the copy (w x h) to measure: inside the bars
 * found on the shown frames (in frame pixels, fw x fh), scaled to the copy;
 * the whole copy when that leaves too little or the frame is not known.
 * Always 0 <= y0 <= y1 <= h and 0 <= x0 <= x1 <= w (a crop larger than the
 * frame must not wrap). */
static inline void bar_rows(u32 t, u32 l, u32 bot, u32 rt, u32 fw, u32 fh, u32 w, u32 h,
			    u32 *y0, u32 *y1, u32 *x0, u32 *x1)
{
	*y0 = fh ? min_t(u32, (u64)t * h / fh, h) : 0;
	*y1 = fh ? h - min_t(u32, (u64)bot * h / fh, h) : h;
	*x0 = fw ? min_t(u32, (u64)l * w / fw, w) & ~1u : 0;
	*x1 = fw ? (w - min_t(u32, (u64)rt * w / fw, w)) & ~1u : w;
	if (*y1 <= *y0 + 8 || *x1 <= *x0 + 8) {
		*y0 = 0; *y1 = h; *x0 = 0; *x1 = w;
	}
}

#endif
