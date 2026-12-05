# SPDX-License-Identifier: MIT
"""DisplayID codec, used by two EDID extension tags:

  * 0x70  -- the standalone DisplayID Extension Block.  The whole 128-byte page
            (after the magic byte 0) is a DisplayID *section*.
  * 0x40  -- the VESA Display Information Extension (DI-EXT).  This is NOT a
            DisplayID-formatted block; it is a fixed legacy structure with no
            internal checksum.  We model its tag + version byte and preserve the
            body verbatim so it round-trips byte-exact.

Spec: docs/spec/displayid-framing.md, docs/spec/displayid-timings.md.
Refs: parse-displayid-block.cpp, parse-di-ext-block.cpp.

Byte-exactness is enforced exactly like cta.py: each DisplayID data block is decoded
to a dict, immediately re-encoded, and compared to its original bytes; ANY mismatch
(or an unmodeled tag) falls back to {"block":"raw","tag":..,"data":"<hex>"} and is
re-emitted verbatim.  Likewise the whole DisplayID section is decoded then re-encoded
and compared at the extension level; on mismatch the codec.py wrapper keeps the raw
extension.  The DisplayID section has its own checksum (recomputed on encode; an
anomalous original value is preserved via "section_checksum_override").

STORED vs DERIVED: the encoder reads only STORED fields.  Human-readable / computed
values (vendor name, decoded cd/m^2, chroma floats, resolution from a code, refresh
math, back porches) are emitted under "_derived" ONLY when annotate=True and are
ignored on encode.
"""

from . import checksum
from . import oui as ouimod
from . import tables
from ._util import EdidError, b2h, fit_range, h2b

BLOCK = 128

DISPLAYID_TAG = 0x70
DI_EXT_TAG = 0x40

VESA_OUI = 0x3A0292
APPLE_OUI = 0x0010FA


# ============================================================ shared encodings

def _fp2d_decode(b0, b1, b2):
    """Two packed 12-bit chroma values -> (x_int, y_int) raw integers."""
    xi = b0 | ((b1 & 0x0F) << 8)
    yi = ((b1 & 0xF0) >> 4) | (b2 << 4)
    return xi, yi


def _fp2d_encode(xi, yi):
    return bytes([xi & 0xFF,
                  ((xi >> 8) & 0x0F) | ((yi & 0x0F) << 4),
                  (yi >> 4) & 0xFF])


def _ieee7542d(fp):
    """16-bit luminance value -> cd/m^2 float (or a sentinel string).  DERIVED only."""
    if fp == 0x8000:
        return "do not use"
    if fp & 0x8000:
        return "reserved"
    exp = ((fp & 0x7C00) >> 10) - 15
    fract = (fp & 0x3FF) | 0x400
    return (2.0 ** exp) * fract / 1024.0


def _le16(b, off):
    return b[off] | (b[off + 1] << 8)


def _le24(b, off):
    return b[off] | (b[off + 1] << 8) | (b[off + 2] << 16)


def _le32(b, off):
    return b[off] | (b[off + 1] << 8) | (b[off + 2] << 16) | (b[off + 3] << 24)


def _put_le16(v):
    return bytes([v & 0xFF, (v >> 8) & 0xFF])


def _put_le24(v):
    return bytes([v & 0xFF, (v >> 8) & 0xFF, (v >> 16) & 0xFF])


def _put_le32(v):
    return bytes([v & 0xFF, (v >> 8) & 0xFF, (v >> 16) & 0xFF, (v >> 24) & 0xFF])


# ============================================================ tag tables

DB_TAG_NAMES = {
    0x00: "product_identification", 0x01: "display_parameters_v1",
    0x02: "color_characteristics", 0x03: "type_1_timing",
    0x04: "type_2_timing", 0x05: "type_3_timing", 0x06: "type_4_timing",
    0x07: "type_1_dmt_bitmap", 0x08: "type_2_vic_bitmap",
    0x09: "video_timing_range_limits", 0x0A: "product_serial_number",
    0x0B: "gp_ascii_string", 0x0C: "display_device_data",
    0x0D: "interface_power_sequencing", 0x0E: "transfer_characteristics",
    0x0F: "display_interface", 0x10: "stereo_display_interface",
    0x11: "type_5_timing", 0x12: "tiled_display_topology",
    0x13: "type_6_timing", 0x20: "product_identification",
    0x21: "display_parameters_v2", 0x22: "type_7_timing",
    0x23: "type_8_timing", 0x24: "type_9_timing",
    0x25: "dynamic_video_timing_range_limits", 0x26: "display_interface_features",
    0x27: "stereo_display_interface", 0x28: "tiled_display_topology",
    0x29: "container_id", 0x2B: "adaptive_sync", 0x2C: "arvr_hmd",
    0x2D: "arvr_layer", 0x2E: "brightness_luminance_range",
    0x32: "type_10_timing", 0x7E: "vendor_specific", 0x7F: "vendor_specific",
    0x81: "cta_data_block",
}


# ============================================================ per-block: header

def _hdr(tag, x1, payload):
    """Build the standard 3-byte data-block header + payload."""
    return bytes([tag, x1, len(payload)]) + bytes(payload)


# ============================================================ block 0x00/0x20: product id

def _decode_product_id(tag, x1, p, annotate):
    # p is payload (block bytes 3..); needs >= 12 bytes plus string
    if len(p) < 12:
        return None
    nstr = p[11]
    if len(p) != 12 + nstr:
        return None
    big_endian = (tag == 0x00)
    if big_endian:
        oui_val = (p[0] << 16) | (p[1] << 8) | p[2]
    else:
        oui_val = p[0] | (p[1] << 8) | (p[2] << 16)
    d = {
        "block": "product_identification", "tag": tag, "rev_flags": x1,
        "vendor_oui": ouimod.oui_to_str(oui_val),
        "product_code": _le16(p, 3),
        "serial_number": _le32(p, 5),
        "week": p[9], "year": 2000 + p[10],
        "product_id_string": b2h(p[12:12 + nstr]),
    }
    if annotate:
        der = {}
        nm = ouimod.name(oui_val)
        if nm:
            der["vendor"] = nm
        der["is_model_year"] = (p[9] == 0xFF)
        try:
            der["product_id_text"] = bytes(p[12:12 + nstr]).decode("cp437")
        except Exception:
            pass
        d["_derived"] = der
    return d


