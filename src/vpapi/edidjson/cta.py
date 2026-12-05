# SPDX-License-Identifier: MIT
"""CTA-861 extension block (tag 0x02) codec.  Spec: docs/spec/cta-framing.md.

Framing + simple data blocks are modeled semantically; vendor/Dolby/HDR10+ blocks dispatch
to cta_vendor.py.  Every data block is decoded then immediately re-encoded and compared to
its original bytes; any mismatch falls back to a raw-hex block, so the whole CTA codec is
byte-exact by construction and semantic coverage can grow without risking round-trips.
"""

from . import base as basemod
from . import checksum
from . import cta_vendor
from . import oui as ouimod
from . import tables
from ._util import EdidError, b2h, fit, h2b

CTA_TAG = 0x02

EXT_TAG_NAMES = {
    0x00: "video_capability",
    0x01: "vendor_video",
    0x02: "vesa_display_device",
    0x03: "vesa_video_timing",
    0x04: "hdmi_video",
    0x05: "colorimetry",
    0x06: "hdr_static_metadata",
    0x07: "hdr_dynamic_metadata",
    0x0D: "video_format_preference",
    0x0E: "ycbcr420_video",
    0x0F: "ycbcr420_capability_map",
    0x11: "vendor_audio",
    0x12: "room_configuration",
    0x13: "speaker_location",
    0x15: "infoframe",
    0x20: "native_video_resolution",
    0x21: "product_information",
    0x22: "displayid_type7_timing",
    0x23: "displayid_type8_timing",
    0x2A: "displayid_type10_timing",
    0x78: "hdmi_forum_eeodb",
    0x79: "hdmi_forum_scdb",
    0x7A: "hdmi_forum_sbtmdb",
}

DOLBY_OUI = 0x00D046
HDR10PLUS_OUI = 0x90848B
HDMI_OUI = 0x000C03
HDMI_FORUM_OUI = 0xC45DD8
AMD_OUI = 0x00001A


# ---------------------------------------------------------------- simple data blocks

# Audio Data Block (tag 1): each 3-byte Short Audio Descriptor is decoded into
# structured, editable fields (format, channels, sample rates, format-specific
# byte-2 fields) via _decode_sad, and re-encoded by _encode_sad. Per the usual
# verified-fallback pattern, a SAD that doesn't re-encode byte-exactly (reserved
# bits set, or an unmodeled format like the 0x0F extension types) is kept as a
# raw {"bytes": "..."} instead, so byte-exactness is guaranteed. _sad_derived
# still supplies the full human annotation under _derived when annotate=True.

_AUDIO_FORMATS = {
    1: "Linear PCM", 2: "AC-3", 3: "MPEG 1 (Layers 1 & 2)", 4: "MPEG 1 Layer 3 (MP3)",
    5: "MPEG2 (multichannel)", 6: "AAC LC", 7: "DTS", 8: "ATRAC", 9: "One Bit Audio",
    10: "Enhanced AC-3 (DD+)", 11: "DTS-HD", 12: "MAT (MLP)", 13: "DST", 14: "WMA Pro",
    15: "use ext_format",
}
_AUDIO_EXT_FORMATS = {
    1: "HE AAC (Obsolete)", 2: "HE AAC v2 (Obsolete)", 3: "MPEG Surround (Obsolete)",
    4: "MPEG-4 HE AAC", 5: "MPEG-4 HE AAC v2", 6: "MPEG-4 AAC LC", 7: "DRA",
    8: "MPEG-4 HE AAC + MPEG Surround", 10: "MPEG-4 AAC LC + MPEG Surround",
    11: "MPEG-H 3D Audio", 12: "AC-4", 13: "L-PCM 3D Audio", 14: "Auro-Cx",
    15: "MPEG-D USAC",
}
# Byte 1 (sample-rate bitmask) bit -> rate kHz.
_SAMPLE_RATES = {6: 192, 5: 176.4, 4: 96, 3: 88.2, 2: 48, 1: 44.1, 0: 32}


