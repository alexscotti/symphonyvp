#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-or-later
# inner.sh - runs in the kernel build container (see build).
#   /repo  this repository (read-only)   /k  the docker volume   /out  <build>/kernel
#
# Follows CoreELEC's own recipe for the release
# (projects/Amlogic-ce/packages/linux/package.mk at $COREELEC_TAG):
#   post_unpack      common_drivers into linux/common_drivers, empty .scmversion
#                    (the release is plain 5.15.196), common_drivers/.scmversion
#   patches          the device's linux patches (Amlogic-no: linux-04-xpadneo.patch)
#   post_patch       the config with @DISTRONAME@=CoreELEC, the Makefile edits
#   pre_make_target  gpio_data.h from bl30's gpio-data.h files, oldconfig
#   make_target      KERNEL_TARGET=Image.lzo (dtbs and modules are not ours:
#                    the device tree is built by image/inner.sh, the modules
#                    come with the release's SYSTEM)
# then applies image/patches/kernel/*.patch (ours) and checks the result
# against the release kernel (src/kernel/official/).
set -euo pipefail
. /repo/image/pins.env
K=/k/kbuild-$LINUX_AMLOGIC-$COMMON_DRIVERS
OFF=/repo/src/kernel/official
RAW=https://raw.githubusercontent.com/CoreELEC/CoreELEC/$COREELEC_TAG
export KBUILD_BUILD_USER=symphonyvp KBUILD_BUILD_HOST=kbuild
MK=(make -s -C "$K" ARCH=arm64 LLVM=1 -j"$(nproc)")
say() { echo "== kernel: $*"; }

# --- the release's tree, once -------------------------------------------------
if [ ! -f "$K/.unpacked" ]; then
  rm -rf "$K"; mkdir -p "$K/common_drivers"
  say "fetching linux-amlogic $LINUX_AMLOGIC, common_drivers $COMMON_DRIVERS"
  curl -sfL "https://github.com/CoreELEC/linux-amlogic/archive/$LINUX_AMLOGIC.tar.gz" | tar -xz -C "$K" --strip-components=1
  curl -sfL "https://github.com/CoreELEC/common_drivers/archive/$COMMON_DRIVERS.tar.gz" | tar -xz -C "$K/common_drivers" --strip-components=1
  touch "$K/.scmversion"
  echo "$COMMON_DRIVERS" > "$K/common_drivers/.scmversion"
  curl -sfL "$RAW/projects/Amlogic-ce/devices/Amlogic-no/patches/linux/linux-04-xpadneo.patch" | patch -s -p1 -d "$K"
  sed -e 's|^KBUILD_CFLAGS += $(call cc-option,-Wimplicit-fallthrough,).*||' \
      -e 's|^KBUILD_CFLAGS   := \(.*\)|KBUILD_CFLAGS   := -Wno-format -Wno-unused-function -Wno-misleading-indentation \1|' \
      -e 's|^KBUILD_LDFLAGS :=|KBUILD_LDFLAGS := $(call ld-option,--no-warn-rwx-segments)|' -i "$K/Makefile"
  sed -i 's|-z norelro||' "$K/arch/arm64/Makefile"
  # build_gpio_data()
  say "fetching bl30 $BL30 (gpio_data.h)"
  curl -sfL -o /tmp/bl30.tgz "https://github.com/CoreELEC/bl30/archive/$BL30.tar.gz"
  echo "$BL30_SHA256  /tmp/bl30.tgz" | sha256sum -c --quiet
  mkdir -p /tmp/bl30; tar -xzf /tmp/bl30.tgz -C /tmp/bl30 --strip-components=1 --wildcards '*/gpio-data.h'
  g="$K/common_drivers/drivers/bootloader/gpio_data.h"
  cat > "$g" <<'H'
typedef struct bl30_gpio {
    char *name;
    uint32_t number;
} bl30_gpio_t;

typedef struct bl30_gpios_soc {
    enum meson_cpuid_type_e cpuid;
    bl30_gpio_t gpio[256];
} bl30_gpios_soc_t;

