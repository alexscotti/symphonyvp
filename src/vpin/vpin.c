// SPDX-License-Identifier: GPL-2.0-or-later
/*
 * vpin - the SymphonyVP capture starter: HDMI input -> vdin0 -> video layer.
 *
 * Opens the Cube's HDMI input through the capture driver's ioctls (the same
 * interface Fire OS's TV service uses), which raises hot-plug so the source
 * sees an input. Then follows the signal: when it is stable, start capture
 * with the detected format; when it changes or goes away, stop, and start
 * again on the new one. On SIGTERM/SIGINT: stop and close.
 *
 * Never uses vdin0's debug file: a second `tvstart` there panics the kernel
 * (add_timer in vdin_open_fe, measured 2026-12-03).
 *
 * Before opening, it routes capture to the video layer (vfm "tvpath":
 * vdin0 -> amvideo) and blanks the graphics layer; the unit keeps Kodi off.
 *
 * Output mode matching (--match-output, on by default): when capture starts,
 * the HDMI output is set to the input's frame rate (23.976/29.97/59.94 through
 * the transmitter's fractional-rate switch) at the input's resolution, or the
 * largest the display lists at that rate; if the display has nothing at that
 * rate, the same resolution at 60 (50 for 25/50 Hz input). The display's own
 * list is /sys/class/amhdmitx/amhdmitx0/disp_cap; nothing is changed when the
 * output already matches.
 *
 * Relock (--relock-s, 15 by default; 0 off): when a source drives the link
 * (the receiver's TMDS clock) but the receiver does not lock that long
 * without capture running, the input is re-announced
 * (HDMI_IOC_EDID_UPDATE_WITH_PORT: a hot-plug pulse with the EDID it already
 * has), so the source handshakes again. Measured once after a Dolby Vision
 * title stopped: the receiver cycled unstable until a re-announce. At most
 * every --relock-s, every 60 s after 3 tries in a row. A source in standby (no
 * clock) is left alone, whatever the status says (logic.h relock_step).
 *
 * Placement (/run/symphonyvp/geometry, written by vpapi; one line
 * "crop T L B R window X Y W H stretch S"): the input picture less the crop
 * (fractions of its height and width: top left bottom right) is shown in the
 * window (fractions of the output: the top-left corner's x y, width height;
 * it may reach past the screen) with the video layer's screen_mode S (1: a
 * linear stretch to the window, 4: non-linear, the middle kept and the
 * sides stretched). A window part past the screen becomes more crop, so the
 * video layer is never asked to show what is not on the screen: its HDR
 * histogram counts only what is shown, in the shown part's coordinates, and
 * tonemap.ko is told the crop (its `crop` parameter) to place the bars it
 * finds in the frame. Applied when the file changes and after every capture
 * start (the input or output may have a new size). No file: the whole
 * picture on the whole screen. The line may end with "panel P": the window
 * is then in fractions of a display panel of aspect ratio P (the Panel
 * setting), mapped onto the output as the display shows it (centred at the
 * panel's height: a 16:9 output is a 17:9 panel's middle 3840 columns), and
 * "shift3d D": with frame packing out, the vertical shift in shares of an
 * eye's height. With the Panel file (/run/symphonyvp/panel) saying "17:9", a
 * 2D output is the display's 4096 x 2160 mode (smpte<rate>hz) when it
 * lists one, whatever the input's own size (the video layer enlarges it).
 *
 * 3D (frame packing input: 1080p24/30, 720p, 576p, 480p; the stereo setting
 * in /run/symphonyvp/stereo, "auto" or "2d", from vpapi): "auto" sends frame
 * packing on (the HDMI output's 3D switch, before the mode is set, at the
 * eye's resolution and the input's rate) when the display lists that mode
 * with FramePacking (disp_cap_3d), and shows the input line for line; of the
 * placement only the vertical shift applies (the window's centre offset, in
 * eye lines, shift3d when given): the whole packed frame moves, so both
 * eyes move alike. The
 * lines that cross from one eye into the other are the top or bottom black
 * bars and the 45-line gap, as long as the shift is no larger than the bar
 * plus the gap, which holds for a letterboxed film's shift. Otherwise, and
 * with "2d", the left eye alone (the top of the frame) is shown, placed as
 * usual.
 *
 * --output-mode NAME[/1.001] sets one fixed output mode instead (e.g.
 * 1080p60hz, or 1080p60hz/1.001 for 59.94), once at start.
 *
 *   vpin [--port N] [--dev /dev/vdin0] [--poll-ms N] [--match-output 0|1]
 *        [--output-mode NAME[/1.001]] [--relock-s N]
 */
#define _GNU_SOURCE
#include <ctype.h>
#include <errno.h>
#include <stdint.h>
#include <fcntl.h>
#include <signal.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <math.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>
#include <poll.h>

#include "amlogic/tvin.h"
#include "logic.h"
#include <drm.h>
#include <drm_mode.h>

static volatile sig_atomic_t stop_requested;
static void on_signal(int sig) { (void)sig; stop_requested = 1; }

static void logf_(const char *fmt, ...)
{
	va_list ap;
	va_start(ap, fmt);
	vfprintf(stdout, fmt, ap);
	va_end(ap);
	fputc('\n', stdout);
	fflush(stdout);
}

static int write_file(const char *path, const char *text)
{
	int fd = open(path, O_WRONLY);
	if (fd < 0) {
		logf_("vpin: cannot open %s: %s", path, strerror(errno));
		return -1;
	}
	ssize_t n = write(fd, text, strlen(text));
	int e = errno;
	close(fd);
	if (n < 0) {
		logf_("vpin: writing '%s' to %s: %s", text, path, strerror(e));
		return -1;
	}
	return 0;
}

static int read_file(const char *path, char *buf, size_t len)
{
	FILE *f = fopen(path, "r");
	if (!f)
		return -1;
	size_t n = fread(buf, 1, len - 1, f);
	buf[n] = 0;
	fclose(f);
	return 0;
}

/* Has the file changed since the last look (logic.h, fstamp_step)? */
static int file_changed(const char *path, struct fstamp *last)
{
	struct stat st;

	if (stat(path, &st) != 0)
		return fstamp_step(last, 0, 0, 0, 0, 0);
	return fstamp_step(last, 1, st.st_mtim.tv_sec, st.st_mtim.tv_nsec, st.st_size, st.st_ino);
}

/* The vfm route capture -> video layer: through tonemap.ko's look-ahead hold
 * ("vptm") when it is loaded, else straight. Set before capture starts.
 *
 * The video layer is told its frames are the HDMI input's (hdmi_in_onvideo,
 * the kernel's own switch for it): it then shows the next frame at every
 * refresh. Without it the layer holds each frame's time stamp against its
 * own clock, which counts 0.1 % faster than vdin stamps frames; every 3000 s
 * the two are 3 s apart (tsync's av_threshold_min), the layer takes it for a
 * break in the stream, shows a frame twice and 31 s later leaves one out:
 * the picture a frame late for those 31 s, and two moves of the sound's
 * delay (seen 2026-12-22/23 in every film, 50 minutes apart; brought about
 * at will by lowering the threshold, and not with the switch on). */
#define HOLD_LOOKAHEAD "/sys/module/tonemap/parameters/lookahead"
#define HOLD_EARLY "/sys/module/tonemap/parameters/early"
#define LOCK_STATE "/sys/module/tonemap/parameters/lock_state"
#define VDIN_ATTR "/sys/class/vdin/vdin0/attr"
/* vdin leaves its game mode 1 (a frame handed over as its capture starts)
 * for 2 (before it starts) once the kernel's own clock lock has held this
 * many frames. That lock is not the one in use here; never. */
#define GAME_SWITCH_FRAMES "/sys/module/aml_media/parameters/game_mode_phlock_switch_frames"
#define HDMI_IN_ONVIDEO "/sys/module/aml_media/parameters/hdmi_in_onvideo"
/* vdin's game mode: 1, where the rates suit (its own rule); 0, off. It
 * keeps the choice over capture starts. */
static void game_mode(int fd, unsigned int on)
{
	if (ioctl(fd, TVIN_IOC_GAME_MODE, &on) < 0)
		logf_("vpin: TVIN_IOC_GAME_MODE %u: %s", on, strerror(errno));
}

/* Before a capture start or stop: frames are not handed out early, and
 * vdin's forced game mode (it would hold from the first frame of the next
 * capture, before the clock is known to be held) is off. */
static void early_off(struct early *e)
{
	switch (early_stop(e)) {
	case 2:
		write_file(HOLD_EARLY, "0");
		write_file(VDIN_ATTR, "game_mode 0");
		break;
	case 1:
		write_file(HOLD_EARLY, "0");
		break;
	}
}

static void route_to_video(void)
{
	static char map[8192];
	int hold = access("/sys/module/tonemap/parameters/lookahead", F_OK) == 0;
	const char *want = hold ? "add tvpath vdin0 vptm amvideo" : "add tvpath vdin0 amvideo";

	write_file(HDMI_IN_ONVIDEO, "1");
	if (read_file("/sys/class/vfm/map", map, sizeof(map)) == 0) {
		char *p = strstr(map, "tvpath {");
		if (p) {
			int has_hold = strstr(p, "vptm") && strstr(p, "vptm") < strchr(p, '}');
			if (has_hold == hold)
				return;
			write_file("/sys/class/vfm/map", "rm tvpath");
		}
	}
	write_file("/sys/class/vfm/map", want);
	logf_("vpin: vfm %s", want + 4);
}

#define DV_META_PAYLOAD "/sys/module/tonemap/parameters/dv_meta_payload"
/* the kernel's HDR block told the picture is I P T, and with which matrices
 * (kernel patch 0015); vp_oe_seq bumped has the block programmed again (0004) */
#define VP_IPT "/sys/module/aml_media/parameters/vp_ipt"
#define VP_IPT_IN "/sys/module/aml_media/parameters/vp_ipt_in"
#define VP_IPT_GMUT "/sys/module/aml_media/parameters/vp_ipt_gmut"
#define VP_IPT_PRE "/sys/module/aml_media/parameters/vp_ipt_pre"	/* patch 0030 */
#define VP_OE_SEQ "/sys/module/aml_media/parameters/vp_oe_seq"

/* The HDR block's matrices for a standard Dolby Vision picture (on), or its
 * own again. The matrices measured from a UHD Blu-ray until a picture's own
 * are read (ipt_from_picture). */
static int ipt_in[9] = { 1024, 100, 210, 1024, -117, 136, 1024, 33, -693 };
static int ipt_gmut[9] = { 6632, -4762, 178, -1473, 3846, -325, -6, -146, 2200 };
static int ipt_pre[3] = { 0, -512, -512 };	/* the samples' offsets: I P T's (a Y Cb Cr picture: -64 -512 -512) */
static int ipt_on = -1;		/* what the kernel was last told (-1: nothing yet; 2: passed on, Source Direct) */

static void ipt_apply(int on)
{
	char text[160], seq[32] = "";

	if (access(VP_IPT, W_OK) != 0)
		return;			/* a kernel without patch 0015 */
	if (on) {
		snprintf(text, sizeof(text), "%d,%d,%d,%d,%d,%d,%d,%d,%d", ipt_in[0], ipt_in[1], ipt_in[2],
			 ipt_in[3], ipt_in[4], ipt_in[5], ipt_in[6], ipt_in[7], ipt_in[8]);
		write_file(VP_IPT_IN, text);
		snprintf(text, sizeof(text), "%d,%d,%d,%d,%d,%d,%d,%d,%d", ipt_gmut[0], ipt_gmut[1], ipt_gmut[2],
			 ipt_gmut[3], ipt_gmut[4], ipt_gmut[5], ipt_gmut[6], ipt_gmut[7], ipt_gmut[8]);
		write_file(VP_IPT_GMUT, text);
		if (access(VP_IPT_PRE, W_OK) == 0) {	/* a kernel with patch 0030 */
			snprintf(text, sizeof(text), "%d,%d,%d", ipt_pre[0], ipt_pre[1], ipt_pre[2]);
			write_file(VP_IPT_PRE, text);
		}
	}
	write_file(VP_IPT, on == 2 ? "2" : on ? "1" : "0");
	if (read_file(VP_OE_SEQ, seq, sizeof(seq)) == 0) {
		snprintf(text, sizeof(text), "%u", (unsigned)strtoul(seq, NULL, 10) + 1);
		write_file(VP_OE_SEQ, text);
	}
	ipt_on = on;
}

/* The picture's own matrices, from the metadata tonemap.ko read: applied when
 * they are not the ones in use. */
static void ipt_from_picture(void)
{
	static char hex[2 * 1024 + 2];
	unsigned char pay[64];
	int in[9], gmut[9], pre[3], n = 0;

	if (read_file(DV_META_PAYLOAD, hex, sizeof(hex)) != 0)
		return;
	while (n < (int)sizeof(pay) && isxdigit((unsigned char)hex[2 * n]) && isxdigit((unsigned char)hex[2 * n + 1])) {
		char b[3] = { hex[2 * n], hex[2 * n + 1], 0 };
		pay[n++] = (unsigned char)strtoul(b, NULL, 16);
	}
	if (dv_matrices(pay, n, in, gmut, pre) != 0)
		return;
	if (!memcmp(in, ipt_in, sizeof(in)) && !memcmp(gmut, ipt_gmut, sizeof(gmut)) &&
	    !memcmp(pre, ipt_pre, sizeof(pre)))
		return;
	memcpy(ipt_in, in, sizeof(in));
	memcpy(ipt_gmut, gmut, sizeof(gmut));
	memcpy(ipt_pre, pre, sizeof(pre));
	/* (a picture sent as Y Cb Cr has offsets -64 -512 -512, and a second matrix that is one) */
	logf_("vpin: Dolby Vision: the picture's own matrices: I P T -> L M S %d %d %d / %d %d %d / %d %d %d (1024), "
	      "L M S -> RGB %d %d %d / %d %d %d / %d %d %d (2048), offsets %d %d %d (1024)",
	      in[0], in[1], in[2], in[3], in[4], in[5], in[6], in[7], in[8],
	      gmut[0], gmut[1], gmut[2], gmut[3], gmut[4], gmut[5], gmut[6], gmut[7], gmut[8],
	      pre[0], pre[1], pre[2]);
	if (ipt_on == 1)	/* a picture passed on (2) is not read through them */
		ipt_apply(1);
}

/* The same for a standard Dolby Vision input, whose frames vdin offers under
 * another name ("dv_vdin", the kernel's path "dvhdmiin"): through the hold as
 * well, so tonemap.ko sees them (their metadata: dvmeta.c). */
