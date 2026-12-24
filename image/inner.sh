#!/bin/bash
# SPDX-License-Identifier: GPL-2.0-or-later
# inner.sh - runs inside the symphonyvp-build container (see ./build).
#   /repo  this repository (read-only)
#   /out   the build directory (cache, sources, output)
# Env: VERSION (required), KERNEL (ours|official, default ours), STORAGE_MB, CHANNEL, EXTRA_FLASH (dir), SYMPHONY_TAR, AUTH_KEYS, SSH (yes|no)
set -euo pipefail
. /repo/image/pins.env
: "${VERSION:?}"
STORAGE_MB="${STORAGE_MB:-4096}"
CHANNEL="${CHANNEL:-0}"
FAT_MB=1536
FAT_START=16384          # sectors, as the official image
CACHE=/out/cache; SRC=/out/src; W=/out/work; OUT=/out/output
mkdir -p "$CACHE" "$SRC" "$OUT"; rm -rf "$W"; mkdir -p "$W"

say() { echo "== $*"; }

# --- 1. the official image -------------------------------------------------
img_gz="$CACHE/$COREELEC_IMAGE"
if [ ! -f "$img_gz" ] || ! echo "$COREELEC_IMAGE_SHA256  $img_gz" | sha256sum -c --quiet 2>/dev/null; then
  say "downloading $COREELEC_IMAGE"
  curl -fsSL -o "$img_gz.part" "$COREELEC_IMAGE_URL"; mv "$img_gz.part" "$img_gz"
fi
echo "$COREELEC_IMAGE_SHA256  $img_gz" | sha256sum -c --quiet || { echo "sha256 mismatch: $img_gz" >&2; exit 1; }
say "official $COREELEC_TAG verified"
pigz -dc "$img_gz" > "$W/official.img"
read -r O1 < <(sfdisk -d "$W/official.img" | awk -F'[=,]' '/official.img1 :/{print $2+0}')
OFAT="$W/official.img@@$((O1*512))"
mkdir -p "$W/official"
for f in kernel.img kernel.img.md5 SYSTEM SYSTEM.md5 config.ini; do mcopy -i "$OFAT" "::$f" "$W/official/$f"; done
mcopy -i "$OFAT" "::device_trees/t7_pop1-g_amazon_3rd_gen_cube.dtb" "$W/official/cube.dtb"
# The .md5 files name build-tree paths (target/KERNEL); compare the sums only.
for f in kernel.img SYSTEM; do
  [ "$(md5sum < "$W/official/$f" | cut -d' ' -f1)" = "$(cut -d' ' -f1 "$W/official/$f.md5")" ] || { echo "official $f md5 mismatch" >&2; exit 1; }
done

# --- 1b. the kernel ----------------------------------------------------------
# ours: src/kernel/build's Image.lzo (in /out/kernel) put into the official
# kernel.img in place of its kernel; the initramfs and every header field stay
# (bootimg.py first checks it reproduces the official image from its own parts).
KERNEL="${KERNEL:-ours}"
if [ "$KERNEL" = ours ]; then
  python3 /repo/image/bootimg.py repack "$W/official/kernel.img" /out/kernel/Image.lzo "$W/kernel.img"
  say "kernel: ours, $(awk '{print $3, $4}' /out/kernel/release)"
else
  cp "$W/official/kernel.img" "$W/kernel.img"
  say "kernel: official"
fi
echo "$(md5sum < "$W/kernel.img" | cut -d' ' -f1)  kernel.img" > "$W/kernel.img.md5"

