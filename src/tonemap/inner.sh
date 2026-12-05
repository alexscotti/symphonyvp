#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-or-later
# inner.sh - runs in the kernel build container (see build).
set -euo pipefail
. /repo/image/pins.env
K=/k/kbuild-$LINUX_AMLOGIC-$COMMON_DRIVERS
[ -s "$K/Module.symvers" ] || { echo "tonemap: no built kernel tree; run src/kernel/build first" >&2; exit 1; }
rm -rf /tmp/m && mkdir /tmp/m && cp /repo/src/tonemap/*.c /repo/src/tonemap/*.h /repo/src/tonemap/Kbuild /tmp/m/
make -s -C "$K" ARCH=arm64 LLVM=1 M=/tmp/m modules
cp /tmp/m/tonemap.ko /out/tonemap.ko
# The release kernel's modules all carry this vermagic.
v=$(modinfo -F vermagic /out/tonemap.ko)
[ "$v" = "$(cat /repo/src/kernel/official/vermagic)" ] || { echo "tonemap: vermagic '$v', the release's modules have '$(cat /repo/src/kernel/official/vermagic)'" >&2; exit 1; }
modinfo /out/tonemap.ko | grep -E "vermagic|parm"
