# SPDX-License-Identifier: MIT
"""CTA-861 vendor-specific data blocks: HDMI VSDB, HDMI Forum, Dolby Vision, HDR10+,
Dolby audio.  Spec: docs/spec/cta-dolby-hdr10plus.md and cta-vendor-ext.md.

Each decode_*/encode_* pair operates on the *vendor payload* = the data-block bytes AFTER
the 3-byte OUI.  cta.py verifies every block round-trips and falls back to raw hex on any
mismatch, so these may return None ("can't model semantically; keep raw") safely.
"""

from . import tables
from ._util import EdidError, b2h, fit, h2b

# --- PQ -> cd/m^2 (derived display only) -------------------------------------------------


def pq2nits(pq):
    m1 = 2610.0 / 16384
    m2 = 128 * (2523.0 / 4096)
    c1 = 3424.0 / 4096
    c2 = 32 * (2413.0 / 4096)
    c3 = 32 * (2392.0 / 4096)
    e = pq ** (1.0 / m2)
    v = max(e - c1, 0.0)
    v /= (c2 - c3 * e)
    return (v ** (1.0 / m1)) * 10000.0


# --- Dolby Vision VSVDB (ext tag 0x01, OUI 00-D0-46) -------------------------------------

DV_INTERFACE = {0: "low_latency", 1: "low_latency+ll_hdmi",
                2: "standard+low_latency", 3: "standard+ll+ll_hdmi"}
_DV_INTERFACE_CODE = {v: k for k, v in DV_INTERFACE.items()}
DV_444 = {0: "not_supported", 1: "10bit", 2: "12bit", 3: "reserved"}
_DV_444_CODE = {v: k for k, v in DV_444.items()}


def decode_dolby_video(x, annotate=False):
    if len(x) < 1:
        return None
    version = (x[0] >> 5) & 0x07
    if version == 2 and len(x) == 7:
        d = {
            "kind": "dolby_vision", "version": 2,
            "yuv422_12bit": bool(x[0] & 0x01),
            "backlight_control": bool(x[0] & 0x02),
            "dm_version": (x[0] >> 2) & 0x07,
            "global_dimming": bool(x[1] & 0x04),
            "backlt_min_luma": x[1] & 0x03,
            "target_min_pq_raw": x[1] >> 3,
            "interface": DV_INTERFACE[x[2] & 0x03],
            "target_max_pq_raw": x[2] >> 3,
            "supports_10b_12b_444": DV_444[(((x[3] & 1) << 1) | (x[4] & 1))],
            "unique_gx_raw": x[3] >> 1,
            "unique_gy_raw": x[4] >> 1,
            "unique_rx_raw": x[5] >> 3,
            "unique_bx_raw": x[5] & 0x07,
            "unique_ry_raw": x[6] >> 3,
            "unique_by_raw": x[6] & 0x07,
        }
        rsv = (x[2] >> 2) & 1
        if rsv:
            d["reserved_x2_bit2"] = rsv
        if annotate:
            d["_derived"] = _dv_v2_derived(d)
        return d
    # v1: edid-decode reads x[3..6]; length==10 = explicit primaries, else "unique"
    # primaries packing (needs >= 7 bytes).  Trailing bytes (rare) are preserved verbatim.
    if version == 1 and len(x) >= 7:
        d = {
            "kind": "dolby_vision", "version": 1,
            "yuv422_12bit": bool(x[0] & 0x01),
            "supports_2160p60": bool(x[0] & 0x02),
            "dm_version": (x[0] >> 2) & 0x07,
            "global_dimming": bool(x[1] & 0x01),
            "target_max_luminance_raw": x[1] >> 1,
            "colorimetry": x[2] & 0x01,
            "target_min_luminance_raw": x[2] >> 1,
            "low_latency": x[3] & 0x01,
        }
        if len(x) == 10:
            d["primaries"] = {"rx": x[4], "ry": x[5], "gx": x[6], "gy": x[7],
                              "bx": x[8], "by": x[9]}
            rsv = x[3] >> 1  # only bit0 (low_latency) is defined in this form
            if rsv:
                d["reserved_x3_hi"] = rsv
        else:
            d["unique_rx_raw"] = x[6] >> 3
            d["unique_ry_raw"] = ((x[6] & 0x07) << 2) | (x[4] & 0x01) | ((x[5] & 0x01) << 1)
            d["unique_gx_raw"] = x[4] >> 1
            d["unique_gy_raw"] = x[5] >> 1
            d["unique_bx_raw"] = x[3] >> 5
            d["unique_by_raw"] = (x[3] >> 2) & 0x07
            rsv = (x[3] >> 1) & 0x01  # bit1 of x[3] is unused
            if rsv:
                d["reserved_x3_bit1"] = rsv
            if len(x) > 7:
                d["trailing"] = b2h(x[7:])
        if annotate:
            d["_derived"] = _dv_v1_derived(d)
        return d
    if version == 0 and len(x) >= 17:
        d = {
            "kind": "dolby_vision", "version": 0,
            "raw_x0": x[0],
            "yuv422_12bit": bool(x[0] & 0x01),
            "supports_2160p60": bool(x[0] & 0x02),
            "global_dimming": bool(x[0] & 0x04),
            "dm_version_byte": x[16],
            "target_min_pq_raw": (x[14] << 4) | (x[13] >> 4),
            "target_max_pq_raw": (x[15] << 4) | (x[13] & 0x0F),
            "primaries": {
                "rx": (x[1] >> 4) | (x[2] << 4), "ry": (x[1] & 0x0F) | (x[3] << 4),
                "gx": (x[4] >> 4) | (x[5] << 4), "gy": (x[4] & 0x0F) | (x[6] << 4),
                "bx": (x[7] >> 4) | (x[8] << 4), "by": (x[7] & 0x0F) | (x[9] << 4),
                "wx": (x[10] >> 4) | (x[11] << 4), "wy": (x[10] & 0x0F) | (x[12] << 4),
            },
        }
        if len(x) > 17:
            d["trailing"] = b2h(x[17:])
        if annotate:
            d["_derived"] = _dv_v0_derived(d)
        return d
    return None


