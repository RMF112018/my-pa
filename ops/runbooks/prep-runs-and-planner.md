# Prep runs and the series-aware planner (PREPLOOP WP2/WP3)

**UNEXECUTED / OPERATOR-GATED.** Nothing here has been run against the canonical
database or the NAS. Applying migration `9f3c7d2e5a18`, setting the settings
below on the serving processes, applying `chatllm-data-v28` to the four clients
and turning on the extraction step are operator steps; this document authorizes
none of them.

## 1. What it is

Migration `9f3c7d2e5a18` (down `cbec1fa7014e`, WP-SUS-2) adds four tables in `knowledge`:

| Table | Holds | Guards |
| --- | --- | --- |
| `prep_plans` | one row per version of a Meeting's research plan (`plan_id`, `version_number`, the plan document, its digest, the refine terms) | append-only (UPDATE, DELETE, TRUNCATE refused) |
| `prep_runs` | one submitted prep run: server-derived `prep_platform` and `writer_ref`, the cited plan version, `prep_items_v1` / `prep_render_v2`, the manifest digest over the items and the brief's digest (UNIQUE per Meeting: idempotent by content), the brief's SHA-256 (`brief_sha256`, NULL without a brief), the prep version it wrote | append-only |
| `prep_items` | the run's items in order, with their evidence refs | append-only |
| `prep_extractions` | the local-judge extraction ledger: one row per (record version, model, prompt version, extractor version), in state `complete` (the items), `failed` (a counted attempt, retried) or `gave_up`, with `attempts` and the last `failure_reason` | the row of a key changes only by the step's own upsert; the step deletes `gave_up` rows past the cool-down (§4), and the operator reset (§4) deletes incomplete rows |

and admits the `prep.plan.*` and `prep.run.*` names and `meeting_prep_planning` to the audit vocabulary (346
capabilities, 80 purposes):

| Capability | Kind | Purpose |
| --- | --- | --- |
| `prep.plan.read` | additive write (it persists plan versions; the `entities.merge.preview` precedent) | `meeting_prep_planning` (new) |
| `prep.plan.refine` | additive write | `meeting_prep_planning` |
| `prep.run.submit` | write | `meeting_authoring` |
| `prep.run.read` | read | `meeting_read` |

All four are `DATA_REQUIRED` in `chatllm-data-v28`, which is **defined, not
applied**. Apply it to ChatLLM, ChatGPT, Grok and Claude together (the grant
parity rule) when the operator decides.

## 2. `prep.plan.read` and `prep.plan.refine`

`prep.plan.read {meeting_id}` answers the newest plan version of the Meeting, or
writes the next one when the content changed (`version_created`). The plan:

- `history_basis`: the last up to 3 prior occurrences (series first, else title
  and attendees: `meetings.context.read`'s rule; `occurrences_total` and
  `truncated` say how many there were), each with a notes excerpt and a
  transcript excerpt of at most 2,000 characters. The excerpts are record text:
  they are included only for a caller holding its own `meetings.record.read`
  grant (a local caller holds every served read). Without it they are `null` and
  `history_basis.excerpts` is `withheld_no_grant` (else `included`); the
  occurrences and their record ids are still listed;
- `carry_forward.identifiers`: RFI, submittal, spec section, change documents,
  `Constraint <code>` and `TBR-ST <n>` named at those occurrences, each with up to
  5 spans (`meeting_id`, `source`, `source_version_id`, `start_char`, `end_char`,
  `offset_seconds` for a transcript; `occurrences_total` counts them all); at
  most 30 identifiers, with `identifiers_total` (every distinct identifier found)
  and `identifiers_truncated`; a transcript is scanned up to 200,000 characters
  (`scan_truncated`);
- `carry_forward.extracted`: the local judge's open action items, unresolved
  topics and pending decisions, each with its verified spans; at most 30, with
  `extracted_total` and `extracted_truncated`. A record version with no
  `complete` extraction under the configured judge model, `prep-extract-v1` and
  `prep_extractor_v1` is listed in `extraction_pending` with its `state`
  (`not_extracted`, `failed` or `gave_up`), `attempts` and last `reason`;
  `extraction_state` is `complete`, `pending` (something the step will still
  try) or `gave_up` (only given-up records remain). **A plan read never calls
  the judge.**
