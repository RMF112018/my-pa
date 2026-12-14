"""WP-PDI-13 (F2): a failing semantic pass names its cause, and the pass keeps its wall budget.

Over in-memory fakes: the closed, sanitized cause of each failure class
(`failure_cause`), the worker's one line per failure (stage, error class,
cause; never the message), the failed pass recorded on every enabled project
with the coverage counts kept, the embed call's timeout bounded by the time the
pass has left, and a slow embedder that cannot take the pass past its budget
nor get a source skipped for the budget's own cut. Synthetic only; no model
runtime is called.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from io import BytesIO
from typing import Any, Final
from urllib.error import URLError
from urllib.request import Request

import pytest
from apps import worker

from my_pa.application.embedding_sweep import IndexBudget, IndexSweep
from my_pa.application.project_document_semantic import (
    ProjectDocumentSemanticIndex,
    SemanticIndexSettings,
    SemanticPassFailedError,
    failure_cause,
    passage_project,
)
from my_pa.contracts.local_model import (
    EmbedRequest,
    EmbedResult,
    JudgeRequest,
    JudgeResult,
    LocalModelBadOutput,
    LocalModelUnavailable,
)
from my_pa.domain.project_documents.semantic import SemanticCoverage
from my_pa.domain.search.semantic_sources import SemanticSourceKind
from my_pa.infrastructure.local_model.ollama import OllamaLocalModel
from tests.unit.test_embedding_sweep import _Repository as _SweepRepository

KIND: Final = SemanticSourceKind.PROJECT_DOCUMENT_PASSAGE
NOW: Final = datetime(2026, 12, 14, tzinfo=UTC)
MODEL: Final = "embedder:test"
PRINCIPAL: Final = "prn_semanticfail0001"
PROJECT: Final = "prj_semanticfail0001"
PRIVATE_TEXT: Final = "SYNTHETIC-PRIVATE-PASSAGE https://user:token@example.invalid/x"


class _Repository(_SweepRepository):
    def delete_other_models(self, principal_id: str, model: str, **_: object) -> int:
        return 0

    def vectors_for_digests(self, *_: object) -> dict[str, tuple[float, ...]]:
        return {}


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class _SlowModel:
    """Each call takes `seconds`; one longer than its timeout times out (unavailable).

    The probe always answers: the runtime is up, only slow.
    """

    def __init__(self, clock: _Clock, seconds: float) -> None:
        self.clock = clock
        self.seconds = seconds
        self.timeouts: list[float | None] = []
        self.started: list[float] = []

    def available(self, *, fresh: bool = False) -> bool:
        return True

    def embed(self, request: EmbedRequest) -> EmbedResult:
        self.started.append(self.clock.now)
        self.timeouts.append(request.timeout_s)
        limit = request.timeout_s if request.timeout_s is not None else 60.0
        if self.seconds > limit:
            self.clock.now += limit
            raise LocalModelUnavailable("unreachable")
        self.clock.now += self.seconds
        return EmbedResult(
            vectors=tuple((1.0, 0.0) for _ in request.texts),
            model=MODEL,
            dims=2,
            truncated=tuple(False for _ in request.texts),
        )

    def judge(self, request: JudgeRequest) -> JudgeResult:  # pragma: no cover - unused
        raise AssertionError


def _passages(count: int) -> dict[str, tuple[str, str]]:
    return {f"{PROJECT}:v_{n:04d}:0": ("pdi_passage_v1", f"passage {n:04d}") for n in range(count)}


def _sweep(repository: _Repository, model: _SlowModel, clock: _Clock, seconds: float) -> IndexSweep:
    @contextmanager
    def session() -> Iterator[_Repository]:
        yield repository

    return IndexSweep(
        session=session,  # type: ignore[arg-type]
        model=model,
        model_name=MODEL,
        budget=IndexBudget(max_items=10_000, max_seconds=seconds),
        clock=lambda: NOW,
        monotonic=clock,
        kinds=(KIND,),
        group_of=passage_project,
    )


# --- the closed cause -------------------------------------------------------------------


class _DriverError(Exception):
    """A driver error carrying a SQLSTATE (psycopg's shape)."""

    def __init__(self, sqlstate: str) -> None:
        super().__init__(PRIVATE_TEXT)
        self.sqlstate = sqlstate


class _WrappedError(Exception):
    """A SQLAlchemy `DBAPIError`'s shape: the driver error as `.orig`."""

    def __init__(self, orig: BaseException) -> None:
        super().__init__(PRIVATE_TEXT)
        self.orig = orig


def _chained(outer: BaseException, inner: BaseException) -> BaseException:
    outer.__cause__ = inner
    return outer


@pytest.mark.parametrize(
    ("error", "cause"),
    [
        (_WrappedError(_DriverError("57014")), "db_statement_timeout"),
        (_WrappedError(_DriverError("55P03")), "db_lock_timeout"),
        (_WrappedError(_DriverError("40P01")), "db_deadlock"),
        (_WrappedError(_DriverError("25P03")), "db_idle_transaction_timeout"),
        (_WrappedError(_DriverError("08006")), "db_connection_lost"),
        (_WrappedError(_DriverError("XX000")), "db_xx000"),
        (_DriverError("57014"), "db_statement_timeout"),
        (
            _chained(RuntimeError(PRIVATE_TEXT), _WrappedError(_DriverError("57014"))),
            "db_statement_timeout",
        ),
        (_WrappedError(_DriverError("not a state")), "internal"),
        (LocalModelUnavailable("unreachable"), "model_unreachable"),
        (LocalModelBadOutput(PRIVATE_TEXT), "model_error"),
        (TimeoutError(PRIVATE_TEXT), "timeout"),
        (RuntimeError(PRIVATE_TEXT), "internal"),
    ],
)
def test_each_failure_class_has_a_closed_sanitized_cause(error: BaseException, cause: str) -> None:
    assert failure_cause(error) == cause
    failure = SemanticPassFailedError("sweep", error)
    assert failure.cause == cause
    assert failure.error == type(error).__name__
    assert failure.outcome == f"run_failed_{cause}"
    assert "SYNTHETIC" not in str(failure) and "token" not in str(failure)


def test_a_cyclic_chain_is_walked_once() -> None:
    first, second = RuntimeError(PRIVATE_TEXT), ValueError(PRIVATE_TEXT)
    first.__context__, second.__context__ = second, first
    assert failure_cause(first) == "internal"


# --- the worker's one line ------------------------------------------------------------


class _Failing:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def run(self, principal_id: str) -> object:
        raise self.error


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            SemanticPassFailedError("sweep", _WrappedError(_DriverError("57014"))),
            {"stage": "sweep", "error": "_WrappedError", "cause": "db_statement_timeout"},
        ),
        (
            SemanticPassFailedError("record", _WrappedError(_DriverError("08006"))),
            {"stage": "record", "error": "_WrappedError", "cause": "db_connection_lost"},
        ),
        (
            SemanticPassFailedError("sweep", LocalModelBadOutput(PRIVATE_TEXT)),
            {"stage": "sweep", "error": "LocalModelBadOutput", "cause": "model_error"},
        ),
        (
            RuntimeError(PRIVATE_TEXT),
            {"stage": "step", "error": "RuntimeError", "cause": "internal"},
        ),
    ],
)
def test_each_failure_class_is_one_line_with_class_and_cause(
    error: Exception, expected: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    step = worker.pdi_semantic_step(_Failing(error), PRINCIPAL, 900)  # type: ignore[arg-type]
    assert step.run_once() is False
    output = capsys.readouterr().out
    assert "SYNTHETIC" not in output and "token" not in output and "example" not in output
    assert [json.loads(line) for line in output.splitlines()] == [
        {
            "event": "pdi_semantic.run",
            "counts": {"run_failed": 1},
            "recorded": False,
            **expected,
        }
    ]


# --- the failed pass is recorded --------------------------------------------------------


class _States:
    """The state store: one enabled project, its recorded passes, an injectable failure."""

    def __init__(self) -> None:
        self.passes: list[dict[str, Any]] = []
        self.coverage_error: Exception | None = None
        self.record_error: Exception | None = None

    def enabled_projects(self, principal_id: str) -> list[str]:
        return [PROJECT]

    def semantic_coverage(
        self, principal_id: str, project_id: str, *, model: str
    ) -> SemanticCoverage:
        if self.coverage_error is not None:
            raise self.coverage_error
        return SemanticCoverage(eligible=4, indexed=4)

    def record_pass(self, principal_id: str, project_id: str, **fields: Any) -> None:  # noqa: ANN401
        if self.record_error is not None:
            raise self.record_error
        self.passes.append({"project_id": project_id, **fields})


def _index(states: _States, repository: _Repository, model: _SlowModel, clock: _Clock) -> Any:  # noqa: ANN401
    @contextmanager
    def chunk_session() -> Iterator[_Repository]:
        yield repository

    @contextmanager
    def state_session() -> Iterator[_States]:
        yield states

    return ProjectDocumentSemanticIndex(
        chunk_session=chunk_session,  # type: ignore[arg-type]
        state_session=state_session,  # type: ignore[arg-type]
        model=model,
        model_name=MODEL,
        settings=SemanticIndexSettings(enabled=True, max_seconds=300),
        clock=lambda: NOW,
        monotonic=clock,
    )


def test_a_failure_while_recording_is_recorded_as_the_failed_pass() -> None:
    clock = _Clock()
    states = _States()
    states.coverage_error = _WrappedError(_DriverError("57014"))
    service = _index(states, _Repository({KIND: _passages(3)}), _SlowModel(clock, 1.0), clock)
    with pytest.raises(SemanticPassFailedError) as raised:
        service.run(PRINCIPAL)
    failure = raised.value
    assert (failure.stage, failure.cause, failure.recorded) == (
        "record",
        "db_statement_timeout",
        True,
    )
    assert states.passes == [
        {
            "project_id": PROJECT,
            "outcome": "run_failed_db_statement_timeout",
            "failed": True,
            "model": MODEL,
            "runtime_version": MODEL,  # the last embed answer (the fake reports its model)
            "coverage": None,
            "now": NOW,
        }
    ]


def test_a_failure_in_the_sweep_is_recorded_and_raised_with_its_stage() -> None:
    clock = _Clock()
    states = _States()
    repository = _Repository({KIND: _passages(3)})

    def broken(*_: object, **__: object) -> list[object]:
        raise _WrappedError(_DriverError("55P03"))

    repository.load_sources = broken  # type: ignore[method-assign]
    service = _index(states, repository, _SlowModel(clock, 1.0), clock)
    with pytest.raises(SemanticPassFailedError) as raised:
        service.run(PRINCIPAL)
    assert (raised.value.stage, raised.value.cause) == ("sweep", "db_lock_timeout")
    assert [p["outcome"] for p in states.passes] == ["run_failed_db_lock_timeout"]


def test_a_failure_the_state_cannot_record_still_reaches_the_log() -> None:
    clock = _Clock()
    states = _States()
    states.coverage_error = states.record_error = _WrappedError(_DriverError("08006"))
    service = _index(states, _Repository({KIND: _passages(3)}), _SlowModel(clock, 1.0), clock)
    with pytest.raises(SemanticPassFailedError) as raised:
        service.run(PRINCIPAL)
    assert raised.value.recorded is False and raised.value.cause == "db_connection_lost"


# --- the wall budget holds in flight ---------------------------------------------------


def test_each_embed_call_waits_at_most_the_time_the_pass_has_left() -> None:
    clock = _Clock()
    model = _SlowModel(clock, 30.0)
    report = _sweep(_Repository({KIND: _passages(80)}), model, clock, 100.0).sweep(PRINCIPAL)
    assert model.timeouts, report
    for started, timeout in zip(model.started, model.timeouts, strict=True):
        assert timeout is not None and timeout == pytest.approx(100.0 - started)
    assert clock.now <= 100.0
    assert report.counts["budget_exhausted"] == 1


def test_a_slow_embedder_never_takes_the_pass_past_its_budget_nor_skips_a_source() -> None:
    """The model is up but slower than the time left: the call is cut at the deadline,
    the pass ends `budget_exhausted`, and no source is blamed or skipped."""
    clock = _Clock()
    model = _SlowModel(clock, 250.0)
    repository = _Repository({KIND: _passages(40)})
    sweep = _sweep(repository, model, clock, 300.0)
    report = sweep.sweep(PRINCIPAL)
    assert clock.now <= 300.0, (clock.now, report.counts)
    assert report.counts.get("sources_failed", 0) == 0
    assert report.counts["budget_exhausted"] == 1
    assert not any(k.startswith("failed.") for k in report.counts)
    # Nothing was skipped: a fast model in the next pass indexes every source.
    clock.now, model.seconds = 0.0, 1.0
    again = sweep.sweep(PRINCIPAL)
    assert again.counts["sources_indexed"] == 40 - report.counts.get("sources_indexed", 0)


def test_no_call_starts_once_the_time_is_spent() -> None:
    clock = _Clock()
    model = _SlowModel(clock, 120.0)
    _sweep(_Repository({KIND: _passages(200)}), model, clock, 100.0).sweep(PRINCIPAL)
    assert all(started < 100.0 for started in model.started)
    assert clock.now <= 100.0


def test_a_lone_slow_source_cut_by_the_budget_is_not_blamed() -> None:
    """One source alone, slower than the time left: the budget, not the source, ended it.

    Without the budget mapping, the one-source branch of the bisection would count
    it `sources_failed` and skip it for the life of the sweep.
    """
    clock = _Clock()
    model = _SlowModel(clock, 250.0)
    sweep = _sweep(_Repository({KIND: _passages(1)}), model, clock, 100.0)
    report = sweep.sweep(PRINCIPAL)
    assert report.counts.get("sources_failed", 0) == 0, report.counts
    assert report.counts["budget_exhausted"] == 1
    clock.now, model.seconds = 0.0, 1.0
    assert sweep.sweep(PRINCIPAL).counts["sources_indexed"] == 1


class _SlowProbeModel(_SlowModel):
    """The first call fails fast (a bad answer from a live runtime); the fresh probe is slow."""

    def __init__(self, clock: _Clock, probe_seconds: float) -> None:
        super().__init__(clock, 1.0)
        self.probe_seconds = probe_seconds
        self.failed = False

    def available(self, *, fresh: bool = False) -> bool:
        if fresh:
            self.clock.now += self.probe_seconds
        return True

    def embed(self, request: EmbedRequest) -> EmbedResult:
        if not self.failed:
            self.failed = True
            self.started.append(self.clock.now)
            self.timeouts.append(request.timeout_s)
            self.clock.now += 1.0
            raise LocalModelUnavailable("unreachable")
        return super().embed(request)


def test_no_bisected_call_starts_after_a_probe_spent_the_time() -> None:
    """The fresh probe after a failure takes the pass past its deadline: the halves of
    the bisected group are never sent, so no call starts after it."""
    clock = _Clock()
    model = _SlowProbeModel(clock, 50.0)
    report = _sweep(_Repository({KIND: _passages(4)}), model, clock, 30.0).sweep(PRINCIPAL)
    assert model.started == [0.0], model.started
    assert report.counts["budget_exhausted"] == 1
    assert report.counts.get("sources_failed", 0) == 0


# --- the adapter honours the shorter timeout ------------------------------------------------


class _Opener:
    def __init__(self) -> None:
        self.timeouts: list[float] = []

    def open(self, request: Request, *, timeout: float) -> BytesIO:
        self.timeouts.append(timeout)
        return BytesIO(json.dumps({"embeddings": [[3.0, 4.0]]}).encode())


@pytest.mark.parametrize(("requested", "used"), [(None, 60.0), (12.5, 12.5), (90.0, 60.0)])
def test_the_adapter_uses_the_shorter_of_its_timeout_and_the_request_s(
    requested: float | None, used: float
) -> None:
    opener = _Opener()
    model = OllamaLocalModel(
        base_url="http://127.0.0.1:9",
        embed_model=MODEL,
        judge_model="judge:test",
        timeout_s=60.0,
        opener=opener,  # type: ignore[arg-type]
    )
    model.embed(EmbedRequest(texts=("synthetic",), purpose="index", timeout_s=requested))
    assert opener.timeouts == [used]


def test_an_embed_request_timeout_is_positive() -> None:
    with pytest.raises(ValueError, match="positive"):
        EmbedRequest(texts=("synthetic",), purpose="index", timeout_s=0.0)


class _TimingOutOpener:
    """The runtime answers its version probe; every embed times out."""

    def __init__(self, error: BaseException) -> None:
        self.error = error
        self.paths: list[str] = []

    def open(self, request: Request, *, timeout: float) -> BytesIO:
        self.paths.append(request.full_url.rsplit("/api/", 1)[1])
        if request.full_url.endswith("/api/version"):
            return BytesIO(json.dumps({"version": "0.0.0-synthetic"}).encode())
        raise self.error


@pytest.mark.parametrize(
    "error", [TimeoutError("read"), URLError(TimeoutError("connect"))], ids=["read", "connect"]
)
@pytest.mark.parametrize(
    ("requested", "marked_down", "code"),
    [(5.0, False, "caller_timeout"), (None, True, "unreachable"), (90.0, True, "unreachable")],
    ids=["capped-by-the-caller", "own-timeout", "longer-request"],
)
def test_only_a_timeout_the_caller_shortened_leaves_the_runtime_up(
    error: BaseException, requested: float | None, marked_down: bool, code: str
) -> None:
    """Corrective cycle 1: the pass's own budget cutting a call short says nothing
    about the runtime, so the cached probe stays up; a timeout at the adapter's
    own limit still marks the runtime down for the probe's TTL."""
    opener = _TimingOutOpener(error)
    model = OllamaLocalModel(
        base_url="http://127.0.0.1:9",
        embed_model=MODEL,
        judge_model="judge:test",
        timeout_s=60.0,
        opener=opener,  # type: ignore[arg-type]
        clock=lambda: 0.0,
    )
    assert model.available() is True
    with pytest.raises(LocalModelUnavailable) as raised:
        model.embed(EmbedRequest(texts=("synthetic",), purpose="index", timeout_s=requested))
    assert str(raised.value) == code
    # Within the probe TTL the cached answer is used: no new probe call.
    assert model.available() is (not marked_down)
    assert opener.paths == ["version", "embed"]
