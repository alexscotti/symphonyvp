/* SPDX-License-Identifier: GPL-2.0-or-later */
/* logic.h - vpin's pure decisions, with no system calls: included by vpin.c
 * and compiled on the host by tests/test_vpin_logic.py. */
#ifndef VPIN_LOGIC_H
#define VPIN_LOGIC_H
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* A rate in 1/100 Hz to the output's class: 24/25/30/50/60 and whether it is
 * the /1.001 one (23.976, 29.97, 59.94), split at the midpoints. The one
 * split match_output, display_has_fp and the rate watch share. The 60 Hz
 * split was 5999 until 2026-12-08: a 60.00 source (a Raspberry Pi at
 * 148.47 MHz) reads 5998 and 5999 alike, and went out as 59.94. */
static inline int rate_class(int rate_x100, int *fractional)
{
	int f = 0, rate;

	if (rate_x100 < 2450) { rate = 24; f = rate_x100 < 2399; }
	else if (rate_x100 < 2750) rate = 25;
	else if (rate_x100 < 4000) { rate = 30; f = rate_x100 < 2999; }
	else if (rate_x100 < 5500) rate = 50;
	else { rate = 60; f = rate_x100 < 5997; }
	if (fractional)
		*fractional = f;
	return rate;
}

/* The middle of three readings: the receiver's rate reads now and then a
 * single one 0.1-0.2 Hz low (measured: 13 of 300, never two in a row). */
static inline int median3(int a, int b, int c)
{
	if (a > b) { int t = a; a = b; b = t; }
	if (b > c) { int t = b; b = c; c = t; }
	return a > b ? a : b;
}

/* The same class: the rate and its /1.001 alike (a change of either is a new
 * output mode). */
static inline int same_rate_class(int a_x100, int b_x100)
{
	int fa, fb;
	return rate_class(a_x100, &fa) == rate_class(b_x100, &fb) && fa == fb;
}

/* Frame packing out: from the plain mode's vdisplay and vtotal, an eye's
 * height and the gap between the eyes (the HDMI frame packing layout,
 * 2 * v_active + v_blank: 1080/45, 720/30, 576/49, 480/45). */
static inline void fp_layout(int vdisplay, int vtotal, int *eye, int *gap)
{
	*eye = vdisplay;
	*gap = vtotal - vdisplay;
}

/* The transmitter's attr for colour depth `depth` (0: the driver's own) and
 * colour format (`yuv422`: 4:2:2 asked for) on the mode `name`. 4:2:2 asked
 * for: 4:2:2, which HDMI always carries at 12 bits, whatever the depth.
 * Else 4:4:4 at the depth; at 2160p50/60, where 4:4:4 above 8 bits does not
 * fit HDMI 2.0, 4:2:2 for 10 and 12. The driver's own choice is "\n": sysfs
 * passes no write of length 0 to the driver, and kernel patch 0011's store
 * strips the newline to an empty value. Returns 1 when something was asked
 * for. */
static inline int tx_attr_string(int depth, int yuv422, const char *name, char *out, size_t len)
{
	int fast4k = !strncmp(name, "2160p", 5) && atoi(name + 5) >= 50;

	if (yuv422)
		snprintf(out, len, "422,12bit");
	else if (depth == 8)
		snprintf(out, len, "444,8bit");
	else if (depth == 10 || depth == 12)
		snprintf(out, len, fast4k ? "422,12bit" : "444,%dbit", depth);
	else {
		snprintf(out, len, "\n");
		return 0;
	}
	return 1;
}

/* Clear a rectangle of a w x h ARGB8888 buffer, clipped to the buffer. */
static inline void osd_clear(uint8_t *map, size_t pitch, int w, int h, int x, int y, int rw, int rh)
{
	if (!map || rw <= 0 || rh <= 0 || x >= w || y >= h)
		return;
	if (x < 0) { rw += x; x = 0; }
	if (y < 0) { rh += y; y = 0; }
	if (x + rw > w)
		rw = w - x;
	if (y + rh > h)
		rh = h - y;
	for (int r = y; r < y + rh; r++)
		memset(map + (size_t)r * pitch + (size_t)x * 4, 0, (size_t)rw * 4);
}

/* While capturing: the input's rate class and lines, read once a second.
 * The receiver's own status need not change when a source moves between
 * 23.976 and 24 (it tolerates 0.4 Hz, and its fps is whole Hz): three
 * readings in a row of another class or height restart the capture. */
struct rate_watch {
	int rate_x100, lines;	/* what capture started with */
	int differ;		/* readings in a row that differ */
};

static inline void rate_watch_start(struct rate_watch *w, int rate_x100, int lines)
{
	w->rate_x100 = rate_x100;
	w->lines = lines;
	w->differ = 0;
}

