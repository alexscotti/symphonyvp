# SPDX-License-Identifier: MIT
"""EDID base block (128 bytes) codec.  Byte-exact, semantic where it's clean.

Spec: docs/spec/base-block.md.  Detailed timings delegate to dtd.py.

Design notes:
  * For version-dependent / reserved-prone bytes (video input, feature support) we decode
    to a semantic dict but VERIFY it re-encodes to the original byte; if not we fall back to
    {"raw": <byte>}.  So the round-trip is guaranteed and clean EDIDs stay editable.
  * Fixed-point fields (chromaticity) store the raw 10-bit integers (lossless).
  * Checksum is recomputed on encode; an anomalous original checksum is preserved via
    "checksum_override".
"""

from . import checksum, dtd, pnp
from ._util import EdidError, b2h, fit, fit_range, h2b, put_u16le, put_u32le, u16le, u32le

HEADER = bytes([0x00, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0x00])

# Established timings bit map: index i -> (byte_local, bitmask) is computed; names for i 0..16.
EST_NAMES = [
    "720x400@70", "720x400@88", "640x480@60", "640x480@67", "640x480@72",
    "640x480@75", "800x600@56", "800x600@60", "800x600@72", "800x600@75",
    "832x624@75", "1024x768@87i", "1024x768@60", "1024x768@70", "1024x768@75",
    "1280x1024@75", "1152x870@75",
]
_EST_BY_NAME = {n: i for i, n in enumerate(EST_NAMES)}

STD_RATIOS = {0: "16:10", 1: "4:3", 2: "5:4", 3: "16:9"}
_STD_RATIO_CODE = {v: k for k, v in STD_RATIOS.items()}

DIGITAL_INTERFACES = {
    0: None, 1: "dvi", 2: "hdmi_a", 3: "hdmi_b", 4: "mddi", 5: "displayport",
}
_DIGITAL_IFACE_CODE = {v: k for k, v in DIGITAL_INTERFACES.items()}


# ---------------------------------------------------------------- string helpers

def _make_string13(text):
    try:
        t = text.encode("cp437", "strict")
    except UnicodeEncodeError:
        raise EdidError("descriptor text is not encodable in CP437: %r" % (text,))
    if len(t) > 13:
        raise EdidError("descriptor text exceeds 13 bytes: %r" % (text,))
    if len(t) == 13:
        return t
    return t + b"\x0a" + b"\x20" * (13 - len(t) - 1)


def _decode_string13(b13):
    """Return (text, is_canonical) for a 13-byte CP437 descriptor string."""
    end = b13.find(0x0A)
    if end == -1:
        end = 13
    text = bytes(b13[:end]).decode("cp437")
    return text, (_make_string13(text) == bytes(b13))


# ---------------------------------------------------------------- video input byte 20

def _encode_video_input(d, minor):
    if "raw" in d:
        return d["raw"]
    if d["digital"]:
        b = 0x80
        if minor >= 4:
            depth = d.get("bit_depth")
            if depth in (None, "undefined"):
                code = 0
            elif depth == "reserved":
                code = 7
            else:
                code = (depth - 4) // 2
            b |= (code & 7) << 4
            iface = d.get("interface")
            b |= _DIGITAL_IFACE_CODE.get(iface, 0) & 0x0F
        else:
            if d.get("dfp1"):
                b |= 0x01
        return b
    # analog
    b = (d.get("signal_level", 0) & 3) << 5
    if d.get("setup"):
        b |= 0x10
    sync = d.get("sync", {})
    if sync.get("separate"):
        b |= 0x08
    if sync.get("composite"):
        b |= 0x04
    if sync.get("sync_on_green"):
        b |= 0x02
    if sync.get("serration"):
        b |= 0x01
    return b


