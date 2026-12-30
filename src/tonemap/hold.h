/* SPDX-License-Identifier: GPL-2.0-or-later */
/* hold.c (the look-ahead hold) and its hooks into tonemap.c. */
#ifndef VP_HOLD_H
#define VP_HOLD_H

#include <linux/types.h>

struct vframe_s;

int hold_init(void);
void hold_exit(void);

/* tonemap_main.c: a frame entered the hold (captured; interrupt context);
 * seq counts captured frames from 1. */
void hold_frame_in(struct vframe_s *vf, u32 seq);
/* hold.c: the captured frame the video layer took last (being shown); 0 none. */
u32 hold_shown_seq(void);
/* hold.c: the kernel's own measure of the picture after processing, in the frame shown. */
bool hold_shown_stat(u32 *seq, u32 *sum, u32 *pixels);
/* aspect.h: frame `seq` goes to the video layer now (interrupt context). */
void hold_frame_out(struct vframe_s *vf, u32 seq);
/* tonemap_main.c: the hold was emptied (a new signal). */
void hold_reset(void);
/* tonemap_main.c: vdin is starting or stopping and frees its frames when it
 * stops (process context, may sleep): when this returns no thread reads a
 * frame's memory any more. */
void hold_frames_gone(void);
/* hold.c: the frames read before a frame is shown: the look-ahead depth and
 * the one the queue runs beyond it. */
u32 hold_ahead(void);
/* hold.c: no look-ahead, and frames come from vdin as they arrive: the
 * picture is to be as early as it can. */
bool hold_none(void);
/* hold.c: is captured frame `seq` still in the hold (not given back)? */
bool hold_is_queued(u32 seq);

/* lock.c: the output's clock held to the input's. A frame the video layer
 * takes taken_us after it arrived, its duration (1/96000 s) and the frames
 * queued then (interrupt context); the hold was emptied. */
void lock_sample(u32 taken_us, u32 duration, u32 queued);
void lock_reset(void);
int lock_init(void);
void lock_exit(void);

struct vp_tm_frame;
/* capture.c: measure a captured frame (interrupt context: queues the work). */
void capture_frame(struct vframe_s *vf, u32 seq);
/* capture.c: the byte positions of the two lumas in a 4:2:2 copy's pixel
 * pair (dw_order). */
void capture_dw_luma(u32 *y0, u32 *y1);
int capture_init(void);
void capture_exit(void);
void capture_flush(void);	/* see hold_frames_gone */
void rec_frame(struct vframe_s *vf, u32 seq);
void rec_flush(void);
int rec_init(void);
void rec_exit(void);
/* dvmeta.c: a standard Dolby Vision input's metadata, read from each captured
 * frame (interrupt context: hands it to a thread); the counts start again. */
void dvmeta_frame(struct vframe_s *vf, u32 seq);
void dvmeta_mark(struct vframe_s *vf);
void dvmeta_reset(void);
void dvmeta_flush(void);
/* dvmeta.c: what captured frame `seq`'s metadata says, into a record (the
 * newest read when it is not known); is `vf` a frame dvmeta reads and measures? */
void dvmeta_fill(u32 seq, struct vp_tm_frame *r);
bool dvmeta_takes(struct vframe_s *vf);
/* dvmeta.c: the bars captured frame `seq` names (left right top bottom, in
 * pixels of the source's frame, w x h); false when it names none or is not
 * known. */
bool dvmeta_bars_of(u32 seq, u32 *four, u32 *w, u32 *h);
bool dvmeta_active(void);	/* such an input is being read */
/* dvmeta.c: captured frame `seq`'s metadata payload into `out` and the frame
 * it was read from (w x h); its size, 0 when none is known. *exact: the
 * frame's own; else the newest read. */
u32 dvmeta_payload_of(u32 seq, u8 *out, u32 cap, u32 *w, u32 *h, bool *exact);
/* pass.c: Source Direct. Frame `seq` goes to the video layer now (interrupt
 * context); the hold was emptied. */
void pass_frame_out(struct vframe_s *vf, u32 seq);
void pass_mark(struct vframe_s *vf);
/* tonemap_main.c: the bars such a passed-on frame names, reported (pass.c). */
void tm_pass_bars(u32 seq, u32 w, u32 h);
void pass_reset(void);
void pass_init(void);
void pass_exit(void);
/* capture.c: such a frame measured from the stored picture (dvmeta.c's thread). */
struct dvm_info;
void capture_dv(unsigned long phys, u32 stride, u32 w, u32 h, u32 seq,
		const s32 *a, const s32 *g, const s32 *off, const struct dvm_info *d);
/* hp.c: an HDR10+ input's figures, read from each captured frame (interrupt
 * context) and put into the records by the frame's capture count. */
void hp_frame(struct vframe_s *vf, u32 seq);
void hp_fill(u32 seq, struct vp_tm_frame *r);
void hp_reset(void);
int dvmeta_init(void);
void dvmeta_exit(void);
/* tonemap_main.c: a VP_TM_CAPTURED record for the daemon; the bars the
 * display-side search found (frame pixels: top left bottom right, frame W H). */
void tm_queue_captured(const struct vp_tm_frame *r);
void tm_bars(u32 *t, u32 *l, u32 *b, u32 *r, u32 *fw, u32 *fh);
/* tonemap_main.c: the input's HDR static metadata now, into four u32
 * (max_cll, max_fall, master_max, master_min of struct vp_tm_frame). */
void tm_meta(u32 *four);

struct vp_tm_lut3d;
/* lut3d.c: the output's 3D LUT. */
int lut3d_set(const struct vp_tm_lut3d *l);
void lut3d_tick(bool tone_mapping);
void lut3d_shown(u32 seq);
int lut3d_init(void);
void lut3d_exit(void);

/* gs.c: the GPU scaler. A frame is given to the daemon GS_AHEAD frames before
 * it is shown. */
#define GS_AHEAD 3
void gs_frame_ahead(struct vframe_s *vf, u32 seq);
struct vframe_s *gs_pick(struct vframe_s *vf, u32 seq, bool final);
struct vframe_s *gs_put(struct vframe_s *vf);
bool gs_shown_frame(int *crop);
bool gs_shown_map(s32 *y0, u32 *step, u32 *out_h, u32 *src_h);
void gs_reset(bool gone);
int gs_init(void);
void gs_exit(void);
/* tonemap_main.c: how captured frame `seq` is placed when it is shown: the
 * crop (source pixels: top left bottom right), the window (output pixels: x y
 * width height) and the video layer's screen mode; false when not known. */
bool tm_place_for(u32 seq, int *crop, int *win, u32 *mode);

#endif
