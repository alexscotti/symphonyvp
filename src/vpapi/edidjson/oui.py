# SPDX-License-Identifier: MIT
"""IEEE OUI registry used by CTA-861 vendor-specific blocks.

Transcribed from edid-decode/oui.h.  On the wire a 24-bit OUI is stored
LITTLE-ENDIAN (LSB first): wire bytes [x0, x1, x2] -> oui = x0 | x1<<8 | x2<<16.
Ref: edid-decode.cpp:790 (data_block_oui).
"""

# numeric OUI -> short vendor name
OUI_NAMES = {
    0x000C03: "HDMI",
    0xC45DD8: "HDMI Forum",
    0x90848B: "HDR10+",
    0x00001A: "AMD",
    0x00044B: "NVIDIA",
    0x000C6E: "ASUS",
    0x0010FA: "Apple",
    0x0014B9: "MSTAR",
    0x00D046: "Dolby",
    0x00E047: "InFocus",
    0xCA125C: "Microsoft",
    0x0012FA: "THX",
    0x1ABBFB: "UHD Alliance",
    0x3A0292: "VESA",
}


def name(oui):
    return OUI_NAMES.get(oui)


def oui_from_wire(b3):
    """3 wire bytes -> 24-bit OUI integer (little-endian)."""
    return b3[0] | (b3[1] << 8) | (b3[2] << 16)


def oui_to_wire(oui):
    """24-bit OUI integer -> 3 wire bytes (little-endian)."""
    return bytes([oui & 0xFF, (oui >> 8) & 0xFF, (oui >> 16) & 0xFF])


def oui_to_str(oui):
    """24-bit OUI -> canonical 'XX-XX-XX' big-endian display string."""
    return "%02X-%02X-%02X" % ((oui >> 16) & 0xFF, (oui >> 8) & 0xFF, oui & 0xFF)


def str_to_oui(s):
    """'XX-XX-XX' (or 'XXXXXX') big-endian display string -> 24-bit OUI."""
    return int(s.replace("-", ""), 16)
