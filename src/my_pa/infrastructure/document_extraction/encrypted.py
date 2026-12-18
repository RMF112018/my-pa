"""Decryption of a password-protected Office Open XML package, in memory (WP-PDI-22).

Office stores a password-protected `.docx`, `.xlsx` or `.pptx` as an OLE
compound file holding `EncryptionInfo` and the encrypted package (ECMA-376
"agile" or "standard" encryption). `decrypt_ooxml` tries the owner's candidate
passwords in turn with `msoffcrypto-tool` (the one module that imports it),
verifying each against the file's verifier before decrypting, and returns the
plain package's bytes for the unchanged OOXML path (`ooxml._Package`).

The decrypted package never touches disk: the library itself decrypts into
memory (`decrypt` writes the whole plain package into one buffer), so staging
it in scratch first would only add a copy. Its cost is about twice the file's
size, inside the extraction child's memory limit; a `MemoryError` passes
through (`resource_limit`, a deferral, never a cut). Only `OOXMLFile` is used:
the legacy binary formats (`.doc`, `.xls`, `.ppt`) are not extracted here.

No password is logged, returned, kept or placed in an exception: a wrong one is
simply the next candidate's turn.
"""

from __future__ import annotations

import io
from collections.abc import Iterable
from enum import StrEnum
from pathlib import Path

from msoffcrypto import exceptions as office_errors  # type: ignore[import-untyped]
from msoffcrypto.format.ooxml import OOXMLFile  # type: ignore[import-untyped]

__all__ = ["Refusal", "decrypt_ooxml"]

#: The encryption types a password opens (msoffcrypto's `OOXMLFile.type`).
_PASSWORD_TYPES = frozenset({"agile", "standard"})


class Refusal(StrEnum):
    """Why no plain package came back (closed codes, never a password)."""

    #: An OLE file without `EncryptionInfo`: a legacy binary file, not encrypted OOXML.
    NOT_ENCRYPTED_OOXML = "not_encrypted_ooxml"
    #: An encryption no password opens here (`extensible`, unknown).
    UNSUPPORTED = "unsupported"
    #: No candidate opened it (or there were none).
    NO_PASSWORD = "no_password"  # noqa: S105 - a refusal code, not a password
    #: The encryption records are unreadable.
    MALFORMED = "malformed"


def decrypt_ooxml(path: Path, passwords: Iterable[str]) -> bytes | Refusal:
    """The plain package's bytes, or why there are none (module docstring)."""
    with path.open("rb") as handle:
        try:
            office = OOXMLFile(handle)
        except (MemoryError, RecursionError):
            raise
        except office_errors.FileFormatError:
            return Refusal.NOT_ENCRYPTED_OOXML
        except Exception:
            return Refusal.MALFORMED
        if office.type not in _PASSWORD_TYPES:
            return Refusal.UNSUPPORTED
        for password in passwords:
            plain = _try(office, password)
            if plain is not None:
                return plain
    return Refusal.NO_PASSWORD


def _try(office: OOXMLFile, password: str) -> bytes | None:
    """The plain package when `password` opens it, else `None` (no detail kept)."""
    try:
        office.load_key(password=password, verify_password=True)
        out = io.BytesIO()
        office.decrypt(out)
    except (MemoryError, RecursionError):
        raise
    except Exception:
        # A wrong password (`InvalidKeyError`) or a package it does not decrypt.
        # Nothing of the exception is kept: its text could only ever be noise here.
        return None
    return out.getvalue()
