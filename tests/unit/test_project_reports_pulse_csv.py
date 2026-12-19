"""Project reports: the strict CSV reader, the signature registry and the 19 adapters (WP3P-S2).

Synthetic fixtures only (`tests/fixtures/project_reports/csv`). Every fixture
reconstructs byte-exact from its Layer A plan; every rejection code has a
fixture; an unregistered signature quarantines with every row kept; the
malformed-ratio boundary is exact; each adapter's catalogue is pinned and
checked against its fixture; the filename is never an input.
"""

from __future__ import annotations

import hashlib
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Final

import pytest

from my_pa.domain.project_reports.model import (
    FAMILY_OF_VIEW,
    UNCLASSIFIED_COUNT_KEY,
    Additivity,
    CompletenessClass,
    DerivationState,
    FamilyView,
    IdentityState,
    LineKind,
    ObservationState,
    QuarantineReason,
    ReconciliationOutcome,
    RejectionCode,
    RowReason,
    RowRole,
    StatusClass,
    ValueKind,
)
from my_pa.domain.project_reports.signature import header_signature
from my_pa.infrastructure.project_reports import pulse_csv
from my_pa.infrastructure.project_reports.pulse_csv import (
    MAX_EXPORT_BYTES,
    READER_VERSION,
    REGISTRY,
    ExportRejectedError,
    ExportTooLargeError,
    LayerAPlan,
    ReconstructionError,
    Terminator,
    carries_project_number,
    derive,
    pair_cross_report,
    prepare_export,
)

FIXTURES: Final = Path(__file__).resolve().parents[1] / "fixtures" / "project_reports" / "csv"
SIGNATURES: Final = FIXTURES / "signatures"
PROJECT: Final = "SYN-0001"

#: The 15 full signatures of the schema catalog (docs/evidence/pulse, sections 3-10), plus
#: the 2 WP4P-2 headers (`briefs/WP4P-2-headers.md`, the Manager's verbatim header rows),
#: plus the flat RFI and observation register headers.
EVIDENCE_SIGNATURES: Final = {
    "bc395d0f219ab8e2dded2c9b2ba23a984221e16e28016944d20c77a18160664d": FamilyView.OAC,
    "4ddbf6c5cfbd42a41651a25b0cb377c76f4113e57367f62200012b310006a5af": (
        FamilyView.WITH_DATE_CLOSED
    ),
    "bf1ffde9268fd40bb2915f1d85210b691d615605be0983758d4b65bb61593241": FamilyView.OPEN_BY_VENDOR,
    "6a3377daa519d55dfc4f4b949ed204c1071ad6d4f6c0e64de8201e527f96bf15": FamilyView.BY_STATUS,
    "36e4ba6dcc3c2e0b1c54540912179835ff2aa3c2dbab155474b4a655e60644d1": (
        FamilyView.LINKED_TO_DRAWINGS
    ),
    "fd8ceefefca08af911d7d598012a5f1a0201b7210de4c5ff427f1e7809a9767b": FamilyView.OPEN_OUTSTANDING,
    "41c0bdf8aa414ce9082b45454faa997ab9cb9c30bd073d5849dada3ee3d72887": FamilyView.RECENTLY_CLOSED,
    "975b497cad710281d61f4b612a52219e5b188f96c88b418e892a9421a4197456": FamilyView.BY_CODE,
    "0340c32b37c19e662f4ce38481f9e20ad020713e62c4cad5810db7952473bcb1": (
        FamilyView.GROUPED_BY_CHANGE
    ),
    "5dce7f210ad1a1f9d279a9cbaa4378778b1a08eb904b8ae7e0bf908edbd28a48": FamilyView.BUYOUT_SUMMARY,
    "d08eb82e2cd4ea797f70f0e7a53699930d9d84e0a68ddbc0611c1a1606360aa2": FamilyView.RECONCILIATION,
    "ec234742713fe41cd66e05c370cb451b8c49e652dd0774f08d00236aa6c5e6c9": FamilyView.DELAYS,
    "cb7292a935751ef3b55575a2197a7cef5e172a3e275af8fd7e1b86db2bd81bcd": FamilyView.MANPOWER,
    "ea8b8dc551db37ce8539f24bfcebbe9eb579648eaaa6dcc6090c9c6092458f52": FamilyView.NOTES,
    "9aece52bb01e577ef20ba5e978951e3be8c09c16bd57407d40665c536dd17f2c": FamilyView.WEATHER,
    "751dc796050d99758d970b4bd4b5d63a725cc16cc397643690ee799f2c5c68b9": (
        FamilyView.CHANGE_EVENT_LINES
    ),
    "d4f3d184daa927279c1200da8a74849727398bf49bd4836f23dce6a92ef09a97": (
        FamilyView.RECONCILIATION_WITH_IDS
    ),
    "092db012121eb3ed8df697bd04bd2e02717e3cdf13098a14c16088c421cf371b": FamilyView.RFI_REGISTER,
    "ad4f68a2e4c8790ec214ded60bd460b32e23eecc4ad8537f0e55e8f7a61c6063": (
        FamilyView.OBSERVATION_REGISTER
    ),
}

