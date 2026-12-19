"""WP-PDI-22: encrypted documents are decrypted with the owner's passwords, or wait.

FAST tier. Every document is SYNTHETIC and built here at test time: OOXML
packages encrypted with `msoffcrypto-tool` (ECMA-376 agile), PDFs encrypted by
reportlab (the standard security handler), and a zip whose members carry the
zip format's own (ZipCrypto) encryption, written byte by byte below. Every
password is a fake made up for the test.

Covered: no password file, wrong passwords and an unusable (insecure) file all
leave the job `deferred` `password_required` with no counted failure and no
retry until the password set changes; the right password among several reads
exactly what the unencrypted document gives, marked `..._decrypted`; a change
of the file retries the job; no password reaches a log, a result or a job row.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import struct
import subprocess
import sys
import zipfile
import zlib
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any, Final

import olefile  # type: ignore[import-untyped]
import pytest
from msoffcrypto import exceptions as office_errors  # type: ignore[import-untyped]
from msoffcrypto.format import ooxml as library_ooxml  # type: ignore[import-untyped]
from msoffcrypto.format.ooxml import OOXMLFile  # type: ignore[import-untyped]
from msoffcrypto.method.ecma376_standard import (  # type: ignore[import-untyped]
    ECMA376Standard,
)

import my_pa
from my_pa.application.project_document_extraction import (
    ExtractionSettings,
    ProjectDocumentExtraction,
)
from my_pa.bootstrap.project_document_extraction import native_extractors
from my_pa.bootstrap.settings import Settings
from my_pa.domain.project_documents.extraction import (
    LEGACY_ENCRYPTED,
    PASSWORD_REQUIRED,
    UNSUPPORTED_ENCRYPTION,
    Candidate,
    ExtractionResult,
    JobKey,
    JobOutcome,
    JobRow,
    JobStatus,
    ObservedFile,
    PassAllowance,
    decrypted_method,
    due,
    select_extractor,
)
from my_pa.domain.project_documents.health import EXTRACTION_BLOCKING_REASONS
from my_pa.infrastructure.document_extraction import encrypted as encrypted_module
from my_pa.infrastructure.document_extraction import heartbeat
from my_pa.infrastructure.document_extraction.extractors import NativeExtractors
from my_pa.infrastructure.document_extraction.isolated import ChildLimits, IsolatedExtractors
from my_pa.infrastructure.document_extraction.passwords import PasswordFile
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from my_pa.infrastructure.document_extraction.tesseract import TesseractOcr
from tests.unit.test_project_document_extraction import (
    LIMITS,
    FakeOcr,
    docx,
    para,
    pdf_bytes,
    pptx,
    xlsx,
)
from tests.unit.test_project_document_resumable_extraction import (
    NOW,
    PRINCIPAL,
    PROJECT,
    THREE_PAGES,
    WIDTHS,
    MemoryStore,
    Passes,
    _unbounded,
    _version,
    scanned_pdf,
)

#: Fake passwords. The right one, wrong ones, and one with spaces at both ends.
RIGHT: Final = "Synthetic-Right-Pa55"
WRONG: Final = ("Synthetic-Wrong-1", "Synthetic-Wrong-2")
SPACED: Final = "  synthetic spaced pass  "
ALL_FAKE: Final = (RIGHT, *WRONG, SPACED)

_CONTENT_TYPES: Final = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>'
)


# --- synthetic encrypted documents ---------------------------------------------------------


def _typed(data: bytes) -> bytes:
    """The package with a `[Content_Types].xml` (msoffcrypto encrypts only OOXML)."""
    out = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(data)) as source,
        zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target,
    ):
        target.writestr("[Content_Types].xml", _CONTENT_TYPES)
        for info in source.infolist():
            target.writestr(info.filename, source.read(info))
    return out.getvalue()


def office_encrypted(plain: bytes, password: str) -> bytes:
    """`plain` as Office stores a password-protected package (OLE, ECMA-376 agile)."""
    out = io.BytesIO()
    OOXMLFile(io.BytesIO(plain)).encrypt(password, out)
    return out.getvalue()


def _crc_update(crc: int, byte: int) -> int:
    """One byte of the raw CRC-32 update the ZipCrypto keys use."""
    return zlib.crc32(bytes([byte]), crc ^ 0xFFFFFFFF) ^ 0xFFFFFFFF


class _ZipCrypto:
    """The PKWARE traditional stream cipher (APPNOTE 6.1), encrypt side."""

    def __init__(self, password: bytes) -> None:
        self.keys = [0x12345678, 0x23456789, 0x34567890]
        for byte in password:
            self._update(byte)

    def _update(self, byte: int) -> None:
        k0, k1, k2 = self.keys
        k0 = _crc_update(k0, byte)
        k1 = ((k1 + (k0 & 0xFF)) * 134775813 + 1) & 0xFFFFFFFF
        k2 = _crc_update(k2, k1 >> 24)
        self.keys = [k0, k1, k2]

    def encrypt(self, data: bytes) -> bytes:
        out = bytearray()
        for byte in data:
            temp = (self.keys[2] | 2) & 0xFFFF
            out.append(byte ^ (((temp * (temp ^ 1)) >> 8) & 0xFF))
            self._update(byte)
        return bytes(out)


def zipcrypto_package(
    plain: bytes,
    password: str,
    *,
    extra: Sequence[tuple[str, bytes]] = (),
    passwords: Mapping[str, str] | None = None,
    unencrypted: Sequence[str] = (),
) -> bytes:
    """`plain`'s members (and `extra`) re-stored, each encrypted with ZipCrypto
    under `password`, or the member's own in `passwords`; those named in
    `unencrypted` stored plain."""
    with zipfile.ZipFile(io.BytesIO(plain)) as source:
        members = [(info.filename, source.read(info)) for info in source.infolist()]
    members.extend(extra)
    local, central = bytearray(), bytearray()
    for name, data in members:
        crc = zlib.crc32(data)
        # Eleven bytes of its own per member (random in a real archive: with one
        # shared prefix, a password passing one member's check passes them all),
        # then the check byte, the CRC's high byte.
        header = hashlib.sha256(name.encode()).digest()[:11] + bytes([crc >> 24])
        secret = (passwords or {}).get(name, password)
        locked = name not in unencrypted
        body = _ZipCrypto(secret.encode()).encrypt(header + data) if locked else data
        encoded = name.encode()
        fields = (20, int(locked), 0, 0, 0x21, crc, len(body), len(data), len(encoded), 0)
        central += struct.pack("<4s2H", b"PK\x01\x02", 20, 20)
        central += struct.pack("<4H3I2H", *fields[1:5], *fields[5:8], len(encoded), 0)
        central += struct.pack("<3H2I", 0, 0, 0, 0, len(local)) + encoded
        local += struct.pack("<4sH", b"PK\x03\x04", fields[0])
        local += struct.pack("<4H3I2H", *fields[1:5], *fields[5:8], len(encoded), 0)
        local += encoded + body
    end = struct.pack(
        "<4s4H2IH", b"PK\x05\x06", 0, 0, len(members), len(members), len(central), len(local), 0
    )
    return bytes(local + central + end)


def write_passwords(directory: Path, lines: Sequence[str], *, mode: int = 0o600) -> Path:
    """A password file of `lines` (comments and blanks included as given)."""
    directory.mkdir(mode=0o700, exist_ok=True)
    path = directory / "passwords.txt"
    path.write_text("".join(f"{line}\r\n" for line in lines), encoding="utf-8")
    path.chmod(mode)
    return path


def _extract(
    tmp_path: Path, name: str, data: bytes, passwords: PasswordFile | None
) -> ExtractionResult:
    path = tmp_path / name
    path.write_bytes(data)
    extractor, _ = select_extractor(name)
    native = NativeExtractors(
        ocr=FakeOcr(available=False),
        scratch=ProtectedScratch(tmp_path / "scratch"),
        passwords=passwords,
    )
    return native.extract(
        path, extractor.extractor_id, LIMITS, PassAllowance(pages=1000, ocr_pages=1000)
    )


def _plain_documents() -> dict[str, bytes]:
    return {
        "Estimate.xlsx": _typed(
            xlsx(
                '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1"><v>1250.5</v></c></row>',
                shared=["Synthetic line item"],
            )
        ),
        "Scope.docx": _typed(docx(para("Synthetic scope paragraph") + para("Exclusions"))),
        "Deck.pptx": _typed(pptx([("Synthetic slide", "Synthetic notes")])),
    }


# --- the password file -----------------------------------------------------------------------


def test_the_file_lists_candidates_in_order_skipping_comments_and_blanks(tmp_path: Path) -> None:
    path = write_passwords(tmp_path / "pw", ["# a comment", "", WRONG[0], SPACED, WRONG[0], RIGHT])
    assert PasswordFile(path).candidates() == (WRONG[0], SPACED, RIGHT)
    assert PasswordFile(tmp_path / "absent.txt").candidates() == ()


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o660, 0o644])
def test_an_insecure_file_is_ignored_with_one_warning(
    tmp_path: Path, mode: int, caplog: pytest.LogCaptureFixture
) -> None:
    path = write_passwords(tmp_path / f"pw{mode:o}", [RIGHT], mode=mode)
    caplog.set_level(logging.DEBUG)
    passwords = PasswordFile(path)
    assert passwords.candidates() == ()
    assert passwords.fingerprint() is None
    warnings = [r for r in caplog.records if "pdi_password_file_refused" in r.getMessage()]
    assert len(warnings) == 1
    assert "group_or_other_access" in warnings[0].getMessage()
    assert RIGHT not in caplog.text
    # And an encrypted document then waits as with no file at all.
    plain = _plain_documents()["Estimate.xlsx"]
    result = _extract(tmp_path, "a.xlsx", office_encrypted(plain, RIGHT), passwords)
    assert (result.status, result.reason) == (JobStatus.DEFERRED, PASSWORD_REQUIRED)


def test_a_symlink_or_a_directory_is_ignored(tmp_path: Path) -> None:
    real = write_passwords(tmp_path / "pw", [RIGHT])
    link = tmp_path / "link.txt"
    link.symlink_to(real)
    assert PasswordFile(link).candidates() == ()
    assert PasswordFile(link).fingerprint() is None
    assert PasswordFile(tmp_path / "pw").candidates() == ()


def test_the_fingerprint_follows_the_file_never_its_content(tmp_path: Path) -> None:
    path = write_passwords(tmp_path / "pw", [WRONG[0]])
    first = PasswordFile(path).fingerprint()
    assert first is not None
    assert len(first) == 16
    assert int(first, 16) >= 0
    assert PasswordFile(path).fingerprint() == first
    for secret in (WRONG[0], RIGHT):
        assert hashlib.sha256(secret.encode()).hexdigest()[:16] != first
    write_passwords(tmp_path / "pw", [WRONG[0], RIGHT])
    assert PasswordFile(path).fingerprint() not in (None, first)


# --- the extractors --------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["Estimate.xlsx", "Scope.docx", "Deck.pptx"])
def test_without_a_password_file_an_encrypted_package_waits(tmp_path: Path, name: str) -> None:
    data = office_encrypted(_plain_documents()[name], RIGHT)
    result = _extract(tmp_path, name, data, None)
    assert (result.status, result.reason, result.units) == (
        JobStatus.DEFERRED,
        PASSWORD_REQUIRED,
        (),
    )


@pytest.mark.parametrize("name", ["Estimate.xlsx", "Scope.docx", "Deck.pptx"])
def test_wrong_passwords_leave_an_encrypted_package_waiting(tmp_path: Path, name: str) -> None:
    passwords = PasswordFile(write_passwords(tmp_path / "pw", list(WRONG)))
    result = _extract(tmp_path, name, office_encrypted(_plain_documents()[name], RIGHT), passwords)
    assert (result.status, result.reason) == (JobStatus.DEFERRED, PASSWORD_REQUIRED)


@pytest.mark.parametrize("name", ["Estimate.xlsx", "Scope.docx", "Deck.pptx"])
@pytest.mark.parametrize("secret", [RIGHT, SPACED])
def test_the_right_password_among_several_reads_what_the_plain_package_gives(
    tmp_path: Path, name: str, secret: str
) -> None:
    plain = _plain_documents()[name]
    expected = _extract(tmp_path, name, plain, None)
    assert expected.status is JobStatus.STAGED
    lines = ["# fake passwords", *WRONG, secret]
    passwords = PasswordFile(write_passwords(tmp_path / "pw", lines))
    result = _extract(tmp_path, name, office_encrypted(plain, secret), passwords)
    assert result.status is JobStatus.STAGED
    assert [(u.locator, u.text) for u in result.units] == [
        (u.locator, u.text) for u in expected.units
    ]
    assert [u.method for u in result.units] == [decrypted_method(u.method) for u in expected.units]
    assert all(u.method.endswith("_decrypted") for u in result.units)
    assert replace(result, units=()) == replace(expected, units=())


def test_an_encrypted_pdf_opens_with_the_right_password_only(tmp_path: Path) -> None:
    pages: list[str | None] = ["Synthetic secret page one", "Synthetic secret page two"]
    expected = _extract(tmp_path, "plain.pdf", pdf_bytes(pages), None)
    locked = pdf_bytes(pages, encrypt=RIGHT)
    waiting = (JobStatus.DEFERRED, PASSWORD_REQUIRED)
    unread = _extract(tmp_path, "a.pdf", locked, None)
    assert (unread.status, unread.reason) == waiting
    wrong = PasswordFile(write_passwords(tmp_path / "w", list(WRONG)))
    unread = _extract(tmp_path, "b.pdf", locked, wrong)
    assert (unread.status, unread.reason) == waiting
    right = PasswordFile(write_passwords(tmp_path / "r", [*WRONG, RIGHT]))
    result = _extract(tmp_path, "c.pdf", locked, right)
    assert result.status is JobStatus.STAGED
    assert [(u.locator, u.text) for u in result.units] == [
        (u.locator, u.text) for u in expected.units
    ]
    assert {u.method for u in result.units} == {"pdf_text_layer_decrypted"}


def test_a_zipcrypto_package_is_read_with_its_password(tmp_path: Path) -> None:
    plain = _plain_documents()["Scope.docx"]
    expected = _extract(tmp_path, "plain.docx", plain, None)
    locked = zipcrypto_package(plain, RIGHT)
    with zipfile.ZipFile(io.BytesIO(locked)) as archive:
        assert all(info.flag_bits & 0x1 for info in archive.infolist())
        assert archive.read("word/document.xml", pwd=RIGHT.encode()).startswith(b"<?xml")
    unread = _extract(tmp_path, "a.docx", locked, None)
    assert (unread.status, unread.reason) == (JobStatus.DEFERRED, PASSWORD_REQUIRED)
    passwords = PasswordFile(write_passwords(tmp_path / "pw", [*WRONG, RIGHT]))
    result = _extract(tmp_path, "b.docx", locked, passwords)
    assert result.status is JobStatus.STAGED
    assert [(u.locator, u.text) for u in result.units] == [
        (u.locator, u.text) for u in expected.units
    ]
    assert {u.method for u in result.units} == {"ooxml_wordprocessing_decrypted"}


def test_an_ole_file_that_is_not_encrypted_ooxml_is_a_legacy_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_encryption_info(_self: object, _handle: object) -> None:
        raise office_errors.FileFormatError("no EncryptionInfo")

    data = office_encrypted(_plain_documents()["Estimate.xlsx"], RIGHT)
    monkeypatch.setattr(OOXMLFile, "__init__", no_encryption_info)
    result = _extract(tmp_path, "a.xlsx", data, None)
    assert (result.status, result.reason) == (JobStatus.UNSUPPORTED, "legacy_binary_format")


def test_no_password_reaches_a_log_or_a_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A library that quotes the password it was given in its error is still silent here."""
    original = OOXMLFile.load_key

    def quoting(self: Any, password: str | None = None, **kwargs: Any) -> None:  # noqa: ANN401
        if password != RIGHT:
            raise office_errors.InvalidKeyError(f"wrong password {password!r}")
        original(self, password=password, **kwargs)

    monkeypatch.setattr(OOXMLFile, "load_key", quoting)
    caplog.set_level(logging.DEBUG)
    plain = _plain_documents()["Estimate.xlsx"]
    passwords = PasswordFile(write_passwords(tmp_path / "pw", [*WRONG, SPACED]))
    waiting = _extract(tmp_path, "a.xlsx", office_encrypted(plain, RIGHT), passwords)
    assert (waiting.status, waiting.reason) == (JobStatus.DEFERRED, PASSWORD_REQUIRED)
    passwords = PasswordFile(write_passwords(tmp_path / "pw2", [*WRONG, RIGHT]))
    read = _extract(tmp_path, "b.xlsx", office_encrypted(plain, RIGHT), passwords)
    assert read.status is JobStatus.STAGED
    for secret in ALL_FAKE:
        assert secret not in caplog.text
        assert secret not in repr(waiting)
        assert secret not in repr(read)


