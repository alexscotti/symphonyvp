# SymphonyVP

An open HDR video processor for the Fire TV Cube 3rd gen (Amlogic T7 /
POP1-G): HDMI in, tone mapped, HDMI out. It takes HDR10, HDR10+ and Dolby
Vision, both standard (TV-led) and low latency, and maps every frame to your
display, as SDR or HDR10, with libplacebo's tone curves and an optional
look-ahead of up to 24 frames. Where the film carries its own metadata, that is used: Dolby
Vision's per-shot metadata and the colourist's trims, HDR10+'s per-scene
peak and tone curve. HDCP 1.4 and 2.2 on the input and the output (the
Cube's own keys), so copy-protected sources such as Blu-ray and 4K Blu-ray
players and streaming devices work through it.

This repository holds the processor and its image.

- [Releases](https://github.com/alexscotti/symphonyvp/releases): the USB stick image and update files
- [Installing](docs/install.md)
- [User guide](docs/user-guide.md)
- [Tuning the tone mapping to taste](docs/tuning.md)
- [Tone mapping, end to end](docs/tone-mapping.md)
- [API](docs/api.md)

## The image (`image/`)

    image/build [--version <v>] [--channel <0-9>] [--storage-mb <n>]
                [--extra-flash <dir>] [--symphony-tar <file>] [--authorized-keys <file>]
                [--kernel ours|official] [--ssh]

One command, its own Docker container (`symphonyvp-build`) and its own build
directory (`~/symphonyvp-build`, or `$SYMPHONYVP_BUILD`). It does not
use or touch any other CoreELEC build.

- **SYSTEM:** the official CoreELEC release in `image/pins.env` (22.0 RC1),
  unchanged, verified by sha256.
- **Kernel:** ours, built by `src/kernel/build` from that release's own
  sources and config (see below), in the release's `kernel.img` in place of
  its kernel (same initramfs and header; `image/bootimg.py`).
  `--kernel official` puts the release's `kernel.img` in instead.
- **Device tree:** built from that release's own source pins (common_drivers,
  linux-amlogic) with `image/patches/common_drivers/*.patch` applied: the
  Cube's HDMI input (port A) and capture nodes. The build first checks that the
  unpatched source reproduces the official Cube dtb exactly.
- **Boot partition:** FAT32 with 8KB clusters (the Cube's bootloader cannot
  read a 1.5GB FAT16 with 32KB clusters), A/B slots: `kernel_A.img` +
  `SYSTEM_A`, `slot.ini`, our `cfgload` (falls back to the other slot when the
  chosen one has no kernel). SSH only with `--ssh` (off in a public build).
- **Storage partition:** sized at image time (no first-boot resize), seeded
  with the hostname `symphony-vp-<channel>`, the channel, ssh keys, and an
  optional extension tarball (`--symphony-tar`, unpacked into `/storage`,
  its `units/*.service` enabled). An extension with a main page of its own
  puts that page's port in `.symphony/current/share/home_port`: the box's `/`
  then goes there while it answers, and this web UI stays at `/index.html`.

Output in `<build>/output/`: `symphonyvp-cube-<version>-usb.img.gz` (write it
to a USB stick with Etcher, validation on) and `symphonyvp-cube-<version>-slot/`
(a slot bundle for network updates).

Booting the stick needs the Cube's unlocked bootloader (XDA: Pro-me3us,
[[UNLOCK/MAGISK/TWRP] FireTV 3rd gen Cube (gazelle)](https://xdaforums.com/t/unlock-magisk-twrp-firetv-3nd-gen-cube-gazelle-ps7718.4800530/)); it boots USB on every
power-on, or `reboot rescueparty` from Fire OS.

## Network updates (`tools/vpdeploy`)

    tools/vpdeploy status  <host>
    tools/vpdeploy install <host> <slot-bundle-dir> [--dtb] [--symphony-tar <file>]
    tools/vpdeploy goback  <host>

`install` writes the slot that is not running, checks it by md5 on the box,
switches `slot.ini` and reboots, then confirms the box came back on that slot
and version. The running slot is never touched.

## The tone curve (`src/tonemap/`, `src/vpd/`)

`tonemap.ko` fills the kernel's HDR->SDR algorithm hook
(`tmo_fw_param_get()->pre_hdr10_tmo_alg`, NULL in open CoreELEC). Every frame
the kernel hands it the 128-bin max(R,G,B) histogram and it fills the
149-point output gain LUT the HDR2 block applies. It passes both through
`/dev/symphonyvp_tm` (`src/tonemap/tonemap_uapi.h`, which also documents the
LUT and histogram formats): read one frame's histogram, write the next
curve. With no curve written for 2 s it uses its fixed curve
(`/sys/module/tonemap/parameters/lut`). Stats: `frames`, `pixels`,
`peak_bin`, `curves`, `source` (0 fixed, 1 daemon).

`vpd` is the curve daemon: per frame it takes a percentile peak from the
histogram, smooths it (exponential, reset on scene changes, like
libplacebo's peak detection) and writes libplacebo's tone curve (`--curve`,
default spline) for `--display-peak` nits as white. The gain LUT tops out at
64x on a 10000-nit scale, so with the kernel's SDR output curve white cannot
sit below ~157 nits; below that vpd writes its own output curve into
`oe_y_lut_sdr`, with white at 157 / display peak of its input, and has the
kernel load it at the next frame (`vp_oe_seq`, kernel patch 0004): white can
go down to 20 nits.

The kernel applies the hook while
`/sys/module/aml_media/parameters/hdr10_tm_sel` is 2 (its default once a
hook is present). `symphonyvp-tonemap` loads the module and sets 2 (ours);
`symphonyvp-vpd` runs vpd. `echo 1 > .../hdr10_tm_sel` switches to the
kernel's own dynamic curve.

`src/tonemap/build` builds the module against the kernel tree
`src/kernel/build` made and its Module.symvers.

## The hardware watchdog and crash logs (`src/wdt/`)

The SoC's watchdog restarts the box when systemd (PID 1) has not pinged it
for 150 s. The release kernel leaves its driver out (and our kernel keeps the
release's config), so `src/wdt/build` builds the vendor driver from the
release's own common_drivers as `meson_gxbb_wdt.ko` (platform driver name
`symphonyvp-wdt`; the kernel's built-in mainline driver holds the stock name
and does not match the Cube). The module always leaves the watchdog to
userspace (the device tree, which asks for the kernel to feed it, stays the
release's, so web page updates install); `symphonyvp-watchdog` loads the module and sets systemd's
`RuntimeWatchdogSec` over D-Bus (SYSTEM is the release's). The hardware's own
timeout is at most 65 s; the kernel's watchdog thread pings it in between
while PID 1 is alive. `systemctl stop symphonyvp-watchdog` turns it off.

A watchdog reset records nothing, so the same unit has the kernel panic first
on what it can see (a panic writes the log and stack traces to the crash
store, pstore/ramoops, and restarts after 5 s): a soft lockup (20 s), an RCU
stall (21 s), a task blocked in the kernel (`hung_task_timeout_secs` 60, so
60-120 s). A stuck service on a live kernel and PID 1 is not caught. The
blocked-task panic is off while a web page update is received and installed
(`vpupdate.py`): a slow stick can block the kernel's writeback that long.

`symphonyvp-logs` (`vplogs`, early in boot) keeps what a restart loses:
- the journal on the stick (`/storage/.cache/log/journal`, 64 MB, written
  every 10 s): `journalctl --list-boots`, `journalctl -b -1`;
- after a restart that was not `normal`, or when a panic left a record, the
  crash store in `/storage/.vp-crash/<n>-<reason>/` (`dmesg-ramoops-*` holds
  the panic, `README` the boot ids; the newest 20 are kept);
- `/storage/.vp-crash/boots.log`: each boot's id and `vp_reboot_mode`
  (`normal`, `kernel_panic`, `watchdog_reboot`, `cold_boot`).

vpapi shows the newest saved restart until someone dismisses it: a notice on
every page of the web page, a page and a row in the on-screen menu, and
`restart` in `/api/status` (`GET /api/restart`, `POST /api/restart/dismiss`).
Both ask for the support bundle, which carries the saved restarts and the
journal of the boot each one ended, to be emailed to `SUPPORT_EMAIL`
(src/vpapi/vpapi.py). A power-on (`cold_boot`) is not saved.

Measured 2026-12-14: a process holding `/dev/watchdog0` without pinging reset
the box 161 s later (`watchdog_reboot`, own slot); `echo c >
/proc/sysrq-trigger` left `0001-kernel_panic/dmesg-ramoops-0` with the panic
and its call trace, and `journalctl -b -1` up to a few seconds before it. Not
yet seen: a hung-task or RCU-stall panic.

## The kernel (`src/kernel/`)

`src/kernel/build` builds the kernel the way CoreELEC's recipe for the
release does (`projects/Amlogic-ce/packages/linux/package.mk` at the tag):
linux-amlogic + common_drivers at the pins, the device's patch
(`linux-04-xpadneo.patch`), the release's config with
`@DISTRONAME@=CoreELEC`, CoreELEC's Makefile edits, `gpio_data.h` from bl30
at its pin, an empty `.scmversion` (the release is plain `5.15.196`, so the
release's modules in SYSTEM load), `Image.lzo`; then our
`image/patches/kernel/*.patch` (applied in order, reverted and reapplied when
they change). The tree is kept in the docker volume `symphonyvp-kernel` and
built incrementally (about 10 minutes the first time). Output in
`<build>/kernel/`.

The build checks the result against the release kernel, read from a running
Cube (`src/kernel/official/`): the config must equal its `/proc/config.gz`
except for the lines describing the toolchain, every exported symbol and
modversions checksum must equal its `Module.symvers` (`tools/ksymvers
<host>`), the release string must be `5.15.196` and the Image must carry the
release modules' vermagic. Regenerate those files for a new release.

Our patches: `0001-force-sdr-out-bt2020-container.patch` adds
`/sys/module/aml_media/parameters/force_sdr_out` (0 stock, 1 HDR video
tone mapped to SDR in a BT.2020 container: BT.2020 primaries kept, BT.2020
output matrix, AVI colorimetry BT.2020, no DRM infoframe, whatever the
display accepts; 2 the same forced SDR as BT.709). The patch's header
describes it; vpapi's `output_mode` setting writes it.
`0031-sdr-into-the-output-format.patch` adds `vp_sdr_map`, which sends SDR
video in that format too (`sdr_input`; curves from `src/vpapi/sdrmap.py`).

The one difference is the compiler: CoreELEC builds with Android's clang
17.0.2, we with Debian bookworm's clang 16.0.6 (`src/kernel/Dockerfile`).
`src/vpd/build` builds libplacebo at the pin in `image/pins.env` (shared,
CPU only, docker volume `symphonyvp-placebo`) and vpd against it.
`src/vpaudio/build` builds vpaudio, which carries the HDMI input's sound to
the output with the picture's delay (ALSA: the capture device that device
tree patch 0003 brings back, to the transmitter's playback devices).

## Licence

SymphonyVP is free software under the GNU General Public License, version 2
or (at your option) any later version: see [LICENSE](LICENSE). You may use,
change and share it, including commercially; if you distribute it, changed or
not, you must make its source available under the same licence.

- `src/vpapi/edidjson/` is a Python port of edid-decode and keeps edid-decode's
  MIT licence ([its LICENSE](src/vpapi/edidjson/LICENSE)).
- `src/vpin/include/amlogic/` are Linux kernel interface headers
  (GPL-2.0 WITH Linux-syscall-note).
- `image/patches/` change the Linux kernel and its Amlogic drivers, and are
  under the kernel's GPL-2.0.
- The image also contains CoreELEC (GPL-2.0 and other free licences) and
  libplacebo (LGPL-2.1-or-later), each under its own licence; their sources
  are those of the pinned releases in `image/pins.env`.
- The image also contains the fonts Noto Sans CJK SC and JP (SIL Open Font
  License 1.1, the licence text beside them in `.vp/fonts/OFL.txt`), from
  the release pinned in `image/pins.env`.
