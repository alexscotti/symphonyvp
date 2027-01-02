/* SPDX-License-Identifier: GPL-2.0-or-later */
/* pass_math.h - pass.c's pure part (Source Direct: a picture sent on in the
 * format it came in). No kernel calls: the host test
 * (tests/test_tonemap_logic.py) compiles it with shims for the kernel's types.
 *
 * Standard ("TV-led") Dolby Vision. The chip's Dolby core 3 packs a 12-bit
 * I P T picture into the tunnel a display reads (dvmeta_math.h has the
 * tunnel) and puts the metadata into it: packets, repeats and CRCs are the
 * core's own work. It is given the metadata's payload in its registers, as
 * 32-bit words (measured on the Cube 2026-12-27; an AM9's own core 3 held the
 * same words for the payload the Cube read from its picture):
 *
 *   word 0       the payload's first byte, and its size in bits 23-8
 *   words 1..    the payload from its second byte, four bytes a word, the
 *                first byte lowest
 *
 * The payload is the source's, with one change: the picture's place in the
 * frame (level 5: left, right, top and bottom bars in pixels) is the place it
 * has in the OUTPUT frame, after the box's crop, resize and shift.
 *
 * HDR10+. The packet the source sends with each frame (hp_math.h) goes out
 * with that frame, its bytes unchanged: the transmitter builds the packet
 * from the fields pass_hp_fields takes out of it.
 */
#ifndef VP_PASS_MATH_H
#define VP_PASS_MATH_H

#include "dvmeta_math.h"
#include "hp_math.h"

#define PASS_MD_WORDS 129	/* the core's metadata registers */
#define PASS_MD_BYTES (1 + 4 * (PASS_MD_WORDS - 1))	/* the largest payload they hold */
#define PASS_L5_BLOCK 13	/* a level 5 block: length (4), level (1), four numbers of two bytes */

/* The payload as the core's register words; how many, 0 when it does not fit. */
static inline u32 pass_md_words(const u8 *p, u32 size, u32 *w, u32 max)
{
	u32 n, i;

	if (!size || size > 0xffff || size > PASS_MD_BYTES)
		return 0;
	n = 1 + (size - 1 + 3) / 4;
	if (n > max)
		return 0;
	w[0] = p[0] | (size << 8);
	for (i = 1; i < n; i++)
		w[i] = 0;
	for (i = 1; i < size; i++)
		w[1 + (i - 1) / 4] |= (u32)p[i] << (8 * ((i - 1) % 4));
	return n;
}

static inline s64 pass_within(s64 v, s64 top)
{
	return v < 0 ? 0 : v > top ? top : v;
}

/* Where the source's picture is in the output frame: its bars there (left,
 * right, top, bottom, in pixels of the output frame out_w x out_h).
 * src_bars: the bars the source's metadata names in its own frame (src_w x
 * src_h); crop: what the box cuts off the source's frame (top left bottom
 * right); win: where what is left is shown (x y width height, output pixels;
 * it may reach beyond the frame). False when the sizes make no picture. */
static inline bool pass_area(const u32 *src_bars, u32 src_w, u32 src_h, const int *crop, const int *win,
			     u32 out_w, u32 out_h, u32 *out_bars)
{
	s64 vis_w = (s64)src_w - crop[1] - crop[3], vis_h = (s64)src_h - crop[0] - crop[2];
	s64 x0, x1, y0, y1;

	if (!src_w || !src_h || !out_w || !out_h || vis_w <= 0 || vis_h <= 0 || win[2] <= 0 || win[3] <= 0)
		return false;
	/* the active picture's edges in the source's frame, inside what is kept */
	x0 = max_t(s64, src_bars[0], crop[1]);
	x1 = min_t(s64, (s64)src_w - src_bars[1], (s64)src_w - crop[3]);
	y0 = max_t(s64, src_bars[2], crop[0]);
	y1 = min_t(s64, (s64)src_h - src_bars[3], (s64)src_h - crop[2]);
	if (x1 <= x0 || y1 <= y0)
		return false;
	/* into the output: rounded to the nearest pixel, kept inside the frame */
	/* (the box is 64-bit: a plain division; the numbers are not negative) */
	x0 = win[0] + ((x0 - crop[1]) * win[2] + vis_w / 2) / vis_w;
	x1 = win[0] + ((x1 - crop[1]) * win[2] + vis_w / 2) / vis_w;
	y0 = win[1] + ((y0 - crop[0]) * win[3] + vis_h / 2) / vis_h;
	y1 = win[1] + ((y1 - crop[0]) * win[3] + vis_h / 2) / vis_h;
	x0 = pass_within(x0, out_w);
	x1 = pass_within(x1, out_w);
	y0 = pass_within(y0, out_h);
	y1 = pass_within(y1, out_h);
	if (x1 <= x0 || y1 <= y0)
		return false;
	out_bars[0] = x0;
	out_bars[1] = out_w - x1;
	out_bars[2] = y0;
	out_bars[3] = out_h - y1;
	return true;
}

