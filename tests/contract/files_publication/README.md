# `files.publication.*` v1: the contract package

**Status: built, off.** The names are served only where `MY_PA_FILES_PUBLICATION_ENABLED` is set and a client is granted them. The 17 single-file `files.*` operations are unchanged, and the tests compare their MCP definitions with the baseline.

Sources, later ones controlling: CAPABILITY_SPEC R01, then R02, R03 and R04.

| File | Holds |
|---|---|
| `schemas.json` | JSON Schema 2020-12 for every request, response and the error |
| `contract.json` | Limits with source and rationale, precedence, transitions, errors, strategies, mode and transport matrix |
| `vectors.json` | 245 golden cases, each mapped to AC-01, 02, 03, 11 or 12 |
| `client.ts` | Independent TypeScript client: inventory, digest, key window, settlement, staging ledger |
| `model.py` | In-memory reference of the state tables, for the transition vectors |
| `build_contract.py`, `build_vectors.py` | Write the JSON; the vector digests come from `client.ts` |

```
PYTHONPATH=src python -m pytest tests/contract/test_files_publication_contract.py
PYTHONPATH=src:. python -m tests.contract.files_publication.build_contract --check
```

The Python reference for the inventory, keys and settlement is `my_pa.domain.files.publication`.

## Requests

- **begin** `{workspace_id, destination_root, schema_version: 1, request_key, entries[], monitoring_required?}`. An entry is `{item_id, relative_path, byte_length, sha256, intent}`, with `expected_version` for a replace only. On a create that member is refused, `null` included.
- **stage** `{publication_id, manifest_sha256, items[]}`. An item is `{item_id, issuance_id, expected_generation}` with either `text` or `request_ticket: true` (and an optional `ttl_seconds`).
- **finalize** `{publication_id, manifest_sha256}`; **cancel** `{publication_id}`; **status** `{publication_id, cursor?, page_size?, states?}`.
- **monitor** `{cursor?, page_size?}` lists what this client may watch; with `publication_id`, and then also `states?`, it answers one page of that publication.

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
7. **`status_scope`** is `creator_and_observers` when someone was made an observer at the begin, else `creator`: the limit R03 asks begin to state. It names nobody.

R01's 64 KiB stage metadata bound is kept but cannot be reached: 32 bounded items encode to at most 6,240 bytes.

## Replacement strategy (R04, WP9; owner decisions 2026-12-22 and 2026-12-26)

**A publication replaces an existing path without ever renaming over it, and never loses another writer's bytes.** A replace carries `preserve_by_link_v1` and a create `create_exclusive_v1`, in the item intent, the pending change's digest-bound arguments, the job, the journal and the store call. A missing, unknown or mismatched value is refused as `UNSUPPORTED_REPLACEMENT_STRATEGY`.

How a replace installs: the store re-checks the observed file, hard-links it into history as the preimage, exchanges the staged object into the name in one call (`renameat2(RENAME_EXCHANGE)`, `renameatx_np(RENAME_SWAP)`), and examines what came out. The name is never absent and nothing renames over it.

