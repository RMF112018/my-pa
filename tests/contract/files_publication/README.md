# `files.publication.*` v1: the WP1 contract package

**Status: specified, not served.** No capability, route, grant, table or setting exists for these names. The feature is off because nothing registers it. The 17 single-file `files.*` operations are unchanged, and the tests compare their MCP definitions with the baseline.

Sources, later ones controlling: CAPABILITY_SPEC R01, then R02, R03 and R04.

| File | Holds |
|---|---|
| `schemas.json` | JSON Schema 2020-12 for every request, response and the error |
| `contract.json` | Limits with source and rationale, precedence, transitions, errors, strategies, mode and transport matrix |
| `vectors.json` | 212 golden cases, each mapped to AC-01, 02, 03, 11 or 12 |
| `client.ts` | Independent TypeScript client: inventory, digest, key window, settlement |
| `model.py` | In-memory reference of the state tables, for the transition vectors |
| `build_contract.py`, `build_vectors.py` | Write the JSON; the vector digests come from `client.ts` |

```
PYTHONPATH=src python -m pytest tests/contract/test_files_publication_contract.py
PYTHONPATH=src:. python -m tests.contract.files_publication.build_contract --check
```

The Python reference for the inventory, keys and settlement is `my_pa.domain.files.publication`.

## Requests

- **begin** `{workspace_id, destination_root, schema_version: 1, request_key, entries[]}`. An entry is `{item_id, relative_path, byte_length, sha256, intent}`, with `expected_version` for a replace only. On a create that member is refused, `null` included.
- **stage** `{publication_id, manifest_sha256, items[]}`. An item is `{item_id, issuance_id, expected_generation}` with either `text` or `request_ticket: true` (and an optional `ttl_seconds`).
- **finalize** `{publication_id, manifest_sha256}`; **cancel** `{publication_id}`; **status** `{publication_id, cursor?, page_size?, states?}`.

Every unknown member is refused before anything is reserved.

## Identity and replay

- A publication is one `(principal, client, workspace, request_key)`. The same key with the same digest replays it; another digest is `intent_conflict`. Another client's identical key is another record.
- A key is `fpk1_<Unix seconds>_<128 random bits>`. After authorization the retained record is looked up first, so a replay works past the 24 hours. Only then is the stamp judged: more than 300 s ahead is `request_key_in_future`, more than 24 h old is `expired_intent`.
- Retention is 30 days from settlement. A record past it counts as purged whether or not a sweep ran, so the answer does not depend on garbage collection. No separate tombstone is needed after the purge: the key is then always older than 24 h.
- An issuance is `(publication, item, issuance_id)`. The token appears only with `ISSUED`; the schema refuses it anywhere else.

## Canonical digest

RFC 8785 UTF-8 JSON of `{destination_root, entries, schema_version, workspace_id}`, with the entries in ASCII byte order of `item_id`; SHA-256, lower hex. Names are refused, never normalized: they must be NFC, use code points assigned in the server's Unicode version, and carry no trailing slash. A client with a newer Unicode table may accept a name that the server refuses. The digest cannot differ, because nothing is rewritten.

Schema and code split the validation. The schema refuses shape faults. Paths, duplicates, collisions, totals and manifest size need code, and those vectors are marked `"schema": "valid"`.

## Choices made here

`contract.json` gives each a rationale. These need a reviewer's eye:

1. **Manifest bound 252 KiB, not the 256 KiB R01 proposed.** A valid 256 KiB manifest of two-byte characters is over the transport cap once escaped, so the caller would get an unnamed refusal.
2. **`manifest_sha256` added to stage.** R02 wants item intent in a stage request; the digest binds it without repeating each entry.
3. **Item state `refused` added.** R01 has no terminal state for a refusal that is neither a conflict nor a denial, and R04 needs one.
4. **All approvals expiring is `FAILED`, not `EXPIRED`.** R02 keeps `EXPIRED` for the publication's own expiry.
5. **At most 64 ticket generations per item**, answered `ROTATION_LIMIT`, to bound the ledger.
6. **Status pages hold parent rows, then item rows,** under one page size and one filter.
7. **`status_scope: "creator"`** reports the creator-only limit R03 asks begin to state. Nothing else about observers is present.

R01's 64 KiB stage metadata bound is kept but cannot be reached: 32 bounded items encode to at most 6,240 bytes.

## Replacement strategy (R04)

A replace carries `preserve_by_link_v1` and a create `create_exclusive_v1`, in the item intent, the pending change's digest-bound arguments, the job, the journal and the store call. A missing, unknown or mismatched value is refused as `UNSUPPORTED_REPLACEMENT_STRATEGY` before the target is touched. The store refuses at the preimage link itself, so a passing preflight never relaxes it.

## What the vectors do not show

They show that the schemas, tables and two implementations agree. They do not show authorization, storage, concurrency, quota, placement, tickets on the wire, or recovery. Those need WP2 to WP6.
