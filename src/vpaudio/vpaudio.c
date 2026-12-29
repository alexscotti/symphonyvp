// SPDX-License-Identifier: GPL-2.0-or-later
/*
 * vpaudio - the HDMI input's audio to the HDMI output, delayed.
 *
 * The picture leaves the box later than it came in (capture, look-ahead,
 * display). vpaudio carries the sound through and holds it back by the same
 * time, so whatever is connected to the output gets both in step.
 *
 *   vpaudio --config /run/symphonyvp/audio.conf --status /run/symphonyvp/audio.json
 *
 * The config (written by vpapi, read again when it changes):
 *   enabled=1        0: nothing is carried
 *   delay_ms=125     the delay to hold (VA_DELAY_MIN_MS at least)
 *   offset_ms=0      the user's part of it (Audio Offset)
 *
 * How: the receiver's audio is read from an ALSA capture device (device tree
 * patch 0003): "EXTN" for two channels ("Audio In Source" = FRHDMIRX, the
 * receiver's SPDIF output), TDM-B's input for more and for high bit rate
 * bitstreams (TDMIN_B, the receiver's I2S output), as 32-bit samples at the
 * rate the receiver reports ("HDMIIN audio ..." controls). The
 * samples go through a ring to a playback device that feeds the HDMI
 * transmitter: "SPDIF" for two channels (stereo PCM, Dolby Digital, DTS,
 * Dolby Digital Plus), "TDM-C" for eight (multichannel PCM, Dolby TrueHD,
 * DTS-HD Master Audio). Bitstreams are IEC 61937 bursts in the samples: they
 * are found by their preambles (logic.h), copied bit for bit, and the
 * transmitter is told the type through the "... format" control before the
 * device is opened.
 *
 * The delay is every frame between the two devices (capture, ring,
 * playback). It is measured every pass and averaged over two seconds; the
 * output clock is trimmed to hold it ("SPDIF CLK Fine Setting" /
 * "TDM MCLK Fine Setting", in Hz of the device's master clock). When the
 * delay is off by more than VA_RESYNC_MS, the wanted delay moves too far for
 * the clock to follow (va_retarget_restarts), the kind of audio changes, or a
 * device over/underruns, the output starts again: the ring is emptied and
 * fills to the delay before the first sample plays.
 */
#define _GNU_SOURCE
#include <alsa/asoundlib.h>
#include <errno.h>
#include <math.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>
#include "logic.h"

#define CARD "hw:0"
#define IN_SOURCE_FRHDMIRX 8	/* "Audio In Source" */
#define IN_SOURCE_TDMIN_B 1
#define RX_OUT_SPDIF 0		/* "HDMIIN Audio output mode": how the receiver hands its audio on */
#define RX_OUT_I2S 1
#define TX_SOURCE_SPDIF 0	/* "HDMITX Audio Source Select" */
#define TX_SOURCE_TDM_C 4
#define PACKET_HBR 4		/* "HDMIIN Audio Packet" */
#define FINE_ZERO 1000000	/* the "... Fine Setting" controls: this is no change */
#define RING_S 3

static const char *conf_path = "/run/symphonyvp/audio.conf", *status_path = "/run/symphonyvp/audio.json";
static volatile sig_atomic_t stop;
static snd_ctl_t *ctl;
static int verbose, forced_delay = -1;
static long restarts;
static int reopens;	/* the capture opened again since the last burst (va_stuck) */

static void on_signal(int s) { (void)s; stop = 1; }

static void say(const char *fmt, ...)
{
	va_list ap;

	va_start(ap, fmt);
	vfprintf(stderr, fmt, ap);
	va_end(ap);
	fputc('\n', stderr);
}

static double now_s(void)
{
	struct timespec t;

	clock_gettime(CLOCK_MONOTONIC, &t);
	return t.tv_sec + t.tv_nsec / 1e9;
}

/* --- the sound card's controls, by name ---------------------------------------- */
static int ctl_id(const char *name, snd_ctl_elem_id_t *id)
{
	snd_ctl_elem_list_t *list;
	unsigned int n, i;
	int found = -1;

	snd_ctl_elem_list_alloca(&list);
	if (snd_ctl_elem_list(ctl, list) < 0)
		return -1;
	n = snd_ctl_elem_list_get_count(list);
	if (snd_ctl_elem_list_alloc_space(list, n) < 0)
		return -1;
	if (snd_ctl_elem_list(ctl, list) == 0)
		for (i = 0; i < snd_ctl_elem_list_get_used(list); i++)
			if (!strcmp(snd_ctl_elem_list_get_name(list, i), name)) {
				snd_ctl_elem_list_get_id(list, i, id);
				found = 0;
				break;
			}
	snd_ctl_elem_list_free_space(list);
	return found;
}

