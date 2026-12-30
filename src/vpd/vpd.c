// SPDX-License-Identifier: GPL-2.0-or-later
/*
 * vpd - the SymphonyVP curve daemon (phase 3 core: measure, smooth, curve).
 *
 * Per frame, from tonemap.ko (/dev/symphonyvp_tm, tonemap_uapi.h):
 *   1. Measure, like libplacebo's peak detection: the peak is a percentile of
 *      the frame's 128-bin max(R,G,B) histogram over all pixels (bins are
 *      PQ-uniform: bin i covers PQ [i/128, (i+1)/128)), interpolated inside
 *      its bin, never below PQ 0.5 (~92 nits, where libplacebo's
 *      histogram starts); the average is the mean PQ of the pixels above the black
 *      cutoff (1% PQ: bin 0), so letterbox bars do not count.
 *   2. Smooth, as libplacebo does: an IIR low-pass with coefficient
 *      1 - exp(-1 / --smoothing frames) on the peak and the average; then a
 *      scene change, the frame average differing from the smoothed one by
 *      `--scene-low` to `--scene-high` % PQ (weighted by the share of
 *      non-black picture), blends toward the frame (smoothstep), fully at
 *      the high threshold.
 *   3. Curve: libplacebo's tone mapping function (`--curve`, default spline)
 *      from [0, smoothed peak] to [display black, display peak], sampled at
 *      the 149 points of the HDR2 block's gain LUT and written back.
 * Output full scale (SDR white) is the display peak. The gain LUT tops out at
 * 64x on a 10000-nit scale, so white cannot sit below ~157 nits with the
 * kernel's SDR output curve; for a dimmer display vpd writes its own output
 * curve into aml_media's oe_y_lut_sdr with white at 1/out_scale of its input
 * (out_scale = 157 / display peak) and computes its gains for it, down to
 * 20 nits. It makes the kernel load a new curve at the next frame (aml_media
 * vp_oe_seq, kernel patch 0004) and puts the kernel's own back when it exits.
 * If vpd stops, tonemap.ko returns to its fixed curve after 2 s.
 *
 * Settings come from the command line and, with --config FILE, from that
 * file (key=value lines, the same names without "--", e.g. display_peak=200),
 * re-read whenever it changes: vpapi writes it from the active profile.
 * Every 6 frames vpd writes its live state to --status FILE (JSON, atomic):
 * the measurements, the histogram and the curve, for the API and web UI.
 *
 *   vpd [--config file] [--status file] [--display-peak nits] [--display-black nits]
 *       [--curve name] [--brightness ev] [--contrast c] [--knee k] [--percentile p]
 *       [--smoothing frames] [--scene-low pq%] [--scene-high pq%] [--fixed-peak nits]
 *       [--log-s seconds] [--gain-min gain] [--knee-default k] [--knee-min k] [--knee-max k]
 *       [--slope-tuning s] [--dark-boost share]
 *   vpd --dump-curve peak_nits,avg_nits [settings]   (the curve, for tests)
 *
 * --knee-default, --knee-min, --knee-max, --slope-tuning: libplacebo's
 * constants of the same names (0.4, 0.1, 0.8, 1.5).
 * --dark-boost: Dark Scene Boost. A scene whose own peak is below the
 * display's is exposed up by this share of the stops between them (at most
 * 2 counted), so it stays below the display's peak and keeps its shape.
 *
 * --knee-offset (BT.2390), --linear-knee (Mobius), --slope-offset (spline):
 * libplacebo's constants; --contrast is the spline's and Reinhard's.
 * --shadow-lift: stops added below 1 nit of input, tapering to none at 5.
 * --index-luma 1: the gain is indexed by luminance (tonemap.ko index_mode
 * 1): the peak and average come from the captured frames' luminance
 * histogram, the peak moved toward max(R,G,B)'s by --peak-mix (0-1).
 * --peak-limit 1 / 2: the measured peak is at most MaxCLL / the mastering peak.
 * --dv-peak 1 (the default): a standard Dolby Vision picture's own figure for
 * its shot (the frame record's dv_max) is the peak, steady through the shot and
 * changed at once with it; 0: the measured peak, as for every other input.
 * --hp-peak 1: an HDR10+ input's own figure for its scene (the frame record's
 * hp.peak) is the peak in the same way (the default); 0: the measured peak.
 * Its figures are first put on the frames they belong to (hpr), which takes
 * the look-ahead: without it, or with one shorter than their delay, they are
 * not used.
 * --hp-curve 1 (the default): an HDR10+ scene that sends its own curve (a knee
 * and Bezier anchors for a display of a named peak) is mapped with it, through
 * libplacebo's ST 2094-40, adapted to this display, whatever --curve names;
 * 0, or a scene without one: the settings' curve, as for HDR10.
 * --hp-curve 2: as 1, and an HDR10+ scene without a curve of its own is
 * mapped with a curve of the same form (a knee and a Bezier roll-off, as
 * libplacebo's ST 2094-40 makes one from the scene's peak and average) in
 * place of --curve too, so the film has one family of curve throughout.
 * --dv-trim 1: such a picture's trims (its metadata's level 2) are applied:
 * slope, offset and power to the curve's output, saturation gain to the
 * picture's saturation (frame_trim); 0 (the default): not.
 * --dv-curve 1 (the default): a standard Dolby Vision picture is mapped with
 * Dolby's own curve for its shot (dv_curve: from the shot's level 1
 * figures, CM v2.9), whatever --curve names; 0:
 * the settings' curve. Dynamic mode only.
 * --la-cut: the look-ahead starts a new scene from this much of a
 * scene-change blend (1: full cuts only).
 * --lldv-target: the input is Dolby Vision low latency, mapped by the player
 * to this peak (vpapi sets it from the EDID it advertises while the input is
 * LLDV): the measured peak is never taken above it.
 * --light-min: the lowest share of light the projector reaches; the output
 * curve is scaled for it rather than for 20 nits of white.
 *
 * --gamut bt2020 / p3 / bt709 and --gamut-map (a libplacebo gamut mapping
 * function): the tone mapped BT.2020 picture mapped into the display's
 * gamut through the output's 3D LUT (see build_lut3d).
 *   vpd --dump-lut3d 1 [settings]   (the table, for tests)
 *
 * --gain-min: the lowest gain written, 1 by default (64 is 1.0: no
 * attenuation, where the kernel's own curve stops). With the output curve
 * scaled (a display below 157 nits, or light modulation: white at
 * 1/out_scale of its input) a gain of 64 would put every input above
 * 10000 / out_scale nits at white; lower gains let the curve reach them.
 * For comparing: --gain-min 64 is the engine before 2026-12-07.
 *
 * Display gamma (--gamma / config "gamma"): the output curve is 2.2 (the
 * kernel's own table at 157 nits and up), 2.4 or BT.1886 (from display_peak
 * and display_black), all on the kernel's axis and scaled the same way; or
 * "pq", for an output labelled HDR10: SMPTE ST 2084 of the tone mapped
 * light, to the display's peak.
 */
#include <errno.h>
#include <pthread.h>
#include <fcntl.h>
#include <math.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>
#include <sys/stat.h>

#include <libplacebo/colorspace.h>
#include <libplacebo/gamut_mapping.h>
#include <libplacebo/tone_mapping.h>

#include "../tonemap/tonemap_uapi.h"
#include "dvcurve_table.h"

/* The kernel's SDR output curves (common_drivers 4dbe1c27, set_hdr2_v0.c). */
#define OE_POINTS 149
#define OE_PARAM "/sys/module/aml_media/parameters/oe_y_lut_sdr"
static const int oe_normal[OE_POINTS] = {
	0, 0, 0, 1, 1, 2, 2, 4, 5, 6, 6, 7,
	7, 8, 9, 9, 10, 11, 12, 13, 14, 15, 16, 18,
	19, 21, 23, 24, 26, 29, 31, 34, 36, 40, 43, 46,
	49, 55, 59, 64, 68, 75, 81, 87, 93, 98, 103, 107,
	112, 116, 120, 124, 128, 135, 141, 147, 153, 159, 165, 170,
	175, 185, 194, 202, 210, 218, 226, 233, 240, 253, 266, 277,
	289, 299, 309, 319, 329, 347, 364, 380, 396, 410, 424, 438,
	451, 476, 499, 521, 542, 562, 582, 600, 618, 652, 684, 714,
	743, 771, 797, 823, 847, 894, 938, 979, 1019, 1056, 1093, 1127,
	1161, 1225, 1285, 1342, 1396, 1448, 1497, 1545, 1591, 1679, 1761, 1839,
	1913, 1984, 2052, 2118, 2181, 2301, 2414, 2520, 2622, 2719, 2812, 2902,
	2989, 3072, 3153, 3231, 3308, 3382, 3454, 3525, 3593, 3661, 3727, 3791,
	3854, 3916, 3977, 4037, 4095,
};
/* The curve for gains that are not vpd's (kernel patch 0027): an HLG input's
 * fixed ones and the chip's own HDR10 curve (Bypass). */
#define OE_PLAIN "/sys/module/aml_media/parameters/vp_oe_plain"
static int write_oe(const char *path, const int *t)
{
	char buf[OE_POINTS * 6];
	int n = 0;
	FILE *f = fopen(path, "w");

	if (!f)
		return -1;
	for (int i = 0; i < OE_POINTS; i++)
		n += snprintf(buf + n, sizeof(buf) - n, "%s%d", i ? "," : "", t[i]);
	int ok = fputs(buf, f) >= 0;
	return fclose(f) == 0 && ok ? 0 : -1;
}

/* The SDR output curve for a display gamma: "2.2" or "2.4" (a pure power
 * between the display's black and white: L = black + (white - black) V^g;
 * with no black and no scale, 2.2 is the kernel's own table, exactly) or
 * "bt1886" (ITU-R BT.1886 for this display's white and black). The tone
 * curve's output is light from display black up, so each curve takes the
 * black off: the display adds its own. Input: linear light on the gain LUT's
 * axis, display white at 1/out_scale (see output_scale()); output 0-4095.
 * The kernel copies the curve into the HDR block only when its HDR mode is set
 * up again; bumping aml_media vp_oe_seq (kernel patch 0004) makes that the
 * next frame. */
#define OE_SEQ "/sys/module/aml_media/parameters/vp_oe_seq"

extern double x_nits[];
static double nits_to_pq(double n);

/* The gain LUT reaches at most 64x on a 10000-nit scale, so the output can
 * be at most input x 64 x out_scale x display peak / 10000: with out_scale 1
 * a display below ~157 nits never reaches white, and no display shows a
 * shadow brighter than display peak / 156 times its input. So the output
 * curve takes white at 1/out_scale of its input, for `lift` times the input
 * in the shadows (1: as mastered; Brightness and Dark Scene Boost ask for
 * more). Gains below 64 bring the highlights down to it. White is put on a
 * point of the output curve (the first one at or below 1/out_scale), so the
 * curve's corner at white is exact, not cut by the interpolation between
 * two points. Any display peak down to 20. */
static double output_scale(double display_peak, double lift)
{
	double os = fmax(1, lift) * 156.25 / display_peak;

	if (os <= 1)
		return 1;
	for (int i = OE_POINTS - 1; i > 0; i--)
		if (x_nits[i] / 10000 <= 1 / os)
			return 10000 / x_nits[i];
	return os;
}

static void build_oe(int *t, const char *gamma, double out_scale, double white, double black)
{
	double g = 2.4;

	black = fmin(fmax(black, 0), white / 2);
	if (!strcmp(gamma, "2.2") && out_scale == 1 && black == 0) {
		memcpy(t, oe_normal, sizeof(int) * OE_POINTS);	/* the kernel's own, exactly */
		return;
	}
	if (!strcmp(gamma, "pq")) {
		/* HDR10 out: the signal is SMPTE ST 2084 of the light above the
		 * display's black, to the display's peak (the display is told that
		 * peak: the kernel's vp_hdr10_out, from vpapi) */
		for (int i = 0; i < OE_POINTS; i++) {
			double f = fmin(1, x_nits[i] / 10000 * out_scale);
			double l = fmax(0, f * white - black) * white / (white - black);
			t[i] = (int)lround(4095 * fmin(1, nits_to_pq(l)));
		}
		return;
	}
	if (!strcmp(gamma, "2.2"))
		g = 2.2;
	/* BT.1886: L = a * max(V + b, 0)^2.4, so V = (L / a)^(1/2.4) - b */
	double rw = pow(white, 1 / g), rb = pow(black, 1 / g);
	double a = pow(rw - rb, g), b = rb / (rw - rb);
	for (int i = 0; i < OE_POINTS; i++) {
		double f = fmin(1, x_nits[i] / 10000 * out_scale);	/* share of white */
		double v;

		if (!strcmp(gamma, "bt1886"))
			v = pow(f * white / a, 1 / g) - b;
		else
			v = pow(fmax(0, (f * white - black) / (white - black)), 1 / g);
		t[i] = (int)lround(4095 * fmin(1, fmax(0, v)));
	}
}

/* Write the curve the old way: into oe_y_lut_sdr, loaded by the kernel's next
 * HDR mode set (vp_oe_seq). That lands frames after the gains made for it
 * (measured 2026-12-21: two frames at the wrong brightness), so it is used
 * only where no picture is being tone mapped: at start and at exit, and when
 * tonemap.ko cannot take the curve itself. */
static void oe_reload(void)
{
	FILE *f = fopen(OE_SEQ, "r+");
	if (f) {
		unsigned int seq = 0;

		if (fscanf(f, "%u", &seq) != 1)
			seq = 0;
		rewind(f);
		fprintf(f, "%u\n", seq + 1);
		fclose(f);
	}
}

static int oe_legacy(const int *t)
{
	if (write_oe(OE_PARAM, t) < 0)
		return -1;
	oe_reload();
	return 0;
}

/* The plain curve (OE_PLAIN) for this display: the same gamma with white at
 * the top of the axis. It changes with the display's settings only, never
 * with the output scale. 1: written, to be loaded by a mode set (oe_reload;
 * the gains on the screen keep their own curve through it). */
static int oe_plain(const char *gamma, double white, double black)
{
	static int have, last[OE_POINTS];
	int t[OE_POINTS];

	build_oe(t, gamma, 1, white, black);
	if ((have && !memcmp(t, last, sizeof(t))) || access(OE_PLAIN, W_OK) != 0)
		return 0;
	if (write_oe(OE_PLAIN, t) < 0)
		return 0;
	memcpy(last, t, sizeof(t));
	have = 1;
	return 1;
}

/* The output curve vpd wants, and whether it is still to be sent. A new one
 * goes to tonemap.ko with the first curve made after it (oe_send), tagged
 * with that curve's frame: the kernel (patch 0025) loads both in the same
 * vsync, so no frame is shown with gains for one output scale through the
 * curve for another. */
static int oe_want[OE_POINTS];
static int oe_have;		/* oe_want holds a curve */
static int oe_queued;		/* ... not yet sent */
static double oe_queued_at;	/* CLOCK_MONOTONIC */
static int oe_module = 1;	/* tonemap.ko takes struct vp_tm_oe (0 once it refused one) */
#define OE_SEND_LATE_S 0.5	/* no curve made in this long: sent the old way */

static double mono_now(void)
{
	struct timespec t;
	clock_gettime(CLOCK_MONOTONIC, &t);
	return t.tv_sec + t.tv_nsec / 1e9;
}

/* At once, the old way (start, exit). */
static int set_oe_now(const char *gamma, double out_scale, double white, double black)
{
	oe_plain(gamma, white, black);		/* loaded with it */
	build_oe(oe_want, gamma, out_scale, white, black);
	oe_have = 1;
	oe_queued = 0;
	return oe_legacy(oe_want);
}

/* With the gains made for it: from the next curve written (oe_send). */
static int set_oe(const char *gamma, double out_scale, double white, double black)
{
	int t[OE_POINTS];

	if (oe_plain(gamma, white, black))
		oe_reload();
	build_oe(t, gamma, out_scale, white, black);
	if (oe_have && !memcmp(t, oe_want, sizeof(t)))
		return 0;
	memcpy(oe_want, t, sizeof(t));
	oe_have = 1;
	if (!oe_queued)
		oe_queued_at = mono_now();
	oe_queued = 1;
	return 0;
}

/* Before a curve is written: the output curve, if a new one is waiting, for
 * the same frame (seq; 0: the next untagged curve). */
static void oe_send(int fd, uint32_t seq)
{
	struct vp_tm_oe m = { .version = VP_TM_VERSION, .flags = seq ? VP_TM_OE_SEQ : 0, .seq = seq };

	if (!oe_queued)
		return;
	oe_queued = 0;
	for (int i = 0; i < OE_POINTS; i++)
		m.lut[i] = oe_want[i];
	if (oe_module && write(fd, &m, sizeof(m)) == sizeof(m))
		return;
	if (oe_module)
		printf("vpd: tonemap.ko does not take the output curve (%s): loaded the old way\n", strerror(errno));
	oe_module = 0;
	if (oe_legacy(oe_want) < 0)
		printf("vpd: cannot set the output curve: %s\n", strerror(errno));
}

/* No curve has been made since a new output curve was asked for (nothing
 * tone mapped): the old way, and the module told too, so a curve it holds
 * for a frame not yet shown is this one. */
static void oe_late(int fd)
{
	if (!oe_queued || mono_now() - oe_queued_at < OE_SEND_LATE_S)
		return;
	oe_send(fd, 0);
	if (oe_module && oe_legacy(oe_want) < 0)
		printf("vpd: cannot set the output curve: %s\n", strerror(errno));
}

static volatile sig_atomic_t stop_requested;
static void on_signal(int sig) { (void)sig; stop_requested = 1; }

/* SMPTE ST 2084 */
static const double M1 = 2610.0 / 16384, M2 = 2523.0 / 4096 * 128;
static const double C1 = 3424.0 / 4096, C2 = 2413.0 / 4096 * 32, C3 = 2392.0 / 4096 * 32;

static double pq_to_nits(double e)
{
	if (e <= 0)
		return 0;
	double p = pow(e, 1 / M2);
	double n = p - C1 > 0 ? p - C1 : 0;
	return 10000 * pow(n / (C2 - C3 * p), 1 / M1);
}

static double nits_to_pq(double n)
{
	double y = pow(fmax(n, 0) / 10000, M1);
	return pow((C1 + C2 * y) / (1 + C3 * y), M2);
}

/* The gain LUT's input points, as the kernel spaces them (gen_oe_x_val),
 * in nits: 10000 nits = 2^32. */
double x_nits[VP_TM_POINTS];

static void make_x_axis(void)
{
	double x[VP_TM_POINTS];
	int n = 0, i, j;

	x[n++] = 0;
	for (i = 1; i < 8; i++)
		x[n++] = (double)(1u << (i + 3));
	for (j = 11; j < 20; j++)
		for (i = 0; i < 4; i++)
			x[n++] = (double)(1u << (j - 2)) * i + (double)(1u << j);
	for (j = 20; j < 31; j++)
		for (i = 0; i < 8; i++)
			x[n++] = (double)(1u << (j - 3)) * i + (double)(1u << j);
	for (i = 0; i < 16; i++)
		x[n++] = (double)(1u << 27) * i + 2147483648.0;
	x[VP_TM_POINTS - 1] = 4294967295.0;
	for (i = 0; i < VP_TM_POINTS; i++)
		x_nits[i] = x[i] / 4294967296.0 * 10000;
}

#define LA_MAX 64		/* frames the look-ahead window can hold */

#define HPC_N 13		/* opts.hpc: a film's own curve */
#define LIGHT_WAIT_MAX 20	/* s */
#define LIGHT_PATH_MAX 16
#define LIGHT_CHANGES 6

struct opts {
	double display_peak, display_black, percentile, smoothing, scene_low, scene_high;
	double fixed_peak, log_s, brightness_ev, contrast, knee;
	double lookahead;	/* frames known ahead (0: the reactive engine) */
	double light_percentile;	/* light modulation's level from this percentile (0: none) */
	double light_max_area;	/* ... or from these two: at most this % of the screen compressed */
	double light_strength;	/* and at most this much compression, % of the screen x stops */
	double light_bins;	/* replay: each frame's outputs by bin ("yb"), for the area compressed */
	double light;		/* live light modulation: 1 on (vpapi light_mode) */
	double light_fall;	/* the light falls at most this many stops a second */
	double light_headroom;	/* a frame needs its level times this */
	double light_hold;	/* the light falls only when the need is this share lower */
	double light_wait_s;	/* ... and has been for this long (0: at once) */
	double light_margin;	/* a change goes this share above the need, so the next small rise asks nothing */
	double light_big;	/* between cuts the light rises only for a picture this share brighter than it */
	double light_cuts;	/* 1: the light moves at cuts only, whatever the picture (an iris); 0: as the curve does (light_at_cuts) */
	double light_cut_gap_s;	/* a cut lowers it no sooner than this after the last change */
	double light_cut_dark_s;	/* ... and only when it has been dark this long already: a scene, not a shot */
	double light_deep;	/* 1: a black picture lets the light go as far as it can (a second iris) */
	double light_dark;	/* full light unless a scene needs less than this share (1: any) */
	double light_delay_ms;	/* compensation starts this long after a level's command goes out (below 0: before) */
	double light_lead_ms;	/* a level asked for now moves the light no sooner than this */
	double light_cut_ahead_ms;	/* a move for a cut is asked for this long before the cut is shown */
	double light_ramp_ms;	/* ... and moves to it over this long (the iris travels) */
	double gain_min;	/* the lowest gain written (64 = 1.0; below it attenuates) */
	double knee_default, knee_min, knee_max;	/* libplacebo's knee constants */
	double slope_tuning;	/* libplacebo's slope_tuning (spline) */
	double knee_offset, linear_knee, slope_offset;	/* libplacebo: BT.2390's knee, Mobius / Gamma's, the spline's */
	double shadow_lift;	/* stops added to the darkest part of the picture (below 1 nit, none from 5) */
	double shadow_depth;	/* how much of the curve's lift toward the display's black is left out (0 none, 1 all) */
	double la_cut;		/* look-ahead: a new scene from this much of a scene-change blend (1: full cuts only) */
	double la_open;		/* look-ahead: a peak held fewer frames than this is not risen to (1: every peak) */
	double la_fall;		/* look-ahead: a fall inside a scene takes this many times Smoothing's frames */
	double governor;	/* the most the curve changes on a frame not a cut, % (0: no limit) */
	double meta_detect;	/* 1: scenes detected in the picture too while Dolby Vision or HDR10+ metadata gives them; 0 (default): the metadata's alone */
	double peak_limit;	/* the measured peak is at most: 0 itself, 1 MaxCLL, 2 the mastering peak */
	double dv_peak;		/* a standard Dolby Vision picture: 1 its own shot peak is the peak, 0 the measured one */
	double dv_trim;		/* ... 1: its trims (level 2) are applied to the curve; 0 (default): not */
	double dv_curve;	/* ... 1: it is mapped with Dolby's own curve (dv_curve), in place of `curve` */
	double dv_top;		/* ... 1: that curve reaches white at the picture's own bright level where the
				 * shot's max is below it (Dolby Vision Highlights: From the Picture); 0: at the shot's max */
	double dv_over;		/* the shot's picture's bright level (la_pop), PQ; 0: none. Not a setting: set per
				 * frame, or by hand for --dump-curve */
	double dvc[3];		/* the frame's level 1 min, max, avg (12-bit PQ codes; max 0: none), set
				 * per frame (not a setting; frame_dvc) */
	double hp_peak;		/* an HDR10+ input: 1 its scene's own peak is the peak, 0 the measured one */
	double hp_curve;	/* ... 1: the film's own curve for the scene when it sends one, in place of `curve`;
				 * 2: and a curve of the same form for a scene that sends none */
	double hp_plain;	/* the frame is such a scene (not a setting; set per frame, or by hand for --dump-curve) */
	double hp_room_hand;	/* for --dump-curve: the room an HDR10+ film's other scenes hold (0: none) */
	double hpc[HPC_N];	/* the frame's own curve, set per frame (not a setting; frame_hpc): anchors (0: none),
				 * the display peak it is for (nits), knee x, knee y (0-1), the anchors (0-1) */
	double trim_s, trim_o, trim_p;	/* the frame's trim, set per frame (not settings): slope, offset, power; 1 0 1: none */
	double trim_sat;	/* ... and its saturation (1: none) */
	double trim_mid;	/* a 4.0 film's mid contrast: added to the slope at the curve's middle anchor (0: none) */
	double trim_own;	/* 1: slope, offset and power are for the display's own range (content mapping 4.0) */
	double trim_cw;		/* a chroma weight by hand, for --dump-lut3d (a of lut3d_cw; 0: none) */
	double index_luma;	/* 1: the gain is indexed by luminance (tonemap.ko index_mode 1), statistics from it */
	double peak_mix;	/* with index_luma: the curve's peak, from the luminance peak (0) to max(R,G,B)'s (1) */
	double lldv_target;	/* the input is LLDV, mapped by the player to this peak (nits; 0: not LLDV) */
	double light_min;	/* light modulation: the lowest share of light the projector reaches (0: unknown) */
	double dark_boost;	/* Dark Scene Boost: share of the stops a dark scene sits below the display (0: off) */
	double boost_ev;	/* not a setting: this frame's boost, stops (dark_boost_ev) */
	double ref_peak;	/* not a setting: the display peak the boost is measured against (0: display_peak) */
	char curve[32];
	char gamma[16];		/* display gamma: 2.2, 2.4, bt1886 */
	char gamut[16];		/* the colours are mapped into: bt2020 (no mapping), p3, bt709 */
	char gamut_map[16];	/* how: libplacebo's gamut mapping function */
};

/* One setting by its name (command line without "--", or config file key).
 * 1 = taken, 0 = unknown name, -1 = bad value. */
static int set_opt(struct opts *o, const char *k, const char *v)
{
	char *end;
	double d = strtod(v, &end);
	int num = end != v && *end == 0;

	if (!strcmp(k, "gamma")) {
		if (strcmp(v, "2.2") && strcmp(v, "2.4") && strcmp(v, "bt1886") && strcmp(v, "pq"))
			return -1;
		snprintf(o->gamma, sizeof(o->gamma), "%s", v);
		return 1;
	}
	if (!strcmp(k, "gamut")) {
		if (strcmp(v, "bt2020") && strcmp(v, "p3") && strcmp(v, "bt709"))
			return -1;
		snprintf(o->gamut, sizeof(o->gamut), "%s", v);
		return 1;
	}
	if (!strcmp(k, "gamut_map")) {
		if (!pl_find_gamut_map_function(v))
			return -1;
		snprintf(o->gamut_map, sizeof(o->gamut_map), "%s", v);
		return 1;
	}
	if (!strcmp(k, "curve")) {
		if (!pl_find_tone_map_function(v))
			return -1;
		snprintf(o->curve, sizeof(o->curve), "%s", v);
		return 1;
	}
	struct { const char *name; double *dst; double lo, hi; } t[] = {
		{ "display_peak", &o->display_peak, 20, 10000 },
		{ "display_black", &o->display_black, 0, 10 },
		{ "percentile", &o->percentile, 1, 100 },
		{ "smoothing", &o->smoothing, 1, 1000 },
		{ "scene_low", &o->scene_low, 0, 100 },
		{ "scene_high", &o->scene_high, 0, 100 },
		{ "fixed_peak", &o->fixed_peak, 0, 10000 },
		{ "log_s", &o->log_s, 1, 3600 },
		{ "brightness", &o->brightness_ev, -4, 4 },
		{ "contrast", &o->contrast, 0, 1.5 },
		{ "knee", &o->knee, 0, 1 },
		{ "lookahead", &o->lookahead, 0, LA_MAX - 1 },
		{ "light_percentile", &o->light_percentile, 0, 100 },
		{ "light_max_area", &o->light_max_area, 0, 100 },
		{ "light_strength", &o->light_strength, 0, 100 },
		{ "light_bins", &o->light_bins, 0, 1 },
		{ "light", &o->light, 0, 1 },
		{ "light_fall", &o->light_fall, 0.05, 10 },
		{ "light_headroom", &o->light_headroom, 1, 2 },
		{ "light_hold", &o->light_hold, 0, 0.9 },
		{ "light_wait_s", &o->light_wait_s, 0, LIGHT_WAIT_MAX },
		{ "light_margin", &o->light_margin, 0, 0.5 },
		{ "light_big", &o->light_big, 0, 20 },
		{ "light_cuts", &o->light_cuts, 0, 1 },
		{ "light_cut_gap_s", &o->light_cut_gap_s, 0, 120 },
		{ "light_cut_dark_s", &o->light_cut_dark_s, 0, 60 },
		{ "light_dark", &o->light_dark, 0, 1 },
		{ "light_deep", &o->light_deep, 0, 1 },
		{ "light_delay_ms", &o->light_delay_ms, -1000, 2000 },
		{ "light_lead_ms", &o->light_lead_ms, 0, 2000 },
		{ "light_cut_ahead_ms", &o->light_cut_ahead_ms, 0, 2000 },
		{ "light_ramp_ms", &o->light_ramp_ms, 0, 4000 },
		{ "gain_min", &o->gain_min, VP_TM_GAIN_MIN, VP_TM_GAIN_ONE },
		{ "knee_default", &o->knee_default, 0.05, 0.95 },
		{ "knee_min", &o->knee_min, 0, 0.5 },
		{ "knee_max", &o->knee_max, 0.5, 1 },
		{ "slope_tuning", &o->slope_tuning, 0, 10 },
		{ "dark_boost", &o->dark_boost, 0, 1 },
		{ "knee_offset", &o->knee_offset, 0.5, 2 },
		{ "linear_knee", &o->linear_knee, 0, 1 },
		{ "slope_offset", &o->slope_offset, 0, 1 },
		{ "shadow_lift", &o->shadow_lift, 0, 2 },
		{ "shadow_depth", &o->shadow_depth, 0, 1 },
		{ "la_cut", &o->la_cut, 0.05, 1 },
		{ "la_open", &o->la_open, 1, 5 },
		{ "la_fall", &o->la_fall, 1, 50 },
		{ "governor", &o->governor, 0, 100 },
		{ "meta_detect", &o->meta_detect, 0, 1 },
		{ "peak_limit", &o->peak_limit, 0, 2 },
		{ "dv_peak", &o->dv_peak, 0, 1 },
		{ "dv_trim", &o->dv_trim, 0, 1 },
		{ "hp_peak", &o->hp_peak, 0, 1 },
		{ "hp_curve", &o->hp_curve, 0, 2 },
		{ "hp_plain", &o->hp_plain, 0, 1 },
		{ "hp_room", &o->hp_room_hand, 0, 2 },
		{ "dv_curve", &o->dv_curve, 0, 1 },
		{ "dv_top", &o->dv_top, 0, 1 },
		{ "dv_over", &o->dv_over, 0, 1 },
		/* a shot's level 1 by hand, for --dump-curve (the engine sets its own per frame) */
		{ "dvc_min", &o->dvc[0], 0, 4095 }, { "dvc_max", &o->dvc[1], 0, 4095 },
		{ "dvc_avg", &o->dvc[2], 0, 4095 },
		/* a film's curve by hand, for --dump-curve (the engine sets its own per frame) */
		{ "hpc_n", &o->hpc[0], 0, 9 }, { "hpc_target", &o->hpc[1], 0, 10000 },
		{ "hpc_kx", &o->hpc[2], 0, 1 }, { "hpc_ky", &o->hpc[3], 0, 1 },
		{ "hpc_a1", &o->hpc[4], 0, 1 }, { "hpc_a2", &o->hpc[5], 0, 1 }, { "hpc_a3", &o->hpc[6], 0, 1 },
		{ "hpc_a4", &o->hpc[7], 0, 1 }, { "hpc_a5", &o->hpc[8], 0, 1 }, { "hpc_a6", &o->hpc[9], 0, 1 },
		{ "hpc_a7", &o->hpc[10], 0, 1 }, { "hpc_a8", &o->hpc[11], 0, 1 }, { "hpc_a9", &o->hpc[12], 0, 1 },
		{ "trim_cw", &o->trim_cw, -1, 1 },	/* CW_MAX */
		{ "trim_s", &o->trim_s, 0.25, 2 },	/* a trim by hand, for --dump-curve (the engine sets its own per frame) */
		{ "trim_o", &o->trim_o, -0.5, 0.5 },
		{ "trim_p", &o->trim_p, 0.25, 2 },
		{ "trim_mid", &o->trim_mid, -0.5, 0.5 },
		{ "trim_own", &o->trim_own, 0, 1 },
		{ "index_luma", &o->index_luma, 0, 1 },
		{ "peak_mix", &o->peak_mix, 0, 1 },
		{ "light_min", &o->light_min, 0, 1 },
		{ "lldv_target", &o->lldv_target, 0, 10000 },
	};
	for (size_t i = 0; i < sizeof(t) / sizeof(t[0]); i++) {
		if (strcmp(k, t[i].name))
			continue;
		if (!num || d < t[i].lo || d > t[i].hi)
			return -1;
		*t[i].dst = d;
		return 1;
	}
	return 0;
}

