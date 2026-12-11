# Record citations (WP-CITE)

**UNEXECUTED / OPERATOR-GATED.** Nothing here has been run against the canonical
database or the NAS. Applying migration `8775d17c3ec0` and applying the
`chatllm-data-v36` grants are operator steps; this document authorizes neither.

## 1. The rule

Anything my-pa shows a person names a record by its **citation**, never by its
bare id. A citation is server-built, one line, and always has the shape

```text
[<record id> | <label>_<field>_<field>...]
```

The id stays first and verbatim, so a client (or a person) can hand it back to
any read; the human part after ` | ` is what makes it recognisable. Clients must
use a `citation` field **verbatim**: never rebuild one, never strip the id, and
never write a bare record id in text they submit.

### 1.1 Field rules

* Fields are joined by `_`, after the format's label.
* Escaping inside a field: `\` becomes `\\`, `|` becomes `\|`, `[` and `]` become
  `\[` and `\]`; newlines, tabs and other control characters become one space.
* Dates are `mm/dd/yy` and times `hh:mm` (24-hour), both in **America/New_York**
  (Eastern, DST-aware). A missing value renders `unknown`.
* The human part is at most **240 characters**. Over that, the longest text
  field is cut (repeatedly, balanced across long fields) and ends in `…`; date
  and time fields are never cut and an escape is never split.

### 1.2 Formats

Implemented in `src/my_pa/domain/common/citation.py` (`CITATION_FORMATS`).

| Record kind (id prefix) | Format |
| --- | --- |
| mail message (`cmsg_`) | `email_<subject>_<sender>_<date>_<time>` (the sent time when `message_time_basis` is `sent`; otherwise the stored message time, same format) |
| meeting (`mtg_`) | `notes_<title>_<date>_<time>` |
| transcript (`mtr_`) | `transcript_<meeting title>_<date>_<time>` |
| task (`tsk_`) | `task_<title>` |
| PULSE snapshot (`isnp_`) | `pul_<project number>_<report name>_<published date>` |
| entity (`ent_`) | `entity_<display name>_<type>` |
| person, organization (`per_`, `org_`) | `entity_<display name>_<type>` (format only: no capability serves these names yet, so both always resolve `unavailable`) |
| project (`prj_`) | `project_<number>_<name>` |
| constraint (`cst_`) | `constraint_<project number>_<title>` |
| commitment (`cmt_`) | `commitment_<title>` |
| knowledge assertion (`kasr_`) | `knowledge_<statement, at most 80>` |
| report (`grpt_`), intelligence artifact (`rpt_`) | `report_<title>_<date>` |
| meeting series (`mser_`) | `mtg_series_<title>` |
| meeting prep version (`mprep_`) | `prep_<meeting title>_<date>_<time>` |
| schedule activity (`sact_`) | `sch_act_<number>_<code>_<name>` |
| schedule publication (`spub_`) | `sch_pub_<number>_<data date>` |
| constraint signal (`csg_`) | `sig_constraint_<title>_<date>` |
| standup signal (`stsg_`) | `sig_standup_<standup date>_<item>` |
| capture (`cap_`) | `capture_<display label, at most 60>_<date>` (never capture text; `unknown` when unlabelled; an archived capture is `unavailable`) |
| conversation (`conv_`), timeline item (`tli_`) | `conversation_<title>_<date>`, `timeline_<title>_<date>` |
| notebook read (`nbrd_`) | `notebook_<notebook>_<meeting date>` |
| uploaded file | `[file: <workspace url>]` |

**Approved 2026-12-11** (corrective cycle 1): managed document
`document_<title>`, situation `situation_<title>`, relationship memory
`memory_<title, at most 80>`, standup list snapshot
`standup_list_<title>_<as-of date>`. Conversations and timeline items have a
format but no lookup yet, so they always resolve `unavailable`; a relationship
memory has a format but is never looked up here (it stays behind its own
plane's visibility rules), so it is `unavailable` too.

Read answers never gain a `citation` inside a sealed document or caller-supplied
free JSON: a key in `SEALED_KEYS` (`manifest`, `content`, `data`,
`structured_content`, and every free-JSON field a client can send such as
`metadata`, `payload`, `attributes`, `extra`, `associated_with`, `patch`,
`qualifier`, `structured_value`), or any key with a `<key>_sha256`, `_digest`
or `_hash` sibling, is left byte-for-byte as the handler built it, so an
artifact's `structured_content_sha256` still recomputes. A unit test derives
every free-JSON command field from the `Command` union and fails unless it is
sealed or named in `SERVER_BUILT_FIELD_NAMES` with its reason.

Every other id kind is **internal-only** (`INTERNAL_ONLY`: receipts, versions,
audit rows, cursors and similar) and is never cited; a unit test fails if an id
kind is neither citable nor internal-only.

### 1.3 Examples (synthetic)

```text
[cmsg_0123…cdef | email_Steel \| shop \[drawings\]_Jo Sample_12/03/26_10:45]
[mtg_0123…cdef | notes_Synthetic OAC_12/04/26_08:00]
[tsk_0123…cdef | task_Send revised crane pad detail]
[isnp_0123…cdef | pul_2101_Weekly PULSE_12/07/26]
```

## 2. Where citations appear

* **Read answers.** Each read in `CITED_READS`
  (`src/my_pa/application/citations.py`) carries a `citation` field beside each
  citable record's own id field, resolved in one bulk lookup under the caller's
  own authorization -- for a **connected (remote) client only**. An operator
  surface (the CLI and the local web gateway the Reports/Work UI reads through)
  is answered uncited: the web BFF decodes strict shapes, and
  `tests/database/test_reports_manual_parity.py` pins that the gateway and the
  facade differ by the citations alone. Not cited: `capabilities.get` (no
  records), `records.lineage` (lineage nodes, a strict contract), `records.cite`
  (the citation *is* the answer), the v1 **and v2** commitment reads (S4 contract
  7.3: a v2 Commitment is exactly the v1 keys plus five references), a legacy
  Intelligence artifact (`rpt_`) read or listed under `report_id` (golden-pinned
  through the compact facade; `records.cite` still cites it), and
  `project_documents.*` (already carry PDI-3's own `citation` string).
* **ChatLLM presentation.** `records.cite` is shown under its own `citations`
  feature in the compact gateway, never `lineage` (a ChatLLM client sees no
  lineage feature, S3.1).
* **`records.cite`** (new, `chatllm-data-v36`): 1-50 unique record ids in, one
  `{record_id, citation, status}` per id out, `status` `cited` or `unavailable`.
  A read under `record_lineage_read`, `DATA_REQUIRED`, no switch.
* **Generated outputs**: the meeting-prep document (`prep_render_v3`: evidence
  records are their citations; run, plan and query ids are not printed), the
  meeting and standup notebook subject, standup list row sources, and the context
  packet's PULSE excerpt. `tests/architecture/test_generated_outputs_cite_records.py`
  fails if one emits a bare id. Prep evidence is resolved under the
  **submitting client's** grants: an email it may not read is named by its kind
  alone, never by its subject or sender.
* **Not server-built, so not cited (scanned instead):** the typed transcription
  pages and the Plaud summary pages print only what the client submitted
  (`notebooks.transcription.submit` -- every printed field, `item_id`, `row`,
  `project` and `person` included -- and the meeting note), and a report's
  content is the client's own digest-sealed bytes that my-pa stores and serves
  verbatim (it renders no report). Each is covered by the submission scan in
  section 3, and unit tests pin that the pages print no id the scan did not see.

### 2.1 `unavailable` leaks nothing

An id that does not exist, belongs to another Principal, is internal-only, or
whose governing read is not served or not granted to a remote caller resolves to
the same neutral `unavailable`. A caller cannot tell those apart.

## 3. Client-submitted text (`MY_PA_CITATION_ENFORCEMENT`)

Only a **connected (remote) client's** submission is scanned: the operator CLI
and the local web gateway are never scanned or refused.

Text submitted through `reports.publish`, `reports.update`, `reports.commit`,
`prep.run.submit`, `meetings.create`, `meetings.update`,
`notebooks.transcription.submit`, `files.write_text`, `documents.create` and
`documents.revise` is scanned before the write. Report content sent as
`gzip+base64` is decoded first and its body scanned. Text assembled from chunks
is scanned once assembled, before anything is written: `reports.transfer.finalize`
(the staged content's body; a publish or update that names the finalized
transfer is therefore not scanned again) and a text-kind file upload
(`files.upload.finalize`, and a native-handle upload, for a `.md`, `.markdown`,
`.txt` or `.text` path of at most 4 MiB that decodes as UTF-8).

Never scanned: machine formats -- a document whose media type is JSON, CSV, TSV,
YAML or XML (its title still is), a `files.write_text` path ending `.json`,
`.jsonl`, `.csv`, `.tsv`, `.yaml`, `.yml` or `.xml` -- and report JSON `data`.

**The detector** (`BARE_ID`, `find_bare_ids`): a *citable* kind's prefix, `_`,
then 24-64 lowercase hex characters, not part of a longer word. An internal-only
kind is never flagged (it has no citation to ask for). Only the id that opens a
well-formed citation is exempt -- an id written inside a citation's human part
(`[cmsg_… | see tsk_…]`) is flagged, as is one preceded by `\`. An id inside a
URL (`https://…/meetings/mtg_…`) is not flagged.

