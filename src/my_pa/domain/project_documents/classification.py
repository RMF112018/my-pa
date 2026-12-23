"""Native classification of staged project documents, the pure half (WP-PDI-11).

PDI-PLAT-22 (with PLAT-06, PLAT-08). The input is WP-PDI-10's privately staged
passages of one exact scoped document version: (Principal, project, SHA-256 of
the stable bytes, extractor id and profile version). The output is a set of
version-bound *classified values*, stored apart from the legacy ENRICHMENT rows
(`project_document_enrichment_rows`), which are never written here.

**What a value is.** Every value names its field (`Field`), the value itself and
an optional qualifier (an identifier's kind, a known party's entity id), its
method (`Method`: `path_metadata`, `lexical_rule` or `local_model`), the rule id
and version or the prompt version and model that produced it, a confidence in
`[0, 1]`, an uncertainty code saying why it is not certain, a label
(`captured` for a literal fact quoted from a passage, `advisory` for a
classification) and its evidence: passage refs with the exact staged locator,
the character span and the quoted text, or the path segment it was read from.
No value without evidence exists.

**Deterministic first** (`classify`). Path and metadata rules read the last
segments of the mirrored path; lexical rules read the staged passages, bounded
by `max_scan_chars`, in ordinal order. They find:

* the document type (a closed vocabulary, `DOC_TYPES`) from title-area phrases
  (the first `HEAD_PASSAGES` passages) and from path tokens;
* the CSI division (a MasterFormat section or division heading in the title
  area, or a section number in the file name), only when evidenced **and** the
  loaded MasterFormat catalog holds the code (WP-NIX-5, `csi_catalog`): a path
  number also needs its segment's corroboration (a dotted section spelling, a
  cue such as `Div`/`Section`/`Submittal #`, or a word of the code's title), so
  dates in folder and file names are never read as sections. A division alone
  is its catalog code (`09 00 00`). Without a catalog no CSI value is produced;
* a party or vendor, only a *known* name: an organization taking part in the
  project in the entity graph (`KnownParty`), matched as a whole phrase;
* identifiers (RFI, submittal, change order, drawing and specification section
  numbers, revisions, dates), document roles (a closed vocabulary) and structured
  observations (pricing, inclusions, exclusions, qualifications, allowances,
  validity), each a captured quote with its locator;
* keywords: the most frequent content words, each with the passage it is in.

Nothing deterministic writes a summary: a summary is only ever the local
model's (`model_summary`), never extracted text.

**Status** (`status_of`). The content basis of the input (`ContentBasis`) and the
values decide one of four states, kept apart: `content_classified` (the staged
content evidences at least one value), `unresolved` (content, but nothing it
evidences; or neither content nor path evidence), `path_fallback` (no staged
content, path metadata only) and `unsupported` (PDI-10 has no parser for the
format: metadata only, never content). There is no "reviewed" state: nothing
here is a review.

Nothing here reads a file, the database or a model. Staged text is untrusted
evidence: it is matched, never interpreted or executed.
"""

from __future__ import annotations

import itertools
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from enum import StrEnum
from typing import Final

from my_pa.domain.project_documents.csi_catalog import CsiCatalog, path_candidates
from my_pa.domain.project_documents.extraction import JobStatus

__all__ = [
    "CLASSIFIER_ID",
    "CLASSIFIER_VERSION",
    "DOC_TYPES",
    "HEAD_PASSAGES",
    "IDENTIFIER_KINDS",
    "MAX_FAILURES",
    "MAX_MODEL_FAILURES",
    "OBSERVATION_FIELDS",
    "ROLES",
    "SETTLED_EXTRACTION",
    "Candidate",
    "ClassificationCoverage",
    "ClassificationKey",
    "ClassificationStatus",
    "ClassifiedValue",
    "ContentBasis",
    "DocumentInput",
    "Evidence",
    "Field",
    "JobRow",
    "JobState",
    "KnownParty",
    "Label",
    "Method",
    "ModelResult",
    "ModelState",
    "NativeRecord",
    "Passage",
    "ShownRecord",
    "StageResult",
    "backoff",
    "basis_of",
    "classify",
    "content_evidenced",
    "identifiers_in",
    "input_marker",
    "model_due",
    "parties_in",
    "roles_in",
    "schedule",
    "signal_passages",
    "status_of",
]

#: The native classifier's id and its deterministic rule-set version. Bump the
#: version to re-classify every document under the new rules (the job key names it).
CLASSIFIER_ID: Final = "pdi-native"
#: WP-NIX-5: v2 reads CSI only against the loaded MasterFormat catalog
#: (`csi_catalog`); a new version re-classifies every document once.
CLASSIFIER_VERSION: Final = "pdi-classify-v2"

#: Counted failures of the deterministic stage before a job is `failed`.
MAX_FAILURES: Final = 4
#: Counted failures of the model stage (a failed call while the runtime answers,
#: or output that does not parse) before the model stage gives up for this prompt
#: version and model (`exhausted` or `bad_output`).
MAX_MODEL_FAILURES: Final = 3
BACKOFF_BASE: Final = timedelta(minutes=15)
BACKOFF_CAP: Final = timedelta(hours=24)

#: The passages whose phrases may decide the document's type and CSI division
#: (the title block and first pages). Phrases deeper in a document are references.
HEAD_PASSAGES: Final = 3
#: The most characters of the head that type and division rules read.
HEAD_CHARS: Final = 6000
#: At most this many evidence refs per value.
MAX_REFS: Final = 3
#: The most identifiers, observations and keywords kept per document.
MAX_IDENTIFIERS: Final = 50
MAX_OBSERVATIONS: Final = 30
MAX_KEYWORDS: Final = 8
#: A quote is cut to this many characters (the CONTENT locator bound).
MAX_QUOTE: Final = 300
#: A value is cut to this many characters.
MAX_VALUE: Final = 500
#: Known party names shorter than this are never matched (too ambiguous).
MIN_PARTY_CHARS: Final = 4
MAX_PARTIES: Final = 2000

