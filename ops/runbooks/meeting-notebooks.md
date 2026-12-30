# Meeting notebooks to the reMarkable (WP-RMNB)

**UNEXECUTED / OPERATOR-GATED.** Nothing here has been run against the canonical
database, the NAS or the reMarkable cloud. Applying migration `c4a8e2f7d913`,
building the image, mounting the rmapi credential, applying the overlays and
turning the step on are operator steps; this document authorizes none of them.

**Depends on WP-LMR-1 (PR #421, merged as `3dffcf5aa`).** rmapi needs outbound
internet from the cycle scheduler, which comes from the shared egress overlay
`/volume1/my-pa/config/compose.cycle-scheduler-egress.remote.overlay.yml` on the
NAS. That file is NAS configuration, **not part of this repository**: it ships in
the LMR release kit (`release-3dffcf5a`) and its deploy applies it. Do not
activate this step until that release is deployed and the overlay is in the
scheduler's compose files (section 5). Without it every upload fails
`unreachable` or `timeout`, and the circuit breaker keeps the step idle.

## 1. What it is

Every scheduler tick, the cycles plane looks at the Meetings that start within
the lead time (default 60 minutes) and are not cancelled. For each one it builds
a meeting notebook PDF to the Assembly Spec (Meeting Notes page with the prep
rail, a blank notes page, Prep Detail pages, two blank pages), checks it,
writes a copy to the NAS files workspace, and uploads it to the reMarkable
cloud through the pinned `rmapi` binary. The author field is `my-pa for RMF`.

**Nothing is sent on a Saturday or Sunday** (New York time; owner, December 30, 2026), also not
for a Meeting on that day. Only `notebooks deliver`, which a person runs, still does.

* **Skip.** A Meeting with no attendee other than RMF gets no notebook. RMF is
  the owner's address set (`self_from_sent_lane_v3`, WP-SELFADDR).
* **No prep.** The notebook still goes out, with the spec's fallback text.
* **Standup.** A standup gets the ordinary notebook, like every other Meeting
  (MPI-DDEP R02, owner decision 2026-12-26). The step never reads, waits for or
  merges Field Notes.
* **A standup notebook is kept** (owner decision 2026-12-27). Once the notebook of a
  Meeting of the series `MY_PA_MEETING_NOTEBOOKS_STANDUP_SERIES_ID` is delivered, or
  may have been, it is never replaced and the Meeting gets no second one, whatever
  changes: prep, citations, layout, title or start. Its ledger row and its NAS copy
  stay as they are, and it is never uploaded with `--force`. Each new standup still
  gets its own. An upload in doubt is settled by asking the cloud for the path it went
  to: a document there is kept, no clear answer changes nothing, and only `file doesn't
  exist` lets the first delivery be made. `status` shows `"held": "standup_kept"` when
  the prep, title or time has changed since, and `"held": "standup_unresolved"` while an
  upload is in doubt; the log has one line of the same name per process.
  `MY_PA_MEETING_NOTEBOOKS_KEEP_STANDUP=false` turns this off: a standup is then
  replaced under the rules of section 2, like any other Meeting.
* **Earlier standup notebooks.** A Meeting whose standup notebook was already
  delivered keeps it (`legacy_primary`). One whose standup upload may have
  happened is held (`legacy_unresolved`). Both hold for every prep version,
  for `deliver` and for `--recheck`: no ordinary notebook, no ledger write, no
  cloud call. A held Meeting logs one `meeting_notebooks.legacy_unresolved` line
  with its Meeting ID per process and needs a person (section 8.1). There is no
  override. Notes, transcription and summaries of old notebooks work as before.
* **Prep Detail pages.** Source tags show their readable label without the
  record id, the Sources section is printed, table rows read as `Header: value`,
  and long headings wrap. The rail shows no citations.
* **Once per inputs.** The ledger `knowledge.meeting_notebook_deliveries` holds
  one row per (Meeting, prep version, kind) with `input_sha256`, a digest of
  everything the notebook is built from (layout version, Meeting fields, prep
  text). When the inputs equal the last delivered ones the
  tick does nothing at all: no build, no NAS write, no rmapi call.
* **Prep changes.** A newer prep version rebuilds and replaces the cloud
  notebook in place (same name), **only if nobody else has touched it**
  (section 2).
* **Failures.** Uploads retry with backoff (1, 2, 4, 8, then every 15 minutes).
  A backoff that would pass the start retries at max(now + 1 min, start - 2 min)
  instead. The last failure before the start logs one `meeting_notebooks.gave_up`
  line. An unexpected error is a recorded `internal_error` with the same backoff.
* **Bounded.** One tick stops starting Meetings after
  `MY_PA_MEETING_NOTEBOOKS_TICK_BUDGET_S` (90 s). Each rmapi call is killed
  after `MY_PA_MEETING_NOTEBOOKS_RMAPI_TIMEOUT_S` (45 s) **or** when the tick's
  time runs out, whichever comes first. A Meeting cut short before its upload
  is retried next tick. Only the identity read right after a put may run one call
  past the budget. The first `timeout`,
  `unreachable` or `rate_limited` (the cloud throttling rmapi: a 429 in HTTP
  context, "too many requests" or "rate limit", checked before the credential
  markers, so a throttled token renewal is never `auth_refused`; the call's own
  notebook names are hidden first, so a name with "429" in it is not a
  throttle) opens a circuit: nothing more that tick, and no rmapi call for 5
  minutes (`meeting_notebooks.circuit_open`). The circuit is in memory, so a
  restart closes it. The rest of the cycles plane is never held up for longer
  than that.
* **After the start.** Nothing changes once the Meeting has started.
* **Checks block the upload.** A failed check (page count, page size, fonts,
  text outside the text box, header overlap, pointer, rail overrun, prep text
  on page 2) records `failed:check` and uploads nothing.

Log lines carry closed codes, counts and Meeting ids, never titles, attendees,
prep text or rmapi output.

## 2. Ink: `put --force` on an annotated notebook is destructive

Tested against the real cloud on 2026-12-05: `rmapi put --force` recreates the
document and **deletes every handwritten stroke on it**. So a notebook is only
ever *replaced* when all of these hold, checked in this order:

1. **"Missing" is a positive answer.** `rmapi stat` the target. Only exit 1 with
   `file doesn't exist` (rmapi v0.0.35's wording) means there is no document;
   then it is a **first delivery**, allowed up to the start. Every other answer
   (an HTTP error, an empty answer, a timeout, output that is not an entry with
   an `ID` and `Version`) is a retried failure, never "no document, so no ink".
2. **Cutoff.** No replace within `MY_PA_MEETING_NOTEBOOKS_REPLACE_CUTOFF_MINUTES`
   (15) of the start: `skipped:replace_cutoff`.
3. **Ours, untouched.** After every upload the step `stat`s the document and
   records its cloud `ID`, `Version` and `ModifiedClient` in the ledger. A
   replace needs the document's `ID`, `Version` **and** `ModifiedClient` to equal
   the ones recorded after *our own last upload* of that Meeting to that path.
   On the real cloud (rmapi v0.0.35, checked 2026-12-05) `Version` stays `0`
   even on a document edited on the tablet and replaced several times; what a
   synced tablet edit changes is `ModifiedClient`. Any difference, a
   `ModifiedClient` missing from either side, a document we never made, or no
   record at all is `skipped:modified_remote`, with one
   `meeting_notebooks.modified_remote` line.
4. **No ink.** `has_ink` downloads the document (an `.rmdoc` zip) into a private
   temporary directory and looks for any `*.rm` page file. Ink means
   `skipped:has_ink` with one `meeting_notebooks.has_ink` line. A failure to
   tell is a retried failure, never "no ink".

A held notebook (cases 2 to 4) is never replaced; the new build goes to the NAS
copy only.

**What this cannot see.**

* **Ink not yet synced.** Ink written on the tablet while it is offline, or not
  yet synced, is invisible to every check above: the cloud still shows our
  upload unchanged and without `.rm` pages. Only the replace cutoff narrows that
  window: inside it nothing is replaced. Outside it, a replace can recreate a
  document whose new strokes are still on the tablet.

`--content-only` is not used either: a rebuilt PDF would shift the
page layout under the ink.

**Crash safety.** The ledger row is written `uploading` before `put`. A tick
that finds a fresh `uploading` row waits. Once it is older than 10 minutes it is
treated as unknown and goes through the checks above, so an upload that did land
(a new cloud `ID`) is held as `modified_remote`, never blindly re-put.

This covers the prep-changed rebuild and `deliver` re-delivery. The operator CLI has no override.

**To force a fresh copy:** delete the notebook on the tablet and let it sync,
then run `deliver MEETING_ID --recheck` (section 8). Without `--recheck`,
unchanged inputs mean nothing is done, and the step never notices the deletion.
`--recheck` skips only that same-inputs shortcut. If the document is gone, it is
a first delivery; if it is still there, the cutoff, identity and ink checks
decide.

Not built here: `put --content-only` with extra pages *appended* keeps the ink.
A later WP may use that for transcriptions.

## 3. Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `MY_PA_MEETING_NOTEBOOKS_ENABLED` | `false` | The switch. Off: no step is composed. |
| `MY_PA_MEETING_NOTEBOOKS_LEAD_MINUTES` | `60` | The due window `(now, now + lead]`, 5 to 240. |
| `MY_PA_MEETING_NOTEBOOKS_REMOTE_FOLDER` | `/TBR/TBR Meetings` | Cloud folder of every notebook. |
| `MY_PA_MEETING_NOTEBOOKS_STANDUP_FOLDER` | `/TBR/TBR Standup` | Retired, accepted but not used. |
| `MY_PA_MEETING_NOTEBOOKS_STANDUP_SERIES_ID` | empty | The standup series (`mser_...`), whose notebooks are kept. The standup signals use it when `MY_PA_STANDUP_SIGNALS_SERIES_ID` is empty, so keep it set. |
| `MY_PA_MEETING_NOTEBOOKS_KEEP_STANDUP` | `true` | A delivered standup notebook is never replaced (section 1). Needs the series above; without it no Meeting is a standup. |
| `MY_PA_MEETING_NOTEBOOKS_RMAPI_CONFIG` | empty | Absolute path of `rmapi.conf`. Required when enabled. |
| `MY_PA_MEETING_NOTEBOOKS_WORKSPACE_ID` | `mcp` | The files workspace for the NAS copy. It must be configured. |
| `MY_PA_MEETING_NOTEBOOKS_FONT_DIR` | empty | A directory holding `DejaVuSans.ttf` and `DejaVuSans-Bold.ttf`. Empty: the image's `/usr/share/fonts/truetype/dejavu`. |
| `MY_PA_MEETING_NOTEBOOKS_TICK_BUDGET_S` | `90` | One tick's wall-clock budget in seconds, 10 to 600. |
| `MY_PA_MEETING_NOTEBOOKS_RMAPI_TIMEOUT_S` | `45` | The hard timeout of one rmapi call in seconds, 5 to 300. |
| `MY_PA_MEETING_NOTEBOOKS_REPLACE_CUTOFF_MINUTES` | `15` | No replace this close to the start, 0 to 120. First deliveries still go. |

All of them are validated at startup; a bad value refuses the process. Missing
fonts or a misconfigured notebook workspace disable **only this step**, with one
`meeting_notebooks.disabled` line (reason `fonts_missing` or
`workspace_misconfigured`). The rest of the cycles plane keeps running.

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
the step depends on the **one shared** egress overlay, owned jointly by WP-LMR
(local-model calls to the owner's Mac over Tailscale) and WP-RMNB (rmapi). It is
NAS configuration, not in this repository: it is shipped by the LMR release kit
`release-3dffcf5a` (PR #421, merged as `3dffcf5aa`), whose `deploy.sh` passes it
to `docker compose` after `compose.meeting-record.remote.overlay.yml` and before
`compose.local-model.remote.overlay.yml`. This WP does not duplicate it. Its path
and full content:

```text
/volume1/my-pa/config/compose.cycle-scheduler-egress.remote.overlay.yml

services:
  my-pa-cycle-scheduler:
    networks: [data-plane, cloudflare-egress]
```

The scheduler joins the existing `cloudflare-egress` network: it is not
internal, and the DSM firewall already admits it for the cloudflared edge. No
new network, subnet, published port or firewall rule is involved. Removing the
overlay, then recreating the scheduler, cuts the route; both features then skip
and catch up later. Here that means `unreachable`, then the circuit opens.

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
* Adds a **separate** 256m tmpfs at `/run/my-pa-notebooks` and sets
  `TMPDIR` to it. Rendering, the uploaded PDF, the ink-check download and
  rmapi's own temporary files go there; the adapter passes `TMPDIR` on to rmapi.
  The base file's `/tmp` (16m) is not touched. Some Compose versions append
  `tmpfs` entries, so a second `/tmp` would give a duplicate mount point.
* Raises the memory limit to 512m.
* Sets the three bounds (tick budget, rmapi timeout, replace cutoff) to their
  defaults, explicitly.

**The merge, as checked** (2026-12-05, Docker Compose v5.3.0, with
`compose.yml`, the cycle-scheduler and comms-ingest example overlays and this
one, env files stubbed). `config my-pa-cycle-scheduler` gives:

```text
tmpfs:
  - /tmp:size=16m,mode=1777
  - /run/my-pa-notebooks:size=256m,mode=1777
environment: TMPDIR=/run/my-pa-notebooks
mem_limit: 512m (536870912)
volumes: /srv/my-pa/workspaces/mcp (read-write), /run/my-pa/rmapi (read-write)
```

That Compose version merges `tmpfs` by target. The previous overlay's `/tmp`
would have replaced the 16m one there, not duplicated it. The distinct target is
correct either way. Check the merged result on the NAS before `up`:

```text
docker compose -p my-pa-remote-mcp -f ... config my-pa-cycle-scheduler
```

## 7. Migration

`c4a8e2f7d913` (down `d6e0505b3e2e`, WP-LMR-1):

* creates `knowledge.meeting_notebook_deliveries`, including `input_sha256`,
  the recorded cloud identity (`remote_id`, `remote_version`,
  `remote_modified_client`) and the `uploading` status;
* admits the file version cause `meeting_notebooks.nas_copy`, so a replaced NAS
  copy keeps its preimage.

Its downgrade refuses while any ledger row or `nas_copy` version exists.

## 8. Operator CLI

Run these **inside the cycle-scheduler container**. That is where
`/usr/local/bin/rmapi`, the credential mount, the fonts, the files workspace and
the database settings exist. From the Mac, `deliver` only returns
`rmapi_missing`.

```text
docker exec -it <cycle-scheduler-container> python -m my_pa.bootstrap.meeting_notebooks preview MEETING_ID --out /run/my-pa-notebooks/n.pdf
docker exec -it <cycle-scheduler-container> python -m my_pa.bootstrap.meeting_notebooks deliver MEETING_ID --expected-database NAME [--recheck]
docker exec -it <cycle-scheduler-container> python -m my_pa.bootstrap.meeting_notebooks status [--date YYYY-MM-DD]
```

`<cycle-scheduler-container>` is the `my-pa-cycle-scheduler` service of project
`my-pa-remote-mcp`; read the name from `docker compose -p my-pa-remote-mcp ps`.
Copy a preview out with `docker cp`.

* `preview` writes the PDF to a new local file and nothing else: no ledger row,
  no NAS copy, no upload.
* `deliver` uploads now, ignoring the window, the backoff and the circuit. The
  skip rules, the same-inputs rule and every replace check in section 2 still
  apply. `--recheck` bypasses only the same-inputs rule: the cloud is asked again,
  so a notebook deleted on the tablet is re-sent, and one untouched since our
  upload is replaced outside the cutoff. A kept standup is never replaced: `--recheck`
  sends it again only when the cloud no longer has it. It prints the outcome, and on a failure rmapi's redacted `detail`. It refuses
  `target_mismatch`, `uploader_unconfigured` and `lock_held` (the step holds
  the same advisory lock).
* `status` lists one local day's ledger rows, without titles, and `held` for a standup
  whose notebook is kept or in doubt.

Exit codes: `0` done, `1` refused or failed, `2` usage.

### 8.1 A held standup (`legacy_unresolved`)

Only that Meeting is held. The next standup is delivered as usual.

1. `status --date YYYY-MM-DD` shows the standup row that holds it and its reason.
2. Look on the tablet, in the old standup folder (`/TBR/TBR Standup`), for that
   day's notebook. If it is there, use it. Nothing more is needed.
3. If it is not there, run `preview MEETING_ID --out FILE`, copy the PDF out with
   `docker cp` and load it on the tablet by hand.

Do not edit the ledger row to release the Meeting.

### 8.2 Turning on the kept standup

Set the series and `MY_PA_MEETING_NOTEBOOKS_KEEP_STANDUP` in the overlay and recreate the
scheduler when no standup starts within the lead time. A row that an earlier release left
`failed` does not say whether its upload had begun, so such a standup is retried under its
current title. To go back, set the switch to `false` and recreate; no ledger change is needed.

## 9. Activation order

0. Confirm the LMR release (`3dffcf5a`, PR #421) is deployed:
   `/volume1/my-pa/config/compose.cycle-scheduler-egress.remote.overlay.yml`
   exists and is among the scheduler's compose files, and
   `docker inspect` shows the cycle scheduler on `cloudflare-egress`. Add this
   WP's notebooks overlay **after** it in the same `-f` list.
1. Build the image from the merged commit and verify the lock SHA.
2. Apply `c4a8e2f7d913`.
3. Create the rmapi credential directory and copy the paired `rmapi.conf`.
4. Apply the overlays (cycle scheduler, comms-ingest if live, shared egress,
   notebooks) with the switch still off. `docker compose ... config` must show
   the expected network, mounts and tmpfs.
5. Run `preview` on a real upcoming Meeting and look at the PDF.
6. Run `deliver` on one Meeting and check the tablet.
7. Uncomment `MY_PA_MEETING_NOTEBOOKS_ENABLED`, then
   recreate the service.
8. Watch for the `meeting_notebooks.run`, `.gave_up`, `.legacy_unresolved`, `.has_ink`,
   `.modified_remote`, `.replace_cutoff`, `.circuit_open`, `.disabled` and
   `.check_failed` lines, and use `status`.
