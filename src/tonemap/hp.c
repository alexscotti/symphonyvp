// SPDX-License-Identifier: GPL-2.0-or-later
/*
 * hp.c - an HDR10+ input's figures (part of tonemap.ko; the format is in
 * hp_math.h).
 *
 * The receiver's driver puts the source's HDR10+ packet on every frame it
 * captures while one is being sent. As a frame enters the hold its packet is
 * read here and kept by the frame's capture count, for the records sent to
 * the daemon: a frame's figures go out with that frame, shown or captured
 * (the look-ahead), not with whichever frame arrived last.
 *
 *   /sys/module/tonemap/parameters/hp_state  "ok N none M sig S: <the last packet, hex>"
 *       frames with a packet, frames without, the last frame's signal type
 */
#include <linux/kernel.h>
#include <linux/module.h>
#include <linux/moduleparam.h>
#include <linux/spinlock.h>
#include <linux/string.h>
#include <linux/amlogic/media/vfm/vframe.h>

#include "tonemap_uapi.h"
#include "hold.h"
#include "hp_math.h"

static char hp_state[160] = "idle";
module_param_string(hp_state, hp_state, sizeof(hp_state), 0444);
MODULE_PARM_DESC(hp_state, "an HDR10+ input's packet: frames with one, without, the last one");

#define HP_RING 64
static struct {
	u32 seq;
	struct vp_tm_hp h;
} hp_of[HP_RING];			/* each captured frame's figures, by its capture count */
static DEFINE_SPINLOCK(hp_lock);
static unsigned long n_ok, n_none;

/* tonemap_main.c, as a frame enters the hold (interrupt context). */
void hp_frame(struct vframe_s *vf, u32 seq)
{
	const u8 *raw = (const u8 *)&vf->prop.hdr10p_data;
	struct vp_tm_hp h;
	unsigned long flags;
	bool ok;

	BUILD_BUG_ON(sizeof(vf->prop.hdr10p_data) < HP_RAW);
	ok = hp_parse(raw, &h);
	spin_lock_irqsave(&hp_lock, flags);
	hp_of[seq % HP_RING].seq = seq;
	hp_of[seq % HP_RING].h = h;
	if (ok)
		n_ok++;
	else
		n_none++;
	spin_unlock_irqrestore(&hp_lock, flags);
	if ((n_ok + n_none) % 24 == 1)
		scnprintf(hp_state, sizeof(hp_state), "ok %lu none %lu sig %#x: %*phN",
			  n_ok, n_none, vf->signal_type, HP_RAW, raw);
}

/* What captured frame `seq` carried, into a record; nothing when it is not
 * known (0, or too long ago) or carried none. */
void hp_fill(u32 seq, struct vp_tm_frame *r)
{
	unsigned long flags;

	spin_lock_irqsave(&hp_lock, flags);
	if (seq && hp_of[seq % HP_RING].seq == seq)
		r->hp = hp_of[seq % HP_RING].h;
	else
		memset(&r->hp, 0, sizeof(r->hp));
	spin_unlock_irqrestore(&hp_lock, flags);
}

void hp_reset(void)
{
	unsigned long flags;

	spin_lock_irqsave(&hp_lock, flags);
	memset(hp_of, 0, sizeof(hp_of));
	n_ok = n_none = 0;
	spin_unlock_irqrestore(&hp_lock, flags);
}
