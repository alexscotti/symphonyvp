/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Host checks of vpaudio's pure decisions (src/vpaudio/logic.h). Built and
 * run by tests/test_vpaudio_logic.py; one line per check, "ok <name>" or
 * "FAIL <name>: <why>". */
#include <math.h>
#include <stdio.h>
#include "logic.h"

static int fails;
#define CHECK(name, cond, ...) do { if (cond) printf("ok %s\n", name); \
	else { fails++; printf("FAIL %s: ", name); printf(__VA_ARGS__); printf("\n"); } } while (0)

/* a burst's preamble at s[at], the rest left as it is */
static void preamble(int32_t *s, size_t at, unsigned int pc)
{
	s[at] = (int32_t)(0xF872u << 16);
	s[at + 1] = 0x4E1F << 16;
	s[at + 2] = (int32_t)(pc << 16);
	s[at + 3] = 0x1000 << 16;
}

static void test_detect(void)
{
	enum { RATE = 48000, CH = 2, N = RATE * CH };	/* one second */
	static int32_t s[N];
	struct va_detect d;
	size_t i;
	int k;

	/* PCM: a ramp never looks like a preamble */
	for (i = 0; i < N; i++)
		s[i] = (int32_t)((i * 2654435761u) & 0xffffff00);
	va_detect_init(&d);
	k = va_detect_feed(&d, s, N, RATE * CH);
	CHECK("detect_pcm", k == VA_PCM && d.bursts == 0, "kind %d bursts %ld", k, d.bursts);

	/* AC-3: a burst every 1536 frames; known from the first one */
	memset(s, 0, sizeof(s));
	for (i = 0; i + 4 < N; i += 1536 * CH)
		preamble(s, i, 0x01);
	va_detect_init(&d);
	k = va_detect_feed(&d, s, 8, RATE * CH);
	CHECK("detect_ac3_first_burst", k == VA_AC3, "kind %d", k);
	k = va_detect_feed(&d, s + 8, N - 8, RATE * CH);
	CHECK("detect_ac3", k == VA_AC3 && d.bursts == N / (1536 * CH) + 1, "kind %d bursts %ld", k, d.bursts);

	/* a preamble split over two reads */
	va_detect_init(&d);
	va_detect_feed(&d, s, 1, RATE * CH);
	k = va_detect_feed(&d, s + 1, 7, RATE * CH);
	CHECK("detect_split_reads", k == VA_AC3, "kind %d", k);

	/* silence after it: PCM again after VA_QUIET_MS, not before */
	memset(s, 0, sizeof(s));
	k = va_detect_feed(&d, s, (size_t)RATE * CH * (VA_QUIET_MS - 50) / 1000, RATE * CH);
	CHECK("detect_holds_through_a_gap", k == VA_AC3, "kind %d", k);
	k = va_detect_feed(&d, s, (size_t)RATE * CH * 100 / 1000, RATE * CH);
	CHECK("detect_back_to_pcm", k == VA_PCM, "kind %d", k);

	/* the other types; a pause burst keeps the kind and the stream alive */
	{
		static const struct { unsigned int pc; int kind; } t[] = {
			{ 0x15, VA_EAC3 }, { 0x0b, VA_DTS }, { 0x0c, VA_DTS }, { 0x0d, VA_DTS },
			{ 0x11, VA_DTSHD }, { 0x16, VA_TRUEHD }, { 0x0411, VA_DTSHD } };
		int ok = 1;

		for (i = 0; i < sizeof(t) / sizeof(t[0]); i++) {
			memset(s, 0, 64 * sizeof(s[0]));
			preamble(s, 3, t[i].pc);
			va_detect_init(&d);
			if (va_detect_feed(&d, s, 64, RATE * CH) != t[i].kind)
				ok = 0;
		}
		CHECK("detect_types", ok, "a type was not recognised");
	}
	memset(s, 0, sizeof(s));
	preamble(s, 0, 0x16);
	for (i = 4800 * CH; i + 4 < N; i += 4800 * CH)
		preamble(s, i, 0x03);
	va_detect_init(&d);
	k = va_detect_feed(&d, s, N, RATE * CH);
	CHECK("detect_pause_keeps_kind", k == VA_TRUEHD, "kind %d", k);

	/* a Pc that is no type we pass is not a preamble */
	memset(s, 0, 64 * sizeof(s[0]));
	preamble(s, 3, 0x07);
	va_detect_init(&d);
	k = va_detect_feed(&d, s, 64, RATE * CH);
	CHECK("detect_unknown_type", k == VA_PCM && d.bursts == 0, "kind %d bursts %ld", k, d.bursts);
}

