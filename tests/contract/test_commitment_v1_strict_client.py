"""AT-015 + AT-023 (S4): a strict old client sees nothing new on the v1 Commitment reads.

Record lineage S4 contract sections 7.3, 7.6 and 8 (worker M3). The opt-in to
Project references is the capability name (`commitments.v2.*`); the 4 v1
Commitment reads keep their request schemas, their answers and their view
keys, with the switch on and over Commitments that store a `project_id`:

* `test_v1_commitment_answers_are_byte_identical` (database) -- the same v1
  request answers the same bytes with `MY_PA_PROGRAM_REPORTING_ENABLED` on as
  with it off;
* `test_v1_tool_schemas_are_unchanged_by_s4` -- the v1 Commitment reads are
  among the per-tool payload digests (`tests/contract/v1_payload_digests.json`),
  and the envelope's `$defs.Purpose.enum` is exactly the basis enum plus
  `program_reporting_read` (R4-F04, R4-F15);
* `test_v1_commitment_views_keep_their_keys` -- the 3 v1 Commitment views'
  field lists, exactly;
* `test_s4_adds_no_gateway_entry` -- the web BFF contract names no S4
  capability (section 7.6); it names 121 (110 at S4, plus the eleven
  `reports.*` entries Reports Modernization WP07 admitted).

Every identity here is synthetic.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Final

import pytest
from tests import pins
from tests.database.lineage_issue_harness import PRINCIPAL
from tests.database.lineage_s4_harness import T0, S4Runtime

from my_pa.adapters.mcp.tools import TOOLS
from my_pa.application.commands import (
    Command,
    ListCommitments,
    ReadCommitment,
    SearchCommitments,
    WaitingOn,
)
from my_pa.contracts.v1.commitments import CommitmentListEntry, CommitmentView, WaitingOnEntry
from my_pa.contracts.v1.envelope import ResponseEnvelope
from my_pa.domain.program.vocabulary import PROGRAM_REPORTING_CAPABILITIES

ROOT: Final = Path(__file__).resolve().parents[2]
GATEWAY_CONTRACT: Final = ROOT / "web" / "src" / "contracts" / "gateway.json"

#: SHA-256 of the envelope `$defs.Purpose.enum` at the S4 basis (`3d1593aa`,
#: the 59 `Purpose` values in declaration order, compact JSON).
BASIS_PURPOSE_ENUM_SHA256: Final = (
    "29c46c3112e62fe8a032e82030e57850aa9b2fae0d1d562b2095c502b34e02e6"
)
#: The 3 v1 Commitment views, field for field, in declaration order.
V1_COMMITMENT_VIEW_FIELDS: Final[dict[type, tuple[str, ...]]] = {
    CommitmentView: (
        "commitment_id",
        "direction",
        "state",
        "counterparty_entity_id",
        "title",
        "description",
        "due_date",
        "created_at",
        "updated_at",
        "version",
        "evidence_state",
        "origin_evidence_ref",
        "closure_evidence_ref",
        "accepted_by_review_decision_id",
        "closed_at",
        "origin_evidence_capture_state",
        "closure_evidence_capture_state",
    ),
    CommitmentListEntry: (
        "commitment_id",
        "direction",
        "state",
        "counterparty_entity_id",
        "title",
        "description",
        "due_date",
        "created_at",
        "updated_at",
        "version",
        "origin_evidence_capture_state",
        "closure_evidence_capture_state",
    ),
    WaitingOnEntry: (
        "commitment_id",
        "title",
        "counterparty_entity_id",
        "due_date",
        "state",
        "follow_up_task_id",
        "follow_up_task_title",
        "follow_up_task_state",
        "origin_evidence_capture_state",
        "closure_evidence_capture_state",
    ),
}
#: The 4 v1 Commitment reads, by capability name.
V1_READS: Final = frozenset(
    {"commitments.read", "commitments.list", "commitments.search", "commitments.waiting_on"}
)


def _bytes(envelope: ResponseEnvelope) -> bytes:
    """The answer's bytes, without its per-request values.

    Those are the request and correlation ids, the completion instant and the
    disclosure's `freshness.observed_at` (the instant the request was served);
    every other byte, `result` included, is compared.
    """
    document = envelope.to_canonical_dict()
    for per_request in ("request_id", "correlation_id", "completed_at"):
        document.pop(per_request)
    assert document.get("error") is None, document
    document["disclosure"]["freshness"].pop("observed_at")
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode("utf-8")


@pytest.mark.database
def test_v1_commitment_answers_are_byte_identical(disposable_database: str) -> None:
    on = S4Runtime(disposable_database)
    off = S4Runtime(disposable_database, program_reporting_enabled=False)
    try:
        project, _entity = on.seeds.project("Strict client project")
        situation = on.context_situation("strict-client")
        stored = on.work_commitment(
            "strict-stored", project_id=project, situation_id=situation, due_at=T0
        )
        on.follow_up(stored, "strict-stored")
        plain = on.work_commitment("strict-plain")
        proposed = on.work_commitment("strict-proposed", project_id=project, accepted=False)
        requests: list[Command] = [
            ReadCommitment(commitment_id=stored),
            ReadCommitment(commitment_id=plain),
            ReadCommitment(commitment_id=proposed),
            ListCommitments(),
            ListCommitments(page_size=1),
            SearchCommitments(query="strict"),
            WaitingOn(),
        ]
        assert {request.capability.value for request in requests} == V1_READS
        for request in requests:
            served_on = on.invoke(request, principal_id=PRINCIPAL)
            served_off = off.invoke(request, principal_id=PRINCIPAL)
            assert _bytes(served_on) == _bytes(served_off), request.capability.value
            # And the stored Project never reaches a v1 answer.
            assert project not in _bytes(served_on).decode("utf-8"), request.capability.value
        listed = on.ok(ListCommitments())["commitments"]
        assert {stored, plain, proposed} <= {entry["commitment_id"] for entry in listed}
        for entry in listed:
            assert set(entry) == {*V1_COMMITMENT_VIEW_FIELDS[CommitmentListEntry], "counterparty"}
    finally:
        off.close()
        on.close()


def test_v1_tool_schemas_are_unchanged_by_s4() -> None:
    # The payload shapes are pinned per tool by `test_v1_payload_digests_are_accepted`;
    # the 4 v1 Commitment reads are among them.
    assert set(pins.load_digests()["tools"]) >= V1_READS
    # Every tool carries the one envelope purpose enum: the basis enum, then
    # exactly the one S4 purpose -- nothing removed, reordered or added beside it.
    enums = {json.dumps(tool.input_schema["$defs"]["Purpose"]["enum"]) for tool in TOOLS}
    assert len(enums) == 1
    published = json.loads(enums.pop())
    # CPM Workbench S5b-2 appends its 2 purposes after the S4 one (contract 3.12),
    # and Reports Modernization WP03 appends `report_lifecycle` after those, and
    # WP05b `report_hold` and `report_retention` after that, and Schedule
    # Scenarios S6-3 its 3 plane purposes after those, and the files workspace
    # WP5 its 2 after S6-3's, and communications intelligence WP4-S5
    # `communications_read` after those, and WP-MS3
    # `communications_status_authoring` after that.
    # PREPLOOP WP1 appends `meeting_record_read` after all of them, and
    # WP-LMR-2 `semantic_search_read` after that, and WP-SUS-2
    # `standup_signals_read` and `standup_signals_authoring` after that, and
    # PREPLOOP WP3 `meeting_prep_planning` after those, and PREPLOOP WP4
    # `meeting_prep_review` and `meeting_prep_review_authoring` after that, and
    # WP-PDI-3 `project_documents_read` after those, and BWFP WP6 its 2 after that.
    assert len(published) == 85
    assert published[-3:] == [
        "project_documents_read",
        "file_publication_read",
        "file_publication_authoring",
    ]
    published = published[:-3]
    assert published[-7:] == [
        "meeting_record_read",
        "semantic_search_read",
        "standup_signals_read",
        "standup_signals_authoring",
        "meeting_prep_planning",
        "meeting_prep_review",
        "meeting_prep_review_authoring",
    ]
    published = published[:-7]
    basis = published[:-16]
    assert hashlib.sha256(json.dumps(basis, separators=(",", ":")).encode("utf-8")).hexdigest() == (
        BASIS_PURPOSE_ENUM_SHA256
    )
    # P6 XER import S7-4a appends `schedule_p6_import` and
    # `schedule_p6_configuration` after them, and project-report reads WP4P-S4
    # `project_reports_read` after those, and WP-MS3
    # `communications_status_authoring` last.
    assert published[-1] == "communications_status_authoring"
    assert published[-4:-1] == [
        "schedule_p6_import",
        "schedule_p6_configuration",
        "project_reports_read",
    ]
    assert published[-7:-4] == [
        "file_workspace_read",
        "file_workspace_authoring",
        "communications_read",
    ]
    assert published[-16:-7] == [
        "program_reporting_read",
        "schedule_import",
        "schedule_read",
        "report_lifecycle",
        "report_hold",
        "report_retention",
        "schedule_analysis_authoring",
        "schedule_analysis_read",
        "schedule_baseline_approval",
    ]
    assert "program_reporting_read" not in basis


def test_v1_commitment_views_keep_their_keys() -> None:
    for view, fields in V1_COMMITMENT_VIEW_FIELDS.items():
        assert tuple(view.__dataclass_fields__) == fields, view.__name__
        for added in ("project_id", "situation_id", "project_reference", "situation_reference"):
            assert added not in view.__dataclass_fields__, (view.__name__, added)


def test_s4_adds_no_gateway_entry() -> None:
    contract: dict[str, Any] = json.loads(GATEWAY_CONTRACT.read_text(encoding="utf-8"))
    declared = set(contract["capabilities"])
    # 110 at S4; Reports Modernization WP07 admitted eleven standalone `reports.*`.
    assert len(declared) == 121
    assert not declared & PROGRAM_REPORTING_CAPABILITIES
    # The v1 Commitment reads the web client calls are still the v1 names.
    assert not {name for name in declared if ".v2." in name}
