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

/* The same from finer codes: `y2`, `cb2`, `cr2` in halves of a 10-bit code
 * (luma 128 to 1880, chroma about 1024). Until 2026-12-26 a frame stored
 * with more bits was converted from their top 8, the rest cut off. Measured
 * on the Cube that day (a flat grey HDR10 picture stepping one 10-bit code
 * every 4 frames, each side's histogram bin by frame): the HDR2 block's
 * histogram changes bin at the exact code (bin b from luma 64 + 6.84 b), and
 * the capture came 2 codes later: its peak read 0.3 of a bin low on grey
 * and, with both colour differences cut too, 0.68 on a film, 5 % in nits. */
static inline void rgb_fine(int y2, int cb2, int cr2, int *r, int *g, int *b)
{
	/* 65536 / 876 a 10-bit luma code, 65536 / 896 a chroma code; here by half codes, in 1/256 */
	int Y = ((y2 - 128) * 9576 + 128) >> 8, Cb = ((cb2 - 1024) * 9362 + 128) >> 8,
	    Cr = ((cr2 - 1024) * 9362 + 128) >> 8;

	*r = Y + (int)(((s64)Cr * 96639) >> 16);
	*g = Y - (int)(((s64)Cb * 10784) >> 16) - (int)(((s64)Cr * 37444) >> 16);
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
#define TUN_NEAR (8 * 16)
/* ... all in 12-bit codes (tun_px). */
static inline void tun_rgb(int y, int own, int a, int ya, int b, int yb, bool own_cr,
			   int *r, int *g, int *bl)
{
	int r2, g2, b2, best = -1;

	if (abs(ya - y) <= TUN_NEAR) {
		rgb_fine(y >> 1, (own_cr ? a : own) >> 1, (own_cr ? own : a) >> 1, r, g, bl);
		best = max(*r, max(*g, *bl));
	}
	if (abs(yb - y) <= TUN_NEAR) {
		rgb_fine(y >> 1, (own_cr ? b : own) >> 1, (own_cr ? own : b) >> 1, &r2, &g2, &b2);
		if (best < 0 || max(r2, max(g2, b2)) < best) {
			*r = r2;
			*g = g2;
			*bl = b2;
			best = 0;
		}
	}
	if (best < 0)
		rgb_fine(y >> 1, own_cr ? 1024 : own >> 1, own_cr ? own >> 1 : 1024, r, g, bl);
}

/* The 12-bit tunnel's copy is stored in 8-byte words, last byte first: where
 * byte p of a line is. */
static inline unsigned int tun_at(unsigned int p)
{
	return (p & ~7u) | (7 - (p & 7));
}

/* Pixel `px` of a line of the tunnel's copy: its chroma sample and its luma,
 * 12-bit codes. Three bytes a pixel: the chroma sample's top 8 bits, luma's
 * top 8, then the low 4 bits of each, chroma's in the high half (as a
 * standard Dolby Vision frame is stored: capture_dv). */
static inline void tun_px(const u8 *row, u32 px, int *c, int *y)
{
	u32 m = row[tun_at(px * 3 + 2)];

	*c = row[tun_at(px * 3)] << 4 | m >> 4;
	*y = row[tun_at(px * 3 + 1)] << 4 | (m & 15);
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

/* The same frame read a pixel pair at a time, eight bytes a load: pair `p` of
 * a line is the 40 bits from bit 40p of its stream, and the stream's bits
 * 64k .. 64k + 63 are the line's k-th 8-byte word read least significant byte
 * first. Y0 Cb Y1 Cr, 10-bit codes. */
static inline u64 p10_word(const u8 *row, u32 k)
{
	const u8 *b = row + (size_t)k * 8;

	return (u64)b[0] | (u64)b[1] << 8 | (u64)b[2] << 16 | (u64)b[3] << 24 |
	       (u64)b[4] << 32 | (u64)b[5] << 40 | (u64)b[6] << 48 | (u64)b[7] << 56;
}

static inline void p10_pair(const u8 *row, u32 p, u32 *four)
{
	u32 bit = p * 40, k = bit >> 6, off = bit & 63;
	u64 v = p10_word(row, k) << off;

	if (off > 24)			/* the pair runs into the next word */
		v |= p10_word(row, k + 1) >> (64 - off);
	v >>= 24;
	four[0] = (u32)(v >> 30) & 1023;
	four[1] = (u32)(v >> 20) & 1023;
	four[2] = (u32)(v >> 10) & 1023;
	four[3] = (u32)v & 1023;
}

/* A whole frame measured as vdin's small copy of it would be: the copy is
 * the frame averaged in blocks (seen 2026-12-24: a 2160p frame averaged 3
 * pixels by 4 lines has the copy's figures, 99.98 % of its pixels under 183
 * nits against the copy's 181, where single pixels of the frame gave 201 to
 * 255: thin bright detail, there a player's white text, read at its full
 * level changed the curve and the picture's level by several per cent). One
 * sample is a pair of the copy's pixels: `pairs` pixel pairs by `lines`
 * lines of the frame (3 by 4 for 2160p: the 1280 x 540 copy the 12-bit
 * tunnel has; 2 by 2 for 1080p), `x` its first pixel (even), `row` its
 * first line, `stride` bytes a line. Y0 is the mean luma of the block's left
 * half, Y1 of its right, Cb and Cr the means of all its pairs, as 10-bit
 * codes (until 2026-12-26 their top 8 bits: rgb_fine's note). */
static inline void p10_block(const u8 *row, u32 stride, u32 x, u32 pairs, u32 lines, u16 *four)
{
	u32 s[4] = { 0, 0, 0, 0 }, v[4], i, j, half = pairs * lines, n = pairs * lines;

	if (pairs <= 1 && lines <= 1) {		/* the pair itself */
		p10_pair(row, x / 2, v);
		four[0] = v[0]; four[1] = v[1]; four[2] = v[2]; four[3] = v[3];
		return;
	}
	for (j = 0; j < lines; j++) {
		const u8 *r = row + (size_t)j * stride;

		for (i = 0; i < pairs; i++) {
			p10_pair(r, x / 2 + i, v);
			/* pixel 2i and 2i + 1 of the block's 2 * pairs: which half each is in */
			s[2 * i < pairs ? 0 : 2] += v[0];
			s[2 * i + 1 < pairs ? 0 : 2] += v[2];
			s[1] += v[1];
			s[3] += v[3];
		}
	}
	/* each half holds `pairs` pixels a line */
	four[0] = (u16)((s[0] + half / 2) / half);
	four[2] = (u16)((s[2] + half / 2) / half);
	four[1] = (u16)((s[1] + n / 2) / n);
	four[3] = (u16)((s[3] + n / 2) / n);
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
