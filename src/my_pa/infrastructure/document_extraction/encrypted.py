"""Decryption of a password-protected Office Open XML package, in memory (WP-PDI-22).

Office stores a password-protected `.docx`, `.xlsx` or `.pptx` as an OLE
compound file holding `EncryptionInfo` and the encrypted package (ECMA-376
"agile" or "standard" encryption). `decrypt_ooxml` tries the owner's candidate
passwords in turn with `msoffcrypto-tool` (the one module that imports it),
verifying each against the file's verifier before decrypting, and returns the
plain package's bytes for the unchanged OOXML path (`ooxml._Package`).

A candidate the verifier rejects (`InvalidKeyError`) is the next candidate's
turn. Any other failure to derive or verify a key comes from the file's own
records, the same for every candidate: an algorithm, key size or hash the
library cannot use is `unsupported_encryption`, anything else `malformed`. A
candidate the verifier accepts is the password: if the package then does not
decrypt, the file is `malformed`. Neither is ever `password_required`, which
no password could end.

The decrypted package never touches disk: the library itself decrypts into
memory. Its cost is measured at about 4.2 times the file's size in peak memory
(448 MiB over a 29 MiB baseline for a 100 MiB agile `.docx`; 4.3 times before
`_Kept`): the OLE container's encrypted stream read whole, the library's own
decryption buffers and the plain package. The plain bytes are taken from the
library's one `write` without a further copy (`_Kept`). It
stays inside the extraction child's memory limit; a `MemoryError` passes
through (`resource_limit`, a deferral, never a cut). Only `OOXMLFile` is used:
the legacy binary formats (`.doc`, `.xls`, `.ppt`) are not extracted here.

Key derivation repeats a hash `spinCount` times per candidate (twice, to
derive and to verify): the child beats its heartbeat before each candidate,
so a slow derivation is never taken for a stalled child, and an agile
`spinCount` past the format's own bound (10,000,000, [MS-OFFCRYPTO] 2.3.4.10)
is refused as `unsupported_encryption` rather than spun.

No password is logged, returned, kept or placed in an exception: a wrong one is
simply the next candidate's turn. The library itself logs the password and the
derived key at DEBUG ("standard" encryption); its loggers are silenced here,
at import, in every process that can decrypt (`_silence_library`).
"""

from __future__ import annotations

import errno
import io
import logging
from collections.abc import Iterable
from enum import StrEnum
from pathlib import Path
from typing import Final

from msoffcrypto import exceptions as office_errors  # type: ignore[import-untyped]
from msoffcrypto.format.ooxml import OOXMLFile  # type: ignore[import-untyped]

from my_pa.infrastructure.document_extraction import heartbeat

__all__ = ["MAX_SPIN_COUNT", "Refusal", "decrypt_legacy", "decrypt_ooxml"]

#: The encryption types a password opens (msoffcrypto's `OOXMLFile.type`).
_PASSWORD_TYPES = frozenset({"agile", "standard"})
#: [MS-OFFCRYPTO] 2.3.4.10: an agile `spinCount` "MUST NOT be greater than" this.
MAX_SPIN_COUNT: Final = 10_000_000
#: The library's logger tree (`msoffcrypto.format.*`, `msoffcrypto.method.*`).
_LIBRARY_LOGGER: Final = "msoffcrypto"


def _silence_library() -> None:
    """No record of the library's reaches any handler (module docstring).

    Its root logger is set past CRITICAL and stops propagating, so no child
    logger without a level of its own is enabled for anything and nothing it
    emits reaches the root's handlers; every child logger already created is
    disabled outright, so even one given its own level stays silent.
    """
    library = logging.getLogger(_LIBRARY_LOGGER)
    library.setLevel(logging.CRITICAL + 1)
    library.propagate = False
    for name, logger in list(logging.Logger.manager.loggerDict.items()):
        if name.startswith(_LIBRARY_LOGGER + ".") and isinstance(logger, logging.Logger):
            logger.disabled = True
            logger.propagate = False


