/* SPDX-License-Identifier: GPL-2.0-or-later */
/*
 * hp_math.h - an HDR10+ input's figures, from the packet the source sends
 * with the picture (pure: the module and the host tests use the same code).
 *
 * HDR10+ on HDMI is an HDR10 picture with one more InfoFrame, a vendor
 * specific one (IEEE OUI 90-84-8B, 27 bytes), carrying the scene's own
 * figures; the receiver's driver hands its bytes on with every frame
 * (vf->prop.hdr10p_data: the three header bytes and one more, the checksum,
 * the OUI low byte first, then the 24 bytes read here). The layout is the
 * public one (the HDMI transmitter's side of the same kernel builds it,
 * amvecm's hdr10_plus_hdmitx_vsif_parser):
 *
 *   0      bits 7-6 application version (1), bits 5-1 the display peak the
 *          curve below is for, in steps of 32 nits
 *   1      the scene's average of max(R,G,B), steps of 16 nits
 *   2-10   nine figures of the distribution of the scene's max(R,G,B), steps
 *          of 16 nits. The first and the fourth to the ninth: the values 1,
 *          25, 50, 75, 90, 95 and 99 % of the pixels stay under. The second:
 *          the scene's top, the value 99.98 % stay under. The third is not a
 *          value but a percentage (the pixels under 100 nits) and is passed
 *          as it is. (Seen on the Cube 2026-12-15, a film's 32 scenes: the
 *          second is the largest in every one, 240 to 1008 nits, where the
 *          box measured frame peaks with a median of 199 to 1032.)
 *   11     bits 7-4 the number of curve anchors (0-9), bits 3-0 the knee
 *          point's x, bits 9-6
 *   12     bits 7-2 knee x bits 5-0, bits 1-0 knee y bits 9-8
 *   13     knee y bits 7-0
 *   14-22  the anchors, 8 bits each
 *   23     bit 7 graphics overlay, bit 6 no delay
 *
 * A figure of 255 steps is "this much or more" (4080 nits).
 *
 * A packet whose checksum (the fourth byte handed on: the header, the
 * checksum and the 27 bytes after it sum to 0) does not add up is not taken:
 * the receiver keeps packets that fail it. A Dune Real Vision 4K sends such
 * packets with every HDR10+ disc (seen 2026-12-19 on the Staten bench: the
 * figures all zero, or one set unchanged through a film, while the disc's own
 * change with each scene), where the AM9's through the same receiver add up.
 */
#ifndef VP_HP_MATH_H
#define VP_HP_MATH_H

#include "tonemap_uapi.h"

#define HP_RAW 32		/* the bytes the receiver hands on */
#define HP_OUI 0x90848b
#define HP_BODY 8		/* where the figures start */

/* Whether the packet's bytes add up to its checksum. */
static inline bool hp_sum_ok(const u8 *raw)
{
	u8 sum = raw[0] + raw[1] + raw[2];
	int i;

	for (i = 4; i < HP_RAW; i++)
		sum += raw[i];
	return sum == 0;
}

/* The packet's figures into a record's fields; false (and the fields zero)
 * when the bytes are not an HDR10+ packet of application version 1 whose
 * checksum adds up. */
static inline bool hp_parse(const u8 *raw, struct vp_tm_hp *h)
{
	const u8 *b = raw + HP_BODY;
	u32 oui = raw[5] | raw[6] << 8 | (u32)raw[7] << 16;
	int i;

	memset(h, 0, sizeof(*h));
	if (raw[0] != 0x81 || raw[2] != 27 || oui != HP_OUI || b[0] >> 6 != 1 ||
	    !hp_sum_ok(raw))
		return false;
	h->flags = VP_TM_HP_VALID | (b[23] & 0x80 ? VP_TM_HP_OVERLAY : 0) | (b[23] & 0x40 ? VP_TM_HP_NO_DELAY : 0);
	h->target = ((b[0] >> 1) & 31) * 32;
	h->avg = b[1] * 16;
	for (i = 0; i < 9; i++)
		h->dist[i] = i == 2 ? b[2 + i] : b[2 + i] * 16;
	h->peak = h->dist[1];
	h->anchors = b[11] >> 4;
	if (h->anchors > 9)
		h->anchors = 9;
	h->knee_x = (b[11] & 15) << 6 | b[12] >> 2;
	h->knee_y = (b[12] & 3) << 8 | b[13];
	for (i = 0; i < 9; i++)
		h->anchor[i] = i < h->anchors ? b[14 + i] : 0;
	return true;
}

#endif
