# Standup signals: list snapshots (WP-SUS-1) and update packs (WP-SUS-2)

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

## 6. Update packs (WP-SUS-2): what they do

With `MY_PA_STANDUP_SIGNALS_ENABLED=true`, the `cycles` plane follows each vector
index pass (same lock, same interval) with one bounded standup signal pass
(`application.standup_signals`). For each standup (a Meeting of the standup series,
or one a list snapshot was linked to) started within the lookback, with a list
snapshot and a current transcript or a notebook transcription, it opens one run per
idempotency key (Meeting, snapshot, transcript version, notebook digest, rule,
prompt and model versions, and a digest of the match threshold, mail score, mail
bound and project map) and works through units: one per live list item, one for
the notebook's unmatched rows, one per team member who speaks.

A run is opened only over a ready index: the Meeting's current transcript has
chunks under the embedding model and every live item with text has vectors. Until
then the standup is `skipped_not_indexed` and the next pass looks again, so a
half-built index never drafts a false `unaddressed`. A notebook folder or file that
is absent is no notebook; one that could not be listed or read (workspace
unavailable, I/O error, digest mismatch) skips the standup for that pass
(`notebook_read_failed`) rather than reading it without its notebook. A standup that
fails for any other reason is counted (`standup_failed`) and the pass goes on.

Per item, cheapest first:

1. **Notebook** (deterministic): `<prefix>/<YYYYMMDD or YYYY-MM-DD>/*standup*.transcription.md`
   read through the files workspace store (digest-checked). A row's item key gives
   DONE/BLOCKED/CANCEL (`notebook_confirmed`); a keyless row matches an item by title
   (`_MATCH_THRESHOLD`, the writer's own items first) only when number tokens agree
   (`Unit 401` is never `Unit 402`), the shorter title's words line up in the longer
   (`Pool permit` is never `Pool heater permit`) and the best candidate leads the
   runner-up by 0.1; such a match is a judgement (`notebook_title_match`, ranked
   with `judge_medium`), and a row matching two items about equally is neither
   (`notebook_rows_ambiguous`). The parser reads `## Page N — Member`, `## Page N:
   Member`, `## Page N of M — Member`, `## Page N (Member)`, `# Page N — Member` and
   `(continued)` pages, flag values with trailing words (`yes (faint)`) and rows
   wrapped over up to three lines; a row-like line it still cannot read is counted
   (`notebook_rows_unparsed`). `standup_notebook_v2` also reads the person-page layout
   (`## Member — page N`, rows `- 02 · \`KEY\` · title · **DONE ✓**`, `**BLOCKED**`,
   `**CANCEL**`, `[?]` for an uncertain reading, indented sub-bullets continuing a row,
   keyless rows `- 01: text` as Notes rows): the printed title is context and only the
   handwriting after it becomes ink. A notebook that yields no row at all is counted
   (`notebook_no_rows`), never silently ignored: check the layout when it appears.
   A parser version change is a new run key, so the next pass redrafts every standup
   in the lookback. A handwritten row in a Notes section becomes a new
   item only when it reads as an action (first word, after any project code, an
   imperative such as call, send, follow, order, review, submit, or a TODO/Action
   marker); other notes are counted (`notes_rows_skipped`).
2. **Transcript**: the item's stored vectors against the transcript's chunks, kept to
   the member's speaker span when the transcript names the member (speaker labels or
   a person heading, matched name token by name token: `Jo` is never `John`); when
   the owner has no turns of their own (or speakers are anonymous) the whole
   transcript's nearest chunks are used. Top 3, digest-checked; judge `standup_item_judge`
   (`sus-judge-v1`, `MY_PA_LOCAL_MODEL_JUDGE_MODEL`, think as configured). A quote
   range outside the segments shown is dropped and counted (`unknown_range_dropped`).
3. **Mail**: messages linked to the item's Projects (the WP-LMR-3 linkage) since the
   previous snapshot, nearest by vector above `_MAIL_MIN_SCORE`; judge
   `standup_item_mail_judge` (`sus-mail-v1`).
4. **Prior** (cite only): the previous export's Latest Update, the nearest earlier
   meeting note or transcript chunk of the 30 days before the standup.

