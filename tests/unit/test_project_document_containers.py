"""WP-PDI-25: containers (`.msg`, `.zip`) read member by member, over passes and children.

Every pass runs the real service, readers and `walk.Walk` over an in-memory
store; the last section runs the real extraction child and kills it. The same
state on PostgreSQL is `tests/database/test_project_document_extended_formats.py`.
Every document is synthetic.
"""

from __future__ import annotations

import errno
import io
import re
import struct
import tempfile
import time
import warnings
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from my_pa.application.project_document_extraction import (
    ExtractionSettings,
    ProjectDocumentExtraction,
)
from my_pa.domain.project_documents.containers import (
    Settled,
    WalkItem,
    WalkPart,
    WalkSpan,
    due_item,
    held_reason,
    item_row,
    merge_spans,
    next_hold,
    read_row,
    settle_or_hold,
    settled_reason,
    span_row,
)
from my_pa.domain.project_documents.extraction import (
    MAX_FAILURES,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    PageProgress,
    PassAllowance,
    Tile,
    Unit,
    backoff,
    due,
)
from my_pa.infrastructure.document_extraction import msg as msg_module
from my_pa.infrastructure.document_extraction import walk as walk_module
from my_pa.infrastructure.document_extraction.extractors import NativeExtractors
from my_pa.infrastructure.document_extraction.isolated import (
    ChildLimits,
    IsolatedExtractors,
    file_size_limit,
)
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from my_pa.infrastructure.document_extraction.tesseract import TesseractOcr
from tests.unit.pdi_converter_harness import KillsItsClient, Service, office, service
from tests.unit.pdi_extended_samples import (
    embedded,
    message_streams,
    msg_bytes,
    ole_file,
    zip_bytes,
)
from tests.unit.test_project_document_extraction import FakeOcr, docx, para, pdf_bytes
from tests.unit.test_project_document_resumable_extraction import NOW, Passes

OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1synthetic legacy bytes"
LIMITS = ExtractionLimits()


