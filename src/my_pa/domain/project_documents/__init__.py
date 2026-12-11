"""Project Document Intelligence (PDI): the publication contract and the inventory rules.

`contract` is PDI-PUB v1.0.0 as the native consumer reads it: the registry,
current pointer and envelope shapes, the deterministic publication identity,
the exact INDEX and ENRICHMENT TSV headers, the per-library inventory checks and
the normative enrichment categories, and the CONTENT envelope and object names.
`content` is the CONTENT contract (WP-PDI-2): object identity, bounded gzip,
delta rows, metadata, passages, classification, the delta fold and the chain
walk. `inventory` holds the presence states and the deterministic generation
diff. Pure domain: nothing here reads a file,
persists, mints an identifier or reads a clock.
"""