def _encode_product_id(d):
    tag = d["tag"]
    oui_val = ouimod.str_to_oui(d["vendor_oui"])
    if tag == 0x00:
        oui_b = bytes([(oui_val >> 16) & 0xFF, (oui_val >> 8) & 0xFF, oui_val & 0xFF])
    else:
        oui_b = bytes([oui_val & 0xFF, (oui_val >> 8) & 0xFF, (oui_val >> 16) & 0xFF])
    sb = h2b(d["product_id_string"])
    # Block layout (block-relative, x[0]=tag): oui x[3..5], product_code x[6..7],
    # serial x[8..11], week x[12], year x[13], strlen x[14], string x[15..].
    p = (oui_b + _put_le16(d["product_code"]) + _put_le32(d["serial_number"])
         + bytes([d["week"] & 0xFF, (d["year"] - 2000) & 0xFF, len(sb)]) + sb)
    return _hdr(tag, d["rev_flags"], p)


# ============================================================ block 0x01: display parameters v1

def _decode_parameters_v1(x1, p, annotate):
    if len(p) != 12:
        return None
    d = {
        "block": "display_parameters_v1", "tag": 0x01, "rev_flags": x1,
        "image_width_raw": _le16(p, 0), "image_height_raw": _le16(p, 2),
        "native_width": _le16(p, 4), "native_height": _le16(p, 6),
        "feature_flags": p[8], "gamma": p[9], "aspect_ratio": p[10],
        "dynamic_bpc": p[11],
    }
    if annotate:
        der = {
            "image_width_mm": _le16(p, 0) / 10.0,
            "image_height_mm": _le16(p, 2) / 10.0,
            "dynamic_bpc_native": (p[11] & 0xF) + 1,
            "dynamic_bpc_overall": ((p[11] >> 4) & 0xF) + 1,
            "aspect_ratio_value": (p[10] + 100) / 100.0,
        }
        if p[9] != 0xFF:
            der["gamma_value"] = (p[9] + 100) / 100.0
        d["_derived"] = der
    return d


def _encode_parameters_v1(d):
    p = (_put_le16(d["image_width_raw"]) + _put_le16(d["image_height_raw"])
         + _put_le16(d["native_width"]) + _put_le16(d["native_height"])
         + bytes([d["feature_flags"], d["gamma"], d["aspect_ratio"], d["dynamic_bpc"]]))
    return _hdr(0x01, d["rev_flags"], p)


# ============================================================ block 0x21: display parameters v2

def _decode_parameters_v2(x1, p, annotate):
    if len(p) != 29:
        return None
    chroma = []
    for base in (0x09, 0x0C, 0x0F, 0x12):  # payload-relative (block 0x0c => p[9])
        xi, yi = _fp2d_decode(p[base], p[base + 1], p[base + 2])
        chroma.append([xi, yi])
    d = {
        "block": "display_parameters_v2", "tag": 0x21, "rev_flags": x1,
        "image_width_raw": _le16(p, 0), "image_height_raw": _le16(p, 2),
        "native_width": _le16(p, 4), "native_height": _le16(p, 6),
        "misc_flags": p[8],
        "chroma": chroma,   # [primary1, primary2, primary3, white_point], each [xi,yi] raw 12-bit
        "max_lum_full_raw": _le16(p, 0x15),
        "max_lum_10pct_raw": _le16(p, 0x17),
        "min_lum_raw": _le16(p, 0x19),
        "color_depth_byte": p[0x1B],
        "native_gamma": p[0x1C],
    }
    if annotate:
        der = {
            "size_in_mm": bool(x1 & 0x80),
            "primaries": [[a / 4096.0, b / 4096.0] for a, b in chroma[:3]],
            "white_point": [chroma[3][0] / 4096.0, chroma[3][1] / 4096.0],
            "max_lum_full": _ieee7542d(_le16(p, 0x15)),
            "max_lum_10pct": _ieee7542d(_le16(p, 0x17)),
            "min_lum": _ieee7542d(_le16(p, 0x19)),
        }
        d["_derived"] = der
    return d


def _encode_parameters_v2(d):
    p = bytearray(29)
    p[0:2] = _put_le16(d["image_width_raw"])
    p[2:4] = _put_le16(d["image_height_raw"])
    p[4:6] = _put_le16(d["native_width"])
    p[6:8] = _put_le16(d["native_height"])
    p[8] = d["misc_flags"]
    for i, base in enumerate((0x09, 0x0C, 0x0F, 0x12)):
        xi, yi = d["chroma"][i]
        p[base:base + 3] = _fp2d_encode(xi, yi)
    p[0x15:0x17] = _put_le16(d["max_lum_full_raw"])
    p[0x17:0x19] = _put_le16(d["max_lum_10pct_raw"])
    p[0x19:0x1B] = _put_le16(d["min_lum_raw"])
    p[0x1B] = d["color_depth_byte"] & 0xFF
    p[0x1C] = fit_range(d["native_gamma"], 0, 255, "displayid.native_gamma")
    return _hdr(0x21, d["rev_flags"], bytes(p))


# ============================================================ block 0x02: color characteristics

