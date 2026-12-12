"""Explainable selection between native and legacy classification (WP-PDI-11).

PDI-PLAT-22: "deterministic, explainable selection: valid evidence-backed native
classification may supplement or take precedence over legacy fallback; retain
independent legacy content classifications and conflicting values with
origin/method/coverage, select by validated current version and evidence
quality, not blindly 'newest' or concatenate summaries".

`select` is pure. Its inputs are already eligible for the *exact current scoped
version* of one item: the legacy ENRICHMENT fields only when the item's current
join is eligible (`project_document_current.enrichment_join` is set), the native
record only when it was built from the bytes a `verified` binding names at the
item's current eTag (the persistence checks both). It never reads a time:
nothing is chosen for being newer.

**Per field** (`CONTRACT_FIELDS`, the fields the read contract's enrichment
block already carries: `doc_type`, `csi_division`, `vendor`, `keywords`,
`summary`), every candidate gets an evidence quality, best first:

1. `content_rule` -- native, a lexical rule over staged passages, with exact refs;
2. `content_model` -- native, the local model, every value checked against the
   passages it was shown;
3. `legacy_content` -- the legacy producer's `content_llm` row (no passage refs);
4. `path_metadata` -- native, read from the item's own bound path;
5. `legacy_path_fallback` -- the legacy producer's `path_fallback` row.

The selected candidate is the best quality, then the higher confidence, then
the more evidence refs, then the value (so the choice is total and stable).
Every other candidate is retained in `competing` with its origin, method,
quality and whether it agrees (the same value, case-insensitively). The field is
`uncertainty = competing_values` when another candidate disagrees at the
selected quality, or when two content-read candidates (native rule, native
model, legacy `content_llm`) disagree on a single-valued field; a path-only
candidate that disagrees with a content-read one is retained but is not
uncertainty (content outranks a path). Multi-valued fields (`keywords`)
select one candidate's whole list (the legacy keyword string is split on `;`,
`,`, `|` or a line break, and lists are compared case-folded, as sets); lists
from different origins are never merged, and summaries are never
concatenated. A native path value read from another copy's path is not eligible
(`path_mismatch`). Values outside the contract fields (roles, identifiers,
observations) are never selected into the wire: they stay native, counted and
referenced (`native_only`).
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import IntEnum
from typing import Final

from my_pa.domain.project_documents.classification import (
    ClassifiedValue,
    Evidence,
    Field,
    Method,
)

__all__ = [
    "CONTRACT_FIELDS",
    "Candidate",
    "FieldSelection",
    "LegacyFields",
    "Quality",
    "Selection",
    "select",
]

#: The fields the read contract's enrichment block carries, in its order.
CONTRACT_FIELDS: Final = (
    Field.DOC_TYPE,
    Field.CSI_DIVISION,
    Field.VENDOR,
    Field.KEYWORD,
    Field.SUMMARY,
)
_WIRE_NAMES: Final = {
    Field.DOC_TYPE: "doc_type",
    Field.CSI_DIVISION: "csi_division",
    Field.VENDOR: "vendor",
    Field.KEYWORD: "keywords",
    Field.SUMMARY: "summary",
}
_MULTI: Final = frozenset({Field.KEYWORD})
_LEGACY_CONFIDENCE: Final = {"high": 0.8, "medium": 0.6, "low": 0.4}


class Quality(IntEnum):
    """Evidence quality, higher is better (module docstring)."""

    LEGACY_PATH_FALLBACK = 1
    PATH_METADATA = 2
    LEGACY_CONTENT = 3
    CONTENT_MODEL = 4
    CONTENT_RULE = 5

    @property
    def label(self) -> str:
        return self.name.lower()


@dataclass(frozen=True, slots=True)
class LegacyFields:
    """The eligible legacy ENRICHMENT fields of the item's current version."""

    method: str | None
    confidence: str | None
    doc_type: str | None
    csi_division: str | None
    vendor: str | None
    keywords: str | None
    summary: str | None


@dataclass(frozen=True, slots=True)
class Candidate:
    """One candidate value (or list) for one field."""

    origin: str
    method: str
    quality: Quality
    confidence: float | None
    values: tuple[str, ...]
    refs: tuple[Mapping[str, object], ...] = ()
    rule_id: str | None = None
    prompt_version: str | None = None
    model: str | None = None

    def key(self) -> tuple[int, float, int, tuple[str, ...]]:
        # Negated for `min`: best quality, higher confidence, more refs, then value.
        return (
            -int(self.quality),
            -(self.confidence or 0.0),
            -len(self.refs),
            tuple(value.casefold() for value in self.values),
        )

    def payload(self, selected: Candidate | None = None) -> dict[str, object]:
        body: dict[str, object] = {
            "origin": self.origin,
            "method": self.method,
            "evidence_quality": self.quality.label,
            "confidence": self.confidence,
            "value": list(self.values) if len(self.values) != 1 else self.values[0],
            "refs": [dict(ref) for ref in self.refs],
        }
        if self.rule_id is not None:
            body["rule_id"] = self.rule_id
        if self.prompt_version is not None:
            body["prompt_version"] = self.prompt_version
            body["model"] = self.model
        if selected is not None:
            body["agrees"] = _folded(self.values) == _folded(selected.values)
        return body


def _folded(values: Sequence[str]) -> tuple[str, ...]:
    """Values as compared: case-folded, trimmed, de-duplicated and ordered."""
    return tuple(sorted({value.casefold().strip() for value in values if value.strip()}))