/* key=value lines; '#' comments. Returns the number of bad lines. */
static int read_config(struct opts *o, const char *path)
{
	FILE *f = fopen(path, "r");
	char line[256];
	int bad = 0;

	if (!f)
		return -1;
	while (fgets(line, sizeof(line), f)) {
		char *e = strchr(line, '\n'), *eq;
		if (e)
			*e = 0;
		if (!line[0] || line[0] == '#' || !(eq = strchr(line, '=')))
			continue;
		*eq = 0;
		if (set_opt(o, line, eq + 1) != 1) {
			printf("vpd: %s: ignoring %s=%s\n", path, line, eq + 1);
			bad++;
		}
	}
	fclose(f);
	return bad;
}

/* What tells one write of a file from the next: vpapi replaces it by rename,
 * often twice in one second, so whole-second times are not enough. */
struct fstamp {
	long long sec, nsec, size, ino;
};

static struct fstamp stamp_of(const char *path)
{
	struct stat st;
	struct fstamp z = { 0 };
	if (stat(path, &st))
		return z;
	z.sec = st.st_mtim.tv_sec;
	z.nsec = st.st_mtim.tv_nsec;
	z.size = st.st_size;
	z.ino = st.st_ino;
	return z;
}

static int stamp_same(struct fstamp a, struct fstamp b)
{
	return a.sec == b.sec && a.nsec == b.nsec && a.size == b.size && a.ino == b.ino;
}

#define PEAK_FLOOR_PQ 0.5
#define GAP_NS 1000000000ULL	/* more than this between measured frames: another stream */
#define DARK_BOOST_MAX_EV 2.0
#define LLDV_OVER 1.05		/* an LLDV picture's peak may read this much above its target */
#define LLDV_DISTRUST 1.25	/* ... but not this much: the player did not map to our target */
#define LLDV_DISTRUST_FRAMES 96	/* measurements that far above it before the target is dropped */
#define LLDV_RETRUST_FRAMES 7200	/* ... and in a row within it before it is believed again (5 min at 24p) */

/* Is the LLDV target to be believed? The player maps to the peak in the EDID
 * IT reads, which is ours only if nothing between rewrites it (an HDMI
 * switch or AVR with an EDID of its own: measured 2026-12-07, a
 * Vertex2 showing the player 320 nits while the box advertised 3857). A
 * target below the player's would cut the highlights off, so when the
 * picture keeps reading well above the target it is dropped until the target
 * changes, or until the picture has read within it for LLDV_RETRUST_FRAMES
 * in a row: a dropped target costs the whole play, so one misread stretch
 * (a menu's coloured edges, 2026-12-19) must not, and a player truly mapping
 * elsewhere goes over again soon after (LLDV_DISTRUST_FRAMES of highlights
 * held to the target). A target above the player's does no harm and cannot
 * be seen. */
static struct {
	double target;
	int over, dropped, inside;
} lldv;

static int lldv_trusted(const struct opts *o, double measured_peak_nits, int count)
{
	if (o->lldv_target != lldv.target) {
		lldv.target = o->lldv_target;
		lldv.over = lldv.dropped = lldv.inside = 0;
	}
	if (o->lldv_target <= 0)
		return 0;
	if (!count)
		return !lldv.dropped;
	if (lldv.dropped) {
		if (measured_peak_nits > o->lldv_target * LLDV_DISTRUST)
			lldv.inside = 0;
		else if (++lldv.inside >= LLDV_RETRUST_FRAMES) {
			lldv.dropped = lldv.over = lldv.inside = 0;
			fprintf(stderr, "vpd: the picture has kept within the LLDV target (%.0f nits) for %d frames: "
				"the target is used again\n", o->lldv_target, LLDV_RETRUST_FRAMES);
		}
		return !lldv.dropped;
	}
	/* a leaky count: a picture that stays above the target still reaches
	 * it, scattered bright frames across a film do not add up */
	if (measured_peak_nits <= o->lldv_target * LLDV_DISTRUST) {
		if (lldv.over > 0)
			lldv.over--;
	} else if (++lldv.over >= LLDV_DISTRUST_FRAMES) {
		lldv.dropped = 1;
		fprintf(stderr, "vpd: the picture is brighter than the LLDV target (%.0f nits against %.0f): "
			"the player is not mapping to this box's EDID; the target is not used\n",
			measured_peak_nits, o->lldv_target);
	}
	return !lldv.dropped;
}

/* The fixed source peak (Static mode), 0 for none. vpapi makes it the LLDV
 * target for an LLDV input: not when that target is not believed. */
static double fixed_of(const struct opts *o)
{
	if (o->fixed_peak > 0 && o->lldv_target > 0 && o->fixed_peak == o->lldv_target && lldv.dropped)
		return 0;
	return o->fixed_peak;
}
#define HP_FIGURES 25		/* struct vp_tm_hp's figures (all but its pad), as recorded */
_Static_assert(sizeof(struct vp_tm_hp) == (HP_FIGURES + 1) * sizeof(uint16_t), "struct vp_tm_hp");
#define META_MIN_NITS 50	/* a MaxCLL or mastering peak below this is not believed */

/* Exposure before the curve: Brightness and this frame's Dark Scene Boost. */
static double expo_of(const struct opts *o)
{
	return pow(2, o->brightness_ev + o->boost_ev);
}

/* Dark Scene Boost for a scene whose own peak (not floored) is `raw_nits`:
 * dark_boost of the stops between it and the display's peak, at most
 * DARK_BOOST_MAX_EV of them. The boosted peak stays below the display's, so
 * a boosted scene is still shown 1:1 in shape, only brighter; a scene at or
 * above the display's peak gets none. */
static double dark_boost_ev(const struct opts *o, double raw_nits)
{
	double ref = o->ref_peak > 0 ? o->ref_peak : o->display_peak;

	if (o->dark_boost <= 0 || raw_nits >= ref)
		return 0;
	return o->dark_boost * fmin(DARK_BOOST_MAX_EV, log2(ref / fmax(raw_nits, 0.1)));
}

/* The room the output scale keeps for a Dolby Vision picture's trims (1:
 * none), see trim_room_frame(). */
static double trim_room = 1;
/* ... and the output scale there would be without that room
 * (light_out_scale): what the picture without a trim is held to. */
static double trim_base_scale = 1;

/* ... and for the curve's own lift toward the display's black
 * (curve_room_set()). */
static double curve_room = 1;

/* ... and for an HDR10+ film's own curves (hp_room_frame): 0 while no scene
 * sends one, else what they need (1: none). The output scale keeps the larger
 * of the two; each kind of frame is held to what the gains reach with its
 * own (make_curve): hp_own_scale a scene's own curve, hp_set_scale the
 * settings' (light_out_scale). */
static double hp_room;
static double hp_own_scale = 1, hp_set_scale = 1;

/* The most the settings can lift a shadow above its input (output_scale),
 * with `room` for the curve's own lift. */
/* Timing tests (VPD_ROOM_TEST=N): every N frames shown the output scale
 * changes by 2x with the picture meant to stay the same. */
static double room_test = 1;
static unsigned room_test_n;
static double lift_with(const struct opts *o, double room)
{
	return room_test * pow(2, fmax(0, o->brightness_ev) + o->dark_boost * DARK_BOOST_MAX_EV + o->shadow_lift) *
	       room * trim_room;
}

static double lift_of(const struct opts *o)
{
	return lift_with(o, fmax(curve_room, hp_room));
}

/* The peak never reads below this (PQ): libplacebo's histogram starts at PQ
 * 0.5 (~92 nits); on a dimmer display, the display's own peak, so a scene
 * that fits it is not compressed. */
static double peak_floor(const struct opts *o)
{
	return fmin(PEAK_FLOOR_PQ, nits_to_pq(o->ref_peak > 0 ? o->ref_peak : o->display_peak));
}

/* A captured frame's histogram of luminance, if the module measured it. */
static int has_lhist(const struct vp_tm_frame *f)
{
	for (int i = 0; i < VP_TM_BINS; i++)
		if (f->lhist[i])
			return 1;
	return 0;
}

/* A captured frame's zones (VP_TM_ZONES), if the module measured them. */
static int has_zones(const struct vp_tm_frame *f)
{
	return f->zones == VP_TM_ZONES;
}

/* The histogram the curve's statistics come from: of what the gain is indexed by. */
static const uint32_t *hist_of(const struct opts *o, const struct vp_tm_frame *f)
{
	return o->index_luma > 0 && has_lhist(f) ? f->lhist : f->hist;
}

/* One frame: the percentile peak (all pixels), the mean PQ above the black
 * cutoff, and the share of pixels above it. False if the frame is empty. */
static int measure(const uint32_t *h, double percentile, double floor_pq, double *peak_pq,
		   double *avg_pq, double *active, double *raw_peak_pq)
{
	double total = 0, lit = 0, sum = 0, want, cum = 0;
	int i;

	for (i = 0; i < VP_TM_BINS; i++)
		total += h[i];
	if (total <= 0)
		return 0;
	for (i = 1; i < VP_TM_BINS; i++) {         /* bin 0 is below 1% PQ: black */
		lit += h[i];
		sum += h[i] * (i + 0.5) / VP_TM_BINS;
	}
	*active = lit / total;
	*avg_pq = lit > 0 ? sum / lit : 0;

	want = ceil(total * percentile / 100);
	*peak_pq = 1;
	for (i = 0; i < VP_TM_BINS; i++) {
		if (h[i] && cum + h[i] >= want) {
			*peak_pq = (i + (want - cum) / h[i]) / VP_TM_BINS;
			break;
		}
		cum += h[i];
	}
	/* The peak never reads below the floor (peak_floor()), and the smoothing
	 * works from there. The frame's own peak (light modulation: the light it
	 * really needs; Dark Scene Boost) is kept unfloored. */
	if (raw_peak_pq)
		*raw_peak_pq = *peak_pq;
	if (*peak_pq < floor_pq)
		*peak_pq = floor_pq;
	return 1;
}

static double smoothstep(double e0, double e1, double x)
{
	double t = fmin(fmax((x - e0) / (e1 - e0), 0), 1);
	return t * t * (3 - 2 * t);
}

static void describe_opts(const struct opts *o, double out_scale)
{
	printf("vpd: curve %s, display %.3g-%.0f nits, brightness %+.2f EV, contrast %.2f, knee %.2f, "
	       "peak p%g, smoothing %.0f frames, scene %.1f-%.1f %%PQ%s, output curve %s, gamma %s\n",
	       o->curve, o->display_black, o->display_peak, o->brightness_ev, o->contrast, o->knee,
	       o->percentile, o->smoothing, o->scene_low, o->scene_high,
	       o->fixed_peak > 0 ? ", fixed source peak" : "", out_scale > 1 ? "scaled" : "normal",
	       o->gamma);
}

/* light modulation's state (plan R-L; the functions are further down) */
#define LIGHT_WANTED "/run/symphonyvp/light_wanted"
#define LIGHT_APPLIED "/run/symphonyvp/light_applied"
#define LIGHT_APPLIED_MAX_AGE 5.0
#define LIGHT_FLOOR_NITS 20.0

static struct {
	int on;
	/* The changes told, the newest last; one can be told before it begins, and
	 * before the one before it has ended. */
	struct light_change {
		double taken;		/* when its command goes out (realtime s) */
		double from, tgt, ramp_ms;
		double path[LIGHT_PATH_MAX];	/* the levels it passes, each ramp_ms / path_n after the last */
		int path_n;
	} change[LIGHT_CHANGES];
	int changes;
	double show_off;		/* how much later frames are shown than figured (s, smoothed) */
	double off_sum, off_sq;		/* the same since the last log line */
	unsigned int off_n;
	int deep, deep_told;		/* the picture is black, and will be for the look-ahead */
	double black_since;
	double cut_at, at;		/* when the cut now decided on is shown; when the last move is to land (0: any time) (realtime s) */
	double base;			/* the share before them */
	double ramp_ms;			/* how long the light takes to it (-1: not said, light_ramp_ms) */
	double wanted, applied, floor;	/* shares of full light */
	double t, published, published_t;
	double shown_at;		/* monotonic s of the last frame the curve was applied to */
	double tgt, prev, t_change;	/* reached level reported, the one before, when (realtime s) */
	double frame_s;			/* the input's frame period (look-ahead: when a frame is shown) */
} light = { .wanted = 1, .applied = 1, .floor = 1, .published = -1, .tgt = 1, .base = 1, .frame_s = 1 / 24.0 };

static int la_active;		/* the look-ahead is making the curves now */
static int film_now;		/* the frame shown is mapped with the film's own curve (status) */
static int dolby_now;		/* ... with Dolby's own curve (dv_curve; status) */
static int hp_shape_now;	/* ... with a curve of the HDR10+ form made for a scene that sends none (status) */

/* The records the module dropped because its reader was slow, since it loaded. */
static uint32_t module_dropped(void)
{
	FILE *f = fopen("/sys/module/tonemap/parameters/dropped", "r");
	unsigned int v = 0;

	if (f) {
		if (fscanf(f, "%u", &v) != 1)
			v = 0;
		fclose(f);
	}
	return v;
}

/* Live state for the API: JSON, written to a temporary file then renamed. */
static void frame_hpc(const struct opts *o, const struct vp_tm_frame *f, double c[HPC_N]);

static void write_status(const char *path, const struct opts *o, const struct vp_tm_frame *f,
			 const struct vp_tm_curve *c, double out_scale, double fps, double peak_pq,
			 double avg_pq, double s_peak, double src_peak, double active,
			 uint32_t lost, uint32_t cuts, double applied, double boost_ev, const char *curve_source)
{
	char tmp[512];
	struct timespec now;
	FILE *j;

	snprintf(tmp, sizeof(tmp), "%s.tmp", path);
	if (!(j = fopen(tmp, "w")))
		return;
	clock_gettime(CLOCK_REALTIME, &now);
	fprintf(j, "{\"time\":%.3f,\"frame\":%u,\"fps\":%.2f,\"lost\":%u,\"scene_cuts\":%u,"
		"\"curve_applied\":%.3f,\"frame_peak_nits\":%.1f,\"frame_avg_nits\":%.2f,"
		"\"smoothed_peak_nits\":%.1f,\"source_peak_nits\":%.1f,\"picture_share\":%.3f,"
		"\"curve\":\"%s\",\"display_peak\":%.1f,\"display_black\":%.4f,"
		"\"output_curve\":\"%s\",\"output_scale\":%.3f,\"display_gamma\":\"%s\","
		"\"lookahead\":%g,\"lookahead_active\":%d,\"curve_source\":\"%s\",\"film_curve\":%d,\"hdr10plus_shape\":%d,\"dolby_curve\":%d,\"dark_boost_ev\":%.3f,\"gamut\":\"%s\",\"gamut_map\":\"%s\",\"lldv_target\":%g,\"lldv_trusted\":%d,"
		"\"light\":{\"on\":%d,\"wanted\":%.4f,\"applied\":%.4f,\"floor\":%.4f},\"hist\":[",
		now.tv_sec + now.tv_nsec / 1e9, f->frame, fps, lost, cuts, applied,
		pq_to_nits(peak_pq), pq_to_nits(avg_pq), pq_to_nits(s_peak), src_peak, active,
		o->curve, o->display_peak, o->display_black, out_scale > 1 ? "scaled" : "normal",
		out_scale, o->gamma, o->lookahead, la_active, curve_source, film_now, hp_shape_now, dolby_now, boost_ev, o->gamut, o->gamut_map, o->lldv_target,
		o->lldv_target > 0 && !lldv.dropped, light.on, light.wanted, light.applied, light.floor);
	for (int i = 0; i < VP_TM_BINS; i++)
		fprintf(j, "%s%u", i ? "," : "", f->hist[i]);
	fprintf(j, "],\"lut_in_nits\":[");
	for (int i = 0; i < VP_TM_POINTS; i++)
		fprintf(j, "%s%.4g", i ? "," : "", x_nits[i]);
	/* What each LUT point outputs, as a share of output full scale (SDR white). */
	fprintf(j, "],\"lut_out\":[");
	for (int i = 0; i < VP_TM_POINTS; i++)
		fprintf(j, "%s%.5f", i ? "," : "",
			fmin(1, c->gain[i] / (double)VP_TM_GAIN_ONE * x_nits[i] / 10000 * out_scale));
	fprintf(j, "]}\n");
	if (fclose(j) == 0)
		rename(tmp, path);
}

/* Two frames' histograms apart: half the summed difference, as shares (0:
 * the same, 1: nothing in common). */
static double hist_far(const uint32_t *a, const uint32_t *b)
{
	double sa = 0, sb = 0, d = 0;

	for (int i = 0; i < VP_TM_BINS; i++) {
		sa += a[i];
		sb += b[i];
	}
	if (sa <= 0 || sb <= 0)
		return sa != sb;
	for (int i = 0; i < VP_TM_BINS; i++)
		d += fabs(a[i] / sa - b[i] / sb);
	return d / 2;
}

/* A picture cut: a frame this far from the one before (hist_far): cuts
 * lie above 0.2 and the frames inside a shot (flames, sparks, a flare) below
 * it, with room both ways (HDR10+'s own cut search, HPR_CUT, uses less). A
 * fade can move every frame that far, to and from black: a cut
 * is one such frame after one that moved less than half of it, so a fade is
 * not a cut on every frame (the curve would follow the fading peak and undo
 * the fade). A cut the average alone misses
 * (two shots alike in average, unlike in highlights) eased the curve from one
 * to the other over a second or more: the picture pumped. Nor is the
 * average alone a cut any more: it needs the picture to move as far. */
#define PICTURE_CUT 0.2

#define DV_TOP_PCT 99.9		/* Dolby Vision Highlights: the picture's level that reaches white */
/* ... less what the capture reads that level high by, for a standard Dolby
 * Vision picture, against the chip's count of the same frames. Taken as
 * read, shots whose max the picture does not pass were moved too. */
#define DV_TOP_HIGH 0.004

/* The engine's state across frames, and what one frame gave. */
struct engine {
	double s_peak, s_avg;		/* smoothed, PQ; s_peak < 0: no frame yet */
	double s_raw;			/* the peak not floored, smoothed the same way */
	double s_cavg;			/* the curve's average (curve_avg_pq), smoothed the same way */
	uint64_t last_ns;		/* the last measured frame's time (a gap: start afresh) */
	int lldv_quiet;			/* another engine counts these pictures for the LLDV target */
	uint32_t dv_shot;		/* the last frame's shot (dv_shot_of; 0: it carried none) */
	uint32_t hp_scene;		/* an HDR10+ input: the last frame's scene (hp_scene_of; 0: none) */
	double hp_top;			/* ... its scene's peak in force (PQ; 0: none), eased inside a shot */
	double hpc[HPC_N];		/* ... and the film's curve in force (frame_hpc, eased inside a shot) */
	int hpc_on;
	uint32_t prev_hist[VP_TM_BINS];	/* the last measured frame's histogram (a picture cut) */
	int have_hist;
	double prev_far;		/* ... and how far it was from the one before it */
	int defer;			/* the look-ahead decides picture cuts (la_decide), on frames with zones */
};

#define TRIM_N 8	/* a frame's trim (frame_trim40 says which) */
struct step {
	double peak_pq, avg_pq, active, src_peak;
	double raw_peak_pq;	/* the frame's peak, not floored at PEAK_FLOOR_PQ */
	double boost_ev;	/* Dark Scene Boost given to this frame, stops */
	double curve_avg_pq;	/* the average the curve is made for (of what the gain is indexed by) */
	int la_break;		/* the look-ahead starts a new scene here (la_cut) */
	double omax;		/* the curve's output at the frame's peak, share of white */
	double olev;		/* the same at light_percentile (-1: not asked) */
	int cut;
	double trim[TRIM_N];	/* the frame's trim for this display (frame_trim) */
	double hpc[HPC_N];	/* the frame's own curve (frame_hpc; all 0: none) */
	int hp_plain;		/* an HDR10+ scene without one, mapped with a curve of that form (hp_curve 2) */
	double dvc[3];		/* the shot's level 1 for Dolby's curve (frame_dvc; all 0: none) */
	double dv_pic;		/* ... and the level DV_TOP_PCT of this frame's picture is below, PQ (0: no such shot) */
	int pic_cut;		/* PICTURE_CUT's test said cut (engine.defer: not acted on; the look-ahead's fallback) */
	int meta_scenes;	/* the picture's metadata gives its scenes, none are detected (meta_detect 0) */
	int gap;		/* a gap in the frames, or the picture's metadata changing scene: cut at once */
	int peak_meta;		/* the peak is the picture's metadata's (a Dolby Vision shot's, an HDR10+ scene's), not measured */
	double cap_pq;		/* the most the measured peak may be (Source Peak Limit, an LLDV target; 0: no limit) */
};

static void make_curve(const struct opts *o, const struct pl_tone_map_function *fn, double out_scale,
		       double src_peak, double avg_pq, uint32_t frame, struct vp_tm_curve *c);
static double curve_out(const struct opts *o, const struct pl_tone_map_function *fn,
			double src_peak, double avg_pq, double nits);
static double frame_level(const struct opts *o, const struct pl_tone_map_function *fn,
			  double src_peak, double avg_pq, const struct vp_tm_frame *f);

/* A standard Dolby Vision picture's trims (its metadata's level 2: the
 * colourist's slope, offset and power for a display of a given peak, as the
 * frame record carries them: target peak, slope, offset, power, chroma weight,
 * saturation gain; 2048 is none). With dv_trim set, the trim for THIS display
 * into `t` (slope, offset, power, saturation; 1 0 1 1: none):
 *   slope = v / 4096 + 0.5, offset = v / 4096 - 0.5, power = v / 4096 + 0.5;
 *   a display between two targets gets the two trims mixed by where its peak
 *   lies between them in PQ; one dimmer than every target the dimmest trim
 *   whole; one brighter than every target the brightest trim faded to none at
 *   the source's own peak (dv_src_max), where the picture needs no mapping;
 *   an offset above 0, once mixed, counts as 0 in a picture that names bars.
 *   All of that is as Dolby's own mapping does (CM v2.9), as is what they
 *   are applied to: the output's PQ
 *   value itself (curve_sample). The curve they were made for is Dolby's, not
 *   this one.
 * Saturation gain (t[3], 1: none) is not mixed that way. As Dolby's own
 * display management applies it (CM v2.9): only the
 * trim with the highest target counts, whatever the display, and its effect
 * is (v - 2048) / 4096 times a weight that falls as the display gets brighter
 * and rises with the trim's target (sat_weight). tonemap.ko applies it to P
 * and T (the curve record's sat).
 * Chroma weight (t[4], 0: none) is the same trim's, with the same weight. What
 * Dolby's display management does with it was measured on a chart of 196
 * colours played through a player's own processing for a 93-nit display
 * (2026-12-15, mach/vp/tvled/cwchart in the Symphony repository): a colour's
 * intensity, I of the output's I P T, is multiplied by 1 + a C, C its chroma
 * (P and T's length); P and T stay, greys stay. a was 0.145 for a value of
 * 2048 + 400 at a weight of 0.484, the same below 2048 with the sign turned:
 * cw_per_chroma times (v - 2048) / 4096 times the weight. The same chart
 * for displays of 93 to 430 nits (the same day): the weight's fall with the
 * display's peak holds, and a over (v - 2048) / 4096 x weight, the mean of
 * +-400 and +-1000, was 3.04 at 93 nits, 3.33 at 128, 3.68 at 150, 3.62 at
 * 203 and 3.60 at 320 (cw_per_chroma: 3.6 from 150 nits). It differs by hue
 * around that (0.11 blue to 0.20 cyan at 93 nits), which is not followed.
 * The module's gain cannot do it (one gain for a brightness, whatever the
 * colour): the output's 3D LUT does (lut3d_cw). */
#define CW_PQ_93 2051.0		/* 12-bit PQ of 93, 128 and 150 nits */
#define CW_PQ_128 2183.0
#define CW_PQ_150 2249.0
#define CW_STEP 256.0		/* a in steps of 1/256: a table is made when it changes */
#define CW_MAX 1.0

/* The weight of a trim's saturation gain: `a` by the display's peak (12-bit
 * PQ, from 2055 in steps of 130) times `r` by the trim's target, at most 1;
 * measured for sources mastered at 1000 and at 4000 nits (10000 reads as
 * 4000 within 0.02) and mixed by the source's peak between them. A display
 * dimmer than 2055 (94 nits, the dimmest that could be measured) continues
 * the first step's line. */
static double sat_lerp(const double *xs, const double *ys, int n, double x)
{
	int i = 0;

	while (i < n - 2 && x > xs[i + 1])
		i++;
	return ys[i] + (ys[i + 1] - ys[i]) * (x - xs[i]) / (xs[i + 1] - xs[i]);
}

static double sat_weight(double display_pq, double target_pq, double src_max_pq)
{
	static const double sk[10] = { 2055, 2185, 2315, 2445, 2575, 2705, 2835, 2965, 3095, 3225 };
	static const double tg[7] = { 2081, 2315, 2575, 2851, 3079, 3400, 3696 };
	static const double a[2][10] = {
		{ 1.0375, 0.7956, 0.5724, 0.3687, 0.1799, 0.0130, 0, 0, 0, 0 },			/* 1000 nits */
		{ 1.0232, 0.8461, 0.6851, 0.5347, 0.3990, 0.2743, 0.1646, 0.0658, 0, 0 },	/* 4000 */
	};
	static const double r[2][7] = {
		{ 0.4666, 0.5607, 0.6831, 0.8445, 1.0000, 1.2282, 1.3892 },
		{ 0.5462, 0.6314, 0.7443, 0.8795, 1.0000, 1.1554, 1.2585 },
	};
	double d = fmin(display_pq * 4095, sk[9]), t = fmin(fmax(target_pq * 4095, tg[0]), tg[6]);
	double m = src_max_pq > 0 ? fmin(1, fmax(0, (src_max_pq * 4095 - 3079) / (3696 - 3079))) : 1;
	double w[2];

	for (int k = 0; k < 2; k++)
		w[k] = fmin(1, fmax(0, sat_lerp(sk, a[k], 10, d)) * sat_lerp(tg, r[k], 7, t));
	return w[0] + m * (w[1] - w[0]);
}

static double cw_per_chroma(double display_pq)
{
	static const double at[3] = { CW_PQ_93, CW_PQ_128, CW_PQ_150 }, k[3] = { 3.04, 3.33, 3.6 };
	double d = fmin(at[2], fmax(at[0], display_pq * 4095));

	return sat_lerp(at, k, 3, d);
}

/* A film made with content mapping 4.0: its trims are level 8's (dv_l8), one
 * for each of up to four target displays, named by an index. The level 2 ones
 * it carries beside them are for 2.9 displays and are not used.
 *   slope, offset, power: 1, 0 and 1 plus (v - 2048) / 2048, on the output's
 *   place in the display's own range in PQ, black to peak (trim_own);
 *   mid contrast: (v - 2048) / 4096 more slope at the curve's middle anchor;
 *   clip trim: v - 2048 codes on the shot's max before the curve is made;
 *   all mixed between targets, faded and kept from lifting bars as level 2's.
 * Mid contrast and clip trim are for Dolby's own curve (dv_curve) alone. */
