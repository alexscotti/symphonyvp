/* SPDX-License-Identifier: GPL-2.0-or-later */
/* logic.h - vpaudio's pure decisions, with no system calls: included by
 * vpaudio.c and compiled on the host by tests/test_vpaudio_logic.py. */
#ifndef VPAUDIO_LOGIC_H
#define VPAUDIO_LOGIC_H
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

/* What the samples carry. PCM, or an IEC 61937 bitstream (the samples are
 * then data bursts, and must reach the output bit for bit). */
enum va_kind { VA_PCM, VA_AC3, VA_EAC3, VA_DTS, VA_DTSHD, VA_TRUEHD, VA_KINDS };
static const char *const va_kind_name[VA_KINDS] = { "pcm", "ac3", "eac3", "dts", "dtshd", "truehd" };

/* --- IEC 61937: which bitstream, from the burst preambles --------------------
 * A burst starts with Pa Pb Pc Pd as 16-bit words (0xF872 0x4E1F, then the
 * data type in Pc's low 7 bits). Samples are 32-bit, the 16 bits at the top.
 * No preamble for VA_QUIET_MS: PCM again. */
#define VA_PA 0xF872
#define VA_PB 0x4E1F
#define VA_QUIET_MS 400

struct va_detect {
	uint16_t w1, w2;	/* the two words before this one */
	int kind;
	long quiet;		/* samples since the last preamble */
	long bursts;
};

/* Pc to a kind; -1 for a burst that says nothing about it (null, pause). */
static inline int va_pc_kind(unsigned int pc)
{
	switch (pc & 0x7f) {
	case 0x01: return VA_AC3;
	case 0x15: return VA_EAC3;
	case 0x0b: case 0x0c: case 0x0d: return VA_DTS;
	case 0x11: return VA_DTSHD;
	case 0x16: return VA_TRUEHD;
	case 0x00: case 0x03: return -1;
	default: return -2;	/* not a type we pass: not taken as a preamble */
	}
}

static inline void va_detect_init(struct va_detect *d)
{
	memset(d, 0, sizeof(*d));
	d->kind = VA_PCM;
}

/* n samples (all channels, as interleaved); samples_per_s = rate x channels.
 * Returns the kind after them. */
static inline int va_detect_feed(struct va_detect *d, const int32_t *s, size_t n, long samples_per_s)
{
	long quiet_max = samples_per_s / 1000 * VA_QUIET_MS;
	size_t i;

	for (i = 0; i < n; i++) {
		uint16_t w = (uint16_t)((uint32_t)s[i] >> 16);

		if (d->w2 == VA_PA && d->w1 == VA_PB) {
			int k = va_pc_kind(w);

			if (k >= -1) {
				d->quiet = 0;
				d->bursts++;
				if (k >= 0)
					d->kind = k;
			}
		}
		d->w2 = d->w1;
		d->w1 = w;
		if (d->quiet < quiet_max)
			d->quiet++;
		else
			d->kind = VA_PCM;
	}
	return d->kind;
}

/* --- where it goes out --------------------------------------------------------
 * Two ways to the HDMI transmitter: the SPDIF device (two channels: stereo
 * PCM and the bitstreams that fit in them) and the TDM one (eight channels:
 * multichannel PCM and the high bit rate bitstreams). codec is the item of
 * the kernel's "Audio spdif format" / "Audio I2S to HDMITX Format" controls,
 * which tell the transmitter what it is sending. */
enum { VA_CODEC_PCM = 0, VA_CODEC_AC3 = 2, VA_CODEC_DTS = 3, VA_CODEC_EAC3 = 4, VA_CODEC_DTSHD = 5,
       VA_CODEC_MULTI_PCM = 6, VA_CODEC_TRUEHD = 7, VA_CODEC_DTSHD_MA = 8, VA_CODEC_HIGH_SR_PCM = 9 };

struct va_route {
	int tdm;	/* 1: the TDM device, 0: the SPDIF one */
	int channels;	/* captured and played */
	int codec;
};

/* The input's channels from the receiver's count (0: none said) and whether
 * its audio packets are high bit rate ones. A source may leave the count at
 * 0 ("refer to the stream"), and the frame still tells: high bit rate audio
 * (TrueHD, DTS-HD MA) is always carried as eight channels, any other packet
 * as two (2-channel PCM, or AC-3, DTS or DD+ as IEC 61937). Seen
 * 2026-12-13, a TrueHD film the receiver reported with 0 channels after the
 * input was opened again; 2026-12-15, an Oppo UDP-203 sending AC-3 with 0
 * channels: the box stayed silent until it read them so. */
static inline int va_input_channels(int count, int hbr)
{
	return count > 0 ? count : hbr ? 8 : 2;
}

/* channels and hbr (the input's audio packets are high bit rate ones) as the
 * receiver reports them. */
