#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""make_edid.py - the EDID the SymphonyVP Cube's HDMI input presents to a source.

Written from the EDID 1.3 / CTA-861 layout, no template. What it advertises is
what the processor can take in on the T7's HDMI 2.0 input:

  - 3840x2160 and 4096x2160 at 24/25/30/50/60 Hz (4:2:0 for the 50/60 modes),
    1920x1080 at 24/25/30/50/60, 1080i 50/60, 720p60; preferred 3840x2160p60
  - RGB, YCbCr 4:4:4 / 4:2:2, 10 and 12 bit; up to 600 MHz (HDMI Forum VSDB, SCDC)
  - BT.2020 colorimetry; HDR static metadata: SDR, HDR, PQ (HDR10), HLG
  - stereo LPCM audio (sources refuse a sink with no audio at all)
  - no HDR10+; no Dolby Vision here (vpapi's Dolby Vision setting adds its block)

  make_edid.py [out.bin]      (default: symphonyvp.bin beside this file)
Check: edid-decode -c out.bin  (conformity must PASS)
"""
import os
import sys


def pnp(code):
    v = 0
    for ch in code:
        v = (v << 5) | (ord(ch) - ord('A') + 1)
    return v.to_bytes(2, 'big')


def chroma(rx, ry, gx, gy, bx, by, wx, wy):
    q = [round(c * 1024) for c in (rx, ry, gx, gy, bx, by, wx, wy)]
    lo1 = ((q[0] & 3) << 6) | ((q[1] & 3) << 4) | ((q[2] & 3) << 2) | (q[3] & 3)
    lo2 = ((q[4] & 3) << 6) | ((q[5] & 3) << 4) | ((q[6] & 3) << 2) | (q[7] & 3)
    return bytes([lo1, lo2] + [c >> 2 for c in q])


def dtd(clock_khz, ha, hb, hfp, hs, va, vb, vfp, vs, hmm, vmm, flags):
    c = clock_khz // 10
    return bytes([
        c & 0xff, c >> 8,
        ha & 0xff, hb & 0xff, ((ha >> 8) << 4) | (hb >> 8),
        va & 0xff, vb & 0xff, ((va >> 8) << 4) | (vb >> 8),
        hfp & 0xff, hs & 0xff, ((vfp & 0xf) << 4) | (vs & 0xf),
        ((hfp >> 8) << 6) | ((hs >> 8) << 4) | ((vfp >> 4) << 2) | (vs >> 4),
        hmm & 0xff, vmm & 0xff, ((hmm >> 8) << 4) | (vmm >> 8),
        0, 0, flags])


def text_desc(tag, text):
    t = text.encode('ascii')[:13]
    if len(t) < 13:
        t += b'\n' + b' ' * (12 - len(t))
    return bytes([0, 0, 0, tag, 0]) + t


def checksum(block):
    return bytes([(-sum(block)) & 0xff])


def base_block():
    b = bytes([0, 255, 255, 255, 255, 255, 255, 0])
    b += pnp('SVP') + (1).to_bytes(2, 'little') + (0).to_bytes(4, 'little')
    b += bytes([0, 2026 - 1990, 1, 3])                    # week, year, EDID 1.3
    b += bytes([0x80, 160, 90, 120])                       # digital; 160x90 cm; gamma 2.2
    b += bytes([0x0E])                                     # sRGB default, preferred timing, RGB+YCbCr
    b += chroma(0.640, 0.330, 0.300, 0.600, 0.150, 0.060, 0.3127, 0.3290)   # BT.709 / sRGB
    b += bytes([0x20, 0x00, 0x00])                         # established: 640x480@60
    b += bytes([0x01, 0x01] * 8)                           # no standard timings
    # 3840x2160p60 (CTA VIC 97): 594 MHz, H 3840+176+88+296, V 2160+8+10+72, +H +V
    b += dtd(594000, 3840, 560, 176, 88, 2160, 90, 8, 10, 1600, 900, 0x1E)
    b += bytes([0, 0, 0, 0xFD, 0, 23, 61, 26, 140, 60, 0x00, 0x0A]) + b' ' * 6   # range limits
    b += text_desc(0xFC, 'SymphonyVP')
    b += bytes([0, 0, 0, 0x10, 0]) + bytes(13)             # dummy descriptor
    b += bytes([1])                                        # one extension
    assert len(b) == 127
    return b + checksum(b)


def db(tag, payload):
    assert len(payload) <= 31
    return bytes([(tag << 5) | len(payload)]) + payload


def ext_db(ext_tag, payload):
    return db(7, bytes([ext_tag]) + payload)


def cta_block():
    vics = [97, 96, 102, 101, 93, 94, 95, 98, 99, 100, 16, 31, 32, 33, 34, 5, 20, 4]
    blocks = b''
    blocks += db(2, bytes(vics))                                     # video
    blocks += db(1, bytes([0x09, 0x07, 0x07]))                       # LPCM 2ch, 32-48 kHz, 16/20/24 bit
    blocks += db(4, bytes([0x01, 0x00, 0x00]))                       # speakers: FL/FR
    blocks += db(3, bytes([0x03, 0x0C, 0x00, 0x10, 0x00, 0x38, 300 // 5]))        # HDMI VSDB: 1.0.0.0, 30/36 bit, Y444, 300 MHz
    blocks += db(3, bytes([0xD8, 0x5D, 0xC4, 0x01, 600 // 5, 0x80, 0x01]))         # HF-VSDB: 600 MHz, SCDC, 10-bit 4:2:0
    blocks += ext_db(5, bytes([0xC0, 0x00]))                         # colorimetry: BT.2020 RGB + YCC
    blocks += ext_db(0, bytes([0xCA]))                               # video capability: QY QS, IT/CE underscan
    blocks += ext_db(15, bytes([0x0F]))                              # 4:2:0 for the first four SVDs (4K 50/60)
    blocks += ext_db(6, bytes([0x0F, 0x01]))                         # HDR static: SDR, HDR, PQ, HLG; type 1
    head = bytes([0x02, 0x03, 4 + len(blocks), 0xF1])               # underscan, audio, 444, 422, 1 native DTD
    b = head + blocks
    b += bytes(127 - len(b))
    return b + checksum(b)


def main():
    out = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), 'symphonyvp.bin')
    data = base_block() + cta_block()
    assert len(data) == 256
    with open(out, 'wb') as f:
        f.write(data)
    print(f'{out}: {len(data)} bytes')


if __name__ == '__main__':
    main()
