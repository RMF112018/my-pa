"""WP-MPL: the mail project link pass and how the cycle worker runs it.

The pass applies only the difference, within its work budget, touches only the
deterministic methods' rows, writes nothing on a pass with nothing changed, and
reports closed counts only. Its cursor is stored, so a new pass object (a
restarted worker) continues the sweep, and a rules change restarts it. A failing
range is skipped, never blocking the later ones, and retried by the next sweep; a
row the table would refuse is dropped and counted. The CLI's `run` keeps snapshot
counts unsummed and fails closed when no sweep completes. The step is
composed only with its own switch (never needing a model), under its own lock and
interval, and a failing pass is one closed line, never a failed step. The settings
default off with the documented budget.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Final

import apps.worker as worker
import pytest
from pydantic import ValidationError

import my_pa.bootstrap.mail_project_links as cli
from my_pa.application.mail_project_links import (
    MailProjectLinkPass,
    MailProjectLinkReport,
    MailProjectLinkSettings,
    MailProjectLinkStore,
)
from my_pa.bootstrap.entity_links import ENTITY_LINKS_LOCK_KEY
from my_pa.bootstrap.mail_project_links import MAIL_PROJECT_LINKS_LOCK_KEY
from my_pa.bootstrap.settings import Settings, SettingsError
from my_pa.domain.search.mail_project_links import (
    RULES_VERSION,
    Hit,
    Link,
    LinkMethod,
    MessageFact,
    ProjectKeys,
    evidence_for_token,
)
from my_pa.infrastructure.jobs.cycle_scheduler import VECTOR_INDEX_LOCK_KEY

PRINCIPAL: Final = "prn_workermpl00001"
DATABASE: Final = "postgresql+psycopg://user@db.invalid/my_pa"
NOW: Final = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
A: Final = "prj_workermplaaaa01"

type Key = tuple[str, str, str]


MESSAGES: Final = {"m1": "c1", "m2": "c1", "m3": None}


class _Store:
    """An in-memory store: three messages, one Project number, rows in a dict."""

    def __init__(
        self,
        *,
        fail: str | None = None,
        messages: dict[str, str | None] | None = None,
        fail_on: str | None = None,
    ) -> None:
        self.fail = fail
        self.fail_on = fail_on
        self.cursor_row: tuple[str | None, str] | None = None
        self.projects_read = 0
        self.evidence = "sig:csg_x1"
        self.messages = dict(MESSAGES if messages is None else messages)
        self.rows: dict[Key, tuple[int, str, str]] = {}
        self.writes = 0
        self.ranges: list[tuple[str | None, int, int]] = []
        self.chunks: dict[str, str | None] = {}

    def projects(self, principal_id: str) -> list[ProjectKeys]:
        self.projects_read += 1
        if self.fail == "tokens":
            raise KeyError("private detail")
        return [ProjectKeys(A, "N302602")]

    def cursor(self, principal_id: str) -> tuple[str | None, str] | None:
        if self.fail == "cursor":
            raise _CodedError("OperationalError")
        return self.cursor_row

    def save_cursor(
        self, principal_id: str, after: str | None, rules_version: str, now: datetime
    ) -> None:
        self.cursor_row = (after, rules_version)

    def range_ids(self, principal_id: str, after: str | None, limit: int) -> list[str]:
        if self.fail == "range":
            raise _CodedError("QueryCanceled")
        ids = sorted(m for m in self.messages if after is None or m > after)[:limit]
        self.ranges.append((after, limit, len(ids)))
        return ids

    def range_messages(self, principal_id: str, message_ids: Sequence[str]) -> list[MessageFact]:
        if self.fail_on is not None and self.fail_on in message_ids:
            raise _CodedError("ForeignKeyViolation")
        conversations = {self.messages[m] for m in message_ids} - {None}
        return [
            MessageFact(m, c)
            for m, c in sorted(self.messages.items())
            if m in message_ids or c in conversations
        ]

    def number_hits(
        self, principal_id: str, tokens: Mapping[str, str], message_ids: Sequence[str]
    ) -> list[Hit]:
        assert tokens == {"n302602": A}
        hit = Hit("m1", A, LinkMethod.NUMBER_SUBJECT, evidence_for_token("n302602"))
        return [hit] if "m1" in message_ids else []

    def rule_hits(self, principal_id: str, message_ids: Sequence[str]) -> list[Hit]:
        hit = Hit("m1", A, LinkMethod.TITLE_RULE, self.evidence)
        return [hit] if "m1" in message_ids else []

    def participant_hits(
        self, principal_id: str, as_of: datetime, message_ids: Sequence[str]
    ) -> list[Hit]:
        assert as_of == NOW
        return []

    def stored(
        self,
        principal_id: str,
        methods: Collection[str],
        after: str | None = None,
        upto: str | None = None,
    ) -> dict[Key, tuple[int, str, str]]:
        return {
            key: value
            for key, value in self.rows.items()
            if key[2] in methods
            and (after is None or key[0] > after)
            and (upto is None or key[0] <= upto)
        }

    def insert(
        self, principal_id: str, rows: Sequence[Link], rules_version: str, now: datetime
    ) -> int:
        for link in rows:
            self.rows[(link.message_id, link.project_id, link.method)] = (
                link.tier,
                link.evidence,
                rules_version,
            )
        self.writes += len(rows)
        return len(rows)

    def update(
        self, principal_id: str, rows: Sequence[Link], rules_version: str, now: datetime
    ) -> int:
        return self.insert(principal_id, rows, rules_version, now)

    def delete(self, principal_id: str, keys: Sequence[Key]) -> int:
        for key in keys:
            del self.rows[key]
        self.writes += len(keys)
        return len(keys)

    def set_chunk_projects(self, principal_id: str, wanted: Mapping[str, str | None]) -> int:
        changed = sum(1 for m, p in wanted.items() if self.chunks.get(m) != p)
        self.chunks.update(wanted)
        return changed

    def coverage(self, principal_id: str) -> dict[str, int]:
        return {}


class _CodedError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__("SELECT ... a private value")
        self.code = code


def _pass(store: _Store, max_messages: int = 100, range_size: int = 500) -> MailProjectLinkPass:
    @contextmanager
    def session() -> Iterator[MailProjectLinkStore]:
        # One transaction: a failure rolls back the rows, chunks and cursor it wrote.
        saved = (dict(store.rows), dict(store.chunks), store.cursor_row)
        try:
            yield store
        except Exception:
            store.rows, store.chunks, store.cursor_row = saved
            raise

    return MailProjectLinkPass(
        sessions=session,
        settings=MailProjectLinkSettings(max_messages=max_messages, range_size=range_size),
        clock=lambda: NOW,
    )


def test_a_pass_writes_the_derivation_and_a_second_pass_writes_nothing() -> None:
    store = _Store()
    report = _pass(store).run(PRINCIPAL)
    assert report.counts["inserted"] == 3
    assert report.counts["method_conversation"] == 1
    assert report.counts["unlinked"] == 1
    assert report.counts["sweep_completed"] == 1
    assert set(store.rows) == {
        ("m1", A, "number_subject"),
        ("m1", A, "title_rule"),
        ("m2", A, "conversation"),
    }
    assert store.chunks == {"m1": A, "m2": A, "m3": None}
    assert all(value[2] == RULES_VERSION for value in store.rows.values())
    before = store.writes
    again = _pass(store).run(PRINCIPAL)
    assert store.writes == before
    assert (again.counts["inserted"], again.counts["updated"], again.counts["deleted"]) == (0, 0, 0)
    assert again.counts["chunks_updated"] == 0


def test_counts_are_closed_names_and_integers_only() -> None:
    report = _pass(_Store()).run(PRINCIPAL)
    assert all(isinstance(value, int) for value in report.counts.values())
    assert not any("m1" in name or "N302602" in name for name in report.counts)
    assert (report.stage, report.error) == (None, None)


def _corpus() -> dict[str, str | None]:
    corpus: dict[str, str | None] = {f"m{n:03d}": None for n in range(1, 26)}
    corpus.update({"m1": "c1", "m2": "c1", "m3": None})
    return corpus


def test_the_work_budget_bounds_each_pass_and_a_new_pass_object_continues_the_sweep() -> None:
    """Every pass is a fresh object (a restarted worker): the stored cursor carries on."""
    store = _Store(messages=_corpus())
    seen = passes = 0
    for _ in range(10):
        passes += 1
        report = _pass(store, max_messages=10, range_size=4).run(PRINCIPAL)
        assert report.counts["messages_examined"] <= 10
        assert all(limit <= 4 for _, limit, _ in store.ranges)
        seen += report.counts["messages_examined"]
        if report.counts.get("sweep_completed"):
            break
        assert store.cursor_row is not None and store.cursor_row[0] is not None
    assert passes == 3 and seen == len(_corpus())
    assert ("m2", A, "conversation") in store.rows
    assert store.cursor_row == (None, RULES_VERSION)  # reset: the next pass starts over
    restart = _pass(store, max_messages=1000).run(PRINCIPAL)
    assert restart.counts["inserted"] == 0 and restart.counts["sweep_completed"] == 1
    assert restart.counts["messages_examined"] == len(_corpus())


def test_a_cursor_of_another_rules_version_starts_a_new_sweep() -> None:
    store = _Store(messages=_corpus())
    store.cursor_row = ("m020", "mpl-v0")
    report = _pass(store, max_messages=1000).run(PRINCIPAL)
    assert store.ranges[0][0] is None
    assert report.counts["messages_examined"] == len(_corpus())
    store.ranges.clear()
    store.cursor_row = ("m020", RULES_VERSION)
    resumed = _pass(store, max_messages=1000).run(PRINCIPAL)
    assert store.ranges[0][0] == "m020"
    assert resumed.counts["messages_examined"] == len([m for m in _corpus() if m > "m020"])


def test_the_projects_are_read_inside_every_range_and_tokens_are_not_summed() -> None:
    store = _Store()
    report = _pass(store, range_size=1).run(PRINCIPAL)
    assert report.counts["ranges"] == 4 == store.projects_read  # the 4th finds the end
    assert (report.counts["tokens"], report.counts["tokens_ambiguous"]) == (1, 0)


def test_a_vanished_link_is_deleted_and_a_changed_one_updated() -> None:
    store = _Store()
    store.rows[("m3", A, "participant")] = (3, "ppt:eppt_gone", RULES_VERSION)
    store.rows[("m1", A, "title_rule")] = (2, "sig:csg_x1", "mpl-v0")
    report = _pass(store).run(PRINCIPAL)
    assert report.counts["deleted"] == 1
    assert report.counts["updated"] == 1
    assert ("m3", A, "participant") not in store.rows
    assert store.rows[("m1", A, "title_rule")][2] == RULES_VERSION


def test_rows_of_a_method_the_pass_does_not_own_are_never_touched() -> None:
    store = _Store()
    store.rows[("m3", A, "neighbour_vote")] = (8, "nn:x1", "suggest-v1")
    _pass(store).run(PRINCIPAL)
    assert store.rows[("m3", A, "neighbour_vote")] == (8, "nn:x1", "suggest-v1")


def test_a_failure_reports_its_stage_and_error_class_never_its_message() -> None:
    stopped = _pass(_Store(fail="cursor")).run(PRINCIPAL)
    assert (stopped.counts, stopped.stage, stopped.error) == (
        {"run_failed": 1},
        "cursor",
        "OperationalError",
    )
    skipped = _pass(_Store(fail="range")).run(PRINCIPAL)
    assert skipped.counts["run_failed"] == 1
    assert (skipped.stage, skipped.error) == ("skip", "QueryCanceled")
    tokens = _pass(_Store(fail="tokens")).run(PRINCIPAL)
    assert (tokens.stage, tokens.error) == ("range", "KeyError")
    assert tokens.counts["ranges_failed"] == 1 and "run_failed" not in tokens.counts


def test_a_failing_range_is_skipped_and_the_later_ranges_still_examined() -> None:
    store = _Store(messages=_corpus(), fail_on="m005")
    report = _pass(store, max_messages=1000, range_size=4).run(PRINCIPAL)
    assert (report.stage, report.error) == ("range", "ForeignKeyViolation")
    assert report.counts["ranges_failed"] == 1
    assert report.counts["messages_skipped"] == 4
    assert report.counts["messages_examined"] == len(_corpus())
    assert report.counts["sweep_completed"] == 1
    assert "run_failed" not in report.counts
    skipped = sorted(_corpus())[4:8]
    assert "m005" in skipped
    # The ranges after the failing one were written; the failing one rolled back.
    assert store.chunks.keys() == set(_corpus()) - set(skipped)
    # The next full sweep examines it again.
    store.fail_on = None
    again = _pass(store, max_messages=1000, range_size=4).run(PRINCIPAL)
    assert again.error is None and "ranges_failed" not in again.counts
    assert store.chunks.keys() == set(_corpus())


def test_a_row_the_table_would_refuse_is_dropped_and_counted() -> None:
    store = _Store()
    store.evidence = "sig:RE N302602 pay app"
    report = _pass(store).run(PRINCIPAL)
    assert report.counts["links_invalid"] == 1
    assert ("m1", A, "title_rule") not in store.rows
    assert ("m1", A, "number_subject") in store.rows
    assert report.error is None


class _Passes:
    def __init__(self, reports: list[MailProjectLinkReport]) -> None:
        self.reports = reports

    def run(self, principal_id: str) -> MailProjectLinkReport:
        return self.reports.pop(0)


def _cli_run(monkeypatch: pytest.MonkeyPatch, reports: list[MailProjectLinkReport]) -> object:
    monkeypatch.setattr(cli, "mail_project_link_pass", lambda *_: _Passes(reports))
    return cli._run(None, None, PRINCIPAL)  # type: ignore[arg-type]


def test_cli_run_sums_work_but_keeps_the_last_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = _cli_run(
        monkeypatch,
        [
            MailProjectLinkReport({"tokens": 4, "tokens_ambiguous": 1, "inserted": 2}),
            MailProjectLinkReport(
                {"tokens": 5, "tokens_ambiguous": 0, "inserted": 3, "sweep_completed": 1}
            ),
        ],
    )
    assert outcome == {
        "counts": {"inserted": 5, "sweep_completed": 1, "tokens": 5, "tokens_ambiguous": 0}
    }


def test_cli_run_without_a_completed_sweep_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "MAX_RUN_PASSES", 2)
    outcome = _cli_run(
        monkeypatch, [MailProjectLinkReport({"inserted": 1}), MailProjectLinkReport({})]
    )
    assert outcome == {"counts": {"inserted": 1}, "stage": "run", "error": "sweep_incomplete"}


def test_cli_run_reports_skipped_ranges(monkeypatch: pytest.MonkeyPatch) -> None:
    outcome = _cli_run(
        monkeypatch,
        [
            MailProjectLinkReport(
                {"ranges_failed": 1, "sweep_completed": 1}, stage="range", error="QueryCanceled"
            )
        ],
    )
    assert outcome == {
        "counts": {"ranges_failed": 1, "sweep_completed": 1},
        "stage": "range",
        "error": "QueryCanceled",
    }


def test_the_step_logs_the_stage_and_error_class(capsys: pytest.CaptureFixture[str]) -> None:
    links = _Links(MailProjectLinkReport({"run_failed": 1}, stage="range", error="QueryCanceled"))
    assert worker._run_mail_project_links(links, PRINCIPAL) is True  # type: ignore[arg-type]
    assert _lines(capsys) == [
        {
            "event": "mail_project_links.run",
            "counts": {"run_failed": 1},
            "stage": "range",
            "error": "QueryCanceled",
        }
    ]


class _Links:
    def __init__(self, outcome: MailProjectLinkReport | Exception) -> None:
        self.outcome = outcome

    def run(self, principal_id: str) -> MailProjectLinkReport:
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]


def test_a_step_run_logs_one_counts_only_line(capsys: pytest.CaptureFixture[str]) -> None:
    links = _Links(MailProjectLinkReport({"links": 2, "inserted": 1}))
    assert worker._run_mail_project_links(links, PRINCIPAL) is True  # type: ignore[arg-type]
    assert _lines(capsys) == [
        {"event": "mail_project_links.run", "counts": {"inserted": 1, "links": 2}}
    ]


def test_a_failing_run_is_one_closed_line_and_still_completes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    links = _Links(RuntimeError("private detail"))
    assert worker._run_mail_project_links(links, PRINCIPAL) is True  # type: ignore[arg-type]
    assert _lines(capsys) == [
        {
            "event": "mail_project_links.run",
            "counts": {"run_failed": 1},
            "stage": "step",
            "error": "RuntimeError",
        }
    ]


def _settings(**values: object) -> Settings:
    return Settings(database_url=DATABASE, **values)  # type: ignore[arg-type]


def test_the_switch_off_composes_nothing() -> None:
    assert worker.mail_project_links_steps(_settings(), None, PRINCIPAL) == []  # type: ignore[arg-type]


def test_the_step_runs_on_its_own_switch_lock_and_interval_without_the_model() -> None:
    on = _settings(mail_project_links_enabled=True, mail_project_links_interval_seconds=1800)
    assert on.local_model_enabled is False
    [step] = worker.mail_project_links_steps(on, None, PRINCIPAL)  # type: ignore[arg-type]
    assert step.name == "mail_project_links"
    assert step.lock_key == MAIL_PROJECT_LINKS_LOCK_KEY
    assert MAIL_PROJECT_LINKS_LOCK_KEY not in {VECTOR_INDEX_LOCK_KEY, ENTITY_LINKS_LOCK_KEY}
    assert step.interval_seconds == 1800


def test_the_settings_default_off_with_the_documented_budget() -> None:
    fields = Settings.model_fields
    assert fields["mail_project_links_enabled"].default is False
    assert fields["mail_project_links_interval_seconds"].default == 3600
    assert fields["mail_project_links_max_per_pass"].default == 5000


@pytest.mark.parametrize(
    "values",
    [
        {"mail_project_links_interval_seconds": 10},
        {"mail_project_links_max_per_pass": 0},
    ],
)
def test_bad_settings_are_refused(values: dict[str, object]) -> None:
    with pytest.raises((SettingsError, ValidationError)):
        _settings(**values)
