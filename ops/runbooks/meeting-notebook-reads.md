# Meeting notebook reads from the reMarkable (WP-RMNT-1, WP-RMNT-2)

**UNEXECUTED / OPERATOR-GATED.** Nothing here has been run against the canonical
database, the NAS or the reMarkable cloud. Applying migration `e3b7a1c95d20`,
granting the `notebooks.transcription.*` names to the clients (`chatllm-data-v33`) and turning the
step on are operator steps; this document authorizes none of them.

**Depends on WP-RMNB** (`meeting-notebooks.md`): the same image (pinned rmapi
v0.0.35), the same egress overlay, the same notebooks overlay (read-write rmapi
credential and files workspace). Nothing new is mounted.

## 1. What it is

After a Meeting, RMF's handwriting on its notebook comes back to my-pa as page
images that a vision-capable client (ChatGPT, Claude) transcribes. my-pa does no
handwriting recognition.

* **Pull** (cycles plane, `MY_PA_NOTEBOOK_READS_ENABLED`). About hourly, for each
  notebook WP-RMNB delivered whose Meeting ended 15 minutes to 7 days ago:
  1. `rmapi stat`. The same document id and `ModifiedClient` as the stored read
     means unchanged: nothing is downloaded.
  2. `rmapi get` downloads the `.rmdoc`. The **ink set** is each page's `.rm`
     sha256 with its page id and position, so a page inserted before an inked
     page, or a reorder, is a new ink set (a read's pages and transcriptions
     are positional). A page added after the last inked page is not: it moves
     no ink, and the stored `page_count` stays that of the rendered version. No `.rm` files:
     nothing is stored (`no_ink`). A delivered notebook never opened on the
     tablet (`.content` with `pages` null, `pageCount` 0, no `.rm`) is
     `notebook_unopened`: as quiet as `no_ink`, retried, and not downloaded
     again until its cloud identity moves. Any other `.content` without a page
     list stays `content_unreadable`. An unchanged ink set (a sync that only moved
     the mtime, or a replaced document with the same pages): the read records
     the new document id and mtime, nothing else.
  3. `rmapi geta` writes the annotations PDF (template plus strokes). Its page
     count must equal the notebook's (`page_count_mismatch` otherwise).
  4. A second `stat`: if the notebook moved during the pull, nothing is stored
     (`changed_during_pull`); the next run tries again.
  5. Only the **ink pages** are rendered: grayscale PNG, long side 1600 px
     (1280 or 1024 if a page would pass 1.5 MB). Each page also keeps the typed
     text of the delivered PDF's page (`typed_text`; titles, Field Notes person
     and item IDs) and its first line (`heading`).
  6. A new read `version` (previous + 1) is stored `pending`; the previous one
     goes `stale`. A copy goes to the files workspace, create-only, at
     `My PA/Notebooks/Annotated/{date}/{notebook}/v{version}/page-NN.png` and
     `{notebook}.annotations.pdf`. A transient NAS failure (`nas_unavailable`,
     `nas_digest_mismatch`, `nas_quota`, `nas_workspace_read_only`) is retried by later runs, least recently tried
     first, so one failing read never holds back the others. Any other refusal
     (for example `nas_exists`: a different file is already at a page path) is
     permanent for that read: it is recorded in `nas_refusal` and the pages are
     not tried again, while its transcriptions are still exported to the same
     folder. To retry after clearing the cause, set `nas_refusal = NULL` on that
     read (operator SQL, one row by `read_id`). A retried page copy writes the
     PNGs only; the annotations PDF is not kept in the database.
* **Transcribe** (clients, `chatllm-data-v33`):
  `notebooks.transcription.pending` lists the pending reads;
  `notebooks.transcription.pages` returns up to 4 ink pages per call, each as an
  **MCP image block** (the text block carries the page metadata with
  `content_base64: null` and `inline_image`); `notebooks.transcription.submit`
  stores one `notebook_transcription_v1` document for the listed `version` and
  `ink_set_sha256`. A newer ink version answers `conflict` for a new document;
  the same document again answers `replayed` (also after the read went stale).
  The replay key leaves out `transcribed_at`. A read keeps at most 20
  transcriptions; past that a new one answers `invalid_request` with detail
  `limit` (not `conflict`, which tells a client to list again). The next run exports it to the version folder as
  `transcription-{id}.json` and `.md`.
