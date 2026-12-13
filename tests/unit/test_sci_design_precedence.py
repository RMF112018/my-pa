"""SCI-WP05 slice 2: version and authority precedence (SCI-T029).

Hand oracles over synthetic records: drawing A-101 (revisions 1..3),
spec 23-31-00, RFI-7. The latest approved revision controls a document;
a newer working revision is pending and never displaces it. Disagreeing
requirement statements are ranked only by the caller's authority order and
never by latest/last/largest. All data is synthetic and invented.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Final

from my_pa.domain.schedule.scenario.model import parse_instant
from my_pa.domain.sci.receipt import InputRef
from my_pa.domain.sci_design.facts import (
    AuthorityRole,
    Binding,
    DatedFact,
    DateKind,
    DesignItem,
    ItemKind,
    ItemStatus,
    NativeRefs,
    Requirement,
    SourceStamp,
)
from my_pa.domain.sci_design.precedence import (
    PrecedenceCode,
    VersionBasis,
    controlling_requirement,
    current_version,
)

A: Final = AuthorityRole
S: Final = ItemStatus
NO_REFS: Final = NativeRefs(None, None, None)


def design(
    key: str,
    revision: int | None,
    status: ItemStatus,
    *,
    kind: ItemKind = ItemKind.DRAWING,
    number: str | None = "A-101",
    scheme: str = "numeric",
    authority: AuthorityRole = AuthorityRole.ENGINEER,
    binding: Binding = Binding.SOURCE_BOUND,
    value: str | None = None,
    subject: str = "level2.duct-main",
    attribute: str = "duct_size",
    as_of: str = "2027-01-04T08:00",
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
        source=SourceStamp(InputRef("synthetic_fixture", key, "v1"), parse_instant(as_of)),
        locator=f"{key} locator",
        binding=binding,
        current_verified=True,
        pdi_enrolled=True,
        hold_point=False,
        requirement=None if value is None else Requirement(attribute, value),
        dates=(),
        refs=NO_REFS,
    )


# --- versions -------------------------------------------------------------------------------


def test_latest_approved_controls_and_a_newer_working_revision_is_pending() -> None:
    resolved = current_version(
        (
            design("r3", 3, S.WORKING),
            design("r1", 1, S.APPROVED),
            design("r2", 2, S.APPROVED),
        )
    )
    assert resolved.code is None
    assert resolved.controlling is not None and resolved.controlling.key == "r2"
    assert resolved.basis is VersionBasis.APPROVED
    assert resolved.superseded == ("r1",)
    assert resolved.pending == ("r3",)


def test_a_superseded_drawing_is_detected_by_revision_and_by_its_own_status() -> None:
    resolved = current_version(
        (
            design("r1", 1, S.APPROVED),
            design("r2", 2, S.SUPERSEDED),
            design("r3", 3, S.APPROVED),
        )
    )
    assert resolved.controlling is not None and resolved.controlling.key == "r3"
    assert resolved.superseded == ("r1", "r2")
    assert resolved.pending == ()


def test_a_self_declared_superseded_revision_never_controls() -> None:
    resolved = current_version((design("r1", 1, S.APPROVED), design("r2", 2, S.SUPERSEDED)))
    assert resolved.controlling is not None and resolved.controlling.key == "r1"
    assert resolved.superseded == ("r2",)


def test_without_an_approved_revision_the_latest_working_one_controls_conditionally() -> None:
    resolved = current_version((design("r1", 1, S.WORKING), design("r2", 2, S.WORKING)))
    assert resolved.controlling is not None and resolved.controlling.key == "r2"
    assert resolved.basis is VersionBasis.WORKING_ONLY
    assert not resolved.approved


def test_an_unknown_status_is_neither_approved_nor_working() -> None:
    resolved = current_version((design("r1", 1, S.UNKNOWN),))
    assert resolved.controlling is None
    assert resolved.code is PrecedenceCode.NO_CURRENT_VERSION
    newer = current_version((design("r1", 1, S.APPROVED), design("r2", 2, S.UNKNOWN)))
    assert newer.controlling is not None and newer.controlling.key == "r1"
    assert newer.pending == ("r2",)


def test_a_staged_passage_is_never_current() -> None:
    resolved = current_version(
        (design("r1", 1, S.APPROVED), design("r2", 2, S.APPROVED, binding=Binding.STAGED))
    )
    assert resolved.controlling is not None and resolved.controlling.key == "r1"
    assert resolved.staged == ("r2",)
    only = current_version((design("r2", 2, S.APPROVED, binding=Binding.STAGED),))
    assert (only.code, only.detail) == (PrecedenceCode.NO_CURRENT_VERSION, "staged_only")


def test_incomparable_versions_are_rejected_not_ordered() -> None:
    schemes = current_version(
        (design("r1", 1, S.APPROVED), design("rb", 2, S.APPROVED, scheme="alpha"))
    )
    assert (schemes.code, schemes.detail) == (
        PrecedenceCode.VERSIONS_INCOMPARABLE,
        "schemes:alpha,numeric",
    )
    assert schemes.controlling is None
    missing = current_version((design("r1", 1, S.APPROVED), design("rx", None, S.APPROVED)))
    assert (missing.code, missing.detail) == (
        PrecedenceCode.VERSIONS_INCOMPARABLE,
        "revision_missing:rx",
    )


def test_two_families_or_a_missing_identity_are_incomparable_scope() -> None:
    families = current_version(
        (design("a", 1, S.APPROVED), design("b", 1, S.APPROVED, number="A-102"))
    )
    assert (families.code, families.detail) == (
        PrecedenceCode.SCOPE_INCOMPARABLE,
        "drawing:A-101,drawing:A-102",
    )
    identity = current_version((design("rfi-x", 0, S.OPEN, kind=ItemKind.RFI, number=None),))
    assert (identity.code, identity.detail) == (
        PrecedenceCode.SCOPE_INCOMPARABLE,
        "identity_missing",
    )


def test_two_disagreeing_records_of_one_revision_abstain_naming_both() -> None:
    resolved = current_version(
        (
            design("r2b", 2, S.APPROVED, value="700x400"),
            design("r2a", 2, S.APPROVED, value="600x400"),
        )
    )
    assert (resolved.code, resolved.detail) == (PrecedenceCode.REVISION_CONFLICT, "rev2:r2a,r2b")
    assert resolved.controlling is None


def test_two_records_of_one_revision_with_different_dates_or_hold_points_conflict() -> None:
    """Never silently last: which record's due date is current is not chosen."""
    first = design("rfi7-0a", 0, S.OPEN, kind=ItemKind.RFI, number="RFI-7")
    due = replace(
        first, key="rfi7-0b", dates=(DatedFact(DateKind.DUE, parse_instant("2027-01-08T16:00")),)
    )
    dated = current_version((first, due))
    assert (dated.code, dated.detail) == (PrecedenceCode.REVISION_CONFLICT, "rev0:rfi7-0a,rfi7-0b")
    held = current_version((first, replace(first, key="rfi7-0c", hold_point=True)))
    assert (held.code, held.detail) == (PrecedenceCode.REVISION_CONFLICT, "rev0:rfi7-0a,rfi7-0c")


