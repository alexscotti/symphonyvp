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
 *          A write of one struct vp_tm_lut3d instead sets the output's 3D
 *          LUT (below).
 *
 * The 3D LUT (measured on the Cube 2026-12-07: a table of one colour
 * replaced the whole picture, the identity table gave back the same picture
 * byte for byte): 17 x 17 x 17 points on the output signal after the HDR
 * block, which is Y'CbCr, 12 bits, limited range; point k of an axis is code
 * 256 k (the last one 4095). data[] holds, for the point (y, cb, cr) at index
 * (y * 17 + cb) * 17 + cr, the three output codes Y' Cb Cr. It covers the
 * whole output, graphics included, so the module keeps it on only while
 * frames are being tone mapped, and off for SDR passed through. vpd fills it
 * to map BT.2020 into a smaller gamut, and with a standard Dolby Vision
 * picture's chroma weight, which changes from shot to shot: a table with
 * VP_TM_LUT3D_SEQ is loaded when the captured frame `seq` is shown (a few
 * may wait; one without is loaded at once, and drops those waiting).
 * A table is written over the one before between two frames; only turning
 * it on or off shows within a frame.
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
 * dv_min, dv_max, dv_avg: a standard Dolby Vision picture's own figures for
 * the shot the frame is in (its metadata's level 1: 12-bit PQ codes; measured
 * on the Cube 2026-12-11 over three minutes of a film: they change from shot
 * to shot, not from frame to frame); all 0: none. A film made with content
 * mapping 4.0 also sends offsets to them (level 3): they are counted in, and
 * dv_l3 is 1.
 * dv_src_max: the source's peak the picture names (12-bit PQ); dv_trims and
 * dv_trim: its trims (level 2, at most VP_TM_TRIMS), each the target display's
 * peak (12-bit PQ), slope, offset, power, chroma weight and saturation gain as
 * the picture carries them (2048 is none).
 *
 * hp: an HDR10+ input's figures for the scene the frame is in, as the source
 * sends them with the picture (seen on the Cube 2026-12-15); flags 0: none.
 *
 * A curve's sat: the saturation the frame is shown with, VP_TM_SAT_ONE (4096)
 * as it is, VP_TM_SAT_MIN to VP_TM_SAT_MAX. Used for a standard Dolby Vision
 * picture only (its samples are I, P and T: the module scales P and T in the
 * HDR block's input matrix, with the frame's gain); nothing for any other
 * input.
 */
#ifndef SYMPHONYVP_TONEMAP_UAPI_H
#define SYMPHONYVP_TONEMAP_UAPI_H

#include <linux/types.h>
#include <linux/ioctl.h>

#define VP_TM_DEVICE "/dev/symphonyvp_tm"
#define VP_TM_VERSION 10
#define VP_TM_QUEUE 128
#define VP_TM_SHOWN 0
#define VP_TM_CAPTURED 1
#define VP_TM_CURVE_SEQ 1
#define VP_TM_POINTS 149
#define VP_TM_BINS 128
#define VP_TM_ZX 16
#define VP_TM_ZY 9
#define VP_TM_ZONES (VP_TM_ZX * VP_TM_ZY)
#define VP_TM_ZONE_ONE 512      /* a zone's level: its mean PQ bin times this (0..127 * 512) */
#define VP_TM_GAIN_ONE 64
#define VP_TM_GAIN_MIN 1
#define VP_TM_GAIN_MAX 4095
#define VP_TM_CLIENT_TIMEOUT_MS 2000
#define VP_TM_TRIMS 3
#define VP_TM_L8S 4
#define VP_TM_DV_CM40 2         /* made with content mapping 4.0 (level 8 or 254): its trims are level 8's, not dv_trim */
#define VP_TM_DV_BARS 1         /* the picture's metadata names bars (level 5, any side above 0) */
#define VP_TM_SAT_ONE 4096
#define VP_TM_SAT_MIN 2048
#define VP_TM_SAT_MAX 6144