M, N, D, B, T, ID = (
    ValueKind.MONEY,
    ValueKind.NUMBER,
    ValueKind.DATE,
    ValueKind.BOOLEAN,
    ValueKind.TEXT,
    ValueKind.IDENTIFIER,
)
#: The closed field catalogue per view, pinned for review: (field key, value kind).
CATALOGUE: Final = {
    FamilyView.OAC: (
        ("meeting.number", ID), ("meeting.date", D), ("item.category", T), ("item.number", ID),
        ("item.title", T), ("item.description", T), ("item.date_updated", D), ("item.minutes", T),
    ),
    FamilyView.WITH_DATE_CLOSED: (
        ("observation.assignee_vendor", T), ("observation.status", T), ("observation.count", N),
        ("observation.date_created", D), ("observation.date_closed", D),
        ("observation.number", ID), ("observation.title", T), ("observation.type", T),
        ("observation.description", T),
    ),
    FamilyView.OPEN_BY_VENDOR: (
        ("observation.assignee_vendor", T), ("observation.status", T), ("observation.count", N),
        ("observation.date_created", D), ("observation.number", ID), ("observation.title", T),
        ("observation.type", T), ("observation.description", T),
    ),
    FamilyView.BY_STATUS: (
        ("issue.status", T), ("issue.number", ID), ("issue.title", T), ("issue.description", T),
        ("issue.assignee_company", T), ("issue.assignee_name", T), ("issue.date_created", D),
        ("issue.due_date", D), ("issue.type", T), ("issue.trade", T), ("issue.date_updated", D),
    ),
    FamilyView.LINKED_TO_DRAWINGS: (
        ("rfi.number", ID), ("rfi.subject", T), ("rfi.drawing_number", ID),
        ("drawing_link.count", N), ("drawing_link.tool_type", T), ("drawing_link.type", T),
    ),
    FamilyView.OPEN_OUTSTANDING: (
        ("rfi.number", ID), ("rfi.subject", T), ("rfi.ball_in_court", T), ("rfi.priority", T),
        ("rfi.date_initiated", D), ("rfi.due_date", D), ("rfi.due_date_variance_days", N),
    ),
    FamilyView.RECENTLY_CLOSED: (
        ("rfi.number", ID), ("rfi.subject", T), ("rfi.priority", T), ("rfi.date_initiated", D),
        ("rfi.date_closed", D), ("rfi.count", N),
    ),
    FamilyView.GROUPED_BY_CHANGE: (
        ("budget_change.number", ID), ("budget_change.date_created", D),
        ("budget_change.title", T), ("budget_change.status", T), ("budget_code.code", ID),
        ("budget_code.description", T), ("adjustment.amount", M), ("adjustment.description", T),
    ),
    FamilyView.BY_CODE: (
        ("budget_code.code", ID), ("budget_code.description", T), ("adjustment.amount", M),
        ("adjustment.description", T), ("budget_change.number", ID),
        ("budget_change.date_created", D),
    ),
    FamilyView.BUYOUT_SUMMARY: (
        ("budget_code.code", ID), ("budget_line.original_amount", M),
        ("budget_change_line.amount", M), ("prime_co_line.approved_amount", M),
        ("commitment.number", ID), ("vendor.name", T), ("commitment_line.amount", M),
        ("commitment_co_line.approved_amount_with_markup", M),
    ),
    FamilyView.RECONCILIATION: (
        ("prime_co.number", ID), ("pco.number", ID), ("pco.date_created", D), ("pco.status", T),
        ("prime_co_line.description", T), ("prime_co_line.amount", M),
        ("prime_co_line.date_created", D), ("commitment_co.number", ID),
        ("commitment_co.status", T), ("commitment_co_line.description", T),
        ("commitment_co_line.amount", M),
    ),
    FamilyView.RECONCILIATION_WITH_IDS: (
        ("prime_co.id", ID), ("prime_co.number", ID), ("pco.id", ID), ("pco.number", ID),
        ("pco.date_created", D), ("pco.status", T), ("prime_co_line.description", T),
        ("prime_co_line.amount", M), ("prime_co_line.date_created", D),
        ("commitment_co.id", ID), ("commitment_co.number", ID), ("commitment_co.status", T),
        ("commitment_co_line.description", T), ("commitment_co_line.amount", M),
    ),
    FamilyView.CHANGE_EVENT_LINES: (
        ("change_event.id", ID), ("change_event.number", ID), ("change_event.title", T),
        ("change_event.description", T), ("change_event.scope", T),
        ("change_event.reference", T), ("change_event.status", T), ("change_event.type", T),
        ("change_event_line.id", ID), ("change_event_line.description", T),
        ("change_event_line.revenue_rom", M), ("change_event_line.cost_rom", M),
        ("pco.id", ID), ("pco.number", ID), ("prime_co.id", ID), ("prime_co.number", ID),
    ),
    FamilyView.DELAYS: (
        ("delay.date", D), ("delay.type", T), ("delay.start_time", T), ("delay.end_time", T),
        ("delay.comments", T), ("weather.is_weather_delay", B),
    ),
    FamilyView.MANPOWER: (
        ("manpower.date", D), ("manpower.vendor", T), ("manpower.workers", N),
        ("manpower.hours", N), ("manpower.total_hours", N), ("manpower.comments", T),
    ),
    FamilyView.NOTES: (("note.date", D), ("note.comment", T)),
    FamilyView.WEATHER: (
        ("weather.date", D), ("weather.humidity_average", N), ("weather.temperature_average", N),
        ("weather.wind_speed_average", N), ("weather.dew_point", N),
        ("weather.precipitation_since_midnight", N),
    ),
    FamilyView.RFI_REGISTER: (
        ("rfi.assignees", T), ("rfi.ball_in_court", T), ("rfi.date_closed", D),
        ("rfi.cost_impact", T), ("rfi.cost_impact_amount", T), ("rfi.created_by", T),
        ("rfi.date_created", D), ("rfi.current_revision", T), ("rfi.date_initiated", D),
        ("rfi.due_date_variance_days", N), ("rfi.response_dates", T), ("rfi.status", T),
        ("rfi.schedule_impact_amount", T), ("rfi.schedule_impact", T), ("rfi.tool_id", ID),
        ("rfi.stage", T), ("rfi.priority", T), ("rfi.manager", T), ("rfi.number", ID),
        ("rfi.reference", T), ("rfi.responses", T), ("rfi.prefix", T), ("rfi.overdue", T),
        ("rfi.official_responses", T), ("rfi.official_responders", T), ("rfi.location", T),
        ("rfi.linked_change_events", T), ("rfi.drawing_number", ID), ("rfi.due_date", D),
    ),
    FamilyView.OBSERVATION_REGISTER: (
        ("observation.number", ID), ("observation.assignee_vendor", T),
        ("observation.assignees", T), ("observation.category", T), ("observation.comments", T),
        ("observation.created_by", T), ("observation.title", T), ("observation.trade", T),
        ("observation.type", T), ("observation.due_date", D), ("observation.status", T),
        ("observation.priority", T), ("observation.overdue", T), ("observation.origin_tool", T),
        ("observation.origin_title", T), ("observation.tool_id", ID), ("observation.location", T),
        ("observation.hazard", T), ("observation.description", T),
        ("observation.date_of_response", D), ("observation.date_notified", D),
        ("observation.date_created", D), ("observation.date_closed", D),
        ("observation.contributing_condition", T), ("observation.contributing_behavior", T),
    ),
}  # fmt: skip
#: Non-additive numeric columns (schema catalog section 11; weather averages).
NON_ADDITIVE: Final = {
    "observation.count",
    "drawing_link.count",
    "rfi.due_date_variance_days",
    "rfi.count",
    "weather.humidity_average",
    "weather.temperature_average",
    "weather.wind_speed_average",
    "weather.dew_point",
}


