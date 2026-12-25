"""ChatLLM profile-apply renews expired grants without creating an expiry."""

from __future__ import annotations

import argparse
import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Final
from uuid import UUID

import pytest
from apps.cli.remote_mcp import _run_profile_command
from sqlalchemy import create_engine, update
from sqlalchemy.engine import Connection

from my_pa.application.chatllm_data_profile import (
    ChatLLMCompositionPlanes,
    chatllm_grant_purpose,
    composed_capabilities,
    desired_effective_capabilities,
)
from my_pa.application.service import _HANDLERS
from my_pa.domain.identity.binding import LOCAL_OPERATOR_UUID
from my_pa.domain.identity.chatllm_capability_policy import CHATLLM_DATA_PROFILE_VERSION
from my_pa.domain.identity.operation import Capability, is_write_capability
from my_pa.domain.identity.purpose import Purpose
from my_pa.infrastructure.persistence.remote_identity import (
    REMOTE_IDENTITY_METADATA,
    RemoteGrantConflictError,
    RemoteIdentityRepository,
    remote_capability_grants,
    remote_clients,
)

WHEN = datetime(2026, 9, 14, 12, tzinfo=UTC)
EXPIRED_AT = datetime(2026, 9, 13, 19, 48, 5, tzinfo=UTC)
CLIENT_ID = "synthetic-chatllm-client"
CLIENT_UUID = UUID("dddddddd-dddd-dddd-dddd-dddddddddddd")
RESOURCE = "https://my-pa.example/mcp"
SCOPE = "my-pa.read"


@contextmanager
def _repository() -> Iterator[tuple[Connection, RemoteIdentityRepository]]:
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql("ATTACH DATABASE ':memory:' AS identity")
        REMOTE_IDENTITY_METADATA.create_all(connection)
        connection.execute(
            remote_clients.insert().values(
                id=CLIENT_UUID,
                principal_id=LOCAL_OPERATOR_UUID,
                oauth_client_id=CLIENT_ID,
                client_name="synthetic ChatLLM",
                redirect_uris='["https://client.example/callback"]',
                registered_scopes=SCOPE,
                enabled=True,
                writes_enabled=True,
                created_at=WHEN,
            )
        )
        yield connection, RemoteIdentityRepository(connection)


def test_expired_grant_becomes_non_expiring_and_missing_grant_is_added() -> None:
    with _repository() as (_, repository):
        expired_id = repository.grant(
            remote_client_id=CLIENT_UUID,
            external_scope=SCOPE,
            capability=Capability.CONTEXT_PREPARE,
            now=WHEN,
            is_write=False,
            resource=RESOURCE,
            expires_at=EXPIRED_AT,
            purpose=chatllm_grant_purpose(Capability.CONTEXT_PREPARE),
        )
        assert repository.clear_grant_expiry(grant_id=expired_id)
        added = repository.grant(
            remote_client_id=CLIENT_UUID,
            external_scope=SCOPE,
            capability=Capability.CAPTURE_CREATE,
            now=WHEN,
            is_write=is_write_capability(Capability.CAPTURE_CREATE),
            resource=RESOURCE,
            expires_at=None,
            purpose=chatllm_grant_purpose(Capability.CAPTURE_CREATE),
        )
        rows = {
            row.capability: row
            for row in repository.list_capability_grants(remote_client_id=CLIENT_UUID)
        }
        assert set(rows) == {Capability.CONTEXT_PREPARE.value, Capability.CAPTURE_CREATE.value}
        assert rows[Capability.CONTEXT_PREPARE.value].id == expired_id
        assert rows[Capability.CONTEXT_PREPARE.value].expires_at is None
        assert rows[Capability.CAPTURE_CREATE.value].id == added
        assert rows[Capability.CAPTURE_CREATE.value].expires_at is None
        assert repository.client_id_for_oauth_id(CLIENT_ID) == CLIENT_UUID


def test_clear_grant_expiry_on_active_finite_sets_null() -> None:
    """Clearing expiry on a finite-expiry active grant sets expires_at to NULL."""
    from datetime import timedelta

    future_expiry = WHEN + timedelta(days=30)
    with _repository() as (_, repository):
        finite_id = repository.grant(
            remote_client_id=CLIENT_UUID,
            external_scope=SCOPE,
            capability=Capability.TASKS_LIST,
            now=WHEN,
            is_write=False,
            resource=RESOURCE,
            expires_at=future_expiry,
            purpose=chatllm_grant_purpose(Capability.TASKS_LIST),
        )
        rows_before = list(repository.list_capability_grants(remote_client_id=CLIENT_UUID))
        assert len(rows_before) == 1
        assert rows_before[0].id == finite_id
        assert rows_before[0].expires_at is not None
        assert repository.clear_grant_expiry(grant_id=finite_id)
        rows_after = list(repository.list_capability_grants(remote_client_id=CLIENT_UUID))
        assert len(rows_after) == 1
        assert rows_after[0].id == finite_id
        assert rows_after[0].expires_at is None


def test_profile_apply_idempotence_after_renew() -> None:
    """Applying renew action twice is idempotent; second clear succeeds without error."""
    from datetime import timedelta

    future_expiry = WHEN + timedelta(days=30)
    with _repository() as (_, repository):
        finite_id = repository.grant(
            remote_client_id=CLIENT_UUID,
            external_scope=SCOPE,
            capability=Capability.ENTITIES_SEARCH,
            now=WHEN,
            is_write=False,
            resource=RESOURCE,
            expires_at=future_expiry,
            purpose=chatllm_grant_purpose(Capability.ENTITIES_SEARCH),
        )
        assert repository.clear_grant_expiry(grant_id=finite_id)
        rows_first = list(repository.list_capability_grants(remote_client_id=CLIENT_UUID))
        assert len(rows_first) == 1
        assert rows_first[0].expires_at is None
        assert repository.clear_grant_expiry(grant_id=finite_id)
        rows_second = list(repository.list_capability_grants(remote_client_id=CLIENT_UUID))
        assert len(rows_second) == 1
        assert rows_second[0].id == finite_id
        assert rows_second[0].expires_at is None


def test_transaction_rollback_on_apply_failure() -> None:
    """Transaction rollback reverts prior renew/add operations on failure."""
    from datetime import timedelta

    import pytest
    from sqlalchemy.exc import IntegrityError

    future_expiry = WHEN + timedelta(days=30)
    with _repository() as (connection, repository):
        finite_id = repository.grant(
            remote_client_id=CLIENT_UUID,
            external_scope=SCOPE,
            capability=Capability.TASKS_LIST,
            now=WHEN,
            is_write=False,
            resource=RESOURCE,
            expires_at=future_expiry,
            purpose=chatllm_grant_purpose(Capability.TASKS_LIST),
        )
        rows_before = list(repository.list_capability_grants(remote_client_id=CLIENT_UUID))
        assert len(rows_before) == 1
        assert rows_before[0].expires_at is not None
        with pytest.raises((IntegrityError, Exception)), connection.begin_nested():
            assert repository.clear_grant_expiry(grant_id=finite_id)
            rows_mid = list(repository.list_capability_grants(remote_client_id=CLIENT_UUID))
            assert rows_mid[0].expires_at is None
            raise IntegrityError("simulated failure", None, None)
        rows_after = list(repository.list_capability_grants(remote_client_id=CLIENT_UUID))
        assert len(rows_after) == 1
        assert rows_after[0].id == finite_id
        assert rows_after[0].expires_at is not None


