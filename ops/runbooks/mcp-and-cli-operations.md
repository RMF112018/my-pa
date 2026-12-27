# MCP and CLI operations

Running and calling the two transports that are not HTTP: the Model Context
Protocol server on stdio, and the operator CLI.

Every command below was executed against a **disposable** database
(`my_pa_wp4b2b_runbook_test`, created at head and dropped for the purpose) on
2026-08-02, **except where a transcript is marked otherwise** — three blocks
(`tools/list`, `tools/call capabilities.get`, and `invoke.py capabilities.get`)
were re-executed 2026-08-03 against a disposable database at head
`1a4c9e77b2d5`, and a fourth marker on the `initialize` handshake records that
that block was **left as recorded and not re-run**. Six blocks are carried
unchanged from the 2026-08-02 run. *Scope clause added 2026-08-03: this sentence
was an unqualified universal over a document holding transcripts from two runs at
two heads — the widest instance of that defect in this directory, and the one
nobody had named.*

Nothing here was run against the canonical `my_pa` database. **Measured, and this
is the real reason rather than the polite one:** canonical `my_pa` is at
`6c4d3ea82f10` while the chain ends at `1a4c9e77b2d5`, so it holds no `knowledge`
schema at all and neither transport could serve a request against it — the
composition fails its readiness check rather than reading anything. Even if it
could, it would write audit rows for requests nobody made. *Corrected 2026-08-03:
this said only that pointing a transport at canonical `my_pa` "would be safe to
read from and would write audit rows for requests nobody made".
[`gateway-operations.md`](gateway-operations.md) announced that exact correction
for its own copy of the sentence and the sibling was left uncorrected — an
incomplete class sweep inside a package whose subject is class sweeps.*

[`gateway-operations.md`](gateway-operations.md) covers the HTTP transport, the
error-code-to-status table, and the connection pools. Everything it says about
configuration, the audit trail, and what is *not* covered applies here too: the
three transports are one composition, and the differences are protocol only.

## Withdrawing the MCP surface (WP-28)

Two independent switches, both read once at startup and neither consulted per
request.

`MY_PA_MCP_SURFACE_DISABLED` is the kill switch. It is **off by default and the
surface serves**, which is the opposite default from the remote capture ingress
and is deliberate: this surface is a pipe an operator starts with
`apps/gateway.py mcp`, on stdio, with no socket and no credential, so serving is
already an act rather than an accident. The switch exists to *withdraw* the
surface from a client already using it. Engaged, `tools/list` publishes nothing
**and** `tools/call` is refused before the application is reached — a switch that
only hid the tools would leave every name a client already knows reachable. A
value that is not a boolean spelling refuses to start rather than being read as
`false`.

```
MY_PA_MCP_SURFACE_DISABLED=true apps/gateway.py mcp   # publishes nothing, refuses every call
```

`MY_PA_MCP_CLIENT_ID` binds the surface to a row in the existing capture-client
registry. Empty means no client is bound, which is the default. When it is set,
the process refuses to serve if that client is absent, belongs to another
Principal, or has been **revoked** — so `apps/cli/clients.py revoke` withdraws
this surface at the next start, with no second registry and nothing else to
remember.

**For local stdio this is identification, not authentication.** stdio carries no
credential, so that process presents no secret and verifies none. The separate
persistent remote MCP surface authenticates through the origin OAuth server and
resource-bound tokens, then resolves durable capability and purpose grants; it
does not reuse `MY_PA_MCP_CLIENT_ID` as authentication. See
`docs/operations/mcv-limitations.md` §13a.

**Restart is required for either switch to take effect.** Both are composed once
in `bootstrap.gateway`, and an already-running process keeps whatever it was
started with. To withdraw a surface immediately, stop the process.

## What is the same, and why that matters

All three transports call one function — `adapters.normalization.normalize` —
and none of them can build a request value of its own. A request that HTTP
refuses, MCP and the CLI refuse, with the same code, the same message, the same
`safe_details`, and the same audit event. That is `SPEC-AC-001`, and
The public vocabulary declares the capabilities counted in
[`docs/generated/repository-state.md`](../../docs/generated/repository-state.md).
`tests/contract/test_transport_parity.py` distinguishes that vocabulary from
the three hundred and seventy-one command-backed names and holds positive request
and response parity over the latter set. Its
separate unwired contract is vacuous now that no declared name is left without one,
without an MCP tool or command schema, while the generic HTTP/CLI name path
returns the canonical unsupported response.

Practically: **there is no capability reachable from a shell that is not
reachable over HTTP, and no authority that comes with being local.** The CLI is
handed the same principal the gateway is handed, by the same composition root,
and has no option that could change it.

## Configuration

The same single required variable as the gateway, and no default:

```text
MY_PA_DATABASE_URL=postgresql+psycopg://my_pa@localhost:5433/<database>
```

Supply the password out of band with `PGPASSWORD` or `~/.pgpass`. Neither
transport adds configuration of its own, opens a socket, reads a credential, or
configures TLS (`D-30`; `P00-OD-010` is open and reserved to the operator).

---

# The MCP server

## Running it

```bash
.venv/bin/python apps/gateway.py mcp
```

**This command is local stdio** (`D-26`). It speaks JSON-RPC on standard input
and standard output and binds nothing. There is no `--host`, `--port`, or
transport flag on this subcommand.

Persistent remote MCP is a separate `apps/gateway.py mcp-remote` subcommand
using authenticated Streamable HTTP. It is disabled by default and refuses to
start without the exact HTTPS origin OAuth settings; serving also requires the
durable database remote-security control. Requests are constrained by exact
host/origin and DNS-rebinding protections, resource- and scope-bound OAuth,
durable capability and purpose grants, feature/policy gates, and the independent
remote-write switch. Operator-only merge additionally requires the
server-resolved exact `remote.operator` durable capability set. This repository
state configures no live client or grant and does not activate, publish, or
deploy that ingress.

`MY_PA_MCP_DATABASE_WITNESS_ENABLED` defaults to `false` and requires
`MY_PA_MCP_DATABASE_PROFILES_ENABLED=true`. When separately enabled, a known,
authenticated, server-bound profile client calling `capabilities.get` for
`status_observation` can receive `CallToolResult._meta.my_pa_database_witness`.
The same closed witness JSON is mirrored in a second `TextContent` block so it
is available through model-visible protocol content; `_meta` alone is reserved
for components. The first text block remains the unchanged canonical response
envelope. The compact `my_pa.read` facade carries both channels for that canonical
call. The result envelope, tool catalog, purposes, grants and write ceiling stay
unchanged; no diagnostic tool or caller opt-in field is added. This source
change does not deploy, bind a client, change a grant or activate either flag.

The witness contains the server-issued correlation ID, effective `ro`/`rw`
profile and closed booleans. It reuses the role/target validation on the exact
data connection and observes `SHOW transaction_read_only` at the subsequent
request unit-of-work BEGIN, after the identity probe has rolled back. RO must
observe `on`; RW reports the actual value and may also observe `on` under server
defaults. Audit evidence is emitted only after that correlation's existing
independent audit transaction acknowledges COMMIT. The
`control_engine_independent_configured` field describes configured engine and pool
separation; it does **not** observe authentication/control SQL for the call.
Missing, mismatched or failed evidence produces no positive witness. A request
failure likewise carries none. Off, no extra `SHOW` or response metadata is
produced and the normal status response remains one text block. The mirrored
block counts toward the existing result byte limit; oversized and timed-out
responses expose neither a positive mirror nor positive `_meta`. Protocol
visibility does not establish delivery in a live app; that remains a future
authenticated acceptance check after separately authorized deployment/activation.

This proves the status request's actual unit-of-work transaction and audit
commit acknowledgement. It does not prove a business repository query, every
pool connection, future requests, crash recovery or live deployment. No SQL,
parameters, usernames, client IDs, credentials, paths or content enter witness
metadata, and no observations are logged or retained beyond the call.

`gsqs.start` is the deliberate exception to the remote write classification:
it remains visible when remote writes are disabled so an authenticated ChatLLM
caller can start the bounded synthetic B0 workflow. The server still supplies
its idempotency value and enforces the durable capability/purpose grant. This
does not widen any Entity write; `entities.merge.preview` and `entities.merge`
still require global remote writes and the exact `remote.operator` profile.

It is not usually run by hand. An MCP client launches it as a child process and
owns both pipes. The equivalent client configuration is a command and its
arguments:

```json
{
  "command": ".venv/bin/python",
  "args": ["apps/gateway.py", "mcp"],
  "env": { "MY_PA_DATABASE_URL": "postgresql+psycopg://my_pa@localhost:5433/my_pa" }
}
```

The NAS-08 placement preserves that lifecycle. Its example client config
launches the opt-in `frontier-mcp` container with `docker compose run --rm
--no-deps -T`; the container command remains exactly `python apps/gateway.py
mcp`. It has stdin, no TTY, no published or exposed port, and no reverse-proxy,
browser, or OAuth route. The example neither activates an external client nor
overrides the existing MCP kill switch.

**Startup output goes to standard error, and that is load-bearing.** Standard
output is the wire; a single line printed there is a parse failure on the
client's first read, before `initialize` has been answered.

```text
serving     mcp on stdio as my-pa
notice      sources.list, sources.metadata and sources.fetch answer 'unavailable' for every source no operator has registered; registration names the source's root by exact path, and this process configures none
```