def _decode_video_input(byte, minor):
    if byte & 0x80:
        if minor >= 4:
            code = (byte >> 4) & 7
            if code == 0:
                depth = "undefined"
            elif code == 7:
                depth = "reserved"
            else:
                depth = code * 2 + 4
            iface = DIGITAL_INTERFACES.get(byte & 0x0F, "reserved")
            d = {"digital": True, "bit_depth": depth, "interface": iface}
        else:
            d = {"digital": True, "dfp1": bool(byte & 0x01)}
    else:
        d = {
            "digital": False,
            "signal_level": (byte >> 5) & 3,
            "setup": bool(byte & 0x10),
            "sync": {
                "separate": bool(byte & 0x08),
                "composite": bool(byte & 0x04),
                "sync_on_green": bool(byte & 0x02),
                "serration": bool(byte & 0x01),
            },
        }
    if _encode_video_input(d, minor) == byte:
        return d
    return {"raw": byte}


# ---------------------------------------------------------------- feature byte 24

def _encode_features(d, minor, analog):
    if "raw" in d:
        return d["raw"]
    b = 0
    if d.get("dpms_standby"):
        b |= 0x80
    if d.get("dpms_suspend"):
        b |= 0x40
    if d.get("dpms_active_off"):
        b |= 0x20
    if analog or minor < 4:
        b |= (d.get("color_type_code", 0) & 3) << 3
    else:
        if d.get("ycbcr444"):
            b |= 0x08
        if d.get("ycbcr422"):
            b |= 0x10
    if d.get("srgb_default"):
        b |= 0x04
    if d.get("preferred_timing"):
        b |= 0x02
    if d.get("continuous_freq"):
        b |= 0x01
    return b


def _decode_features(byte, minor, analog):
    d = {
        "dpms_standby": bool(byte & 0x80),
        "dpms_suspend": bool(byte & 0x40),
        "dpms_active_off": bool(byte & 0x20),
        "srgb_default": bool(byte & 0x04),
        "preferred_timing": bool(byte & 0x02),
        "continuous_freq": bool(byte & 0x01),
    }
    if analog or minor < 4:
        d["color_type_code"] = (byte >> 3) & 3
    else:
        d["ycbcr444"] = bool(byte & 0x08)
        d["ycbcr422"] = bool(byte & 0x10)
    if _encode_features(d, minor, analog) == byte:
        return d
    return {"raw": byte}


# ---------------------------------------------------------------- chromaticity

def _decode_chroma(x):
    lsb = (x[25], x[26])
    coords = {}
    order = ["red_x", "red_y", "green_x", "green_y", "blue_x", "blue_y", "white_x", "white_y"]
    # 2-LSB positions: red_x=byte25 bits7-6, ... white_y=byte26 bits1-0
    for i, key in enumerate(order):
        byte_lsb = lsb[0] if i < 4 else lsb[1]
        shift = 6 - 2 * (i % 4)
        low2 = (byte_lsb >> shift) & 3
        msb = x[27 + i]
        coords[key] = (msb << 2) | low2
    return coords


def _encode_chroma(c):
    order = ["red_x", "red_y", "green_x", "green_y", "blue_x", "blue_y", "white_x", "white_y"]
    out = bytearray(10)  # bytes 25..34
    b25 = b26 = 0
    for i, key in enumerate(order):
        v = fit(c[key], 10, "chromaticity.%s" % key)
        out[2 + i] = (v >> 2) & 0xFF
        shift = 6 - 2 * (i % 4)
        if i < 4:
            b25 |= (v & 3) << shift
        else:
            b26 |= (v & 3) << shift
    out[0] = b25
    out[1] = b26
    return bytes(out)


# ---------------------------------------------------------------- established / standard

