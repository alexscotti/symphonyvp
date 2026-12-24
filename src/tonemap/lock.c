// SPDX-License-Identifier: GPL-2.0-or-later
/*
 * lock.c - the output's clock held to the input's (part of tonemap.ko).
 *
 * See lock_math.h for why and the measurements. hold.c tells every frame the
 * video layer takes (lock_sample, interrupt context); twice a second the
 * phase of those frames is averaged and the HDMI transmitter's PLL fraction
 * is trimmed to hold it where it was found. The picture's delay then stays
 * what it was at the start of a film, and no frame is shown twice or left
 * out for the two clocks.
 *
 * The fraction is the hdmitx driver's register (it writes it at a mode set,
 * never otherwise). What is read back is ours only if it is what we wrote
 * last with the same CTRL0: anything else is a fraction the driver has set
 * since, and is taken as the new one to trim from.
 *
 *   /sys/module/tonemap/parameters/lock        1 (default): hold; 0: the fraction as the driver set it
 *   /sys/module/tonemap/parameters/lock_lead_us  no look-ahead: the phase held (us; a quarter period at the most)
 *   /sys/module/tonemap/parameters/lock_state  "<state> phase P want W period T trim N ppb frac F base B steps S ..."
 * state: idle (no frames, or lock 0), apart (the input and the output are of
 * different rates: nothing to hold), locked, limit (the trim has been at its
 * most for two minutes: the clocks are further apart than it reaches; or the
 * fraction is at its end).
 * steps: frames taken half a period or more off the one before, since the
 * module was loaded, and the last one's size, the time since the frame
 * before it, and the frames held then.
 */
#include <linux/kernel.h>
#include <linux/module.h>
#include <linux/moduleparam.h>
#include <linux/io.h>
#include <linux/ktime.h>
#include <linux/spinlock.h>
#include <linux/workqueue.h>
#include <linux/sched/clock.h>
#include <linux/amlogic/media/vout/vinfo.h>
#include <linux/amlogic/media/vout/vout_notify.h>

#include "hold.h"
#include "lock_math.h"

/* T7: ANACTRL_HDMIPLL_CTRL0 and CTRL1 (hdmitx21/hw/register.h: the analog
 * control block at 0xfe008000, registers 0x70 and 0x71). */
#define LOCK_PLL_PHYS 0xfe0081c0
#define LOCK_PLL_M(ctrl0) ((ctrl0) & 0x1ff)
#define LOCK_TICK_MS 500
#define LOCK_MIN_FRAMES 4	/* in a tick, to judge the phase by */
#define LOCK_LIMIT_TICKS 240	/* at the most trim this long (2 minutes): not a start's pull to its place */

static bool lock = true;
module_param(lock, bool, 0644);
MODULE_PARM_DESC(lock, "hold the output's clock to the input's (1), or leave the PLL as the driver set it (0)");
static char lock_state[224] = "idle";
module_param_string(lock_state, lock_state, sizeof(lock_state), 0444);

static uint lock_lead_us = LOCK_LEAD_US;
module_param(lock_lead_us, uint, 0644);
MODULE_PARM_DESC(lock_lead_us, "with no look-ahead: a frame is shown this long after it is in (a quarter period at the most)");

static void __iomem *pll;
static struct delayed_work lock_work;

/* What hold.c saw since the last tick. */
static DEFINE_SPINLOCK(s_lock);
static struct {
	u32 n, period, ref;	/* frames; their period; the first one's phase */
	s64 sum;		/* of each phase less ref, the short way round */
	bool reset;		/* the hold was emptied: a new signal */
	u32 prev_taken;
	u64 prev_clock;
	u32 steps, step_gap_us, step_held;
	s32 step_us;
} s;

/* Only the work touches these. */
static bool have_base, held;	/* held: a place to hold has been chosen */
static bool early;		/* that place is the early one (no look-ahead) */
static u32 base, ctrl0, wrote, want;
static s32 trim;
static u32 at_most;		/* ticks in a row with the trim at its most */
static ktime_t last_tick;

void lock_sample(u32 taken_us, u32 duration, u32 queued)
{
	u32 period = lock_period_us(duration), phase;
	u64 now = sched_clock();

	if (!period)
		return;
	spin_lock(&s_lock);
	phase = taken_us % period;
	if (s.period != period) {
		s.n = 0;
		s.period = period;
	}
	if (!s.n++) {
		s.ref = phase;
		s.sum = 0;
	} else {
		s.sum += lock_wrap((s32)phase - (s32)s.ref, period);
	}
	if (s.prev_clock && !s.reset) {
		s32 d = (s32)taken_us - (s32)s.prev_taken;

		if (d >= (s32)(period / 2) || -d >= (s32)(period / 2)) {
			s.steps++;
			s.step_us = d;
			s.step_gap_us = (u32)div_u64(now - s.prev_clock, 1000);
			s.step_held = queued;
		}
	}
	s.prev_taken = taken_us;
	s.prev_clock = now;
	spin_unlock(&s_lock);
}

