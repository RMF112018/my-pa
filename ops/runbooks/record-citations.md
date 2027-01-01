# Record citations (WP-CITE)

**UNEXECUTED / OPERATOR-GATED.** Nothing here has been run against the canonical
database or the NAS. Applying migration `8775d17c3ec0` and applying the
`chatllm-data-v36` grants are operator steps; this document authorizes neither.

## 1. The rule

Owner, 2026-12-31: a citation is readable, shows no id "or alike", and is formed the same in all
content made by or with My PA's records. This replaces the forms of 2026-12-10 and 2026-12-11.

One table, `src/my_pa/domain/common/citation.py` (`CITATION_FORMATS`), gives two things:

* the **visible text**, a sentence for a person: `Email from Alice Smith at 9:14 AM on 12/30/2026
  with subject Crane schedule`;
* the **tag**, `[<record id> | <visible text>]`, only for text that is handed in to My PA. The
  stored text keeps it, so the record can be found again. What is shown, drawn or printed has the
  visible text alone.

A read gives a connected client both, as `citation` and `citation_tag`. A stored text with tags
(`body_markdown`, `brief_markdown`) comes as it is stored and, beside it, as `body_for_reading` or
`brief_for_reading`: the same text without ids. A general report (`reports.read`) keeps its body
in the sealed `content`; its `body_for_reading` stands beside that. An id without words is said by
its record, or as its kind and "record not available".

### 1.0 The text for every connected assistant

ChatLLM, ChatGPT, Grok and Claude have this one text in their instructions, word for word
(`application.citations.CLIENT_RULE`; a test compares):

> Name every My PA record the way My PA does. To a person, show its `citation` word for word,
> for example: Email from Alice Smith at 9:14 AM on 12/30/2026 with subject Crane schedule.
> Never show an id, a `citation_tag`, a web address or a file path. In text you submit to My PA
> (reports, meeting preps, notes, documents), write the `citation_tag` instead, unchanged: My PA
> keeps the id and never shows it. If a read gives no citation, ask `records.cite`. If that has
> none either, say in plain words what the record is, and make up no name, date or time. To show
> a stored text, use its `body_for_reading` or `brief_for_reading` when it has one.

### 1.1 Field rules

* Dates are `mm/dd/yyyy` and times `h:mm AM`, both in **America/New_York**.
* A sender is who the **From line** names: the one active contact with that address (a shared
  mailbox under its own name), else the one contact the mail is linked to, if the mail has no other
  sender address, else the one name Meetings gave the address, else the address itself. A merged
  contact has the name of the one it was merged into. "An unnamed sender" is only for no sender.
* A name or subject that holds a record id is said without it; signs without a width, and those
  that turn the direction of the text, are left out.
* The time of an email is the time it was **received**. Where My PA has only the sent time it says
  "sent at"; where it does not know which one it has, "dated" and the day.
* **The short form**: page 1 of a prep in the coded layout has no dates. There a source is named in
  the same words without its time and date, `Email from Alice Smith with subject Crane schedule`, and
  the details of the same notebook have the full form. `without_moment` makes it; nothing else does.
* What is not known is said ("at an unknown time", "without a title"). Nothing is made up.
* At most **240 characters**: the longest text is shortened and ends in `…`; a date and the words
  of the sentence never are.