/* The active area grown to hold what the box draws over the picture (its
 * on-screen menu and messages): a display shows nothing outside the area
 * level 5 names (seen 2027-01-01, a Hisense television: a line drawn in a
 * film's black bar was not there, one over the picture was). `osd`: x y
 * width height of what is drawn, in the graphics layer's own pixels, then the
 * layer's width and height; the layer is shown at the output's height,
 * centred (a 3840 wide layer on a 4096 wide output). bars: left right top
 * bottom, output pixels, changed in place. True when they were changed. */
static inline bool pass_area_osd(u32 *bars, const u32 *osd, u32 out_w, u32 out_h)
{
	s64 x0, x1, y0, y1, off;
	bool changed = false;

	if (!osd[2] || !osd[3] || !osd[4] || !osd[5] || !out_w || !out_h)
		return false;
	off = ((s64)out_w - (s64)osd[4] * out_h / osd[5]) / 2;
	x0 = pass_within(off + (s64)osd[0] * out_h / osd[5], out_w);
	x1 = pass_within(off + ((s64)osd[0] + osd[2]) * out_h / osd[5] + 1, out_w);
	y0 = pass_within((s64)osd[1] * out_h / osd[5], out_h);
	y1 = pass_within(((s64)osd[1] + osd[3]) * out_h / osd[5] + 1, out_h);
	if (x0 < bars[0]) { bars[0] = x0; changed = true; }
	if ((s64)out_w - x1 < bars[1]) { bars[1] = out_w - x1; changed = true; }
	if (y0 < bars[2]) { bars[2] = y0; changed = true; }
	if ((s64)out_h - y1 < bars[3]) { bars[3] = out_h - y1; changed = true; }
	return changed;
}

/* The payload's level 5 block set to `bars` (left right top bottom): written
 * over the block when the payload has one, added as its last block when it
 * has none and a bar is not zero. The payload's new size (its old one when
 * nothing was added); 0 when the payload is not shaped as dvm_level reads it
 * or the block does not fit in `cap` bytes: the payload is then untouched. */
static inline u32 pass_set_l5(u8 *p, u32 size, u32 cap, const u32 *bars)
{
	u32 o = 70, blocks, i, k;

	if (size < 71 || !dvm_whole(p, size))
		return 0;
	blocks = p[o++];
	for (i = 0; i < blocks; i++) {
		u32 len = ((u32)p[o] << 24) | ((u32)p[o + 1] << 16) | ((u32)p[o + 2] << 8) | p[o + 3];

		if (p[o + 4] == 5 && len >= 8) {
			for (k = 0; k < 4; k++) {
				p[o + 5 + 2 * k] = bars[k] >> 8;
				p[o + 6 + 2 * k] = bars[k];
			}
			return size;
		}
		o += 5 + len;
	}
	if (!(bars[0] | bars[1] | bars[2] | bars[3]))
		return size;
	if (blocks == 255 || size + PASS_L5_BLOCK > cap)
		return 0;
	p[70] = blocks + 1;
	p[size] = p[size + 1] = p[size + 2] = 0;
	p[size + 3] = 8;
	p[size + 4] = 5;
	for (k = 0; k < 4; k++) {
		p[size + 5 + 2 * k] = bars[k] >> 8;
		p[size + 6 + 2 * k] = bars[k];
	}
	return size + PASS_L5_BLOCK;
}

/* A low latency Dolby Vision input's packet as the receiver hands it on with
 * each frame (vdin's tvin_dv_vsif_raw_s: type, version, length, checksum, then
 * the body): Dolby's OUI 00-D0-46 and its bytes, as the transmitter builds
 * the same packet from them (hdmitx_set_vsif_pkt). False when it is not that
 * packet, or does not have the low latency bit. */
#define PASS_LL_BODY 4		/* the body's place in the raw packet */
#define PASS_LL_MIN (PASS_LL_BODY + 9)
struct pass_ll {
	u8 low_latency, signal, dm_version;	/* the first byte's bits 0, 4-1, 7-5 */
	u8 tmax_hi, aux_md, backlight, l11;	/* the second's 3-0, 6, 7, 5 */
	u8 tmax_lo, aux[3];
	u8 content, sub, white, crf, l11_2, l11_3;	/* with l11: the next four bytes */
};

