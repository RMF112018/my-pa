"""Freeze metadata-only LMO evaluation selections and independently verified labels.

The caller supplies source-owner grants and a trusted verification of blinded
review receipts. This module does not read evidence, grant access, verify
external receipts itself, run models, or declare empirical qualification.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import date
from enum import StrEnum
from typing import Final

from my_pa.domain.common.classification import Classification
from my_pa.domain.modeling.local_model_policy import SourceKind
from tests.evaluation.local_model_harness import Case, ReviewerChallenge

_FORMAT: Final = "lmo-r02-corpus-v1"
_ID: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_LOCATOR: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/#-]{0,255}")
_SHA: Final = re.compile(r"[0-9a-f]{64}")


class Split(StrEnum):
    TUNE = "tune"
    HELD_OUT = "held_out"


class ExclusionReason(StrEnum):
    NO_CURRENT_GRANT = "no_current_grant"
    FAMILY_CROSSES_CUTOFF = "family_crosses_cutoff"


class ReviewStage(StrEnum):
    INDEPENDENT = "independent"
    ADJUDICATION = "adjudication"


@dataclass(frozen=True, slots=True)
class CorpusRules:
    task: str
    rubric_sha256: str
    labels: tuple[str, ...]
    held_out_start: date
    processor_id: str
    processing_scope_sha256: str


@dataclass(frozen=True, slots=True)
class SourceEvidence:
    kind: SourceKind
    classification: Classification
    source_ref: str
    version: str
    content_sha256: str
    locator: str


@dataclass(frozen=True, slots=True)
class VerifiedProcessingGrant:
    """Exact active grant resolved from an independent trusted source-owner record."""

    source: SourceEvidence
    processor_id: str
    processing_scope_sha256: str
    authorization_receipt_sha256: str


@dataclass(frozen=True, slots=True)
class CandidateCase:
    case_id: str
    evidence: SourceEvidence
    family_refs: tuple[str, ...]
    source_date: date
    high_risk_or_negative: bool = False
    material: bool = False
    adversarial: bool = False
    challenge: ReviewerChallenge = ReviewerChallenge.NONE
    readable: bool = True
    visual_format: str | None = None
    expected_cold: bool | None = None


@dataclass(frozen=True, slots=True)
class SelectedCase:
    candidate: CandidateCase
    source_group: str
    split: Split
    authorization_receipt_sha256: str


@dataclass(frozen=True, slots=True)
class CorpusExclusion:
    case_id: str
    reason: ExclusionReason


@dataclass(frozen=True, slots=True)
class Selection:
    rules: CorpusRules
    candidate_inventory_sha256: str
    cases: tuple[SelectedCase, ...]
    exclusions: tuple[CorpusExclusion, ...]

    @property
    def digest(self) -> str:
        return _digest({"kind": "selection", "format": _FORMAT, "selection": asdict(self)})


@dataclass(frozen=True, slots=True)
class LabelReceipt:
    """Review metadata. An independently trusted verifier must accept its exact binding."""

    selection_sha256: str
    rubric_sha256: str
    case_id: str
    reviewer_id: str
    stage: ReviewStage
    label: str
    review_artifact_sha256: str


@dataclass(frozen=True, slots=True)
class AdjudicatedCase:
    selection: SelectedCase
    label: str
    reviews: tuple[LabelReceipt, ...]


@dataclass(frozen=True, slots=True)
class FrozenCorpus:
    selection: Selection
    adjudicated: tuple[AdjudicatedCase, ...]

    @property
    def digest(self) -> str:
        return _digest({"kind": "frozen_corpus", "format": _FORMAT, "corpus": asdict(self)})

    @property
    def synthetic_held_out_cases(self) -> tuple[Case, ...]:
        """Project synthetic cases separately so they cannot enlarge a real denominator."""
        return self._held_out_cases(synthetic=True)

    @property
    def source_backed_held_out_cases(self) -> tuple[Case, ...]:
        """Project eligible real-source cases, retaining declared real/seeded challenge status."""
        return self._held_out_cases(synthetic=False)

    def _held_out_cases(self, *, synthetic: bool) -> tuple[Case, ...]:
        return tuple(
            Case(
                case_id=item.selection.candidate.case_id,
                source_group=item.selection.source_group,
                expected=item.label,
                high_risk_or_negative=item.selection.candidate.high_risk_or_negative,
                material=item.selection.candidate.material,
                adversarial=item.selection.candidate.adversarial,
                challenge=item.selection.candidate.challenge,
                readable=item.selection.candidate.readable,
                visual_format=item.selection.candidate.visual_format,
                expected_cold=item.selection.candidate.expected_cold,
            )
            for item in self.adjudicated
            if item.selection.split is Split.HELD_OUT
            and (item.selection.candidate.evidence.classification is Classification.SYNTHETIC_TEST)
            == synthetic
        )

    @property
    def tune_groups(self) -> tuple[str, ...]:
        return tuple(
            sorted({item.source_group for item in self.selection.cases if item.split is Split.TUNE})
        )


def _digest(payload: object) -> str:
    # Dates are the only non-JSON scalar permitted by the verified input contract.
    encoded = json.dumps(payload, default=_date_value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def _date_value(value: object) -> str:
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError("Unsupported corpus metadata value")


def _matches(value: object, pattern: re.Pattern[str]) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _require_ids(*values: str) -> None:
    if not all(_matches(value, _ID) for value in values):
        raise ValueError("Invalid corpus identifier")


def _require_hashes(*values: str) -> None:
    if not all(_matches(value, _SHA) for value in values):
        raise ValueError("Invalid corpus SHA-256")


def _validate_source(source: SourceEvidence) -> None:
    if not all(
        (isinstance(source.kind, SourceKind), isinstance(source.classification, Classification))
    ):
        raise ValueError("Invalid source kind or classification")
    _require_ids(source.source_ref, source.version)
    _require_hashes(source.content_sha256)
    if not _matches(source.locator, _LOCATOR):
        raise ValueError("Invalid evidence locator")


def _validate_candidate(candidate: CandidateCase) -> None:
    _validate_source(candidate.evidence)
    _require_ids(candidate.case_id, *candidate.family_refs)
    if not candidate.family_refs or len(candidate.family_refs) != len(set(candidate.family_refs)):
        raise ValueError("Case must declare distinct related family identifiers")
    if type(candidate.source_date) is not date:
        raise ValueError("Source date must be an exact calendar date")
    if not isinstance(candidate.challenge, ReviewerChallenge):
        raise ValueError("Invalid challenge origin")
    if (
        candidate.evidence.classification is Classification.SYNTHETIC_TEST
        and candidate.challenge is ReviewerChallenge.REAL
    ):
        raise ValueError("Synthetic source cannot be a real incumbent challenge")
    flags = (
        candidate.high_risk_or_negative,
        candidate.material,
        candidate.adversarial,
        candidate.readable,
    )
    if not all(type(value) is bool for value in flags) or (
        candidate.expected_cold is not None and type(candidate.expected_cold) is not bool
    ):
        raise ValueError("Invalid case metadata flags")
    if candidate.visual_format is not None:
        _require_ids(candidate.visual_format)


def _verified_grants(
    rules: CorpusRules, grants: tuple[VerifiedProcessingGrant, ...]
) -> dict[SourceEvidence, str]:
    authorized: dict[SourceEvidence, str] = {}
    for grant in grants:
        _validate_source(grant.source)
        _require_ids(grant.processor_id)
        _require_hashes(grant.processing_scope_sha256, grant.authorization_receipt_sha256)
        if (
            grant.processor_id != rules.processor_id
            or grant.processing_scope_sha256 != rules.processing_scope_sha256
        ):
            raise ValueError("Source grant is for a different processor or scope")
        if grant.source in authorized:
            raise ValueError("Duplicate exact-source processing grant")
        authorized[grant.source] = grant.authorization_receipt_sha256
    return authorized


def _grouped(candidates: tuple[CandidateCase, ...]) -> tuple[tuple[CandidateCase, ...], ...]:
    # Use the transitive closure: joined thread/document families and repeated
    # source references or content cannot become distinct statistical cohorts.
    parents = {candidate.case_id: candidate.case_id for candidate in candidates}
    anchors: dict[tuple[str, ...], str] = {}

    def root(case_id: str) -> str:
        while parents[case_id] != case_id:
            parents[case_id] = parents[parents[case_id]]
            case_id = parents[case_id]
        return case_id

    for candidate in candidates:
        evidence = candidate.evidence
        relations = (
            ("source", evidence.kind.value, evidence.source_ref),
            ("content", evidence.content_sha256),
            *(("family", family) for family in candidate.family_refs),
        )
        for relation in relations:
            other = anchors.setdefault(relation, candidate.case_id)
            parents[root(candidate.case_id)] = root(other)

    groups: dict[str, list[CandidateCase]] = defaultdict(list)
    for candidate in candidates:
        groups[root(candidate.case_id)].append(candidate)
    return tuple(tuple(group) for group in groups.values())


def select_corpus(
    rules: CorpusRules,
    candidates: tuple[CandidateCase, ...],
    *,
    verified_grants: tuple[VerifiedProcessingGrant, ...],
) -> Selection:
    """Bind exact eligibilities and split by whole family and a frozen date cutoff.

    The grants are already verified current source-owner policy input. This
    function neither authenticates nor expands them. A family spanning the
    cutoff stays out of both splits, including when an ungranted member joins
    otherwise separate records. The selection discloses only case IDs and reason
    codes for excluded rows, plus a digest of the submitted metadata inventory.
    """
    _require_ids(rules.task, rules.processor_id, *rules.labels)
    _require_hashes(rules.rubric_sha256, rules.processing_scope_sha256)
    if not rules.labels or len(set(rules.labels)) != len(rules.labels):
        raise ValueError("Rubric must declare distinct label codes")
    if type(rules.held_out_start) is not date:
        raise ValueError("Invalid held-out cutoff")

    for candidate in candidates:
        _validate_candidate(candidate)
    if len({candidate.case_id for candidate in candidates}) != len(candidates):
        raise ValueError("Duplicate corpus case identifier")
    ordered = tuple(
        sorted(
            (
                replace(candidate, family_refs=tuple(sorted(candidate.family_refs)))
                for candidate in candidates
            ),
            key=lambda candidate: candidate.case_id,
        )
    )
    canonical_rules = replace(rules, labels=tuple(sorted(rules.labels)))
    grants = _verified_grants(canonical_rules, verified_grants)
    selected: list[SelectedCase] = []
    exclusions: list[CorpusExclusion] = []
    for group in _grouped(ordered):
        partitions = {
            Split.TUNE if candidate.source_date < rules.held_out_start else Split.HELD_OUT
            for candidate in group
        }
        group_id = _digest({"family": [candidate.case_id for candidate in group]})
        for candidate in group:
            grant = grants.get(candidate.evidence)
            if grant is None:
                exclusions.append(
                    CorpusExclusion(candidate.case_id, ExclusionReason.NO_CURRENT_GRANT)
                )
            elif len(partitions) != 1:
                exclusions.append(
                    CorpusExclusion(candidate.case_id, ExclusionReason.FAMILY_CROSSES_CUTOFF)
                )
            else:
                selected.append(SelectedCase(candidate, group_id, next(iter(partitions)), grant))
    return Selection(
        canonical_rules,
        _digest({"candidate_inventory": [asdict(candidate) for candidate in ordered]}),
        tuple(sorted(selected, key=lambda item: item.candidate.case_id)),
        tuple(sorted(exclusions, key=lambda item: item.case_id)),
    )


def _resolve_reviews(reviews: tuple[LabelReceipt, ...]) -> str:
    independent = tuple(review for review in reviews if review.stage is ReviewStage.INDEPENDENT)
    adjudications = tuple(review for review in reviews if review.stage is ReviewStage.ADJUDICATION)
    if not independent or len({review.reviewer_id for review in reviews}) != len(reviews):
        raise ValueError("Case requires independent review and no actor reuse")
    labels = {review.label for review in independent}
    if len(labels) == 1:
        if adjudications:
            raise ValueError("An undisputed label cannot be overwritten by adjudication")
        return independent[0].label
    if len(adjudications) != 1:
        raise ValueError("Disagreement requires a distinct authorized adjudicator")
    return adjudications[0].label


def freeze_corpus(
    selection: Selection,
    receipts: tuple[LabelReceipt, ...],
    *,
    expected_selection_sha256: str,
    verify_review: Callable[[SelectedCase, LabelReceipt], bool],
) -> FrozenCorpus:
    """Freeze reviewed labels for an already accepted selection identity.

    The verifier must check the actual receipt, actor authority, source rights,
    and independence/blinding. There is no default verifier or self-attestation
    field. A verified freeze alone is not an empirical qualification decision.
    """
    _require_hashes(expected_selection_sha256)
    if selection.digest != expected_selection_sha256:
        raise ValueError("Selection no longer matches the accepted digest")
    if not any(case.split is Split.HELD_OUT for case in selection.cases):
        raise ValueError("Selected corpus has no eligible held-out cases")

    cases = {item.candidate.case_id: item for item in selection.cases}
    reviews: dict[str, list[LabelReceipt]] = defaultdict(list)
    seen_artifacts: set[tuple[str, str]] = set()
    for receipt in receipts:
        _require_ids(receipt.case_id, receipt.reviewer_id, receipt.label)
        _require_hashes(receipt.review_artifact_sha256)
        if (
            receipt.selection_sha256 != expected_selection_sha256
            or receipt.rubric_sha256 != selection.rules.rubric_sha256
            or receipt.case_id not in cases
            or receipt.label not in selection.rules.labels
            or not isinstance(receipt.stage, ReviewStage)
        ):
            raise ValueError("Review does not bind the accepted selection, case and rubric")
        artifact = (receipt.case_id, receipt.review_artifact_sha256)
        if artifact in seen_artifacts:
            raise ValueError("Duplicate case review receipt")
        if verify_review(cases[receipt.case_id], receipt) is not True:
            raise ValueError("Review authority or independence is unverified")
        seen_artifacts.add(artifact)
        reviews[receipt.case_id].append(receipt)

    adjudicated: list[AdjudicatedCase] = []
    for case_id, case in cases.items():
        ordered = tuple(sorted(reviews[case_id], key=lambda item: (item.stage, item.reviewer_id)))
        adjudicated.append(AdjudicatedCase(case, _resolve_reviews(ordered), ordered))
    return FrozenCorpus(selection, tuple(adjudicated))