static double l8_target(unsigned index)		/* 12-bit PQ; 0: a display not known here */
{
	switch (index) {
	case 1: return 2081;			/* 100 nits */
	case 27: case 28: return 2851;		/* 600 */
	case 48: case 49: return 3079;		/* 1000 */
	case 37: case 38: return 3388;		/* 2000 */
	}
	return 0;
}

/* The targets a 4.0 film's frame has trims for, dimmest first, one each. */
static int l8_sorted(const struct vp_tm_frame *f, const __u16 *at[VP_TM_L8S], double tg[VP_TM_L8S])
{
	int n = 0;

	for (int i = 0; i < VP_TM_L8S; i++) {
		double g = l8_target(f->dv_l8[i][0]);
		int k = n, same = 0;

		for (int j = 0; j < n; j++)
			same |= tg[j] == g;
		if (g <= 0 || same)
			continue;
		for (; k > 0 && tg[k - 1] > g; k--) {
			tg[k] = tg[k - 1];
			at[k] = at[k - 1];
		}
		tg[k] = g;
		at[k] = f->dv_l8[i];
		n++;
	}
	return n;
}

/* Saturation gain and chroma weight under 4.0 are mixed between the targets,
 * and toward none at the source's peak, by another measure than the display's
 * PQ: the display counts as a brighter one (l8_sat_place: nits, for displays
 * of 12-bit PQ 2055 up in steps of 65), and the mix is in nits to the power
 * L8_SAT_P. The two together give the measured weights within 0.02. */
#define L8_SAT_P -0.64
static const double l8_sat_place[17] = { 221.8, 247.0, 280.3, 317.6, 363.0, 418.5, 486.9, 565.8, 657.0, 793.4,
	967.1, 1190.0, 1478.2, 1891.2, 2467.8, 3350.6, 3993.8 };

static void l8_sat_weights(const double *tg, int n, double display_pq, double src_max, double *w)
{
	double k = fmin((display_pq * 4095 - 2055) / 65, 16), at[VP_TM_L8S + 1];
	int i = (int)fmin(fmax(floor(k), 0), 15), m = n;
	double l0 = log(l8_sat_place[i]), l1 = log(l8_sat_place[i + 1]);
	double g = exp((l0 + (l1 - l0) * (k - i)) * L8_SAT_P);

	for (int j = 0; j < n; j++) {
		at[j] = pow(pq_to_nits(tg[j] / 4095), L8_SAT_P);
		w[j] = 0;
	}
	src_max = fmin(src_max, 3696);		/* a source above 4000 nits counts as 4000 (sat_weight) */
	if (src_max > tg[n - 1])
		at[m++] = pow(pq_to_nits(src_max / 4095), L8_SAT_P);
	if (g >= at[0]) {
		w[0] = 1;
		return;
	}
	for (int j = 0; j + 1 < m; j++) {
		if (g > at[j] || g < at[j + 1])
			continue;
		double x = (at[j] - g) / (at[j] - at[j + 1]);
		w[j] = 1 - x;
		if (j + 1 < n)
			w[j + 1] = x;
		return;
	}
	if (m == n)
		w[n - 1] = 1;
}

/* A frame's trim for this display, TRIM_N numbers: slope, offset, power,
 * saturation, chroma weight, the slope added at the middle anchor, whether
 * the first three are for the display's own range, and the codes added to the
 * shot's max. None: 1 0 1 1 0 0 0 0. */
static void frame_trim40(const struct opts *o, const struct vp_tm_frame *f, double t[TRIM_N])
{
	const __u16 *at[VP_TM_L8S];
	double tg[VP_TM_L8S], w[VP_TM_L8S], v[2][5] = { { 0 }, { 0 } };
	double d = nits_to_pq(o->display_peak), dc = d * 4095, sat = 0, cw = 0;
	double sm = f->dv_src_max <= 4095 ? f->dv_src_max : 0;
	int n = l8_sorted(f, at, tg), lo = -1, hi = -1;
	static const int from[5] = { 1, 2, 3, 6, 7 };	/* slope, offset, power, mid contrast, clip trim */

	if (!n)
		return;
	for (int i = 0; i < n; i++) {
		if (tg[i] <= dc)
			lo = i;
		if (tg[i] >= dc && hi < 0)
			hi = i;
	}
	double pa = lo >= 0 ? tg[lo] : tg[hi], pb = hi >= 0 ? tg[hi] : fmax(sm, pa);
	for (int k = 0; k < 5; k++) {
		v[0][k] = at[lo >= 0 ? lo : hi][from[k]] - 2048.0;
		v[1][k] = hi >= 0 ? at[hi][from[k]] - 2048.0 : 0;
	}
	double x = pb > pa ? fmin(1, fmax(0, (dc - pa) / (pb - pa))) : 0, m[5];
	for (int k = 0; k < 5; k++)
		m[k] = v[0][k] + x * (v[1][k] - v[0][k]);
	t[0] = fmin(2, fmax(0.25, 1 + m[0] / 2048));
	t[1] = fmin(0.5, fmax(-0.5, m[1] / 2048));
	t[2] = fmin(2, fmax(0.25, 1 + m[2] / 2048));
	if ((f->dv_flags & VP_TM_DV_BARS) && t[1] > 0)
		t[1] = 0;
	t[5] = m[3] / 4096;
	t[6] = 1;
	t[7] = m[4];
	l8_sat_weights(tg, n, d, sm, w);
	for (int i = 0; i < n; i++) {
		cw += w[i] * (at[i][4] - 2048.0) / 4096;
		sat += w[i] * (at[i][5] - 2048.0) / 4096;
	}
	t[3] = fmin(VP_TM_SAT_MAX, fmax(VP_TM_SAT_MIN, (1 + sat) * VP_TM_SAT_ONE)) / VP_TM_SAT_ONE;
	t[4] = fmin(CW_MAX, fmax(-CW_MAX, round(cw_per_chroma(d) * cw * CW_STEP) / CW_STEP));
}

/* How many trims a frame has that can be used. */
static unsigned trims_of(const struct vp_tm_frame *f)
{
	const __u16 *at[VP_TM_L8S];
	double tg[VP_TM_L8S];

	if (f->dv_flags & VP_TM_DV_CM40)
		return (unsigned)l8_sorted(f, at, tg);
	return f->dv_trims > VP_TM_TRIMS ? 0 : f->dv_trims;
}

static void frame_trim(const struct opts *o, const struct vp_tm_frame *f, double t[TRIM_N])
{
	double d = nits_to_pq(o->display_peak), best_lo = -1, best_hi = 2;
	int lo = -1, hi = -1, top = -1;

	t[0] = 1; t[1] = 0; t[2] = 1; t[3] = 1; t[4] = 0;
	t[5] = t[6] = t[7] = 0;
	if (o->dv_trim <= 0 || !trims_of(f))
		return;
	if (f->dv_flags & VP_TM_DV_CM40) {
		frame_trim40(o, f, t);
		return;
	}
	for (unsigned i = 0; i < f->dv_trims; i++) {
		double tg = f->dv_trim[i][0] / 4095.0;
		if (f->dv_trim[i][0] == 0 || f->dv_trim[i][0] > 4095)
			continue;
		if (top < 0 || f->dv_trim[i][0] > f->dv_trim[top][0])
			top = (int)i;
		if (tg <= d && tg > best_lo) { best_lo = tg; lo = (int)i; }
		if (tg >= d && tg < best_hi) { best_hi = tg; hi = (int)i; }
	}
	if (lo < 0 && hi < 0)
		return;
	double a[3] = { 1, 0, 1 }, b[3] = { 1, 0, 1 }, pa, pb;
	#define TRIM_OF(i, v) do { (v)[0] = f->dv_trim[i][1] / 4096.0 + 0.5; (v)[1] = f->dv_trim[i][2] / 4096.0 - 0.5; \
				    (v)[2] = f->dv_trim[i][3] / 4096.0 + 0.5; } while (0)
	if (lo >= 0 && hi >= 0) {
		TRIM_OF(lo, a); TRIM_OF(hi, b);
		pa = best_lo; pb = best_hi;
	} else if (hi >= 0) {			/* dimmer than every target */
		TRIM_OF(hi, a); TRIM_OF(hi, b);
		pa = pb = best_hi;
	} else {				/* brighter than every target: toward none at the source's peak */
		double sm = f->dv_src_max > 0 && f->dv_src_max <= 4095 ? f->dv_src_max / 4095.0 : 0;
		TRIM_OF(lo, a);
		pa = best_lo; pb = sm > best_lo ? sm : best_lo;
	}
	#undef TRIM_OF
	double w = pb > pa ? fmin(1, fmax(0, (d - pa) / (pb - pa))) : 0;
	for (int k = 0; k < 3; k++)
		t[k] = a[k] + w * (b[k] - a[k]);
	if ((f->dv_flags & VP_TM_DV_BARS) && t[1] > 0)
		t[1] = 0;		/* it would lift the bars off black */
	t[0] = fmin(2, fmax(0.25, t[0]));
	t[1] = fmin(0.5, fmax(-0.5, t[1]));
	t[2] = fmin(2, fmax(0.25, t[2]));
	if (top >= 0 && f->dv_trim[top][5] <= 4095) {
		double sm = f->dv_src_max <= 4095 ? f->dv_src_max / 4095.0 : 0;

		t[3] = 1 + (f->dv_trim[top][5] - 2048) / 4096.0 * sat_weight(d, f->dv_trim[top][0] / 4095.0, sm);
		t[3] = fmin(VP_TM_SAT_MAX, fmax(VP_TM_SAT_MIN, t[3] * VP_TM_SAT_ONE)) / VP_TM_SAT_ONE;
	}
	if (top >= 0 && f->dv_trim[top][4] <= 4095) {
		double sm = f->dv_src_max <= 4095 ? f->dv_src_max / 4095.0 : 0;

		t[4] = cw_per_chroma(d) * (f->dv_trim[top][4] - 2048) / 4096.0 * sat_weight(d, f->dv_trim[top][0] / 4095.0, sm);
		t[4] = fmin(CW_MAX, fmax(-CW_MAX, round(t[4] * CW_STEP) / CW_STEP));
	}
}

/* An HDR10+ frame's own curve (opts.hpc), when the scene sends one: a knee
 * point, below which the picture is scaled in a straight line, and up to nine
 * anchors of a Bezier curve from the knee to the top, made for a display of
 * the peak it names (ST 2094-40; in the packet the knee is in 1023ths, the
 * anchors in 255ths, the peak in steps of 32 nits: a film's 400 arrives as
 * 416, seen 2026-12-15). All zero: none, or hp_curve off. */
static void frame_hpc(const struct opts *o, const struct vp_tm_frame *f, double c[HPC_N])
{
	const struct vp_tm_hp *h = &f->hp;

	memset(c, 0, HPC_N * sizeof(*c));
	if (o->hp_curve <= 0 || !(h->flags & VP_TM_HP_VALID) || !h->anchors || h->anchors > 9 || !h->target)
		return;
	c[0] = h->anchors;
	c[1] = h->target;
	c[2] = fmin(h->knee_x / 1023.0, 1);
	c[3] = fmin(h->knee_y / 1023.0, 1);
	for (unsigned i = 0; i < h->anchors; i++)
		c[4 + i] = fmin(h->anchor[i] / 255.0, 1);
}

/* A standard Dolby Vision frame's level 1 (min, max, avg), for Dolby's own
 * curve (opts.dvc): all zero when dv_curve is off, in Static mode, or the
 * frame carries none. */
static void frame_dvc(const struct opts *o, const struct vp_tm_frame *f, double c[3])
{
	c[0] = c[1] = c[2] = 0;
	if (o->dv_curve <= 0 || fixed_of(o) > 0 || !f->dv_max || f->dv_max > 4095 ||
	    f->dv_min > 4095 || f->dv_avg > 4095)
		return;
	c[0] = f->dv_min;
	c[1] = f->dv_max;
	c[2] = f->dv_avg;
	if (f->dv_flags & VP_TM_DV_CM40) {
		double t[TRIM_N];

		/* the average inside the range first (its offsets can take it
		 * out), then the clip trim */
		c[0] = fmax(0, fmin(c[0], c[2] - 1));
		c[1] = fmax(c[1], c[2] + 1);
		frame_trim(o, f, t);
		c[1] = fmin(4096, fmax(c[1] + t[7], c[2] + 1));
	}
}

static void opts_trim(struct opts *ob, const struct step *st)
{
	memcpy(ob->hpc, st->hpc, sizeof(ob->hpc));
	ob->hp_plain = st->hp_plain;
	memcpy(ob->dvc, st->dvc, sizeof(ob->dvc));
	ob->trim_s = st->trim[0];
	ob->trim_o = st->trim[1];
	ob->trim_p = st->trim[2];
	ob->trim_sat = st->trim[3];
	ob->trim_mid = st->trim[5];
	ob->trim_own = st->trim[6];
}

/* A standard Dolby Vision frame's shot, as a number that changes when its
 * figures or its trims do (never 0). The max alone does not tell two shots
 * apart: a new shot can keep the last one's max and have other trims, and
 * was then eased into at the governor's pace where it should have been taken
 * at once. */
static uint32_t dv_shot_of(const struct vp_tm_frame *f)
{
	uint32_t x = 2166136261u;

#define DV_MIX(v) (x = (x ^ (uint32_t)(v)) * 16777619u)
	DV_MIX(f->dv_min);
	DV_MIX(f->dv_max);
	DV_MIX(f->dv_avg);
	for (unsigned i = 0; i < VP_TM_TRIMS && i < f->dv_trims; i++)
		for (unsigned k = 0; k < 6; k++)
			DV_MIX(f->dv_trim[i][k]);
	for (unsigned i = 0; i < VP_TM_L8S; i++)
		for (unsigned k = 0; k < 8; k++)
			DV_MIX(f->dv_l8[i][k]);
#undef DV_MIX
	return x ? x : 1;
}

#define HP_SOFT 0x8000		/* vp_tm_hp.flags, set here only: these figures began inside a shot */
#define HP_PEAK_STEP 16		/* nits: an HDR10+ figure's step */
#define HP_PEAK_TOP (255 * HP_PEAK_STEP)

/* An HDR10+ frame's scene, as a number that changes when its figures do
 * (never 0): the scene's figures are the same on every frame of it (seen on
 * the Cube 2026-12-15: 3595 frames of a film, 32 sets of figures, each from a
 * cut to the next). */
static uint32_t hp_scene_of(const struct vp_tm_hp *h)
{
	uint32_t x = 2166136261u;
	const uint16_t *v = &h->flags;

	for (unsigned i = 1; i < HP_FIGURES; i++)	/* not the flags: the source's graphics come and go */
		x = (x ^ v[i]) * 16777619u;
	return x ? x : 1;
}

/* One frame through the engine: measure, smooth, the curve in `c`. 0 when the
 * frame is empty (nothing to measure). The live loop and --replay share it. */
static int engine_frame(struct engine *e, const struct opts *o,
			const struct pl_tone_map_function *fn, double out_scale,
			const struct vp_tm_frame *f, struct vp_tm_curve *c, struct step *r)
{
	memset(r, 0, sizeof(*r));
	r->olev = -1;
	if (!measure(f->hist, o->percentile, peak_floor(o), &r->peak_pq, &r->avg_pq, &r->active, &r->raw_peak_pq))
		return 0;
	r->curve_avg_pq = r->avg_pq;
	if (o->index_luma > 0 && has_lhist(f)) {
		/* The gain is indexed by luminance: the curve's peak and average are
		 * luminance's. A saturated colour's largest channel is above its
		 * luminance, so with the luminance peak alone it may pass white (the
		 * channel stops there); peak_mix takes the peak toward max(R,G,B)'s.
		 * Scene changes are still judged on max(R,G,B)'s average. */
		double lp, la, lact, lraw;
		if (measure(f->lhist, o->percentile, peak_floor(o), &lp, &la, &lact, &lraw)) {
			r->peak_pq = lp + o->peak_mix * fmax(0, r->peak_pq - lp);
			r->raw_peak_pq = lraw + o->peak_mix * fmax(0, r->raw_peak_pq - lraw);
			r->curve_avg_pq = la;
		}
	}
	/* Source Peak Limit: the stream's own figure caps the measured peak. A
	 * Dolby Vision low latency picture has none, but the player mapped it to
	 * the peak our EDID names: that caps it always, with LLDV_OVER to spare
	 * (measured with a Dune at target 203: the 99.995 % peak 204, single
	 * pixels to 248). */
	double lim = o->peak_limit == 1 ? f->max_cll : o->peak_limit == 2 ? f->master_max : 0;
	if (lldv_trusted(o, pq_to_nits(r->peak_pq), !e->lldv_quiet))
		lim = o->lldv_target * LLDV_OVER;
	if (lim >= META_MIN_NITS && lim <= 10000) {
		double cap = nits_to_pq(lim);
		r->cap_pq = cap;
		r->peak_pq = fmin(r->peak_pq, fmax(cap, peak_floor(o)));
		r->raw_peak_pq = fmin(r->raw_peak_pq, cap);
	}
	/* A standard Dolby Vision picture says how bright its shot gets (its
	 * metadata's level 1 max, a 12-bit PQ code, the same for every frame of the
	 * shot): that is the peak, known from the shot's first frame and steady
	 * through it, where the measured peak moves with every frame. The shot's
	 * figures or trims changing is a new shot (dv_shot_of): nothing is carried
	 * over. The average is still
	 * the measured one (the picture's own does not follow the frames). */
	int dv_cut = 0;
	if (o->dv_peak > 0 && f->dv_max > 0 && f->dv_max <= 4095) {
		double shot = f->dv_max / 4095.0;

		r->peak_pq = fmax(shot, peak_floor(o));
		r->raw_peak_pq = shot;
		r->peak_meta = 1;
		r->meta_scenes = o->meta_detect <= 0;
		uint32_t shot_now = dv_shot_of(f);

		dv_cut = e->dv_shot && e->dv_shot != shot_now;
		e->dv_shot = shot_now;
	} else {
		e->dv_shot = 0;
	}
	/* An HDR10+ input says the same of its scene: the value 99.98 % of the
	 * scene's pixels stay under (16 nits a step, rounded to the nearest: the
	 * half step is added). Its figures changing is a new scene. A figure at
	 * the top of its range says "this much or more": the measured peak then. */
	int hp_cut = 0;
	if ((o->hp_peak > 0 || o->hp_curve > 0) && (f->hp.flags & VP_TM_HP_VALID)) {
		uint32_t scene = hp_scene_of(&f->hp);

		r->meta_scenes = o->meta_detect <= 0;
		/* (HP_SOFT: figures that change inside a shot, hpr_pop: no cut) */
		hp_cut = e->hp_scene != scene && !(f->hp.flags & HP_SOFT);	/* figures begin: a cut too */
		if (o->hp_peak > 0 && f->hp.peak > 0 && f->hp.peak < HP_PEAK_TOP) {
			double top = nits_to_pq(f->hp.peak + HP_PEAK_STEP / 2.0);

			/* a new shot's peak at once; one that changes inside a shot is
			 * moved to with the smoothing */
			if (hp_cut || e->hp_top <= 0)
				e->hp_top = top;
			else
				e->hp_top += (1 - exp(-1 / o->smoothing)) * (top - e->hp_top);
			r->peak_pq = fmax(e->hp_top, peak_floor(o));
			r->raw_peak_pq = e->hp_top;
			r->peak_meta = 1;
		} else {
			e->hp_top = 0;
		}
		e->hp_scene = scene;
	} else {
		hp_cut = e->hp_scene != 0;	/* ... and when they end */
		e->hp_scene = 0;
		e->hp_top = 0;
	}
	frame_trim(o, f, r->trim);
	frame_dvc(o, f, r->dvc);
	if (r->dvc[1] > 0) {
		double pk, avg, act;

		if (!measure(f->hist, DV_TOP_PCT, 0, &pk, &avg, &act, &r->dv_pic))
			r->dv_pic = 0;
		r->dv_pic = fmax(r->dv_pic - DV_TOP_HIGH, 0);
	}
	/* A gap in the frames (an HDMI re-sync, another stream; a pause still
	 * delivers frames): nothing is carried over from before it. */
	int gap = e->last_ns && f->time_ns > e->last_ns && f->time_ns - e->last_ns > GAP_NS;
	e->last_ns = f->time_ns;
	/* A picture cut (unless Scene Cut Off is off): a cut however alike the
	 * two shots' averages */
	double far = e->have_hist ? hist_far(e->prev_hist, f->hist) : 1;
	/* A captured frame measured over another part of the picture than the one
	 * before (area_new: the bars found, lost or changed): what its histogram
	 * differs by is the area's doing, not the picture's. No picture cut and no
	 * cut by the average, on it or (the frame before a cut must have been
	 * still) because of it on the next; the frames after are compared with
	 * its histogram, the new area's. */
	if (f->area_new)
		far = 0;
	int pic_cut = !gap && e->have_hist && o->scene_low > 0 && o->scene_high > 0 &&
		far > PICTURE_CUT && e->prev_far < PICTURE_CUT / 2;
	double prev_far = e->prev_far;
	memcpy(e->prev_hist, f->hist, sizeof(e->prev_hist));
	e->have_hist = 1;
	e->prev_far = gap ? 1 : far;
	if (dv_cut || hp_cut)
		gap = 1;
	/* Dolby Vision's shots and HDR10+'s scenes: by default the colourist's
	 * cuts are the only ones (meta_detect); the picture is smoothed within
	 * them, as with Scene Cut Off */
	if (r->meta_scenes)
		pic_cut = 0;
	r->gap = gap;
	r->pic_cut = pic_cut;
	/* the look-ahead decides this frame's picture cut, knowing the frames
	 * after it (la_decide) */
	int deferred = e->defer && has_zones(f);
	if (deferred)
		pic_cut = 0;
	if (gap && e->s_peak >= 0) {
		e->s_peak = -1;
		if (!e->lldv_quiet)
			lldv.over = 0;
		r->cut = r->la_break = 1;
	}
	if (e->s_peak < 0) {
		e->s_peak = r->peak_pq;
		e->s_avg = r->avg_pq;
		e->s_raw = r->raw_peak_pq;
		e->s_cavg = r->curve_avg_pq;
	} else {
		double k = 1 - exp(-1 / o->smoothing);
		e->s_peak += k * (r->peak_pq - e->s_peak);
		e->s_avg += k * (r->avg_pq - e->s_avg);
		e->s_raw += k * (r->raw_peak_pq - e->s_raw);
		e->s_cavg += k * (r->curve_avg_pq - e->s_cavg);
		/* Scene Cut Off is 0/0: no cuts (smoothstep(0, 0, x) would be 1) */
		double mix = o->scene_low > 0 && o->scene_high > 0 && !r->meta_scenes ?
			smoothstep(o->scene_low * 1e-2, o->scene_high * 1e-2,
				   r->active * fabs(r->avg_pq - e->s_avg)) : 0;
		/* The average alone is no cut: a frame whose picture moved less
		 * than a cut's (hist_far) moves the curve at most that share of
		 * the way. A gradual change (a pan, the sky leaving the frame)
		 * walks the frame's average away from the smoothed one until one
		 * ordinary frame crosses Scene Cut's line (something dark
		 * entering the shot), and the picture's brightness jumped. */
		if (pic_cut)
			mix = 1;
		else if (far < PICTURE_CUT)
			mix = fmin(mix, far / PICTURE_CUT);
		else if (prev_far >= PICTURE_CUT)
			/* ... nor inside a fade, where every frame moves a cut's
			 * distance (PICTURE_CUT) after one that did: the average made
			 * each a cut, and the curve followed the fading peak. Such a
			 * frame is smoothed like any other inside a shot. */
			mix = 0;
		e->s_peak += mix * (r->peak_pq - e->s_peak);
		e->s_avg += mix * (r->avg_pq - e->s_avg);
		e->s_raw += mix * (r->raw_peak_pq - e->s_raw);
		e->s_cavg += mix * (r->curve_avg_pq - e->s_cavg);
		/* deferred: full cuts are the look-ahead's to find; a Look-ahead
		 * Scene Break under 1 still breaks at a change of brightness */
		r->cut = mix >= 1 && !deferred;
		r->la_break = mix >= o->la_cut && (!deferred || o->la_cut < 1);
	}
	{
		/* The film's own curve: a shot keeps one look. At a cut the frame's
		 * curve is taken as it is; inside a shot a curve that changes is
		 * eased to with the smoothing, and one that comes or goes waits for
		 * the next cut. */
		double c[HPC_N];

		frame_hpc(o, f, c);
		if (gap || r->cut || !e->hpc_on) {
			memcpy(e->hpc, c, sizeof(c));
			e->hpc_on = 1;
		} else if (c[0] == e->hpc[0] && c[0] >= 1) {
			double k = 1 - exp(-1 / o->smoothing);

			for (int i = 1; i < HPC_N; i++)
				e->hpc[i] += k * (c[i] - e->hpc[i]);
		}
		memcpy(r->hpc, e->hpc, sizeof(r->hpc));
		/* ... and a scene of an HDR10+ film that has none: a curve of the
		 * same form (hp_curve 2), for as long as the film's figures come */
		r->hp_plain = o->hp_curve >= 2 && e->hpc[0] < 1 && e->hp_scene != 0;
	}
	r->src_peak = fixed_of(o) > 0 ? fixed_of(o) : pq_to_nits(e->s_peak);
	if (fn) {			/* NULL: measure and smooth only (look-ahead) */
		struct opts ob = *o;
		ob.boost_ev = r->boost_ev = dark_boost_ev(o, pq_to_nits(e->s_raw));
		opts_trim(&ob, r);
		make_curve(&ob, fn, out_scale, r->src_peak, e->s_cavg, f->frame, c);
		r->omax = curve_out(&ob, fn, r->src_peak, e->s_cavg, pq_to_nits(r->raw_peak_pq));
		r->olev = frame_level(&ob, fn, r->src_peak, e->s_cavg, f);
	}
	return 1;
}

/* The function a film's own curve is mapped with. */
static const struct pl_tone_map_function *film_fn(void)
{
	static const struct pl_tone_map_function *fn;

	if (!fn)
		fn = pl_find_tone_map_function("st2094-40");
	return fn;
}

/* A curve as curve_params makes it: libplacebo's, or Dolby's own (dv). */
struct curve {
	struct pl_tone_map_params p;
	int dv;			/* 1: Dolby's curve (dv_curve) in place of p */
	double x[3], y[3], s[3];	/* ... its anchors and slopes, PQ 0-1 */
};

/* Dolby's offset of the mid-tone anchor (dv_curve), 12-bit PQ codes: the
 * source's average `a` and the target's peak `c`, both above the target's
 * minimum, and the source's peak above the target's, `e`. Interpolated in
 * the table (dvcurve_table.h), straight on past its ends in `c`
 * (below about 25 nits) and in `e`, and never more than `e`. */
static double dv_mid_offset(double a, double e, double c)
{
	if (e <= 0)
		return 0;
	double fa = (a - DVC_A0) / DVC_AS, fc = (c - DVC_C0) / DVC_CS;
	int i = (int)fmin(fmax(floor(fa), 0), DVC_NA - 2);
	int k = (int)fmin(fmax(floor(fc), 0), DVC_NC - 2);
	double wa = fmin(fmax(fa - i, 0), 1), wc = fc - k;
	double v[2];

	for (int n = 0; n < 2; n++) {
		const uint16_t *E = DVC_E[k + n];
		int j = 0;

		while (j < DVC_NG - 2 && E[j + 1] < e)
			j++;
		double we = E[j + 1] > E[j] ? fmax((e - E[j]) / (E[j + 1] - E[j]), 0) : 1;
		const uint16_t *r0 = DVC_D[k + n][j], *r1 = DVC_D[k + n][j + 1];
		double d0 = r0[i] + (r0[i + 1] - r0[i]) * wa, d1 = r1[i] + (r1[i + 1] - r1[i]) * wa;

		v[n] = d0 + (d1 - d0) * we;
	}
	return fmin(fmax((v[0] + (v[1] - v[0]) * wc) / DVC_Q, 0), e);
}

/* The lift of a dark shot's mid-tone anchor (dv_curve), 12-bit PQ codes, on
 * a display whose black is above the shot's min: `a` the shot's average
 * above the display's black, `u` the black above the shot's min (none at 0
 * or below), `c` the display's peak above its black. Interpolated in its
 * table (dvcurve_table.h), held at the table's ends, at most `u`. */
static double dv_lift(double a, double u, double c)
{
	if (u <= 0)
		return 0;
	double fa = fmin(fmax((a - DVC_LA0) / DVC_LAS, 0), DVC_NLA - 1);
	double fu = fmin(fmax(u / DVC_LUS, 0), DVC_NLU - 1);
	double fc = fmin(fmax((c - DVC_LC0) / DVC_LCS, 0), DVC_NLC - 1);
	int i = (int)fmin(fa, DVC_NLA - 2), j = (int)fmin(fu, DVC_NLU - 2), k = (int)fmin(fc, DVC_NLC - 2);
	double wa = fa - i, wu = fu - j, wc = fc - k, v[2];

	for (int n = 0; n < 2; n++) {
		const uint16_t *r0 = DVC_L[k + n][j], *r1 = DVC_L[k + n][j + 1];
		double d0 = r0[i] + (r0[i + 1] - r0[i]) * wa, d1 = r1[i] + (r1[i + 1] - r1[i]) * wa;

		v[n] = d0 + (d1 - d0) * wu;
	}
	return fmin(fmax((v[0] + (v[1] - v[0]) * wc) / DVC_Q, 0), u);
}