def test_the_child_reads_the_password_file_itself(tmp_path: Path) -> None:
    """The request carries the file's path, never a password; the child decrypts."""
    scratch = ProtectedScratch(tmp_path / "s")
    scratch.prepare()
    path_file = write_passwords(tmp_path / "pw", [*WRONG, RIGHT])
    isolated = IsolatedExtractors(
        ocr=TesseractOcr("definitely-not-a-real-ocr-binary", timeout_seconds=5.0),
        tesseract="definitely-not-a-real-ocr-binary",
        ocr_timeout_seconds=5.0,
        scratch=scratch,
        child=ChildLimits(seconds=60.0),
        password_file=path_file,
    )
    sent: list[bytes] = []
    spawn = isolated._spawn

    def recording(request: bytes) -> Any:  # noqa: ANN401
        sent.append(request)
        return spawn(request)

    isolated._spawn = recording  # type: ignore[method-assign]
    capture = tmp_path / "s" / "capture-a.xlsx"
    capture.write_bytes(office_encrypted(_plain_documents()["Estimate.xlsx"], RIGHT))
    result = isolated.extract(capture, "xlsx", LIMITS, PassAllowance(10, 10))
    assert result.status is JobStatus.STAGED
    assert {u.method for u in result.units} == {"ooxml_spreadsheet_cached_values_decrypted"}
    assert sent
    assert str(path_file).encode() in sent[0]
    assert all(secret.encode() not in sent[0] for secret in ALL_FAKE)


