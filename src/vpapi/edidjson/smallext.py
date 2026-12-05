# SPDX-License-Identifier: MIT
"""Small EDID extension blocks: VTB-EXT (0x10), LS-EXT (0x50), Block Map (0xF0).

Spec: docs/spec/small-ext.md.  C++ refs: parse-vtb-ext-block.cpp, parse-ls-ext-block.cpp,
parse_block_map / parse_string_table in edid-decode.cpp.

Each block is a full 128-byte EDID page.  Following the cta.py pattern, every sub-structure
is decoded to a dict and the caller (codec.py) re-encodes the whole block and compares to the
original bytes; on any mismatch the codec falls back to a raw block.  Internally we also keep a
per-substructure verified raw-fallback (e.g. a CVT triple or a string-table record that does not
re-pack cleanly is stored verbatim) so a single odd entry never poisons the whole block.

STORED vs DERIVED: only physically present bytes are stored.  Derived text (UTF type names,
resolutions, language IDs, decoded strings) is emitted under "_derived" only when annotate=True
and is ignored on encode.  Checksums are recomputed on encode; an anomalous original checksum is
preserved via "checksum_override".
"""

from . import checksum, dtd
from ._util import EdidError, b2h, h2b

BLOCK = 128

VTB_TAG = 0x10
LS_TAG = 0x50
BLOCKMAP_TAG = 0xF0

_UTF_NAMES = {0: "UTF-8", 1: "UTF-16BE", 2: "UTF-32BE"}


# ====================================================================== checksum tail

def _emit_checksum(out, d):
    """Set out[127]: recompute over bytes 0..126, or honor an anomalous override."""
    if "checksum_override" in d:
        out[127] = d["checksum_override"] & 0xFF
    else:
        out[127] = checksum.compute(out[0:127])


def _decode_checksum(x, out):
    """If byte 127 disagrees with the recomputed value, store it as checksum_override."""
    expected = checksum.compute(x[0:127])
    if x[127] != expected:
        out["checksum_override"] = x[127]


# ====================================================================== VTB-EXT (0x10)

def decode_vtb(block, annotate=False):
    x = bytes(block)
    if len(x) != BLOCK:
        raise EdidError("VTB-EXT block must be 128 bytes")
    if x[0] != VTB_TAG:
        raise EdidError("not a VTB-EXT block (tag 0x%02x)" % x[0])

    num_dtd = x[2]
    num_cvt = x[3]
    num_st = x[4]

    out = {"type": "vtb-ext", "version": x[1]}

    # Body is a packed concatenation parsed in fixed order starting at byte 5, bounded by
    # byte 127 (the guard y = base + 0x7f in the C++).
    pos = 5
    guard = 127

    dtds = []
    for _ in range(num_dtd):
        if pos + dtd.DTD_LEN > guard:
            raise EdidError("VTB-EXT: DTD overruns the block")
        slot = x[pos:pos + dtd.DTD_LEN]
        dtds.append(_decode_vtb_dtd(slot, annotate))
        pos += dtd.DTD_LEN

    cvts = []
    for _ in range(num_cvt):
        if pos + 3 > guard:
            raise EdidError("VTB-EXT: CVT overruns the block")
        cvts.append(b2h(x[pos:pos + 3]))
        pos += 3

    sts = []
    for _ in range(num_st):
        if pos + 2 > guard:
            raise EdidError("VTB-EXT: ST overruns the block")
        sts.append([x[pos], x[pos + 1]])
        pos += 2

    out["dtds"] = dtds
    out["cvts"] = cvts
    out["standard_timings"] = sts

    # Bytes from cursor to 126 inclusive are padding (normally all zero).  Stored only when
    # nonzero so clean blocks stay tidy; the encoder always pads to the same span.
    padding = bytes(x[pos:127])
    if any(padding):
        out["padding"] = b2h(padding)

    if annotate:
        der = []
        for st in sts:
            der.append(_st_annotate(st[0], st[1]))
        out["_derived"] = {"standard_timings": der}

    _decode_checksum(x, out)
    return out


def _decode_vtb_dtd(slot, annotate):
    """A VTB DTD is the same 18-byte structure as a base-block DTD.  Decode semantically but
    verify the inverse re-packs exactly; otherwise keep the raw 18 bytes."""
    try:
        d = dtd.decode(slot, annotate=annotate)
        if dtd.encode(d) == bytes(slot):
            return d
    except Exception:
        pass
    return {"type": "dtd_raw", "raw": b2h(bytes(slot))}


def _encode_vtb_dtd(d):
    if d.get("type") == "dtd_raw":
        body = h2b(d["raw"])
        if len(body) != dtd.DTD_LEN:
            raise EdidError("VTB dtd_raw must be 18 bytes")
        return body
    return dtd.encode(d)


def _st_annotate(b1, b2):
    info = {}
    if b1 <= 0x01:
        info["unused"] = True
        return info
    info["hactive"] = (b1 + 31) * 8
    info["aspect_code"] = (b2 >> 6) & 3
    info["refresh_hz"] = (b2 & 0x3F) + 60
    return info


