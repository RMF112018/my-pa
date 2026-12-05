# Meeting notebooks to the reMarkable (WP-RMNB)

**UNEXECUTED / OPERATOR-GATED.** Nothing here has been run against the canonical
database, the NAS or the reMarkable cloud. Applying migration `c4a8e2f7d913`,
building the image, mounting the rmapi credential, applying the overlays and
turning the step on are operator steps; this document authorizes none of them.

## 1. What it is

Every scheduler tick, the cycles plane looks at the Meetings that start within
the lead time (default 60 minutes) and are not cancelled. For each one it builds
a meeting notebook PDF to the Assembly Spec (Meeting Notes page with the prep
rail, a blank notes page, Prep Detail pages, two blank pages), checks it,
writes a copy to the NAS files workspace, and uploads it to the reMarkable
cloud through the pinned `rmapi` binary. The author field is `my-pa for RMF`.

* **Skip.** A Meeting with no attendee other than RMF gets no notebook. RMF is
  the owner's address set (`self_from_sent_lane_v3`, WP-SELFADDR).
* **No prep.** The notebook still goes out, with the spec's fallback text.
* **Standup.** The Meeting of `MY_PA_MEETING_NOTEBOOKS_STANDUP_SERIES_ID` gets
  standup mode. The prep pages go *before* that day's Field Notes,
  `My PA/Standup/Field Notes/{yyyymmdd}-tbr-standup-field-notes.pdf` in the
  files workspace. The Field Notes pages stay byte-identical. Prep pages are
  scaled to the Field Notes page size, and the footers read `n / total`.
  Missing Field Notes: nothing until 30 minutes before the start, then the prep
  pages alone with the marker "Field notes not yet published". Never prepended
  twice.
* **Once per bytes.** The ledger `knowledge.meeting_notebook_deliveries` holds
  one row per (Meeting, prep version, kind). The same bytes are never uploaded
  twice.
* **Prep changes.** A newer prep version rebuilds and replaces the cloud
  notebook in place (same name), **unless it has handwriting** (section 2).
* **Failures.** Uploads retry with backoff (1, 2, 4, 8, then every 15 minutes)
  until the start. The last failure logs one `meeting_notebooks.gave_up` line.
* **After the start.** Nothing changes once the Meeting has started.
* **Checks block the upload.** A failed check (page count, page size, fonts,
  text outside the text box, header overlap, pointer, rail overrun, prep text
  on page 2) records `failed:check` and uploads nothing.

Log lines carry closed codes, counts and Meeting ids, never titles, attendees,
prep text or rmapi output.

## 2. Ink: `put --force` on an annotated notebook is destructive

Tested against the real cloud on 2026-12-05: `rmapi put --force` recreates the
document and **deletes every handwritten stroke on it**. So, before *every*
upload:

1. `has_ink`: `rmapi stat` the target. If a document is there, `rmapi get` it
   (an `.rmdoc` zip) into a private temporary directory and look for any
   `*.rm` page file.
2. **No ink:** `put --force` replaces it, as described above.
3. **Ink:** the notebook is never replaced. The row is `skipped:has_ink` and
   keeps the existing remote path. The new build goes to the NAS copy only.
   One `meeting_notebooks.has_ink` line is the operator's notice.
   `--content-only` is not used either: a rebuilt PDF would shift the page
   layout under the ink.
4. A failure to tell (`get` fails, no archive, not a zip) is an upload failure
   and is retried. It never counts as "no ink".

This covers the prep-changed rebuild, the standup swap from prep-only to
combined, and `deliver` re-delivery. The operator CLI has no override.

Not built here: `put --content-only` with extra pages *appended* keeps the ink.
A later WP may use that for transcriptions.

## 3. Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `MY_PA_MEETING_NOTEBOOKS_ENABLED` | `false` | The switch. Off: no step is composed. |
| `MY_PA_MEETING_NOTEBOOKS_LEAD_MINUTES` | `60` | The due window `(now, now + lead]`, 5 to 240. |
| `MY_PA_MEETING_NOTEBOOKS_REMOTE_FOLDER` | `/TBR/TBR Meetings` | Cloud folder for regular notebooks. |
| `MY_PA_MEETING_NOTEBOOKS_STANDUP_FOLDER` | `/TBR/TBR Standup` | Cloud folder for the standup. |
| `MY_PA_MEETING_NOTEBOOKS_STANDUP_SERIES_ID` | empty | The standup series (`mser_...`). Empty: no standup mode. |
| `MY_PA_MEETING_NOTEBOOKS_RMAPI_CONFIG` | empty | Absolute path of `rmapi.conf`. Required when enabled. |
| `MY_PA_MEETING_NOTEBOOKS_WORKSPACE_ID` | `mcp` | The files workspace for the Field Notes and the NAS copy. It must be configured. |
| `MY_PA_MEETING_NOTEBOOKS_FONT_DIR` | empty | A directory holding `DejaVuSans.ttf` and `DejaVuSans-Bold.ttf`. Empty: the image's `/usr/share/fonts/truetype/dejavu`. |

All of them are validated at startup. A bad value refuses the process, and
missing fonts refuse the plane (`plane cycles notebooks_fonts_missing`, exit 2).

## 4. The image

`ops/docker/app.Dockerfile` fetches two archives and admits each by SHA-256
(`sha256sum --check --strict`):

* ddvk/rmapi v0.0.35 `rmapi-linux-amd64.tar.gz`, SHA-256
  `117616151d11937446ead6972b0934f97155443087f8406141db38fd1ac8fb25`,
  installed as `/usr/local/bin/rmapi`;
