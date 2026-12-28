/* SPDX-License-Identifier: GPL-2.0-or-later */
/* dvmeta_math.h - dvmeta.c's pure part: the metadata a source sends inside a
 * standard ("TV-led") Dolby Vision picture, read out of the picture's bytes.
 * No kernel calls: the host test (tests/test_tonemap_logic.py) compiles it
 * with shims for the kernel's types, on frames captured from the Cube.
 *
 * What is here was measured on the Cube on 2026-12-10 (an AM9 playing a UHD
 * Blu-ray, 3840x2160 at 24 Hz); nothing comes from Dolby's documents or code.
 *
 * The picture is 12-bit 4:2:2 in an 8-bit 4:4:4 container. vdin stores it as
 * it arrives, three bytes a pixel in 8-byte words stored last byte first
 * (capture_math.h's tun_at): the chroma sample's top 8 bits (C), luma's top 8
 * bits (Y), and a byte with chroma's low 4 bits (bits 7-4) and luma's (3-0)
 * (M). Their order follows what the source calls the link: C Y M over a link
 * announced as RGB, Y M C over one announced as YCbCr 4:4:4 (both measured:
 * the same AM9, its link format left to its kernel and set by Kodi).
 * The metadata is one bit a pixel from the top left, line after line, the
 * first bit the most significant: the PARITY of the pixel's 24 bits (the
 * source sets chroma's lowest bit so that the 12 bits of chroma and the 12 of
 * luma have an odd number of ones for a 1). Found 2026-12-27: until then it
 * was read as chroma's lowest bit (bit 4 of M) inverted, which is the same
 * thing on a black line (chroma 0x800, luma 0: one bit set) and on nothing
 * else: a picture that reaches the top of the frame was not read (an AM9's
 * picture zoomed to fill the frame: no packet by the lowest bit, all of them
 * by the parity; tests/data/tvled_top_picture.bin). The parity does not
 * depend on the order of the three bytes or on the source (the plain bits of
 * the pattern generator below are the parity of its black, 0 0 0). The old
 * readings are kept as second tries.
 * As it was described, for the black line:
 * chroma's lowest bit (bit 4 of M) of each pixel from the top
 * left, line after line, inverted, the first bit the most significant:
 * 128-byte packets, each sent several times in a row (three, measured).
 * Another source sends the bits as they are, not inverted: rampecho (a
 * Raspberry Pi pattern generator, 1920x1080 8-bit RGB full range, measured
 * 2026-12-18; one packet, sent once, CRC right only read plain).
 *
 *   byte 0       bits 7-6: 0x00 the only packet, 0x40 the first of several,
 *                0x80 one in the middle, 0xc0 the last
 *   first packet: bytes 3-4 the payload's size, payload from byte 5 (119 bytes)
 *   later packets: payload from byte 3 (121 bytes)
 *   bytes 124-127: CRC-32/MPEG-2 (polynomial 0x04c11db7, start 0xffffffff, no
 *                reflection, no final xor) of bytes 0-123, most significant
 *                byte first
 *
 * A source that sends this picture through a 4:4:4 to 4:2:2 conversion (seen
 * from the AM9 when its link was set up for 4:2:2 while it sent this format)
 * averages each pixel pair's low bytes: no packet's CRC is right then.
 */
#ifndef VP_DVMETA_MATH_H
#define VP_DVMETA_MATH_H
#include "capture_math.h"

#define DVM_PKT 128			/* bytes a packet */
#define DVM_PKT_BITS (DVM_PKT * 8)	/* pixels a packet */
#define DVM_MAX_PKTS 15			/* packets read from the top of a frame */
#define DVM_MAX_PAYLOAD 1024
#define DVM_FIRST_DATA 119		/* payload bytes in the first packet (from byte 5) */
#define DVM_NEXT_DATA 121		/* in a later one (from byte 3) */
#define DVM_M_RGB 2			/* where M is in a pixel's three bytes: an RGB link */
#define DVM_M_YCC 1			/* a YCbCr 4:4:4 link */
#define DVM_M_PLAIN 4			/* or'ed in: the bits not inverted */
#define DVM_M_PARITY 8			/* alone: the bit is the parity of the pixel's 24 bits */

#define DVM_TYPE(b) ((b) & 0xc0)
#define DVM_SINGLE 0x00
#define DVM_START 0x40
#define DVM_MID 0x80
#define DVM_TAIL 0xc0

/* dvm_assemble's answers below 0 */
#define DVM_E_NOCRC (-1)	/* no packet with a right CRC where the first should be */
#define DVM_E_TYPE (-2)		/* a packet of the wrong kind */
#define DVM_E_SIZE (-3)		/* the payload's size is not believable */
#define DVM_E_SHORT (-4)	/* the packets read end before the payload does */

