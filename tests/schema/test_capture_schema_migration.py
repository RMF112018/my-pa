"""The capture revision round-trips, and the frozen vocabulary stays frozen.

This module is the guard on the mechanism `D-69` chose, and it exists because
that mechanism deliberately broke something. Until WP-6, `audit_events`'
`capability_is_known` and `purpose_is_known` were *derived* from the domain
enums, so the database and the domain could not drift — at the cost of an
already-merged revision emitting different DDL every time a member was added,
which is the `D-48` hazard in a new shape and was measured rather than argued.
The derivation is now frozen inside `9c6b4a18ed72` and widened forward by an
explicit `ALTER` here. What that costs is the coupling, and `_IDENTIFIER_SUFFIX` in `tables.py` is
the precedent for what replaces it: **a restatement is acceptable when it is
a checked claim rather than a copy that can drift.** These are the checks.

Six claims, separated because they fail for different reasons.

**The revision is in the chain.** Deliberately not "is the head", for the reason
`test_the_audit_revision_is_in_the_chain_on_the_extraction_revision` in
`test_audit_schema_migration.py` records: that property is true only until the
next revision is written, and asserting it makes every later work package edit
this file.

**Empty to head and head to empty.** What `AGENTS.md` section 6 requires of a
schema change, plus the two things this revision adds that a table drop does not
take with it — a trigger function in the `knowledge` schema, and two constraints
on a table it did not create. `7e5a1fb93d62` drops the schema with `RESTRICT`,
so a function left behind fails `downgrade base` at a revision that has no idea
this one exists.

**Stopping at `9c6b4a18ed72` emits the frozen eight and seven.** This is the
whole argument for editing a merged migration: after the edit that revision
emits what it emitted on the day it merged, with every capability and
purpose now declared in the domain. If this reddens, the freeze has been undone
and every database at that revision has stopped agreeing with what the chain
says it should hold.

**Head admits exactly the domain's vocabulary.** The checked claim that replaces
the coupling — and it covers **every** enum-backed closed set the chain emits,
not the two WP-6 widened; `CHECKED_VOCABULARY` is that list and a revision that
freezes a set adds to it. Checking `capability` and `purpose` alone, which
is where the first pass left it, replaced the coupling on two constraints and
replaced it with nothing on the rest: `audit_outcome_is_known` and
`denial_reason_is_known` sit on the same table in the same revision, and the
independent reviewer measured a planted `DenialReason` member changing what that
already-merged revision emits with nothing reddening anywhere. A member added
without an `ALTER` — the failure `D-69` exists to prevent, and the one no other
test could catch because every test builds its database from scratch — now fails
here for any of them.

**The two nullable error-code sets.** `jobs.last_error_code` and
`capture_jobs.last_error_code` are `... IS NULL OR ... IN (…)`, so they need
their own read; they track the eleven public `v1` codes.

The database is disposable, created and dropped by its fixture, and never the
configured one: `downgrade base` deletes schemas, and pointing that at the
canonical `my_pa` database would destroy the migrated corpus. Every value here is
synthetic; no path exists and none is opened.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text
from tests.schema.files_workspace_vocabulary_contract import FILES_CAPABILITIES, FILES_PURPOSES
from tests.schema.knowledge_schema_ahead_contract import (
    GAP_ROWS,
    KNOWLEDGE_WP_HEAD,
    admitted_ahead,
)
from tests.schema.lineage_schema_ahead_contract import lineage_admitted_ahead
from tests.schema.schedule_scenarios_vocabulary_contract import S63_CAPABILITIES
from tests.schema.vocabulary_admissions import SINCE as ADMISSIONS_SINCE
from tests.schema.vocabulary_admissions import (
    admitted_ahead_of_the_domain,
    capabilities_admitted_after,
)

from my_pa.contracts.v1.errors import ErrorCode
from my_pa.domain.audit.events import AuditOutcome
from my_pa.domain.capture.assertion import AssertionState
from my_pa.domain.capture.classification import CaptureLabel, EntityType, ResolutionState
from my_pa.domain.capture.context import (
    ContextLinkAuthority,
    ContextLinkRole,
    ContextLinkTarget,
)
from my_pa.domain.capture.pipeline import PipelineStage, ProcessingState
from my_pa.domain.capture.proposal import (
    ProposalField,
    ProposalMethod,
    ProposalQuarantineReason,
    ProposalState,
    ProposalType,
    RiskClass,
)
from my_pa.domain.capture.review import Disposition
from my_pa.domain.capture.span import OffsetBasis, SpanRole
from my_pa.domain.capture.submission import (
    AdmissionResult,
    CaptureMethod,
    CaptureTransport,
    TrustState,
)
from my_pa.domain.capture.version import ProcessingPolicy
from my_pa.domain.common.classification import Classification
from my_pa.domain.conversation.event import ConversationChannel, ConversationState
from my_pa.domain.identity.operation import Capability, NativeSourceCapability
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.policy.decision import DenialReason
from my_pa.domain.record_events import (
    RecordEventActorClass,
    RecordEventAuthority,
    RecordEventFamily,
    RecordEventKind,
)
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.capture_search import SEARCH_CONFIG, SEARCH_INDEX
from my_pa.infrastructure.persistence.tables import JobState

ROOT = Path(__file__).resolve().parents[2]

SCHEMA = "knowledge"

CAPTURE_REVISION = "1a4c9e77b2d5"
PROPOSAL_REVISION = "2b7e9f4c1a83"
ENROLLMENT_OBJECTS_REVISION = "af3d35efb9c0"
AUDIT_REVISION = "9c6b4a18ed72"

#: Fixed name so a run interrupted before teardown is cleaned up by the next
#: one. Distinct from every other suite's disposable database, so they cannot
#: collide — the database tier runs serially and these names are server-global.
DISPOSABLE_DATABASE = "my_pa_capture_test"

#: The five tables this revision creates, restated. A table added to the
#: revision has to be acknowledged here, which is the point.
CAPTURE_TABLES: Final[frozenset[str]] = frozenset(
    {
        "captures",
        "capture_versions",
        "capture_receipts",
        "capture_submissions",
        "capture_jobs",
    }
)

#: The seven tables `2b7e9f4c1a83` creates, restated for the same reason the
#: five above are: a table added to that revision has to be acknowledged here.
PROPOSAL_TABLES: Final[frozenset[str]] = frozenset(
    {
        "capture_processing_text",
        "capture_stage_results",
        "capture_spans",
        "capture_proposals",
        "capture_proposal_spans",
        "capture_classifications",
        "capture_entity_mentions",
    }
)

#: The capability vocabulary `1a4c9e77b2d5` emitted on the day it merged, and
#: which it must still emit now that `2b7e9f4c1a83` has widened head past it.
#: Written out rather than derived, exactly as `FROZEN_CAPABILITIES` is: a test
#: that read the revision's own literal would pass however that literal changed.
CAPABILITIES_AT_THE_CAPTURE_REVISION: Final[frozenset[str]] = frozenset(
    {
        "capabilities.get",
        "capture.create",
        "capture.list",
        "capture.read",
        "capture.revise",
        "knowledge.read",
        "knowledge.search",
        "sources.enroll",
        "sources.fetch",
        "sources.list",
        "sources.metadata",
        "sources.status",
    }
)

#: Schedule Scenarios S6-2's ten append-only plane tables (the ledger is not).
_S62_APPEND_ONLY: Final = (
    "schedule_intake_series",
    "schedule_series_match_decisions",
    "schedule_baselines",
    "schedule_baseline_events",
    "schedule_governing_events",
    "schedule_scenarios",
    "schedule_scenario_versions",
    "schedule_cpm_runs",
    "schedule_scenario_outputs",
    "schedule_scenario_write_refusals",
)

#: Reports Modernization WP01's eight append-only general report tables (WP05b: +2).
_GENERAL_REPORT_APPEND_ONLY: Final = (
    "report_content_objects",
    "report_versions",
    "report_version_manifests",
    "report_associations",
    "report_lifecycle_events",
    "report_receipts",
    "report_hold_events",
    "report_retention_policy_events",
    # WP06: the transfer chunk ledger.
    "report_transfer_chunks",
)

#: Exact delta between the frozen capture revision and the current head. This is
#: historical migration evidence, so it is intentionally literal rather than
#: derived from either live domain enum.
#: The trigger names the record lineage S1 revision installs, spelled.
LINEAGE_TRIGGERS: Final[frozenset[str]] = frozenset(
    {
        *(
            f"{table}_are_append_only"
            for table in (
                "lineage_evidence_anchors",
                "issue_revisions",
                "issue_project_membership_events",
                "record_links",
                "record_link_revisions",
                "record_link_revision_evidence",
            )
        ),
        *(
            f"{table}_refuse_truncate"
            for table in (
                "lineage_evidence_anchors",
                "issue_revisions",
                "issue_project_membership_events",
                "record_links",
                "record_link_revisions",
                "record_link_revision_evidence",
                "record_link_heads",
                "lineage_write_requests",
            )
        ),
        "a_linked_record_is_not_deleted",
        "a_situation_kind_is_fixed",
        "an_issue_matches_its_latest_revision",
        "an_issue_project_link_has_a_membership_event",
        "an_issue_revision_is_not_ahead_of_its_issue",
        "a_membership_event_follows_its_predecessor",
        "a_record_link_identity_is_canonical",
        "a_lineage_anchor_identity_is_canonical",
        "a_lineage_anchor_passage_matches_its_source",
        "a_link_revision_follows_an_active_predecessor",
        "a_link_head_is_its_latest_revision",
        "a_link_revision_evidence_set_is_frozen",
        "a_link_head_follows_its_revisions",
        "a_lineage_write_request_completes_once",
        "a_lineage_write_request_is_never_left_reserved",
        # Record lineage S2.
        *(
            f"{table}_{suffix}"
            for table in (
                "issue_revision_evidence",
                "issue_responsibility_events",
                "lineage_write_request_links",
            )
            for suffix in ("are_append_only", "refuse_truncate")
        ),
        "an_issue_closure_follows_its_predecessor",
        "an_issue_revision_evidence_set_is_frozen",
        "a_resolution_link_states_its_purpose",
        "a_handoff_follows_its_predecessor",
        "a_handoff_is_effective_in_order",
        "a_composite_request_names_its_links",
        # Record lineage S3.
        "lineage_commit_marks_are_append_only",
        "issue_responsibility_corrections_are_append_only",
        *(
            f"{table}_refuse_truncate"
            for table in (
                "lineage_commit_sequences",
                "lineage_commit_marks",
                "issue_responsibility_corrections",
                "lineage_backfill_runs",
                "lineage_backfill_items",
            )
        ),
        "a_lineage_fact_takes_its_commit_mark",
        "a_commit_sequence_advances_by_one",
        "a_commit_mark_is_its_allocation",
        "a_handoff_correction_is_admissible",
        "a_backfill_run_moves_forward",
        "a_backfill_item_is_settled_once",
        # Record lineage S4.
        "a_manifest_names_its_own_artifact",
        "intelligence_artifact_manifests_are_append_only",
        "intelligence_manifests_refuse_truncate",
        "an_artifact_has_its_manifest",
        # CPM Workbench S5b-1.
        *(
            f"{table}_are_append_only"
            for table in ("schedule_series", "schedule_activities", "schedule_import_issues")
        ),
        *(
            f"{table}_refuse_truncate"
            for table in (
                "schedule_series",
                "schedule_publications",
                "schedule_activities",
                "schedule_jobs",
                "schedule_parser_runs",
                "schedule_rows",
                "schedule_import_issues",
            )
        ),
        "a_schedule_publication_follows_its_lifecycle",
        "a_schedule_publication_has_its_job",
        "a_schedule_job_keeps_its_identity",
        "a_schedule_parser_run_follows_its_lifecycle",
        "a_schedule_row_changes_only_by_linking",
        "a_schedule_issue_is_recorded_while_processing",
        # Schedule Scenarios S6-2.
        *(f"{table}_are_append_only" for table in _S62_APPEND_ONLY),
        *(
            f"{table}_refuse_truncate"
            for table in (*_S62_APPEND_ONLY, "schedule_scenario_write_requests")
        ),
        "an_intake_series_holds_only_its_publication",
        "a_series_match_decision_follows_its_intake",
        "a_schedule_baseline_names_an_admissible_publication",
        "a_schedule_baseline_has_its_first_event",
        "a_schedule_baseline_event_extends_its_chain",
        "a_schedule_governing_event_extends_its_chain",
        "a_schedule_scenario_starts_from_an_admissible_origin",
        "a_schedule_scenario_has_its_first_version",
        "a_scenario_version_extends_its_chain",
        "a_scenario_output_binds_a_computed_run",
        "a_plane_write_request_completes_once",
        "a_plane_write_request_is_never_left_reserved",
        "a_schedule_intake_series_admits_no_other_publication",
        # Reports Modernization WP01.
        *(f"{table}_are_append_only" for table in _GENERAL_REPORT_APPEND_ONLY),
        *(
            f"{table}_refuse_truncate"
            for table in (*_GENERAL_REPORT_APPEND_ONLY, "report_roots", "report_transfer_sessions")
        ),
        "a_report_root_moves_only_its_caches",
        "a_report_transfer_session_moves_forward",
        "a_report_manifest_is_written_with_its_version",
        "a_report_association_is_written_with_its_version",
        "a_report_version_has_its_manifest",
        "a_report_head_is_its_newest_version",
        "a_report_lifecycle_cache_is_its_newest_event",
        # WP05b.
        "a_report_hold_cache_is_its_newest_event",
        "a_report_retention_event_continues_its_predecessor",
        # WP06.
        "a_report_transfer_chunk_continues_its_session",
        # Files workspace WP4: append-only on the preimages and receipts, a
        # TRUNCATE refusal on all four tables, and the two guarded updates.
        "file_workspace_versions_are_append_only",
        "file_workspace_receipts_are_append_only",
        *(
            f"{table}_refuse_truncate"
            for table in (
                "file_workspace_transfers",
                "file_workspace_versions",
                "file_workspace_trash",
                "file_workspace_receipts",
            )
        ),
        "a_file_workspace_transfer_moves_forward",
        "a_file_workspace_trash_item_is_restored_once",
        # BWFP WP2: each ledger row only moves forward, and refuses TRUNCATE.
        *(
            f"{table}_{suffix}"
            for table in (
                "file_publications",
                "file_publication_parents",
                "file_publication_items",
                "file_publication_issuances",
                "file_publication_attempts",
                "file_publication_outbox",
                "file_publication_reservations",
            )
            for suffix in ("move_forward", "refuse_truncate")
        ),
        # PREPLOOP WP1: the Meeting record -- transcripts retire only their
        # current version, record-ready pairs are append-only, and both refuse
        # TRUNCATE.
        "meeting_transcripts_only_retire_the_current_version",
        "meeting_record_ready_pairs_are_append_only",
        "meeting_transcripts_refuse_truncate",
        "meeting_record_ready_pairs_refuse_truncate",
    }
)

CAPABILITIES_ADDED_AFTER_THE_CAPTURE_REVISION: Final[frozenset[str]] = frozenset(
    {
        "constraint_categories.list",
        "constraints.history",
        "constraints.list",
        "constraints.overview",
        "constraints.read",
        "constraints.search",
        # PC-CM-IMP-WP07. `f7a2c9d51e64` is the forward `ALTER` that admits the
        # twelve below. They are listed here for the same reason the six reads
        # above are: this set is the measured difference between the capture
        # revision's stored vocabulary and head's, and a member added to the
        # domain without a forward `ALTER` is caught by exactly that difference.
        "constraint_categories.create",
        "constraint_categories.deactivate",
        "constraint_categories.reorder",
        "constraint_categories.update",
        "constraints.close",
        "constraints.close_follow_up",
        "constraints.create",
        "constraints.publish",
        "constraints.reopen",
        "constraints.transition",
        "constraints.update",
        "constraints.void",
        # PC-CM-IMP-WP11's migration admits the complete bounded
        # synchronization workflow.
        "constraint_sync.acknowledge",
        "constraint_sync.apply",
        "constraint_sync.conflicts",
        "constraint_sync.preview",
        "constraint_sync.delta",
        "constraint_sync.resolve",
        "constraint_sync.state",
        "capture.search",
        "review.decide",
        "review.list",
        "native_sources.backfill",
        "native_sources.configure",
        "native_sources.disable",
        "native_sources.discover",
        "native_sources.pause",
        "native_sources.preflight",
        "native_sources.reconcile",
        "native_sources.resume",
        "native_sources.retry",
        "native_sources.status",
        "native_sources.sync",
        # WP-9. `5e2c7b0a94f6` is the forward `ALTER` that admits it.
        "knowledge.reveal",
        # WP-11. `8f2b6c4d1a37` is the forward `ALTER` that admits the trio below.
        "continuity.projects",
        "continuity.pulse",
        "continuity.situations",
        # WP-23. `2d9f4a7c1e58` is the forward `ALTER` that admits it.
        "knowledge.coverage",
        # WP-28. `6b3d9a2f8c14` is the forward `ALTER` that admits the plane, and
        # the same revision widens `purpose_is_known` for the pair they map to.
        "documents.archive",
        "documents.create",
        "documents.list",
        "documents.read",
        "documents.restore",
        "documents.revise",
        # Continuity authoring. `7c2e9b4a1d80` is the forward `ALTER` that admits
        # the three explicit create names.
        "continuity.projects.create",
        "continuity.situations.create",
        "continuity.tasks.create",
        # WP-MCP-PROJ-02. `b3e9d7a41c25` is the forward `ALTER` that admits it.
        "continuity.projects.read",
        # WP-MCP-PROJ-03. `c4f1a8e52d90` is the forward `ALTER` that admits the pair.
        "continuity.projects.close",
        "continuity.projects.update",
        # PC-CM Run 01's forward `ALTER` admits the six neutral Project Controls
        # names.
        "constraints.create_published",
        "constraints.portfolio_list",
        "constraints.portfolio_overview",
        "constraints.portfolio_search",
        "project_controls.configure",
        "project_controls.status",
        # WP-TM-03. `d15c0dc14d09` is the forward `ALTER` that admits the
        # `tasks.` read plane, and the same revision widens `purpose_is_known`
        # for the single `task_read` purpose all four map to.
        "tasks.history",
        "tasks.list",
        "tasks.read",
        "tasks.search",
        # WP-TM-04/05. Later task-management revisions admit the write plane and
        # the commitment plane; they belong in this delta because the live
        # domain declares them and the head constraint admits them.
        "commitments.close",
        "commitments.create",
        "commitments.history",
        "commitments.list",
        "commitments.read",
        "commitments.search",
        "commitments.update",
        "commitments.waiting_on",
        "tasks.bulk_confirm",
        "tasks.bulk_preview",
        "tasks.create",
        "tasks.transition",
        "tasks.update",
        # WP-TUX-01. `de5ec1c65857` is the forward `ALTER` that admits the
        # append-only Task comment plane.
        "tasks.comments.create",
        "tasks.comments.list",
        # `8a1c4e7b2d90` is the forward `ALTER` that admits it.
        "context.prepare",
        # `c6f1a8d3e204` is the forward `ALTER` that admits it.
        "context.feedback",
        # GN-04. `d7e1a4c8b926` is the forward `ALTER` that admits the pair.
        "goodnotes.propose",
        "goodnotes.work",
        # RWP-02. `a4d9c2e7b815` is the forward `ALTER` that admits it.
        "goodnotes.content",
        # GoodNotes completion. `6a2f9d1c4b80` admits the authenticated
        # Principal/client pull plane.
        "goodnotes.pull",
        "goodnotes.complete",
        "goodnotes.status",
        "canvas.workspace.get",
        "canvas.workspace.put",
        "goodnotes.notebooks.list",
        "goodnotes.pages.list",
        "goodnotes.runs.list",
        "goodnotes.read",
        "goodnotes.search",
        "goodnotes.correct",
        "reports.begin_cycle",
        "reports.commit",
        "reports.latest",
        "reports.list",
        "reports.read",
        "reports.record_run_state",
        "reports.resolve_set",
        "reports.search",
        # The report type registry. `a591b81f10a2` is the forward `ALTER` that
        # admits the two.
        "reports.types.create",
        "reports.types.list",
        # WP-RI-05. `c1a7e4b93d58` is the forward `ALTER` that admits the five.
        "entities.search",
        "entities.get",
        "entities.graph",
        "entities.resolve",
        "entities.context",
        "entities.relationships",
        # The People landing this plane serves needs the queue of references
        # nothing has placed. `e4d7b2f9a316` is the forward `ALTER` that admits
        # it, and this line is why a further one cannot arrive without it.
        "entities.unresolved_mentions",
        # The Relationship Memory plane. `f1c6b904a2d7` is the forward `ALTER`
        # that admits the nine `relationship_memory.` names, and it travels in
        # the same revision as the tables rather than after them: a build that
        # could serve `relationship_memory.create` against a database whose
        # `capability_is_known` refuses the string would fail on the *audit*
        # insert, after the memory row, which is the one failure ordering
        # `AGENTS.md` section 5 rules out.
        "relationship_memory.create",
        "relationship_memory.get",
        "relationship_memory.list",
        "relationship_memory.search",
        "relationship_memory.history",
        "relationship_memory.revise",
        "relationship_memory.archive",
        "relationship_memory.restore",
        # RI final completion. `8e1c4a7b2d90` admits governed history and split.
        "entities.identity_history",
        "entities.split.preview",
        "entities.split",
        # Phase A's entity write and paged-read surface. `823e23b6cc63` is the
        # forward `ALTER` that admits every name below, and it is one revision
        # for three work packages on purpose: `capability_is_known` is a single
        # closed-set CHECK, so three branches restating it would have produced
        # three heads and three conflicting vocabularies.
        "entities.aliases.add",
        "entities.aliases.list",
        "entities.aliases.retire",
        "entities.aliases.supersede",
        "entities.archive",
        "entities.assignments.create",
        "entities.assignments.end",
        "entities.assignments.list",
        "entities.assignments.revise",
        "entities.create",
        "entities.identifiers.bind",
        "entities.identifiers.list",
        "entities.identifiers.retire",
        "entities.identifiers.supersede",
        "entities.observations.list",
        "entities.observe",
        "entities.relationships.create",
        "entities.relationships.end",
        "entities.relationships.revise",
        "entities.restore",
        "entities.unresolved_mentions.resolve",
        "entities.update",
        # Phase B's four. `b64e29a0f7c1` is the forward `ALTER` that admits all
        # of them, and it is one revision for two work packages for the reason
        # `823e23b6cc63` was one for three.
        "entities.merge",
        "entities.merge.preview",
        "entities.proposals.create",
        "relationship_memory.propose",
        # Connected-MCP B0 workflow. `c4b0a1d9e827` is the forward `ALTER`
        # that admits the pair on `capability_is_known`.
        "gsqs.start",
        "gsqs.status",
        # `RI-ENT-WP-10`'s paged entity reads and `RI-ENT-WP-11`'s entity
        # mutation contracts. `16f05c46b8c3` is the forward `ALTER` that admits
        # the 20 added below, and it is one revision for two work packages for
        # the reason `823e23b6cc63` was one for three. This literal was left at
        # its pre-`RI-ENT-WP-10/11` membership when those 20 were declared,
        # which is the whole of what the delta assertion below caught: the
        # stored vocabulary and the domain agreed at 135, and only this
        # hand-maintained delta still said 103. The 20 added below were read off
        # the difference rather than transcribed from the work packages' lists.
        #
        # **Written in digits on purpose, and the first draft of this comment
        # was not.** It spelled the count in words, twice, beside a noun, and
        # `tests/architecture/test_spelled_counts_match_the_sets_they_name.py`
        # reads a spelled number beside a noun inside a block it classifies as
        # being about capabilities as a claim about the size of `Capability` --
        # so both parsed as asserting that set holds 20, against a live 124, and
        # reddened that guard twice. Digits are deliberately outside what that
        # rule reads, because a digit reads as a measurement rather than as
        # prose. The guard was right and the comment was wrong; the wording
        # changed rather than the guard.
        "entities.profile",
        "entities.names.add",
        "entities.names.list",
        "entities.names.retire",
        "entities.names.supersede",
        "entities.addresses.add",
        "entities.addresses.list",
        "entities.addresses.retire",
        "entities.addresses.revise",
        "entities.communication.add",
        "entities.communication.list",
        "entities.communication.retire",
        "entities.communication.revise",
        "entities.participations.create",
        "entities.participations.end",
        "entities.participations.list",
        "entities.participations.revise",
        "entities.affiliations.create",
        "entities.affiliations.end",
        "entities.affiliations.revise",
        # WP-MTG-04's six Meeting records names, widened by the Meeting revision.
        "meetings.create",
        "meetings.list",
        "meetings.read",
        "meetings.search",
        "meetings.series.update",
        "meetings.update",
        # WP-RE-06. The Record Event revision is the forward `ALTER` that admits
        # it, and the same revision widens `purpose_is_known` for `record_event_read`.
        "record_events.list",
        # CRL-WP-03. `0641c354ca85` restates `capability_is_known` in place and
        # admits the two Capture lifecycle names. No new purpose.
        "capture.archive",
        "capture.restore",
        # KLP-WP-02. `6734f039f7a6` restates `capability_is_known` in place and
        # admits all nine Knowledge and provenance names at once, ahead of the
        # domain (`tests/schema/knowledge_schema_ahead_contract.py`). Spelled,
        # not imported: this set is the stored difference, which the domain's
        # progress through WP-03 to WP-05 does not move.
        "knowledge.assertions.read",
        "knowledge.assertions.list",
        "knowledge.assertions.search",
        "knowledge.assertions.history",
        "knowledge.assertions.reveal",
        "knowledge.assertions.create",
        "knowledge.assertions.submit",
        "knowledge.discovery.checkpoint",
        "record_events.provenance",
        # Record lineage S1. Its revision restates `capability_is_known` and
        # admits the fourteen S1 names at once, ahead of the domain
        # (`tests/schema/lineage_schema_ahead_contract.py`). Spelled, not
        # imported, for the reason given at the Knowledge names above.
        "issues.create",
        "issues.read",
        "issues.list",
        "issues.update",
        "issues.project_links.add",
        "issues.project_links.end",
        "issues.memberships.add",
        "issues.memberships.end",
        "records.associations.assert",
        "records.associations.correct",
        "records.associations.end",
        "records.lineage",
        "meetings.notes.versions",
        "meetings.notes.read_version",
        # Record lineage S2, admitted by its revision with the domain declaring
        # every name in the same change.
        "issues.close",
        "issues.reopen",
        "issues.closure_readiness",
        "issues.memberships.correct",
        "issues.handoffs.record",
        "issues.handoffs.list",
        "issues.work.create_task",
        "issues.work.create_commitment",
        # Record lineage S3, admitted by its revision with the domain declaring
        # every name in the same change.
        "records.associations.contest",
        "records.associations.reinstate",
        "records.associations.history",
        "issues.history",
        "issues.timeline",
        "issues.handoffs.correct",
        "records.backfill.plan",
        "records.backfill.report",
        # Record lineage S4, admitted by its revision with the domain declaring
        # every name in the same change.
        "programs.members.resolve",
        "programs.overview",
        "commitments.v2.read",
        "commitments.v2.list",
        "commitments.v2.search",
        "commitments.v2.waiting_on",
        "reports.manifest",
        # Record lineage S3.1, admitted by its revision with the domain declaring
        # every name in the same change.
        "records.associations.confirm",
        "issues.memberships.confirm",
        "issues.project_links.confirm",
        "records.lineage.related",
        # CPM Workbench S5b-2, admitted by its vocabulary revision with the domain declaring
        # every name in the same change.
        "schedule_publications.import",
        "schedule_series.list",
        "schedule_publications.list",
        "schedule_publications.read",
        "schedule_activities.list",
        "schedule_activities.history",
        "schedule_changes.list",
        # Reports Modernization WP02. `4c37731671fc` restates `capability_is_known`
        # in place and admits it; the domain declares it in the WP02 application
        # change.
        "reports.publish",
        # Reports Modernization WP03, admitted by the same restatement.
        "reports.update",
        "reports.history",
        "reports.archive",
        "reports.delete",
        "reports.restore",
        "reports.hold.place",
        "reports.hold.release",
        "reports.retention.set",
        "reports.retention.get",
        # Reports Modernization WP06: bounded chunked transfer.
        "reports.transfer.begin",
        "reports.transfer.append",
        "reports.transfer.finalize",
        "reports.transfer.abort",
        "reports.transfer.read_chunk",
        # Schedule Scenarios S6-3, admitted by revision B (`b77334135653`) with the
        # domain declaring every name in the same change.
        *S63_CAPABILITIES,
        # Files workspace WP4, admitted by its revision ahead of the domain (WP5).
        *FILES_CAPABILITIES,
        # Every family admitted after the files workspace revision (communications
        # intelligence WP2-W3's `meetings.provider.bind` onward): `vocabulary_admissions.py`.
        *capabilities_admitted_after(ADMISSIONS_SINCE),
    }
)

#: The vocabulary `9c6b4a18ed72` emitted on the day it merged. Written out here
#: as well as in the revision, and that duplication is deliberate: a test that
#: imported the revision's own literal would pass however that literal changed,
#: which is the one thing this module exists to notice.
FROZEN_CAPABILITIES: Final[frozenset[str]] = frozenset(
    {
        "capabilities.get",
        "knowledge.read",
        "knowledge.search",
        "sources.enroll",
        "sources.fetch",
        "sources.list",
        "sources.metadata",
        "sources.status",
    }
)

FROZEN_PURPOSES: Final[frozenset[str]] = frozenset(
    {
        "bounded_enrollment",
        "content_extraction",
        "knowledge_read",
        "knowledge_search",
        "security_validation",
        "source_inspection",
        "status_observation",
    }
)

#: The other two closed sets `9c6b4a18ed72` emits. Unchanged since it merged, so
#: these are equal to the live enums today — which is exactly why they were the
#: two the first pass at this freeze left derived, and why the strict-subset
#: guard below cannot be extended to them. They are held by
#: `test_no_revision_derives_a_closed_set_from_an_enum.py`, which reads the
#: revision's frozen declaration structurally rather than by value.
FROZEN_AUDIT_OUTCOMES: Final[frozenset[str]] = frozenset({"allowed", "denied", "failed"})

FROZEN_DENIAL_REASONS: Final[frozenset[str]] = frozenset(
    {
        "destination_not_eligible",
        "operator_required",
        "principal_may_not_hold_authority",
        "principal_not_authenticated",
        "purpose_not_permitted_for_capability",
        "scope_not_authorized",
    }
)

#: The function and the trigger that make `capture_versions` append only.
IMMUTABILITY_FUNCTION = "capture_versions_stay_as_written"
IMMUTABILITY_TRIGGER = "capture_versions_are_append_only"

#: What `3c8f1e2a5b74` admits that the domain has not declared yet, and it is a
#: disclosed gap rather than a mistake.
#:
#: `D-81`'s rule is that the forward `ALTER` is written **before** the member,
#: because a member with no `ALTER` leaves every test green — every test builds
#: its database from scratch — and is refused by the stored constraint on the
#: first audited operation in the field. That revision therefore carries
#: `review.list`, `review.decide` and `review_disposition` already. The members
#: themselves cannot be declared in the same change: `adapters/mcp/tools` builds
#: its tool list at import from `Capability` and indexes `application.commands`
#: by each member's `capability`, so a member with no command raises `KeyError`
#: at import. The member, its command and its handler are one indivisible change.
#:
#: The gap is one-directional and the assertion below says so. A constraint
#: **wider** than the domain refuses nothing the product can write; a domain
#: wider than the constraint is the failure `D-69` exists to prevent, and the
#: equality in `CHECKED_VOCABULARY` still catches it, because a member added with
#: no `ALTER` would be in the left side and not the right.
#:
#: KLP-WP-02 reopens the gap for the Knowledge layer, deliberately and in one
#: place: the single Knowledge revision `6734f039f7a6` admits every Knowledge
#: capability and Purpose while WP-03 to WP-05 declare them. Both constants are
#: the current row of `tests/schema/knowledge_schema_ahead_contract.py`, the one
#: home of that gap table, never a spelled set (R6 section 12.1, KLP-AC-124).
CAPABILITIES_ADMITTED_AHEAD_OF_THE_DOMAIN: Final[frozenset[str]] = admitted_ahead("capability")

PURPOSES_ADMITTED_AHEAD_OF_THE_DOMAIN: Final[frozenset[str]] = admitted_ahead("purpose")

HEAD_CAPABILITIES_DECLARED_BY_DOMAIN: Final[frozenset[str]] = frozenset(
    capability.value
    for capability_type in (Capability, NativeSourceCapability)
    for capability in capability_type
)

#: The nineteen triggers the Knowledge revision `6734f039f7a6` installs (KLP-WP-02).
KNOWLEDGE_TRIGGERS: Final[frozenset[str]] = frozenset(
    {
        "knowledge_predicate_is_insert_only",
        "knowledge_predicate_version_preserves_structure",
        "knowledge_profile_mutates_controls_only",
        "knowledge_submission_lifecycle",
        "knowledge_submission_is_never_left_reserved",
        "knowledge_evidence_ref_governed_controls",
        "knowledge_subject_lock_is_insert_only",
        "knowledge_proposal_mutates_controls_only",
        "knowledge_decision_is_append_only",
        "knowledge_assertion_uses_active_predicate_head",
        "knowledge_assertion_is_not_less_restrictive",
        "knowledge_assertion_mutates_controls_only",
        "knowledge_mutation_is_append_only",
        "knowledge_evidence_link_is_append_only",
        "knowledge_submission_evidence_is_append_only",
        "knowledge_trigger_event_is_append_only",
        "knowledge_checkpoint_advances_only",
        "knowledge_checkpoint_request_lifecycle",
        "knowledge_checkpoint_request_is_never_left_reserved",
    }
)

#: The thirteen triggers `3c8f1e2a5b74` installs. Four sit on tables it does not
#: create, which is what forward DDL is for: a trigger is not a `Table`
#: attribute, so it changes nothing an already-merged revision emits.
REVIEW_TRIGGERS: Final[frozenset[str]] = frozenset(
    {
        "an_assertion_cites_at_least_one_span",
        "a_span_link_leaves_its_assertion_cited",
        "an_accepted_proposal_names_a_real_assertion",
        "capture_proposals_are_never_deleted",
        "capture_proposals_updates_are_governed",
        "capture_spans_stay_immutable",
        "capture_proposal_spans_stay_immutable",
        "capture_review_cases_stay_immutable",
        "capture_review_decisions_stay_immutable",
        "capture_assertions_are_never_deleted",
        "capture_assertions_updates_are_governed",
        "capture_assertion_spans_stay_immutable",
        "capture_promotion_receipts_stay_immutable",
    }
)

#: The triggers the relationship-identity revision adds above this one. This is
#: explicit so a new trigger cannot disappear into a value derived from the
#: migration under test.
RELATIONSHIP_TRIGGERS: Final[frozenset[str]] = frozenset(
    {
        "identity_review_requires_candidates",
        "identity_resolution_requires_review",
        "identity_resolution_requires_exact_observations",
        "zz_identity_corrections_require_complete_final_state",
        "canonical_person_requires_resolution",
        "person_merge_requires_resolution",
        "observation_link_requires_current_resolution",
        "identity_resolutions_are_append_only",
        "relationship_organizations_are_append_only",
        "identity_observations_are_append_only",
        "unresolved_mentions_are_append_only",
        "identity_candidate_sets_are_append_only",
        "identity_candidate_members_are_append_only",
        "identity_review_cases_are_append_only",
        "identity_review_decisions_are_append_only",
        "resolution_observations_are_append_only",
        "relationship_evidence_is_governed",
        "relationship_evidence_observations_are_append_only",
        "relationship_aliases_match_observations",
        "relationship_affiliations_match_observations",
        "conversation_support_matches_participant",
        "conversation_participant_changes_are_governed",
        "conversation_participants_remain_supported",
        "conversation_observations_remain_supported",
        "observation_link_keeps_participants_supported",
        "relationship_memory_origin_stays_fixed",
        "relationship_memory_proposal_origin_stays_fixed",
        "relationship_memory_context_origin_stays_fixed",
    }
)

#: The exact native-source trigger inventory added above this revision. Restated
#: here so the global equality remains sensitive to both missing and unexpected
#: triggers while this test continues to prove its original span-trigger claim.
NATIVE_SOURCE_TRIGGERS: Final[frozenset[str]] = frozenset(
    {
        "source_version_evidence_is_append_only",
        "native_bridge_observations_is_append_only",
        "native_discovery_snapshots_is_append_only",
        "native_configuration_revisions_is_append_only",
        "native_configuration_buckets_is_append_only",
        "native_sync_runs_is_append_only",
        "native_bucket_runs_is_append_only",
        "native_checkpoints_is_append_only",
        "source_observations_is_append_only",
        "source_memberships_is_append_only",
        "native_watcher_simulations_is_append_only",
        "native_simulation_receipts_is_append_only",
        "native_live_activation_gates_is_append_only",
        "native_checkpoint_requires_current_predecessor",
        "native_simulation_requires_closed_transition",
        "native_configuration_requires_bucket",
        "native_configuration_bucket_matches_seal",
        "source_observation_requires_matching_version",
        "source_membership_requires_matching_contact_version",
        "source_evidence_requires_matching_object_kind",
        "native_account_requires_matching_provider",
        "native_bucket_requires_account_and_parent_scope",
        "native_bucket_run_requires_selected_bucket",
        "native_simulation_receipt_requires_exact_evidence",
        "native_run_requires_exact_frozen_inputs",
        "native_authority_allows_one_exact_consumption",
        "native_job_requires_exact_frozen_run",
        "native_checkpoint_requires_admitted_page",
    }
)

#: WP-27's two append-only triggers, on the managed-document plane's version and
#: lifecycle tables. Neither is deferred: they refuse an `UPDATE` or a `DELETE`
#: outright rather than at commit, and there is no multi-statement invariant for
#: them to wait for.
MANAGED_DOCUMENT_TRIGGERS: Final = (
    "managed_document_versions_are_append_only",
    "managed_document_lifecycle_is_append_only",
)

#: The two append-only triggers `9b2d5f8c3e01` installs on the context-run
#: tables. `c6f1a8d3e204` creates the preference tables without additional
#: triggers: events are append-only in application code, and the current
#: projection is folded in place. Neither trigger is deferred.
CONTEXT_TRIGGERS: Final[frozenset[str]] = frozenset(
    {
        "context_runs_are_append_only",
        "context_run_items_are_append_only",
    }
)

_CONSTRAINT = text(
    "SELECT pg_get_constraintdef(con.oid) FROM pg_constraint con "
    "JOIN pg_class rel ON rel.oid = con.conrelid "
    "JOIN pg_namespace n ON n.oid = rel.relnamespace "
    "WHERE n.nspname = :schema AND rel.relname = :table AND con.conname = :name"
)

#: Every closed-set constraint this chain emits from a declaration that a domain
#: enum also feeds, with the enum head must agree with. Checking two of these —
#: which is where the first pass left it — replaced the enum-to-CHECK coupling on
#: `capability` and `purpose` and replaced it with *nothing* on the other ten.
#: `audit_outcome_is_known` and `denial_reason_is_known` were the two the
#: independent reviewer measured as still live; the eight on the capture tables
#: are this package's own, and are frozen in `1a4c9e77b2d5` for the same reason.
#:
#: The `last_error_code` constraints are excluded deliberately: their column is
#: nullable, so `_admitted` cannot read a bare value set out of
#: `last_error_code IS NULL OR last_error_code IN (…)` without also parsing the
#: null branch. `test_the_public_error_codes_are_admitted_at_head` below covers
#: them by asking the server directly instead.
CHECKED_VOCABULARY: Final[tuple[tuple[str, str, frozenset[str]], ...]] = (
    (
        "audit_events",
        "capability_is_known",
        HEAD_CAPABILITIES_DECLARED_BY_DOMAIN
        | CAPABILITIES_ADMITTED_AHEAD_OF_THE_DOMAIN
        | lineage_admitted_ahead("capability")
        # Files workspace WP4: admitted by its revision, declared by WP5.
        | FILES_CAPABILITIES
        | admitted_ahead_of_the_domain("capability"),
    ),
    (
        "audit_events",
        "purpose_is_known",
        frozenset(p.value for p in Purpose)
        | PURPOSES_ADMITTED_AHEAD_OF_THE_DOMAIN
        | lineage_admitted_ahead("purpose")
        | FILES_PURPOSES
        | admitted_ahead_of_the_domain("purpose"),
    ),
    ("audit_events", "audit_outcome_is_known", frozenset(o.value for o in AuditOutcome)),
    ("audit_events", "denial_reason_is_known", frozenset(d.value for d in DenialReason)),
    (
        "capture_versions",
        "capture_classification_is_known",
        frozenset(c.value for c in Classification),
    ),
    (
        "capture_versions",
        "processing_policy_is_known",
        frozenset(p.value for p in ProcessingPolicy),
    ),
    (
        "capture_submissions",
        "capture_transport_is_known",
        frozenset(t.value for t in CaptureTransport),
    ),
    ("capture_submissions", "capture_method_is_known", frozenset(m.value for m in CaptureMethod)),
    ("capture_submissions", "capture_trust_state_is_known", frozenset(t.value for t in TrustState)),
    (
        "capture_submissions",
        "admission_result_is_known",
        frozenset(a.value for a in AdmissionResult),
    ),
    ("capture_jobs", "capture_job_state_is_known", frozenset(s.value for s in JobState)),
    # The thirteen `2b7e9f4c1a83` freezes, on the same terms and for the same
    # reason: each is restated as a literal inside that revision, so the
    # enum-to-CHECK coupling it broke is replaced by this claim rather than by
    # nothing.
    ("capture_stage_results", "capture_stage_is_known", frozenset(s.value for s in PipelineStage)),
    (
        "capture_stage_results",
        "capture_processing_state_is_known",
        frozenset(s.value for s in ProcessingState),
    ),
    ("capture_spans", "span_offset_basis_is_known", frozenset(b.value for b in OffsetBasis)),
    ("capture_spans", "span_role_is_known", frozenset(r.value for r in SpanRole)),
    ("capture_proposals", "proposal_type_is_known", frozenset(t.value for t in ProposalType)),
    ("capture_proposals", "proposal_state_is_known", frozenset(s.value for s in ProposalState)),
    ("capture_proposals", "proposal_risk_class_is_known", frozenset(r.value for r in RiskClass)),
    ("capture_proposals", "proposal_method_is_known", frozenset(m.value for m in ProposalMethod)),
    (
        "capture_proposals",
        "proposal_quarantine_reason_is_known",
        frozenset(r.value for r in ProposalQuarantineReason),
    ),
    (
        "capture_proposals",
        "a_missing_required_field_is_a_required_field",
        frozenset(f.value for f in ProposalField),
    ),
    (
        "capture_classifications",
        "capture_label_is_known",
        frozenset(label.value for label in CaptureLabel),
    ),
    (
        "capture_entity_mentions",
        "mention_entity_type_is_known",
        frozenset(e.value for e in EntityType),
    ),
    (
        "capture_entity_mentions",
        "mention_resolution_state_is_known",
        frozenset(r.value for r in ResolutionState),
    ),
    # The eight `3c8f1e2a5b74` freezes, on the same terms as the thirteen above.
    # `assertion_type_is_known` admits the same seven as `proposal_type_is_known`
    # and is a different constraint on a different table in a different revision:
    # an assertion carries its proposal's type forward, and both are frozen where
    # they are emitted, so neither tracks `ProposalType`.
    (
        "capture_review_decisions",
        "review_disposition_is_known",
        frozenset(d.value for d in Disposition),
    ),
    ("capture_assertions", "assertion_type_is_known", frozenset(t.value for t in ProposalType)),
    ("capture_assertions", "assertion_state_is_known", frozenset(s.value for s in AssertionState)),
    (
        "capture_context_links",
        "context_link_target_type_is_known",
        frozenset(t.value for t in ContextLinkTarget),
    ),
    (
        "capture_context_links",
        "context_link_role_is_known",
        frozenset(r.value for r in ContextLinkRole),
    ),
    (
        "capture_context_links",
        "context_link_authority_state_is_known",
        frozenset(a.value for a in ContextLinkAuthority),
    ),
    (
        "capture_conversations",
        "conversation_event_state_is_known",
        frozenset(s.value for s in ConversationState),
    ),
    (
        "capture_conversations",
        "conversation_channel_is_known",
        frozenset(c.value for c in ConversationChannel),
    ),
    # G1-MG-013: the five closed sets the Record Event revision freezes on the
    # feed, on the same terms: each is a literal in that revision, so a later
    # enum member without a forward `ALTER` is caught here.
    (
        "record_events",
        "a_record_event_family_is_known",
        frozenset(RecordEventFamily) | admitted_ahead("record_event_family"),
    ),
    ("record_events", "a_record_event_kind_is_known", frozenset(RecordEventKind)),
    ("record_events", "a_record_event_actor_class_is_known", frozenset(RecordEventActorClass)),
    ("record_events", "a_record_event_classification_is_known", frozenset(Classification)),
    ("record_events", "a_record_event_authority_is_known", frozenset(RecordEventAuthority)),
)


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"))


def test_the_capture_revision_is_in_the_chain_on_the_enrollment_objects_revision() -> None:
    """Guards the rest of this module: an absent revision would create nothing."""
    script = ScriptDirectory.from_config(_config())
    assert CAPTURE_REVISION in {entry.revision for entry in script.walk_revisions()}
    assert script.get_revision(CAPTURE_REVISION).down_revision == ENROLLMENT_OBJECTS_REVISION


def test_the_frozen_vocabulary_is_a_strict_subset_of_the_domains() -> None:
    """Guard the two literals above: equal sets would make the stop-at test vacuous.

    If the domain ever shrank back to the historical eight, "the revision emits
    the frozen eight" and "the revision emits whatever the enum says" would be
    the same assertion, and the test below would pass on a re-coupled revision.
    This is what says the two are distinguishable at all.
    """
    assert {c.value for c in Capability} > FROZEN_CAPABILITIES
    assert {p.value for p in Purpose} > FROZEN_PURPOSES
    assert len(FROZEN_CAPABILITIES) == 8
    assert len(FROZEN_PURPOSES) == 7


def test_the_schema_ahead_gap_matches_the_knowledge_wp_head() -> None:
    """The `D-81` gap is exactly the Knowledge contract's current row (KLP-AC-124/132).

    WP-8 emptied the gap; KLP-WP-02 reopens it deliberately, and only through
    `tests/schema/knowledge_schema_ahead_contract.py`. The two constants above are
    that row, the row is disjoint from the domain (a name the domain declares is
    not "ahead" of it), and it is empty once the head reaches `wp06`.
    """
    row = GAP_ROWS[KNOWLEDGE_WP_HEAD]
    assert row["capability"] == CAPABILITIES_ADMITTED_AHEAD_OF_THE_DOMAIN
    assert row["purpose"] == PURPOSES_ADMITTED_AHEAD_OF_THE_DOMAIN
    assert not CAPABILITIES_ADMITTED_AHEAD_OF_THE_DOMAIN & HEAD_CAPABILITIES_DECLARED_BY_DOMAIN
    assert not PURPOSES_ADMITTED_AHEAD_OF_THE_DOMAIN & {p.value for p in Purpose}
    assert all(not values for values in GAP_ROWS["wp06"].values())
    assert {c.value for c in Capability} and {p.value for p in Purpose}
    # KLP-WP-05 (KLP-AC-132 wp05 row): the capability and Purpose gaps are closed;
    # only the WP-06 context-plane and source-authority gaps remain.
    if KNOWLEDGE_WP_HEAD in {"wp05", "wp06"}:
        assert not CAPABILITIES_ADMITTED_AHEAD_OF_THE_DOMAIN
        assert not PURPOSES_ADMITTED_AHEAD_OF_THE_DOMAIN
        assert row["record_event_family"] == frozenset()
    # The row is measured, not merely restated: what the chain's latest audit
    # restatement freezes, minus what the domain declares, is exactly the row.
    # Bumping `KNOWLEDGE_WP_HEAD` before the domain declares the members its next
    # row drops (or declaring them without the bump) reddens here, in FAST.
    # The record lineage S1 revision admits its names ahead of the domain on the
    # same terms (`tests/schema/lineage_schema_ahead_contract.py`).
    frozen_capabilities, frozen_purposes = _latest_frozen_audit_vocabulary()
    # Files workspace WP4 admits the `files.*` names ahead of the domain on its
    # own terms (`tests/schema/files_workspace_vocabulary_contract.py`), set aside
    # here whether or not the domain declares them yet (WP5).
    frozen_capabilities -= FILES_CAPABILITIES
    frozen_purposes -= FILES_PURPOSES
    # P6 XER import S7-2 admits its S7-4 names ahead of the domain on the same
    # terms (`tests/schema/vocabulary_admissions.py`).
    frozen_capabilities -= admitted_ahead_of_the_domain("capability")
    frozen_purposes -= admitted_ahead_of_the_domain("purpose")
    assert frozen_capabilities - HEAD_CAPABILITIES_DECLARED_BY_DOMAIN == row[
        "capability"
    ] | lineage_admitted_ahead("capability")
    assert frozen_purposes - {p.value for p in Purpose} == row["purpose"] | lineage_admitted_ahead(
        "purpose"
    )


def _latest_frozen_audit_vocabulary() -> tuple[frozenset[str], frozenset[str]]:
    """The AT literals of the head-most revision that restates both audit sets."""
    script = ScriptDirectory.from_config(_config())
    for entry in script.walk_revisions():
        source = Path(str(entry.path)).read_text(encoding="utf-8")
        literals = {}
        for constant in ("_CAPABILITIES_AT_THIS_REVISION", "_PURPOSES_AT_THIS_REVISION"):
            found = re.search(rf"^{constant}: Final = \((.*?)^\)", source, re.M | re.S)
            if found is None:
                break
            literals[constant] = frozenset(re.findall(r"'([^']+)'", found.group(1)))
        else:
            return (
                literals["_CAPABILITIES_AT_THIS_REVISION"],
                literals["_PURPOSES_AT_THIS_REVISION"],
            )
    raise AssertionError("no revision restates both audit vocabularies")


def _admitted(engine: Engine, constraint: str, table: str = "audit_events") -> frozenset[str]:
    """The values one closed-set constraint admits.

    Read out of the *server* rather than out of the revision, and parsed from
    `pg_get_constraintdef`, so this is what a row would actually be checked
    against rather than what the file that wrote it says.
    """
    with engine.connect() as connection:
        definition = connection.execute(
            _CONSTRAINT, {"schema": SCHEMA, "table": table, "name": constraint}
        ).scalar_one()
    return frozenset(re.findall(r"'([^']+)'::text", str(definition)))


def _tables(engine: Engine) -> set[str]:
    with engine.connect() as connection:
        return set(
            connection.execute(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = :schema AND table_type = 'BASE TABLE'"
                ),
                {"schema": SCHEMA},
            ).scalars()
        )


@pytest.mark.database
def test_stopping_at_the_audit_revision_emits_the_frozen_vocabulary(
    disposable_database: str,
) -> None:
    """The whole argument for editing a merged migration, as an assertion.

    A database taken to `9c6b4a18ed72` and no further receives the eight
    capabilities and seven purposes that revision emitted when it merged — not
    the twelve and nine the domain declares today. Reddening here means an
    already-merged revision has started denoting a second schema, which is what
    `D-48` refuses and what the standing rule in that file forbids.
    """
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), AUDIT_REVISION)

        assert _admitted(engine, "capability_is_known") == FROZEN_CAPABILITIES
        assert _admitted(engine, "purpose_is_known") == FROZEN_PURPOSES
        # The other two closed sets on the same table, in the same revision.
        # These are the ones the independent reviewer measured as still derived
        # after the first pass at this freeze: a planted `DenialReason` member
        # changed what an already-merged revision emitted, and nothing reddened.
        # They are frozen literals now, and this is what says so against a
        # server rather than against the file that wrote them.
        assert _admitted(engine, "audit_outcome_is_known") == FROZEN_AUDIT_OUTCOMES
        assert _admitted(engine, "denial_reason_is_known") == FROZEN_DENIAL_REASONS
        # The control: the capture tables do not exist yet, so the four sets
        # above are the state of a database that stopped short of this package
        # rather than one that ran it and was then narrowed.
        assert not CAPTURE_TABLES & _tables(engine)

        command.downgrade(_config(), "base")
    finally:
        engine.dispose()


@pytest.mark.database
def test_head_admits_exactly_the_vocabulary_the_domain_declares(
    disposable_database: str,
) -> None:
    """The checked claim that replaces the coupling `D-69` broke.

    Equality in both directions and against both enums. A capability added to
    the domain without an `ALTER` fails the first half; an `ALTER` that widened
    the constraint past the domain fails the second. No existing test could
    catch the first, because every test builds its database from scratch and a
    fresh database used to receive whatever the enum said.
    """
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), "head")

        for table, constraint, expected in CHECKED_VOCABULARY:
            assert _admitted(engine, constraint, table) == expected, f"{table}.{constraint}"
        # The control, in the same test: the four `audit_events` sets are not all
        # equal to each other, so eleven passing equalities cannot be one
        # equality repeated eleven times against a `_admitted` that returned the
        # same thing every time.
        assert len({values for _, _, values in CHECKED_VOCABULARY}) >= 8

        command.downgrade(_config(), "base")
    finally:
        engine.dispose()


@pytest.mark.database
def test_the_public_error_codes_are_admitted_at_head(
    disposable_database: str,
) -> None:
    """The two nullable closed sets, which `_admitted` cannot read plainly.

    `jobs.last_error_code` and `capture_jobs.last_error_code` are constrained by
    `... IS NULL OR ... IN (…)`, and both track `ErrorCode`. The capture one is
    frozen in `1a4c9e77b2d5`; the `jobs` one is `D-81` allowlist row 5, still
    derived and deliberately not edited here. Both must admit the eleven public
    codes at head, and this asserts it against the server so that a twelfth code
    added without a migration is caught rather than assumed.
    """
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), "head")

        codes = {code.value for code in ErrorCode}
        assert len(codes) == 11
        assert _admitted(engine, "last_error_code_is_a_public_error_code", "jobs") == codes
        assert (
            _admitted(engine, "capture_job_error_code_is_a_public_error_code", "capture_jobs")
            == codes
        )

        command.downgrade(_config(), "base")
    finally:
        engine.dispose()


@pytest.mark.database
def test_the_capture_revision_runs_empty_to_head_and_head_to_empty(
    disposable_database: str,
) -> None:
    """Reversible, and reversible including what a table drop does not take.

    The trigger goes with its table. The trigger *function* does not, and
    `7e5a1fb93d62` drops the schema with `RESTRICT`, so a function left behind
    makes `downgrade base` fail at a revision written before this one existed.
    The residue check is therefore on routines and schemas, not only on tables.
    """
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), "head")

        assert _tables(engine) >= CAPTURE_TABLES
        with engine.connect() as connection:
            triggers = set(
                connection.execute(
                    text("SELECT tgname FROM pg_trigger WHERE NOT tgisinternal")
                ).scalars()
            )
            routines = set(
                connection.execute(
                    text(
                        "SELECT p.proname FROM pg_proc p JOIN pg_namespace n "
                        "ON n.oid = p.pronamespace WHERE n.nspname = :schema"
                    ),
                    {"schema": SCHEMA},
                ).scalars()
            )
        assert IMMUTABILITY_TRIGGER in triggers
        assert IMMUTABILITY_FUNCTION in routines

        command.downgrade(_config(), "base")

        with engine.connect() as connection:
            remaining = set(connection.execute(text("SELECT nspname FROM pg_namespace")).scalars())
            left = set(
                connection.execute(
                    text("SELECT tgname FROM pg_trigger WHERE NOT tgisinternal")
                ).scalars()
            )
        assert SCHEMA not in remaining
        assert left == set()
    finally:
        engine.dispose()


@pytest.mark.database
def test_downgrading_this_revision_restores_the_previous_vocabulary(
    disposable_database: str,
) -> None:
    """A downgrade puts the constraint back to what the revision below denotes.

    Not to what the domain says today, which is the trap: reading the enum on
    the way down would leave a database at `af3d35efb9c0` holding a constraint
    that revision never described, which is the same defect as the one this
    package fixed, pointed the other way.
    """
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), "head")
        assert _admitted(engine, "capability_is_known") == (
            HEAD_CAPABILITIES_DECLARED_BY_DOMAIN
            | CAPABILITIES_ADMITTED_AHEAD_OF_THE_DOMAIN
            | lineage_admitted_ahead("capability")
            | FILES_CAPABILITIES
            | admitted_ahead_of_the_domain("capability")
        )

        command.downgrade(_config(), ENROLLMENT_OBJECTS_REVISION)

        assert _admitted(engine, "capability_is_known") == FROZEN_CAPABILITIES
        assert _admitted(engine, "purpose_is_known") == FROZEN_PURPOSES
        assert not CAPTURE_TABLES & _tables(engine)
        # The control: the tables the revisions below created are still there, so
        # the downgrade removed this revision's work and not the schema.
        assert len(_tables(engine)) == 10

        command.upgrade(_config(), "head")
        assert _tables(engine) >= CAPTURE_TABLES

        command.downgrade(_config(), "base")
    finally:
        engine.dispose()


@pytest.mark.database
def test_stopping_at_the_capture_revision_emits_the_twelve_it_merged_with(
    disposable_database: str,
) -> None:
    """`D-91`, as an assertion against a server rather than as an argument.

    A database taken to `1a4c9e77b2d5` and no further receives the capability
    vocabulary that revision emitted on the day it merged, not the one the
    domain declares now — and head receives the current one. Both halves are here
    because either alone is satisfied by a chain that never widened anything:
    the first by a freeze that also froze head, and the second by a revision
    that re-derived from the enum.

    **This is the assertion that catches a capability added without an `ALTER`,
    and no other test can.** Every test builds its database from scratch, so a
    further member with no forward `ALTER` leaves every one of them green and is
    refused by the stored constraint on the first audited request in the field.
    """
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), CAPTURE_REVISION)
        assert _admitted(engine, "capability_is_known") == CAPABILITIES_AT_THE_CAPTURE_REVISION
        assert not PROPOSAL_TABLES & _tables(engine)

        command.upgrade(_config(), "head")
        admitted_at_head = (
            HEAD_CAPABILITIES_DECLARED_BY_DOMAIN
            | CAPABILITIES_ADMITTED_AHEAD_OF_THE_DOMAIN
            | lineage_admitted_ahead("capability")
            | FILES_CAPABILITIES
            | admitted_ahead_of_the_domain("capability")
        )
        assert _admitted(engine, "capability_is_known") == admitted_at_head
        assert _tables(engine) >= PROPOSAL_TABLES
        # The two vocabularies differ by exactly the capability WP-7 added and
        # the two WP-8 capabilities widened by `3c8f1e2a5b74`, so the equality
        # above is a measurement rather than a tautology. The schema-ahead gap
        # is empty now that WP-8 has declared both names in the domain.
        assert (
            admitted_at_head - CAPABILITIES_AT_THE_CAPTURE_REVISION
            == CAPABILITIES_ADDED_AFTER_THE_CAPTURE_REVISION
        )

        command.downgrade(_config(), "base")
    finally:
        engine.dispose()


@pytest.mark.database
def test_head_indexes_capture_text_with_the_configuration_the_predicate_uses(
    disposable_database: str,
) -> None:
    """The index and the predicate are one decision recorded in two files.

    PostgreSQL matches a functional index by expression tree, so a mismatch
    between the configuration the revision wrote and the one
    `persistence.capture_search` compiles **breaks silently**: the query drops
    to a sequential scan and still returns correct rows. Reading the stored
    definition back is what makes the equality checked.

    The control is the second assertion: the extraction plane's index is built
    over `english`, so "the definition names a configuration" is not satisfied
    by every index in the schema.
    """
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), "head")
        with engine.connect() as connection:
            definitions = dict(
                connection.execute(
                    text(
                        "SELECT i.relname, pg_get_indexdef(x.indexrelid) FROM pg_index x "
                        "JOIN pg_class i ON i.oid = x.indexrelid "
                        "JOIN pg_class c ON c.oid = x.indrelid "
                        "JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE n.nspname = :schema"
                    ),
                    {"schema": SCHEMA},
                ).all()
            )
        capture_index = definitions[SEARCH_INDEX]
        assert f"to_tsvector('{SEARCH_CONFIG}'::regconfig, content)" in capture_index
        assert "USING gin" in capture_index
        assert f"'{SEARCH_CONFIG}'::regconfig" not in definitions["extractions_full_text"]

        command.downgrade(_config(), "base")
    finally:
        engine.dispose()


@pytest.mark.database
def test_the_span_cardinality_triggers_are_deferred_and_leave_no_residue(
    disposable_database: str,
) -> None:
    """`D-98`, both halves: the trigger is deferred, and its function reverses.

    `7e5a1fb93d62` drops the schema with `RESTRICT`, so a `CREATE FUNCTION` this
    revision leaves behind fails `downgrade base` at a revision written before
    it existed — the failure `1a4c9e77b2d5` had to add an explicit `DROP
    FUNCTION` for. Two triggers share one function here, so there are two
    dependencies to drop and one function to drop after them.

    `DEFERRABLE INITIALLY DEFERRED` is asserted from the stored definition, not
    from the file: a constraint trigger checked per statement would refuse the
    proposal insert that precedes its own link rows, so the deferral is what
    makes the rule expressible at all.
    """
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), "head")
        with engine.connect() as connection:
            triggers = dict(
                connection.execute(
                    text(
                        "SELECT t.tgname, pg_get_triggerdef(t.oid, true) FROM pg_trigger t "
                        "JOIN pg_class c ON c.oid = t.tgrelid "
                        "JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE NOT t.tgisinternal AND n.nspname = :schema"
                    ),
                    {"schema": SCHEMA},
                ).all()
            )
        assert set(triggers) == {
            IMMUTABILITY_TRIGGER,
            "a_proposal_cites_at_least_one_span",
            "a_span_link_leaves_its_proposal_cited",
            *REVIEW_TRIGGERS,
            *RELATIONSHIP_TRIGGERS,
            *NATIVE_SOURCE_TRIGGERS,
            *MANAGED_DOCUMENT_TRIGGERS,
            *CONTEXT_TRIGGERS,
            # The Intelligence Artifact plane's own append-only and body-protection
            # triggers, which this inventory must name for the equality to stay an
            # equality rather than quietly becoming a subset.
            "intelligence_artifacts_protect_body",
            "intelligence_commit_receipts_are_append_only",
            "intelligence_pipeline_dependencies_are_append_only",
            "intelligence_provenance_refs_are_append_only",
            # The report type registry's rows are immutable on the plane's own
            # append-only function.
            "intelligence_report_types_are_append_only",
            # The Relationship Memory plane's two append-only triggers, named for
            # the same reason as the report plane's above.
            "relationship_memory_versions_are_append_only",
            "relationship_memory_decisions_are_append_only",
            # The entity plane's two ledgers (WP-RI-A-01), on their own trigger
            # function rather than the memory plane's, so dropping one plane's
            # trigger cannot silently disarm the other's.
            "entity_mutation_events_are_append_only",
            "entity_resolution_decisions_are_append_only",
            # And `WP-RI-B-06`'s effect ledger, on a trigger function of its own
            # for the same reason: dropping one plane's trigger must not silently
            # disarm another's. The operations table beside it is deliberately
            # *not* append-only -- it goes `in_progress` to `completed`, which is
            # what makes a crashed apply legible rather than indistinguishable
            # from a finished one.
            "entity_identity_effects_are_append_only",
            # `b727e870d45e`'s ambiguity settlements, on a third function of its
            # own for the same reason, and the entity plane's review ledger,
            # which carried no trigger at all until that revision -- its sibling
            # `relationship_memory_decisions_are_append_only` had held one since
            # `f1c6b904a2d7`, so a reviewer's entity disposition was the one
            # review decision in the schema that anything holding the connection
            # could edit.
            "identity_ambiguity_settlements_are_append_only",
            "entity_proposal_review_decisions_are_append_only",
            "relationship_write_requests_complete_once",
            "relationship_write_requests_finish_in_transaction",
            "relationship_write_request_evidence_is_append_only",
            "goodnotes_page_versions_are_immutable",
            "goodnotes_region_proposals_are_immutable",
            "goodnotes_source_snapshots_are_immutable",
            "goodnotes_page_positions_are_immutable",
            "goodnotes_note_revisions_are_immutable",
            "goodnotes_run_note_changes_are_immutable",
            "goodnotes_semantic_proposals_are_immutable",
            "goodnotes_entity_associations_are_immutable",
            "goodnotes_delivery_receipts_are_immutable",
            "goodnotes_delivery_attempts_are_immutable",
            "goodnotes_pull_sessions_are_immutable",
            "goodnotes_pull_claims_are_immutable",
            "goodnotes_pull_assignments_are_immutable",
            "goodnotes_pull_completions_are_immutable",
            "goodnotes_semantic_review_decisions_are_immutable",
            "goodnotes_semantic_promotion_receipts_are_immutable",
            "project_constraint_revisions_are_immutable",
            "project_constraint_revision_parties_are_immutable",
            "project_constraint_history_are_immutable",
            "constraint_category_history_are_immutable",
            "constraint_project_settings_history_are_immutable",
            "constraint_sync_resolution_history_is_append_only",
            "capture_labels_are_append_only",
            # WP-TUX-01. `de5ec1c65857` installs the append-only guard on
            # `knowledge.task_comments` using the same trigger pattern as
            # `capture_labels`; name it so the equality stays an equality.
            "task_comments_are_append_only",
            # WP-MTG-04. The Meeting records revision installs its three
            # append-only ledgers and the write-request complete-once transition,
            # each over its own function; name them so the equality stays one.
            "meeting_history_rows_are_append_only",
            "meeting_note_versions_are_append_only",
            # ADR-020. The Meeting prep revision installs the same append-only
            # guard over its own function.
            "meeting_prep_versions_are_append_only",
            # MPI-DDEP 07. The prep service revision lets a research record name only
            # its own writer, and refuses its change, its removal and a TRUNCATE.
            "a_research_record_names_its_writer",
            "a_research_record_stays",
            "research_records_are_not_truncated",
            # Communications intelligence WP2. The provider binding revision
            # installs identity immutability and the one-kind-per-UID guard on
            # the occurrence bindings, append-only on the series bindings, and a
            # TRUNCATE refusal on each, over its own functions.
            "meeting_provider_binding_identity_is_immutable",
            "meeting_provider_binding_kind_is_exclusive",
            "meeting_series_provider_bindings_are_append_only",
            "meeting_series_provider_bindings_refuse_truncate",
            "meeting_provider_bindings_refuse_truncate",
            # Communications intelligence WP3a. The ingestion revision installs a
            # named-mutable-column guard on five tables, an append-only guard on
            # the other seven and a TRUNCATE refusal on all twelve.
            "ingest_sources_change_only_enabled",
            "ingest_snapshots_finalize_once",
            "ingest_snapshot_paths_supersede_once",
            "ingest_runs_finish_once",
            "communication_messages_change_only_their_projection",
            "ingest_run_snapshots_are_append_only",
            "ingest_coverage_windows_are_append_only",
            "communication_mailbox_items_are_append_only",
            "communication_observations_are_append_only",
            "communication_participants_are_append_only",
            "communication_identifiers_are_append_only",
            "communication_quarantine_are_append_only",
            "ingest_sources_refuse_truncate",
            "ingest_snapshots_refuse_truncate",
            "ingest_snapshot_paths_refuse_truncate",
            "ingest_runs_refuse_truncate",
            "ingest_run_snapshots_refuse_truncate",
            "ingest_coverage_windows_refuse_truncate",
            "communication_messages_refuse_truncate",
            "communication_mailbox_items_refuse_truncate",
            "communication_observations_refuse_truncate",
            "communication_participants_refuse_truncate",
            "communication_identifiers_refuse_truncate",
            "communication_quarantine_refuse_truncate",
            # Communications intelligence WP3b. The meeting sync revision installs
            # the publication's apply-once guard, an append-only guard on the
            # other four tables, a TRUNCATE refusal on all five and the binding
            # origin guard.
            "meeting_sync_publications_apply_once",
            "meeting_sync_events_are_append_only",
            "meeting_provider_review_marks_are_append_only",
            "meeting_provider_reconciliation_passes_are_append_only",
            "meeting_provider_key_tombstones_are_append_only",
            "meeting_sync_publications_refuse_truncate",
            "meeting_sync_events_refuse_truncate",
            "meeting_provider_review_marks_refuse_truncate",
            "meeting_provider_reconciliation_passes_refuse_truncate",
            "meeting_provider_key_tombstones_refuse_truncate",
            "meeting_provider_binding_origin_is_immutable",
            # Project reports WP3P. The project report evidence revision installs
            # an append-only guard on eleven tables, the binding pointer's
            # named-mutable guard, four BEFORE INSERT guards (the two
            # supersede-an-existing-row guards, the pointer's insert guard and
            # the cross-check role guard) and a TRUNCATE refusal on all twelve.
            "project_report_binding_revisions_are_append_only",
            "project_report_filter_declarations_are_append_only",
            "project_report_snapshots_are_append_only",
            "project_report_rows_are_append_only",
            "project_report_derivations_are_append_only",
            "project_report_row_roles_are_append_only",
            "project_report_records_are_append_only",
            "project_report_lines_are_append_only",
            "project_report_line_values_are_append_only",
            "project_report_stated_totals_are_append_only",
            "project_report_cross_checks_are_append_only",
            "project_report_bindings_move_only_forward",
            "project_report_binding_revisions_supersede_an_existing_one",
            "project_report_derivations_supersede_an_existing_one",
            "project_report_bindings_name_an_unsuperseded_revision",
            "project_report_cross_checks_keep_their_roles",
            "project_report_binding_revisions_refuse_truncate",
            "project_report_filter_declarations_refuse_truncate",
            "project_report_bindings_refuse_truncate",
            "project_report_snapshots_refuse_truncate",
            "project_report_rows_refuse_truncate",
            "project_report_derivations_refuse_truncate",
            "project_report_row_roles_refuse_truncate",
            "project_report_records_refuse_truncate",
            "project_report_lines_refuse_truncate",
            "project_report_line_values_refuse_truncate",
            "project_report_stated_totals_refuse_truncate",
            "project_report_cross_checks_refuse_truncate",
            # P6 XER import S7-2 (`d8383150cf72`): append-only, TRUNCATE, per-run
            # insert, activity link and capture chain guards.
            "schedule_p6_snapshots_are_append_only",
            "schedule_p6_capture_events_are_append_only",
            "schedule_p6_projects_are_append_only",
            "schedule_p6_wbs_are_append_only",
            "schedule_p6_relationships_are_append_only",
            "schedule_p6_calendars_are_append_only",
            "schedule_p6_field_values_are_append_only",
            "schedule_p6_observed_fields_are_append_only",
            "schedule_p6_snapshots_refuse_truncate",
            "schedule_p6_capture_events_refuse_truncate",
            "schedule_p6_projects_refuse_truncate",
            "schedule_p6_wbs_refuse_truncate",
            "schedule_p6_activities_refuse_truncate",
            "schedule_p6_relationships_refuse_truncate",
            "schedule_p6_calendars_refuse_truncate",
            "schedule_p6_field_values_refuse_truncate",
            "schedule_p6_observed_fields_refuse_truncate",
            "schedule_p6_projects_are_stored_while_their_run_runs",
            "schedule_p6_wbs_are_stored_while_their_run_runs",
            "schedule_p6_relationships_are_stored_while_their_run_runs",
            "schedule_p6_calendars_are_stored_while_their_run_runs",
            "schedule_p6_field_values_are_stored_while_their_run_runs",
            "schedule_p6_observed_fields_are_stored_while_their_run_runs",
            "a_p6_activity_changes_only_by_linking",
            "a_p6_capture_event_extends_its_chain",
            "refuse_smoke_retirement_change",
            "refuse_smoke_retirement_truncate",
            # Communications WP-MS1 (`dfbe616e7ccd`): append-only and TRUNCATE
            # refusal on the two signal tables.
            "communication_observation_signals_are_append_only",
            "communication_signal_passes_are_append_only",
            "communication_observation_signals_refuse_truncate",
            "communication_signal_passes_refuse_truncate",
            # Communications WP-MS2 (`4c1d7e0b9a52`): the named-mutable guard
            # and TRUNCATE refusal on the three status tables.
            "communication_status_messages_change_only_their_projection",
            "communication_status_conversations_change_only_their_projection",
            "communication_status_state_change_only_their_projection",
            "communication_status_messages_refuse_truncate",
            "communication_status_conversations_refuse_truncate",
            "communication_status_state_refuse_truncate",
            # Communications WP-MS3 (`e8c38d87a8c4`): the append-only guard and
            # TRUNCATE refusal on the override events.
            "communication_status_override_events_are_append_only",
            "communication_status_override_events_refuse_truncate",
            "meeting_series_history_rows_are_append_only",
            "meeting_write_requests_complete_once",
            # WP-RE-01. The Record Event revision installs the feed's append-only
            # guard over its own function; name it so the equality stays one.
            "record_events_are_append_only",
            # CRL-WP-03. The Capture lifecycle revision installs one append-only
            # guard per ledger, each over its own function.
            "capture_lifecycle_events_are_append_only",
            "capture_lifecycle_receipts_are_append_only",
            # RE-DBH-01. The TRUNCATE-refusal revision adds one statement-level
            # BEFORE TRUNCATE refusal on each Record Event relation. They are
            # defense in depth beside the privilege boundary, and this inventory
            # names them so the equality stays an equality.
            "record_events_refuse_truncate",
            "record_event_sequences_refuse_truncate",
            # KLP-WP-02. The Knowledge revision `6734f039f7a6` installs nineteen
            # triggers over the fourteen `knowledge_*` tables, two of them
            # deferred constraint triggers; name them so the equality stays one.
            *KNOWLEDGE_TRIGGERS,
            # Record lineage S1. Its revision installs append-only and
            # TRUNCATE refusals, the commit checks and transitions of its eight
            # tables, and its guards on the existing Situation, Project-link and
            # linked native tables; name them so the equality stays one.
            *LINEAGE_TRIGGERS,
            # PREPLOOP WP2/WP3. `9f3c7d2e5a18` installs an append-only guard and
            # a TRUNCATE refusal on each of the prep plans, runs and items.
            "prep_plans_are_append_only",
            "prep_plans_refuse_truncate",
            "prep_runs_are_append_only",
            "prep_runs_refuse_truncate",
            "prep_items_are_append_only",
            "prep_items_refuse_truncate",
            # PREPLOOP WP4. `4b8e1d6c2f90` installs the same pair on the prep
            # grades and the operator's rulings.
            "prep_grades_are_append_only",
            "prep_grades_refuse_truncate",
            "prep_review_rulings_are_append_only",
            "prep_review_rulings_refuse_truncate",
            # PREPLOOP WP5/WP6. `5c1e7a9d3b42` installs the pair on the gap
            # searches, gap reports and lesson events, and a delete refusal and
            # a TRUNCATE refusal on the lessons.
            "prep_gap_searches_are_append_only",
            "prep_gap_searches_refuse_truncate",
            "prep_gap_reports_are_append_only",
            "prep_gap_reports_refuse_truncate",
            "prep_lesson_events_are_append_only",
            "prep_lesson_events_refuse_truncate",
            "prep_lessons_are_never_deleted",
            "prep_lessons_refuse_truncate",
            # WP-RMNT-1. `e3b7a1c95d20` installs an append-only guard and a
            # TRUNCATE refusal on the notebook read pages and transcriptions.
            "meeting_notebook_read_pages_are_append_only",
            "meeting_notebook_read_pages_refuse_truncate",
            "meeting_notebook_transcriptions_are_append_only",
            "meeting_notebook_transcriptions_refuse_truncate",
            # SCI-WP03 slice 2. `7a4c2e9b5d13` makes the three situation ledger
            # tables append-only and refuses TRUNCATE on each.
            *(
                f"{table}_{guard}"
                for table in (
                    "sci_situation_roots",
                    "sci_situation_revisions",
                    "sci_situation_dispositions",
                )
                for guard in ("are_append_only", "refuse_truncate")
            ),
            # WP-PDI-14. `9c4e2a7f1b3d` makes the association records
            # append-only and refuses TRUNCATE.
            "project_document_associations_are_append_only",
            "project_document_associations_refuse_truncate",
        }
        for name in ("a_proposal_cites_at_least_one_span", "a_span_link_leaves_its_proposal_cited"):
            assert "CONSTRAINT TRIGGER" in triggers[name]
            assert "DEFERRABLE INITIALLY DEFERRED" in triggers[name]
        # The control: the immutability trigger is not deferred, so the two
        # assertions above are about these triggers rather than about every
        # trigger the schema carries.
        assert "DEFERRABLE" not in triggers[IMMUTABILITY_TRIGGER]

        command.downgrade(_config(), "base")

        with engine.connect() as connection:
            relations = set(
                connection.execute(
                    text(
                        "SELECT n.nspname || '.' || c.relname FROM pg_class c "
                        "JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE n.nspname NOT LIKE 'pg\\_%' "
                        "AND n.nspname <> 'information_schema' "
                        "AND c.relkind IN ('r', 'v', 'm', 'p', 'f', 'S')"
                    )
                ).scalars()
            )
            routines = set(
                connection.execute(
                    text(
                        "SELECT n.nspname || '.' || p.proname FROM pg_proc p "
                        "JOIN pg_namespace n ON n.oid = p.pronamespace "
                        "WHERE n.nspname NOT LIKE 'pg\\_%' "
                        "AND n.nspname <> 'information_schema'"
                    )
                ).scalars()
            )
        assert relations == {"public.alembic_version"}
        assert routines == set()
    finally:
        engine.dispose()


@pytest.fixture
def disposable_database(empty_database_url: str) -> str:
    """Empty disposable catalog; migration tests still drive Alembic themselves."""
    return empty_database_url
