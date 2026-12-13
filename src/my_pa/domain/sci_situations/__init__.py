"""Strategic Construction Intelligence (SCI-WP03 slice 1): situation ledger domain.

Pure value types and decision functions for the derived SCI situation ledger
that ADR-025 decision 4 specifies (`sci_situation_roots`,
`sci_situation_revisions`, `sci_situation_dispositions`). Nothing here is
migrated, stored, served or wired: no table, service, switch or model call
exists yet. Normative text: SCI-PLAT v1.0.0 (SCI-R018 to SCI-R022) with the
v1.0.1 amendment findings SCI-SR-F003 and F004, in the `mcp` feature folder
`SDCR/30-Features/Strategic Construction Intelligence/`. Design:
`docs/decisions/ADR-025-sci-native-fit.md` decisions 1, 3, 4, 5 and 6.

Modules:

* `vocabulary`: the closed tokens, bounds and the fail-closed parser;
* `identity`: the stable situation identity document and digest (decision 1);
* `fence`: the input-fence document, digest and compare (decision 6);
* `idempotency`: same-key replay and conflict (decision 5, ADR-015 decision 11);
* `revision`: the revision action state machine (decision 4);
* `disposition`: reviewed intent, expected revision and case sequence (decisions 3-5).

Standard library only, plus the reused ADR-014 canonical JSON and request
digest (`my_pa.domain.lineage.canonical`), the opaque identifier validator
(`my_pa.domain.common.identifiers`) and the Knowledge review authority
vocabulary (`my_pa.domain.knowledge_assertion.vocabulary`). No database, IO,
clock, randomness, environment or `float`. Callers import the submodules.
"""
