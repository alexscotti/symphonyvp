#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""vpcheck - measure a recording made by vpcap. Each command prints a JSON
verdict and exits 0 when it passes, 1 when it does not.

  vpcheck.py frames  DIR --input N
      the frame stamps of one input: every frame readable, none dropped, none
      repeated (a clip that loops is a jump, not a fault)
  vpcheck.py latency DIR --ref A --out B [--expect-frames F]
      the time from a frame arriving at input A to the same frame arriving at
      input B, by the card's clock; steady means the same for every frame
  vpcheck.py same    DIR --ref A --out B [--tolerance 1]
      the same frames on both inputs, code value for code value (bypass)
  vpcheck.py patches DIR --input N --clip CLIP.json
      the level of the clip's patches on every frame, and for every change of
      scene the frame on which the reference patch's level moved

The inputs are numbered as vpcap numbers them. In the usual rig one input is
fed what goes into the box (the reference) and another what comes out of it.
"""
import argparse
import json
import os
import statistics
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vpframe    # noqa: E402
import vpcapture  # noqa: E402


def parse_rect(s):
    """x,y,w,h,source_w,source_h: where the source picture lies in the recorded one."""
    if not s:
        return None
    v = [float(x) for x in s.split(',')]
    if len(v) != 6:
        raise argparse.ArgumentTypeError('rect is x,y,w,h,source_w,source_h')
    return tuple(v)


def stamps(cap, rect=None):
    got = cap.counters(rect)
    return vpframe.unwrap([g[0] if g else None for g in got]), [g[1] if g else None for g in got]


def check_frames(cap, rect=None):
    counters, _ = stamps(cap, rect)
    rep = vpframe.sequence_report(counters)
    rep['not_stored'] = cap.info.get('not_stored', 0)
    rep['no_signal_frames'] = cap.info.get('no_signal_frames', 0)
    rep['segments'] = len(cap.segments)
    rep['events'] = rep['events'][:50]
    rep['pass'] = (rep['frames'] > 0 and rep['unreadable'] == 0 and rep['repeats'] == 0 and rep['drops'] == 0
                   and rep['not_stored'] == 0)
    return rep


def check_latency(ref, out, ref_rect=None, out_rect=None, expect_frames=None, steady_ns=1000000):
    a, _ = stamps(ref, ref_rect)
    b, _ = stamps(out, out_rect)
    pairs = vpframe.pair_by_counter(a, b)
    if not pairs:
        return {'pass': False, 'pairs': 0, 'why': 'no frame is on both inputs'}
    d = [out.time_ns(j) - ref.time_ns(i) for i, j in pairs]
    frame_ns = statistics.median(ref.duration_ns(i) for i, _ in pairs) or None
    rep = {'pairs': len(pairs), 'ns_min': min(d), 'ns_median': int(statistics.median(d)), 'ns_max': max(d),
           'frame_ns': frame_ns, 'steady': max(d) - min(d) <= steady_ns}
    if frame_ns:
        rep['frames_median'] = round(statistics.median(d) / frame_ns, 3)
    rep['pass'] = rep['steady']
    if expect_frames is not None and frame_ns:
        rep['expect_frames'] = expect_frames
        rep['pass'] = rep['pass'] and abs(statistics.median(d) / frame_ns - expect_frames) <= 0.5
    return rep


def check_same(ref, out, tolerance=1, ref_rect=None, out_rect=None):
    a, _ = stamps(ref, ref_rect)
    b, _ = stamps(out, out_rect)
    pairs = vpframe.pair_by_counter(a, b)
    rep = {'pairs': len(pairs), 'tolerance': tolerance, 'worst': 0, 'worst_frame': None, 'differing_frames': 0}
    if not pairs:
        return dict(rep, **{'pass': False, 'why': 'no frame is on both inputs'})
    for i, j in pairs:
        sa, sb = ref.segment(i), out.segment(j)
        if (sa['width'], sa['rows'], sa['pixel_format']) != (sb['width'], sb['rows'], sb['pixel_format']):
            return dict(rep, **{'pass': False, 'why': 'the two inputs differ in size or format',
                                'ref': [sa['width'], sa['height'], sa['pixel_format']],
                                'out': [sb['width'], sb['height'], sb['pixel_format']]})
        worst = 0
        for pa, pb in zip(ref.planes(i), out.planes(j)):
            worst = max(worst, int(np.abs(pa.astype(np.int32) - pb.astype(np.int32)).max()))
        if worst > tolerance:
            rep['differing_frames'] += 1
        if worst > rep['worst']:
            rep['worst'], rep['worst_frame'] = worst, [i, j]
    rep['pass'] = rep['worst'] <= tolerance
    return rep


def check_patches(cap, clip, rect=None, moved=4.0):
    """Patch levels per frame; for each scene change, when the reference patch's level moved.

    The reference patch is the same in every scene of a clip, so its level out
    of the box moves only because the box's curve moved. With look-ahead the
    curve should move on the frame of the cut: offset 0.
    """
    counters, scenes = stamps(cap, rect)
    sx = sy = 1.0
    ox = oy = 0.0
    if rect:
        ox, oy, sx, sy = rect[0], rect[1], rect[2] / rect[4], rect[3] / rect[5]
    names = [n for n in clip['patches'] if n not in ('stamp', 'picture')]
    levels = {n: [] for n in names}
    for i in range(len(cap)):
        y = cap.luma(i)
        for n in names:
            x, yy, w, h = clip['patches'][n]
            levels[n].append(round(vpframe.patch_mean(y, ox + x * sx, oy + yy * sy, w * sx, h * sy), 2))
    rep = {'frames': len(cap), 'patches': names, 'cuts': []}
    ref = levels.get('reference')
    if ref:
        # the frames where the scene id changes, and the nearest frame where the reference level steps
        steps = [i for i in range(1, len(ref)) if abs(ref[i] - ref[i - 1]) >= moved]
        for i in range(1, len(scenes)):
            if scenes[i] is None or scenes[i - 1] is None or scenes[i] == scenes[i - 1]:
                continue
            near = min(steps, key=lambda s: abs(s - i)) if steps else None
            rep['cuts'].append({'frame': i, 'counter': counters[i], 'scene': scenes[i],
                                'reference_before': ref[i - 1], 'reference_after': ref[i],
                                'reference_moved_at': None if near is None else near - i})
        rep['reference_min'], rep['reference_max'] = min(ref), max(ref)
        rep['reference_steps_off_a_cut'] = len([s for s in steps if not any(c['frame'] == s for c in rep['cuts'])])
    rep['levels'] = levels
    rep['pass'] = bool(ref) and all(c['reference_moved_at'] in (None, 0) for c in rep['cuts']) \
        and rep.get('reference_steps_off_a_cut', 0) == 0
    return rep


def main(argv=None):
    ap = argparse.ArgumentParser(description='Measure a recording made by vpcap.')
    sub = ap.add_subparsers(dest='cmd', required=True)
    for name in ('frames', 'latency', 'same', 'patches'):
        p = sub.add_parser(name)
        p.add_argument('dir')
        if name in ('frames', 'patches'):
            p.add_argument('--input', type=int, required=True)
            p.add_argument('--rect', type=parse_rect, help='x,y,w,h,source_w,source_h when the box moved or scaled the picture')
        else:
            p.add_argument('--ref', type=int, required=True)
            p.add_argument('--out', type=int, required=True)
            p.add_argument('--out-rect', type=parse_rect)
        if name == 'latency':
            p.add_argument('--expect-frames', type=float)
        if name == 'same':
            p.add_argument('--tolerance', type=int, default=1)
        if name == 'patches':
            p.add_argument('--clip', required=True, help="the clip's .json, written by vppattern")
            p.add_argument('--no-levels', action='store_true', help='leave the per-frame levels out of the verdict')
    a = ap.parse_args(argv)
    if a.cmd == 'frames':
        rep = check_frames(vpcapture.Capture(a.dir, a.input), a.rect)
    elif a.cmd == 'latency':
        rep = check_latency(vpcapture.Capture(a.dir, a.ref), vpcapture.Capture(a.dir, a.out), None, a.out_rect, a.expect_frames)
    elif a.cmd == 'same':
        rep = check_same(vpcapture.Capture(a.dir, a.ref), vpcapture.Capture(a.dir, a.out), a.tolerance, None, a.out_rect)
    else:
        with open(a.clip) as f:
            clip = json.load(f)
        rep = check_patches(vpcapture.Capture(a.dir, a.input), clip, a.rect)
        if a.no_levels:
            rep.pop('levels')
    print(json.dumps(dict(check=a.cmd, **rep)))
    return 0 if rep['pass'] else 1


if __name__ == '__main__':
    sys.exit(main())
