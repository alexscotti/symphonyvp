#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-or-later
# inner.sh - runs in the kernel build container (see build).
set -euo pipefail
. /repo/image/pins.env
K=/k/kbuild-$LINUX_AMLOGIC-$COMMON_DRIVERS
[ -s "$K/Module.symvers" ] || { echo "wdt: no built kernel tree; run src/kernel/build first" >&2; exit 1; }
rm -rf /tmp/m && mkdir /tmp/m && cp /repo/src/wdt/Kbuild /tmp/m/
# The kernel's built-in mainline driver already has the platform driver name
# meson-gxbb-wdt (it does not match the Cube's meson-sc2-wdt node, and sets
# the GXBB reset bit), so this one registers under its own name.
n='.name = "meson-gxbb-wdt",'
[ "$(grep -cF "$n" "$K/common_drivers/drivers/watchdog/meson_gxbb_wdt.c")" = 1 ] || { echo "wdt: driver name not found once" >&2; exit 1; }
sed 's/\.name = "meson-gxbb-wdt",/.name = "symphonyvp-wdt",/' "$K/common_drivers/drivers/watchdog/meson_gxbb_wdt.c" > /tmp/m/meson_gxbb_wdt.c
# Userspace (systemd, symphonyvp-watchdog.service) always feeds it, whatever
# the device tree's amlogic,feed_watchdog_mode says (the Cube's says 1, the
# kernel). The device tree stays the release's own, so an update from the web
# page installs (vpupdate refuses a device tree change).
python3 - /tmp/m/meson_gxbb_wdt.c <<'PY'
import sys
p = sys.argv[1]; s = open(p).read()
old = "\tif (ret)\n\t\tdata->feed_watchdog_mode = 1;\n"
assert s.count(old) == 1, 'wdt: feed mode default not found once'
open(p, 'w').write(s.replace(old, old + "\tdata->feed_watchdog_mode = 0;\t/* SymphonyVP: userspace feeds it */\n"))
PY
make -s -C "$K" ARCH=arm64 LLVM=1 M=/tmp/m modules
cp /tmp/m/meson_gxbb_wdt.ko /out/meson_gxbb_wdt.ko
v=$(modinfo -F vermagic /out/meson_gxbb_wdt.ko)
[ "$v" = "$(cat /repo/src/kernel/official/vermagic)" ] || { echo "wdt: vermagic '$v', the release's modules have '$(cat /repo/src/kernel/official/vermagic)'" >&2; exit 1; }
modinfo /out/meson_gxbb_wdt.ko | grep -E "vermagic|alias|parm"