* A tag has at most **512 characters** with its escapes; a longer one is cut in its words.
* A recorded fact is said in words, a time in it as New York time.
* In a tag, `\` becomes `\\`, `|` becomes `\|`, `[` and `]` become `\[` and `\]`.

### 1.2 Formats

| Id prefix | Example |
| --- | --- |
| `cap_` | Captured note yyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy… of 07/14/2026 |
| `cmt_` | Commitment Return the submittal |
| `cst_` | Constraint Steel shop drawings |
| `conv_` | Conversation Site walk of 07/14/2026 |
| `mdoc_` | Document Scope letter |
| `cmsg_` | Email from Alice Example at 9:05 AM on 07/14/2026 with subject Weekly look-ahead |
| `nbrd_` | Handwritten notes in the notebook OAC of 07/14/2026 |
| `mser_` | Meeting series Weekly OAC |
| `mtg_` | Notes from the meeting OAC meeting at 9:05 AM on 07/14/2026 |
| `org_` | Organization Example Builders |
| `ent_` | Person Ana Example |
| `per_` | Person Ana Example |
| `mprep_` | Prep for the meeting OAC meeting at 9:05 AM on 07/14/2026 |
| `prj_` | Project SYN-001 Riverside Phase 2 |
| `kasr_` | Recorded fact <at most 80 characters> |
| `mem_` | Relationship note Prefers mail |
| `rpt_` | Report Daily brief of 07/10/2026 |
| `isnp_` | Report RFI log of 07/01/2026 for project SYN-001 |
| `grpt_` | Report Weekly report of 07/10/2026 |
| `sact_` | Schedule activity A1010 Pour slab, project SYN-001 |
| `spub_` | Schedule with data date 07/01/2026, project SYN-001 |
| `csg_` | Signal of 07/14/2026 on the constraint Steel shop drawings |
| `sit_` | Situation Crane delay |
| `stls_` | Standup list TBR list of 07/14/2026 |
| `stsg_` | Standup signal of 07/14/2026 on Crane permit |
| `tsk_` | Task Send the RFI log |
| `tli_` | Timeline entry Met on site of 07/14/2026 |
| `mtr_` | Transcript of the meeting OAC meeting at 9:05 AM on 07/14/2026 |
| a Meeting in the calendar | Invitation to the meeting OAC meeting at 9:05 AM on 07/14/2026 |
| the open items of a project | the project's list of open items |
| a file | `File Gate log.pdf, page 4`; its tag is `[file: <address> \| ...]` or `[<drive>/<item> \| ...]` |

`per_` and `org_`, conversations and timeline entries have a format and no lookup yet, and a
relationship memory stays behind its own plane's rules: all are `unavailable`. An archived capture
is `unavailable`; a capture's text is never shown.

### 1.3 Texts from before 2026-12-31

A tag with words such as `email_<subject>_<sender>_<date>` stays as it is stored. When it is shown,
the record gives the new words, also for a tag in a table (`\|`) and for one of several records;
where it cannot be read, the old words are said in the new form if they can be read in one way only,
else as they are, without their underscores. A prep plan whose project documents still have the old
`citation` (with an address) is made new once, at its next read. No stored text is
rewritten and no delivered notebook is replaced.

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

### 1.4 At the install

* **Delivered notebooks** are not drawn, sent or marked again: what decides is the digest of the
  prep and the Meeting (`input_digest`), which this change leaves as it was. Pen notes, their
  transcription and the summary pages are read and written from the notebook's own PDF.
* **An upload cut short by the install** that did land is held (`modified_remote`), as after any
  restart, and never written over.
* **A notebook that is prepared and not yet delivered** is drawn at its next try, in the new words.
* **Preps with layout codes** in the prep service: the digest of the accepted renderer changes
  (it now covers the citation table too), so `MY_PA_NOTEBOOK_EDITIONS_TEMPLATE_SHA256` and
  `..._RENDERER_SHA256` are set again from the installed image (`notebooks` preflight). Until then
  one that waits is held (`another_template_sha256` or `another_renderer_sha256`), and goes out
  by itself afterwards. One that was sent stays as it is.
* **The daily report's notebook**: a body without tags is drawn exactly as before, so a report
  drawn before is not changed. One that was checked before the install is prepared once more: the
  composer has a new number (`tbr-daily-composer/3`).
  **An email that the producer worded itself never costs a day's report.** The line is printed with
  `(source wording not checked)` behind it, in the evidence columns of the action tables too (from
  `tbr-daily-composer/4` on; `/3` marked only the source's own line). The producer's `body` names
  all such lines at once under `emails_not_as_cited`, in its answer and in `PREFLIGHT.json`, with the
  wanted wording. It then ends with 3: its files are written and may be used, or the lines are put
  right and it is run again.
  What the earlier action list gave says so itself ("Earlier action list, DATE: ...") and is
  printed as it stands, without the mark: that list has no sender, time and subject to cite.
* **The text of section 1.0 goes to the four assistants at the same time as the install.** Until
  one has it, it follows the old one and writes `citation`, the words without the id, in text that
  it hands in. **The link to the record is then lost for good**: My PA does not look for the record
  behind such a sentence, because two mails can have the same one. The text itself reads well, and
  page 1 of a notebook drops such a sentence where it can be told from the text: in brackets, after
  "Source:", or at the end of an item, behind the full stop, bracket, comma, semicolon or dash that
  ends what the item says. "Answer Email from ..." stays whole, also with a colon. Only the ones with
  a date in their form are known (emails, meetings, transcripts, preps, handwritten notes). A heading
  is never touched, and the text of a key topic that is nothing but a citation stays. A subject has no sign at its end, so an email whose subject holds a colon, a semicolon, a
  comma or a dash (after "RE:" or "FW:") stays: a line too much is better than a fact lost. Tags that
  they copy from older texts still work and get a warning.

The SCI dossier keeps ids in its text. It is material for a model and is checked by those ids;
it is not for the owner to read.

## 2. Where citations appear

* **Read answers.** Each read in `CITED_READS`
  (`src/my_pa/application/citations.py`) carries `citation` and `citation_tag` beside each
  citable record's own id field, resolved in one bulk lookup under the caller's
  own authorization -- for a **connected (remote) client only**. An operator
  surface (the CLI and the local web gateway the Reports/Work UI reads through)
  is answered uncited: the web BFF decodes strict shapes, and
  `tests/database/test_reports_manual_parity.py` pins that the gateway and the
  facade differ by the citations alone. The pages themselves show a report's text
  and a note version without ids (`web/src/lib/content/source-tags.ts`). Not cited: `capabilities.get` (no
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
  `{record_id, citation, citation_tag, status}` per id out, `status` `cited` or `unavailable`.
  A read under `record_lineage_read`, `DATA_REQUIRED`, no switch.
* **Generated outputs**: the meeting-prep document (`prep_render_v3`: evidence
  records and files are their citations; no code, address, run, plan or query id is printed), the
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
| `warn` (**default**) | The write proceeds; its answer gains `citation_warning`: `{code: "bare_record_id", bare_record_ids: [{record_id, citation_tag}], truncated}` (at most 10 ids; `citation_tag` is `null` when unavailable). A tag with the words of before 2026-12-31 is listed under `old_citation_tags`; alone, with the code `old_citation_words`. It is only ever a warning. |
| `refuse` | Nothing is written (no domain row, version, record event or idempotency receipt). The answer is an error: a `ProblemDetail` with code `invalid_request`, `safe_details: ["bare_record_id"]` and the extension `bare_record_ids: [{record_id, citation_tag}]` (the first 10; each `record_id` a my-pa id and each `citation_tag` that id's own one-line tag or `null`), so the client can resubmit with the tags. |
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

**Known limits of the words** (review of 2026-12-31, for later): the time of an old email tag is
called received although it may have been the sent time, when its record cannot be read; a report's
name is the slug of its file; the answer of `files.write_text` and `notebooks.transcription.submit`
names sender and subject in `citation_warning`, and the interaction log keeps that answer; a client
with only the mail grant is shown a sender's name that My PA knows from contacts or Meetings.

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
