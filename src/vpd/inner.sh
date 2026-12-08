#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-or-later
# inner.sh - runs in symphonyvp-userbuild (see build).
set -euo pipefail
. /repo/image/pins.env
P=/p/libplacebo-$LIBPLACEBO_COMMIT
if [ ! -f "$P/.built" ]; then
  rm -rf "$P" && git -c advice.detachedHead=false clone -q --depth 1 --branch "$LIBPLACEBO_TAG" --recurse-submodules --shallow-submodules \
    https://code.videolan.org/videolan/libplacebo.git "$P/src"
  [ "$(git -C "$P/src" rev-parse HEAD)" = "$LIBPLACEBO_COMMIT" ] || { echo "inner: $LIBPLACEBO_TAG is not $LIBPLACEBO_COMMIT" >&2; exit 1; }
  meson setup "$P/build" "$P/src" --prefix="$P/install" --libdir=lib --buildtype=release \
    -Ddefault_library=shared -Dvulkan=disabled -Dopengl=disabled -Dd3d11=disabled \
    -Dglslang=disabled -Dshaderc=disabled -Dlcms=disabled -Ddovi=disabled -Dlibdovi=disabled \
    -Dunwind=disabled -Dxxhash=disabled -Ddemos=false -Dtests=false >/dev/null
  ninja -C "$P/build" >/dev/null && ninja -C "$P/build" install >/dev/null
  touch "$P/.built"
fi
mkdir -p /out/bin /out/lib
gcc -O2 -Wall -Wextra -o /out/bin/vpd /repo/src/vpd/vpd.c -I"$P/install/include" -L"$P/install/lib" \
  -lplacebo -lm -pthread -Wl,-rpath,'$ORIGIN/../lib'
so=$(readelf -d "$P/install/lib/libplacebo.so" | sed -n 's/.*SONAME.*\[\(.*\)\]/\1/p')
cp -L "$P/install/lib/libplacebo.so" "/out/lib/$so"
echo "vpd built; libplacebo $LIBPLACEBO_TAG as $so"; readelf -d /out/bin/vpd | grep -E "NEEDED|RUNPATH"
