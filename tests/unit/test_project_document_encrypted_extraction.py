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
import struct
import zipfile
import zlib
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any, Final

import pytest
from msoffcrypto import exceptions as office_errors  # type: ignore[import-untyped]
from msoffcrypto.format.ooxml import OOXMLFile  # type: ignore[import-untyped]

from my_pa.application.project_document_extraction import (
    ExtractionSettings,
    ProjectDocumentExtraction,
)
from my_pa.bootstrap.project_document_extraction import native_extractors
from my_pa.bootstrap.settings import Settings
from my_pa.domain.project_documents.extraction import (
    PASSWORD_REQUIRED,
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
    MemoryStore,
    Passes,
    _version,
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


def zipcrypto_package(plain: bytes, password: str) -> bytes:
    """`plain`'s members re-stored, each encrypted with ZipCrypto under `password`."""
    with zipfile.ZipFile(io.BytesIO(plain)) as source:
        members = [(info.filename, source.read(info)) for info in source.infolist()]
    local, central = bytearray(), bytearray()
    for name, data in members:
        crc = zlib.crc32(data)
        header = bytes(range(11)) + bytes([crc >> 24])  # the check byte: the CRC's high byte
        body = _ZipCrypto(password.encode()).encrypt(header + data)
        encoded = name.encode()
        fields = (20, 0x1, 0, 0, 0x21, crc, len(body), len(data), len(encoded), 0)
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