def _dv_v1_derived(d):
    out = {
        "dm_version_str": "%d.x" % (d["dm_version"] + 2),
        "colorimetry_str": "P3-D65" if d["colorimetry"] else "ITU-R BT.709",
        "low_latency_str": "Standard + Low Latency" if d["low_latency"] else "Only Standard",
        "target_min_luminance_cdm2": (d["target_min_luminance_raw"] / 127.0) ** 2,
        "target_max_luminance_cdm2": 100 + d["target_max_luminance_raw"] * 50,
    }
    if "primaries" in d:
        p = d["primaries"]
        out.update({"Rx": p["rx"] / 256.0, "Ry": p["ry"] / 256.0,
                    "Gx": p["gx"] / 256.0, "Gy": p["gy"] / 256.0,
                    "Bx": p["bx"] / 256.0, "By": p["by"] / 256.0})
    else:
        out.update({
            "Rx": 0.625 + ((0.74609375 - 0.625) / 31.0) * d["unique_rx_raw"],
            "Ry": 0.25 + ((0.37109375 - 0.25) / 31.0) * d["unique_ry_raw"],
            "Gx": (0.49609375 / 127.0) * d["unique_gx_raw"],
            "Gy": 0.5 + ((0.99609375 - 0.5) / 127.0) * d["unique_gy_raw"],
            "Bx": 0.125 + ((0.15234375 - 0.125) / 7.0) * d["unique_bx_raw"],
            "By": 0.03125 + ((0.05859375 - 0.03125) / 7.0) * d["unique_by_raw"],
        })
    return out


def _dv_v0_derived(d):
    b = d["dm_version_byte"]
    p = d["primaries"]
    return {
        "dm_version_str": "%d.%d" % (b >> 4, b & 0xF),
        "target_min_pq_cdm2": pq2nits(d["target_min_pq_raw"] / 4095.0),
        "target_max_pq_cdm2": int(pq2nits(d["target_max_pq_raw"] / 4095.0)),
        "Rx": p["rx"] / 4096.0, "Ry": p["ry"] / 4096.0,
        "Gx": p["gx"] / 4096.0, "Gy": p["gy"] / 4096.0,
        "Bx": p["bx"] / 4096.0, "By": p["by"] / 4096.0,
        "Wx": p["wx"] / 4096.0, "Wy": p["wy"] / 4096.0,
    }