@dataclass
class Containers(Passes):
    """`Passes` with the extended formats on, its converters and passwords, and every read.

    `reads` records each member reader's call: `(extractor, its window)`.
    """

    office: Callable[[Sequence[str], Path], int | None] | None = None
    ocr_available: bool = True
    password_set: str | None = None
    reads: list[tuple[str, tuple[int, int] | None]] = field(default_factory=list)
    fail: dict[str, Callable[[], None]] = field(default_factory=dict)
    elevated: list[bool] = field(default_factory=list)

    def service(self, **overrides: Any) -> ProjectDocumentExtraction:  # noqa: ANN401
        outer = self

        class Recording(NativeExtractors):
            def extract(self, path: Path, extractor_id: str, *args: Any, **kw: Any) -> Any:  # noqa: ANN401
                window = args[3] if len(args) > 3 else kw.get("window")
                outer.reads.append((extractor_id, window))
                if extractor_id in ("zip", "msg") and "walk" in kw:
                    outer.elevated.append(bool(kw.get("elevated")))
                if extractor_id in outer.fail and "walk" not in kw:
                    outer.fail[extractor_id]()
                return super().extract(path, extractor_id, *args, **kw)

        def runner(argv: Sequence[str], *, seconds: float, home: Path) -> int | None:
            assert outer.office is not None
            return outer.office(argv, home)

        soffice = self.tmp / "soffice"
        soffice.write_text("#!/bin/sh\nexit 1\n")
        soffice.chmod(0o755)
        scratch = ProtectedScratch(self.tmp / "s")
        native = Recording(
            ocr=self.ocr if self.ocr_available else FakeOcr(available=False),
            scratch=scratch,
            converter=office(soffice if self.office else None, runner),
        )
        return ProjectDocumentExtraction(
            stores=lambda _workspace: self.workspace,  # type: ignore[arg-type,return-value]
            sessions=super().service()._sessions,
            extractors=native,
            scratch=scratch,
            settings=ExtractionSettings(**{"extended_formats": True, **overrides}),
            clock=lambda: self.now,
            password_set=(lambda: self.password_set) if self.password_set else None,
        )

    def one(self) -> dict[str, Any]:
        (row,) = self.store.rows.values()
        return row

    def staged(self) -> list[str]:
        return [locator for locator, _text in self.one()["passages"]]

    def later(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Containers:
    return Containers(tmp_path, monkeypatch)


def _until_settled(box: Containers, most: int = 40, **overrides: Any) -> int:  # noqa: ANN401
    for number in range(1, most + 1):
        box.run(**overrides)
        if box.one()["status"] == "staged" or box.one()["next_attempt_at"] is None:
            return number
        box.later(minutes=20)
    pytest.fail(f"not settled: {box.one()}")


# --- pacing and resumption (B5) ----------------------------------------------------------


def test_settled_members_are_never_read_again_and_order_is_kept(box: Containers) -> None:
    box.add("a.zip", zip_bytes({f"m{i}.txt": f"member {i}".encode() for i in range(7)}))
    box.monkeypatch.setattr(
        ExtractionSettings, "document_limits", property(lambda _s: replace(LIMITS, max_passages=2))
    )
    passes = _until_settled(box)
    assert passes == 4  # two members a pass
    assert box.staged() == [f"zip:m{i}.txt#line 1" for i in range(7)]
    # Seven members, seven reads over four passes: none twice.
    assert len([kind for kind, _ in box.reads if kind == "text"]) == 7
    assert not box.store.saved.get(next(iter(box.store.rows)))  # settled: nothing kept


def test_members_that_yield_no_unit_count_towards_a_pass(box: Containers) -> None:
    names = {f"blank{i}.txt": b" " for i in range(6)}
    box.add("a.zip", zip_bytes({**names, "last.txt": b"words"}))
    box.monkeypatch.setattr(
        ExtractionSettings,
        "document_limits",
        property(lambda _s: replace(LIMITS, max_archive_entries=3)),
    )
    box.run()
    assert len([kind for kind, _ in box.reads if kind == "text"]) == 3
    assert (box.one()["status"], box.one()["reason"]) == ("partial", "pages_pending")
    _until_settled(box)
    assert box.staged() == ["zip:last.txt#line 1"]
    assert len([kind for kind, _ in box.reads if kind == "text"]) == 7


def test_a_pass_stops_at_its_inflated_bytes_and_always_reads_one_member(box: Containers) -> None:
    box.add("a.zip", zip_bytes({f"m{i}.txt": b"x" * 300 for i in range(4)}))
    box.monkeypatch.setattr(
        ExtractionSettings,
        "document_limits",
        property(lambda _s: replace(LIMITS, max_archive_bytes=100)),
    )
    box.run()
    # The first member is past the bound alone, yet read; the second waits.
    assert box.staged() == ["zip:m0.txt#line 1"]
    assert _until_settled(box) == 3


def test_a_member_longer_than_a_pass_resumes_inside_itself(box: Containers) -> None:
    long = "\n".join(f"line {n} " + "x" * 90 for n in range(400)).encode()
    box.add("a.zip", zip_bytes({"a.txt": b"one", "long.txt": long, "z.txt": b"end"}))
    box.monkeypatch.setattr(
        ExtractionSettings, "document_limits", property(lambda _s: replace(LIMITS, max_passages=5))
    )
    box.run()
    assert len(box.staged()) == 5  # what is left of the share after the first member
    assert _until_settled(box) >= 2
    body = "\n".join(words for _loc, words in box.one()["passages"])
    assert [int(n) for n in re.findall(r"^line (\d+) ", body, re.M)] == list(range(400))
    assert (box.staged()[0], box.staged()[-1]) == ("zip:a.txt#line 1", "zip:z.txt#line 1")


def test_a_walk_stops_at_the_pass_deadline_with_what_it_read(box: Containers) -> None:
    box.add("a.zip", zip_bytes({f"m{i}.txt": b"words" for i in range(5)}))
    clock = box.clock

    def slow() -> None:
        clock.now += 40.0

    box.fail["text"] = slow
    box.run(max_seconds=100.0)
    assert box.staged() == ["zip:m0.txt#line 1", "zip:m1.txt#line 1", "zip:m2.txt#line 1"]
    assert box.one()["reason"] == "pages_pending"
    box.fail.clear()
    box.later(minutes=20)
    box.run()
    assert box.one()["status"] == "staged"
    assert len(box.staged()) == 5


def test_a_walk_stops_before_its_child_would_be_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = iter(range(100, 10_000, 10))
    monkeypatch.setattr(walk_module, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    path = tmp_path / "z.zip"
    path.write_bytes(zip_bytes({f"m{i}.txt": b"words" for i in range(9)}))
    native = NativeExtractors(ocr=FakeOcr(), scratch=ProtectedScratch(tmp_path / "s"))
    result = native.extract(
        path, "zip", LIMITS, PassAllowance(9, 9), 1e9, None, 130.0, walk=(WalkItem(),)
    )
    assert 1 < len(result.units) < 9
    assert result.walk is not None and result.walk[0].items[0].pending


def test_a_child_that_starts_late_still_reads_one_member(tmp_path: Path) -> None:
    path = tmp_path / "z.zip"
    path.write_bytes(zip_bytes({f"m{i}.txt": b"words" for i in range(3)}))
    native = NativeExtractors(ocr=FakeOcr(), scratch=ProtectedScratch(tmp_path / "s"))
    past = time.monotonic() - 10
    result = native.extract(path, "zip", LIMITS, PassAllowance(9, 9), past, walk=(WalkItem(),))
    assert [unit.locator for unit in result.units] == ["zip:m0.txt#line 1"]


def test_a_long_scan_in_a_message_is_read_to_its_last_page(box: Containers) -> None:
    pages = 60
    box.add(
        "m.msg",
        msg_bytes(attachments=[("scan.pdf", pdf_bytes([None] * pages)), ("after.txt", b"tail")]),
    )
    # A document's OCR a pass is 50 pages: the rest is read on, never a settled gap.
    _until_settled(box)
    assert box.one()["status"] == "staged", box.one()["gaps"]
    scans = [f"attachment:1:scan.pdf#page {n}" for n in range(1, pages + 1)]
    assert box.staged() == ["header", "body lines 1-2", *scans, "attachment:2:after.txt#line 1"]
    assert len(box.ocr.calls) == pages  # each page recognised once


def test_changed_ocr_output_never_moves_what_was_settled(box: Containers) -> None:
    class Drifting:
        """Reads the first pages as blank on every later pass."""

        available, version = True, "drifting 1.0"
        calls = 0

        def recognize(self, image: Path, *, page: int | None = None) -> Any:  # noqa: ANN401
            from my_pa.domain.project_documents.extraction import OcrPage

            type(self).calls += 1
            blank = type(self).calls > 50 and page is not None and page <= 50
            return OcrPage("" if blank else f"read as {type(self).calls}", 90.0)

    box.ocr = Drifting()  # type: ignore[assignment]
    box.add("z.zip", zip_bytes({"scan.pdf": pdf_bytes([None] * 55), "b.txt": b"after"}))
    box.run()
    first = dict(box.one()["passages"])
    assert len(first) == 50
    box.later(minutes=20)
    _until_settled(box)
    whole = dict(box.one()["passages"])
    assert {key: whole[key] for key in first} == first
    assert len(whole) == 56


def test_a_pass_stops_at_its_characters(box: Containers) -> None:
    box.add("a.zip", zip_bytes({f"m{i}.txt": b"x" * 60 for i in range(3)}))
    box.monkeypatch.setattr(
        ExtractionSettings,
        "document_limits",
        property(lambda _s: replace(LIMITS, max_document_chars=60)),
    )
    box.run()
    assert (box.staged(), box.one()["reason"]) == (["zip:m0.txt#line 1"], "pages_pending")
    assert _until_settled(box) == 2


def test_a_message_body_longer_than_a_pass_is_read_to_its_end(box: Containers) -> None:
    lines = [f"line {n} " + "x" * 90 for n in range(300)]
    box.add("m.msg", msg_bytes(body="\n".join(lines), attachments=[("a.txt", b"tail")]))
    box.monkeypatch.setattr(
        ExtractionSettings, "document_limits", property(lambda _s: replace(LIMITS, max_passages=3))
    )
    box.run()
    assert (len(box.staged()), box.one()["reason"]) == (3, "pages_pending")
    assert _until_settled(box) >= 2
    body = "\n".join(words for _loc, words in box.one()["passages"])
    assert [int(n) for n in re.findall(r"^line (\d+) ", body, re.M)] == list(range(300))
    assert (box.staged()[0], box.staged()[-1]) == ("header", "attachment:1:a.txt#line 1")


def test_what_was_never_tried_goes_before_what_waits(box: Containers) -> None:
    box.add("z.zip", zip_bytes({"old.doc": OLE, "a.txt": b"1", "b.txt": b"2", "c.txt": b"3"}))
    box.monkeypatch.setattr(
        ExtractionSettings,
        "document_limits",
        property(lambda _s: replace(LIMITS, max_archive_entries=2)),
    )
    box.run()  # the converter is missing: held
    assert box.staged() == ["zip:a.txt#line 1"]
    box.later(days=2)  # now both the hold and the rest are due
    read = len(box.reads)
    box.run()
    assert [kind for kind, _ in box.reads[read:]] == ["zip", "text", "text"]
    assert box.staged() == [f"zip:{name}.txt#line 1" for name in "abc"]


# --- the stored state is this pass's, these bytes' and unchanged ----------------------------


def _paced(box: Containers) -> Any:  # noqa: ANN401
    """A container of four members read halfway; its key."""
    box.add("a.zip", zip_bytes({f"m{i}.txt": f"member {i}".encode() for i in range(4)}))
    box.monkeypatch.setattr(
        ExtractionSettings, "document_limits", property(lambda _s: replace(LIMITS, max_passages=2))
    )
    box.run()
    box.later(minutes=20)
    (key,) = box.store.rows
    assert len(box.staged()) == 2
    return key


def test_a_pass_that_lost_its_claim_writes_nothing_more(box: Containers) -> None:
    _paced(box)
    before = dict(box.one())
    box.monkeypatch.setattr(type(box.store), "save_checkpoint", lambda *_a, **_k: False)
    counts = box.run()
    assert counts["claim_lost"] == 1
    row = box.one()
    # The job is another pass's now: neither staged nor finished by this one.
    assert (row["status"], row["passages"]) == ("extracting", before["passages"])


def test_rows_of_other_bytes_are_dropped_and_the_container_is_read_again(box: Containers) -> None:
    key = _paced(box)
    box.store.saved[key] = {
        number: (replace(source, version="another version"), checkpoint)
        for number, (source, checkpoint) in box.store.saved[key].items()
    }
    read = len(box.reads)
    assert box.run()["checkpoints_invalidated"] == 1
    assert [kind for kind, _ in box.reads[read:]] == ["zip", "text", "text"]
    box.later(minutes=20)
    _until_settled(box)
    assert box.staged() == [f"zip:m{i}.txt#line 1" for i in range(4)]


def test_a_row_changed_under_the_staging_is_never_staged(box: Containers) -> None:
    key = _paced(box)
    before = list(box.one()["passages"])
    real = type(box.store).checkpoints

    def changed(store: Any, *args: Any, **kw: Any) -> Any:  # noqa: ANN401
        found = real(store, *args, **kw)
        if kw.get("limit") != 1:
            return found
        other = WalkSpan((99,), (Unit("zip:other#line 1", "not this", "text_decode"),))
        return [(source, span_row(row.first_page, other)) for source, row in found]

    with box.monkeypatch.context() as patch:
        patch.setattr(type(box.store), "checkpoints", changed)
        box.run()
    assert (box.store.rows[key]["status"], box.one()["reason"]) == ("deferred", "chain_changed")
    assert box.one()["passages"] == before
    box.later(minutes=20)
    _until_settled(box)
    assert box.staged() == [f"zip:m{i}.txt#line 1" for i in range(4)]


# --- nested bounds pace, never drop (B3) --------------------------------------------------


@pytest.mark.parametrize("outer", ["o.zip", "o.msg"])
def test_an_inner_archive_over_the_member_bound_is_read_on(box: Containers, outer: str) -> None:
    inner = zip_bytes({f"m{i}.txt": f"member {i}".encode() for i in range(5)})
    data = (
        zip_bytes({"in.zip": inner, "z.txt": b"end"})
        if outer.endswith("zip")
        else msg_bytes(attachments=[("in.zip", inner), ("z.txt", b"end")])
    )
    box.add(outer, data)
    box.monkeypatch.setattr(
        ExtractionSettings,
        "document_limits",
        property(lambda _s: replace(LIMITS, max_archive_entries=2)),
    )
    box.run()
    assert box.one()["reason"] == "pages_pending"
    _until_settled(box)
    assert box.one()["status"] == "staged"
    text = "\n".join(text for _loc, text in box.one()["passages"])
    assert all(f"member {i}" in text for i in range(5)) and "end" in text


def test_a_member_over_an_archive_bound_is_read_by_one_elevated_retry(box: Containers) -> None:
    # Over 1 MiB of one character: past the normal ratio, inside the elevated one.
    dense = b"\n".join([b"a" * 1023] * 1100)
    assert len(dense) > (1 << 20)
    box.add("z.zip", zip_bytes({"log.txt": dense, "ok.txt": b"fine"}))
    box.run()
    assert box.elevated == [False, True]
    assert box.one()["status"] == "staged", (box.one()["reason"], box.one()["gaps"])
    assert box.staged()[-1] == "zip:ok.txt#line 1"  # read first, and still after the log
    assert box.staged()[0].startswith("zip:log.txt#")


@pytest.mark.parametrize(("bound", "value"), [("max_part_bytes", 4), ("ratio", 0)])
def test_a_member_past_even_the_elevated_bounds_is_held_visibly_never_inflated(
    box: Containers, bound: str, value: int
) -> None:
    data = b"a" * (8 << 20) if bound == "ratio" else b"longer than four times eight bytes"
    box.add("z.zip", zip_bytes({"bomb.txt": data, "ok.txt": b"ok"}))
    if value:
        box.monkeypatch.setattr(
            ExtractionSettings,
            "document_limits",
            property(lambda _s: replace(LIMITS, max_part_bytes=value)),
        )
    else:
        box.monkeypatch.setattr(
            "my_pa.domain.project_documents.extraction.ELEVATED_COMPRESSION_RATIO", 200
        )
    box.run()
    row = box.one()
    assert (row["status"], row["reason"]) == ("partial", "archive_limits_exceeded")
    assert row["gaps"] == ["zip:bomb.txt: archive_limits_exceeded"]
    assert box.staged() == ["zip:ok.txt#line 1"]
    assert box.elevated == [False, True]
    assert row["next_attempt_at"] == backoff(2, box.now)  # and again later, elevated
    box.now = row["next_attempt_at"]
    box.run()
    assert box.elevated == [False, True, True]
    assert row["next_attempt_at"] == backoff(3, box.now)


# --- a temporary failure holds one member (B2) --------------------------------------------


def _converted(argv: Sequence[str], _home: Path) -> int:
    outdir = Path(argv[argv.index("--outdir") + 1])
    (outdir / "document.docx").write_bytes(docx(para("converted legacy words")))
    return 0


def test_a_member_whose_converter_is_missing_is_read_once_there_is_one(box: Containers) -> None:
    box.add("m.msg", msg_bytes(attachments=[("old.doc", OLE), ("after.txt", b"tail")]))
    box.run()
    row = box.one()
    assert (row["status"], row["reason"]) == ("partial", "converter_unavailable")
    assert row["gaps"] == ["attachment:1:old.doc: converter_unavailable"]
    before = box.staged()
    assert before == ["header", "body lines 1-2", "attachment:2:after.txt#line 1"]
    box.office = _converted
    box.now = row["next_attempt_at"]
    read = len(box.reads)
    box.run()
    assert row["status"] == "staged"
    # Only the held member was read, and its text is where it belongs.
    assert [kind for kind, _ in box.reads[read:]] == ["msg", "doc"]
    assert box.staged() == [*before[:2], "attachment:1:old.doc#paragraph 1", before[2]]


def test_a_member_without_its_password_waits_for_a_new_password_set(
    box: Containers, monkeypatch: pytest.MonkeyPatch
) -> None:
    from my_pa.infrastructure.document_extraction import encrypted

    box.office = _converted
    opens = False
    monkeypatch.setattr(
        encrypted,
        "decrypt_legacy",
        lambda *_a: None if opens else encrypted.Refusal.NO_PASSWORD,
    )
    box.password_set = "set-one"  # noqa: S105
    box.add("z.zip", zip_bytes({"locked.doc": OLE, "b.txt": b"open"}))
    box.run()
    row = box.one()
    assert (row["status"], row["reason"]) == ("partial", "password_required")
    assert row["gaps"] == ["zip:locked.doc: password_required"]
    assert row["next_attempt_at"] is None  # no time reopens it
    read = len(box.reads)
    box.later(days=30)
    box.run()
    assert len(box.reads) == read
    box.password_set, opens = "set-two", True
    box.run()
    assert row["status"] == "staged"
    assert box.staged() == ["zip:locked.doc#paragraph 1", "zip:b.txt#line 1"]


def test_a_member_that_needs_ocr_waits_for_the_engine(box: Containers) -> None:
    box.ocr_available = False
    mixed = pdf_bytes(["synthetic text page one", None, "synthetic text page three"])
    box.add("z.zip", zip_bytes({"mixed.pdf": mixed, "b.txt": b"open"}))
    box.run()
    row = box.one()
    assert (row["status"], row["reason"]) == ("partial", "ocr_engine_unavailable")
    assert box.staged() == ["zip:mixed.pdf#page 1", "zip:b.txt#line 1"]
    box.later(days=2)
    read = len(box.reads)
    box.run()
    assert len(box.reads) == read  # no engine: not due
    box.ocr_available = True
    box.run()
    assert row["status"] == "staged"
    assert box.staged() == [
        "zip:mixed.pdf#page 1",
        "zip:mixed.pdf#page 2",
        "zip:mixed.pdf#page 3",
        "zip:b.txt#line 1",
    ]


@pytest.mark.parametrize("error", [MemoryError(), OSError(errno.ENOSPC, "full")])
def test_a_limit_on_a_member_is_uncounted_and_retried_with_backoff(
    box: Containers, error: BaseException, monkeypatch: pytest.MonkeyPatch
) -> None:
    from my_pa.infrastructure.document_extraction import ooxml

    def limited(*_args: object) -> ExtractionResult:
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(ooxml, "extract_docx", limited)
        box.add("z.zip", zip_bytes({"a.docx": docx(para("later words")), "b.txt": b"open"}))
        box.run()
        row = box.one()
        assert (row["status"], row["reason"]) == ("partial", "resource_limit")
        assert box.staged() == ["zip:b.txt#line 1"]
        for attempt in range(2, 2 * MAX_FAILURES):  # never counted to a verdict
            assert row["next_attempt_at"] == backoff(attempt - 1, box.now)
            box.now = row["next_attempt_at"]
            box.run()
            assert row["reason"] == "resource_limit"
        box.now = row["next_attempt_at"]
    box.run()
    assert row["status"] == "staged"
    assert box.staged() == ["zip:a.docx#paragraph 1", "zip:b.txt#line 1"]


def test_a_member_its_reader_crashes_on_settles_alone_after_the_counted_failures(
    box: Containers, monkeypatch: pytest.MonkeyPatch
) -> None:
    from my_pa.infrastructure.document_extraction import ooxml

    def broken(*_args: object) -> ExtractionResult:
        raise KeyError("synthetic parser fault")

    monkeypatch.setattr(ooxml, "extract_docx", broken)
    box.add("z.zip", zip_bytes({"a.docx": docx(para("never")), "b.txt": b"open"}))
    passes = 0
    while box.store.rows == {} or box.one()["next_attempt_at"] is not None:
        box.run()
        passes += 1
        box.later(days=2)
    row = box.one()
    assert passes == MAX_FAILURES
    assert (row["status"], row["reason"]) == ("partial", "extractor_error")
    assert row["gaps"] == ["zip:a.docx: extractor_error"]
    assert row["failures"] == 0  # the container never failed
    assert box.staged() == ["zip:b.txt#line 1"]


def test_a_member_that_ran_out_of_time_behind_others_is_read_first_next(box: Containers) -> None:
    calls = 0

    def slow_then_fine(argv: Sequence[str], home: Path) -> int | None:
        nonlocal calls
        calls += 1
        return None if calls == 1 else _converted(argv, home)

    box.office = slow_then_fine
    box.add("z.zip", zip_bytes({"a.txt": b"one", "old.doc": OLE, "c.txt": b"three"}))
    box.run()
    assert (box.one()["reason"], box.staged()) == ("pages_pending", ["zip:a.txt#line 1"])
    box.later(minutes=20)
    box.run()
    assert box.one()["status"] == "staged"
    assert len(box.staged()) == 3


# --- one member never fails the container (B4) --------------------------------------------


def test_members_whose_places_collide_each_get_their_own(box: Containers) -> None:
    long = "d" * 220
    buffer = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with zipfile.ZipFile(buffer, "w") as archive:
            for name, text in (
                ("a.txt", "one"),
                ("a.txt", "two"),
                ("Unit #1.txt", "three"),
                ("Unit _1.txt", "four"),
                (f"A/{long}/s.txt", "five"),
                (f"B/{long}/s.txt", "six"),
                ("a.txt~2", "seven"),
            ):
                archive.writestr(name, text)
    box.add("z.zip", buffer.getvalue())
    box.run()
    row = box.one()
    assert row["status"] == "staged", (row["reason"], row["gaps"])
    assert [text for _loc, text in row["passages"]] == [
        "one",
        "two",
        "three",
        "four",
        "five",
        "six",
        "seven",
    ]
    assert box.staged()[2] == "zip:Unit _1.txt~3#line 1"
    assert all(locator.count("#") == 1 for locator in box.staged())


def test_a_name_never_adds_a_nesting_level(box: Containers) -> None:
    box.add("m.msg", msg_bytes(attachments=[("plan #2.txt", b"words")]))
    box.run()
    assert box.staged()[-1] == "attachment:1:plan _2.txt#line 1"


def test_no_space_for_an_attachment_holds_it_and_never_judges_the_message(
    box: Containers, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(_data: bytes) -> Callable[[Any], None]:
        def write(_handle: Any) -> None:  # noqa: ANN401
            raise OSError(errno.EFBIG, "too large")

        return write

    with monkeypatch.context() as patch:
        patch.setattr(msg_module, "_writer", full)
        box.add("m.msg", msg_bytes(attachments=[("a.txt", b"x")]))
        box.run()  # behind the message's own text: tried again first, then held
        box.later(minutes=20)
        box.run()
        row = box.one()
        assert (row["status"], row["reason"]) == ("partial", "resource_limit")
        assert box.staged()[0] == "header"
        box.now = row["next_attempt_at"]
    box.run()
    assert row["status"] == "staged"


@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        (OSError(errno.EIO, "disk"), "extractor_error"),  # the machine's: tried again
        (OSError("incomplete stream"), "malformed"),  # the library's word for bad records
    ],
)
def test_an_attachment_the_disk_failed_on_is_never_called_malformed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: OSError, outcome: str
) -> None:
    def failing(_message: object, _prop: int) -> bytes:
        raise error

    path = tmp_path / "m.msg"
    path.write_bytes(msg_bytes(attachments=[("a.txt", b"x")]))
    monkeypatch.setattr(msg_module._Message, "binary", failing)
    native = NativeExtractors(ocr=FakeOcr(), scratch=ProtectedScratch(tmp_path / "s"))
    result = native.extract(path, "msg", LIMITS, PassAllowance(9, 9))
    assert result.walk is not None
    held = [item.cause for part in result.walk for item in part.items]
    assert held == ([outcome] if outcome == "extractor_error" else [])
    assert len(result.gaps) == 1 and result.gaps[0].endswith(": " + outcome)


