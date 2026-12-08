// SPDX-License-Identifier: GPL-2.0-or-later
/*
 * wbcap.c - a picture of the box's own output (part of tonemap.ko), for
 * checking it without a capture device.
 *
 * vdin1 records a point of the video pipeline into a buffer the caller
 * supplies as a dma-buf (contiguous, e.g. from /dev/dma_heap/heap-gfx), RGB
 * 8 bits a component, 3 bytes a pixel:
 *
 *   echo "<fd> <width> <height> <point>" > /sys/module/tonemap/parameters/wb_capture
 *
 * written by the process that holds the fd. point: vpp (video and graphics
 * composed: what the HDMI encoder gets) or vd1 (the video layer alone).
 * vdin_capture_picture() runs vdin1 for 50 ms (vdin's debug_sleep_time) and
 * stops it. vdin1's canvases are shared with vdin0 on this box (kernel patch
 * 0005): a capture can leave vdin0's picture posterised (wrong colours, few
 * levels), sometimes past a capture restart (measured 2026-12-05: 1 run in
 * ~10 after captures; none after a reboot). A debugging tool: reboot after.
 *
 *   /sys/module/tonemap/parameters/wb_capture   reads back the last result
 */
#include <linux/dma-buf.h>
#include <linux/kernel.h>
#include <linux/module.h>
#include <linux/moduleparam.h>
#include <linux/amlogic/media/frame_provider/tvin/tvin_v4l2.h>

static char wb_result[96] = "none";

static int wb_set(const char *val, const struct kernel_param *kp)
{
	int fd, w, h, ret;
	char point[8] = "vpp";
	struct dma_buf *buf;
	struct vdin_parm_s p;

	if (sscanf(val, "%d %d %d %7s", &fd, &w, &h, point) < 3 || w <= 0 || h <= 0)
		return -EINVAL;
	buf = dma_buf_get(fd);
	if (IS_ERR(buf)) {
		scnprintf(wb_result, sizeof(wb_result), "bad fd %d", fd);
		return PTR_ERR(buf);
	}
	if (buf->size < (size_t)w * h * 3) {
		size_t size = buf->size;	/* not to be read once the reference is dropped */

		dma_buf_put(buf);
		scnprintf(wb_result, sizeof(wb_result), "buffer %zu < %d", size, w * h * 3);
		return -EINVAL;
	}
	memset(&p, 0, sizeof(p));
	p.port = strcmp(point, "vd1") ? TVIN_PORT_VIU1_WB0_VPP : TVIN_PORT_VIU1_WB0_VD1;
	p.fmt = TVIN_SIG_FMT_MAX;	/* a size of our own: from h/v_active */
	p.scan_mode = TVIN_SCAN_MODE_PROGRESSIVE;
	p.h_active = w;
	p.v_active = h;
	p.dest_h_active = w;
	p.dest_v_active = h;
	p.frame_rate = 60;
	p.cfmt = (enum tvin_color_fmt_e)TVIN_PIXEL_RGB444;
	p.dfmt = (enum tvin_color_fmt_e)TVIN_PIXEL_RGB444;
	/* takes the reference, except -1: no vdin1, returned before anything */
	ret = vdin_capture_picture(&p, buf);
	if (ret < 0)
		dma_buf_put(buf);
	scnprintf(wb_result, sizeof(wb_result), "%s %dx%d: %d", point, w, h, ret);
	return ret < 0 ? -EIO : 0;
}

static int wb_get(char *buffer, const struct kernel_param *kp)
{
	return scnprintf(buffer, PAGE_SIZE, "%s\n", wb_result);
}

static const struct kernel_param_ops wb_ops = { .set = wb_set, .get = wb_get };
module_param_cb(wb_capture, &wb_ops, NULL, 0644);
MODULE_PARM_DESC(wb_capture, "\"<dma-buf fd> <w> <h> [vpp|vd1]\": a picture of the output (vdin1)");
