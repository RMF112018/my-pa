"""Strategic Construction Intelligence (SCI-WP02): source-family temporal contracts.

Design: ADR-025 decision 7 ("as-known-at and point-in-time") and the SCI-WP02
first slice in `docs/plans/sci/SCI-WP01-integration-map.md`. Normative text:
SCI-R010 and SCI-R011 with the v1.0.1 amendment finding SCI-SR-F002, in the
`mcp` feature folder `SDCR/30-Features/Strategic Construction Intelligence/`.

* `capabilities.py`: per source family, its current-state read and its
  point-in-time support, declared separately. A family with no implemented
  historical adapter answers `HISTORICAL_VERSION_UNAVAILABLE`.
* `asknown.py`: the pure as-known-at selection for one project-report
  snapshot: the derivation chain member by `derived_at`, the binding revision
  by `recorded_at`, availability from first-seen time, censored when unknown.

Pure and standard-library only (plus domain vocabularies): no database, IO,
network, clock, environment, model call or `float`. Kept apart from
`my_pa.domain.sci` (SCI-WP04's calculation package) so neither package's
module-set guard has to know about the other.
"""
