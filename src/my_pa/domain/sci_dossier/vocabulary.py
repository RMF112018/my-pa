"""Closed tokens, bounds and the refusal type of the SCI frontier dossier.

Every enumerated value is a closed `StrEnum`. A raw string never stands in for a
member (`require_member`), and text from outside becomes a member only through
`parse_token`, which refuses an unknown value (fail closed). Both helpers are
reused from the SCI-WP03 situation vocabulary.

Tokens ADR-025 does not spell are this slice's choice and provisional
(SCI-WP09 slice 1 open questions): `EpistemicLabel` (the four classes the
WP09 brief names), `SectionKind`, `Disclosure`, `ClientClass`, `QuestionKind`,
`PlaceholderReason` and `DossierRefusal`.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Final

from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.sci_situations.vocabulary import InvalidSciValueError

__all__ = [
    "CLIENT_ANALYSIS_STAMP",
    "DISCLOSURE_STRICTNESS",
    "MAX_ALTERNATIVES",
    "MAX_ANALYSIS_ALTERNATIVES",
    "MAX_ANALYSIS_POINTS",
    "MAX_ANALYSIS_TEXT_CHARACTERS",
    "MAX_CLAIM_TEXT_CHARACTERS",
    "MAX_EVIDENCE",
    "MAX_FIGURES_PER_POINT",
    "MAX_GAPS",
    "MAX_HANDLES_PER_LINE",
    "MAX_LINES_PER_SECTION",
    "MAX_RECEIPTS",
    "MAX_VALUES_PER_RECEIPT",
    "NATIVE_SOURCE_KINDS",
    "ClientClass",
    "Disclosure",
    "DossierRefusal",
    "DossierRefusalError",
    "EpistemicLabel",
    "PlaceholderReason",
    "QuestionKind",
    "SectionKind",
    "stricter",
]

MAX_EVIDENCE: Final = 256
MAX_LINES_PER_SECTION: Final = 64
MAX_HANDLES_PER_LINE: Final = 16
MAX_CLAIM_TEXT_CHARACTERS: Final = 2000
MAX_ALTERNATIVES: Final = 16
MAX_RECEIPTS: Final = 32
MAX_VALUES_PER_RECEIPT: Final = 32
MAX_GAPS: Final = 32
MAX_ANALYSIS_ALTERNATIVES: Final = 8
MAX_ANALYSIS_POINTS: Final = 32
MAX_ANALYSIS_TEXT_CHARACTERS: Final = 4000
MAX_FIGURES_PER_POINT: Final = 16

#: The only status an accepted client analysis ever carries: advisory, never
#: promoted. Promotion is a human disposition (SCI-WP03), not reachable here.
CLIENT_ANALYSIS_STAMP: Final = "client_analysis"


class DossierRefusal(StrEnum):
    """Why a dossier value or a client analysis is refused (closed codes)."""

    #: A claim line with no evidence handle.
    UNGROUNDED_CLAIM = "ungrounded_claim"
    #: A claim names a handle the dossier's evidence list does not hold.
    UNKNOWN_HANDLE = "unknown_handle"
    #: A handle's citation is not the server-built WP-CITE citation.
    CITATION_NOT_SERVER_BUILT = "citation_not_server_built"
    #: A handle of a kind WP-CITE never cites (`INTERNAL_ONLY`).
    KIND_NOT_CITABLE = "kind_not_citable"
    #: `fact` on a line not wholly grounded in native source records.
    FACT_NOT_NATIVE = "fact_not_native"
    #: `fact` on a line that rests on a calculation receipt.
    FACT_WITH_CALCULATION = "fact_with_calculation"
    #: `calculation` without a reportable receipt.
    CALCULATION_WITHOUT_RECEIPT = "calculation_without_receipt"
    #: A claim names a receipt the dossier's calculation section does not hold.
    UNKNOWN_RECEIPT = "unknown_receipt"
    #: A refused receipt was given numbers.
    REFUSED_RECEIPT_WITH_VALUES = "refused_receipt_with_values"
    #: A `fact` cites a source family the dossier records as historically unavailable.
    GAP_FILLED = "gap_filled"
    #: A point-in-time answer that is available is not a gap.
    NOT_A_GAP = "not_a_gap"
    #: Text holds a bare record id (WP-CITE detector).
    BARE_RECORD_ID = "bare_record_id"
    #: A repeated handle, receipt, value, alternative or gap.
    DUPLICATE = "duplicate"
    #: A bound was exceeded.
    BOUND_EXCEEDED = "bound_exceeded"
    #: Malformed shape, unknown key or wrong type.
    MALFORMED = "malformed"
    #: Analysis: the client class may not submit analysis.
    CLIENT_NOT_ADMITTED = "client_not_admitted"
    #: Analysis: the situation ref or view digest does not match the dossier view.
    SITUATION_MISMATCH = "situation_mismatch"
    #: Analysis: an alternative id the client view does not show.
    UNKNOWN_ALTERNATIVE = "unknown_alternative"
    #: Analysis: text claims authority (confirmed / approved / authoritative).
    AUTHORITY_CLAIM = "authority_claim"
    #: Analysis: a number not found exactly in the cited dossier receipt.
    FOREIGN_NUMBER = "foreign_number"


class DossierRefusalError(InvalidSciValueError):
    """A refused dossier value: never normalized, guessed or partially kept."""

    def __init__(self, code: DossierRefusal, detail: str) -> None:
        super().__init__(f"{code.value}: {detail}")
        self.code = code


class EpistemicLabel(StrEnum):
    """What kind of statement a claim line is."""

    #: A statement read from native source records only.
    FACT = "fact"
    #: The result of an SCI calculation receipt (SCI-R024).
    CALCULATION = "calculation"
    #: An unreviewed inference (ADR-025 decision 2): never rendered as a fact.
    CANDIDATE = "candidate"
    #: A stated judgment over the evidence.
    JUDGMENT = "judgment"


class SectionKind(StrEnum):
    """The dossier sections (ADR-025 decision 4 revision `content` plus evidence)."""

    CONSEQUENCE = "consequence"
    WINDOW = "window"
    ALTERNATIVES = "alternatives"
    CALCULATIONS = "calculations"
    COVERAGE = "coverage"
    EVIDENCE = "evidence"


class Disclosure(StrEnum):
    """Where a section or item may be shown."""

    #: May be shown to any admitted client, remote (cloud) ones included.
    CLOUD_ELIGIBLE = "cloud_eligible"
    #: Shown only on the local surfaces (web/BFF, local models); never to a cloud client.
    LOCAL_ONLY = "local_only"
    #: Never shown to any client; always a typed placeholder.
    WITHHELD = "withheld"


#: Strictness order: an item's effective disclosure is the strictest of its own,
#: its section's and everything it cites.
DISCLOSURE_STRICTNESS: Final = {
    Disclosure.CLOUD_ELIGIBLE: 0,
    Disclosure.LOCAL_ONLY: 1,
    Disclosure.WITHHELD: 2,
}


def stricter(*levels: Disclosure) -> Disclosure:
    """The strictest of `levels` (at least one)."""
    return max(levels, key=DISCLOSURE_STRICTNESS.__getitem__)


class ClientClass(StrEnum):
    """Who receives a dossier view."""

    #: The operator's local surfaces (web/BFF, local models).
    LOCAL = "local"
    #: The four remote MCP clients. Grant parity: one identical policy.
    CHATLLM = "chatllm"
    CHATGPT = "chatgpt"
    GROK = "grok"
    CLAUDE = "claude"


class PlaceholderReason(StrEnum):
    """Why a typed placeholder stands where an item would be."""

    #: The item is classified `withheld`.
    WITHHELD = "withheld"
    #: The item is `local_only` and the client is remote.
    LOCAL_ONLY = "local_only"
    #: The caller's authorization does not include the section.
    NOT_AUTHORIZED = "not_authorized"


class QuestionKind(StrEnum):
    """The closed vocabulary of analysis a frontier client may request."""

    EXPLAIN_CONSEQUENCE = "explain_consequence"
    COMPARE_ALTERNATIVES = "compare_alternatives"
    CHALLENGE_ASSUMPTIONS = "challenge_assumptions"
    IDENTIFY_GAPS = "identify_gaps"
    SUMMARIZE_WINDOW = "summarize_window"


#: Record kinds whose citation is a native source record, so a claim resting only
#: on them may be labelled `fact`. Derived, model-produced, reviewed-intent and
#: authored kinds (knowledge assertions, intelligence artifacts, authored reports,
#: signals, prep versions, timeline items, relationship memories, Issues,
#: notebook transcriptions, standup lists) are excluded. Provisional (open question).
NATIVE_SOURCE_KINDS: Final = frozenset(
    {
        IdKind.COMMUNICATION_MESSAGE,
        IdKind.MEETING,
        IdKind.MEETING_TRANSCRIPT,
        IdKind.TASK,
        IdKind.COMMITMENT,
        IdKind.INGEST_SNAPSHOT,
        IdKind.PROJECT,
        IdKind.PROJECT_CONSTRAINT,
        IdKind.SCHEDULE_ACTIVITY,
        IdKind.SCHEDULE_PUBLICATION,
        IdKind.CAPTURE,
        IdKind.MANAGED_DOCUMENT,
        IdKind.ENTITY,
    }
)