* DejaVu fonts 2.37 `dejavu-fonts-ttf-2.37.tar.bz2`, SHA-256
  `fa9ca4d13871dd122f61258a80d01751d603b4d3ee14095d65453b4e846e17d7`,
  of which only `DejaVuSans.ttf` and `DejaVuSans-Bold.ttf` are kept, in
  `/usr/share/fonts/truetype/dejavu`.

`reportlab` (and its `pillow` and `charset-normalizer`) are in
`ops/docker/python-runtime.lock`. The lock's SHA-256 changes, so the build
argument `PYTHON_RUNTIME_LOCK_SHA256` must be recomputed.

## 5. Network: the shared egress overlay allows general outbound traffic

The cycle scheduler normally has `data-plane` only. rmapi needs the internet, so
the step depends on the **one shared** egress overlay:

```text
config/compose.cycle-scheduler-egress.remote.overlay.yml
services:
  my-pa-cycle-scheduler:
    networks: [data-plane, cloudflare-egress]
```

This WP defines no second egress overlay. `cloudflare-egress` permits
**general outbound traffic**: every process in the container can reach any
host. What keeps that narrow is the adapter
(`src/my_pa/infrastructure/meeting_notebooks/rmapi.py`):

* It runs only the pinned binary `/usr/local/bin/rmapi`, with fixed verbs
  (`stat`, `mkdir`, `get`, `put --force`).
* Its arguments are only a validated cloud folder and document name.
* No URL or host comes from settings or input. The subprocess environment is
  built from scratch, so `RMAPI_HOST`, `RMAPI_AUTH`, `RMAPI_DOC`,
  `RMAPI_TRACE` and proxy variables never reach rmapi.

**Expected egress** (rmapi v0.0.35 `config/url.go`), all HTTPS:

* `webapp-prod.cloud.remarkable.engineering`: device and user token auth.
* `document-storage-production-dot-remarkable-production.appspot.com`:
  document storage (the 1.5 API).
* `internal.cloud.remarkable.com`: sync (v3/v4 root, files).

Blob uploads and downloads go to signed URLs that the cloud returns at run time.
Their host could **not** be determined from source. It is probably Google Cloud
Storage, but that is unconfirmed. Observe it on the first run before writing any
egress allow-list.

## 6. The notebooks overlay

The settings and mounts go in their own overlay,
`ops/nas/remote/compose.meeting-notebooks.remote.example.yml`. Apply it after
the comms-ingest overlay and together with the shared egress overlay. It:

* Mounts the directory holding `rmapi.conf` **read-write** at
  `/run/my-pa/rmapi` (rmapi rewrites its user token). Use mode 0700 on the
  directory and 0600 on the file, owned by `MY_PA_REMOTE_UID`. The source path
  in the example is a placeholder for the operator to choose. The adapter never
  opens the file.
* Turns the `mcp` workspace **read-write** (mode `direct`) for the NAS copy.
  This replaces the read-only mount the comms-ingest overlay gives the same
  target. **Trade-off:** the cycles plane can then write anywhere in that
  workspace (through the store's containment), where before it could only
  read.
* Raises `/tmp` to 256m and memory to 512m.

Check the merged result before `up`, especially that `/tmp` appears once and
the workspace mount is the read-write one:

```text
docker compose -p my-pa-remote-mcp -f ... config my-pa-cycle-scheduler
```

## 7. Migration

`c4a8e2f7d913` (down `7e4b1c9d2a60`):

* creates `knowledge.meeting_notebook_deliveries`;
* admits the file version cause `meeting_notebooks.nas_copy`, so a replaced NAS
  copy keeps its preimage.

Its downgrade refuses while any ledger row or `nas_copy` version exists.

## 8. Operator CLI

```text
PYTHONPATH=src python -m my_pa.bootstrap.meeting_notebooks preview MEETING_ID --out /tmp/n.pdf
PYTHONPATH=src python -m my_pa.bootstrap.meeting_notebooks deliver MEETING_ID --expected-database NAME
PYTHONPATH=src python -m my_pa.bootstrap.meeting_notebooks status [--date YYYY-MM-DD]
```

* `preview` writes the PDF to a new local file and nothing else: no ledger row,
  no NAS copy, no upload.
* `deliver` uploads now, ignoring the window and the backoff. The skip rules,
  the same-bytes rule and the ink rule still apply. It refuses
  `target_mismatch`, `uploader_unconfigured` and `lock_held` (the step holds
  the same advisory lock).
* `status` lists one local day's ledger rows, without titles.

Exit codes: `0` done, `1` refused or failed, `2` usage.

## 9. Activation order

1. Build the image from the merged commit and verify the lock SHA.
2. Apply `c4a8e2f7d913`.
3. Create the rmapi credential directory and copy the paired `rmapi.conf`.
4. Apply the overlays (cycle scheduler, comms-ingest if live, shared egress,
   notebooks) with the switch still off. `docker compose ... config` must show
   the expected network, mounts and tmpfs.
5. Run `preview` on a real upcoming Meeting and look at the PDF.
6. Run `deliver` on one Meeting and check the tablet.
7. Uncomment `MY_PA_MEETING_NOTEBOOKS_ENABLED` (and the standup series id), then
   recreate the service.
8. Watch for the `meeting_notebooks.run`, `.gave_up`, `.has_ink` and
   `.check_failed` lines, and use `status`.
