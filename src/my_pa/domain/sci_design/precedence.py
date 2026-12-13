"""SCI-R029: version and authority precedence for design records.

Two pure resolutions, each either a controlling answer or a named abstention:

* `current_version` resolves one document family (one kind and native
  number). For a drawing, spec or submittal the latest *approved* revision
  controls; a newer working (or `unknown`-status) revision is reported as
  pending and never displaces it. Every lower revision, and any record whose
  own status is `superseded`, is reported as superseded. Without an approved
  revision the latest working revision controls on a `working_only` basis
  (conditional). For a tracked record (RFI, coordination, meeting decision,
  constraint) the latest revision record is the current state. Staged
  passages are excluded (never current). Records of different kinds or native
  numbers, an identity-missing record, a missing revision or two revision
  schemes are incomparable: rejected, never ordered. Two records of one
  revision that disagree (status, requirement, hold point or dates) abstain
  naming both.
* `controlling_requirement` resolves the statements of one requirement
  (`attribute` of one `subject`). Agreeing statements corroborate. Disagreeing
  statements are ranked only by the caller's contractual authority order
  (highest first); without an order, or with an authority it does not rank,
  it abstains. The top-ranked statements must agree, or it abstains with
  `equal_authority_conflict` naming every claim. It never takes the latest,
  the last or the largest value.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from my_pa.domain.sci_design.facts import (
    DOCUMENT_KINDS,
    AuthorityRole,
    Binding,
    DesignItem,
    ItemStatus,
)

__all__ = [
    "PENDING_STATUSES",
    "PrecedenceCode",
    "RequirementResolution",
    "VersionBasis",
    "VersionResolution",
    "controlling_requirement",
    "current_version",
]

#: A newer revision in one of these statuses is pending (not yet controlling).
PENDING_STATUSES: Final = frozenset(
    {ItemStatus.WORKING, ItemStatus.OPEN, ItemStatus.UNKNOWN, ItemStatus.REOPENED}
)
_DETAIL_LIMIT: Final = 256


class PrecedenceCode(StrEnum):
    SCOPE_INCOMPARABLE = "scope_incomparable"
    VERSIONS_INCOMPARABLE = "versions_incomparable"
    REVISION_CONFLICT = "revision_conflict"
    NO_CURRENT_VERSION = "no_current_version"
    PRECEDENCE_ORDER_MISSING = "precedence_order_missing"
    EQUAL_AUTHORITY_CONFLICT = "equal_authority_conflict"


class VersionBasis(StrEnum):
    APPROVED = "approved"
    WORKING_ONLY = "working_only"
    LATEST_RECORD = "latest_record"


def _bounded(text: str, fallback: str) -> str:
    return text if len(text) <= _DETAIL_LIMIT else fallback


@dataclass(frozen=True, slots=True)
class VersionResolution:
    """One family's current version, or an abstention (`code` set, `controlling` None)."""

    family: tuple[str, str]
    controlling: DesignItem | None
    basis: VersionBasis | None
    superseded: tuple[str, ...]
    pending: tuple[str, ...]
    staged: tuple[str, ...]
    code: PrecedenceCode | None
    detail: str

    @property
    def approved(self) -> bool:
        return self.basis is VersionBasis.APPROVED

    def canonical(self) -> dict[str, object]:
        return {
            "family": list(self.family),
            "controlling": None if self.controlling is None else self.controlling.key,
            "basis": None if self.basis is None else self.basis.value,
            "superseded": list(self.superseded),
            "pending": list(self.pending),
            "staged": list(self.staged),
            "code": None if self.code is None else self.code.value,
            "detail": self.detail,
        }


def _fingerprint(item: DesignItem) -> tuple[object, ...]:
    """What two records of one revision must agree on to corroborate each other."""
    requirement = item.requirement
    return (
        item.status.value,
        "" if requirement is None else requirement.attribute,
        "" if requirement is None else requirement.value,
        item.hold_point,
        tuple((fact.kind.value, fact.at) for fact in item.dates),
    )


