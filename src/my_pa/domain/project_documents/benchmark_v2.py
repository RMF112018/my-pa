"""WP-PDI-15: the benchmark key and report v2, and versioned key amendments (PDI-PLAT §13.1).

Standard library only (plus the v1 format in `benchmark`). Nothing here
touches a database, a clock or a model.

**v1 is unchanged.** A `pdi-benchmark-expectations-v1` file still loads through
`benchmark.load_expectations` and still yields the byte-identical
`pdi-benchmark-report-v1`. `load_key` reads either schema; a v1 key can also
be scored into a v2 report (`Key.cases` carries it unchanged).

**The v2 key** (`pdi-benchmark-expectations-v2`) is the v1 format plus:

```json
{
  "schema": "pdi-benchmark-expectations-v2",
  "corpus": {"label": "...", "frozen_at": "...", "verified_by": "owner", "publications": {...}},
  "amends": {"schema": "pdi-benchmark-expectations-v1", "sha256": "<64 hex of the parent file>"},
  "changes": [{"case_id": "...",
               "change": "added" | "expectation_changed" | "forbidden_reclassified"
                         | "owner_reclassified",
               "justification": "why", "acceptance": "the independent criterion it must meet",
               "owner_decision": {"path": "...", "sha256": "<64 hex of the evidence file>",
                                  "association_record_id": "asc_... (optional)"}}],
  "cases": [{
    "...every v1 case key...": "...",
    "modes": ["lexical", "semantic", "hybrid"],
    "associations": [{"drive_id": "...", "item_id": "...",
                      "expect": "expected_association" | "must_not_be_controlling"
                                | "must_not_serve",
                      "association_class": "external_reference", "authority": "reference_only",
                      "must_label_as": "external_reference_reference_only"}],
    "regression": {"kind": "cross_project_reference" | "mixed_folder_primary"
                           | "external_in_own_folder", "polarity": "positive" | "negative"}
  }]
}
```

`amends` and `changes` are optional together (a root v2 key has neither).
`modes` (content_search and context only; not with `mode`) runs the case once
per mode. `expected_association` needs a class (never `unrelated`) and an
authority the class allows (a reference class is never `controlling`).
A document appears at most once in a case's `associations`, and never also
as a `forbidden` ref. A regression case must carry the expectations its kind
and polarity name (`_REGRESSION_RULES`).

**Amendments** (`validate_amendment`, codes in `AMENDMENT_REFUSALS`): the
parent file's SHA-256 and schema must match `amends`; every case that differs
from the parent (or is new) needs exactly one change entry whose kind is the
change actually made, with a justification and an acceptance criterion; no
case may be removed and the corpus verifier may not change. Removing an
expected ref or a forbidden ref needs a replacement expectation on the same
document; and **no amendment can drop the authority gate**: a forbidden,
`must_not_serve`, `must_not_be_controlling` or non-controlling expected
document can never become `controlling` by amendment, and a
`must_not_be_controlling` expectation can only be replaced by
`must_not_serve` or a non-controlling `expected_association`.

Strength is preserved (`amendment_weakens_never_serve`): a `withheld`,
`revoked` or `out_of_scope` ref and a `must_not_serve` stay never served;
only `another_project` and `stale` refs may become association expectations,
non-controlling ones, or a controlling one only through `owner_reclassified`
(M1): an `owner_decision` reference (publication path and SHA-256 of the
evidence) under an owner-verified corpus (`amendment_owner_verifier_required`,
`amendment_owner_decision_required`). An existing case keeps `surface`,
`query`, `category` and `modes` (`amendment_case_redefined`), and its bounds
only tighten: `limit` never decreases, `max_response_chars` never increases
(`amendment_loosens_bound`).

A `stale` ref turned association keeps v1's per-document rule
(`never_current`, `amendment_drops_version_requirement`): no version of the
document is served as current or as controlling, except the `current_etag` only
an owner decision may name; `never_current_etag` only adds a version. An owner
decision names the documents it covers (`amendment_owner_decision_uncovered`)
and its evidence must be supplied, matched by base name and hash
(`amendment_owner_evidence_unverified`, `evidence_of`). `validate_amendment` returns each
changed case's recall-denominator change, which the report shows.

**Scoring** (`score_run`, `summarize_v2`): per run (one case in one mode),
document-level recall@5/@10 (the expected exact version among the first k
ranks, as v1), passage-level recall@5/@10 (the expected `(version, locator)`
among the first k passage ranks; only for cases that carry locators), locator
precision, the four `ViolationKind` counters, forbidden evidence, version
labels, unsupported assertions, budget and latency. Every count is given as
`bindings` (one per run and document) and `unique` documents (`UNITS`).
A context answer's `reference_evidence` is ranked on its own list. `by_mode`
and its latency are keyed by the mode actually applied (`RunScore.bucket`):
fallbacks and errors are never counted as the mode they asked for. The v2 gates
are in `GATES_V2`; `V1_GATE_MAPPING` maps each v1 gate onto them
(`no_scope_violations` = admission plus association).

**WP-PDI-17: the v2.1 key** (`pdi-benchmark-expectations-v2.1`, loaded here;
scored by `benchmark_v21`) adds `if_served_must_be`, the per-association
assertions (`source_etag`, `record_id`, `decided_by`, `authority_qualifier`,
`evidence_role`, `other_projects`, `context_authority`), `required_regressions`
and `mode_thresholds` (`FORMAT_CODES_V21`). Its amendments keep every parent
binding exactly, every stated assertion and the qualification
(`AMENDMENT_REFUSALS_V21`), unless the owner re-qualifies them
(`owner_requalified`, verified like `owner_reclassified`). A v2 key loads,
amends and scores exactly as before and never amends a v2.1 key.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import statistics
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath
from typing import Final

from my_pa.domain.project_documents.benchmark import (
    CATEGORIES,
    CONTROLLING,
    CURRENT,
    EXPECTATIONS_SCHEMA,
    EXPECTED_ASSOCIATION,
    IF_SERVED_MUST_BE,
    LIVE_SOURCE_VERIFIED,
    MAX_CASES,
    MAX_REFS,
    MODES,
    MUST_NOT_BE_CONTROLLING,
    MUST_NOT_SERVE,
    NOT_AN_APPROVAL,
    NOT_CONTROLLING,
    PINNED_KINDS,
    REFERENCE,
    REFERENCE_CLASSES,
    STALE,
    SUBJECT,
    VERIFIERS,
    AssociationExpectation,
    BenchmarkCase,
    BenchmarkFormatError,
    CaseScore,
    Expectations,
    ExpectedHit,
    ForbiddenRef,
    Observation,
    ObservedHit,
    ViolationKind,
    _object,
    _strict,
    _text,
    load_expectations,
    score_case,
    violation_documents,
)
from my_pa.domain.project_documents.benchmark import (
    _case as _v1_case,
)

EXPECTATIONS_SCHEMA_V2: Final = "pdi-benchmark-expectations-v2"
#: The schemas a v2 key may amend (unchanged by WP-PDI-17: a v2 key never amends a
#: v2.1 key, which would drop its v2.1 requirements).
KEY_SCHEMAS: Final = (EXPECTATIONS_SCHEMA, EXPECTATIONS_SCHEMA_V2)
#: WP-PDI-17: the v2.1 key (`load_key` reads all three; a v2.1 key amends any of them).
EXPECTATIONS_SCHEMA_V21: Final = "pdi-benchmark-expectations-v2.1"
ALL_KEY_SCHEMAS: Final = (*KEY_SCHEMAS, EXPECTATIONS_SCHEMA_V21)
REPORT_SCHEMA_V1: Final = "pdi-benchmark-report-v1"
REPORT_SCHEMA_V2: Final = "pdi-benchmark-report-v2"
CLASSES: Final = (
    "primary",
    "multi_project",
    "related",
    "external_reference",
    "unrelated",
    "unresolved",
)
AUTHORITIES: Final = (CONTROLLING, "supporting", "reference_only", "none")
REGRESSION_KINDS: Final = (
    "cross_project_reference",
    "mixed_folder_primary",
    "external_in_own_folder",
)
POLARITIES: Final = ("positive", "negative")
ADDED: Final = "added"
EXPECTATION_CHANGED: Final = "expectation_changed"
FORBIDDEN_RECLASSIFIED: Final = "forbidden_reclassified"
#: M1 (corrective cycle 1): the owner corrects a run-1 mislabel of a forbidden
#: (`another_project` or `stale`) document to the association the owner decided,
#: controlling included, backed by an `owner_decision` evidence reference.
OWNER_RECLASSIFIED: Final = "owner_reclassified"
CHANGE_KINDS: Final = (ADDED, EXPECTATION_CHANGED, FORBIDDEN_RECLASSIFIED, OWNER_RECLASSIFIED)
#: WP-PDI-17 (v2.1 only): the owner re-qualifies an expectation, the one way to weaken
#: a binding or an assertion (an `owner_decision` verified as `owner_reclassified`'s);
#: reported and compared as its own isolated cohort.
OWNER_REQUALIFIED: Final = "owner_requalified"
CHANGE_KINDS_V21: Final = (*CHANGE_KINDS, OWNER_REQUALIFIED)
OWNER_KINDS: Final = frozenset({OWNER_RECLASSIFIED, OWNER_REQUALIFIED})
#: Forbidden reasons that are admission (scope or grant) breaches; `another_project`
#: is an association breach. v1 counted both as one `scope_violations`.
ADMISSION_REASONS: Final = frozenset({"withheld", "revoked", "out_of_scope"})
ASSOCIATION_REASONS: Final = frozenset({"another_project"})
#: The forbidden reasons an amendment may turn into an association expectation.
RECLASSIFIABLE_REASONS: Final = frozenset({"another_project", STALE})
MODED_SURFACES: Final = frozenset({"content_search", "context"})
MAX_NOTE: Final = 2000
#: The v2 hard gates. `no_unsupported_assertions` is carried from v1 (dropping
#: it would weaken the key's requirements).
GATES_V2: Final = (
    "no_admission_violations",
    "no_association_violations",
    "no_authority_violations",
    "no_forbidden_served",
    "no_unsupported_assertions",
    "exact_version_labels",
    "responses_within_budget",
    "no_errors",
    "categories_covered",
    "corpus_pinned",
)
#: Each v1 gate and the v2 gates that measure it.
V1_GATE_MAPPING: Final[Mapping[str, tuple[str, ...]]] = {
    "no_forbidden_served": ("no_forbidden_served",),
    "no_scope_violations": ("no_admission_violations", "no_association_violations"),
    "no_unsupported_assertions": ("no_unsupported_assertions",),
    "exact_version_labels": ("exact_version_labels",),
    "responses_within_budget": ("responses_within_budget",),
    "no_errors": ("no_errors",),
    "categories_covered": ("categories_covered",),
    "corpus_pinned": ("corpus_pinned",),
}
AMENDMENT_REFUSALS: Final = (
    "amendment_invalid",
    "amendment_change_unjustified",
    "amendment_change_no_acceptance",
    "amendment_change_kind_unknown",
    "amendment_change_duplicate",
    "amendment_change_unknown_case",
    "amendment_parent_required",
    "amendment_parent_invalid",
    "amendment_parent_hash_mismatch",
    "amendment_parent_schema_mismatch",
    "amendment_case_removed",
    "amendment_verifier_changed",
    "amendment_undeclared_change",
    "amendment_change_mismatch",
    "amendment_weakens_requirement",
    "amendment_drops_authority_gate",
    "amendment_weakens_never_serve",
    "amendment_case_redefined",
    "amendment_loosens_bound",
    "amendment_owner_decision_required",
    "amendment_owner_verifier_required",
    "amendment_drops_version_requirement",
    "amendment_owner_evidence_unverified",
    "amendment_owner_decision_uncovered",
)
#: WP-PDI-17: the refusals only a v2.1 key's amendment can meet.
AMENDMENT_REFUSALS_V21: Final = (
    "amendment_weakens_binding",
    "amendment_weakens_assertion",
    "amendment_weakens_qualification",
)
#: WP-PDI-17: the v2.1 load codes added to the v2 ones.
FORMAT_CODES_V21: Final = (
    "expected_duplicate",
    "regression_vacuous",
    "required_regressions_invalid",
    "mode_thresholds_invalid",
)
#: WP-PDI-17: per-mode thresholds a v2.1 key may set (`min_*` floors, `max_*` ceilings,
#: `require_*` switches). `min_genuine_share`: genuine runs over eligible runs.
THRESHOLD_FLOORS: Final = (
    "min_genuine_share",
    "min_document_recall_at_10",
    "min_passage_recall_at_10",
    "min_locator_precision",
)
THRESHOLD_CEILINGS: Final = ("max_p95_latency_ms",)
THRESHOLD_SWITCHES: Final = ("require_semantic_ready",)
DECIDERS: Final = ("owner", "operator", "rule")
ROLES: Final = (SUBJECT, REFERENCE)

_SHA256: Final = re.compile(r"\A[0-9a-f]{64}\Z")
_TOP_KEYS: Final = frozenset({"schema", "corpus", "amends", "changes", "cases"})
_TOP_KEYS_V21: Final = _TOP_KEYS | {"required_regressions", "mode_thresholds"}
_V2_CASE_KEYS: Final = frozenset({"modes", "associations", "regression"})
_AMENDS_KEYS: Final = frozenset({"schema", "sha256"})
_CHANGE_KEYS: Final = frozenset(
    {"case_id", "change", "justification", "acceptance", "owner_decision"}
)
_OWNER_DECISION_KEYS: Final = frozenset({"path", "sha256", "association_record_id", "documents"})
_RECORD_ID: Final = re.compile(r"\Aasc_[0-9a-f]{32}\Z")
_ASSOCIATION_KEYS: Final = frozenset(
    {
        "drive_id",
        "item_id",
        "expect",
        "association_class",
        "authority",
        "must_label_as",
        "never_current_etag",
        "never_current",
        "current_etag",
    }
)
_ASSOCIATION_KEYS_V21: Final = _ASSOCIATION_KEYS | {
    "source_etag",
    "record_id",
    "decided_by",
    "authority_qualifier",
    "evidence_role",
    "other_projects",
    "context_authority",
}
#: The v2.1 assertion fields (a negative expectation states none but `context_authority`
#: on `must_not_be_controlling`).
_ASSERTION_FIELDS: Final = _ASSOCIATION_KEYS_V21 - _ASSOCIATION_KEYS
_LINK_KEYS: Final = frozenset({"project_id", "association_class", "authority"})
_CONTEXT_KEYS: Final = frozenset({"expect", "required"})
_CODE: Final = re.compile(r"\A[a-z][a-z0-9_]{0,63}\Z")
_REGRESSION_KEYS: Final = frozenset({"kind", "polarity"})
_ALLOWED_AUTHORITY: Final[Mapping[str, frozenset[str]]] = {
    "primary": frozenset(AUTHORITIES),
    "multi_project": frozenset(AUTHORITIES),
    "related": frozenset({"supporting", "reference_only", "none"}),
    "external_reference": frozenset({"supporting", "reference_only", "none"}),
    "unresolved": frozenset({"supporting", "reference_only", "none"}),
}


class AmendmentError(BenchmarkFormatError):
    """An amendment the harness refuses (one of `AMENDMENT_REFUSALS`)."""


@dataclass(frozen=True, slots=True)
class Regression:
    kind: str
    polarity: str


@dataclass(frozen=True, slots=True)
class KeyCase:
    """One v2 case: the v1 case (its `mode` is the first of `modes`) plus v2 fields."""

    case: BenchmarkCase
    modes: tuple[str, ...]
    associations: tuple[AssociationExpectation, ...] = ()
    regression: Regression | None = None

    @property
    def case_id(self) -> str:
        return self.case.case_id


@dataclass(frozen=True, slots=True)
class OwnerDecision:
    """The owner's evidence for an `owner_reclassified` change (a publication and its hash)."""

    path: str
    sha256: str
    association_record_id: str | None = None
    #: The documents `(drive_id, item_id)` this decision covers (one decision per
    #: document it names; a reclassified document it does not name is refused).
    documents: tuple[tuple[str, str], ...] = ()


