"""All one hundred one capabilities execute real behaviour and disclose what they did.

Each test below runs one capability through `ApplicationService.invoke` — the
only public entry point there is — against the real fixture source provider and
in-memory repositories. What "real behaviour" means here is stated per test
rather than assumed: a listing is the provider's own children, a fetch is the
extractor's own outcome, an enrollment is a stored grant with queued work, and a
manifest is derived from the dispatch table rather than from a constant.

Two properties are tested harder than the rest.

**A disclosure is assembled, not asserted.** The coverage tests change a
recorded outcome and require the envelope to change with it. That is the whole
of criterion 4 at this layer; that the port returns what WP-3 persisted is the
`database` tier's claim, in `tests/schema/test_persistence_ports.py`, and
neither proves the other.

**A published limit is an enforced limit.** `D-24` requires the number in the
manifest to come from the code path that enforces it, so the tests change one
configured limit and assert both halves move together. A test that only read the
manifest would pass against a constant.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Final
from unittest import mock

import pytest
from tests.conftest import (
    DEFAULT_LIMITS,
    WHEN,
    FakeProviders,
    FakeUnitOfWork,
    Scene,
    World,
    _ConstraintReads,
    build_provider,
    build_service,
    metadata_for,
    operator,
    staged_goodnotes_raster,
    staged_goodnotes_work,
    staged_search,
)

from my_pa.application import service as service_module
from my_pa.application.capabilities import build_capability_manifest
from my_pa.application.commands import (
    AcknowledgeConstraintSync,
    ApplyConstraintSync,
    EnrollSource,
    FetchSource,
    GetCapabilities,
    GetGoodNotesContent,
    GetGoodNotesWork,
    GetGsqsB0Status,
    GetSourceMetadata,
    GetSourceStatus,
    ListSources,
    PrepareContext,
    ReadConstraintOverview,
    ReadConstraintSyncDelta,
    ReadKnowledge,
    RecordContextFeedback,
    Representation,
    SearchKnowledge,
    StartGsqsB0,
    SubmitGoodNotesProposal,
)
from my_pa.application.disclosure import Limitation
from my_pa.application.file_publication_operations import FILE_PUBLICATION_CAPABILITIES
from my_pa.application.file_workspace import FILE_WORKSPACE_CAPABILITIES
from my_pa.application.service import (
    _COMMUNICATIONS_CAPABILITIES,
    _HANDLERS,
    _LINEAGE_CAPABILITIES,
    _PROGRAM_REPORTING_CAPABILITIES,
    _PROJECT_REPORTS_CAPABILITIES,
    _REPORT_TRANSFER_UPLOAD_CAPABILITIES,
    _SCHEDULE_CAPABILITIES,
    _SCHEDULE_P6_CAPABILITIES,
    _SCHEDULE_SCENARIO_CAPABILITIES,
    ApplicationService,
)
from my_pa.contracts.ports import KnowledgeRecord
from my_pa.contracts.v1.capabilities import Availability, EffectiveLimits, ReadinessState
from my_pa.contracts.v1.envelope import ResponseEnvelope
from my_pa.contracts.v1.errors import ErrorCode
from my_pa.contracts.v1.status import SourceStatusState
from my_pa.domain.common.coverage import CoverageState
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.common.provenance import Provenance, TrustLevel
from my_pa.domain.context.preference import ContextPreferenceAction
from my_pa.domain.extraction.coverage import AggregateLimitation, LimitationReason
from my_pa.domain.extraction.text import ExtractionStatus
from my_pa.domain.identity.chatllm_capability_policy import KNOWLEDGE_ASSERTION_DATA_NAMES
from my_pa.domain.identity.operation import Capability
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.project_controls.constraint import ConstraintLifecycleState
from my_pa.domain.source.provider import ObjectKind
from my_pa.domain.source.registry import issue_identifier

#: The fixture tree, by the only thing the port discloses about an entry.
MARKDOWN = "text/markdown"
PLAIN = "text/plain"
PDF = "application/pdf"

#: PC-CM-IMP-WP04's read capabilities, named once so the availability pair
#: below cannot drift apart.
CONSTRAINT_READS: Final[frozenset[Capability]] = frozenset(
    {
        Capability.CONSTRAINTS_READ,
        Capability.CONSTRAINTS_LIST,
        Capability.CONSTRAINTS_SEARCH,
        Capability.CONSTRAINTS_HISTORY,
        Capability.CONSTRAINTS_OVERVIEW,
        Capability.CONSTRAINT_CATEGORIES_LIST,
    }
)


def run(
    service: ApplicationService,
    scene: Scene,
    capability: Capability,
    purpose: Purpose,
    command: object,
) -> ResponseEnvelope:
    return service.invoke(
        metadata_for(capability, purpose, scene.principal),
        command,  # type: ignore[arg-type] - the union is exercised member by member
        principal=scene.principal,
    )


def succeeded(envelope: ResponseEnvelope) -> dict[str, object]:
    """Assert the envelope is a success and return its payload."""
    assert envelope.error is None, envelope.error
    assert envelope.disclosure is not None
    assert envelope.result is not None
    return envelope.result


def test_constraint_sync_delta_maps_a_hidden_target_to_not_found_and_preserves_a_valid_page(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str, str, int, str | None]] = []

    def visible(
        _self: object,
        principal_id: str,
        project_id: str,
        target_id: str,
        *,
        limit: int,
        cursor: str | None,
    ) -> tuple[dict[str, object], ...]:
        calls.append((principal_id, project_id, target_id, limit, cursor))
        return ({"constraint_id": scene.constraint_id, "version": 1},)

    monkeypatch.setattr(_ConstraintReads, "read_sync_delta", visible)
    service = build_service(scene.world, scene.providers)
    command = ReadConstraintSyncDelta(
        project_id=scene.constraint_project_id,
        target_id="csyt_12345678",
        limit=7,
        cursor="cst_12345678",
    )
    result = succeeded(
        run(
            service,
            scene,
            Capability.CONSTRAINT_SYNC_DELTA,
            Purpose.CONSTRAINT_SYNC_READ,
            command,
        )
    )
    assert result == {
        "items": [{"constraint_id": scene.constraint_id, "version": 1}],
        "next_cursor": None,
    }
    assert calls == [
        (
            scene.principal.principal_id,
            scene.constraint_project_id,
            "csyt_12345678",
            7,
            "cst_12345678",
        )
    ]
    monkeypatch.setattr(_ConstraintReads, "read_sync_delta", lambda *_args, **_kwargs: None)
    hidden = run(
        service,
        scene,
        Capability.CONSTRAINT_SYNC_DELTA,
        Purpose.CONSTRAINT_SYNC_READ,
        command,
    )
    assert hidden.error is not None and hidden.error.code is ErrorCode.NOT_FOUND


@pytest.mark.parametrize("replayed", [False, True])
def test_constraint_sync_apply_reports_the_persisted_partial_state(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, replayed: bool
) -> None:
    def prepare(*_args: object, **_kwargs: object) -> dict[str, object]:
        apply_result = {
            "run_id": "csyr_12345678",
            "state": "partial",
            "canonical_digest": "c" * 64,
            "item_count": 0,
            "action_counts": {
                "no_op": 0,
                "import_external": 0,
                "export_canonical": 0,
                "merge": 0,
                "conflict": 0,
            },
            "replayed": True,
        }
        return {
            "replayed": replayed,
            "items": [],
            "run": {"sync_state": "partial"},
            "apply_result": apply_result if replayed else None,
        }

    def complete(*_args: object, **_kwargs: object) -> dict[str, object]:
        return {
            "run_id": "csyr_12345678",
            "state": "partial",
            "canonical_digest": "c" * 64,
            "item_count": 0,
            "action_counts": {
                "no_op": 0,
                "import_external": 0,
                "export_canonical": 0,
                "merge": 0,
                "conflict": 0,
            },
            "replayed": False,
        }

    monkeypatch.setattr(_ConstraintReads, "prepare_sync_apply", prepare)
    monkeypatch.setattr(_ConstraintReads, "complete_sync_apply", complete, raising=False)
    result = succeeded(
        run(
            build_service(scene.world, scene.providers),
            scene,
            Capability.CONSTRAINT_SYNC_APPLY,
            Purpose.CONSTRAINT_SYNC_AUTHORING,
            ApplyConstraintSync(
                project_id=scene.constraint_project_id,
                target_id="csyt_12345678",
                run_id="csyr_12345678",
                lease_token="a" * 64,
                preview_digest="b" * 64,
                idempotency_key="apply_sync_12345678",
            ),
        )
    )
    assert result["state"] == "partial"
    assert result["replayed"] is replayed
    assert result["canonical_digest"] == "c" * 64
    assert result["item_count"] == 0
    assert result["action_counts"] == {
        "no_op": 0,
        "import_external": 0,
        "export_canonical": 0,
        "merge": 0,
        "conflict": 0,
    }


def test_constraint_sync_merge_does_not_apply_an_unselected_external_status(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = (scene.principal.principal_id, scene.constraint_id)
    original = scene.world.project_constraints[key]
    canonical = replace(
        original,
        lifecycle_state=ConstraintLifecycleState.IN_PROGRESS,
        version=original.version + 1,
    )
    scene.world.project_constraints[key] = canonical
    mutations = mock.Mock()
    mutations.update.return_value = SimpleNamespace(
        record=replace(canonical, description="External description", version=canonical.version + 1)
    )
    monkeypatch.setattr(ApplicationService, "_constraint_mutations", lambda _self: mutations)

    def prepare(*_args: object, **_kwargs: object) -> dict[str, object]:
        return {
            "replayed": False,
            "run": {"sync_state": "external_import_pending"},
            "apply_result": None,
            "items": [
                {
                    "external_row_key": "row-1",
                    "constraint_id": scene.constraint_id,
                    "action": "merge",
                    "expected_constraint_version": canonical.version,
                    "field_names": ["description"],
                    "external_candidate": {
                        "external_row_key": "row-1",
                        "constraint_id": scene.constraint_id,
                        "constraint_code": canonical.constraint_code,
                        "category": canonical.category_id,
                        "description": "External description",
                        "date_identified": (
                            None
                            if canonical.date_identified is None
                            else canonical.date_identified.isoformat()
                        ),
                        "status": ConstraintLifecycleState.IDENTIFIED.value,
                        "bic": [],
                        "responsible": [],
                        "due_date": (
                            None if canonical.due_date is None else canonical.due_date.isoformat()
                        ),
                        "reference": canonical.reference,
                        "current_update": canonical.current_update,
                        "completion_date": None,
                    },
                }
            ],
        }

    monkeypatch.setattr(_ConstraintReads, "prepare_sync_apply", prepare)
    monkeypatch.setattr(
        _ConstraintReads,
        "current_sync_revision",
        lambda *_args: "crev_transport00000001",
        raising=False,
    )
    monkeypatch.setattr(
        _ConstraintReads,
        "complete_sync_apply",
        lambda *_args, **_kwargs: {
            "run_id": "csyr_12345678",
            "state": "verification_pending",
            "canonical_digest": "c" * 64,
            "item_count": 1,
            "action_counts": {
                "no_op": 0,
                "import_external": 0,
                "export_canonical": 0,
                "merge": 1,
                "conflict": 0,
            },
            "replayed": False,
        },
        raising=False,
    )
    result = succeeded(
        run(
            build_service(scene.world, scene.providers),
            scene,
            Capability.CONSTRAINT_SYNC_APPLY,
            Purpose.CONSTRAINT_SYNC_AUTHORING,
            ApplyConstraintSync(
                project_id=scene.constraint_project_id,
                target_id="csyt_12345678",
                run_id="csyr_12345678",
                lease_token="a" * 64,
                preview_digest="b" * 64,
                idempotency_key="apply_sync_12345678",
            ),
        )
    )
    assert result["action_counts"]["merge"] == 1  # type: ignore[index]
    mutations.update.assert_called_once()
    mutations.transition_active.assert_not_called()
    mutations.close.assert_not_called()


@pytest.mark.parametrize(
    ("status", "completion_date", "field_names", "operation"),
    [
        (ConstraintLifecycleState.IN_PROGRESS, None, ["status"], "transition_active"),
        (
            ConstraintLifecycleState.CLOSED,
            "2026-09-08",
            ["status", "completion_date"],
            "close",
        ),
    ],
)
def test_selected_sync_lifecycle_operation_executes_once_and_replays(
    scene: Scene,
    monkeypatch: pytest.MonkeyPatch,
    status: ConstraintLifecycleState,
    completion_date: str | None,
    field_names: list[str],
    operation: str,
) -> None:
    record = scene.world.project_constraints[(scene.principal.principal_id, scene.constraint_id)]
    changed = replace(
        record,
        lifecycle_state=status,
        completion_date=(
            None if completion_date is None else datetime.fromisoformat(completion_date).date()
        ),
        version=record.version + 1,
    )
    mutations = mock.Mock()
    getattr(mutations, operation).return_value = SimpleNamespace(record=changed)
    monkeypatch.setattr(ApplicationService, "_constraint_mutations", lambda _self: mutations)
    apply_result = {
        "run_id": "csyr_12345678",
        "state": "verification_pending",
        "canonical_digest": "c" * 64,
        "item_count": 1,
        "action_counts": {
            "no_op": 0,
            "import_external": 1,
            "export_canonical": 0,
            "merge": 0,
            "conflict": 0,
        },
        "replayed": False,
    }
    calls = 0

    def prepare(*_args: object, **_kwargs: object) -> dict[str, object]:
        nonlocal calls
        calls += 1
        return {
            "replayed": calls > 1,
            "run": {"sync_state": "external_import_pending"},
            "apply_result": {**apply_result, "replayed": True} if calls > 1 else None,
            "items": [
                {
                    "external_row_key": "row-1",
                    "constraint_id": scene.constraint_id,
                    "action": "import_external",
                    "expected_constraint_version": record.version,
                    "field_names": field_names,
                    "external_candidate": {
                        "external_row_key": "row-1",
                        "constraint_id": scene.constraint_id,
                        "constraint_code": record.constraint_code,
                        "category": record.category_id,
                        "description": record.description,
                        "date_identified": None,
                        "status": status.value,
                        "bic": [],
                        "responsible": [],
                        "due_date": None,
                        "reference": None,
                        "current_update": None,
                        "completion_date": completion_date,
                    },
                }
            ],
        }

    monkeypatch.setattr(_ConstraintReads, "prepare_sync_apply", prepare)
    monkeypatch.setattr(
        _ConstraintReads,
        "current_sync_revision",
        lambda *_args: "crev_transport00000001",
        raising=False,
    )
    monkeypatch.setattr(
        _ConstraintReads,
        "complete_sync_apply",
        lambda *_args, **_kwargs: apply_result,
        raising=False,
    )
    service = build_service(scene.world, scene.providers)
    command = ApplyConstraintSync(
        project_id=scene.constraint_project_id,
        target_id="csyt_12345678",
        run_id="csyr_12345678",
        lease_token="a" * 64,
        preview_digest="b" * 64,
        idempotency_key="apply_sync_12345678",
    )
    initial = succeeded(
        run(
            service,
            scene,
            Capability.CONSTRAINT_SYNC_APPLY,
            Purpose.CONSTRAINT_SYNC_AUTHORING,
            command,
        )
    )
    replay = succeeded(
        run(
            service,
            scene,
            Capability.CONSTRAINT_SYNC_APPLY,
            Purpose.CONSTRAINT_SYNC_AUTHORING,
            command,
        )
    )
    assert initial == apply_result
    assert replay == {**apply_result, "replayed": True}
    getattr(mutations, operation).assert_called_once()
    mutations.update.assert_not_called()


def test_sync_apply_rejects_an_orphan_completion_date_selection(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = scene.world.project_constraints[(scene.principal.principal_id, scene.constraint_id)]
    mutations = mock.Mock()
    monkeypatch.setattr(ApplicationService, "_constraint_mutations", lambda _self: mutations)
    monkeypatch.setattr(
        _ConstraintReads,
        "prepare_sync_apply",
        lambda *_args, **_kwargs: {
            "replayed": False,
            "run": {"sync_state": "external_import_pending"},
            "apply_result": None,
            "items": [
                {
                    "external_row_key": "row-1",
                    "constraint_id": scene.constraint_id,
                    "action": "import_external",
                    "expected_constraint_version": record.version,
                    "field_names": ["completion_date"],
                    "external_candidate": {
                        "external_row_key": "row-1",
                        "constraint_id": scene.constraint_id,
                        "constraint_code": record.constraint_code,
                        "category": record.category_id,
                        "description": record.description,
                        "date_identified": None,
                        "status": record.lifecycle_state.value,
                        "bic": [],
                        "responsible": [],
                        "due_date": None,
                        "reference": None,
                        "current_update": None,
                        "completion_date": "2026-09-08",
                    },
                }
            ],
        },
    )
    monkeypatch.setattr(
        _ConstraintReads,
        "complete_sync_apply",
        mock.Mock(side_effect=AssertionError("an invalid plan must not complete")),
        raising=False,
    )
    envelope = run(
        build_service(scene.world, scene.providers),
        scene,
        Capability.CONSTRAINT_SYNC_APPLY,
        Purpose.CONSTRAINT_SYNC_AUTHORING,
        ApplyConstraintSync(
            project_id=scene.constraint_project_id,
            target_id="csyt_12345678",
            run_id="csyr_12345678",
            lease_token="a" * 64,
            preview_digest="b" * 64,
            idempotency_key="apply_sync_12345678",
        ),
    )
    assert envelope.error is not None and envelope.error.code is ErrorCode.CONFLICT
    mutations.update.assert_not_called()
    mutations.transition_active.assert_not_called()
    mutations.close.assert_not_called()


def test_constraint_sync_acknowledge_binds_and_returns_plan_cardinality(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    counts = {
        "no_op": 1,
        "import_external": 0,
        "export_canonical": 0,
        "merge": 0,
        "conflict": 0,
    }
    captured: dict[str, object] = {}

    def acknowledge(*_args: object, **values: object) -> dict[str, object]:
        captured.update(values)
        return {
            "run_id": "csyr_12345678",
            "state": "in_sync",
            "item_count": values["item_count"],
            "action_counts": values["action_counts"],
            "replayed": False,
        }

    monkeypatch.setattr(_ConstraintReads, "acknowledge_sync", acknowledge)
    result = succeeded(
        run(
            build_service(scene.world, scene.providers),
            scene,
            Capability.CONSTRAINT_SYNC_ACKNOWLEDGE,
            Purpose.CONSTRAINT_SYNC_AUTHORING,
            AcknowledgeConstraintSync(
                project_id=scene.constraint_project_id,
                target_id="csyt_12345678",
                run_id="csyr_12345678",
                lease_token="a" * 64,
                canonical_digest="c" * 64,
                item_count=1,
                action_counts=counts,
                provider_version="v1",
                idempotency_key="acknowledge_sync_12345678",
            ),
        )
    )
    assert captured["item_count"] == 1
    assert captured["action_counts"] == counts
    assert result["item_count"] == 1
    assert result["action_counts"] == counts


# ---- capabilities.get ------------------------------------------------------


_GOODNOTES_PULL_CAPABILITIES = frozenset(
    {
        Capability.GOODNOTES_PULL,
        Capability.GOODNOTES_COMPLETE,
        Capability.GOODNOTES_STATUS,
    }
)
#: KLP-WP-03: the Knowledge Assertion plane is off in this world (its switch
#: defaults off and the FAST `World` has no Knowledge repository), so its six
#: names are withheld from the manifest exactly as the pull plane's are.
_KNOWLEDGE_ASSERTION_CAPABILITIES: frozenset[Capability] = KNOWLEDGE_ASSERTION_DATA_NAMES | {
    # KLP-WP-04: the discovery pair is withheld by the same switch.
    Capability.KNOWLEDGE_ASSERTIONS_SUBMIT,
    Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT,
}

_RUN01_UNWIRED_CAPABILITIES: frozenset[Capability] = frozenset(
    # `PC-CM-RUN01-WP07` wired `constraints.create_published`, which was the
    # last declared name without a handler, so this set is empty. It stays a
    # set, and the rules below stay written against it, because that is the
    # shape a future package needs to declare a name ahead of wiring it.
)


def test_capabilities_get_reports_phase_a_pull_contracts_as_not_implemented(
    scene: Scene,
) -> None:
    service = build_service(scene.world, scene.providers)
    result = succeeded(
        run(
            service,
            scene,
            Capability.CAPABILITIES_GET,
            Purpose.STATUS_OBSERVATION,
            GetCapabilities(),
        )
    )
    manifest = result["manifest"]
    assert isinstance(manifest, dict)
    availability = {c["name"]: c["availability"] for c in manifest["capabilities"]}
    assert set(availability) == {c.value for c in Capability}
    assert set(Capability) - set(_HANDLERS) == _RUN01_UNWIRED_CAPABILITIES
    contract_only = (
        _GOODNOTES_PULL_CAPABILITIES
        | _RUN01_UNWIRED_CAPABILITIES
        | _KNOWLEDGE_ASSERTION_CAPABILITIES
        | _LINEAGE_CAPABILITIES
        # Record lineage S4: behind their own default-off sub-switch.
        | _PROGRAM_REPORTING_CAPABILITIES
        # CPM Workbench S5b-2: behind their own default-off switch.
        | _SCHEDULE_CAPABILITIES
        # Schedule Scenarios S6-3: behind the plane switch on top of that one.
        | _SCHEDULE_SCENARIO_CAPABILITIES
        # Reports Modernization WP06 T14: served only with a report content
        # store and the transfer staging, which this world composes neither of.
        | _REPORT_TRANSFER_UPLOAD_CAPABILITIES
        # Files workspace WP5: served only with a workspace root, none here.
        | FILE_WORKSPACE_CAPABILITIES
        # BWFP WP6: behind the default-off publication switch.
        | FILE_PUBLICATION_CAPABILITIES
        # Communications intelligence WP4-S5: behind the default-off read switch.
        | _COMMUNICATIONS_CAPABILITIES
        # P6 XER import S7-4a: behind the default-off P6 switch.
        | _SCHEDULE_P6_CAPABILITIES
        # Project-report reads WP4P-S4: behind the default-off read switch.
        | _PROJECT_REPORTS_CAPABILITIES
    )
    assert {
        Capability(name)
        for name, state in availability.items()
        if state == Availability.NOT_IMPLEMENTED.value
    } == contract_only
    assert all(
        state == Availability.AVAILABLE.value
        for name, state in availability.items()
        if Capability(name) not in contract_only
    )


def test_readiness_stops_reporting_contracts_only_because_the_manifest_is_derived(
    scene: Scene,
) -> None:
    """Readiness follows the wiring, so it cannot be stale in either direction."""
    service = build_service(scene.world, scene.providers)
    result = succeeded(
        run(
            service,
            scene,
            Capability.CAPABILITIES_GET,
            Purpose.SECURITY_VALIDATION,
            GetCapabilities(),
        )
    )
    readiness = result["readiness"]
    assert isinstance(readiness, dict)
    assert readiness["state"] == ReadinessState.DEGRADED.value
    expected_available = (
        set(_HANDLERS)
        - _GOODNOTES_PULL_CAPABILITIES
        - _KNOWLEDGE_ASSERTION_CAPABILITIES
        - _LINEAGE_CAPABILITIES
        # Record lineage S4: behind their own default-off sub-switch.
        - _PROGRAM_REPORTING_CAPABILITIES
        # CPM Workbench S5b-2: behind their own default-off switch.
        - _SCHEDULE_CAPABILITIES
        # Schedule Scenarios S6-3: behind the plane switch on top of that one.
        - _SCHEDULE_SCENARIO_CAPABILITIES
        # Reports Modernization WP06 T14: no content store and no staging here.
        - _REPORT_TRANSFER_UPLOAD_CAPABILITIES
        # Files workspace WP5: no workspace root here.
        - FILE_WORKSPACE_CAPABILITIES
        # BWFP WP6: the publication switch is off here.
        - FILE_PUBLICATION_CAPABILITIES
        # Communications intelligence WP4-S5: the read switch is off here.
        - _COMMUNICATIONS_CAPABILITIES
        # P6 XER import S7-4a: the P6 switch is off here.
        - _SCHEDULE_P6_CAPABILITIES
        # Project-report reads WP4P-S4: the read switch is off here.
        - _PROJECT_REPORTS_CAPABILITIES
    )
    # Reports Modernization WP02 adds `reports.publish`, ungated like `reports.read`;
    # WP03 adds `reports.update`, `.history`, `.archive`, `.delete`, `.restore`, ungated too;
    # WP05b its 4 operator custody names, ungated as the lifecycle writes.
    # WP06: `reports.transfer.read_chunk` is ungated (T14); its 4 uploads are not.
    # Schedule Scenarios S6-3: its 26 names are all gated, so the count holds.
    # Files workspace WP5: its 17 names are all gated on the root, likewise.
    # Communications intelligence WP3b-S4: the review and the reconcile are ungated.
    # Communications intelligence WP4-S5: its 3 reads are gated on the read switch.
    # P6 XER import S7-4a: its 7 names are gated on the P6 switch, so the count holds.
    # Project-report reads WP4P-S4: its 5 reads are gated on the read switch.
    # PREPLOOP WP1: +2, WP-LMR-2: +1, WP-SUS-2: +3, PREPLOOP WP2/WP3: +4 (no switch).
    # PREPLOOP WP4: the 7 `prep.review*` names (no switch).
    # PREPLOOP WP5/WP6: the 6 gap, lesson and trend names (no switch).
    # WP-RMNT-1: the 3 notebook transcription names (no switch).
    assert len(expected_available) == 240  # WP-PDI-3 +8, WP-CITE +1, WP-NIX-2 +2, EIX-2 +2
    assert readiness["implemented_capabilities"] == len(expected_available)
    assert readiness["limitations"]
    assert "Worker-plane health" in readiness["limitations"][-1]
    assert result["worker_planes"] == [
        {
            "plane": "capture",
            "state": "unavailable",
            "backlog": None,
            "dead_lettered": None,
            "last_heartbeat_at": None,
        },
        {
            "plane": "enrollment",
            "state": "unavailable",
            "backlog": None,
            "dead_lettered": None,
            "last_heartbeat_at": None,
        },
    ]


def test_the_manifest_reports_the_media_types_the_extractor_can_actually_read(
    scene: Scene,
) -> None:
    service = build_service(scene.world, scene.providers)
    result = succeeded(
        run(
            service,
            scene,
            Capability.CAPABILITIES_GET,
            Purpose.STATUS_OBSERVATION,
            GetCapabilities(),
        )
    )
    manifest = result["manifest"]
    assert isinstance(manifest, dict)
    types = {c["media_type"]: c["availability"] for c in manifest["content_types"]}
    assert types[MARKDOWN] == Availability.AVAILABLE.value
    assert types[PLAIN] == Availability.AVAILABLE.value
    assert types[PDF] == Availability.DECISION_GATED.value


# ---- sources.list ----------------------------------------------------------


def test_sources_list_returns_the_providers_own_children(scene: Scene) -> None:
    service = build_service(scene.world, scene.providers)
    result = succeeded(
        run(
            service,
            scene,
            Capability.SOURCES_LIST,
            Purpose.SOURCE_INSPECTION,
            ListSources(source_id=scene.source.source_id),
        )
    )
    objects = result["objects"]
    assert isinstance(objects, list)
    assert len(objects) == 4
    assert "list_children" in scene.provider.calls
    identifiers = {entry["source_object_id"] for entry in objects}
    assert scene.markdown.source_object_id in identifiers


def test_a_listing_discloses_no_path_host_or_locator(scene: Scene, fixture_root: Path) -> None:
    """A media type contains a slash; a locator would contain the fixture root.

    The tokens checked are the ones that only a locator could supply — the
    resolved root, each entry's own name, and its extension — rather than any
    character that happens to appear in `text/markdown`.
    """
    service = build_service(scene.world, scene.providers)
    envelope = run(
        service,
        scene,
        Capability.SOURCES_LIST,
        Purpose.SOURCE_INSPECTION,
        ListSources(source_id=scene.source.source_id),
    )
    rendered = envelope.to_canonical_json()
    tokens = [str(fixture_root), fixture_root.name, "notes", "list.txt", "statement", "folder"]
    for token in tokens:
        assert token not in rendered, f"a listing disclosed {token!r}"


def test_a_listing_stops_at_the_page_size_and_says_so(scene: Scene) -> None:
    service = build_service(scene.world, scene.providers)
    envelope = run(
        service,
        scene,
        Capability.SOURCES_LIST,
        Purpose.SOURCE_INSPECTION,
        ListSources(source_id=scene.source.source_id, page_size=2),
    )
    result = succeeded(envelope)
    objects = result["objects"]
    assert isinstance(objects, list)
    assert len(objects) == 2
    assert envelope.disclosure is not None
    assert envelope.disclosure.truncation.is_truncated
    assert envelope.disclosure.truncation.reason == "page_size_reached"
    assert envelope.disclosure.partial_result
    assert Limitation.LISTING_HAS_NO_CONTINUATION.value in envelope.disclosure.limitations


# ---- sources.metadata ------------------------------------------------------


def test_sources_metadata_lists_no_mutating_operation(scene: Scene) -> None:
    service = build_service(scene.world, scene.providers)
    result = succeeded(
        run(
            service,
            scene,
            Capability.SOURCES_METADATA,
            Purpose.SOURCE_INSPECTION,
            GetSourceMetadata(
                source_id=scene.source.source_id,
                source_object_id=scene.markdown.source_object_id,
            ),
        )
    )
    assert result["media_type"] == MARKDOWN
    assert result["supported_operations"] == ["metadata", "fetch"]
    for forbidden in ("write", "delete", "rename", "move", "upload"):
        assert forbidden not in str(result["supported_operations"])


def test_sources_metadata_reports_what_has_happened_to_the_object(scene: Scene) -> None:
    scene.world.record_outcome(
        enrollment_id=scene.enrollment.enrollment_id,
        source_object_id=scene.markdown.source_object_id,
        status=ExtractionStatus.QUARANTINED,
    )
    service = build_service(scene.world, scene.providers)
    result = succeeded(
        run(
            service,
            scene,
            Capability.SOURCES_METADATA,
            Purpose.SOURCE_INSPECTION,
            GetSourceMetadata(
                source_id=scene.source.source_id,
                source_object_id=scene.markdown.source_object_id,
            ),
        )
    )
    assert result["status"] == SourceStatusState.QUARANTINED.value


# ---- sources.fetch ---------------------------------------------------------


def test_sources_fetch_returns_the_decoded_text(scene: Scene) -> None:
    service = build_service(scene.world, scene.providers)
    result = succeeded(
        run(
            service,
            scene,
            Capability.SOURCES_FETCH,
            Purpose.CONTENT_EXTRACTION,
            FetchSource(
                source_id=scene.source.source_id,
                source_object_id=scene.markdown.source_object_id,
            ),
        )
    )
    assert result["representation"] == Representation.NORMALIZED_TEXT.value
    assert "Quarterly revenue review" in str(result["text"])
    assert scene.provider.calls == ["metadata", "fetch"]


def test_sources_fetch_returns_raw_bytes_when_asked_for_them(scene: Scene) -> None:
    service = build_service(scene.world, scene.providers)
    result = succeeded(
        run(
            service,
            scene,
            Capability.SOURCES_FETCH,
            Purpose.SOURCE_INSPECTION,
            FetchSource(
                source_id=scene.source.source_id,
                source_object_id=scene.plain.source_object_id,
                representation=Representation.RAW_BYTES,
            ),
        )
    )
    assert result["representation"] == Representation.RAW_BYTES.value
    assert isinstance(result["content_base64"], str)
    assert result["byte_count"] == scene.plain.size_bytes


def test_a_pdf_is_reported_unsupported_rather_than_returned_as_empty_text(
    scene: Scene,
) -> None:
    """`P00-OD-003` is open, so a PDF is refused explicitly and never coerced."""
    service = build_service(scene.world, scene.providers)
    envelope = run(
        service,
        scene,
        Capability.SOURCES_FETCH,
        Purpose.CONTENT_EXTRACTION,
        FetchSource(
            source_id=scene.source.source_id,
            source_object_id=scene.pdf.source_object_id,
        ),
    )
    assert envelope.result is None
    assert envelope.error is not None
    assert envelope.error.code is ErrorCode.UNSUPPORTED


# ---- sources.status --------------------------------------------------------


def test_sources_status_answers_for_a_source(scene: Scene) -> None:
    service = build_service(scene.world, scene.providers)
    result = succeeded(
        run(
            service,
            scene,
            Capability.SOURCES_STATUS,
            Purpose.STATUS_OBSERVATION,
            GetSourceStatus(source_id=scene.source.source_id),
        )
    )
    assert result == {"subject": "source", "state": SourceStatusState.CONFIGURED.value}


def test_sources_status_derives_an_enrollments_state_from_its_coverage(
    scene: Scene,
) -> None:
    for object_id in scene.enrollment.scope.object_ids:
        scene.world.record_outcome(
            enrollment_id=scene.enrollment.enrollment_id,
            source_object_id=object_id,
            status=ExtractionStatus.EXTRACTED,
        )
    service = build_service(scene.world, scene.providers)
    result = succeeded(
        run(
            service,
            scene,
            Capability.SOURCES_STATUS,
            Purpose.STATUS_OBSERVATION,
            GetSourceStatus(enrollment_id=scene.enrollment.enrollment_id),
        )
    )
    assert result["state"] == SourceStatusState.COMPLETE_FOR_SCOPE.value


def test_sources_status_answers_for_an_operation(scene: Scene) -> None:
    operation_id = issue_identifier(IdKind.OPERATION)
    scene.world.jobs[operation_id] = (
        scene.enrollment.enrollment_id,
        SourceStatusState.RUNNING,
    )
    service = build_service(scene.world, scene.providers)
    result = succeeded(
        run(
            service,
            scene,
            Capability.SOURCES_STATUS,
            Purpose.STATUS_OBSERVATION,
            GetSourceStatus(operation_id=operation_id),
        )
    )
    assert result == {"subject": "operation", "state": SourceStatusState.RUNNING.value}


def test_sources_status_answers_for_an_object(scene: Scene) -> None:
    scene.world.record_outcome(
        enrollment_id=scene.enrollment.enrollment_id,
        source_object_id=scene.pdf.source_object_id,
        status=ExtractionStatus.UNSUPPORTED,
    )
    service = build_service(scene.world, scene.providers)
    result = succeeded(
        run(
            service,
            scene,
            Capability.SOURCES_STATUS,
            Purpose.STATUS_OBSERVATION,
            GetSourceStatus(source_object_id=scene.pdf.source_object_id),
        )
    )
    assert result == {"subject": "object", "state": SourceStatusState.UNSUPPORTED.value}


# ---- sources.enroll --------------------------------------------------------


def enrollment_command(scene: Scene, key: str) -> EnrollSource:
    return EnrollSource(
        source_id=scene.source.source_id,
        media_types=(MARKDOWN,),
        idempotency_key=key,
        object_ids=(scene.markdown.source_object_id,),
    )


def test_sources_enroll_persists_a_grant_and_queues_exactly_one_operation(
    scene: Scene,
) -> None:
    service = build_service(scene.world, scene.providers)
    result = succeeded(
        run(
            service,
            scene,
            Capability.SOURCES_ENROLL,
            Purpose.BOUNDED_ENROLLMENT,
            enrollment_command(scene, "enroll-key-0001"),
        )
    )
    assert result["created"] is True
    assert isinstance(result["operation_id"], str)
    assert len(scene.world.jobs) == 1
    assert any(e.enrollment_id == result["enrollment_id"] for e in scene.world.enrollments)


def test_an_enrollment_retry_returns_the_same_grant_and_queues_nothing_more(
    scene: Scene,
) -> None:
    service = build_service(scene.world, scene.providers)
    first = succeeded(
        run(
            service,
            scene,
            Capability.SOURCES_ENROLL,
            Purpose.BOUNDED_ENROLLMENT,
            enrollment_command(scene, "enroll-key-0002"),
        )
    )
    second = succeeded(
        run(
            service,
            scene,
            Capability.SOURCES_ENROLL,
            Purpose.BOUNDED_ENROLLMENT,
            enrollment_command(scene, "enroll-key-0002"),
        )
    )
    assert second["enrollment_id"] == first["enrollment_id"]
    assert second["created"] is False
    assert second["operation_id"] is None
    assert len(scene.world.jobs) == 1


def test_a_reused_key_with_a_different_request_is_a_conflict(scene: Scene) -> None:
    service = build_service(scene.world, scene.providers)
    run(
        service,
        scene,
        Capability.SOURCES_ENROLL,
        Purpose.BOUNDED_ENROLLMENT,
        enrollment_command(scene, "enroll-key-0003"),
    )
    envelope = run(
        service,
        scene,
        Capability.SOURCES_ENROLL,
        Purpose.BOUNDED_ENROLLMENT,
        EnrollSource(
            source_id=scene.source.source_id,
            media_types=(PLAIN,),
            idempotency_key="enroll-key-0003",
            object_ids=(scene.plain.source_object_id,),
        ),
    )
    assert envelope.error is not None
    assert envelope.error.code is ErrorCode.CONFLICT


def test_an_enrollment_deeper_than_the_configured_ceiling_is_refused(
    scene: Scene,
) -> None:
    service = build_service(scene.world, scene.providers)
    envelope = run(
        service,
        scene,
        Capability.SOURCES_ENROLL,
        Purpose.BOUNDED_ENROLLMENT,
        EnrollSource(
            source_id=scene.source.source_id,
            media_types=(MARKDOWN,),
            idempotency_key="enroll-key-0004",
            root_object_id=scene.folder.source_object_id,
            depth=3,
        ),
    )
    assert envelope.error is not None
    assert envelope.error.code is ErrorCode.INVALID_REQUEST
    assert "max_enrollment_depth" in envelope.error.safe_details


# ---- knowledge.search ------------------------------------------------------


def test_knowledge_search_returns_the_page_and_the_disclosure_the_index_produced(
    scene: Scene,
) -> None:
    outcome = staged_search(scene)
    scene.world.searches[scene.enrollment.enrollment_id] = outcome
    service = build_service(scene.world, scene.providers)
    envelope = run(
        service,
        scene,
        Capability.KNOWLEDGE_SEARCH,
        Purpose.KNOWLEDGE_SEARCH,
        SearchKnowledge(enrollment_id=scene.enrollment.enrollment_id, query="revenue"),
    )
    result = succeeded(envelope)
    matches = result["matches"]
    assert isinstance(matches, list)
    assert matches[0]["knowledge_id"] == outcome.matches[0].knowledge_id
    assert envelope.disclosure == outcome.disclosure


def test_a_query_with_no_terms_is_an_invalid_request_and_not_an_empty_result(
    scene: Scene,
) -> None:
    scene.world.searches[scene.enrollment.enrollment_id] = staged_search(scene)
    service = build_service(scene.world, scene.providers)
    envelope = run(
        service,
        scene,
        Capability.KNOWLEDGE_SEARCH,
        Purpose.KNOWLEDGE_SEARCH,
        SearchKnowledge(enrollment_id=scene.enrollment.enrollment_id, query="   "),
    )
    assert envelope.result is None
    assert envelope.error is not None
    assert envelope.error.code is ErrorCode.INVALID_REQUEST


# ---- knowledge.read --------------------------------------------------------


def staged_record(
    scene: Scene, text: str = "Quarterly revenue review.", *, is_truncated: bool = False
) -> KnowledgeRecord:
    record = KnowledgeRecord(
        knowledge_id=issue_identifier(IdKind.KNOWLEDGE),
        enrollment_id=scene.enrollment.enrollment_id,
        media_type=MARKDOWN,
        text=text,
        is_truncated=is_truncated,
        provenance=Provenance(
            source_id=scene.source.source_id,
            source_object_id=scene.markdown.source_object_id,
            version_id=scene.markdown.version_id,
            extractor="my_pa.text",
            extractor_version="1",
            observed_at=datetime(2026, 8, 1, tzinfo=UTC),
            processed_at=datetime(2026, 8, 1, 1, tzinfo=UTC),
        ),
    )
    scene.world.records[(scene.enrollment.enrollment_id, record.knowledge_id)] = record
    return record


@pytest.mark.parametrize("stored_truncated", [False, True])
def test_knowledge_read_returns_the_record_and_its_mandatory_provenance(
    scene: Scene, stored_truncated: bool
) -> None:
    """Every provenance field the answer publishes, against a value staged here.

    `extractor` and `extractor_version` are asserted against the literals
    `staged_record` writes, not against `record.provenance.extractor` — an
    assertion whose expected value is read back out of the object under test
    passes whatever that object holds, which is the shape the end-to-end
    slice carried until this package.

    `stored_truncated` is parametrized because `False` alone proves nothing:
    the read path spells this field `record.is_truncated or cut`, so a `False`
    row and a code path that dropped the stored flag entirely give the same
    answer. The `True` row is the one that measures it, and it is bounded by
    nothing — no page size is narrowed here — so `cut` is `False` and only the
    stored flag can carry it through.
    """
    record = staged_record(scene, is_truncated=stored_truncated)
    service = build_service(scene.world, scene.providers)
    envelope = run(
        service,
        scene,
        Capability.KNOWLEDGE_READ,
        Purpose.KNOWLEDGE_READ,
        ReadKnowledge(
            knowledge_id=record.knowledge_id, enrollment_id=scene.enrollment.enrollment_id
        ),
    )
    result = succeeded(envelope)
    assert result["text"] == record.text
    assert result["is_truncated"] is stored_truncated
    provenance = result["provenance"]
    assert isinstance(provenance, dict)
    assert provenance["source_id"] == scene.source.source_id
    assert provenance["version_id"] == scene.markdown.version_id
    assert provenance["trust_level"] == TrustLevel.SOURCE_BOUND_DERIVED.value
    assert provenance["extractor"] == "my_pa.text"
    assert provenance["extractor_version"] == "1"
    assert provenance["observed_at"] == "2026-08-01T00:00:00.000Z"


def test_a_bounded_read_truncates_truthfully(scene: Scene) -> None:
    record = staged_record(scene, text="a" * 100)
    service = build_service(scene.world, scene.providers)
    envelope = run(
        service,
        scene,
        Capability.KNOWLEDGE_READ,
        Purpose.KNOWLEDGE_READ,
        ReadKnowledge(
            knowledge_id=record.knowledge_id,
            enrollment_id=scene.enrollment.enrollment_id,
            max_characters=10,
        ),
    )
    result = succeeded(envelope)
    assert result["text"] == "a" * 10
    assert result["character_count"] == 100
    assert envelope.disclosure is not None
    assert envelope.disclosure.truncation.is_truncated
    assert envelope.disclosure.partial_result
    assert Limitation.TEXT_TRUNCATED_TO_REQUESTED_MAXIMUM.value in envelope.disclosure.limitations


def test_a_metadata_only_read_returns_no_text(scene: Scene) -> None:
    record = staged_record(scene)
    service = build_service(scene.world, scene.providers)
    result = succeeded(
        run(
            service,
            scene,
            Capability.KNOWLEDGE_READ,
            Purpose.KNOWLEDGE_READ,
            ReadKnowledge(
                knowledge_id=record.knowledge_id,
                enrollment_id=scene.enrollment.enrollment_id,
                metadata_only=True,
            ),
        )
    )
    assert "text" not in result
    assert result["character_count"] == len(record.text)


def test_a_record_outside_the_stated_grant_is_not_found(scene: Scene) -> None:
    """The same answer as a record that does not exist, as section 10 requires."""
    record = staged_record(scene)
    other = scene.world.add_enrollment(
        source_id=scene.source.source_id,
        principal_id=scene.principal.principal_id,
        object_ids=(scene.plain.source_object_id,),
        accepted_at=datetime(2026, 8, 3, tzinfo=UTC),
    )
    service = build_service(scene.world, scene.providers)
    envelope = run(
        service,
        scene,
        Capability.KNOWLEDGE_READ,
        Purpose.KNOWLEDGE_READ,
        ReadKnowledge(knowledge_id=record.knowledge_id, enrollment_id=other.enrollment_id),
    )
    assert envelope.error is not None
    assert envelope.error.code is ErrorCode.NOT_FOUND


# ---- disclosure is assembled from real coverage ----------------------------


def test_changing_the_recorded_coverage_changes_the_disclosed_envelope(
    scene: Scene,
) -> None:
    """Criterion 4: the envelope follows the outcomes, not a constant."""
    service = build_service(scene.world, scene.providers)
    command = ListSources(source_id=scene.source.source_id)

    before = run(service, scene, Capability.SOURCES_LIST, Purpose.SOURCE_INSPECTION, command)
    assert before.disclosure is not None
    assert before.disclosure.coverage.processed == 0
    assert before.disclosure.coverage.state is CoverageState.ELIGIBLE
    assert Limitation.NO_EXTRACTED_TEXT_IN_SCOPE.value in before.disclosure.limitations

    for object_id in scene.enrollment.scope.object_ids:
        scene.world.record_outcome(
            enrollment_id=scene.enrollment.enrollment_id,
            source_object_id=object_id,
            status=ExtractionStatus.EXTRACTED,
        )

    after = run(service, scene, Capability.SOURCES_LIST, Purpose.SOURCE_INSPECTION, command)
    assert after.disclosure is not None
    assert after.disclosure.coverage.processed == 4
    assert after.disclosure.coverage.state is CoverageState.PROCESSED
    assert Limitation.NO_EXTRACTED_TEXT_IN_SCOPE.value not in after.disclosure.limitations


def test_a_recorded_limitation_reaches_the_envelope(scene: Scene) -> None:
    limitation = AggregateLimitation(
        reason=LimitationReason.OBJECTS_OMITTED_CONTAINMENT_UNPROVEN, affected_count=3
    )
    scene.world.limitations[scene.enrollment.enrollment_id] = (limitation,)
    service = build_service(scene.world, scene.providers)
    envelope = run(
        service,
        scene,
        Capability.SOURCES_LIST,
        Purpose.SOURCE_INSPECTION,
        ListSources(source_id=scene.source.source_id),
    )
    assert envelope.disclosure is not None
    assert limitation.disclosure in envelope.disclosure.limitations


# ---- sources.enroll: enumeration at acceptance -----------------------------


class Grove:
    """A three-level tree, one source over it, and a grant that reaches it.

    The provider is opened over `tmp_path` itself so that the directory below it
    is a *child* and therefore has an identifier a request can name as its root.
    `SourceProvider` speaks only in `obj_…` and has no "identify the root" call,
    so a root selector can only ever name something a listing disclosed — which
    is the real constraint an operator works under, not a test convenience.

    The shape, and every enumeration assertion below is decidable by reading it:

        tree/  a.md  b.txt  deep/
        tree/deep/  c.md  deeper/
        tree/deep/deeper/  d.md

    Two files at level one, one more at level two, one more at level three, and a
    container at every level to prove containers are descended and not counted.

    `bootstrap` is an enrollment over the same source naming one object, and it
    exists only so policy resolves the request's scope to a source the principal
    holds a grant over. It is not the enrollment any test asserts about.
    """

    def __init__(self, world: World, tmp_path: Path) -> None:
        tree = tmp_path / "tree"
        tree.mkdir()
        (tree / "a.md").write_bytes(b"# A\n\nfirst level\n")
        (tree / "b.txt").write_bytes(b"first level, plain\n")
        deep = tree / "deep"
        deep.mkdir()
        (deep / "c.md").write_bytes(b"# C\n\nsecond level\n")
        deeper = deep / "deeper"
        deeper.mkdir()
        (deeper / "d.md").write_bytes(b"# D\n\nthird level\n")

        self.world = world
        self.principal = operator()
        self.source = world.add_source()
        self.provider = build_provider(tmp_path, self.source.source_id)
        self.root = next(iter(self.provider.list_children()))
        assert self.root.kind is ObjectKind.CONTAINER
        self.bootstrap = world.add_enrollment(
            source_id=self.source.source_id,
            principal_id=self.principal.principal_id,
            object_ids=(self.root.source_object_id,),
        )
        self.providers = FakeProviders({self.source.source_id: self.provider})
        self.provider.calls.clear()

    def enroll(
        self,
        service: ApplicationService,
        *,
        key: str,
        depth: int = 0,
        max_items: int | None = None,
    ) -> ResponseEnvelope:
        return service.invoke(
            metadata_for(Capability.SOURCES_ENROLL, Purpose.BOUNDED_ENROLLMENT, self.principal),
            EnrollSource(
                source_id=self.source.source_id,
                media_types=(MARKDOWN, PLAIN),
                idempotency_key=key,
                root_object_id=self.root.source_object_id,
                depth=depth,
                max_items=max_items,
            ),
            principal=self.principal,
        )


def deep_limits(depth: int) -> EffectiveLimits:
    """The default limits with the enrollment-depth ceiling raised to `depth`.

    `DEFAULT_LIMITS` puts it at zero, which is the product default and what
    `docs/specs` section 9.6 asks for; a test about the walk has to be allowed to
    ask for one.
    """
    return EffectiveLimits(
        max_page_size=DEFAULT_LIMITS.max_page_size,
        default_page_size=DEFAULT_LIMITS.default_page_size,
        max_fetch_bytes=DEFAULT_LIMITS.max_fetch_bytes,
        max_enrollment_depth=depth,
    )


def test_enrolling_a_root_records_the_object_set_the_walk_found(
    world: World, tmp_path: Path
) -> None:
    """Criterion 1 at this layer: the grant carries a measured scope, not a promise.

    At depth zero the walk is one `list_children` call and the answer is the two
    files at the first level — `deep/` is a container and holds no content to be
    eligible for, so it is descended past rather than counted.

    Both halves are asserted because either alone is satisfiable by an accident:
    the recorded set says what was stored, and the disclosed `eligible` says the
    coverage read that same set. A denominator of two beside a stored set of two
    is the property; a non-empty result on both sides is what makes the zero that
    a mismatched identifier produces visible.
    """
    grove = Grove(world, tmp_path)
    service = build_service(world, grove.providers)
    envelope = grove.enroll(service, key="grove-depth-zero")

    result = succeeded(envelope)
    enrollment_id = str(result["enrollment_id"])
    assert result["created"] is True
    assert world.scopes[enrollment_id] == (
        *(
            o.source_object_id
            for o in grove.provider.list_children(grove.root.source_object_id)
            if o.kind is ObjectKind.FILE
        ),
    )
    assert len(world.scopes[enrollment_id]) == 2
    assert envelope.disclosure is not None
    assert envelope.disclosure.coverage.eligible == 2


def test_enumeration_walks_exactly_depth_plus_one_levels(world: World, tmp_path: Path) -> None:
    """Depth is levels of listing, and the level count is `depth + 1`.

    `domain.source.enrollment` fixes depth zero as "the named root itself and its
    immediate children — never a walk", so zero is one listing. Each further
    level adds exactly the files one directory deeper: two, then three, then
    four, against the tree `Grove` documents.

    Written as three enrollments over one tree rather than as three trees,
    because the fixture is then the constant and the depth is the only variable.
    Changing `depth + 1` to `depth` in `_enumerate` leaves the depth-one case
    reporting two objects instead of three.
    """
    grove = Grove(world, tmp_path)
    found: dict[int, int] = {}
    for depth in (0, 1, 2):
        service = build_service(world, grove.providers, deep_limits(depth))
        result = succeeded(grove.enroll(service, key=f"grove-depth-{depth}", depth=depth))
        found[depth] = len(world.scopes[str(result["enrollment_id"])])

    assert found == {0: 2, 1: 3, 2: 4}


def test_enumeration_refuses_a_scope_larger_than_max_items(world: World, tmp_path: Path) -> None:
    """The ceiling stops the walk, and the refusal takes the enrollment with it.

    `max_items` is the enrollment's own ceiling and `_enumerate` restates none of
    its own: the walk stops at `max_items + 1` objects and refuses. The refusal
    raises out of the transaction, so `accept_enrollment` rolls back and the
    over-large enrollment does not exist rather than existing over a scope
    silently truncated to fit — which is the laundering `docs/specs` section 12
    forbids.

    The control is in the same test and is what makes the refusal about the
    ceiling: one more item of headroom over the identical tree accepts, and
    stores both objects.
    """
    grove = Grove(world, tmp_path)
    service = build_service(world, grove.providers)

    refused = grove.enroll(service, key="grove-over-ceiling", max_items=1)
    assert refused.error is not None
    assert refused.error.code is ErrorCode.INVALID_REQUEST
    assert "max_items" in refused.error.safe_details
    assert world.jobs == {}

    allowed = grove.enroll(service, key="grove-at-ceiling", max_items=2)
    result = succeeded(allowed)
    assert len(world.scopes[str(result["enrollment_id"])]) == 2


def test_a_root_that_encloses_no_extractable_object_is_refused(
    world: World, tmp_path: Path
) -> None:
    """An enrollment nobody can enumerate is never accepted.

    The whole argument for enumerating at acceptance rests on this: there is no
    instant at which a stored enrollment has an unmeasured denominator, because
    the empty enumeration refuses and its refusal rolls `accept_enrollment` back
    with it. `invalid_request` rather than `internal_error` — the operator named
    a root that holds nothing, which is a fact about the request.

    The control is the sibling call in the same test over the same tree: the
    non-empty root accepts, so the refusal is about what was under the root and
    not about the machinery failing to see anything at all.
    """
    grove = Grove(world, tmp_path)
    empty = tmp_path / "tree" / "empty"
    empty.mkdir()
    service = build_service(world, grove.providers, deep_limits(1))
    hollow = next(
        child
        for child in grove.provider.list_children(grove.root.source_object_id)
        if child.kind is ObjectKind.CONTAINER
        and child.source_object_id != grove.root.source_object_id
        and not tuple(grove.provider.list_children(child.source_object_id))
    )

    refused = service.invoke(
        metadata_for(Capability.SOURCES_ENROLL, Purpose.BOUNDED_ENROLLMENT, grove.principal),
        EnrollSource(
            source_id=grove.source.source_id,
            media_types=(MARKDOWN,),
            idempotency_key="grove-hollow-root",
            root_object_id=hollow.source_object_id,
        ),
        principal=grove.principal,
    )
    assert refused.error is not None
    assert refused.error.code is ErrorCode.INVALID_REQUEST
    assert world.jobs == {}
    assert world.rollbacks == 1

    accepted = succeeded(grove.enroll(service, key="grove-hollow-control"))
    assert len(world.scopes[str(accepted["enrollment_id"])]) == 2


def test_an_enroll_over_a_source_with_no_provider_stores_nothing(
    world: World, tmp_path: Path
) -> None:
    """No adapter means no enumeration, and no enumeration means no grant.

    `unavailable` rather than `not_found`: the source row exists and the operator
    can see it in `sources.list`, so reporting it absent would describe a wiring
    gap as a fact about the corpus. What matters beyond the code is that nothing
    is left behind — the acceptance had already run inside the transaction when
    the lookup failed, and the rollback is what makes that not a stored
    enrollment with no measured scope.

    What this tier can prove is that the transaction ended by exception, which is
    `World.rollbacks`; that no work was queued and no scope was recorded; and
    that the same request against a lookup which *does* serve the source does all
    three. What it cannot prove is that the acceptance row itself vanished —
    `FakeUnitOfWork` counts how the block ended and undoes nothing, the same
    limitation `_Audit` carries — and that claim belongs to the `database` tier,
    against a server that can actually roll one back.
    """
    grove = Grove(world, tmp_path)
    service = build_service(world, FakeProviders({}))
    refused = grove.enroll(service, key="grove-no-provider")

    assert refused.error is not None
    assert refused.error.code is ErrorCode.UNAVAILABLE
    assert world.rollbacks == 1
    assert world.jobs == {}
    # No enumerated set for anything but the bootstrap grant, which is what
    # "no measured scope was stored" looks like from here.
    assert set(world.scopes) == {grove.bootstrap.enrollment_id}

    served = build_service(world, grove.providers)
    result = succeeded(grove.enroll(service=served, key="grove-provider-control"))
    assert len(world.jobs) == 1
    assert len(world.scopes[str(result["enrollment_id"])]) == 2


def test_a_retried_enroll_re_enumerates_nothing(world: World, tmp_path: Path) -> None:
    """Criterion 4: the retry makes no provider call at all.

    `record_scope` and `enqueue` are both gated on `acceptance.created`, so the
    same idempotency key carrying the same normalized request enumerates nothing
    and queues nothing. **The assertion is on the provider's call log and not on
    the row count**, and that is the point of the test rather than a stylistic
    choice: `record_scope` inserts under a primary key, so the stored set is
    identical whether the walk ran again or not, and a row-count assertion would
    pass with the gate removed.

    The first call's log is the control: it is non-empty, so an empty second log
    means "did not walk" rather than "the log was never written".
    """
    grove = Grove(world, tmp_path)
    service = build_service(world, grove.providers)

    first = succeeded(grove.enroll(service, key="grove-retry"))
    walked = [call for call in grove.provider.calls if call == "list_children"]
    grove.provider.calls.clear()

    second = succeeded(grove.enroll(service, key="grove-retry"))

    assert walked == ["list_children"]
    assert grove.provider.calls == []
    assert second["created"] is False
    assert second["operation_id"] is None
    assert second["enrollment_id"] == first["enrollment_id"]
    assert len(world.scopes[str(first["enrollment_id"])]) == 2
    assert len(world.jobs) == 1


def test_a_root_selector_reports_the_measured_total_and_neither_removed_token(
    world: World, tmp_path: Path
) -> None:
    """Criterion 3 at this layer, in the place a clamp test used to stand.

    `test_a_root_selector_never_claims_whole_scope_coverage` asserted the
    opposite of this until WP-4B3: with no persisted object set a root selector
    had no denominator, so the state was held at `partially_processed` and two
    tokens said why. The enumerated set is that denominator, so the state is now
    the counts' own and the tokens are gone from the vocabulary.

    One of two enumerated objects is extracted, so the honest reading is
    `partially_processed` over `eligible == 2` — a number neither outcome count
    produces, which is what makes this an assertion about the stored set.
    """
    grove = Grove(world, tmp_path)
    service = build_service(world, grove.providers)
    enrolled = succeeded(grove.enroll(service, key="grove-disclosure"))
    enrollment_id = str(enrolled["enrollment_id"])
    world.record_outcome(
        enrollment_id=enrollment_id,
        source_object_id=world.scopes[enrollment_id][0],
        status=ExtractionStatus.EXTRACTED,
    )

    envelope = service.invoke(
        metadata_for(Capability.SOURCES_STATUS, Purpose.STATUS_OBSERVATION, grove.principal),
        GetSourceStatus(enrollment_id=enrollment_id),
        principal=grove.principal,
    )
    disclosure = envelope.disclosure
    assert envelope.error is None, envelope.error
    assert disclosure is not None
    assert disclosure.coverage.eligible == 2
    assert disclosure.coverage.processed == 1
    assert disclosure.coverage.state is CoverageState.PARTIALLY_PROCESSED
    assert "eligible_total_not_persisted" not in disclosure.limitations
    assert "scope_is_source_wide_not_root_bounded" not in disclosure.limitations
    assert Limitation.SCOPE_NOT_FULLY_EXTRACTED.value in disclosure.limitations


# ---- D-24: the published limit is the enforced limit -----------------------


def published_limits(service: ApplicationService, scene: Scene) -> dict[str, int]:
    result = succeeded(
        run(
            service,
            scene,
            Capability.CAPABILITIES_GET,
            Purpose.STATUS_OBSERVATION,
            GetCapabilities(),
        )
    )
    manifest = result["manifest"]
    assert isinstance(manifest, dict)
    limits = manifest["limits"]
    assert isinstance(limits, dict)
    return limits


def test_changing_the_configured_fetch_ceiling_moves_the_published_and_enforced_bound(
    scene: Scene,
) -> None:
    narrow = EffectiveLimits(
        max_page_size=DEFAULT_LIMITS.max_page_size,
        default_page_size=DEFAULT_LIMITS.default_page_size,
        max_fetch_bytes=8,
        max_enrollment_depth=DEFAULT_LIMITS.max_enrollment_depth,
    )
    service = build_service(scene.world, scene.providers, narrow)
    assert published_limits(service, scene)["max_fetch_bytes"] == 8

    result = succeeded(
        run(
            service,
            scene,
            Capability.SOURCES_FETCH,
            Purpose.SOURCE_INSPECTION,
            FetchSource(
                source_id=scene.source.source_id,
                source_object_id=scene.plain.source_object_id,
                representation=Representation.RAW_BYTES,
            ),
        )
    )
    assert result["byte_count"] == 8
    assert result["is_truncated"] is True


def test_changing_the_configured_page_size_moves_the_published_and_enforced_bound(
    scene: Scene,
) -> None:
    narrow = EffectiveLimits(
        max_page_size=1,
        default_page_size=1,
        max_fetch_bytes=DEFAULT_LIMITS.max_fetch_bytes,
        max_enrollment_depth=DEFAULT_LIMITS.max_enrollment_depth,
    )
    service = build_service(scene.world, scene.providers, narrow)
    assert published_limits(service, scene)["max_page_size"] == 1

    envelope = run(
        service,
        scene,
        Capability.SOURCES_LIST,
        Purpose.SOURCE_INSPECTION,
        ListSources(source_id=scene.source.source_id, page_size=50),
    )
    result = succeeded(envelope)
    objects = result["objects"]
    assert isinstance(objects, list)
    assert len(objects) == 1
    assert envelope.disclosure is not None
    assert envelope.disclosure.truncation.is_truncated


def test_a_configured_page_size_cannot_exceed_the_bound_search_enforces(
    scene: Scene,
) -> None:
    """The published number is the enforced one even where the domain is stricter."""
    wide = EffectiveLimits(
        max_page_size=1000,
        default_page_size=1000,
        max_fetch_bytes=DEFAULT_LIMITS.max_fetch_bytes,
        max_enrollment_depth=DEFAULT_LIMITS.max_enrollment_depth,
    )
    service = build_service(scene.world, scene.providers, wide)
    limits = published_limits(service, scene)
    assert limits["max_page_size"] == 100
    assert limits["default_page_size"] == 100


def test_context_prepare_returns_empty_evidence_without_an_enrollment(scene: Scene) -> None:
    """No staged search: knowledge is unavailable rather than a complete no-match."""
    service = build_service(scene.world, scene.providers)
    result = succeeded(
        run(
            service,
            scene,
            Capability.CONTEXT_PREPARE,
            Purpose.CONTEXT_PREPARATION,
            PrepareContext(query="quarterly"),
        )
    )
    assert result["evidence"] == []
    assert result["total_items"] == 0
    assert result["instruction_authority"] is False
    assert "quarterly" not in result["query_fingerprint"]
    assert "planes_not_searched" not in result["limitations"]
    knowledge = next(row for row in result["coverage"] if row["plane"] == "knowledge")
    assert knowledge["state"] == "unavailable"


def test_context_feedback_records_a_pin(scene: Scene) -> None:
    """`context.feedback` writes a preference and does not invent a fact."""
    target_id = issue_identifier(IdKind.PROJECT)
    result = succeeded(
        run(
            build_service(scene.world, scene.providers),
            scene,
            Capability.CONTEXT_FEEDBACK,
            Purpose.CONTEXT_PREFERENCE,
            RecordContextFeedback(
                action=ContextPreferenceAction.PIN,
                target_id=target_id,
                idempotency_key="capability-feedback-0001",
            ),
        )
    )
    assert result["accepted"] is True
    assert result["action"] == "pin"
    assert result["target_id"] == target_id
    assert result["current"][0]["action"] == "pin"


def test_goodnotes_work_returns_the_staged_digest(scene: Scene) -> None:
    work = staged_goodnotes_work(scene)
    result = succeeded(
        run(
            build_service(scene.world, scene.providers),
            scene,
            Capability.GOODNOTES_WORK,
            Purpose.GOODNOTES_WORK,
            GetGoodNotesWork(run_id=work.run_id, page_version_id=work.page_version_id),
        )
    )
    assert result["content_sha256"] == work.content_sha256
    assert result["run_id"] == work.run_id
    assert "transcription" not in result


def test_goodnotes_content_returns_the_pinned_png(scene: Scene) -> None:
    raster = staged_goodnotes_raster(scene)
    result = succeeded(
        run(
            build_service(scene.world, scene.providers),
            scene,
            Capability.GOODNOTES_CONTENT,
            Purpose.GOODNOTES_CONTENT,
            GetGoodNotesContent(
                run_id=raster.run_id,
                page_version_id=raster.page_version_id,
                content_sha256=staged_goodnotes_work(scene).content_sha256,
            ),
        )
    )
    assert result["content_sha256"] == staged_goodnotes_work(scene).content_sha256
    assert result["media_type"] == "image/png"
    assert result["byte_length"] == raster.byte_length
    assert result["digest"] == raster.png_sha256
    assert result["content_base64"]
    assert "path" not in result


def test_goodnotes_propose_admits_a_receipt_without_reconciling(scene: Scene) -> None:
    work = staged_goodnotes_work(scene)
    result = succeeded(
        run(
            build_service(scene.world, scene.providers),
            scene,
            Capability.GOODNOTES_PROPOSE,
            Purpose.GOODNOTES_PROPOSAL,
            SubmitGoodNotesProposal(
                run_id=work.run_id,
                page_version_id=work.page_version_id,
                content_sha256=work.content_sha256,
                schema_version="note-unit.v1",
                analyzer_name="synthetic",
                analyzer_version="1",
                idempotency_key="capability-goodnotes-propose-0001",
                segments=(
                    {
                        "kind": "NOTE_UNIT",
                        "geometry": {
                            "x_min": 0.1,
                            "y_min": 0.1,
                            "width": 0.2,
                            "height": 0.2,
                        },
                        "transcription": "synthetic note",
                        "primary_class": "MEETING",
                    },
                ),
            ),
        )
    )
    assert result["replayed"] is False
    assert str(result["proposal_id"]).startswith("gnprp_")
    assert "transcription" not in result
    assert scene.world.goodnotes_proposals


def test_gsqs_start_completes_a_synthetic_run(scene: Scene) -> None:
    result = succeeded(
        run(
            build_service(scene.world, scene.providers),
            scene,
            Capability.GSQS_START,
            Purpose.GSQS_B0_EXECUTION,
            StartGsqsB0(
                authorization_id="synthetic-b0-commissioning",
                campaign_class="SYNTHETIC",
                repetition=1,
                idempotency_key="capability-gsqs-start-0001",
            ),
        )
    )
    assert result["state"] == "COMPLETE"
    assert result["captured"] == 2
    assert result["scoring"] == "NOT_RUN"
    assert result["gold"] == "NOT_ACCESSED"
    assert result["automatic_next_repetition"] is False


def test_gsqs_status_returns_the_started_run(scene: Scene) -> None:
    started = succeeded(
        run(
            build_service(scene.world, scene.providers),
            scene,
            Capability.GSQS_START,
            Purpose.GSQS_B0_EXECUTION,
            StartGsqsB0(
                authorization_id="synthetic-b0-commissioning",
                campaign_class="SYNTHETIC",
                repetition=1,
                idempotency_key="capability-gsqs-status-0001",
            ),
        )
    )
    result = succeeded(
        run(
            build_service(scene.world, scene.providers),
            scene,
            Capability.GSQS_STATUS,
            Purpose.GSQS_B0_OBSERVATION,
            GetGsqsB0Status(run_id=str(started["run_id"])),
        )
    )
    assert result["run_id"] == started["run_id"]
    assert result["state"] == "COMPLETE"
    assert "capture_artifact" in result


# ---- the Constraint read plane's availability (PC-CM-IMP-WP04) --------------


def _service_without_constraints(scene: Scene) -> ApplicationService:
    """The same build, composed without the Constraint unit-of-work factory.

    Constructed directly rather than through `build_service`, which composes the
    factory by default for the reason its own comment gives. This is the "test
    about the uncomposed build" that comment points at.
    """
    scene.world.providers = scene.providers
    return ApplicationService(
        unit_of_work=lambda: FakeUnitOfWork(scene.world),
        limits=DEFAULT_LIMITS,
        clock=lambda: WHEN,
        managed_store=scene.world.managed_store,
        constraint_management_unit_of_work=None,
    )


def test_a_composed_constraint_plane_publishes_all_six_reads(scene: Scene) -> None:
    """Composed dependency, published capability — the positive half of `§7.5`."""
    served = build_service(scene.world, scene.providers).available_capabilities
    assert served >= CONSTRAINT_READS


def test_an_uncomposed_constraint_plane_publishes_none_of_them(scene: Scene) -> None:
    """No factory, no capability, and the manifest says so rather than the code.

    The negative half, and it is what makes the positive half mean something: a
    service that published these names whatever it held would pass the test above
    with availability hardcoded. Both are read off `available_capabilities`,
    which derives from `_HANDLERS` less what composition withheld.
    """
    service = _service_without_constraints(scene)
    assert not (CONSTRAINT_READS & service.available_capabilities)
    manifest = build_capability_manifest(
        implemented=service.available_capabilities, limits=DEFAULT_LIMITS
    )
    availability = {status.name: status.availability for status in manifest.capabilities}
    for capability in sorted(CONSTRAINT_READS, key=lambda item: item.value):
        assert availability[capability.value] is Availability.NOT_IMPLEMENTED


def test_an_uncomposed_constraint_plane_refuses_the_request_it_withholds(
    scene: Scene,
) -> None:
    """The floor beneath the manifest: a withheld name is refused, not answered."""
    envelope = run(
        _service_without_constraints(scene),
        scene,
        Capability.CONSTRAINTS_OVERVIEW,
        Purpose.CONSTRAINT_READ,
        ReadConstraintOverview(project_id=scene.constraint_project_id),
    )
    assert envelope.error is not None
    assert envelope.error.code is ErrorCode.UNSUPPORTED


def test_availability_is_derived_from_the_dispatch_table_and_not_from_a_constant(
    scene: Scene,
) -> None:
    """Remove a handler and the capability stops being published.

    The one thing neither test above can show: that the published set is read off
    `_HANDLERS` at all. A constant listing the same names would satisfy both.
    """
    service = build_service(scene.world, scene.providers)
    assert Capability.CONSTRAINTS_READ in service.available_capabilities
    thinned = MappingProxyType(
        {
            capability: handler
            for capability, handler in _HANDLERS.items()
            if capability is not Capability.CONSTRAINTS_READ
        }
    )
    with mock.patch.object(service_module, "_HANDLERS", thinned):
        served = service.available_capabilities
    assert Capability.CONSTRAINTS_READ not in served
    assert Capability.CONSTRAINTS_LIST in served