#: The extraction job statuses a classification may be built from: everything
#: but a job not yet (or now being) extracted.
SETTLED_EXTRACTION: Final = frozenset(
    {
        JobStatus.STAGED,
        JobStatus.PARTIAL,
        JobStatus.UNSUPPORTED,
        JobStatus.FAILED,
        JobStatus.DEFERRED,
    }
)

#: `(project_id, sha256, extractor_id, extractor_version, classifier_id, classifier_version)`.
type ClassificationKey = tuple[str, str, str, str, str, str]


class Method(StrEnum):
    """How a value was found."""

    PATH_METADATA = "path_metadata"
    LEXICAL_RULE = "lexical_rule"
    LOCAL_MODEL = "local_model"


class Field(StrEnum):
    """What a value is about (PLAT-22; PLAT-08's structured observations)."""

    DOC_TYPE = "doc_type"
    CSI_DIVISION = "csi_division"
    VENDOR = "vendor"
    ROLE = "role"
    IDENTIFIER = "identifier"
    KEYWORD = "keyword"
    SUMMARY = "summary"
    OBSERVATION = "observation"


class Label(StrEnum):
    """PLAT-08's evidence labels, as far as a classifier may use them."""

    #: A literal fact quoted from a passage (an identifier, a priced line).
    CAPTURED = "captured"
    #: A classification: a judgement about the document, never authoritative.
    ADVISORY = "advisory"


class ContentBasis(StrEnum):
    """What the classifier had to read."""

    #: Staged passages (WP-PDI-10 `staged` or `partial`, or an earlier attempt's).
    CONTENT = "content"
    #: No staged text: the extraction was deferred or failed.
    NO_CONTENT = "no_content"
    #: The format has no parser (WP-PDI-10 `unsupported`): metadata only.
    UNSUPPORTED = "unsupported"


class ClassificationStatus(StrEnum):
    """The four states PLAT-22 keeps apart (module docstring)."""

    CONTENT_CLASSIFIED = "content_classified"
    UNRESOLVED = "unresolved"
    PATH_FALLBACK = "path_fallback"
    UNSUPPORTED = "unsupported"


class JobState(StrEnum):
    """Where one classification job is."""

    #: Waiting for its deterministic stage (new, or its input changed).
    ELIGIBLE = "eligible"
    #: Picked for the running pass (holds a lease).
    QUEUED = "queued"
    #: Being classified (holds a lease).
    CLASSIFYING = "classifying"
    #: The deterministic stage is done; the model stage has its own state.
    CLASSIFIED = "classified"
    #: The deterministic stage failed `MAX_FAILURES` times.
    FAILED = "failed"


class ModelState(StrEnum):
    """The model stage of one classified job."""

    #: Content to read, but the model stage is switched off.
    NOT_REQUESTED = "not_requested"
    #: Due at the next pass with model budget left.
    PENDING = "pending"
    #: Waiting for `model_next_attempt_at` (the runtime was down, or a call failed).
    RETRY = "retry"
    #: Answered and parsed under the recorded prompt version and model.
    DONE = "done"
    #: The answers would not parse, `MAX_MODEL_FAILURES` times.
    BAD_OUTPUT = "bad_output"
    #: The calls failed `MAX_MODEL_FAILURES` times while the runtime answered.
    EXHAUSTED = "exhausted"
    #: Nothing to read (no content): the model is never asked.
    NOT_APPLICABLE = "not_applicable"


#: The closed document-type vocabulary (the values are the labels shown).
DOC_TYPES: Final = (
    "Bid Leveling",
    "Change Order",
    "Contract",
    "Drawing",
    "Insurance Certificate",
    "Invoice",
    "Letter",
    "Meeting Minutes",
    "Permit",
    "Proposal",
    "Report",
    "RFI",
    "Schedule",
    "Specification",
    "Submittal",
    "Transmittal",
)
#: Roles a part of a document may play (PLAT-10: a role inside a document, not
#: a distinct file and never an owner approval).
ROLES: Final = (
    "meeting_attendance",
    "price_schedule",
    "product_data",
    "scope_of_work",
    "shop_drawing",
    "signature_block",
    "transmittal_cover",
)
IDENTIFIER_KINDS: Final = (
    "change_order_number",
    "date",
    "drawing_number",
    "revision",
    "rfi_number",
    "spec_section",
    "submittal_number",
)
OBSERVATION_FIELDS: Final = (
    "allowances",
    "exclusions",
    "inclusions",
    "pricing",
    "qualifications",
    "validity",
)


# --- records ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Evidence:
    """Where a value was found: a staged passage span, or a path segment."""

    #: The staged passage's ordinal and exact locator (`None` for path evidence).
    passage: int | None = None
    locator: str | None = None
    #: The span of `quote` in the passage text, when the value is literal.
    start: int | None = None
    end: int | None = None
    quote: str | None = None
    #: The mirrored path and the segment the value was read from (path evidence).
    path: str | None = None
    segment: str | None = None

    def to_json(self) -> dict[str, object]:
        return {
            key: value
            for key, value in (
                ("passage", self.passage),
                ("locator", self.locator),
                ("start", self.start),
                ("end", self.end),
                ("quote", self.quote),
                ("path", self.path),
                ("segment", self.segment),
            )
            if value is not None
        }

    @classmethod
    def from_json(cls, raw: Mapping[str, object]) -> Evidence:
        def integer(name: str) -> int | None:
            value = raw.get(name)
            return value if isinstance(value, int) and not isinstance(value, bool) else None

        def text(name: str) -> str | None:
            value = raw.get(name)
            return value if isinstance(value, str) else None

        return cls(
            passage=integer("passage"),
            locator=text("locator"),
            start=integer("start"),
            end=integer("end"),
            quote=text("quote"),
            path=text("path"),
            segment=text("segment"),
        )

    @property
    def content(self) -> bool:
        return self.passage is not None