/* Dolby's own curve for a standard Dolby Vision shot (CM v2.9, and 4.0
 * with its own trims). Three anchors in
 * PQ (a 12-bit code / 4096), joined by two Hermite segments, straight
 * beyond them:
 *   x1, x2, x3 = the shot's min, average and max (its level 1), as they are;
 *   y2 = x2 less the mid-tone offset (dv_mid_offset: the highlights' pull, at
 *   most what x3 is above the display's peak) plus the lift of a dark shot
 *   (dv_lift);
 *   y3 = y2 + (x3 - x2), at most the display's peak;
 *   y1 = y2 - (x2 - x1), at least the display's black;
 *   slopes ((y2 - y1) / (x2 - x1))^2, 1 - (x2 - y2), ((y3 - y2) / (x3 - x2))^2.
 * A 4.0 film's mid contrast (trim_mid) is added to the middle slope.
 * A film's max can be far below its picture's: lines of light a few pixels
 * wide do not show in it, and all of the picture above it comes out white.
 * DV_TOP_PCT of the picture is the level taken for it, below.
 * So a shot inside the display's range is shown as it is. Brightness and Dark
 * Scene Boost scale the anchors as they scale libplacebo's peak and average:
 * kx for the min and average, kmax for the max. */
static void dv_curve(const struct opts *o, double kx, double kmax, struct curve *cv)
{
	double *x = cv->x, *y = cv->y, *s = cv->s;
	double black = nits_to_pq(fmax(o->display_black, 0)), top = nits_to_pq(o->display_peak);

	x[2] = nits_to_pq(fmin(pq_to_nits(o->dvc[1] / 4096) * kmax, 10000));
	x[1] = nits_to_pq(pq_to_nits(o->dvc[2] / 4096) * kx);
	x[0] = nits_to_pq(pq_to_nits(o->dvc[0] / 4096) * kx);
	/* figures out of order (not seen from a film): kept apart */
	x[2] = fmax(x[2], 3e-4);
	x[1] = fmin(fmax(x[1], 2e-4), x[2] - 1e-4);
	x[0] = fmin(fmax(x[0], 0), x[1] - 1e-4);
	cv->dv = 1;
	/* Dolby Vision Highlights, From the Picture (dv_over): the top anchor at the
	 * picture's own bright level when that is above the shot's max. The
	 * mid-tone offset is still from the film's figures, so the shot's average
	 * stays where Dolby's mapping puts it; what comes down is the part
	 * between the average and the max, to leave room below white for what
	 * the film's figure left out. */
	double xfilm = x[2];
	if (o->dv_over > 0)
		x[2] = fmax(x[2], nits_to_pq(fmin(pq_to_nits(o->dv_over) * kmax, 10000)));
	y[1] = x[1] - dv_mid_offset((x[1] - black) * 4096, (xfilm - top) * 4096, (top - black) * 4096) / 4096
		    + dv_lift((x[1] - black) * 4096, (black - x[0]) * 4096, (top - black) * 4096) / 4096;
	y[2] = fmin(y[1] + (x[2] - x[1]), top);
	y[0] = fmax(y[1] - (x[1] - x[0]), black);
	s[0] = pow((y[1] - y[0]) / (x[1] - x[0]), 2);
	s[1] = 1 - (x[1] - y[1]) + o->trim_mid;
	s[2] = pow((y[2] - y[1]) / (x[2] - x[1]), 2);
}

/* Dolby's curve (dv_curve) at `x` (PQ), PQ out. Above the shot's max (a clip
 * trim can put that below the picture's) it goes on past the display's peak:
 * a trim comes before the limit (curve_sample). */
static double dv_sample(const struct curve *cv, double x)
{
	const double *X = cv->x, *Y = cv->y, *S = cv->s;
	double y;

	if (x <= X[0]) {
		y = Y[0] + S[0] * (x - X[0]);
	} else if (x >= X[2]) {
		y = Y[2] + S[2] * (x - X[2]);
	} else {
		int g = x > X[1];
		double xa = X[g], xb = X[g + 1], ya = Y[g], yb = Y[g + 1], ma = S[g], mb = S[g + 1];
		double h = xb - xa, t = (x - xa) / h, t2 = t * t, t3 = t2 * t;

		y = ya * (2 * t3 - 3 * t2 + 1) + h * (t - 2 * t2 + t3) * ma +
		    yb * (3 * t2 - 2 * t3) + h * (t3 - t2) * mb;
	}
	return fmin(fmax(y, 0), 1);
}

/* The curve for a source peak (nits) and average (PQ). Brightness is exposure
 * before the curve: the callers sample it at nits x 2^EV, and the peak and
 * average it is made for are scaled the same, so the curve still ends at the
 * scene's peak (brighter: the highlights are compressed more, none clip).
 * A standard Dolby Vision shot with dv_curve: Dolby's own curve (dv_curve). */
static void curve_params(const struct opts *o, const struct pl_tone_map_function *fn,
			 double src_peak, double avg_pq, struct curve *out)
{
	/* The boost never takes the peak above the display's (dark_boost_ev): the
	 * peak given may be the floor, above the scene's own. */
	double ref = o->ref_peak > 0 ? o->ref_peak : o->display_peak;
	double peak = src_peak * pow(2, o->boost_ev);
	if (o->boost_ev > 0)
		peak = fmin(peak, fmax(ref, src_peak));
	peak *= pow(2, o->brightness_ev);
	struct pl_tone_map_params p = {
		.function = fn,
		.constants = { PL_TONE_MAP_CONSTANTS
			.knee_adaptation = (float)o->knee, .spline_contrast = (float)o->contrast,
			.knee_default = (float)o->knee_default, .knee_minimum = (float)o->knee_min,
			.knee_maximum = (float)o->knee_max, .slope_tuning = (float)o->slope_tuning,
			.reinhard_contrast = (float)o->contrast, .knee_offset = (float)o->knee_offset,
			.linear_knee = (float)o->linear_knee, .slope_offset = (float)o->slope_offset },
		.input_scaling = PL_HDR_NITS,
		.output_scaling = PL_HDR_NITS,
		.input_min = 0,
		.input_max = fmax(fmin(peak, 10000), o->display_peak),
		.input_avg = fmin(pq_to_nits(avg_pq) * expo_of(o), 10000),
		/* Shadow Depth: the curve ends lower than the display's black, so
		 * its shadows are lifted less (not at all at 1); the output curve
		 * still takes the display's whole black off (build_oe), so what
		 * comes out dark enough to see is as bright as it was asked to be */
		.output_min = o->display_black * (1 - o->shadow_depth),
		.output_max = o->display_peak,
	};
	if (o->hpc[0] >= 1 && o->hpc[1] > 0 && film_fn()) {
		/* The film's own curve for the scene (frame_hpc), whatever curve
		 * the settings name: libplacebo's ST 2094-40 takes it in place of
		 * the one it makes itself, and adapts it to a display dimmer or
		 * brighter than the one it was made for. Its input runs to the
		 * scene's peak. */
		p.function = film_fn();
		p.hdr.ootf.target_luma = (float)o->hpc[1];
		p.hdr.ootf.knee_x = (float)o->hpc[2];
		p.hdr.ootf.knee_y = (float)o->hpc[3];
		p.hdr.ootf.num_anchors = (uint8_t)o->hpc[0];
		for (int i = 0; i < (int)o->hpc[0] && i < 9; i++)
			p.hdr.ootf.anchors[i] = (float)o->hpc[4 + i];
	} else if (o->hp_plain > 0 && film_fn()) {
		/* An HDR10+ scene that sends no curve (hp_curve 2): the same form,
		 * the knee and roll-off libplacebo's ST 2094-40 makes from the
		 * scene's peak and average, whatever curve the settings name. */
		p.function = film_fn();
	}
	pl_tone_map_params_infer(&p);
	memset(out, 0, sizeof(*out));
	out->p = p;
	if (o->dv_curve > 0 && o->dvc[1] > 0 && o->hpc[0] < 1)
		dv_curve(o, expo_of(o), peak / src_peak, out);
}

/* Shadow Lift: the output for `nits` of input raised by shadow_lift stops
 * below SHADOW_FULL nits of input, by less up to SHADOW_TOP and not above
 * it (measured from display black; the curve stays increasing: at one stop
 * its slope there is never below a third of what it was). */
#define SHADOW_FULL 1.0
/* A display's black above zero lifts the curve's shadows: the curve maps
 * into the display's range from its black up, and with black at 0.005 nits
 * bt2390 gives 1.5 times the input at 0.1 nits and 2.4 times at 0.014, for
 * any source peak, average and display peak (with black 0: none; the spline's
 * lift changes with the scene, below). The gains
 * never reached that (output_scale took the settings' own lifts alone;
 * measured on the Cube 2026-12-15: with room the picture came out 1.5 of
 * 255 code values brighter below code 16). The room for it: the curve
 * without the settings' lifts over its input, at most, from ten times the
 * display's black up (at least 0.01 nits; below, the lift grows without
 * end and stays cut at what the gains reach), at most CURVE_ROOM_MAX. It
 * is the settings' alone, so it changes only when they do. */
#define CURVE_ROOM_MAX 2.0
static int dv_input;		/* the pictures now are mapped with Dolby's own curve (dv_room_frame) */
static double curve_sample(const struct opts *o, const struct curve *p, double nits);
static void curve_room_set(const struct opts *o)
{
	const struct pl_tone_map_function *fn = pl_find_tone_map_function(o->curve);
	struct curve p;
	struct opts ob = *o;
	double room = 1, from = fmax(10 * fmax(o->display_black, 0), 0.01);

	curve_room = 1;
	if (!fn || o->display_black <= 0)
		return;
	ob.brightness_ev = 0; ob.boost_ev = 0; ob.dark_boost = 0; ob.shadow_lift = 0;
	ob.trim_s = 1; ob.trim_o = 0; ob.trim_p = 1; ob.trim_mid = 0;
	memset(ob.hpc, 0, sizeof(ob.hpc));	/* a frame's own curve is not a setting */
	ob.hp_plain = 0;
	memset(ob.dvc, 0, sizeof(ob.dvc));
	/* (an HDR10+ scene's own curve has its own room: hp_room_frame) */
	/* The lift is not the same for every scene with every curve: the
	 * spline's is largest for a scene that fits the display (1.5 times its
	 * input at 0.1 nits on a 200-nit display, 1.1 for a scene of 1000 nits),
	 * and room for the one scene left the other 14 % dark there (2026-12-25).
	 * So the most over scenes that fit, of 1000 and of 4000 nits, dark and
	 * mid-toned. */
	{
		static const double peaks[3] = { 0, 1000, 4000 }, avgs[2] = { 1, 10 };

		for (int k = 0; k < 3; k++)
			for (int a = 0; a < 2; a++) {
				curve_params(&ob, fn, peaks[k] > 0 ? peaks[k] : o->display_peak, nits_to_pq(avgs[a]), &p);
				for (int i = 1; i < VP_TM_POINTS; i++)
					if (x_nits[i] >= from && x_nits[i] <= o->display_peak / 4)
						room = fmax(room, curve_sample(&ob, &p, x_nits[i]) / x_nits[i]);
			}
	}
	if (dv_input) {
		/* The picture is mapped with Dolby's own curve (dv_room_frame): the
		 * room is that curve's, so the settings' curve, which it replaces,
		 * has no say in its shadows. Whatever the shot, it lifts the dark
		 * end by the display's black: two shots stand for all (a dark one,
		 * a bright one). */
		static const double shot[2][3] = { { 0, 3079, 819 }, { 0, 3696, 2048 } };

		room = 1;
		for (int k = 0; k < 2; k++) {
			memcpy(ob.dvc, shot[k], sizeof(ob.dvc));
			curve_params(&ob, fn, 1000, nits_to_pq(10), &p);
			for (int i = 1; i < VP_TM_POINTS; i++)
				if (x_nits[i] >= from && x_nits[i] <= o->display_peak / 4)
					room = fmax(room, curve_sample(&ob, &p, x_nits[i]) / x_nits[i]);
		}
	}
	curve_room = fmin(CURVE_ROOM_MAX, room);
}

/* The room for an HDR10+ film's own curves (hp_room), from each frame as it
 * leaves hpr with the figures that belong to it. One room for the whole
 * film, the most there is (CURVE_ROOM_MAX): the output curve changes with
 * the room at once, while the frames on the screen still have gains made for
 * the old one, so a room that followed each scene's need flashed about a
 * second before every scene that changed it (seen on a film, 2026-12-17).
 * It begins with the film's first scene that sends a curve (or is given one
 * of the form, hp_curve 2) and ends HP_ROOM_HOLD frames after the film's
 * figures stop. 1: it changed, the output curve and the gains are to be made
 * for the new scale. */
#define HP_ROOM_HOLD 240
static int hp_room_frame(const struct opts *o, const struct vp_tm_frame *f)
{
	static unsigned idle;
	double c[HPC_N];
	int figures = o->hp_curve > 0 && (f->hp.flags & VP_TM_HP_VALID);

	frame_hpc(o, f, c);
	if (figures && (c[0] >= 1 || o->hp_curve >= 2) && hp_room <= 0) {
		hp_room = CURVE_ROOM_MAX;
		idle = 0;
		return 1;
	}
	if (figures || hp_room <= 0)
		idle = 0;
	else if (++idle >= HP_ROOM_HOLD) {
		hp_room = 0;
		idle = 0;
		return 1;
	}
	return 0;
}

/* Whether the pictures are mapped with Dolby's own curve, for the room
 * (curve_room_set): at once when a frame is, and not until DV_ROOM_HOLD
 * frames have not been. Every record is looked at, but only the frames shown
 * are counted: with the look-ahead each frame comes twice, captured and
 * shown, and the hold was half as long. 1: it changed, the output curve and
 * the gains are to be made for the new scale. */
#define DV_ROOM_HOLD 240
static int dv_room_frame(const struct opts *o, const struct vp_tm_frame *f)
{
	static unsigned idle;
	double c[3];

	frame_dvc(o, f, c);
	if (c[1] > 0) {
		idle = 0;
		if (dv_input)
			return 0;
		dv_input = 1;
		return 1;
	}
	if (!dv_input || f->kind != VP_TM_SHOWN || ++idle < DV_ROOM_HOLD)
		return 0;
	dv_input = 0;
	idle = 0;
	return 1;
}

/* The trim alone, on an output of `y` nits (curve_sample). */
static double trimmed(const struct opts *o, const double t[TRIM_N], double y)
{
	double lo = 0, range = 1, x = nits_to_pq(fmax(y, 0));

	if (t[6] > 0) {			/* a 4.0 film's */
		lo = nits_to_pq(fmax(o->display_black, 0));
		range = nits_to_pq(o->display_peak) - lo;
	}
	x = (x - lo) / range * t[0] + t[1];
	x = lo + range * (x > 0 ? pow(fmin(x, 1), t[2]) : 0);
	return fmin(o->display_peak, fmax(fmax(o->display_black, 0), pq_to_nits(x)));
}

/* A trim can ask for more light in the shadows than the gain LUT reaches
 * (output_scale: 64x, already used up by a display below 157 nits; measured
 * on the Cube 2026-12-15, the picture below 2 nits was left as it was). How
 * many times the output this trim lifts it at most, from 1/10000 of the
 * display's peak up (the lift keeps growing toward black), at most
 * TRIM_ROOM_MAX: the output scale keeps that much room (lift_of). Each time
 * the room halves the precision of the gains at the top of the input range,
 * so it is kept only for the trim in hand. */
#define TRIM_ROOM_MAX 4.0
static double trim_need(const struct opts *o, const double t[TRIM_N])
{
	double need = 1;

	if (t[0] == 1 && t[1] == 0 && t[2] == 1)
		return 1;
	/* (not below the display's black: trimmed() never gives less than that,
	 * so an output under it read as lifted, by black over itself, and a
	 * trim that only darkens asked for room: 2x on a 140-nit display with
	 * black at 0.02, kept for the whole film) */
	for (double y = fmax(o->display_peak / 10000, o->display_black); y < o->display_peak; y *= 1.25)
		need = fmax(need, trimmed(o, t, y) / y);
	/* in steps, so trims that differ a little share one output curve */
	return fmin(TRIM_ROOM_MAX, pow(2, ceil(log2(need) * 4 - 1e-9) / 4));
}

/* The room for this frame's trim: it grows at once (the look-ahead sees the
 * frame before it is shown) and is given up when the settings change or no
 * frame has carried a trim for TRIM_ROOM_HOLD frames shown (counted as
 * dv_room_frame counts; so it is the most any shot of the film so far has
 * needed). 1: the room changed, the output curve and the gains are to be
 * made for the new scale. */
#define TRIM_ROOM_HOLD 240
static double trim_last[TRIM_N] = { 1, 0, 1, 1 };
static int trim_room_frame(const struct opts *o, const struct vp_tm_frame *f)
{
	static unsigned idle;
	double need;

	frame_trim(o, f, trim_last);
	need = trim_need(o, trim_last);
	if (need > trim_room) {
		trim_room = need;
		idle = 0;
		return 1;
	}
	/* (kept while the film's frames carry trims at all, whatever each needs: a
	 * room given up and taken again from shot to shot changed the output
	 * curve under the frames on the screen each time, as hp_room_frame says) */
	if (need >= trim_room || (o->dv_trim > 0 && trims_of(f)))
		idle = 0;
	else if (f->kind == VP_TM_SHOWN && ++idle >= TRIM_ROOM_HOLD) {
		trim_room = need;
		idle = 0;
		return 1;
	}
	return 0;
}

#define SHADOW_TOP 5.0
static double lifted(const struct opts *o, double nits, double y)
{
	if (o->shadow_lift <= 0 || nits >= SHADOW_TOP || y <= o->display_black)
		return y;
	double w = nits <= SHADOW_FULL ? 1 : 1 - smoothstep(log(SHADOW_FULL), log(SHADOW_TOP), log(nits));
	return fmin(o->display_peak, o->display_black + (y - o->display_black) * pow(2, o->shadow_lift * w));
}

/* The curve `p` (curve_params) at `nits` of input before any trim: exposure,
 * the tone curve, Shadow Lift. Output in nits; Dolby's curve may be above the
 * display's peak here (dv_sample). */
static double curve_untrimmed(const struct opts *o, const struct curve *p, double nits)
{
	double in = fmin(nits * expo_of(o), 10000);

	return lifted(o, nits, p->dv ? pq_to_nits(dv_sample(p, nits_to_pq(in))) :
				 pl_tone_map_sample((float)in, &p->p));
}

/* The curve `p` (curve_params) at `nits` of input: exposure, the tone curve,
 * Shadow Lift, the picture's trim. Output in nits. */
static double curve_sample(const struct opts *o, const struct curve *p, double nits)
{
	double y = curve_untrimmed(o, p, nits);

	if (o->trim_s != 1 || o->trim_o != 0 || o->trim_p != 1) {
		/* The picture's trim (dv_trim): slope, offset and power on the
		 * output's PQ value itself (0 to 1, as Dolby's own curve applies
		 * them under CM v2.9; a 4.0 film's: on its place in the display's
		 * range): (x * slope + offset) ^ power, kept within the display's
		 * range. */
		double t[TRIM_N] = { o->trim_s, o->trim_o, o->trim_p, 1, 0, 0, o->trim_own };

		y = trimmed(o, t, y);
	}
	return p->dv ? fmin(y, o->display_peak) : y;
}

/* The curve's output for `nits` of input (after Brightness), as a share of
 * display white: a frame's brightest output is this at its peak (light
 * modulation: the light can come down to it, plan R-L). */
static double curve_out(const struct opts *o, const struct pl_tone_map_function *fn,
			double src_peak, double avg_pq, double nits)
{
	struct curve p;
	curve_params(o, fn, src_peak, avg_pq, &p);
	double y = curve_sample(o, &p, nits);
	return fmin(1, fmax(0, y / o->display_peak));
}

/* Light modulation's level for a frame: the curve's output at the frame's
 * light_percentile (the pixels above it are compressed, not given light);
 * -1 when light_percentile is 0. */
static double frame_level(const struct opts *o, const struct pl_tone_map_function *fn,
			  double src_peak, double avg_pq, const struct vp_tm_frame *f)
{
	const uint32_t *h = hist_of(o, f);
	double pk, avg, act;
	double raw;
	if (o->light_max_area > 0 && o->light_strength > 0) {
		/* Max Compressed Area and Strength: the lowest level at which at most
		 * light_max_area % of the frame is above it, and their compression
		 * (each pixel's stops lost, log2 of its output over the level, summed
		 * over the frame) is at most light_strength % of the frame x stops.
		 * A few bright pixels may lose a lot; a large bright area is kept. */
		struct curve p;
		double y[VP_TM_BINS], total = 0;
		curve_params(o, fn, src_peak, avg_pq, &p);
		for (int i = 0; i < VP_TM_BINS; i++) {
			total += h[i];
			/* the bin's top edge: no pixel in it is brighter */
			double nits = pq_to_nits((i + 1.0) / VP_TM_BINS);
			y[i] = h[i] ? fmin(1, fmax(0, curve_sample(o, &p, nits) / o->display_peak)) : 0;
		}
		if (total <= 0)
			return -1;
		double lo = 1e-3, hi = 1;		/* area and loss fall as the level rises */
		for (int k = 0; k < 40; k++) {
			double mid = sqrt(lo * hi), area = 0, loss = 0;
			for (int i = 1; i < VP_TM_BINS; i++)	/* bin 0: black */
				if (h[i] && y[i] > mid) {
					area += h[i];
					loss += h[i] * log2(y[i] / mid);
				}
			if (100 * area / total > o->light_max_area || 100 * loss / total > o->light_strength)
				lo = mid;
			else
				hi = mid;
		}
		return hi;
	}
	if (o->light_percentile <= 0 || !measure(h, o->light_percentile, 0, &pk, &avg, &act, &raw))
		return -1;
	return curve_out(o, fn, src_peak, avg_pq, pq_to_nits(raw));
}

/* Replay with light_bins: the frame's pixels by output, `,"n":total,"yb":[[count,
 * output],...]` for the lit bins (output at the bin's top edge, share of white),
 * so a level's compressed area and loss can be counted afterwards. */
static void frame_bins(FILE *j, const struct opts *o, const struct pl_tone_map_function *fn,
		       double src_peak, double avg_pq, const struct vp_tm_frame *f)
{
	const uint32_t *h = hist_of(o, f);
	struct curve p;
	double total = 0;
	int first = 1;
	if (o->light_bins <= 0 || !fn)
		return;
	curve_params(o, fn, src_peak, avg_pq, &p);
	for (int i = 0; i < VP_TM_BINS; i++)
		total += h[i];
	fprintf(j, ",\"n\":%.0f,\"yb\":[", total);
	for (int i = 1; i < VP_TM_BINS; i++) {
		if (!h[i])
			continue;
		double nits = pq_to_nits((i + 1.0) / VP_TM_BINS);
		double y = fmin(1, fmax(0, curve_sample(o, &p, nits) / o->display_peak));
		fprintf(j, "%s[%u,%.4f]", first ? "" : ",", h[i], y);
		first = 0;
	}
	fprintf(j, "]");
}

static void make_curve(const struct opts *o, const struct pl_tone_map_function *fn, double out_scale,
		       double src_peak, double avg_pq, uint32_t frame, struct vp_tm_curve *c)
{
	struct curve p;
	curve_params(o, fn, src_peak, avg_pq, &p);

	/* Brightness: the input scaled by 2^EV before the curve (curve_params). */
	c->version = VP_TM_VERSION;
	c->frame = frame;
	c->seq = 0;
	c->flags = 0;
	c->sat = (uint32_t)lround(fmin(VP_TM_SAT_MAX, fmax(VP_TM_SAT_MIN, o->trim_sat * VP_TM_SAT_ONE)));
	for (int i = 1; i < VP_TM_POINTS; i++) {
		double y = curve_sample(o, &p, x_nits[i]);

		if (hp_room > 0)
			/* An HDR10+ film sending its own curves: a scene with one is
			 * held to what the gains reach with the room its curves need,
			 * a scene without to the settings' curve's, whichever the
			 * output scale was made for (a scene given a curve of the film's
			 * form, hp_curve 2, counts as one with its own). So the settings' curve has no say
			 * in the shadows of a scene it does not map, and a scene it
			 * does map is the picture an HDR10 film gets. */
			y = fmin(y, x_nits[i] * VP_TM_GAIN_MAX / VP_TM_GAIN_ONE *
				    (o->hpc[0] >= 1 || o->hp_plain > 0 ? hp_own_scale : hp_set_scale) * o->display_peak / 10000);
		if (trim_room > 1) {
			/* Room kept for a trim (trim_room_frame) is the trim's alone:
			 * the curve under it is held to what the gains reach without
			 * that room, so the picture with the trim is the picture
			 * without it, trimmed, and nothing else changes in the
			 * shadows (where the curve asks for more than the gains reach
			 * on any display: bt2390 at 0.01 nits, 2.8 times its input).
			 * The trim comes before the display's limit, as in curve_sample:
			 * limited first, Dolby's curve above a shot's max (a clip trim
			 * puts that below the picture's) stopped at the trimmed peak,
			 * 116 nits of 200 for a slope of 0.9, where the same shot
			 * without the room reached white. */
			double t[TRIM_N] = { o->trim_s, o->trim_o, o->trim_p, 1, 0, 0, o->trim_own };

			y = fmin(curve_untrimmed(o, &p, x_nits[i]),
				 x_nits[i] * VP_TM_GAIN_MAX / VP_TM_GAIN_ONE * trim_base_scale * o->display_peak / 10000);
			if (t[0] != 1 || t[1] != 0 || t[2] != 1)
				y = trimmed(o, t, y);
			else if (p.dv)
				y = fmin(y, o->display_peak);
		}
		double g = y / o->display_peak / out_scale * 10000 / x_nits[i] * VP_TM_GAIN_ONE;
		/* a whole number: at white, the next one up (the output curve stops at
		 * white), so every point at white is exactly white */
		g = y >= o->display_peak * (1 - 1e-3) ? ceil(g) : (double)lround(g);
		c->gain[i] = (uint32_t)fmin(fmax(g, o->gain_min), VP_TM_GAIN_MAX);
	}
	c->gain[0] = c->gain[1];
}

/* ---- look-ahead ---------------------------------------------------------------
 *
 * Frames are measured as they are captured and shown `lookahead` (N) frames
 * later, so the curve for frame k is made knowing frames k-N..k+N. Each frame
 * entering the window is measured at once (peak, average, scene cut, by the
 * reactive engine). A frame leaving the window (to be shown) is given
 *   peak:    in PQ, p_j the frame's measured peak, the largest of
 *              its own, p_k;
 *              for a frame j up to N ahead: p_k + (p_j - p_k)(1 - d/(N+1))
 *              (d = j - k): the curve rises across the window, no step when a
 *              highlight enters it, to the highlight's level on its first
 *              frame;
 *              for a frame up to LA_MAX behind: p_j - s d: after a brighter
 *              frame it falls at slope s;
 *            never across a cut;
 *            each p_j is the frame's peak opened in time (LA_OPEN);
 *   average: the mean of the scene's frames within N either side.
 * s = LA_RAMP_PQ / (smoothing * LA_FALL): a fall of LA_RAMP_PQ (about 1000
 * to 200 nits) takes LA_FALL times the Smoothing setting's frames. With
 * lookahead 0 the reactive engine runs as before, Smoothing as it is.
 */
#define LA_RAMP_PQ 0.17
/* Every rise inside a shot is risen to across the window, a flare bursting
 * in too. Changing the curve on the flare's own frame instead (tried)
 * stepped the whole picture in one frame where the flare covered only part
 * of it. */
/* A frame's peak as the look-ahead takes it: the most that it and its
 * neighbours all reach over LA_OPEN frames in a row (a morphological opening
 * in time). A spark, a muzzle flash, a glint lasting one or two frames is no
 * longer risen to across the window and fallen from after it, which
 * dimmed the picture for over a second each time. Those frames show
 * their spark clipped instead. */
#define LA_OPEN 3
/* A fall inside a scene is this much slower than the Smoothing setting's (the
 * reacting engine's). The look-ahead knows where the cuts are, so a shot can
 * keep its look: after a highlight leaves, the picture brightens back over
 * several seconds, not one, where a faster fall was pumping. Not "never
 * fall": a film in one long take would keep a flare's dimming for
 * minutes. */
#define LA_FALL 8

struct la_frame {
	struct vp_tm_frame f;
	struct step st;
	unsigned int scene;		/* counts cuts */
	unsigned int seg;		/* counts gaps (step.gap): the frames either side are not compared */
	double lvl;			/* light modulation: the level this frame needs */
};

struct la {
	struct engine e;
	struct la_frame w[LA_MAX];	/* queued: captured, not shown yet */
	unsigned int head, count;
	struct la_frame past[LA_MAX];	/* the last shown, newest first */
	unsigned int past_count;
	unsigned int dec;		/* the window's first `dec` frames have their cut decided (la_decide) */
	unsigned int seg;
	unsigned int scene;
	double fall_pk, fall_rk;
	double under;			/* what the capture reads the scene's peak short by (la_shown), PQ */
	unsigned int under_scene;	/* ... the scene it was measured in */
	int under_on;
	double under_base;		/* ... and by what the film's frames so far have been, for a scene not yet counted */
	double over;			/* a Dolby Vision shot's picture's bright level (step.dv_pic), as found at its first frame, PQ */
	unsigned int over_scene;	/* ... the scene it is of */
	int over_on;
	double past_op, past_op_r;	/* the last frame out: its opened peak, not floored */	/* the fall after the scene's earlier peaks, at the last frame out (-1: none) */
};

static void la_reset(struct la *la)
{
	memset(la, 0, sizeof(*la));
	la->e.s_peak = -1;
	la->e.defer = 1;
}