def current_version(items: tuple[DesignItem, ...]) -> VersionResolution:
    """The controlling record of one document family, or a named abstention."""
    ordered = tuple(sorted(set(items), key=lambda item: item.key))
    family = ordered[0].family if ordered else ("", "")

    def abstain(
        code: PrecedenceCode, detail: str, staged: tuple[str, ...] = ()
    ) -> VersionResolution:
        return VersionResolution(family, None, None, (), (), staged, code, detail)

    if not ordered:
        return abstain(PrecedenceCode.NO_CURRENT_VERSION, "empty")
    if any(item.native_number is None for item in ordered):
        return abstain(PrecedenceCode.SCOPE_INCOMPARABLE, "identity_missing")
    if len({item.family for item in ordered}) > 1:
        names = ",".join(
            sorted({f"{kind}:{number}" for kind, number in (i.family for i in ordered)})
        )
        return abstain(PrecedenceCode.SCOPE_INCOMPARABLE, _bounded(names, "families"))
    staged = tuple(item.key for item in ordered if item.binding is Binding.STAGED)
    bound = [item for item in ordered if item.binding is Binding.SOURCE_BOUND]
    if not bound:
        return abstain(PrecedenceCode.NO_CURRENT_VERSION, "staged_only", staged)
    if any(item.revision is None for item in bound):
        missing = ",".join(item.key for item in bound if item.revision is None)
        return abstain(
            PrecedenceCode.VERSIONS_INCOMPARABLE,
            _bounded(f"revision_missing:{missing}", "revision_missing"),
            staged,
        )
    schemes = sorted({item.revision_scheme for item in bound})
    if len(schemes) > 1:
        return abstain(
            PrecedenceCode.VERSIONS_INCOMPARABLE,
            _bounded(f"schemes:{','.join(schemes)}", "schemes"),
            staged,
        )
    by_revision: dict[int, list[DesignItem]] = {}
    for item in bound:
        if item.revision is not None:
            by_revision.setdefault(item.revision, []).append(item)
    for revision, records in sorted(by_revision.items()):
        if len({_fingerprint(item) for item in records}) > 1:
            keys = ",".join(item.key for item in records)
            return abstain(
                PrecedenceCode.REVISION_CONFLICT,
                _bounded(f"rev{revision}:{keys}", f"rev{revision}"),
                staged,
            )

    def revision_of(item: DesignItem) -> int:
        return -1 if item.revision is None else item.revision

    explicit = {item.key for item in bound if item.status is ItemStatus.SUPERSEDED}
    if ordered[0].kind in DOCUMENT_KINDS:
        approved = [item for item in bound if item.status is ItemStatus.APPROVED]
        working = [item for item in bound if item.status is ItemStatus.WORKING]
        if approved:
            basis = VersionBasis.APPROVED
            controlling = max(approved, key=lambda item: (revision_of(item), item.key))
        elif working:
            basis = VersionBasis.WORKING_ONLY
            controlling = max(working, key=lambda item: (revision_of(item), item.key))
        else:
            return abstain(PrecedenceCode.NO_CURRENT_VERSION, "no_approved_or_working", staged)
    else:
        basis = VersionBasis.LATEST_RECORD
        controlling = max(bound, key=lambda item: (revision_of(item), item.key))
    top = revision_of(controlling)
    superseded = sorted(
        {item.key for item in bound if revision_of(item) < top} | (explicit - {controlling.key})
    )
    pending = sorted(
        item.key for item in bound if revision_of(item) > top and item.status in PENDING_STATUSES
    )
    return VersionResolution(
        family, controlling, basis, tuple(superseded), tuple(pending), staged, None, ""
    )


@dataclass(frozen=True, slots=True)
class RequirementResolution:
    """One requirement's controlling value, or an abstention naming the conflict."""

    subject: str
    attribute: str
    value: str | None
    controlling: tuple[str, ...]
    overridden: tuple[str, ...]
    code: PrecedenceCode | None
    detail: str

    def canonical(self) -> dict[str, object]:
        return {
            "subject": self.subject,
            "attribute": self.attribute,
            "value": self.value,
            "controlling": list(self.controlling),
            "overridden": list(self.overridden),
            "code": None if self.code is None else self.code.value,
            "detail": self.detail,
        }


def _claims(statements: list[DesignItem]) -> str:
    by_value: dict[str, list[str]] = {}
    for item in statements:
        if item.requirement is not None:
            by_value.setdefault(item.requirement.value, []).append(item.key)
    return ";".join(f"{','.join(sorted(keys))}={value}" for value, keys in sorted(by_value.items()))


def controlling_requirement(
    statements: tuple[DesignItem, ...], order: tuple[AuthorityRole, ...] | None
) -> RequirementResolution:
    """The controlling value of one requirement under the caller's authority order."""
    ordered = sorted(set(statements), key=lambda item: item.key)
    subjects = {item.subject for item in ordered}
    attributes = {item.requirement.attribute for item in ordered if item.requirement is not None}
    subject = min(subjects, default="")
    attribute = min(attributes, default="")

    def abstain(code: PrecedenceCode, detail: str) -> RequirementResolution:
        return RequirementResolution(subject, attribute, None, (), (), code, detail)

    if not ordered or any(item.requirement is None for item in ordered):
        return abstain(PrecedenceCode.SCOPE_INCOMPARABLE, "requirement_missing")
    if len(subjects) > 1 or len(attributes) > 1:
        detail = f"{','.join(sorted(subjects))}/{','.join(sorted(attributes))}"
        return abstain(PrecedenceCode.SCOPE_INCOMPARABLE, _bounded(detail, "scope"))
    values = {item.requirement.value for item in ordered if item.requirement is not None}
    keys = tuple(item.key for item in ordered)
    if len(values) == 1:
        return RequirementResolution(subject, attribute, min(values), keys, (), None, "")
    claims = _claims(ordered)
    if order is None or any(item.authority not in order for item in ordered):
        return abstain(PrecedenceCode.PRECEDENCE_ORDER_MISSING, _bounded(claims, "claims"))
    best = min(order.index(item.authority) for item in ordered)
    top = [item for item in ordered if order.index(item.authority) == best]
    top_values = {item.requirement.value for item in top if item.requirement is not None}
    if len(top_values) > 1:
        return abstain(
            PrecedenceCode.EQUAL_AUTHORITY_CONFLICT, _bounded(_claims(top), "top_claims")
        )
    return RequirementResolution(
        subject,
        attribute,
        min(top_values),
        tuple(item.key for item in top),
        tuple(item.key for item in ordered if item not in top),
        None,
        "",
    )
