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
make -s -C "$K" ARCH=arm64 LLVM=1 M=/tmp/m modules
cp /tmp/m/meson_gxbb_wdt.ko /out/meson_gxbb_wdt.ko
v=$(modinfo -F vermagic /out/meson_gxbb_wdt.ko)
[ "$v" = "$(cat /repo/src/kernel/official/vermagic)" ] || { echo "wdt: vermagic '$v', the release's modules have '$(cat /repo/src/kernel/official/vermagic)'" >&2; exit 1; }
modinfo /out/meson_gxbb_wdt.ko | grep -E "vermagic|alias|parm"
