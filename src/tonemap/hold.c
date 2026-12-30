// SPDX-License-Identifier: GPL-2.0-or-later
/*
 * hold.c - the look-ahead hold (part of tonemap.ko).
 *
 * A vframe receiver (from vdin0) and provider (to amvideo), both named
 * "vptm": the capture path is vfm "tvpath" = "vdin0 vptm amvideo" (vpin sets
 * it when this module is loaded). Every captured frame is taken from vdin at
 * once and queued; the video layer is offered the oldest frame only while
 * more than `lookahead` frames are queued, so each frame is shown `lookahead`
 * frames after it was captured, and the frames between are known in advance
 * (the look-ahead engine's input, plan "Look-ahead"). lookahead 0: frames
 * pass straight through.
 *
 * The held frames stay in vdin's own buffers: vdin needs `lookahead` plus the
 * ones the video layer and its own writer use (its frame_buff_num, set in the
 * device tree). With too few it simply has no buffer for a new frame and
 * drops it (counted in hold_state).
 *
 *   /sys/module/tonemap/parameters/lookahead   frames held (0-56)
 * More frames queued than that and its usual two beyond (the depth was
 * lowered, or the input ran a little faster than the output) go back to
 * vdin unshown, oldest first:
 * the delay is the depth asked for, not the most it has ever been. Until
 * 2026-12-09 a lowered depth left the queue as long as it was (measured: 8
 * held at depth 4, the status saying 4), so the picture stayed late and
 * vdin's buffers stayed taken.
 *
 *   /sys/module/tonemap/parameters/hold_state  "held N in X out Y reset Z drop D"
 */
#include <linux/kernel.h>
#include <linux/module.h>
#include <linux/moduleparam.h>
#include <linux/spinlock.h>
#include <linux/sched/clock.h>
#include <linux/amlogic/media/vfm/vframe.h>
#include <linux/amlogic/media/vfm/vframe_provider.h>
#include <linux/amlogic/media/vfm/vframe_receiver.h>

#include "hold.h"

#define HOLD_NAME "vptm"
#define HOLD_MAX 64

static uint lookahead;
module_param(lookahead, uint, 0644);
MODULE_PARM_DESC(lookahead, "frames held between capture and display (0-56)");
static uint early;
module_param(early, uint, 0644);
MODULE_PARM_DESC(early, "with no look-ahead, hand out the newest frame at once (vpin: vdin's skip_vf_num is 0; 2: its game mode 2)");
static char hold_state[96] = "idle";
module_param_string(hold_state, hold_state, sizeof(hold_state), 0444);

static DEFINE_SPINLOCK(hold_lock);
static struct vframe_s *q[HOLD_MAX];
static u32 qseq[HOLD_MAX];		/* each queued frame's capture count */
static unsigned int q_head, q_count;
static u32 next_seq, shown_seq;
static struct vframe_s *shown_vf;	/* the frame the video layer took last (vdin's: stays allocated) */
static unsigned long n_in, n_out, n_reset, n_drop;
/* From a frame starting to arrive (vdin's stamp at its input vsync) to the
 * video layer taking it here, microseconds, the last frame's. */
static uint taken_us;
module_param(taken_us, uint, 0444);
MODULE_PARM_DESC(taken_us, "the last frame shown: microseconds from its arrival starting to the video layer taking it");
/* vdin's game mode (vpin asks for it with no look-ahead): a frame is handed
 * over as its capture starts and shown a refresh later, when it is whole. Its
 * picture cannot be read here yet, so what is read as a frame comes in is
 * the frame before it, whole by then (the video layer has it, or vdin has
 * it back and writes it a period from now at the soonest), under the new
 * frame's count: the engine sees every picture a frame late. In vdin's mode
 * 2 (`early` 2) a frame is handed over a period before its capture starts:
 * there it is the frame two before, two frames late. */
static struct vframe_s *late_vf, *late_vf2;
static bool prov_up;
static bool stopping;			/* hold_exit: nothing more is taken or handed out */

static struct vframe_provider_s prov;
static struct vframe_receiver_s recv;

static unsigned int depth(void)
{
	return min_t(unsigned int, READ_ONCE(lookahead), HOLD_MAX - 8);
}

/* The queue runs at depth + 1 once a frame is handed out (trim_locked): a
 * frame goes out with the depth's frames and one more read behind it. */