static inline struct va_route va_route_of(int kind, int rate, int channels, int hbr)
{
	struct va_route r;

	r.tdm = hbr || channels > 2;
	r.channels = r.tdm ? 8 : 2;
	if (r.tdm)
		r.codec = kind == VA_TRUEHD ? VA_CODEC_TRUEHD : kind == VA_DTSHD ? VA_CODEC_DTSHD_MA : VA_CODEC_MULTI_PCM;
	else
		r.codec = kind == VA_AC3 ? VA_CODEC_AC3 : kind == VA_DTS ? VA_CODEC_DTS :
			  kind == VA_EAC3 ? VA_CODEC_EAC3 : kind == VA_DTSHD ? VA_CODEC_DTSHD :
			  rate > 48000 ? VA_CODEC_HIGH_SR_PCM : VA_CODEC_PCM;
	return r;
}

/* --- a capture that brings nothing ---------------------------------------------
 * High bit rate packets carry a bitstream only, so a capture of them with no
 * burst in it is a source that is paused (it may keep the packets going, all
 * zero) or a capture that is stuck: seen 2026-12-28, TrueHD after a chapter
 * skip and a rewind, the receiver reporting high bit rate audio, stable, and
 * every sample captured zero for five minutes over three restarts of the
 * source's stream. The two look the same from here, and opening the capture
 * again costs nothing in either (there is no sound to lose), so it is opened
 * again after this long without a burst, less often each time. Whether that
 * frees a stuck one is not known yet: the log tells. */
#define VA_STUCK_FIRST_S 2.0
#define VA_STUCK_MOST_S 30.0

static inline double va_stuck_wait_s(int tries)
{
	double s = VA_STUCK_FIRST_S;

	while (tries-- > 0 && s < VA_STUCK_MOST_S)
		s *= 2;
	return s < VA_STUCK_MOST_S ? s : VA_STUCK_MOST_S;
}

/* 1: open the capture again. pcm_s: since the last burst was missed (or the
 * capture opened); tries: opened again so far without a burst since. */
static inline int va_stuck(int hbr, int kind, double pcm_s, int tries)
{
	return hbr && kind == VA_PCM && pcm_s >= va_stuck_wait_s(tries);
}

/* --- the delay ----------------------------------------------------------------
 * The delay is every frame between the input and the output: waiting in the
 * capture device, in the ring here, and queued in the playback device.
 * VA_DELAY_MIN_MS is the least that can be held: the output is fed a 10 ms
 * period at a time and must not run dry between two of them (it was 50 ms,
 * with the kind of a new stream in mind; that is VA_KNOWN_MS now, and the
 * picture with no look-ahead is 21 ms at 60 Hz).
 * VA_KNOWN_MS: a capture that has just opened may begin in the middle of a
 * bitstream's burst, and the kind is known only from the next burst's
 * preamble (AC-3: every 32 ms); nothing is played before that much has been
 * looked at, or a bitstream's first bursts would go out as PCM, as noise.
 * Later a change of kind begins with its preamble and is seen as it is
 * captured, before it leaves. */
#define VA_DELAY_MIN_MS 20
#define VA_KNOWN_MS 50
#define VA_DELAY_MAX_MS 2000

/* May a capture that has taken `seen` frames so far start its output, with
 * `have` of them waiting and `target` to hold? */
static inline int va_may_start(long seen, long have, long target, int rate)
{
	return seen >= (long)rate * VA_KNOWN_MS / 1000 && have >= target;
}

static inline long va_delay_frames(int rate, int delay_ms)
{
	if (delay_ms < VA_DELAY_MIN_MS)
		delay_ms = VA_DELAY_MIN_MS;
	if (delay_ms > VA_DELAY_MAX_MS)
		delay_ms = VA_DELAY_MAX_MS;
	return (long)rate * delay_ms / 1000;
}

struct va_ring {
	uint8_t *buf;
	size_t cap, fill, rd;	/* frames */
	size_t fb;		/* bytes in a frame */
};

static inline int va_ring_init(struct va_ring *r, size_t frames, size_t frame_bytes)
{
	r->buf = malloc(frames * frame_bytes);
	r->cap = frames;
	r->fb = frame_bytes;
	r->fill = r->rd = 0;
	return r->buf ? 0 : -1;
}

static inline void va_ring_free(struct va_ring *r)
{
	free(r->buf);
	r->buf = NULL;
}

static inline void va_ring_clear(struct va_ring *r)
{
	r->fill = r->rd = 0;
}

/* Frames taken (all of them unless the ring is full). */
static inline size_t va_ring_push(struct va_ring *r, const void *frames, size_t n)
{
	size_t wr = (r->rd + r->fill) % r->cap, first;

	if (n > r->cap - r->fill)
		n = r->cap - r->fill;
	first = n < r->cap - wr ? n : r->cap - wr;
	memcpy(r->buf + wr * r->fb, frames, first * r->fb);
	memcpy(r->buf, (const uint8_t *)frames + first * r->fb, (n - first) * r->fb);
	r->fill += n;
	return n;
}

