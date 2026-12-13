"""The frontier analysis contract (SCI-R047, SCI-R049).

**Request.** A frontier client may ask for one analysis of one dossier view:
`AnalysisRequest` holds a `QuestionKind` from a closed vocabulary, the
`SituationRef` it is about and at most `MAX_ANALYSIS_ALTERNATIVES` alternative
ids. `parse_analysis_request` reads it strictly from a mapping (unknown keys
and wrong types are refused) and `admit_request` checks it against the view the
client was shown: the client class must be admitted, the situation must be the
view's, and every alternative must be one the view shows.

**Response.** `validate_analysis` checks client-supplied analysis against the
same view, conservatively:

* unknown keys anywhere, wrong types and non-string numbers are `malformed`;
* the view digest and question kind must be the ones served and asked;
* every point cites at least one handle (`ungrounded_claim`) and every cited
  handle is one the view shows (`unknown_handle`); a citation written in text
  must be exactly the server-built one (`citation_not_server_built`), and a bare
  record id in text is refused (the WP-CITE detector);
* text may not claim authority: ``confirmed``, ``approved`` or
  ``authoritative`` in any case, negated or not (`authority_claim`);
* every structured figure names a receipt the view shows and quotes one of its
  values *exactly* as the dossier renders it (`foreign_number`). Numbers in
  free text are not parsed (a stated limit of this slice).

An accepted analysis is a `ClientAnalysis` stamped `client_analysis`:
advisory, never promoted. Nothing here promotes or disposes; promotion is a
human disposition (SCI-WP03). A refusal lists every reason found, sorted.

Pure: no I/O, clock, model call or network.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final

from my_pa.domain.common.citation import find_bare_ids
from my_pa.domain.lineage.canonical import canonical_json
from my_pa.domain.sci_dossier.disclosure import CLIENT_POLICIES, DossierView
from my_pa.domain.sci_dossier.document import SituationRef
from my_pa.domain.sci_dossier.vocabulary import (
    CLIENT_ANALYSIS_STAMP,
    MAX_ANALYSIS_ALTERNATIVES,
    MAX_ANALYSIS_POINTS,
    MAX_ANALYSIS_TEXT_CHARACTERS,
    MAX_FIGURES_PER_POINT,
    MAX_HANDLES_PER_LINE,
    ClientClass,
    DossierRefusal,
    DossierRefusalError,
    QuestionKind,
)
from my_pa.domain.sci_situations.vocabulary import (
    InvalidSciValueError,
    opaque_token,
    parse_token,
)

__all__ = [
    "ANALYSIS_DOMAIN",
    "ANALYSIS_SCHEMA_VERSION",
    "AUTHORITY_CLAIM",
    "AnalysisFigure",
    "AnalysisPoint",
    "AnalysisRefusal",
    "AnalysisRequest",
    "ClientAnalysis",
    "admit_request",
    "parse_analysis_request",
    "validate_analysis",
]

ANALYSIS_SCHEMA_VERSION: Final = 1
ANALYSIS_DOMAIN: Final = b"sci-client-analysis-v1\n"

#: Authority words a client analysis may never use (any case, negated or not).
AUTHORITY_CLAIM: Final = re.compile(r"\b(?:confirmed|approved|authoritative)\b", re.IGNORECASE)
#: A citation written in text: ``[id | human]`` with WP-CITE escapes in the human part.
_CITATION_IN_TEXT: Final = re.compile(r"\[([a-z]+_[A-Za-z0-9]{8,64}) \| (?:\\.|[^\\\]\n])+\]")
#: An exact decimal numeral as a client must quote it.
_NUMERAL: Final = re.compile(r"-?[0-9]+(?:\.[0-9]+)?")
_HEX64: Final = re.compile(r"[0-9a-f]{64}")

_REQUEST_KEYS: Final = frozenset({"question_kind", "situation", "alternative_ids"})
_SITUATION_KEYS: Final = frozenset({"root_id", "revision_no", "input_fence_digest"})
_ANALYSIS_KEYS: Final = frozenset(
    {"schema_version", "view_digest", "question_kind", "summary", "points"}
)
_POINT_KEYS: Final = frozenset({"text", "cites", "figures"})
_FIGURE_KEYS: Final = frozenset({"receipt", "name", "value"})


def _malformed(detail: str) -> DossierRefusalError:
    return DossierRefusalError(DossierRefusal.MALFORMED, detail)


def _object(
    value: object, keys: frozenset[str], field_name: str, *, optional: frozenset[str] = frozenset()
) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise _malformed(f"{field_name} must be an object")
    present = set(value)
    if any(type(key) is not str for key in present) or not present <= keys:
        raise _malformed(f"{field_name} has an unknown key")
    if not keys - optional <= present:
        raise _malformed(f"{field_name} lacks a required key")
    return value


def _list(value: object, field_name: str, limit: int) -> Sequence[object]:
    if type(value) is not list and type(value) is not tuple:
        raise _malformed(f"{field_name} must be a list")
    if len(value) > limit:
        raise DossierRefusalError(
            DossierRefusal.BOUND_EXCEEDED, f"{field_name} holds at most {limit} items"
        )
    return value


@dataclass(frozen=True, slots=True)
class AnalysisRequest:
    """One bounded analysis request a frontier client may submit."""

    question_kind: QuestionKind
    situation: SituationRef
    alternative_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if type(self.question_kind) is not QuestionKind:
            raise _malformed("question_kind must be a QuestionKind")
        if type(self.situation) is not SituationRef:
            raise _malformed("situation must be a SituationRef")
        ids = tuple(self.alternative_ids)
        if len(ids) > MAX_ANALYSIS_ALTERNATIVES:
            raise DossierRefusalError(
                DossierRefusal.BOUND_EXCEEDED,
                f"a request names at most {MAX_ANALYSIS_ALTERNATIVES} alternatives",
            )
        try:
            for item in ids:
                opaque_token(item, "alternative_id")
        except InvalidSciValueError as exc:
            raise _malformed(str(exc)) from exc
        if len(set(ids)) != len(ids):
            raise DossierRefusalError(DossierRefusal.DUPLICATE, "an alternative is named twice")
        object.__setattr__(self, "alternative_ids", tuple(sorted(ids)))


def parse_analysis_request(raw: object) -> AnalysisRequest:
    """A strict `AnalysisRequest` from a decoded JSON object; anything unknown is refused."""
    body = _object(raw, _REQUEST_KEYS, "request", optional=frozenset({"alternative_ids"}))
    situation = _object(body["situation"], _SITUATION_KEYS, "situation")
    try:
        kind = parse_token(QuestionKind, body["question_kind"])
    except InvalidSciValueError as exc:
        raise _malformed(str(exc)) from exc
    ids = _list(body.get("alternative_ids", []), "alternative_ids", MAX_ANALYSIS_ALTERNATIVES)
    return AnalysisRequest(
        question_kind=kind,
        situation=SituationRef(
            situation["root_id"],  # type: ignore[arg-type]
            situation["revision_no"],  # type: ignore[arg-type]
            situation["input_fence_digest"],  # type: ignore[arg-type]
        ),
        alternative_ids=tuple(ids),  # type: ignore[arg-type]
    )


def admit_request(
    request: AnalysisRequest, view: DossierView, client: ClientClass
) -> AnalysisRequest:
    """`request` if `client` may ask it of `view`; otherwise `DossierRefusalError`."""
    if type(client) is not ClientClass or not CLIENT_POLICIES[client].may_request_analysis:
        raise DossierRefusalError(DossierRefusal.CLIENT_NOT_ADMITTED, "analysis not admitted")
    if type(request) is not AnalysisRequest or type(view) is not DossierView:
        raise _malformed("admit_request reads an AnalysisRequest and a DossierView")
    if CLIENT_POLICIES[client].audience is not view.audience:
        raise DossierRefusalError(DossierRefusal.SITUATION_MISMATCH, "a view of another audience")
    if dict(view.situation) != request.situation.as_object():
        raise DossierRefusalError(DossierRefusal.SITUATION_MISMATCH, "another situation")
    if not set(request.alternative_ids) <= view.visible_alternatives:
        raise DossierRefusalError(DossierRefusal.UNKNOWN_ALTERNATIVE, "an unshown alternative")
    return request


@dataclass(frozen=True, slots=True)
class AnalysisFigure:
    """One quoted number: the receipt it comes from, the value's name and exact text."""

    receipt: str
    name: str
    value: str

    def as_object(self) -> dict[str, object]:
        return {"receipt": self.receipt, "name": self.name, "value": self.value}