@dataclass(frozen=True, slots=True)
class ClassifiedValue:
    """One classified value with its method, provenance, confidence and evidence."""

    field: Field
    value: str
    method: Method
    confidence: float
    label: Label
    uncertainty: str
    evidence: tuple[Evidence, ...]
    qualifier: str | None = None
    rule_id: str | None = None
    rule_version: str | None = None
    prompt_version: str | None = None
    model: str | None = None

    def __post_init__(self) -> None:
        if not self.evidence:
            raise ValueError("a classified value carries its evidence")
        if not 0.0 <= self.confidence <= 1.0:
            raise ValueError("confidence is within [0, 1]")


@dataclass(frozen=True, slots=True)
class Passage:
    """One staged passage as the classifier reads it."""

    ordinal: int
    locator: str
    text: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class KnownParty:
    """An organization taking part in the project, by a name it is known by."""

    entity_id: str
    name: str


@dataclass(frozen=True, slots=True)
class DocumentInput:
    """Everything the deterministic stage reads for one document version."""

    basis: ContentBasis
    #: The mirrored path the path rules read (the job's best current observation).
    path: str | None
    passages: tuple[Passage, ...] = field(default=(), repr=False)
    parties: tuple[KnownParty, ...] = field(default=(), repr=False)
    #: WP-NIX-5: the loaded MasterFormat edition; `None` (not loaded) yields no CSI value.
    catalog: CsiCatalog | None = field(default=None, repr=False, compare=False)


# --- input and status ---------------------------------------------------------------


def basis_of(status: JobStatus, passages: int) -> ContentBasis:
    """The content basis of an extraction job: passages first (an earlier attempt's count)."""
    if status is JobStatus.UNSUPPORTED:
        return ContentBasis.UNSUPPORTED
    if passages > 0:
        return ContentBasis.CONTENT
    return ContentBasis.NO_CONTENT


def input_marker(status: JobStatus, passages: int, staged_attempt: int | None) -> str:
    """What a classification was built from: its basis and the staging attempt.

    A classification whose marker differs from its extraction job's current one
    was built from other passages (re-staged) or none: it is reset, and no read
    serves it meanwhile. The persistence computes the same string in SQL.
    """
    return f"{basis_of(status, passages).value}:{staged_attempt or 0}"


def content_evidenced(value: ClassifiedValue) -> bool:
    """Evidenced by staged content (a lexical rule's or the model's passage ref)."""
    return value.method is not Method.PATH_METADATA and any(ref.content for ref in value.evidence)


def status_of(basis: ContentBasis, values: Iterable[ClassifiedValue]) -> ClassificationStatus:
    """The classification state (module docstring); content never claimed without passages."""
    found = tuple(values)
    if basis is ContentBasis.UNSUPPORTED:
        return ClassificationStatus.UNSUPPORTED
    if basis is ContentBasis.CONTENT:
        if any(content_evidenced(value) for value in found):
            return ClassificationStatus.CONTENT_CLASSIFIED
        return ClassificationStatus.UNRESOLVED
    if any(value.method is Method.PATH_METADATA for value in found):
        return ClassificationStatus.PATH_FALLBACK
    return ClassificationStatus.UNRESOLVED


def backoff(failures: int, now: datetime) -> datetime:
    """When the next attempt after `failures` failures (or outages) may run."""
    exponent = max(0, min(failures - 1, 16))
    wait: timedelta = min(BACKOFF_BASE * int(2**exponent), BACKOFF_CAP)
    return now + wait


def model_due(
    *,
    enabled: bool,
    basis: ContentBasis | None,
    state: ModelState | None,
    next_attempt_at: datetime | None,
    recorded: tuple[str | None, str | None],
    current: tuple[str, str],
    now: datetime,
) -> bool:
    """Whether a classified job's model stage may run now.

    `recorded` and `current` are `(prompt version, model)`: a finished stage under
    another prompt version or model is due again (only the model stage re-runs).
    """
    if not enabled or basis is not ContentBasis.CONTENT or state is None:
        return False
    if state in (ModelState.NOT_REQUESTED, ModelState.PENDING):
        return True
    if state is ModelState.RETRY:
        return next_attempt_at is None or next_attempt_at <= now
    if state in (ModelState.DONE, ModelState.BAD_OUTPUT, ModelState.EXHAUSTED):
        return recorded != current
    return False


# --- rules --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Rule:
    rule_id: str
    value: str
    pattern: re.Pattern[str]
    confidence: float


_V1: Final = "v1"


def _rule(rule_id: str, value: str, pattern: str, confidence: float) -> _Rule:
    return _Rule(rule_id, value, re.compile(pattern, re.IGNORECASE), confidence)


