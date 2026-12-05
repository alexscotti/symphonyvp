# SPDX-License-Identifier: MIT
"""Command-line interface: decode / encode / roundtrip."""

import argparse
import json
import re
import sys

from . import codec
from ._util import EdidError

_HEADER = bytes([0x00, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0x00])


def load_edid(path):
    """Read an EDID as raw binary, or parse a hex-dump text file.

    Handles the common dump shapes: space-separated byte pairs (edid-decode fixtures),
    contiguous hex blobs, and C-array / `0x..`-prefixed forms.  Picks whichever parse
    starts with the EDID header magic and is a multiple of 128 bytes."""
    with open(path, "rb") as f:
        data = f.read()
    if data[:8] == _HEADER:
        return data
    text = data.decode("latin-1", "replace")
    candidates = []
    # 1) word-bounded 2-hex tokens: the standard dump form; isolates the clean dump even
    #    when trailing prose/description follows (edid-decode .test fixtures).
    toks = re.findall(r"\b[0-9a-fA-F]{2}\b", text)
    if toks:
        candidates.append(bytes(int(t, 16) for t in toks))
    # 2) explicit 0xNN tokens (C arrays)
    hx = re.findall(r"0[xX]([0-9a-fA-F]{2})", text)
    if hx:
        candidates.append(bytes(int(t, 16) for t in hx))
    # 3) one long contiguous hex run (last resort; only used if it yields a valid EDID)
    run = re.sub(r"[^0-9a-fA-F]", "", text)
    if len(run) >= 256 and len(run) % 2 == 0:
        candidates.append(bytes.fromhex(run))
    for parsed in candidates:
        if parsed[:8] == _HEADER and len(parsed) % 128 == 0:
            return parsed
    # fall back to raw bytes (let the decoder complain)
    return data


def _read_json(path):
    with open(path) as f:
        return json.load(f)


def _out_bytes(path, data):
    if path == "-" or path is None:
        sys.stdout.buffer.write(data)
    else:
        with open(path, "wb") as f:
            f.write(data)


def _out_text(path, text):
    if path == "-" or path is None:
        sys.stdout.write(text)
    else:
        with open(path, "w") as f:
            f.write(text)


def cmd_decode(args):
    data = load_edid(args.input)
    obj = codec.decode(data, annotate=args.annotate)
    _out_text(args.output, json.dumps(obj, indent=2) + "\n")
    return 0


def cmd_encode(args):
    obj = _read_json(args.input)
    data = codec.encode(obj)
    _out_bytes(args.output, data)
    return 0


def cmd_roundtrip(args):
    data = load_edid(args.input)
    obj = codec.decode(data)
    out = codec.encode(obj)
    if out == data:
        sys.stderr.write("OK: %s round-trips byte-exact (%d bytes)\n" % (args.input, len(data)))
        return 0
    n = min(len(data), len(out))
    first = next((i for i in range(n) if data[i] != out[i]), n)
    sys.stderr.write(
        "FAIL: %s differs at byte %d (orig=0x%02x enc=0x%02x), lengths %d vs %d\n"
        % (args.input, first,
           data[first] if first < len(data) else -1,
           out[first] if first < len(out) else -1,
           len(data), len(out)))
    return 1


def main(argv=None):
    p = argparse.ArgumentParser(prog="edidjson", description="byte-exact EDID <-> JSON")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("decode", help="EDID binary/hex -> JSON")
    d.add_argument("input")
    d.add_argument("-o", "--output", default="-")
    d.add_argument("--annotate", action="store_true",
                   help="include derived/human-readable annotations")
    d.set_defaults(func=cmd_decode)

    e = sub.add_parser("encode", help="JSON -> EDID binary")
    e.add_argument("input")
    e.add_argument("-o", "--output", default="-")
    e.set_defaults(func=cmd_encode)

    r = sub.add_parser("roundtrip", help="decode then encode, assert byte-identical")
    r.add_argument("input")
    r.set_defaults(func=cmd_roundtrip)

    args = p.parse_args(argv)
    try:
        return args.func(args)
    except EdidError as exc:
        sys.stderr.write("error: %s\n" % exc)
        return 2


if __name__ == "__main__":
    sys.exit(main())
