"""A limited day saved through My PA's own report service, on PostgreSQL; all of it fictional.

The producer has no sender: the scheduled task calls `reports.publish` and `reports.update`
itself. These tests make the same calls over MCP with what the producer wrote, and feed the
real answers to the producer's own checks. The `database` tier.
"""

from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from typing import Any

import pytest
from sqlalchemy import Engine

from my_pa.domain.identity.operation import Capability
from my_pa.domain.reports import daily_qualification
from my_pa.domain.reports.daily_accountability import read_register, register_document
from my_pa.domain.reports.daily_brief import (
    DailyBriefHold,
    canonical,
    client_intent_id,
    next_day,
    report_data,
    report_title,
)
from my_pa.domain.reports.daily_brief_markdown import compose
from my_pa.domain.reports.daily_notebook_check import STATUS, check_commits, check_notebook
from my_pa.domain.reports.daily_qualification import Decision, decide
from tests.conftest import operator
from tests.daily_accountability_fixtures import empty_register, full_day
from tests.daily_qualification_fixtures import AMENDMENT, DAY, OVERLAY, RUN, notebook_day, sha
from tests.database.test_reports_general_application import (
    INTELLIGENCE_TABLES,
    MUTATION_TABLES,
    _counts,
    _ok,
    _send,
    _service,
    _update,
)
from tests.meeting_notebook_fixtures import notebook_pdf
from tests.transports import McpTransport, mcp_transport

pytestmark = pytest.mark.database

OWNER = operator()


@pytest.fixture(autouse=True)
def _policy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(daily_qualification, "OVERLAY_SHA256", sha(OVERLAY))
    monkeypatch.setattr(daily_qualification, "AMENDMENT_SHA256", sha(AMENDMENT))


def _publish(mcp: McpTransport, title: str, content: dict[str, Any], **more: Any) -> dict[str, Any]:  # noqa: ANN401
    payload = {"title": title, "content": content, "idempotency_key": f"pub-{title}"} | more
    return _ok(_send(mcp, OWNER, Capability.REPORTS_PUBLISH, payload))


def _read(mcp: McpTransport, report_id: str) -> dict[str, Any]:
    return _ok(_send(mcp, OWNER, Capability.REPORTS_READ, {"report_id": report_id}))


def _save(
    mcp: McpTransport, report_id: str, key: str, data: object, version: int
) -> dict[str, Any]:
    patch = {"content": {"format": "json", "data": data}}
    return _send(mcp, OWNER, Capability.REPORTS_UPDATE, _update(report_id, key, patch, version))


def _limited_day() -> tuple[Decision, dict[str, Any], dict[str, Any], dict[str, Any]]:
    found = full_day()
    day = notebook_day(found, limited=True)
    case, files = day.build()
    made = decide(case, files)
    register, planned = next_day(
        DAY,
        found,
        prior=day.register(),
        feedback=[],
        measure=notebook_pdf().measure,
        limitations=list(made.limitations),
        absent=["DOCUMENTS"],
    )
    return made, case, dict(planned.projection), register_document(register)


def test_a_limited_day_is_saved_and_read_back_as_the_native_report(migrated_engine: Engine) -> None:
    made, case, projection, _ = _limited_day()
    composed = compose(projection, day=DAY)
    check_notebook(made, case, projection, composed.texts)
    digest = hashlib.sha256(canonical(projection)).hexdigest()
    data = report_data(DAY, run_id=RUN, projection_sha256=digest, composed=composed)
    assert made.record is not None
    said = {
        "status": STATUS[made.disposition],
        "consumer_eligible": False,
        "result_kind": "none",
        "limitations": list(made.limitations),
        "qualification_sha256": hashlib.sha256(made.record).hexdigest(),
    }
    content = {"format": "mixed", "body": composed.body, "data": data}
    asked = {"metadata": said, "client_intent_id": client_intent_id(DAY)}
    with mcp_transport(_service(migrated_engine), OWNER) as mcp:
        first = _publish(mcp, report_title(DAY), content, **asked)
        read = _read(mcp, first["report_id"])
        assert read["content"]["body"] == composed.body
        assert read["content"]["data"] == json.loads(canonical(data))
        assert read["metadata"] == said
        assert made.limitations[0] in read["content"]["body"]
        # The same request once more, as after a broken connection, is the same report.
        again = _publish(mcp, report_title(DAY), content, **asked)
        assert (again["report_id"], again["replayed"]) == (first["report_id"], True)
        assert _counts(migrated_engine, ("report_versions",)) == {"report_versions": 1}
    # No ordinary intelligence artifact, which other consumers read, came of it.
    assert set(_counts(migrated_engine, INTELLIGENCE_TABLES).values()) == {0}


