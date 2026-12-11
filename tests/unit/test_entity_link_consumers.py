"""WP-ELR-2a: the two entity link consumers over in-memory fakes.

`knowledge.semantic_search`'s entity filter (validation, the mention-free default,
the `not_linkable` exclusion, the prefilter's arguments and a request without a
filter left exactly as before) and `knowledge.entity_links.read` (validation,
defaults, the cursor, counts, labels and `not_found`). The database tests prove
both against real rows; every value here is synthetic.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime

import pytest

from my_pa.adapters.normalization import _BUILDERS
from my_pa.application.commands import ReadEntityLinks, SemanticSearch
from my_pa.application.entity_link_reads import (
    DEFAULT_LIMIT,
    LABEL_CHARS,
    MAX_LIMIT,
    EntityLinksReadRequest,
    decode_cursor,
    encode_cursor,
    read_entity_links,
)
from my_pa.application.errors import InvalidRequestError, NotFoundError, SafeDetail
from my_pa.application.semantic_search import (
    MAX_ENTITY_IDS,
    ExclusionReason,
    KindAdmission,
    SemanticSearchRequest,
    admit_kinds,
    entity_filter_admission,
    semantic_search,
)
from my_pa.contracts.local_model import EmbedRequest, EmbedResult, JudgeRequest, JudgeResult
from my_pa.domain.identity.operation import Capability
from my_pa.domain.search.entity_links import (
    DEFAULT_CONSUMER_ROLES,
    LINKED_KINDS,
    EntityLinkRow,
    EntityLinkSubject,
    LinkPosition,
    LinkRole,
)
from my_pa.domain.search.semantic_sources import SemanticSourceKind

K = SemanticSourceKind
PRINCIPAL = "prn_elrconsumer01"
ENTITY = "ent_elrconsumer01"
OTHER_ENTITY = "ent_elrconsumer02"
MODEL = "embedder:test"
PARTICIPANT_ROLES = tuple(role.value for role in LinkRole if role is not LinkRole.MENTION)


# --- the default roles ------------------------------------------------------------------


def test_the_default_roles_are_every_role_but_mention() -> None:
    assert LinkRole.MENTION not in DEFAULT_CONSUMER_ROLES
    assert set(DEFAULT_CONSUMER_ROLES) | {LinkRole.MENTION} == set(LinkRole)
    assert tuple(r for r in LinkRole if r is not LinkRole.MENTION) == DEFAULT_CONSUMER_ROLES


# --- semantic search: the request -----------------------------------------------------


def _request(**overrides: object) -> SemanticSearchRequest:
    values: dict[str, object] = {
        "query": "crane schedule",
        "source_kinds": None,
        "project_id": None,
        "from_utc": None,
        "to_utc": None,
        "include_derived": False,
        "limit": 10,
    }
    values.update(overrides)
    return SemanticSearchRequest.build(**values)  # type: ignore[arg-type]


def test_no_entity_filter_leaves_the_request_unfiltered() -> None:
    request = _request()
    assert request.entity_ids is None
    assert request.link_roles is None


def test_an_entity_filter_defaults_to_the_participant_roles() -> None:
    request = _request(entity_ids=[ENTITY])
    assert request.entity_ids == (ENTITY,)
    assert request.link_roles == DEFAULT_CONSUMER_ROLES


def test_mention_is_read_only_when_named() -> None:
    request = _request(entity_ids=[ENTITY], link_roles=["mention", "sender"])
    # Enum order, whatever order the caller named them in.
    assert request.link_roles == (LinkRole.SENDER, LinkRole.MENTION)


@pytest.mark.parametrize(
    ("overrides", "detail"),
    [
        ({"entity_ids": []}, SafeDetail.ENTITY_IDS),
        ({"entity_ids": "ent_elrconsumer01"}, SafeDetail.ENTITY_IDS),
        ({"entity_ids": ["prj_abcdefgh01"]}, SafeDetail.ENTITY_IDS),
        ({"entity_ids": ["ent_short"]}, SafeDetail.ENTITY_IDS),
        ({"entity_ids": [ENTITY, ENTITY]}, SafeDetail.ENTITY_IDS),
        ({"entity_ids": [7]}, SafeDetail.ENTITY_IDS),
        (
            {"entity_ids": [f"ent_elrconsumer{n:02d}" for n in range(MAX_ENTITY_IDS + 1)]},
            SafeDetail.ENTITY_IDS,
        ),
        ({"entity_ids": [ENTITY], "link_roles": []}, SafeDetail.LINK_ROLES),
        ({"entity_ids": [ENTITY], "link_roles": ["boss"]}, SafeDetail.LINK_ROLES),
        ({"entity_ids": [ENTITY], "link_roles": ["cc", "cc"]}, SafeDetail.LINK_ROLES),
        ({"entity_ids": [ENTITY], "link_roles": "sender"}, SafeDetail.LINK_ROLES),
        # Only an array: a mapping, a set or a number is refused before it is read.
        ({"entity_ids": {ENTITY: 1}}, SafeDetail.ENTITY_IDS),
        ({"entity_ids": {ENTITY}}, SafeDetail.ENTITY_IDS),
        ({"entity_ids": 7}, SafeDetail.ENTITY_IDS),
        ({"entity_ids": [ENTITY], "link_roles": {"sender": 1}}, SafeDetail.LINK_ROLES),
        ({"entity_ids": [ENTITY], "link_roles": 3}, SafeDetail.LINK_ROLES),
        # Roles without entities would be silently ignored: refused.
        ({"link_roles": ["sender"]}, SafeDetail.LINK_ROLES),
    ],
)
def test_a_bad_entity_filter_is_invalid_request_naming_it(
    overrides: dict[str, object], detail: SafeDetail
) -> None:
    with pytest.raises(InvalidRequestError) as raised:
        _request(**overrides)
    assert detail in raised.value.safe_details


def test_ten_entities_is_the_most_one_filter_names() -> None:
    ids = [f"ent_elrconsumer{n:02d}" for n in range(MAX_ENTITY_IDS)]
    assert _request(entity_ids=ids).entity_ids == tuple(ids)


def test_the_command_carries_the_filter_through_the_transport_normalizer() -> None:
    command = _BUILDERS[Capability.KNOWLEDGE_SEMANTIC_SEARCH](
        {"query": "crane", "entity_ids": [ENTITY], "link_roles": ["mention"]}
    )
    assert isinstance(command, SemanticSearch)
    request = command.search_request()
    assert request.entity_ids == (ENTITY,)
    assert request.link_roles == (LinkRole.MENTION,)
    schema = SemanticSearch.mcp_payload_properties
    assert schema["entity_ids"]["maxItems"] == MAX_ENTITY_IDS  # type: ignore[index]
    assert set(schema["link_roles"]["items"]["enum"]) == {r.value for r in LinkRole}  # type: ignore[index]


# --- semantic search: the admission and the call ---------------------------------------


def test_kinds_that_carry_no_links_move_to_excluded_as_not_linkable() -> None:
    admission = KindAdmission(
        searched=(K.COMMUNICATION_MESSAGE, K.ENTITY, K.FILE, K.TASK, K.MANAGED_DOCUMENT),
        excluded=((K.MEETING, ExclusionReason.NOT_GRANTED),),
    )
    filtered = entity_filter_admission(admission)
    assert filtered.searched == (K.COMMUNICATION_MESSAGE, K.TASK)
    assert filtered.excluded == (
        (K.MEETING, ExclusionReason.NOT_GRANTED),
        (K.ENTITY, ExclusionReason.NOT_LINKABLE),
        (K.FILE, ExclusionReason.NOT_LINKABLE),
        (K.MANAGED_DOCUMENT, ExclusionReason.NOT_LINKABLE),
    )
    assert set(LINKED_KINDS).isdisjoint({K.ENTITY, K.FILE, K.MANAGED_DOCUMENT})


class _Model:
    def __init__(self) -> None:
        self.requests: list[EmbedRequest] = []

    def available(self, *, fresh: bool = False) -> bool:
        return True

    def embed(self, request: EmbedRequest) -> EmbedResult:
        self.requests.append(request)
        return EmbedResult(vectors=((1.0,),), model=MODEL, dims=1, truncated=(False,))

    def judge(self, request: JudgeRequest) -> JudgeResult:
        raise AssertionError("never asked")


@dataclass
class _Index:
    calls: list[dict[str, object]] = field(default_factory=list)

    def nearest(
        self, principal_id: str, query_vector: Sequence[float], **kw: object
    ) -> list[object]:
        self.calls.append(dict(kw))
        return []

    def load_sources(self, *args: object, **kwargs: object) -> list[object]:
        return []


def _session(index: _Index) -> Callable[[], AbstractContextManager[_Index]]:
    @contextmanager
    def session() -> Iterator[_Index]:
        yield index

    return session


def _search(
    index: _Index, model: _Model, searched: tuple[SemanticSourceKind, ...], **overrides: object
) -> dict[str, object]:
    return semantic_search(
        _request(**overrides),
        principal_id=PRINCIPAL,
        admission=KindAdmission(searched=searched, excluded=()),
        model=model,  # type: ignore[arg-type]
        embed_model=MODEL,
        index=_session(index),  # type: ignore[arg-type]
        remote=False,
    )


def test_without_a_filter_the_index_call_and_answer_are_unchanged() -> None:
    index = _Index()
    payload = _search(index, _Model(), (K.TASK, K.ENTITY))
    [call] = index.calls
    assert "entity_ids" not in call
    assert "link_roles" not in call
    assert call["source_kinds"] == (K.TASK, K.ENTITY)
    assert set(payload) == {"model", "searched_kinds", "excluded_kinds", "hits", "stale_dropped"}
    assert payload["excluded_kinds"] == []


def test_a_filter_prefilters_by_the_default_roles_and_names_itself() -> None:
    index = _Index()
    payload = _search(index, _Model(), (K.TASK, K.ENTITY), entity_ids=[ENTITY, OTHER_ENTITY])
    [call] = index.calls
    assert call["entity_ids"] == (ENTITY, OTHER_ENTITY)
    assert call["link_roles"] == PARTICIPANT_ROLES
    assert "mention" not in call["link_roles"]  # type: ignore[operator]
    assert call["source_kinds"] == (K.TASK,)
    assert payload["searched_kinds"] == ["task"]
    assert payload["excluded_kinds"] == [{"source_kind": "entity", "reason": "not_linkable"}]
    assert payload["entity_filter"] == {
        "entity_ids": [ENTITY, OTHER_ENTITY],
        "link_roles": list(PARTICIPANT_ROLES),
    }


def test_a_filter_with_mention_named_passes_it_to_the_prefilter() -> None:
    index = _Index()
    _search(index, _Model(), (K.TASK,), entity_ids=[ENTITY], link_roles=["mention"])
    assert index.calls[0]["link_roles"] == ("mention",)


def test_a_filter_over_only_unlinkable_kinds_searches_nothing_and_says_why() -> None:
    index = _Index()
    model = _Model()
    payload = _search(index, model, (K.FILE,), entity_ids=[ENTITY])
    assert index.calls == []
    assert model.requests == []
    assert payload["searched_kinds"] == []
    assert payload["excluded_kinds"] == [{"source_kind": "file", "reason": "not_linkable"}]
    assert payload["hits"] == []


# --- knowledge.entity_links.read: the request -----------------------------------------


def _read_request(**overrides: object) -> EntityLinksReadRequest:
    values: dict[str, object] = {
        "entity_id": ENTITY,
        "source_kind": None,
        "roles": None,
        "limit": DEFAULT_LIMIT,
        "cursor": None,
    }
    values.update(overrides)
    return EntityLinksReadRequest.build(**values)  # type: ignore[arg-type]


def test_the_read_command_validates_and_defaults() -> None:
    command = ReadEntityLinks(entity_id=ENTITY)
    assert command.capability is Capability.KNOWLEDGE_ENTITY_LINKS_READ
    assert command.limit == DEFAULT_LIMIT == 25
    request = command.read_request()
    assert request.roles == DEFAULT_CONSUMER_ROLES
    assert request.source_kind is None
    assert request.cursor is None
    normalized = _BUILDERS[Capability.KNOWLEDGE_ENTITY_LINKS_READ](
        {"entity_id": ENTITY, "roles": ["mention"], "source_kind": "meeting", "limit": 100}
    )
    assert isinstance(normalized, ReadEntityLinks)
    assert normalized.read_request().roles == (LinkRole.MENTION,)
    assert normalized.read_request().source_kind is K.MEETING


@pytest.mark.parametrize(
    ("overrides", "detail"),
    [
        ({"entity_id": "prj_abcdefgh01"}, SafeDetail.ENTITY_ID),
        ({"entity_id": None}, SafeDetail.ENTITY_ID),
        ({"source_kind": "file"}, SafeDetail.SOURCE_KIND),
        ({"source_kind": "nonsense"}, SafeDetail.SOURCE_KIND),
        ({"roles": []}, SafeDetail.ROLES),
        ({"roles": ["boss"]}, SafeDetail.ROLES),
        ({"roles": "sender"}, SafeDetail.ROLES),
        ({"roles": {"sender": 1}}, SafeDetail.ROLES),
        ({"roles": 1}, SafeDetail.ROLES),
        ({"limit": 0}, SafeDetail.LIMIT),
        ({"limit": MAX_LIMIT + 1}, SafeDetail.LIMIT),
        ({"limit": True}, SafeDetail.LIMIT),
        ({"cursor": ""}, SafeDetail.CURSOR),
        ({"cursor": "x" * 1025}, SafeDetail.CURSOR),
    ],
)
def test_a_bad_read_field_is_invalid_request_naming_it(
    overrides: dict[str, object], detail: SafeDetail
) -> None:
    with pytest.raises(InvalidRequestError) as raised:
        _read_request(**overrides)
    assert detail in raised.value.safe_details


# --- the cursor ---------------------------------------------------------------------------


def test_a_cursor_round_trips_with_and_without_a_time() -> None:
    dated = LinkPosition(datetime(2026, 3, 4, 5, 6, 7, 890123, tzinfo=UTC), "meeting", "m1", "cc")
    undated = LinkPosition(None, "task", "tsk_1", "mention")
    for position in (dated, undated):
        assert decode_cursor(encode_cursor("b" * 64, position), "b" * 64) == position


@pytest.mark.parametrize("token", ["", "!!!", "e30", "x" * 2000])
def test_a_malformed_cursor_is_invalid_request(token: str) -> None:
    with pytest.raises(InvalidRequestError) as raised:
        decode_cursor(token, "b" * 64)
    assert SafeDetail.CURSOR in raised.value.safe_details


@pytest.mark.parametrize("version", [True, 1.0, "1"])
def test_a_cursor_version_must_be_the_integer_one(version: object) -> None:
    body = json.dumps(
        {"v": version, "b": "b" * 64, "p": [None, "task", "tsk_1", "member"]},
        separators=(",", ":"),
    )
    token = base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")
    with pytest.raises(InvalidRequestError):
        decode_cursor(token, "b" * 64)


def test_a_cursor_from_another_binding_is_refused() -> None:
    token = encode_cursor("a" * 64, LinkPosition(None, "task", "tsk_1", "member"))
    with pytest.raises(InvalidRequestError):
        decode_cursor(token, "b" * 64)


# --- the read over a fake repository ---------------------------------------------------


@dataclass
class _Links:
    rows: list[EntityLinkRow]
    owned: bool = True
    page_calls: list[dict[str, object]] = field(default_factory=list)
    count_calls: list[dict[str, object]] = field(default_factory=list)

    def subject(self, principal_id: str, entity_id: str) -> EntityLinkSubject | None:
        if not self.owned:
            return None
        return EntityLinkSubject(entity_id, "Synthetic Person", "person", "active")

    def _selected(self, kinds: Sequence[str], roles: Sequence[str]) -> list[EntityLinkRow]:
        return [row for row in self.rows if row.role in roles and row.source_kind in kinds]

    def link_counts(
        self,
        principal_id: str,
        entity_id: str,
        *,
        kinds: Sequence[str],
        roles: Sequence[str],
        withhold_remote: bool,
    ) -> tuple[tuple[str, str, int], ...]:
        self.count_calls.append({"kinds": tuple(kinds), "withhold_remote": withhold_remote})
        tally: dict[tuple[str, str], int] = {}
        for row in self._selected(kinds, roles):
            tally[(row.source_kind, row.role)] = tally.get((row.source_kind, row.role), 0) + 1
        return tuple((kind, role, n) for (kind, role), n in sorted(tally.items()))

    def link_page(
        self,
        principal_id: str,
        entity_id: str,
        *,
        kinds: Sequence[str],
        roles: Sequence[str],
        withhold_remote: bool,
        after: LinkPosition | None,
        limit: int,
        label_kinds: frozenset[str],
        label_chars: int,
    ) -> tuple[EntityLinkRow, ...]:
        self.page_calls.append(
            {
                "after": after,
                "limit": limit,
                "labels": label_kinds,
                "chars": label_chars,
                "kinds": tuple(kinds),
                "withhold_remote": withhold_remote,
            }
        )
        ordered = self._selected(kinds, roles)
        if after is not None:
            index = [row.position for row in ordered].index(after)
            ordered = ordered[index + 1 :]
        return tuple(
            row if row.source_kind in label_kinds else _unlabelled(row) for row in ordered[:limit]
        )


def _unlabelled(row: EntityLinkRow) -> EntityLinkRow:
    return EntityLinkRow(row.source_kind, row.source_id, row.role, row.method, row.item_time)


def _row(kind: str, source_id: str, role: str, label: str | None = None) -> EntityLinkRow:
    return EntityLinkRow(kind, source_id, role, "email_exact", None, label)


ROWS = [
    _row("communication_message", "cmsg_a", "sender", "Subject A"),
    _row("communication_message", "cmsg_b", "recipient", "Subject B"),
    _row("communication_message", "cmsg_c", "mention", "Subject C"),
    _row("meeting", "mtg_a", "attendee", "Weekly"),
    _row("task", "tsk_a", "mention"),
]


def _read(
    links: _Links,
    admitted: Sequence[SemanticSourceKind] = LINKED_KINDS,
    *,
    remote: bool = False,
    **kw: object,
) -> dict:  # type: ignore[type-arg]
    excluded = tuple(
        (kind, ExclusionReason.NOT_GRANTED) for kind in LINKED_KINDS if kind not in admitted
    )
    return read_entity_links(
        links,  # type: ignore[arg-type]
        PRINCIPAL,
        _read_request(**kw),
        admitted=tuple(admitted),
        excluded=excluded,
        remote=remote,
    )


def test_the_read_leaves_out_mentions_by_default_and_counts_what_it_pages() -> None:
    payload = _read(_Links(list(ROWS)))
    assert payload["entity"] == {
        "entity_id": ENTITY,
        "display_name": "Synthetic Person",
        "entity_type": "person",
        "status": "active",
    }
    assert payload["filter"] == {"source_kind": None, "roles": list(PARTICIPANT_ROLES)}
    assert payload["counts"] == {
        "total": 3,
        "by_role": {"sender": 1, "recipient": 1, "attendee": 1},
        "by_source_kind": {"communication_message": 2, "meeting": 1},
    }
    links = payload["links"]
    assert [link["source_id"] for link in links] == ["cmsg_a", "cmsg_b", "mtg_a"]
    assert links[0] == {
        "source_kind": "communication_message",
        "source_id": "cmsg_a",
        "role": "sender",
        "method": "email_exact",
        "item_time": None,
        "label": "Subject A",
    }
    assert payload["next_cursor"] is None
    assert payload["excluded_kinds"] == []


def test_mention_rows_are_read_when_named() -> None:
    payload = _read(_Links(list(ROWS)), roles=["mention"])
    assert [link["source_id"] for link in payload["links"]] == ["cmsg_c", "tsk_a"]
    assert payload["counts"]["by_role"] == {"mention": 2}


def test_a_kind_the_caller_may_not_read_is_absent_from_rows_counts_and_labels() -> None:
    links = _Links(list(ROWS))
    payload = _read(links, admitted=(K.MEETING, K.TASK), roles=[*PARTICIPANT_ROLES, "mention"])
    assert [link["source_id"] for link in payload["links"]] == ["mtg_a", "tsk_a"]
    assert payload["links"][0]["label"] == "Weekly"
    assert payload["counts"] == {
        "total": 2,
        "by_role": {"attendee": 1, "mention": 1},
        "by_source_kind": {"meeting": 1, "task": 1},
    }
    excluded = {entry["source_kind"]: entry["reason"] for entry in payload["excluded_kinds"]}
    assert excluded["communication_message"] == "not_granted"
    assert "meeting" not in excluded and "task" not in excluded
    # The repository is asked for the admitted kinds alone, counts and page alike.
    assert links.count_calls[0]["kinds"] == ("meeting", "task")
    assert links.page_calls[0]["kinds"] == ("meeting", "task")
    assert links.page_calls[0]["labels"] == frozenset({"meeting"})
    assert links.page_calls[0]["chars"] == LABEL_CHARS


def test_a_source_kind_filter_is_intersected_with_the_admission() -> None:
    links = _Links(list(ROWS))
    payload = _read(links, admitted=(K.MEETING,), source_kind="communication_message")
    assert payload["links"] == []
    assert payload["counts"]["total"] == 0
    assert links.count_calls[0]["kinds"] == ()


def test_nothing_admitted_reads_nothing() -> None:
    payload = _read(_Links(list(ROWS)), admitted=())
    assert payload["links"] == [] and payload["counts"]["total"] == 0
    assert len(payload["excluded_kinds"]) == len(LINKED_KINDS)


def test_a_remote_read_asks_the_repository_to_withhold() -> None:
    links = _Links(list(ROWS))
    _read(links, remote=True)
    assert links.count_calls[0]["withhold_remote"] is True
    assert links.page_calls[0]["withhold_remote"] is True
    local = _Links(list(ROWS))
    _read(local)
    assert local.count_calls[0]["withhold_remote"] is False


def test_pages_follow_the_cursor_to_the_end() -> None:
    links = _Links(list(ROWS))
    first = _read(links, limit=2)
    assert [link["source_id"] for link in first["links"]] == ["cmsg_a", "cmsg_b"]
    assert links.page_calls[0]["limit"] == 3  # one more than the page
    assert isinstance(first["next_cursor"], str)
    second = _read(links, limit=2, cursor=first["next_cursor"])
    assert [link["source_id"] for link in second["links"]] == ["mtg_a"]
    assert second["next_cursor"] is None
    assert second["counts"] == first["counts"]


def test_a_cursor_for_another_filter_is_refused() -> None:
    links = _Links(list(ROWS))
    first = _read(links, limit=1)
    with pytest.raises(InvalidRequestError):
        _read(links, limit=1, roles=["mention"], cursor=first["next_cursor"])


def test_an_entity_the_principal_does_not_own_is_not_found() -> None:
    with pytest.raises(NotFoundError):
        _read(_Links(list(ROWS), owned=False))


def test_an_unindexed_kind_is_not_indexed_before_it_could_be_not_linkable() -> None:
    """WP-ELR-2b doc note: index availability is reported before linkability."""
    admission = admit_kinds(
        (K.FILE, K.ENTITY, K.TASK),
        served=frozenset(Capability),
        grants=None,
        remote=False,
    )
    filtered = entity_filter_admission(admission)
    assert filtered.searched == (K.TASK,)
    assert filtered.excluded == (
        (K.FILE, ExclusionReason.NOT_INDEXED),
        (K.ENTITY, ExclusionReason.NOT_LINKABLE),
    )