def encode_vtb(d):
    out = bytearray(BLOCK)
    out[0] = VTB_TAG
    out[1] = d["version"] & 0xFF

    dtds = d.get("dtds", [])
    cvts = d.get("cvts", [])
    sts = d.get("standard_timings", [])

    out[2] = len(dtds) & 0xFF
    out[3] = len(cvts) & 0xFF
    out[4] = len(sts) & 0xFF

    pos = 5
    for entry in dtds:
        body = _encode_vtb_dtd(entry)
        out[pos:pos + dtd.DTD_LEN] = body
        pos += dtd.DTD_LEN
    for cvt in cvts:
        body = h2b(cvt)
        if len(body) != 3:
            raise EdidError("VTB CVT entry must be 3 bytes")
        out[pos:pos + 3] = body
        pos += 3
    for st in sts:
        out[pos] = st[0] & 0xFF
        out[pos + 1] = st[1] & 0xFF
        pos += 2

    padding = h2b(d.get("padding", ""))
    out[pos:pos + len(padding)] = padding

    _emit_checksum(out, d)
    return bytes(out)


# ====================================================================== LS-EXT (0x50)

def decode_ls(block, annotate=False):
    x = bytes(block)
    if len(x) != BLOCK:
        raise EdidError("LS-EXT block must be 128 bytes")
    if x[0] != LS_TAG:
        raise EdidError("not an LS-EXT block (tag 0x%02x)" % x[0])

    out = {
        "type": "ls-ext",
        "version": [x[1], x[2]],
        "unicode_version": [x[3] >> 4, x[3] & 0x0F, x[4]],
    }

    # Body: a list of length-prefixed string-table records.  The length byte is included in
    # the record's own length count (x += x[0]).  A zero length byte terminates the list.
    records = []
    pos = 5
    while x[pos] != 0 and pos + x[pos] < 127:
        rec_len = x[pos]
        payload = x[pos + 1:pos + rec_len]  # bytes after the length prefix, within the record
        records.append({"payload": b2h(payload)})
        pos += rec_len
    out["string_tables"] = records

    padding = bytes(x[pos:127])
    if any(padding):
        out["padding"] = b2h(padding)

    if annotate:
        out["_derived"] = {"string_tables": [_ls_record_annotate(h2b(r["payload"]))
                                             for r in records]}

    _decode_checksum(x, out)
    return out


def _ls_record_annotate(s):
    """Derived view of one string-table record payload (the bytes after the length byte)."""
    if len(s) < 5:
        return {"malformed": True}
    info = {
        "utf_type": _UTF_NAMES.get(s[0] & 7, "unknown(0x%02x)" % (s[0] & 7)),
        "country_code": ((s[1] & 0x3F) << 8) | s[2],
    }
    if s[3] or s[4]:
        name = [
            ((s[3] & 0x7C) >> 2) + 0x40,
            ((s[3] & 0x03) << 3) + ((s[4] & 0xE0) >> 5) + 0x40,
            (s[4] & 0x1F) + 0x40,
        ]
        name = [(c if c != 0x40 else 0x20) for c in name]
        info["language_id"] = "".join(chr(c) for c in name)

    width = 1 << (s[0] & 7)
    enc = {0: "utf-8", 1: "utf-16-be", 2: "utf-32-be"}.get(s[0] & 7)
    cur = 5
    for label in ("manufacturer", "model", "serial"):
        if cur >= len(s):
            break
        slen = s[cur]
        data = s[cur + 1:cur + 1 + slen]
        if slen and enc and slen % width == 0:
            try:
                info[label] = data.decode(enc)
            except Exception:
                info[label] = b2h(data)
        elif slen:
            info[label] = b2h(data)
        cur += slen + 1
    return info


def encode_ls(d):
    out = bytearray(BLOCK)
    out[0] = LS_TAG
    ver = d["version"]
    out[1] = ver[0] & 0xFF
    out[2] = ver[1] & 0xFF
    uni = d["unicode_version"]
    out[3] = ((uni[0] & 0x0F) << 4) | (uni[1] & 0x0F)
    out[4] = uni[2] & 0xFF

    pos = 5
    for rec in d.get("string_tables", []):
        payload = h2b(rec["payload"])
        rec_len = len(payload) + 1  # length byte counts itself
        if rec_len > 0xFF:
            raise EdidError("LS-EXT record too long")
        out[pos] = rec_len & 0xFF
        out[pos + 1:pos + 1 + len(payload)] = payload
        pos += rec_len

    padding = h2b(d.get("padding", ""))
    out[pos:pos + len(padding)] = padding

    _emit_checksum(out, d)
    return bytes(out)


# ====================================================================== Block Map (0xF0)

def decode_blockmap(block, annotate=False):
    x = bytes(block)
    if len(x) != BLOCK:
        raise EdidError("Block Map block must be 128 bytes")
    if x[0] != BLOCKMAP_TAG:
        raise EdidError("not a Block Map block (tag 0x%02x)" % x[0])

    out = {
        "type": "block-map",
        "block_tags": list(x[1:127]),  # 126 tag bytes, 0x00 = no block there
    }
    if annotate:
        out["_derived"] = {
            "num_present": sum(1 for t in out["block_tags"] if t)
        }
    _decode_checksum(x, out)
    return out


def encode_blockmap(d):
    out = bytearray(BLOCK)
    out[0] = BLOCKMAP_TAG
    tags = d["block_tags"]
    if len(tags) != 126:
        raise EdidError("block_tags must be exactly 126 entries (got %d)" % len(tags))
    for i, t in enumerate(tags):
        out[1 + i] = t & 0xFF
    _emit_checksum(out, d)
    return bytes(out)