def _decode_color_characteristics(x1, p, annotate):
    if len(p) < 1:
        return None
    counts = p[0]
    num_wp = counts & 0x0F
    num_pr = (counts >> 4) & 0x07
    offset = 1  # payload-relative; block byte 4 == p[1]
    colorspace_id = None
    if num_pr == 0:
        if len(p) < 2:
            return None
        colorspace_id = p[1]
        offset = 2
    need = offset + 3 * num_pr + 3 * num_wp
    if len(p) != need:
        return None
    primaries = []
    for i in range(num_pr):
        idx = offset + 3 * i
        xi, yi = _fp2d_decode(p[idx], p[idx + 1], p[idx + 2])
        primaries.append([xi, yi])
    offset += 3 * num_pr
    whitepoints = []
    for i in range(num_wp):
        idx = offset + 3 * i
        xi, yi = _fp2d_decode(p[idx], p[idx + 1], p[idx + 2])
        whitepoints.append([xi, yi])
    d = {
        "block": "color_characteristics", "tag": 0x02, "rev_flags": x1,
        "counts_byte": counts,
        "primaries": primaries, "whitepoints": whitepoints,
    }
    if colorspace_id is not None:
        d["colorspace_id"] = colorspace_id
    if annotate:
        der = {
            "cie_year": 1976 if (x1 & 0x80) else 1931,
            "xfer_id": (x1 >> 3) & 0x0F,
            "temporal_color": bool(counts & 0x80),
            "primaries": [[a / 4096.0, b / 4096.0] for a, b in primaries],
            "whitepoints": [[a / 4096.0, b / 4096.0] for a, b in whitepoints],
        }
        d["_derived"] = der
    return d


def _encode_color_characteristics(d):
    counts = d["counts_byte"]
    num_pr = (counts >> 4) & 0x07
    p = bytearray([counts])
    if num_pr == 0:
        p.append(d["colorspace_id"])
    for xi, yi in d["primaries"]:
        p += _fp2d_encode(xi, yi)
    for xi, yi in d["whitepoints"]:
        p += _fp2d_encode(xi, yi)
    return _hdr(0x02, d["rev_flags"], bytes(p))


# ============================================================ block 0x09: video timing range limits

def _decode_video_timing_range(x1, p, annotate):
    if len(p) != 15:
        return None
    d = {
        "block": "video_timing_range_limits", "tag": 0x09, "rev_flags": x1,
        "pixclk_min_raw": _le24(p, 0), "pixclk_max_raw": _le24(p, 3),
        "hfreq_min_khz": p[6], "hfreq_max_khz": p[7],
        "hblank_min_px": _le16(p, 8),
        "vrefresh_min_hz": p[10], "vrefresh_max_hz": p[11],
        "vblank_min_lines": _le16(p, 12),
        "support_flags": p[14],
    }
    if annotate:
        d["_derived"] = {
            "pixclk_min_mhz": (_le24(p, 0) + 1) / 100.0,
            "pixclk_max_mhz": (_le24(p, 3) + 1) / 100.0,
            "interlaced": bool(p[14] & 0x80), "cvt": bool(p[14] & 0x40),
            "cvt_rb": bool(p[14] & 0x20), "discrete_freq": bool(p[14] & 0x10),
        }
    return d


def _encode_video_timing_range(d):
    p = (_put_le24(d["pixclk_min_raw"]) + _put_le24(d["pixclk_max_raw"])
         + bytes([d["hfreq_min_khz"], d["hfreq_max_khz"]])
         + _put_le16(d["hblank_min_px"])
         + bytes([d["vrefresh_min_hz"], d["vrefresh_max_hz"]])
         + _put_le16(d["vblank_min_lines"])
         + bytes([d["support_flags"]]))
    return _hdr(0x09, d["rev_flags"], p)


# ============================================================ blocks 0x0a/0x0b: strings

def _decode_string(tag, x1, p, annotate):
    d = {"block": "string", "tag": tag, "rev_flags": x1, "data": b2h(p)}
    if annotate:
        try:
            text = bytes(p).split(b"\x00")[0].split(b"\xff")[0].decode("cp437")
            d["_derived"] = {"text": text}
        except Exception:
            pass
    return d


def _encode_string(d):
    return _hdr(d["tag"], d["rev_flags"], h2b(d["data"]))


# ============================================================ block 0x0c: display device data

def _decode_display_device(x1, p, annotate):
    if len(p) != 13:
        return None
    return {
        "block": "display_device_data", "tag": 0x0C, "rev_flags": x1,
        "technology": p[0], "operating_mode": p[1],
        "native_width_raw": _le16(p, 2), "native_height_raw": _le16(p, 4),
        "aspect_ratio": p[6], "orientation": p[7], "subpixel_layout": p[8],
        "h_dot_pitch": p[9], "v_dot_pitch": p[10],
        "color_bit_depth": p[11], "response_time": p[12],
    }


def _encode_display_device(d):
    p = (bytes([d["technology"], d["operating_mode"]])
         + _put_le16(d["native_width_raw"]) + _put_le16(d["native_height_raw"])
         + bytes([d["aspect_ratio"], d["orientation"], d["subpixel_layout"],
                  d["h_dot_pitch"], d["v_dot_pitch"],
                  d["color_bit_depth"], d["response_time"]]))
    return _hdr(0x0C, d["rev_flags"], p)


# ============================================================ block 0x0d: interface power sequencing

def _decode_power_seq(x1, p, annotate):
    if len(p) != 6:
        return None
    return {
        "block": "interface_power_sequencing", "tag": 0x0D, "rev_flags": x1,
        "t1": p[0], "t2": p[1], "t3": p[2], "t4": p[3], "t5": p[4], "t6": p[5],
    }


def _encode_power_seq(d):
    p = bytes([d["t1"], d["t2"], d["t3"], d["t4"], d["t5"], d["t6"]])
    return _hdr(0x0D, d["rev_flags"], p)


# ============================================================ block 0x0f: display interface

def _decode_display_intf(x1, p, annotate):
    if len(p) != 10:
        return None
    return {
        "block": "display_interface", "tag": 0x0F, "rev_flags": x1,
        "interface_type": p[0], "standard_version": p[1],
        "bpc_rgb": p[2], "bpc_ycbcr444": p[3], "bpc_ycbcr422": p[4],
        "content_protection": p[5], "cp_version": p[6],
        "spread_spectrum": p[7], "intf_specific_a": p[8], "intf_specific_b": p[9],
    }


def _encode_display_intf(d):
    p = bytes([d["interface_type"], d["standard_version"], d["bpc_rgb"],
               d["bpc_ycbcr444"], d["bpc_ycbcr422"], d["content_protection"],
               d["cp_version"], d["spread_spectrum"],
               d["intf_specific_a"], d["intf_specific_b"]])
    return _hdr(0x0F, d["rev_flags"], p)


