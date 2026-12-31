# Project Document Intelligence admission (WP-PDI-1)

**UNEXECUTED / OPERATOR-GATED.** Nothing here has been run against the canonical
database or the NAS. Applying migration `02b6d8252972`, registering a project and
turning the step on are operator steps; this document authorizes none of them.

## 1. What it does

The producer publishes immutable INDEX and ENRICHMENT generations (PDI-PUB
v1.0.0) into the `mcp` files workspace under a registered project root, then
commits one small current pointer per kind (`<KIND>/CURRENT/publication.json`).
With `MY_PA_PDI_ADMISSION_ENABLED=true`, every `MY_PA_PDI_ADMISSION_POLL_SECONDS`
the `cycles` plane runs one bounded, **model-free** pass. For each enabled
(registration, kind) unit, INDEX first, the pass:

* `stat`s the pointer. If no pointer exists, the unit is `not_published`, which is
  never a deletion. If the pointer's version and publication are the ones already
  admitted, the unit is a no-op and reads nothing.
* needs two polls that see the same pointer size and version token. A unit whose
  last failure was on this same pointer version (an internal error included)
  waits out its exponential backoff. A new pointer version is attempted at once.
  A pointer that is a symlink or under one is `pointer_unsafe`; one over 64 KiB is
  `pointer_too_large`.
* reads the root registry, the pointer, the envelope, the generation's registry
  copy and every artifact. Each read is version-pinned, size-bounded and hashed
  outside the database, and the contract's checks are applied in full. An
  artifact whose length differs from its envelope is `artifact_corrupt` before it
  is read, and one unit reads at most 512 MiB in all (`publication_too_large`).
  A field longer than the catalog stores is `field_too_long`; a NUL is
  `invalid_field`.
* handles a missing dependency (an empty database). An ENRICHMENT names its exact
  INDEX dependency. If that INDEX is not yet admitted, it is validated and admitted
  `dependency_only`: it moves no head, no presence and no projection.
* promotes in one transaction:
  * the head is moved by compare-and-swap;
  * a generation older than the active one is refused;
  * the pointer is rechecked just before the flip;
  * item presence moves;
  * the active ENRICHMENT is re-joined against the active INDEX;
  * the current projection is rebuilt.

  After commit, the pointer is `stat`ed again. If it moved, the unit is recorded
  `pending_reason = pointer_advanced`.

Tables live in schema `knowledge`:

* `project_document_registrations`
* `project_document_kind_states`
* `project_document_admissions`
* `project_document_heads`
* `project_document_observations`
* `project_document_items`
* `project_document_enrichment_rows`
* `project_document_current`

Only `current_content` and `current_path_fallback` enrichment rows reach
`project_document_current`. WP-PDI-1 exposes no MCP capability: WP-PDI-3 does that.

## 2. Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `MY_PA_PDI_ADMISSION_ENABLED` | `false` | the step's switch; needs no model |
| `MY_PA_PDI_ADMISSION_POLL_SECONDS` | `900` | poll interval (60..86400); also the backoff base |
| `MY_PA_PDI_ADMISSION_MAX_UNITS` | `20` | (project, kind) units per pass |
| `MY_PA_PDI_ADMISSION_MAX_ARTIFACT_BYTES` | `134217728` | the largest single artifact read |
| `MY_PA_PDI_ADMISSION_MAX_UNIT_BYTES` | `536870912` | bytes one unit reads per pass (1 MiB..8 GiB); a CONTENT chain over it is admitted as its oldest prefix that fits |
| `MY_PA_PDI_ADMISSION_MAX_PASSAGE_ROWS` | `1000000` | passages one CONTENT object may hold (1..1000000, the table ceiling); the writer refuses a larger object before building it (`item_failed_contract_content_too_large`) |
| `MY_PA_PDI_ADMISSION_MAX_DECOMPRESSED_BYTES` | `536870912` | bytes one object's passages may decompress to (1 MiB..1 GiB). Admission parses an object streamed but holds its passages, about 1.3x this, with the rest of its unit inside the cycle scheduler's 3 GiB; at the default artifact cap a real document compresses about 4x, so 512 MiB is the most a 128 MiB artifact carries. The writer refuses past it as above |
| `MY_PA_PDI_ADMISSION_MAX_CHAIN_DEPTH` | `1024` | unadmitted CONTENT generations one chain walk resolves (1..100000) |
| `MY_PA_PDI_ADMISSION_CONTENT_GENERATIONS_PER_PASS` | `16` | CONTENT generations one pass admits (1..1000); a longer pending chain converges over several passes (`content_advanced`) |

The step uses the same files workspace settings as the other cycles steps. A
misconfigured root disables only this step and logs `pdi_admission.disabled`.

## 3. Operator CLI

```text
PYTHONPATH=src python -m my_pa.bootstrap.project_documents register \
    --project-id prj_... --root <project root>/DOCUMENT_INTELLIGENCE --expected-database my_pa
PYTHONPATH=src python -m my_pa.bootstrap.project_documents enable  --project-id prj_... --kind index --expected-database my_pa
PYTHONPATH=src python -m my_pa.bootstrap.project_documents enable  --project-id prj_... --kind enrichment --expected-database my_pa
PYTHONPATH=src python -m my_pa.bootstrap.project_documents run     --expected-database my_pa
PYTHONPATH=src python -m my_pa.bootstrap.project_documents status  --project-id prj_...
PYTHONPATH=src python -m my_pa.bootstrap.project_documents retry   --project-id prj_... --kind enrichment --expected-database my_pa
PYTHONPATH=src python -m my_pa.bootstrap.project_documents disable --project-id prj_... --kind enrichment --expected-database my_pa
```

