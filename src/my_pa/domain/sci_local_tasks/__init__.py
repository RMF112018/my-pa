"""Strategic Construction Intelligence (SCI-WP08 slice 1): local task contracts and validators.

Pure value types and decision functions for the local semantic tasks SCI may
route to the owner's local model (SCI-R044 to R046, amendment SCI-SR-F007 and
F013). Nothing here calls, selects or qualifies a model or a route: SCI consumes
LMO routes only (`docs/plans/sci/SCI-WP01-integration-map.md`, row SCI-WP08),
and no SCI role is qualified on one. No table, service, switch, I/O or
inference exists.

Modules:

* `vocabulary`: closed tokens (task kinds, field classification, rejection and
  refusal reasons, the authority-claim keys), bounds and the fail-closed parser;
* `contracts`: the source-free task contract (input schema of opaque handles and
  classified bounded text, closed output schema, prompt template identity,
  routing hint) and its canonical digest;
* `registry`: the closed set of registered contracts and `contract_for`;
* `envelope`: the order-independent task input document and digest;
* `validator`: candidate validation, stamping accepted output `candidate`;
* `qualification`: validator-level counts for later scoring (SCI-WP12).

Standard library only, plus the reused ADR-014 canonical JSON
(`my_pa.domain.lineage.canonical`) and the SCI question-family tokens
(`my_pa.domain.sci_situations.vocabulary`). No database, IO, clock,
randomness, environment, `float` or inference client. Callers import the
submodules.
"""
