"""Strategic Construction Intelligence (SCI-WP05) domain intelligence: design, RFI, submittal.

Slice 2 is UC02/11/12 (SCI-R029): typed design-item and relation facts
(`facts.py`), version and authority precedence (`precedence.py`), the
deterministic findings (contradiction, revision after reliance, missing
response, open hold point, design-release gap, repeated decision debt and
coverage gaps; `findings.py`) and the response / latest-decision window with
its bounded options (`window.py`). Normative text: SCI-PLAT v1.0.0 in the `mcp`
feature folder `SDCR/30-Features/Strategic Construction Intelligence/`;
design: ADR-025 and `docs/plans/sci/`.

Pure: it reuses the SCI-WP04 receipt, backplan and calendar offset
(`my_pa.domain.sci`, read only) and the schedule scenario model, and nothing
else outside the standard library. No database, IO, network, clock,
randomness, model call or `float`. It never approves a design or instructs
anyone to build. Callers import the submodules; this package holds no logic.
"""