static void route_dv_to_video(void)
{
	static char map[8192];
	int hold = access("/sys/module/tonemap/parameters/dv_meta", F_OK) == 0;
	const char *want = hold ? "add dvhdmiin dv_vdin vptm amvideo" : "add dvhdmiin dv_vdin amvideo";

	if (read_file("/sys/class/vfm/map", map, sizeof(map)) == 0) {
		char *p = strstr(map, "dvhdmiin {");
		if (p) {
			int has_hold = strstr(p, "vptm") && strstr(p, "vptm") < strchr(p, '}');
			if (has_hold == hold)
				return;
			write_file("/sys/class/vfm/map", "rm dvhdmiin");
		}
	}
	write_file("/sys/class/vfm/map", want);
	logf_("vpin: vfm %s", want + 4);
}

/* ---- output mode matching ---- */
#define DISP_CAP "/sys/class/amhdmitx/amhdmitx0/disp_cap"
#define DISP_MODE "/sys/class/display/mode"         /* read only: see drm_set_mode */
#define FRAC_POLICY "/sys/class/amhdmitx/amhdmitx0/frac_rate_policy"
#define RX_INFO "/sys/class/hdmirx/hdmirx0/info"
#define RX_HDR_STATUS "/sys/class/hdmirx/hdmirx0/hdmi_hdr_status"
/* tonemap.ko's reader of a standard Dolby Vision input's metadata (dvmeta.c):
 * on for such a capture; its counts "ok N bad M ..." */
#define DV_META "/sys/module/tonemap/parameters/dv_meta"
#define DV_META_STATE "/sys/module/tonemap/parameters/dv_meta_state"
#define DV_DBG_MASK "/sys/module/aml_media/parameters/dv_dbg_mask"	/* vdin: bit 7 marks DV frames' CRC held (logic.h, dv_crc_mask) */
#define INPUT_PRESENT "/run/symphonyvp/input_present"	/* to vpapi: "1" a picture on the input, "0" none (logic.h, present_step) */
#define DV_PICTURE "/run/symphonyvp/dv_picture"	/* to vpapi: "ok", "damaged" or "no_metadata" (logic.h, dv_word) */
#define GEOMETRY "/run/symphonyvp/geometry"
#define VIDEO_AXIS "/sys/class/video/axis"
#define VIDEO_RES "/sys/class/video/device_resolution"    /* the output: WxH */
#define VIDEO_CROP "/sys/class/video/crop"                 /* top left bottom right */
#define SCREEN_MODE "/sys/class/video/screen_mode"
#define TONEMAP_CROP "/sys/module/tonemap/parameters/crop"
#define TONEMAP_WINDOW "/sys/module/tonemap/parameters/layer_window"	/* x0 y0 x1 y1 mode: for its GPU scaler */
#define TONEMAP_EYE "/sys/module/tonemap/parameters/in_eye"	/* a frame packed input's eye height (0: not one) */
#define TONEMAP_PLACE "/sys/module/tonemap/parameters/aspect_place"
#define PLACEMENTS "/run/symphonyvp/placements"
#define STEREO "/run/symphonyvp/stereo"
#define INPUT_KIND "/run/symphonyvp/input_kind"	/* to vpapi: "2d" or "3d", and the colours the source names (logic.h, input_colour) */
/* The display's panel (from vpapi's Panel setting): "17:9" sends a 2D 2160p
 * picture as 4096 x 2160 (the kernel's smpte modes) where the display lists
 * it; "16:9" (or no file), 3840 x 2160. Read at each mode set; a change sets
 * the mode again. */
#define PANEL "/run/symphonyvp/panel"
/* vpapi's Scaler setting: "gpu": frames are stored whole and not compressed
 * (10-bit 4:2:2), as tonemap.ko's GPU scaler needs them; anything else, or no
 * file: as the device tree has it (2160p compressed with a small copy beside
 * it, and 4:2:2 through the 12-bit tunnel). Read at each capture start; a
 * change starts the capture again. */
#define SCALER "/run/symphonyvp/scaler"
#define STORED "/run/symphonyvp/vdin_stored"	/* what the last capture start told vdin: "gpu" or "hardware" */
/* The output's colour depth (from vpapi): "8", "10" or "12", else the
 * driver's own choice. Read at each mode set; a change sets the mode again. */
#define OUT_DEPTH "/run/symphonyvp/output_depth"
/* The output's colour format (from vpapi): "422" sends YCbCr 4:2:2 (12 bits
 * on the link) in every 2D mode; anything else, the rule the depth gives. */
#define OUT_FORMAT "/run/symphonyvp/output_format"
/* The Source Direct setting (from vpapi): the formats sent on as they came
 * in, of "dv", "hdr10plus" and "hdr10" ("none": none of them). Here the last
 * two decide only how such an input is stored (logic.h, store_whole). With "dv" a
 * standard Dolby Vision input goes out as one
 * (the kernel's vp_ipt 2, patch 0029; tonemap.ko's pass_dv packs it and
 * tells the display), over the 8-bit 4:4:4 link that format is carried in
 * whatever Colour Depth asks. Read at each capture start; a change starts
 * the capture again. */
#define SOURCE_DIRECT "/run/symphonyvp/source_direct"
#define PASS_DV "/sys/module/tonemap/parameters/pass_dv"
#define VP_PKT_AGAIN "/sys/module/aml_media/parameters/vp_pkt_again"	/* a kernel with patch 0029 */
#define PASSING "/run/symphonyvp/passing"	/* to vpapi: "dolby_vision" while such a picture is passed on, else "none" */
/* Processing on Bypass (from vpapi): "on": the output is the input's own size,
 * rate and colour format (logic.h, tx_attr_input, out_wide), "off" (or no
 * file): as the settings say. A change starts the capture again. */
#define BYPASS "/run/symphonyvp/bypass"
static int bypass;		/* as read at this capture's start */
static int in_space = -1, in_depth;	/* the input's colour space and bits a colour, as the receiver counts them */
static int bypass_set;		/* the output was last set for this (logic.h, bypass_key) */
#define PASS_LL "/sys/module/tonemap/parameters/pass_ll"	/* a low latency Dolby Vision input's packet sent on */
#define PASS_CS "/sys/module/tonemap/parameters/pass_cs"	/* what the display is told the samples are (logic.h, told_cs) */
#define RGB_RAW "/sys/module/aml_media/parameters/vp_rgb_raw"	/* an RGB input stored as it goes out (kernel patch 0034) */
#define PASS_CAN "/sys/module/tonemap/parameters/pass_can"	/* bit 0: the AVI InfoFrame (kernel patch 0032), bit 1: 0033 */
static int out_cs = -1;		/* the colour format the transmitter was last asked for (logic.h, attr_cs) */
static int cap_ll;		/* this capture's low latency Dolby Vision picture goes out with its packet */
static int cap_pass;		/* this capture's standard Dolby Vision picture is passed on */
/* A YCbCr 4:2:2 input's 12 bits (HDMI carries 4:2:2 at 12 whatever the
 * source's depth): "1" has vdin, which stores 10 bits at most, carry it as
 * the receiver's 8-bit 4:4:4 tunnel, which a core in front of the video
 * layer unpacks (kernel patch 0013). The kernel reads it when capture
 * starts. Set for every progressive 2D 4:2:2 input; not for frame packing
 * (stored 8-bit, and shown by the kernel's own 3D path), an interlaced
 * input (the deinterlacer would work on the packed bytes) or a 4096 wide
 * one (its small copy cannot keep Cb and Cr apart: tunnel_422, logic.h). */
#define TUNNEL_422 "/sys/module/aml_media/parameters/vp_422_tunnel"
#define FP422_FLAG "/run/symphonyvp/fp422"		/* to vpapi: withdraw 4:2:2 from the EDID (logic.h) */
/* To vpapi: the buffers vdin0 got for the input being captured. The
 * look-ahead holds its frames in them, and they are fewer for a bigger
 * buffer out of the same pool: a 2160p input through the 12-bit tunnel is 3
 * bytes a pixel, 2.5 otherwise. vpapi holds no more frames than they carry. */
#define VDIN_BUFFERS "/run/symphonyvp/vdin_buffers"
#define OE_SEQ "/sys/module/aml_media/parameters/vp_oe_seq"
#define DISP_CAP_3D "/sys/class/amhdmitx/amhdmitx0/disp_cap_3d"
#define TX_CONFIG "/sys/class/amhdmitx/amhdmitx0/config"
#define TX_PHY "/sys/class/amhdmitx/amhdmitx0/phy"

/* The input frame (Hactive x Vactive), the picture in it (one eye of a frame
 * packed input) and the 3D state, set at each capture start. */
static int src_w, src_h, pic_h;
static int out_h, out_rate;	/* what the output was last matched to (match_output) */
static int fp_eye, fp_gap;	/* frame packing out: an eye's lines and the gap (0: not packed) */
static int out_3d = -1;	/* the output is frame packed now (-1: not yet set by us: the driver may
			 * still hold a switch from before a restart) */
static double left_3d_at, phy_again_at;	/* leaving 3D: when, and the phy's second set-up */
static double now_s(void);

/* A field "Name: value" of the receiver's info file, as an int (-1 if absent). */
static int rx_field(const char *text, const char *name)
{
	const char *p = strstr(text, name);
	if (!p)
		return -1;
	p += strlen(name);
	while (*p == ':' || *p == ' ')
		p++;
	return atoi(p);
}

/* Is the mode `want` (e.g. "2160p24hz", "smpte24hz"; no 4:2:0-only
 * suffix) in the display's list? */
static int display_has_name(const char *caps, const char *want)
{
	for (const char *line = caps; *line; ) {
		const char *end = strchr(line, '\n');
		size_t n = end ? (size_t)(end - line) : strlen(line);
		char buf[64];
		if (n >= sizeof(buf))
			n = sizeof(buf) - 1;
		memcpy(buf, line, n);
		buf[n] = 0;
		char *star = strchr(buf, '*');        /* the preferred mode is marked */
		if (star)
			*star = 0;
		if (!strcmp(buf, want))
			return 1;
		if (!end)
			break;
		line = end + 1;
	}
	return 0;
}

/* Is "<h>p<rate>hz" (progressive) in the display's list? */
static int display_has(const char *caps, int h, int rate)
{
	char want[32];
	snprintf(want, sizeof(want), "%dp%dhz", h, rate);
	return display_has_name(caps, want);
}

static int drm_fd = -1;
static uint32_t drm_fb_id, drm_fb_w, drm_fb_h, drm_fb_pitch;
/* The graphics layer shows nothing when it is wider than 3840 (seen on the
 * Cube with a 4096x2160 output: the menu, the messages and the test patterns
 * were all missing; the vendor driver's blender is 3840 wide at most,
 * max_osdblend_width). The framebuffer is still made as wide as the mode,
 * which the mode set asks of it, but only its first OSD_MAX_W columns are
 * drawn on and shown, centred on the output (osd_window): drm_fb_w is that
 * width, drm_fb_alloc_w the buffer's own. vposd is told drm_fb_w and places
 * things as on any 16:9 layer of a wider panel. */
#define OSD_MAX_W 3840
static uint32_t drm_fb_alloc_w;
static void osd_window(uint32_t crtc_id, uint32_t hd, uint32_t vd);
static uint32_t drm_fb_handle;		/* its buffer: destroyed with it (it is codec CMA,
					 * the pool the capture buffers come from) */
static uint8_t *drm_fb_map;		/* the graphics layer's pixels (ARGB8888) */
static size_t drm_fb_size;
static void osd_apply(int force);
static int osd_px, osd_py, osd_pw, osd_ph;	/* the menu drawn last */
static int osd_my, osd_mh;			/* the shift mask drawn last */
static unsigned osd_size_h;			/* the layer's height vposd was told last */
/* The framebuffer the output shows while a new one waits for its mode set:
 * removed once that mode is set, the one in use again when it is not
 * (fb_settle). Removed first, a mode set that then failed left the graphics
 * layer with no buffer at all, and the menu drawn where nothing shows. */
static struct {
	int held;
	uint32_t id, w, alloc_w, h, pitch, handle;
	uint8_t *map;
	size_t size;
	int px, py, pw, ph, my, mh;
	unsigned size_h;
} fb_old;

/* A fully transparent ARGB framebuffer of w x h, kept for the life of the
 * process: DRM removes a file's framebuffers when it is closed, which would
 * turn the output off, so the DRM file stays open. */
#define OSD_FILE "/run/symphonyvp/osd"		/* from vposd: the menu image */
#define PASS_OSD "/sys/module/tonemap/parameters/pass_osd"	/* where it is drawn, for a Dolby Vision picture passed on (pass.c) */
#define OSD_SIZE "/run/symphonyvp/osd_size"	/* to vposd: the layer's W H */

static void osd_size_write(unsigned w, unsigned h)
{
	char sz[32];
	FILE *f = fopen(OSD_SIZE ".tmp", "w");

	osd_size_h = h;
	if (!f)
		return;
	snprintf(sz, sizeof(sz), "%u %u\n", w, h);
	fputs(sz, f);
	fclose(f);
	rename(OSD_SIZE ".tmp", OSD_SIZE);
}

/* After the mode set a new framebuffer was made for. shown: the old one goes
 * (it and its buffer). Not shown: the new one goes, and the old one, which
 * the output still shows, is the one in use again, with what is drawn on it. */
static void fb_settle(int shown)
{
	uint32_t id = fb_old.id, handle = fb_old.handle;
	uint8_t *map = fb_old.map;
	size_t size = fb_old.size;

	if (!fb_old.held)
		return;
	fb_old.held = 0;
	if (!shown) {
		id = drm_fb_id;
		handle = drm_fb_handle;
		map = drm_fb_map;
		size = drm_fb_size;
		drm_fb_id = fb_old.id;
		drm_fb_w = fb_old.w;
		drm_fb_alloc_w = fb_old.alloc_w;
		drm_fb_h = fb_old.h;
		drm_fb_pitch = fb_old.pitch;
		drm_fb_handle = fb_old.handle;
		drm_fb_map = fb_old.map;
		drm_fb_size = fb_old.size;
		osd_px = fb_old.px; osd_py = fb_old.py; osd_pw = fb_old.pw; osd_ph = fb_old.ph;
		osd_my = fb_old.my; osd_mh = fb_old.mh;
		if (drm_fb_id)
			osd_size_write(drm_fb_w, fb_old.size_h);
	}
	if (map)
		munmap(map, size);
	if (id)
		ioctl(drm_fd, DRM_IOCTL_MODE_RMFB, &id);
	if (handle) {
		/* RMFB alone leaves the buffer: each output size change leaked one
		 * (33 MB at 4K) until capture got 7 buffers, not 16, and look-ahead
		 * starved it (2 of 3 frames dropped). */
		struct drm_mode_destroy_dumb dd = { .handle = handle };
		ioctl(drm_fd, DRM_IOCTL_MODE_DESTROY_DUMB, &dd);
	}
	if (!shown)
		osd_apply(1);			/* a menu changed meanwhile */
}

