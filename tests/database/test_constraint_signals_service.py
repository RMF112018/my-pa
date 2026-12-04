"""WP-CSIG through the one entry point, against a live PostgreSQL server.

`ApplicationService.invoke` is what every transport calls. This module drives
`constraint_signals.list` and `constraint_signals.review` through it on a
disposable head-migrated clone and measures what the repository tests cannot:
that the authenticated Principal (never a payload field) partitions both, that a
Project another Principal owns answers as an unavailable one, that the purpose
gate precedes any write, that a review made without a remote client is recorded
as the operator's, and that a confirmation's evidence link is visible in the
Constraint's own read.

Every identifier, subject and body here is synthetic.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any, Final

import pytest
from sqlalchemy import Engine, select

from my_pa.application.commands import (
    Command,
    ListConstraintSignals,
    ReadConstraint,
    ReviewConstraintSignals,
)
from my_pa.contracts.v1.envelope import ResponseEnvelope
from my_pa.contracts.v1.errors import ErrorCode
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.identity.principal import Principal, PrincipalKind
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.persistence.tables import (
    constraint_signals,
    project_constraint_evidence_links,
)
from tests.database.communications_search_world import World
from tests.database.test_constraint_authoring_transport import _invoke as _invoke_as
from tests.database.test_constraint_persistence_adapter import (
    PRINCIPAL_A,
    PRINCIPAL_B,
    PROJECT_A,
    PROJECT_B,
    _settings,
)
from tests.database.test_constraint_signals import NOW, TRAILER, _seed, _sweeper

pytestmark = [pytest.mark.database, pytest.mark.database_clone]

ACTING: Final = Principal(principal_id=PRINCIPAL_A, kind=PrincipalKind.GATEWAY, authenticated=True)
OTHER: Final = Principal(principal_id=PRINCIPAL_B, kind=PrincipalKind.GATEWAY, authenticated=True)


@pytest.fixture
def flagged(migrated_engine: Engine) -> Iterator[Engine]:
    """One undecided `match` for the trailer permit, written by the real sweep."""
    with migrated_engine.begin() as connection:
        # `constraints.read` resolves its calendar from the Project's settings.
        _seed(connection).insert_project_settings(PRINCIPAL_A, _settings())
    World(migrated_engine, principal_id=PRINCIPAL_A, tag="sv").message(
        1,
        subject="Construction Trailer Permit",
        text="BPC-2026-01107 was approved by the building department.",
        when=datetime(2026, 11, 20, 9, 0, tzinfo=UTC),
    )
    _sweeper(migrated_engine, clock=NOW).sweep(PRINCIPAL_A)
    yield migrated_engine


def _call(
    engine: Engine,
    command: Command,
    *,
    purpose: Purpose,
    principal: Principal = ACTING,
) -> ResponseEnvelope:
    return _invoke_as(engine, command, purpose=purpose, principal=principal)


def _list(engine: Engine, **kwargs: object) -> ResponseEnvelope:
    return _call(
        engine,
        ListConstraintSignals(project_id=PROJECT_A, **kwargs),  # type: ignore[arg-type]
        purpose=Purpose.CONSTRAINT_READ,
    )


def _review(engine: Engine, signal_id: str, decision: str, version: int = 1) -> ResponseEnvelope:
    return _call(
        engine,
        ReviewConstraintSignals(
            project_id=PROJECT_A,
            reviews=({"signal_id": signal_id, "decision": decision, "expected_version": version},),
        ),
        purpose=Purpose.CONSTRAINT_AUTHORING,
    )


def _evidence_links(result: object) -> list[dict[str, Any]]:
    """The `evidence_links` of a `constraints.read` answer, wherever the view nests them."""
    if isinstance(result, dict):
        if "evidence_links" in result:
            return list(result["evidence_links"])
        for value in result.values():
            found = _evidence_links(value)
            if found:
                return found
    return []


def _signal_id(engine: Engine) -> str:
    with engine.begin() as connection:
        return str(connection.execute(select(constraint_signals.c.signal_id)).scalar_one())


def test_list_returns_the_flagged_item_and_its_constraint(flagged: Engine) -> None:
    envelope = _list(flagged)
    assert envelope.error is None
    [signal] = envelope.result["signals"]
    assert signal["signal_kind"] == "match"
    assert signal["state"] == "new"
    assert signal["constraint"]["constraint_code"] == "PRMT.03"
    assert signal["item"]["title"] == "Construction Trailer Permit"
    assert signal["item"]["item_ref"].startswith("cmsg_")
    assert "reference" in signal["reasons"]
    assert envelope.result["next_cursor"] is None


def test_review_confirms_and_the_link_shows_in_the_constraints_own_read(flagged: Engine) -> None:
    signal_id = _signal_id(flagged)
    envelope = _review(flagged, signal_id, "confirm")
    assert envelope.error is None
    [answer] = envelope.result["reviews"]
    assert answer["outcome"] == "confirmed"
    link_id = answer["evidence_link_id"]
    assert str(link_id).startswith("cevd_")

    with flagged.begin() as connection:
        row = connection.execute(
            select(
                project_constraint_evidence_links.c.evidence_kind,
                project_constraint_evidence_links.c.constraint_id,
            )
        ).one()
    assert (row.evidence_kind, row.constraint_id) == ("communication_message", TRAILER)

    # The Constraint's own read now cites the item as evidence.
    read = _call(flagged, ReadConstraint(constraint_id=TRAILER), purpose=Purpose.CONSTRAINT_READ)
    assert read.error is None
    cited = [(link["evidence_kind"], link["role"]) for link in _evidence_links(read.result)]
    assert cited == [("communication_message", "reference")]

    # The undecided list is now empty; the confirmed one still lists.
    assert _list(flagged).result["signals"] == []
    [decided] = _list(flagged, state="confirmed").result["signals"]
    assert decided["evidence_link_id"] == link_id


def test_a_review_made_without_a_remote_client_is_recorded_as_the_operators(
    flagged: Engine,
) -> None:
    _review(flagged, _signal_id(flagged), "dismiss")
    with flagged.begin() as connection:
        origin = connection.execute(select(constraint_signals.c.reviewed_origin)).scalar_one()
    assert origin == "operator"


def test_a_dismissal_is_final_through_the_service(flagged: Engine) -> None:
    signal_id = _signal_id(flagged)
    assert _review(flagged, signal_id, "dismiss").result["reviews"][0]["outcome"] == "dismissed"
    assert _review(flagged, signal_id, "dismiss", 2).result["reviews"][0]["outcome"] == "unchanged"
    assert (
        _review(flagged, signal_id, "confirm", 2).result["reviews"][0]["outcome"]
        == "already_decided"
    )


def test_a_stale_version_and_an_absent_signal_are_per_review_outcomes(flagged: Engine) -> None:
    signal_id = _signal_id(flagged)
    assert _review(flagged, signal_id, "dismiss", 9).result["reviews"][0]["outcome"] == "stale"
    absent = issue_identifier(IdKind.CONSTRAINT_SIGNAL)
    assert _review(flagged, absent, "dismiss").result["reviews"][0]["outcome"] == "not_found"


def test_a_project_another_principal_owns_answers_as_an_unavailable_project(
    flagged: Engine,
) -> None:
    for command, purpose in (
        (ListConstraintSignals(project_id=PROJECT_B), Purpose.CONSTRAINT_READ),
        (
            ReviewConstraintSignals(
                project_id=PROJECT_B,
                reviews=(
                    {
                        "signal_id": issue_identifier(IdKind.CONSTRAINT_SIGNAL),
                        "decision": "dismiss",
                        "expected_version": 1,
                    },
                ),
            ),
            Purpose.CONSTRAINT_AUTHORING,
        ),
    ):
        envelope = _call(flagged, command, purpose=purpose)
        assert envelope.error is not None
        assert envelope.error.code is ErrorCode.UNAVAILABLE, command.capability
        assert envelope.error.safe_details == ("project_id",)


def test_another_principal_lists_and_decides_nothing(flagged: Engine) -> None:
    envelope = _call(
        flagged,
        ListConstraintSignals(project_id=PROJECT_A),
        purpose=Purpose.CONSTRAINT_READ,
        principal=OTHER,
    )
    assert envelope.error is not None  # PROJECT_A is not B's Project at all
    assert envelope.error.code is ErrorCode.UNAVAILABLE
    with flagged.begin() as connection:
        assert connection.execute(select(constraint_signals.c.state)).scalar_one() == "new"


def test_the_purpose_gate_precedes_every_write(flagged: Engine) -> None:
    denied = _call(
        flagged,
        ReviewConstraintSignals(
            project_id=PROJECT_A,
            reviews=(
                {"signal_id": _signal_id(flagged), "decision": "dismiss", "expected_version": 1},
            ),
        ),
        purpose=Purpose.CONSTRAINT_READ,
    )
    assert denied.error is not None
    assert denied.error.code is ErrorCode.DENIED
    with flagged.begin() as connection:
        assert connection.execute(select(constraint_signals.c.state)).scalar_one() == "new"

    refused = _call(
        flagged,
        ListConstraintSignals(project_id=PROJECT_A),
        purpose=Purpose.CONSTRAINT_AUTHORING,
    )
    assert refused.error is not None
    assert refused.error.code is ErrorCode.DENIED


def test_an_unknown_cursor_is_an_invalid_request(flagged: Engine) -> None:
    envelope = _list(flagged, cursor=issue_identifier(IdKind.CONSTRAINT_SIGNAL))
    assert envelope.error is not None
    assert envelope.error.code is ErrorCode.INVALID_REQUEST
