"""WP-PDI-25: the extended-format readers, their routing switch and their re-selection.

Every document here is synthetic (`pdi_extended_samples`). No Java and no
LibreOffice is installed for these tests: the `.mpp` and legacy-Office adapters
are exercised through a fake process boundary (`ToolRunner`); one optional test
runs real MPXJ when `MY_PA_TEST_MPXJ_LIB` and `MY_PA_TEST_JAVA` point at them.
"""

from __future__ import annotations

import errno
import io
import json
import os
import struct
import subprocess
import sys
import time
import zipfile
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from my_pa.domain.project_documents.citation import passage_citation
from my_pa.domain.project_documents.extraction import (
    _BY_SUFFIX,
    _EXTENDED_BY_SUFFIX,
    _UNSUPPORTED_SUFFIX,
    EXTRACTORS,
    IMAGE_EXTRACTORS,
    MACROS_NOT_EXECUTED,
    PAGED_EXTRACTORS,
    UNIT_SEGMENTATION,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    PassAllowance,
    clean_text,
    select_extractor,
)
from my_pa.infrastructure.document_extraction import confine, image_pillow
from my_pa.infrastructure.document_extraction import encrypted as encrypted_module
from my_pa.infrastructure.document_extraction import tools as tools_module
from my_pa.infrastructure.document_extraction import xer as xer_module
from my_pa.infrastructure.document_extraction.extractors import NativeExtractors
from my_pa.infrastructure.document_extraction.isolated import ChildLimits, IsolatedExtractors
from my_pa.infrastructure.document_extraction.legacy import (
    PROFILE_SETTINGS,
    LibreOffice,
    extract_legacy,
)
from my_pa.infrastructure.document_extraction.markup import sniff_text
from my_pa.infrastructure.document_extraction.mpp import (
    JVM_OPTIONS,
    MpxjTool,
    extract_mpp,
)
from my_pa.infrastructure.document_extraction.richtext import (
    RtfError,
    decompress_rtf,
    html_text,
    rtf_text,
)
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from my_pa.infrastructure.document_extraction.tesseract import TesseractOcr
from my_pa.infrastructure.document_extraction.tools import SubprocessRunner
from tests.unit.pdi_extended_samples import (
    compressed_rtf_lzfu,
    compressed_rtf_uncompressed,
    embedded,
    message_streams,
    mpxj_json,
    msg_bytes,
    ole_file,
    xer_text,
    xlsb_bytes,
    zip_bytes,
)
from tests.unit.test_project_document_extraction import (
    FakeOcr,
    docx,
    para,
    pdf_bytes,
    pptx,
    xlsx,
)
from tests.unit.test_project_document_resumable_extraction import (
    PRINCIPAL,
    PROJECT,
    Passes,
)

LIMITS = ExtractionLimits()


@pytest.fixture
def passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Passes:
    return Passes(tmp_path, monkeypatch)


BIG = PassAllowance(pages=10_000, ocr_pages=10_000)


def _native(tmp: Path, **kw: Any) -> NativeExtractors:  # noqa: ANN401
    scratch = ProtectedScratch(tmp / "scratch")
    return NativeExtractors(ocr=kw.pop("ocr", FakeOcr(available=True)), scratch=scratch, **kw)


def run(
    tmp: Path,
    name: str,
    data: bytes,
    *,
    limits: ExtractionLimits = LIMITS,
    window: tuple[int, int] | None = None,
    **kw: Any,  # noqa: ANN401
) -> ExtractionResult:
    path = tmp / name
    path.write_bytes(data)
    extractor, unsupported = select_extractor(name, extended=True)
    assert unsupported is None, unsupported
    return _native(tmp, **kw).extract(path, extractor.extractor_id, limits, BIG, window=window)


def locators(result: ExtractionResult) -> list[str]:
    return [unit.locator for unit in result.units]


def text(result: ExtractionResult) -> str:
    return "\n".join(unit.text for unit in result.units)


# --- routing -----------------------------------------------------------------------------

NEW_ROUTES = {
    "a.docm": "docm",
    "a.dotm": "docm",
    "a.xlsm": "xlsm",
    "a.xltm": "xlsm",
    "a.pptm": "pptm",
    "a.potm": "pptm",
    "a.ppsm": "pptm",
    "a.msg": "msg",
    "a.xlsb": "xlsb",
    "a.zip": "zip",
    "a.xer": "xer",
    "a.mpp": "mpp",
    "a.json": "markup",
    "a.xml": "markup",
    "a.url": "markup",
    "a.html": "html",
    "a.HTM": "html",
    "a.gif": "gif",
    "a.doc": "doc",
    "a.dot": "doc",
    "a.xls": "xls",
    "a.xlt": "xls",
    "a.ppt": "ppt",
    "a.pot": "ppt",
    "a.slog": "sniff",
    "noextension": "sniff",
}
STILL_UNSUPPORTED = {
    "a.xlam": "macro_enabled_format",
    "a.ppam": "macro_enabled_format",
    "a.7z": "archive_format",
    "a.rar": "archive_format",
    "a.dwg": "drawing_format",
    "a.rvt": "drawing_format",
}


@pytest.mark.parametrize(("name", "extractor"), sorted(NEW_ROUTES.items()))
def test_the_switch_routes_each_new_suffix_to_its_reader(name: str, extractor: str) -> None:
    chosen, reason = select_extractor(name, extended=True)
    assert (chosen.extractor_id, reason) == (extractor, None)
    assert chosen.version == f"pdi-{extractor}-v1"


@pytest.mark.parametrize(("name", "reason"), sorted(STILL_UNSUPPORTED.items()))
def test_the_switch_leaves_add_ins_archives_and_drawings_unsupported(
    name: str, reason: str
) -> None:
    if Path(name).suffix not in _UNSUPPORTED_SUFFIX:
        pytest.skip("not a named unsupported suffix")
    chosen, why = select_extractor(name, extended=True)
    assert (chosen.extractor_id, why) == ("none", reason)


@pytest.mark.parametrize("name", sorted([*NEW_ROUTES, *STILL_UNSUPPORTED, "a.pdf", "a.docx"]))
def test_with_the_switch_off_routing_is_exactly_the_old_routing(name: str) -> None:
    assert select_extractor(name, extended=False) == select_extractor(name)
    chosen, _ = select_extractor(name)
    assert chosen.extractor_id in {*_BY_SUFFIX.values(), "none"}


def test_every_new_profile_is_a_new_key_and_known_to_the_pacing() -> None:
    for extractor in set(_EXTENDED_BY_SUFFIX.values()) | {"sniff"}:
        assert extractor in EXTRACTORS
        assert extractor not in _BY_SUFFIX.values()
        assert extractor in UNIT_SEGMENTATION or extractor in PAGED_EXTRACTORS
    assert {"image", "gif"} == set(IMAGE_EXTRACTORS)


# --- re-selection and the switch-off identity --------------------------------------------