@dataclass(frozen=True, slots=True)
class AnalysisPoint:
    text: str
    cites: tuple[str, ...]
    figures: tuple[AnalysisFigure, ...]

    def as_object(self) -> dict[str, object]:
        return {
            "text": self.text,
            "cites": list(self.cites),
            "figures": [figure.as_object() for figure in self.figures],
        }


@dataclass(frozen=True, slots=True)
class ClientAnalysis:
    """An accepted client analysis: advisory, stamped `client_analysis`, never promoted."""

    client: ClientClass
    view_digest: str
    question_kind: QuestionKind
    summary: str
    points: tuple[AnalysisPoint, ...]
    stamp: str = field(default=CLIENT_ANALYSIS_STAMP, init=False)

    def document(self) -> dict[str, object]:
        return {
            "schema_version": ANALYSIS_SCHEMA_VERSION,
            "stamp": self.stamp,
            "client": self.client.value,
            "view_digest": self.view_digest,
            "question_kind": self.question_kind.value,
            "summary": self.summary,
            "points": [point.as_object() for point in self.points],
        }

    def digest(self) -> str:
        return hashlib.sha256(
            ANALYSIS_DOMAIN + canonical_json(self.document()).encode("utf-8")
        ).hexdigest()


@dataclass(frozen=True, slots=True)
class AnalysisRefusal:
    """A refused analysis: every reason found, sorted; nothing is kept."""

    reasons: tuple[DossierRefusal, ...]


