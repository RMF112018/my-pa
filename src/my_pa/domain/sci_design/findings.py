"""SCI-R029: deterministic design / RFI / submittal / workfront findings.

`detect_findings` reads design items and relations as of one evaluation
instant and reports, by code:

* `unresolved_contradiction`: two current statements of one requirement that
  precedence cannot resolve (no authority order, an unranked authority, equal
  authorities disagreeing) or two records of one revision that disagree;
* `revision_after_reliance`: a confirmed reliance on a revision that a newer
  controlling revision, issued *after* the reliance instant, has replaced;
  `reliance_on_superseded` when the newer revision was issued before it;
* `missing_response`: an open (or reopened) RFI, submittal or coordination
  record whose due date has passed without a stated response date;
* `hold_point_open`: a hold-point record that is not decided (closed/approved);
* `design_release_gap`: a confirmed requirement of a workfront, package or
  activity on a design record that has no approved (or decided) current version;
* `decision_debt`: a subject whose reopened / re-asked decisions number more
  than the caller's threshold;
* `coverage_gap`: missing PDI enrollment, unverified source currentness, a
  staged passage, an identity-missing record, an `unknown` status, a missing
  due/response/approval/issued date, incomparable versions, a source stated
  after the evaluation instant, or a relation to an unknown record.

A coverage gap is never "no conflict": the outcome is then `coverage_gap` (or
`findings`) and the label is `conditional`. Candidate (lexical/fuzzy) relations
produce a `candidate_unconfirmed` note and nothing else. Findings are ordered
by code, then subject, keys and detail, so the digest does not depend on the
input order.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from my_pa.domain.schedule.canonical import canonical_json_bytes
from my_pa.domain.schedule.scenario.model import format_instant
from my_pa.domain.sci.receipt import AnalyticalClass, CalculationStatus, InputRef
from my_pa.domain.sci_design.facts import (
    DECIDED_STATUSES,
    DOCUMENT_KINDS,
    AuthorityRole,
    DateKind,
    DesignInputError,
    DesignItem,
    ItemKind,
    ItemStatus,
    Relation,
    RelationKind,
)
from my_pa.domain.sci_design.precedence import (
    PrecedenceCode,
    VersionBasis,
    VersionResolution,
    controlling_requirement,
    current_version,
)

__all__ = [
    "FINDINGS_DIGEST_PREFIX",
    "RESPONSE_KINDS",
    "Finding",
    "FindingCode",
    "FindingsOutcome",
    "FindingsReport",
    "FindingsRequest",
    "GapCode",
    "detect_findings",
]

FINDINGS_DIGEST_PREFIX: Final = b"sci-design-findings-v1\n"
#: Kinds that await a response by a due date.
RESPONSE_KINDS: Final = frozenset({ItemKind.RFI, ItemKind.SUBMITTAL, ItemKind.COORDINATION})
_AWAITING: Final = frozenset({ItemStatus.OPEN, ItemStatus.REOPENED})
_DETAIL_LIMIT: Final = 256


class FindingCode(StrEnum):
    UNRESOLVED_CONTRADICTION = "unresolved_contradiction"
    REVISION_AFTER_RELIANCE = "revision_after_reliance"
    RELIANCE_ON_SUPERSEDED = "reliance_on_superseded"
    MISSING_RESPONSE = "missing_response"
    HOLD_POINT_OPEN = "hold_point_open"
    DESIGN_RELEASE_GAP = "design_release_gap"
    DECISION_DEBT = "decision_debt"
    COVERAGE_GAP = "coverage_gap"


class GapCode(StrEnum):
    PDI_NOT_ENROLLED = "pdi_not_enrolled"
    CURRENTNESS_UNVERIFIED = "currentness_unverified"
    STAGED_NOT_CURRENT = "staged_not_current"
    IDENTITY_MISSING = "identity_missing"
    STATUS_UNKNOWN = "status_unknown"
    DUE_MISSING = "due_missing"
    RESPONSE_DATE_MISSING = "response_date_missing"
    APPROVAL_DATE_MISSING = "approval_date_missing"
    ISSUED_DATE_MISSING = "issued_date_missing"
    SOURCE_AFTER_AS_OF = "source_after_as_of"
    RELATION_TARGET_UNKNOWN = "relation_target_unknown"
    VERSIONS_INCOMPARABLE = "versions_incomparable"
    NO_CURRENT_VERSION = "no_current_version"


class FindingsOutcome(StrEnum):
    FINDINGS = "findings"
    COVERAGE_GAP = "coverage_gap"
    NO_FINDINGS_IN_SCOPE = "no_findings_in_scope"


def _bounded(text: str, fallback: str) -> str:
    return text if len(text) <= _DETAIL_LIMIT else fallback


@dataclass(frozen=True, slots=True)
class Finding:
    code: FindingCode
    subject: str
    keys: tuple[str, ...]
    detail: str

    def canonical(self) -> dict[str, object]:
        return {
            "code": self.code.value,
            "subject": self.subject,
            "keys": list(self.keys),
            "detail": self.detail,
        }

    def sort_key(self) -> tuple[int, str, tuple[str, ...], str]:
        return (list(FindingCode).index(self.code), self.subject, self.keys, self.detail)


@dataclass(frozen=True, slots=True)
class FindingsRequest:
    """One evaluation. `as_of` is the evaluation instant (never read from a clock).

    `authority_order` is the caller's contractual order of precedence (highest
    first), or `None` when none is verified. `decision_debt_threshold` is the
    caller's policy: more reopened / re-asked decisions on one subject than this
    is decision debt. Neither has a default.
    """

    items: tuple[DesignItem, ...]
    relations: tuple[Relation, ...]
    as_of: int
    authority_order: tuple[AuthorityRole, ...] | None
    decision_debt_threshold: int

    def __post_init__(self) -> None:
        for name in ("as_of", "decision_debt_threshold"):
            value: object = getattr(self, name)
            if type(value) is not int or value < 0:
                raise DesignInputError("integer_invalid", name)
        keys = [item.key for item in self.items]
        if len(set(keys)) != len(keys):
            raise DesignInputError("key_duplicate", "items")
        order = self.authority_order
        if order is not None and (len(set(order)) != len(order) or AuthorityRole.UNKNOWN in order):
            raise DesignInputError("authority_order_invalid", "authority_order")


@dataclass(frozen=True, slots=True)
class FindingsReport:
    as_of: int
    outcome: FindingsOutcome
    status: CalculationStatus
    analytical_class: AnalyticalClass
    findings: tuple[Finding, ...]
    notes: tuple[str, ...]
    assumptions: tuple[str, ...]
    resolutions: tuple[VersionResolution, ...]
    inputs: tuple[InputRef, ...]

    @property
    def no_conflict_claimed(self) -> bool:
        """True only when every rule ran over complete coverage and found nothing."""
        return self.outcome is FindingsOutcome.NO_FINDINGS_IN_SCOPE

    @property
    def deterministic(self) -> bool:
        return self.status is CalculationStatus.EXACT

    def of(self, code: FindingCode) -> tuple[Finding, ...]:
        return tuple(item for item in self.findings if item.code is code)

    def canonical(self) -> dict[str, object]:
        return {
            "schema": "sci-design-findings-v1",
            "as_of": format_instant(self.as_of),
            "outcome": self.outcome.value,
            "status": self.status.value,
            "analytical_class": self.analytical_class.value,
            "findings": [item.canonical() for item in self.findings],
            "notes": list(self.notes),
            "assumptions": list(self.assumptions),
            "resolutions": [item.canonical() for item in self.resolutions],
            "inputs": [item.canonical() for item in self.inputs],
        }

    @property
    def digest(self) -> str:
        return hashlib.sha256(
            FINDINGS_DIGEST_PREFIX + canonical_json_bytes(self.canonical())
        ).hexdigest()


def _family_text(family: tuple[str, str]) -> str:
    return f"{family[0]}:{family[1]}"


_GAP_FOR: Final[dict[PrecedenceCode, GapCode]] = {
    PrecedenceCode.SCOPE_INCOMPARABLE: GapCode.VERSIONS_INCOMPARABLE,
    PrecedenceCode.VERSIONS_INCOMPARABLE: GapCode.VERSIONS_INCOMPARABLE,
    PrecedenceCode.NO_CURRENT_VERSION: GapCode.NO_CURRENT_VERSION,
}


class _Collector:
    def __init__(self) -> None:
        self.findings: set[Finding] = set()
        self.notes: set[str] = set()

    def add(self, code: FindingCode, subject: str, keys: tuple[str, ...], detail: str) -> None:
        self.findings.add(Finding(code, subject, tuple(sorted(keys)), _bounded(detail, code.value)))

    def gap(self, gap: GapCode, subject: str, keys: tuple[str, ...], detail: str = "") -> None:
        text = gap.value if not detail else f"{gap.value}:{detail}"
        self.add(FindingCode.COVERAGE_GAP, subject, keys, text)


def _item_gaps(item: DesignItem, collect: _Collector) -> None:
    if not item.pdi_enrolled:
        collect.gap(GapCode.PDI_NOT_ENROLLED, item.subject, (item.key,))
    if not item.current_verified:
        collect.gap(GapCode.CURRENTNESS_UNVERIFIED, item.subject, (item.key,))
    if item.native_number is None:
        collect.gap(GapCode.IDENTITY_MISSING, item.subject, (item.key,))


def _decided(resolution: VersionResolution) -> bool:
    """Approved (documents) or decided (tracked records); `unknown` never is."""
    item = resolution.controlling
    if item is None:
        return False
    if item.kind in DOCUMENT_KINDS:
        return resolution.basis is VersionBasis.APPROVED
    return item.status in DECIDED_STATUSES


def _latest_record(records: list[DesignItem]) -> DesignItem:
    bound = [item for item in records if item.revision is not None]
    return max(bound or records, key=lambda item: (item.revision or 0, item.key))


def _response_checks(latest: DesignItem, as_of: int, collect: _Collector) -> None:
    subject, keys = latest.subject, (latest.key,)
    if latest.status is ItemStatus.UNKNOWN:
        collect.gap(GapCode.STATUS_UNKNOWN, subject, keys)
        return
    if latest.hold_point and latest.status not in DECIDED_STATUSES:
        collect.add(FindingCode.HOLD_POINT_OPEN, subject, keys, latest.status.value)
    if latest.kind not in RESPONSE_KINDS:
        return
    if latest.status in _AWAITING:
        due = latest.date_of(DateKind.DUE)
        if due is None:
            collect.gap(GapCode.DUE_MISSING, subject, keys)
        elif due < as_of and latest.date_of(DateKind.RESPONDED) is None:
            collect.add(FindingCode.MISSING_RESPONSE, subject, keys, f"due:{format_instant(due)}")
    elif latest.status is ItemStatus.CLOSED and latest.date_of(DateKind.RESPONDED) is None:
        collect.gap(GapCode.RESPONSE_DATE_MISSING, subject, keys)
    elif latest.status is ItemStatus.APPROVED and latest.date_of(DateKind.APPROVED) is None:
        collect.gap(GapCode.APPROVAL_DATE_MISSING, subject, keys)


def _requirement_statements(
    resolution: VersionResolution,
) -> DesignItem | None:
    item = resolution.controlling
    if item is None or item.requirement is None:
        return None
    if item.kind in DOCUMENT_KINDS:
        return item
    return item if item.status in DECIDED_STATUSES else None


def _contradictions(
    resolutions: list[VersionResolution],
    order: tuple[AuthorityRole, ...] | None,
    collect: _Collector,
) -> None:
    groups: dict[tuple[str, str], list[DesignItem]] = {}
    for resolution in resolutions:
        item = _requirement_statements(resolution)
        if item is not None and item.requirement is not None:
            groups.setdefault((item.subject, item.requirement.attribute), []).append(item)
    for (subject, attribute), statements in sorted(groups.items()):
        if len(statements) < 2:
            continue
        resolved = controlling_requirement(tuple(statements), order)
        if resolved.code is not None:
            collect.add(
                FindingCode.UNRESOLVED_CONTRADICTION,
                subject,
                tuple(item.key for item in statements),
                f"{attribute}:{resolved.code.value}:{resolved.detail}",
            )


def _reliance(
    relation: Relation,
    relied: DesignItem,
    resolution: VersionResolution,
    collect: _Collector,
) -> None:
    current = resolution.controlling
    if current is None or relied.revision is None or current.revision is None:
        return
    if current.revision <= relied.revision or relation.relied_at is None:
        return
    keys = (relation.from_key, relied.key, current.key)
    issued = current.date_of(DateKind.ISSUED)
    if issued is None:
        collect.gap(GapCode.ISSUED_DATE_MISSING, current.subject, (current.key,))
        return
    code = (
        FindingCode.REVISION_AFTER_RELIANCE
        if issued > relation.relied_at
        else FindingCode.RELIANCE_ON_SUPERSEDED
    )
    collect.add(
        code,
        current.subject,
        keys,
        f"rev{relied.revision}->rev{current.revision}:issued:{format_instant(issued)}"
        f":relied:{format_instant(relation.relied_at)}",
    )


def detect_findings(request: FindingsRequest) -> FindingsReport:
    """Every SCI-R029 finding over the given records, as of `request.as_of`."""
    collect = _Collector()
    items = sorted(request.items, key=lambda item: item.key)
    relations = sorted(set(request.relations), key=Relation.sort_key)
    eligible: list[DesignItem] = []
    for item in items:
        _item_gaps(item, collect)
        if item.source.as_of > request.as_of:
            collect.gap(GapCode.SOURCE_AFTER_AS_OF, item.subject, (item.key,))
        elif item.native_number is not None:
            eligible.append(item)
    by_key = {item.key: item for item in eligible}
    families: dict[tuple[str, str], list[DesignItem]] = {}
    for item in eligible:
        families.setdefault(item.family, []).append(item)
    resolutions: dict[tuple[str, str], VersionResolution] = {}
    assumptions: set[str] = set()
    for family, records in sorted(families.items()):
        resolution = current_version(tuple(records))
        resolutions[family] = resolution
        subject = min(item.subject for item in records)
        for key in resolution.staged:
            collect.gap(GapCode.STAGED_NOT_CURRENT, by_key[key].subject, (key,))
        if resolution.code is PrecedenceCode.REVISION_CONFLICT:
            collect.add(
                FindingCode.UNRESOLVED_CONTRADICTION,
                subject,
                tuple(item.key for item in records),
                f"{resolution.code.value}:{resolution.detail}",
            )
            continue
        if resolution.code is not None:
            collect.gap(
                _GAP_FOR[resolution.code],
                subject,
                tuple(item.key for item in records),
                resolution.detail,
            )
            continue
        if resolution.basis is VersionBasis.WORKING_ONLY:
            assumptions.add(f"working_only:{_family_text(family)}")
        for key in resolution.pending:
            if by_key[key].status is ItemStatus.UNKNOWN:
                collect.gap(GapCode.STATUS_UNKNOWN, by_key[key].subject, (key,))
        bound = [entry for entry in records if entry.key not in resolution.staged]
        _response_checks(_latest_record(bound), request.as_of, collect)
    ordered = [resolutions[family] for family in sorted(resolutions)]
    _contradictions(ordered, request.authority_order, collect)
    debt: dict[str, set[str]] = {}
    for item in eligible:
        if item.kind not in DOCUMENT_KINDS and item.status is ItemStatus.REOPENED:
            debt.setdefault(item.subject, set()).add(f"reopened:{item.key}")
    for relation in relations:
        if not relation.confirmed:
            collect.notes.add(f"candidate_unconfirmed:{relation.text()}")
            continue
        if relation.kind is RelationKind.AFFECTS:
            continue
        target = by_key.get(relation.to_key)
        if target is None:
            collect.gap(GapCode.RELATION_TARGET_UNKNOWN, relation.to_key, (relation.from_key,))
            continue
        resolution = resolutions[target.family]
        if relation.kind is RelationKind.RELIES_ON:
            _reliance(relation, target, resolution, collect)
        elif relation.kind is RelationKind.REQUIRES:
            if not _decided(resolution):
                reason = (
                    resolution.code.value
                    if resolution.code is not None
                    else "undecided"
                    if resolution.basis is not VersionBasis.WORKING_ONLY
                    else "working_only"
                )
                collect.add(
                    FindingCode.DESIGN_RELEASE_GAP,
                    target.subject,
                    (relation.from_key, target.key),
                    f"{_family_text(target.family)}:{reason}",
                )
        else:
            debt.setdefault(target.subject, set()).add(f"reask:{relation.from_key}")
    for subject, events in sorted(debt.items()):
        if len(events) > request.decision_debt_threshold:
            collect.add(
                FindingCode.DECISION_DEBT,
                subject,
                tuple(event.split(":", 1)[1] for event in events),
                f"count={len(events)}>threshold={request.decision_debt_threshold}",
            )
    findings = tuple(sorted(collect.findings, key=Finding.sort_key))
    gaps = any(item.code is FindingCode.COVERAGE_GAP for item in findings)
    issues = any(item.code is not FindingCode.COVERAGE_GAP for item in findings)
    outcome = (
        FindingsOutcome.FINDINGS
        if issues
        else FindingsOutcome.COVERAGE_GAP
        if gaps
        else FindingsOutcome.NO_FINDINGS_IN_SCOPE
    )
    exact = not gaps and not assumptions
    inputs = {item.source.ref for item in items}
    inputs |= {relation.evidence.ref for relation in relations if relation.evidence is not None}
    return FindingsReport(
        as_of=request.as_of,
        outcome=outcome,
        status=CalculationStatus.EXACT if exact else CalculationStatus.CONDITIONAL,
        analytical_class=(
            AnalyticalClass.DERIVATION if exact else AnalyticalClass.DETERMINISTIC_CONDITIONAL
        ),
        findings=findings,
        notes=tuple(sorted(collect.notes)),
        assumptions=tuple(sorted(assumptions)),
        resolutions=tuple(ordered),
        inputs=tuple(sorted(inputs, key=InputRef.sort_key)),
    )