def test_an_attachment_by_reference_is_a_gap_whatever_it_holds(box: Containers) -> None:
    streams = message_streams(attachments=[("a.txt", b"not the file"), ("b.txt", b"embedded")])
    place = "__attach_version1.0_#00000000/__properties_version1.0"
    by_reference = streams[place][:16] + struct.pack("<Q", 2)
    assert streams[place][:16] == by_reference[:16] and streams[place] != by_reference
    streams[place] = by_reference
    box.add("m.msg", ole_file(streams))
    box.run()
    assert box.one()["gaps"] == ["attachment:1:a.txt: attachment_not_embedded"]
    assert box.staged()[2:] == ["attachment:2:b.txt#line 1"]


@pytest.mark.parametrize("elevated", [False, True])
def test_a_pdf_that_stops_opening_is_no_verdict_on_what_was_read(
    tmp_path: Path, elevated: bool
) -> None:
    malformed = ExtractionResult(JobStatus.FAILED, "malformed")
    read_25 = ExtractionResult(
        JobStatus.PARTIAL,
        "pages_pending",
        units=(Unit("page 1", "words", "pdf_text"),),
        total_units=60,
        done_through=25,
        retry=True,
    )

    def walk(*results: ExtractionResult, name: str = "a.pdf") -> WalkPart:
        left = list(results)
        reader = walk_module.Walk(
            lambda *_a: left.pop(0),
            LIMITS,
            PassAllowance(99, 99),
            ProtectedScratch(tmp_path / "s"),
            elevated=elevated,
        )
        path = tmp_path / "z.zip"
        path.write_bytes(zip_bytes({name: b"x"}))
        root = walk_module.read_container(path, "zip", LIMITS)
        assert not isinstance(root, ExtractionResult)
        (part,) = reader.run(root, (WalkItem(),))
        root.close()
        return part

    # Pages were read: pdfium says the same of a failed allocation.
    later = walk(read_25, malformed)
    assert [(item.at, item.cause) for item in later.items] == [((1, 26), "resource_limit")]
    assert [unit.locator for span in later.spans for unit in span.units] == ["zip:a.pdf#page 1"]
    # It never opened: believed only of a child with room.
    first = walk(malformed)
    held = [(item.at, item.cause) for item in first.items]
    gaps = [gap for span in first.spans for gap in span.gaps]
    assert (held, gaps) == (
        ([], ["zip:a.pdf: malformed"]) if elevated else ([((1, 1), "pdf_open_failed")], [])
    )
    # Any other format's reader is believed at once.
    other = walk(malformed, name="a.docx")
    assert [span.gaps for span in other.spans] == [("zip:a.docx: malformed",)]


