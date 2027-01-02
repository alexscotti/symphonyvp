/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Host checks of tonemap.ko's pure arithmetic (src/tonemap/capture_math.h).
 * Built and run by tests/test_tonemap_logic.py; prints one line per check,
 * "ok <name>" or "FAIL <name>: <why>". */
#include <math.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "capture_math.h"
#include "dvmeta_math.h"
#include "hp_math.h"
#include "sat_math.h"
#include "fbars_math.h"
#include "lut3d_math.h"
#include "lock_math.h"
#include "pass_math.h"

static int fails;
#define CHECK(name, cond, ...) do { if (cond) printf("ok %s\n", name); \
	else { fails++; printf("FAIL %s: ", name); printf(__VA_ARGS__); printf("\n"); } } while (0)

/* the same conversion in real numbers */
static int bin_real(int y, int u, int v)
{
	double Y = (y - 16) * 299.0, Cb = (u - 128) * 293.0, Cr = (v - 128) * 293.0;
	double r = Y + Cr * 96639 / 65536, g = Y - Cb * 10784 / 65536 - Cr * 37444 / 65536, b = Y + Cb * 123299 / 65536;
	double m = fmax(r, fmax(g, b));
	return (int)(fmin(fmax(m, 0), 65535)) >> 9;
}

/* An HDR10+ packet's checksum put right after a test changes its bytes. */
static void hp_test_sum(u8 *b)
{
	u8 sum = b[0] + b[1] + b[2];
	int i;

	for (i = 5; i < HP_RAW; i++)
		sum += b[i];
	b[4] = (u8)-sum;
}

/* A 10-bit 4:2:2 frame as vdin stores it, the way it was read out of the
 * Cube's memory on 2026-12-18 (each 8 bytes reversed, then 5 bytes a pixel
 * pair as one big-endian number: field 3, bits 39-30, read Y; field 2 Cb;
 * field 1 the second pixel's Y; field 0 Cr). */
#define P10_W 1920
#define P10_H 1080
static u8 *p10_buf;
static u32 p10_stride;

static void p10_store(u32 x, u32 y, u32 y0, u32 cb, u32 y1, u32 cr)
{
	u64 v = (u64)y0 << 30 | (u64)cb << 20 | (u64)y1 << 10 | cr;
	u8 *row = p10_buf + (size_t)y * p10_stride;
	int i;

	for (i = 0; i < 5; i++) {
		u32 p = (x / 2) * 5 + i;

		row[(p & ~7u) + 7 - (p & 7)] = (u8)(v >> (8 * (4 - i)));
	}
}

static unsigned int p10_luma(void *c, u32 x, u32 y)
{
	u32 l, cb, cr;

	p10_px(p10_buf + (size_t)y * p10_stride, x, &l, &cb, &cr);
	return l >> 2;
}

