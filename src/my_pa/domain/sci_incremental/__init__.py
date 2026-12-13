"""Strategic Construction Intelligence (SCI-WP10 slice 1): incremental invalidation domain.

Pure value types and decision functions for the change-driven SCI pass that
ADR-025 decision 10 places on the cycles plane (one default-off `IntervalStep`
reading the `record_events` watermark). Nothing here is wired: no worker step,
switch, table, migration, service or model call exists. Normative text:
SCI-PLAT v1.0.0 (SCI-R050 to SCI-R055) in the `mcp` feature folder
`SDCR/30-Features/Strategic Construction Intelligence/`. Design:
`docs/decisions/ADR-025-sci-native-fit.md` decisions 6 and 10.

Modules:

* `vocabulary`: closed tokens (severity, dependency basis, reasons) and bounds;
* `events`: change events since a watermark and the fail-closed parser;
* `invalidation`: direct and transitive staleness, cycle and depth refusal;
* `planner`: the per-pass refresh budget with aging (no starvation);
* `watermark`: the advance rule (never past an unaccounted event).

Standard library only, plus the SCI situation domain
(`my_pa.domain.sci_situations`: fence, revision records, vocabulary). No
database, IO, clock, randomness, environment or `float`. Callers import the
submodules.
"""
