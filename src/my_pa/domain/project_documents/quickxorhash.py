"""QuickXorHash, the OneDrive content hash (WP-PDI-9, PDI-PLAT-20).

The OneDrive sync client records each file's QuickXorHash (`localHashDigest`,
algorithm id 5); the my-pa sync receipt copies it as `local_hash` (base64 of 20
bytes). A mirrored file is bound to its SharePoint version only when the
QuickXorHash of its stable NAS bytes equals that recorded hash.

The algorithm is Microsoft's public one ("QuickXorHash", OneDrive API
documentation, `QuickXorHash.cs`): a 160-bit register; byte `i` of the stream
is XORed into the register at bit `(11 * i) mod 160`, wrapping round the top;
the register is serialized little-endian (20 bytes) and the stream length, as a
little-endian 64-bit integer, is XORed into its last 8 bytes.

Pure Python, but not byte-at-a-time: since `11 * 160 == 0 (mod 160)`, every
byte whose index agrees modulo 160 lands at the same bit, so a chunk is first
folded into one 160-byte row by XORing its rows together. The fold is done on
big integers (halving the width each step), which runs in C. The register is
updated from the folded row once per chunk.

Test vectors: the published table in rclone's
`backend/onedrive/quickxorhash/quickxorhash_test.go`, plus larger synthetic
inputs whose expected values were computed independently with
`rclone hashsum quickxor --base64` (`tests/unit/test_quickxorhash.py`).
"""

from __future__ import annotations

import base64
from typing import Final

__all__ = ["QUICKXOR_ALGORITHM_ID", "QuickXorHash", "quickxorhash_b64"]

#: The OneDrive client's `localHashAlgorithm` value for QuickXorHash.
QUICKXOR_ALGORITHM_ID: Final = 5

_WIDTH_BITS: Final = 160
_WIDTH_BYTES: Final = _WIDTH_BITS // 8
_SHIFT: Final = 11
_ROW_BITS: Final = _WIDTH_BITS * 8  # one 160-byte row, as bits of a little-endian int
_REGISTER_MASK: Final = (1 << _WIDTH_BITS) - 1
_BYTE_MASK: Final = 0xFF


def _fold(value: int, rows: int) -> int:
    """XOR the `rows` 160-byte rows of a little-endian integer into one row."""
    width = 1
    while width < rows:
        width <<= 1
    while width > 1:
        width >>= 1
        bits = width * _ROW_BITS
        value = (value & ((1 << bits) - 1)) ^ (value >> bits)
    return value


class QuickXorHash:
    """An incremental QuickXorHash (`update` then `digest`)."""

    __slots__ = ("_length", "_register")

    def __init__(self) -> None:
        self._register = 0
        self._length = 0

    def update(self, data: bytes | bytearray | memoryview) -> None:
        if not data:
            return
        size = len(data)
        phase = self._length % _WIDTH_BITS
        # Place the chunk at its absolute byte phase, then fold its rows together.
        value = int.from_bytes(data, "little") << (phase * 8)
        rows = (phase + size + _WIDTH_BITS - 1) // _WIDTH_BITS
        folded = _fold(value, rows)
        register = self._register
        for index in range(_WIDTH_BITS):
            byte = (folded >> (index * 8)) & _BYTE_MASK
            if byte:
                placed = byte << ((index * _SHIFT) % _WIDTH_BITS)
                register ^= (placed & _REGISTER_MASK) ^ (placed >> _WIDTH_BITS)
        self._register = register
        self._length += size

    @property
    def length(self) -> int:
        return self._length

    def digest(self) -> bytes:
        out = bytearray(self._register.to_bytes(_WIDTH_BYTES, "little"))
        for index, byte in enumerate((self._length & ((1 << 64) - 1)).to_bytes(8, "little")):
            out[_WIDTH_BYTES - 8 + index] ^= byte
        return bytes(out)

    def b64digest(self) -> str:
        return base64.b64encode(self.digest()).decode("ascii")


def quickxorhash_b64(data: bytes) -> str:
    """The base64 QuickXorHash of `data` (the receipt's `local_hash` form)."""
    hasher = QuickXorHash()
    hasher.update(data)
    return hasher.b64digest()
