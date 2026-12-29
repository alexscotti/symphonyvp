#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""vppattern - the moving test clips a player plays into the box.

  vppattern.py counter   -o counter.mkv   [--size 1920x1080] [--rate 23.976] [--seconds 20] [--transfer pq|hlg|sdr]
  vppattern.py cuts      -o cuts.mkv      [--size ...] [--rate ...] [--seconds ...]
  vppattern.py flash     -o flash.mkv     ...
  vppattern.py letterbox -o letterbox.mkv ...
  vppattern.py set --dir DIR              every clip, the counter at every rate, 1080p and 2160p

Each clip is HEVC Main10 (ffmpeg + libx265) and comes with a JSON file of the
same name that says what is in it: where each patch is, and for every scene
its id, its frames and its levels. Every frame carries the stamp (frame
counter and scene id, see vpframe.py). Everything is flat blocks on a flat
ground, so compression and 4:2:0 leave the middle of each block exact enough
to measure, and a check never depends on it: a check compares what left the
box with what went in, both captured.

Clips:
  counter    the stamp on a steady grey; nothing else. Drops, repeats, latency.
  cuts       dark and bright scenes in turn, each with a peak patch of its
             own, and a reference patch that never changes.
  flash      a steady scene with a highlight that goes on and off; the
             reference patch never changes. The scene id is 1 while it is on.
  letterbox  a 2.39 picture in black bars: first alone (scene 0), then with
             white subtitle blocks inside the picture (scene 1), then with
             them in the bottom bar (scene 2).