## The handshake

Observed, in reply to an `initialize` naming protocol version `2025-06-18`:

```json
{"capabilities": {"experimental": {}, "tools": {"listChanged": false}},
 "protocolVersion": "2025-06-18",
 "serverInfo": {"name": "my-pa", "version": "0.1.0"}}
```

Only `tools` is declared. There are no resources, no prompts, no sampling, and
no completion — those handlers are not registered, so a client asking for one
gets a method-not-found from the SDK rather than an empty list from us.

**Re-executed 2026-08-03 and left as recorded, with one difference named.** The
`serverInfo` and the declared capability set came back identical. The
`protocolVersion` did **not**: the installed SDK's client now names
`2025-11-25` in its `initialize`, and the server answered with that. This
transcript is a reply to an `initialize` naming `2025-06-18` and stays as it
was, because rewriting it would record a *different* request's answer under the
old request's heading. What is unchanged is the part this section is about —
one declared capability, `tools`, and nothing else.

## The tool list

`tools/list` returns the tools **this process can serve**, and that is not the
same as the tools this build implements. The build declares **371** capability
names; 371 have application commands/handlers and no declared name is left without one.
The measured application composition with GoodNotes pull enabled has
**173 application-available capabilities**: 371 implemented handlers less the six
`documents.`, fifty-five `entities.`, nine `relationship_memory.`, and the seven
`knowledge.assertions.`, one `knowledge.discovery.checkpoint` and one
`record_events.provenance` handlers and the thirty-four record lineage S1, S2, S3 and S3.1 handlers (`issues.`, `records.`, `meetings.notes.`)
(`MY_PA_LINEAGE_ENABLED`) and the seven record lineage S4 Program-reporting handlers (`MY_PA_PROGRAM_REPORTING_ENABLED`) and the seven CPM Workbench Schedule handlers (`MY_PA_SCHEDULE_ENABLED`) and the twenty-six Schedule Scenarios S6-3 plane handlers (`MY_PA_SCHEDULE_SCENARIOS_ENABLED` with the Schedule switch) and the four `reports.transfer.` uploads (`begin`, `append`, `finalize`, `abort`) behind `MY_PA_REPORT_CONTENT_ROOT` (the report content store and its transfer staging) and the seventeen files workspace `files.` handlers behind `MY_PA_FILES_WORKSPACE_ROOT` and the six bulk-publication `files.publication.` handlers behind `MY_PA_FILES_PUBLICATION_ENABLED` (with that workspace) and the three `communications.` reads, `meetings.context.read` and the two mail status override writes behind `MY_PA_COMMUNICATIONS_ENABLED` and the seven P6 XER import handlers behind `MY_PA_SCHEDULE_P6_ENABLED` (with the Schedule switch) and the five `project_reports.` reads behind `MY_PA_PROJECT_REPORTS_ENABLED`, whose composition gates remain off. A local stdio MCP session has no authenticated
client identity, so it additionally withholds the three client-bound GoodNotes
pull operations and publishes **170 tools**. An authenticated MCP client against
that same 173-capability application composition sees all 173. These figures are
derived in `test_current_state_docs_derive_the_default_capability_split` from a
real `ApplicationService` and `published_tools`, not from a second list.