def test_the_setting_reaches_the_child_runner(tmp_path: Path) -> None:
    path = write_passwords(tmp_path / "pw", [RIGHT])
    scratch = ProtectedScratch(tmp_path / "s")
    database = "postgresql+psycopg://user@db.invalid/my_pa"
    configured = Settings(database_url=database, pdi_extraction_password_file=str(path))
    assert native_extractors(configured, scratch)._password_file == path
    unset = Settings(database_url=database)
    assert unset.pdi_extraction_password_file is None
    assert native_extractors(unset, scratch)._password_file is None


# --- the job: waiting, retried on change, never counted ---------------------------------------


def test_a_password_required_job_is_due_only_when_the_set_changes() -> None:
    def waits(now_set: str | None, tried: str | None) -> bool:
        return due(
            JobStatus.DEFERRED,
            None,
            PASSWORD_REQUIRED,
            now=NOW,
            ocr_available=True,
            password_set=now_set,
            tried_password_set=tried,
        )

    assert waits(None, None) is False
    assert waits(None, "a" * 16) is False
    assert waits("a" * 16, "a" * 16) is False
    assert waits("b" * 16, "a" * 16) is True
    assert waits("a" * 16, None) is True
    assert PASSWORD_REQUIRED in EXTRACTION_BLOCKING_REASONS