/* A new buffer is in use (drawn on) from here, and shown by the mode set that
 * follows; the caller then calls fb_settle. */
static int drm_transparent_fb(uint32_t w, uint32_t h)
{
	if (drm_fb_id && drm_fb_alloc_w == w && drm_fb_h == h)
		return 0;
	struct drm_mode_create_dumb cd = { .width = w, .height = h, .bpp = 32 };
	if (ioctl(drm_fd, DRM_IOCTL_MODE_CREATE_DUMB, &cd) < 0)
		return -1;
	struct drm_mode_map_dumb md = { .handle = cd.handle };
	void *p = MAP_FAILED;
	if (ioctl(drm_fd, DRM_IOCTL_MODE_MAP_DUMB, &md) == 0) {
		p = mmap(NULL, cd.size, PROT_READ | PROT_WRITE, MAP_SHARED, drm_fd, md.offset);
		if (p != MAP_FAILED)
			memset(p, 0, cd.size);              /* alpha 0: the video shows through */
	}
	struct drm_mode_fb_cmd2 fb = { .width = w, .height = h,
		.pixel_format = 'A' | ('R' << 8) | ('2' << 16) | ((uint32_t)'4' << 24) };   /* ARGB8888 */
	fb.handles[0] = cd.handle;
	fb.pitches[0] = cd.pitch;
	if (ioctl(drm_fd, DRM_IOCTL_MODE_ADDFB2, &fb) < 0) {
		if (p != MAP_FAILED)
			munmap(p, cd.size);
		struct drm_mode_destroy_dumb dd = { .handle = cd.handle };
		ioctl(drm_fd, DRM_IOCTL_MODE_DESTROY_DUMB, &dd);
		return -1;
	}
	fb_old.held = 1;
	fb_old.id = drm_fb_id;
	fb_old.w = drm_fb_w;
	fb_old.alloc_w = drm_fb_alloc_w;
	fb_old.h = drm_fb_h;
	fb_old.pitch = drm_fb_pitch;
	fb_old.handle = drm_fb_handle;
	fb_old.map = drm_fb_map;
	fb_old.size = drm_fb_size;
	fb_old.px = osd_px; fb_old.py = osd_py; fb_old.pw = osd_pw; fb_old.ph = osd_ph;
	fb_old.my = osd_my; fb_old.mh = osd_mh;
	fb_old.size_h = osd_size_h;
	drm_fb_map = p != MAP_FAILED ? p : NULL;	/* kept: the on-screen menu draws here */
	drm_fb_size = cd.size;
	drm_fb_pitch = cd.pitch;
	drm_fb_id = fb.fb_id;
	drm_fb_alloc_w = w;
	drm_fb_w = w > OSD_MAX_W ? OSD_MAX_W : w;
	drm_fb_h = h;
	drm_fb_handle = cd.handle;
	/* the new buffer is zeroed: what was drawn on the old one is gone (cleared
	 * in the new one's coordinates it wrote past its end) */
	osd_px = osd_py = osd_pw = osd_ph = osd_my = osd_mh = 0;
	/* frame packing: vposd draws for one eye; osd_apply puts it in both */
	osd_size_write(drm_fb_w, out_3d == 1 && fp_eye ? (unsigned)fp_eye : h);
	osd_apply(1);				/* a new buffer: the menu again */
	return 0;
}

/* Set a connector property by name (e.g. the HDMI connector's
 * "FRAC_RATE_POLICY"). 0 = set, -1 = no such property or refused. */
static int drm_set_connector_prop(uint32_t conn_id, const char *pname, uint64_t value)
{
	struct drm_mode_obj_get_properties op = { .obj_id = conn_id, .obj_type = DRM_MODE_OBJECT_CONNECTOR };
	uint32_t ids[64];
	uint64_t vals[64];
	if (ioctl(drm_fd, DRM_IOCTL_MODE_OBJ_GETPROPERTIES, &op) < 0 || op.count_props > 64)
		return -1;
	op.props_ptr = (uintptr_t)ids;
	op.prop_values_ptr = (uintptr_t)vals;
	if (ioctl(drm_fd, DRM_IOCTL_MODE_OBJ_GETPROPERTIES, &op) < 0)
		return -1;
	for (uint32_t i = 0; i < op.count_props; i++) {
		struct drm_mode_get_property gp = { .prop_id = ids[i] };
		if (ioctl(drm_fd, DRM_IOCTL_MODE_GETPROPERTY, &gp) < 0 || strcmp(gp.name, pname))
			continue;
		struct drm_mode_obj_set_property sp = { .value = value, .prop_id = ids[i],
			.obj_id = conn_id, .obj_type = DRM_MODE_OBJECT_CONNECTOR };
		return ioctl(drm_fd, DRM_IOCTL_MODE_OBJ_SETPROPERTY, &sp) < 0 ? -1 : 0;
	}
	return -1;
}

/* Switch the HDMI output to the mode named `name` (the kernel's names, e.g.
 * "1080p24hz") through DRM/KMS, the way CoreELEC itself does: this kernel
 * refuses /sys/class/display/mode writes once its DRM driver owns the display
 * (and with the debug override the transmitter does not follow). Kodi is
 * masked, so nobody else holds the display. 0 = done. */
/* Set the output mode `name` (a mode the display lists). fp: frame packed 3D
 * (the transmitter's "3dfp" already written): the mode is made double height
 * the way Kodi does it on these chips (CoreELEC's AMLDisplay.cpp): the pixel
 * clock doubled and the second eye's lines after the first frame's vertical
 * total, so the video layer and the graphics layer are 2205 lines and the
 * transmitter wraps them in the frame packing timing. Measured 2026-12-05:
 * with the plain 1080p24 mode under "3dfp" the TV got a 2250-line signal
 * carrying a 1080-line picture (green, stripes). */
/* The colour depth (OUT_DEPTH) and format (OUT_FORMAT) for the mode `name`,
 * into the transmitter's attr, which the driver takes at the mode set that
 * follows (kernel patch 0011 makes it writable; the connector's color_depth
 * property is overridden by the driver's own choice under the HDR policy
 * this box runs). 4:2:2 when that is asked for (always carried at 12 bits);
 * else 4:4:4 at the depth asked for, and at 2160p50/60, where 4:4:4 above 8
 * bits does not fit HDMI 2.0, 4:2:2 for 10 and 12. Empty: the driver's own
 * choice. Returns 1 when something was asked for. */
#define TX_ATTR "/sys/class/amhdmitx/amhdmitx0/attr"
static int set_tx_attr(const char *name, int clear)
{
	char d[16] = "", f[16] = "", a[16];
	int asked;

	read_file(OUT_DEPTH, d, sizeof(d));
	read_file(OUT_FORMAT, f, sizeof(f));
	if (cap_pass) {		/* the Dolby Vision tunnel: 8 bits, 4:4:4, and no other way */
		write_file(TX_ATTR, "444,8bit");
		out_cs = 2;
		return 0;
	}
	if (bypass && !clear)
		asked = tx_attr_input(in_space, in_depth, name, a, sizeof(a));
	else
		asked = tx_attr_string(clear ? 0 : atoi(d), !clear && !strncmp(f, "422", 3), name, a, sizeof(a));
	write_file(TX_ATTR, a);
	out_cs = attr_cs(a);
	return asked;
}

static int drm_set_mode(const char *name, int fractional, int fp)
{
	if (drm_fd < 0 && (drm_fd = open("/dev/dri/card0", O_RDWR | O_CLOEXEC)) < 0) {
		logf_("vpin: output: /dev/dri/card0: %s", strerror(errno));
		return -1;
	}
	struct drm_mode_card_res res;
	uint32_t conns[16], crtcs[16];
	memset(&res, 0, sizeof(res));
	if (ioctl(drm_fd, DRM_IOCTL_MODE_GETRESOURCES, &res) < 0 ||
	    res.count_connectors > 16 || res.count_crtcs > 16)
		return -1;
	res.connector_id_ptr = (uintptr_t)conns;
	res.crtc_id_ptr = (uintptr_t)crtcs;
	res.count_fbs = res.count_encoders = 0;
	if (ioctl(drm_fd, DRM_IOCTL_MODE_GETRESOURCES, &res) < 0)
		return -1;
	for (uint32_t c = 0; c < res.count_connectors; c++) {
		struct drm_mode_get_connector conn;
		struct drm_mode_modeinfo modes[64];
		memset(&conn, 0, sizeof(conn));
		conn.connector_id = conns[c];
		if (ioctl(drm_fd, DRM_IOCTL_MODE_GETCONNECTOR, &conn) < 0)
			continue;
		if (conn.connector_type != DRM_MODE_CONNECTOR_HDMIA || conn.connection != 1 ||
		    conn.count_modes == 0 || conn.count_modes > 64)
			continue;
		uint32_t n = conn.count_modes, enc_id = conn.encoder_id;
		memset(&conn, 0, sizeof(conn));
		conn.connector_id = conns[c];
		conn.count_modes = n;
		conn.modes_ptr = (uintptr_t)modes;
		if (ioctl(drm_fd, DRM_IOCTL_MODE_GETCONNECTOR, &conn) < 0)
			continue;
		struct drm_mode_modeinfo *m = NULL, packed;
		for (uint32_t i = 0; i < conn.count_modes && i < n; i++)
			if (!strcmp(modes[i].name, name))
				m = &modes[i];
		if (!m) {
			logf_("vpin: output: the display offers no %s", name);
			return -1;
		}
		int eye_was = fp_eye, gap_was = fp_gap;	/* the mode shown now: back when this one is not set */
		fp_eye = fp ? m->vdisplay : 0;
		fp_gap = fp ? m->vtotal - m->vdisplay : 0;
		if (fp) {
			packed = *m;
			packed.clock *= 2;
			packed.vdisplay += packed.vtotal;
			packed.vsync_start += packed.vtotal;
			packed.vsync_end += packed.vtotal;
			packed.vtotal *= 2;
			m = &packed;
		}
		struct drm_mode_get_encoder enc;
		memset(&enc, 0, sizeof(enc));
		enc.encoder_id = enc_id ? enc_id : conn.encoder_id;
		uint32_t crtc_id = 0;
		if (ioctl(drm_fd, DRM_IOCTL_MODE_GETENCODER, &enc) == 0)
			crtc_id = enc.crtc_id;
		if (!crtc_id)
			crtc_id = crtcs[0];
		if (drm_transparent_fb(m->hdisplay, m->vdisplay) < 0) {
			logf_("vpin: output: no framebuffer for %s: %s", name, strerror(errno));
			fp_eye = eye_was;
			fp_gap = gap_was;
			return -1;
		}
		/* 23.976 / 29.97 / 59.94: the driver reads this connector property at
		 * the mode set (the sysfs file of the same name is overridden by it). */
		if (drm_set_connector_prop(conns[c], "FRAC_RATE_POLICY", fractional ? 1 : 0) < 0)
			logf_("vpin: output: FRAC_RATE_POLICY not set");
		struct drm_mode_crtc crtc;
		memset(&crtc, 0, sizeof(crtc));
		uint32_t conn_id = conns[c];
		crtc.crtc_id = crtc_id;
		crtc.fb_id = drm_fb_id;
		crtc.set_connectors_ptr = (uintptr_t)&conn_id;
		crtc.count_connectors = 1;
		crtc.mode = *m;
		crtc.mode_valid = 1;
		/* Frame packing out: the transmitter's own depth, whatever Colour
		 * Depth asks (3D Blu-ray is 8 bits, and the input is stored at 8).
		 * Measured 2026-12-08: a JVC RS540 listing 1080p24 frame packing
		 * showed no signal for it at 12 bits 4:4:4 and took it at 8. */
		int asked = set_tx_attr(name, fp);
		if (ioctl(drm_fd, DRM_IOCTL_MODE_SETCRTC, &crtc) < 0) {
			int e = errno;
			/* a depth the display or the mode cannot carry: the driver's own */
			if (asked) {
				set_tx_attr(name, 1);
				if (ioctl(drm_fd, DRM_IOCTL_MODE_SETCRTC, &crtc) == 0) {
					logf_("vpin: output: %s does not take the colour depth or format asked for; "
					      "the transmitter's own choice", name);
					goto mode_set;
				}
			}
			logf_("vpin: output: setting %s: %s", name, strerror(e));
			fp_eye = eye_was;
			fp_gap = gap_was;
			fb_settle(0);
			return -1;
		}
mode_set:
		fb_settle(1);
		/* every mode set puts the layer back over the whole output */
		if (m->hdisplay > OSD_MAX_W)
			osd_window(crtc_id, m->hdisplay, m->vdisplay);
		{
			/* A mode set puts the transmitter's colorimetry label back to its
			 * default (seen on the Cube: BT.709 after one, in the middle of
			 * a BT.2020 picture). The kernel sends the picture's label again
			 * when vp_oe_seq moves (kernel patch 0010). */
			char q[32] = "";
			if (read_file(OE_SEQ, q, sizeof(q)) == 0) {
				snprintf(q, sizeof(q), "%u", (unsigned)strtoul(q, NULL, 10) + 1);
				write_file(OE_SEQ, q);
			}
		}
		return 0;
	}
	logf_("vpin: output: no connected HDMI output");
	return -1;
}


/* ---- writeback: a picture of the output, for checking it without a capture
 * device. Touch /run/symphonyvp/wb_request; the composed output (video and
 * graphics, what the HDMI encoder gets) lands in /run/symphonyvp/wb.raw:
 * "W H RGB888\n" then W*H*3 bytes. The DRM writeback connector, through vdin1;
 * the vendor driver needs kernel patch 0026 for it (without: the commit is
 * refused, or the picture comes back black). No modeset: the output is not
 * touched. vdin1 shares canvases with vdin0 here (patch 0005; see
 * tonemap's wbcap.c): a debugging tool, not for a film being watched. */
#define WB_REQUEST "/run/symphonyvp/wb_request"
#define WB_OUT "/run/symphonyvp/wb.raw"
#ifndef DRM_CLIENT_CAP_WRITEBACK_CONNECTORS
#define DRM_CLIENT_CAP_WRITEBACK_CONNECTORS 5
#endif
#ifndef DRM_MODE_CONNECTOR_WRITEBACK
#define DRM_MODE_CONNECTOR_WRITEBACK 18
#endif

static uint32_t prop_id(uint32_t obj, uint32_t type, const char *name)
{
	struct drm_mode_obj_get_properties op = { .obj_id = obj, .obj_type = type };
	uint32_t ids[64];
	uint64_t vals[64];

	if (ioctl(drm_fd, DRM_IOCTL_MODE_OBJ_GETPROPERTIES, &op) < 0 || op.count_props > 64)
		return 0;
	op.props_ptr = (uintptr_t)ids;
	op.prop_values_ptr = (uintptr_t)vals;
	if (ioctl(drm_fd, DRM_IOCTL_MODE_OBJ_GETPROPERTIES, &op) < 0)
		return 0;
	for (uint32_t i = 0; i < op.count_props; i++) {
		struct drm_mode_get_property gp = { .prop_id = ids[i] };
		if (ioctl(drm_fd, DRM_IOCTL_MODE_GETPROPERTY, &gp) == 0 && !strcmp(gp.name, name))
			return ids[i];
	}
	return 0;
}