def _dv_v2_derived(d):
    tmin = 20 * d["target_min_pq_raw"]
    tmax = 2055 + 65 * d["target_max_pq_raw"]
    return {
        "dm_version_str": "%d.x" % (d["dm_version"] + 2),
        "backlt_min_luma_cdm2": 25 + d["backlt_min_luma"] * 25,
        "target_min_pq": tmin, "target_max_pq": tmax,
        "target_max_cdm2": int(pq2nits(tmax / 4095.0)),
        "Rx": 0.625 + d["unique_rx_raw"] / 256.0,
        "Ry": 0.25 + d["unique_ry_raw"] / 256.0,
        "Gx": d["unique_gx_raw"] / 256.0,
        "Gy": 0.5 + d["unique_gy_raw"] / 256.0,
        "Bx": 0.125 + d["unique_bx_raw"] / 256.0,
        "By": 0.03125 + d["unique_by_raw"] / 256.0,
    }


def encode_dolby_video(d):
    v = d["version"]
    if v == 2:
        for k, bits in (("dm_version", 3), ("backlt_min_luma", 2), ("target_min_pq_raw", 5),
                        ("target_max_pq_raw", 5), ("unique_gx_raw", 7), ("unique_gy_raw", 7),
                        ("unique_rx_raw", 5), ("unique_ry_raw", 5),
                        ("unique_bx_raw", 3), ("unique_by_raw", 3)):
            fit(d[k], bits, "dolby_vision." + k)
        x = bytearray(7)
        x[0] = (2 << 5) | ((d["dm_version"] & 7) << 2) \
            | (d["backlight_control"] << 1) | int(d["yuv422_12bit"])
        x[1] = ((d["target_min_pq_raw"] & 0x1F) << 3) \
            | (int(d["global_dimming"]) << 2) | (d["backlt_min_luma"] & 3)
        s444 = _DV_444_CODE[d["supports_10b_12b_444"]]
        x[2] = ((d["target_max_pq_raw"] & 0x1F) << 3) \
            | ((d.get("reserved_x2_bit2", 0) & 1) << 2) | (_DV_INTERFACE_CODE[d["interface"]] & 3)
        x[3] = ((d["unique_gx_raw"] & 0x7F) << 1) | ((s444 >> 1) & 1)
        x[4] = ((d["unique_gy_raw"] & 0x7F) << 1) | (s444 & 1)
        x[5] = ((d["unique_rx_raw"] & 0x1F) << 3) | (d["unique_bx_raw"] & 7)
        x[6] = ((d["unique_ry_raw"] & 0x1F) << 3) | (d["unique_by_raw"] & 7)
        return bytes(x)
    if v == 1:
        for k, bits in (("dm_version", 3), ("target_max_luminance_raw", 7),
                        ("target_min_luminance_raw", 7)):
            fit(d[k], bits, "dolby_vision." + k)
        if "primaries" not in d:
            for k, bits in (("unique_rx_raw", 5), ("unique_ry_raw", 5),
                            ("unique_gx_raw", 7), ("unique_gy_raw", 7),
                            ("unique_bx_raw", 3), ("unique_by_raw", 3)):
                fit(d[k], bits, "dolby_vision." + k)
        x = bytearray(10 if "primaries" in d else 7)
        x[0] = (1 << 5) | ((d["dm_version"] & 7) << 2) \
            | (int(d["supports_2160p60"]) << 1) | int(d["yuv422_12bit"])
        x[1] = ((d["target_max_luminance_raw"] & 0x7F) << 1) | int(d["global_dimming"])
        x[2] = ((d["target_min_luminance_raw"] & 0x7F) << 1) | (d["colorimetry"] & 1)
        if "primaries" in d:
            p = d["primaries"]
            x[3] = ((d.get("reserved_x3_hi", 0) & 0x7F) << 1) | (d["low_latency"] & 1)
            x[4], x[5], x[6], x[7], x[8], x[9] = p["rx"], p["ry"], p["gx"], p["gy"], p["bx"], p["by"]
            return bytes(x)
        gx, gy = d["unique_gx_raw"], d["unique_gy_raw"]
        ry = d["unique_ry_raw"]
        x[3] = ((d["unique_bx_raw"] & 7) << 5) | ((d["unique_by_raw"] & 7) << 2) \
            | ((d.get("reserved_x3_bit1", 0) & 1) << 1) | (d["low_latency"] & 1)
        x[4] = ((gx & 0x7F) << 1) | (ry & 0x01)
        x[5] = ((gy & 0x7F) << 1) | ((ry >> 1) & 0x01)
        x[6] = ((d["unique_rx_raw"] & 0x1F) << 3) | ((ry >> 2) & 0x07)
        return bytes(x) + h2b(d.get("trailing", ""))
    if v == 0:
        x = bytearray(17)
        x[0] = d["raw_x0"]
        p = d["primaries"]
        tmin, tmax = d["target_min_pq_raw"], d["target_max_pq_raw"]
        x[1] = ((p["rx"] & 0x0F) << 4) | (p["ry"] & 0x0F)
        x[2] = p["rx"] >> 4
        x[3] = p["ry"] >> 4
        x[4] = ((p["gx"] & 0x0F) << 4) | (p["gy"] & 0x0F)
        x[5] = p["gx"] >> 4
        x[6] = p["gy"] >> 4
        x[7] = ((p["bx"] & 0x0F) << 4) | (p["by"] & 0x0F)
        x[8] = p["bx"] >> 4
        x[9] = p["by"] >> 4
        x[10] = ((p["wx"] & 0x0F) << 4) | (p["wy"] & 0x0F)
        x[11] = p["wx"] >> 4
        x[12] = p["wy"] >> 4
        x[13] = ((tmax & 0x0F) << 4) | (tmin & 0x0F)
        x[14] = tmin >> 4
        x[15] = tmax >> 4
        x[16] = d["dm_version_byte"]
        return bytes(x) + h2b(d.get("trailing", ""))
    raise ValueError("unknown dolby vision version")