def test_a_child_may_write_any_member_it_admits() -> None:
    for extractor in ("zip", "msg", "xls", "doc", "ppt"):
        assert file_size_limit(LIMITS, extractor) >= LIMITS.max_part_bytes
        assert file_size_limit(LIMITS, extractor, 1 << 40) > 1 << 40
    assert file_size_limit(LIMITS, "pdf") == file_size_limit(LIMITS)


def test_an_attachment_past_the_nesting_bound_is_a_gap_never_read(box: Containers) -> None:
    level3 = embedded(subject="L3", body="third", attachments=[("deep.txt", b"too deep")])
    level2 = embedded(subject="L2", body="second", attachments=[("l3.msg", level3)])
    level1 = embedded(subject="L1", body="first", attachments=[("l2.msg", level2)])
    box.add("m.msg", msg_bytes(attachments=[("l1.msg", level1), ("ok.txt", b"fine")]))
    box.run()
    assert box.one()["reason"] == "nesting_depth_exceeded"
    (gap,) = box.one()["gaps"]
    assert gap.endswith("#attachment:1:deep.txt: nesting_depth_exceeded")
    assert not any("too deep" in text for _loc, text in box.one()["passages"])


# --- the OCR a member uses is the pass's --------------------------------------------------


def test_a_members_ocr_is_charged_to_the_pass(tmp_path: Path) -> None:
    path = tmp_path / "z.zip"
    path.write_bytes(zip_bytes({"s.pdf": pdf_bytes([None, None, "a synthetic text page"])}))
    ocr = FakeOcr(available=True)
    native = NativeExtractors(ocr=ocr, scratch=ProtectedScratch(tmp_path / "s"))
    allowance = PassAllowance(pages=100, ocr_pages=100)
    result = native.extract(path, "zip", LIMITS, allowance)
    assert (allowance.used_pages, allowance.used_ocr_pages) == (3, 2)
    assert result.ocr_pages == 2
    # And bounded by it: one unit left, one page read, the rest pending.
    tight = PassAllowance(pages=100, ocr_pages=1)
    paced = native.extract(path, "zip", LIMITS, tight)
    assert tight.used_ocr_pages == 1
    assert [unit.locator for unit in paced.units] == ["zip:s.pdf#page 1"]
    assert paced.walk is not None and paced.walk[0].items[0].at == (1, 2)


