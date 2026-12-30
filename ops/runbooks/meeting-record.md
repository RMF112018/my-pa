# Meeting record: transcript attach, record read and the transcript backfill (PREPLOOP WP1)

**UNEXECUTED / OPERATOR-GATED.** Nothing here has been run against the canonical
database or the NAS. Applying migration `7e4b1c9d2a60`, setting the two settings
below on the serving processes, issuing grants (`chatllm-data-v25`) and running
the backfill with `--apply` are operator steps; this document authorizes none of
them.

## 1. What it is

A Meeting's **record** is its current notes head (the summary of record, written
by the Plaud client through `meetings.update`) plus its current **transcript**,
a versioned text snapshot of the published transcript file. Migration
`7e4b1c9d2a60` (down `b17c9e04a2f6`) adds `knowledge.meeting_transcripts` and
`knowledge.meeting_record_ready_pairs` and the Record Event family
`meeting_record`. The capabilities `meetings.transcript.attach` and
`meetings.record.read`, both in `chatllm-data-v25` as `DATA_REQUIRED` with no
switch:

| Capability | Kind | Purpose |
| --- | --- | --- |
| `meetings.transcript.attach` | write | `meeting_authoring` |
| `meetings.record.read` | read | `meeting_record_read` (its own purpose, ruling Q-1) |

**D2 is unchanged for `meetings.context.read`.** It stays metadata-only and its
output is byte-identical with or without a transcript (AC1.4,
`tests/database/test_meeting_record.py`). `meetings.record.read` is the amended
text path: ruling Q-1 admits note and transcript *text* there, under a purpose
no other capability implies.

## 2. `meetings.transcript.attach`

Arguments:

| Field | Value |
| --- | --- |
| `meeting_id` | one of your Meetings (`mtg_…`) |
| `workspace_path` | the file relative to the Meetings folder, e.g. `20261203-Weekly OAC/transcript.md`; at most 1,024 UTF-8 bytes |
| `sha256` | lowercase hex SHA-256 of the file's bytes |
| `size_bytes` | 1 .. 8,000,000 |
| `format` | `timestamped_md_v1`, `legacy_headed` or `legacy_bare`; must equal the detected format |
| `recording` | optional `{source, source_recording_id, source_version, started_at, duration_ms, language}`; only `source` is required |

There is **no `idempotency_key`** (a caller-supplied one is refused): the attach
is idempotent by content. The server reads `<prefix>/<workspace_path>` once
through the files workspace store, checks size and SHA-256 against the bytes it
read, decodes strict UTF-8, parses, and stores the text as a new current
version (the previous one is kept with `is_current = false`). The file is read
while the Meeting row lock is held; that is accepted because the read is
bounded by the 8,000,000-byte cap and it serializes attaches to one Meeting.

