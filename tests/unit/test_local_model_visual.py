"""Synthetic wire checks for the bounded local-model PNG acceptance subset."""

from __future__ import annotations

import hashlib
import struct
import zlib
from dataclasses import replace
from typing import cast

import pytest

from my_pa.domain.modeling.local_model_visual import (
    MAX_IMAGE_BYTES,
    MAX_IMAGE_SIDE,
    PixelCrop,
    VisualBinding,
    VisualLocator,
    VisualRejection,
    VisualSource,
    VisualValidationError,
    validate_local_model_visual,
)
from my_pa.infrastructure.meeting_notebooks.pages import grayscale_png

_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG = grayscale_png(b"\x11\x22\x33\x44", 2, 2)
_AUTHORIZATION_SHA = "a" * 64
_BINDING = VisualBinding(
    principal_id="principal",
    source_kind=VisualSource.NOTEBOOK,
    source_id="source",
    source_version_id="etag:v2",
    unit_id="visual-unit",
    locator=VisualLocator(page=3, rotation_degrees=90),
    image_sha256=hashlib.sha256(_PNG).hexdigest(),
    authorization_sha256=_AUTHORIZATION_SHA,
)


def _chunk(tag: bytes, data: bytes) -> bytes:
    body = tag + data
    return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))


def _wire_png(
    compressed: bytes,
    *,
    width: int = 2,
    height: int = 2,
    mode: bytes = b"\x08\x00\x00\x00\x00",
    extra: bytes = b"",
) -> bytes:
    return (
        _SIGNATURE
        + _chunk(b"IHDR", struct.pack(">II", width, height) + mode)
        + extra
        + _chunk(b"IDAT", compressed)
        + _chunk(b"IEND", b"")
    )


def _validate_bad_bytes(payload: bytes, reason: VisualRejection) -> None:
    exact = replace(_BINDING, image_sha256=hashlib.sha256(payload).hexdigest())
    with pytest.raises(VisualValidationError) as err:
        validate_local_model_visual(payload, mime="image/png", presented=exact, current=exact)
    assert err.value.reason is reason
    assert str(err.value) == reason.value


def test_accepts_exact_notebook_producer_bytes() -> None:
    exact_png = grayscale_png(bytes(MAX_IMAGE_SIDE * 2), MAX_IMAGE_SIDE, 2)
    exact = replace(_BINDING, image_sha256=hashlib.sha256(exact_png).hexdigest())

    result = validate_local_model_visual(
        exact_png, mime="image/png", presented=exact, current=exact
    )

    assert result.image is exact_png
    assert result.binding is exact
    assert (result.width, result.height, result.mime) == (MAX_IMAGE_SIDE, 2, "image/png")
    assert result.validator_version == "local-model-visual-png-v1"


def test_accepts_bound_document_crop_at_exact_size() -> None:
    exact = replace(
        _BINDING,
        source_kind=VisualSource.PROJECT_DOCUMENT,
        locator=VisualLocator(7, crop=PixelCrop(33, 420, 2, 2), rotation_degrees=0),
    )

    result = validate_local_model_visual(_PNG, mime="image/png", presented=exact, current=exact)

    assert result.image is _PNG
    assert (result.width, result.height) == (2, 2)
    assert result.binding.locator.crop == PixelCrop(33, 420, 2, 2)


@pytest.mark.parametrize(
    ("current", "reason"),
    [
        (None, VisualRejection.AUTHORIZATION_REQUIRED),
        (replace(_BINDING, principal_id="other"), VisualRejection.AUTHORIZATION_MISMATCH),
        (replace(_BINDING, authorization_sha256="b" * 64), VisualRejection.AUTHORIZATION_MISMATCH),
        (
            replace(_BINDING, source_kind=VisualSource.PROJECT_DOCUMENT),
            VisualRejection.SOURCE_MISMATCH,
        ),
        (replace(_BINDING, source_id="other"), VisualRejection.SOURCE_MISMATCH),
        (replace(_BINDING, source_version_id="etag:v3"), VisualRejection.SOURCE_MISMATCH),
        (replace(_BINDING, unit_id="other"), VisualRejection.SOURCE_MISMATCH),
        (replace(_BINDING, locator=VisualLocator(4)), VisualRejection.SOURCE_MISMATCH),
        (
            replace(_BINDING, locator=VisualLocator(3, rotation_degrees=0)),
            VisualRejection.SOURCE_MISMATCH,
        ),
        (
            replace(_BINDING, locator=VisualLocator(3, PixelCrop(4, 0, 2, 2), 90)),
            VisualRejection.SOURCE_MISMATCH,
        ),
        (replace(_BINDING, image_sha256="0" * 64), VisualRejection.DIGEST_MISMATCH),
    ],
)
def test_compares_current_authority_and_source(
    current: VisualBinding | None,
    reason: VisualRejection,
) -> None:
    with pytest.raises(VisualValidationError) as err:
        validate_local_model_visual(_PNG, mime="image/png", presented=_BINDING, current=current)
    assert err.value.reason is reason


