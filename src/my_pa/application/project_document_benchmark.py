"""WP-PDI-7: the representative business benchmark runner (PDI-PLAT §13.1).

Runs every case of a frozen expectations file
(`domain.project_documents.benchmark`) through the same guarded reads the
capabilities serve: `project_documents.search`, `project_documents.content_search`
(lexical, hybrid or semantic as the case asks; a semantic case without a
query vector answers its labelled fallback) and the `context.prepare` /
meeting-prep gathering (`gather_project_evidence`, lexical as `context.prepare`
is). Each case runs in its own read transaction (`open_reads`; the operator
CLI's `read_only_reads` makes the database enforce it read-only), timed with a
monotonic clock around the read only. The answer is reduced to identities and
labels before scoring: no text leaves the runner, and the report holds ids,
closed codes, counts and timings only.

WP-PDI-15 (`run_benchmark_v2`): a v1 or v2 key (`benchmark_v2.Key`), each
case once per mode it asks for (`modes`), scored into `pdi-benchmark-report-v2`.
A semantic or hybrid run embeds its query *before* its read transaction
through the injected `QuerySemantics` (the CLI composes the configured local
model; tests inject a fake); without one, the read answers its labelled
fallback, reported per run as `fallback`. `run_benchmark` (v1) is unchanged.

It never writes. The synthetic run is in
`tests/database/test_project_document_benchmark.py`; the live run over an
owner-verified corpus is the operator CLI `my_pa.bootstrap.project_document_benchmark`
(runbook section 14).
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Protocol

from my_pa.application.errors import ApplicationError
from my_pa.application.project_document_context import (
    ContextQuery,
    PdiAccess,
    gather_project_evidence,
    pdi_query_text,
)
from my_pa.application.project_document_reads import (
    ContentSearchRequest,
    PassageSemantics,
    ProjectDocumentReads,
    SearchRequest,
    StatusRequest,
)
from my_pa.application.project_documents import RegistrationRefusedError, project_status
from my_pa.contracts.ports import ProjectDocumentReadRepository
from my_pa.domain.project_documents.authority_scope import SCOPE_VOCABULARY_VERSION
from my_pa.domain.project_documents.benchmark import (
    CITED,
    REFERENCE,
    BenchmarkCase,
    Expectations,
    Observation,
    ObservedHit,
    score_case,
    summarize,
)
from my_pa.domain.project_documents.benchmark_v2 import (
    Evidence,
    Key,
    RunScore,
    score_run,
    summarize_v2,
)
from my_pa.domain.project_documents.benchmark_v21 import (
    PIN_KINDS,
    PinSource,
    RunExtras,
    association_digest,
    commit_check,
    pin_drift,
    ranking_digest,
    score_run_v21,
    summarize_v21,
)
from my_pa.domain.project_documents.context_evidence import EvidenceBudget
from my_pa.domain.project_documents.contract import PublicationKind
from my_pa.domain.project_documents.lexicon import LEXICON_VERSION
from my_pa.domain.project_documents.ranking import RankingConfig
from my_pa.domain.project_documents.reads import SearchMode
from my_pa.domain.project_documents.semantic import semantic_readiness
from my_pa.domain.search.semantic_sources import PASSAGE_INDEX_VERSION

__all__ = [
    "OpenReads",
    "QuerySemantics",
    "corpus_pins",
    "run_benchmark",
    "run_benchmark_v2",
    "run_benchmark_v21",
    "served_publications",
]


class OpenReads(Protocol):
    """One read transaction's `ProjectDocumentReads`, for the session's own Principal.

    `semantic`: the query embedded ahead of the transaction (WP-PDI-15), or `None`.
    """

    def __call__(
        self, semantic: PassageSemantics | None = None
    ) -> AbstractContextManager[ProjectDocumentReads]: ...


@dataclass(frozen=True, slots=True)
class QuerySemantics:
    """WP-PDI-15: how a semantic or hybrid run embeds its query (before its transaction).

    `embed` answers the vector, or `None` when the model is absent, asleep or
    failing (the read then answers its labelled fallback).
    """

    model: str
    embed: Callable[[str], tuple[float, ...] | None]


_EVERY_READ = PdiAccess(search=True, content=True, related=True, family=True, changes=True)
_PASSAGE = "read_passage"


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _labels(hit: ObservedHit, found: object, *, presented: bool) -> ObservedHit:
    """WP-PDI-14: the hit's association labels (`ObservedHit`'s association fields).

    `presented`: the surface presents the hit as the project's evidence (a
    controlling one is then presented as controlling).
    """
    block: Mapping[str, object] = found if isinstance(found, Mapping) else {}
    # Corrective cycle 1: `authority` is the served (contextual) value and
    # `stored_authority` the decision's; an older block has only `authority`.
    authority = _text(block.get("stored_authority")) or _text(block.get("authority"))
    # WP-PDI-18: a hit is presented as controlling only by its contextual
    # authority (a scoped record out of its scope is served as supporting); a
    # block without the field is judged by its stored authority, as before.
    presented_authority = _text(block.get("contextual_authority")) or authority
    return replace(
        hit,
        association_class=_text(block.get("association_class")),
        association_authority=authority,
        association_label=_text(block.get("label")),
        presented_as_controlling=presented
        and presented_authority == "controlling"
        and block.get("evidence_role") == "subject",
        evidence_role=_text(block.get("evidence_role")),
        association_qualifier=_text(block.get("authority_qualifier")),
        association_record_id=_text(block.get("record_id")),
        association_decided_by=_text(block.get("decided_by")),
        other_projects=_links(block.get("other_projects")),
        contextual_authority=_text(block.get("contextual_authority")),
    )


def _links(value: object) -> tuple[tuple[str, str, str], ...]:
    """WP-PDI-17: the block's `other_projects` as `(project_id, class, authority)`."""
    listed = value if isinstance(value, list) else []
    return tuple(
        (
            _text(link.get("project_id")) or "",
            _text(link.get("association_class")) or "",
            _text(link.get("authority")) or "",
        )
        for link in listed
        if isinstance(link, Mapping)
    )