def _all_fixtures() -> list[Path]:
    return sorted(p for p in FIXTURES.rglob("*.csv") if "rejected" not in p.parts)


def _prepare(path: Path) -> LayerAPlan:
    return prepare_export(path.read_bytes())


def _fixture(view: FamilyView) -> Path:
    return SIGNATURES / f"{view.value}.csv"


# --- registry --------------------------------------------------------------


def test_the_registry_is_exactly_the_19_evidence_signatures() -> None:
    assert {s: a.view for s, a in REGISTRY.items()} == EVIDENCE_SIGNATURES
    assert len({a.view for a in REGISTRY.values()}) == len(FamilyView) == 19
    for signature, adapter in REGISTRY.items():
        assert header_signature(adapter.header) == signature == adapter.signature
        assert adapter.family is FAMILY_OF_VIEW[adapter.view]


@pytest.mark.parametrize("view", list(FamilyView), ids=lambda v: v.value)
def test_each_adapter_catalogue_is_pinned(view: FamilyView) -> None:
    adapter = next(a for a in REGISTRY.values() if a.view is view)
    assert tuple((f.field_key, f.value_kind) for f in adapter.fields) == CATALOGUE[view]
    assert [f.column_index for f in adapter.fields] == list(range(len(adapter.fields)))
    for spec in adapter.fields:
        if spec.field_key in NON_ADDITIVE:
            assert spec.additivity is Additivity.NON_ADDITIVE
        elif spec.value_kind is ValueKind.MONEY:
            assert spec.additivity is Additivity.ADDITIVE
        assert " > " not in spec.field_key


# --- byte-exact reconstruction ----------------------------------------------


@pytest.mark.parametrize("path", _all_fixtures(), ids=lambda p: str(p.relative_to(FIXTURES)))
def test_every_fixture_reconstructs_byte_exact(path: Path) -> None:
    data = path.read_bytes()
    plan = prepare_export(data)
    assert plan.reconstruct() == data
    assert plan.reconstruction_sha256 == plan.file_sha256 == hashlib.sha256(data).hexdigest()
    assert plan.reader_version == READER_VERSION == "pulse_csv_reader_v1"
    assert plan.byte_count == len(data)
    assert [r.ordinal for r in plan.records] == list(range(len(plan.records)))
    assert all(r.terminator is not Terminator.NONE for r in plan.records[:-1])


def test_a_reader_defect_is_caught_by_the_reconstruction_assert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = pulse_csv._split_records

    def lossy(text: str, base_offset: int) -> list[pulse_csv.RawRecord]:
        records = original(text, base_offset)
        last = records[-1]
        planted = pulse_csv.RawRecord(
            last.ordinal, last.raw_record[:-1], last.terminator, last.cells, last.byte_offset
        )
        return [*records[:-1], planted]

    monkeypatch.setattr(pulse_csv, "_split_records", lossy)
    with pytest.raises(ReconstructionError):
        prepare_export(_fixture(FamilyView.WEATHER).read_bytes())


def test_terminators_bom_and_embedded_breaks_are_recorded() -> None:
    bom = _prepare(FIXTURES / "rfc" / "bom.csv")
    assert bom.bom_present and bom.header.cells[0] == "Daily Log Note > Date"
    assert bom.header.byte_offset == 3
    cr = _prepare(FIXTURES / "rfc" / "cr_only.csv")
    assert {r.terminator for r in cr.records} == {Terminator.CR}
    assert cr.rows[1].cells[1] == "in\rquotes" and cr.rows[1].embedded_cr == 1
    mixed = _prepare(FIXTURES / "rfc" / "mixed_terminators.csv")
    assert [r.terminator for r in mixed.records] == [
        Terminator.CRLF,
        Terminator.LF,
        Terminator.CR,
        Terminator.CRLF,
    ]
    crlf = _prepare(FIXTURES / "rfc" / "embedded_crlf.csv")
    assert crlf.rows[0].cells[1] == "first\r\nsecond" and crlf.rows[0].embedded_crlf == 1
    assert len(crlf.rows) == 1
    last = _prepare(FIXTURES / "rfc" / "no_trailing_terminator.csv")
    assert last.rows[-1].terminator is Terminator.NONE
    quotes = _prepare(FIXTURES / "rfc" / "doubled_quotes.csv")
    assert [r.cells[1] for r in quotes.rows] == ['a "quoted" word', '""']
    for name, terminator in (
        ("header_only_terminated.csv", Terminator.LF),
        ("header_only_unterminated.csv", Terminator.NONE),
    ):
        plan = _prepare(FIXTURES / "rfc" / name)
        assert plan.rows == () and plan.header.terminator is terminator
    blanks = _prepare(FIXTURES / "rfc" / "empty_fields_and_trailing_comma.csv")
    assert [r.cells for r in blanks.rows] == [("", ""), ("7/1/2026", "")]


def test_byte_offsets_are_utf8_byte_positions() -> None:
    data = "Daily Log Note > Date,Daily Log Note > Comment\n7/1/2026,café\n7/2/2026,x\n".encode()
    plan = prepare_export(data)
    for record in plan.records:
        assert data[record.byte_offset :].startswith(record.raw_record.encode())


# --- rejection codes ------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "code"),
    [
        ("not_utf8.csv", RejectionCode.NOT_UTF8),
        ("unterminated_quote.csv", RejectionCode.MALFORMED_CSV),
        ("quote_in_unquoted.csv", RejectionCode.MALFORMED_CSV),
        ("text_after_closing_quote.csv", RejectionCode.MALFORMED_CSV),
        ("nul_byte.csv", RejectionCode.NUL_BYTE),
        ("duplicate_header.csv", RejectionCode.INVALID_HEADER),
        ("empty_header_cell.csv", RejectionCode.INVALID_HEADER),
        ("empty_file.csv", RejectionCode.INVALID_HEADER),
        ("bom_only.csv", RejectionCode.INVALID_HEADER),
    ],
)
def test_each_rejection_code(name: str, code: RejectionCode) -> None:
    with pytest.raises(ExportRejectedError) as rejected:
        prepare_export((FIXTURES / "rejected" / name).read_bytes())
    assert rejected.value.code is code
    assert str(rejected.value) == code.value  # the message is the code only