#: Title-area phrases that name the document's type (head passages only).
_TYPE_RULES: Final = (
    _rule("doctype.rfi", "RFI", r"\brequest\s+for\s+information\b", 0.9),
    _rule("doctype.rfi_number", "RFI", r"\bRFI\s*(?:no\.?|number|#)\s*[:#-]?\s*\d", 0.85),
    _rule("doctype.submittal", "Submittal", r"\bsubmittal\s*(?:no\.?|number|#|transmittal)", 0.85),
    _rule("doctype.submittal_word", "Submittal", r"\bsubmittal\b", 0.6),
    _rule("doctype.spec_section", "Specification", r"\bSECTION\s+\d{2}\s?\d{2}\s?\d{2}\b", 0.7),
    _rule("doctype.spec_part", "Specification", r"\bPART\s+1\s*[-.:]?\s*GENERAL\b", 0.85),
    _rule(
        "doctype.drawing_sheet",
        "Drawing",
        r"\b(?:sheet|drawing)\s+(?:no\.?|number|title)\b",
        0.75,
    ),
    _rule("doctype.drawing_scale", "Drawing", r"\bscale\s*:\s*(?:\d|n\.?t\.?s)", 0.6),
    _rule("doctype.proposal", "Proposal", r"\bproposal\b", 0.65),
    _rule("doctype.quotation", "Proposal", r"\bquotation\b", 0.65),
    _rule(
        "doctype.proposal_offer",
        "Proposal",
        r"\bwe\s+are\s+pleased\s+to\s+(?:submit|offer|provide)\b",
        0.75,
    ),
    _rule("doctype.change_order", "Change Order", r"\bchange\s+order\s*(?:no\.?|number|#)", 0.9),
    _rule("doctype.minutes", "Meeting Minutes", r"\b(?:meeting\s+)?minutes\s+of\b", 0.85),
    _rule("doctype.meeting_minutes", "Meeting Minutes", r"\bmeeting\s+minutes\b", 0.85),
    _rule("doctype.invoice", "Invoice", r"\binvoice\s*(?:no\.?|number|#)", 0.85),
    _rule(
        "doctype.pay_application",
        "Invoice",
        r"\bapplication\s+(?:and\s+certificate\s+)?for\s+payment\b",
        0.85,
    ),
    _rule("doctype.transmittal", "Transmittal", r"\btransmittal\b", 0.7),
    _rule(
        "doctype.subcontract",
        "Contract",
        r"\b(?:subcontract|sub-contract)\s+agreement\b",
        0.85,
    ),
    _rule("doctype.agreement", "Contract", r"\bthis\s+agreement\s+is\s+made\b", 0.8),
    _rule("doctype.schedule", "Schedule", r"\b(?:baseline|project|construction)\s+schedule\b", 0.6),
    _rule("doctype.permit", "Permit", r"\b(?:building|construction)\s+permit\b", 0.75),
    _rule(
        "doctype.insurance",
        "Insurance Certificate",
        r"\bcertificate\s+of\s+(?:liability\s+)?insurance\b",
        0.9,
    ),
    _rule(
        "doctype.bid_leveling",
        "Bid Leveling",
        r"\bbid\s+(?:leveling|levelling|tabulation|comparison)\b",
        0.85,
    ),
    _rule(
        "doctype.report",
        "Report",
        r"\b(?:daily|field|inspection|test|progress)\s+report\b",
        0.75,
    ),
    _rule("doctype.letter", "Letter", r"^\s*dear\s+\w", 0.5),
)

#: Path tokens (a folder or the file name) that name a type.
_PATH_TYPES: Final[Mapping[str, str]] = {
    "rfi": "RFI",
    "rfis": "RFI",
    "submittal": "Submittal",
    "submittals": "Submittal",
    "spec": "Specification",
    "specs": "Specification",
    "specification": "Specification",
    "specifications": "Specification",
    "drawing": "Drawing",
    "drawings": "Drawing",
    "dwgs": "Drawing",
    "proposal": "Proposal",
    "proposals": "Proposal",
    "quote": "Proposal",
    "quotes": "Proposal",
    "minutes": "Meeting Minutes",
    "invoice": "Invoice",
    "invoices": "Invoice",
    "transmittal": "Transmittal",
    "transmittals": "Transmittal",
    "contract": "Contract",
    "contracts": "Contract",
    "subcontract": "Contract",
    "subcontracts": "Contract",
    "permit": "Permit",
    "permits": "Permit",
    "coi": "Insurance Certificate",
    "schedule": "Schedule",
    "schedules": "Schedule",
    "leveling": "Bid Leveling",
}
#: Two-word path phrases that name a type.
_PATH_PHRASES: Final[Mapping[tuple[str, str], str]] = {
    ("change", "order"): "Change Order",
    ("change", "orders"): "Change Order",
    ("pay", "app"): "Invoice",
    ("pay", "application"): "Invoice",
    ("meeting", "minutes"): "Meeting Minutes",
    ("bid", "leveling"): "Bid Leveling",
}

_SECTION: Final = re.compile(r"\bSECTION\s+(\d{2})\s?(\d{2})\s?(\d{2})(?:\.(\d{2}))?\b", re.I)
_DIVISION: Final = re.compile(r"\bDIVISION\s+(\d{2})\b", re.I)

_IDENTIFIER_RULES: Final = (
    (
        "identifier.rfi_number",
        "rfi_number",
        re.compile(r"(?i:\bRFI)\s*(?i:no\.?|number|#)?\s*[:#-]?\s*(\d{1,4}(?:\.\d{1,2})?)\b"),
    ),
    (
        "identifier.submittal_number",
        "submittal_number",
        re.compile(
            r"(?i:\bsubmittal)\s*(?i:no\.?|number|#)\s*[:#-]?\s*([0-9][0-9A-Za-z.\-]{0,19})(?<![.\-])"
        ),
    ),
    (
        "identifier.change_order_number",
        "change_order_number",
        re.compile(r"(?i:\bchange\s+order)\s*(?i:no\.?|number|#)\s*[:#-]?\s*(\d{1,4})\b"),
    ),
    (
        "identifier.drawing_number",
        "drawing_number",
        re.compile(
            r"(?i:\b(?:sheet|drawing|dwg\.?))\s*(?i:no\.?|number|#)?\s*[:#-]?\s*"
            r"([A-Z]{1,3}-?\d{1,3}(?:\.\d{1,3})?)\b"
        ),
    ),
    (
        "identifier.spec_section",
        "spec_section",
        re.compile(r"(?i:\bSECTION)\s+(\d{2}\s?\d{2}\s?\d{2}(?:\.\d{2})?)\b"),
    ),
    (
        "identifier.revision",
        "revision",
        re.compile(r"(?i:\brev(?:ision)?)(?:[.:#]\s*|\s+)(?:(?i:no)\.?\s*)?([A-Z0-9]{1,3})\b"),
    ),
)
_ISO_DATE: Final = re.compile(r"\b((?:19|20)\d{2})-(\d{2})-(\d{2})\b")
_US_DATE: Final = re.compile(r"\b(\d{1,2})/(\d{1,2})/((?:19|20)\d{2})\b")
_MAX_DATES: Final = 5