class PasswordStore(MemoryStore):
    """The in-memory store, also keeping the tried password set (as the SQL store)."""

    def jobs(self, principal_id: str, profiles: Sequence[tuple[str, str]]) -> dict[JobKey, JobRow]:
        return {
            key: replace(row, password_set=self.rows[key].get("password_set"))
            for key, row in super().jobs(principal_id, profiles).items()
        }

    def finish(
        self, principal_id: str, key: JobKey, source: Candidate | None, outcome: JobOutcome
    ) -> None:
        super().finish(principal_id, key, source, outcome)
        self.rows[key]["password_set"] = outcome.password_set


class Library:
    """One synthetic encrypted workbook, the in-memory store and a service per pass."""

    def __init__(self, tmp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.passes = Passes(tmp, monkeypatch, store=PasswordStore())
        self.tmp = tmp
        self.password_file = tmp / "pw" / "passwords.txt"
        self.plain = _plain_documents()["Estimate.xlsx"]
        data = office_encrypted(self.plain, RIGHT)
        path = "Estimates/Conceptual Estimate.xlsx"
        version = _version(path)
        self.passes.workspace.files[path] = (data, version)
        sha = hashlib.sha256(data).hexdigest()
        self.passes.store.observed.append(
            ObservedFile(
                PROJECT, "drv_synthetic", "work", path, version, len(data), sha, NOW, True, True
            )
        )
        self.key: JobKey = (PROJECT, sha, "xlsx", "pdi-xlsx-v1")

    def run(self, *, configured: bool = True) -> dict[str, int]:
        @contextmanager
        def session() -> Iterator[MemoryStore]:
            yield self.passes.store

        scratch = ProtectedScratch(self.tmp / "s")
        passwords = PasswordFile(self.password_file) if configured else None
        service = ProjectDocumentExtraction(
            stores=lambda _workspace: self.passes.workspace,  # type: ignore[arg-type,return-value]
            sessions=session,
            extractors=NativeExtractors(
                ocr=FakeOcr(available=False), scratch=scratch, passwords=passwords
            ),
            scratch=scratch,
            settings=ExtractionSettings(),
            clock=lambda: self.passes.now,
            password_set=None if passwords is None else passwords.fingerprint,
        )
        self.passes.now += timedelta(hours=1)
        return dict(service.run(PRINCIPAL).counts)

    @property
    def row(self) -> dict[str, Any]:
        return self.passes.store.rows[self.key]


@pytest.fixture
def library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Library:
    return Library(tmp_path, monkeypatch)


def test_with_no_password_file_the_job_waits_uncounted(library: Library) -> None:
    library.run(configured=False)
    row = library.row
    assert (row["status"], row["reason"]) == ("deferred", PASSWORD_REQUIRED)
    assert (row["attempts"], row["failures"], row["next_attempt_at"]) == (1, 0, None)
    assert row["password_set"] is None
    for _ in range(3):
        counts = library.run(configured=False)
        assert counts.get("waiting_for_password") == 1
    assert (library.row["attempts"], library.row["failures"]) == (1, 0)
    # Configured but absent: still waiting, never attempted again.
    library.run()
    assert library.row["attempts"] == 1


def test_wrong_passwords_wait_until_the_file_changes_then_it_is_read(
    library: Library, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    write_passwords(library.password_file.parent, list(WRONG))
    library.run()
    row = library.row
    assert (row["status"], row["reason"], row["failures"]) == ("deferred", PASSWORD_REQUIRED, 0)
    tried = row["password_set"]
    assert tried == PasswordFile(library.password_file).fingerprint()
    for _ in range(3):
        assert library.run().get("waiting_for_password") == 1
    assert (library.row["attempts"], library.row["failures"]) == (1, 0)
    # The owner adds the right password: the file changes, the job is tried again.
    write_passwords(library.password_file.parent, [*WRONG, "# the estimate", RIGHT])
    assert PasswordFile(library.password_file).fingerprint() != tried
    library.run()
    row = library.row
    assert (row["status"], row["reason"], row["failures"]) == ("staged", None, 0)
    assert row["attempts"] == 2
    expected = NativeExtractors(
        ocr=FakeOcr(available=False), scratch=ProtectedScratch(library.tmp / "x")
    )
    plain = library.tmp / "plain.xlsx"
    plain.write_bytes(library.plain)
    units = expected.extract(plain, "xlsx", LIMITS, PassAllowance(10, 10)).units
    assert [text for _locator, text in row["passages"]] == [u.text for u in units]
    # Never a password in a log line or a job row.
    for secret in ALL_FAKE:
        assert secret not in caplog.text
        assert secret not in repr(library.passes.store.rows)


def test_an_insecure_password_file_is_a_waiting_job_and_one_warning(
    library: Library, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    write_passwords(library.password_file.parent, [RIGHT], mode=0o644)
    library.run()
    library.run()
    row = library.row
    assert (row["status"], row["reason"], row["attempts"]) == ("deferred", PASSWORD_REQUIRED, 1)
    refused = [r for r in caplog.records if "pdi_password_file_refused" in r.getMessage()]
    assert len(refused) == 1
    assert RIGHT not in caplog.text
    # Made private, it is used at the next pass.
    library.password_file.chmod(0o600)
    library.run()
    assert library.row["status"] == "staged"


# --- review corrective (WP-PDI-22): the deploy race ---------------------------------------


def test_a_legacy_encrypted_refusal_is_always_due() -> None:
    def picked(status: JobStatus, reason: str) -> bool:
        return due(status, None, reason, now=NOW, ocr_available=True)

    assert picked(JobStatus.UNSUPPORTED, LEGACY_ENCRYPTED) is True
    assert picked(JobStatus.UNSUPPORTED, UNSUPPORTED_ENCRYPTION) is False
    assert picked(JobStatus.UNSUPPORTED, "legacy_binary_format") is False


def test_an_old_code_pass_racing_the_deploy_is_undone(library: Library) -> None:
    """Migrated, then settled `unsupported`/`encrypted` again by an old container:
    the new code still reads it -- with the right password, staged."""
    library.run(configured=False)
    library.row.update(status="unsupported", reason=LEGACY_ENCRYPTED, password_set=None)
    write_passwords(library.password_file.parent, [*WRONG, RIGHT])
    library.run()
    row = library.row
    assert (row["status"], row["reason"], row["failures"]) == ("staged", None, 0)


def test_an_old_code_refusal_waits_for_a_password_when_none_opens_it(library: Library) -> None:
    library.run(configured=False)
    library.row.update(status="unsupported", reason=LEGACY_ENCRYPTED, password_set=None)
    library.run(configured=False)
    assert (library.row["status"], library.row["reason"]) == ("deferred", PASSWORD_REQUIRED)


# --- review corrective: the library's own logging -------------------------------------------


def test_a_later_logging_reconfiguration_cannot_unsilence_the_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A logging configuration applied after import (as `dictConfig` does to
    existing loggers: enabled, propagating, level reset) must not let the
    library's DEBUG records through; the silence is reapplied on every call."""
    caplog.set_level(logging.DEBUG)
    names = [n for n in logging.Logger.manager.loggerDict if n.startswith("msoffcrypto")]
    saved = {
        n: (lg.level, lg.propagate, lg.disabled)
        for n in names
        if isinstance(lg := logging.getLogger(n), logging.Logger)
    }
    standard = logging.getLogger("msoffcrypto.method.ecma376_standard")
    original = OOXMLFile.load_key

    def standard_derivation(self: Any, password: str | None = None, **kwargs: Any) -> None:  # noqa: ANN401
        key = ECMA376Standard.makekey_from_password(
            password, 0x660E, 0x8004, 0x18, 128, 16, b"\x01" * 16
        )
        ECMA376Standard.verifykey(key, b"\x00" * 16, b"\x00" * 32)
        original(self, password=password, **kwargs)

    try:
        for name in [*names, "msoffcrypto.method.ecma376_standard"]:
            reset = logging.getLogger(name)
            reset.setLevel(logging.NOTSET)
            reset.propagate = True
            reset.disabled = False
        standard.setLevel(logging.DEBUG)
        monkeypatch.setattr(OOXMLFile, "load_key", standard_derivation)
        plain = _plain_documents()["Estimate.xlsx"]
        passwords = PasswordFile(write_passwords(tmp_path / "pw", [*WRONG, RIGHT]))
        read = _extract(tmp_path, "a.xlsx", office_encrypted(plain, RIGHT), passwords)
    finally:
        for name, (level, propagate, disabled) in saved.items():
            restored = logging.getLogger(name)
            restored.setLevel(level)
            restored.propagate = propagate
            restored.disabled = disabled
    assert read.status is JobStatus.STAGED
    assert not [r for r in caplog.records if r.name.startswith("msoffcrypto")]
    for secret in ALL_FAKE:
        assert secret not in caplog.text


def test_the_library_never_logs_a_password_or_a_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """msoffcrypto logs the password and the derived key at DEBUG for "standard"
    encryption; with the root at DEBUG and the library's module given DEBUG
    itself, nothing of it reaches a handler."""
    caplog.set_level(logging.DEBUG)
    standard = logging.getLogger("msoffcrypto.method.ecma376_standard")
    previous = standard.level
    standard.setLevel(logging.DEBUG)
    original = OOXMLFile.load_key

    def standard_derivation(self: Any, password: str | None = None, **kwargs: Any) -> None:  # noqa: ANN401
        # The real "standard" derivation and verification, as for a standard file.
        key = ECMA376Standard.makekey_from_password(
            password, 0x660E, 0x8004, 0x18, 128, 16, b"\x01" * 16
        )
        ECMA376Standard.verifykey(key, b"\x00" * 16, b"\x00" * 32)
        original(self, password=password, **kwargs)

    try:
        monkeypatch.setattr(OOXMLFile, "load_key", standard_derivation)
        plain = _plain_documents()["Estimate.xlsx"]
        passwords = PasswordFile(write_passwords(tmp_path / "pw", [*WRONG, RIGHT]))
        read = _extract(tmp_path, "a.xlsx", office_encrypted(plain, RIGHT), passwords)
    finally:
        standard.setLevel(previous)
    assert read.status is JobStatus.STAGED
    assert not [r for r in caplog.records if r.name.startswith("msoffcrypto")]
    for secret in ALL_FAKE:
        assert secret not in caplog.text


def test_a_fresh_child_process_is_silent_too() -> None:
    """The child imports the extractors (and so `encrypted`) before any decryption."""
    script = (
        "import logging, sys\n"
        "logging.basicConfig(level=logging.DEBUG, stream=sys.stderr)\n"
        # What the child imports to extract (`child._run`), before any decryption.
        "import my_pa.infrastructure.document_extraction.extractors\n"
        "from msoffcrypto.method.ecma376_standard import ECMA376Standard as S\n"
        f"S.makekey_from_password({RIGHT!r}, 0x660E, 0x8004, 0x18, 128, 16, bytes(16))\n"
        "print('derived', file=sys.stderr)\n"
    )
    environment = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(Path(my_pa.__file__).parents[1]), *sys.path]),
    }
    done = subprocess.run(  # noqa: S603 - this interpreter, a fixed script
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
        env=environment,
        check=True,
    )
    assert "derived" in done.stderr
    assert RIGHT not in done.stderr
    assert "msoffcrypto" not in done.stderr