def test_rejection_diagnostics_are_record_and_offset_only() -> None:
    with pytest.raises(ExportRejectedError) as rejected:
        prepare_export((FIXTURES / "rejected" / "unterminated_quote.csv").read_bytes())
    assert (rejected.value.record, rejected.value.offset) == (1, 47)
    with pytest.raises(ExportRejectedError) as nul:
        prepare_export((FIXTURES / "rejected" / "nul_byte.csv").read_bytes())
    assert nul.value.offset == 57


def test_every_rejection_code_has_a_fixture() -> None:
    covered = set()
    for path in sorted((FIXTURES / "rejected").glob("*.csv")):
        with pytest.raises(ExportRejectedError) as rejected:
            prepare_export(path.read_bytes())
        covered.add(rejected.value.code)
    assert covered == set(RejectionCode)


def test_oversize_is_skipped_not_rejected() -> None:
    with pytest.raises(ExportTooLargeError):
        prepare_export(b"a\n" + b"x" * MAX_EXPORT_BYTES)
    assert MAX_EXPORT_BYTES == 16 * 1024 * 1024
    with pytest.raises(TypeError):
        prepare_export("text")  # type: ignore[arg-type]


# --- quarantine -------------------------------------------------------------


@pytest.mark.parametrize("name", ["reordered_weather.csv", "unknown_family.csv"])
def test_an_unknown_signature_quarantines_with_every_row_kept(name: str) -> None:
    plan = derive(_prepare(FIXTURES / "variants" / name))
    assert plan.state is DerivationState.QUARANTINED
    assert plan.quarantine_reason is QuarantineReason.UNKNOWN_HEADER_SIGNATURE
    assert plan.adapter is None and plan.rows == () and plan.lines == ()
    assert plan.role_counts == {UNCLASSIFIED_COUNT_KEY: len(plan.layer_a.rows)}
    assert len(plan.layer_a.rows) > 0
    assert plan.layer_a.reconstruct() == (FIXTURES / "variants" / name).read_bytes()


def test_a_reordered_header_is_a_new_signature() -> None:
    reordered = _prepare(FIXTURES / "variants" / "reordered_weather.csv")
    weather = _prepare(_fixture(FamilyView.WEATHER))
    assert sorted(reordered.header.cells) == sorted(weather.header.cells)
    assert reordered.signature != weather.signature and reordered.signature not in REGISTRY


def _notes_export(rows: int, malformed: int) -> bytes:
    lines = ["Daily Log Note > Date,Daily Log Note > Comment"]
    lines += ["7/1/2026,ok"] * (rows - malformed)
    lines += ["7/1/2026,too,wide"] * malformed
    return ("\n".join(lines) + "\n").encode()


def test_the_malformed_ratio_boundary_is_exact() -> None:
    at_one_percent = derive(prepare_export(_notes_export(100, 1)))
    assert at_one_percent.state is DerivationState.CLASSIFIED
    assert at_one_percent.role_counts[RowRole.MALFORMED.value] == 1
    over = derive(prepare_export(_notes_export(99, 1)))
    assert over.state is DerivationState.QUARANTINED
    assert over.quarantine_reason is QuarantineReason.MALFORMED_RATIO_EXCEEDED
    assert over.role_counts == {UNCLASSIFIED_COUNT_KEY: 99}
    assert len(over.layer_a.rows) == 99
    two = derive(prepare_export(_notes_export(100, 2)))
    assert two.state is DerivationState.QUARANTINED


def test_a_malformed_width_fixture_quarantines_over_the_ratio() -> None:
    plan = derive(_prepare(FIXTURES / "variants" / "malformed_width.csv"))
    assert plan.quarantine_reason is QuarantineReason.MALFORMED_RATIO_EXCEEDED
    assert plan.role_counts == {UNCLASSIFIED_COUNT_KEY: 3}


def test_a_malformed_row_under_the_ratio_is_never_a_line() -> None:
    plan = derive(prepare_export(_notes_export(100, 1)))
    malformed = [r for r in plan.rows if r.role is RowRole.MALFORMED]
    assert len(malformed) == 1 and malformed[0].reason is RowReason.WIDTH_MISMATCH
    assert malformed[0].ordinal not in {line.ordinal for line in plan.lines}
    assert len(plan.lines) == 99


# --- adapters against their fixtures ----------------------------------------


@pytest.mark.parametrize("view", list(FamilyView), ids=lambda v: v.value)
def test_every_adapter_against_its_fixture(view: FamilyView) -> None:
    plan = derive(_prepare(_fixture(view)), project_number=PROJECT)
    assert plan.state is DerivationState.CLASSIFIED, plan.quarantine_reason
    assert plan.adapter is not None and plan.adapter.view is view
    assert sum(plan.role_counts.values()) == len(plan.layer_a.rows)
    details = [r for r in plan.rows if r.role is RowRole.DETAIL]
    assert [line.ordinal for line in plan.lines] == [r.ordinal for r in details]
    for line in plan.lines:
        assert line.state is ObservationState.TYPED, line.reasons
        assert tuple((v.field_key, v.value_kind) for v in line.values) == CATALOGUE[view]
        assert line.line_kind in plan.adapter.line_kinds
        cells = plan.layer_a.rows[line.ordinal - 1].cells
        for value, raw in zip(line.values, cells, strict=True):
            assert value.raw_text == raw
            if raw == "":
                assert value.value is None
            elif value.value_kind is ValueKind.MONEY or value.value_kind is ValueKind.NUMBER:
                assert type(value.value) is Decimal
                assert value.value.as_tuple().exponent == -4
            elif value.value_kind is ValueKind.DATE:
                assert type(value.value) is date
            elif value.value_kind is ValueKind.BOOLEAN:
                assert type(value.value) is bool
            else:
                assert value.value == raw
    for check in plan.stated_totals:
        assert check.outcome is not ReconciliationOutcome.MISMATCH, check


