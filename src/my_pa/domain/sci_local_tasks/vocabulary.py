"""Closed tokens, bounds and the fail-closed refusal of SCI local task contracts.

Every enumerated value is a closed `StrEnum`; text from outside becomes a member
only through `parse_token`, which refuses an unknown value (fail closed).

The task kinds, field classifications, relation, role and label tokens are this
slice's provisional choices (SCI-WP08 slice 1): SCI-PLAT names the requirement
(SCI-R044 to R046), not the tokens. No SCI role is qualified on any LMO route
(amendment SCI-SR-F007), so nothing here selects a model or a route.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Final

__all__ = [
    "AUTHORITY_CLAIM_KEYS",
    "BASIS_POINTS_MAX",
    "LEAK_WINDOW_CHARACTERS",
    "MAX_CANDIDATE_CHARACTERS",
    "MAX_HANDLE_CHARACTERS",
    "Decision",
    "DuplicatePolicy",
    "EpistemicClass",
    "FieldClassification",
    "RefusalReason",
    "RejectionReason",
    "SciTaskKind",
    "TaskRefusedError",
    "is_handle",
    "is_name",
    "parse_token",
]

#: Confidence is an integer number of basis points, 0..10000 inclusive.
BASIS_POINTS_MAX: Final = 10_000
#: An opaque evidence handle: printable ASCII without whitespace, at most this long.
MAX_HANDLE_CHARACTERS: Final = 200
#: A model-produced candidate text larger than this is refused unparsed.
MAX_CANDIDATE_CHARACTERS: Final = 65_536
#: A `cloud_eligible` output text sharing this many consecutive code points with a
#: `local_only` input text is a leak (a verbatim-copy tripwire, not a proof of no leak).
LEAK_WINDOW_CHARACTERS: Final = 32

_HANDLE_PATTERN: Final = re.compile(r"[!-~]+")
_NAME_PATTERN: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")

#: Keys a candidate may never carry, at any depth: a model never asserts status or
#: authority. Promotion is an authorized human disposition elsewhere (SCI-WP03).
AUTHORITY_CLAIM_KEYS: Final = frozenset(
    {
        "accepted",
        "approval",
        "approved",
        "authoritative",
        "authority",
        "authority_class",
        "confirmed",
        "decided",
        "decision_channel",
        "disposition",
        "epistemic_class",
        "fact",
        "promoted",
        "review_state",
        "reviewed",
        "status",
        "user_confirmed",
        "verified",
    }
)


class SciTaskKind(StrEnum):
    """The local semantic task kinds SCI may ask for. Provisional tokens."""

    RELATION_PROPOSAL = "relation_proposal"
    ENTITY_DISAMBIGUATION = "entity_disambiguation"
    EVIDENCE_SPAN_EXTRACTION = "evidence_span_extraction"
    SITUATION_SUMMARY_CANDIDATE = "situation_summary_candidate"
    CLASSIFICATION_CANDIDATE = "classification_candidate"


class FieldClassification(StrEnum):
    """The data classification of one text field of a contract.

    `local_only` may hold raw source text and never flows into a
    `cloud_eligible` field. `cloud_eligible` holds bounded neutral text only; it
    grants no disclosure by itself (`my_pa.domain.common.classification`).
    """

    LOCAL_ONLY = "local_only"
    CLOUD_ELIGIBLE = "cloud_eligible"


class DuplicatePolicy(StrEnum):
    """What a contract does with two identical items or handles in a candidate."""

    COLLAPSE = "collapse"
    REJECT = "reject"


class EpistemicClass(StrEnum):
    """The only class a validated local-model output can carry. There is no `fact`."""

    CANDIDATE = "candidate"


class Decision(StrEnum):
    """A candidate validation's outcome."""

    ACCEPTED = "accepted"
    REJECTED = "rejected"


class RefusalReason(StrEnum):
    """Why a contract, registry lookup or task envelope was refused (fail closed)."""

    UNKNOWN_TASK_KIND = "unknown_task_kind"
    CONTRACT_VERSION_MISMATCH = "contract_version_mismatch"
    OVERSIZED_INPUT = "oversized_input"
    CLASSIFICATION_VIOLATION = "classification_violation"
    MALFORMED_INPUT = "malformed_input"
    MALFORMED_CONTRACT = "malformed_contract"


class RejectionReason(StrEnum):
    """Why a model-produced candidate document was rejected."""

    MALFORMED_JSON = "malformed_json"
    OVERSIZED_CANDIDATE = "oversized_candidate"
    NOT_AN_OBJECT = "not_an_object"
    DUPLICATE_KEY = "duplicate_key"
    UNKNOWN_KEY = "unknown_key"
    MISSING_KEY = "missing_key"
    WRONG_TYPE = "wrong_type"
    FLOAT_VALUE = "float_value"
    AUTHORITY_CLAIM = "authority_claim"
    CONTRACT_MISMATCH = "contract_mismatch"
    ENUM_VIOLATION = "enum_violation"
    INVENTED_EVIDENCE = "invented_evidence"
    SPAN_OUT_OF_BOUNDS = "span_out_of_bounds"
    COUNT_EXCEEDED = "count_exceeded"
    COUNT_BELOW_MINIMUM = "count_below_minimum"
    BASIS_POINTS_OUT_OF_RANGE = "basis_points_out_of_range"
    TEXT_OUT_OF_BOUNDS = "text_out_of_bounds"
    DUPLICATE_ITEM = "duplicate_item"
    CLASSIFICATION_VIOLATION = "classification_violation"


class TaskRefusedError(ValueError):
    """A contract, lookup or envelope refused with one closed reason. Never names input text."""

    def __init__(self, reason: RefusalReason, detail: str) -> None:
        super().__init__(f"{reason.value}: {detail}")
        self.reason = reason


def parse_token[E: StrEnum](enum: type[E], value: object, reason: RefusalReason) -> E:
    """The member of `enum` whose value is exactly `value`; refuse anything else."""
    if type(value) is not str:
        raise TaskRefusedError(reason, f"{enum.__name__} token must be a string")
    try:
        return enum(value)
    except ValueError as exc:
        raise TaskRefusedError(reason, f"unknown {enum.__name__} token") from exc


def is_handle(value: object) -> bool:
    """Whether `value` is an opaque evidence handle (ASCII, no whitespace, bounded)."""
    return (
        type(value) is str
        and 0 < len(value) <= MAX_HANDLE_CHARACTERS
        and _HANDLE_PATTERN.fullmatch(value) is not None
    )


def is_name(value: object) -> bool:
    """Whether `value` is a contract field or template name (lower snake case)."""
    return type(value) is str and _NAME_PATTERN.fullmatch(value) is not None