# ============================================================ block 0x12/0x28: tiled display topology

def _decode_tiled(tag, x1, p, annotate):
    if len(p) != 22:
        return None
    d = {
        "block": "tiled_display_topology", "tag": tag, "rev_flags": x1,
        "capabilities": p[0],
        "tile_counts": p[1], "tile_location": p[2], "counts_loc_hi": p[3],
        "tile_width_raw": _le16(p, 4), "tile_height_raw": _le16(p, 6),
        "pixel_multiplier": p[8],
        "bezel_top": p[9], "bezel_bottom": p[10],
        "bezel_right": p[11], "bezel_left": p[12],
        "vendor_id": b2h(p[13:16]),
        "product_code": _le16(p, 16),
        "serial_number": _le32(p, 18),
    }
    if annotate:
        d["_derived"] = {
            "num_v_tile": (p[1] & 0xF) | (p[3] & 0x30),
            "num_h_tile": (p[1] >> 4) | ((p[3] >> 2) & 0x30),
            "tile_v_loc": (p[2] & 0xF) | ((p[3] & 0x3) << 4),
            "tile_h_loc": (p[2] >> 4) | (((p[3] >> 2) & 0x3) << 4),
            "tile_width": _le16(p, 4) + 1, "tile_height": _le16(p, 6) + 1,
        }
    return d


def _encode_tiled(d):
    p = (bytes([d["capabilities"], d["tile_counts"], d["tile_location"],
                d["counts_loc_hi"]])
         + _put_le16(d["tile_width_raw"]) + _put_le16(d["tile_height_raw"])
         + bytes([d["pixel_multiplier"], d["bezel_top"], d["bezel_bottom"],
                  d["bezel_right"], d["bezel_left"]])
         + h2b(d["vendor_id"])
         + _put_le16(d["product_code"]) + _put_le32(d["serial_number"]))
    return _hdr(d["tag"], d["rev_flags"], p)


# ============================================================ block 0x25: dynamic video timing range

def _decode_dynamic_range(x1, p, annotate):
    if len(p) != 9:
        return None
    d = {
        "block": "dynamic_video_timing_range_limits", "tag": 0x25, "rev_flags": x1,
        "pixclk_min_raw": _le24(p, 0), "pixclk_max_raw": _le24(p, 3),
        "vrefresh_min_hz": p[6], "vrefresh_max_byte": p[7], "flags": p[8],
    }
    if annotate:
        rev1 = bool(x1 & 7)
        d["_derived"] = {
            "pixclk_min_khz": 1 + _le24(p, 0), "pixclk_max_khz": 1 + _le24(p, 3),
            "vrefresh_max_hz": (p[7] + ((p[8] & 3) << 8)) if rev1 else p[7],
            "seamless_support": bool(p[8] & 0x80),
        }
    return d


def _encode_dynamic_range(d):
    p = (_put_le24(d["pixclk_min_raw"]) + _put_le24(d["pixclk_max_raw"])
         + bytes([d["vrefresh_min_hz"], d["vrefresh_max_byte"], d["flags"]]))
    return _hdr(0x25, d["rev_flags"], p)


# ============================================================ block 0x26: display interface features

def _decode_intf_features(x1, p, annotate):
    # The 8 fixed feature bytes (bpc RGB/444/422/420, min 4:2:0 rate, audio,
    # cs+EOTF #1/#2) are each present only if len is long enough.  The count byte
    # of additional combinations sits at p[8] (only when len>8), followed by that
    # many combination bytes.  Store the present fixed bytes verbatim plus the
    # additional array so any length round-trips.
    if len(p) > 8:
        n_add = p[8]
        if len(p) != 9 + n_add:
            return None
        additional = list(p[9:9 + n_add])
        fixed = list(p[:8])
        has_count = True
    else:
        additional = []
        fixed = list(p)
        has_count = False
    d = {
        "block": "display_interface_features", "tag": 0x26, "rev_flags": x1,
        "fixed": [b2h(bytes([v])) for v in fixed], "additional": additional,
        "has_count_byte": has_count,
    }
    if annotate and len(fixed) > 4:
        d["_derived"] = {"min_pixel_rate_420_mhz": 74.25 * fixed[4]}
    return d


def _encode_intf_features(d):
    fixed = bytes(h2b(v)[0] for v in d["fixed"])
    p = bytearray(fixed)
    if d.get("has_count_byte"):
        p.append(len(d["additional"]))
        p += bytes(d["additional"])
    return _hdr(0x26, d["rev_flags"], bytes(p))


# ============================================================ block 0x29: ContainerID

def _decode_container_id(x1, p, annotate):
    if len(p) != 16:
        return None
    h = b2h(p)
    uuid = "%s-%s-%s-%s-%s" % (h[0:8], h[8:12], h[12:16], h[16:20], h[20:32])
    return {
        "block": "container_id", "tag": 0x29, "rev_flags": x1,
        "container_id": uuid,
    }


def _encode_container_id(d):
    p = h2b(d["container_id"].replace("-", ""))
    if len(p) != 16:
        raise EdidError("container_id must be 16 bytes")
    return _hdr(0x29, d["rev_flags"], p)


# ============================================================ block 0x2b: adaptive sync

def _decode_adaptive_sync(x1, p, annotate):
    size = 6 + ((x1 >> 4) & 0x07)
    if size == 0 or len(p) % size:
        return None
    descs = [b2h(p[i:i + size]) for i in range(0, len(p), size)]
    return {
        "block": "adaptive_sync", "tag": 0x2B, "rev_flags": x1,
        "descriptors": descs,
    }


def _encode_adaptive_sync(d):
    p = b"".join(h2b(s) for s in d["descriptors"])
    return _hdr(0x2B, d["rev_flags"], p)


# ============================================================ block 0x2e: brightness luminance range

