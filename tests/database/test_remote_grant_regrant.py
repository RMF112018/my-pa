"""WP-GRANTFIX on the real remote-identity store: a revoked grant is granted again.

Marked `database` (auto `database_clone`). With `23f8c68fb349` the grant table
holds at most one *unrevoked* row per tuple; revoked rows are history. This
module proves, on PostgreSQL:

* raw `grant` re-grants a revoked tuple beside its history (the revoked row
  keeps its `revoked_at`), and refuses a second unrevoked row with a clean
  parser error and no row;
* `revoke-grant` never overwrites a revoked row's `revoked_at`;
* `profile-apply` re-grants revoked tuples and adds never-granted names in one
  plan, and `profile-diff` then reports them `IMPLEMENTED_COMPOSED_GRANTED`
  and `healthy`;
* grant resolution (`authenticate`, `has_active_capability_grant`) honours the
  active row only, never a revoked one;
* a concurrent double grant leaves exactly one active row: the partial UNIQUE
  makes the loser wait and then fail cleanly -- at the repository, through raw
  `grant`, and through `profile-apply` (whose whole plan then rolls back).

Every value is synthetic.
"""

from __future__ import annotations

import argparse
import json
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, Final
from uuid import UUID

import pytest
from apps.cli import remote_mcp
from apps.cli.remote_mcp import _run_profile_command, main
from sqlalchemy import Engine, select, text, update

from my_pa.application.chatllm_data_profile import (
    ChatLLMCompositionPlanes,
    chatllm_grant_purpose,
    composed_capabilities,
    desired_effective_capabilities,
)
from my_pa.application.service import _HANDLERS
from my_pa.domain.identity.operation import Capability, is_write_capability
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.remote_identity import (
    RemoteGrantConflictError,
    RemoteGrantResolution,
    RemoteIdentityRepository,
    remote_capability_grants,
    remote_security_controls,
)

pytestmark = pytest.mark.database

WHEN: Final = datetime(2026, 11, 30, 12, tzinfo=UTC)
REVOKED_AT: Final = datetime(2026, 11, 30, 11, tzinfo=UTC)
SCOPE: Final = "my-pa.read"
RESOURCE: Final = "https://mcp.example.invalid/mcp"
REGRANT: Final = Capability.TASKS_LIST
OTHER: Final = Capability.TASKS_READ

#: Every plane the profile tooling reads, off except the base ones; no client is
#: Knowledge-bound. Mirrors `tests/database/test_knowledge_remote_grants.py`.
_SETTINGS: Final = SimpleNamespace(
    managed_documents_are_composed=lambda: True,
    relationship_intelligence_enabled=True,
    relationship_intelligence_writes_enabled=True,
    relationship_memory_enabled=True,
    knowledge_assertions_enabled=False,
    lineage_enabled=False,
    program_reporting_enabled=False,
    schedule_enabled=False,
    schedule_scenarios_enabled=False,
    files_workspace_is_composed=lambda: False,
    files_publication_enabled=False,
    communications_enabled=False,
    schedule_p6_enabled=False,
    project_reports_enabled=False,
    knowledge_discovery_oauth_client_id_set=frozenset,
    knowledge_operator_review_oauth_client_id_set=frozenset,
    chatllm_gateway_oauth_client_id_set=frozenset,
    knowledge_manager_oauth_client_id_set=frozenset,
)
_BASE_PLANES: Final = ChatLLMCompositionPlanes(
    managed_documents=True,
    relationship_intelligence=True,
    relationship_intelligence_writes=True,
    relationship_memory=True,
    constraints=True,
)


@pytest.fixture
def engine(disposable_database: str) -> Iterator[Engine]:
    composed = create_database_engine(disposable_database)
    try:
        yield composed
    finally:
        composed.dispose()


def _client(engine: Engine, oauth_client_id: str) -> UUID:
    with engine.begin() as connection:
        connection.execute(
            update(remote_security_controls).values(
                remote_enabled=True, writes_enabled=False, updated_at=WHEN
            )
        )
        return RemoteIdentityRepository(connection).register_client(
            oauth_client_id=oauth_client_id,
            client_name="synthetic grantfix client",
            redirect_uris='["https://client.example/callback"]',
            registered_scopes=SCOPE,
            now=WHEN,
        )


