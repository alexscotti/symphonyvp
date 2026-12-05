#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""bootimg.py - CoreELEC's kernel.img: an Android boot image, header version 0.

  bootimg.py info    <kernel.img>
  bootimg.py unpack  <kernel.img> <dir>        writes kernel, ramdisk, second, header.json
  bootimg.py repack  <kernel.img> <kernel> <out.img>
      the same image with another kernel: the ramdisk, second stage and every
      header field are kept; the sizes and the id (SHA-1, as mkbootimg) are recomputed.

CoreELEC makes it with AOSP mkbootimg (projects/Amlogic-ce/devices/Amlogic-no/
bootloader/mkbootimg): --kernel Image.lzo --ramdisk initramfs.cpio.zst
--base 0x0 --kernel_offset 0x2000000, page size 2048. repack of the official
image with its own kernel must give the official image byte for byte; image/inner.sh
checks that before it builds ours.
"""
import hashlib
import json
import os
import struct
import sys

HDR = struct.Struct('<8s10I16s512s32s1024s')
FIELDS = ('magic', 'kernel_size', 'kernel_addr', 'ramdisk_size', 'ramdisk_addr', 'second_size',
          'second_addr', 'tags_addr', 'page_size', 'header_version', 'os_version', 'name', 'cmdline',
          'id', 'extra_cmdline')


def parse(data):
    h = dict(zip(FIELDS, HDR.unpack_from(data, 0)))
    if h['magic'] != b'ANDROID!':
        raise SystemExit('not an Android boot image')
    if h['header_version'] != 0:
        raise SystemExit('header version %d, only 0 is handled' % h['header_version'])
    ps = h['page_size']
    pad = lambda n: (n + ps - 1) // ps * ps
    off = ps
    parts = {}
    for p in ('kernel', 'ramdisk', 'second'):
        n = h[p + '_size']
        parts[p] = data[off:off + n]
        off += pad(n)
    if off != len(data):
        raise SystemExit('image is %d bytes, the header describes %d' % (len(data), off))
    return h, parts


def build(h, parts):
    sha = hashlib.sha1()
    for p in ('kernel', 'ramdisk', 'second'):
        sha.update(parts[p])
        sha.update(struct.pack('<I', len(parts[p])))
    h = dict(h, kernel_size=len(parts['kernel']), ramdisk_size=len(parts['ramdisk']),
             second_size=len(parts['second']), id=sha.digest().ljust(32, b'\0'))
    ps = h['page_size']
    out = bytearray(HDR.pack(*(h[f] for f in FIELDS)))
    out += b'\0' * (ps - len(out))
    for p in ('kernel', 'ramdisk', 'second'):
        out += parts[p] + b'\0' * (-len(parts[p]) % ps)
    return bytes(out)


def show(h):
    return {k: (v.rstrip(b'\0').decode('latin-1') if k in ('magic', 'name', 'cmdline', 'extra_cmdline')
                else v.hex() if k == 'id' else hex(v) if k.endswith('addr') else v)
            for k, v in h.items()}


def main(a):
    if len(a) == 2 and a[0] == 'info':
        print(json.dumps(show(parse(open(a[1], 'rb').read())[0]), indent=1))
    elif len(a) == 3 and a[0] == 'unpack':
        h, parts = parse(open(a[1], 'rb').read())
        os.makedirs(a[2], exist_ok=True)
        for p, d in parts.items():
            open(os.path.join(a[2], p), 'wb').write(d)
        json.dump(show(h), open(os.path.join(a[2], 'header.json'), 'w'), indent=1)
    elif len(a) == 4 and a[0] == 'repack':
        h, parts = parse(open(a[1], 'rb').read())
        if build(h, parts) != open(a[1], 'rb').read():
            raise SystemExit('cannot reproduce %s from its own parts' % a[1])
        parts['kernel'] = open(a[2], 'rb').read()
        open(a[3], 'wb').write(build(h, parts))
    else:
        raise SystemExit(__doc__)


if __name__ == '__main__':
    main(sys.argv[1:])