/* -1: no such control, or it cannot be read */
static long ctl_get(const char *name)
{
	snd_ctl_elem_id_t *id;
	snd_ctl_elem_info_t *info;
	snd_ctl_elem_value_t *v;

	snd_ctl_elem_id_alloca(&id);
	snd_ctl_elem_info_alloca(&info);
	snd_ctl_elem_value_alloca(&v);
	if (ctl_id(name, id) < 0)
		return -1;
	snd_ctl_elem_info_set_id(info, id);
	snd_ctl_elem_value_set_id(v, id);
	if (snd_ctl_elem_info(ctl, info) < 0 || snd_ctl_elem_read(ctl, v) < 0)
		return -1;
	switch (snd_ctl_elem_info_get_type(info)) {
	case SND_CTL_ELEM_TYPE_BOOLEAN: return snd_ctl_elem_value_get_boolean(v, 0);
	case SND_CTL_ELEM_TYPE_INTEGER: return snd_ctl_elem_value_get_integer(v, 0);
	case SND_CTL_ELEM_TYPE_ENUMERATED: return snd_ctl_elem_value_get_enumerated(v, 0);
	default: return -1;
	}
}

static int ctl_set(const char *name, long val)
{
	snd_ctl_elem_id_t *id;
	snd_ctl_elem_info_t *info;
	snd_ctl_elem_value_t *v;
	int r;

	snd_ctl_elem_id_alloca(&id);
	snd_ctl_elem_info_alloca(&info);
	snd_ctl_elem_value_alloca(&v);
	if (ctl_id(name, id) < 0) {
		say("no control '%s'", name);
		return -1;
	}
	snd_ctl_elem_info_set_id(info, id);
	snd_ctl_elem_value_set_id(v, id);
	if (snd_ctl_elem_info(ctl, info) < 0)
		return -1;
	switch (snd_ctl_elem_info_get_type(info)) {
	case SND_CTL_ELEM_TYPE_BOOLEAN: snd_ctl_elem_value_set_boolean(v, 0, val); break;
	case SND_CTL_ELEM_TYPE_INTEGER: snd_ctl_elem_value_set_integer(v, 0, val); break;
	case SND_CTL_ELEM_TYPE_ENUMERATED: snd_ctl_elem_value_set_enumerated(v, 0, (unsigned int)val); break;
	default: return -1;
	}
	r = snd_ctl_elem_write(ctl, v);
	if (r < 0)
		say("control '%s' = %ld: %s", name, val, snd_strerror(r));
	return r < 0 ? -1 : 0;
}

/* --- the input as the receiver reports it -------------------------------------- */
struct input {
	int stable, rate, channels, hbr;
};

static void read_input(struct input *in)
{
	static const int rates[] = { 0, 32000, 44100, 48000, 88200, 96000, 176400, 192000 };
	long r = ctl_get("HDMIIN audio samplerate"), c = ctl_get("HDMIIN audio channels");

	in->rate = r >= 0 && r < 8 ? rates[r] : 0;
	in->hbr = ctl_get("HDMIIN Audio Packet") == PACKET_HBR;
	in->channels = va_input_channels(c > 0 ? (int)c + 1 : 0, in->hbr);
	in->stable = ctl_get("HDMIIN audio stable") == 1 && in->rate && in->channels;
}

static int same_input(const struct input *a, const struct input *b)
{
	return a->stable == b->stable && a->rate == b->rate && a->channels == b->channels && a->hbr == b->hbr;
}

/* --- config and status --------------------------------------------------------- */
struct conf {
	int enabled, delay_ms, offset_ms;
	time_t mtime;
	long mtime_ns;
};

