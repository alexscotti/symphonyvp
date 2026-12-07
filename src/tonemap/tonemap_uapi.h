/* SPDX-License-Identifier: GPL-2.0-or-later WITH Linux-syscall-note */
/*
 * tonemap_uapi.h - /dev/symphonyvp_tm, between tonemap.ko and the curve daemon.
 *
 * read():  struct vp_tm_frame records, in order, from a queue of VP_TM_QUEUE
 *          (blocks until there is one this open file has not read; O_NONBLOCK
 *          and poll work). `kind` says what each is: VP_TM_SHOWN, a frame's
 *          histogram as it is shown (the HDR2 block), or VP_TM_CAPTURED, a
 *          frame's histogram when it was captured (the look-ahead hold, before
 *          it is shown). A reader too slow for the queue loses the oldest
 *          records (counted in the `dropped` parameter).
 * write(): one struct vp_tm_curve. Untagged: applied from the next frame on.
 *          Tagged (VP_TM_CURVE_SEQ): applied when the captured frame `seq` is
 *          shown (the look-ahead); until a tagged curve for the frame shown
 *          has arrived, the newest curve is used (counted). If no curve
 *          arrives for VP_TM_CLIENT_TIMEOUT_MS, the module falls back to its
 *          fixed curve (module parameter `lut`) until one does.
 *
 * The curve format (measured on the T7, see the plan's Q-B4):
 *   point i sits at linear light x_i, 10000 nits = 2^32 (the kernel's
 *   gen_oe_x_val(): 0, 2^4..2^10, then 4 points per octave to 2^19, 8 per
 *   octave to 2^30, 16 from 2^31, last 2^32-1);
 *   gain is u12, 64 = 1.0; out = nits / 10000 * gain / 64, 1.0 = output
 *   full scale; 1..4095: below 64 it attenuates (measured on the Cube
 *   2026-12-07: flat gains 256 to 8 on a paused HDR frame, the output
 *   pictured with wb_capture, each halving 0.72-0.75 of the signal, 0.73
 *   being half the light at gamma 2.2). The kernel's own algorithm stops at
 *   64. Applied to R, G and B alike, indexed by max(R,G,B).
 * The histogram: 128 bins of max(R,G,B) over the active picture.
 * lhist (captured frames only; all zero when not measured): the same bins of
 * the pixels' luminance (BT.2020, PQ of the linear Y), for a gain indexed by
 * luminance (the module's index_mode 1).
 * max_cll, max_fall, master_max, master_min: the input's HDR static metadata
 * as the receiver gives it with the frame (0: none).
 */
#ifndef SYMPHONYVP_TONEMAP_UAPI_H
#define SYMPHONYVP_TONEMAP_UAPI_H

#include <linux/types.h>

#define VP_TM_DEVICE "/dev/symphonyvp_tm"
#define VP_TM_VERSION 3
#define VP_TM_QUEUE 128
#define VP_TM_SHOWN 0
#define VP_TM_CAPTURED 1
#define VP_TM_CURVE_SEQ 1
#define VP_TM_POINTS 149
#define VP_TM_BINS 128
#define VP_TM_GAIN_ONE 64
#define VP_TM_GAIN_MIN 1
#define VP_TM_GAIN_MAX 4095
#define VP_TM_CLIENT_TIMEOUT_MS 2000

struct vp_tm_frame {
	__u32 version;          /* VP_TM_VERSION */
	__u32 frame;            /* hook calls since load (wraps) */
	__u64 time_ns;          /* ktime_get_ns() at the hook */
	__u32 pixels;           /* sum of the bins */
	__u32 source;           /* SHOWN: curve this frame got: 0 fixed, 1 client, 2 its own tagged */
	__u32 kind;             /* VP_TM_SHOWN or VP_TM_CAPTURED */
	__u32 seq;              /* the captured frame (the hold's count from 1); 0: unknown */
	__u32 hist[VP_TM_BINS];
	__u32 lhist[VP_TM_BINS]; /* CAPTURED: luminance; all 0: not measured */
	__u32 max_cll, max_fall, master_max, master_min;
};

struct vp_tm_curve {
	__u32 version;          /* VP_TM_VERSION */
	__u32 frame;            /* the frame it was made from (for latency stats) */
	__u32 seq;              /* with VP_TM_CURVE_SEQ: the captured frame it is for */
	__u32 flags;            /* VP_TM_CURVE_SEQ */
	__u32 gain[VP_TM_POINTS];
};

#endif