The index is read in one batch per standup (items' vectors, their ranking of the
transcript's chunks, of the linked mail and of the earlier notes), never per item.

It writes `item_update` (suggested status, `MM/DD: ` update, blocker, confidence),
`project_suggestion` (an item whose Project is `TBD`), `new_item` (a whole row,
due = meeting date + 7) and `unaddressed`. It writes nothing to the list: a person
applies or dismisses each signal through `standup_signals.review`, and a decision
is permanent for its Meeting, item and kind. Transcript, notebook and mail text
never enter a log line; the pass logs one `standup_signals.run` line of counts.

## 7. Update packs: settings and enable

| Setting | Default | Meaning |
| --- | --- | --- |
| `MY_PA_STANDUP_SIGNALS_ENABLED` | `false` | the pass (requires `MY_PA_LOCAL_MODEL_ENABLED`) |
| `MY_PA_STANDUP_SIGNALS_MAX_ITEMS` | `40` | list items one pass reads |
| `MY_PA_STANDUP_SIGNALS_MAX_SECONDS` | `240` | wall time one pass may run |
| `MY_PA_STANDUP_SIGNALS_LOOKBACK_DAYS` | `14` | standups started within this many days |
| `MY_PA_STANDUP_SIGNALS_SERIES_ID` | empty | the standup series; empty: `MY_PA_MEETING_NOTEBOOKS_STANDUP_SERIES_ID` |
| `MY_PA_STANDUP_SIGNALS_WORKSPACE_ID` | `mcp` | files workspace of the notebook transcriptions |
| `MY_PA_STANDUP_SIGNALS_NOTEBOOK_PREFIX` | `My PA/Notebooks/Annotated` | folder of the dated notebook folders |
| `MY_PA_STANDUP_SIGNALS_MATCH_THRESHOLD` | `0.6` | title similarity for a keyless notebook row |
| `MY_PA_STANDUP_SIGNALS_MAIL_MIN_SCORE` | `0.40` | least cosine for a message to be judged |
| `MY_PA_STANDUP_SIGNALS_MAX_MAIL_PER_ITEM` | `1` | messages judged per item (`0`: no mail layer) |
| `MY_PA_STANDUP_SIGNALS_PROJECT_MAP` | `Residences=TBRR\|residences;Fitness=TBRF\|fitness;Golf Maintenance=TBRG\|golf` | list Project labels and their codes/words |

**Verify the project map before enabling.** The default labels and codes (including
`Golf Maintenance=TBRG|golf`) are the operator's current understanding of the list's
Project column, not something the pass can check: a label must be written exactly as
the list's Project column writes it, and its words must appear in the my-pa Project
names its mail is linked to (`_label_projects`). Compare the map against the live
Project names and a recent export, and set `MY_PA_STANDUP_SIGNALS_PROJECT_MAP` when
they differ; a changed map is a new run key, so the next pass redrafts.

Enable:

1. Back up, then apply migration `cbec1fa7014e` (revises `361d8c179150`).
2. Grant the `standup_signals.*` names to the clients under the next profile (see the
   ChatLLM profile notes); `standup_signals.pack` also makes `standup_item`
   searchable in `knowledge.semantic_search` for a client that holds it.
3. Set `MY_PA_STANDUP_SIGNALS_ENABLED=true` (with the local model on) on the cycle
   scheduler and recreate it.
4. One-off pass and check: `PYTHONPATH=src python -m my_pa.bootstrap.standup_signals run`
   (counts only; any failure is `{"refused": "run_failed"}`).

## 8. Update packs: throughput

One item costs up to two judge calls (transcript, mail) plus one per speaking member
for new items. At ~3-6 s a call on the owner's machine, the default 40 items in
240 s covers a typical 30-item standup in one or two passes; a pass that runs out
of items or time counts `budget_exhausted` and the next pass resumes the open run
at the next unit (progress is stored per unit). The model asleep is
`skipped_unavailable` (nothing is marked); a judge call that fails while a fresh
probe still answers, or an answer that does not parse, is retried by the next pass
up to 3 attempts per unit, after which the unit is finished on the evidence it has
(`judge_gave_up`): a transcript judgement survives a mail judge that gave up, and an
item with no other evidence gets no signal at all (a judge that gave up is never read
as `unaddressed`). A complete run is never redone until one of its inputs, versions
or settings changes (`standups_current`). While a newer run is in flight the pack
keeps serving the Meeting's last complete run; the newer run replaces it (and its
undecided signals) only when it completes.

## 9. Update packs: the pack contract

`standup_signals.pack` (`meeting_id` default `latest`; filters `team_member`,
`project`; `cursor`, `limit` <= 200) answers one page of at most 20 KB: a header
(`meeting`, `snapshot`, `run`, `counts`), then `items` (list order), `new_items` and
`unaddressed`; follow `next_cursor`. Unchanged items are omitted. `team_member`
matches a first name alone or the full name, token by token. The cursor is bound to
the run and keyed by a stable sort key (section, list row, subject), so reviewing a
page before fetching the next skips nothing; a cursor from a run that is no longer
served (a newer run completed in between) answers `conflict`: page again from the
start. A Meeting with no run answers only its `meeting_id`. A synthetic example:

```json
{
  "meeting": {"meeting_id": "mtg_00000000example1", "title": "Synthetic Standup", "date": "2030-01-10"},
  "snapshot": {"snapshot_id": "stls_00000000example1", "list_name": "synthetic-standup-tracking", "as_of_date": "2030-01-10"},
  "run": {"run_id": "stsr_00000000example1", "complete": true, "items_total": 4, "items_read": 4,
          "prompt_version": "sus-judge-v1", "judge_model": "judge:example"},
  "counts": {"items": 2, "new_items": 1, "unaddressed": 1},
  "items": [
    {"item_key": "K-1",
     "current": {"title": "Pump room ATP", "team_member": "Jo Sample", "project": "North",
                 "status": "Open", "due_date": null},
     "member_entity": null,
     "name_checks": [{"kind": "member_unresolved", "text": "Jo Sample",
                      "suggestion": {"entity_id": "ent_00000000example1", "display_name": "Jo Sampel"}}],
     "signal_id": "stsg_00000000example1", "version": 1,
     "suggested_status": "pending_completion_review",
     "draft_update": "01/10: ATP sent to the owner", "blocker": null,
     "confidence": "judge_high",
     "evidence": [
       {"kind": "transcript_span", "ref": "mtr_00000000example1",
        "locator": {"start_seconds": 20, "end_seconds": 40, "range": "00:20\u201300:40"},
        "excerpt": "[00:00:20] Jo Sample: The pump room ATP went to the owner yesterday."},
       {"kind": "prior_update", "ref": "stls_00000000example0",
        "locator": {"as_of_date": "2030-01-03"}, "excerpt": "01/03: drafting"}]},
    {"item_key": "K-2",
     "current": {"title": "Fence permit", "team_member": "Avery Example", "project": "TBD",
                 "status": "Open", "due_date": null},
     "member_entity": {"entity_id": "ent_00000000example2", "display_name": "Avery Example"},
     "name_checks": [{"kind": "name_near_match", "text": "Fence",
                      "suggestion": {"entity_id": "ent_00000000example3", "display_name": "Fencer"}}],
     "signal_id": "stsg_00000000example2", "version": 1, "suggested_status": null,
     "draft_update": "01/10: ALPHA: Fence permit to city", "blocker": null,
     "confidence": "notebook_title_match",
     "evidence": [{"kind": "notebook_row", "ref": "synthetic-standup.transcription.md",
                   "locator": {"row": "p1/daily_objectives/02", "flags": [], "confidence": "high"},
                   "excerpt": "ALPHA: Fence permit to city"}],
     "project_suggestion": {"signal_id": "stsg_00000000example3", "version": 1,
                            "project": "North", "confidence": "notebook_title_match",
                            "evidence": [{"kind": "notebook_row",
                                          "ref": "synthetic-standup.transcription.md"}]}}
  ],
  "new_items": [
    {"signal_id": "stsg_00000000example4", "version": 1, "confidence": "notebook_confirmed",
     "draft_row": {"title": "Call the glazier about the mockup", "team_member": "Avery Example",
                   "project": null, "status": "Open", "latest_update": null,
                   "raised_date": "2030-01-10", "due_date": "2030-01-17",
                   "source": "My PA standup notebook 2030-01-10 | mtg_00000000example1 | notebook p1/daily_objectives/03"},
     "evidence": []}
  ],
  "unaddressed": [
    {"item_key": "K-5", "team_member": "Jo Sample", "signal_id": "stsg_00000000example5", "version": 1,
     "member_entity": null, "name_checks": [{"kind": "member_unresolved", "text": "Jo Sample", "suggestion": null}]}
  ],
  "next_cursor": null
}
```

### 9.1 Member and name checks (WP-ELR-2b)

Each `items` and `unaddressed` entry carries two derived, read-time fields
(`domain.search.entity_name_checks`; no model, no migration, no new capability or
profile; nothing is stored or applied):

* `member_entity`: `{entity_id, display_name}` of the one active person whose
  display, canonical or typed name or alias is exactly the team member (NFKC,
  case-folded, whitespace collapsed; two words or more), the entity link layer's
  member rule. Ambiguous (two persons) or none: `null`.