# --- 2. the Cube device tree, from source ----------------------------------
fetch() {   # <dir> <repo url> <sha> <paths...>
  local d="$1" url="$2" sha="$3"; shift 3
  if [ ! -d "$d/.git" ]; then git init -q "$d"; git -C "$d" remote add origin "$url"; fi
  git -C "$d" config core.sparseCheckout true
  printf '%s\n' "$@" > "$d/.git/info/sparse-checkout"
  if ! git -C "$d" cat-file -e "$sha^{commit}" 2>/dev/null; then git -C "$d" fetch -q --depth 1 --filter=blob:none origin "$sha"; fi
  git -C "$d" checkout -q -f "$sha"
}
say "sources: common_drivers $COMMON_DRIVERS, linux-amlogic $LINUX_AMLOGIC"
fetch "$SRC/common_drivers" https://github.com/CoreELEC/common_drivers.git "$COMMON_DRIVERS" arch/arm64/boot/dts/amlogic include
fetch "$SRC/linux" https://github.com/CoreELEC/linux-amlogic.git "$LINUX_AMLOGIC" include/dt-bindings scripts/dtc/include-prefixes
rm -rf "$W/cd"; mkdir -p "$W/cd/arch/arm64/boot"
cp -r "$SRC/common_drivers/arch/arm64/boot/dts" "$W/cd/arch/arm64/boot/"; cp -r "$SRC/common_drivers/include" "$W/cd/"
dtb() {   # <tree> <out>
  local dts="$1/arch/arm64/boot/dts/amlogic"
  cpp -nostdinc -undef -D__DTS__ -x assembler-with-cpp -P \
      -I "$dts" -I "$1/include" -I "$SRC/linux/include" -I "$SRC/linux/scripts/dtc/include-prefixes" \
      "$dts/$CUBE_DTS" -o "$W/cube.pp.dts"
  dtc -q -I dts -O dtb -o "$2" "$W/cube.pp.dts"
}
# Check the toolchain first: the UNPATCHED tree must give the device tree the
# official image ships (compared decompiled; dtc versions differ in layout).
dtb "$W/cd" "$W/cube-unpatched.dtb"
dtc -q -I dtb -O dts "$W/cube-unpatched.dtb" > "$W/a.dts"; dtc -q -I dtb -O dts "$W/official/cube.dtb" > "$W/b.dts"
if ! diff -q "$W/a.dts" "$W/b.dts" >/dev/null; then
  echo "the unpatched build does not reproduce the official Cube dtb:" >&2; diff "$W/b.dts" "$W/a.dts" | head -20 >&2; exit 1