/* The oldest frames, as far as they lie in one piece: where, and how many. */
static inline size_t va_ring_peek(const struct va_ring *r, const uint8_t **at)
{
	*at = r->buf + r->rd * r->fb;
	return r->fill < r->cap - r->rd ? r->fill : r->cap - r->rd;
}

static inline void va_ring_drop(struct va_ring *r, size_t n)
{
	if (n > r->fill)
		n = r->fill;
	r->rd = (r->rd + n) % r->cap;
	r->fill -= n;
}

/* --- holding the delay --------------------------------------------------------
 * The input's clock is the source's, the output's is the box's, so the delay
 * drifts (50 ppm is 360 ms in a two hour film). The output clock is trimmed
 * to hold it: err_ms is the measured delay less the wanted one (more than
 * wanted: play faster, a positive trim), dt_s the time since the last step.
 * The delay moves by (drift - trim) x 0.001 ms a second per ppm, so with
 * these gains it settles in a few minutes with little overshoot, and a
 * reading that is off by a millisecond (the devices count in steps of 64
 * frames: measured on the box, the one second average moves by 1.4 ms with
 * no change of clock) moves the clock by 10 ppm only. Beyond VA_RESYNC_MS
 * the output starts again instead.
 *
 * A wanted delay that moves is followed by the clock as well when it can be:
 * starting again is a second and more of silence (the ring fills to the whole
 * delay). The picture's delay moves by one frame in the middle of a film: the
 * input and the output are not locked, so their phase drifts until a frame is
 * shown twice or left out (seen 2026-12-22 at 23.976: 1084 -> 1126 ms after
 * 34 minutes, each such move a dropout). The clock must not jump either: with
 * the 42 ms given to the servo at once the trim went to about -350 ppm in one
 * step and a dropout was heard at that moment, with DTS-HD MA into a Marantz
 * (2026-12-22; that the receiver lost its lock is the likely reason, not
 * measured). So what the servo holds (va_aim) walks to the wanted delay at
 * VA_AIM_MS_S and the trim follows a few ppm at a time: one frame at 24 Hz
 * takes about seven minutes, never further out of step than that frame. An
 * output that starts begins at the delay it has, for the same reason.
 *
 * Since 2026-12-23 the box holds its output's clock to the input's
 * (src/tonemap/lock.c), so the picture's delay no longer moves by a frame in
 * a film: what is left to follow here is the few milliseconds the lock moves
 * the picture when a film starts near the end of a period, and a frame's move
 * with a source further off than the lock reaches. */
#define VA_SERVO_KP 10.0	/* ppm per ms */
#define VA_SERVO_KI 0.05	/* ppm per ms second */
#define VA_SERVO_STEP_S 2.0	/* the delay is averaged this long for a step */
#define VA_SERVO_MAX_PPM 500.0
#define VA_RESYNC_MS 40.0	/* off what is held (va_aim), not the wanted delay */
#define VA_AIM_MS_S 0.1		/* what is held moves this fast: 100 ppm of trim */
#define VA_RETARGET_MS 10	/* a wanted delay that moves by less never starts the output again */
#define VA_SLEW_MS 60		/* nor does one that moves by less than this once the sound has settled */
#define VA_SETTLE_S 10.0	/* playing this long: settled (a new start finds its phase before) */

struct va_servo {
	double integ;	/* ms seconds */
};

/* What the servo holds, dt_s later, on its way to the wanted delay. */
static inline double va_aim(double aim_ms, double wanted_ms, double dt_s)
{
	double d = wanted_ms - aim_ms, most = VA_AIM_MS_S * dt_s;

	return d > most ? aim_ms + most : d < -most ? aim_ms - most : wanted_ms;
}

/* 1: a wanted delay that moved by diff_ms is worth starting the output again.
 * by_user: the Audio Offset changed (heard at once, for setting it by ear);
 * playing_s: since the output started. */
static inline int va_retarget_restarts(long diff_ms, int by_user, double playing_s)
{
	return labs(diff_ms) >= (by_user || playing_s < VA_SETTLE_S ? VA_RETARGET_MS : VA_SLEW_MS);
}

static inline double va_servo_step(struct va_servo *s, double err_ms, double dt_s)
{
	double lim = VA_SERVO_MAX_PPM / VA_SERVO_KI, ppm;

	s->integ += err_ms * dt_s;
	if (s->integ > lim)
		s->integ = lim;
	if (s->integ < -lim)
		s->integ = -lim;
	ppm = VA_SERVO_KP * err_ms + VA_SERVO_KI * s->integ;
	if (ppm > VA_SERVO_MAX_PPM)
		ppm = VA_SERVO_MAX_PPM;
	if (ppm < -VA_SERVO_MAX_PPM)
		ppm = -VA_SERVO_MAX_PPM;
	return ppm;
}

#endif