# --- review corrective: a verified key that does not decrypt -------------------------------


def test_a_verified_password_that_does_not_decrypt_is_malformed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tried: list[str] = []
    original = OOXMLFile.load_key

    def counting(self: Any, password: str | None = None, **kwargs: Any) -> None:  # noqa: ANN401
        tried.append(str(password))
        original(self, password=password, **kwargs)

    def broken(_self: Any, _out: Any, **_kwargs: Any) -> None:  # noqa: ANN401
        raise office_errors.InvalidKeyError("The file could not be decrypted")

    monkeypatch.setattr(OOXMLFile, "load_key", counting)
    monkeypatch.setattr(OOXMLFile, "decrypt", broken)
    passwords = PasswordFile(write_passwords(tmp_path / "pw", [RIGHT, *WRONG]))
    data = office_encrypted(_plain_documents()["Scope.docx"], RIGHT)
    result = _extract(tmp_path, "a.docx", data, passwords)
    assert (result.status, result.reason) == (JobStatus.FAILED, "malformed")
    assert tried == [RIGHT]  # the verified password ends the search


# --- review corrective: ZipCrypto members ---------------------------------------------------


def _passes_check(package: bytes, member: str, candidate: str) -> bool:
    """Whether `candidate` passes the one-byte check of `member` (zipfile's own)."""
    with zipfile.ZipFile(io.BytesIO(package)) as archive:
        try:
            archive.open(member, pwd=candidate.encode()).close()
        except RuntimeError:
            return False
    return True