def test_a_register_is_saved_only_from_the_version_the_day_was_made_on(
    migrated_engine: Engine,
) -> None:
    _, _, _, register = _limited_day()
    with mcp_transport(_service(migrated_engine), OWNER) as mcp:
        old = _publish(mcp, "Actions", {"format": "json", "data": empty_register()})
        report, before = old["report_id"], {k: old[k] for k in ("version_id", "version_number")}
        heads = {"action_register": before["version_id"]}

        def named(answer: dict[str, Any]) -> dict[str, Any]:
            return {k: answer[k] for k in ("report_id", "version_id", "version_number")}

        answer = _ok(_save(mcp, report, "day-1", register, 1))
        said = {"action_register": {"before": before, "answer": answer}}
        check_commits(heads, {"action_register": named(answer)}, said)
        stored = _read(mcp, report)["content"]["data"]
        assert register_document(read_register(stored)) == register  # no item lost or renamed

        counts = _counts(migrated_engine, MUTATION_TABLES)
        # The lost answer is asked for again: the same version, and nothing new is written.
        replay = _ok(_save(mcp, report, "day-1", register, 1))
        assert (replay["version_id"], replay["replayed"]) == (answer["version_id"], True)
        check_commits(
            heads,
            {"action_register": named(replay)},
            {"action_register": {"before": before, "answer": replay}},
        )
        # Another content under the same key, and a register made on the old version.
        for key, code in (("day-1", "conflict"), ("late", "conflict")):
            refused = _save(mcp, report, key, empty_register(), 1)
            assert refused["error"]["code"] == code
        assert _counts(migrated_engine, MUTATION_TABLES) == counts

        # Somebody saved in between: a producer that then takes the new head is still refused,
        # because its day was made on the older one.
        between = _ok(_save(mcp, report, "other", empty_register(), 2))
        after = _ok(_save(mcp, report, "blind", register, 3))
        moved = {"before": named(between), "answer": after}
        with pytest.raises(DailyBriefHold, match="register_moved:action_register"):
            check_commits(heads, {"action_register": named(after)}, {"action_register": moved})


def test_saving_the_same_register_again_is_no_new_version(migrated_engine: Engine) -> None:
    _, _, _, register = _limited_day()
    with mcp_transport(_service(migrated_engine), OWNER) as mcp:
        old = _publish(mcp, "Actions", {"format": "json", "data": register})
        answer = _ok(_save(mcp, old["report_id"], "same", register, 1))
        before = {k: old[k] for k in ("version_id", "version_number")}
        ref = before | {"report_id": old["report_id"]}
        assert answer["outcome"] == "no_op"
        check_commits(
            {"action_register": old["version_id"]},
            {"action_register": ref},
            {"action_register": {"before": before, "answer": answer}},
        )


def test_two_producers_at_once_save_one_register(migrated_engine: Engine) -> None:
    _, _, _, register = _limited_day()
    with mcp_transport(_service(migrated_engine), OWNER) as mcp:
        old = _publish(mcp, "Actions", {"format": "json", "data": empty_register()})
    report, start = old["report_id"], Barrier(2)

    def save(key: str) -> dict[str, Any]:
        with mcp_transport(_service(migrated_engine), OWNER) as own:
            start.wait(timeout=20)
            return _save(own, report, key, register, 1)

    with ThreadPoolExecutor(2) as pool:
        answers = list(pool.map(save, ("one", "two")))
    saved = [a for a in answers if a.get("error") is None]
    refused = [a for a in answers if a.get("error") is not None]
    assert (len(saved), len(refused)) == (1, 1), [a.get("error") for a in answers]
    assert refused[0]["error"]["code"] == "conflict"
    assert refused[0]["error"]["safe_details"] == ["stale_version"]
    with mcp_transport(_service(migrated_engine), OWNER) as mcp:
        head = _read(mcp, report)
    assert head["version_number"] == 2
    assert head["version_id"] == saved[0]["result"]["version_id"]
