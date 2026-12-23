# My PA native document register (WP-NIX-1 to WP-NIX-5)

**UNEXECUTED / OPERATOR-GATED.** Nothing here has been run against the canonical
database or the NAS. The following are owner steps, and this document authorizes
none of them:

* applying migrations `7c1698fa0d84` and `9d4e1b6a2c70`;
* registering or enabling a root;
* granting the two reads;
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

## 7. Rollback

* `ec898bdc44f6` drops both catalog tables (their rows are a copy of the
  owner's file; reload it after a re-upgrade). Classifier v2 code without the
  tables would fail its pass, so roll the image back first.
* `9d4e1b6a2c70` downgrades only while no audit event names either read.
* `7c1698fa0d84` downgrades only while no native root exists and every
  extraction job's project is registered.
* Neither of those two downgrades deletes rows.