def _decode_brightness(x1, p, annotate):
    if len(p) != 6:
        return None
    d = {
        "block": "brightness_luminance_range", "tag": 0x2E, "rev_flags": x1,
        "min_sdr_raw": _le16(p, 0), "max_sdr_raw": _le16(p, 2),
        "tail": b2h(p[4:6]),
    }
    if annotate:
        d["_derived"] = {
            "min_sdr": _ieee7542d(_le16(p, 0)),
            "max_sdr": _ieee7542d(_le16(p, 2)),
        }
    return d


def _encode_brightness(d):
    p = _put_le16(d["min_sdr_raw"]) + _put_le16(d["max_sdr_raw"]) + h2b(d["tail"])
    return _hdr(0x2E, d["rev_flags"], p)


# ============================================================ block 0x81: CTA-861 embedded

def _decode_cta_data_block(x1, p, annotate):
    # Payload is a sequence of standard CTA-861 data blocks; preserve verbatim
    # (the inner CTA layout is the CTA codec's domain).
    return {
        "block": "cta_data_block", "tag": 0x81, "rev_flags": x1,
        "cta_payload": b2h(p),
    }


def _encode_cta_data_block(d):
    return _hdr(0x81, d["rev_flags"], h2b(d["cta_payload"]))


# ============================================================ vendor blocks 0x7e/0x7f

def _decode_vendor(tag, x1, p, annotate):
    if len(p) < 3:
        return None
    oui_val = p[0] | (p[1] << 8) | (p[2] << 16)  # both 0x7e/0x7f are little-endian
    d = {
        "block": "vendor_specific", "tag": tag, "rev_flags": x1,
        "oui": ouimod.oui_to_str(oui_val),
        "vendor_payload": b2h(p[3:]),
    }
    if annotate:
        nm = ouimod.name(oui_val)
        if nm:
            d["_derived"] = {"vendor": nm}
    return d


def _encode_vendor(d):
    oui_val = ouimod.str_to_oui(d["oui"])
    oui_b = bytes([oui_val & 0xFF, (oui_val >> 8) & 0xFF, (oui_val >> 16) & 0xFF])
    p = oui_b + h2b(d["vendor_payload"])
    return _hdr(d["tag"], d["rev_flags"], p)


# ============================================================ timing types

# --- Type 1 (0x03) / Type 7 (0x22): detailed.  step differs (10 vs 1 kHz). ---

def _decode_t1_7_desc(x, step):
    raw = x[0] | (x[1] << 8) | (x[2] << 16)
    return {
        "pixclk_raw": raw,
        "flags": x[3],
        "hact_raw": _le16(x, 4), "hblank_raw": _le16(x, 6),
        "hfp_raw": x[8] | ((x[9] & 0x7F) << 8), "hsync_positive": bool(x[9] & 0x80),
        "hsync_raw": _le16(x, 10),
        "vact_raw": _le16(x, 12), "vblank_raw": _le16(x, 14),
        "vfp_raw": x[16] | ((x[17] & 0x7F) << 8), "vsync_positive": bool(x[17] & 0x80),
        "vsync_raw": _le16(x, 18),
        "extra": b2h(x[20:]),
    }


def _encode_t1_7_desc(t):
    raw = t["pixclk_raw"]
    x = bytearray(20)
    x[0] = raw & 0xFF
    x[1] = (raw >> 8) & 0xFF
    x[2] = (raw >> 16) & 0xFF
    x[3] = t["flags"]
    x[4:6] = _put_le16(t["hact_raw"])
    x[6:8] = _put_le16(t["hblank_raw"])
    x[8] = t["hfp_raw"] & 0xFF
    x[9] = ((t["hfp_raw"] >> 8) & 0x7F) | (0x80 if t["hsync_positive"] else 0)
    x[10:12] = _put_le16(t["hsync_raw"])
    x[12:14] = _put_le16(t["vact_raw"])
    x[14:16] = _put_le16(t["vblank_raw"])
    x[16] = t["vfp_raw"] & 0xFF
    x[17] = ((t["vfp_raw"] >> 8) & 0x7F) | (0x80 if t["vsync_positive"] else 0)
    x[18:20] = _put_le16(t["vsync_raw"])
    return bytes(x) + h2b(t["extra"])


def _decode_t1_7(tag, x1, p, annotate, step, sz):
    if sz <= 0 or len(p) % sz:
        return None
    descs = []
    for i in range(0, len(p), sz):
        descs.append(_decode_t1_7_desc(p[i:i + sz], step))
    block_rev = x1 & 7
    d = {
        "block": DB_TAG_NAMES[tag], "tag": tag, "rev_flags": x1,
        "descriptors": descs,
    }
    if annotate:
        ann = []
        for t in descs:
            a = {
                "pixclk_khz": step * (1 + t["pixclk_raw"]),
                "hact": 1 + t["hact_raw"], "hblank": 1 + t["hblank_raw"],
                "hfp": 1 + t["hfp_raw"], "hsync": 1 + t["hsync_raw"],
                "vact": 1 + t["vact_raw"], "vblank": 1 + t["vblank_raw"],
                "vfp": 1 + t["vfp_raw"], "vsync": 1 + t["vsync_raw"],
                "aspect_code": t["flags"] & 0x0F,
                "interlaced": bool(t["flags"] & 0x10),
                "stereo": (t["flags"] >> 5) & 3,
            }
            if block_rev >= 2:
                a["ycbcr420"] = bool(t["flags"] & 0x80)
            else:
                a["preferred"] = bool(t["flags"] & 0x80)
            ann.append(a)
        d["_derived"] = {"timings": ann}
    return d


def _encode_t1_7(d):
    p = b"".join(_encode_t1_7_desc(t) for t in d["descriptors"])
    return _hdr(d["tag"], d["rev_flags"], p)


# --- Type 2 (0x04): coarse detailed, 11-byte descriptors ---

