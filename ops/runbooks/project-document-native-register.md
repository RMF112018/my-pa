# My PA native document register (WP-NIX-1 to WP-NIX-7, EIX-2)

**UNEXECUTED / OPERATOR-GATED.** Nothing here has been run against the canonical
database or the NAS. The following are owner steps, and this document authorizes
none of them:

* applying migrations `7c1698fa0d84`, `9d4e1b6a2c70`, `be18c51d7e0f` and
  `f2d04ef568b7` (WP-NIX-6: the extractor CHECKs admit `heif` and `appdata`),
  EIX-1's `c7e4a1d9b263`, EIX-2's `3f2f8e7a54d9` and EIX-1b's `8b3d5f1e9c27`
  (provisional identifiers);
* registering or enabling a root;
* granting the two reads, and EIX-2's two (`chatllm-data-v40`);
* unpausing `my-pa-remote-mcp-my-pa-cycle-scheduler-1`;
* setting any `MY_PA_PDI_*` switch;
* setting `MY_PA_LOCAL_MODEL_CAPACITY_URL`.

## 1. Purpose

The owner decided on 2026-12-22 that My PA indexes and enriches the **complete
owner-defined NAS corpus** for its own clients. This is independent of the
producer's SharePoint INDEX and ENRICHMENT files, which serve non-My-PA users.
The register is database records, not a workspace file.

The native passes run on the NAS in the `cycles` plane and call the Mac's local
model only when work is waiting:

* mirror (WP-PDI-9);
* extraction and OCR (WP-PDI-10);
* classification (WP-PDI-11).

## 2. Roots

A **native root** is a directory of a files workspace registered for a project
the Principal owns. It needs no PDI registration, registry, sync receipt or
INDEX. It is observed and hashed like a library mirror and is never reconciled,
so it never holds a binding.

```
my-pa-pdi-mirror register-native --project-id prj_… --root "<workspace path>" \
  --name "<label>" [--workspace mcp] [--exclude PATTERN ...] --expected-database <db>
my-pa-pdi-mirror enable --project-id prj_… --drive-id nas_… --expected-database <db>
```

* A root is stored disabled.
* Its drive id is `nas_` followed by 32 hex digits of (workspace, directory).
* A directory nested in another enabled root is skipped by the parent.
* Renaming a root's label is decisive: the root is disabled and its observations
  are forgotten.

Corpora without a natural project, such as CM Knowledge and the Daily
Intelligence attachments, need an owner-chosen My PA project (`prj_…`) as their
scope.

## 3. Reads

Two reads under `Purpose.PROJECT_DOCUMENTS_READ`. Both are scopeless, have no
switch, and treat an unowned project as `not_found`.

* `project_documents.register` returns one keyset page of records, ordered by
  (drive, path). The first page also lists every root with its per-method
  counts. Each record carries:
  * the root (kind and name) and the exact workspace path, size, version and
    SHA-256;
  * its **enrichment method**, one of `content_model`, `content_rules`,
    `content_unresolved`, `path_only`, `unsupported`, `failed` or `pending`
    (only the first two count as content);
  * the observation;
  * the newest extraction: status, coverage, pages, OCR pages, characters,
    truncation and **every recorded gap**;
  * the classification: state, status, model stage, document type, CSI
    division, and an advisory model summary.
* `project_documents.corpus_search` is a lexical search of the staged passages
  of current observed files, in native and SharePoint roots alike. It uses the
  stored `search_vector` and its GIN index from revision `9d4e1b6a2c70`. A stale
  version, a disabled root or another project's bytes never match.

Excerpts and summaries are `private_local` and are omitted from interaction
capture. Grants follow the four-client parity rule (ChatLLM, ChatGPT, Grok and
Claude) in a profile bump that the owner activates.

## 4. Size: full capture (WP-NIX-3)