* `register` refuses with `not_found` (not the operator's project) or
  `invalid_root`. It also refuses `registry_project_mismatch` or
  `registry_root_mismatch` when the registry names another project or root.
* After a producer registry revision, admission fails with `registry_changed`.
  Re-run `register` to accept the new registry.
* `run` prints counts only. It refuses `lock_held` while the cycle step holds the
  lock.
* Every write refuses `target_mismatch` unless `--expected-database` names the
  configured database.

## 4. Enable

1. Apply migration `02b6d8252972`. It is additive only.
2. Stage or confirm the producer's publication under the project root in the
   `mcp` workspace.
3. `register`, then `enable` both kinds.
4. Run `run` twice, a poll interval apart. The first run is the stability
   observation; the second admits.
5. Check that `status` shows both kinds `ready`.
6. Set `MY_PA_PDI_ADMISSION_ENABLED=true` on the cycle scheduler and recreate it.

## 5. Rollback

* To stop polling, set `MY_PA_PDI_ADMISSION_ENABLED=false` and recreate the
  scheduler. To stop one kind, run `disable`.
* Admissions are append-only. A bad generation is replaced by the producer
  committing a newer pointer. There is no operator rollback path. A pointer
  naming a generation older than the active one is history only (PDI-PUB
  section 9): that generation is stored `dependency_only`, no head moves, and
  `status` reports the kind `superseded` until the producer commits a new
  pointer version. Nothing is retried or re-read for that pointer version.
* Migration downgrade refuses (`restrict_violation`) while any registration
  exists. Deleting the registrations is an explicit operator decision that
  discards the catalog.

## 6. Reads (WP-PDI-3)

**UNEXECUTED / OPERATOR-GATED.** Migration `f7c3a9d1e2b4` (on `b6f5f28938dd`)
admits the eight names and the purpose to the audit vocabulary and adds the GIN
index `project_document_content_passages_search`. Applying it, and granting
`chatllm-data-v35`, are operator steps.

Eight read-only, scopeless, `private_local` capabilities, all under the one
purpose `project_documents_read` (a narrower purpose than any existing one: the
reads disclose captured source passages and producer model summaries that no
other purpose covers, and `project_reports_read` is the precedent for a
plane-own read purpose). No switch: with nothing registered every read answers
`not_found`. The Principal is the session's; `project_id` is resolved natively
(owned **and** registered, else `not_found`, identical for another Principal's
project and an unknown one). `drive_id` and `item_id` are opaque Graph ids,
compared only by equality inside the caller's project.

| Capability | Answers | Bounds |
|---|---|---|
| `project_documents.search` | Ranked current items by name, path and enrichment (works for unenriched files) | `limit` 25, max 50 |
| `project_documents.read` | One item: current metadata, enrichment, variants, named passages, optional history, mirror availability | `locators` max 20, `excerpt_chars` 80..1200, history max 20 |
| `project_documents.content_search` | Lexical passage hits with exact excerpts and locators | `limit` 10, max 30, `excerpt_chars` 80..1200 |
| `project_documents.family` | Families of a family id or an item: candidate/verified/rejected members with evidence, conflicts, observation vs issue vs authority (WP-PDI-5, section 12) | `limit` 25, max 50 |
| `project_documents.related` | Typed relations of an item to documents, roles and native records, guarded at read time (WP-PDI-5, section 12) | `limit` 25, max 50 |
| `project_documents.changes` | INDEX diff of two admitted generations (default: previous to active; `to` alone: the admission before `to`) | `limit` 25, max 50; at most 2,000 candidate keys scanned per call |
| `project_documents.coverage` | Per library: inventory, enrichment, content and mirror coverage | none |
| `project_documents.status` | Per kind: readiness, source observation, mirror commit and admission age (kept distinct); downstream readiness | none |

The machine-readable input schemas are the published tool schemas
(`tools/list`, or `my_pa_describe` with `capability` on the remote facade); the
contract digests in `tests/contract/v1_payload_digests.json` pin them.

**Query** (`search`, `content_search`). Words are AND-ed. Document-role words
(`bid`, `leveling`, `scope`, `comparison`, `proposal`, ...) only rank when the
query also names a subject, so `electrical bid leveling scope comparison`
requires `electrical` and ranks the files that also say leveling first;
`match: "all"` requires every word. Codes stay phrases (`E-101`, `RFI-012`), a
plural also matches its singular, and `leveling`/`levelling` match each other.
There is no OR, quote, negation or wildcard syntax. `query.required` and
`query.ranking_only` in the answer say exactly how a query was read.

**Modes** (`content_search`). `lexical` always works. `semantic` and `hybrid`
score passages by meaning only while the PDI semantic index serves the project
(section 11); otherwise `semantic` answers no hits with `explanation:
semantic_unavailable` and a reason warning, and `hybrid` answers the lexical
hits labelled `retrieval: lexical` with `semantic_unavailable_lexical_fallback`
and the reason. Historical passages appear only with
`versions: "historical"` and are labelled `evidence_kind: historical`,
`current_eligibility: historical`. A version is historical when its eTag is no
longer the item's current INDEX eTag; each historical hit is named and cited by
its own version's newest observation.

**CONTENT disabled.** A disabled CONTENT kind serves no captured text and no
variant, current or historical: `content_search` (either `versions`) answers no
hits with `permission_unavailable`, and `read` answers `content.variants: []`,
`content.availability: permission_unavailable`, no passages and
`explanation: permission_unavailable` whenever passages or a `version_key` are
asked for. Metadata reads are unaffected.

**Filters.** `library`, `doc_type`, `vendor` and `csi_division` compare
case-insensitively. `modified_from` / `modified_to` compare UTC instants, never
strings: a bound without a zone is UTC, a date-only `modified_from` starts that
UTC day and a date-only `modified_to` includes the whole UTC day. A stored
modified time that is not an ISO-8601 date-time never matches a bounded filter.
A phrase (`E-101`, `bid-leveling`) matches inside one field, never across the
name/path boundary.

**History.** `read` with `include_history` lists the newest 20 distinct versions
(change points: a new eTag, path, name or match status), newest first; unchanged
generations are collapsed first. `source_etag` looks a version up directly, so
any admitted version stays reachable.

**Changes.** Candidate keys are keyset paged in the database and only those
keys' rows are diffed (the PDI-1 diff), so a page never loads whole
generations. `counts` (per kind, under the same filters) is on the first page
only; continuations carry `null`. A call that reaches the scan bound before
filling its page returns what it found, `next_cursor` to resume, and warning
`changes_scan_bounded` (`explanation: partial_coverage` when it found nothing).
Withheld items are excluded from events and counts. `stale` and the
availability explanations apply as for the other lists.

**Explanations** (every list read): `matched`, `no_match`, `publication_absent`
(no pointer was ever admitted), `not_admitted` (a pointer exists, nothing is
admitted yet), `stale` (the active generation is behind a newer pointer that
failed or waits), `partial_coverage` (content covers fewer files than INDEX
lists), `permission_unavailable` (the kind is disabled, or the item is withheld),
`semantic_unavailable`, `stale_cursor`.

**Cursors** are opaque, at most 2,048 characters, bound to the Principal,
project, capability and normalized request, and scoped to the active
publication ids, the ranking version and the caller's grants. A changed token
is `invalid_request` (`cursor`); another request's token is `conflict`
(`cursor`); a head that moved answers an empty page with
`explanation`/`cursor_state: stale_cursor` (start again). The project is
resolved again on every continuation. The token's check field is an integrity
check (an unkeyed SHA-256), not a tamper-proof signature: the token carries no
authority, and the binding and scope are re-derived from the session and the
grants on every page, so an edited token can at most name a position inside
the caller's own scope.

**Citations.** Every hit and record carries native ids and the PDI-PLAT-14
fields (`evidence_kind`, `index_publication_id`, `enrichment_publication_id`,
`content_publication_id`, `source_etag`, `version_key`, `locator`, the variant,
`coverage`, `current_eligibility`, a safe `web_url`) and two
forms of its citation (owner, 2026-12-31; `record-citations.md`). `citation` is
what a person reads: `File {name}`, and for a passage the place, `File {name},
page 4`; no address, drive or folder. `citation_tag` is only for text handed in to
My PA: `[file: {webUrl} | File {name}]`, or `[{drive_id}/{item_id} | File {name}]`
without a safe webUrl, with `\`, `|`, `[` and `]` escaped by `\`
(`domain.project_documents.citation`). The
safe `web_url` is `https` with no credentials; its fragment is dropped, and so
is every query parameter except the standard SharePoint `Doc.aspx` viewer
parameters (`sourcedoc`, `file`, `action`, `mobileredirect`, copied exactly);
tokens and temporary parameters never survive. Anything else is `null`.

**Mirrored originals** (PDI-PLAT-24). `read` (the item and each named passage),
`search` and `content_search` hits carry an `original_mirror` block, and
`coverage`, `status` and `changes` an `original_mirror_coverage` section
(summary counts `verified`/`unbound`/`conflicting`/`missing`, `by_status` over
the eleven binding statuses, `libraries` and `missing_coverage` per library,
`evidence_basis`, the last sync observation and its age; section 7). This is
the NAS mirror of the source library, distinct from `mirror_committed_utc` in
`status`, which is when the producer committed the publication pointer.
Without an enabled mirror root (section 7) every block is
`status: mirror_not_registered` and every count is `null` (never inferred from
a directory listing). Once registered, only a `verified` binding is ever `available`: `available`
(with the workspace-relative `path`, `local_version`, `sha256`, the bound
`source_etag`, and `resolve_with` naming `files.download.begin` with
`expected_version`, which re-checks access and the pinned version when called),
`changed`, `missing`, `unbound`, `revoked`, `historical_original_unavailable`,
`restricted` (the caller holds no files read: decided right after the withheld
and registration checks, so nothing about the binding, file or version is
disclosed, not even `unbound` or `binding_status`). `is_live_source_read` is always `false`. No ticket, host path or
bytes are ever returned.

**Withheld and revoked items** are excluded from every read, current and
history, including counts and changes; `read` of one answers `item: null`,
`explanation: permission_unavailable`.

**Capture.** The MCP interaction capture omits `excerpt` (`read`,
`content_search`) and `summary` (`search`, `read`) values.

### Synthetic examples

```json
{"capability": "project_documents.search",
 "arguments": {"project_id": "prj_d0c5d0c5d0c5d0c5d0c5d0c5d0c5d0c5",
               "query": "electrical bid leveling scope comparison", "limit": 5}}
```

```json
{"project_id": "prj_d0c5d0c5d0c5d0c5d0c5d0c5d0c5d0c5", "project_number": "T000001",
 "query": {"required": ["electrical"],
           "ranking_only": ["bid", "leveling", "scope", "comparison"], "match": "auto"},
 "hits": [{"drive_id": "b!synthetic-team-drive", "item_id": "E-1",
           "name": "Electrical bid leveling.pdf", "path": "Team/Bids/Electrical bid leveling.pdf",
           "web_url": null, "source_etag": "etag-e1",
           "evidence_kind": "indexed_metadata", "current_eligibility": "current_exact_version",
           "index_publication_id": "idx_...", "enrichment_publication_id": "enr_...",
           "content_publication_id": "cnt_...",
           "coverage": {"enrichment": "current_content", "content": "complete_for_profile"},
           "citation": "File Electrical bid leveling.pdf",
           "citation_tag": "[b!synthetic-team-drive/E-1 | File Electrical bid leveling.pdf]",
           "original_mirror": {"status": "mirror_not_registered", "binding_status": null,
                               "is_live_source_read": false},
           "authority": "not_an_approval"}],
 "explanation": "matched", "next_cursor": null}
```

```json
{"capability": "project_documents.content_search",
 "arguments": {"project_id": "prj_d0c5d0c5d0c5d0c5d0c5d0c5d0c5d0c5",
               "query": "switchgear", "mode": "hybrid", "excerpt_chars": 200}}
```

A hit carries `excerpt` (an exact substring, `excerpt_start`/`excerpt_end` in
the stored passage), `locator` (`page:1`), `version_key`, `retrieval: lexical`
and `citation: "File Electrical bid leveling.pdf, page 1"`.

### Grants (`chatllm-data-v35`)

`chatllm-data-v35` = v34 + the eight reads, `DATA_REQUIRED`, no switch, reads
under `project_documents_read`, identical for ChatLLM, ChatGPT, Grok and Claude.
A v34-converged client plans exactly eight adds. Defined, not applied:

```sh
python apps/cli/remote_mcp.py profile-diff --oauth-client-id "$CLIENT" --scope my-pa.read \
  --resource "$OAUTH_AUDIENCE" --profile-version chatllm-data-v35
```

### Rollback

The reads write nothing but audit rows. Revoke the eight grants to withdraw
them from a client. The migration downgrade refuses (`restrict_violation`)
while any audit event names one of the eight or the purpose.

## 7. NAS mirror registration and reconciliation (WP-PDI-9)

PDI-PLAT-19/20, migration `2f7152aa90da` (five `knowledge.project_document_mirror_*`
tables). The existing Mac sync (`mypa-library-sync.py`, outside the product)
copies each SharePoint library to the NAS `work` workspace and, after each
successful library run, writes a `mypa-onedrive-sync-receipt-v1` receipt
(`<project mirror>/_mypa_sync_receipts/<library dir>/latest.jsonl`). The
reconciliation reads both **read only** through the composed files workspace
store (the same `MY_PA_FILES_WORKSPACES` composition the admission step uses to
read `mcp`); `work` must therefore be in the cycles plane's
`MY_PA_FILES_WORKSPACES`. It never writes the workspace, never copies an
original and never calls a model.

**Verified binding.** INDEX `etag_or_version` == receipt `etag` for the mapped
path, **and** QuickXorHash of the stable NAS bytes == receipt `local_hash`
(algorithm 5). The receipt's `resource_id` is a OneDrive client id and is not
used; a local `fv1_` token is never compared with an eTag.

### Settings (all default off or safe)

| Setting | Default | Meaning |
|---|---|---|
| `MY_PA_PDI_MIRROR_RECONCILE_ENABLED` | `false` | The cycles-plane step `pdi_mirror` (own lock, never blocks other steps) |
| `MY_PA_PDI_MIRROR_RECONCILE_SECONDS` | `900` | Interval (60..86400), and once at start |
| `MY_PA_PDI_MIRROR_MAX_FILES_HASHED` | `200` | Files hashed per pass |
| `MY_PA_PDI_MIRROR_MAX_BYTES_HASHED` | `2147483648` | Bytes read to hash per pass (a file larger than what is left waits) |
| `MY_PA_PDI_MIRROR_MAX_SECONDS` | `120` | Wall clock per pass: listing stops (no binding decided that pass), a hash in progress is abandoned unrecorded |
| `MY_PA_PDI_MIRROR_MAX_FILE_BYTES` | `4294967296` | Larger files are `unsupported` (`too_large`); a file larger than `MAX_BYTES_HASHED` is `unsupported` (`exceeds_pass_byte_budget`), never left waiting |
| `MY_PA_PDI_MIRROR_SETTLE_SECONDS` | `300` | Hash a file only once its mtime, or its first sighting at its current version, is this old |

A file unchanged since its last observation (same files-plane version token,
which covers device, inode, size, mtime and ctime) is never hashed again. A
file that changes while it is read (per-chunk version check, then a re-stat)
is `unstable`; nothing partial is promoted. Hash order: never-attempted files
first, then unstable or unreadable retries, oldest attempt first, each at most
once per `max(SETTLE_SECONDS, 60)` and at most `max(1, MAX_FILES_HASHED/10)` per
pass (`hash_backing_off`, `hash_retry_capped`), so they cannot starve new files.

Known and accepted: the wall clock is checked between files and between 1 MiB
chunks, so a pass can overrun `MAX_SECONDS` by one chunk read and the closing
database writes of the root in progress. A root whose listing is incomplete
short-circuits: no binding is decided for it that pass (nothing is claimed
missing from a partial listing), and reconciliation writes only the bindings
whose decision changed.

### Operator CLI

```sh
M="PYTHONPATH=src python -m my_pa.bootstrap.project_document_mirror"
# Prerequisite: the project has a WP-PDI-1 registration (section 3); the drive id
# must be the registry's drive for that side (re-read and digest-checked).
$M register --project-id prj_19b524beb0b392df55289740a148e5e6 \
  --drive-id "<Team drive_id from the registry>" --side Team --workspace work \
  --mirror-root "Moss/Boca Resort/Residences/SharePoint" \
  --library-subroot "P250357 - TBR Residential Condominium - Team Documents" \
  --receipt-dir "_mypa_sync_receipts/P250357 - TBR Residential Condominium - Team Documents" \
  --source-prefix "" --expected-database my_pa
$M register ... --side Shared \
  --library-subroot "P250357 - TBR Residential Condominium - Shared Documents" \
  --receipt-dir "_mypa_sync_receipts/P250357 - TBR Residential Condominium - Shared Documents" ...
$M register ... --side Precon --library-subroot "South Florida - TBR_Residences" \
  --receipt-dir "_mypa_sync_receipts/South Florida - TBR_Residences" \
  --source-prefix "<INDEX folder_path prefix, e.g. the registry's Precon folder_path>" ...
$M reconcile --dry-run              # writes nothing, hashes nothing: per-root coverage + prefix evidence
$M enable  --project-id PRJ --drive-id DRIVE --expected-database my_pa
$M reconcile --expected-database my_pa   # one pass now, under the step lock (lock_held otherwise)
$M list [--project-id PRJ]
$M disable --project-id PRJ --drive-id DRIVE --expected-database my_pa   # revokes its bindings
```

* A root is registered **disabled**. Re-running `register` with the same
  workspace, mirror root, subroot, receipt dir, source prefix, exclusions and
  library keeps its switch and evidence (the output reports the stored
  `enabled`); changing any of them **disables** the root, revokes its bindings
  (`root_reregistered`) and forgets its receipt rows, observations and state,
  in one transaction, so re-`enable` it after the dry run. `register`,
  `enable` and `disable` take the reconciliation step's lock and refuse
  `lock_held` while a pass runs; a disable can never be overwritten by a pass
  (bindings are written only while the root is still enabled, under a row lock). `--exclude PATTERN` (repeatable) replaces the default
  exclusions: `_MossAIc`, `_mypa_sync_receipts`, `_mypa_deleted`, `~$*`,
  `.~lock*`, `*.tmp`, `*.partial`, `.DS_Store`, `._*`, `Icon\r`, `desktop.ini`,
  `Thumbs.db` (any path component). The files store also omits `.my-pa`,
  `@eaDir`, `#recycle`, `#snapshot`.
* Nested roots: a registered root inside another (same workspace) is skipped by
  the outer root's listing. A folder that merely *looks* like another library
  (the Team library's own `... Shared Documents` folder) is not a root and stays
  in the Team listing: identity is the registration, never a directory name.
* **Precon prefix.** The OneDrive client syncs a subfolder of the Precon library,
  so INDEX `tree_path` = `<prefix>/<mirror path>`. Discover it from data: register
  with your best prefix, run `reconcile --dry-run` and read each root's
  `prefix_evidence`: `receipt_prefix_dropped` (the receipt header's
  `path_prefix_dropped`), `suggested_prefix_segments` (from receipt rows joined to
  INDEX items by exact eTag), `agreeing`/`disagreeing` for the registered prefix.
  Re-register until `disagreeing` is 0 and the segment counts agree.
* Do **not** register a library outside the PDI registry (for example the Golf
  Maintenance mirror): `register` refuses `drive_not_in_registry` /
  `not_found`.
* A project registered in WP-PDI-1 but without an admitted INDEX (TBRF today)
  can be registered; its coverage reports `missing_coverage:
  [{"reason": "index_not_admitted"}]` and zero bindings.

Refusal codes: `target_mismatch`, `not_found`, `invalid_path`,
`invalid_exclusions`, `library_root_taken`, `workspace_unavailable`,
`library_root_missing`, `registry_unreadable`, `registry_changed` (re-run the
WP-PDI-1 `register` first), `drive_not_in_registry`, `lock_held`, `run_failed`.

### Reading binding statuses

| Status | Meaning | Original available? |
|---|---|---|
| `verified` | Same eTag and same QuickXorHash as the receipt | yes (`available`, via `files.download.begin` + `expected_version`) |
| `candidate` | A local file maps to the item, no version evidence (no receipt, no row, row `ambiguous`/`unmatched`) | no (`unbound`) |
| `pending_sync` | Not on the mirror yet and not yet synced, or not yet stably hashed | no (`unbound`) |
| `source_ahead` | Same item, the mirror holds an older version than the INDEX | no (`changed`) |
| `mirror_ahead` | Same item, the mirror holds a newer version than the INDEX | no (`unbound`) |
| `missing_local` | The sync says it was synced (or the receipt is newer than the change) but the mirror has no file | no (`missing`) |
| `ambiguous` | Two items or two local files map to one normalized path (NFC, rclone full-width map, case fold) | no (`unbound`) |
| `conflict` | Same eTag, same receipt length, other bytes; or another item's eTag at the path | no (`unbound`) |
| `revoked` | Root disabled, or the item left the active INDEX | no (`revoked`) |
| `unsupported` | Not a regular file, hard-linked, too large, outside the registered prefix, or a non-QuickXor receipt hash | no (`unbound`) |
| `stale` | The receipt describes other bytes than the mirror holds now (`receipt_not_local_bytes`; `receipt_newer_than_local` when the eTag matches but the receipt's length differs from the NAS copy: the NAS lags the client), or the eTag order is unknown | no (`unbound`) |

Coverage (`project_documents.coverage`/`status`/`changes` →
`original_mirror_coverage`) adds per library: `by_status`, `receipt` (`state`
`accepted`/`absent`/`invalid`/`unavailable`, `code`, `generated_utc`,
`listed_files`, `matched_files`, `path_prefix_dropped`), `local`
(`observation_complete`, `files`, `unmapped`, `pending_hash`),
`prefix_evidence`, the reconciled INDEX admission, last pass/reconcile times and
`failure_code`; and `missing_coverage` for every active-INDEX library without an
enabled root. A newer receipt that is incomplete or invalid is recorded with its
code and the last accepted receipt stays the evidence.

Who sees what: the aggregate counts (`verified`, `unbound`, `conflicting`,
`missing`, `by_status`) are ungated, as in WP-PDI-3. The per-library detail
(`libraries`: drive ids, library names, receipt counts and codes, prefix
evidence, admission ids, failure codes) and which library is missing need the
files read (`files.download.begin`): without it `library_detail` is `restricted`,
`libraries` is `[]` and `missing_coverage` is only `[{reason, count}]`.
An original is `available` only for a `verified` binding whose item is live in
the active INDEX at the bound eTag, whose observation still names the bound
version, and which a pass has reconciled since it was decided; an item that
left the INDEX, or whose eTag advanced, reads `changed` at once, before the
next pass.

### Enable and rollback

1. Apply `2f7152aa90da` (operator authority). 2. Add `work` to the cycles
plane's `MY_PA_FILES_WORKSPACES` if absent. 3. `register` each library, then
`reconcile --dry-run`, then `enable`. 4. Set
`MY_PA_PDI_MIRROR_RECONCILE_ENABLED=true` and restart the cycles plane; watch
`pdi_mirror.run` counts. Rollback: set the switch off (no pass runs), or
`disable` a root (its bindings become `revoked`, reads say
`mirror_not_registered` once no root is enabled). The downgrade refuses
(`restrict_violation`) while any mirror root exists. No profile change: the
mirror data rides on the existing eight reads (`chatllm-data-v35`).

## 8. Native extraction and OCR (WP-PDI-10)

A bounded, durable queue on the cycles plane turns stable, hashed project
document bytes into **private staged passages** (PLAT-21). Nothing it writes is
current content: the WP-PDI-3 reads, `content_search` and the CONTENT passages
never see it. A later publication step promotes staged passages.

What a pass does, under its own advisory lock (`my-pa-pdi-extraction`):

1. Recovers expired leases: `queued` → the status it was claimed from;
   `extracting` → `deferred` `lease_expired` (WP-PDI-20d corrective 2: never
   counted — a restart, a deploy or the pass process killed is infrastructure;
   its checkpoints are kept). Corrective 3: the job counts its lease expiries
   in a row (`lease_expiries`, revision `20899a0c4773`; reset only when an
   attempt finishes, corrective 4: a checkpoint saved before the pass process
   dies does not reset it), backs off by them (15 min doubling, capped at 24 h) and,
   from 2 (`lease_expired_suspected`, `scheduled_last_lease_suspected`), is
   scheduled after every other due job of its pass.
2. Enqueues one job per (Principal, project, SHA-256, extractor, profile
   version) for every `hashed` mirror observation under an **enabled** root.
   The same bytes under a new path, a new eTag or a duplicate item reuse the
   job; unchanged bytes and an unchanged profile are never extracted again. A
   profile bump (`pdi-xlsx-v1` → `v2`) enqueues only that extractor's files.
3. Orders the due jobs: verified bindings first, then other hashed files
   (`unbound_staging`); new or changed bytes before backfill; retries last;
   round-robin across libraries within a tier.
4. Claims a bounded batch with a 30-minute-plus lease, then for each file:
   re-stats it, streams it through the files workspace store (read only; each
   chunk is version-checked) into a private scratch file (directory 0700, file
   0600, `O_EXCL|O_NOFOLLOW`), verifies the size, the SHA-256 against the
   observation and the version again, extracts, stages, and deletes the scratch
   file. Any mismatch is `deferred` `bytes_changed` (retried with backoff),
   never staged. The workspace is never written.
   Each document is extracted in its **own child process** (`python -I`, its
   own process group) under a heartbeat watchdog (WP-PDI-20d B: stopped
   when its heartbeats stop, or at `MY_PA_PDI_EXTRACTION_DOCUMENT_SECONDS`
   plus `MY_PA_PDI_EXTRACTION_OCR_CEILING_SECONDS`), `RLIMIT_AS`
   (`MY_PA_PDI_EXTRACTION_CHILD_MEMORY_MB`), `RLIMIT_CPU` and `RLIMIT_FSIZE`
   (the result plus one page image plus 1 MiB; `tesseract` inherits it). The
   child works in its own private `capture-doc-*` directory, which the parent
   removes whatever happens, so a killed child leaves no page image or OCR
   output. The child starts no OCR page later than `DOCUMENT_SECONDS −
   OCR_TIMEOUT_SECONDS − 2 s` (or the pass deadline, if earlier): a slow scan
   ends `partial` with a retryable `pass_deadline` gap and keeps the pages it
   recognised. Settings refuse `DOCUMENT_SECONDS ≤ OCR_TIMEOUT_SECONDS + 2`.
   A tiled page is gated on its tile count and every tile on the child's
   clock (WP-PDI-20): a page that cannot finish is not started, so the window
   keeps its settled pages and a later pass recognises it. No tile starts after
   the pass deadline either: a page cut there is given back (not a gap) and
   recognised by a later pass. **Bound:** a pass ends at most about one
   `OCR_TIMEOUT_SECONDS` after `MAX_SECONDS` (the last recognition started
   before it), plus the fixed tail of recording that document's outcome. The
   child measures its clock from the moment the parent starts it, so its own
   start-up counts against it.
   On expiry the group (with any `tesseract`) is killed: `deferred`
   `extraction_timeout`; a memory, CPU or file-size kill is `resource_limit`;
   a child that cannot be started, and anything else that raises after the job
   started (the extractor, staging, recording), is `extractor_error`. Only
   `extractor_error` is counted (WP-PDI-20d corrective: the limits only
   defer); with a page journal it is a strike on that page (corrective 2,
   below). Start-up costs about 0.1–0.3 s per document.
   Every byte read counts against `MAX_BYTES` whatever the outcome; a PDF or
   image is not read at all once the pass's page or OCR allowance is spent.
   The pass deadline is checked between documents and between OCR pages; the
   pages left are a retryable `pass_deadline` gap (`partial`).
   A scratch directory that cannot be created, is not a directory or is not
   owned by the service user stops the pass (`scratch_unavailable`).
5. Releases unstarted (`queued`) claims to the status each was claimed from
   (`partial` and `deferred` stay so, with their retry time). A started job is
   never released: its outcome is always recorded.

A retried `partial` job that then ends `deferred` or `failed` **keeps** the
passages its earlier attempt staged (still the best text of those bytes):
`staged_attempt` on the job names that attempt, and `status` counts such files
as `earlier_attempt_passages`, per library and in total.

Statuses: `eligible`, `queued`, `extracting`, `staged`, `partial`,
`unsupported`, `deferred`, `failed`. Retries back off from 15 minutes,
doubling, capped at 24 hours. `deferred` `ocr_engine_unavailable` and
`partial` with that reason become due as soon as an engine is installed.

| Extractor | Profile | Method | Locators |
|---|---|---|---|
| PDF (pypdfium2 text layer; sparse pages OCR'd) | `pdi-pdf-v1` | `pdf_text_layer` / `ocr_tesseract` | `page N` |
| DOCX (zip + expat, no DTD/entities) | `pdi-docx-v1` | `ooxml_wordprocessing` | `paragraphs A-B`, `table T rows A-B`, `header N`, `footer N`, `footnote ID`, `endnote ID`, `comment ID` |
| XLSX (cached values only; formulas recorded as text, never evaluated) | `pdi-xlsx-v1` | `ooxml_spreadsheet_cached_values` | `'Sheet'!A1:F40`, `'Sheet' comments` |
| PPTX | `pdi-pptx-v1` | `ooxml_presentation` | `slide N`, `slide N notes` |

OOXML coverage is honest: of each `mc:AlternateContent` only the first branch
is read (a text box is extracted once, in its place in the body). WP-NIX-6
reads charts (`… chart N`: title, then `series: category = value; …` from the
cached values), SmartArt (`… smartart N`), XLSX threaded comments (`'Sheet'
threaded comments`, `REF: text` per reply) and XLSX drawing text boxes
(`'Sheet' drawing text`); these units come after every other unit, so no
earlier ordinal moves. One of those parts that is named and absent, or does not
parse, is a settled gap (`chart_unreadable`, `smartart_unreadable`,
`threaded_comments_unreadable`, `drawing_text_unreadable`). Parts still present
and not extracted are gaps and make the document `partial`:
`embedded_object_not_extracted` (DOCX, PPTX by slide, XLSX drawings). A job left
`partial` by the old `*_not_extracted` codes for these four parts is due once
and read again (`NOW_READ_PART_CODES`). An
XLSX cell or row reference is used only when it is a valid, increasing A1
reference within Excel's limits (column ≤ `XFD`, row ≤ 1,048,576); otherwise
the position is counted.
| TXT/MD/CSV (BOM, UTF-8, cp1252, Latin-1) | `pdi-text-v1` | `text_decode` | `lines A-B` |
| EML (subject + first plain body) | `pdi-eml-v1` | `rfc5322_plain_body` | `subject`, `body lines A-B` |
| PNG/JPEG/TIFF | `pdi-image-v1` | `ocr_tesseract` | `image`, `image page N` |

**Extended formats (WP-PDI-25, `MY_PA_PDI_EXTRACTION_EXTENDED_FORMATS_ENABLED`,
default off).** With the switch on, these are read too, each by a new profile
(a new job key), so only files whose route changed are extracted again; every
job the switch-off routing made stays exactly as it was. Every reader runs in the
extraction child under the same limits, pacing and windows as the others.

Off, every file goes to the reader it went to before. These things differ all the
same, from the moment the new image runs:

- a lone UTF-16 surrogate in a text becomes U+FFFD (a unit that held one could not
  be stored);
- a disk or a file size that has run out (`ENOSPC`, `EDQUOT`, `EFBIG`, `ENOMEM`)
  defers a document as `resource_limit`, which is never counted, where it was a
  counted `extractor_error`;
- health leaves out a `none` job when another extractor has a job for the same bytes;
- the content writer takes one candidate per file, and the classification reads
  one job per file, by the file's own name, when the same bytes hold several;
- whatever an extraction child started is killed when the child ends normally too,
  not only when it is stopped.

| Extractor | Profile | Method | Locators |
|---|---|---|---|
| Macro-enabled OOXML `.docm .dotm .xlsm .xltm .pptm .potm .ppsm` (the OOXML readers; the VBA project is never run) | `pdi-docm-v1`, `pdi-xlsm-v1`, `pdi-pptm-v1` | as DOCX/XLSX/PPTX | as DOCX/XLSX/PPTX; gap `macros: macros_not_executed` |
| Outlook `.msg` (olefile): headers, then the plain body, else HTML (stripped), else RTF (decompressed); attachments read in place by their own readers; attached messages to depth 3 | `pdi-msg-v1` | `outlook_message` (attachments: their reader's) | `header`, `body lines A-B`, `attachment:N:name#<its locator>` |
| Binary workbook `.xlsb` (pyxlsb records; cached values) | `pdi-xlsb-v1` | `xlsb_cached_values` | `'Sheet'!A1:F40`, `'Sheet' comments` |
| `.zip` members, read in place by their own readers, to depth 3 | `pdi-zip-v1` | per member | `zip:path/in/archive#<its locator>` |
| P6 `.xer` (read only, never imported to the schedule plane) | `pdi-xer-v1` | `p6_xer_tables` | `TABLE rows A-B` (PROJECT, CALENDAR with its week and exceptions, PROJWBS, TASK, TASKPRED, ...) |
| MS Project `.mpp` (MPXJ on the image's pinned JRE, heap capped at 512 MiB) | `pdi-mpp-v1` | `mpxj_project` | `project`, `tasks rows A-B` (dates, WBS, predecessors, resources), `resources rows A-B`, `assignments rows A-B` (units, work, cost), `calendars rows A-B` (days, hours, exceptions) |
| `.json .xml .url` | `pdi-markup-v1` | `text_decode` | `lines A-B` |
| `.html .htm` (scripts and styles dropped; decoded by the charset it declares) | `pdi-html-v1` | `html_text` | `lines A-B` |
| `.gif` (first frame, OCR) | `pdi-gif-v1` | `ocr_tesseract` | `image` |
| Legacy `.doc .dot .xls .xlt .ppt .pot` (headless LibreOffice to OOXML, then the OOXML readers) | `pdi-doc-v1`, `pdi-xls-v1`, `pdi-ppt-v1` | `ooxml_*_converted` | as DOCX/XLSX/PPTX |
| Any other suffix not named unsupported: content-sniffed | `pdi-sniff-v1` | `text_decode` | `lines A-B` |

A container (`.msg`, `.zip`) is read member by member over as many passes as it
needs. Its progress is kept in the same checkpoint table as a paged document's:
settled text in member order, and one row for the rest still to read or for each
place that waits. Settled members are never read again, and what later fills a
waiting place moves no other passage. Only while the job is open: its rows are
dropped when nothing is left.

| What happens to a member | The container |
|---|---|
| The pass's units, characters, member count, inflated bytes, OCR pages or time are used | `partial` `pages_pending`; read on from there by the next pass |
| It needs a password (`password_required`) | the place waits; read when the password file changes, never on time alone |
| It needs OCR and there is no engine (`ocr_engine_unavailable`) | the pages wait; read when there is an engine |
| Its converter is missing or refused to run (`converter_unavailable`), could not convert it (`conversion_failed`), or it hit a memory, disk or time limit | the place waits, retried alone with growing backoff, for ever |
| It is over the part size or the ratio (`archive_limits_exceeded`) | tried once more at once with the elevated bounds, then retried so with backoff; it is not read while it is over those too |
| Its reader fails (`extractor_error`) | retried; a permanent gap at the fourth failure |
| Unsupported, malformed, encrypted inside the archive (`encrypted_member`), deeper than 3 (`nesting_depth_exceeded`) | a permanent gap; the rest is read |

What a reader of these formats sees and does not read is a gap:

| Gap | Where |
|---|---|
| `formulas_not_extracted` | an `.xlsb` sheet with formulas; their cached values are read |
| `sheet_missing`, `sheet_truncated`, `cells_not_extracted`, `comments_not_extracted` | an `.xlsb` sheet listed without its part; one that ends inside its cells; a cell of an unknown kind or a string that is not there; notes that cannot be read |
| `threaded_comments_unreadable`, `drawing_text_unreadable`, `chart_unreadable`, `smartart_unreadable`, `embedded_object_not_extracted`, `macros_not_executed` | `.xlsb`, as in `.xlsx` and `.xlsm` (WP-NIX-6: threads, text boxes, charts and SmartArt are read as there) |
| `charset_unknown`, `charset_undecodable` | `.html` (`document:`) and `.msg` (`message:`, its HTML, RTF or narrow text): the declared character set is not known, or does not decode the bytes; the text is read as well as it can be |
| `calendar_data_not_extracted` | a `.xer` calendar whose data the schedule parser cannot read |

**Failing file types resolved (WP-NIX-6).** With the extended formats on:

| What | Now |
|---|---|
| Video and audio (`.mov .mp4 .m4v .avi .wmv .mkv .webm .mpg .mpeg .3gp .mts .mp3 .m4a .wav .aac .wma .flac .ogg .aif .aiff`) | `unsupported`, `media_format`: labelled, never transcribed |
| `.lnk`, `.crdownload .part .download`, `.osp` | `unsupported`: `shortcut_file`, `incomplete_download`, `takeoff_project_format` (On-Screen Takeoff project, a cabinet archive) |
| `.heic .heif .hif` | `pdi-heif-v1`: converted to PNG by the converter's `heif-png` operation (libheif `heif-convert`, pinned in the image, version in `/opt/my-pa/tools/libheif.version`), then OCR'd as an image; the first image of a burst |
| `.jfif .jpe` | the image reader |
| `.dat` | `pdi-appdata-v1`: text is read; binary (a Revit backup part, say) is `unsupported`, `application_data` |
| A `.pdf`, `.jpg`, `.png`, `.gif` or `.heic` whose bytes are another of those formats | read by the reader of what its first 16 bytes are; video bytes are `media_format`; anything else still fails `content_type_mismatch` |
| An `.html` over 64 MiB | streamed: its codec from its head, script, style and template bodies skipped as they stream, so a "viewer" page that is almost all script is never held whole |
| A `.zip` | bounded by the paged file limit, as PDFs are: the walk streams from disk and each member keeps its own bound |
| A job `failed` (`retries_exhausted`) after only limit deferrals (`resource_limit`, `extraction_timeout`, `extraction_stalled`): the rule before WP-PDI-20d | reopened once, its failure count cleared |

The unread profile is `pdi-none-v2`, so every unread file takes today's reason
on the next pass (an old `pdi-none-v1` row stays as history; the status report
counts each file under its current route). No migration.

So a job can stay `partial` with everything else staged: its `reason` and `gaps`
name what it waits for. What is *not* read, ever: the members of the last row,
the rows of a `.xer` after a line past one of the reader's bounds (gap
`line N: p6_bound_exceeded`; every row before it is staged), and frames of a
`.gif` after the first. A protected (S/MIME, IRM) message is a gap
`message: unsupported_encryption`. Other new reasons: `binary_unrecognised`
(sniffed binary, `unsupported`), and for a top-level file `converter_unavailable`
and `conversion_failed` (`deferred`, retried with backoff).

Converters (MPXJ, LibreOffice) never run in the worker. They run in a container
of their own, `my-pa-pdi-converter`, which has **no network** (`network_mode:
none`), no secret, no environment and no document mount. The extraction child
sends it the bytes of one file over a UNIX socket and gets the converted copy
back; it names an operation (`doc-docx`, `xls-xlsx`, `ppt-pptx`, `mpp-json`) and
nothing else. The service works on one file at a time, in a private directory on
a tmpfs that is removed after each, under its own memory limit. It kills the
converter, and all it started, at the child's deadline or when the child goes
away for any reason. A process that leaves the converter's group, session and
parent does not escape: the service is a child subreaper, so it stays below the
service, which kills and reaps all of its descendants after every job, before it
answers. What this cannot do is outrun a program that starts processes faster than
they are found, or end one the kernel holds. If anything is left after ten
seconds the service stops (exit 4, `outcome: survivors` in its log) and the
container with it, which ends every process in it; Docker restarts it empty, and
the file waits as `converter_unavailable`. A process that kills the service
itself (they have the same user) ends the container in the same way. LibreOffice gets a new profile per job with macros disabled
(security level "very high", execution off), links from documents blocked and a
proxy where nothing listens.

The service proves its isolation itself, at start-up and before every job, from
its own network namespace, and refuses to work otherwise: only `lo`, besides it
only a kernel fallback tunnel device (`sit0`, `tunl0`, ...; the kernel puts one in
every container) that is down and has no address, no address or route but
loopback's, and no way to a documentation address. A refusal, a missing socket or
a restart leaves every `.mpp`, `.doc`, `.xls` and `.ppt` waiting as
`converter_unavailable`; nothing is ever converted in the worker instead. An
encrypted legacy file is decrypted by the extraction child with the owner's
passwords first, an `.xls` also with Excel's built-in default
(`password_required` otherwise); the service gets the decrypted bytes, never a
password. Its log has one line per job: the operation, the outcome, the seconds.
Still unsupported with the switch on: add-ins (`.xlam .ppam`), `.7z`/`.rar`,
drawings (`drawing_format`). The engine versions (`olefile`, `pyxlsb`, `mpxj X;
java Y`, `libreoffice V`; the last two as the service reports them) are recorded
per job.

**Before the switch is turned on**, in this order:

1. Stop the document workers, then migrate to `a5423d559790`. It replaces seven
   CHECK constraints that list the known extractors, each under a table lock;
   the image and the schema must both be the new ones before the switch. With
   the switch on against the older schema every pass fails.
2. Converter container. Create the socket's directory on a local volume, owned
   by `MY_PA_REMOTE_UID`, mode `0700`; set `MY_PA_PDI_CONVERTER_SOCKET_DIR`,
   `MY_PA_PDI_CONVERTER_CPUSET` and `MY_PA_PDI_CONVERTER_MEMORY` (`1536m`), and
   add `ops/nas/remote/compose.pdi-converter.remote.example.yml` after the
   cycle-scheduler overlay, with the switch still commented out. Start
   `my-pa-pdi-converter`, then recreate `my-pa-cycle-scheduler`, which now mounts
   the same directory read-only. The example gives the converter CPU 1, which it
   shares with `cloudflared`: during a conversion the tunnel can answer more
   slowly.
3. Prove it has only loopback, in the live container:
   `docker exec my-pa-remote-mcp-my-pa-pdi-converter-1 python -m my_pa.bootstrap.project_document_converter check; echo $?`
   must print `"refusal": null` and `0`. Anything else names what it found: leave
   the switch off. `docker inspect -f '{{.HostConfig.NetworkMode}}'` on it must
   say `none`.
4. Prove the worker reaches it, in the cycle-scheduler container:
   `python -m my_pa.bootstrap.project_document_converter health; echo $?` must
   print `"state": "ready"` and `0`.
5. Turn the switch on and start the workers.

Going back: turn the switch off. The jobs made with it on stay. The migration's
downgrade refuses while any row of an extended extractor exists.

A split passage carries `#n` (`page 3 #2`). With the extended-formats switch off, unsupported, never read:
legacy `.doc/.xls/.ppt` (`legacy_binary_format`), macro formats
(`macro_enabled_format`), `.xlsb`, drawings (`drawing_format`: dwg, dxf, rvt,
…), archives, `.msg`, anything else (`unknown_format`). Encrypted (WP-PDI-22):
decrypted with the owner's passwords (`MY_PA_PDI_EXTRACTION_PASSWORD_FILE`) and
read normally, every unit's method suffixed `_decrypted`; with no password that
opens it, `deferred` `password_required` (never final); an encryption no
password opens here (`unsupported_encryption`: an unimplemented PDF security
handler, Office "extensible" encryption, AES zip members) is final. Read and
refused: `archive_limits_exceeded` (entries, declared or actual inflated bytes, part
size, compression ratio), `xml_dtd_refused`, `content_type_mismatch`,
`malformed`.

### Settings (default off)

| Variable | Default | Meaning |
|---|---|---|
| `MY_PA_PDI_EXTRACTION_ENABLED` | `false` | Run the pass on the cycles plane |
| `MY_PA_PDI_EXTRACTION_SECONDS` | `900` | Interval |
| `MY_PA_PDI_EXTRACTION_MAX_FILES` | `50` | Files per pass |
| `MY_PA_PDI_EXTRACTION_MAX_BYTES` | `1073741824` | Bytes read per pass |
| `MY_PA_PDI_EXTRACTION_MAX_PAGES` | `2000` | PDF pages per pass |
| `MY_PA_PDI_EXTRACTION_MAX_OCR_PAGES` | `100` | OCR pages per pass |
| `MY_PA_PDI_EXTRACTION_MAX_SECONDS` | `120` | Wall clock; no file starts after it (one file may overrun to its own caps) |
| `MY_PA_PDI_EXTRACTION_MAX_FILE_BYTES` | `268435456` | Larger files are `deferred` `exceeds_file_byte_limit` (documents of units; PDF and image files use the paged limit) |
| `MY_PA_PDI_EXTRACTION_PAGED_MAX_FILE_BYTES` | `4294967296` | WP-PDI-20e corrective 1: the largest PDF or image read (a pass reads only a window of its pages); larger ones are `deferred` `exceeds_file_byte_limit`. One over `MAX_BYTES` is read alone, by a pass that has read nothing else yet |
| `MY_PA_PDI_EXTRACTION_MAX_DOCUMENT_PAGES` | `2000` | Pages of one document read in one pass (clamped to the pass cap); WP-PDI-20e: pacing, the rest is `pending` and read by later passes, never a gap |
| `MY_PA_PDI_EXTRACTION_MAX_DOCUMENT_OCR_PAGES` | `50` | OCR units per document per pass (one unit per tile), clamped to `MAX_OCR_PAGES` and to a resumable document's share of a whole pass (`ceil(RESUMABLE_OCR_SHARE x MAX_OCR_PAGES)`); a resumable document's other pages wait for a later pass, and a single page whose tiles cost more than the clamped cap is charged that cap and read (WP-PDI-20d corrective: never an `ocr_tile_limit` gap) |
| `MY_PA_PDI_EXTRACTION_MAX_PASSAGES` | `5000` | Units of one document read in one pass (WP-PDI-20e: pacing; every unit is staged in the end) |
| `MY_PA_PDI_EXTRACTION_MAX_PASSAGE_CHARS` | `20000` | 100..20000 (the CONTENT contract's limit) |
| `MY_PA_PDI_EXTRACTION_MAX_DOCUMENT_CHARS` | `2000000` | Characters of one document read in one pass (WP-PDI-20e: pacing, never a cut) |
| `MY_PA_PDI_EXTRACTION_OCR_TIMEOUT_SECONDS` | `60` | Per OCR page, command-line engine only (the library engine is progress-monitored) |
| `MY_PA_PDI_EXTRACTION_OCR_STALL_SECONDS` | `120` | WP-PDI-20d B: a library recognition is stopped (split, retried) only after this long without progress; a child whose heartbeats stop for this plus 30 s is stopped and its page resumed from its journal; must exceed `OCR_TIMEOUT_SECONDS` + 2 |
| `MY_PA_PDI_EXTRACTION_OCR_CEILING_SECONDS` | `1800` | WP-PDI-20d B: the most one library recognition may take however it advances; the child's absolute ceiling is `DOCUMENT_SECONDS` plus this, and every lease covers it; `0` keeps the command line |
| `MY_PA_PDI_EXTRACTION_DOCUMENT_SECONDS` | `480` | Per document (one page window): no recognition starts after this less one OCR timeout and 2 s (since WP-PDI-20d B the child is killed only by its heartbeat watchdog, or at this plus `OCR_CEILING_SECONDS`; with `OCR_CEILING_SECONDS=0`, after this: `extraction_timeout`, deferred and never counted); must exceed `OCR_TIMEOUT_SECONDS` + 2. A page of `n` OCR tiles starts only with `(n - 1) x OCR_TIMEOUT_SECONDS` to spare; a page that does not fit one child is read on across children (WP-PDI-20d corrective: never an `ocr_time_limit` gap; old ones are legacy-resumable) |
| `MY_PA_PDI_EXTRACTION_ELEVATED_RENDER_MB` | `0` | WP-PDI-20d corrective 5: the image decode budget of an elevated retry, for an image page held over the normal budget (`MAX_RENDER_BYTES`, 1024 MiB); `0` sets none (the container's cgroup bounds it), otherwise at least 1024 |
| `MY_PA_PDI_EXTRACTION_ELEVATED_MEMORY_MB` | `0` | WP-PDI-20d corrective 3: `RLIMIT_AS` of a page's one-page retry after it crashed twice, before it may be settled `page_render_failed`; `0` (corrective 4: the default) sets no limit, the container's cgroup bounds it; otherwise at least `CHILD_MEMORY_MB` |
| `MY_PA_PDI_EXTRACTION_WORK_STALL_SECONDS` | `480` | WP-PDI-20d corrective: the child's heartbeat stall window outside a recognition (a page's text, plan, render or decode, which beat per page and around each step); at least `OCR_STALL_SECONDS`. A stop there is an uncounted deferral (`work_stalled`) that resumes from the page it stopped on |
| `MY_PA_PDI_EXTRACTION_CHILD_MEMORY_MB` | `2048` | Per document: the child's `RLIMIT_AS` (Linux enforces it) |
| `MY_PA_PDI_EXTRACTION_OCR_DPI` | `200` | Render resolution (lowered to stay under 40 MP) |
| `MY_PA_PDI_EXTRACTION_MAX_PAGE_PIXELS` | `100000000` | Largest page raster OCR'd (as tiles); a larger PDF page or image is rendered scaled down to just under it (WP-PDI-20b) |
| `MY_PA_PDI_EXTRACTION_OCR_TILE_PIXELS` | `16000000` | Per-tile cap for a page over 40 MP (each tile is one unit of the OCR allowance) |
| `MY_PA_PDI_EXTRACTION_CHECKPOINT_PAGES` | `25` | Pages per checkpointed window of a resumable PDF or image |
| `MY_PA_PDI_EXTRACTION_RESUMABLE_OCR_SHARE` | `0.5` | Share of the pass's remaining OCR allowance one document that already has content may take |
| `MY_PA_PDI_EXTRACTION_TESSERACT` | `tesseract` | Engine binary (`eng` must be installed) |
| `MY_PA_PDI_EXTRACTION_SCRATCH_DIR` | system temp `/my-pa-pdi-extraction` | Private scratch; leftovers from a crash are purged on the next pass |
| `MY_PA_PDI_EXTRACTION_EXTENDED_FORMATS_ENABLED` | `false` | WP-PDI-25: route files to the extended readers above (new profiles: only the changed routes are extracted again) |
| `MY_PA_PDI_EXTRACTION_SCHEDULE_TABLES_ENABLED` | `false` | WP-PDI-26: also keep each text-layer PDF page's ruled vector schedules, one unit per row (`schedule K row R page N`, method `pdf_vector_schedule`, text `TITLE \| TAG \| HEADER: value; ...`). Applies to PDF windows extracted from then on; nothing is re-queued; a PDF mid-resume restarts (new checkpoint profile). Scanned schedules are not read by it |
| `MY_PA_PDI_EXTRACTION_CONVERTER_SOCKET` | `/run/my-pa/pdi-converter/converter.sock` | WP-PDI-25: the UNIX socket of the `pdi-converter` container, which converts `.mpp` and legacy `.doc/.xls/.ppt` (nothing answers: `converter_unavailable`) |
| `MY_PA_PDI_EXTRACTION_PASSWORD_FILE` | unset | WP-PDI-22 (empty or blank: unset): the owner's document passwords, UTF-8, one per line (blank and `#` lines skipped, trailing CR removed, nothing else trimmed). Used only if a regular file (no symlink) owned by the service uid with no group/other bits (`0600`/`0400`), at most 64 KiB; otherwise ignored with one WARNING `pdi_password_file_refused: <code>`. Read afresh by each extraction child; never logged or stored |

**Resumable extraction (WP-PDI-20).** PDFs and images are extracted in page
windows (`CHECKPOINT_PAGES`), each in its own child and saved to
`knowledge.project_document_extraction_checkpoints` in its own transaction, so a
crash loses at most one window. While pages remain the job is `partial`
`pages_pending` with the gap `pages N-M: pending` and is due at the next pass;
a later pass resumes at the first unfinished page and never re-extracts a
finished one. Checkpoints are keyed by the job (sha, extractor, version) and
page range, and carry the drive, path, local version and a limits profile: a
new local version (eTag) or profile discards them; new bytes are a new job,
and checkpoints no observation names are pruned. Staged `inspected_units`
never decrease, and the checkpoints are dropped once the job is settled. A
job whose earlier (pre-WP-PDI-20) passages inspected more than its checkpoints
keeps those passages (`kept_more_complete_passages`): while pages are pending
it stays due and keeps its checkpoints; once every page is settled it is
parked (`kept_settled_parked`, not due again for these bytes and profile).
Documents with no content yet are scheduled first. A page over 40 MP and at
most `MAX_PAGE_PIXELS` is OCR'd as overlapping tiles merged in reading order.
A larger page or image is rendered scaled down (aspect ratio kept) to just under
`MAX_PAGE_PIXELS` and then tiled (WP-PDI-20b). pdfium draws the image straight at
the reduced size with image smoothing (an area average, so the one-pixel lines of
a bilevel drawing scan stay visible as gray) and a limited image cache, so the
full-size raster is never held: a synthetic 280 MP bilevel scan adds about
330 MiB to the child. Before it reads any image data the wrapper estimates the
render's working set (the decode of its largest image strip, by bytes a sample,
the wrapper's copies of the compressed data and the output raster) and refuses
one over 1 GiB, half the child's 2 GiB `RLIMIT_AS`: at the default cap that
admits single-strip RGB up to about 110 MP and bilevel well past 280 MP;
measured peaks stay at or below the estimate. Jobs left `partial` with
`page_too_large` by WP-PDI-20 are legacy-resumable, like `image_too_large`: due
at once and re-extracted. The image extractor's checkpoint profile moved to
`cp2-`, so image checkpoints written before are discarded once
(`checkpoints_invalidated`); PDF checkpoints are kept. A job that ends `failed`
or `unsupported` drops its checkpoints.

WP-PDI-20c. A page whose layout the wrapper does not carry (RGB with an alpha or
extra sample -- production's 59 MP RGBA LZW TIFFs in 14-row strips -- CCITT
Group 3, tiled TIFFs, 16-bit samples, CMYK, PNG with alpha) is decoded by Pillow
instead (`image_pillow`; `pillow` is now a declared dependency, already
installed through reportlab), opened only by the plugin the file's magic bytes
named (TIFF, PNG or JPEG): its mode, size and strip or tile layout are read
first and the decode is refused unless its estimate (the decoded page and its
gray conversion by bytes a pixel, the file's size, libtiff's buffer for one
whole strip or tile at the source's bits a pixel, and the output raster) fits
the same 1 GiB budget; Pillow's decompression-bomb limit is set per call from
that budget. Whatever else Pillow raises on a malformed file (except
`MemoryError`) refuses the page. Alpha is composited on white; 16-bit samples
keep their high byte (inverted for `WhiteIsZero`); a page over the cap is shrunk
with a box filter after the decode. The TIFF Orientation tag is ignored on both
paths, as the wrapper always has: a page is read in stored order at its header
size. A single-strip 36 MP RGBA LZW TIFF scaled to half adds about 390 MiB
against an estimate of 413 MiB. A synthetic 59 MP RGBA LZW TIFF in that layout adds about 525 MiB to the
child against an estimate of 619 MiB; RGBA pages over about 90 MP that must be
scaled exceed the budget and stay gaps. A wrapper refusal for cost is never
retried with Pillow. A page neither decodes (a layout Pillow refuses too, a cost
over the budget, a raster pdfium refuses, or one no scale fits) is an
`image_undecodable` gap, settled. `image_undecodable` replaced
`image_unrenderable`, which is now legacy-resumable: each job WP-PDI-20b left
`partial` / `image_unrenderable` is due once more and re-extracted, and what it
records then is settled, so it is not retried again. The image checkpoint
profile moved to `cp3-` (checkpoints holding `image_unrenderable` gaps are
discarded once, never resumed as settled).

WP-PDI-20d. A failed recognition no longer fails its page, and no limit drops
work: time, memory and pass limits only pace it. When a tile (or a whole image
or page) times out, crashes the engine or writes too much output, it is read
again as a 4 x 4 grid of sub-tiles (the same 128-pixel overlap band and core
ownership), a sub-tile that fails too as 2 x 2, and no further (two levels,
cores of at least 256 pixels a side). Regions are read breadth first: every
planned tile, then every sub-tile of the first level, then the second, so one
dense spot never starves its clean neighbours. A 4600 x 3304 tile (15.2 MP,
27-33 s when normal) becomes sixteen of about 1.2 MP with their bands: about
2.5 s each when normal, about 14 s at the slowest rate production showed
(177.5 s for one tile), each under its own timeout of a third of
`OCR_TIMEOUT_SECONDS` (20 s; in proportion to its area when that is larger,
never above the timeout). Sub-tiles are charged to the pass's OCR allowance by
area (one unit per `ocr_tile_pixels`), never waiting on it. A recognition
starts only while the pass deadline and the child's window allow it; when they
do not, or the engine disappears, the page is left unfinished but nothing it
read is lost: its words read so far, its regions still queued and its lost
regions are saved at once as a progress row of that page (a checkpoint row of
one page whose one unit, `ocr progress`, holds them; gap `ocr_in_progress`,
never counted as settled or as staged text), and the next window or pass
resumes the page from it, so every pass that reads anything makes progress and
the page settles. A child that read something goes on in a fresh child while
the pass deadline allows. Only a region that still fails at the deepest level
(or that cannot be split) is lost (narrowed by the corrective below): every word read elsewhere on the page is
kept, and the page records a settled `ocr_region_failed` gap and the lost area.
A PDF page pdfium cannot render or plan is a settled `page_render_failed` gap
(a failure of the recognition is never counted as one). The run counts say why
and what was done (`ocr_failed_ocr_timeout`, `ocr_failed_ocr_engine_error`,
`ocr_failed_ocr_output_too_large`, `ocr_split`, `ocr_subtile_read`,
`ocr_region_lost` with `ocr_lost_depth` / `ocr_lost_size`,
`ocr_region_lost_pixels` against `ocr_page_pixels`, `ocr_deferred`,
`ocr_resumed`, `pages_saved_in_part`, `pages_resumed_in_part`). `ocr_failed`
is no longer recorded and is now legacy-resumable: each job left `partial` /
`ocr_failed` is due once more and what it records then is settled. No
checkpoint profile moved: only a checkpoint whose gaps hold `ocr_failed` is
set aside, so its range is read again (`checkpoints_legacy_ocr_failed`); a PDF
mid-resume keeps every other range.

WP-PDI-20d B. OCR is stopped only when it stops advancing, never on a blanket
clock. The extraction child reads with libtesseract in its own process through
`ctypes` (production's `libtesseract5` 5.3.0 and `liblept5`; no `tesserocr`),
running exactly what `tesseract <image> stdout -l eng --psm 3 tsv` runs (same
words, boxes and confidences: tested equal on synthetic images where the
library is installed; CI installs no tesseract and skips those tests). Its
progress monitor cancels a recognition only when neither its percentage nor
its line count has advanced for `MY_PA_PDI_EXTRACTION_OCR_STALL_SECONDS`
(default `120`; `ocr_stalled`) or, however it advances, at
`MY_PA_PDI_EXTRACTION_OCR_CEILING_SECONDS` (default `1800`; `ocr_timeout`);
both split the region and read it again, as above. A slow region that keeps
advancing (177.5 s for production's slowest tile) is read whole. When the
library cannot be loaded the child uses the command line, with its blanket
`OCR_TIMEOUT_SECONDS`; `OCR_CEILING_SECONDS=0` forces the command line. The run
counts say which engine read (`ocr_engine_library`, `ocr_engine_cli`).

The parent no longer kills a child at `DOCUMENT_SECONDS`: the child beats on a
pipe before and after each recognition and as a monitored one advances, and is
killed only when its beats stop for the stall window plus 30 s, or at its
absolute ceiling (`DOCUMENT_SECONDS` plus `OCR_CEILING_SECONDS`, 2280 s by
default). `DOCUMENT_SECONDS` still paces it: no recognition starts after its
window. Before each recognition the child journals its page (what is read and
queued, with that region named); a child stopped or crashed inside a
recognition (layout analysis, which the monitor cannot cancel, or a native
crash) leaves that journal, and the window ends `partial` with the page's
progress (`ocr_child_stopped`, not a counted failure); the next window resumes
the page with that region split (`ocr_failed_ocr_stalled`), so a hang moves the
page forward and drops nothing. A window ends before a page read in part, so
pages ahead of it settle in their own child first. The child's `RLIMIT_AS` now
bounds the engine too; its `RLIMIT_CPU` is its ceiling. Each lease covers the
pass budget plus the child ceiling plus 30 minutes, so a pass may overrun its
deadline by one child's ceiling while that child makes progress.
`OCR_STALL_SECONDS` must exceed `OCR_TIMEOUT_SECONDS` plus 2 s (a command-line
recognition does not beat).

WP-PDI-20d corrective. Owner policy: a time, memory, pass or resource limit
may only defer; a gap is settled only for content that is truly unreadable.
At the deepest level (or for a region too small to split) a region is lost at
once only when its output is too large; after a stall (`ocr_stalled`) or an
engine crash only when the same region already failed so in an earlier child
(its strikes are kept in the page's progress row). A timeout (the command
line's sub-tile timeout, the library's ceiling) or a child that ended inside a
recognition for any other reason than silent heartbeats (a resource limit, a
crash, its ceiling: `ocr_interrupted`) splits the region above the deepest
level and is never settled at it: the region is held, the rest of the page
read, and the page saved and deferred (`ocr_regions_deferred`) for a later
pass, which reads the held region again with the engine's full timeout. Only a
heartbeat stall is journalled as a stall. Outside a recognition the child
beats per page and around every text, render and decode step, under
`WORK_STALL_SECONDS` (the OCR window applies only inside a recognition); a
child stopped there, or killed by a limit, resumes from that page read fresh
(`work_stalled`, uncounted). `extraction_timeout`, `extraction_stalled` and
`resource_limit` are no longer counted failures, so no limit can make a job
`failed` and drop its checkpoints; `extractor_error` (a crash outside any
recognition) still counts. The journal carries the OCR a child spent, so a
stopped child's OCR is charged to the pass. Each of these ends the document's
pass (no tight loop of children; corrective 2 replaces this, below). `ocr_time_limit` and `ocr_tile_limit` are no
longer recorded: a page longer than one child goes on in the next, a page
costing more than a document's share is charged that share; both old gaps are
legacy-resumable (their checkpoints are read again and are not counted as
settled in `pending_pages`). A pass on the command-line fallback logs a
warning, and the image build fails if the library does not load. On Linux the
child dies with the pass process (`PR_SET_PDEATHSIG`). (Corrective 2: a held page
no longer holds back the document's later pages; see below.) Measured (macOS, Homebrew libtesseract 5.5.2): the child reading a
synthetic 9072 x 6480 RGBA TIFF (ExtraSamples, four 16 MP tiles, dense text)
peaked at 595 MiB resident against the 2048 MiB `RLIMIT_AS`; address space
(`VmPeak`) was not measurable there.

WP-PDI-20d corrective 2. Rule: a document's settled pages are never discarded
for a failure on one page or for infrastructure; only truly unreadable content
is settled, and only for the page or region it affects.

- **A page a child dies on.** A child that dies on a page outside any
  recognition (a pdfium abort or segfault, an allocation failure under
  `RLIMIT_AS`) is a strike on that page (`page_crashed`), never a job failure:
  the page is held and the document reads on. A second death on the same page,
  in a later child, settles that page alone as a `page_render_failed` gap.
  Counts: `page_render_failed_strike`, `page_render_failed_settled`.
- **Held pages are stepped over.** A page held for a later attempt
  (`ocr_interrupted`, `ocr_regions_deferred`, `work_stalled`, `page_crashed`)
  no longer stops the document: the next window starts after it, and the
  staged text marks it (`[page N: not yet extracted]`, gap `pages N:
  pending`), never joining across it. Each held page is retried on its own,
  once a pass, when due; its backoff counts the attempts in a row that read
  nothing more on it (reset by any progress), never the job's lifetime
  attempts. Counts: `pages_held`, `pages_held_retried`, `pages_held_settled`
  and the reason itself (`work_stalled`, `ocr_interrupted`, ...).
  `pending_pages` counts a held page as pending and the pages settled after it
  as settled.
- **Failures.** Saving a checkpoint or a page's progress that read more resets
  the job's counted failures. The only counted failure is `extractor_error`
  with no page to blame (no journal). When the `MAX_FAILURES`-th would make a
  job holding settled pages `failed`, they are staged `partial`
  `retries_exhausted` and the checkpoints kept; a job that ends
  `retries_exhausted` never drops its checkpoints. A `failed` or `unsupported`
  window after pages settled stages those pages the same way.
- A settled job is reopened when any of its latest gaps is legacy-resumable
  (`ocr_time_limit`, `ocr_tile_limit`, ...), not only its chosen reason.
- The command-line engine killed by a signal (the OOM killer, an abort) is
  `ocr_interrupted` (split, then held), never `ocr_engine_error`.
- The image build runs `libtesseract.smoke()`: the library loads and an engine
  initialises for English (`TessBaseAPIInit3`) and is ended and deleted.
- Corrective 3:
  - **Elevated retry.** A page's second crash in a normal child holds it and
    retries it at once, alone, in a child whose `RLIMIT_AS` is
    `MY_PA_PDI_EXTRACTION_ELEVATED_MEMORY_MB` (default `0` since corrective 4:
    none, the container's cgroup is the bound; otherwise at least
    `CHILD_MEMORY_MB`): `page_crash_elevated_retry`. Only a crash there settles
    the page (`page_render_failed`); a resource signal there (the cgroup's OOM
    kill, `SIGXCPU`, `SIGXFSZ`) or a death with no journal holds it.
  - **Memory suspicion.** On Linux each page stage journals the child's
    `VmPeak`; a crash with `VmPeak` within 10% of the child's limit is held
    like `resource_limit` (`page_crash_resource_suspected`), never a strike.
  - **Teardown.** After a window's pages the child journals `kind: done`; a
    pdfium document is closed only after the result is written. A death from
    there keeps a complete result, or re-runs the window uncounted
    (`child_teardown`); either way `child_teardown_crashed`, never a strike.
  - **Open failures.** A PDF pdfium cannot open is no verdict on a job holding
    checkpoints or a page's progress: an uncounted `resource_limit` deferral
    (`pdf_open_failed_deferred`). A job with none is deferred once
    (`pdf_open_failed`) and judged `malformed` only when the next attempt
    fails to open it too.
  - **Placeholders.** A held page's placeholder never counts against the
    passage or character limits, and the CONTENT writer never publishes it:
    the version lists the page as a `pending` gap and stays `partial`
    (`item_only_pending_pages` when nothing else is staged).
- Corrective 4 (the cgroup, not `RLIMIT_AS`, is the bound: the
  cycle-scheduler container's `mem_limit` must leave room for a child's peak
  plus the pass process):
  - **OOM.** Every extraction child writes `1000` to
    `/proc/self/oom_score_adj` at start (Linux; a refusal is ignored), so a
    cgroup OOM kill takes the child, never the pass. A child killed by
    `SIGKILL` or out of memory (`MemoryError`) on a page holds it as
    `held_memory`; `SIGXCPU`/`SIGXFSZ` there is `work_stalled`.
  - **Elevated verdict.** An elevated child's crash settles the page
    (`page_crash_elevated_settled`, `page_render_failed`) only for `SIGSEGV`,
    `SIGBUS` or `SIGFPE` (corrective 5: `SIGABRT`, `SIGILL` and `SIGTRAP` are
    `held_memory` whatever the peak) with the last journalled
    `VmPeak` under 50% of the cgroup limit (`/sys/fs/cgroup/memory.max`, else
    v1 `memory.limit_in_bytes`). An unreadable or unlimited cgroup, no peak,
    any other exit or a resource signal holds it as `held_memory`
    (`page_crash_elevated_held_memory`). `VmPeak` is journalled at each page
    stage, after each render or decode and after each recognition.
  - **Held for memory is visible.** The job lists such a page as both
    `pages N: pending` and `pages N: held_memory`; `status` reports
    `held_memory_pages`; each pass counts `pages_held_memory` for the jobs it
    touched. Such a page is retried with backoff forever; it clears once the
    container affords it (raise `mem_limit`).
  - **Lease expiries** are reset only when an attempt finishes, never by a
    checkpoint saved mid-attempt.
  - **Placeholders** are filtered out of every staged-passage read
    (classification, the CONTENT writer, `staged_passages`) and never counted
    in `jobs.passages`: a placeholder-only job has no content.
  - **Open failures.** The repeat open of a fresh PDF runs in an elevated child
    (`pdf_open_elevated_retry`); only a clean `malformed` there fails the job.
- Corrective 5 (a limit never settles a gap):
  - **Memory holds go elevated.** A page a normal child ends `held_memory` is
    flagged (`PageProgress.elevate`) and retried alone in an elevated child at
    once (`held_memory_elevated_retry`), and every later attempt on it is
    elevated. Only an elevated attempt that ends `held_memory` too backs off
    (idle backoff, capped at 24 h).
  - **Image decode budget.** An image page over the decode budget (the
    wrapper's or Pillow's `cost`) is held `held_memory`
    (`image_over_budget_held`), never `image_undecodable`; its elevated retry
    decodes with `MY_PA_PDI_EXTRACTION_ELEVATED_RENDER_MB` (default none). Only
    a decode error that is not about the budget, or the elevated budget refused
    too (`image_over_budget_elevated_settled`), settles `image_undecodable`.
  - **Plans.** A page no tile grid fits (strips along the long axis included)
    is planned again at a reduced scale, never below 70 dpi (`MIN_LEGIBLE_DPI`,
    tesseract's least credible resolution; `page_plan_reduced_scale`); a page no
    plan fits even then is held `held_plan` (`page_plan_held`,
    `image_plan_held`; gaps `pages N: pending` and `pages N: held_plan`), never
    settled `page_render_failed`.
  - The whole-document reads (no window: not the pass, which always reads in
    windows) still settle these as before.
- WP-PDI-20e (maximal capture; revision `7e3c5a91d2f4`): a cap, truncation or
  limit only paces work across passes; it never cuts content.
  - **Caps pace.** `MAX_DOCUMENT_PAGES`, `MAX_PASSAGES` and
    `MAX_DOCUMENT_CHARS` bound what one pass reads of one document. The rest
    is `pages N-M: pending` (paged) or `units N+: pending` (documents of
    units), reason `pages_pending`, due at the next pass; what is read is
    staged at once, and the final staged result holds everything. Staging
    never truncates. Counts: `documents_paced`, `pages_pending_paced`,
    `units_paced`.
  - **Documents of units** (`docx`, `xlsx`, `pptx`, `text`, `eml`) are read
    in unit windows and checkpointed by unit ordinals in the checkpoints table
    (the revision widens its CHECK; a window's `inspected` is its own units).
    Each window parses the document from the start and skips the units
    already read, beating the child's heartbeat as it goes (every chunk of a
    part, every 4096 lines, every unit offered), so a long parse is never
    taken for a stall. A unit over 16 Mi characters is kept as consecutive
    units, `(part N)`, never cut. The unit profile names each extractor's
    segmentation version: a change to how units are numbered invalidates the
    old unit checkpoints (`checkpoints_invalidated`).
  - **Staged at restage points only** (corrective 1): a document of units is
    staged on its first window, every 10 windows (`unit_restaged`) and when
    it completes; between those points a pass only checkpoints its window and
    keeps the earlier passages (`unit_restage_deferred`). Staging streams the
    stored checkpoints back one at a time (`unit_stage_batches`), so a pass
    never holds the whole document. `units N+: pending` counts as one
    pending item in `pending_pages`, and the CONTENT writer throttles such a
    document like a paged one, by the units it holds.
  - **Paged documents staged the same way** (corrective 2): a PDF or image
    resumes from its checkpoints' metadata only (no settled page's text is
    read), and is staged on its first pass, once 10 attempts have passed
    since the attempt that last staged it, and when it completes
    (`paged_restaged`, `paged_restage_deferred`). A paged pass reads many
    windows, so its cadence counts attempts, not windows (corrective 3: from
    the last staging, so deferrals between passes delay a restage, never
    skip it). The staging
    streams the stored checkpoints one at a time, with each held page's
    placeholder in page order. Measured on a synthetic 5000-page text-layer
    PDF: the parent's Python peak stays about 8 MiB at every restage
    (before: it grew with the document, to 16 MiB at 5000 pages).
  - **Progress between restage points** (corrective 2): a pass that is not a
    restage point still records its gaps and `inspected_units`/`total_units`
    on the job (the staged passages are kept), so `pages N-M: pending` and
    `units N+: pending` move on every pass.
  - **Chain changed** (corrective 2): when a stored checkpoint is dropped or
    replaced while a staging streams it (a concurrent writer), the staging
    rolls back and the job is `deferred` `chain_changed`, due at the next pass
    and never counted toward `MAX_FAILURES` (`chain_changed`).
  - **Source copied once per job** (corrective 2): the source is copied to
    the scratch on the job's first pass and reused on later ones
    (`scratch_copied`, `scratch_reused`). The copy is named by opaque job and
    version tokens, never by path. It is kept only if it hashed to the job's
    digest. It is removed when the job settles, when its source changes (a new
    version), when another document needs the room (oldest first), or after
    24 hours untouched. The 256 MiB headroom check counts a job's own kept
    copy as already in place. Corrective 3: also when the job fails on its
    last counted failure (`retries_exhausted`) or loses its claim, and each
    pass sweeps the principal's copies whose job is settled, failed, no
    longer observed or over the file limit (`scratch_kept_swept`). A record
    beside each copy (`.meta`: digest, size, mtime, inode) lets a pass trust
    an unchanged copy; a changed one is hashed again and copied anew unless
    it is still the job's bytes.
  - **Scratch in memory** (corrective 3): when the scratch directory is on
    `tmpfs`/`ramfs` (from `/proc/self/mountinfo`), files larger than the
    file system less 256 MiB, or than half the container's cgroup memory,
    wait `deferred` `exceeds_file_byte_limit`; each pass logs the WARNING
    `pdi_scratch_on_tmpfs` and counts it. Set
    `MY_PA_PDI_EXTRACTION_SCRATCH_DIR` to a disk-backed volume to lift it.
  - **Fair share.** A document that already holds content takes at most the
    resumable share (`MY_PA_PDI_EXTRACTION_RESUMABLE_OCR_SHARE`) of the pass's
    pages left, as for OCR. Documents with no content are scheduled first.
  - **Reopened once:** a `partial` job a cap cut before (reason `page_limit` or
    `document_limit`, a `pages N: page_limit` gap, or the staging's
    `document_limit: ...` gap) is read on to the end.
  - **Archive bounds** (entries, bytes, part size, compression ratio, shared
    strings) are `deferred` `archive_limits_exceeded`: retried with backoff,
    never counted and never `failed`. Corrective 1: such a package is first
    retried once in an elevated child with the bounds 8 times larger and a
    compression ratio of 1000 (`archive_elevated_retry`); still past them it
    is held `deferred` with the gap `archive: archive_limits_exceeded`
    (`archive_held`). Jobs that failed on them before are reopened (claimed as
    `deferred`).
  - **Scratch headroom** (corrective 1): a document is read only when the
    scratch file system has its size plus 256 MiB free; otherwise it is
    `deferred` `scratch_headroom` (`deferred_scratch_headroom`) and retried
    after 15 minutes.
  - **Content objects** over the consumer's bounds (rows or decompressed
    bytes) are never published short: the item fails
    `contract_content_too_large` (`item_failed_contract_content_too_large`,
    and `failed:contract_content_too_large` in the writer's `items` status).
    Corrective 2: the bounds are the admission's settings
    (`MY_PA_PDI_ADMISSION_MAX_PASSAGE_ROWS`, `..._MAX_DECOMPRESSED_BYTES`).
    The writer refuses from the staged counts before it reads the text, and
    again, exactly, as it encodes. Admission parses an object streamed. On a
    synthetic 100 MiB document the writer's peak is about 300 MiB (its staged
    text about 110 MiB plus the build and its own check about 195 MiB), and
    admission parses the object in about 130 MiB plus the artifact. A
    document past 1,000,000 passages cannot be published: that needs a
    multi-part object, which is not built.
  - **Other bounds:** the TIFF page count has no cap. A page recognised below
    full resolution carries the method `ocr_tesseract_at_NNdpi` (PDF) or
    `ocr_tesseract_at_NNpct` (image; `page_ocr_reduced_dpi`,
    `page_ocr_reduced_scale`). An image over an elevated render cap above 0
    is held again (`image_over_budget_elevated_held`), never settled.
  - **Downgrade** of `7e3c5a91d2f4` refuses (`restrict_violation`) while any
    unit checkpoint exists. It never discards read progress.
- WP-PDI-22 (encrypted documents; revision `36fbb2ff93b7`): an encrypted file
  is never final unless no password could ever open it here.
  - **Passwords.** `MY_PA_PDI_EXTRACTION_PASSWORD_FILE` (table above). Only the
    file's path goes to the extraction child, which reads and checks the file
    itself; no password is logged, put in an exception, a result, a job row
    or a metric; the library's own DEBUG logging (which prints the password
    and key for "standard" encryption) is silenced in every process that
    decrypts. OOXML is decrypted in memory (`msoffcrypto-tool`, ECMA-376
    agile/standard): peak memory is about 4.2 times the file's size
    (measured: 448 MiB for a 100 MiB agile `.docx`), so size the child's
    memory limit for the largest encrypted package expected. PDFs are opened
    through pdfium with the password (pdfium tries the empty user password
    first, so an owner-password-only PDF needs none). No decrypted copy is
    written to disk. Each candidate beats the child's heartbeat (key
    derivation is slow by design); an agile `spinCount` over 10,000,000 (the
    format's own bound) is `unsupported_encryption`. A password the verifier
    accepts but that does not decrypt the package is `malformed`, never a
    wait. A ZipCrypto candidate is proved on the smallest non-empty encrypted
    member; members under different passwords are each read with their own
    (every candidate is tried on a member the proved one does not open, so
    adding the other password to the file reads the rest). Only a member no
    candidate opens leaves the file waiting. Units are marked `_decrypted`
    only when a password was actually used (empty encrypted members need none).
  - **Waiting.** A file no candidate opens is `deferred` `password_required`:
    no retry time, never a counted failure, its kept scratch copy released.
    Each pass reads the password set's fingerprint (a digest of the file's
    device, inode, size and times, never of its content) and records it on
    the job (`password_set`); the job is due again only when it differs, so
    editing, replacing or `chmod`ing the file retries every waiting job once
    (`waiting_for_password` counts the rest). The health read lists them under
    `blocked_by_reason`.
  - **Provenance.** Units read through a password carry `<method>_decrypted`
    (`pdf_text_layer_decrypted`, `ooxml_spreadsheet_cached_values_decrypted`,
    ...): never which password.
  - **Migration.** The revision adds `password_set` (nullable, CHECK 16 hex
    digits) and reopens every `unsupported` `encrypted` job as `eligible`,
    read once at the next pass. An OLE file under an OOXML name that is not
    encrypted OOXML is now `unsupported` `legacy_binary_format`.
  - **Deploy race.** A pass of the old image between the migration and the
    container's recreation settles such jobs `unsupported` `encrypted` again.
    The new code keeps treating that legacy pair as due (`LEGACY_ENCRYPTED`;
    the SQL `claim` takes it, back to `eligible` if released), so no manual
    step is needed: every such job is read at the new code's first pass.
  - **Mount a directory, not the file.** A single-file bind mount keeps the
    old inode when an editor replaces the file; mount the 0700 directory
    holding it (read-only) and point the setting at the file inside.
  - **Downgrade** returns resting `password_required` jobs to `unsupported`
    `encrypted` and drops the column; passages and checkpoints are kept.
- Watch after a deploy: `ocr_child_extraction_timeout`,
  `ocr_child_resource_limit`, `ocr_interrupted`, `ocr_region_held`,
  `work_stalled`, `page_render_failed_strike`, `page_render_failed_settled`,
  `page_crash_elevated_retry`, `page_crash_resource_suspected`,
  `child_teardown_crashed`, `pdf_open_failed_deferred`, `lease_expired_suspected`,
  `scheduled_last_lease_suspected`, `page_crash_elevated_settled`,
  `page_crash_elevated_held_memory`, `held_memory`, `pages_held_memory`,
  `pdf_open_elevated_retry`, `held_memory_elevated_retry`,
  `image_over_budget_held`, `image_over_budget_elevated_settled`,
  `page_plan_reduced_scale`, `page_plan_held`, `image_plan_held`, `held_plan`,
  `unit_restage_deferred`, `archive_elevated_retry`, `archive_held`,
  `deferred_scratch_headroom`, `paged_restage_deferred`, `chain_changed`,
  `scratch_reused`, `scratch_kept_swept`, `pdi_scratch_on_tmpfs`, `texts_token_truncated` (the embedding sweep), and
  `held_memory_pages` in `status`.
`status` (extraction and CONTENT writer alike) reports `resumable_documents`
(per extracted document: every job not `failed` or `unsupported` holding
checkpoints of its current source (and, for the extraction status, profile),
and every `partial` job with
pages pending or a legacy-resumable reason) and
`pending_pages` (the pages a later pass still extracts: after the settled
checkpoints when it holds any, else the pages its pending or legacy gaps list).
The CONTENT writer
republishes a growing partial only every
`MY_PA_PDI_CONTENT_WRITER_PARTIAL_REPUBLISH_PAGES` (default `100`) inspected
pages, or on completion.

A document whose remaining page or OCR need exceeds what is left of the pass
waits for a later pass (`deferred_page_budget`): unread and released when the
allowance is already spent, or, once read, `deferred` `page_budget`
(uncounted, due at the next pass); its text pages are refunded. The image ships
`tesseract-ocr` 5.3.0-2 and `tesseract-ocr-eng` 1:4.1.0-2, with `libtesseract5`
5.3.0-2 and `liblept5` 1.82.0-3+b3 (bookworm), all pinned; without
an engine, scanned pages are gaps (`partial`, retried) and images are
`deferred` — text is never invented.

### Operator CLI

```sh
X="PYTHONPATH=src python -m my_pa.bootstrap.project_document_extraction"
$X status                                   # files by status, per library, counts only
$X status --project-id prj_...              # one project
$X run-once --dry-run                       # the plan: no lock, no write, no file read
$X run-once --expected-database my_pa       # one real pass now (refuses another database)
```

Output is one JSON line. Refusals are closed codes: `target_mismatch`,
`lock_held` (the plane's pass is running), `run_failed` (never a traceback).
The dry-run plan lists, per file, the priority (`verified`/`unbound_staging`),
freshness, extractor, profile and size, plus the budgets and the OCR engine
version. The worker logs one `pdi_extraction.run` line per pass with counts
only (`job_<status>`, `reason_<code>`, `enqueued_<status>`, `due`, `pages`,
`ocr_pages`, `deferred_<budget>`, `lease_*`), or `{"run_failed": 1}`.

### Enable and rollback

1. Apply `6a1d0c3e9b47` (operator authority). 2. Rebuild the app image (it now
   carries Tesseract). 3. `status`, then `run-once --dry-run` and read the plan.
4. Set `MY_PA_PDI_EXTRACTION_ENABLED=true` on the cycles plane and restart;
   watch `pdi_extraction.run`. The mirror (section 7) must be reconciling: only
   enabled roots' hashed files are queued.

Rollback: set the switch off (no pass runs; queued work stays and resumes
later). Disabling a mirror root stops its files being queued. The downgrade
refuses (`restrict_violation`) while any job exists. No profile, grant or
read change: staged passages are private until a publication step exists.

## 9. Native classification and enrichment continuity (WP-PDI-11)

A bounded, durable queue on the cycles plane builds a **native, version-bound
classification** of every settled WP-PDI-10 extraction job (PLAT-22). It reads
staged passages and the mirror path only; it reads no file, writes no
workspace, and **never writes** the legacy ENRICHMENT rows, the ENRICHMENT head
or `ENRICHMENT/CURRENT`. Its records live in
`knowledge.project_document_classification_{jobs,attempts,values}`.

**Keys and versions.** A job is keyed by (Principal, project, SHA-256,
extractor id, extractor profile version, classifier id `pdi-native`, classifier
version `pdi-classify-v1`). Every value records its method (`path_metadata`,
`lexical_rule`, `local_model`), its rule id and rule version (`v1`) or prompt
version (`pdi-classify-prompt-v1`) and model name, a confidence in `[0, 1]`, an
uncertainty code, a label (`advisory`; `captured` only for literal identifiers
and quoted observations), and 1–3 evidence refs: a staged passage's ordinal,
exact locator and span (with the quote), or the bound path and its segment.

**Reuse and re-queue.** Unchanged bytes under an unchanged extractor profile and
classifier version are classified once. A classifier version bump re-queues
every job under the new version (the old rows stay); an extractor profile bump
re-queues only that extractor's documents (their extraction jobs are new); a
prompt version or judge model change re-runs **only the model stage**. When
PDI-10 re-stages the bytes, or a deferred extraction stages them at last, the
job's input marker (`<basis>:<staged attempt>`) changes: the job is reset
(`reset_input_changed`) and re-built, and no read serves it in between.

**States.** Job: `eligible`, `queued`, `classifying`, `classified`, `failed`.
Classification (only on `classified`):

| State | Meaning |
|---|---|
| `content_classified` | Staged passages exist and at least one value is evidenced by them |
| `unresolved` | Passages exist but no rule (or model) value is evidenced; or no content and no path value |
| `path_fallback` | No content (deferred, failed, empty): path values only |
| `unsupported` | PDI-10 refused the format: path values may be kept, never content |

A document without passages is **never** `content_classified` and never goes
to the model (both are frozen CHECKs). Model stage: `not_requested` (switch
off), `pending` (budget), `retry` (backoff), `done`, `bad_output`,
`exhausted` (final until the prompt or model changes), `not_applicable`.

**A pass**, under its own advisory lock (`my-pa-pdi-classification`):

1. Recovers expired leases (`queued` → prior status; `classifying` → a counted
   failure, the 4th is `failed` `retries_exhausted`; a crashed model-only run
   stays `classified` and counts a model failure, `retry` with backoff,
   `exhausted` at the 3rd — `lease_model_expired`).
2. Enqueues every settled extraction job (`staged`, `partial`, `unsupported`,
   `failed`, `deferred`) that has a current hashed observation; resets jobs
   whose input marker changed.
3. Orders due work: verified bindings first, new before retries, round-robin
   across libraries.
4. Deterministic stage (no model): path rules (document-type tokens and
   phrases, a full CSI section number such as `03 21 00` written in a segment,
   known parties named in a segment) and, with content, lexical
   rules over at most `MAX_SCAN_CHARS` of staged text: document type and CSI
   section/division from the first three passages (CSI only when a section or
   division heading is present), known project parties (organizations bound to
   the project through `project_entity_links` → active participations) as
   vendor, identifiers (RFI, submittal, change order, drawing, spec section,
   revision, dates), roles (transmittal cover, product data, shop drawing,
   scope of work, signature block, attendance, price schedule), observations
   (pricing, inclusions, exclusions, qualifications, allowances, validity) and
   frequency keywords.
5. Model stage (only with `MY_PA_PDI_CLASSIFICATION_MODEL_ENABLED`, content
   documents only): one `judge` call through the local-model port with the
   configured judge model (`MY_PA_LOCAL_MODEL_JUDGE_MODEL`; no pulls, no cloud
   fallback): the first `FIRST_PASSAGES` passages plus the passages the rules
   found signal in, up to `MAX_PASSAGES` × `MAX_PASSAGE_CHARS` and `MAX_CHARS`
   in all, labelled `P1..Pn`. The answer must match the schema exactly (else
   `bad_output`); each value must cite shown labels and, except the summary,
   appear in a cited passage; document types and roles must be in the
   vocabulary; approvals, acceptances and signatures are refused
   (`assertion_refused`). Drops are counted (`model_dropped_<code>`). A model
   call starts only while twice `MY_PA_LOCAL_MODEL_TIMEOUT_S` plus 3 s (a
   retried non-JSON answer and the probe) of the pass remains.
   A runtime that does not answer (and a fresh probe agrees) is an **outage**:
   rules are kept, the model stage is `retry` with backoff (15 min doubling to
   24 h), uncounted, and no further calls are made this pass. A failed call
   while the runtime answers, or bad output, is counted; the 3rd makes it
   `bad_output`/`exhausted`. Any other fault inside the model stage is a
   counted model failure too (`model_stage_raised`); the deterministic values
   are always kept. Model evidence must stand as whole tokens in a cited
   passage (a short identifier only after its cue, such as `Rev. 1`; a CSI
   division alone only after SECTION/DIVISION; keywords at least 3 characters).
6. Releases unstarted claims.

### Settings (default off)

| Variable | Default | Meaning |
|---|---|---|
| `MY_PA_PDI_CLASSIFICATION_ENABLED` | `false` | Run the pass on the cycles plane |
| `MY_PA_PDI_CLASSIFICATION_SECONDS` | `900` | Interval (60..86400) |
| `MY_PA_PDI_CLASSIFICATION_MAX_DOCUMENTS` | `200` | Documents per pass |
| `MY_PA_PDI_CLASSIFICATION_MAX_SECONDS` | `240` | Wall clock; no document starts after it |
| `MY_PA_PDI_CLASSIFICATION_MAX_SCAN_CHARS` | `200000` | Staged characters the rules read per document |
| `MY_PA_PDI_CLASSIFICATION_MODEL_ENABLED` | `false` | The model stage; requires `MY_PA_LOCAL_MODEL_ENABLED` |
| `MY_PA_PDI_CLASSIFICATION_MODEL_MAX_DOCUMENTS` | `10` | Model judgements per pass |
| `MY_PA_PDI_CLASSIFICATION_MODEL_FIRST_PASSAGES` | `3` | Leading passages always shown |
| `MY_PA_PDI_CLASSIFICATION_MODEL_MAX_PASSAGES` | `6` | Passages shown per document |
| `MY_PA_PDI_CLASSIFICATION_MODEL_MAX_PASSAGE_CHARS` | `1500` | Characters shown per passage |
| `MY_PA_PDI_CLASSIFICATION_MODEL_MAX_CHARS` | `6000` | Characters shown per document |

### Reads: selection and coverage

`project_documents` `read` gains a `classification` block beside the
**unchanged** legacy `enrichment` block; `coverage` gains a `classification`
object. No contract field, profile, grant or ENRICHMENT format changes; search
filters stay legacy-only.

A native record is served only for the item's exact current version: a
`verified` binding at the current eTag, under an enabled root, whose hashed
observation and extraction job (current profile) match, and a `classified` job
of the current classifier whose input marker matches the extraction job's. The
legacy candidate counts only when the item's current ENRICHMENT join is
eligible (`current_content`, `current_path_fallback`).

Per contract field (`doc_type`, `csi_division`, `vendor`, `keywords`,
`summary`) the selector ranks candidates by evidence quality, then confidence,
then number of refs, then value — never by time:

1. `content_rule` (native lexical rule with passage refs)
2. `content_model` (native model, checked against the passages shown)
3. `legacy_content` (legacy `content_llm`)
4. `path_metadata` (native, from the bound path only; another copy's path is
   `path_mismatch`)
5. `legacy_path_fallback` (its summary is ignored: it read no content)

The other candidates stay in `competing` with origin, method, quality and
`agrees`. `uncertainty: competing_values` when a candidate disagrees at the
selected quality, or two content-read candidates disagree on a single-valued
field. Keyword lists are one candidate's list, never merged; summaries are never
concatenated. Native roles, identifiers and observations are counted
(`native_only_fields`), not selected. Refs show passage, locator, span or
segment, never staged text or the mirror path.

Examples (synthetic): legacy `content_llm` says `Submittal`, a native rule
found `REQUEST FOR INFORMATION` on page 1 → `RFI` selected (`content_rule`),
legacy retained with `agrees: false`, `uncertainty: competing_values`. Legacy
`content_llm` `Submittal`, native only a path token `RFI` → legacy selected,
the path value retained, no uncertainty. Legacy `path_fallback` with a summary
and no native record → `doc_type` from the fallback, `summary: null`.

While CONTENT is disabled for the project, content-derived native values
(lexical rules over staged passages, and the model) are withheld from the
`classification` block with their refs and spans (`content_withheld` counts
them); path values, the coverage and the legacy candidate stay. A legacy
keyword string is split on `;`, `,`, `|` or line breaks before comparing.

Coverage: `current_files`, `legacy`, `native`, `overlap`, `legacy_only`,
`native_only`, `neither`, `native_by_status`, `native_model_by_state`.

### Operator CLI

```sh
X="PYTHONPATH=src python -m my_pa.bootstrap.project_document_classification"
$X status                                   # per library: by job status, classification, model stage
$X status --project-id prj_...
$X run-once --dry-run                       # the plan and budgets: no lock, no write, no model
$X run-once --expected-database my_pa       # one real pass now (refuses another database)
```

One JSON line; refusals `target_mismatch`, `lock_held`, `run_failed`. The worker
logs one `pdi_classification.run` line per pass (`enqueued`, `due`,
`job_<status>`, `classified_<state>`, `model_<outcome>`,
`model_dropped_<code>`, `model_unavailable`, `model_deferred_<why>`,
`reset_input_changed`, `lease_*`), or `{"run_failed": 1}`.

### Enable and rollback

1. Apply `8e4b2d7c1f35` (operator authority). 2. `status`, then
   `run-once --dry-run`. 3. Set `MY_PA_PDI_CLASSIFICATION_ENABLED=true` on the
   cycles plane (PDI-10 extraction must be running) and restart; watch
   `pdi_classification.run`. 4. Optionally, with `MY_PA_LOCAL_MODEL_ENABLED`
   and the judge model already present on the runtime, set
   `MY_PA_PDI_CLASSIFICATION_MODEL_ENABLED=true`.

Rollback: switch the model stage off (deterministic results stay; content
documents wait as `not_requested`), or the whole step off (queued work stays).
Reads then serve only what is recorded and still current. The downgrade refuses
(`restrict_violation`) while any job exists.

## 10. Native CONTENT writer and admission (WP-PDI-12)

A bounded pass on the cycles plane publishes **PDI-PUB v1.0.0 CONTENT** from
verified NAS mirror versions (PLAT-23, plan row NAS-05) and admits each
generation at once through the unchanged WP-PDI-2 rules. It runs only for
projects the operator has **claimed** (`enable`): the claim states that My PA
is the single writer of that project's CONTENT head. While claimed, the
WP-PDI-2 admission pass leaves the project's CONTENT kind to the writer
(`content_writer_owned`). Its records live in
`knowledge.project_document_content_writer_{states,items,generations}`
(revision `9c2e7a4d1b58`).

**Inputs, never re-derived.** An item is eligible when it is current in the
active INDEX (not withheld), its mirror binding is `verified` at that eTag,
the bound observation is `hashed` with the same SHA-256 under an enabled root,
and its WP-PDI-10 extraction job of those bytes holds staged passages under a
current profile. The eligible WP-PDI-11 classification of the same bytes is
mapped when the wire can carry it: a `local_model` document type with passage
evidence → `content_llm`; a `path_metadata` type → `path_fallback` (no path on
the wire); lexical-only stays native. A retry rebuilds from staged rows only:
no re-sync, re-extraction or re-classification. Unbound, candidate, conflicted
or revoked versions, and versions with no staged text, are never published.

**Object layout** (synthetic example, project `T000001`):

```text
<root>/CONTENT/manifest.json                                   pointer (CAS, last)
<root>/CONTENT/PUBLICATIONS/cnt_3a6e…/publication.json          envelope (after all objects)
<root>/CONTENT/PUBLICATIONS/cnt_3a6e…/content-delta.jsonl        upsert / invalidate rows
<root>/CONTENT/PUBLICATIONS/cnt_3a6e…/registry.json              registry copy
<root>/CONTENT/LIBRARIES/Shared/S-1/v_3e9c…/metadata.json        pdi-content-object-v1
<root>/CONTENT/LIBRARIES/Shared/S-1/v_3e9c…/passages.jsonl.gz    deterministic gzip (mtime 0)
<root>/CONTENT/LIBRARIES/Shared/S-1/v_3e9c…/classification.json  only when mappable
```

`version_key`, `payload_sha256`, the folder and the `cnt_` id are the
consumer's own formulas; the envelope's `producer.name` is
`my-pa-native-content`, `source.observation_basis`
`native_verified_mirror_binding`; dependencies are the active `idx_` and the
predecessor `cnt_`. Coverage is the extraction's, `partial` with a
`truncated:` gap when text was cut.

**Commit and admission.** Under the files workspace lock: objects create-only
(an equal existing file is reused; any other is `object_conflict`) with digest
readback; delta and registry copy; the envelope last; then the pointer
compare-and-swap against the version read at the start of the pass (create
when absent, else replace with `expected_version`, preserving the preimage as
a `project_documents.content_pointer` file version); then a byte-exact pointer
readback. Admission follows at once (`admit_written`): every WP-PDI-2 rule,
and inside the activation transaction the writer claim, head ownership and,
for every object that becomes valid and is still current, a `verified`
binding over the same bytes (rows locked `FOR SHARE`). A refusal admits
nothing; the last good head stays.

**Invalidation.** A valid object of ours whose exact version is still current
but whose binding no longer verifies those bytes is invalidated at the next
pass (`binding_<status>`, `binding_bytes_changed`); a rebuild of the same
version and profile invalidates its predecessor (`superseded_by_rebuild`).
Neither reason withholds the item. A version change is immediate at read time
(the eTag guard); `withhold` stays the immediate revocation path.

**Recovery.** A pointer committed but not admitted (crash) is admitted first
on the next pass. Only when the writer's own binding policy refuses it
(`binding_changed`) is the next generation written on top, carrying only the
corrective invalidation rows; the chain is then admitted whole or not at all
(`chain_too_large` when the admission budgets would reach only a prefix;
`chain_too_long` past `MY_PA_PDI_ADMISSION_CONTENT_GENERATIONS_PER_PASS`
generations). Any other refusal of the recovery stops the pass with that code
and backs off; nothing is stacked. Generation records the chain no longer
reaches (staged, or committed/refused off the chain) are forgotten; their
immutable files are reused byte-identically by the retry, including the
envelope. Objects are written outside the workspace lock; only the envelope and
the pointer compare-and-swap hold it.

**Row cap.** A generation carries at most 5000 delta rows (the consumer refuses
over 10 000): invalidations first, the rest on the next pass (`rows_deferred`).

**Readback mismatch.** The pointer is not restored: the bytes found are not the
ones written and may be another writer's. The generation stays `committed` with
`failure_code = readback_mismatch`; the next pass re-reads and validates the
pointer whole before admitting anything.

**Refusal codes.** `ownership_conflict` (a pointer or head another producer
wrote: nothing is written; adopting it is an operator decision),
`pointer_conflict`, `object_conflict`, `readback_mismatch`,
`workspace_not_approved` (not `MY_PA_PDI_CONTENT_WRITER_WORKSPACE_ID`),
`workspace_not_writable` (not `direct`), `content_root_is_mirror`,
`registry_changed`, `index_not_admitted`, `content_not_enabled`,
`binding_changed`, `chain_too_large`, `chain_too_long`, `publication_too_large`,
`internal_error`. Each backs off (interval doubling to 24 h). A project another
pass holds a live lease on is skipped (`lease_held`); an expired lease is taken
over (`lease_recovered`). `published_pointer_advanced` and `recovered_*`
progress outcomes are not failures.

### Settings (default off)

| Variable | Default | Meaning |
|---|---|---|
| `MY_PA_PDI_CONTENT_WRITER_ENABLED` | `false` | Run the pass on the cycles plane |
| `MY_PA_PDI_CONTENT_WRITER_SECONDS` | `900` | Interval (60..86400); also the backoff base |
| `MY_PA_PDI_CONTENT_WRITER_MAX_DOCUMENTS` | `100` | Objects built per pass (1..2500) |
| `MY_PA_PDI_CONTENT_WRITER_MAX_BYTES` | `67108864` | Object bytes per pass (1 MiB..1 GiB; at most half `MY_PA_PDI_ADMISSION_MAX_UNIT_BYTES`, refused at composition) |
| `MY_PA_PDI_CONTENT_WRITER_WORKSPACE_ID` | `mcp` | The only files workspace CONTENT is written to |
| `MY_PA_PDI_CONTENT_WRITER_MAX_SECONDS` | `120` | Wall clock of one pass (see below) |

**Time budget (WP-PDI-13).** Object writes to a NAS workspace run about one file
a second, and the admission then reads every written object back at about the
same speed, so the whole pass -- writes, publish and admission -- is charged
against `MAX_SECONDS`:

* Planning and building stop at half of it (`WRITE_SHARE`, 0.5).
* The first built object is always written, so a pass always progresses.
* Before each later object the pass projects what is left to spend if it is
  written, at the measured cost of one file so far (a write with its digest
  readback): that object's files written and read back by the admission, the
  admission's read of every file already written, and the fixed publish tail
  (`TAIL_FILES`, 9: the delta, registry, envelope and pointer writes, the
  pointer readback, and the admission's reads of the pointer, envelope, delta
  and registry). Reads are charged at the write cost (a NAS reads about as
  slowly as it writes), which errs on deferring.
* Once the projection passes `MAX_SECONDS`, the rest of the planned objects and
  their rows are deferred to the next pass (`items_deferred`, plus one
  `write_budget_exhausted`), the generation is rebuilt over the objects already
  on disk (never empty: the first object's rows are in it), and the publish
  completes: delta, registry copy, envelope last, pointer compare-and-swap,
  readback, admission. A deferred item stays recorded `built`, so the next pass
  reuses its bytes first.

**Bound.** A pass ends within `MAX_SECONDS` plus at most one object's write
and read (the mandatory first object, when the budget was already spent before
it) plus the fixed tail, give or take the error of the per-file estimate. The
pass-start recovery admission of an earlier commit is not charged. Synthetic
check with reads as slow as writes (2 s each): a 40 s budget ended at 38 s, a
60 s budget (everything fits) at 54 s, and a 20 s budget (only the first object
fits) at 30 s; without the read charge a 24 s budget ended at 46 s. Size
`MAX_SECONDS` to the cycle you can afford; `MAX_DOCUMENTS` no longer needs to
stand in for the time budget (the PDI-8 overlay cap of 100 can be lifted once
this release is deployed and a pass is observed within its budget).

### Operator CLI

```sh
X="PYTHONPATH=src python -m my_pa.bootstrap.project_document_content_writer"
$X status [--project-id prj_...]            # claim, outcome, generations, items, sizes
$X run-once --dry-run [--project-id prj_...] # build and validate; writes nothing, no lock
$X run-once --project-id prj_... --expected-database my_pa   # one real pass now
$X enable  --project-id prj_... --expected-database my_pa    # take the writer claim
$X disable --project-id prj_... --expected-database my_pa    # release it
```

One JSON line; refusals `target_mismatch`, `lock_held`, `not_found`,
`run_failed`. The worker logs one `pdi_content_writer.run` line per pass
(`published`, `idle`, `recovered`, `item_built`, `items_deferred`,
`write_budget_exhausted`, `invalidated_*`, `recovery_*`,
refusal codes), or `{"run_failed": 1}`.

### Stalls from unadmissible generations (WP-PDI-19)

Extraction of an unchanged source version is not deterministic under a pass
deadline, so a rebuild can produce fewer passages, or the same passages with
other gaps. Three rules keep that from stalling the head:

- **A row cites only the object's own metadata.** A rebuild whose version key
  is already stored is upserted with the stored `metadata_sha256`; one whose
  write-once folder is already on disk adopts that folder's `metadata.json`.
  A folder holding another object's metadata is the item's
  `item_failed_object_conflict` (never overwritten, never cited); the rest of
  the pass still publishes.
- **No regression supersession.** For the same drive, item, eTag, source
  SHA-256 and profile, a rebuild supersedes the valid object only when it is
  strictly more complete: a better coverage rank on its own; at an equal rank,
  no locator lost, no fewer passages or inspected units, and more of either.
  Otherwise the valid object stays (`items_kept`), no row is written and the
  build key is recorded `kept_not_more_complete` (`item_kept` on later passes;
  a new staged extraction is a new build key and is compared again).
- **Abandonment.** When the recovery admission of the writer's committed
  chain is refused with a terminal contract code (`object_mismatch`,
  `object_unknown`, `artifact_unreferenced`, `count_mismatch`, ...;
  `ABANDONABLE_REFUSALS`), the chain is marked `refused` in
  `project_document_content_writer_generations` (with the code; kept for
  audit, never admitted, never forgotten) and the pass plans over the active
  head: the next generation's predecessor is the last admitted publication and
  the pointer is compare-and-swapped over the refused one (the preimage is
  preserved as a file version). With nothing to publish the pointer is set
  back to the active head (`head_restored`). Counts: `recovery_<code>`,
  `head_abandoned`; a dry run shows `would_abandon` and the plan's
  `predecessor` and `abandoned` ids. Other refusals keep their backoff.

A generation id already recorded `refused` is never pointed at or admitted
again: the id covers the rows and the predecessor, so a pass that plans the
same rows over the same head reproduces it. That pass fails `refused_repeat`
(after pointing the pointer back at the head) and backs off until the inputs
change. Abandonment also requires the admission's recorded failure to name this
very pointer version and generation.

Readers of `CONTENT/manifest.json` other than the admission must tolerate the
pointer moving *back* to an older publication: `head_restored` re-points it at
the admitted head after abandoning a newer, refused generation (the replaced
pointer is preserved as a file version). Recovery runs at the project's next
due pass, after its backoff (up to `retry_max_seconds`, 24 h by default),
unless `run-once --project-id P` forces a pass now.

To clear a stalled project after deploying WP-PDI-19: apply `e3a91c6f2b47`
(operator authority), `run-once --dry-run --project-id P` (expect
`would_abandon`, `predecessor` = the active head), then
`run-once --project-id P --expected-database NAME` (bypasses the project's
backoff) and `status` (generations show one `refused`).

Migration `e3a91c6f2b47` recreates the two linearity indexes of the writer's
generations (one successor per predecessor, one first generation) with
`state <> 'refused'` added, so an abandoned record and its replacement can
share a predecessor. No column, no grant, no backfill; `SET LOCAL lock_timeout
'10s'`; the table holds tens of rows. The downgrade refuses while any `refused`
record exists. A release older than WP-PDI-19 forgets an unreached `refused`
record (its audit is then only the preserved pointer preimage) and, on its
next refusal of this kind, stalls again.

### New bytes under the same source version (WP-PDI-21)

SharePoint can change a file's bytes without a new eTag (Excel co-authoring
and metadata rewrites do). The admission refuses any CONTENT object whose
exact source version (drive, item, eTag) already has a stored object of other
source bytes (`source_version_conflict`), and before WP-PDI-21 such an item
was rebuilt into every generation, so every generation was refused and the
whole writer stalled (production, 2026-12-16 13:59 UTC onward: two Precon
workbooks blocked about a hundred other documents).

The writer now runs the admission's rule before building. Such a candidate is
**set aside**: recorded `failed` with reason `source_bytes_changed_same_version`
and no retry time (no item or writer backoff), left out of the generation, and
counted `item_set_aside_source_bytes_changed_same_version` in the pass log;
`status` shows it under `items` (`failed:source_bytes_changed_same_version`)
and `items_set_aside`. Everything else publishes. The item's old object is
invalidated as usual (`binding_bytes_changed`: its binding no longer verifies
those bytes), so stale content is not served. The check runs every pass: the
item publishes by itself once its eTag changes (the next SharePoint edit; a new
build key, and the stale set-aside record is forgotten) or once nothing stored
conflicts. The admission rule is unchanged and still refuses such an object.
Nothing needs an operator; to republish such an item sooner, make a real
change to it in SharePoint (a new eTag).

**Recovering the stall after deploying WP-PDI-21.** The stalled project holds
`refused` generations, one `committed` generation the admission refused (the
pointer names it) and a backed-off writer state (`failures` and
`next_attempt_at` up to `retry_max_seconds`, 24 h, ahead). The next pass
re-runs the recovery admission of the committed generation (refused again,
`recovery_source_version_conflict`), abandons it (`head_abandoned`; it is
marked `refused`), sets the items aside, publishes the rest over the last
admitted head and admits it (`published`); `failures` resets to 0. No row is
edited by hand. The scheduled worker takes that pass only once
`next_attempt_at` is due; to recover at once:

```sh
$X run-once --dry-run --project-id prj_...     # expect would_abandon, item_set_aside_*, predecessor = active head
$X run-once --project-id prj_... --expected-database my_pa   # bypasses the backoff
$X status --project-id prj_...                 # failures 0, items_set_aside, one more refused generation
```

### Enable and rollback

1. Apply `9c2e7a4d1b58` (operator authority). 2. Confirm the project's CONTENT
   root is in a `direct` workspace outside every mirror root, and that no other
   producer writes its `CONTENT/` (else `ownership_conflict`). 3. Enable the
   CONTENT kind (section 4), `enable` the claim, then `run-once --dry-run`.
4. `run-once --project-id ... --expected-database ...`, check `status`, then set
   `MY_PA_PDI_CONTENT_WRITER_ENABLED=true` on the cycles plane and restart.

Rollback: switch the step off, or `disable` the claim (the WP-PDI-2 pass then
admits the pointer as any producer's). Published generations stay valid and
admitted; nothing is deleted. Preimages of replaced pointers accumulate in the
workspace versions store. The downgrade refuses (`restrict_violation`) while
any writer row or pointer preimage exists.

## 11. Passage semantic index and hybrid search (WP-PDI-4)

What it does. A cycles-plane step embeds the current admitted passages of the
projects an operator enabled into the shared vector index (`knowledge.
embedding_chunks`, source kind `project_document_passage`), with the configured
local embed model (`MY_PA_LOCAL_MODEL_*`). There is no new vector engine and no
cloud model. `project_documents.content_search` then serves `semantic` and
`hybrid`:

* **Corpus.** The same guarded current passages lexical search reads (valid
  object, exact live INDEX eTag, current item, no withholding, CONTENT enabled,
  a native object's mirror binding still verified), under the same item and
  drive filters. A changed version, withholding, binding loss or disabled kind
  removes a passage from every answer at once, in the read query; the stale
  vectors are removed at the next pass.
* **Hybrid rule.** Every lexical hit (as `lexical` mode finds it) ranks above
  every semantic-only hit; the first 200 lexical hits are ordered by
  reciprocal-rank fusion of their lexical and semantic ranks (k = 60). Past
  200 the remaining lexical hits follow in lexical order (`retrieval:
  lexical`, paged through the lexical search), and semantic-only hits by
  cosine come only after the last lexical hit. A passage found only by meaning
  (in `hybrid` and in `semantic` alike) must still contain any query group
  that names a number (`E-101`, `RFI-012`); under `match: all` it must contain
  every required group. The answer names the constraint applied
  (`semantic_constraint`: `identifiers`, `all_required_groups` or null). Ties
  break by drive, item, version and passage. Pages continue across small
  differences in the query vector: the cursor binds the model, the normalized
  query text and the index's eligible/indexed counts.
* **Cost.** A semantic or hybrid query decodes at most 4000 chunks: first
  those of passages matching any query group (the GIN index), then the rest in
  the vector index's own key order; `semantic_candidates_truncated` warns when
  the bound cut the corpus. A `lexical` search never counts the live semantic
  coverage: its `semantic` block reports the last pass's counts (`counts:
  last_pass`); `semantic`, `hybrid`, `coverage` and `status` count live
  (`counts: live`), once per request. The query is embedded only for a
  project enabled with passages indexed by its last pass; otherwise the model
  is not asked (`semantic_not_enabled` / `semantic_not_ready`).
* **Evidence.** Each hit is the stored passage at its own locator. A semantic
  match's excerpt is the exact stored text at the matched chunk's offset
  (`matched_span`); `retrieval` is `lexical`, `hybrid` or `semantic`, with
  `lexical_rank`, `semantic_rank` and `semantic_score` (cosine).
* **Historical versions** are never indexed: semantic over `versions:
  historical` is refused (`semantic_current_versions_only`), hybrid falls back.

Readiness (`semantic_readiness` and the `semantic` block in `content_search`,
`coverage` and `status`, separate from content coverage and lexical readiness):

| Readiness | Meaning |
|---|---|
| `disabled` | The switch is off or no local model is composed (no index is read) |
| `not_enabled` | The project is not enabled for the index |
| `empty` | No current eligible passage |
| `not_ready` | Eligible passages, none indexed yet |
| `partial` | Some indexed (a budget-bounded pass); `semantic_partial_coverage` warns |
| `deferred` | Some missing and the last pass found the model unreachable |
| `ready` | Every eligible passage indexed under the configured model |

The block names the configured `model`, the `index_version`
(`pdi_passage_v1`), `eligible_passages` / `indexed_passages` (live, or the
last pass's for a lexical search: `counts`), and the project's own last pass
outcome, times and model runtime version.

Reason warnings when semantic cannot serve: `semantic_disabled`,
`semantic_not_enabled`, `semantic_not_ready`, `model_unavailable` (the query
could not be embedded in time), `semantic_current_versions_only`.

Model asleep. The pass ends at once with outcome `model_unavailable`; every
built vector is kept and still served; lexical is unaffected; only the pending
passages are retried next pass. There is no fallback model.

Changes. Only changed passages are embedded: a passage is indexed once per
(project, version key, ordinal, index version, model). A new eTag, profile or
variant is a new source; its chunk vectors are copied from an identical stored
text of the same Principal and model (`chunks_reused`) instead of re-embedded.
Changing `MY_PA_LOCAL_MODEL_EMBED_MODEL` re-embeds every enabled passage under
the new model at the next passes (old-model PDI rows are removed by that pass;
other kinds are untouched); readiness reads `partial` until it completes.
`runtime_version` is the Ollama server version the last embed reported, for
diagnosis only: the runtime exposes no model digest to this code, so a re-pull
under the same tag is **not** detected. After re-pulling the embed model under
the same name, rebuild: `disable`, `run-once` (removes the rows), `purge`,
`enable`, `run-once`.

Budget. Each pass takes pending passages round-robin across the enabled
projects (one per project in turn), so a large first build never starves a
small project. `MY_PA_PDI_SEMANTIC_MAX_CHARS` is checked before every model
call for the whole group about to be sent, so a pass never sends more than it
(one passage larger than the whole budget is sent alone, first in its pass).
Each project records its own outcome: `indexed`, `idle`, `budget_exhausted`,
`model_unavailable` (its own passages were pending when the model went away)
or `sources_failed`.

ANALYZE after a large first admission. The candidate and coverage queries
join the passage, object, current-item, binding and vector tables; with
statistics from before a large first CONTENT admission or first build,
PostgreSQL can pick nested loops that run for seconds. After a first
admission or build of more than a few thousand passages, run (operator
authority on production):

```sql
ANALYZE knowledge.project_document_content_passages,
        knowledge.project_document_content_objects,
        knowledge.project_document_current,
        knowledge.embedding_chunks;
```

### Settings (default off)

Lexical passage search needs no switch: it is gated by the CONTENT kind and
the reads' grants, and stays on.

| Variable | Default | Meaning |
|---|---|---|
| `MY_PA_PDI_SEMANTIC_ENABLED` | `false` | Run the step and serve semantic/hybrid; requires `MY_PA_LOCAL_MODEL_ENABLED` |
| `MY_PA_PDI_SEMANTIC_SECONDS` | `900` | Interval (60..86400), and once at start |
| `MY_PA_PDI_SEMANTIC_MAX_PASSAGES` | `2000` | Passages indexed per pass (1..100000) |
| `MY_PA_PDI_SEMANTIC_MAX_CHARS` | `2000000` | Characters sent to the model per pass (10000..100000000) |
| `MY_PA_PDI_SEMANTIC_MAX_SECONDS` | `120` | Wall clock per pass (10..3600) |

The remote (restricted) composition never serves semantic: its role has no
privilege on the vector index, so it answers `semantic_disabled`.

### Operator CLI

```sh
X="PYTHONPATH=src python -m my_pa.bootstrap.project_document_semantic"
$X status [--project-id prj_...]       # readiness, live counts, last pass; no model call
$X run-once --dry-run                  # pending/planned passages, chunks, chars; writes nothing
$X run-once --expected-database my_pa  # one real pass now, under the step lock
$X enable  --project-id prj_... --expected-database my_pa
$X disable --project-id prj_... --expected-database my_pa
$X purge   --project-id prj_... --expected-database my_pa  # disabled project only
```

One JSON line; refusals `target_mismatch`, `lock_held`, `not_found`,
`still_enabled`, `model_not_configured`, `run_failed`. `run-once` prints
`project_outcomes` (each enabled project's own outcome). The worker logs one
`pdi_semantic.run` line per pass (outcome, model, index version, project
count and counts: `sources_indexed`, `chunks_written`, `chunks_reused`,
`sources_removed`, `skipped_unavailable`, `budget_exhausted`, ...).

**A failed pass (WP-PDI-13).** An unexpected error is one line
`{"event": "pdi_semantic.run", "counts": {"run_failed": 1}, "stage": ...,
"error": ..., "cause": ..., "recorded": ...}`:

* `stage`: `sweep` (indexing), `record` (live coverage and the state write
  after the sweep) or `step` (outside the pass);
* `error`: the exception class name only, never its message;
* `cause`: a closed code. A database error's SQLSTATE names it:
  `db_statement_timeout` (57014, the step's 120 s statement timeout),
  `db_lock_timeout` (55P03), `db_deadlock` (40P01), `db_serialization_failure`
  (40001), `db_idle_transaction_timeout` (25P03), `db_too_many_connections`
  (53300), `db_connection_lost` (class 08), else `db_<sqlstate>`. Otherwise it
  is `model_<code>` (a local model error's closed code), `timeout` or
  `internal`;
* `recorded`: whether the failure reached the state rows.

The failure is recorded on every enabled project: `last_outcome` becomes
`run_failed_<cause>`, and `passes` and `failures` count up. Only those failure
fields are written: the eligible/indexed counts and the `model`,
`runtime_version` and `index_version` that measured them stay those of the last
good pass, so a failed pass after a model change never pairs the new model's
name with the old model's counts. Batches the sweep committed before failing
show in the counts at the next good pass. Both `status` (this CLI) and
`project_documents.status` show it. `run-once` prints the same fields with
`{"refused": "run_failed"}`.

**Wall budget in flight (WP-PDI-13).** The deadline is checked before every
embed call (the first of each batch too), and each call's timeout is the
shorter of `MY_PA_LOCAL_MODEL_TIMEOUT_S` and the time the pass has left. A call
cut short by the budget ends the pass `budget_exhausted` and skips nothing;
the pending passages wait for the next pass. Such a call fails inside the
adapter as `caller_timeout`, which leaves the runtime's cached probe as it was:
only a timeout at the adapter's own `MY_PA_LOCAL_MODEL_TIMEOUT_S` (or a
connection or HTTP error) marks the runtime down for the probe's TTL. The live coverage count and the
state write still run after the deadline (bounded by the statement timeout).

### Enable and rollback

1. Apply `5d8b1f3a6c92` (operator authority). 2. Confirm the local model is
   enabled and reachable for the embed model. 3. `enable` the project, then
   `run-once --dry-run` to see the size of the first build. 4. `run-once
   --expected-database ...`, check `status`, then set
   `MY_PA_PDI_SEMANTIC_ENABLED=true` on the gateway and the cycles plane
   and restart.

Rollback: switch off (semantic answers `semantic_disabled`, hybrid falls back
to labelled lexical; no vector is read), or `disable` the project (its vectors
go at the next pass, if the step still runs).

With the switch off, the step does not run: every `project_document_passage`
chunk row and every state row stays in the database, unserved. To remove one
project's rows: `disable` it, then `purge --project-id ... --expected-database
...` (deletes its chunk rows under every model and its state row, under the
step lock; refuses `still_enabled`). A remaining state row (even of a
disabled project) or chunk row blocks the downgrade of `5d8b1f3a6c92`, which
refuses with `restrict_violation`: purge every project listed by `status`
first.

## 12. Document families, typed relations and cross-domain links (WP-PDI-5)

PDI-PLAT-10 and PDI-PLAT-11, plan row REL-01. Revision `b7e3c1a9d4f2` adds
three derived, rebuildable tables: `project_document_relations`,
`project_document_family_members` and `project_document_relation_states`. The
pass (`application.project_document_relations`) reads, per registered project,
the current versions through the reads' query-time guard, their SHA-256 (a
`verified` mirror binding at that eTag, else the CONTENT object's source
digest), their admitted captured passages (CONTENT enabled only), the
project's known parties and the project's native records through the shared
vector index's source registry (messages by their WP-MPL Project, meetings,
notes, transcripts, constraints, tasks and schedule activities by their own
Project) and the project's commitments (`list_commitments` by Project). It runs the WP-PDI-11 deterministic rules over the passages, never a
model, and writes only the three relation tables. Nothing it finds creates,
updates or closes a commitment, decision, RFI, constraint or any other native
record.

### Vocabulary and status rules

| Type | Derived from | Status |
|---|---|---|
| `duplicate_bytes` | equal SHA-256 of two exact versions (any drives) | `verified` when both digests have a basis; never a family, never "same authority" |
| `references_document` | a safe web URL, a PDI document citation or a native record id written in the text (`explicit_*`) | `verified` |
| `references_document` | an identifier stated in another document's body, a unique exact file name or an identifier in a native record | `candidate` |
| `possible_same_family` | two members of one family (at most 20 members per family get pairs) | `candidate` |
| `alternate_representation` | a PDF and a workbook/document/drawing of one family | `candidate` |
| `revision_of` | ordered revision labels (all numbers or all single letters) in one family, newer to older | `candidate` |
| `response_to` | a document named as a response stating an RFI number, to that RFI's family | `candidate` |
| `package_contains_role` | two or more WP-PDI-11 roles inside one document; the target is a role, not a file | `candidate` |
| `related_scope` | a known party (entity) or a schedule activity code in the content | `candidate` |
| `supersedes` | never derived (a document cannot state its own authority) | - |

Families: an identifier the document states as its own (drawing, RFI,
submittal or change order number in the head passages or in the file name),
else the normalized name stem in the same folder. A title alone in different
folders never makes a family, but a stated identifier (drawing number, RFI
number, ...) in the name alone does place a version in that identifier's family
as a `candidate`, across folders. Equal bytes never make a family. Membership
is never `verified`: an RFI, a transmittal or a markup states a drawing number
exactly as the drawing does, so every membership is a `candidate` (reason
`content_and_name_agree` when both agree), `rejected` when the name's identifier
is contradicted by the content's, and competing own identifiers keep every
membership marked `conflict`. No `latest` or `controlling` member is
ever chosen; file modification is never an issue date.

`stale`: a live row whose endpoint version, captured content, digest evidence,
native record version or known party no longer holds now (computed on every
read), or that a pass no longer derives although it answers for it (the
layout's rows on every pass, a content row when the pass read its source whole;
`no_longer_derived`, `rules_changed`), or whose endpoint is no longer current. A pass also refreshes a
re-derived row's evidence, confidence, basis, revision, content basis, family
and rules version, and makes a re-derived `stale` row live again.

Retention: rows are never deleted. Each pass loads only the live rows of the
project and looks up any other derived row by id, so stale and rejected rows
cost storage, not pass time; they accumulate with every changed version. The
pass reports `relations` and `memberships` counts in `status`; an operator who
decides to prune stale rows does it by explicit SQL on the three tables (no
automated deletion exists).

### Read-time guard and disclosure

A withheld or unknown other document hides the row. A native record is shown
only when the caller may read its id kind (the WP-CITE `KIND_READS` rule), it
resolves to a citation and it is still current in this very project; else the
row is hidden and never counted. A meeting note is cited by its meeting, but
is shown only when the caller may also read meeting notes
(`meetings.notes.versions`), never on `meetings.read` alone. A commitment needs
`commitments.read`. A family is resolved, and its key shown, only through a
member the caller may see (not withheld; passage-based only while CONTENT is
enabled): a family with no such member is `not_found` exactly as an unknown id,
and member counts and `members_truncated` count visible members only. When the
row scan bound (`scan_bounded`) is reached, the cursor continues after the last
row scanned (an opaque relation id, or a visible member) so the caller can page
past rows it may not see. Cross-project relations are not derived at
all: the pass reads only this project's records, and a record id of another
project in a document is dropped (`out_of_scope_reference`, a pass count only).
While CONTENT is disabled for the project no row with passage evidence is read.
Evidence shows passage ordinal, locator and span, never quoted text.

### Settings (default off)

| Env | Default | Meaning |
|---|---|---|
| `MY_PA_PDI_RELATIONS_ENABLED` | `false` | the cycles step; the two reads need no switch and answer `relations_not_built` until a pass ran |
| `MY_PA_PDI_RELATIONS_SECONDS` | 3600 | step interval |
| `MY_PA_PDI_RELATIONS_MAX_DOCUMENTS` | 20000 | pacing: versions one pass reads whole per project |
| `MY_PA_PDI_RELATIONS_MAX_CHARS_PER_DOCUMENT` | 200000 | the rules' read window (captured characters): a longer version is read in more windows, never cut |
| `MY_PA_PDI_RELATIONS_MAX_TOTAL_CHARS` | 50000000 | pacing: characters one pass reads per project (at least one whole version or record) |
| `MY_PA_PDI_RELATIONS_MAX_NATIVE_PER_KIND` | 5000 | pacing: native records of one kind one pass reads whole per project |
| `MY_PA_PDI_RELATIONS_MAX_NATIVE_CHARS` | 20000 | the identifier rules' read window over a native record (the record is read whole) |
| `MY_PA_PDI_RELATIONS_MAX_SECONDS` | 300 | pacing: pass wall clock from its start, checked before each project and between the versions and records of a window |

**Complete, resumable sweeps (WP-PDI-24).** Nothing is cut: the owner policy
is that budgets, time and memory pace the work and never drop it. Before
WP-PDI-24 the character and record budgets cut text, a row touching a cut
version or native kind was never settled, and a truncated pass recorded its
digest as a success, so every later pass with the same probe answered
`unchanged` and never read or settled anything again (production, TBRR:
`unchanged` + `truncated`, 9,353 of 17,857 relations and 3,475 of 8,184
memberships unsettled, 6,144 of 12,571 versions cut).

Each pass first runs a cheap change probe: every current version and its
metadata, eTag and digest, the guarded current content object versions (no
passage row is read), every native record id and version, and the known
parties, digested with the rules version and the two read windows (not the
pacing settings). A project whose last sweep is complete (`truncated` false)
and whose probe is unchanged records `unchanged` and reads no text. Otherwise:

1. **Layout, every pass, whole.** Every version's head passages (the first 3,
   streamed one version at a time), names, paths and digests, and the schedule
   activities' codes, give every membership and every family, revision,
   duplicate and response relation. Memberships therefore settle on every pass.
2. **Window, resumable.** From the stored cursor the pass reads whole versions
   in key order, then whole native records in kind and id order, and derives
   their content relations (identifier references, explicit URLs and record
   ids, activity codes, known parties, roles; every native-sourced relation). A
   version is read as a stream of passages through a rules window of
   `MAX_CHARS_PER_DOCUMENT` characters (whole passages; one window held at a
   time), a native record whole. The window stops, between units only, once the
   pass's wall clock (`MAX_SECONDS` from the pass's start), characters
   (`MAX_TOTAL_CHARS`), versions (`MAX_DOCUMENTS`) or records of one kind
   (`MAX_NATIVE_PER_KIND`) is spent, and always after at least one unit.
3. **Apply.** Derived rows are inserted or refreshed; a live row the pass
   answers for (the layout's, or sourced at a unit of the window) that is no
   longer derived, or whose endpoint is no longer current, becomes `stale`.
   Rows sourced outside the window keep their state until their window.
4. **Record.** The sweep's end records `derived` (`truncated` false); otherwise
   `resuming` with `truncated` true, the cursor in `documents` and
   `native_records` (versions and records settled) and the sweep's starting
   digest. A same-digest pass after a partial one resumes; it never answers
   `unchanged`. A sweep is never restarted by an input change: its cursor is
   clamped to the current inputs, and a pass that sees a probe other than the
   sweep's records the sweep as *dirty* (a digest no probe can equal), so once
   it ends the next pass starts a new sweep. That also reads any version a
   deletion moved past the cursor, even if the inputs later return to the
   sweep's starting state. `rebuild`, a rules change, or a state written before
   WP-PDI-24 (`unchanged`/`partial` with `truncated`) start a new sweep from the
   first version.

**Failures.** A version or record whose own data the rules cannot read (any
error while its text is scanned, its head is read, or it is laid out) is named
unreadable (`units_unreadable`, and its id in the pass report's `unreadable` and
the `pdi_relations.run` line) and the pass goes on; its stored rows keep their
state. Such a rule error is deterministic, so it stays unreadable for this rules
version (no endless re-sweep), and `status` keeps counting it
(`units_unreadable` for the last sweep).

A store or stream error while content is read fails the whole pass (`failed`,
cursor kept). It counts toward a unit only when it was raised while that unit's
text was read; a probe or write failure never does. The stored outcome code
carries the count and an opaque 10-hex tag of the unit (`failed_u<n>_<tag>`,
plus `_s<tag>` the unit a sweep last skipped, `_h<tag>` one tag for the set of
versions whose heads a sweep last held, `_r<k>` units unreadable this sweep and `_e<m>` heads the
last pass could not read; at most 60 characters). The skip and the held head
are remembered separately, so one never makes the other re-sweep forever.
While a tagged unit lies ahead, passes read one unit per stream, so a failure a
whole fetch batch suffered is traced to the unit that causes it (a batch-only
failure never blames a unit: read alone, every unit passes). After 3 failures
in a row at one unit the next pass stops just before it, so the sweep resumes
exactly there; a resumed pass with that very unit (matched by its tag, never by
position) at its cursor reads it alone, and if that fails too the following
pass skips it. A sweep that skips a unit is recorded *dirty*, so the next sweep
reads that unit again; skipped again by that sweep (the same tag), the gap is
final: the sweep records the inputs' own digest, later passes answer
`unchanged`, and the unit stays named (pass report and log ids) and counted
(`status` `units_unreadable`). Any input or rules change starts a sweep that
tries it once more. `status` shows `unit_failures` and `stuck_at` (the failing
unit's id, resolved from the tag) while a unit holds the sweep. The ids are in
pass reports and logs, not stored: the state row has no column for them.

Heads are read in their own transactions. Should the store fail on them, the
pass reads each half again in its own transaction down to the single versions
it fails on, wherever they are (two bad versions side by side are both found).
Each is *held*: its head is left out of that pass (named, counted in `_e<m>`),
every stored row and membership with it at either end keeps its state (neither
refreshed nor made stale: the layout ran without that head), its content is
still read, and the sweep is recorded dirty so the next sweep reads its head
again; lost again by that sweep (the same set of versions: the tag covers the
whole held set, so a version newly held gets its own retry sweep), the gap is
final until the inputs change, like a skipped unit. A sweep
that fits in one pass therefore goes final after two consecutive passes that
hold the same head. More held heads than bad rows explain (over 8, or 3 or
more that are over half the project's versions), or a pass out of time while
halving, is a store-wide fault: the pass fails (no unit counted, nothing
staled, cursor kept) after a bounded number of reads. It shows as its own
cause: the code is `failed_..._e<n>` (`n` heads held when the pass gave up),
`status` says `heads_store_wide: true`, and the pass report and
`pdi_relations.run` line count `heads_store_wide` and `heads_held` and name the
first 8 held versions by id. A project of one
or two versions cannot tell a bad row from a store fault: its failing heads are
held. A layout failure that no single version explains, or a store failure
outside any unit (the probe, the activity or party reads, the write), is
store-wide too: every pass fails until the
store is mended; `pdi_relations.run` and `status` (`last_outcome`, `failures`)
show it, and it needs an operator.

Progress is visible: each pass counts `documents_scanned`,
`native_records_scanned`, `documents_settled`, `documents_remaining`,
`native_records_remaining`, `chars_read`, `passes_remaining` (the remaining
units over this pass's units), `sweep_resumed` and `sweep_restarted`, plus
`relations_live` and `memberships_live`; `status` shows `sweep` (`complete` or
`resuming`), and the versions and native records current and still to read. A
project stuck in `resuming` with an unmoving `documents_remaining` is a failure
to investigate (`failures` counts it).

Memory: one rules window of passages (at most `MAX_CHARS_PER_DOCUMENT` plus one
passage of at most 20,000 characters) and one fetch of 100 passage rows, one
batch of 50 native records (each whole), plus every version's metadata and head
facts (identifiers only, no text) and the relations of one window. Time: the
layout (every head) on every pass, then the window up to `MAX_SECONDS`; one
version or record is never split, so a single very large one can overrun the
budget by its own read time.

Bounds that remain, by rule rather than budget: a family of more than 20
members keeps its memberships without pairwise rows (`family_pairs_skipped`,
counted once per family); an equal-digest group pairs its first 20
(`duplicate_group_cut`, once per group); one reference resolves to at most 10
targets (`reference_targets_cut`, once per cut reference). They bound quadratic
fan-out, not reading. The relation rules read every identifier (the WP-PDI-11
classification keeps its own 50-per-document cap; the relation scan does not).

**The reads' readiness block** (`project_documents.related`, `.family`,
`.coverage`; additive keys): `readiness` stays `ready` while a sweep resumes
(stored rows keep serving under the read-time guard), and `sweep` says
`complete` or `resuming`, with `documents_settled`, `native_records_settled`,
`documents_total` and `native_records_total` (the totals are counted only
while a sweep resumes). While resuming, the existing `documents` is the
versions settled so far, `truncated` is true and `generation` is the sweep's
digest (dirty when the inputs changed during it).

Measured (synthetic, throwaway Postgres, after `ANALYZE`): 10,002 current
versions, 600 with captured content (3 passages each): first pass 3.3 s
(2,898 relations, 4,856 memberships), an unchanged pass 0.13 to 0.21 s (probe
only, no text read), a pass after one eTag change 1.0 s, the next unchanged
pass 0.14 s. Without fresh planner statistics the unchanged pass took 5.6 s:
keep autovacuum on for the catalog tables.

### Deferred (PDI-PLAT-11 v1 scope)

- Project reports and decisions as native endpoints: deferred.
- Cross-project relations: deferred; v1 derives within one project only.
- Activation (switch on in production): WP-PDI-8; the switch defaults off.

### Operator CLI

```text
PYTHONPATH=src python -m my_pa.bootstrap.project_document_relations status [--project-id PRJ]
PYTHONPATH=src python -m my_pa.bootstrap.project_document_relations run-once --dry-run [--project-id PRJ]
PYTHONPATH=src python -m my_pa.bootstrap.project_document_relations run-once --expected-database NAME
PYTHONPATH=src python -m my_pa.bootstrap.project_document_relations rebuild --project-id PRJ --expected-database NAME
```

`run-once` skips a project whose last sweep is complete and whose inputs digest
is unchanged (`unchanged`) and resumes an unfinished sweep; `rebuild` starts a
new sweep anyway. Both take the step lock (`lock_held`). Output
is ids and counts only; failures print one closed code.

### Enable and rollback

1. Apply `b7e3c1a9d4f2` (operator authority). 2. `run-once --dry-run` to see
   sizes. 3. `run-once --expected-database ...`, check `status` and a
   `project_documents.related` read. 4. Optionally set
   `MY_PA_PDI_RELATIONS_ENABLED=true` on the cycles plane and restart.

Rollback: switch off (no new derivation; the reads keep serving the stored rows
under the read-time guard). The downgrade of `b7e3c1a9d4f2` refuses with
`restrict_violation` while any relation, membership or state row exists; an
operator who decides to remove them deletes the three tables' rows explicitly
first (no automated deletion exists).

## 13. Project documents in retrieval, context and meeting prep (WP-PDI-6)

PDI-PLAT-15, PDI-PLAT-16 and PDI-PLAT-17, plan row CTX-01. Revision
`e2a7c4f9b1d6` widens `context_run_items` for the `project_document` plane. One
switch, `MY_PA_PDI_CONTEXT_ENABLED`, defaults off; off, every surface below
answers exactly as before WP-PDI-6.

Every path runs the same guarded `project_documents.*` reads (owned and
registered project, permission and disclosure checks, exact current version)
inside the caller's unit of work, under the caller's own grants
(`application.project_document_context`). Nothing re-implements retrieval, and
the standalone `project_documents.*` reads are unchanged.

### Opt-in surfaces

| Surface | How a caller opts in | Answer |
|---|---|---|
| `knowledge.semantic_search` | `source_kinds: ["project_document_passage"]` and `project_id` | passages of that project's exact current versions; semantic only with `MY_PA_PDI_SEMANTIC_ENABLED` and a ready index, else a separate `project_document_fallback_hits` list labelled `lexical_fallback` (never scored, never mixed in) |
| `context.prepare` | `requested_planes` names `project_document` and `subject_hints` names exactly one `prj_` | items of plane `project_document` (authority `project_document_capture`), and a `project_document` summary: relations (candidates only), conflicts, changes, coverage |
| `prep.plan.read` / `.refine` | the switch (the Meeting's Project) | a `project_documents` section (below) |
| `prep.run.submit` | evidence `{kind: project_document, project_id, drive_id, item_id, source_etag, locator?}` | stored only if it is the caller's project's exact current version |

A request that does not name the kind or the plane gets today's answer: the
default kind set never holds `project_document_passage`, and the plane is
never in the considered set. Naming the kind without `project_id` is
`invalid_request` (`project_id`); naming it with the switch off excludes it as
`not_served`.

### Evidence rules

- A passage is `source_passage_as_captured` (`content: read_passage`) with its
  version key, locator, ordinal and a bounded excerpt. A metadata hit is
  `indexed_metadata` (`content: metadata_only`): no excerpt, and in a context
  item the text starts `Catalog metadata only, content not read:`.
- Only `current_exact_version` hits are kept; a historical or stale one is
  dropped and counted (`not_current_dropped`).
- One passage (drive, item, version key, ordinal) is listed once across
  queries; identical text inside one version once; a metadata hit for a
  version that already has a passage is dropped.
- Bounds: 6 queries; 8 passages (max 20) and 4 metadata entries (max 10);
  600 characters per excerpt (400 in `context.prepare`), 6,000 in total; 3
  relation subjects of 10 relations each; 10 changes.
- Relations and families are `candidate_only` (`not_an_approval`); conflicts are
  `competing_versions_in_evidence` and `family_identifier_conflict`.
- `context_run_items.project_document_ref` stores the cited version's ids as
  canonical JSON, never text (2,048 characters at most).

### Meeting prep

The `project_documents` section searches the plan's first six topics (meeting
title, refine terms, carried items, identifiers), lexical unless the PDI-4
switch and the plan's topic vectors allow hybrid. It carries the evidence
refs, each labelled against the previous plan version (`new`,
`changed_version`, `unchanged`), the documents no longer selected, the document
changes since the previous plan's INDEX publication, the unresolved decision
topics (`pending_decision`, `unresolved_topic`) with their evidence refs,
conflicts and a token estimate. An unchanged evidence basis keeps the
previous section verbatim, so a repeated read mints no plan version; when
another part of the plan forces a version, the labels are computed again
against that previous version (`since_prior_plan.labels_relative_to_version`).
A document no longer selected is named only while the caller can still read
it; a withheld, revoked or gone one is counted
(`no_longer_selected_unreadable`), never named. `citable` says whether the
caller holds `project_documents.read` (needed to cite a ref at
`prep.run.submit`). A caller without the reads gets `state: not_granted`; an
unregistered project `not_registered`; a Meeting without a Project
`no_project`; a failed read `unavailable` (a refusal) or `internal_fault` (its
savepoint rolled back; the rest of the plan, and in `context.prepare` the
other planes, are kept). The section is held to 48 KiB (relation rows 10 of
each kind, strings 600 characters, then details, excerpts and finally the
evidence dropped, named in `truncated`), and drops to `state: truncated`
should the plan still exceed its 256 KiB ceiling. Nothing writes a project
record.

`prep.run.submit` refuses a `project_document` ref with the switch off or
without `project_documents.read` (`invalid_request`, `evidence_kind`); a ref
of another project than the Meeting's, an unknown, foreign or withheld one, or
a `locator` with no captured passage of that version (`not_found`,
`evidence_id`, one answer); and a superseded version (`conflict`,
`evidence_id`), storing nothing. The ref renders as the PDI citation.

### Disclosure

PDI metadata and passages stay `private_local` and `cloud_eligible: false`;
the context summary says so. No grant was added or redefined: a remote caller
needs its own `project_documents.search` / `.content_search` (plane, kind and
plan section) and `project_documents.read` (submit check) grants.

### Settings (default off)

| Env | Default | Meaning |
|---|---|---|
| `MY_PA_PDI_CONTEXT_ENABLED` | `false` | serve the opt-in kind, the context plane, the prep section and the prep evidence kind |

### Measured (synthetic, throwaway Postgres, laptop)

Three prep use cases (`tests/database/test_pdi_context_evaluation.py`), lexical,
expected evidence written from the fixture: recall 1.0 and precision 1.0 in
each; gathering median 55 to 96 ms; excerpt cost 19 to 35 tokens; whole plan
section 1,040 to 1,300 tokens.

### Enable and rollback

1. Apply `e2a7c4f9b1d6` (operator authority). 2. Set
   `MY_PA_PDI_CONTEXT_ENABLED=true` on the gateway and restart. 3. Check a
   `context.prepare` with `requested_planes: ["project_document"]` and one
   `prj_` hint.

Rollback: switch off (all four surfaces answer as before). The downgrade of
`e2a7c4f9b1d6` refuses with `restrict_violation` while any context run item of
the plane exists; nothing is deleted automatically.

## 14. Release readiness, recovery, retention and the PDI-8 activation (WP-PDI-7)

This section consolidates sections 1 to 13 for one release and adds the
WP-PDI-7 surfaces. It is **UNEXECUTED / OPERATOR-GATED** like the rest: it
authorizes no migration, switch, registration or grant. The requirement-to-test
trace is `docs/plans/pdi/PDI-requirements-traceability.md`.

### Versions and prerequisites

* **Code:** the integrated PDI branch at the commit the Manager deploys. Record
  `git rev-parse HEAD` and the image tag in the release note.
* **Database:** read the deployed head first (`alembic current` on the target).
  The PDI revisions, oldest first. Other work packages' revisions sit between
  them in the one linear chain (for example `8775d17c3ec0`, WP-CITE). Each is
  additive, and each downgrade refuses (`restrict_violation`) while its state
  exists:

  | Revision | WP | Adds |
  |---|---|---|
  | `02b6d8252972` | PDI-1 | registrations, kind states, admissions, heads, items, enrichment, current |
  | `b6f5f28938dd` | PDI-2 | CONTENT kind, objects, passages, checkpoints |
  | `f7c3a9d1e2b4` | PDI-3 | the eight reads and their purpose |
  | `2f7152aa90da` | PDI-9 | mirror roots and bindings |
  | `6a1d0c3e9b47` | PDI-10 | extraction jobs and staged passages |
  | `8e4b2d7c1f35` | PDI-11 | classification jobs and values |
  | `9c2e7a4d1b58` | PDI-12 | CONTENT writer state and items |
  | `5d8b1f3a6c92` | PDI-4 | passage semantic index |
  | `b7e3c1a9d4f2` | PDI-5 | relations, memberships, relation state |
  | `e2a7c4f9b1d6` | PDI-6 | the `project_document` context plane |
  | `3f8a6d2c9e17` | PDI-13 | stored passage `search_vector` (GIN), projection index by version |

  WP-PDI-7 adds **no migration**. Take a `pg_dump` of the canonical database
  before `alembic upgrade head`; the downgrade guards mean a rollback is a code
  and switch rollback, not a schema rollback, once state exists.
* **Image:** the app image must carry Tesseract (PDI-10). The local model
  runtime is reused through `MY_PA_LOCAL_MODEL_*`; nothing here adds a service.

### Switches, defaults and enable order

Every switch defaults off. The order below is the safe default; it is not a
chain in which each switch needs the one before. The real dependencies are in
the `Needs` column: relations need only an admitted INDEX, the context switch
needs only the granted reads, semantic needs an admitted CONTENT head (from
switch 5 or a producer) and the local model, and the CONTENT writer needs staged
extraction (classification values are carried only when present).

| # | Switch | Default | Plane | Needs |
|---|---|---|---|---|
| 1 | `MY_PA_PDI_ADMISSION_ENABLED` | `false` | cycles | migration; `register` and `enable` per kind (section 3) |
| 2 | `MY_PA_PDI_MIRROR_RECONCILE_ENABLED` | `false` | cycles | an admitted INDEX; `work` workspace; mirror `register` + `enable` (section 7) |
| 3 | `MY_PA_PDI_EXTRACTION_ENABLED` | `false` | cycles | 2; Tesseract in the image (section 8) |
| 4 | `MY_PA_PDI_CLASSIFICATION_ENABLED` | `false` | cycles | 3 (section 9) |
| 4a | `MY_PA_PDI_CLASSIFICATION_MODEL_ENABLED` | `false` | cycles | 4 and `MY_PA_LOCAL_MODEL_ENABLED` with the judge model present |
| 5 | `MY_PA_PDI_CONTENT_WRITER_ENABLED` | `false` | cycles | 2 and 3 (verified bindings, staged extraction); CONTENT kind enabled and the writer claim; 4 optional (section 10) |
| 6 | `MY_PA_PDI_SEMANTIC_ENABLED` | `false` | gateway and cycles | an admitted CONTENT head; **`MY_PA_LOCAL_MODEL_ENABLED=true`** with the embed model present (settings refuse to load without it) (section 11) |
| 7 | `MY_PA_PDI_RELATIONS_ENABLED` | `false` | cycles | 1 only (an admitted INDEX); CONTENT for passage evidence (section 12) |
| 8 | `MY_PA_PDI_CONTEXT_ENABLED` | `false` | gateway | the eight reads granted (section 13); no other PDI switch |

Budgets and intervals are in each section's settings table. Every step runs
under its own advisory lock and interval, so one step's failure never stops
another, and each pass logs one counts-only line (`pdi_admission.run`,
`pdi_mirror.run`, `pdi_extraction.run`, `pdi_classification.run`,
`pdi_content_writer.run`, `pdi_semantic.run`, `pdi_relations.run`). A failed
pass logs `{"counts": {"run_failed": 1}}` and nothing else.

### Status: the source pointer versus native readiness

`project_documents.status` carries a `consumers` block that keeps every
consumer apart. The CLI `status` prints the same block, except `semantic` and
`context`, which the CLI cannot see (it composes no embed model and no gateway
switch): it lists them in `gateway_only`; read them from the MCP status or the
semantic CLI `status`.

* `admission.<kind>`: `readiness` (`ready`, `stale`, `failed`, `not_admitted`
  or `superseded`), `last_attempt_utc`, `last_success_utc`,
  `pending_reason`, `failure_code`, `next_attempt_utc`. A pointer that is
  `changing` (rewritten, not yet stable), `not_published` or `unavailable`
  after activation reads `stale`, never `ready`: the last good head stays
  served, and every read and the context plane add the `<kind>_stale` warning
  (a zero-hit answer explains `stale`, never a plain `no_match`).
* `mirror`: the mirror coverage readiness (section 7).
* `extraction`, `classification`: job counts by status, the closed
  reasons of unsettled jobs, `last_attempt_utc`, `last_success_utc`,
  `next_retry_utc`, and `readiness` (`not_started`, `pending`, `blocked`,
  `degraded`, `ready`). Counts are jobs (one per distinct bytes and profile),
  not files. Extraction is `blocked` when the only waiting jobs are deferrals
  no retry moves (`blocked_by_reason`: `ocr_engine_unavailable`,
  `exceeds_file_byte_limit`, or no retry time); install the engine or raise the
  limit. Classification also reports `model_readiness` (`not_requested`,
  `pending`, `degraded`, `ready`) and folds it in: model work waiting or
  retrying keeps the queue `pending`, an exhausted or bad-output model stage
  makes it `degraded`.
* `content_writer`: `not_claimed`, `not_started`, `retrying` (with the
  failure code and next attempt) or `ready`, with the last publication written
  and admitted.
* `semantic`, `relations`: their readiness, last outcome and last success.
* `context`: `enabled` or `disabled` from the gateway switch (`unknown` where the
  switch is not composed).

The source side (what the producer published) is `kinds.<kind>.pointer_state`.
Native readiness is the `consumers` block. Neither one implies the other.

### Replay, retry, checkpoint and rebuild

```text
PYTHONPATH=src python -m my_pa.bootstrap.project_documents retry           --project-id prj_... --kind content --expected-database my_pa
PYTHONPATH=src python -m my_pa.bootstrap.project_documents checkpoint      --project-id prj_... --expected-database my_pa
PYTHONPATH=src python -m my_pa.bootstrap.project_documents rebuild-content --project-id prj_... [--full] --expected-database my_pa
```

* `retry` clears a unit's backoff; the next `run` re-reads the same pointer. It
  takes no lock (it only resets the unit's retry state) and refuses only
  `target_mismatch`.
* `checkpoint` writes a replay checkpoint at the active CONTENT head, verified
  against a full replay from the admitted refs. Nothing immutable is rewritten.
  It prints `outcome`: `written`, `already_at_head` (idempotent, nothing
  written) or `no_content_head` (`checkpoint` is `null`).
* `rebuild-content` rebuilds the current CONTENT projection from the admitted
  generations (from the last checkpoint, or from the root with `--full`) and
  prints `rebuilt_objects`. It reads only admitted, immutable refs.
* `checkpoint` and `rebuild-content` refuse `target_mismatch` against another
  database and `lock_held` while the admission step holds its lock. A restart resumes from durable state: backoff,
  failure codes and the last good head survive it.
* Semantic and relations replay with their own `run-once` (and the relations
  `rebuild`). Extraction and classification retry by their own backoff; a
  profile or classifier version bump requeues only that work.

### Retention and revocation

```text
PYTHONPATH=src python -m my_pa.bootstrap.project_documents retention --project-id prj_... [--policy preserve]
```

This is a **dry-run only**, read-only report: rows retained per PDI table,
admissions by state, generations since the last checkpoint (a checkpoint is
recommended past 50), stale and invalidated objects. The only policy is
`preserve`, and `deletable` is always empty. Any other policy refuses
`policy_not_approved`. No PDI code deletes catalog rows, admissions, objects,
passages, preimages or producer artifacts. A deleting policy needs an operator
decision and a later work package. The policy is checked before anything is
read. The counts cover every `knowledge.project_document_*` table; PDI semantic
chunks live in the shared embedding chunk store (source kind
`project_document_passage`), are derived and rebuildable, and are counted by the
semantic `status`, not here.

Revocation is the producer's withholding invalidation (sticky for current and
history), a mirror root `disable` (its bindings become `revoked`), or a writer
claim `disable`. Each one takes the evidence out of every read, search, context
and prep surface at once, and the stored rows stay for audit. There is no
operator withhold CLI (a tracked follow-up).

### Safe suspend, re-enable and rollback per consumer

| Consumer | Suspend | Effect | Re-enable |
|---|---|---|---|
| admission (one kind) | `project_documents disable --kind K` | the last good head stays served; nothing is re-read | `enable --kind K`; the next pass catches up |
| admission (all) | `MY_PA_PDI_ADMISSION_ENABLED=false` | no pass runs | switch on |
| mirror | switch off, or mirror `disable` per root | no pass; `disable` revokes the root's bindings | switch on or `enable` (re-hashes) |
| extraction, classification | switch off (or the model stage only) | queued work stays and resumes | switch on |
| CONTENT writer | switch off, or claim `disable` | published generations stay admitted | switch on or claim `enable` |
| semantic | switch off, or semantic `disable` per project | hybrid falls back to labelled lexical | switch on; unchanged passages are not re-embedded |
| relations | switch off | stored rows keep serving under the read-time guard | switch on, or `rebuild` |
| context | switch off | all four surfaces answer as before | switch on |

A code rollback is safe with every switch off: the old code ignores the new
tables. No producer pointer is ever rolled back, and native failure never
starts a SharePoint index or enrichment run.

### Monitoring and performance

* Watch the counts-only lines above and the `consumers` block. `degraded` or
  `retrying` names its reason. A `pdi_semantic.run` `run_failed` line names
  its stage, error class and cause (section 11); the other steps' `run_failed`
  lines name nothing, so inspect `status` for the code.
* **Lexical passage search latency (WP-PDI-13, E4).** Revision `3f8a6d2c9e17`
  adds a stored generated `search_vector` on
  `project_document_content_passages` (the same expression as the WP-PDI-3
  expression index), a GIN index on it, and
  `project_document_content_current_by_version`. The search matches in a
  materialized CTE through that GIN index first, ranks the stored vectors and
  seeks the projection by version. Before, it could parse every passage's
  text per query and scan the projection's key range once per match. Synthetic
  production scale (38,400 passages of about 2,260 characters, 50,000
  extraction passages, 20 queries end to end): see the WP-PDI-13 handoff for
  before/after p50/p95/max. Broad queries (a term in most passages) still rank
  every match; expect about 1-1.5 s at that scale. The upgrade rewrites the
  passages table once under `ACCESS EXCLUSIVE` (`lock_timeout` bounds only
  acquiring the lock, not holding it): on a 38,710-row synthetic table the
  column took about 31 s and the GIN build about 9 s, so expect a minute or
  more of blocked passage reads and writes. Take the dump first, stop the PDI
  steps (CONTENT writer, semantic, relations) for the upgrade, and run
  `ANALYZE` after it. The old expression index
  `project_document_content_passages_search` is unused now and kept only
  because the revision is additive.
* Run `ANALYZE` on the `knowledge` schema after a large first admission, mirror
  pass or relations pass. Without fresh statistics the unchanged relations pass
  went from 0.13 s to 5.6 s at 10,000 versions (section 12).
* Measured synthetic costs are in the WP-PDI-7 handoff. Real costs are a PDI-8
  output.

### Benchmark (section 13.1): the PDI-8 live run

The harness is `my_pa.bootstrap.project_document_benchmark`. It is read-only:
every case runs in a transaction the database itself enforces `READ ONLY`
(any write fails), and it is rolled back. A v1 key makes no model call, so its
`content_search` and `context` cases answer lexically (a `hybrid` or `semantic`
case reports its labelled lexical fallback in `mode_applied`); for v2 keys and
semantic runs see step 5 and the v2 section below.

1. The owner writes the frozen expectations file
   (`pdi-benchmark-expectations-v1`, same shape as
   `tests/fixtures/pdi_benchmark_synthetic_expectations.json`) with
   `"verified_by": "owner"`: per case, the category, surface (`search`,
   `content_search`, `context`), query, exact expected `drive_id`, `item_id`,
   `source_etag` and locator, forbidden refs (stale, withheld, revoked) and
   expected unknowns. Forbidden reasons are closed: `stale` (never served *as
   current*), and `withheld`, `revoked`, `out_of_scope`, `another_project`
   (never served at all, whatever the label). Pin `corpus.publications` to the
   active publication IDs of **all three kinds** at freeze time: an owner file
   that does not is `unpinned` and fails `corpus_pinned`. Every category needs
   at least one case with expected refs, or `categories_covered` fails. Keep the
   file outside git (it holds real IDs).
2. Run on the target, against the frozen heads:
   `PYTHONPATH=src python -m my_pa.bootstrap.project_document_benchmark --expectations FILE --project-id prj_... --expected-database my_pa`
3. The report is JSON: `corpus.state` (`frozen`, `live_changed` with the
   kinds whose heads moved, or `unpinned`), per-case recall at 5 and 10
   (de-duplicated by exact version, divided by `min(expected, k)`), locators,
   version errors, unsupported assertions, forbidden served, scope violations,
   response characters, tokens (characters / 4) and latency; totals with
   `cases_missing_expected` and `unscored_cases`; and the gates
   (`no_forbidden_served`, `no_scope_violations`, `no_unsupported_assertions`,
   `exact_version_labels`, `responses_within_budget`, `no_errors`,
   `categories_covered`, `corpus_pinned`). It holds IDs, codes, counts and
   timings only.
4. Recall and latency targets are set from this first baseline by the operator,
   not in advance. The hard gates must all be `true`.
5. **Semantic and hybrid recall, live.** A v1 key answers lexically (its
   `hybrid`/`semantic` cases report the labelled fallback in `mode_applied`).
   Use a v2 key with `modes` (below): with `MY_PA_LOCAL_MODEL_ENABLED` and
   `MY_PA_PDI_SEMANTIC_ENABLED` on, the CLI embeds each semantic/hybrid query
   with the configured local model before the read transaction. Check the
   board for an Ollama HOLD first. A run whose `mode_applied` differs from its
   mode is `fallback: true`, never a semantic result.

### Benchmark v2 (WP-PDI-15): amendments, association expectations, comparison

The run-1 key and report are immutable. Never edit them; amend.

1. **Key v2** (`pdi-benchmark-expectations-v2`): the v1 case keys plus
   `modes` (content_search and context; not with `mode`), `associations`
   (`expect`: `expected_association` with `association_class`, `authority`
   and optional `must_label_as`; `must_not_be_controlling`; `must_not_serve`)
   and `regression` (`kind`: `cross_project_reference`,
   `mixed_folder_primary`, `external_in_own_folder`; `polarity`: `positive`
   or `negative`; each needs the expectation it names).
2. **Amend, never rewrite.** An amending key carries
   `"amends": {"schema": ..., "sha256": "<sha256 of the exact parent file>"}`
   and one `changes` entry per changed or added case:
   `{"case_id", "change": "added" | "expectation_changed" |
   "forbidden_reclassified" | "owner_reclassified", "justification",
   "acceptance"}`. Run it with `--parent-key PARENT`. Refusals
   (`amendment_invalid:<code>`): wrong parent hash or schema, missing parent,
   missing justification or acceptance, an undeclared or mislabelled change, a
   removed case, a changed verifier, a removed expected or forbidden ref
   without a replacement expectation on the same document
   (`amendment_weakens_requirement`), anything that would let
   non-authoritative evidence become controlling
   (`amendment_drops_authority_gate`), and:
   * `amendment_weakens_never_serve`: a `withheld`, `revoked` or
     `out_of_scope` forbidden ref may only become another of those or a
     `must_not_serve`; a `must_not_serve` may only stay, or become one of
     those (or `another_project`) forbidden refs. Only `another_project` and
     `stale` refs may become a non-controlling association expectation.
   * `amendment_drops_version_requirement`: a `stale` ref becoming an
     association must carry `"never_current": true`, which keeps v1's
     per-document rule: any version of the document served as current is a
     version error (`stale_versions_served`, `exact_version_labels`), and any
     version claiming control is an authority violation. Only an
     `owner_reclassified` change may add `"current_etag": "<the version the
     corpus currently serves as current>"`, the one exception (it may then be
     controlling). `"never_current_etag"` may only add an explicit superseded
     version, never narrow the rule. Later amendments keep all three
     unchanged.
   * `amendment_case_redefined`: `surface`, `query`, `category` or `modes` of
     an existing case changed (add a new case instead).
   * `amendment_loosens_bound`: `limit` decreased or `max_response_chars`
     increased (bounds may only tighten or stay).
   * **Owner reclassification (M1).** Only the owner may correct a run-1
     mislabel to a controlling association: `"change": "owner_reclassified"`
     with `"owner_decision": {"path": "<publication path of the evidence>",
     "sha256": "<sha256 of that file>", "documents": [{"drive_id": ...,
     "item_id": ...}], "association_record_id": "asc_..." (optional)}`. Every
     document the case reclassifies must be named in `documents`
     (`amendment_owner_decision_uncovered`). Run with `--owner-evidence FILE`
     (repeatable) for each evidence file. A supplied file verifies a decision
     only when its base name equals the base name of `owner_decision.path` and
     its SHA-256 equals `owner_decision.sha256`; otherwise
     `amendment_owner_evidence_unverified`. The report and
     `--compare` (`owner_evidence`) say whether each decision was verified.
     Each decision is allowed only for a forbidden `another_project` or
     `stale` document replaced by an `expected_association` on the same
     document, only when
     `corpus.verified_by` is `owner` (`amendment_owner_verifier_required`;
     a missing or malformed decision is
     `amendment_owner_decision_required`). Every other path to controlling
     stays refused; the authority gate cannot be turned off. The report lists
     these under `expectations.owner_reclassified`.
3. **Freeze** before the run:
   `PYTHONPATH=src python -m my_pa.bootstrap.project_document_benchmark --freeze KEY --out FROZEN --project-id prj_... --expected-database my_pa`
   writes a copy with `corpus.frozen_at` and `corpus.publications` set to the
   served heads (all three kinds or `publication_missing`) and nothing else
   changed. Freeze an amending key *before* recording its sha anywhere; a
   parent must never be re-frozen after a child names it.
4. **Run**: the same CLI with `--expectations FROZEN [--parent-key PARENT]`.
   A v1 key still gives the unchanged v1 report (`--report v2` scores it into
   a v2 report). The v2 report gives, per run (case and mode), document
   recall@5/@10 and passage recall@5/@10 (passage only for cases with
   locators), locator precision, the four violation counters, and per mode,
   per surface latency p50/p95/max, per category and per regression kind.
   Counts are `bindings` (per run and document) and `unique` documents
   (`units` in the report states each unit). `by_mode` and
   `latency_ms.by_mode` are keyed by the mode actually applied: a semantic or
   hybrid run that fell back is under `fallback` (with `requested` counts),
   an errored run under `error`; each case row carries `requested_mode`,
   `mode_applied` and `mode_bucket`. Semantic and hybrid latency includes the
   query embedding, also reported alone (`query_model`, `query_model_ms`). A context
   answer's labelled `reference_evidence` is ranked on its own list: a
   correctly served reference counts as found whatever the cited list ahead of
   it. A positive regression passes only if it serves what it expects.
5. **Gates (v2)**: `no_admission_violations`, `no_association_violations`,
   `no_authority_violations`, `no_forbidden_served`,
   `no_unsupported_assertions`, `exact_version_labels`,
   `responses_within_budget`, `no_errors`, `categories_covered`,
   `corpus_pinned`. v1's `no_scope_violations` maps to
   `no_admission_violations` (forbidden `withheld`, `revoked`,
   `out_of_scope`) plus `no_association_violations` (`another_project`, and
   the association expectations); `gate_mapping_v1` in the report says so.
6. **Compare**: `--compare A.json B.json [--baseline-key KEY_A] [--out FILE]`
   (no database). Each case delta is attributed `system`, `key_amendment`,
   `key_unverified`, `added` or `removed`; `system_delta` (per category and
   in total) counts only the `system` cases, so a gain from re-keying is never
   reported as a retrieval improvement. Under one key (`same_key`) every
   paired case is `system`; `key_amendment` (including `owner_reclassified`,
   also listed apart) applies only when the keys differ. For a v1 report A,
   pass the key it was run with as `--baseline-key` together with
   `--baseline-sha256 <the published run-1 key SHA-256>` (both required for a
   v1 A: `baseline_required`; a file of another hash is
   `baseline_sha256_mismatch`). The key must be the one B amends (or B's own
   key only when B is an unamended v1 key; `same_key` otherwise needs both
   reports to record the same hash), else `baseline_key_mismatch`; A's corpus
   label and freeze time, case ids, and per case category, surface, expected
   count and locator denominator must match the key. The report's
   `denominator_changes` (and each row's `denominator_change`) counts the
   expected refs an amendment took out of and put into the recall
   denominator.

### Benchmark v2.1 (WP-PDI-17): qualification, pinning, cohorts

The independent review of the v2 key and harness (H01-H08) is closed by key and
report v2.1. v1 and v2 keys load and score exactly as before; a v2 key cannot
amend a v2.1 key.

1. **Key v2.1** (`pdi-benchmark-expectations-v2.1`): the v2 key plus
   - `associations[].expect: if_served_must_be`: optional, but wherever it is
     served it carries exactly `association_class`, `authority`,
     `must_label_as` (`null`: no label) and `evidence_role`, never claims
     control, and is never subject evidence when its role is `reference`;
   - per association, the independent assertions `source_etag`, `record_id`,
     `decided_by`, `authority_qualifier` (present `null`: none),
     `evidence_role`, `other_projects` and `context_authority`
     (`{"expect": "not_controlling" | <authority>, "required": bool}`);
   - top-level `required_regressions` (`[{kind, polarity}]`) and
     `mode_thresholds` (`{mode: {min_genuine_share, min_document_recall_at_10,
     min_passage_recall_at_10, min_locator_precision, max_p95_latency_ms,
     require_semantic_ready}}`).
   A repeated binding is refused (`expected_duplicate`), and so is a
   regression case with no expected binding and no must-return association
   (`regression_vacuous`).
2. **No weakening.** A v2.1 amendment keeps every parent binding exactly
   (drive, item, eTag, locator), every stated assertion and every required
   regression and threshold (`amendment_weakens_binding`,
   `amendment_weakens_assertion`, `amendment_weakens_qualification`). It also
   keeps each case's regression tag (`amendment_weakens_requirement`). The
   only exception is `owner_requalified`, with an `owner_decision` verified
   like `owner_reclassified` that names every document it weakens. A re-tag
   needs a decision naming at least one of the case's expected or associated
   documents. An owner decision never lowers a threshold. It is reported and
   compared as its own cohort.
3. **Run.** A v2.1 key needs `--commit <the deployed commit>` and
   `--receipt FILE` (a new file). The receipt is written first, refused or
   not. The run pins publications, admissions, the association-decision
   digest, the semantic generation and the ranking digest, and re-reads them
   after every observation. On drift it prints the partial report with
   `"aborted": "corpus_drift"` and exits 1. Do not change decisions,
   admissions or the semantic index during a run, and run no indexer, mirror,
   content-writer, semantic or relations pass while it runs: each can move a
   pin and abort it. Every operator action that
   changes what is served moves a pin, without a semantic model: a withhold
   (`presence`, `served`), a kind's enable or disable (`<kind>_enabled`), a
   semantic enable, disable, pass or purge (`semantic_enabled`, `semantic`), an
   association decide, revoke, import or proposal (`associations`), an
   admission (`<kind>`, `<kind>_admission`, `served`), a relations pass
   (`relations`), and a mirror pass, source edit or root disable that moves a
   native object's binding, or a writer pass (`native`). A pass that changes
   nothing moves none. Every observation re-reads every pin. On a large corpus
   one read costs a few seconds (about 2.3 s on 12,500 items and 150,000
   chunks, mostly the chunk digest), outside the measured latency. Budget for
   it; it is not sampled. The receipt and run
   record carry the running build's commit (`MY_PA_BUILD_COMMIT`, else the
   checkout's `git rev-parse HEAD`) and `commit_check`; a `mismatch` is
   recorded, not refused, and means the typed `--commit` is not what ran.
4. **Qualification.** Use `qualification.qualified` and its `reasons`, not the
   gates alone. A mode with no genuine run (fallbacks only) is unqualified. A
   semantic or hybrid mode needs every run genuine unless the key states a lower
   `min_genuine_share`; the mode block shows `genuine_share_source` and
   `relaxed`. No amendment lowers it, the owner's included: a lower share
   needs a new root key, which amends nothing, so `--compare` reports it
   `unlinked` and nothing in it as comparable. Any
   authority leakage (a reference used as subject evidence or presented as
   controlling, named by the key or not) is `authority_leakage`.
   `context_authority_not_evaluable` holds until WP-PDI-18 exposes contextual
   authority. A required context assertion whose document no run served is
   `context_authority_unevaluated` (unqualified; `required_unevaluated`),
   except `expect: not_controlling`, which a document never served satisfies:
   it is counted `not_served` and never disqualifies (WP-PDI-18 corrective
   cycles 1 and 2).
5. **Compare.** `--compare` adds `cohorts` (`inherited_unchanged`, the only
   cohort comparable with run 1; `amended`; `owner_requalified`; `added`;
   `added_mode`), certified `denominators` and `a_original` (run 1's gates and
   totals verbatim). Never quote `totals.all` as comparable with run 1.

### PDI-8 activation checklist

1. Read `COORDINATION.md` for a HOLD; the deploy owner (claude-3f) runs every
   step.
2. Record the deployed alembic head, image and commit. `pg_dump` the database.
3. Build the image (with Tesseract), `alembic upgrade head`, and confirm the
   head is `e2a7c4f9b1d6` (or the integrated successor).
4. `register` the TBRR project root; `enable` INDEX and ENRICHMENT; `run` twice;
   the CLI `status` shows both kinds `ready` and `consumers.admission` the same
   (semantic and context are `gateway_only` there). Set switch 1; run
   `ANALYZE`.
5. Mirror: `register`, `reconcile --dry-run`, `enable`; set switch 2. Check
   bindings and coverage.
6. Extraction and classification: `run-once --dry-run`, then switches 3 and 4.
   Watch `consumers.extraction` and `consumers.classification` reach `ready`
   or name their reasons (`blocked` extraction names an operator action). Optionally switch 4a.
7. CONTENT: `enable --kind content`, writer claim `enable`, `run-once
   --dry-run`, `run-once`, then switch 5. `consumers.content_writer` shows
   `ready`, and the CONTENT kind shows `ready`.
8. Semantic: semantic `enable`, `run-once --dry-run`, `run-once`, switch 6 on
   the gateway and the cycles plane. Update the MCP mode-description digest
   (PDI-4 deferral).
9. Relations: `run-once --dry-run`, `run-once`, switch 7; `ANALYZE`.
10. Grants: apply the same profile, `chatllm-data-v40` (the current
    `CHATLLM_DATA_PROFILE_VERSION`, carrying the eight reads; `profile-diff`
    first; v36 is v35 plus `records.cite`, WP-CITE) to **ChatLLM, ChatGPT, Grok and Claude**
    identically (`profile-diff` each, then apply). No client gets a read the
    others lack.
11. Context: switch 8 on the gateway; restart.
12. Live checks per client: `status`, `search`, `content_search` with a cited
    locator, `read`, `changes`, `coverage`, `family`/`related`, a mirrored
    original through `files.*`, `context.prepare` with
    `requested_planes: ["project_document"]`, and a meeting prep on a TBRR
    meeting. A foreign project and a withheld item must each be refused.
13. Run the benchmark (above) on the owner's frozen file and keep the report.
14. Post DONE on the board with the heads, switches and benchmark gates.

Rollback at any step: switch the step off (table above), then revoke the
grants if needed. Data stays; nothing is deleted.

## 15. Project association and evidentiary authority (WP-PDI-14)

Storage location is not project association, and association is not
evidentiary authority. A file in a project's library may belong to another
project, be a legitimate reference to one, or be unrelated. WP-PDI-14 adds a
My PA native layer of versioned decisions over the unchanged INDEX (the PDI-PUB
INDEX and ENRICHMENT contracts are frozen). Nothing is excluded by folder,
file name or code constant: a path rule is a recorded decision (data).

**No folder-level exclusion** (WP-PDI-18 corrective cycle 2, owner decision
D1, 2026-12-15). A new path rule that would hide or downgrade the documents
under it is refused (`path_rule_exclusion_refused`), from `decide` and from a
decisions file alike: a class that is not subject evidence (`related`,
`external_reference`, `unresolved`, `unrelated`) or an authority below
`supporting`. Nor may a path rule grant `controlling`, directly or through
`other_projects` (`path_rule_controlling_refused`, the Manager's D1
clarification): a folder-wide controlling grant would also cover misfiled and
later-added documents. A path rule may still set `primary` or `multi_project`
at `supporting`; `controlling` comes only from a per-document (item or
version) decision. A prefix may only *propose*: `propose --drive-id D --path-prefix
P --reviewer R [--proposed-class C --proposed-authority A …]` appends one
`unresolved` proposal per undecided current document under the prefix (the
prefix as its `path` basis), which the owner decides document by document; no
path rule is written and serving is unchanged. A path rule stored before D1
stays readable and served (production had none on 2026-12-15: 17 live
records, all item-scoped); `status.path_rules` reports `live`,
`live_exclusions` and `live_controlling` (record ids) and the warnings
`path_rule_exclusions_live` and `path_rule_controlling_live` until each is
revoked (`revoke --scope path_rule …`, never refused).

### The record

`knowledge.project_document_associations` (`9c4e2a7f1b3d`), append-only (an
UPDATE, DELETE or TRUNCATE is refused by trigger). Each record targets one
subject project and one of:

| Scope | Target | Decided by |
|---|---|---|
| `version` | drive, item and `source_etag` | owner, operator or proposal |
| `item` | drive and item (every version) | owner, operator or proposal |
| `path_rule` | drive and a whole-segment `path_prefix` | rule |

Fields: `association_class` (`primary`, `multi_project`, `related`,
`external_reference`, `unrelated`, `unresolved`), `authority` (`controlling`,
`supporting`, `reference_only`, `none`) with an optional
`authority_qualifier` code, `other_projects` (each with its own class and
authority), `basis` (passage, publication, path, note or signal references),
`decided_by` and `actor_id`, `decided_at`, `supersedes`. A reference class is
never `controlling`; `unrelated` has authority `none`; a proposal is always
`unresolved`/`none`. A revocation is a superseding record without a class. Every
slot (project, decider, target) is one linear chain; the full history stays.

### Precedence (deterministic, since `pdi-association-v2`; policy version `pdi-association-v3` from WP-PDI-18, section 17)

1. No live decision: the default, `primary`/`supporting`, served exactly as
   before WP-PDI-14 and counted as `defaulted` in status.
2. Proposals and revocations never decide.
3. The subject project's own decisions (any decider: owner, operator or rule)
   beat every record inherited from another project's `other_projects` list.
   An inherited record applies only when the subject has no own live decision
   that applies to the version (corrective cycle 1, F5): another project's
   chain can never overturn the subject's ruling or raise its authority.
4. Decider: owner, then operator, then rule.
5. Scope: version, then item, then path rule (the longest prefix first).
6. Then the latest `decided_at`, then the record id. An imported `decided_at`
   may not lie in the future or before the record it supersedes.

Inherited records show in status (`association.inherited.live_records` and
`live_by_class`, and `current_items.inherited`: current items decided by one)
and in `history` (marked `inherited: true` with `source_project_id`). Import
idempotency ignores the order of `other_projects` and `basis`.

### Serving (one policy point)

`application/project_document_association_policy.py` is the only place an
association is resolved, and every PDI read in `ProjectDocumentReads` (search,
read, content_search lexical/semantic/hybrid, family, related, changes) applies
it; context.prepare, meeting prep, `knowledge.semantic_search` and SCI reach PDI
only through those reads (`tests/architecture/test_pdi_association_policy_point.py`).

- `unrelated`: never served. Counted in the answer's `association_policy`
  block (`excluded_unrelated`), never an error. A read returns
  `explanation: association_excluded` with no item, passages or original, and
  an `association` block of the class and policy version only.
- Screened version by version (corrective cycle 1, F1/F2): a read's history
  rows, content variants, passages and item citation, a family's members and
  summary (current members, revision labels, conflicts, family ids) and a
  relation's endpoints are each judged at their own version and path; an
  `unrelated` version contributes no row, name, path, URL, eTag or count. A
  family whose visible members are all `unrelated` is `not_found`, exactly
  like a withheld one.
- Screened before the limit (F4): search, content_search (every mode) and
  changes read on until the page is full or the source is exhausted, at most
  2000 rows per page (`association_scan_bounded` past it, resumable by
  cursor), so context and meeting prep get a full top-k when visible hits
  exist.
- Aggregates (F3): `changes.counts` counts only visible events once an
  `unrelated` decision exists (null past 20000 changed keys, with a warning).
  `coverage` and `status` counts are catalog inventory: `coverage` names the
  current files the policy withholds per library
  (`association_excluded_current_files`, `served_current_files`) and status
  `association.policy_exclusions`.
- `related`, `external_reference`, `unresolved`: served labelled, ranked after
  every subject document, never cited as controlling. context.prepare and
  meeting prep put them in a separate `reference_evidence` section (at most
  four entries, in the room the subject evidence leaves).
- `multi_project`: served for each listed project only where that project is
  itself registered and holds the document, with that project's authority.
- Every hit carries an `association` block (class, authority, qualifier,
  evidence role, label, `defaulted`, decider, record id, scope). The top-level
  `authority: not_an_approval` is unchanged. A non-default label is
  said after the file's name, in words: `File R.pdf (external reference reference
  only)`.
- Ranking hook: within one score, `controlling` < `supporting` <
  `reference_only` < `none`, and reference classes after subject ones.
  Since WP-PDI-16 (section 16) this is an exact-tie break after relevance in
  `content_search`, not a lift: a more relevant reference document ranks above
  a less relevant subject one.

Never widening: an association is read only after the project's own
registration, kind switches, grants and withholding have admitted the document.
Naming another project in `other_projects` gives that project nothing it does
not already hold; another Principal's records are outside the partition.

Not covered: `files.*` byte and listing access to the mirrored originals
follows the withheld precedent (corrective cycle 1, F8). The files workspace
serves the mirror by its own grants and handles, not through
`ProjectDocumentReads`, so an `unrelated` decision does not hide a mirrored
original there; it hides only the PDI reference to it (`original_mirror`).
Withhold the item, or restrict the files grant, where that matters.

Prep runs (F7): `check_current_version` returns the version's
`association_class`, `authority` and `evidence_role`; `prep.run.submit`
records them on each cited project document of the stored run, with
`evidence_role: reference` for any reference class or `reference_only`/`none`
authority (`downgraded_to_reference` when the class alone was subject
evidence) and `controlling: true` only for subject evidence of `controlling`
authority. `unrelated` stays `not_found`. The tool's input contract is unchanged.

### Status (PLAT-18)

`project_documents.status` gains `association`: `decisions.live_by_class`,
`decisions.live_by_decided_by`, `decisions.revoked_slots`,
`decisions.last_decision_utc`, `proposals_pending`, `current_items` (total,
by class, defaulted) and `policy_exclusions.served_blocked_items`. Logs are
counts only (logger `my_pa.pdi.association`).

### Operator CLI

```
python -m my_pa.bootstrap.project_document_associations status  --project-id prj_…
python -m my_pa.bootstrap.project_document_associations list    --project-id prj_…
python -m my_pa.bootstrap.project_document_associations history --project-id prj_… --drive-id b!… [--item-id …]
python -m my_pa.bootstrap.project_document_associations propose --project-id prj_… (--dry-run | --expected-database my_pa)
python -m my_pa.bootstrap.project_document_associations decide  --project-id prj_… --scope item --drive-id b!… --item-id … \
    --decided-by owner --actor <who> --class external_reference --authority reference_only \
    [--qualifier code] [--other-project prj_…:class:authority] [--basis note:text] (--dry-run | --expected-database my_pa)
python -m my_pa.bootstrap.project_document_associations revoke  --project-id prj_… --scope item --drive-id b!… --item-id … \
    --decided-by owner --actor <who> [--note text] (--dry-run | --expected-database my_pa)
python -m my_pa.bootstrap.project_document_associations import  --file decisions.json (--dry-run | --expected-database my_pa)
```

Every write names its mode: `--dry-run` validates and reports, writing
nothing; `--expected-database` must name the configured database or the CLI
refuses `target_mismatch`. A refusal is one closed JSON code. `propose` writes
only `unresolved` proposals (signals `content_names_other_project`,
`title_path_content_disagree`), skips items the owner or operator decided, and
never changes serving.

Decisions file (`pdi-association-decisions-v1`, strict JSON, closed keys, at
most 5000 decisions, validated whole before anything is written, idempotent
on re-import):

```json
{
  "schema": "pdi-association-decisions-v1",
  "project_id": "prj_…",
  "decisions": [
    {"scope": "item", "drive_id": "b!…", "item_id": "…",
     "association_class": "external_reference", "authority": "reference_only",
     "decided_by": "owner", "actor_id": "owner",
     "basis": [{"kind": "note", "value": "another project's report"}]},
    {"scope": "path_rule", "drive_id": "b!…", "path_prefix": "Team/Folder",
     "association_class": "related", "authority": "reference_only",
     "decided_by": "rule", "actor_id": "owner", "decided_at": "2026-12-14T10:00:00Z"}
  ]
}
```

Optional keys: `source_etag` (version scope), `authority_qualifier`,
`other_projects` (`[{"project_id", "association_class", "authority"}]`),
`basis`, `decided_at`, `revoke: true` (with no class or authority).

### Enable and rollback

There is no switch: with no records every document is the default and served
as before. Recording decisions is owner work (import dry-run first). Roll back
one decision with `revoke`; the migration's downgrade refuses while any record
exists.

## 16. Retrieval quality: ranking v4 and the construction lexicon (WP-PDI-16)

`content_search` over current versions ranks with `pdi-ranking-v4`
(`ranking_version: 4`; every older cursor is refused as stale) in lexical,
hybrid *and* semantic mode (semantic mode's candidates are re-ranked by v4,
with best-passage diversification). Historical searches keep their keyset
order, with the same labels. No switch and no input-contract change: the
lexicon is query-side, the labels are computed at read time. One additive
revision, `5e1b8c3a7d24` (cc2), indexes the current projection for the
revision-family read (see Costs); nothing is stored per query.

Association screening happens *before* ranking (cc1): hidden documents
(`unrelated`, withheld, excluded by another project) are removed from the
lexical and semantic pools before ranks, normalisation and fusion, so they
change no served score, rank or order. A run of hidden rows is screened in
growing keyset batches (x4 up to 200, at most `MAX_POLICY_SCAN` rows); when the
bound is reached first, the page says `association_scan_bounded` and its
cursor continues, and an empty page with a cursor is `partial_coverage`, never
`no_match`. A cursor's scope holds the ranking parameters' and the lexicon's
digest, so a page never continues under a different ranking. A repeated text
within one version (a repeated header) is dropped over the whole band before
the cursor, so a page-by-page walk serves what one long page serves (cc2). In
the lexical tail, which is read page by page, copies of one text in one version
score alike and sit together in the tail's order; a walk serves one extra copy
per page edge that falls inside a run of such copies (cc3: at limit 1, a run of
five copies is served five times).

### Lexicon (`pdi-lexicon-v4`, `domain/project_documents/lexicon.py`)

Data, not code paths: synonyms and spellings (geotech/geotechnical,
leveling/levelling, drawing/dwg, spec/specification, ...), abbreviations (RFI,
ASI, PCO, GMP, SOV, NTP, MEP, HVAC, FDEP; `CO`, `CD`, `DD`, `SD` are ambiguous and
expand only from the long form), sheet numbers (`E-101` = `E101` = `E 101`),
CSI sections (`03 30 00` = `033000` = `03-30-00`), numbered documents (`RFI 7` =
`RFI-007`) and revision tokens (`Rev 3` = `Rev3` = `revision 3`; a bare `R3`
or `R101` is a sheet number, never a revision).
Each query group is ORed over at most `MAX_GROUP_FORMS = 8` forms; groups are
still ANDed under `match: all`, so expansion never widens a strict query into
an unbounded OR. Merging adjacent words into one term (`change order`,
`request for information`) is a pure expansion: the merged group also matches
the AND of the words as typed, so expansion never drops a match the unexpanded
query had; the 12-group bound counts the words as typed. A change to the
lexicon bumps `LEXICON_VERSION`, reported in the envelope's `ranking.lexicon`.

Trades (cc1 addendum): a trade named by its work, its tradesperson or its
usual worksheet-tab abbreviation is one group (`electrical` = `electrician` =
`elec`; plumbing, mechanical, roofing, painting, carpentry, masonry, glazing),
and `scope of work` = `scope` (`SOW` from the long form only). A bare `mason`
is a person's or a firm's name, so masonry's tradesperson is only the explicit
`mason contractor` (cc2, `pdi-lexicon-v4`). A possessive is
the word itself (`electrician's` = `electrician`). English function words
(`FUNCTION_WORDS`: what, is, in, the, of, ...) still match as typed, but
ranking v4's coverage, proximity and name features leave them out, so a
natural question ranks by its content words.

### Ranking order (one total order; the cursor encodes it)

1. Band: fused pool (lexical top 200 plus semantic candidates), then the
   lexical tail, then semantic-only (unchanged from v3).
2. Round: each document's best evidence passage (round 0), its second (1), the
   rest (2). Round 0 carries the document's strongest relevance, so a document
   ranks by its best passage and shows its best locator first.
3. Relevance: `RRF(lexical rank, semantic rank; k=60, weights 1.0/1.0) x (1 +
   0.5 coverage + 0.25 proximity + 0.75 name coverage + 0.5 role match + 0.1
   section + 0.01/page)`, times `0.6` when the passage's document is
   superseded. Quantized to `relevance_resolution` = 10 millionths.
4. Authority (WP-PDI-14 `rank`): breaks ties of the *quantized* relevance only
   (two relevances within 10 millionths of each other tie), never lifting a
   passage over one more relevant than that.
5. Drive, item, version, ordinal (stable).

Defaults are `RankingConfig` (constructor only; there is no env setting). The
envelope's `ranking` reports every parameter.

### Additive output fields

- Hits: `role` and `role_basis` (`{source: name|doc_type|path|content,
  confidence, cue}`, or `null`; one role per document version: a content role
  reads the version's opening passage, whichever passage matched),
  `revision_state` (`current`, `superseded`, `unknown`) and `revision_basis`
  (`{source: revision_token|path_segment|historical_version, label,
  family_size, superseded_by}`, or `null`: currency is never claimed without a
  basis), and `ranking` (relevance, round, coverage, name coverage, role
  match). Lexical hits also carry `lexical_rank`.
- Envelope: `ranking` (rules, parameters, lexicon version).
- PDI references in context, meeting prep and `knowledge.semantic_search`:
  `role`, `revision_state`. `knowledge.semantic_search` keeps the passages'
  v4 order when merging them with shared hits.

A revision family is the same folder, extension and name without its revision
token; only documents this caller is served join a family, so a hidden newer
revision never marks a served one superseded. A revision token needs an
explicit revision context: `Rev`/`Revision`/`Revised`/`Version` before it, a
`_R3` suffix directly after a sheet or document number, or a ` v2` suffix;
bare `R1`/`R2` words and sheet prefixes are not revisions. `unknown` (never
`current`) when the family has more visible members than one read decides on
(`REVISION_SIBLINGS`) or mixes letters and numbers. Hidden siblings are never
counted, so they never turn a served `current` into `unknown` (cc2). Revision
tokens are ASCII only: `Rev` followed by a non-ASCII letter, a letter and a
combining mark, or a full-width digit is no revision (cc3). A judgment that
raises never fails a search: the documents it concerns are served `unknown`,
the page warns `revision_state_unavailable`, and one log line
(`my_pa.pdi.reads`) counts the documents and names the error types (cc3).

### Costs (statement budgets, tests/database/test_pdi_retrieval_costs.py)

- Hidden top rows: the policy refill grows its batches x4 (to 200).
- Change counts: SQL counts minus the hidden items' SQL counts; only decided
  items can be hidden, so this is bounded by decisions, not items (a bounded
  scan remains when an excluding path rule exists). 12,000 items: under 40
  statements.
- Association status: undecided items are counted in one query.
- Projection rewrite (every admission): each observation finds its item and
  enrichment row by the whole key (a LATERAL subquery with LIMIT 1), so the
  plan cannot become a quadratic nested loop when the freshly written tables
  have no statistics (before: 12,000 items took 14-24 s and discarded 72M
  rows; now about 1 s). `test_the_projection_rewrite_is_linear_without_statistics`
  checks the plan with autovacuum off, not a wall clock.
- Each version is judged at its own path (moved files in history and relations).
- Revision families (cc2): read only when a pool hit's name carries a revision
  token, and then only the wanted families' candidates, through
  `project_document_current_by_family` (`5e1b8c3a7d24`: `(principal, project,
  drive, md5(parent path), md5(knowledge.pdi_family_lead(name)))`; digests, so
  a path of any admitted length indexes). The lead is the name's first ASCII
  letter-or-digit runs (any other character separates; ASCII-only lower case,
  so the database's locale changes nothing), without a leading revision-like
  run (and the label after a bare revision word: `Rev 3 - Plans.pdf` leads
  `plans pdf`, `R2 Site Plan.pdf` leads `site plan pdf`), before the next
  revision-like run (exactly `rev`, `revision`, `revised` or `version`, alone
  or joined to a label, or `r`/`v` and digits: `Review`, `Revit` and `Revenue`
  names keep their leads), at most three; `''` for a name holding U+0130 or
  U+212A, or one whose runs after the skip start with another revision run
  (`Rev 3 Rev 4 plan.pdf`). A superset key; the exact family is decided in
  Python. The `''` lead is bounded by the folder only: a folder of thousands
  of such names is read in full. One statement per call (more only for a folder holding
  more than `REVISION_SIBLINGS` candidates, read in pages), and the same rows
  at 1,000 and 12,000 items with the same hits. Measured (synthetic, 40
  folders, every name with a revision token, 240 text hits): the sibling read
  is 4 ms at 12,000 items, down from 218 ms; the index builds in about 150 ms
  over 12,000 rows (`SHARE` lock: head flips wait, reads do not).

### Rollback

Redeploy the previous release; cursors issued by v4 are then refused as stale
and callers restart from the first page. Nothing is stored per query. The
`5e1b8c3a7d24` index and function are additive and unused by the previous
release, so they may stay; `alembic downgrade 9c4e2a7f1b3d` drops both and
loses nothing (applying or downgrading a revision on production needs its own
operator authority).

## 17. Scoped authority and adjudication (WP-PDI-18)

An owner's authority ruling may hold for some subjects only: a site
environmental report can be controlling *for site environmental, soil and
dewatering conditions* and still be plain subject evidence for a building-permit
question. A decision may therefore carry an `authority_scope`. With no scope a
decision behaves exactly as before. The policy version is `pdi-association-v3`;
migration `b7d41e9c2a58` (on `5e1b8c3a7d24`) adds the columns.

### The scope vocabulary (`pdi-authority-scope-v2`)

Closed and versioned (`domain/project_documents/authority_scope.py`; the
migration freezes the same list): `site_environmental`, `soil_geotechnical`,
`dewatering`, `permits_municipal`, `schedule`, `cost_budget`, `structural`,
`mep`, `civil_site`, `life_safety`, `contract_commercial`, `general`. A scope is
a non-empty list of these, stored once each in vocabulary order, plus an
optional `scope_note` (1..512 characters, no control character). Only an owner,
operator or rule decision of a serving class (not `unrelated`, never a
proposal or a revocation) carries one. A new area, or a change to an area's
cue terms, the ambiguous terms or the role map, is a new vocabulary version: it
moves the ranking pin and the generality guard's `VOCABULARY_DIGEST`
(`tests/architecture/test_pdi_ranking_is_general.py`), whose
`SCOPE_VERSION_DIGESTS` ledger pins each version to its content digest, so a
content change under an unchanged version fails the guard. v2 (corrective
cycle 1) adds the ambiguous terms and the schedule phrases.

**Ambiguous terms** (`AMBIGUOUS_TERMS`). A cue word with a second, unrelated
sense never resolves its area alone; it counts only beside an unambiguous cue
of the same area in the same text (`differential settlement of the soil` is
`soil_geotechnical`; `settlement agreement` names nothing). The reviewed list:
`rap`, `esa`, `hazardous` (site environmental); `boring`, `settlement` (soil);
`inspection(s)`, `variance`, `municipal` (permits); `schedule(s)`, `delay(s)`
(schedule; `project/baseline/construction schedule` and `schedule update` are
unambiguous phrases); `estimate(s)`, `allowance(s)` (cost); `column(s)`,
`pile(s)` (structural); `utilities` (civil); `agreement`, `claim(s)`, `bond(s)`
(contract). Every phrase, and every other single word, is unambiguous.

An ambiguous term never widens (corrective cycle 2, RR-1). Alone it names a
*possible* area (`possible_areas` in `request_scope` and
`request_possible_areas` / `passage_possible_areas` in `contextual_basis`):

- possible areas count against a scope, never for it: every named *and* every
  possible area of the request must lie inside the scope, so `dewatering
  schedule`, `dewatering inspection` or `groundwater variance` against a
  dewatering-scoped record are `request_partly_out_of_scope`;
- a query of ambiguous terms only (`schedule`, `inspection`) is `unknown`
  (capped) and never falls back to the meeting title or context purpose;
- a passage that names or possibly names any area must name an in-scope area
  by an unambiguous cue: `Schedule of inspections and delays` cited for a
  dewatering question is `passage_out_of_scope`.

A possible area inside the scope narrows nothing (`dewatering settlement`
against a scope holding soil stays in scope).

### Resolution (deterministic, no model)

- Request scope: the areas named by the query's own words (each area has a
  fixed list of generic construction cue words and phrases; the longest phrase
  claims its words first, so `schedule of values` is `cost_budget`, not also
  `schedule`). When the query names no area, not even possibly (an ambiguous
  term), the meeting title (meeting prep) or the context purpose
  (context.prepare, `ContextQuery.context`) is the fallback; it is never added
  to a query that names an area. Neither: `unknown`.
- Passage scope: the passage's own words, else its document's role
  (`infer_role` of the name and path: permit, schedule, change order,
  contract, leveling, bid, proposal map to areas).
- Every answer's `association_policy.request_scope` records `{vocabulary,
  areas, possible_areas, basis}`, the basis being each matched cue as `{source: query |
  context | passage_terms | document_role, cue, area}`.

### The contextual authority (one rule, never widening)

- No scope: `contextual_authority` = the stored authority (`rule: unscoped`).
- Every requested area, named or possible, lies inside `authority_scope` (a
  subset, not merely an overlap; corrective cycles 1 and 2), and the cited
  passage, when it names or possibly names any area, names an in-scope area by
  an unambiguous cue: the stored authority (`request_in_scope`).
- Otherwise capped at `supporting`: `request_out_of_scope` (no requested area
  inside), `request_partly_out_of_scope` (some inside, some not: a
  `dewatering permit` question against a dewatering-scoped report, or a
  meeting title naming two areas), `request_scope_unknown`,
  `passage_out_of_scope`.
- Merged evidence (context and prep, corrective cycle 1): an entry found by
  several queries keeps each query's judgment (`contextual_by_query`) and is,
  as a whole, as weak as the weakest: `controlling` only when every query found
  it controlling, and its association block carries the weakest contextual
  authority and that query's basis, whatever the query order.

A scope only narrows: no request, passage or scope raises an authority, and
an authority below `supporting` is never changed. The ranking tie-break
(`association.rank`) uses the contextual authority.

### Additive output fields (declared)

On every association block (search, read and its passages, content_search in
every mode, family, related, changes, context evidence, meeting prep):

- `authority_scope`: the list, or `null` for an unscoped decision or the
  default;
- `contextual_authority`: as above;
- `contextual_basis`: `{rule, vocabulary, request_areas,
  request_possible_areas, passage_areas, passage_possible_areas,
  matched_areas}`, or `{rule: unscoped}`;
- `stored_authority` (corrective cycle 1): the decision's own authority.

#### Reading `authority` and `stored_authority` (for every client)

Owner decision D2 (2026-12-15) keeps these semantics; every MCP client and
consumer reads them so:

| Field | Meaning | Use it to |
|---|---|---|
| `authority` | the authority served *for this request*: equal to `contextual_authority` | decide whether to treat the document as controlling for the question asked |
| `contextual_authority` | the same value, with its reason in `contextual_basis` | explain why |
| `stored_authority` | the owner's or operator's recorded ruling, whatever the request | show or audit the ruling; never to present the document as controlling |

They differ only for a scoped record (`authority_scope` not null) outside its
scope, where `authority` is at most `supporting` and `stored_authority` may be
`controlling`. A context evidence entry's `controlling` and a prep run's
`controlling` follow `authority`. Before WP-PDI-18 corrective cycle 1 the
block had no `stored_authority`, and `authority` was the stored ruling; a
block without `stored_authority` is read that way. MCP input schemas did not
change (the v1 payload digests are unchanged); only output values did.

Also: `association_policy.request_scope`; `ranking.authority_scope` (the
vocabulary version, inside the ranking pin); context evidence entries'
`controlling` (true only for subject evidence whose contextual authority is
controlling); `check_current_version` returns `authority_scope`,
`contextual_authority` and the located passage's areas; a stored prep run
records per cited document `authority_scope`, `contextual_authority`,
`contextual_basis` and `downgraded_by_scope`, and `controlling` follows the
contextual authority of the item that cites it (its title, else the meeting
title), never the stored one. The status command adds `scopes: {vocabulary,
live_by_area, scoped_records, controlling: {scoped, unscoped},
scoped_controlling_records, warnings}`: every live scoped controlling record
(id, target, decider, scope) and, while there is one, the warning
`scoped_controlling_records_widen_on_rollback` (the rollback checklist below). No MCP input
changed: the request scope comes from the query and the context already given.

### Decisions file v2

`pdi-association-decisions-v2` accepts everything v1 does plus
`authority_scope`, `scope_note` and `proposal_id`. A v1 file still loads
exactly as before; a scope key in a v1 file is refused (`decision_keys`).

The two examples below are also kept as
`tests/fixtures/pdi_association_decisions_v1_example.json` and
`tests/fixtures/pdi_association_decisions_v2_example.json`, which the unit tests
load.

v1 (unchanged):

```json
{
  "schema": "pdi-association-decisions-v1",
  "project_id": "prj_syntheticexample1",
  "decisions": [
    {"scope": "item", "drive_id": "b!synthetic-drive", "item_id": "ITEM-REPORT",
     "association_class": "external_reference", "authority": "reference_only",
     "decided_by": "owner", "actor_id": "owner"}
  ]
}
```

v2 (a scoped ruling):

```json
{
  "schema": "pdi-association-decisions-v2",
  "project_id": "prj_syntheticexample1",
  "decisions": [
    {"scope": "item", "drive_id": "b!synthetic-drive", "item_id": "ITEM-RAP",
     "association_class": "primary", "authority": "controlling",
     "authority_scope": ["site_environmental", "soil_geotechnical", "dewatering"],
     "scope_note": "controlling for site environmental, soil and dewatering conditions",
     "decided_by": "owner", "actor_id": "owner"}
  ]
}
```

### Adjudication workflow (CLI)

All writes take `--dry-run` or `--expected-database`.

1. `propose --project-id P --drive-id D --item-id I --source-etag E --locator
   page:4 [--locator …] --reviewer R [--proposed-class C --proposed-authority A
   --proposed-scope AREA …] [--note …]`: a reviewer's proposal for one current
   version. Each locator must be a captured passage of exactly that version; it
   is stored as `{locator, page, source_etag, excerpt_hash (16 hex of the
   whitespace-collapsed SHA-256), reviewer_id, lineage (content version key)}`,
   never the text. A proposal never changes serving.
   `propose --project-id P` alone is the WP-PDI-14 deterministic sweep (it now
   records the first matching passages' hashes as evidence).
2. `decide --project-id P --proposal asc_… --decided-by owner --actor A`:
   accepts an open proposal by id (the decision links `proposal_id`). The
   decision inherits every field the proposal suggests: class, authority,
   qualifier, scope and other projects. A flag that differs from the
   suggestion is refused (`proposal_override_conflict`); the exceptions narrow
   only: `--authority-scope` a non-empty subset of the suggested scope, or
   `--no-scope` when the suggestion has no scope or is not controlling. A
   scope is never dropped silently. A proposal with no suggestion needs
   `--class` and `--authority` (`decision_required`). A superseded or already
   accepted proposal is refused (`proposal_not_open`); change an accepted
   decision with a plain `decide` of the same target. A decision (or a v2
   file entry) naming a proposal about another item or version is refused
   (`proposal_target_mismatch`). A decisions-file entry naming a
   `proposal_id` follows the same rules (corrective cycle 2): the proposal
   must be open (`proposal_not_open`) and the decision must be its suggestion
   or narrow only its scope (`proposal_override_conflict`); an identical
   re-import stays `unchanged`. Target: the proposal's version, or
   `--scope item`.
3. `history --project-id P --drive-id D --item-id I`: the full chain, each
   record with `superseded_by` and, for a proposal, `accepted_by`.
4. `propagate --project-id P --from-record asc_… [--threshold 0.9]`: proposes
   (never decides) the source decision for every current document of the
   project whose captured passages are equivalent: the distinct SHA-256 hashes
   of the passages, measured both ways, `coverage = min(shared / source,
   shared / candidate)` at or above the threshold (0.5..1.0). Each side needs
   at least 5 distinct passages (`MIN_EQUIVALENCE_PASSAGES`): a smaller source
   is refused (`source_too_small`), a smaller candidate is counted
   `too_few_passages` and never proposed for. The measurement is recorded on
   the proposal (`kind: equivalence`, method `passage_sha256_coverage_v1`),
   whose suggestion carries the source's class, authority, qualifier, scope and
   other projects. Documents the
   owner or operator already decided are skipped. No folder, name or path is
   consulted anywhere; there is no folder-level exclusion.

### Migration `b7d41e9c2a58`

Adds `authority_scope TEXT[]`, `scope_note TEXT`, `proposal_id TEXT` (composite
foreign key onto the same project's record), `evidence JSONB NOT NULL DEFAULT
'[]'` and `proposed JSONB`, with CHECKs mirroring the domain. No rewrite (a
constant default is a catalog change), no index, no grant. Expected production
runtime: about 20 association rows; the constraint validation reads only this
table (the 12.5k items are not touched): measured 0.03 s for the whole revision
over 20 synthetic rows. `SET LOCAL lock_timeout '10s'`. The downgrade refuses
while any row uses a new column. Applying it in production needs its own
operator authority.

### Rollback (never widens)

A rollback must never make a scoped authority wider. Undoing one scope means a
narrower scope (`decide … --authority-scope AREA` with fewer areas) or a lower
authority (`--authority supporting` or `reference_only`), never an unscoped
controlling decision: an unscoped `controlling` is controlling for every
question, which is wider than any scope.

Before redeploying a release older than WP-PDI-18 (it ignores
`authority_scope`, so every scoped record granting `controlling` would be
served as controlling for every question):

1. List the checklist: `status --project-id P` for every project;
   `scopes.warnings` holds `scoped_controlling_records_widen_on_rollback` and
   `scopes.scoped_controlling_records` lists each record (with its
   `project_id`): the project's own scoped controlling records, its scoped
   records whose `other_projects` grant another project `controlling`, and
   other projects' scoped records granting *this* project `controlling`
   (corrective cycle 2). Supersede each in its own project.
2. Supersede each one to `supporting`, at the same target and decider
   (dry-run first, then `--expected-database NAME`):

   ```
   PYTHONPATH=src python -m my_pa.bootstrap.project_document_associations decide \
     --project-id P --scope SCOPE --drive-id D --item-id I [--source-etag E] \
     --class CLASS --authority supporting --decided-by DECIDED_BY \
     --actor ACTOR --basis note:rollback-before-pre-wp18-release --dry-run
   ```

   (`SCOPE`, `D`, `I`, `E` and `DECIDED_BY` as listed; `CLASS` the record's
   class; a `multi_project` record restates its `--other-project` list with
   every `controlling` grant lowered to `supporting`.)
3. Re-run `status`: `scopes.scoped_controlling_records` is empty and
   `scopes.warnings` is `[]`. Only then redeploy the older release.

After rolling forward again, restore the scoped rulings with a decide that
names the scope (`--authority controlling --authority-scope …`).
`alembic downgrade 5e1b8c3a7d24` only succeeds while no row uses the new
columns.
