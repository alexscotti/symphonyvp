# SPDX-License-Identifier: GPL-2.0-or-later
"""scalefilter - the video scaler's filter tables, made here.

The T7's video scaler takes its filters as tables: 33 phases (0 to 1/2 of a
source pixel; the other half is the mirror image), 4 taps down and 8 across.
The kernel's own tables are 7-bit and offer no sharp vertical filter. Its
loader also takes tables from two parameters (aml_media test_pps_v_coef,
test_pps_h_coef_8tap, used while force_pps_vcoef_update / _hcoef_update are
set) and, on this chip, signed 11-bit coefficients (a row sums to 512; word 1
of the table carries 0x4000).

The word layout (seen on the box 2026-12-24: a Catmull-Rom table in this
layout gives the stock bicubic's picture within 3 of 255; the other order
gives no picture): two words a phase for four taps, (c0 << 16) | c1 then
(c2 << 16) | c3, each coefficient in 11 bits, the phases one after the other.
Eight taps: that for taps 0-3 of every phase, then the same for taps 4-7.
Both axes share one precision switch, so both tables are loaded together.

A filter here is a blend, by its sharpness (0 to 10), of the kernel's own
kind (0: Catmull-Rom down, Lanczos a=4 across) and the least-squares fit of
an ideal resampler up to a spatial frequency (10). Sharper keeps more fine
detail and overshoots more at an edge."""
import math

PHASES = 33              # 0 .. 32 of 64ths of a source pixel
ONE = 512                # a row's sum
S11 = 0x4000             # word 1: signed 11-bit coefficients
V_TAPS, H_TAPS = 4, 8
V_CUTOFF, H_CUTOFF = 0.40, 0.42      # the sharpest designs: fitted up to these (cycles / source pixel)
SHARP_MAX = 10


def _offsets(taps):
    """The taps' source positions, relative to the sample left of the output."""
    return list(range(-(taps // 2 - 1), taps // 2 + 1))


def _sinc(x):
    return 1.0 if abs(x) < 1e-12 else math.sin(math.pi * x) / (math.pi * x)


def catmull_rom(x):
    x = abs(x)
    if x < 1:
        return 1.5 * x ** 3 - 2.5 * x ** 2 + 1
    if x < 2:
        return -0.5 * x ** 3 + 2.5 * x ** 2 - 4 * x + 2
    return 0.0


def lanczos(a):
    return lambda x: _sinc(x) * _sinc(x / a) if abs(x) < a else 0.0


def kernel_rows(kernel, taps):
    """A kernel sampled at each phase, each row summing to 1."""
    rows = []
    for p in range(PHASES):
        c = [kernel(o - p / 64.0) for o in _offsets(taps)]
        s = sum(c)
        rows.append([v / s for v in c])
    return rows


def _solve(m, v):
    """Gaussian elimination with partial pivoting: m x = v."""
    n = len(v)
    a = [row[:] + [v[i]] for i, row in enumerate(m)]
    for i in range(n):
        piv = max(range(i, n), key=lambda r: abs(a[r][i]))
        a[i], a[piv] = a[piv], a[i]
        for r in range(i + 1, n):
            f = a[r][i] / a[i][i]
            for k in range(i, n + 1):
                a[r][k] -= f * a[i][k]
    x = [0.0] * n
    for i in range(n - 1, -1, -1):
        x[i] = (a[i][n] - sum(a[i][k] * x[k] for k in range(i + 1, n))) / a[i][i]
    return x


def fitted_rows(cutoff, taps):
    """For each phase, the taps nearest (least squares, over 0 .. cutoff) to a
    resampler that passes every frequency unchanged, with a flat field kept
    exactly (the row sums to 1)."""
    offs = _offsets(taps)
    a = [[_sinc(2 * cutoff * (x - y)) for y in offs] + [1.0] for x in offs] + [[1.0] * taps + [0.0]]
    rows = []
    for p in range(PHASES):
        b = [_sinc(2 * cutoff * (x - p / 64.0)) for x in offs] + [1.0]
        rows.append(_solve(a, b)[:taps])
    return rows


def _blend(soft, sharp, sharpness):
    t = max(0.0, min(1.0, float(sharpness) / SHARP_MAX))
    return [[(1 - t) * a + t * b for a, b in zip(ra, rb)] for ra, rb in zip(soft, sharp)]


def quantise(rows, one=ONE):
    """Whole coefficients, each row summing to `one` exactly: what rounding
    leaves goes on the largest tap. The last row (phase 1/2) is its own mirror
    image: its left half is rounded to sum to half of `one` and mirrored."""
    out = []
    for r in rows[:-1]:
        q = [int(round(v * one)) for v in r]
        q[max(range(len(q)), key=lambda i: q[i])] += one - sum(q)
        out.append(q)
    r = rows[-1]
    n = len(r)
    half = [int(round((r[i] + r[n - 1 - i]) / 2 * one)) for i in range(n // 2)]
    half[-1] += one // 2 - sum(half)
    out.append(half + half[::-1])
    return out


def vertical_rows(sharpness):
    return quantise(_blend(kernel_rows(catmull_rom, V_TAPS), fitted_rows(V_CUTOFF, V_TAPS), sharpness))


def horizontal_rows(sharpness):
    return quantise(_blend(kernel_rows(lanczos(4), H_TAPS), fitted_rows(H_CUTOFF, H_TAPS), sharpness))


def _pairs(rows, first):
    words = []
    for r in rows:
        words.append(((r[first] & 0x7ff) << 16) | (r[first + 1] & 0x7ff))
        words.append(((r[first + 2] & 0x7ff) << 16) | (r[first + 3] & 0x7ff))
    return words


def table_words(rows):
    """The kernel parameter's words for a table of 4 or 8 taps."""
    taps = len(rows[0])
    words = [taps, S11 | PHASES]
    for first in range(0, taps, 4):
        words += _pairs(rows, first)
    return words


def param_text(words):
    """As the kernel shows an array parameter, so that what is held can be compared."""
    return ','.join(str(w) for w in words)


def tables(v_sharpness, h_sharpness):
    """(vertical, horizontal) parameter texts for the two sharpness settings."""
    return (param_text(table_words(vertical_rows(v_sharpness))),
            param_text(table_words(horizontal_rows(h_sharpness))))


# ---- what a table does (tests, documentation) ----

def _all_phases(rows):
    return rows + [r[::-1] for r in rows[-2::-1]]


def kept(rows, f):
    """(mean, least) over the phases of the contrast kept at f cycles a source pixel."""
    offs = _offsets(len(rows[0]))
    one = float(sum(rows[0]))
    h = []
    for r in _all_phases(rows):
        re = sum(c * math.cos(2 * math.pi * f * o) for c, o in zip(r, offs)) / one
        im = sum(c * math.sin(2 * math.pi * f * o) for c, o in zip(r, offs)) / one
        h.append(math.hypot(re, im))
    return sum(h) / len(h), min(h)


def overshoot(rows):
    """The furthest a step's picture goes past its two levels, as a share of the step."""
    n = len(rows[0])
    one = float(sum(rows[0]))
    worst = 0.0
    for r in _all_phases(rows):
        for k in range(n + 1):
            y = sum(r[k:]) / one
            worst = max(worst, y - 1, -y)
    return worst