u32 hold_ahead(void)
{
	return depth() + 1;
}

/* No look-ahead, and vdin hands every frame over as it arrives (vpin sets
 * `early` once it has told vdin so): the newest frame is shown, at the
 * first refresh after it is in. */
bool hold_none(void)
{
	return depth() == 0 && READ_ONCE(early);
}

/* The GPU scaler's turn at the frames shown within GS_AHEAD frames: the frame
 * at place i of the queue is shown once depth + 1 frames are queued from it
 * on, q_count - i are now. Called with hold_lock held. */
static void ahead_locked(void)
{
	unsigned int d = depth(), n, i;

	if (stopping || q_count + GS_AHEAD <= d + 1)
		return;
	n = min(q_count, q_count + GS_AHEAD - (d + 1));
	for (i = 0; i < n; i++)
		gs_frame_ahead(q[(q_head + i) % HOLD_MAX], qseq[(q_head + i) % HOLD_MAX]);
}

/* Everything vdin has ready into the queue. Called with hold_lock held. */
static void pull_locked(void)
{
	struct vframe_s *vf;

	if (stopping)
		return;
	while (q_count < HOLD_MAX && (vf = vf_get(HOLD_NAME))) {
		unsigned int at = (q_head + q_count) % HOLD_MAX;

		if (++next_seq == 0)		/* 0 means "none" */
			next_seq = 1;
		/* vdin marks a frame packed input MVC; the video layer then shows
		 * it the MVC way (half-height pictures, the second eye from a layer
		 * nobody set up: measured 2026-12-05 with wbcap, the second eye of
		 * frame packing out came out green with colour stripes). Here it is
		 * one plain picture, both eyes and the gap: the placement crops an
		 * eye out of it, or frame packing out shows it 1:1. */
		vf->type &= ~VIDTYPE_MVC;
		pass_mark(vf);
		dvmeta_mark(vf);
		q[at] = vf;
		qseq[at] = next_seq;
		q_count++;
		n_in++;
		if (vf->flag & VFRAME_FLAG_GAME_MODE) {
			struct vframe_s *whole = READ_ONCE(early) >= 2 && late_vf2 ? late_vf2 : late_vf;

			hold_frame_in(whole ? whole : vf, next_seq);
			late_vf2 = late_vf;
			late_vf = vf;
		} else {
			late_vf = late_vf2 = NULL;
			hold_frame_in(vf, next_seq);
		}
	}
	ahead_locked();
}

static void state_locked(void)
{
	scnprintf(hold_state, sizeof(hold_state), "held %u in %lu out %lu reset %lu drop %lu",
		  q_count, n_in, n_out, n_reset, n_drop);
}

/* The frames beyond the depth, oldest first, out of the queue and into
 * `back` (HOLD_MAX long). The queue's own steady state is kept: left to
 * itself it runs at depth + 1 after a frame is handed out, depth + 2 before
 * (measured on the box at 24 and 60 Hz), and that one frame is the time the
 * engine has to deliver a frame's curve before it is shown. Trimmed to
 * depth + 1 before the hand-out it ran one shorter and every frame got the
 * fallback curve (curves_exact stood still, 2026-12-09). Called with
 * hold_lock held; the caller gives the frames to vdin (trim_put) after
 * unlocking.
 *
 * With no look-ahead (depth 0: Low Latency, Bypass) there is no curve made
 * ahead to wait for, and that frame is only delay. It is there because vdin
 * calls a frame from HDMI good only when the next one has arrived (its
 * skip_vf_num, 1: frames around a break in the signal are left out), and the
 * video layer waits for that: the queue ran 2 before a hand-out and 1
 * after, every frame shown a period later than it could be (measured at
 * 60 Hz, 2026-12-24: 56.4 ms, 3.38 periods; 34.9 ms without). So with no
 * look-ahead vpin sets vdin's skip_vf_num to 0 and then `early` here, and
 * the newest frame is the one handed out. (It asks for vdin's game mode
 * too, which hands a frame over a period or two sooner still: late_vf.) Never `early` with skip_vf_num 1:
 * the video layer then takes a frame only every 11th refresh (it gives up
 * waiting after 10), and the rest are given back here. */