/* ---- picture cuts, decided knowing the frames after -----------------------
 *
 * With the frames after a frame captured, its cut is decided from them as
 * well as from the frames before, on the picture's zones (VP_TM_ZONES: the
 * picture in 16 x 9, each zone's mean brightness, from the module) as well as
 * its histogram. One frame against the one before (PICTURE_CUT) cannot tell a
 * cut from a fast pan, an explosion or a flare, nor see a cut between two
 * shots alike in brightness: inside a shot the zones change little frame to
 * frame, or change as much on the frames either side (motion); at a cut the
 * frames before are far from the frames after, more than they move among
 * themselves, and the picture does not come back.
 *
 * zd(a, b): the zones' mean difference, in histogram bins (128 to the PQ
 * range). Frame k is a cut when the zones moved (zd(k-1, k) LA_ZD or more,
 * LA_SPREAD of the zones by more than LA_ZONE_MOVED: not a subtitle, not one
 * figure moving) and the histogram did (LA_FAR), and
 *   A, a cut: every pair across k (k-2, k-1 to k, k+1) LA_RATIO times as far
 *     as the frames on either side are from each other (k-2 to k-1, k to
 *     k+1), and the frames after not back to the one before (a flash: every
 *     one of k+1..k+3 LA_BACK of the step or more from k-1); or
 *   B, a cut through one passing frame (a dark frame, a blur): k-2 to k
 *     LA_RATIO times as far as k-3 to k-2 and k to k+1, the frames after not
 *     back, and the picture's layout changed (the zones' correlation, k-2 to
 *     k, under LA_B_CORR: light changing inside a shot keeps its layout); or
 *   C, a cut into motion: k-1 to k LA_C_RATIO times as far as the steady
 *     frames before (k-3 to k-1), the histogram at least PICTURE_CUT, and
 *     the frames after never nearer than LA_C_BACK of the step.
 * PICTURE_CUT alone misses cuts between shots of like histograms (the curve
 * eased from one to the other: pumping) and cuts beside fast motion.
 *
 * A frame is decided once LA_CUT_AHEAD frames after it are captured, when
 * the frames LA_CUT_AHEAD either side are there, of one stretch (no gap
 * between) and with zones. A frame without them (the first after a gap, a
 * window too short, an older module) takes PICTURE_CUT's test. A cut makes
 * the frames from it on a new scene in the window. Gaps and the picture's
 * own metadata (a Dolby Vision shot, an HDR10+ scene) cut at once, as
 * before. */
#define LA_CUT_AHEAD 3
#define LA_ZD 5.0
#define LA_SPREAD 0.4
#define LA_ZONE_MOVED 4.0
#define LA_FAR 0.08
#define LA_RATIO 2.2
#define LA_FLOOR 0.5		/* zd at least this as the motion measured against (grain, noise) */
#define LA_BACK 0.5
#define LA_B_CORR 0.3
#define LA_C_RATIO 3.0
#define LA_C_BACK 0.8

/* Frame d of the window (d < 0: -d - 1 frames already shown); NULL if not there. */
static const struct la_frame *la_at(const struct la *la, int d)
{
	if (d >= 0)
		return (unsigned int)d < la->count ? &la->w[(la->head + d) % LA_MAX] : NULL;
	return (unsigned int)-d <= la->past_count ? &la->past[-d - 1] : NULL;
}

static double zone_dist(const struct la_frame *a, const struct la_frame *b)
{
	double d = 0;

	for (int i = 0; i < VP_TM_ZONES; i++)
		d += abs((int)a->f.zone[i] - (int)b->f.zone[i]);
	return d / VP_TM_ZONES / VP_TM_ZONE_ONE;
}

static double zone_spread(const struct la_frame *a, const struct la_frame *b)
{
	int n = 0;

	for (int i = 0; i < VP_TM_ZONES; i++)
		n += abs((int)a->f.zone[i] - (int)b->f.zone[i]) > LA_ZONE_MOVED * VP_TM_ZONE_ONE;
	return (double)n / VP_TM_ZONES;
}

/* The two pictures' layouts alike: the zones' correlation (1: the same, scaled). */
static double zone_corr(const struct la_frame *a, const struct la_frame *b)
{
	double ma = 0, mb = 0, ab = 0, aa = 0, bb = 0;

	for (int i = 0; i < VP_TM_ZONES; i++) {
		ma += a->f.zone[i];
		mb += b->f.zone[i];
	}
	ma /= VP_TM_ZONES;
	mb /= VP_TM_ZONES;
	for (int i = 0; i < VP_TM_ZONES; i++) {
		double x = a->f.zone[i] - ma, y = b->f.zone[i] - mb;

		ab += x * y;
		aa += x * x;
		bb += y * y;
	}
	return aa > 0 && bb > 0 ? ab / sqrt(aa * bb) : 1;
}

/* Frame d a cut (la_decide's tests); -1: cannot tell (frames missing). */
static int la_cut_test(const struct la *la, int d)
{
	const struct la_frame *x[2 * LA_CUT_AHEAD + 1];	/* d-3 .. d+3 */
	const struct la_frame *k;

	for (int i = 0; i <= 2 * LA_CUT_AHEAD; i++) {
		x[i] = la_at(la, d + i - LA_CUT_AHEAD);
		if (!x[i] || !has_zones(&x[i]->f) || x[i]->seg != x[0]->seg)
			return -1;
	}
#define X(o) x[LA_CUT_AHEAD + (o)]
	k = X(0);
	double zd = zone_dist(X(-1), k);
	double far = hist_far(X(-1)->f.hist, k->f.hist);

	if (zd < LA_ZD || zone_spread(X(-1), k) < LA_SPREAD || far < LA_FAR)
		return 0;
	double next = zone_dist(k, X(1)), back = INFINITY;

	for (int m = 1; m <= LA_CUT_AHEAD; m++)
		back = fmin(back, zone_dist(X(-1), X(m)));
	/* A */
	double cross = fmin(fmin(zd, zone_dist(X(-2), k)), fmin(zone_dist(X(-1), X(1)), zone_dist(X(-2), X(1))));
	double within = fmax(fmax(zone_dist(X(-2), X(-1)), next), LA_FLOOR);

	if (cross >= LA_RATIO * within && back >= LA_BACK * zd)
		return 1;
	/* B */
	double x2 = zone_dist(X(-2), k), back2 = x2;

	for (int m = 1; m <= LA_CUT_AHEAD; m++)
		back2 = fmin(back2, zone_dist(X(-2), X(m)));
	within = fmax(fmax(zone_dist(X(-3), X(-2)), next), LA_FLOOR);
	if (x2 >= LA_ZD && x2 >= LA_RATIO * within && zd >= LA_RATIO * next &&
	    back2 >= LA_BACK * x2 && zone_corr(X(-2), k) < LA_B_CORR)
		return 1;
	/* C */
	within = fmax(fmax(zone_dist(X(-2), X(-1)), zone_dist(X(-3), X(-2))), LA_FLOOR);
	if (far >= PICTURE_CUT && zd >= LA_C_RATIO * within && back >= LA_C_BACK * zd)
		return 1;
#undef X
	return 0;
}

/* Frame d's picture cut decided: by la_cut_test, or when it cannot tell, by
 * PICTURE_CUT's (step.pic_cut). A cut: the frames from d on a new scene. */
static void la_decide(struct la *la, const struct opts *o, unsigned int d)
{
	struct la_frame *x = &la->w[(la->head + d) % LA_MAX];

	if (x->st.gap || x->st.meta_scenes || o->scene_low <= 0 || o->scene_high <= 0)
		return;			/* cut already, the metadata's scenes, or Scene Cut off */
	if (!has_zones(&x->f))
		return;			/* the engine decided (not deferred) */
	int c = la_cut_test(la, (int)d);

	if (c < 0)
		c = x->st.pic_cut;
	if (!c)
		return;
	x->st.cut = x->st.la_break = 1;
	for (unsigned int i = d; i < la->count; i++)
		la->w[(la->head + i) % LA_MAX].scene++;
	la->scene++;
}

/* Frame d's picture cut is la_decide's to find, and not found yet. */
static int la_undecided(const struct la *la, const struct opts *o, unsigned int d)
{
	const struct la_frame *x = &la->w[(la->head + d) % LA_MAX];

	return d >= la->dec && has_zones(&x->f) && !x->st.gap && !x->st.meta_scenes &&
	       o->scene_low > 0 && o->scene_high > 0;
}

/* A captured frame into the window; 0 if empty (not measurable: dropped). */
static int la_push(struct la *la, const struct opts *o, const struct vp_tm_frame *f)
{
	struct la_frame *x = &la->w[(la->head + la->count) % LA_MAX];
	struct vp_tm_curve unused;

	if (la->count == LA_MAX)
		return 0;
	if (!engine_frame(&la->e, o, NULL, 1, f, &unused, &x->st))
		return 0;
	if (x->st.la_break)
		la->scene++;
	if (x->st.gap)
		la->seg++;
	x->f = *f;
	x->scene = la->scene;
	x->seg = la->seg;
	la->count++;
	while (la->dec + LA_CUT_AHEAD < la->count)
		la_decide(la, o, la->dec++);
	return 1;
}

/* Frame d of the window (d < 0: -d - 1 frames already shown), if there and in
 * `scene`: its peak (raw: not floored), PQ. */
static int la_peak_at(const struct la *la, int d, unsigned int scene, int raw, double *p)
{
	const struct la_frame *x;

	if (d >= 0) {
		if ((unsigned int)d >= la->count)
			return -1;		/* not captured yet */
		x = &la->w[(la->head + d) % LA_MAX];
	} else {
		if ((unsigned int)-d > la->past_count)
			return 0;
		x = &la->past[-d - 1];
	}
	if (x->scene != scene)
		return 0;
	*p = raw ? x->st.raw_peak_pq : x->st.peak_pq;
	return 1;
}

/* Frame d's peak opened in time: the largest, over each run of la_open frames
 * holding it, of the run's lowest. A run reaching into another scene, before
 * the frames kept or past the frames captured does not count: at the window's
 * far end a spike is judged by the run ending on it, not taken as it is (a
 * one-frame spike there brightened the curve 16% for a frame). */
static double la_opened(const struct la *la, const struct opts *o, int d, unsigned int scene, int raw)
{
	int k = (int)o->la_open;
	double own, best = -1;

	if (la_peak_at(la, d, scene, raw, &own) != 1)
		return 0;
	if (k <= 1)
		return own;
	for (int s = d - k + 1; s <= d; s++) {
		double m = own, p;
		int ok = 1;

		for (int j = s; j < s + k && ok; j++) {
			int r = la_peak_at(la, j, scene, raw, &p);

			if (r != 1)
				ok = 0;
			else
				m = fmin(m, p);
		}
		if (ok)
			best = fmax(best, m);
	}
	return best >= 0 ? best : own;
}

/* ---- the capture's peak against the picture shown ----------------------------
 *
 * A captured frame is measured on a small copy of it (capture.c: 960 x 540,
 * some 100000 samples), which reads the peak short where the bright parts
 * are thin: lines of light a few pixels wide are averaged with the dark
 * beside them when the copy is made. The curve is then made for a peak
 * under the picture's, and what is brighter comes out white.
 *
 * The chip's count comes with each frame shown, some frames after the frame
 * it is of (two, as a rule; not relied on: the count is
 * matched to the captured frame it is most like, of the LA_UNDER_LAG before
 * the frame shown, and to none when it is like none of them). What the
 * capture read short on that frame, in PQ, is taken for its scene: at once
 * when it is the scene's first, then with the Smoothing setting's filter. A
 * frame leaving the window in that scene has it added to its peak (la_pop),
 * within the frame's own limit (Source Peak Limit, an LLDV target). A
 * scene's first frames leave before any count of it has come: they get what
 * the film's frames so far have been short by (under_base). Not for a peak
 * that is the picture's metadata's own. */
#define LA_UNDER_LAG 4		/* frames a count may be behind the frame shown */
#define LA_UNDER_FAR 0.2	/* hist_far: a count this far from every candidate is of none of them */
#define LA_UNDER_MAX 0.08	/* PQ: the most believed (about 2x at 400 nits) */
#define LA_UNDER_BASE 0.02	/* the film's own figure moves this share toward each frame's */

static void la_shown(struct la *la, const struct opts *o, const struct vp_tm_frame *f)
{
	const struct la_frame *best = NULL;
	double bd = LA_UNDER_FAR, pk, avg, act, shown, cap;

	if (!f->seq)
		return;
	for (int d = -(int)la->past_count; d < (int)la->count; d++) {
		const struct la_frame *x = la_at(la, d);

		if (!x || !x->f.seq || f->seq - x->f.seq > LA_UNDER_LAG)	/* (a later frame: far above) */
			continue;
		double far = hist_far(f->hist, x->f.hist);

		if (far < bd) {
			bd = far;
			best = x;
		}
	}
	if (!best || best->st.peak_meta)
		return;
	if (!measure(f->hist, o->percentile, 0, &pk, &avg, &act, &shown) ||
	    !measure(best->f.hist, o->percentile, 0, &pk, &avg, &act, &cap))
		return;
	double obs = fmin(fmax(shown - cap, 0), LA_UNDER_MAX);

	la->under_base += LA_UNDER_BASE * (obs - la->under_base);
	if (!la->under_on || best->scene != la->under_scene) {
		if (la->under_on && (int)(best->scene - la->under_scene) < 0)
			return;			/* an earlier scene's frame */
		la->under_on = 1;
		la->under_scene = best->scene;
		la->under = obs;
		return;
	}
	/* (the counts differ from frame to frame: a figure that rose half the way
	 * to each moved the curve more inside shots and kept no more highlights
	 * than this) */
	la->under += (1 - exp(-1 / o->smoothing)) * (obs - la->under);
}

/* The oldest frame out of the window when more than `n` are queued (or any,
 * with flush): its peak (nits) and average (PQ) for the curve. */
static int la_pop(struct la *la, const struct opts *o, unsigned int n, int flush,
		  struct la_frame *out, double *peak_nits, double *avg_pq, double *raw_nits, double *over_pq)
{
	if (!la->count || (!flush && la->count <= n))
		return 0;
	/* leaving before the frames after it came: decided on what there is (with
	 * flush, every frame: no more are coming) */
	while (la->dec < (flush ? la->count : 1))
		la_decide(la, o, la->dec++);
	*out = la->w[la->head];
	double slope = LA_RAMP_PQ / (o->smoothing * o->la_fall);
	double own = la_opened(la, o, 0, out->scene, 0), own_r = la_opened(la, o, 0, out->scene, 1);
	double pk = own, rk = own_r, sum = 0, over = 0;
	unsigned int m = 0;
	/* Risen to: the frames ahead whose opened peak is known, their whole runs
	 * captured (la_open - 1 short of the window), weighted from 0 at the
	 * last of them, so a flare entering is eased in from its first frame. */
	unsigned int k = o->la_open > 1 ? (unsigned int)o->la_open - 1 : 0;
	unsigned int reach = n > k ? n - k : n;
	/* ... and not past the frames whose cut is decided (la_decide): one still
	 * to be decided may be another shot's first. Taken for this scene's, a
	 * cut to a brighter shot was risen to for the one frame that had it in
	 * reach and not yet decided, then not: a step down and back in the
	 * picture, some frames before every such cut. */
	unsigned int known = la->count;

	for (unsigned int d = la->dec; d < la->count; d++)
		if (la_undecided(la, o, d)) {
			known = d;
			break;
		}
	if (known < la->count && reach >= known)
		reach = known - 1;	/* (the frame leaving is decided: known >= 1) */

	for (unsigned int d = 0; d <= n && d < known; d++) {	/* ahead (and itself) */
		const struct la_frame *x = &la->w[(la->head + d) % LA_MAX];
		if (x->scene != out->scene)
			break;
		sum += x->st.curve_avg_pq;
		m++;
		over = fmax(over, x->st.dv_pic);
		if (!d || d > reach)
			continue;
		double p = la_opened(la, o, (int)d, out->scene, 0);
		double w = 1 - d / (reach + 1.0);
		pk = fmax(pk, own + (p - own) * w);
		rk = fmax(rk, own_r + (la_opened(la, o, (int)d, out->scene, 1) - own_r) * w);
	}
	for (unsigned int d = 1; d <= n && d <= la->past_count; d++) {	/* behind: the average */
		const struct la_frame *x = &la->past[d - 1];
		if (x->scene != out->scene)
			break;
		sum += x->st.curve_avg_pq;
		m++;
	}
	/* Behind: the fall after a brighter frame, max(p - slope * d) over the
	 * scene's frames already shown (their opened peaks), carried as state so
	 * it lasts its whole length (past[] holds only LA_MAX of them). */
	double g = -1, gr = -1;
	if (la->past_count && la->past[0].scene == out->scene) {
		g = fmax(la->fall_pk, la->past_op) - slope;
		gr = fmax(la->fall_rk, la->past_op_r) - slope;
	}
	la->fall_pk = g;
	la->fall_rk = gr;
	la->past_op = own;
	la->past_op_r = own_r;
	pk = fmax(pk, g);
	rk = fmax(rk, gr);
	/* what the capture reads this scene's peak short by (la_shown), within
	 * the frame's own limit */
	double under = la->under_on && out->scene == la->under_scene ? la->under : la->under_base;

	if (under > 0 && !out->st.peak_meta) {
		rk += under;
		if (out->st.cap_pq > 0)
			rk = fmin(rk, out->st.cap_pq);
		pk = fmax(pk, rk);
	}
	/* A Dolby Vision shot's picture's bright level (Dolby Vision Highlights):
	 * the most of the frames known ahead at the shot's first frame, kept to
	 * the shot's end. Followed through the shot (risen to as brighter frames
	 * came into the window, falling after them as the peak does), the curve
	 * moved inside the shot with nothing in the film to account for it: the
	 * picture between the shot's average and its max changed brightness,
	 * by a quarter in the worst shots. The film's own figures hold for the
	 * whole shot, and so does this. What is brighter than those first
	 * frames' level later in the shot comes out white, as with the setting
	 * off. */
	if (la->over_on && la->over_scene == out->scene)
		over = la->over;
	la->over = over;
	la->over_scene = out->scene;
	la->over_on = 1;
	*over_pq = over;
	*avg_pq = sum / m;
	*peak_nits = fixed_of(o) > 0 ? fixed_of(o) : pq_to_nits(pk);
	*raw_nits = pq_to_nits(rk);
	memmove(&la->past[1], &la->past[0], sizeof(la->past[0]) * (LA_MAX - 1));
	la->past[0] = *out;
	if (la->past_count < LA_MAX)
		la->past_count++;
	la->head = (la->head + 1) % LA_MAX;
	la->count--;
	la->dec--;
	return 1;
}

/* ---- an HDR10+ input's figures, on the frames they belong to -------------------
 *
 * The figures do not arrive with the picture they describe. Measured on the
 * Cube 2026-12-15, a film from one player, two minutes: the figures changed 8
 * captured frames after the picture cut at 27 of 31 changes (9 and 10 at two),
 * and inside a shot, with no cut near, at the rest. Taken as they come, every
 * shot begins with the shot before's peak and curve and jumps a third of a
 * second in.
 *
 * So captured frames pass through here before the look-ahead's window. A
 * picture cut is a frame whose histogram is far from the one before
 * (HPR_CUT). Each change of figures that follows a cut by HPR_SEARCH frames
 * or fewer is a sample of the delay; the delay is the most frequent of the
 * last HPR_SAMPLES samples once three agree. With the delay known, frames are
 * held delay + HPR_JITTER deep, and a frame leaves with the figures that
 * belong to it:
 *   at a cut: those of the change found delay frames later (HPR_JITTER either
 *     side), or, with none, those in force delay frames later;
 *   a change with no cut near: taken delay frames early like the rest, and
 *     marked HP_SOFT: the engine eases to it (no cut).
 * Until the delay is known, when the look-ahead is shorter than the delay, and
 * from a gap in the frames until the next cut, frames leave without figures:
 * they are mapped as HDR10 is. The frames held here are part of the
 * look-ahead's count: its window is that much shorter (hpr_hold).
 *
 * A frame that comes without figures while the film sends them (a packet lost,
 * or one whose checksum fails: hp_math.h) is taken to carry the last ones,
 * for HPR_JITTER frames in a row at most. One such frame used to end the
 * figures for every frame held and until the next cut: the scene's peak and
 * curve gone in the middle of a shot. Figures that have really stopped are
 * found HPR_JITTER frames later, which the hold has to spare: the frames
 * leave without figures from the one the figures stopped for, `delay` before
 * the first frame without (found at once, it was HPR_JITTER frames sooner).
 */
#define HPR_MAX 32
#define HPR_SEARCH 16
#define HPR_JITTER 2
#define HPR_SAMPLES 16
#define HPR_AGREE 3
#define HPR_CUT 0.12		/* half the summed difference of two frames' histograms, as shares (hist_far) */

struct hpr {
	struct vp_tm_frame q[HPR_MAX];
	uint8_t cut[HPR_MAX], chg[HPR_MAX], used[HPR_MAX];
	unsigned int head, count;
	uint32_t prev_hist[VP_TM_BINS];
	uint32_t prev_scene;		/* the last frame pushed: its figures (0: none) */
	struct vp_tm_hp prev_hp;
	unsigned int lost;		/* frames in a row taken to carry prev_hp, sent without figures */
	double lvl[HPR_MAX];		/* light modulation: the level each frame held needs, as far as known */
	int have_prev;
	unsigned int since_cut;		/* frames pushed since the last picture cut */
	uint64_t last_ns;
	int samp[HPR_SAMPLES];
	unsigned int nsamp;
	int delay;			/* frames the figures come late; -1: not known yet */
	struct vp_tm_hp eff;		/* the figures in force for the frames leaving */
	int eff_on;
};

static void hpr_reset(struct hpr *h)
{
	int delay = h->delay, samp[HPR_SAMPLES];
	unsigned int nsamp = h->nsamp;

	memcpy(samp, h->samp, sizeof(samp));
	memset(h, 0, sizeof(*h));
	memcpy(h->samp, samp, sizeof(samp));	/* the source's delay outlives a new start */
	h->nsamp = nsamp;
	h->delay = delay;
}

static void hpr_init(struct hpr *h)
{
	memset(h, 0, sizeof(*h));
	h->delay = -1;
}

static void hpr_sample(struct hpr *h, int d)
{
	int best = -1, best_n = 0;

	h->samp[h->nsamp++ % HPR_SAMPLES] = d;
	for (unsigned i = 0; i < h->nsamp && i < HPR_SAMPLES; i++) {
		int n = 0;

		for (unsigned j = 0; j < h->nsamp && j < HPR_SAMPLES; j++)
			n += h->samp[j] == h->samp[i];
		if (n > best_n) {
			best_n = n;
			best = h->samp[i];
		}
	}
	if (best_n >= HPR_AGREE && best != h->delay) {
		fprintf(stderr, "vpd: HDR10+ figures come %d frames after the picture they belong to\n", best);
		h->delay = best;
	}
}

/* A captured frame in. 0: no room (the caller pops first). */
static int hpr_push(struct hpr *h, const struct vp_tm_frame *f)
{
	unsigned int at = (h->head + h->count) % HPR_MAX;
	int gap = h->last_ns && f->time_ns > h->last_ns && f->time_ns - h->last_ns > GAP_NS;
	/* without figures inside a film's: the last ones (see above) */
	int lost = !(f->hp.flags & VP_TM_HP_VALID) && h->prev_scene && !gap && h->lost < HPR_JITTER;
	struct vp_tm_hp hp = lost ? h->prev_hp : f->hp;
	uint32_t scene = hp.flags & VP_TM_HP_VALID ? hp_scene_of(&hp) : 0;
	/* (area_new: the measured area changed, not the picture: engine_frame) */
	int cut = gap || (h->have_prev && !f->area_new && hist_far(h->prev_hist, f->hist) > HPR_CUT);
	int chg = h->have_prev && !gap && scene != h->prev_scene;

	if (h->count == HPR_MAX)
		return 0;
	if (gap)
		h->eff_on = 0;
	h->since_cut = cut ? 0 : h->since_cut + (h->since_cut < 1000);
	if (chg && scene && h->prev_scene && h->since_cut <= HPR_SEARCH)
		hpr_sample(h, (int)h->since_cut);
	h->q[at] = *f;
	h->q[at].hp = hp;
	h->cut[at] = cut;
	h->chg[at] = chg;
	h->used[at] = 0;
	h->lvl[at] = 0;
	h->count++;
	memcpy(h->prev_hist, f->hist, sizeof(h->prev_hist));
	h->prev_scene = scene;
	h->prev_hp = hp;
	h->lost = lost ? h->lost + 1 : 0;
	h->have_prev = 1;
	h->last_ns = f->time_ns;
	return 1;
}

/* How deep the frames are held, of a look-ahead of `n` frames: 0 when the
 * figures cannot be put right (no figures, the delay not known, or longer
 * than the look-ahead). */
static unsigned int hpr_hold(const struct hpr *h, unsigned int n)
{
	if (!h->prev_scene || h->delay < 0 || (unsigned int)h->delay > n)
		return 0;
	return (unsigned int)fmin(fmin(n, h->delay + HPR_JITTER), HPR_MAX - 1);
}

/* The oldest frame out, with its own figures, when more than `hold` are held
 * (or any, with flush). */
static int hpr_pop(struct hpr *h, unsigned int hold, int flush, struct vp_tm_frame *out)
{
	#define HQ(i) ((h->head + (i)) % HPR_MAX)
	int d = h->delay;

	if (!h->count || (!flush && h->count <= hold))
		return 0;
	*out = h->q[h->head];
	if (d < 0 || hold < (unsigned int)d) {
		h->eff_on = 0;			/* nothing known of the frames ahead */
	} else if (h->cut[h->head]) {
		int found = -1;

		for (int j = d - HPR_JITTER; j <= d + HPR_JITTER; j++)
			if (j >= 0 && (unsigned int)j < h->count && h->chg[HQ(j)] && !h->used[HQ(j)] &&
			    (found < 0 || abs(j - d) < abs(found - d)))
				found = j;
		if (found >= 0)
			h->used[HQ(found)] = 1;
		else if ((unsigned int)d < h->count)
			found = d;
		if (found >= 0) {
			h->eff = h->q[HQ(found)].hp;
			h->eff_on = !!(h->eff.flags & VP_TM_HP_VALID);
		}
	} else if (h->eff_on && (unsigned int)d < h->count && h->chg[HQ(d)] && !h->used[HQ(d)]) {
		int cut_near = 0;

		for (int j = 1; j <= HPR_JITTER && (unsigned int)j < h->count; j++)
			cut_near |= h->cut[HQ(j)];
		if (!cut_near) {		/* a change inside a shot */
			h->used[HQ(d)] = 1;
			h->eff = h->q[HQ(d)].hp;
			h->eff_on = !!(h->eff.flags & VP_TM_HP_VALID);
			if (h->eff_on)
				h->eff.flags |= HP_SOFT;
		}
	}
	if (h->eff_on) {
		out->hp = h->eff;
		h->eff.flags &= ~HP_SOFT;	/* on its first frame only */
	} else {
		memset(&out->hp, 0, sizeof(out->hp));
	}
	h->head = (h->head + 1) % HPR_MAX;
	h->count--;
	return 1;
	#undef HQ
}

/* The settings, as one JSON object (the head of a recording). */
static void opts_json(FILE *j, const struct opts *o)
{
	fprintf(j, "{\"settings\":{\"curve\":\"%s\",\"display_peak\":%g,\"display_black\":%g,"
		"\"brightness\":%g,\"contrast\":%g,\"knee\":%g,\"percentile\":%g,\"smoothing\":%g,"
		"\"scene_low\":%g,\"scene_high\":%g,\"fixed_peak\":%g,\"gamma\":\"%s\",\"lookahead\":%g,"
		"\"knee_default\":%g,\"knee_min\":%g,\"knee_max\":%g,\"slope_tuning\":%g,\"dark_boost\":%g}}\n",
		o->curve, o->display_peak, o->display_black, o->brightness_ev, o->contrast, o->knee,
		o->percentile, o->smoothing, o->scene_low, o->scene_high, o->fixed_peak, o->gamma, o->lookahead,
		o->knee_default, o->knee_min, o->knee_max, o->slope_tuning, o->dark_boost);
}

/* One frame of a recording or a replay: a JSON line. */
static void frame_json_fields(FILE *j, uint32_t frame, double t, const struct step *r,
			      const struct engine *e, const struct vp_tm_frame *f)
{
	fprintf(j, "{\"f\":%u,\"t\":%.3f,\"pk\":%.1f,\"avg\":%.2f,\"sp\":%.1f,\"src\":%.1f,"
		"\"act\":%.3f,\"cut\":%d,\"boost\":%.3f,\"omax\":%.4f", frame, t, pq_to_nits(r->peak_pq),
		pq_to_nits(r->avg_pq), pq_to_nits(e->s_peak), r->src_peak, r->active, r->cut, r->boost_ev, r->omax);
	if (r->olev >= 0)
		fprintf(j, ",\"olev\":%.4f", r->olev);
	if (r->trim[3] != 1 && r->trim[3] > 0)
		fprintf(j, ",\"sat\":%.4f", r->trim[3]);
	if (r->trim[4] != 0)
		fprintf(j, ",\"cw\":%.4f", r->trim[4]);
	if (f) {
		fprintf(j, ",\"k\":%u,\"s\":%u,\"h\":[", f->kind, f->seq);
		for (int i = 0; i < VP_TM_BINS; i++)
			fprintf(j, "%s%u", i ? "," : "", f->hist[i]);
		fprintf(j, "]");
		if (has_lhist(f)) {
			fprintf(j, ",\"lh\":[");
			for (int i = 0; i < VP_TM_BINS; i++)
				fprintf(j, "%s%u", i ? "," : "", f->lhist[i]);
			fprintf(j, "]");
		}
		if (f->max_cll || f->master_max)
			fprintf(j, ",\"cll\":%u,\"fall\":%u,\"mmax\":%u,\"mmin\":%u",
				f->max_cll, f->max_fall, f->master_max, f->master_min);
		if (f->dv_max)
			fprintf(j, ",\"dvmin\":%u,\"dvmax\":%u,\"dvavg\":%u%s", f->dv_min, f->dv_max, f->dv_avg,
				f->dv_l3 ? ",\"dvl3\":1" : "");
		if (f->dv_flags)
			fprintf(j, ",\"dvfl\":%u", f->dv_flags);
		if (f->dv_trims && f->dv_trims <= VP_TM_TRIMS) {
			fprintf(j, ",\"dvsm\":%u,\"dvtr\":[", f->dv_src_max);
			for (unsigned i = 0; i < f->dv_trims; i++)
				fprintf(j, "%s%u,%u,%u,%u,%u,%u", i ? "," : "", f->dv_trim[i][0], f->dv_trim[i][1],
					f->dv_trim[i][2], f->dv_trim[i][3], f->dv_trim[i][4], f->dv_trim[i][5]);
			fprintf(j, "]");
		}
		if (f->dv_l8[0][0]) {
			fprintf(j, ",\"dvsm8\":%u,\"dvl8\":[", f->dv_src_max);
			for (unsigned i = 0; i < VP_TM_L8S * 8 && f->dv_l8[i / 8][0]; i++)
				fprintf(j, "%s%u", i ? "," : "", f->dv_l8[i / 8][i % 8]);
			fprintf(j, "]");
		}
		if (f->hp.flags & VP_TM_HP_VALID) {	/* the struct's figures, in its order */
			const uint16_t *v = &f->hp.flags;

			fprintf(j, ",\"hp\":[");
			for (unsigned i = 0; i < HP_FIGURES; i++)
				fprintf(j, "%s%u", i ? "," : "", v[i]);
			fprintf(j, "]");
		}
		if (has_zones(f)) {
			fprintf(j, ",\"z\":[");
			for (int i = 0; i < VP_TM_ZONES; i++)
				fprintf(j, "%s%u", i ? "," : "", f->zone[i]);
			fprintf(j, "]");
		}
		if (f->area_new)
			fprintf(j, ",\"an\":1");
	}
}