def _decode_established(x):
    bts = (x[35], x[36], x[37])
    names = []
    for i, name in enumerate(EST_NAMES):
        if bts[i // 8] & (1 << (7 - (i % 8))):
            names.append(name)
    other = bts[2] & 0x7F  # reserved manufacturer timings (bits for i17..23)
    d = {"established_timings": names}
    if other:
        d["established_other"] = other
    # verify
    if _encode_established(d) != bytes(bts):
        return {"established_timings_raw": b2h(bytes(bts))}
    return d


def _encode_established(d):
    if "established_timings_raw" in d:
        return h2b(d["established_timings_raw"])
    bts = bytearray(3)
    for name in d.get("established_timings", []):
        i = _EST_BY_NAME[name]
        bts[i // 8] |= 1 << (7 - (i % 8))
    bts[2] |= d.get("established_other", 0) & 0x7F
    return bytes(bts)


def _decode_standard(b1, b2):
    if (b1, b2) == (0x01, 0x01):
        return None
    if b1 <= 0x01:
        return {"raw": b2h(bytes([b1, b2]))}
    return {
        "hactive": (b1 + 31) * 8,
        "ratio": STD_RATIOS[(b2 >> 6) & 3],
        "refresh": (b2 & 0x3F) + 60,
    }


def _encode_standard(d):
    if d is None:
        return bytes([0x01, 0x01])
    if "raw" in d:
        return h2b(d["raw"])
    if d["hactive"] % 8:
        raise EdidError("standard timing hactive must be a multiple of 8")
    b1 = fit_range(d["hactive"] // 8 - 31, 0, 255, "standard timing hactive")
    if d["ratio"] not in _STD_RATIO_CODE:
        raise EdidError("standard timing ratio must be one of %s" % list(_STD_RATIO_CODE))
    refresh = fit_range(d["refresh"], 60, 123, "standard timing refresh")
    b2 = (_STD_RATIO_CODE[d["ratio"]] << 6) | (refresh - 60)
    return bytes([b1, b2])


# ---------------------------------------------------------------- descriptors

_STR_TAGS = {0xFC: "product_name", 0xFF: "serial_string", 0xFE: "unspecified_text"}
_STR_TAG_BY_TYPE = {v: k for k, v in _STR_TAGS.items()}


def _decode_descriptor(slot, annotate=False):
    if dtd.is_dtd(slot):
        return dtd.decode(slot, annotate=annotate)
    if slot[0] == 0 and slot[1] == 0 and slot[2] == 0:
        tag = slot[3]
        b4 = slot[4]
        payload = slot[5:18]
        if tag in _STR_TAGS and b4 == 0:
            text, canon = _decode_string13(payload)
            d = {"type": _STR_TAGS[tag], "text": text}
            if not canon:
                d["raw_payload"] = b2h(payload)
            return d
        if tag == 0x10 and b4 == 0 and all(v == 0 for v in payload):
            return {"type": "dummy"}
        if tag == 0xFD:
            return _decode_range_limits(slot, annotate=annotate)
        # other / non-canonical-framing display descriptors: preserve whole slot
        return {"type": "display_descriptor", "tag": tag, "raw": b2h(bytes(slot[:18]))}
    # bytes 0/1 zero but byte 2 nonzero: malformed, preserve verbatim
    return {"type": "descriptor_raw", "raw": b2h(bytes(slot[:18]))}


def _encode_descriptor(d):
    t = d.get("type")
    if t == "detailed_timing":
        return dtd.encode(d)
    if t in _STR_TAG_BY_TYPE:
        tag = _STR_TAG_BY_TYPE[t]
        if "raw_payload" in d:
            payload = h2b(d["raw_payload"])
        else:
            payload = _make_string13(d["text"])
        return bytes([0, 0, 0, tag, 0]) + payload
    if t == "dummy":
        return bytes([0, 0, 0, 0x10, 0]) + b"\x00" * 13
    if t == "range_limits":
        return _encode_range_limits(d)
    if t in ("display_descriptor", "descriptor_raw"):
        return h2b(d["raw"])
    raise EdidError("unknown descriptor type: %r" % (t,))


def _decode_range_limits(slot, annotate=False):
    d = {
        "type": "range_limits",
        "offset_flags": slot[4],
        "v_min": slot[5], "v_max": slot[6],
        "h_min": slot[7], "h_max": slot[8],
        "max_pixel_clock_mhz_div10": slot[9],
        "range_class": slot[10],
        "extra": b2h(bytes(slot[11:18])),
    }
    return d


def _encode_range_limits(d):
    body = bytes([
        0, 0, 0, 0xFD,
        d["offset_flags"],
        d["v_min"], d["v_max"], d["h_min"], d["h_max"],
        d["max_pixel_clock_mhz_div10"], d["range_class"],
    ]) + h2b(d["extra"])
    if len(body) != 18:
        raise EdidError("range_limits 'extra' must be 7 bytes")
    return body


# ---------------------------------------------------------------- top level

def decode(x, annotate=False):
    if len(x) < 128:
        raise EdidError("base block must be 128 bytes")
    if bytes(x[0:8]) != HEADER:
        raise EdidError("missing EDID header magic")

    minor = x[19]
    analog = not (x[20] & 0x80)
    pnp_code, mfg_rsv = pnp.decode(x[8], x[9])

    out = {
        "manufacturer": pnp_code,
        "product_code": u16le(x, 10),
        "serial_number": u32le(x, 12),
        "week": x[16],
        "year": 1990 + x[17],
        "version": x[18],
        "revision": minor,
        "video_input": _decode_video_input(x[20], minor),
        "image_size": {"h_cm": x[21], "v_cm": x[22]},
        "gamma": _decode_gamma(x[23]),
        "features": _decode_features(x[24], minor, analog),
        "chromaticity": _decode_chroma(x),
        "descriptors": [
            _decode_descriptor(x[off:off + 18], annotate=annotate)
            for off in (54, 72, 90, 108)
        ],
    }
    out.update(_decode_established(x))
    out["standard_timings"] = [
        _decode_standard(x[38 + i * 2], x[39 + i * 2]) for i in range(8)
    ]
    out["extension_count"] = x[126]
    if mfg_rsv:
        out["manufacturer_reserved_bit"] = mfg_rsv

    expected = checksum.compute(x[0:127])
    if x[127] != expected:
        out["checksum_override"] = x[127]
    return out


def _decode_gamma(byte):
    if byte == 0xFF:
        return "extension"
    return (byte + 100) / 100.0


def _encode_gamma(g):
    if g in ("extension", None):
        return 0xFF
    raw = round(g * 100) - 100
    if not 0 <= raw <= 0xFE:
        raise EdidError("gamma out of range: %r" % (g,))
    return raw


def encode(d, num_extensions=0):
    x = bytearray(128)
    x[0:8] = HEADER
    minor = d["revision"]
    analog = not d["video_input"].get("digital", True) if isinstance(d["video_input"], dict) else False
    if isinstance(d["video_input"], dict) and "raw" in d["video_input"]:
        analog = not (d["video_input"]["raw"] & 0x80)

    b8, b9 = pnp.encode(d["manufacturer"], d.get("manufacturer_reserved_bit", 0))
    x[8] = b8
    x[9] = b9
    x[10:12] = put_u16le(fit(d["product_code"], 16, "product_code"))
    x[12:16] = put_u32le(fit(d["serial_number"], 32, "serial_number"))
    x[16] = fit_range(d["week"], 0, 255, "week")
    x[17] = fit_range(d["year"], 1990, 2245, "year") - 1990
    x[18] = fit_range(d["version"], 0, 255, "version")
    x[19] = minor
    x[20] = _encode_video_input(d["video_input"], minor)
    x[21] = fit_range(d["image_size"]["h_cm"], 0, 255, "image_size.h_cm")
    x[22] = fit_range(d["image_size"]["v_cm"], 0, 255, "image_size.v_cm")
    x[23] = _encode_gamma(d["gamma"])
    x[24] = _encode_features(d["features"], minor, analog)
    x[25:35] = _encode_chroma(d["chromaticity"])
    x[35:38] = _encode_established(d)
    st = d["standard_timings"]
    for i in range(8):
        x[38 + i * 2:40 + i * 2] = _encode_standard(st[i] if i < len(st) else None)
    descs = d["descriptors"]
    for i, off in enumerate((54, 72, 90, 108)):
        body = _encode_descriptor(descs[i])
        if len(body) != 18:
            raise EdidError("descriptor %d did not encode to 18 bytes" % i)
        x[off:off + 18] = body
    x[126] = fit_range(d.get("extension_count", num_extensions), 0, 255, "extension_count")
    if "checksum_override" in d:
        x[127] = d["checksum_override"]
    else:
        x[127] = checksum.compute(x[0:127])
    return bytes(x)
