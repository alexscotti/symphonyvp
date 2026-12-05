#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""hdrframes.py - real HDR10 frames for bench tests, PQ values kept exactly.

  hdrframes.py scan <video> [--every S] [--start S] [--count N]
      Sample one frame every S seconds (decoded at 960 wide) and print, per
      frame, the max(R,G,B) statistics in nits: the 99.9th percentile, the
      maximum and the mean. Use it to pick bright, mid and dark scenes.
  hdrframes.py extract <video> <seconds> <out.png> [--width W]
      One frame as a 16-bit RGB PNG (BT.2020, PQ, full range): the decoded
      10-bit YCbCr converted to RGB with no transfer or gamut change, so a
      pattern generator showing it in HDR10 sends the film's own PQ values.

Needs ffmpeg/ffprobe (with HEVC decoding) and numpy.
"""
import argparse
import subprocess
import sys
import zlib
import struct

import numpy as np

M1, M2 = 2610 / 16384, 2523 / 4096 * 128
C1, C2, C3 = 3424 / 4096, 2413 / 4096 * 32, 2392 / 4096 * 32


def pq_to_nits(e):
    e = np.clip(e, 0, 1)
    p = np.power(e, 1 / M2)
    return 10000 * np.power(np.maximum(p - C1, 0) / (C2 - C3 * p), 1 / M1)


def duration(video):
    out = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
                          '-of', 'default=nw=1:nk=1', video], capture_output=True, text=True, check=True)
    return float(out.stdout.strip())


def frame_rgb(video, t, width):
    """One frame at t seconds as float PQ RGB (h, w, 3), or None."""
    vf = (f'scale={width}:-2:in_color_matrix=bt2020:in_range=tv:out_range=pc:flags=bicubic+full_chroma_int,'
          'format=rgb48le')
    p = subprocess.run(['ffmpeg', '-v', 'error', '-ss', f'{t:.3f}', '-i', video, '-map', '0:v:0',
                        '-frames:v', '1', '-vf', vf, '-f', 'rawvideo', '-'], capture_output=True)
    if p.returncode or not p.stdout:
        return None
    a = np.frombuffer(p.stdout, dtype='<u2')
    h = a.size // (width * 3)
    return a[:h * width * 3].reshape(h, width, 3) / 65535.0


def stats(rgb):
    m = pq_to_nits(rgb.max(axis=2)).ravel()
    return np.percentile(m, 99.9), m.max(), m.mean()


def scan(a):
    end = duration(a.video) if a.count is None else a.start + a.every * a.count
    t = a.start
    print('seconds  p99.9_nits  max_nits  mean_nits')
    while t < end:
        rgb = frame_rgb(a.video, t, 960)
        if rgb is not None:
            p, mx, mean = stats(rgb)
            print(f'{t:7.0f}  {p:10.0f}  {mx:8.0f}  {mean:9.1f}', flush=True)
        t += a.every


def write_png16(path, rgb16):
    h, w, _ = rgb16.shape
    raw = b''.join(b'\0' + rgb16[y].astype('>u2').tobytes() for y in range(h))

    def chunk(tag, data):
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data))
    with open(path, 'wb') as f:
        f.write(b'\x89PNG\r\n\x1a\n')
        f.write(chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 16, 2, 0, 0, 0)))
        f.write(chunk(b'IDAT', zlib.compress(raw, 6)))
        f.write(chunk(b'IEND', b''))


def extract(a):
    rgb = frame_rgb(a.video, a.seconds, a.width)
    if rgb is None:
        sys.exit(f'hdrframes: no frame at {a.seconds}s')
    write_png16(a.out, np.round(rgb * 65535).astype(np.uint16))
    p, mx, mean = stats(rgb)
    print(f'{a.out}: {rgb.shape[1]}x{rgb.shape[0]}, p99.9 {p:.0f} nits, max {mx:.0f}, mean {mean:.1f}')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    s = sub.add_parser('scan')
    s.add_argument('video')
    s.add_argument('--every', type=float, default=60)
    s.add_argument('--start', type=float, default=0)
    s.add_argument('--count', type=int)
    e = sub.add_parser('extract')
    e.add_argument('video')
    e.add_argument('seconds', type=float)
    e.add_argument('out')
    e.add_argument('--width', type=int, default=3840)
    a = ap.parse_args()
    scan(a) if a.cmd == 'scan' else extract(a)


if __name__ == '__main__':
    main()