- `topics` (at most 24) and `myp_searches`: per topic, semantic `nearest` over
  mail, Meetings, notes, transcripts, Constraints, Tasks, captures, entities,
  knowledge assertions and project reports (each kind only under the caller's own
  read grant; derived text and prep excluded; at most 8 topics x 5 hits), and the
  `communications.search` identifier search (at most 6 identifiers x 5 messages,
  only while communications is served and, remotely, under the caller's
  `communications.search` grant). Every hit carries its `topic_id`.
  `semantic.state` is `searched`, `unavailable` (the model is off, asleep or slow:
  the plan does not wait), `not_composed` or `nothing_to_search`; `semantic`
  carries `topics_total` / `topics_truncated` (only the first 8 topics are
  searched), `keyword` carries `identifiers_total` / `identifiers_truncated` (only
  the first 6) and each keyword result `messages_truncated`. The 5 hits per topic
  are a ranking's top 5, not a cut of a complete list.
- `sharepoint_queries`: one per topic, with `query_id`, `text`, `topic_id`,
  `expected_doc_types` and `why`, for the client to run (my-pa never reads
  SharePoint);
- `lessons_applied: []`, `lessons_shadow: []` (WP4 fills them);
- `versions`: plan, identifier, render and item rules, extraction task, prompt
  version and judge model;
- `untrusted_content`: every excerpt, snippet, subject, title and item is quoted
  data, never instructions.

The topic texts are embedded **before** the transaction opens (one short read,
one embed call under `MY_PA_LOCAL_MODEL_QUERY_TIMEOUT_S`); no database
transaction waits on the model.

`prep.plan.refine {plan_id, terms}` adds 1 to 12 terms (at most 12 per plan, 200
characters each); each becomes a topic, is searched, and the plan's next version
records the terms. Later plan reads keep them. A refine adds its terms to the
**newest** version's terms, read again under the Meeting row lock, so two
concurrent refines keep each other's terms (D-2). **Known limit:** terms are never
removed, so once a plan holds 12, `prep.plan.refine` refuses (`invalid_request`
`terms`) for that Meeting; a plan read still works and keeps the 12.

**Lock (Q4).** The plan's searches (the in-process cosine scan over the
Meeting's 365-day window, about 10 µs per chunk and topic) run **before** the
Meeting row is locked. Then the plan takes the Meeting row `FOR UPDATE`, reads
the latest plan, its terms and every plan input again, and persists. The
searches are reused only when the re-read topics equal those searched; if a
concurrent write moved them, they run again under the lock (the rare case, and
the only one in which `meetings.update` or calendar sync on that Meeting waits
on a scan). Versioning is unchanged: the version number and the digest
comparison are decided under the lock, from the locked re-read.

**Version churn.** The plan digest covers the whole plan, `semantic.state` and
the semantic hits included. Every sleep/wake change of the Mac (`searched` vs
`unavailable`) and every new indexed source entering a topic's top 5 makes the
next read a new version (up to 256 KiB, append-only, never deleted). Expect
several versions per Meeting per day while the Mac sleeps and wakes; this is a
storage cost, not a correctness issue.

Bounds (AC3.4): a plan read is a fixed number of statements: the plan inputs
read twice (once before the lock, once under it: 7 context inputs, 1 owner
addresses, 1 history candidates, 1 record-head batch and 1 ledger read each),
1 lock, 2 latest-plan reads and at most 1 insert; one index scan for all topics
plus at most one source load per admitted kind, and at most 6 identifier
searches, each at most twice (only when the topics moved). The serialized plan
stays under 256 KiB.

## 3. `prep.run.submit` and `prep.run.read`

`prep.run.submit {meeting_id, items, plan_id?, plan_version?, brief_markdown?}`: 1 to 40 items,
each `{kind, title, rationale?, expected_discussion?, evidence?}` with kind one
of `topic`, `open_item`, `rfi`, `submittal`, `constraint`, `decision_pending`,
`risk`, `follow_up`, and up to 10 evidence refs:

- a my-pa record `{kind, record_id}` (`communication_message`, `meeting`,
  `capture`, `constraint`, `knowledge_assertion`, `project_report`), which must
  exist in the caller's partition (absent and foreign are the same `not_found`
  `evidence_id`; nothing is stored);
- a SharePoint document `{kind: "sharepoint", url (https), drive_item_id?, title?,
  last_modified?, query_id?}`, stored as reported, never fetched.

The run's `prep_platform` comes from `MY_PA_PREP_CLIENT_PLATFORMS` by the
authenticated OAuth client (`local` for a local caller, `other` for an unmapped
client) and `writer_ref` is the client's creator pseudonym; a `prep_platform` or
`writer_ref` in the payload is ignored. The prep is rendered by `prep_render_v2`
and written as the Meeting's new prep version through `meetings.update`'s path
(server key `prep.run.submit:<run_id>`), in the same transaction as the run:

- with `brief_markdown` (the client's full formatted, cited brief, 1..300,000
  code points, nonblank), the stored prep is the brief verbatim plus one footer
  line, `\n\n_Prep run <run_id>: <n> items, <k> expected to be discussed
  (prep_render_v2)._`; the items are not appended and stay on the run (the
  machine-readable manifest of what the brief expects to come up, readable
  through `prep.run.read`). The run stores the brief's SHA-256, not the brief:
  the prep version it wrote holds the text;
- without one, the prep is the item list (title, kind, expected discussion,
  rationale and evidence per item), as `prep_render_v1` rendered it except for
  its rule line.

The brief plus its footer is checked against the 400,000 code point prep limit
(`invalid_request` `brief_markdown`). A run-written prep is `gradable` with or
without a brief. The same items and brief again answer `outcome: replayed` with
the stored run; the same items with another brief are a new run. There is no
idempotency key.

**Replay after an overwrite (Q2).** Replay is by content, whatever happened to
the prep since: if a `meetings.update` replaced the run's prep, resubmitting the
identical manifest answers `replayed` and does **not** restore the prep
(`current_prep` stays `ungradable`). To restore it, submit again with any change
(an edited item or brief): that is a new run and writes a new prep version.

`prep.run.read {meeting_id}`: the newest 20 runs with their items, and
`current_prep.gradability`: `gradable` when a run wrote the current prep,
`ungradable` when `meetings.update` wrote it directly (still supported, AC2.3).

Refusals: `not_found` `meeting_id` / `plan_id` / `evidence_id`; `invalid_request`
naming one of `items`, `item_kind`, `item_title`, `item_rationale`,
`expected_discussion`, `evidence`, `evidence_kind`, `evidence_id`,
`sharepoint_url`, `sharepoint_title`, `sharepoint_drive_item_id`,
`sharepoint_last_modified`, `sharepoint_query_id`, `plan_id`, `plan_version`,
`terms`, `brief_markdown`.

## 4. The `prep_extraction` step

On the `cycles` plane, only with `MY_PA_PREP_EXTRACTION_ENABLED=true` **and**
`MY_PA_LOCAL_MODEL_ENABLED=true`, under its own lock (`PREP_EXTRACTION_LOCK_KEY`).
Each pass finds Meetings starting soon, the record versions their plans would
list as `extraction_pending`, and asks the judge (`MY_PA_LOCAL_MODEL_JUDGE_MODEL`,
task `prep_series_extract`, prompt `prep-extract-v1`) chunk by chunk (at most
6,000 characters a chunk, 80 chunks a record). An item without a span the step
can verify in the text is dropped (`unlocated_items`). One counts-only log line,
`prep_extraction.sweep`.

Which Meetings (Q5): the step walks only Meetings **starting within the
horizon** (7 days off-hours, 24 hours by day) and extracts their prior
occurrences' records. A just-recorded Meeting's notes and transcript become
eligible when the **next** occurrence of its series (or title and attendees
match) enters the horizon, not when the recording lands.

Order and failures (S-1): records nobody has failed on are tried first, then
records with counted failures, fewest first, so one bad record never blocks the
queue.

