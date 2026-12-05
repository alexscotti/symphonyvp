# SPDX-License-Identifier: MIT
"""EDID manufacturer ID <-> 3-letter PNP code.

Bytes 8-9 of the base block pack three 5-bit letters big-endian; bit 15 (top bit of
byte 8) is reserved and should be 0.  Ref: parse-base-block.cpp:17 (manufacturer_name).

  char0 = bits 6..2 of byte8
  char1 = bits 1..0 of byte8 (high) | bits 7..5 of byte9 (low)
  char2 = bits 4..0 of byte9
  letter = chr(value + 0x40)   # 1->'A' .. 26->'Z', 0->'@'
"""

from ._util import EdidError


def decode(b0, b1):
    """(byte8, byte9) -> (pnp_string, reserved_top_bit)."""
    c0 = (b0 & 0x7C) >> 2
    c1 = ((b0 & 0x03) << 3) | ((b1 & 0xE0) >> 5)
    c2 = b1 & 0x1F
    pnp = "".join(chr(c + 0x40) for c in (c0, c1, c2))
    reserved_bit = (b0 & 0x80) >> 7
    return pnp, reserved_bit


def encode(pnp, reserved_bit=0):
    """(pnp_string, reserved_top_bit) -> (byte8, byte9)."""
    if len(pnp) != 3:
        raise EdidError("manufacturer PNP code must be exactly 3 characters: %r" % (pnp,))
    vals = []
    for ch in pnp:
        v = ord(ch) - 0x40
        if not 0 <= v <= 0x1F:
            raise EdidError("manufacturer character out of range: %r" % (ch,))
        vals.append(v)
    c0, c1, c2 = vals
    b0 = ((reserved_bit & 1) << 7) | (c0 << 2) | (c1 >> 3)
    b1 = ((c1 & 0x07) << 5) | c2
    return b0, b1
