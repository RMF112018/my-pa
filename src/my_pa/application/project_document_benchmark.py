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
from my_pa.domain.project_documents.benchmark import (
    BenchmarkCase,
    Expectations,
    Observation,
    ObservedHit,
    score_case,
    summarize,
)
from my_pa.domain.project_documents.benchmark_v2 import Evidence, Key, score_run, summarize_v2
from my_pa.domain.project_documents.context_evidence import EvidenceBudget
from my_pa.domain.project_documents.reads import SearchMode

__all__ = [
    "OpenReads",
    "QuerySemantics",
    "run_benchmark",
    "run_benchmark_v2",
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
    authority = _text(block.get("authority"))
    return replace(
        hit,
        association_class=_text(block.get("association_class")),
        association_authority=authority,
        association_label=_text(block.get("label")),
        presented_as_controlling=presented
        and authority == "controlling"
        and block.get("evidence_role") == "subject",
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


def _context_hit(entry: Mapping[str, object]) -> ObservedHit:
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
    return _labels(observed, entry.get("association"), presented=True)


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
        [_context_hit(e) for e in listed if isinstance(e, Mapping)]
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
    )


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
