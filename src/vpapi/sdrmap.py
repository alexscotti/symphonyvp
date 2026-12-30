# SPDX-License-Identifier: GPL-2.0-or-later
"""sdrmap - the curves that map an SDR picture into the output's format.

The kernel (patch 0031, aml_media vp_sdr_map) takes SDR video to light, from
BT.709 to BT.2020 primaries, and back to a signal, with two tables made here:

  vp_sdr_eo  the signal to light: 143 points, at 0 to 16 and then every 8th of
             1024 steps of the signal, each a float (5 bits of exponent, 14 of
             mantissa) with full light at 2^32
  vp_sdr_oe  light to the output's signal: 149 points on the HDR block's light
             axis (the kernel's gen_oe_x_val), 12 bits

The second is made for the first as the chip reads it, in straight lines
between its points, so a grey comes back as it went in (within one 12-bit code).
"""
import bisect
import zlib

EO_X = [i / 1024 for i in range(17)] + [(16 + 8 * k) / 1024 for k in range(1, 127)]
OE_X = [x / 2 ** 32 for x in (
    [0] + [2 ** (i + 3) for i in range(1, 8)]
    + [2 ** (j - 2) * i + 2 ** j for j in range(11, 20) for i in range(4)]
    + [2 ** (j - 3) * i + 2 ** j for j in range(20, 31) for i in range(8)]
    + [2 ** 27 * i + 2 ** 31 for i in range(16)] + [2 ** 32 - 1])]


def line(xs, ys, x):
    """ys at x, in straight lines between the points xs; held past the ends."""
    x = min(max(x, xs[0]), xs[-1])
    i = min(max(bisect.bisect_right(xs, x) - 1, 0), len(xs) - 2)
    return ys[i] + (ys[i + 1] - ys[i]) * (x - xs[i]) / ((xs[i + 1] - xs[i]) or 1)


def eo_code(light):
    """A share of full light as the EOTF table's float."""
    v = min(int(round(light * 2 ** 32)), 2 ** 32 - 1)
    if v < 1:
        return 0
    e = v.bit_length() - 1
    return min((e << 14) | ((v << 14 >> e) & 0x3fff), 0x7ffff)


def eo_light(code):
    return 2.0 ** (code >> 14) * (1 + (code & 0x3fff) / 16384) / 2 ** 32 if code else 0.0


def pq(nits):
    y = (max(nits, 0) / 10000) ** (2610 / 16384)
    return ((3424 / 4096 + 2413 / 128 * y) / (1 + 2392 / 128 * y)) ** (2523 / 32)


def curves(gamma, white, black=0, pq_white=None):
    """(vp_sdr_eo, vp_sdr_oe) for a display gamma ('2.2', '2.4' or 'bt1886',
    which uses white and black, nits): the picture back at the same gamma, or
    with pq_white in PQ with SDR's white at that many nits."""
    if gamma == 'bt1886':
        black = min(max(black, 0), white / 2)
        g, rw, rb = 2.4, white ** (1 / 2.4), black ** (1 / 2.4)
        b = rb / (rw - rb)
    else:
        g, b = float(gamma), 0
    eo = [eo_code(((x + b) / (1 + b)) ** g) for x in EO_X]
    light = [eo_light(c) for c in eo]
    oe = []
    for x in OE_X:
        v = line(light, EO_X, x)
        oe.append(min(4095, int(round(4095 * (pq(pq_white * v ** g) if pq_white else v)))))
    return eo, oe


def token(eo, oe):
    """vp_sdr_map's value for these curves: never 0, and another for others, so
    the kernel loads them when they change."""
    return zlib.crc32(repr((eo, oe)).encode()) or 1