_ROLE_RULES: Final = (
    _rule("role.transmittal_cover", "transmittal_cover", r"\btransmittal\b", 0.6),
    _rule("role.product_data", "product_data", r"\bproduct\s+data\b", 0.7),
    _rule("role.shop_drawing", "shop_drawing", r"\bshop\s+drawings?\b", 0.7),
    _rule("role.scope_of_work", "scope_of_work", r"\bscope\s+of\s+work\b", 0.7),
    _rule(
        "role.signature_block",
        "signature_block",
        r"\b(?:authorized\s+signature|signature\s*:|signed\s+by\b)",
        0.6,
    ),
    _rule("role.meeting_attendance", "meeting_attendance", r"\battendees\b\s*:?", 0.7),
)
_AMOUNT: Final = re.compile(r"\$\s?\d{1,3}(?:,\d{3})*(?:\.\d{2})?")
#: A passage with at least this many amounts is a price schedule.
_PRICE_LINES: Final = 3

_OBSERVATION_RULES: Final = (
    _rule(
        "observation.pricing",
        "pricing",
        r"\b(?:grand\s+total|total|lump\s+sum|base\s+bid)\b[^\n$]{0,40}"
        r"\$\s?\d{1,3}(?:,\d{3})*(?:\.\d{2})?",
        0.8,
    ),
    _rule("observation.inclusions", "inclusions", r"\binclusions?\s*[:\-][^\n]{0,200}", 0.7),
    _rule("observation.exclusions", "exclusions", r"\bexclusions?\s*[:\-][^\n]{0,200}", 0.7),
    _rule(
        "observation.qualifications",
        "qualifications",
        r"\bqualifications?\s*[:\-][^\n]{0,200}",
        0.7,
    ),
    _rule("observation.allowances", "allowances", r"\ballowances?\b\s*[:\-]?[^\n]{0,200}", 0.6),
    _rule("observation.validity", "validity", r"\bvalid\s+for\s+\d{1,3}\s+days\b", 0.8),
)

_WORD: Final = re.compile(r"[A-Za-z][A-Za-z'-]{3,29}")
_STOPWORDS: Final = frozenset(
    {
        "about",
        "above",
        "after",
        "again",
        "against",
        "all",
        "also",
        "and",
        "any",
        "are",
        "been",
        "before",
        "being",
        "below",
        "between",
        "both",
        "but",
        "each",
        "for",
        "from",
        "further",
        "have",
        "having",
        "here",
        "into",
        "more",
        "most",
        "must",
        "only",
        "other",
        "over",
        "page",
        "same",
        "shall",
        "should",
        "some",
        "such",
        "than",
        "that",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "under",
        "until",
        "upon",
        "very",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "will",
        "with",
        "within",
        "without",
        "would",
        "your",
    }
)
_KEYWORD_MIN_COUNT: Final = 2


# --- classification -------------------------------------------------------------------


def _quote(text: str, start: int, end: int) -> tuple[int, int, str]:
    end = min(end, start + MAX_QUOTE)
    return start, end, text[start:end]


def _ref(passage: Passage, start: int, end: int) -> Evidence:
    start, end, quote = _quote(passage.text, start, end)
    return Evidence(
        passage=passage.ordinal, locator=passage.locator, start=start, end=end, quote=quote
    )


def _scan(passages: Sequence[Passage], max_chars: int) -> tuple[Passage, ...]:
    """The passages the rules read, in ordinal order, within `max_chars` (the last cut)."""
    kept: list[Passage] = []
    left = max_chars
    for passage in sorted(passages, key=lambda p: p.ordinal):
        if left <= 0:
            break
        text = passage.text[:left]
        kept.append(Passage(passage.ordinal, passage.locator, text))
        left -= len(text)
    return tuple(kept)


def _head(passages: Sequence[Passage]) -> tuple[Passage, ...]:
    kept: list[Passage] = []
    left = HEAD_CHARS
    for passage in passages[:HEAD_PASSAGES]:
        if left <= 0:
            break
        kept.append(Passage(passage.ordinal, passage.locator, passage.text[:left]))
        left -= len(passage.text[:left])
    return tuple(kept)


def _matches(
    pattern: re.Pattern[str], passages: Sequence[Passage], *, group: int = 0
) -> list[tuple[Passage, re.Match[str]]]:
    found: list[tuple[Passage, re.Match[str]]] = []
    for passage in passages:
        for match in pattern.finditer(passage.text):
            if match.group(group):
                found.append((passage, match))
    return found


def _segments(relative: str) -> tuple[str, ...]:
    """The file name and its two parent folders (the rest is the mirror's own root)."""
    parts = [part for part in relative.replace("\\", "/").split("/") if part]
    return tuple(parts[-3:])


def _tokens(segment: str) -> list[str]:
    stem = segment.rsplit(".", 1)[0] if "." in segment else segment
    return [token for token in re.split(r"[^a-z0-9]+", stem.lower()) if token]


def _value(
    field_: Field,
    value: str,
    method: Method,
    confidence: float,
    label: Label,
    uncertainty: str,
    evidence: Sequence[Evidence],
    *,
    rule_id: str,
    qualifier: str | None = None,
) -> ClassifiedValue:
    return ClassifiedValue(
        field=field_,
        value=value[:MAX_VALUE],
        method=method,
        confidence=round(confidence, 2),
        label=label,
        uncertainty=uncertainty,
        evidence=tuple(evidence[:MAX_REFS]),
        qualifier=qualifier,
        rule_id=rule_id,
        rule_version=_V1,
    )


