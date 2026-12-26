# Gateway operations

Running, calling, and stopping the `my-pa` HTTP gateway.

The same composition root also serves the Model Context Protocol on stdio
(`apps/gateway.py mcp`), and there is a third transport in `apps/cli/invoke.py`.
Both are covered by
[`mcp-and-cli-operations.md`](mcp-and-cli-operations.md); everything below about
configuration, statuses, connections, and the audit trail applies to all three,
because they are one composition and differ only in protocol.

Every command below was executed against a **disposable** database
(`my_pa_gateway_runbook_test`, created at head and dropped for the purpose) on
2026-08-02, **except where a transcript is marked otherwise** — one block, the
`capabilities.get` call, was re-executed 2026-08-03 against a disposable database
at head `1a4c9e77b2d5` and says so where it sits. *Scope clause added 2026-08-03:
this sentence was an unqualified universal over a document that had since acquired
a transcript from a different run at a different head, which is what
[`README.md`](README.md) asks a procedure to disclose.* Nothing here was run
against the canonical `my_pa` database.

**Corrected 2026-08-03: the reason first given here was incomplete, and the true
one is stronger.** It said pointing the gateway at canonical `my_pa` "would be
safe to read from and would write audit rows for requests nobody made", which
reads as politeness. Measured: canonical `my_pa` is at `6c4d3ea82f10` while the
chain ends at `1a4c9e77b2d5` (re-measured 2026-08-03; it was `af3d35efb9c0`
until WP-6 added the capture revision) and it carries **no `knowledge` schema**,
so it has
no `knowledge.audit_events` to commit the audit row every served request writes
— every request fails inside the unit of work and the caller is told
`internal_error`, which explains nothing (`D-61`, `D-65`). Run
`.venv/bin/python apps/cli/health.py` against a database before pointing this
process at it; that is what it is for, and
`ops/runbooks/end-to-end-operations.md` makes it step 1.

Everything below therefore describes a gateway over a database at head. **Head is
not the narrowest state in which it answers *something*** — at `9c6b4a18ed72`,
now two revisions behind head and one behind it when this was measured,
`capabilities.get` serves and `sources.list` answers as
it does at head (`D-61`) — but it is the narrowest state in which it answers
*everything*: at that same revision `sources.enroll` returns `internal_error`
because `af3d35efb9c0` creates `enrollment_objects`, and every `capture.*`
request does too, because `1a4c9e77b2d5` creates the capture tables and widens
`audit_events.capability` to admit a capture at all. Point this process at head.

## What the gateway is, and what it does not yet do

`apps/gateway.py` routes every public capability (the count is generated into
[`docs/generated/repository-state.md`](../../docs/generated/repository-state.md)) over HTTP on
loopback. Every one has an application handler. A default process serves
one hundred and seventy-three: one hundred and ninety-eight handler-implemented capabilities are composition-withheld, and none
is structurally unwired, so 198 of 371 total capabilities are unavailable or unwired.
One request is one call to `ApplicationService.invoke`, and the response body is
the envelope that call produced — the transport maps and does not decide.

**Corrected 2026-08-19: this line read "serves the fifty-four public
capabilities", and a default gateway does not.** Three families are composed
only when their variable is set — the six `documents.` names behind
`MY_PA_MANAGED_DOCUMENT_ROOT`, the fifty-five `entities.` names behind
`MY_PA_RELATIONSHIP_INTELLIGENCE_ENABLED` (whose thirty-eight writes need
`MY_PA_RELATIONSHIP_INTELLIGENCE_WRITES_ENABLED` as well), and the nine
`relationship_memory.` names behind `MY_PA_RELATIONSHIP_MEMORY_ENABLED` and the
entity plane together. KLP-WP-03 adds a fourth (KLP-WP-04 extends it): the seven `knowledge.assertions.` names and `knowledge.discovery.checkpoint`
behind `MY_PA_KNOWLEDGE_ASSERTIONS_ENABLED` and the entity plane together. None of
the five has a default. Even with the plane composed, `knowledge.assertions.submit`
and `knowledge.discovery.checkpoint` serve only a remote client listed in
`MY_PA_KNOWLEDGE_DISCOVERY_OAUTH_CLIENT_IDS` or, since KLP Step 8, in
`MY_PA_KNOWLEDGE_MANAGER_OAUTH_CLIENT_IDS`, and only when that client holds the
grant. An HTTP or CLI call answers `unsupported`. A non-empty discovery or
manager list also needs `MY_PA_KNOWLEDGE_CHECKPOINT_SIGNING_KEY`, or the process
refuses to start. The Knowledge client bindings, the seal rotation
and the `apps/cli/knowledge_source_profiles.py` operator procedures are in
[`managed-knowledge-context.md`](managed-knowledge-context.md).

**Enabling the Knowledge Assertion plane is a Record Event cursor-reset condition**
(KLP-WP-03, KLP-AC-141). `MY_PA_KNOWLEDGE_ASSERTIONS_ENABLED` defaults off and
the process refuses to start with it on unless
`MY_PA_RELATIONSHIP_INTELLIGENCE_ENABLED` is on too. With it off the
`knowledge_assertion` family is absent from `record_events.list`'s
`visible_families`; turning it on adds the family, and because the visible set is
part of every cursor's binding, a consumer's previously issued cursor then answers
`conflict(cursor)`. The consumer re-bootstraps exactly as after any family or
grant change: list from the start (no cursor) and keep the new high-watermark.
Turning the switch off again is the same reset in the other direction.

