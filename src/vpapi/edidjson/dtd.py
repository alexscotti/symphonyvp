# SPDX-License-Identifier: MIT
"""18-byte Detailed Timing Descriptor (DTD) codec, shared by the base block and CTA-861.

Byte-exact, fully semantic.  Ref: parse-base-block.cpp:986-1160 (detailed_timings),
edid-decode.h:49-85 (struct timings).  Spec: docs/spec/dtd.md.

A descriptor slot is a DTD iff byte0 or byte1 (the pixel clock) is nonzero; otherwise it
is a display/monitor descriptor handled in base.py.
"""

from ._util import EdidError, fit

DTD_LEN = 18

SYNC_SCHEMES = (
    "analog_composite",
    "bipolar_analog_composite",
    "digital_composite",
    "digital_separate",
)

# (flags & 0x61) -> human stereo name (derived; encode uses stereo_raw bits)
_STEREO_NAMES = {
    0x00: "none",
    0x20: "field_sequential_lr",
    0x40: "field_sequential_rl",
    0x21: "interleaved_right_even",
    0x41: "interleaved_left_even",
    0x60: "four_way_interleaved",
    0x61: "side_by_side_interleaved",
}


def is_dtd(slot):
    """True if an 18-byte descriptor slot is a DTD (nonzero pixel clock)."""
    return slot[0] != 0 or slot[1] != 0


def decode(x, annotate=False):
    if len(x) < DTD_LEN:
        raise EdidError("DTD slot too short")
    pixclk_khz = (x[0] | (x[1] << 8)) * 10

    hactive = x[2] | ((x[4] & 0xF0) << 4)
    hblank = x[3] | ((x[4] & 0x0F) << 8)
    vactive = x[5] | ((x[7] & 0xF0) << 4)
    vblank = x[6] | ((x[7] & 0x0F) << 8)

    hfront = x[8] | ((x[11] & 0xC0) << 2)
    hsync = x[9] | ((x[11] & 0x30) << 4)
    vfront = (x[10] >> 4) | ((x[11] & 0x0C) << 2)
    vsync = (x[10] & 0x0F) | ((x[11] & 0x03) << 4)

    h_size = x[12] | ((x[14] & 0xF0) << 4)
    v_size = x[13] | ((x[14] & 0x0F) << 8)
    hborder = x[15]
    vborder = x[16]

    flags = x[17]
    interlaced = bool(flags & 0x80)
    scheme = (flags >> 3) & 0x03
    bit2 = (flags >> 2) & 1
    bit1 = (flags >> 1) & 1

    sync = {"scheme": SYNC_SCHEMES[scheme]}
    if scheme <= 1:  # analog composite / bipolar
        sync["serrate"] = bool(bit2)
        sync["sync_on_green"] = not bool(bit1)
    elif scheme == 2:  # digital composite
        sync["serrate"] = bool(bit2)
        sync["hsync_positive"] = bool(bit1)
    else:  # digital separate
        sync["vsync_positive"] = bool(bit2)
        sync["hsync_positive"] = bool(bit1)

    stereo_raw = (((flags >> 6) & 1) << 2) | (((flags >> 5) & 1) << 1) | (flags & 1)

    out = {
        "type": "detailed_timing",
        "pixel_clock_khz": pixclk_khz,
        "hactive": hactive, "hblank": hblank, "hfront": hfront, "hsync": hsync,
        "vactive": vactive, "vblank": vblank, "vfront": vfront, "vsync": vsync,
        "h_image_size_mm": h_size, "v_image_size_mm": v_size,
        "hborder": hborder, "vborder": vborder,
        "interlaced": interlaced,
        "sync": sync,
        "stereo": stereo_raw,
    }
    if annotate:
        out["_derived"] = _annotate(out, flags)
    return out


def _annotate(d, flags):
    vact = d["vactive"] * (2 if d["interlaced"] else 1)
    htotal = d["hactive"] + d["hblank"]
    vtotal = d["vactive"] + d["vblank"]
    info = {"stereo_name": _STEREO_NAMES.get(flags & 0x61, "reserved")}
    if htotal and vtotal:
        refresh = d["pixel_clock_khz"] * 1000.0 / (htotal * vtotal)
        if d["interlaced"]:
            refresh *= 2
        info["refresh_hz"] = round(refresh, 3)
    info["vactive_display"] = vact
    return info


def encode(d):
    if d["pixel_clock_khz"] % 10:
        raise EdidError("pixel_clock_khz must be a multiple of 10")
    raw = fit(d["pixel_clock_khz"] // 10, 16, "pixel_clock_khz/10")
    for k, bits in (("hactive", 12), ("hblank", 12), ("vactive", 12), ("vblank", 12),
                    ("hfront", 10), ("hsync", 10), ("vfront", 6), ("vsync", 6),
                    ("h_image_size_mm", 12), ("v_image_size_mm", 12),
                    ("hborder", 8), ("vborder", 8)):
        fit(d[k], bits, k)
    fit(d.get("stereo", 0), 3, "stereo")
    x = bytearray(DTD_LEN)
    x[0] = raw & 0xFF
    x[1] = (raw >> 8) & 0xFF

    hactive, hblank = d["hactive"], d["hblank"]
    vactive, vblank = d["vactive"], d["vblank"]
    x[2] = hactive & 0xFF
    x[3] = hblank & 0xFF
    x[4] = (((hactive >> 8) & 0x0F) << 4) | ((hblank >> 8) & 0x0F)
    x[5] = vactive & 0xFF
    x[6] = vblank & 0xFF
    x[7] = (((vactive >> 8) & 0x0F) << 4) | ((vblank >> 8) & 0x0F)

    hfront, hsync = d["hfront"], d["hsync"]
    vfront, vsync = d["vfront"], d["vsync"]
    x[8] = hfront & 0xFF
    x[9] = hsync & 0xFF
    x[10] = ((vfront & 0x0F) << 4) | (vsync & 0x0F)
    x[11] = (((hfront >> 8) & 0x03) << 6) | (((hsync >> 8) & 0x03) << 4) \
        | (((vfront >> 4) & 0x03) << 2) | ((vsync >> 4) & 0x03)

    h_size, v_size = d["h_image_size_mm"], d["v_image_size_mm"]
    x[12] = h_size & 0xFF
    x[13] = v_size & 0xFF
    x[14] = (((h_size >> 8) & 0x0F) << 4) | ((v_size >> 8) & 0x0F)
    x[15] = d["hborder"] & 0xFF
    x[16] = d["vborder"] & 0xFF

    sync = d["sync"]
    scheme = SYNC_SCHEMES.index(sync["scheme"])
    flags = 0
    if d["interlaced"]:
        flags |= 0x80
    flags |= scheme << 3
    if scheme <= 1:
        if sync.get("serrate"):
            flags |= 0x04
        if not sync.get("sync_on_green"):
            flags |= 0x02
    elif scheme == 2:
        if sync.get("serrate"):
            flags |= 0x04
        if sync.get("hsync_positive"):
            flags |= 0x02
    else:
        if sync.get("vsync_positive"):
            flags |= 0x04
        if sync.get("hsync_positive"):
            flags |= 0x02
    stereo_raw = d.get("stereo", 0)
    flags |= ((stereo_raw >> 2) & 1) << 6
    flags |= ((stereo_raw >> 1) & 1) << 5
    flags |= (stereo_raw & 1)
    x[17] = flags
    return bytes(x)