**Where a volume cannot exchange names** (btrfs on DSM's 4.4 kernel) it takes two renames that do not overwrite: what is at the path goes out to `versions/.install-<preimage>.out`, then the staged object goes in. What came out is examined in the same way. Between the two the name is absent. A failed second rename puts the old object back; after a death recovery does, before anything else, and only while the slot is still there, which shows that nothing was installed. Another writer who takes the name in that gap keeps it: nothing is installed, the old file stays as the preimage, and the item is `INDETERMINATE`.

- **What came out was the observed file:** the item is applied and the preimage is history.
- **What came out was another writer's** (a writer outside the product that got in after the last re-check; POSIX has no compare-and-exchange, so that interval cannot be closed): it is **not** put back. A put-back moves its version token, so it would not be preservation (the coordinator's R02 finding, which stands). It is kept, single-named and unedited, as its own history version beside the preimage. The publication's object keeps the name. The item settles `conflict` with `EXTERNAL_CHANGE_DISPLACED`, no version is credited, and the publication is at best `PARTIAL`. An in-place edit of the observed file makes the preimage and the displaced version one object. A directory, or `other` (a symlink, FIFO, socket or device), is kept the same way and reported by kind, but is never a version and gets no history row; neither does a file that still has another hard link, whose bytes could change through it. Where even that cannot be proved, the item is `INDETERMINATE`, and the pending change names the preimage and the entries that may hold the object. That needs an attempted exchange: a failure before it is an ordinary refusal, and the private names it made are taken back (one whose unlink fails twice, or that another process replaced, stays for an operator). The preimage always has its row; `preimage_readable` is false when it has another name or could not be examined. `settle_attempt` stores only the reason, so the displaced id and kind are in the pending change's result (approval) or the log (direct). A failed sync or cleanup after the exchange never replaces this outcome.
- **A volume without hard links, or without either kind of rename** (FAT32 and exFAT in the evidence, and any mount whose probe fails) refuses every replace: at begin for a direct workspace, before anything is reserved, and in the store before the target is named. `publication_support` reports exclusive create and conditional replacement (yes, no, or unknown on a read-only mount).
- **A process that dies** between the exchange and its examination leaves the name holding the publication's object and every object it took out kept under `versions/`; the attempt stays unsettled until the next worker reconciles it (WP4).
- **Origin.** Whether a staged object belongs to a publication is part of its name in staging. A publication object without its binding, or a binding on a single-file object, is refused. Records from before this rule carry neither and behave as they did.
- **Create.** Exclusive link, or exclusive rename. A mount with neither is refused.
- **Receipt.** The version is read from the attempt's own open object while the full path still leads to it. Otherwise there is no version, only `INSTALLED_VERSION_UNVERIFIED`.

This supersedes the WP2 B rule that refused every replace (coordinator decision 2 of WP1 R02). Single-file replacements are unchanged, including the displacing fallback on volumes without hard links.

## The ledger (WP2)

`application/file_publication.py` keeps these rules in PostgreSQL (seven `knowledge.file_publication*` tables, revision and parent provisional until the integrator assigns them). `tests/database/test_file_publications.py` replays the transition vectors against it, except the three `tr-status-*` paging ones, which are the transport's. Its limits admit nothing by default.

- **Rows are kept.** Nothing deletes one. After 30 days a settled key answers `expired_intent` by its time, so no purge can revive it.
- **No token.** The ledger says a ticket is due; its own rows never hold one or its digest. The ticket is minted beside it, in the same transaction (WP3).
- **A row is not proof of an install.** `verified` needs an observed version, length and digest. A lost observation is `applied_unverified`, and a dead worker's attempt is `indeterminate` unless the staged object is provably untouched.
- **Space.** Stage, install, old content, directories and approval requests are held from begin and end once: transferred, released after the staged bytes are gone, or retained with an unknown outcome.
- **One budget for all storage.** Every reservation in every workspace, targets and state alike, counts in one total of bytes and inodes. Under the admission lock every workspace is read, and the total must fit each configured budget and, with headroom, the free space of each area. Paths, device numbers, volume sizes and an operator's word do not show separate disks, so none of them splits the budget. Truly separate disks are under-used. One unreadable workspace stops admission and growth.
- **An end ends directories too.** A cancel or an expiry settles every `waiting_parent` or `pending` directory as `cancelled` with the header and its outbox row. Directories have no `expired`; the header says why.
- **Configuration inputs, not measurements:** every number in `PublicationLimits`, and the budget and headroom.

## The stage-only data plane (WP3)

`application/file_publication_staging.py` puts a publication's bytes in private staging over the ledger and the existing `/files/v1/uploads/{id}` route. It installs nothing and asks for no approval. `FileTransferGate` takes it as `publications`; without it every publication ticket is `ticket_invalid`.