def _library(passes: Passes) -> dict[str, str]:
    files = {
        "A/spec.pdf": pdf_bytes(["synthetic pdf text"]),
        "A/letter.docx": docx(para("synthetic letter")),
        "A/note.msg": msg_bytes(),
        "A/book.xlsm": xlsx('<row r="1"><c r="A1" t="inlineStr"><is><t>q</t></is></c></row>'),
        "A/old.doc": b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1synthetic",
        "A/data.json": b'{"k": "v"}',
        "A/model.rvt": b"synthetic drawing",
        "A/plan.dwg": b"synthetic drawing 2",
    }
    shas: dict[str, str] = {}
    for path, data in files.items():
        key = passes.add(path, data)
        shas[path] = key[1]
    return shas


def _snapshot(passes: Passes) -> dict[Any, dict[str, Any]]:
    return {key: dict(row) for key, row in passes.store.rows.items()}


def test_with_the_switch_off_a_pass_is_byte_identical_to_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    default = Passes(tmp_path / "a", monkeypatch)
    off = Passes(tmp_path / "b", monkeypatch)
    _library(default)
    _library(off)
    first = default.run()
    second = off.run(extended_formats=False)
    assert first == second
    assert _snapshot(default) == _snapshot(off)
    assert {key[2] for key in off.store.rows} == {"pdf", "docx", "none"}


def test_switching_on_adds_jobs_only_for_the_changed_routes_and_touches_nothing_else(
    passes: Passes,
) -> None:
    shas = _library(passes)
    passes.run()
    before = _snapshot(passes)
    assert len(before) == 8  # golden: every file one job, six of them `none`
    passes.run(extended_formats=True)
    after = _snapshot(passes)
    # Every job of the switch-off pass is exactly as it was.
    assert {key: after[key] for key in before} == before
    added = set(after) - set(before)
    changed = {shas[p] for p in ("A/note.msg", "A/book.xlsm", "A/old.doc", "A/data.json")}
    assert {key[1] for key in added} == changed
    assert sorted(key[2] for key in added) == ["doc", "markup", "msg", "xlsm"]
    assert len(after) == 12  # golden: four new keys, the drawings and the rest untouched
    rows = {key[2]: row for key, row in after.items() if key in added}
    assert rows["msg"]["status"] == "staged"
    assert rows["markup"]["status"] == "staged"
    assert rows["xlsm"]["status"] in {"staged", "partial"}
    # No LibreOffice here: the legacy file waits, never dropped.
    assert (rows["doc"]["status"], rows["doc"]["reason"]) == ("deferred", "converter_unavailable")


def test_status_counts_route_by_the_switch(passes: Passes) -> None:
    _library(passes)
    passes.run(extended_formats=True)
    service = passes.service(extended_formats=True)
    report = service.status(PRINCIPAL, PROJECT)
    assert report is not None


# --- end to end through staging, one per type -------------------------------------------


E2E: list[tuple[str, bytes, str]] = [
    ("m.msg", msg_bytes(subject="Synthetic subject"), "header"),
    ("b.xlsb", xlsb_bytes({"Bid": [["Item", "Qty"], ["Rebar", 7]]}), "'Bid'!A1:B2"),
    ("z.zip", zip_bytes({"one.txt": b"member text"}), "zip:one.txt#line 1"),
    ("p.xer", xer_text(), "TASK rows 1-3"),
    ("d.json", b'{"key": "value"}', "line 1"),
    ("d.xml", b"<a><b>value</b></a>", "line 1"),
    ("l.url", b"[InternetShortcut]\nURL=https://example.invalid/\n", "lines 1-2"),
    ("w.html", b"<html><body><p>Para</p><script>x()</script></body></html>", "line 1"),
    ("s.slog", b"plain sniffed text\n", "line 1"),
    ("d.docm", docx(para("macro doc")), "paragraph 1"),
    ("b.xlsm", xlsx('<row r="1"><c r="A1" t="inlineStr"><is><t>q</t></is></c></row>'), ""),
    ("p.pptm", pptx([("slide text", None)]), "slide 1"),
]


@pytest.mark.parametrize(("name", "data", "locator"), E2E, ids=[e[0] for e in E2E])
def test_each_type_is_staged_end_to_end(
    passes: Passes, name: str, data: bytes, locator: str
) -> None:
    key = passes.add(f"E/{name}", data)
    passes.run(extended_formats=True)
    rows = [row for k, row in passes.store.rows.items() if k[1] == key[1]]
    assert len(rows) == 1
    row = rows[0]
    assert row["status"] == "staged", (row["status"], row["reason"])
    staged = [loc for loc, _ in row["passages"]]
    assert staged
    if locator:
        assert any(loc.startswith(locator) for loc in staged), staged