static void test_route(void)
{
	struct va_route r;

	r = va_route_of(VA_PCM, 48000, 2, 0);
	CHECK("route_stereo", !r.tdm && r.channels == 2 && r.codec == VA_CODEC_PCM, "tdm %d ch %d codec %d", r.tdm, r.channels, r.codec);
	r = va_route_of(VA_PCM, 96000, 2, 0);
	CHECK("route_stereo_high_rate", !r.tdm && r.codec == VA_CODEC_HIGH_SR_PCM, "tdm %d codec %d", r.tdm, r.codec);
	r = va_route_of(VA_AC3, 48000, 2, 0);
	CHECK("route_ac3", !r.tdm && r.channels == 2 && r.codec == VA_CODEC_AC3, "tdm %d codec %d", r.tdm, r.codec);
	r = va_route_of(VA_DTS, 48000, 2, 0);
	CHECK("route_dts", !r.tdm && r.codec == VA_CODEC_DTS, "tdm %d codec %d", r.tdm, r.codec);
	r = va_route_of(VA_EAC3, 192000, 2, 0);
	CHECK("route_eac3", !r.tdm && r.codec == VA_CODEC_EAC3, "tdm %d codec %d", r.tdm, r.codec);
	r = va_route_of(VA_PCM, 48000, 6, 0);
	CHECK("route_multichannel", r.tdm && r.channels == 8 && r.codec == VA_CODEC_MULTI_PCM, "tdm %d ch %d codec %d", r.tdm, r.channels, r.codec);
	r = va_route_of(VA_TRUEHD, 192000, 8, 1);
	CHECK("route_truehd", r.tdm && r.channels == 8 && r.codec == VA_CODEC_TRUEHD, "tdm %d codec %d", r.tdm, r.codec);
	r = va_route_of(VA_DTSHD, 192000, 8, 1);
	CHECK("route_dtshd_ma", r.tdm && r.codec == VA_CODEC_DTSHD_MA, "tdm %d codec %d", r.tdm, r.codec);
	/* high bit rate packets before the first burst is seen: eight channels already */
	r = va_route_of(VA_PCM, 192000, 2, 1);
	CHECK("route_hbr_unknown_yet", r.tdm && r.channels == 8, "tdm %d ch %d", r.tdm, r.channels);
	CHECK("channels_hbr_no_count", va_input_channels(0, 1) == 8, "%d", va_input_channels(0, 1));
	CHECK("channels_counted", va_input_channels(2, 0) == 2 && va_input_channels(8, 1) == 8, "");
	CHECK("channels_bitstream_no_count", va_input_channels(0, 0) == 2, "%d", va_input_channels(0, 0));
}

static void test_stuck(void)
{
	CHECK("stuck_hbr_without_a_burst", !va_stuck(1, VA_PCM, 1.9, 0) && va_stuck(1, VA_PCM, 2.0, 0), "");
	CHECK("stuck_waits_longer_each_time", !va_stuck(1, VA_PCM, 3.9, 1) && va_stuck(1, VA_PCM, 4.0, 1) &&
	      va_stuck_wait_s(4) == VA_STUCK_MOST_S && va_stuck_wait_s(100000) == VA_STUCK_MOST_S, "%f", va_stuck_wait_s(4));
	CHECK("stuck_never_with_a_bitstream", !va_stuck(1, VA_TRUEHD, 1000, 0) && !va_stuck(1, VA_DTSHD, 1000, 0), "");
	CHECK("stuck_never_plain_pcm", !va_stuck(0, VA_PCM, 1000, 0), "");
}

static void test_ring(void)
{
	struct va_ring r;
	uint8_t in[64], out[64];
	const uint8_t *at;
	size_t i, n, got = 0;
	int ok = 1;

	CHECK("may_start", !va_may_start(0, 2000, 960, 48000) && !va_may_start(2399, 2399, 960, 48000) &&
	      va_may_start(2400, 2400, 960, 48000) && !va_may_start(48000, 900, 960, 48000) &&
	      !va_may_start(2400, 2400, 6000, 48000) && va_may_start(6000, 6000, 6000, 48000), "");
	CHECK("delay_frames", va_delay_frames(48000, 125) == 6000 && va_delay_frames(48000, 0) == 48 * VA_DELAY_MIN_MS &&
	      va_delay_frames(44100, 99999) == 44100 * VA_DELAY_MAX_MS / 1000, "%ld", va_delay_frames(48000, 125));

	va_ring_init(&r, 10, 4);	/* 10 frames of 4 bytes */
	for (i = 0; i < sizeof(in); i++)
		in[i] = (uint8_t)i;
	n = va_ring_push(&r, in, 7);
	CHECK("ring_push", n == 7 && r.fill == 7, "n %zu fill %zu", n, r.fill);
	n = va_ring_peek(&r, &at);
	CHECK("ring_peek", n == 7 && !memcmp(at, in, 28), "n %zu", n);
	va_ring_drop(&r, 5);
	n = va_ring_push(&r, in + 28, 8);	/* wraps; 2 + 8 = 10: full */
	CHECK("ring_wrap_push", n == 8 && r.fill == 10, "n %zu fill %zu", n, r.fill);
	n = va_ring_push(&r, in, 3);
	CHECK("ring_full", n == 0, "n %zu", n);
	while (r.fill) {	/* everything comes out in order, in two pieces */
		n = va_ring_peek(&r, &at);
		memcpy(out + got * 4, at, n * 4);
		got += n;
		va_ring_drop(&r, n);
	}
	for (i = 0; i < 40; i++)
		if (out[i] != (uint8_t)(i + 20))
			ok = 0;
	CHECK("ring_order", got == 10 && ok, "got %zu", got);
	va_ring_push(&r, in, 4);
	va_ring_clear(&r);
	CHECK("ring_clear", r.fill == 0, "fill %zu", r.fill);
	va_ring_free(&r);
}