def _grant(engine: Engine, client: UUID, capability: Capability = REGRANT) -> UUID:
    with engine.begin() as connection:
        return RemoteIdentityRepository(connection).grant(
            remote_client_id=client,
            external_scope=SCOPE,
            capability=capability,
            now=WHEN,
            is_write=is_write_capability(capability),
            resource=RESOURCE,
            purpose=chatllm_grant_purpose(capability),
        )


def _revoke(engine: Engine, *grant_ids: UUID) -> None:
    with engine.begin() as connection:
        connection.execute(
            update(remote_capability_grants)
            .where(remote_capability_grants.c.id.in_(grant_ids))
            .values(revoked_at=REVOKED_AT)
        )


def _rows(engine: Engine, client: UUID) -> list[Any]:
    with engine.connect() as connection:
        return list(
            connection.execute(
                select(remote_capability_grants)
                .where(remote_capability_grants.c.remote_client_id == client)
                .order_by(remote_capability_grants.c.created_at, remote_capability_grants.c.id)
            ).all()
        )


def _raw_grant_argv(oauth: str, capability: Capability = REGRANT) -> list[str]:
    purpose = chatllm_grant_purpose(capability)
    return [
        "grant",
        "--oauth-client-id",
        oauth,
        "--scope",
        SCOPE,
        "--capability",
        capability.value,
        "--purpose",
        purpose.value,
        "--resource",
        RESOURCE,
    ]


def _profile(engine: Engine, oauth: str, command: str) -> tuple[int, dict[str, Any]]:
    args = argparse.Namespace(
        command=command,
        oauth_client_id=oauth,
        scope=SCOPE,
        resource=RESOURCE,
        profile_version=remote_mcp.CHATLLM_DATA_PROFILE_VERSION,
        apply=command == "profile-apply",
    )
    with engine.begin() as connection:
        code = _run_profile_command(
            argparse.ArgumentParser(prog="remote_mcp"),
            args,
            RemoteIdentityRepository(connection),
            _SETTINGS,  # type: ignore[arg-type]
            WHEN,
        )
    return code, {}


def _profile_json(
    engine: Engine, oauth: str, command: str, capsys: pytest.CaptureFixture[str]
) -> tuple[int, dict[str, Any]]:
    capsys.readouterr()
    code, _ = _profile(engine, oauth, command)
    return code, json.loads(capsys.readouterr().out)


# ---- raw grant and revoke-grant ------------------------------------------------------


