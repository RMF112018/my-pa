"""WP-LMR-3: the semantic constraint signals pass, over an in-memory store and a fake model.

What the pass decides without a database: which messages it judges, what the judge
is shown, which answered codes become signals, and what it does when the model is
asleep, answers badly, or the budget runs out. Every identifier and text is synthetic.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from my_pa.application.constraint_semantic_signals import (
    SemanticSignalBudget,
    SemanticSignalSweep,
)
from my_pa.contracts.local_model import (
    EmbedRequest,
    EmbedResult,
    JudgeRequest,
    JudgeResult,
    LocalModelBadOutput,
    LocalModelUnavailable,
)
from my_pa.domain.project_controls.semantic_signals import (
    MAX_BODY_CHARS,
    MAX_LABEL_CHARS,
    MAX_PROMPT_CHARS,
    PROMPT_VERSION,
    SEMANTIC_RULE_VERSION,
    TOP_K,
    JudgeCandidate,
    ProjectLabel,
    distinct_labels,
    judge_system_prompt,
    judge_user_prompt,
    relevant_labels,
    skip_reason,
)

PRINCIPAL = "prn_semanticunit0001"
PROJECT = "prj_semanticunit0001"
OTHER = "prj_semanticunit0002"
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
DIGEST = "d" * 64

#: Seven open Constraints and one closed one; the closed one is nearest of all.
OPEN = {
    f"cst_unit{n:04d}aaaa": {
        "code": f"PRMT.0{n}",
        "description": f"Thing {n}\nmore",
        "status": None,
    }
    for n in range(1, 8)
}
CLOSED = "cst_unitclosedaaaa"


@dataclass(frozen=True)
class _Row:
    message_id: str
    subject: str | None
    conversation_id: str | None = None
    digest: str = DIGEST
    message_time: datetime = NOW - timedelta(days=1)


@dataclass(frozen=True)
class _Hit:
    source_id: str
    score: float


@dataclass
class _Store:
    rows: list[_Row]
    linked: dict[str, list[str]] = field(default_factory=dict)
    participants: dict[str, list[str]] = field(default_factory=dict)
    own: tuple[str, ...] = ("owner@example.test",)
    excluded: list[tuple[str, ...]] = field(default_factory=list)
    as_of: list[object] = field(default_factory=list)
    candidate_reads: int = 0
    texts: dict[str, tuple[str | None, str | None]] = field(default_factory=dict)
    constraints: dict[str, list[dict[str, str | None]]] = field(default_factory=dict)
    labels: dict[str, tuple[str, str | None]] = field(default_factory=dict)
    upserts: list[dict[str, object]] = field(default_factory=list)
    retired: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
    scans: list[dict[str, object]] = field(default_factory=list)

    def candidates(self, principal_id: str, **bounds: object) -> list[_Row]:
        self.candidate_reads += 1
        self.excluded.append(tuple(bounds["exclude_addresses"]))  # type: ignore[call-overload]
        self.as_of.append(bounds["as_of"])
        return self.rows[: int(str(bounds["limit"]))]

    def linked_projects(self, principal_id: str, message_id: str) -> list[str]:
        return self.linked.get(message_id, [PROJECT])

    def participant_projects(
        self,
        principal_id: str,
        message_id: str,
        *,
        as_of: datetime,
        exclude_addresses: Sequence[str],
    ) -> list[str]:
        self.excluded.append(tuple(exclude_addresses))
        self.as_of.append(as_of)
        return self.participants.get(message_id, [])

    def self_addresses(self, principal_id: str) -> tuple[str, ...]:
        return self.own

    def message_text(self, principal_id: str, message_id: str) -> tuple[str | None, str | None]:
        return self.texts.get(message_id, ("Subject", "Body text."))

    def open_constraints(self, principal_id: str) -> dict[str, list[dict[str, str | None]]]:
        return self.constraints

    def project_labels(self, principal_id: str) -> dict[str, tuple[str, str | None]]:
        return self.labels

    def upsert(self, principal_id: str, **fields: object) -> str:
        self.upserts.append(fields)
        return "created"

    def retire_stale(
        self, principal_id: str, *, item_ref: str, keep_constraint_ids: Sequence[str]
    ) -> int:
        self.retired.append((item_ref, tuple(keep_constraint_ids)))
        return 0

    def retire_expired(self, principal_id: str, **versions: object) -> int:
        return 0

    def record_scan(self, principal_id: str, **fields: object) -> None:
        self.scans.append(fields)


@dataclass
class _Index:
    vectors: dict[str, list[tuple[float, ...]]] = field(default_factory=dict)
    hits: list[_Hit] = field(default_factory=list)
    by_project: dict[str, list[_Hit]] = field(default_factory=dict)
    nearest_calls: int = 0
    queried: list[tuple[int, tuple[str, ...]]] = field(default_factory=list)

    def source_vectors(
        self, principal_id: str, kind: object, source_id: str, *_: object, **__: object
    ) -> list[tuple[float, ...]]:
        return self.vectors.get(source_id, [(1.0, 0.0)])

    def nearest_sources(
        self,
        principal_id: str,
        query_vectors: Sequence[Sequence[float]],
        *,
        project_ids: Sequence[str],
        **_: object,
    ) -> list[_Hit]:
        self.nearest_calls += 1
        self.queried.append((len(query_vectors), tuple(project_ids)))
        if not self.by_project:
            return list(self.hits)
        best: dict[str, float] = {}
        for project in project_ids:
            for hit in self.by_project.get(project, []):
                best[hit.source_id] = max(hit.score, best.get(hit.source_id, -2.0))
        return [_Hit(source_id, score) for source_id, score in best.items()]


class _Session:
    def __init__(self, store: _Store, index: _Index) -> None:
        self.signals = store
        self.index = index


@dataclass
class _Model:
    answers: list[Mapping[str, object] | Exception] = field(default_factory=list)
    up: bool = True
    #: Whether a failed call also takes the runtime down (a sleeping Mac), or
    #: leaves the probe answering (a 500 or a timeout of one call).
    down_on_failure: bool = True
    requests: list[JudgeRequest] = field(default_factory=list)
    fresh_probes: int = 0

    def available(self, *, fresh: bool = False) -> bool:
        self.fresh_probes += int(fresh)
        return self.up

    def embed(self, request: EmbedRequest) -> EmbedResult:  # pragma: no cover - never called
        raise AssertionError("the pass never vectorises a message again")

    def judge(self, request: JudgeRequest) -> JudgeResult:
        self.requests.append(request)
        answer = self.answers.pop(0) if self.answers else {"relevant": []}
        if isinstance(answer, Exception):
            if isinstance(answer, LocalModelUnavailable) and self.down_on_failure:
                self.up = False
            raise answer
        return JudgeResult(
            output=answer,
            model="judge:1",
            prompt_version=request.prompt_version,
            runtime_version="0",
            latency_ms=1,
            input_truncated=False,
        )


def _hits() -> list[_Hit]:
    ranked = [_Hit(CLOSED, 0.99)] + [
        _Hit(constraint_id, 0.9 - n / 100) for n, constraint_id in enumerate(OPEN)
    ]
    return ranked


def _sweeper(
    store: _Store,
    model: _Model,
    index: _Index | None = None,
    *,
    budget: SemanticSignalBudget | None = None,
    monotonic: Callable[[], float] | None = None,
    max_projects: int = 8,
    min_score: float = 0.30,
) -> tuple[SemanticSignalSweep, _Index]:
    index = index or _Index(hits=_hits())

    @contextmanager
    def session() -> Iterator[_Session]:
        yield _Session(store, index)

    kwargs: dict[str, Any] = {}
    if monotonic is not None:
        kwargs["monotonic"] = monotonic
    return (
        SemanticSignalSweep(
            session=session,  # type: ignore[arg-type]
            model=model,
            embed_model="vec:1",
            judge_model="judge:1",
            budget=budget,
            max_projects=max_projects,
            min_score=min_score,
            clock=lambda: NOW,
            **kwargs,
        ),
        index,
    )


def _store(*rows: _Row) -> _Store:
    return _Store(
        rows=list(rows),
        constraints={PROJECT: [{"constraint_id": cid, **facts} for cid, facts in OPEN.items()]},
        labels={PROJECT: ("Residences", "P250357"), OTHER: ("Fitness Center", "N302602")},
    )


def test_a_code_among_the_candidates_becomes_a_signal_and_an_unknown_code_is_dropped() -> None:
    store = _store(_Row("cmsg_unit00000001", "Stone veneer mockup"))
    model = _Model(answers=[{"relevant": ["PRMT.02", "PRMT.07", "XXXX.99"]}])
    sweep, _ = _sweeper(store, model)
    report = sweep.sweep(PRINCIPAL)
    # PRMT.07 is open but not among the five nearest; XXXX.99 names nothing.
    assert [u["constraint_id"] for u in store.upserts] == ["cst_unit0002aaaa"]
    upsert = store.upserts[0]
    assert upsert["rule_version"] == SEMANTIC_RULE_VERSION
    assert upsert["prompt_version"] == PROMPT_VERSION
    assert upsert["judge_model"] == "judge:1"
    assert report.counts["unknown_codes_dropped"] == 2
    assert report.counts["messages_judged"] == 1
    assert store.retired == [("cmsg_unit00000001", ("cst_unit0002aaaa",))]
    [scan] = store.scans
    assert scan["outcome"] == "judged" and scan["content_digest"] == DIGEST
    assert (report.rule_version, report.prompt_version, report.model) == (
        SEMANTIC_RULE_VERSION,
        PROMPT_VERSION,
        "judge:1",
    )


def test_the_judge_is_shown_the_five_nearest_open_constraints_and_the_project() -> None:
    store = _store(_Row("cmsg_unit00000001", "Stone veneer mockup"))
    store.texts["cmsg_unit00000001"] = (
        "Stone veneer mockup",
        "ZjQcmQRYFpfptBannerStart warning ZjQcmQRYFpfptBannerEnd\nSee attached. " + "x" * 5000,
    )
    model = _Model()
    sweep, _ = _sweeper(store, model)
    sweep.sweep(PRINCIPAL)
    [request] = model.requests
    assert request.prompt_version == PROMPT_VERSION
    assert request.temperature == 0 and request.num_ctx == 8192
    assert "Residences (project P250357)" in request.system
    assert "Fitness Center (project N302602)" in request.system
    lines = [line for line in request.user.splitlines() if line.startswith("- ")]
    shown = [line.split(" ")[1] for line in lines]
    assert shown == ["PRMT.01", "PRMT.02", "PRMT.03", "PRMT.04", "PRMT.05"]
    assert all("[Residences (project P250357)]: Thing" in line for line in lines)
    assert "a different project than the constraint's" not in request.system
    assert "ZjQcmQRYFpfptBanner" not in request.user
    assert request.user.count("x") <= MAX_BODY_CHARS


def test_the_model_asleep_before_the_pass_skips_quietly_and_marks_nothing() -> None:
    store = _store(_Row("cmsg_unit00000001", "Mockup"))
    model = _Model(up=False)
    sweep, _ = _sweeper(store, model)
    report = sweep.sweep(PRINCIPAL)
    assert report.counts == {"skipped_unavailable": 1, "self_addresses_excluded": 1}
    assert store.scans == [] and store.upserts == [] and model.requests == []


def test_the_model_going_away_mid_pass_stops_and_leaves_that_message_unmarked() -> None:
    store = _store(_Row("cmsg_unit00000001", "One"), _Row("cmsg_unit00000002", "Two"))
    model = _Model(answers=[{"relevant": ["PRMT.01"]}, LocalModelUnavailable("unreachable")])
    sweep, _ = _sweeper(store, model)
    report = sweep.sweep(PRINCIPAL)
    assert report.counts["model_unavailable"] == 1
    assert [scan["message_id"] for scan in store.scans] == ["cmsg_unit00000001"]
    assert [u["item_ref"] for u in store.upserts] == ["cmsg_unit00000001"]


@pytest.mark.parametrize("answer", [LocalModelBadOutput("x"), {"relevant": "PRMT.01"}, {}])
def test_an_unreadable_answer_is_counted_recorded_and_retires_nothing(
    answer: Mapping[str, object] | Exception,
) -> None:
    store = _store(_Row("cmsg_unit00000001", "One"), _Row("cmsg_unit00000002", "Two"))
    model = _Model(answers=[answer, {"relevant": ["PRMT.03"]}])
    sweep, _ = _sweeper(store, model)
    report = sweep.sweep(PRINCIPAL)
    assert report.counts["judge_bad_output"] == 1
    assert [scan["outcome"] for scan in store.scans] == ["bad_output", "judged"]
    assert [ref for ref, _ in store.retired] == ["cmsg_unit00000002"]
    assert [u["item_ref"] for u in store.upserts] == ["cmsg_unit00000002"]


def test_the_message_budget_is_respected() -> None:
    rows = [_Row(f"cmsg_unit0000000{n}", f"Message {n}") for n in range(1, 6)]
    store = _store(*rows)
    model = _Model()
    sweep, _ = _sweeper(store, model, budget=SemanticSignalBudget(max_messages=2))
    report = sweep.sweep(PRINCIPAL)
    assert len(model.requests) == 2
    assert report.counts["budget_exhausted"] == 1
    assert len(store.scans) == 2


def test_the_time_budget_is_respected() -> None:
    rows = [_Row(f"cmsg_unit0000000{n}", f"Message {n}") for n in range(1, 6)]
    store = _store(*rows)
    model = _Model()
    ticks = iter([0.0, 0.0, 5.0, 11.0, 12.0, 13.0])
    sweep, _ = _sweeper(
        store,
        model,
        budget=SemanticSignalBudget(max_messages=60, max_seconds=10),
        monotonic=lambda: next(ticks),
    )
    report = sweep.sweep(PRINCIPAL)
    assert len(model.requests) == 2
    assert report.counts["budget_exhausted"] == 1


def test_calendar_and_digest_mail_is_marked_skipped_without_a_judgement() -> None:
    store = _store(
        _Row("cmsg_unit00000001", "Accepted: OAC meeting"),
        _Row("cmsg_unit00000002", "RE: Constraints Log Update 12/05"),
    )
    model = _Model()
    sweep, _ = _sweeper(store, model)
    report = sweep.sweep(PRINCIPAL)
    assert model.requests == []
    assert report.counts["skipped_calendar"] == 1
    assert report.counts["skipped_derived"] == 1
    assert [scan["outcome"] for scan in store.scans] == ["skipped", "skipped"]


def test_unlinked_mail_is_neither_judged_nor_marked() -> None:
    store = _store(_Row("cmsg_unit00000001", "Fitness Center slab"))
    store.linked["cmsg_unit00000001"] = []
    model = _Model()
    sweep, _ = _sweeper(store, model)
    report = sweep.sweep(PRINCIPAL)
    assert model.requests == [] and store.scans == []
    assert report.counts["skipped_unlinked"] == 1


def test_mail_linked_only_to_a_project_without_open_constraints_is_not_judged() -> None:
    store = _store(_Row("cmsg_unit00000001", "Fitness Center slab"))
    store.linked["cmsg_unit00000001"] = [OTHER]
    model = _Model()
    sweep, _ = _sweeper(store, model)
    report = sweep.sweep(PRINCIPAL)
    assert model.requests == [] and store.scans == []
    assert report.counts["skipped_unlinked"] == 1


def test_a_message_whose_vectors_are_not_stored_is_not_judged_or_marked() -> None:
    store = _store(_Row("cmsg_unit00000001", "Mockup"))
    model = _Model()
    sweep, _ = _sweeper(store, model, _Index(vectors={"cmsg_unit00000001": []}, hits=_hits()))
    report = sweep.sweep(PRINCIPAL)
    assert model.requests == [] and store.scans == []
    assert report.counts["skipped_not_indexed"] == 1


def test_no_indexed_open_constraint_leaves_the_message_unmarked() -> None:
    store = _store(_Row("cmsg_unit00000001", "Mockup"))
    model = _Model()
    sweep, _ = _sweeper(store, model, _Index(hits=[_Hit(CLOSED, 0.9)]))
    report = sweep.sweep(PRINCIPAL)
    assert model.requests == []
    assert report.counts["skipped_no_candidates"] == 1
    # Not a permanent skip: the index may not have caught up with a new Constraint.
    assert store.scans == [] and store.retired == []


def test_no_open_constraint_anywhere_reads_nothing_and_never_wakes_the_model() -> None:
    store = _store(_Row("cmsg_unit00000001", "Mockup"))
    store.constraints = {}
    model = _Model(up=False)
    sweep, _ = _sweeper(store, model)
    report = sweep.sweep(PRINCIPAL)
    assert report.counts == {"projects_without_open_constraints": 1}


def test_a_budget_is_positive() -> None:
    with pytest.raises(ValueError):
        SemanticSignalBudget(max_messages=0)
    with pytest.raises(ValueError):
        SemanticSignalBudget(max_seconds=0)


# --- the domain half ---------------------------------------------------------------------


def test_relevant_labels_reads_only_a_list_of_strings() -> None:
    assert relevant_labels({"relevant": ["A.1", " A.1 ", "B.2", ""]}) == ("A.1", "B.2")
    assert relevant_labels({"relevant": []}) == ()
    assert relevant_labels({"relevant": "A.1"}) is None
    assert relevant_labels({"relevant": [1]}) is None
    assert relevant_labels({}) is None


def test_skip_reason_names_calendar_and_digest_mail_only() -> None:
    assert skip_reason("Accepted: OAC") == "calendar"
    assert skip_reason("FW: Daily Brief") == "derived"
    assert skip_reason("Stone veneer mockup") is None
    assert skip_reason(None) is None


def test_the_prompt_names_no_other_project_when_there_is_none() -> None:
    system = judge_system_prompt([ProjectLabel("Residences")])
    assert "Residences against" in system
    assert "mail about other projects;" in system
    user = judge_user_prompt(
        [JudgeCandidate("cst_x", "PRMT.01", "Permit", "s" * 400)], subject=None, body=None
    )
    assert user.count("s") >= 300 and "s" * 301 not in user


def test_the_prompt_version_is_v2_point_1() -> None:
    assert PROMPT_VERSION == "csig-judge-v2.1"


def test_a_prompt_needs_a_project() -> None:
    with pytest.raises(ValueError):
        judge_system_prompt([])


def test_repeated_codes_get_distinct_labels() -> None:
    assert distinct_labels(["A.1", "B.1", "A.1", "A.1"]) == ["A.1", "B.1", "A.1#2", "A.1#3"]


# --- the participant link (owner ruling 2026-12-06) ------------------------------------

#: The other Project's open Constraints, ranked between the first Project's.
OTHER_OPEN = {
    f"cst_unitother{n:04d}": {"code": f"SITE.0{n}", "description": f"Site {n}", "status": None}
    for n in range(1, 4)
}


def _two_projects(*rows: _Row) -> tuple[_Store, _Index]:
    store = _store(*rows)
    store.constraints[OTHER] = [
        {"constraint_id": cid, **facts} for cid, facts in OTHER_OPEN.items()
    ]
    index = _Index(
        by_project={
            PROJECT: [_Hit(cid, 0.80 - n / 10) for n, cid in enumerate(OPEN)],
            OTHER: [_Hit(cid, 0.85 - n / 10) for n, cid in enumerate(OTHER_OPEN)],
        }
    )
    return store, index


def test_a_participant_linked_message_ranks_all_candidate_projects_in_one_judgement() -> None:
    store, index = _two_projects(_Row("cmsg_unit00000001", "Slab pour"))
    store.linked["cmsg_unit00000001"] = []
    store.participants["cmsg_unit00000001"] = [OTHER, PROJECT]
    model = _Model(answers=[{"relevant": ["SITE.01", "PRMT.02"]}])
    sweep, _ = _sweeper(store, model, index)
    report = sweep.sweep(PRINCIPAL)
    [request] = model.requests
    lines = [line for line in request.user.splitlines() if line.startswith("- ")]
    # Top five overall by cosine: 0.85 0.80 0.75 0.70 0.65, whichever Project.
    assert [line.split(" ")[1] for line in lines] == [
        "SITE.01",
        "PRMT.01",
        "SITE.02",
        "PRMT.02",
        "SITE.03",
    ]
    assert "[Fitness Center (project N302602)]" in lines[0]
    assert "[Residences (project P250357)]" in lines[1]
    assert "Residences (project P250357)" in request.system
    assert "Fitness Center (project N302602)" in request.system
    assert "mail about a different project than the constraint's is not relevant" in (
        request.system
    )
    kept = {(u["constraint_id"], u["project_id"]) for u in store.upserts}
    assert kept == {("cst_unitother0001", OTHER), ("cst_unit0002aaaa", PROJECT)}
    assert report.counts["participant_linked"] == 1
    assert report.counts["multi_project"] == 1


def test_the_conversation_and_participant_links_are_a_union() -> None:
    store, index = _two_projects(_Row("cmsg_unit00000001", "Slab pour"))
    store.participants["cmsg_unit00000001"] = [OTHER]
    model = _Model()
    sweep, _ = _sweeper(store, model, index)
    sweep.sweep(PRINCIPAL)
    [request] = model.requests
    assert "for these projects: Residences (project P250357); Fitness Center" in request.system
    shown = [line.split(" ")[1] for line in request.user.splitlines() if line.startswith("- ")]
    assert "SITE.01" in shown and "PRMT.01" in shown


def test_the_owner_addresses_are_excluded_from_every_participant_read() -> None:
    store, index = _two_projects(_Row("cmsg_unit00000001", "Slab pour"))
    store.own = ("me@example.test",)
    sweep, _ = _sweeper(store, _Model(), index)
    sweep.sweep(PRINCIPAL)
    assert store.excluded and set(store.excluded) == {("me@example.test",)}


def _many(n: int, *, conversation: bool, score: float = 0.8) -> tuple[_Store, _Index]:
    projects = [f"prj_semanticmany{k:04d}" for k in range(n)]
    store = _store(_Row("cmsg_unit00000001", "Slab pour"))
    store.constraints = {
        project: [
            {
                "constraint_id": f"cst_many{k:04d}",
                "code": f"M.{k}",
                "description": "M",
                "status": None,
            }
        ]
        for k, project in enumerate(projects)
    }
    store.linked["cmsg_unit00000001"] = projects[:1] if conversation else []
    store.participants["cmsg_unit00000001"] = projects
    index = _Index(
        by_project={p: [_Hit(f"cst_many{k:04d}", score)] for k, p in enumerate(projects)}
    )
    return store, index


def test_a_participant_only_message_over_the_project_cap_is_skipped_unread() -> None:
    store, index = _many(9, conversation=False)
    model = _Model()
    sweep, _ = _sweeper(store, model, index, max_projects=8)
    report = sweep.sweep(PRINCIPAL)
    assert model.requests == [] and index.nearest_calls == 0
    assert report.counts["skipped_too_many_projects"] == 1
    assert [scan["outcome"] for scan in store.scans] == ["skipped"]


def test_a_participant_only_message_at_the_project_cap_is_judged() -> None:
    store, index = _many(8, conversation=False)
    model = _Model()
    sweep, _ = _sweeper(store, model, index, max_projects=8)
    report = sweep.sweep(PRINCIPAL)
    assert len(model.requests) == 1 and "skipped_too_many_projects" not in report.counts


def test_a_conversation_link_lifts_the_project_cap() -> None:
    store, index = _many(9, conversation=True)
    model = _Model()
    sweep, _ = _sweeper(store, model, index, max_projects=8)
    report = sweep.sweep(PRINCIPAL)
    assert len(model.requests) == 1 and "skipped_too_many_projects" not in report.counts


def test_a_participant_only_message_with_no_close_constraint_skips_the_judge() -> None:
    store, index = _many(2, conversation=False, score=0.29)
    model = _Model()
    sweep, _ = _sweeper(store, model, index, min_score=0.30)
    report = sweep.sweep(PRINCIPAL)
    assert model.requests == []
    assert report.counts["skipped_no_close_constraint"] == 1
    assert [scan["outcome"] for scan in store.scans] == ["skipped"]


def test_a_participant_only_message_at_the_minimum_score_is_judged() -> None:
    store, index = _many(2, conversation=False, score=0.30)
    model = _Model()
    sweep, _ = _sweeper(store, model, index, min_score=0.30)
    sweep.sweep(PRINCIPAL)
    assert len(model.requests) == 1


def test_a_conversation_link_lifts_the_minimum_score() -> None:
    store, index = _many(2, conversation=True, score=0.10)
    model = _Model()
    sweep, _ = _sweeper(store, model, index, min_score=0.30)
    sweep.sweep(PRINCIPAL)
    assert len(model.requests) == 1


def test_a_repeated_code_across_projects_is_answered_by_its_own_label() -> None:
    store, index = _two_projects(_Row("cmsg_unit00000001", "Slab pour"))
    store.constraints[OTHER] = [
        {
            "constraint_id": "cst_unitother0001",
            "code": "PRMT.01",
            "description": "Other permit",
            "status": None,
        }
    ]
    index.by_project[OTHER] = [_Hit("cst_unitother0001", 0.5)]
    store.participants["cmsg_unit00000001"] = [OTHER]
    model = _Model(answers=[{"relevant": ["PRMT.01#2"]}])
    sweep, _ = _sweeper(store, model, index)
    sweep.sweep(PRINCIPAL)
    assert [(u["constraint_id"], u["project_id"]) for u in store.upserts] == [
        ("cst_unitother0001", OTHER)
    ]


def test_the_cap_and_the_minimum_score_are_checked() -> None:
    store = _store()
    for bad in ({"max_projects": 0}, {"min_score": 1.5}, {"min_score": -0.1}):
        with pytest.raises(ValueError):
            _sweeper(store, _Model(), **bad)  # type: ignore[arg-type]


# --- review fixes (2026-12-06) ---------------------------------------------------------


def test_one_failed_call_while_the_runtime_answers_is_bad_output_and_the_pass_goes_on() -> None:
    rows = [_Row(f"cmsg_unit0000000{n}", f"Message {n}") for n in range(1, 4)]
    store = _store(*rows)
    model = _Model(
        answers=[LocalModelUnavailable("http_status_500"), {"relevant": ["PRMT.01"]}],
        down_on_failure=False,
    )
    sweep, _ = _sweeper(store, model)
    report = sweep.sweep(PRINCIPAL)
    assert "model_unavailable" not in report.counts
    assert report.counts["judge_call_failed"] == 1
    assert model.fresh_probes == 1
    assert [scan["outcome"] for scan in store.scans] == ["bad_output", "judged", "judged"]
    assert [u["item_ref"] for u in store.upserts] == ["cmsg_unit00000002"]


def test_a_failed_call_with_a_failed_fresh_probe_ends_the_pass() -> None:
    store = _store(_Row("cmsg_unit00000001", "One"), _Row("cmsg_unit00000002", "Two"))
    model = _Model(answers=[LocalModelUnavailable("unreachable")])
    sweep, _ = _sweeper(store, model)
    report = sweep.sweep(PRINCIPAL)
    assert report.counts["model_unavailable"] == 1 and model.fresh_probes == 1
    assert store.scans == [] and len(model.requests) == 1


def test_the_index_is_read_once_per_message_whatever_its_projects_and_chunks() -> None:
    store, index = _two_projects(_Row("cmsg_unit00000001", "Slab pour"))
    store.participants["cmsg_unit00000001"] = [OTHER]
    index.vectors["cmsg_unit00000001"] = [(1.0, 0.0), (0.0, 1.0), (0.6, 0.8)]
    sweep, _ = _sweeper(store, _Model(), index)
    sweep.sweep(PRINCIPAL)
    assert index.nearest_calls == 1
    assert index.queried == [(3, (PROJECT, OTHER))]


def test_no_owner_address_refuses_the_pass_rather_than_link_everything() -> None:
    store = _store(_Row("cmsg_unit00000001", "Slab pour"))
    store.own = ()
    model = _Model()
    sweep, _ = _sweeper(store, model)
    report = sweep.sweep(PRINCIPAL)
    assert report.counts == {"skipped_no_self_addresses": 1}
    assert store.candidate_reads == 0 and model.requests == [] and store.scans == []


def test_the_owner_address_count_is_reported_and_the_pass_time_is_the_as_of() -> None:
    store = _store(_Row("cmsg_unit00000001", "Slab pour"))
    store.own = ("a@example.test", "b@example.test")
    sweep, _ = _sweeper(store, _Model())
    report = sweep.sweep(PRINCIPAL)
    assert report.counts["self_addresses_excluded"] == 2
    assert set(store.as_of) == {NOW}


def test_labels_are_stripped_and_never_collide() -> None:
    assert distinct_labels([" A.1 ", "A.1", "A.1#2", ""]) == ["A.1", "A.1#2", "A.1#2#2", "C"]
    many = distinct_labels(["X"] * 12 + ["X#3"])
    assert len(set(many)) == len(many) == 13
    assert all(len(label) <= MAX_LABEL_CHARS for label in distinct_labels(["Z" * 90] * 3))


def test_the_worst_case_prompt_never_cuts_the_email_body() -> None:
    body = "b" * 10_000
    worst = [
        JudgeCandidate(
            f"cst_{n}",
            "L" * 90,
            "t" * 5_000,
            "s" * 5_000,
            ProjectLabel("p" * 500, "9" * 50),
        )
        for n in range(TOP_K + 3)
    ]
    user = judge_user_prompt(worst, subject="S" * 5_000, body=body)
    assert len(user) <= MAX_PROMPT_CHARS
    assert user.endswith("b" * MAX_BODY_CHARS)
    assert user.count("- ") == TOP_K