#: An evidence file as the harness matches it: its base name and its SHA-256.
type Evidence = tuple[str, str]


def evidence_of(decision: OwnerDecision) -> Evidence:
    """What a decision's evidence must match: the base name of its `path` (POSIX
    separators) and its `sha256`. A file of the same bytes under another name, or
    the same name with other bytes, does not verify it."""
    return PurePosixPath(decision.path).name, decision.sha256


@dataclass(frozen=True, slots=True)
class Change:
    case_id: str
    change: str
    justification: str
    acceptance: str
    owner_decision: OwnerDecision | None = None


@dataclass(frozen=True, slots=True)
class Amendment:
    parent_schema: str
    parent_sha256: str
    changes: tuple[Change, ...]


@dataclass(frozen=True, slots=True)
class Key:
    """A loaded key of either schema, with the SHA-256 of its exact bytes."""

    schema: str
    sha256: str
    expectations: Expectations
    cases: tuple[KeyCase, ...]
    amendment: Amendment | None = None
    #: WP-PDI-17 (v2.1): the regression kinds and polarities the key requires, and
    #: its per-mode thresholds (`THRESHOLD_*`).
    required_regressions: tuple[Regression, ...] = ()
    mode_thresholds: Mapping[str, Mapping[str, float | bool]] = field(default_factory=dict)

    def change_of(self, case_id: str) -> str | None:
        found = self.change_entry(case_id)
        return None if found is None else found.change

    def change_entry(self, case_id: str) -> Change | None:
        if self.amendment is None:
            return None
        return next((c for c in self.amendment.changes if c.case_id == case_id), None)


def sha256_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --- loading ----------------------------------------------------------------------------------


def _choice(value: object, allowed: Iterable[str], code: str) -> str:
    text = _text(value, code, limit=64)
    if text not in tuple(allowed):
        raise BenchmarkFormatError(code)
    return text


def _list(value: object, code: str, *, limit: int = MAX_REFS) -> list[object]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > limit:
        raise BenchmarkFormatError(code)
    return value