* `name_checks`: at most 3 hints, `{kind, text, suggestion}`, member hint first:
  * `member_ambiguous`: the member is exactly the name or alias of two or more
    active persons; `suggestion` is always `null` (no near match is tried);
  * `member_unresolved`: the member names no active person exactly;
    `suggestion` is the one person within the near-match bound below, else `null`;
  * a member that is a placeholder (`TBD`, `TBA`, `N/A`, `None`, `Unknown`,
    `Unassigned`, `Team`, `All`, `Everyone`) or a single word (`Avery`) is treated
    as not written: `member_entity` is `null` and no member hint is given. A first
    name alone is the list's convention, not a misspelling, and the member rule
    never resolves one (it could name several people), so it is left unresolved
    rather than guessed;
  * `name_near_match`: a word sequence of the title, latest update or blocker within
    optimal-string-alignment distance 1 (2 for a key of 9 characters or more) of
    exactly one entity's name or alias, and not exactly any entity's name.
    Guards: same first letter; every word capitalised; a person key needs two words,
    a one-word organization six characters; no match across clause punctuation
    (the mention rule's tokens); a tie between two entities gives no hint. The
    link pass's exclusions apply: `MY_PA_ENTITY_LINKS_MENTION_EXCLUDE` ids and
    crowded organizations (`MY_PA_ENTITY_LINKS_CROWDED_ORGANIZATION_PERSONS`) are
    never suggested by `name_near_match`. Set those two on the gateway (the service
    serving `standup_signals.pack`) as on the cycle scheduler, or the pack uses the
    defaults (no ids, threshold 2).

**Entity read grant (deliberate).** The two fields disclose entity ids and display
names, which no other part of the pack does (it shows the list's own text only, and
no sibling `standup_signals.*` read returns an entity id, so there is no precedent
to follow),
and `standup_signals.pack`'s purpose (`standup_signals_read`) does not cover the
entity directory. So they are filled only for a caller who may also read entities:
a local caller, or a remote client holding `entities.get` or
`knowledge.entity_links.read` (purpose `entity_read`; the latter is always composed
in `chatllm-data-v34`, so a v34 client gets the fields). Any other caller gets `member_entity: null`
and `name_checks: []`, and the directory is not read. No capability or profile was
added.

**New-item drafts carry no checks (deliberate).** A `new_items` draft is the
model's proposal for a row nobody has written yet: a spelling hint there would
check the draft rather than the list, and the person rewrites the draft when adding
the row. Only rows already in the list (`items`, `unaddressed`) are checked.

The directory is read once per pack call (the same rows the link pass reads, in the
caller's Principal partition) and nothing is cached across calls, so a directory
edit shows on the next read. The checks are computed only for the entries of the
page being answered, not for every item of the run. A hint is a prompt to check the spelling in the list
or in the directory, never a correction: the person writes the list. Known noise: a
capitalised word one letter from a one-word organization name (six characters or
more) at the start of a title. The fields are additive; the request schema and its
v1 digest are unchanged.

Review with `standup_signals.review` (`reviews`: up to 100 of `signal_id`,
`decision` `apply`|`dismiss`, `expected_version`). Each answer is one outcome:
`applied`, `dismissed`, `unchanged`, `already_decided`, `stale` or `not_found`.
`standup_signals.list` returns stored signals in full (default state `new`).

Quality: `python -m my_pa.bootstrap.standup_signals export MEETING_ID > /outside/the/repo/signals.json`
(every signal of the served run, in every review state),
then `scripts/standup_signal_replay.py BEFORE.csv AFTER.csv signals.json` prints
counts and rates only (changed items with a signal, status-hint precision,
unaddressed false rate). Keep exports and signals outside the repository.

## 10. Update packs: rollback

* Step: set `MY_PA_STANDUP_SIGNALS_ENABLED=false` and recreate the scheduler. Signals
  and decisions stay readable; nothing else reads them.
* Capabilities: revoke the three grants (the next profile drops them).
* Schema: `alembic downgrade 361d8c179150` refuses (`restrict_violation`), deleting
  nothing, while any signal is applied or dismissed or any audit event names
  `standup_signals.*` or either standup signal purpose. With none, it drops both tables (runs and
  undecided signals are derived) and restores the previous audit CHECKs.

### 10.1 A run left in `running` (expected, harmless)

A `standup_signal_runs` row can stay in state `running` for good (its progress
counter stopped partway) when a later snapshot superseded the one it was reading:
the run is abandoned, not crashed. The state CHECK admits only `running` and
`complete`, so there is no `superseded` or `abandoned` state to move it to, and
none is needed: such a row is never resumed (runs are keyed by an idempotency
key derived from their snapshot, and a later run keys on the newer one), holds no
lock, and the latest-run reads prefer a `complete` run. Its signals stay readable
under their own run. Nothing needs
cleaning; leave it. To tell whether a run is actually active, look at its
`updated_at` and at the cycle scheduler's standup line, not at the state alone.