- **A ticket is one row for one generation** in `file_workspace_transfers`, so there is no new table or column. Its id is the item's staging id, `g`, and two digits of generation. No staged object has that name, so `files.upload.finalize` and `files.upload.abort` find nothing under it; both refuse it by name as well. The token is in the one `ISSUED` answer, and only its digest is kept.
- **The ledger says who may write,** on each request and every 5 s while a body streams: an open publication, a receiving item, the current unexpired generation, the same creator. The client's standing and its `files.upload.begin` grant are read again too, and completing needs `files.upload.finalize`.
- **One writer.** Appending, completing, rotating and inline text each hold a lock on the staged object, which works between processes, and ask the ledger only once they have it. A stage call holds it until its commit. A superseded ticket therefore writes nothing after its successor exists.
- **A rotation does not interrupt a transfer.** While the current ticket's holder is sending, a new ticket or an inline text for that item answers `REFUSED` with `unavailable`. Nothing is recorded, so the same request works once that transfer ends (at most the route's 600 s, or 30 s after the client falls silent). R03 allows draining or fencing; this drains.
- **Resuming.** `HEAD` and a new ticket give the staged file's size. That can include bytes an interrupted append left and has not synced yet; completing syncs them before the item is recorded. Only a repeated request answers with an offset that was recorded as durable. A complete upload with the wrong digest is emptied, so the same ticket starts again at 0, and a control answer then gives the lower offset although the row only counts forward. A completion that is short, or names another length or digest, is `digest_mismatch` and keeps the bytes.
- **Completing** answers 200 with `{publication_id, item_id, disposition: "STAGED", generation, offset}`. The ticket is then used up: a repeat is 401, and the stage operation answers `STAGED`.
- **Sharing the route.** One publication has at most 32 streams in a process (`active_streams_per_batch`), and a publication's `PATCH` never takes the last free slot.
- **Cleanup** leaves an object that is being written, and its reservation, for a later sweep.
- **An abandoned publication** keeps its bytes and its reservation until a `sweep`, which the direct worker (WP4) runs at the end of every pass.
- **Begin** also refuses what a single-file write would: a replaced version that is not current (`version_conflict`), and a file or new directory the placement policy does not allow (`invalid_path`).

## The direct worker and its recovery (WP4)

`application/file_publication_worker.py` installs a sealed publication in a **direct** workspace. `run_once` takes one under a fenced lease, settles what a dead worker left, makes the missing directories from the top down, and installs each file. Approval workspaces are not claimed: see the next section.

- **Before each directory and each file** it renews the lease and reads the cancel fence and the client's standing and grant again: `files.upload.finalize` for a file, `files.mkdir` for a directory that is missing. A lost grant is `denied`; what is already installed stays. A directory that is there is `reused` without a grant.
- **Every effect is journalled before and settled after.** The outcome and the history rows of the files it preserved are one transaction.
- **An attempt's preimage id is its own suffix** (`fwatt_x` keeps `fwver_x`), and a displaced object's id follows from that one. So a later worker finds what an attempt left without a new column.
- **Recovery reads names, not bytes** (`recover_upload`). Which names share an object says how far the install got. *Nothing happened:* the private names are taken back and the item is tried again under the same precondition. *Installed:* the target's directory and `versions` are synced, then the leftover names are removed and the version is observed. The item is `applied_unverified` when the staging name is already gone, or when a sync or a removal failed; if the power then fails too, a created file so reported may be missing. *Another writer's object was taken out:* `conflict`, both files kept. Anything else is `indeterminate`, and an object that may be an only copy is never unlinked.
- **A retry can be refused although nobody touched the file.** A replace that died after it linked the old file, and before the exchange, has changed that file's `ctime`, which is part of its version. The item then settles `conflict` (`external_change_detected`), with the old file in place; publish it again against its current version. The version is not weakened to hide this.
- **A staged file removed by hand** after such a death is not taken for another writer's file: the path still has the old file, so nothing was exchanged. The private names are taken back, and the retry is refused because its bytes are gone.
- **One unavoidable gap.** Recovery that finds the old file still at its path unlinks the preimage. If another program renames its own file over the path between that look and the unlink, the old content is gone, as it would be without My PA.
- **A create proves less than a replace.** It leaves no preimage, so a death after the staged file's mode was set but before its link, or after its staging name was removed, is `indeterminate`.
- **A worker that is only slow is left alone.** It holds the staged object until its outcome is recorded; recovery that finds it held changes nothing and comes back.
- **Each pass ends with a `sweep`,** whether or not there was anything to install. It expires idle publications and gives back the staged bytes and reservations of settled items, in approval workspaces as well. Something that is not a file under a staged name is kept, stays counted, and holds up no other, however many there are: a sweep goes on past what gives nothing back. So does a publication whose volume does not answer or whose workspace is no longer configured.
- **Run one worker.** The lease is renewed between files, not during one. A file that takes longer than the lease (60 s) to check and install is safe, but a second worker can take the publication over meanwhile, and the item then settles `applied_unverified` instead of `verified`, or `indeterminate` when it is a create.
- **A volume that cannot answer** leaves the item `retryable_error`. The lease is kept until it runs out (60 s), which is the pause between tries. There is no limit on tries; a cancel ends them.
- **A directory made by a worker that died before recording it** is found there by the next one and recorded `reused`. One made while a cancel arrives stays, and its row says `cancelled`.
- **An in-place edit of the old file** in the last instant is kept in the preimage. If the worker also dies there, the item can still settle `verified`: the edit is in history and is not reported.
- **A displaced directory, symlink or special file** is kept under its id, which is only logged. A column for it would need a migration.

