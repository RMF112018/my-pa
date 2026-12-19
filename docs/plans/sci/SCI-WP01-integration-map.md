# SCI-WP01 integration and ownership map

- **Work package:** SCI-WP01 (authority, native fit and integration foundation; SCI-R001 to R004 and R023; tests SCI-T001 to T004 and T023, plus the shared T063 and T064).
- **Written:** 2026-12-12, on branch `feat/sci-wp01-native-fit` from `origin/main` `224921489`. Documents only.
- **Companions:** [ADR-025](../../decisions/ADR-025-sci-native-fit.md) (native-fit decisions) and [the traceability stub](SCI-requirements-traceability-stub.md).
- **Sources used:**
  - the repository at that commit;
  - `gh pr view 457`, 2026-12-12 around 16:50Z;
  - the shared coordination board and the goal register in the agents' worktree root (`~/my-pa-wt`, outside this repository), read but not edited;
  - the SCI feature folder in the `mcp` files workspace (v1.0.0 core spec, work-package register, v1.0.1 amendment, v1.0.1 crosswalk, S03 prompt).
- **Not used:** no production system, database, NAS host or model was contacted. Every production statement below is labelled with where it came from. Anything WP01 could not observe is marked **not verified**.

## (a) Dependency status

Columns follow SCI-R002, which keeps these states distinct. Values:

- `yes`: observed in the repository or git history.
- `reported (board)`: a DONE entry on the coordination board.
- `reported (register)`: the goal register.
- `not verified`: no first-hand or recorded evidence was available to WP01.
- `n/a`: the state does not apply.

**Production at last report** (board, claude-3f DONE, 2026-12-12T13:41Z): main `22492148`, DB head `6a1d0c3e9b47`, release `release-22492148`, profile `chatllm-data-v36` unchanged. WP01 did not re-check this.

