# Communications ingestion

**Status: UNEXECUTED / OPERATOR-GATED.** Nothing in this runbook has been run against the NAS or
the production database. Applying the migration, adding the overlay, admitting the sources,
running the backfill and turning the poll on are operator actions. They belong to the one
consolidated activation of the communications contract section 20.6 (Manager ruling R-OP-7) and
are written here so that activation can bundle them. The contract is
[`docs/architecture/communications-intelligence-contract.md`](../../docs/architecture/communications-intelligence-contract.md)
sections 1, 9, 10, 11, 18 and 19. Section 11 below is the meeting sync source (`meeting_sync_v1`,
communications intelligence WP3b): its admission, the reconciliation pass that gates it, and its
monitoring; its contract is
[`docs/architecture/meeting-sync-v1-contract.md`](../../docs/architecture/meeting-sync-v1-contract.md).

## 1. What it does

The ChatLLM collector writes `communications_evidence_v2` publications into the `mcp` file
workspace. my-pa **reads** them; it never writes, renames or trashes them.

- **Sources.** One `ingest_sources` row per admitted location: a workspace, a folder
  (`path_prefix`) and a name pattern (`file_pattern`, `fnmatch`, one folder, no recursion).
  Admission is this runbook's operator command, never a capability, and writes no audit row
  (`admitted_by = operator_cli`).
- **Snapshots.** A file is identified by its SHA-256. Known bytes are never re-ingested; new
  bytes at a known path supersede that path's previous snapshot; the same bytes at another path
  are an alias.
- **Runs.** Each poll, `run-once` or backfill is one `ingest_runs` row (`schedule`, `operator`
  or `backfill`) with an outcome (`completed`, `partial`, `failed`) and code counts. Every
  snapshot commits or rolls back alone, oldest declared window first.
- **The poll.** On the `cycles` worker plane (`apps/worker.py run --plane cycles`), every 900 s
  by default, under its own session advisory lock. A scheduled poll reads a file only once its
  size and version token held still across two consecutive polls, so a new file is ingested one
  to two intervals after the collector finishes it.
- **Fixed daily slots (WP-POLLSCHED).** With `MY_PA_COMMUNICATIONS_INGEST_POLL_AT` set (for
  example `03:00,12:00`) the step polls at those local times in
  `MY_PA_CYCLE_SCHEDULER_TIMEZONE` instead of every interval, and once at start. Each slot is a
  *slot run*: one poll, then, while that poll left a file `skipped_unstable` or
  `skipped_changing`, a confirming poll at least `MY_PA_INGEST_SLOT_SETTLE_SECONDS` after that poll ended (it
  runs on the first scheduler poll at or after that, so within about a minute more), up to
  `MY_PA_INGEST_SLOT_MAX_CONFIRMS` of them. A file complete before the slot is therefore ingested
  in that slot, about one settle after it; a file still changing after the last confirm is left
  for the next slot. The meeting sync apply follows every poll, as in interval mode. Between
  polls the step is not due, so the settle never holds up the daily cycle or the project-reports
  step. A slot that passes while a run is still confirming runs once when it ends, if the local
  date is unchanged; each slot runs at most once per local date. A slot inside a DST gap runs
  at the first instant after the gap, one inside an overlap at its first occurrence.
  Known limits: a poll that raises ends its slot run with a `comms_ingest.failed` line and no
  `comms_ingest.slot` line; and a confirm waits for its wall-clock time, so a backwards jump of
  the host clock (not DST, which is handled in UTC) delays a waiting confirm by the jump.

## 2. Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `MY_PA_COMMUNICATIONS_INGEST_ENABLED` | `false` | Off: the cycles plane runs no ingestion poll, and so no scheduled meeting sync staging or apply (section 11.8). With it, `MY_PA_CYCLE_SCHEDULER_ENABLED` and `MY_PA_PROJECT_REPORTS_INGEST_ENABLED` all off, the plane exits 2 (`plane cycles disabled`). |
| `MY_PA_COMMUNICATIONS_INGEST_POLL_SECONDS` | `900` | The poll interval, 60 to 86,400 s. Unused when `MY_PA_COMMUNICATIONS_INGEST_POLL_AT` is set. |
| `MY_PA_COMMUNICATIONS_INGEST_POLL_AT` | empty | Fixed daily slots (section 1): comma-separated `HH:MM` local times in `MY_PA_CYCLE_SCHEDULER_TIMEZONE`, at most 24, distinct and ascending. Empty keeps the interval. Set, it wins over `…_POLL_SECONDS` and the start-up line `comms_ingest.schedule` says so (`poll_seconds_set_but_unused`). An invalid value refuses to start. Not secret. |
| `MY_PA_INGEST_SLOT_SETTLE_SECONDS` | `60` | In a slot run, the least wait before a confirming poll, 5 to 600 s. Shared with the project-reports step. |
| `MY_PA_INGEST_SLOT_MAX_CONFIRMS` | `5` | The most confirming polls in one slot run, 1 to 20. Shared with the project-reports step. |
| `MY_PA_FILES_WORKSPACES` | unset | Set by the overlay to `mcp=/srv/my-pa/workspaces/mcp;mode=read_only`. |
| `MY_PA_COMMUNICATIONS_ENABLED` | `false` | The read switch for `communications.search`, `.read` and `.coverage` (WP4, section 12.3). Off, the three are withheld from `capabilities.get`, the tool list, readiness, the remote profile and the ChatLLM composition, and a call answers the standard `unsupported`. It is read by the gateway (HTTP and MCP), not by the cycles plane, and changes no row. |
| `MY_PA_COMMUNICATIONS_IDENTIFIER_VERSION` | `comms_identifiers_v2` | The identifier version the reads match and normalize queries with. `comms_identifiers_v1` is a rollback lever that answers only for messages that still carry v1 rows. |
| `MY_PA_COMMUNICATIONS_AUTOMATED_SENDERS` | empty | Comma-separated exact email addresses (at most 50, ASCII) whose messages `meetings.context.read` lists after every other message (section 13.4). Read by the gateway and the remote MCP service; an invalid value refuses to start. |

## 3. Prerequisites

1. **Migration.** The image contains revision `52a829ef718a` (the ingestion and
   communications tables) and, for meeting sync (section 11), `61fafdfd2986` (the meeting sync
   staging and reconciliation tables, on `52a829ef718a`); the database is migrated to the
   image's single Alembic head before anything below runs. Every command refuses unless
   `--expected-alembic-head` equals the single `alembic_version` row.
2. **The overlay.** [`ops/nas/remote/compose.comms-ingest.remote.example.yml`](../nas/remote/compose.comms-ingest.remote.example.yml)
   is added after [`ops/nas/remote/compose.cycle-scheduler.remote.example.yml`](../nas/remote/compose.cycle-scheduler.remote.example.yml)
   in the `-f` list the live project already uses ([`cycle-scheduler.md`](cycle-scheduler.md)
   section 4). It gives the cycles service a **read-only** bind of the `mcp` subtree and names
   it a `read_only` workspace. `MY_PA_REMOTE_UID` needs read access to the subtree.
3. **`ST_RDONLY` refusal.** A `read_only` workspace refuses to compose unless the kernel reports
   its mount read-only. The plane then exits 2 with `plane cycles workspace_misconfigured` and
   the command refuses with `workspace_misconfigured`. Fix the bind (`read_only: true`), never
   the mode.
4. **Hard links are not read.** A file with more than one hard link may be a link to something
   outside the workspace, so the store refuses to read it. The run counts it
   `skipped_unreadable` and writes nothing for it. The collector must write ordinary files.

## 4. Running the command

Every invocation carries the two target assertions. The database comes from
`MY_PA_DATABASE_URL` (the owner-only env file), is never an argument and is never printed.

```sh
python apps/cli/communications_ingest.py \
  --expected-database my_pa --expected-alembic-head <HEAD> <command> ...
```