/* The graphics layer on an output wider than OSD_MAX_W: the framebuffer's
 * first OSD_MAX_W columns, centred. */
static void osd_window(uint32_t crtc_id, uint32_t hd, uint32_t vd)
{
	struct drm_set_client_cap cap = { .capability = DRM_CLIENT_CAP_ATOMIC, .value = 1 };
	struct drm_mode_get_plane_res pr;
	uint32_t planes[32], plane = 0;

	if (ioctl(drm_fd, DRM_IOCTL_SET_CLIENT_CAP, &cap) < 0) {
		logf_("vpin: output: graphics layer: no atomic: %s", strerror(errno));
		return;
	}
	memset(&pr, 0, sizeof(pr));
	if (ioctl(drm_fd, DRM_IOCTL_MODE_GETPLANERESOURCES, &pr) < 0 || pr.count_planes > 32)
		return;
	pr.plane_id_ptr = (uintptr_t)planes;
	if (ioctl(drm_fd, DRM_IOCTL_MODE_GETPLANERESOURCES, &pr) < 0)
		return;
	for (uint32_t i = 0; i < pr.count_planes && !plane; i++) {
		struct drm_mode_get_plane gp = { .plane_id = planes[i] };
		if (ioctl(drm_fd, DRM_IOCTL_MODE_GETPLANE, &gp) == 0 && gp.crtc_id == crtc_id && gp.fb_id == drm_fb_id)
			plane = planes[i];
	}
	if (!plane) {
		logf_("vpin: output: graphics layer: its plane not found");
		return;
	}
	static const char *names[8] = { "SRC_X", "SRC_Y", "SRC_W", "SRC_H", "CRTC_X", "CRTC_Y", "CRTC_W", "CRTC_H" };
	uint64_t vals[8] = { 0, 0, (uint64_t)OSD_MAX_W << 16, (uint64_t)vd << 16,
			     (hd - OSD_MAX_W) / 2, 0, OSD_MAX_W, vd };
	uint32_t props[8], objs[1] = { plane }, counts[1] = { 8 };
	for (int i = 0; i < 8; i++)
		if (!(props[i] = prop_id(plane, DRM_MODE_OBJECT_PLANE, names[i]))) {
			logf_("vpin: output: graphics layer: no %s", names[i]);
			return;
		}
	struct drm_mode_atomic a = {
		.count_objs = 1, .objs_ptr = (uintptr_t)objs, .count_props_ptr = (uintptr_t)counts,
		.props_ptr = (uintptr_t)props, .prop_values_ptr = (uintptr_t)vals,
	};
	if (ioctl(drm_fd, DRM_IOCTL_MODE_ATOMIC, &a) < 0)
		logf_("vpin: output: graphics layer: %u columns at %u: %s", OSD_MAX_W, (hd - OSD_MAX_W) / 2,
		      strerror(errno));
	else
		logf_("vpin: output: graphics layer: %u of the output's %u columns, centred", OSD_MAX_W, hd);
}

static int wb_commit(uint32_t conn, uint32_t p_crtc, uint32_t crtc, uint32_t p_fb, uint32_t fb,
		     uint32_t p_fence, int32_t *fence)
{
	uint32_t objs[1] = { conn }, counts[1] = { fence ? 3 : 2 };
	uint32_t props[3] = { p_crtc, p_fb, p_fence };
	uint64_t vals[3] = { crtc, fb, (uintptr_t)fence };
	struct drm_mode_atomic a = {
		.flags = DRM_MODE_ATOMIC_ALLOW_MODESET, .count_objs = 1,
		.objs_ptr = (uintptr_t)objs, .count_props_ptr = (uintptr_t)counts,
		.props_ptr = (uintptr_t)props, .prop_values_ptr = (uintptr_t)vals,
	};
	return ioctl(drm_fd, DRM_IOCTL_MODE_ATOMIC, &a);
}

static void writeback_capture(void)
{
	struct drm_set_client_cap c1 = { .capability = DRM_CLIENT_CAP_ATOMIC, .value = 1 };
	struct drm_set_client_cap c2 = { .capability = DRM_CLIENT_CAP_WRITEBACK_CONNECTORS, .value = 1 };
	struct drm_mode_card_res res;
	uint32_t conns[16], crtcs[16], wb = 0, crtc = 0;
	uint32_t w = 0, h = 0;

	unlink(WB_REQUEST);
	if (drm_fd < 0 || ioctl(drm_fd, DRM_IOCTL_SET_CLIENT_CAP, &c1) < 0 ||
	    ioctl(drm_fd, DRM_IOCTL_SET_CLIENT_CAP, &c2) < 0) {
		logf_("vpin: writeback: no atomic/writeback: %s", strerror(errno));
		return;
	}
	memset(&res, 0, sizeof(res));
	if (ioctl(drm_fd, DRM_IOCTL_MODE_GETRESOURCES, &res) < 0 || res.count_connectors > 16 || res.count_crtcs > 16)
		return;
	res.connector_id_ptr = (uintptr_t)conns;
	res.crtc_id_ptr = (uintptr_t)crtcs;
	res.count_fbs = res.count_encoders = 0;
	if (ioctl(drm_fd, DRM_IOCTL_MODE_GETRESOURCES, &res) < 0)
		return;
	for (uint32_t i = 0; i < res.count_connectors; i++) {
		struct drm_mode_get_connector gc = { .connector_id = conns[i] };
		if (ioctl(drm_fd, DRM_IOCTL_MODE_GETCONNECTOR, &gc) == 0 &&
		    gc.connector_type == DRM_MODE_CONNECTOR_WRITEBACK)
			wb = conns[i];
	}
	for (uint32_t i = 0; i < res.count_crtcs && !crtc; i++) {
		struct drm_mode_crtc gcr = { .crtc_id = crtcs[i] };
		if (ioctl(drm_fd, DRM_IOCTL_MODE_GETCRTC, &gcr) == 0 && gcr.mode_valid) {
			crtc = crtcs[i];
			w = gcr.mode.hdisplay;
			h = gcr.mode.vdisplay;
		}
	}
	uint32_t p_crtc = prop_id(wb, DRM_MODE_OBJECT_CONNECTOR, "CRTC_ID");
	uint32_t p_fb = prop_id(wb, DRM_MODE_OBJECT_CONNECTOR, "WRITEBACK_FB_ID");
	uint32_t p_fence = prop_id(wb, DRM_MODE_OBJECT_CONNECTOR, "WRITEBACK_OUT_FENCE_PTR");
	if (!wb || !crtc || !p_crtc || !p_fb || !p_fence) {
		logf_("vpin: writeback: no connector (%u) or crtc (%u) or props", wb, crtc);
		return;
	}
	struct drm_mode_create_dumb cd = { .width = w, .height = h, .bpp = 24 };
	if (ioctl(drm_fd, DRM_IOCTL_MODE_CREATE_DUMB, &cd) < 0) {
		logf_("vpin: writeback: buffer: %s", strerror(errno));
		return;
	}
	struct drm_mode_fb_cmd2 fb = { .width = w, .height = h, .pixel_format = 0x34324752 /* RG24 */ };
	fb.handles[0] = cd.handle;
	fb.pitches[0] = cd.pitch;
	int32_t fence = -1;
	if (ioctl(drm_fd, DRM_IOCTL_MODE_ADDFB2, &fb) < 0) {
		logf_("vpin: writeback: fb: %s", strerror(errno));
	} else if (wb_commit(wb, p_crtc, crtc, p_fb, fb.fb_id, p_fence, &fence) < 0) {
		logf_("vpin: writeback: commit: %s", strerror(errno));
	} else {
		struct pollfd pf = { .fd = fence, .events = POLLIN };
		int r = fence >= 0 ? poll(&pf, 1, 3000) : -1;
		struct drm_mode_map_dumb md = { .handle = cd.handle };
		void *p = ioctl(drm_fd, DRM_IOCTL_MODE_MAP_DUMB, &md) == 0 ?
			mmap(NULL, cd.size, PROT_READ, MAP_SHARED, drm_fd, md.offset) : MAP_FAILED;
		if (r > 0 && p != MAP_FAILED) {
			FILE *f = fopen(WB_OUT ".tmp", "w");
			if (f) {
				fprintf(f, "%u %u RGB888\n", w, h);
				for (uint32_t y = 0; y < h; y++)
					fwrite((char *)p + (size_t)y * cd.pitch, 1, (size_t)w * 3, f);
				fclose(f);
				rename(WB_OUT ".tmp", WB_OUT);
				logf_("vpin: writeback: %ux%u captured", w, h);
			}
		} else {
			logf_("vpin: writeback: no picture (fence %d, poll %d)", fence, r);
		}
		if (p != MAP_FAILED)
			munmap(p, cd.size);
		if (fence >= 0)
			close(fence);
		wb_commit(wb, p_crtc, 0, p_fb, 0, 0, NULL);
	}
	if (fb.fb_id)
		ioctl(drm_fd, DRM_IOCTL_MODE_RMFB, &fb.fb_id);
	struct drm_mode_destroy_dumb dd = { .handle = cd.handle };
	ioctl(drm_fd, DRM_IOCTL_MODE_DESTROY_DUMB, &dd);
}

/* Set the output to the input's rate (and resolution where the display has
 * it). rate_x100: the receiver's measured rate, e.g. 2397. */
/* 0: the output is set (or already right, or left as it is: nothing to
 * set); -1: the mode set failed. */
static int match_output(int height, int rate_x100, int force)
{
	static const int heights[] = { 2160, 1080, 720, 576, 480 };
	static char caps[4096], cur[64], frac[16];
	int rate, fractional = 0;

	if (height <= 0 || rate_x100 <= 0)
		return 0;
	rate = rate_class(rate_x100, &fractional);

	if (read_file(DISP_CAP, caps, sizeof(caps)) < 0 || !caps[0]) {
		logf_("vpin: output: the display lists no modes; left as it is");
		return 0;
	}
	int pick = 0, pick_rate = rate, wide = 0;
	char mode[32], panel[16] = "";

	/* A 17:9 panel: every 2D picture goes out 4096 x 2160, enlarged to it
	 * by the video layer whatever its own size (a 1080p source too), at the
	 * input's rate, else 60 (50); the placement then reaches all 4096
	 * columns. Frame packing keeps its own mode. */
	read_file(PANEL, panel, sizeof(panel));
	if (out_wide(bypass, panel_wide(panel), src_w, height) && out_3d != 1) {
		int rates[2] = { rate, (rate == 25 || rate == 50) ? 50 : 60 };

		for (int i = 0; i < 2 && !wide; i++) {
			mode_name(mode, sizeof(mode), 2160, rates[i], 1);
			if (display_has_name(caps, mode)) {
				wide = 1;
				pick = 2160;
				pick_rate = rates[i];
				if (i && pick_rate == 50)
					fractional = 0;
			}
		}
		if (!wide)
			logf_("vpin: output: 4096 x 2160 wanted, but the display lists no such mode: 16:9 modes");
	}
	if (!wide) {
		for (size_t i = 0; i < sizeof(heights) / sizeof(heights[0]) && !pick; i++)
			if (heights[i] <= height && display_has(caps, heights[i], rate))
				pick = heights[i];
		if (!pick) {               /* nothing at the input's rate: its resolution at 60/50 */
			pick_rate = (rate == 25 || rate == 50) ? 50 : 60;
			for (size_t i = 0; i < sizeof(heights) / sizeof(heights[0]) && !pick; i++)
				if (heights[i] <= height && display_has(caps, heights[i], pick_rate))
					pick = heights[i];
			if (pick_rate == 50)
				fractional = 0;      /* 59.94 for a 23.976/29.97 input, 50 is never /1.001 */
		}
		if (!pick) {
			logf_("vpin: output: nothing suitable in the display's list; left as it is");
			return 0;
		}
	}
	mode_name(mode, sizeof(mode), pick, pick_rate, wide);
	read_file(DISP_MODE, cur, sizeof(cur));
	read_file(FRAC_POLICY, frac, sizeof(frac));
	cur[strcspn(cur, "\n")] = 0;
	int cur_frac = atoi(frac);
	if (!force && !strcmp(cur, mode) && cur_frac == fractional)
		return 0;
	/* The fractional switch is read when the mode is set, so it goes first;
	 * setting the same mode again then applies a changed switch. */
	write_file(FRAC_POLICY, fractional ? "1" : "0");
	/* A changed 3D switch (force) must reach the transmitter as a full mode
	 * set, and a mode of the same name is not one: leaving frame packing,
	 * 1080p24 set after the double-height 1080p24 left the output at 2250
	 * lines (2026-12-05). So go through another mode first. */
	if (force && !strcmp(cur, mode)) {
		static const char *other[] = { "1080p60hz", "1080p50hz", "720p60hz", "720p50hz", "480p60hz" };
		for (size_t i = 0; i < sizeof(other) / sizeof(other[0]); i++) {
			int oh = atoi(other[i]), orate = atoi(strchr(other[i], 'p') + 1);
			if (strcmp(other[i], mode) && display_has(caps, oh, orate)) {
				if (drm_set_mode(other[i], 0, 0) == 0)
					logf_("vpin: output: through %s to apply the change (3D switch, colour depth)", other[i]);
				break;
			}
		}
	}
	if (drm_set_mode(mode, fractional, out_3d == 1) != 0) {
		write_file(FRAC_POLICY, cur_frac ? "1" : "0");
		return -1;
	}
	if (left_3d_at > 0 && now_s() - left_3d_at < 10) {
		/* Leaving frame packing can leave the transmitter sending nothing
		 * (Kodi on the AM9: a phy set up again after the mode set brings the
		 * picture back; once more 3 s later, below). */
		write_file(TX_PHY, "1");
		phy_again_at = now_s() + 3;
	}
	logf_("vpin: output: %s%s%s (input %d lines, %d.%02d Hz; was %s%s)", mode,
	      out_3d == 1 ? " frame packed" : "",
	      fractional ? " /1.001" : "", height, rate_x100 / 100, rate_x100 % 100, cur,
	      cur_frac ? " /1.001" : "");
	return 0;
}

static const char *status_str(enum tvin_sig_status_e s)
{
	switch (s) {
	case TVIN_SIG_STATUS_NULL: return "no signal";
	case TVIN_SIG_STATUS_NOSIG: return "no signal";
	case TVIN_SIG_STATUS_UNSTABLE: return "unstable";
	case TVIN_SIG_STATUS_NOTSUP: return "not supported";
	case TVIN_SIG_STATUS_STABLE: return "stable";
	default: return "?";
	}
}