# --- HDR10+ VSVDB (ext tag 0x01, OUI 90-84-8B) -------------------------------------------

def decode_hdr10plus(x, annotate=False):
    if len(x) < 1:
        return None
    d = {
        "kind": "hdr10plus",
        "application_version": x[0] & 0x03,
        "full_frame_peak_lum_index": (x[0] >> 2) & 0x03,
        "peak_lum_index": x[0] >> 4,
    }
    if len(x) > 1:
        d["trailing"] = b2h(x[1:])
    return d


def encode_hdr10plus(d):
    b0 = ((d["peak_lum_index"] & 0x0F) << 4) \
        | ((d["full_frame_peak_lum_index"] & 3) << 2) | (d["application_version"] & 3)
    return bytes([b0]) + h2b(d.get("trailing", ""))


# --- Dolby audio VSADB (ext tag 0x11, OUI 00-D0-46) --------------------------------------

def decode_dolby_audio(x, annotate=False):
    if len(x) < 2:
        return None
    d = {
        "kind": "dolby_audio",
        "version_raw": x[0] & 0x07,
        "headphone_playback_only": bool(x[0] & 0x80),
        "height_speaker_zone_present": bool(x[0] & 0x40),
        "surround_speaker_zone_present": bool(x[0] & 0x20),
        "center_speaker_zone_present": bool(x[0] & 0x10),
        "mat_pcm_48khz_only_no_truehd": bool(x[1] & 0x01),
    }
    rsv0 = (x[0] >> 3) & 1
    rsv1 = x[1] >> 1
    if rsv0:
        d["reserved_x0_bit3"] = rsv0
    if rsv1:
        d["reserved_x1"] = rsv1
    if len(x) > 2:
        d["trailing"] = b2h(x[2:])
    return d


def encode_dolby_audio(d):
    x0 = (int(d["headphone_playback_only"]) << 7) | (int(d["height_speaker_zone_present"]) << 6) \
        | (int(d["surround_speaker_zone_present"]) << 5) | (int(d["center_speaker_zone_present"]) << 4) \
        | ((d.get("reserved_x0_bit3", 0) & 1) << 3) | (d["version_raw"] & 7)
    x1 = ((d.get("reserved_x1", 0) & 0x7F) << 1) | int(d["mat_pcm_48khz_only_no_truehd"])
    return bytes([x0, x1]) + h2b(d.get("trailing", ""))