static void frame_json(FILE *j, uint32_t frame, double t, const struct step *r,
		       const struct engine *e, const struct vp_tm_frame *f)
{
	frame_json_fields(j, frame, t, r, e, f);
	fprintf(j, "}\n");
}

/* The text after "key": in a JSON line (spaces skipped), or NULL. */
static char *json_val(char *line, const char *key)
{
	char pat[16];
	snprintf(pat, sizeof(pat), "\"%s\"", key);
	char *p = strstr(line, pat);
	if (!p)
		return NULL;
	p += strlen(pat);
	while (*p == ' ')
		p++;
	if (*p++ != ':')
		return NULL;
	while (*p == ' ')
		p++;
	return p;
}

/* ---- governor -------------------------------------------------------------------
 * Whatever the engine asks for, on a frame it does not take for a scene
 * boundary the curve changes by at most `governor` percent at any level the
 * frame before showed (its raw peak and below): a step there is a step in the
 * picture. Above it, levels nothing was shown at take the new curve (a flare
 * entering is not held back), kept rising. Saturation the same. At a cut, a
 * gap or a source change the curve is taken as it is. The engine's own state
 * is untouched: held back, the curve catches up at the limit.
 *
 * What is governed is the picture as the eye sees it: a gain times `seen`,
 * the output scale its curve was made for (white at 1/out_scale of the output
 * curve's input) times the projector's light when the frame is shown
 * (light=1). So a curve that follows the light is not held, nor one made for
 * a new output scale (a Dolby Vision trim's room, a film's own curve's, a
 * setting): its gains are the old ones over the scales' ratio for the same
 * picture, and held to the limit they left the picture that ratio too bright
 * or too dark, for a second at 2x.
 *
 * The gains sent stay within gain_min and VP_TM_GAIN_MAX, whatever the limit
 * says: the first is a setting, the second the most there is. The levels are
 * kept in order within the limit: a level is raised to the one below it only
 * as far as its own limit lets it. That is always far enough when the curve
 * before was in order; where it was not (its gains' rounding), the limit
 * stands and the level stays as far out of order as it was shown. */
#define GOVERNOR 3
struct gov {
	int have;
	double g[VP_TM_POINTS];		/* the gains last sent, times `seen` */
	double sat;
	double peak_nits;		/* the frame before's raw peak */
};
static struct gov gov_live;

static void gov_reset(struct gov *gv)
{
	gv->have = 0;
}

/* Governs c in place; *raw_step / *step (if not NULL): the largest change
 * (ln) asked for / sent at a governed level. */
static void govern(struct gov *gv, const struct opts *o, struct vp_tm_curve *c, int boundary,
		   double raw_peak_nits, double seen, double *raw_step, double *step)
{
	double lim = o->governor > 0 ? log1p(o->governor / 100) : -1, rs = 0, ss = 0;
	double g[VP_TM_POINTS];

	for (int i = 0; i < VP_TM_POINTS; i++)
		g[i] = c->gain[i] * seen;
	if (gv->have && !boundary) {
		double prev_out = 0;

		for (int i = 1; i < VP_TM_POINTS; i++) {
			double most = INFINITY;		/* the limit, where one holds */

			if (x_nits[i] <= gv->peak_nits && gv->g[i] > 0 && g[i] > 0) {
				double d = log(g[i] / gv->g[i]);

				rs = fmax(rs, fabs(d));
				if (lim >= 0) {
					g[i] = gv->g[i] * exp(fmin(lim, fmax(-lim, d)));
					most = gv->g[i] * exp(lim);
				}
			}
			/* the picture's levels kept in order (a level above the
			 * governed ones never shown darker than one below) */
			if (g[i] * x_nits[i] < prev_out)
				g[i] = fmin(prev_out / x_nits[i], most);
			g[i] = fmin(fmax(g[i], o->gain_min * seen), VP_TM_GAIN_MAX * seen);
			prev_out = g[i] * x_nits[i];
			if (x_nits[i] <= gv->peak_nits && gv->g[i] > 0 && g[i] > 0)
				ss = fmax(ss, fabs(log(g[i] / gv->g[i])));
		}
		g[0] = g[1];
		if (gv->sat > 0 && c->sat > 0) {
			double d = log(c->sat / gv->sat);

			rs = fmax(rs, fabs(d));
			if (lim >= 0)
				c->sat = (uint32_t)lround(gv->sat * exp(fmin(lim, fmax(-lim, d))));
			ss = fmax(ss, fabs(log(c->sat / gv->sat)));
		}
		for (int i = 0; i < VP_TM_POINTS; i++)
			c->gain[i] = (uint32_t)fmin(fmax(lround(g[i] / seen), o->gain_min), VP_TM_GAIN_MAX);
	}
	/* kept unrounded: a slow change is not lost to the gains' steps */
	memcpy(gv->g, g, sizeof(g));
	gv->sat = c->sat;
	gv->peak_nits = raw_peak_nits;
	gv->have = 1;
	if (raw_step)
		*raw_step = rs;
	if (step)
		*step = ss;
}

/* Look-ahead replay: the frames leaving the window (all, with flush), one
 * JSON line each: "sp" is the peak the curve is made for. */
static struct gov gov_replay;

/* The governed curve's output at `nits` (share of white), from its gains. */
static double gov_out(const struct vp_tm_curve *c, double out_scale, double nits)
{
	int i = 1;

	while (i < VP_TM_POINTS - 1 && x_nits[i] < nits)
		i++;
	double a = x_nits[i - 1], b = x_nits[i], t = b > a ? (nits - a) / (b - a) : 0;
	double g = c->gain[i - 1] + t * ((double)c->gain[i] - c->gain[i - 1]);
	return g / VP_TM_GAIN_ONE * nits / 10000 * out_scale;
}

static void replay_out(struct la *la, const struct opts *o, const struct pl_tone_map_function *fn,
		       double out_scale, unsigned int n, int flush, unsigned *frames)
{
	struct la_frame x;
	double pk, avg, raw, over;
	double rs, ss;

	while (la_pop(la, o, n, flush, &x, &pk, &avg, &raw, &over)) {
		struct vp_tm_curve c;
		struct opts ob = *o;
		ob.boost_ev = dark_boost_ev(o, raw);
		opts_trim(&ob, &x.st);
		ob.dv_over = o->dv_top > 0 ? over : 0;
		make_curve(&ob, fn, out_scale, pk, avg, x.f.frame, &c);
		govern(&gov_replay, o, &c, x.st.la_break || x.st.cut, pq_to_nits(x.st.raw_peak_pq), out_scale, &rs, &ss);
		printf("{\"f\":%u,\"t\":%.3f,\"pk\":%.1f,\"avg\":%.2f,\"sp\":%.1f,\"src\":%.1f,"
		       "\"act\":%.3f,\"cut\":%d,\"boost\":%.3f,\"omax\":%.4f", x.f.frame, x.f.time_ns / 1e9,
		       pq_to_nits(x.st.peak_pq), pq_to_nits(x.st.avg_pq), pk, pk, x.st.active, x.st.cut, ob.boost_ev,
		       curve_out(&ob, fn, pk, avg, pq_to_nits(x.st.raw_peak_pq)));
		/* the curve itself, at 50 nits of input (share of white): a step in it
		 * inside a shot is a step in the picture */
		printf(",\"c50\":%.4f", curve_out(&ob, fn, pk, avg, 50));
		if (ob.dv_over > 0 && x.st.dvc[1] > 0)	/* a Dolby Vision shot's picture's bright level, PQ */
			printf(",\"dvo\":%.4f", ob.dv_over);
		if (!x.st.peak_meta && (la->under_on || la->under_base > 0))	/* the capture's peak read short by this (la_shown), PQ */
			printf(",\"un\":%.4f", la->under_on && x.scene == la->under_scene ? la->under : la->under_base);
		/* the curve sent (governed): at 50 nits, and its largest change at a
		 * level shown (asked for / sent), ln */
		printf(",\"g50\":%.4f,\"graw\":%.4f,\"gstep\":%.4f", gov_out(&c, out_scale, 50), rs, ss);
		double lv = frame_level(&ob, fn, pk, avg, &x.f);
		if (lv >= 0)
			printf(",\"olev\":%.4f", lv);
		if (c.sat != VP_TM_SAT_ONE)
			printf(",\"sat\":%.4f", c.sat / (double)VP_TM_SAT_ONE);
		if (x.st.trim[4] != 0)
			printf(",\"cw\":%.4f", x.st.trim[4]);
		if (getenv("VPD_REPLAY_CURVE")) {	/* the whole curve, share of white at each point's input */
			printf(",\"curve\":[");
			for (int i = 1; i < VP_TM_POINTS; i++)
				printf("%s%.6f", i > 1 ? "," : "", curve_out(&ob, fn, pk, avg, x_nits[i]));
			printf("],\"sent\":[");	/* ... and what the gains sent make of it */
			for (int i = 1; i < VP_TM_POINTS; i++)
				printf("%s%.6f", i > 1 ? "," : "", gov_out(&c, out_scale, x_nits[i]));
			printf("],\"os\":%.4f,\"room\":%.3f", out_scale, trim_room);
			printf(",\"tr\":[%.4f,%.4f,%.4f", x.st.trim[0], x.st.trim[1], x.st.trim[2]);
			printf("]");
		}
		frame_bins(stdout, &ob, fn, pk, avg, &x.f);
		printf("}\n");
		(*frames)++;
	}
}

/* --replay: a recording's histograms through the engine with these settings,
 * one JSON line per frame on stdout (no histogram). */
static double light_out_scale(const struct opts *o);
static int replay(const char *path, const struct opts *o)
{
	FILE *in = strcmp(path, "-") ? fopen(path, "r") : stdin;
	if (!in) {
		fprintf(stderr, "vpd: %s: %s\n", path, strerror(errno));
		return 1;
	}
	const struct pl_tone_map_function *fn = pl_find_tone_map_function(o->curve);
	curve_room_set(o);
	double out_scale = output_scale(o->display_peak, lift_of(o)), scale0 = out_scale;
	struct engine e = { .s_peak = -1 };
	static char line[1 << 16];
	unsigned frames = 0;
	static struct la la;
	static struct hpr hpr;
	unsigned int la_n = (unsigned int)o->lookahead;
	double osx_by = 1;
	la_reset(&la);
	hpr_init(&hpr);

	opts_json(stdout, o);
	while (fgets(line, sizeof(line), in)) {
		char *h = json_val(line, "h"), *fp = json_val(line, "f"), *tp = json_val(line, "t");
		if (!h || *h != '[' || !fp)
			continue;
		struct vp_tm_frame f = { .version = VP_TM_VERSION };
		f.frame = (uint32_t)strtoul(fp, NULL, 10);
		double t = tp ? strtod(tp, NULL) : 0;
		/* for tests: the output scale times this from this line on, as when a
		 * room in the shadows begins or ends in the live loop (no recording
		 * has it) */
		char *osx = json_val(line, "osx");
		if (osx && strtod(osx, NULL) > 0)
			out_scale = scale0 * (osx_by = strtod(osx, NULL));
		f.time_ns = (uint64_t)(t * 1e9);
		char *q = h + 1;
		int i;
		for (i = 0; i < VP_TM_BINS; i++) {
			char *end;
			f.hist[i] = (uint32_t)strtoul(q, &end, 10);
			if (end == q)
				break;
			f.pixels += f.hist[i];
			q = end;
			while (*q == ',' || *q == ' ')
				q++;
		}
		if (i < VP_TM_BINS)
			continue;
		char *lh = json_val(line, "lh"), *m;
		if (lh && *lh == '[') {
			q = lh + 1;
			for (i = 0; i < VP_TM_BINS; i++) {
				char *end;
				f.lhist[i] = (uint32_t)strtoul(q, &end, 10);
				if (end == q)
					break;
				q = end;
				while (*q == ',' || *q == ' ')
					q++;
			}
		}
		if ((m = json_val(line, "cll")))
			f.max_cll = (uint32_t)strtoul(m, NULL, 10);
		if ((m = json_val(line, "mmax")))
			f.master_max = (uint32_t)strtoul(m, NULL, 10);
		if ((m = json_val(line, "dvmax")))
			f.dv_max = (uint32_t)strtoul(m, NULL, 10);
		if ((m = json_val(line, "dvmin")))
			f.dv_min = (uint32_t)strtoul(m, NULL, 10);
		if ((m = json_val(line, "dvavg")))
			f.dv_avg = (uint32_t)strtoul(m, NULL, 10);
		if ((m = json_val(line, "dvsm")))
			f.dv_src_max = (uint32_t)strtoul(m, NULL, 10);
		if ((m = json_val(line, "dvfl")))
			f.dv_flags = (uint16_t)strtoul(m, NULL, 10);
		if ((m = json_val(line, "dvtr")) && *m == '[') {
			char *end;
			q = m + 1;
			for (unsigned k = 0; k < VP_TM_TRIMS * 6; k++) {
				unsigned long v = strtoul(q, &end, 10);
				if (end == q)
					break;
				f.dv_trim[k / 6][k % 6] = (uint16_t)v;
				if (k % 6 == 5)
					f.dv_trims = k / 6 + 1;
				q = end;
				while (*q == ',' || *q == ' ')
					q++;
			}
		}
		if ((m = json_val(line, "dvsm8")))
			f.dv_src_max = (uint32_t)strtoul(m, NULL, 10);
		if ((m = json_val(line, "dvl8")) && *m == '[') {
			char *end;
			q = m + 1;
			for (unsigned k = 0; k < VP_TM_L8S * 8; k++) {
				unsigned long v = strtoul(q, &end, 10);
				if (end == q)
					break;
				f.dv_l8[k / 8][k % 8] = (uint16_t)v;
				q = end;
				while (*q == ',' || *q == ' ')
					q++;
			}
		}
		if ((m = json_val(line, "an")))
			f.area_new = strtoul(m, NULL, 10) != 0;
		if ((m = json_val(line, "z")) && *m == '[') {
			char *end;
			q = m + 1;
			for (unsigned k = 0; k < VP_TM_ZONES; k++) {
				unsigned long v = strtoul(q, &end, 10);
				if (end == q)
					break;
				f.zone[k] = (uint16_t)v;
				q = end;
				while (*q == ',' || *q == ' ')
					q++;
				if (k == VP_TM_ZONES - 1)
					f.zones = VP_TM_ZONES;
			}
		}
		if ((m = json_val(line, "hp")) && *m == '[') {
			uint16_t *v = &f.hp.flags;
			char *end;
			q = m + 1;
			for (unsigned k = 0; k < HP_FIGURES; k++) {
				unsigned long x = strtoul(q, &end, 10);
				if (end == q)
					break;
				v[k] = (uint16_t)x;
				q = end;
				while (*q == ',' || *q == ' ')
					q++;
			}
		}
		/* The room a standard Dolby Vision picture holds in the shadows, for
		 * its own curve and for its trims, as the live loop holds it: the
		 * gains are made for the output scale with it (make_curve). Without
		 * this a replay never had a trim's room, and showed none of what
		 * the gains do with one. */
		if (dv_room_frame(o, &f) | trim_room_frame(o, &f)) {
			scale0 = light_out_scale(o);
			out_scale = scale0 * osx_by;
		}
		{
			/* a recording made with the look-ahead holds both kinds: the
			 * shown ones are the chip's counts (la_shown), not frames of
			 * their own */
			char *kp = json_val(line, "k"), *sq = json_val(line, "s");

			if (sq)
				f.seq = (uint32_t)strtoul(sq, NULL, 10);
			if (la_n && kp && strtoul(kp, NULL, 10) == VP_TM_SHOWN) {
				la_shown(&la, o, &f);
				continue;
			}
		}
		if (la_n) {
			struct vp_tm_frame g;
			unsigned int hold;

			while (!hpr_push(&hpr, &f))
				if (hpr_pop(&hpr, 0, 1, &g))
					la_push(&la, o, &g);
			hold = hpr_hold(&hpr, la_n);
			while (hpr_pop(&hpr, hold, 0, &g))
				la_push(&la, o, &g);
			replay_out(&la, o, fn, out_scale, la_n - (hpr.count < la_n ? hpr.count : la_n), 0, &frames);
			continue;
		}
		memset(&f.hp, 0, sizeof(f.hp));	/* the figures need the look-ahead (hpr) */
		struct vp_tm_curve c;
		struct step r;
		if (engine_frame(&e, o, fn, out_scale, &f, &c, &r)) {
			double rs, ss;
			govern(&gov_replay, o, &c, r.cut, pq_to_nits(r.raw_peak_pq), out_scale, &rs, &ss);
			frame_json_fields(stdout, f.frame, t, &r, &e, NULL);
			printf(",\"g50\":%.4f,\"graw\":%.4f,\"gstep\":%.4f", gov_out(&c, out_scale, 50), rs, ss);
			struct opts ob = *o;
			ob.boost_ev = r.boost_ev;
			opts_trim(&ob, &r);
			frame_bins(stdout, &ob, fn, r.src_peak, e.s_cavg, &f);
			printf("}\n");
			frames++;
		}
	}
	if (la_n) {
		struct vp_tm_frame g;

		while (hpr_pop(&hpr, hpr_hold(&hpr, la_n), 1, &g))
			la_push(&la, o, &g);
		replay_out(&la, o, fn, out_scale, la_n, 1, &frames);
	}
	if (in != stdin)
		fclose(in);
	fprintf(stderr, "vpd: replayed %u frames\n", frames);
	return 0;
}

/* ---- light modulation (plan R-L) ----------------------------------------------
 * With light=1 vpd chooses the projector's light level live, as a share of full
 * light: each frame needs the level frame_level() gives (Max Compressed Area /
 * Strength, or its peak), and light_step() moves the light for what the look-ahead
 * window needs: at cuts, or within a scene too (light_at_cuts). It publishes the wanted
 * share in LIGHT_WANTED; a controller (Symphony's vp driver) drives the
 * projector and reports the share it reached through vpapi, in LIGHT_APPLIED.
 * The curves are made for a display of applied x peak (the compressed
 * highlights tone mapped into it), with one output curve scaled for the lowest
 * level, so a change of light never reloads it. Without a fresh applied share
 * (none for LIGHT_APPLIED_MAX_AGE s) the share counts as 1: the picture is right
 * for full light. */

static double light_floor(const struct opts *o)
{
	/* what the gains can compensate, and the lowest the projector reaches if known */
	return fmin(1, fmax(LIGHT_FLOOR_NITS / o->display_peak, o->light_min));
}

/* The output curve's scale: for the lowest level while light modulation is on. */
static double light_out_scale(const struct opts *o)
{
	double peak = o->display_peak * (light.on ? light.floor : 1);

	curve_room_set(o);
	trim_base_scale = output_scale(peak, lift_of(o) / trim_room);
	hp_own_scale = output_scale(peak, lift_with(o, fmax(hp_room, 1)));
	hp_set_scale = output_scale(peak, lift_with(o, curve_room));
	return output_scale(peak, lift_of(o));
}

static double now_real(void)
{
	struct timespec rt;
	clock_gettime(CLOCK_REALTIME, &rt);
	return rt.tv_sec + rt.tv_nsec / 1e9;
}

/* The share the projector gives at time t (realtime s): the reached level
 * reported, from light_delay_ms after the projector took it, moved to over
 * light_ramp_ms (the iris travels): tuned by eye so the compensation lands
 * with the light (vpapi's light_timing pattern). */
static double light_change_at(const struct opts *o, const struct light_change *c, double ms)
{
	double from = c->from;

	if (c->path_n > 0 && c->ramp_ms > 0) {
		/* A light that goes in steps: the picture steps with it, each
		 * over light_ramp_ms at most (a smooth fade over them all would
		 * leave every step to be seen). */
		double unit = c->ramp_ms / c->path_n, rise = fmin(o->light_ramp_ms, unit);

		for (int k = 0; k < c->path_n; k++, ms -= unit) {
			if (ms <= 0)
				return from;
			if (ms < rise)
				return from + (c->path[k] - from) * ms / rise;
			from = c->path[k];
		}
		return c->tgt;
	}
	double ramp = c->ramp_ms >= 0 ? c->ramp_ms : o->light_ramp_ms;	/* the controller's, when it knows */
	return ramp <= 0 ? c->tgt : from + (c->tgt - from) * fmin(1, ms / ramp);
}

static double light_applied_at(const struct opts *o, double t)
{
	for (int i = light.changes - 1; i >= 0; i--) {
		double ms = (t - light.change[i].taken) * 1000 - o->light_delay_ms;

		if (ms > 0)
			return light_change_at(o, &light.change[i], ms);
	}
	return light.base;
}

static void light_told(const struct opts *o, double share, double taken, double ramp, const double *path, int n)
{
	if (light.changes == LIGHT_CHANGES) {
		light.base = light.change[0].tgt;
		memmove(light.change, light.change + 1, --light.changes * sizeof(light.change[0]));
	}
	struct light_change *c = &light.change[light.changes];

	c->from = light_applied_at(o, taken + o->light_delay_ms / 1000);	/* where the ones before it will be */
	c->tgt = share;
	c->taken = taken;
	c->ramp_ms = ramp;
	c->path_n = n;
	if (light.at > 0 && fabs(light.at - now_real()) < 3)
		printf("vpd: light: to %.3f, %+.0f ms from the cut\n", share,
		       1000 * (taken + o->light_delay_ms / 1000 - light.at));
	else
		printf("vpd: light: to %.3f, not at a cut\n", share);
	fflush(stdout);
	memcpy(c->path, path, n * sizeof(path[0]));
	light.changes++;
	light.tgt = share;
}

/* The settings the curves are made with: the display at the share it will
 * have when this frame is shown (t_show, realtime s). */
static struct opts light_opts(const struct opts *o, double t_show)
{
	struct opts e = *o;
	if (light.on) {
		double a = fmax(light.floor, light_applied_at(o, t_show));
		e.ref_peak = o->display_peak;	/* the peak floor and the boost: the display at full light */
		e.display_peak = o->display_peak * a;
		e.display_black = o->display_black * a;
	}
	return e;
}

/* A frame's need: its level (frame_level), else its brightest output. */
static double light_need(const struct opts *o, const struct pl_tone_map_function *fn,
			 double src_peak, double avg_pq, const struct vp_tm_frame *f, double omax)
{
	double lv = frame_level(o, fn, src_peak, avg_pq, f);
	return lv >= 0 ? lv : omax;
}

/* A picture that needs this many times the light is another scene, come without
 * a cut: a fade in, a dissolve. (Without this the light stayed down, closed for
 * a black picture, through a film's opening titles, 2 stops short.) */
#define LIGHT_FADE 2.0

/* Does the light move at cuts only? An iris always: each of its moves is a
 * jump. A laser as the curve does: with one made for each scene or shot
 * (Dolby's own, HDR10+'s) or fixed, at cuts; with one that follows the picture
 * within a scene, there too, but for large changes only (the curve makes up
 * the small ones). */
static int light_at_cuts(const struct opts *o)
{
	return o->light_cuts > 0 || dolby_now || film_now || hp_shape_now || fixed_of(o) > 0;
}

/* The next wanted share, from what the shown frame and the window need. A black
 * picture (light_deep) is the exception to every rule here. */
static void light_step(const struct opts *o, double need, int cut, double mono)
{
	double target = fmin(1, fmax(light.floor, need * o->light_headroom));
	double dt = light.t > 0 ? fmin(1, mono - light.t) : 0;
	light.t = mono;
	/* The most needed in each quarter second of the last LIGHT_WAIT_MAX. */
	static struct { long q; double need; } past[4 * LIGHT_WAIT_MAX + 2];
	static double since, moved;	/* moved: when the light last changed */
	static double dark_from;	/* since when every frame could do with less light (0: not now) */
	static int falling, was_deep;
	const int np = sizeof(past) / sizeof(past[0]);
	int cuts_only = light_at_cuts(o), gap = dt <= 0 || dt >= 1;	/* the first frame, or the first after a gap */
	long q = (long)(mono * 4);
	double was = light.wanted, low = target;

	if (gap)
		since = mono;
	if (past[q % np].q != q) {
		past[q % np].q = q;
		past[q % np].need = target;
	} else {
		past[q % np].need = fmax(past[q % np].need, target);
	}
	for (int i = 0; i < np; i++)
		if (past[i].q <= q && past[i].q >= q - (long)(o->light_wait_s * 4))
			low = fmax(low, past[i].need);
	low = fmin(1, low * (1 + o->light_margin));
	/* What the look-ahead knows of the scene now, or that a cut begins. */
	double scene = fmin(1, target * (1 + o->light_margin));
	/* Only for a dark scene (light_dark); 0 is not set, as 1. */
	double dark = o->light_dark > 0 ? o->light_dark : 1;
	/* A dark shot among bright ones is over before an iris is back from it (a
	 * projector may hear nothing for seconds after a move): the cut that counts
	 * is one inside a dark scene. */
	if ((scene >= dark && dark < 1) || gap)
		dark_from = 0;
	else if (dark_from <= 0)
		dark_from = mono;
	if (target > light.wanted) {
		/* its brightest are compressed until the cut, or a large change */
		/* (against what the light really gives: an iris stops well above what a
		 * dark scene could do with, and it is no other scene that needs twice that) */
		if (cut || gap || target > (cuts_only ? fmax(light.wanted, light.tgt) * LIGHT_FADE : light.wanted * (1 + o->light_big))) {
			/* no longer dark: all the way, once */
			light.wanted = dark < 1 && target > dark ? 1 : scene;
			moved = mono;
		}
		falling = 0;
	} else if (cut) {
		falling = 0;
		if (dark_from > 0 && mono - dark_from >= o->light_cut_dark_s && scene < light.wanted * (1 - o->light_hold) &&
		    (moved <= 0 || mono - moved >= o->light_cut_gap_s)) {
			light.wanted = scene;		/* at once: the cut hides it */
			moved = mono;
		}
	} else if (cuts_only) {
		falling = 0;
	} else if (falling || ((low < dark || dark >= 1) && low < light.wanted * (1 - o->light_hold) &&
			       mono - since >= o->light_wait_s)) {
		/* gently, to the most needed in the last light_wait_s */
		falling = low < light.wanted;
		if (falling) {
			light.wanted = fmax(low, light.wanted * pow(2, -o->light_fall * dt));
			moved = mono;
			if (light.wanted <= low * 1.001)
				falling = 0;
		}
	}
	/* Where only cuts move it: back to full light while the picture is still
	 * black, whatever comes after it. */
	if (was_deep && !light.deep) {
		light.wanted = cuts_only ? 1 : fmax(light.wanted, scene);
		moved = mono;
	}
	if (light.wanted != was)
		light.at = cut ? light.cut_at : 0;
	was_deep = light.deep;
	if (light.deep) {
		light.wanted = light.floor;
		light.at = 0;
	}
	if (fabs(light.wanted - light.published) > 0.005 || light.deep != light.deep_told || mono - light.published_t > 1) {
		struct timespec rt;
		char tmp[128];
		FILE *w;
		clock_gettime(CLOCK_REALTIME, &rt);
		snprintf(tmp, sizeof(tmp), "%s.tmp", LIGHT_WANTED);
		if ((w = fopen(tmp, "w"))) {
			fprintf(w, "%.4f %.3f %d %.3f\n", light.wanted, rt.tv_sec + rt.tv_nsec / 1e9, light.deep, light.at);
			if (fclose(w) == 0)
				rename(tmp, LIGHT_WANTED);
		}
		light.published = light.wanted;
		light.deep_told = light.deep;
		light.published_t = mono;
	}
}

/* The reached level vpapi last wrote (each frame): a new one starts a
 * change when the projector took it (the third figure; without one, when it
 * was reported); none fresh for LIGHT_APPLIED_MAX_AGE: full
 * light, at once. */
static void light_poll_applied(const struct opts *o)
{
	FILE *a = fopen(LIGHT_APPLIED, "r");
	double share = 1, when = 0, taken = 0, ramp = -1, now = now_real(), path[LIGHT_PATH_MAX];
	int pn = 0, timed = 0;
	if (a) {
		int n = fscanf(a, "%lf %lf %lf %lf", &share, &when, &taken, &ramp);
		timed = n >= 3;
		if (n < 2)
			share = 1, when = 0;
		if (n < 3)
			taken = when;
		while (n == 4 && pn < LIGHT_PATH_MAX && fscanf(a, "%lf", &path[pn]) == 1)
			pn++;
		fclose(a);
	}
	if (now - when > LIGHT_APPLIED_MAX_AGE || !(share > 0 && share <= 1)) {
		share = 1;
		taken = now - 10;		/* no delay: the picture is right for full light now */
		timed = 0;
	}
	if (fabs(share - light.tgt) > 1e-4) {
		light_told(o, share, taken, ramp, path, pn);
	} else if (timed && light.changes > 0) {
		/* The same level with another time: its command was announced and
		 * went out later than planned (the projector's wire was not free).
		 * Seconds apart is no late command: a level told anew after a pause. */
		struct light_change *c = &light.change[light.changes - 1];
		double late = taken - c->taken;

		if (fabs(late) > 0.002 && fabs(late) < 2) {
			printf("vpd: light: to %.3f went out %+.0f ms from when announced\n", share, 1000 * late);
			fflush(stdout);
			c->taken = taken;
		}
	}
	light.applied = light_applied_at(o, now);
}