def _sad_derived(b0, b1, b2):
    fmt = (b0 & 0x78) >> 3
    out = {"format_code": fmt}
    if fmt == 15:
        ext = (b2 & 0xF8) >> 3
        out["ext_format_code"] = ext
        out["format"] = _AUDIO_EXT_FORMATS.get(ext, "reserved")
    else:
        ext = 0
        out["format"] = _AUDIO_FORMATS.get(fmt, "reserved")
    # Max channels (format-dependent).
    if fmt == 15 and ext == 11:
        out["mpeg_h_3d_audio_level"] = b0 & 0x07
    elif fmt == 15 and ext == 13:
        out["max_channels"] = (((b1 & 0x80) >> 3) | ((b0 & 0x80) >> 4) | (b0 & 0x07)) + 1
    else:
        out["max_channels"] = (b0 & 0x07) + 1
    out["sample_rates_khz"] = [r for bit, r in sorted(_SAMPLE_RATES.items(),
                                                       key=lambda kv: kv[1]) if b1 & (1 << bit)]
    # Format-dependent byte 2.
    if fmt == 1 or ext == 13:
        out["sample_sizes_bits"] = [s for bit, s in ((2, 24), (1, 20), (0, 16)) if b2 & (1 << bit)]
    elif fmt <= 8:
        out["max_bit_rate_kbps"] = b2 * 8
    elif fmt == 10:
        out["joint_object_coding"] = bool(b2 & 0x01)
        out["joint_object_coding_acmod28"] = bool(b2 & 0x02)
    elif fmt == 11:
        out["dts_x"] = bool(b2 & 0x02)
        out["format_dependent_value"] = b2
    elif fmt == 12:
        out["supports_object_and_channel_pcm"] = bool(b2 & 0x01)
        if b2 & 0x01:
            out["hash_not_required"] = bool(b2 & 0x02)
    elif fmt == 14:
        out["profile"] = b2 & 0x07
    elif 9 <= fmt <= 13:
        out["format_dependent_value"] = b2
    elif ext == 11:
        out["mpeg_h_3d_low_complexity_profile"] = bool(b2 & 0x01)
    elif ext in (4, 5, 6, 8, 10):
        out["aac_frame_lengths"] = [f for bit, f in ((2, "1024_TL"), (1, "960_TL")) if b2 & (1 << bit)]
        if ext >= 8:
            out["mpeg_surround_signaling"] = bool(b2 & 0x01)
        if ext == 6:
            out["supports_22_2ch_system_h"] = bool(b2 & 0x01)
    elif ext in (12, 14):
        out["format_dependent_value"] = b2 & 0x07
    return out


def _decode_sad(b0, b1, b2):
    """Structured, encodable decode of one 3-byte SAD.

    Returns a dict of stored fields, or None for formats we don't model
    (format 0, and the 0x0F extension types) so the caller keeps raw bytes."""
    fmt = (b0 & 0x78) >> 3
    if fmt == 0 or fmt == 15:
        return None
    sad = {
        "format_code": fmt,
        "max_channels": (b0 & 0x07) + 1,
        "sample_rates_khz": [r for bit, r in sorted(_SAMPLE_RATES.items(),
                                                    key=lambda kv: kv[1]) if b1 & (1 << bit)],
    }
    if fmt == 1:
        sad["sample_sizes_bits"] = [s for bit, s in ((2, 24), (1, 20), (0, 16)) if b2 & (1 << bit)]
    elif 2 <= fmt <= 8:
        sad["max_bit_rate_kbps"] = b2 * 8
    elif fmt == 10:
        sad["joint_object_coding"] = bool(b2 & 0x01)
        sad["joint_object_coding_acmod28"] = bool(b2 & 0x02)
    elif fmt == 12:
        sad["supports_object_and_channel_pcm"] = bool(b2 & 0x01)
        sad["hash_not_required"] = bool(b2 & 0x02)
    elif fmt == 14:
        sad["profile"] = b2 & 0x07
    else:  # 9 (One Bit Audio), 11 (DTS-HD), 13 (DST): byte 2 is an opaque value
        sad["format_dependent_value"] = b2
    return sad