def test_two_agreeing_records_of_one_revision_corroborate() -> None:
    resolved = current_version(
        (
            design("r2b", 2, S.APPROVED, value="600x400"),
            design("r2a", 2, S.APPROVED, value="600x400"),
        )
    )
    assert resolved.code is None
    assert resolved.controlling is not None and resolved.controlling.key == "r2b"


def test_a_tracked_rfi_is_its_latest_record() -> None:
    records = (
        design("rfi7-0", 0, S.OPEN, kind=ItemKind.RFI, number="RFI-7"),
        design("rfi7-1", 1, S.CLOSED, kind=ItemKind.RFI, number="RFI-7"),
    )
    resolved = current_version(records)
    assert resolved.controlling is not None and resolved.controlling.key == "rfi7-1"
    assert resolved.basis is VersionBasis.LATEST_RECORD
    assert resolved.superseded == ("rfi7-0",)
    assert current_version(tuple(reversed(records))) == resolved


# --- requirement authority --------------------------------------------------------------------


def stmt(
    key: str, value: str, authority: AuthorityRole, as_of: str = "2027-01-04T08:00"
) -> DesignItem:
    return design(key, 1, S.APPROVED, number=key, value=value, authority=authority, as_of=as_of)


def test_agreeing_statements_corroborate() -> None:
    resolved = controlling_requirement(
        (stmt("dwg", "600x400", A.ENGINEER), stmt("spec", "600x400", A.ARCHITECT)), None
    )
    assert (resolved.value, resolved.controlling, resolved.code) == (
        "600x400",
        ("dwg", "spec"),
        None,
    )