void lock_reset(void)
{
	unsigned long flags;

	spin_lock_irqsave(&s_lock, flags);
	s.reset = true;
	s.n = 0;
	s.prev_clock = 0;
	spin_unlock_irqrestore(&s_lock, flags);
}

static u32 out_period_us(void)
{
	const struct vinfo_s *v = get_current_vinfo();

	if (!v || !v->sync_duration_num || !v->sync_duration_den)
		return 0;
	return (u32)div_u64((u64)v->sync_duration_den * 1000000, v->sync_duration_num);
}

/* The fraction for `trim`, written if it is not there. false: at its end. */
static bool pll_trim(void)
{
	unsigned long flags;
	u32 c0, c1, frac;
	bool fits;

	/* the driver's mode set must not fall between the read and the write */
	local_irq_save(flags);
	c0 = readl(pll);
	c1 = readl(pll + 4);
	if (!have_base || c0 != ctrl0 || c1 != wrote) {
		have_base = true;
		base = c1;
		ctrl0 = c0;
	}
	fits = lock_frac(LOCK_PLL_M(c0), base, trim, &frac);
	if (frac != c1)
		writel(frac, pll + 4);
	wrote = frac;
	local_irq_restore(flags);
	return fits;
}

static void lock_tick(struct work_struct *w)
{
	const char *state = "idle";
	ktime_t now = ktime_get();
	u32 dt = (u32)ktime_ms_delta(now, last_tick), n, period, ref, phase = 0, steps, gap, sheld;
	s32 step, err = 0;
	s64 sum;
	bool reset, fits;
	unsigned long flags;

	last_tick = now;
	spin_lock_irqsave(&s_lock, flags);
	n = s.n;
	period = s.period;
	ref = s.ref;
	sum = s.sum;
	reset = s.reset;
	s.n = 0;
	s.reset = false;
	steps = s.steps;
	step = s.step_us;
	gap = s.step_gap_us;
	sheld = s.step_held;
	spin_unlock_irqrestore(&s_lock, flags);

	if (reset)
		held = false;
	if (!READ_ONCE(lock) || n < LOCK_MIN_FRAMES) {
		/* nothing to hold: back to the driver's fraction, as gently */
		held = false;
		trim = lock_trim(trim, 0, dt);
	} else if (!lock_same_rate(period, out_period_us())) {
		state = "apart";
		held = false;
		trim = lock_trim(trim, 0, dt);
	} else {
		s32 mean = (s32)ref + (s32)div_s64(sum, n);

		phase = (u32)((mean % (s32)period + (s32)period) % (s32)period);
		/* no look-ahead: the early place; the look-ahead coming back
		 * holds the phase where that left it */
		if (held && early != hold_none())
			held = false;
		early = hold_none();
		if (early) {
			want = lock_setpoint_early(READ_ONCE(lock_lead_us), period);
			held = true;
			err = lock_err_early(phase, want);
		} else {
			if (!held) {
				want = lock_setpoint(phase, period);
				held = true;
			}
			err = lock_wrap((s32)phase - (s32)want, period);
		}
		trim = lock_trim(trim, err, dt);
		/* a start found near an end is pulled to its place at the most
		 * trim for a minute or so: that is the lock at work (the early
		 * place may be most of a period away: minutes at 24 Hz) */
		at_most = (trim >= LOCK_MAX_PPB || trim <= -LOCK_MAX_PPB) &&
			  !(early && err > 1000) ? at_most + 1 : 0;
		state = at_most > LOCK_LIMIT_TICKS ? "limit" : "locked";
	}
	if (!held)
		at_most = 0;
	fits = pll_trim();
	if (!fits && held)
		state = "limit";
	scnprintf(lock_state, sizeof(lock_state),
		  "%s phase %u want %u period %u trim %d ppb frac %#x base %#x steps %u last %d us gap %u us held %u early %u",
		  state, phase, held ? want : 0, period, trim, wrote, base, steps, step, gap, sheld, held && early);
	schedule_delayed_work(&lock_work, msecs_to_jiffies(LOCK_TICK_MS));
}

int lock_init(void)
{
	pll = ioremap(LOCK_PLL_PHYS, 8);
	if (!pll)
		return -ENOMEM;
	last_tick = ktime_get();
	INIT_DELAYED_WORK(&lock_work, lock_tick);
	schedule_delayed_work(&lock_work, msecs_to_jiffies(LOCK_TICK_MS));
	return 0;
}

void lock_exit(void)
{
	if (!pll)
		return;
	cancel_delayed_work_sync(&lock_work);
	/* the driver's fraction back, unless it has set another since */
	if (have_base && readl(pll) == ctrl0 && readl(pll + 4) == wrote && wrote != base)
		writel(base, pll + 4);
	iounmap(pll);
	pll = NULL;
}