#define VP_TM_HP_VALID 1
#define VP_TM_HP_OVERLAY 2
#define VP_TM_HP_NO_DELAY 4

/* An HDR10+ input's figures for the scene the frame is in (hp_math.h). */
struct vp_tm_hp {
	__u16 flags;            /* VP_TM_HP_VALID: the frame carried them (else all 0); _OVERLAY: the source
				 * has graphics over the picture; _NO_DELAY: as the source set it */
	__u16 peak;             /* max(R,G,B) 99.98 % of the scene's pixels stay under, nits (4080: or more) */
	__u16 avg;              /* the scene's average max(R,G,B), nits */
	__u16 target;           /* the display peak the curve is for, nits (0: none named) */
	__u16 dist[9];          /* the scene's distribution as sent: [1] is peak, [2] a percentage, the rest nits */
	__u16 knee_x, knee_y;   /* the curve's knee point, 0..1023 of the scene's range and of the target's */
	__u16 anchors;          /* the curve's anchors after the knee, 0..9 */
	__u16 anchor[9];        /* 0..255 */
	__u16 pad;
};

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
	__u32 dv_min, dv_max, dv_avg, dv_src_max;
	__u32 dv_trims;
	__u16 dv_trim[VP_TM_TRIMS][6];
	__u16 dv_l3;            /* 1: dv_min, dv_max and dv_avg include the picture's level 3 offsets */
	__u16 dv_flags;         /* VP_TM_DV_*; padding, always 0, before 2026-12-22 */
	struct vp_tm_hp hp;
	/* CAPTURED: the picture (inside the bars) in VP_TM_ZX x VP_TM_ZY zones, row by
	 * row from the top left: each zone's mean max(R,G,B) bin times VP_TM_ZONE_ONE.
	 * For telling a cut from motion: what changed where. */
	__u16 zone[VP_TM_ZONES];
	__u32 zones;            /* VP_TM_ZONES: zone[] measured (a black picture is all 0); 0: not */
	/* CAPTURED: 1: measured over another part of the picture than the captured
	 * frame before it (the bars found, lost or changed; a new crop). What its
	 * histogram differs by from that frame's is then the area's doing, not
	 * the picture's, and its zones, laid over another area, are not sent
	 * (zones 0). Until version 9 these four bytes were padding. */
	__u32 area_new;
	/* A content mapping 4.0 film's trims (level 8), at most VP_TM_L8S: the
	 * target display's index (0: none here), slope, offset, power, chroma
	 * weight, saturation gain, mid contrast and clip trim, 2048 for none as
	 * the picture carries them (also for those a shorter block leaves out). */
	__u16 dv_l8[VP_TM_L8S][8];
};

#define VP_TM_LUT3D_SIDE 17
#define VP_TM_LUT3D_POINTS (VP_TM_LUT3D_SIDE * VP_TM_LUT3D_SIDE * VP_TM_LUT3D_SIDE)
#define VP_TM_LUT3D_ON 1
#define VP_TM_LUT3D_SEQ 2

struct vp_tm_lut3d {
	__u32 version;          /* VP_TM_VERSION */
	__u32 flags;            /* VP_TM_LUT3D_ON: use the table (without: no table, data ignored); VP_TM_LUT3D_SEQ */
	__u32 seq;              /* with VP_TM_LUT3D_SEQ: the captured frame it is for */
	__u16 data[VP_TM_LUT3D_POINTS * 3];
};

/* A write of one struct vp_tm_oe sets the output curve (the kernel's
 * oe_y_lut_sdr: OE_POINTS values 0..4095 on the gain LUT's axis) and loads
 * it in the same vsync as a frame's gains (kernel patch 0025), so a curve
 * made for a new output scale and the gains made for it reach the picture
 * on the same frame. With VP_TM_OE_SEQ: with the gains of the captured frame
 * `seq` (the look-ahead; or of a later frame, if that one is never shown);
 * without: with the next untagged curve written after it. A curve not
 * loaded within VP_TM_OE_LATE_MS is loaded with the next frame's gains. */