* **Bounded.** One run stops after `MY_PA_NOTEBOOK_READS_RUN_BUDGET_S` (60 s),
  least recently checked notebooks first. The first `timeout`, `unreachable`
  or `rate_limited` opens a 5-minute circuit. A per-notebook failure line
  (`notebook_reads.notebook`, and the write steps' `notebook_append.notebook`
  and `notebook_summary.notebook`) carries rmapi's redacted excerpt as
  `detail` (at most 300 characters; tokens, URLs, addresses and the call's own
  paths removed). The step takes the delivery step's lock
  (`MEETING_NOTEBOOKS_LOCK_KEY`): one rmapi process on the credential at a time.
* **Never.** The pull runs no `put`, no `mkdir`, no write to the cloud (the
  writes are section 9's own steps). No PNG or page text in a log line (counts
  and closed codes only).
* **my-pa's own pages.** The Plaud summary pages section 9 inserts in front are
  recorded (`meeting_notebook_writes.summary_page_ids`) and the pull does not
  number them: positions count the user's pages only, so the insert moves no
  inked position and identical ink stays the same read. Ink written ON a
  summary page drops that exclusion for the download (every page is numbered),
  so it is read, never skipped.

The manual `Annotated/{date}/` flat files and `manifest.json` from the
2026-12-04 pilot are left as they are; versioned folders supersede them.

The daily report's notebook is read by the same step: section 10.

## 2. Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `MY_PA_NOTEBOOK_READS_ENABLED` | `false` | The pull step, for the Meetings' notebooks. Needs `MY_PA_MEETING_NOTEBOOKS_RMAPI_CONFIG` (absolute) and a configured `MY_PA_MEETING_NOTEBOOKS_WORKSPACE_ID`. |
| `MY_PA_REPORT_NOTEBOOK_READS_ENABLED` | `false` | The same step, for the daily report's notebooks (section 10). Needs the same two. |
| `MY_PA_NOTEBOOK_READS_INTERVAL_SECONDS` | `3600` | 300..86400. |
| `MY_PA_NOTEBOOK_READS_RUN_BUDGET_S` | `60` | 10..600. |

The rmapi binary, credential, per-call timeout and workspace are the delivery
step's (`meeting-notebooks.md` section 3).

## 3. Migration

`e3b7a1c95d20` (down revision `5c1e7a9d3b42`) creates
`knowledge.meeting_notebook_reads`, `knowledge.meeting_notebook_read_pages`
(PNG bytes, append-only) and `knowledge.meeting_notebook_transcriptions`
(append-only), and restates `audit_events.capability_is_known` with the
`notebooks.transcription.*` names. The downgrade refuses while any read or an audit event naming one of the
names exists.

## 4. Grants

`chatllm-data-v33` = v30 + `notebooks.transcription.pending` and `.pages`
(`meeting_record_read`) and `.submit` (a write, `meeting_authoring`). v31 and
v32 are reserved for WP-ELR-2 and WP-ELR-3. Apply to ChatLLM, ChatGPT, Grok and
Claude alike (grant parity) with the usual `remote_mcp` profile CLI.

## 5. Operator CLI

```text
PYTHONPATH=src python -m my_pa.bootstrap.meeting_notebook_reads pull MEETING_ID \
    --remote-path "/TBR/TBR Standup/<name>" --expected-database NAME
PYTHONPATH=src python -m my_pa.bootstrap.meeting_notebook_reads status
```

`pull` pulls one notebook now, outside the window, for a Meeting of the local
operator; it reaches notebooks not in the delivery ledger (the 2026-12-04 pilot).
It refuses `target_mismatch`, `puller_unconfigured` and `lock_held`. `status`
prints the pending reads (ids, versions, ink pages; no titles).

## 6. Activation order

