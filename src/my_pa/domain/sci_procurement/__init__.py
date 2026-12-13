"""Strategic Construction Intelligence (SCI-WP05) domain intelligence: long-lead procurement.

Slice 1 is UC01 (SCI-R028): typed facts for one long-lead item
(`facts.py`), its latest responsible release, float and classification
(`release.py`), and the typed consequence of a release slip
(`consequence.py`). Normative text: SCI-PLAT v1.0.0 in the `mcp` feature
folder `SDCR/30-Features/Strategic Construction Intelligence/`; design:
ADR-025 and `docs/plans/sci/`.

Pure: it reuses the SCI-WP04 receipt and backplan (`my_pa.domain.sci`, read
only) and the schedule scenario model, and nothing else outside the standard
library. No database, IO, network, clock, randomness, model call or `float`.
Callers import the submodules; this package holds no logic.
"""
