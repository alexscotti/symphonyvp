/* SPDX-License-Identifier: GPL-2.0-or-later */
/* gs_math.h - the GPU scaler's plan for a frame (gs.c; tests/gs_test.c on a host). */
#ifndef VP_GS_MATH_H
#define VP_GS_MATH_H

#define GS_MODE_LINEAR 1	/* the video layer's screen mode vpin sets for a plain stretch */
#define GS_MIN_LINES 64

/* What the daemon makes of a frame and how the video layer then shows it. */
struct gs_plan {
	s32 y0;			/* the source line (16.16) under the centre of out line 0 */
	u32 step;		/* source lines an out line (16.16) */
	u32 out_w, out_h;	/* the out frame: the source's width, the lines of the window on the screen */
	u32 out_stride;		/* bytes a line: the captured frame's (it is stored the same way) */
	int crop[4];		/* the out frame's placement: nothing cropped above or below, */
	int win[4];		/* the window's part on the screen */
	u32 mode;
};

/* A frame w x h shown with `crop` (source pixels: top left bottom right) in
 * `win` (output pixels: x y width height; it may reach past the screen) on a
 * disp_w x disp_h output. True, and the plan, when the picture is made
 * taller: then the daemon makes the lines of the window that are on the
 * screen, and the out frame is placed there line for line, its width (and
 * the crop at its sides) left to the video layer. */
static inline bool gs_plan(u32 w, u32 h, u32 stride, const int *crop, const int *win, u32 mode, u32 disp_w,
			   u32 disp_h, struct gs_plan *p)
{
	s64 ch, vy0, vy1, vis, step;

	if (mode != GS_MODE_LINEAR || crop[0] < 0 || crop[1] < 0 || crop[2] < 0 || crop[3] < 0)
		return false;
	ch = (s64)h - crop[0] - crop[2];
	if (ch < GS_MIN_LINES || (s64)w - crop[1] - crop[3] < GS_MIN_LINES || win[2] <= 0 || win[3] <= 0)
		return false;
	if ((s64)win[3] * 1000 <= ch * 1001)	/* not made taller (or by less than a line in a thousand) */
		return false;
	vy0 = win[1] > 0 ? win[1] : 0;
	vy1 = (s64)win[1] + win[3] < disp_h ? (s64)win[1] + win[3] : disp_h;
	vis = (vy1 - vy0) & ~1LL;
	if (vis < GS_MIN_LINES || w > 4096 || vis > 2160)
		return false;
	step = (ch << 16) / win[3];
	p->step = (u32)step;
	p->y0 = (s32)(((s64)crop[0] << 16) + ((2 * (vy0 - win[1]) + 1) * step) / 2 - 0x8000);
	p->out_w = w;
	p->out_h = (u32)vis;
	p->out_stride = stride;
	p->crop[0] = 0;
	p->crop[1] = crop[1];
	p->crop[2] = 0;
	p->crop[3] = crop[3];
	p->win[0] = win[0];
	p->win[1] = (int)vy0;
	p->win[2] = win[2];
	p->win[3] = (int)vis;
	p->mode = mode;
	return true;
}

/* Does the GPU have the time? What a frame costs it, from the Cube's own
 * (Mali-G52, 2026-12-24, a 1920 x 1080 frame made 1080 lines tall: unpacking
 * 1.8 ms, the resize and the packing 4.7 ms): 870 us a million source pixels
 * read and 2270 us a million out pixels. Not measured at 2160p. A frame is
 * taken when that is within GS_BUSY_PCT of its period (`duration`: 1/96000 s;
 * 0, not known: taken). */
#define GS_US_SRC 870
#define GS_US_OUT 2270
#define GS_BUSY_PCT 70

static inline u32 gs_cost_us(u32 w, const struct gs_plan *p)
{
	u64 src_lines = (((u64)p->step * p->out_h) >> 16) + 10;

	return (u32)((src_lines * w * GS_US_SRC + (u64)p->out_h * w * GS_US_OUT) / 1000000);
}

static inline bool gs_fits(u32 w, const struct gs_plan *p, u32 duration)
{
	if (!duration)
		return true;
	return (u64)gs_cost_us(w, p) * 96 * 100 <= (u64)duration * 1000 * GS_BUSY_PCT;
}

/* After a late frame no work is given out for a while: GS_PAUSE_MS, twice as
 * long each time the next late frame comes within GS_CALM_MS of the last
 * pause's end, GS_PAUSE_MAX_MS at most. */
#define GS_PAUSE_MS 1000
#define GS_PAUSE_MAX_MS 32000
#define GS_CALM_MS 10000

static inline u32 gs_next_pause(u32 last_pause_ms, u32 since_last_end_ms)
{
	if (!last_pause_ms || since_last_end_ms > GS_CALM_MS)
		return GS_PAUSE_MS;
	return last_pause_ms * 2 > GS_PAUSE_MAX_MS ? GS_PAUSE_MAX_MS : last_pause_ms * 2;
}

/* Bars found on an out frame, as bars of the captured frame it was made
 * from: `t` lines from its top and `b` from its bottom (of out_h), by the
 * plan's y0 and step, become lines from the top and the bottom of the
 * captured frame's src_h. The lines the plan cropped away count as bars: the
 * measurement leaves out what is not shown, as it does with the chip's
 * scaler. */
static inline void gs_bars_to_source(s32 y0, u32 step, u32 out_h, u32 src_h, u32 *t, u32 *b)
{
	s64 top = ((s64)y0 + (s64)*t * step + 0x8000) >> 16;
	s64 end = ((s64)y0 + (s64)(out_h > *b ? out_h - *b : 0) * step + 0x8000) >> 16;

	if (top < 0)
		top = 0;
	if (end > src_h)
		end = src_h;
	if (top > end)
		top = end;
	*t = (u32)top;
	*b = (u32)(src_h - end);
}

#endif