static inline u32 dvm_crc(const u8 *p, unsigned int n)
{
	u32 c = 0xffffffff;
	unsigned int i, k;

	for (i = 0; i < n; i++) {
		c ^= (u32)p[i] << 24;
		for (k = 0; k < 8; k++)
			c = (c & 0x80000000) ? (c << 1) ^ 0x04c11db7 : c << 1;
	}
	return c;
}

static inline bool dvm_crc_ok(const u8 *pkt)
{
	return dvm_crc(pkt, DVM_PKT - 4) ==
	       (((u32)pkt[124] << 24) | ((u32)pkt[125] << 16) | ((u32)pkt[126] << 8) | pkt[127]);
}

/* How many lines hold `pkts` packets in a picture `width` pixels wide. */
static inline u32 dvm_lines(u32 width, u32 pkts)
{
	return width ? (pkts * DVM_PKT_BITS + width - 1) / width : 0;
}

/* The packets at the top of a stored frame: `base` its first byte, `stride`
 * bytes a line (whole 8-byte words), `width` pixels a line, `lines` of them
 * readable, M the `mpos`-th of a pixel's bytes (DVM_M_). Fills `out` (DVM_PKT
 * bytes a packet) and answers the packets read, at most `max`. */
static inline u32 dvm_extract(const u8 *base, u32 stride, u32 width, u32 lines, u32 mpos, u8 *out, u32 max)
{
	u32 pkts, k, j;

	if (!width || stride < width * 3 || (stride & 7) ||
	    (mpos != DVM_M_PARITY && ((mpos & 3) > 2 || mpos > 7)))
		return 0;
	pkts = (u32)(((u64)width * lines) / DVM_PKT_BITS);
	if (pkts > max)
		pkts = max;
	for (k = 0; k < pkts; k++) {
		u8 *o = out + k * DVM_PKT;

		for (j = 0; j < DVM_PKT_BITS; j++) {
			u32 n = k * DVM_PKT_BITS + j;
			const u8 *row = base + (size_t)(n / width) * stride;
			u32 at = (n % width) * 3;
			u8 m = row[tun_at(at + (mpos & 3))];
			bool one;

			if (!(j & 7))
				o[j >> 3] = 0;
			if (mpos == DVM_M_PARITY) {
				u8 x = row[tun_at(at)] ^ row[tun_at(at + 1)] ^ row[tun_at(at + 2)];

				x ^= x >> 4;
				x ^= x >> 2;
				x ^= x >> 1;
				one = x & 1;
			} else {
				one = !(m & 0x10) != !!(mpos & DVM_M_PLAIN);	/* inverted, unless plain */
			}
			if (one)
				o[j >> 3] |= 0x80 >> (j & 7);
		}
	}
	return pkts;
}

/* The payload from `n` packets (as dvm_extract left them). Answers its size
 * (payload filled, at most `cap` bytes) or a DVM_E_ value. Each packet is sent
 * `rep` times in a row: as often as the first kind of packet repeats at the
 * top; any copy with a right CRC serves. */
static inline int dvm_assemble(const u8 *pk, u32 n, u8 *payload, u32 cap)
{
	u32 rep, g, i, size = 0, got = 0;
	const u8 *p = NULL;

	if (!n)
		return DVM_E_NOCRC;
	for (rep = 1; rep < n && DVM_TYPE(pk[rep * DVM_PKT]) == DVM_TYPE(pk[0]) &&
	     DVM_TYPE(pk[0]) != DVM_MID; rep++)
		;
	if (DVM_TYPE(pk[0]) == DVM_SINGLE)
		rep = n;			/* one packet, every copy of it */
	for (g = 0; g * rep < n; g++) {
		p = NULL;
		for (i = 0; i < rep && g * rep + i < n; i++)
			if (dvm_crc_ok(pk + (g * rep + i) * DVM_PKT)) {
				p = pk + (g * rep + i) * DVM_PKT;
				break;
			}
		if (!p)
			return g ? DVM_E_SHORT : DVM_E_NOCRC;
		if (g == 0) {
			u32 take;

			if (DVM_TYPE(p[0]) != DVM_SINGLE && DVM_TYPE(p[0]) != DVM_START)
				return DVM_E_TYPE;
			size = ((u32)p[3] << 8) | p[4];
			if (!size || size > DVM_MAX_PAYLOAD || size > cap ||
			    (DVM_TYPE(p[0]) == DVM_SINGLE && size > DVM_FIRST_DATA))
				return DVM_E_SIZE;
			take = size < DVM_FIRST_DATA ? size : DVM_FIRST_DATA;
			memcpy(payload, p + 5, take);
			got = take;
		} else {
			u32 take = size - got < DVM_NEXT_DATA ? size - got : DVM_NEXT_DATA;

			if (DVM_TYPE(p[0]) != DVM_MID && DVM_TYPE(p[0]) != DVM_TAIL)
				return DVM_E_TYPE;
			memcpy(payload + got, p + 3, take);
			got += take;
		}
		if (got >= size)
			return (int)size;
	}
	return DVM_E_SHORT;
}