# --- HDMI VSDB (tag 3, OUI 00-0C-03) -----------------------------------------------------
#
# Physical address (bytes 0-1) is always modeled.  Bytes 2-4 (deep color, max TMDS, flags)
# and the variable latency fields are modeled when present.  The optional HDMI-video / 3D
# region (variable-stride, governed by header bits) is kept verbatim as hdmi_video_hex so
# encode is byte-exact without re-deriving its layout.

def _hdmi_latency_ms(n):
    if n == 0:
        return None  # unknown
    if n == 0xFF:
        return "not_supported"
    return 2 * (n - 1)


def decode_hdmi_vsdb(x, annotate=False):
    if len(x) < 2:
        return None
    a, b = x[0] >> 4, x[0] & 0x0F
    c, dd = x[1] >> 4, x[1] & 0x0F
    out = {"kind": "hdmi", "phys_addr": "%d.%d.%d.%d" % (a, b, c, dd)}
    if len(x) <= 2:
        return out

    # byte 2: capability flags (bits 2-1 reserved).
    out["supports_ai"] = bool(x[2] & 0x80)
    out["dc_48bit"] = bool(x[2] & 0x40)
    out["dc_36bit"] = bool(x[2] & 0x20)
    out["dc_30bit"] = bool(x[2] & 0x10)
    out["dc_y444"] = bool(x[2] & 0x08)
    out["dvi_dual"] = bool(x[2] & 0x01)
    rsv2 = (x[2] >> 1) & 0x03
    if rsv2:
        out["reserved_byte2_bits1_2"] = rsv2
    if len(x) <= 3:
        return out

    # byte 3: max TMDS clock in units of 5 MHz (raw byte stored).
    out["max_tmds_clock_byte"] = x[3]
    if len(x) <= 4:
        if annotate:
            out["_derived"] = {"max_tmds_clock_mhz": x[3] * 5}
        return out

    # byte 4: flags controlling optional trailing structures (bit 4 reserved).
    out["latency_present"] = bool(x[4] & 0x80)
    out["i_latency_present"] = bool(x[4] & 0x40)
    out["hdmi_video_present"] = bool(x[4] & 0x20)
    out["content_type_graphics"] = bool(x[4] & 0x01)
    out["content_type_photo"] = bool(x[4] & 0x02)
    out["content_type_cinema"] = bool(x[4] & 0x04)
    out["content_type_game"] = bool(x[4] & 0x08)
    rsv4 = (x[4] >> 4) & 0x01
    if rsv4:
        out["reserved_byte4_bit4"] = rsv4

    b = 5
    if x[4] & 0x80:
        if b + 1 >= len(x):
            return None  # malformed: claims latency but bytes missing -> raw fallback
        out["video_latency"] = x[b]
        out["audio_latency"] = x[b + 1]
        b += 2
        if x[4] & 0x40:
            if b + 1 >= len(x):
                return None
            out["interlaced_video_latency"] = x[b]
            out["interlaced_audio_latency"] = x[b + 1]
            b += 2

    if x[4] & 0x20:
        # HDMI video / 3D region: keep verbatim (variable-stride sub-records).
        out["hdmi_video_hex"] = b2h(x[b:])
    elif b < len(x):
        # Flag clear but trailing bytes present: preserve them verbatim too.
        out["trailing_hex"] = b2h(x[b:])

    if annotate:
        der = {"max_tmds_clock_mhz": x[3] * 5}
        if "video_latency" in out:
            der["video_latency_ms"] = _hdmi_latency_ms(out["video_latency"])
            der["audio_latency_ms"] = _hdmi_latency_ms(out["audio_latency"])
        if "interlaced_video_latency" in out:
            der["interlaced_video_latency_ms"] = _hdmi_latency_ms(out["interlaced_video_latency"])
            der["interlaced_audio_latency_ms"] = _hdmi_latency_ms(out["interlaced_audio_latency"])
        if "hdmi_video_hex" in out:
            der.update(_hdmi_video_derived(h2b(out["hdmi_video_hex"])))
        out["_derived"] = der
    return out