/* 1: restart the capture */
static inline int rate_watch_step(struct rate_watch *w, int rate_x100, int lines)
{
	if (rate_x100 <= 0 || lines <= 0 || w->rate_x100 <= 0 || w->lines <= 0)
		return 0;			/* nothing read, now or at the start */
	if (same_rate_class(rate_x100, w->rate_x100) && lines == w->lines) {
		w->differ = 0;
		return 0;
	}
	return ++w->differ >= 3;
}
/* The output height for an input of `vactive` lines: the receiver counts an
 * interlaced input's FIELD (1080i: Interlace 1, Vactive 540, measured
 * 2026-12-08 from an Oppo at 1080i 59.94, which went out as 480p60), so its
 * frame is twice that. */
static inline int out_height(int vactive, int interlaced)
{
	return interlaced ? vactive * 2 : vactive;
}

/* Is this input captured through the 12-bit tunnel (vpin.c TUNNEL_422)? A
 * progressive 2D YCbCr 4:2:2 one: HDMI carries it at 12 bits and the
 * capture stores 10 otherwise. Not frame packing (`eye`: its eye height) or
 * an interlaced input. Nor a picture above 1920x1080 whose width is not a
 * multiple of 6 (4096 wide): of those vdin keeps a small copy, which the
 * look-ahead measures, and the tunnel's Cb and Cr (alternate pixels of one
 * channel) stay apart in it only at a third of the width (kernel patch
 * 0013); at the quarter vdin falls back to they are averaged into one. */
static inline int tunnel_422(int yuv422, int eye, int interlaced, int width, int height)
{
	if (width > 1920 && height > 1080 && width % 6)
		return 0;
	return yuv422 && !eye && !interlaced;
}

/* 3D arriving as 4:2:2: the receiver leaves a frame packed 4:2:2 stream's
 * chroma unsplit (every colour on one green-magenta axis; measured
 * 2026-12-08, 2D 4:2:2 and 3D 4:4:4 are right), so while one is captured
 * vpin flags it and vpapi withdraws 4:2:2 from the EDID: the source sends
 * 4:4:4. The flag goes once a 2D input has been captured for FP422_CLEAR_S
 * (not at once: the re-announce itself restarts the capture). */
#define FP422_CLEAR_S 5.0

struct fp422 {
	int flagged;
	double flat_since;	/* a 2D input captured since (0: not now) */
};

/* +1: set the flag now; -1: clear it now; 0: leave it */
static inline int fp422_step(struct fp422 *f, int started, int frame_packed, int yuv422, double t)
{
	if (started && frame_packed) {
		f->flat_since = 0;
		if (yuv422 && !f->flagged) {
			f->flagged = 1;
			return 1;
		}
		return 0;
	}
	if (!started || !f->flagged) {
		f->flat_since = 0;
		return 0;
	}
	if (f->flat_since == 0)
		f->flat_since = t;
	if (t - f->flat_since >= FP422_CLEAR_S) {
		f->flagged = 0;
		f->flat_since = 0;
		return -1;
	}
	return 0;
}

/* The relock watchdog: a source driving the link (TMDS clock above
 * RELOCK_CLOCK_HZ) that the receiver will not lock while capture is off is
 * re-announced after relock_s, then every relock_s, every 60 s after 3 tries
 * in a row. Measured 2026-12-08: a source in standby reads a clock of 0 (now
 * and then a few tens of kHz of noise) while the status flips between
 * unstable and no signal, so the status alone cannot tell a sleeping source
 * from a stuck receiver; a locked-out receiver reports no signal after ~6 s
 * of unstable (rx_nosig_monitor), so no signal WITH a clock counts too. */
#define RELOCK_CLOCK_HZ 20000000		/* the slowest HDMI link is 25 MHz */

struct relock {
	double since, last;	/* stuck since; the last re-announce (0: none) */
	int tries;		/* re-announces in a row */
};

/* 1: re-announce the input now */
static inline int relock_step(struct relock *r, int started, int stable, int clock_hz, double t, int relock_s)
{
	int active = clock_hz > RELOCK_CLOCK_HZ;

	if (started || !active) {
		r->since = 0;
		r->tries = 0;		/* a new source, or a lock: start counting again */
		return 0;
	}
	if (stable || relock_s <= 0) {
		r->since = 0;
		return 0;
	}
	if (r->since == 0)
		r->since = t;
	if (t - r->since >= relock_s && t - r->last >= (r->tries >= 3 ? 60 : relock_s)) {
		r->tries++;
		r->last = t;
		return 1;
	}
	return 0;
}
#endif
