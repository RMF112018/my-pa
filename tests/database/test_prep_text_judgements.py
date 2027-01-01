"""MPI-DDEP 07 joined round 2, R1 and R2: a true text and a real name are not held back, and a
text whose judgement was taken back is not written. The outcomes were written down before the
code, in `fixtures/joined_r02_outcomes.json`.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import make_url, text

from my_pa.application.brief_document import text_sha256
from my_pa.application.prep_write import PrepWriter
from my_pa.domain.meeting.prep_write import PrepWriteOrder
from my_pa.infrastructure.persistence.prep_service import store_record
from my_pa.infrastructure.persistence.prep_writes import _order, _plain
from tests.database.test_prep_brief_and_write import body_of
from tests.database.test_prep_notebook_service import first, service
from tests.database.test_prep_service import native, written
from tests.database.test_prep_whole_brief import (
    ACTION,
    C2,
    NAMED,
    also_in_its_details,
    changed,
    nothing_done,
    two_claims,
    with_a_note,
)
from tests.db.fictional_clock import fictional_engine
from tests.ddep_integration.composition import PRINCIPAL
from tests.ddep_joint.authority import READER
from tests.ddep_joint.documents import Reader, coded, part, plain
from tests.ddep_joint.invented import answer
from tests.ddep_joint.native import NativeService

pytestmark = pytest.mark.database

NOT_NAMED, NO_NAME = "subject_not_named", "source_without_a_name"
SECOND = "simulated-second-reader"


@pytest.mark.parametrize(
    ("says", "why"),
    [
        ("The contractor finished its inspection on Monday.", None),
        ("On Monday, the subcontractors moved their crane.", None),
        ("Evan Bode has it.", NOT_NAMED),
        ("Evan Bode has its key.", NOT_NAMED),
        ("The key to its gate is lost.", NOT_NAMED),
        ("The contractor left. Its key is lost.", NOT_NAMED),
        ("The contractor finished its inspection and has it.", NOT_NAMED),
    ],
    ids=["own_subject", "own_subject_after_a_lead", "pronoun", "its_of_something_else",
         "key_to_its_gate", "next_sentence", "its_and_it"],
)  # fmt: skip
def test_whose_it_is_may_be_said_where_the_sentence_names_it(
    cloned_database_url: str, tmp_path: Path, says: str, why: str | None
) -> None:
    stage = with_a_note(cloned_database_url, tmp_path, says)
    said = stage.serve(stage.first, two_claims(stage, says), plain(ACTION, C2))
    if why is None:
        assert said.outcome == "verified", said.reasons
        assert says[:-1] in body_of(stage)
        return
    assert said.outcome == "brief"
    assert any(one.startswith(why) for one in said.reasons), said.reasons
    nothing_done(stage)


@pytest.mark.parametrize(
    ("title", "why"),
    [
        ("Lift key note (revised)", None),
        ("gate_schedule", None),
        ("minutes_20261204", None),
        ("doc_0123456789abcdef", NO_NAME),
        ("doc_7fQ2kLm9Xa", NO_NAME),
        ("Note doc_0123456789abcdef", NO_NAME),
        ("Lift key note [2]", NO_NAME),
        # Two more that only one half of the rule for ids sees; not in the fixture.
        ("0123456789abcdef", NO_NAME),
        ("doc_abcdefab01234567", NO_NAME),
    ],
    ids=["name_with_brackets", "name_with_underscore", "name_with_a_date", "id",
         "id_of_mixed_letters", "id_after_a_word", "square_brackets",
         "bare_digest", "id_that_ends_with_digits"],
)  # fmt: skip
def test_the_details_have_the_name_that_people_gave_the_source(
    cloned_database_url: str, tmp_path: Path, title: str, why: str | None
) -> None:
    stage = with_a_note(cloned_database_url, tmp_path, NAMED, title)
    said = stage.serve(stage.first, two_claims(stage, NAMED), changed(coded(), also_in_its_details))
    if why is None:
        assert said.outcome == "verified", said.reasons
        page, _, details = body_of(stage).partition("## Key topics")[2].partition("\n## ")
        assert NAMED in page.splitlines() and title not in page
        assert f"- {NAMED[:-1]} ({title})." in details.splitlines()
        return
    assert any(one.startswith(why) for one in said.reasons), said
    nothing_done(stage)


def test_another_record_with_brackets_in_its_name_can_be_cited(
    cloned_database_url: str, tmp_path: Path
) -> None:
    says, title = "The hinge arrives on January 20.", "Lift key note (revised)"
    stage = with_a_note(cloned_database_url, tmp_path, says, title)
    note = next(x for x in stage.first.document["sources"] if x["source_id"] == "lift-note")
    other = part("conflict", item_id="ACC-001", field="due", source_id="lift-note", version="1",
                 locator=note["locators"][0], text=says)  # fmt: skip
    said = first(stage, plain(other))
    assert said.outcome == "verified", said.reasons
    assert f'Other record: "{says}" ({title}).' in body_of(stage)


# --------------------------------------------------- a judgement that ends before the write


def before_the_write(monkeypatch: pytest.MonkeyPatch, change: Callable[[], object]) -> None:
    real = PrepWriter.submit_job

    def submit(self: Any, job: Any, head: int) -> None:  # noqa: ANN401
        change()
        real(self, job, head)

    monkeypatch.setattr(PrepWriter, "submit_job", submit)


def taken_back(stage: NativeService, wanted: Callable[[dict[str, Any]], bool]) -> None:
    with stage.comp.engine.connect() as link:
        rows = link.execute(
            text("SELECT request_id, sha256, convert_from(body, 'UTF8') AS body"
                 " FROM knowledge.research_records WHERE kind = 'judgement' ORDER BY record_no")
        ).all()  # fmt: skip
    one = next(row for row in rows if wanted(json.loads(row.body)))
    stage.store(READER, "withdrawal", one.sha256, b"{}", one.request_id)


def held_back(stage: NativeService) -> bool:
    """By the write itself, and for this reason."""
    with stage.comp.engine.connect() as link:
        return bool(
            link.scalar(text("SELECT count(*) FROM knowledge.prep_dispatch_jobs"
                             " WHERE body::text LIKE '%text_no_longer_judged%'"))
        )  # fmt: skip


@pytest.mark.parametrize(
    ("kind", "words"),
    [
        ("claim", None),
        ("question", "Which points of the last Meeting are still open?"),
        ("title", None),
        ("proposal", "Settle the gate date first."),
    ],
    ids=["claim", "question", "title", "proposal"],
)
def test_a_text_that_the_reader_takes_back_after_the_last_look_is_not_written(
    cloned_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
    words: str | None,
) -> None:  # fmt: skip
    stage = native(cloned_database_url, tmp_path)

    def this(of: dict[str, Any]) -> bool:
        same = words is None or of["text_sha256"] == text_sha256(words)
        return of.get("kind") == kind and same

    before_the_write(monkeypatch, lambda: taken_back(stage, this))
    run = stage.through(stage.first, lambda request: answer(stage.first, request), plain())
    assert run.outcome != "verified" and written(stage)[1] == 0
    assert held_back(stage)


def test_a_text_that_the_brief_does_not_have_may_be_taken_back(
    cloned_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage = native(cloned_database_url, tmp_path)
    marked: list[str] = []

    def one_more(reader: Reader) -> None:
        reader.judge("unknown", "Who paints the gate.")
        marked.append(json.loads(reader.kept[-1].body)["text_sha256"])

    before_the_write(
        monkeypatch, lambda: taken_back(stage, lambda of: of.get("text_sha256") in marked)
    )
    run = stage.through(
        stage.first, lambda request: answer(stage.first, request), plain(), judge=one_more
    )
    assert run.outcome == "verified", run.reasons
    assert marked and written(stage)[1] == 1


@pytest.mark.parametrize("gone", [True, False], ids=["gone", "there"])
def test_the_reader_of_one_text_has_to_be_a_reader_still(
    cloned_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gone: bool
) -> None:
    """Two readers: one judged the claim, the other all else and the whole brief."""
    stage = native(cloned_database_url, tmp_path)
    password = "synthetic-role-fixture-0000000000000000"  # noqa: S105
    with stage.comp.engine.begin() as link:
        link.execute(text("SELECT pg_advisory_xact_lock(7070707)"))
        if not link.scalar(text("SELECT 1 FROM pg_roles WHERE rolname = :n"), {"n": SECOND}):
            link.exec_driver_sql(
                f"CREATE ROLE \"{SECOND}\" LOGIN NOSUPERUSER PASSWORD '{password}'"
            )
        link.exec_driver_sql(f'GRANT USAGE ON SCHEMA knowledge, fictional TO "{SECOND}"')
        link.exec_driver_sql(f'GRANT SELECT, INSERT ON knowledge.research_records TO "{SECOND}"')
        link.exec_driver_sql(f'GRANT SELECT ON knowledge.research_role_members TO "{SECOND}"')
        link.execute(
            text("INSERT INTO knowledge.research_role_members (principal_id, member, part)"
                 " VALUES (:me, :n, 'reader')"), {"me": PRINCIPAL, "n": SECOND},
        )  # fmt: skip
    url = make_url(cloned_database_url).set(username=SECOND, password=password)
    other = fictional_engine(url.render_as_string(hide_password=False))
    real, by_the_other = stage.store, []

    def store(login: str, kind: str, name: str, body: bytes, *more: Any) -> None:  # noqa: ANN401
        said = json.loads(body) if kind == "judgement" else {}
        if said.get("kind") != "claim":
            return real(login, kind, name, body, *more)
        by_the_other.append(name)
        with other.begin() as link:
            store_record(
                link, PRINCIPAL, kind, name, json.dumps({**said, "reader": SECOND}).encode(),
                more[0],
            )  # fmt: skip
        return None

    def end() -> None:
        with stage.comp.engine.begin() as link:
            link.execute(
                text("UPDATE knowledge.research_role_members SET revoked_at = clock_timestamp()"
                     " WHERE member = :n"), {"n": SECOND},
            )  # fmt: skip

    monkeypatch.setattr(stage, "store", store)
    before_the_write(monkeypatch, end if gone else lambda: None)
    run = stage.through(stage.first, lambda request: answer(stage.first, request), plain())
    other.dispose()
    assert by_the_other
    assert (run.outcome == "verified") is not gone, run.reasons
    assert written(stage)[1] == (0 if gone else 1)


@pytest.mark.parametrize("left", [0, -1], ids=["nothing_named", "fewer_named"])
def test_an_order_that_does_not_name_every_judgement_is_refused_by_the_write(
    cloned_database_url: str, tmp_path: Path, left: int
) -> None:
    stage = service(cloned_database_url, tmp_path)
    lay = stage.native.lay

    def laid(order: Any) -> None:  # noqa: ANN401
        assert order.judgements == tuple(sorted(set(order.judgements)))
        lay(replace(order, judgements=order.judgements[:left]))

    stage.native.lay = laid  # type: ignore[method-assign]
    assert first(stage).outcome != "verified"
    nothing_done(stage)


def test_an_order_is_read_as_it_was_laid_also_one_of_before() -> None:
    """One that names no judgements at all, as an older process laid it, has none."""
    order = PrepWriteOrder(
        job_id="job", attempt=1, meeting_id="mtg", project_id=None, meeting_version=1,
        register_id="register", register_version="1", body=b"# A brief\n", items=(),
        judgements=("a" * 64, "b" * 64),
    )  # fmt: skip
    stored = json.loads(json.dumps(_plain(order)))
    assert _order(stored) == order
    del stored["judgements"]
    assert _order(stored) == replace(order, judgements=())