#: The legacy producer writes its keywords as one delimited string.
_LEGACY_KEYWORD_SPLIT: Final = re.compile(r"[;,|\n]")


def _legacy_keywords(raw: str) -> tuple[str, ...]:
    """A legacy keyword string as the list it stands for (so agreement is comparable)."""
    parts = (part.strip() for part in _LEGACY_KEYWORD_SPLIT.split(raw))
    return tuple(dict.fromkeys(part for part in parts if part))


def _legacy(legacy: LegacyFields | None) -> dict[Field, Candidate]:
    if legacy is None:
        return {}
    if legacy.method == "content_llm":
        quality = Quality.LEGACY_CONTENT
    elif legacy.method == "path_fallback":
        quality = Quality.LEGACY_PATH_FALLBACK
    else:
        return {}
    confidence = _LEGACY_CONFIDENCE.get(legacy.confidence or "")
    found: dict[Field, Candidate] = {}
    for field_, raw in (
        (Field.DOC_TYPE, legacy.doc_type),
        (Field.CSI_DIVISION, legacy.csi_division),
        (Field.VENDOR, legacy.vendor),
        (Field.KEYWORD, legacy.keywords),
        (Field.SUMMARY, legacy.summary),
    ):
        value = (raw or "").strip()
        if not value or (field_ is Field.DOC_TYPE and value.lower() == "unknown"):
            continue
        if field_ is Field.SUMMARY and quality is Quality.LEGACY_PATH_FALLBACK:
            # A path fallback has read no content: its summary is not evidence.
            continue
        values = _legacy_keywords(value) if field_ is Field.KEYWORD else (value,)
        found[field_] = Candidate("legacy", str(legacy.method), quality, confidence, values)
    return found


def _quality(value: ClassifiedValue) -> Quality:
    if value.method is Method.LEXICAL_RULE:
        return Quality.CONTENT_RULE
    if value.method is Method.LOCAL_MODEL:
        return Quality.CONTENT_MODEL
    return Quality.PATH_METADATA


def _native(
    values: Sequence[ClassifiedValue], bound_path: str | None, skipped: Counter[str]
) -> dict[Field, list[Candidate]]:
    found: dict[Field, list[Candidate]] = {}
    multi: dict[tuple[Field, Method], list[ClassifiedValue]] = {}
    for value in values:
        if value.field not in _WIRE_NAMES:
            skipped["native_only"] += 1
            continue
        if value.method is Method.PATH_METADATA and any(
            ref.path != bound_path for ref in value.evidence
        ):
            skipped["path_mismatch"] += 1
            continue
        if value.field in _MULTI:
            multi.setdefault((value.field, value.method), []).append(value)
            continue
        found.setdefault(value.field, []).append(_one(value, (value.value,), value.evidence))
    for (field_, _), group in sorted(multi.items(), key=lambda item: item[0][1].value):
        group = sorted(group, key=lambda v: (-v.confidence, v.value))
        refs = tuple(ref for value in group for ref in value.evidence)[:12]
        best = group[0]
        found.setdefault(field_, []).append(
            _one(best, tuple(value.value for value in group), refs, confidence=best.confidence)
        )
    return found


def _one(
    value: ClassifiedValue,
    values: tuple[str, ...],
    refs: Sequence[Evidence],
    *,
    confidence: float | None = None,
) -> Candidate:
    return Candidate(
        origin="native",
        method=value.method.value,
        quality=_quality(value),
        confidence=value.confidence if confidence is None else confidence,
        values=values,
        refs=tuple(ref.to_json() for ref in refs),
        rule_id=value.rule_id,
        prompt_version=value.prompt_version,
        model=value.model,
    )


@dataclass(frozen=True, slots=True)
class FieldSelection:
    """One field's selected candidate, its uncertainty and every other candidate."""

    selected: dict[str, object]
    uncertainty: str | None
    competing: list[dict[str, object]]


@dataclass(frozen=True, slots=True)
class Selection:
    """Per wire field: the selected candidate, uncertainty and competitors (or `None`)."""

    fields: Mapping[str, FieldSelection | None]
    #: Native values not considered, by closed reason (`native_only`, `path_mismatch`).
    not_selected: Mapping[str, int]


def select(
    *,
    legacy: LegacyFields | None,
    native: Sequence[ClassifiedValue] | None,
    bound_path: str | None,
) -> Selection:
    """The selected value per contract field, its origin and the competing candidates."""
    skipped: Counter[str] = Counter()
    natives = _native(native or (), bound_path, skipped)
    legacies = _legacy(legacy)
    fields: dict[str, FieldSelection | None] = {}
    for field_ in CONTRACT_FIELDS:
        candidates = [*natives.get(field_, ()), *([legacies[field_]] if field_ in legacies else [])]
        if not candidates:
            fields[_WIRE_NAMES[field_]] = None
            continue
        ordered = sorted(candidates, key=Candidate.key)
        chosen = ordered[0]
        rivals = [
            candidate
            for candidate in ordered[1:]
            if _folded(candidate.values) != _folded(chosen.values)
            and (
                candidate.quality == chosen.quality
                or (
                    field_ not in _MULTI
                    and min(candidate.quality, chosen.quality) >= Quality.LEGACY_CONTENT
                )
            )
        ]
        fields[_WIRE_NAMES[field_]] = FieldSelection(
            selected=chosen.payload(),
            uncertainty="competing_values" if rivals else None,
            competing=[candidate.payload(chosen) for candidate in ordered[1:]],
        )
    return Selection(fields, dict(sorted(skipped.items())))