def test_an_empty_encrypted_member_never_proves_a_password(tmp_path: Path) -> None:
    plain = _plain_documents()["Scope.docx"]
    expected = _extract(tmp_path, "plain.docx", plain, None)
    package = zipcrypto_package(plain, RIGHT, extra=[("docProps/empty.xml", b"")])
    # A wrong candidate the empty member's check passes (1 in 256), found here.
    fooled = next(
        candidate
        for candidate in (f"Synthetic-Wrong-{n}" for n in range(20_000))
        if _passes_check(package, "docProps/empty.xml", candidate)
        and not _passes_check(package, "word/document.xml", candidate)
    )
    passwords = PasswordFile(write_passwords(tmp_path / "pw", [fooled, RIGHT]))
    result = _extract(tmp_path, "a.docx", package, passwords)
    assert result.status is JobStatus.STAGED
    assert [u.text for u in result.units] == [u.text for u in expected.units]


def test_a_member_under_another_password_waits_rather_than_fails(tmp_path: Path) -> None:
    plain = _plain_documents()["Scope.docx"]
    other = next(
        candidate
        for candidate in (f"Synthetic-Other-{n}" for n in range(20_000))
        if not _passes_check(
            zipcrypto_package(plain, RIGHT, passwords={"word/document.xml": candidate}),
            "word/document.xml",
            RIGHT,
        )
    )
    package = zipcrypto_package(plain, RIGHT, passwords={"word/document.xml": other})
    passwords = PasswordFile(write_passwords(tmp_path / "pw", [RIGHT]))
    result = _extract(tmp_path, "a.docx", package, passwords)
    assert (result.status, result.reason) == (JobStatus.DEFERRED, PASSWORD_REQUIRED)