#: Meeting Records WP-MTG-05: the six grants profile-apply must add, with the
#: single purpose each is stamped with.
_MEETING_PURPOSES = {
    Capability.MEETINGS_READ: Purpose.MEETING_READ,
    Capability.MEETINGS_LIST: Purpose.MEETING_READ,
    Capability.MEETINGS_SEARCH: Purpose.MEETING_READ,
    Capability.MEETINGS_CREATE: Purpose.MEETING_AUTHORING,
    Capability.MEETINGS_UPDATE: Purpose.MEETING_AUTHORING,
    Capability.MEETINGS_SERIES_UPDATE: Purpose.MEETING_AUTHORING,
    # Communications intelligence WP2-W3 (chatllm-data-v15).
    Capability.MEETINGS_PROVIDER_BIND: Purpose.MEETING_AUTHORING,
    # Communications intelligence WP3b-S4 (chatllm-data-v16).
    Capability.MEETINGS_PROVIDER_REVIEW: Purpose.MEETING_READ,
    Capability.MEETINGS_PROVIDER_RECONCILE: Purpose.MEETING_AUTHORING,
    # PREPLOOP WP1 (chatllm-data-v25): the Meeting record, no switch.
    Capability.MEETINGS_TRANSCRIPT_ATTACH: Purpose.MEETING_AUTHORING,
    Capability.MEETINGS_RECORD_READ: Purpose.MEETING_RECORD_READ,
}
_MEETING_WRITES = frozenset(
    {
        Capability.MEETINGS_CREATE,
        Capability.MEETINGS_UPDATE,
        Capability.MEETINGS_SERIES_UPDATE,
        Capability.MEETINGS_PROVIDER_BIND,
        Capability.MEETINGS_PROVIDER_RECONCILE,
        Capability.MEETINGS_TRANSCRIPT_ATTACH,
    }
)
#: A synthetic, fully composed deployment. Stands in for `Settings` so the
#: profile command never loads configuration or opens a database of its own.
_FULL_PLANE_SETTINGS = SimpleNamespace(
    managed_documents_are_composed=lambda: True,
    relationship_intelligence_enabled=True,
    relationship_intelligence_writes_enabled=True,
    relationship_memory_enabled=True,
    # KLP-WP-03: the Knowledge plane off, its default; the profile then
    # neither composes nor demands the six Knowledge grants.
    knowledge_assertions_enabled=False,
    # Record lineage P1 (chatllm-data-v10): both lineage switches off, their
    # defaults; the profile then neither composes nor demands a lineage grant.
    lineage_enabled=False,
    program_reporting_enabled=False,
    # CPM Workbench S5b-2 (chatllm-data-v11): the Schedule switch off, its default.
    schedule_enabled=False,
    # Schedule Scenarios S6-3 (chatllm-data-v13): the scenario switch off, its default.
    schedule_scenarios_enabled=False,
    # Files workspace WP5 (chatllm-data-v14): no workspace root, its default.
    files_workspace_is_composed=lambda: False,
    # BWFP WP6 (chatllm-data-v38): the publication switch off, its default.
    files_publication_enabled=False,
    # Communications intelligence WP4-S5 (chatllm-data-v17): the read switch off,
    # its default.
    communications_enabled=False,
    # P6 XER import S7-4a (chatllm-data-v19): the P6 switch off, its default.
    schedule_p6_enabled=False,
    # Project-report reads WP4P-S4 (chatllm-data-v20): the read switch off, its default.
    project_reports_enabled=False,
    # KLP-WP-04: no client is Knowledge-bound, so the ChatLLM profile tooling runs.
    knowledge_discovery_oauth_client_id_set=frozenset,
    knowledge_operator_review_oauth_client_id_set=frozenset,
    chatllm_gateway_oauth_client_id_set=frozenset,
    knowledge_manager_oauth_client_id_set=frozenset,
)


def _profile(
    repository: RemoteIdentityRepository,
    command: str,
    capsys: pytest.CaptureFixture[str],
    *,
    profile_version: str = CHATLLM_DATA_PROFILE_VERSION,
) -> tuple[int, dict[str, object]]:
    """Run the operator profile command against the in-test store only."""
    args = argparse.Namespace(
        command=command,
        oauth_client_id=CLIENT_ID,
        scope=SCOPE,
        resource=RESOURCE,
        profile_version=profile_version,
        apply=command == "profile-apply",
    )
    code = _run_profile_command(
        argparse.ArgumentParser(prog="remote_mcp"),
        args,
        repository,
        _FULL_PLANE_SETTINGS,  # type: ignore[arg-type]
        WHEN,
    )
    return code, json.loads(capsys.readouterr().out)


def _grant_v2_catalog(repository: RemoteIdentityRepository) -> frozenset[Capability]:
    """Converge the client on everything the profile wants except the Meetings."""
    desired = desired_effective_capabilities(
        composed_capabilities(
            frozenset(_HANDLERS),
            ChatLLMCompositionPlanes(
                managed_documents=True,
                relationship_intelligence=True,
                relationship_intelligence_writes=True,
                relationship_memory=True,
                constraints=True,
            ),
        )
    )
    assert frozenset(_MEETING_PURPOSES) <= desired
    for capability in sorted(desired - frozenset(_MEETING_PURPOSES), key=lambda c: c.value):
        repository.grant(
            remote_client_id=CLIENT_UUID,
            external_scope=SCOPE,
            capability=capability,
            now=WHEN,
            is_write=is_write_capability(capability),
            resource=RESOURCE,
            expires_at=None,
            purpose=chatllm_grant_purpose(capability),
        )
    return desired