#define HOLD_SLACK 2
#define HOLD_SLACK_NONE 1
static unsigned int trim_locked(struct vframe_s **back)
{
	unsigned int n = 0, d = depth(), most = hold_none() ? HOLD_SLACK_NONE : d + HOLD_SLACK;

	if (stopping)
		return 0;
	while (q_count > most) {
		back[n++] = q[q_head];
		q_head = (q_head + 1) % HOLD_MAX;
		q_count--;
		n_drop++;
	}
	return n;
}

static void trim_put(struct vframe_s **back, unsigned int n)
{
	unsigned int i;

	for (i = 0; i < n; i++)
		vf_put(back[i], HOLD_NAME);
}

static struct vframe_s *hold_peek(void *arg)
{
	struct vframe_s *vf = NULL, *back[HOLD_MAX];
	unsigned long flags;
	unsigned int n;

	spin_lock_irqsave(&hold_lock, flags);
	pull_locked();
	n = trim_locked(back);		/* so that get hands out the frame peeked */
	if (!stopping && q_count > depth())
		vf = gs_pick(q[q_head], qseq[q_head], false);
	spin_unlock_irqrestore(&hold_lock, flags);
	trim_put(back, n);
	return vf;
}

static struct vframe_s *hold_get(void *arg)
{
	struct vframe_s *vf = NULL, *back[HOLD_MAX];
	unsigned long flags;
	unsigned int n;

	spin_lock_irqsave(&hold_lock, flags);
	pull_locked();
	n = trim_locked(back);
	if (!stopping && q_count > depth()) {
		vf = q[q_head];
		if (vf->ready_clock[0] > 0) {
			WRITE_ONCE(taken_us, (u32)div_u64(sched_clock() - vf->ready_clock[0], 1000));
			lock_sample(taken_us, vf->duration, q_count);
		}
		WRITE_ONCE(shown_seq, qseq[q_head]);
		hold_frame_out(vf, qseq[q_head]);
		pass_frame_out(vf, qseq[q_head]);
		vf = gs_pick(vf, qseq[q_head], true);	/* its picture from the GPU scaler, if that is ready */
		WRITE_ONCE(shown_vf, vf);
		q_head = (q_head + 1) % HOLD_MAX;
		q_count--;
		n_out++;
		ahead_locked();
	}
	state_locked();
	spin_unlock_irqrestore(&hold_lock, flags);
	trim_put(back, n);
	return vf;
}

bool hold_is_queued(u32 seq)
{
	unsigned long flags;
	unsigned int i;
	bool found = false;

	spin_lock_irqsave(&hold_lock, flags);
	for (i = 0; i < q_count && !found; i++)
		found = qseq[(q_head + i) % HOLD_MAX] == seq;
	spin_unlock_irqrestore(&hold_lock, flags);
	return found;
}

u32 hold_shown_seq(void)
{
	return READ_ONCE(shown_seq);
}

/* tonemap_main.c (timing tests): the picture after the video processing, as
 * the kernel measures it every refresh into the frame being shown (amvecm's
 * vpp_get_vframe_hist_info: the luma sum and pixel count at the VPP's
 * input, after the HDR block; seen on the Cube 2026-12-16 to follow the
 * curve: a still's mean bin 6.29, 5.76 with every gain halved). */
bool hold_shown_stat(u32 *seq, u32 *sum, u32 *pixels)
{
	struct vframe_s *vf = READ_ONCE(shown_vf);

	if (!vf)
		return false;
	*seq = READ_ONCE(shown_seq);
	*sum = vf->prop.hist.vpp_luma_sum;
	*pixels = vf->prop.hist.vpp_pixel_sum;
	return true;
}

static void hold_put(struct vframe_s *vf, void *arg)
{
	vf_put(gs_put(vf), HOLD_NAME);		/* back to vdin (the captured frame an out frame stood for) */
}

static int hold_states(struct vframe_states *states, void *arg)
{
	unsigned long flags;

	spin_lock_irqsave(&hold_lock, flags);
	states->vf_pool_size = HOLD_MAX;
	states->buf_avail_num = q_count > depth() ? q_count - depth() : 0;
	states->buf_free_num = HOLD_MAX - q_count;
	states->buf_recycle_num = 0;
	spin_unlock_irqrestore(&hold_lock, flags);
	return 0;
}

static int hold_prov_event(int type, void *data, void *arg)
{
	return 0;
}