static inline bool pass_ll_fields(const u8 *raw, u32 size, struct pass_ll *f)
{
	const u8 *b = raw + PASS_LL_BODY;

	memset(f, 0, sizeof(*f));
	if (!raw || size < PASS_LL_MIN || raw[0] != 0x81 || b[0] != 0x46 || b[1] != 0xd0 || b[2] != 0x00)
		return false;
	if (!(b[3] & 1))
		return false;
	f->low_latency = 1;
	f->signal = (b[3] >> 1) & 15;
	f->dm_version = b[3] >> 5;
	f->tmax_hi = b[4] & 15;
	f->l11 = (b[4] >> 5) & 1;
	f->aux_md = (b[4] >> 6) & 1;
	f->backlight = b[4] >> 7;
	f->tmax_lo = b[5];
	f->aux[0] = b[6];
	f->aux[1] = b[7];
	f->aux[2] = b[8];
	if (f->l11 && size >= PASS_LL_MIN + 4) {
		f->content = b[9] & 15;
		f->sub = b[9] >> 4;
		f->white = b[10] & 15;
		f->crf = b[10] >> 4;
		f->l11_2 = b[11];
		f->l11_3 = b[12];
	} else {
		f->l11 = 0;
	}
	return true;
}

/* The ten bytes the transmitter makes of those fields (the body after the
 * OUI): the source's own. */
static inline void pass_ll_bytes(const struct pass_ll *f, u8 *b)
{
	b[0] = f->low_latency | f->signal << 1 | f->dm_version << 5;
	b[1] = f->tmax_hi | f->l11 << 5 | f->aux_md << 6 | f->backlight << 7;
	b[2] = f->tmax_lo;
	b[3] = f->aux[0];
	b[4] = f->aux[1];
	b[5] = f->aux[2];
	b[6] = f->l11 ? f->content | f->sub << 4 : 0;
	b[7] = f->l11 ? f->white | f->crf << 4 : 0;
	b[8] = f->l11 ? f->l11_2 : 0;
	b[9] = f->l11 ? f->l11_3 : 0;
}

/* An HDR10+ packet's fields as the transmitter builds a packet from them
 * (hdmitx_set_hdr10plus_pkt): 24 numbers in the order of struct
 * hdr10plus_para. False when the bytes are not a packet hp_parse takes. */
struct pass_hp {
	u8 version, target, avg, dist[9], anchors;
	u32 knee_x, knee_y;
	u8 anchor[9], overlay, no_delay;
};

static inline bool pass_hp_fields(const u8 *raw, struct pass_hp *f)
{
	const u8 *b = raw + HP_BODY;
	struct vp_tm_hp h;
	int i;

	memset(f, 0, sizeof(*f));
	if (!hp_parse(raw, &h))
		return false;
	f->version = b[0] >> 6;
	f->target = (b[0] >> 1) & 31;
	f->avg = b[1];
	for (i = 0; i < 9; i++)
		f->dist[i] = b[2 + i];
	f->anchors = b[11] >> 4;
	f->knee_x = (b[11] & 15) << 6 | b[12] >> 2;
	f->knee_y = (b[12] & 3) << 8 | b[13];
	for (i = 0; i < 9; i++)
		f->anchor[i] = b[14 + i];
	f->overlay = b[23] >> 7;
	f->no_delay = (b[23] >> 6) & 1;
	return true;
}

/* The 24 bytes the transmitter makes of those fields (the packet's bytes
 * after the OUI): equal to the source's, bit for bit, except the unused bits
 * (the first byte's lowest and the last byte's low six), which it sends as 0. */
static inline void pass_hp_bytes(const struct pass_hp *f, u8 *b)
{
	int i;

	b[0] = (f->version & 3) << 6 | (f->target & 31) << 1;
	b[1] = f->avg;
	for (i = 0; i < 9; i++)
		b[2 + i] = f->dist[i];
	b[11] = (f->anchors & 15) << 4 | ((f->knee_x >> 6) & 15);
	b[12] = (f->knee_x & 63) << 2 | ((f->knee_y >> 8) & 3);
	b[13] = f->knee_y;
	for (i = 0; i < 9; i++)
		b[14 + i] = f->anchor[i];
	b[23] = (f->overlay & 1) << 7 | (f->no_delay & 1) << 6;
}

#endif