/* The delay under a clock drift, with the trim applied in steps of step_ppm
 * (the clock's own resolution). Returns the largest error after settle_s. */
static double servo_run(double drift_ppm, double start_err_ms, double step_ppm, int seconds, int settle_s, double *peak_trim)
{
	struct va_servo s = { 0 };
	double err = start_err_ms, worst = 0, trim = 0;
	int t;

	*peak_trim = 0;
	for (t = 0; t < seconds; t++) {
		double u = va_servo_step(&s, err, 1.0);

		trim = step_ppm > 0 ? step_ppm * round(u / step_ppm) : u;
		if (fabs(trim) > *peak_trim)
			*peak_trim = fabs(trim);
		err += (drift_ppm - trim) * 0.001;
		if (t >= settle_s && fabs(err) > worst)
			worst = fabs(err);
	}
	return worst;
}

static void test_servo(void)
{
	double worst, peak;

	worst = servo_run(100, 0, 0, 3600, 900, &peak);
	CHECK("servo_holds_drift", worst < 0.5 && peak < 150, "worst %.3f ms peak %.0f ppm", worst, peak);
	worst = servo_run(100, 0, 0, 3600, 0, &peak);
	CHECK("servo_drift_never_far", worst < 10, "worst %.3f ms", worst);
	worst = servo_run(-100, 0, 0, 3600, 900, &peak);
	CHECK("servo_holds_negative_drift", worst < 0.5, "worst %.3f ms", worst);
	worst = servo_run(30, 10, 0, 3600, 900, &peak);
	CHECK("servo_takes_up_an_offset", worst < 0.2 && peak <= VA_SERVO_MAX_PPM, "worst %.3f ms peak %.0f ppm", worst, peak);
	worst = servo_run(60, 0, 9, 3600, 900, &peak);
	CHECK("servo_coarse_clock", worst < 1.5, "worst %.3f ms", worst);
	/* the picture's delay a frame longer or shorter at 24 Hz, mid-film: taken
	 * up, and the clock never moved by more than it always is */
	for (int dir = -1; dir <= 1; dir += 2) {
		struct va_servo s = { 0 };
		double delay = 1084, aim = 1084, wanted = 1084 + dir * 42, trim = 0, step = 0, off = 0, end = 0, u;
		int t;

		peak = 0;
		for (t = 0; t < 3600; t += 2) {
			aim = va_aim(aim, wanted, 2);
			u = va_servo_step(&s, delay - aim, 2);
			step = fmax(step, fabs(u - trim));
			trim = u;
			peak = fmax(peak, fabs(trim));
			delay += (7 - trim) * 0.001 * 2;
			off = fmax(off, fabs(delay - aim));
			if (t > 1200)
				end = fmax(end, fabs(delay - wanted));
		}
		CHECK(dir > 0 ? "frame_longer_no_jump" : "frame_shorter_no_jump", step < 5 && peak < 160,
		      "step %.1f ppm peak %.0f ppm", step, peak);
		CHECK(dir > 0 ? "frame_longer_taken_up" : "frame_shorter_taken_up", end < 2 && off < VA_RESYNC_MS,
		      "end %.2f ms off %.1f ms", end, off);
	}
	CHECK("retarget_frame_playing", !va_retarget_restarts(42, 0, 2000) && !va_retarget_restarts(-42, 0, 30), "restarts");
	CHECK("retarget_new_start", va_retarget_restarts(-50, 0, 2), "does not restart");
	CHECK("retarget_offset", va_retarget_restarts(20, 1, 2000) && !va_retarget_restarts(5, 1, 2000), "offset");
	CHECK("retarget_far", va_retarget_restarts(-1000, 0, 2000), "does not restart");
	/* never past the limit, whatever the error */
	{
		struct va_servo s = { 0 };
		double u = 0;
		int t;

		for (t = 0; t < 100000; t++)
			u = va_servo_step(&s, 39, 1.0);
		CHECK("servo_limit", u == VA_SERVO_MAX_PPM, "%.0f", u);
		for (t = 0; t < 100000; t++)
			u = va_servo_step(&s, -39, 1.0);
		CHECK("servo_limit_negative", u == -VA_SERVO_MAX_PPM, "%.0f", u);
	}
}

int main(void)
{
	test_detect();
	test_route();
	test_stuck();
	test_ring();
	test_servo();
	return fails != 0;
}
