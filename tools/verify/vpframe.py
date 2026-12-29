#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""vpframe - what the verification tools share: the frame stamp, PQ, and the
raw frame layouts.

The stamp is how a captured frame is told from its neighbours. Every frame of
a pattern clip carries a 16-bit frame counter and an 8-bit scene id as a grid
of big flat luma blocks, 17 across and 2 down:

    row 0:  ONE  c15 c14 ... c0                    (counter, high bit first)
    row 1:  ZERO s7 ... s0  k7 ... k0              (scene id, then a CRC-8)

ONE and ZERO are always light and always dark. A reader thresholds every block
half way between those two, so the stamp reads the same after tone mapping, a
range change or a bit depth change, as long as light stays lighter than dark.
The CRC (over counter and scene) tells a damaged or absent stamp from a real
one. The blocks are a twentieth of the picture's width (96 pixels at 1080p), a
multiple of 16, so 4:2:0 and compression leave their centres alone; only the
centre half of each block is read. The light level is modest (about 50 nits in
PQ) so the stamp does not become the brightest thing in the picture.

The grid sits in the middle of the picture. A reader may be given the active
picture's rectangle when the box has moved or scaled it.
"""
import numpy as np

COLS, ROWS = 17, 2
COUNTER_BITS, SCENE_BITS, CRC_BITS = 16, 8, 8
COUNTER_MOD = 1 << COUNTER_BITS

# 10-bit limited-range luma of the stamp's two levels, and neutral chroma
STAMP_DARK, STAMP_LIGHT = 64, 512
CHROMA_NEUTRAL = 512


def crc8(value, bits=24):
    """CRC-8 (polynomial 0x07) of the low `bits` bits of value, high bit first."""
    crc = 0
    for i in range(bits - 1, -1, -1):
        crc ^= ((value >> i) & 1) << 7
        crc = ((crc << 1) ^ 0x07) & 0xff if crc & 0x80 else (crc << 1) & 0xff
    return crc


def stamp_bits(counter, scene):
    """The 34 blocks as a (2, 17) array of 0 / 1."""
    counter &= COUNTER_MOD - 1
    scene &= 0xff
    k = crc8((counter << 8) | scene)
    row0 = [1] + [(counter >> i) & 1 for i in range(15, -1, -1)]
    row1 = [0] + [(scene >> i) & 1 for i in range(7, -1, -1)] + [(k >> i) & 1 for i in range(7, -1, -1)]
    return np.array([row0, row1], dtype=np.uint8)


def stamp_geometry(width, height, rect=None):
    """(x0, y0, block) of the grid in a picture, or where it lies when the picture
    (source_w x source_h) has been put at rect = (x, y, w, h, source_w, source_h)."""
    if rect is None:
        block = max(16, (width // 20) // 16 * 16)
        x0 = ((width - COLS * block) // 2) // 16 * 16
        y0 = ((height - ROWS * block) // 2) // 16 * 16
        return x0, y0, block
    # the grid as it was drawn in a picture the size of the source, then mapped into rect
    rx, ry, rw, rh, sw, sh = rect
    sx0, sy0, sb = stamp_geometry(sw, sh)
    return rx + sx0 * rw / sw, ry + sy0 * rh / sh, (sb * rw / sw, sb * rh / sh)


def draw_stamp(luma, counter, scene, dark=STAMP_DARK, light=STAMP_LIGHT):
    """Draw the stamp into a luma plane (2-D array), in place."""
    h, w = luma.shape
    x0, y0, b = stamp_geometry(w, h)
    bits = stamp_bits(counter, scene)
    for r in range(ROWS):
        for c in range(COLS):
            luma[y0 + r * b:y0 + (r + 1) * b, x0 + c * b:x0 + (c + 1) * b] = light if bits[r, c] else dark
    return x0, y0, b


def read_stamp(luma, rect=None, min_contrast=16):
    """Read the stamp from a luma plane.

    rect = (x, y, w, h, source_w, source_h): where the source picture now lies,
    when the box has moved or scaled it. Returns (counter, scene), or None when
    there is no readable stamp (too little contrast, or the CRC does not match).
    """
    h, w = luma.shape
    x0, y0, b = stamp_geometry(w, h, rect)
    bw, bh = b if isinstance(b, tuple) else (b, b)
    level = np.empty((ROWS, COLS))
    for r in range(ROWS):
        for c in range(COLS):
            xa, xb = int(round(x0 + (c + 0.25) * bw)), int(round(x0 + (c + 0.75) * bw))
            ya, yb = int(round(y0 + (r + 0.25) * bh)), int(round(y0 + (r + 0.75) * bh))
            if xa < 0 or ya < 0 or xb > w or yb > h or xb <= xa or yb <= ya:
                return None
            level[r, c] = luma[ya:yb, xa:xb].mean()
    one, zero = level[0, 0], level[1, 0]
    if one - zero < min_contrast:
        return None
    bits = (level > (one + zero) / 2).astype(int)
    counter = int(''.join(map(str, bits[0, 1:])), 2)
    scene = int(''.join(map(str, bits[1, 1:9])), 2)
    k = int(''.join(map(str, bits[1, 9:])), 2)
    if k != crc8((counter << 8) | scene):
        return None
    return counter, scene


def unwrap(counters):
    """Counters as read, frame after frame (None where unreadable), made
    continuous across the 16-bit wrap. None stays None."""
    out, last, base = [], None, 0
    for c in counters:
        if c is None:
            out.append(None)
            continue
        if last is not None and c < last and last - c > COUNTER_MOD // 2:
            base += COUNTER_MOD
        last = c
        out.append(base + c)
    return out


def sequence_report(counters):
    """Drops and repeats in a list of unwrapped counters (None = unreadable).

    A repeat is a frame with the counter of the frame before it; a drop is a
    jump forward by more than one (it counts the frames missing). Anything else
    (a jump backward, as when a clip loops) is listed under 'jumps'.
    """
    rep = {'frames': len(counters), 'unreadable': 0, 'repeats': 0, 'drops': 0,
           'jumps': [], 'events': []}
    last = None
    for i, c in enumerate(counters):
        if c is None:
            rep['unreadable'] += 1
            continue
        if last is not None:
            d = c - last
            if d == 0:
                rep['repeats'] += 1
                rep['events'].append({'frame': i, 'kind': 'repeat', 'counter': c})
            elif d > 1:
                rep['drops'] += d - 1
                rep['events'].append({'frame': i, 'kind': 'drop', 'counter': c, 'missing': d - 1})
            elif d < 0:
                rep['jumps'].append({'frame': i, 'from': last, 'to': c})
        last = c
    return rep


def pair_by_counter(a, b):
    """Frames of two captures that show the same source frame.

    a, b: unwrapped counters per captured frame. Returns a list of
    (index_in_a, index_in_b), each source frame once (its first appearance in
    each capture), in order.
    """
    first_b = {}
    for j, c in enumerate(b):
        if c is not None and c not in first_b:
            first_b[c] = j
    pairs, seen = [], set()
    for i, c in enumerate(a):
        if c is not None and c not in seen and c in first_b:
            seen.add(c)
            pairs.append((i, first_b[c]))
    return pairs


# --- PQ (SMPTE ST 2084) ---

_M1, _M2 = 2610 / 16384, 2523 / 4096 * 128
_C1, _C2, _C3 = 3424 / 4096, 2413 / 4096 * 32, 2392 / 4096 * 32


def pq_encode(nits):
    """Light in nits to the PQ signal, 0 to 1."""
    y = np.clip(np.asarray(nits, dtype=np.float64) / 10000.0, 0, 1) ** _M1
    return ((_C1 + _C2 * y) / (1 + _C3 * y)) ** _M2


def pq_decode(signal):
    """The PQ signal, 0 to 1, to light in nits."""
    e = np.clip(np.asarray(signal, dtype=np.float64), 0, 1) ** (1 / _M2)
    return 10000.0 * (np.maximum(e - _C1, 0) / (_C2 - _C3 * e)) ** (1 / _M1)


def luma_code(signal, bits=10):
    """A signal, 0 to 1, as a limited-range luma code."""
    return int(round((16 + 219 * float(signal)) * (1 << (bits - 8))))


def nits_code(nits, bits=10):
    """Grey of this many nits as a limited-range PQ luma code."""
    return luma_code(pq_encode(nits), bits)


# --- raw frame layouts ---

def v210_row_bytes(width):
    """Bytes in a line of v210 (10-bit 4:2:2): 48 pixels in 128 bytes, lines padded to that."""
    return (width + 47) // 48 * 128


def v210_unpack(buf, width, height):
    """v210 to (Y, Cb, Cr): 10-bit, Y full width, Cb and Cr half width."""
    rb = v210_row_bytes(width)
    words = np.frombuffer(buf, dtype='<u4', count=rb // 4 * height).reshape(height, rb // 4)
    a, b, c = words & 0x3ff, (words >> 10) & 0x3ff, (words >> 20) & 0x3ff
    # per four words (6 pixels): Cb0 Y0 Cr0 | Y1 Cb1 Y2 | Cr1 Y3 Cb2 | Y4 Cr2 Y5
    n = rb // 16
    y = np.empty((height, n * 6), dtype=np.uint16)
    cb = np.empty((height, n * 3), dtype=np.uint16)
    cr = np.empty((height, n * 3), dtype=np.uint16)
    y[:, 0::6], y[:, 1::6], y[:, 2::6] = b[:, 0::4], a[:, 1::4], c[:, 1::4]
    y[:, 3::6], y[:, 4::6], y[:, 5::6] = b[:, 2::4], a[:, 3::4], c[:, 3::4]
    cb[:, 0::3], cb[:, 1::3], cb[:, 2::3] = a[:, 0::4], b[:, 1::4], c[:, 2::4]
    cr[:, 0::3], cr[:, 1::3], cr[:, 2::3] = c[:, 0::4], a[:, 2::4], b[:, 3::4]
    return y[:, :width], cb[:, :(width + 1) // 2], cr[:, :(width + 1) // 2]


def v210_pack(y, cb, cr):
    """(Y, Cb, Cr) 10-bit 4:2:2 to v210 bytes (the inverse of v210_unpack; for tests)."""
    height, width = y.shape
    rb = v210_row_bytes(width)
    n = rb // 16
    yp = np.zeros((height, n * 6), dtype=np.uint32)
    cbp = np.zeros((height, n * 3), dtype=np.uint32)
    crp = np.zeros((height, n * 3), dtype=np.uint32)
    yp[:, :width], cbp[:, :cb.shape[1]], crp[:, :cr.shape[1]] = y, cb, cr
    words = np.empty((height, n * 4), dtype='<u4')
    words[:, 0::4] = cbp[:, 0::3] | (yp[:, 0::6] << 10) | (crp[:, 0::3] << 20)
    words[:, 1::4] = yp[:, 1::6] | (cbp[:, 1::3] << 10) | (yp[:, 2::6] << 20)
    words[:, 2::4] = crp[:, 1::3] | (yp[:, 3::6] << 10) | (cbp[:, 2::3] << 20)
    words[:, 3::4] = yp[:, 4::6] | (crp[:, 2::3] << 10) | (yp[:, 5::6] << 20)
    return words.tobytes()


def patch_mean(plane, x, y, w, h, inset=0.25):
    """Mean of the middle of a patch (inset from each edge by this share of its size)."""
    xa, xb = int(round(x + inset * w)), int(round(x + (1 - inset) * w))
    ya, yb = int(round(y + inset * h)), int(round(y + (1 - inset) * h))
    return float(plane[ya:yb, xa:xb].mean())