def _decode_t2_desc(x):
    return {
        "pixclk_raw": x[0] | (x[1] << 8) | (x[2] << 16),
        "flags": x[3],
        "hact_raw": x[4] | ((x[5] & 0x01) << 8),
        "hblank_raw": (x[5] & 0xFE) >> 1,
        "hfp_raw": (x[6] & 0xF0) >> 4, "hsync_raw": x[6] & 0x0F,
        "vact_raw": x[7] | ((x[8] & 0x0F) << 8),
        "reserved_x8_hi": (x[8] >> 4) & 0x0F,
        "vblank_raw": x[9],
        "vfp_raw": (x[10] >> 4) & 0x0F, "vsync_raw": x[10] & 0x0F,
    }


def _encode_t2_desc(t):
    raw = t["pixclk_raw"]
    x = bytearray(11)
    x[0] = raw & 0xFF
    x[1] = (raw >> 8) & 0xFF
    x[2] = (raw >> 16) & 0xFF
    x[3] = t["flags"]
    x[4] = t["hact_raw"] & 0xFF
    x[5] = ((t["hact_raw"] >> 8) & 0x01) | ((t["hblank_raw"] & 0x7F) << 1)
    x[6] = ((t["hfp_raw"] & 0x0F) << 4) | (t["hsync_raw"] & 0x0F)
    x[7] = t["vact_raw"] & 0xFF
    x[8] = ((t["vact_raw"] >> 8) & 0x0F) | ((t["reserved_x8_hi"] & 0x0F) << 4)
    x[9] = t["vblank_raw"] & 0xFF
    x[10] = ((t["vfp_raw"] & 0x0F) << 4) | (t["vsync_raw"] & 0x0F)
    return bytes(x)


def _decode_t2(x1, p, annotate):
    if len(p) % 11:
        return None
    descs = [_decode_t2_desc(p[i:i + 11]) for i in range(0, len(p), 11)]
    return {
        "block": "type_2_timing", "tag": 0x04, "rev_flags": x1,
        "descriptors": descs,
    }


def _encode_t2(d):
    p = b"".join(_encode_t2_desc(t) for t in d["descriptors"])
    return _hdr(0x04, d["rev_flags"], p)


# --- Type 3 (0x05): short, 3-byte descriptors ---

def _decode_t3(x1, p, annotate):
    if len(p) % 3:
        return None
    descs = [{"b0": p[i], "b1": p[i + 1], "b2": p[i + 2]}
             for i in range(0, len(p), 3)]
    d = {"block": "type_3_timing", "tag": 0x05, "rev_flags": x1, "descriptors": descs}
    if annotate:
        d["_derived"] = {"timings": [
            {"aspect_code": t["b0"] & 0x0F, "preferred": bool(t["b0"] & 0x80),
             "hactive": 8 + 8 * t["b1"], "refresh_hz": 1 + (t["b2"] & 0x7F)}
            for t in descs]}
    return d


def _encode_t3(d):
    p = b"".join(bytes([t["b0"], t["b1"], t["b2"]]) for t in d["descriptors"])
    return _hdr(0x05, d["rev_flags"], p)


# --- Type 4 (0x06) / Type 8 (0x23): enumerated code ids ---

def _decode_t4_8(tag, x1, p, annotate):
    if tag == 0x06:
        ids = list(p)
        id_width = 1
    else:  # 0x23
        if x1 & 0x08:
            if len(p) % 2:
                return None
            ids = [_le16(p, i) for i in range(0, len(p), 2)]
            id_width = 2
        else:
            ids = list(p)
            id_width = 1
    d = {
        "block": DB_TAG_NAMES[tag], "tag": tag, "rev_flags": x1,
        "ids": ids,
    }
    if annotate:
        der = {"id_width": id_width, "code_type": (x1 >> 6) & 3}
        if id_width == 1:  # 1-byte enumerated codes are VESA DMT IDs
            der["res"] = [tables.dmt(i) for i in ids]
        d["_derived"] = der
    return d


def _encode_t4_8(d):
    tag = d["tag"]
    if tag == 0x23 and (d["rev_flags"] & 0x08):
        p = b"".join(_put_le16(i) for i in d["ids"])
    else:
        p = bytes(d["ids"])
    return _hdr(tag, d["rev_flags"], p)


# --- Type 7 bitmap (0x07) / Type 8 bitmap (0x08): raw bitmap ---