static const struct vframe_operations_s hold_prov_ops = {
	.peek = hold_peek,
	.get = hold_get,
	.put = hold_put,
	.event_cb = hold_prov_event,
	.vf_states = hold_states,
};

/* Return every queued frame to vdin (a reset: the frames are still vdin's). */
static void give_back(void)
{
	struct vframe_s *back[HOLD_MAX];
	unsigned int n, i;
	unsigned long flags;

	spin_lock_irqsave(&hold_lock, flags);
	for (n = 0; n < q_count; n++)
		back[n] = q[(q_head + n) % HOLD_MAX];
	q_head = q_count = 0;
	shown_seq = 0;
	shown_vf = NULL;
	late_vf = late_vf2 = NULL;
	n_reset++;
	state_locked();
	spin_unlock_irqrestore(&hold_lock, flags);
	gs_reset(false);
	for (i = 0; i < n; i++)
		vf_put(back[i], HOLD_NAME);
}

/* Forget the queue (vdin is going away and frees its buffers itself). */
static void drop_all(void)
{
	unsigned long flags;

	spin_lock_irqsave(&hold_lock, flags);
	q_head = q_count = 0;
	shown_seq = 0;
	shown_vf = NULL;
	late_vf = late_vf2 = NULL;
	n_reset++;
	state_locked();
	spin_unlock_irqrestore(&hold_lock, flags);
	gs_reset(false);
	hold_reset();
}

static int hold_recv_event(int type, void *data, void *arg)
{
	unsigned long flags;
	bool ready;

	switch (type) {
	case VFRAME_EVENT_PROVIDER_REG:
		drop_all();
		hold_frames_gone();
		gs_reset(true);
		vf_reg_provider(&prov);
		prov_up = true;
		break;
	case VFRAME_EVENT_PROVIDER_UNREG:
		/* vdin frees its buffers when this returns (vdin_stop_dec: the
		 * provider is out of vfm's table already, so no frame comes
		 * after the queue is emptied). The threads that read frames by
		 * address must be done with them first: called from
		 * vf_unreg_provider, in the stopping process, no lock held. */
		drop_all();
		hold_frames_gone();
		if (prov_up)
			vf_unreg_provider(&prov);
		prov_up = false;
		/* after the video layer has let go of its frames: the GPU
		 * scaler's buffers, one of which it may have been showing */
		gs_reset(true);
		break;
	case VFRAME_EVENT_PROVIDER_LIGHT_UNREG:
		drop_all();
		if (prov_up)
			vf_light_unreg_provider(&prov);
		break;
	case VFRAME_EVENT_PROVIDER_RESET:
		give_back();
		hold_reset();
		vf_notify_receiver(HOLD_NAME, type, data);
		break;
	case VFRAME_EVENT_PROVIDER_VFRAME_READY:
		spin_lock_irqsave(&hold_lock, flags);
		pull_locked();
		ready = q_count > depth();
		state_locked();
		spin_unlock_irqrestore(&hold_lock, flags);
		if (ready)
			vf_notify_receiver(HOLD_NAME, type, NULL);
		break;
	case VFRAME_EVENT_PROVIDER_QUREY_STATE:
		return vf_notify_receiver(HOLD_NAME, type, data) == RECEIVER_ACTIVE ?
			RECEIVER_ACTIVE : RECEIVER_INACTIVE;
	default:
		return vf_notify_receiver(HOLD_NAME, type, data);
	}
	return 0;
}

static const struct vframe_receiver_op_s hold_recv_ops = {
	.event_cb = hold_recv_event,
};

int hold_init(void)
{
	vf_provider_init(&prov, HOLD_NAME, &hold_prov_ops, NULL);
	vf_receiver_init(&recv, HOLD_NAME, &hold_recv_ops, NULL);
	return vf_reg_receiver(&recv);
}

/* Unloading: the frames held are vdin's, and it never takes them back by
 * itself (vf_unreg_receiver only clears a slot): with look-ahead N, N of its
 * buffers stayed taken until vdin restarted. amvideo is told to stop asking
 * first, then the frames go back while vdin still has them mapped. */
void hold_exit(void)
{
	unsigned long flags;

	spin_lock_irqsave(&hold_lock, flags);
	stopping = true;
	spin_unlock_irqrestore(&hold_lock, flags);
	if (prov_up)
		vf_unreg_provider(&prov);
	prov_up = false;
	give_back();
	vf_unreg_receiver(&recv);
}