/* 1 when it was read again */
static int read_conf(struct conf *c)
{
	struct stat st;
	char line[128];
	FILE *f;

	if (forced_delay >= 0) {
		c->enabled = 1;
		c->delay_ms = forced_delay;
		return 0;
	}
	if (stat(conf_path, &st) < 0) {
		if (!c->mtime && !c->enabled)
			return 0;
		memset(c, 0, sizeof(*c));
		return 1;
	}
	if (st.st_mtim.tv_sec == c->mtime && st.st_mtim.tv_nsec == c->mtime_ns)
		return 0;
	f = fopen(conf_path, "r");
	if (!f)
		return 0;
	c->enabled = 0;
	c->delay_ms = 0;
	c->offset_ms = 0;
	while (fgets(line, sizeof(line), f)) {
		sscanf(line, "enabled=%d", &c->enabled);
		sscanf(line, "delay_ms=%d", &c->delay_ms);
		sscanf(line, "offset_ms=%d", &c->offset_ms);
	}
	fclose(f);
	c->mtime = st.st_mtim.tv_sec;
	c->mtime_ns = st.st_mtim.tv_nsec;
	return 1;
}

struct status {
	const char *state;	/* off, no_input, starting, running */
	struct input in;
	int kind, tdm, delay_ms;
	double measured_ms, ppm;
};

static void write_status(const struct status *s)
{
	char tmp[256];
	FILE *f;

	snprintf(tmp, sizeof(tmp), "%s.tmp", status_path);
	f = fopen(tmp, "w");
	if (!f)
		return;
	fprintf(f, "{\"state\": \"%s\", \"rate\": %d, \"channels\": %d, \"hbr\": %s, \"kind\": \"%s\", "
		"\"output\": \"%s\", \"delay_ms\": %d, \"measured_ms\": %.1f, \"trim_ppm\": %.1f, \"restarts\": %ld}\n",
		s->state, s->in.rate, s->in.channels, s->in.hbr ? "true" : "false", va_kind_name[s->kind],
		s->tdm ? "tdm" : "spdif", s->delay_ms, s->measured_ms, s->ppm, restarts);
	fclose(f);
	rename(tmp, status_path);
}

/* --- the devices ---------------------------------------------------------------- */
/* The card's PCM device whose name starts with `prefix` (/proc/asound/pcm:
 * "00-04: EXTN-dummy ..."); -1 when there is none. */
static int pcm_device(const char *prefix)
{
	char line[256];
	int dev = -1, card, d;
	FILE *f = fopen("/proc/asound/pcm", "r");

	if (!f)
		return -1;
	while (fgets(line, sizeof(line), f)) {
		char *name = strchr(line, ':');

		if (sscanf(line, "%d-%d", &card, &d) == 2 && card == 0 && name && !strncmp(name + 2, prefix, strlen(prefix))) {
			dev = d;
			break;
		}
	}
	fclose(f);
	return dev;
}

static snd_pcm_t *open_pcm(const char *prefix, snd_pcm_stream_t dir, int rate, int channels, snd_pcm_uframes_t *period)
{
	snd_pcm_hw_params_t *hw;
	snd_pcm_sw_params_t *sw;
	snd_pcm_uframes_t buffer;
	snd_pcm_t *p;
	char name[32];
	int dev = pcm_device(prefix), r;
	unsigned int got = (unsigned int)rate;

	if (dev < 0) {
		say("no PCM device '%s'", prefix);
		return NULL;
	}
	snprintf(name, sizeof(name), CARD ",%d", dev);
	r = snd_pcm_open(&p, name, dir, 0);
	if (r < 0) {
		say("%s (%s): %s", name, prefix, snd_strerror(r));
		return NULL;
	}
	*period = (snd_pcm_uframes_t)rate / 100;		/* 10 ms */
	buffer = *period * (dir == SND_PCM_STREAM_CAPTURE ? 16 : 6);
	snd_pcm_hw_params_alloca(&hw);
	snd_pcm_sw_params_alloca(&sw);
	if ((r = snd_pcm_hw_params_any(p, hw)) < 0 ||
	    (r = snd_pcm_hw_params_set_access(p, hw, SND_PCM_ACCESS_RW_INTERLEAVED)) < 0 ||
	    (r = snd_pcm_hw_params_set_format(p, hw, SND_PCM_FORMAT_S32_LE)) < 0 ||
	    (r = snd_pcm_hw_params_set_channels(p, hw, (unsigned int)channels)) < 0 ||
	    (r = snd_pcm_hw_params_set_rate_near(p, hw, &got, NULL)) < 0 ||
	    (r = snd_pcm_hw_params_set_period_size_near(p, hw, period, NULL)) < 0 ||
	    (r = snd_pcm_hw_params_set_buffer_size_near(p, hw, &buffer)) < 0 ||
	    (r = snd_pcm_hw_params(p, hw)) < 0) {
		say("%s (%s) %d Hz %d ch: %s", name, prefix, rate, channels, snd_strerror(r));
		snd_pcm_close(p);
		return NULL;
	}
	if ((int)got != rate) {
		say("%s (%s): %u Hz, not %d", name, prefix, got, rate);
		snd_pcm_close(p);
		return NULL;
	}
	/* playback starts with its first frame; neither stops by itself short of an over/underrun */
	snd_pcm_sw_params_current(p, sw);
	snd_pcm_sw_params_set_start_threshold(p, sw, 1);
	snd_pcm_sw_params_set_avail_min(p, sw, *period);
	snd_pcm_sw_params(p, sw);
	snd_pcm_prepare(p);
	if (verbose)
		say("%s (%s) open: %d Hz, %d ch, period %lu, buffer %lu", name, prefix, rate, channels, *period, buffer);
	return p;
}