cuts, flash and letterbox are PQ (HDR10) only: their levels are in nits.
"""
import argparse
import json
import os
import subprocess
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vpframe  # noqa: E402

RATES = {'23.976': (24000, 1001), '24': (24, 1), '25': (25, 1), '29.97': (30000, 1001),
         '30': (30, 1), '50': (50, 1), '59.94': (60000, 1001), '60': (60, 1)}
SIZES = {'1080p': (1920, 1080), '2160p': (3840, 2160)}

# patches as shares of the picture: x, y, w, h
REFERENCE = (0.10, 0.10, 0.15, 0.15)
PEAK = (0.75, 0.10, 0.15, 0.15)
REFERENCE_NITS = 20.0


def rect_px(share, width, height):
    """A patch given in shares of the picture, in whole even pixels."""
    x, y, w, h = share
    return [int(x * width) // 2 * 2, int(y * height) // 2 * 2, int(w * width) // 2 * 2, int(h * height) // 2 * 2]


def fill(luma, rect, code):
    x, y, w, h = rect
    luma[y:y + h, x:x + w] = code


class Clip:
    """One clip: its description and its frames (10-bit luma planes; chroma is neutral)."""

    def __init__(self, name, width, height, rate, seconds, transfer='pq'):
        if name != 'counter' and transfer != 'pq':
            raise ValueError(f'{name} is PQ only')
        self.name, self.width, self.height, self.transfer = name, width, height, transfer
        self.rate = RATES[rate]
        self.rate_name = rate
        self.frames = max(1, int(round(seconds * self.rate[0] / self.rate[1])))
        self.fps = self.rate[0] / self.rate[1]
        self.patches = {}
        self.scenes = []            # {'id', 'first', 'frames', ...levels}
        self.peak_nits = 0.0
        getattr(self, '_plan_' + name)()
        x0, y0, b = vpframe.stamp_geometry(width, height)
        self.patches['stamp'] = [x0, y0, vpframe.COLS * b, vpframe.ROWS * b]

    # --- what each clip holds ---

    def _scene(self, first, frames, **levels):
        self.scenes.append(dict(id=levels.pop('id', len(self.scenes)) & 0xff, first=first, frames=frames, **levels))

    def _plan_counter(self):
        if self.transfer == 'pq':
            self._scene(0, self.frames, ground_nits=10.0)
            self.peak_nits = float(vpframe.pq_decode((vpframe.STAMP_LIGHT - 64) / 876))
        else:
            self._scene(0, self.frames, ground_signal=0.4)

    def _plan_cuts(self):
        self.patches['reference'] = rect_px(REFERENCE, self.width, self.height)
        self.patches['peak'] = rect_px(PEAK, self.width, self.height)
        per = max(1, int(round(2 * self.fps)))                 # two seconds a scene
        kinds = [dict(ground_nits=1.0, peak_nits=100.0), dict(ground_nits=50.0, peak_nits=1000.0),
                 dict(ground_nits=1.0, peak_nits=200.0), dict(ground_nits=50.0, peak_nits=4000.0)]
        first = 0
        while first < self.frames:
            k = kinds[len(self.scenes) % len(kinds)]
            self._scene(first, min(per, self.frames - first), reference_nits=REFERENCE_NITS, **k)
            first += per
        self.peak_nits = max(s['peak_nits'] for s in self.scenes)

    def _plan_flash(self):
        self.patches['reference'] = rect_px(REFERENCE, self.width, self.height)
        self.patches['peak'] = rect_px(PEAK, self.width, self.height)
        per = max(1, int(round(0.5 * self.fps)))               # half a second on, half off
        first = 0
        while first < self.frames:
            on = (first // per) % 2
            self._scene(first, min(per, self.frames - first), id=on, ground_nits=5.0,
                        reference_nits=REFERENCE_NITS, peak_nits=1000.0 if on else 5.0)
            first += per
        self.peak_nits = 1000.0

    def _plan_letterbox(self):
        ph = int(self.width / 2.39) // 4 * 4
        top = (self.height - ph) // 4 * 2
        self.patches['picture'] = [0, top, self.width, ph]
        self.patches['reference'] = rect_px((0.10, 0.0, 0.15, 0.0), self.width, self.height)
        rh = int(0.15 * ph) // 2 * 2
        self.patches['reference'][1], self.patches['reference'][3] = top + int(0.08 * ph) // 2 * 2, rh
        sh = int(0.06 * ph) // 2 * 2                           # two subtitle lines' worth of blocks
        sx, sw = int(0.30 * self.width) // 2 * 2, int(0.40 * self.width) // 2 * 2
        self.patches['subtitle_in_picture'] = [sx, top + ph - 2 * sh, sw, sh]
        bar = self.height - top - ph
        self.patches['subtitle_in_bar'] = [sx, top + ph + max(0, (bar - sh) // 4 * 2), sw, min(sh, bar)]
        third = max(1, self.frames // 3)
        for i in range(3):
            first = i * third
            n = third if i < 2 else self.frames - first
            if n > 0:
                self._scene(first, n, ground_nits=10.0, reference_nits=REFERENCE_NITS, bar_nits=0.0,
                            subtitle_nits=200.0 if i else 0.0,
                            subtitle=('none', 'in_picture', 'in_bar')[i])
        self.peak_nits = 200.0

    # --- frames ---

    def _code(self, scene, what):
        if what + '_nits' in scene:
            return vpframe.nits_code(scene[what + '_nits'])
        return vpframe.luma_code(scene[what + '_signal'])

    def luma_frames(self):
        """Every frame's luma plane (uint16, 10-bit limited range), in order."""
        for scene in self.scenes:
            base = np.full((self.height, self.width), self._code(scene, 'ground'), dtype=np.uint16)
            if 'picture' in self.patches:                      # letterbox: black outside the picture
                x, y, w, h = self.patches['picture']
                base[:y] = base[y + h:] = vpframe.nits_code(scene['bar_nits'])
                if scene['subtitle'] != 'none':
                    fill(base, self.patches['subtitle_' + scene['subtitle']], vpframe.nits_code(scene['subtitle_nits']))
            if 'reference' in self.patches:
                fill(base, self.patches['reference'], self._code(scene, 'reference'))
            if 'peak' in self.patches:
                fill(base, self.patches['peak'], self._code(scene, 'peak'))
            for n in range(scene['first'], scene['first'] + scene['frames']):
                vpframe.draw_stamp(base, n, scene['id'])
                yield base

    def describe(self):
        return {'clip': self.name, 'width': self.width, 'height': self.height, 'rate': list(self.rate),
                'frames': self.frames, 'transfer': self.transfer, 'bits': 10, 'range': 'limited',
                'patches': self.patches, 'scenes': self.scenes,
                'stamp': {'dark': vpframe.STAMP_DARK, 'light': vpframe.STAMP_LIGHT}}

    # --- the file ---

    def x265_params(self, mastering_nits):
        common = 'repeat-headers=1:range=limited:keyint=%d:min-keyint=1:aud=1' % max(1, int(round(self.fps)))
        if self.transfer == 'pq':
            cll = int(round(self.peak_nits))
            return (common + ':colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:hdr10=1'
                    ':master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(%d,50)'
                    ':max-cll=%d,%d' % (int(mastering_nits * 10000), cll, min(cll, 400)))
        if self.transfer == 'hlg':
            return common + ':colorprim=bt2020:transfer=arib-std-b67:colormatrix=bt2020nc'
        return common + ':colorprim=bt709:transfer=bt709:colormatrix=bt709'

    def write(self, path, mastering_nits=1000, crf=6, ffmpeg='ffmpeg'):
        """Encode the clip to path and write its description beside it."""
        cw, ch = self.width // 2, self.height // 2
        chroma = np.full(2 * cw * ch, vpframe.CHROMA_NEUTRAL, dtype='<u2').tobytes()
        cmd = [ffmpeg, '-hide_banner', '-loglevel', 'error', '-y',
               '-f', 'rawvideo', '-pix_fmt', 'yuv420p10le', '-s', f'{self.width}x{self.height}',
               '-r', f'{self.rate[0]}/{self.rate[1]}', '-i', '-',
               '-c:v', 'libx265', '-preset', 'fast', '-crf', str(crf), '-pix_fmt', 'yuv420p10le',
               '-tag:v', 'hvc1', '-x265-params', 'log-level=error:' + self.x265_params(mastering_nits), path]
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE)
        try:
            for luma in self.luma_frames():
                p.stdin.write(luma.astype('<u2').tobytes())
                p.stdin.write(chroma)
        finally:
            p.stdin.close()
            rc = p.wait()
        if rc:
            raise RuntimeError(f'ffmpeg failed ({rc}) writing {path}')
        with open(os.path.splitext(path)[0] + '.json', 'w') as f:
            json.dump(self.describe(), f, indent=1)
            f.write('\n')


