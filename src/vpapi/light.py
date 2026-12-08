# SPDX-License-Identifier: GPL-2.0-or-later
"""Light modulation: the projector's light level the tone mapper would choose.

With the projector's own dynamic light control (laser dimming, dynamic iris)
off, the box sets the light level L (a share of full light) and raises the
signal by 1/L in linear light: the light on screen stays what the tone curve
asked for, and black falls with L. L can never go below a frame's brightest
output (vpd's `omax`: the curve's output at the frame's peak, as a share of
white), or its highlights clip.

Two choosers over a replay's frames (each {"t": s, "omax": share, "cut": 0/1}):

  oracle  each scene (cut to cut) at the level its brightest frame needs: what
          knowing every scene in full would give (the most that can be gained).
  online  what the box can do live, seeing `window` frames ahead (its
          look-ahead): it starts at what the first window needs; it rises as
          soon as a frame in the window needs more (so a bright moment later in
          a scene raises it inside the scene); at a scene cut it falls at once
          to what the window needs, when that is lower by more than
          `hysteresis` and the level has held for `min_hold_s`; between cuts
          it falls toward what the window needs at most `fall_rate` stops a
          second (0: only at cuts).

A frame's `level`, when present (vpd's `olev`, light_percentile), replaces
its brightest output: the pixels above that percentile are then compressed
into the light (the scene tone mapped for a dimmer display) instead of getting
light of their own.

Both round up to the device's steps (`steps`: the shares of full light it can
set; None: any) and never go below `floor`.
"""
import math

GAIN_FLOOR_NITS = 20      # vpd's output curve puts white no lower than this (vpd.c, output_scale)


def floor_for(display_peak, device_floor=0.0):
    """The lowest level: the device's own, and what the gain LUT can compensate."""
    return min(1.0, max(device_floor, GAIN_FLOOR_NITS / display_peak))


def quantise(level, steps, floor):
    level = min(1.0, max(floor, level))
    if not steps:
        return level
    above = [s for s in sorted(steps) if s >= level - 1e-9]
    return above[0] if above else 1.0


def need(frame, headroom):
    """What a frame needs: its `level` when the level comes from a lower
    percentile than the peak (vpd's `olev`: the pixels above it are compressed,
    not given light), else its brightest output."""
    return min(1.0, (frame['level'] if 'level' in frame else frame['omax']) * headroom)


def oracle(frames, floor, headroom=1.05, steps=None):
    levels, i = [], 0
    while i < len(frames):
        j = i + 1
        while j < len(frames) and not frames[j].get('cut'):
            j += 1
        lv = quantise(max(need(f, headroom) for f in frames[i:j]), steps, floor)
        levels += [lv] * (j - i)
        i = j
    return levels


def online(frames, floor, window=10, headroom=1.05, steps=None, hysteresis=0.1, min_hold_s=2.0,
           fall_rate=0.0):
    levels, cur, changed_at, prev_t = [], 1.0, -1e9, None
    for i, f in enumerate(frames):
        ahead = min(1.0, max(floor, max(need(x, headroom) for x in frames[i:i + window + 1])))
        dt = 0 if prev_t is None else max(0.0, min(1.0, f['t'] - prev_t))
        prev_t = f['t']
        if ahead > cur + 1e-9:
            cur, changed_at = ahead, f['t']            # a brighter frame is coming: rise in time
        elif i == 0 or (f.get('cut') and ahead < cur * (1 - hysteresis)
                        and f['t'] - changed_at >= min_hold_s):
            cur, changed_at = ahead, f['t']            # a darker scene: fall at its cut
        elif fall_rate and ahead < cur:
            cur = max(ahead, cur * 2 ** (-fall_rate * dt))   # darker inside a scene: fall slowly
        levels.append(quantise(cur, steps, floor))
    return levels


def area(frame, level):
    """(share of the frame compressed at this level, its loss in stops averaged
    over the frame) from vpd's per-bin outputs (`n`, `yb`: [[count, output]])."""
    n = frame.get('n') or 0
    if not n or 'yb' not in frame:
        return None
    above = [(c, y) for c, y in frame['yb'] if y > level + 1e-6]
    return (sum(c for c, _ in above) / n, sum(c * math.log2(y / level) for c, y in above) / n)


def area_stats(frames, levels, dts, total):
    """How much of the screen is compressed: time-weighted mean and 95th
    percentile of the share of the frame above the level, and the loss in stops
    averaged over the whole screen (needs vpd's per-bin outputs)."""
    rows = [(dt,) + a for f, lv, dt in zip(frames, levels, dts) if (a := area(f, lv)) is not None]
    if not rows:
        return {}
    shares = sorted(s for _, s, _ in rows)
    return {'screen_compressed_mean': round(sum(dt * s for dt, s, _ in rows) / total, 5),
            'screen_compressed_p95': round(shares[int(0.95 * (len(shares) - 1))], 5),
            'screen_loss_stops': round(sum(dt * l for dt, _, l in rows) / total, 5)}


def stats(frames, levels):
    """Time-weighted: the mean level, the black gained (stops: log2(1/L)), the
    changes (rises, falls, and how many came inside a scene, not at a cut)."""
    if not frames:
        return {}
    dts = [frames[i + 1]['t'] - frames[i]['t'] for i in range(len(frames) - 1)]
    good = sorted(d for d in dts if 0 < d < 1)
    typical = good[len(good) // 2] if good else 1 / 24
    dts = [d if 0 < d < 1 else typical for d in dts] + [typical]   # a gap or a next recording: one frame
    total = sum(dts)
    rises = falls = mid = 0
    for i in range(1, len(levels)):
        if levels[i] != levels[i - 1]:
            rises += levels[i] > levels[i - 1]
            falls += levels[i] < levels[i - 1]
            mid += not frames[i].get('cut')
    # Frames whose brightest output is above the light: their top is compressed
    # (the scene tone mapped for a display of L x the peak), by this many stops.
    over = [(dt, math.log2(f['omax'] / lv)) for f, lv, dt in zip(frames, levels, dts) if f['omax'] > lv + 1e-6]
    return {
        'seconds': round(total, 1),
        'mean_level': round(sum(lv * dt for lv, dt in zip(levels, dts)) / total, 3),
        'black_gain_stops': round(sum(math.log2(1 / lv) * dt for lv, dt in zip(levels, dts)) / total, 2),
        'share_at_half_or_less': round(sum(dt for lv, dt in zip(levels, dts) if lv <= 0.5) / total, 3),
        'changes_per_hour': round((rises + falls) * 3600 / total, 1),
        'rises': rises, 'falls': falls, 'changes_inside_scenes': mid,
        **area_stats(frames, levels, dts, total),
        'compressed_share': round(sum(dt for dt, _ in over) / total, 3),
        'compressed_stops_mean': round(sum(dt * st for dt, st in over) / sum(dt for dt, _ in over), 2) if over else 0,
    }
