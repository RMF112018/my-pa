"""SCI-WP05 slice 2: design / RFI / submittal / workfront findings (SCI-T029).

Every oracle is a literal finding written by hand from the synthetic records
here, never computed by the code under test. Evaluation instant: Tue
2027-01-12 08:00. All data is synthetic and invented.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Final

import pytest

from my_pa.domain.schedule.scenario.model import parse_instant
from my_pa.domain.sci.receipt import AnalyticalClass, CalculationStatus, InputRef
from my_pa.domain.sci_design.facts import (
    AuthorityRole,
    Binding,
    DatedFact,
    DateKind,
    DesignInputError,
    DesignItem,
    ItemKind,
    ItemStatus,
    NativeRefs,
    Provenance,
    Relation,
    RelationKind,
    Requirement,
    SourceStamp,
)
from my_pa.domain.sci_design.findings import (
    Finding,
    FindingCode,
    FindingsOutcome,
    FindingsReport,
    FindingsRequest,
    detect_findings,
)

AS_OF: Final = "2027-01-12T08:00"
S: Final = ItemStatus
K: Final = ItemKind
F: Final = FindingCode
A: Final = AuthorityRole
SUBJECT: Final = "level2.duct-main"


def t(text: str) -> int:
    return parse_instant(text)


def stamp(name: str, as_of: str = "2027-01-04T08:00") -> SourceStamp:
    return SourceStamp(InputRef("synthetic_fixture", name, "v1"), t(as_of))


def design(
    key: str,
    kind: ItemKind,
    number: str | None,
    revision: int | None,
    status: ItemStatus,
    *,
    dates: dict[DateKind, str] | None = None,
    value: str | None = None,
    subject: str = SUBJECT,
    authority: AuthorityRole = AuthorityRole.ENGINEER,
    binding: Binding = Binding.SOURCE_BOUND,
    enrolled: bool = True,
    verified: bool = True,
    hold_point: bool = False,
    scheme: str = "numeric",
    source_as_of: str = "2027-01-04T08:00",
) -> DesignItem:
    return DesignItem(
        key=key,
        kind=kind,
        subject=subject,
        native_number=number,
        revision=revision,
        revision_scheme=scheme,
        status=status,
        authority=authority,
        source=stamp(key, source_as_of),
        locator=f"{key} locator",
        binding=binding,
        current_verified=verified,
        pdi_enrolled=enrolled,
        hold_point=hold_point,
        requirement=None if value is None else Requirement("duct_size", value),
        dates=tuple(DatedFact(kind, t(at)) for kind, at in (dates or {}).items()),
        refs=NativeRefs("pkg-mech", "wf-l2", None),
    )


def link(
    kind: RelationKind,
    source: str,
    target: str,
    provenance: Provenance = Provenance.SOURCE_LINK,
    relied_at: str | None = None,
) -> Relation:
    evidence = None if provenance is Provenance.CANDIDATE else stamp(f"link-{source}-{target}")
    return Relation(
        kind, source, target, provenance, evidence, None if relied_at is None else t(relied_at)
    )


def _dated(changes: dict[str, object]) -> dict[str, object]:
    dates = changes.get("dates")
    if isinstance(dates, dict):
        changes = {**changes, "dates": tuple(DatedFact(kind, t(at)) for kind, at in dates.items())}
    if "value" in changes:
        value = changes.pop("value")
        assert isinstance(value, str)
        changes["requirement"] = Requirement("duct_size", value)
    return changes


def drawing(key: str = "dwg-r1", revision: int = 1, **changes: object) -> DesignItem:
    base = design(
        key,
        K.DRAWING,
        "A-101",
        revision,
        S.APPROVED,
        dates={DateKind.ISSUED: "2027-01-04T08:00", DateKind.APPROVED: "2027-01-04T08:00"},
    )
    return replace(base, **_dated(changes))  # type: ignore[arg-type]


def rfi(key: str = "rfi7-0", status: ItemStatus = S.OPEN, **changes: object) -> DesignItem:
    base = design(
        key,
        K.RFI,
        "RFI-7",
        0,
        status,
        dates={DateKind.REQUESTED: "2027-01-04T08:00", DateKind.DUE: "2027-01-08T16:00"},
    )
    return replace(base, **_dated(changes))  # type: ignore[arg-type]


def run(
    items: tuple[DesignItem, ...],
    relations: tuple[Relation, ...] = (),
    *,
    order: tuple[AuthorityRole, ...] | None = (A.OWNER, A.ENGINEER),
    threshold: int = 2,
) -> FindingsReport:
    return detect_findings(FindingsRequest(items, relations, t(AS_OF), order, threshold))


def found(report: FindingsReport) -> list[tuple[FindingCode, str, tuple[str, ...], str]]:
    return [(item.code, item.subject, item.keys, item.detail) for item in report.findings]


# --- complete, clear coverage --------------------------------------------------------------


def test_complete_coverage_with_nothing_wrong_is_the_only_clear_result() -> None:
    closed = rfi(
        status=S.CLOSED,
        dates={DateKind.REQUESTED: "2027-01-04T08:00", DateKind.RESPONDED: "2027-01-07T10:00"},
    )
    report = run((drawing(), closed))
    assert found(report) == []
    assert report.outcome is FindingsOutcome.NO_FINDINGS_IN_SCOPE
    assert report.no_conflict_claimed
    assert report.status is CalculationStatus.EXACT
    assert report.analytical_class is AnalyticalClass.DERIVATION
    assert report.deterministic


# --- coverage gaps are never "no conflict" -------------------------------------------------


def test_missing_pdi_enrollment_and_unverified_currentness_are_coverage_gaps_not_clear() -> None:
    report = run((drawing(pdi_enrolled=False, current_verified=False),))
    assert found(report) == [
        (F.COVERAGE_GAP, SUBJECT, ("dwg-r1",), "currentness_unverified"),
        (F.COVERAGE_GAP, SUBJECT, ("dwg-r1",), "pdi_not_enrolled"),
    ]
    assert report.outcome is FindingsOutcome.COVERAGE_GAP
    assert not report.no_conflict_claimed
    assert report.status is CalculationStatus.CONDITIONAL
    assert report.analytical_class is AnalyticalClass.DETERMINISTIC_CONDITIONAL


def test_a_staged_passage_is_a_coverage_gap_and_never_the_current_version() -> None:
    staged = drawing("dwg-r2", 2, binding=Binding.STAGED)
    report = run((drawing(), staged))
    assert found(report) == [(F.COVERAGE_GAP, SUBJECT, ("dwg-r2",), "staged_not_current")]
    controlling = report.resolutions[0].controlling
    assert controlling is not None and controlling.key == "dwg-r1"


def test_a_source_stated_after_the_evaluation_instant_is_excluded_as_a_gap() -> None:
    late = drawing("dwg-r2", 2, source=stamp("dwg-r2", "2027-01-13T08:00"))
    report = run((drawing(), late))
    assert found(report) == [(F.COVERAGE_GAP, SUBJECT, ("dwg-r2",), "source_after_as_of")]


def test_incomparable_versions_are_a_gap_not_an_ordering() -> None:
    report = run((drawing(), drawing("dwg-rb", 2, revision_scheme="alpha")))
    assert found(report) == [
        (
            F.COVERAGE_GAP,
            SUBJECT,
            ("dwg-r1", "dwg-rb"),
            "versions_incomparable:schemes:alpha,numeric",
        )
    ]


# --- RFI open / closed / identity missing -----------------------------------------------------


def test_an_open_rfi_past_its_due_date_without_a_response_is_missing_response() -> None:
    report = run((rfi(),))
    assert found(report) == [(F.MISSING_RESPONSE, SUBJECT, ("rfi7-0",), "due:2027-01-08T16:00")]
    assert report.outcome is FindingsOutcome.FINDINGS


def test_an_open_rfi_not_yet_due_or_with_a_response_date_is_not_missing() -> None:
    not_due = rfi(dates={DateKind.REQUESTED: "2027-01-04T08:00", DateKind.DUE: "2027-01-12T08:00"})
    assert found(run((not_due,))) == []
    answered = rfi(
        dates={
            DateKind.REQUESTED: "2027-01-04T08:00",
            DateKind.DUE: "2027-01-08T16:00",
            DateKind.RESPONDED: "2027-01-08T09:00",
        }
    )
    assert found(run((answered,))) == []


def test_an_open_rfi_without_a_due_date_is_a_gap_not_on_time() -> None:
    report = run((rfi(dates={DateKind.REQUESTED: "2027-01-04T08:00"}),))
    assert found(report) == [(F.COVERAGE_GAP, SUBJECT, ("rfi7-0",), "due_missing")]


def test_a_closed_rfi_whose_answer_is_only_approved_dated_is_not_read_as_responded() -> None:
    """Date kinds are never conflated: an approved date is not a response date."""
    closed = rfi(status=S.CLOSED, dates={DateKind.APPROVED: "2027-01-07T10:00"})
    assert found(run((closed,))) == [
        (F.COVERAGE_GAP, SUBJECT, ("rfi7-0",), "response_date_missing")
    ]


def test_a_later_closed_record_closes_the_open_rfi() -> None:
    closed = rfi(
        "rfi7-1",
        S.CLOSED,
        revision=1,
        dates={DateKind.RESPONDED: "2027-01-07T10:00"},
    )
    assert found(run((rfi(), closed))) == []


def test_an_identity_missing_rfi_is_only_a_coverage_gap() -> None:
    report = run((rfi("rfi-x", native_number=None),))
    assert found(report) == [(F.COVERAGE_GAP, SUBJECT, ("rfi-x",), "identity_missing")]
    assert report.outcome is FindingsOutcome.COVERAGE_GAP


def test_an_unknown_rfi_status_is_never_closed_nor_clear() -> None:
    report = run((rfi(status=S.UNKNOWN),))
    assert found(report) == [(F.COVERAGE_GAP, SUBJECT, ("rfi7-0",), "status_unknown")]
    assert not report.no_conflict_claimed


def test_an_undecided_hold_point_is_open() -> None:
    held = design("coord-3", K.COORDINATION, "CO-3", 0, S.OPEN, hold_point=True)
    report = run((replace(held, dates=(DatedFact(DateKind.DUE, t("2027-01-20T16:00")),)),))
    assert found(report) == [(F.HOLD_POINT_OPEN, SUBJECT, ("coord-3",), "open")]


# --- contradiction and contested scope -----------------------------------------------------------


def _contested(owner_value: str | None = None) -> tuple[DesignItem, ...]:
    items = [
        drawing(value="600x400"),
        design("sk-12", K.DRAWING, "SK-12", 0, S.APPROVED, value="800x400"),
    ]
    if owner_value is not None:
        items.append(
            design(
                "md-4",
                K.MEETING_DECISION,
                "MD-4",
                0,
                S.CLOSED,
                value=owner_value,
                authority=A.OWNER,
            )
        )
    return tuple(items)


def test_contested_scope_between_equal_authorities_is_an_unresolved_contradiction() -> None:
    report = run(_contested())
    assert found(report) == [
        (
            F.UNRESOLVED_CONTRADICTION,
            SUBJECT,
            ("dwg-r1", "sk-12"),
            "duct_size:equal_authority_conflict:dwg-r1=600x400;sk-12=800x400",
        )
    ]


def test_a_contradiction_without_a_verified_order_abstains_rather_than_picking() -> None:
    report = run(_contested(), order=None)
    assert found(report) == [
        (
            F.UNRESOLVED_CONTRADICTION,
            SUBJECT,
            ("dwg-r1", "sk-12"),
            "duct_size:precedence_order_missing:dwg-r1=600x400;sk-12=800x400",
        )
    ]


def test_a_higher_authority_decision_resolves_the_contested_scope() -> None:
    assert found(run(_contested(owner_value="700x400"))) == []


def test_two_disagreeing_records_of_one_revision_are_a_contradiction() -> None:
    report = run(
        (
            drawing(value="600x400"),
            drawing("dwg-r1b", 1, requirement=Requirement("duct_size", "700x400")),
        )
    )
    assert found(report) == [
        (
            F.UNRESOLVED_CONTRADICTION,
            SUBJECT,
            ("dwg-r1", "dwg-r1b"),
            "revision_conflict:rev1:dwg-r1,dwg-r1b",
        )
    ]


# --- revision after reliance / superseded drawing ---------------------------------------------


def _revised() -> tuple[DesignItem, ...]:
    newer = drawing(
        "dwg-r2",
        2,
        dates=(
            DatedFact(DateKind.APPROVED, t("2027-01-11T08:00")),
            DatedFact(DateKind.ISSUED, t("2027-01-11T08:00")),
        ),
    )
    return (drawing(), newer)


def test_a_revision_issued_after_a_confirmed_reliance_is_found() -> None:
    relied = link(RelationKind.RELIES_ON, "sub-17", "dwg-r1", relied_at="2027-01-06T08:00")
    report = run(_revised(), (relied,))
    assert found(report) == [
        (
            F.REVISION_AFTER_RELIANCE,
            SUBJECT,
            ("dwg-r1", "dwg-r2", "sub-17"),
            "rev1->rev2:issued:2027-01-11T08:00:relied:2027-01-06T08:00",
        )
    ]


def test_a_revision_issued_at_the_reliance_instant_is_not_after_it() -> None:
    relied = link(RelationKind.RELIES_ON, "sub-17", "dwg-r1", relied_at="2027-01-11T08:00")
    assert [item.code for item in run(_revised(), (relied,)).findings] == [F.RELIANCE_ON_SUPERSEDED]


def test_reliance_on_an_already_superseded_drawing_is_its_own_finding() -> None:
    relied = link(RelationKind.RELIES_ON, "sub-17", "dwg-r1", relied_at="2027-01-11T09:00")
    assert [item.code for item in run(_revised(), (relied,)).findings] == [F.RELIANCE_ON_SUPERSEDED]


def test_reliance_on_the_current_revision_is_not_a_finding() -> None:
    relied = link(RelationKind.RELIES_ON, "sub-17", "dwg-r2", relied_at="2027-01-11T09:00")
    assert found(run(_revised(), (relied,))) == []


def test_a_newer_revision_without_an_issued_date_is_a_gap_not_a_clear() -> None:
    newer = drawing("dwg-r2", 2, dates=(DatedFact(DateKind.APPROVED, t("2027-01-11T08:00")),))
    relied = link(RelationKind.RELIES_ON, "sub-17", "dwg-r1", relied_at="2027-01-06T08:00")
    assert found(run((drawing(), newer), (relied,))) == [
        (F.COVERAGE_GAP, SUBJECT, ("dwg-r2",), "issued_date_missing")
    ]


def test_a_text_only_candidate_reliance_is_a_note_and_no_finding() -> None:
    candidate = link(
        RelationKind.RELIES_ON,
        "sub-17",
        "dwg-r1",
        Provenance.CANDIDATE,
        relied_at="2027-01-06T08:00",
    )
    report = run(_revised(), (candidate,))
    assert found(report) == []
    assert report.notes == ("candidate_unconfirmed:relies_on:sub-17->dwg-r1",)


# --- design release gap ---------------------------------------------------------------------


def test_a_workfront_requiring_a_working_only_drawing_has_a_design_release_gap() -> None:
    working = drawing(status=S.WORKING, dates=())
    report = run((working,), (link(RelationKind.REQUIRES, "wf-l2", "dwg-r1"),))
    assert found(report) == [
        (F.DESIGN_RELEASE_GAP, SUBJECT, ("dwg-r1", "wf-l2"), "drawing:A-101:working_only")
    ]
    assert report.assumptions == ("working_only:drawing:A-101",)
    assert report.status is CalculationStatus.CONDITIONAL


def test_a_workfront_requiring_an_approved_drawing_has_no_gap() -> None:
    assert found(run((drawing(),), (link(RelationKind.REQUIRES, "wf-l2", "dwg-r1"),))) == []


def test_a_workfront_requiring_an_open_rfi_answer_has_a_gap() -> None:
    open_rfi = rfi(dates={DateKind.DUE: "2027-01-20T16:00"})
    report = run((open_rfi,), (link(RelationKind.REQUIRES, "act-200", "rfi7-0"),))
    assert found(report) == [
        (F.DESIGN_RELEASE_GAP, SUBJECT, ("act-200", "rfi7-0"), "rfi:RFI-7:undecided")
    ]


def test_a_candidate_requirement_is_only_a_note() -> None:
    working = drawing(status=S.WORKING, dates=())
    report = run(
        (working,), (link(RelationKind.REQUIRES, "wf-l2", "dwg-r1", Provenance.CANDIDATE),)
    )
    assert found(report) == []
    assert report.notes == ("candidate_unconfirmed:requires:wf-l2->dwg-r1",)


def test_a_relation_to_an_unknown_record_is_a_gap() -> None:
    report = run((drawing(),), (link(RelationKind.REQUIRES, "wf-l2", "dwg-zz"),))
    assert found(report) == [(F.COVERAGE_GAP, "dwg-zz", ("wf-l2",), "relation_target_unknown")]


# --- repeated decision debt --------------------------------------------------------------------


def _debt() -> tuple[tuple[DesignItem, ...], tuple[Relation, ...]]:
    responded = {DateKind.RESPONDED: "2027-01-05T08:00"}
    items = (
        design("rfi9-0", K.RFI, "RFI-9", 0, S.CLOSED, dates=responded),
        design("rfi9-1", K.RFI, "RFI-9", 1, S.REOPENED, dates={DateKind.DUE: "2027-01-20T16:00"}),
        design("rfi9-2", K.RFI, "RFI-9", 2, S.REOPENED, dates={DateKind.DUE: "2027-01-25T16:00"}),
        design("rfi12-0", K.RFI, "RFI-12", 0, S.CLOSED, dates=responded),
        design("rfi13-0", K.RFI, "RFI-13", 0, S.CLOSED, dates=responded),
    )
    relations = (
        link(RelationKind.REOPENS, "rfi12-0", "rfi9-0"),
        link(RelationKind.REOPENS, "rfi13-0", "rfi9-0", Provenance.CANDIDATE),
    )
    return items, relations


def test_decision_debt_counts_reopened_and_confirmed_reasked_decisions_over_the_threshold() -> None:
    items, relations = _debt()
    report = run(items, relations, threshold=2)
    assert found(report) == [
        (F.DECISION_DEBT, SUBJECT, ("rfi12-0", "rfi9-1", "rfi9-2"), "count=3>threshold=2")
    ]
    assert report.notes == ("candidate_unconfirmed:reopens:rfi13-0->rfi9-0",)


def test_decision_debt_at_the_threshold_is_not_over_it() -> None:
    items, relations = _debt()
    assert found(run(items, relations, threshold=3)) == []


# --- request validation, ordering, repeatability -------------------------------------------------


def test_duplicate_item_keys_and_a_bad_order_are_refused() -> None:
    with pytest.raises(DesignInputError) as raised:
        run((drawing(), drawing()))
    assert raised.value.code == "key_duplicate"
    with pytest.raises(DesignInputError) as raised:
        run((drawing(),), order=(A.OWNER, A.OWNER))
    assert raised.value.code == "authority_order_invalid"
    with pytest.raises(DesignInputError):
        run((drawing(),), threshold=-1)


def _everything() -> tuple[tuple[DesignItem, ...], tuple[Relation, ...]]:
    debt_items, debt_relations = _debt()
    items = (
        *_contested(),
        replace(_revised()[1], requirement=Requirement("duct_size", "600x400")),
        rfi("rfi7-0"),
        rfi("rfi-x", native_number=None),
        replace(drawing("spec-1", 0), kind=K.SPEC, native_number="23-31-00", pdi_enrolled=False),
        *debt_items,
    )
    relations = (
        link(RelationKind.RELIES_ON, "sub-17", "dwg-r1", relied_at="2027-01-06T08:00"),
        link(RelationKind.REQUIRES, "act-200", "rfi7-0"),
        *debt_relations,
    )
    return items, relations


def test_findings_are_ordered_by_code_and_independent_of_input_order() -> None:
    items, relations = _everything()
    report = run(items, relations)
    assert [item.code for item in report.findings] == [
        F.UNRESOLVED_CONTRADICTION,
        F.REVISION_AFTER_RELIANCE,
        F.MISSING_RESPONSE,
        F.DESIGN_RELEASE_GAP,
        F.DECISION_DEBT,
        F.COVERAGE_GAP,
        F.COVERAGE_GAP,
    ]
    assert report.of(F.COVERAGE_GAP) == (
        Finding(F.COVERAGE_GAP, SUBJECT, ("rfi-x",), "identity_missing"),
        Finding(F.COVERAGE_GAP, SUBJECT, ("spec-1",), "pdi_not_enrolled"),
    )
    for shift in range(len(items)):
        shuffled_items = [*items[shift:], *items[:shift]]
        shuffled_relations = [
            *relations[shift % len(relations) :],
            *relations[: shift % len(relations)],
        ]
        if shift % 2:
            shuffled_items.reverse()
        again = run(tuple(shuffled_items), tuple(shuffled_relations))
        assert again.digest == report.digest
        assert again == report


def test_the_report_is_repeatable_and_its_digest_tracks_content() -> None:
    items, relations = _everything()
    first, second = run(items, relations), run(items, relations)
    assert first.digest == second.digest
    assert run(items, relations, threshold=3).digest != first.digest
