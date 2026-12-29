#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""vpcapture - read what vpcap recorded (DIR/inN.json and its .raw segments).

  cap = Capture(DIR, 1)
  len(cap)            frames stored
  cap.time_ns(i)      the card's reference clock at frame i
  cap.luma(i)         frame i's luma (or, for RGB, its grey) as a 2-D array
  cap.planes(i)       (Y, Cb, Cr) for 4:2:2, or (R, G, B)
  cap.bits            bits per component as stored

write_capture() writes the same files from arrays: tests use it in place of a
card, and it is the description of the format that runs.
"""
import json
import os

import numpy as np

import vpframe

BITS = {'v210': 10, '2vuy': 8, 'r210': 10, 'BGRA': 8}


class Capture:
    def __init__(self, directory, index):
        self.dir, self.index = directory, index
        with open(os.path.join(directory, f'in{index}.json')) as f:
            self.info = json.load(f)
        self.segments = self.info['segments']
        self.frames = self.info['frames']
        # each frame's place in its segment's file
        seen = {}
        self._at = []
        for fr in self.frames:
            self._at.append(seen.get(fr[0], 0))
            seen[fr[0]] = self._at[-1] + 1
        self._maps = {}

    def __len__(self):
        return len(self.frames)

    def segment(self, i):
        return self.segments[self.frames[i][0]]

    def time_ns(self, i):
        return self.frames[i][1]

    def duration_ns(self, i):
        return self.frames[i][2]

    def hdr(self, i):
        h = self.frames[i][6]
        return None if h < 0 else self.info['hdr'][h]

    @property
    def bits(self):
        return BITS[self.segments[0]['pixel_format']]

    def raw(self, i):
        k = self.frames[i][0]
        seg = self.segments[k]
        if k not in self._maps:
            self._maps[k] = np.memmap(os.path.join(self.dir, seg['file']), dtype=np.uint8, mode='r')
        n = seg['frame_bytes']
        return self._maps[k][self._at[i] * n:(self._at[i] + 1) * n]

    def planes(self, i):
        seg = self.segment(i)
        w, rows, pf = seg['width'], seg['rows'], seg['pixel_format']
        buf = self.raw(i)
        if pf == 'v210':
            return vpframe.v210_unpack(buf, w, rows)
        if pf == '2vuy':                                       # Cb Y0 Cr Y1, 8-bit
            a = np.frombuffer(buf, np.uint8).reshape(rows, seg['row_bytes'])[:, :w * 2]
            return a[:, 1::2], a[:, 0::4], a[:, 2::4]
        if pf == 'r210':                                       # big-endian words: 2 unused bits, R, G, B, 10 bits each
            a = np.frombuffer(buf, '>u4').reshape(rows, seg['row_bytes'] // 4)[:, :w]
            return (a >> 20) & 0x3ff, (a >> 10) & 0x3ff, a & 0x3ff
        if pf == 'BGRA':
            a = np.frombuffer(buf, np.uint8).reshape(rows, seg['row_bytes'])[:, :w * 4].reshape(rows, w, 4)
            return a[:, :, 2], a[:, :, 1], a[:, :, 0]
        raise ValueError(f'pixel format {pf} is not read yet')

    def luma(self, i):
        """Luma, with the lines vpcap left out put back as zeros so that places in the picture hold."""
        seg = self.segment(i)
        p = self.planes(i)
        if seg['pixel_format'] in ('v210', '2vuy'):
            y = p[0]
        else:
            y = (0.25 * p[0] + 0.5 * p[1] + 0.25 * p[2])     # a grey to read flat patches from, not a colour matrix
        if seg['rows'] == seg['height']:
            return y
        full = np.zeros((seg['height'], seg['width']), dtype=y.dtype)
        full[seg['row_first']:seg['row_first'] + seg['rows']] = y
        return full

    def counters(self, rect=None):
        """The frame stamp of every frame: [(counter, scene) or None]."""
        return [vpframe.read_stamp(self.luma(i), rect) for i in range(len(self))]


def write_capture(directory, index, frames, times_ns, duration_ns, hdr=None, mode='test'):
    """Write (Y, Cb, Cr) 10-bit 4:2:2 frames as vpcap would (one v210 segment)."""
    os.makedirs(directory, exist_ok=True)
    name = f'in{index}.s0.raw'
    recs, seg = [], None
    with open(os.path.join(directory, name), 'wb') as f:
        for (y, cb, cr), t in zip(frames, times_ns):
            h, w = y.shape
            buf = vpframe.v210_pack(y, cb, cr)
            f.write(buf)
            seg = {'file': name, 'width': w, 'height': h, 'row_bytes': vpframe.v210_row_bytes(w), 'row_first': 0,
                   'rows': h, 'pixel_format': 'v210', 'mode': mode, 'frame_bytes': len(buf)}
            recs.append([0, int(t), int(duration_ns), int(t), 0, '', 0 if hdr else -1])
    info = {'input': index, 'device': {'index': index, 'name': 'written by write_capture'}, 'time_scale': 1000000000,
            'segments': [seg] if seg else [], 'hdr': [hdr] if hdr else [], 'events': [], 'not_stored': 0,
            'no_signal_frames': 0, 'frames': recs}
    with open(os.path.join(directory, f'in{index}.json'), 'w') as f:
        json.dump(info, f)
