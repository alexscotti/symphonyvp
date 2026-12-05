# SPDX-License-Identifier: MIT
"""Low-level helpers shared by every codec.

Conventions used throughout edidjson:
  * "raw"/hex fields are lower-case hex strings with no separators (e.g. "00ff..").
  * Multi-byte EDID integers are little-endian unless a codec says otherwise.
  * Encoders build a byte at a time with explicit shifts/masks (never read-modify-write
    a shared byte) so two fields packed into one byte can't leak stray bits.
"""


def b2h(data):
    """bytes -> lower-case hex string."""
    return bytes(data).hex()


def h2b(s):
    """hex string (any case, optional whitespace) -> bytes."""
    if s is None:
        return b""
    s = "".join(s.split())
    return bytes.fromhex(s)


def u16le(data, off=0):
    return data[off] | (data[off + 1] << 8)


def u32le(data, off=0):
    return data[off] | (data[off + 1] << 8) | (data[off + 2] << 16) | (data[off + 3] << 24)


def put_u16le(value):
    return bytes([value & 0xFF, (value >> 8) & 0xFF])


def put_u32le(value):
    return bytes([value & 0xFF, (value >> 8) & 0xFF,
                  (value >> 16) & 0xFF, (value >> 24) & 0xFF])


class EdidError(ValueError):
    """Raised for structurally invalid EDID data or JSON that cannot be encoded."""


def fit(value, bits, name):
    """Validate that an int fits an unsigned `bits`-wide field; raise EdidError if not.

    Used by encoders so an out-of-range edited JSON value produces a clear error instead
    of silently truncating (which would make the re-decoded EDID differ from the JSON)."""
    if not isinstance(value, int) or isinstance(value, bool):
        raise EdidError("%s must be an integer, got %r" % (name, value))
    if not 0 <= value < (1 << bits):
        raise EdidError("%s=%d does not fit a %d-bit field (0..%d)"
                        % (name, value, bits, (1 << bits) - 1))
    return value


def fit_range(value, lo, hi, name):
    """Validate that an int is within [lo, hi]; raise EdidError if not."""
    if not isinstance(value, int) or isinstance(value, bool):
        raise EdidError("%s must be an integer, got %r" % (name, value))
    if not lo <= value <= hi:
        raise EdidError("%s=%d out of range (%d..%d)" % (name, value, lo, hi))
    return value