_silence_library()


class Refusal(StrEnum):
    """Why no plain package came back (closed codes, never a password)."""

    #: An OLE file without `EncryptionInfo`: a legacy binary file, not encrypted OOXML.
    NOT_ENCRYPTED_OOXML = "not_encrypted_ooxml"
    #: An encryption no password opens here (`extensible`, unknown, or an agile
    #: `spinCount` past `MAX_SPIN_COUNT`).
    UNSUPPORTED = "unsupported"
    #: No candidate opened it (or there were none).
    NO_PASSWORD = "no_password"  # noqa: S105 - a refusal code, not a password
    #: The encryption records are unreadable, or a verified key does not decrypt.
    MALFORMED = "malformed"


class _Kept:
    """The library's one `write` of the plain package, kept without a copy."""

    data: bytes | None = None

    def write(self, data: bytes) -> int:
        self.data = data
        return len(data)


class _VerifiedButUndecryptableError(Exception):
    """A candidate the verifier accepted did not decrypt the package."""


class _UnusableKeyRecordsError(Exception):
    """Deriving or verifying a key failed other than on a wrong password."""

    def __init__(self, refusal: Refusal) -> None:
        super().__init__(refusal.value)
        self.refusal = refusal


#: What the key derivation raises for an algorithm, key size or hash named in
#: `EncryptionInfo` that it cannot use (`cryptography`'s `ValueError`, a
#: `KeyError` or `LookupError` from an unknown name, `NotImplementedError`, or
#: the library's own `DecryptionError`): unsupported, never a wrong password.
_UNUSABLE_RECORDS: Final = (
    office_errors.DecryptionError,
    ValueError,
    LookupError,
    NotImplementedError,
    TypeError,
)


def decrypt_ooxml(path: Path, passwords: Iterable[str]) -> bytes | Refusal:
    """The plain package's bytes, or why there are none (module docstring)."""
    # Again on every call, not only at import: a later logging configuration
    # (`logging.config.dictConfig` re-enables and re-propagates existing loggers)
    # must not let the library's DEBUG records, which carry the password and the
    # derived key, reach a handler.
    _silence_library()
    with path.open("rb") as handle:
        try:
            office = OOXMLFile(handle)
        except (MemoryError, RecursionError):
            raise
        except office_errors.FileFormatError:
            return Refusal.NOT_ENCRYPTED_OOXML
        except office_errors.DecryptionError:
            # Raised while reading `EncryptionInfo` only for an encryption the
            # library does not implement (extensible, an unknown version) or an
            # agile `spinCount` past the format's bound.
            return Refusal.UNSUPPORTED
        except Exception:
            return Refusal.MALFORMED
        if office.type not in _PASSWORD_TYPES:
            return Refusal.UNSUPPORTED
        if office.type == "agile" and not _plausible_spin(office):
            return Refusal.UNSUPPORTED
        for password in passwords:
            heartbeat.beat()  # key derivation is slow by design (module docstring)
            try:
                plain = _try(office, password)
            except _VerifiedButUndecryptableError:
                return Refusal.MALFORMED
            except _UnusableKeyRecordsError as error:
                return error.refusal
            if plain is not None:
                return plain
    return Refusal.NO_PASSWORD


def _plausible_spin(office: OOXMLFile) -> bool:
    spin = office.info.get("spinValue") if isinstance(office.info, dict) else None
    return isinstance(spin, int) and 0 <= spin <= MAX_SPIN_COUNT