/* No lock, and nothing to say why: the statuses a sleeping source flips between. */
static int unlocked(enum tvin_sig_status_e s)
{
	return s == TVIN_SIG_STATUS_NULL || s == TVIN_SIG_STATUS_NOSIG || s == TVIN_SIG_STATUS_UNSTABLE;
}

/* signal_type bits 15-8: transfer characteristic (16 = SMPTE ST 2084, 18 = HLG). */
static const char *eotf_str(unsigned int signal_type)
{
	switch ((signal_type >> 8) & 0xff) {
	case 16: return "PQ";
	case 18: return "HLG";
	default: return "SDR";
	}
}

static void describe(const char *what, const struct tvin_info_s *i)
{
	logf_("vpin: %s: fmt 0x%x, %s, cfmt %d, %u Hz, %s%s, signal_type 0x%08x",
	      what, i->fmt, status_str(i->status), i->cfmt, i->fps,
	      eotf_str(i->signal_type), (i->signal_type & (1u << 30)) ? " DV" : "",
	      i->signal_type);
}

#define HDMI_IOC_EDID_UPDATE_WITH_PORT 0x40014813    /* _IOW('H', 0x13, unsigned char) */

/* Re-announce HDMI input port_num (0-based): hot-plug low and the receiver
 * restarted with the EDID it already holds. */
static void reannounce(int port_num)
{
	int h = open("/dev/hdmirx0", O_RDWR);
	if (h < 0) {
		logf_("vpin: relock: open /dev/hdmirx0: %s", strerror(errno));
		return;
	}
	unsigned char idx = (unsigned char)(port_num + 1);
	if (ioctl(h, HDMI_IOC_EDID_UPDATE_WITH_PORT, &idx) < 0)
		logf_("vpin: relock: EDID_UPDATE_WITH_PORT: %s", strerror(errno));
	close(h);
}

static double now_s(void)
{
	struct timespec t;
	clock_gettime(CLOCK_MONOTONIC, &t);
	return t.tv_sec + t.tv_nsec / 1e9;
}

/* The on-screen menu (vposd): OSD_FILE is "x y w h\n" then w*h ARGB8888
 * pixels (little-endian B G R A), placed on the graphics layer over the video;
 * "0 0 0 0" or no file clears it. Applied when the file changes, and again on
 * a new buffer (an output mode change). */
static struct fstamp osd_stamp;
static long fp_shift;		/* frame packing out: the picture's shift in eye lines */

/* The light timing pattern (vpapi's Light): a patch over the layer vposd drew,
 * one colour at the projector's full light and another at low light. vposd
 * says where and which ("x y w h argb argb"); vpapi says when it changes
 * ("<0|1> <realtime s>": Light Delay after the projector took a level; for the
 * light levels test with two colours more, "argb argb": the whole layer's from
 * then on, and the patch's). Drawn
 * here, at that moment: a whole layer from vposd would come late and unevenly. */
#define OSD_TIMING "/run/symphonyvp/osd_timing"
#define LIGHT_FLIP "/run/symphonyvp/light_flip"
static struct {
	int have, x, y, w, h;
	uint32_t colour[2];
	uint32_t whole, patch_now;	/* the light levels test: the layer's and the patch's (0: not one) */
	uint32_t whole_next, patch_next;
	int state;			/* the colour drawn */
	int pending, next;
	double when;
	struct fstamp patch, flip;
} timing;

/* The second eye's first line (0: a buffer that is not both eyes high). */
static int fb_eye2(void)
{
	return out_3d == 1 && fp_eye && 2 * fp_eye + fp_gap <= (int)drm_fb_h ? fp_eye + fp_gap : 0;
}

static void fb_dirty(void)
{
	struct drm_mode_fb_dirty_cmd dirty = { .fb_id = drm_fb_id };
	ioctl(drm_fd, DRM_IOCTL_MODE_DIRTYFB, &dirty);		/* where a driver needs it */
}

static void timing_draw(void)
{
	int eye2 = fb_eye2();

	uint32_t patch = timing.whole ? timing.patch_now : timing.colour[timing.state];

	if (!timing.have || !drm_fb_map)
		return;
	if (timing.whole)
		osd_fill(drm_fb_map, drm_fb_pitch, drm_fb_w, drm_fb_h, 0, 0, drm_fb_w, drm_fb_h, timing.whole);
	osd_fill(drm_fb_map, drm_fb_pitch, drm_fb_w, drm_fb_h, timing.x, timing.y, timing.w, timing.h, patch);
	if (eye2)
		osd_fill(drm_fb_map, drm_fb_pitch, drm_fb_w, drm_fb_h, timing.x, timing.y + eye2, timing.w,
			 timing.h, patch);
}

static void osd_apply(int force)
{
	int px = osd_px, py = osd_py, pw = osd_pw, ph = osd_ph, my = osd_my, mh = osd_mh;
	int eye2 = fb_eye2();
	int changed = file_changed(OSD_FILE, &osd_stamp);

	if (!drm_fb_map || (!force && !changed))
		return;
	/* the old menu and mask off (clipped: never past the buffer) */
	osd_clear(drm_fb_map, drm_fb_pitch, drm_fb_w, drm_fb_h, px, py, pw, ph);
	if (eye2)
		osd_clear(drm_fb_map, drm_fb_pitch, drm_fb_w, drm_fb_h, px, py + eye2, pw, ph);
	osd_clear(drm_fb_map, drm_fb_pitch, drm_fb_w, drm_fb_h, 0, my, drm_fb_w, mh);
	px = py = pw = ph = my = mh = 0;
	/* Frame packing with a shift: the gap between the eyes (and what the
	 * source has in it) moves into an eye's slot; opaque black over it. */
	if (eye2 && fp_shift) {
		my = fp_shift > 0 ? eye2 : fp_eye + (int)fp_shift;
		mh = (int)labs(fp_shift);
		for (int y = my; y < my + mh && y < (int)drm_fb_h; y++) {
			uint32_t *row = (uint32_t *)(drm_fb_map + (size_t)y * drm_fb_pitch);
			for (uint32_t x = 0; x < drm_fb_w; x++)
				row[x] = 0xff000000;
		}
	}
	FILE *f = osd_stamp.present ? fopen(OSD_FILE, "rb") : NULL;
	int x, y, w, h;
	if (f && fscanf(f, "%d %d %d %d", &x, &y, &w, &h) == 4 && fgetc(f) == '\n' &&
	    w > 0 && h > 0 && x >= 0 && y >= 0 && x + w <= (int)drm_fb_w && y + h <= (int)drm_fb_h &&
	    (!eye2 || y + h <= fp_eye)) {
		for (int r = 0; r < h; r++) {
			uint8_t *dst = drm_fb_map + (size_t)(y + r) * drm_fb_pitch + (size_t)x * 4;
			if (fread(dst, 4, w, f) != (size_t)w)
				break;
			if (eye2)		/* the same menu in the second eye */
				memcpy(dst + (size_t)eye2 * drm_fb_pitch, dst, (size_t)w * 4);
		}
		px = x; py = y; pw = w; ph = h;
	}
	if (f)
		fclose(f);
	osd_px = px; osd_py = py; osd_pw = pw; osd_ph = ph; osd_my = my; osd_mh = mh;
	if (access(PASS_OSD, W_OK) == 0) {
		char t[96];

		snprintf(t, sizeof(t), "%d,%d,%d,%d,%u,%u", px, py, pw, ph, (unsigned)drm_fb_w, (unsigned)drm_fb_h);
		write_file(PASS_OSD, t);
	}
	timing_draw();
	fb_dirty();
}

/* The light timing files, when they changed. */
static void timing_poll(void)
{
	char s[96] = "";

	if (file_changed(OSD_TIMING, &timing.patch)) {
		int had = timing.have;

		timing.have = read_file(OSD_TIMING, s, sizeof(s)) == 0 &&
			      sscanf(s, "%d %d %d %d %x %x", &timing.x, &timing.y, &timing.w, &timing.h,
				     &timing.colour[0], &timing.colour[1]) == 6;
		if (had || timing.have)
			osd_apply(1);		/* the patch on, or off, the layer */
	}
	if (file_changed(LIGHT_FLIP, &timing.flip)) {
		int n = read_file(LIGHT_FLIP, s, sizeof(s)) == 0 ?
			sscanf(s, "%d %lf %x %x", &timing.next, &timing.when, &timing.whole_next, &timing.patch_next) : 0;

		timing.pending = n >= 2;
		timing.next = !!timing.next;
		if (n < 4)
			timing.whole_next = timing.patch_next = 0;
		if (!timing.pending)
			timing.state = 0, timing.whole = 0;	/* a new test starts at full light */
	}
}

/* Sleep `ms`, applying a changed menu every 20 ms meanwhile, and the light
 * timing patch's change at its own moment. */
static void osd_wait(int ms)
{
	for (int waited = 0; waited < ms && !stop_requested; waited += 20) {
		struct timespec t = { 0, 20 * 1000000L };
		long ns = -1;

		timing_poll();
		osd_apply(0);
		if (timing.pending) {
			struct timespec rt;

			clock_gettime(CLOCK_REALTIME, &rt);
			ns = flip_sleep_ns(timing.when, rt.tv_sec + rt.tv_nsec / 1e9, 0.020);
			if (ns >= 0)
				t.tv_nsec = ns;
		}
		nanosleep(&t, NULL);
		if (ns >= 0) {
			timing.pending = 0;
			timing.state = timing.next;
			timing.whole = timing.whole_next;
			timing.patch_now = timing.patch_next;
			if (timing.have) {
				timing_draw();
				fb_dirty();
			}
		}
	}
}

/* A frame packed input's eye height (0: not frame packed, or interlaced
 * frame packing, which is shown as it comes). */
static int fp_eye_height(int fmt, int vactive)
{
	switch (fmt) {
	case TVIN_SIG_FMT_HDMI_1920X1080P_24HZ_FRAME_PACKING:
	case TVIN_SIG_FMT_HDMI_1920X1080P_30HZ_FRAME_PACKING:
		return 1080;
	case TVIN_SIG_FMT_HDMI_1280X720P_60HZ_FRAME_PACKING:
	case TVIN_SIG_FMT_HDMI_1280X720P_50HZ_FRAME_PACKING:
	case TVIN_SIG_FMT_HDMI_1280X720P_24HZ_FRAME_PACKING:
	case TVIN_SIG_FMT_HDMI_1280X720P_30HZ_FRAME_PACKING:
		return 720;
	case TVIN_SIG_FMT_HDMI_720X576P_50HZ_FRAME_PACKING:
		return 576;
	case TVIN_SIG_FMT_HDMI_720X480P_60HZ_FRAME_PACKING:
		return 480;
	default:
		break;
	}
	switch (vactive) {		/* 2 eyes + the active space between them */
	case 2205: return 1080;
	case 1470: return 720;
	case 1201: return 576;
	case 1005: return 480;
	default: return 0;
	}
}

/* Does the display take frame packing at <h>p<rate>? (disp_cap_3d lines:
 * "1080p24hz FramePacking TopBottom SidebySide") */
static int display_has_fp(int h, int rate_x100)
{
	static char caps[4096];
	char want[32];
	int rate = rate_class(rate_x100, NULL);

	if (read_file(DISP_CAP_3D, caps, sizeof(caps)) < 0)
		return 0;
	snprintf(want, sizeof(want), "%dp%dhz ", h, rate);
	for (const char *line = caps; line && *line; ) {
		const char *end = strchr(line, '\n');
		size_t n = end ? (size_t)(end - line) : strlen(line);
		if (n > strlen(want) && !strncmp(line, want, strlen(want)) &&
		    memmem(line, n, "FramePacking", 12))
			return 1;
		line = end ? end + 1 : NULL;
	}
	return 0;
}

static int write_if_changed(const char *path, const char *text, char *last, size_t len, int force)
{
	if (!force && !strcmp(text, last))
		return 0;
	if (write_file(path, text) != 0)
		return -1;
	snprintf(last, len, "%s", text);
	return 1;
}

/* A placement (fractions: the crop top left bottom right of the input, the
 * window x y w h of the output) in pixels for the input and output now: the
 * crop (input pixels) and the window as the video layer's axis "x0 y0 x1 y1"
 * ("0 0 0 0": the whole screen). The window's part past the screen becomes
 * more crop. Returns 0 when the sizes are not known (the whole picture). */
static int place_px(double ct, double cl, double cb, double cr, double x, double y, double ww, double wh,
		    int stretch, double panel, int *pt, int *pl, int *pb, int *pr, char *axis, size_t axis_len)
{
	char buf[64];
	int w = 0, h = 0;
	int sw = src_w > 0 ? src_w : 0, sh = pic_h > 0 ? pic_h : src_h;
	int extra_b = (out_3d != 1 && pic_h > 0 && src_h > pic_h) ? src_h - pic_h : 0;	/* the right eye */
	int sized = read_file(VIDEO_RES, buf, sizeof(buf)) == 0 && sscanf(buf, "%dx%d", &w, &h) == 2 &&
		    w >= 16 && h >= 16;

	if (sized)		/* a window on the panel: onto the output it shows */
		panel_to_output(panel, w, h, &x, &ww);
	int full = ct == 0 && cl == 0 && cb == 0 && cr == 0 && fabs(x) < 1e-6 && y == 0 &&
		   fabs(ww - 1) < 1e-6 && wh == 1;

	*pt = 0; *pl = 0; *pb = extra_b; *pr = 0;
	if (full || sw <= 0 || sh <= 0 || !sized) {
		snprintf(axis, axis_len, "0 0 0 0");	/* unset: the whole screen */
		return !full ? 0 : 1;
	}
	double vt = ct * sh, vb = cb * sh, hl = cl * sw, hr = cr * sw;
	double x0 = x * w, y0 = y * h, x1 = (x + ww) * w, y1 = (y + wh) * h;
	double rows_per = (sh - vt - vb) / (y1 - y0), cols_per = (sw - hl - hr) / (x1 - x0);

	if (y0 < 0) { vt += -y0 * rows_per; y0 = 0; }		/* past the screen: crop it */
	if (y1 > h) { vb += (y1 - h) * rows_per; y1 = h; }
	if (stretch == 1) {			/* non-linear: never wider than the screen */
		if (x0 < 0) { hl += -x0 * cols_per; x0 = 0; }
		if (x1 > w) { hr += (x1 - w) * cols_per; x1 = w; }
	}
	*pt = (int)lround(vt); *pb += (int)lround(vb); *pl = (int)lround(hl); *pr = (int)lround(hr);
	/* The left edge on an even pixel: a 4:2:2 picture's Cb and Cr
	 * alternate from the first pixel shown, and the 12-bit tunnel is
	 * unpacked from there (an odd edge exchanged them: red for blue,
	 * measured 2026-12-08; the kernel keeps its own start even too). */
	*pl &= ~1;
	snprintf(axis, axis_len, "%ld %ld %ld %ld", lround(x0), lround(y0), lround(x1) - 1, lround(y1) - 1);
	return 1;
}

