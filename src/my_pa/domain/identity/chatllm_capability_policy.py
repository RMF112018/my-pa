"""Exhaustive ChatLLM full-data-management capability policy.

Every public Capability has exactly one classification. A new enum member
without an explicit entry fails import. This module does not grant authority,
publish MCP tools, or mutate remote grants.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from my_pa.domain.identity.operation import Capability

#: v27 is WP-SUS-2's standup signals; v28 is PREPLOOP WP2/WP3's four prep names;
#: v29 is PREPLOOP WP4's six review names; v30 is PREPLOOP WP5/WP6's five gap,
#: lesson and trend names (the lesson veto is control-plane excluded); v31 and
#: v32 are reserved for WP-ELR-2 and WP-ELR-3 (not on main at this writing);
#: v33 is WP-RMNT-1's three notebook transcription names; v34 is v33 plus
#: WP-ELR-2a's `knowledge.entity_links.read` (it ships after v33 is live, so it
#: takes the next number rather than reserved v31); v35 is v34 plus WP-PDI-3's
#: eight `project_documents.*` reads (agreed with the v35 reservation); v36 is
#: v35 plus WP-CITE's `records.cite` (claimed for WP-CITE by the Manager); v37 is
#: v36 plus WP-NIX-2's `project_documents.register` and `.corpus_search`;
#: v38 is v37 plus BWFP WP6's five `files.publication.*` names; v39 is v38 plus
#: BWFP WP7's `files.publication.monitor`; v40 is v39 plus EIX-2's
#: `project_documents.facts` and `.document` (claimed for EIX-2 on the board).
CHATLLM_DATA_PROFILE_VERSION: Final = "chatllm-data-v40"


class ChatLLMCapabilityClass(StrEnum):
    DATA_REQUIRED = "CHATLLM_DATA_REQUIRED"
    DATA_CONDITIONAL = "CHATLLM_DATA_CONDITIONAL"
    COMPATIBILITY_ONLY = "CHATLLM_COMPATIBILITY_ONLY"
    CONTROL_PLANE_EXCLUDED = "CHATLLM_CONTROL_PLANE_EXCLUDED"
    OPERATOR_DECISION_REQUIRED = "CHATLLM_OPERATOR_DECISION_REQUIRED"
    RETIRED = "CHATLLM_RETIRED"


class ChatLLMCompositionPrerequisite(StrEnum):
    ALWAYS = "ALWAYS"
    MANAGED_DOCUMENTS = "MANAGED_DOCUMENTS"
    RELATIONSHIP_INTELLIGENCE = "RELATIONSHIP_INTELLIGENCE"
    RELATIONSHIP_MEMORY = "RELATIONSHIP_MEMORY"
    CONSTRAINTS = "CONSTRAINTS"
    KNOWLEDGE_ASSERTIONS = "KNOWLEDGE_ASSERTIONS"
    #: P1 client exposure (chatllm-data-v10): the record lineage plane switch
    #: (`MY_PA_LINEAGE_ENABLED`).
    LINEAGE = "LINEAGE"
    #: P1 client exposure (chatllm-data-v10): the S4 Program reporting switch
    #: (`MY_PA_PROGRAM_REPORTING_ENABLED`, which requires the lineage switch).
    PROGRAM_REPORTING = "PROGRAM_REPORTING"
    #: CPM Workbench S5b-2 (chatllm-data-v11): the Schedule switch
    #: (`MY_PA_SCHEDULE_ENABLED`); needs no other plane.
    SCHEDULE = "SCHEDULE"
    #: Schedule Scenarios S6-3 (chatllm-data-v13): `MY_PA_SCHEDULE_SCENARIOS_ENABLED`,
    #: which stacks on the Schedule switch.
    SCHEDULE_SCENARIOS = "SCHEDULE_SCENARIOS"
    #: Files workspace (chatllm-data-v14; files-workspace contract section 12):
    #: `MY_PA_FILES_WORKSPACE_ROOT` composes the store; needs no other plane.
    FILES_WORKSPACE = "FILES_WORKSPACE"
    #: BWFP WP6 (chatllm-data-v38): `MY_PA_FILES_PUBLICATION_ENABLED`, which
    #: stacks on the files workspace.
    FILES_PUBLICATION = "FILES_PUBLICATION"
    #: Communications intelligence WP4-S5 (chatllm-data-v17; communications
    #: contract section 16, ruling D7): `MY_PA_COMMUNICATIONS_ENABLED`; needs no
    #: other plane.
    COMMUNICATIONS = "COMMUNICATIONS"
    #: P6 XER import S7-4a (chatllm-data-v19; schedule XER import contract
    #: section 10.7): `MY_PA_SCHEDULE_P6_ENABLED`, which stacks on the Schedule
    #: switch.
    SCHEDULE_P6 = "SCHEDULE_P6"
    #: Project-report reads WP4P-S4 (chatllm-data-v20; WP4P-W1 design section
    #: 2.10): `MY_PA_PROJECT_REPORTS_ENABLED`; needs no other plane.
    PROJECT_REPORTS = "PROJECT_REPORTS"
    NONE = "NONE"


@dataclass(frozen=True, slots=True)
class ChatLLMCapabilityPolicy:
    capability: Capability
    classification: ChatLLMCapabilityClass
    family: str
    composition_prerequisite: ChatLLMCompositionPrerequisite
    compatibility_replacement: Capability | None
    exclusion_rationale: str | None


_DATA_REQUIRED: Final[frozenset[Capability]] = frozenset(
    {
        Capability.CANVAS_WORKSPACE_GET,
        Capability.CANVAS_WORKSPACE_PUT,
        Capability.CAPTURE_CREATE,
        Capability.CAPTURE_LIST,
        Capability.CAPTURE_READ,
        Capability.CAPTURE_REVISE,
        Capability.CAPTURE_SEARCH,
        # CRL-WP-03. Archive and restore are capture authoring the Principal
        # already holds. Repository classification only; no live profile rollout.
        Capability.CAPTURE_ARCHIVE,
        Capability.CAPTURE_RESTORE,
        Capability.COMMITMENTS_CLOSE,
        Capability.COMMITMENTS_CREATE,
        Capability.COMMITMENTS_HISTORY,
        Capability.COMMITMENTS_LIST,
        Capability.COMMITMENTS_READ,
        Capability.COMMITMENTS_SEARCH,
        Capability.COMMITMENTS_UPDATE,
        Capability.COMMITMENTS_WAITING_ON,
        Capability.CONTEXT_FEEDBACK,
        Capability.CONTEXT_PREPARE,
        Capability.CONTINUITY_PROJECTS,
        Capability.CONTINUITY_PROJECTS_CLOSE,
        Capability.CONTINUITY_PROJECTS_CREATE,
        Capability.CONTINUITY_PROJECTS_READ,
        Capability.CONTINUITY_PROJECTS_UPDATE,
        Capability.CONTINUITY_PULSE,
        Capability.CONTINUITY_SITUATIONS,
        Capability.CONTINUITY_SITUATIONS_CREATE,
        Capability.GOODNOTES_CONTENT,
        Capability.GOODNOTES_CORRECT,
        Capability.GOODNOTES_NOTEBOOKS_LIST,
        Capability.GOODNOTES_PAGES_LIST,
        Capability.GOODNOTES_PROPOSE,
        Capability.GOODNOTES_READ,
        Capability.GOODNOTES_RUNS_LIST,
        Capability.GOODNOTES_SEARCH,
        Capability.GOODNOTES_WORK,
        Capability.KNOWLEDGE_COVERAGE,
        Capability.KNOWLEDGE_READ,
        Capability.KNOWLEDGE_REVEAL,
        Capability.KNOWLEDGE_SEARCH,
        Capability.MEETINGS_CREATE,
        Capability.MEETINGS_LIST,
        Capability.MEETINGS_READ,
        Capability.MEETINGS_SEARCH,
        Capability.MEETINGS_SERIES_UPDATE,
        Capability.MEETINGS_UPDATE,
        # chatllm-data-v15 (communications intelligence WP2-W3; ADR-022 Accepted:
        # v15 is activated at the consolidated deploy, with operator-profile
        # grants only): classified as `meetings.update` is.
        Capability.MEETINGS_PROVIDER_BIND,
        # chatllm-data-v16 (communications intelligence WP3b-S4, Manager ruling
        # D13): the reconciliation pass's review and reconcile, classified as
        # the Meeting read and `meetings.provider.bind` are. Activated at the
        # consolidated deploy instead of v15; the grants stay operator-gated.
        Capability.MEETINGS_PROVIDER_REVIEW,
        Capability.MEETINGS_PROVIDER_RECONCILE,
        # chatllm-data-v25 (PREPLOOP WP1): the Meeting record, classified as the
        # Meeting reads and writes are -- no switch. Both reach only the Meeting
        # plane, which every composition has; neither reads communications (so
        # the v21 switch of `meetings.context.read` does not apply). The attach's
        # one dependency, a configured transcript folder, is a runtime
        # `unavailable` rather than a composition prerequisite, because
        # `meetings.record.read` must serve notes and stored transcripts while
        # the attach is off, and a grant that exists before the folder does
        # needs no re-plan when the operator sets it.
        Capability.MEETINGS_TRANSCRIPT_ATTACH,
        Capability.MEETINGS_RECORD_READ,
        # chatllm-data-v26 (WP-LMR-2): semantic search, classified as the
        # Meeting record read is -- no switch. The local model is a runtime
        # `unavailable`, not a composition prerequisite, and each source kind is
        # filtered by the caller's own read grants at request time.
        Capability.KNOWLEDGE_SEMANTIC_SEARCH,
        # chatllm-data-v27 (WP-SUS-2): the standup update pack, the signal list and
        # their review -- no switch; the reader absent (a restricted composition)
        # is a runtime `unavailable`. The review is a write grant (`--write`).
        Capability.STANDUP_SIGNALS_PACK,
        Capability.STANDUP_SIGNALS_LIST,
        Capability.STANDUP_SIGNALS_REVIEW,
        # chatllm-data-v28 (PREPLOOP WP2/WP3): the prep plan and prep runs,
        # classified as the Meeting record read is -- no switch. The plan's
        # searches need the local model only at request time (a runtime
        # `semantic_state`, never a composition prerequisite), and each searched
        # kind is filtered by the caller's own read grants.
        Capability.PREP_PLAN_READ,
        Capability.PREP_PLAN_REFINE,
        Capability.PREP_RUN_SUBMIT,
        Capability.PREP_RUN_READ,
        # chatllm-data-v29 (PREPLOOP WP4): the client second opinion -- the due
        # list, the lease, the blind packet, the submit, the disputes and the
        # reconciliation read -- identical for all four clients (grant parity);
        # independence is `reviewer_platform != prep_platform`, enforced by the
        # server from the authenticated client, never by grants. No switch.
        Capability.PREP_REVIEWS_DUE,
        Capability.PREP_REVIEW_LEASE,
        Capability.PREP_REVIEW_PACKET_READ,
        Capability.PREP_REVIEW_SUBMIT,
        Capability.PREP_REVIEW_DISPUTES,
        Capability.PREP_REVIEW_READ,
        # chatllm-data-v30 (PREPLOOP WP5/WP6): gap correction (the due list, one
        # run's gaps, the SharePoint report), the lesson list and the trends --
        # identical for all four clients (grant parity). The veto is excluded.
        Capability.PREP_GAPS_DUE,
        Capability.PREP_GAPS_SEARCH,
        Capability.PREP_GAPS_REPORT,
        Capability.PREP_LESSONS_LIST,
        Capability.PREP_TRENDS_READ,
        # chatllm-data-v33 (WP-RMNT-1): the reMarkable notebook transcription
        # names (the pending list, the inline ink pages, the submit) --
        # identical for all four clients (grant parity). No switch: the pull
        # step's switch only decides whether anything is pending.
        Capability.NOTEBOOKS_TRANSCRIPTION_PENDING,
        Capability.NOTEBOOKS_TRANSCRIPTION_PAGES,
        Capability.NOTEBOOKS_TRANSCRIPTION_SUBMIT,
        # chatllm-data-v34 (WP-ELR-2a): one entity's derived source links --
        # identical for all four clients (grant parity).
        Capability.KNOWLEDGE_ENTITY_LINKS_READ,
        # chatllm-data-v35 (WP-PDI-3): the eight project-document reads --
        # identical for all four clients (grant parity); no switch.
        Capability.PROJECT_DOCUMENTS_SEARCH,
        Capability.PROJECT_DOCUMENTS_READ,
        Capability.PROJECT_DOCUMENTS_CONTENT_SEARCH,
        Capability.PROJECT_DOCUMENTS_FAMILY,
        Capability.PROJECT_DOCUMENTS_RELATED,
        Capability.PROJECT_DOCUMENTS_CHANGES,
        Capability.PROJECT_DOCUMENTS_COVERAGE,
        Capability.PROJECT_DOCUMENTS_STATUS,
        # chatllm-data-v36 (WP-CITE): record citations -- identical for all four
        # clients (grant parity); no switch.
        Capability.RECORDS_CITE,
        # chatllm-data-v37 (WP-NIX-2): My PA's own register and corpus search --
        # identical for all four clients (grant parity); no switch.
        Capability.PROJECT_DOCUMENTS_REGISTER,
        Capability.PROJECT_DOCUMENTS_CORPUS_SEARCH,
        # chatllm-data-v40 (EIX-2): the enrichment facts and document reads --
        # identical for all four clients (grant parity); no switch.
        Capability.PROJECT_DOCUMENTS_FACTS,
        Capability.PROJECT_DOCUMENTS_DOCUMENT,
        Capability.REPORTS_BEGIN_CYCLE,
        Capability.REPORTS_COMMIT,
        Capability.REPORTS_LATEST,
        Capability.REPORTS_LIST,
        Capability.REPORTS_READ,
        Capability.REPORTS_RECORD_RUN_STATE,
        Capability.REPORTS_RESOLVE_SET,
        Capability.REPORTS_SEARCH,
        # chatllm-data-v9: the report type registry, required with the rest of
        # `reports.*` -- a producer that may commit a client kind must be able
        # to register it and to list the kinds it may use.
        Capability.REPORTS_TYPES_CREATE,
        Capability.REPORTS_TYPES_LIST,
        # Reports Modernization (chatllm-data-v12): standalone report
        # publication, an additive Principal-scoped write under
        # `report_authoring`, needing no plane switch (the service composes it
        # unconditionally, as it does `reports.read`). The ordinary profile
        # carries it with the rest of `reports.*`; a later `reports.purge` is not
        # data management and stays out.
        Capability.REPORTS_PUBLISH,
        # Reports Modernization (chatllm-data-v12): standalone report
        # management. `reports.update` (write, `report_authoring`) and
        # `reports.history` (read, `report_read`) ride the purposes the profile
        # already grants; `reports.archive` / `.delete` (recoverable Trash, never
        # physical removal) / `.restore` need their own `report_lifecycle` grant,
        # which `report_authoring` never implies. No plane switch, as publish.
        Capability.REPORTS_UPDATE,
        Capability.REPORTS_HISTORY,
        Capability.REPORTS_ARCHIVE,
        Capability.REPORTS_DELETE,
        Capability.REPORTS_RESTORE,
        # Reports Modernization (chatllm-data-v12): bounded chunked transfer,
        # classified as `reports.publish` / `reports.read` are (client-usable,
        # under the purposes the profile already grants).
        Capability.REPORTS_TRANSFER_BEGIN,
        Capability.REPORTS_TRANSFER_APPEND,
        Capability.REPORTS_TRANSFER_FINALIZE,
        Capability.REPORTS_TRANSFER_ABORT,
        Capability.REPORTS_TRANSFER_READ_CHUNK,
        Capability.REVIEW_DECIDE,
        Capability.REVIEW_LIST,
        Capability.SOURCES_FETCH,
        Capability.SOURCES_LIST,
        Capability.SOURCES_METADATA,
        Capability.SOURCES_STATUS,
        Capability.TASKS_BULK_CONFIRM,
        Capability.TASKS_BULK_PREVIEW,
        Capability.TASKS_COMMENTS_CREATE,
        Capability.TASKS_COMMENTS_LIST,
        Capability.TASKS_CREATE,
        Capability.TASKS_HISTORY,
        Capability.TASKS_LIST,
        Capability.TASKS_READ,
        Capability.TASKS_SEARCH,
        Capability.TASKS_TRANSITION,
        Capability.TASKS_UPDATE,
        # WP-RE-06, OD-11 (i): the Record Event feed is metadata only (ids,
        # families, kinds, versions, field names, timestamps, the operation and
        # the actor class), narrowed to the caller's own family grants, with
        # restricted memory withheld in SQL. Always composed, so DATA_REQUIRED.
        Capability.RECORD_EVENTS_LIST,
    }
)

_DATA_CONDITIONAL: Final[frozenset[Capability]] = frozenset(
    {
        # WP-CEREF (chatllm-data-v23): the 4 external-reference names (2 reads,
        # 2 writes) ride the Constraint plane's own composition, exactly as
        # `constraint_categories.*` do. Not operator-only; the writes are write
        # grants (`--write`) under `constraint_authoring`.
        # WP-CSIG (chatllm-data-v24): the 2 signal names (a read, a write) ride the
        # Constraint plane's own composition, as `constraint_external_refs.*` do.
        Capability.CONSTRAINT_SIGNALS_LIST,
        Capability.CONSTRAINT_SIGNALS_REVIEW,
        Capability.CONSTRAINT_EXTERNAL_REFS_BIND,
        Capability.CONSTRAINT_EXTERNAL_REFS_LIST,
        Capability.CONSTRAINT_EXTERNAL_REFS_RESOLVE,
        Capability.CONSTRAINT_EXTERNAL_REFS_UNBIND,
        Capability.CONSTRAINT_CATEGORIES_CREATE,
        Capability.CONSTRAINT_CATEGORIES_DEACTIVATE,
        Capability.CONSTRAINT_CATEGORIES_LIST,
        Capability.CONSTRAINT_CATEGORIES_REORDER,
        Capability.CONSTRAINT_CATEGORIES_UPDATE,
        Capability.CONSTRAINTS_CLOSE,
        Capability.CONSTRAINTS_CLOSE_FOLLOW_UP,
        Capability.CONSTRAINTS_CREATE,
        Capability.CONSTRAINTS_CREATE_PUBLISHED,
        Capability.CONSTRAINTS_HISTORY,
        Capability.CONSTRAINTS_LIST,
        Capability.CONSTRAINTS_OVERVIEW,
        Capability.CONSTRAINTS_PORTFOLIO_LIST,
        Capability.CONSTRAINTS_PORTFOLIO_OVERVIEW,
        Capability.CONSTRAINTS_PORTFOLIO_SEARCH,
        Capability.CONSTRAINTS_PUBLISH,
        Capability.CONSTRAINTS_READ,
        Capability.CONSTRAINTS_REOPEN,
        Capability.CONSTRAINTS_SEARCH,
        Capability.CONSTRAINTS_TRANSITION,
        Capability.CONSTRAINTS_UPDATE,
        Capability.CONSTRAINTS_VOID,
        Capability.DOCUMENTS_ARCHIVE,
        Capability.DOCUMENTS_CREATE,
        Capability.DOCUMENTS_LIST,
        Capability.DOCUMENTS_READ,
        Capability.DOCUMENTS_RESTORE,
        Capability.DOCUMENTS_REVISE,
        Capability.ENTITIES_ADDRESSES_ADD,
        Capability.ENTITIES_ADDRESSES_LIST,
        Capability.ENTITIES_ADDRESSES_RETIRE,
        Capability.ENTITIES_ADDRESSES_REVISE,
        Capability.ENTITIES_AFFILIATIONS_CREATE,
        Capability.ENTITIES_AFFILIATIONS_END,
        Capability.ENTITIES_AFFILIATIONS_REVISE,
        Capability.ENTITIES_ALIASES_ADD,
        Capability.ENTITIES_ALIASES_LIST,
        Capability.ENTITIES_ALIASES_RETIRE,
        Capability.ENTITIES_ALIASES_SUPERSEDE,
        Capability.ENTITIES_ARCHIVE,
        Capability.ENTITIES_ASSIGNMENTS_CREATE,
        Capability.ENTITIES_ASSIGNMENTS_END,
        Capability.ENTITIES_ASSIGNMENTS_LIST,
        Capability.ENTITIES_ASSIGNMENTS_REVISE,
        Capability.ENTITIES_COMMUNICATION_ADD,
        Capability.ENTITIES_COMMUNICATION_LIST,
        Capability.ENTITIES_COMMUNICATION_RETIRE,
        Capability.ENTITIES_COMMUNICATION_REVISE,
        Capability.ENTITIES_CONTEXT,
        Capability.ENTITIES_CREATE,
        Capability.ENTITIES_GET,
        Capability.ENTITIES_GRAPH,
        Capability.ENTITIES_IDENTIFIERS_BIND,
        Capability.ENTITIES_IDENTIFIERS_LIST,
        Capability.ENTITIES_IDENTIFIERS_RETIRE,
        Capability.ENTITIES_IDENTIFIERS_SUPERSEDE,
        Capability.ENTITIES_IDENTITY_HISTORY,
        Capability.ENTITIES_NAMES_ADD,
        Capability.ENTITIES_NAMES_LIST,
        Capability.ENTITIES_NAMES_RETIRE,
        Capability.ENTITIES_NAMES_SUPERSEDE,
        Capability.ENTITIES_OBSERVATIONS_LIST,
        Capability.ENTITIES_OBSERVE,
        Capability.ENTITIES_PARTICIPATIONS_CREATE,
        Capability.ENTITIES_PARTICIPATIONS_END,
        Capability.ENTITIES_PARTICIPATIONS_LIST,
        Capability.ENTITIES_PARTICIPATIONS_REVISE,
        Capability.ENTITIES_PROFILE,
        Capability.ENTITIES_PROPOSALS_CREATE,
        Capability.ENTITIES_RELATIONSHIPS,
        Capability.ENTITIES_RELATIONSHIPS_CREATE,
        Capability.ENTITIES_RELATIONSHIPS_END,
        Capability.ENTITIES_RELATIONSHIPS_REVISE,
        Capability.ENTITIES_RESOLVE,
        Capability.ENTITIES_RESTORE,
        Capability.ENTITIES_SEARCH,
        Capability.ENTITIES_UNRESOLVED_MENTIONS,
        Capability.ENTITIES_UNRESOLVED_MENTIONS_RESOLVE,
        Capability.ENTITIES_UPDATE,
        # KLP-WP-03 (chatllm-data-v6): the five Knowledge Assertion reads and the
        # explicit create. Conditional on the Knowledge plane switch
        # (`MY_PA_KNOWLEDGE_ASSERTIONS_ENABLED`), so a build with it off neither
        # composes nor demands their grants. `knowledge.assertions.submit` and
        # `knowledge.discovery.checkpoint` are not here (KLP-WP-04).
        Capability.KNOWLEDGE_ASSERTIONS_CREATE,
        Capability.KNOWLEDGE_ASSERTIONS_HISTORY,
        Capability.KNOWLEDGE_ASSERTIONS_LIST,
        Capability.KNOWLEDGE_ASSERTIONS_READ,
        Capability.KNOWLEDGE_ASSERTIONS_REVEAL,
        Capability.KNOWLEDGE_ASSERTIONS_SEARCH,
        Capability.PROJECT_CONTROLS_CONFIGURE,
        Capability.PROJECT_CONTROLS_STATUS,
        # KLP-WP-05 (chatllm-data-v8): the cross-run provenance read, metadata
        # only and withheld remotely exactly as the feed is. Conditional on the
        # Knowledge plane switch with the other Knowledge data names: only
        # Knowledge Assertion events carry provenance.
        Capability.RECORD_EVENTS_PROVENANCE,
        Capability.RELATIONSHIP_MEMORY_ARCHIVE,
        Capability.RELATIONSHIP_MEMORY_CREATE,
        Capability.RELATIONSHIP_MEMORY_GET,
        Capability.RELATIONSHIP_MEMORY_HISTORY,
        Capability.RELATIONSHIP_MEMORY_LIST,
        Capability.RELATIONSHIP_MEMORY_PROPOSE,
        Capability.RELATIONSHIP_MEMORY_RESTORE,
        Capability.RELATIONSHIP_MEMORY_REVISE,
        Capability.RELATIONSHIP_MEMORY_SEARCH,
        # Record lineage P1 client exposure (chatllm-data-v10; ADR-015 decision
        # 16, operator directive 2026-10-26): the client-usable lineage plane.
        # Conditional on `MY_PA_LINEAGE_ENABLED` by explicit name
        # (`LINEAGE_DATA_NAMES`), so a build with the switch off neither composes
        # nor demands their grants.
        Capability.ISSUES_CREATE,
        Capability.ISSUES_READ,
        Capability.ISSUES_LIST,
        Capability.ISSUES_UPDATE,
        Capability.ISSUES_PROJECT_LINKS_ADD,
        Capability.ISSUES_PROJECT_LINKS_END,
        Capability.ISSUES_MEMBERSHIPS_ADD,
        Capability.ISSUES_MEMBERSHIPS_END,
        Capability.RECORDS_ASSOCIATIONS_ASSERT,
        Capability.RECORDS_ASSOCIATIONS_CORRECT,
        Capability.RECORDS_ASSOCIATIONS_END,
        Capability.RECORDS_LINEAGE,
        Capability.MEETINGS_NOTES_VERSIONS,
        Capability.MEETINGS_NOTES_READ_VERSION,
        Capability.ISSUES_CLOSURE_READINESS,
        Capability.ISSUES_MEMBERSHIPS_CORRECT,
        Capability.ISSUES_HANDOFFS_RECORD,
        Capability.ISSUES_HANDOFFS_LIST,
        Capability.ISSUES_WORK_CREATE_TASK,
        Capability.ISSUES_WORK_CREATE_COMMITMENT,
        Capability.RECORDS_ASSOCIATIONS_CONTEST,
        Capability.RECORDS_ASSOCIATIONS_REINSTATE,
        Capability.RECORDS_ASSOCIATIONS_HISTORY,
        Capability.ISSUES_HISTORY,
        Capability.ISSUES_TIMELINE,
        Capability.ISSUES_HANDOFFS_CORRECT,
        Capability.RECORDS_LINEAGE_RELATED,
        # Record lineage P1 (chatllm-data-v10): the S4 Program reporting reads,
        # conditional on `MY_PA_PROGRAM_REPORTING_ENABLED` by explicit name
        # (`PROGRAM_REPORTING_DATA_NAMES`).
        Capability.PROGRAMS_MEMBERS_RESOLVE,
        Capability.PROGRAMS_OVERVIEW,
        Capability.COMMITMENTS_V2_READ,
        Capability.COMMITMENTS_V2_LIST,
        Capability.COMMITMENTS_V2_SEARCH,
        Capability.COMMITMENTS_V2_WAITING_ON,
        Capability.REPORTS_MANIFEST,
        # CPM Workbench S5b-2 (chatllm-data-v11; worker and capabilities contract
        # section 3.13.1, E-02): the 6 Schedule reads, conditional on
        # `MY_PA_SCHEDULE_ENABLED` by explicit name (`SCHEDULE_DATA_NAMES`), so a
        # build with the switch off neither composes nor demands their grants.
        Capability.SCHEDULE_SERIES_LIST,
        Capability.SCHEDULE_PUBLICATIONS_LIST,
        Capability.SCHEDULE_PUBLICATIONS_READ,
        Capability.SCHEDULE_ACTIVITIES_LIST,
        Capability.SCHEDULE_ACTIVITIES_HISTORY,
        Capability.SCHEDULE_CHANGES_LIST,
        # Schedule Scenarios S6-3 (chatllm-data-v13; schedule-scenarios contract
        # section 15.12.1): the 22 client-usable plane names, conditional on
        # `MY_PA_SCHEDULE_ENABLED` and `MY_PA_SCHEDULE_SCENARIOS_ENABLED` by
        # explicit name (`SCHEDULE_SCENARIO_DATA_NAMES`).
        Capability.SCHEDULE_SCENARIOS_CREATE,
        Capability.SCHEDULE_SCENARIO_VERSIONS_CREATE,
        Capability.SCHEDULE_CPM_RUNS_CREATE,
        Capability.SCHEDULE_SCENARIO_OUTPUTS_RECORD,
        Capability.SCHEDULE_BASELINES_PROPOSE,
        Capability.SCHEDULE_BASELINES_WITHDRAW,
        Capability.SCHEDULE_SCENARIOS_LIST,
        Capability.SCHEDULE_SCENARIOS_READ,
        Capability.SCHEDULE_SCENARIO_VERSIONS_READ,
        Capability.SCHEDULE_SCENARIO_VERSIONS_ACTIVITIES,
        Capability.SCHEDULE_SCENARIO_VERSIONS_RELATIONSHIPS,
        Capability.SCHEDULE_SCENARIO_VERSIONS_CHANGES,
        Capability.SCHEDULE_CPM_RUNS_READ,
        Capability.SCHEDULE_CPM_RUNS_ACTIVITIES,
        Capability.SCHEDULE_SCENARIO_OUTPUTS_LIST,
        Capability.SCHEDULE_SCENARIO_OUTPUTS_READ,
        Capability.SCHEDULE_SERIES_CURRENT,
        Capability.SCHEDULE_SERIES_MATCH_DECISIONS,
        Capability.SCHEDULE_BASELINES_LIST,
        Capability.SCHEDULE_BASELINES_READ,
        Capability.SCHEDULE_BASELINES_GOVERNING,
        Capability.SCHEDULE_BASELINES_COMPARE,
        # Files workspace (chatllm-data-v14; files-workspace contract section 12):
        # the 17 `files.*` names, conditional on `MY_PA_FILES_WORKSPACE_ROOT` by
        # explicit name (`FILES_WORKSPACE_DATA_NAMES`).
        Capability.FILES_WORKSPACES_LIST,
        Capability.FILES_LIST,
        Capability.FILES_STAT,
        Capability.FILES_SEARCH,
        Capability.FILES_PREVIEW,
        Capability.FILES_HISTORY,
        Capability.FILES_DOWNLOAD_BEGIN,
        Capability.FILES_MKDIR,
        Capability.FILES_COPY,
        Capability.FILES_UPLOAD_BEGIN,
        Capability.FILES_UPLOAD_ABORT,
        Capability.FILES_RENAME,
        Capability.FILES_MOVE,
        Capability.FILES_TRASH,
        Capability.FILES_RESTORE,
        Capability.FILES_UPLOAD_FINALIZE,
        Capability.FILES_WRITE_TEXT,
        # BWFP WP6 and WP7 (chatllm-data-v38, v39): the 6 `files.publication.*` names, by
        # explicit name (`FILES_PUBLICATION_DATA_NAMES`).
        Capability.FILES_PUBLICATION_BEGIN,
        Capability.FILES_PUBLICATION_STAGE,
        Capability.FILES_PUBLICATION_FINALIZE,
        Capability.FILES_PUBLICATION_STATUS,
        Capability.FILES_PUBLICATION_CANCEL,
        Capability.FILES_PUBLICATION_MONITOR,
        # Communications intelligence WP4-S5 (chatllm-data-v17; ruling D7): the 3
        # `communications.*` reads, conditional on `MY_PA_COMMUNICATIONS_ENABLED`
        # by explicit name (`COMMUNICATIONS_DATA_NAMES`). Derived text only, never
        # a raw body (R-OP-3).
        Capability.COMMUNICATIONS_SEARCH,
        Capability.COMMUNICATIONS_READ,
        Capability.COMMUNICATIONS_COVERAGE,
        # Meeting context WP5-S5 (chatllm-data-v21; ruling D2): conditional on
        # the same switch, by explicit name in `COMMUNICATIONS_DATA_NAMES`.
        # Derived text only, never a raw body.
        Capability.MEETINGS_CONTEXT_READ,
        # WP-MS3 (chatllm-data-v22; ruling Q9): the 2 mail status override
        # writes, conditional on the same switch by explicit name in
        # `COMMUNICATIONS_DATA_NAMES` -- no switch of their own. Not operator-only;
        # write grants (`--write`) under `communications_status_authoring`.
        Capability.COMMUNICATIONS_STATUS_SET_OVERRIDE,
        Capability.COMMUNICATIONS_STATUS_CLEAR_OVERRIDE,
        # P6 XER import S7-4a (chatllm-data-v19; contract section 10.7): the 7 P6
        # names (2 writes, 5 reads), conditional on the P6 switch by explicit
        # name (`SCHEDULE_P6_DATA_NAMES`). None is operator-only; the 2 writes
        # are write grants (`--write`).
        Capability.SCHEDULE_PUBLICATIONS_IMPORT_P6,
        Capability.SCHEDULE_P6_FIELDS_AVAILABLE,
        Capability.SCHEDULE_P6_FIELDS_SET_CAPTURED,
        Capability.SCHEDULE_P6_ACTIVITIES_LIST,
        Capability.SCHEDULE_P6_RELATIONSHIPS_LIST,
        Capability.SCHEDULE_P6_CALENDARS_LIST,
        Capability.SCHEDULE_P6_FIELD_VALUES_LIST,
        # Project-report reads WP4P-S4 (chatllm-data-v20): the 5
        # `project_reports.*` reads, conditional on `MY_PA_PROJECT_REPORTS_ENABLED`
        # by explicit name (`PROJECT_REPORTS_DATA_NAMES`).
        Capability.PROJECT_REPORTS_CATALOG,
        Capability.PROJECT_REPORTS_QUERY,
        Capability.PROJECT_REPORTS_RECORD_HISTORY,
        Capability.PROJECT_REPORTS_COMPARE,
        Capability.PROJECT_REPORTS_COVERAGE,
    }
)

_COMPATIBILITY_ONLY: Final[frozenset[Capability]] = frozenset(
    {
        Capability.CAPABILITIES_GET,
        Capability.CONTINUITY_TASKS_CREATE,
    }
)

_CONTROL_PLANE_EXCLUDED: Final[frozenset[Capability]] = frozenset(
    {
        Capability.CONSTRAINT_SYNC_ACKNOWLEDGE,
        Capability.CONSTRAINT_SYNC_APPLY,
        Capability.CONSTRAINT_SYNC_CONFLICTS,
        Capability.CONSTRAINT_SYNC_DELTA,
        Capability.CONSTRAINT_SYNC_PREVIEW,
        Capability.CONSTRAINT_SYNC_RESOLVE,
        Capability.CONSTRAINT_SYNC_STATE,
        Capability.ENTITIES_MERGE,
        Capability.ENTITIES_MERGE_PREVIEW,
        Capability.ENTITIES_SPLIT,
        Capability.ENTITIES_SPLIT_PREVIEW,
        Capability.GOODNOTES_COMPLETE,
        Capability.GOODNOTES_PULL,
        Capability.GOODNOTES_STATUS,
        # KLP-WP-04 (chatllm-data-v7, KLP-AC-019/106): the bound discovery
        # client's two writes are never part of the ordinary ChatLLM profile. A
        # discovery client is bound by the exact Settings allowlist and installed
        # through `knowledge-profile-apply`; the deny overlay strips both from
        # every unbound client whatever its grants say. KLP Step 8 keeps both
        # here: a client bound as Knowledge Manager is an exact-client exception
        # applied by the profile tooling (`KNOWLEDGE_MANAGER_GRANT_EXCEPTIONS` in
        # `my_pa.application.chatllm_data_profile`), never a policy widening.
        Capability.KNOWLEDGE_ASSERTIONS_SUBMIT,
        Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT,
        Capability.SOURCES_ENROLL,
        # Record lineage S3 (S3 contract section 7): the operator-only backfill dry
        # run reads the whole native corpus and writes a durable ledger.
        Capability.RECORDS_BACKFILL_PLAN,
        Capability.RECORDS_BACKFILL_REPORT,
        # Record lineage P1 (chatllm-data-v10; operator directive 2026-10-26):
        # the attested lineage writes are withheld from every client. Excluded
        # rather than left an operator decision, so an active grant on one is
        # `UNEXPECTED_CONTROL_PLANE_GRANT` and the profile diff fails closed.
        # Publication still withholds them as operator kind (`_OPERATOR_ONLY`).
        Capability.ISSUES_CLOSE,
        Capability.ISSUES_REOPEN,
        Capability.RECORDS_ASSOCIATIONS_CONFIRM,
        Capability.ISSUES_MEMBERSHIPS_CONFIRM,
        Capability.ISSUES_PROJECT_LINKS_CONFIRM,
        # CPM Workbench S5b-2 (chatllm-data-v11): the operator-only, attested-local
        # schedule import admits a source PDF for the contained parser; an active
        # grant on it is `UNEXPECTED_CONTROL_PLANE_GRANT`.
        Capability.SCHEDULE_PUBLICATIONS_IMPORT,
        # Reports Modernization WP05b (operator decision 2026-11-05, H1): report
        # holds and the retention policy are operator-only and attested to the
        # local operator surface. Excluded, so an active grant on one is
        # `UNEXPECTED_CONTROL_PLANE_GRANT`; no profile version or grant change.
        Capability.REPORTS_HOLD_PLACE,
        Capability.REPORTS_HOLD_RELEASE,
        Capability.REPORTS_RETENTION_SET,
        Capability.REPORTS_RETENTION_GET,
        # Schedule Scenarios S6-3 (schedule-scenarios contract sections 12.3,
        # 15.3; operator decision 2026-11-03): the 4 baseline decisions are
        # attested to the local operator surface. Excluded, so an active grant on
        # one is `UNEXPECTED_CONTROL_PLANE_GRANT`; publication withholds them as
        # operator kind (`_OPERATOR_ONLY`).
        Capability.SCHEDULE_BASELINES_APPROVE,
        Capability.SCHEDULE_BASELINES_REJECT,
        Capability.SCHEDULE_BASELINES_REVOKE,
        Capability.SCHEDULE_BASELINES_SET_GOVERNING,
        # PREPLOOP WP4: the operator's ruling on a disputed grade is attested to
        # the local operator surface. Excluded, so an active grant on it is
        # `UNEXPECTED_CONTROL_PLANE_GRANT`; publication withholds it as operator
        # kind (`_OPERATOR_ONLY`).
        Capability.PREP_REVIEW_RULE,
        # PREPLOOP WP5: the lesson veto follows the ruling's convention.
        Capability.PREP_LESSON_VETO,
    }
)

_OPERATOR_DECISION_REQUIRED: Final[frozenset[Capability]] = frozenset(
    {
        Capability.GSQS_START,
        Capability.GSQS_STATUS,
    }
)

_RETIRED: Final[frozenset[Capability]] = frozenset()

#: KLP-WP-03 (KLP-AC-105): the Knowledge Assertion data names composed only by the
#: Knowledge plane switch. An explicit name set and never a `knowledge.` prefix:
#: the extraction plane's `knowledge.search`/`read`/`reveal`/`coverage` share the
#: prefix and stay `ALWAYS` (KLP-AC-001). KLP-WP-05 added `record_events.provenance`
#: (the KLP-AC-105 name set: the six data names plus provenance). Submit and
#: checkpoint (KLP-WP-04) are `CONTROL_PLANE_EXCLUDED`, so their ChatLLM
#: prerequisite is `NONE`; the service still withholds both with
#: the plane switch off (`_KNOWLEDGE_ASSERTION_CAPABILITIES`).
KNOWLEDGE_ASSERTION_DATA_NAMES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.KNOWLEDGE_ASSERTIONS_READ,
        Capability.KNOWLEDGE_ASSERTIONS_LIST,
        Capability.KNOWLEDGE_ASSERTIONS_SEARCH,
        Capability.KNOWLEDGE_ASSERTIONS_HISTORY,
        Capability.KNOWLEDGE_ASSERTIONS_REVEAL,
        Capability.KNOWLEDGE_ASSERTIONS_CREATE,
        Capability.RECORD_EVENTS_PROVENANCE,
    }
)

#: Record lineage P1 (chatllm-data-v10): the 27 client-usable lineage data names,
#: composed only by `MY_PA_LINEAGE_ENABLED`. An explicit name set and never a
#: prefix: `meetings.notes.*` shares the `meetings.` prefix with always-composed
#: names. Equals the service's `_LINEAGE_CAPABILITIES` minus the withheld
#: attested and backfill names (pinned by a contract test; this domain module
#: does not import the application's switch sets).
LINEAGE_DATA_NAMES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.ISSUES_CREATE,
        Capability.ISSUES_READ,
        Capability.ISSUES_LIST,
        Capability.ISSUES_UPDATE,
        Capability.ISSUES_PROJECT_LINKS_ADD,
        Capability.ISSUES_PROJECT_LINKS_END,
        Capability.ISSUES_MEMBERSHIPS_ADD,
        Capability.ISSUES_MEMBERSHIPS_END,
        Capability.RECORDS_ASSOCIATIONS_ASSERT,
        Capability.RECORDS_ASSOCIATIONS_CORRECT,
        Capability.RECORDS_ASSOCIATIONS_END,
        Capability.RECORDS_LINEAGE,
        Capability.MEETINGS_NOTES_VERSIONS,
        Capability.MEETINGS_NOTES_READ_VERSION,
        Capability.ISSUES_CLOSURE_READINESS,
        Capability.ISSUES_MEMBERSHIPS_CORRECT,
        Capability.ISSUES_HANDOFFS_RECORD,
        Capability.ISSUES_HANDOFFS_LIST,
        Capability.ISSUES_WORK_CREATE_TASK,
        Capability.ISSUES_WORK_CREATE_COMMITMENT,
        Capability.RECORDS_ASSOCIATIONS_CONTEST,
        Capability.RECORDS_ASSOCIATIONS_REINSTATE,
        Capability.RECORDS_ASSOCIATIONS_HISTORY,
        Capability.ISSUES_HISTORY,
        Capability.ISSUES_TIMELINE,
        Capability.ISSUES_HANDOFFS_CORRECT,
        Capability.RECORDS_LINEAGE_RELATED,
    }
)

#: Record lineage P1 (chatllm-data-v10): the 7 S4 Program reporting names,
#: composed only by `MY_PA_PROGRAM_REPORTING_ENABLED` with the lineage switch
#: (and, for the 2 Program reads, the entity plane; `programs.overview` also the
#: Constraint plane). Explicit names: `commitments.v2.*` shares the
#: `commitments.` prefix with always-composed names. Equals the service's
#: `_PROGRAM_REPORTING_CAPABILITIES` (pinned by a contract test).
PROGRAM_REPORTING_DATA_NAMES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.PROGRAMS_MEMBERS_RESOLVE,
        Capability.PROGRAMS_OVERVIEW,
        Capability.COMMITMENTS_V2_READ,
        Capability.COMMITMENTS_V2_LIST,
        Capability.COMMITMENTS_V2_SEARCH,
        Capability.COMMITMENTS_V2_WAITING_ON,
        Capability.REPORTS_MANIFEST,
    }
)

#: CPM Workbench S5b-2 (chatllm-data-v11): the 6 Schedule reads, composed only by
#: `MY_PA_SCHEDULE_ENABLED`. Explicit names, matched before any prefix rule.
#: Equals the service's `_SCHEDULE_READ_CAPABILITIES` (pinned by a contract test).
SCHEDULE_DATA_NAMES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.SCHEDULE_SERIES_LIST,
        Capability.SCHEDULE_PUBLICATIONS_LIST,
        Capability.SCHEDULE_PUBLICATIONS_READ,
        Capability.SCHEDULE_ACTIVITIES_LIST,
        Capability.SCHEDULE_ACTIVITIES_HISTORY,
        Capability.SCHEDULE_CHANGES_LIST,
    }
)

#: Schedule Scenarios S6-3 (chatllm-data-v13): the 22 client-usable plane names
#: (6 writes, 16 reads), composed only by `MY_PA_SCHEDULE_ENABLED` and
#: `MY_PA_SCHEDULE_SCENARIOS_ENABLED`. Explicit names, matched before any prefix
#: rule. The 4 operator baseline decisions are excluded and never composed.
SCHEDULE_SCENARIO_DATA_NAMES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.SCHEDULE_SCENARIOS_CREATE,
        Capability.SCHEDULE_SCENARIO_VERSIONS_CREATE,
        Capability.SCHEDULE_CPM_RUNS_CREATE,
        Capability.SCHEDULE_SCENARIO_OUTPUTS_RECORD,
        Capability.SCHEDULE_BASELINES_PROPOSE,
        Capability.SCHEDULE_BASELINES_WITHDRAW,
        Capability.SCHEDULE_SCENARIOS_LIST,
        Capability.SCHEDULE_SCENARIOS_READ,
        Capability.SCHEDULE_SCENARIO_VERSIONS_READ,
        Capability.SCHEDULE_SCENARIO_VERSIONS_ACTIVITIES,
        Capability.SCHEDULE_SCENARIO_VERSIONS_RELATIONSHIPS,
        Capability.SCHEDULE_SCENARIO_VERSIONS_CHANGES,
        Capability.SCHEDULE_CPM_RUNS_READ,
        Capability.SCHEDULE_CPM_RUNS_ACTIVITIES,
        Capability.SCHEDULE_SCENARIO_OUTPUTS_LIST,
        Capability.SCHEDULE_SCENARIO_OUTPUTS_READ,
        Capability.SCHEDULE_SERIES_CURRENT,
        Capability.SCHEDULE_SERIES_MATCH_DECISIONS,
        Capability.SCHEDULE_BASELINES_LIST,
        Capability.SCHEDULE_BASELINES_READ,
        Capability.SCHEDULE_BASELINES_GOVERNING,
        Capability.SCHEDULE_BASELINES_COMPARE,
    }
)

#: Files workspace (chatllm-data-v14; files-workspace contract section 12): the
#: 17 `files.*` names (7 reads, 10 writes), composed only when
#: `MY_PA_FILES_WORKSPACE_ROOT` composes the store. None is operator-only.
FILES_WORKSPACE_DATA_NAMES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.FILES_WORKSPACES_LIST,
        Capability.FILES_LIST,
        Capability.FILES_STAT,
        Capability.FILES_SEARCH,
        Capability.FILES_PREVIEW,
        Capability.FILES_HISTORY,
        Capability.FILES_DOWNLOAD_BEGIN,
        Capability.FILES_MKDIR,
        Capability.FILES_COPY,
        Capability.FILES_UPLOAD_BEGIN,
        Capability.FILES_UPLOAD_ABORT,
        Capability.FILES_RENAME,
        Capability.FILES_MOVE,
        Capability.FILES_TRASH,
        Capability.FILES_RESTORE,
        Capability.FILES_UPLOAD_FINALIZE,
        Capability.FILES_WRITE_TEXT,
    }
)

#: BWFP WP6, WP7 (chatllm-data-v38, v39): the 6 `files.publication.*` names (2 reads, 4
#: writes), composed only when `MY_PA_FILES_PUBLICATION_ENABLED` is on as well.
FILES_PUBLICATION_DATA_NAMES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.FILES_PUBLICATION_BEGIN,
        Capability.FILES_PUBLICATION_STAGE,
        Capability.FILES_PUBLICATION_FINALIZE,
        Capability.FILES_PUBLICATION_STATUS,
        Capability.FILES_PUBLICATION_CANCEL,
        Capability.FILES_PUBLICATION_MONITOR,
    }
)

#: Communications intelligence WP4-S5 (chatllm-data-v17; communications contract
#: section 16, ruling D7): the 3 `communications.*` reads, composed only when
#: `MY_PA_COMMUNICATIONS_ENABLED` is on. Meeting context WP5-S5
#: (chatllm-data-v21; ruling D2): `meetings.context.read` joins them, on the
#: same switch -- no prerequisite of its own. WP-MS3 (chatllm-data-v22; ruling
#: Q9): the 2 mail status override writes join them on the same switch too.
#: None is operator-only. Equals the service's `_COMMUNICATIONS_CAPABILITIES`.
COMMUNICATIONS_DATA_NAMES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.COMMUNICATIONS_SEARCH,
        Capability.COMMUNICATIONS_READ,
        Capability.COMMUNICATIONS_COVERAGE,
        Capability.MEETINGS_CONTEXT_READ,
        Capability.COMMUNICATIONS_STATUS_SET_OVERRIDE,
        Capability.COMMUNICATIONS_STATUS_CLEAR_OVERRIDE,
    }
)

#: P6 XER import S7-4a (chatllm-data-v19; schedule XER import contract section
#: 10.7): the 7 P6 names, composed only when `MY_PA_SCHEDULE_ENABLED` and
#: `MY_PA_SCHEDULE_P6_ENABLED` are both on. Explicit names, matched before any
#: prefix rule. Equals the service's `_SCHEDULE_P6_CAPABILITIES`.
SCHEDULE_P6_DATA_NAMES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.SCHEDULE_PUBLICATIONS_IMPORT_P6,
        Capability.SCHEDULE_P6_FIELDS_AVAILABLE,
        Capability.SCHEDULE_P6_FIELDS_SET_CAPTURED,
        Capability.SCHEDULE_P6_ACTIVITIES_LIST,
        Capability.SCHEDULE_P6_RELATIONSHIPS_LIST,
        Capability.SCHEDULE_P6_CALENDARS_LIST,
        Capability.SCHEDULE_P6_FIELD_VALUES_LIST,
    }
)

#: Project-report reads WP4P-S4 (chatllm-data-v20; WP4P-W1 design section 2.10):
#: the 5 `project_reports.*` reads, composed only when
#: `MY_PA_PROJECT_REPORTS_ENABLED` is on. None is operator-only.
PROJECT_REPORTS_DATA_NAMES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.PROJECT_REPORTS_CATALOG,
        Capability.PROJECT_REPORTS_QUERY,
        Capability.PROJECT_REPORTS_RECORD_HISTORY,
        Capability.PROJECT_REPORTS_COMPARE,
        Capability.PROJECT_REPORTS_COVERAGE,
    }
)

#: Files workspace native handles (ADR-019 Amendment 1, files-workspace contract
#: section 17.4; operator ruling 2026-11-15): the primary file names a
#: compact-façade client is *also* offered as top-level MCP tools, under their
#: canonical names, beside `my_pa.describe/read/write` -- a native file param is
#: filled only at a tool's top level, which a façade wrapper cannot offer. The
#: same capability, handler, grants, policy, audit and server-stamped
#: idempotency key; listed only when the name is in the request's eligible set
#: (composed plane, the client's grant, remote writes for the write). All 17
#: stay reachable through the façade. Presentation, never a grant.
FILES_COMPACT_TOP_LEVEL_NAMES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.FILES_UPLOAD_BEGIN,
        Capability.FILES_DOWNLOAD_BEGIN,
        Capability.FILES_LIST,
        Capability.FILES_SEARCH,
    }
)
#: The same four as the tool names a transport publishes.
COMPACT_TOP_LEVEL_TOOL_NAMES: Final[frozenset[str]] = frozenset(
    capability.value for capability in FILES_COMPACT_TOP_LEVEL_NAMES
)

_COMPATIBILITY_REPLACEMENTS: Final[Mapping[Capability, Capability]] = MappingProxyType(
    {
        Capability.CONTINUITY_TASKS_CREATE: Capability.TASKS_CREATE,
    }
)

_SYNC_EXCLUSION: Final = "device sync protocol, not constraint record management"
_GSQS_EXCLUSION: Final = "GSQS campaign lifecycle held out pending reclassification"
#: Still the rationale for both names after KLP Step 8: the Knowledge Manager
#: exception is per-client profile tooling, not a change to this class.
_KNOWLEDGE_DISCOVERY_EXCLUSION: Final = (
    "bound Knowledge discovery-client control plane (exact allowlist and profile only)"
)
_LINEAGE_BACKFILL_EXCLUSION: Final = "operator-only lineage backfill"
_SCHEDULE_IMPORT_EXCLUSION: Final = (
    "operator-only schedule source admission (local operator surface; source designation OD-06)"
)
_LINEAGE_ATTESTED_EXCLUSION: Final = (
    "attested to the local operator surface; withheld from every client "
    "(operator directive 2026-10-26)"
)
#: Reports Modernization WP05b's four custody capabilities.
_REPORT_CUSTODY_EXCLUSION: Final = (
    "operator-only report holds and retention; attested to the local operator surface "
    "(operator decision 2026-11-05)"
)

#: Schedule Scenarios S6-3 (contract section 15.3): the 4 operator baseline decisions.
_SCHEDULE_BASELINE_APPROVAL_EXCLUSION: Final = (
    "attested operator baseline approval; the attested local operator only "
    "(operator decision 2026-11-03)"
)

_EXCLUSION_RATIONALE: Final[Mapping[Capability, str]] = MappingProxyType(
    {
        Capability.CAPABILITIES_GET: "ChatLLM my_pa.describe replaces catalog introspection",
        Capability.CONSTRAINT_SYNC_ACKNOWLEDGE: _SYNC_EXCLUSION,
        Capability.CONSTRAINT_SYNC_APPLY: _SYNC_EXCLUSION,
        Capability.CONSTRAINT_SYNC_CONFLICTS: _SYNC_EXCLUSION,
        Capability.CONSTRAINT_SYNC_DELTA: _SYNC_EXCLUSION,
        Capability.CONSTRAINT_SYNC_PREVIEW: _SYNC_EXCLUSION,
        Capability.CONSTRAINT_SYNC_RESOLVE: _SYNC_EXCLUSION,
        Capability.CONSTRAINT_SYNC_STATE: _SYNC_EXCLUSION,
        Capability.CONTINUITY_TASKS_CREATE: "Work-plane tasks.create is the ChatLLM replacement",
        Capability.ENTITIES_MERGE: "operator-only identity correction",
        Capability.ENTITIES_MERGE_PREVIEW: "operator-only identity correction",
        Capability.ENTITIES_SPLIT: "operator-only identity correction",
        Capability.ENTITIES_SPLIT_PREVIEW: "operator-only identity correction",
        Capability.GOODNOTES_COMPLETE: "source ingest/pull pipeline",
        Capability.GOODNOTES_PULL: "source ingest/pull pipeline",
        Capability.GOODNOTES_STATUS: "source ingest/pull pipeline",
        Capability.KNOWLEDGE_ASSERTIONS_SUBMIT: _KNOWLEDGE_DISCOVERY_EXCLUSION,
        Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT: _KNOWLEDGE_DISCOVERY_EXCLUSION,
        Capability.GSQS_START: _GSQS_EXCLUSION,
        Capability.GSQS_STATUS: _GSQS_EXCLUSION,
        Capability.SOURCES_ENROLL: "operator-only source enrollment / authority expansion",
        Capability.RECORDS_BACKFILL_PLAN: _LINEAGE_BACKFILL_EXCLUSION,
        Capability.RECORDS_BACKFILL_REPORT: _LINEAGE_BACKFILL_EXCLUSION,
        Capability.ISSUES_CLOSE: _LINEAGE_ATTESTED_EXCLUSION,
        Capability.ISSUES_REOPEN: _LINEAGE_ATTESTED_EXCLUSION,
        Capability.RECORDS_ASSOCIATIONS_CONFIRM: _LINEAGE_ATTESTED_EXCLUSION,
        Capability.ISSUES_MEMBERSHIPS_CONFIRM: _LINEAGE_ATTESTED_EXCLUSION,
        Capability.ISSUES_PROJECT_LINKS_CONFIRM: _LINEAGE_ATTESTED_EXCLUSION,
        Capability.SCHEDULE_PUBLICATIONS_IMPORT: _SCHEDULE_IMPORT_EXCLUSION,
        Capability.REPORTS_HOLD_PLACE: _REPORT_CUSTODY_EXCLUSION,
        Capability.REPORTS_HOLD_RELEASE: _REPORT_CUSTODY_EXCLUSION,
        Capability.REPORTS_RETENTION_SET: _REPORT_CUSTODY_EXCLUSION,
        Capability.REPORTS_RETENTION_GET: _REPORT_CUSTODY_EXCLUSION,
        Capability.SCHEDULE_BASELINES_APPROVE: _SCHEDULE_BASELINE_APPROVAL_EXCLUSION,
        Capability.SCHEDULE_BASELINES_REJECT: _SCHEDULE_BASELINE_APPROVAL_EXCLUSION,
        Capability.SCHEDULE_BASELINES_REVOKE: _SCHEDULE_BASELINE_APPROVAL_EXCLUSION,
        Capability.SCHEDULE_BASELINES_SET_GOVERNING: _SCHEDULE_BASELINE_APPROVAL_EXCLUSION,
        Capability.PREP_REVIEW_RULE: "operator-only, attested-local prep grade ruling",
        Capability.PREP_LESSON_VETO: "operator-only, attested-local prep lesson veto",
    }
)


def _family_of(capability: Capability) -> str:
    value = capability.value
    if value.startswith("constraint_categories."):
        return "constraint_categories"
    if value.startswith("constraint_sync."):
        return "constraint_sync"
    if value.startswith("project_controls."):
        return "project_controls"
    if value.startswith("relationship_memory."):
        return "relationship_memory"
    return value.split(".", 1)[0]


def _prerequisite_of(
    capability: Capability, classification: ChatLLMCapabilityClass
) -> ChatLLMCompositionPrerequisite:
    if classification in {
        ChatLLMCapabilityClass.CONTROL_PLANE_EXCLUDED,
        ChatLLMCapabilityClass.COMPATIBILITY_ONLY,
        ChatLLMCapabilityClass.OPERATOR_DECISION_REQUIRED,
        ChatLLMCapabilityClass.RETIRED,
    }:
        return ChatLLMCompositionPrerequisite.NONE
    if capability in KNOWLEDGE_ASSERTION_DATA_NAMES:
        return ChatLLMCompositionPrerequisite.KNOWLEDGE_ASSERTIONS
    # Record lineage P1: by explicit name, before any prefix rule.
    if capability in LINEAGE_DATA_NAMES:
        return ChatLLMCompositionPrerequisite.LINEAGE
    if capability in PROGRAM_REPORTING_DATA_NAMES:
        return ChatLLMCompositionPrerequisite.PROGRAM_REPORTING
    if capability in SCHEDULE_DATA_NAMES:
        return ChatLLMCompositionPrerequisite.SCHEDULE
    if capability in SCHEDULE_SCENARIO_DATA_NAMES:
        return ChatLLMCompositionPrerequisite.SCHEDULE_SCENARIOS
    if capability in FILES_WORKSPACE_DATA_NAMES:
        return ChatLLMCompositionPrerequisite.FILES_WORKSPACE
    if capability in FILES_PUBLICATION_DATA_NAMES:
        return ChatLLMCompositionPrerequisite.FILES_PUBLICATION
    if capability in COMMUNICATIONS_DATA_NAMES:
        return ChatLLMCompositionPrerequisite.COMMUNICATIONS
    if capability in SCHEDULE_P6_DATA_NAMES:
        return ChatLLMCompositionPrerequisite.SCHEDULE_P6
    if capability in PROJECT_REPORTS_DATA_NAMES:
        return ChatLLMCompositionPrerequisite.PROJECT_REPORTS
    value = capability.value
    if value.startswith("documents."):
        return ChatLLMCompositionPrerequisite.MANAGED_DOCUMENTS
    if value.startswith("entities."):
        return ChatLLMCompositionPrerequisite.RELATIONSHIP_INTELLIGENCE
    if value.startswith("relationship_memory."):
        return ChatLLMCompositionPrerequisite.RELATIONSHIP_MEMORY
    if (
        value.startswith("constraints.")
        or value.startswith("constraint_categories.")
        or value.startswith("project_controls.")
    ):
        return ChatLLMCompositionPrerequisite.CONSTRAINTS
    return ChatLLMCompositionPrerequisite.ALWAYS


def _classification_of(capability: Capability) -> ChatLLMCapabilityClass:
    if capability in _DATA_REQUIRED:
        return ChatLLMCapabilityClass.DATA_REQUIRED
    if capability in _DATA_CONDITIONAL:
        return ChatLLMCapabilityClass.DATA_CONDITIONAL
    if capability in _COMPATIBILITY_ONLY:
        return ChatLLMCapabilityClass.COMPATIBILITY_ONLY
    if capability in _CONTROL_PLANE_EXCLUDED:
        return ChatLLMCapabilityClass.CONTROL_PLANE_EXCLUDED
    if capability in _OPERATOR_DECISION_REQUIRED:
        return ChatLLMCapabilityClass.OPERATOR_DECISION_REQUIRED
    if capability in _RETIRED:
        return ChatLLMCapabilityClass.RETIRED
    raise RuntimeError(f"unclassified ChatLLM capability: {capability.value}")


def _build_policy() -> Mapping[Capability, ChatLLMCapabilityPolicy]:
    classified = (
        _DATA_REQUIRED
        | _DATA_CONDITIONAL
        | _COMPATIBILITY_ONLY
        | _CONTROL_PLANE_EXCLUDED
        | _OPERATOR_DECISION_REQUIRED
        | _RETIRED
    )
    missing = frozenset(Capability) - classified
    extra = classified - frozenset(Capability)
    if missing or extra:
        raise RuntimeError(
            "ChatLLM capability policy is not exhaustive: "
            f"missing={sorted(item.value for item in missing)} "
            f"extra={sorted(item.value for item in extra)}"
        )
    overlap_sources = (
        _DATA_REQUIRED,
        _DATA_CONDITIONAL,
        _COMPATIBILITY_ONLY,
        _CONTROL_PLANE_EXCLUDED,
        _OPERATOR_DECISION_REQUIRED,
        _RETIRED,
    )
    seen: set[Capability] = set()
    for group in overlap_sources:
        if seen & group:
            raise RuntimeError("ChatLLM capability policy has duplicate classification")
        seen |= set(group)
    built: dict[Capability, ChatLLMCapabilityPolicy] = {}
    for capability in Capability:
        classification = _classification_of(capability)
        built[capability] = ChatLLMCapabilityPolicy(
            capability=capability,
            classification=classification,
            family=_family_of(capability),
            composition_prerequisite=_prerequisite_of(capability, classification),
            compatibility_replacement=_COMPATIBILITY_REPLACEMENTS.get(capability),
            exclusion_rationale=_EXCLUSION_RATIONALE.get(capability),
        )
    return MappingProxyType(built)


CHATLLM_CAPABILITY_POLICY: Final[Mapping[Capability, ChatLLMCapabilityPolicy]] = _build_policy()


def chatllm_policy_for(capability: Capability) -> ChatLLMCapabilityPolicy:
    return CHATLLM_CAPABILITY_POLICY[capability]


def is_chatllm_data_management(capability: Capability) -> bool:
    classification = CHATLLM_CAPABILITY_POLICY[capability].classification
    return classification in {
        ChatLLMCapabilityClass.DATA_REQUIRED,
        ChatLLMCapabilityClass.DATA_CONDITIONAL,
    }


#: WP-CITE (corrective cycle 2): the compact gateway's feature label for a name
#: that its family would mislabel. `records.cite` shares the `records` family with
#: the lineage plane, yet it is no lineage capability: a ChatLLM client is granted
#: it and must see no `lineage` feature (record lineage S3.1). Kept here, beside
#: the rest of the per-capability ChatLLM policy, because the transport names no
#: capability it serves (`tests/architecture/test_mcp_is_a_thin_adapter.py`).
_CHATLLM_FEATURE_OVERRIDES: Final[Mapping[Capability, str]] = MappingProxyType(
    {Capability.RECORDS_CITE: "citations"}
)


def chatllm_feature_override(capability: Capability) -> str | None:
    """A presentation label that replaces the family's, or `None`. Never a grant."""
    return _CHATLLM_FEATURE_OVERRIDES.get(capability)
