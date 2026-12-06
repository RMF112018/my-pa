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
    PROMPT_VERSION,
    SEMANTIC_RULE_VERSION,
    JudgeCandidate,
    ProjectLabel,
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
    texts: dict[str, tuple[str | None, str | None]] = field(default_factory=dict)
    constraints: dict[str, list[dict[str, str | None]]] = field(default_factory=dict)
    labels: dict[str, tuple[str, str | None]] = field(default_factory=dict)
    upserts: list[dict[str, object]] = field(default_factory=list)
    retired: list[tuple[str, tuple[str, ...]]] = field(default_factory=list)
    scans: list[dict[str, object]] = field(default_factory=list)

    def candidates(self, principal_id: str, **bounds: object) -> list[_Row]:
        return self.rows[: int(str(bounds["limit"]))]

    def linked_projects(self, principal_id: str, message_id: str) -> list[str]:
        return self.linked.get(message_id, [PROJECT])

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
    nearest_calls: int = 0

    def source_vectors(
        self, principal_id: str, kind: object, source_id: str, *_: object, **__: object
    ) -> list[tuple[float, ...]]:
        return self.vectors.get(source_id, [(1.0, 0.0)])

    def nearest(self, principal_id: str, query_vector: Sequence[float], **_: object) -> list[_Hit]:
        self.nearest_calls += 1
        return list(self.hits)


class _Session:
    def __init__(self, store: _Store, index: _Index) -> None:
        self.signals = store
        self.index = index


@dataclass
class _Model:
    answers: list[Mapping[str, object] | Exception] = field(default_factory=list)
    up: bool = True
    requests: list[JudgeRequest] = field(default_factory=list)

    def available(self, *, fresh: bool = False) -> bool:
        return self.up

    def embed(self, request: EmbedRequest) -> EmbedResult:  # pragma: no cover - never called
        raise AssertionError("the pass never vectorises a message again")

    def judge(self, request: JudgeRequest) -> JudgeResult:
        self.requests.append(request)
        answer = self.answers.pop(0) if self.answers else {"relevant": []}
        if isinstance(answer, Exception):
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
    shown = [line.split(":")[0][2:] for line in request.user.splitlines() if line.startswith("- ")]
    assert shown == ["PRMT.01", "PRMT.02", "PRMT.03", "PRMT.04", "PRMT.05"]
    assert "ZjQcmQRYFpfptBanner" not in request.user
    assert request.user.count("x") <= MAX_BODY_CHARS


def test_the_model_asleep_before_the_pass_skips_quietly_and_marks_nothing() -> None:
    store = _store(_Row("cmsg_unit00000001", "Mockup"))
    model = _Model(up=False)
    sweep, _ = _sweeper(store, model)
    report = sweep.sweep(PRINCIPAL)
    assert report.counts == {"skipped_unavailable": 1}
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


def test_no_indexed_open_constraint_is_a_deterministic_skip() -> None:
    store = _store(_Row("cmsg_unit00000001", "Mockup"))
    model = _Model()
    sweep, _ = _sweeper(store, model, _Index(hits=[_Hit(CLOSED, 0.9)]))
    report = sweep.sweep(PRINCIPAL)
    assert model.requests == []
    assert report.counts["skipped_no_candidates"] == 1
    assert [scan["outcome"] for scan in store.scans] == ["skipped"]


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
    system = judge_system_prompt(ProjectLabel("Residences"))
    assert "Residences against" in system
    assert "mail about other projects;" in system
    user = judge_user_prompt(
        [JudgeCandidate("cst_x", "PRMT.01", "Permit", "s" * 400)], subject=None, body=None
    )
    assert user.count("s") >= 300 and "s" * 301 not in user