#define VP_TM_OE_POINTS 149
#define VP_TM_OE_SEQ 1
#define VP_TM_OE_LATE_MS 500

struct vp_tm_oe {
	__u32 version;          /* VP_TM_VERSION */
	__u32 flags;            /* VP_TM_OE_SEQ */
	__u32 seq;              /* with VP_TM_OE_SEQ: the captured frame it is for */
	__s32 lut[VP_TM_OE_POINTS];
};

struct vp_tm_curve {
	__u32 version;          /* VP_TM_VERSION */
	__u32 frame;            /* the frame it was made from (for latency stats) */
	__u32 seq;              /* with VP_TM_CURVE_SEQ: the captured frame it is for */
	__u32 flags;            /* VP_TM_CURVE_SEQ */
	__u32 gain[VP_TM_POINTS];
	__u32 sat;              /* the picture's saturation, VP_TM_SAT_ONE as it is (see above) */
};

/* ---- the GPU scaler (gs.c): a second device, for the scaling daemon ----
 *
 * read() gives one struct vp_gs_job at a time (it waits for one; poll works).
 * VP_GS_JOB: make frame `seq`'s picture `out_h` lines tall from its source
 * lines (the width as it is: the video layer's own scaler does that way) into
 * out buffer `out_idx`, then say VP_GS_IOC_DONE. VP_GS_NEED: no registered
 * out buffer is `out_bytes` long: register VP_GS_OUTS of at least that
 * (VP_GS_IOC_OUT). VP_GS_RESET: the capture stopped; every source buffer's
 * memory is no longer the capture's, and the out buffers are forgotten:
 * close them all (the next frame asks for out buffers again).
 *
 * A source buffer is the capture's own memory, given as a dma-buf
 * (VP_GS_IOC_SRC, by the job's src_id; the same id is the same memory until a
 * VP_GS_RESET). An out buffer is the daemon's: a dma-buf of one contiguous
 * piece, filled the way the source frame is stored (10-bit 4:2:2, full pack,
 * out_stride bytes a line). */
#define VP_GS_DEVICE "/dev/symphonyvp_gs"
#define VP_GS_VERSION 1
#define VP_GS_OUTS 8
#define VP_GS_JOB 1
#define VP_GS_NEED 2
#define VP_GS_RESET 3

struct vp_gs_job {
	__u32 version;          /* VP_GS_VERSION */
	__u32 kind;             /* VP_GS_JOB, _NEED or _RESET */
	__u32 gen;              /* counts the capture's starts and stops */
	__u32 seq;              /* the captured frame */
	__u32 src_id;           /* its buffer */
	__u32 src_off;          /* the picture's first byte in the buffer */
	__u32 src_w, src_h;     /* pixels, lines */
	__u32 src_stride;       /* bytes a line */
	__u32 src_type;         /* the frame's vframe type ... */
	__u32 src_bits;         /* ... and bitdepth: how its pixels are stored */
	__s32 y0;               /* the source line (16.16) under the centre of out line 0 */
	__u32 step;             /* source lines an out line (16.16) */
	__u32 out_idx;
	__u32 out_w, out_h;     /* pixels, lines */
	__u32 out_stride;       /* bytes a line */
	__u32 out_bytes;        /* out_stride * out_h */
};

struct vp_gs_out {
	__u32 idx;              /* 0 .. VP_GS_OUTS - 1 */
	__s32 fd;               /* a dma-buf; -1: forget the buffer */
};

struct vp_gs_done {
	__u32 gen, seq, out_idx;
	__u32 us;               /* what the frame took, for the statistics */
};

#define VP_GS_IOC_SRC  _IOW('G', 1, __u32)              /* the dma-buf of source buffer src_id: returns its fd */
#define VP_GS_IOC_OUT  _IOW('G', 2, struct vp_gs_out)
#define VP_GS_IOC_DONE _IOW('G', 3, struct vp_gs_done)

#endif
