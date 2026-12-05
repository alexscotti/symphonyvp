#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""replay.py - vpd's peak detection against libplacebo's, frame by frame, on a real clip.

  replay.py <video> --start S --seconds N [--width W] [--csv out.csv]
            [--percentile P] [--smoothing F] [--scene-low L] [--scene-high H]

Decodes the clip (HDR10, PQ BT.2020; ffmpeg + numpy, PQ values kept), and
for every frame computes:
  - what the Cube's HDR2 block measures: a 128-bin max(R,G,B) PQ histogram
    (bin i = PQ [i/128, (i+1)/128)), fed to a port of vpd.c's measure/smooth;
  - what libplacebo's peak detection measures (src/shaders/colorspace.c,
    v7.387.0): per 16x16 work group the mean luma PQ (14-bit, black cutoff
    smoothstep at 1% PQ, all-black pixels excluded), the active work groups,
    and the 64-bin max(R,G,B) histogram biased to the top half of PQ, fed to
    a port of its update_peak_buf smoothing and scene-change hysteresis.
Prints, for both, the smoothed peak over time and how often a scene change
blended fully (reset) or partly; with --csv, one row per frame.

The ports follow the source line by line; they are this tool's model of
libplacebo, not libplacebo itself (it runs on a GPU).
"""
import argparse
import csv
import subprocess
import sys

import numpy as np

M1, M2 = 2610 / 16384, 2523 / 4096 * 128
C1, C2, C3 = 3424 / 4096, 2413 / 4096 * 32, 2392 / 4096 * 32
# BT.2020 luma
KR, KG, KB = 0.2627, 0.6780, 0.0593

PQ_BITS = 14
PQ_MAX = (1 << PQ_BITS) - 1
HIST_BITS = 7
HIST_BIAS = 1 << (HIST_BITS - 1)
HIST_BINS = (1 << HIST_BITS) - HIST_BIAS
WG = 16


def eotf(e):        # PQ -> linear, 1.0 = 10000 nits
    p = np.power(np.clip(e, 0, 1), 1 / M2)
    return np.power(np.maximum(p - C1, 0) / (C2 - C3 * p), 1 / M1)


def oetf(y):        # linear (1.0 = 10000 nits) -> PQ
    y = np.power(np.clip(y, 0, 1), M1)
    return np.power((C1 + C2 * y) / (1 + C3 * y), M2)


def pq_nits(pq):
    return float(eotf(np.float64(pq)) * 10000)


def smoothstep(e0, e1, x):
    t = np.clip((x - e0) / (e1 - e0), 0, 1)
    return t * t * (3 - 2 * t)


# ---- what the Cube measures, and vpd.c on it --------------------------------

def cube_hist(rgb_pq):
    m = rgb_pq.max(axis=2)
    return np.bincount(np.minimum((m * 128).astype(int), 127).ravel(), minlength=128)


class Vpd:
    """vpd.c's measure() and smoothing (percentile, 0.5 PQ floor, libplacebo-style smoothing)."""
    def __init__(self, percentile, smoothing, low, high):
        self.p, self.k = percentile, 1 - np.exp(-1 / smoothing)
        self.low, self.high = low * 1e-2, high * 1e-2
        self.peak = self.avg = None

    def frame(self, hist):
        total = hist.sum()
        if total <= 0:
            return None
        lit = hist[1:].sum()
        active = lit / total
        avg = (hist[1:] * (np.arange(1, 128) + 0.5) / 128).sum() / lit if lit else 0.0
        want, cum, peak = np.ceil(total * self.p / 100), 0, 1.0
        for i in range(128):
            if hist[i] and cum + hist[i] >= want:
                peak = (i + (want - cum) / hist[i]) / 128
                break
            cum += hist[i]
        peak = max(peak, 0.5)
        mix = 0.0
        if self.peak is None:
            self.peak, self.avg = peak, avg
        else:
            self.peak += self.k * (peak - self.peak)
            self.avg += self.k * (avg - self.avg)
            mix = float(smoothstep(self.low, self.high, active * abs(avg - self.avg)))
            self.peak += mix * (peak - self.peak)
            self.avg += mix * (avg - self.avg)
        return peak, avg, mix


