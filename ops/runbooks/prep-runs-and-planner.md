# Prep runs and the series-aware planner (PREPLOOP WP2/WP3)

**UNEXECUTED / OPERATOR-GATED.** Nothing here has been run against the canonical
database or the NAS. Applying migration `9f3c7d2e5a18`, setting the settings
below on the serving processes, applying `chatllm-data-v27` to the four clients
and turning on the extraction step are operator steps; this document authorizes
none of them.

## 1. What it is

Migration `9f3c7d2e5a18` (down `361d8c179150`, WP-SUS-1) adds four tables in `knowledge`:

| Table | Holds | Guards |
| --- | --- | --- |
| `prep_plans` | one row per version of a Meeting's research plan (`plan_id`, `version_number`, the plan document, its digest, the refine terms) | append-only (UPDATE, DELETE, TRUNCATE refused) |
| `prep_runs` | one submitted prep run: server-derived `prep_platform` and `writer_ref`, the cited plan version, `prep_items_v1` / `prep_render_v2`, the manifest digest over the items and the brief's digest (UNIQUE per Meeting: idempotent by content), the brief's SHA-256 (`brief_sha256`, NULL without a brief), the prep version it wrote | append-only |
| `prep_items` | the run's items in order, with their evidence refs | append-only |
| `prep_extractions` | the local-judge extraction ledger, UNIQUE over (record version, model, prompt version) | inserted only |

and admits the four `prep.` names and one purpose to the audit vocabulary (343
capabilities, 78 purposes):

| Capability | Kind | Purpose |
| --- | --- | --- |
| `prep.plan.read` | additive write (it persists plan versions; the `entities.merge.preview` precedent) | `meeting_prep_planning` (new) |
| `prep.plan.refine` | additive write | `meeting_prep_planning` |
| `prep.run.submit` | write | `meeting_authoring` |
| `prep.run.read` | read | `meeting_read` |

All four are `DATA_REQUIRED` in `chatllm-data-v27`, which is **defined, not
applied**. Apply it to ChatLLM, ChatGPT, Grok and Claude together (the grant
parity rule) when the operator decides.

## 2. `prep.plan.read` and `prep.plan.refine`

`prep.plan.read {meeting_id}` answers the newest plan version of the Meeting, or
writes the next one when the content changed (`version_created`). The plan:

- `history_basis`: the last up to 3 prior occurrences (series first, else title
  and attendees: `meetings.context.read`'s rule), each with a notes excerpt and a
  transcript excerpt of at most 2,000 characters;
- `carry_forward.identifiers`: RFI, submittal, spec section, change documents,
  `Constraint <code>` and `TBR-ST <n>` named at those occurrences, each with up to
  5 spans (`meeting_id`, `source`, `source_version_id`, `start_char`, `end_char`,
  `offset_seconds` for a transcript); at most 30 identifiers; a transcript is
  scanned up to 200,000 characters (`scan_truncated`);
- `carry_forward.extracted`: the local judge's open action items, unresolved
  topics and pending decisions, each with its verified spans; a record version not
  yet extracted under the configured judge model and `prep-extract-v1` is listed
  in `extraction_pending` and `extraction_state` is `pending`. **A plan read never
  calls the judge.**
- `topics` (at most 24) and `myp_searches`: per topic, semantic `nearest` over
  mail, Meetings, notes, transcripts, Constraints, Tasks, captures, entities,
  knowledge assertions and project reports (each kind only under the caller's own
  read grant; derived text and prep excluded; at most 8 topics x 5 hits), and the
  `communications.search` identifier search (at most 6 identifiers x 5 messages,
  only while communications is served and, remotely, under the caller's
  `communications.search` grant). Every hit carries its `topic_id`.
  `semantic.state` is `searched`, `unavailable` (the model is off, asleep or slow:
  the plan does not wait), `not_composed` or `nothing_to_search`.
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
records the terms. Later plan reads keep them.

Bounds (AC3.4): a plan read is a fixed number of statements (1 lock, 7 context
inputs, 1 owner addresses, 1 history candidates, 1 record-head batch, 1 ledger
read, 1 latest plan, at most 1 insert), one index scan for all topics plus at
most one source load per admitted kind, and at most 6 identifier searches. The
serialized plan stays under 256 KiB.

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

- `LocalModelUnavailable`: the pass ends; the record in hand is not stored and is
  retried next pass.
- `LocalModelBadOutput`: the chunk is counted (`bad_output_chunks`) and skipped;
  the record is stored.
- A new judge model or prompt version misses the ledger and extracts again.

Defaults and load:

| Setting | Default | Meaning |
| --- | --- | --- |
| `MY_PA_PREP_EXTRACTION_ENABLED` | `false` | the step |
| `MY_PA_PREP_EXTRACTION_INTERVAL_SECONDS` | `900` | one pass each |
| `MY_PA_PREP_EXTRACTION_WINDOW` | `20:00-06:00` | off-hours window (may wrap midnight) |
| `MY_PA_PREP_EXTRACTION_TIMEZONE` | `America/New_York` | the window's zone |
| `MY_PA_PREP_EXTRACTION_MAX_CALLS` | `120` | judge calls per pass off-hours |
| `MY_PA_PREP_EXTRACTION_DAYTIME_MAX_CALLS` | `20` | judge calls per pass by day, only for Meetings within 24 h |
| `MY_PA_PREP_EXTRACTION_HORIZON_DAYS` | `7` | how far ahead off-hours passes look |
| `MY_PA_PREP_EXTRACTION_MAX_SECONDS` | `600` | one pass's deadline |
| `MY_PA_PREP_CLIENT_PLATFORMS` | empty | `platform=oauth_client_id,...` for `chatllm`, `chatgpt`, `grok`, `claude` |

At the defaults the step makes at most 480 judge calls an hour off-hours and 80
by day; with the index step's ~240 an hour the total stays under the ~800/h
budget.

## 5. Enable, verify, roll back

1. Operator: back up, then `alembic upgrade 9f3c7d2e5a18` (head) under the
   migration authority; confirm a single head.
2. Set `MY_PA_PREP_CLIENT_PLATFORMS` on the gateway and remote MCP from the four
   live client ids (the grant parity record), then restart them.
3. Apply `chatllm-data-v27` to the four clients.
4. Verify: `prep.plan.read` on an upcoming series Meeting answers `version 1`;
   `prep.run.submit` with one item answers `created` and `prep.run.read` shows
   `gradable`.
5. Optionally turn on the step (`MY_PA_PREP_EXTRACTION_ENABLED=true`, with the
   local model on), restart the cycles plane, and watch `prep_extraction.sweep`.

Roll back: turn the step off (the ledger stays; nothing reads it but the
planner), revoke v27, and only if no plan, run, item, extraction or audit event
of the new names exists, `alembic downgrade 361d8c179150` (it refuses otherwise
and deletes nothing).
