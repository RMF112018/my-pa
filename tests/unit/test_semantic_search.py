"""WP-LMR-2: `knowledge.semantic_search` over in-memory fakes.

The per-kind admission map, request validation, the `unavailable` answer, the
best-per-source answer and the stale drop. The database tests prove `nearest()`
and the whole handler against real rows; every text here is synthetic.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest

from my_pa.application.commands import SemanticSearch
from my_pa.application.errors import (
    InvalidRequestError,
    SafeDetail,
    UnavailableError,
)
from my_pa.application.semantic_search import (
    MAX_LIMIT,
    REQUESTABLE_KINDS,
    SEARCHABLE_KINDS,
    SNIPPET_CHARS,
    SOURCE_KIND_READS,
    ExclusionReason,
    KindAdmission,
    PreparedQuery,
    SemanticSearchRequest,
    admit_kinds,
    bound_snippet,
    prepare_query,
    semantic_search,
)
from my_pa.contracts.local_model import (
    EmbedRequest,
    EmbedResult,
    JudgeRequest,
    JudgeResult,
    LocalModelBadOutput,
    LocalModelUnavailable,
)
from my_pa.domain.identity.operation import Capability
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.search.semantic_sources import (
    INDEXED_KINDS,
    SemanticSourceKind,
    SourceDocument,
    document_chunks,
)

PRINCIPAL = "prn_semanticunit01"
MODEL = "embedder:test"
K = SemanticSourceKind
ALL_SERVED = frozenset(Capability)


def _request(**overrides: object) -> SemanticSearchRequest:
    values: dict[str, object] = {
        "query": "slab pour delayed by rain",
        "source_kinds": None,
        "project_id": None,
        "from_utc": None,
        "to_utc": None,
        "include_derived": False,
        "limit": 10,
    }
    values.update(overrides)
    return SemanticSearchRequest.build(**values)  # type: ignore[arg-type]


# --- the admission map ---------------------------------------------------------------


def test_every_source_kind_names_the_read_capability_that_governs_it() -> None:
    # WP-SUS-2: `standup_item` (indexed since WP-SUS-1) is governed by the pack read.
    # WP-PDI-4: `project_document_passage` is read only by
    # `project_documents.content_search`, never by this search.
    assert set(SOURCE_KIND_READS) == set(SemanticSourceKind) - {K.PROJECT_DOCUMENT_PASSAGE}
    assert SOURCE_KIND_READS == {
        K.COMMUNICATION_MESSAGE: Capability.COMMUNICATIONS_READ,
        K.MEETING: Capability.MEETINGS_READ,
        K.MEETING_NOTE: Capability.MEETINGS_READ,
        K.MEETING_PREP: Capability.MEETINGS_READ,
        K.MEETING_TRANSCRIPT: Capability.MEETINGS_RECORD_READ,
        K.CONSTRAINT: Capability.CONSTRAINTS_READ,
        K.TASK: Capability.TASKS_READ,
        K.CAPTURE: Capability.CAPTURE_READ,
        K.ENTITY: Capability.ENTITIES_GET,
        K.KNOWLEDGE_ASSERTION: Capability.KNOWLEDGE_ASSERTIONS_READ,
        K.MANAGED_DOCUMENT: Capability.DOCUMENTS_READ,
        K.FILE: Capability.FILES_PREVIEW,
        K.INTELLIGENCE_ARTIFACT: Capability.REPORTS_READ,
        K.SCHEDULE_ACTIVITY: Capability.SCHEDULE_P6_ACTIVITIES_LIST,
        K.STANDUP_ITEM: Capability.STANDUP_SIGNALS_PACK,
    }
    # The search's own grant never stands in for a kind's read.
    assert Capability.KNOWLEDGE_SEMANTIC_SEARCH not in SOURCE_KIND_READS.values()


def test_a_local_caller_searches_every_indexed_kind_the_build_serves() -> None:
    admission = admit_kinds(None, served=ALL_SERVED, grants=None, remote=False)
    # WP-PDI-4: the PDI passage kind is indexed by its own step, never searched here.
    assert admission.searched == tuple(
        kind for kind in INDEXED_KINDS if kind is not K.PROJECT_DOCUMENT_PASSAGE
    )
    assert set(admission.excluded) == {
        (K.MANAGED_DOCUMENT, ExclusionReason.NOT_INDEXED),
        (K.FILE, ExclusionReason.NOT_INDEXED),
    }


def test_a_standup_item_is_searchable_only_with_the_pack_read() -> None:
    """WP-SUS-2: `standup_item` is governed by `standup_signals.pack`, never by search alone."""
    assert K.STANDUP_ITEM in SEARCHABLE_KINDS
    enum = SemanticSearch.mcp_payload_properties["source_kinds"]["items"]["enum"]  # type: ignore[index]
    assert "standup_item" in enum
    # WP-PDI-6: the published enum is every searchable kind, then the opt-in kinds.
    assert enum == [kind.value for kind in REQUESTABLE_KINDS]
    search = (Capability.KNOWLEDGE_SEMANTIC_SEARCH, Purpose.SEMANTIC_SEARCH_READ)
    bare = admit_kinds([K.STANDUP_ITEM], served=ALL_SERVED, grants=frozenset({search}), remote=True)
    assert bare.searched == ()
    assert bare.excluded == ((K.STANDUP_ITEM, ExclusionReason.NOT_GRANTED),)
    granted = admit_kinds(
        [K.STANDUP_ITEM],
        served=ALL_SERVED,
        grants=frozenset({search, (Capability.STANDUP_SIGNALS_PACK, Purpose.STANDUP_SIGNALS_READ)}),
        remote=True,
    )
    assert granted.searched == (K.STANDUP_ITEM,)
    unserved = admit_kinds(
        [K.STANDUP_ITEM],
        served=ALL_SERVED - {Capability.STANDUP_SIGNALS_PACK},
        grants=None,
        remote=False,
    )
    assert unserved.excluded == ((K.STANDUP_ITEM, ExclusionReason.NOT_SERVED),)


def test_a_kind_whose_read_is_not_served_is_excluded() -> None:
    served = ALL_SERVED - {Capability.COMMUNICATIONS_READ}
    admission = admit_kinds(
        [K.COMMUNICATION_MESSAGE, K.TASK], served=served, grants=None, remote=False
    )
    assert admission.searched == (K.TASK,)
    assert admission.excluded == ((K.COMMUNICATION_MESSAGE, ExclusionReason.NOT_SERVED),)


def test_a_remote_caller_searches_only_the_kinds_it_holds_reads_for() -> None:
    grants = frozenset(
        {
            (Capability.KNOWLEDGE_SEMANTIC_SEARCH, Purpose.SEMANTIC_SEARCH_READ),
            (Capability.MEETINGS_READ, Purpose.MEETING_READ),
            (Capability.TASKS_READ, Purpose.TASK_READ),
        }
    )
    admission = admit_kinds(None, served=ALL_SERVED, grants=grants, remote=True)
    assert admission.searched == (K.MEETING, K.MEETING_NOTE, K.MEETING_PREP, K.TASK)
    excluded = dict(admission.excluded)
    assert excluded[K.MEETING_TRANSCRIPT] == ExclusionReason.NOT_GRANTED
    assert excluded[K.COMMUNICATION_MESSAGE] == ExclusionReason.NOT_GRANTED
    assert excluded[K.FILE] == ExclusionReason.NOT_INDEXED


def test_a_read_grant_for_a_purpose_it_does_not_permit_admits_nothing() -> None:
    grants = frozenset({(Capability.TASKS_READ, Purpose.MEETING_READ)})
    admission = admit_kinds([K.TASK], served=ALL_SERVED, grants=grants, remote=True)
    assert admission.searched == ()
    assert admission.excluded == ((K.TASK, ExclusionReason.NOT_GRANTED),)


def test_a_remote_transport_without_a_grant_set_admits_no_kind() -> None:
    admission = admit_kinds(None, served=ALL_SERVED, grants=None, remote=True)
    assert admission.searched == ()
    assert {reason for _kind, reason in admission.excluded} == {
        ExclusionReason.NOT_GRANTED,
        ExclusionReason.NOT_INDEXED,
    }


def test_a_kind_requested_twice_is_admitted_once() -> None:
    admission = admit_kinds([K.TASK, K.TASK], served=ALL_SERVED, grants=None, remote=False)
    assert admission.searched == (K.TASK,)


# --- validation ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "detail"),
    [
        ({"query": ""}, SafeDetail.QUERY),
        ({"query": "   "}, SafeDetail.QUERY),
        ({"query": "x" * 2001}, SafeDetail.QUERY),
        ({"query": 7}, SafeDetail.QUERY),
        ({"source_kinds": ()}, SafeDetail.SOURCE_KINDS),
        ({"source_kinds": ("mail",)}, SafeDetail.SOURCE_KINDS),
        ({"source_kinds": (3,)}, SafeDetail.SOURCE_KINDS),
        ({"project_id": ""}, SafeDetail.PROJECT_ID),
        ({"from_utc": datetime(2026, 1, 1)}, SafeDetail.FROM_UTC),
        ({"to_utc": "2026-01-01T00:00:00Z"}, SafeDetail.TO_UTC),
        (
            {
                "from_utc": datetime(2026, 2, 1, tzinfo=UTC),
                "to_utc": datetime(2026, 1, 1, tzinfo=UTC),
            },
            SafeDetail.FROM_UTC,
        ),
        ({"include_derived": "yes"}, SafeDetail.INCLUDE_DERIVED),
        ({"limit": 0}, SafeDetail.LIMIT),
        ({"limit": MAX_LIMIT + 1}, SafeDetail.LIMIT),
        ({"limit": True}, SafeDetail.LIMIT),
    ],
)
def test_a_bad_field_is_invalid_request_naming_it(
    overrides: dict[str, object], detail: SafeDetail
) -> None:
    with pytest.raises(InvalidRequestError) as raised:
        _request(**overrides)
    assert detail in raised.value.safe_details


def test_an_unknown_kind_lists_the_vocabulary() -> None:
    with pytest.raises(InvalidRequestError) as raised:
        _request(source_kinds=("mail",))
    # WP-PDI-6: the opt-in passage kind is requestable (last), never a default.
    assert raised.value.allowed_values[SafeDetail.SOURCE_KINDS] == tuple(
        kind.value for kind in REQUESTABLE_KINDS
    )


def test_the_command_validates_and_defaults() -> None:
    command = SemanticSearch(query="rain delay")
    assert command.limit == 10
    assert command.include_derived is False
    assert command.capability is Capability.KNOWLEDGE_SEMANTIC_SEARCH
    assert command.search_request().source_kinds is None
    assert SemanticSearch(query="x", source_kinds=("task",)).search_request().source_kinds == (
        K.TASK,
    )
    with pytest.raises(InvalidRequestError):
        SemanticSearch(query="x", limit=26)


# --- the search ----------------------------------------------------------------------


class _Model:
    def __init__(
        self, *, up: bool = True, fail: Exception | None = None, vector: Sequence[float] = (1.0,)
    ) -> None:
        self.up = up
        self.fail = fail
        self.vector = tuple(vector)
        self.requests: list[EmbedRequest] = []
        self.probes: list[bool] = []

    def available(self, *, fresh: bool = False) -> bool:
        self.probes.append(fresh)
        return self.up

    def embed(self, request: EmbedRequest) -> EmbedResult:
        self.requests.append(request)
        if self.fail is not None:
            raise self.fail
        return EmbedResult(
            vectors=(self.vector,), model=MODEL, dims=len(self.vector), truncated=(False,)
        )

    def judge(self, request: JudgeRequest) -> JudgeResult:
        raise AssertionError("semantic search never asks for a judgement")


@dataclass(frozen=True)
class _Hit:
    source_kind: str
    source_id: str
    source_version: str
    chunk_no: int
    score: float
    text_digest: str
    item_time: datetime | None = None
    project_id: str | None = None
    locator: Mapping[str, object] | None = None
    derived: bool = False


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass
class _Index:
    hits: list[_Hit]
    documents: dict[tuple[SemanticSourceKind, str], SourceDocument]
    nearest_calls: list[dict[str, object]] = field(default_factory=list)
    load_calls: list[tuple[SemanticSourceKind, tuple[str, ...], bool]] = field(default_factory=list)

    def nearest(
        self, principal_id: str, query_vector: Sequence[float], **kwargs: object
    ) -> list[_Hit]:
        self.nearest_calls.append({"principal_id": principal_id, "vector": query_vector, **kwargs})
        return list(self.hits)

    def load_sources(
        self,
        principal_id: str,
        kind: SemanticSourceKind,
        source_ids: Sequence[str],
        *,
        remote: bool = False,
    ) -> list[SourceDocument]:
        self.load_calls.append((kind, tuple(source_ids), remote))
        return [self.documents[(kind, sid)] for sid in source_ids if (kind, sid) in self.documents]


def _task(source_id: str, version: str, title: str, body: str = "") -> SourceDocument:
    return SourceDocument(
        kind=K.TASK,
        source_id=source_id,
        source_version=version,
        title=title,
        body=body,
        derived=False,
    )


def _hit_for(document: SourceDocument, score: float, *, chunk_no: int = 0) -> _Hit:
    text = document_chunks(document)[chunk_no].text
    return _Hit(
        source_kind=document.kind.value,
        source_id=document.source_id,
        source_version=document.source_version,
        chunk_no=chunk_no,
        score=score,
        text_digest=_digest(text),
    )


def _session(index: _Index) -> Callable[[], AbstractContextManager[_Index]]:
    @contextmanager
    def session() -> Iterator[_Index]:
        yield index

    return session


def _search(
    index: _Index | None,
    model: _Model | None,
    *,
    admission: KindAdmission | None = None,
    remote: bool = False,
    prepared: PreparedQuery | None = None,
    **overrides: object,
) -> dict[str, object]:
    return semantic_search(
        _request(**overrides),
        principal_id=PRINCIPAL,
        admission=admission or KindAdmission(searched=(K.TASK,), excluded=()),
        model=model,
        embed_model=MODEL,
        index=_session(index) if index is not None else None,
        remote=remote,
        prepared=prepared,
    )


def test_the_query_is_embedded_raw_and_compared_under_the_configured_model() -> None:
    model = _Model(vector=(0.6, 0.8))
    index = _Index(hits=[], documents={})
    payload = _search(
        index,
        model,
        project_id="prj_abcdefgh01",
        include_derived=True,
        from_utc=datetime(2026, 1, 1, tzinfo=UTC),
    )
    [request] = model.requests
    assert request.texts == ("slab pour delayed by rain",)
    assert request.purpose == "search"
    [call] = index.nearest_calls
    assert call["vector"] == (0.6, 0.8)
    assert call["model"] == MODEL
    assert call["source_kinds"] == (K.TASK,)
    assert call["project_id"] == "prj_abcdefgh01"
    assert call["include_derived"] is True
    assert call["from_utc"] == datetime(2026, 1, 1, tzinfo=UTC)
    assert call["best_per_source"] is True
    assert payload["hits"] == []
    assert payload["model"] == MODEL


def test_hits_carry_a_bounded_snippet_in_score_order_up_to_the_limit() -> None:
    long_body = " ".join(["concrete"] * 200)
    first = _task("tsk_a0000001", "1", "Pour slab", long_body)
    second = _task("tsk_a0000002", "4", "Rain plan")
    third = _task("tsk_a0000003", "2", "Crane")
    index = _Index(
        hits=[_hit_for(first, 0.91234), _hit_for(second, 0.7), _hit_for(third, 0.5)],
        documents={(K.TASK, d.source_id): d for d in (first, second, third)},
    )
    payload = _search(index, _Model(), limit=2)
    hits = payload["hits"]
    assert isinstance(hits, list)
    assert [hit["source_id"] for hit in hits] == ["tsk_a0000001", "tsk_a0000002"]
    assert hits[0]["score"] == 0.9123
    assert len(hits[0]["snippet"]) <= SNIPPET_CHARS
    assert hits[0]["snippet"].startswith("Pour slab concrete")
    assert hits[0]["snippet"].endswith("…")
    assert hits[1]["snippet"] == "Rain plan"
    assert set(hits[0]) == {
        "source_kind",
        "source_id",
        "chunk_no",
        "score",
        "snippet",
        "derived",
        "item_time",
        "project_id",
        "locator",
    }
    assert payload["stale_dropped"] == 0
    # The candidates asked for leave room for stale drops.
    assert index.nearest_calls[0]["limit"] == 4


def test_a_hit_whose_source_moved_on_or_vanished_or_mismatches_is_dropped() -> None:
    fresh = _task("tsk_b0000001", "3", "Fresh")
    moved = _task("tsk_b0000002", "5", "Moved")
    edited = _task("tsk_b0000003", "1", "Edited in place")
    gone = _task("tsk_b0000004", "1", "Gone")
    stale_moved = _hit_for(_task("tsk_b0000002", "4", "Moved"), 0.9)
    wrong_digest = _Hit(
        source_kind="task",
        source_id=edited.source_id,
        source_version="1",
        chunk_no=0,
        score=0.8,
        text_digest=_digest("what it said before"),
    )
    short = _task("tsk_b0000005", "3", "One chunk only")
    out_of_range = _Hit(
        source_kind="task",
        source_id=short.source_id,
        source_version="3",
        chunk_no=5,
        score=0.95,
        text_digest=_digest("One chunk only"),
    )
    index = _Index(
        hits=[out_of_range, stale_moved, wrong_digest, _hit_for(gone, 0.7), _hit_for(fresh, 0.6)],
        documents={(K.TASK, d.source_id): d for d in (fresh, moved, edited, short)},
    )
    payload = _search(index, _Model())
    hits = payload["hits"]
    assert isinstance(hits, list)
    assert [hit["source_id"] for hit in hits] == ["tsk_b0000001"]
    assert payload["stale_dropped"] == 4


def test_a_stale_hit_never_shows_its_text_and_fresh_ones_still_answer() -> None:
    fresh = _task("tsk_c0000001", "3", "Fresh text")
    moved = _task("tsk_c0000002", "5", "New text")
    index = _Index(
        hits=[_hit_for(_task("tsk_c0000002", "4", "Old text"), 0.9), _hit_for(fresh, 0.6)],
        documents={(K.TASK, d.source_id): d for d in (fresh, moved)},
    )
    payload = _search(index, _Model())
    assert payload["hits"] == [
        {
            "source_kind": "task",
            "source_id": "tsk_c0000001",
            "chunk_no": 0,
            "score": 0.6,
            "snippet": "Fresh text",
            "derived": False,
            "item_time": None,
            "project_id": None,
            "locator": None,
        }
    ]
    assert payload["stale_dropped"] == 1


def test_a_remote_caller_rebuilds_snippets_under_remote_withholding() -> None:
    index = _Index(hits=[_hit_for(_task("tsk_d0000001", "1", "x"), 0.5)], documents={})
    _search(index, _Model(), remote=True)
    assert index.load_calls == [(K.TASK, ("tsk_d0000001",), True)]
    # The index read filters withheld assertions itself (review nit 3).
    [call] = index.nearest_calls
    assert call["remote"] is True


def test_a_local_caller_reads_the_index_unfiltered() -> None:
    index = _Index(hits=[], documents={})
    _search(index, _Model())
    [call] = index.nearest_calls
    assert call["remote"] is False


def test_each_search_takes_a_fresh_probe_before_it_embeds() -> None:
    model = _Model()
    _search(_Index(hits=[], documents={}), model)
    assert model.probes == [True]


def test_a_prepared_query_is_used_without_asking_the_model_again() -> None:
    model = _Model(vector=(0.6, 0.8))
    prepared = prepare_query(model, "slab pour delayed by rain")
    assert prepared.vector == (0.6, 0.8)
    model.requests.clear()
    index = _Index(hits=[], documents={})
    _search(index, model, prepared=prepared)
    assert model.requests == []
    [call] = index.nearest_calls
    assert call["vector"] == (0.6, 0.8)


@pytest.mark.parametrize(
    "model",
    [
        None,
        _Model(up=False),
        _Model(fail=LocalModelUnavailable("timeout")),
        _Model(fail=LocalModelBadOutput("shape")),
    ],
    ids=["not_composed", "asleep", "past_the_query_deadline", "bad_output"],
)
def test_a_query_that_could_not_be_prepared_is_unavailable(model: _Model | None) -> None:
    prepared = prepare_query(model, "slab pour delayed by rain")
    assert prepared.vector is None
    live = _Model()
    index = _Index(hits=[], documents={})
    with pytest.raises(UnavailableError) as raised:
        _search(index, live, prepared=prepared)
    assert raised.value.safe_details == (SafeDetail.LOCAL_MODEL, SafeDetail.USE_KEYWORD_SEARCH)
    assert live.requests == []  # not retried inside the transaction
    assert index.nearest_calls == []


def test_a_prepared_vector_for_another_query_is_not_used() -> None:
    model = _Model(vector=(1.0, 0.0))
    stale = PreparedQuery(for_query="some other text", vector=(0.0, 1.0))
    index = _Index(hits=[], documents={})
    _search(index, model, prepared=stale)
    assert [request.texts for request in model.requests] == [("slab pour delayed by rain",)]
    [call] = index.nearest_calls
    assert call["vector"] == (1.0, 0.0)


def test_no_admitted_kind_answers_empty_without_asking_the_model() -> None:
    model = _Model()
    admission = KindAdmission(searched=(), excluded=((K.TASK, ExclusionReason.NOT_GRANTED),))
    payload = _search(None, model, admission=admission)
    assert model.requests == []
    assert payload["hits"] == []
    assert payload["searched_kinds"] == []
    assert payload["excluded_kinds"] == [{"source_kind": "task", "reason": "not_granted"}]


@pytest.mark.parametrize(
    "model",
    [
        None,
        _Model(up=False),
        _Model(fail=LocalModelUnavailable("timeout")),
        _Model(fail=LocalModelBadOutput("shape")),
    ],
    ids=["not_composed", "asleep", "unreachable_or_timeout", "bad_output"],
)
def test_no_model_answer_is_unavailable_pointing_at_keyword_search(model: _Model | None) -> None:
    index = _Index(hits=[], documents={})
    with pytest.raises(UnavailableError) as raised:
        _search(index, model)
    assert raised.value.safe_details == (SafeDetail.LOCAL_MODEL, SafeDetail.USE_KEYWORD_SEARCH)
    assert index.nearest_calls == []


def test_no_index_is_unavailable() -> None:
    with pytest.raises(UnavailableError):
        _search(None, _Model())


def test_the_item_time_is_an_iso_instant() -> None:
    document = _task("tsk_e0000001", "1", "Dated")
    hit = _hit_for(document, 0.4)
    at = datetime(2026, 11, 30, 14, 0, tzinfo=UTC)
    dated = _Hit(**{**hit.__dict__, "item_time": at, "project_id": "prj_abcdefgh01"})
    index = _Index(hits=[dated], documents={(K.TASK, document.source_id): document})
    payload = _search(index, _Model(), to_utc=at + timedelta(days=1))
    hits = payload["hits"]
    assert isinstance(hits, list)
    assert hits[0]["item_time"] == "2026-11-30T14:00:00+00:00"
    assert hits[0]["project_id"] == "prj_abcdefgh01"


def test_bound_snippet_collapses_whitespace_and_cuts_at_a_word() -> None:
    assert bound_snippet("a\n\n b\t c") == "a b c"
    text = ("word " * 200).strip()
    snippet = bound_snippet(text)
    assert len(snippet) <= SNIPPET_CHARS
    assert snippet.endswith("word…")
    assert len(bound_snippet("x" * 1000)) == SNIPPET_CHARS