**The six `documents.` tools appear only when `MY_PA_MANAGED_DOCUMENT_ROOT` is
configured**, and nothing else gates them. There is no default location and no
inference: with the variable unset the composition root builds no managed byte
store, `capabilities.get` omits those names, `tools/list` omits those tools, and
a `tools/call` naming one is refused `unsupported`. Set the variable and the
same application composition serves 173 capabilities; its unauthenticated local
stdio MCP publication serves 173. The remaining composition-gated names are the
fifty-five `entities.` names, which `D-RI-20`
gates behind `MY_PA_RELATIONSHIP_INTELLIGENCE_ENABLED` on exactly the same terms
— and whose thirty-eight writes need
`MY_PA_RELATIONSHIP_INTELLIGENCE_WRITES_ENABLED` beside it, so a process with
the plane switch alone still withholds its write half — and the nine
`relationship_memory.` names, which need the plane variable *and*
`MY_PA_RELATIONSHIP_MEMORY_ENABLED`; and the seven `knowledge.assertions.` names and `knowledge.discovery.checkpoint`, which need
`MY_PA_KNOWLEDGE_ASSERTIONS_ENABLED` and the plane variable; a fully composed authenticated child publishes
all 371 implemented tools, every declared name now having a handler. An operator who expects `documents.create`
on the list and does not find it should look at that variable first — it is the
only thing that decides it. (Pointing the plane at real storage is `EXT-10` and
remains operator-gated; `docs/operations/mcv-limitations.md` section 13 states
the same gating and the plane's limits.)

Measured against a real child process — `.venv/bin/python apps/gateway.py mcp`
— by
`tests/contract/test_mcp_transport.py::test_a_real_child_process_publishes_only_what_it_was_composed_with`
(unconfigured local stdio: 170, with the three authenticated-client capabilities
absent) and
`::test_a_child_with_a_managed_root_publishes_every_locally_available_capability`
(fully feature-composed local stdio: 366, excluding those three and the two
KLP-WP-04 Knowledge discovery capabilities, which are served only to an
authenticated remote client).

**Current-state correction (2026-09-08):** earlier snapshots in this section
mixed declared capability totals, application availability, feature-gated
families, and local MCP publication. Their dated evidence remains in repository
history; the current claims above replace those incomparable figures and are
guarded against the real composition and transport filter.

**Re-executed 2026-08-03** — a real `stdio_client` spawning
`.venv/bin/python apps/gateway.py mcp` as a child process, against a disposable
database at head `1a4c9e77b2d5`. It said "eight tools" until this run, and the
four that arrived are the reason the paragraph below is worth having. Observed,
in the order the adapter emits them:

```text
capabilities.get  sources.list      sources.metadata  sources.fetch
sources.status    sources.enroll    knowledge.search  knowledge.read
capture.create    capture.revise    capture.read      capture.list
```

The list is **derived** rather than maintained: the names come from the
capability enum, each tool's description is its command's own documented
summary, and each tool's input schema is built from `RequestMetadata` plus the
fields of the command that capability builds. Nothing about a capability is
written down in the adapter — a new capability appears as a new tool with
the correct schema and nobody edits a list. **That claim is now measured rather
than asserted**: WP-6 added four capabilities and this list grew by four with no
change to `adapters/mcp`, which is what the re-execution above shows.

Observed description for `sources.list`:

```text
`sources.list`: the immediate children of one container.
```

The schema is the document the transport actually reads: the common request
metadata at the top level and the capability's own fields under `payload`.
`capability` is deliberately absent — the tool name carries it, and a document
that names it again is refused.

## Calling a tool

**Current-state correction (2026-08-28):** the tool list is derived from all
**255** implemented capability commands from the **255** declared names, and the schema's
current revision count and head are generated into [`docs/generated/repository-state.md`](../../docs/generated/repository-state.md) (`52a829ef718a` is additive on `6418b57081c3` for communications intelligence WP3a ingestion (twelve Principal-partitioned tables: the consumer-neutral `ingest_*` lifecycle and the `communication_*` evidence, with named-mutable-column, append-only and TRUNCATE-refusal triggers and a generated English search document; no vocabulary, grant or existing-object change); `6418b57081c3` is additive on `4d1069a7d84f` for communications intelligence WP2 Meeting provider bindings (the `meeting_series_provider_bindings` and `meeting_provider_bindings` tables: one provider identity per Meeting keyed by calendar reference, iCalendar UID and original start, with identity-immutability, one-kind-per-UID, append-only and TRUNCATE-refusal triggers, the `meeting_write_requests` capability CHECK widened to admit `meetings.provider.bind` and the internal `system.meeting_provider.sync` namespace, and `capability_is_known` restated to 310 names; no grant); `4d1069a7d84f` is additive on `640aaacc78e8` for ADR-020 Meeting prep briefs (the one `meeting_prep_versions` table: an immutable chain of full-body prep versions with its two indexes and append-only trigger; no vocabulary, grant or existing-object change); `640aaacc78e8` is additive on `b77334135653` for files workspace WP4 (the files plane: four `file_workspace_*` tables for upload and download tickets, preserved preimages, trash items and idempotency receipts, with append-only, guarded-update and TRUNCATE-refusal triggers, and `capability_is_known` and `purpose_is_known` restated to 309 and 70 names; no grant; nothing public until WP5); `b77334135653` is additive on `4c37731671fc` for Schedule Scenarios S6-3 revision B (the plane audit vocabulary: `capability_is_known` and `purpose_is_known` restated to 292 and 68 names; no table, row or grant); `4c37731671fc` is additive on `2a90f91dd786` for Reports Modernization WP01 (the general report plane schema: eight `report_*` tables at WP01, amended in place to eleven by the WP05b hold and retention ledgers and the WP06 transfer chunk ledger, with deferred head and lifecycle-cache references and append-only, guarded and TRUNCATE-refusal triggers; nothing public yet); `2a90f91dd786` is additive on `621ef6786c64` for Schedule Scenarios S6-2 (the scenario and baseline plane schema, revision A: eleven plane tables, the retired publication role and kind, the `record_links` storage-vocabulary widening; nothing public until S6-3); `621ef6786c64` is additive on `6c2306330ceb` for CPM Workbench S5b-2 (the Schedule audit and worker-plane vocabulary, R2 WP-03: the seven Schedule capability names and the `schedule_import`/`schedule_read` purposes admitted to the frozen `audit_events` closed sets and the `schedule` plane to `worker_heartbeats`; no table, no row and no grant); `6c2306330ceb` is additive on `023f8f7eb499` for CPM Workbench S5b-1 (the Schedule foundation, R2 WP-01: the seven `schedule_*` tables with their lifecycle, append-only and TRUNCATE guards, and the two database-only support uniques on `enrollments` and `source_object_versions`; no grant, and no audit or heartbeat vocabulary change); `023f8f7eb499` is additive on `c5260943d933` for record lineage Slice S3.1 (ADR-015 decision 15: the client provenance columns and CHECKs of the four lineage fact tables, the human channel's `confirm` revision and Project-link event, the request-row writer columns, the schema-2 report manifest, and the four S3.1 capability names admitted to the frozen `audit_events` capability set); `c5260943d933` is additive on `6f1476b8da52` for record lineage Slice S4 (ADR-015: the immutable Intelligence report manifest `intelligence_artifact_manifests`, its digest, append-only and TRUNCATE guards and the deferred every-artifact-has-a-manifest trigger); `6f1476b8da52` is additive on `d020b532ad7d` for record lineage Slice S3 (ADR-015: the per-Principal commit-mark knowledge clock, contest and reinstate, handoff corrections and the backfill dry-run ledger, and their database guards); `d020b532ad7d` is additive on `264310e0416a` for record lineage Slice S2 (ADR-015: Issue close and reopen with frozen closure evidence, the responsibility handoff ledger, composite-request links, member native versions and the S2 relation types, and their database guards); `264310e0416a` is additive on `b9025e7fb738` for record lineage Slice S1 (ADR-015: Issue Situations, typed record links with exact evidence anchors, and their database guards); `b9025e7fb738` is additive on `5c1e7a9b3d42` for WP-MCP-PROJ-05 legacy Project-Entity bridge reconciliation; `5c1e7a9b3d42` is additive on `c8f7ae406d47` and replaces `knowledge.commitments.counterparty_person_id` with `counterparty_entity_id` (an `ent_` identifier with a composite foreign key onto `entities (entity_id, principal_id)`), refusing in both directions while any Commitment row exists; `c8f7ae406d47` is additive on `a591b81f10a2` and adds the append-only `observability.mcp_interactions` MCP interaction log; `a591b81f10a2` is additive on `cc373834a485` for the Intelligence report type registry; `cc373834a485` is additive on `93f3aa113f58` and adds sixteen fields to `knowledge.projects` -- `aliases`, `project_number`, `sector`, `type`, `address`, `city`, `county`, `address_state`, `zip`, `value`, and six independent schedule dates -- with `project_number` unique per Principal; `93f3aa113f58` is additive on `6734f039f7a6` for Intelligence focus-area admission; `6734f039f7a6` is additive on `0641c354ca85` for KLP-WP-02 Knowledge Assertion layer; `0641c354ca85` is additive on `c8e4a1b70d35` for CRL-WP-03 Capture lifecycle; `c8e4a1b70d35` is additive on `1d9b248e7f83` for RE-DBH-01 Record Event TRUNCATE refusal; `1d9b248e7f83` is additive on `7d9a450dfd07` for WP-RE-01 Record Events; `7d9a450dfd07` is additive on `6f6ead27d122` for WP-MTG-04 Meeting records; `6f6ead27d122` is additive on `e6a4c2f91b73` for CCA-005 WP-TUX-01 legacy direct-Principal origin reconciliation; `e6a4c2f91b73` is additive on `c4f1a8e52d90` for R01-WP03 integrity; `c4f1a8e52d90` is additive on `b3e9d7a41c25` for WP-MCP-PROJ-03 continuity.projects.update/close and project_history; `b3e9d7a41c25` is additive on `9f2c8a1d4e70` for WP-MCP-PROJ-02 continuity.projects.read and the Project list keyset index; `9f2c8a1d4e70` is additive on `de5ec1c65857` for WP-MCP-PROJ-01 Project.version and the Continuity Project↔Entity bridge; `de5ec1c65857` is additive on `c1a8e4d70b29` for WP-TUX-01 task origin/closure/comments; `c1a8e4d70b29` is additive on `b8e4d6f20a11` for append-only `knowledge.capture_labels`; `b8e4d6f20a11` is additive on `f7a2c9d51e64` for the bounded Constraint synchronization backend; `f7a2c9d51e64` is additive on `4e9a1c7b2d60` and widens the two frozen `audit_events` closed sets to admit the twelve Constraint Management authoring capabilities together with the single `constraint_authoring` purpose, and no Constraint synchronisation vocabulary (PC-CM-IMP-WP07); `4e9a1c7b2d60` is additive on `c5b71e0a8d43` and normalizes account identity plus one-time digest-backed auth grants targeting the fixed local operator; `c5b71e0a8d43` is additive on `a1c9e4b72f80` and admits the six Constraint Management read capabilities `constraints.read`, `constraints.list`, `constraints.search`, `constraints.history`, `constraints.overview`, and `constraint_categories.list` together with the single `constraint_read` purpose, and no Constraint authoring or synchronisation vocabulary (PC-CM-IMP-WP04); `a1c9e4b72f80` is additive on `2774329487be` and admits `goodnotes.notebooks.list`, `goodnotes.pages.list`, `goodnotes.runs.list`, `goodnotes.read`, `goodnotes.search`, and `goodnotes.correct` together with `goodnotes_browse`, `goodnotes_read`, and `goodnotes_correction`; `2774329487be` is additive on `e8f2a6c9d104` and adds the fourteen-table Constraint-management plane (PC-CM-IMP-WP02); `e8f2a6c9d104` is additive on `d4e8b1c7a902` and adds immutable GoodNotes client lease policy and client-scoped attempt/completion uniqueness; `d4e8b1c7a902` is additive on `a4d8e31b2c90` and adds the Principal-partitioned canvas workspace overlay; `6a2f9d1c4b80` is additive on `c3f8a1d07e94` and adds five Principal-partitioned, content-free GoodNotes pull and semantic-review ledger tables while admitting `goodnotes.pull`, `goodnotes.complete`, and `goodnotes.status` to the frozen audit vocabulary; `c3f8a1d07e94` admits `entities.graph` on `b8e4d1a6c073`; corrected 2026-09-03 from
eighty-eight at `16f05c46b8c3`, on which `b8e4d1a6c073` is additive and
backfills one `display`-typed `entity_names` row per active `entities` row --
`display_value` from `entities.display_name`, `normalized_value` from
`entities.canonical_name`, never a `legal` name -- writing no
`entity_project_participations`, `entity_addresses` or
`entity_communication_methods` row and leaving `entity_aliases`,
`entity_assignments` and `entity_external_identifiers` untouched,
RI-ENT-WP-12; it was written against `c99cd8ed8d1c` and re-parented onto
`16f05c46b8c3` once RI-ENT-WP-10/11 merged so the chain holds one head,
RULING-M11, and eighty-nine was counted on the merged tree rather than derived
from either side; eighty-eight had been counted on the merged tree
2026-09-02: UI-IMP-WP02 corrected eighty-six at `c99cd8ed8d1c` to eighty-seven
at `2c00c9ac64bc` on 2026-09-01, RI-ENT-WP-10/11 corrected that same eighty-six
to its own eighty-seven at `16f05c46b8c3` on 2026-09-02, and neither figure is
true of a tree carrying both revisions; `16f05c46b8c3` is additive on
`2c00c9ac64bc` -- onto which it was re-parented at the base merge, both
revisions having been written against `c99cd8ed8d1c` -- and widens
three closed CHECK sets -- `audit_events.capability_is_known` from 115 to 135
values, `entity_mutation_events.a_mutated_record_family_is_known` from six to
eleven, and `entity_proposals.an_accepted_proposal_record_family_is_known` from
six to eleven for metadata parity with the shared
`_one_of(..., MutationRecordFamily, ...)` declaration -- so the capability
names RI-ENT-WP-10 and RI-ENT-WP-11 published, twenty in all, and their
five new record families can be recorded at all, `purpose_is_known` being
deliberately left alone because neither work package adds a `Purpose`;
`2c00c9ac64bc` is additive on `c99cd8ed8d1c` and adds WebAuthn credential,
challenge, recovery-code, and opaque session tables, UI-IMP-WP02;
corrected 2026-08-31 from
eighty-five at `1cda4d536268`, on which `c99cd8ed8d1c` is additive and
renames the seeded `entity_relationship_types` row `design_coordinates_with`
to `design_coordination_with` -- every other column unchanged -- closing
`EntityRelationshipType` to 35-of-35 parity with the taxonomy table by
admitting `DESIGN_COORDINATION_WITH` where `DESIGN_COORDINATES_WITH` had
tripped `tests/architecture/test_relationship_scoring_surface_is_denied.py`'s
"location tracking" pattern, the WP-08 blocker-clearing rename; corrected
2026-08-31 from eighty-four at `9a3f6c1e8d24`, on which `1cda4d536268` is
additive and adds the `entity_assertions`/`entity_assertion_evidence`
tables, binding
fact-level `assertion_status` and evidence to six Entity-bound record
families, RI-ENT-WP-07, closes `ENTITY-PROVENANCE-001`; `9a3f6c1e8d24` is
itself additive on `8dc3619891bb` and widens
the `entity_identity_effects`/`entity_identity_preview_ambiguities`/
`entity_identity_ambiguity_settlements` `record_family` CHECKs to admit six
new Entity-bound families, RI-ENT-WP-06b; `8dc3619891bb` is itself additive on
`17149a48fa30` and adds the `entity_relationship_types` table, re-pointing
`entity_relationships.relationship_type` at it by foreign key, RI-ENT-WP-06a;
`17149a48fa30` is itself additive on `f5b06925857e` and adds the
`entity_person_organization_affiliations` table, RI-ENT-WP-05; `f5b06925857e`
is itself additive and adds the
`entity_project_participations`/`entity_role_types`/`entity_discipline_types`
tables, RI-ENT-WP-04; `441b071bf37b` is itself additive on `7e114f822af2` and
adds the `entity_addresses`/`entity_communication_methods` tables,
RI-ENT-WP-03; `7e114f822af2` is itself additive on `b727e870d45e`, on which it adds the
`entity_names`/`entity_organization_profiles` tables, RI-ENT-WP-02; `b727e870d45e`
was itself corrected 2026-08-29 from seventy-seven at `8e1c4a7b2d90`, which it is
additive on); the
merged chain admits GSQS at `c4b0a1d9e827` immediately before Phase B continues
at `c7a1f04b9e63`. `capabilities.get` also reports content-free
`worker_planes`. The dated transcript below remains historical evidence for its
stated head.

The Work tool family includes the fourteen previously admitted Task/Commitment
names and the new `commitments.search`, `commitments.history`, and
`commitments.update` names. In full it publishes `tasks.read`, `tasks.list`,
`tasks.search`, `tasks.history`, `tasks.create`, `tasks.update`,
`tasks.transition`, `tasks.bulk_preview`, `tasks.bulk_confirm`,
`commitments.read`, `commitments.list`, `commitments.search`,
`commitments.history`, `commitments.waiting_on`, `commitments.create`,
`commitments.update`, and `commitments.close` when the surface is enabled.

Arguments are the same document the HTTP body carries. Observed for
`capabilities.get` with a valid envelope:

```text
isError: false
one text content block: the response envelope's canonical JSON
result.manifest.capabilities: 12, every one available, readiness.state: ready
```

Re-executed 2026-08-03 in the same session as the tool list above. It recorded
`8` until then.

**Current-state correction (2026-08-22):** MCP answers are no longer
universally one text content block. The 2026-08-03 transcript above remains
historical evidence for `capabilities.get` at its stated head. Raster-shaped
authorized successes (a pinned PNG projection: `media_type` `image/png`
plus renderer and digest fields) include a second `ImageContent` block
(`type=image`, `mimeType=image/png`) after the text envelope. The envelope
JSON remains the canonical application result and is still `content[0]`.
Failures and non-raster tools stay one text block. HTTP and the CLI are
unchanged: they still return the envelope only.

`isError` is a function of the envelope's own `error` field and of nothing else,
so a refusal is a tool result rather than a protocol error, and the content
block is the same bytes HTTP would have written as its body.

A request for a scope the principal does not hold:

```text
isError: true
{"...","error":{"code":"denied","message":"the request is not permitted for this
 principal, purpose, and scope","retry":"after_authority_change",
 "safe_details":[]},"result":null}
```

No denial reason in the body — it is in the audit trail, where an operator can
read it and a caller cannot.

A tool that does not exist (`sources.destroy`):

```text
isError: true
{"code":"invalid_request","correlation_id":"corr_…","message":"the request is
 malformed, incomplete, or contradictory","retry":"after_correction",
 "safe_details":[]}
```

That shape — a problem detail with no envelope around it — is what a request the
application never saw answers with, exactly as it is over HTTP. An envelope
requires the caller's `request_id`, and a request that could not be read has
none to carry.

Arguments larger than the transport ceiling are refused the same way, and the
oversized value is not echoed. The ceiling is the HTTP transport's own constant,
imported rather than restated, so all three transports enforce one number.

## Files workspace bytes (ADR-019)

File bytes never travel as tool arguments. A client moves them in this order
(contract `docs/architecture/files-workspace-contract.md` §10;
operations in [`files-workspace.md`](files-workspace.md)):

1. Call `files.upload.begin` (or `files.download.begin`). The result carries a
   relative `route` (`/files/v1/uploads/<id>`, `/files/v1/downloads/<id>`) and
   an `upload_token` / `download_token`, shown once.
2. Join the route to the remote MCP origin and send the token only as
   `Authorization: Bearer`. **Never put it in a URL**: a query string is
   refused (400), token or not.
3. Use the reference client, which reads the ticket from `MY_PA_FILES_TICKET`
   or `--token-file`, never the command line:

   ```sh
   MY_PA_FILES_TICKET=... python scripts/my_pa_files.py upload ./local.bin \
       --origin https://<remote MCP host> --route /files/v1/uploads/<id>
   ```

4. **Resume** by running it again with the same ticket: it asks HEAD for the
   server's offset and continues from there (uploads), or resumes `OUT.part`
   with `Range` while the ETag matches (downloads). The server cuts a download
   whose reader stalls for 30 s, that streams past 600 s, or whose ticket
   expires or loses its grant; the client's retries resume it the same way.
   Without `--overwrite` the client never replaces an `OUT` that appeared
   during the download: it exits 1 and keeps the verified bytes in `OUT.part`.
5. **Verify.** Pass `sha256` to `files.upload.begin` and `include_sha256` to
   `files.download.begin`; the client checks the bytes. Exit status 5 means a
   completing request lost its answer and the ticket is now closed (401): check
   `files.stat` before beginning again.

**Clients with native file handles (ChatGPT; ADR-019 Amendment 1, contract
§17).** Which path a client uses is fixed by what it can do, not by its name:

| Client | Upload | Download |
|---|---|---|
| ChatGPT (also when served the compact façade: `files.upload.begin`, `files.download.begin`, `files.list` and `files.search` are top-level tools beside `my_pa.*`, contract §17.4; real-ChatGPT behaviour of these descriptors awaits a re-proof) | Attach the file and call `files.upload.begin` with `path`; the client fills the top-level `source_file` (declared by `_meta["openai/fileParams"]`). The server fetches it and stores it in that one call: no ticket, no route. | Call `files.download.begin`. When the client is in `MY_PA_FILES_BROWSER_DOWNLOAD_CLIENT_IDS` the result carries `browser_download.url`, a single-use link (5 min by default) to show the user as a clickable link -- the Codex runtime does not read the `resource_link` (re-proof 2026-11-15, contract §17.6). Otherwise the `resource_link`. |
| Abacus (sandbox HTTP; no native handle) | Call `files.upload.begin` without `source_file` (top-level when served the compact façade, contract §17.4/§17.5). The answer's `transfer` names the method, URL and headers and its `usage` is a ready `curl` command reading the token from `MY_PA_FILES_TICKET` (set it to `upload_token`); the agent runs it in its sandbox, then checks `files.stat` with `include_sha256`. | Call `files.download.begin`; run `transfer.usage` with `MY_PA_FILES_TICKET` set to `download_token` (resume with `Range`). The `resource_link` is not delivered as a file in Abacus. |
| CLI / browser | The ticket flow above, or the reference client. | The ticket flow above. |

Prompt guidance for a ChatGPT connector: "To save an attached file to the
workspace, call `files.upload.begin` with the destination `path` and the file
attached; to give the user a workspace file, call `files.download.begin` and
return the file it links." A replace still needs `expected_version`. A
refusal `file_handle_refused` means the link could not be used (expired after
about a minute, or not an allowed host): attach the file again.
`file_handle_unsupported` means this server composes no handle fetcher. A file
that cannot be fetched within the 25 s deadline is refused; there is no
`files.fetch_url` and no base64 path for files.

A façade call whose `capability` is wrapped in quotes or backticks (`"files.write_text"`) is refused `unsupported` with the safe detail `capability_name_has_quotes` when the unquoted name is one the caller may use through that tool: send the bare name (contract §17.4).

Prompt guidance for an Abacus connector: "To save a file from your sandbox to
the workspace, call `files.upload.begin` with the destination `path` (never
`source_file`), then run the `transfer.usage` command in your sandbox with
`MY_PA_FILES_TICKET` set to `upload_token`; to fetch a workspace file, call
`files.download.begin` and run its `transfer.usage` with `download_token`."
Abacus against the deployed routes is unverified until an operator-authorized
re-proof, and whether an Abacus scheduled task has a sandbox VM is unknown.

## Meeting records (WP-MTG-01 through WP-MTG-06)

Meeting records are product-owned application data: a Meeting is written only
through the `meetings.` capabilities, never mirrored from or written back to a
calendar provider, and nothing here synchronizes with one. The six Meeting record
names are core — they belong to none of the three composition-gated families,
need no environment variable, and are therefore in the default application
composition and in every MCP publication that composition produces.

**The contract, by capability.**

| Capability | Purpose | Write | What it does |
|---|---|---|---|
| `meetings.create` | `meeting_authoring` | yes, additive | a standalone occurrence, the first occurrence of a new titled series, or a further occurrence of an existing series |
| `meetings.update` | `meeting_authoring` | yes | scalar fields, reschedule, cancel or reinstate, attendee replacement, attachment add/remove, note append/replace, Project association, series reassignment (attach, move or detach) |
| `meetings.series.update` | `meeting_authoring` | yes | the series title only; no occurrence title changes |
| `meetings.read` | `meeting_read` | no | the full Meeting: attendees, attachments, current note, description and link |
| `meetings.list` | `meeting_read` | no | keyset-paged triage rows inside the caller's partition |
| `meetings.search` | `meeting_read` | no | bounded lexical search; note text matches only the current note version |

- **Every write carries an idempotency key; updates also carry
  `expected_version`.** The same key with the same request replays the original
  receipt beside the Meeting's current state; the same key with a different
  request is an idempotency conflict; a stale `expected_version` conflicts and
  writes nothing. Reservation, parent lock, child rows, the immutable history
  receipt, the note version and request completion commit in the one unit of
  work `ApplicationService.invoke` opened, or none of them does.
- **There is no delete.** Cancellation is reversible and keeps the Meeting's
  identity. A series is a titled grouping of explicitly created occurrences: there
  is no recurrence rule and nothing is expanded. A start is an aware instant with
  its IANA zone retained; a naive time is refused.
- **Series membership is reassignable through `meetings.update`** (operator
  decision 2026-10-09, retiring AC-007): an absent `meeting_series_id` leaves
  membership unchanged; a series id attaches or moves the Meeting to an existing
  series of the same principal (a missing or foreign series is refused as not
  found); an explicit null detaches it to standalone. The Meeting keeps its
  identity; a change bumps its version and is recorded in its history, receipt
  and Record Event. The web BFF `PATCH /api/meetings/:meetingId` carries the
  same three states as `meetingSeriesId`: omitted is never sent, and an explicit
  null is forwarded as null.
- **Minimization.** A `meetings.list` or `meetings.search` row has no
  description, virtual link, attendee identity or email, and no note body; only
  `meetings.read` on a named Meeting returns them. An absent Meeting and another
  Principal's Meeting answer the same `not_found`. Errors carry field tokens from
  the fixed `SafeDetail` vocabulary and never the rejected value, the query text,
  or a database detail.
- **References stay in their own planes.** An attendee is a snapshot with an
  optional link to an active Person Entity, and a Meeting write never creates or
  merges an Entity. An attachment is a reference to a ManagedDocument the same
  Principal owns; attaching or detaching never changes the document.
- **Over the remote MCP path** the adapter stamps a content-addressed
  `idempotency_key` on `meetings.create`, `meetings.update` and
  `meetings.series.update`, refuses a caller-supplied one, and never stamps a
  read; no Meeting capability is server-replayed. The compact ChatLLM profile
  (`my_pa.describe`, `my_pa.read`, `my_pa.write`) exposes a `meetings` feature
  family, and each Meeting capability appears in it only for an authenticated
  client whose grants, purpose, capability version and write gates admit it.
- **Desired ChatLLM profile.** The repository's ChatLLM data profile is
  `chatllm-data-v40` (EIX-2: v39 plus `project_documents.facts` and `project_documents.document`, reads under `project_documents_read` with no switch; defined, not yet applied; v39 was BWFP WP7: v38 plus `files.publication.monitor`, under `file_publication_read`; defined, not yet applied; v38 was BWFP WP6: v37 plus the `files.publication.*` names of that package, conditional on `MY_PA_FILES_PUBLICATION_ENABLED` on top of the files workspace, `files.publication.status` under `file_publication_read` and the four writes under `file_publication_authoring`; defined, not yet applied; v37 was WP-NIX-2: v36 plus `project_documents.register` and `project_documents.corpus_search`, `DATA_REQUIRED` reads under `project_documents_read` with no switch, My PA's own register and corpus search over the owner's NAS corpus; v36 was WP-CITE: v35 plus `records.cite`, `DATA_REQUIRED` with no switch, a read under `record_lineage_read` that answers each of 1-50 record ids with its `[id | human]` citation or `unavailable`, in the profile for ChatLLM, ChatGPT, Grok and Claude alike; defined, not yet applied; see [`ops/runbooks/record-citations.md`](record-citations.md). v35 was WP-PDI-3: v34 plus the eight `project_documents.*` reads (`search`, `read`, `content_search`, `family`, `related`, `changes`, `coverage`, `status`), `DATA_REQUIRED` with no switch, reads under `project_documents_read`, in the profile for ChatLLM, ChatGPT, Grok and Claude alike; defined, not yet applied; see [`project-document-admission.md`](project-document-admission.md). v34 was WP-ELR-2a: v33 plus `knowledge.entity_links.read`, `DATA_REQUIRED` with no switch, a read under `entity_read`, in the profile for ChatLLM, ChatGPT, Grok and Claude alike; defined, not yet applied; see [`entity-links.md`](entity-links.md); it takes v34 because v33 shipped first. v33 was WP-RMNT-1: v30 plus `notebooks.transcription.pending` and `notebooks.transcription.pages` under `meeting_record_read` and `notebooks.transcription.submit`, a write under `meeting_authoring`, `DATA_REQUIRED` with no switch; see [`meeting-notebook-reads.md`](meeting-notebook-reads.md); v31 and v32 are reserved for WP-ELR-2 and WP-ELR-3 and were never issued. v30 was PREPLOOP WP5/WP6: v29 plus `prep.gaps.due`, `prep.gaps.search`, `prep.gaps.report`, `prep.lessons.list` and `prep.trends.read`, `DATA_REQUIRED` with no switch (the reads under `meeting_prep_review`, the gap report an additive remote write under `meeting_prep_review_authoring`); `prep.lesson.veto` is operator-only, attested to the local operator surface and excluded from every client; in the profile for ChatLLM, ChatGPT, Grok and Claude alike; defined, not yet applied; see [`prep-lessons.md`](prep-lessons.md)). v29 is PREPLOOP WP4: v28 plus `prep.reviews.due`, `prep.review.lease`, `prep.review.packet.read`, `prep.review.submit`, `prep.review.disputes` and `prep.review.read`, `DATA_REQUIRED` with no switch (reads under `meeting_prep_review`, the packet under `meeting_record_read`, the lease and the submit remote writes under `meeting_prep_review_authoring`); `prep.review.rule` is operator-only, attested to the local operator surface and excluded from every client; in the profile for ChatLLM, ChatGPT, Grok and Claude alike; defined, not yet applied; see [`prep-grading.md`](prep-grading.md). v28 is PREPLOOP WP2/WP3: v27 plus `prep.plan.read`, `prep.plan.refine`, `prep.run.submit` and `prep.run.read`, `DATA_REQUIRED` (no switch: the plan answers its semantic searches `not_composed` or `unavailable` while no local model is composed or reachable, and each source kind is searched only under the caller's own read grant for it; `prep.plan.read` and `prep.plan.refine` persist plan versions, so they are remote writes; `prep.run.submit` takes the client's formatted brief as an optional `brief_markdown`, stored verbatim as the prep with a footer naming the run (`prep_render_v2`), the items staying on the run), in the profile for ChatLLM, ChatGPT, Grok and Claude alike; defined, not yet applied; see [`prep-runs-and-planner.md`](prep-runs-and-planner.md). v27 is WP-SUS-2: v26 plus `standup_signals.pack`, `standup_signals.list` and `standup_signals.review`, `DATA_REQUIRED` with no switch (the reads are empty while the standup signal pass is off), in the profile for ChatLLM, ChatGPT, Grok and Claude alike; see [`standup-signals.md`](standup-signals.md) sections 6-10. v26 was WP-LMR-2: v25 plus `knowledge.semantic_search`, `DATA_REQUIRED` (no switch: it answers `unavailable` while no local model is composed, and each source kind is searched only under the caller's own read grant for it), in the profile for ChatLLM, ChatGPT, Grok and Claude alike; see [`local-model-index.md`](local-model-index.md) section 7. v25 is PREPLOOP WP1: v24 plus `meetings.transcript.attach` and `meetings.record.read`, `DATA_REQUIRED` (no switch: the attach answers `unavailable` until `MY_PA_MEETING_TRANSCRIPTS_WORKSPACE_ID` names a files workspace, and the record read serves notes and stored transcripts either way), in the profile for ChatLLM, ChatGPT and Grok alike; see [`meeting-record.md`](meeting-record.md). v24 is WP-CSIG: v23 plus `constraint_signals.list` and `constraint_signals.review`, `DATA_CONDITIONAL` on the Constraint Management plane (no switch of their own), granted to ChatLLM, ChatGPT and Grok alike; with the plane off it desires exactly v23. v23 is WP-CEREF: v22 plus `constraint_external_refs.list`, `.resolve`, `.bind` and `.unbind`, `DATA_CONDITIONAL` on the Constraint Management plane (no switch of their own), granted to ChatLLM, ChatGPT and Grok alike; with the plane off it desires exactly v22. v22 is WP-MS3: v21 plus `communications.status.set_override` and `communications.status.clear_override`, `DATA_CONDITIONAL` on `MY_PA_COMMUNICATIONS_ENABLED` (no switch of their own, ruling Q9), write grants under `communications_status_authoring` for ChatLLM, ChatGPT and Grok alike; with the switch off it desires exactly v21. v21 is meeting context WP5-S5: v20 plus `meetings.context.read`, `DATA_CONDITIONAL` on `MY_PA_COMMUNICATIONS_ENABLED` (no switch of its own, ruling D2), its grant to the operator profile only, purpose `communications_read`; v21 with that switch off desires exactly the v20 set; v20, project-report reads WP4P-S4: v19 plus the 5 `project_reports.*` reads, `DATA_CONDITIONAL` on `MY_PA_PROJECT_REPORTS_ENABLED`, their grants to the operator profile only, purpose `project_reports_read`; v20 with that switch off desires exactly the v19 set; v19, P6 XER import S7-4a: v17 plus the 7 P6 names, `schedule_publications.import_p6` and `schedule_p6_fields.set_captured` as write grants and the 5 `schedule_p6_*` reads, all `DATA_CONDITIONAL` on `MY_PA_SCHEDULE_P6_ENABLED` over `MY_PA_SCHEDULE_ENABLED`; v19 with that switch off desires exactly the v17 set; `chatllm-data-v18` was never issued; v17, communications intelligence WP4-S5: v16 plus the 3 `communications.*` reads, `DATA_CONDITIONAL` on `MY_PA_COMMUNICATIONS_ENABLED`, their grants to the operator profile only, purpose `communications_read`; v17 with that switch off desires exactly the v16 set; v16, WP3b-S4: v15 plus `meetings.provider.review` and `meetings.provider.reconcile`, both `DATA_REQUIRED` on the core plane, the profile to activate at the consolidated goal deploy instead of v15 (Manager ruling D13), their grants to the operator profile only (R-OP-2); v15, WP2-W3: v14 plus `meetings.provider.bind`, `DATA_REQUIRED` on the core plane; v14, files workspace WP5: the 17 `files.*` names, `DATA_CONDITIONAL` on `MY_PA_FILES_WORKSPACE_ROOT`; v14 with that root unset desires exactly the v13 set). Since `chatllm-data-v3` it has classified the six
  `meetings.` names as `DATA_REQUIRED`: reads under `meeting_read`, writes under
  `meeting_authoring`; `chatllm-data-v4` adds `record_events.list` under
  `record_event_read`; `chatllm-data-v5` adds `capture.archive` and
  `capture.restore` under `capture_authoring`; `chatllm-data-v6` (KLP-WP-03) adds
  the five `knowledge.assertions.` reads under `knowledge_assertion_read` and
  `knowledge.assertions.create` under `knowledge_assertion_authoring` as
  `DATA_CONDITIONAL` on `MY_PA_KNOWLEDGE_ASSERTIONS_ENABLED`, so a build with the
  plane off neither composes nor demands those grants; `chatllm-data-v7`
  (KLP-WP-04) classifies `knowledge.assertions.submit` and
  `knowledge.discovery.checkpoint` as `CONTROL_PLANE_EXCLUDED`: they are never
  part of the ordinary profile, the profile tooling refuses a client bound in
  `MY_PA_KNOWLEDGE_DISCOVERY_OAUTH_CLIENT_IDS` or
  `MY_PA_KNOWLEDGE_OPERATOR_REVIEW_OAUTH_CLIENT_IDS`, and only
  `knowledge-profile-plan`/`knowledge-profile-apply` install a bound client's
  exact profile (KLP Step 8: a client in
  `MY_PA_KNOWLEDGE_MANAGER_OAUTH_CLIENT_IDS` is the one exception. It keeps the
  ordinary profile, `profile-diff`/`profile-plan`/`profile-apply` expect `submit`
  and `checkpoint` for it under `knowledge_assertion_observation`, and
  `knowledge-profile-plan`/`knowledge-profile-apply` refuse it);
  `chatllm-data-v8` (KLP-WP-05) adds `record_events.provenance`
  under `record_event_provenance_read` as `DATA_CONDITIONAL` on the same
  Knowledge plane switch, and binds discovery clients to `knowledge-discovery-v2`;
  `chatllm-data-v9` adds the report type registry's `reports.types.create`
  under `report_authoring` (write) and `reports.types.list` under `report_read`
  as `DATA_REQUIRED`, with the rest of `reports.*`; `chatllm-data-v10` (record
  lineage P1, ADR-015 decision 16) adds the 34 client-usable lineage-plane names
  as `DATA_CONDITIONAL`: the 27 `issues.`, `records.` and `meetings.notes.` names
  on `MY_PA_LINEAGE_ENABLED` and the 7 S4 reads on `MY_PA_PROGRAM_REPORTING_ENABLED`
  as well (the 2 `programs.` reads also on the entity plane, `programs.overview`
  also on the Constraint plane), and classifies `issues.close`, `issues.reopen` and
  the 3 `confirm` names `CONTROL_PLANE_EXCLUDED` beside the 2 `records.backfill.`
  names, withheld from every client (`ops/runbooks/remote-mcp-cloudflare.md`,
  "Record lineage client exposure (P1)"); `chatllm-data-v11` (CPM Workbench S5b-2)
  adds the 6 Schedule reads under `schedule_read` as `DATA_CONDITIONAL` on
  `MY_PA_SCHEDULE_ENABLED` and classifies `schedule_publications.import`
  (`schedule_import`, operator-only) `CONTROL_PLANE_EXCLUDED`; `chatllm-data-v12`
  (Reports Modernization) adds the 11 standalone Reports names as
  `DATA_REQUIRED`: `reports.publish` and `reports.update` (write,
  `report_authoring`), `reports.history` (read, `report_read`),
  `reports.archive`, `reports.delete` and `reports.restore` (write,
  `report_lifecycle`), and the 5 `reports.transfer.*` names (`begin`, `append`,
  `finalize`, `abort`: write, `report_authoring`; `read_chunk`: read,
  `report_read`), so a client converged on `chatllm-data-v11` plans exactly
  those 11 adds. Reports took `chatllm-data-v12`; the Schedule scenarios bump
  (S6-3) took the next free version (operator decision 2026-11-05):
  `chatllm-data-v13` adds the 22 client-usable Schedule Scenarios names (6
  writes under `schedule_analysis_authoring`, 16 reads under
  `schedule_analysis_read`) as `DATA_CONDITIONAL` on `MY_PA_SCHEDULE_ENABLED` and
  `MY_PA_SCHEDULE_SCENARIOS_ENABLED` together, and classifies the 4 operator
  baseline decisions (`schedule_baselines.approve`, `.reject`, `.revoke`,
  `.set_governing`; `schedule_baseline_approval`) `CONTROL_PLANE_EXCLUDED`.
  v13 with `MY_PA_SCHEDULE_SCENARIOS_ENABLED` off desires exactly the v12 set,
  so a pending Reports commissioning uses v13 after this build; the operator
  procedure is `ops/runbooks/cpm-workbench.md` section 9.
  That is repository desire only. Whether any deployed client holds those
  grants is a runtime fact this document does not state.
- **Reports catalog (Reports Modernization WP04).** `reports.list` and
  `reports.search` take an optional `plane`: `intelligence` (the default),
  `standalone` or `all`. Omitted or `intelligence`, they run the legacy
  intelligence-artifact path unchanged, and the catalog fields below are
  refused. `standalone` reads the general report plane only; `all` merges it
  with the caller's current intelligence artifacts in one order, each item
  marked with its `plane`. These modes accept `type`, `topics`, `tags` (a report
  must carry all listed), `associated_with`, `lifecycle_states`,
  `created_from`/`created_to`, `report_date_from`/`report_date_to`, `page_size`
  and `cursor`. `lifecycle_states` defaults to `active`; archived and trashed
  reports appear only when listed explicitly, under the same `report_read` grant.
  `next_cursor` is opaque and bound to the Principal, operation, plane, filters,
  query and page size; any other use is refused as `invalid_request` (`CURSOR`).
  Order: `reports.list` is newest first (`created_at` DESC, then report id DESC);
  `reports.search` is by rank DESC, then `created_at` DESC, then report id DESC,
  where rank is the integer `floor(ts_rank * 1e6)` over a search document that
  weights the title A and the body B in both planes, so in `all` the standalone
  and intelligence pages merge into that one order (ids, compared in code-point
  order, break ties). The cursor has no TTL: list keyset keys (`created_at`, id)
  never change, so a list walk neither skips nor repeats; a search page's rank
  is the head version's, so a report updated (or whose head stops or starts
  matching the filters) between pages can be skipped or repeated.
  Search matches the head version only, over its title, summary, topics, tags
  and text extracted from the decoded content (a body, and JSON string values),
  truncated to the first 65,536 code points; transport bytes and Base64 are never
  indexed, and text past that bound is not searchable. Results carry no totals
  or counts. No capability, purpose or profile changes: the profile was
  `chatllm-data-v12` (now `chatllm-data-v13`, which changes nothing here).
- **Report creator attribution (Reports Modernization WP05).** The server
  derives who wrote a standalone report from the authorization alone, never
  from a request field: `kind` is `local_principal` (a local transport, keyed
  by the Principal) or `remote_client` (an authenticated remote client), and
  `id` is a `gcrt_` pseudonym of 40 lowercase hex characters. It supports
  equality only and never discloses the OAuth client id. It is an unkeyed
  SHA-256, so anyone who can guess the subject (a principal id or an OAuth
  client id) can confirm it; it hides the subject only from observers who
  cannot enumerate it, and a keyed derivation (which would rename every
  creator) is deferred. `reports.read` returns
  `creator` (who published the report) and `author` (who wrote that version);
  `reports.history` items carry `author`; standalone `reports.list` and
  `reports.search` items carry `creator`. Both take an optional `created_by`
  filter (a `gcrt_` id; a malformed one is `invalid_request` naming
  `created_by`) in the `standalone` and `all` planes only; in the legacy plane
  its presence is refused. It matches exactly, within the caller's Principal;
  an unknown or foreign creator yields an empty page, and in `all` no
  intelligence artifact matches it. A publish or update carrying `creator`,
  `created_by`, `author`, `authored_by`, `created_by_id` or `creator_id` is
  refused before anything is written.
- **gzip+base64 report content (Reports Modernization WP05).** Besides
  `identity` (`body`/`data`, at most 524,288 decoded bytes),
  `reports.publish` and `reports.update` accept content
  `{format, encoding: "gzip+base64", encoded}` with optional declared
  `original_byte_count`/`original_sha256` (of the gzip bytes) and
  `uncompressed_byte_count`/`uncompressed_sha256` (of the gunzipped bytes).
  `encoded` must be strict, canonical, padded standard Base64 with no
  whitespace, of exactly one gzip member. Its gunzipped bytes are at most
  16,777,216 and at most 256 times the gzip bytes, and the decoded (canonical)
  content is at most 16,777,216 bytes; `json`/`mixed` are measured as
  uploaded, so pretty-printed JSON counts its whitespace against the gunzipped
  bounds. The text is validated exactly as identity content is (UTF-8 body;
  for `json`/`mixed` a JSON text, `mixed` being exactly `{body, data}`).
  `json`/`mixed` data holds at most 262,144 JSON values and nests at most 32
  deep, both counted in the uploaded text before any parse (values as an
  upper bound: one, plus every `[`, `{` and `,` outside strings), which keeps
  a 16 MiB decode to a measured peak under 100 MiB. The whole request stays within the transport's
  762,288-byte ceiling. Any violation is `invalid_request` naming `content`,
  with `max_bytes` for the size, expansion and value-count bounds; no refusal
  echoes a value. With a report content store configured, decoded content
  above the inline threshold is stored in it; without one, both the gunzipped
  bytes of a `gzip+base64` upload and the decoded content must be within the
  inline threshold, else the request is refused the same way
  ([`managed-document-operations.md`](managed-document-operations.md)
  section 7). The gunzipped bound is the memory guard: a store-less server
  never inflates past the threshold, so pretty-printed JSON whose gunzipped
  text is above it is refused even when its canonical form would fit (send it
  compact, or as identity content). The server decodes one gzip upload at a
  time (a single process-wide permit, taken before the request's transaction
  opens): a concurrent gzip publish or update waits for the one being decoded
  (at most about two seconds of CPU each), identity content never waits, and
  the memory a decode needs is that of one request (about 94 MiB at 16 MiB).
  Known limits: a gzip request waits for the permit before it is authorized,
  so even a request that will be denied may wait behind one holder; and the
  wait has no timeout. It is bounded by the one holder's request, whose
  database statements are capped by `statement_timeout`, but a filesystem
  store write that hangs is not bounded. A `reports.update` whose `patch.content` has the head's format,
  encoding and decoded content is a metadata-only change that keeps the head's content, including
  its original gzip bytes; the new upload's bytes are not stored. A standalone
  `reports.read` returns `original_sha256` and
  `original_byte_count` for every version; with the body requested, a gzip
  version also returns the uploaded `encoded` byte for byte when the gzip
  bytes are at most 524,288, else `encoded_omitted: "exceeds_response_bound"`,
  and the body or data are returned only up to 524,288 decoded bytes, else
  `body_omitted: "exceeds_response_bound"` with every digest still present.
  Search indexes the decoded text, never Base64. Content above one request,
  and a body the read omits, move through the chunked transfer below.
- **Response bound, measured (Reports Modernization WP05).** The 524,288 read
  bound counts decoded bytes, not the bytes on the wire. Measured once through
  the compact facade (`my_pa.read`) on synthetic content: a 524,288-byte
  identity markdown read was 542,955 bytes; a gzip version at 524,288 decoded
  bytes with a 524,288-byte original, returning both body and `encoded`, was
  1,241,679 bytes; a 524,288-byte body made of control characters (each
  JSON-escaped) was about 3.59 MB, about 3.79 MB with `encoded`; a
  `body_omitted` read was about 2 to 9 KB. A 16,777,216-byte decoded report was
  published through the facade in a 194,866-byte request (145,935 gzip bytes,
  ratio 115). A client reading large bodies should allow for responses of that
  size.
- **Chunked report transfer (Reports Modernization WP06).** The transfer adds `reports.transfer.*`
  operations under no new purpose, none operator-only: `reports.transfer.begin`, `append`,
  `finalize` and `abort` (write, `report_authoring`) and
  `reports.transfer.read_chunk` (read, `report_read`). `begin` declares the
  content (`format`, `encoding`, `byte_count`, `sha256`, optional `ttl_seconds`
  300..86,400, default 3,600) and opens a `grxfr_` session bound to the calling
  client; a retry of the same keyed declaration while the session is live
  answers the original session. The content is sent as fixed 262,144-byte
  (256 KiB) chunks (the last may be shorter), at most 64 per session (16 MiB),
  each `append` carrying its `sequence`, Base64 `chunk` and `chunk_sha256`; an
  identical re-append is a replay, other bytes for a staged sequence a
  conflict. Quotas over live (open or finalized, unexpired) sessions: 4 per
  client, and 8 holding at most 64 MiB declared per Principal. `finalize` checks the whole digest and returns a one-use
  `content_token` exactly once; `reports.publish` or `reports.update` then
  takes `content: {"transfer": {"session_id", "content_token"}}` and consumes
  the session. `finalize` is not replayable: if its response is lost, `abort`
  and begin again (the same declaration opens a new session once the old one
  has ended). `read_chunk` returns a verified range (`offset`, `length`
  1..262,144) of a standalone version's `decoded` or `original` part with
  `chunk_sha256`, `eof` and `next_offset`, under the visibility of
  `reports.read`. Staging lives under `MY_PA_REPORT_CONTENT_ROOT/transfer`;
  without a report content root the four uploads are not composed (absent from
  `capabilities.get` and `tools/list`, refused `unsupported`), and
  `read_chunk` of a `managed_blob` version is `internal_error`. Consume and
  abort discard their session's staging after the commit, and every `begin`
  first moves the Principal's expired sessions (any client) to `expired` and
  discards their staging after its commit, so a Principal's staging stays
  bounded by its live quota plus the sessions that ended with no later
  `begin`. Those, and any staging whose discard failed, are collected by
  `apps/cli/report_content.py transfer-gc` on
  the operator's own schedule
  ([`managed-document-operations.md`](managed-document-operations.md)
  section 7.1). The 5 are part of `chatllm-data-v12`'s Reports delta (see
  "Desired ChatLLM profile" above), so a client converged on
  `chatllm-data-v11` plans them among its 11 adds; whether any deployed client
  holds the grants is a runtime fact this document does not state.

Evidence: `src/my_pa/application/meetings.py`,
`src/my_pa/contracts/v1/meetings.py`, `tests/contract/test_meeting_mcp.py`,
`tests/contract/test_meeting_contracts.py`,
`tests/database/test_meeting_application.py`,
`tests/unit/test_remote_request.py`, `tests/contract/test_chatllm_mcp_gateway.py`
and `tests/contract/test_chatllm_data_profile_diff.py`. The limits are
`docs/operations/mcv-limitations.md` section 14.

## Read-only Meeting commissioning procedure

**Implementation completion implies no deployment, no migration apply, no
profile apply, no grant mutation, no OAuth change and no write-gate change.**
Merged code, a green CI run and a passed exact-head review establish repository
truth only. Each of those actions needs its own separate operator
authorization, and nothing in this runbook grants one.

**Eight layers, kept separate.** A Meeting capability being usable by a remote
client is eight separate facts, and repository work can prove only the first
three, and those only as repository truth:

| # | Layer | What repository work can prove | Runtime status |
|---|---|---|---|
| 1 | Implemented handler | `_HANDLERS` parity and handler tests | repository truth |
| 2 | Composed | default and full composition tests | deployed composition unknown |
| 3 | Desired by the ChatLLM profile | policy and profile-diff tests | deployed profile version unknown |
| 4 | Durable grant present | nothing | unknown |
| 5 | Grant active | nothing | unknown |
| 6 | Remotely visible | test-only remote publication | unknown |
| 7 | Process, global and client write gates open | gate-logic tests only | unknown |
| 8 | Runtime invocation succeeds | synthetic tests on disposable databases | unknown |

"Unknown" means unknown until runtime evidence is recorded: repository truth, CI
and this runbook are not evidence for layers 4 to 8, or for the deployed state of
layers 2 and 3.

The procedure, in order. Steps marked **[separate operator authority]** are not
read-only and are never implied by implementation completion; every other step
only observes.

1. Reauthenticate the deployed image or commit and the deployed database's
   Alembic revision. At this repository head the chain's single head is
   `c8e4a1b70d35` (Record Event TRUNCATE refusal, directly on the Record Event
   revision `1d9b248e7f83`, itself on the Meeting revision `7d9a450dfd07`); the
   deployed database's revision is whatever it reports. The feed stays
   uncommissioned until an operator, under separate authority, applies the
   schema migration and the Record Event role provisioner, then passes
   `ops/postgres/verify_record_event_privileges.py`. This repository does not
   provision live credentials, mutate live roles, or apply either step.
2. **[separate operator authority]** Apply the migration to the intended
   persistent environment.
3. Check health and readiness without exposing data.
4. Run read-only `profile-diff` and `profile-plan` for the exact OAuth client,
   resource and scope.
5. Verify that the six Meeting record names are in the deployed process's composed
   set.
6. Verify that `my_pa.describe` with `feature` `meetings` lists them for the exact
   authenticated client only.
7. Verify each grant row's `capability_version`, purpose, `is_write`, resource,
   scope and active or revoked state against the profile policy.
8. Observe the process, global and client write-gate state. Never enable a gate
   to make validation pass.
9. **[separate operator authority]** Run `profile-apply` or any other grant
   mutation, and only if step 4 or step 7 found drift.
10. **[separate operator authority]** With synthetic, non-personal data, run one
    Meeting create, read, list, search, update and series-title update through the
    same remote MCP path ChatLLM uses.
11. Confirm that an idempotent retry creates no duplicate.
12. Confirm the cross-scope negative cases and that failures are sanitized.
13. Record the deployed SHA, migration head, active profile version,
    `capability_version`, describe evidence, grant convergence, write-gate state
    and the results.

The observing commands for steps 1, 3 and 4, run against the deployed commit's
tree and configuration:

```bash
python -m alembic heads
python apps/cli/health.py
python apps/cli/remote_mcp.py profile-diff \
  --oauth-client-id "$OAUTH_CLIENT_ID" --scope my-pa.read \
  --resource "$OAUTH_AUDIENCE" --profile-version chatllm-data-v40
python apps/cli/remote_mcp.py profile-plan \
  --oauth-client-id "$OAUTH_CLIENT_ID" --scope my-pa.read \
  --resource "$OAUTH_AUDIENCE" --profile-version chatllm-data-v40
```

`apps/cli/health.py` answers `not_at_head` for a database below `c8e4a1b70d35`,
and that answer does not authorize step 2. `profile-plan` lists what an apply
would change and changes nothing. `profile-apply`, `grant`, `revoke-grant`,
`control` and `set-client-writes` are mutations and belong only to steps 2 and 9
under their own authorization. `ops/runbooks/managed-knowledge-context.md` covers
the ChatLLM profile in general.

## Stopping it

Close the client's end of standard input, or signal the process. Either ends the
connection and the process exits `0`. Observed: `exit 0` after the client closed
`stdin` following three tool calls.

There is no graceful-shutdown timeout to configure, and nothing to drain: this
process is the client's child rather than a listening server, and a request
still running when the pipe closes finishes on its worker thread before the
interpreter exits. What a client should *not* do is send a request and
immediately close the pipe — observed, that call is answered
`{"code":-32000,"message":"Connection closed"}` by the client library, because
the connection ended before the reply could be written. The work itself still
completed and its audit row was still written.

---

# The operator CLI

## GoodNotes operator plane

The production-reachable GoodNotes command is `apps/cli/goodnotes.py`. Set
`MY_PA_GOODNOTES_ROOT` to the exact already-admitted source root and
`MY_PA_GOODNOTES_OCR_ROOT` to the separately admitted executable root, and
`MY_PA_GOODNOTES_OCR_EXECUTABLE` to an absolute executable inside it. Optional OCR
arguments are a JSON string list in `MY_PA_GOODNOTES_OCR_ARGUMENTS_JSON`; no
shell is used. In `local_operator` mode the command derives and pins the durable
local Principal. In `entra` mode it requires `--principal-id` as the explicit
owning partition; that identifier selects no authentication authority and the
repository/persistence boundaries still enforce the partition.

Run `reconcile --idempotency-key KEY`. Then use the ordinary authenticated
`review.list`, `review.decide`, and `knowledge.search` capabilities through
`apps/cli/invoke.py`; GoodNotes has no parallel review or search command. Reconcile
first fingerprints the manifest and closes its receipt check, then streams pages
through the aggregate-bounded OCR/model stage, then opens the durable transaction.
Never point it at an unverified root or a live personal source outside the
separately authorized pilot activation.

## Running it

```bash
.venv/bin/python apps/cli/invoke.py <capability> [options]
```

One capability per invocation. The envelope is options; the capability's own
fields are one JSON object:

```bash
.venv/bin/python apps/cli/invoke.py capabilities.get \
  --request-id req-1 \
  --purpose status_observation \
  --principal-id prn_0123456789abcdef \
  --requested-at 2026-08-02T12:00:00Z
```

**Re-executed 2026-08-03** against a disposable database at head
`1a4c9e77b2d5`. Observed: exit `0`, and one line of canonical JSON on standard
output — the response envelope, whose `result.manifest` lists **twelve**
capabilities `available`, `application/pdf` `decision_gated`, and
`readiness.state: ready`. Standard error was empty, measured at zero bytes. It
read "eight capabilities" until this run.

The full option set is `--request-id`, `--purpose`, `--principal-id`,
`--requested-at`, `--contract-version`, `--scope-source-id` and
`--scope-enrollment-id` (both repeatable), and `--payload`. That is every field
`RequestMetadata` declares except `capability`, which is the positional
argument. There is no option HTTP has and the CLI does not, and no option that
touches authority.

`--principal-id` is correlation input, not identity. The acting principal is the
process's own, and naming a different one does not become it.

```bash
.venv/bin/python apps/cli/invoke.py sources.list \
  --request-id req-2 --purpose source_inspection \
  --principal-id prn_0123456789abcdef --requested-at 2026-08-02T12:00:00Z \
  --payload '{"source_id":"src_0123456789abcdef"}'
```

Observed: exit `1`, and `error.code: denied` — the same answer the same request
gets over HTTP and MCP.

## Exit status and streams

Exit `0` when the envelope carries a result, `1` when it carries an error. There
is no status per error code: the code is in the envelope, which is where a
caller can read it, rather than encoded into eight bits a shell will mangle.

**Standard output carries the answer. Standard error stays empty.** Both halves
are deliberate. A caller redirecting one stream is not silently discarding the
other, and "this transport disclosed nothing" is a claim about one stream.

## What a bad command line does

`argparse`'s own error reporting is replaced. Its default prints a usage message
naming the value it rejected — which would put a `--payload` carrying a search
query onto a terminal and into a shell history — so every parse failure becomes
the same typed refusal instead. Observed:

```bash
.venv/bin/python apps/cli/invoke.py capabilities.get --secret hunter2
```

```text
exit 1
{"code":"invalid_request","correlation_id":"corr_…","message":"the request is
 malformed, incomplete, or contradictory","retry":"after_correction",
 "safe_details":[]}
```

The rejected value does not appear. The same is true of an unknown capability
(`sources.destroy`), a `--payload` that is not JSON, a `--payload` that is not
an object, an extra positional argument, and an option given without a value —
all observed as the identical document above with exit `1`.

`--help` still works and prints option names, never values.

## It is beside the other two, not instead of them

`apps/cli/` holds three operator programs and they share nothing but the
directory:

| Program | Plane |
| --- | --- |
| [`apps/cli/migration.py`](/apps/cli/migration.py) | the legacy-SQLite to PostgreSQL migration control plane — runs, phases, loads, resume |
| [`apps/cli/sources.py`](/apps/cli/sources.py) | source configuration — register a root, observe it, list what is configured |
| [`apps/cli/invoke.py`](/apps/cli/invoke.py) | one public capability, one response envelope |

They have no option in common except `--help`, which
`tests/contract/test_cli_transport.py` holds across all three. A migration phase
is not a capability, registering a source is not a capability, and merging any
two of them would have made one look like another —
`tests/architecture/test_operator_commands_are_not_capabilities.py` decides that
for `sources.py` mechanically rather than by this sentence.

---

## Checking the audit trail

Every request over either transport leaves one row, the same row the gateway
writes. Observed after the calls above — three over MCP, two over the CLI:

```text
allowed | capabilities.get | status_observation | (null)               | 0
denied  | sources.list     | source_inspection  | scope_not_authorized | 1
allowed | capabilities.get | status_observation | (null)               | 0
allowed | capabilities.get | status_observation | (null)               | 0
denied  | sources.list     | source_inspection  | scope_not_authorized | 1
```

There is no column recording which transport carried the request, and that is
correct: authority does not depend on the protocol, so an audit trail that
distinguished them would be recording something that is not part of the
decision. What identifies a run is the principal identifier, which is issued per
process.

## What this runbook does not cover

Authentication, TLS, ingress, exposing either transport beyond the local
machine, service supervision, deployment, and production activation. All
operator-gated (`AGENTS.md` §5); the first three are `P00-OD-010`, which is
open. Nothing here issues, reads, or requires a credential.

ChatLLM full-data-management policy, profile-diff/plan/apply, grant lifetime,
and commissioning are
[`managed-knowledge-context.md`](managed-knowledge-context.md). Production is
not activated. Live Abacus OAuth and production grant mutation remain
operator-gated.

`continuity.projects` / `.read` / `.create` / `.update` / `.close` nested
payload, versioning, lifecycle, Task association, and error vocabulary are
[`mcp-project-management.md`](mcp-project-management.md).

The remote `/mcp` interaction log and its operator CLI
(`apps/cli/mcp_interactions.py`) are
[`mcp-interaction-log.md`](mcp-interaction-log.md). It records the remote
process only; nothing in this runbook's stdio server or CLI is captured.

New implementation must use the neutral `my_pa` / `MY_PA_` namespace. Legacy
identities may appear only in explicit compatibility or evidence records.