def test_profile_apply_adds_the_meeting_grants_once_and_then_converges(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with _repository() as (_, repository):
        desired = _grant_v2_catalog(repository)
        code, plan = _profile(repository, "profile-plan", capsys)
        assert code == 1
        assert plan["profile_version"] == CHATLLM_DATA_PROFILE_VERSION
        assert plan["healthy"] is False
        assert plan["actions"] == [
            {
                "kind": "add",
                "capability": capability.value,
                "purpose": purpose.value,
                "write": capability in _MEETING_WRITES,
                "grant_id": None,
            }
            for capability, purpose in sorted(_MEETING_PURPOSES.items(), key=lambda i: i[0].value)
        ]

        code, applied = _profile(repository, "profile-apply", capsys)
        assert code == 0
        assert applied["applied"] is True
        rows = repository.list_capability_grants(remote_client_id=CLIENT_UUID)
        assert len(rows) == len(desired)
        meeting_rows = {
            row.capability: row for row in rows if row.capability.startswith("meetings.")
        }
        assert set(meeting_rows) == {capability.value for capability in _MEETING_PURPOSES}
        for capability, purpose in _MEETING_PURPOSES.items():
            row = meeting_rows[capability.value]
            assert row.purpose == purpose.value
            assert row.is_write is (capability in _MEETING_WRITES)
            assert row.capability_version == "v1"
            assert row.resource == RESOURCE
            assert row.external_scope == SCOPE
            assert row.expires_at is None
            assert row.revoked_at is None

        code, again = _profile(repository, "profile-apply", capsys)
        assert code == 0
        assert again["actions"] == []
        assert again["healthy"] is True
        assert len(repository.list_capability_grants(remote_client_id=CLIENT_UUID)) == len(desired)
        code, diff = _profile(repository, "profile-diff", capsys)
        assert code == 0
        assert diff["healthy"] is True
        assert diff["add"] == []
        assert diff["failing"] == []


def test_profile_commands_refuse_the_previous_profile_version(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with _repository() as (_, repository):
        _grant_v2_catalog(repository)
        with pytest.raises(SystemExit) as raised:
            _profile(repository, "profile-apply", capsys, profile_version="chatllm-data-v9")
        assert raised.value.code == 2
        assert f"profile version must be {CHATLLM_DATA_PROFILE_VERSION}" in capsys.readouterr().err
        rows = repository.list_capability_grants(remote_client_id=CLIENT_UUID)
        assert not any(row.capability.startswith("meetings.") for row in rows)


# ---- KLP-WP-03 (chatllm-data-v6, KLP-AC-106 WP-03 slice) --------------------------


def test_v6_profile_apply_adds_the_knowledge_grants_only_with_the_plane_on(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """With the plane off the converged client is healthy; on, exactly seven adds.

    The node id is kept from KLP-WP-03 (KLP-AC-080): v6 added the six Knowledge
    names; v8 (KLP-WP-05) adds `record_events.provenance` on the same plane
    switch, so the plane-on plan now adds seven, each under its one purpose.
    """
    knowledge = {
        Capability.KNOWLEDGE_ASSERTIONS_READ: (Purpose.KNOWLEDGE_ASSERTION_READ, False),
        Capability.KNOWLEDGE_ASSERTIONS_LIST: (Purpose.KNOWLEDGE_ASSERTION_READ, False),
        Capability.KNOWLEDGE_ASSERTIONS_SEARCH: (Purpose.KNOWLEDGE_ASSERTION_READ, False),
        Capability.KNOWLEDGE_ASSERTIONS_HISTORY: (Purpose.KNOWLEDGE_ASSERTION_READ, False),
        Capability.KNOWLEDGE_ASSERTIONS_REVEAL: (Purpose.KNOWLEDGE_ASSERTION_READ, False),
        Capability.KNOWLEDGE_ASSERTIONS_CREATE: (Purpose.KNOWLEDGE_ASSERTION_AUTHORING, True),
        Capability.RECORD_EVENTS_PROVENANCE: (Purpose.RECORD_EVENT_PROVENANCE_READ, False),
    }
    with _repository() as (_, repository):
        _grant_v2_catalog(repository)
        _profile(repository, "profile-apply", capsys)
        code, off = _profile(repository, "profile-diff", capsys)
        assert code == 0 and off["healthy"] is True
        settings = SimpleNamespace(
            **{**vars(_FULL_PLANE_SETTINGS), "knowledge_assertions_enabled": True}
        )
        args = argparse.Namespace(
            command="profile-plan",
            oauth_client_id=CLIENT_ID,
            scope=SCOPE,
            resource=RESOURCE,
            profile_version=CHATLLM_DATA_PROFILE_VERSION,
            apply=False,
        )
        code = _run_profile_command(
            argparse.ArgumentParser(prog="remote_mcp"),
            args,
            repository,
            settings,  # type: ignore[arg-type]
            WHEN,
        )
        plan = json.loads(capsys.readouterr().out)
    assert code == 1
    assert plan["profile_version"] == CHATLLM_DATA_PROFILE_VERSION
    assert plan["actions"] == [
        {
            "kind": "add",
            "capability": capability.value,
            "purpose": purpose.value,
            "write": write,
            "grant_id": None,
        }
        for capability, (purpose, write) in sorted(knowledge.items(), key=lambda i: i[0].value)
    ]


# ---- Record lineage P1 (chatllm-data-v10, client exposure contract section 10) ----


def _lineage_exposed() -> tuple[frozenset[Capability], frozenset[Capability]]:
    """The 27 `LINEAGE` and 7 `PROGRAM_REPORTING` names, from the switch sets."""
    from my_pa.application.service import (
        _LINEAGE_CAPABILITIES,
        _PROGRAM_REPORTING_CAPABILITIES,
    )
    from my_pa.domain.lineage.vocabulary import (
        ATTESTED_LINEAGE_WRITE_CAPABILITIES,
        LINEAGE_BACKFILL_CAPABILITIES,
    )

    withheld = ATTESTED_LINEAGE_WRITE_CAPABILITIES | LINEAGE_BACKFILL_CAPABILITIES
    lineage = frozenset(c for c in _LINEAGE_CAPABILITIES if c.value not in withheld)
    return lineage, _PROGRAM_REPORTING_CAPABILITIES


def _plan_with(
    repository: RemoteIdentityRepository,
    settings: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, dict[str, object]]:
    args = argparse.Namespace(
        command="profile-plan",
        oauth_client_id=CLIENT_ID,
        scope=SCOPE,
        resource=RESOURCE,
        profile_version=CHATLLM_DATA_PROFILE_VERSION,
        apply=False,
    )
    code = _run_profile_command(
        argparse.ArgumentParser(prog="remote_mcp"),
        args,
        repository,
        settings,  # type: ignore[arg-type]
        WHEN,
    )
    return code, json.loads(capsys.readouterr().out)


def test_v10_profile_plan_adds_the_lineage_grants_only_with_the_switch_on(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Switch off: no lineage action; on: the 27 `LINEAGE` adds; with Program
    reporting and the entity plane: all 34, each under its one purpose."""
    from my_pa.domain.identity.operation import permitted_purposes

    lineage, program = _lineage_exposed()
    assert (len(lineage), len(program)) == (27, 7)
    every = {capability.value for capability in lineage | program}

    def adds(plan: dict[str, object]) -> dict[str, tuple[str, bool]]:
        actions = plan["actions"]
        assert isinstance(actions, list)
        return {
            action["capability"]: (action["purpose"], action["write"])
            for action in actions
            if action["kind"] == "add"
        }

    def expected(names: frozenset[Capability]) -> dict[str, tuple[str, bool]]:
        result: dict[str, tuple[str, bool]] = {}
        for capability in names:
            (purpose,) = permitted_purposes(capability)
            result[capability.value] = (purpose.value, is_write_capability(capability))
        return result

    with _repository() as (_, repository):
        _grant_v2_catalog(repository)
        _profile(repository, "profile-apply", capsys)
        # The switch off (the stand-in's default): converged, no lineage action.
        code, off = _plan_with(repository, _FULL_PLANE_SETTINGS, capsys)
        assert code == 0 and off["healthy"] is True
        assert off["profile_version"] == CHATLLM_DATA_PROFILE_VERSION
        assert not set(adds(off)) & every
        # The lineage switch on: exactly the 27 `LINEAGE` adds.
        on = SimpleNamespace(**{**vars(_FULL_PLANE_SETTINGS), "lineage_enabled": True})
        code, lineage_plan = _plan_with(repository, on, capsys)
        assert code == 1
        assert adds(lineage_plan) == expected(lineage)
        # Program reporting too, with the entity plane on: all 34.
        both = SimpleNamespace(
            **{
                **vars(_FULL_PLANE_SETTINGS),
                "lineage_enabled": True,
                "program_reporting_enabled": True,
            }
        )
        assert both.relationship_intelligence_enabled is True
        code, both_plan = _plan_with(repository, both, capsys)
        assert code == 1
        assert adds(both_plan) == expected(lineage | program)


# ---- KLP Step 8: the Knowledge Manager exact-client exception ----------------------

#: The Knowledge-Manager-exception pair: planned only for a bound manager.
_MANAGER_PAIR = frozenset(
    {Capability.KNOWLEDGE_ASSERTIONS_SUBMIT, Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT}
)


def _knowledge_settings(*, manager: bool) -> SimpleNamespace:
    """Every plane on, the Knowledge plane too; CLIENT_ID bound as manager or not."""
    return SimpleNamespace(
        **{
            **vars(_FULL_PLANE_SETTINGS),
            "knowledge_assertions_enabled": True,
            "chatllm_gateway_oauth_client_id_set": lambda: frozenset({CLIENT_ID}),
            "knowledge_manager_oauth_client_id_set": (
                (lambda: frozenset({CLIENT_ID})) if manager else frozenset
            ),
        }
    )


def _run(
    repository: RemoteIdentityRepository,
    command: str,
    settings: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, dict[str, object]]:
    args = argparse.Namespace(
        command=command,
        oauth_client_id=CLIENT_ID,
        scope=SCOPE,
        resource=RESOURCE,
        profile_version=CHATLLM_DATA_PROFILE_VERSION,
        apply=command == "profile-apply",
    )
    code = _run_profile_command(
        argparse.ArgumentParser(prog="remote_mcp"),
        args,
        repository,
        settings,  # type: ignore[arg-type]
        WHEN,
    )
    return code, json.loads(capsys.readouterr().out)


def _converge_ordinary(repository: RemoteIdentityRepository) -> frozenset[Capability]:
    """Grant every ordinary desired name with the Knowledge plane on."""
    desired = desired_effective_capabilities(
        composed_capabilities(
            frozenset(_HANDLERS),
            ChatLLMCompositionPlanes(
                managed_documents=True,
                relationship_intelligence=True,
                relationship_intelligence_writes=True,
                relationship_memory=True,
                constraints=True,
                knowledge_assertions=True,
            ),
        )
    )
    assert not _MANAGER_PAIR & desired
    for capability in sorted(desired, key=lambda c: c.value):
        repository.grant(
            remote_client_id=CLIENT_UUID,
            external_scope=SCOPE,
            capability=capability,
            now=WHEN,
            is_write=is_write_capability(capability),
            resource=RESOURCE,
            expires_at=None,
            purpose=chatllm_grant_purpose(capability),
        )
    return desired


def test_manager_profile_plan_adds_submit_and_checkpoint_then_converges(
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = _knowledge_settings(manager=True)
    with _repository() as (_, repository):
        desired = _converge_ordinary(repository)
        code, plan = _run(repository, "profile-plan", settings, capsys)
        assert code == 1
        assert plan["knowledge_role"] == "manager"
        assert plan["unexpected_control_plane"] == []
        assert plan["actions"] == [
            {
                "kind": "add",
                "capability": capability.value,
                "purpose": Purpose.KNOWLEDGE_ASSERTION_OBSERVATION.value,
                "write": True,
                "grant_id": None,
            }
            for capability in sorted(_MANAGER_PAIR, key=lambda c: c.value)
        ]
        code, applied = _run(repository, "profile-apply", settings, capsys)
        assert code == 0 and applied["applied"] is True
        rows = {
            row.capability: row
            for row in repository.list_capability_grants(remote_client_id=CLIENT_UUID)
        }
        assert len(rows) == len(desired) + 2
        for capability in _MANAGER_PAIR:
            row = rows[capability.value]
            assert row.purpose == Purpose.KNOWLEDGE_ASSERTION_OBSERVATION.value
            assert row.is_write is True
            assert row.expires_at is None
        code, diff = _run(repository, "profile-diff", settings, capsys)
        assert code == 0
        assert diff["healthy"] is True
        assert diff["knowledge_role"] == "manager"
        assert diff["unexpected_control_plane"] == []
        for capability in _MANAGER_PAIR:
            assert diff["outcomes"][capability.value] == "IMPLEMENTED_COMPOSED_GRANTED"  # type: ignore[index]


def test_ordinary_profile_plan_never_adds_submit_or_checkpoint(
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = _knowledge_settings(manager=False)
    with _repository() as (_, repository):
        _converge_ordinary(repository)
        code, plan = _run(repository, "profile-plan", settings, capsys)
        assert code == 0
        assert plan["knowledge_role"] == "ordinary"
        assert plan["actions"] == []
        for capability in sorted(_MANAGER_PAIR, key=lambda c: c.value):
            repository.grant(
                remote_client_id=CLIENT_UUID,
                external_scope=SCOPE,
                capability=capability,
                now=WHEN,
                is_write=True,
                resource=RESOURCE,
                expires_at=None,
                purpose=Purpose.KNOWLEDGE_ASSERTION_OBSERVATION,
            )
        code, diff = _run(repository, "profile-diff", settings, capsys)
        assert code == 1
        assert diff["healthy"] is False
        assert diff["unexpected_control_plane"] == sorted(c.value for c in _MANAGER_PAIR)
        assert not set(diff["desired_effective"]) & {c.value for c in _MANAGER_PAIR}  # type: ignore[arg-type]


# ---- Reports Modernization (chatllm-data-v12) ------------------------------------

#: The exact v11 -> v12 delta: the 11 Reports names, each with the purpose and
#: write flag the v12 planner stamps; `report_lifecycle` is its own purpose.
#: Ordered by capability value, as the planner orders its actions.
_V12_REPORTS_GRANTS = dict(
    sorted(
        {
            Capability.REPORTS_PUBLISH: (Purpose.REPORT_AUTHORING, True),
            Capability.REPORTS_UPDATE: (Purpose.REPORT_AUTHORING, True),
            Capability.REPORTS_HISTORY: (Purpose.REPORT_READ, False),
            Capability.REPORTS_ARCHIVE: (Purpose.REPORT_LIFECYCLE, True),
            Capability.REPORTS_DELETE: (Purpose.REPORT_LIFECYCLE, True),
            Capability.REPORTS_RESTORE: (Purpose.REPORT_LIFECYCLE, True),
            Capability.REPORTS_TRANSFER_BEGIN: (Purpose.REPORT_AUTHORING, True),
            Capability.REPORTS_TRANSFER_APPEND: (Purpose.REPORT_AUTHORING, True),
            Capability.REPORTS_TRANSFER_FINALIZE: (Purpose.REPORT_AUTHORING, True),
            Capability.REPORTS_TRANSFER_ABORT: (Purpose.REPORT_AUTHORING, True),
            Capability.REPORTS_TRANSFER_READ_CHUNK: (Purpose.REPORT_READ, False),
        }.items(),
        key=lambda item: item[0].value,
    )
)


def _grant_v11_catalog(repository: RemoteIdentityRepository) -> frozenset[Capability]:
    """Converge the client on everything v12 wants except the 11 Reports names (= v11)."""
    desired = desired_effective_capabilities(
        composed_capabilities(
            frozenset(_HANDLERS),
            ChatLLMCompositionPlanes(
                managed_documents=True,
                relationship_intelligence=True,
                relationship_intelligence_writes=True,
                relationship_memory=True,
                constraints=True,
            ),
        )
    )
    assert set(_V12_REPORTS_GRANTS) <= desired
    for capability in sorted(desired - set(_V12_REPORTS_GRANTS), key=lambda c: c.value):
        repository.grant(
            remote_client_id=CLIENT_UUID,
            external_scope=SCOPE,
            capability=capability,
            now=WHEN,
            is_write=is_write_capability(capability),
            resource=RESOURCE,
            expires_at=None,
            purpose=chatllm_grant_purpose(capability),
        )
    return desired


def test_v12_profile_diff_plan_and_apply_show_exactly_the_reports_delta(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A v11-converged client: diff, plan and apply move exactly the 11 Reports names.

    The operator-readable delta of the v11 -> v12 bump: `reports.publish`, the
    five management names and the five `reports.transfer.*` names, with
    `report_lifecycle` its own grant purpose. Synthetic in-memory store only; no
    real client or grant is touched.
    """
    names = [capability.value for capability in _V12_REPORTS_GRANTS]
    assert names == sorted(names)
    assert len(names) == 11
    with _repository() as (_, repository):
        desired = _grant_v11_catalog(repository)
        code, diff = _profile(repository, "profile-diff", capsys)
        assert code == 1
        assert diff["profile_version"] == CHATLLM_DATA_PROFILE_VERSION
        assert diff["healthy"] is False
        assert diff["add"] == names
        assert diff["renew"] == []
        assert diff["failing"] == names
        assert diff["unexpected_control_plane"] == []
        assert diff["policy_required_not_implemented"] == []
        for name in names:
            assert diff["outcomes"][name] == "IMPLEMENTED_COMPOSED_GRANT_MISSING"  # type: ignore[index]
        assert diff["desired_effective_count"] == len(desired)

        code, plan = _profile(repository, "profile-plan", capsys)
        assert code == 1
        assert plan["profile_version"] == CHATLLM_DATA_PROFILE_VERSION
        assert plan["actions"] == [
            {
                "kind": "add",
                "capability": capability.value,
                "purpose": purpose.value,
                "write": write,
                "grant_id": None,
            }
            for capability, (purpose, write) in _V12_REPORTS_GRANTS.items()
        ]
        assert len(repository.list_capability_grants(remote_client_id=CLIENT_UUID)) == (
            len(desired) - 11
        )

        code, applied = _profile(repository, "profile-apply", capsys)
        assert code == 0
        assert applied["actions"] == plan["actions"]
        rows = {
            row.capability: row
            for row in repository.list_capability_grants(remote_client_id=CLIENT_UUID)
            if row.capability in names
        }
        assert sorted(rows) == names
        for capability, (purpose, write) in _V12_REPORTS_GRANTS.items():
            row = rows[capability.value]
            assert (row.purpose, row.is_write, row.capability_version) == (
                purpose.value,
                write,
                "v1",
            )
            assert (row.resource, row.external_scope, row.expires_at, row.revoked_at) == (
                RESOURCE,
                SCOPE,
                None,
                None,
            )
        code, converged = _profile(repository, "profile-diff", capsys)
        assert code == 0
        assert converged["healthy"] is True
        for name in names:
            assert converged["outcomes"][name] == "IMPLEMENTED_COMPOSED_GRANTED"  # type: ignore[index]


#: The version after the current one, which must not exist. Derived from the
#: hand-bumped constant (SCOPE row C1), so a bump moves it with no edit here and
#: a repository search for the literal finds nothing. (Reports was one bump,
#: v11 -> v12; Schedule Scenarios S6-3 one, v12 -> v13; the files workspace
#: WP5 one, v13 -> v14.)
_PROFILE_VERSION_PREFIX: Final = "chatllm-data-v"
assert CHATLLM_DATA_PROFILE_VERSION.startswith(_PROFILE_VERSION_PREFIX)
_NONEXISTENT_NEXT_VERSION: Final = _PROFILE_VERSION_PREFIX + str(
    int(CHATLLM_DATA_PROFILE_VERSION.removeprefix(_PROFILE_VERSION_PREFIX)) + 1
)


@pytest.mark.parametrize(
    "refused",
    [
        "chatllm-data-v12",
        "chatllm-data-v13",
        "chatllm-data-v14",
        "chatllm-data-v15",
        "chatllm-data-v16",
        "chatllm-data-v17",
        # Never issued: project-report reads WP4P-S4 landed as v20, on top of v19.
        "chatllm-data-v18",
        # P6 XER import S7-4a; superseded by v20.
        "chatllm-data-v19",
        # Project-report reads WP4P-S4; superseded by v21 (meeting context WP5-S5).
        "chatllm-data-v20",
        # Meeting context WP5-S5; superseded by v22 (the WP-MS3 override writes).
        "chatllm-data-v21",
        _NONEXISTENT_NEXT_VERSION,
    ],
)
def test_v15_profile_commands_refuse_earlier_versions_and_the_nonexistent_next_version(
    refused: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """The v15 commands refuse the previous versions and the never-applied next one.

    Naming either changes nothing in the store.
    """
    with _repository() as (_, repository):
        _grant_v11_catalog(repository)
        with pytest.raises(SystemExit) as raised:
            _profile(repository, "profile-apply", capsys, profile_version=refused)
        assert raised.value.code == 2
        assert f"profile version must be {CHATLLM_DATA_PROFILE_VERSION}" in capsys.readouterr().err
        rows = repository.list_capability_grants(remote_client_id=CLIENT_UUID)
        assert not {row.capability for row in rows} & {c.value for c in _V12_REPORTS_GRANTS}


# ---- Schedule Scenarios S6-3 (chatllm-data-v13) -----------------------------------


def test_v13_profile_plan_adds_the_22_scenario_grants_only_with_both_switches(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Schedule-scenarios contract sections 15.12.1 and 15.17 step 2.

    A client applied with the Schedule switch on stays healthy while the scenario
    switch is off (v13 then desires exactly the v12 set); with both switches on,
    the plan adds exactly the 22 client-usable names (the 6 writes under
    `schedule_analysis_authoring` with the write flag, the 16 reads under
    `schedule_analysis_read`) and never an operator baseline decision.
    Synthetic in-memory store only.
    """
    from my_pa.domain.identity.chatllm_capability_policy import SCHEDULE_SCENARIO_DATA_NAMES
    from my_pa.domain.identity.operation import is_operator_only, permitted_purposes

    schedule = SimpleNamespace(**{**vars(_FULL_PLANE_SETTINGS), "schedule_enabled": True})
    both = SimpleNamespace(**{**vars(schedule), "schedule_scenarios_enabled": True})
    scenario_only = SimpleNamespace(
        **{**vars(_FULL_PLANE_SETTINGS), "schedule_scenarios_enabled": True}
    )
    with _repository() as (_, repository):
        _grant_v2_catalog(repository)
        code, _ = _run(repository, "profile-apply", schedule, capsys)
        assert code == 0
        code, off = _run(repository, "profile-diff", schedule, capsys)
        assert code == 0 and off["healthy"] is True
        assert off["profile_version"] == CHATLLM_DATA_PROFILE_VERSION
        # The scenario switch without the Schedule switch composes nothing new.
        code, alone = _run(repository, "profile-plan", scenario_only, capsys)
        assert not {
            action["capability"]  # type: ignore[index]
            for action in alone["actions"]  # type: ignore[attr-defined]
            if action["kind"] == "add"  # type: ignore[index]
        } & {capability.value for capability in SCHEDULE_SCENARIO_DATA_NAMES}
        code, plan = _run(repository, "profile-plan", both, capsys)
        assert code == 1
        actions = plan["actions"]
        assert isinstance(actions, list)
        assert all(action["kind"] == "add" for action in actions)
        expected = {}
        for capability in SCHEDULE_SCENARIO_DATA_NAMES:
            assert not is_operator_only(capability)
            (purpose,) = permitted_purposes(capability)
            expected[capability.value] = (purpose.value, is_write_capability(capability))
        assert {
            action["capability"]: (action["purpose"], action["write"]) for action in actions
        } == expected
        assert len(expected) == 22
        assert sum(write for _, write in expected.values()) == 6


# ---- Files workspace WP5 (chatllm-data-v14) -----------------------------------------


def test_v14_profile_plan_adds_the_17_files_grants_only_with_the_workspace_root(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Files-workspace contract section 12: v14 with no root desires exactly the v13 set.

    A client converged without a workspace root stays healthy; with the root
    composed, the plan adds exactly the 17 `files.*` names (the 10 writes under
    `file_workspace_authoring` with the write flag, the 7 reads under
    `file_workspace_read`), none operator-only. Synthetic in-memory store only.
    """
    from my_pa.domain.identity.chatllm_capability_policy import FILES_WORKSPACE_DATA_NAMES
    from my_pa.domain.identity.operation import is_operator_only, permitted_purposes

    rooted = SimpleNamespace(
        **{**vars(_FULL_PLANE_SETTINGS), "files_workspace_is_composed": lambda: True}
    )
    with _repository() as (_, repository):
        _grant_v2_catalog(repository)
        code, _ = _run(repository, "profile-apply", _FULL_PLANE_SETTINGS, capsys)
        assert code == 0
        code, off = _run(repository, "profile-diff", _FULL_PLANE_SETTINGS, capsys)
        assert code == 0 and off["healthy"] is True
        assert off["profile_version"] == CHATLLM_DATA_PROFILE_VERSION
        code, plan = _run(repository, "profile-plan", rooted, capsys)
        assert code == 1
        actions = plan["actions"]
        assert isinstance(actions, list)
        assert all(action["kind"] == "add" for action in actions)
        expected = {}
        for capability in FILES_WORKSPACE_DATA_NAMES:
            assert not is_operator_only(capability)
            (purpose,) = permitted_purposes(capability)
            expected[capability.value] = (purpose.value, is_write_capability(capability))
        assert {
            action["capability"]: (action["purpose"], action["write"]) for action in actions
        } == expected
        assert len(expected) == 17
        assert sum(write for _, write in expected.values()) == 10


def test_v17_profile_plan_adds_the_3_communications_grants_only_with_the_switch(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Communications WP4-S5 (ruling D7): v17 with the switch off desires exactly v16.

    A client converged with `MY_PA_COMMUNICATIONS_ENABLED` off stays healthy;
    with it on, the plan adds exactly the 3 `communications.*` reads -- and,
    since meeting context WP5-S5 (v21, ruling D2), `meetings.context.read` --
    under `communications_read` (and, since WP-MS3 v22, the 2 override writes
    under `communications_status_authoring`), none operator-only. Synthetic
    in-memory store only; nothing is granted outside it.
    """
    from my_pa.domain.identity.chatllm_capability_policy import COMMUNICATIONS_DATA_NAMES
    from my_pa.domain.identity.operation import is_operator_only

    switched = SimpleNamespace(**{**vars(_FULL_PLANE_SETTINGS), "communications_enabled": True})
    with _repository() as (_, repository):
        _grant_v2_catalog(repository)
        code, _ = _run(repository, "profile-apply", _FULL_PLANE_SETTINGS, capsys)
        assert code == 0
        code, off = _run(repository, "profile-diff", _FULL_PLANE_SETTINGS, capsys)
        assert code == 0 and off["healthy"] is True
        # v17 introduced the 3 reads; P6 XER import S7-4a moved the profile to v19,
        # project-report reads WP4P-S4 to v20 and meeting context WP5-S5 to v21.
        assert off["profile_version"] == CHATLLM_DATA_PROFILE_VERSION == "chatllm-data-v38"
        code, plan = _run(repository, "profile-plan", switched, capsys)
        assert code == 1
        actions = plan["actions"]
        assert isinstance(actions, list)
        assert all(action["kind"] == "add" for action in actions)
        assert all(not is_operator_only(capability) for capability in COMMUNICATIONS_DATA_NAMES)
        assert {
            action["capability"]: (action["purpose"], action["write"]) for action in actions
        } == {
            "communications.search": ("communications_read", False),
            "communications.read": ("communications_read", False),
            "communications.coverage": ("communications_read", False),
            "meetings.context.read": ("communications_read", False),
            # WP-MS3 (v22, ruling Q9): the 2 override writes, write grants.
            "communications.status.set_override": ("communications_status_authoring", True),
            "communications.status.clear_override": ("communications_status_authoring", True),
        }


def test_v19_profile_plan_adds_the_7_p6_grants_only_with_both_switches(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """P6 XER import S7-4a (contract section 10.7): v19 with the switch off desires exactly v17.

    A client converged with `MY_PA_SCHEDULE_P6_ENABLED` off stays healthy, and
    the P6 switch widens nothing without the Schedule switch; with both on, the
    plan adds exactly the 7 P6 names, the 2 writes as write grants under their own
    purposes and the 5 reads under `schedule_read`, none operator-only.
    Synthetic in-memory store only; nothing is granted outside it.
    """
    from my_pa.domain.identity.chatllm_capability_policy import SCHEDULE_P6_DATA_NAMES
    from my_pa.domain.identity.operation import is_operator_only

    schedule = SimpleNamespace(**{**vars(_FULL_PLANE_SETTINGS), "schedule_enabled": True})
    p6_alone = SimpleNamespace(**{**vars(_FULL_PLANE_SETTINGS), "schedule_p6_enabled": True})
    both = SimpleNamespace(**{**vars(schedule), "schedule_p6_enabled": True})
    with _repository() as (_, repository):
        _grant_v2_catalog(repository)
        code, _ = _run(repository, "profile-apply", schedule, capsys)
        assert code == 0
        code, off = _run(repository, "profile-diff", schedule, capsys)
        assert code == 0 and off["healthy"] is True
        # v19 introduced the 7; project-report reads WP4P-S4 moved the profile to v20
        # and meeting context WP5-S5 to v21.
        assert off["profile_version"] == CHATLLM_DATA_PROFILE_VERSION == "chatllm-data-v38"
        code, alone = _run(repository, "profile-diff", p6_alone, capsys)
        assert alone["healthy"] is True
        code, plan = _run(repository, "profile-plan", both, capsys)
        assert code == 1
        actions = plan["actions"]
        assert isinstance(actions, list)
        assert all(action["kind"] == "add" for action in actions)
        assert all(not is_operator_only(capability) for capability in SCHEDULE_P6_DATA_NAMES)
        assert {
            action["capability"]: (action["purpose"], action["write"]) for action in actions
        } == {
            "schedule_publications.import_p6": ("schedule_p6_import", True),
            "schedule_p6_fields.set_captured": ("schedule_p6_configuration", True),
            "schedule_p6_fields.available": ("schedule_read", False),
            "schedule_p6_activities.list": ("schedule_read", False),
            "schedule_p6_relationships.list": ("schedule_read", False),
            "schedule_p6_calendars.list": ("schedule_read", False),
            "schedule_p6_field_values.list": ("schedule_read", False),
        }


def test_v20_profile_plan_adds_the_5_project_report_grants_only_with_the_switch(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Project-report reads WP4P-S4: v20 with the switch off desires exactly v19.

    A client converged with `MY_PA_PROJECT_REPORTS_ENABLED` off stays healthy;
    with it on, the plan adds exactly the 5 `project_reports.*` reads under
    `project_reports_read`, none a write, none operator-only. Synthetic
    in-memory store only; nothing is granted outside it.
    """
    from my_pa.domain.identity.chatllm_capability_policy import PROJECT_REPORTS_DATA_NAMES
    from my_pa.domain.identity.operation import is_operator_only

    switched = SimpleNamespace(**{**vars(_FULL_PLANE_SETTINGS), "project_reports_enabled": True})
    with _repository() as (_, repository):
        _grant_v2_catalog(repository)
        code, _ = _run(repository, "profile-apply", _FULL_PLANE_SETTINGS, capsys)
        assert code == 0
        code, off = _run(repository, "profile-diff", _FULL_PLANE_SETTINGS, capsys)
        assert code == 0 and off["healthy"] is True
        # v20 introduced the 5; meeting context WP5-S5 moved the profile to v21.
        assert off["profile_version"] == CHATLLM_DATA_PROFILE_VERSION == "chatllm-data-v38"
        code, plan = _run(repository, "profile-plan", switched, capsys)
        assert code == 1
        actions = plan["actions"]
        assert isinstance(actions, list)
        assert all(action["kind"] == "add" for action in actions)
        assert all(not is_operator_only(capability) for capability in PROJECT_REPORTS_DATA_NAMES)
        assert {
            action["capability"]: (action["purpose"], action["write"]) for action in actions
        } == {
            "project_reports.catalog": ("project_reports_read", False),
            "project_reports.query": ("project_reports_read", False),
            "project_reports.record_history": ("project_reports_read", False),
            "project_reports.compare": ("project_reports_read", False),
            "project_reports.coverage": ("project_reports_read", False),
        }


def test_v21_profile_with_the_communications_switch_off_desires_exactly_v20(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Meeting context WP5-S5 (ruling D2): v21 = v20 + `meetings.context.read`.

    The name is `DATA_CONDITIONAL` on the existing `COMMUNICATIONS` prerequisite,
    so with `MY_PA_COMMUNICATIONS_ENABLED` off the v21 composition is exactly
    the composition without it (v20's), a client converged with the switch off
    stays healthy, and the project-report switch alone never adds it. With the
    switch on, the plan adds it under `communications_read` with the 3
    `communications.*` reads, a read and not operator-only. Synthetic in-memory
    store only; nothing is granted outside it.
    """
    from my_pa.application.chatllm_data_profile import (
        ChatLLMCompositionPlanes,
        composed_capabilities,
    )
    from my_pa.domain.identity.chatllm_capability_policy import COMMUNICATIONS_DATA_NAMES
    from my_pa.domain.identity.operation import Capability, is_operator_only

    context = Capability.MEETINGS_CONTEXT_READ
    assert context in COMMUNICATIONS_DATA_NAMES and not is_operator_only(context)
    everything = frozenset(Capability)
    for project_reports in (False, True):
        off = ChatLLMCompositionPlanes(
            managed_documents=True,
            relationship_intelligence=True,
            relationship_intelligence_writes=True,
            relationship_memory=True,
            constraints=True,
            project_reports=project_reports,
        )
        assert composed_capabilities(everything, off) == composed_capabilities(
            everything - {context}, off
        )
        assert context not in composed_capabilities(everything, off)

    switched = SimpleNamespace(**{**vars(_FULL_PLANE_SETTINGS), "communications_enabled": True})
    reports_only = SimpleNamespace(
        **{**vars(_FULL_PLANE_SETTINGS), "project_reports_enabled": True}
    )
    with _repository() as (_, repository):
        _grant_v2_catalog(repository)
        code, _ = _run(repository, "profile-apply", _FULL_PLANE_SETTINGS, capsys)
        assert code == 0
        code, off_diff = _run(repository, "profile-diff", _FULL_PLANE_SETTINGS, capsys)
        assert code == 0 and off_diff["healthy"] is True
        assert off_diff["profile_version"] == CHATLLM_DATA_PROFILE_VERSION == "chatllm-data-v38"
        code, reports = _run(repository, "profile-plan", reports_only, capsys)
        assert code == 1
        assert "meetings.context.read" not in {
            action["capability"] for action in reports["actions"]
        }
        code, plan = _run(repository, "profile-plan", switched, capsys)
        assert code == 1
        added = {
            action["capability"]: (action["kind"], action["purpose"], action["write"])
            for action in plan["actions"]
        }
        assert added["meetings.context.read"] == ("add", "communications_read", False)
        assert set(added) == {capability.value for capability in COMMUNICATIONS_DATA_NAMES}


def test_v22_profile_with_the_communications_switch_off_desires_exactly_v21(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """WP-MS3 (ruling Q9): v22 = v21 + the 2 mail status override writes.

    Both are `DATA_CONDITIONAL` on the existing `COMMUNICATIONS` prerequisite,
    so with `MY_PA_COMMUNICATIONS_ENABLED` off the v22 composition -- and the
    profile's desired grants -- are exactly v21's (the composition without
    them), for every other plane setting; a client converged with the switch
    off stays healthy. With the switch on, the plan adds both as write grants
    under `communications_status_authoring` (`--write`), beside the 4 reads
    under `communications_read`, none operator-only. The same plan serves
    ChatLLM, ChatGPT and Grok (grant parity): it is one profile. Synthetic
    in-memory store only; nothing is granted outside it.
    """
    import itertools

    from my_pa.application.chatllm_data_profile import (
        ChatLLMCompositionPlanes,
        composed_capabilities,
        desired_effective_capabilities,
    )
    from my_pa.domain.identity.chatllm_capability_policy import (
        CHATLLM_CAPABILITY_POLICY,
        COMMUNICATIONS_DATA_NAMES,
    )
    from my_pa.domain.identity.operation import Capability, is_operator_only

    writes = frozenset(
        {
            Capability.COMMUNICATIONS_STATUS_SET_OVERRIDE,
            Capability.COMMUNICATIONS_STATUS_CLEAR_OVERRIDE,
        }
    )
    assert writes <= COMMUNICATIONS_DATA_NAMES
    assert not any(is_operator_only(capability) for capability in writes)
    v22 = frozenset(CHATLLM_CAPABILITY_POLICY)
    v21 = v22 - writes
    switches = (
        "managed_documents",
        "relationship_intelligence",
        "relationship_intelligence_writes",
        "relationship_memory",
        "project_reports",
        "schedule",
        "files_workspace",
    )
    for values in itertools.product((False, True), repeat=len(switches)):
        planes = ChatLLMCompositionPlanes(
            constraints=True, communications=False, **dict(zip(switches, values, strict=True))
        )
        off_v22 = composed_capabilities(v22, planes)
        off_v21 = composed_capabilities(v21, planes)
        assert off_v22 == off_v21
        assert desired_effective_capabilities(off_v22) == desired_effective_capabilities(off_v21)
        assert not off_v22 & writes

    switched = SimpleNamespace(**{**vars(_FULL_PLANE_SETTINGS), "communications_enabled": True})
    with _repository() as (_, repository):
        _grant_v2_catalog(repository)
        code, _ = _run(repository, "profile-apply", _FULL_PLANE_SETTINGS, capsys)
        assert code == 0
        code, off_diff = _run(repository, "profile-diff", _FULL_PLANE_SETTINGS, capsys)
        assert code == 0 and off_diff["healthy"] is True
        assert off_diff["profile_version"] == CHATLLM_DATA_PROFILE_VERSION == "chatllm-data-v38"
        code, plan = _run(repository, "profile-plan", switched, capsys)
        assert code == 1
        added = {
            action["capability"]: (action["kind"], action["purpose"], action["write"])
            for action in plan["actions"]
        }
        assert added["communications.status.set_override"] == (
            "add",
            "communications_status_authoring",
            True,
        )
        assert added["communications.status.clear_override"] == (
            "add",
            "communications_status_authoring",
            True,
        )
        assert set(added) == {capability.value for capability in COMMUNICATIONS_DATA_NAMES}


# ---- WP-GRANTFIX: a revoked grant can be granted again -----------------------------

_REGRANT = Capability.TASKS_LIST


def _grant_one(
    repository: RemoteIdentityRepository,
    capability: Capability = _REGRANT,
    *,
    expires_at: datetime | None = None,
) -> UUID:
    return repository.grant(
        remote_client_id=CLIENT_UUID,
        external_scope=SCOPE,
        capability=capability,
        now=WHEN,
        is_write=is_write_capability(capability),
        resource=RESOURCE,
        expires_at=expires_at,
        purpose=chatllm_grant_purpose(capability),
    )


def _revoke(connection: Connection, grant_id: UUID, at: datetime = WHEN) -> None:
    connection.execute(
        update(remote_capability_grants)
        .where(remote_capability_grants.c.id == grant_id)
        .values(revoked_at=at)
    )


def test_a_revoked_grant_is_granted_again_beside_its_history() -> None:
    with _repository() as (connection, repository):
        first = _grant_one(repository)
        _revoke(connection, first)
        second = _grant_one(repository)
        assert second != first
        rows = {
            row.id: row for row in repository.list_capability_grants(remote_client_id=CLIENT_UUID)
        }
        assert set(rows) == {first, second}
        # History is intact: the revoked row is never un-revoked by the re-grant.
        assert rows[first].revoked_at is not None
        assert rows[second].revoked_at is None
        # A second revoke-and-regrant cycle works the same way.
        _revoke(connection, second)
        third = _grant_one(repository)
        assert len(repository.list_capability_grants(remote_client_id=CLIENT_UUID)) == 3
        assert third not in {first, second}


@pytest.mark.parametrize("expired", [False, True], ids=["active", "expired-unrevoked"])
def test_an_unrevoked_grant_still_holds_its_tuple(expired: bool) -> None:
    with _repository() as (_, repository):
        holder = _grant_one(repository, expires_at=EXPIRED_AT if expired else None)
        with pytest.raises(RemoteGrantConflictError, match=_REGRANT.value):
            _grant_one(repository)
        # The savepoint kept the caller's transaction usable and wrote no row.
        rows = repository.list_capability_grants(remote_client_id=CLIENT_UUID)
        assert [row.id for row in rows] == [holder]
        # A different tuple on the same transaction still succeeds.
        _grant_one(repository, Capability.CONTEXT_PREPARE)


def test_profile_apply_regrants_revoked_tuples_beside_new_grants_then_is_healthy(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with _repository() as (connection, repository):
        desired = _grant_v2_catalog(repository)
        rows = repository.list_capability_grants(remote_client_id=CLIENT_UUID)
        revoked = sorted(rows, key=lambda row: row.capability)[:5]
        for row in revoked:
            _revoke(connection, row.id)
        revoked_names = {row.capability for row in revoked}

        code, diff = _profile(repository, "profile-diff", capsys)
        assert code == 1
        for name in revoked_names:
            assert diff["outcomes"][name] == "IMPLEMENTED_COMPOSED_GRANT_REVOKED"  # type: ignore[index]

        code, applied = _profile(repository, "profile-apply", capsys)
        assert code == 0, applied
        added = {action["capability"] for action in applied["actions"]}  # type: ignore[union-attr]
        # The plan mixes the 5 re-grants with the never-granted Meetings names.
        assert added == revoked_names | {capability.value for capability in _MEETING_PURPOSES}

        after = repository.list_capability_grants(remote_client_id=CLIENT_UUID)
        assert len(after) == len(desired) + len(revoked)
        history = {row.id: row for row in after if row.revoked_at is not None}
        assert set(history) == {row.id for row in revoked}
        active = [row for row in after if row.revoked_at is None]
        assert sorted(row.capability for row in active) == sorted(c.value for c in desired)

        code, diff = _profile(repository, "profile-diff", capsys)
        assert code == 0
        assert diff["healthy"] is True
        assert diff["failing"] == []
        for name in revoked_names:
            assert diff["outcomes"][name] == "IMPLEMENTED_COMPOSED_GRANTED"  # type: ignore[index]

        code, again = _profile(repository, "profile-apply", capsys)
        assert code == 0
        assert again["actions"] == []
