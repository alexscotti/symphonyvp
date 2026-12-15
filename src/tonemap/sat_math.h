/* SPDX-License-Identifier: GPL-2.0-or-later */
/*
 * sat_math.h - a standard Dolby Vision picture's saturation, in the HDR
 * block's input matrix. Pure arithmetic: tests/tonemap_logic_test.c builds it
 * on the host.
 *
 * Such a picture's samples are I, P and T, and the block's input matrix takes
 * them to L' M' S' (kernel patch 0015). P and T are the picture's colour
 * around grey, so the matrix's second and third columns times s is the
 * picture with s times the saturation and the same I. The matrix is five
 * registers of 13-bit signed numbers, 1024 as one (set_hdr2_v0.c,
 * set_hdr_matrix: MATRIXI_COEF00_01 to COEF22), a row at a time:
 *   [0] m00 << 16 | m01   [1] m02 << 16 | m10   [2] m11 << 16 | m12
 *   [3] m20 << 16 | m21   [4] m22
 */
#ifndef SYMPHONYVP_SAT_MATH_H
#define SYMPHONYVP_SAT_MATH_H

#include "tonemap_uapi.h"

#define SAT_REGS 5

/* A coefficient times sat / VP_TM_SAT_ONE, to the nearest, as its 13 bits. */
static inline u32 sat_coef(u32 field, u32 sat)
{
	s32 c = (s32)(field & 0x1fff);
	s64 v;

	if (c & 0x1000)
		c -= 0x2000;
	v = (s64)c * sat;
	v = v >= 0 ? (v + VP_TM_SAT_ONE / 2) / VP_TM_SAT_ONE : -((-v + VP_TM_SAT_ONE / 2) / VP_TM_SAT_ONE);
	if (v > 4095)
		v = 4095;
	if (v < -4096)
		v = -4096;
	return (u32)v & 0x1fff;
}

static inline u32 sat_lo(u32 reg, u32 sat)
{
	return (reg & ~0x1fffu) | sat_coef(reg, sat);
}

static inline u32 sat_hi(u32 reg, u32 sat)
{
	return (reg & ~(0x1fffu << 16)) | (sat_coef(reg >> 16, sat) << 16);
}

/* The matrix `base` (its five registers) with sat / VP_TM_SAT_ONE times the
 * saturation, in `out`. VP_TM_SAT_ONE gives `base` back. */
static inline void sat_matrix(const u32 base[SAT_REGS], u32 sat, u32 out[SAT_REGS])
{
	out[0] = sat_lo(base[0], sat);			/* m01 */
	out[1] = sat_hi(base[1], sat);			/* m02 */
	out[2] = sat_hi(sat_lo(base[2], sat), sat);	/* m11, m12 */
	out[3] = sat_lo(base[3], sat);			/* m21 */
	out[4] = sat_lo(base[4], sat);			/* m22 */
}

static inline u32 sat_clamp(u32 sat)
{
	return sat < VP_TM_SAT_MIN ? VP_TM_SAT_MIN : sat > VP_TM_SAT_MAX ? VP_TM_SAT_MAX : sat;
}

#endif