int main(void)
{
	long off = 0, n = 0;
	int worst = 0, wy = 0, wu = 0, wv = 0;

	for (int y = 16; y <= 235; y++)
		for (int u = 16; u <= 240; u++)
			for (int v = 16; v <= 240; v++) {
				int r, g, b, d;
				rgb_of(y, u, v, &r, &g, &b);
				d = abs((int)bin_of(r, g, b) - bin_real(y, u, v));
				n++;
				if (d > 1)
					off++;
				if (d > worst) { worst = d; wy = y; wu = u; wv = v; }
			}
	CHECK("rgb_every_legal_code", off == 0, "%ld of %ld codes more than 1 bin off (worst %d at %d,%d,%d)",
	      off, n, worst, wy, wu, wv);
	{	/* 10-bit codes: grey changes bin at the exact code, as the HDR2 block's histogram does
		 * (bin b from luma 64 + 876 b / 128), where the code's top 8 bits alone came 2 codes late */
		int r, g, b, c, bad = 0, late = 0;

		for (c = 64; c <= 940; c++) {
			rgb_fine(2 * c, 1024, 1024, &r, &g, &b);
			bad += (int)bin_of(r, g, b) != min((c - 64) * 128 / 876, 127);
			rgb_of(c >> 2, 128, 128, &r, &g, &b);
			late += (int)bin_of(r, g, b) < min((c - 64) * 128 / 876, 127);
		}
		CHECK("rgb_fine_grey_exact", !bad && late > 200, "%d codes in another bin; 8 bits late on %d", bad, late);
		{	/* a pixel of the tunnel's copy: chroma's and luma's top 8 bits, then the low 4 of each */
			u8 w[8] = { 0, 0, 0, 0, 0, 0xa7, 0x96, 0x80 };	/* bytes 0 1 2 are w[7] w[6] w[5] */
			int cc, yy;

			tun_px(w, 0, &cc, &yy);
			CHECK("tun_px_12_bits", cc == 0x80a && yy == 0x967, "%x %x", cc, yy);
		}
	}
	{
		int r, g, b;
		rgb_of(200, 60, 128, &r, &g, &b);
		CHECK("rgb_saturated_blue", bin_of(r, g, b) == 113, "bin %u", bin_of(r, g, b));
		rgb_of(210, 16, 146, &r, &g, &b);	/* yellow */
		CHECK("rgb_yellow", abs((int)bin_of(r, g, b) - bin_real(210, 16, 146)) <= 1,
		      "bin %u, real %d", bin_of(r, g, b), bin_real(210, 16, 146));
		rgb_of(81, 90, 240, &r, &g, &b);	/* red */
		CHECK("rgb_red", abs((int)bin_of(r, g, b) - bin_real(81, 90, 240)) <= 1, "bin %u, real %d",
		      bin_of(r, g, b), bin_real(81, 90, 240));
	}
	{	/* the tunnel's copy: 8-byte words, last byte first */
		CHECK("tun_at word 0", tun_at(0) == 7 && tun_at(7) == 0 && tun_at(3) == 4, "%u %u %u", tun_at(0), tun_at(7), tun_at(3));
		CHECK("tun_at word 1", tun_at(8) == 15 && tun_at(9) == 14 && tun_at(15) == 8, "%u %u %u", tun_at(8), tun_at(9), tun_at(15));
		CHECK("tun_at line end", tun_at(3839) == 3832, "%u", tun_at(3839));
		CHECK("tun_copy third", tun_copy_ok(3840, 1280, 3840), "3840 -> 1280 refused");
		CHECK("tun_copy quarter", !tun_copy_ok(4096, 1024, 3072) && !tun_copy_ok(3840, 960, 2880), "a quarter taken");
		/* the AM9's LLDV menu (2026-12-19), copy bytes: blue Y 78 Cb 164, white text Y 150 Cb 128, Cr 128 */
		int r, g, b, r2, g2, b2;
		rgb_fine(1200, 1024, 1024, &r2, &g2, &b2);
		tun_rgb(2400, 2048, 2624, 1248, 2048, 2416, 1, &r, &g, &b);	/* Cr its own; blue one side, white the other */
		CHECK("tun_edge_takes_the_same_surface", bin_of(r, g, b) == bin_of(r2, g2, b2), "bin %u, white %u",
		      bin_of(r, g, b), bin_of(r2, g2, b2));
		tun_rgb(2400, 2048, 2048, 2416, 2624, 1248, 1, &r, &g, &b);
		CHECK("tun_edge_either_order", bin_of(r, g, b) == bin_of(r2, g2, b2), "bin %u", bin_of(r, g, b));
		tun_rgb(2400, 2048, 2400, 1760, 2464, 1600, 1, &r, &g, &b);	/* a thin stroke: both sides edge pixels */
		CHECK("tun_thin_stroke_no_colour_borrowed", bin_of(r, g, b) == bin_of(r2, g2, b2), "bin %u, white %u",
		      bin_of(r, g, b), bin_of(r2, g2, b2));
		tun_rgb(1248, 2624, 2048, 1264, 2048, 1232, 0, &r, &g, &b);	/* the blue itself: Cb its own */
		rgb_fine(624, 1312, 1024, &r2, &g2, &b2);
		CHECK("tun_own_sample_kept", bin_of(r, g, b) == bin_of(r2, g2, b2), "bin %u, blue %u",
		      bin_of(r, g, b), bin_of(r2, g2, b2));
		tun_rgb(2400, 2048, 2560, 2336, 2560, 2480, 0, &r, &g, &b);	/* inside a red area: its Cr */
		rgb_fine(1200, 1024, 1280, &r2, &g2, &b2);
		CHECK("tun_area_colour_kept", bin_of(r, g, b) == bin_of(r2, g2, b2), "bin %u, red %u",
		      bin_of(r, g, b), bin_of(r2, g2, b2));
		tun_rgb(2400, 2048, 2560, 2400, 1920, 2400, 0, &r, &g, &b);	/* two surfaces alike in luma: the smaller */
		rgb_fine(1200, 1024, 960, &r2, &g2, &b2);
		CHECK("tun_smaller_of_two", bin_of(r, g, b) == bin_of(r2, g2, b2), "bin %u, %u", bin_of(r, g, b),
		      bin_of(r2, g2, b2));
		CHECK("tun_copy shape", !tun_copy_ok(3840, 1280, 3832) && !tun_copy_ok(3840, 1280, 3844) &&
		      !tun_copy_ok(3, 1, 8) && !tun_copy_ok(0, 0, 0), "a short, unaligned or odd copy taken");
	}

	{
		u32 y0, y1, x0, x1;
		bar_rows(0, 0, 5000, 0, 3840, 2160, 960, 540, &y0, &y1, &x0, &x1);	/* bottom > frame */
		CHECK("bars_never_wrap", y0 <= y1 && y1 <= 540 && x0 <= x1 && x1 <= 960, "%u %u %u %u", y0, y1, x0, x1);
		bar_rows(280, 0, 280, 0, 3840, 2160, 960, 540, &y0, &y1, &x0, &x1);
		CHECK("bars_scaled", y0 == 70 && y1 == 470 && x0 == 0 && x1 == 960, "%u %u %u %u", y0, y1, x0, x1);
		bar_rows(9000, 9000, 9000, 9000, 3840, 2160, 960, 540, &y0, &y1, &x0, &x1);
		CHECK("bars_absurd_whole", y0 == 0 && y1 == 540 && x0 == 0 && x1 == 960, "%u %u %u %u", y0, y1, x0, x1);
		bar_rows(0, 0, 0, 0, 0, 0, 960, 540, &y0, &y1, &x0, &x1);
		CHECK("bars_unknown_frame", y0 == 0 && y1 == 540 && x0 == 0 && x1 == 960, "%u %u %u %u", y0, y1, x0, x1);
	}
	{	/* the metadata in a TV-led Dolby Vision frame (frames captured on the Cube) */
		static u8 top[46080], pk[DVM_MAX_PKTS * DVM_PKT], pay[DVM_MAX_PAYLOAD], want[DVM_MAX_PAYLOAD];
		const char *dir = getenv("VP_TEST_DATA");
		char path[512];
		FILE *f;
		size_t wn = 0;
		u32 n;
		int r;

		CHECK("dvm_crc_check_value", dvm_crc((const u8 *)"123456789", 9) == 0x0376e6e7, "%08x",
		      dvm_crc((const u8 *)"123456789", 9));
		CHECK("dvm_lines", dvm_lines(3840, 15) == 4 && dvm_lines(1920, 15) == 8 && dvm_lines(0, 15) == 0,
		      "%u %u", dvm_lines(3840, 15), dvm_lines(1920, 15));
		snprintf(path, sizeof(path), "%s/tvled_payload.bin", dir ? dir : ".");
		f = fopen(path, "rb");
		if (f) { wn = fread(want, 1, sizeof(want), f); fclose(f); }
		snprintf(path, sizeof(path), "%s/tvled_top_intact.bin", dir ? dir : ".");
		f = fopen(path, "rb");
		n = 0; r = -100;
		if (f && fread(top, 1, sizeof(top), f) == sizeof(top)) {
			n = dvm_extract(top, 11520, 3840, 4, DVM_M_RGB, pk, DVM_MAX_PKTS);
			r = dvm_assemble(pk, n, pay, sizeof(pay));
		}
		if (f) fclose(f);
		CHECK("dvm_intact_packets", n == 15 && DVM_TYPE(pk[0]) == DVM_START && dvm_crc_ok(pk) &&
		      dvm_crc_ok(pk + 3 * DVM_PKT) && DVM_TYPE(pk[3 * DVM_PKT]) == DVM_TAIL, "%u packets, first %02x", n, pk[0]);
		CHECK("dvm_intact_payload", r == 136 && wn == 136 && !memcmp(pay, want, 136), "assemble %d, expected file %zu bytes", r, wn);
		if (r == 136) {		/* one copy of each packet damaged: the others serve */
			pk[10] ^= 1; pk[4 * DVM_PKT + 20] ^= 0x80;
			r = dvm_assemble(pk, n, pay, sizeof(pay));
			CHECK("dvm_damaged_copy", r == 136 && !memcmp(pay, want, 136), "%d", r);
			pk[DVM_PKT + 10] ^= 1; pk[2 * DVM_PKT + 10] ^= 1;	/* every copy of the first */
			CHECK("dvm_no_first", dvm_assemble(pk, n, pay, sizeof(pay)) == DVM_E_NOCRC, "%d", dvm_assemble(pk, n, pay, sizeof(pay)));
			CHECK("dvm_too_few", dvm_assemble(pk, 0, pay, sizeof(pay)) == DVM_E_NOCRC, "taken from no packets");
		}
		if (wn == 136) {	/* the payload's blocks: the shot's figures and the bars */
			u32 v[4] = { 9, 9, 9, 9 };
			u32 k1 = dvm_level(want, 136, 1, v, 3);

			CHECK("dvm_level1", k1 == 3 && v[0] == 12 && v[1] == 3317 && v[2] == 1067, "%u: %u %u %u", k1, v[0], v[1], v[2]);
			k1 = dvm_level(want, 136, 5, v, 4);
			CHECK("dvm_level5", k1 == 4 && v[0] == 0 && v[1] == 0 && v[2] == 280 && v[3] == 280, "%u: %u %u %u %u", k1, v[0], v[1], v[2], v[3]);
			CHECK("dvm_level_absent", dvm_level(want, 136, 9, v, 4) == 0 && dvm_level(want, 70, 1, v, 3) == 0 &&
			      dvm_level(want, 80, 1, v, 3) == 0, "a level made up");
			{	/* the same in one pass, with the source's peak and the trims */
				struct dvm_info d;
				struct vp_tm_frame rec;
				memset(&rec, 0xff, sizeof(rec));
				dvm_info_of(want, 136, &d);
				dvm_fill(&rec, &d);
				CHECK("dvm_info", d.l1[1] == 3317 && d.has_bars && d.bars[2] == 280 && d.src_max == 3696 && d.trims == 1 &&
				      d.trim[0][0] == 2081 && d.trim[0][1] == 1382 && d.trim[0][2] == 2069 && d.trim[0][3] == 1611 &&
				      d.trim[0][4] == 2048 && d.trim[0][5] == 1935,
				      "l1 max %u, bars %d, src %u, trims %u: %u %u %u %u", d.l1[1], d.has_bars, d.src_max, d.trims,
				      d.trim[0][0], d.trim[0][1], d.trim[0][2], d.trim[0][3]);
				CHECK("dvm_fill", rec.dv_max == 3317 && rec.dv_src_max == 3696 && rec.dv_trims == 1 && rec.dv_trim[0][1] == 1382 &&
				      rec.dv_trim[1][0] == 0 && rec.dv_l3 == 0 && rec.dv_flags == VP_TM_DV_BARS, "%u %u %u", rec.dv_max, rec.dv_src_max, rec.dv_trims);
				memset(d.bars, 0, sizeof(d.bars));	/* level 5 there, no bars in it */
				dvm_fill(&rec, &d);
				CHECK("dvm_fill_no_bars", rec.dv_flags == 0, "%u", rec.dv_flags);
				dvm_info_of(want, 60, &d);
				CHECK("dvm_info_short", d.trims == 0 && d.l1[1] == 0 && !d.has_bars && d.src_max == 0, "something read from 60 bytes");
			}
			{	/* a film made with content mapping 4.0 (seen from an AM9, 2026-12-17: levels 1,
				 * 2 x 3, 4, 5, 6, 3, 8, 9, 254): its level 3 offsets are counted into the shot's
				 * figures, the average 2048 + 2 x (1393 - 2048) */
				static u8 p40[512];
				struct dvm_info d;
				struct vp_tm_frame rec;
				size_t n40 = 0;

				snprintf(path, sizeof(path), "%s/tvled_payload_cm40.bin", dir ? dir : ".");
				f = fopen(path, "rb");
				if (f) { n40 = fread(p40, 1, sizeof(p40), f); fclose(f); }
				memset(&rec, 0xff, sizeof(rec));
				dvm_info_of(p40, (u32)n40, &d);
				dvm_fill(&rec, &d);
				CHECK("dvm_cm40_info", n40 == 216 && d.l1[0] == 0 && d.l1[1] == 4089 && d.l1[2] == 2048 && d.has_l3 &&
				      d.l3[0] == 2048 && d.l3[1] == 2048 && d.l3[2] == 1393 && d.trims == 3 && d.has_bars,
				      "%zu bytes: l1 %u %u %u, l3 %d %u %u %u, trims %u", n40, d.l1[0], d.l1[1], d.l1[2], d.has_l3,
				      d.l3[0], d.l3[1], d.l3[2], d.trims);
				CHECK("dvm_cm40_fill", rec.dv_min == 0 && rec.dv_max == 4089 && rec.dv_avg == 738 && rec.dv_l3 == 1 &&
				      rec.dv_flags == (VP_TM_DV_BARS | VP_TM_DV_CM40) && rec.dv_trims == 3 && rec.dv_trim[0][0] == 2081,
				      "%u %u %u l3 %u", rec.dv_min, rec.dv_max, rec.dv_avg, rec.dv_l3);
				{	/* offsets that leave a shot no range (a film's, 2026-12-22): figures still */
					struct dvm_info e = d;
					struct vp_tm_frame r2;

					e.l1[1] = 2081; e.l1[2] = 1229; e.l3[1] = 1007; e.l3[2] = 1434;
					dvm_fill(&r2, &e);
					CHECK("dvm_fill_empty_range", r2.dv_min == 0 && r2.dv_max == 1 && r2.dv_avg == 1 && r2.dv_l3 == 1,
					      "%u %u %u", r2.dv_min, r2.dv_max, r2.dv_avg);
				}
				CHECK("dvm_l8", d.l8s == 1 && rec.dv_l8[0][0] == 1 && rec.dv_l8[0][1] == 2048 && rec.dv_l8[0][5] == 2048 &&
				      rec.dv_l8[0][6] == 2048 && rec.dv_l8[0][7] == 2048 && rec.dv_l8[1][0] == 0, "%u", d.l8s);
				{	/* every length of the block (13, 15, 17, 23, 29 bytes), a short one,
					 * and more blocks than there is room for */
					static const u8 lens[8] = { 13, 15, 17, 23, 29, 12, 13, 13 };
					static u8 q[512];
					u32 o = 71, i, b;

					memset(q, 0, sizeof(q));
					q[70] = 8;
					for (b = 0; b < 8; b++) {
						q[o + 3] = lens[b];
						q[o + 4] = 8;
						q[o + 5] = (u8)(b + 1);
						for (i = 1; i < lens[b]; i++)	/* the k-th number: b.k in hex */
							q[o + 5 + i] = i & 1 ? (u8)(b + 1) : (u8)(i / 2);
						o += 5 + lens[b];
					}
					dvm_info_of(q, o, &d);
					dvm_fill(&rec, &d);
					CHECK("dvm_l8_lengths", d.l8s == 4 && d.cm40 && rec.dv_l8[0][0] == 1 && rec.dv_l8[0][1] == 0x101 &&
					      rec.dv_l8[0][5] == 0x105 && rec.dv_l8[0][6] == 2048 && rec.dv_l8[0][7] == 2048 &&
					      rec.dv_l8[1][6] == 0x207 && rec.dv_l8[1][7] == 2048 &&
					      rec.dv_l8[2][6] == 0x307 && rec.dv_l8[2][7] == 0x308 &&
					      rec.dv_l8[3][3] == 0x403 && rec.dv_l8[3][7] == 0x408, "%u blocks", d.l8s);
					q[70] = 1;			/* a block of 12 bytes: no trim, a 4.0 film all the same */
					q[74] = 12;
					dvm_info_of(q, 71 + 5 + 12, &d);
					CHECK("dvm_l8_short", d.l8s == 0 && d.cm40, "%u", d.l8s);
				}
				/* a payload with no CRC of its own (vdin's reading) is whole when its
				 * blocks end where it does: not cut short, not longer, not with a
				 * packet's bytes missing from the middle (what follows moves up and
				 * the size stays), not with another payload's bytes after its first
				 * packet's 119 */
				{
					static u8 q[512];

					CHECK("dvm_whole_real", wn == 136 && dvm_whole(want, 136) && n40 == 216 && dvm_whole(p40, 216), "");
					CHECK("dvm_whole_cut", !dvm_whole(want, 100) && !dvm_whole(want, 135) && !dvm_whole(want, 70) &&
					      !dvm_whole(p40, 215), "a payload cut short passed");
					memcpy(q, p40, 216);
					CHECK("dvm_whole_longer", !dvm_whole(q, 217) && !dvm_whole(q, 512), "bytes after the last block passed");
					memcpy(q, p40, 90);
					memcpy(q + 90, p40 + 130, 216 - 130);
					memcpy(q + 90 + 216 - 130, p40 + 100, 40);
					CHECK("dvm_whole_hole", !dvm_whole(q, 216), "40 bytes missing from the middle passed");
					memcpy(q, p40, 119);
					memset(q + 119, 0, 216 - 119);
					memcpy(q + 119, want + 119, 136 - 119);
					CHECK("dvm_whole_other_tail", !dvm_whole(q, 216), "another payload's tail passed");
				}
				CHECK("dvm_offset_ends", dvm_offset(100, 1900) == 0 && dvm_offset(4000, 2200) == 4095 &&
				      dvm_offset(1229, 2048) == 1229 && dvm_offset(1229, 1726) == 585, "%u %u %u %u",
				      dvm_offset(100, 1900), dvm_offset(4000, 2200), dvm_offset(1229, 2048), dvm_offset(1229, 1726));
			}
			/* cut short inside a later block: the blocks before it are still read */
			CHECK("dvm_level_cut", dvm_level(want, 100, 1, v, 3) == 3 && dvm_level(want, 100, 5, v, 4) == 0, "read past the end");
		}
		if (wn == 136) {	/* the picture measured: integers against real numbers */
			static const double L2R[9] = { 3.06441879, -2.16597676, 0.10155818, -0.65612108, 1.78554118,
						       -0.12943749, 0.01736321, -0.04725154, 1.03004253 };
			static const s32 want_g[9] = { 6632, -4762, 178, -1473, 3846, -325, -6, -146, 2200 };
			s32 ma[9], mg[9], mo[3];
			int mr = dvm_matrices(want, 136, ma, mg), far = 0, lfar = 0, worst = 0, cnt = 0, gdiff = 0;

			CHECK("dvm_offsets_ipt", dvm_offsets(want, 136, mo) == 0 && mo[0] == 0 && mo[1] == 32768 && mo[2] == 32768 &&
			      dvm_offsets(want, 49, mo) == -1, "%d %d %d", mo[0], mo[1], mo[2]);
			dvm_offsets(want, 136, mo);

			for (int i = 0; i < 9; i++)
				gdiff += abs(mg[i] - want_g[i]) > 1;
			CHECK("dvm_matrices", mr == 0 && ma[0] == 8194 && ma[2] == 1681 && ma[8] == -5545 && gdiff == 0,
			      "%d: a %d %d %d, g %d %d %d", mr, ma[0], ma[2], ma[8], mg[0], mg[1], mg[8]);
			CHECK("dvm_matrices_short", dvm_matrices(want, 49, ma, mg) == -1, "a short payload taken");
			dvm_matrices(want, 136, ma, mg);
			for (int i = 0; i <= 4095; i += 21)
				for (int p = 1500; p <= 2600; p += 55)
					for (int t = 1500; t <= 2600; t += 55) {
						double v[3] = { i / 4095.0, p / 4095.0 - 0.5, t / 4095.0 - 0.5 }, lms[3], rgb[3], m, y;
						unsigned int b, lb;

						for (int r = 0; r < 3; r++) {
							double e = (ma[r * 3] * v[0] + ma[r * 3 + 1] * v[1] + ma[r * 3 + 2] * v[2]) / 8192.0;
							double x = pow(fmin(fmax(e, 0), 1), 1 / (2523.0 / 4096 * 128));
							lms[r] = pow(fmax(x - 3424.0 / 4096, 0) / (2413.0 / 4096 * 32 - 2392.0 / 4096 * 32 * x), 1 / (2610.0 / 16384));
						}
						for (int r = 0; r < 3; r++) {
							double x = 0;
							for (int c = 0; c < 3; c++) {
								double gc = 0;
								for (int k = 0; k < 3; k++)
									gc += L2R[r * 3 + k] * ((k == c ? 17080 : -348) / 16384.0);
								x += gc * lms[c];
							}
							rgb[r] = fmin(fmax(x, 0), 1);
						}
						m = fmax(rgb[0], fmax(rgb[1], rgb[2]));
						y = 0.2627 * rgb[0] + 0.678 * rgb[1] + 0.0593 * rgb[2];
						#define REALBIN(x) ((int)fmin(127, floor(128 * pow((3424.0 / 4096 + 2413.0 / 4096 * 32 * pow(x, 2610.0 / 16384)) / (1 + 2392.0 / 4096 * 32 * pow(x, 2610.0 / 16384)), 2523.0 / 4096 * 128))))
						dvm_pixel_bins(ma, mg, mo, i, p, t, &b, &lb);
						int d = abs((int)b - (m > 0 ? REALBIN(m) : 0)), dl = abs((int)lb - (y > 0 ? REALBIN(y) : 0));
						cnt++;
						far += d > 1; lfar += dl > 1;
						if (d > worst) worst = d;
					}
			CHECK("dvm_pixel_bins", cnt > 50000 && far == 0 && lfar == 0, "%d of %d pixels more than a bin off (luminance %d), worst %d",
			      far, cnt, lfar, worst);
			{	/* black, and the brightest sample there is */
				unsigned int b, lb;
				dvm_pixel_bins(ma, mg, mo, 0, 2048, 2048, &b, &lb);
				CHECK("dvm_pixel_black", b == 0 && lb == 0, "%u %u", b, lb);
				dvm_pixel_bins(ma, mg, mo, 4095, 2048, 2048, &b, &lb);
				CHECK("dvm_pixel_white", b == 127 && lb == 127, "%u %u", b, lb);
			}
			{	/* a picture sent as Y Cb Cr: its payload's matrices and offsets, and the
				 * light its pixels are (BT.2020 PQ, limited range: the same as HDR10) */
				static const u8 ycc[71] = {
					0x00, 0x00, 0x25, 0x66, 0x00, 0x00, 0x35, 0xea, 0x25, 0x66, 0xf9, 0xfc, 0xeb, 0x1c,
					0x25, 0x66, 0x44, 0xca, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x08, 0x00, 0x00, 0x00,
					0x08, 0x00, 0x00, 0x00, 0x1c, 0x36, 0x22, 0x43, 0x01, 0x86, 0x0a, 0x5e, 0x30, 0x8e,
					0x05, 0x14, 0x00, 0x00, 0x01, 0xa6, 0x3e, 0x5a, 0xff, 0xff, 0x00, 0x00, 0x00, 0x00,
					0x00, 0x00, 0x00, 0x00, 0x0c, 0x00, 0x01, 0x01, 0x00, 0x07, 0x0c, 0x07, 0x00, 0x2a,
					0x00,
				};
				/* Y, Cb, Cr (12 bits) and BT.2020 R, G, B in nits, worked out from
				 * BT.2100's own formulas below (not from the code under test) */
				static const int px[6][3] = { { 256, 2048, 2048 }, { 2048, 2048, 2048 }, { 2700, 2048, 2048 },
							      { 1500, 1800, 2600 }, { 1500, 2500, 1700 }, { 2200, 1700, 1900 } };
				s32 ya[9], yg[9], yo[3];
				int yr = dvm_matrices(ycc, 71, ya, yg), ident = 1, off_bins = 0, off_wrong = 0;
				unsigned int b, lb;

				for (int i = 0; i < 9; i++)
					ident &= abs(yg[i] - (i % 4 == 0 ? 2048 : 0)) <= 1;
				CHECK("dvm_matrices_ycc", yr == 0 && ya[0] == 9574 && ya[1] == 0 && ya[2] == 13802 && ya[4] == -1540 &&
				      ya[7] == 17610 && ident, "%d: a %d %d %d, g %d %d %d %d", yr, ya[0], ya[1], ya[2], yg[0], yg[1], yg[4], yg[8]);
				CHECK("dvm_offsets_ycc", dvm_offsets(ycc, 71, yo) == 0 && yo[0] == 4096 && yo[1] == 32768 && yo[2] == 32768,
				      "%d %d %d", yo[0], yo[1], yo[2]);
				for (int k = 0; k < 6; k++) {
					/* BT.2020 non-constant luminance, limited range, then ST 2084 */
					double yv = (px[k][0] - 256) / 3504.0, cb = (px[k][1] - 2048) / 3584.0, cr = (px[k][2] - 2048) / 3584.0;
					double e[3] = { yv + 1.4746 * cr, yv - 0.16455 * cb - 0.57135 * cr, yv + 1.8814 * cb }, m = 0, y;
					double lin[3];

					for (int c = 0; c < 3; c++) {
						double x = pow(fmin(fmax(e[c], 0), 1), 1 / (2523.0 / 4096 * 128));
						lin[c] = pow(fmax(x - 3424.0 / 4096, 0) / (2413.0 / 4096 * 32 - 2392.0 / 4096 * 32 * x), 1 / (2610.0 / 16384));
						m = fmax(m, lin[c]);
					}
					y = 0.2627 * lin[0] + 0.678 * lin[1] + 0.0593 * lin[2];
					dvm_pixel_bins(ya, yg, yo, px[k][0], px[k][1], px[k][2], &b, &lb);
					off_bins += abs((int)b - (m > 0 ? REALBIN(m) : 0)) > 1 || abs((int)lb - (y > 0 ? REALBIN(y) : 0)) > 1;
					/* with the I P T offsets the same pixel reads brighter: the fault this guards */
					if (k == 1) {
						s32 ipt_off[3] = { 0, 32768, 32768 };
						unsigned int wb, wlb;

						dvm_pixel_bins(ya, yg, ipt_off, px[k][0], px[k][1], px[k][2], &wb, &wlb);
						off_wrong = (int)wb - (int)b;
					}
				}
				CHECK("dvm_pixel_bins_ycc", off_bins == 0, "%d of 6 pixels more than a bin off", off_bins);
				CHECK("dvm_pixel_ycc_needs_its_offset", off_wrong >= 4, "a grey read only %d bins brighter without it", off_wrong);
				dvm_pixel_bins(ya, yg, yo, 256, 2048, 2048, &b, &lb);
				CHECK("dvm_pixel_ycc_black", b == 0 && lb == 0, "%u %u", b, lb);
				{	/* an offset above 1: none such, the I P T ones */
					u8 bad[71];

					memcpy(bad, ycc, 71);
					bad[24] = 0x20;
					CHECK("dvm_offsets_bad", dvm_offsets(bad, 71, yo) == 0 && yo[0] == 0 && yo[1] == 32768 && yo[2] == 32768,
					      "%d %d %d", yo[0], yo[1], yo[2]);
				}
			}
		}
		/* too few lines for the second packet's copies: said so, nothing made up */
		n = dvm_extract(top, 11520, 3840, 1, DVM_M_RGB, pk, DVM_MAX_PKTS);
		r = dvm_assemble(pk, n, pay, sizeof(pay));
		CHECK("dvm_short", n == 3 && r == DVM_E_SHORT, "%u packets, %d", n, r);
		CHECK("dvm_bad_shape", dvm_extract(top, 11519, 3840, 4, DVM_M_RGB, pk, DVM_MAX_PKTS) == 0 &&
		      dvm_extract(top, 11520, 3848, 4, DVM_M_RGB, pk, DVM_MAX_PKTS) == 0, "an unaligned or short line taken");
		/* a YCbCr 4:4:4 link: the bytes in another order, the same payload; read as
		 * the other order, nothing */
		snprintf(path, sizeof(path), "%s/tvled_top_intact_ycc.bin", dir ? dir : ".");
		f = fopen(path, "rb");
		n = 0; r = -100;
		if (f && fread(top, 1, sizeof(top), f) == sizeof(top)) {
			int wrong;

			n = dvm_extract(top, 11520, 3840, 4, DVM_M_RGB, pk, DVM_MAX_PKTS);
			wrong = dvm_assemble(pk, n, pay, sizeof(pay));
			n = dvm_extract(top, 11520, 3840, 4, DVM_M_YCC, pk, DVM_MAX_PKTS);
			r = dvm_assemble(pk, n, pay, sizeof(pay));
			CHECK("dvm_ycc_wrong_order", wrong == DVM_E_NOCRC, "%d", wrong);
		}
		if (f) fclose(f);
		CHECK("dvm_ycc_payload", r == 136 && wn == 136 && !memcmp(pay, want, 136), "assemble %d", r);
		CHECK("dvm_bad_order", dvm_extract(top, 11520, 3840, 4, 3, pk, DVM_MAX_PKTS) == 0, "byte 3 of 3 read");
		/* the same picture sent through a 4:4:4 to 4:2:2 conversion: no CRC is right */
		snprintf(path, sizeof(path), "%s/tvled_top_averaged.bin", dir ? dir : ".");
		f = fopen(path, "rb");
		n = 0; r = -100;
		if (f && fread(top, 1, sizeof(top), f) == sizeof(top)) {
			n = dvm_extract(top, 11520, 3840, 4, DVM_M_RGB, pk, DVM_MAX_PKTS);
			r = dvm_assemble(pk, n, pay, sizeof(pay));
		}
		if (f) fclose(f);
		CHECK("dvm_averaged", n == 15 && r == DVM_E_NOCRC, "%u packets, %d", n, r);
		memset(top, 0, sizeof(top));		/* a black picture that is not Dolby Vision */
		n = dvm_extract(top, 11520, 3840, 4, DVM_M_RGB, pk, DVM_MAX_PKTS);
		CHECK("dvm_black", dvm_assemble(pk, n, pay, sizeof(pay)) < 0, "metadata found in black");
		/* rampecho, 1920x1080 RGB: the bits sent plain, not inverted; one packet */
		snprintf(path, sizeof(path), "%s/tvled_top_plain_1080.bin", dir ? dir : ".");
		f = fopen(path, "rb");
		n = 0; r = -100;
		if (f && fread(top, 1, 5760 * 4, f) == 5760 * 4) {
			int inverted;

			n = dvm_extract(top, 5760, 1920, 4, DVM_M_RGB, pk, DVM_MAX_PKTS);
			inverted = dvm_assemble(pk, n, pay, sizeof(pay));
			n = dvm_extract(top, 5760, 1920, 4, DVM_M_RGB | DVM_M_PLAIN, pk, DVM_MAX_PKTS);
			r = dvm_assemble(pk, n, pay, sizeof(pay));
			CHECK("dvm_plain_read_inverted", inverted < 0, "%d", inverted);
		}
		if (f) fclose(f);
		CHECK("dvm_plain", n == 7 && r == 93, "%u packets, assemble %d", n, r);
		CHECK("dvm_plain_bad", dvm_extract(top, 5760, 1920, 4, DVM_M_PLAIN | 3, pk, DVM_MAX_PKTS) == 0 &&
		      dvm_extract(top, 5760, 1920, 4, 16, pk, DVM_MAX_PKTS) == 0 &&
		      dvm_extract(top, 5760, 1920, 4, DVM_M_PARITY | 1, pk, DVM_MAX_PKTS) == 0, "a fourth byte or an unknown flag read");
		/* the bit is the parity of the pixel's 24 bits: every kept frame reads so, whatever
		 * its byte order or source, and a picture that reaches the top line reads no other way */
		{
			static const struct { const char *file; u32 stride, w; int want; } pf[] = {
				{ "tvled_top_intact.bin", 11520, 3840, 136 }, { "tvled_top_intact_ycc.bin", 11520, 3840, 0 },
				{ "tvled_top_plain_1080.bin", 5760, 1920, 0 }, { "tvled_top_picture.bin", 11520, 3840, 136 },
				{ "tvled_top_averaged.bin", 11520, 3840, -1 },
			};
			unsigned int q;

			for (q = 0; q < sizeof(pf) / sizeof(pf[0]); q++) {
				char nm[64];
				int got = -100;

				snprintf(path, sizeof(path), "%s/%s", dir ? dir : ".", pf[q].file);
				f = fopen(path, "rb");
				if (f && fread(top, 1, pf[q].stride * 4, f) == pf[q].stride * 4) {
					n = dvm_extract(top, pf[q].stride, pf[q].w, 4, DVM_M_PARITY, pk, DVM_MAX_PKTS);
					got = dvm_assemble(pk, n, pay, sizeof(pay));
				}
				if (f)
					fclose(f);
				snprintf(nm, sizeof(nm), "dvm_parity_%u", q);
				CHECK(nm, pf[q].want < 0 ? got < 0 : pf[q].want ? got == pf[q].want : got > 0, "%s: %d", pf[q].file, got);
			}
			/* ... and the picture frame not by chroma's lowest bit, either way */
			snprintf(path, sizeof(path), "%s/tvled_top_picture.bin", dir ? dir : ".");
			f = fopen(path, "rb");
			r = 0;
			if (f && fread(top, 1, 11520 * 4, f) == 11520 * 4) {
				n = dvm_extract(top, 11520, 3840, 4, DVM_M_RGB, pk, DVM_MAX_PKTS);
				r = dvm_assemble(pk, n, pay, sizeof(pay));
			}
			if (f)
				fclose(f);
			CHECK("dvm_picture_not_by_lowest_bit", r < 0, "%d", r);
		}
	}
	{	/* a standard Dolby Vision picture's saturation in the input matrix */
		/* I P T -> L' M' S' measured from a disc: 1024 100 210 / 1024 -117 136 / 1024 33 -693 */
		const u32 base[SAT_REGS] = { 1024u << 16 | 100, 210u << 16 | 1024, (u32)(-117 & 0x1fff) << 16 | 136,
					     1024u << 16 | 33, (u32)(-693 & 0x1fff) };
		u32 out[SAT_REGS], half[SAT_REGS], up[SAT_REGS];

		sat_matrix(base, VP_TM_SAT_ONE, out);
		CHECK("sat_one_is_the_matrix", !memcmp(out, base, sizeof(out)), "changed at 1.0");
		sat_matrix(base, 2048, half);
		CHECK("sat_half", half[0] == (1024u << 16 | 50) && half[1] == (105u << 16 | 1024) &&
		      half[2] == ((u32)(-59 & 0x1fff) << 16 | 68) && half[3] == (1024u << 16 | 17) &&
		      half[4] == (u32)(-347 & 0x1fff), "%x %x %x %x %x", half[0], half[1], half[2], half[3], half[4]);
		sat_matrix(base, 4055, out);	/* 0.99 */
		CHECK("sat_099", out[0] == (1024u << 16 | 99) && out[1] == (208u << 16 | 1024) &&
		      out[2] == ((u32)(-116 & 0x1fff) << 16 | 135) && out[3] == (1024u << 16 | 33) &&
		      out[4] == (u32)(-686 & 0x1fff), "%x %x %x %x %x", out[0], out[1], out[2], out[3], out[4]);
		sat_matrix(base, 6144, up);
		CHECK("sat_up", up[1] == (315u << 16 | 1024) && up[4] == (u32)(-1040 & 0x1fff), "%x %x", up[1], up[4]);
		CHECK("sat_coef_limits", sat_coef(4000, 6144) == 4095 && sat_coef((u32)(-4000 & 0x1fff), 6144) == (u32)(-4096 & 0x1fff),
		      "%x %x", sat_coef(4000, 6144), sat_coef((u32)(-4000 & 0x1fff), 6144));
		CHECK("sat_clamp", sat_clamp(0) == VP_TM_SAT_MIN && sat_clamp(4000) == 4000 && sat_clamp(1u << 20) == VP_TM_SAT_MAX, "clamp");
		CHECK("sat_other_bits_kept", sat_lo(0xe0000000u | 1024u << 16 | 100, 2048) == (0xe0000000u | 1024u << 16 | 50), "bits lost");
	}
	{	/* an HDR10+ packet as the Cube's receiver handed it on (a film, 2026-12-15) */
		/* (hp_test_sum: a changed packet's checksum put right) */
		static const u8 raw[HP_RAW] = {
			0x81, 0x01, 0x1b, 0x00, 0x77, 0x8b, 0x84, 0x90, 0x40, 0x01, 0x00, 0x36, 0x5d, 0x00, 0x00, 0x01,
			0x04, 0x07, 0x2d, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x40 };
		u8 b[HP_RAW];
		struct vp_tm_hp h;
		bool ok = hp_parse(raw, &h);

		CHECK("hp_parse", ok && h.flags == (VP_TM_HP_VALID | VP_TM_HP_NO_DELAY) && h.peak == 864 && h.avg == 16 &&
		      h.target == 0 && h.dist[0] == 0 && h.dist[1] == 864 && h.dist[2] == 93 && h.dist[5] == 16 &&
		      h.dist[8] == 720 && h.anchors == 0 && h.knee_x == 0 && h.knee_y == 0 && h.pad == 0,
		      "%d flags %u peak %u avg %u dist %u %u %u", ok, h.flags, h.peak, h.avg, h.dist[1], h.dist[2], h.dist[8]);
		memcpy(b, raw, HP_RAW);		/* a curve: knee (513, 258), 3 anchors, for a 416-nit display, graphics on */
		b[8] = 0x40 | 13 << 1; b[19] = 3 << 4 | 513 >> 6; b[20] = (513 & 63) << 2 | 258 >> 8; b[21] = 258 & 255;
		b[22] = 10; b[23] = 20; b[24] = 30; b[25] = 99; b[31] = 0x80;
		hp_test_sum(b);
		ok = hp_parse(b, &h);
		CHECK("hp_parse_curve", ok && h.flags == (VP_TM_HP_VALID | VP_TM_HP_OVERLAY) && h.target == 416 && h.knee_x == 513 &&
		      h.knee_y == 258 && h.anchors == 3 && h.anchor[0] == 10 && h.anchor[2] == 30 && h.anchor[3] == 0,
		      "%d flags %u target %u knee %u %u anchors %u: %u %u %u %u", ok, h.flags, h.target, h.knee_x, h.knee_y,
		      h.anchors, h.anchor[0], h.anchor[1], h.anchor[2], h.anchor[3]);
		memset(b, 0, HP_RAW);
		CHECK("hp_parse_none", !hp_parse(b, &h) && h.flags == 0 && h.peak == 0, "figures from no packet");
		memcpy(b, raw, HP_RAW); b[6] = 0x85;		/* another vendor's packet */
		CHECK("hp_parse_other_oui", !hp_parse(b, &h) && h.flags == 0, "another vendor's packet taken");
		memcpy(b, raw, HP_RAW); b[8] = 0x00; hp_test_sum(b);	/* application version 0 */
		CHECK("hp_parse_version", !hp_parse(b, &h), "application version 0 taken");
		{	/* a Dune Real Vision 4K's packet (2026-12-19): its checksum does not add up */
			static const u8 dune[HP_RAW] = {
				0x81, 0x01, 0x1b, 0x00, 0x91, 0x8b, 0x84, 0x90, 0x40, 0x1f, 0x01, 0x1f, 0x00, 0x10, 0x1f, 0x2f,
				0x38, 0x3b, 0x3f, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0xc0 };

			CHECK("hp_parse_bad_sum", !hp_parse(dune, &h) && h.flags == 0 && h.peak == 0, "a packet that fails its checksum taken");
			memcpy(b, dune, HP_RAW); hp_test_sum(b);
			CHECK("hp_parse_sum_mended", hp_parse(b, &h) && h.avg == 31 * 16, "the same packet with its sum right refused");
		}
	}
	/* a whole 10-bit 4:2:2 frame: each pixel's own luma, its pair's chroma */
	{
		u32 x, y, l, cb, cr, v[4] = { 0 }, bad = 0;

		p10_stride = 4800;
		p10_buf = calloc(p10_stride, P10_H);
		/* the patch of kernel patch 0019's measurement, and a pair of two lumas */
		p10_store(960, 540, 385, 737, 385, 600);
		p10_px(p10_buf + (size_t)540 * p10_stride, 960, &l, &cb, &cr);
		CHECK("p10_patch", l == 385 && cb == 737 && cr == 600, "%u %u %u", l, cb, cr);
		p10_store(2, 0, 100, 300, 900, 700);
		p10_px(p10_buf, 2, &l, &cb, &cr);
		x = l;
		p10_px(p10_buf, 3, &l, &cb, &cr);
		CHECK("p10_pair", x == 100 && l == 900 && cb == 300 && cr == 700, "%u %u %u %u", x, l, cb, cr);
		p10_store(1918, 0, 64, 512, 940, 512);		/* the line's last pair: inside it */
		p10_px(p10_buf, 1919, &l, &cb, &cr);
		for (x = 0, bad = 0; x < 8; x++)
			bad += p10_buf[p10_stride + x] != 0;
		CHECK("p10_line_end", l == 940 && !bad, "%u, %u bytes of the next line written", l, bad);
		bad = 0;
		/* a letterboxed picture: black bars are luma 64 with chroma 512, which is
		 * not black read as luma (the reader that took chroma for luma saw no bars) */
		for (y = 0; y < P10_H; y++)
			for (x = 0; x < P10_W; x += 2) {
				bool pic = y >= 140 && y < 940;

				p10_store(x, y, pic ? 200 + (x * 7 + y * 3) % 600 : 64, pic ? 400 + x % 200 : 512,
					  pic ? 200 + (x * 5 + y) % 600 : 64, pic ? 600 - y % 200 : 512);
			}
		for (y = 0; y < P10_H && !bad; y += 7)
			for (x = 0; x < P10_W; x += 2) {
				bool pic = y >= 140 && y < 940;

				p10_px(p10_buf + (size_t)y * p10_stride, x + 1, &l, &cb, &cr);
				if (l != (pic ? 200 + (x * 5 + y) % 600 : 64) || cb != (pic ? 400 + x % 200 : 512) ||
				    cr != (pic ? 600 - y % 200 : 512))
					bad++;
			}
		CHECK("p10_frame_round_trip", !bad, "a pixel read back another value");
		CHECK("p10_letterbox_bars", fb_bars(p10_luma, NULL, P10_W, P10_H, 4, 8, 28, v) &&
		      v[0] == 140 && v[1] == 140 && v[2] == 0 && v[3] == 0, "%u %u %u %u", v[0], v[1], v[2], v[3]);
		free(p10_buf);
		/* which frames are such: by the frame's depth and full-pack bit (vdin's
		 * 0x2a02), the line 5 bytes a pair or more (vdin rounds it up to 64) */
		CHECK("p10_ok_1080", p10_frame_ok(0x2a02, 1920, 4800), "");
		CHECK("p10_ok_720_padded", p10_frame_ok(0x2a02, 720, 1856), "");
		CHECK("p10_not_8_bit", !p10_frame_ok(0x0000, 1920, 3840) && !p10_frame_ok(0x0002, 1920, 4800), "");
		CHECK("p10_not_packed", !p10_frame_ok(0x2a00, 1920, 5760), "");
		CHECK("p10_line_too_short", !p10_frame_ok(0x2a02, 1920, 4792), "");
		{
			/* a pair at a time gives what a pixel at a time gives, wherever the pair sits in its words */
			static u8 line[4 * 160];
			u32 v[4], y, cb, cr, i, bad = 0;
			u16 f[4];

			for (i = 0; i < sizeof(line); i++)
				line[i] = (u8)(i * 151 + 3);
			for (i = 0; i < 31; i++) {
				p10_pair(line, i, v);
				p10_px(line, 2 * i, &y, &cb, &cr);
				bad += y != v[0] || cb != v[1] || cr != v[3];
				p10_px(line, 2 * i + 1, &y, &cb, &cr);
				bad += y != v[2];
			}
			CHECK("p10_pair_is_p10_px", !bad, "%u differ", bad);
			/* a block of one pair is the pair */
			p10_pair(line, 5, v);
			p10_block(line, 160, 10, 1, 1, f);
			CHECK("p10_block_of_one", f[0] == v[0] && f[1] == v[1] && f[2] == v[2] && f[3] == v[3], "");
			/* 6 pixels by 4 lines (2160p): the left three pixels' mean luma, the right three's, every pair's chroma */
			{
				u32 sl = 0, sr = 0, sb = 0, sc = 0, j;

				for (j = 0; j < 4; j++)
					for (i = 0; i < 3; i++) {
						p10_pair(line + j * 160, 4 + i, v);
						if (i == 0)
							sl += v[0] + v[2];
						else if (i == 2)
							sr += v[0] + v[2];
						else {
							sl += v[0];
							sr += v[2];
						}
						sb += v[1];
						sc += v[3];
					}
				p10_block(line, 160, 8, 3, 4, f);
				CHECK("p10_block_means", f[0] == (sl + 6) / 12 && f[2] == (sr + 6) / 12 &&
				      f[1] == (sb + 6) / 12 && f[3] == (sc + 6) / 12, "%u %u %u %u", f[0], f[1], f[2], f[3]);
			}
		}
		CHECK("p10_odd_shapes", !p10_frame_ok(0x2a02, 0, 4800) && !p10_frame_ok(0x2a02, 1919, 4800) &&
		      !p10_frame_ok(0x2a02, 1920, 4804), "");
	}
	/* the area a captured frame was measured over: another one than the frame
	 * before's is told apart (its zones are then not sent) */
	{
		struct cap_area last = { 0 };
		const struct cap_area whole = { 960, 540, 0, 960, 0, 540 }, bars = { 960, 540, 0, 960, 69, 471 },
				      other = { 1280, 540, 0, 1280, 0, 540 };
		int first = cap_area_new(&last, &whole), same = cap_area_new(&last, &whole);
		int found = cap_area_new(&last, &bars), kept = cap_area_new(&last, &bars) || cap_area_new(&last, &bars);
		int lost = cap_area_new(&last, &whole), size = cap_area_new(&last, &other);

		CHECK("area_first_frame_not_new", !first && !same, "%d %d", first, same);
		CHECK("area_bars_found", found == 1 && !kept, "%d %d", found, kept);
		CHECK("area_bars_lost", lost == 1, "%d", lost);
		CHECK("area_other_copy", size == 1, "%d", size);
	}
	/* the record: no padding (what is copied to the reader is all fields), the
	 * size vpd reads */
	CHECK("record_layout", sizeof(struct vp_tm_frame) == 1544 &&
	      offsetof(struct vp_tm_frame, dv_l8) == 1480 &&
	      offsetof(struct vp_tm_frame, zones) == 1472 && offsetof(struct vp_tm_frame, zone) == 1184,
	      "size %zu", sizeof(struct vp_tm_frame));
	/* the output's frame period, for timing a 3D LUT write */
	{
		struct vs_period p = { 0 };
		int i, steady_at = -1;

		CHECK("vsp_unknown_not_steady", !vsp_steady(&p), "");
		for (i = 0; i < 48; i++)
			vsp_step(&p, 41708333 + (i % 3 - 1) * 20000);
		CHECK("vsp_24", vsp_steady(&p) && p.ns > 41600000 && p.ns < 41800000, "%llu", (unsigned long long)p.ns);
		vsp_step(&p, 83416666);			/* one vsync without the hook */
		CHECK("vsp_odd_interval_not_steady", !vsp_steady(&p), "");
		CHECK("vsp_odd_interval_not_averaged", p.ns > 41600000 && p.ns < 41800000, "%llu", (unsigned long long)p.ns);
		vsp_step(&p, 41708333);
		CHECK("vsp_steady_again", vsp_steady(&p), "");
		for (i = 0; i < 4; i++) {		/* the output goes to 60 Hz */
			vsp_step(&p, 16683333);
			if (vsp_steady(&p) && steady_at < 0)
				steady_at = i;
			if (vsp_steady(&p) && (p.ns < 16500000 || p.ns > 16900000))
				steady_at = 99;		/* steady on a period that is not the output's */
		}
		CHECK("vsp_rate_change", steady_at == 1, "steady at interval %d, period %llu", steady_at, (unsigned long long)p.ns);
		vsp_step(&p, 33366666);			/* a vsync without the hook, at 60 Hz */
		CHECK("vsp_odd_interval_60", !vsp_steady(&p) && p.ns > 16500000 && p.ns < 16900000, "%llu", (unsigned long long)p.ns);
		vsp_step(&p, 16683333);
		vsp_step(&p, 500000000);		/* a pause: no frame */
		CHECK("vsp_pause_not_steady", !vsp_steady(&p) && p.ns > 16500000 && p.ns < 16900000, "");
		vsp_step(&p, 16683333);
		CHECK("vsp_after_pause", vsp_steady(&p), "");
		p.ns = p.last = 0;
		vsp_step(&p, 33366666);			/* the first interval an odd one */
		vsp_step(&p, 16683333);
		CHECK("vsp_first_odd_waits", !vsp_steady(&p), "");
		vsp_step(&p, 16683333);
		CHECK("vsp_first_odd_corrected", vsp_steady(&p) && p.ns == 16683333, "%llu", (unsigned long long)p.ns);
	}
	/* a table goes in one refresh ahead of its frame's hook, in order, across the wrap */
	CHECK("lut3d_due_ahead", lut3d_due(99, 100, 1) && !lut3d_due(98, 100, 1), "");
	CHECK("lut3d_due_as_shown", lut3d_due(100, 100, 0) && !lut3d_due(99, 100, 0), "");
	CHECK("lut3d_due_late", lut3d_due(105, 100, 1), "");
	CHECK("lut3d_due_nothing_shown", !lut3d_due(0, 1, 1), "");
	CHECK("lut3d_due_wrap", lut3d_due(0xffffffffu, 0, 1) && !lut3d_due(0xfffffffeu, 0, 1), "");
	/* the output's clock held to the input's (lock_math.h) */
	CHECK("lock_period", lock_period_us(4004) == 41708 && lock_period_us(1600) == 16666 && lock_period_us(0) == 0, "%u", lock_period_us(4004));
	CHECK("lock_wrap", lock_wrap(100, 41708) == 100 && lock_wrap(-100, 41708) == -100 && lock_wrap(41000, 41708) == -708 &&
	      lock_wrap(-41000, 41708) == 708 && lock_wrap(20854, 41708) == 20854 && lock_wrap(-20854, 41708) == 20854,
	      "%d %d", lock_wrap(41000, 41708), lock_wrap(-20854, 41708));
	CHECK("lock_setpoint", lock_setpoint(20000, 41708) == 20000 && lock_setpoint(700, 41708) == 10427 &&
	      lock_setpoint(41000, 41708) == 31281 && lock_setpoint(41708 + 20000, 41708) == 20000, "%u", lock_setpoint(41000, 41708));
	CHECK("lock_same_rate", lock_same_rate(41708, 41666) && lock_same_rate(16666, 16683) && !lock_same_rate(41708, 16683) &&
	      !lock_same_rate(41708, 40000) && !lock_same_rate(41708, 0) && !lock_same_rate(0, 0), "");
	CHECK("lock_trim_slew", lock_trim(0, 10000, 500) == 2500 && lock_trim(0, -10000, 500) == -2500 &&
	      lock_trim(0, 100, 500) == 2000 && lock_trim(99000, 100000, 500) == LOCK_MAX_PPB &&
	      lock_trim(-99000, -100000, 500) == -LOCK_MAX_PPB && lock_trim(5000, 0, 500) == 2500 &&
	      lock_trim(0, 10000, 60000) == 10000, "%d", lock_trim(0, 10000, 60000));
	{
		u32 f = 0;
		bool fits = lock_frac(185, 0x14000, 100000, &f);	/* measured on the box: 2430 steps for 100 ppm at 4455 MHz */

		CHECK("lock_frac_100ppm", fits && f == 0x14000 + 2433, "%#x", f);
		fits = lock_frac(185, 0x14000, -100000, &f);
		CHECK("lock_frac_minus", fits && f == 0x14000 - 2433, "%#x", f);
		fits = lock_frac(247, 0x8168, 0, &f);
		CHECK("lock_frac_none", fits && f == 0x8168, "%#x", f);
		fits = lock_frac(225, 0, -10000, &f);
		CHECK("lock_frac_low_end", !fits && f == 0, "%#x", f);
		fits = lock_frac(225, LOCK_FRAC_MAX - 10, 10000, &f);
		CHECK("lock_frac_high_end", !fits && f == LOCK_FRAC_MAX, "%#x", f);
	}
	{
		/* The box as measured: the phase moves by (drift - trim) us a second
		 * per ppm. From any phase found and a source up to 60 ppm either
		 * way, the phase is held: once the first frames have chosen the
		 * place it never passes an end of the period, the trim never moves
		 * more than the slew, and it rests within 3.1 ms of the place. */
		static const int drifts[] = { -60, -10, 0, 7, 60 };
		static const u32 periods[] = { 41708, 16683 };
		int bad = 0, di, pi, start;
		double worst_rest = 0;

		for (pi = 0; pi < 2; pi++)
			for (di = 0; di < 5; di++)
				for (start = 0; start < 20; start++) {
					u32 T = periods[pi], want;
					double phase = T * (start + 0.5) / 20.0;
					s32 trim = 0, was;
					int t;

					want = lock_setpoint((u32)phase, T);
					for (t = 0; t < 2 * 3600; t++) {	/* an hour of half seconds */
						was = trim;
						trim = lock_trim(trim, lock_wrap((s32)phase - (s32)want, T), 500);
						if (abs(trim - was) > 2500 || abs(trim) > LOCK_MAX_PPB)
							bad++;
						phase += (drifts[di] - trim / 1000.0) * 0.5;
						if (phase < 0 || phase >= T)
							bad++;
					}
					if (fabs(phase - want) > worst_rest)
						worst_rest = fabs(phase - want);
				}
		CHECK("lock_holds_every_start", !bad && worst_rest < 3100, "%d bad, rests %.0f us off", bad, worst_rest);
	}
	CHECK("lock_setpoint_early", lock_setpoint_early(4000, 41708) == 4000 && lock_setpoint_early(4000, 16666) == 4000 &&
	      lock_setpoint_early(4000, 8333) == 2083 && lock_setpoint_early(0, 16666) == 0, "%u", lock_setpoint_early(4000, 8333));
	CHECK("lock_err_early", lock_err_early(15000, 4000) == 11000 && lock_err_early(1000, 4000) == -3000, "");
	{
		/* No look-ahead: from any phase found and a source up to 60 ppm
		 * either way, the phase comes down to the early place and never
		 * passes an end of the period on the way or after (no frame left
		 * out or shown twice). How long it takes: the trim is 100 ppm at
		 * the most (LOCK_MAX_PPB, what the sound's clock follows), so the
		 * phase closes on its place at 100 microseconds a second less the
		 * source's own drift against it: the distance over that, and four
		 * minutes for the trim to get there and to settle (it is in
		 * proportion to the error at the end: 50 s a step of 1/e). At 24 Hz,
		 * from the far end of the period: 8 minutes for a source within
		 * 10 ppm, 16 for one 60 ppm fast. (Until 2026-12-27 this asked for
		 * 8 minutes whatever the drift, which the 60 ppm starts from the
		 * far half never met, and the Python side did not run the check.) */
		static const int drifts[] = { -60, -10, 0, 7, 60 };
		static const u32 periods[] = { 41708, 16683 };
		int bad = 0, di, pi, start, slowest = 0;
		double worst_rest = 0;

		for (pi = 0; pi < 2; pi++)
			for (di = 0; di < 5; di++)
				for (start = 0; start < 20; start++) {
					u32 T = periods[pi], want = lock_setpoint_early(LOCK_LEAD_US, T);
					double phase = T * (start + 0.5) / 20.0;
					double limit_s = fabs(phase - want) / (LOCK_MAX_PPB / 1000 - abs(drifts[di])) + 240;
					s32 trim = 0;
					int t, there = -1;

					for (t = 0; t < 2 * 3600; t++) {
						trim = lock_trim(trim, lock_err_early((u32)phase, want), 500);
						phase += (drifts[di] - trim / 1000.0) * 0.5;
						if (phase < 0 || phase >= T)
							bad++;
						if (there < 0 && fabs(phase - want) < 3100)
							there = t;
					}
					if (there < 0 || there > 2 * limit_s)
						bad++;
					if (there > slowest)
						slowest = there;
					if (fabs(phase - want) > worst_rest)
						worst_rest = fabs(phase - want);
				}
		CHECK("lock_early_every_start", !bad && worst_rest < 3100, "%d bad, rests %.0f us off, slowest %d s", bad, worst_rest, slowest / 2);
	}
	/* Source Direct (pass_math.h) */
#define load(name, buf, cap) ({ char pth[512]; const char *dd = getenv("VP_TEST_DATA"); size_t got = 0; FILE *lf; \
	snprintf(pth, sizeof(pth), "%s/%s", dd ? dd : ".", name); lf = fopen(pth, "rb"); \
	if (lf) { got = fread(buf, 1, cap, lf); fclose(lf); } got; })
	{
		static u8 pay[1024], want[1024];
		u32 w[PASS_MD_WORDS], v[4], n, i, bars[4], src[4] = { 0, 0, 280, 280 };
		int crop[4] = { 0, 0, 0, 0 }, win[4] = { 0, 0, 3840, 2160 };
		size_t wn = load("tvled_payload.bin", want, sizeof(want));
		u32 s2;

		/* the words core 3 takes: measured on an AM9's own core 3 (2026-12-27), a 136-byte payload */
		n = pass_md_words(want, 136, w, PASS_MD_WORDS);
		CHECK("pass_words", wn == 136 && n == 35 && w[0] == (want[0] | 136 << 8) &&
		      w[1] == (want[1] | want[2] << 8 | want[3] << 16 | (u32)want[4] << 24) &&
		      w[34] == (want[133] | want[134] << 8 | want[135] << 16), "%u words, %08x %08x %08x", n, w[0], w[1], w[34]);
		{
			u8 back[136];

			back[0] = w[0];
			for (i = 1; i < 136; i++)
				back[i] = w[1 + (i - 1) / 4] >> (8 * ((i - 1) % 4));
			CHECK("pass_words_round_trip", !memcmp(back, want, 136) && (w[0] >> 8) == 136, "differs");
		}
		CHECK("pass_words_limits", pass_md_words(want, 0, w, PASS_MD_WORDS) == 0 &&
		      pass_md_words(want, PASS_MD_BYTES + 1, w, PASS_MD_WORDS) == 0 &&
		      pass_md_words(want, PASS_MD_BYTES, w, PASS_MD_WORDS) == PASS_MD_WORDS &&
		      pass_md_words(want, 136, w, 34) == 0 && pass_md_words(want, 1, w, 1) == 1, "wrong");
		/* the picture's place: untouched, shrunk and shifted, cropped, off the frame */
		CHECK("pass_area_same", pass_area(src, 3840, 2160, crop, win, 3840, 2160, bars) &&
		      bars[0] == 0 && bars[1] == 0 && bars[2] == 280 && bars[3] == 280, "%u %u %u %u", bars[0], bars[1], bars[2], bars[3]);
		win[0] = 192; win[1] = 216; win[2] = 3456; win[3] = 1944;	/* 0.9, lower */
		CHECK("pass_area_shrunk", pass_area(src, 3840, 2160, crop, win, 3840, 2160, bars) &&
		      bars[0] == 192 && bars[1] == 192 && bars[2] == 216 + 252 && bars[3] == 2160 - (216 + 1944 - 252),
		      "%u %u %u %u", bars[0], bars[1], bars[2], bars[3]);
		crop[0] = crop[2] = 280; win[0] = 0; win[1] = 0; win[2] = 3840; win[3] = 1600;	/* the bars cut off, at the top */
		CHECK("pass_area_cropped", pass_area(src, 3840, 2160, crop, win, 3840, 2160, bars) &&
		      bars[0] == 0 && bars[1] == 0 && bars[2] == 0 && bars[3] == 560, "%u %u %u %u", bars[0], bars[1], bars[2], bars[3]);
		win[1] = -200; win[3] = 2560;					/* enlarged past the frame */
		CHECK("pass_area_clipped", pass_area(src, 3840, 2160, crop, win, 3840, 2160, bars) &&
		      bars[2] == 0 && bars[3] == 0, "%u %u", bars[2], bars[3]);
		crop[0] = crop[2] = 1080;
		{
			u32 b[4] = { 0, 0, 280, 280 }, osd[6] = { 58, 43, 1427, 142, 3840, 2160 };
			u32 none[6] = { 0, 0, 0, 0, 3840, 2160 }, mid[6] = { 1134, 908, 1572, 345, 3840, 2160 };
			u32 half[6] = { 29, 21, 713, 71, 1920, 1080 };

			CHECK("pass_area_osd_in_bar", pass_area_osd(b, osd, 3840, 2160) &&
			      b[0] == 0 && b[1] == 0 && b[2] == 43 && b[3] == 280, "%u %u %u %u", b[0], b[1], b[2], b[3]);
			b[2] = 280;
			CHECK("pass_area_osd_none", !pass_area_osd(b, none, 3840, 2160) && !pass_area_osd(b, mid, 3840, 2160) &&
			      b[2] == 280 && b[3] == 280, "%u %u", b[2], b[3]);
			/* a 1920 layer on a 2160 line output: twice the size */
			CHECK("pass_area_osd_scaled", pass_area_osd(b, half, 3840, 2160) && b[2] == 42, "%u", b[2]);
			/* a 3840 wide layer centred on a 4096 wide output, pillarboxed picture */
			b[0] = 500; b[1] = 500; b[2] = 0; b[3] = 0;
			CHECK("pass_area_osd_wide", pass_area_osd(b, osd, 4096, 2160) && b[0] == 128 + 58 && b[1] == 500,
			      "%u %u", b[0], b[1]);
		}
		CHECK("pass_area_nothing", !pass_area(src, 3840, 2160, crop, win, 3840, 2160, bars) &&
		      !pass_area(src, 0, 2160, crop, win, 3840, 2160, bars), "taken");
		/* level 5 written over, the rest untouched */
		memcpy(pay, want, 136);
		bars[0] = 192; bars[1] = 193; bars[2] = 468; bars[3] = 469;
		s2 = pass_set_l5(pay, 136, sizeof(pay), bars);
		n = dvm_level(pay, 136, 5, v, 4);
		for (i = 0, wn = 0; i < 136; i++)
			wn += pay[i] != want[i];
		CHECK("pass_l5_rewritten", s2 == 136 && n == 4 && v[0] == 192 && v[1] == 193 && v[2] == 468 && v[3] == 469 &&
		      wn <= 8 && dvm_whole(pay, 136) && dvm_level(pay, 136, 1, v, 3) == 3 && v[1] == 3317,
		      "size %u, %u values, %zu bytes changed", s2, n, wn);
		/* none in the payload: added last when there is a bar, left alone when there is none */
		{
			static u8 cm40[1024], was[1024];
			size_t cn = load("tvled_payload_cm40.bin", cm40, sizeof(cm40));
			u32 zero[4] = { 0, 0, 0, 0 }, had = dvm_level(cm40, cn, 5, v, 4);

			memcpy(was, cm40, cn);
			if (had) {
				CHECK("pass_l5_second_payload", pass_set_l5(cm40, cn, sizeof(cm40), bars) == cn &&
				      dvm_level(cm40, cn, 5, v, 4) == 4 && v[3] == 469 && dvm_whole(cm40, cn), "wrong");
			} else {
				CHECK("pass_l5_none_needed", pass_set_l5(cm40, cn, sizeof(cm40), zero) == cn && !memcmp(was, cm40, cn), "changed");
				s2 = pass_set_l5(cm40, cn, sizeof(cm40), bars);
				CHECK("pass_l5_added", s2 == cn + PASS_L5_BLOCK && dvm_whole(cm40, s2) && cm40[70] == was[70] + 1 &&
				      dvm_level(cm40, s2, 5, v, 4) == 4 && v[0] == 192 && v[3] == 469 && !memcmp(was, cm40, 70), "size %u", s2);
				CHECK("pass_l5_no_room", pass_set_l5(was, cn, cn + PASS_L5_BLOCK - 1, bars) == 0, "taken");
			}
		}
		memcpy(pay, want, 136);
		CHECK("pass_l5_not_a_payload", pass_set_l5(pay, 135, sizeof(pay), bars) == 0 && pass_set_l5(pay, 60, sizeof(pay), bars) == 0 &&
		      !memcmp(pay, want, 136), "taken or changed");
	}
	{
		/* an HDR10+ packet: the bytes the transmitter makes of its fields are the source's */
		u8 raw[HP_RAW], out[24], sum = 0;
		struct pass_hp f;
		int i;

		memset(raw, 0, sizeof(raw));
		raw[0] = 0x81; raw[1] = 0x01; raw[2] = 27;
		raw[5] = 0x8b; raw[6] = 0x84; raw[7] = 0x90;
		raw[8] = 1 << 6 | 13 << 1;		/* version 1, a 416-nit display */
		raw[9] = 7;
		for (i = 0; i < 9; i++)
			raw[10 + i] = 3 + 11 * i;
		raw[19] = 9 << 4 | 0xa;			/* 9 anchors, knee x 0x2b5 */
		raw[20] = 0x35 << 2 | 2;		/* knee y 0x2c7 */
		raw[21] = 0xc7;
		for (i = 0; i < 9; i++)
			raw[22 + i] = 20 + 25 * i;
		raw[31] = 0x80 | 0x40;
		for (i = 0; i < HP_RAW; i++)
			if (i != 3 && i != 4)
				sum += raw[i];
		raw[4] = -sum;				/* the checksum (hp_math.h, hp_sum_ok) */
		CHECK("pass_hp_fields", pass_hp_fields(raw, &f) && f.version == 1 && f.target == 13 && f.avg == 7 && f.dist[8] == 91 &&
		      f.anchors == 9 && f.knee_x == 0x2b5 && f.knee_y == 0x2c7 && f.anchor[8] == 220 && f.overlay == 1 && f.no_delay == 1,
		      "knee %x %x", f.knee_x, f.knee_y);
		pass_hp_bytes(&f, out);
		CHECK("pass_hp_same_bytes", !memcmp(out, raw + HP_BODY, 24), "differ");
		raw[9] ^= 1;				/* its checksum no longer adds up */
		CHECK("pass_hp_bad_sum", !pass_hp_fields(raw, &f), "taken");
	}
	{	/* a low latency Dolby Vision packet: the bytes the transmitter makes are the source's */
		u8 raw[32] = { 0x81, 0x01, 0x1b, 0x55, 0x46, 0xd0, 0x00, 0x03 | 2 << 5, 0x8a, 0x37, 1, 2, 3 }, out[10];
		struct pass_ll f;
		bool ok = pass_ll_fields(raw, 32, &f);

		pass_ll_bytes(&f, out);
		CHECK("pass_ll_same_bytes", ok && f.signal == 1 && f.dm_version == 2 && f.backlight && f.tmax_hi == 10 && !f.l11 &&
		      !memcmp(out, raw + 7, 6) && !out[6] && !out[9], "%d %u %u", ok, f.signal, f.tmax_hi);
		raw[8] |= 0x20;
		raw[13] = 0x21; raw[14] = 0x43; raw[15] = 5; raw[16] = 6;
		ok = pass_ll_fields(raw, 32, &f);
		pass_ll_bytes(&f, out);
		CHECK("pass_ll_l11", ok && f.l11 && f.content == 1 && f.sub == 2 && f.white == 3 && f.crf == 4 &&
		      !memcmp(out, raw + 7, 10), "%d %u", ok, f.l11);
		raw[7] &= ~1;
		CHECK("pass_ll_standard_not", !pass_ll_fields(raw, 32, &f), "taken");
		raw[7] |= 1;
		raw[5] = 0x0c;
		CHECK("pass_ll_other_oui", !pass_ll_fields(raw, 32, &f) && !pass_ll_fields(NULL, 0, &f) &&
		      (raw[5] = 0xd0, !pass_ll_fields(raw, 8, &f)), "taken");
	}
	return fails != 0;
}