# --- the state records --------------------------------------------------------------------


def test_the_rows_round_trip_and_refuse_anything_else() -> None:
    item = WalkItem(
        scope=(3, 2),
        at=(3, 2, 7),
        through=7,
        place="zip:a.zip#zip:b.pdf",
        cause="held_memory",
        progress=PageProgress(page=7),
        elevate=True,
        attempts=2,
        failures=1,
        crashes=1,
        tried="set",
        not_before=NOW,
    )
    assert read_row(item_row(4, item)) == item
    assert item.gap == "zip:a.zip#zip:b.pdf#pages 7: held_memory"
    units = (Unit("zip:a#line 1", "words", "text_decode"),)
    assert read_row(span_row(5, WalkSpan((1, 1), units, ("g: code",)))) == Settled(
        (1, 1), 1, ("g: code",)
    )
    for bad in (replace(item_row(4, item), units=units), replace(item_row(4, item), units=())):
        with pytest.raises(ValueError, match="walk_row"):
            read_row(bad)


def test_spans_never_join_across_a_hold() -> None:
    spans = [WalkSpan((n,), (Unit(f"u{n}", "t", "m"),)) for n in (1, 2, 4, 5)]
    merged = merge_spans(spans, [(3,)])
    assert [(span.at, len(span.units)) for span in merged] == [((1,), 2), ((4,), 2)]


