/* SPDX-License-Identifier: GPL-2.0-or-later */
/*
 * lock_math.h - the output's clock held to the input's (lock.c). Pure
 * arithmetic: tests/tonemap_logic_test.c builds it on the host.
 *
 * The input's clock is the source's and the output's is the box's, so the
 * output's refresh drifts against the input's frames (measured on the Cube
 * 2026-12-22/23: 7 to 10 ppm). A frame is taken by the video layer a whole
 * number of periods and a part of one after it arrived (hold.c's taken_us);
 * the part, the phase, drifts until it passes 0 or a whole period, and a
 * frame is then shown twice or left out and the picture's delay moves by a
 * period: at 60 Hz the delay went 66.4 -> 50.07 ms rising and 50.1 -> 66.56
 * falling, with no hysteresis (3 and 4 periods of 16.68 ms). The sound is
 * held to the picture's delay, so each such move was a dropout.
 *
 * The HDMI transmitter's PLL has a fraction of 2^-17 of its 24 MHz reference
 * (ANACTRL_HDMIPLL_CTRL1, about 0.03 to 0.04 ppm a step) that can be written
 * while it runs: measured, +100 ppm moved the phase by -100.1 us a second,
 * -100 ppm by +98.9, the sound carried on. So the phase is held where it was
 * found, or a quarter period inside when it was found nearer an end than
 * that, by a trim of the fraction in proportion to the error. Proportional
 * only: a source 10 ppm off rests 0.5 ms from the place asked, of 10 ms and
 * more to either end.
 */
#ifndef SYMPHONYVP_LOCK_MATH_H
#define SYMPHONYVP_LOCK_MATH_H

#include <linux/types.h>

#define LOCK_KP_PPB_US 20	/* trim per error: 0.02 ppm a microsecond (settles in 50 s) */
#define LOCK_MAX_PPB 100000	/* the most trim: 100 ppm, which the sound's clock follows (vpaudio VA_AIM_MS_S) */
#define LOCK_SLEW_PPB_S 5000	/* the trim moves no faster: 5 ppm a second */
#define LOCK_FRAC_BITS 17
#define LOCK_FRAC_MAX ((1u << LOCK_FRAC_BITS) - 1)

/* A frame's period from a vframe's duration (1/96000 s); 0 for none. */
static inline u32 lock_period_us(u32 duration)
{
	return (u32)((u64)duration * 1000 / 96);
}

/* d into (-period/2, period/2]: the short way round. */
static inline s32 lock_wrap(s32 d, u32 period)
{
	s32 p = (s32)period;

	d %= p;
	if (d > p / 2)
		d -= p;
	else if (d <= -(p - p / 2))
		d += p;
	return d;
}

/* The phase to hold for one found at `phase`: itself, a quarter period from
 * an end at least. */
static inline u32 lock_setpoint(u32 phase, u32 period)
{
	u32 lo = period / 4, hi = period - period / 4;

	phase %= period;
	return phase < lo ? lo : phase > hi ? hi : phase;
}

/* With no look-ahead the picture is to be as early as it can: the phase is
 * the time a frame waits for the output's refresh after it has arrived, so
 * the place to hold is the least that is safe, whatever was found: lead_us
 * after the frame is in, a quarter period at the most. (The trim is in
 * proportion to the error only: a source 50 ppm off rests 2.5 ms from the
 * place, so the lead must be more than that.) */
#define LOCK_LEAD_US 4000
static inline u32 lock_setpoint_early(u32 lead_us, u32 period)
{
	return lead_us < period / 4 ? lead_us : period / 4;
}

/* The error to trim by on the way to the early place: never the short way
 * round through the period's end (a frame left out, the delay a period
 * less at once, the sound with it) but down from wherever the phase is. */
static inline s32 lock_err_early(u32 phase, u32 want)
{
	return (s32)phase - (s32)want;
}

/* The periods of the input and the output are the same but for their clocks
 * (0.2 %: 24 and 23.976 are told apart by neither side's figures). */
static inline bool lock_same_rate(u32 in_us, u32 out_us)
{
	u32 d = in_us > out_us ? in_us - out_us : out_us - in_us;

	return in_us && out_us && (u64)d * 500 < in_us;
}

/* The trim dt_ms after `trim_ppb`, on its way to what err_us asks for
 * (positive: frames are taken late in the period, the output runs faster). */
static inline s32 lock_trim(s32 trim_ppb, s32 err_us, u32 dt_ms)
{
	s64 want = (s64)err_us * LOCK_KP_PPB_US;
	s32 most = (s32)((u64)LOCK_SLEW_PPB_S * (dt_ms > 2000 ? 2000 : dt_ms) / 1000);

	if (want > LOCK_MAX_PPB)
		want = LOCK_MAX_PPB;
	if (want < -LOCK_MAX_PPB)
		want = -LOCK_MAX_PPB;
	if (want > (s64)trim_ppb + most)
		return trim_ppb + most;
	if (want < (s64)trim_ppb - most)
		return trim_ppb - most;
	return (s32)want;
}

/* The PLL's fraction for a trim: m is its whole multiplier, base the
 * fraction the driver set. false when the fraction cannot hold the trim (it
 * stops at its end: the whole multiplier is never touched while it runs).
 * The driver's fraction is 0 for the 27 MHz modes at 59.94 only (480p,
 * hdmitx21 hw_t7.c): there the output can be made faster and not slower. */
static inline bool lock_frac(u32 m, u32 base, s32 trim_ppb, u32 *frac)
{
	s64 mult = ((s64)m << LOCK_FRAC_BITS) + base, d = mult * trim_ppb, v;

	d = d >= 0 ? (d + 500000000) / 1000000000 : -((-d + 500000000) / 1000000000);
	v = (s64)base + d;
	if (v < 0) {
		*frac = 0;
		return false;
	}
	if (v > LOCK_FRAC_MAX) {
		*frac = LOCK_FRAC_MAX;
		return false;
	}
	*frac = (u32)v;
	return true;
}

#endif
