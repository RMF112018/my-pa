"""The SCI frontier dossier document (SCI-R047; ADR-025 decisions 4, 7 and 9).

A dossier is the bounded, schema-versioned, evidence-carrying reading of one
situation revision that a client may be shown. It names the revision it was
built from (`SituationRef`: root, revision number, input-fence digest), the
as-of cutoff, and six sections:

* `consequence`, `window`: claim lines;
* `alternatives`: named alternatives, each with its own claim lines;
* `calculations`: references to SCI-R024 calculation receipts and the exact
  values a claim may quote from them;
* `coverage`: claim lines plus explicit gaps. A `HISTORICAL_VERSION_UNAVAILABLE`
  answer (SCI-WP02) is carried as a gap, never filled: a `fact` may not cite a
  family the dossier records as historically unavailable;
* `evidence`: the evidence handles, each with its server-built WP-CITE
  citation (`my_pa.domain.common.citation.citation`).

**Claim lines.** Every line carries at least one evidence handle (otherwise it
is refused at construction as `ungrounded_claim`) and one epistemic label:

* `fact`: only when every cited handle is a native source record
  (`NATIVE_SOURCE_KINDS`) and the line rests on no calculation;
* `calculation`: only with at least one reportable receipt;
* `candidate`: an unreviewed inference, rendered as a candidate, never a fact;
* `judgment`: a stated judgment over the cited evidence.

Line text and alternative titles may not hold a bare record id (the WP-CITE
detector `find_bare_ids`): citations are server-built from the handles.

**Digest.** The document is sorted throughout (lines by their canonical form,
handles by id, receipts by digest, alternatives by id, gaps by family), encoded
with ADR-014 canonical JSON and hashed as
`sha256(b"sci-dossier-v1\\n" + canonical_json(document))`, so the input order
never moves it. `as_of_cutoff` is an integer instant on the caller's axis (as
in `sci_forecast`); this slice does not fix its unit.

Pure: no I/O, clock, randomness, `float` or model call.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from my_pa.domain.common.citation import CITATION_FORMATS, citation_tag, find_bare_ids
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.lineage.canonical import canonical_json
from my_pa.domain.sci.receipt import CalculationReceipt, CalculationStatus, CanonicalResult
from my_pa.domain.sci_dossier.vocabulary import (
    MAX_ALTERNATIVES,
    MAX_CLAIM_TEXT_CHARACTERS,
    MAX_EVIDENCE,
    MAX_GAPS,
    MAX_HANDLES_PER_LINE,
    MAX_LINES_PER_SECTION,
    MAX_RECEIPTS,
    MAX_VALUES_PER_RECEIPT,
    NATIVE_SOURCE_KINDS,
    Disclosure,
    DossierRefusal,
    DossierRefusalError,
    EpistemicLabel,
    SectionKind,
)
from my_pa.domain.sci_situations.identity import TypedRef
from my_pa.domain.sci_situations.records import RevisionRecord, situation_root_id
from my_pa.domain.sci_situations.vocabulary import (
    InvalidSciValueError,
    opaque_token,
    positive_int,
    require_member,
)
from my_pa.domain.sci_sources.capabilities import (
    HISTORICAL_VERSION_UNAVAILABLE,
    PointInTimeAnswer,
    SourceFamily,
)

__all__ = [
    "DOSSIER_DOMAIN",
    "DOSSIER_SCHEMA_VERSION",
    "REPORTABLE_STATUSES",
    "Alternative",
    "ClaimLine",
    "CoverageGap",
    "Dossier",
    "EvidenceHandle",
    "ReceiptRef",
    "ReceiptValue",
    "SituationRef",
    "checked_text",
]

DOSSIER_DOMAIN: Final = b"sci-dossier-v1\n"
DOSSIER_SCHEMA_VERSION: Final = 1
REPORTABLE_STATUSES: Final = frozenset({CalculationStatus.EXACT, CalculationStatus.CONDITIONAL})

_HEX64: Final = re.compile(r"[0-9a-f]{64}")


def _refuse(code: DossierRefusal, detail: str) -> DossierRefusalError:
    return DossierRefusalError(code, detail)


def _hex64(value: object, field: str) -> str:
    if type(value) is not str or not _HEX64.fullmatch(value):
        raise _refuse(DossierRefusal.MALFORMED, f"{field} must be 64 lowercase hex characters")
    return value


def checked_text(value: object, field: str, *, limit: int = MAX_CLAIM_TEXT_CHARACTERS) -> str:
    """Non-blank text of at most `limit` code points holding no bare record id."""
    if type(value) is not str or not value.strip():
        raise _refuse(DossierRefusal.MALFORMED, f"{field} must be non-blank text")
    if len(value) > limit:
        raise _refuse(DossierRefusal.BOUND_EXCEEDED, f"{field} exceeds {limit} characters")
    if find_bare_ids(value):
        raise _refuse(DossierRefusal.BARE_RECORD_ID, f"{field} holds a bare record id")
    return value


def _disclosure(value: object) -> Disclosure:
    try:
        require_member(Disclosure, value, "disclosure")
    except InvalidSciValueError as exc:
        raise _refuse(DossierRefusal.MALFORMED, "disclosure must be a Disclosure") from exc
    return value  # type: ignore[return-value]


def _bounded[T](items: Iterable[T], field: str, limit: int, *, minimum: int = 0) -> tuple[T, ...]:
    collected = tuple(items)
    if len(collected) > limit:
        raise _refuse(DossierRefusal.BOUND_EXCEEDED, f"{field} holds at most {limit} items")
    if len(collected) < minimum:
        raise _refuse(DossierRefusal.MALFORMED, f"{field} holds at least {minimum} items")
    return collected


def _typed[T](items: tuple[object, ...], kind: type[T], field: str) -> tuple[T, ...]:
    if any(type(item) is not kind for item in items):
        raise _refuse(DossierRefusal.MALFORMED, f"{field} holds {kind.__name__} values only")
    return items  # type: ignore[return-value]


@dataclass(frozen=True, slots=True)
class SituationRef:
    """The situation revision a dossier reads: root, revision number, input-fence digest."""

    root_id: str
    revision_no: int
    input_fence_digest: str

    def __post_init__(self) -> None:
        try:
            situation_root_id(self.root_id)
            positive_int(self.revision_no, "revision_no")
        except InvalidSciValueError as exc:
            raise _refuse(DossierRefusal.MALFORMED, str(exc)) from exc
        _hex64(self.input_fence_digest, "input_fence_digest")

    @classmethod
    def of(cls, record: RevisionRecord) -> SituationRef:
        """The ref of a recorded revision; one without an input fence cannot be dossiered."""
        if type(record) is not RevisionRecord or record.input_fence_digest is None:
            raise _refuse(DossierRefusal.MALFORMED, "a dossier needs a fenced revision")
        return cls(record.situation_root_id, record.revision_no, record.input_fence_digest)

    def as_object(self) -> dict[str, object]:
        return {
            "root_id": self.root_id,
            "revision_no": self.revision_no,
            "input_fence_digest": self.input_fence_digest,
        }


@dataclass(frozen=True, slots=True)
class EvidenceHandle:
    """One cited record: its typed id and its server-built WP-CITE citation.

    Build it with `EvidenceHandle.build`, which renders the citation with
    `my_pa.domain.common.citation.citation_tag` from the resolved display values.
    Construction refuses a kind WP-CITE never cites and a citation that is not
    the ``[id | human]`` form for this record.
    """

    kind: IdKind
    record_id: str
    citation: str
    disclosure: Disclosure = Disclosure.CLOUD_ELIGIBLE
    #: The source family the record was read from, when it has one (gap check).
    family: SourceFamily | None = None

    def __post_init__(self) -> None:
        if type(self.kind) is not IdKind or self.kind not in CITATION_FORMATS:
            raise _refuse(DossierRefusal.KIND_NOT_CITABLE, "the kind has no WP-CITE citation")
        try:
            TypedRef(self.kind, self.record_id)
        except InvalidSciValueError as exc:
            raise _refuse(DossierRefusal.MALFORMED, str(exc)) from exc
        opening = f"[{self.record_id} | "
        if (
            type(self.citation) is not str
            or not self.citation.startswith(opening)
            or not self.citation.endswith("]")
            or len(self.citation) <= len(opening) + 1
            or find_bare_ids(self.citation)
        ):
            raise _refuse(
                DossierRefusal.CITATION_NOT_SERVER_BUILT, "the citation is not [id | human]"
            )
        _disclosure(self.disclosure)
        if self.family is not None and type(self.family) is not SourceFamily:
            raise _refuse(DossierRefusal.MALFORMED, "family must be a SourceFamily")

    @classmethod
    def build(
        cls,
        kind: IdKind,
        record_id: str,
        values: Mapping[str, object],
        *,
        disclosure: Disclosure = Disclosure.CLOUD_ELIGIBLE,
        family: SourceFamily | None = None,
    ) -> EvidenceHandle:
        """The handle with its citation rendered by WP-CITE from resolved `values`."""
        if type(kind) is not IdKind or kind not in CITATION_FORMATS:
            raise _refuse(DossierRefusal.KIND_NOT_CITABLE, "the kind has no WP-CITE citation")
        return cls(kind, record_id, citation_tag(kind, record_id, values), disclosure, family)

    @property
    def is_native_source(self) -> bool:
        return self.kind in NATIVE_SOURCE_KINDS

    def document(self) -> dict[str, object]:
        return {
            "kind": self.kind.value,
            "id": self.record_id,
            "citation": self.citation,
            "family": None if self.family is None else self.family.value,
            "disclosure": self.disclosure.value,
        }


@dataclass(frozen=True, slots=True)
class ReceiptValue:
    """One named exact value a receipt produced (an `int` or a finite `Decimal`)."""

    name: str
    value: int | Decimal

    def __post_init__(self) -> None:
        try:
            opaque_token(self.name, "name")
        except InvalidSciValueError as exc:
            raise _refuse(DossierRefusal.MALFORMED, str(exc)) from exc
        if type(self.value) is Decimal:
            if not self.value.is_finite():
                raise _refuse(DossierRefusal.MALFORMED, "a receipt value is finite")
        elif type(self.value) is not int:
            raise _refuse(DossierRefusal.MALFORMED, "a receipt value is an int or a Decimal")

    @property
    def rendered(self) -> str:
        """The exact text a client must quote (no normalization: ``1.50`` stays ``1.50``)."""
        return str(self.value)

    def as_object(self) -> dict[str, object]:
        return {"name": self.name, "value": self.rendered}


@dataclass(frozen=True, slots=True)
class ReceiptRef:
    """A calculation receipt the dossier rests on, by digest, with its quotable values."""

    digest: str
    status: CalculationStatus
    values: tuple[ReceiptValue, ...] = ()
    disclosure: Disclosure = Disclosure.CLOUD_ELIGIBLE

    def __post_init__(self) -> None:
        _hex64(self.digest, "digest")
        if type(self.status) is not CalculationStatus:
            raise _refuse(DossierRefusal.MALFORMED, "status must be a CalculationStatus")
        values = _typed(
            _bounded(self.values, "values", MAX_VALUES_PER_RECEIPT), ReceiptValue, "values"
        )
        if values and self.status not in REPORTABLE_STATUSES:
            raise _refuse(
                DossierRefusal.REFUSED_RECEIPT_WITH_VALUES, "a refused receipt has no number"
            )
        ordered = tuple(sorted(values, key=lambda item: item.name))
        if len({item.name for item in ordered}) != len(ordered):
            raise _refuse(DossierRefusal.DUPLICATE, "a receipt names each value once")
        object.__setattr__(self, "values", ordered)
        _disclosure(self.disclosure)

    @classmethod
    def of[R: CanonicalResult](
        cls,
        receipt: CalculationReceipt[R],
        values: Iterable[ReceiptValue] = (),
        *,
        disclosure: Disclosure = Disclosure.CLOUD_ELIGIBLE,
    ) -> ReceiptRef:
        """The ref of a WP04 receipt: its digest and status are read, never supplied."""
        if not isinstance(receipt, CalculationReceipt):
            raise _refuse(DossierRefusal.MALFORMED, "a ReceiptRef reads a CalculationReceipt")
        return cls(receipt.digest, receipt.status, tuple(values), disclosure)

    @property
    def reportable(self) -> bool:
        return self.status in REPORTABLE_STATUSES

    def quotable(self) -> dict[str, str]:
        """Each value name and its exact rendered text."""
        return {item.name: item.rendered for item in self.values}

    def document(self) -> dict[str, object]:
        return {
            "digest": self.digest,
            "status": self.status.value,
            "values": [item.as_object() for item in self.values],
            "disclosure": self.disclosure.value,
        }


@dataclass(frozen=True, slots=True)
class ClaimLine:
    """One labelled statement with its evidence handles and receipt digests."""

    text: str
    label: EpistemicLabel
    handles: tuple[str, ...]
    receipts: tuple[str, ...] = ()
    disclosure: Disclosure = Disclosure.CLOUD_ELIGIBLE

    def __post_init__(self) -> None:
        checked_text(self.text, "claim text")
        if type(self.label) is not EpistemicLabel:
            raise _refuse(DossierRefusal.MALFORMED, "label must be an EpistemicLabel")
        handles = _bounded(self.handles, "handles", MAX_HANDLES_PER_LINE)
        if not handles:
            raise _refuse(DossierRefusal.UNGROUNDED_CLAIM, "a claim line cites evidence")
        if any(type(item) is not str for item in handles) or len(set(handles)) != len(handles):
            raise _refuse(DossierRefusal.DUPLICATE, "a line names each handle once, as text")
        receipts = _bounded(self.receipts, "receipts", MAX_RECEIPTS)
        for digest in receipts:
            _hex64(digest, "receipt")
        if len(set(receipts)) != len(receipts):
            raise _refuse(DossierRefusal.DUPLICATE, "a line names each receipt once")
        if self.label is EpistemicLabel.FACT and receipts:
            raise _refuse(DossierRefusal.FACT_WITH_CALCULATION, "a fact rests on no calculation")
        if self.label is EpistemicLabel.CALCULATION and not receipts:
            raise _refuse(DossierRefusal.CALCULATION_WITHOUT_RECEIPT, "a calculation cites one")
        _disclosure(self.disclosure)
        object.__setattr__(self, "handles", tuple(sorted(handles)))
        object.__setattr__(self, "receipts", tuple(sorted(receipts)))

    def document(self, evidence: Mapping[str, EvidenceHandle]) -> dict[str, object]:
        return {
            "text": self.text,
            "label": self.label.value,
            "handles": list(self.handles),
            "citations": [evidence[handle].citation for handle in self.handles],
            "receipts": list(self.receipts),
            "disclosure": self.disclosure.value,
        }

    def sort_key(self) -> str:
        return canonical_json(
            [self.label.value, self.text, list(self.handles), list(self.receipts)]
        )


def _lines(items: Iterable[ClaimLine], field: str) -> tuple[ClaimLine, ...]:
    lines = _typed(_bounded(items, field, MAX_LINES_PER_SECTION), ClaimLine, field)
    ordered = tuple(sorted(lines, key=ClaimLine.sort_key))
    if len({line.sort_key() for line in ordered}) != len(ordered):
        raise _refuse(DossierRefusal.DUPLICATE, f"{field} repeats a line")
    return ordered


@dataclass(frozen=True, slots=True)
class Alternative:
    """One named alternative (e.g. no action, a change set) with its own claims."""

    alternative_id: str
    title: str
    claims: tuple[ClaimLine, ...]
    disclosure: Disclosure = Disclosure.CLOUD_ELIGIBLE

    def __post_init__(self) -> None:
        try:
            opaque_token(self.alternative_id, "alternative_id")
        except InvalidSciValueError as exc:
            raise _refuse(DossierRefusal.MALFORMED, str(exc)) from exc
        checked_text(self.title, "alternative title", limit=200)
        object.__setattr__(self, "claims", _lines(self.claims, "alternative claims"))
        _disclosure(self.disclosure)


@dataclass(frozen=True, slots=True)
class CoverageGap:
    """An explicit gap: a family that cannot be read as known at the cutoff. Never filled."""

    family: SourceFamily
    reason: str
    code: str = HISTORICAL_VERSION_UNAVAILABLE
    disclosure: Disclosure = Disclosure.CLOUD_ELIGIBLE

    def __post_init__(self) -> None:
        if type(self.family) is not SourceFamily:
            raise _refuse(DossierRefusal.MALFORMED, "family must be a SourceFamily")
        if self.code != HISTORICAL_VERSION_UNAVAILABLE:
            raise _refuse(DossierRefusal.MALFORMED, "a gap is HISTORICAL_VERSION_UNAVAILABLE")
        try:
            opaque_token(self.reason, "reason")
        except InvalidSciValueError as exc:
            raise _refuse(DossierRefusal.MALFORMED, str(exc)) from exc
        _disclosure(self.disclosure)

    @classmethod
    def from_answer(
        cls,
        answer: PointInTimeAnswer,
        *,
        disclosure: Disclosure = Disclosure.CLOUD_ELIGIBLE,
    ) -> CoverageGap:
        """The gap a SCI-WP02 point-in-time answer states; an available answer is no gap."""
        if type(answer) is not PointInTimeAnswer:
            raise _refuse(DossierRefusal.MALFORMED, "a gap reads a PointInTimeAnswer")
        if answer.available or answer.code != HISTORICAL_VERSION_UNAVAILABLE:
            raise _refuse(DossierRefusal.NOT_A_GAP, "the family is available at the cutoff")
        try:
            family = SourceFamily(answer.family)
        except ValueError as exc:
            raise _refuse(DossierRefusal.MALFORMED, "the gap names no declared family") from exc
        return cls(family, answer.reason, answer.code, disclosure)

    def document(self) -> dict[str, object]:
        return {
            "family": self.family.value,
            "code": self.code,
            "reason": self.reason,
            "disclosure": self.disclosure.value,
        }


@dataclass(frozen=True, slots=True)
class Dossier:
    """One situation revision's frontier dossier (see the module docstring)."""

    situation: SituationRef
    as_of_cutoff: int
    section_disclosure: Mapping[SectionKind, Disclosure]
    evidence: tuple[EvidenceHandle, ...]
    consequence: tuple[ClaimLine, ...] = ()
    window: tuple[ClaimLine, ...] = ()
    alternatives: tuple[Alternative, ...] = ()
    receipts: tuple[ReceiptRef, ...] = ()
    coverage: tuple[ClaimLine, ...] = ()
    gaps: tuple[CoverageGap, ...] = ()
    schema_version: int = DOSSIER_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if type(self.situation) is not SituationRef:
            raise _refuse(DossierRefusal.MALFORMED, "situation must be a SituationRef")
        if type(self.as_of_cutoff) is not int or self.as_of_cutoff < 0:
            raise _refuse(DossierRefusal.MALFORMED, "as_of_cutoff is a non-negative int")
        if type(self.schema_version) is not int or self.schema_version != DOSSIER_SCHEMA_VERSION:
            raise _refuse(DossierRefusal.MALFORMED, "unsupported dossier schema_version")
        disclosure = dict(self.section_disclosure)
        if set(disclosure) != set(SectionKind) or any(
            type(key) is not SectionKind for key in disclosure
        ):
            raise _refuse(DossierRefusal.MALFORMED, "every section is classified exactly once")
        for level in disclosure.values():
            _disclosure(level)
        object.__setattr__(
            self,
            "section_disclosure",
            {kind: disclosure[kind] for kind in sorted(SectionKind, key=lambda k: k.value)},
        )

        evidence = _typed(
            _bounded(self.evidence, "evidence", MAX_EVIDENCE, minimum=1),
            EvidenceHandle,
            "evidence",
        )
        evidence = tuple(sorted(evidence, key=lambda handle: handle.record_id))
        if len({handle.record_id for handle in evidence}) != len(evidence):
            raise _refuse(DossierRefusal.DUPLICATE, "evidence repeats a handle")
        object.__setattr__(self, "evidence", evidence)

        receipts = _typed(_bounded(self.receipts, "receipts", MAX_RECEIPTS), ReceiptRef, "receipts")
        receipts = tuple(sorted(receipts, key=lambda ref: ref.digest))
        if len({ref.digest for ref in receipts}) != len(receipts):
            raise _refuse(DossierRefusal.DUPLICATE, "receipts repeat a digest")
        object.__setattr__(self, "receipts", receipts)

        gaps = _typed(_bounded(self.gaps, "gaps", MAX_GAPS), CoverageGap, "gaps")
        gaps = tuple(sorted(gaps, key=lambda gap: gap.family.value))
        if len({gap.family for gap in gaps}) != len(gaps):
            raise _refuse(DossierRefusal.DUPLICATE, "gaps repeat a family")
        object.__setattr__(self, "gaps", gaps)

        alternatives = _typed(
            _bounded(self.alternatives, "alternatives", MAX_ALTERNATIVES),
            Alternative,
            "alternatives",
        )
        alternatives = tuple(sorted(alternatives, key=lambda alt: alt.alternative_id))
        if len({alt.alternative_id for alt in alternatives}) != len(alternatives):
            raise _refuse(DossierRefusal.DUPLICATE, "alternatives repeat an id")
        object.__setattr__(self, "alternatives", alternatives)

        object.__setattr__(self, "consequence", _lines(self.consequence, "consequence"))
        object.__setattr__(self, "window", _lines(self.window, "window"))
        object.__setattr__(self, "coverage", _lines(self.coverage, "coverage"))
        for line in self.all_lines():
            self._check_grounding(line)

    def handle_map(self) -> dict[str, EvidenceHandle]:
        return {handle.record_id: handle for handle in self.evidence}

    def receipt_map(self) -> dict[str, ReceiptRef]:
        return {ref.digest: ref for ref in self.receipts}

    def all_lines(self) -> tuple[ClaimLine, ...]:
        nested = tuple(line for alt in self.alternatives for line in alt.claims)
        return self.consequence + self.window + nested + self.coverage

    def _check_grounding(self, line: ClaimLine) -> None:
        handles = self.handle_map()
        receipts = self.receipt_map()
        missing = [handle for handle in line.handles if handle not in handles]
        if missing:
            raise _refuse(DossierRefusal.UNKNOWN_HANDLE, "a claim cites a handle not in evidence")
        if any(digest not in receipts for digest in line.receipts):
            raise _refuse(DossierRefusal.UNKNOWN_RECEIPT, "a claim cites an unknown receipt")
        if line.label is EpistemicLabel.FACT:
            cited = [handles[handle] for handle in line.handles]
            if not all(handle.is_native_source for handle in cited):
                raise _refuse(DossierRefusal.FACT_NOT_NATIVE, "a fact cites native sources only")
            gapped = {gap.family for gap in self.gaps}
            if any(handle.family in gapped for handle in cited):
                raise _refuse(
                    DossierRefusal.GAP_FILLED, "a fact cites a historically unavailable family"
                )
        if line.label is EpistemicLabel.CALCULATION and not any(
            receipts[digest].reportable for digest in line.receipts
        ):
            raise _refuse(
                DossierRefusal.CALCULATION_WITHOUT_RECEIPT, "a calculation needs a reportable one"
            )

    def document(self) -> dict[str, object]:
        handles = self.handle_map()

        def lines(items: tuple[ClaimLine, ...]) -> list[dict[str, object]]:
            return [line.document(handles) for line in items]

        return {
            "schema_version": self.schema_version,
            "situation": self.situation.as_object(),
            "as_of_cutoff": self.as_of_cutoff,
            "section_disclosure": {
                kind.value: level.value for kind, level in self.section_disclosure.items()
            },
            "consequence": lines(self.consequence),
            "window": lines(self.window),
            "alternatives": [
                {
                    "alternative_id": alt.alternative_id,
                    "title": alt.title,
                    "claims": lines(alt.claims),
                    "disclosure": alt.disclosure.value,
                }
                for alt in self.alternatives
            ],
            "calculations": [ref.document() for ref in self.receipts],
            "coverage": {
                "claims": lines(self.coverage),
                "gaps": [gap.document() for gap in self.gaps],
            },
            "evidence": [handle.document() for handle in self.evidence],
        }

    def canonical(self) -> str:
        return canonical_json(self.document())

    def digest(self) -> str:
        """Lowercase hex SHA-256 of the domain-separated canonical document."""
        return hashlib.sha256(DOSSIER_DOMAIN + self.canonical().encode("utf-8")).hexdigest()