# ---- what libplacebo measures, and its smoothing ----------------------------

def placebo_stats(rgb_pq, cutoff=0.01):
    lin = eotf(rgb_pq)                                   # 1.0 = 10000 nits
    luma = KR * lin[..., 0] + KG * lin[..., 1] + KB * lin[..., 2]
    lpq = oetf(luma)
    if cutoff:
        lpq = lpq * smoothstep(0.0, cutoff, lpq)
    y_pq = (PQ_MAX * lpq).astype(np.int64)
    mrgb = np.clip(lin.max(axis=2), 0, 1)
    mpq = oetf(mrgb)
    b = ((PQ_MAX * mpq).astype(np.int64) >> (PQ_BITS - HIST_BITS)) - HIST_BIAS
    b = np.clip(b, 0, HIST_BINS - 1)
    if cutoff:
        b = np.where(y_pq == 0, 0, b)
    hist = np.bincount(b.ravel(), minlength=HIST_BINS)

    h, w = y_pq.shape
    h16, w16 = h - h % WG, w - w % WG                    # whole work groups only
    blocks = y_pq[:h16, :w16].reshape(h16 // WG, WG, w16 // WG, WG).swapaxes(1, 2).reshape(-1, WG * WG)
    num = (blocks != 0).sum(axis=1)
    act = num > 0
    sum_pq = (blocks[act].sum(axis=1) // num[act]).sum()
    wg_count, wg_active = blocks.shape[0], int(act.sum())
    frame_max = float(mpq.max())
    return hist, sum_pq, wg_count, wg_active, frame_max


class Placebo:
    """update_peak_buf(): measure_peak, epsilon, IIR, scene-change hysteresis."""
    def __init__(self, percentile, smoothing, low, high):
        self.p, self.k = percentile, 1 - np.exp(-1 / smoothing)
        self.low, self.high = low * 1e-2, high * 1e-2
        self.avg = self.peak = None

    def measure_peak(self, hist, frame_max):
        if self.p <= 0 or self.p >= 100:
            return frame_max
        total = int(hist.sum())
        if not total:
            return frame_max
        target = int(np.ceil(self.p / 100 * total))
        if target >= total:
            return frame_max
        s = 0
        for i in range(HIST_BINS):
            nxt = s + int(hist[i])
            if nxt < target:
                s = nxt
                continue
            lo, hi = s, nxt + 1
            pq_low = ((i + HIST_BIAS) << (PQ_BITS - HIST_BITS)) / PQ_MAX
            pq_high = ((i + 1 + HIST_BIAS) << (PQ_BITS - HIST_BITS)) / PQ_MAX
            if hi > total:
                pq_high = max(frame_max, pq_low)
            return pq_low + (pq_high - pq_low) * (target - lo) / (hi - lo)
        return frame_max

    def frame(self, stats):
        hist, sum_pq, wg_count, wg_active, frame_max = stats
        if wg_active:
            avg = sum_pq / (wg_active * PQ_MAX)
            peak = self.measure_peak(hist, frame_max)
        else:
            avg = peak = 0.0
        eps = 1 / PQ_MAX
        mix = 0.0
        if self.avg is None or not self.avg:
            self.avg, self.peak = avg, peak
        else:
            if abs(avg - self.avg) < eps:
                avg = self.avg
            if abs(peak - self.peak) < eps:
                peak = self.peak
            self.avg += self.k * (avg - self.avg)
            self.peak += self.k * (peak - self.peak)
            bias = wg_active / wg_count
            mix = float(smoothstep(self.low, self.high, bias * abs(avg - self.avg)))
            self.avg += mix * (avg - self.avg)
            self.peak += mix * (peak - self.peak)
        return peak, avg, mix


def frames(video, start, seconds, width):
    vf = (f'scale={width}:-2:in_color_matrix=bt2020:in_range=tv:out_range=pc:flags=bicubic+full_chroma_int,'
          'format=rgb48le')
    probe = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                            'stream=width,height', '-of', 'csv=p=0', video], capture_output=True, text=True)
    sw, sh = (int(x) for x in probe.stdout.strip().splitlines()[0].split(',')[:2])
    h = int(round(sh * width / sw / 2)) * 2
    p = subprocess.Popen(['ffmpeg', '-v', 'error', '-ss', str(start), '-i', video, '-t', str(seconds),
                          '-map', '0:v:0', '-vf', vf, '-f', 'rawvideo', '-'], stdout=subprocess.PIPE)
    n = width * h * 3 * 2
    while True:
        buf = p.stdout.read(n)
        if len(buf) < n:
            break
        yield np.frombuffer(buf, dtype='<u2').reshape(h, width, 3) / 65535.0
    p.wait()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('video')
    ap.add_argument('--start', type=float, required=True)
    ap.add_argument('--seconds', type=float, required=True)
    ap.add_argument('--width', type=int, default=960)
    ap.add_argument('--csv')
    ap.add_argument('--percentile', type=float, default=99.995)
    ap.add_argument('--vpd-percentile', type=float, default=99.995)
    ap.add_argument('--smoothing', type=float, default=20)
    ap.add_argument('--scene-low', type=float, default=1.0)
    ap.add_argument('--scene-high', type=float, default=3.0)
    a = ap.parse_args()

    vpd = Vpd(a.vpd_percentile, a.smoothing, a.scene_low, a.scene_high)
    pl = Placebo(a.percentile, a.smoothing, a.scene_low, a.scene_high)
    rows = []
    for i, rgb in enumerate(frames(a.video, a.start, a.seconds, a.width)):
        v = vpd.frame(cube_hist(rgb))
        p = pl.frame(placebo_stats(rgb))
        rows.append((i, v[0], v[2], vpd.peak, p[0], p[2], pl.peak))
        if i % 240 == 0:
            print(f'frame {i}', file=sys.stderr, flush=True)
    if not rows:
        sys.exit('replay: no frames decoded')
    if a.csv:
        with open(a.csv, 'w', newline='') as f:
            w = csv.writer(f)
            w.writerow(['frame', 'vpd_frame_peak_nits', 'vpd_mix', 'vpd_smoothed_nits',
                        'pl_frame_peak_nits', 'pl_mix', 'pl_smoothed_nits'])
            for r in rows:
                w.writerow([r[0], f'{pq_nits(r[1]):.1f}', f'{r[2]:.3f}', f'{pq_nits(r[3]):.1f}',
                            f'{pq_nits(r[4]):.1f}', f'{r[5]:.3f}', f'{pq_nits(r[6]):.1f}'])
    r = np.array([x[1:] for x in rows], dtype=float)
    n = len(rows)
    vs, ps = r[:, 2], r[:, 5]
    print(f'{n} frames ({n / 24:.0f} s) from {a.start:.0f} s, decoded at {a.width} wide')
    for name, mix, sm in (('vpd', r[:, 1], vs), ('libplacebo', r[:, 4], ps)):
        step = np.abs(np.diff(sm)) * 100
        print(f'{name:11s} full resets {int((mix >= 1).sum()):4d}, partial {int(((mix > 0) & (mix < 1)).sum()):4d}, '
              f'smoothed peak {pq_nits(sm.min()):5.0f}-{pq_nits(sm.max()):5.0f} nits, '
              f'frame-to-frame step mean {step.mean():.2f} / max {step.max():.2f} % PQ')
    d = np.abs(vs - ps) * 100
    print(f'smoothed peak, vpd vs libplacebo: mean difference {d.mean():.2f} % PQ, max {d.max():.2f} % PQ, '
          f'correlation {np.corrcoef(vs, ps)[0, 1]:.3f}')


if __name__ == '__main__':
    main()