# --- review corrective: slow key derivation ------------------------------------------------


class _Beats:
    def __init__(self) -> None:
        self.count = 0

    def beat(self) -> None:
        self.count += 1


@pytest.fixture
def beats(monkeypatch: pytest.MonkeyPatch) -> _Beats:
    recorder = _Beats()
    monkeypatch.setattr(heartbeat, "beat", recorder.beat)
    return recorder


def test_every_office_candidate_beats_the_heartbeat(tmp_path: Path, beats: _Beats) -> None:
    path = tmp_path / "a.xlsx"
    path.write_bytes(office_encrypted(_plain_documents()["Estimate.xlsx"], RIGHT))
    plain = encrypted_module.decrypt_ooxml(path, [*WRONG, RIGHT])
    assert isinstance(plain, bytes)
    assert beats.count == 3


@pytest.mark.parametrize("kind", ["pdf", "docx"])
def test_every_pdf_and_zip_candidate_beats_the_heartbeat(
    tmp_path: Path, beats: _Beats, kind: str
) -> None:
    """Two wrong candidates ahead of the right one: exactly two more beats."""
    if kind == "pdf":
        locked = pdf_bytes(["Synthetic secret page one"], encrypt=RIGHT)
    else:
        locked = zipcrypto_package(_plain_documents()["Scope.docx"], RIGHT)
    counted = []
    for name, lines in (("one", [RIGHT]), ("three", [*WRONG, RIGHT])):
        beats.count = 0
        passwords = PasswordFile(write_passwords(tmp_path / name, lines))
        result = _extract(tmp_path, f"{name}.{kind}", locked, passwords)
        assert result.status is JobStatus.STAGED
        counted.append(beats.count)
    assert counted[1] - counted[0] == len(WRONG)


def _with_spin_count(data: bytes, spin: int, tmp_path: Path) -> bytes:
    """The agile file with its `spinCount` rewritten in place (same stream size)."""
    path = tmp_path / "spin.bin"
    path.write_bytes(data)
    with olefile.OleFileIO(str(path), write_mode=True) as ole:
        info = ole.openstream("EncryptionInfo").read()
        old = b'spinCount="100000"'
        new = f'spinCount="{spin}"'.encode()
        declaration = b' standalone="yes"?>'
        padding = len(old) + len(declaration) - len(new) - len(b"?>")
        assert padding >= 0 and old in info and declaration in info
        changed = info.replace(old, new).replace(declaration, b" " * padding + b"?>")
        assert len(changed) == len(info)
        ole.write_stream("EncryptionInfo", changed)
    return path.read_bytes()


def test_an_implausible_spin_count_is_unsupported_encryption(tmp_path: Path) -> None:
    data = office_encrypted(_plain_documents()["Estimate.xlsx"], RIGHT)
    spun = _with_spin_count(data, 20_000_000, tmp_path)
    passwords = PasswordFile(write_passwords(tmp_path / "pw", [RIGHT]))
    result = _extract(tmp_path, "a.xlsx", spun, passwords)
    assert (result.status, result.reason) == (JobStatus.UNSUPPORTED, UNSUPPORTED_ENCRYPTION)