/* The output for a route. The transmitter is told what it will carry first:
 * the playback driver reads the format when the device is set up. */
static snd_pcm_t *open_output(const struct va_route *rt, int rate, snd_pcm_uframes_t *period)
{
	if (rt->tdm) {
		ctl_set("Audio I2S to HDMITX Format", rt->codec);
		ctl_set("HDMITX Audio Source Select", TX_SOURCE_TDM_C);
		return open_pcm("TDM-C", SND_PCM_STREAM_PLAYBACK, rate, rt->channels, period);
	}
	ctl_set("Audio spdif format", rt->codec);
	ctl_set("HDMITX Audio Source Select", TX_SOURCE_SPDIF);
	return open_pcm("SPDIF-SPDIF", SND_PCM_STREAM_PLAYBACK, rate, rt->channels, period);
}

/* The output clock, ppm from its own rate. The SPDIF control takes the
 * change from the device's rate; the TDM one adds to what it was set to
 * last, so it gets the difference. */
struct trim {
	int tdm;
	long clock_hz;		/* the device's master clock, read when it opened */
	long applied_hz;
};

static void trim_init(struct trim *t, int tdm)
{
	t->tdm = tdm;
	t->clock_hz = ctl_get(tdm ? "TDM MCLK Fine Setting" : "SPDIF CLK Fine Setting");
	t->applied_hz = 0;
}

static double trim_set(struct trim *t, double ppm)
{
	long hz;

	if (t->clock_hz <= 0)
		return 0;
	hz = lround(ppm * 1e-6 * (double)t->clock_hz);
	if (t->tdm)
		hz &= ~1L;	/* the driver sets even rates only */
	if (hz != t->applied_hz) {
		if (t->tdm)
			ctl_set("TDM MCLK Fine Setting", FINE_ZERO + hz - t->applied_hz);
		else
			ctl_set("SPDIF CLK Fine Setting", FINE_ZERO + hz);
		t->applied_hz = hz;
	}
	return (double)hz * 1e6 / (double)t->clock_hz;
}