def _hit(hit: Mapping[str, object]) -> ObservedHit:
    observed = ObservedHit(
        drive_id=_text(hit.get("drive_id")) or "",
        item_id=_text(hit.get("item_id")) or "",
        source_etag=_text(hit.get("source_etag")),
        locator=_text(hit.get("locator")),
        evidence_kind=_text(hit.get("evidence_kind")),
        current_eligibility=_text(hit.get("current_eligibility")),
        authority=_text(hit.get("authority")),
    )
    return _labels(observed, hit.get("association"), presented=False)


def _context_hit(entry: Mapping[str, object], listed: str = CITED) -> ObservedHit:
    ref = entry.get("ref")
    ref = ref if isinstance(ref, Mapping) else {}
    passage = entry.get("content") == _PASSAGE
    observed = ObservedHit(
        drive_id=_text(ref.get("drive_id")) or "",
        item_id=_text(ref.get("item_id")) or "",
        source_etag=_text(ref.get("source_etag")),
        locator=_text(ref.get("locator")) if passage else None,
        evidence_kind="source_passage_as_captured" if passage else "indexed_metadata",
        current_eligibility=_text(entry.get("current_eligibility")),
        authority=_text(entry.get("authority")),
    )
    return replace(_labels(observed, entry.get("association"), presented=True), listed=listed)


def _size(payload: Mapping[str, object]) -> int:
    return len(json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str))