/* A block of the payload: the values of level `level` into `v` (at most `max`
 * 16-bit numbers, most significant byte first). The payload: 70 bytes, a
 * block count, then blocks of a 4-byte length, a level and that many bytes.
 * Answers how many values, 0 when the payload has no such block or is not
 * shaped so. Level 1: the shot's min, max and average (12-bit PQ codes);
 * level 5: the picture's left, right, top and bottom bars (pixels). */
static inline u32 dvm_level(const u8 *p, u32 size, u32 level, u32 *v, u32 max)
{
	u32 o = 70, blocks, i, k;

	if (size < 71)
		return 0;
	blocks = p[o++];
	for (i = 0; i < blocks; i++) {
		u32 len;

		if (o + 5 > size)
			return 0;
		len = ((u32)p[o] << 24) | ((u32)p[o + 1] << 16) | ((u32)p[o + 2] << 8) | p[o + 3];
		if (len > size || o + 5 + len > size)
			return 0;
		if (p[o + 4] == level) {
			for (k = 0; k < max && 2 * k + 1 < len; k++)
				v[k] = ((u32)p[o + 5 + 2 * k] << 8) | p[o + 6 + 2 * k];
			return k;
		}
		o += 5 + len;
	}
	return 0;
}

/* Is a payload whole? Its blocks, walked as dvm_level walks them, end where
 * the payload does (the two payloads kept in tests/data do, 136 and 216
 * bytes). For a payload that comes with no CRC of its own (dvmeta.c: the
 * receiver's reading): one that lost a packet's worth of bytes, or carries
 * another's tail, walks off its blocks. */
static inline bool dvm_whole(const u8 *p, u32 size)
{
	u32 o = 70, blocks, i;

	if (size < 71)
		return false;
	blocks = p[o++];
	for (i = 0; i < blocks; i++) {
		u32 len;

		if (o + 5 > size)
			return false;
		len = ((u32)p[o] << 24) | ((u32)p[o + 1] << 16) | ((u32)p[o + 2] << 8) | p[o + 3];
		if (len > size || o + 5 + len > size)
			return false;
		o += 5 + len;
	}
	return o == size;
}

/* What the records sent to the daemon carry of a payload: the shot's figures
 * (level 1), the bars (level 5), the source's peak (bytes 66-67) and the
 * trims (every level 2 block, the first VP_TM_TRIMS: six numbers each).
 * A film made with content mapping 4.0 also sends offsets to the shot's
 * figures (level 3: min, max, avg, 2048 for none; seen from an AM9 on
 * 2026-12-17, with levels 8, 9 and 254; 8 or 254 there is what tells such
 * a film; level 8 is its trims, one block a target display): its
 * level 1 average is often a floor or a middle value (1229, 2048), and the
 * shot's own is that plus twice the offset's distance from 2048. */
struct dvm_info {
	u32 l1[3];
	u32 l3[3];
	bool has_l3;
	u32 bars[4];
	bool has_bars;
	bool cm40;
	u32 l8s;
	u16 l8[VP_TM_L8S][8];	/* as vp_tm_frame's dv_l8 */
	u32 src_max;
	u32 trims;
	u16 trim[VP_TM_TRIMS][6];
};