* **Mirror.** No file is refused by size. `MY_PA_PDI_MIRROR_MAX_FILE_BYTES`
  defaults to the 1 TiB ceiling. A file over the pass byte budget is hashed
  alone, by a pass that has hashed nothing else, with time in proportion
  (`hash_oversize_alone`). A file refused by size under an earlier, lower bound
  is observed again.
* **Extraction.** PDFs and images are read in page windows up to
  `MY_PA_PDI_EXTRACTION_PAGED_MAX_FILE_BYTES`, which now defaults to 64 GiB. A
  file over the pass budget is read alone.
* **Open gap.** Non-paged formats (Office, text and mail) over
  `MY_PA_PDI_EXTRACTION_MAX_FILE_BYTES` (256 MiB) still wait as `deferred`
  `exceeds_file_byte_limit`. This is the memory guard of the NAS container. The
  register shows each such file with its reason.

## 5. Scheduling (WP-NIX-4)

* **Quiet windows.** `MY_PA_PDI_QUIET_WINDOWS` defaults to
  `07:50-08:40,11:50-12:40,14:50-15:40,22:50-23:40`, in
  `MY_PA_PDI_QUIET_TIMEZONE=America/New_York`. Every PDI step skips a run that
  would start inside a window (`quiet_window`), so no pass reads the corpus
  during the Mac's `com.mypa.library-sync`. An empty value turns the windows off.
* **Root priority.** `MY_PA_PDI_ROOT_PRIORITY` takes comma-separated drive ids
  in the owner's order. Proposed order:
  1. TBRR
  2. TBR Golf
  3. CM Knowledge
  4. Daily Intelligence attachments

  The mirror pass visits those roots first. Within a tier, extraction drains
  each named root's backlog in that order before serving the other roots
  round-robin. New and changed files form an earlier tier, so they still come
  first.
* **One file in flight.** Extraction reads one document at a time, and the Mac
  model is asked only when a picked job wants it. With
  `MY_PA_LOCAL_MODEL_CAPACITY_URL` set, a probe returns `{"ok": true}` only
  while the Mac has capacity. Otherwise the pass keeps its work and waits.

## 6. CSI catalog (WP-NIX-5)

Before WP-NIX-5 any six digits in a folder or file name whose first pair was a
MasterFormat division became a CSI section, so dates were classified as CSI.
Now CSI is read only against the owner's MasterFormat file, loaded into
`knowledge.masterformat_editions` / `knowledge.masterformat_codes` (migration
`ec898bdc44f6`). The code list is the owner's file and is never committed.