Results: `outcome` `applied` (new version) or `no_op` (these bytes were attached
to this Meeting before; that version's receipt, current or not), with the
transcript metadata (never its text) and `record_state`. Refusals arrive as
`error.code` with `safe_details`; read the two together, because one code
covers several causes. A size or SHA-256 mismatch is `error.code` `conflict`
with `safe_details` `["hash_mismatch"]`; a path that escapes the Meetings
folder is `invalid_request` with `["path_outside_root"]`; an oversize file is
`invalid_request` with `["too_large"]`.


| Code | `safe_details` | Meaning |
| --- | --- | --- |
| `unavailable` | | no transcript folder is configured (section 4) |
| `not_found` | `meeting_id` | unknown or foreign Meeting |
| `not_found` | `workspace_path` | no such file (or a workspace the caller may not see) |
| `invalid_request` | `path_outside_root` | absolute path, `..`, a symbolic link, hard link or special file |
| `conflict` | `hash_mismatch` | size or SHA-256 differ from the bytes read, or the file changed during the read |
| `invalid_request` | `transcript_format` | none of the three formats, or not the declared one |
| `invalid_request` | `too_large` | over 8,000,000 bytes or 2,000,000 characters |
| `invalid_request` | `encoding` | not strict UTF-8, or the text holds U+0000 (PostgreSQL text cannot store it) |
| `invalid_request` | `sha256`, `size_bytes`, `recording`, `workspace_path` | malformed argument |

When the Meeting has a notes head, the attach also emits the record-ready event
(section 5).

## 3. `meetings.record.read`

Arguments: `meeting_ids` (1 to 10, each once; a repeat is refused
`meeting_ids_duplicate`), `transcript_offset` (default 0, at most 2,000,000) and
`transcript_limit` (default 50,000, at most 200,000), both in code points and
applied per Meeting.

Per owned Meeting: `record_state` (`ready`, `notes_only`, `transcript_only`,
`empty`); the current notes head (`text`, version, digest, `recorded_at`); and
the current transcript's metadata (version, format, hash, utterance count, last
offset, recording) with one page of its text and `next_offset` (`null` at the
end). Page a long transcript by calling again with
`transcript_offset = next_offset`. Unknown and foreign ids are both listed in
`not_found`. The response's note and transcript text are omitted from the remote
interaction log, as `files.write_text` text is.

With the optional `known_before` (an ISO-8601 instant with an offset) the notes and the
transcript are the newest versions stored strictly before it, and each Meeting adds
`availability`: its state (`ready`, `notes_only`, `transcript_only`, `after_cutoff`,
`handwriting_pending`, `cancelled`, `not_ended`, `nothing_recorded`), how many later
versions there are and how many notebooks whose newest handwriting is not in the notes, and
who can supply what is missing. Of one path only the newest reading counts. An older path is not
counted beside a newer one whose newest reading is of the same document or has the same ink, nor
once that ink, or a later reading of the same document, is in the notes. Otherwise the paths count
each: also a notebook uploaded again as a new document and then written on, although its first ink
is in both. Then the count can stay too high, never too low. An empty record
never says that a Meeting was not held. A Meeting stores no earlier schedule:
`schedule.as_known` is `false` when its row changed at or after the instant.

## 4. Settings

| Variable | Default | Validation | Secret |
| --- | --- | --- | --- |
| `MY_PA_MEETING_TRANSCRIPTS_WORKSPACE_ID` | empty: the attach answers `unavailable` | `^[a-z][a-z0-9_]{0,63}$`, and must name a configured files workspace (`MY_PA_FILES_WORKSPACES`, or `MY_PA_FILES_WORKSPACE_ID` with a root) or startup fails | no |
| `MY_PA_MEETING_TRANSCRIPTS_PREFIX` | `My PA/Meetings` | a relative files-workspace path (no `..`, no empty component, no control character, not the root) or startup fails | no |

Backward compatible: with both unset nothing changes but the existence of
`meetings.transcript.attach` and `meetings.record.read`; `meetings.record.read` serves notes (and any stored transcript)
either way. Set them on every process that serves `meetings.transcript.attach`
(the gateway and the remote MCP service).

## 5. The record-ready event

A `meeting_record` Record Event is emitted when a Meeting first has both a notes
head and a current transcript (`created`, `changed_fields` `notes`,
`transcript`), and again for each new (notes head, transcript version) pair
(`updated`, the half that advanced), from either the attach or a notes write.
Exactly once per pair: `meeting_record_ready_pairs` is UNIQUE on it (AC1.5).

## 6. The one-time transcript backfill

An operator command, not a capability. It plans from the Meetings folder and the
Plaud client's `state.json`, writes a JSON report, and only with `--apply`
attaches the proposed folders through `meetings.transcript.attach` itself
(the operator CLI transport), so every check in section 2 applies.

It needs no completion marker, and it remains the way to attach old legacy
transcripts published before markers existed: the scheduled retry (section 7)
attaches nothing without a marker by default.

