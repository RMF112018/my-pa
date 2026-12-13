"""Strategic Construction Intelligence qualification protocol (SCI-WP12, slice 1).

Normative text: SCI-PLAT v1.0.0 SCI-R059 (fair comparison and
pre-registration), SCI-R060 (leakage-safe historical and technical
qualification) and SCI-R062 (evidence, metrics and acceptance), with the
v1.0.1 amendment findings SCI-SR-F002 (point-in-time, leakage), F005, F009,
F014 and F019, in the `mcp` feature folder `SDCR/30-Features/Strategic
Construction Intelligence/`. Design: ADR-025 and `docs/plans/sci/`.

Modules:

* `registration`: the immutable, canonically encoded pre-registration and
  its digest.
* `cases`: labeled cases, the leakage screen (F002) and the rolling-origin
  split builder.
* `exact`: exact rational arithmetic (half-even rounding at the edge, the
  exact binomial sign test, the Wilson score interval without `float`).
* `comparison`: the fair comparison of registered methods on one frozen case
  set, baseline mandatory.
* `acceptance`: the acceptance ledger evaluator.

Pure and standard-library only, plus the lineage canonical JSON encoder
(ADR-014 decision 6) it reuses: no database, IO, network, clock, randomness,
environment, model call or `float`. Nothing here reads real data, writes a
record or qualifies anything by itself: a ledger is technical evidence about
synthetic or supplied inputs, never source readiness or release (F005, F009).
Callers import the submodules; this package holds no logic.
"""
