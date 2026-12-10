# Meeting notebook reads from the reMarkable (WP-RMNT-1)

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
     nothing is stored (`no_ink`). An unchanged ink set (a sync that only moved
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
  least recently checked notebooks first. The first `timeout` or `unreachable`
  opens a 5-minute circuit. The step takes the delivery step's lock
  (`MEETING_NOTEBOOKS_LOCK_KEY`): one rmapi process on the credential at a time.
* **Never.** No `put`, no `mkdir`, no write to the cloud. No PNG or page text in
  a log line (counts and closed codes only).

The manual `Annotated/{date}/` flat files and `manifest.json` from the
2026-12-04 pilot are left as they are; versioned folders supersede them.

## 2. Settings

| Variable | Default | Meaning |
| --- | --- | --- |
| `MY_PA_NOTEBOOK_READS_ENABLED` | `false` | The pull step. Needs `MY_PA_MEETING_NOTEBOOKS_RMAPI_CONFIG` (absolute) and a configured `MY_PA_MEETING_NOTEBOOKS_WORKSPACE_ID`. |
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
