# SPDX-License-Identifier: MIT
"""edidjson - byte-exact, bidirectional EDID <-> JSON.

    >>> import edidjson
    >>> obj = edidjson.decode(open("display.bin", "rb").read())
    >>> edidjson.encode(obj) == open("display.bin", "rb").read()
    True

Python port of linuxtv's edid-decode, extended with an encoder.  Pure stdlib.
"""

from ._util import EdidError, b2h, h2b
from .codec import decode, encode

__all__ = ["decode", "encode", "EdidError", "b2h", "h2b", "__version__"]
__version__ = "0.1.0"
