"""WP-LMR-3: semantic constraint signals against a live server.

The `database` tier, on a disposable head-migrated clone, with a fake judge. What only
a database can show: that the candidate read finds linked, indexed mail and nothing
else; that a judged pair becomes a `semantic` signal listed with its judge; that a
pair the title rules hold, or one a person dismissed, is never duplicated or
resurrected; that the title rules' rescans leave semantic signals alone while their
own evidence takes over an undecided one; that a version change rescans; that an
unreachable model or an unreadable answer leaves the message to be judged again; and
that a confirmation links the message as evidence.

Every identifier, subject and body here is synthetic.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

import pytest
from sqlalchemy import Engine, func, select, update
from sqlalchemy.engine import Connection

from my_pa.application import constraint_semantic_signals as semantic_module
from my_pa.application import constraint_signals as sweep_module
from my_pa.application.constraint_semantic_signals import SemanticSignalSweep
from my_pa.contracts.local_model import (
    EmbedRequest,
    EmbedResult,
    JudgeRequest,
    JudgeResult,
    LocalModelBadOutput,
)
from my_pa.domain.project_controls.semantic_signals import PROMPT_VERSION
from my_pa.domain.search.semantic_sources import Chunk, SemanticSourceKind, SourceDocument
from my_pa.infrastructure.persistence.constraint_signals import SqlSemanticSignalStore
from my_pa.infrastructure.persistence.embedding_chunks import SqlChunkRepository
from my_pa.infrastructure.persistence.tables import (
    communication_messages,
    constraint_semantic_scans,
    constraint_signals,
    project_constraint_evidence_links,
)
from tests.database.communications_search_world import World
from tests.database.test_constraint_persistence_adapter import PRINCIPAL_A, PRINCIPAL_B, PROJECT_A
from tests.database.test_constraint_signals import (
    FENCE,
    LATER,
    NOW,
    SWITCHGEAR,
    TRAILER,
    _decide,
    _list,
    _mail,
    _seed,
    _signals,
    _sweeper,
)

pytestmark = pytest.mark.database

MODEL: Final = "vec:test"
JUDGE: Final = "judge:test"
#: One axis per Constraint, so the nearest is chosen by construction.
AXES: Final = {TRAILER: (1.0, 0.0, 0.0), FENCE: (0.0, 1.0, 0.0), SWITCHGEAR: (0.0, 0.0, 1.0)}


@dataclass
class _Judge:
    """A fake local model: answers `relevant` with the codes it is given."""

    codes: tuple[str, ...] = ("PRMT.05",)
    up: bool = True
    bad: bool = False
    requests: list[JudgeRequest] = field(default_factory=list)

    def available(self, *, fresh: bool = False) -> bool:
        return self.up

    def embed(self, request: EmbedRequest) -> EmbedResult:  # pragma: no cover
        raise AssertionError("never called")

    def judge(self, request: JudgeRequest) -> JudgeResult:
        self.requests.append(request)
        if self.bad:
            raise LocalModelBadOutput("judge_output_not_a_json_object")
        output: Mapping[str, object] = {"relevant": list(self.codes)}
        return JudgeResult(
            output=output,
            model=JUDGE,
            prompt_version=request.prompt_version,
            runtime_version="0",
            latency_ms=1,
            input_truncated=False,
        )


class _Session:
    def __init__(self, connection: Connection) -> None:
        self.signals = SqlSemanticSignalStore(connection)
        self.index = SqlChunkRepository(connection)


def _semantic(engine: Engine, judge: _Judge, *, clock: datetime = NOW) -> SemanticSignalSweep:
    @contextmanager
    def session() -> Iterator[_Session]:
        with engine.begin() as connection:
            yield _Session(connection)

    return SemanticSignalSweep(
        session=session,  # type: ignore[arg-type]
        model=judge,
        embed_model=MODEL,
        judge_model=JUDGE,
        clock=lambda: clock,
    )


def _digest(engine: Engine, message_id: str) -> str:
    m = communication_messages
    with engine.begin() as connection:
        return str(
            connection.execute(
                select(
                    func.coalesce(
                        m.c.search_text_sha256,
                        func.encode(
                            func.sha256(func.convert_to(func.coalesce(m.c.subject, ""), "UTF8")),
                            "hex",
                        ),
                    )
                ).where(m.c.message_id == message_id)
            ).scalar_one()
        )


def _index(
    engine: Engine,
    kind: SemanticSourceKind,
    source_id: str,
    version: str,
    vector: tuple[float, ...],
    *,
    project_id: str | None = None,
) -> None:
    with engine.begin() as connection:
        SqlChunkRepository(connection).replace_source(
            PRINCIPAL_A,
            SourceDocument(
                kind=kind,
                source_id=source_id,
                source_version=version,
                title="t",
                body="b",
                derived=False,
                project_id=project_id,
            ),
            [Chunk(chunk_no=0, text="t")],
            [vector],
            model=MODEL,
            chunking_version="chunks_v1",
            at=NOW,
        )


def _index_message(engine: Engine, message_id: str, vector: tuple[float, ...]) -> None:
    _index(
        engine,
        SemanticSourceKind.COMMUNICATION_MESSAGE,
        message_id,
        _digest(engine, message_id),
        vector,
    )


def _scans(engine: Engine) -> dict[str, Any]:
    with engine.begin() as connection:
        rows = connection.execute(select(constraint_semantic_scans)).all()
    return {row.message_id: row for row in rows}


@pytest.fixture
def staged(migrated_engine: Engine) -> Engine:
    with migrated_engine.begin() as connection:
        _seed(connection)
    for constraint_id, axis in AXES.items():
        _index(
            migrated_engine,
            SemanticSourceKind.CONSTRAINT,
            constraint_id,
            "1",
            axis,
            project_id=PROJECT_A,
        )
    return migrated_engine


def _thread(engine: Engine, tag: str, world: World | None = None) -> tuple[str, str]:
    """A title-matched message and a silent reply in its conversation, both indexed."""
    world = world or World(engine, principal_id=PRINCIPAL_A, tag=tag)
    named = _mail(
        world, 1, "Temp Fence Permit", "The Temp Fence Permit was filed.", conversation="cf"
    )
    reply = _mail(
        world,
        2,
        "Re: gate posts",
        "Gate posts go in Monday; the inspector is booked.",
        day=21,
        conversation="cf",
    )
    _index_message(engine, named, (0.1, 1.0, 0.0))
    _index_message(engine, reply, (0.2, 1.0, 0.1))
    _sweeper(engine).sweep(PRINCIPAL_A)
    return named, reply


def test_a_silent_reply_in_a_linked_conversation_is_flagged_and_listed_as_semantic(
    staged: Engine,
) -> None:
    named, reply = _thread(staged, "ma")
    assert [s.item_ref for s in _signals(staged)] == [named]  # the title rule misses the reply

    judge = _Judge()
    report = _semantic(staged, judge).sweep(PRINCIPAL_A)
    assert report.counts["messages_judged"] == 2
    # The named message's pair is the title rule's: left alone, never duplicated.
    assert report.counts["signals_created"] == 1
    assert report.counts["signals_unchanged"] == 1
    by_item = {s.item_ref: s for s in _signals(staged)}
    assert len(_signals(staged)) == 2
    assert by_item[named].signal_source == "rule" and by_item[named].judge_model is None
    semantic = by_item[reply]
    assert (semantic.constraint_id, semantic.signal_source, semantic.state) == (
        FENCE,
        "semantic",
        "new",
    )
    assert (semantic.judge_model, semantic.prompt_version, semantic.rule_version) == (
        JUDGE,
        PROMPT_VERSION,
        "semantic_v1",
    )
    assert list(semantic.reasons) == ["semantic_judge"]
    # The judge saw the Fence first: the reply's vector is nearest its axis.
    assert judge.requests[0].user.splitlines()[1].startswith("- PRMT.05:")

    page = _list(staged)
    listed = {entry["item"]["item_ref"]: entry for entry in page["signals"]}  # type: ignore[index,union-attr]
    assert listed[reply]["signal_source"] == "semantic"
    assert listed[reply]["judge"] == {"model": JUDGE, "prompt_version": PROMPT_VERSION}
    assert listed[named]["signal_source"] == "rule" and listed[named]["judge"] is None

    again = _semantic(staged, judge).sweep(PRINCIPAL_A)
    assert "messages_judged" not in again.counts
    assert len(judge.requests) == 2
    assert {row.outcome for row in _scans(staged).values()} == {"judged"}


def test_unlinked_or_unindexed_mail_is_never_read_nor_marked(staged: Engine) -> None:
    world = World(staged, principal_id=PRINCIPAL_A, tag="mb")
    lone = _mail(world, 5, "Lunch", "Pizza at noon.", conversation="other")
    _index_message(staged, lone, (0.0, 1.0, 0.0))
    named, reply = _thread(staged, "mb", world)
    with staged.begin() as connection:  # the reply's index rows vanish
        SqlChunkRepository(connection).delete_sources(
            PRINCIPAL_A, SemanticSourceKind.COMMUNICATION_MESSAGE, None, [reply]
        )
    with staged.begin() as connection:  # the candidate read itself is the project test
        found = SqlSemanticSignalStore(connection).candidates(
            PRINCIPAL_A,
            since=NOW - timedelta(days=45),
            model=MODEL,
            rule_version="semantic_v1",
            prompt_version=PROMPT_VERSION,
            judge_model=JUDGE,
            max_bad_outputs=3,
            limit=50,
        )
    assert [row.message_id for row in found] == [named]
    judge = _Judge()
    _semantic(staged, judge).sweep(PRINCIPAL_A)
    assert set(_scans(staged)) == {named}
    assert len(judge.requests) == 1


def test_another_principal_judges_nothing_of_these(staged: Engine) -> None:
    _thread(staged, "md")
    judge = _Judge()
    report = _semantic(staged, judge).sweep(PRINCIPAL_B)
    assert judge.requests == [] and _scans(staged) == {}
    assert report.counts == {"projects_without_open_constraints": 1}


def test_a_dismissed_semantic_pair_is_never_resurrected_even_under_a_new_prompt(
    staged: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, reply = _thread(staged, "me")
    _semantic(staged, _Judge()).sweep(PRINCIPAL_A)
    [signal] = _signals(staged, item_ref=reply)
    assert _decide(staged, signal.signal_id, "dismiss")[0]["outcome"] == "dismissed"

    monkeypatch.setattr(semantic_module, "PROMPT_VERSION", "csig-judge-v3")
    report = _semantic(staged, _Judge(), clock=LATER).sweep(PRINCIPAL_A)
    assert report.counts["messages_judged"] == 2  # the new prompt rescans both
    [after] = _signals(staged, item_ref=reply)
    assert (after.signal_id, after.state, after.prompt_version) == (
        signal.signal_id,
        "dismissed",
        PROMPT_VERSION,
    )
    assert report.counts.get("signals_created", 0) == 0


def test_a_new_prompt_version_refreshes_an_undecided_semantic_signal(
    staged: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, reply = _thread(staged, "mf")
    _semantic(staged, _Judge()).sweep(PRINCIPAL_A)
    monkeypatch.setattr(semantic_module, "PROMPT_VERSION", "csig-judge-v3")
    report = _semantic(staged, _Judge(), clock=LATER).sweep(PRINCIPAL_A)
    assert report.counts["signals_refreshed"] == 1
    [after] = _signals(staged, item_ref=reply)
    assert (after.prompt_version, after.version) == ("csig-judge-v3", 2)
    assert {row.prompt_version for row in _scans(staged).values()} == {"csig-judge-v3"}


def test_a_rejudgement_that_names_nothing_retires_the_undecided_semantic_signal(
    staged: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    named, _ = _thread(staged, "mg")
    _semantic(staged, _Judge()).sweep(PRINCIPAL_A)
    monkeypatch.setattr(semantic_module, "PROMPT_VERSION", "csig-judge-v3")
    report = _semantic(staged, _Judge(codes=()), clock=LATER).sweep(PRINCIPAL_A)
    assert report.counts["signals_retired"] == 1
    assert [s.item_ref for s in _signals(staged)] == [named]  # the rule's pair is untouched


def test_the_title_rules_rescan_leaves_semantic_signals_alone_and_their_evidence_takes_over(
    staged: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, reply = _thread(staged, "mh")
    _semantic(staged, _Judge()).sweep(PRINCIPAL_A)
    monkeypatch.setattr(sweep_module, "RULE_VERSION", "constraint_signal_v4")
    _sweeper(staged, clock=LATER).sweep(PRINCIPAL_A)  # rescans the reply, finds nothing
    [kept] = _signals(staged, item_ref=reply)
    assert kept.signal_source == "semantic"

    with staged.begin() as connection:  # the reply now names the title
        connection.execute(
            update(communication_messages)
            .where(communication_messages.c.message_id == reply)
            .values(search_text="The Temp Fence Permit gate posts.", search_text_sha256="c" * 64)
        )
    _sweeper(staged, clock=LATER + timedelta(hours=1)).sweep(PRINCIPAL_A)
    [taken] = _signals(staged, item_ref=reply)
    assert (taken.signal_id, taken.signal_source, taken.judge_model, taken.prompt_version) == (
        kept.signal_id,
        "rule",
        None,
        None,
    )


def test_the_model_asleep_marks_nothing_and_the_next_pass_judges(staged: Engine) -> None:
    _thread(staged, "mi")
    report = _semantic(staged, _Judge(up=False)).sweep(PRINCIPAL_A)
    assert report.counts == {"skipped_unavailable": 1}
    assert _scans(staged) == {}
    assert _semantic(staged, _Judge()).sweep(PRINCIPAL_A).counts["messages_judged"] == 2


def test_an_unreadable_answer_is_retried_a_bounded_number_of_times(staged: Engine) -> None:
    _thread(staged, "mj")
    bad = _Judge(bad=True)
    for attempt in range(1, 4):
        report = _semantic(staged, bad).sweep(PRINCIPAL_A)
        assert report.counts["judge_bad_output"] == 2
        assert {row.bad_output_count for row in _scans(staged).values()} == {attempt}
    report = _semantic(staged, bad).sweep(PRINCIPAL_A)
    assert "judge_bad_output" not in report.counts
    assert len(bad.requests) == 6


def test_confirming_a_semantic_signal_links_the_message_as_evidence(staged: Engine) -> None:
    _, reply = _thread(staged, "mk")
    _semantic(staged, _Judge()).sweep(PRINCIPAL_A)
    [signal] = _signals(staged, item_ref=reply)
    [answer] = _decide(staged, signal.signal_id, "confirm")
    assert answer["outcome"] == "confirmed"
    with staged.begin() as connection:
        link = connection.execute(
            select(project_constraint_evidence_links).where(
                project_constraint_evidence_links.c.evidence_ref == reply
            )
        ).one()
    assert (link.constraint_id, link.evidence_kind) == (FENCE, "communication_message")
    assert _signals(staged, item_ref=reply)[0].evidence_link_id == link.evidence_link_id


def test_an_undecided_semantic_signal_of_an_old_version_outside_the_window_is_removed(
    staged: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, reply = _thread(staged, "ml")
    _semantic(staged, _Judge()).sweep(PRINCIPAL_A)
    monkeypatch.setattr(semantic_module, "PROMPT_VERSION", "csig-judge-v3")
    report = _semantic(staged, _Judge(), clock=NOW + timedelta(days=60)).sweep(PRINCIPAL_A)
    assert report.counts["signals_expired"] == 1
    assert _signals(staged, item_ref=reply) == []
    assert len(_signals(staged, signal_source="rule")) == 1


def test_the_semantic_scan_ledger_refuses_an_inconsistent_row(staged: Engine) -> None:
    from sqlalchemy.exc import IntegrityError

    _thread(staged, "mm")
    with pytest.raises(IntegrityError), staged.begin() as connection:
        connection.execute(
            constraint_semantic_scans.insert().values(
                principal_id=PRINCIPAL_A,
                message_id="cmsg_semanticaaaa0001",
                content_digest="a" * 64,
                rule_version="semantic_v1",
                prompt_version=PROMPT_VERSION,
                judge_model=JUDGE,
                outcome="judged",
                bad_output_count=2,
                scanned_at=NOW,
            )
        )
    with pytest.raises(IntegrityError), staged.begin() as connection:
        connection.execute(
            update(constraint_signals).values(signal_source="semantic")
        )  # a semantic row must name its judge


def test_the_title_rules_expiry_never_removes_a_current_semantic_signal(staged: Engine) -> None:
    _, reply = _thread(staged, "mn")
    _semantic(staged, _Judge()).sweep(PRINCIPAL_A)
    _sweeper(staged, clock=NOW + timedelta(days=60)).sweep(PRINCIPAL_A)
    [kept] = _signals(staged, item_ref=reply)
    assert kept.signal_source == "semantic"