def _path_values(
    path: str, parties: Sequence[KnownParty], catalog: CsiCatalog | None
) -> list[ClassifiedValue]:
    values: list[ClassifiedValue] = []
    seen: set[tuple[Field, str]] = set()

    def add(field_: Field, value: str, segment: str, rule_id: str, qualifier: str | None) -> None:
        if (field_, value) in seen:
            return
        seen.add((field_, value))
        values.append(
            _value(
                field_,
                value,
                Method.PATH_METADATA,
                0.4,
                Label.ADVISORY,
                "path_only",
                [Evidence(path=path, segment=segment)],
                rule_id=rule_id,
                qualifier=qualifier,
            )
        )

    for segment in _segments(path):
        tokens = _tokens(segment)
        for token in tokens:
            if token in _PATH_TYPES:
                add(Field.DOC_TYPE, _PATH_TYPES[token], segment, "path.doc_type_token", None)
        for pair in itertools.pairwise(tokens):
            if pair in _PATH_PHRASES:
                add(Field.DOC_TYPE, _PATH_PHRASES[pair], segment, "path.doc_type_phrase", None)
        lowered = segment.lower()
        for party in parties:
            if _party_pattern(party.name).search(lowered):
                add(Field.VENDOR, party.name, segment, "path.known_party", party.entity_id)
    if catalog is not None:
        # WP-NIX-5: only a code the catalog holds, corroborated by its segment.
        for candidate in path_candidates(catalog, _segments(path)):
            if candidate.verified:
                add(
                    Field.CSI_DIVISION,
                    candidate.code,
                    candidate.segment,
                    f"path.csi_{candidate.tier.value}",
                    None,
                )
    return values


def _party_pattern(name: str) -> re.Pattern[str]:
    return re.compile(r"(?<![a-z0-9])" + re.escape(name.lower()) + r"(?![a-z0-9])")


def _type_values(head: Sequence[Passage]) -> list[ClassifiedValue]:
    by_type: dict[str, list[tuple[_Rule, Evidence]]] = {}
    for rule in _TYPE_RULES:
        for passage, match in _matches(rule.pattern, head)[:MAX_REFS]:
            by_type.setdefault(rule.value, []).append((rule, _ref(passage, *match.span())))
    values: list[ClassifiedValue] = []
    for type_, hits in sorted(by_type.items()):
        rules = {rule.rule_id: rule for rule, _ in hits}
        best = max(rules.values(), key=lambda rule: (rule.confidence, rule.rule_id))
        # Each further distinct rule agreeing adds a little, never past 0.95.
        confidence = min(0.95, best.confidence + 0.05 * (len(rules) - 1))
        values.append(
            _value(
                Field.DOC_TYPE,
                type_,
                Method.LEXICAL_RULE,
                confidence,
                Label.ADVISORY,
                "rule_match" if confidence >= 0.8 else "weak_rule",
                [ref for _, ref in hits],
                rule_id=best.rule_id,
            )
        )
    return values


def _csi_values(head: Sequence[Passage], catalog: CsiCatalog | None) -> list[ClassifiedValue]:
    """SECTION and DIVISION headings whose code the catalog holds (none without a catalog)."""
    values: list[ClassifiedValue] = []
    if catalog is None:
        return values
    divisions = catalog.divisions
    seen: set[str] = set()
    for passage, match in _matches(_SECTION, head):
        section = " ".join(match.group(1, 2, 3))
        if catalog.get(section) is None:
            continue
        if section in seen:
            continue
        seen.add(section)
        values.append(
            _value(
                Field.CSI_DIVISION,
                section,
                Method.LEXICAL_RULE,
                0.85,
                Label.ADVISORY,
                "rule_match",
                [_ref(passage, *match.span())],
                rule_id="csi.section_heading",
            )
        )
    for passage, match in _matches(_DIVISION, head):
        division = match.group(1)
        code = f"{division} 00 00"
        if (
            division not in divisions
            or code in seen
            or any(section.startswith(division) for section in seen)
        ):
            continue
        seen.add(code)
        values.append(
            _value(
                Field.CSI_DIVISION,
                code,
                Method.LEXICAL_RULE,
                0.75,
                Label.ADVISORY,
                "weak_rule",
                [_ref(passage, *match.span())],
                rule_id="csi.division_heading",
            )
        )
    return values


def _party_values(
    passages: Sequence[Passage], head: Sequence[Passage], parties: Sequence[KnownParty]
) -> list[ClassifiedValue]:
    names: dict[str, KnownParty] = {}
    for party in parties[:MAX_PARTIES]:
        name = party.name.strip()
        if len(name) >= MIN_PARTY_CHARS:
            names.setdefault(name.lower(), KnownParty(party.entity_id, name))
    if not names:
        return []
    # One alternation, longest names first, so a longer name wins at one place.
    alternation = "|".join(re.escape(name) for name in sorted(names, key=lambda n: (-len(n), n)))
    pattern = re.compile(r"(?<![A-Za-z0-9])(" + alternation + r")(?![A-Za-z0-9])", re.IGNORECASE)
    head_ordinals = {passage.ordinal for passage in head}
    found: dict[str, list[Evidence]] = {}
    in_head: set[str] = set()
    for passage, match in _matches(pattern, passages):
        key = match.group(1).lower()
        refs = found.setdefault(key, [])
        if len(refs) < MAX_REFS:
            refs.append(_ref(passage, *match.span()))
        if passage.ordinal in head_ordinals:
            in_head.add(key)
    values: list[ClassifiedValue] = []
    for key, refs in sorted(found.items()):
        party = names[key]
        head_hit = key in in_head
        values.append(
            _value(
                Field.VENDOR,
                party.name,
                Method.LEXICAL_RULE,
                0.7 if head_hit else 0.5,
                Label.ADVISORY,
                "rule_match" if head_hit else "weak_rule",
                refs,
                rule_id="party.known_entity_head" if head_hit else "party.known_entity",
                qualifier=party.entity_id,
            )
        )
    return values


