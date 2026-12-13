"""Closed tokens, bounds and the fail-closed value checks of the SCI situation ledger.

Every enumerated value is a closed `StrEnum`. A raw string never stands in for a
member: value types check `type(value) is Enum` (`require_member`), and text from
outside is turned into a member only by `parse_token`, which refuses an unknown
value rather than guessing (fail closed).

Tokens ADR-025 names verbatim: `RevisionAction` (decision 4 `action`),
`DispositionKind` (decision 4 `kind`) and the review dispositions of decision 3.
Tokens this slice had to choose because ADR-025 does not spell them
(`QuestionFamily`, `FenceFamily`, the non-review dispositions, `Outcome`,
`Censoring`) are provisional and reported as open questions by SCI-WP03.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Final

__all__ = [
    "LIVE_ACTIONS",
    "MAX_FENCE_TOKENS",
    "MAX_IDEMPOTENCY_KEY_CHARACTERS",
    "MAX_LABEL_EVIDENCE",
    "MAX_REASON_CHARACTERS",
    "MAX_ROOTS",
    "MAX_SCOPE_REFS",
    "MAX_TOKEN_CHARACTERS",
    "TERMINAL_ACTIONS",
    "Censoring",
    "ConflictReason",
    "Disposition",
    "DispositionKind",
    "FenceFamily",
    "FenceStatus",
    "InvalidSciValueError",
    "Outcome",
    "QuestionFamily",
    "RefusalReason",
    "RevisionAction",
    "StaleReason",
    "bounded_text",
    "opaque_token",
    "parse_token",
    "positive_int",
    "require_member",
]

MAX_IDEMPOTENCY_KEY_CHARACTERS: Final = 128
MAX_TOKEN_CHARACTERS: Final = 200
MAX_REASON_CHARACTERS: Final = 2000
MAX_SCOPE_REFS: Final = 16
MAX_ROOTS: Final = 64
MAX_FENCE_TOKENS: Final = 512
MAX_LABEL_EVIDENCE: Final = 32

#: An opaque ASCII token: no whitespace, no control characters.
_TOKEN_PATTERN: Final = re.compile(r"[!-~]+")


class InvalidSciValueError(ValueError):
    """A malformed SCI ledger value: refused, never normalized or guessed."""


class QuestionFamily(StrEnum):
    """The continuing question an SCI situation tracks (ADR-025 Context). Provisional tokens."""

    DECISION_OPPORTUNITY = "decision_opportunity"
    OUTCOME_RISK = "outcome_risk"
    CONFLICT = "conflict"


class RevisionAction(StrEnum):
    """`sci_situation_revisions.action` (ADR-025 decision 4)."""

    DETECTED = "detected"
    REVISED = "revised"
    INVALIDATED = "invalidated"
    WITHDRAWN = "withdrawn"
    RESTRICTED = "restricted"
    MERGED_INTO = "merged_into"
    SPLIT_FROM = "split_from"


#: A head with one of these actions carries a current advisory reading.
LIVE_ACTIONS: Final = frozenset(
    {RevisionAction.DETECTED, RevisionAction.REVISED, RevisionAction.SPLIT_FROM}
)
#: A head with one of these actions closes the root to every later revision.
TERMINAL_ACTIONS: Final = frozenset({RevisionAction.MERGED_INTO, RevisionAction.RESTRICTED})


class DispositionKind(StrEnum):
    """`sci_situation_dispositions.kind` (ADR-025 decision 4)."""

    REVIEW = "review"
    DECISION_STATEMENT = "decision_statement"
    ACTION_STATEMENT = "action_statement"
    OUTCOME_LABEL = "outcome_label"
    ADOPT_ISSUE = "adopt_issue"
    MERGE = "merge"
    SPLIT = "split"


class Disposition(StrEnum):
    """`sci_situation_dispositions.disposition`.

    The five review values are ADR-025 decision 3's. `recorded`, `adopted`,
    `labelled` and `approved` are this slice's provisional tokens for the other
    kinds.
    """

    ACCEPT_AS_ADVISORY = "accept_as_advisory"
    REJECT = "reject"
    DEFER = "defer"
    CONTEST = "contest"
    NEEDS_EVIDENCE = "needs_evidence"
    RECORDED = "recorded"
    ADOPTED = "adopted"
    LABELLED = "labelled"
    APPROVED = "approved"


class FenceFamily(StrEnum):
    """The input-head families of an input fence (ADR-025 decision 6). Provisional tokens."""

    REPORT_DERIVATION = "report_derivation"
    BINDING_REVISION = "binding_revision"
    SCHEDULE_PUBLICATION = "schedule_publication"
    PDI_VERSION = "pdi_version"
    MAIL_MESSAGE_VERSION = "mail_message_version"
    RECORD_EVENT = "record_event"
    LINEAGE_LINK_REVISION = "lineage_link_revision"
    ISSUE_VERSION = "issue_version"
    SCI_DEPENDENCY = "sci_dependency"
    POLICY_REVISION = "policy_revision"
    CALENDAR = "calendar"
    CALCULATION_VERSION = "calculation_version"
    MODEL_VERSION = "model_version"
    ADAPTER_VERSION = "adapter_version"


class FenceStatus(StrEnum):
    """The answer of a fence compare (ADR-025 decision 6, before serve)."""

    CURRENT = "current"
    STALE = "stale"
    #: An input is denied to the caller: withhold, revealing no ID or count (F010).
    WITHHELD = "withheld"


class StaleReason(StrEnum):
    """Why one fenced input no longer matches its current head."""

    VERSION_CHANGED = "version_changed"
    INPUT_ABSENT = "input_absent"


class Outcome(StrEnum):
    """An outcome label's observed result (SCI-R022). Provisional tokens."""

    MATERIALIZED = "materialized"
    DID_NOT_MATERIALIZE = "did_not_materialize"
    MITIGATED = "mitigated"
    UNKNOWN = "unknown"