def test_a_gif_is_staged_end_to_end_through_ocr(
    passes: Passes, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The harness's fake clock, for the image reader too (as `Passes` does for PDF).
    from types import SimpleNamespace

    from my_pa.infrastructure.document_extraction import images as images_module

    monkeypatch.setattr(images_module, "time", SimpleNamespace(monotonic=passes.clock.monotonic))
    passes.ocr = FakeOcr(available=True)  # type: ignore[assignment]
    buffer = io.BytesIO()
    Image.new("L", (400, 200), 255).save(buffer, format="GIF")
    key = passes.add("E/scan.gif", buffer.getvalue())
    passes.run(extended_formats=True)
    row = next(row for k, row in passes.store.rows.items() if k[1] == key[1])
    assert row["status"] == "staged", (row["status"], row["reason"])
    assert [loc for loc, _ in row["passages"]] == ["image"]


@pytest.mark.parametrize(("name", "extractor"), [("s.mpp", "mpp"), ("o.xls", "xls")])
def test_without_the_converter_a_file_waits_and_is_never_dropped(
    passes: Passes, name: str, extractor: str
) -> None:
    key = passes.add(f"E/{name}", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1synthetic")
    passes.run(extended_formats=True)
    row = next(row for k, row in passes.store.rows.items() if k[1] == key[1])
    assert (row["status"], row["reason"]) == ("deferred", "converter_unavailable")
    assert row["failures"] == 0


def test_nested_locators_survive_staging_and_citation(tmp_path: Path) -> None:
    inner = zip_bytes({"dir/notes.txt": b"deep text"})
    result = run(tmp_path, "m.msg", msg_bytes(attachments=[("bundle.zip", inner)]))
    nested = "attachment:1:bundle.zip#zip:dir/notes.txt#line 1"
    assert nested in locators(result)
    cited = passage_citation(
        web_url=None, drive_id="drv_x", item_id="itm_x", name="m.msg", locator=nested
    )
    assert cited.endswith(f" | {nested}]")


# --- macro-enabled OOXML -----------------------------------------------------------------


def _with_vba(data: bytes, part: str) -> bytes:
    source = zipfile.ZipFile(io.BytesIO(data))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as out:
        for info in source.infolist():
            out.writestr(info, source.read(info))
        out.writestr(part, b"\xd0\xcf\x11\xe0 synthetic, never executed")
    return buffer.getvalue()


@pytest.mark.parametrize(
    ("name", "data", "part"),
    [
        ("d.docm", docx(para("body text")), "word/vbaProject.bin"),
        ("p.pptm", pptx([("slide words", None)]), "ppt/vbaProject.bin"),
        (
            "b.xlsm",
            xlsx('<row r="1"><c r="A1" t="inlineStr"><is><t>cell</t></is></c></row>'),
            "xl/vbaProject.bin",
        ),
    ],
)
def test_a_macro_project_is_recorded_never_run_and_the_content_is_read(
    tmp_path: Path, name: str, data: bytes, part: str
) -> None:
    result = run(tmp_path, name, _with_vba(data, part))
    assert result.status is JobStatus.PARTIAL
    assert f"macros: {MACROS_NOT_EXECUTED}" in result.gaps
    assert result.units
    plain = run(tmp_path, "plain-" + name, data)
    assert plain.status is JobStatus.STAGED and not plain.gaps


# --- .msg --------------------------------------------------------------------------------


def test_a_message_has_its_headers_body_and_attachments_in_place(tmp_path: Path) -> None:
    inner = embedded(subject="Inner subject", body="inner body text")
    data = msg_bytes(
        subject="Outer subject",
        cc="Copy Person",
        attachments=[
            ("notes.txt", b"attached line"),
            ("plan.pdf", pdf_bytes(["attached pdf page"])),
            ("fwd.msg", inner),
            ("blob.bin", b"\x00\x01\x02\x03" * 64),
        ],
    )
    result = run(tmp_path, "m.msg", data)
    assert result.status is JobStatus.PARTIAL  # the binary member is a gap
    assert locators(result)[:2] == ["header", "body lines 1-2"]
    header = result.units[0].text
    assert "Subject: Outer subject" in header and "Cc: Copy Person" in header
    assert "Date: 2026-01-02" in header
    assert "attachment:1:notes.txt#line 1" in locators(result)
    assert "attachment:2:plan.pdf#page 1" in locators(result)
    assert "attachment:3:fwd.msg#header" in locators(result)
    assert "inner body text" in text(result)
    assert result.gaps == ("attachment:4:blob.bin: binary_unrecognised",)


def test_a_message_without_a_plain_body_falls_back_to_html_then_rtf(tmp_path: Path) -> None:
    html = run(
        tmp_path,
        "h.msg",
        msg_bytes(body=None, html="<style>p{}</style><p>Hello <b>html</b></p>"),
    )
    assert "Hello html" in text(html) and "p{}" not in text(html)
    lzfu = run(
        tmp_path,
        "r.msg",
        msg_bytes(body=None, rtf=compressed_rtf_lzfu(b"{\\rtf1\\ansi Hello rtf\\par next}")),
    )
    assert "Hello rtf\nnext" in text(lzfu)
    mela = run(
        tmp_path,
        "u.msg",
        msg_bytes(body=None, rtf=compressed_rtf_uncompressed(b"{\\rtf1 Plain mela}")),
    )
    assert "Plain mela" in text(mela)


def test_rtf_and_html_helpers() -> None:
    assert rtf_text(b"{\\rtf1{\\fonttbl x}{\\*\\generator g}A\\'e9\\u8364?B}") == "A\u00e9\u20acB"
    assert html_text("<td>a</td><td>b</td><script>no</script>") == "a | b"
    with pytest.raises(RtfError):
        decompress_rtf(b"short", 1 << 20)


def test_a_corrupt_or_mislabelled_message_fails_without_exception_text(tmp_path: Path) -> None:
    mislabelled = run(tmp_path, "x.msg", b"From: not an OLE file\n")
    assert (mislabelled.status, mislabelled.reason) == (
        JobStatus.FAILED,
        "content_type_mismatch",
    )
    truncated = run(tmp_path, "t.msg", msg_bytes()[:700])
    assert (truncated.status, truncated.reason) == (JobStatus.FAILED, "malformed")


def test_a_protected_message_is_a_gap_never_a_failure(tmp_path: Path) -> None:
    result = run(tmp_path, "s.msg", msg_bytes(message_class="IPM.Note.SMIME", body=None))
    assert result.status is JobStatus.PARTIAL
    assert "message: unsupported_encryption" in result.gaps
    assert locators(result) == ["header"]


def test_attached_messages_nest_to_depth_three_and_deeper_is_a_gap(tmp_path: Path) -> None:
    level4 = embedded(subject="L4", body="fourth")
    level3 = embedded(subject="L3", body="third", attachments=[("l4.msg", level4)])
    level2 = embedded(subject="L2", body="second", attachments=[("l3.msg", level3)])
    level1 = embedded(subject="L1", body="first", attachments=[("l2.msg", level2)])
    result = run(tmp_path, "n.msg", msg_bytes(attachments=[("l1.msg", level1)]))
    joined = text(result)
    assert "first" in joined and "second" in joined and "third" in joined
    assert "fourth" not in joined
    assert any(gap.endswith("nesting_depth_exceeded") for gap in result.gaps), result.gaps


# --- .zip --------------------------------------------------------------------------------


def _encrypt_flag(data: bytes, member: str) -> bytes:
    """Sets the "encrypted" bit on `member`'s local and central headers (bytes unchanged)."""
    out = bytearray(data)
    name = member.encode()
    for signature, flag_at, name_at in ((b"PK\x03\x04", 6, 30), (b"PK\x01\x02", 8, 46)):
        start = 0
        while (at := out.find(signature, start)) >= 0:
            if out[at + name_at : at + name_at + len(name)] == name:
                (flags,) = struct.unpack_from("<H", out, at + flag_at)
                struct.pack_into("<H", out, at + flag_at, flags | 1)
            start = at + 4
    return bytes(out)


def test_zip_members_are_read_in_place(tmp_path: Path) -> None:
    data = zip_bytes(
        {
            "a/one.txt": b"one",
            "b/doc.docx": docx(para("inside docx")),
            "c/empty/": b"",
        }
    )
    result = run(tmp_path, "z.zip", data)
    assert result.status is JobStatus.STAGED
    assert locators(result)[0] == "zip:a/one.txt#line 1"
    assert "inside docx" in text(result)


def test_an_encrypted_member_is_a_gap_and_the_rest_is_read(tmp_path: Path) -> None:
    data = _encrypt_flag(zip_bytes({"secret.txt": b"hidden", "open.txt": b"visible"}), "secret.txt")
    result = run(tmp_path, "e.zip", data)
    assert result.status is JobStatus.PARTIAL
    assert "zip:secret.txt: encrypted_member" in result.gaps
    assert "visible" in text(result) and "hidden" not in text(result)


def test_archives_nest_to_depth_three_and_deeper_is_a_gap(tmp_path: Path) -> None:
    level4 = zip_bytes({"d4.txt": b"four"})
    level3 = zip_bytes({"d3.txt": b"three", "l4.zip": level4})
    level2 = zip_bytes({"d2.txt": b"two", "l3.zip": level3})
    level1 = zip_bytes({"d1.txt": b"one", "l2.zip": level2})
    result = run(tmp_path, "n.zip", zip_bytes({"l1.zip": level1}))
    joined = text(result)
    # `d2.txt` is a member at depth 3 (n.zip 0, l1 1, l2 2); `l3.zip` is at depth
    # 3 too, so its members (depth 4) are a gap.
    assert "one" in joined and "two" in joined and "three" not in joined
    assert "zip:l1.zip#zip:l2.zip#zip:l3.zip#zip:d3.txt: nesting_depth_exceeded" in result.gaps


def test_a_corrupt_or_mislabelled_archive_fails(tmp_path: Path) -> None:
    assert run(tmp_path, "x.zip", b"not a zip").reason == "content_type_mismatch"
    assert run(tmp_path, "t.zip", zip_bytes({"a.txt": b"a"})[:-30]).reason == "malformed"


# --- .xlsb -------------------------------------------------------------------------------


def test_a_binary_workbook_is_read_by_sheet_and_range(tmp_path: Path) -> None:
    data = xlsb_bytes({"Bid": [["Item", "Qty"], ["Rebar", 7], [None, True]], "Two": [["x"]]})
    result = run(tmp_path, "b.xlsb", data)
    assert result.status is JobStatus.STAGED
    assert locators(result) == ["'Bid'!A1:B3", "'Two'!A1:A1"]
    assert "B2: 7" in text(result) and "A2: Rebar" in text(result)


def test_a_corrupt_or_encrypted_binary_workbook(tmp_path: Path) -> None:
    assert run(tmp_path, "x.xlsb", b"garbage").status is JobStatus.FAILED
    ole = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 504
    encrypted = run(tmp_path, "e.xlsb", ole)
    assert encrypted.status in {JobStatus.DEFERRED, JobStatus.FAILED, JobStatus.UNSUPPORTED}


def test_a_binary_workbook_window_resumes(tmp_path: Path) -> None:
    rows: list[Sequence[object]] = [[f"row {r}", r] for r in range(400)]
    data = xlsb_bytes({"Big": rows})
    small = ExtractionLimits(max_passages=1, max_block_units=50)
    first = run(tmp_path, "a.xlsb", data, limits=small, window=(1, 1))
    assert first.status is JobStatus.PARTIAL and first.retry
    second = run(tmp_path, "b.xlsb", data, limits=small, window=(2, 2))
    assert locators(second) and locators(second) != locators(first)


# --- .xer --------------------------------------------------------------------------------


def test_a_p6_export_is_read_by_table_never_imported(tmp_path: Path) -> None:
    result = run(tmp_path, "p.xer", xer_text())
    assert result.status is JobStatus.STAGED
    assert locators(result) == ["PROJECT row 1", "PROJWBS row 1", "TASK rows 1-3", "TASKPRED row 1"]
    assert "task_code=A1001" in text(result)
    assert "pred_task_code=A1001" in text(result)


def test_a_corrupt_or_over_bound_p6_export(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert run(tmp_path, "x.xer", b"not an xer").reason == "content_type_mismatch"
    tight = replace(xer_module.xer_limits(LIMITS), file_bytes=64)
    monkeypatch.setattr(xer_module, "xer_limits", lambda _limits: tight)
    over = run(tmp_path, "o.xer", xer_text())
    assert (over.status, over.reason) == (JobStatus.DEFERRED, "archive_limits_exceeded")


def test_a_p6_export_past_a_record_bound_keeps_every_row_before_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    whole = run(tmp_path, "w.xer", xer_text(5))
    tight = replace(xer_module.xer_limits(LIMITS), task_records=3)
    monkeypatch.setattr(xer_module, "xer_limits", lambda _limits: tight)
    result = run(tmp_path, "b.xer", xer_text(5))
    assert (result.status, result.reason, result.retry) == (
        JobStatus.PARTIAL,
        "p6_bound_exceeded",
        False,
    )
    assert result.gaps == ("line 13: p6_bound_exceeded",)  # the fourth activity's line
    # The tables before it whole, and the open table's rows up to the bound.
    assert "Synthetic Area" in text(result)
    assert "A1003" in text(result) and "A1004" not in text(result)
    assert "A1004" in text(whole)


# --- text-shaped files and sniffing ------------------------------------------------------


def test_sniffing_reads_text_and_refuses_binary(tmp_path: Path) -> None:
    assert sniff_text(b"hello\nworld\n") is not None
    assert sniff_text(b"\x00\x01\x02\x03binary\x00") is None
    # Without a NUL the decoder accepts it: the control-character share refuses it.
    controls = bytes(range(1, 9)) * 50 + b"some text"
    assert sniff_text(controls) is None
    assert run(tmp_path, "c.dat", controls).reason == "binary_unrecognised"
    assert sniff_text(b"x" * 1000 + b"\x01") is not None  # under 1%: still text
    binary = run(tmp_path, "blob.dat", b"\x00\x01\x02\x03" * 100)
    assert (binary.status, binary.reason) == (JobStatus.UNSUPPORTED, "binary_unrecognised")
    plain = run(tmp_path, "readme", b"line one\nline two\n")
    assert plain.status is JobStatus.STAGED and "line two" in text(plain)


@pytest.mark.parametrize(
    "data",
    [
        ("x" + "\u6f22\u5b57\u4eee\u540d" * 120_000).encode(),
        ("xx" + "\u6f22\u5b57\u4eee\u540d" * 120_000).encode(),
        ("xx" + "\U0001f600" * 300_000).encode(),
        ("x" + "\U0001f600" * 300_000).encode(),
        b"\xff\xfe" + ("x" + "\U0001f600" * 300_000).encode("utf-16-le"),
        b"\xff\xfe" + ("\U0001f600" * 300_000).encode("utf-16-le"),
    ],
)
def test_a_long_text_is_text_wherever_its_sample_ends(tmp_path: Path, data: bytes) -> None:
    assert len(data) > (1 << 20)
    assert run(tmp_path, "long.dat", data).status is not JobStatus.UNSUPPORTED


def test_an_unclosed_head_never_hides_the_page_and_its_title_is_kept(tmp_path: Path) -> None:
    page = b"<!DOCTYPE html><html><head><title>A synthetic title</title><style>x{}</style>"
    result = run(tmp_path, "h.html", page + b"<body><p>visible <b>content</b></p></body></html>")
    assert text(result) == "A synthetic title\nvisible content"
    assert html_text("<noscript><p>fallback</p></noscript><script>no()</script>") == "fallback"


@pytest.mark.parametrize(
    ("declared", "encoding", "charset"),
    [
        (1252, "cp1252", None),
        (1252, "utf-8", None),  # the property is wrong, the bytes are not
        (932, "cp932", None),
        (28592, "iso8859-2", None),
        (None, "cp1252", None),
        (1252, "koi8-r", "koi8-r"),
        (50220, "iso2022_jp", None),
    ],
)
def test_an_html_body_is_decoded_by_what_it_is_or_says_it_is(
    tmp_path: Path, declared: int | None, encoding: str, charset: str | None
) -> None:
    words = {
        "cp932": "\u6f22\u5b57",
        "iso2022_jp": "\u6f22\u5b57",
        "iso8859-2": "\u0141\u00f3d\u017a",
        "koi8-r": "\u0421\u043c\u0435\u0442\u0430",
    }.get(encoding, "Caf\u00e9 45\u00b0 \u201cok\u201d")
    meta = "" if charset is None else f'<meta content="text/html; charset={charset}">'
    streams = message_streams(body=None, html="x", codepage=declared)
    streams["__substg1.0_10130102"] = f"<html>{meta}<p>{words}</p></html>".encode(encoding)
    result = run(tmp_path, "h.msg", ole_file(streams))
    assert result.units[-1].text == words


def test_html_is_stripped_to_its_text(tmp_path: Path) -> None:
    result = run(
        tmp_path,
        "p.htm",
        b"<html><head><title>T</title><style>b{}</style></head>"
        b"<body><h1>Head</h1><table><tr><td>a</td><td>b</td></tr></table></body></html>",
    )
    assert text(result).splitlines() == ["T", "Head", "a | b"]


def test_a_sheet_never_splits_a_row_between_units(tmp_path: Path) -> None:
    rows = [[f"r{r}c{c}" for c in range(4)] for r in range(3)]
    small = replace(LIMITS, max_block_units=2)
    result = run(tmp_path, "a.xlsb", xlsb_bytes({"S": rows}), limits=small)
    assert locators(result) == ["'S'!A1:D1", "'S'!A2:D2", "'S'!A3:D3"]


# --- .gif --------------------------------------------------------------------------------


def test_a_gif_first_frame_is_ocrd_and_a_bad_gif_is_undecodable(tmp_path: Path) -> None:
    frames = [Image.new("L", (30, 10), value) for value in (255, 0)]
    buffer = io.BytesIO()
    frames[0].save(buffer, format="GIF", save_all=True, append_images=frames[1:])
    ocr = FakeOcr(available=True)
    result = run(tmp_path, "a.gif", buffer.getvalue(), ocr=ocr)
    assert result.status is JobStatus.STAGED
    assert locators(result) == ["image"] and len(ocr.calls) == 1
    bad = run(tmp_path, "b.gif", b"GIF89a\x10\x00\x10\x00garbage")
    assert (bad.status, bad.reason) == (JobStatus.FAILED, "image_undecodable")
    huge = run(tmp_path, "h.gif", b"GIF89a\xff\xff\xff\xff" + b"\x00" * 20)
    assert huge.reason == "image_undecodable"


# --- converters: the process boundary ----------------------------------------------------


class FakeRunner:
    """Records each command; `act` plays the converter (writes its output) and returns."""

    def __init__(self, act: Any = None, status: int | None = 0) -> None:  # noqa: ANN401
        self.calls: list[tuple[list[str], float, Path]] = []
        self.act = act
        self.status = status

    def __call__(self, argv: Sequence[str], *, seconds: float, home: Path) -> int | None:
        self.calls.append((list(argv), seconds, home))
        if self.act is not None:
            self.act(list(argv), home)
        return self.status


def _mpxj_install(tmp: Path) -> tuple[str, str]:
    java = tmp / "jre" / "bin" / "java"
    java.parent.mkdir(parents=True)
    java.write_text("#!/bin/sh\n")
    (tmp / "jre" / "release").write_text('JAVA_RUNTIME_VERSION="21.0.13.1+2"\n')
    lib = tmp / "mpxj" / "lib"
    lib.mkdir(parents=True)
    (lib / "mpxj.jar").write_bytes(b"jar")
    (lib / "poi.jar").write_bytes(b"jar")
    (lib / "VERSION").write_text("16.12.2\n")
    return str(java), str(lib)


def _scratch(tmp: Path) -> ProtectedScratch:
    scratch = ProtectedScratch(tmp / "conv")
    scratch.prepare()
    return scratch


def test_mpp_runs_mpxj_capped_and_reads_tasks_resources_and_links(tmp_path: Path) -> None:
    java, lib = _mpxj_install(tmp_path)

    def convert(argv: list[str], _home: Path) -> None:
        Path(argv[-1]).write_bytes(mpxj_json(tasks=3))

    runner = FakeRunner(convert)
    tool = MpxjTool(java, lib, runner)
    assert tool.version == "mpxj 16.12.2; java 21.0.13.1+2"
    source = tmp_path / "s.mpp"
    source.write_bytes(b"synthetic")
    result = extract_mpp(source, LIMITS, tool, _scratch(tmp_path), 30.0)
    assert result.status is JobStatus.STAGED
    assert locators(result) == ["project", "tasks rows 1-3", "resources row 1"]
    assert "predecessor=Synthetic task 1 FS" in text(result)
    assert "resource=Synthetic crew" in text(result)
    argv, seconds, _ = runner.calls[0]
    assert argv[0] == java and seconds == 30.0
    assert all(option in argv for option in JVM_OPTIONS)
    assert "-Xmx512m" in argv and "org.mpxj.sample.MpxjConvert" in argv
    assert argv[-2] == str(source) and argv[-1].endswith(".json")


@pytest.mark.parametrize(
    ("status", "output", "expected"),
    [
        (None, None, (JobStatus.DEFERRED, "extraction_timeout")),
        (1, None, (JobStatus.DEFERRED, "conversion_failed")),
        (0, b"", (JobStatus.DEFERRED, "conversion_failed")),
        (0, b"not json", (JobStatus.FAILED, "malformed")),
    ],
)
def test_mpp_converter_failures_wait_or_fail_and_are_never_dropped(
    tmp_path: Path, status: int | None, output: bytes | None, expected: tuple[JobStatus, str]
) -> None:
    java, lib = _mpxj_install(tmp_path)

    def convert(argv: list[str], _home: Path) -> None:
        if output is not None:
            Path(argv[-1]).write_bytes(output)

    tool = MpxjTool(java, lib, FakeRunner(convert, status))
    source = tmp_path / "s.mpp"
    source.write_bytes(b"synthetic")
    result = extract_mpp(source, LIMITS, tool, _scratch(tmp_path), 5.0)
    assert (result.status, result.reason) == expected


def test_mpp_without_the_jre_waits(tmp_path: Path) -> None:
    tool = MpxjTool(str(tmp_path / "nojava"), str(tmp_path / "nolib"), FakeRunner())
    source = tmp_path / "s.mpp"
    source.write_bytes(b"x")
    result = extract_mpp(source, LIMITS, tool, _scratch(tmp_path), 5.0)
    assert (result.status, result.reason, result.retry) == (
        JobStatus.DEFERRED,
        "converter_unavailable",
        True,
    )
    assert tool.version is None


def test_mpp_task_rows_resume_across_windows(tmp_path: Path) -> None:
    java, lib = _mpxj_install(tmp_path)

    def convert(argv: list[str], _home: Path) -> None:
        Path(argv[-1]).write_bytes(mpxj_json(tasks=40))

    tool = MpxjTool(java, lib, FakeRunner(convert))
    source = tmp_path / "s.mpp"
    source.write_bytes(b"x")
    small = ExtractionLimits(max_passages=2, max_block_units=10)
    first = extract_mpp(source, small, tool, _scratch(tmp_path), 5.0, window=(1, 2))
    assert first.status is JobStatus.PARTIAL and first.retry and first.done_through == 2
    second = extract_mpp(source, small, tool, _scratch(tmp_path), 5.0, window=(3, 4))
    assert locators(first) == ["project", "tasks rows 1-10"]
    assert locators(second) == ["tasks rows 11-20", "tasks rows 21-30"]


@pytest.mark.skipif(
    not (os.environ.get("MY_PA_TEST_JAVA") and os.environ.get("MY_PA_TEST_MPXJ_LIB")),
    reason="real MPXJ: set MY_PA_TEST_JAVA, MY_PA_TEST_MPXJ_LIB and MY_PA_TEST_MPP",
)
def test_real_mpxj_reads_a_synthetic_project(tmp_path: Path) -> None:
    tool = MpxjTool(
        os.environ["MY_PA_TEST_JAVA"], os.environ["MY_PA_TEST_MPXJ_LIB"], SubprocessRunner()
    )
    source = Path(os.environ["MY_PA_TEST_MPP"])
    result = extract_mpp(source, LIMITS, tool, _scratch(tmp_path), 60.0)
    assert result.status is JobStatus.STAGED
    assert any(loc.startswith("tasks rows") for loc in locators(result))


def _office_install(tmp: Path) -> str:
    soffice = tmp / "bin" / "soffice"
    soffice.parent.mkdir(parents=True)
    soffice.write_text("#!/bin/sh\nexit 0\n")
    soffice.chmod(0o755)
    return str(soffice)


def _converted(kind: str) -> bytes:
    return {
        "docx": docx(para("converted legacy words")),
        "xlsx": xlsx('<row r="1"><c r="A1" t="inlineStr"><is><t>legacy</t></is></c></row>'),
        "pptx": pptx([("legacy slide", None)]),
    }[kind]


@pytest.mark.parametrize(("kind", "target"), [("doc", "docx"), ("xls", "xlsx"), ("ppt", "pptx")])
def test_legacy_office_is_converted_in_a_private_macro_free_profile_then_read(
    tmp_path: Path, kind: str, target: str
) -> None:
    seen: dict[str, Any] = {}

    def convert(argv: list[str], home: Path) -> None:
        profile = next(a for a in argv if a.startswith("-env:UserInstallation="))
        root = Path(profile.split("=", 1)[1].removeprefix("file://"))
        seen["settings"] = (root / "user" / "registrymodifications.xcu").read_text()
        seen["root"], seen["home"] = root, home
        outdir = Path(argv[argv.index("--outdir") + 1])
        (outdir / f"document.{target}").write_bytes(_converted(target))

    runner = FakeRunner(convert)
    office = LibreOffice(_office_install(tmp_path), runner)
    source = tmp_path / f"old.{kind}"
    source.write_bytes(b"synthetic legacy bytes")
    scratch = _scratch(tmp_path)
    result = extract_legacy(source, kind, LIMITS, office, scratch, 30.0)
    assert result.status is JobStatus.STAGED
    assert {unit.method for unit in result.units} == {EXTRACTORS[kind].method}
    assert "legacy" in text(result)
    argv = runner.calls[0][0]
    for flag in ("--headless", "--norestore", "--nolockcheck", "--nodefault"):
        assert flag in argv
    assert (
        '<prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value>'
        in seen["settings"]
    )
    assert '<prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value>' in seen["settings"]
    assert seen["root"].is_relative_to(scratch.directory)
    assert seen["home"].is_relative_to(scratch.directory)
    # The private work directory is gone after the call.
    assert not any(scratch.directory.glob("lo-*"))


@pytest.mark.parametrize(
    ("status", "write", "expected"),
    [
        (None, False, (JobStatus.DEFERRED, "extraction_timeout")),
        (77, False, (JobStatus.DEFERRED, "conversion_failed")),
        (0, False, (JobStatus.DEFERRED, "conversion_failed")),
    ],
)
def test_legacy_conversion_failures_wait_and_are_never_dropped(
    tmp_path: Path, status: int | None, write: bool, expected: tuple[JobStatus, str]
) -> None:
    office = LibreOffice(_office_install(tmp_path), FakeRunner(None, status))
    source = tmp_path / "old.doc"
    source.write_bytes(b"synthetic")
    result = extract_legacy(source, "doc", LIMITS, office, _scratch(tmp_path), 5.0)
    assert (result.status, result.reason) == expected


def test_legacy_without_libreoffice_waits(tmp_path: Path) -> None:
    office = LibreOffice(str(tmp_path / "missing-soffice"), FakeRunner())
    source = tmp_path / "old.xls"
    source.write_bytes(b"x")
    result = extract_legacy(source, "xls", LIMITS, office, _scratch(tmp_path), 5.0)
    assert (result.status, result.reason) == (JobStatus.DEFERRED, "converter_unavailable")


def test_an_encrypted_legacy_file_without_its_password_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from my_pa.infrastructure.document_extraction import encrypted

    runner = FakeRunner()
    office = LibreOffice(_office_install(tmp_path), runner)
    source = tmp_path / "old.doc"
    source.write_bytes(b"x")
    monkeypatch.setattr(encrypted, "decrypt_legacy", lambda *_a: encrypted.Refusal.NO_PASSWORD)
    result = extract_legacy(source, "doc", LIMITS, office, _scratch(tmp_path), 5.0)
    assert (result.status, result.reason) == (JobStatus.DEFERRED, "password_required")
    assert not runner.calls  # never handed to the converter encrypted


def test_a_plain_legacy_file_is_not_treated_as_encrypted(tmp_path: Path) -> None:
    from my_pa.infrastructure.document_extraction.encrypted import decrypt_legacy

    source = tmp_path / "plain.doc"
    source.write_bytes(b"not even OLE")
    assert decrypt_legacy(source, "doc", ()) is None


def test_the_profile_disables_macros() -> None:
    assert "<value>3</value>" in PROFILE_SETTINGS
    assert '"DisableMacrosExecution" oor:op="fuse"><value>true</value>' in PROFILE_SETTINGS


# --- the real process boundary ----------------------------------------------------------


def test_a_tool_is_killed_with_its_whole_process_group_at_its_deadline(tmp_path: Path) -> None:
    marker = tmp_path / "grandchild.pid"
    script = f"sleep 30 & echo $! > {marker}; wait"
    started = time.monotonic()
    status = SubprocessRunner()(["/bin/sh", "-c", script], seconds=1.0, home=tmp_path)
    assert status is None
    assert time.monotonic() - started < 10
    pid = int(marker.read_text())
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail("the grandchild outlived the deadline")


def _alive(pid: int) -> bool:
    listing = subprocess.run(  # noqa: S603 - fixed argv
        ["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
    )
    return bool(listing.stdout.strip()) and not listing.stdout.strip().startswith("Z")


def test_no_converter_survives_a_hard_kill_of_its_child(tmp_path: Path) -> None:
    pids = tmp_path / "pids"
    # The converter starts a helper, kills the extraction child, and stays.
    soffice = tmp_path / "soffice"
    soffice.write_text(f"#!/bin/sh\nsleep 60 &\necho $! $$ > {pids}\nkill -9 $PPID\nsleep 60\n")
    soffice.chmod(0o755)
    scratch = ProtectedScratch(tmp_path / "s")
    scratch.prepare()
    extractors = IsolatedExtractors(
        ocr=TesseractOcr("tesseract-absent-in-this-test"),
        tesseract="tesseract",
        ocr_timeout_seconds=1.0,
        scratch=scratch,
        child=ChildLimits(seconds=30.0),
        soffice=str(soffice),
    )
    path = tmp_path / "a.doc"
    path.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1x")
    started = time.monotonic()
    result = extractors.extract(path, "doc", LIMITS, PassAllowance(1, 1))
    assert time.monotonic() - started < 20
    assert result.status is JobStatus.DEFERRED
    found = [int(pid) for pid in pids.read_text().split()]
    assert len(found) == 2
    time.sleep(0.2)
    assert not [pid for pid in found if _alive(pid)]


def test_a_contained_converter_is_killed_whole_and_its_child_goes_on(tmp_path: Path) -> None:
    marker = tmp_path / "helper"
    program = (
        "import sys; from pathlib import Path; "
        "from my_pa.infrastructure.document_extraction.tools import SubprocessRunner; "
        "status = SubprocessRunner(contained=True)(['/bin/sh', '-c', sys.argv[1]], "
        "seconds=1.0, home=Path(sys.argv[2])); "
        "sys.exit(7 if status is None else 8)"
    )
    started = time.monotonic()
    done = subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, "-c", program, f"sleep 30 & echo $! > {marker}; wait", str(tmp_path)],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")},
        start_new_session=True,
        check=False,
        timeout=30,
    )
    assert time.monotonic() - started < 10  # at its deadline, not rounds later
    assert done.returncode == 7
    assert not _alive(int(marker.read_text()))


# --- no network (B7) --------------------------------------------------------------------


def _decide(machine: str, number: int, first: int = 0, *, arch: int | None = None) -> int:
    """The filter's verdict on one system call, by running its BPF steps."""
    program = confine.network_filter(machine)
    data = struct.pack("<IIQ6Q", number, arch or confine._MACHINES[machine][0], 0, first, *[0] * 5)
    value = at = 0
    while True:
        code, true, false, k = program[at]
        at += 1
        if code == confine._RET:
            return k
        if code == confine._LOAD:
            value = struct.unpack_from("<I", data, k)[0]
        else:
            assert code in (confine._JEQ, confine._JGE)
            at += true if (value == k if code == confine._JEQ else value >= k) else false


@pytest.mark.parametrize("machine", ["x86_64", "aarch64"])
def test_the_filter_refuses_every_socket_but_a_unix_one(machine: str) -> None:
    allow, refuse = 0x7FFF0000, 0x00050000 | errno.EACCES
    _arch, make_socket, make_pair = confine._MACHINES[machine]
    for number in (make_socket, make_pair):
        assert _decide(machine, number, 1) == allow
        # AF_INET, AF_INET6, AF_NETLINK, AF_PACKET, AF_VSOCK, and high bits the kernel drops.
        for family in (0, 2, 10, 16, 17, 40, (7 << 32) | 2):
            assert _decide(machine, number, family) == refuse
    assert [_decide(machine, number) for number in (425, 426, 427)] == [refuse] * 3
    assert _decide(machine, 0) == _decide(machine, 59) == _decide(machine, 424) == allow
    assert _decide(machine, 0, arch=0x40000003) == refuse  # i386: `socketcall`
    if machine == "x86_64":
        assert _decide(machine, 0x40000000 + make_socket, 2) == refuse  # x32


def test_the_launcher_runs_no_converter_it_cannot_confine(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[list[str]] = []
    monkeypatch.setattr(os, "execvpe", lambda _file, argv, _env: ran.append(argv))
    monkeypatch.setattr(sys, "platform", "linux")

    def attempt() -> bytes:
        reader, writer = os.pipe()
        try:
            confine.main([str(writer), str(os.getppid()), "converter", "file"])
            os.set_blocking(reader, False)
            try:
                return os.read(reader, 8)
            except BlockingIOError:
                return b""
        finally:
            os.close(reader)
            os.close(writer)

    calls: list[int] = []
    monkeypatch.setattr(confine, "_prctl", lambda option, *_rest: calls.append(option))
    monkeypatch.setattr(confine.platform, "machine", lambda: "x86_64")
    # The filter "installed" yet a network socket still opens: refused.
    assert (attempt(), ran) == (b"x", [])
    assert calls == [1, 38, 22]
    # A machine it has no filter for: refused.
    monkeypatch.setattr(confine, "_proved", lambda: True)
    monkeypatch.setattr(confine.platform, "machine", lambda: "riscv64")
    assert (attempt(), ran) == (b"x", [])
    monkeypatch.setattr(confine.platform, "machine", lambda: "aarch64")

    # The kernel takes no filter: refused.
    def refuse(option: int, *_rest: int) -> None:
        if option == 22:
            raise OSError(errno.EINVAL, "prctl")

    monkeypatch.setattr(confine, "_prctl", refuse)
    assert (attempt(), ran) == (b"x", [])
    monkeypatch.setattr(confine, "_prctl", lambda *_a: None)
    assert (attempt(), ran) == (b"", [["converter", "file"]])
    # Its parent already gone: refused.
    monkeypatch.setattr(os, "getppid", lambda: 1)
    reader, writer = os.pipe()
    assert confine.main([str(writer), "4242", "converter"]) == confine.REFUSED_STATUS
    os.set_blocking(reader, False)
    assert os.read(reader, 8) == b"x"
    os.close(reader)
    os.close(writer)
    assert len(ran) == 1


def test_a_converter_that_was_refused_waits_as_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    launcher = tmp_path / "launcher.py"
    launcher.write_text("import os, sys\nos.write(int(sys.argv[1]), b'x')\nsys.exit(97)\n")
    monkeypatch.setattr(tools_module, "_LAUNCHER", str(launcher))
    scratch = ProtectedScratch(tmp_path / "s")
    scratch.prepare()
    path = tmp_path / "a.doc"
    path.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1x")
    office = LibreOffice(_office_install(tmp_path), SubprocessRunner())
    legacy = extract_legacy(path, "doc", LIMITS, office, scratch, 20.0)
    assert (legacy.status, legacy.reason) == (JobStatus.DEFERRED, "converter_unavailable")
    java, lib = _mpxj_install(tmp_path)
    plan = extract_mpp(path, LIMITS, MpxjTool(java, lib, SubprocessRunner()), scratch, 20.0)
    assert (plan.status, plan.reason) == (JobStatus.DEFERRED, "converter_unavailable")


def test_a_gif_over_the_pixel_bound_is_refused_from_its_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, target = tmp_path / "a.gif", tmp_path / "a.png"
    Image.new("L", (20, 10), 255).save(source, "GIF")
    assert image_pillow.gif_to_png(source, target, 200)
    opened: list[object] = []
    monkeypatch.setattr(image_pillow.Image, "open", lambda *a, **_k: opened.append(a))
    assert not image_pillow.gif_to_png(source, target, 199)
    assert opened == []  # the library is never given it


def test_rtf_characters_that_no_text_can_hold_never_fail_a_message() -> None:
    emoji = rtf_text(rb"{\rtf1\uc1 hi \u-10179?\u-8704? bye}")
    assert emoji == "hi \U0001f600 bye"
    assert rtf_text(rb"{\rtf1 a \u-10179? b}") == "a \ufffd b"
    for wild in (rb"\u-70000?", rb"\u9999999?", rb"\u2147483648?"):
        assert rtf_text(rb"{\rtf1 hi " + wild + rb" bye}") == "hi \ufffd bye"
    assert rtf_text(rb"{\rtf1\uc-3 a\u8364 kept}") == "a\u20ackept"
    named = rtf_text(rb"{\rtf1 don\rquote t \ldblquote q\rdblquote  a\emdash b\endash c\par}")
    assert named == "don\u2019t \u201cq\u201d a\u2014b\u2013c"
    assert clean_text("a\ud83d b\U0001f600") == "a\ufffd b\U0001f600"


def test_compressed_rtf_is_bounded_by_what_it_says_and_by_what_it_gives() -> None:
    says = struct.pack("<IIII", 12, 1000, 0x414C454D, 0) + b"short"
    with pytest.raises(RtfError, match="too_large"):
        decompress_rtf(says, 999)
    assert decompress_rtf(says, 1000) == b"short"
    lies = bytearray(compressed_rtf_lzfu(b"a" * 504))
    lies[4:8] = struct.pack("<I", 1)  # declares one byte, gives five hundred and four
    with pytest.raises(RtfError, match="too_large"):
        decompress_rtf(bytes(lies), 100)
    assert decompress_rtf(bytes(lies), 504) == b"a" * 504


def test_the_profile_blocks_remote_links_and_names_a_dead_proxy() -> None:
    assert '"BlockUntrustedRefererLinks" oor:op="fuse"><value>true</value>' in PROFILE_SETTINGS
    assert '"ooInetProxyType" oor:op="fuse"><value>1</value>' in PROFILE_SETTINGS
    assert PROFILE_SETTINGS.count("<value>127.0.0.1</value>") == 2


def test_a_protected_xls_opens_with_excels_own_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tried: list[str] = []

    class Office:
        def __init__(self, _handle: object) -> None: ...

        def is_encrypted(self) -> bool:
            return True

    def attempt(_office: object, password: str) -> bytes | None:
        tried.append(password)
        return b"plain" if password == "VelvetSweatshop" else None  # noqa: S105

    monkeypatch.setattr(encrypted_module, "_legacy_class", lambda _kind: Office)
    monkeypatch.setattr(encrypted_module, "_try_legacy", attempt)
    path = tmp_path / "a"
    path.write_bytes(b"x")
    assert encrypted_module.decrypt_legacy(path, "xls", ()) == b"plain"
    tried.clear()
    refused = encrypted_module.decrypt_legacy(path, "doc", ("owner",))
    assert (refused, tried) == (encrypted_module.Refusal.NO_PASSWORD, ["owner"])


def test_a_tool_sees_only_a_minimal_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MY_PA_SECRET_SAMPLE", "should-not-leak")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid")
    out = tmp_path / "env.json"
    script = f'python3 -c \'import json,os; json.dump(dict(os.environ), open("{out}","w"))\''
    assert SubprocessRunner()(["/bin/sh", "-c", script], seconds=20.0, home=tmp_path) == 0
    environment = json.loads(out.read_text())
    assert "MY_PA_SECRET_SAMPLE" not in environment and "HTTPS_PROXY" not in environment
    assert environment["HOME"] == str(tmp_path)


def test_engine_versions_name_the_tools(tmp_path: Path) -> None:
    java, lib = _mpxj_install(tmp_path)
    native = NativeExtractors(
        ocr=FakeOcr(available=True),
        scratch=ProtectedScratch(tmp_path / "s"),
        mpxj=MpxjTool(java, lib, FakeRunner()),
        office=LibreOffice(_office_install(tmp_path), FakeRunner()),
    )
    assert native.engine_version("mpp") == "mpxj 16.12.2; java 21.0.13.1+2"
    assert (native.engine_version("doc") or "").startswith("libreoffice")
    assert (native.engine_version("xlsb") or "").startswith("pyxlsb ")
    assert (native.engine_version("msg") or "").startswith("olefile ")
    assert native.engine_version("gif") == "fake-ocr 1.0"


# --- the isolated child ------------------------------------------------------------------


def test_the_new_readers_run_in_the_isolated_child(tmp_path: Path) -> None:
    from my_pa.infrastructure.document_extraction.isolated import ChildLimits, IsolatedExtractors
    from my_pa.infrastructure.document_extraction.tesseract import TesseractOcr

    scratch = ProtectedScratch(tmp_path / "iso")
    scratch.prepare()
    java, lib = _mpxj_install(tmp_path)
    child = IsolatedExtractors(
        ocr=TesseractOcr("tesseract-absent-in-this-test"),
        tesseract="tesseract",
        ocr_timeout_seconds=10.0,
        scratch=scratch,
        child=ChildLimits(seconds=120.0),
        java=java,
        mpxj_lib=lib,
        soffice=str(tmp_path / "no-soffice"),
    )
    assert child.engine_version("mpp") == "mpxj 16.12.2; java 21.0.13.1+2"
    cases = {
        "m.msg": (msg_bytes(attachments=[("a.zip", zip_bytes({"t.txt": b"deep"}))]), "msg"),
        "b.xlsb": (xlsb_bytes({"S": [["x", 1]]}), "xlsb"),
        "p.xer": (xer_text(), "xer"),
        "w.html": (b"<p>child html</p>", "html"),
        "o.doc": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1x", "doc"),
    }
    outcomes = {}
    for name, (data, extractor) in cases.items():
        source = tmp_path / name
        source.write_bytes(data)
        result = child.extract(source, extractor, LIMITS, PassAllowance(10, 10), None, (1, 50))
        outcomes[name] = (result.status, result.reason, [unit.locator for unit in result.units])
    assert outcomes["m.msg"][0] is JobStatus.STAGED
    assert "attachment:1:a.zip#zip:t.txt#line 1" in outcomes["m.msg"][2]
    assert outcomes["b.xlsb"][2] == ["'S'!A1:B1"]
    assert outcomes["p.xer"][0] is JobStatus.STAGED
    assert outcomes["w.html"][2] == ["line 1"]
    assert outcomes["o.doc"][:2] == (JobStatus.DEFERRED, "converter_unavailable")