def test_flat_registers_type_iso_datetimes_and_their_own_status_words() -> None:
    """Published registers use ISO datetimes and status words the grouped views do not."""
    rfi = next(a for a in REGISTRY.values() if a.view is FamilyView.RFI_REGISTER)
    observation = next(a for a in REGISTRY.values() if a.view is FamilyView.OBSERVATION_REGISTER)
    rfi_row = [""] * len(rfi.header)
    rfi_row[6] = "2026-04-01 13:05:09"
    rfi_row[8] = "2026-04-01T00:00:00"
    rfi_row[11] = "Closed - Revised"
    rfi_row[18] = "GMP-19"
    rfi_row[28] = "2026-04-08"
    recycled = rfi_row.copy()
    recycled[11] = "Recycled"
    draft = rfi_row.copy()
    draft[11] = "Draft"
    draft[18] = "GMP-20"
    plan = derive(prepare_export(_csv(rfi.header, (rfi_row, recycled, draft))))
    assert plan.state is DerivationState.CLASSIFIED
    assert [line.status_class for line in plan.lines] == [
        StatusClass.CLOSED,
        StatusClass.UNKNOWN,
        StatusClass.UNKNOWN,
    ]
    created = plan.lines[0].values[6]
    initiated = plan.lines[0].values[8]
    due = plan.lines[0].values[28]
    assert (created.value, initiated.value, due.value) == (
        date(2026, 4, 1),
        date(2026, 4, 1),
        date(2026, 4, 8),
    )
    assert plan.lines[0].identity.state is IdentityState.IDENTIFIED

    observation_row = [""] * len(observation.header)
    observation_row[0] = "OBS-1"
    observation_row[10] = "Initiated"
    observation_row[21] = "2026-04-01 08:00:00"
    ready = observation_row.copy()
    ready[0] = "OBS-2"
    ready[10] = "Ready For Review"
    closed = observation_row.copy()
    closed[0] = "OBS-3"
    closed[10] = "Closed"
    closed[22] = "2026-02-30 00:00:00"
    observed = derive(prepare_export(_csv(observation.header, (observation_row, ready, closed))))
    assert [line.status_class for line in observed.lines] == [
        StatusClass.OPEN,
        StatusClass.PENDING,
        StatusClass.CLOSED,
    ]
    assert observed.lines[0].values[21].value == date(2026, 4, 1)
    assert observed.lines[2].values[22].reason is RowReason.TYPE_ERROR
    assert observed.lines[2].state is ObservationState.DEGRADED


def _csv(header: tuple[str, ...], rows: tuple[list[str], ...]) -> bytes:
    lines = [",".join(header)]
    lines.extend(",".join(row) for row in rows)
    return ("\n".join(lines) + "\n").encode()


def test_completeness_classes_from_the_fixtures() -> None:
    expected = {
        FamilyView.NOTES: CompletenessClass.VALID_EMPTY,
        FamilyView.DELAYS: CompletenessClass.GROUPING_ONLY,
    }
    for view in FamilyView:
        plan = derive(_prepare(_fixture(view)))
        assert plan.completeness is expected.get(view, CompletenessClass.POPULATED)


def test_line_kinds_identity_and_status_per_family() -> None:
    buyout = derive(_prepare(_fixture(FamilyView.BUYOUT_SUMMARY)), project_number=PROJECT)
    kinds = [line.line_kind for line in buyout.lines]
    assert kinds.count(LineKind.VENDOR_ONLY) == 2 and kinds.count(LineKind.COMMITMENT) == 2
    assert {LineKind.BUDGET_LINE, LineKind.BUDGET_CHANGE, LineKind.PRIME_CHANGE_ORDER} <= set(kinds)
    commitments = [line for line in buyout.lines if line.line_kind is LineKind.COMMITMENT]
    # 2 padding styles of one commitment under one code: one normalized key.
    assert {line.identity.key for line in commitments} == {"commitment:SYN-0001.1@SYN-0001.01-100"}
    assert all(line.identity.state is IdentityState.IDENTIFIED for line in commitments)
    vendor_only = [line for line in buyout.lines if line.line_kind is LineKind.VENDOR_ONLY]
    assert all(line.identity.state is IdentityState.SNAPSHOT_SCOPED for line in vendor_only)

    reconciliation = derive(_prepare(_fixture(FamilyView.RECONCILIATION)))
    statuses = [(line.line_kind, line.status_class) for line in reconciliation.lines]
    assert statuses == [
        (LineKind.PRIME_PCO_LINE, StatusClass.APPROVED),
        (LineKind.PRIME_PCO_LINE, StatusClass.PENDING),
        (LineKind.PRIME_PCO_LINE, StatusClass.VOID),
        (LineKind.PRIME_PCO_LINE, StatusClass.APPROVED),
        (LineKind.COMMITMENT_CO_LINE, StatusClass.APPROVED),
    ]
    co_line = reconciliation.lines[-1]
    assert co_line.identity.state is IdentityState.SNAPSHOT_SCOPED
    assert co_line.identity_reason is RowReason.AMBIGUOUS_COMMITMENT_CO

    rfis = derive(_prepare(_fixture(FamilyView.OPEN_OUTSTANDING)))
    assert [line.identity.state for line in rfis.lines] == [
        IdentityState.IDENTIFIED,
        IdentityState.IDENTITY_MISSING,
        IdentityState.IDENTIFIED,
    ]
    assert rfis.lines[1].identity_reason is RowReason.IDENTITY_MISSING
    links = derive(_prepare(_fixture(FamilyView.LINKED_TO_DRAWINGS)))
    # Repeated RFI rows are kept as separate lines, never collapsed.
    assert [line.identity.key for line in links.lines] == ["rfi:GMP-1", "rfi:GMP-1", "rfi:CD 50%-2"]

    issues = derive(_prepare(_fixture(FamilyView.BY_STATUS)))
    assert [line.status_class for line in issues.lines] == [
        StatusClass.OPEN,
        StatusClass.OPEN,
        StatusClass.UNKNOWN,
    ]
    observations = derive(_prepare(_fixture(FamilyView.WITH_DATE_CLOSED)))
    assert [line.status_class for line in observations.lines] == [
        StatusClass.OPEN,
        StatusClass.OPEN,
        StatusClass.CLOSED,
        StatusClass.OPEN,
    ]
    manpower = derive(_prepare(_fixture(FamilyView.MANPOWER)))
    assert [line.identity.key for line in manpower.lines] == [
        "manpower:7/1/2026@Synthetic Vendor A",
        "manpower:7/1/2026@Synthetic Vendor B",
    ]
    budget = derive(_prepare(_fixture(FamilyView.GROUPED_BY_CHANGE)), project_number=PROJECT)
    assert all(line.identity.state is IdentityState.SNAPSHOT_SCOPED for line in budget.lines)
    assert [line.status_class for line in budget.lines] == [StatusClass.APPROVED] * 2 + [
        StatusClass.PENDING
    ] * 2