def test_without_a_verified_authority_order_a_conflict_abstains_naming_every_claim() -> None:
    resolved = controlling_requirement(
        (stmt("spec", "700x400", A.ARCHITECT), stmt("dwg", "600x400", A.ENGINEER)), None
    )
    assert resolved.value is None
    assert (resolved.code, resolved.detail) == (
        PrecedenceCode.PRECEDENCE_ORDER_MISSING,
        "dwg=600x400;spec=700x400",
    )


def test_the_caller_order_decides_and_names_what_it_overrides() -> None:
    resolved = controlling_requirement(
        (
            stmt("dwg", "600x400", A.ENGINEER, as_of="2027-01-09T08:00"),
            stmt("owner-dec", "700x400", A.OWNER, as_of="2027-01-04T08:00"),
        ),
        (A.OWNER, A.ENGINEER),
    )
    assert (resolved.value, resolved.controlling, resolved.overridden) == (
        "700x400",
        ("owner-dec",),
        ("dwg",),
    )


def test_equal_authority_conflict_abstains_and_never_takes_the_latest_or_largest() -> None:
    """Contested scope: the later and the larger statement both lose to abstention."""
    resolved = controlling_requirement(
        (
            stmt("dwg", "600x400", A.ENGINEER, as_of="2027-01-04T08:00"),
            stmt("sk-12", "800x400", A.ENGINEER, as_of="2027-01-11T08:00"),
            stmt("spec", "700x400", A.ARCHITECT),
        ),
        (A.ENGINEER, A.ARCHITECT),
    )
    assert resolved.value is None
    assert (resolved.code, resolved.detail) == (
        PrecedenceCode.EQUAL_AUTHORITY_CONFLICT,
        "dwg=600x400;sk-12=800x400",
    )


def test_an_authority_the_order_does_not_rank_abstains() -> None:
    resolved = controlling_requirement(
        (stmt("dwg", "600x400", A.ENGINEER), stmt("sub", "650x400", A.SUBCONTRACTOR)),
        (A.OWNER, A.ENGINEER),
    )
    assert resolved.code is PrecedenceCode.PRECEDENCE_ORDER_MISSING


def test_statements_about_different_subjects_or_attributes_are_incomparable() -> None:
    subjects = controlling_requirement(
        (
            design("a", 1, S.APPROVED, number="a", value="1", subject="level2.duct-main"),
            design("b", 1, S.APPROVED, number="b", value="2", subject="level3.duct-main"),
        ),
        (A.ENGINEER,),
    )
    assert (subjects.code, subjects.detail) == (
        PrecedenceCode.SCOPE_INCOMPARABLE,
        "level2.duct-main,level3.duct-main/duct_size",
    )
    attributes = controlling_requirement(
        (
            design("a", 1, S.APPROVED, number="a", value="1", attribute="duct_size"),
            design("b", 1, S.APPROVED, number="b", value="2", attribute="insulation"),
        ),
        (A.ENGINEER,),
    )
    assert attributes.code is PrecedenceCode.SCOPE_INCOMPARABLE


def test_resolutions_do_not_depend_on_input_order() -> None:
    records = (
        design("r3", 3, S.WORKING),
        design("r1", 1, S.APPROVED),
        design("r2", 2, S.APPROVED),
    )
    assert current_version(records) == current_version(tuple(reversed(records)))
    statements = (stmt("dwg", "600x400", A.ENGINEER), stmt("spec", "700x400", A.ENGINEER))
    order = (A.ENGINEER,)
    assert controlling_requirement(statements, order) == controlling_requirement(
        tuple(reversed(statements)), order
    )