## Approval workspaces (WP5)

`application/file_publication_approval.py` has two sides, and the workspace's advisory lock lets only one of them work on a workspace at a time. `FilePublicationRequester` runs beside the read-only mount and only asks. `PublicationApprovals` is the ledger's part in the operator's decisions (`FileApprovalOperator`), beside the writable mount. Without the second, the operator refuses every publication change (`publications_unavailable`). No migration was needed.

- **One approval for each missing directory and each file,** all asked for at once, so the operator sees the whole set first. The digest covers the target, the precondition, the strategy, the publication and item, and the directory it depends on.
- **Nothing is applied before its approval, and no child before its directory** (`parent_not_applied`; the request stays pending). A denied directory ends what is below it, `parent_unsatisfied`. The rest keep their own results.
- **The ledger decides whether a request still stands.** Before an approval or a denial the operator compares the record with the ledger's row (`ledger_mismatch`). A request that a cancel ended cannot be applied, although its record still says `pending`; the next operator command or requester pass closes the record. An apply that already began settles as itself.
- **The ledger is written first and the record after it,** because a file cannot join a transaction. A record without a row is closed as `superseded`; a row whose record is gone is ended as denied.
- **Standing, grant and expected version are checked again at the apply.** A lost grant is `denied`, a changed file `conflict`; neither touches the target.
- **A try that did nothing needs a new approval.** The item is `retryable_error`, and the requester asks again.
- **An operator that died** is settled by the next approval, or by `reconcile` when there is none. The ids of its copy and its preimage follow from the attempt's id, and the record holds the copy's version from just before the install. The names decide, as for the direct worker. Where they cannot, for a create, a copy unchanged since then shows that it never got as far as its link, and the item is asked for again. An approved directory is made or found, not asked for twice. Its approval is in the ledger before it is made, so a record that merely says `applying` approves nothing: that request ends as denied. The path is always the ledger's.
- **An operator still at work is left alone,** also when its database session is gone: it holds the staged file until the outcome is recorded. Recovery reads the record again once it holds that file.
- **An unproved outcome keeps its copies and its space** until a person has looked. `close_unknown` then gives both back; the target, the history and the outcome stay as they are. It settles first what the ledger knows already, and finishes a close that died. Nothing closes one by itself.

- **Expiry never retires a request that is being applied.** Only what still waits expires. An approval of the rest answers `interrupted` until recovery can say what happened.
- **`close_unknown` never closes what it has just found.** If its own recovery settled the change, it answers `outcome_changed`, and the operator looks before asking again.

## Operations, composition and status (WP6)

`application/file_publication_operations.py` answers the five names, `bootstrap/file_publications.py` composes them, and `apps/worker.py run --plane publications` does the work.

