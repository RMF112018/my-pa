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
| mail message (`cmsg_`) | `email_<subject>_<sender>_<date>_<time>` |
| meeting (`mtg_`) | `notes_<title>_<date>_<time>` |
| transcript (`mtr_`) | `transcript_<meeting title>_<date>_<time>` |
| task (`tsk_`) | `task_<title>` |
| PULSE snapshot (`isnp_`) | `pul_<project number>_<report name>_<published date>` |
| entity, person, organization (`ent_`, `per_`, `org_`) | `entity_<display name>_<type>` |
| project (`prj_`) | `project_<number>_<name>` |
| constraint (`cst_`) | `constraint_<project number>_<title>` |
| commitment (`cmt_`) | `commitment_<title>` |
| knowledge assertion (`kasr_`) | `knowledge_<statement, at most 80>` |
| report (`rpt_`), intelligence artifact (`grpt_`) | `report_<title>_<date>` |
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

**Pending approval** (defaults shipped, wording not yet ruled):
managed document `document_<title>`, situation `situation_<title>`,
relationship memory `memory_<title, at most 80>`, standup list snapshot
`standup_list_<title>_<as-of date>`. Conversations and timeline items have a
format but no lookup yet, so they always resolve `unavailable`; a relationship
memory has a format but is never looked up here (it stays behind its own
plane's visibility rules), so it is `unavailable` too.

Read answers never gain a `citation` inside a sealed document: a key named
`manifest`, `content` or `data`, or any key with a `<key>_sha256`, `_digest` or
`_hash` sibling, is left byte-for-byte as the handler built it.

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
  own authorization. Not cited: `capabilities.get` (no records),
  `records.lineage` (lineage nodes, a strict contract), `records.cite` (the
  citation *is* the answer), the v1 commitment reads (strict-client contract),
  and `project_documents.*` (already carry PDI-3's own `citation` string).
* **`records.cite`** (new, `chatllm-data-v36`): 1-50 unique record ids in, one
  `{record_id, citation, status}` per id out, `status` `cited` or `unavailable`.
  A read under `record_lineage_read`, `DATA_REQUIRED`, no switch.
* **Generated outputs**: the meeting-prep document (`prep_render_v3`: evidence
  records are their citations; run, plan and query ids are not printed), the
  meeting and standup notebook subject, standup list row sources, and the context
  packet's PULSE excerpt. `tests/architecture/test_generated_outputs_cite_records.py`
  fails if one emits a bare id.

### 2.1 `unavailable` leaks nothing

An id that does not exist, belongs to another Principal, is internal-only, or
whose governing read is not served or not granted to a remote caller resolves to
the same neutral `unavailable`. A caller cannot tell those apart.

## 3. Client-submitted text (`MY_PA_CITATION_ENFORCEMENT`)

Text a client submits through `reports.publish`, `reports.update`,
`reports.commit`, `prep.run.submit`, `meetings.create`, `meetings.update`,
`notebooks.transcription.submit`, `files.write_text`, `documents.create` and
`documents.revise` is scanned for bare record ids (`BARE_ID`: a known id prefix,
`_`, then 24-64 lowercase hex characters, not already inside a well-formed
citation).

| Value | Behaviour |
| --- | --- |
| `warn` (**default**) | The write proceeds; its answer gains `citation_warning`: `{code: "bare_record_id", bare_record_ids: [{record_id, citation}], truncated}` (at most 20 ids; `citation` is `null` when unavailable). |
| `refuse` | Nothing is written; the answer is `{outcome: "refused", code: "bare_record_id", bare_record_ids: [...], truncated}` so the client can resubmit with the citations. |
| `off` | No scan. |

Logs carry counts only, never the ids or text. Set it in the gateway's
environment and restart; an unknown value fails settings validation at start.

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
