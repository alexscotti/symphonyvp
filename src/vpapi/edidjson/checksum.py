# SPDX-License-Identifier: MIT
"""EDID block checksum: the 8-bit sum of all 128 bytes of a block must be 0.

Ref: edid-decode.cpp:265 (replace_checksum) / :275 (do_checksum).
The checksum lives in the last byte of each 128-byte block.
"""


def compute(block_without_checksum):
    """Given the first 127 bytes of a 128-byte block, return the checksum byte
    that makes the full-block sum == 0 (mod 256)."""
    return (-sum(block_without_checksum)) & 0xFF


def verify(block):
    """True if a full 128-byte block has a valid checksum."""
    return (sum(block) & 0xFF) == 0