/* --- one input format, until it changes ----------------------------------------- */
static void session(const struct input *in, struct conf *conf)
{
	struct va_route rt = va_route_of(VA_PCM, in->rate, in->channels, in->hbr);
	int channels = rt.channels, kind = VA_PCM, started = 0, pass = 0, frames_s = 0;
	snd_pcm_uframes_t period, out_period;
	snd_pcm_t *cap, *out = NULL;
	struct va_detect det;
	struct va_ring ring;
	struct va_servo servo = { 0 };
	struct trim trim = { 0 };
	struct status st = { .state = "starting", .in = *in };
	struct input now;
	double sum_frames = 0, t_servo = now_s(), t_started = 0, aim_ms = -1, t_pcm;
	long target = va_delay_frames(in->rate, conf->delay_ms), n_sum = 0, seen = 0;
	int offset = conf->offset_ms;
	int32_t *buf;

	/* Two channels come as SPDIF into "EXTN"; more, and the high bit rate
	 * bitstreams, as I2S into TDM-B's input (its source is the receiver:
	 * the device tree's tdmin-src-name). */
	if (rt.tdm) {
		ctl_set("HDMIIN Audio output mode", RX_OUT_I2S);
		ctl_set("Audio In Source", IN_SOURCE_TDMIN_B);
		cap = open_pcm("TDM-B", SND_PCM_STREAM_CAPTURE, in->rate, channels, &period);
	} else {
		ctl_set("HDMIIN Audio output mode", RX_OUT_SPDIF);
		ctl_set("Audio In Source", IN_SOURCE_FRHDMIRX);
		cap = open_pcm("EXTN", SND_PCM_STREAM_CAPTURE, in->rate, channels, &period);
	}
	if (!cap) {
		sleep(1);
		return;
	}
	buf = malloc(period * (size_t)channels * 4);
	if (!buf || va_ring_init(&ring, (size_t)in->rate * RING_S, (size_t)channels * 4) < 0) {
		free(buf);
		snd_pcm_close(cap);
		return;
	}
	va_detect_init(&det);
	t_pcm = now_s();
	if (!reopens)
		say("input: %d Hz, %d channels%s; delay %d ms", in->rate, in->channels, in->hbr ? ", high bit rate" : "", conf->delay_ms);

	while (!stop) {
		snd_pcm_sframes_t n = snd_pcm_readi(cap, buf, period), waiting, queued = 0;
		int restart = 0, k;

		if (n < 0) {
			say("capture: %s", snd_strerror((int)n));
			break;
		}
		k = va_detect_feed(&det, buf, (size_t)n * (size_t)channels, (long)in->rate * channels);
		if (k != kind) {
			say("%s -> %s", va_kind_name[kind], va_kind_name[k]);
			kind = k;
			if (kind == VA_PCM) {
				t_pcm = now_s();
			} else if (reopens) {
				say("a bitstream again, %.1f s after the capture was opened again (%d times)", now_s() - t_pcm, reopens);
				reopens = 0;
			}
			restart = started;	/* not playing yet: only the output to choose */
			if (va_route_of(kind, in->rate, in->channels, in->hbr).channels != channels)
				break;		/* (the route's channels follow the input alone today) */
		}
		va_ring_push(&ring, buf, (size_t)n);
		if (seen < (long)in->rate * 60)
			seen += (long)n;
		waiting = snd_pcm_avail(cap);
		if (waiting < 0) {
			say("capture: %s", snd_strerror((int)waiting));
			break;
		}

		if (!started && va_may_start(seen, (long)ring.fill + waiting, target, in->rate)) {
			/* more than the delay is waiting (the time it took to know
			 * the kind): the oldest of it is not played */
			if ((long)ring.fill + waiting > target) {
				size_t over = (size_t)((long)ring.fill + waiting - target);

				va_ring_drop(&ring, over < ring.fill ? over : ring.fill);
			}
			rt = va_route_of(kind, in->rate, in->channels, in->hbr);
			out = open_output(&rt, in->rate, &out_period);
			if (!out) {
				sleep(1);
				break;
			}
			trim_init(&trim, rt.tdm);
			started = 1;
			servo.integ = 0;
			aim_ms = -1;		/* from the first measurement */
			sum_frames = 0;
			n_sum = 0;
			t_servo = t_started = now_s();
			say("output: %s, %s, %d channels", rt.tdm ? "TDM" : "SPDIF", va_kind_name[kind], rt.channels);
		}
		if (started && !restart) {
			snd_pcm_sframes_t room = snd_pcm_avail_update(out);

			if (room < 0) {
				say("playback: %s", snd_strerror((int)room));
				restart = 1;
			}
			while (!restart && room > 0 && ring.fill) {
				const uint8_t *at;
				size_t have = va_ring_peek(&ring, &at);
				snd_pcm_sframes_t w = snd_pcm_writei(out, at, have < (size_t)room ? have : (size_t)room);

				if (w < 0) {
					say("playback: %s", snd_strerror((int)w));
					restart = 1;
					break;
				}
				va_ring_drop(&ring, (size_t)w);
				room -= w;
			}
			if (!restart && snd_pcm_delay(out, &queued) < 0)
				queued = 0;
			sum_frames += (double)(waiting + (snd_pcm_sframes_t)ring.fill + queued);
			n_sum++;
		}

		/* every 200 ms: the input and the config */
		frames_s += (int)n;
		if (++pass % 20 == 0) {
			read_input(&now);
			if (!same_input(&now, in)) {
				reopens = 0;
				break;
			}
			if (va_stuck(in->hbr, kind, now_s() - t_pcm, reopens)) {
				if (++reopens <= 5)	/* (a long pause: not a line every 30 s) */
					say("high bit rate audio with no bitstream in it: capture opened again (%d)", reopens);
				break;
			}
			if (read_conf(conf)) {
				long t = va_delay_frames(in->rate, conf->delay_ms);

				if (!conf->enabled)
					break;
				long diff_ms = (t - target) * 1000 / in->rate;

				/* small moves, and a frame's while playing, are taken up by the clock */
				if (labs(diff_ms) >= VA_RETARGET_MS) {
					if (started && va_retarget_restarts(diff_ms, conf->offset_ms != offset, now_s() - t_started))
						restart = 1;	/* (it may be set already) */
					say("delay %d ms%s", conf->delay_ms, started && !restart ? ", followed by the clock" : "");
				}
				target = t;
				offset = conf->offset_ms;
			}
		}
		/* every VA_SERVO_STEP_S: hold the delay */
		if (started && !restart && now_s() - t_servo >= VA_SERVO_STEP_S && n_sum) {
			double dt = now_s() - t_servo, wanted_ms = (double)target * 1000.0 / in->rate, err_ms;

			st.measured_ms = sum_frames / (double)n_sum * 1000.0 / in->rate;
			if (aim_ms < 0)
				aim_ms = fabs(st.measured_ms - wanted_ms) > VA_RESYNC_MS ? wanted_ms : st.measured_ms;
			else
				aim_ms = va_aim(aim_ms, wanted_ms, dt);
			err_ms = st.measured_ms - aim_ms;
			if (err_ms > VA_RESYNC_MS || err_ms < -VA_RESYNC_MS) {
				say("delay off by %.1f ms: starting the output again", err_ms);
				restart = 1;
			} else {
				st.ppm = trim_set(&trim, va_servo_step(&servo, err_ms, dt));
				if (verbose)
					say("delay %.2f ms (held %.2f, wanted %.2f), trim %.1f ppm", st.measured_ms, aim_ms, wanted_ms, st.ppm);
			}
			sum_frames = 0;
			n_sum = 0;
			t_servo = now_s();
		}
		if (restart) {
			restarts++;
			if (out) {
				trim_set(&trim, 0);
				snd_pcm_drop(out);
				snd_pcm_close(out);
				out = NULL;
			}
			va_ring_clear(&ring);
			started = 0;
			st.ppm = 0;
			st.measured_ms = 0;
		}
		if (pass % 100 == 0 || restart) {
			st.state = started ? "running" : "starting";
			st.kind = kind;
			st.tdm = rt.tdm;
			st.delay_ms = (int)(target * 1000 / in->rate);
			write_status(&st);
		}
	}
	if (out) {
		trim_set(&trim, 0);
		snd_pcm_drop(out);
		snd_pcm_close(out);
	}
	snd_pcm_close(cap);
	va_ring_free(&ring);
	free(buf);
}