```text
PYTHONPATH=src python -m my_pa.bootstrap.meeting_transcript_backfill \
    --expected-database my_pa --expected-alembic-head 7e4b1c9d2a60 \
    --meetings-dir "<files workspace root>/My PA/Meetings" \
    --plaud-state "<files workspace root>/My PA/Meetings/_Plaud Sync/state.json" \
    --report /path/to/new-report.json [--apply]
```

(`--plaud-state` names wherever the client's `_Plaud Sync/state.json` actually
is; it is optional.)

1. **Dry run first** (the default). It reads the Meetings on a `READ ONLY`
   connection and writes nothing but the report; it builds no application
   service. `--report` must be a new path.
2. **Review the report.** Per folder: `path`, `file`, `sha256`, `size_bytes`,
   `format`, `utterance_count`, `binding_source` (`plaud_state` | `matcher`),
   `match_basis`, `meeting_id`, `status`, `duplicate_of`, `candidates`,
   `recording_origin` and `recording`. `status` is one of `proposed`,
   `ambiguous`, `unmatched`, `duplicate_of`, `format_error`, `meeting_missing`,
   `applied`, `no_op` or `error:<code>` (`no_transcript`, `unsupported_entry`,
   `too_large`, `encoding` (also for text holding U+0000), `folder_name`, or an
   attach refusal code). Totals by
   status, the `state.json` summary (records, committed bindings, skipped
   records by index, committed records whose folder is absent) and
   `target.meetings_dir_matches_workspace`. No transcript text is ever in it.
   Only `proposed` folders are ever attached; `ambiguous` and `unmatched`
   folders list their candidate Meetings for a manual decision and are never
   bound.
3. **Apply.** Re-run with `--apply` and a new `--report`. It refuses unless
   `MY_PA_MEETING_TRANSCRIPTS_WORKSPACE_ID` is set and `--meetings-dir` is
   (after resolving links) that workspace's root joined with the prefix -- the
   root as the composed workspace store holds it (device and inode), so the
   folder the plan read is the folder the attach reads. Each
   result is recorded per folder; exit `3` if any attach answered an error.
4. **Re-running** is safe: an attached folder answers `no_op`.

Binding rules: a `state.json` record with status `COMMITTED` and a
`meeting_id` binds its folder (`My PA/Meetings/` stripped from `path`) after the
Meeting is checked to exist in the operator's partition (`meeting_missing`
otherwise); two such records naming one folder with different Meetings make it
`ambiguous`. Every other `YYYYMMDD-<title>` folder is matched by date (the
Meeting's start, in `America/New_York`) and normalized title (NFKC, casefold, a
repeated leading `MM-DD` of the folder date removed, punctuation and whitespace
collapsed) against the Meeting's title or, for a Meeting in a series, the series
title; a folder `state.json` binds to a series only is matched among that
series' Meetings on that date. Folders whose chosen file (`transcript.md`, else
`transcript.txt`) has the same SHA-256 collapse onto one (`duplicate_of`): the
`state.json`-bound folder, else the `transcript.md` one, else the first by name.
A same-SHA-256 group whose `COMMITTED` records name more than one Meeting does
not collapse: every folder in it is `ambiguous`, with those Meetings as
candidates, and none is bound.
Recording fields come from `state.json` (source `plaud`), else the
`timestamped_md_v1` front matter, else `{"source": "backfill"}`; every field but
`source` may be null.

`state.json` is treated as untrusted: one JSON object, `schema_version` (or
`schema`) `1`, no duplicate keys, no non-finite numbers, at most 8,000,000 bytes
and 50,000 records, `records` a list or an object. Anything else refuses
`state_invalid` with a message naming the rule. The field names the backfill
reads (`status`, `path`, `meeting_id`, `series_id`, `recording_id` /
`source_recording_id` / `file_id` or the record's key, `source_version` /
`version`, `started_at` / `start_time`, `duration_ms`, `language`) were not
measured against the live file; the dry-run report's `state` summary shows how
many records it could use.