1. Deploy the release; apply `e3b7a1c95d20`.
2. `pull` one pilot notebook with the CLI; check the version folder on the NAS.
3. Grant `chatllm-data-v33` to the four clients; read and submit one page set.
4. Set `MY_PA_NOTEBOOK_READS_ENABLED=true` on the scheduler and recreate it.

## 7. Rollback

Set `MY_PA_NOTEBOOK_READS_ENABLED=false` and recreate the scheduler: nothing new
is pulled; stored reads stay readable. Removing the grants hides the notebook names.
The migration downgrade refuses once a read exists, by design.

## 8. Known risks

* rmapi's `geta` renders with an unlicensed PDF library that may stamp a
  watermark on pages; the render is for transcription only.
* `geta` must render every tablet page in order; the page-count check fails
  closed when it does not.

## 9. Writing back (WP-RMNT-2)

**UNEXECUTED / OPERATOR-GATED**, like the rest. Applying `b5d9f3a7c218` and
turning either switch on are operator steps. Two `cycles`-plane steps, each
under the notebook lock and `MY_PA_NOTEBOOK_WRITES_RUN_BUDGET_S` (120 s), each
with one counts-only `notebook_append.run` / `notebook_summary.run` line.
Neither ever runs `put --force` (it deletes handwriting).

### 9.1 Transcription append (`MY_PA_NOTEBOOK_APPEND_ENABLED`)

For each `transcribed` read:

1. `stat` and `get`; the ink set is recomputed. Different from the read's: the
   read goes `stale` (`ink_changed`), nothing is uploaded, and the next pull
   makes the new ink `pending`.
