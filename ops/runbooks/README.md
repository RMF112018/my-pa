# Runbooks

Operational procedures for running `my-pa` locally.

| Runbook | Covers |
| --- | --- |
| [`end-to-end-operations.md`](end-to-end-operations.md) | **Start here.** The ordered sequence: probe the database, migrate, register, enroll, run the worker, search and read, and stop both processes — and the limitation that sequence walked into. |
| [`postgres-operations.md`](postgres-operations.md) | The canonical `my_pa` PostgreSQL database: start, stop, health check, connect, back up, restore. |
| [`worker-operations.md`](worker-operations.md) | The worker process: running it bounded or until signalled, stopping it cleanly, and how a crashed worker's job is recovered. |
| [`gateway-operations.md`](gateway-operations.md) | The HTTP gateway process: running it on loopback, calling the capabilities a composed build serves, the status each error code takes, its two connection pools, and stopping it. |
| [`managed-document-operations.md`](managed-document-operations.md) | The managed-document write plane: configuring its root, checking that its rows and its bytes agree, the metadata/bytes failure window and what it can leave behind, and backing the plane up and restoring it. |
| [`mcp-and-cli-operations.md`](mcp-and-cli-operations.md) | The other two transports: the MCP server on stdio and the operator CLI. What is identical to HTTP and why, the handshake and derived tool list, the CLI's options and exit status, and what a bad command line does. |
| [`mcp-project-management.md`](mcp-project-management.md) | Continuity Project MCP client contract: nested payload, `expected_version`, lifecycle, replay, participation via `project_id`, Task association. **UNEXECUTED** contract text. |
| [`project-entity-bridge-and-backfill.md`](project-entity-bridge-and-backfill.md) | Project↔Entity bridge, no name matching, unresolved_missing/ambiguous, forward mint on create. Production apply is operator-only and not authorized by this campaign. |
| [`mcp-project-runtime-validation.md`](mcp-project-runtime-validation.md) | Post-deploy read-only catalog/describe checklist for Project MCP. **UNEXECUTED / OPERATOR-GATED**. Does not authorize deploy. |
| [`remote-mcp-cloudflare.md`](remote-mcp-cloudflare.md) | Separately enabled remote MCP on the NAS: private-origin Compose, outbound-only Cloudflare Tunnel, client checks, rollback, and loopback fallback. |
| [`cycle-scheduler.md`](cycle-scheduler.md) | The daily Morning Intelligence cycle scheduler (ADR-010 amendment of 2026-11-20): what the `cycles` worker plane closes and begins at 00:00 New York time, its two settings, the remote overlay, read-only verification, rollback and residuals. **UNEXECUTED / OPERATOR-GATED**. |
| [`communications-ingestion.md`](communications-ingestion.md) | Communications ingestion (communications contract sections 10, 11, 19): prerequisites (migration `52a829ef718a`, the read-only overlay, the `ST_RDONLY` and hard-link refusals), admitting the canonical folder and the two rich publications with `apps/cli/communications_ingest.py`, dry run then backfill, monitoring (coverage, rolling 30 days, aggregate, `ingest_runs`), failure recovery, enabling and disabling the cycles-plane poll; and meeting sync (section 11: admitting `My PA/Daily Intelligence/meetings/` as a `meeting_sync_v1` source, the collector 1.1.0 `coverage` checklist, the reconciliation pass and its one-way latch, the post-latch duplicate risk, tombstones and `not_seen`, the apply counts, `publications_failed`, disabling, the `chatllm-data-v16` grants); WP4 section 12: `rederive` to the v2 search text and identifiers, `source_unavailable`, prune deferred, and the `measure-fts` english-against-simple counts; the read switch `MY_PA_COMMUNICATIONS_ENABLED`, the identifier read version, the activation order and the `chatllm-data-v17` `communications.*` grants). **UNEXECUTED / OPERATOR-GATED** (bundled into the R-OP-7 consolidated activation). |
| [`communications-wp5-deployment.md`](communications-wp5-deployment.md) | WP5 meeting-context release within the consolidated communications activation, including approval, read switches, grants, counts-only measurement and recovery. **UNEXECUTED / OPERATOR-GATED**. |
| [`meeting-record.md`](meeting-record.md) | The Meeting record (PREPLOOP WP1): migration `7e4b1c9d2a60`, `meetings.transcript.attach` (arguments, result and refusal codes, caps) and `meetings.record.read` (at most 10 Meetings, transcript paging, `record_state`; `meetings.context.read` unchanged under D2, ruling Q-1), the two `MY_PA_MEETING_TRANSCRIPTS_` settings, the `meeting_record` record-ready event, `chatllm-data-v25`, and the one-time transcript backfill (dry run, review the report, then `--apply`). **UNEXECUTED / OPERATOR-GATED**. |
| [`smoke-fixture-retirement.md`](smoke-fixture-retirement.md) | Preview and apply operator-only retirement of dedicated WP5 and P6 smoke fixtures. |
| [`project-reports-ingestion.md`](project-reports-ingestion.md) | Project reports ingestion (Procore PULSE exports; ADR-024): migration `0d4e247d03cb` applied with the cycles worker stopped, the operator-held bindings file (`0600`, outside the repository and image, never logged or printed), `bindings check` and `apply`, dry run then backfill, the up-front `source_unbound` refusal, the stored `aggregate --expect` check, monitoring (the two log lines, coverage, quarantine reasons with the operator action for each), enabling the third cycles-plane switch, day-2 operations, recovery and the R-OP-7 consolidated-activation entry, and the five `project_reports.*` reads (WP4P: migration `3b3373d8268e`, `MY_PA_PROJECT_REPORTS_ENABLED` default off, purpose `project_reports_read`, `chatllm-data-v20`, the R-OP-2 operator-profile grants documented and not issued, the activation checklist). **UNEXECUTED / OPERATOR-GATED**. |
| [`files-workspace.md`](files-workspace.md) | Files workspace plane (ADR-019): prerequisites (image, migration `640aaacc78e8`, `pg_dump`), NAS ACL for both service uids, the gateway/remote overlays, the two cloudflared byte-route rules, `files.*` grants, verification with `scripts/my_pa_files.py`, rollback (downgrade refuses once rows exist) and residuals. **UNEXECUTED / OPERATOR-GATED**. |
| [`mcp-interaction-log.md`](mcp-interaction-log.md) | The default-off remote `/mcp` interaction log: the operator's 2026-10-11 body-storage risk acceptance, what a row holds and how it is redacted, enabling it, reading it with `apps/cli/mcp_interactions.py`, and the 14-day purge an operator schedules. Production steps are **UNEXECUTED**. |
| [`production-frontend-deployment.md`](production-frontend-deployment.md) | Public browser origin `pa.bobby-fetting.me`: gated smoke-upgrade checklist, the 2026-09-26 serving observation, and the 2026-09-24 deviations. Private or public `/api/health` does not prove the gateway migration probe or WebAuthn sign-in. |
| [`auth-runtime-validation.md`](auth-runtime-validation.md) | Operator-gated physical/runtime WebAuthn commissioning at `https://pa.bobby-fetting.me`. **UNEXECUTED / OPERATOR-GATED** (`NOT_PERFORMED_OPERATOR_GATED`). |
| [`nas-lifecycle.md`](nas-lifecycle.md) | Fail-closed NAS lifecycle commands, smoke restart policy, and the exact NAS-10 plus operator gates for the restart-only pilot overlay. |
| [`nas-acceptance.md`](nas-acceptance.md) | Inert NAS-10 synthetic matrix, independently signed exact-head review, and unsigned PASS-candidate gate. |
| [`context-semantic-retrieval.md`](context-semantic-retrieval.md) | Semantic retrieval gate: currently `SEMANTIC_GATE_FAIL`, lexical `context.prepare` is the active path, and how to re-run the SPECIALIZED evaluation. |
| [`local-model-index.md`](local-model-index.md) | WP-LMR-1: the local model runtime port and Ollama adapter, the shared vector index (`knowledge.embedding_chunks`) and its `vector_index` sweep on the `cycles` plane. Covers settings, Tailscale reachability, the sleeping-Mac skip, enable, rollback and the `nearest()` latency residual. **UNEXECUTED / OPERATOR-GATED**. |
| [`managed-knowledge-context.md`](managed-knowledge-context.md) | ChatLLM operating contract, recommended grants, activation sequence, and rollback for `context.prepare`. Production is not activated. |
| [`goodnotes-durable-note-intelligence.md`](goodnotes-durable-note-intelligence.md) | Dormant Abacus Task contract for GoodNotes Durable Note Intelligence. Synthetic canary only; live Task create/edit/enable remains unauthorized. |
| [`goodnotes-durable-note-rollout.md`](goodnotes-durable-note-rollout.md) | WP-15 dormant rollout gates and operator-gated activation sequence. Production and pilot remain off; dry-run helper does not ingest, write, deliver, or call Abacus. |
| [`goodnotes-tbr-preservation.md`](goodnotes-tbr-preservation.md) | GN-09 TBR Staff Meeting regression freeze and dormant optional-bridge design. Existing TBR Task must not change; live bridge remains unauthorized. |
| [`cpm-workbench.md`](cpm-workbench.md) | CPM Workbench schedule-evidence plane: deploy order (migration `621ef6786c64` before code serves; an audited probe makes its downgrade refusal permanent), the read-only pre-deploy checks P0–P8, operator gates (default-off switch, attested-local import and OD-06, contained-runtime mitigations, the pre-merge Linux CI gate), residuals; Schedule Scenarios revision A (section 8) and S6-3 (section 9: revision B, the switch order, `chatllm-data-v13` grant and profile commissioning with the set-rule go/no-go, read-only checks Q0–Q11, rollback). **UNEXECUTED / OPERATOR-GATED**. |
| [`relationship-intelligence.md`](relationship-intelligence.md) | The entity plane: what its fifty-five `entities.` names answer, including Principal-scoped identity history and governed merge/split preview/apply; how the plane, write, identity-correction, remote-write, exact `remote.operator`, durable capability/purpose, and policy gates compose around its seventeen reads and thirty-eight writes; and the unexecuted, operator-gated WP-08 commissioning and WP-09 canary procedures. Live activation remains deferred. |
| [`goodnotes-and-model-operations.md`](goodnotes-and-model-operations.md) | GoodNotes ingestion and model-route operations. |
| [`../goodnotes/gsqs/README.md`](../goodnotes/gsqs/README.md) | Gate B GSQS labeled corpus, independent evaluator, and governed live-B0 runner. Preflight is non-disclosing; `MEASURED_B0` is not established. |
| [`context-personal-knowledge-pilot.md`](context-personal-knowledge-pilot.md) | Operator-authorized personal-knowledge pilot checklist. Does not access live personal data; queries and evidence must not be committed. |

Related, outside this directory:

- [`/docs/operations/mcv-limitations.md`](/docs/operations/mcv-limitations.md) —
  what the read-only slice does **not** do, each limitation citing the test or
  measurement that bounds it. A runbook says how to run the thing; that document
  says what running it does not establish.
- [`../postgres/README.md`](../postgres/README.md) — the PostgreSQL instance
  itself: image, tuning, locale, collation contract, cluster-creation settings,
  reset procedure.
- [`../compose/postgres.yml`](../compose/postgres.yml) — the container
  definition.
- [`/docs/migration/PHASE-11-CUTOVER.md`](/docs/migration/PHASE-11-CUTOVER.md) —
  target-side rollback procedures.

A procedure here is written only after it has been executed, and each one states
which of its commands were not run and why. Destructive data operations,
deployment, and production activation remain operator-gated (`AGENTS.md` §5).

New implementation must use the neutral `my_pa` / `MY_PA_` namespace. Legacy
identities may appear only in explicit compatibility or evidence records.
