# `files.publication.*` v1: the WP1 contract package

**Status: specified, not served.** No capability, route, grant, table or setting exists for these names. The feature is off because nothing registers it. The 17 single-file `files.*` operations are unchanged, and the tests compare their MCP definitions with the baseline.

Sources, later ones controlling: CAPABILITY_SPEC R01, then R02, R03 and R04.

| File | Holds |
|---|---|
| `schemas.json` | JSON Schema 2020-12 for every request, response and the error |
| `contract.json` | Limits with source and rationale, precedence, transitions, errors, strategies, mode and transport matrix |
| `vectors.json` | 242 golden cases, each mapped to AC-01, 02, 03, 11 or 12 |
| `client.ts` | Independent TypeScript client: inventory, digest, key window, settlement, staging ledger |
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
- An issuance is `(publication, item, issuance_id)`, and its fingerprint is compared inside that scope only. Two items, or two publications, may use one id independently. One item reusing an id with other fields is `INTENT_CONFLICT`. The token appears only with `ISSUED`; the schema refuses it anywhere else.

## Canonical digest

RFC 8785 UTF-8 JSON of `{destination_root, entries, schema_version, workspace_id}`, with the entries in ASCII byte order of `item_id`; SHA-256, lower hex. Names are refused, never normalized: they must be NFC, use code points assigned in the server's Unicode version, and carry no trailing slash. A client with a newer Unicode table may accept a name that the server refuses. The digest cannot differ, because nothing is rewritten.

Schema and code split the validation. The schema refuses shape faults. Paths, duplicates, collisions, totals and manifest size need code, and those vectors are marked `"schema": "valid"`.

## Choices, with the coordinator's decisions

The WP1 coordinator review adopted 1 to 5. `contract.json` gives each a rationale.

1. **Manifest bound 258,048 bytes (252 KiB), not the 256 KiB R01 proposed.** A valid 256 KiB manifest of two-byte characters is over the transport cap once escaped, so the caller would get an unnamed refusal. The whole encoded request has its own limit, `MAX_REQUEST_BYTES` (762,288). No valid manifest can reach that one: three encoded bytes for one canonical byte is the worst case, and at least 4,096 bytes stay free. The tests drive both limits at one byte under, on and over, the second through the MCP SDK's own middleware with JSON whitespace as filler.
2. **`manifest_sha256` is required on stage.** A mismatch is `intent_conflict` for the whole call, before any item is looked at.
3. **Item state `refused` means a definitive refusal before any visible change,** and carries its reason. An effect that cannot be proven either way is `indeterminate`, or `applied_unverified` with `INSTALLED_VERSION_UNVERIFIED`; both make the publication `PARTIAL`.
4. **All approvals expiring with nothing visible is `FAILED`,** each item `expired` with `approval_expired`. `EXPIRED` is the publication's own expiry. A created parent or an applied sibling makes either one `PARTIAL`, and an undecided sibling keeps it open.
5. **At most 64 fresh ticket generations per item,** then `ROTATION_LIMIT`. The 64th ticket and its offset stay usable, and a replay is not counted. If that ticket expires, send the item as inline text if it fits, or cancel and begin again under a new request key.
6. **Status pages hold parent rows, then item rows,** under one page size and one filter.
7. **`status_scope: "creator"`** reports the creator-only limit R03 asks begin to state. Nothing else about observers is present.

R01's 64 KiB stage metadata bound is kept but cannot be reached: 32 bounded items encode to at most 6,240 bytes.

## Replacement strategy (R04, and the coordinator's R02 decision)

**No publication replaces an existing path today.** A replace carries `preserve_by_link_v1` and a create `create_exclusive_v1`, in the item intent, the pending change's digest-bound arguments, the job, the journal and the store call. A missing, unknown or mismatched value is refused as `UNSUPPORTED_REPLACEMENT_STRATEGY`, and so is every well-formed replace.

Why: putting another writer's bytes back after an exchange is not preservation. Its version token has changed, and for a moment readers saw other bytes. Refusing that needs a mount where every other writer is excluded by something enforceable, not by a lock only this product takes. No mount in the evidence has that. A filesystem name, a passing link probe or an available swap call does not show it.

- **Where it is refused.** At begin, before anything is reserved; at each attempt; by the operator before it copies; and by the store before it resolves the target. All four use one rule (`PublicationBinding.require`), and the store has no call that exchanges names. No setting or stored value changes the answer.
- **What is left alone.** The path, the object, its bytes and its version token. No version or history row is credited.
- **Order.** The strategy is judged before the target's version, so a replace of a changed file is this refusal, not `version_conflict`.
- **Support is reported separately.** `publication_support` answers for exclusive create (yes, no, or unknown on a read-only mount) and for conditional replacement (no).
- **Origin.** Whether a staged object belongs to a publication is part of its name in staging. A publication object without its binding, or a binding on a single-file object, is refused. Records from before this rule carry neither and behave as they did.
- **Create.** Exclusive link, or exclusive rename. A mount with neither is refused.
- **Receipt.** The version is read from the attempt's own open object while the full path still leads to it. Otherwise there is no version, only `INSTALLED_VERSION_UNVERIFIED`.

Single-file replacements are unchanged, including the displacing fallback on volumes without hard links.

## The ledger (WP2)

`application/file_publication.py` keeps these rules in PostgreSQL (seven `knowledge.file_publication*` tables, revision and parent provisional until the integrator assigns them). `tests/database/test_file_publications.py` replays the transition vectors against it, except the three `tr-status-*` paging ones, which are the transport's. Nothing composes the service, and its limits admit nothing by default.

- **Rows are kept.** Nothing deletes one. After 30 days a settled key answers `expired_intent` by its time, so no purge can revive it.
- **No token.** The ledger says a ticket is due; it never has one to store or repeat.
- **A row is not proof of an install.** `verified` needs an observed version, length and digest. A lost observation is `applied_unverified`, and a dead worker's attempt is `indeterminate` unless the staged object is provably untouched.
- **Space.** Stage, install, old content, directories and approval requests are held from begin and end once: transferred, released after the staged bytes are gone, or retained with an unknown outcome.
- **One disk, one budget.** Unmapped areas share one pool. More than one pool needs, for each, the size of the volume it is alone on. Under the admission lock every workspace is then observed, and a shared device, another volume or two volumes of one size refuse all admission (`admissions_paused`). A hold whose workspace or kind has moved counts in every pool until it ends. Thin volumes or disk images over one disk look separate to a filesystem; keep them in one pool.
- **An end ends directories too.** A cancel or an expiry settles every `waiting_parent` or `pending` directory as `cancelled` with the header and its outbox row. Directories have no `expired`; the header says why.
- **Configuration inputs, not measurements:** every number in `PublicationLimits`, each pool's budget and headroom, and which areas are on separate volumes.

## What the vectors do not show

They show that the schemas, tables and two implementations agree. They do not show authorization, storage, concurrency, quota, placement, tickets on the wire, or recovery. The WP2 tests show the ledger half of quota, concurrency and recovery; the rest needs WP3 to WP6.