def _answer(
    reads: ProjectDocumentReads, project_id: str, case: BenchmarkCase
) -> tuple[Mapping[str, object], Sequence[ObservedHit], Sequence[ObservedHit], str | None]:
    """The answer, its observed cited hits, a context answer's labelled
    `reference_evidence` (its own list, observed by v2 only) and the mode applied."""
    if case.surface == "search":
        found = reads.search(
            SearchRequest.build(project_id=project_id, query=case.query, limit=case.limit)
        )
        hits = found.get("hits")
        return (
            found,
            [_hit(h) for h in hits if isinstance(h, Mapping)] if isinstance(hits, list) else [],
            [],
            None,
        )
    if case.surface == "content_search":
        found = reads.content_search(
            ContentSearchRequest.build(
                project_id=project_id, query=case.query, mode=case.mode, limit=case.limit
            )
        )
        hits = found.get("hits")
        observed = (
            [_hit(h) for h in hits if isinstance(h, Mapping)] if isinstance(hits, list) else []
        )
        return found, observed, [], _text(found.get("mode_applied"))
    answer = gather_project_evidence(
        lambda _key, _text_: reads,
        project_id=project_id,
        queries=(ContextQuery("q1", case.query),),
        access=_EVERY_READ,
        budget=EvidenceBudget(),
        mode=SearchMode(case.mode),
        changes=True,
    )
    evidence = answer.get("evidence")
    observed = (
        [_context_hit(e) for e in evidence if isinstance(e, Mapping)]
        if isinstance(evidence, list)
        else []
    )
    retrieval = answer.get("retrieval")
    applied = retrieval.get("mode_applied") if isinstance(retrieval, Mapping) else None
    listed = answer.get("reference_evidence")
    referenced = (
        [_context_hit(e, REFERENCE) for e in listed if isinstance(e, Mapping)]
        if isinstance(listed, list)
        else []
    )
    return answer, observed[: case.limit], referenced[: case.limit], _text(applied)


def _observe(
    open_reads: OpenReads,
    project_id: str,
    case: BenchmarkCase,
    clock: Callable[[], float],
    semantic: PassageSemantics | None = None,
    *,
    references: bool = False,
    embed_ms: float | None = None,
) -> Observation:
    """One case's answer. v2 (`references`) also keeps the labelled reference list;
    `embed_ms` (the query embedding, timed before the transaction) is added to the
    latency and reported apart."""
    before = embed_ms or 0.0
    with open_reads(semantic) as reads:
        started = clock()
        try:
            payload, hits, referenced, applied = _answer(reads, project_id, case)
        except ApplicationError as refused:
            return Observation(
                case_id=case.case_id,
                hits=(),
                response_chars=0,
                latency_ms=before + (clock() - started) * 1000,
                error=refused.code.value,
                embed_ms=embed_ms,
            )
        elapsed = before + (clock() - started) * 1000
    return Observation(
        case_id=case.case_id,
        hits=tuple(hits),
        response_chars=_size(payload),
        latency_ms=elapsed,
        explanation=_text(payload.get("explanation")),
        mode_applied=applied,
        references=tuple(referenced) if references else (),
        embed_ms=embed_ms,
        ranking_digest=_ranking_of(payload),
    )


def _ranking_of(payload: Mapping[str, object]) -> str | None:
    """WP-PDI-17: the digest of a content search's `ranking` envelope, if it has one."""
    described = payload.get("ranking")
    return ranking_digest(described) if isinstance(described, Mapping) else None


def served_publications(open_reads: OpenReads, project_id: str) -> dict[str, str | None]:
    """The project's served publication ids, per kind (one read transaction)."""
    with open_reads() as reads:
        status = reads.status(StatusRequest.build(project_id=project_id))
    return {
        kind: _text(status.get(f"{kind}_publication_id"))
        for kind in ("index", "enrichment", "content")
    }


def run_benchmark(
    expectations: Expectations,
    *,
    open_reads: OpenReads,
    project_id: str,
    clock: Callable[[], float] = time.perf_counter,
) -> dict[str, object]:
    """Every case once, scored; the report (`domain.project_documents.benchmark.summarize`)."""
    with open_reads() as reads:
        status = reads.status(StatusRequest.build(project_id=project_id))
    served = {
        kind: _text(status.get(f"{kind}_publication_id"))
        for kind in ("index", "enrichment", "content")
    }
    scores = [
        score_case(case, _observe(open_reads, project_id, case, clock))
        for case in expectations.cases
    ]
    return summarize(expectations, scores, served)


def _query_text(project_id: str, case: BenchmarkCase) -> str:
    """The query exactly as the read path parses it: the text a vector is embedded for.

    A context answer first collapses whitespace (`pdi_query_text`); both surfaces
    then parse it (`ContentSearchRequest`), so `for_query` equals what the reads check.
    """
    raw = pdi_query_text(case.query)[0] if case.surface == "context" else case.query
    try:
        return ContentSearchRequest.build(project_id=project_id, query=raw).query.text
    except ApplicationError:
        return raw  # the read refuses it anyway


