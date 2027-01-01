"""MPI-DDEP 07 final, I1 and I5: where a statement stands, who read the finished brief, and
what the reader's last word does. The outcomes were written down before the code, in
`fixtures/final_r01_outcomes.json`; the names of the cases are the reviewer's.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine, text

from my_pa.application.brief_document import text_sha256
from my_pa.application.joint_research import moment
from my_pa.application.research_admission import Kept
from tests.database.test_prep_brief_and_write import body_of
from tests.database.test_prep_notebook_service import (
    PROJECT,
    effects,
    first,
    put_register,
    register_files,
    service,
)
from tests.database.test_prep_service import native, written
from tests.ddep_joint.authority import CONTROLLER, READER
from tests.ddep_joint.documents import CLAIM, Reader, coded, part, plain
from tests.ddep_joint.invented import OLD, SOURCES, answer, packet, source
from tests.ddep_joint.native import WORKER
from tests.ddep_joint.packets import MINUTE
from tests.ddep_joint.service import Service, in_series

pytestmark = pytest.mark.database

NOTHING = (0, 0, 0, 0, 0)
PRONOUN, NAMED = "Evan Bode has it.", "Evan Bode has the lift key."
C2 = part("claim", claim_id="C2")
ACTION = part("item", item_id="ACC-001", fields=["asks"])
type Whole = Callable[[Reader, Mapping[str, object] | None], object]


def nothing_done(stage: Service) -> None:
    assert effects(stage)[2] == 0 and effects(stage)[1] == 0
    assert all(one.prep_version is None for one in stage.comp.store.editions(
        [stage.first.meeting_id]))  # fmt: skip


def with_a_note(url: str, root: Path, says: str, title: str | None = None) -> Service:
    """A second true claim, C2, about the lift key, for topic T3."""
    engine = create_engine(url)
    put_register(engine, moment(OLD))
    engine.dispose()
    note = source("lift-note", "DOCUMENTS", f"About the lift key\n\n{says}\n")
    of = packet(root / "initial", sources=(*SOURCES, note, *register_files(url)))
    if title is not None:
        path = of.folder / "PACKET.json"
        document = json.loads(path.read_text())
        next(x for x in document["sources"] if x["source_id"] == "lift-note")["title"] = title
        path.write_text(json.dumps(document))
    return Service(url, root / "run", in_series(of, PROJECT), register=True)


def two_claims(stage: Service, says: str) -> dict[str, Any]:
    given = answer(stage.first, stage.request(stage.first))
    note = next(x for x in stage.first.document["sources"] if x["source_id"] == "lift-note")
    place = {"source": "lift-note@1", "place": note["locators"][0], "readable": "line 3"}
    given["claims"].append(
        {**given["claims"][0], "claim_id": "C2", "topic_id": "T3", "lane": "DOCUMENTS",
         "assertion": says, "sources": [place], "authority_basis": "the note",
         "owner_basis": "the note"}
    )  # fmt: skip
    return given


def changed(document: bytes, change: Callable[[dict[str, Any]], object]) -> bytes:
    said = json.loads(document)
    change(said)
    return json.dumps(said).encode()


def under_topic_one(document: dict[str, Any]) -> None:
    document["sections"][0]["parts"] = [CLAIM, C2]


def under_no_topic(document: dict[str, Any]) -> None:
    document["sections"].append({"heading": "The key", "parts": [C2]})


@pytest.mark.parametrize(
    ("says", "document", "why"),
    [
        (PRONOUN, plain(ACTION, C2), "subject_not_named"),
        (PRONOUN, coded(front=[ACTION, C2]), "claim_of_another_topic"),
        (NAMED, changed(plain(), under_topic_one), "claim_of_another_topic"),
        (NAMED, coded(front=[C2]), "claim_of_another_topic"),
    ],
    ids=["P1", "P2", "P3", "P3b"],
)
def test_a_true_claim_that_would_be_read_as_another_statement_is_refused(
    cloned_database_url: str, tmp_path: Path, says: str, document: bytes, why: str
) -> None:
    """The reader judged each text, and each is true. Its place makes another statement of it."""
    stage = with_a_note(cloned_database_url, tmp_path, says)
    said = stage.serve(stage.first, two_claims(stage, says), document)
    assert said.outcome == "brief"
    assert any(one.startswith(why) for one in said.reasons), said.reasons
    nothing_done(stage)


def test_a_claim_under_a_heading_of_no_topic_is_refused(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = with_a_note(cloned_database_url, tmp_path, NAMED)
    said = stage.serve(stage.first, two_claims(stage, NAMED), changed(plain(), under_no_topic))
    assert said.outcome == "brief"
    nothing_done(stage)


def on_page_one(document: dict[str, Any]) -> None:
    document["key_topics"][2]["parts"].insert(0, C2)


def also_in_its_details(document: dict[str, Any]) -> None:
    on_page_one(document)
    document["sections"][2]["parts"].append(C2)


def test_p2b_page_one_names_the_source_and_the_details_cite_its_place(
    cloned_database_url: str, tmp_path: Path
) -> None:
    stage = with_a_note(cloned_database_url, tmp_path, NAMED)
    said = stage.serve(stage.first, two_claims(stage, NAMED), changed(coded(), also_in_its_details))
    assert said.outcome == "verified", said.reasons
    page, _, details = body_of(stage).split("\n## Key topics", 1)[-1].partition("\n## ")
    (short,) = [x for x in page.splitlines() if NAMED[:-1] in x]
    assert "[" not in short and "line" not in short and "sha" not in short
    (full,) = [x for x in details.splitlines() if NAMED[:-1] in x]
    assert "lift-note" in full or "Lift" in full
    assert full.startswith(f"- {NAMED[:-1]} (") and short.startswith(f"{NAMED[:-1]} (")


@pytest.mark.parametrize(
    ("title", "change", "why"),
    [
        (None, on_page_one, "claim_not_in_its_details"),
        ("doc_0123456789abcdef", also_in_its_details, "source_without_a_name"),
    ],
    ids=["not_in_the_details", "no_name"],
)
def test_p2c_a_claim_that_page_one_cannot_carry_is_held(
    cloned_database_url: str, tmp_path: Path, title: str | None,
    change: Callable[[dict[str, Any]], None], why: str,
) -> None:  # fmt: skip
    stage = with_a_note(cloned_database_url, tmp_path, NAMED, title)
    said = stage.serve(stage.first, two_claims(stage, NAMED), changed(coded(), change))
    assert any(one.startswith(why) for one in said.reasons), said
    nothing_done(stage)


# ------------------------------------------------------- the finished brief as a whole


def nobody(reader: Reader, of: Mapping[str, object] | None) -> None:
    assert of is not None


def of_another(**change: object) -> Whole:
    def judge(reader: Reader, of: Mapping[str, object] | None) -> None:
        assert of is not None and set(change) <= set(of)
        reader.judge_whole({**of, **change}, reader.kept[-1].written_at + 9 * MINUTE)

    return judge


def said_by(who: str) -> Whole:
    def judge(reader: Reader, of: Mapping[str, object] | None) -> None:
        assert of is not None
        reader.judge_whole(of, reader.kept[-1].written_at + 9 * MINUTE, by=who)

    return judge


def then(**change: Any) -> Whole:  # noqa: ANN401
    """It stands, and then something else is said."""

    def judge(reader: Reader, of: Mapping[str, object] | None) -> None:
        assert of is not None
        at = reader.kept[-1].written_at + 9 * MINUTE
        reader.judge_whole(of, at)
        reader.judge_whole(of, at, **change)

    return judge


def in_the_past(reader: Reader, of: Mapping[str, object] | None) -> None:
    assert of is not None
    reader.judge_whole(of, reader.plan.cutoff - timedelta(minutes=1))


ZERO = "0" * 64
WHOLE: dict[str, Whole] = {
    "V1": nobody,
    "V2-bytes": of_another(brief_sha256=ZERO),
    "V2-attempt": of_another(attempt=2),
    "V2-job": of_another(job_id="another"),
    "V2-cutoff": of_another(cutoff_at="2027-01-01T00:00:00+00:00"),
    "V2-items": of_another(items_sha256=ZERO),
    "V2-parts": of_another(parts_sha256=ZERO),
    "V2-layout": of_another(layout_sha256=ZERO),
    "V2-changes": of_another(changes_sha256=ZERO),
    "V2-register": of_another(register="open-items:x@1"),
    "V2-scope": of_another(scope_ids=["other"]),
    "V3-worker": said_by("cycles-1"),
    "V3-controller": said_by(CONTROLLER),
    "V4-refused": then(verdict="refused"),
    "V4-withdrawn": then(verdict="withdrawn"),
    "V4-malformed": then(why="a key too many"),
    "V4-too-early": in_the_past,
}


@pytest.mark.parametrize("name", sorted(WHOLE))
def test_a_brief_that_nobody_judged_as_a_whole_is_not_written(
    cloned_database_url: str, tmp_path: Path, name: str
) -> None:
    stage = service(cloned_database_url, tmp_path)
    said = stage.serve(
        stage.first, answer(stage.first, stage.request(stage.first)), plain(),
        judge_whole=WHOLE[name],
    )  # fmt: skip
    assert (said.outcome, said.reasons) == ("brief", ("brief_not_read",))
    assert len(stage.native.desk) == 0
    nothing_done(stage)


@pytest.mark.parametrize("kind", ["withdrawal", "later", "reader_revoked"])
def test_v5_a_reading_that_ends_after_the_last_look_is_seen_by_the_write(
    cloned_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """The product's own query, under the worker's own login."""
    from my_pa.application.prep_write import PrepWriter

    stage, real = native(cloned_database_url, tmp_path), PrepWriter.submit_job

    def change(self: Any, job: Any, head: int) -> None:  # noqa: ANN401
        with stage.comp.engine.connect() as link:
            name, sha = link.execute(
                text("SELECT request_id, sha256 FROM knowledge.research_records"
                     " WHERE kind = 'judgement' ORDER BY record_no DESC LIMIT 1")
            ).one()  # fmt: skip
        if kind == "withdrawal":
            stage.store(READER, "withdrawal", sha, b"{}", name)
        elif kind == "later":
            stage.store(READER, "judgement", "later", b"not even JSON", name)
        else:
            with stage.comp.engine.begin() as link:
                link.execute(
                    text("UPDATE knowledge.research_role_members SET revoked_at ="
                         " clock_timestamp() WHERE part = 'reader'")
                )  # fmt: skip
        real(self, job, head)

    monkeypatch.setattr(PrepWriter, "submit_job", change)
    run = stage.through(stage.first, lambda request: answer(stage.first, request), plain())
    assert run.outcome != "verified"
    with stage.comp.engine.connect() as link:
        body = link.scalar(text("SELECT body FROM knowledge.prep_dispatch_jobs WHERE body::text"
                                " LIKE '%brief_not_read%' LIMIT 1"))  # fmt: skip
    assert body is not None or run.reasons
    assert written(stage)[1] == 0


@pytest.mark.parametrize("change", ["no_reading", "another_brief", "no_basis"])
def test_v6_an_order_without_its_reading_or_basis_is_refused_by_the_write(
    cloned_database_url: str, tmp_path: Path, change: str
) -> None:
    stage = service(cloned_database_url, tmp_path)
    lay = stage.native.lay

    def laid(order: Any) -> None:  # noqa: ANN401
        what = {
            "no_reading": {"reading_sha256": ""},
            "another_brief": {"body": order.body + b"- One line more.\n"},
            "no_basis": {"basis": None},
        }[change]
        lay(replace(order, **what))

    stage.native.lay = laid  # type: ignore[method-assign]
    said = first(stage)
    assert said.outcome != "verified"
    nothing_done(stage)


# ----------------------------------------------------------- I5: the reader's last word

ASKS = "Is the gate shut on Friday?"


def record(reader: Reader, body: bytes, minutes: float, by: str = READER) -> None:
    reader.kept.append(Kept(body, by, reader.plan.cutoff + minutes * MINUTE))


def p5(reader: Reader) -> None:
    reader.judge("question", ASKS)
    reader.judge("question", ASKS, verdict="withdrawn", minutes=3, why="a mistake")


def no_json(reader: Reader) -> None:
    reader.judge("question", ASKS)
    record(reader, b"\xff{", 3)


def no_text(reader: Reader) -> None:
    reader.judge("question", ASKS)
    reader.judge("question", "x", verdict="withdrawn", minutes=3, text_sha256=None)


def another_request(reader: Reader) -> None:
    reader.judge("question", ASKS)
    reader.judge("question", ASKS, minutes=3, request_sha256=ZERO)


def another_kind(reader: Reader) -> None:
    reader.judge("question", ASKS)
    reader.judge("quest", ASKS, verdict="withdrawn", minutes=3)


def repaired(reader: Reader) -> None:
    p5(reader)
    reader.judge("question", ASKS, minutes=4)


def by_the_worker(reader: Reader) -> None:
    reader.judge("question", ASKS)
    record(reader, b"not JSON", 3, by=WORKER)
    record(
        reader, json.dumps({"text_sha256": text_sha256(ASKS), "verdict": "refused"}).encode(), 3,
        by=WORKER,
    )  # fmt: skip


@pytest.mark.parametrize(
    ("judge", "stands"),
    [(p5, False), (no_json, False), (no_text, False), (another_request, False),
     (another_kind, False), (repaired, True), (by_the_worker, True)],
    ids=["P5", "P5b-no-json", "P5b-no-text", "P5b-another-request", "P5b-another-kind",
         "P5c", "P5d"],
)  # fmt: skip
def test_the_last_word_of_the_reader_counts_also_when_it_cannot_be_read(
    cloned_database_url: str, tmp_path: Path, judge: Callable[[Reader], None], stands: bool
) -> None:
    stage = service(cloned_database_url, tmp_path)
    said = first(stage, plain(part("question", text=ASKS)), judge=judge)
    if stands:
        assert said.outcome == "verified", said.reasons
        return
    assert said.outcome != "verified"
    nothing_done(stage)
