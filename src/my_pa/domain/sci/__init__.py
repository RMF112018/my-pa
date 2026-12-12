"""Strategic Construction Intelligence (SCI-WP04): exact calculation services.

Normative text: SCI-PLAT v1.0.0 `SCI_DOMAIN_ANALYTICS_CONTRACTS_v1.0.0.md`
sections 1-2 (SCI-R024 to SCI-R027) with the v1.0.1 amendment finding
SCI-SR-F012, in the `mcp` feature folder `SDCR/30-Features/Strategic
Construction Intelligence/`. Design: ADR-025 (SCI native fit, proposed by
SCI-WP01) and the traceability in `docs/plans/sci/`.

Pure and standard-library only, plus the schedule scenario domain it reuses
(`CompiledCalendar` and `run_cpm`, unchanged): no database, IO, network,
clock, randomness, environment, model call or `float`. Nothing here writes a
scenario, a CPM run or any record; every result is an in-memory receipt.
Callers import the submodules; this package holds no logic.
"""
