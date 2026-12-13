# SCI requirements traceability stub

Machine-friendly trace of the Strategic Construction Intelligence (SCI) identifiers, created by SCI-WP01 on 2026-12-12. Later work packages update the `Status` and `Evidence` cells in place. The identifiers and their WP mapping are fixed by the SCI-PLAT v1.0.0 work-package register and the v1.0.1 crosswalk (`REQUIREMENTS_AND_ACCEPTANCE_CROSSWALK_v1.0.1.jsonl` in the `mcp` feature folder `SDCR/30-Features/Strategic Construction Intelligence/`). The normative text stays there; it is referenced by ID and not copied here. Titles are the crosswalk's short titles.

**Status vocabulary:** `NOT_STARTED`, `IN_PROGRESS`, `IMPLEMENTED` (code merged, technical test green), `TECH_PASS` / `TECH_FAIL` / `NOT_IMPLEMENTED` (per amendment F005), `BLOCKED` (name the hold), `NOT_RUN`, and `PARTIAL` / `IMPLEMENTED_UNIT_TESTED` (code on an unmerged branch with its unit tests green; not merged, deployed or qualified). Technical status is never source readiness, route qualification, empirical utility or release; record those separately (F005, F009). A requirement is not passed by a merge or by this document.

**Evidence cell:** a commit SHA, a pytest node ID, or a feature-folder receipt path with its SHA-256. Never private content.

## Work packages