2. The base page count comes from this download's PDF. Typed pages an earlier
   append left at the end (the whole footer phrase `NOT HANDWRITING — TYPED BY
   MY PA`, not the bare words) are dropped and replaced, never stacked. Ink on
   any of those pages refuses the append (`failed`,
   `ink_on_transcription_pages`). **The 2026-12-05 pilot's hand-appended pages
   on the 12/04 and 12/07 notebooks carry the same footer, so the first
   product append to those notebooks replaces them** (expected: the product
   pages supersede the pilot's).
3. The newest transcription is drawn as "Transcription" pages (DejaVu; page
   and person, section labels, DONE/BLOCKED/CANCEL, `[?]` kept, footer
   `NOT HANDWRITING — TYPED BY MY PA / TRANSCRIPTION / v{version} / {client}`:
   the marker first, so a long client id is what gets truncated). A page whose
   text lacks the marker is never uploaded (`failed`, `typed_marker_missing`).
   The same pages already at the end: `already_appended`, nothing uploaded.
4. A second `stat` (the notebook must not have moved), then
   `rmapi put --content-only <name>.pdf <folder>`: only the PDF changes; page
   ids and every `.rm` stay, so the ink set does not move.
5. `get` again (never cut short by the run budget): the ink set and the page
   count (base + appended) must match. The read becomes `appended` with
   `appended_first_page`/`_page_count`. A different ink set in which every
   earlier stroke is still present is new ink (`stale`,
   `ink_changed_after_append`); a stroke that is gone blocks the notebook
   `ink_missing_after_append`, fails the read and logs a
   `notebook_append.notice` line. The very same strokes on other pages (the
   upload moved them, not a plain rename) also block,
   `ink_moved_after_append`: the read goes `stale` and the next pull versions
   the new places once, but no re-transcription loop can follow.

### 9.2 Plaud summary insert (`MY_PA_NOTEBOOK_SUMMARY_INSERT_ENABLED`)

For each delivered notebook whose Meeting ended 15 minutes to 7 days ago and has
a Plaud summary **of its own**: the Meeting's newest note version when it has a
`Plaud Summary` heading (a `plaud://` link alone is not a summary), else
`summary.md` beside the Meeting's own current transcript under
`My PA/Meetings/`. Never another Meeting's: a transcript folder (or file) also
attached to another Meeting is refused (`summary_ambiguous`, nothing written).
An unchanged summary is a database read only. A name containing `*`, `?` or
`\` (rmapi's `mv` globs) is blocked `name_unsupported` before any download.

1. `stat`. Modified on the tablet within `MY_PA_NOTEBOOK_SUMMARY_QUIET_MINUTES`
   (60), or an unreadable `ModifiedClient`: `notebook_active`, nothing
   downloaded; the next run looks again. **This compares my-pa's clock with
   the tablet-reported `ModifiedClient`:** a tablet clock running ahead of the
   server delays every insert by that skew (safe direction; a skew beyond a day
   means no insert until it is corrected), and a tablet clock behind shortens
   the quiet period by the same amount. After my-pa's own `put`,
   `ModifiedClient` is the upload time, so a revised summary waits one quiet
   period.
2. `get`. A page 1 already carrying `PLAUD SUMMARY` that my-pa did not insert
   (the 2026-12-05 pilot notebooks) is recorded `external` and never touched.
   Pages recorded as pending by an earlier insert whose outcome was never
   saved (a crash, or a block since cleared) are adopted as the summary when
   they are the notebook's first pages and carry the footer.
3. The `.rmdoc` is rebuilt: new document id, summary pages in front with new
   page ids, every `redir` shifted, every `.rm` and every `<doc>.<suffix>/`
   member (highlights, thumbnails) copied. A revised summary replaces the
   pages recorded for the previous one. Refused, and the notebook blocked (the
   next run would only repeat it): ink on a summary page being replaced
   (`summary_pages_inked`), a member the rebuild does not know
   (`member_unknown`), a `.content` that leaves a PDF page out
   (`content_incomplete`; except when the pages left out are exactly the
   trailing typed transcription block an append added and the tablet has not
   synced yet: `awaiting_tablet_sync`, nothing recorded, retried next run with
   a `stat` only while the notebook is unchanged, for up to 7 days after
   the last append, then the `content_incomplete` block) or
   that it cannot place (`front_order_unknown`,
   `front_redir_conflict`, `content_unreadable`, ...). The rebuild's ink set
   (summary pages unnumbered) must equal the download's (`rebuild_mismatch`,
   blocked).
4. The new page ids are recorded as pending; the archive folder is made; a
   second `get` and `stat` must show the same ink and identity
   (`changed_during_insert` otherwise). Less than one rmapi per-call timeout
   of run budget left: `budget_exhausted`, nothing moved.
5. `rmapi mv` the original into
   `MY_PA_NOTEBOOK_SUMMARY_ARCHIVE_FOLDER/<original document id>/` (one folder
   per original, so two inserts never collide), then `rmapi put` the rebuild
   (no `--force`). An `mv` that reports failure is checked like a failed `put`:
   both places are `stat`ed. The original still at its path and nothing in the
   archive: nothing moved (`move_failed`, retried next run). The original in
   the archive and nothing at its path (the move landed, then timed out): it
   is moved back and the summary insert is blocked `move_uncertain`, with a
   notice. Anything else, or a move back that fails: `move_uncertain` blocks
   both steps, with a notice naming the archive folder.
   From the `mv` on, no call is cut short by the run budget
   (each keeps its per-call timeout), so a run may overrun its budget by a few
   calls. A failed `put` first `stat`s the path: the rebuild there means the
   upload landed (verified as below); anything else there blocks
   `put_uncertain` and nothing is moved back over it; nothing there moves the
   original back and blocks `put_failed`; if that move also fails,
   `restore_failed`.
6. The archived original must be the same document with the same ink as the
   race guard saw. Otherwise strokes that synced between the guard and the
   `mv` exist only in the archived original: blocked
   `original_changed_after_guard`, with a `notebook_summary.notice` line naming
   the archive folder.
7. `get` again: same ink set, PDF = summary + the rest. The page ids become the
   notebook's summary pages.

### 9.3 Blocks

Two scopes. A **summary block** (`meeting_notebook_writes.summary_blocked_reason`)
stops only the summary insert: a refusal of the summary rebuild, or a failed
upload after which the original is back where it was. The transcription
append keeps running. A **notebook block** (`blocked_reason`) stops both steps:
a write whose effect on the notebook could not be verified. `unblock` clears
both. Every block that involves the archive folder logs a
`notebook_summary.notice` line (`put_failed`, `put_uncertain`,
`restore_failed`, `move_uncertain`, `original_changed_after_guard`).

Notebook blocks:

| Reason | Meaning | Check before clearing |
| --- | --- | --- |
| `page_ids_changed` | The cloud renamed the pages but every stroke is intact. The typed pages are in. The next pull makes one new version of the same ink. | Real-cloud behaviour of `put` (section 9.6). Clearing allows appends again; if the cloud renames on every `put`, each append costs one re-transcription. |
| `append_unverified` | The page count after the append is not base + appended. | Open the notebook on the tablet. |
| `insert_unverified` | After the insert the ink set or the page count differs. | Compare with the archived original. |
| `restore_failed` | `put` and the move back both failed. | Move the original back from the archive folder. |
| `move_uncertain` (notebook scope) | `mv` reported failure and the original could not be put back at its path (or the places could not be read). | Where the original is: its path, or the archive folder the notice names. |
| `ink_moved_after_append` | After the append the same strokes sit on other pages. | Compare on the tablet; the cloud's `put --content-only` behaviour. |
| `put_uncertain` | The upload reported failure but something is at the notebook's path. Nothing was moved back. | Which document is at the path (the rebuild, under a cloud-chosen id?) and that the original is in the archive folder. A rebuild left there is adopted on the next run after clearing. |
| `original_changed_after_guard` | Strokes synced between the last check and the `mv`: they are only in the archived original. | Copy the strokes back from the archived original (the notice names its folder). |
| `ink_missing_after_append` | A stroke present before the append is gone after it. The read is `failed`. | Compare on the tablet; the cloud's `put --content-only` behaviour. |

Summary blocks (the append keeps running):

| Reason | Meaning | Check before clearing |
| --- | --- | --- |
| `put_failed` | The upload failed and the original was moved back. Never retried hourly. | Why rmapi refused the `.rmdoc`; clear to retry once. |
| `move_uncertain` (summary scope) | `mv` reported failure after it landed; the original was moved back. | That the notebook is at its path; clear to retry. |
| `summary_pages_missing` | The recorded summary pages are gone or lost their footer. | Decide whether to re-insert. |
| `summary_pages_inked` | The user wrote on a summary page; a revision would hide that ink. | Move that ink first, or leave the old summary. |
| `rebuild_mismatch`, `member_unknown`, `content_incomplete`, `front_*`, `content_*`, `metadata_unreadable`, `pagedata_unreadable` | The rebuild refused a notebook it does not understand. (`content_incomplete` is no longer recorded for a `.content` missing only an unsynced append's typed pages: that is `awaiting_tablet_sync`, not a block.) | The notebook's `.content`/members; report it. |
| `name_unsupported` | The name has a character rmapi's `mv` globs. | Rename the notebook. |

```text
# under the notebook lock: answers lock_held while a write step runs
PYTHONPATH=src python -m my_pa.bootstrap.meeting_notebook_writes unblock \
    --remote-path "/TBR/TBR Meetings/<name>" --expected-database NAME
```

### 9.4 Settings and migration

| Variable | Default | Meaning |
| --- | --- | --- |
| `MY_PA_NOTEBOOK_APPEND_ENABLED` | `false` | The append step. Needs the rmapi credential (absolute) and the DejaVu fonts. |
| `MY_PA_NOTEBOOK_SUMMARY_INSERT_ENABLED` | `false` | The summary insert step. Same needs. |
| `MY_PA_NOTEBOOK_WRITES_INTERVAL_SECONDS` | `3600` | 300..86400, each step. |
| `MY_PA_NOTEBOOK_WRITES_RUN_BUDGET_S` | `120` | 10..600, each run; must exceed `MY_PA_MEETING_NOTEBOOKS_RMAPI_TIMEOUT_S` (an insert keeps one per-call timeout in reserve before it moves anything). |
| `MY_PA_NOTEBOOK_SUMMARY_QUIET_MINUTES` | `60` | 0..1440: no insert while the notebook was modified on the tablet this recently. |
| `MY_PA_NOTEBOOK_SUMMARY_ARCHIVE_FOLDER` | `/TBR/Archive/_pre-summary originals` | Absolute cloud folder for originals. |

`b5d9f3a7c218` (down revision `e9c043e18778`, WP-ELR-2a) adds the four `appended_*`
columns to `meeting_notebook_reads` and creates `meeting_notebook_writes`. No
capability, purpose or profile changes. The downgrade refuses while a write row
or an appended read exists.

### 9.5 Operator CLI

```text
PYTHONPATH=src python -m my_pa.bootstrap.meeting_notebook_writes append READ_ID \
    --expected-database NAME
PYTHONPATH=src python -m my_pa.bootstrap.meeting_notebook_writes summary MEETING_ID \
    --remote-path "/TBR/TBR Meetings/<name>" --expected-database NAME
```

Each runs every guard of its step once, now. Refusals: `target_mismatch`,
`writer_unconfigured`, `fonts_missing`, `lock_held`.

### 9.6 Activation order

1. Apply `b5d9f3a7c218`.
2. **Scratch-notebook check on the real cloud first** (never a real meeting's
   notebook): copy a throwaway notebook with two inked pages into a scratch
   folder, pull it (`meeting_notebook_reads pull`), submit a transcription,
   then `append` it with the CLI. Download it again and confirm on the tablet
   and in the `.rmdoc` that (a) every `.rm` is byte-identical and keeps its
   page id after `put --content-only`, (b) the typed pages are at the end, and
   (c) the next `pull` answers `unchanged`. Run `summary` on the same scratch
   notebook and confirm (d) the ink still sits on the right pages, (e) the next
   `pull` answers `unchanged`, and (f) the original is in the archive folder.
   Also check:
   (g) a re-transcription with FEWER typed pages, then the tablet shows no
   stale or blank trailing pages;
   (h) a page added on the tablet after the typed block, then an append (the
   added page must survive, and its ink is a new read);
   (i) on the tablet itself after the insert, that every stroke sits on the
   right page -- the digest trusts the `.content` my-pa wrote and cannot see
   this;
   (j) the `ModifiedClient` format rmapi prints is readable (otherwise every
   insert answers `notebook_active`), and the tablet's clock agrees with the
   server's;
   (k) a real `.rmdoc` from `rmapi get` has no top-level member beyond
   `<id>.content`, `.pdf`, `.metadata`, `.pagedata` and the `<id>/` and
   `<id>.<suffix>/` folders (otherwise every insert is summary-blocked
   `member_unknown`);
   (l) after a real content-only append, the `.content` names every PDF page,
   typed pages included, once the tablet has synced (until then the summary
   step answers `awaiting_tablet_sync` and waits; WP-RMNT-2b. A row
   summary-blocked `content_incomplete` before that change is cleared with
   `unblock`).
   If (a) fails the append ends `page_ids_changed` and blocks the notebook:
   leave the append switch off and report.
3. Turn `MY_PA_NOTEBOOK_SUMMARY_INSERT_ENABLED` on; then, after one transcribed
   read has been appended by the CLI and checked on the tablet,
   `MY_PA_NOTEBOOK_APPEND_ENABLED`.

### 9.7 Rollback

Set both switches `false` and recreate the scheduler. Appended pages and inserted
summaries stay in the notebooks; each original of a summary insert is in the
archive folder.

## 10. The daily report's notebook (SCI-EB action feedback R01)

**UNEXECUTED / OPERATOR-GATED**, like everything above. The same step, lock, budget, client
capabilities and grants; no second watcher. It works only where migration `c7e2a94d1f36` is
applied and `report_notebook_deliveries` has delivered days.

* **Which notebooks.** Every delivered daily notebook, for as long as it exists: the 7
  newest in every run, of the older ones the 7 looked at longest ago. It is known by the
  document ID and PDF digest of its delivery; a document of the same name that is another
  one is not read (`foreign_document`).
* **Which pages.** Only pages whose ink changed since they were last read. The `pages` answer
  gives each page's printed text beside its image: only handwriting is transcribed, and what
  is typed again from the printed text is dropped, unless there is ink beside the rows: then
  it is asked about. An entry's `row` is the action's number. A page that is left out or listed
  as `unreadable`, and new ink no entry speaks of, become questions. How many notes stand
  beside the rows cannot be told from the ink: one entry there answers for all of it.
* **What a note belongs to.** At delivery the worker keeps `NOTEBOOK/ANCHORS.json` beside the
  PDF: where each numbered action is printed. After a transcription is submitted, the next
  run writes `feedback-{transcription id}.json` beside it: each note, the action it is tied
  to, and what it asks. A note is **held with a question**, never guessed, when its row, its
  words or its date are in doubt, when it names several actions or none, when ink was
  erased or struck out, or when the page image cannot be laid over the printed one. The next
  morning's `plan` prints the questions, and prints each again until it is settled. Ink wiped
  before it was transcribed makes that read stale: it is never used. A corrected
  transcription of a read already kept is kept too, also when newer ink made the read stale.
  A question is settled by a lane's answer, or by what the owner writes, and is asked again
  each morning until then:
  * words not understood: by nearly the same words on the same action ("Done?", then "Done"),
    but not by their opposite ("not approved" or "un-approved", then "approved"). Any other note there leaves the
    question open, except that "done" or "no longer needed" ends it when it is written in a
    notebook whose cutoff (2:45 a.m.) came after the question was known;
  * words that a clear note replaced on the row: asked in one report, then no more;
  * a request to somebody unknown: only by asking somebody for the same thing;
  * a wiped note: by "done" or "no longer needed", or when a later reading finds it again;
  * words on an action that is over: asked in one report more, as it has no row to answer on.
    Not so what was written or wiped after the note that ended the action: a wiped "Done", or
    "Done" changed to "not approved", is asked until the action is closed on its own evidence,
    the words are back, or "done" is written again. It is asked in one report more and then
    ends when later evidence has opened the action again, so that the wiped mark holds no more,
    or when the words themselves are wiped. The feedback file names wiped words that were a
    question already (`held_words_gone`); written again, they are a new question;
  * words marked as a hold that say it is over ("Lee ok", "sent to Dana") are asked about.
    "Approved drawings from Lee", "no approved drawings", "Lee to have it released" and "Dana
    ok first" are reasons to wait and set the hold;
  * unread ink: only when it is read or wiped. Ink beside the rows is read by a note beside
    them, a row's ink by a note on that row. When a page that could not be read is read, each
    row with ink and no words gets a question of its own. The same words as before count too.

  A star settles none of these, except the question about its own ink.
* **What a note can do.** It is the owner's word and no proof. "Done" on the owner's own
  action takes it off the open list as reported by the owner; on another person's work or on
  an official record (RFI, submittal, permit) it changes no status.
* **Never.** Nothing is written into a daily notebook: no append, no summary page, no
  replacement (`not_a_meeting`; the table refuses it too).
* **Logs.** Counts and closed codes only: `feedback_without_anchors` (the day has no anchors
  file), `feedback_anchors_mismatch` (it is of another PDF), `feedback_files_unavailable` (an
  earlier file could not be read now; tried again), `foreign_document`.
* **Its own switch.** `MY_PA_REPORT_NOTEBOOK_READS_ENABLED`, default `false`. It needs neither
  the Meetings' switch nor the delivery to be on, and neither turns it on. Off, no daily
  notebook is pulled; a read pulled before stays pending, and what is transcribed of it is
  still exported while the Meetings' pull runs. On, every daily notebook delivered so far is
  read, also those from before. Both pulls share one step, interval and run budget.

Not shown yet with a real tablet: that `rmapi geta` draws the printed page and the ink where
the anchors say. Read one real marked page and compare before relying on row binding; until
then a page that does not lie on its printed one holds every note on it.

The migration's downgrade refuses while a daily read exists.

**Going back.** Turn the notebook step and the reads off, or install a corrected image. Do not
go back to an image from before `c7e2a94d1f36` once a daily read exists: that image never sees
the daily reads, but its readiness check (`apps/cli/health.py`) needs the database at its own
revision and answers `not_at_head`.