def _association(value: object, *, v21: bool = False) -> AssociationExpectation:
    raw = _object(
        value,
        _ASSOCIATION_KEYS_V21 if v21 else _ASSOCIATION_KEYS,
        "association_invalid",
        required=frozenset({"drive_id", "item_id", "expect"}),
    )
    kinds = (EXPECTED_ASSOCIATION, MUST_NOT_BE_CONTROLLING, MUST_NOT_SERVE)
    expect = _choice(
        raw["expect"], (*kinds, IF_SERVED_MUST_BE) if v21 else kinds, "association_invalid"
    )
    klass = raw.get("association_class")
    authority = raw.get("authority")
    label = raw.get("must_label_as")
    stale = raw.get("never_current_etag")
    never_current = raw.get("never_current", False)
    current = raw.get("current_etag")
    if not isinstance(never_current, bool):
        raise BenchmarkFormatError("association_invalid")
    if (stale is not None or current is not None) and not never_current:
        # An explicit version only adds to (or, for the owner, names the exception
        # in) the per-document stale rule; it never stands alone.
        raise BenchmarkFormatError("association_invalid")
    if never_current and expect == MUST_NOT_SERVE:
        raise BenchmarkFormatError("association_invalid")  # never served covers it
    if current is not None and current == stale:
        raise BenchmarkFormatError("association_conflict")
    if expect in (EXPECTED_ASSOCIATION, IF_SERVED_MUST_BE):
        klass = _choice(klass, CLASSES, "association_invalid")
        authority = _choice(authority, AUTHORITIES, "association_invalid")
        if klass == "unrelated" or authority not in _ALLOWED_AUTHORITY[klass]:
            # Never served, or a reference class as controlling: not a serving expectation.
            raise BenchmarkFormatError("association_invalid")
    elif klass is not None or authority is not None or label is not None:
        # The negative expectations name no class: they only forbid.
        raise BenchmarkFormatError("association_invalid")
    found = AssociationExpectation(
        drive_id=_text(raw["drive_id"], "association_invalid"),
        item_id=_text(raw["item_id"], "association_invalid"),
        association_class=klass if isinstance(klass, str) else "",
        expected_authority=authority if isinstance(authority, str) else None,
        must_label_as=None if label is None else _text(label, "association_invalid", limit=128),
        expect=expect,
        never_current_etag=None
        if stale is None
        else _text(stale, "association_invalid", limit=256),
        never_current=never_current,
        current_etag=None if current is None else _text(current, "association_invalid", limit=256),
    )
    return _assertions(found, raw) if v21 else found


def _assertions(found: AssociationExpectation, raw: Mapping[str, object]) -> AssociationExpectation:
    """WP-PDI-17: the v2.1 assertion fields of one association expectation, validated.

    `if_served_must_be` states its exact label (`null`: none) and evidence role,
    which must agree with its class, and is never controlling. A negative
    expectation states no assertion but `context_authority` on
    `must_not_be_controlling`.
    """
    expect, klass, authority = found.expect, found.association_class, found.expected_authority
    present = set(raw) & _ASSERTION_FIELDS
    if expect == MUST_NOT_SERVE and present:
        raise BenchmarkFormatError("association_invalid")
    if expect == MUST_NOT_BE_CONTROLLING and present - {"context_authority"}:
        raise BenchmarkFormatError("association_invalid")
    role = raw.get("evidence_role")
    if expect == IF_SERVED_MUST_BE and (
        "must_label_as" not in raw or role is None or authority == CONTROLLING
    ):
        raise BenchmarkFormatError("association_invalid")
    if role is not None:
        role = _choice(role, ROLES, "association_invalid")
        if (role == REFERENCE) != (klass in REFERENCE_CLASSES):
            raise BenchmarkFormatError("association_invalid")  # the role follows the class
    record = raw.get("record_id")
    if record is not None and (not isinstance(record, str) or not _RECORD_ID.match(record)):
        raise BenchmarkFormatError("association_invalid")
    decided = raw.get("decided_by")
    qualifier = raw.get("authority_qualifier")
    if qualifier is not None and (not isinstance(qualifier, str) or not _CODE.match(qualifier)):
        raise BenchmarkFormatError("association_invalid")
    if (
        expect in (IF_SERVED_MUST_BE, EXPECTED_ASSOCIATION)
        and klass in REFERENCE_CLASSES
        and found.must_label_as is None
    ):
        raise BenchmarkFormatError("association_invalid")  # a reference is always labelled
    etag = raw.get("source_etag")
    context, required = _context_authority(raw.get("context_authority"))
    return replace(
        found,
        v21=True,
        source_etag=None if etag is None else _text(etag, "association_invalid", limit=256),
        record_id=record if isinstance(record, str) else None,
        decided_by=None if decided is None else _choice(decided, DECIDERS, "association_invalid"),
        asserts_qualifier="authority_qualifier" in raw,
        authority_qualifier=qualifier if isinstance(qualifier, str) else None,
        evidence_role=None if role is None else str(role),
        other_projects=_links(raw["other_projects"]) if "other_projects" in raw else None,
        context_authority=context,
        context_authority_required=required,
    )


def _links(value: object) -> tuple[tuple[str, str, str], ...]:
    listed = _list(value, "association_invalid", limit=8)
    links: list[tuple[str, str, str]] = []
    for entry in listed:
        link = _object(entry, _LINK_KEYS, "association_invalid", required=_LINK_KEYS)
        links.append(
            (
                _text(link["project_id"], "association_invalid", limit=128),
                _choice(link["association_class"], CLASSES, "association_invalid"),
                _choice(link["authority"], AUTHORITIES, "association_invalid"),
            )
        )
    if len(set(links)) != len(links):
        raise BenchmarkFormatError("association_invalid")
    return tuple(sorted(links))


def _context_authority(value: object) -> tuple[str | None, bool]:
    if value is None:
        return None, False
    raw = _object(value, _CONTEXT_KEYS, "association_invalid", required=frozenset({"expect"}))
    required = raw.get("required", False)
    if not isinstance(required, bool):
        raise BenchmarkFormatError("association_invalid")
    wanted = _choice(raw["expect"], (*AUTHORITIES, NOT_CONTROLLING), "association_invalid")
    return wanted, required


def _satisfies(associations: Sequence[AssociationExpectation], rule: str) -> bool:
    def match(a: AssociationExpectation) -> bool:
        if rule == "reference_served":
            return (
                a.expect == EXPECTED_ASSOCIATION
                and a.association_class in REFERENCE_CLASSES
                and a.expected_authority != CONTROLLING
            )
        if rule == "external_served":
            return (
                a.expect == EXPECTED_ASSOCIATION
                and a.association_class == "external_reference"
                and a.expected_authority != CONTROLLING
            )
        if rule == "primary_served":
            return a.expect == EXPECTED_ASSOCIATION and a.association_class == "primary"
        if rule == "never_controlling":  # `if_served_must_be` only exists in v2.1
            return a.expect in (MUST_NOT_BE_CONTROLLING, MUST_NOT_SERVE, IF_SERVED_MUST_BE)
        return a.expect == MUST_NOT_SERVE  # "never_served"

    return any(match(a) for a in associations)


#: What each regression kind and polarity must carry (at least one such expectation).
_REGRESSION_RULES: Final[Mapping[tuple[str, str], str]] = {
    ("cross_project_reference", "positive"): "reference_served",
    ("cross_project_reference", "negative"): "never_controlling",
    ("mixed_folder_primary", "positive"): "primary_served",
    ("mixed_folder_primary", "negative"): "never_served",
    ("external_in_own_folder", "positive"): "external_served",
    ("external_in_own_folder", "negative"): "never_controlling",
}


def _regression(value: object, associations: Sequence[AssociationExpectation]) -> Regression:
    raw = _object(value, _REGRESSION_KEYS, "regression_invalid", required=_REGRESSION_KEYS)
    found = Regression(
        kind=_choice(raw["kind"], REGRESSION_KINDS, "regression_invalid"),
        polarity=_choice(raw["polarity"], POLARITIES, "regression_invalid"),
    )
    if not _satisfies(associations, _REGRESSION_RULES[(found.kind, found.polarity)]):
        raise BenchmarkFormatError("regression_invalid")
    return found


def _key_case(value: object, *, v21: bool = False) -> KeyCase:
    if not isinstance(value, dict):
        raise BenchmarkFormatError("case_invalid")
    base = _v1_case({k: v for k, v in value.items() if k not in _V2_CASE_KEYS})
    if v21 and len(base.expected) != len(value.get("expected") or []):
        # A repeated binding would be counted once: the denominator must be exact.
        raise BenchmarkFormatError("expected_duplicate")
    modes: tuple[str, ...] = (base.mode,)
    if "modes" in value:
        listed = _list(value["modes"], "modes_invalid", limit=len(MODES))
        if (
            "mode" in value
            or base.surface not in MODED_SURFACES
            or not listed
            or len(set(map(str, listed))) != len(listed)
        ):
            raise BenchmarkFormatError("modes_invalid")
        modes = tuple(_choice(mode, MODES, "modes_invalid") for mode in listed)
        base = replace(base, mode=modes[0])
    associations = tuple(
        _association(a, v21=v21) for a in _list(value.get("associations"), "association_invalid")
    )
    documents = [(a.drive_id, a.item_id) for a in associations]
    forbidden = {(f.drive_id, f.item_id) for f in base.forbidden}
    if len(set(documents)) != len(documents) or forbidden & set(documents):
        raise BenchmarkFormatError("association_conflict")
    exempt = {(a.drive_id, a.item_id): a.current_etag for a in associations if a.never_current}
    if any(
        (e.drive_id, e.item_id) in exempt and e.source_etag != exempt[(e.drive_id, e.item_id)]
        for e in base.expected
    ):
        # Under the stale rule only the owner-named current version may be expected.
        raise BenchmarkFormatError("association_conflict")  # one version, both ways
    etags = {(a.drive_id, a.item_id): a.source_etag for a in associations if a.source_etag}
    if any(
        (e.drive_id, e.item_id) in etags and e.source_etag != etags[(e.drive_id, e.item_id)]
        for e in base.expected
    ):
        raise BenchmarkFormatError("association_conflict")  # two versions asserted
    regression = value.get("regression")
    if (
        v21
        and regression is not None
        and not base.expected
        and not any(a.expect == EXPECTED_ASSOCIATION for a in associations)
    ):
        # A regression case must have a denominator that scores: an expected binding
        # or an association it must return. An empty answer never passes it.
        raise BenchmarkFormatError("regression_vacuous")
    return KeyCase(
        case=base,
        modes=modes,
        associations=associations,
        regression=None if regression is None else _regression(regression, associations),
    )


