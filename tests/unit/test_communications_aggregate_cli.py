"""The aggregate CLI: aggregate-only output, exit status, and a canary no-leak proof."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, NoReturn

import pytest

from my_pa.infrastructure.communications.aggregate_cli import main, summarize_files
from my_pa.infrastructure.communications.evidence_v2 import PublicationParse
from tests.fixtures.communications_evidence import synthetic as s

SRC = Path(__file__).resolve().parents[2] / "src"
MODULE = "my_pa.infrastructure.communications.aggregate_cli"

CANARIES = (
    "CANARY-SUBJECT-xyz",
    "canary@example.invalid",
    "CANARY-PROVIDER-ID",
    "CANARY-IMID",
    "CANARY-CONVERSATION",
    "CANARY-BODY",
    "CANARY-DISPLAY",
    "CANARY-KEY",
    "CANARY-FOLDER",
    "CANARY-SOURCE",
    "CANARY-RULE",
    "Canary/Zone",
    "CANARY-MAILBOX",
    "CANARY-DERIVED",
    "CANARY-VERB",
)


def canary_publication() -> dict[str, Any]:
    """Canaries in every string field a record or envelope can carry."""

    def record(
        n: int, *, imid: str | None = "", selected: str = "2026-11-17T12:00:00Z"
    ) -> dict[str, Any]:
        r = s.message(
            n,
            imid=f"<CANARY-IMID-{n}@example.invalid>" if imid == "" else imid,
            selected=selected,
            provider_id=f"CANARY-PROVIDER-ID-{n}",
            sender="canary@example.invalid",
            subject="CANARY-SUBJECT-xyz RFI 174 GMP",
            content="<p>CANARY-BODY RFI 174</p><script>CANARY-BODY</script>",
        )
        r["mailbox_ref"] = "CANARY-MAILBOX"
        r["dedup_key"] = "CANARY-KEY"
        r["conversation_id"] = "CANARY-CONVERSATION"
        r["from"]["value"]["display_name"] = "CANARY-DISPLAY"
        r["source_folder"]["key"] = "CANARY-FOLDER"
        r["CANARY-KEY"] = "CANARY-BODY"
        derived = "CANARY-DERIVED text"
        r["body_derived_plain_text"] = {"derived": True, "sha256": s.sha(derived), "text": derived}
        return r

    good = record(1)
    withheld = s.richen(record(2), withheld=True)
    bad = record(3)
    bad["body"]["sha256"] = s.sha("CANARY-BODY other")
    conflict = copy.deepcopy(record(4))
    conflict["internet_message_id"] = "<CANARY-IMID-1@example.invalid>"
    conflict["from"]["value"]["address_normalized"] = "canary-other@example.invalid"
    no_imid = record(5, imid=None)
    # WP-MS1: the collector 2.1 signals, with canaries in every string they carry.
    outside = s.with_signals(
        record(6, selected="2026-11-19T00:00:00Z"),
        verb_name="CANARY-VERB",
        in_reply_to="<CANARY-IMID-9@example.invalid>",
        references=["<CANARY-IMID-8@example.invalid>"],
    )
    document = s.publication(
        [good, withheld, bad, conflict, no_imid, outside, "CANARY-SUBJECT-xyz"],
        s.window("2026-11-17T05:00:00Z", "2026-11-18T04:59:59Z", 24, "CANARY-RULE"),
        rich=True,
    )
    document["mailbox_ref"] = "CANARY-MAILBOX"
    document["window"]["tz"] = "Canary/Zone"
    document["window"]["semantics"] = "CANARY-RULE"
    document["coverage"]["sources"][0]["key"] = "CANARY-SOURCE"
    document["CANARY-KEY"] = {"CANARY-KEY": "CANARY-BODY"}
    return document


def write(tmp_path: Path, name: str, data: bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def run_cli(*paths: Path) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    return subprocess.run(  # noqa: S603 - fixed interpreter and module, synthetic paths
        [sys.executable, "-m", MODULE, *map(str, paths)],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=60,
    )


def test_the_cli_output_contains_no_canary(tmp_path: Path) -> None:
    good = write(tmp_path, "canary.json", s.encode(canary_publication()))
    malformed = write(tmp_path, "broken.json", b'{"subject": "CANARY-SUBJECT-xyz", "x": [')
    completed = run_cli(good, malformed)
    assert completed.returncode == 1  # the malformed file is rejected
    assert completed.stderr == ""
    document = json.loads(completed.stdout)
    report = document["files"][0]
    assert report["status"] == "accepted"
    records = report["records"]
    # The canary publication exercised every path that could carry content.
    assert records["by_classification"]["quarantined"] >= 3
    assert records["by_classification"]["out_of_window"] == 1
    assert records["by_body_state"]["withheld"] == 1
    assert records["identifier_kind_messages"]["rfi"] >= 1
    assert report["signals"]["records"] == 1
    assert report["signals"]["states"]["in_reply_to_present"] == 1
    assert report["window"]["tz"] is None
    assert report["window"]["rule"] == "unrecognized"
    assert report["coverage"]["sources"][0]["key_kind"] == "other"
    assert document["files"][1]["rejection"] == "malformed_json"
    output = (completed.stdout + completed.stderr).lower()
    for canary in CANARIES:
        assert canary.lower() not in output, canary
    assert "example.invalid" not in output
    assert "174" not in output


def test_all_fixtures_accepted_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    paths = [s.HERE / name for name in s.COMMITTED]
    assert main([str(p) for p in paths]) == 0
    document = json.loads(capsys.readouterr().out)
    assert [f["file"] for f in document["files"]] == list(s.COMMITTED)
    # WP4: the aggregate reports, and measures with, the current versions.
    assert document["search_text_version"] == "comms_search_text_v2"
    assert document["identifier_version"] == "comms_identifiers_v2"
    summary = document["summary"]
    assert summary["accepted"] == len(s.COMMITTED)
    # The lean fixture's pair and the 49 h fixture's self-addressed pair: distinct ids.
    assert summary["inbox_sent_identity_pairs"] == 2
    assert summary["multi_lane_items"] == 2
    assert summary["participant_reconciliations"] == 2
    assert summary["participant_disagreements"] == 1
    assert summary["null_from_records"] == 1
    assert summary["empty_subjects"] == 1
    assert summary["dst_flagged_windows"] == 1
    assert summary["window_rules"] == {
        "explicit_utc_bounds": 1,
        "friday_prior_24h": 1,
        "weekday_prior_24h": 1,
        "weekend_prior_48h": 1,
        "weekend_prior_49h": 1,
    }
    assert summary["coverage"]["adjacency_tolerance_seconds"] == 1
    assert {
        "start_utc": "2026-11-16T07:00:01Z",
        "end_utc": "2026-11-17T04:59:59Z",
        "seconds": 22 * 3600 - 1,
    } in summary["coverage"]["gaps"]


def test_the_per_file_report_carries_the_aggregates() -> None:
    document, all_accepted = summarize_files([s.HERE / "friday_publication.json"])
    assert all_accepted
    (report,) = document["files"]  # type: ignore[misc]
    assert report["dialect"] == "lean"
    assert report["schema_version"] == "2.0.0"
    assert report["window"]["declared_hours"] == 24.0
    assert report["window"]["actual_hours"] == 33.2
    assert report["diagnostics"]["code_counts"] == {"window_hours_mismatch": 1}
    data = (s.HERE / "friday_publication.json").read_bytes()
    assert report["bytes"] == len(data)


def test_an_unreadable_file_is_a_rejection(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([str(tmp_path / "absent.json")]) == 1
    document = json.loads(capsys.readouterr().out)
    assert document["files"][0] == {
        "file": "absent.json",
        "status": "rejected",
        "rejection": "file_unreadable",
    }


def test_an_out_of_range_timestamp_never_aborts_the_batch(tmp_path: Path) -> None:
    # R1's probe: a year-9999 instant west of UTC overflowed `astimezone`, the
    # traceback killed the run and even the good file got no aggregate.
    document = s.lean_publication()
    document["messages"][3]["timestamps"]["selected_utc"] = "9999-12-31T23:59:59-01:00"
    bad = write(tmp_path, "bad.json", s.encode(document))
    completed = run_cli(s.HERE / "rich_publication.json", bad)
    assert completed.stderr == ""
    assert completed.returncode == 0
    files = json.loads(completed.stdout)["files"]
    assert [f["file"] for f in files] == ["rich_publication.json", "bad.json"]
    assert [f["status"] for f in files] == ["accepted", "accepted"]
    assert files[1]["records"]["by_reason"]["unparseable_timestamp"] == 1


def test_an_unexpected_parser_error_is_a_content_free_rejection(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from my_pa.infrastructure.communications import aggregate_cli

    real = aggregate_cli.parse_publication

    def explode_on_canary(data: bytes) -> PublicationParse:
        if b"CANARY-BODY" in data:
            raise RuntimeError("CANARY-BODY CANARY-SUBJECT-xyz")
        return real(data)

    monkeypatch.setattr(aggregate_cli, "parse_publication", explode_on_canary)
    poison = write(tmp_path, "poison.json", s.encode(canary_publication()))
    assert main([str(poison), str(s.HERE / "rich_publication.json")]) == 1
    captured = capsys.readouterr()
    document = json.loads(captured.out)
    assert document["files"][0] == {
        "file": "poison.json",
        "status": "rejected",
        "rejection": "internal_error",
    }
    assert document["files"][1]["status"] == "accepted"
    assert document["files"][1]["records"]["total"] > 0
    assert document["summary"]["accepted"] == 1
    assert document["summary"]["rejected"] == 1
    output = (captured.out + captured.err).lower()
    for canary in CANARIES:
        assert canary.lower() not in output, canary
    assert "runtimeerror" not in output


def _window_file(tmp_path: Path, name: str, business_date: str, start: str, end: str) -> Path:
    document = s.lean_publication()
    document["business_date"] = business_date
    document["window"]["start_utc"], document["window"]["end_utc"] = start, end
    return write(tmp_path, name, s.encode(document))


def test_sub_second_window_bounds_never_invert_a_coverage_gap(tmp_path: Path) -> None:
    # R2's N2 CLI probe: the gap printed as 05:00:00Z .. 04:59:59.500000Z.
    fa = _window_file(
        tmp_path, "fa.json", "2026-11-18", "2026-11-17T05:00:00.000Z", "2026-11-18T04:59:59.000Z"
    )
    fb = _window_file(
        tmp_path, "fb.json", "2026-11-19", "2026-11-18T05:00:00.500Z", "2026-11-19T04:59:59Z"
    )
    fc = _window_file(
        tmp_path, "fc.json", "2026-11-20", "2026-11-19T05:00:01.500Z", "2026-11-20T04:59:59Z"
    )
    document, _ = summarize_files([fa, fb, fc])
    files: Any = document["files"]
    assert files[1]["window"]["start_utc"] == "2026-11-18T05:00:00Z"
    assert files[1]["diagnostics"]["code_counts"]["window_bound_floored"] == 1
    assert "window_bound_floored" not in files[0]["diagnostics"]["code_counts"]
    coverage: Any = document["summary"]
    assert coverage["coverage"]["intervals"] == [
        {"start_utc": "2026-11-17T05:00:00Z", "end_utc": "2026-11-19T04:59:59Z"},
        {"start_utc": "2026-11-19T05:00:01Z", "end_utc": "2026-11-20T04:59:59Z"},
    ]
    assert coverage["coverage"]["gaps"] == [
        {"start_utc": "2026-11-19T05:00:00Z", "end_utc": "2026-11-19T05:00:00Z", "seconds": 1}
    ]


def test_an_unexpected_reporting_error_is_content_free_and_spares_the_other_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # R2's residual: `_file_report` (search text, identifiers) ran outside the guard.
    from my_pa.infrastructure.communications import aggregate_cli

    real = aggregate_cli._file_report

    def explode_on_poison(
        name: str, data: bytes | None, parsed: PublicationParse | None
    ) -> dict[str, object]:
        if name == "poison.json":
            raise RuntimeError("CANARY-BODY CANARY-SUBJECT-xyz")
        return real(name, data, parsed)

    monkeypatch.setattr(aggregate_cli, "_file_report", explode_on_poison)
    poison = write(tmp_path, "poison.json", s.encode(canary_publication()))
    good = s.HERE / "rich_publication.json"
    assert main([str(good), str(poison), str(s.HERE / "lean_publication.json")]) == 1
    captured = capsys.readouterr()
    document = json.loads(captured.out)
    assert document["files"][1] == {
        "file": "poison.json",
        "status": "rejected",
        "rejection": "internal_error",
    }
    assert [f["status"] for f in document["files"]] == ["accepted", "rejected", "accepted"]
    assert document["summary"]["accepted"] == 2
    assert document["summary"]["rejected"] == 1
    output = (captured.out + captured.err).lower()
    for canary in CANARIES:
        assert canary.lower() not in output, canary
    assert "runtimeerror" not in output


def test_an_unexpected_summary_error_is_content_free_and_keeps_the_file_reports(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from my_pa.infrastructure.communications import aggregate_cli

    def explode(_: object) -> NoReturn:
        raise RuntimeError("CANARY-BODY CANARY-SUBJECT-xyz")

    monkeypatch.setattr(aggregate_cli, "summarize_corpus", explode)
    assert main([str(s.HERE / "rich_publication.json")]) == 1
    captured = capsys.readouterr()
    document = json.loads(captured.out)
    assert document["files"][0]["status"] == "accepted"
    assert document["files"][0]["records"]["total"] > 0
    assert document["summary"] == {
        "files": 1,
        "status": "rejected",
        "rejection": "internal_error",
    }
    output = (captured.out + captured.err).lower()
    for canary in CANARIES:
        assert canary.lower() not in output, canary
    assert "runtimeerror" not in output


def test_no_arguments_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        main([])
    assert raised.value.code == 2
    assert capsys.readouterr().out == ""