def test_raw_grant_regrants_a_revoked_tuple_beside_its_history(
    engine: Engine, disposable_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    oauth = "grantfix-raw"
    client = _client(engine, oauth)
    first = _grant(engine, client)
    _revoke(engine, first)
    monkeypatch.setenv("MY_PA_DATABASE_URL", disposable_database)
    assert main(_raw_grant_argv(oauth)) == 0
    rows = _rows(engine, client)
    assert len(rows) == 2
    history = next(row for row in rows if row.id == first)
    fresh = next(row for row in rows if row.id != first)
    assert history.revoked_at == REVOKED_AT
    assert fresh.revoked_at is None
    assert (fresh.capability, fresh.purpose) == (history.capability, history.purpose)


def test_raw_grant_refuses_a_second_unrevoked_row_cleanly(
    engine: Engine,
    disposable_database: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    oauth = "grantfix-raw-dup"
    client = _client(engine, oauth)
    _grant(engine, client)
    monkeypatch.setenv("MY_PA_DATABASE_URL", disposable_database)
    capsys.readouterr()
    with pytest.raises(SystemExit) as raised:
        main(_raw_grant_argv(oauth))
    assert raised.value.code == 2
    error = capsys.readouterr().err
    assert "an unrevoked grant already exists for tasks.list" in error
    assert "Traceback" not in error
    assert len(_rows(engine, client)) == 1


def test_a_refused_grant_leaves_the_callers_transaction_usable(engine: Engine) -> None:
    """The conflict is raised from a savepoint: PostgreSQL does not abort the transaction."""
    client = _client(engine, "grantfix-savepoint")
    _grant(engine, client)
    with engine.begin() as connection:
        repository = RemoteIdentityRepository(connection)
        with pytest.raises(RemoteGrantConflictError):
            repository.grant(
                remote_client_id=client,
                external_scope=SCOPE,
                capability=REGRANT,
                now=WHEN,
                is_write=False,
                resource=RESOURCE,
                purpose=chatllm_grant_purpose(REGRANT),
            )
        repository.grant(
            remote_client_id=client,
            external_scope=SCOPE,
            capability=OTHER,
            now=WHEN,
            is_write=False,
            resource=RESOURCE,
            purpose=chatllm_grant_purpose(OTHER),
        )
    assert sorted(row.capability for row in _rows(engine, client)) == [
        REGRANT.value,
        OTHER.value,
    ]


def test_revoke_grant_never_overwrites_a_revoked_rows_history(
    engine: Engine, disposable_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(engine, "grantfix-revoke")
    first = _grant(engine, client)
    _revoke(engine, first)
    monkeypatch.setenv("MY_PA_DATABASE_URL", disposable_database)
    with pytest.raises(SystemExit) as raised:
        main(["revoke-grant", "--grant-uuid", str(first)])
    assert raised.value.code == 2
    (row,) = _rows(engine, client)
    assert row.revoked_at == REVOKED_AT
    second = _grant(engine, client)
    assert main(["revoke-grant", "--grant-uuid", str(second)]) == 0
    assert all(row.revoked_at is not None for row in _rows(engine, client))


# ---- profile-apply and profile-diff ---------------------------------------------------


def _desired() -> frozenset[Capability]:
    return desired_effective_capabilities(composed_capabilities(frozenset(_HANDLERS), _BASE_PLANES))


def test_profile_apply_mixes_regrants_and_new_grants_then_diff_is_healthy(
    engine: Engine, capsys: pytest.CaptureFixture[str]
) -> None:
    oauth = "grantfix-profile"
    client = _client(engine, oauth)
    desired = sorted(_desired(), key=lambda capability: capability.value)
    # Converge, then withhold 3 never-granted names and revoke 5 granted ones:
    # the plane-off shape the defect was found in.
    missing = desired[:3]
    granted = desired[3:]
    ids = {capability: _grant(engine, client, capability) for capability in granted}
    revoked = granted[:5]
    _revoke(engine, *(ids[capability] for capability in revoked))

    code, diff = _profile_json(engine, oauth, "profile-diff", capsys)
    assert code == 1
    for capability in revoked:
        assert diff["outcomes"][capability.value] == "IMPLEMENTED_COMPOSED_GRANT_REVOKED"
    for capability in missing:
        assert diff["outcomes"][capability.value] == "IMPLEMENTED_COMPOSED_GRANT_MISSING"

    code, applied = _profile_json(engine, oauth, "profile-apply", capsys)
    assert code == 0, applied
    assert {action["capability"] for action in applied["actions"]} == {
        capability.value for capability in (*revoked, *missing)
    }

    rows = _rows(engine, client)
    assert len(rows) == len(desired) + len(revoked)
    history = [row for row in rows if row.revoked_at is not None]
    assert {row.id for row in history} == {ids[capability] for capability in revoked}
    assert all(row.revoked_at == REVOKED_AT for row in history)
    active = [row for row in rows if row.revoked_at is None]
    assert sorted(row.capability for row in active) == [c.value for c in desired]

    code, diff = _profile_json(engine, oauth, "profile-diff", capsys)
    assert code == 0
    assert diff["healthy"] is True
    assert diff["failing"] == []
    for capability in (*revoked, *missing):
        assert diff["outcomes"][capability.value] == "IMPLEMENTED_COMPOSED_GRANTED"
    code, again = _profile_json(engine, oauth, "profile-plan", capsys)
    assert code == 0
    assert again["actions"] == []


# ---- authorization at request time ------------------------------------------------


def test_resolution_honours_only_the_active_row(engine: Engine) -> None:
    oauth = "grantfix-auth"
    client = _client(engine, oauth)
    first = _grant(engine, client)
    revoked_only = _grant(engine, client, OTHER)
    _revoke(engine, first, revoked_only)

    def resolve() -> tuple[RemoteGrantResolution | None, bool]:
        with engine.begin() as connection:
            repository = RemoteIdentityRepository(connection)
            return (
                repository.authenticate(
                    oauth_client_id=oauth,
                    token_scopes=frozenset({SCOPE}),
                    resource=RESOURCE,
                    now=WHEN,
                ),
                repository.has_active_capability_grant(
                    remote_client_id=client,
                    token_scopes=frozenset({SCOPE}),
                    resource=RESOURCE,
                    now=WHEN,
                ),
            )

    resolution, active = resolve()
    assert resolution is not None
    assert resolution.capabilities == frozenset()
    assert active is False
    _grant(engine, client)
    resolution, active = resolve()
    assert resolution is not None
    assert resolution.capabilities == frozenset({REGRANT})
    assert resolution.capability_purposes == frozenset({(REGRANT, chatllm_grant_purpose(REGRANT))})
    assert active is True


# ---- the concurrent double grant ----------------------------------------------------


def _wait_for_lock_waiter(engine: Engine, application: str) -> None:
    """Block until a session tagged `application` is waiting on a lock."""
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        with engine.connect() as connection:
            waiting = connection.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE application_name = :name "
                    "AND wait_event_type = 'Lock'"
                ),
                {"name": application},
            ).scalar_one()
        if waiting:
            return
        time.sleep(0.05)
    raise AssertionError("the second grant never waited on the first")


def _race(engine: Engine, client: UUID, loser: Callable[[], object], application: str) -> object:
    """Hold an uncommitted grant, let `loser` queue behind it, then commit."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        with engine.begin() as connection:
            RemoteIdentityRepository(connection).grant(
                remote_client_id=client,
                external_scope=SCOPE,
                capability=REGRANT,
                now=WHEN,
                is_write=False,
                resource=RESOURCE,
                purpose=chatllm_grant_purpose(REGRANT),
            )
            future = pool.submit(loser)
            _wait_for_lock_waiter(engine, application)
        try:
            return future.result(timeout=60)
        except BaseException as error:  # the loser's outcome is the result
            return error


def _active(engine: Engine, client: UUID) -> list[Any]:
    return [
        row
        for row in _rows(engine, client)
        if row.revoked_at is None and row.capability == REGRANT.value
    ]


def test_a_concurrent_double_grant_leaves_one_active_row(
    engine: Engine, disposable_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(engine, "grantfix-race")
    _revoke(engine, _grant(engine, client))
    application = "grantfix-race-loser"
    # libpq tags every new session; only the loser ever waits on a lock.
    monkeypatch.setenv("PGAPPNAME", application)
    loser_engine = create_database_engine(disposable_database)

    def loser() -> object:
        with loser_engine.begin() as connection:
            return RemoteIdentityRepository(connection).grant(
                remote_client_id=client,
                external_scope=SCOPE,
                capability=REGRANT,
                now=WHEN,
                is_write=False,
                resource=RESOURCE,
                purpose=chatllm_grant_purpose(REGRANT),
            )

    try:
        outcome = _race(engine, client, loser, application)
    finally:
        loser_engine.dispose()
    assert isinstance(outcome, RemoteGrantConflictError), outcome
    assert len(_active(engine, client)) == 1
    assert len(_rows(engine, client)) == 2


def test_a_concurrent_raw_grant_loses_with_a_clean_error(
    engine: Engine, disposable_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    oauth = "grantfix-race-raw"
    client = _client(engine, oauth)
    application = "grantfix-race-raw-loser"
    monkeypatch.setenv("MY_PA_DATABASE_URL", disposable_database)
    monkeypatch.setenv("PGAPPNAME", application)
    outcome = _race(engine, client, lambda: main(_raw_grant_argv(oauth)), application)
    assert isinstance(outcome, SystemExit), outcome
    assert outcome.code == 2
    assert len(_active(engine, client)) == 1


def test_a_concurrent_profile_apply_loses_and_rolls_back_its_whole_plan(
    engine: Engine, disposable_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    oauth = "grantfix-race-profile"
    client = _client(engine, oauth)
    desired = _desired()
    others = sorted(desired - {REGRANT}, key=lambda capability: capability.value)
    for capability in others[1:]:
        _grant(engine, client, capability)
    application = "grantfix-race-profile-loser"
    # libpq tags every new session; only the loser ever waits on a lock.
    monkeypatch.setenv("PGAPPNAME", application)
    loser_engine = create_database_engine(disposable_database)
    before = len(_rows(engine, client))

    def loser() -> object:
        return _profile(loser_engine, oauth, "profile-apply")

    try:
        outcome = _race(engine, client, loser, application)
    finally:
        loser_engine.dispose()
    assert isinstance(outcome, SystemExit), outcome
    assert outcome.code == 2
    rows = _rows(engine, client)
    # The winner's row only: the loser's other planned add rolled back too.
    assert len(rows) == before + 1
    assert others[0].value not in {row.capability for row in rows}
    assert len(_active(engine, client)) == 1