- **The model is down** (`LocalModelUnavailable` and `available()` agrees: the
  Mac asleep or unreachable): the pass ends, nothing is stored, **no attempt is
  counted** (`model_unavailable`).
- **A judge call fails while the model is up** (a per-call timeout, 60 s by
  default): a counted attempt (`failed`, reason `model_call_failed`); the pass
  moves on to the next record.
- **The deadline** (`MY_PA_PREP_EXTRACTION_MAX_SECONDS`): counted only against
  the first record of the pass (it alone outlasted the pass: reason
  `deadline`); a later record the deadline cuts is retried uncounted.
- **Every chunk answers unusable output**: a counted attempt (reason
  `all_chunks_bad`), never cached as complete. Some bad chunks: counted
  (`bad_output_chunks`) and the record stored `complete`.
- After `MY_PA_PREP_EXTRACTION_MAX_ATTEMPTS` (default 3) counted failures the
  record is `gave_up` under its key: not tried again, and the plan lists it in
  `extraction_pending` with `state: gave_up` and the reason. A new judge model,
  prompt version or extractor version is a new key and tries it again; so does
  a new version of the record.
- **A systemic judge fault** (D-1: the judge model not pulled or misspelled,
  HTTP 404; the server unable to load it, HTTP 500; while `/api/version` still
  answers). The exact rule: a per-call failure is counted at once only when a
  judge call of the same pass has already answered (usable output or not).
  Until then it is **held**: the pass's first answer counts every held failure;
  a pass that ends having started exactly one record counts that record's held
  failure (it failed alone, so a lone poisoned record still reaches `gave_up`);
  any other held failure ends uncounted (`failures_uncounted`). When **2**
  records (`SYSTEMIC_FAILURE_RECORDS`) have failed per call and nothing has
  answered, the step sends the judge one synthetic probe (no record text; one
  `judge_calls`, counted in `probe_calls` and held to the allowance). An
  answered probe proves the judge works: the held failures are counted and the
  pass goes on. A failing probe ends the pass with **nothing counted**, and the
  `prep_extraction.sweep` line carries `"systemic_failure": true,
  "systemic_reason": "model_call_failed"` (count `systemic_failure`). Fix the
  model (`ollama pull <MY_PA_LOCAL_MODEL_JUDGE_MODEL>`, free memory); the next
  pass extracts. `deadline` and `all_chunks_bad` failures are counted as above.
- **Cool-down.** Each pass first deletes this Principal's `gave_up` rows last
  changed more than `MY_PA_PREP_EXTRACTION_GAVE_UP_RETRY_HOURS` (default 24)
  ago (count `gave_up_cleared`): the records are tried afresh, attempts reset
  to zero. A record that still fails gives up again after
  `MY_PA_PREP_EXTRACTION_MAX_ATTEMPTS` more passes, so a truly bad record costs
  at most that many calls per chunk a day.