/* Light modulation on or off (from the config): the floor and the output curve. */
static void light_configure(const struct opts *o)
{
	int on = o->light > 0;
	light.floor = on ? light_floor(o) : 1;
	if (on != light.on) {
		light.on = on;
		light.wanted = light.applied = 1;
		light.published = -1;
		light.deep = 0;
		if (!on)
			unlink(LIGHT_WANTED);
		printf("vpd: light modulation %s\n", on ? "on" : "off");
	}
}

/* The display as the output curve takes it (build_oe): the light (nits) a
 * signal of 0-1 makes, and the signal for a light. */
static double disp_light(const struct opts *o, double v)
{
	double g = strcmp(o->gamma, "2.2") ? 2.4 : 2.2;
	double white = o->display_peak, black = fmin(fmax(o->display_black, 0), white / 2);

	v = fmin(1, fmax(0, v));
	if (!strcmp(o->gamma, "pq"))
		return black + fmin(white, pq_to_nits(v)) * (white - black) / white;
	if (!strcmp(o->gamma, "bt1886")) {
		double rw = pow(white, 1 / g), rb = pow(black, 1 / g);
		return pow(rw - rb, g) * pow(fmax(v + rb / (rw - rb), 0), g);
	}
	return black + (white - black) * pow(v, g);
}

static double disp_signal(const struct opts *o, double nits)
{
	double g = strcmp(o->gamma, "2.2") ? 2.4 : 2.2;
	double white = o->display_peak, black = fmin(fmax(o->display_black, 0), white / 2);
	double v;

	if (!strcmp(o->gamma, "pq")) {
		v = nits_to_pq(fmax(0, nits - black) * white / (white - black));
	} else if (!strcmp(o->gamma, "bt1886")) {
		double rw = pow(white, 1 / g), rb = pow(black, 1 / g);
		v = pow(fmax(nits, 0) / pow(rw - rb, g), 1 / g) - rb / (rw - rb);
	} else {
		v = pow(fmax(0, (nits - black) / (white - black)), 1 / g);
	}
	return fmin(1, fmax(0, v));
}

/* ---- the output's 3D LUT: BT.2020 into the display's gamut ---------------------
 *
 * The tone mapped picture is BT.2020. For a display that shows less (gamut
 * p3 or bt709) every point of the output's 3D LUT (tonemap_uapi.h: the
 * signal's Y'CbCr, 17 points an axis) is taken to light (the BT.2020 Y'CbCr
 * matrix, the display's gamma), mapped into the display's gamut by
 * libplacebo's gamut mapping function in its IPT space, and encoded again:
 *   p3:    as BT.2020, which the signal stays (no SDR signal is labelled P3);
 *   bt709: as BT.709, matrix and primaries, for a signal labelled BT.709
 *          (the kernel's force_sdr_out 3, set by vpapi).
 * bt2020: no table. */
#define YC_Y0 256.0		/* 12 bits, limited range */
#define YC_YS 3504.0
#define YC_C0 2048.0
#define YC_CS 3584.0

static void mat3(const pl_matrix3x3 *m, const double in[3], double out[3])
{
	for (int i = 0; i < 3; i++)
		out[i] = m->m[i][0] * in[0] + m->m[i][1] * in[1] + m->m[i][2] * in[2];
}

/* What the table is made from: the gamut mapping and both encodings. */
struct lut_ctx {
	const struct opts *o;
	struct pl_gamut_map_params gp;
	pl_matrix3x3 rgb2lms, lms2rgb, back;
	double kr_out, kb_out, white, black;
	int to709;
};

#define KR_IN 0.2627		/* the signal in: BT.2020 */
#define KB_IN 0.0593

static void lut_ctx_init(struct lut_ctx *x, const struct opts *o)
{
	const struct pl_raw_primaries *src = pl_raw_primaries_get(PL_COLOR_PRIM_BT_2020);

	x->o = o;
	x->to709 = !strcmp(o->gamut, "bt709");
	const struct pl_raw_primaries *dst =
		pl_raw_primaries_get(x->to709 ? PL_COLOR_PRIM_BT_709 : PL_COLOR_PRIM_DISPLAY_P3);
	x->white = o->display_peak;
	x->black = fmin(fmax(o->display_black, 0), x->white / 2);
	x->gp = (struct pl_gamut_map_params) {
		.function = pl_find_gamut_map_function(o->gamut_map),
		.input_gamut = *src,
		.output_gamut = *dst,
		.min_luma = (float)nits_to_pq(x->black),
		.max_luma = (float)nits_to_pq(x->white),
		.constants = { PL_GAMUT_MAP_CONSTANTS },
	};
	x->rgb2lms = pl_ipt_rgb2lms(src);
	x->lms2rgb = pl_ipt_lms2rgb(dst);
	/* p3: the mapped colour back in BT.2020 primaries, which the signal keeps */
	x->back = pl_get_color_mapping_matrix(dst, src, PL_INTENT_RELATIVE_COLORIMETRIC);
	x->kr_out = x->to709 ? 0.2126 : KR_IN;
	x->kb_out = x->to709 ? 0.0722 : KB_IN;
}

/* A BT.2020 R'G'B' signal (any value: see below) to the output's Y'CbCr codes. */
static void lut_map(const struct lut_ctx *x, const double in[3], double code[3])
{
	double sig[3], over[3], lin[3], lms[3], ipt[3], out[3];

	/* Most points of the Y'CbCr grid are outside the R'G'B' cube (no picture
	 * has them), but the picture's colours near the cube's faces, white among
	 * them, are interpolated from them. Such a point continues the mapping of
	 * the nearest colour of the cube in a straight line: that colour's result
	 * plus what the point is beyond it. */
	for (int c = 0; c < 3; c++) {
		sig[c] = fmin(1, fmax(0, in[c]));
		over[c] = in[c] - sig[c];
		lin[c] = disp_light(x->o, sig[c]) / 10000;
	}
	mat3(&x->rgb2lms, lin, lms);
	for (int c = 0; c < 3; c++)
		lms[c] = nits_to_pq(fmax(lms[c], 0) * 10000);
	mat3(&pl_ipt_lms2ipt, lms, ipt);
	float v[3] = { (float)ipt[0], (float)ipt[1], (float)ipt[2] };
	pl_gamut_map_sample(v, &x->gp);
	for (int c = 0; c < 3; c++)
		ipt[c] = v[c];
	mat3(&pl_ipt_ipt2lms, ipt, lms);
	for (int c = 0; c < 3; c++)
		lms[c] = pq_to_nits(lms[c]) / 10000;
	mat3(&x->lms2rgb, lms, out);
	for (int c = 0; c < 3; c++)	/* inside the display's gamut now, up to rounding */
		out[c] = fmin(x->white, fmax(x->black, out[c] * 10000)) / 10000;
	if (!x->to709) {
		double t[3] = { out[0], out[1], out[2] };
		mat3(&x->back, t, out);
	}
	for (int c = 0; c < 3; c++)
		sig[c] = disp_signal(x->o, out[c] * 10000) + over[c];
	double yo = x->kr_out * sig[0] + (1 - x->kr_out - x->kb_out) * sig[1] + x->kb_out * sig[2];
	code[0] = YC_Y0 + YC_YS * yo;
	code[1] = YC_C0 + YC_CS * (sig[2] - yo) / (2 * (1 - x->kb_out));
	code[2] = YC_C0 + YC_CS * (sig[0] - yo) / (2 * (1 - x->kr_out));
}

/* The grid's 8 points around a Y'CbCr code and their weights (trilinear). */
static void lut_cell(const double code[3], int k[8], double w[8])
{
	int i0[3];
	double f[3];

	for (int c = 0; c < 3; c++) {
		double p = fmin(VP_TM_LUT3D_SIDE - 1 - 1e-9, fmax(0, code[c] / 256));
		i0[c] = (int)p;
		f[c] = p - i0[c];
	}
	for (int n = 0; n < 8; n++) {
		int dy = n >> 2, db = (n >> 1) & 1, dr = n & 1;
		k[n] = ((i0[0] + dy) * VP_TM_LUT3D_SIDE + i0[1] + db) * VP_TM_LUT3D_SIDE + i0[2] + dr;
		w[n] = (dy ? f[0] : 1 - f[0]) * (db ? f[1] : 1 - f[1]) * (dr ? f[2] : 1 - f[2]);
	}
}

/* The table. Each point starts as the mapping of its own colour; the points
 * are then fitted (LUT_FIT_PASSES least-squares passes) to the mapping of
 * LUT_FIT_SAMPLES colours of the R'G'B' cube, a third of them dark and a
 * third near white, since a picture's colours are read between the points:
 * 17 points an axis is coarse for a gamma-encoded Y'CbCr signal, and the
 * points outside the cube are free to serve the ones inside.
 * 0: no table wanted (gamut bt2020). */
#define LUT_FIT_SAMPLES 120000
#define LUT_FIT_PASSES 12
static int build_lut3d(const struct opts *o, struct vp_tm_lut3d *l)
{
	const int N = VP_TM_LUT3D_SIDE, P = VP_TM_LUT3D_POINTS;
	struct lut_ctx x;

	memset(l, 0, sizeof(*l));
	l->version = VP_TM_VERSION;
	if (!strcmp(o->gamut, "bt2020"))
		return 0;
	lut_ctx_init(&x, o);
	double (*t)[3] = malloc(sizeof(*t) * P);
	struct fit { int k[8]; float w[8]; float want[3]; } *fs = malloc(sizeof(*fs) * LUT_FIT_SAMPLES);
	double (*num)[3] = malloc(sizeof(*num) * P), *den = malloc(sizeof(*den) * P);
	if (!t || !fs || !num || !den) {
		free(t); free(fs); free(num); free(den);
		return 0;
	}
	for (int iy = 0; iy < N; iy++)
		for (int ib = 0; ib < N; ib++)
			for (int ir = 0; ir < N; ir++) {
				double y = (fmin(4095, iy * 256.0) - YC_Y0) / YC_YS;
				double cb = (fmin(4095, ib * 256.0) - YC_C0) / YC_CS, cr = (fmin(4095, ir * 256.0) - YC_C0) / YC_CS;
				double sig[3];

				sig[0] = y + 2 * (1 - KR_IN) * cr;
				sig[2] = y + 2 * (1 - KB_IN) * cb;
				sig[1] = (y - KR_IN * sig[0] - KB_IN * sig[2]) / (1 - KR_IN - KB_IN);
				lut_map(&x, sig, t[(iy * N + ib) * N + ir]);
			}
	uint32_t seed = 12345;
	for (int i = 0; i < LUT_FIT_SAMPLES; i++) {
		double sig[3], code[3], want[3], w[8];

		for (int c = 0; c < 3; c++) {
			seed = seed * 1664525u + 1013904223u;
			double u = (seed >> 8) / 16777216.0;
			sig[c] = i % 3 == 0 ? u : i % 3 == 1 ? u * u : 1 - u * u;
		}
		double yi = KR_IN * sig[0] + (1 - KR_IN - KB_IN) * sig[1] + KB_IN * sig[2];
		code[0] = YC_Y0 + YC_YS * yi;
		code[1] = YC_C0 + YC_CS * (sig[2] - yi) / (2 * (1 - KB_IN));
		code[2] = YC_C0 + YC_CS * (sig[0] - yi) / (2 * (1 - KR_IN));
		lut_cell(code, fs[i].k, w);
		lut_map(&x, sig, want);
		for (int n = 0; n < 8; n++)
			fs[i].w[n] = (float)w[n];
		for (int c = 0; c < 3; c++)
			fs[i].want[c] = (float)want[c];
	}
	for (int pass = 0; pass < LUT_FIT_PASSES; pass++) {
		memset(num, 0, sizeof(*num) * P);
		memset(den, 0, sizeof(*den) * P);
		for (int i = 0; i < LUT_FIT_SAMPLES; i++) {
			double got[3] = { 0, 0, 0 };
			for (int n = 0; n < 8; n++)
				for (int c = 0; c < 3; c++)
					got[c] += fs[i].w[n] * t[fs[i].k[n]][c];
			for (int n = 0; n < 8; n++) {
				for (int c = 0; c < 3; c++)
					num[fs[i].k[n]][c] += fs[i].w[n] * (fs[i].want[c] - got[c]);
				den[fs[i].k[n]] += fs[i].w[n];
			}
		}
		for (int k = 0; k < P; k++)
			if (den[k] > 0)
				for (int c = 0; c < 3; c++)
					t[k][c] += num[k][c] / den[k];
	}
	/* Grey is exact without a fit (it lies on the grid's own points and the
	 * mapping keeps it); the fit must not move it: the grey axis is put back. */
	for (int iy = 0; iy < N; iy++) {
		double g = (fmin(4095, iy * 256.0) - YC_Y0) / YC_YS, sig[3] = { g, g, g };
		lut_map(&x, sig, t[(iy * N + N / 2) * N + N / 2]);
	}
	for (int k = 0; k < P; k++)
		for (int c = 0; c < 3; c++)
			l->data[k * 3 + c] = (__u16)fmin(4095, fmax(0, lround(t[k][c])));
	l->flags = VP_TM_LUT3D_ON;
	free(t); free(fs); free(num); free(den);
	return 1;
}

/* ---- a shot's chroma weight in the 3D LUT ---------------------------------------
 *
 * The output's colour (the signal's BT.2020 Y'CbCr) to the one the trim's
 * chroma weight asks for (see frame_trim): to light by the display's gamma,
 * to I P T by the matrices the module's Dolby Vision input uses the other way
 * (the kernel patch's vp_ipt_gmut and vp_ipt_in), I times 1 + a C, and back.
 * A point outside the R'G'B' cube continues the nearest colour of the cube,
 * as in lut_map. */
static const pl_matrix3x3 cw_lms2rgb = {{	/* L M S -> BT.2020 */
	{ 6632 / 2048.0, -4762 / 2048.0, 178 / 2048.0 },
	{ -1473 / 2048.0, 3846 / 2048.0, -325 / 2048.0 },
	{ -6 / 2048.0, -146 / 2048.0, 2200 / 2048.0 },
}};
static const pl_matrix3x3 cw_ipt2lms = {{	/* I P T -> L' M' S' */
	{ 1, 100 / 1024.0, 210 / 1024.0 },
	{ 1, -117 / 1024.0, 136 / 1024.0 },
	{ 1, 33 / 1024.0, -693 / 1024.0 },
}};

static void cw_map(const struct opts *o, const pl_matrix3x3 *rgb2lms, const pl_matrix3x3 *lms2ipt,
		   double a, const double code[3], double out[3])
{
	double y = (code[0] - YC_Y0) / YC_YS, cb = (code[1] - YC_C0) / YC_CS, cr = (code[2] - YC_C0) / YC_CS;
	double in[3], sig[3], over[3], lin[3], lms[3], ipt[3];

	in[0] = y + 2 * (1 - KR_IN) * cr;
	in[2] = y + 2 * (1 - KB_IN) * cb;
	in[1] = (y - KR_IN * in[0] - KB_IN * in[2]) / (1 - KR_IN - KB_IN);
	for (int c = 0; c < 3; c++) {
		sig[c] = fmin(1, fmax(0, in[c]));
		over[c] = in[c] - sig[c];
		lin[c] = disp_light(o, sig[c]);
	}
	mat3(rgb2lms, lin, lms);
	for (int c = 0; c < 3; c++)
		lms[c] = nits_to_pq(fmax(lms[c], 0));
	mat3(lms2ipt, lms, ipt);
	ipt[0] *= fmax(0, 1 + a * hypot(ipt[1], ipt[2]));
	mat3(&cw_ipt2lms, ipt, lms);
	for (int c = 0; c < 3; c++)
		lms[c] = pq_to_nits(fmin(1, fmax(0, lms[c])));
	mat3(&cw_lms2rgb, lms, lin);
	for (int c = 0; c < 3; c++)
		sig[c] = disp_signal(o, lin[c]) + over[c];
	double yo = KR_IN * sig[0] + (1 - KR_IN - KB_IN) * sig[1] + KB_IN * sig[2];
	out[0] = YC_Y0 + YC_YS * yo;
	out[1] = YC_C0 + YC_CS * (sig[2] - yo) / (2 * (1 - KB_IN));
	out[2] = YC_C0 + YC_CS * (sig[0] - yo) / (2 * (1 - KR_IN));
}

/* `base` (the gamut's table, or none) with the chroma weight `a` before it:
 * each point's colour is given its chroma weight and then looked up in
 * `base`, as the 3D LUT itself would. */
static void lut3d_cw(const struct opts *o, const struct vp_tm_lut3d *base, double a, struct vp_tm_lut3d *l)
{
	const int N = VP_TM_LUT3D_SIDE;
	pl_matrix3x3 rgb2lms = cw_lms2rgb, lms2ipt = cw_ipt2lms;

	if (a == 0) {
		*l = *base;
		return;
	}
	pl_matrix3x3_invert(&rgb2lms);
	pl_matrix3x3_invert(&lms2ipt);
	memset(l, 0, sizeof(*l));
	l->version = VP_TM_VERSION;
	l->flags = VP_TM_LUT3D_ON;
	for (int iy = 0; iy < N; iy++)
		for (int ib = 0; ib < N; ib++)
			for (int ir = 0; ir < N; ir++) {
				double code[3] = { fmin(4095, iy * 256.0), fmin(4095, ib * 256.0), fmin(4095, ir * 256.0) };
				double out[3];
				int at = (iy * N + ib) * N + ir;

				cw_map(o, &rgb2lms, &lms2ipt, a, code, out);
				if (base->flags & VP_TM_LUT3D_ON) {
					int k[8];
					double w[8], got[3] = { 0, 0, 0 };

					for (int c = 0; c < 3; c++)
						out[c] = fmin(4095, fmax(0, out[c]));
					lut_cell(out, k, w);
					for (int n = 0; n < 8; n++)
						for (int c = 0; c < 3; c++)
							got[c] += w[n] * base->data[k[n] * 3 + c];
					memcpy(out, got, sizeof(got));
				}
				for (int c = 0; c < 3; c++)
					l->data[at * 3 + c] = (__u16)fmin(4095, fmax(0, lround(out[c])));
			}
}

/* The 3D LUT sent to the module. Building one takes 1.5-4 s on the box
 * (measured 2026-12-08), so a change during a film is built on a thread
 * while the frame loop keeps making curves (lut3d_request, lut3d_poll), and
 * a change of anything else does not build one at all (the key). */
static struct {
	struct vp_tm_lut3d base;	/* the gamut's table (or none) */
	struct opts bo;			/* what it was built for */
	double cw;			/* the chroma weight in the table sent */
	struct vp_tm_lut3d sent;	/* the last table written */
	int have;
	int keep;			/* a table that changes nothing where none is wanted (lut3d_keep) */
	char key[160];			/* the base's inputs */
	pthread_t th;
	int running;			/* a build in flight */
	int done;			/* (atomic) it finished */
	struct opts o;			/* what it builds for */
	char bkey[160];
	struct vp_tm_lut3d built;
	int pending;			/* a newer request waits for it */
	struct opts next;
} lut3d;

/* the table's inputs (build_lut3d, lut_ctx_init, disp_signal) */
static void lut3d_key(const struct opts *o, char *k, size_t n)
{
	snprintf(k, n, "%s|%s|%s|%.9g|%.9g", o->gamut, o->gamut_map, o->gamma, o->display_peak, o->display_black);
}

/* The table that changes nothing. */
static void lut3d_identity(struct vp_tm_lut3d *l)
{
	const int N = VP_TM_LUT3D_SIDE;

	memset(l, 0, sizeof(*l));
	l->version = VP_TM_VERSION;
	l->flags = VP_TM_LUT3D_ON;
	for (int k = 0; k < VP_TM_LUT3D_POINTS; k++) {
		l->data[k * 3] = (__u16)fmin(4095, k / (N * N) * 256);
		l->data[k * 3 + 1] = (__u16)fmin(4095, k / N % N * 256);
		l->data[k * 3 + 2] = (__u16)fmin(4095, k % N * 256);
	}
}

/* The base with the chroma weight to the module, unless it is the table
 * there. `seq`: for that captured frame on (0: now). 1: a table went. */
static int lut3d_emit(int fd, uint32_t seq)
{
	static struct vp_tm_lut3d t;
	int on;

	lut3d_cw(&lut3d.bo, &lut3d.base, lut3d.cw, &t);
	if (lut3d.keep && !(t.flags & VP_TM_LUT3D_ON))
		lut3d_identity(&t);
	on = t.flags & VP_TM_LUT3D_ON;
	if (lut3d.have && on == (int)(lut3d.sent.flags & VP_TM_LUT3D_ON) &&
	    (!on || !memcmp(t.data, lut3d.sent.data, sizeof(t.data))))
		return 0;
	t.seq = seq;
	if (seq)
		t.flags |= VP_TM_LUT3D_SEQ;
	if (write(fd, &t, sizeof(t)) != sizeof(t)) {
		printf("vpd: 3D LUT: %s\n", strerror(errno));
		return 0;
	}
	lut3d.sent = t;
	lut3d.have = 1;
	return 1;
}

/* A base built for `k` (and `o`) to the module. */
static void lut3d_write(int fd, const struct opts *o, const struct vp_tm_lut3d *t, const char *k)
{
	lut3d.base = *t;
	lut3d.bo = *o;
	snprintf(lut3d.key, sizeof(lut3d.key), "%s", k);
	if (lut3d_emit(fd, 0))
		printf("vpd: colours %s\n", t->flags ? "mapped into the display's gamut (3D LUT)" : "as BT.2020 (no 3D LUT)");
}

/* A frame's chroma weight (frame_trim's a): a table when it is another than
 * the last frame's, from the captured frame `seq` on (0: now). */
static void lut3d_chroma(int fd, double a, uint32_t seq)
{
	static unsigned int made;

	if (a == lut3d.cw || !lut3d.have)
		return;
	lut3d.cw = a;
	if (lut3d_emit(fd, seq) && (++made <= 5 || made % 50 == 0))
		printf("vpd: Dolby Vision chroma weight %+.3f (3D LUT; %u tables so far)\n", a, made);
}

/* While a film's frames carry trims, the table stays on also where a shot
 * needs none (the output BT.2020, no chroma weight): one that changes
 * nothing. A table is written over another between two frames, but turned on
 * or off in the middle of one (lut3d.c), so with none between them each shot
 * with a weight began and ended part way down a frame. Off again LUT_KEEP
 * frames after the last with trims. (The film's first table still has to be
 * turned on: this one, as its first frames come.) */
#define LUT_KEEP 240
static void lut3d_keep(int fd, int trims)
{
	static unsigned idle;

	if (!lut3d.have)
		return;
	if (trims) {
		idle = 0;
		if (lut3d.keep)
			return;
		lut3d.keep = 1;
	} else {
		if (!lut3d.keep || lut3d.cw != 0 || ++idle < LUT_KEEP)
			return;
		lut3d.keep = 0;
		idle = 0;
	}
	lut3d_emit(fd, 0);
}

/* Now, on this thread: at start and at exit. */
static void send_lut3d(int fd, const struct opts *o)
{
	static struct vp_tm_lut3d now;
	char k[160];

	lut3d_key(o, k, sizeof(k));
	if (lut3d.have && !strcmp(k, lut3d.key))
		return;
	build_lut3d(o, &now);
	lut3d_write(fd, o, &now, k);
}

static void *lut3d_worker(void *arg)
{
	(void)arg;
	build_lut3d(&lut3d.o, &lut3d.built);
	__atomic_store_n(&lut3d.done, 1, __ATOMIC_RELEASE);
	return NULL;
}

/* A settings reload: the table for `o`, built on a thread. */
static void lut3d_request(int fd, const struct opts *o)
{
	char k[160];

	lut3d_key(o, k, sizeof(k));
	if (lut3d.running) {			/* the one in flight is then out of date */
		lut3d.pending = strcmp(k, lut3d.bkey) != 0;
		lut3d.next = *o;
		return;
	}
	if (lut3d.have && !strcmp(k, lut3d.key))
		return;
	lut3d.o = *o;
	snprintf(lut3d.bkey, sizeof(lut3d.bkey), "%s", k);
	__atomic_store_n(&lut3d.done, 0, __ATOMIC_RELAXED);
	if (pthread_create(&lut3d.th, NULL, lut3d_worker, NULL)) {
		send_lut3d(fd, o);		/* no thread: as before */
		return;
	}
	lut3d.running = 1;
}

/* Each frame: a finished build to the module (or the newer one started). */
static void lut3d_poll(int fd)
{
	if (!lut3d.running || !__atomic_load_n(&lut3d.done, __ATOMIC_ACQUIRE))
		return;
	pthread_join(lut3d.th, NULL);
	lut3d.running = 0;
	if (lut3d.pending) {
		lut3d.pending = 0;
		lut3d_request(fd, &lut3d.next);
		return;
	}
	lut3d_write(fd, &lut3d.o, &lut3d.built, lut3d.bkey);
}

/* Exit: no build left running. */
static void lut3d_finish(void)
{
	if (lut3d.running) {
		pthread_join(lut3d.th, NULL);
		lut3d.running = 0;
	}
}

/* --dump-lut3d 1: the table, one JSON line: {"on":0|1,"data":[...]} (for tests). */
static int dump_lut3d(const struct opts *o)
{
	static struct vp_tm_lut3d l;

	static struct vp_tm_lut3d b;

	build_lut3d(o, &b);
	lut3d_cw(o, &b, o->trim_cw, &l);
	printf("{\"on\":%d,\"gamut\":\"%s\",\"data\":[", (int)(l.flags & VP_TM_LUT3D_ON), o->gamut);
	for (int i = 0; i < VP_TM_LUT3D_POINTS * 3; i++)
		printf("%s%u", i ? "," : "", l.data[i]);
	printf("]}\n");
	return 0;
}

/* --dump-curve "peak_nits,avg_nits": the curve these settings give for that
 * source peak and average, one JSON line per LUT point: the input (nits),
 * the gain written, the output curve's input there (share of its axis), the
 * signal (0-1) and the light a display of this gamma, white and black makes
 * of it (nits). For tests: no device, no kernel. */
static int dump_curve(const char *arg, const struct opts *o)
{
	double peak = 0, avg = 0;
	if (sscanf(arg, "%lf,%lf", &peak, &avg) != 2 || peak <= 0) {
		fprintf(stderr, "vpd: --dump-curve peak_nits,avg_nits\n");
		return 2;
	}
	const struct pl_tone_map_function *fn = pl_find_tone_map_function(o->curve);
	light.on = o->light > 0;		/* as light_configure(), without its log line */
	light.floor = light.on ? light_floor(o) : 1;
	dv_input = o->dv_curve > 0 && o->dvc[1] > 0;	/* as dv_room_frame, for a level 1 given by hand */
	/* as hp_room_frame, for a film's curve given by hand; hp_room by hand: the
	 * room another scene of the film left in force */
	hp_room = fmax(o->hpc[0] >= 1 || o->hp_plain > 0 ? CURVE_ROOM_MAX : 0, o->hp_room_hand);
	{
		double t[TRIM_N] = { o->trim_s, o->trim_o, o->trim_p, 1, 0, 0, o->trim_own };

		trim_room = trim_need(o, t);	/* as the engine, for a trim given by hand */
	}
	double out_scale = light_out_scale(o);
	struct vp_tm_curve c;
	int oe[OE_POINTS];
	double white = o->display_peak, black = fmin(fmax(o->display_black, 0), white / 2);

	struct opts ob = *o;
	ob.boost_ev = dark_boost_ev(o, peak);
	/* as the engine: the peak not below the floor (the boost is from the peak given) */
	make_curve(&ob, fn, out_scale, fmax(peak, pq_to_nits(peak_floor(o))), nits_to_pq(avg), 0, &c);
	build_oe(oe, o->gamma, out_scale, white, black);
	printf("{\"out_scale\":%.4f,\"gain_min\":%g,\"boost_ev\":%.3f}\n", out_scale, o->gain_min, ob.boost_ev);
	for (int i = 1; i < VP_TM_POINTS; i++) {
		/* the output curve's input: where the gain puts this point on its axis */
		double ax = fmin(1, c.gain[i] / (double)VP_TM_GAIN_ONE * x_nits[i] / 10000);
		int k = 0;
		while (k < OE_POINTS - 2 && x_nits[k + 1] / 10000 < ax)
			k++;
		double x0 = x_nits[k] / 10000, x1 = x_nits[k + 1] / 10000;
		double v = (oe[k] + (oe[k + 1] - oe[k]) * fmin(1, fmax(0, (ax - x0) / (x1 - x0)))) / 4095;
		double l = disp_light(o, v);
		struct curve tp;
		curve_params(&ob, fn, fmax(peak, pq_to_nits(peak_floor(o))), nits_to_pq(avg), &tp);
		/* want: the curve itself, before the gain's whole number and ceiling */
		printf("{\"x\":%.6g,\"gain\":%u,\"ax\":%.6f,\"v\":%.5f,\"nits\":%.5f,\"want\":%.5f}\n",
		       x_nits[i], c.gain[i], ax, v, l, curve_sample(&ob, &tp, x_nits[i]));
	}
	return 0;
}

#define RECORD "/run/symphonyvp/record"		/* "<until epoch s>": record until then */
#define RECORD_OUT "/run/symphonyvp/record.jsonl"
#define RECORD_MAX_BYTES (64L << 20)