| WP | Scope | Requirements | Tests | Status |
|---|---|---|---|---|
| SCI-WP01 | Authority, native fit and integration foundation | R001–R004, R023 | T001–T004, T023 (+ shared T063, T064) | IN_PROGRESS (documents on feat/sci-wp01-native-fit; not accepted) |
| SCI-WP02 | Source coverage, temporal/identity/fact and evidence projection | R005–R014 | T005–T014 | IN_PROGRESS (slice 1 on feat/sci-wp02-asknown-slice1: family capability declaration + project-reports as-known-at adapter; not merged) |
| SCI-WP03 | Typed dependencies, situation lifecycle, decision/outcome review | R015–R022 | T015–T022 | IN_PROGRESS (slice 1: pure domain; slice 2 on `feat/sci-wp03b-ledger-migration`: additive ledger migration `7a4c2e9b5d13`, tables and a persistence repository with DB-tier tests; no service, handler, capability, grant, switch, worker or model call; see [SCI-WP03 evidence](#sci-wp03-evidence)) |
| SCI-WP04 | Exact calculation, time/calendar, network and scenarios | R024–R027 | T024–T027 | IN_PROGRESS (first slice on `feat/sci-wp04-exact-calc`: pure receipts, planning and in-memory scenarios; see [SCI-WP04 evidence](#sci-wp04-evidence)) |
| SCI-WP05 | Domain intelligence and trajectory | R028–R036 | T028–T036 | IN_PROGRESS (slice 1 on `feat/sci-wp05-uc01-slice1`: pure UC01 long-lead release only; see [SCI-WP05 evidence](#sci-wp05-evidence)) |
| SCI-WP06 | Statistical forecast, constrained options, portfolio and workload | R037–R041 | T037–T041 | IN_PROGRESS (slice 1 on `feat/sci-wp06-forecast-slice1`: pure empirical forecast, backtest and constrained options; see [SCI-WP06 evidence](#sci-wp06-evidence)) |
| SCI-WP07 | Scoped retrieval and database performance/integrity | R042–R043 | T042–T043 | NOT_STARTED |
| SCI-WP08 | Local semantic task routing and validation | R044–R046 | T044–T046 | IN_PROGRESS (slice 1 on `feat/sci-wp08-contracts-slice1`: pure domain only, source-free task contracts and candidate validators; no route, model call, inference, table, service or switch; see [SCI-WP08 evidence](#sci-wp08-evidence)) |
| SCI-WP09 | Frontier dossiers, analytical interaction, authorized review | R047–R049 | T047–T049 | NOT_STARTED |
| SCI-WP10 | Incremental orchestration, reliability, security, budgets | R050–R055 | T050–T055 | IN_PROGRESS (slice 1 on `feat/sci-wp10-invalidation-slice1`, stacked on WP03 slice 1: pure domain only, no worker step, switch, table, migration, service or model call; see [SCI-WP10 evidence](#sci-wp10-evidence)) |
| SCI-WP11 | Integrated strategic surfaces, role review and attention | R056–R058 | T056–T058 | NOT_STARTED |
| SCI-WP12 | Qualification, acceptance and release path | R059–R064 | T059–T064 | IN_PROGRESS (slice 1 on `feat/sci-wp12-qualification-slice1`: pure qualification protocol primitives; see [SCI-WP12 evidence](#sci-wp12-evidence)) |

## Requirements (SCI-R001 to SCI-R064)

| R ID | Title | WP | Test ID | v1.0.1 findings (SCI-SR-) | AR-L added (F006) | Status | Evidence | Notes |
|---|---|---|---|---|---|---|---|---|
| SCI-R001 | Full capability and authority | SCI-WP01 | SCI-T001 | F011 | - | NOT_STARTED | - | WP01 design: ADR-025 + integration map (documents; not an executed test) |
| SCI-R002 | Controlling architecture and verified dependencies | SCI-WP01 | SCI-T002 | F007 | - | NOT_STARTED | - | WP01 design: ADR-025 + integration map (documents; not an executed test) |
| SCI-R003 | Native ownership and governance | SCI-WP01 | SCI-T003 | - | - | NOT_STARTED | - | WP01 design: ADR-025 + integration map (documents; not an executed test) |
| SCI-R004 | Source admission and authority registry | SCI-WP01 | SCI-T004 | - | - | NOT_STARTED | - | WP01 design: ADR-025 + integration map (documents; not an executed test) |
| SCI-R005 | Source coverage and freshness | SCI-WP02 | SCI-T005 | - | - | NOT_STARTED | - | - |
| SCI-R006 | Time and provenance | SCI-WP02 | SCI-T006 | F002 | AR-L09 | NOT_STARTED | - | - |
| SCI-R007 | Stable identity and crosswalk | SCI-WP02 | SCI-T007 | - | - | NOT_STARTED | - | - |
| SCI-R008 | Scope and role | SCI-WP02 | SCI-T008 | - | AR-L09 | NOT_STARTED | - | - |
| SCI-R009 | Operational population | SCI-WP02 | SCI-T009 | F014 | AR-L09 | NOT_STARTED | - | - |
| SCI-R010 | Current state projection | SCI-WP02 | SCI-T010 | F002 | - | NOT_STARTED | - | Slice 1 only declares each family's native current read separately from point-in-time (`src/my_pa/domain/sci_sources/capabilities.py`); no current-state projection is built |
| SCI-R011 | As-known-at projection | SCI-WP02 | SCI-T011 | F002 | - | IN_PROGRESS | `tests/unit/test_sci_sources_asknown.py`, `tests/unit/test_sci_sources_capabilities.py`, `tests/database/test_sci_project_reports_asknown.py::test_as_known_at_days_one_to_four_and_before` (branch feat/sci-wp02-asknown-slice1; unmerged) | Project reports only (derivation by `derived_at`, binding revision by `recorded_at`, first-seen availability, censored when unknown). Every other family answers `HISTORICAL_VERSION_UNAVAILABLE`. Not wired to any capability or authorization path |
| SCI-R012 | Conflict and authority | SCI-WP02 | SCI-T012 | - | - | NOT_STARTED | - | - |
| SCI-R013 | Typed facts and deduplication | SCI-WP02 | SCI-T013 | - | - | NOT_STARTED | - | - |
| SCI-R014 | Evidence lineage and citations | SCI-WP02 | SCI-T014 | F018 | - | NOT_STARTED | - | - |
| SCI-R015 | Relation and causal semantics | SCI-WP03 | SCI-T015 | F001 F018 | - | NOT_STARTED | - | - |
| SCI-R016 | Epistemic classes and promotion | SCI-WP03 | SCI-T016 | F001 | - | NOT_STARTED | - | - |
| SCI-R017 | Authority boundaries | SCI-WP03 | SCI-T017 | - | - | NOT_STARTED | - | - |
| SCI-R018 | Stable situation identity | SCI-WP03 | SCI-T018 | F003 | - | PARTIAL | [SCI-WP03 evidence](#sci-wp03-evidence) | Done (unit): identity document and digest per ADR-025 decision 1 with the ADR-014 canonical JSON, ordering-independent, each component moves the digest, Principal keys but is outside the document, no version/text/revision field, unknown tokens fail closed. Done (DB, slice 2): `sci_situation_roots` with `UNIQUE (principal_id, identity_digest)`, IdKind `scir`, the server re-computes the domain-separated digest from the stored ASCII `identity_canonical` on insert; `create_root` is idempotent per identity; another Principal's identical document is another root. Open: merge/split lineage of prior identities is stored as revisions but no read composes it, ambiguous-match-as-candidate not implemented |
| SCI-R019 | Lifecycle | SCI-WP03 | SCI-T019 | - | - | PARTIAL | [SCI-WP03 evidence](#sci-wp03-evidence) | Done (unit): revision action state machine over ADR-025 decision 4 actions (opening actions, CAS on predecessor, terminal `merged_into`/`restricted`, merge/split only with an approved human disposition). Done (DB, slice 2): `sci_situation_revisions` stores the domain's revisions append-only (UPDATE/DELETE/TRUNCATE refused by trigger), gap-free by CHECK plus a predecessor foreign key, opening actions only at revision 1; `append_revision` runs `decide_revision_append` under the root's `FOR UPDATE` lock, a merge/split is authorized only by the stored disposition. Open: `business_state` and `epistemic_class` are stored as code-shaped tokens without a closed vocabulary; transitions are slice 1's reading of the ADR |
| SCI-R020 | Revision, validity and invalidation | SCI-WP03 | SCI-T020 | F003 F004 | - | PARTIAL | [SCI-WP03 evidence](#sci-wp03-evidence) | Done (unit): input-fence document and digest, pure fence compare (current / stale with reasons / withheld without detail), source correction invalidates, serve-time currency (superseded, not live, stale). Done (DB, slice 2): bounded `input_fence` JSONB and its digest stored per live revision; `recheck_fence` re-reads the heads `FOR SHARE` in `(family, key)` order inside the commit transaction (a concurrent writer of a fenced row is shown waiting), a stale head aborts the append and refuses a review; the SCI-dependency head (root `FOR SHARE`) blocks a concurrent append to the dependency. Open: per-family head adapters other than the SCI dependency and a caller-supplied row-version head (WP07/WP10), the serve path (WP10), fence family tokens and digest prefix are provisional |
| SCI-R021 | Review and action | SCI-WP03 | SCI-T021 | F003 F018 | AR-L10 | PARTIAL | [SCI-WP03 evidence](#sci-wp03-evidence) | Done (unit): disposition state machine (kind/disposition table, expected revision, case sequence as pure `UNIQUE (review_case_id, sequence)` validation with interleaved reviewers, superseded/stale/withheld refusal, review never carried to a newer revision, same-key replay incl. after own commit, same-key conflict), reuses the Knowledge review authority vocabulary. Done (DB, slice 2): `sci_situation_dispositions` append-only with `UNIQUE (review_case_id, sequence)` (two real concurrent reviewers: one stores, the other gets `sequence_taken` and its retry stores the next sequence), a composite foreign key binds a disposition to its revision's review case, `expected_revision_no = revision_no` by CHECK, same-key replay and conflict per Principal. Open: no `review.list`/`review.decide` subject kind, no authority derivation call (the repository stores the class and channel it is given), AR-L10 not run |
| SCI-R022 | Outcome and feedback | SCI-WP03 | SCI-T022 | - | - | PARTIAL | [SCI-WP03 evidence](#sci-wp03-evidence) | Done (unit): bounded schema-versioned outcome label (outcome, censoring, sorted evidence refs) on an `outcome_label` disposition, allowed on a stale, invalidated or withdrawn head but not a restricted or merged one. Done (DB, slice 2): the bounded label is stored and CHECKed (closed outcome and censoring sets, at most 32 evidence refs) only on an `outcome_label`. Open: outcome and censoring tokens are provisional, no feedback loop or measurement |
| SCI-R023 | Physical data design and decision | SCI-WP01 | SCI-T023 | F003 F016 | - | PARTIAL | [SCI-WP03 evidence](#sci-wp03-evidence) | WP01 design: ADR-025 + integration map. Done (DB, SCI-WP03 slice 2): the decision 4 three-table ledger exists as one additive migration (`7a4c2e9b5d13`, parent `5d8b1f3a6c92`), principal-composite `ON DELETE RESTRICT` keys, append-only triggers, downgrade refused while any row exists; no backfill. Open: not applied to any persistent database; rebuild and retention paths, the switch and WP07 measurement |
| SCI-R024 | Reproducible exact and conditional calculation | SCI-WP04 | SCI-T024 | F012 | - | IMPLEMENTED_UNIT_TESTED | [SCI-WP04 evidence](#sci-wp04-evidence) | Receipt contract for schedule/time calculations only; money (Decimal currency) arithmetic belongs to WP05 R030 |
| SCI-R025 | Calendar-aware backward and forward planning | SCI-WP04 | SCI-T025 | F012 | AR-L09 | PARTIAL | [SCI-WP04 evidence](#sci-wp04-evidence) | Done: offsets and network backplan on the compiled calendar (partial minutes, holidays, lag and lag calendar, constraints, progress, branches, external dates, conflicts abstain); legacy business-time helper unchanged. Open: DST/UTC offsets are not modelled (local-minute axis); P6 calendar equivalence not qualified; AR-L09 proving cases not run |
| SCI-R026 | Native schedule and dependency fidelity | SCI-WP04 | SCI-T026 | F012 | - | PARTIAL | [SCI-WP04 evidence](#sci-wp04-evidence) | Done: in-memory `run_cpm` over `ScenarioContent`, cycle/dangling/external/partial graph not reportable, governing variance only against a governing baseline. Open: no read from `schedule_p6_*`/publications (no I/O in this slice), no independent P6 reference oracle, publication authority not yet derived from source records |
| SCI-R027 | Counterfactual and recovery scenarios | SCI-WP04 | SCI-T027 | F012 | - | PARTIAL | [SCI-WP04 evidence](#sci-wp04-evidence) | Done: no-action vs change-set alternatives (duration, lag, constraint, logic), finish delta, critical-path change, near-critical float, invalid or actual-altering edits refused, engine failure not reportable; no stored scenario or run. Open: resource/approval conflicts and cost tradeoffs (no capacity data; WP06 R038), uncertainty/sensitivity |
| SCI-R028 | Long-lead procurement and release (UC01) | SCI-WP05 | SCI-T028 | - | - | PARTIAL | [SCI-WP05 evidence](#sci-wp05-evidence) | Done (pure, synthetic): strict typed item facts, latest responsible release/submittal/decision dates over the WP04 backplan, float and on_track/at_risk/late/already_released_ok/indeterminate classification, stale-source conditional label, abstention on missing/conflicting/two-calendar/contradicting inputs, typed release-slip consequence. Open: no source adapter (procurement log, submittal register, PO) or I/O, single calendar per item, fixed finish-to-start chain order, approval status carried but not used, no fence/ledger/surface, no qualification |
| SCI-R029 | Design, RFI, submittal and workfront intelligence (UC02/11/12) | SCI-WP05 | SCI-T029 | F001 | - | NOT_STARTED | - | - |
| SCI-R030 | Commercial/buyout/change/forecast (UC04/07) | SCI-WP05 | SCI-T030 | F008 | - | NOT_STARTED | - | - |
| SCI-R031 | Field production and workfront readiness (UC08) | SCI-WP05 | SCI-T031 | - | - | NOT_STARTED | - | - |
| SCI-R032 | Permits, utilities, inspections and external dependencies (UC13) | SCI-WP05 | SCI-T032 | - | - | NOT_STARTED | - | - |
| SCI-R033 | QA/QC, safety and sensitive release (UC14) | SCI-WP05 | SCI-T033 | - | - | NOT_STARTED | - | - |
| SCI-R034 | Commissioning, turnover and closeout (UC15) | SCI-WP05 | SCI-T034 | - | - | NOT_STARTED | - | - |
| SCI-R035 | Communications, meeting, relationship, obligation and decision intelligence (UC06/09/12) | SCI-WP05 | SCI-T035 | - | - | NOT_STARTED | - | - |
| SCI-R036 | Trajectory, change and anomaly detection | SCI-WP05 | SCI-T036 | F008 | - | NOT_STARTED | - | - |
| SCI-R037 | Statistical forecasting and uncertainty | SCI-WP06 | SCI-T037 | F005 | - | PARTIAL | [SCI-WP06 evidence](#sci-wp06-evidence) | Done: seed-free empirical-quantile baseline (Hyndman-Fan def. 1) with an explicit band, sample size, minimum sample, as_of cutoff and unit; refuses insufficient sample, unresolvable band, mixed units, duplicate instants and post-cutoff observations; rolling-origin backtest (coverage, pinball loss, band width) and `uncalibrated` below 20 origins. Open: no read of real history (no I/O), no seasonality/trend/covariates, no coverage-tolerance test, no empirical utility or calibration on real data |
| SCI-R038 | Constrained optimization and strategic alternative evaluation (UC05/09/10) | SCI-WP06 | SCI-T038 | F005 | - | PARTIAL | [SCI-WP06 evidence](#sci-wp06-evidence) | Done: exact evaluation of a small enumerated option set (budget, must-finish-by, integer resource caps): feasible and dominated sets, Pareto frontier, priority ranking with stated ties, binding constraint, minimal relaxations when nothing is feasible; finishes read from a WP04 scenario comparison receipt. Open: enumerated options only (no search or generated alternatives), two objectives, no approval/resource-calendar data, UC05/09/10 proving cases not run |
| SCI-R039 | Portfolio ranking and exposure synthesis | SCI-WP06 | SCI-T039 | - | - | NOT_STARTED | - | - |
| SCI-R040 | Positive opportunity and mitigation | SCI-WP06 | SCI-T040 | F005 F019 | - | PARTIAL | [SCI-WP06 evidence](#sci-wp06-evidence) | Done (mechanism only, synthetic data): feasible options that dominate a named reference (e.g. no-action) are reported as opportunities, and mitigations are ranked under hard constraints. Open: no detection of opportunities from sources, F019 economics not addressed, no empirical utility |
| SCI-R041 | Personal workload and cross-project decision coordination | SCI-WP06 | SCI-T041 | F005 | - | NOT_STARTED | - | - |
| SCI-R042 | Scoped retrieval and evidence assembly | SCI-WP07 | SCI-T042 | F002 F016 | - | NOT_STARTED | - | - |
| SCI-R043 | Database integrity and performance | SCI-WP07 | SCI-T043 | F016 | - | NOT_STARTED | - | - |
| SCI-R044 | Function routing and local task contracts | SCI-WP08 | SCI-T044 | F007 F013 | - | PARTIAL | [SCI-WP08 evidence](#sci-wp08-evidence) | Done (unit): closed registry of five provisional task kinds, each a versioned source-free contract (opaque handles with extents, classified bounded text, closed output schema with required evidence and integer basis points, prompt template identity, task-kind-only routing hint) with a canonical digest; unknown kind and version mismatch refused; order-independent task envelope and digest; `local_only` to `cloud_eligible` flow refused at contract and envelope. Open: no function routing (the routing hint is not mapped to an LMO `Task`/profile; no SCI role qualified, F007), prompt templates not authored (placeholder digests), F013 not addressed, nothing wired |
| SCI-R045 | Candidate validation and qualification | SCI-WP08 | SCI-T045 | F007 | AR-L10 | PARTIAL | [SCI-WP08 evidence](#sci-wp08-evidence) | Done (unit): strict candidate validator (closed keys, duplicate JSON keys, authority-claim keys at any depth, contract/version, enums, invented evidence, span bounds, counts, basis points 0..10000, no float, duplicate policy, verbatim local-only leak tripwire), sorted reasons, rejected output unusable, accepted output stamped `candidate`; validator-level qualification counts. Open: no qualification run, case set or model output (WP12); no adapter into the LMO `RoutedOutputContract`; AR-L10 not run |
| SCI-R046 | Local runtime, resource and fallback | SCI-WP08 | SCI-T046 | F007 | AR-L08 | NOT_STARTED | - | - |
| SCI-R047 | Frontier dossier and analysis contract | SCI-WP09 | SCI-T047 | - | - | NOT_STARTED | - | - |
| SCI-R048 | Client capability and disclosure | SCI-WP09 | SCI-T048 | - | - | NOT_STARTED | - | - |
| SCI-R049 | Application/MCP interface and review | SCI-WP09 | SCI-T049 | F018 | - | NOT_STARTED | - | - |
| SCI-R050 | Change-driven orchestration | SCI-WP10 | SCI-T050 | F004 | - | PARTIAL | [SCI-WP10 evidence](#sci-wp10-evidence) | Done (unit): typed change event (fence family, native id, typed version, sequence, integer `recorded_at`) with a fail-closed parser; a batch window `(after, through]`; direct staleness when an event supersedes a fenced token; irrelevant events (`not_fenced`, `already_reflected`); watermark advance rule that never passes an unaccounted event. Open: no `IntervalStep`, advisory lock, switch or `record_events` read (ADR-025 decision 10); one merged sequence stands in for the per-source change reads; event-to-fence-key mapping per family not defined |
| SCI-R051 | Dependency invalidation and incremental computation | SCI-WP10 | SCI-T051 | F003 F004 | - | PARTIAL | [SCI-WP10 evidence](#sci-wp10-evidence) | Done (unit): transitive invalidation through `sci_dependency` fence heads and explicit `merged_into` / `split_from` / `user_confirmed_link` edges (inferred relations are not edges), bounded depth, cycle refusal by strongly connected components (never loops), refusal taint downstream, upstream-first refresh order. Open: no re-derivation, no commit-time `FOR SHARE` re-read, no stored dependency edges |
| SCI-R052 | Idempotency, concurrency and job control | SCI-WP10 | SCI-T052 | F003 F004 | AR-L08 AR-L10 | IN_PROGRESS | [SCI-WP10 evidence](#sci-wp10-evidence) | Done (unit): invalidation, plan and watermark advance are deterministic, order independent and equal on replay (re-delivered events fold; conflicting duplicates refused). Open: concurrency, advisory lock, retry and job control are not implemented; AR-L08 and AR-L10 not run |
| SCI-R053 | Degraded mode and failure | SCI-WP10 | SCI-T053 | F010 | AR-L08 AR-L10 | IN_PROGRESS | [SCI-WP10 evidence](#sci-wp10-evidence) | Started (unit): unknown tokens and malformed events fail closed; cycle, depth and upstream refusals are recorded deferred with a reason rather than dropped. Open: no degraded-mode serving, failure handling or F010 withheld path in this package; AR-L08 and AR-L10 not run |
| SCI-R054 | Security and privacy | SCI-WP10 | SCI-T054 | F010 | AR-L08 | NOT_STARTED | - | - |
| SCI-R055 | Observability, budgets and economics | SCI-WP10 | SCI-T055 | F004 F019 | AR-L10 | PARTIAL | [SCI-WP10 evidence](#sci-wp10-evidence) | Done (unit): per-pass budget (max roots, max inputs), strict-priority selection with explicit `deferred_by_budget` / `oversized_for_budget` records, aging so a deferral outranks new arrivals (no starvation, proven over passes). Open: no metrics, cost measurement or economics; severity tokens provisional; AR-L10 not run |
| SCI-R056 | Shared strategic surfaces | SCI-WP11 | SCI-T056 | F004 F011 F013 | - | NOT_STARTED | - | - |
| SCI-R057 | Review UX and attention | SCI-WP11 | SCI-T057 | - | - | NOT_STARTED | - | - |
| SCI-R058 | Surface integrity and usability | SCI-WP11 | SCI-T058 | F004 F011 | - | NOT_STARTED | - | - |
| SCI-R059 | Fair comparison and pre-registration | SCI-WP12 | SCI-T059 | F009 | AR-L09 | PARTIAL | [SCI-WP12 evidence](#sci-wp12-evidence) | Done: immutable digested pre-registration, post-freeze change refused, mandatory baseline and registered candidates, one frozen case set, exact paired sign test. Open: no stored registration or run (no I/O), no real method run, AR-L09 proving cases not run, no owner sign-off of any protocol |
| SCI-R060 | Leakage-safe historical and technical qualification | SCI-WP12 | SCI-T060 | F002 F009 | - | PARTIAL | [SCI-WP12 evidence](#sci-wp12-evidence) | Done: per-case leakage screen on supplied timestamps, rolling-origin folds with label embargo, partition check. Open: timestamps are caller-supplied, not derived from the WP02 as-known-at adapters; no historical replay over real sources; families answering `HISTORICAL_VERSION_UNAVAILABLE` are not yet excluded by construction |
| SCI-R061 | Owner-authorized advisory evaluation | SCI-WP12 | SCI-T061 | F009 | AR-L09 | NOT_STARTED | - | - |
| SCI-R062 | Evidence, metrics and acceptance | SCI-WP12 | SCI-T062 | F005 F009 F014 F019 | AR-L09 | PARTIAL | [SCI-WP12 evidence](#sci-wp12-evidence) | Done: exact metrics (accuracy, precision, recall, F1, coverage, mean width), Wilson bound, acceptance ledger with `insufficient_sample` never passing, closed verdict, label provenance rule. Open: no persisted ledger or evidence receipt, no F014 population or F019 economics metric, no owner acceptance; a ledger is technical evidence only |
| SCI-R063 | Engineering integration, migrations and release | SCI-WP12 | SCI-T063 | F011 | - | NOT_STARTED | - | - |
| SCI-R064 | Operations, documentation and handoff | SCI-WP12 | SCI-T064 | F011 | - | NOT_STARTED | - | - |

## Acceptance tests (SCI-T001 to SCI-T064)

Every test is prospective (`SPECIFIED_NOT_EXECUTED` in the crosswalk). Prior investigation receipts are bounded feasibility evidence, never a pass.

| T ID | Requirement | WP | Status | Evidence (commit / test node / receipt) |
|---|---|---|---|---|
| SCI-T001 | SCI-R001 | SCI-WP01 | NOT_STARTED | - |
| SCI-T002 | SCI-R002 | SCI-WP01 | NOT_STARTED | - |
| SCI-T003 | SCI-R003 | SCI-WP01 | NOT_STARTED | - |
| SCI-T004 | SCI-R004 | SCI-WP01 | NOT_STARTED | - |
| SCI-T005 | SCI-R005 | SCI-WP02 | NOT_STARTED | - |
| SCI-T006 | SCI-R006 | SCI-WP02 | NOT_STARTED | - |
| SCI-T007 | SCI-R007 | SCI-WP02 | NOT_STARTED | - |
| SCI-T008 | SCI-R008 | SCI-WP02 | NOT_STARTED | - |
| SCI-T009 | SCI-R009 | SCI-WP02 | NOT_STARTED | - |
| SCI-T010 | SCI-R010 | SCI-WP02 | NOT_STARTED | - |
| SCI-T011 | SCI-R011 | SCI-WP02 | IN_PROGRESS | project-reports slice only: `tests/database/test_sci_project_reports_asknown.py` (synthetic, throwaway PostgreSQL); other families not executed |
| SCI-T012 | SCI-R012 | SCI-WP02 | NOT_STARTED | - |
| SCI-T013 | SCI-R013 | SCI-WP02 | NOT_STARTED | - |
| SCI-T014 | SCI-R014 | SCI-WP02 | NOT_STARTED | - |
| SCI-T015 | SCI-R015 | SCI-WP03 | NOT_STARTED | - |
| SCI-T016 | SCI-R016 | SCI-WP03 | NOT_STARTED | - |
| SCI-T017 | SCI-R017 | SCI-WP03 | NOT_STARTED | - |
| SCI-T018 | SCI-R018 | SCI-WP03 | PARTIAL | [SCI-WP03 evidence](#sci-wp03-evidence) |
| SCI-T019 | SCI-R019 | SCI-WP03 | PARTIAL | [SCI-WP03 evidence](#sci-wp03-evidence) |
| SCI-T020 | SCI-R020 | SCI-WP03 | PARTIAL | [SCI-WP03 evidence](#sci-wp03-evidence) |
| SCI-T021 | SCI-R021 | SCI-WP03 | PARTIAL | [SCI-WP03 evidence](#sci-wp03-evidence) |
| SCI-T022 | SCI-R022 | SCI-WP03 | PARTIAL | [SCI-WP03 evidence](#sci-wp03-evidence) |
| SCI-T023 | SCI-R023 | SCI-WP01 | PARTIAL | [SCI-WP03 evidence](#sci-wp03-evidence) |
| SCI-T024 | SCI-R024 | SCI-WP04 | IMPLEMENTED_UNIT_TESTED | [SCI-WP04 evidence](#sci-wp04-evidence) (technical unit tests only; not a qualification) |
| SCI-T025 | SCI-R025 | SCI-WP04 | PARTIAL | [SCI-WP04 evidence](#sci-wp04-evidence) (DST/timezone and P6 reference cases not run) |
| SCI-T026 | SCI-R026 | SCI-WP04 | PARTIAL | [SCI-WP04 evidence](#sci-wp04-evidence) (independent P6 reference fixtures and native publication reads not run) |
| SCI-T027 | SCI-R027 | SCI-WP04 | PARTIAL | [SCI-WP04 evidence](#sci-wp04-evidence) (resource/approval conflict and unapproved-baseline scenario cases not run) |
| SCI-T028 | SCI-R028 | SCI-WP05 | PARTIAL | [SCI-WP05 evidence](#sci-wp05-evidence) (technical unit tests on synthetic data only; real-source and proving cases not run) |
| SCI-T029 | SCI-R029 | SCI-WP05 | NOT_STARTED | - |
| SCI-T030 | SCI-R030 | SCI-WP05 | NOT_STARTED | - |
| SCI-T031 | SCI-R031 | SCI-WP05 | NOT_STARTED | - |
| SCI-T032 | SCI-R032 | SCI-WP05 | NOT_STARTED | - |
| SCI-T033 | SCI-R033 | SCI-WP05 | NOT_STARTED | - |
| SCI-T034 | SCI-R034 | SCI-WP05 | NOT_STARTED | - |
| SCI-T035 | SCI-R035 | SCI-WP05 | NOT_STARTED | - |
| SCI-T036 | SCI-R036 | SCI-WP05 | NOT_STARTED | - |
| SCI-T037 | SCI-R037 | SCI-WP06 | PARTIAL | [SCI-WP06 evidence](#sci-wp06-evidence) (synthetic series only; no real-history calibration) |
| SCI-T038 | SCI-R038 | SCI-WP06 | PARTIAL | [SCI-WP06 evidence](#sci-wp06-evidence) (enumerated synthetic options; UC05/09/10 cases not run) |
| SCI-T039 | SCI-R039 | SCI-WP06 | NOT_STARTED | - |
| SCI-T040 | SCI-R040 | SCI-WP06 | PARTIAL | [SCI-WP06 evidence](#sci-wp06-evidence) (opportunity mechanism on synthetic options only) |
| SCI-T041 | SCI-R041 | SCI-WP06 | NOT_STARTED | - |
| SCI-T042 | SCI-R042 | SCI-WP07 | NOT_STARTED | - |
| SCI-T043 | SCI-R043 | SCI-WP07 | NOT_STARTED | - |
| SCI-T044 | SCI-R044 | SCI-WP08 | PARTIAL | `tests/unit/test_sci_local_tasks_contracts.py`, `tests/unit/test_sci_local_tasks_envelope.py` (contracts and envelope only; no routing) |
| SCI-T045 | SCI-R045 | SCI-WP08 | PARTIAL | `tests/unit/test_sci_local_tasks_validator.py`, `tests/unit/test_sci_local_tasks_qualification.py` (synthetic candidates; no qualification run) |
| SCI-T046 | SCI-R046 | SCI-WP08 | NOT_STARTED | - |
| SCI-T047 | SCI-R047 | SCI-WP09 | NOT_STARTED | - |
| SCI-T048 | SCI-R048 | SCI-WP09 | NOT_STARTED | - |
| SCI-T049 | SCI-R049 | SCI-WP09 | NOT_STARTED | - |
| SCI-T050 | SCI-R050 | SCI-WP10 | PARTIAL | `tests/unit/test_sci_incremental_events.py`, `tests/unit/test_sci_incremental_invalidation.py`, `tests/unit/test_sci_incremental_planner.py` (watermark) |
| SCI-T051 | SCI-R051 | SCI-WP10 | PARTIAL | `tests/unit/test_sci_incremental_invalidation.py`, `tests/unit/test_sci_incremental_planner.py` |
| SCI-T052 | SCI-R052 | SCI-WP10 | IN_PROGRESS | replay and order-independence tests in `tests/unit/test_sci_incremental_*.py`; no concurrency test |
| SCI-T053 | SCI-R053 | SCI-WP10 | IN_PROGRESS | fail-closed and refusal-record tests in `tests/unit/test_sci_incremental_*.py`; no degraded-mode test |
| SCI-T054 | SCI-R054 | SCI-WP10 | NOT_STARTED | - |
| SCI-T055 | SCI-R055 | SCI-WP10 | PARTIAL | `tests/unit/test_sci_incremental_planner.py` (budget, strict priority, aging) |
| SCI-T056 | SCI-R056 | SCI-WP11 | NOT_STARTED | - |
| SCI-T057 | SCI-R057 | SCI-WP11 | NOT_STARTED | - |
| SCI-T058 | SCI-R058 | SCI-WP11 | NOT_STARTED | - |
| SCI-T059 | SCI-R059 | SCI-WP12 | PARTIAL | [SCI-WP12 evidence](#sci-wp12-evidence) (synthetic unit tests only; AR-L09 proving cases not run) |
| SCI-T060 | SCI-R060 | SCI-WP12 | PARTIAL | [SCI-WP12 evidence](#sci-wp12-evidence) (synthetic unit tests only; no historical source replay) |
| SCI-T061 | SCI-R061 | SCI-WP12 | NOT_STARTED | - |
| SCI-T062 | SCI-R062 | SCI-WP12 | PARTIAL | [SCI-WP12 evidence](#sci-wp12-evidence) (synthetic unit tests only; no real evaluation, no owner acceptance) |
| SCI-T063 | SCI-R063 | SCI-WP12 | NOT_STARTED | - |
| SCI-T064 | SCI-R064 | SCI-WP12 | NOT_STARTED | - |

## SCI-WP03 evidence

Slice 1, branch `feat/sci-wp03-domain-slice1` (base `origin/main` `793733226`). Pure domain only: `src/my_pa/domain/sci_situations/` (identity, fence, idempotency, revision, disposition). Technical unit status only; nothing is migrated, stored, served, enabled, granted or deployed, and no source readiness or utility is claimed.

- Unit tests: `tests/unit/test_sci_situations_identity.py`, `tests/unit/test_sci_situations_fence.py`, `tests/unit/test_sci_situations_revision.py`, `tests/unit/test_sci_situations_disposition.py`.
- Architecture guard: `tests/architecture/test_sci_situations_scope.py` (purity, allowed imports, planted controls).
- Prove-red: each guarded rule was mutated in place and observed red, then restored byte-identical (recorded in the WP03 slice report).

Slice 2, branch `feat/sci-wp03b-ledger-migration` (base `origin/main` `9ca4e4eaf`). The ADR-025 decision 4 ledger: migration `migrations/versions/20261213_7a4c2e9b5d13_sci_situation_ledger.py` (parent `5d8b1f3a6c92`), declarations in `src/my_pa/infrastructure/persistence/tables.py`, IdKinds `scir`/`scrv`/`scdp`, repository `src/my_pa/infrastructure/persistence/sci_situation_ledger.py`. DB-tier only on a disposable PostgreSQL catalog; nothing is applied to a persistent database, wired, served, granted, enabled or deployed.

- DB tests: `tests/database/test_sci_situation_ledger_migration.py` (empty upgrade, upgrade over an existing row, downgrade refusing while rows exist, append-only triggers, CHECK and key refusals) and `tests/database/test_sci_situation_ledger.py` (replay, key conflict, stale predecessor, a real two-connection CAS race, merge authorization from the stored disposition, disposition sequence race, stale expected revision, fence `FOR SHARE` blocking a writer, Principal isolation).
- Prove-red: each guarded rule was mutated in place and observed red, then restored byte-identical (recorded in the WP03 slice 2 report).
- Not covered by this slice: R015 to R017 (relation semantics, epistemic promotion, authority boundaries beyond the disposition record) stay `NOT_STARTED`.

## SCI-WP10 evidence

Slice 1, branch `feat/sci-wp10-invalidation-slice1`, stacked on `feat/sci-wp03-domain-slice1` (`d7e8722d9`, not merged). Pure domain only: `src/my_pa/domain/sci_incremental/` (events, invalidation, planner, watermark), reusing the WP03 fence, revision records and vocabulary. Technical unit status only; no worker step, switch, table, migration, service or model call exists, and nothing is stored, served, enabled, granted or deployed.

- Unit tests: `tests/unit/test_sci_incremental_events.py`, `tests/unit/test_sci_incremental_invalidation.py`, `tests/unit/test_sci_incremental_planner.py`.
- Architecture guard: `tests/architecture/test_sci_incremental_scope.py` (purity, allowed imports, planted controls).
- Prove-red: each guarded rule was mutated in place and observed red, then restored byte-identical (recorded in the WP10 slice report).
- Not covered by this slice: R054 (security and privacy) stays `NOT_STARTED`; the package carries no Principal and assumes the caller partitions by Principal.

## SCI-WP08 evidence

Slice 1, branch `feat/sci-wp08-contracts-slice1` (base `origin/main` `9ca4e4eaf`). Pure domain only: `src/my_pa/domain/sci_local_tasks/` (vocabulary, contracts, registry, envelope, validator, qualification), reusing the ADR-014 canonical JSON and the WP03 question-family tokens. Technical unit status only; no LMO route is consumed yet, no model, inference client, table, service, switch or I/O exists, and nothing is stored, served, enabled, granted, qualified or deployed.

- Unit tests: `tests/unit/test_sci_local_tasks_contracts.py`, `tests/unit/test_sci_local_tasks_envelope.py`, `tests/unit/test_sci_local_tasks_validator.py`, `tests/unit/test_sci_local_tasks_qualification.py`.
- Architecture guard: `tests/architecture/test_sci_local_tasks_scope.py` (purity, no inference client or LMO import, pinned module set, planted controls).
- Prove-red: each guarded rule was mutated in place and observed red, then restored byte-identical (recorded in the WP08 slice report).
- Not covered by this slice: R046 (local runtime, resource and fallback) stays `NOT_STARTED`; envelope size refusals are input bounds, not runtime, resource or fallback behaviour. Task kinds, tokens, bounds and the leak window are provisional.

## Corrected AR-L mappings (SCI-SR-F006)

Added mappings from the v1.0.1 amendment, section 3. The 165 original crosswalk rows and the historical 185/47 ledger identities are unchanged; these rows only add links. Each original item remains `NOT_RUN` until its tests execute.

| AR-L ID | Added requirements | Added tests | Added WPs | Scope of the addition | Status |
|---|---|---|---|---|---|
| AR-L08 | SCI-R046, SCI-R052, SCI-R053, SCI-R054 | SCI-T046, SCI-T052, SCI-T053, SCI-T054 | SCI-WP08, SCI-WP10 | orchestration and retrieval: workers, retry, leases, scope and revocation, model budgets, queue/deadline/idempotency, targeted authorized query-plan or isolated retrieval/load proof | NOT_STARTED |
| AR-L09 | SCI-R006, SCI-R008, SCI-R009, SCI-R025, SCI-R059, SCI-R061, SCI-R062 | SCI-T006, SCI-T008, SCI-T009, SCI-T025, SCI-T059, SCI-T061, SCI-T062 | SCI-WP02, SCI-WP04, SCI-WP12 | proving cases and the 109-assertion producer/value audit (Q14), owner, action window, outcomes, source availability, baseline recognition, false authority, fixture exclusion | NOT_STARTED |
| AR-L10 | SCI-R021, SCI-R045, SCI-R052, SCI-R053, SCI-R055 | SCI-T021, SCI-T045, SCI-T052, SCI-T053, SCI-T055 | SCI-WP03, SCI-WP08, SCI-WP10 | evaluation and security: hard boundaries, review, replay, failure/abstention and economics | NOT_STARTED |

## Original investigation identifiers mapped to WP01

From the crosswalk's `investigation_work_package` rows: SCI-01 (baseline and authority reconciliation; WP01 and WP12), SCI-03 (data quality, coverage and freshness; WP01, WP02, WP07, WP10) and SCI-13 (synthesis and production decision; WP01 and WP12). Original gates stay `NOT_ADVANCED`.

## SCI-WP04 evidence

Branch `feat/sci-wp04-exact-calc`, unmerged. Pure domain code in `src/my_pa/domain/sci/` (`receipt.py`, `planning.py`, `scenarios.py`) over the unchanged `CompiledCalendar` and `run_cpm`; no migration, table, capability, grant, switch, worker step, I/O or model call. Oracles are hand-computed literals in the tests. Technical status only: no source readiness, qualification, empirical utility or release is claimed.

- **SCI-T024** (receipt contract): `tests/unit/test_sci_receipt.py` — `test_same_inputs_give_the_same_digest`, `test_input_order_does_not_change_the_receipt`, `test_one_minute_of_one_duration_changes_the_result_and_digest`, `test_a_source_version_change_changes_the_digest_only`, `test_an_unversioned_input_cannot_be_exact`, `test_a_calendar_identity_tracks_its_holidays`, `test_duration_conversion_is_exact_or_refused`, `test_a_duration_refuses_a_non_decimal_value`, `test_an_unsupported_receipt_cannot_carry_a_result`, `test_a_refusal_carries_its_own_status`, `test_a_reportable_receipt_needs_a_result_and_an_authority`; also `tests/unit/test_sci_planning.py` — `test_offset_refuses_days_without_a_declared_working_day_length`, `test_offset_refuses_a_fractional_minute`, `test_conflicting_duration_units_abstain`, `test_corroborating_duration_units_agree`, `test_scenario_authority_and_unsourced_steps_make_the_plan_conditional`.
- **SCI-T025** (calendar-aware planning): `tests/unit/test_sci_planning.py` — `test_backward_offset_crosses_a_partial_day_into_the_previous_evening`, `test_forward_offset_in_hours_is_the_exact_inverse`, `test_backward_offset_skips_a_holiday`, `test_offset_without_a_calendar_or_authority_is_unsupported`, `test_offset_past_the_axis_is_not_reportable`, `test_backplan_chain_with_holiday_partial_day_and_lag`, `test_backplan_without_the_holiday_moves_the_release_date`, `test_backplan_uses_the_network_not_the_sum_of_parallel_durations`, `test_backplan_finish_no_later_than_constraint_binds_and_ties`, `test_backplan_must_finish_on_pins_the_step`, `test_backplan_counts_actual_progress`, `test_negative_lag_overlaps_the_successor`, `test_missing_calendar_authority_or_required_by_is_unsupported`, `test_step_on_an_unknown_calendar_is_unsupported`, `test_two_calendars_with_one_key_and_different_holidays_conflict`, `test_missing_duration_is_unsupported`, `test_a_nonzero_lag_needs_a_stated_lag_calendar`, `test_resolved_external_dependency_is_conditional_and_can_make_the_date_infeasible`.
- **SCI-T026** (network fidelity): `tests/unit/test_sci_planning.py` — `test_progress_after_the_as_of_instant_is_unsupported`, `test_unresolved_external_dependency_is_not_reportable`, `test_dangling_dependency_is_not_reportable_with_its_subject`, `test_cycle_is_not_reportable_with_its_keys`; `tests/unit/test_sci_scenarios.py` — `test_no_action_reports_both_tied_critical_paths_and_near_critical_float`, `test_a_partial_network_makes_no_global_criticality_claim`, `test_an_unresolved_external_dependency_is_not_reportable`, `test_a_dangling_no_action_network_is_not_reportable`, `test_missing_authority_is_unsupported`, `test_governing_variance_against_a_governing_baseline_is_exact`, `test_governing_variance_must_not_be_computed_from_a_working_schedule`, `test_governing_variance_refuses_a_scenario_as_the_current_schedule`, `test_working_comparison_is_conditional_and_says_it_is_not_governing`, `test_variance_across_different_default_calendars_is_not_reportable`.
- **SCI-T027** (scenarios): `tests/unit/test_sci_scenarios.py` — `test_expediting_one_tied_path_moves_criticality_but_not_the_finish`, `test_expediting_both_tied_paths_gains_one_day`, `test_a_lag_on_one_branch_delays_the_finish_across_a_weekend`, `test_a_start_constraint_makes_a_third_path_critical`, `test_refused_alternatives_carry_no_number_and_do_not_block_the_others`, `test_comparison_is_deterministic_and_names_each_change_set`.
- **Purity and reuse guard:** `tests/architecture/test_sci_calculation_scope.py` (standard library plus the schedule domain only; no clock, randomness, I/O, `float` or `/`; `run_cpm`, `advance`, `retreat`, `apply_change_set` are called, not redefined).

## SCI-WP05 evidence

Branch `feat/sci-wp05-uc01-slice1`, unmerged. Slice 1 is UC01 only (SCI-R028). Pure domain code in the new package `src/my_pa/domain/sci_procurement/` (`facts.py`, `release.py`, `consequence.py`), reusing the SCI-WP04 `CalculationReceipt`, `backplan` and `offset_on_calendar` unchanged; no migration, table, capability, grant, switch, worker step, I/O or model call. Oracles are hand-computed literals in the tests over synthetic data. Technical status only: no source readiness, qualification, empirical utility or release is claimed. SCI-R029 to SCI-R036 are unchanged (`NOT_STARTED`).

- **SCI-T028** (strict facts): `tests/unit/test_sci_procurement_facts.py` — `test_a_complete_document_parses_into_typed_facts_in_chain_order`, `test_the_unknown_token_is_a_status_not_a_release`, `test_bad_values_fail_closed` (22 cases: unknown status/kind/unit tokens, float or signed or exponent values, unversioned source, bad instants, unknown keys), `test_a_missing_field_fails_closed`, `test_an_unversioned_source_is_refused_at_construction`, `test_a_negative_component_is_refused_at_construction`.
- **SCI-T028** (latest responsible release and classification): `tests/unit/test_sci_procurement_release.py` — `test_base_item_backplans_every_latest_date_and_is_on_track`, `test_receipt_names_inputs_versions_calendar_and_as_of`, `test_weekend_as_of_and_weekend_need_date_roll_to_working_time`, `test_a_holiday_inside_fabrication_moves_the_release_one_working_day_earlier`, `test_a_zero_lead_component_is_stated_not_missing`, `test_at_risk_is_strictly_below_the_caller_threshold`, `test_late_when_the_latest_release_has_passed_and_the_item_is_not_released`, `test_released_on_time_is_already_released_ok`, `test_already_released_late_is_late_with_negative_float`, `test_stale_source_makes_the_receipt_conditional_not_deterministic`, `test_freshness_bound_is_inclusive`, `test_input_reordering_gives_an_identical_digest`, `test_missing_component_abstains`, `test_conflicting_component_sources_abstain_naming_the_conflict`, `test_two_calendars_abstain`, `test_two_definitions_of_the_item_calendar_abstain`, `test_lead_longer_than_the_horizon_is_not_reportable`, `test_unknown_release_status_is_never_treated_as_released`, `test_release_status_contradicted_by_its_dates_abstains`, `test_a_source_stated_after_the_evaluation_instant_abstains`, `test_abstentions_are_ordered_by_code_not_by_discovery`.
- **SCI-T028** (slip consequence): `tests/unit/test_sci_procurement_consequence.py` — `test_a_three_day_slip_moves_every_downstream_date_and_consumes_float`, `test_a_slip_past_the_float_misses_the_need_date_by_the_excess`, `test_a_slip_across_a_holiday_counts_business_days`, `test_a_released_item_cannot_slip`, `test_an_unknown_release_status_is_refused`, `test_the_consequence_is_deterministic`.
- **Purity and reuse guard:** `tests/architecture/test_sci_procurement_scope.py` (module set pinned; standard library plus `my_pa.domain.sci` and `my_pa.domain.schedule` only; no clock, randomness, I/O, `datetime`, `float` or `/`; no assignment onto WP04 objects; calls `backplan`/`offset_on_calendar`, never `advance`/`retreat`/`run_cpm` directly; planted controls).

## SCI-WP06 evidence

Branch `feat/sci-wp06-forecast-slice1`, unmerged. Pure domain code in `src/my_pa/domain/sci_forecast/` (`envelope.py`, `series.py`, `baseline.py`, `backtest.py`, `options.py`), reusing the WP04 `CalculationStatus`, `InputRef` and scenario comparison receipt read-only; no migration, table, capability, grant, switch, worker step, I/O, randomness or model call. Oracles are hand-computed literals in the tests (one backtest case is checked against a naive restatement). Technical status only: no source readiness, qualification, empirical utility or release is claimed. SCI-R039 and SCI-R041 are not started.

- **SCI-T037** (forecast and uncertainty): `tests/unit/test_sci_forecast_baseline.py` (quantiles and band, uncalibrated label, exact Decimal values, order invariance, reproducibility, refusals for insufficient sample, empty series, unresolvable band, mixed units, duplicate instants and post-cutoff observations, malformed requests); `tests/unit/test_sci_forecast_backtest.py` (hand-computed trend case, naive-restatement periodic case, the 20-origin calibration threshold, no-origin refusal, shared series gate, order invariance).
- **SCI-T038** (constrained options): `tests/unit/test_sci_forecast_options.py` (feasible/dominated/Pareto/ranking, binding constraint, ties, no-feasible minimal relaxation, exact Decimal margins, order invariance, empty set and mixed-currency refusals, options read from a WP04 comparison receipt and its refusals).
- **SCI-T040** (positive mechanism): `tests/unit/test_sci_forecast_options.py::test_opportunity_is_a_feasible_option_that_dominates_the_reference`.
- **Purity guard:** `tests/architecture/test_sci_forecast_scope.py` (standard library, `my_pa.domain.sci` and the schedule canonical encoder only; no clock, `datetime`, randomness, I/O, `float` or `/`; module set pinned; WP04 does not import WP06).

## SCI-WP12 evidence

Branch `feat/sci-wp12-qualification-slice1`, unmerged. Pure domain code in `src/my_pa/domain/sci_qualification/` (`registration.py`, `cases.py`, `exact.py`, `comparison.py`, `acceptance.py`), reusing the ADR-014 canonical JSON encoder (`my_pa.domain.lineage.canonical.canonical_json`); no migration, table, capability, grant, switch, worker step, I/O, real data or model call. Exact `Fraction` arithmetic, no `float`; oracles are hand-computed binomial sums and an independent 60-digit `Decimal` Wilson evaluation in the tests. Technical status only: no qualification, empirical utility, owner acceptance or release is claimed (F005, F009).

- **SCI-T059** (pre-registration and fair comparison): `tests/unit/test_sci_qualification_registration.py` — `test_digest_is_a_stable_sha256_over_canonical_json`, `test_reordering_gives_an_identical_digest`, `test_equal_values_written_differently_give_an_identical_digest`, `test_any_change_after_freeze_changes_the_digest`, `test_a_registration_is_immutable`, `test_a_malformed_protocol_is_refused`, `test_parts_refuse_inexact_or_out_of_range_values`; `tests/unit/test_sci_qualification_comparison.py` — `test_a_run_against_the_old_digest_is_refused_after_a_post_freeze_change`, `test_a_missing_baseline_is_refused`, `test_a_registered_candidate_cannot_be_dropped`, `test_method_identity_must_match_the_registration`, `test_methods_that_saw_different_case_sets_are_refused`, `test_the_comparison_does_not_depend_on_run_or_prediction_order`; `tests/unit/test_sci_qualification_exact.py` — `test_sign_test_is_the_exact_binomial_tail`, `test_sign_test_two_sided_uses_the_smaller_tail`, `test_sign_test_balanced_and_all_ties`.
- **SCI-T060** (leakage-safe splits, F002): `tests/unit/test_sci_qualification_cases.py` — `test_evidence_known_after_the_cutoff_is_a_future_evidence_leak`, `test_label_evidence_used_as_input_is_refused_even_when_known_in_time`, `test_an_outcome_already_known_at_the_cutoff_is_refused`, `test_a_duplicated_case_id_refuses_both_copies`, `test_a_frozen_case_set_refuses_leaky_cases`, `test_rolling_origin_folds_embargo_labels_not_yet_known`, `test_rolling_origin_folds_are_order_independent_and_leakage_safe`, `test_check_partitions_refuses_a_case_in_both_train_and_test`, `test_check_partitions_refuses_a_case_in_calibration_and_test`, `test_check_partitions_refuses_a_training_label_from_after_the_test_cutoff`.
- **SCI-T062** (metrics and acceptance): `tests/unit/test_sci_qualification_comparison.py` — `test_exact_categorical_metrics_and_paired_sign_test`, `test_interval_coverage_and_mean_width_are_exact`, `test_interval_bounds_at_the_actual_are_covered_and_inverted_bounds_refused`; `tests/unit/test_sci_qualification_exact.py` — `test_round_half_even_at_the_edge`, `test_wilson_interval_contains_the_exact_interval_and_is_tight`; `tests/unit/test_sci_qualification_acceptance.py` — `test_all_hard_criteria_passing_is_accepted`, `test_a_failing_hard_threshold_is_rejected`, `test_a_tiny_sample_is_never_a_pass`, `test_all_ties_leave_the_baseline_criterion_inconclusive`, `test_an_unattainable_alpha_is_insufficient_not_a_failure`, `test_a_non_significant_sign_test_fails`, `test_model_assisted_labels_never_accept_a_criterion_needing_independent_labels`, `test_one_hard_independent_criterion_blocks_acceptance_on_model_assisted_labels`, `test_a_wilson_bound_is_stricter_than_the_point_estimate`, `test_a_comparison_from_another_registration_is_refused`.
- **Purity guard:** `tests/architecture/test_sci_qualification_scope.py` (standard library, the package and the lineage canonical encoder only; no clock, randomness, I/O, `float` or `/`; module set pinned; planted controls).
- **Not covered here:** SCI-R061 (owner-authorized advisory evaluation), SCI-R063 and SCI-R064 stay `NOT_STARTED`; the AR-L09 additions stay `NOT_STARTED`.
