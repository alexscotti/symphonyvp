/* SPDX-License-Identifier: GPL-2.0-or-later */
/* lut3d_math.h - lut3d.c's pure part: the output's frame period, from the
 * times between the hook's calls, for timing a table write to the end of a
 * frame. No kernel calls: tests/tonemap_logic_test.c builds it on the host.
 *
 * The period is an average of the intervals near it. Two intervals in a row
 * that are alike and not near it are a new rate (the output went from 24 to
 * 60 Hz), taken at once: averaged in one at a time the period stayed wrong
 * for some 20 frames, and a write timed with it then began in the middle of
 * a picture. One odd interval (a vsync whose hook did not run) changes
 * nothing. A write is timed only while the last interval is the period's
 * (vsp_steady): otherwise it waits for the next vsync. */
#ifndef VP_LUT3D_MATH_H
#define VP_LUT3D_MATH_H

#define VSP_MIN_NS  5000000ULL	/* intervals outside these are no frame */
#define VSP_MAX_NS 70000000ULL

struct vs_period {
	u64 ns;			/* the period (0: not known) */
	u64 last;		/* the last interval (0: none, or no frame) */
};

/* a within an eighth of b */
static inline bool vsp_near(u64 a, u64 b)
{
	return (a > b ? a - b : b - a) * 8 < b;
}

/* A vsync, `dt` ns after the one before. */
static inline void vsp_step(struct vs_period *p, u64 dt)
{
	if (dt <= VSP_MIN_NS || dt >= VSP_MAX_NS) {
		p->last = 0;
		return;
	}
	if (!p->ns || (p->last && vsp_near(dt, p->last) && !vsp_near(dt, p->ns)))
		p->ns = dt;
	else if (vsp_near(dt, p->ns))
		p->ns = (p->ns * 7 + dt) / 8;
	p->last = dt;
}

static inline bool vsp_steady(const struct vs_period *p)
{
	return p->ns && p->last && vsp_near(p->last, p->ns);
}

/* Is the table for frame `next` to be written, with `shown` the frame the
 * hook runs for now (0: none)? `early` frames before its own: the write is
 * handed to a work, timed by the next vsync's hook and made at the end of
 * that frame, where a frame's gains go in at its own hook. */
static inline bool lut3d_due(u32 shown, u32 next, u32 early)
{
	return shown && (s32)(shown + early - next) >= 0;
}

#endif
