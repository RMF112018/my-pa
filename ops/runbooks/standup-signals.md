# Standup signals: list snapshots (WP-SUS-1)

**UNEXECUTED / OPERATOR-GATED.** Nothing here has been run against the canonical
database or the NAS. Applying migration `361d8c179150` and turning the step on are
operator steps; this document authorizes neither.

## 1. What it does

The client exports the standup tracking list as a CSV into the standup's meeting
folder of the files workspace, for example
`My PA/Meetings/20261204-TBR Standup/tbr-standup-tracking-20261204.csv`. With the
step on, every interval the `cycles` plane:

1. lists the dated folders (`YYYYMMDD-<title>`) under
   `MY_PA_STANDUP_SNAPSHOTS_PREFIX` dated within
   `MY_PA_STANDUP_SNAPSHOTS_LOOKBACK_DAYS` (`0`: all of them);
2. for each export file (section 1.1): checks its size first (over 4 MiB is
   `too_large`, never hashed), waits while it was modified within
   `MY_PA_STANDUP_SNAPSHOTS_SETTLE_SECONDS` (`not_settled`, read next pass), then
   takes its SHA-256 from the workspace store; a digest already held is skipped
   (ingest is idempotent by digest, so a copy of the same bytes is no new snapshot);
3. reads a new one, parses it (tolerant: BOM, CRLF, a `sep=,` hint line, quoted
   line breaks, unknown or missing columns, unknown statuses, bad dates and
   duplicate item keys are warnings, never failures) and writes one immutable
   snapshot (`standup_list_snapshots`) with its rows (`standup_items`). An
   unusable export -- empty, cut off inside a quoted cell or otherwise malformed,
   no `ItemKey` column, or no item -- is not recorded (`skipped_unusable`) and is
   looked at again each pass;
4. links the snapshot to a Meeting when it can: the Meeting whose current
   transcript was attached from the same folder (`transcript_folder`), else the
   transcript backfill's date-and-title matcher (`folder_match`), else none.

A list's current snapshot is its newest with at least one item, by the date in the
file name (else the folder's), then the file's modification time. One
`standup_snapshots.run` line per pass carries counts only (`ingested`, `known`,
`items`, `parse_warnings`, `meeting_linked`, `not_settled`, `skipped_unusable`,
...). One bad file never blocks the others: a workspace failure on it is
`read_failed`, a database failure `lookup_failed` or `write_failed`, and the pass
goes on. No database error text is ever logged or printed (it can quote a cell).

### 1.1 The naming contract

* **Where:** a file directly inside a dated meeting folder
  `<prefix>/<YYYYMMDD>-<title>/` (an undated folder is not read).
* **Name:** ends in `.csv` (any case) and contains `standup` -- or `stand-up`,
  `stand_up`, `stand up` -- before `tracking`, case ignored. Examples:
  `tbr-standup-tracking-20261204.csv`, `TBR Stand-Up Tracking 2026-12-04 (1).csv`.
* **List name:** the file name without `.csv`, without a trailing copy marker
  (` (1)`, `(2)`), without a trailing date (`YYYYMMDD` or `YYYY-MM-DD`, with an
  optional `-`, `_` or space before it), lower-cased, every run of characters
  outside `[a-z0-9._-]` made one `-`, at most 64 characters. So
  `tbr-standup-tracking-20261204 (1).csv` is list `tbr-standup-tracking` dated
  2026-12-04: a copy is the same list, and the same bytes the same snapshot.
* **As-of date:** the date in the name, else the folder's date.

**Index.** The items of each list's current snapshot are indexed by the vector
index sweep (`MY_PA_LOCAL_MODEL_ENABLED`) as source kind `standup_item` (title,
latest update, blocker), keyed `<list_name>:<item_key>`. An item that is unchanged
in a newer export keeps its vectors; items of superseded exports are removed by
the sweep. The kind is **not searchable** until WP-SUS-2 grants a read capability
(see [`local-model-index.md`](local-model-index.md) section 7.1).

Nothing is written to the SharePoint list; the client stays its only writer.

## 2. Settings

| Env | Default | Meaning |
| --- | --- | --- |
| `MY_PA_STANDUP_SNAPSHOTS_ENABLED` | `false` | the switch |
| `MY_PA_STANDUP_SNAPSHOTS_WORKSPACE_ID` | `mcp` | the files workspace; must be configured when on |
| `MY_PA_STANDUP_SNAPSHOTS_PREFIX` | `My PA/Meetings` | the folder of the dated meeting folders |
| `MY_PA_STANDUP_SNAPSHOTS_INTERVAL_SECONDS` | `900` | how often the step runs |
| `MY_PA_STANDUP_SNAPSHOTS_LOOKBACK_DAYS` | `45` | folders read; `0` is every dated folder |
| `MY_PA_STANDUP_SNAPSHOTS_MAX_NEW` | `20` | snapshots written per pass |
| `MY_PA_STANDUP_SNAPSHOTS_SETTLE_SECONDS` | `120` | a file modified more recently waits for a later pass |

## 3. Enable

1. Back up, then apply migration `361d8c179150` (revises `52622d5f6336`).
2. Set `MY_PA_STANDUP_SNAPSHOTS_ENABLED=true` on the cycle scheduler (the files
   workspace is already mounted there for the communications poll) and recreate it.
3. Optional one-off backfill: `MY_PA_STANDUP_SNAPSHOTS_LOOKBACK_DAYS=0`, then
   `PYTHONPATH=src python -m my_pa.bootstrap.standup_snapshots run` (repeat until
   the counts show no `budget_reached`). Folders are visited in name order, so a
   backfill bounded by `MY_PA_STANDUP_SNAPSHOTS_MAX_NEW` ingests the **oldest
   first**; until it finishes, a list's current snapshot may be an older export.
   The CLI prints counts only; any failure is `{"refused": "run_failed"}`.
4. Check: `python -m my_pa.bootstrap.standup_snapshots lists`, and
   `python -m my_pa.bootstrap.standup_snapshots diff tbr-standup-tracking`
   (counts and item keys only).

## 4. Eval harness

`scripts/standup_snapshot_diff.py EARLIER.csv LATER.csv [--keys]` parses two exports
offline and prints the diff (rows, statuses, warning codes, change kinds; item
keys with `--keys`). It is the ground truth for the WP-SUS-2 replay quality gate
(11/16 -> 12/4). Keep real exports outside the repository.

## 5. Rollback

* Step: set `MY_PA_STANDUP_SNAPSHOTS_ENABLED=false` and recreate the scheduler.
  Snapshots stay; the index keeps the current items until the kind is removed.
* Schema: `alembic downgrade 52622d5f6336` refuses (`restrict_violation`) while any
  snapshot exists, deleting nothing: a snapshot may be the only copy of what the
  list said that day. With none, it deletes the index's `standup_item` rows,
  restores the previous source-kind CHECK and drops both tables.
