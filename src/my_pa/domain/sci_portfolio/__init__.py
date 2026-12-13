"""Strategic Construction Intelligence (SCI-WP06 slice 2): portfolio and workload.

Normative text: SCI-PLAT v1.0.0 (SCI-R039 portfolio ranking and exposure
synthesis, SCI-R041 personal workload and cross-project decision
coordination) with the v1.0.1 amendment finding SCI-SR-F005 (positive
executable mechanisms), in the `mcp` feature folder
`SDCR/30-Features/Strategic Construction Intelligence/`. Design: ADR-025 and
the traceability in `docs/plans/sci/`.

Pure and standard-library only, plus read-only reuse of the SCI-WP04 receipt
types (`my_pa.domain.sci.receipt`), the SCI-WP06 slice 1 envelope and `Money`
(`my_pa.domain.sci_forecast`), the SCI-WP10 severity vocabulary
(`my_pa.domain.sci_incremental.vocabulary`) and the schedule package's one
canonical JSON encoder: no database, IO, network, clock, randomness,
environment, model call or `float`. Every result is an in-memory receipt;
nothing is stored, read or served.

* `receipt`: the portfolio receipt envelope and its closed refusal reasons.
* `ranking`: portfolio ranking with typed rationale and exposure synthesis.
* `workload`: personal decision schedule, overload, relaxation and deferral
  consequences.

Callers import the submodules; this package holds no logic.
"""