def _encode_sad(sad):
    """Encode a structured SAD back to its 3 bytes (raises on an unmodeled format)."""
    fmt = fit(sad["format_code"], 4, "sad format_code")
    if fmt == 0 or fmt == 15:
        raise EdidError("unmodeled audio format_code %d" % fmt)
    b0 = (fmt << 3) | ((fit(sad["max_channels"], 4, "sad max_channels") - 1) & 0x07)
    b1 = 0
    rates = set(sad.get("sample_rates_khz", []))
    for bit, r in _SAMPLE_RATES.items():
        if r in rates:
            b1 |= (1 << bit)
    if fmt == 1:
        sizes = set(sad.get("sample_sizes_bits", []))
        b2 = sum(1 << bit for bit, s in ((2, 24), (1, 20), (0, 16)) if s in sizes)
    elif 2 <= fmt <= 8:
        b2 = (sad["max_bit_rate_kbps"] // 8) & 0xFF
    elif fmt == 10:
        b2 = int(bool(sad.get("joint_object_coding"))) \
            | (int(bool(sad.get("joint_object_coding_acmod28"))) << 1)
    elif fmt == 12:
        b2 = int(bool(sad.get("supports_object_and_channel_pcm"))) \
            | (int(bool(sad.get("hash_not_required"))) << 1)
    elif fmt == 14:
        b2 = sad.get("profile", 0) & 0x07
    else:
        b2 = sad["format_dependent_value"] & 0xFF
    return bytes([b0 & 0xFF, b1 & 0xFF, b2])


def _decode_audio(payload, annotate):
    if len(payload) % 3:
        return None
    sads = []
    for i in range(0, len(payload), 3):
        chunk = payload[i:i + 3]
        b0, b1, b2 = chunk[0], chunk[1], chunk[2]
        sad = _decode_sad(b0, b1, b2)
        # Verified raw-fallback: only keep the structured form if it re-encodes
        # to the exact original bytes; otherwise store the raw bytes.
        if sad is not None:
            try:
                if _encode_sad(sad) != bytes(chunk):
                    sad = None
            except Exception:
                sad = None
        if sad is None:
            sad = {"bytes": b2h(chunk)}
        if annotate:
            if "bytes" in sad:
                sad["_derived"] = _sad_derived(b0, b1, b2)
            else:
                der = {"format": _AUDIO_FORMATS.get(sad["format_code"], "reserved")}
                if sad["format_code"] == 11:
                    der["dts_x"] = bool(b2 & 0x02)
                sad["_derived"] = der
        sads.append(sad)
    return {"block": "audio", "sads": sads}


def _encode_audio(d):
    out = bytearray()
    for s in d["sads"]:
        out += h2b(s["bytes"]) if "bytes" in s else _encode_sad(s)
    return bytes(out)


def _decode_video(payload, annotate):
    svds = []
    for svd in payload:
        if (svd - 1) & 0x40:
            s = {"vic": svd, "native": False}
        else:
            s = {"vic": svd & 0x7F, "native": bool(svd & 0x80)}
        if annotate:
            res = tables.vic(s["vic"])
            if res:
                s["res"] = res
        svds.append(s)
    return {"block": "video", "svds": svds}


def _encode_video(d):
    out = bytearray()
    for s in d["svds"]:
        vic = fit(s["vic"], 8, "svd vic")
        if vic <= 64:
            out.append(vic | (0x80 if s.get("native") else 0))
        else:
            out.append(vic)
    return bytes(out)


_SPEAKER_MAP = [
    "FL/FR", "LFE1", "FC", "BL/BR", "BC", "FLc/FRc", "RLC/RRC", "FLw/FRw",
    "TpFL/TpFR", "TpC", "TpFC", "LS/RS", "LFE2", "TpBC", "SiL/SiR", "TpSiL/TpSiR",
    "TpBL/TpBR", "BtFC", "BtFL/BtFR", "TpLS/TpRS", "LSd/RSd",
]


def _decode_speaker(payload, annotate):
    out = {"block": "speaker_allocation", "bytes": b2h(payload)}
    if annotate and len(payload) >= 3:
        mask = payload[0] | (payload[1] << 8) | (payload[2] << 16)
        out["_derived"] = {
            "speakers": [n for i, n in enumerate(_SPEAKER_MAP) if mask & (1 << i)],
        }
    return out


def _encode_speaker(d):
    return h2b(d["bytes"])


# --------------------------------------------------- extended-tag semantic blocks
#
# Each of these operates on the post-ext-tag payload (the bytes after the
# combined extended-tag byte).  They return a dict whose "block" discriminator
# routes the matching encoder in _encode_extended.  On any unmodeled / mismatched
# shape they return None so _decode_block falls back to the raw "extended" form.

# -- Video Capability Data Block (ext 0x00) -- single byte, all bits STORED.

def _decode_vcdb(rest, annotate):
    if len(rest) != 1:
        return None
    d = rest[0]
    out = {
        "block": "video_capability", "extended_tag": 0x00, "name": "video_capability",
        "qy": bool(d & 0x80), "qs": bool(d & 0x40),
        "s_pt": (d >> 4) & 0x03, "s_it": (d >> 2) & 0x03, "s_ce": d & 0x03,
    }
    return out


def _encode_vcdb(d):
    b = (int(d["qy"]) << 7) | (int(d["qs"]) << 6) \
        | ((d["s_pt"] & 3) << 4) | ((d["s_it"] & 3) << 2) | (d["s_ce"] & 3)
    return _frame_extended(0x00, bytes([b]))


# -- Colorimetry Data Block (ext 0x05) -- 2 bytes.  byte1 bits1-3 reserved.

_COLORIMETRY1 = ("xvYCC601", "xvYCC709", "sYCC601", "opYCC601",
                 "opRGB", "BT2020cYCC", "BT2020YCC", "BT2020RGB")
_COLORIMETRY2 = ("md0", None, None, None, "default", "srgb", "ictcp", "st2113rgb")


def _decode_colorimetry(rest, annotate):
    if len(rest) != 2:
        return None
    b0, b1 = rest[0], rest[1]
    out = {"block": "colorimetry", "extended_tag": 0x05, "name": "colorimetry"}
    for i, nm in enumerate(_COLORIMETRY1):
        out[nm] = bool(b0 & (1 << i))
    for i, nm in enumerate(_COLORIMETRY2):
        if nm is not None:
            out[nm] = bool(b1 & (1 << i))
    rsv = (b1 >> 1) & 0x07  # bits 1-3 reserved (F41-F43)
    if rsv:
        out["reserved_byte1_bits1_3"] = rsv
    return out


def _encode_colorimetry(d):
    b0 = 0
    for i, nm in enumerate(_COLORIMETRY1):
        if d.get(nm):
            b0 |= 1 << i
    b1 = 0
    for i, nm in enumerate(_COLORIMETRY2):
        if nm is not None and d.get(nm):
            b1 |= 1 << i
    b1 |= (d.get("reserved_byte1_bits1_3", 0) & 0x07) << 1
    return _frame_extended(0x05, bytes([b0, b1]))


# -- HDR Static Metadata Data Block (ext 0x06) -- 2..5 bytes.

def _decode_hdr_static(rest, annotate):
    if not (2 <= len(rest) <= 5):
        return None
    out = {"block": "hdr_static_metadata", "extended_tag": 0x06,
           "name": "hdr_static_metadata", "eotf": rest[0], "sm": rest[1]}
    if len(rest) >= 3:
        out["max_luminance"] = rest[2]
    if len(rest) >= 4:
        out["max_frame_avg_luminance"] = rest[3]
    if len(rest) >= 5:
        out["min_luminance"] = rest[4]
    if annotate:
        out["_derived"] = _hdr_static_derived(rest)
    return out


def _hdr_static_derived(rest):
    eotf_map = ("traditional_sdr", "traditional_hdr", "smpte_st2084", "hlg")
    der = {
        "eotf": [eotf_map[i] if i < len(eotf_map) else "unknown_%d" % i
                 for i in range(6) if rest[0] & (1 << i)],
        "static_metadata_types": ["type_%d" % (i + 1) for i in range(8) if rest[1] & (1 << i)],
    }
    if len(rest) >= 3:
        der["max_luminance_cdm2"] = round(50.0 * (2 ** (rest[2] / 32.0)), 3)
    if len(rest) >= 4:
        der["max_frame_avg_luminance_cdm2"] = round(50.0 * (2 ** (rest[3] / 32.0)), 3)
    if len(rest) >= 5:
        base_max = 50.0 * (2 ** (rest[2] / 32.0))
        der["min_luminance_cdm2"] = round(base_max * (rest[4] / 255.0) ** 2 / 100.0, 6)
    return der


def _encode_hdr_static(d):
    out = bytearray([d["eotf"] & 0xFF, d["sm"] & 0xFF])
    if "max_luminance" in d:
        out.append(d["max_luminance"] & 0xFF)
        if "max_frame_avg_luminance" in d:
            out.append(d["max_frame_avg_luminance"] & 0xFF)
            if "min_luminance" in d:
                out.append(d["min_luminance"] & 0xFF)
    return _frame_extended(0x06, bytes(out))


# -- Video Format Preference Data Block (ext 0x0D) -- list of SVR bytes.

def _decode_vfpdb(rest, annotate):
    if len(rest) < 1:
        return None
    out = {"block": "video_format_preference", "extended_tag": 0x0D,
           "name": "video_format_preference", "svrs": list(rest)}
    if annotate:
        out["_derived"] = {"svr_kinds": [_svr_kind(s) for s in rest]}
    return out


def _svr_kind(svr):
    if (0 < svr < 128) or (192 < svr < 254):
        return "vic_%d" % svr
    if 129 <= svr <= 144:
        return "dtd_%d" % (svr - 128)
    if 145 <= svr <= 160:
        return "vtdb_%d" % (svr - 144)
    if 161 <= svr <= 175:
        return "rid_rate_%d" % (svr - 160)
    if svr == 254:
        return "t8vtdb"
    return "reserved_%d" % svr


def _encode_vfpdb(d):
    return _frame_extended(0x0D, bytes(b & 0xFF for b in d["svrs"]))


# -- YCbCr 4:2:0 Video Data Block (ext 0x0E) -- SVDs, same byte format as tag 2.

def _decode_ycbcr420_video(rest, annotate):
    v = _decode_video(bytes(rest), annotate)
    if v is None:
        return None
    v["block"] = "ycbcr420_video"
    v["extended_tag"] = 0x0E
    v["name"] = "ycbcr420_video"
    return v


def _encode_ycbcr420_video(d):
    return _frame_extended(0x0E, _encode_video(d))


# -- YCbCr 4:2:0 Capability Map (ext 0x0F) -- bitmap over the VDB SVD list.

def _decode_y420cmdb(rest, annotate):
    out = {"block": "ycbcr420_capability_map", "extended_tag": 0x0F,
           "name": "ycbcr420_capability_map", "map": b2h(rest)}
    if annotate:
        if len(rest) == 0:
            out["_derived"] = {"all_vdb_svds": True, "svd_indices": []}
        else:
            idx = [i * 8 + j for i in range(len(rest)) for j in range(8) if rest[i] & (1 << j)]
            out["_derived"] = {"all_vdb_svds": False, "svd_indices": idx}
    return out


def _encode_y420cmdb(d):
    return _frame_extended(0x0F, h2b(d["map"]))


# ---------------------------------------------------------------- vendor / extended

def _decode_vendor3(payload, annotate):
    if len(payload) < 3:
        return None
    oui_val = ouimod.oui_from_wire(payload[0:3])
    vp = payload[3:]
    vendor = ouimod.name(oui_val)
    base = {"block": "vendor", "oui": ouimod.oui_to_str(oui_val), "vendor": vendor}
    if oui_val == HDMI_OUI:
        model = cta_vendor.decode_hdmi_vsdb(vp, annotate)
        if model is not None:
            base.update(model)
            return base
    elif oui_val == HDMI_FORUM_OUI:
        model = cta_vendor.decode_hdmi_forum(vp, annotate)
        if model is not None:
            base.update(model)
            return base
    elif oui_val == AMD_OUI:
        model = cta_vendor.decode_amd(vp, annotate)
        if model is not None:
            base.update(model)
            return base
    base["payload"] = b2h(vp)
    return base


# Extended-tag -> (decode_fn, encode_block_discriminator).  Encoders are wired by
# the "block" discriminator in _encode_block, so we only need the decode side here.
_EXT_SEMANTIC = {
    0x00: _decode_vcdb,
    0x05: _decode_colorimetry,
    0x06: _decode_hdr_static,
    0x0D: _decode_vfpdb,
    0x0E: _decode_ycbcr420_video,
    0x0F: _decode_y420cmdb,
}


def _decode_extended(ext, rest, annotate):
    fn = _EXT_SEMANTIC.get(ext)
    if fn is not None:
        model = fn(bytes(rest), annotate)
        if model is not None:
            return model
    if ext == 0x79 and len(rest) >= 2:
        # HDMI Forum SCDB: 2 reserved bytes, then the shared cta_hf_scdb payload.
        model = cta_vendor.decode_hdmi_forum(rest[2:], annotate)
        if model is not None:
            model["block"] = "hdmi_forum_scdb"
            model["extended_tag"] = 0x79
            model["name"] = "hdmi_forum_scdb"
            model["scdb_reserved"] = b2h(rest[0:2])
            return model
    if ext in (0x01, 0x11) and len(rest) >= 3:
        oui_val = ouimod.oui_from_wire(rest[0:3])
        vp = rest[3:]
        vendor = ouimod.name(oui_val)
        blk = "vendor_video" if ext == 0x01 else "vendor_audio"
        out = {"block": blk, "extended_tag": ext,
               "oui": ouimod.oui_to_str(oui_val), "vendor": vendor}
        model = None
        if ext == 0x01 and oui_val == DOLBY_OUI:
            model = cta_vendor.decode_dolby_video(vp, annotate)
        elif ext == 0x01 and oui_val == HDR10PLUS_OUI:
            model = cta_vendor.decode_hdr10plus(vp, annotate)
        elif ext == 0x11 and oui_val == DOLBY_OUI:
            model = cta_vendor.decode_dolby_audio(vp, annotate)
        if model is not None:
            out.update(model)
        else:
            out["payload"] = b2h(vp)
        return out
    out = {"block": "extended", "extended_tag": ext, "payload": b2h(rest)}
    if ext in EXT_TAG_NAMES:
        out["name"] = EXT_TAG_NAMES[ext]
    return out


def _frame_extended(ext, rest):
    total = 1 + len(rest)
    return bytes([(0x07 << 5) | (total & 0x1F), ext]) + rest


# ---------------------------------------------------------------- per-block dispatch

def _decode_block(raw, annotate):
    tag = (raw[0] & 0xE0) >> 5
    length = raw[0] & 0x1F
    payload = raw[1:1 + length]
    d = None
    if tag == 1:
        d = _decode_audio(payload, annotate)
    elif tag == 2:
        d = _decode_video(payload, annotate)
    elif tag == 3:
        d = _decode_vendor3(payload, annotate)
    elif tag == 4:
        d = _decode_speaker(payload, annotate)
    elif tag == 5:
        d = {"block": "vesa_dtc", "payload": b2h(payload)}
    elif tag == 7 and length >= 1:
        d = _decode_extended(payload[0], payload[1:], annotate)
    if d is not None:
        try:
            if _encode_block(d) == bytes(raw):
                return d
        except Exception:
            pass
    # Raw fallback: byte-exact, but annotate the tag so an unmodeled-but-known block
    # (e.g. tag 6 Video Format Data Block) isn't indistinguishable from a corrupt one.
    out = {"block": "raw", "tag": tag, "bytes": b2h(raw)}
    name = _SHORT_TAG_NAMES.get(tag)
    if tag == 7 and length >= 1:
        out["extended_tag"] = payload[0]
        name = EXT_TAG_NAMES.get(payload[0])
    if name:
        out["name"] = name
    return out


_SHORT_TAG_NAMES = {
    1: "audio", 2: "video", 3: "vendor_specific", 4: "speaker_allocation",
    5: "vesa_dtc", 6: "video_format_data",
}


def _encode_block(d):
    blk = d["block"]
    if blk == "raw":
        return h2b(d["bytes"])
    if blk == "audio":
        return _short(1, _encode_audio(d))
    if blk == "video":
        return _short(2, _encode_video(d))
    if blk == "speaker_allocation":
        return _short(4, _encode_speaker(d))
    if blk == "vesa_dtc":
        return _short(5, h2b(d["payload"]))
    if blk == "video_capability":
        return _encode_vcdb(d)
    if blk == "colorimetry":
        return _encode_colorimetry(d)
    if blk == "hdr_static_metadata":
        return _encode_hdr_static(d)
    if blk == "video_format_preference":
        return _encode_vfpdb(d)
    if blk == "ycbcr420_video":
        return _encode_ycbcr420_video(d)
    if blk == "ycbcr420_capability_map":
        return _encode_y420cmdb(d)
    if blk == "hdmi_forum_scdb":
        return _frame_extended(d["extended_tag"],
                               h2b(d["scdb_reserved"]) + cta_vendor.encode_hdmi_forum(d))
    if blk == "vendor":
        oui_val = ouimod.str_to_oui(d["oui"])
        kind = d.get("kind")
        if kind == "hdmi":
            vp = cta_vendor.encode_hdmi_vsdb(d)
        elif kind == "hdmi_forum":
            vp = cta_vendor.encode_hdmi_forum(d)
        elif kind == "amd_freesync":
            vp = cta_vendor.encode_amd(d)
        else:
            vp = h2b(d["payload"])
        return _short(3, ouimod.oui_to_wire(oui_val) + vp)
    if blk in ("vendor_video", "vendor_audio"):
        ext = d["extended_tag"]
        oui_val = ouimod.str_to_oui(d["oui"])
        kind = d.get("kind")
        if kind == "dolby_vision":
            vp = cta_vendor.encode_dolby_video(d)
        elif kind == "hdr10plus":
            vp = cta_vendor.encode_hdr10plus(d)
        elif kind == "dolby_audio":
            vp = cta_vendor.encode_dolby_audio(d)
        else:
            vp = h2b(d["payload"])
        return _frame_extended(ext, ouimod.oui_to_wire(oui_val) + vp)
    if blk == "extended":
        return _frame_extended(d["extended_tag"], h2b(d["payload"]))
    raise EdidError("unknown CTA data block: %r" % (blk,))


def _short(tag, payload):
    return bytes([(tag << 5) | (len(payload) & 0x1F)]) + payload


# ---------------------------------------------------------------- top level

def decode(x, annotate=False):
    revision = x[1]
    dtd_offset = x[2]
    f = x[3]
    flags = {
        "underscan": bool(f & 0x80),
        "basic_audio": bool(f & 0x40),
        "ycbcr444": bool(f & 0x20),
        "ycbcr422": bool(f & 0x10),
        "native_dtd_count": f & 0x0F,
    }
    out = {"type": "cta-861", "revision": revision, "flags": flags, "dtd_offset": dtd_offset}

    data_blocks = []
    if revision >= 3 and dtd_offset >= 4:
        i = 4
        while i < dtd_offset:
            blklen = (x[i] & 0x1F) + 1
            raw = bytes(x[i:i + blklen])
            data_blocks.append(_decode_block(raw, annotate))
            i += blklen
    out["data_blocks"] = data_blocks

    dtds = []
    pos = dtd_offset if dtd_offset >= 4 else 127
    if dtd_offset >= 4:
        while pos + 18 <= 127:
            slot = x[pos:pos + 18]
            if all(v == 0 for v in slot):
                break
            dtds.append(basemod._decode_descriptor(slot, annotate=annotate))
            pos += 18
    out["dtds"] = dtds

    pad_start = pos if dtd_offset >= 4 else (4 if dtd_offset == 0 else dtd_offset)
    out["padding"] = b2h(bytes(x[pad_start:127]))

    expected = checksum.compute(x[0:127])
    if x[127] != expected:
        out["checksum_override"] = x[127]
    return out


def encode(d):
    revision = d["revision"]
    f = d["flags"]
    flags_byte = (int(f["underscan"]) << 7) | (int(f["basic_audio"]) << 6) \
        | (int(f["ycbcr444"]) << 5) | (int(f["ycbcr422"]) << 4) | (f["native_dtd_count"] & 0x0F)

    datablock_bytes = b"".join(_encode_block(b) for b in d.get("data_blocks", []))
    dtds = d.get("dtds", [])
    dtd_bytes = b"".join(basemod._encode_descriptor(t) for t in dtds)

    if datablock_bytes:
        dtd_offset = 4 + len(datablock_bytes)
    elif dtds:
        dtd_offset = 4
    else:
        dtd_offset = d.get("dtd_offset", 0)

    out = bytearray(128)
    out[0] = CTA_TAG
    out[1] = revision
    out[2] = dtd_offset
    out[3] = flags_byte
    out[4:4 + len(datablock_bytes)] = datablock_bytes
    pad_start = 4 if dtd_offset == 0 else dtd_offset
    out[dtd_offset:dtd_offset + len(dtd_bytes)] = dtd_bytes if dtd_offset >= 4 else b""
    pad_start = (dtd_offset + len(dtd_bytes)) if dtd_offset >= 4 else pad_start
    padding = h2b(d.get("padding", ""))
    out[pad_start:pad_start + len(padding)] = padding

    if "checksum_override" in d:
        out[127] = d["checksum_override"]
    else:
        out[127] = checksum.compute(out[0:127])
    return bytes(out)