/* Aspect ratio switching (vpapi's /run/symphonyvp/placements: a line per
 * ratio, "<r> crop T L B R window X Y W H stretch S", r the ratio x100): each
 * placement in pixels into tonemap.ko's aspect_place, which names them on the
 * frames of that ratio (kernel patch 0023). None while frame packing goes out
 * (3D keeps its own placement) or without the file. */
static void apply_placements(int force)
{
	static char last[2048];
	static unsigned int gen;
	char in[2048], out[2048], *line, *save = NULL;
	size_t used = 0;
	int n = 0;

	out[0] = 0;
	if (out_3d != 1 && read_file(PLACEMENTS, in, sizeof(in)) == 0) {
		for (line = strtok_r(in, "\n", &save); line; line = strtok_r(NULL, "\n", &save)) {
			struct placement q;
			int r, stretch, pt, pl, pb, pr, skip = 0;
			long a[4];
			char axis[64];

			if (sscanf(line, "%d %n", &r, &skip) != 1 || r <= 0 || !parse_placement(line + skip, &q))
				continue;
			stretch = q.stretch;
			if (!place_px(q.ct, q.cl, q.cb, q.cr, q.x, q.y, q.w, q.h, q.stretch, q.panel, &pt, &pl, &pb, &pr,
				      axis, sizeof(axis)))
				continue;
			if (sscanf(axis, "%ld %ld %ld %ld", &a[0], &a[1], &a[2], &a[3]) != 4)
				continue;
			if (!a[2] && !a[3]) {		/* the whole screen */
				char res[64];
				int w = 0, h = 0;

				if (read_file(VIDEO_RES, res, sizeof(res)) < 0 || sscanf(res, "%dx%d", &w, &h) != 2)
					continue;
				a[0] = a[1] = 0;
				a[2] = w - 1;
				a[3] = h - 1;
			}
			{
				int crop[4] = { pt, pl, pb, pr };

				used = placements_add(out, sizeof(out), used, n, r, crop, a[0], a[1], a[2] - a[0] + 1,
						      a[3] - a[1] + 1, stretch);
			}
			n++;
			if (used >= sizeof(out) - 64)
				break;
		}
	}
	if (!force && !strcmp(out, last))
		return;
	if (access(TONEMAP_PLACE, W_OK) != 0)
		return;
	{
		char msg[2100];

		snprintf(msg, sizeof(msg), "%u;%s", ++gen, out);
		if (write_file(TONEMAP_PLACE, msg) != 0)
			return;
	}
	snprintf(last, sizeof(last), "%s", out);
	logf_("vpin: aspect placements: %d%s", n, n ? "" : " (none: the layer's own placement)");
}

/* The video layer's window and screen mode told to tonemap.ko (its GPU
 * scaler places its own frames by them): the axis as set, or the whole output
 * for "0 0 0 0". Written again whenever it differs, an output mode's new size
 * included. */
static void tell_window(const char *axis, int mode, int force)
{
	static char last[80];
	char msg[80], res[64];
	long a[4];
	int w = 0, h = 0;

	if (access(TONEMAP_WINDOW, W_OK) != 0 || sscanf(axis, "%ld %ld %ld %ld", &a[0], &a[1], &a[2], &a[3]) != 4)
		return;
	if (!a[0] && !a[1] && !a[2] && !a[3]) {
		if (read_file(VIDEO_RES, res, sizeof(res)) < 0 || sscanf(res, "%dx%d", &w, &h) != 2 || w <= 0 || h <= 0)
			return;
		a[2] = w - 1;
		a[3] = h - 1;
	}
	snprintf(msg, sizeof(msg), "%ld %ld %ld %ld %d", a[0], a[1], a[2], a[3], mode);
	write_if_changed(TONEMAP_WINDOW, msg, last, sizeof(last), force);
}

/* The placement file applied for the input and output now: the crop, the
 * window (its part past the screen cropped instead), the stretch, and the
 * crop told to tonemap.ko. With force everything is written again (after a
 * capture start the kernel's window belongs to the old size). */
static void apply_geometry(int force)
{
	static char last_crop[64], last_axis[64], last_mode[16], last_tm[64];
	char buf[256] = "", crop_s[64], axis[64], mode_s[16];
	struct placement q;
	int w = 0, h = 0;

	if (read_file(GEOMETRY, buf, sizeof(buf)) != 0 || !parse_placement(buf, &q)) {
		if (buf[0] && strncmp(buf, "crop", 4) == 0)
			logf_("vpin: geometry: '%s' out of range; the whole picture shown", buf);
		parse_placement("crop 0 0 0 0 window 0 0 1 1 stretch 1", &q);
	}
	double ct = q.ct, cl = q.cl, cb = q.cb, cr = q.cr, x = q.x, y = q.y, ww = q.w, wh = q.h;
	int stretch = q.stretch;
	if (out_3d == 1 && src_w > 0 && pic_h > 0 && src_h > pic_h) {
		/* frame packed out: line for line, moved by the shift in eye lines
		 * (vpapi's own for 3D when it gives one, else the window's centre) */
		long sh = lround((q.has_shift3d ? q.shift3d : y + wh / 2 - 0.5) * pic_h);

		if (labs(sh) > pic_h / 3)
			sh = 0;
		if (sh != fp_shift) {
			fp_shift = sh;
			osd_apply(1);		/* the gap's mask moves */
		}
		snprintf(crop_s, sizeof(crop_s), "%ld 0 %ld 0", sh < 0 ? -sh : 0, sh > 0 ? sh : 0);
		if (sh == 0)
			snprintf(axis, sizeof(axis), "0 0 0 0");
		else
			snprintf(axis, sizeof(axis), "0 %ld %d %ld", sh > 0 ? sh : 0, src_w - 1,
				 (long)src_h - 1 + (sh < 0 ? sh : 0));
		int changed = write_if_changed(VIDEO_CROP, crop_s, last_crop, sizeof(last_crop), force) > 0;
		changed |= write_if_changed(SCREEN_MODE, "1", last_mode, sizeof(last_mode), force) > 0;
		changed |= write_if_changed(VIDEO_AXIS, axis, last_axis, sizeof(last_axis), force) > 0;
		if (access(TONEMAP_CROP, W_OK) == 0)
			write_if_changed(TONEMAP_CROP, crop_s, last_tm, sizeof(last_tm), force);
		tell_window(axis, 1, force);
		if (changed)
			logf_("vpin: placement (3D frame packing out): shift %ld eye lines, crop %s, window %s",
			      sh, crop_s, axis);
		return;
	}
	int pt, pl, pb, pr;

	place_px(ct, cl, cb, cr, x, y, ww, wh, stretch, q.panel, &pt, &pl, &pb, &pr, axis, sizeof(axis));
	snprintf(crop_s, sizeof(crop_s), "%d %d %d %d", pt, pl, pb, pr);
	snprintf(mode_s, sizeof(mode_s), "%d", stretch);
	int changed = 0;
	changed |= write_if_changed(VIDEO_CROP, crop_s, last_crop, sizeof(last_crop), force) > 0;
	changed |= write_if_changed(SCREEN_MODE, mode_s, last_mode, sizeof(last_mode), force) > 0;
	changed |= write_if_changed(VIDEO_AXIS, axis, last_axis, sizeof(last_axis), force) > 0;
	{
		/* tonemap.ko's crop: top left bottom right in frame pixels */
		char tm[64];
		snprintf(tm, sizeof(tm), "%d %d %d %d", pt, pl, pb, pr);
		if (access(TONEMAP_CROP, W_OK) == 0)
			write_if_changed(TONEMAP_CROP, tm, last_tm, sizeof(last_tm), force);
	}
	tell_window(axis, stretch, force);
	if (changed && (read_file(VIDEO_RES, buf, sizeof(buf)) < 0 || sscanf(buf, "%dx%d", &w, &h) != 2))
		w = h = 0;
	if (changed)
		logf_("vpin: placement: crop %s, window %s, stretch %d (input %dx%d%s, output %dx%d)",
		      crop_s, axis, stretch, src_w, src_h, pic_h && pic_h != src_h ? " frame packed" : "",
		      w, h);
}

/* 3D: frame packing out for a frame packed input when wanted and the display
 * takes it. Returns 1 when the output's 3D switch changed (the mode must be
 * set again). */
static int set_3d(int eye_h, int rate_x100, int may)
{
	char st[16] = "";
	int want = 0;

	read_file(STEREO, st, sizeof(st));
	/* A mode set is deferred without timing. Keep the packed framebuffer
	 * and transmitter in step until we can set the next mode. */
	if (may && rate_x100 <= 0 && out_3d == 1)
		return 0;
	if (eye_h && rate_x100 > 0 && may && strncmp(st, "2d", 2) && display_has_fp(eye_h, rate_x100))
		want = 1;
	if (want == out_3d)
		return 0;
	if (write_file(TX_CONFIG, want ? "3dfp" : "3doff") != 0)
		return 0;
	if (out_3d == 1 && !want)
		left_3d_at = now_s();
	out_3d = want;
	logf_("vpin: 3D: frame packing out %s", want ? "on" : "off");
	return 1;
}