* A path number is a value only when the catalog holds the code **and** its
  segment corroborates it (a dotted spelling `05.4400`, a cue `Div`/`Section`/
  `Submittal #`, or a word of the code's title); otherwise it is shown to the
  model as a candidate. A dotted or cued number that also reads as a date
  (MMDDYY, YYMMDD, MM.YYYY) needs its title word too, else it is a candidate
  (WP-NIX-5b). A content heading needs a catalog code.
* The model prompt (`pdi-classify-prompt-v2`) carries a CSI reference block:
  the path's codes and the catalog entries whose titles best match the shown
  passages. A model CSI answer is kept only for a catalog code its cited
  passages print or describe by title.
* No catalog loaded: no CSI value at all.
* `pdi-classify-v2` re-classifies every document once after deploy.

Load (once per edition; a reload replaces the edition whole), from the Mac:

```sh
ssh bf-nas 'sudo -n /usr/local/bin/docker exec -i <scheduler container> \
  python -m my_pa.bootstrap.project_document_classification load-csi \
  --file - --edition masterformat-2016 --expected-database my_pa' \
  < csi_masterformat_2016_codes_and_titles.csv
```

It prints `{"edition", "source_sha256", "codes"}` (8,774 codes for the owner's
2016 file, sha256 `6562bfb4…`), or `{"refused": "csi_<code>"}` and writes
nothing. Load it before the classification step is switched back on.

## 7. What the content says: outline, types and CSI 0..N (WP-NIX-7a/7c)

Owner direction (2026-12-23): classification and CSI come from the true
contents of a document; most documents are about no single CSI code, or none
(a CV). Classifier `pdi-classify-v3` and prompt `pdi-classify-prompt-v3`:

* **Outline** (field `outline`, migration `be18c51d7e0f`): from every staged
  passage, in document order, at most 60 entries of at most 200 characters:
  e-mail `subject` and `header` lines (From, To, Cc, Date), the page or slide
  `extent`, named `unit`s (worksheets, schedule tables), archive and attachment
  `member`s, then `heading` lines (numbered, or short lines in capitals, at most
  3 per passage). Captured, method `lexical_rule`. An outline alone never makes
  a document `content_classified` and is never a model signal.
* **CSI from the body:** a catalog title printed word for word at least twice
  (punctuation between words ignored, the longest title wins) is a code, rule
  `csi.title_phrase`, confidence 0.5 to 0.75, at most 5 codes. Division 00 and
  01 titles and whole-division titles are never matched this way. Numbered
  headings (`csi.section_heading`) still apply and are not repeated.
* **Not applicable:** a document whose content shows it to be a `Resume`,
  `Policy` or `Insurance Certificate` (confidence 0.8 or more) and nothing else
  (no other type, so no printed section heading either) serves no CSI code. A
  CV or a policy is read only from a title or heading line of its own, never
  from words in running text ("installer experience", "work will resume",
  "manufacturer policy statement"). The gate deletes nothing: the codes stay
  stored and are served as `csi_withheld`.
* **New types:** `Estimate`, `Manual`, `Policy`, `Resume`, `Warranty`.
* **Register:** each row serves `doc_types` and `csi_codes` (every value, surest
  first, with confidence, method and the catalog `title`), `doc_type_outcome`
  and `csi_outcome` (`evidenced`, `none_found`, `not_applicable`, `path_only`,
  `no_content`), any gated codes as `csi_withheld`, the path's suggestions apart as `doc_type_path_hints` and
  `csi_path_hints` (a path is never the answer), and `outline` (kind, text,
  locator). `doc_type` and `csi_division` stay, as the first served value.
  Outline text is omitted from interaction capture (`text`).
* `pdi-classify-v3` re-classifies every document once when the classification
  step is switched back on (owner decision; it stays off).

## 8. Enrichment in the reads (EIX-2, PDI 7f)

Owner direction (2026-12-26): clients get **organized evidence** and do the
reasoning themselves. EIX-1's pass (`MY_PA_PDI_ENRICHMENT_*`, default off)
stores, per extraction job, a model summary with a deterministic scope line,
topics, per-chunk notes, grounded key facts (each a literal value with the exact
passage spans printing it; differing values of one subject of a single-valued
kind -- amount, date, percentage, duration, quantity, identifier -- share a
`conflict_group` and are never reconciled; several parties, places or
requirements are no conflict) and the coverage of what the model read. A part
the model cannot read after three tries does not stop the document: the rest is
read and summarised and the part stays a visible gap. EIX-2 serves them; it adds no table (migration `3f2f8e7a54d9` only admits
the two new names in the audit vocabulary).

**Currentness.** A file's enrichment is served only when its job is the current
enricher's (`pdi-enrich-v1`) job of the file's newest extraction, its
`input_marker` equals that extraction's current one, and the observation is
current (`hashed`). Otherwise the status is `stale` and **no** summary, topic,
note or fact of it is served, anywhere. A re-staged or changed file is therefore
never described by its old text.

**Status**, one per file: `enriched` (every part read and summarised),
`partial` (notes in progress, an over-cap document summarised with a visible
gap, or one summarised with parts the model could not read), `pending` (switch
on, nothing read yet), `empty` (no usable passage), `failed` (the job gave up;
like `stale`, it serves no summary, topic, note or fact), `stale` (above),
`off` (switch off and nothing stored). `MY_PA_PDI_ENRICHMENT_ENABLED` only tells `off` from `pending`: stored
current enrichment is served whether the switch is on or off.

**EIX-1b corrective (prompt `pdi-enrich-prompt-v2`, migration `8b3d5f1e9c27`).**
A synthesis whose text is refused is asked for once more under a stricter
prompt; refused again, the job rests `summary_unavailable` (every part read, its
facts stand, no summary, never `complete`; the scope line ends `; summary
unavailable`). Each job keeps `telemetry` (counts only: facts admitted,
refused, downgraded and withheld by code; passages per text-quality band; parts
per read status; summary retries). OCR'd identifiers and amounts stay in the
chunk notes as unverified and are never served (`ocr_unverified`).

**Evidence first (EIX-1c).** Review R03 (2026-12-27) found the cited quotes
right (186 of 187) and the model's reading of them often wrong (69% of facts,
32% of summaries). So every stored fact of a file that serves content (not
stale, not failed) is served by default as an **evidence item** (`evidence`):
`quote`, `locator`, `citation` (WP-CITE form), every span in `citations`, and
`kind` as a search hint only -- none of the model's subject, value, unit, date,
condition, modality or polarity. Only **structured facts** (`facts`) carry the
model's fields, each labelled `reading: "model"`, `verified: false`,
`reading_status: "unverified"`: a fact is structured when its kind is in
`MY_PA_PDI_ENRICHMENT_SERVE_KINDS` (default `identifier,date`) and its file's
family in `MY_PA_PDI_ENRICHMENT_SERVE_FAMILIES` (default every family:
`email,image,other,pdf,schedule,sheet,text,word,zip`; families follow the
extractor, csv is `text`). A structured fact is never repeated as an evidence
item. OCR'd identifiers and amounts are never stored as facts (EIX-1b), so they
are neither.