def _real_date(year: int, month: int, day: int) -> bool:
    try:
        date(year, month, day)
    except ValueError:
        return False
    return True


def _identifier_values(
    passages: Sequence[Passage], limit: int | None = MAX_IDENTIFIERS
) -> list[ClassifiedValue]:
    values: list[ClassifiedValue] = []
    seen: set[tuple[str, str]] = set()

    def add(kind: str, value: str, ref: Evidence, rule_id: str) -> None:
        if (kind, value) in seen or (limit is not None and len(values) >= limit):
            return
        seen.add((kind, value))
        values.append(
            _value(
                Field.IDENTIFIER,
                value,
                Method.LEXICAL_RULE,
                0.8,
                Label.CAPTURED,
                "pattern_match",
                [ref],
                rule_id=rule_id,
                qualifier=kind,
            )
        )

    for rule_id, kind, pattern in _IDENTIFIER_RULES:
        for passage, match in _matches(pattern, passages, group=1):
            value = re.sub(r"\s+", " ", match.group(1)).strip()
            add(kind, value, _ref(passage, *match.span()), rule_id)
    dates = 0
    for passage in passages:
        for pattern, order in ((_ISO_DATE, (0, 1, 2)), (_US_DATE, (2, 0, 1))):
            for match in pattern.finditer(passage.text):
                year, month, day = (int(match.group(index + 1)) for index in order)
                if dates >= _MAX_DATES or not _real_date(year, month, day):
                    continue
                dates += 1
                add(
                    "date",
                    f"{year:04d}-{month:02d}-{day:02d}",
                    _ref(passage, *match.span()),
                    "identifier.date",
                )
    return values


def identifiers_in(
    passages: Sequence[Passage], *, limit: int | None = MAX_IDENTIFIERS
) -> tuple[ClassifiedValue, ...]:
    """The identifier rules alone over `passages` (WP-PDI-5 reads native record text).

    With the default `limit`, exactly the values `classify` finds for its
    identifier rules, in the same order, each a captured quote with its passage
    ref; nothing else runs. `limit=None` keeps every distinct value (WP-PDI-24:
    the relation rules drop none; their fan-out is bounded per reference).
    """
    return tuple(_identifier_values(passages, limit))


def roles_in(passages: Sequence[Passage]) -> tuple[ClassifiedValue, ...]:
    """The role rules alone over `passages` (WP-PDI-24 reads a document a window at a time).

    Exactly the values `classify` finds for its role rules over the same passages.
    """
    return tuple(_role_values(passages))


def parties_in(
    passages: Sequence[Passage], parties: Sequence[KnownParty]
) -> tuple[ClassifiedValue, ...]:
    """The known-party rule alone over `passages` (WP-PDI-24's windowed read).

    The values `classify` finds for its party rule, each with the same entity id
    and evidence; with no head given, the confidence is the body rule's.
    """
    return tuple(_party_values(passages, (), parties))


def _role_values(passages: Sequence[Passage]) -> list[ClassifiedValue]:
    values: list[ClassifiedValue] = []
    for rule in _ROLE_RULES:
        hits = _matches(rule.pattern, passages)[:MAX_REFS]
        if hits:
            values.append(
                _value(
                    Field.ROLE,
                    rule.value,
                    Method.LEXICAL_RULE,
                    rule.confidence,
                    Label.ADVISORY,
                    "rule_match" if rule.confidence >= 0.7 else "weak_rule",
                    [_ref(passage, *match.span()) for passage, match in hits],
                    rule_id=rule.rule_id,
                )
            )
    priced = [passage for passage in passages if len(_AMOUNT.findall(passage.text)) >= _PRICE_LINES]
    if priced:
        refs = []
        for passage in priced[:MAX_REFS]:
            match = _AMOUNT.search(passage.text)
            if match is not None:
                refs.append(_ref(passage, *match.span()))
        values.append(
            _value(
                Field.ROLE,
                "price_schedule",
                Method.LEXICAL_RULE,
                0.7,
                Label.ADVISORY,
                "rule_match",
                refs,
                rule_id="role.price_schedule",
            )
        )
    return values


def _observation_values(passages: Sequence[Passage]) -> list[ClassifiedValue]:
    values: list[ClassifiedValue] = []
    for rule in _OBSERVATION_RULES:
        for passage, match in _matches(rule.pattern, passages):
            if len(values) >= MAX_OBSERVATIONS:
                return values
            ref = _ref(passage, *match.span())
            values.append(
                _value(
                    Field.OBSERVATION,
                    ref.quote or match.group(0),
                    Method.LEXICAL_RULE,
                    rule.confidence,
                    Label.CAPTURED,
                    "pattern_match",
                    [ref],
                    rule_id=rule.rule_id,
                    qualifier=rule.value,
                )
            )
    return values


def _keyword_values(passages: Sequence[Passage]) -> list[ClassifiedValue]:
    counts: Counter[str] = Counter()
    first: dict[str, Evidence] = {}
    for passage in passages:
        for match in _WORD.finditer(passage.text):
            word = match.group(0).lower().strip("'-")
            if len(word) < 4 or word in _STOPWORDS:
                continue
            counts[word] += 1
            if word not in first:
                first[word] = _ref(passage, *match.span())
    ranked = sorted(
        (word for word, count in counts.items() if count >= _KEYWORD_MIN_COUNT),
        key=lambda word: (-counts[word], word),
    )[:MAX_KEYWORDS]
    return [
        _value(
            Field.KEYWORD,
            word,
            Method.LEXICAL_RULE,
            0.4,
            Label.ADVISORY,
            "frequency",
            [first[word]],
            rule_id="keyword.frequency",
        )
        for word in ranked
    ]