def _try(office: OOXMLFile, password: str) -> bytes | None:
    """The plain package when `password` opens it, else `None` (no detail kept).

    Raises `_VerifiedButUndecryptableError` when the verifier accepted
    `password` but the package does not decrypt with it, and
    `_UnusableKeyRecordsError` when no key can be derived or verified at all
    (module docstring).
    """
    try:
        office.load_key(password=password, verify_password=True)
    except (MemoryError, RecursionError):
        raise
    except office_errors.InvalidKeyError:
        # A wrong password: the next candidate's turn. Nothing of the exception
        # is kept: its text could only ever be noise here.
        return None
    except _UNUSABLE_RECORDS:
        raise _UnusableKeyRecordsError(Refusal.UNSUPPORTED) from None
    except Exception:
        raise _UnusableKeyRecordsError(Refusal.MALFORMED) from None
    kept = _Kept()
    try:
        office.decrypt(kept)
    except (MemoryError, RecursionError):
        raise
    except Exception:
        raise _VerifiedButUndecryptableError from None
    if not isinstance(kept.data, bytes):
        raise _VerifiedButUndecryptableError
    return kept.data


# --- legacy binary Office (WP-PDI-25 part B) -------------------------------------------


def _raise_fault(error: Exception) -> None:
    """Raise a system error (the library decrypts through a temporary file): no verdict."""
    if isinstance(error, OSError) and error.errno not in (None, errno.EINVAL):
        raise error


def _legacy_class(kind: str) -> type:
    from msoffcrypto.format.doc97 import Doc97File  # type: ignore[import-untyped]
    from msoffcrypto.format.ppt97 import Ppt97File  # type: ignore[import-untyped]
    from msoffcrypto.format.xls97 import Xls97File  # type: ignore[import-untyped]

    classes: dict[str, type] = {"doc": Doc97File, "xls": Xls97File, "ppt": Ppt97File}
    return classes[kind]


#: What Excel encrypts a merely protected workbook with (documented, not a secret).
_EXCEL_DEFAULT: Final = "VelvetSweatshop"


def decrypt_legacy(path: Path, kind: str, passwords: Iterable[str]) -> bytes | Refusal | None:
    """A password-protected `.doc`/`.xls`/`.ppt` decrypted in memory; `None` if not encrypted.

    The same rules as `decrypt_ooxml`: each candidate is verified before use, a
    wrong one is the next one's turn, no password is kept, logged or raised;
    `Refusal.NO_PASSWORD` when none opens it, `UNSUPPORTED` for an encryption
    the library does not implement, `MALFORMED` for unreadable records. An
    `.xls` is first tried with Excel's own default password: a workbook that is
    only protected is encrypted with it, and Excel opens it without asking.
    """
    _silence_library()
    if kind == "xls":
        passwords = (_EXCEL_DEFAULT, *passwords)
    with path.open("rb") as handle:
        try:
            office = _legacy_class(kind)(handle)
            encrypted = bool(office.is_encrypted())
        except (MemoryError, RecursionError):
            raise
        except Exception as error:
            _raise_fault(error)
            # Not a document the library can parse: left to the converter, which
            # decides (a refusal there is `conversion_failed`).
            return None
        if not encrypted:
            return None
        for password in passwords:
            heartbeat.beat()
            try:
                plain = _try_legacy(office, password)
            except _VerifiedButUndecryptableError:
                return Refusal.MALFORMED
            except _UnusableKeyRecordsError as error:
                return error.refusal
            if plain is not None:
                return plain
    return Refusal.NO_PASSWORD


def _try_legacy(office: object, password: str) -> bytes | None:
    try:
        office.load_key(password=password)  # type: ignore[attr-defined]
    except (MemoryError, RecursionError):
        raise
    except office_errors.InvalidKeyError:
        return None
    except _UNUSABLE_RECORDS:
        raise _UnusableKeyRecordsError(Refusal.UNSUPPORTED) from None
    except Exception as error:
        _raise_fault(error)
        raise _UnusableKeyRecordsError(Refusal.MALFORMED) from None
    buffer = io.BytesIO()
    try:
        office.decrypt(buffer)  # type: ignore[attr-defined]
    except (MemoryError, RecursionError):
        raise
    except Exception as error:
        _raise_fault(error)
        raise _VerifiedButUndecryptableError from None
    return buffer.getvalue()