def _text(value: object, field_name: str) -> str:
    if type(value) is not str or not value.strip():
        raise _malformed(f"{field_name} must be non-blank text")
    if len(value) > MAX_ANALYSIS_TEXT_CHARACTERS:
        raise DossierRefusalError(
            DossierRefusal.BOUND_EXCEEDED,
            f"{field_name} exceeds {MAX_ANALYSIS_TEXT_CHARACTERS} characters",
        )
    return value


def _text_findings(text: str, view: DossierView) -> set[DossierRefusal]:
    found: set[DossierRefusal] = set()
    if find_bare_ids(text):
        found.add(DossierRefusal.BARE_RECORD_ID)
    if AUTHORITY_CLAIM.search(text):
        found.add(DossierRefusal.AUTHORITY_CLAIM)
    for match in _CITATION_IN_TEXT.finditer(text):
        served = view.visible_handles.get(match.group(1))
        if served is None:
            found.add(DossierRefusal.UNKNOWN_HANDLE)
        elif match.group(0) != served:
            found.add(DossierRefusal.CITATION_NOT_SERVER_BUILT)
    return found


def _figure(raw: object, view: DossierView, found: set[DossierRefusal]) -> AnalysisFigure:
    body = _object(raw, _FIGURE_KEYS, "figure")
    receipt, name, value = body["receipt"], body["name"], body["value"]
    if type(receipt) is not str or not _HEX64.fullmatch(receipt):
        raise _malformed("figure.receipt must be a receipt digest")
    if type(name) is not str or type(value) is not str or not _NUMERAL.fullmatch(value):
        raise _malformed("figure.name is text and figure.value a decimal numeral string")
    values = view.visible_receipts.get(receipt)
    if values is None:
        found.add(DossierRefusal.UNKNOWN_RECEIPT)
    elif values.get(name) != value:
        found.add(DossierRefusal.FOREIGN_NUMBER)
    return AnalysisFigure(receipt, name, value)


def _point(raw: object, view: DossierView, found: set[DossierRefusal]) -> AnalysisPoint:
    body = _object(raw, _POINT_KEYS, "point", optional=frozenset({"figures"}))
    text = _text(body["text"], "point.text")
    found.update(_text_findings(text, view))
    cites = _list(body["cites"], "point.cites", MAX_HANDLES_PER_LINE)
    if any(type(item) is not str for item in cites):
        raise _malformed("point.cites holds handle ids")
    if not cites:
        found.add(DossierRefusal.UNGROUNDED_CLAIM)
    if len(set(cites)) != len(cites):
        found.add(DossierRefusal.DUPLICATE)
    if any(item not in view.visible_handles for item in cites):
        found.add(DossierRefusal.UNKNOWN_HANDLE)
    figures = _list(body.get("figures", []), "point.figures", MAX_FIGURES_PER_POINT)
    return AnalysisPoint(
        text,
        tuple(sorted(str(item) for item in cites)),
        tuple(_figure(item, view, found) for item in figures),
    )


def validate_analysis(
    raw: object,
    *,
    view: DossierView,
    request: AnalysisRequest,
    client: ClientClass,
) -> ClientAnalysis | AnalysisRefusal:
    """Accept `raw` as an advisory `ClientAnalysis` of `view`, or refuse it with every reason."""
    try:
        admit_request(request, view, client)
        body = _object(raw, _ANALYSIS_KEYS, "analysis")
        if type(body["schema_version"]) is not int or body["schema_version"] != (
            ANALYSIS_SCHEMA_VERSION
        ):
            raise _malformed("unsupported analysis schema_version")
        try:
            kind = parse_token(QuestionKind, body["question_kind"])
        except InvalidSciValueError as exc:
            raise _malformed(str(exc)) from exc
        found: set[DossierRefusal] = set()
        if body["view_digest"] != view.digest() or kind is not request.question_kind:
            found.add(DossierRefusal.SITUATION_MISMATCH)
        summary = _text(body["summary"], "summary")
        found.update(_text_findings(summary, view))
        points_raw = _list(body["points"], "points", MAX_ANALYSIS_POINTS)
        if not points_raw:
            found.add(DossierRefusal.UNGROUNDED_CLAIM)
        points = tuple(_point(item, view, found) for item in points_raw)
    except DossierRefusalError as exc:
        return AnalysisRefusal((exc.code,))
    if found:
        return AnalysisRefusal(tuple(sorted(found, key=lambda code: code.value)))
    return ClientAnalysis(
        client=client,
        view_digest=view.digest(),
        question_kind=kind,
        summary=summary,
        points=points,
    )