def _hdmi_video_derived(v):
    """Best-effort annotation of the HDMI-video/3D header (display only)."""
    der = {}
    if len(v) < 2:
        return der
    der["3d_present"] = bool(v[0] & 0x80)
    multi = (v[0] & 0x60)
    der["3d_multi_present"] = {0x00: "none", 0x20: "all", 0x40: "mask"}.get(multi, "reserved")
    der["image_size"] = {0x00: "no_info", 0x08: "aspect_ratio",
                         0x10: "1cm", 0x18: "5cm"}.get(v[0] & 0x18, "unknown")
    der["hdmi_vic_count"] = (v[1] & 0xE0) >> 5
    der["hdmi_3d_len"] = v[1] & 0x1F
    n = der["hdmi_vic_count"]
    if 2 + n <= len(v):
        der["hdmi_vics"] = list(v[2:2 + n])
        der["hdmi_vic_res"] = [tables.hdmi_vic(c) for c in der["hdmi_vics"]]
    return der


def encode_hdmi_vsdb(d):
    parts = [int(p) for p in d["phys_addr"].split(".")]
    out = bytearray([(parts[0] << 4) | parts[1], (parts[2] << 4) | parts[3]])
    # Legacy raw form: a single opaque "rest" blob after the phys addr.
    if "rest" in d:
        return bytes(out) + h2b(d["rest"])
    if "supports_ai" not in d:
        return bytes(out)

    b2 = (int(d["supports_ai"]) << 7) | (int(d["dc_48bit"]) << 6) | (int(d["dc_36bit"]) << 5) \
        | (int(d["dc_30bit"]) << 4) | (int(d["dc_y444"]) << 3) \
        | ((d.get("reserved_byte2_bits1_2", 0) & 0x03) << 1) | int(d["dvi_dual"])
    out.append(b2)
    if "max_tmds_clock_byte" not in d:
        return bytes(out)
    out.append(d["max_tmds_clock_byte"] & 0xFF)
    if "latency_present" not in d:
        return bytes(out)

    b4 = (int(d["latency_present"]) << 7) | (int(d["i_latency_present"]) << 6) \
        | (int(d["hdmi_video_present"]) << 5) | ((d.get("reserved_byte4_bit4", 0) & 1) << 4) \
        | (int(d["content_type_game"]) << 3) | (int(d["content_type_cinema"]) << 2) \
        | (int(d["content_type_photo"]) << 1) | int(d["content_type_graphics"])
    out.append(b4)

    if d["latency_present"]:
        if "video_latency" not in d or "audio_latency" not in d:
            raise EdidError("latency_present is set but video_latency/audio_latency are missing")
        out.append(d["video_latency"] & 0xFF)
        out.append(d["audio_latency"] & 0xFF)
        if d["i_latency_present"]:
            if "interlaced_video_latency" not in d or "interlaced_audio_latency" not in d:
                raise EdidError("i_latency_present is set but interlaced latency bytes are missing")
            out.append(d["interlaced_video_latency"] & 0xFF)
            out.append(d["interlaced_audio_latency"] & 0xFF)
    if "hdmi_video_hex" in d:
        out += h2b(d["hdmi_video_hex"])
    elif "trailing_hex" in d:
        out += h2b(d["trailing_hex"])
    return bytes(out)


# --- AMD FreeSync VSDB (tag 3, OUI 00-00-1A) ---------------------------------------------
# Layout reverse-engineered by edid-decode (cta_amd): version, min/max refresh, flags, and an
# optional FreeSync-2 luminance block.  All STORED as raw bytes; luminance cd/m^2 are DERIVED.

def decode_amd(x, annotate=False):
    if len(x) < 5:
        return None
    d = {
        "kind": "amd_freesync",
        "version_major": x[0], "version_minor": x[1],
        "min_refresh_hz": x[2], "max_refresh_hz": x[3],
        "flags_1x": x[4],
    }
    if len(x) >= 10:
        d["flags_2x"] = x[5]
        d["max_luminance_raw"] = x[6]
        d["min_luminance_raw"] = x[7]
        d["luma_byte8"] = x[8]
        d["luma_byte9"] = x[9]
        if len(x) > 10:
            d["trailing"] = b2h(x[10:])
    elif len(x) > 5:
        d["trailing"] = b2h(x[5:])
    if annotate:
        der = {"mccs": bool(x[4] & 0xE6)}
        if len(x) >= 10:
            maxl = 50.0 * (2 ** (x[6] / 32.0))
            der["max_luminance_cdm2"] = round(maxl, 3)
            der["min_luminance_cdm2"] = round(maxl * (x[7] / 255.0) ** 2 / 100.0, 5)
            if x[5] & 4:
                maxl2 = 50.0 * (2 ** (x[8] / 32.0))
                der["max_luminance_no_ld_cdm2"] = round(maxl2, 3)
                der["min_luminance_no_ld_cdm2"] = round(maxl2 * (x[9] / 255.0) ** 2 / 100.0, 5)
        d["_derived"] = der
    return d