def parse_size(s):
    if s in SIZES:
        return SIZES[s]
    w, h = s.lower().split('x')
    return int(w), int(h)


def main(argv=None):
    ap = argparse.ArgumentParser(description='The moving test clips a player plays into the box.')
    ap.add_argument('clip', choices=['counter', 'cuts', 'flash', 'letterbox', 'set'])
    ap.add_argument('-o', '--out', help='the clip to write (.mkv); its description goes beside it as .json')
    ap.add_argument('--dir', help='for "set": where the clips go')
    ap.add_argument('--size', default='1080p', help='1080p, 2160p or WxH (default 1080p)')
    ap.add_argument('--rate', default='23.976', choices=sorted(RATES, key=float))
    ap.add_argument('--seconds', type=float, default=20)
    ap.add_argument('--transfer', default='pq', choices=['pq', 'hlg', 'sdr'])
    ap.add_argument('--mastering-nits', type=float, default=1000, help='mastering display peak in the HDR10 metadata')
    ap.add_argument('--crf', type=int, default=6)
    a = ap.parse_args(argv)
    if a.clip == 'set':
        if not a.dir:
            ap.error('set needs --dir')
        os.makedirs(a.dir, exist_ok=True)
        for size in SIZES:
            w, h = SIZES[size]
            jobs = [('counter', r, 'pq') for r in sorted(RATES, key=float)]
            jobs += [('counter', '23.976', 'hlg'), ('counter', '23.976', 'sdr'), ('counter', '59.94', 'sdr')]
            jobs += [(c, '23.976', 'pq') for c in ('cuts', 'flash', 'letterbox')]
            for clip, rate, transfer in jobs:
                path = os.path.join(a.dir, f'{clip}_{size}_{rate}_{transfer}.mkv')
                print(path, flush=True)
                Clip(clip, w, h, rate, a.seconds, transfer).write(path, a.mastering_nits, a.crf)
        return 0
    if not a.out:
        ap.error('-o is needed')
    w, h = parse_size(a.size)
    Clip(a.clip, w, h, a.rate, a.seconds, a.transfer).write(a.out, a.mastering_nits, a.crf)
    return 0


if __name__ == '__main__':
    sys.exit(main())
