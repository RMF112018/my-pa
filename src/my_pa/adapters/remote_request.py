"""Server-owned request metadata for the remote MCP boundary.

A third-party MCP client supplies domain arguments. This module builds the
canonical envelope `normalize` already accepts: contract version, request
identity, request time, Principal, Purpose, and an empty declared scope.
Authorization still happens only in `ApplicationService.invoke`.

Caller-supplied copies of those fields are refused rather than merged. A
natural-language `purpose` is not a Purpose, and accepting one would turn a
misunderstanding into authority.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Callable, Mapping
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final

from my_pa.application.errors import InvalidRequestError, UnsupportedError
from my_pa.contracts.v1.base import CONTRACT_VERSION
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.common.time import format_rfc3339, utc_now
from my_pa.domain.identity.operation import (
    Capability,
    granted_purposes,
    permitted_purposes,
)
from my_pa.domain.identity.principal import Principal
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.lineage.vocabulary import (
    LINEAGE_WRITE_CAPABILITIES,
    OPEN_LINEAGE_WRITE_CAPABILITIES,
)
from my_pa.domain.source.registry import issue_identifier

__all__ = [
    "CANONICAL_REMOTE_PURPOSES",
    "KNOWLEDGE_SERVER_OWNED_FIELDS",
    "REMOTE_FILE_PARAM_FIELDS",
    "REMOTE_OWNED_PAYLOAD_FIELDS",
    "SERVER_OWNED_REMOTE_FIELDS",
    "compose_remote_arguments",
    "is_remote_idempotent",
    "is_server_replay_capability",
    "remote_file_params",
    "remote_tool_schema",
    "resolve_remote_purpose",
]

#: Writes whose canonical application handler persists a Principal-scoped
#: request receipt.  Unlike `_IDEMPOTENT_REMOTE_CAPABILITIES`, these commands
#: intentionally have no caller-shaped idempotency field: the remote boundary
#: derives the correlation identity itself and the same registry drives MCP's
#: `idempotentHint`.
_SERVER_REPLAY_REMOTE_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.ENTITIES_PROPOSALS_CREATE,
        Capability.RELATIONSHIP_MEMORY_PROPOSE,
        Capability.REVIEW_DECIDE,
    }
)


def is_server_replay_capability(capability: Capability) -> bool:
    """Whether remote retries are backed by the canonical request ledger."""
    return capability in _SERVER_REPLAY_REMOTE_CAPABILITIES


def is_remote_idempotent(capability: Capability) -> bool:
    """Whether a remote retry of `capability` replays: the MCP `idempotentHint`.

    Record lineage S3.1 (S3.1 contract section 7.13, D-17): the server-replay
    writes, and every lineage write (`LINEAGE_WRITE_CAPABILITIES`), whose
    server-derived key a remote caller's identical retry reuses. Schedule
    Scenarios S6-3 (S6-3-D06): the 6 client-usable plane writes too, whose
    client-bound stamped key replays a client's identical retry. P6 XER import
    S7-4a: the 2 P6 writes likewise, and WP-MS3's 2 mail status override
    writes. Every other keyed write keeps its unchanged
    annotation (a pre-existing residual).
    """
    return (
        capability in _SERVER_REPLAY_REMOTE_CAPABILITIES
        or capability.value in LINEAGE_WRITE_CAPABILITIES
        or capability in _CLIENT_BOUND_SCENARIO_WRITES
        or capability in _CLIENT_BOUND_P6_WRITES
        or capability in _CLIENT_BOUND_STATUS_WRITES
    )


#: Envelope fields a remote MCP caller may not state. `capability` is already
#: removed from published schemas because the tool name carries it; it is listed
#: here so a caller who sends it anyway is refused the same way.
SERVER_OWNED_REMOTE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "capability",
        "contract_version",
        "principal_id",
        "purpose",
        "request_id",
        "requested_at",
        "scope",
    }
)

#: Payload fields a remote MCP caller may not state. Replay safety is a server
#: concern: a model inventing `idempotency_key` is the same class of defect as
#: inventing `request_id`.
REMOTE_OWNED_PAYLOAD_FIELDS: Final[frozenset[str]] = frozenset({"idempotency_key"})

#: Payload fields the remote surface publishes at the top level of a tool's input
#: schema, and moves back under `payload` before `normalize` (files-workspace
#: contract section 17.2). A native file param is filled by the client only at
#: the top level it is declared at (`_meta["openai/fileParams"]`, which names
#: top-level fields), so the canonical command field `source_file` is lifted
#: there on this surface alone. A field, not a capability: any published payload
#: property of that name is lifted, and `remote_file_params` reports which.
REMOTE_FILE_PARAM_FIELDS: Final[frozenset[str]] = frozenset({"source_file"})

# Fields the scheduled GoodNotes client receives only as opaque server results.
# Refusing them specifically on the control-plane commands preserves the
# existing `goodnotes.work`/`content`/`propose` handles, where the same names
# are legitimate references returned by the server in an earlier step.
_GOODNOTES_PULL_SERVER_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "client_id",
        "completion_id",
        "context_id",
        "principal_id",
        "run_id",
        "page_version_id",
        "content_sha256",
        "result_sha256",
        "request_fingerprint",
        "idempotency_key",
    }
)
#: KLP-WP-03 (KLP-AC-018): the Knowledge Assertion fields only the server
#: derives -- from the authorization and, for discovery, the source profile. A
#: remote caller that states one is refused before a Purpose is chosen, at the
#: top level and inside `payload`, so a model can never declare who asserted a
#: fact, under what authority or how restricted it is.
KNOWLEDGE_SERVER_OWNED_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "principal_id",
        "actor_class",
        "authority",
        "authority_class",
        "source_classification",
        "classification",
        "independence_key",
        "epistemic_status",
    }
)
_KNOWLEDGE_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.KNOWLEDGE_ASSERTIONS_READ,
        Capability.KNOWLEDGE_ASSERTIONS_LIST,
        Capability.KNOWLEDGE_ASSERTIONS_SEARCH,
        Capability.KNOWLEDGE_ASSERTIONS_HISTORY,
        Capability.KNOWLEDGE_ASSERTIONS_REVEAL,
        Capability.KNOWLEDGE_ASSERTIONS_CREATE,
        # KLP-WP-04 (KLP-AC-018): the discovery pair refuses the same fields.
        Capability.KNOWLEDGE_ASSERTIONS_SUBMIT,
        Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT,
        # KLP-WP-05 (KLP-AC-018): provenance, the last KLP name. It takes only an event
        # id; who submitted, under what authority and how restricted are the
        # server's to read from the ledgers, never the caller's to state.
        Capability.RECORD_EVENTS_PROVENANCE,
    }
)
_CAPABILITY_OWNED_PAYLOAD_FIELDS: Final[Mapping[Capability, frozenset[str]]] = MappingProxyType(
    {
        Capability.GOODNOTES_PULL: _GOODNOTES_PULL_SERVER_FIELDS,
        Capability.GOODNOTES_COMPLETE: _GOODNOTES_PULL_SERVER_FIELDS,
        Capability.GOODNOTES_STATUS: _GOODNOTES_PULL_SERVER_FIELDS,
        **dict.fromkeys(_KNOWLEDGE_CAPABILITIES, KNOWLEDGE_SERVER_OWNED_FIELDS),
    }
)

_IDEMPOTENT_REMOTE_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.CAPTURE_CREATE,
        Capability.CAPTURE_REVISE,
        # CRL-WP-03. The remote key is a digest of the payload
        # `{capture_id, expected_lifecycle_revision, reason}`. Identical intent
        # replays; a changed intent hashes differently. Not server-replay:
        # the command has a caller key, which a remote caller may not send.
        Capability.CAPTURE_ARCHIVE,
        Capability.CAPTURE_RESTORE,
        Capability.SOURCES_ENROLL,
        Capability.DOCUMENTS_CREATE,
        Capability.DOCUMENTS_REVISE,
        Capability.CONTINUITY_PROJECTS_CREATE,
        Capability.CONTINUITY_PROJECTS_UPDATE,
        Capability.CONTINUITY_PROJECTS_CLOSE,
        Capability.CONTINUITY_SITUATIONS_CREATE,
        Capability.CONTINUITY_TASKS_CREATE,
        Capability.TASKS_CREATE,
        Capability.TASKS_UPDATE,
        Capability.TASKS_TRANSITION,
        Capability.TASKS_BULK_PREVIEW,
        Capability.TASKS_BULK_CONFIRM,
        Capability.TASKS_COMMENTS_CREATE,
        Capability.COMMITMENTS_CREATE,
        Capability.COMMITMENTS_UPDATE,
        Capability.COMMITMENTS_CLOSE,
        Capability.CONTEXT_FEEDBACK,
        Capability.GOODNOTES_PROPOSE,
        # Domain write published on the read-only remote profile so ChatLLM can
        # initiate synthetic B0 without `remote_writes_enabled`. The command
        # still requires `idempotency_key`; the server stamps it because the
        # caller must not.
        Capability.GSQS_START,
        # PC-CM-RUN01-WP05. `project_controls.configure` is here and
        # deliberately **not** in `_SERVER_REPLAY_REMOTE_CAPABILITIES`, which is
        # the set for writes that have no `idempotency_key` field at all and are
        # replayed through the canonical request ledger instead. This command
        # requires one -- its replay and conflict semantics are defined against
        # `constraint_project_settings_history (principal_id, idempotency_key)`
        # and are not expressible without it -- and `REMOTE_OWNED_PAYLOAD_FIELDS`
        # refuses a caller-supplied key, so without this entry a remote MCP
        # caller could not name one and could not call the tool at all. The
        # `gsqs.start` line above states the same arrangement in the same words.
        Capability.PROJECT_CONTROLS_CONFIGURE,
        # Version-bearing constraint authoring. The stamp includes
        # `expected_version` or `expected_versions`, so a later edit hashes
        # differently. The three creates stay out: an identical retry must not
        # collapse into one record. These names are not server-replay ledger
        # capabilities, and `idempotentHint` stays false.
        Capability.CONSTRAINTS_PUBLISH,
        Capability.CONSTRAINTS_UPDATE,
        Capability.CONSTRAINTS_TRANSITION,
        Capability.CONSTRAINTS_CLOSE,
        Capability.CONSTRAINTS_CLOSE_FOLLOW_UP,
        Capability.CONSTRAINTS_VOID,
        Capability.CONSTRAINTS_REOPEN,
        Capability.CONSTRAINT_CATEGORIES_UPDATE,
        Capability.CONSTRAINT_CATEGORIES_DEACTIVATE,
        Capability.CONSTRAINT_CATEGORIES_REORDER,
        # Report writes require `idempotency_key` on the command. ChatLLM cannot
        # send the key (`REMOTE_OWNED_PAYLOAD_FIELDS`) and the command cannot
        # omit it, so the server stamps it.
        Capability.REPORTS_BEGIN_CYCLE,
        Capability.REPORTS_COMMIT,
        Capability.REPORTS_RECORD_RUN_STATE,
        # Reports Modernization WP02: `reports.publish` requires the key its
        # receipt ledger arbitrates (`report_receipts (owner, operation,
        # idempotency_key)`), so the server stamps this set's payload hash. An
        # identical lost-response retry derives the same key and replays the
        # original receipt; a distinct optional `client_intent_id` hashes to a
        # distinct key and publishes a new report even for identical content.
        # Also client-bound (`_CLIENT_BOUND_KEY_CAPABILITIES`).
        Capability.REPORTS_PUBLISH,
        # Reports Modernization WP03: the four management writes require the key
        # the same receipt ledger arbitrates (operations `update`, `archive`,
        # `delete`, `restore`). The stamped payload hash covers
        # `expected_version` / `expected_lifecycle_revision`, so a lost-response
        # retry of the same move replays its original receipt while the next
        # deliberate move (a new expected value) derives a new key. Client-bound
        # too, for the reason `reports.publish` is.
        Capability.REPORTS_UPDATE,
        Capability.REPORTS_ARCHIVE,
        Capability.REPORTS_DELETE,
        Capability.REPORTS_RESTORE,
        # Reports Modernization WP06 (contract T7'): `reports.transfer.begin`
        # requires the key `report_transfer_sessions (owner_principal_id,
        # client_ref, idempotency_key)` arbitrates among the client's LIVE
        # sessions. The stamped payload hash covers the whole declaration
        # (format, encoding, byte_count, sha256, ttl_seconds), so a
        # lost-response retry replays the original session answer
        # (`replayed: true`) and never opens a second one; once that session
        # ended (consumed, aborted, expired) the identical declaration is a new
        # intent and opens a new session. Client-bound
        # too: the session is the client's own (T4), so B's identical
        # declaration opens B's session rather than naming A's.
        #
        # The other four transfer names are deliberately NOT here: their
        # commands have no `idempotency_key` field, and none needs one.
        # `reports.transfer.append` is idempotent by `(session, sequence)` (an
        # identical chunk replays as a no-op, a different one conflicts);
        # `reports.transfer.abort` is idempotent by state (an own aborted
        # session answers `replayed: true`); `reports.transfer.read_chunk` is a
        # read; and `reports.transfer.finalize` mints a one-use content token
        # whose raw value is never stored, so it is deliberately not replayable
        # (a lost finalize response means abort and begin again).
        Capability.REPORTS_TRANSFER_BEGIN,
        # The entity plane's eighteen keyed writes (Phase A). Every one of them
        # carries an `idempotency_key` its command validates and its repository
        # arbitrates against
        # `entity_mutation_events (principal_id, capability, idempotency_key)`,
        # so a remote caller that never supplies one still gets a replay rather
        # than a second write when its response is lost. `entities.observe` is
        # here with the rest: an ingest path is the caller most likely to retry.
        Capability.ENTITIES_CREATE,
        Capability.ENTITIES_UPDATE,
        Capability.ENTITIES_ARCHIVE,
        Capability.ENTITIES_RESTORE,
        Capability.ENTITIES_IDENTIFIERS_BIND,
        Capability.ENTITIES_IDENTIFIERS_RETIRE,
        Capability.ENTITIES_IDENTIFIERS_SUPERSEDE,
        Capability.ENTITIES_ALIASES_ADD,
        Capability.ENTITIES_ALIASES_RETIRE,
        Capability.ENTITIES_ALIASES_SUPERSEDE,
        Capability.ENTITIES_ASSIGNMENTS_CREATE,
        Capability.ENTITIES_ASSIGNMENTS_REVISE,
        Capability.ENTITIES_ASSIGNMENTS_END,
        Capability.ENTITIES_RELATIONSHIPS_CREATE,
        Capability.ENTITIES_RELATIONSHIPS_REVISE,
        Capability.ENTITIES_RELATIONSHIPS_END,
        Capability.ENTITIES_OBSERVE,
        Capability.ENTITIES_UNRESOLVED_MENTIONS_RESOLVE,
        # `RI-ENT-WP-11`'s record-family writes, here on the identical argument
        # and with nothing new to say: every one carries an `idempotency_key`
        # its command validates, and every one is arbitrated against the same
        # `entity_mutation_events (principal_id, capability, idempotency_key)`
        # -- reached through `record_mutation_event` rather than
        # `_append_mutation`, which is a difference in *which* writer touches the
        # unique and not in what the unique decides. So a remote caller that
        # never supplies a key still gets a replay rather than a second recorded
        # name when its response is lost.
        Capability.ENTITIES_NAMES_ADD,
        Capability.ENTITIES_NAMES_SUPERSEDE,
        Capability.ENTITIES_NAMES_RETIRE,
        Capability.ENTITIES_ADDRESSES_ADD,
        Capability.ENTITIES_ADDRESSES_REVISE,
        Capability.ENTITIES_ADDRESSES_RETIRE,
        Capability.ENTITIES_COMMUNICATION_ADD,
        Capability.ENTITIES_COMMUNICATION_REVISE,
        Capability.ENTITIES_COMMUNICATION_RETIRE,
        Capability.ENTITIES_PARTICIPATIONS_CREATE,
        Capability.ENTITIES_PARTICIPATIONS_REVISE,
        Capability.ENTITIES_PARTICIPATIONS_END,
        Capability.ENTITIES_AFFILIATIONS_CREATE,
        Capability.ENTITIES_AFFILIATIONS_REVISE,
        Capability.ENTITIES_AFFILIATIONS_END,
        # WP-MTG-06. The three Meeting writes each carry the `idempotency_key`
        # their command requires and `meeting_write_requests
        # (principal_id, capability, idempotency_key)` arbitrates, so a remote
        # caller that cannot supply one (`REMOTE_OWNED_PAYLOAD_FIELDS`) still
        # gets a replay rather than a second write when its response is lost.
        # The key is this set's generic one over the raw remote arguments --
        # sorted object keys, array order preserved -- and no Meeting-only
        # normalizer exists: reordered attendees may stamp a different key, and
        # the application's semantic request digest stays the authoritative
        # same-key/same-request discriminator. They are deliberately **not** in
        # `_SERVER_REPLAY_REMOTE_CAPABILITIES`, which is for writes with no key
        # field at all, and `meetings.read`/`list`/`search` stay out because a
        # read has no field to stamp.
        Capability.MEETINGS_CREATE,
        Capability.MEETINGS_UPDATE,
        Capability.MEETINGS_SERIES_UPDATE,
        # WP2-W3: `meetings.provider.bind` carries the same required key over
        # the same `meeting_write_requests` arbitration.
        Capability.MEETINGS_PROVIDER_BIND,
        # WP3b-S4: the reconcile batch key derives each bind item's key.
        Capability.MEETINGS_PROVIDER_RECONCILE,
        # KLP-WP-03 (R6 6.3). The remote explicit-create key is this set's
        # server-stamped payload hash, so an identical retry replays its stored
        # result permanently and a changed request hashes to a new key. The
        # application's frozen request digest stays the same-key discriminator.
        Capability.KNOWLEDGE_ASSERTIONS_CREATE,
        # KLP-WP-04 (R6 section 6.1). A checkpoint replays on
        # `(principal_id, authenticated_client_id, idempotency_key)`, and the
        # command requires the key; a remote caller may not state one
        # (`REMOTE_OWNED_PAYLOAD_FIELDS`), so the server stamps this set's payload
        # hash, exactly as for the explicit create. An identical lost-response
        # retry replays its stored result; a changed request (a new envelope, a
        # new expected version) hashes to a new key and is decided afresh.
        # `knowledge.assertions.submit` is deliberately NOT here: it has no key
        # field and replays on its candidate identity (principal, client,
        # profile, run, candidate -- `knowledge_submission_autonomous_candidate`).
        Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT,
        # Record lineage S1 (contract section 7). The four Issue writes each
        # require an `idempotency_key` arbitrated by `lineage_write_requests
        # (principal_id, capability, idempotency_key)`; a remote caller cannot
        # state one, so the server stamps this set's payload hash. The two
        # attested Project-link writes are still refused remotely by the
        # application (local operator only); they are here so their replay
        # identity is the same on every transport.
        Capability.ISSUES_CREATE,
        Capability.ISSUES_UPDATE,
        Capability.ISSUES_PROJECT_LINKS_ADD,
        Capability.ISSUES_PROJECT_LINKS_END,
        # The five attested link writes, on the same terms as the Project-link
        # pair: refused remotely by the application, here for one replay identity.
        Capability.ISSUES_MEMBERSHIPS_ADD,
        Capability.ISSUES_MEMBERSHIPS_END,
        Capability.RECORDS_ASSOCIATIONS_ASSERT,
        Capability.RECORDS_ASSOCIATIONS_CORRECT,
        Capability.RECORDS_ASSOCIATIONS_END,
        # Record lineage S2: the six attested writes, each keyed.
        Capability.ISSUES_CLOSE,
        Capability.ISSUES_REOPEN,
        Capability.ISSUES_MEMBERSHIPS_CORRECT,
        Capability.ISSUES_HANDOFFS_RECORD,
        Capability.ISSUES_WORK_CREATE_TASK,
        Capability.ISSUES_WORK_CREATE_COMMITMENT,
        # Record lineage S3: the four attested writes, each keyed.
        Capability.RECORDS_ASSOCIATIONS_CONTEST,
        Capability.RECORDS_ASSOCIATIONS_REINSTATE,
        Capability.ISSUES_HANDOFFS_CORRECT,
        Capability.RECORDS_BACKFILL_PLAN,
        # Record lineage S3.1: the 3 attested confirms, each keyed. Like the
        # attested writes above they are refused remotely by the application
        # (and withheld remotely as operator-only); here for one replay identity.
        Capability.RECORDS_ASSOCIATIONS_CONFIRM,
        Capability.ISSUES_MEMBERSHIPS_CONFIRM,
        Capability.ISSUES_PROJECT_LINKS_CONFIRM,
        # Reports Modernization WP05b: the 3 operator custody writes, each keyed
        # (the hold ledger's `(owner, operation, key)` and the retention history's
        # `(owner, key)`). On the confirms' terms: refused remotely by the
        # application (attested local operator only) and withheld remotely as
        # operator-only; here for one replay identity. `reports.retention.get`
        # is a read and has no key.
        Capability.REPORTS_HOLD_PLACE,
        Capability.REPORTS_HOLD_RELEASE,
        Capability.REPORTS_RETENTION_SET,
        # Schedule Scenarios S6-3 (S6-3-D06): the 6 client-usable plane writes
        # require the key their plane request ledger arbitrates
        # (`(principal_id, capability, idempotency_key)`), so the server stamps
        # it; a distinct optional `client_intent_id` derives a distinct key (the
        # Reports deliberate-repeat precedent). Also client-bound
        # (`_CLIENT_BOUND_SCENARIO_WRITES`).
        Capability.SCHEDULE_SCENARIOS_CREATE,
        Capability.SCHEDULE_SCENARIO_VERSIONS_CREATE,
        Capability.SCHEDULE_CPM_RUNS_CREATE,
        Capability.SCHEDULE_SCENARIO_OUTPUTS_RECORD,
        Capability.SCHEDULE_BASELINES_PROPOSE,
        Capability.SCHEDULE_BASELINES_WITHDRAW,
        # P6 XER import S7-4a (contract section 10.7): the 2 P6 writes require
        # the key their own arbitration reads -- the import's
        # `(principal_id, idempotency_key)` publication unique, the selection's
        # compare-and-swap chain -- so the server stamps it. Also client-bound
        # (`_CLIENT_BOUND_P6_WRITES`).
        Capability.SCHEDULE_PUBLICATIONS_IMPORT_P6,
        Capability.SCHEDULE_P6_FIELDS_SET_CAPTURED,
        # WP-MS3 (D0 section 6): the 2 mail status override writes require the
        # key their `(principal_id, idempotency_key)` unique arbitrates, so the
        # server stamps it. Also client-bound (`_CLIENT_BOUND_STATUS_WRITES`).
        Capability.COMMUNICATIONS_STATUS_SET_OVERRIDE,
        Capability.COMMUNICATIONS_STATUS_CLEAR_OVERRIDE,
        # **No keyless proposal or identity-correction write is here, and the reason is this set's
        # mechanism rather than a judgement about how replayable they are.**
        # Membership makes `compose_remote_arguments` derive a key and *insert it
        # into the payload*, so a capability here must have an
        # `idempotency_key` field on its command. None of the six does, and
        # that absence is itself the contract:
        #
        # * `entities.proposals.create` and `relationship_memory.propose` use
        #   the canonical Principal-scoped request ledger. The remote boundary
        #   gives an identical request a deterministic request ID, so the
        #   application handler replays its persisted result without inserting
        #   a caller-shaped field into either proposal command.
        # * `entities.merge` and `entities.split` are arbitrated by
        #   `UNIQUE (principal_id, idempotency_key)` on
        #   `entity_identity_operations`, and each key is derived by the handler
        #   from the preview it consumes — so an identical retry replays and a
        #   materially different request against the same preview conflicts, on
        #   local MCP, remote MCP and HTTP alike. Deriving it here would give the
        #   guarantee to one transport out of three.
        # * `entities.merge.preview` and `entities.split.preview` mint a fresh
        #   preview on every call and have no replay identity to key on at all.
        #
        # `REMOTE_OWNED_PAYLOAD_FIELDS` still refuses a caller-supplied
        # `idempotency_key` on every one of these paths, which is what operator §23's "do not
        # accept caller-selected remote idempotency keys" actually needs.
    }
)

#: Record lineage S3.1 (S3.1 contract section 4.9, D-18): the 14 open lineage
#: writes, whose derived key also binds the authenticated OAuth client. Two
#: remote clients sending the same payload so derive 2 keys and both reach the
#: identity rule (`created: false` for the second), while a client's own retry
#: derives its own key again and replays.
#:
#: Reports Modernization WP02: `reports.publish` too. Every remote client acts
#: for the one operator Principal, so an unbound key would let client B's first
#: publish of a body client A already published replay A's receipt: not a
#: cross-Principal leak (the key and the ledger are Principal-scoped), but a
#: cross-client existence signal (`replayed: true`) and a retry identity the
#: second client never had. A retry is one client's retry, so the key binds the
#: client: A's retry still replays, B publishes its own report.
#:
#: Reports Modernization WP03: the four management writes (`reports.update`,
#: `.archive`, `.delete`, `.restore`) too, for the same reason: client B's
#: identical move must reach the concurrency check on its own key (and so
#: refuse as stale) rather than replay client A's receipt. Every other
#: capability's derivation is unchanged.
#:
#: Reports Modernization WP06 (contract T4/T7): `reports.transfer.begin` too. A
#: transfer session belongs to one client (`client_ref`), and its keyed replay is
#: arbitrated per `(owner, client_ref, key)`; binding the derived key to the
#: client keeps the remote key and the ledger's identity the same, so client B's
#: identical declaration opens B's own session and never learns of A's.
_CLIENT_BOUND_REPORT_WRITES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.REPORTS_PUBLISH,
        Capability.REPORTS_UPDATE,
        Capability.REPORTS_ARCHIVE,
        Capability.REPORTS_DELETE,
        Capability.REPORTS_RESTORE,
        Capability.REPORTS_TRANSFER_BEGIN,
    }
)
#: Schedule Scenarios S6-3 (schedule-scenarios contract sections 6.7, 15.12.2,
#: R8-F09, S6-3-D06): the 6 client-usable plane writes. Every remote client acts
#: for the one operator Principal, so an unbound key would let client B's
#: identical request replay client A's scenario, version, run, output or
#: proposal; binding the client makes 2 clients' identical payloads 2 rows while
#: one client's own retry replays.
_CLIENT_BOUND_SCENARIO_WRITES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.SCHEDULE_SCENARIOS_CREATE,
        Capability.SCHEDULE_SCENARIO_VERSIONS_CREATE,
        Capability.SCHEDULE_CPM_RUNS_CREATE,
        Capability.SCHEDULE_SCENARIO_OUTPUTS_RECORD,
        Capability.SCHEDULE_BASELINES_PROPOSE,
        Capability.SCHEDULE_BASELINES_WITHDRAW,
    }
)
#: Files workspace (files-workspace contract section 5): the 10 `files.*`
#: writes. Each command requires `idempotency_key` and a remote caller may not
#: send one (`REMOTE_OWNED_PAYLOAD_FIELDS`), so the server stamps it -- but a
#: **fresh** key per call, never a digest of the payload. A file workspace is a
#: tree that changes outside any receipt: `mkdir a`, `trash a`, `mkdir a` is
#: the same payload twice, and a payload-derived key would replay the first
#: receipt (`replayed: true`, nothing created); an `upload.begin` retried after
#: its ticket was aborted would replay a ticket whose token is gone. Without
#: the replay a lost-response retry stays safe: no write overwrites by default
#: and a replace needs `expected_version`, so a retry answers `exists`,
#: `not_found` or `version_conflict` rather than writing twice. A caller that
#: supplies its own key (CLI, HTTP gateway) keeps the receipt replay. Not
#: client-bound and not `idempotentHint`: no remote retry replays.
_FRESH_KEY_REMOTE_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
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
#: P6 XER import S7-4a (contract section 10.7): the 2 P6 writes. Every remote
#: client acts for the one operator Principal, so an unbound key would let
#: client B's identical import or selection replay client A's receipt; binding
#: the client makes B's identical import reach content idempotency on its own key
#: (`already_present`) and B's identical selection reach the compare-and-swap,
#: while one client's own retry replays.
_CLIENT_BOUND_P6_WRITES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.SCHEDULE_PUBLICATIONS_IMPORT_P6,
        Capability.SCHEDULE_P6_FIELDS_SET_CAPTURED,
    }
)
#: WP-MS3 (D0 section 6): the 2 mail status override writes. Every remote client
#: acts for the one operator Principal, so an unbound key would let client B's
#: identical set replay client A's event; binding the client makes B's identical
#: set reach the chain on its own key (`unchanged` while A's override is active),
#: while one client's own retry replays.
_CLIENT_BOUND_STATUS_WRITES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.COMMUNICATIONS_STATUS_SET_OVERRIDE,
        Capability.COMMUNICATIONS_STATUS_CLEAR_OVERRIDE,
    }
)
_CLIENT_BOUND_KEY_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    capability
    for capability in _IDEMPOTENT_REMOTE_CAPABILITIES
    if capability.value in OPEN_LINEAGE_WRITE_CAPABILITIES
    or capability in _CLIENT_BOUND_REPORT_WRITES
    or capability in _CLIENT_BOUND_SCENARIO_WRITES
    or capability in _CLIENT_BOUND_P6_WRITES
    or capability in _CLIENT_BOUND_STATUS_WRITES
)

#: When more than one permitted purpose remains after grant intersection, the
#: remote boundary picks this one rather than asking the model. Only the
#: capabilities that actually have more than one permitted purpose belong here.
#:
#: `capabilities.get` — a ChatLLM read is status observation of the interface.
#: `security_validation` remains available to a client granted only that purpose.
#:
#: `sources.fetch` — a ChatLLM fetch is inspection of one object. Extraction is
#: a different act and stays available when it is the only granted purpose.
#:
#: **Phase B adds nothing here, and the emptiness is derived rather than
#: overlooked.** `resolve_remote_purpose` consults this mapping only when the
#: grant intersection leaves more than one purpose. Each of `entities.proposals.create`,
#: `relationship_memory.propose`, `entities.merge.preview` and `entities.merge`
#: permits exactly one purpose, so an entry for any of them could never be read
#: — it would be a statement that looks like policy and decides nothing.
CANONICAL_REMOTE_PURPOSES: Final[Mapping[Capability, Purpose]] = MappingProxyType(
    {
        Capability.CAPABILITIES_GET: Purpose.STATUS_OBSERVATION,
        Capability.SOURCES_FETCH: Purpose.SOURCE_INSPECTION,
    }
)

IdentifierIssuer = Callable[[IdKind], str]
Clock = Callable[[], datetime]


def resolve_remote_purpose(
    capability: Capability,
    grants: frozenset[tuple[Capability, Purpose | None]] | None,
) -> Purpose:
    """The one Purpose the remote boundary will stamp for `capability`.

    `grants is None` means the transport did not attach a grant ceiling — the
    same unrestricted remote test access that already skips the grant check
    after `normalize`. That is treated as a capability-wide grant.

    An empty grant set, a grant that does not mention `capability`, or an
    intersection that leaves no permitted purpose, is a refusal. Multiple
    remaining purposes use `CANONICAL_REMOTE_PURPOSES` when that value is in
    the intersection; otherwise the request fails closed.
    """
    if not permitted_purposes(capability):
        raise UnsupportedError()
    effective = granted_purposes(capability, grants)
    if not effective:
        raise UnsupportedError()
    if len(effective) == 1:
        return next(iter(effective))
    canonical = CANONICAL_REMOTE_PURPOSES.get(capability)
    if canonical is not None and canonical in effective:
        return canonical
    raise UnsupportedError()


def compose_remote_arguments(
    *,
    capability_name: str,
    arguments: Mapping[str, Any],
    principal: Principal,
    grants: frozenset[tuple[Capability, Purpose | None]] | None,
    clock: Clock = utc_now,
    issue_id: IdentifierIssuer = issue_identifier,
    authenticated_client_id: str | None = None,
) -> dict[str, Any]:
    """Build the document `normalize` reads, or refuse.

    The caller's mapping is copied only for the keys it is allowed to own.
    Server-owned fields are generated here. A caller that sent one is refused
    before a Purpose is chosen, so a forged purpose never wins.
    """
    if SERVER_OWNED_REMOTE_FIELDS.intersection(arguments):
        raise InvalidRequestError()
    lifted = REMOTE_FILE_PARAM_FIELDS.intersection(arguments)
    if lifted:
        # Section 17.2: a top-level file param goes back under `payload`. One
        # stated in both places is refused rather than resolved.
        nested = arguments.get("payload", {})
        if not isinstance(nested, Mapping) or lifted.intersection(nested):
            raise InvalidRequestError()
        arguments = {
            **{name: value for name, value in arguments.items() if name not in lifted},
            "payload": {**nested, **{name: arguments[name] for name in sorted(lifted)}},
        }
    try:
        capability = Capability(capability_name)
    except ValueError:
        raise InvalidRequestError() from None
    payload = arguments.get("payload")
    capability_owned_fields = _CAPABILITY_OWNED_PAYLOAD_FIELDS.get(capability, frozenset())
    if capability_owned_fields.intersection(arguments):
        raise InvalidRequestError()
    forbidden_payload_fields = REMOTE_OWNED_PAYLOAD_FIELDS | capability_owned_fields
    if isinstance(payload, Mapping) and forbidden_payload_fields.intersection(payload):
        raise InvalidRequestError()
    purpose = resolve_remote_purpose(capability, grants)
    composed = dict(arguments)
    if capability in _IDEMPOTENT_REMOTE_CAPABILITIES:
        domain = dict(payload) if isinstance(payload, Mapping) else {}
        keyed: dict[str, Any] = {
            "capability": capability.value,
            "principal_id": principal.principal_id,
            "payload": domain,
        }
        if capability in _CLIENT_BOUND_KEY_CAPABILITIES:
            # S3.1 section 4.9: the open lineage writes' key binds the client.
            keyed["client"] = authenticated_client_id
        digest = hashlib.sha256(json.dumps(keyed, sort_keys=True, default=str).encode()).hexdigest()
        composed["payload"] = {**domain, "idempotency_key": f"idk_{digest[:32]}"}
    elif capability in _FRESH_KEY_REMOTE_CAPABILITIES:
        domain = dict(payload) if isinstance(payload, Mapping) else {}
        composed["payload"] = {**domain, "idempotency_key": f"idk_{secrets.token_hex(16)}"}
    if is_server_replay_capability(capability):
        request_digest = hashlib.sha256(
            json.dumps(
                {
                    "capability": capability.value,
                    "principal_id": principal.principal_id,
                    "arguments": composed,
                },
                sort_keys=True,
                separators=(",", ":"),
                default=str,
            ).encode()
        ).hexdigest()
        request_id = f"corr_{request_digest[:32]}"
    else:
        request_id = issue_id(IdKind.CORRELATION)
    composed.update(
        {
            "contract_version": CONTRACT_VERSION,
            "request_id": request_id,
            "requested_at": format_rfc3339(clock()),
            "principal_id": principal.principal_id,
            "purpose": purpose.value,
            "scope": {"source_ids": [], "enrollment_ids": []},
        }
    )
    return composed


def remote_tool_schema(schema: Mapping[str, Any]) -> dict[str, Any]:
    """The published remote input schema: domain arguments only."""
    view = dict(schema)
    properties = {
        name: value
        for name, value in dict(view.get("properties", {})).items()
        if name not in SERVER_OWNED_REMOTE_FIELDS
    }
    view["properties"] = properties
    view["required"] = [
        name for name in view.get("required", []) if name not in SERVER_OWNED_REMOTE_FIELDS
    ]
    payload_schema = properties.get("payload")
    if isinstance(payload_schema, dict):
        payload_view = dict(payload_schema)
        payload_properties = {
            name: value
            for name, value in dict(payload_view.get("properties", {})).items()
            if name not in REMOTE_OWNED_PAYLOAD_FIELDS
        }
        payload_view["properties"] = payload_properties
        payload_view["required"] = [
            name
            for name in payload_view.get("required", [])
            if name not in REMOTE_OWNED_PAYLOAD_FIELDS
        ]
        for name in sorted(REMOTE_FILE_PARAM_FIELDS.intersection(payload_properties)):
            # Section 17.2: published at the top level, never required there.
            properties[name] = payload_properties.pop(name)
            payload_view["required"] = [
                field for field in payload_view["required"] if field != name
            ]
        properties["payload"] = payload_view
        view["properties"] = properties
    definitions = view.get("$defs")
    if not definitions:
        return view
    rendered = json.dumps(view)
    kept = {name: value for name, value in definitions.items() if f'"#/$defs/{name}"' in rendered}
    if kept:
        view["$defs"] = kept
    else:
        view.pop("$defs", None)
    return view


def remote_file_params(schema: Mapping[str, Any]) -> list[str]:
    """The top-level native file params of a published remote schema (section 17.2).

    What the tool declares as `_meta["openai/fileParams"]`: exactly the lifted
    fields `remote_tool_schema` placed at the top level, so the declaration
    cannot name a field the schema does not publish.
    """
    properties = schema.get("properties", {})
    return sorted(name for name in REMOTE_FILE_PARAM_FIELDS if name in properties)