| Value | Behaviour |
| --- | --- |
| `warn` (**default**) | The write proceeds; its answer gains `citation_warning`: `{code: "bare_record_id", bare_record_ids: [{record_id, citation}], truncated}` (at most 10 ids; `citation` is `null` when unavailable). |
| `refuse` | Nothing is written (no domain row, version, record event or idempotency receipt). The answer is an error: a `ProblemDetail` with code `invalid_request`, `safe_details: ["bare_record_id"]` and the extension `bare_record_ids: [{record_id, citation}]` (the first 10; each `record_id` a my-pa id and each `citation` that id's own one-line citation or `null`), so the client can resubmit with the citations. |
| `off` | No scan. |

The refusal extension is the one place a public error names record ids: each
is an id the client itself submitted, and its citation is resolved under the
client's own grants (the label `records.cite` would answer it). The
`ProblemDetail` contract test admits the field only in that shape.

A citation lookup that fails (on a read or in this scan) never fails the
request: it runs in a savepoint, is logged by error type only, and the answer
is uncited.

Logs carry counts only, never the ids or text. Set it in the gateway's
environment and restart; an unknown value fails settings validation at start.

**Known gaps** (documented, not scanned): a text-kind upload over 4 MiB; a
file upload whose path is not one of the prose suffixes above; an approval-mode
workspace's pending change is scanned when it is staged, not again when the
operator applies it.

## 4. Operator steps

1. Apply migration `8775d17c3ec0` (audit vocabulary: `records.cite`, 372
   capabilities; downgrade refuses while `records.cite` audit rows exist).
2. Deploy, then plan and apply `chatllm-data-v36` for ChatLLM, ChatGPT, Grok and
   Claude alike (grant parity), as in
   [`remote-mcp-cloudflare.md`](remote-mcp-cloudflare.md).
3. Leave `MY_PA_CITATION_ENFORCEMENT` at `warn`; move to `refuse` only after the
   clients' warnings are clean.

**Rollback:** set `MY_PA_CITATION_ENFORCEMENT=off`; revoke the `records.cite`
grant. The migration's downgrade refuses once the capability has been used.