static inline void dvm_info_of(const u8 *p, u32 size, struct dvm_info *d)
{
	u32 o = 70, blocks, i, k;

	memset(d, 0, sizeof(*d));
	if (size < 71)
		return;
	d->src_max = ((u32)p[66] << 8) | p[67];
	blocks = p[o++];
	for (i = 0; i < blocks; i++) {
		u32 len, level, v[6] = { 0, 0, 0, 0, 0, 0 };

		if (o + 5 > size)
			return;
		len = ((u32)p[o] << 24) | ((u32)p[o + 1] << 16) | ((u32)p[o + 2] << 8) | p[o + 3];
		if (len > size || o + 5 + len > size)
			return;
		level = p[o + 4];
		for (k = 0; k < 6 && 2 * k + 1 < len; k++)
			v[k] = ((u32)p[o + 5 + 2 * k] << 8) | p[o + 6 + 2 * k];
		if (level == 1 && k >= 3) {
			d->l1[0] = v[0]; d->l1[1] = v[1]; d->l1[2] = v[2];
		} else if (level == 3 && k >= 3) {
			d->l3[0] = v[0]; d->l3[1] = v[1]; d->l3[2] = v[2];
			d->has_l3 = true;
		} else if (level == 5 && k >= 4) {
			d->bars[0] = v[0]; d->bars[1] = v[1]; d->bars[2] = v[2]; d->bars[3] = v[3];
			d->has_bars = true;
		} else if (level == 8 || level == 254) {
			d->cm40 = true;
			/* level 8: a target's index in one byte, six numbers of two,
			 * then (blocks of 15 bytes and of 17 up) mid contrast and
			 * clip trim; the hue and saturation vectors after them are
			 * not used */
			if (level == 8 && len >= 13 && p[o + 5] && d->l8s < VP_TM_L8S) {
				u16 *t = d->l8[d->l8s++];

				t[0] = p[o + 5];
				for (k = 0; k < 5; k++)
					t[1 + k] = (u16)((p[o + 6 + 2 * k] << 8) | p[o + 7 + 2 * k]);
				t[6] = len >= 15 ? (u16)((p[o + 18] << 8) | p[o + 19]) : 2048;
				t[7] = len >= 17 ? (u16)((p[o + 20] << 8) | p[o + 21]) : 2048;
			}
		} else if (level == 2 && k >= 6 && d->trims < VP_TM_TRIMS) {
			for (k = 0; k < 6; k++)
				d->trim[d->trims][k] = (u16)v[k];
			d->trims++;
		}
		o += 5 + len;
	}
}

/* A level 1 figure with its level 3 offset (2048: none), kept a 12-bit code. */
static inline u32 dvm_offset(u32 v, u32 off)
{
	s32 x = (s32)v + 2 * ((s32)off - 2048);

	return x < 0 ? 0 : x > 4095 ? 4095 : (u32)x;
}

/* ... into a record: the shot's figures with their offsets, when the film
 * sends them (dv_l3 says so). Offsets can take a shot's max to nothing (seen
 * on a film's titles, 2026-12-22): it stays 1, for 0 says there are no figures. */
static inline void dvm_fill(struct vp_tm_frame *r, const struct dvm_info *d)
{
	bool l3 = d->has_l3 && (d->l1[0] || d->l1[1] || d->l1[2]);

	r->dv_min = l3 ? dvm_offset(d->l1[0], d->l3[0]) : d->l1[0];
	r->dv_max = l3 ? dvm_offset(d->l1[1], d->l3[1]) : d->l1[1];
	if (l3 && !r->dv_max)
		r->dv_max = 1;
	r->dv_avg = l3 ? dvm_offset(d->l1[2], d->l3[2]) : d->l1[2];
	r->dv_src_max = d->src_max;
	r->dv_trims = d->trims;
	memcpy(r->dv_trim, d->trim, sizeof(r->dv_trim));
	r->dv_l3 = l3;
	memcpy(r->dv_l8, d->l8, sizeof(r->dv_l8));
	r->dv_flags = d->has_bars && (d->bars[0] | d->bars[1] | d->bars[2] | d->bars[3]) ? VP_TM_DV_BARS : 0;
	if (d->cm40)
		r->dv_flags |= VP_TM_DV_CM40;
}

/* ---- the picture itself, measured (the look-ahead) ---------------------------
 * A pixel's I, P and T (12 bits) to light, as the HDR block does it for the
 * shown frame: the payload's first matrix to L' M' S' (PQ), ST 2084 to light
 * (pq_tables.h's table, read between its points), then its second matrix
 * followed by L M S -> BT.2020 RGB (the matrix libplacebo uses for Dolby
 * Vision). Light: 10000 nits = 1 << 30.
 */

/* The two matrices from the payload: `a` as it carries the first (8192 is
 * one), `g` the second followed by L M S -> RGB, 2048 as one (what vpin
 * gives the kernel as vp_ipt_gmut). 0: done; -1: no such payload. */