| Dependency (native owner) | Code on main | Merged | Deployed | Enabled (switch) | Granted (clients) | Admitted (source) | Qualified (task/model) | Accepted (owner/ADR) |
|---|---|---|---|---|---|---|---|---|
| ADR-007 continuity: `situations`, `frames`, `traces`, `projects`, `project_situations`, `pulse_items` | yes | yes | not verified | n/a | not verified | n/a | n/a | ADR-007 Accepted |
| ADR-015 lineage: Issues, `record_links`, `records.associations.*`, `records.lineage` (S1 to S4, S3.1, P1, S6) | yes | yes (#336 to #342, #354) | not verified | not verified | not verified | n/a | n/a | ADR-015 Proposed (directive defaults; production use not ratified) |
| WP-CITE: `records.cite`, citation rule | yes (`src/my_pa/application/citations.py`) | yes (#453) | reported (register): DB head `2f7152aa90da` era; not verified | not verified (`MY_PA_CITATION_ENFORCEMENT` default warn per register) | not verified | n/a | n/a | operator directive 2026-12-11 (register) |
| Canonical Review: `review.list`, `review.decide`, entity proposals (ELR-3a/b/c) | yes | yes (#446, #449, #452) | not verified | not verified | not verified | n/a | n/a | not verified |
| ADR-010 report plane: `reports.*`, morning cycle scheduler | yes | yes | not verified | not verified | not verified | n/a | n/a | ADR-010 Accepted |
| ADR-024 project reports: `project_reports.query`, `.compare`, `.record_history`, `.coverage`, `.catalog` | yes | yes | not verified | not verified | not verified | not verified (bindings file is operator-held) | n/a | ADR-024 Accepted |
| ADR-022 communications: `communications.*` | yes | yes | not verified | not verified | not verified | not verified | n/a | ADR-022 Accepted |
| Schedule: ADR-016, ADR-017 and ADR-023, `run_cpm`, compiled calendar, `schedule_p6_*`, scenarios | yes (`src/my_pa/domain/schedule/scenario/cpm.py`, `src/my_pa/domain/schedule/scenario/calendar.py`) | yes | not verified | not verified | not verified | not verified (OD-06 source designation open) | n/a | ADR-016, ADR-017 and ADR-023 Proposed, not ratified |
| Project controls `business_time` (legacy forward helper) | yes (`src/my_pa/domain/project_controls/business_time.py`) | yes | not verified | n/a | n/a | n/a | n/a | n/a |
| Constraints and signals: `constraints.*`, `constraint_signals.*` | yes | yes | not verified | not verified | not verified | n/a | not verified | not verified |
| Standup: `standup_signals.*` (WP-SUS) | yes (`src/my_pa/application/standup_signals.py`) | yes | not verified | not verified | not verified | n/a | not verified | not verified |
| Meeting prep and context: `prep.*`, `meetings.context.read`, `context.prepare` | yes | yes | not verified | not verified | not verified | n/a | not verified | ADR-020 Accepted (prep briefs) |
| Retrieval: `knowledge.semantic_search`, `embedding_chunks`, vector index step | yes | yes | not verified | not verified (`MY_PA_LOCAL_MODEL_ENABLED`) | not verified | n/a | not verified | n/a |
| Record Event feed: `record_events.list` | yes (`src/my_pa/domain/record_events.py`) | yes | not verified | not verified | not verified | n/a | n/a | not verified |
| PDI-1 to PDI-3, PDI-9, PDI-10 (`project_documents.*`, extraction staging) | yes | yes (#444, #448, #451, #454, #456) | reported (board): PDI-10 live in `release-22492148` | reported (board): `MY_PA_PDI_EXTRACTION_ENABLED` off; admission not verified | reported (register): v35 profile for PDI-3; live grants not verified | reported (register): real INDEX/ENRICHMENT admission pending WP-PDI-8 | n/a | PDI-PLAT v1.1.0 (owner) |
| PDI-11 native classification | in PR #457 only | no | no | n/a (default off) | no | no | not verified | not verified |
| PDI-12 native CONTENT writer | branch only (board 16:08Z) | no | no | no | no | no | n/a | not verified |
| LMO (local-model stock admission `bc08c11179a0`; R10 owner store `2b90b55ba8a4`) | `bc08c11179a0` in PR #457; `2b90b55ba8a4` in an overlay only | no | no | no | no | n/a | **no SCI role qualified** (amendment F007; CP021 R10 benchmarking under LMO's own authority) | owner review PASS by claude-3f for `2b90b55ba8a4` (board 16:28Z), not merged |
| WP-MPL `communication_project_links` (`5d3a9c7e1b42`) | in PR #457 only | no | no | n/a | no capability added | n/a | n/a | not verified |
| MPI (meeting prep intelligence v1.1) | no (spec only per S03 prompt, CP004) | no | no | no | no | n/a | n/a | implementation not authorized by MPI CP004 |
| SCI itself | no | no | no | no | no | no | no | not accepted; this ADR is Proposed |

## (b) Native delivery seam per existing surface

**Rule for every row** (ADR-025 decisions 9 and 10):

- SCI exposes one shared typed read (logical names `sci.situations.list` and `sci.situations.read`; capability names are allocated later through the vocabulary and `tests/pins.json`) that returns situation revisions after the serve-time fence (ADR-025 decision 6). Candidate vs accepted state is explicit on every item.
- No surface writes `pulse_items`. No SCI output is a client report kind.
- The SCI computation runs on the cycles worker plane as one default-off interval step. No surface triggers computation from an interactive chat.

| Surface | Native component today | Role | Owner (source) | Cycle or worker boundary | Where SCI plugs in | Must not |
|---|---|---|---|---|---|---|
| Daily brief (Morning Intelligence) | ADR-010 cycle `morning_intelligence`; five built-in stages; `reports.begin_cycle`, `reports.resolve_set`, `reports.commit`; backend opens and closes cycles (`src/my_pa/application/daily_cycle.py`); producers are external ChatLLM tasks (`automation_platform`) | Pull inputs per focus area (for example `risk_deadline_exception`, `decision_approval`, `watchlist_dependency`), commit built-in artifacts, brief never blocked, partial stays partial | Backend `reports.*`: not on the board owner table (**not verified**). Producer tasks: operator side, "untouched" per the goal register. | Daily step at local midnight (`DailyStep`); producers run outside the repository | **Option A (default):** producers call the SCI read when building `collector_candidates` on the `my_pa` source lane, so no new schedule is needed. **Option B (owner decision):** a default-off backend SCI step commits a built-in `collector_candidates` artifact for the `my_pa` lane, which is a new scheduled behavior. | Register a client kind for SCI (consumers ignore client kinds by rule); claim `final` with a missing lane |
| Lookahead and portfolio | No native "lookahead" surface found (`grep -ri lookahead` finds none in `src/` or `web/src/`). Portfolio: `constraints.portfolio_overview`, `.portfolio_list`, `.portfolio_search`, `programs.overview`, `schedule_series.current` | Cross-project exposure and window ranking | Constraints and programs: **not verified** (not on the board) | Synchronous reads | SCI read with a `horizon` and `scope` filter. WP11 decides whether lookahead is a view over the SCI read in the existing web routes `today` and `intelligence`, or in the brief. No new report plane. | Invent a lookahead plane; rank on unreviewed links as qualified |
| Standup | `standup_signals.pack`, `.list`, `.review`; `StandupSignalPass` on the cycles plane after the vector index step (`src/my_pa/application/standup_signals.py`) | Per-standup update pack and review | claude-5b (inferred from the goal register SCI section, "ELR/standup"); **not verified** on the board owner table | Cycles plane, `vector_index` step tail, local model | The pack includes a read-only "SCI situations for this project" section from the SCI read: candidate labelled, deterministic join by project or meeting scope. No change to signal review semantics. | Turn an SCI candidate into a standup signal or a task |
| Meeting prep | `prep.plan.read`, `prep.run.read`, `prep.run.submit`, `meetings.context.read`, `context.prepare` planes (`src/my_pa/application/context/providers.py`); ADR-020 prep briefs; MPI v1.1 not authorized | Pre-meeting evidence and open questions | Prep loop: Manager register (PREPLOOP rows); claude-3f per board for PDI. Prep owner **not verified** on the board. | Interactive plus cycles plane prep steps | A new `ContextPlane` for SCI situations in `context.prepare`, scoped to the meeting's project or participants. MPI integration waits on MPI authorization. | Implement MPI prep; disclose denied situations through counts |
| Interactive (MCP and web/BFF) | `ApplicationService.invoke`; MCP adapters; web routes `today`, `intelligence`, `situations`, `review`; BFF `web/src/app/api/*` | On-demand dossier and review | MCP and policy: **not verified**. Web: AGENTS.md section 3 admits only WP-FE-03 bounded frontend, so SCI UI needs explicit MCV frontend scope (F011). | Synchronous | SCI reads through the normal grant and purpose path; review through `review.list` and `review.decide` subject kind `sci_situation_revision`; web consumes the same read when its scope is admitted | Add a generic write, direct SQL, or a review that writes native records |
| Pulse (`continuity.pulse`) | `pulse_items` accepted-only (ADR-007) | Accepted items only | ADR-007 owner (not verified) | n/a | **Not a delivery seam.** An accepted canonical record that a person creates after an SCI review may reach Pulse through its own native path. | Insert or widen `pulse_items` |

## (c) Migration heads and SCI ordering

| Where | Head chain (oldest to newest) | Source |
|---|---|---|
| `origin/main` `224921489` | ... → `2f7152aa90da` → `6a1d0c3e9b47` (one head; 167 revisions) | `tests/pins.json` |
| Production DB | `6a1d0c3e9b47` | board, claude-3f DONE 13:41Z (not verified by WP01) |
| PR #457 `integ/20261212-4` head `45eb90a6b` (OPEN, MERGEABLE; `database-current-head` in progress, `validate-fast-xdist` and `frontend / visual` failing as of reading, both non-blocking per the CI gate topology) | `6a1d0c3e9b47` → `bc08c11179a0` (LMO stock admission) → `5d3a9c7e1b42` (WP-MPL `communication_project_links`) → `8e4b2d7c1f35` (PDI-11 classification); its pins say 170 revisions, one head `8e4b2d7c1f35`, profile v36 | `gh pr view 457`, PR branch |
| Codex-LMO R10 overlay | `8e4b2d7c1f35` → `2b90b55ba8a4` (dormant owner store, two tables); owner review PASS; to be batched by claude-3f after #457 merges | board 16:11Z, 16:17Z, 16:28Z |
| Possible: WP-PDI-12 | may add a migration on `8e4b2d7c1f35`; whichever is ready second re-parents | board 16:08Z |
| **SCI** | **No migration in WP01.** The first SCI migration (WP03 ledger, ADR-025 decision 4) is authored on the actual main head *at its own PR time*. That is after `8e4b2d7c1f35` and `2b90b55ba8a4`, and after PDI-12 if PDI-12 lands first. It has no provisional revision ID, and it re-parents if anything else lands first. | board rule "author new migrations on the current main head" |

## (d) Shared contended files and owners

| File or area | Why SCI will touch it | Owner or rule (board) |
|---|---|---|
| `tests/pins.json`, `tests/contract/v1_payload_digests.json`, `docs/generated/repository-state.md` | new capability, purpose and IdKind names; Alembic count | contended: take main's side, then `PYTHONPATH=src python -m tests.pins regen` (the census is a floor: `--measure` only to lower one on purpose) |
| the six `tests/schema` vocabulary lists and the `tests/policy` authorization lists | SCI capabilities, purposes, IdKinds | contended (board) |
| docs/plans count lines (`docs/plans/mcv-completion-plan.md` and the Relationship Intelligence plan) | only if SCI changes a counted set | contended; Manager standing authority for count lines |
| `src/my_pa/infrastructure/persistence/tables.py`, `migrations/versions/` | WP03 ledger | single DAG; parent claimed on the board; claude-3f integrates |
| `src/my_pa/application/service.py` (`_review_list` composition, handlers) | review subject kind; SCI reads | shared by every plane; coordinate with claude-3f |
| `apps/worker.py` (cycles plane step list and refusal list) | SCI interval step | shared; PDI steps (claude-3f), ELR steps (claude-5b), LMO (Codex-LMO) |
| `src/my_pa/application/context/providers.py` | SCI context plane | prep and context owner (**not verified**) |
| `src/my_pa/application/standup_signals.py` | pack section | claude-5b (inferred) |
| `src/my_pa/domain/schedule/**` | WP04 consumes `run_cpm` and the compiled calendar read-only | schedule owner **not verified**; SCI adds wrappers in its own module and does not edit the engine |
| `src/my_pa/application/project_reports_reads.py` and `tests/architecture/test_project_report_reads_use_current_derivations.py` | the WP02 historical adapter must live in its own module plus a guard entry | report owner **not verified** |
| `src/my_pa/application/chatllm_data_profile.py` and the profile version | any SCI client exposure | next free profile after v36; agree with claude-5b and claude-3f first |
| `docs/decisions/00_ADR_INDEX.md` | ADR-025 row | ADR numbers by hand; the guard catches collisions |
| `src/my_pa/bootstrap/settings.py` | `MY_PA_SCI_*` switches | shared; also changed in #457 |

## (e) SCI work packages vs existing tracker IDs

Verbs: **reuse** (use as is), **consume** (read another owner's contract or output, never edit it), **new** (SCI-owned code).

| SCI WP | Existing tracker IDs it touches | Reuse / consume / new |
|---|---|---|
| SCI-WP01 | ADR-007, ADR-010, ADR-015, ADR-024, WP-CITE, review plane | reuse (documents only) |
| SCI-WP02 | WP-PDI-1/2/3/9/10 (PDI current, staged ≠ current), ADR-024 Pulse reports, ADR-022 communications, WP-MPL (#457), ELR-1/2/3 entity links, WP-SUS snapshots, schedule import | consume all; **new**: typed per-family adapters, as-known-at adapter for project reports, coverage projection |
| SCI-WP03 | ADR-015 Issues and lineage, ADR-006 review, ELR-3 proposal pattern, WP-CITE | reuse Issue, Review and lineage; **new**: derived ledger (ADR-025 decision 4), identity digest, fence |
| SCI-WP04 | ADR-016/017/023 schedule (`run_cpm`, `CompiledCalendar`, P6 reads), project-controls `business_time` | reuse engine and calendar unchanged; **new**: calculation receipt plus backward-planning service and oracle fixtures |
| SCI-WP05 | ADR-024 reports (Decimal, partitions), constraints, PDI, communications/ELR, standup, meetings | consume; **new**: per-domain services |
| SCI-WP06 | constraints portfolio, programs overview, standup, tasks and commitments reads | consume; **new**: statistical baseline and forecast, constrained option engine |
| SCI-WP07 | WP-LMR (`knowledge.semantic_search`, vector index), ELR-2a entity prefilter, WP-MPL attribution, PDI-4 semantic passages (queued) | reuse; **new**: SCI eligibility wrapper and benchmark harness |
| SCI-WP08 | LMO (Codex-LMO; CP021 R10), PDI-11 classification, MPI | consume LMO routes only; **new**: source-free task contracts and validators; no inference |
| SCI-WP09 | WP-CITE, MCP policy and grants, report library | reuse; **new**: dossier and analysis contracts |
| SCI-WP10 | cycles plane (`apps/worker.py`), Record Event feed, ingestion lifecycles, PDI changes | reuse; **new**: SCI interval step, fence, dependency invalidation |
| SCI-WP11 | ADR-010 brief, standup pack, prep and context, web/BFF (WP-FE scope), Review | consume and integrate; **new**: SCI read wiring and UI only under admitted frontend scope |
| SCI-WP12 | all of the above; acceptance ledgers | **new**: crosswalk upkeep, label design, qualification protocol |

## (f) Build order and first slices

**Order:**

1. WP01 (this).
2. In parallel: WP04 slice 1, WP02 slice 1, WP12 label design.
3. WP03 (after ADR-025 is accepted and a migration parent is assigned).
4. WP07 and WP10 fence/step.
5. WP05 per domain.
6. WP06.
7. WP08 and WP09 contracts.
8. WP11 surfaces.
9. WP12 qualification.

Integration of each PR goes through claude-3f.

**WP04, smallest first slice** (no migration, no stored write):

- A pure `sci` calculation module over the existing engine: `CalculationInput` and `CalculationReceipt` types (inputs and their versions, units, calendar identity, engine version from `engine_version_for`, cutoff, assumptions, deterministic or conditional label, issues, blocked reason).
- Backward planning: the latest responsible start or decision for a lead chain and a required-by instant, through `CompiledCalendar` `retreat` and `shift`, and forward checks through `advance`.
- In-memory `run_cpm` over a synthetic `ScenarioContent` (no `schedule_cpm_runs.create`, no scenario write).
- Oracle fixtures: weekends, a holiday exception, partial-day shifts, negative lag, two calendars, a conflicting calendar (abstain), a rejected or partial CPM (disclosed, no global criticality).
- A guard test that `business_time` behaviour is unchanged.
- Risks: P6 calendar fidelity beyond `my-pa-us-40h-v1`; minute-resolution horizons (`CalendarHorizonError`); the schedule owner is not verified.

**WP02, smallest first slice:**

- The per-family capability declaration (current-state and point-in-time, declared separately).
- A project-reports as-known-at adapter in its own module. It picks the derivation chain member by `derived_at` at or before the cutoff and the binding revision by `recorded_at` at or before the cutoff. It reads snapshot availability from first-seen time.
- Throwaway Postgres 15 fixtures on a high port: snapshot P available day 1 with derivation A, correction B on day 3 including a same-day offset, revocation on day 4. Proves that `project_reports.query` output is unchanged.
- Communications, PDI and semantic search answer `HISTORICAL_VERSION_UNAVAILABLE` until mapped.
- Risks:
  - The architecture guard on current derivations needs an owner-agreed entry.
  - First-seen time may not equal "available to this workflow"; censor when unknown.
  - The report owner is not verified.

**WP03, smallest first slice:**

- Domain only: the identity document and digest (ADR-014 canonical JSON), the input-fence document and digest, the revision action and state machine, and the disposition state machine with expected-revision rules. All are pure functions with unit tests (interleaved reviewers, source correction, same key replay).
- Then, after acceptance, the three-table migration with empty, upgrade, refusing downgrade and history tests, and the `review.list` subject-kind composition.
- Risks:
  - `src/my_pa/application/service.py` contention.
  - IdKind and capability allocation.
  - Issue adoption UX needs frontend scope.
  - ADR-015 is itself Proposed (production use not ratified), so reliance on lineage reads is conditional on its live state.

## WP01-HANDOFF

Decisions resolved 2026-12-12 by claude-5b under the owner's instruction to resolve the open items in the most effective manner. They are recorded for the integration owner (claude-3f) to challenge; none authorizes a deploy, grant, switch or production step.

1. **ADR-025: accepted**, including decision 4's three-table derived ledger (`sci_situation_roots`, `sci_situation_revisions`, `sci_situation_dispositions`). The report-library host stays rejected: it would surface machine revisions in users' libraries and has no typed fence or disposition.
2. **Migration order: decided.** SCI's first migration (the WP03 ledger) is authored on the actual main head at its own PR time, after the LMO owner store (PR #458, `2b90b55ba8a4`) and after PDI-12 if PDI-12 lands first. No provisional revision IDs appear in any branch.
3. **Numbering and names: decided.** Capabilities use the `sci.` prefix. The data profile number after v36 is claimed on the coordination board at the time it is first needed (WP03/WP09), not reserved now. Grant parity across ChatLLM, ChatGPT, Grok and Claude applies.
4. **Delivery seams: decided.**
   - Brief: option A, a pull through the shared typed read. No new scheduled brief behavior (option B) without a later explicit owner decision.
   - Standup pack section: claude-5b implements it behind a default-off switch, consuming the shared read.
   - `context.prepare` SCI plane and prep: claude-3f owns the plane; claude-5b supplies the SCI section through the shared read behind the switch.
   - Web/BFF: the owner's S03 authorization admits SCI frontend/BFF work under AGENTS.md section 3, for SCI surfaces only. It starts after the WP03 read exists.
5. **Historical report adapter: decided.** A separate module reads `project_report_derivations` by `derived_at`; it is registered in the architecture guards the way WP-MPL registered its modules; `project_reports.query` is unchanged. The integrator reviews the guard entry in the PR.
6. **Review surface: decided.** `sci_situation_revision` is an additive subject kind on `review.list` and `review.decide`, with no change to existing kinds.
7. **Switch names: decided.** `MY_PA_SCI_ENABLED` and per-step `MY_PA_SCI_REFRESH_ENABLED`, all default off. settings.py edits are rebased onto the integrated main at PR time.
8. **Production facts: remain unverified.** Nothing in WP01 inspected production. Read-only verification of the DB head, switches and grants happens before the first SCI deploy request, by claude-3f as deploy owner.
