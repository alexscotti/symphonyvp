# SPDX-License-Identifier: MIT
"""Top-level EDID <-> JSON codec: block dispatch + byte-exact guarantee.

Every extension block is decoded then re-encoded and compared to its original 128 bytes;
any mismatch (or an unimplemented block type) is stored as {"type":"raw","bytes":hex} so the
full EDID always round-trips byte-exact, even before every block type is modeled.
"""

from . import base as basemod
from . import cta
from . import displayid
from . import smallext
from ._util import EdidError, b2h, h2b

BLOCK = 128

# Extension tag byte (byte 0) -> (decode_fn, encode_fn).
_EXT_CODECS = {
    0x02: (cta.decode, cta.encode),
    0x70: (displayid.decode, displayid.encode),        # DisplayID extension
    0x40: (displayid.decode, displayid.encode),        # VESA DI-EXT (DisplayID-family)
    0x10: (smallext.decode_vtb, smallext.encode_vtb),
    0x50: (smallext.decode_ls, smallext.encode_ls),
    0xF0: (smallext.decode_blockmap, smallext.encode_blockmap),
}

# Extension "type" string -> encoder, for re-encoding from JSON.
_TYPE_ENCODERS = {
    "cta-861": cta.encode,
    "displayid": displayid.encode,
    "di-ext": displayid.encode,
    "vtb-ext": smallext.encode_vtb,
    "ls-ext": smallext.encode_ls,
    "block-map": smallext.encode_blockmap,
}

EXT_TAG_NAMES = {
    0x02: "cta-861",
    0x10: "vtb-ext",
    0x40: "di-ext",
    0x50: "ls-ext",
    0x70: "displayid",
    0xF0: "block-map",
}


def decode(data, annotate=False):
    data = bytes(data)
    if len(data) < BLOCK or len(data) % BLOCK:
        raise EdidError("EDID length must be a positive multiple of 128 (got %d)" % len(data))
    num_blocks = len(data) // BLOCK
    out = {"edid": basemod.decode(data[0:BLOCK], annotate=annotate)}
    exts = []
    for i in range(1, num_blocks):
        blk = data[i * BLOCK:(i + 1) * BLOCK]
        exts.append(_decode_extension(blk, annotate))
    out["extensions"] = exts
    # Keep the base block's extension-count byte only when it disagrees with the actual
    # number of blocks (e.g. an HDMI Forum EEODB override); otherwise it's redundant.
    if out["edid"].get("extension_count") == len(exts):
        out["edid"].pop("extension_count", None)
    return out


def _decode_extension(blk, annotate):
    tag = blk[0]
    codec = _EXT_CODECS.get(tag)
    if codec is not None:
        decode_fn, encode_fn = codec
        try:
            d = decode_fn(blk, annotate=annotate)
            if encode_fn(d) == bytes(blk):
                return d
        except Exception:
            pass
    raw = {"type": "raw", "tag": tag, "bytes": b2h(blk)}
    name = EXT_TAG_NAMES.get(tag)
    if name:
        raw["tag_name"] = name
    return raw


def encode(obj):
    exts = obj.get("extensions", [])
    base_bytes = basemod.encode(obj["edid"], num_extensions=len(exts))
    out = bytearray(base_bytes)
    for e in exts:
        out += _encode_extension(e)
    return bytes(out)


def _encode_extension(e):
    t = e.get("type")
    if t == "raw":
        b = h2b(e["bytes"])
    else:
        enc = _TYPE_ENCODERS.get(t)
        if enc is None:
            raise EdidError("don't know how to encode extension type %r" % (t,))
        b = enc(e)
    if len(b) != BLOCK:
        raise EdidError("extension %r did not encode to 128 bytes" % (t,))
    return b
