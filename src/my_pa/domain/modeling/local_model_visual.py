"""Bind an already-rendered visual unit to current source rights and exact bytes."""

from __future__ import annotations

import hashlib
import re
import struct
import zlib
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final

VALIDATOR_VERSION: Final = "local-model-visual-png-v1"
# The initial LMO envelope accepts the existing notebook producer's PNG subset.
MAX_IMAGE_BYTES: Final = 1_500_000
MAX_IMAGE_SIDE: Final = 1600
MAX_IMAGE_PIXELS: Final = MAX_IMAGE_SIDE * MAX_IMAGE_SIDE
_MAX_LOCATOR_VALUE: Final = 2**31 - 1
_MAX_ID_CHARS: Final = 512
_SHA256: Final = re.compile(r"[0-9a-f]{64}")
_PNG_SIGNATURE: Final = b"\x89PNG\r\n\x1a\n"
_PNG_CHUNKS: Final = frozenset({b"IHDR", b"IDAT", b"IEND"})


class VisualSource(StrEnum):
    PROJECT_DOCUMENT = "project_document"
    NOTEBOOK = "notebook"


class VisualRejection(StrEnum):
    AUTHORIZATION_REQUIRED = "authorization_required"
    AUTHORIZATION_MISMATCH = "authorization_mismatch"
    INVALID_BINDING = "invalid_binding"
    SOURCE_MISMATCH = "source_mismatch"
    DIGEST_MISMATCH = "digest_mismatch"
    SIZE_LIMIT = "size_limit"
    UNSUPPORTED_FORMAT = "unsupported_format"
    MALFORMED_PNG = "malformed_png"
    CROP_DIMENSIONS_MISMATCH = "crop_dimensions_mismatch"


class VisualValidationError(ValueError):
    """Carries a closed reason without source identifiers or image data."""

    def __init__(self, reason: VisualRejection) -> None:
        self.reason = reason
        super().__init__(reason.value)


@dataclass(frozen=True, slots=True, repr=False)
class PixelCrop:
    """Zero-based rectangle in the source owner's directed page raster."""

    x: int
    y: int
    width: int
    height: int


@dataclass(frozen=True, slots=True, repr=False)
class VisualLocator:
    """One-based source page and optional unscaled crop on that page."""

    page: int
    crop: PixelCrop | None = None
    rotation_degrees: int | None = None


@dataclass(frozen=True, slots=True, repr=False)
class VisualBinding:
    """Source-owner identifiers from the currently authorized processing scope."""

    principal_id: str
    source_kind: VisualSource
    source_id: str
    source_version_id: str
    unit_id: str
    locator: VisualLocator
    image_sha256: str
    authorization_sha256: str


@dataclass(frozen=True, slots=True, repr=False)
class ValidatedVisualInput:
    """Verified original bytes and their exact binding, with no inference authority."""

    binding: VisualBinding
    mime: str
    width: int
    height: int
    image: bytes = field(repr=False)
    validator_version: str = VALIDATOR_VERSION


def _is_identifier(value: object) -> bool:
    return (
        type(value) is str
        and 0 < len(value) <= _MAX_ID_CHARS
        and value.isprintable()
        and value == value.strip()
    )


def _is_digest(value: object) -> bool:
    return type(value) is str and _SHA256.fullmatch(value) is not None


def _in_range(value: object, lower: int, upper: int) -> bool:
    return type(value) is int and lower <= value <= upper


def _is_locator(value: object) -> bool:
    if type(value) is not VisualLocator or not _in_range(value.page, 1, _MAX_LOCATOR_VALUE):
        return False
    rotation: object = value.rotation_degrees
    if rotation is not None and (type(rotation) is not int or rotation not in (0, 90, 180, 270)):
        return False
    crop: object = value.crop
    if crop is None:
        return True
    return (
        type(crop) is PixelCrop
        and _in_range(crop.x, 0, _MAX_LOCATOR_VALUE)
        and _in_range(crop.y, 0, _MAX_LOCATOR_VALUE)
        and _in_range(crop.width, 1, MAX_IMAGE_SIDE)
        and _in_range(crop.height, 1, MAX_IMAGE_SIDE)
        and crop.x + crop.width <= _MAX_LOCATOR_VALUE
        and crop.y + crop.height <= _MAX_LOCATOR_VALUE
    )


def _is_binding(value: object) -> bool:
    if type(value) is not VisualBinding:
        return False
    source_kind: object = value.source_kind
    return (
        isinstance(source_kind, VisualSource)
        and all(
            _is_identifier(identifier)
            for identifier in (
                value.principal_id,
                value.source_id,
                value.source_version_id,
                value.unit_id,
            )
        )
        and _is_digest(value.image_sha256)
        and _is_digest(value.authorization_sha256)
        and _is_locator(value.locator)
    )


