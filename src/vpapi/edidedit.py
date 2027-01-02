# SPDX-License-Identifier: GPL-2.0-or-later
"""edidedit.py - the web UI's EDID editor: EDID <-> editable JSON, and the
high-level changes the editor offers: the edidjson library (vendored here),
HDR10 (PQ), HLG, BT.2020, HDR10+, Dolby Vision and 3D toggles, and a Dolby
Vision v2 metadata panel (getting HDR from the source is what a video
processor's input EDID is for).

Every change works on the editor's JSON, then encodes the whole EDID and
decodes it again, so the JSON returned is exactly what the bytes say.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import edidjson  # noqa: E402  (vendored: edidjson/VENDORED.txt)

import avrdelay  # noqa: E402
import edid as edidlib  # noqa: E402


class EditError(ValueError):
    pass


def to_json(raw):
    """EDID bytes -> pretty, annotated JSON text (`_derived` values are
    read-only: encode() ignores them)."""
    try:
        return json.dumps(edidjson.decode(bytes(raw), annotate=True), indent=2)
    except Exception as e:
        raise EditError(f'not an EDID edidjson can read ({e})')


def parse(text):
    try:
        obj = json.loads(text)
    except (TypeError, json.JSONDecodeError) as e:
        raise EditError(f'invalid JSON: {e}')
    if not isinstance(obj, dict):
        raise EditError('invalid JSON: not an EDID object')
    return obj


def check_cta(obj):
    """What the vendored encoder writes without a word, refused here: a data
    block longer than its 5-bit length can say (it went out with the length
    wrapped, and what followed read as other blocks), and data blocks and
    detailed timings that reach byte 127 (the checksum was written over
    their last byte)."""
    for n, ext in enumerate(obj.get('extensions') or [], 1):
        if not isinstance(ext, dict) or ext.get('type') != 'cta-861':
            continue
        used = 4
        for db in ext.get('data_blocks') or []:
            size = len(edidjson.cta._encode_block(db))
            if size > 32:
                raise EditError(f"block {n}: a data block ({db.get('name') or db.get('block')}) of {size - 1} bytes; "
                                'one holds at most 31')
            used += size
        used += 18 * len(ext.get('dtds') or [])
        if used > 127:
            raise EditError(f'block {n}: its data blocks and detailed timings take {used - 127} '
                            f"byte{'s' if used > 128 else ''} more than the block has")


def encode(obj):
    """The EDID object -> bytes the input can take (1-4 blocks, checksums)."""
    try:
        check_cta(obj)
        raw = edidjson.encode(obj)
    except EditError:
        raise
    except Exception as e:
        raise EditError(f'encode error: {e}')
    try:
        return edidlib.validate(raw)
    except edidlib.EdidError as e:
        raise EditError(str(e))


def normalize(obj):
    raw = encode(obj)
    return raw, edidjson.decode(raw, annotate=True)


# ---- finding blocks -------------------------------------------------------------

def cta_ext(obj):
    for ext in obj.get('extensions', []):
        if 'data_blocks' in ext:
            return ext
    return None


def cta_exts(obj):
    return [ext for ext in obj.get('extensions', []) if 'data_blocks' in ext]


def find(obj, **match):
    """The first data block that matches, in any CTA extension."""
    for ext in cta_exts(obj):
        for db in ext['data_blocks']:
            if all(db.get(k) == v for k, v in match.items()):
                return db
    return None


def first_ext(obj):
    """The CTA extension that is the EDID's second block, as a list (empty:
    that block is none, or of another kind)."""
    return [ext for ext in obj.get('extensions', [])[:1] if 'data_blocks' in ext]


def add_block(obj, block, exts=None):
    """Add a data block to the first CTA extension it fits in (of `exts`, when
    given); answers the normalized object (as normalize)."""
    last = None
    for ext in cta_exts(obj) if exts is None else exts:
        ext['data_blocks'].append(block)
        pad = ext.get('padding')
        ext['padding'] = ''
        try:
            return normalize(obj)
        except EditError as e:
            last = e
            ext['data_blocks'].remove(block)
            ext['padding'] = pad
    raise last or EditError('this EDID has no CTA-861 extension to carry these')


def dv_block(obj):
    return find(obj, kind='dolby_vision')


# ---- features: HDR10, HLG, BT.2020, HDR10+, Dolby Vision, 3D -----------------------

EOTF_PQ, EOTF_HLG, EOTF_SDR = 0x04, 0x08, 0x01

DEFAULT_HDR_STATIC = {'block': 'hdr_static_metadata', 'extended_tag': 6,
                      'name': 'hdr_static_metadata', 'eotf': EOTF_SDR, 'sm': 1}
DEFAULT_COLORIMETRY = {'block': 'colorimetry', 'extended_tag': 5, 'name': 'colorimetry',
                       'xvYCC601': False, 'xvYCC709': False, 'sYCC601': False, 'opYCC601': False,
                       'opRGB': False, 'BT2020cYCC': False, 'BT2020YCC': False, 'BT2020RGB': False,
                       'md0': False, 'default': False, 'srgb': False, 'ictcp': False,
                       'st2113rgb': False}
# Defaults (HDR10+ App Version 1; Dolby Vision v2, BT.2020
# primaries, low-latency 12-bit YCbCr 4:2:2, DM v3.x, ~1000 cd/m2).
# Neither Dolby Vision block offers STANDARD Dolby Vision as 12-bit YCbCr
# 4:2:2 (yuv422_12bit): every source has the 8-bit RGB form, and the flag
# says nothing about low latency, which is 4:2:2 by its interface field.
DEFAULT_HDR10PLUS = {'block': 'vendor_video', 'extended_tag': 1, 'oui': '90-84-8B',
                     'vendor': 'HDR10+', 'kind': 'hdr10plus', 'application_version': 1,
                     'full_frame_peak_lum_index': 0, 'peak_lum_index': 0}
DEFAULT_DV = {'block': 'vendor_video', 'extended_tag': 1, 'oui': '00-D0-46',
              'vendor': 'Dolby', 'kind': 'dolby_vision', 'version': 2,
              'dm_version': 1, 'yuv422_12bit': False, 'backlight_control': False,
              'global_dimming': False, 'backlt_min_luma': 0, 'target_min_pq_raw': 0,
              'interface': 'low_latency', 'supports_10b_12b_444': '12bit',
              'target_max_pq_raw': 15,
              'unique_gx_raw': 43, 'unique_gy_raw': 76, 'unique_rx_raw': 21,
              'unique_ry_raw': 10, 'unique_bx_raw': 1, 'unique_by_raw': 3}
# Standard (TV-led) Dolby Vision only: a version 2 block always offers low
# latency, so this is a version 1 block with its low latency bit clear (same
# primaries, DM v3.x, 2160p60, 1000 cd/m2: a player sending standard Dolby
# Vision maps nothing, so the figure steers nothing). It does not offer the
# 12-bit YCbCr 4:2:2 form of standard Dolby Vision, only the 8-bit RGB one:
# a player that picks 4:2:2 when it may (a Kaleidescape Strato, reported
# 2027-01-01) sends a picture the box stores without its low bits, banded when
# it is sent on; its owner had cleared the same bit with an HDFury.
DEFAULT_DV_STANDARD = {'block': 'vendor_video', 'extended_tag': 1, 'oui': '00-D0-46',
                       'vendor': 'Dolby', 'kind': 'dolby_vision', 'version': 1,
                       'dm_version': 1, 'yuv422_12bit': False, 'supports_2160p60': True,
                       'global_dimming': False, 'target_max_luminance_raw': 18,
                       'colorimetry': 1, 'target_min_luminance_raw': 0, 'low_latency': 0,
                       'unique_gx_raw': 43, 'unique_gy_raw': 76, 'unique_rx_raw': 21,
                       'unique_ry_raw': 10, 'unique_bx_raw': 1, 'unique_by_raw': 3}
FEATURES = ('hdr10', 'hlg', 'bt2020', 'hdr10plus', 'dolbyvision', 'threed')


def hdmi_block(obj):
    return find(obj, kind='hdmi')


def three_d(obj):
    h = hdmi_block(obj)
    if not h or 'hdmi_video_hex' not in h:
        return False
    raw = bytes.fromhex(h['hdmi_video_hex'])
    return len(raw) >= 1 and bool(raw[0] & 0x80)


def hdmi_through_tmds(h):
    """An HDMI VSDB that ends at its physical address or at the deep colour
    byte given the bytes up to Max_TMDS_Clock (nothing set in them: what
    their absence says), or the encoder leaves out every field after them."""
    for k in ('supports_ai', 'dc_48bit', 'dc_36bit', 'dc_30bit', 'dc_y444', 'dvi_dual'):
        h.setdefault(k, False)
    h.setdefault('max_tmds_clock_byte', 0)


def set_3d(h, want):
    """Set/clear 3D in the HDMI VSDB's HDMI-Video region ):
    enable = set 3D_present (a minimal region if none); disable = clear
    3D_present and 3D_Multi, zero the 3D length, keep the HDMI VIC list."""
    hexs = h.get('hdmi_video_hex')
    if want:
        if hexs:
            raw = bytearray.fromhex(hexs)
            raw[0] |= 0x80
            h['hdmi_video_hex'] = raw.hex()
        else:
            # A VSDB that ends at Max_TMDS_Clock has no flags byte: write it
            # whole, or the encoder leaves the HDMI-Video region out (a toggle
            # would silently do nothing on such a block). The same for one
            # that ends before Max_TMDS_Clock.
            hdmi_through_tmds(h)
            for k in ('latency_present', 'i_latency_present', 'content_type_graphics',
                      'content_type_photo', 'content_type_cinema', 'content_type_game'):
                h.setdefault(k, False)
            h['hdmi_video_present'] = True
            h['hdmi_video_hex'] = '8000'
    elif hexs:
        raw = bytearray.fromhex(hexs)
        if len(raw) >= 2:
            vic_len = raw[1] >> 5
            raw[0] &= 0x1F
            raw[1] &= 0xE0
            h['hdmi_video_hex'] = (bytes(raw[:2]) + bytes(raw[2:2 + vic_len])).hex()
        else:
            raw[0] &= 0x7F
            h['hdmi_video_hex'] = raw.hex()


def features(obj):
    hs = find(obj, block='hdr_static_metadata')
    eotf = (hs or {}).get('eotf', 0) or 0
    col = find(obj, block='colorimetry') or {}
    return {'cta': cta_ext(obj) is not None,
            'hdmi': hdmi_block(obj) is not None,
            'hdr10': bool(eotf & EOTF_PQ), 'hlg': bool(eotf & EOTF_HLG),
            'bt2020': bool(col.get('BT2020YCC') or col.get('BT2020RGB')),
            'hdr10plus': find(obj, kind='hdr10plus') is not None,
            'dolbyvision': dv_block(obj) is not None,
            'threed': three_d(obj)}


def set_features(obj, want):
    """want: {feature: bool} for the features to change. Answers the
    normalized object."""
    if cta_ext(obj) is None:
        raise EditError('this EDID has no CTA-861 extension to carry these')
    added = []                       # new blocks: each goes in the first extension it fits in

    def changed():
        for e in cta_exts(obj):
            e['padding'] = ''        # the block set changed: let encode re-pad

    def drop(block=None, kind=None):
        for e in cta_exts(obj):
            e['data_blocks'] = [db for db in e['data_blocks']
                                if db is not block and (kind is None or db.get('kind') != kind)]

    for key, bit in (('hdr10', EOTF_PQ), ('hlg', EOTF_HLG)):
        if key not in want:
            continue
        hs = find(obj, block='hdr_static_metadata')
        if want[key]:
            if hs is None:
                hs = next((b for b in added if b.get('block') == 'hdr_static_metadata'), None)
            if hs is None:
                hs = dict(DEFAULT_HDR_STATIC)
                added.append(hs)
            hs['eotf'] = (hs.get('eotf', 0) or 0) | bit | EOTF_SDR
            changed()
        elif hs is not None:
            hs['eotf'] = (hs.get('eotf', 0) or 0) & ~bit
            if hs['eotf'] & ~EOTF_SDR == 0:      # nothing but SDR left: no HDR block
                drop(block=hs)
            changed()
    if 'bt2020' in want:
        col = find(obj, block='colorimetry')
        if want['bt2020']:
            if col is None:
                col = dict(DEFAULT_COLORIMETRY)
                added.append(col)
            col['BT2020YCC'] = col['BT2020RGB'] = True
            changed()
        elif col is not None:
            col['BT2020YCC'] = col['BT2020RGB'] = col['BT2020cYCC'] = False
            changed()
    for key, kind, default in (('hdr10plus', 'hdr10plus', DEFAULT_HDR10PLUS),
                               ('dolbyvision', 'dolby_vision', DEFAULT_DV)):
        if key not in want:
            continue
        present = find(obj, kind=kind) is not None
        if want[key] and not present:
            added.append(dict(default))
            changed()
        elif not want[key] and present:
            drop(kind=kind)
            changed()
    if 'threed' in want:
        h = hdmi_block(obj)
        if h is None:
            if want['threed']:
                raise EditError('no HDMI VSDB to carry 3D')
        else:
            before = h.get('hdmi_video_hex')
            set_3d(h, want['threed'])
            if h.get('hdmi_video_hex') != before:
                changed()
    out = normalize(obj)
    for block in added:
        out = add_block(obj, block)
    return out


# ---- Dolby Vision v2 metadata, in people's units ----------------------------------

def nits2pq(nits):
    if nits <= 0:
        return 0.0
    m1, m2 = 2610.0 / 16384, 128 * (2523.0 / 4096)
    c1, c2, c3 = 3424.0 / 4096, 32 * (2413.0 / 4096), 32 * (2392.0 / 4096)
    ln = (nits / 10000.0) ** m1
    return ((c1 + c2 * ln) / (1.0 + c3 * ln)) ** m2


def clamp(v, lo, hi):
    return max(lo, min(hi, int(round(v))))


PRIMARIES = (('Rx', 'unique_rx_raw', 0.625, 31), ('Ry', 'unique_ry_raw', 0.25, 31),
             ('Gx', 'unique_gx_raw', 0.0, 127), ('Gy', 'unique_gy_raw', 0.5, 127),
             ('Bx', 'unique_bx_raw', 0.125, 7), ('By', 'unique_by_raw', 0.03125, 7))


def dv_form(obj):
    blk = dv_block(obj)
    if blk is None or blk.get('version') != 2:
        return None
    der = blk.get('_derived', {})
    form = {'max_cdm2': der.get('target_max_cdm2'), 'max_pq': der.get('target_max_pq'),
            'min_pq': der.get('target_min_pq'), 'backlt_cdm2': der.get('backlt_min_luma_cdm2'),
            'dm_version': blk.get('dm_version'), 'dm_version_str': der.get('dm_version_str'),
            'interface': blk.get('interface'), 's444': blk.get('supports_10b_12b_444'),
            'yuv422': blk.get('yuv422_12bit'), 'backlight_control': blk.get('backlight_control'),
            'global_dimming': blk.get('global_dimming')}
    form.update({k: der.get(k) for k, *_ in PRIMARIES})
    return form


def set_dv(obj, f):
    """f: any of max_cdm2, min_pq, backlt_cdm2, dm_version, interface, s444,
    yuv422, backlight_control, global_dimming, Rx..By (people's units)."""
    blk = dv_block(obj)
    if blk is None:
        raise EditError('no Dolby Vision block in this EDID')
    if blk.get('version') != 2:
        raise EditError(f"the Dolby Vision editor takes version 2 blocks only (this is v{blk.get('version')})")
    try:
        if f.get('max_cdm2') is not None:
            code = clamp(nits2pq(float(f['max_cdm2'])) * 4095, 0, 4095)
            blk['target_max_pq_raw'] = clamp((code - 2055) / 65.0, 0, 31)
        if f.get('min_pq') is not None:
            blk['target_min_pq_raw'] = clamp(float(f['min_pq']) / 20.0, 0, 31)
        if f.get('backlt_cdm2') is not None:
            blk['backlt_min_luma'] = clamp((float(f['backlt_cdm2']) - 25) / 25.0, 0, 3)
        if f.get('dm_version') is not None:
            blk['dm_version'] = clamp(float(f['dm_version']), 0, 7)
        if f.get('interface') is not None:
            blk['interface'] = f['interface']
        if f.get('s444') is not None:
            blk['supports_10b_12b_444'] = f['s444']
        for k, key in (('yuv422', 'yuv422_12bit'), ('backlight_control', 'backlight_control'),
                       ('global_dimming', 'global_dimming')):
            if f.get(k) is not None:
                blk[key] = bool(f[k])
        for k, key, base, hi in PRIMARIES:
            if f.get(k) is not None:
                blk[key] = clamp((float(f[k]) - base) * 256, 0, hi)
    except (TypeError, ValueError) as e:
        raise EditError(f'not a number: {e}')
    return normalize(obj)


# ---- one call for the web UI ---------------------------------------------------------

def handle(req):
    """POST /api/edid/edit: {json, op, ...} -> {json, features, dv, bytes, summary}.
    op: 'validate' (normalize), 'features' (with `set`: {feature: bool}),
    'dv' (with `set`: dv form values)."""
    if not isinstance(req, dict):
        raise EditError('a JSON object is needed')
    if not isinstance(req.get('set') or {}, dict):
        raise EditError('set: an object is needed')
    obj = parse(req.get('json'))
    op = req.get('op', 'validate')
    if op == 'validate':
        raw, new = normalize(obj)
    elif op == 'features':
        want = {k: bool(v) for k, v in (req.get('set') or {}).items() if k in FEATURES}
        raw, new = set_features(obj, want)
    elif op == 'dv':
        raw, new = set_dv(obj, req.get('set') or {})
    else:
        raise EditError(f'unknown op {op!r}')
    return {'json': json.dumps(new, indent=2), 'features': features(new), 'dv': dv_form(new),
            'bytes': len(raw), 'summary': edidlib.summary(raw)}


# ---- the Input EDID's Dolby Vision block --------------------------------------------------

LLDV_TARGETS = (203, 320, 499, 774, 1037, 1604, 2147, 2875, 3857, 6013, 9434)


def _pq2nits(e):
    m1, m2 = 2610 / 16384, 2523 / 4096 * 128
    c1, c2, c3 = 3424 / 4096, 2413 / 4096 * 32, 2392 / 4096 * 32
    p = e ** (1 / m2)
    return 10000 * (max(p - c1, 0) / (c2 - c3 * p)) ** (1 / m1)


# Every target a version 2 block can store: 12-bit PQ 2055 + 65 x (0..31), in nits (93 to 9434).
LLDV_ALL = tuple(int(_pq2nits((2055 + 65 * r) / 4095)) for r in range(32))
# Shared tone mapping: the levels offered (nits) and the stored value nearest each
LLDV_SHARED = {n: min(LLDV_ALL, key=lambda t: abs(t - n)) for n in (300, 500, 700, 1000, 1500)}
LLDV_SHARED_DEFAULT = 1000


def lldv_at_or_below(nits):
    """The highest storable target not above `nits` (the lowest one if none is)."""
    fit = [t for t in LLDV_ALL if t <= nits]
    return fit[-1] if fit else LLDV_ALL[0]


def dv_takes_standard(raw):
    """Does this EDID offer standard (TV-led) Dolby Vision? A version 2 block
    says so in its interface field (it always offers low latency); the two
    older versions always offer it. False with no Dolby Vision block, or an
    EDID that cannot be read."""
    try:
        blk = dv_block(parse(to_json(raw)))
    except Exception:
        return False
    if blk is None:
        return False
    if blk.get('version') == 2:
        return str(blk.get('interface') or '').startswith('standard')
    return True


DV_INTERFACES = ('standard+low_latency', 'low_latency', 'standard')


def add_dv(raw, nits, interface='standard+low_latency'):
    """`raw` with our Dolby Vision block: any Dolby Vision block the EDID
    already has is replaced by a v2 block with the defaults of DEFAULT_DV,
    the low-latency target `nits` and `interface`: standard + low latency
    (the source may send standard, TV-led Dolby Vision, which the box
    decodes and tone maps itself, or LLDV mapped to `nits`), low latency
    only, or standard only (the version 1 block of DEFAULT_DV_STANDARD, which
    offers no low latency; `nits` is not used). Answers the new bytes."""
    if interface not in DV_INTERFACES:
        raise EditError(f'unknown Dolby Vision interface {interface!r}')
    obj = parse(to_json(raw))
    ext = cta_ext(obj)
    if ext is None:
        raise EditError('the EDID has no CTA-861 extension to carry Dolby Vision')
    for e in obj.get('extensions', []):          # every Dolby Vision block goes
        if 'data_blocks' in e:
            e['data_blocks'] = [db for db in e['data_blocks'] if db.get('kind') != 'dolby_vision']
            e['padding'] = ''
    try:
        if interface == 'standard':
            fit_block(obj, dict(DEFAULT_DV_STANDARD))
            new, _ = normalize(obj)
        else:
            fit_block(obj, dict(DEFAULT_DV))
            new, _ = set_dv(obj, {'max_cdm2': nits, 'interface': interface})
    except EditError as e:
        raise EditError(f'Dolby Vision does not fit in this EDID ({e})')
    return new


def add_hdr10(raw):
    """`raw` offering HDR10: PQ in the HDR static metadata block and BT.2020
    in the colorimetry block, each block added when missing (in the first two
    blocks, as fit_block). A source then sends its HDR10 picture for the box
    to tone map, even when the display behind the box takes no HDR. As it is
    when it offers HDR10 already. Answers the bytes."""
    obj = parse(to_json(raw))
    if features(obj).get('hdr10'):
        return raw
    if cta_ext(obj) is None:
        raise EditError('the EDID has no CTA-861 extension to carry HDR10')
    hs = find(obj, block='hdr_static_metadata')
    if hs is not None:
        hs['eotf'] = (hs.get('eotf', 0) or 0) | EOTF_PQ | EOTF_SDR
    col = find(obj, block='colorimetry')
    if col is not None:
        col['BT2020YCC'] = col['BT2020RGB'] = True
    try:
        new, obj = normalize(obj)
        if hs is None:
            new, obj = fit_block(obj, dict(DEFAULT_HDR_STATIC, eotf=EOTF_SDR | EOTF_PQ))
        if col is None:
            new, obj = fit_block(obj, dict(DEFAULT_COLORIMETRY, BT2020YCC=True, BT2020RGB=True))
    except EditError as e:
        raise EditError(f'HDR10 does not fit in this EDID ({e})')
    return new


def add_hdr10plus(raw):
    """`raw` with an HDR10+ block (DEFAULT_HDR10PLUS), so a source may send
    HDR10+: HDR10 with each scene's own figures, which the box reads. As it
    is when it has one already, or does not offer HDR10 (HDR10+ is HDR10
    with more). Answers the bytes."""
    obj = parse(to_json(raw))
    if find(obj, kind='hdr10plus') is not None or not features(obj).get('hdr10'):
        return raw
    if cta_ext(obj) is None:
        raise EditError('the EDID has no CTA-861 extension to carry HDR10+')
    try:
        new, _ = fit_block(obj, dict(DEFAULT_HDR10PLUS))
    except EditError as e:
        raise EditError(f'HDR10+ does not fit in this EDID ({e})')
    return new


def block_from(raw, other, **match):
    """`raw` with the data block of a format (`match`, as find: kind
    dolby_vision or hdr10plus, block hdr_static_metadata) that the EDID
    `other` has, in place of any of its own; none when `other` has none.
    Answers the bytes and whether there is one."""
    theirs = find(parse(to_json(other)), **match)
    obj = parse(to_json(raw))
    if find(obj, **match) == theirs:
        return raw, theirs is not None
    if cta_ext(obj) is None:
        raise EditError('the EDID has no CTA-861 extension')
    for e in cta_exts(obj):
        kept = [db for db in e['data_blocks'] if not all(db.get(k) == v for k, v in match.items())]
        if len(kept) != len(e['data_blocks']):
            e['data_blocks'], e['padding'] = kept, ''
    new, obj = normalize(obj)
    if theirs is not None:
        new, obj = fit_block(obj, dict(theirs))
    return new, theirs is not None


# 2160p at 24, 25, 30, 50 and 60 Hz (CTA-861 VICs 93-97), and what a source
# must read to send them: 300 MHz in the HDMI VSDB, 600 MHz and SCDC in the
# HDMI Forum VSDB (the input takes 4K60 4:2:2 12-bit, 594 MHz).
VIC_2160P = (93, 94, 95, 96, 97)
DEFAULT_HF_VSDB = {'block': 'vendor', 'oui': 'C4-5D-D8', 'vendor': 'HDMI Forum', 'kind': 'hdmi_forum',
                   'version': 1, 'max_tmds_char_rate_byte': 120, 'scdc_present': True,
                   'scdc_rr_capable': False, 'supports_cable_status': False, 'ccbpci': False,
                   'scrambling_340': False, 'independent_view_3d': False, 'dual_view_3d': False,
                   'osd_disparity_3d': False, 'max_frl_rate': 0, 'supports_uhd_vic': False,
                   'dc_16bit_420': False, 'dc_12bit_420': False, 'dc_10bit_420': False}


def _3d_all_to_mask(h, n):
    """An HDMI VSDB whose 3D structures apply to all of the first 16 SVDs
    (3D_Multi_present 01) made to name only the first `n` with a mask, so
    SVDs added after them are not offered in 3D. False if it cannot be."""
    v = bytearray(bytes.fromhex(h['hdmi_video_hex']))
    if len(v) < 2 or not v[0] & 0x80 or v[0] & 0x60 != 0x20:
        return True
    if (v[1] & 0x1F) + 2 > 0x1F:
        return False
    at = 2 + (v[1] >> 5) + 2
    mask = (1 << min(n, 16)) - 1
    v[at:at] = bytes((mask >> 8, mask & 0xFF))
    v[0] = (v[0] & ~0x60 & 0xFF) | 0x40
    v[1] += 2
    h['hdmi_video_hex'] = v.hex()
    return True


def add_4k(raw):
    """`raw` offering 2160p at 24 to 60 Hz, for a followed display that has
    no 4K mode (a 1080p TV): the source sends its 4K picture, and the box
    scales it to the display. The modes are added after the display's own
    (its preferred mode and 3D modes stay as they are), with the TMDS limits
    the input takes. As it is when it offers a 2160p mode already. Answers
    the bytes."""
    obj = parse(to_json(raw))
    vb = find(obj, block='video')
    if vb is None:
        raise EditError('the EDID has no video block to carry 4K')
    have = {s.get('vic') for s in vb.get('svds', [])}
    if any(m['mode'].startswith(('3840x2160', '4096x2160')) for m in edidlib.summary(raw)['modes']):
        return raw                              # anywhere: a video block, a 4:2:0 block, a timing
    h = hdmi_block(obj)
    if h is None:
        raise EditError('the EDID has no HDMI block (a DVI display)')

    def apply(o):
        v = find(o, block='video')
        hb = hdmi_block(o)
        if hb.get('hdmi_video_hex') and not _3d_all_to_mask(hb, len(v['svds'])):
            raise EditError('its 3D modes cannot be kept apart from 4K')
        v['svds'].extend({'vic': vic, 'native': False} for vic in VIC_2160P if vic not in have)
        for e in cta_exts(o):
            e['padding'] = ''                   # the blocks grow: into the room the extension has
        hdmi_through_tmds(hb)
        hb['max_tmds_clock_byte'] = max(hb.get('max_tmds_clock_byte') or 0, 60)
        hf = find(o, kind='hdmi_forum')
        if hf is not None:
            hf['max_tmds_char_rate_byte'] = max(hf.get('max_tmds_char_rate_byte') or 0, 120)
            hf['scdc_present'] = True
        return hf is None

    snapshot = json.loads(json.dumps(obj))
    for make_room in (None, _drop_dtd_named_by_svd, _drop_dtd_named_by_svd,
                      _trim_hdr_static_zeros, _drop_interlaced_latency_as_progressive,
                      _drop_latency_that_cancels, _drop_sads_not_carried, _drop_trailing_pixel_repeat):
        if make_room and not make_room(obj):
            continue
        trial = json.loads(json.dumps(obj))
        try:
            need_hf = apply(trial)
            new, trial = normalize(trial)
            if need_hf:                         # in the second block, as fit_block
                new, trial = add_block(trial, dict(DEFAULT_HF_VSDB), first_ext(trial))
            return new
        except EditError as e:
            if 'cannot be kept apart' in str(e):
                raise
    obj.clear()
    obj.update(snapshot)
    raise EditError('4K does not fit in this EDID')


# Audio formats the box's audio path cannot carry (vpaudio: PCM and IEC 61937
# bitstreams): One Bit Audio (DSD) and DST.
SAD_NOT_CARRIED = (9, 13)
# CTA-861 VICs with pixel repetition (720 and 1440 wide pictures sent 1440 or
# 2880 wide): SD modes no film player uses.
VIC_PIXEL_REPEAT = frozenset((6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 21, 22, 23, 24, 25, 26, 27, 28,
                              29, 30, 35, 36, 37, 38, 44, 45, 50, 51, 54, 55, 58, 59))


def _svd_refs(obj):
    """The highest SVD index (0-based) other blocks refer to: the HDMI VSDB's
    3D fields (its masks cover the first 16; 2D_VIC_order names indices) and
    the YCbCr 4:2:0 capability map. -1: none."""
    top = -1
    for ext in cta_exts(obj):
        for db in ext['data_blocks']:
            if db.get('kind') == 'hdmi' and db.get('hdmi_video_hex'):
                v = bytes.fromhex(db['hdmi_video_hex'])
                if len(v) < 2 or not v[0] & 0x80:
                    continue                       # no 3D fields
                multi, i = v[0] & 0x60, 2 + (v[1] >> 5)
                end = min(len(v), i + (v[1] & 0x1F))
                if multi in (0x20, 0x40):
                    top = max(top, 15)
                    i += 2 if multi == 0x20 else 4
                while i < end:
                    top = max(top, v[i] >> 4)
                    i += 2 if (v[i] & 0x0F) >= 8 else 1
            elif db.get('block') == 'ycbcr420_capability_map':
                bits = bytes.fromhex(db.get('map') or '')
                if not bits:
                    return 10 ** 6                 # every SVD: nothing may move
                top = max([top] + [8 * n + b for n, x in enumerate(bits) for b in range(8) if x >> b & 1])
    return top


def _dtd_vic(d):
    """The CTA-861 VIC a detailed timing is, by its picture and rate (None: none)."""
    try:
        htot, vtot = d['hactive'] + d['hblank'], d['vactive'] + d['vblank']
        hz = d['pixel_clock_khz'] * 1000.0 / (htot * (vtot + (0.5 if d['interlaced'] else 0)))
        h = d['vactive'] * (2 if d['interlaced'] else 1)
    except (KeyError, TypeError, ZeroDivisionError):
        return None
    for vic, (w, vh, vhz, il) in edidlib._V.items():
        if (w, vh, il) == (d['hactive'], h, bool(d['interlaced'])) \
                and min(abs(hz - vhz), abs(hz - vhz * 1000 / 1001)) < vhz * 0.002:
            return vic
    return None


def _drop_dtd_named_by_svd(obj, exts=None):
    """One detailed timing in a CTA extension (of `exts`, when given) that
    the video block already names as a VIC: nothing is lost (the last such
    first)."""
    svds = {v.get('vic') for ext in cta_exts(obj) for db in ext['data_blocks']
            if db.get('block') == 'video' for v in db['svds']}
    for ext in reversed(cta_exts(obj) if exts is None else exts):
        dtds = ext.get('dtds') or []
        for i in range(len(dtds) - 1, -1, -1):
            if dtds[i].get('type') == 'detailed_timing' and _dtd_vic(dtds[i]) in svds:
                del dtds[i]
                total = sum(1 for d in obj['edid'].get('descriptors', []) if d.get('type') == 'detailed_timing') \
                    + sum(1 for e in cta_exts(obj) for d in e.get('dtds') or [] if d.get('type') == 'detailed_timing')
                for e in cta_exts(obj):         # byte 3 the same in every extension: no more natives than DTDs
                    e['flags']['native_dtd_count'] = min(e['flags'].get('native_dtd_count', 0), total)
                return True
    return False


def _trim_hdr_static_zeros(obj):
    """The HDR static metadata block's trailing luminance bytes that are 0:
    CTA-861 makes them optional and 0 means not indicated, as absent does.
    Nothing is lost."""
    for ext in cta_exts(obj):
        for db in ext['data_blocks']:
            if db.get('block') == 'hdr_static_metadata':
                cut = False
                for key in ('min_luminance', 'max_frame_avg_luminance', 'max_luminance'):
                    if key not in db:
                        continue
                    if db[key] != 0:
                        break
                    del db[key]
                    cut = True
                return cut
    return False


def _hdmi_vsdb(obj):
    for ext in cta_exts(obj):
        for db in ext['data_blocks']:
            if db.get('kind') == 'hdmi':
                return db
    return None


def _drop_interlaced_latency_as_progressive(obj):
    """The HDMI block's interlaced latencies when they equal the progressive
    ones: without them HDMI applies the progressive ones to both. Nothing is
    lost."""
    h = _hdmi_vsdb(obj)
    if not h or not h.get('latency_present') or not h.get('i_latency_present'):
        return False
    if (h.get('interlaced_video_latency'), h.get('interlaced_audio_latency')) != \
            (h.get('video_latency'), h.get('audio_latency')):
        return False
    h['i_latency_present'] = False
    h.pop('interlaced_video_latency', None)
    h.pop('interlaced_audio_latency', None)
    return True


def _drop_latency_that_cancels(obj):
    """The HDMI block's latencies when video and audio latency are the same
    (and no interlaced ones differ): a source sending its sound over HDMI
    corrects by their difference, which is none, so lip sync is as it was."""
    h = _hdmi_vsdb(obj)
    if not h or not h.get('latency_present') or h.get('i_latency_present'):
        return False
    if h.get('video_latency') != h.get('audio_latency'):
        return False
    h['latency_present'] = False
    h.pop('video_latency', None)
    h.pop('audio_latency', None)
    return True


def video_latency_ms(raw):
    """The display's own video latency in its HDMI block, ms (0: none said)."""
    try:
        h = _hdmi_vsdb(edidjson.decode(raw, annotate=False)) or {}
    except Exception:
        return 0
    return (avrdelay.decode_ms(h.get('video_latency')) or 0) if h.get('latency_present') else 0


def set_video_latency(raw, ms):
    """`raw` with `ms` as the HDMI block's video latency, for interlaced modes
    too. The display's audio latency is kept (none said: 0 ms). Room is made
    as for 4K. Answers the bytes."""
    obj = parse(to_json(raw))
    if _hdmi_vsdb(obj) is None:
        raise EditError('the EDID has no HDMI block (a DVI display)')

    def apply(o):
        h = _hdmi_vsdb(o)
        for e in cta_exts(o):
            e['padding'] = ''                   # the block grows: into the room the extension has
        hdmi_through_tmds(h)
        for k in ('hdmi_video_present', 'content_type_graphics', 'content_type_photo',
                  'content_type_cinema', 'content_type_game'):
            h.setdefault(k, False)
        audio = h.get('audio_latency') if h.get('latency_present') else None
        h.update(latency_present=True, i_latency_present=False, video_latency=avrdelay.encode_ms(ms),
                 audio_latency=audio if avrdelay.decode_ms(audio) is not None else avrdelay.encode_ms(0))
        h.pop('interlaced_video_latency', None)
        h.pop('interlaced_audio_latency', None)

    for make_room in (None, _drop_dtd_named_by_svd, _drop_dtd_named_by_svd, _trim_hdr_static_zeros,
                      _drop_sads_not_carried, _drop_trailing_pixel_repeat):
        if make_room and not make_room(obj):
            continue
        trial = json.loads(json.dumps(obj))
        try:
            apply(trial)
            return normalize(trial)[0]
        except EditError:
            pass
    raise EditError('no room for it in this EDID')


# Video modes an HDMI 2.0 input cannot receive: 4K at 100 and 120 Hz, 5K, 8K
# and 10K (CTA-861 VICs). A display that takes them (a JVC NZ9 behind an
# Anthem AVM 70: six 8K and four 4K 120 modes) lists them among the first
# modes of its EDID, and a copy of that EDID offered them to the sources.
VIC_PAST_THE_INPUT = frozenset((117, 118, 119, 120, 193, 218, 219) + tuple(range(121, 128))
                               + tuple(range(194, 218)))
_HF_PAST_THE_INPUT = {'max_frl_rate': 0, 'dsc_1_2a': False, 'dsc_cvt_420': False, 'dsc_qms_tfrmax': False,
                      'dsc_qms_tfrmin': False, 'dsc_cvt_any_bpp': False, 'dsc_16bpc': False, 'dsc_12bpc': False,
                      'dsc_10bpc': False, 'dsc_max_slices': 0, 'dsc_max_frl_rate': 0, 'dsc_total_chunk_kbytes': 0}


def limit_to_input(raw):
    """`raw` without what the box's HDMI 2.0 input cannot receive: the video
    modes of VIC_PAST_THE_INPUT, and the HDMI Forum block's FRL rates and
    DSC. A source offered them may ask for a link the input does not have,
    and their bytes are the room the box's own blocks need (that NZ9's EDID
    had none left for Dolby Vision). The YCbCr 4:2:0 capability map, which
    names modes by their place in the list, is written for the list that is
    left. Nothing is changed where the HDMI block's 3D fields name modes by
    place too. Answers the bytes: `raw` itself when there is nothing to take
    out or the result does not encode."""
    try:
        obj = parse(to_json(raw))
    except Exception:
        return raw
    changed = _drop_svds_past_input(obj)
    for ext in cta_exts(obj):
        for db in ext['data_blocks']:
            if db.get('kind') == 'hdmi_forum' and any(db.get(k) for k in _HF_PAST_THE_INPUT):
                db.update({k: v for k, v in _HF_PAST_THE_INPUT.items() if k in db})
                changed = True
    if not changed:
        return raw
    try:
        return normalize(obj)[0]
    except Exception:
        return raw


def _drop_svds_past_input(obj):
    flat, cmap = [], None                       # (video block, its svd) in the order the map counts them
    for ext in cta_exts(obj):
        for db in ext['data_blocks']:
            if db.get('block') == 'video':
                flat += [(db, s) for s in db['svds']]
            elif db.get('block') == 'ycbcr420_capability_map':
                cmap = db
            elif db.get('kind') == 'hdmi' and db.get('hdmi_video_hex'):
                v = bytes.fromhex(db['hdmi_video_hex'])
                if len(v) >= 2 and v[0] & 0x80 and (v[0] & 0x60 in (0x20, 0x40) or v[1] & 0x1F):
                    return False                # 3D fields name modes by place: nothing moves
    drop = [i for i, (_, s) in enumerate(flat) if s.get('vic') in VIC_PAST_THE_INPUT and not s.get('native')]
    if not drop or len(drop) == len(flat):
        return False
    if cmap is not None and cmap.get('map'):
        bits = bytes.fromhex(cmap['map'])
        on = [bool(bits[i // 8] >> (i % 8) & 1) if i // 8 < len(bits) else False for i in range(len(flat))]
        on = [b for i, b in enumerate(on) if i not in drop]
        n = max((i + 1 for i, b in enumerate(on) if b), default=0)
        out = bytearray((n + 7) // 8)
        for i in range(n):
            if on[i]:
                out[i // 8] |= 1 << (i % 8)
        if n:
            cmap['map'] = out.hex()
            cmap.pop('_derived', None)
        else:                                   # none of the modes left is 4:2:0: no map
            for ext in cta_exts(obj):
                ext['data_blocks'] = [d for d in ext['data_blocks'] if d is not cmap]
    gone = {id(flat[i][1]) for i in drop}
    for db in {id(d): d for d, _ in flat}.values():
        db['svds'] = [s for s in db['svds'] if id(s) not in gone]
    for ext in cta_exts(obj):
        ext['padding'] = ''
    return True


def _drop_sads_not_carried(obj):
    for ext in cta_exts(obj):
        for db in ext['data_blocks']:
            if db.get('block') == 'audio':
                keep = [a for a in db['sads'] if a.get('format_code') not in SAD_NOT_CARRIED]
                if keep and len(keep) < len(db['sads']):
                    db['sads'] = keep
                    return True
    return False


def _drop_trailing_pixel_repeat(obj, exts=None):
    """The pixel repetition SVDs at the end of the video block (the first in
    `exts`, when given), past every index another block refers to (so no
    reference moves)."""
    top = _svd_refs(obj)
    for ext in cta_exts(obj) if exts is None else exts:
        for db in ext['data_blocks']:
            if db.get('block') == 'video':
                svds = db['svds']
                cut = len(svds)
                while cut > top + 1 and cut > 1 and svds[cut - 1].get('vic') in VIC_PIXEL_REPEAT \
                        and not svds[cut - 1].get('native'):
                    cut -= 1
                if cut < len(svds):
                    db['svds'] = svds[:cut]
                    return True
                return False
    return False


def fit_block(obj, block):
    """`block` in the first two blocks: in a CTA extension with room; else
    room made, first with bytes that say nothing (a detailed timing the
    video block names, zero luminance bytes at the end of the HDR static
    block, HDMI latencies that repeat or cancel), then with what the box
    cannot use anyway (audio formats it cannot carry, then trailing pixel
    repetition SD modes). Never in a block past the second: a repeater that
    keeps 256 bytes (an HDFury in EDID copy mode) serves the first two with
    block 0 still counting the third, and every source behind it then reads
    an EDID that is not valid (seen 2026-12-15: one player fell back to
    1080p60 SDR, another to DVI). EditError when it does not fit, with
    nothing dropped. Answers the normalized object."""
    snapshot = json.loads(json.dumps(obj))
    # The second block only, for the block and for the room made (a display's
    # own third block is as lost behind such a repeater as one added here).
    second = first_ext(obj)
    near = dict(obj, extensions=second)         # the same blocks, the first two only
    for make_room in (None, lambda: _drop_dtd_named_by_svd(obj, second), lambda: _drop_dtd_named_by_svd(obj, second),
                      lambda: _trim_hdr_static_zeros(near), lambda: _drop_interlaced_latency_as_progressive(near),
                      lambda: _drop_latency_that_cancels(near),
                      lambda: _drop_sads_not_carried(near), lambda: _drop_trailing_pixel_repeat(obj, second)):
        if make_room and not make_room():
            continue
        try:
            return add_block(obj, block, second)
        except EditError:
            pass
    obj.clear()
    obj.update(snapshot)
    raise EditError('no room for it in the first two blocks')