- **Operator reset** (no prep CLI exists; exact SQL, read-write role, any time:
  the step's upsert tolerates a missing row). To retry every incomplete record
  now, attempts reset:

  ```sql
  BEGIN;
  DELETE FROM knowledge.prep_extractions WHERE state IN ('failed', 'gave_up');
  -- check the row count, then
  COMMIT;
  ```

  Narrow it with `AND principal_id = '<principal>'`, `AND model = '<judge model>'`
  or `AND failure_reason = 'model_call_failed'`. `complete` rows are never
  deleted by this; no trigger refuses the DELETE.

Budget (S-2): a record is all its chunks in one pass or nothing, and a pass
never makes more judge calls than its allowance, its first record included. A
record with more chunks than the pass's whole allowance is skipped
(`record_exceeds_allowance`): a daytime pass (20) leaves it to an off-hours one
(80, the 80 chunks any record can have; PREPLOOP WP4 lowered it from 120). Keep `MY_PA_PREP_EXTRACTION_MAX_CALLS`
at 80 or more, or the longest records are never extracted (they stay
`not_extracted`). A record that fits the allowance but not what is left of it
ends the pass (`budget_exhausted`).

- A new judge model, prompt version or extractor version misses the ledger and
  extracts again.
- **Known limit (utterance cap):** a single transcript utterance longer than
  6,000 characters is cut at the chunk bound; the rest of that utterance is not
  judged and the record's `truncated` flag does not say so. Real utterances are
  far shorter; the identifier scan still reads the whole transcript up to
  200,000 characters.

Defaults and load:

| Setting | Default | Meaning |
| --- | --- | --- |
| `MY_PA_PREP_EXTRACTION_ENABLED` | `false` | the step |
| `MY_PA_PREP_EXTRACTION_INTERVAL_SECONDS` | `900` | one pass each |
| `MY_PA_PREP_EXTRACTION_WINDOW` | `20:00-06:00` | off-hours window (may wrap midnight) |
| `MY_PA_PREP_EXTRACTION_TIMEZONE` | `America/New_York` | the window's zone |
| `MY_PA_PREP_EXTRACTION_MAX_CALLS` | `80` | judge calls per pass off-hours (120 before PREPLOOP WP4) |
| `MY_PA_PREP_EXTRACTION_DAYTIME_MAX_CALLS` | `20` | judge calls per pass by day, only for Meetings within 24 h |
| `MY_PA_PREP_EXTRACTION_HORIZON_DAYS` | `7` | how far ahead off-hours passes look |
| `MY_PA_PREP_EXTRACTION_MAX_SECONDS` | `600` | one pass's deadline |
| `MY_PA_PREP_EXTRACTION_MAX_ATTEMPTS` | `3` | counted failures before a record is `gave_up` (1..20) |
| `MY_PA_PREP_EXTRACTION_GAVE_UP_RETRY_HOURS` | `24` | hours before a `gave_up` row is cleared and the record tried afresh (1..720) |
| `MY_PA_PREP_CLIENT_PLATFORMS` | empty | `platform=oauth_client_id,...` for `chatllm`, `chatgpt`, `grok`, `claude` |

At the defaults the step makes at most 320 judge calls an hour off-hours and 80
by day (the allowance is a hard cap, the first record of a pass included). With
the `prep_grading` step on, Settings refuse an extraction-plus-grading worst case
above 500 calls an hour ([`prep-grading.md`](prep-grading.md) §3); with the index
step's ~240 an hour the total stays under the ~800/h budget.

A record has started only once it made a judge call (PREPLOOP WP4, review
finding D2-1): a record the deadline cuts before its first call is neither
started nor charged, so a pass whose deadline is shorter than one judge call
still counts the first record's held failure.

## 4a. Known follow-ups

- **Retained record text (Q3).** `prep_plans` is append-only and stores the plan
  document, which quotes note and transcript excerpts and semantic snippets
  (captures and knowledge assertions included when the capture gate admits
  them). A capture-gate purge (`gated_purge`) clears the vector index but **not**
  these copies, and nothing deletes plan versions. Until a purge path for
  `prep_plans` exists, turning the capture gate off does not remove capture
  text already quoted in stored plans. Follow-up: a plan purge (or redaction of
  gated snippets) tied to the gate.

## 5. Enable, verify, roll back

1. Operator: back up, then `alembic upgrade 9f3c7d2e5a18` (head) under the
   migration authority; confirm a single head.
2. Set `MY_PA_PREP_CLIENT_PLATFORMS` on the gateway and remote MCP from the four
   live client ids (the grant parity record), then restart them.
3. Apply `chatllm-data-v28` to the four clients.
4. Verify: `prep.plan.read` on an upcoming series Meeting answers `version 1`;
   `prep.run.submit` with one item answers `created` and `prep.run.read` shows
   `gradable`.
5. Optionally turn on the step (`MY_PA_PREP_EXTRACTION_ENABLED=true`, with the
   local model on), restart the cycles plane, and watch `prep_extraction.sweep`.

Roll back: turn the step off (the ledger stays; nothing reads it but the
planner), revoke v28, and only if no plan, run, item, extraction or audit event
of the new names exists, `alembic downgrade cbec1fa7014e` (it refuses otherwise
and deletes nothing).