static inline int dvm_matrices(const u8 *p, u32 size, s32 a[9], s32 g[9])
{
	/* L M S -> BT.2020 RGB, 1 << 20 as one */
	static const s64 l2r[9] = {
		3213253, -2271194, 106492,
		-687993, 1872279, -135725,
		18207, -49547, 1080077,
	};
	s32 b[9];
	int i, r, c, k;

	if (size < 50)
		return -1;
	for (i = 0; i < 9; i++) {
		a[i] = (s16)(((u16)p[2 + 2 * i] << 8) | p[3 + 2 * i]);
		b[i] = (s16)(((u16)p[32 + 2 * i] << 8) | p[33 + 2 * i]);
	}
	for (r = 0; r < 3; r++)
		for (c = 0; c < 3; c++) {
			s64 v = 0;

			for (k = 0; k < 3; k++)
				v += l2r[r * 3 + k] * b[k * 3 + c];
			/* 2^20 * 2^14 -> 2^11, to the nearest */
			g[r * 3 + c] = (s32)(v >= 0 ? (v + (1 << 22)) >> 23 : -((-v + (1 << 22)) >> 23));
		}
	return 0;
}

/* The three offsets the payload carries with its first matrix (bytes 20-31:
 * three 32-bit numbers, most significant byte first, 1 << 28 as one), taken
 * off the samples before it: 0, 1/2, 1/2 for an I P T picture, 1/16, 1/2,
 * 1/2 for one sent as Y Cb Cr (its first matrix is then Y Cb Cr -> R' G' B',
 * and its second followed by L M S -> RGB is one). `off`: 65536 as one. One
 * above 1 is no offset: the I P T ones are answered. 0: done; -1: no such
 * payload. */
static inline int dvm_offsets(const u8 *p, u32 size, s32 off[3])
{
	int i;

	if (!p || size < 50)
		return -1;
	for (i = 0; i < 3; i++) {
		u32 o = ((u32)p[20 + 4 * i] << 24) | ((u32)p[21 + 4 * i] << 16) |
			((u32)p[22 + 4 * i] << 8) | p[23 + 4 * i];

		if (o > (1u << 28)) {
			off[0] = 0;
			off[1] = 32768;
			off[2] = 32768;
			return 0;
		}
		off[i] = (s32)((o + (1 << 11)) >> 12);
	}
	return 0;
}

/* ST 2084: the light of PQ signal v / 65536. */
static inline u32 dvm_pq_light(s64 v)
{
	u32 i, f;

	if (v <= 0)
		return 0;
	if (v >= 65535)
		return pq_lin[255];
	i = (u32)(v * 255) >> 16;		/* the table's points are at c / 255 */
	f = ((u32)(v * 255) & 0xffff) >> 4;	/* 12 bits between two points */
	return pq_lin[i] + (u32)(((u64)(pq_lin[i + 1] - pq_lin[i]) * f) >> 12);
}

/* The PQ bin (0-127) of an amount of light. */
static inline unsigned int dvm_light_bin(u32 light)
{
	unsigned int e, bin;

	if (!light)
		return 0;
	e = fls(light);
	bin = pq_cell_bin[e * 16 + ((e >= 5 ? light >> (e - 5) : light << (5 - e)) & 15)];
	while (bin < VP_TM_BINS - 1 && pq_bin_floor[bin + 1] <= light)
		bin++;
	return bin;
}

/* A pixel: I and its chroma pair's P and T (or Y, Cb and Cr), each 0-4095,
 * less the payload's offsets `off` (dvm_offsets). The bins of its max(R,G,B)
 * and of its luminance (BT.2020). */
static inline void dvm_pixel_bins(const s32 a[9], const s32 g[9], const s32 off[3],
				  int i12, int p12, int t12,
				  unsigned int *bin, unsigned int *lbin)
{
	/* 0-4095 to 1/65536: x * 65535 / 4095 is x * 16 + x / 256 to within one */
	s64 I = i12 * 16 + (i12 >> 8) - off[0], P = p12 * 16 - off[1], T = t12 * 16 - off[2];
	s64 lms[3], rgb[3], m, y;
	int r;

	for (r = 0; r < 3; r++) {
		s64 v = a[r * 3] * I + a[r * 3 + 1] * P + a[r * 3 + 2] * T;

		lms[r] = dvm_pq_light(v >= 0 ? (v + 4096) >> 13 : 0);
	}
	for (r = 0; r < 3; r++) {
		s64 v = (g[r * 3] * lms[0] + g[r * 3 + 1] * lms[1] + g[r * 3 + 2] * lms[2]) >> 11;

		rgb[r] = v < 0 ? 0 : v > pq_lin[255] ? pq_lin[255] : v;
	}
	m = rgb[0] > rgb[1] ? rgb[0] : rgb[1];
	if (rgb[2] > m)
		m = rgb[2];
	y = (rgb[0] * 17216 + rgb[1] * 44433 + rgb[2] * 3887) >> 16;
	*bin = dvm_light_bin((u32)m);
	*lbin = dvm_light_bin((u32)y);
}

#endif