def encode_amd(d):
    out = bytearray([fit(d["version_major"], 8, "amd.version_major"),
                     fit(d["version_minor"], 8, "amd.version_minor"),
                     fit(d["min_refresh_hz"], 8, "amd.min_refresh_hz"),
                     fit(d["max_refresh_hz"], 8, "amd.max_refresh_hz"),
                     fit(d["flags_1x"], 8, "amd.flags_1x")])
    if "flags_2x" in d:
        out += bytes([fit(d["flags_2x"], 8, "amd.flags_2x"),
                      fit(d["max_luminance_raw"], 8, "amd.max_luminance_raw"),
                      fit(d["min_luminance_raw"], 8, "amd.min_luminance_raw"),
                      fit(d["luma_byte8"], 8, "amd.luma_byte8"),
                      fit(d["luma_byte9"], 8, "amd.luma_byte9")])
    return bytes(out) + h2b(d.get("trailing", ""))


# --- HDMI Forum VSDB (tag 3, OUI C4-5D-D8) / SCDB (ext 0x79) -- shared cta_hf_scdb -------
#
# Both share the same payload layout (after the OUI for VSDB; after 2 reserved bytes for
# SCDB).  Variable length; the parser returns early at several length thresholds, so absent
# bytes mean "not present".  Bytes 0-9 are fully modeled; byte 9 bits 7-6 are reserved.

_MAX_FRL_RATES = (
    "Not Supported",
    "3 Gbps per lane on 3 lanes",
    "3 and 6 Gbps per lane on 3 lanes",
    "3 and 6 Gbps per lane on 3 lanes, 6 Gbps on 4 lanes",
    "3 and 6 Gbps per lane on 3 lanes, 6 and 8 Gbps on 4 lanes",
    "3 and 6 Gbps per lane on 3 lanes, 6, 8 and 10 Gbps on 4 lanes",
    "3 and 6 Gbps per lane on 3 lanes, 6, 8, 10 and 12 Gbps on 4 lanes",
)


def decode_hdmi_forum(x, annotate=False):
    if len(x) < 4:
        return None
    out = {
        "kind": "hdmi_forum",
        "version": x[0],
        "max_tmds_char_rate_byte": x[1],
        "scdc_present": bool(x[2] & 0x80),
        "scdc_rr_capable": bool(x[2] & 0x40),
        "supports_cable_status": bool(x[2] & 0x20),
        "ccbpci": bool(x[2] & 0x10),
        "scrambling_340": bool(x[2] & 0x08),
        "independent_view_3d": bool(x[2] & 0x04),
        "dual_view_3d": bool(x[2] & 0x02),
        "osd_disparity_3d": bool(x[2] & 0x01),
        "max_frl_rate": (x[3] >> 4) & 0x0F,
        "supports_uhd_vic": bool(x[3] & 0x08),
        "dc_16bit_420": bool(x[3] & 0x04),
        "dc_12bit_420": bool(x[3] & 0x02),
        "dc_10bit_420": bool(x[3] & 0x01),
    }
    if len(x) > 4:
        out["fapa_end_extended"] = bool(x[4] & 0x80)
        out["qms"] = bool(x[4] & 0x40)
        out["mdelta"] = bool(x[4] & 0x20)
        out["cinema_vrr"] = bool(x[4] & 0x10)
        out["negative_mvrr"] = bool(x[4] & 0x08)
        out["fast_vactive"] = bool(x[4] & 0x04)
        out["allm"] = bool(x[4] & 0x02)
        out["fapa_in_blanking"] = bool(x[4] & 0x01)
    if len(x) > 5:
        # byte 5 bits 5-0 = VRRmin; bits 7-6 = high bits of VRRmax (byte 6 low 8).
        if len(x) <= 6:
            return None  # byte5 present requires byte6 -> malformed -> raw fallback
        out["vrr_min"] = x[5] & 0x3F
        out["vrr_max"] = ((x[5] & 0xC0) << 2) | x[6]
    if len(x) > 7:
        out["dsc_1_2a"] = bool(x[7] & 0x80)
        out["dsc_cvt_420"] = bool(x[7] & 0x40)
        out["dsc_qms_tfrmax"] = bool(x[7] & 0x20)
        out["dsc_qms_tfrmin"] = bool(x[7] & 0x10)
        out["dsc_cvt_any_bpp"] = bool(x[7] & 0x08)
        out["dsc_16bpc"] = bool(x[7] & 0x04)
        out["dsc_12bpc"] = bool(x[7] & 0x02)
        out["dsc_10bpc"] = bool(x[7] & 0x01)
        if len(x) <= 8:
            return None  # byte7 present requires byte8/9 -> malformed -> raw fallback
        out["dsc_max_slices"] = x[8] & 0x0F
        out["dsc_max_frl_rate"] = (x[8] >> 4) & 0x0F
        if len(x) <= 9:
            return None
        out["dsc_total_chunk_kbytes"] = x[9] & 0x3F
        rsv9 = (x[9] >> 6) & 0x03
        if rsv9:
            out["reserved_byte9_bits6_7"] = rsv9
    if len(x) > 10:
        out["hf_trailing_hex"] = b2h(x[10:])
    if annotate:
        der = {}
        if x[1]:
            der["max_tmds_char_rate_mhz"] = x[1] * 5
        if out["max_frl_rate"] < len(_MAX_FRL_RATES):
            der["max_frl_rate_desc"] = _MAX_FRL_RATES[out["max_frl_rate"]]
        if "dsc_total_chunk_kbytes" in out and (x[9] & 0x3F):
            der["dsc_max_bytes_per_line"] = 1024 * (1 + (x[9] & 0x3F))
        out["_derived"] = der
    return out