def test_a_hold_keeps_its_history_and_a_page_settles_only_after_an_elevated_crash() -> None:
    page = WalkItem(scope=(1,), at=(1, 4), through=4, place="zip:a.pdf", cause="page_crashed")

    def again(prior: WalkItem, *, elevated: bool = False) -> WalkItem:
        held = settle_or_hold(prior, page, NOW, elevated=elevated, password_set=None)
        assert isinstance(held, WalkItem)
        return held

    first = again(WalkItem())
    assert (first.crashes, first.elevate, first.not_before) == (1, False, backoff(1, NOW))
    second = again(first)
    assert (second.crashes, second.elevate, second.not_before) == (2, True, None)
    gone = settle_or_hold(second, page, NOW, elevated=True, password_set=None)
    assert gone == WalkSpan((1, 4), gaps=("zip:a.pdf#pages 4: page_render_failed",))


def test_a_hold_stays_elevated_and_new_content_starts_its_backoff_again() -> None:
    prior = WalkItem(scope=(1,), at=(1, 4), through=4, cause="held_memory", elevate=True)
    prior = replace(prior, attempts=5, progress=_read(1))
    found = replace(prior, cause="extraction_timeout", elevate=False, attempts=0)

    def held(progress: PageProgress | None) -> WalkItem:
        item = settle_or_hold(
            prior, replace(found, progress=progress), NOW, elevated=True, password_set=None
        )
        assert isinstance(item, WalkItem)
        return item

    # Whatever stops it next, it needed the raised bounds and still does.
    same = held(_read(1))
    assert (same.elevate, same.attempts, same.not_before) == (True, 6, backoff(6, NOW))
    more = held(_read(2))
    assert (more.elevate, more.attempts, more.not_before) == (True, 1, None)
    assert held(None).progress == prior.progress