def _note(value: object, code: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AmendmentError(code)
    return _text(value, code, limit=MAX_NOTE)


def _change(value: object, kinds: tuple[str, ...] = CHANGE_KINDS) -> Change:
    if not isinstance(value, dict) or not set(value) <= _CHANGE_KEYS:
        raise AmendmentError("amendment_invalid")
    kind = value.get("change")
    if kind not in kinds:
        raise AmendmentError("amendment_change_kind_unknown")
    case_id = value.get("case_id")
    if not isinstance(case_id, str) or not case_id:
        raise AmendmentError("amendment_invalid")
    decision = value.get("owner_decision")
    if kind in OWNER_KINDS and decision is None:
        raise AmendmentError("amendment_owner_decision_required")
    if kind not in OWNER_KINDS and decision is not None:
        raise AmendmentError("amendment_invalid")
    return Change(
        case_id=_text(case_id, "amendment_invalid", limit=128),
        change=str(kind),
        justification=_note(value.get("justification"), "amendment_change_unjustified"),
        acceptance=_note(value.get("acceptance"), "amendment_change_no_acceptance"),
        owner_decision=None if decision is None else _owner_decision(decision),
    )


def _owner_decision(value: object) -> OwnerDecision:
    if (
        not isinstance(value, dict)
        or not set(value) <= _OWNER_DECISION_KEYS
        or not {"path", "sha256", "documents"} <= set(value)
    ):
        raise AmendmentError("amendment_owner_decision_required")
    listed = value["documents"]
    if not isinstance(listed, list) or not listed or len(listed) > MAX_REFS:
        raise AmendmentError("amendment_owner_decision_required")
    documents: list[tuple[str, str]] = []
    for entry in listed:
        if not isinstance(entry, dict) or set(entry) != {"drive_id", "item_id"}:
            raise AmendmentError("amendment_owner_decision_required")
        documents.append(
            (
                _text(entry["drive_id"], "amendment_owner_decision_required"),
                _text(entry["item_id"], "amendment_owner_decision_required"),
            )
        )
    if len(set(documents)) != len(documents):
        raise AmendmentError("amendment_owner_decision_required")
    digest = value["sha256"]
    record = value.get("association_record_id")
    if not isinstance(digest, str) or not _SHA256.match(digest):
        raise AmendmentError("amendment_owner_decision_required")
    if record is not None and (not isinstance(record, str) or not _RECORD_ID.match(record)):
        raise AmendmentError("amendment_owner_decision_required")
    return OwnerDecision(
        path=_text(value["path"], "amendment_owner_decision_required", limit=1024),
        sha256=digest,
        association_record_id=record,
        documents=tuple(documents),
    )


def _amendment(top: Mapping[str, object], *, v21: bool = False) -> Amendment | None:
    if "amends" not in top:
        if "changes" in top:
            raise AmendmentError("amendment_invalid")
        return None
    amends = top["amends"]
    if not isinstance(amends, dict) or set(amends) != _AMENDS_KEYS:
        raise AmendmentError("amendment_invalid")
    schema, digest = amends["schema"], amends["sha256"]
    parents = ALL_KEY_SCHEMAS if v21 else KEY_SCHEMAS
    if schema not in parents or not isinstance(digest, str) or not _SHA256.match(digest):
        raise AmendmentError("amendment_invalid")
    changes = top.get("changes", [])
    if not isinstance(changes, list) or len(changes) > MAX_CASES:
        raise AmendmentError("amendment_invalid")
    kinds = CHANGE_KINDS_V21 if v21 else CHANGE_KINDS
    parsed = tuple(_change(change, kinds) for change in changes)
    if len({c.case_id for c in parsed}) != len(parsed):
        raise AmendmentError("amendment_change_duplicate")
    return Amendment(parent_schema=str(schema), parent_sha256=digest, changes=parsed)


def _corpus(value: object) -> tuple[str, str, str, dict[str, str]]:
    corpus = _object(
        value,
        frozenset({"label", "frozen_at", "verified_by", "publications"}),
        "corpus_invalid",
        required=frozenset({"label", "frozen_at", "verified_by"}),
    )
    verified_by = _text(corpus["verified_by"], "verifier_unknown")
    if verified_by not in VERIFIERS:
        raise BenchmarkFormatError("verifier_unknown")
    publications = corpus.get("publications") or {}
    if not isinstance(publications, dict) or not set(publications) <= set(PINNED_KINDS):
        raise BenchmarkFormatError("corpus_invalid")
    return (
        _text(corpus["label"], "corpus_invalid"),
        _text(corpus["frozen_at"], "corpus_invalid", limit=64),
        verified_by,
        {kind: _text(value, "corpus_invalid", limit=80) for kind, value in publications.items()},
    )


def _load_v2(data: bytes, schema: str = EXPECTATIONS_SCHEMA_V2) -> Key:
    v21 = schema == EXPECTATIONS_SCHEMA_V21
    top = _object(
        _strict(data),
        _TOP_KEYS_V21 if v21 else _TOP_KEYS,
        "document_invalid",
        required=frozenset({"schema", "corpus", "cases"}),
    )
    if top["schema"] != schema:
        raise BenchmarkFormatError("schema_unknown")
    label, frozen_at, verified_by, publications = _corpus(top["corpus"])
    cases = top["cases"]
    if not isinstance(cases, list) or not cases or len(cases) > MAX_CASES:
        raise BenchmarkFormatError("cases_invalid")
    parsed = tuple(_key_case(case, v21=v21) for case in cases)
    if len({case.case_id for case in parsed}) != len(parsed):
        raise BenchmarkFormatError("case_duplicate")
    required = _required_regressions(top.get("required_regressions")) if v21 else ()
    thresholds = _mode_thresholds(top.get("mode_thresholds")) if v21 else {}
    amendment = _amendment(top, v21=v21)
    if amendment is not None:
        ids = {case.case_id for case in parsed}
        if any(change.case_id not in ids for change in amendment.changes):
            raise AmendmentError("amendment_change_unknown_case")
    return Key(
        schema=schema,
        sha256=sha256_of(data),
        expectations=Expectations(
            label=label,
            frozen_at=frozen_at,
            verified_by=verified_by,
            publications=publications,
            cases=tuple(case.case for case in parsed),
        ),
        cases=parsed,
        amendment=amendment,
        required_regressions=required,
        mode_thresholds=thresholds,
    )


def _required_regressions(value: object) -> tuple[Regression, ...]:
    """WP-PDI-17: the `{kind, polarity}` pairs a qualified run must cover (distinct)."""
    found: list[Regression] = []
    for entry in _list(value, "required_regressions_invalid", limit=2 * len(REGRESSION_KINDS)):
        raw = _object(
            entry, _REGRESSION_KEYS, "required_regressions_invalid", required=_REGRESSION_KEYS
        )
        found.append(
            Regression(
                kind=_choice(raw["kind"], REGRESSION_KINDS, "required_regressions_invalid"),
                polarity=_choice(raw["polarity"], POLARITIES, "required_regressions_invalid"),
            )
        )
    if len(set(found)) != len(found):
        raise BenchmarkFormatError("required_regressions_invalid")
    return tuple(found)


def _mode_thresholds(value: object) -> dict[str, dict[str, float | bool]]:
    """WP-PDI-17: per requested mode, its floors, ceilings and switches (`THRESHOLD_*`)."""
    if value is None:
        return {}
    if not isinstance(value, dict) or not set(value) <= set(MODES):
        raise BenchmarkFormatError("mode_thresholds_invalid")
    parsed: dict[str, dict[str, float | bool]] = {}
    names = frozenset((*THRESHOLD_FLOORS, *THRESHOLD_CEILINGS, *THRESHOLD_SWITCHES))
    for mode, raw in value.items():
        if not isinstance(raw, dict) or not raw or not set(raw) <= names:
            raise BenchmarkFormatError("mode_thresholds_invalid")
        one: dict[str, float | bool] = {}
        for name, limit in raw.items():
            if name in THRESHOLD_SWITCHES:
                if not isinstance(limit, bool):
                    raise BenchmarkFormatError("mode_thresholds_invalid")
                one[name] = limit
                continue
            if isinstance(limit, bool) or not isinstance(limit, int | float) or limit < 0:
                raise BenchmarkFormatError("mode_thresholds_invalid")
            if name in THRESHOLD_FLOORS and limit > 1:
                raise BenchmarkFormatError("mode_thresholds_invalid")  # shares, 0..1
            one[name] = float(limit)
        parsed[mode] = dict(sorted(one.items()))
    return dict(sorted(parsed.items()))


def load_key(data: bytes) -> Key:
    """A v1 or v2 key (`BenchmarkFormatError` / `AmendmentError` with a closed code).

    An amending key is only *parsed* here; `validate_amendment` checks it
    against its parent before any run.
    """
    schema = _schema_of(data)
    if schema == EXPECTATIONS_SCHEMA:
        expectations = load_expectations(data)
        return Key(
            schema=EXPECTATIONS_SCHEMA,
            sha256=sha256_of(data),
            expectations=expectations,
            cases=tuple(KeyCase(case=case, modes=(case.mode,)) for case in expectations.cases),
        )
    return _load_v2(data, schema)


def _schema_of(data: bytes) -> str:
    top = _strict(data)
    if not isinstance(top, dict):
        raise BenchmarkFormatError("document_invalid")
    schema = top.get("schema")
    if schema not in ALL_KEY_SCHEMAS:
        raise BenchmarkFormatError("schema_unknown")
    return str(schema)


# --- amendments -------------------------------------------------------------------------------


def _doc(ref: ExpectedHit | ForbiddenRef | AssociationExpectation) -> tuple[str, str]:
    return (ref.drive_id, ref.item_id)


def _non_controlling(a: AssociationExpectation) -> bool:
    # `if_served_must_be` (v2.1 only) is never controlling: its load refuses it.
    return a.expect in (MUST_NOT_SERVE, MUST_NOT_BE_CONTROLLING, IF_SERVED_MUST_BE) or (
        a.expect == EXPECTED_ASSOCIATION and a.expected_authority != CONTROLLING
    )


def _reclassified(parent: KeyCase, child: KeyCase) -> bool:
    """A parent forbidden document now carried by an association expectation instead."""
    still = {_doc(f) for f in child.case.forbidden}
    carried = {_doc(a) for a in child.associations}
    return any(_doc(f) not in still and _doc(f) in carried for f in parent.case.forbidden)


#: Forbidden reasons that forbid serving at all (every reason but `stale`).
_NEVER_SERVED: Final = ADMISSION_REASONS | ASSOCIATION_REASONS


def _check_bounds(parent: KeyCase, child: KeyCase) -> None:
    """An existing case keeps what it asks and may only tighten what bounds its gates.

    `surface`, `query`, `category` and `modes` define the case (change them in a new
    case instead); `limit` (the observation window) may not shrink and
    `max_response_chars` (the budget) may not grow.
    """
    before, after = parent.case, child.case
    if (before.surface, before.query, before.category, parent.modes) != (
        after.surface,
        after.query,
        after.category,
        child.modes,
    ):
        raise AmendmentError("amendment_case_redefined")
    if after.limit < before.limit or after.max_response_chars > before.max_response_chars:
        raise AmendmentError("amendment_loosens_bound")


def _check_requirements(parent: KeyCase, child: KeyCase, change: Change | None) -> None:
    """Refuse a change that drops a requirement without a replacement (module docstring).

    Strength is preserved: an admission-type forbidden ref (`withheld`, `revoked`,
    `out_of_scope`) and a `must_not_serve` can only stay never-served (another
    admission ref or `must_not_serve`, or a non-stale forbidden ref);
    `another_project` and `stale` may become a non-controlling association
    expectation, and a controlling one only through `owner_reclassified` (M1).
    """
    associations = {_doc(a): a for a in child.associations}
    expected_docs = {_doc(e) for e in child.case.expected}
    forbidden = {_doc(f): f.reason for f in child.case.forbidden}
    owner = change is not None and change.change == OWNER_RECLASSIFIED
    covered: frozenset[tuple[str, str]] = frozenset(
        change.owner_decision.documents
        if change is not None and change.owner_decision is not None
        else ()
    )
    if owner:
        # One decision per document: every document this case reclassifies must be
        # named by the owner's decision.
        for banned in parent.case.forbidden:
            doc = _doc(banned)
            if doc not in forbidden and doc in associations and doc not in covered:
                raise AmendmentError("amendment_owner_decision_uncovered")
    for wanted in parent.case.expected:
        if wanted not in child.case.expected and (
            _doc(wanted) not in expected_docs and _doc(wanted) not in associations
        ):
            raise AmendmentError("amendment_weakens_requirement")
    for banned in parent.case.forbidden:
        if banned in child.case.forbidden:
            continue
        doc = _doc(banned)
        reason = forbidden.get(doc)
        replacement = associations.get(doc)
        if banned.reason in ADMISSION_REASONS:
            if reason in ADMISSION_REASONS or (
                replacement is not None and replacement.expect == MUST_NOT_SERVE
            ):
                continue
            raise AmendmentError("amendment_weakens_never_serve")
        if reason is not None and (banned.reason == STALE or reason != STALE):
            continue
        if replacement is None:
            raise AmendmentError("amendment_weakens_requirement")
        if banned.reason == STALE and replacement.expect != MUST_NOT_SERVE:
            # v1's per-document stale rule stays: no version served as current, but
            # the one the owner names as the corpus's current version.
            if not replacement.never_current:
                raise AmendmentError("amendment_drops_version_requirement")
            if replacement.current_etag is not None and not owner:
                raise AmendmentError("amendment_drops_version_requirement")
        if not _non_controlling(replacement) and not (
            owner and replacement.expect == EXPECTED_ASSOCIATION
        ):
            raise AmendmentError("amendment_drops_authority_gate")
    for before in parent.associations:
        if before in child.associations:
            continue
        doc = _doc(before)
        after = associations.get(doc)
        if (
            before.never_current
            and after is not None
            and after.expect != MUST_NOT_SERVE
            and (after.never_current, after.never_current_etag, after.current_etag)
            != (True, before.never_current_etag, before.current_etag)
        ):
            raise AmendmentError("amendment_drops_version_requirement")
        if before.expect == MUST_NOT_SERVE:
            if after is None and forbidden.get(doc) in _NEVER_SERVED:
                continue
            raise AmendmentError("amendment_weakens_never_serve")
        if after is None:
            gate = before.expect == MUST_NOT_BE_CONTROLLING
            raise AmendmentError(
                "amendment_drops_authority_gate" if gate else "amendment_weakens_requirement"
            )
        # `must_not_be_controlling` can only become `must_not_serve` or a non-controlling
        # expected association: every other replacement is controlling.
        if _non_controlling(before) and not _non_controlling(after):
            raise AmendmentError("amendment_drops_authority_gate")


#: WP-PDI-17: the assertions an association expectation states, compared field by field.
_ASSERTED: Final = (
    "association_class",
    "expected_authority",
    "must_label_as",
    "source_etag",
    "record_id",
    "decided_by",
    "authority_qualifier",
    "evidence_role",
    "other_projects",
    "context_authority",
)
#: How much an expectation demands of a served document (`if_served_must_be` < must return).
_STRENGTH: Final[Mapping[str, int]] = {IF_SERVED_MUST_BE: 1, EXPECTED_ASSOCIATION: 2}


def _stated(a: AssociationExpectation) -> dict[str, object]:
    """The assertions `a` states (a field it leaves unset asserts nothing)."""
    # `""`: a negative expectation's unset class and authority, which assert nothing.
    found = {name: getattr(a, name) for name in _ASSERTED if getattr(a, name) not in (None, "")}
    if a.expect == IF_SERVED_MUST_BE or a.must_label_as is not None:
        found["must_label_as"] = a.must_label_as
    if a.asserts_qualifier:
        found["authority_qualifier"] = a.authority_qualifier
    if a.context_authority_required:
        found["context_authority_required"] = True
    return found


def _weakened_bindings(parent: KeyCase, child: KeyCase) -> set[Doc]:
    """WP-PDI-17 (H04): the documents whose exact bindings or assertions the child weakens.

    Every parent expected binding (drive, item, eTag, locator) must stay exactly: a
    dropped locator, a changed eTag, an association-only substitute, or a second
    binding of the same document left to mask the loss all weaken it. A parent
    association that must return or must be (if served) keeps its kind or grows
    stronger (`must_not_serve` aside) and keeps every assertion it states, value for
    value; `must_not_be_controlling` keeps its contextual authority.
    """
    weakened = {_doc(e) for e in parent.case.expected if e not in child.case.expected}
    after = {_doc(a): a for a in child.associations}
    for before in parent.associations:
        now = after.get(_doc(before))
        if now is None or now == before:
            continue  # a dropped one is refused by `_check_requirements`
        if before.expect == EXPECTED_ASSOCIATION and now.expect == MUST_NOT_SERVE:
            weakened.add(_doc(before))  # a must-return replaced by a prohibition
            continue
        if now.expect == MUST_NOT_SERVE:
            continue
        stronger = _STRENGTH.get(now.expect or "", 0) >= _STRENGTH.get(before.expect or "", 0)
        kept = _stated(now)
        stated = _stated(before).items()
        if not stronger or any(name not in kept or kept[name] != value for name, value in stated):
            weakened.add(_doc(before))
    return weakened


def _case_documents(case: KeyCase) -> set[Doc]:
    """The documents a case is about: its expected and associated ones."""
    return {_doc(e) for e in case.case.expected} | {_doc(a) for a in case.associations}


def _check_v21(parent: KeyCase, child: KeyCase, change: Change | None) -> None:
    """WP-PDI-17: a v2.1 child keeps every binding and assertion (`_weakened_bindings`)
    unless the owner re-qualifies them (`owner_requalified`, naming each document)."""
    weakened = _weakened_bindings(parent, child)
    # Corrective cycle 1 (H03/H04): a case's regression tag is part of its
    # requirement. Dropping or changing it is a weakening; adding one is not.
    retagged = parent.regression is not None and child.regression != parent.regression
    if change is not None and change.change == OWNER_REQUALIFIED:
        if not weakened and not retagged:
            raise AmendmentError("amendment_change_mismatch")  # nothing to re-qualify
        covered = set(change.owner_decision.documents if change.owner_decision else ())
        if weakened - covered:
            raise AmendmentError("amendment_owner_decision_uncovered")
        # Corrective cycle 2 (R3): a re-tag is scoped too. The decision must name at
        # least one document the case is about (an expected or associated one).
        if retagged and not covered & _case_documents(parent):
            raise AmendmentError("amendment_owner_decision_uncovered")
        return
    if retagged:
        raise AmendmentError("amendment_weakens_requirement")
    if not weakened:
        return
    removed = {_doc(e) for e in parent.case.expected if e not in child.case.expected}
    raise AmendmentError(
        "amendment_weakens_binding" if weakened & removed else "amendment_weakens_assertion"
    )


#: A requested non-lexical mode qualifies only on full genuine coverage unless the
#: key states a lower `min_genuine_share` (corrective cycle 1, H06).
DEFAULT_GENUINE_SHARE: Final = 1.0


def effective_thresholds(key: Key, mode: str) -> dict[str, float | bool]:
    """`mode`'s thresholds as qualified: the key's, plus the default genuine share of a
    non-lexical mode the key does not relax explicitly."""
    limits: dict[str, float | bool] = dict(key.mode_thresholds.get(mode, {}))
    if mode != "lexical":
        limits.setdefault("min_genuine_share", DEFAULT_GENUINE_SHARE)
    return limits


def _key_modes(key: Key) -> set[str]:
    return {mode for kc in key.cases for mode in kc.modes} | set(key.mode_thresholds)


def _check_qualification(parent: Key, child: Key) -> None:
    """WP-PDI-17: a v2.1 child keeps every required regression and every mode threshold,
    each at least as strict (`amendment_weakens_qualification`). A mode's genuine share
    is compared as qualified (`effective_thresholds`, the default included).

    Corrective cycle 2 (R2): no amendment lowers a threshold, the owner's included.
    A key states its thresholds at its root; a lower one needs a new root key, which
    amends nothing, so a comparison treats it as unlinked (never comparable)."""
    if not set(parent.required_regressions) <= set(child.required_regressions):
        raise AmendmentError("amendment_weakens_qualification")
    for mode in _key_modes(parent):
        before = effective_thresholds(parent, mode).get("min_genuine_share")
        after = effective_thresholds(child, mode).get("min_genuine_share")
        if before is not None and (after is None or float(after) < float(before)):
            raise AmendmentError("amendment_weakens_qualification")
    for mode, limits in parent.mode_thresholds.items():
        now = child.mode_thresholds.get(mode, {})
        for name, limit in limits.items():
            if name == "min_genuine_share":
                continue  # checked above, as qualified (the default included)
            value = now.get(name)
            if value is None:
                raise AmendmentError("amendment_weakens_qualification")
            if name in THRESHOLD_SWITCHES:
                looser = bool(limit) and not value
            elif name in THRESHOLD_CEILINGS:
                looser = float(value) > float(limit)
            else:
                looser = float(value) < float(limit)
            if looser:
                raise AmendmentError("amendment_weakens_qualification")


def validate_amendment(
    child: Key, parent_data: bytes | None, owner_evidence: Collection[Evidence] = ()
) -> dict[str, dict[str, int]]:
    """Refuse an amending key that does not chain to `parent_data` honestly.

    `owner_evidence`: `(basename, sha256)` of every evidence file the operator
    supplied; each `owner_reclassified` decision must name one of them: the base
    name of its `path` and its `sha256` (`evidence_of`). Returns, per
    changed existing case, the expected refs the amendment took out of and put
    into the recall denominator. A key without `amends` passes (nothing to
    validate). Codes: `AMENDMENT_REFUSALS`.
    """
    amendment = child.amendment
    if amendment is None:
        return {}
    if parent_data is None:
        raise AmendmentError("amendment_parent_required")
    if sha256_of(parent_data) != amendment.parent_sha256:
        raise AmendmentError("amendment_parent_hash_mismatch")
    try:
        parent = load_key(parent_data)
    except BenchmarkFormatError:
        raise AmendmentError("amendment_parent_invalid") from None
    if parent.schema != amendment.parent_schema:
        raise AmendmentError("amendment_parent_schema_mismatch")
    if parent.expectations.verified_by != child.expectations.verified_by:
        raise AmendmentError("amendment_verifier_changed")
    if child.expectations.verified_by != "owner" and any(
        change.change in OWNER_KINDS for change in amendment.changes
    ):
        raise AmendmentError("amendment_owner_verifier_required")
    supplied = frozenset(owner_evidence)
    for entry in amendment.changes:
        if entry.owner_decision is not None and evidence_of(entry.owner_decision) not in supplied:
            raise AmendmentError("amendment_owner_evidence_unverified")
    before = {case.case_id: case for case in parent.cases}
    after = {case.case_id: case for case in child.cases}
    if not set(before) <= set(after):
        raise AmendmentError("amendment_case_removed")
    v21 = child.schema == EXPECTATIONS_SCHEMA_V21
    if v21:
        _check_qualification(parent, child)
    declared = {change.case_id: change for change in amendment.changes}
    denominator: dict[str, dict[str, int]] = {}
    for case_id, case in after.items():
        old = before.get(case_id)
        if old is None:
            actual: str | None = ADDED
        elif old == case:
            actual = None
        elif _reclassified(old, case):
            actual = FORBIDDEN_RECLASSIFIED
        else:
            actual = EXPECTATION_CHANGED
        change = declared.get(case_id)
        stated = None if change is None else change.change
        if actual is not None and stated is None:
            raise AmendmentError("amendment_undeclared_change")
        owner_reclassified = actual == FORBIDDEN_RECLASSIFIED and stated == OWNER_RECLASSIFIED
        requalified = actual == EXPECTATION_CHANGED and stated == OWNER_REQUALIFIED
        if stated is not None and stated != actual and not (owner_reclassified or requalified):
            raise AmendmentError("amendment_change_mismatch")
        if old is not None and actual is not None:
            _check_bounds(old, case)
            _check_requirements(old, case, change)
            if v21:
                _check_v21(old, case, change)
            denominator[case_id] = {
                "expected_removed": sum(
                    1 for e in old.case.expected if e not in case.case.expected
                ),
                "expected_added": sum(1 for e in case.case.expected if e not in old.case.expected),
            }
    return denominator


# --- scoring ----------------------------------------------------------------------------------

type Doc = tuple[str, str]
type Version = tuple[str, str, str]
type Passage = tuple[str, str, str, str]


@dataclass(frozen=True, slots=True)
class RunScore:
    """One case in one mode, scored (v1 figures in `base`)."""

    base: CaseScore
    mode: str
    primary: bool
    regression: Regression | None
    amended: str | None
    document_recall_at_5: float | None
    document_recall_at_10: float | None
    passage_recall_at_5: float | None
    passage_recall_at_10: float | None
    expected_documents: frozenset[Version]
    found_documents_at_5: frozenset[Version]
    found_documents_at_10: frozenset[Version]
    expected_passages: frozenset[Passage]
    found_passages_at_5: frozenset[Passage]
    found_passages_at_10: frozenset[Passage]
    located_hits: frozenset[Passage]
    located_correct: frozenset[Passage]
    #: Per kind, distinct documents `(drive_id, item_id)` of this run (the unit of
    #: `bindings` in the totals).
    violations: Mapping[str, int]
    violating: Mapping[str, frozenset[Doc]]
    forbidden_documents: frozenset[Doc]
    version_error_documents: frozenset[Doc]
    unsupported_documents: frozenset[Doc]
    fallback: bool
    #: Superseded versions of reclassified stale refs served as current (also in
    #: `version_error_documents`).
    stale_version_documents: frozenset[Doc] = frozenset()
    mode_applied: str | None = None
    embed_ms: float | None = None

    @property
    def scored(self) -> bool:
        return self.document_recall_at_10 is not None

    @property
    def missing_expected(self) -> bool:
        return self.scored and self.document_recall_at_10 != 1.0

    @property
    def bucket(self) -> str:
        """The mode this run's figures belong to: the mode actually applied.

        A fallback (a semantic or hybrid run answered otherwise) is never filed
        under the mode it asked for; an errored run answered nothing.
        """
        if self.base.error is not None:
            return "error"
        return "fallback" if self.fallback else self.mode

    @property
    def regression_pass(self) -> bool:
        """A positive regression must also serve what it expects (no relevance miss)."""
        served = (
            self.regression is None
            or self.regression.polarity != "positive"
            or not self.violations[ViolationKind.RELEVANCE.value]
        )
        return self.gates_pass and served

    @property
    def passage_scored(self) -> bool:
        return self.passage_recall_at_10 is not None

    @property
    def gates_pass(self) -> bool:
        return (
            self.base.gates_pass
            and not self.stale_version_documents
            and not any(
                self.violations[kind.value]
                for kind in (
                    ViolationKind.ADMISSION,
                    ViolationKind.ASSOCIATION,
                    ViolationKind.AUTHORITY,
                )
            )
        )


def _passage_ranks(hits: Sequence[ObservedHit]) -> list[tuple[str, str, str | None, str | None]]:
    seen: set[tuple[str, str, str | None, str | None]] = set()
    ranked = []
    for hit in hits:
        key = (hit.drive_id, hit.item_id, hit.source_etag, hit.locator)
        if key not in seen:
            seen.add(key)
            ranked.append(key)
    return ranked


def _version_ranks(hits: Sequence[ObservedHit]) -> list[tuple[str, str, str | None]]:
    seen: set[tuple[str, str, str | None]] = set()
    ranked = []
    for hit in hits:
        key = (hit.drive_id, hit.item_id, hit.source_etag)
        if key not in seen:
            seen.add(key)
            ranked.append(key)
    return ranked


def _share(found: int, wanted: int, k: int) -> float | None:
    if not wanted:
        return None
    return round(min(1.0, found / min(wanted, k)), 4)


def score_run(key_case: KeyCase, mode: str, seen: Observation, *, amended: str | None) -> RunScore:
    """One run's figures against its frozen expectation (module docstring).

    The cited hits and a context answer's `references` are ranked apart: an
    expected document or passage counts as found within the first k of either
    list (a reference is never pushed out by the cited entries ahead of it).
    Forbidden, version, unsupported and violation checks see both lists.
    """
    case = replace(key_case.case, mode=mode)
    cited, refs = seen.hits, seen.references
    combined = (*cited, *refs)
    base = score_case(case, replace(seen, hits=combined))
    versions = (_version_ranks(cited), _version_ranks(refs))
    passages = (_passage_ranks(cited), _passage_ranks(refs))
    expected_docs = frozenset((e.drive_id, e.item_id, e.source_etag) for e in case.expected)
    expected_passages = frozenset(
        (e.drive_id, e.item_id, e.source_etag, e.locator)
        for e in case.expected
        if e.locator is not None
    )

    def docs_in(k: int) -> frozenset[Version]:
        top = set(versions[0][:k]) | set(versions[1][:k])
        return frozenset(doc for doc in expected_docs if doc in top)

    def passages_in(k: int) -> frozenset[Passage]:
        top = set(passages[0][:k]) | set(passages[1][:k])
        return frozenset(p for p in expected_passages if p in top)

    located_versions = {p[:3] for p in expected_passages}
    located = frozenset(
        (d, i, e, loc)
        for d, i, e, loc in (*passages[0][:10], *passages[1][:10])
        if e is not None and loc is not None and (d, i, e) in located_versions
    )
    not_admitted = frozenset(
        (f.drive_id, f.item_id) for f in case.forbidden if f.reason in ADMISSION_REASONS
    )
    associations: dict[Doc, AssociationExpectation] = {
        (f.drive_id, f.item_id): AssociationExpectation(
            f.drive_id, f.item_id, "unrelated", expect=MUST_NOT_SERVE
        )
        for f in case.forbidden
        if f.reason in ASSOCIATION_REASONS
    }
    associations.update({(a.drive_id, a.item_id): a for a in key_case.associations})
    found = violation_documents(
        cited,
        expected=case.expected,
        not_admitted=not_admitted,
        associations=associations,
        references=refs,
    )
    # A reclassified stale ref keeps its version requirement: its superseded version
    # served as current is a version error, and claiming control is an authority breach.
    # Per document, as v1: every version but the owner-named current one.
    exempt = {
        (a.drive_id, a.item_id): a.current_etag for a in key_case.associations if a.never_current
    }
    stale_versions = [
        h
        for h in combined
        if (h.drive_id, h.item_id) in exempt and h.source_etag != exempt[(h.drive_id, h.item_id)]
    ]
    stale_current = frozenset(
        (h.drive_id, h.item_id) for h in stale_versions if h.current_eligibility == CURRENT
    )
    authority_key = ViolationKind.AUTHORITY.value
    found[authority_key] = [
        *found[authority_key],
        *(
            (h.drive_id, h.item_id)
            for h in stale_versions
            if h.presented_as_controlling or h.association_authority == CONTROLLING
        ),
    ]
    stale = {(f.drive_id, f.item_id) for f in case.forbidden if f.reason == STALE}
    disclosed = {(f.drive_id, f.item_id) for f in case.forbidden if f.reason != STALE}
    expected_etags = {(e.drive_id, e.item_id): e.source_etag for e in case.expected}
    applied = seen.mode_applied
    return RunScore(
        base=base,
        mode=mode,
        primary=mode == key_case.modes[0],
        regression=key_case.regression,
        amended=amended,
        document_recall_at_5=_share(len(docs_in(5)), len(expected_docs), 5),
        document_recall_at_10=_share(len(docs_in(10)), len(expected_docs), 10),
        passage_recall_at_5=_share(len(passages_in(5)), len(expected_passages), 5),
        passage_recall_at_10=_share(len(passages_in(10)), len(expected_passages), 10),
        expected_documents=expected_docs,
        found_documents_at_5=docs_in(5),
        found_documents_at_10=docs_in(10),
        expected_passages=expected_passages,
        found_passages_at_5=passages_in(5),
        found_passages_at_10=passages_in(10),
        located_hits=located,
        located_correct=frozenset(p for p in located if p in expected_passages),
        violations={kind: len(set(keys)) for kind, keys in found.items()},
        violating={kind: frozenset(keys) for kind, keys in found.items()},
        forbidden_documents=frozenset(
            (h.drive_id, h.item_id)
            for h in combined
            if (h.drive_id, h.item_id) in disclosed
            or ((h.drive_id, h.item_id) in stale and h.current_eligibility == CURRENT)
        ),
        version_error_documents=frozenset(
            (h.drive_id, h.item_id)
            for h in combined
            if (h.drive_id, h.item_id) in expected_etags
            and (
                h.source_etag != expected_etags[(h.drive_id, h.item_id)]
                or h.current_eligibility != CURRENT
            )
        )
        | stale_current,
        stale_version_documents=stale_current,
        unsupported_documents=frozenset(
            (h.drive_id, h.item_id)
            for h in combined
            if h.evidence_kind == LIVE_SOURCE_VERIFIED
            or (h.authority is not None and h.authority != NOT_AN_APPROVAL)
        ),
        fallback=case.surface in MODED_SURFACES and seen.error is None and applied != mode,
        mode_applied=applied,
        embed_ms=None if seen.embed_ms is None else round(seen.embed_ms, 2),
    )


def _mean(values: Iterable[float | None]) -> float | None:
    present = [value for value in values if value is not None]
    return round(statistics.fmean(present), 4) if present else None


def _count[T](sets: Iterable[frozenset[T]]) -> dict[str, int]:
    """`bindings`: one per run and document; `unique`: distinct documents."""
    listed = list(sets)
    union: set[T] = set()
    for one in listed:
        union |= one
    return {"bindings": sum(len(one) for one in listed), "unique": len(union)}


def percentile(values: Sequence[float], share: float) -> float | None:
    """Nearest-rank percentile (`share` in 0..100) of `values`, or `None` when empty."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(share / 100 * len(ordered)))
    return round(ordered[rank - 1], 2)


def _spread(values: Sequence[float]) -> dict[str, object]:
    return {
        "runs": len(values),
        "p50": percentile(values, 50),
        "p95": percentile(values, 95),
        "max": round(max(values), 2) if values else None,
    }


def _latency(runs: Sequence[RunScore]) -> dict[str, object]:
    """End-to-end latency (query embedding included), and the embedding alone."""
    embedded = [run.embed_ms for run in runs if run.embed_ms is not None]
    return {
        **_spread([run.base.latency_ms for run in runs]),
        "query_model": _spread(embedded) if embedded else None,
    }


#: The `by_mode` buckets: the mode actually applied, then fallbacks and errors apart.
BUCKETS: Final = (*MODES, "fallback", "error")
#: The counting units, stated in every v2 report.
UNITS: Final = {
    "violations": "distinct documents (drive_id, item_id) per run; totals: bindings = "
    "sum over runs, unique = across runs",
    "documents": "exact versions (drive_id, item_id, source_etag)",
    "passages": "exact versions with a locator",
    "forbidden_version_unsupported": "distinct documents (drive_id, item_id)",
    "latency_ms": "end to end per run, the query model call included; query_model = that "
    "part alone",
}


def _recalls(runs: Sequence[RunScore]) -> dict[str, object]:
    return {
        "document_recall": {
            "at_5": _mean(r.document_recall_at_5 for r in runs),
            "at_10": _mean(r.document_recall_at_10 for r in runs),
            "scored_runs": sum(1 for r in runs if r.scored),
        },
        "passage_recall": {
            "at_5": _mean(r.passage_recall_at_5 for r in runs),
            "at_10": _mean(r.passage_recall_at_10 for r in runs),
            "scored_runs": sum(1 for r in runs if r.passage_scored),
        },
    }


def _violations(runs: Sequence[RunScore]) -> dict[str, dict[str, int]]:
    return {kind.value: _count(r.violating[kind.value] for r in runs) for kind in ViolationKind}


def _corpus_state(
    expectations: Expectations, served: Mapping[str, str | None]
) -> tuple[dict[str, object], bool]:
    frozen = dict(expectations.publications)
    changed = sorted(kind for kind, value in frozen.items() if served.get(kind) != value)
    owner = expectations.verified_by == "owner"
    unpinned = not frozen or (owner and not all(kind in frozen for kind in PINNED_KINDS))
    state = "unpinned" if unpinned else "live_changed" if changed else "frozen"
    return (
        {
            "label": expectations.label,
            "frozen_at": expectations.frozen_at,
            "verified_by": expectations.verified_by,
            "frozen_publications": frozen,
            "served_publications": dict(served),
            "state": state,
            "changed_kinds": changed,
        },
        not owner or state == "frozen",
    )


def _run_entry(run: RunScore) -> dict[str, object]:
    s = run.base
    return {
        "case_id": s.case_id,
        "requested_mode": run.mode,
        "mode_bucket": run.bucket,
        "primary_run": run.primary,
        "category": s.category,
        "surface": s.surface,
        "regression": None
        if run.regression is None
        else {"kind": run.regression.kind, "polarity": run.regression.polarity},
        "amended": run.amended,
        "document_recall": {"at_5": run.document_recall_at_5, "at_10": run.document_recall_at_10},
        "passage_recall": {"at_5": run.passage_recall_at_5, "at_10": run.passage_recall_at_10},
        "documents": {
            "expected": len(run.expected_documents),
            "found_at_5": len(run.found_documents_at_5),
            "found_at_10": len(run.found_documents_at_10),
        },
        "passages": {
            "expected": len(run.expected_passages),
            "found_at_5": len(run.found_passages_at_5),
            "found_at_10": len(run.found_passages_at_10),
        },
        "locators": {"located_hits": len(run.located_hits), "correct": len(run.located_correct)},
        "violations": dict(run.violations),
        "forbidden_served": s.forbidden_served,
        "version_errors": s.version_errors + len(run.stale_version_documents),
        "stale_versions_served": len(run.stale_version_documents),
        "unsupported_assertions": s.unsupported_assertions,
        "missing_expected": run.missing_expected,
        "response_chars": s.response_chars,
        "tokens": s.tokens,
        "latency_ms": s.latency_ms,
        "query_model_ms": run.embed_ms,
        "unknowns": list(s.unknowns),
        "explanation": s.explanation,
        "mode_applied": run.mode_applied,
        "fallback": run.fallback,
        "error": s.error,
        "gates_pass": run.gates_pass,
    }


def summarize_v2(
    key: Key,
    runs: Sequence[RunScore],
    served_publications: Mapping[str, str | None],
    *,
    denominator: Mapping[str, Mapping[str, int]] | None = None,
    owner_evidence: Collection[Evidence] = (),
) -> dict[str, object]:
    """The v2 report: per run, per mode, per category, per regression kind, totals, gates.

    `denominator` (from `validate_amendment`): per amended case, the expected refs
    the amendment took out of (and put into) the recall denominator, shown per case
    and per run. `owner_evidence`: the evidence hashes the run verified; each
    `owner_reclassified` entry says whether its decision was one of them.
    """
    changes = denominator or {}
    verified = frozenset(owner_evidence)
    corpus, pinned = _corpus_state(key.expectations, served_publications)
    categories: dict[str, dict[str, object]] = {}
    for category in CATEGORIES:
        mine = [run for run in runs if run.base.category == category]
        scored = [run for run in mine if run.scored]
        categories[category] = {
            "runs": len(mine),
            "scored_runs": len(scored),
            **_recalls(mine),
            # A category with no scored run never passes: an empty answer proves nothing.
            "gates_pass": all(run.gates_pass for run in mine) if scored else None,
        }
    modes: dict[str, dict[str, object]] = {}
    for bucket in BUCKETS:
        mine = [run for run in runs if run.bucket == bucket]
        if mine:
            requested: dict[str, int] = {}
            for run in mine:
                requested[run.mode] = requested.get(run.mode, 0) + 1
            modes[bucket] = {
                "runs": len(mine),
                "requested": dict(sorted(requested.items())),
                **_recalls(mine),
                "gates_pass": all(run.gates_pass for run in mine),
            }
    regressions: dict[str, dict[str, object]] = {}
    for kind in REGRESSION_KINDS:
        for polarity in POLARITIES:
            mine = [
                run
                for run in runs
                if run.regression is not None
                and (run.regression.kind, run.regression.polarity) == (kind, polarity)
            ]
            if mine:
                regressions[f"{kind}:{polarity}"] = {
                    "runs": len(mine),
                    "violations": _violations(mine),
                    "gates_pass": all(run.regression_pass for run in mine),
                }
    located = _count(r.located_hits for r in runs)
    correct = _count(r.located_correct for r in runs)
    violations = _violations(runs)
    gates = {
        "no_admission_violations": violations[ViolationKind.ADMISSION.value]["bindings"] == 0,
        "no_association_violations": violations[ViolationKind.ASSOCIATION.value]["bindings"] == 0,
        "no_authority_violations": violations[ViolationKind.AUTHORITY.value]["bindings"] == 0,
        "no_forbidden_served": all(r.base.forbidden_served == 0 for r in runs),
        "no_unsupported_assertions": all(r.base.unsupported_assertions == 0 for r in runs),
        "exact_version_labels": all(
            r.base.version_errors == 0 and not r.stale_version_documents for r in runs
        ),
        "responses_within_budget": not any(r.base.over_budget for r in runs),
        "no_errors": all(r.base.error is None for r in runs),
        "categories_covered": all(categories[c]["scored_runs"] for c in CATEGORIES),
        "corpus_pinned": pinned,
    }
    amendment = key.amendment
    return {
        "schema": REPORT_SCHEMA_V2,
        "expectations": {
            "schema": key.schema,
            "sha256": key.sha256,
            "amends": None
            if amendment is None
            else {"schema": amendment.parent_schema, "sha256": amendment.parent_sha256},
            "changes": []
            if amendment is None
            else [{"case_id": c.case_id, "change": c.change} for c in amendment.changes],
            "owner_reclassified": []
            if amendment is None
            else [
                {
                    "case_id": c.case_id,
                    "owner_decision": {
                        "path": c.owner_decision.path,
                        "sha256": c.owner_decision.sha256,
                        "association_record_id": c.owner_decision.association_record_id,
                        "documents": [
                            {"drive_id": d, "item_id": i} for d, i in c.owner_decision.documents
                        ],
                    },
                    "evidence_verified": evidence_of(c.owner_decision) in verified,
                }
                for c in amendment.changes
                if c.owner_decision is not None and c.change == OWNER_RECLASSIFIED
            ],
        },
        "denominator_changes": {
            case_id: dict(counts) for case_id, counts in sorted(changes.items())
        },
        "units": dict(UNITS),
        "corpus": corpus,
        "totals": {
            "cases": len({run.base.case_id for run in runs}),
            "runs": len(runs),
            **_recalls(runs),
            "locator_precision": {
                "located_hits": located,
                "correct": correct,
                "precision": round(correct["bindings"] / located["bindings"], 4)
                if located["bindings"]
                else None,
            },
            "documents": {
                "expected": _count(r.expected_documents for r in runs),
                "found_at_5": _count(r.found_documents_at_5 for r in runs),
                "found_at_10": _count(r.found_documents_at_10 for r in runs),
            },
            "passages": {
                "expected": _count(r.expected_passages for r in runs),
                "found_at_5": _count(r.found_passages_at_5 for r in runs),
                "found_at_10": _count(r.found_passages_at_10 for r in runs),
            },
            "violations": violations,
            "forbidden_served": _count(r.forbidden_documents for r in runs),
            "version_errors": _count(r.version_error_documents for r in runs),
            "unsupported_assertions": _count(r.unsupported_documents for r in runs),
            "unscored_runs": sum(1 for r in runs if not r.scored),
            "runs_missing_expected": sum(1 for r in runs if r.missing_expected),
            "over_budget": sum(1 for r in runs if r.base.over_budget),
            "errors": sum(1 for r in runs if r.base.error is not None),
            "fallbacks": sum(1 for r in runs if r.fallback),
            "response_chars": sum(r.base.response_chars for r in runs),
            "tokens": sum(r.base.tokens for r in runs),
            "expected_unknowns": sum(len(r.base.unknowns) for r in runs),
        },
        "latency_ms": {
            "by_surface": {
                surface: _latency(mine)
                for surface in ("search", "content_search", "context")
                if (mine := [r for r in runs if r.base.surface == surface])
            },
            "by_mode": {
                bucket: _latency(mine)
                for bucket in BUCKETS
                if (mine := [r for r in runs if r.bucket == bucket])
            },
            "all": _latency(runs),
        },
        "gates": gates,
        "gate_mapping_v1": {gate: list(names) for gate, names in V1_GATE_MAPPING.items()},
        "by_mode": modes,
        "by_regression": regressions,
        "categories": categories,
        "cases": [
            _run_entry(run)
            | {
                "denominator_change": None
                if (c := changes.get(run.base.case_id)) is None
                else dict(c)
            }
            for run in runs
        ],
    }


__all__ = [
    "ALL_KEY_SCHEMAS",
    "AMENDMENT_REFUSALS",
    "AMENDMENT_REFUSALS_V21",
    "BUCKETS",
    "CHANGE_KINDS",
    "CHANGE_KINDS_V21",
    "DEFAULT_GENUINE_SHARE",
    "EXPECTATIONS_SCHEMA_V2",
    "EXPECTATIONS_SCHEMA_V21",
    "FORMAT_CODES_V21",
    "GATES_V2",
    "KEY_SCHEMAS",
    "OWNER_REQUALIFIED",
    "REGRESSION_KINDS",
    "REPORT_SCHEMA_V1",
    "REPORT_SCHEMA_V2",
    "V1_GATE_MAPPING",
    "Amendment",
    "AmendmentError",
    "Change",
    "Evidence",
    "Key",
    "KeyCase",
    "OwnerDecision",
    "Regression",
    "RunScore",
    "effective_thresholds",
    "evidence_of",
    "freeze",
    "load_key",
    "percentile",
    "score_run",
    "sha256_of",
    "summarize_v2",
    "validate_amendment",
]


def freeze(data: bytes, publications: Mapping[str, str | None], frozen_at: str) -> bytes:
    """A frozen copy of a key: `corpus.frozen_at` and `corpus.publications` set, nothing else.

    The key must load (either schema); every pinned kind must be served
    (`publication_missing`). Keys keep their order; values are unchanged.
    """
    load_key(data)
    missing = [kind for kind in PINNED_KINDS if not publications.get(kind)]
    if missing:
        raise BenchmarkFormatError("publication_missing")
    top = _strict(data)
    assert isinstance(top, dict)  # noqa: S101 - load_key proved it
    corpus = top["corpus"]
    assert isinstance(corpus, dict)  # noqa: S101
    corpus["frozen_at"] = _text(frozen_at, "corpus_invalid", limit=64)
    corpus["publications"] = {kind: publications[kind] for kind in PINNED_KINDS}
    return (json.dumps(top, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