def test_the_spin_bound_holds_whatever_the_library_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A library version that parsed past the bound would still not be asked to spin."""
    real = library_ooxml._parseinfo

    def unchecked(stream: Any) -> Any:  # noqa: ANN401
        kind, info = real(stream)
        return kind, {**info, "spinValue": encrypted_module.MAX_SPIN_COUNT + 1}

    def never(*_args: Any, **_kwargs: Any) -> None:  # noqa: ANN401
        raise AssertionError("a key was derived past the spin bound")

    monkeypatch.setattr(library_ooxml, "_parseinfo", unchecked)
    monkeypatch.setattr(OOXMLFile, "load_key", never)
    passwords = PasswordFile(write_passwords(tmp_path / "pw", [RIGHT]))
    data = office_encrypted(_plain_documents()["Estimate.xlsx"], RIGHT)
    result = _extract(tmp_path, "a.xlsx", data, passwords)
    assert (result.status, result.reason) == (JobStatus.UNSUPPORTED, UNSUPPORTED_ENCRYPTION)


# --- review corrective: settings ------------------------------------------------------------


@pytest.mark.parametrize("value", ["", "   "])
def test_an_empty_password_file_setting_is_unset(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = "postgresql+psycopg://user@db.invalid/my_pa"
    assert Settings(database_url=database, pdi_extraction_password_file=value) == Settings(
        database_url=database
    )
    monkeypatch.setenv("MY_PA_PDI_EXTRACTION_PASSWORD_FILE", value)
    assert Settings(database_url=database).pdi_extraction_password_file is None


# --- review corrective: an encrypted PDF across windows and children ------------------------


def test_an_encrypted_scan_is_read_across_resumable_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    passes = Passes(tmp_path, monkeypatch, store=PasswordStore())
    key = passes.add("A/locked-scan.pdf", scanned_pdf(WIDTHS, encrypt=RIGHT))
    password_file = write_passwords(tmp_path / "pw", [*WRONG, RIGHT])

    def run() -> None:
        @contextmanager
        def session() -> Iterator[MemoryStore]:
            yield passes.store

        scratch = ProtectedScratch(tmp_path / "s")
        passwords = PasswordFile(password_file)
        ProjectDocumentExtraction(
            stores=lambda _workspace: passes.workspace,  # type: ignore[arg-type,return-value]
            sessions=session,
            extractors=NativeExtractors(ocr=passes.ocr, scratch=scratch, passwords=passwords),
            scratch=scratch,
            settings=ExtractionSettings(**THREE_PAGES),  # type: ignore[arg-type]
            clock=lambda: passes.now,
            password_set=passwords.fingerprint,
        ).run(PRINCIPAL)

    states = []
    for _ in range(6):
        run()
        row = passes.store.rows[key]
        states.append((row["status"], row["reason"]))
        if row["status"] == "staged":
            break
    assert states == [
        ("partial", "pages_pending"),
        ("partial", "pages_pending"),
        ("staged", None),
    ]
    assert passes.store.rows[key]["passages"] == _unbounded(tmp_path, scanned_pdf(WIDTHS))


def test_an_encrypted_pdf_is_read_window_by_window_in_children(tmp_path: Path) -> None:
    pages: list[str | None] = [f"Synthetic locked page {n}" for n in range(1, 5)]
    scratch = ProtectedScratch(tmp_path / "s")
    scratch.prepare()

    def isolated(password_file: Path | None) -> IsolatedExtractors:
        return IsolatedExtractors(
            ocr=TesseractOcr("definitely-not-a-real-ocr-binary", timeout_seconds=5.0),
            tesseract="definitely-not-a-real-ocr-binary",
            ocr_timeout_seconds=5.0,
            scratch=scratch,
            child=ChildLimits(seconds=60.0),
            password_file=password_file,
        )

    capture = tmp_path / "s" / "capture-a.pdf"
    capture.write_bytes(pdf_bytes(pages, encrypt=RIGHT))
    unread = isolated(None).extract(capture, "pdf", LIMITS, PassAllowance(10, 10), window=(1, 2))
    assert (unread.status, unread.reason) == (JobStatus.DEFERRED, PASSWORD_REQUIRED)
    reader = isolated(write_passwords(tmp_path / "pw", [*WRONG, RIGHT]))
    read: list[str] = []
    for window in ((1, 2), (3, 4)):
        result = reader.extract(capture, "pdf", LIMITS, PassAllowance(10, 10), window=window)
        assert result.status is not JobStatus.DEFERRED, result
        assert {u.method for u in result.units} == {"pdf_text_layer_decrypted"}
        read.extend(u.text for u in result.units)
    assert read == pages


# --- fix-delta corrective: mixed member passwords, provenance, unusable key records ---------


def _mixed(plain: bytes) -> tuple[bytes, str]:
    """`word/document.xml` under its own password (one RIGHT's check rejects)."""
    other = next(
        candidate
        for candidate in (f"Synthetic-Other-{n}" for n in range(20_000))
        if not _passes_check(
            zipcrypto_package(plain, RIGHT, passwords={"word/document.xml": candidate}),
            "word/document.xml",
            RIGHT,
        )
    )
    return zipcrypto_package(plain, RIGHT, passwords={"word/document.xml": other}), other


@pytest.mark.parametrize("right_first", [True, False])
def test_members_under_different_passwords_are_each_read_with_their_own(
    tmp_path: Path, right_first: bool
) -> None:
    plain = _plain_documents()["Scope.docx"]
    expected = _extract(tmp_path, "plain.docx", plain, None)
    package, other = _mixed(plain)
    lines = [RIGHT, other] if right_first else [other, RIGHT]
    passwords = PasswordFile(write_passwords(tmp_path / "pw", [*WRONG, *lines]))
    result = _extract(tmp_path, "a.docx", package, passwords)
    assert result.status is JobStatus.STAGED, result
    assert [(u.locator, u.text) for u in result.units] == [
        (u.locator, u.text) for u in expected.units
    ]
    assert {u.method for u in result.units} == {"ooxml_wordprocessing_decrypted"}


def test_only_the_other_password_still_waits(tmp_path: Path) -> None:
    package, other = _mixed(_plain_documents()["Scope.docx"])
    passwords = PasswordFile(write_passwords(tmp_path / "pw", [other]))
    result = _extract(tmp_path, "a.docx", package, passwords)
    assert (result.status, result.reason) == (JobStatus.DEFERRED, PASSWORD_REQUIRED)


def test_empty_encrypted_members_alone_are_not_decryption(tmp_path: Path) -> None:
    plain = _plain_documents()["Scope.docx"]
    expected = _extract(tmp_path, "plain.docx", plain, None)
    with zipfile.ZipFile(io.BytesIO(plain)) as source:
        names = [info.filename for info in source.infolist()]
    package = zipcrypto_package(
        plain, RIGHT, extra=[("docProps/empty.xml", b"")], unencrypted=names
    )
    result = _extract(tmp_path, "a.docx", package, None)
    assert result.status is JobStatus.STAGED, result
    assert [(u.method, u.text) for u in result.units] == [
        (u.method, u.text) for u in expected.units
    ]
    assert not any(u.method.endswith("_decrypted") for u in result.units)


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (
            ValueError("Invalid key size (40) for AES."),
            (JobStatus.UNSUPPORTED, UNSUPPORTED_ENCRYPTION),
        ),
        (KeyError("SHA-0"), (JobStatus.UNSUPPORTED, UNSUPPORTED_ENCRYPTION)),
        (RuntimeError("corrupt records"), (JobStatus.FAILED, "malformed")),
    ],
)
def test_unusable_key_records_are_never_a_wait(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    raised: Exception,
    expected: tuple[JobStatus, str],
) -> None:
    """The same failure for every candidate: decided at the first, never waited on."""
    tried: list[str] = []

    def unusable(_self: Any, password: str | None = None, **_kwargs: Any) -> None:  # noqa: ANN401
        tried.append(str(password))
        raise raised

    monkeypatch.setattr(OOXMLFile, "load_key", unusable)
    passwords = PasswordFile(write_passwords(tmp_path / "pw", [*WRONG, RIGHT]))
    data = office_encrypted(_plain_documents()["Estimate.xlsx"], RIGHT)
    result = _extract(tmp_path, "a.xlsx", data, passwords)
    assert (result.status, result.reason) == expected
    assert tried == [WRONG[0]]