def _semantic_for(
    case: BenchmarkCase,
    semantics: QuerySemantics | None,
    project_id: str,
    clock: Callable[[], float],
) -> tuple[PassageSemantics | None, float | None]:
    """The query embedded ahead of the read, and how long that took (milliseconds)."""
    if semantics is None or case.mode == "lexical" or case.surface == "search":
        return None, None
    text = _query_text(project_id, case)
    started = clock()
    vector = semantics.embed(text)
    took = (clock() - started) * 1000
    return PassageSemantics(model=semantics.model, for_query=text, query_vector=vector), took


def run_benchmark_v2(
    key: Key,
    *,
    open_reads: OpenReads,
    project_id: str,
    clock: Callable[[], float] = time.perf_counter,
    semantics: QuerySemantics | None = None,
    denominator: Mapping[str, Mapping[str, int]] | None = None,
    owner_evidence: Collection[Evidence] = (),
) -> dict[str, object]:
    """Every case once per mode, scored (`benchmark_v2.summarize_v2`).

    The amendment must already be validated (`benchmark_v2.validate_amendment`,
    which gives `denominator`, against `owner_evidence`).
    """
    served = served_publications(open_reads, project_id)
    runs = []
    for key_case in key.cases:
        for mode in key_case.modes:
            case = replace(key_case.case, mode=mode)
            semantic, embed_ms = _semantic_for(case, semantics, project_id, clock)
            seen = _observe(
                open_reads,
                project_id,
                case,
                clock,
                semantic,
                references=True,
                embed_ms=embed_ms,
            )
            runs.append(score_run(key_case, mode, seen, amended=key.change_of(key_case.case_id)))
    return summarize_v2(key, runs, served, denominator=denominator, owner_evidence=owner_evidence)


# --- WP-PDI-17: v2.1, pinned runs -----------------------------------------------------------


def corpus_pins(
    repository: ProjectDocumentReadRepository,
    *,
    principal_id: str,
    project_id: str,
    semantic_model: str | None,
    ranking: RankingConfig | None = None,
) -> dict[str, str | None]:
    """Every pinned value (`benchmark_v21.PIN_KINDS`), read cheaply in one transaction.

    Everything an operator action can change about what the reads serve, each
    computable without a semantic model (WP-PDI-17 corrective cycle 1):

    - the active publication and admission per kind (the status read's own heads)
      and each kind's `enabled` switch;
    - the registration (`registry_revision` and `registry_sha256`);
    - `presence`: every item's presence and every producer withholding (an
      operator withhold rewrites both in place, with no new admission);
    - `served`: the current item and content projections and each stored object's
      status (a rebuild, a rejoin or an invalidation);
    - `native`: the WP-PDI-12 writer's items and the mirror bindings
      `guarded_current_passages` checks at query time (a mirror pass, a source
      edit or a root disable withdraws a native object with no admission);
    - `semantic_enabled` and `semantic`: the semantic state's identity and counts
      and the project's stored chunk keys, whatever the run's modes;
    - `relations`: the derived relation and family rows, their rules and inputs;
    - `associations`: every live association head (decisions, supersessions,
      revocations, proposals);
    - `ranking`: the ranking parameters and lexicon version the reads rank with.

    `semantic_readiness` is read with `semantic_model`, else with the model the
    semantic state records, else is `None`.
    """
    pins: dict[str, str | None] = dict.fromkeys(PIN_KINDS)
    try:
        status = project_status(repository, principal_id, project_id)
    except RegistrationRefusedError:
        status = None
    switches = repository.kind_states(principal_id, project_id)
    for kind in PublicationKind:
        found = None if status is None else status.kinds.get(kind)
        pins[kind.value] = None if found is None else found.active_publication_id
        pins[f"{kind.value}_admission"] = None if found is None else found.active_admission_id
        switch = switches.get(kind)
        pins[f"{kind.value}_enabled"] = None if switch is None else str(switch.enabled).lower()
    registration = repository.registration(principal_id, project_id)
    pins["registration"] = (
        None
        if registration is None
        else f"{registration.registry_revision}:{registration.registry_sha256}"
    )
    served = repository.served_state(principal_id, project_id)
    pins["presence"] = served["presence"]
    pins["served"] = served["served"]
    pins["native"] = served["native"]
    pins["relations"] = served["relations"]
    pins["semantic"] = f"{PASSAGE_INDEX_VERSION}/{served['semantic']}"
    state = repository.semantic_state(principal_id, project_id)
    pins["semantic_enabled"] = None if state is None else str(state.enabled).lower()
    heads = repository.association_heads(principal_id, project_id, None)
    # WP-PDI-18: a head's scope is pinned with it (records are append-only, so a
    # new scope is a new record anyway; the digest also names it directly).
    pins["associations"] = association_digest(
        [(h.record_id, h.supersedes, *h.authority_scope) for h in heads]
    )
    model = semantic_model or (None if state is None else state.model)
    if model is not None:
        coverage = repository.semantic_coverage(principal_id, project_id, model=model)
        pins["semantic_readiness"] = semantic_readiness(
            switch_on=True,
            project_enabled=state is not None and state.enabled,
            eligible=coverage.eligible,
            indexed=coverage.indexed,
            last_outcome=None if state is None else state.last_outcome,
        ).value
    config = ranking if ranking is not None else RankingConfig()
    pins["ranking"] = ranking_digest(
        config.describe()
        | {"lexicon": LEXICON_VERSION, "authority_scope": SCOPE_VOCABULARY_VERSION}
    )
    return pins


