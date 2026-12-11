"""Paired exact-source admission for constraint relevance evaluation.

The selector and scorer are the R02 implementations. This adapter receives
metadata and verifies caller-supplied owner and blind-review receipts. It does
not read the source text or make a qualification or disclosure decision.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import date
from enum import StrEnum

from my_pa.domain.common.classification import Classification
from my_pa.domain.modeling.local_model_policy import SourceKind
from tests.evaluation.local_model_corpus import (
    CandidateCase,
    CorpusRules,
    FrozenCorpus,
    LabelReceipt,
    SelectedCase,
    Selection,
    SourceEvidence,
    VerifiedProcessingGrant,
    _digest,
    _grouped,
    _require_hashes,
    _require_ids,
    _validate_source,
    freeze_corpus,
    select_corpus,
)


class PairBlocker(StrEnum):
    INCOMPLETE_OR_INVALID = "incomplete_or_invalid"
    NO_CURRENT_CONSTRAINT_GRANT = "no_current_constraint_grant"
    NO_CURRENT_CORRESPONDENCE_GRANT = "no_current_correspondence_grant"
    NON_DISTINCT_GRANTS = "non_distinct_grants"
    FAMILY_CROSSES_CUTOFF = "family_crosses_cutoff"


@dataclass(frozen=True, slots=True)
class PairEndpoint:
    evidence: SourceEvidence
    family_ref: str
    source_date: date


@dataclass(frozen=True, slots=True)
class ConstraintPair:
    constraint: PairEndpoint | None
    correspondence: PairEndpoint | None
    high_risk_or_negative: bool = False
    adversarial: bool = False


@dataclass(frozen=True, slots=True)
class SelectedPair:
    case: SelectedCase
    constraint: PairEndpoint
    correspondence: PairEndpoint
    constraint_grant: VerifiedProcessingGrant
    correspondence_grant: VerifiedProcessingGrant


@dataclass(frozen=True, slots=True)
class PairedSelection:
    """Accept this digest for blind review. Both role receipts travel with every pair."""

    selection: Selection
    pairs: tuple[SelectedPair, ...]
    submitted_inventory_sha256: str
    blocked_pairs: int
    blocker_counts: tuple[tuple[PairBlocker, int], ...]

    @property
    def digest(self) -> str:
        return self.selection.digest


@dataclass(frozen=True, slots=True)
class FrozenConstraintCorpus:
    pairs: PairedSelection
    corpus: FrozenCorpus


VerifyGrant = Callable[[CorpusRules, SourceKind, VerifiedProcessingGrant], bool]
VerifyPairReview = Callable[[SelectedPair, LabelReceipt], bool]


def _endpoint_valid(endpoint: PairEndpoint, role: SourceKind) -> bool:
    if (
        type(endpoint) is not PairEndpoint
        or type(endpoint.evidence) is not SourceEvidence
        or endpoint.evidence.kind is not role
        or type(endpoint.source_date) is not date
    ):
        return False
    try:
        _validate_source(endpoint.evidence)
        _require_ids(endpoint.family_ref)
    except ValueError:
        return False
    return True


def pair_id(constraint: PairEndpoint, correspondence: PairEndpoint) -> str:
    """Identify the ordered exact evidence pair without reading either source."""
    if not (
        _endpoint_valid(constraint, SourceKind.CONSTRAINT)
        and _endpoint_valid(correspondence, SourceKind.COMMUNICATION)
    ):
        raise ValueError("Both exact source roles are required")
    return _digest(
        {
            "contract": "lmo-r03-constraint-pair-v1",
            "constraint": asdict(constraint.evidence),
            "correspondence": asdict(correspondence.evidence),
        }
    )


def _anchor(endpoint: PairEndpoint) -> str:
    return _digest(
        {"lineage_kind": endpoint.evidence.kind.value, "family_ref": endpoint.family_ref}
    )


def _verified(
    rules: CorpusRules,
    role: SourceKind,
    grant: VerifiedProcessingGrant,
    verify_grant: VerifyGrant,
) -> bool:
    if type(grant) is not VerifiedProcessingGrant or type(grant.source) is not SourceEvidence:
        return False
    try:
        _validate_source(grant.source)
        _require_hashes(grant.authorization_receipt_sha256)
    except ValueError:
        return False
    return (
        grant.source.kind is role
        and grant.processor_id == rules.processor_id
        and grant.processing_scope_sha256 == rules.processing_scope_sha256
        and verify_grant(rules, role, grant) is True
    )


def _selection_inventory(
    submitted: str,
    pairs: tuple[SelectedPair, ...],
    blocked_pairs: int,
    blockers: tuple[tuple[PairBlocker, int], ...],
) -> str:
    return _digest(
        {
            "contract": "lmo-r03-constraint-selection-v1",
            "submitted": submitted,
            "pairs": [asdict(pair) for pair in pairs],
            "blocked_pairs": blocked_pairs,
            "blockers": blockers,
        }
    )


def select_constraint_corpus(
    rules: CorpusRules,
    candidates: tuple[ConstraintPair, ...],
    *,
    owner_grants: tuple[VerifiedProcessingGrant, ...],
    verify_grant: VerifyGrant,
) -> PairedSelection:
    """Require current processing rights for each exact source under this task.

    Both real endpoints contribute topology and dates before eligibility
    filtering. A denied pair can therefore link otherwise separate families.
    Unknown endpoint identity is counted without inventing a case identifier.
    One pair can have multiple blockers, each counted once.
    """
    authorized: dict[SourceEvidence, VerifiedProcessingGrant] = {}
    for grant in owner_grants:
        if type(grant) is not VerifiedProcessingGrant or type(grant.source) is not SourceEvidence:
            continue
        role = grant.source.kind
        if role in (SourceKind.CONSTRAINT, SourceKind.COMMUNICATION) and _verified(
            rules, role, grant, verify_grant
        ):
            if grant.source in authorized:
                raise ValueError("Multiple current grants for an exact source")
            authorized[grant.source] = grant

    eligible_shapes: dict[str, tuple[ConstraintPair, PairEndpoint, PairEndpoint]] = {}
    endpoints: list[CandidateCase] = []
    blockers: Counter[PairBlocker] = Counter()
    for candidate in candidates:
        constraint, correspondence = candidate.constraint, candidate.correspondence
        if (
            constraint is None
            or correspondence is None
            or not _endpoint_valid(constraint, SourceKind.CONSTRAINT)
            or not _endpoint_valid(correspondence, SourceKind.COMMUNICATION)
            or (constraint.evidence.classification is Classification.SYNTHETIC_TEST)
            != (correspondence.evidence.classification is Classification.SYNTHETIC_TEST)
            or any(
                type(flag) is not bool
                for flag in (candidate.high_risk_or_negative, candidate.adversarial)
            )
        ):
            blockers[PairBlocker.INCOMPLETE_OR_INVALID] += 1
            continue
        case_id = pair_id(constraint, correspondence)
        if case_id in eligible_shapes:
            raise ValueError("Duplicate exact constraint/correspondence pair")
        eligible_shapes[case_id] = (candidate, constraint, correspondence)
        family = (_anchor(constraint), _anchor(correspondence))
        endpoints.extend(
            (
                CandidateCase(
                    case_id + ":constraint", constraint.evidence, family, constraint.source_date
                ),
                CandidateCase(
                    case_id + ":correspondence",
                    correspondence.evidence,
                    family,
                    correspondence.source_date,
                ),
            )
        )

    topology = select_corpus(rules, tuple(endpoints), verified_grants=tuple(authorized.values()))
    included = {item.candidate.case_id: item for item in topology.cases}
    crossed = {
        endpoint.case_id
        for family in _grouped(tuple(endpoints))
        if len({item.source_date < rules.held_out_start for item in family}) > 1
        for endpoint in family
    }
    pairs: list[SelectedPair] = []
    for case_id, (candidate, constraint, correspondence) in sorted(eligible_shapes.items()):
        constraint_grant = authorized.get(constraint.evidence)
        correspondence_grant = authorized.get(correspondence.evidence)
        if constraint_grant is None:
            blockers[PairBlocker.NO_CURRENT_CONSTRAINT_GRANT] += 1
        if correspondence_grant is None:
            blockers[PairBlocker.NO_CURRENT_CORRESPONDENCE_GRANT] += 1
        constraint_row = case_id + ":constraint"
        correspondence_row = case_id + ":correspondence"
        if constraint_row in crossed or correspondence_row in crossed:
            blockers[PairBlocker.FAMILY_CROSSES_CUTOFF] += 1
        if constraint_grant is None or correspondence_grant is None:
            continue
        if (
            constraint_grant.authorization_receipt_sha256
            == correspondence_grant.authorization_receipt_sha256
        ):
            blockers[PairBlocker.NON_DISTINCT_GRANTS] += 1
            continue
        if constraint_row not in included or correspondence_row not in included:
            continue
        selected = included[correspondence_row]
        case = replace(
            selected,
            candidate=replace(
                selected.candidate,
                case_id=case_id,
                high_risk_or_negative=candidate.high_risk_or_negative,
                adversarial=candidate.adversarial,
            ),
        )
        pairs.append(
            SelectedPair(case, constraint, correspondence, constraint_grant, correspondence_grant)
        )

    blocked_pairs = len(candidates) - len(pairs)
    counts = tuple(sorted(blockers.items()))
    result = tuple(pairs)
    submitted = _digest(
        {
            "topology": topology.digest,
            "submitted_pairs": len(candidates),
            "valid_pair_attributes": [
                (key, candidate.high_risk_or_negative, candidate.adversarial)
                for key, (candidate, _, _) in sorted(eligible_shapes.items())
            ],
        }
    )
    selection = Selection(
        topology.rules,
        _selection_inventory(submitted, result, blocked_pairs, counts),
        tuple(pair.case for pair in result),
        (),
    )
    return PairedSelection(selection, result, submitted, blocked_pairs, counts)


def freeze_constraint_corpus(
    selection: PairedSelection,
    receipts: tuple[LabelReceipt, ...],
    *,
    expected_selection_sha256: str,
    verify_grant: VerifyGrant,
    verify_review: VerifyPairReview,
) -> FrozenConstraintCorpus:
    """Recheck both source-owner grants and independently verified blind receipts."""
    base = selection.selection
    if base.candidate_inventory_sha256 != _selection_inventory(
        selection.submitted_inventory_sha256,
        selection.pairs,
        selection.blocked_pairs,
        selection.blocker_counts,
    ) or base.cases != tuple(pair.case for pair in selection.pairs):
        raise ValueError("Paired source inventory no longer matches the accepted selection")
    for pair in selection.pairs:
        if not (
            _verified(base.rules, SourceKind.CONSTRAINT, pair.constraint_grant, verify_grant)
            and _verified(
                base.rules, SourceKind.COMMUNICATION, pair.correspondence_grant, verify_grant
            )
        ):
            raise ValueError("Both current source-owner grants are required for freeze")

    by_case = {pair.case.candidate.case_id: pair for pair in selection.pairs}
    corpus = freeze_corpus(
        base,
        receipts,
        expected_selection_sha256=expected_selection_sha256,
        verify_review=lambda case, receipt: verify_review(by_case[case.candidate.case_id], receipt),
    )
    return FrozenConstraintCorpus(selection, corpus)