The summary, topics and section notes are model readings: withheld unless the
family is in `MY_PA_PDI_ENRICHMENT_SERVE_SUMMARY_FAMILIES` (default empty), the
block saying `withheld: ["summary"]`, `reason: unverified_reading`. A read
passing `include_model_reading: true` (register, corpus search, facts, document)
serves them for every family, labelled (`summary_reading`), and adds the model's
fields to each evidence item with the same labels. Every response serving
enrichment carries the fixed `trust` note once: quotes and locators are the
document's own text; model readings are unverified; verify against the quote.
An unknown name in a setting qualifies nothing. Stored data is kept: widening a
gate needs no re-run (it re-binds open facts and document cursors, which are
also bound to `include_model_reading`). Search is unchanged: facts and evidence
match on the subject, value, condition and quote as before and rank alike.

**Fields.**

* `project_documents.register`: each record gains `enrichment` -- `status`,
  `summary` (at most 1,500 characters), `summary_reading`, `summary_scope` (the
  deterministic coverage sentence, never model-written), `topics`, `facts` and
  `evidence` (together the first 12 by kind priority: identifier, amount, date,
  quantity, requirement, duration, percentage, party, place, other; then stored
  order), `fact_count`,
  `conflict_count`, `coverage` (tier, complete, characters, passages, sections
  and chunks read of total, and `chunks_failed`: parts the model could not
  read), `method` (`local_model`), `model`,
  `prompt_version`, `generated_at` and `label`. Every existing key is unchanged;
  `classification.summary` (the classifier's advisory summary) stays as it was.
* `project_documents.corpus_search`: each hit keeps its excerpt and gains
  `document` (`summary`, `summary_reading`, `summary_scope`, `enrichment_status`,
  `withheld`, `reason`, `label`) and `facts` and `evidence`, together up to 5 of
  the same file's facts whose subject, value, condition or quote hold every
  query group as whole tokens (`reads.parse_query`), strongest first.
  `include_enrichment: false` asks for lean hits (and no `trust`).
* `project_documents.facts` (new): the facts of the project's current
  enrichments, one ranked page split into `facts` (structured) and `evidence`,
  with `served_kinds` and `served_families`, filtered by `query`, `kind`, `drive_id`, `path_prefix` and
  `date_from`/`date_to` (on the fact's date). A number matches whatever its
  thousands separators (`1250000` finds `$1,250,000` and the reverse). Ranked:
  an identifier whose value
  is the query, then another exact value, then every query group in the value,
  then in the subject, then spread over the fact; within a tier more subject
  matches, then the newest observation, then a stable file digest and the stored
  order. Keyset paged (25, at most 50); the cursor is bound to the request, the
  caller's `project_documents.*` grants and the project's enrichment generation
  (a cursor from before a job's served content -- facts, summary or input --
  changed is `conflict`; the pass claiming and releasing jobs is not a change). It ranks at most
  5,000 candidate facts (newest observations first) and says
  `candidates_capped: true` past that; narrow the request then. Current only.
* `project_documents.document` (new; `drive_id` and exact `path` from the
  register): the register record (identity, outline, types and CSI), the summary
  with `summary_citations`, `topics`, every chunk's `sections` (these three only
  when model readings are served; passage range
  and its first and last locator, notes, each cited label's locator and
  citation, and `read`: false for a part the model could not read), all facts
  as `facts` and `evidence` (200 a page, `next_cursor`), `conflicts` grouped
  (structured facts only, unless model readings are asked), `coverage`, `gaps` (chunks
  not yet read, `unreadable_chunks`, unread passages and characters, the
  extraction's own gaps and truncation), method, model and prompt.

Each fact carries `citations` (locator, quote, passage ordinal and citation)
and `citation`, what a person reads (`File {name}, page 4`), with its
`citation_tag`. A native register file has no Graph item or web URL, so its tag is
`[{drive_id}/{path} | File {name}, page 4]`.

**Labelling.** Every served enrichment carries `label`: "cited document
passages; model readings are unverified, verify against the quote", and each
response its `trust` note. Clients cite the passages, never the summary or a
model reading, as the source.

**Privacy.** All of it is `private_local`. Interaction capture omits `summary`,
`summary_scope`, `topics`, `notes`, each fact's and evidence item's `subject`,
`value`, `unit`, `quote` and `condition`, `citation` and the corpus `excerpt`
from the stored rows of the four reads; ids, kinds, counts, locators, labels and
the fixed `trust` note are kept.

**Grants.** Both new reads are under `Purpose.PROJECT_DOCUMENTS_READ`,
scopeless, no switch, `DATA_REQUIRED` in `chatllm-data-v40`, identical for
ChatLLM, ChatGPT, Grok and Claude. The integrator applies the grants with the
profile tools (`profile-diff`, `profile-plan`, `profile-apply`); an unowned
project is `not_found` on every read.

## 9. Rollback

* `f2d04ef568b7` downgrades only while no `heif` or `appdata` job, attempt,
  passage, checkpoint or classification row exists (it refuses with
  `restrict_violation`, deleting nothing). Roll the image back first.

* `be18c51d7e0f` downgrades only while no `outline` value exists (it refuses
  with `restrict_violation`, deleting nothing). Roll the image back first:
  v3 code writes outline values.

* `ec898bdc44f6` drops both catalog tables (their rows are a copy of the
  owner's file; reload it after a re-upgrade). Classifier v2 code without the
  tables would fail its pass, so roll the image back first.
* `8b3d5f1e9c27` (EIX-1b) downgrades only while no job is, or was claimed
  from, `summary_unavailable`; it then drops `telemetry` (counts only). Roll the
  image back first.
* `3f2f8e7a54d9` (EIX-2) downgrades only while no audit event names
  `project_documents.facts` or `.document`; it deletes nothing. Roll the image
  back first.
* `9d4e1b6a2c70` downgrades only while no audit event names either read.
* `7c1698fa0d84` downgrades only while no native root exists and every
  extraction job's project is registered.
* Neither of those two downgrades deletes rows.