def test_a_type_failure_degrades_the_line_and_keeps_the_raw_text() -> None:
    data = (
        b"Daily Log Observed Weather Condition > Date,"
        b"Daily Log Observed Weather Condition > Measured Humidity Average,"
        b"Daily Log Observed Weather Condition > Measured Temperature Average,"
        b"Daily Log Observed Weather Condition > Measured Wind Speed Average,"
        b"Daily Log Observed Weather Condition > Measured Dew Point,"
        b"Daily Log Observed Weather Condition > Measured Precipitation Since Midnight\n"
        b"13/40/2026,61.123456,n/a,8,1,0\n"
    )
    plan = derive(prepare_export(data))
    (line,) = plan.lines
    assert line.state is ObservationState.DEGRADED
    assert line.reasons == (RowReason.TYPE_ERROR, RowReason.MORE_THAN_4_DECIMALS)
    assert [v.raw_text for v in line.values][:3] == ["13/40/2026", "61.123456", "n/a"]
    assert [v.value for v in line.values][:3] == [None, None, None]
    assert plan.layer_a.reconstruct() == data


def test_the_two_level_double_count_returns_the_detail_sum() -> None:
    """Grain section 6: detail-only gives 99 where a naive 1-level reading gives 198."""
    plan = derive(_prepare(FIXTURES / "two_level" / "observations_99.csv"))
    assert plan.role_counts["detail"] == 99 and plan.role_counts["group_header"] == 3
    count = [v for line in plan.lines for v in line.values if v.field_key == "observation.count"]
    assert sum(v.value for v in count if isinstance(v.value, Decimal)) == 99
    rows = plan.layer_a.rows
    under_first_level = [
        Decimal(rows[r.ordinal - 1].cells[2])
        for r in plan.rows
        if r.role is not RowRole.GRAND_TOTAL and r.group_level != 1
    ]
    assert sum(under_first_level) == 198
    # Count is non-additive: its stated totals are never checked as a measure.
    assert {c.outcome for c in plan.stated_totals} == {ReconciliationOutcome.NOT_CHECKED}


# --- the filename is never an input -----------------------------------------


def test_derive_reads_bytes_only() -> None:
    plans = [derive(_prepare(_fixture(view))) for view in FamilyView]
    for plan, view in zip(plans, FamilyView, strict=True):
        assert plan.adapter is not None and plan.adapter.view is view
    swapped = derive(prepare_export(_fixture(FamilyView.NOTES).read_bytes()))
    assert swapped.adapter is not None and swapped.adapter.view is FamilyView.NOTES


# --- the project-number cross-check (D11) -----------------------------------


@pytest.mark.parametrize(
    ("value", "number", "carries"),
    [
        ("SYN-0001.01-100", "SYN-0001", True),
        ("SYN-0001", "SYN-0001", True),
        ("SYN-00012.01", "SYN-0001", False),
        ("SYN-0002.01-100", "SYN-0001", False),
        ("01-100", "SYN-0001", False),
        (" SYN-0001.0001 ", "SYN-0001", True),
        ("SYN-0001.01", "", False),
    ],
)
def test_carries_project_number_is_token_bounded(value: str, number: str, carries: bool) -> None:
    assert carries_project_number(value, number) is carries


@pytest.mark.parametrize(
    "view", [FamilyView.BUYOUT_SUMMARY, FamilyView.GROUPED_BY_CHANGE, FamilyView.BY_CODE]
)
def test_the_cross_check_match_mismatch_and_not_checked(view: FamilyView) -> None:
    layer_a = _prepare(_fixture(view))
    assert derive(layer_a, project_number=PROJECT).cross_check is ReconciliationOutcome.MATCH
    assert derive(layer_a).cross_check is ReconciliationOutcome.NOT_CHECKED
    mismatch = derive(layer_a, project_number="SYN-0002")
    assert mismatch.cross_check is ReconciliationOutcome.MISMATCH
    assert mismatch.state is DerivationState.QUARANTINED
    assert mismatch.quarantine_reason is QuarantineReason.BINDING_PROJECT_NUMBER_MISMATCH
    assert mismatch.role_counts == {UNCLASSIFIED_COUNT_KEY: len(layer_a.rows)}


def test_views_without_identifier_columns_have_no_cross_check() -> None:
    for view in (FamilyView.RECONCILIATION, FamilyView.OAC, FamilyView.MANPOWER):
        plan = derive(_prepare(_fixture(view)), project_number="SYN-0002")
        assert plan.cross_check is None and plan.state is DerivationState.CLASSIFIED


# --- the cross-report check -------------------------------------------------


def test_the_cross_report_check_on_synthetic_numbers() -> None:
    buyout = derive(_prepare(_fixture(FamilyView.BUYOUT_SUMMARY)), project_number=PROJECT)
    reconciliation = derive(_prepare(_fixture(FamilyView.RECONCILIATION)))
    check = pair_cross_report(buyout, reconciliation)
    assert check.outcome is ReconciliationOutcome.MATCH
    assert check.left_value == check.right_value == Decimal("300.0000")
    assert pair_cross_report(reconciliation, buyout).outcome is ReconciliationOutcome.NOT_CHECKED
    quarantined = derive(_prepare(_fixture(FamilyView.BUYOUT_SUMMARY)), project_number="SYN-0002")
    assert pair_cross_report(quarantined, reconciliation).outcome is (
        ReconciliationOutcome.NOT_CHECKED
    )


def test_the_fixture_bytes_are_protected_from_line_ending_normalization() -> None:
    root = Path(__file__).resolve().parents[2]
    rules = (root / ".gitattributes").read_text(encoding="utf-8").splitlines()
    assert "tests/fixtures/project_reports/csv/** binary" in rules
    assert (FIXTURES / "rfc" / "crlf.csv").read_bytes().count(b"\r\n") == 2
    assert b"\n" not in (FIXTURES / "rfc" / "cr_only.csv").read_bytes()
    assert (FIXTURES / "rfc" / "bom.csv").read_bytes().startswith(b"\xef\xbb\xbf")
    assert not (FIXTURES / "rfc" / "no_trailing_terminator.csv").read_bytes().endswith(b"\n")