Refusal codes (exit `1`, one JSON line, no report): `target_mismatch`,
`report_exists`, `report_dir_unwritable` (the report's directory is missing
or not writable; checked before anything is read), `meetings_dir_missing`, `settings_invalid`,
`principal_unavailable` (`MY_PA_AUTH_MODE=entra`), `transcripts_unconfigured`,
`transcripts_unavailable` (the transcripts workspace store cannot be composed),
`meetings_dir_mismatch`, `state_unreadable`, `state_invalid`,
`database_unreachable`, `database_unavailable`. The command never creates,
moves or modifies any file but the report.

## 7. The scheduled transcript retry (FFX)

A cycles-plane step (`apps/worker.py run --plane cycles`) that attaches
transcripts published after their Meeting was planned, so a missed publication
no longer needs a manual backfill. **Default OFF; UNEXECUTED / OPERATOR-GATED.**

Each pass (every `MY_PA_TRANSCRIPT_RETRY_INTERVAL_SECONDS`, and once at start,
under its own advisory lock) lists `MY_PA_MEETING_TRANSCRIPTS_PREFIX` in the
transcripts workspace starting at the oldest in-window date (names sort by
their bytes, so older dated folders are never listed and cannot crowd the
window out; at most 2,000 names from there), keeps the `YYYYMMDD-` folders
dated within the look-back, newest first, reads at most
`MY_PA_TRANSCRIPT_RETRY_MAX_FOLDERS` transcripts and at most 64 MiB
(`budget_reached` / `byte_budget_reached`; the rest waits for the next pass),
and runs the one-time backfill's planner and apply over them (section 6): the
same matcher, `state.json` bindings, SHA-256 dedupe, ambiguity refusal, and the
same `meetings.transcript.attach` call (audit row, path and digest checks,
lineage, record-ready event) as the local operator Principal. A digest already
attached to its Meeting is `already_attached` and never sent. It writes no file.

**Never a partial file: every publisher writes the marker FIRST.** Every
transcript -- chunked or a small single-shot file alike -- is published with
its completion marker `transcript.complete.json`,
`{"sha256": "<64 lowercase hex>", "bytes": <n>}`, written **before** the
transcript's first byte (the publisher knows the whole digest and size
beforehand). By default (owner decision, 2026-12-16) **nothing is attached
without its marker**. The rules:

- **Marker present:** the file is attached only when its size and SHA-256
  equal the marker's (`marker_mismatch` otherwise; an unreadable or
  wrong-shaped marker is `marker_invalid`). A build that stalls after any chunk
  -- including after its first call, a create that leaves no files history --
  never matches and is never attached, however long it sits. The bytes hashed
  are the bytes sent, and the attach re-checks that digest against the file.
- **No marker, files history:** a file the files plane has a preimage of (it
  was ever replaced or appended to through `files.*`) is `awaiting_marker`
  **for as long as it has no marker** -- a chunked build that skipped the
  marker is caught from its first append. Such a file is attached only by
  writing its marker. (Version retention can purge that history; with the
  default below that changes nothing, because the marker, not the history,
  decides.)
- **No marker, no history** (a single-shot writer: Drive sync or one
  `files.write_text`): **`awaiting_marker` by default**, however old -- the
  retry never attaches it. Write its marker to have it attached.
  `MY_PA_TRANSCRIPT_RETRY_MARKERLESS_ENABLED=true` is an explicit,
  **transition-only** opt-in for a publisher that does not write markers yet:
  such a file is then attached after it has not changed for
  `MY_PA_TRANSCRIPT_RETRY_QUIET_SECONDS` (default 1800, `awaiting_quiet`). The
  opt-in reopens one hole -- a chunking publisher that skipped the marker and
  stopped after its first call (a create, which leaves no history), or one whose
  history retention purged, is indistinguishable from a complete single-shot
  file, and its partial file would be attached after the quiet period -- so
  leave it off once the publisher writes markers.