**Record lineage S1 (`MY_PA_LINEAGE_ENABLED`, default off).** The lineage plane
(ADR-015) has its own switch beside `MY_PA_KNOWLEDGE_ASSERTIONS_ENABLED` and depends
on no other. Off withholds every lineage capability it gates -- the `issues.`,
`records.` and `meetings.notes.` names (14 in the S1 set; S2, S3 and S3.1
widened it) -- from `capabilities.get`, readiness, the MCP tool list and the ChatLLM
profile, and an invocation answers `unsupported` and writes nothing. Turning it on
or off changes no row: the S1 schema is present and dormant either way. Since S3.1,
`issues.project_links.add` and `issues.project_links.end` are open writes a granted
remote client may call, recorded `client_identified` (both are in the P1 grant
table); only `issues.project_links.confirm` is attested to the local operator (the
CLI and this gateway's stamped operator surface), and a remote client never reaches
it. Whatever the
switch says, `tasks.create`, `commitments.create` and `continuity.tasks.create`
refuse an Issue `situation_id`.

**Record lineage client exposure (P1, ADR-015 decision 16).** Since the ChatLLM data
profile `chatllm-data-v10`, the 34 client-usable lineage-plane names are
`DATA_CONDITIONAL` for the ChatLLM profile: the planner desires them exactly when this
process composes them (`MY_PA_LINEAGE_ENABLED`, and `MY_PA_PROGRAM_REPORTING_ENABLED` for
the 7 S4 reads), and `issues.close`, `issues.reopen`, the 3 `confirm` names and both
`records.backfill.` names are `CONTROL_PLANE_EXCLUDED`, withheld from every client. The
production environment block, switch matrix, grant and companion tables, read-only recon
and residual risks are in
[`remote-mcp-cloudflare.md`, "Record lineage client exposure (P1)"](remote-mcp-cloudflare.md#record-lineage-client-exposure-p1).
The current profile is `chatllm-data-v40` (EIX-2: v39 plus `project_documents.facts` and `project_documents.document`, reads under `project_documents_read` with no switch; defined, not yet applied; v39 was BWFP WP7: v38 plus `files.publication.monitor`, under `file_publication_read`; defined, not yet applied; v38 was BWFP WP6: v37 plus the `files.publication.*` names of that package, conditional on `MY_PA_FILES_PUBLICATION_ENABLED` on top of the files workspace, `files.publication.status` under `file_publication_read` and the four writes under `file_publication_authoring`; defined, not yet applied; v37 was WP-NIX-2: v36 plus `project_documents.register` and `project_documents.corpus_search`, `DATA_REQUIRED` reads under `project_documents_read` with no switch, My PA's own register and corpus search over the owner's NAS corpus; v36 was WP-CITE: v35 plus `records.cite`, `DATA_REQUIRED` with no switch, a read under `record_lineage_read` that answers each of 1-50 record ids with its `[id | human]` citation or `unavailable`, in the profile for ChatLLM, ChatGPT, Grok and Claude alike; defined, not yet applied; see [`ops/runbooks/record-citations.md`](record-citations.md). v35 was WP-PDI-3: v34 plus the eight `project_documents.*` reads (`search`, `read`, `content_search`, `family`, `related`, `changes`, `coverage`, `status`), `DATA_REQUIRED` with no switch, reads under `project_documents_read`, in the profile for ChatLLM, ChatGPT, Grok and Claude alike; defined, not yet applied; see [`project-document-admission.md`](project-document-admission.md). v34 was WP-ELR-2a: v33 plus `knowledge.entity_links.read`, `DATA_REQUIRED` with no switch, a read under `entity_read`, in the profile for ChatLLM, ChatGPT, Grok and Claude alike; defined, not yet applied; see [`entity-links.md`](entity-links.md); it takes v34 because v33 shipped first. v33 was WP-RMNT-1: v30 plus `notebooks.transcription.pending` and `notebooks.transcription.pages` under `meeting_record_read` and `notebooks.transcription.submit`, a write under `meeting_authoring`, `DATA_REQUIRED` with no switch; see [`meeting-notebook-reads.md`](meeting-notebook-reads.md); v31 and v32 are reserved for WP-ELR-2 and WP-ELR-3 and were never issued. v30 was PREPLOOP WP5/WP6: v29 plus `prep.gaps.due`, `prep.gaps.search`, `prep.gaps.report`, `prep.lessons.list` and `prep.trends.read`, `DATA_REQUIRED` with no switch (the reads under `meeting_prep_review`, the gap report an additive remote write under `meeting_prep_review_authoring`); `prep.lesson.veto` is operator-only, attested to the local operator surface and excluded from every client; in the profile for ChatLLM, ChatGPT, Grok and Claude alike; defined, not yet applied; see [`prep-lessons.md`](prep-lessons.md)). v29 is PREPLOOP WP4: v28 plus `prep.reviews.due`, `prep.review.lease`, `prep.review.packet.read`, `prep.review.submit`, `prep.review.disputes` and `prep.review.read`, `DATA_REQUIRED` with no switch (reads under `meeting_prep_review`, the packet under `meeting_record_read`, the lease and the submit remote writes under `meeting_prep_review_authoring`); `prep.review.rule` is operator-only, attested to the local operator surface and excluded from every client; in the profile for ChatLLM, ChatGPT, Grok and Claude alike; defined, not yet applied; see [`prep-grading.md`](prep-grading.md). v28 is PREPLOOP WP2/WP3: v27 plus `prep.plan.read`, `prep.plan.refine`, `prep.run.submit` and `prep.run.read`, `DATA_REQUIRED` (no switch: the plan answers its semantic searches `not_composed` or `unavailable` while no local model is composed or reachable, and each source kind is searched only under the caller's own read grant for it; `prep.plan.read` and `prep.plan.refine` persist plan versions, so they are remote writes), in the profile for ChatLLM, ChatGPT, Grok and Claude alike; defined, not yet applied; see [`prep-runs-and-planner.md`](prep-runs-and-planner.md). v27 is WP-SUS-2: v26 plus `standup_signals.pack`, `standup_signals.list` and `standup_signals.review`, `DATA_REQUIRED` with no switch (the reads are empty while the standup signal pass is off), in the profile for ChatLLM, ChatGPT, Grok and Claude alike; see [`standup-signals.md`](standup-signals.md) sections 6-10. v26 was WP-LMR-2: v25 plus `knowledge.semantic_search`, `DATA_REQUIRED` (no switch: it answers `unavailable` while no local model is composed, and each source kind is searched only under the caller's own read grant for it), in the profile for ChatLLM, ChatGPT, Grok and Claude alike; see [`local-model-index.md`](local-model-index.md) section 7. v25 is PREPLOOP WP1: v24 plus `meetings.transcript.attach` and `meetings.record.read`, `DATA_REQUIRED` (no switch: the attach answers `unavailable` until `MY_PA_MEETING_TRANSCRIPTS_WORKSPACE_ID` names a files workspace, and the record read serves notes and stored transcripts either way), in the profile for ChatLLM, ChatGPT and Grok alike; see [`meeting-record.md`](meeting-record.md). v24 is WP-CSIG: v23 plus `constraint_signals.list` and `constraint_signals.review`, `DATA_CONDITIONAL` on the Constraint Management plane (no switch of their own), granted to ChatLLM, ChatGPT and Grok alike; with the plane off it desires exactly v23. v23 is WP-CEREF: v22 plus `constraint_external_refs.list`, `.resolve`, `.bind` and `.unbind`, `DATA_CONDITIONAL` on the Constraint Management plane (no switch of their own), granted to ChatLLM, ChatGPT and Grok alike; with the plane off it desires exactly v22. v22 is WP-MS3: v21 plus `communications.status.set_override` and `communications.status.clear_override`, `DATA_CONDITIONAL` on `MY_PA_COMMUNICATIONS_ENABLED` (no switch of their own, ruling Q9), write grants under `communications_status_authoring` for ChatLLM, ChatGPT and Grok alike; with the switch off it desires exactly v21. v21 is meeting context WP5-S5: v20 plus `meetings.context.read`, `DATA_CONDITIONAL` on `MY_PA_COMMUNICATIONS_ENABLED` (no switch of its own, ruling D2), its grant to the operator profile only, purpose `communications_read`; v21 with that switch off desires exactly the v20 set; v20, project-report reads WP4P-S4: v19 plus the 5 `project_reports.*` reads, `DATA_CONDITIONAL` on `MY_PA_PROJECT_REPORTS_ENABLED`, their grants to the operator profile only, purpose `project_reports_read`; v20 with that switch off desires exactly the v19 set; v19, P6 XER import S7-4a: v17 plus the 7 P6 names, `schedule_publications.import_p6` and `schedule_p6_fields.set_captured` as write grants and the 5 `schedule_p6_*` reads, all `DATA_CONDITIONAL` on `MY_PA_SCHEDULE_P6_ENABLED` over `MY_PA_SCHEDULE_ENABLED`; v19 with that switch off desires exactly the v17 set; `chatllm-data-v18` was never issued; v17, communications intelligence WP4-S5: v16 plus the 3 `communications.*` reads, `DATA_CONDITIONAL` on `MY_PA_COMMUNICATIONS_ENABLED`, their grants to the operator profile only, purpose `communications_read`; v17 with that switch off desires exactly the v16 set; v16, WP3b-S4: v15 plus `meetings.provider.review` and `meetings.provider.reconcile`, both `DATA_REQUIRED` on the core plane, the profile to activate at the consolidated goal deploy instead of v15 (Manager ruling D13), their grants to the operator profile only (R-OP-2); v15, WP2-W3: v14 plus `meetings.provider.bind`, `DATA_REQUIRED` on the core plane; v14, files workspace WP5: the 17 `files.*` names, `DATA_CONDITIONAL` on `MY_PA_FILES_WORKSPACE_ROOT`; v14 with that root unset desires exactly the v13 set). `chatllm-data-v13` (Schedule Scenarios S6-3) adds the 22 client-usable Schedule
Scenarios names (6 writes under `schedule_analysis_authoring`, 16 reads under
`schedule_analysis_read`) as `DATA_CONDITIONAL` on `MY_PA_SCHEDULE_ENABLED` and
`MY_PA_SCHEDULE_SCENARIOS_ENABLED` together, and keeps the 4 operator baseline decisions
(`schedule_baselines.approve`, `.reject`, `.revoke`, `.set_governing`)
`CONTROL_PLANE_EXCLUDED`. v13 with `MY_PA_SCHEDULE_SCENARIOS_ENABLED` off desires exactly
the v12 set, so a pending Reports commissioning uses v13 after this build.
`chatllm-data-v12` (Reports Modernization) added only the 11
standalone Reports names as `DATA_REQUIRED` (no plane switch): `reports.publish` and
`reports.update` under `report_authoring` (write), `reports.history` under `report_read`,
`reports.archive`, `reports.delete` (recoverable Trash) and `reports.restore` under the new
`report_lifecycle` purpose (write), which `report_authoring` never implies, and the 5
`reports.transfer.*` names (`begin`, `append`, `finalize`, `abort` under
`report_authoring`, write; `read_chunk` under `report_read`); `profile-plan` for a client
converged on `chatllm-data-v11` adds exactly those 11 grants. Reports took
`chatllm-data-v12`; the Schedule scenarios bump (S6-3) took the next free version,
`chatllm-data-v13` (operator decision 2026-11-05). `reports.publish`'s
inline identity content limit is 524,288 decoded UTF-8 bytes (WP05 `gzip+base64` bounds: `mcp-and-cli-operations.md`), but the whole JSON request must also fit the 762,288-byte
`MAX_REQUEST_BYTES` request ceiling, so heavily escaped content (quotes, backslashes,
control characters, `\u`-escaped non-ASCII) may need to be smaller; a request over the
ceiling is refused at the transport (HTTP 413) before any handler runs. `chatllm-data-v11` (CPM Workbench S5b-2) added the 6 Schedule reads
as `DATA_CONDITIONAL` on `MY_PA_SCHEDULE_ENABLED` (default off) and classifies
`schedule_publications.import` `CONTROL_PLANE_EXCLUDED`: it is operator-only and attested
to the local CLI or this gateway's stamped operator surface.

**Record lineage S3 backfill (`MY_PA_LINEAGE_BACKFILL_ENABLED`, default off).** The
two operator-only backfill dry-run capabilities, `records.backfill.plan` and
`records.backfill.report`, are served only while this switch **and**
`MY_PA_LINEAGE_ENABLED` are on, so enabling lineage never enables a backfill; with
either off both are withheld from `capabilities.get`, readiness and the MCP tool
list, and an invocation answers `unsupported` before authority, reservation or
replay. A plan run is a durable ledger write (never a link). Enabling it, or
running the dry run against any real database, is an operator gate (S3 contract
section 13).

**Record lineage S4 Program reporting (`MY_PA_PROGRAM_REPORTING_ENABLED`, default
off).** The seven S4 reads -- `programs.members.resolve`, `programs.overview`, the
four `commitments.v2.` sibling Commitment reads and `reports.manifest` -- are served
only while this switch **and** `MY_PA_LINEAGE_ENABLED` are on; the two `programs.`
reads also need `MY_PA_RELATIONSHIP_INTELLIGENCE_ENABLED` (their subjects are
Entities), and `programs.overview` the Constraint plane. With either switch off all
seven are withheld from `capabilities.get`, readiness and the MCP tool list, and an
invocation answers `unsupported` before any read. With the switch on the gateway
builds a **third** connection pool of five for the Program read snapshot (2 s
statement timeout, 1 s checkout timeout), so one gateway process holds up to fifteen
backends instead of ten; sizing that budget in production is an operator item (S4
contract section 13). Report manifests are written for every new Intelligence
artifact whatever the switch says (S4 D-21). Enabling it anywhere but a test is an
operator gate. A restricted MCP profile composition (`MY_PA_MCP_DATABASE_PROFILES_ENABLED`,
an injected `data_engine`) builds no Program pool and does not serve `programs.*`; a
commit there records `not_attempted`, no profile ceiling admits an S4 name, and the
manifest table cannot be granted to an MCP role (S4 contract D-46). Exposing S4
through MCP profiles is a later operator-gated profile and grant decision.
`MY_PA_MCP_DATABASE_PROFILE_OPT_INS` (record lineage S3.1 contract section 7.11)
names, comma- or space-separated, lineage reads and writes from two closed,
code-owned sets that the restricted profiles' ceilings also admit -- reads on both
profiles, writes on `rw` only. It is **empty by default**, and it fails closed: a
name outside those sets (`issues.close`, `issues.reopen`, the three confirms,
`records.backfill.*`, the two `programs.*` reads and `reports.manifest` are never
admissible), or any name while `MY_PA_MCP_DATABASE_PROFILES_ENABLED` is off,
refuses to start. It never issues a grant: a profile client still reaches only what
its own durable grants name. No privilege mechanism exists yet for the existing
lineage tables, so an opted-in lineage call on a profile service fails closed and
writes nothing until an operator applies a separately reviewed one; setting the
variable is an operator gate.
`/v1/{capability}` is a path parameter, so all of them *route*: dispatch
reaches the handler, which refuses with `unsupported` and the transport maps that
to **`501`**. This section already discloses the source-root gate below in the
same detail; it said nothing about these two, which is the omission being
corrected. `capabilities.get` on such a process reports readiness `degraded` and
`198 of 371 total capabilities are unavailable or unwired.` rather than `ready`.

**It is bound to `127.0.0.1` and there is no option to bind elsewhere.** That is
`D-30` and `AGENTS.md` §5: `P00-OD-010` — which authentication mechanism this
uses — is open and reserved to the operator, so the gateway issues, reads, and
requires no credential, and configures no TLS. The address is a constant in the
source rather than a flag with a safe default.

**No root is configured here, and there is no default one.** The three
source-reading capabilities answer `unavailable` for every source no operator
has registered, and the process says so at startup — unconditionally, because
that sentence is true either way and startup reads no store to decide it.
`apps/cli/sources.py register` is what creates a `knowledge.sources` row, and
`P00-OD-009` is untouched by it: the command requires `--root` by exact path, so
which roots are legitimate stays the operator's decision rather than this
composition's. `capabilities.get`, `sources.status`, `sources.enroll`,
`knowledge.search` and `knowledge.read` reach the database and answer for real.

Read that as: running this gateway today is safe and answers truthfully, and the
corpus it can answer about is exactly the one an operator registered and
enrolled — nothing wider, and nothing this repository chose.

## Configuration

One required variable, and no default (`P00-OD-008`):

```text
MY_PA_DATABASE_URL=postgresql+psycopg://my_pa@localhost:5433/<database>
```

Supply the password out of band with `PGPASSWORD` or `~/.pgpass`. The gateway
adds no configuration of its own; the port is a flag on the invocation, because
it is a property of a particular run.

The limits `capabilities.get` publishes are the configured ones
(`MY_PA_MAX_PAGE_SIZE` and the three beside it), clamped down to the domain's
own ceilings where those are lower. The run below was made with the defaults and
published `max_page_size: 100`, not the configured `200`, because
`domain.search.query.MAX_PAGE_SIZE` is 100 and a published maximum that is not
enforced is not a maximum.

## Running

```bash
# The default port, 8765.
.venv/bin/python apps/gateway.py run

# Somewhere else.
.venv/bin/python apps/gateway.py run --port 9000

# The same capabilities over MCP on stdio; see mcp-and-cli-operations.md.
.venv/bin/python apps/gateway.py mcp
```

Startup prints two lines and nothing more. There is no access log and no
per-request log line: the application emits no log records at all, and a
per-request line is the one place a path, a query, or a principal would reach a
file.

```text
serving     http://127.0.0.1:8765/v1/<capability>
notice      sources.list, sources.metadata and sources.fetch answer 'unavailable' for every source no operator has registered; registration names the source's root by exact path, and this process configures none
```

## Calling it

One route: `POST /v1/<capability>`, `content-type: application/json`, with a
`content-length` — a body with no declared length is refused, because a length
that arrives after the body cannot bound it.

The document carries the common request metadata and the capability's own fields
under `payload`. `principal_id` is correlation input: the acting principal is the
process's own, and a caller naming a different one does not become it.

```bash
curl -sS -X POST http://127.0.0.1:8765/v1/capabilities.get \
  -H 'content-type: application/json' \
  -d '{"request_id":"req-1",
       "purpose":"status_observation",
       "principal_id":"prn_0123456789abcdef",
       "requested_at":"2026-08-02T12:00:00Z",
       "payload":{}}'
```

**Current-state correction (2026-08-28):** the candidate's current capability count,
Alembic revision count and head are generated into [`docs/generated/repository-state.md`](../../docs/generated/repository-state.md); `52a829ef718a` is additive on `6418b57081c3` for communications intelligence WP3a ingestion (twelve Principal-partitioned tables: the consumer-neutral `ingest_*` lifecycle and the `communication_*` evidence, with named-mutable-column, append-only and TRUNCATE-refusal triggers and a generated English search document; no vocabulary, grant or existing-object change); `6418b57081c3` is additive on `4d1069a7d84f` for communications intelligence WP2 Meeting provider bindings (the `meeting_series_provider_bindings` and `meeting_provider_bindings` tables: one provider identity per Meeting keyed by calendar reference, iCalendar UID and original start, with identity-immutability, one-kind-per-UID, append-only and TRUNCATE-refusal triggers, the `meeting_write_requests` capability CHECK widened to admit `meetings.provider.bind` and the internal `system.meeting_provider.sync` namespace, and `capability_is_known` restated to 310 names; no grant); `4d1069a7d84f` is additive on `640aaacc78e8` for ADR-020 Meeting prep briefs (the one `meeting_prep_versions` table: an immutable chain of full-body prep versions with its two indexes and append-only trigger; no vocabulary, grant or existing-object change); `640aaacc78e8` is additive on `b77334135653` for files workspace WP4 (the files plane: four `file_workspace_*` tables for upload and download tickets, preserved preimages, trash items and idempotency receipts, with append-only, guarded-update and TRUNCATE-refusal triggers, and `capability_is_known` and `purpose_is_known` restated to 309 and 70 names; no grant; nothing public until WP5); `b77334135653` is additive on `4c37731671fc` for Schedule Scenarios S6-3 revision B (the plane audit vocabulary: `capability_is_known` and `purpose_is_known` restated to 292 and 68 names; no table, row or grant); `4c37731671fc` is additive on `2a90f91dd786` for Reports Modernization WP01 (the general report plane schema: eight `report_*` tables at WP01, amended in place to eleven by the WP05b hold and retention ledgers and the WP06 transfer chunk ledger, with deferred head and lifecycle-cache references and append-only, guarded and TRUNCATE-refusal triggers; nothing public yet); `2a90f91dd786` is additive on `621ef6786c64` for Schedule Scenarios S6-2 (the scenario and baseline plane schema, revision A: eleven plane tables, the retired publication role and kind, the `record_links` storage-vocabulary widening; nothing public until S6-3); `621ef6786c64` is additive on `6c2306330ceb` for CPM Workbench S5b-2 (the Schedule audit and worker-plane vocabulary, R2 WP-03: the seven Schedule capability names and the `schedule_import`/`schedule_read` purposes admitted to the frozen `audit_events` closed sets and the `schedule` plane to `worker_heartbeats`; no table, no row and no grant); `6c2306330ceb` is additive on `023f8f7eb499` for CPM Workbench S5b-1 (the Schedule foundation, R2 WP-01: the seven `schedule_*` tables with their lifecycle, append-only and TRUNCATE guards, and the two database-only support uniques on `enrollments` and `source_object_versions`; no grant, and no audit or heartbeat vocabulary change); `023f8f7eb499` is additive on `c5260943d933` for record lineage Slice S3.1 (ADR-015 decision 15: the client provenance columns and CHECKs of the four lineage fact tables, the human channel's `confirm` revision and Project-link event, the request-row writer columns, the schema-2 report manifest, and the four S3.1 capability names admitted to the frozen `audit_events` capability set); `c5260943d933` is additive on `6f1476b8da52` for record lineage Slice S4 (ADR-015: the immutable Intelligence report manifest `intelligence_artifact_manifests`, its digest, append-only and TRUNCATE guards and the deferred every-artifact-has-a-manifest trigger); `6f1476b8da52` is additive on `d020b532ad7d` for record lineage Slice S3 (ADR-015: the per-Principal commit-mark knowledge clock, contest and reinstate, handoff corrections and the backfill dry-run ledger, and their database guards); `d020b532ad7d` is additive on `264310e0416a` for record lineage Slice S2 (ADR-015: Issue close and reopen with frozen closure evidence, the responsibility handoff ledger, composite-request links, member native versions and the S2 relation types, and their database guards); `264310e0416a` is additive on `b9025e7fb738` for record lineage Slice S1 (ADR-015: Issue Situations, typed record links with exact evidence anchors, and their database guards); `b9025e7fb738` is additive on `5c1e7a9b3d42` for WP-MCP-PROJ-05 legacy Project-Entity bridge reconciliation; `5c1e7a9b3d42` is additive on `c8f7ae406d47` and replaces `knowledge.commitments.counterparty_person_id` with `counterparty_entity_id` (an `ent_` identifier with a composite foreign key onto `entities (entity_id, principal_id)`), refusing in both directions while any Commitment row exists; `c8f7ae406d47` is additive on `a591b81f10a2` and adds the append-only `observability.mcp_interactions` MCP interaction log; `a591b81f10a2` is additive on `cc373834a485` for the Intelligence report type registry; `cc373834a485` is additive on `93f3aa113f58` and adds sixteen fields to `knowledge.projects` -- `aliases`, `project_number`, `sector`, `type`, `address`, `city`, `county`, `address_state`, `zip`, `value`, and six independent schedule dates -- with `project_number` unique per Principal; `93f3aa113f58` is additive on `6734f039f7a6` for Intelligence focus-area admission; `6734f039f7a6` is additive on `0641c354ca85` for KLP-WP-02 Knowledge Assertion layer; `0641c354ca85` is additive on `c8e4a1b70d35` for CRL-WP-03 Capture lifecycle; `c8e4a1b70d35` is additive on `1d9b248e7f83` for RE-DBH-01 Record Event TRUNCATE refusal; `1d9b248e7f83` is additive on `7d9a450dfd07` for WP-RE-01 Record Events; `7d9a450dfd07` is additive on `6f6ead27d122` for WP-MTG-04 Meeting records; `6f6ead27d122` is additive on `e6a4c2f91b73` for CCA-005 WP-TUX-01 legacy direct-Principal origin reconciliation; `e6a4c2f91b73` is additive on `c4f1a8e52d90` for R01-WP03 integrity; `c4f1a8e52d90` is additive on `b3e9d7a41c25` for WP-MCP-PROJ-03 continuity.projects.update/close and project_history; `b3e9d7a41c25` is additive on `9f2c8a1d4e70` for WP-MCP-PROJ-02 continuity.projects.read and the Project list keyset index; `9f2c8a1d4e70` is additive on `de5ec1c65857` for WP-MCP-PROJ-01 Project.version and the Continuity Project↔Entity bridge; `de5ec1c65857` is additive on `c1a8e4d70b29` for WP-TUX-01 task origin/closure/comments; `c1a8e4d70b29` is additive on `b8e4d6f20a11` for append-only `knowledge.capture_labels`; `b8e4d6f20a11` is additive on `f7a2c9d51e64` for the bounded Constraint synchronization backend; `f7a2c9d51e64` admits the Constraint authoring vocabulary on `4e9a1c7b2d60`; `4e9a1c7b2d60` is additive on `c5b71e0a8d43` and normalizes account identity plus one-time digest-backed auth grants targeting the fixed local operator; `c5b71e0a8d43` is additive on `a1c9e4b72f80` and admits the six Constraint Management read capabilities `constraints.read`, `constraints.list`, `constraints.search`, `constraints.history`, `constraints.overview`, and `constraint_categories.list` together with the single `constraint_read` purpose, and no Constraint authoring or synchronisation vocabulary (PC-CM-IMP-WP04); `a1c9e4b72f80` is additive on `2774329487be` and admits `goodnotes.notebooks.list`, `goodnotes.pages.list`, `goodnotes.runs.list`, `goodnotes.read`, `goodnotes.search`, and `goodnotes.correct` together with `goodnotes_browse`, `goodnotes_read`, and `goodnotes_correction`; `2774329487be` is additive on `e8f2a6c9d104` and adds the fourteen-table Constraint-management plane (PC-CM-IMP-WP02); `e8f2a6c9d104` is additive on `d4e8b1c7a902` and adds immutable GoodNotes client lease policy and client-scoped attempt/completion uniqueness; `d4e8b1c7a902` is additive on `a4d8e31b2c90` and adds the Principal-partitioned canvas workspace overlay; `6a2f9d1c4b80` is additive on `c3f8a1d07e94` and adds five Principal-partitioned, content-free GoodNotes pull and semantic-review ledger tables while admitting `goodnotes.pull`, `goodnotes.complete`, and `goodnotes.status` to the frozen audit vocabulary; `c3f8a1d07e94` admits `entities.graph` on `b8e4d1a6c073`; `b8e4d1a6c073` is additive on `16f05c46b8c3` and backfills one `display`-typed `entity_names` row per active `entities` row -- `display_value` from `entities.display_name`, `normalized_value` from `entities.canonical_name`, never a `legal` name -- writing no `entity_project_participations`, `entity_addresses` or `entity_communication_methods` row and leaving `entity_aliases`, `entity_assignments` and `entity_external_identifiers` untouched (RI-ENT-WP-12; written against `c99cd8ed8d1c` and re-parented onto `16f05c46b8c3` once RI-ENT-WP-10/11 merged so the chain holds one head, RULING-M11; revision figure counted on the merged tree 2026-09-03 rather than derived from either side, eighty-eight having been counted on the merged tree 2026-09-02: UI-IMP-WP02 corrected eighty-six at `c99cd8ed8d1c` to eighty-seven at `2c00c9ac64bc` on 2026-09-01, RI-ENT-WP-10/11 corrected the same eighty-six to its own eighty-seven at `16f05c46b8c3` on 2026-09-02, and neither figure is true of a tree carrying both revisions); `16f05c46b8c3` is additive on `2c00c9ac64bc` -- onto which it was re-parented at the base merge, both revisions having been written against `c99cd8ed8d1c` -- and widens three closed CHECK sets -- `audit_events.capability_is_known` from 115 to 135 values, `entity_mutation_events.a_mutated_record_family_is_known` from six to eleven, and `entity_proposals.an_accepted_proposal_record_family_is_known` from six to eleven for metadata parity with the shared `_one_of(..., MutationRecordFamily, ...)` declaration -- so the capability names RI-ENT-WP-10 and RI-ENT-WP-11 published, twenty in all, and their five new record families can be recorded at all; `purpose_is_known` is deliberately not widened, because neither work package adds a `Purpose`; `2c00c9ac64bc` is additive on `c99cd8ed8d1c` and adds WebAuthn credential, challenge, recovery-code, and opaque session tables (UI-IMP-WP02); `c99cd8ed8d1c` is additive on `1cda4d536268` and renames the seeded `entity_relationship_types` row `design_coordinates_with` to `design_coordination_with` (every other column unchanged), closing `EntityRelationshipType` to 35-of-35 parity with the taxonomy table (the WP-08 blocker-clearing rename); `1cda4d536268` is additive on `9a3f6c1e8d24` and adds the `entity_assertions`/`entity_assertion_evidence` tables, binding fact-level `assertion_status` and evidence to six Entity-bound record families (RI-ENT-WP-07, closes `ENTITY-PROVENANCE-001`); `9a3f6c1e8d24` is additive on `8dc3619891bb` and widens the `entity_identity_effects`/`entity_identity_preview_ambiguities`/`entity_identity_ambiguity_settlements` `record_family` CHECKs to admit six new Entity-bound families (RI-ENT-WP-06b); `8dc3619891bb` additive on `17149a48fa30` and adding the `entity_relationship_types` table, re-pointing `entity_relationships.relationship_type` at it by foreign key (RI-ENT-WP-06a); the merged chain admits GSQS at `c4b0a1d9e827` before continuing Phase B at `c7a1f04b9e63`, and the corrective `b727e870d45e` is additive on `8e1c4a7b2d90`, with `7e114f822af2` additive on `b727e870d45e` and adding the `entity_names`/`entity_organization_profiles` tables (RI-ENT-WP-02), `441b071bf37b` additive on `7e114f822af2` and adding the `entity_addresses`/`entity_communication_methods` tables (RI-ENT-WP-03), `f5b06925857e` additive on `441b071bf37b` and adding the `entity_project_participations`/`entity_role_types`/`entity_discipline_types` tables (RI-ENT-WP-04), and `17149a48fa30` additive on `f5b06925857e` and adding the `entity_person_organization_affiliations` table (RI-ENT-WP-05). Revision figure corrected 2026-08-31.
`capabilities.get` now also returns `worker_planes`; backlog without a live
heartbeat is `worker_absent`/`worker_stale`, never silently healthy. The dated
transcript below remains historical evidence for its stated head.

The Task/Commitment plane comprises the fourteen previously admitted names plus
`commitments.search`, `commitments.history`, and `commitments.update`. Its full
HTTP vocabulary is `tasks.read`, `tasks.list`, `tasks.search`, `tasks.history`,
`tasks.create`, `tasks.update`, `tasks.transition`, `tasks.bulk_preview`,
`tasks.bulk_confirm`, `commitments.read`, `commitments.list`,
`commitments.search`, `commitments.history`, `commitments.waiting_on`,
`commitments.create`, `commitments.update`, and `commitments.close`.

**Re-executed 2026-08-03**, against a disposable database at head
`1a4c9e77b2d5`, because WP-6 changed what this answers. Observed: `200`,
`content-type: application/json`, and an envelope whose `result.manifest` lists
**twelve** capabilities `available`, `application/pdf` `decision_gated`, and
`readiness.state: ready`. No `server` header.

```text
HTTP/1.1 200 OK
content-length: 2509
content-type: application/json
```

```text
result.manifest.capabilities        12, every one `available`
result.manifest.content_types       text/markdown available, text/plain available,
                                    application/pdf decision_gated
result.readiness.state              ready
result.readiness.implemented        12 of 12
```

It read "eight capabilities" until this run. The count came from the four
`capture.*` capabilities WP-6 wired; nothing about the shape of the answer
changed.

**What `readiness.state` measures, since an operator will read it as a probe.**
It counts wired handlers in the manifest, so its *derivation* is build-time. Its
*observation* is not: `ApplicationService._run` opens the unit of work before it
dispatches, so a caller sees this value only from a database that was reachable
and writable and could record the request's audit row. Measured (`D-61`):
unreachable answers `unavailable`; a database before `9c6b4a18ed72`, which
creates `knowledge.audit_events`, answers `internal_error`; and `9c6b4a18ed72`
itself — one revision behind head when that was measured, two behind
`1a4c9e77b2d5` now — answers `ready`, the same as head, while
`sources.enroll` on that same database answers `internal_error`. So this
transcript is accurate and this envelope is a liveness signal, but it diagnoses
nothing and it is **not** a head check: a `ready` here does not mean every
capability will serve. `apps/cli/health.py` is what reports revision against
head, and it is stricter than this envelope on purpose.

A request for a scope the principal does not hold:

```bash
curl -sS -X POST http://127.0.0.1:8765/v1/sources.list \
  -H 'content-type: application/json' \
  -d '{"request_id":"req-2","purpose":"source_inspection",
       "principal_id":"prn_0123456789abcdef",
       "requested_at":"2026-08-02T12:00:00Z",
       "payload":{"source_id":"src_0123456789abcdef"}}'
```

Observed: `403`, `error.code: denied`, and no denial reason in the body — the
reason is in the audit trail, where an operator can read it and a caller cannot.

A body that is not JSON:

```text
400 {"code":"invalid_request","correlation_id":"corr_…","message":"the request is
     malformed, incomplete, or contradictory","retry":"after_correction",
     "safe_details":[]}
```

That shape — a problem without an envelope — is what a request the application
never saw answers with. An envelope requires the caller's `request_id`, and a
request that could not be read has none to carry.

A capability that does not exist (`POST /v1/sources.destroy`) is the same `400`.
An unknown *path* is `404` and a non-`POST` method is `405`, both with the same
body shape.

A client that announces a `content-length` and then sends nothing is refused
`400 invalid_request` after five seconds. Observed: the refusal arrived at 5.0s;
the connection itself closed five seconds later, which is uvicorn's keep-alive
idle rather than the gateway still working. The bound exists because the
endpoint reads the body on a worker thread, so an unbounded wait is a thread
held for as long as a client cares to hold it — forty-five such clients stopped
the gateway answering entirely before this bound was added. It is bounded, not
free: while stalled clients hold workers, a real request waits for them to time
out.

## Statuses

The status of an answer the application produced is a function of its error
code, and of nothing else: `200`, then `400` for `invalid_request` and
`ambiguous_request`, `403` for `denied` and `quarantined`, `404` for
`not_found`, `409` for `conflict` and `cancelled`, `429` for `rate_limited`,
`500` for `internal_error`, `501` for `unsupported`, `503` for `unavailable`.

A database that is unreachable answers **`503 unavailable`**, with retry
guidance `conditional` — the store is down, not the gateway. Start PostgreSQL
and retry; nothing needs restarting here. `500 internal_error` means something
this build did not classify, and is a defect to report rather than a condition
to wait out.

## Stopping

Send `SIGINT` (Ctrl-C) or `SIGTERM`. Uvicorn stops accepting, waits for the
requests already in flight, closes the loop, and then re-raises the signal it
captured — so the process exits **by** the signal, status 143 for `SIGTERM`,
rather than returning zero. That is correct: a process stopped by a signal
should report that it was.

**The wait is bounded at thirty seconds** (`timeout_graceful_shutdown`, equal to
the connection pool's own checkout timeout). Without that bound a single request
that never finished was a process that never stopped, which is what stalled
clients produced before the body bound above existed. Two mechanisms now make
the promise keepable, and the runbook is only worth as much as the second one.

Observed: `kill -TERM` against an idle gateway exited within a second with no
further output. The in-flight guarantee is asserted rather than eyeballed —
`tests/contract/test_http_gateway_process.py` holds a request inside `invoke`,
asks for shutdown, releases it, and requires a complete envelope back.

## Connections

The gateway holds **two** pools against one database, five connections each, ten
in total. That is not symmetry: the audit sink writes on its own connection so
that the record of an authorization survives the rollback of the work it
describes, and with one shared pool five concurrent requests would each hold a
work connection while waiting for an audit connection that only another waiting
request could release. `src/my_pa/bootstrap/gateway.py` derives the sizes and
`tests/concurrency/test_gateway_connection_pool.py` measures both compositions.

To see what the gateway is using:

```bash
psql "$MY_PA_DATABASE_URL" -c \
  "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
```

Ten is the ceiling, not the resting state: both pools open connections lazily.
Observed after the requests above, and after this query opened one of its own,
was **3**. Not run as written; the count was taken through SQLAlchemy, and the
client form is given because it is what an operator has to hand.

## Checking the audit trail

Every request leaves one row, whether it was allowed, denied, or refused for a
capability mismatch.

```bash
psql "$MY_PA_DATABASE_URL" -c \
  "SELECT outcome, capability, purpose, denial_reason, scope_source_id_count \
   FROM knowledge.audit_events ORDER BY recorded_at"
```

Observed after the two requests above:

```text
allowed | capabilities.get | status_observation | (null)               | 0
denied  | sources.list     | source_inspection  | scope_not_authorized | 1
```

No path, no host, no query text, no content — the table has no column for any of
them.

## What this runbook does not cover

Authentication, TLS, ingress, reverse proxies, service supervision, deployment,
and production activation. All operator-gated (`AGENTS.md` §5), and the first
three are `P00-OD-010`, which is open. Audit retention is `P00-OD-013` and is
also open: `knowledge.audit_events` is append-only and there is deliberately no
procedure here for trimming it.