def _read(regions: int) -> PageProgress:
    """A page read in part: `regions` of its tiles."""
    return PageProgress(
        page=4, lost=tuple(((n,), Tile(0, n, *(0, 0, 9, 9) * 2)) for n in range(regions))
    )


def test_when_a_container_with_only_holds_is_due() -> None:
    timed = WalkItem(at=(1,), cause="converter_unavailable", not_before=NOW + timedelta(hours=1))
    locked = WalkItem(at=(2,), cause="password_required", tried="one")
    scan = WalkItem(at=(3,), cause="ocr_engine_unavailable", not_before=NOW)
    assert held_reason([scan, timed]) == "converter_unavailable"
    assert held_reason([timed, locked, scan]) == "password_required"
    assert held_reason([scan]) == "ocr_engine_unavailable"
    assert next_hold([locked], NOW, ocr=True) is None
    assert next_hold([locked, timed], NOW, ocr=True) == NOW + timedelta(hours=1)
    assert next_hold([scan], NOW, ocr=False) == NOW + timedelta(hours=24)
    assert due_item(locked, NOW, ocr=True, password_set="two")  # noqa: S106
    assert not due_item(locked, NOW, ocr=True, password_set="one")  # noqa: S106
    assert not due_item(locked, NOW, ocr=True, password_set=None)
    assert not due_item(timed, NOW, ocr=True, password_set="two")  # noqa: S106

    def job(password_set: str | None, next_at: Any = None) -> bool:  # noqa: ANN401
        return due(
            JobStatus.PARTIAL,
            next_at,
            "password_required",
            now=NOW,
            ocr_available=True,
            password_set=password_set,
            tried_password_set="one",  # noqa: S106
        )

    assert job("two") and not job("one") and not job(None)
    assert job("one", NOW)  # its other holds still wait on time
    # A settled gap's code never reopens the job for ever.
    assert settled_reason(["zip:a.png: page_too_large"]) == "extraction_gaps"
    assert settled_reason(["zip:a.bin: binary_unrecognised"]) == "binary_unrecognised"


# --- the real child ------------------------------------------------------------------------


def _isolated(tmp: Path, socket: Path | None = None, **child: Any) -> IsolatedExtractors:  # noqa: ANN401
    scratch = ProtectedScratch(tmp / "iso")
    scratch.prepare()
    return IsolatedExtractors(
        ocr=TesseractOcr("tesseract-absent-in-this-test"),
        tesseract="tesseract",
        ocr_timeout_seconds=1.0,
        scratch=scratch,
        child=ChildLimits(**{"seconds": 60.0, **child}),
        converter_socket=None if socket is None else str(socket),
    )


def _tool(tmp: Path, script: str) -> Path:
    soffice = tmp / "soffice"
    soffice.write_text("#!/bin/sh\n" + script)
    soffice.chmod(0o755)
    return soffice


def _walk(
    child: IsolatedExtractors, path: Path, items: Sequence[WalkItem] = (WalkItem(),)
) -> tuple[list[str], list[WalkItem], ExtractionResult]:
    result = child.extract(path, "zip", LIMITS, PassAllowance(100, 100), walk=items)
    held = [item for part in result.walk or () for item in part.items]
    return [unit.locator for unit in result.units], held, result


def test_a_killed_child_keeps_every_settled_member_and_holds_only_the_one_it_died_in(
    tmp_path: Path,
) -> None:
    path = tmp_path / "z.zip"
    path.write_bytes(zip_bytes({"a.txt": b"one", "old.doc": OLE, "c.txt": b"three"}))
    with Service(KillsItsClient(tmp_path / "pids")) as running:
        child = _isolated(tmp_path, running.path)
        read, items, result = _walk(child, path)
        assert read == ["zip:a.txt#line 1"]
        # Behind another member: read first by the next child, not yet held.
        assert [(item.at, item.cause) for item in items] == [((2, 1), "pending")]
        assert ("child_stopped", 1) in result.ocr_events
        read, items, _result = _walk(child, path, items)
        assert read == []
        assert [(item.scope, item.at, item.cause) for item in items] == [
            ((2,), (2, 1), "resource_limit"),
            ((), (3,), "pending"),
        ]
        read, items, _result = _walk(child, path, items[1:])
        assert (read, items) == (["zip:c.txt#line 1"], [])


def test_a_child_past_its_time_returns_what_it_read(tmp_path: Path) -> None:
    path = tmp_path / "z.zip"
    path.write_bytes(zip_bytes({"a.txt": b"one", **{f"o{n:02}.doc": OLE for n in range(60)}}))
    with service(_tool(tmp_path, "sleep 0.4\nexit 1\n")) as running:
        child = _isolated(tmp_path, running.path, seconds=12.0)
        started = time.monotonic()
        read, items, _result = _walk(child, path)
        assert time.monotonic() - started < 13
    assert read == ["zip:a.txt#line 1"]
    pending = [item for item in items if item.pending]
    assert len(pending) == 1 and pending[0].at[0] > 2  # it goes on where it stopped
    assert {item.cause for item in items if not item.pending} == {"conversion_failed"}


