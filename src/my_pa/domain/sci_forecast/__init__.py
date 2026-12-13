"""Strategic Construction Intelligence (SCI-WP06 slice 1): forecast and options.

Normative text: SCI-PLAT v1.0.0 (SCI-R037 statistical forecasting and
uncertainty, SCI-R038 constrained alternative evaluation, SCI-R040 positive
opportunity and mitigation) with the v1.0.1 amendment findings SCI-SR-F005
(positive executable mechanisms) and F019, in the `mcp` feature folder
`SDCR/30-Features/Strategic Construction Intelligence/`. Design: ADR-025 and
the traceability in `docs/plans/sci/`.

Pure and standard-library only, plus read-only use of the SCI-WP04 receipt and
scenario types (`my_pa.domain.sci`) and the schedule package's one canonical
JSON encoder: no database, IO, network, clock, randomness, environment, model
call or `float`. Every result is an in-memory receipt; nothing is stored.

* `envelope`: the shared receipt envelope, basis label and refusal reasons.
* `baseline`: empirical-quantile forecast with an explicit band.
* `backtest`: rolling-origin calibration of that forecast.
* `options`: constrained option evaluation (feasible, dominated, Pareto,
  ranking, binding constraint, minimal relaxation).

Callers import the submodules; this package holds no logic.
"""