def classify(document: DocumentInput, *, max_scan_chars: int) -> tuple[ClassifiedValue, ...]:
    """Every deterministic value of one document version (module docstring).

    Content rules run only on a `content` basis; path rules run on every basis.
    The result is in a stable order (field, method, value).
    """
    values: list[ClassifiedValue] = []
    if document.path:
        values.extend(_path_values(document.path, document.parties, document.catalog))
    if document.basis is ContentBasis.CONTENT and document.passages:
        passages = _scan(document.passages, max_scan_chars)
        head = _head(passages)
        values.extend(_type_values(head))
        values.extend(_csi_values(head, document.catalog))
        values.extend(_party_values(passages, head, document.parties))
        values.extend(_identifier_values(passages))
        values.extend(_role_values(passages))
        values.extend(_observation_values(passages))
        values.extend(_keyword_values(passages))
    return tuple(
        sorted(values, key=lambda v: (v.field.value, v.method.value, v.qualifier or "", v.value))
    )


def signal_passages(values: Iterable[ClassifiedValue]) -> Counter[int]:
    """How many content values each passage evidences (the model's highest-signal passages)."""
    counts: Counter[int] = Counter()
    for value in values:
        for ref in value.evidence:
            if ref.passage is not None:
                counts[ref.passage] += 1
    return counts


# --- the queue records ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class JobRow:
    """One classification job as stored (the fields the pass decides on)."""

    key: ClassificationKey
    status: JobState
    input_marker: str
    attempts: int = 0
    failures: int = 0
    next_attempt_at: datetime | None = None
    content_basis: ContentBasis | None = None
    model_state: ModelState | None = None
    model_failures: int = 0
    model_outages: int = 0
    model_next_attempt_at: datetime | None = None
    model_prompt_version: str | None = None
    model_name: str | None = None
    classification_status: ClassificationStatus | None = None


@dataclass(frozen=True, slots=True)
class Candidate:
    """One due job: what it needs, and the observation its path rules read."""

    key: ClassificationKey
    job: JobRow
    #: The deterministic stage is due (new, reset, or a retried failure).
    deterministic: bool
    #: The model stage is due (`model_due`).
    model: bool
    #: The extraction job's state (basis and marker are derived from it).
    extraction_status: JobStatus
    extraction_passages: int
    drive_id: str
    path: str
    verified: bool
    fresh: bool
    seen_at: datetime

    @property
    def library(self) -> tuple[str, str]:
        return (self.key[0], self.drive_id)

    @property
    def tier(self) -> tuple[int, int, int]:
        # Verified bindings first, then new or changed, then fresh work before retries.
        retry = self.job.failures > 0 or self.job.model_outages > 0 or self.job.model_failures > 0
        return (0 if self.verified else 1, 0 if self.fresh else 1, 1 if retry else 0)


def schedule(candidates: Sequence[Candidate]) -> list[Candidate]:
    """Candidates in pick order: by tier, round-robin across libraries within a tier."""
    tiers: dict[tuple[int, int, int], dict[tuple[str, str], list[Candidate]]] = {}
    for candidate in sorted(
        candidates, key=lambda c: (c.tier, c.library, c.seen_at, c.path, c.key)
    ):
        tiers.setdefault(candidate.tier, {}).setdefault(candidate.library, []).append(candidate)
    ordered: list[Candidate] = []
    for tier in sorted(tiers):
        queues = list(tiers[tier].values())
        index = 0
        while queues:
            for queue in queues:
                ordered.append(queue[index])
            index += 1
            queues = [queue for queue in queues if index < len(queue)]
    return ordered


@dataclass(frozen=True, slots=True)
class NativeRecord:
    """The eligible native classification of one item's exact current version."""

    status: ClassificationStatus
    basis: ContentBasis
    model_state: ModelState
    classifier_id: str
    classifier_version: str
    extractor_id: str
    extractor_version: str
    model_prompt_version: str | None
    model_name: str | None
    #: The mirrored path the item's verified binding names (path values must match it).
    bound_path: str
    values: tuple[ClassifiedValue, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class ClassificationCoverage:
    """Legacy and native classification coverage of a project's current files."""

    current_files: int
    legacy: int
    native: int
    #: Both, deduplicated on the item's exact current version.
    overlap: int
    native_by_status: Mapping[str, int]
    model_by_state: Mapping[str, int]


@dataclass(frozen=True, slots=True)
class ShownRecord:
    """One passage the model was shown: its label, staged ordinal and characters."""

    label: str
    passage: int
    chars: int


@dataclass(frozen=True, slots=True)
class ModelResult:
    """One model-stage outcome of one job."""

    state: ModelState
    #: `None`: nothing to replace (the call did not answer usably).
    values: tuple[ClassifiedValue, ...] | None
    #: The closed outcome of the attempt (`done`, `bad_output`, `call_failed`,
    #: `unavailable`), or `None` when no call was made (switched off, budget).
    outcome: str | None
    reason: str | None
    prompt_version: str
    model: str
    runtime_version: str | None = None
    latency_ms: int | None = None
    shown: tuple[ShownRecord, ...] = ()
    dropped: Mapping[str, int] = field(default_factory=dict)
    #: A counted failure (a failed call while the runtime answered, or bad output).
    failure: bool = False
    #: The runtime was unreachable (uncounted; backs off by outages).
    outage: bool = False
    next_attempt_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_ms: int = 0


@dataclass(frozen=True, slots=True)
class StageResult:
    """One finished run of a job: its deterministic stage (if run) and model stage."""

    status: JobState
    reason: str | None
    classification_status: ClassificationStatus | None
    basis: ContentBasis | None
    #: `None`: the deterministic stage did not run (a model-only run).
    deterministic: tuple[ClassifiedValue, ...] | None
    path_basis: str | None
    scanned_passages: int
    scanned_chars: int
    failure: bool
    next_attempt_at: datetime | None
    model: ModelResult | None
    started_at: datetime
    finished_at: datetime
    duration_ms: int