- **Two switches, both off.** `MY_PA_FILES_PUBLICATION_ENABLED` composes the names, the plane and the operator's part; without it the names are absent and the operator refuses a publication's change. `MY_PA_FILES_PUBLICATION_ADMITTING` lets a new one begin. With only the first on, what was begun is still staged, sealed, applied, cancelled and read: that is how to drain.
- **A publication belongs to its Principal and client.** Another client's, an unknown one and one in a workspace the client no longer sees all answer `not_found`.
- **Grants.** Each name needs its own. A stage also needs `files.write_text` for text, and `files.upload.begin` with `files.upload.finalize` for a ticket. A finalize needs `files.upload.finalize`, and `files.mkdir` when a folder is missing.
- **Prose is checked for bare record ids** twice: inline text when it is staged, and all staged prose before the seal. In warn mode the seal answers `citation_warnings`.
- **Status pages of one moment.** The first page of a publication that is still going keeps what it saw for five minutes; the cursor names that. An expired cursor is refused, never answered with newer rows. A settled publication is paged from its rows for 30 days.
- **One plane at a time.** A session advisory lock holds a second process back, so no lease is renewed inside a store call: an install longer than the lease still settles, and the next pass goes on.
- **The workspace is given back after 16 requests** asked for or closed, because ordinary writes there wait for the same lock and give up after 30 s. All 256 at once took about 25 s on a Mac with `fsync` off and no directories; a NAS is probably slower.
- **Publications have their own connection pool.** A gateway request already holds a connection of the other one when the ledger opens its own.
- **Copies nobody removed** on the target's volume are taken back by the next approval or `files-reconcile`, once their attempt is settled. Until then their space is not counted.
- **The operator's commands** are `files-reconcile` and `files-close-unknown`, beside `files-pending`, `files-show`, `files-approve` and `files-deny`.
- **`scripts/my_pa_publish.py`** is the reference client: it prepares the request from a folder, uploads with the tickets, and compares the receipt, and the bytes when they are read back, with what it asked for.

Not here: file handles as a source, which have to be qualified separately.

## Observers (WP7, R03 F10)

One client can follow another's publication, also when the creator never comes back. `files.publication.monitor` is the only way in. It reads; staging, sealing, cancelling and approving stay with the creator and the operator.

- **The operator assigns** creator, observer, workspace and folder in `MY_PA_FILES_PUBLICATION_OBSERVERS`. There is no wildcard. Every remote client acts for the one operator Principal of this deployment, so an assignment names clients, and an observer sees only publications of its own Principal.
- **Who may watch is fixed at the begin,** in rows of the publication's own. An assigned client becomes an observer if at that moment its registration stands, with the grants below. A later assignment, or a replayed begin, adds nobody to a publication that exists.
- **Every page is checked again:** the row, the current assignment over the whole destination, the workspace, `files.publication.monitor` and `files.stat`. Withdrawing a grant or revoking the client ends it with the next call, between two pages as well; taking out an assignment does so when the process restarts with the new setting.
- **One answer for all it may not see.** Unknown, another creator's, outside the folder and not assigned are all `not_found`; the list leaves them out.
- **What it is not shown:** the manifest digest, request key, pending change, generation, offset, creator, tickets and staged bytes. It does see paths, states, reasons, counts, and the version and digest of what was verified, as it could with `files.stat`.
- **`monitoring_required: true`** refuses the begin (`no_observer`) before anything is reserved, unless an observer could look right then. It is not part of the digest, and a replay ignores it: `status_scope` says what the publication has.
- **The list is newest first** and goes back 30 days after the end. Its cursor names a place, not a moment: something that begins meanwhile is on a new first page. Page cursors belong to one reader, and an observer cannot use up the creator's.
- **What nobody stages expires** as before, whoever is watching.

## What the vectors do not show

They show that the schemas, tables and two implementations agree. They do not show authorization, storage, concurrency, quota, placement, tickets on the wire, or recovery. The WP2 tests show the ledger half of quota, concurrency and recovery; the WP3 tests show tickets on the wire and storage up to the seal; the rest is in the tests of WP4 to WP6.