def _decode_bitmap(tag, x1, p, annotate):
    d = {"block": DB_TAG_NAMES[tag], "tag": tag, "rev_flags": x1, "bitmap": b2h(p)}
    if annotate:
        limit = (10 if tag == 0x07 else 8)
        ids = []
        for i in range(min(len(p), limit) * 8):
            if p[i // 8] & (1 << (i % 8)):
                ids.append(i + 1)
        d["_derived"] = {"ids": ids}
    return d


def _encode_bitmap(d):
    return _hdr(d["tag"], d["rev_flags"], h2b(d["bitmap"]))


# --- Type 5 (0x11): CVT short, 7-byte descriptors ---

def _decode_t5(x1, p, annotate):
    if len(p) % 7:
        return None
    descs = [b2h(p[i:i + 7]) for i in range(0, len(p), 7)]
    d = {"block": "type_5_timing", "tag": 0x11, "rev_flags": x1, "descriptors": descs}
    if annotate:
        ann = []
        for i in range(0, len(p), 7):
            x = p[i:i + 7]
            ann.append({
                "formula": x[0] & 3, "stereo": (x[0] >> 5) & 3,
                "preferred": bool(x[0] & 0x80),
                "hact": 1 + _le16(x, 2), "vact": 1 + _le16(x, 4),
                "refresh_hz": 1 + x[6],
            })
        d["_derived"] = {"timings": ann}
    return d


def _encode_t5(d):
    p = b"".join(h2b(s) for s in d["descriptors"])
    return _hdr(0x11, d["rev_flags"], p)


# --- Type 6 (0x13): variable 14/17-byte descriptors ---

def _decode_t6(x1, p, annotate):
    descs = []
    i = 0
    while i < len(p):
        if i + 3 > len(p):
            return None
        size = 17 if (p[i + 2] & 0x40) else 14
        if i + size > len(p):
            return None
        descs.append(b2h(p[i:i + size]))
        i += size
    return {"block": "type_6_timing", "tag": 0x13, "rev_flags": x1, "descriptors": descs}


def _encode_t6(d):
    p = b"".join(h2b(s) for s in d["descriptors"])
    return _hdr(0x13, d["rev_flags"], p)


# --- Type 9 (0x24): CVT formula, 6-byte descriptors ---

def _decode_t9(x1, p, annotate):
    if len(p) % 6:
        return None
    descs = [b2h(p[i:i + 6]) for i in range(0, len(p), 6)]
    d = {"block": "type_9_timing", "tag": 0x24, "rev_flags": x1, "descriptors": descs}
    if annotate:
        ann = []
        for i in range(0, len(p), 6):
            x = p[i:i + 6]
            ann.append({
                "formula": x[0] & 7, "stereo": (x[0] >> 5) & 3,
                "hact": 1 + _le16(x, 1), "vact": 1 + _le16(x, 3),
                "refresh_hz": 1 + x[5],
            })
        d["_derived"] = {"timings": ann}
    return d


def _encode_t9(d):
    p = b"".join(h2b(s) for s in d["descriptors"])
    return _hdr(0x24, d["rev_flags"], p)


# --- Type 10 (0x32): variable 6/7/8-byte descriptors ---

def _decode_t10(x1, p, annotate):
    size = 6 + ((x1 >> 4) & 0x07)
    if size <= 0 or len(p) % size:
        return None
    descs = [b2h(p[i:i + size]) for i in range(0, len(p), size)]
    d = {"block": "type_10_timing", "tag": 0x32, "rev_flags": x1, "descriptors": descs}
    if annotate:
        ann = []
        for i in range(0, len(p), size):
            x = p[i:i + size]
            refresh = 1 + x[5] + (0 if size == 6 else ((x[6] & 3) << 8))
            ann.append({
                "formula": x[0] & 7, "stereo": (x[0] >> 5) & 3,
                "ycbcr420": bool(x[0] & 0x80),
                "hact": 1 + _le16(x, 1), "vact": 1 + _le16(x, 3),
                "refresh_hz": refresh,
            })
        d["_derived"] = {"size": size, "timings": ann}
    return d


def _encode_t10(d):
    p = b"".join(h2b(s) for s in d["descriptors"])
    return _hdr(0x32, d["rev_flags"], p)


# ============================================================ per-block dispatch

def _decode_block(raw, annotate):
    """raw = full data block bytes (tag, rev_flags, len, payload...).  Returns a dict."""
    tag = raw[0]
    x1 = raw[1]
    p = raw[3:]
    d = None
    try:
        if tag in (0x00, 0x20):
            d = _decode_product_id(tag, x1, p, annotate)
        elif tag == 0x01:
            d = _decode_parameters_v1(x1, p, annotate)
        elif tag == 0x02:
            d = _decode_color_characteristics(x1, p, annotate)
        elif tag == 0x03:
            d = _decode_t1_7(tag, x1, p, annotate, 10, 20)
        elif tag == 0x04:
            d = _decode_t2(x1, p, annotate)
        elif tag == 0x05:
            d = _decode_t3(x1, p, annotate)
        elif tag == 0x06:
            d = _decode_t4_8(tag, x1, p, annotate)
        elif tag in (0x07, 0x08):
            d = _decode_bitmap(tag, x1, p, annotate)
        elif tag == 0x09:
            d = _decode_video_timing_range(x1, p, annotate)
        elif tag in (0x0A, 0x0B):
            d = _decode_string(tag, x1, p, annotate)
        elif tag == 0x0C:
            d = _decode_display_device(x1, p, annotate)
        elif tag == 0x0D:
            d = _decode_power_seq(x1, p, annotate)
        elif tag == 0x0F:
            d = _decode_display_intf(x1, p, annotate)
        elif tag == 0x11:
            d = _decode_t5(x1, p, annotate)
        elif tag in (0x12, 0x28):
            d = _decode_tiled(tag, x1, p, annotate)
        elif tag == 0x13:
            d = _decode_t6(x1, p, annotate)
        elif tag == 0x21:
            d = _decode_parameters_v2(x1, p, annotate)
        elif tag == 0x22:
            sz = 20 + ((x1 & 0x70) >> 4)
            d = _decode_t1_7(tag, x1, p, annotate, 1, sz)
        elif tag == 0x23:
            d = _decode_t4_8(tag, x1, p, annotate)
        elif tag == 0x24:
            d = _decode_t9(x1, p, annotate)
        elif tag == 0x25:
            d = _decode_dynamic_range(x1, p, annotate)
        elif tag == 0x26:
            d = _decode_intf_features(x1, p, annotate)
        elif tag == 0x29:
            d = _decode_container_id(x1, p, annotate)
        elif tag == 0x2B:
            d = _decode_adaptive_sync(x1, p, annotate)
        elif tag == 0x2E:
            d = _decode_brightness(x1, p, annotate)
        elif tag == 0x32:
            d = _decode_t10(x1, p, annotate)
        elif tag in (0x7E, 0x7F):
            d = _decode_vendor(tag, x1, p, annotate)
        elif tag == 0x81:
            d = _decode_cta_data_block(x1, p, annotate)
    except Exception:
        d = None
    if d is not None:
        try:
            if _encode_block(d) == bytes(raw):
                return d
        except Exception:
            pass
    return {"block": "raw", "tag": tag, "data": b2h(raw)}


_BLOCK_ENCODERS = {
    "product_identification": _encode_product_id,
    "display_parameters_v1": _encode_parameters_v1,
    "display_parameters_v2": _encode_parameters_v2,
    "color_characteristics": _encode_color_characteristics,
    "video_timing_range_limits": _encode_video_timing_range,
    "string": _encode_string,
    "display_device_data": _encode_display_device,
    "interface_power_sequencing": _encode_power_seq,
    "display_interface": _encode_display_intf,
    "tiled_display_topology": _encode_tiled,
    "dynamic_video_timing_range_limits": _encode_dynamic_range,
    "display_interface_features": _encode_intf_features,
    "container_id": _encode_container_id,
    "adaptive_sync": _encode_adaptive_sync,
    "brightness_luminance_range": _encode_brightness,
    "vendor_specific": _encode_vendor,
    "cta_data_block": _encode_cta_data_block,
    "type_2_timing": _encode_t2,
    "type_3_timing": _encode_t3,
    "type_5_timing": _encode_t5,
    "type_6_timing": _encode_t6,
    "type_9_timing": _encode_t9,
    "type_10_timing": _encode_t10,
}


def _encode_block(d):
    blk = d["block"]
    if blk == "raw":
        return h2b(d["data"])
    if blk in ("type_1_timing", "type_7_timing"):
        return _encode_t1_7(d)
    if blk in ("type_4_timing", "type_8_timing"):
        return _encode_t4_8(d)
    if blk in ("type_1_dmt_bitmap", "type_2_vic_bitmap"):
        return _encode_bitmap(d)
    enc = _BLOCK_ENCODERS.get(blk)
    if enc is None:
        raise EdidError("unknown DisplayID data block: %r" % (blk,))
    return enc(d)


# ============================================================ DisplayID section (0x70)

def _decode_displayid_section(blk, annotate):
    """blk = full 128-byte page with blk[0]==0x70.  Returns the 'displayid' dict."""
    version = blk[1]
    length = blk[2]
    if length > 121:
        raise EdidError("DisplayID section length > 121")
    product_type = blk[3]
    ext_count = blk[4]

    out = {
        "type": "displayid", "version": version, "product_type": product_type,
        "extension_count": ext_count,
    }
    if annotate:
        out["_derived"] = {
            "version_str": "%u.%u" % (version >> 4, version & 0xF),
        }

    # walk data blocks over [5 .. 5+length)
    blocks = []
    i = 5
    end = 5 + length
    while i < end:
        remaining = end - i
        if remaining < 3:
            break
        tag = blk[i]
        ln = blk[i + 2]
        if tag == 0 and ln == 0:
            break  # end-of-blocks sentinel
        if 3 + ln > remaining:
            break
        raw = bytes(blk[i:i + 3 + ln])
        blocks.append(_decode_block(raw, annotate))
        i += 3 + ln
    out["data_blocks"] = blocks

    # the consumed data-block bytes (i - 5) may be less than `length`; the gap
    # between consumed and the section-size end is filler the encoder must
    # reproduce.  Track the byte span the blocks actually occupy.
    consumed = i - 5
    out["_filler_after_blocks"] = b2h(bytes(blk[i:end])) if consumed < length else ""

    # section checksum at page byte 5+length
    cs_pos = 5 + length
    out["section_size"] = length
    expected_cs = checksum.compute(blk[1:cs_pos])
    if blk[cs_pos] != expected_cs:
        out["section_checksum_override"] = blk[cs_pos]

    # trailing padding from cs_pos+1 .. 126
    pad = bytes(blk[cs_pos + 1:127])
    if any(v != 0 for v in pad):
        out["padding"] = b2h(pad)

    # outer page checksum at byte 127
    page_cs = checksum.compute(blk[0:127])
    if blk[127] != page_cs:
        out["page_checksum_override"] = blk[127]
    return out


def _encode_displayid_section(d):
    out = bytearray(128)
    out[0] = DISPLAYID_TAG
    out[1] = fit_range(d["version"], 0, 255, "displayid.version")
    out[3] = fit_range(d["product_type"], 0, 255, "displayid.product_type")
    out[4] = fit_range(d["extension_count"], 0, 255, "displayid.extension_count")

    body = b"".join(_encode_block(b) for b in d.get("data_blocks", []))
    filler = h2b(d.get("_filler_after_blocks", ""))
    payload = body + filler
    length = len(payload)
    if length > 121:
        raise EdidError("DisplayID section payload exceeds 121 bytes")
    out[2] = length
    out[5:5 + length] = payload

    cs_pos = 5 + length
    if "section_checksum_override" in d:
        out[cs_pos] = d["section_checksum_override"]
    else:
        out[cs_pos] = checksum.compute(out[1:cs_pos])

    pad = h2b(d.get("padding", ""))
    if pad:
        out[cs_pos + 1:cs_pos + 1 + len(pad)] = pad

    if "page_checksum_override" in d:
        out[127] = d["page_checksum_override"]
    else:
        out[127] = checksum.compute(out[0:127])
    return bytes(out)


# ============================================================ DI-EXT section (0x40)

def _decode_di_ext(blk, annotate):
    """The VESA Display Information Extension is a fixed legacy structure with no
    internal checksum; model the tag + version byte and preserve the body verbatim."""
    out = {
        "type": "di-ext", "version": blk[1],
        "payload": b2h(bytes(blk[2:127])),
    }
    page_cs = checksum.compute(blk[0:127])
    if blk[127] != page_cs:
        out["page_checksum_override"] = blk[127]
    return out


def _encode_di_ext(d):
    out = bytearray(128)
    out[0] = DI_EXT_TAG
    out[1] = fit_range(d["version"], 0, 255, "di-ext.version")
    body = h2b(d["payload"])
    if len(body) != 125:
        raise EdidError("di-ext payload must be 125 bytes")
    out[2:127] = body
    if "page_checksum_override" in d:
        out[127] = d["page_checksum_override"]
    else:
        out[127] = checksum.compute(out[0:127])
    return bytes(out)


# ============================================================ public contract

def decode(block, annotate=False):
    block = bytes(block)
    if len(block) != BLOCK:
        raise EdidError("DisplayID/DI-EXT block must be 128 bytes")
    tag = block[0]
    if tag == DISPLAYID_TAG:
        return _decode_displayid_section(block, annotate)
    if tag == DI_EXT_TAG:
        return _decode_di_ext(block, annotate)
    raise EdidError("not a DisplayID (0x70) or DI-EXT (0x40) block: 0x%02x" % tag)


def encode(d):
    t = d.get("type")
    if t == "displayid":
        return _encode_displayid_section(d)
    if t == "di-ext":
        return _encode_di_ext(d)
    raise EdidError("cannot encode DisplayID type %r" % (t,))