int main(int argc, char **argv)
{
	struct conf conf = { 0 };
	struct sigaction sa = { .sa_handler = on_signal };
	int i, r;

	for (i = 1; i < argc; i++) {
		if (!strcmp(argv[i], "--config") && i + 1 < argc) conf_path = argv[++i];
		else if (!strcmp(argv[i], "--status") && i + 1 < argc) status_path = argv[++i];
		else if (!strcmp(argv[i], "--delay-ms") && i + 1 < argc) forced_delay = atoi(argv[++i]);
		else if (!strcmp(argv[i], "--verbose")) verbose = 1;
		else {
			fprintf(stderr, "usage: vpaudio [--config <file>] [--status <file>] [--delay-ms <n>] [--verbose]\n"
				"  --delay-ms: carry the audio with this delay, whatever the config says (tests)\n");
			return 2;
		}
	}
	sigaction(SIGINT, &sa, NULL);
	sigaction(SIGTERM, &sa, NULL);
	r = snd_ctl_open(&ctl, CARD, 0);
	if (r < 0) {
		say("sound card " CARD ": %s", snd_strerror(r));
		return 1;
	}
	if (pcm_device("EXTN") < 0) {
		say("the sound card has no HDMI input device (EXTN): this image's device tree is without it");
		return 1;
	}
	while (!stop) {
		struct status st = { .state = "off" };
		struct input in;

		read_conf(&conf);
		if (conf.enabled) {
			read_input(&in);
			st.in = in;
			st.state = "no_input";
			if (in.stable) {
				session(&in, &conf);
				continue;
			}
		}
		st.delay_ms = conf.delay_ms;
		write_status(&st);
		usleep(200000);
	}
	snd_ctl_close(ctl);
	return 0;
}