`<HEAD>` is the revision the database was migrated to (the image's single Alembic head, read
with the operator's read-only `psql` route from `public.alembic_version`); it is not
`52a829ef718a` once the WP3b revision is deployed.

On the NAS the command runs as a one-shot container of the cycles service, so it sees the same
env file and the same read-only workspace:

```sh
docker compose -p my-pa-remote-mcp -f ... \
  -f ops/nas/remote/compose.cycle-scheduler.remote.example.yml \
  -f ops/nas/remote/compose.comms-ingest.remote.example.yml \
  --profile remote-mcp run --rm --no-deps my-pa-cycle-scheduler \
  python apps/cli/communications_ingest.py --expected-database my_pa \
  --expected-alembic-head <HEAD> coverage --source isrc_...
```

Output is one JSON line: source ids, run ids, closed codes, counts and UTC timestamps. Exit `0`
done, `1` refused (`{"refused": CODE}`), `2` usage, `3` a run finished `partial` or `failed`
(for `rederive`, a snapshot group failed: `messages_failed`).
`coverage`, `reconcile` and `aggregate` refuse `source_not_found` for a source id that was never
admitted.

`reconcile --source isrc_... --file NAME --from ... --to ... --known-before ...` is read-only. It
counts the messages of a range, as stored and as in the named original exports, by what was
proven readable before a moment: `native`, `from_export`, `body_partial`, `conflict`,
`after_cutoff` and `unproven`. `complete` is `true` only when none is open and the coverage of
the range has no hole. A file that was never ingested has no proven moment, so its own messages
count as `unproven`.

## 5. Admission

Admit the canonical folder, then the two rich publications (Manager ruling R2), each as its own
source naming its exact file. Record the three printed `ingest_source_id` values.

```sh
python apps/cli/communications_ingest.py <assertions> admit \
  --consumer communications_evidence_v2 --workspace mcp \
  --path-prefix "My PA/Daily Intelligence/communications/" --file-pattern "*-comms.json"
python apps/cli/communications_ingest.py <assertions> admit \
  --consumer communications_evidence_v2 --workspace mcp \
  --path-prefix "<RICH_FOLDER_1>/" --file-pattern "<RICH_FILE_1>" --disabled
python apps/cli/communications_ingest.py <assertions> admit \
  --consumer communications_evidence_v2 --workspace mcp \
  --path-prefix "<RICH_FOLDER_2>/" --file-pattern "<RICH_FILE_2>" --disabled
```

`<RICH_FOLDER_n>` is the publication's workspace-relative folder under `My PA/Daily
Intelligence/`, and `<RICH_FILE_n>` its file name. A name containing `*`, `?` or `[` is written
with each such character in brackets (`[*]`). The rich sources are admitted `--disabled`: they
are one-off publications, so the scheduled poll has nothing to watch there, and a backfill
works on a disabled source. A second admission of the same location refuses
`source_already_admitted`; an unregistered consumer refuses `consumer_not_registered`.

## 6. Backfill

Dry run first. It lists, reads, parses and counts exactly as the backfill will, and writes
nothing (no run, no snapshot, no path):

```sh
python apps/cli/communications_ingest.py <assertions> backfill --source <CANONICAL> --dry-run
```

Check `outcome: completed`, `snapshots_new` equal to the number of publications, and
`snapshots_rejected: 0`. Then backfill each source:

```sh
python apps/cli/communications_ingest.py <assertions> backfill --source <CANONICAL>
python apps/cli/communications_ingest.py <assertions> backfill --source <RICH_1>
python apps/cli/communications_ingest.py <assertions> backfill --source <RICH_2>
```

`--file NAME` (repeatable) or `--glob PATTERN` narrows a backfill. Files are applied oldest
window first, one transaction each, so a stopped backfill leaves a consistent prefix: run it
again and the ingested SHA-256 values are counted `snapshots_already_known`. A rerun of a
finished backfill writes only its run row and one run link per snapshot.

## 7. Monitoring

```sh
python apps/cli/communications_ingest.py <assertions> coverage --source <CANONICAL>
python apps/cli/communications_ingest.py <assertions> coverage --source <CANONICAL> \
  --from 2026-10-17T04:00:00Z --to 2026-11-20T14:12:05Z
python apps/cli/communications_ingest.py <assertions> aggregate \
  --source <CANONICAL> --source <RICH_1> --source <RICH_2>
```

- `coverage`: merged intervals (inclusive ends), `gap_count` and `gap_seconds`, `freshness_seconds`
  (now minus the latest covered instant), per-lane states (`not_authorized` is reported as such),
  and `rolling_30d`: the 30 days ending at the latest covered instant (`start` is `end` minus
  30 days, `end` is `latest_covered`), `complete` or `partial` with its gaps, or `none` with null
  `start`/`end` when nothing is covered. Read `freshness_seconds` for staleness (no new
  publication since `latest_covered`) and `rolling_30d` for holes inside the covered span; the
  rolling read never turns `partial` just because the newest publication is late.
  A source with less than 30 days of covered history reads `partial`, with one leading gap,
  until 30 days are covered; that is expected after a first admission or a short backfill.
  `--from`/`--to` reads one range the same way, over exactly the instants given.
- `aggregate`: snapshots by status, rejection codes, superseded paths, runs by trigger and
  outcome; observations by classification, folder role and lane verification; quarantined
  records and reasons; distinct items and messages; multi-lane items; messages flagged
  `identity_conflict`; identifiers per kind; and the merged coverage of all named sources.
- The poll's log line is `{"event": "comms_ingest.run", "sources": N, "outcomes": {...},
  "counts": {...}}`. `comms_ingest.skipped` means another process held the poll's lock;
  `comms_ingest.failed` means the poll raised and is retried after the interval.
- With slots set, a start logs `{"event": "comms_ingest.schedule", "mode": "slots", "slots":
  [...], ...}` once, and every slot run ends with `{"event": "comms_ingest.slot", "trigger":
  "startup"|"slot", "slot": "HH:MM"|null, "polls": N, "left_unsettled": N, "outcome":
  "completed"|"failed"}`. `left_unsettled` above 0 means a file was still changing after the
  last confirm and waits for the next slot. A failed or raising poll abandons the rest of its
  slot run (`outcome: failed`, or a `comms_ingest.failed` line); the next slot retries.

Read-only checks over the run log (the operator's read-only `psql` route):

```sql
SELECT trigger, outcome, count(*) FROM knowledge.ingest_runs GROUP BY 1, 2 ORDER BY 1, 2;
SELECT started_at, finished_at, outcome, counts->'snapshots_failed', counts->'snapshots_rejected'
FROM knowledge.ingest_runs ORDER BY started_at DESC LIMIT 10;
SELECT status, rejection_code, count(*) FROM knowledge.ingest_snapshots GROUP BY 1, 2;
```

## 8. Enabling the poll

Uncomment `MY_PA_COMMUNICATIONS_INGEST_ENABLED: "true"` in the overlay and recreate the cycles
service. The first poll after a start only observes files (`skipped_unstable`); the second reads
them, and known bytes link `already_known` without a write. Each poll also runs the meeting sync
applier (section 11), which writes nothing to Meetings until the reconciliation latch exists.
To poll at fixed times instead, also set `MY_PA_COMMUNICATIONS_INGEST_POLL_AT` (section 1); the
start-up slot run observes and confirms within the same run, so a restart needs no second slot.

## 9. Failure recovery

- **Failed or partial run.** The failed snapshot's transaction rolled back alone
  (`snapshots_failed`); the rest committed. The next poll or a rerun of the backfill retries it,
  and idempotency makes the retry safe. A run with nothing but failures is `failed`.
- **Rejected snapshot.** Status `rejected` with its `rejection_code`; the row never changes and no
  communications row or coverage window is written. Its path is placed like any snapshot's: it
  supersedes that path's current row, so the path now points at the rejected snapshot. A file
  refused while it was still changing is not rejected: it is `skipped_changing` and retried. To
  recover, the collector publishes corrected bytes, which are a new snapshot and supersede the
  rejected one at the path. Re-publishing the *earlier good* bytes does not recover the path: it
  is a path revert (below), writes nothing, and the path keeps pointing at the rejected snapshot
  (the earlier snapshot's observations and coverage stay).
- **Re-publication.** New bytes at a known path are a new snapshot; the path's earlier row is
  superseded, its observations stay, and coverage keeps both windows (they merge).
- **Path revert.** Earlier bytes reappearing at a path a newer snapshot superseded are counted
  `snapshots_path_reverted` and nothing is written: supersession is one-way, so the newer
  snapshot stays current for that path.
- **`lock_held`.** `run-once` and `backfill` (not `--dry-run`) hold the poll's advisory lock
  (`COMMS_INGEST_LOCK_KEY`, the cycles plane's own) for the whole run. While the scheduled poll
  or another operator run holds it, the command refuses `lock_held` (exit 1) at once and writes
  nothing; run it again when that run has finished (a poll logs `comms_ingest.run`). A poll that
  finds the lock held by an operator run logs `comms_ingest.skipped` and retries next interval.
- **`identity_kind_mismatch` quarantine.** A record whose provider id is already stored under
  the other identity kind is quarantined, for example an item first seen without a Message-ID
  (`provider_id_only`) and later published with one. The two key spaces never merge (ADR-022
  decision 4). This is expected, not a fault. The quarantine recurs, one row per record that
  carries that provider id (two records of one snapshot are two rows), and
  `records_identity_kind_mismatch` rises with each. There is no join: it was ruled out of scope
  (WP3b ruling D11) and the separation stands; a one-direction attach is a WP4 candidate if this
  count is non-zero on real data, so report it when it is. Nothing already stored is changed or
  lost: the earlier message keeps its observations, and the Message-ID message is built from the
  other provider ids that carry it. The quarantined records stay out of the communications rows.
  No operator action.
- **Restart.** Stability memory lives in the process. After a restart the first poll observes
  and the second reads; already-ingested digests are only linked. With slots set, the start-up
  slot run does both, and covers a slot missed while the service was down.
- **Too large or unreadable.** Over the consumer's byte limit is `skipped_too_large`; an
  unreadable or hard-linked file is `skipped_unreadable`. Neither writes a snapshot.

## 10. Disabling

- **Stop the poll.** Comment the switch out again and recreate the service, or `disable` each
  source. For a communications source `enable`/`disable` govern only the scheduled poll; a
  disabled `meeting_sync_v1` source also has its staged publications held from Meetings
  (section 11.8). With the daily cycle and the project-reports poll also off the plane exits 2.
- **Rows stay.** Nothing here deletes a snapshot, run or communication row, and the revision's
  downgrade refuses while rows exist.

## 11. Meeting sync

The ChatLLM calendar collector writes `meeting_sync_v1` publications into the `mcp` workspace;
my-pa ingests them on the same lifecycle, poll and command as communications, then applies them
to Meetings. Sync is **stage-then-apply** (WP3b ruling D1): ingestion only stages; nothing
reaches a Meeting until the Principal has completed the reconciliation pass (section 11.4).
Everything here is part of the R-OP-7 consolidated activation and is unexecuted.

### 11.1 What it does

- **Staging.** A `meeting_sync_v1` snapshot is staged in its own transaction: one
  `meeting_sync_publications` row (stamp, counts, the declared `coverage`) and one
  `meeting_sync_events` row per accepted record (key and provider-owned fields only; no attendee,
  body or description). A quarantined record is counted only (`records_quarantined_<reason>`,
  ruling D14), never stored. Staged events are kept indefinitely (no retention yet).
- **Applying.** After each poll, in the same `comms_ingest` step and under its lock, and after
  every `run-once` and `backfill` (not `--dry-run`), `MeetingSyncApplier.apply_pending` applies
  every staged, unapplied publication of **every** `meeting_sync_v1` source of the Principal
  (whichever `--source` the command named): per source in `(generated_at_utc, file_sha256)`
  order, each publication in its own transaction, events in key order. It creates, updates and
  cancels Meetings as actor `system` (never deletes one), writes Meeting history and Record Events
  (`system.meeting_provider.sync`), and no audit row (ruling D9).
- **The gate.** Until the latch exists the applier writes nothing and counts
  `unapplied_awaiting_reconciliation`.

### 11.2 Prerequisites

1. **Migration** `61fafdfd2986` (section 3) and the overlay of section 3 (the meetings folder is
   under the same read-only `mcp` subtree).
2. **The collector (R-OP-8).** The operator applies the
   [collector checklist](../../docs/architecture/meeting-sync-v1-contract.md#8-collector-implementation-notes)
   once, at **schema version `1.1.0`**, before admission. Check in particular:
   - folder `My PA/Daily Intelligence/meetings/`, one `YYYYMMDD-meetings.json` per UTC date of
     `generated_at_utc`, written under another name and renamed into place;
   - `generated_at_utc` strictly increasing (persist the last stamp; last stamp plus 1 s when the
     clock does not move forward);
   - every timed event whose current start is no earlier than `generated_at_utc` minus 30 days
     (the collector lookback the pass relies on), occurrences expanded, cancelled ones sent as
     `cancelled`, all-day events and recurrence masters not sent, no body or description;
   - **`coverage`** `{start_utc, end_utc, calendar_refs}` on every publication whose calendar read
     completed: only calendars read completely over the whole window are listed; when none was,
     `coverage` is omitted. Never an empty or partial object: it rejects the whole publication
     (`invalid_coverage`). Without `coverage` my-pa never marks a binding `not_seen`.
3. **The client (R-OP-2, D13).** The reconciliation pass runs through the operator's connected
   client: activate ChatLLM profile `chatllm-data-v22` (instead of v15; it contains v16, v17 and v21) and grant
   `meetings.provider.review` and `meetings.provider.reconcile`, with
   `meetings.provider.bind`, to the **operator profile only**, as part of the consolidated
   activation's grants.

### 11.3 Admission and staging

```sh
python apps/cli/communications_ingest.py <assertions> admit \
  --consumer meeting_sync_v1 --workspace mcp \
  --path-prefix "My PA/Daily Intelligence/meetings/" --file-pattern "*-meetings.json"
python apps/cli/communications_ingest.py <assertions> backfill --source <MEETINGS> --dry-run
python apps/cli/communications_ingest.py <assertions> backfill --source <MEETINGS>
```

Record the printed `ingest_source_id` as `<MEETINGS>`. The backfill stages what the folder
already holds; with the poll on (section 8) later files are staged as they arrive. The run's
`counts` carry `records_total`, `records_staged` and `records_quarantined` (and one
`records_quarantined_<reason>` per reason), with `records_total = records_staged +
records_quarantined`; its `meeting_sync_apply` object reads
`{"unapplied_awaiting_reconciliation": N}` until the pass is complete. A rejected snapshot
(for example `invalid_coverage`, or a missing `generated_at_utc`) stages nothing; the collector
must publish corrected bytes.

### 11.4 The reconciliation pass

The pass exists so sync does not duplicate the Meetings already made by hand (sync never matches
by title or time). It is done once, through the connected client, and it is one-way.

1. **Review.** `meetings.provider.review` answers the pass state (`pending`, `unreviewed_count`),
   up to 100 in-scope Meetings per page (not cancelled, starting no earlier than 30 days ago,
   with neither a binding nor a mark; page with `after` = `next_after`), and beside them the
   staged calendar events whose key is bound to nothing: at most 200 per page, by start then
   key, with `unbound_provider_events_total` and `unbound_provider_events_truncated` (more
   remain). While `unbound_provider_events_next` is not `null`, review again with
   `events_after` = that value to read the next page of events, until it is `null`: every
   event is reachable before the latch. If a new publication is staged during the sweep,
   restart the event sweep without `events_after`. The event cursor and the Meetings' `after` are
   independent. The two lists are never paired: the operator decides every match.
2. **Reconcile.** `meetings.provider.reconcile` with up to 50 items per call, each either
   `bind` (the Meeting, its `expected_version`, and the event's `provider_event_ref` from the
   review, or its full key; `adopt_provider_series` when the Meeting's series must follow the
   provider's) or `no_provider_event` (a Meeting the calendar does not have). Items are
   independent: a refused item changes nothing and the others apply. To retry it, either
   resend the **same batch** under the same idempotency key with the item fixed in place (the
   other items replay; the fixed one is evaluated again), or send the fixed item under a
   **new** idempotency key. Do not resend only the fixed item under the same key: its index
   may change, and a bind item's derived key is the batch key plus its index, so it collides with
   the bind item that had that index in the first send and is refused `idempotency_conflict`.
   There is no "mark all". Bound keys leave the event list, so repeat review then reconcile
   until `unreviewed_count` is `0`.
3. **Latch.** The reconcile that leaves no in-scope Meeting unreviewed answers `pass.state`
   `complete` and `sync_enabled: true`: the latch is recorded once and cannot be undone. When
   nothing is left to review, a reconcile with `items: []` records it.
4. **First apply.** The next poll, `run-once` or `backfill` applies every staged publication,
   the ones staged before the latch included: unbound events become new Meetings, bound ones
   update their Meetings. Check its `meeting_sync_apply` counts (section 11.6).

### 11.5 After the latch

- **Post-latch duplicate risk.** A Meeting made by hand after the latch, for an event the
  calendar also carries, is not matched: sync creates a second Meeting for that event. There is
  no delete or merge. Cancel the hand-made one (`meetings.update` with `status` `cancelled`) and
  keep the synced one, which sync keeps current. To avoid it, create calendar meetings in the
  calendar, not by hand, or bind the hand-made Meeting (`meetings.provider.bind`, or a
  reconcile item) before the publication carrying its event is applied.
- **The review stays usable.** It still lists in-scope Meetings without a binding or mark and
  the unbound staged events, so a hand-made Meeting can be bound or marked later; the latch is
  unaffected.
- **Unbind and tombstones.** An unbind (`meetings.provider.bind` `unbind`) records a tombstone
  for that key: sync then skips the key (`events_skipped_unbound_key_suppressed`) instead of
  creating a duplicate Meeting, and the review lists the event `suppressed: true`. Binding the
  key again (to that or another Meeting) wins; the tombstone stays, and there is no way to
  release it so sync re-creates the Meeting.
- **`not_seen`.** A bound event missing from a publication whose `coverage` lists its calendar,
  with its Meeting's current start inside the window, marks the **binding** `not_seen`
  (`bindings_marked_not_seen`). It is state only: the Meeting is never changed or cancelled, and
  the next publication that carries the event restores it. Any quarantined record in the
  publication suppresses the whole pass (`not_seen_suppressed_quarantine`). An event moved out
  of the window may read `not_seen` until it is seen again.

### 11.6 Monitoring

The poll logs one `meeting_sync.apply` line after each `comms_ingest.run`, with the applier's
counts; `run-once` and `backfill` print the same object under `meeting_sync_apply`. All are closed
names and integers:

| Count | Meaning |
| --- | --- |
| `unapplied_awaiting_reconciliation` | staged publications waiting for the latch (before the pass only) |
| `publications_applied` | publications applied this call |
| `publications_skipped_stale`, `publications_skipped_ordering_conflict` | a stamp older than, or equal to, the source's newest applied publication: nothing applied (a producer clock regression shows here) |
| `publications_held_source_disabled` | staged publications of a disabled source, held (section 11.8) |
| `publications_failed` | a publication whose transaction failed (section 11.7) |
| `events_created`, `events_updated`, `events_unchanged`, `events_replayed`, `events_skipped` | per event; each skip also counts `events_skipped_<diagnostic>` (for example `stale_record_skipped`, `cancelled_unknown_skipped`, `unbound_key_suppressed`) |
| `bindings_marked_not_seen`, `not_seen_suppressed_quarantine` | section 11.5 |

Read-only checks (the operator's read-only `psql` route):

```sql
SELECT ingest_source_id, apply_outcome, count(*), max(generated_at_utc)
FROM knowledge.meeting_sync_publications GROUP BY 1, 2 ORDER BY 1, 2;
SELECT ingest_source_id, snapshot_id, generated_at_utc, quarantined_count
FROM knowledge.meeting_sync_publications WHERE applied_at IS NULL
ORDER BY ingest_source_id, generated_at_utc LIMIT 10;
SELECT completed_at, reviewed_meetings FROM knowledge.meeting_provider_reconciliation_passes;
SELECT provider_state, count(*) FROM knowledge.meeting_provider_bindings GROUP BY 1;
SELECT count(*) FROM knowledge.meeting_provider_key_tombstones;
```

### 11.7 `publications_failed`

A publication whose apply transaction raised rolled back alone, stays unapplied, and **blocks
its source**: the applier stops that source's pass there, so no later publication of it can be
applied ahead of it, and every later poll retries it. The other sources continue. `run-once` and
`backfill` exit `3` while it fails, and the poll step reports the attempt failed.

- **Find it.** It is the source's oldest unapplied publication after the latch (the second query
  of section 11.6). The counts carry no error text, by design.
- **Transient** (a lock timeout, a restart): it clears on the next poll; `publications_failed`
  stops and `publications_applied` resumes.
- **Persistent** (it recurs every poll): the failure is in the data or the code, not the
  schedule. Disable the source (section 11.8) so the poll stops retrying, take a copy of the
  database into an isolated environment and run `run-once` there to reproduce it, and fix the
  cause. Nothing is skipped by hand: there is no command that marks a publication applied.

### 11.8 Disabling

- `disable --source <MEETINGS>` stops the poll staging new files **and** holds the source's staged
  publications: once the latch exists they are counted `publications_held_source_disabled` and
  nothing of theirs reaches a Meeting (a disable committed during a run holds the rest of that
  source). A backfill of a disabled source still stages. `enable --source <MEETINGS>` resumes
  them, in order, at the next poll or `run-once`.
- Turning the poll off (`MY_PA_COMMUNICATIONS_INGEST_ENABLED`, section 10) stops scheduled
  staging and applying alike: there is no separate apply schedule. An operator `run-once` or
  `backfill` still applies what is staged for every enabled source, once the latch exists.
- Nothing deletes staged publications, events, marks, the latch or tombstones; the WP3b
  revision's downgrade refuses while any exists.

## 12. Rederive and the FTS measurement (WP4)

WP4 changed two stored derivations: `comms_search_text_v2` anchors the two disclaimer markers
that v1 matched anywhere in a body, and `comms_identifiers_v2` adds the change-order family
(`co`, `pco`, `cor`), `:` separators and the submittal and `FP&L` forms. New ingestion writes
v2 at once. Messages already stored keep their v1 text and rows until `rederive` brings them to
the current versions (WP4 rulings D2, D3). The revision `fa18ef3d9bc0` must be applied first.

### 12.1 Rederive

Dry run first. It reads only the due set from the database, reads no file, writes nothing and
takes no lock:

```sh
python apps/cli/communications_ingest.py <assertions> rederive --dry-run
python apps/cli/communications_ingest.py <assertions> rederive [--source <CANONICAL>] [--limit N]
```

- **Due.** A message is due when its `search_text_version` or its `identifiers_version` is not
  the current one, or it is flagged `source_unavailable`. `messages_due_text` and
  `messages_due_identifiers` split the due set. `--source` limits it to messages whose text
  pointer names a snapshot of that source (`source_not_found` for an unknown one).
- **Bounded and resumable.** At most `--limit` due messages per run (default 1,000, at most
  20,000), by message id; the rest are `messages_deferred`. The due set is the stored state, so
  run it again until `messages_checked` is `0`; a finished rerun writes nothing.
- **The file is re-read and verified.** Each text-due snapshot is read once through the same
  read-only workspace store (`stat`, then `open_download` bound to that version, by the
  snapshot's known paths, current path first) and accepted only when its SHA-256 equals the
  snapshot's (`snapshots_read`). The text is derived again from the same record, so the pointer
  and the body columns do not move; `messages_text_changed` counts the messages whose text grew
  (the v1 text is always a prefix of the v2 text). `search_document` is regenerated by the server.
- **Missing or changed file.** When no path yields matching bytes (`snapshots_unavailable`) the
  stored text is kept, the message is flagged `source_unavailable`
  (`messages_source_unavailable`), and its v2 identifiers are still extracted from the stored
  text (ruling R9). Such a message stays due; once the original bytes are back, the next run
  rebuilds it and clears the flag (`messages_source_restored`).
- **`messages_pointer_mismatch`** means the snapshot no longer holds the record the message's
  pointer names; nothing is written for it. **`snapshots_unparseable`** means the parser now
  rejects bytes it once accepted; its messages count `messages_failed` and stay due.
- **One transaction per snapshot**, under the poll's lock `COMMS_INGEST_LOCK_KEY`: while a poll
  or another run holds it the command refuses `lock_held` (exit `1`) and writes nothing. A failed
  snapshot rolls back alone and counts its messages `messages_failed`; the exit is then `3`.
- **No audit row and no capability**, as for every command here. Output is one JSON line:
  `dry_run`, the two current versions and the closed counts; never a path, digest, subject or id.
- **Prune is deferred (ruling R4).** `communication_identifiers` stays append-only: the v1 rows
  stay beside the v2 rows, reads filter by the configured version
  (`MY_PA_COMMUNICATIONS_IDENTIFIER_VERSION`, default v2), and there is no `--prune-version`.
  `aggregate` reports identifiers per extractor version, so the two never mix.

After the rederive, `aggregate` shows the v2 identifier rows, and in this read-only check every
message not flagged `source_unavailable` is at `comms_search_text_v2` and `comms_identifiers_v2`:

```sql
SELECT search_text_version, identifiers_version, source_unavailable, count(*)
FROM knowledge.communication_messages GROUP BY 1, 2, 3 ORDER BY 1, 2, 3;
```

### 12.2 `measure-fts` (ruling D4)

```sh
python apps/cli/communications_ingest.py <assertions> measure-fts [--source <CANONICAL>] [--limit N]
```

Read-only and counts only. Over stored messages with text (at most `--limit`, default 20,000,
in batches of 500) it forms probe terms per message: the surface form of each current-version
identifier row (`identifier`) and the alphabetic parts of three or more letters of its
participants' address local parts (`name`). Per class it prints `probes`, `present` (the term
occurs in subject and text), `english_hit_of_present` and `simple_hit_of_present` (each
configuration's full-text match), `english_miss_simple_hit`,
`english_miss_covered_by_identifier` (identifier probes: the identifier index answers them),
`english_miss_uncovered` (name probes nothing else answers) and `stopword_empty` (the `english`
query is empty: a name that is an English stop word, such as "Will" or "Don").
`english_miss_uncovered_material` is true when a class's uncovered misses exceed
`material_share` (1%) of its present probes. D4 keeps `english` unless that loss is material
for identifiers or names; stop-word names are the expected loss, and the participants filter
answers name lookups by address. Run it after the rederive so the identifier rows are current.

### 12.3 The read switch and activation (WP4)

The three reads answer from the stored rows; they never read a workspace file. Activate in this
order, as part of the consolidated activation (communications contract section 20.6); each step
is the operator's:

1. **Migrate.** The image holds `fa18ef3d9bc0`, and the database is migrated to the single head
   (section 3).
2. **Rederive.** `rederive --dry-run`, then `rederive` until `messages_checked` is `0`
   (section 12.1), so the stored text and identifiers are v2 before a client searches them. Then
   `measure-fts` if the full-text figures are wanted (section 12.2).
3. **The switch.** Set `MY_PA_COMMUNICATIONS_ENABLED=true` on the gateway service (and
   `MY_PA_COMMUNICATIONS_IDENTIFIER_VERSION` only to roll back to v1, which answers only for
   messages that still carry v1 rows) and recreate it. `capabilities.get` then lists the 3
   names `available`. A restricted MCP database role composition never serves them (its roles
   hold no privilege on the communications tables).
4. **The grants and the profile.** The client is the operator's connected client. Activate the
   ChatLLM profile `chatllm-data-v22` (it contains v16, v17 and v21) and grant, to the **operator profile
   only**, each with purpose `communications_read`:

   | Capability | Purpose |
   | --- | --- |
   | `communications.search` | `communications_read` |
   | `communications.read` | `communications_read` |
   | `communications.coverage` | `communications_read` |

   With the switch on, `profile-plan` adds exactly these three; with it off, v17 desires exactly
   the v16 set. No grant goes to a non-operator principal, and no change in the repository
   writes one.

**What a client sees.** Every search and read answer states the stored search-text versions,
the identifier version (and, for a search, `identifier_version_pending`, the messages whose rows
are not yet at it) and the coverage of the range searched or of each message's snapshot. A
search may say `text_fallback: "simple_stopwords"` (a stop-word name matched through the
`simple` configuration) or `query_state: "no_searchable_terms"`. A cursor is bound to the
request and the caller's grants: after a grant change the answer is
`cursor_state: "scope_changed_restart_required"` and the client starts again without it. A
withheld or truncated body has no text, and no raw body is ever returned.

**Disabling.** Set the switch off and recreate the gateway; the 3 names disappear and calls
answer `unsupported`. Rows and grants are untouched; revoke the grants separately if wanted.

## 13. Meeting-context reads (WP5)

Follow the operator-gated [WP5 deployment runbook](communications-wp5-deployment.md) for the
release sequence and approval handoff within the consolidated activation.

### 13.1 What it answers

`meetings.context.read` takes 1 to 10 of the caller's Meeting ids (`lookback_days` 1–90,
default 14; `per_meeting_limit` 1–50, default 15) and answers, per Meeting, its core and
attendees, the provider binding state, a `communications` section and a `pulse` section
(communications contract section 15). The communications section is the messages that share a
participant with the Meeting's attendees, carry an identifier of its title, prep, notes or
description, carry its Project's number, or match its title terms, in the lookback window
before its start; with the reasons each matched (`matched_by`), the tier, a 300-character
snippet of the derived text (never a raw body), the coverage of the window and its gaps, and
the closed `missing[]` codes. The `pulse` section is the linked Project's latest project-report
counts and the RFIs whose numbers the Meeting or its messages name.

- **Synced Meetings have no attendees** (WP5 ruling D1, risk K1): calendar sync stores none, so
  a synced Meeting's context rests on its identifiers, its Project number and its title, and
  says `no_attendee_address`. Attendees added by hand are used.
- The owner's own addresses are excluded from the participant match (`self_from_sent_lane_v3`:
  the sent lane's acting addresses, `sender` when present, else `from`);
  without a sent lane every Meeting says `self_unknown`.
- A PULSE read error fails the whole request (ruling D-7): it is never answered as a partial.

### 13.2 Switches, purpose, profile and grants

- **Switch.** No switch of its own (ruling D2): it is served exactly when
  `MY_PA_COMMUNICATIONS_ENABLED` is on (section 12.3); off, it is withheld and an invocation
  answers `unsupported`. The `pulse` section is read only with `MY_PA_PROJECT_REPORTS_ENABLED`
  on; off, each Meeting answers `pulse.state` `unavailable` with reason `reads_disabled`.
- **Purpose.** `communications_read`, the only purpose it permits; no new purpose.
- **Profile.** ChatLLM `chatllm-data-v22` is v21 plus the two WP-MS3 override writes (section 17); v21 is v20 plus `meetings.context.read`, `DATA_CONDITIONAL`
  on the existing `COMMUNICATIONS` prerequisite. With the switch off, v21 desires exactly the
  v20 set.
- **Grants (documented, not issued).** At the consolidated activation, after the read switch,
  the operator grants to the **operator profile only**:

  | Capability | Purpose |
  | --- | --- |
  | `meetings.context.read` | `communications_read` |

  No grant goes to a non-operator principal, and no change in the repository writes one.

### 13.3 `measure-context` (counts only)

The Manager's latency measurement on the isolated database that holds the corpora. It is
read-only and takes no lock: every transaction and connection it opens is `READ ONLY`, so a
write would fail and nothing is written, and it runs while the poll holds
`COMMS_INGEST_LOCK_KEY` (WP5-R3 F6). The isolated database holds no real Meeting, so the command builds
`--meetings` in-memory probe Meetings, never persisted, from the corpus (anchors spaced over the
covered range, the participants of a message before each anchor as attendees, the window's 2
most frequent identifiers, a fixed synthetic title, the Projects with an active project-report
binding round-robin) and times the capability's own assembler over them:

```sh
PYTHONPATH=src python apps/cli/communications_ingest.py \
  --expected-database <DATABASE> --expected-alembic-head <HEAD> \
  measure-context --meetings 10 --runs 40 --lookback-days 14 --per-meeting-limit 15
```

The 4 bounds are optional (those values are the defaults; at most 10 Meetings, 500 runs,
90 days and 50 per Meeting). Run it a second time with `--lookback-days 90
--per-meeting-limit 50` for the maximum shape.

It prints one JSON line: `latency` (p50, nearest-rank p95 and maximum in milliseconds, and the
statements per batch, for 1 and `--meetings` Meetings, each with the project-report reads off
and on; the statements exclude the 7 Meeting input reads that in-memory probes do not make);
`targets` (whether ruling D15's targets are met for the shapes measured; a target, not a gate);
`per_probe` (the input counts, `missing[]`, `matched_total`, `returned`, the matches by tier and
by `matched_by` reason, the coverage state and gaps, the `pulse` state and its RFI states);
`coverage` and `pulse` totals; `self_addresses` (state and count); `bridge` (the stored
non-ASCII participant addresses, their truncation and the bridged spellings, ruling D11); and
`quarantined_identity_kind_mismatch` (question Q5: D11 reopens only if it is above 0). It never
prints an address, subject, snippet, name, title, Project number, identifier or id. It refuses
`target_mismatch` on a database or head mismatch, as the other commands do, and
`statement_timeout` when the statement timeout cancels it. Only a lost or refused connection is
`database_unreachable`; any other database error during the measurement is
`read_only_violation` (a write was attempted), `evidence_unavailable` (a store read failed) or
`measurement_failed`, counts-only codes.

### 13.4 Automated senders (WP5-2)

The owner's own automated mail (a digest from one no-reply sender, say) can match a Meeting on
its Project number and crowd the attendees' threads out of the first 15 messages. Ranking
`meeting_context_rank_v2` (communications contract section 15, "As built in WP5-2") lists the
messages of the senders in `MY_PA_COMMUNICATIONS_AUTOMATED_SENDERS` after every other message,
whatever their tier; they are still returned (`automated: true`), never hidden.

- **Value.** Comma-separated exact email addresses, blanks around an entry ignored, compared
  case-folded with the message's stored `from` address: no wildcard, no domain match. At most 50
  entries, each a syntactically valid ASCII address. An empty entry, an invalid address or a
  51st entry refuses to start with a settings error that names the variable and never the
  value. Empty (the default) demotes nothing.
- **Disclosure.** The answer states `versions.automated_senders_count` only, never an address.
  `communications.search` ignores the setting.
- **Setting it in production.** Add the variable to the environment of every process that
  serves `meetings.context.read`: the gateway service and the remote MCP service (their env
  overlays), with the same value in both, for example
  `MY_PA_COMMUNICATIONS_AUTOMATED_SENDERS: "digest.noreply@example.org"`, then recreate both.
  The cycles plane does not read it. A read afterwards states
  `versions.automated_senders_count` equal to the number of distinct addresses set; check that
  number, not the addresses. To undo, remove the variable (or set it empty) and recreate.

### 13.5 Mail status in the context (WP-MCS)

`meetings.context.read` answers each returned message's `status` (the part `communications.search`
answers), each Meeting's `communications.status_summary` over its whole matched set (with
`truncated_waiting_on_me`), and `status_state` (communications contract section 15, "As built in
WP-MCS"). Nothing to enable: it reads the WP-MS2 projection, so before the first `restatus` the
statuses and summaries are `null` and `status_state` is `not_computed` (section 16.1).

- **Clients refresh their tool lists.** The tool's published field descriptions changed (the
  payload digest was re-accepted), so after the deploy each connected client (ChatLLM, ChatGPT,
  Grok) should refresh or reconnect to re-read the tool list; no grant or profile changes.
- **Check (counts only).** A read states `versions.status_rule` `mail_status_v1` and
  `status_state` `ready`; compare a Meeting's `status_summary.conversations_total` with its
  `matched_total` (equal by construction).

## 14. Mail-status signals (WP-MS1)

Collector 2.1 (`communications_evidence_v2` minor 1) adds per message Outlook's last verb and
its time, the item's last modification, the follow-up flag, the conversation index, the
`In-Reply-To` and `References` headers and the `supplementary` marker (contract section 2.1).
Parser v2 stores them as facts, one row per observation in `communication_observation_signals`,
and records one `communication_signal_passes` row per snapshot (contract section 5.5). WP-MS2
computes and reads the status from them (section 16); there is no switch, capability or grant here.
The revision `dfbe616e7ccd` must be applied first.

### 14.1 Before the first 2.1.0 file (Manager ruling Q2)

The collector must keep `body` unchanged and put the new-only text in `unique_body`. A new-only
`body` disagrees with the body digest of the same message's other lane or earlier file, and is
quarantined (`provider_id_conflict`, or `identity_conflict` across publications). Check the
file aggregate before the first 2.1.0 backfill (counts only):

```sh
PYTHONPATH=src python -m my_pa.infrastructure.communications.aggregate_cli <FILES>
```

Each file's `records.by_reason` must show no `provider_id_conflict` and the run's
`records_identity_conflict_cross_publication` must stay 0; otherwise stop (WP-MS1 STOP
condition). Its `signals` block counts the usable records with signals, `supplementary`, the
last verb by name (`absent`, `invalid`, `unrecognized` otherwise), the flag by status (or state)
and each signal's state. The `diagnostics.code_counts` name every malformed signal
(`last_verb_invalid`, `flag_status_unrecognized`, `conversation_index_invalid`, ...); a
malformed signal never degrades or quarantines a record.

### 14.2 Ingestion

From the deployment of parser v2, every applied snapshot writes its signal rows and its pass
row in its own transaction (a 2.0.x file writes a pass with `observations_with_signals = 0`).
The run counts gain `observation_signals_added` and `records_supplementary` when non-zero.
`records_supplementary` counts the supplementary records that receive an observation. A
`backfill --dry-run` counts it before the cross-publication identity checks, so a record that
the real run then quarantines (`identity_conflict`, `identity_kind_mismatch`) is counted by the
dry run only. The signal rows also carry the two `unique_body` declarations
(`unique_body_new_only`, `unique_body_truncated_at_quote`: true, false or null; the derivation
string is never stored), and `aggregate` counts each as `true`, `false` and `null`. A
`Message-ID` value (`in_reply_to`, a `references` token) is stored only when it is printable
ASCII; anything else is dropped with its diagnostic and the record still ingests.
`aggregate` gains a `signals` block: rows, `supplementary`, `by_last_verb`, `by_flag`, the two
time states, and `snapshots_with_pass` / `snapshots_without_pass` over the sources' ingested
snapshots.

### 14.3 Backfilling signals for snapshots ingested before WP-MS1

Snapshots ingested before parser v2 have observations but no pass row, and are never re-applied
(`already_known`). `rederive --signals` writes their signal rows. Dry run first; it reads only
the due set, reads no file, writes nothing and takes no lock:

```sh
python apps/cli/communications_ingest.py <assertions> rederive --signals --dry-run
python apps/cli/communications_ingest.py <assertions> rederive --signals [--source <ID>] [--limit N]
```

- **Due.** An ingested snapshot of a `communications_evidence_v2` source with no pass row for
  `comms_signals_v1`. At most `--limit` per run (default 1,000, at most 20,000), by snapshot id;
  the rest are `snapshots_deferred`. Run it again until `snapshots_checked` is `0`; a finished
  rerun writes nothing.
- **The file is re-read and verified** exactly as in section 12.1 (current path first, bound to
  its version, SHA-256 equal to the snapshot's). Each stored observation is matched to its record
  by ordinal, classification and body digest; then the signal rows and the pass row are written
  in one transaction (`snapshots_backfilled`, `signal_rows_added`, `observations_checked`). The
  observations themselves are never touched.
- **Left due (exit `3`).** `snapshots_unavailable` (no path yields the original bytes),
  `snapshots_unparseable` (the parser now rejects them), `snapshots_mismatch` (a stored
  observation has no matching record) and `snapshots_failed` (the transaction failed) write
  nothing for that snapshot. `snapshots_current` means another run wrote the pass first.
- Under the poll's lock `COMMS_INGEST_LOCK_KEY` (`lock_held`, exit `1`, while a poll runs).
  Output is one JSON line with `mode: "signals"`, `signals_version` and the closed counts.

Read-only check afterwards (counts only):

```sql
SELECT signals_version, count(*), sum(observations_with_signals)
FROM knowledge.communication_signal_passes GROUP BY 1;
SELECT flag_state, flag_status, count(*)
FROM knowledge.communication_observation_signals GROUP BY 1, 2 ORDER BY 1, 2;
```

### 14.4 Downgrade

`dfbe616e7ccd`'s downgrade refuses (`restrict_violation`) while either table holds a row; it
deletes nothing. Both tables are append-only and refuse TRUNCATE.

## 15. Residuals

- `poll_enabled` stops at the first source whose workspace is unavailable; the poll is then
  logged `comms_ingest.failed` and retried after the interval.
- Every run (poll, `run-once` and backfill) reads and prepares every fresh file before its first
  snapshot transaction, holding each file's bytes and parsed publication together until the run
  applies them: at most the consumer's limit (64 MiB) times the number of fresh files, plus the
  parsed form. The first poll or backfill over the canonical 29-file folder holds all of them at
  once; size the cycles container's memory for that.
- A file whose parse raises (not a rejection: the handler failed) is counted `snapshots_failed`,
  writes nothing and is not remembered as finished, so every later poll reads and prepares it
  again until its bytes change. A `snapshots_failed` count that recurs every poll is that file.
- `aggregate` counts are over the rows the named sources' snapshots produced, deduplicated
  across sources; the WP1 file-level aggregate counts each publication separately.
- Meeting sync: a Meeting made by hand after the latch can be duplicated (section 11.5);
  `not_seen` is only as good as the collector's `coverage` claim; a tombstone cannot be released;
  staged publications and events are never pruned (retention deferred, ruling D14).
- Rederive and identifiers: the v1 identifier rows are never pruned in WP4 (ruling R4); a message
  whose file stays missing stays `source_unavailable` with its v1 text, and every rederive
  re-checks it.
- `measure-fts` refuses `statement_timeout` when the statement timeout cancels it; rerun with a
  lower `--limit`. In the `identifier` class every probe is covered by the identifier index by
  construction, so `english_miss_uncovered` is 0 there and `material` is decided by the `name`
  class alone.
- Search text v2 (review WP4-R1, finding F3, accepted as design of record): in a short message
  (at most 15 non-blank lines, so the whole message is the trailing region) a paragraph that
  starts with "Disclaimer" or "If you have received this email in error" is cut, with every
  identifier after it. For example, a greeting, a blank line, then "Disclaimer language for the
  contract is attached; please review RFI 12 ..." keeps only the greeting. The Manager's corpus
  count is 89 messages with `disclaimer_removed` under v2.
- Identifiers v2 (review WP4-R1, finding F6, accepted residuals): `CO: 25 ppm` (a carbon
  monoxide reading) reads as `co:25`, and the spaced thousands form `RFI 1 740` reads as
  `rfi:1`. A number followed by `:` and a digit (`RFI 10:30`) or directly by a letter
  (`PCO 12a`, `RFI 174A`) yields nothing, so a revision suffix is not searchable as an
  identifier; full-text search still finds it. `fpl` accepts exactly `FPL`, `FP&L` and `F.P.L.`.
- Identifiers (WP4-C ruling): the prefixed RFI number form `RFI CON-132` is recognized by neither
  version, so such an RFI is found by full text only; a later extractor version may add it.
- Reads: the stop-word fallback costs about 470 ms at p50 at real-corpus size (accepted for
  interactive search); WP5 measures the 10-Meeting context latency (`measure-context`,
  section 13.3).
- Meeting context: synced Meetings carry no attendees, so their context has no participant
  match (`no_attendee_address`); attendee sync is a follow-up WP (ruling D1).
- Signals (WP-MS1): a snapshot whose file stays missing or changed stays due for
  `rederive --signals`, and the lowest snapshot ids are visited first, so such a snapshot is
  re-read on every run; `snapshots_deferred` and the exit `3` show it. The flag date-times and
  the threading headers carry no state of their own: a malformed one is dropped (with its
  diagnostic) and reads as absent.
- Untrusted text in v1 fields (WP-MS1 review, ruling F2; pre-existing, unchanged): `subject`,
  `conversation_id` and `internet_message_id` are stored as the producer sent them. A NUL or a
  lone surrogate there cannot be stored in PostgreSQL text, so such a snapshot is expected to fail
  to apply (`snapshots_failed`) rather than be sanitized (not measured in WP-MS1). The signal
  values are printable-ASCII only; the v1 fields keep their v1 behaviour until a separate work
  package changes it.

## 16. Mail status (WP-MS2)

The revision `4c1d7e0b9a52` adds the status projection (contract section 5.6). Every applied
snapshot recomputes its touched conversations in its own transaction; `rederive --signals` and
`rederive` recompute theirs. A self-set change (a new owner address in a verified sent lane)
makes the other rows stale until the sweep or `restatus` reaches them. Until a run leaves
nothing due, both reads answer `status_state: "not_computed"` with statuses null.

### 16.1 Restatus

```sh
python apps/cli/communications_ingest.py <assertions> restatus --dry-run
python apps/cli/communications_ingest.py <assertions> restatus [--limit N]
```

- **Due.** A conversation (or a message without one) with a message lacking a status row, or
  holding one of another rule version or self fingerprint. At most `--limit` per run (default
  20,000), by key; the rest `keys_deferred`. Run it again until `keys_checked` is `0`; a
  finished rerun writes nothing (`messages_written` and `conversations_written` 0).
- **Full pass.** When a run leaves nothing due, `full_pass_recorded` is `1` and the reads answer
  `ready` from then on (`partial_stale` with a count while any row is stale).
- One transaction per 200 keys; a failed batch rolls back alone (`batches_failed`, exit `3`).
- Under `COMMS_INGEST_LOCK_KEY` (`lock_held`, exit `1`, while a poll runs); the dry run takes no
  lock. Output is one JSON line: `complete` (`keys_deferred` is `0`), `rule_version`,
  `self_state` and the closed `RESTATUS_COUNT_KEYS`.

### 16.2 Verify (the determinism proof)

```sh
python apps/cli/communications_ingest.py <assertions> restatus --verify
python apps/cli/communications_ingest.py <assertions> restatus --verify --limit N   # a sample
```

Recomputes every key from the stored facts and compares it with the stored rows, field by field
(all but `computed_at`); it writes nothing and takes no lock. With no `--limit` it pages through
**every** key (200 per transaction, no default cap: the 20,000 default applies to `restatus`
only). `verify_mismatches` must be `0` and `complete` `true` (exit `0`); any mismatch, or any
`batches_failed`, is exit `3`. With `--limit N` short of the key count it checks the first `N`
keys only and says so: `keys_deferred` is the unchecked count, `complete` is `false` and the
exit is `4` (a mismatch in the sample is still `3`). An exit `4` is never a pass; rerun without
`--limit` for the proof. Run it after `restatus` has left nothing due: a stale row is a mismatch
by definition.

### 16.3 The sweep

The cycles plane's comms step, after each poll and the meeting-sync apply, still under its lock,
recomputes at most 2,000 due keys and logs one counts-only line (`comms_status.sweep`). A failed
batch fails the step; the next poll retries.

### 16.4 Automated senders and the reads

`MY_PA_COMMUNICATIONS_AUTOMATED_SENDERS` is applied at read time (stage B): a change needs no
recompute and takes effect on the next read. The answers state `automated_senders_count`, never
an address.

Read-only check (counts only):

```sql
SELECT status, basis, count(*) FROM knowledge.communication_status_messages GROUP BY 1, 2 ORDER BY 1, 2;
SELECT rule_version, self_state, full_pass_rule_version FROM knowledge.communication_status_state;
```

### 16.5 Downgrade

`4c1d7e0b9a52`'s downgrade refuses (`restrict_violation`) while any status table holds a row; it
deletes nothing. The tables refuse DELETE and TRUNCATE.

### 16.6 After the self-rule change to `self_from_sent_lane_v3` (WP-SELFADDR; operator)

The self set and authorship now use the acting address (`sender` when present, else `from`;
for a message with a `sent` observation, only its `sent` observations' own participants;
contract section 5.6). The rule version stays `mail_status_v1`, but the self fingerprint hashes
the self rule's name. The stored rows carry the v2 fingerprint, and so does the state row until
something refreshes it:

- **Until the first state refresh**, the reads still answer `ready` over the v2-derived rows:
  the rows match the state row's (v2) fingerprint. A refresh is any poll, sweep, ingest,
  override or `restatus`; each one stores the v3 fingerprint in the state row.
- **After it**, every row not yet recomputed is stale: the reads answer `partial_stale` with
  the stale count, and each poll's sweep recomputes up to 2,000 keys.

Do not wait for the sweep:

1. `restatus --dry-run`: `keys_checked` is every due key only up to the restatus limit
   (20,000 by default; `--limit` changes it); `keys_deferred` counts the rest.
2. `restatus` until `keys_checked` is `0`; each run recomputes at most the limit and reports
   the rest as `keys_deferred`.
   `self_changed` is `1` on the run that refreshes the state row, so the first run reports `1`
   only when no poll, sweep, ingest or override refreshed it first (otherwise `0`).
   `full_pass_recorded` is `0` (the `mail_status_v1` full pass already stands); the reads
   answer `ready` again once no row is stale.
   Expect the conversations of a colleague the owner sent on behalf of to move (their own mail
   stops being owner-authored).
3. `restatus --verify` (section 16.2): `verify_mismatches` `0`, `complete` `true`.

`meetings.context.read` needs no step: it reads the self set at request time, so the colleague
stops being labelled `is_self` at once.

## 17. Mail status overrides (WP-MS3)

The revision `e8c38d87a8c4` adds the owner's status overrides (contract sections 0.9, 5.7 and
16; ADR-022 decision 15a): the append-only `communication_status_override_events`, the override
projection columns on both status tables and the audit vocabulary (330 capabilities, 75
purposes). The two writes `communications.status.set_override` and
`communications.status.clear_override` are served only with `MY_PA_COMMUNICATIONS_ENABLED` on;
there is no switch of their own. A write appends at most one event and recomputes the target's
conversation in the same transaction; it never touches the evidence tables.

### 17.1 Activation (operator-gated; WP-MS4)

1. Back up, then migrate to `e8c38d87a8c4` (after `4c1d7e0b9a52`). The revision rewrites no
   existing row: the three new columns are nullable or default `false`, and an override-free
   row's inputs digest is unchanged, so `restatus --verify` stays `0` across the upgrade.
2. `restatus --verify` (section 16.2): `verify_mismatches` `0`, `complete` `true`.
3. **The three remote write gates.** The two writes are remote writes (their purpose
   `communications_status_authoring` is a remote write purpose), so a client is offered them
   only when all three gates are open for it, beside its two grants
   ([`remote-mcp-cloudflare.md`](remote-mcp-cloudflare.md), the switch matrix):
   - the process gate `MY_PA_REMOTE_WRITES_ENABLED=true` on the remote MCP service;
   - the durable global gate, `python apps/cli/remote_mcp.py control --remote-enabled
     --writes-enabled`;
   - the per-client gate, `python apps/cli/remote_mcp.py set-client-writes --oauth-client-id
     "$CLIENT" --writes-enabled`.

   This step opens none of them; step 5 opens Grok's per-client gate. Each gate is the
   operator's, and each widens every active write grant of the client it opens (see the switch
   matrix).
4. **The v22 profile for each of ChatLLM, ChatGPT and Grok (grant parity).** Run with
   `MY_PA_COMMUNICATIONS_ENABLED=true` in the CLI environment (the planner reads the plane
   from it; with it unset v22 desires exactly v21 and the plan adds nothing). For each client,
   `profile-diff` must report `"healthy": true` before the plan and again after the apply;
   stop on anything else. With the switch on, the plan adds exactly the two writes, as write
   grants under `communications_status_authoring`, beside the four reads under
   `communications_read`, and removes nothing.

   ChatLLM:

   ```sh
   CLIENT="$CHATLLM_OAUTH_CLIENT_ID"
   python apps/cli/remote_mcp.py profile-diff --oauth-client-id "$CLIENT" --scope my-pa.read \
       --resource "$OAUTH_AUDIENCE" --profile-version chatllm-data-v22   # healthy: true
   python apps/cli/remote_mcp.py profile-plan --oauth-client-id "$CLIENT" --scope my-pa.read \
       --resource "$OAUTH_AUDIENCE" --profile-version chatllm-data-v22
   python apps/cli/remote_mcp.py profile-apply --oauth-client-id "$CLIENT" --scope my-pa.read \
       --resource "$OAUTH_AUDIENCE" --profile-version chatllm-data-v22 --apply
   python apps/cli/remote_mcp.py profile-diff --oauth-client-id "$CLIENT" --scope my-pa.read \
       --resource "$OAUTH_AUDIENCE" --profile-version chatllm-data-v22   # healthy: true
   ```

   ChatGPT:

   ```sh
   CLIENT="$CHATGPT_OAUTH_CLIENT_ID"
   python apps/cli/remote_mcp.py profile-diff --oauth-client-id "$CLIENT" --scope my-pa.read \
       --resource "$OAUTH_AUDIENCE" --profile-version chatllm-data-v22   # healthy: true
   python apps/cli/remote_mcp.py profile-plan --oauth-client-id "$CLIENT" --scope my-pa.read \
       --resource "$OAUTH_AUDIENCE" --profile-version chatllm-data-v22
   python apps/cli/remote_mcp.py profile-apply --oauth-client-id "$CLIENT" --scope my-pa.read \
       --resource "$OAUTH_AUDIENCE" --profile-version chatllm-data-v22 --apply
   python apps/cli/remote_mcp.py profile-diff --oauth-client-id "$CLIENT" --scope my-pa.read \
       --resource "$OAUTH_AUDIENCE" --profile-version chatllm-data-v22   # healthy: true
   ```

   Grok:

   ```sh
   CLIENT="$GROK_OAUTH_CLIENT_ID"
   python apps/cli/remote_mcp.py profile-diff --oauth-client-id "$CLIENT" --scope my-pa.read \
       --resource "$OAUTH_AUDIENCE" --profile-version chatllm-data-v22   # healthy: true
   python apps/cli/remote_mcp.py profile-plan --oauth-client-id "$CLIENT" --scope my-pa.read \
       --resource "$OAUTH_AUDIENCE" --profile-version chatllm-data-v22
   python apps/cli/remote_mcp.py profile-apply --oauth-client-id "$CLIENT" --scope my-pa.read \
       --resource "$OAUTH_AUDIENCE" --profile-version chatllm-data-v22 --apply
   python apps/cli/remote_mcp.py profile-diff --oauth-client-id "$CLIENT" --scope my-pa.read \
       --resource "$OAUTH_AUDIENCE" --profile-version chatllm-data-v22   # healthy: true
   ```

5. **Enable Grok's writes (operator decision: on at activation).** In this order:
   1. Run the read-only recon of [`remote-mcp-cloudflare.md`](remote-mcp-cloudflare.md)
      (read-only recon before any environment change or write gate opens), with Grok as a
      third named client beside ChatLLM and ChatGPT. Record Grok's `writes_enabled` flag and
      every active write grant it holds. Stop, and open nothing, if Grok holds an active write
      grant that ChatLLM and ChatGPT do not also hold (grant parity), or an active grant on a
      withheld name.
   2. Open Grok's per-client gate:

      ```sh
      python apps/cli/remote_mcp.py set-client-writes --oauth-client-id "$GROK_OAUTH_CLIENT_ID" \
          --writes-enabled
      ```

   3. For each of ChatLLM, ChatGPT and Grok, reconnect the client so it reloads its
      publication, then check that publication (the façade `my_pa.describe` or the canonical
      `tools/list`, per the client's allowlist membership) lists both
      `communications.status.set_override` and `communications.status.clear_override`. Stop on
      any client that lists neither or only one.

   Opening Grok's per-client gate also publishes every other active write grant Grok holds
   (its parity write grants with ChatLLM and ChatGPT, see the switch matrix), which the
   operator has accepted.

### 17.2 Operations

- **Who set what.** Counts only, never a reason:

  ```sql
  SELECT target_kind, action, status, count(*)
    FROM knowledge.communication_status_override_events GROUP BY 1, 2, 3 ORDER BY 1, 2, 3;
  SELECT count(*) FILTER (WHERE active_override_event_id IS NOT NULL),
         count(*) FILTER (WHERE newer_activity_since_override)
    FROM knowledge.communication_status_conversations;
  ```

  Each event carries the invocation's `correlation_id`, which joins its `audit_events` row
  (capability, purpose, outcome). The event cannot say which client wrote it: every remote
  client is the operator Principal. Its stored `idempotency_key` is a digest, not the key the
  caller sent.
- **Outcomes.** `set`, `unchanged` (no event), `cleared`, `not_set` (no event), `replayed`;
  `conflict` / `idempotency_key` (the key named another request against the same tip) and
  `conflict` / `override` (a concurrent writer won the chain, or the write waited 5 s for the
  status writer lock; retry).
- **Idempotency is bound to the chain tip** (contract section 0.9, deviation 16). The key a
  write stores is the caller's key bound to the target's current tip. So:
  - a retry after the write succeeded answers `unchanged` (a set) or `not_set` (a clear),
    truthfully, and writes nothing;
  - after any other write to the target, the same request is a new one: re-setting the same
    status with the same reason after a clear applies, and so do `X`, `Y`, `X` and a second
    clear with the same reason;
  - a concurrent duplicate of a write against the same tip replays it;
  - reusing one explicit key against another tip is a new request, not a key conflict.

  A remote client never sends a key: the server stamps one from the payload and the client,
  so another client's identical set reaches `unchanged` while the first's override is active.
- **Lock waits.** The write takes the Principal's status writer lock first and waits at most
  5 s; an ingest snapshot, a rederive group or a restatus or verify batch holds it for one
  transaction. A `conflict` / `override` during a long backfill is expected and retryable. The
  reads take no lock.
- **Undo.** An override is undone by `clear_override`, never by a database edit: the events
  refuse UPDATE, DELETE and TRUNCATE.
- **Verify.** `restatus --verify` covers the override columns; a status row whose stored override
  is not its target's active one is due and `restatus` restores it.

### 17.3 Rollback

- **Withhold, keep the data.** Turning `MY_PA_COMMUNICATIONS_ENABLED` off withholds the two
  writes with the reads (`unsupported`). Revoking the two grants per client (or applying v21)
  withdraws them from that client only. Existing overrides keep deciding the projection.
- **Remove the overrides' effect.** Clear each active override with `clear_override`; the
  projection returns to the rule.
- **Downgrade.** `e8c38d87a8c4`'s downgrade refuses (`restrict_violation`) while any override
  event exists, any status row names one, or any audit event names either capability or the
  purpose; it deletes nothing. Downgrading is therefore only possible before the first override
  write; after one, roll forward.