fi
say "unpatched dtb reproduces the official one"
for p in /repo/image/patches/common_drivers/*.patch; do patch -s -p1 -d "$W/cd" < "$p"; echo "   applied $(basename "$p")"; done
dtb "$W/cd" "$W/dtb.img"
# Through a file: under pipefail, grep -q leaving at its first match can fail dtc's write.
dtc -q -I dtb -O dts "$W/dtb.img" > "$W/patched.dts"
grep -q 'compatible = "amlogic, hdmirx_t7"' "$W/patched.dts" || { echo "patched dtb has no hdmirx" >&2; exit 1; }
say "Cube dtb with the HDMI input: $(stat -c%s "$W/dtb.img") bytes"

# --- 3. the boot partition: FAT32, 8KB clusters, A/B slots -------------------
# The Cube's bootloader cannot read a 1536M FAT16 (32KB clusters); FAT32/8KB it can.
mkimage -A arm64 -O linux -T script -C none -d /repo/image/flash/cfgload.txt "$W/cfgload" >/dev/null
mkimage -A arm64 -O linux -T script -C none -d /repo/image/flash/aml_autoscript.txt "$W/aml_autoscript" >/dev/null
{ printf 'ceboot='; grep -v '^\s*$' /repo/image/flash/cfgload.txt | sed 's/$/; \\/'; } | sed '$ s/; \\$//' > "$W/cfgload_env.txt"
mkimage -A arm64 -O linux -T script -C none -d "$W/cfgload_env.txt" "$W/cfgload_env" >/dev/null
cp "$W/official/config.ini" "$W/config.ini"
# SSH only when asked (image/build --ssh): a public image ships without it
if [ "${SSH:-no}" = yes ]; then printf "\ncoreelec='quiet ssh'\n" >> "$W/config.ini"; else printf "\ncoreelec='quiet'\n" >> "$W/config.ini"; fi
cat > "$W/SLOT_A.manifest" <<M
PRODUCT=symphonyvp-cube
VERSION=$VERSION
COREELEC_TAG=$COREELEC_TAG
COREELEC_IMAGE_SHA256=$COREELEC_IMAGE_SHA256
KERNEL=$KERNEL
KERNEL_MD5=$(cut -d' ' -f1 "$W/kernel.img.md5")
SYSTEM_MD5=$(cut -d' ' -f1 "$W/official/SYSTEM.md5")
M
FAT="$W/part1.fat"
dd if=/dev/zero of="$FAT" bs=1M count=0 seek=$FAT_MB 2>/dev/null
mformat -i "$FAT" -F -c 16 -v COREELEC ::
mc() { mcopy -o -i "$FAT" "$1" "::$2"; }
mc "$W/aml_autoscript" aml_autoscript; mc "$W/cfgload" cfgload; mc "$W/cfgload_env" cfgload_env
mc "$W/dtb.img" dtb.img; mc "$W/config.ini" config.ini; mc /repo/image/flash/slot.ini slot.ini
# the start-up picture (CoreELEC's init shows /flash/oemsplash-1080.png in place of its own)
mc /repo/image/flash/oemsplash-1080.png oemsplash-1080.png
# the Cube remote's IR keys (CoreELEC's remote-config loads /flash/remote*.conf)
mc /repo/image/flash/remote.conf remote.conf
mc "$W/kernel.img" kernel_A.img; mc "$W/official/SYSTEM" SYSTEM_A; mc "$W/SLOT_A.manifest" SLOT_A.manifest
if [ -n "${EXTRA_FLASH:-}" ] && [ -d "$EXTRA_FLASH" ]; then for f in "$EXTRA_FLASH"/*; do mc "$f" "$(basename "$f")"; echo "   flash extra: $(basename "$f")"; done; fi
fsck.fat -n "$FAT" >/dev/null

# --- 4. the storage partition, seeded ----------------------------------------
# Sized here and given no resize marker: CoreELEC's first-boot resize would
# recreate the filesystem and lose what is seeded.
S="$W/storage"; mkdir -p "$S/.cache" "$S/config" "$S/.config/system.d/multi-user.target.wants"
echo "symphony-vp-$CHANNEL" > "$S/.cache/hostname"
echo "$CHANNEL" > "$S/config/channel"
# Kodi's CoreELEC settings add-on applies its saved hostname at start, and its
# default ("CoreELEC") when none is saved; save ours there too.
A="$S/.kodi/userdata/addon_data/service.coreelec.settings"; mkdir -p "$A"
cat > "$A/oe_settings.xml" <<X
<?xml version="1.0" ?>
<coreelec>
	<addon_config/>
	<settings>
		<system>
			<hostname>symphony-vp-$CHANNEL</hostname>
		</system>
	</settings>
</coreelec>
X
if [ -n "${AUTH_KEYS:-}" ]; then mkdir -p "$S/.ssh"; cp "$AUTH_KEYS" "$S/.ssh/authorized_keys"; chmod 700 "$S/.ssh"; chmod 600 "$S/.ssh/authorized_keys"; echo "   ssh keys: $(wc -l < "$S/.ssh/authorized_keys")"; fi
# The processor itself: vpin (built by src/vpin/build), the tone curve module
# tonemap.ko (src/tonemap/build), the watchdog driver meson_gxbb_wdt.ko
# (src/wdt/build), the curve daemon vpd + libplacebo
# (src/vpd/build), the audio carrier vpaudio (src/vpaudio/build), the
# settings/API/web UI server vpapi (src/vpapi), the menu's CJK fonts and the
# input EDID,
# also packed as vp.tar for the slot bundle (tools/vpdeploy installs it).
# Kodi is masked: the processor owns the display.
ln -sf /dev/null "$S/.config/system.d/kodi.service"
mkdir -p "$S/.vp/bin" "$S/.vp/units"
cp /repo/src/vpin/vpin "$S/.vp/bin/vpin"; chmod 755 "$S/.vp/bin/vpin"
cp /repo/src/wdt/vplogs "$S/.vp/bin/vplogs"; chmod 755 "$S/.vp/bin/vplogs"
mkdir -p "$S/.vp/modules"; cp /repo/src/tonemap/tonemap.ko "$S/.vp/modules/tonemap.ko"
cp /repo/src/wdt/meson_gxbb_wdt.ko "$S/.vp/modules/meson_gxbb_wdt.ko"
cp /repo/src/vpd/out/bin/vpd "$S/.vp/bin/vpd"; chmod 755 "$S/.vp/bin/vpd"
mkdir -p "$S/.vp/lib"; cp /repo/src/vpd/out/lib/libplacebo.so.* "$S/.vp/lib/"
cp /repo/src/vpaudio/vpaudio "$S/.vp/bin/vpaudio"; chmod 755 "$S/.vp/bin/vpaudio"
mkdir -p "$S/.vp/vpscale"; cp /repo/src/vpscale/vpscale.py "$S/.vp/vpscale/"   # the GPU scaler's daemon (it reads vpapi/scalefilter.py)
mkdir -p "$S/.vp/vpapi"; cp /repo/src/vpapi/*.py "$S/.vp/vpapi/"   # every module (a new one must never be left out)
mkdir -p "$S/.vp/vpapi/edidjson"; cp /repo/src/vpapi/edidjson/*.py /repo/src/vpapi/edidjson/VENDORED.txt "$S/.vp/vpapi/edidjson/"; cp -R /repo/src/vpapi/web "$S/.vp/vpapi/web"
# The menu's Chinese and Japanese fonts (vposd draws a controller page in its
# language; src/vpapi/fonts.py looks in .vp/fonts), with their licence.
mkdir -p "$S/.vp/fonts"
for r in SC JP; do
  zip="NOTO_CJK_${r}_ZIP"; zsum="NOTO_CJK_${r}_ZIP_SHA256"; otf="NOTO_CJK_${r}_OTF"; osum="NOTO_CJK_${r}_OTF_SHA256"
  z="$CACHE/noto-cjk-$NOTO_CJK_TAG-${!zip}"
  if [ ! -f "$z" ] || ! echo "${!zsum}  $z" | sha256sum -c --quiet 2>/dev/null; then
    say "downloading ${!zip}"
    curl -fsSL -o "$z.part" "$NOTO_CJK_URL/${!zip}"; mv "$z.part" "$z"
  fi
  echo "${!zsum}  $z" | sha256sum -c --quiet || { echo "sha256 mismatch: $z" >&2; exit 1; }
  python3 -I -c 'import sys, zipfile; z = zipfile.ZipFile(sys.argv[1]); [open(sys.argv[2] + "/" + n, "wb").write(z.read(n)) for n in sys.argv[3:]]' \
    "$z" "$S/.vp/fonts" "${!otf}" LICENSE
  echo "${!osum}  $S/.vp/fonts/${!otf}" | sha256sum -c --quiet || { echo "sha256 mismatch: ${!otf}" >&2; exit 1; }
done
mv "$S/.vp/fonts/LICENSE" "$S/.vp/fonts/OFL.txt"
echo "$NOTO_CJK_LICENSE_SHA256  $S/.vp/fonts/OFL.txt" | sha256sum -c --quiet || { echo "sha256 mismatch: OFL.txt" >&2; exit 1; }
echo "   fonts: $(cd "$S/.vp/fonts" && ls | tr '\n' ' ')"
cp /repo/edid/symphonyvp.bin "$S/.vp/edid_builtin.bin"
cp -R /repo/image/storage/vp/avahi "$S/.vp/avahi"
{ printf '\x01'; cat /repo/edid/symphonyvp.bin /repo/edid/symphonyvp.bin; } > "$S/.vp/edid_port0.bin"
cp /repo/image/storage/vp/units/*.service "$S/.vp/units/"
echo "$VERSION" > "$S/.vp/VERSION"
tar -C "$S" -cf "$W/vp.tar" .vp
for u in /repo/image/storage/vp/units/*.service; do
  cp "$u" "$S/.config/system.d/"; ln -sf "../$(basename "$u")" "$S/.config/system.d/multi-user.target.wants/$(basename "$u")"
  echo "   unit: $(basename "$u")"
done
if [ -n "${SYMPHONY_TAR:-}" ]; then
  tar -xf "$SYMPHONY_TAR" -C "$S"
  bash "$S/.symphony/current/bin/install-units" "$S"
fi
# Slot A's own copy of the software in /storage (tonemap.ko is built for its
# kernel): an update or a go-back puts a slot's LAYERS back (vpupdate.py).
tar -C "$S" -cf "$W/LAYERS.tar" .vp $([ -d "$S/.symphony" ] && echo .symphony)
mc "$W/LAYERS.tar" LAYERS_A.tar
echo "$VERSION" > "$S/.layers-version"
STORE="$W/part2.ext4"
dd if=/dev/zero of="$STORE" bs=1M count=0 seek="$STORAGE_MB" 2>/dev/null
mkfs.ext4 -q -F -L STORAGE -d "$S" -E root_owner=0:0 "$STORE"

# --- 5. the disk ---------------------------------------------------------------
DISK="$W/disk.img"
total=$(( FAT_START + FAT_MB*2048 + STORAGE_MB*2048 + 2048 ))
dd if=/dev/zero of="$DISK" bs=512 count=0 seek=$total 2>/dev/null
dd if="$W/official.img" of="$DISK" bs=512 count=$FAT_START conv=notrunc 2>/dev/null
sfdisk -q "$DISK" <<P
label: dos
start=$FAT_START, size=$((FAT_MB*2048)), type=c, bootable
start=$((FAT_START + FAT_MB*2048)), size=$((STORAGE_MB*2048)), type=83
P
dd if="$FAT" of="$DISK" bs=512 seek=$FAT_START conv=notrunc 2>/dev/null
dd if="$STORE" of="$DISK" bs=512 seek=$((FAT_START + FAT_MB*2048)) conv=notrunc 2>/dev/null
name="symphonyvp-cube-$VERSION-usb.img.gz"
pigz -n -c "$DISK" > "$OUT/$name.part"; mv "$OUT/$name.part" "$OUT/$name"
( cd "$OUT" && sha256sum "$name" > "$name.sha256" )
# The slot bundle the deploy tool installs: what goes into a slot.
B="$OUT/symphonyvp-cube-$VERSION-slot"; rm -rf "$B"; mkdir -p "$B"
cp "$W/kernel.img" "$W/kernel.img.md5" "$W/official/SYSTEM" "$W/official/SYSTEM.md5" "$W/SLOT_A.manifest" "$W/dtb.img" "$B/"
mv "$B/SLOT_A.manifest" "$B/MANIFEST"
cp "$W/vp.tar" "$B/vp.tar"
cp /repo/image/flash/oemsplash-1080.png "$B/oemsplash-1080.png"
[ -n "${SYMPHONY_TAR:-}" ] && cp "$SYMPHONY_TAR" "$B/symphony.tar"
# The update file the web UI installs (System > Software): the slot bundle as
# one uncompressed tar with a SHA256SUMS of its members.
( cd "$B" && sha256sum MANIFEST kernel.img SYSTEM dtb.img vp.tar oemsplash-1080.png $([ -f symphony.tar ] && echo symphony.tar) > SHA256SUMS \
  && tar -cf "$OUT/symphonyvp-cube-$VERSION.vpupdate.part" MANIFEST SHA256SUMS kernel.img SYSTEM dtb.img vp.tar oemsplash-1080.png $([ -f symphony.tar ] && echo symphony.tar) )
mv "$OUT/symphonyvp-cube-$VERSION.vpupdate.part" "$OUT/symphonyvp-cube-$VERSION.vpupdate"
say "update: $OUT/symphonyvp-cube-$VERSION.vpupdate"
say "image: $OUT/$name"
mdir -i "$DISK@@$((FAT_START*512))" ::
rm -rf "$W"
