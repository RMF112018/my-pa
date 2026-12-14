"""Strategic Construction Intelligence (SCI-WP07) scoped retrieval and evidence assembly.

Slice 1 is SCI-R042: strictly parsed retrieval candidates, relationship edges
and queries (`facts.py`); scope, authorization, availability, version and
as-of admission applied before any ranking (`scope.py`); deterministic lane
ranking, exact reciprocal-rank fusion and bounded relationship expansion over
admitted candidates only (`rank.py`); the bounded evidence package with
provenance, digests and named abstention (`package.py`); and exact benchmark
calculators over frozen labeled cases (`metrics.py`). Normative text: SCI-PLAT
v1.0.0 in the `mcp` feature folder `SDCR/30-Features/Strategic Construction
Intelligence/`; design: ADR-025 and `docs/plans/sci/`.

Pure: it reuses only the schedule scenario instant axis and the schedule
canonical JSON encoder, and nothing else outside the standard library. No
database, IO, network, clock, randomness, embedding, ANN index, model call or
`float`. Candidates are produced by callers from the existing retrieval lanes;
this package never retrieves, embeds or re-embeds anything. Callers import the
submodules; this package holds no logic.
"""
