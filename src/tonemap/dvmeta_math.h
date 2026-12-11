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
 * The metadata is chroma's lowest bit (bit 4 of M) of each pixel from the top
 * left, line after line, inverted, the first bit the most significant:
 * 128-byte packets, each sent several times in a row (three, measured).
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

	if (!width || stride < width * 3 || (stride & 7) || mpos > 2)
		return 0;
	pkts = (u32)(((u64)width * lines) / DVM_PKT_BITS);
	if (pkts > max)
		pkts = max;
	for (k = 0; k < pkts; k++) {
		u8 *o = out + k * DVM_PKT;

		for (j = 0; j < DVM_PKT_BITS; j++) {
			u32 n = k * DVM_PKT_BITS + j;
			const u8 *row = base + (size_t)(n / width) * stride;
			u8 m = row[tun_at((n % width) * 3 + mpos)];

			if (!(j & 7))
				o[j >> 3] = 0;
			if (!(m & 0x10))		/* inverted */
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

#endif