/* The tagged curves written last, by sequence number: what status reports
 * while the look-ahead makes the curves. */
struct sent_curve {
	double shows;			/* when it was thought its frame would be shown (monotonic s) */
	uint32_t seq;
	int have;
	double peak_nits, boost_ev;
	struct vp_tm_curve c;
};
static struct sent_curve sent[LA_MAX];

/* The frames leaving the look-ahead window (more than `n` queued, or all
 * with flush) get their curves, tagged with their sequence numbers. */
/* The frames the live window holds before one leaves with its curve:
 * LA_EARLY fewer than the module holds. The module's queue settles at its
 * depth plus one or, at some starts of a picture, at the depth alone
 * (measured 2026-12-15: one play in five of a clip started over and over;
 * that play's curves each came one frame after their frame was shown, for
 * its whole length, curves_fallback counting every frame). A curve made
 * two frames sooner is there before its frame either way. */
#define LA_EARLY 2
static unsigned int la_window(const struct opts *o)
{
	unsigned int n = o->lookahead > 0 ? (unsigned int)o->lookahead : 0;

	return n > 2 * LA_EARLY ? n - LA_EARLY : n;
}

/* Frames from now until the look-ahead's frame leaving is shown. The module
 * shows a frame `lookahead` frames after it was captured (hold.c), and
 * `after` frames have been captured since: those still in the window and
 * those hpr holds. */
static unsigned int la_shown_in(const struct opts *o, unsigned int after)
{
	unsigned int n = o->lookahead > 0 ? (unsigned int)o->lookahead : 0;

	return n > after ? n - after : 0;
}

/* Light modulation: the level a frame just measured by `e` (its step `st`)
 * will need, as far as known when it is captured. */
static double level_at_capture(const struct opts *o, const struct pl_tone_map_function *fn,
			       const struct engine *e, const struct step *st, const struct vp_tm_frame *f)
{
	struct opts ob = *o;

	ob.boost_ev = dark_boost_ev(o, pq_to_nits(e->s_raw));
	opts_trim(&ob, st);
	return light_need(&ob, fn, st->src_peak, e->s_cavg, f,
			  curve_out(&ob, fn, st->src_peak, e->s_cavg, pq_to_nits(st->raw_peak_pq)));
}

/* A black picture: next to nothing in it (1 pixel in 5000) at half a nit or
 * more, now, for the last second, and in every frame the look-ahead holds (half
 * a second at least). Nothing on the screen can show the light move then. (Not
 * by the frame's peak: that is never figured below the display's own.) */
#define LIGHT_BLACK_BIN 16	/* of VP_TM_BINS in PQ: 0.6 nit */
static int black_frame(const struct vp_tm_frame *f)
{
	double all = 0, lit = 0;

	for (int i = 0; i < VP_TM_BINS; i++) {
		all += f->hist[i];
		if (i >= LIGHT_BLACK_BIN)
			lit += f->hist[i];
	}
	return all > 0 && lit <= all / 5000;
}

static void light_black(const struct opts *o, const struct la_frame *x, const struct la *la, const struct hpr *held,
			double mono)
{
	int black = o->light_deep > 0 && black_frame(&x->f);
	double ahead = (la->count + held->count) * light.frame_s;

	if (!black)
		light.black_since = 0;
	else if (light.black_since <= 0)
		light.black_since = mono;
	for (unsigned int q = 0; black && q < la->count; q++)
		black = black_frame(&la->w[(la->head + q) % LA_MAX].f);
	for (unsigned int q = 0; black && q < held->count; q++)
		black = black_frame(&held->q[(held->head + q) % HPR_MAX]);
	light.deep = black && ahead >= 0.5 && mono - light.black_since >= 1;
}

/* `held`: the frames captured after the window's, not in it yet (hpr). */
static void la_drain(int fd, struct la *la, const struct hpr *held, const struct opts *o,
		     const struct pl_tone_map_function *fn,
		     double out_scale, unsigned int n, int flush, double mono, FILE *rec)
{
	struct la_frame x;
	double pk, avg, raw, over;

	while (la_pop(la, o, n, flush, &x, &pk, &avg, &raw, &over)) {
		struct vp_tm_curve tc;
		double boost = dark_boost_ev(o, raw);
		if (o->dv_top <= 0)
			over = 0;
		if (light.on) {		/* the frame shown: its level with its own curve */
			struct opts ob = *o;
			ob.boost_ev = boost;
			opts_trim(&ob, &x.st);
			ob.dv_over = over;
			x.lvl = light_need(&ob, fn, pk, avg, &x.f,
					   curve_out(&ob, fn, pk, avg, pq_to_nits(x.st.raw_peak_pq)));
		}
		/* Only while frames are tone mapped (HDR): on SDR nothing
		 * compensates, so nothing is asked for and the controller gives
		 * the light back. */
		if (light.on && mono - light.shown_at < 1.0) {	/* the window ahead decides */
			/* What is asked for now moves the light light_lead_ms on at the
			 * soonest: the frames from there count. A cut is acted on
			 * light_cut_ahead_ms before it is shown, for the move to land
			 * on it (light.at), and what counts then is its own scene. */
			static uint32_t cut_seen;
			int all = (int)(la->count + held->count), shown = (int)la_shown_in(o, all);
			int start = (int)lround(o->light_lead_ms / 1000 / light.frame_s) - shown;
			int ahead = (int)lround(o->light_cut_ahead_ms / 1000 / light.frame_s) - shown;
			int cut = 0, end = (int)la->count + 1, cuts_only = light_at_cuts(o);
			double need = 0, first = now_real() + shown * light.frame_s + light.show_off;

			start = start > all ? all : start < 0 ? 0 : start;
			ahead = ahead > all ? all : ahead < start ? start : ahead;
			for (int n = 0; n <= (int)la->count; n++) {
				const struct la_frame *w = !n ? &x : &la->w[(la->head + n - 1) % LA_MAX];

				if (!w->st.la_break && !w->st.cut)
					continue;
				if (n <= ahead && (int32_t)(w->f.seq - cut_seen) > 0) {
					cut = 1;
					cut_seen = w->f.seq;
					/* the picture's change done by the cut's frame, not begun in the one before */
					light.cut_at = first + n * light.frame_s -
						       fmin(o->light_ramp_ms / 1000, light.frame_s) * 0.7;
				}
				if (w->f.seq == cut_seen)
					start = n > start ? n : start;
				else if (n > start && cuts_only) {
					end = n;	/* the scene after the next cut waits for that cut */
					break;
				}
			}
			for (int n = start; n < end; n++)
				need = fmax(need, n ? la->w[(la->head + n - 1) % LA_MAX].lvl : x.lvl);
			/* (cuts among those held are not known yet) */
			for (unsigned int q = 0; q < held->count && (!cuts_only || start > (int)la->count); q++)
				need = fmax(need, held->lvl[(held->head + q) % HPR_MAX]);
			light_black(o, &x, la, held, mono);
			light_step(o, need, cut, mono);
		}
		/* (the frame leaving is the next one shown, not the last: timed la->count
		 * frames on, the compensation ran a look-ahead early) */
		double shown_in = la_shown_in(o, la->count + held->count) * light.frame_s;
		struct opts oc = light_opts(o, now_real() + shown_in + light.show_off);
		oc.boost_ev = boost;
		opts_trim(&oc, &x.st);
		oc.dv_over = over;
		make_curve(&oc, fn, out_scale, pk, avg, x.f.frame, &tc);
		govern(&gov_live, o, &tc, x.st.la_break || x.st.cut, pq_to_nits(x.st.raw_peak_pq),
		       out_scale * oc.display_peak / o->display_peak, NULL, NULL);
		if (room_test_n) {
			static double made_at;

			if (out_scale != made_at)
				printf("vpd: room test: first curve for scale %.3f is frame %u\n", out_scale, x.f.seq);
			made_at = out_scale;
		}
		tc.seq = x.f.seq;
		tc.flags = VP_TM_CURVE_SEQ;
		oe_send(fd, x.f.seq);	/* a new output curve goes with the first gains made for it */
		if (write(fd, &tc, sizeof(tc)) != sizeof(tc))
			printf("vpd: write: %s\n", strerror(errno));
		lut3d_keep(fd, o->dv_trim > 0 && trims_of(&x.f));
		lut3d_chroma(fd, x.st.trim[4], x.f.seq);
		struct sent_curve *sc = &sent[x.f.seq % LA_MAX];
		struct timespec at;

		clock_gettime(CLOCK_MONOTONIC, &at);
		sc->shows = at.tv_sec + at.tv_nsec / 1e9 + shown_in;
		sc->seq = x.f.seq;
		sc->have = 1;
		sc->peak_nits = pk;
		sc->boost_ev = boost;
		sc->c = tc;
		if (rec)	/* the peak this frame's curve is made for */
			fprintf(rec, "{\"k\":2,\"s\":%u,\"sp\":%.1f,\"cut\":%d}\n", x.f.seq, pk,
				x.st.cut || x.st.la_break);
	}
}

int main(int argc, char **argv)
{
	struct opts o = {
		.display_peak = 200, .display_black = 0.005, .percentile = 99.995,
		.smoothing = 20, .scene_low = 1.0, .scene_high = 3.0, .fixed_peak = 0,
		.log_s = 60, .brightness_ev = 0, .contrast = 0.5, .knee = 0.4, .curve = "spline", .gamma = "2.2",
		.gamut = "bt2020", .gamut_map = "perceptual",
		.light_fall = 0.5, .light_headroom = 1.05, .light_hold = 0, .light_delay_ms = 0, .light_ramp_ms = 0,
		.gain_min = VP_TM_GAIN_MIN,
		.knee_default = 0.4, .knee_min = 0.1, .knee_max = 0.8, .slope_tuning = 1.5,
		.knee_offset = 1.0, .linear_knee = 0.3, .slope_offset = 0.2, .la_cut = 1.0, .la_open = LA_OPEN, .la_fall = LA_FALL, .governor = GOVERNOR, .dv_peak = 1, .hp_peak = 1, .hp_curve = 2, .dv_curve = 1, .trim_s = 1, .trim_o = 0, .trim_p = 1, .trim_sat = 1,
	};
	const char *config = NULL, *status = NULL, *replay_in = NULL, *dump = NULL, *dump_lut = NULL;
	if (getenv("VPD_ROOM_TEST"))
		room_test_n = (unsigned)atoi(getenv("VPD_ROOM_TEST"));
	for (int a = 1; a < argc; a++) {
		const char *k = argv[a], *v = a + 1 < argc ? argv[a + 1] : NULL;
		if (!v || strncmp(k, "--", 2))
			goto usage;
		if (!strcmp(k, "--config"))
			config = v;
		else if (!strcmp(k, "--status"))
			status = v;
		else if (!strcmp(k, "--replay"))
			replay_in = v;
		else if (!strcmp(k, "--dump-curve"))
			dump = v;
		else if (!strcmp(k, "--dump-lut3d"))
			dump_lut = v;
		else {
			char name[32];
			snprintf(name, sizeof(name), "%s", k + 2);
			for (char *c = name; *c; c++)
				if (*c == '-')
					*c = '_';
			if (set_opt(&o, name, v) != 1) {
				fprintf(stderr, "vpd: bad option %s %s\n", k, v);
				goto usage;
			}
		}
		a++;
	}
	struct fstamp config_stamp = { 0 };
	if (config) {
		config_stamp = stamp_of(config);
		read_config(&o, config);
	}
	make_x_axis();
	if (replay_in)
		return replay(replay_in, &o);
	if (dump)
		return dump_curve(dump, &o);
	if (dump_lut)
		return dump_lut3d(&o);
	/* set_opt checked every value; the curve name is known to libplacebo. */
	const struct pl_tone_map_function *fn = pl_find_tone_map_function(o.curve);
	/* sigaction without SA_RESTART: a read() waiting for a frame returns
	 * EINTR (glibc's signal() restarts it, so with no frames vpd never stopped) */
	struct sigaction sa = { .sa_handler = on_signal };
	sigemptyset(&sa.sa_mask);
	sigaction(SIGTERM, &sa, NULL);
	sigaction(SIGINT, &sa, NULL);
	setvbuf(stdout, NULL, _IOLBF, 0);

	light_configure(&o);
	double out_scale = light_out_scale(&o);   /* output curve: white at 1/out_scale */
	if (set_oe_now(o.gamma, out_scale, o.display_peak, o.display_black) < 0)
		printf("vpd: cannot set the output curve (%s): %s\n", OE_PARAM, strerror(errno));

	int fd = open(VP_TM_DEVICE, O_RDWR);
	if (fd < 0) {
		printf("vpd: open %s: %s\n", VP_TM_DEVICE, strerror(errno));
		return 1;
	}
	describe_opts(&o, out_scale);
	send_lut3d(fd, &o);

	struct engine eng = { .s_peak = -1 };
	static struct la la;                  /* look-ahead window (captured frames) */
	static struct hpr hpr;                /* ... and, before it, an HDR10+ input's figures put right */
	static struct {
		uint32_t seq;
		struct vp_tm_hp hp;
	} hp_eff[LA_MAX];                     /* the figures each captured frame left hpr with, by seq */
	double captured_at = -10;             /* monotonic s of the last captured record */
	la_reset(&la);
	hpr_init(&hpr);
	/* light modulation: the frames hpr holds, measured as HDR10 is (their
	 * figures are not on them yet), for the level each will need */
	struct engine held_eng = { .s_peak = -1, .lldv_quiet = 1 };
	FILE *rec = NULL;                     /* a recording in progress */
	double rec_until = 0;
	uint32_t house_every = 0, status_every = 0, s_n = 0, s_applied = 0, s_cuts = 0;
	/* Frames shown and records lost. The module numbers every frame it
	 * shows but sends no record for the few its black bar search measures
	 * through another window (about 50 a minute): a gap in the numbers is
	 * not a lost frame. Shown: how far the numbers moved. Lost: the records
	 * the module dropped because this reader was slow (its `dropped`). */
	uint32_t s_shown = 0, shown = 0, s_drop0 = module_dropped(), drop0 = s_drop0;
	int have_last = 0;
	struct timespec s_t0;
	clock_gettime(CLOCK_MONOTONIC, &s_t0);
	uint32_t last = 0, n = 0, applied = 0, cuts = 0;
	double peak_pq = 0, avg_pq = 0;
	struct timespec t0;
	clock_gettime(CLOCK_MONOTONIC, &t0);

	while (!stop_requested) {
		struct vp_tm_frame f;
		ssize_t r = read(fd, &f, sizeof(f));
		if (r != sizeof(f)) {
			if (r < 0 && errno == EINTR)
				continue;
			printf("vpd: read: %s\n", r < 0 ? strerror(errno) : "short");
			break;
		}
		if (f.version != VP_TM_VERSION) {
			printf("vpd: tonemap.ko speaks version %u, this vpd %u\n", f.version, VP_TM_VERSION);
			break;
		}
		struct timespec mt;
		clock_gettime(CLOCK_MONOTONIC, &mt);
		double mono = mt.tv_sec + mt.tv_nsec / 1e9;
		lut3d_poll(fd);
		oe_late(fd);
		/* Housekeeping every 6th record of either kind (captured frames
		 * alone, look-ahead with nothing shown, do it too). */
		if (++house_every >= 6) {
			house_every = 0;
			/* A recording asked for (vpapi writes RECORD with its end time). */
			if (!rec) {
				char buf[64] = "";
				FILE *rf = fopen(RECORD, "r");
				if (rf) {
					if (!fgets(buf, sizeof(buf), rf))
						buf[0] = 0;
					fclose(rf);
					rec_until = strtod(buf, NULL);
					struct timespec rt;
					clock_gettime(CLOCK_REALTIME, &rt);
					if (rec_until <= rt.tv_sec)	/* asked for while no HDR came: over */
						unlink(RECORD);
					else if ((rec = fopen(RECORD_OUT ".tmp", "w"))) {
						opts_json(rec, &o);
						rename(RECORD_OUT ".tmp", RECORD_OUT);
						printf("vpd: recording\n");
					}
				}
			} else if (access(RECORD, F_OK) != 0) {	/* stopped early */
				fclose(rec);
				rec = NULL;
				printf("vpd: recording stopped\n");
			}
			/* The share the projector reached (vpapi, from the controller). */
			if (!light.on)
				light.applied = 1;
			/* A changed config file applies from the next frame. */
			struct fstamp m;
			if (config && !stamp_same(m = stamp_of(config), config_stamp)) {
				config_stamp = m;
				read_config(&o, config);
				/* the window is kept (a reset would leave the frames in it
				 * without their curves); a shorter look-ahead drains at the
				 * next frame, none at all drains now */
				fn = pl_find_tone_map_function(o.curve);
				light_configure(&o);
				trim_room = trim_need(&o, trim_last);
				if (o.lookahead <= 0 || o.hp_curve <= 0)
					hp_room = 0;	/* no film's own curve without them */
				if (o.dv_curve <= 0 || fixed_of(&o) > 0)
					dv_input = 0;	/* Dolby's own curve switched off: its room goes with it, at once */
				out_scale = light_out_scale(&o);
				if (set_oe(o.gamma, out_scale, o.display_peak, o.display_black) < 0)
					printf("vpd: cannot set the output curve: %s\n", strerror(errno));
				describe_opts(&o, out_scale);
				if (o.lookahead <= 0 && (la.count || hpr.count)) {
					struct vp_tm_frame g;

					while (hpr_pop(&hpr, 0, 1, &g))
						la_push(&la, &o, &g);
					la_drain(fd, &la, &hpr, &o, fn, out_scale, 0, 1, mono, rec);
					la_reset(&la);
					hpr_reset(&hpr);
					held_eng.s_peak = -1;
				}
				lut3d_request(fd, &o);
			}
		}
		if (dv_room_frame(&o, &f)) {
			/* Dolby's own curve begins or ends: its own room in the shadows */
			out_scale = light_out_scale(&o);
			if (set_oe(o.gamma, out_scale, o.display_peak, o.display_black) < 0)
				printf("vpd: cannot set the output curve: %s\n", strerror(errno));
			printf("vpd: Dolby Vision curve %s: output scale %.3f\n", dv_input ? "in use" : "no longer in use", out_scale);
		}
		if (trim_room_frame(&o, &f)) {
			/* a trim that needs more (or no more) room in the shadows: the
			 * output curve and every gain from here for the new scale */
			out_scale = light_out_scale(&o);
			if (set_oe(o.gamma, out_scale, o.display_peak, o.display_black) < 0)
				printf("vpd: cannot set the output curve: %s\n", strerror(errno));
			printf("vpd: Dolby Vision trim: room for %.2fx in the shadows, output scale %.3f\n", trim_room, out_scale);
		}
		if (room_test_n && f.kind == VP_TM_SHOWN) {
			static unsigned room_test_i;

			if (++room_test_i >= room_test_n) {
				room_test_i = 0;
				room_test = room_test > 1 ? 1 : 2;
				out_scale = light_out_scale(&o);
				if (set_oe(o.gamma, out_scale, o.display_peak, o.display_black) < 0)
					printf("vpd: cannot set the output curve: %s\n", strerror(errno));
				printf("vpd: room test: %.0fx, output scale %.3f, set at shown frame %u\n", room_test, out_scale, f.seq);
			}
		}
		if (f.kind == VP_TM_CAPTURED) {
			/* Look-ahead: measured when captured; the frames leaving the
			 * window get their curves, tagged, before they are shown. */
			if (captured_at > 0 && mono - captured_at < 0.2)	/* the frame period, smoothed */
				light.frame_s += 0.05 * ((mono - captured_at) - light.frame_s);
			captured_at = mono;
			if (light.on)
				light_poll_applied(&o);
			if (o.lookahead > 0) {
				unsigned int win = la_window(&o), hold;
				struct vp_tm_frame g;

				while (!hpr_push(&hpr, &f))	/* full: cannot be, the hold is shorter */
					if (hpr_pop(&hpr, 0, 1, &g))
						la_push(&la, &o, &g);
				hold = hpr_hold(&hpr, win);
				while (hpr_pop(&hpr, hold, 0, &g)) {
					hp_eff[g.seq % LA_MAX].seq = g.seq;
					hp_eff[g.seq % LA_MAX].hp = g.hp;
					if (hp_room_frame(&o, &g)) {
						/* the film's own curves begin, need more room in the
						 * shadows, or have ended: the output curve and every
						 * gain from here for the new scale */
						out_scale = light_out_scale(&o);
						if (set_oe(o.gamma, out_scale, o.display_peak, o.display_black) < 0)
							printf("vpd: cannot set the output curve: %s\n", strerror(errno));
						printf("vpd: HDR10+ curve: room for %.2fx in the shadows, output scale %.3f\n", hp_room, out_scale);
					}
					if (!la_push(&la, &o, &g))
						continue;
					if (light.on) {		/* the level the new frame will need, as far as known now */
						struct la_frame *nf = &la.w[(la.head + la.count - 1) % LA_MAX];

						nf->lvl = level_at_capture(&o, fn, &la.e, &nf->st, &nf->f);
					}
				}
				if (light.on && hpr.count) {
					/* The frame just captured is held for its figures (hpr), not
					 * in the window yet: its level now, or the light rose for a
					 * highlight only as its frame left hpr, with most of the
					 * look-ahead gone (all of it at a look-ahead of the hold's
					 * depth). */
					struct vp_tm_frame plain = f;
					struct vp_tm_curve unused;
					struct step hs;

					memset(&plain.hp, 0, sizeof(plain.hp));
					hpr.lvl[(hpr.head + hpr.count - 1) % HPR_MAX] =
						engine_frame(&held_eng, &o, NULL, 1, &plain, &unused, &hs) ?
						level_at_capture(&o, fn, &held_eng, &hs, &f) : 0;
				}
				/* the frames hpr holds are part of the look-ahead's count */
				la_drain(fd, &la, &hpr, &o, fn, out_scale, win - (hpr.count < win ? hpr.count : win), 0, mono, rec);
			}
			if (rec) {
				struct step cs = { 0 };
				struct engine ce = { .s_peak = 0 };
				struct timespec rt;
				clock_gettime(CLOCK_REALTIME, &rt);
				measure(f.hist, o.percentile, peak_floor(&o), &cs.peak_pq, &cs.avg_pq, &cs.active, NULL);
				frame_json(rec, f.frame, rt.tv_sec + rt.tv_nsec / 1e9, &cs, &ce, &f);
			}
			continue;
		}
		light.shown_at = mono;		/* a frame the curve is applied to */
		if (sent[f.seq % LA_MAX].have && sent[f.seq % LA_MAX].seq == f.seq) {
			/* When it was shown, beside when it was thought it would be: the
			 * picture's change for the light must come with the light. */
			double off = f.time_ns / 1e9 - sent[f.seq % LA_MAX].shows;

			if (fabs(off) < 0.5) {
				light.show_off += 0.02 * (off - light.show_off);
				light.off_sum += off;
				light.off_sq += off * off;
				light.off_n++;
			}
		}
		int ahead = o.lookahead > 0 && mono - captured_at < 1.0;
		if (ahead)
			la_shown(&la, &o, &f);	/* the chip's count of a frame the look-ahead measured */
		if (ahead != la_active) {
			la_active = ahead;
			/* on: the frames captured before the first one shown keep
			 * their place (their curves are made as they leave) */
			if (!ahead) {
				la_reset(&la);
				hpr_reset(&hpr);
				held_eng.s_peak = -1;
			}
			gov_reset(&gov_live);
			printf("vpd: look-ahead %s\n", ahead ? "on: curves made before frames are shown"
				: o.lookahead > 0 ? "set, but no frames measured at capture: reacting as before"
				: "off");
		}
		{
			uint32_t step = have_last && f.frame > last ? f.frame - last : 1;

			s_shown += step;
			shown += step;
		}
		have_last = 1;
		last = f.frame;
		n++;
		s_n++;
		applied += f.source != 0;	/* 1 the newest curve, 2 its own tagged one */
		s_applied += f.source != 0;

		struct vp_tm_curve c;
		struct step st;
		if (light.on)
			light_poll_applied(&o);
		struct opts oc = light_opts(&o, now_real());
		eng.lldv_quiet = ahead;		/* look-ahead counted this picture when captured */
		{
			/* An HDR10+ input's figures as hpr put them on this frame when it
			 * was captured; none without the look-ahead (as they arrive they
			 * belong to an earlier picture). `raw` keeps them for a recording. */
			struct vp_tm_hp raw = f.hp;
			int ok;

			if (ahead && f.seq && hp_eff[f.seq % LA_MAX].seq == f.seq)
				f.hp = hp_eff[f.seq % LA_MAX].hp;
			else
				memset(&f.hp, 0, sizeof(f.hp));
			ok = engine_frame(&eng, &oc, fn, out_scale, &f, &c, &st);
			film_now = ok && st.hpc[0] >= 1;
			hp_shape_now = ok && st.hp_plain;
			dolby_now = ok && !film_now && st.dvc[1] > 0;
			f.hp = raw;
			if (!ok)
				continue;
		}
		if (light.on && !ahead) {	/* reacting: this frame alone decides */
			struct opts ob = o;
			ob.boost_ev = st.boost_ev;
			opts_trim(&ob, &st);
			light_step(&o, light_need(&ob, fn, st.src_peak, eng.s_cavg, &f,
						  curve_out(&ob, fn, st.src_peak, eng.s_cavg,
							    pq_to_nits(st.raw_peak_pq))), st.cut, mono);
		}
		peak_pq = st.peak_pq;
		avg_pq = st.avg_pq;
		if (st.cut) {
			cuts++;
			s_cuts++;
		}
		double src_peak = st.src_peak, active = st.active, s_peak = eng.s_peak;
		if (rec) {
			struct timespec rt;
			clock_gettime(CLOCK_REALTIME, &rt);
			double now = rt.tv_sec + rt.tv_nsec / 1e9;
			frame_json(rec, f.frame, now, &st, &eng, &f);
			if (now >= rec_until || ftell(rec) > RECORD_MAX_BYTES) {
				fclose(rec);
				rec = NULL;
				unlink(RECORD);
				printf("vpd: recording ended\n");
			}
		}
		if (!ahead)
			govern(&gov_live, &o, &c, st.cut, pq_to_nits(st.raw_peak_pq),
			       out_scale * oc.display_peak / o.display_peak, NULL, NULL);
		if (!ahead)
			oe_send(fd, 0);
		if (!ahead && write(fd, &c, sizeof(c)) != sizeof(c))	/* look-ahead wrote its own */
			printf("vpd: write: %s\n", strerror(errno));
		if (!ahead) {
			lut3d_keep(fd, o.dv_trim > 0 && trims_of(&f));
			lut3d_chroma(fd, st.trim[4], 0);
		}

		struct timespec t;
		clock_gettime(CLOCK_MONOTONIC, &t);
		if (status && ++status_every >= 6) {
			double sdt = (t.tv_sec - s_t0.tv_sec) + (t.tv_nsec - s_t0.tv_nsec) / 1e9;
			status_every = 0;
			uint32_t s_lost = module_dropped() - s_drop0;
			/* look-ahead: the curve applied is the tagged one */
			const struct sent_curve *sc = &sent[f.seq % LA_MAX];
			if (ahead && sc->have && sc->seq == f.seq)
				write_status(status, &o, &f, &sc->c, out_scale, sdt > 0 ? s_shown / sdt : 0, peak_pq,
					     avg_pq, nits_to_pq(sc->peak_nits), sc->peak_nits, active, s_lost, s_cuts,
					     s_n ? (double)s_applied / s_n : 0, sc->boost_ev, "lookahead");
			else
				write_status(status, &o, &f, &c, out_scale, sdt > 0 ? s_shown / sdt : 0, peak_pq,
					     avg_pq, s_peak, src_peak, active, s_lost, s_cuts,
					     s_n ? (double)s_applied / s_n : 0, st.boost_ev, "reacting");
			if (sdt >= 2) {
				s_n = s_applied = s_cuts = s_shown = 0;
				s_drop0 += s_lost;
				s_t0 = t;
			}
		}
		double dt = (t.tv_sec - t0.tv_sec) + (t.tv_nsec - t0.tv_nsec) / 1e9;
		if (dt >= o.log_s) {
			printf("vpd: %.1f fps, frame peak %.0f nits, avg %.1f (above black), smoothed peak %.0f, "
			       "source peak %.0f, scene cuts %u, curve applied %u/%u, lost %u\n",
			       shown / dt, pq_to_nits(peak_pq), pq_to_nits(avg_pq), pq_to_nits(s_peak),
			       src_peak, cuts, applied, n, module_dropped() - drop0);
			if (light.on && light.off_n) {
				double m = light.off_sum / light.off_n;

				printf("vpd: light: frames shown %.1f ms after the time figured (+-%.1f), taken into account\n",
				       1e3 * m, 1e3 * sqrt(fmax(0, light.off_sq / light.off_n - m * m)));
				light.off_sum = light.off_sq = light.off_n = 0;
			}
			n = applied = cuts = shown = 0;
			drop0 = module_dropped();
			t0 = t;
		}
	}
	lut3d_finish();
	lut3d.cw = 0;
	lut3d.keep = 0;
	snprintf(o.gamut, sizeof(o.gamut), "bt2020");		/* no 3D LUT without us */
	send_lut3d(fd, &o);
	/* ... nor a shot's chroma weight: with the gamut bt2020 all along the base
	 * is the one there (send_lut3d sends nothing), the weight still on it */
	lut3d_emit(fd, 0);
	close(fd);
	set_oe_now("2.2", 1, o.display_peak, 0);	/* the kernel's own curve again (build_oe: black 0) */
	printf("vpd: stopped (tonemap.ko returns to its fixed curve)\n");
	return 0;
usage:
	fprintf(stderr, "usage: vpd [--config file] [--status file] [--display-peak nits] "
			"[--display-black nits] [--curve name] [--brightness ev] [--contrast c] [--knee k] "
			"[--percentile p] [--smoothing frames] [--scene-low pq%%] [--scene-high pq%%] "
			"[--fixed-peak nits] [--log-s s]\n");
	return 2;
}