def run_benchmark_v21(
    key: Key,
    *,
    open_reads: OpenReads,
    project_id: str,
    pins: PinSource,
    commit: str | None,
    receipt_sha256: str | None,
    now: Callable[[], datetime],
    clock: Callable[[], float] = time.perf_counter,
    semantics: QuerySemantics | None = None,
    denominator: Mapping[str, Mapping[str, int]] | None = None,
    owner_evidence: Collection[Evidence] = (),
    build: tuple[str | None, str] = (None, "unavailable"),
) -> dict[str, object]:
    """Every case once per mode, pinned (`benchmark_v21.summarize_v21`).

    The pins are read at the start and again after every observation; a content
    search's own ranking digest must also be the pinned one. On the first drift
    the run stops: the drifted observation is not scored, and the partial report
    names the drift (`run.drift`) and is never qualified (`corpus_drift`).
    """
    started_at = now()
    start = dict(pins())
    served = served_publications(open_reads, project_id)
    scored: list[tuple[RunScore, RunExtras]] = []
    drift: dict[str, object] | None = None
    checked = 0
    latest = start
    for key_case in key.cases:
        for mode in key_case.modes:
            case = replace(key_case.case, mode=mode)
            semantic, embed_ms = _semantic_for(case, semantics, project_id, clock)
            seen = _observe(
                open_reads, project_id, case, clock, semantic, references=True, embed_ms=embed_ms
            )
            latest = dict(pins())
            checked += 1
            kinds = pin_drift(start, latest)
            if seen.ranking_digest is not None and seen.ranking_digest != start.get("ranking"):
                kinds = sorted({*kinds, "ranking_served"})
            if kinds:
                drift = {
                    "case_id": case.case_id,
                    "mode": mode,
                    "observation": checked,
                    "kinds": kinds,
                }
                break
            scored.append(
                score_run_v21(key_case, mode, seen, amended=key.change_of(key_case.case_id))
            )
        if drift is not None:
            break
    record = {
        "commit": commit,
        "build_commit": {"value": build[0], "source": build[1]},
        "commit_check": commit_check(commit, build[0]),
        "started_at": started_at.isoformat(),
        "ended_at": now().isoformat(),
        "pins": start,
        "end_pins": latest,
        "observations_checked": checked,
        "drift": drift,
        "state": "corpus_drift" if drift is not None else "pinned",
        "validation_receipt_sha256": receipt_sha256,
    }
    report = summarize_v21(
        key,
        scored,
        served,
        run_record=record,
        denominator=denominator,
        owner_evidence=owner_evidence,
    )
    if drift is not None:
        report["aborted"] = "corpus_drift"
    return report