def test_a_vendor_beside_only_the_original_budget_cell_is_vendor_only() -> None:
    # Buyout columns: 0 code, 1 original budget, 2 budget change, 3 prime CO,
    # 4 commitment number, 5 vendor, 6 commitment amount, 7 commitment CO.
    from my_pa.infrastructure.project_reports.pulse_csv import _buyout_line

    budget_only = ("", "$0.00", "", "", "", "", "", "")
    with_vendor = ("", "$0.00", "", "", "", "Synthetic Vendor A", "", "")
    vendor_only = ("", "", "", "", "", "Synthetic Vendor A", "", "")
    assert _buyout_line(budget_only) is LineKind.BUDGET_LINE
    assert _buyout_line(with_vendor) is LineKind.VENDOR_ONLY
    assert _buyout_line(vendor_only) is LineKind.VENDOR_ONLY


# --- WP4P-2: change events and the reconciliation view with IDs ---------------

_CHANGE_EVENTS: Final = FamilyView.CHANGE_EVENT_LINES
_WITH_IDS: Final = FamilyView.RECONCILIATION_WITH_IDS


def test_change_event_fixture_mirrors_the_export_shape() -> None:
    data = _fixture(_CHANGE_EVENTS).read_bytes()
    plan = derive(prepare_export(data))
    # Quoted cells carry embedded line breaks: more physical lines than records.
    assert data.count(b"\n") > len(plan.layer_a.records)
    assert sum(r.embedded_line_breaks for r in plan.layer_a.rows) == 6
    assert plan.role_counts[RowRole.GRAND_TOTAL.value] == 1
    grand = plan.layer_a.rows[-1].cells
    assert grand[0] == "Grand Totals"
    assert [i for i, cell in enumerate(grand) if cell != ""] == [0, 10, 11]
    values = {v.raw_text for line in plan.lines for v in line.values}
    assert "($250.50)" in values and "$1,000.00" in values
    assert all(len(line.values[0].raw_text) == 15 for line in plan.lines)
    cost = [line.values[11].value for line in plan.lines]
    assert None in cost  # an empty Cost ROM is no value, never a zero


def test_paired_change_event_rows_are_two_lines_of_one_record() -> None:
    """Ruling P2-6: one key, two lines; both kept and both summed (P2-4)."""
    plan = derive(_prepare(_fixture(_CHANGE_EVENTS)))
    keys = [line.identity.key for line in plan.lines]
    assert all(line.identity.state is IdentityState.IDENTIFIED for line in plan.lines)
    pair = "change_event_line:900000000000011@900000000000101"
    assert [line.ordinal for line in plan.lines if line.identity.key == pair] == [1, 4]
    assert len(keys) == 8 and len(set(keys)) == 6
    # The pair's two rows differ (full row, revenue-only row); neither is dropped.
    first, second = (line for line in plan.lines if line.identity.key == pair)
    assert first.values[10].value == Decimal("1000.0000")
    assert second.values[10].value == Decimal("120.0000")
    assert second.values[9].raw_text == "" and second.values[11].value is None
    revenue = [c for c in plan.stated_totals if c.field_key == "change_event_line.revenue_rom"]
    assert revenue[0].computed_value == Decimal("1434.5000")
    assert revenue[0].outcome is ReconciliationOutcome.MATCH


def test_the_change_event_identity_keys_on_the_ids_not_the_numbers() -> None:
    plan = derive(_prepare(_fixture(_CHANGE_EVENTS)))
    for line in plan.lines:
        event_id, line_id = line.values[0].raw_text, line.values[8].raw_text
        assert line.identity.key == f"change_event_line:{event_id}@{line_id}"


def test_the_change_event_status_map() -> None:
    plan = derive(_prepare(_fixture(_CHANGE_EVENTS)))
    assert [line.status_class for line in plan.lines] == [
        StatusClass.OPEN,
        StatusClass.OPEN,
        StatusClass.PENDING,
        StatusClass.OPEN,
        StatusClass.CLOSED,
        StatusClass.PENDING,
        StatusClass.VOID,
        StatusClass.PENDING,
    ]
    adapter = next(a for a in REGISTRY.values() if a.view is _CHANGE_EVENTS)
    assert dict(adapter.status_exact) == {
        "Open": StatusClass.OPEN,
        "Pending": StatusClass.PENDING,
        "Closed": StatusClass.CLOSED,
        "Void": StatusClass.VOID,
    }
    assert not adapter.status_prefixes
    data = _fixture(_CHANGE_EVENTS).read_bytes().replace(b",Void,", b",Voided,", 1)
    voided = derive(prepare_export(data))
    assert voided.lines[6].status_class is StatusClass.UNKNOWN


def _revenue_total(stated: bytes) -> tuple[ReconciliationOutcome, ReconciliationOutcome]:
    data = _fixture(_CHANGE_EVENTS).read_bytes()
    assert data.count(b'"$1,434.50"') == 1
    plan = derive(prepare_export(data.replace(b'"$1,434.50"', stated)))
    assert plan.state is DerivationState.CLASSIFIED
    outcomes = {c.field_key: c.outcome for c in plan.stated_totals}
    return outcomes["change_event_line.revenue_rom"], outcomes["change_event_line.cost_rom"]


def test_a_one_cent_rounding_difference_matches_within_rounding() -> None:
    """Amendment A1: |computed - stated| <= $0.005 x N (8 revenue cells: $0.04)."""
    within = ReconciliationOutcome.MATCH_WITHIN_ROUNDING
    assert _revenue_total(b'"$1,434.50"') == (ReconciliationOutcome.MATCH,) * 2
    assert _revenue_total(b'"$1,434.51"') == (within, ReconciliationOutcome.MATCH)
    # The bound is inclusive: exactly $0.04 off is within; the next cent is not.
    assert _revenue_total(b'"$1,434.54"')[0] is within
    assert _revenue_total(b'"$1,434.46"')[0] is within
    assert _revenue_total(b'"$1,434.55"')[0] is ReconciliationOutcome.MISMATCH
    assert _revenue_total(b'"$1,434.45"')[0] is ReconciliationOutcome.MISMATCH