- **Old unattached legacy files** (published before markers existed) are not
  this step's job: the one-time operator backfill (section 6, dry run, review,
  then `--apply`) still attaches them, with its own reviewed report.

A folder that is not attached (ambiguous, unmatched, an attach refusal, a
mismatch, or `error:unexpected` -- anything raised while handling that one
folder) is retried with a per-folder backoff of one hour doubling to 24 hours,
reset at once when its file changes; the rest of the pass goes on. A settled
folder is not reread while its file is unchanged. That memory is per process; a
restart rereads the window, and the attach's own `(meeting_id, sha256)`
idempotency makes that a no-op.

Each pass logs one line, counts only, no folder, title, path or text:
`{"event": "transcript_retry.run", "counts": {...}}` (on an error outside any
folder, `{"counts": {"run_failed": 1}, "error": "<exception class name>"}`,
never its message; the plane keeps running). A misconfigured transcripts
workspace logs `transcript_retry.disabled` / `workspace_misconfigured` and
disables only this step.

| Variable | Default | Validation |
| --- | --- | --- |
| `MY_PA_TRANSCRIPT_RETRY_ENABLED` | `false` | needs `MY_PA_MEETING_TRANSCRIPTS_WORKSPACE_ID` or startup fails; alone it starts the cycles plane |
| `MY_PA_TRANSCRIPT_RETRY_INTERVAL_SECONDS` | `900` | 60..86400 |
| `MY_PA_TRANSCRIPT_RETRY_LOOKBACK_DAYS` | `14` | 1..90 |
| `MY_PA_TRANSCRIPT_RETRY_MAX_FOLDERS` | `50` | 1..200 transcripts read per pass (and at most 64 MiB) |
| `MY_PA_TRANSCRIPT_RETRY_QUIET_SECONDS` | `1800` | 0..86400 |
| `MY_PA_TRANSCRIPT_RETRY_MARKERLESS_ENABLED` | `false` | default: every transcript needs its marker; `true` is a transition-only opt-in (attach marker-less, history-less files after the quiet period) |
| `MY_PA_TRANSCRIPT_RETRY_PLAUD_STATE` | `_Plaud Sync/state.json` | relative to the prefix; empty to skip; read at most 8,000,000 bytes (the backfill cap), an invalid file is counted and ignored |

The cycles worker needs the same files workspace env as the gateway
(`MY_PA_FILES_WORKSPACE_*`, the transcripts workspace id and prefix) and read
access to the workspace root. No capability, grant, profile or migration.
Rollback: unset the switch and recreate the worker.

**Publisher instruction (Plaud client over remote MCP), marker first, for
EVERY transcript** (a small single-shot file too: steps 1, 2 and one
`files.write_text` of the whole text).

1. Encode the whole transcript as UTF-8 and compute its SHA-256 and byte count.
2. Write `<folder>/transcript.complete.json` with `files.write_text`:
   `{"sha256": "<64 lowercase hex>", "bytes": <n>}`. (Replacing a transcript:
   rewrite the marker first, with `expected_version`, then the file.)
3. Cut the transcript into chunks of at most 120 KiB (122,880 UTF-8 bytes) at
   code-point boundaries. Create `<folder>/transcript.md` with `files.write_text`
   and the first chunk; then for each next chunk call `files.write_text` with
   `append_to_version` set to the previous answer's `entry.version`. A repeat
   of the same call answers `replayed: true` and does not append twice;
   `version_conflict` means reconcile with `files.stat` before going on.
4. Check the result with `files.stat` (`include_sha256`): it must equal the
   marker. Until it does, the retry never attaches the file.

Whole file at most the workspace upload cap and the attach's 8,000,000 bytes.