bl30_gpios_soc_t bl30_gpios[] = {
H
  for d in src_ao/demos/amlogic/n200/include rtos_sdk/soc/riscv; do
    for s in /tmp/bl30/$d/*; do
      if [ -d "$s" ] && [ -e "$s/gpio-data.h" ]; then
        t="$(basename "$s")"
        if grep -q "MESON_CPU_MAJOR_ID_${t^^}" "$K/common_drivers/include/linux/amlogic/media/registers/cpu_version.h"; then
          printf "  /* soc %s */\n  { MESON_CPU_MAJOR_ID_%s, {\n" "$t" "${t^^}" >> "$g"
          awk '/^#define[[:space:]]*GPIO._/ { printf("    { \"%s\", %d },\n", $2, $3)}' "$s/gpio-data.h" >> "$g"
          printf "  }},\n" >> "$g"
        fi
      fi
    done
  done
  printf "};\n" >> "$g"
  rm -rf /tmp/bl30 /tmp/bl30.tgz
  mkdir -p "$K/.ours"
  touch "$K/.unpacked"
fi

# --- our patches: keep the applied set equal to image/patches/kernel ----------
sum() { (cd "$1" 2>/dev/null || exit 0; for p in *.patch; do if [ -f "$p" ]; then echo "$p"; cat "$p"; fi; done) | sha256sum | cut -c1-16; }
want=$(sum /repo/image/patches/kernel); have=$(sum "$K/.ours")
if [ "$want" != "$have" ]; then
  for p in $(ls -r "$K/.ours"/*.patch 2>/dev/null); do patch -s -R -p1 -d "$K" < "$p"; say "reverted $(basename "$p")"; done
  rm -f "$K/.ours"/*.patch
  for p in /repo/image/patches/kernel/*.patch; do
    [ -f "$p" ] || continue
    patch -s -p1 -d "$K" < "$p"; cp "$p" "$K/.ours/"; say "applied $(basename "$p")"
  done
fi

# --- config: CoreELEC's, then oldconfig (olddefconfig: no prompts) -------------
curl -sfL "$RAW/projects/Amlogic-ce/devices/Amlogic-no/linux/linux.aarch64.conf" | sed -e 's|@DISTRONAME@|CoreELEC|g' > /tmp/ce.conf
if ! cmp -s /tmp/ce.conf "$K/.coreelec.conf"; then
  cp /tmp/ce.conf "$K/.config"; "${MK[@]}" olddefconfig; cp /tmp/ce.conf "$K/.coreelec.conf"
fi
# The result must be the release kernel's own config (/proc/config.gz), except
# for what the toolchain reports about itself.
toolchain='^(CONFIG_CC_VERSION_TEXT|CONFIG_CLANG_VERSION|CONFIG_AS_VERSION|CONFIG_LLD_VERSION|CONFIG_CC_CAN_LINK|CONFIG_CC_CAN_LINK_STATIC|CONFIG_PAHOLE_VERSION|CONFIG_PAHOLE_HAS_SPLIT_BTF)='
if ! diff <(grep -Ev "$toolchain" "$OFF/config" | grep -v '^# CONFIG_HID_XPADNEO') <(grep -Ev "$toolchain" "$K/.config" | grep -v '^# CONFIG_HID_XPADNEO') >/tmp/cfg.diff; then
  echo "kernel: the config differs from the release kernel's:" >&2; cat /tmp/cfg.diff >&2; exit 1
fi

# --- build ----------------------------------------------------------------------
say "building Image.lzo ($(nproc) jobs)"
"${MK[@]}" Image.lzo
"${MK[@]}" modules_prepare            # for external modules (tonemap.ko)
rel=$("${MK[@]}" kernelrelease)
[ "$rel" = "$(awk '{print $3}' "$OFF/release")" ] || { echo "kernel: release '$rel', the official kernel is $(cat "$OFF/release")" >&2; exit 1; }
# vmlinux's exports (link-vmlinux.sh runs modpost on vmlinux.o). The modules
# target would add the in-tree modules' exports, but those modules come with
# the release's SYSTEM; external modules (tonemap.ko) build against vmlinux's.
cp "$K/vmlinux.symvers" "$K/Module.symvers"
# They must be the release kernel's (read from a running Cube): every symbol,
# every checksum, the same export kinds and namespaces, so the release's own
# modules load. Our patches may only ADD exports, named vp_* (tonemap.ko's).
ours=$(awk '$2 ~ /^vp_/' "$K/Module.symvers")
if ! diff <(sort -k2 "$OFF/Module.symvers") <(awk '$2 !~ /^vp_/' "$K/Module.symvers" | sort -k2) >/tmp/sym.diff; then
  echo "kernel: Module.symvers differs from the release kernel's ($(grep -c '^[<>]' /tmp/sym.diff) lines):" >&2
  head -40 /tmp/sym.diff >&2; exit 1
fi
if awk '$2 ~ /^vp_/' "$OFF/Module.symvers" | grep -q .; then
  echo "kernel: the release kernel exports vp_* symbols; ours would collide" >&2; exit 1
fi
say "release $rel; config and all $(wc -l < "$OFF/Module.symvers") exported symbols match the release kernel; ours added: $(echo "$ours" | awk 'NF {printf "%s ", $2}')"
cp "$K/arch/arm64/boot/Image.lzo" "$K/System.map" "$K/Module.symvers" /out/
cp "$K/.config" /out/config
strings "$K/arch/arm64/boot/Image" > /tmp/strings
grep -m1 '^Linux version ' /tmp/strings > /out/release
# The module loader compares a module's vermagic with the kernel's own string.
grep -qxF "$(cat "$OFF/vermagic")" /tmp/strings || { echo "kernel: vermagic '$(cat "$OFF/vermagic")' not in Image" >&2; exit 1; }
cat /out/release
