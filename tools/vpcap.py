#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""vpcap - a picture of the box's output via tonemap.ko's wb_capture (vdin1).
  vpcap.py <out.ppm> [vpp|vd1] [heap]
Debugging only: vdin1 shares canvases with vdin0 (kernel patch 0005), so a capture can leave
the live picture posterised until a reboot. For a full frame at 24p set
/sys/module/aml_media/parameters/debug_sleep_time to 400 first (and back to 50)."""
import fcntl, mmap, os, struct, sys
out = sys.argv[1]; point = sys.argv[2] if len(sys.argv) > 2 else 'vpp'
heap = sys.argv[3] if len(sys.argv) > 3 else 'heap-gfx'
vi = dict(l.split(':', 1) for l in open('/sys/class/display/vinfo') if ':' in l)
w, h = int(vi['    width'].strip()), int(vi['    height'].strip())
size = (w * h * 3 + 4095) & ~4095
# DMA_HEAP_IOCTL_ALLOC = _IOWR('H', 0, struct dma_heap_allocation_data{u64 len; u32 fd; u32 fd_flags; u64 heap_flags})
req = 0xc0184800
hfd = os.open('/dev/dma_heap/' + heap, os.O_RDWR)
data = bytearray(struct.pack('QIIQ', size, 0, os.O_RDWR | os.O_CLOEXEC, 0))
fcntl.ioctl(hfd, req, data)
fd = struct.unpack('QIIQ', data)[1]
m = mmap.mmap(fd, size, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
m[:16] = b'\x11' * 16
try:
    with open('/sys/module/tonemap/parameters/wb_capture', 'w') as f:
        f.write(f'{fd} {w} {h} {point}')
except OSError as e:
    print('wb_capture:', e)
print(open('/sys/module/tonemap/parameters/wb_capture').read().strip(), w, h)
with open(out, 'wb') as f:
    f.write(b'P6\n%d %d\n255\n' % (w, h))
    f.write(m[:w * h * 3])
