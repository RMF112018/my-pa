# SCI requirements traceability stub

Machine-friendly trace of the Strategic Construction Intelligence (SCI) identifiers, created by SCI-WP01 on 2026-12-12. Later work packages update the `Status` and `Evidence` cells in place. The identifiers and their WP mapping are fixed by the SCI-PLAT v1.0.0 work-package register and the v1.0.1 crosswalk (`REQUIREMENTS_AND_ACCEPTANCE_CROSSWALK_v1.0.1.jsonl` in the `mcp` feature folder `SDCR/30-Features/Strategic Construction Intelligence/`). The normative text stays there; it is referenced by ID and not copied here. Titles are the crosswalk's short titles.

**Status vocabulary:** `NOT_STARTED`, `IN_PROGRESS`, `IMPLEMENTED` (code merged, technical test green), `TECH_PASS` / `TECH_FAIL` / `NOT_IMPLEMENTED` (per amendment F005), `BLOCKED` (name the hold), `NOT_RUN`, and `PARTIAL` / `IMPLEMENTED_UNIT_TESTED` (code on an unmerged branch with its unit tests green; not merged, deployed or qualified). Technical status is never source readiness, route qualification, empirical utility or release; record those separately (F005, F009). A requirement is not passed by a merge or by this document.

**Evidence cell:** a commit SHA, a pytest node ID, or a feature-folder receipt path with its SHA-256. Never private content.

## Work packages