@pytest.mark.parametrize(
    "presented",
    [
        replace(_BINDING, authorization_sha256="wrong"),
        replace(_BINDING, principal_id="principal\n"),
        replace(_BINDING, unit_id="x" * 513),
        replace(_BINDING, source_kind=cast(VisualSource, "notebook")),
        replace(_BINDING, locator=VisualLocator(0)),
        replace(_BINDING, locator=VisualLocator(True)),
        replace(_BINDING, locator=VisualLocator(1, PixelCrop(-1, 0, 2, 2))),
        replace(_BINDING, locator=VisualLocator(1, PixelCrop(0, 0, 0, 2))),
        replace(_BINDING, locator=VisualLocator(1, rotation_degrees=45)),
    ],
)
def test_rejects_malformed_bindings_before_interpretation(presented: VisualBinding) -> None:
    with pytest.raises(VisualValidationError) as err:
        validate_local_model_visual(_PNG, mime="image/png", presented=presented, current=presented)
    assert err.value.reason is VisualRejection.INVALID_BINDING


def test_crop_binding_dimensions_cannot_override_raster() -> None:
    exact = replace(_BINDING, locator=VisualLocator(3, crop=PixelCrop(10, 3, 3, 2)))
    with pytest.raises(VisualValidationError) as err:
        validate_local_model_visual(_PNG, mime="image/png", presented=exact, current=exact)
    assert err.value.reason is VisualRejection.CROP_DIMENSIONS_MISMATCH


def test_requires_exact_payload_digest_and_png_mime() -> None:
    with pytest.raises(VisualValidationError) as err:
        validate_local_model_visual(
            _PNG + b"x", mime="image/png", presented=_BINDING, current=_BINDING
        )
    assert err.value.reason is VisualRejection.DIGEST_MISMATCH
    with pytest.raises(VisualValidationError) as err:
        validate_local_model_visual(_PNG, mime="image/jpeg", presented=_BINDING, current=_BINDING)
    assert err.value.reason is VisualRejection.UNSUPPORTED_FORMAT


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        (b"not PNG", VisualRejection.UNSUPPORTED_FORMAT),
        (b"x" * (MAX_IMAGE_BYTES + 1), VisualRejection.SIZE_LIMIT),
        (_SIGNATURE, VisualRejection.MALFORMED_PNG),
        (_PNG[:8] + struct.pack(">I", 2**32 - 1) + _PNG[12:], VisualRejection.MALFORMED_PNG),
        (_PNG[:-1] + bytes([_PNG[-1] ^ 1]), VisualRejection.MALFORMED_PNG),
        (_PNG + b"trailing", VisualRejection.MALFORMED_PNG),
        (_SIGNATURE + _chunk(b"IDAT", b"first"), VisualRejection.MALFORMED_PNG),
        (
            _wire_png(zlib.compress(b"\x00" * 6), extra=_chunk(b"tEXt", b"metadata")),
            VisualRejection.UNSUPPORTED_FORMAT,
        ),
        (
            _wire_png(zlib.compress(b"\x00" * 6), extra=_chunk(b"IDAT", b"more")),
            VisualRejection.MALFORMED_PNG,
        ),
        (
            _wire_png(zlib.compress(b"\x00" * 6), mode=b"\x08\x02\x00\x00\x00"),
            VisualRejection.UNSUPPORTED_FORMAT,
        ),
        (
            _wire_png(zlib.compress(b"\x00" * 6), width=MAX_IMAGE_SIDE + 1),
            VisualRejection.SIZE_LIMIT,
        ),
        (_wire_png(zlib.compress(b"\x00" * 6), height=0), VisualRejection.SIZE_LIMIT),
        (_wire_png(zlib.compress(b"\x00" * (2 * MAX_IMAGE_BYTES))), VisualRejection.SIZE_LIMIT),
        (_wire_png(zlib.compress(b"\x00" * 5)), VisualRejection.MALFORMED_PNG),
        (_wire_png(zlib.compress(b"\x00" * 6)[:-1]), VisualRejection.MALFORMED_PNG),
        (_wire_png(zlib.compress(b"\x00" * 6) + zlib.compress(b"")), VisualRejection.MALFORMED_PNG),
        (_wire_png(b"invalid deflate"), VisualRejection.MALFORMED_PNG),
        (_wire_png(zlib.compress(b"\x01\x00\x00\x00\x00\x00")), VisualRejection.UNSUPPORTED_FORMAT),
    ],
)
def test_png_rejects_outside_its_exact_bounded_subset(
    payload: bytes, reason: VisualRejection
) -> None:
    _validate_bad_bytes(payload, reason)


def test_results_and_diagnostics_hide_payload_and_source_ids() -> None:
    exact = replace(_BINDING, source_id="do-not-log-private-source")
    result = validate_local_model_visual(_PNG, mime="image/png", presented=exact, current=exact)
    assert str(_PNG) not in repr(result)
    assert exact.source_id not in repr(result)
    assert exact.source_id not in repr(result.binding)

    invalid_marker = b"do-not-log-private-image"
    bad_binding = replace(exact, image_sha256=hashlib.sha256(invalid_marker).hexdigest())
    with pytest.raises(VisualValidationError) as err:
        validate_local_model_visual(
            invalid_marker, mime="image/png", presented=bad_binding, current=bad_binding
        )
    assert invalid_marker.decode() not in repr(err.value)
    assert exact.source_id not in repr(err.value)


def test_presented_principal_cannot_override_current_owner() -> None:
    presented = replace(_BINDING, principal_id="other-owner")
    with pytest.raises(VisualValidationError) as error:
        validate_local_model_visual(
            b"",
            mime="image/png",
            presented=presented,
            current=_BINDING,
        )
    assert error.value.reason is VisualRejection.AUTHORIZATION_MISMATCH