class Censoring(StrEnum):
    """Whether an outcome label is censored (SCI-R022). Provisional tokens."""

    UNCENSORED = "uncensored"
    RIGHT_CENSORED = "right_censored"


class ConflictReason(StrEnum):
    """A write lost a race or carried a stale read: re-read and retry (ADR-025 decision 5)."""

    IDEMPOTENCY_KEY_REUSED = "idempotency_key_reused"
    STALE_PREDECESSOR = "stale_predecessor"
    STALE_EXPECTED_REVISION = "stale_expected_revision"
    REVISION_SUPERSEDED = "revision_superseded"
    INPUT_FENCE_STALE = "input_fence_stale"
    SEQUENCE_TAKEN = "sequence_taken"


class RefusalReason(StrEnum):
    """A write that no re-read can make legal."""

    ACTION_NOT_ALLOWED = "action_not_allowed"
    ROOT_CLOSED = "root_closed"
    AUTHORIZATION_REQUIRED = "authorization_required"
    REVISION_NOT_DISPOSABLE = "revision_not_disposable"
    INPUT_WITHHELD = "input_withheld"
    SEQUENCE_GAP = "sequence_gap"
    CASE_MISMATCH = "case_mismatch"


def parse_token[E: StrEnum](enum: type[E], value: object) -> E:
    """The member of `enum` whose value is exactly `value`; refuse anything else."""
    if type(value) is not str:
        raise InvalidSciValueError(f"{enum.__name__} token must be a string")
    try:
        return enum(value)
    except ValueError as exc:
        raise InvalidSciValueError(f"unknown {enum.__name__} token") from exc


def require_member[E: StrEnum](enum: type[E], value: object, field: str) -> None:
    """Refuse `value` unless it is a member of `enum` (a raw string is refused)."""
    if type(value) is not enum:
        raise InvalidSciValueError(f"{field} must be a {enum.__name__} member")


def opaque_token(value: object, field: str, *, limit: int = MAX_TOKEN_CHARACTERS) -> str:
    """An ASCII token without whitespace, 1..`limit` characters."""
    if type(value) is not str or not 0 < len(value) <= limit:
        raise InvalidSciValueError(f"{field} must be a string of 1-{limit} characters")
    if not _TOKEN_PATTERN.fullmatch(value):
        raise InvalidSciValueError(f"{field} must be printable ASCII without whitespace")
    return value


def bounded_text(value: object, field: str, *, limit: int = MAX_REASON_CHARACTERS) -> str:
    """Free text, 1..`limit` code points, not only whitespace; never normalized."""
    if type(value) is not str or not 0 < len(value) <= limit or not value.strip():
        raise InvalidSciValueError(f"{field} must be non-blank text of at most {limit} characters")
    return value


def positive_int(value: object, field: str) -> int:
    """An `int` (never a `bool`) of at least 1."""
    if type(value) is not int or value < 1:
        raise InvalidSciValueError(f"{field} must be an integer of at least 1")
    return value