| WP | Scope | Requirements | Tests | Status |
|---|---|---|---|---|
| SCI-WP01 | Authority, native fit and integration foundation | R001–R004, R023 | T001–T004, T023 (+ shared T063, T064) | IN_PROGRESS (documents on feat/sci-wp01-native-fit; not accepted) |
| SCI-WP02 | Source coverage, temporal/identity/fact and evidence projection | R005–R014 | T005–T014 | NOT_STARTED |
| SCI-WP03 | Typed dependencies, situation lifecycle, decision/outcome review | R015–R022 | T015–T022 | NOT_STARTED |
| SCI-WP04 | Exact calculation, time/calendar, network and scenarios | R024–R027 | T024–T027 | IN_PROGRESS (first slice on `feat/sci-wp04-exact-calc`: pure receipts, planning and in-memory scenarios; see [SCI-WP04 evidence](#sci-wp04-evidence)) |
| SCI-WP05 | Domain intelligence and trajectory | R028–R036 | T028–T036 | NOT_STARTED |
| SCI-WP06 | Statistical forecast, constrained options, portfolio and workload | R037–R041 | T037–T041 | NOT_STARTED |
| SCI-WP07 | Scoped retrieval and database performance/integrity | R042–R043 | T042–T043 | NOT_STARTED |
| SCI-WP08 | Local semantic task routing and validation | R044–R046 | T044–T046 | NOT_STARTED |
| SCI-WP09 | Frontier dossiers, analytical interaction, authorized review | R047–R049 | T047–T049 | NOT_STARTED |
| SCI-WP10 | Incremental orchestration, reliability, security, budgets | R050–R055 | T050–T055 | NOT_STARTED |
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
| SCI-R010 | Current state projection | SCI-WP02 | SCI-T010 | F002 | - | NOT_STARTED | - | - |
| SCI-R011 | As-known-at projection | SCI-WP02 | SCI-T011 | F002 | - | NOT_STARTED | - | - |
| SCI-R012 | Conflict and authority | SCI-WP02 | SCI-T012 | - | - | NOT_STARTED | - | - |
| SCI-R013 | Typed facts and deduplication | SCI-WP02 | SCI-T013 | - | - | NOT_STARTED | - | - |
| SCI-R014 | Evidence lineage and citations | SCI-WP02 | SCI-T014 | F018 | - | NOT_STARTED | - | - |
| SCI-R015 | Relation and causal semantics | SCI-WP03 | SCI-T015 | F001 F018 | - | NOT_STARTED | - | - |
| SCI-R016 | Epistemic classes and promotion | SCI-WP03 | SCI-T016 | F001 | - | NOT_STARTED | - | - |
| SCI-R017 | Authority boundaries | SCI-WP03 | SCI-T017 | - | - | NOT_STARTED | - | - |
| SCI-R018 | Stable situation identity | SCI-WP03 | SCI-T018 | F003 | - | NOT_STARTED | - | - |
| SCI-R019 | Lifecycle | SCI-WP03 | SCI-T019 | - | - | NOT_STARTED | - | - |
| SCI-R020 | Revision, validity and invalidation | SCI-WP03 | SCI-T020 | F003 F004 | - | NOT_STARTED | - | - |
| SCI-R021 | Review and action | SCI-WP03 | SCI-T021 | F003 F018 | AR-L10 | NOT_STARTED | - | - |
| SCI-R022 | Outcome and feedback | SCI-WP03 | SCI-T022 | - | - | NOT_STARTED | - | - |
| SCI-R023 | Physical data design and decision | SCI-WP01 | SCI-T023 | F003 F016 | - | NOT_STARTED | - | WP01 design: ADR-025 + integration map (documents; not an executed test) |
| SCI-R024 | Reproducible exact and conditional calculation | SCI-WP04 | SCI-T024 | F012 | - | IMPLEMENTED_UNIT_TESTED | [SCI-WP04 evidence](#sci-wp04-evidence) | Receipt contract for schedule/time calculations only; money (Decimal currency) arithmetic belongs to WP05 R030 |
| SCI-R025 | Calendar-aware backward and forward planning | SCI-WP04 | SCI-T025 | F012 | AR-L09 | PARTIAL | [SCI-WP04 evidence](#sci-wp04-evidence) | Done: offsets and network backplan on the compiled calendar (partial minutes, holidays, lag and lag calendar, constraints, progress, branches, external dates, conflicts abstain); legacy business-time helper unchanged. Open: DST/UTC offsets are not modelled (local-minute axis); P6 calendar equivalence not qualified; AR-L09 proving cases not run |
| SCI-R026 | Native schedule and dependency fidelity | SCI-WP04 | SCI-T026 | F012 | - | PARTIAL | [SCI-WP04 evidence](#sci-wp04-evidence) | Done: in-memory `run_cpm` over `ScenarioContent`, cycle/dangling/external/partial graph not reportable, governing variance only against a governing baseline. Open: no read from `schedule_p6_*`/publications (no I/O in this slice), no independent P6 reference oracle, publication authority not yet derived from source records |
| SCI-R027 | Counterfactual and recovery scenarios | SCI-WP04 | SCI-T027 | F012 | - | PARTIAL | [SCI-WP04 evidence](#sci-wp04-evidence) | Done: no-action vs change-set alternatives (duration, lag, constraint, logic), finish delta, critical-path change, near-critical float, invalid or actual-altering edits refused, engine failure not reportable; no stored scenario or run. Open: resource/approval conflicts and cost tradeoffs (no capacity data; WP06 R038), uncertainty/sensitivity |
| SCI-R028 | Long-lead procurement and release (UC01) | SCI-WP05 | SCI-T028 | - | - | NOT_STARTED | - | - |
| SCI-R029 | Design, RFI, submittal and workfront intelligence (UC02/11/12) | SCI-WP05 | SCI-T029 | F001 | - | NOT_STARTED | - | - |
| SCI-R030 | Commercial/buyout/change/forecast (UC04/07) | SCI-WP05 | SCI-T030 | F008 | - | NOT_STARTED | - | - |
| SCI-R031 | Field production and workfront readiness (UC08) | SCI-WP05 | SCI-T031 | - | - | NOT_STARTED | - | - |
| SCI-R032 | Permits, utilities, inspections and external dependencies (UC13) | SCI-WP05 | SCI-T032 | - | - | NOT_STARTED | - | - |
| SCI-R033 | QA/QC, safety and sensitive release (UC14) | SCI-WP05 | SCI-T033 | - | - | NOT_STARTED | - | - |
| SCI-R034 | Commissioning, turnover and closeout (UC15) | SCI-WP05 | SCI-T034 | - | - | NOT_STARTED | - | - |
| SCI-R035 | Communications, meeting, relationship, obligation and decision intelligence (UC06/09/12) | SCI-WP05 | SCI-T035 | - | - | NOT_STARTED | - | - |
| SCI-R036 | Trajectory, change and anomaly detection | SCI-WP05 | SCI-T036 | F008 | - | NOT_STARTED | - | - |
| SCI-R037 | Statistical forecasting and uncertainty | SCI-WP06 | SCI-T037 | F005 | - | NOT_STARTED | - | - |
| SCI-R038 | Constrained optimization and strategic alternative evaluation (UC05/09/10) | SCI-WP06 | SCI-T038 | F005 | - | NOT_STARTED | - | - |
| SCI-R039 | Portfolio ranking and exposure synthesis | SCI-WP06 | SCI-T039 | - | - | NOT_STARTED | - | - |
| SCI-R040 | Positive opportunity and mitigation | SCI-WP06 | SCI-T040 | F005 F019 | - | NOT_STARTED | - | - |
| SCI-R041 | Personal workload and cross-project decision coordination | SCI-WP06 | SCI-T041 | F005 | - | NOT_STARTED | - | - |
| SCI-R042 | Scoped retrieval and evidence assembly | SCI-WP07 | SCI-T042 | F002 F016 | - | NOT_STARTED | - | - |
| SCI-R043 | Database integrity and performance | SCI-WP07 | SCI-T043 | F016 | - | NOT_STARTED | - | - |
| SCI-R044 | Function routing and local task contracts | SCI-WP08 | SCI-T044 | F007 F013 | - | NOT_STARTED | - | - |
| SCI-R045 | Candidate validation and qualification | SCI-WP08 | SCI-T045 | F007 | AR-L10 | NOT_STARTED | - | - |
| SCI-R046 | Local runtime, resource and fallback | SCI-WP08 | SCI-T046 | F007 | AR-L08 | NOT_STARTED | - | - |
| SCI-R047 | Frontier dossier and analysis contract | SCI-WP09 | SCI-T047 | - | - | NOT_STARTED | - | - |
| SCI-R048 | Client capability and disclosure | SCI-WP09 | SCI-T048 | - | - | NOT_STARTED | - | - |
| SCI-R049 | Application/MCP interface and review | SCI-WP09 | SCI-T049 | F018 | - | NOT_STARTED | - | - |
| SCI-R050 | Change-driven orchestration | SCI-WP10 | SCI-T050 | F004 | - | NOT_STARTED | - | - |
| SCI-R051 | Dependency invalidation and incremental computation | SCI-WP10 | SCI-T051 | F003 F004 | - | NOT_STARTED | - | - |
| SCI-R052 | Idempotency, concurrency and job control | SCI-WP10 | SCI-T052 | F003 F004 | AR-L08 AR-L10 | NOT_STARTED | - | - |
| SCI-R053 | Degraded mode and failure | SCI-WP10 | SCI-T053 | F010 | AR-L08 AR-L10 | NOT_STARTED | - | - |
| SCI-R054 | Security and privacy | SCI-WP10 | SCI-T054 | F010 | AR-L08 | NOT_STARTED | - | - |
| SCI-R055 | Observability, budgets and economics | SCI-WP10 | SCI-T055 | F004 F019 | AR-L10 | NOT_STARTED | - | - |
| SCI-R056 | Shared strategic surfaces | SCI-WP11 | SCI-T056 | F004 F011 F013 | - | NOT_STARTED | - | - |
| SCI-R057 | Review UX and attention | SCI-WP11 | SCI-T057 | - | - | NOT_STARTED | - | - |
| SCI-R058 | Surface integrity and usability | SCI-WP11 | SCI-T058 | F004 F011 | - | NOT_STARTED | - | - |
| SCI-R059 | Fair comparison and pre-registration | SCI-WP12 | SCI-T059 | F009 | AR-L09 | PARTIAL | [SCI-WP12 evidence](#sci-wp12-evidence) | Done: immutable digested pre-registration, post-freeze change refused, owner ordering ruling of 2026-12-13 (registration precedes every run and score; label-set digest pinned; labels-first allowed, flagged and tied to a named fixed threshold source; blind labelling), mandatory baseline and registered candidates, one frozen case set, exact paired sign test. Open: no stored registration or run (no I/O), no real method run, AR-L09 proving cases not run, no owner sign-off of any protocol |
| SCI-R060 | Leakage-safe historical and technical qualification | SCI-WP12 | SCI-T060 | F002 F009 | - | PARTIAL | [SCI-WP12 evidence](#sci-wp12-evidence) | Done: per-case leakage screen on supplied timestamps, rolling-origin folds with label embargo, partition check. Open: timestamps are caller-supplied, not derived from the WP02 as-known-at adapters; no historical replay over real sources; families answering `HISTORICAL_VERSION_UNAVAILABLE` are not yet excluded by construction |
| SCI-R061 | Owner-authorized advisory evaluation | SCI-WP12 | SCI-T061 | F009 | AR-L09 | NOT_STARTED | - | - |
| SCI-R062 | Evidence, metrics and acceptance | SCI-WP12 | SCI-T062 | F005 F009 F014 F019 | AR-L09 | PARTIAL | [SCI-WP12 evidence](#sci-wp12-evidence) | Done: exact metrics (accuracy, precision, recall, F1, coverage, mean width), Wilson bound, acceptance ledger with `insufficient_sample` never passing, closed verdict, label provenance rule, `refused` verdict when a score predates the registration, `labels_predate_registration` surfaced in the ledger. Open: no persisted ledger or evidence receipt, no F014 population or F019 economics metric, no owner acceptance; a ledger is technical evidence only |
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
| SCI-T011 | SCI-R011 | SCI-WP02 | NOT_STARTED | - |
| SCI-T012 | SCI-R012 | SCI-WP02 | NOT_STARTED | - |
| SCI-T013 | SCI-R013 | SCI-WP02 | NOT_STARTED | - |
| SCI-T014 | SCI-R014 | SCI-WP02 | NOT_STARTED | - |
| SCI-T015 | SCI-R015 | SCI-WP03 | NOT_STARTED | - |
| SCI-T016 | SCI-R016 | SCI-WP03 | NOT_STARTED | - |
| SCI-T017 | SCI-R017 | SCI-WP03 | NOT_STARTED | - |
| SCI-T018 | SCI-R018 | SCI-WP03 | NOT_STARTED | - |
| SCI-T019 | SCI-R019 | SCI-WP03 | NOT_STARTED | - |
| SCI-T020 | SCI-R020 | SCI-WP03 | NOT_STARTED | - |
| SCI-T021 | SCI-R021 | SCI-WP03 | NOT_STARTED | - |
| SCI-T022 | SCI-R022 | SCI-WP03 | NOT_STARTED | - |
| SCI-T023 | SCI-R023 | SCI-WP01 | NOT_STARTED | - |
| SCI-T024 | SCI-R024 | SCI-WP04 | IMPLEMENTED_UNIT_TESTED | [SCI-WP04 evidence](#sci-wp04-evidence) (technical unit tests only; not a qualification) |
| SCI-T025 | SCI-R025 | SCI-WP04 | PARTIAL | [SCI-WP04 evidence](#sci-wp04-evidence) (DST/timezone and P6 reference cases not run) |
| SCI-T026 | SCI-R026 | SCI-WP04 | PARTIAL | [SCI-WP04 evidence](#sci-wp04-evidence) (independent P6 reference fixtures and native publication reads not run) |
| SCI-T027 | SCI-R027 | SCI-WP04 | PARTIAL | [SCI-WP04 evidence](#sci-wp04-evidence) (resource/approval conflict and unapproved-baseline scenario cases not run) |
| SCI-T028 | SCI-R028 | SCI-WP05 | NOT_STARTED | - |
| SCI-T029 | SCI-R029 | SCI-WP05 | NOT_STARTED | - |
| SCI-T030 | SCI-R030 | SCI-WP05 | NOT_STARTED | - |
| SCI-T031 | SCI-R031 | SCI-WP05 | NOT_STARTED | - |
| SCI-T032 | SCI-R032 | SCI-WP05 | NOT_STARTED | - |
| SCI-T033 | SCI-R033 | SCI-WP05 | NOT_STARTED | - |
| SCI-T034 | SCI-R034 | SCI-WP05 | NOT_STARTED | - |
| SCI-T035 | SCI-R035 | SCI-WP05 | NOT_STARTED | - |
| SCI-T036 | SCI-R036 | SCI-WP05 | NOT_STARTED | - |
| SCI-T037 | SCI-R037 | SCI-WP06 | NOT_STARTED | - |
| SCI-T038 | SCI-R038 | SCI-WP06 | NOT_STARTED | - |
| SCI-T039 | SCI-R039 | SCI-WP06 | NOT_STARTED | - |
| SCI-T040 | SCI-R040 | SCI-WP06 | NOT_STARTED | - |
| SCI-T041 | SCI-R041 | SCI-WP06 | NOT_STARTED | - |
| SCI-T042 | SCI-R042 | SCI-WP07 | NOT_STARTED | - |
| SCI-T043 | SCI-R043 | SCI-WP07 | NOT_STARTED | - |
| SCI-T044 | SCI-R044 | SCI-WP08 | NOT_STARTED | - |
| SCI-T045 | SCI-R045 | SCI-WP08 | NOT_STARTED | - |
| SCI-T046 | SCI-R046 | SCI-WP08 | NOT_STARTED | - |
| SCI-T047 | SCI-R047 | SCI-WP09 | NOT_STARTED | - |
| SCI-T048 | SCI-R048 | SCI-WP09 | NOT_STARTED | - |
| SCI-T049 | SCI-R049 | SCI-WP09 | NOT_STARTED | - |
| SCI-T050 | SCI-R050 | SCI-WP10 | NOT_STARTED | - |
| SCI-T051 | SCI-R051 | SCI-WP10 | NOT_STARTED | - |
| SCI-T052 | SCI-R052 | SCI-WP10 | NOT_STARTED | - |
| SCI-T053 | SCI-R053 | SCI-WP10 | NOT_STARTED | - |
| SCI-T054 | SCI-R054 | SCI-WP10 | NOT_STARTED | - |
| SCI-T055 | SCI-R055 | SCI-WP10 | NOT_STARTED | - |
| SCI-T056 | SCI-R056 | SCI-WP11 | NOT_STARTED | - |
| SCI-T057 | SCI-R057 | SCI-WP11 | NOT_STARTED | - |
| SCI-T058 | SCI-R058 | SCI-WP11 | NOT_STARTED | - |
| SCI-T059 | SCI-R059 | SCI-WP12 | PARTIAL | [SCI-WP12 evidence](#sci-wp12-evidence) (synthetic unit tests only; AR-L09 proving cases not run) |
| SCI-T060 | SCI-R060 | SCI-WP12 | PARTIAL | [SCI-WP12 evidence](#sci-wp12-evidence) (synthetic unit tests only; no historical source replay) |
| SCI-T061 | SCI-R061 | SCI-WP12 | NOT_STARTED | - |
| SCI-T062 | SCI-R062 | SCI-WP12 | PARTIAL | [SCI-WP12 evidence](#sci-wp12-evidence) (synthetic unit tests only; no real evaluation, no owner acceptance) |
| SCI-T063 | SCI-R063 | SCI-WP12 | NOT_STARTED | - |
| SCI-T064 | SCI-R064 | SCI-WP12 | NOT_STARTED | - |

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

## SCI-WP12 evidence

Branch `feat/sci-wp12-qualification-slice1`, unmerged. Pure domain code in `src/my_pa/domain/sci_qualification/` (`registration.py`, `cases.py`, `exact.py`, `comparison.py`, `acceptance.py`), reusing the ADR-014 canonical JSON encoder (`my_pa.domain.lineage.canonical.canonical_json`); no migration, table, capability, grant, switch, worker step, I/O, real data or model call. Exact `Fraction` arithmetic, no `float`; oracles are hand-computed binomial sums and an independent 60-digit `Decimal` Wilson evaluation in the tests. Technical status only: no qualification, empirical utility, owner acceptance or release is claimed (F005, F009).

- **SCI-T059** (pre-registration and fair comparison): `tests/unit/test_sci_qualification_registration.py` — `test_digest_is_a_stable_sha256_over_canonical_json`, `test_reordering_gives_an_identical_digest`, `test_equal_values_written_differently_give_an_identical_digest`, `test_any_change_after_freeze_changes_the_digest`, `test_a_registration_is_immutable`, `test_a_malformed_protocol_is_refused`, `test_parts_refuse_inexact_or_out_of_range_values`; `tests/unit/test_sci_qualification_comparison.py` — `test_a_run_against_the_old_digest_is_refused_after_a_post_freeze_change`, `test_a_missing_baseline_is_refused`, `test_a_registered_candidate_cannot_be_dropped`, `test_method_identity_must_match_the_registration`, `test_methods_that_saw_different_case_sets_are_refused`, `test_the_comparison_does_not_depend_on_run_or_prediction_order`, `test_a_run_scored_before_the_registration_is_refused`, `test_a_run_instant_must_be_timezone_aware`, `test_a_run_at_or_after_the_freeze_is_allowed_and_the_earliest_is_recorded`, `test_labels_after_the_registration_need_no_threshold_source`, `test_labels_that_predate_the_registration_are_allowed_and_flagged`, `test_labels_that_predate_the_registration_need_a_named_fixed_threshold_source`, `test_thresholds_derived_from_the_labels_are_refused`, `test_labels_that_predate_an_unpinned_registration_are_refused`, `test_a_label_change_after_the_registration_voids_it`, `test_a_labeller_who_saw_candidate_outputs_cannot_supply_independent_labels`; `test_sci_qualification_registration.py` — `test_a_changed_label_set_or_threshold_source_changes_a_pinned_digest`; `tests/unit/test_sci_qualification_exact.py` — `test_sign_test_is_the_exact_binomial_tail`, `test_sign_test_two_sided_uses_the_smaller_tail`, `test_sign_test_balanced_and_all_ties`.
- **SCI-T060** (leakage-safe splits, F002): `tests/unit/test_sci_qualification_cases.py` — `test_evidence_known_after_the_cutoff_is_a_future_evidence_leak`, `test_label_evidence_used_as_input_is_refused_even_when_known_in_time`, `test_an_outcome_already_known_at_the_cutoff_is_refused`, `test_a_duplicated_case_id_refuses_both_copies`, `test_a_frozen_case_set_refuses_leaky_cases`, `test_rolling_origin_folds_embargo_labels_not_yet_known`, `test_rolling_origin_folds_are_order_independent_and_leakage_safe`, `test_check_partitions_refuses_a_case_in_both_train_and_test`, `test_check_partitions_refuses_a_case_in_calibration_and_test`, `test_check_partitions_refuses_a_training_label_from_after_the_test_cutoff`.
- **SCI-T062** (metrics and acceptance): `tests/unit/test_sci_qualification_comparison.py` — `test_exact_categorical_metrics_and_paired_sign_test`, `test_interval_coverage_and_mean_width_are_exact`, `test_interval_bounds_at_the_actual_are_covered_and_inverted_bounds_refused`; `tests/unit/test_sci_qualification_exact.py` — `test_round_half_even_at_the_edge`, `test_wilson_interval_contains_the_exact_interval_and_is_tight`; `tests/unit/test_sci_qualification_acceptance.py` — `test_all_hard_criteria_passing_is_accepted`, `test_a_failing_hard_threshold_is_rejected`, `test_a_tiny_sample_is_never_a_pass`, `test_all_ties_leave_the_baseline_criterion_inconclusive`, `test_an_unattainable_alpha_is_insufficient_not_a_failure`, `test_a_non_significant_sign_test_fails`, `test_model_assisted_labels_never_accept_a_criterion_needing_independent_labels`, `test_one_hard_independent_criterion_blocks_acceptance_on_model_assisted_labels`, `test_a_wilson_bound_is_stricter_than_the_point_estimate`, `test_a_comparison_from_another_registration_is_refused`, `test_labels_that_predate_the_registration_are_surfaced_in_the_ledger`, `test_a_score_that_predates_the_registration_refuses_an_outcome`, `test_a_ledger_refuses_a_comparison_over_another_label_set`, `test_a_ledger_refuses_labels_first_without_a_fixed_threshold_source`.
- **Ordering (owner ruling, relayed 2026-12-13T09:15Z; replaces the interim rule that refused any label determined before the freeze):** pre-registration must precede any candidate run or scoring against the cases, not label determination. Implemented in `registration.py`, `comparison.py` and `acceptance.py`: (1) each `MethodRun` carries an aware `run_at`; `compare_methods` refuses `score_predates_registration` for a run strictly before `frozen_at` (a run at exactly `frozen_at` is allowed) and the ledger re-checks the earliest run, giving verdict `refused`; (2) the registration carries `label_set_digest` (the `FrozenCaseSet.digest`) in its digested document, and any other case set is refused with `label_set_changed` (a new registration with the new digest is required); a registration frozen before the labels existed leaves it `null`, and a label that predates such an unpinned registration is refused with `label_set_unregistered`; (3) `labels_predate_registration` is computed from the cases (any `label_determined_at` strictly before `frozen_at`), carried on the comparison and the ledger and named in the ledger reasons; (4) when it is true the registration must name a `threshold_source` (`spec`, `prior_registered_protocol`, `external_standard` or `owner_decision`, with a reference such as `spec:SCI-v1.0.1`), refused otherwise with `threshold_source_required`; `derived_from_labels` is refused whenever named (`threshold_source_derived_from_labels`); (5) `LabelSource.labeller_saw_candidate_outputs` is mandatory, a source whose labeller saw candidate outputs cannot be `independent` (`labeller_not_blind` at construction), and the comparison refuses `labeller_not_blind` when such a source meets a case set that claims independent labels. Unchanged: model-assisted labels never yield `accepted` for a criterion that requires independent labels. Registration `schema_version` is now 2.
- **Purity guard:** `tests/architecture/test_sci_qualification_scope.py` (standard library, the package and the lineage canonical encoder only; no clock, randomness, I/O, `float` or `/`; module set pinned; planted controls).
- **Not covered here:** SCI-R061 (owner-authorized advisory evaluation), SCI-R063 and SCI-R064 stay `NOT_STARTED`; the AR-L09 additions stay `NOT_STARTED`.