int main(int argc, char **argv)
{
	const char *dev = "/dev/vdin0";
	int port_num = 0, poll_ms = 200, match = 1, relock_s = 15;
	const char *fixed_mode = NULL;

	for (int a = 1; a < argc; a++) {
		if (!strcmp(argv[a], "--port") && a + 1 < argc)
			port_num = atoi(argv[++a]);
		else if (!strcmp(argv[a], "--dev") && a + 1 < argc)
			dev = argv[++a];
		else if (!strcmp(argv[a], "--poll-ms") && a + 1 < argc)
			poll_ms = atoi(argv[++a]);
		else if (!strcmp(argv[a], "--match-output") && a + 1 < argc)
			match = atoi(argv[++a]);
		else if (!strcmp(argv[a], "--output-mode") && a + 1 < argc)
			fixed_mode = argv[++a];
		else if (!strcmp(argv[a], "--relock-s") && a + 1 < argc)
			relock_s = atoi(argv[++a]);
		else {
			fprintf(stderr, "usage: vpin [--port N] [--dev /dev/vdin0] [--poll-ms N] [--match-output 0|1] [--output-mode NAME[/1.001]] [--relock-s N]\n");
			return 2;
		}
	}
	if (port_num < 0 || port_num > 3 || poll_ms < 20) {
		fprintf(stderr, "vpin: --port 0-3, --poll-ms >= 20\n");
		return 2;
	}

	signal(SIGTERM, on_signal);
	signal(SIGINT, on_signal);

	route_to_video();
	route_dv_to_video();
	unlink(DV_PICTURE);	/* an earlier run's word on an earlier picture */
	unlink(PASSING);
	unlink(INPUT_PRESENT);
	unlink(INPUT_KIND);
	/* The console off first: blanking fb0 turns the graphics layer off, so
	 * it comes before this process claims the layer (below, the fixed mode
	 * too, and at every output mode set). */
	write_file("/sys/class/graphics/fb0/blank", "1");
	if (fixed_mode) {
		char name[32];
		snprintf(name, sizeof(name), "%s", fixed_mode);
		char *slash = strchr(name, '/');
		int frac = slash != NULL;
		if (slash)
			*slash = 0;
		if (drm_set_mode(name, frac, 0) == 0)
			logf_("vpin: output: fixed %s%s", name, frac ? " /1.001" : "");
		match = 0;
	} else {
		/* Own the graphics layer from the start (the on-screen menu draws on
		 * it): the output's current mode, set again through DRM. */
		char cur[64] = "", frac[16] = "";
		read_file(DISP_MODE, cur, sizeof(cur));
		read_file(FRAC_POLICY, frac, sizeof(frac));
		cur[strcspn(cur, "\n")] = 0;
		if (cur[0] && strcmp(cur, "null") && drm_set_mode(cur, atoi(frac), 0) == 0)
			logf_("vpin: output: %s kept, graphics layer ours", cur);
	}
	write_file("/sys/class/video/disable_video", "0");

	int fd = open(dev, O_RDWR);
	if (fd < 0) {
		logf_("vpin: open %s: %s", dev, strerror(errno));
		return 1;
	}

	struct tvin_parm_s parm;
	memset(&parm, 0, sizeof(parm));
	parm.index = 0;
	parm.port = (enum tvin_port_e)(TVIN_PORT_HDMI0 + port_num);
	if (ioctl(fd, TVIN_IOC_OPEN, &parm) < 0) {
		logf_("vpin: TVIN_IOC_OPEN port HDMI%d: %s", port_num, strerror(errno));
		close(fd);
		return 1;
	}
	logf_("vpin: HDMI%d open (hot-plug up)", port_num);

	int started = 0;
	int restart_capture = 0;	/* stop and start again (a setting the start reads changed) */
	int start_again = 0;		/* ... once more after the next start (vdin's compression flag) */
	int announce_again = 0;		/* a hot-plug pulse after the next start (logic.h, lldv_after_standard) */
	int pending_force = 0;		/* the next start sets the output mode again */
	int start_fails = 0;		/* START_DEC refused in a row */
	double next_start = 0, next_rate_read = 0;
	struct rate_watch rw = { 0 };
	struct early early = { 0 };
	double hp_at = 0, next_hp = 0;	/* an HDR10+ packet last seen on an input sent on */
	int cap_hp = 0;			/* such an input's packets are sent on */
	struct relock rl = { 0 };
	struct fp422 f422 = { 0 };
	int cap_fp = 0, cap_422 = 0;	/* the input being captured: frame packed, 4:2:2 */
	int cap_tvled = 0;		/* standard Dolby Vision, its metadata read (dvmeta.c) */
	struct dvfix dvf = { 0 };
	int dv_said = 0;		/* DV_PICTURE holds: 0 nothing, 1 ok, 2 damaged */
	struct present present = { 0 };
	f422.flagged = access(FP422_FLAG, F_OK) == 0;	/* a restart mid-3D: cleared at the next 2D */
	double next_clock_read = 0;
	int clock_hz = 0;
	struct tvin_info_s cur;
	memset(&cur, 0, sizeof(cur));
	struct timespec nap = { poll_ms / 1000, (long)(poll_ms % 1000) * 1000000L };

	while (!stop_requested) {
		struct tvin_info_s info;
		memset(&info, 0, sizeof(info));
		if (ioctl(fd, TVIN_IOC_G_SIG_INFO, &info) < 0) {
			logf_("vpin: TVIN_IOC_G_SIG_INFO: %s", strerror(errno));
			nanosleep(&nap, NULL);
			continue;
		}
		int stable = info.status == TVIN_SIG_STATUS_STABLE && info.fmt != TVIN_SIG_FMT_NULL;
		{
			int say = present_step(&present, stable, now_s());

			if (say >= 0) {
				int pfd = open(INPUT_PRESENT, O_WRONLY | O_CREAT | O_TRUNC, 0644);	/* write_file is for sysfs: no create */

				if (pfd < 0 || write(pfd, say ? "1\n" : "0\n", 2) != 2)
					logf_("vpin: %s: %s", INPUT_PRESENT, strerror(errno));
				if (pfd >= 0)
					close(pfd);
				if (!say)
					logf_("vpin: no picture on the input for %.0f s: the status says none", PRESENT_LOST_S);
			}
		}
		if (stable) {
			static char kind_said[32];
			char word[32];

			snprintf(word, sizeof(word), "%s %s\n", info.trans_fmt == TVIN_TFMT_2D ? "2d" : "3d",
				 input_colour(info.input_colorimetry));
			if (strcmp(word, kind_said)) {
				int kfd = open(INPUT_KIND, O_WRONLY | O_CREAT | O_TRUNC, 0644);

				if (kfd < 0 || write(kfd, word, strlen(word)) != (ssize_t)strlen(word))
					logf_("vpin: %s: %s", INPUT_KIND, strerror(errno));
				if (kfd >= 0)
					close(kfd);
				snprintf(kind_said, sizeof(kind_said), "%s", word);
			}
		}
		int changed = info.fmt != cur.fmt || info.status != cur.status ||
			      info.cfmt != cur.cfmt || info.signal_type != cur.signal_type ||
			      info.fps != cur.fps;

		/* Settings the capture start reads: a change restarts the capture,
		 * so the output mode is set the proven way, with capture stopped
		 * (its buffers released). */
		{
			static struct fstamp depth_stamp, format_stamp, stereo_stamp, panel_stamp, scaler_stamp;
			static struct fstamp direct_stamp, bypass_stamp;
			static int gpu_was = -1;
			static int ask = -1;		/* what the two files asked for last (logic.h, tx_ask) */
			static int wide_was = -1;	/* the Panel file last read (logic.h, panel_wide) */
			int first = !stereo_stamp.seen;

			/* another Panel: a 2160p output's mode again (3840 <-> 4096) */
			if (file_changed(PANEL, &panel_stamp)) {
				char pn[16] = "";
				int now;

				read_file(PANEL, pn, sizeof(pn));
				now = panel_wide(pn);
				if (now != -1) {
					if (wide_was != -1 && now != wide_was)
						restart_capture |= started;
					wide_was = now;
				}
			}

			/* the other scaler: frames stored the other way */
			if (file_changed(SCALER, &scaler_stamp)) {
				char sc[16] = "";
				int now;

				read_file(SCALER, sc, sizeof(sc));
				now = scaler_gpu(sc);
				if (gpu_was != -1 && now != gpu_was)
					restart_capture |= started;
				gpu_was = now;
			}

			/* a new colour depth or colour format: the mode again */
			if (file_changed(OUT_DEPTH, &depth_stamp) | file_changed(OUT_FORMAT, &format_stamp)) {
				char d[16] = "", f[16] = "";
				int now;

				read_file(OUT_DEPTH, d, sizeof(d));
				read_file(OUT_FORMAT, f, sizeof(f));
				now = tx_ask(d, f);
				if (ask != -1 && now != ask) {
					pending_force = 1;
					restart_capture |= started;
				}
				ask = now;
			}
			/* Source Direct on or off: what a capture's start decides */
			if (file_changed(SOURCE_DIRECT, &direct_stamp) && !first)
				restart_capture |= started;
			if (file_changed(BYPASS, &bypass_stamp) && !first)
				restart_capture |= started;
			/* 3D or 2D: only a packed input cares */
			if (file_changed(STEREO, &stereo_stamp) && !first && started && pic_h > 0 && src_h > pic_h)
				restart_capture = 1;
		}
		/* A rate (23.976 <-> 24) or line count change the receiver's status
		 * does not show (I8): its info once a second while capturing. */
		int watched_lines = 0;
		if (started && now_s() >= next_rate_read) {
			static char rxw[2048];
			next_rate_read = now_s() + 1;
			if (read_file(RX_INFO, rxw, sizeof(rxw)) == 0) {
				int sample = rx_field(rxw, "Frame Rate");
				int lines = rx_field(rxw, "Vactive");
				if (rate_watch_step(&rw, sample, lines)) {
					logf_("vpin: the input's rate or lines changed without a signal change: capture again");
					if (stable && !changed)
						watched_lines = watched_film_lines(&rw, sample, lines);
					restart_capture = 1;
				}
			}
		}
		if (started && (!stable || changed || restart_capture)) {
			describe(restart_capture && stable && !changed ? "restart" : "signal changed", &info);
			early_off(&early);
			if (ioctl(fd, TVIN_IOC_STOP_DEC) < 0)
				logf_("vpin: TVIN_IOC_STOP_DEC: %s", strerror(errno));
			started = 0;
		}
		restart_capture = 0;
		if (!started && stable && now_s() >= next_start) {
			memset(&parm, 0, sizeof(parm));
			parm.index = 0;
			parm.port = (enum tvin_port_e)(TVIN_PORT_HDMI0 + port_num);
			parm.info = info;
			/* The output mode first, then capture: a mode's framebuffer comes
			 * from the CMA pool vdin0's look-ahead buffers fill (~390 MB of
			 * 432). Set after capture started, a 2160p framebuffer (33 MB)
			 * could not be allocated after any trip through a smaller mode,
			 * and the output stayed 1080p (2026-12-06: "no framebuffer for
			 * 2160p24hz: Cannot allocate memory"). Capture is stopped here,
			 * its buffers released. */
			static char rx[2048];
			int vact = 0, rate = 0, interlaced = 0;
			if (read_file(RX_INFO, rx, sizeof(rx)) == 0) {
				interlaced = rx_field(rx, "Interlace") == 1;
				src_w = rx_field(rx, "Hactive");
				if (strstr(rx, "YUV420"))
					src_w *= 2;	/* the receiver counts 4:2:0 at half width */
				vact = src_h = rx_field(rx, "Vactive");
				int r[LOCK_SAMPLES] = { rx_field(rx, "Frame Rate") };
				for (int k = 1; k < LOCK_SAMPLES; k++) {
					char sample[sizeof(rx)];
					struct timespec t50 = { 0, 50 * 1000000L };
					nanosleep(&t50, NULL);
					if (read_file(RX_INFO, sample, sizeof(sample)) == 0) {
						r[k] = rx_field(sample, "Frame Rate");
						/* A partial rate poll must not erase the colour
						 * format used to set up Bypass. */
						int space = rx_field(sample, "Color Space");
						if (space >= 0 && space <= 3 && rx_field(sample, "Color Depth") > 0)
							strcpy(rx, sample);
					}
					if (k >= 2) {
						rate = lock_rate(r, k + 1, watched_lines && watched_lines == vact);
						if (rate > 0 || !vact)
							break;
					}
				}
			} else {
				rx[0] = 0;	/* nothing read: not the input before's */
				src_w = src_h = 0;
			}
			int eye = fp_eye_height(info.fmt, vact);
			cap_fp = eye != 0;
			cap_422 = strstr(rx, "YUV422") != NULL;
			in_space = rx[0] ? rx_field(rx, "Color Space") : -1;
			in_depth = rx[0] ? rx_field(rx, "Color Depth") : 0;
			{
				char by[8] = "";

				read_file(BYPASS, by, sizeof(by));
				bypass = !strncmp(by, "on", 2);
			}
			pic_h = eye ? eye : src_h;
			/* tonemap.ko's bar search: a frame packed frame in its first eye */
			if (access(TONEMAP_EYE, W_OK) == 0) {
				char es[16];

				snprintf(es, sizeof(es), "%d", eye);
				write_file(TONEMAP_EYE, es);
			}
			/* the kind of Dolby Vision, the most of three readings (logic.h) */
			int kind = 0, hdr_on = 0;	/* hdr_on: an HDR10+ or HDR10 picture sent on */
			char direct[32] = "";
			read_file(SOURCE_DIRECT, direct, sizeof(direct));
			cap_hp = direct_has(direct, "hdr10plus");
			hp_at = 0;
			for (int k = 0; k < 3; k++) {
				char hs[64] = "";
				struct timespec t12 = { 0, 12 * 1000000L };
				if (read_file(RX_HDR_STATUS, hs, sizeof(hs)) == 0) {
					if (cap_hp && strcasestr(hs, "hdr10plus"))
						hp_at = now_s();
					if (dv_kind(hs) > kind)
						kind = dv_kind(hs);
					hdr_on = hdr_on || hdr_direct(direct, hs);
				}
				if (kind || k == 2)
					break;
				nanosleep(&t12, NULL);
			}
			{
				static int last_kind;	/* the capture before this one */

				if (lldv_after_standard(kind, last_kind))
					announce_again = 1;
				last_kind = kind;
			}
			/* Bypass sends a picture on as it is stored (logic.h, exact_input):
			 * not a standard Dolby Vision one, whose three bytes the cores that
			 * unpack it take in the order vdin stores them by itself. Stored as
			 * G B R (patch 0034) it went out scrambled (seen 2027-01-01, a
			 * 2160p24 film over an RGB link: luma's top byte where chroma's goes). */
			int exact = exact_input(bypass, kind == 2 && !eye && !interlaced);
			/* A frame packed input is stored 8 bits a component (it is 8 bits:
			 * HDMI 1.4 3D). Left automatic, vdin sometimes stored it 10 bit
			 * full pack with the values wrapped (posterised, false colours;
			 * 2026-12-05, seen in wbcap pictures of the output). Every other
			 * input is left to the driver, which stores HDR and 4:2:2 at 10
			 * bits, the most it can ("vdin not support 12bit now": a 12-bit
			 * input is stored at 10). Until 2026-12-07 this asked for 8 bits
			 * for EVERY input (the test was made with a constant 2205 lines,
			 * which is frame packing whatever the format): HDR10 and Dolby
			 * Vision low latency were tone mapped from 8 bits. */
			write_file("/sys/class/vdin/vdin0/attr", eye ? "color_depth 8" :
				   deep_444(keep_444(exact, in_space, vact, eye, interlaced), in_depth, vact) ?
				   "color_depth 10" : "color_depth 0");
			/* Bypass: RGB and 4:4:4 stored as 4:4:4 (its dest_cfmt 2; 0 0: at
			 * the size it has), else vdin's own rule (logic.h, keep_444) */
			int can = 0, raw, keep;
			{
				char cs[16] = "";

				if (read_file(PASS_CAN, cs, sizeof(cs)) == 0)
					can = atoi(cs);
			}
			/* ... and with a kernel that can tell the display so (patch
			 * 0032), unconverted: vdin with no matrix at all (its debug
			 * switch, any number that is no matrix; it is read at a
			 * capture's start), so RGB stays RGB, full range full and a
			 * small picture's BT.601 colours as they are */
			keep = keep_444(exact, in_space, vact, eye, interlaced);
			raw = raw_input(exact, can, in_space, keep, access(RGB_RAW, W_OK) == 0);
			write_file(VDIN_ATTR, raw ? "manual_change_csc 999" : "manual_change_csc 0");
			if (access(RGB_RAW, W_OK) == 0)
				write_file(RGB_RAW, raw && in_space == 0 ? "1" : "0");
			write_file(VDIN_ATTR, keep ? "conversion 0 0 2" : "conversion");
			{
				/* The GPU scaler: whole frames, not compressed, and no 12-bit
				 * tunnel (it reads plain 10-bit 4:2:2). vdin reads both at a
				 * capture start. Otherwise the device tree's own (0x11:
				 * compression for 2160p; a small copy beside it). Dolby
				 * Vision, low latency or standard, is always stored the
				 * device tree's way: its 12 bits are kept, and the chip
				 * resizes it (logic.h, store_whole). */
				char sc[16] = "";
				int gpu, plain;

				read_file(SCALER, sc, sizeof(sc));
				gpu = store_whole(sc, eye, kind, hdr_on);
				/* ... and a 2160p 4:4:4 picture kept at 10 bits (Bypass): vdin's
				 * compressed frames of one come out a quarter as bright and
				 * green (seen 2026-12-31), stored plain they are right */
				plain = gpu || deep_444(keep_444(exact, in_space, vact, eye, interlaced), in_depth, vact);
				{
					/* vdin decides a capture's compression from the flag it
					 * had BEFORE this start, and takes the new one for the
					 * next (vdin_afbce_mode_init; seen 2026-12-24: back from
					 * the GPU scaler a 2160p input stayed stored whole, with
					 * no small copy, until the capture was started once
					 * more). So after a start that wrote another flag than
					 * the last one, the capture is started again. What the
					 * last start wrote is kept in /run: vdin keeps it across
					 * a restart of this program. */
					static int stored = -1;	/* what the last start wrote; -1: not read yet */

					if (stored < 0) {
						char was[16] = "";

						read_file(STORED, was, sizeof(was));
						stored = scaler_gpu(was);
					}
					if (stored != plain) {
						int sfd = open(STORED, O_WRONLY | O_CREAT | O_TRUNC, 0644);

						/* kept here whether or not the file could be written:
						 * one more start, never one after another */
						stored = plain;
						if (sfd >= 0) {
							if (write(sfd, plain ? "gpu\n" : "hardware\n", plain ? 4 : 9) < 0)
								logf_("vpin: %s: %s", STORED, strerror(errno));
							close(sfd);
						} else {
							logf_("vpin: %s: %s", STORED, strerror(errno));
						}
						start_again = 1;
					}
				}
				write_file(VDIN_ATTR, plain ? "afbce_flag 0" : "afbce_flag 11");
				write_file(VDIN_ATTR, plain ? "double_write 0" : "double_write 1");
				if (access(TUNNEL_422, W_OK) == 0)
					write_file(TUNNEL_422,
						   !gpu && tunnel_422(cap_422, eye, interlaced, src_w, vact) ? "1" : "0");
			}
			cap_tvled = 0;
			if (access(DV_META, W_OK) == 0) {
				cap_tvled = kind == 2 && !eye && !interlaced;
				write_file(DV_META, cap_tvled ? "1" : "0");
			}
			{
				/* Source Direct: such a picture goes out as it came */
				int pass_was = cap_pass;

				cap_pass = pass_dv(cap_tvled, direct_has(direct, "dv"), access(VP_PKT_AGAIN, W_OK) == 0,
						   access(PASS_DV, W_OK) == 0);
				if (access(PASS_DV, W_OK) == 0)
					write_file(PASS_DV, cap_pass ? "1" : "0");
				{	/* write_file is for sysfs: no create */
					const char *word = cap_pass ? "dolby_vision\n" : "none\n";

					/* (a low latency one: said after the output is set, below) */
					int pfd = open(PASSING, O_WRONLY | O_CREAT | O_TRUNC, 0644);

					if (pfd < 0 || write(pfd, word, strlen(word)) != (ssize_t)strlen(word))
						logf_("vpin: %s: %s", PASSING, strerror(errno));
					if (pfd >= 0)
						close(pfd);
				}
				if (cap_pass != pass_was) {
					pending_force = 1;	/* its link, or the settings' again */
					logf_("vpin: Source Direct: %s", cap_pass ?
					      "a standard Dolby Vision input goes out as one (8-bit 4:4:4 link)" :
					      "no longer a Dolby Vision picture passed on");
				}
			}
			if (ipt_mode(cap_tvled, cap_pass) != ipt_on) {
				/* also at the first start (-1), whatever the input: a run
				 * before this one that did not end by itself left it on */
				int was = ipt_on;

				ipt_apply(ipt_mode(cap_tvled, cap_pass));
				if (cap_tvled || was >= 1)
					logf_("vpin: Dolby Vision: %s", cap_pass ?
					      "a standard (TV-led) input: its picture passed on as I P T" : cap_tvled ?
					      "a standard (TV-led) input: its picture read as I P T" :
					      "no longer a standard input: the HDR block's own matrices");
			}
			if (eye)
				logf_("vpin: 3D: frame packed input, %d lines an eye", eye);
			out_h = eye ? eye : out_height(vact, interlaced);	/* src_h stays the field */
			out_rate = rate;
			int force = set_3d(eye, out_h > 0 ? rate : 0, match) | pending_force;
			pending_force = 0;
			if (bypass_key(bypass, in_space, in_depth) != bypass_set) {
				bypass_set = bypass_key(bypass, in_space, in_depth);
				force = 1;	/* another colour format out */
				if (bypass)
					logf_("vpin: Bypass: the output is the input's own (colour space %d, %d bits)",
					      in_space, in_depth);
			}
			if (match && force && (out_h <= 0 || out_rate <= 0)) {
				pending_force = 1;	/* nothing read to set a mode by: owed to the next start */
			} else if (match && match_output(out_h, out_rate, force) < 0 && force) {
				pending_force = 1;	/* not set: the next start tries again */
				if (out_3d == 1) {
					/* the 3D switch is not left on a plain mode: the left
					 * eye in 2D, the 3D switch tried again at the next start */
					write_file(TX_CONFIG, "3doff");
					out_3d = -1;
					fp_eye = fp_gap = 0;
					logf_("vpin: 3D: the frame packed mode could not be set; 2D (left eye)");
				}
			}
			{
				/* what the display's packets say (tonemap.ko): the colour
				 * format, and a low latency Dolby Vision input's own packet */
				char t[16];
				int ll_was = cap_ll;
				int cs = told_cs(out_cs, raw && in_space == 0);

				cap_ll = pass_lldv(kind, direct_has(direct, "lldv"), cs, can) && access(PASS_LL, W_OK) == 0;
				snprintf(t, sizeof(t), "%d", cs);
				if (access(PASS_CS, W_OK) == 0)
					write_file(PASS_CS, t);
				if (access(PASS_LL, W_OK) == 0)
					write_file(PASS_LL, cap_ll ? "1" : "0");
				if (cap_ll || ll_was) {
					const char *word = cap_ll ? "dolby_vision_ll\n" : cap_pass ? "dolby_vision\n" : "none\n";
					int pfd = open(PASSING, O_WRONLY | O_CREAT | O_TRUNC, 0644);

					if (pfd < 0 || write(pfd, word, strlen(word)) != (ssize_t)strlen(word))
						logf_("vpin: %s: %s", PASSING, strerror(errno));
					if (pfd >= 0)
						close(pfd);
				}
				if (cap_ll != ll_was)
					logf_("vpin: Source Direct: %s", cap_ll ?
					      "a low latency Dolby Vision input goes out as one" :
					      "no longer a low latency Dolby Vision picture passed on");
			}
			early_off(&early);
			if (ioctl(fd, TVIN_IOC_START_DEC, &parm) < 0) {
				logf_("vpin: TVIN_IOC_START_DEC: %s", strerror(errno));
				/* Refused when the receiver lost the signal again just
				 * after it was read stable (an HDR to SDR change: two
				 * restarts in 0.5 s, measured 2026-12-18): tried again
				 * in 0.2 s, 5 times (with 2 s there the picture was
				 * gone 2.9 s), then every 2 s, and after 15 an exit, so
				 * systemd opens the device again */
				next_start = now_s() + (start_fails < 5 ? 0.2 : 2);
				if (++start_fails >= 15) {
					logf_("vpin: capture does not start; exiting");
					break;
				}
			} else {
				started = 1;
				start_fails = 0;
				if (announce_again) {	/* logic.h, lldv_after_standard */
					announce_again = 0;
					logf_("vpin: Dolby Vision: low latency straight after standard: the input announced again (the picture arrives with its colours as one otherwise)");
					reannounce(port_num);
				}
				if (start_again) {	/* the storage vdin was just told takes this second start */
					start_again = 0;
					restart_capture = 1;
					logf_("vpin: frames stored another way from the next start: capture again");
				}
				rate_watch_start(&rw, rate, vact);
				describe("capturing", &info);
				{
					struct tvin_buf_info_s bi;
					char text[16];
					int bfd;

					memset(&bi, 0, sizeof(bi));
					if (ioctl(fd, TVIN_IOC_G_BUF_INFO, &bi) < 0)
						logf_("vpin: TVIN_IOC_G_BUF_INFO: %s", strerror(errno));
					snprintf(text, sizeof(text), "%u\n", bi.buf_count);	/* 0: not known */
					bfd = open(VDIN_BUFFERS, O_WRONLY | O_CREAT | O_TRUNC, 0644);
					if (bfd < 0 || write(bfd, text, strlen(text)) != (ssize_t)strlen(text))
						logf_("vpin: %s: %s", VDIN_BUFFERS, strerror(errno));
					if (bfd >= 0)
						close(bfd);
					logf_("vpin: vdin0 has %u buffers", bi.buf_count);
				}
				apply_geometry(1);	/* the input or output may have a new size */
				apply_placements(1);
			}
		} else if (!started && changed &&
			   waiting_say(info.fmt != cur.fmt || info.cfmt != cur.cfmt || info.signal_type != cur.signal_type ||
				       info.fps != cur.fps, unlocked(cur.status), unlocked(info.status))) {
			describe("waiting", &info);
		}
		switch (fp422_step(&f422, started, cap_fp, cap_422, now_s())) {
		case 1:
			{
				int ffd = open(FP422_FLAG, O_WRONLY | O_CREAT | O_TRUNC, 0644);	/* write_file is for sysfs: no create */
				if (ffd < 0 || write(ffd, "1\n", 2) != 2)
					logf_("vpin: %s: %s", FP422_FLAG, strerror(errno));
				if (ffd >= 0)
					close(ffd);
			}
			logf_("vpin: 3D arrives as 4:2:2 (its colours do not survive the receiver): "
			      "4:2:2 withdrawn from the input's EDID, the source sends 4:4:4");
			break;
		case -1:
			unlink(FP422_FLAG);
			logf_("vpin: 2D again: 4:2:2 back in the input's EDID");
			break;
		}
		/* a standard Dolby Vision picture that arrives damaged (logic.h) */
		{
			unsigned long ok = 0, bad = 0, run = 0;
			static char st[128];

			if (started && cap_tvled && read_file(DV_META_STATE, st, sizeof(st)) == 0)
				sscanf(st, "ok %lu bad %lu run %lu", &ok, &bad, &run);
			if (ok > 0) {
				static double next_matrices;

				if (now_s() >= next_matrices) {		/* once a second */
					next_matrices = now_s() + 1;
					ipt_from_picture();
				}
			}
			switch (dvfix_step(&dvf, started, cap_tvled, ok, bad, now_s())) {
			case DVFIX_REANNOUNCE:
				logf_("vpin: Dolby Vision: %lu frames and none with its metadata whole (the source "
				      "damages the picture); re-announcing the input (try %d of %d)",
				      bad, dvf.tries, DVFIX_TRIES);
				reannounce(port_num);
				break;
			case DVFIX_GAVE_UP:
				logf_("vpin: Dolby Vision: the picture still arrives damaged after %d re-announces; left as it is",
				      DVFIX_TRIES);
				break;
			case DVFIX_GOOD:
				logf_("vpin: Dolby Vision: the picture arrives whole after the re-announce");
				break;
			}
			int say = dv_word(started, cap_tvled, ok, run, dvf.gave_up);
			if (say != dv_said) {
				if (say == 3)
					logf_("vpin: Dolby Vision: no metadata for %lu frames (the source has stopped sending it); "
					      "the last read stays in use", run);
				else if (say == 1 && dv_said == 3)
					logf_("vpin: Dolby Vision: metadata again");
				if (say) {
					int sfd = open(DV_PICTURE, O_WRONLY | O_CREAT | O_TRUNC, 0644);
					const char *w = say == 1 ? "ok\n" : say == 2 ? "damaged\n" : "no_metadata\n";
					if (sfd < 0 || write(sfd, w, strlen(w)) != (ssize_t)strlen(w))
						logf_("vpin: %s: %s", DV_PICTURE, strerror(errno));
					if (sfd >= 0)
						close(sfd);
				} else {
					unlink(DV_PICTURE);
				}
				dv_said = say;
			}
			{	/* the video layer's own check of the metadata (logic.h) */
				static double next_mask;
				static char mt[32];

				if (now_s() >= next_mask && read_file(DV_DBG_MASK, mt, sizeof(mt)) == 0) {
					unsigned int was = (unsigned int)strtoul(mt, NULL, 0);
					unsigned int want = dv_crc_mask(was, started, cap_tvled);

					next_mask = now_s() + 0.5;
					if (want != was) {
						snprintf(mt, sizeof(mt), "%u", want);
						write_file(DV_DBG_MASK, mt);
						logf_("vpin: Dolby Vision: the video layer's metadata check %s",
						      want & DV_CRC_FORCE_TRUE ? "off (the box reads it itself)" : "on");
					}
				}
			}
		}
		/* relock: a source drives the link but the receiver does not lock */
		if (!started && now_s() >= next_clock_read) {	/* its clock once a second */
			static char rxc[2048];
			next_clock_read = now_s() + 1;
			clock_hz = read_file(RX_INFO, rxc, sizeof(rxc)) == 0 ? rx_field(rxc, "TMDS clock") : 0;
		}
		{
			double t = now_s(), since = rl.since;
			if (relock_step(&rl, started, stable, clock_hz, t, relock_s)) {
				logf_("vpin: relock: input %s with a %d MHz link for %.0f s; re-announcing it (try %d)",
				      status_str(info.status), clock_hz / 1000000, t - (since ? since : t), rl.tries);
				reannounce(port_num);
			}
		}
		{
			static struct fstamp geo_stamp;

			if (file_changed(GEOMETRY, &geo_stamp))
				apply_geometry(0);
		}
		{
			static struct fstamp place_stamp;
			static int place_3d = -1;

			if (file_changed(PLACEMENTS, &place_stamp) || out_3d != place_3d) {
				place_3d = out_3d;
				apply_placements(0);
			}
		}
		if (phy_again_at > 0 && now_s() >= phy_again_at) {
			write_file(TX_PHY, "1");
			phy_again_at = 0;
			logf_("vpin: output: HDMI phy set up again (3 s after leaving 3D)");
		}
		if (access(WB_REQUEST, F_OK) == 0)
			writeback_capture();
		{
			char la[16];
			/* no hold module, or its depth unread: as if frames were held */
			int depth = read_file(HOLD_LOOKAHEAD, la, sizeof(la)) == 0 ? atoi(la) : 1;

			if (started && cap_hp && now_s() >= next_hp) {
				char hs[64] = "";

				next_hp = now_s() + 0.5;
				if (read_file(RX_HDR_STATUS, hs, sizeof(hs)) == 0 && strcasestr(hs, "hdr10plus"))
					hp_at = now_s();
			}
			if (whole_frames(cap_pass, hp_at, now_s()))
				depth = depth ? depth : 1;	/* never early: each frame with its own metadata */

			switch (early_step(&early, started, depth)) {
			case 1:
				write_file(VDIN_ATTR, "skip_vf_num 0");
				write_file(GAME_SWITCH_FRAMES, "2147483647");
				game_mode(fd, 1);
				write_file(HOLD_EARLY, "1");
				logf_("vpin: no look-ahead: every frame shown as it arrives");
				break;
			case -2:
				write_file(HOLD_EARLY, "0");
				write_file(VDIN_ATTR, "game_mode 0");	/* its ioctl is not heard while forced */
				if (started)
					write_file(VDIN_ATTR, "skip_vf_num 1");
				logf_("vpin: frames held again: vdin's check of each frame back");
				break;
			case -1:
				write_file(HOLD_EARLY, "0");
				game_mode(fd, 0);
				if (started)
					write_file(VDIN_ATTR, "skip_vf_num 1");
				logf_("vpin: frames held again: vdin's check of each frame back");
				break;
			}
			if (early.on) {
				char ls[32];

				switch (early_ahead(&early, read_file(LOCK_STATE, ls, sizeof(ls)) == 0 &&
						    !strncmp(ls, "locked", 6))) {
				case 1:
					write_file(HOLD_EARLY, "2");
					write_file(VDIN_ATTR, "game_mode 5");
					logf_("vpin: no look-ahead, the output's clock held: every frame shown as it is captured");
					break;
				case -1:
					write_file(VDIN_ATTR, "game_mode 0");
					game_mode(fd, 1);
					write_file(HOLD_EARLY, "1");
					logf_("vpin: the output's clock not held: every frame shown when it is whole");
					break;
				}
			}
		}
		cur = info;
		osd_wait(poll_ms);
	}

	early_off(&early);
	if (started && ioctl(fd, TVIN_IOC_STOP_DEC) < 0)
		logf_("vpin: TVIN_IOC_STOP_DEC: %s", strerror(errno));
	if (ipt_on >= 1)
		ipt_apply(0);		/* not left for whatever is captured next */
	if (cap_pass && access(PASS_DV, W_OK) == 0)
		write_file(PASS_DV, "0");
	if (cap_ll && access(PASS_LL, W_OK) == 0)
		write_file(PASS_LL, "0");
	write_file(VDIN_ATTR, "manual_change_csc 0");
	if (access(RGB_RAW, W_OK) == 0)
		write_file(RGB_RAW, "0");
	unlink(PASSING);
	if (ioctl(fd, TVIN_IOC_CLOSE) < 0)
		logf_("vpin: TVIN_IOC_CLOSE: %s", strerror(errno));
	close(fd);
	logf_("vpin: closed");
	return start_fails >= 10 ? 1 : 0;
}