def _chunk(data: bytes, offset: int, expected: bytes) -> tuple[bytes, int]:
    if len(data) - offset < 12:
        raise VisualValidationError(VisualRejection.MALFORMED_PNG)
    length = struct.unpack_from(">I", data, offset)[0]
    tag = data[offset + 4 : offset + 8]
    end = offset + 8 + length
    if end + 4 > len(data):
        raise VisualValidationError(VisualRejection.MALFORMED_PNG)
    if tag not in _PNG_CHUNKS:
        raise VisualValidationError(VisualRejection.UNSUPPORTED_FORMAT)
    if tag != expected:
        raise VisualValidationError(VisualRejection.MALFORMED_PNG)
    crc = struct.unpack_from(">I", data, end)[0]
    if zlib.crc32(data[offset + 4 : end]) != crc:
        raise VisualValidationError(VisualRejection.MALFORMED_PNG)
    return data[offset + 8 : end], end + 4


def _png_size(data: bytes) -> tuple[int, int]:
    if not data.startswith(_PNG_SIGNATURE):
        raise VisualValidationError(VisualRejection.UNSUPPORTED_FORMAT)
    header, offset = _chunk(data, len(_PNG_SIGNATURE), b"IHDR")
    if len(header) != 13:
        raise VisualValidationError(VisualRejection.MALFORMED_PNG)
    if header[8:] != b"\x08\x00\x00\x00\x00":
        raise VisualValidationError(VisualRejection.UNSUPPORTED_FORMAT)
    width, height = struct.unpack_from(">II", header)
    if not 1 <= width <= MAX_IMAGE_SIDE or not 1 <= height <= MAX_IMAGE_SIDE:
        raise VisualValidationError(VisualRejection.SIZE_LIMIT)
    if width * height > MAX_IMAGE_PIXELS:
        raise VisualValidationError(VisualRejection.SIZE_LIMIT)

    compressed, offset = _chunk(data, offset, b"IDAT")
    end, offset = _chunk(data, offset, b"IEND")
    if end or offset != len(data):
        raise VisualValidationError(VisualRejection.MALFORMED_PNG)

    stride = width + 1
    encoded_raster_size = stride * height
    inflater = zlib.decompressobj()
    try:
        scanlines = inflater.decompress(compressed, max_length=encoded_raster_size + 1)
    except zlib.error:
        raise VisualValidationError(VisualRejection.MALFORMED_PNG) from None
    if len(scanlines) > encoded_raster_size:
        raise VisualValidationError(VisualRejection.SIZE_LIMIT)
    if (
        len(scanlines) != encoded_raster_size
        or not inflater.eof
        or inflater.unused_data
        or inflater.unconsumed_tail
    ):
        raise VisualValidationError(VisualRejection.MALFORMED_PNG)
    if scanlines[::stride] != bytes(height):
        raise VisualValidationError(VisualRejection.UNSUPPORTED_FORMAT)
    return width, height


def validate_local_model_visual(
    image: bytes,
    *,
    mime: str,
    presented: VisualBinding,
    current: VisualBinding | None,
) -> ValidatedVisualInput:
    """Verify a request against the source owner's current binding, or reject it.

    The consumer resolves rights, original source geometry and revision. PDI
    verifies principal, project, drive, item, source eTag and original-source
    SHA-256 before deriving the opaque source, version and unit identities.
    The image hash binds the rendered bytes, not the original source bytes.
    Pass None if the current binding is absent, stale or revoked. This validator
    does not independently verify underlying PDI or notebook provenance.
    The supported transport is the notebook producer's single-IDAT grayscale
    PNG subset. No re-encoding, format conversion or source access occurs here.
    """
    if current is None:
        raise VisualValidationError(VisualRejection.AUTHORIZATION_REQUIRED)
    if not _is_binding(current) or not _is_binding(presented):
        raise VisualValidationError(VisualRejection.INVALID_BINDING)
    if (
        current.principal_id != presented.principal_id
        or current.authorization_sha256 != presented.authorization_sha256
    ):
        raise VisualValidationError(VisualRejection.AUTHORIZATION_MISMATCH)
    if (
        current.source_kind is not presented.source_kind
        or current.source_id != presented.source_id
        or current.source_version_id != presented.source_version_id
        or current.unit_id != presented.unit_id
        or current.locator != presented.locator
    ):
        raise VisualValidationError(VisualRejection.SOURCE_MISMATCH)
    if not _is_identifier(mime) or mime != "image/png":
        raise VisualValidationError(VisualRejection.UNSUPPORTED_FORMAT)
    if type(image) is not bytes or not 0 < len(image) <= MAX_IMAGE_BYTES:
        raise VisualValidationError(VisualRejection.SIZE_LIMIT)
    if (
        presented.image_sha256 != current.image_sha256
        or hashlib.sha256(image).hexdigest() != current.image_sha256
    ):
        raise VisualValidationError(VisualRejection.DIGEST_MISMATCH)
    width, height = _png_size(image)
    crop = current.locator.crop
    if crop is not None and (width, height) != (crop.width, crop.height):
        raise VisualValidationError(VisualRejection.CROP_DIMENSIONS_MISMATCH)
    return ValidatedVisualInput(current, "image/png", width, height, image)