def encode_hdmi_forum(d):
    out = bytearray(4)
    out[0] = d["version"] & 0xFF
    out[1] = d["max_tmds_char_rate_byte"] & 0xFF
    out[2] = (int(d["scdc_present"]) << 7) | (int(d["scdc_rr_capable"]) << 6) \
        | (int(d["supports_cable_status"]) << 5) | (int(d["ccbpci"]) << 4) \
        | (int(d["scrambling_340"]) << 3) | (int(d["independent_view_3d"]) << 2) \
        | (int(d["dual_view_3d"]) << 1) | int(d["osd_disparity_3d"])
    out[3] = ((d["max_frl_rate"] & 0x0F) << 4) | (int(d["supports_uhd_vic"]) << 3) \
        | (int(d["dc_16bit_420"]) << 2) | (int(d["dc_12bit_420"]) << 1) | int(d["dc_10bit_420"])
    if "fapa_end_extended" not in d:
        return bytes(out)
    out.append((int(d["fapa_end_extended"]) << 7) | (int(d["qms"]) << 6)
               | (int(d["mdelta"]) << 5) | (int(d["cinema_vrr"]) << 4)
               | (int(d["negative_mvrr"]) << 3) | (int(d["fast_vactive"]) << 2)
               | (int(d["allm"]) << 1) | int(d["fapa_in_blanking"]))
    if "vrr_min" not in d:
        return bytes(out)
    vmax = d["vrr_max"]
    out.append((d["vrr_min"] & 0x3F) | (((vmax >> 8) & 0x03) << 6))
    out.append(vmax & 0xFF)
    if "dsc_1_2a" not in d:
        return bytes(out)
    out.append((int(d["dsc_1_2a"]) << 7) | (int(d["dsc_cvt_420"]) << 6)
               | (int(d["dsc_qms_tfrmax"]) << 5) | (int(d["dsc_qms_tfrmin"]) << 4)
               | (int(d["dsc_cvt_any_bpp"]) << 3) | (int(d["dsc_16bpc"]) << 2)
               | (int(d["dsc_12bpc"]) << 1) | int(d["dsc_10bpc"]))
    out.append(((d["dsc_max_frl_rate"] & 0x0F) << 4) | (d["dsc_max_slices"] & 0x0F))
    out.append((d["dsc_total_chunk_kbytes"] & 0x3F)
               | ((d.get("reserved_byte9_bits6_7", 0) & 0x03) << 6))
    if "hf_trailing_hex" in d:
        out += h2b(d["hf_trailing_hex"])
    return bytes(out)