def test_a_whole_container_in_the_child_equals_the_same_read_in_process(tmp_path: Path) -> None:
    data = msg_bytes(attachments=[("a.zip", zip_bytes({"t.txt": b"deep"})), ("b.bin", b"\0\1")])
    path = tmp_path / "m.msg"
    path.write_bytes(data)
    inner = NativeExtractors(ocr=FakeOcr(available=False), scratch=ProtectedScratch(tmp_path / "n"))
    here = inner.extract(path, "msg", LIMITS, PassAllowance(10, 10))
    there = _isolated(tmp_path).extract(path, "msg", LIMITS, PassAllowance(10, 10))
    assert (here.units, here.gaps, here.status) == (there.units, there.gaps, there.status)


@pytest.mark.parametrize(
    ("name", "data"),
    [("a.pdf", pdf_bytes(["one page of synthetic text"] * 2)), ("a.txt", b"one line\n")],
)
def test_a_rest_that_starts_past_a_members_end_goes_on_to_the_next(
    tmp_path: Path, name: str, data: bytes
) -> None:
    # What the parent leaves after a child died on (or just after) the last page.
    path = tmp_path / "z.zip"
    path.write_bytes(zip_bytes({name: data, "b.txt": b"tail"}))
    native = NativeExtractors(ocr=FakeOcr(), scratch=ProtectedScratch(tmp_path / "s"))
    result = native.extract(
        path, "zip", LIMITS, PassAllowance(9, 9), walk=(WalkItem(at=(1, 3), cause="pending"),)
    )
    assert [unit.locator for unit in result.units] == ["zip:b.txt#line 1"]
    assert (result.gaps, result.walk) == ((), (WalkPart(0, result.walk[0].spans, ()),))  # type: ignore[index]


def _steps(**changes: Any) -> walk_module.Steps:  # noqa: ANN401
    return walk_module.Steps(
        [],
        [WalkSpan((2, 1), (Unit("zip:s.pdf#page 1", "one", "ocr"),))],
        [],
        **{
            "index": 0,
            "here": (2,),
            "at": (2, 5),
            "place": "zip:s.pdf",
            "window": (5, 29),
            "warm": True,
            **changes,
        },
    )


def test_a_child_that_died_inside_a_page_leaves_the_page_and_the_rest_apart() -> None:
    page = ExtractionResult(JobStatus.PARTIAL, "held_memory", progress=PageProgress(page=9))
    (part,) = walk_module.stopped(_steps(), WalkItem(), "resource_limit", page)
    assert [(i.scope, i.at, i.through, i.cause) for i in part.items] == [
        ((2,), (2, 5), 8, "pending"),
        ((2,), (2, 9), 9, "held_memory"),
        ((), (2, 10), None, "pending"),
    ]
    assert len(part.spans) == 1
    # A re-read of pages 5 to 9 alone never reads past them.
    bounded = WalkItem(scope=(2,), at=(2, 5), through=9, place="zip:s.pdf", cause="pending")
    (part,) = walk_module.stopped(_steps(), bounded, "resource_limit", page)
    assert [(i.at, i.through) for i in part.items] == [((2, 5), 8), ((2, 9), 9)]


def test_a_child_that_died_on_a_member_leaves_the_rest_in_its_own_scope() -> None:
    cold = _steps(window=None, warm=False)
    (part,) = walk_module.stopped(cold, WalkItem(), "extraction_timeout", None)
    assert [(i.scope, i.at, i.cause) for i in part.items] == [
        ((2,), (2, 5), "extraction_timeout"),
        ((), (3,), "pending"),
    ]
    alone = WalkItem(scope=(2,), at=(2, 5), through=5, place="zip:s.pdf", cause="pending")
    (part,) = walk_module.stopped(cold, alone, "extraction_timeout", None)
    assert [(i.at, i.through) for i in part.items] == [((2, 5), 5)]


def test_what_a_dead_child_used_is_charged_to_the_pass(tmp_path: Path) -> None:
    def used(allowance: PassAllowance) -> tuple[int, int]:
        directory = Path(tempfile.mkdtemp(dir=tmp_path))
        journal = walk_module.Journal(directory / walk_module.STEPS_NAME)
        journal.write({"begin": 0})
        at: dict[str, object] = {"now": [1], "at": [1, 1], "place": "zip:s.pdf", "window": None}
        journal.write({**at, "warm": False, "used": [3, 2]})
        result = _isolated(directory)._walked(
            directory,
            directory / "none",
            LIMITS,
            allowance,
            (WalkItem(),),
            "resource_limit",
            0,
            elevated=False,
        )
        assert result.walk is not None and result.walk[0].items[0].cause == "resource_limit"
        return allowance.used_pages, allowance.used_ocr_pages

    assert used(PassAllowance(9, 9)) == (3, 2)
    assert used(PassAllowance(2, 1)) == (2, 1)  # never more than the pass had
    already = PassAllowance(9, 9)
    already.used_pages, already.used_ocr_pages = 5, 4
    assert used(already) == (5, 4)


def test_a_journal_cut_short_keeps_its_whole_steps(tmp_path: Path) -> None:
    path = tmp_path / walk_module.STEPS_NAME
    journal = walk_module.Journal(path)
    now = {"now": [1], "at": [1], "place": "zip:a", "window": None, "warm": False, "used": [0, 0]}
    journal.write({"begin": 0})
    journal.write(now)
    journal.write({"span": [1, 1], "units": [["zip:a#line 1", "one", "m", None]], "gaps": []})
    with path.open("ab") as handle:
        handle.write(b'{"span": [2, 1], "un')
    steps = walk_module.read_steps(path, 1 << 20)
    assert steps is not None and [span.at for span in steps.spans] == [(1, 1)]
    assert walk_module.read_steps(path, 10) is None
    path.write_bytes(b'{"end": 3}\n')
    assert walk_module.read_steps(path, 1 << 20) is None
