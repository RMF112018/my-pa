"""QuickXorHash against published and independently derived vectors (WP-PDI-9, PLAT-20).

Two independent sources:

* `PUBLISHED`: the first six entries of `testVectors` in rclone's
  `backend/onedrive/quickxorhash/quickxorhash_test.go` (input and expected
  digest, both base64).
* `DERIVED`: synthetic inputs (`_synthetic`, a SHA-256 counter stream, no real
  file) whose expected digests were computed with a separate implementation,
  `rclone hashsum quickxor --base64` (rclone v1.74.3, Go), on 2026-12-11.
  They cover the 160-byte period edges and multi-chunk lengths.
"""

from __future__ import annotations

import base64
import hashlib
from typing import Final

import pytest

from my_pa.domain.project_documents.quickxorhash import QuickXorHash, quickxorhash_b64

PUBLISHED: Final = (
    ("", "AAAAAAAAAAAAAAAAAAAAAAAAAAA="),
    ("Sg==", "SgAAAAAAAAAAAAAAAQAAAAAAAAA="),
    ("tbQ=", "taAFAAAAAAAAAAAAAgAAAAAAAAA="),
    ("0pZP", "0rDEEwAAAAAAAAAAAwAAAAAAAAA="),
    ("jRRDVA==", "jaDAEKgAAAAAAAAABAAAAAAAAAA="),
    ("eAV52qE=", "eChAHrQRCgAAAAAABQAAAAAAAAA="),
)

DERIVED: Final = (
    (159, "ITEAxJ2JGRUf1Q8xTsxDF/hRDcQ="),
    (160, "ITEAxJ2JGRUf1Q8xccxDF/hRDdo="),
    (161, "zjEAxJ2JGRUf1Q8xcMxDF/hRDdo="),
    (1000, "SnPijKI59H6EdMjDAL6VXy+bBi4="),
    (4096, "PjVV5g0Ty8V4EJQec+6nWc0i4Qc="),
    (1048576 + 37, "Vk4mZ4juwzvAc18qz4qtw+ueWCA="),
    (3 * 1048576 + 5, "WDszU8cSZ7pLGm/cfJuPkXGHjRY="),
)


def _synthetic(length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out += hashlib.sha256(f"pdi9:{counter}".encode()).digest()
        counter += 1
    return bytes(out[:length])


@pytest.mark.parametrize(("data", "expected"), PUBLISHED)
def test_the_published_vectors(data: str, expected: str) -> None:
    assert quickxorhash_b64(base64.b64decode(data)) == expected


@pytest.mark.parametrize(("length", "expected"), DERIVED)
def test_the_independently_derived_vectors(length: int, expected: str) -> None:
    assert quickxorhash_b64(_synthetic(length)) == expected


@pytest.mark.parametrize(
    ("length", "chunk", "expected"),
    [
        (4096, 1, "PjVV5g0Ty8V4EJQec+6nWc0i4Qc="),
        (4096, 7, "PjVV5g0Ty8V4EJQec+6nWc0i4Qc="),
        (4096, 159, "PjVV5g0Ty8V4EJQec+6nWc0i4Qc="),
        (4096, 160, "PjVV5g0Ty8V4EJQec+6nWc0i4Qc="),
        (4096, 161, "PjVV5g0Ty8V4EJQec+6nWc0i4Qc="),
        (1048576 + 37, 7777, "Vk4mZ4juwzvAc18qz4qtw+ueWCA="),
        (1048576 + 37, 1 << 20, "Vk4mZ4juwzvAc18qz4qtw+ueWCA="),
    ],
)
def test_chunking_never_changes_the_digest(length: int, chunk: int, expected: str) -> None:
    data = _synthetic(length)
    hasher = QuickXorHash()
    for start in range(0, len(data), chunk):
        hasher.update(data[start : start + chunk])
    assert hasher.length == len(data)
    assert hasher.b64digest() == expected