def test_cost_rom_counts_only_its_non_empty_cells() -> None:
    """N is the column's own non-empty cells: 4 Cost ROM cells bound it at $0.02.

    Counted over every detail row (8) the bound would be $0.04 and admit $0.03.
    """
    data = _fixture(_CHANGE_EVENTS).read_bytes()
    assert data.count(b'"$1,185.25"') == 1
    costs = [
        derive(prepare_export(data.replace(b'"$1,185.25"', stated))).stated_totals[1].outcome
        for stated in (b'"$1,185.27"', b'"$1,185.28"')
    ]
    assert costs == [ReconciliationOutcome.MATCH_WITHIN_ROUNDING, ReconciliationOutcome.MISMATCH]


def test_every_other_view_keeps_exact_matching() -> None:
    """Amendment A1 is scoped to `change_event_lines`; v1 and v2 reconciliation stay exact."""
    assert {a.view for a in REGISTRY.values() if a.grand_rounding_per_cell is not None} == {
        _CHANGE_EVENTS
    }
    adapter = next(a for a in REGISTRY.values() if a.view is _CHANGE_EVENTS)
    assert adapter.grand_rounding_per_cell == Decimal("0.005")
    for view, stated, off in (
        (_WITH_IDS, b"$190.00", b"$190.01"),
        (FamilyView.RECONCILIATION, b"Grand Totals,,,,,$350.00", b"Grand Totals,,,,,$350.01"),
    ):
        data = _fixture(view).read_bytes()
        assert data.count(stated) == 1
        plan = derive(prepare_export(data.replace(stated, off)))
        outcomes = {c.outcome for c in plan.stated_totals if c.scope.value == "grand"}
        assert ReconciliationOutcome.MISMATCH in outcomes, view
        assert ReconciliationOutcome.MATCH_WITHIN_ROUNDING not in outcomes, view


def test_the_grand_totals_row_is_the_grand_total_role_in_both_new_views() -> None:
    for view in (_CHANGE_EVENTS, _WITH_IDS):
        plan = derive(_prepare(_fixture(view)))
        roles = [row.role for row in plan.rows]
        assert roles[-1] is RowRole.GRAND_TOTAL and roles.count(RowRole.GRAND_TOTAL) == 1
        assert all(role is RowRole.DETAIL for role in roles[:-1])
        assert len(plan.lines) == len(roles) - 1
        assert {c.scope.value for c in plan.stated_totals} == {"grand"}


def test_reconciliation_with_ids_lines_status_and_identity() -> None:
    plan = derive(_prepare(_fixture(_WITH_IDS)))
    assert [(line.line_kind, line.status_class, line.identity.key) for line in plan.lines] == [
        (LineKind.PRIME_PCO_LINE, StatusClass.APPROVED, "pco_id:900000000000501"),
        (LineKind.PRIME_PCO_LINE, StatusClass.APPROVED, "pco_id:900000000000501"),
        (LineKind.PRIME_PCO_LINE, StatusClass.PENDING, "pco_id:900000000000502"),
        (LineKind.PRIME_PCO_LINE, StatusClass.PENDING, "pco_id:900000000000503"),
        (LineKind.PRIME_PCO_LINE, StatusClass.VOID, "pco_id:900000000000504"),
        (LineKind.PRIME_PCO_LINE, StatusClass.PENDING, "pco_id:900000000000505"),
        (LineKind.PRIME_PCO_LINE, StatusClass.PENDING, "pco_id:900000000000506"),
        (LineKind.COMMITMENT_CO_LINE, StatusClass.APPROVED, "commitment_co_id:900000000000701"),
        (LineKind.COMMITMENT_CO_LINE, StatusClass.APPROVED, "commitment_co_id:900000000000702"),
        (LineKind.COMMITMENT_CO_LINE, StatusClass.APPROVED, "commitment_co_id:900000000000703"),
    ]
    # Rows without a Prime CO exist; commitment-only rows have no PCO and no Prime CO.
    assert any(line.values[0].raw_text == "" for line in plan.lines[:7])
    for line in plan.lines[7:]:
        assert all(v.raw_text == "" for v in line.values[:9])
    # Non-unique commitment numbers, unique commitment IDs: no ambiguity reason.
    numbers = [line.values[10].raw_text for line in plan.lines[7:]]
    assert numbers.count("1") == 2
    assert len({line.identity.key for line in plan.lines[7:]}) == 3
    assert all(line.identity_reason is None for line in plan.lines)


def test_reconciliation_with_ids_identity_falls_back_to_the_prime_co_id() -> None:
    from my_pa.infrastructure.project_reports.pulse_csv import _reconciliation_ids_identity

    row = derive(_prepare(_fixture(_WITH_IDS))).rows[0]
    prime_only = (
        "900000000000601",
        "001",
        "",
        "",
        "",
        "Approved",
        "",
        "$1.00",
        "",
        "",
        "",
        "",
        "",
        "",
    )
    neither = ("", "", "", "", "", "Approved", "", "$1.00", "", "", "", "", "", "")
    identity, reason = _reconciliation_ids_identity(prime_only, row, LineKind.PRIME_PCO_LINE)
    assert (identity.key, reason) == ("prime_co_id:900000000000601", None)
    identity, reason = _reconciliation_ids_identity(neither, row, LineKind.PRIME_PCO_LINE)
    assert (identity.state, reason) == (IdentityState.IDENTITY_MISSING, RowReason.IDENTITY_MISSING)


def test_the_v1_reconciliation_view_is_unchanged_by_wp4p_2() -> None:
    """Ruling P2-1: `reconciliation` keeps its 11 columns, grouping and snapshot scope."""
    adapter = next(a for a in REGISTRY.values() if a.view is FamilyView.RECONCILIATION)
    assert len(adapter.fields) == 11 and adapter.keys.level1 == 0
    plan = derive(_prepare(_fixture(FamilyView.RECONCILIATION)))
    assert all(line.identity.state is IdentityState.SNAPSHOT_SCOPED for line in plan.lines)


def test_the_new_views_carry_no_project_number_cross_check() -> None:
    for view in (_CHANGE_EVENTS, _WITH_IDS):
        plan = derive(_prepare(_fixture(view)), project_number="SYN-0002")
        assert plan.cross_check is None and plan.state is DerivationState.CLASSIFIED
    buyout = derive(_prepare(_fixture(FamilyView.BUYOUT_SUMMARY)), project_number=PROJECT)
    with_ids = derive(_prepare(_fixture(_WITH_IDS)))
    # The buyout pair reads the v1 view only.
    assert pair_cross_report(buyout, with_ids).outcome is ReconciliationOutcome.NOT_CHECKED
