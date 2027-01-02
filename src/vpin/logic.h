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

#define LOCK_SAMPLES 6

/* Only valid reads vote. A rising 23.94, 23.97, 23.98 counter needs
 * another poll, unlike a settled 23.976 source. The UB820 normally reads
 * 23.96. Count it only at the deadline: a rising counter can pass through
 * 23.96 on its way to 23.99 (whole 24). */
static inline int lock_rate(const int *samples, int n, int watched_fractional)
{
	int a = 0, b = 0, c = 0, whole = 0, fractional = 0, low_film = 0;

	for (int i = 0; i < n; i++) {
		int r = samples[i];

		if (r <= 0)
			continue;
		a = b;
		b = c;
		c = r;
		if (r >= 2399 && r < 2450)
			whole = r;
		if (r == 2397 || r == 2398)
			fractional++;
		if (r == 2396)
			low_film++;
	}
	if (!c || (!a && n < LOCK_SAMPLES))
		return 0;
	int rate = a ? median3(a, b, c) : c;
	if (rate < 2370 || rate >= 2450)
		return rate;
	if (whole)
		return whole;
	if (fractional == n)
		return 2397;
	if (n < LOCK_SAMPLES)
		return 0;
	return fractional + low_film >= 2 || watched_fractional ? 2397 : 2400;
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
	int fast4k = (!strncmp(name, "2160p", 5) && atoi(name + 5) >= 50) ||
		     (!strncmp(name, "smpte", 5) && atoi(name + 5) >= 50);	/* 4096 x 2160 */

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

/* Processing on Bypass: the transmitter's attr for an output in the input's
 * own colour format. `space` is the receiver's "Color Space" (0 RGB, 1 YCbCr
 * 4:2:2, 2 4:4:4, 3 4:2:0), `depth` its bits a colour. 4:2:2 is always 12 on
 * the link. RGB goes out as 4:4:4: the capture has made YCbCr of it, and the
 * transmitter's way back to RGB is not a checked one. 4:2:0 only where
 * HDMI has it (2160p50/60), 4:4:4 elsewhere. Unknown: the driver's own
 * choice ("\n"), and 0 returned. */
static inline int tx_attr_input(int space, int depth, const char *name, char *out, size_t len)
{
	int fast4k = (!strncmp(name, "2160p", 5) && atoi(name + 5) >= 50) ||
		     (!strncmp(name, "smpte", 5) && atoi(name + 5) >= 50);

	if (space < 0 || space > 3 || (space != 1 && depth != 8 && depth != 10 && depth != 12)) {
		snprintf(out, len, "\n");
		return 0;
	}
	if (space == 1)
		snprintf(out, len, "422,12bit");
	else
		snprintf(out, len, "%s,%dbit", space == 3 && fast4k ? "420" : "444", depth);
	return 1;
}

/* The same as one number, to tell when an input asks for another output than
 * the last did (0: not on Bypass). RGB and 4:4:4 are one output. */
static inline int bypass_key(int bypass, int space, int depth)
{
	if (!bypass)
		return 0;
	if (space == 0)
		space = 2;
	return 1 + (space < 0 ? 0 : (space + 1) * 16 + (space == 1 ? 12 : depth < 0 ? 0 : depth));
}

/* Bypass: is this input one to store and send on exactly as it comes (the
 * `bypass` of keep_444 and raw_input below)? Every picture but a standard
 * ("TV-led") Dolby Vision one (`tvled`): that is 12-bit 4:2:2 in an 8-bit
 * container, which tonemap.ko has the chip unpack and pack again sample for
 * sample (pass.c), from the three bytes in the order vdin stores them by
 * itself. Seen 2027-01-01: stored as an RGB picture is for Bypass, it went
 * out with luma's top byte where chroma's belongs. */
static inline int exact_input(int bypass, int tvled)
{
	return bypass && !tvled;
}

/* Bypass: is the input's full colour resolution to be stored (vdin makes 4:2:2
 * of RGB and 4:4:4 by itself)? Not frame packing (`eye`: its own storage) nor
 * an interlaced input. Measured 2026-12-30: 1080p60 RGB, the output equal to
 * the stored frame on every sample. */
static inline int keep_444(int bypass, int space, int lines, int eye, int interlaced)
{
	(void)lines;
	return bypass && (space == 0 || space == 2) && !eye && !interlaced;
}

/* ... and must vdin be asked for 10 bits? Above 1080 lines it stores 4:4:4 at
 * 8 by its own rule, whatever the input's depth. */
static inline int deep_444(int keep, int depth, int lines)
{
	return keep && lines > 1080 && depth > 8;
}

/* Bypass: is this input stored with no conversion at all (vdin's matrix off)?
 * With a kernel that can tell the display what the samples then are (`can`:
 * tonemap.ko's pass_can, bit 0). An RGB input (`space` 0) only when it is
 * stored whole (`keep`) and in the order it goes out in (`rgb_order`: the
 * kernel has vp_rgb_raw); else it is made YCbCr as before. */
static inline int raw_input(int bypass, int can, int space, int keep, int rgb_order)
{
	if (!bypass || !(can & 1) || space < 0 || space > 3)
		return 0;
	return space != 0 || (keep && rgb_order);
}

/* The colour format a transmitter's attr names, as the AVI InfoFrame counts
 * them: 0 RGB, 1 YCbCr 4:2:2, 2 4:4:4, 3 4:2:0; -1 when it names none (the
 * driver's own choice). */
static inline int attr_cs(const char *attr)
{
	if (strstr(attr, "rgb"))
		return 0;
	if (strstr(attr, "422"))
		return 1;
	if (strstr(attr, "444"))
		return 2;
	if (strstr(attr, "420"))
		return 3;
	return -1;
}

/* What the display is told the output's samples are (tonemap.ko's pass_cs):
 * the transmitter's colour format, but RGB for an RGB input that Bypass
 * stores and sends unconverted (`raw_rgb`) in the transmitter's 4:4:4. */
static inline int told_cs(int out_cs, int raw_rgb)
{
	return raw_rgb && out_cs == 2 ? 0 : out_cs;
}

/* Is this capture's low latency Dolby Vision picture sent on with the
 * source's Dolby packet? When the setting asks (Source Direct's "lldv"), the
 * output's colour format is known (the packet's function tells the display
 * that too) and tonemap.ko and the kernel can (`can`: pass_can's bit 1). */
static inline int pass_lldv(int dv, int asked, int cs, int can)
{
	return dv == 1 && asked && cs >= 0 && (can & 2);
}

/* Is an output `wide` (4096 x 2160)? On a 17:9 panel every 2D picture; on
 * Bypass a picture that is that wide itself, whatever the panel. */
static inline int out_wide(int bypass, int panel, int src_w, int height)
{
	return bypass ? src_w == 4096 && height == 2160 : panel == 1;
}

/* Must each frame be whole before it is shown? Its own metadata goes out with
 * it when a standard Dolby Vision picture (`pass`) or an HDR10+ one (`hp_at`:
 * when its packet was last seen, 0 never) is sent on, and the frames handed
 * out as they are captured do not have theirs yet (vdin's game mode: the
 * buffer still says what it said a second before). The packet's flag reads
 * absent for moments, so it counts for WHOLE_HP_S. */
#define WHOLE_HP_S 5.0
static inline int whole_frames(int pass, double hp_at, double t)
{
	return pass || (hp_at > 0 && t - hp_at < WHOLE_HP_S);
}

/* Does vpapi's Source Direct file (the formats sent on as they came, "dv",
 * "hdr10plus" and "hdr10", a space between, or "none") name `word`? */
static inline int direct_has(const char *text, const char *word)
{
	size_t n = strlen(word);

	while (text && *text) {
		size_t w = strcspn(text, " \n");

		if (w == n && !strncmp(text, word, n))
			return 1;
		text += w;
		text += strspn(text, " \n");
	}
	return 0;
}

/* Does Source Direct (`text`, its file) send on an input the receiver's
 * hdmi_hdr_status names `status` ("HDR10Plus...", "HDR10-GAMMA_ST2084"), as
 * the HDR10+ or HDR10 picture it is? */
static inline int hdr_direct(const char *text, const char *status)
{
	if (strcasestr(status, "hdr10plus"))
		return direct_has(text, "hdr10plus");
	return strstr(status, "2084") != NULL && direct_has(text, "hdr10");
}

/* Source Direct: is this capture's standard Dolby Vision picture passed on
 * as one? Only when the setting asks for it and both the kernel
 * (patch 0029) and tonemap.ko (pass.c) can. */
static inline int pass_dv(int tvled, int source_direct, int kernel_can, int module_can)
{
	return tvled && source_direct && kernel_can && module_can;
}

/* The kernel's vp_ipt for a capture: 0 not a standard Dolby Vision picture,
 * 1 one read through the picture's matrices and tone mapped, 2 one passed on. */
static inline int ipt_mode(int tvled, int pass)
{
	return !tvled ? 0 : pass ? 2 : 1;
}

/* The output mode's name for `height` lines at `rate`: "<h>p<rate>hz", or,
 * with `wide` (a 17:9 panel) at 2160 lines, the kernel's 4096 x 2160 one,
 * "smpte<rate>hz". */
static inline void mode_name(char *out, size_t len, int height, int rate, int wide)
{
	if (wide && height == 2160)
		snprintf(out, len, "smpte%dhz", rate);
	else
		snprintf(out, len, "%dp%dhz", height, rate);
}

/* The Panel file (vpapi's /run/symphonyvp/panel): 1 for "17:9", 0 for
 * "16:9", -1 for anything else (no file yet). */
static inline int panel_wide(const char *text)
{
	if (!strncmp(text, "17:9", 4))
		return 1;
	if (!strncmp(text, "16:9", 4))
		return 0;
	return -1;
}

/* A placement from vpapi: "crop T L B R window X Y W H stretch S", then
 * optionally "panel P" (the window is in fractions of a display panel of
 * aspect ratio P, not of the output) and "shift3d D" (frame packing out:
 * the vertical shift as a share of the eye's height). */
struct placement {
	double ct, cl, cb, cr, x, y, w, h;
	int stretch;
	double panel;		/* 0: the window is in the output's fractions */
	double shift3d;
	int has_shift3d;
};

/* 1: parsed and in range; 0: not (the caller shows the whole picture). */
static inline int parse_placement(const char *text, struct placement *p)
{
	int n = 0;

	memset(p, 0, sizeof(*p));
	p->w = p->h = 1;
	p->stretch = 1;
	if (sscanf(text, "crop %lf %lf %lf %lf window %lf %lf %lf %lf stretch %d%n", &p->ct, &p->cl, &p->cb,
		   &p->cr, &p->x, &p->y, &p->w, &p->h, &p->stretch, &n) != 9)
		return 0;
	for (const char *s = text + n; *s; ) {
		char key[16];
		double v;
		int m = 0;

		if (sscanf(s, " %15s %lf%n", key, &v, &m) != 2 || m <= 0)
			break;
		if (!strcmp(key, "panel"))
			p->panel = v;
		else if (!strcmp(key, "shift3d")) {
			p->shift3d = v;
			p->has_shift3d = 1;
		}
		s += m;
	}
	if (p->ct < 0 || p->cl < 0 || p->cb < 0 || p->cr < 0 || p->ct + p->cb > 0.9 || p->cl + p->cr > 0.9 ||
	    p->w < 0.1 || p->h < 0.1 || p->w > 4 || p->h > 4 || (p->stretch != 1 && p->stretch != 4) ||
	    (p->panel != 0 && (p->panel < 1.0 || p->panel > 3.0)) ||
	    (p->has_shift3d && (p->shift3d < -0.5 || p->shift3d > 0.5)))
		return 0;
	return 1;
}

/* A window's x and width in fractions of a panel of ratio `panel`, to
 * fractions of the output (out_w x out_h) the display shows on it: centred,
 * at the panel's full height (a 16:9 output on a 17:9 panel is its middle
 * 3840 columns). panel 0, or an output of the panel's shape: unchanged. */
static inline void panel_to_output(double panel, int out_w, int out_h, double *x, double *w)
{
	double k;

	if (panel <= 0 || out_w <= 0 || out_h <= 0)
		return;
	k = ((double)out_w / out_h) / panel;
	if (k > 0.9999 && k < 1.0001)
		return;
	*x = (*x - (1 - k) / 2) / k;
	*w = *w / k;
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

/* A w x h rectangle of one ARGB colour, clipped to the buffer as osd_clear. */
static inline void osd_fill(uint8_t *map, size_t pitch, int w, int h, int x, int y, int rw, int rh, uint32_t argb)
{
	if (!map || rw <= 0 || rh <= 0 || x >= w || y >= h)
		return;
	if (x < 0) { rw += x; x = 0; }
	if (y < 0) { rh += y; y = 0; }
	if (x + rw > w)
		rw = w - x;
	if (y + rh > h)
		rh = h - y;
	for (int r = y; r < y + rh; r++) {
		uint32_t *row = (uint32_t *)(map + (size_t)r * pitch) + x;
		for (int c = 0; c < rw; c++)
			row[c] = argb;
	}
}

/* The light timing patch's change is due at `when`: how long to sleep for it
 * (ns), or -1 when it is further off than this wait's `slice` (s). */
static inline long flip_sleep_ns(double when, double now, double slice)
{
	double left = when - now;

	if (left > slice)
		return -1;
	return left > 0 ? (long)(left * 1e9) : 0;
}

/* While capturing: the input's rate class and lines, read once a second.
 * The receiver's own status need not change when a source moves between
 * 23.976 and 24 (it tolerates 0.4 Hz, and its fps is whole Hz): three
 * readings in a row of another class or height restart the capture.
 *
 * Except from a whole rate to its /1.001: RATE_LOW_ROW in a row. The
 * receiver's rate reads low now and then, never high (its clock count dips:
 * measured 2026-12-23 on a 60.00 Hz input, 148.5 MHz, 4 readings a second for
 * 90 s: 32 of 360 between 59.87 and 59.96, singly and twice in a row, all
 * others 59.98 or 59.99). Three such in a row are a matter of time: the
 * capture restarted, the picture black for a second (at about 1 in 12
 * readings, once in some 25 to 50 minutes of any whole-rate input). A source
 * that really goes to the /1.001 rate reads it every time. */
#define RATE_LOW_ROW 12
struct rate_watch {
	int rate_x100, lines;	/* what capture started with */
	int differ;		/* readings in a row that differ */
	int blind;		/* starts in a row with nothing read */
};

static inline void rate_watch_start(struct rate_watch *w, int rate_x100, int lines)
{
	w->rate_x100 = rate_x100;
	w->lines = lines;
	w->differ = 0;
	w->blind = rate_x100 > 0 && lines > 0 ? 0 : w->blind + 1;
}

/* 1: restart the capture */
static inline int rate_watch_step(struct rate_watch *w, int rate_x100, int lines)
{
	if (rate_x100 <= 0 || lines <= 0) {
		if (w->rate_x100 <= 0 || w->lines <= 0)
			w->differ = 0;
		return 0;			/* nothing read now */
	}
	/* Nothing read at the start: the output was not matched to this input.
	 * Three readings in a row start the capture again, which reads them.
	 * Once only: a start that reads nothing again is left as it is (never
	 * a capture that restarts for ever). */
	if (w->rate_x100 <= 0 || w->lines <= 0)
		return w->blind == 1 && ++w->differ >= 3;
	if (same_rate_class(rate_x100, w->rate_x100) && lines == w->lines) {
		w->differ = 0;
		return 0;
	}
	{
		int f_now, f_was;
		int low = lines == w->lines && rate_class(rate_x100, &f_now) == rate_class(w->rate_x100, &f_was) &&
			  f_now && !f_was;

		return ++w->differ >= (low ? RATE_LOW_ROW : 3);
	}
}

/* Only carry a confirmed change into the immediate same-lock restart.
 * Otherwise repeated low startup windows could restart every 12 seconds. */
static inline int watched_film_lines(const struct rate_watch *w, int sample, int lines)
{
	return w->differ >= RATE_LOW_ROW && w->lines == lines &&
	       sample >= 2370 && sample < 2399 ? lines : 0;
}

/* A file's change stamp: its time to the nanosecond, its size and its inode,
 * each compared by itself. The writers replace their files by rename, so the
 * inode moves with every write, also with two in one tick of the clock (the
 * time of a file in /run moves once a tick). */
struct fstamp {
	int seen;		/* looked at before */
	int present;
	long long sec, nsec, size, ino;
};

/* 1: the file is not as it was at the last look (the first look: 1) */
static inline int fstamp_step(struct fstamp *last, int present, long long sec, long long nsec, long long size,
			      long long ino)
{
	int same = last->seen && last->present == present &&
		   (!present || (last->sec == sec && last->nsec == nsec && last->size == size && last->ino == ino));

	last->seen = 1;
	last->present = present;
	last->sec = sec;
	last->nsec = nsec;
	last->size = size;
	last->ino = ino;
	return !same;
}

/* What the colour depth and colour format files ask of the output, as one
 * number (the two tx_attr_string takes). No file reads as 0 and "", the
 * driver's own choice: at boot vpapi writes the files a moment after vpin's
 * first look, and that is a change only when they ask for something. */
static inline int tx_ask(const char *depth, const char *format)
{
	int d = atoi(depth);

	if (d != 8 && d != 10 && d != 12)
		d = 0;
	return d * 2 + !strncmp(format, "422", 3);
}

/* While no capture runs: is a change of the receiver's report worth a log
 * line? Not a status that only moves among the ones without a lock (none, no
 * signal, unstable): a source in standby flips between them for as long as it
 * sleeps (measured 2026-12-08), and the journal is kept on the stick. */
static inline int waiting_say(int other_changed, int was_unlocked, int is_unlocked)
{
	return other_changed || !(was_unlocked && is_unlocked);
}

/* The output height for an input of `vactive` lines: the receiver counts an
 * interlaced input's FIELD (1080i: Interlace 1, Vactive 540, measured
 * 2026-12-08 from an Oppo at 1080i 59.94, which went out as 480p60), so its
 * frame is twice that. */
static inline int out_height(int vactive, int interlaced)
{
	return interlaced ? vactive * 2 : vactive;
}

/* vpapi's Scaler file: 1 for "gpu" (the GPU scaler: frames stored whole), 0
 * for anything else or nothing. */
static inline int scaler_gpu(const char *text)
{
	return text && !strncmp(text, "gpu", 3);
}

/* Is the input to be stored whole at 10 bits for the GPU scaler? With that
 * setting, but not a frame packed input (`eye`: its own storage) and not
 * Dolby Vision (`dv`: dv_kind's 1 low latency, 2 standard): low latency is 12
 * bits and goes through the 12-bit tunnel, standard is read as it is stored
 * now. Both are then resized by the chip (user, 2026-12-24: "LLDV should do
 * the same, not drop to 10b"). Nor an HDR10+ or HDR10 picture that Source
 * Direct sends on (`direct`): the GPU scaler is not used for it, and 12 bits stay 12. */
static inline int store_whole(const char *scaler, int eye, int dv, int direct)
{
	return scaler_gpu(scaler) && !eye && !dv && !direct;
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

/* Is there a picture on the input? For vpapi's status (vpin's INPUT_PRESENT).
 * The receiver's own report keeps the last picture's size, rate and kind
 * after its signal has gone, and the status went on naming that picture as
 * present with no signal at all. Said absent only once the
 * signal has been out for PRESENT_LOST_S: a source changing its mode is out
 * for a second or two, and that is not a picture gone. */
#define PRESENT_LOST_S 3.0

struct present {
	int said;		/* 0 nothing yet, 1 present, 2 absent */
	double out_since;	/* the signal not stable since (0: it is) */
};

/* 1: say present now; 0: say absent now; -1: nothing new */
static inline int present_step(struct present *p, int stable, double t)
{
	if (stable) {
		p->out_since = 0;
		if (p->said == 1)
			return -1;
		p->said = 1;
		return 1;
	}
	if (p->out_since == 0)
		p->out_since = t;
	if (p->said == 2 || t - p->out_since < PRESENT_LOST_S)
		return -1;
	p->said = 2;
	return 0;
}

/* The colours the source says its picture has (the AVI InfoFrame's C, and EC
 * when C is 3), as vdin gives them: tvin_info_s input_colorimetry, C in bits
 * 8-11, EC in 12-15. "none": not said. For vpapi (vpin's INPUT_KIND). */
static inline const char *input_colour(unsigned int colorimetry)
{
	static const char *const ec[] = { "xvycc601", "xvycc709", "sycc601", "opycc601", "oprgb",
					  "bt2020", "bt2020", "other" };

	switch ((colorimetry >> 8) & 0xf) {
	case 0:
		return "none";
	case 1:
		return "bt601";
	case 2:
		return "bt709";
	case 3:
		return ec[(colorimetry >> 12) & 7];
	}
	return "other";
}

/* The picture as early as it can be, while nothing is looked ahead (Low
 * Latency, Bypass: tonemap.ko's lookahead 0). vdin calls a frame good only
 * once the next has arrived (skip_vf_num 1) and the video layer waits for
 * that, a frame's time; with skip_vf_num 0 it does not, and tonemap.ko's
 * `early` then hands out the newest frame. vdin sets skip_vf_num again at
 * every capture start, so it is off (early_stop) before a start or a stop.
 * vdin's game mode goes with it: where the input's rate suits (the output's
 * no faster, 25 Hz at least) a frame is handed over as its capture starts
 * and shown one refresh later, when it is whole, a period sooner again
 * (measured at 60 Hz, 2026-12-24: 56.4 ms as it was, 37.3 ms with
 * skip_vf_num 0, 20.5 ms with the game mode).
 * +1: skip_vf_num 0 and the game mode, then early 1; -1: early 0, then the
 * game mode off and skip_vf_num 1 (-2: its forced mode 2 off before that,
 * see early_ahead); 0: leave it. */
struct early {
	int on;
	int ahead;	/* vdin's game mode 2 is forced (early_ahead) */
	int n;		/* passes in a row the clock's state has asked for the other */
};

static inline int early_step(struct early *e, int started, int lookahead)
{
	int want = started && lookahead == 0;

	if (want == e->on)
		return 0;
	e->on = want;
	e->n = 0;
	if (!want && e->ahead) {
		e->ahead = 0;
		return -2;	/* as -1, the forced game mode off first */
	}
	return want ? 1 : -1;
}

/* A capture start or stop is coming: 1 when `early` is to be cleared (2:
 * and vdin's forced game mode with it). */
static inline int early_stop(struct early *e)
{
	int was = e->on ? 1 + e->ahead : 0;

	e->on = e->ahead = e->n = 0;
	return was;
}

/* vdin's game mode 2, while the picture is early and the output's clock is
 * held to the input's (tonemap.ko's lock_state "locked": the rates are the
 * same). A frame is then handed over a period before its capture starts and
 * shown as it arrives, the output reading each line the clock's lead (4 ms)
 * after the input wrote it: 4.6 ms from a frame starting to arrive to its
 * being shown (measured at 60 Hz, 2026-12-24; 20.7 ms with mode 1). vdin
 * leaves mode 2 by itself without the kernel's own clock lock, so it is
 * forced (its debug command); with the rates apart the output would read
 * past what is written, so there it is mode 1 by vdin's own rule.
 * EARLY_AHEAD_PASSES passes of the same answer before a change (the state
 * reads idle for a moment at every start).
 * +1: force mode 2; -1: back to vdin's own choice; 0: leave it. */
#define EARLY_AHEAD_PASSES 5
static inline int early_ahead(struct early *e, int locked)
{
	int want = e->on && locked;

	if (!e->on || want == e->ahead) {
		e->n = 0;
		return 0;
	}
	if (++e->n < EARLY_AHEAD_PASSES)
		return 0;
	e->n = 0;
	e->ahead = want;
	return want ? 1 : -1;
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
/* A standard ("TV-led") Dolby Vision input: which kind does the receiver's
 * hdmi_hdr_status name? Its packet flags read SDR for some 10 ms in every 400
 * (measured on a low-latency input), so the caller reads it a few times and
 * takes the highest answer. 0: not Dolby Vision, 1: low latency, 2: standard. */
static inline int dv_kind(const char *status)
{
	if (!status || !strstr(status, "DolbyVision"))
		return 0;
	return strstr(status, "Lowlatency") ? 1 : 2;
}

/* A source switched from standard Dolby Vision to low latency while it plays
 * (an Ugoos AM9 on CoreELEC, its Dolby Vision Mode changed from TV-Led to
 * Player-Led during a film; seen 2026-12-24, every time, on the image before
 * that day's too) sends a picture the box stores with its two colour
 * differences as one: purple and green. The receiver's packing switch, vdin's
 * registers and state and the HDR block's are those of a good start; the
 * receiver's core reset, its port opened again and a capture started again do
 * not mend it; a hot-plug pulse does, every time. So the capture that starts
 * as low latency (`kind` 1, dv_kind's) right after one that was standard
 * (`last` 2) is followed by a re-announce, once. */
static inline int lldv_after_standard(int kind, int last)
{
	return kind == 1 && last == 2;
}

/* The two matrices in such a picture's metadata (`payload`, `n` bytes, as
 * tonemap.ko's dvmeta.c leaves it: 2 bytes, then nine 16-bit numbers, most
 * significant byte first, I P T -> L' M' S' with 8192 as one; 12 bytes; nine
 * more, a matrix applied to L M S in light, 16384 as one), as the kernel's
 * vp_ipt_in and vp_ipt_gmut (patch 0015) take them: the first with 1024 as
 * one, and the second followed by L M S -> BT.2020 RGB (the matrix libplacebo
 * uses for Dolby Vision), with 2048 as one. And the three offsets between
 * them in the payload (32-bit numbers, 1 << 28 as one), taken off the samples
 * before the first matrix, as vp_ipt_pre takes them (patch 0030: 1024 as one,
 * negative): 0 -512 -512 for I P T, -64 -512 -512 for a picture sent as
 * Y Cb Cr, whose black is at 1/16. An offset above 1 is none: the I P T
 * ones. 0: done; -1: no such payload. */
static inline int dv_matrices(const unsigned char *payload, int n, int in[9], int gmut[9], int pre[3])
{
	static const double l2r[9] = {
		3.06441879, -2.16597676, 0.10155818,
		-0.65612108, 1.78554118, -0.12943749,
		0.01736321, -0.04725154, 1.03004253,
	};
	double b[9];
	int i, r, c, k;

	if (!payload || n < 50)
		return -1;
	for (i = 0; i < 9; i++) {
		int a = (int16_t)((payload[2 + 2 * i] << 8) | payload[3 + 2 * i]);
		int x = (int16_t)((payload[32 + 2 * i] << 8) | payload[33 + 2 * i]);

		in[i] = (a * 1024 + (a >= 0 ? 4096 : -4096)) / 8192;
		b[i] = x / 16384.0;
	}
	for (r = 0; r < 3; r++)
		for (c = 0; c < 3; c++) {
			double v = 0;

			for (k = 0; k < 3; k++)
				v += l2r[r * 3 + k] * b[k * 3 + c];
			v *= 2048;
			gmut[r * 3 + c] = (int)(v >= 0 ? v + 0.5 : v - 0.5);
		}
	for (i = 0; i < 3; i++) {
		uint32_t o = ((uint32_t)payload[20 + 4 * i] << 24) | ((uint32_t)payload[21 + 4 * i] << 16) |
			     ((uint32_t)payload[22 + 4 * i] << 8) | payload[23 + 4 * i];

		if (o > (1u << 28)) {
			pre[0] = 0;
			pre[1] = -512;
			pre[2] = -512;
			break;
		}
		pre[i] = -(int)(((uint64_t)o * 1024 + (1 << 27)) >> 28);
	}
	return 0;
}

/* The damaged-picture watchdog for such an input. Its picture carries
 * metadata in every frame (tonemap.ko's dvmeta.c counts the frames with it
 * whole, `ok`, and without, `bad`, from each capture start). A source that
 * sends the picture through a conversion (measured 2026-12-10: an AM9 whose
 * link was set up for 4:2:2 while it sent this format, about one start in
 * three) gives none: the colours are wrong for as long as that connection
 * lasts, and its next start may be right. So: DVFIX_WAIT_S into a capture
 * with DVFIX_BAD frames and not one whole, the input is re-announced (the
 * source starts its output again), DVFIX_TRIES times at most; then it is left
 * and said.
 *
 * A re-announce costs the viewer seconds of black (the source drops the link,
 * then sets it up again), and a picture can carry no metadata for a reason no
 * restart changes (a disc's Dolby Vision menu clips can read with none on
 * every start). Three tries were half a minute of black, and as a disc
 * alternates such clips with whole or other ones, the count started again at
 * each and every play went black that long, and again later. So one try, and
 * once it has failed the input is left alone until the source has been away
 * for DVFIX_FORGET_S (off, or another one): whole frames and other kinds of
 * input in between no longer start the count again. A whole frame before the
 * try has failed does, as it always did. */
#define DVFIX_WAIT_S 2.0
#define DVFIX_BAD 24
#define DVFIX_TRIES 1
#define DVFIX_FORGET_S 20.0

struct dvfix {
	double since;		/* this capture's start (0: not capturing such an input) */
	double idle_since;	/* no capture since (0: capturing) */
	int tries;		/* re-announces since the last whole frame */
	int gave_up, good;	/* said so already */
};

#define DVFIX_NONE 0
#define DVFIX_REANNOUNCE 1	/* re-announce the input now (try `tries`) */
#define DVFIX_GAVE_UP 2		/* still damaged after DVFIX_TRIES: say so, once */
#define DVFIX_GOOD 3		/* whole after a re-announce: say so, once */

static inline int dvfix_step(struct dvfix *d, int started, int tvled, unsigned long ok, unsigned long bad, double t)
{
	if (!started) {
		d->since = 0;
		if (d->idle_since == 0)
			d->idle_since = t;
		else if (t - d->idle_since >= DVFIX_FORGET_S)
			d->tries = d->gave_up = d->good = 0;	/* another source, or the same one much later */
		return DVFIX_NONE;
	}
	d->idle_since = 0;
	if (!tvled) {
		d->since = 0;
		return DVFIX_NONE;
	}
	if (d->since == 0)
		d->since = t;
	if (d->gave_up)
		return DVFIX_NONE;	/* left alone until the source has been away */
	if (ok > 0) {
		int was = d->tries;

		d->tries = d->gave_up = 0;
		if (was && !d->good) {
			d->good = 1;
			return DVFIX_GOOD;
		}
		return DVFIX_NONE;
	}
	if (t - d->since < DVFIX_WAIT_S || bad < DVFIX_BAD)
		return DVFIX_NONE;
	if (d->tries < DVFIX_TRIES) {
		d->tries++;
		d->good = 0;
		d->since = t;		/* should the capture outlive the re-announce: wait again */
		return DVFIX_REANNOUNCE;
	}
	if (!d->gave_up) {
		d->gave_up = 1;
		return DVFIX_GAVE_UP;
	}
	return DVFIX_NONE;
}
/* What the status says of a standard (TV-led) Dolby Vision picture
 * (DV_PICTURE, vpapi's dolby_vision_picture): 0 nothing (not such an input,
 * or not known yet), 1 its metadata is read, 2 damaged (none whole, and the
 * re-announce did not mend it), 3 the metadata has stopped: frames were read
 * whole, but none for DV_LOST_RUN frames now. The last metadata read is
 * still in use then (the picture's matrices), so the picture can look right
 * while nothing of the shot's own reaches the tone mapping. A Dune Real Vision
 * 4K can do this: the disc's opening clip carries metadata, the menu and the
 * film none, and the status said "ok" throughout.
 * Whole frames again: 1 again. (`run`: dv_meta_state's frames in a row without.) */
#define DV_LOST_RUN 48

static inline int dv_word(int started, int tvled, unsigned long ok, unsigned long run, int gave_up)
{
	if (!started || !tvled)
		return 0;
	if (ok > 0)
		return run >= DV_LOST_RUN ? 3 : 1;
	return gave_up ? 2 : 0;
}
/* The video layer's own check of a standard Dolby Vision picture: vdin marks
 * each frame with whether its metadata's CRC held, and amvideo drops a frame
 * that failed (the last one shown again) and after 6 in a row mutes the video
 * (dv_vf_crc_check: "SDK test", made for a TV's own Dolby pipeline). The box
 * reads the metadata itself (dvmeta.c) and keeps the last it read, or the
 * matrices measured from a UHD Blu-ray before any, and says what it found
 * (dv_word; dvfix re-announces a picture never read whole). The kernel's check
 * only blacks the screen out: a disc whose opening clip carries metadata and
 * whose menu and film do not (dv_word) went black, also when the capture
 * started again mid-film with no whole frame read since, where the picture
 * shows right. vdin's dv_dbg_mask bit 7 (DV_CRC_FORCE_TRUE) marks every frame
 * as held: on while the input is such a picture, off otherwise. A picture
 * whose metadata is damaged on the way now shows, wrongly coloured, where it
 * was black; the status says damaged. Only that bit of the mask changes. */
#define DV_CRC_FORCE_TRUE (1u << 7)

static inline unsigned int dv_crc_mask(unsigned int mask, int started, int tvled)
{
	return started && tvled ? mask | DV_CRC_FORCE_TRUE : mask & ~DV_CRC_FORCE_TRUE;
}
/* One placement of aspect ratio switching added to tonemap.ko's aspect_place
 * line (after vpin's count and ";"): "<r> <crop t l b r> <window x y w h>
 * <mode>", a ";" between entries and none before the first (the module
 * refuses the whole line otherwise: 2026-12-21 to 23 every entry had one, the
 * count of entries read for the %n offset, and no placement was ever set).
 * `n`: the entries already in `out`. Returns the length used. */
static inline size_t placements_add(char *out, size_t len, size_t used, int n, int r, const int *crop,
				    long x, long y, long w, long h, int mode)
{
	if (used >= len)
		return used;
	return used + snprintf(out + used, len - used, "%s%d %d %d %d %d %ld %ld %ld %ld %d", n ? ";" : "",
			       r, crop[0], crop[1], crop[2], crop[3], x, y, w, h, mode);
}
#endif
