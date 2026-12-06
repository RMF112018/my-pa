# Local model runtime and the shared vector index (WP-LMR-1, WP-LMR-2, WP-LMR-3)

**UNEXECUTED / OPERATOR-GATED.** Nothing here is switched on by merging. The
switch defaults off. One capability reads the index: `knowledge.semantic_search`
(WP-LMR-2, section 7), which answers `unavailable` while the switch is off in the
process that serves it.

## 1. What it does

WP-LMR-1 adds the following pieces:

- **The port.** `contracts/local_model.py` defines `LocalModelPort` with three
  calls: `available()`, `embed(request)` and `judge(request)`. Every result carries
  its model, prompt version and runtime version.
- **The adapter.** `infrastructure/local_model/ollama.py` implements the port
  against an Ollama runtime over HTTP, using the standard library only.
  Redirects are refused. A timeout, a refused connection or an HTTP error makes
  the model `unavailable`. A malformed answer is `bad output`, and a judgement
  is asked for once more before it is given up.
- **The index.** `knowledge.embedding_chunks` holds one row per chunk of one
  source version under one model. Each vector is L2-normalised little-endian float32 `bytea`
  (`4 * dims` bytes, enforced by a CHECK). There
  is no vector extension and no ANN index, and the application scores the
  vectors.
- **The sweep.** `application/embedding_sweep.py` runs as the `vector_index` step
  of the `cycles` worker plane, on its own advisory lock. Each pass:
  - First, without needing the model, deletes three sets of rows: those of the
    owner-gated kinds while their gate is off, those under any model other than
    the configured one, and those of sources that have vanished (under every
    model).
  - Then, if the model answers, re-embeds new and changed source versions, within
    an item budget and a time budget shared fairly between kinds. When a model
    call fails while a fresh probe says the model is up, the batch is halved
    until the failing source stands alone. Only that source is skipped and
    counted as `sources_failed`, with `failed.<reason>`.
  - Logs one `vector_index.sweep` line with counts only.
- **The purge.** With `MY_PA_LOCAL_MODEL_ENABLED` off and
  `MY_PA_LOCAL_MODEL_INDEX_CAPTURES` off, the same interval and lock run a
  model-free purge of the gated kinds' rows instead (`vector_index.purge`). It
  runs whenever the `cycles` plane runs for another switch, so turning the
  index off never leaves capture or assertion rows behind.

The indexed sources are mail, meetings, meeting notes and prep, current meeting
transcripts, constraints, tasks, captures, entities, knowledge assertions,
intelligence artifacts and schedule activities. Managed documents and workspace
files are not indexed yet. Calendar protocol mail (subjects starting `Accepted:`,
`Declined:`, `Tentative:`, `Canceled:`, `Invitation:`, `Updated invitation:` or
`Meeting Forward Notification:`) is never indexed: the meeting itself is, and those
messages outranked substantive mail in searches. Rows indexed before that rule are
removed by the next sweep (`sources_removed`). The per-kind rules live in
`infrastructure/persistence/embedding_chunks.py`.

## 2. Configuration

| Setting | Default | Meaning |
| --- | --- | --- |
| `MY_PA_LOCAL_MODEL_ENABLED` | `false` | Adds the `vector_index` step to the `cycles` plane. When it is on, `MY_PA_LOCAL_MODEL_URL` is required. |
| `MY_PA_LOCAL_MODEL_URL` | empty | The runtime's base URL: `http(s)://host:port`, with no path, query or credentials. |
| `MY_PA_LOCAL_MODEL_EMBED_MODEL` | `qwen3-embedding:0.6b` | The vector model. Rows are keyed by model name, so changing it re-embeds everything under the new name. Every pass deletes the rows of any other model name. This happens even while the Mac is asleep, so searches see an emptier index until re-embedding catches up. |
| `MY_PA_LOCAL_MODEL_JUDGE_MODEL` | `gpt-oss:20b` | The judgement model, used by the semantic constraint signals pass (section 8) and stored on every signal it writes. |
| `MY_PA_LOCAL_MODEL_JUDGE_THINK` | `low` | The reasoning level sent to the judgement model: `low`, `medium` or `high`. `off` sends `false`, for models that accept only a boolean. |
| `MY_PA_LOCAL_MODEL_TIMEOUT_S` | `60` | The timeout for one model call. |
| `MY_PA_LOCAL_MODEL_QUERY_TIMEOUT_S` | `10` | The deadline for embedding one `knowledge.semantic_search` query (1 to 20). |
| `MY_PA_LOCAL_MODEL_INDEX_INTERVAL_SECONDS` | `900` | How often the sweep runs. |
| `MY_PA_LOCAL_MODEL_INDEX_MAX_ITEMS` | `2000` | The most sources one pass embeds. |
| `MY_PA_LOCAL_MODEL_INDEX_MAX_SECONDS` | `120` | The time budget for one pass. |
| `MY_PA_LOCAL_MODEL_INDEX_CAPTURES` | `false` | **OWNER-GATED (P00-OD-006; owner ruled 2026-12-05 to include, production sets `true`).** Indexes captures and knowledge assertions. See section 2.1. |

### 2.1 Captures and knowledge assertions are owner-gated

Capture versions carry `processing_policy=local_only` with "no model call"
wording, under open decision **P00-OD-006**. The owner has not ruled whether the
Mac reached over the tailnet counts as local. Knowledge assertions derive from
captures, so they follow the same gate.

While `MY_PA_LOCAL_MODEL_INDEX_CAPTURES` is `false`, the default:

- the sweep neither selects nor embeds either kind;
- every pass deletes whatever the index holds for them, under any model. This
  happens even when the model is asleep, and the pass logs it as
  `gated_chunks_removed`.

**Owner ruling, 2026-12-05:** include captures and knowledge assertions. The
owner's own Mac, reached over Tailscale, counts as local for P00-OD-006.
Production sets `MY_PA_LOCAL_MODEL_INDEX_CAPTURES=true` at deploy. The code
default stays `false`, so any other deployment, and any deployment without the
setting, still excludes them.

## 3. Reachability: Tailscale and a sleeping Mac

The runtime is the owner's Mac, which the NAS reaches over the tailnet. Point
`MY_PA_LOCAL_MODEL_URL` at the Mac's tailnet address, for example
`http://100.x.y.z:11434`. Ollama must listen on that interface
(`OLLAMA_HOST=0.0.0.0:11434`), and the Mac's firewall must admit the NAS.

When the Mac is asleep, off the tailnet or has Ollama stopped, the probe answers
`down`. That answer is cached for 60 seconds. The pass is then a counted skip:
`{"skipped_unavailable": 1}`. It reads nothing, writes nothing and raises
nothing. If the Mac goes away mid-pass, the pass stops and logs
`model_unavailable`. Batches already written stay written, and the next pass
continues from where this one stopped. Nothing queues or retries in a tight
loop.

## 4. Enable

1. Apply the migration `d6e0505b3e2e`. It is additive: one table and one index.
2. On the Mac, pull the models: `ollama pull qwen3-embedding:0.6b` and
   `ollama pull gpt-oss:20b`.
3. Set `MY_PA_LOCAL_MODEL_ENABLED=true` and `MY_PA_LOCAL_MODEL_URL` in the
   `cycles` worker's environment, then recreate that worker.
4. Watch the first passes for `vector_index.sweep` lines. The `budget_exhausted`
   count shows that the backlog is still draining.

## 5. Rollback

- **Stop the sweep:** set `MY_PA_LOCAL_MODEL_ENABLED=false` and recreate the
  worker. The rows stay, and nothing reads them.
- **Remove the index:** downgrade one revision. This drops the table, which is
  derived and can be rebuilt from its sources.

## 6. Residuals

- `nearest()` reads every candidate vector and scores it in Python. At 25,000
  rows of 1,024 dimensions, with float32 `bytea` storage, it measured about
  0.8 s locally across all kinds and about 0.2 s for one kind. There is no
  in-process cache.
- The optional smoke test runs only when `MY_PA_LOCAL_MODEL_SMOKE_URL` is set:
  `tests/unit/test_local_model_smoke.py`.

## 7. Semantic search (WP-LMR-2)

`knowledge.semantic_search` (profile `chatllm-data-v26`, purpose
`semantic_search_read`, read-only, no switch of its own) embeds the query and
returns the best chunk of each source, ordered by cosine score:

- **Input:** `query` (required, at most 2,000 characters), `source_kinds`
  (optional; absent is every kind), `project_id`, `from_utc` / `to_utc`
  (`item_time`, from inclusive, to exclusive), `include_derived` (default
  `false`), `limit` (default 10, at most 25).
- **Output:** `hits` of `{source_kind, source_id, chunk_no, score, snippet,
  item_time, project_id, locator}`, plus `model`, `searched_kinds`,
  `excluded_kinds` (`{source_kind, reason}`) and `stale_dropped`.

### 7.1 Per-kind admission

A grant on `knowledge.semantic_search` admits no source on its own. Each kind is
searched only while this build serves the kind's own read capability and, for a
caller with a grant set (every remote client), the caller holds that capability
for one of its permitted purposes. A requested kind that fails either test is
listed in `excluded_kinds` and is not an error. A remote transport with no grant
set admits no kind.

| source_kind | Read capability required |
| --- | --- |
| `communication_message` | `communications.read` |
| `meeting` | `meetings.read` |
| `meeting_note` | `meetings.read` (it discloses the current note head) |
| `meeting_prep` | `meetings.read` (it discloses the current prep) |
| `meeting_transcript` | `meetings.record.read` |
| `constraint` | `constraints.read` |
| `task` | `tasks.read` |
| `capture` | `capture.read` |
| `entity` | `entities.get` |
| `knowledge_assertion` | `knowledge.assertions.read` (a remote caller never sees a `withheld_remote` assertion: the index read filters it out, so it neither takes a candidate place nor counts in `stale_dropped`) |
| `intelligence_artifact` | `reports.read` |
| `schedule_activity` | `schedule_p6_activities.list` |
| `managed_document` | `documents.read` (not indexed yet: always `not_indexed`) |
| `file` | `files.preview` (not indexed yet: always `not_indexed`) |

Exclusion reasons: `not_indexed`, `not_served` (the build does not serve the
read, for example communications off), `not_granted`.

### 7.2 Query embedding and snippets

The query is embedded exactly as a chunk is indexed: the raw text, no
instruction prefix, by `MY_PA_LOCAL_MODEL_EMBED_MODEL`. Only rows of that model
are compared. Kind, Project, time and derived are filtered in SQL before any
vector is read.

The index stores no text. Each hit's chunk is rebuilt from the source's current
version with the index's chunker and checked against the stored `text_digest`.
A hit whose source is gone, whose version has moved on, or whose chunk no
longer matches is dropped and counted in `stale_dropped`. Snippets are at most
400 characters.

### 7.3 Unavailable

With no local model composed (the switch off), a probe that says the Mac is
down, or an embed call that fails or times out, the answer is `unavailable`
with safe details `local_model` and `use_keyword_search`.

The query embed has its own deadline, `MY_PA_LOCAL_MODEL_QUERY_TIMEOUT_S`
(default 10 s, at most 20 s). It is kept well below the remote MCP call
deadline of 30 s, so a sleeping Mac or a cold model load answers `unavailable`
rather than running the call out as `internal_error`. The sweep's
`MY_PA_LOCAL_MODEL_TIMEOUT_S` does not apply to it. Each search first takes a
fresh availability probe (at most 3 s), so a Mac that has gone to sleep since
the last probe fails fast. The query is embedded before the request opens its
database transaction, so no pooled connection waits on the model. A caller
without the search grant never wakes the model. The client then uses the keyword
searches: `communications.search`, `meetings.search`, `constraints.search`,
`tasks.search` and `knowledge.assertions.search`.

### 7.4 Serving it from the remote MCP container

The search runs in the process that serves the request, not in the `cycles`
worker. The remote MCP container (`my-pa-mcp-remote`) therefore needs the same
settings as the worker:

- `MY_PA_LOCAL_MODEL_ENABLED=true`
- `MY_PA_LOCAL_MODEL_URL` (the Mac's tailnet address)
- `MY_PA_LOCAL_MODEL_EMBED_MODEL` (the same model the worker indexes with)

The container is already on the egress network that reaches the tailnet. Write
these into its compose overlay and recreate it. The other `MY_PA_LOCAL_MODEL_*`
index settings do nothing there. A restricted MCP database profile never
composes the search.

Then apply revision `21384d55cef8`, which admits the capability and its purpose
to the audit vocabulary, and grant `knowledge.semantic_search` with purpose
`semantic_search_read` to the four clients (standing grant-parity rule).


## 8. Semantic constraint signals (WP-LMR-3)

**UNEXECUTED / OPERATOR-GATED.** The switch defaults off and needs revision
`52622d5f6336`.

The title rules of the constraint signals sweep (`constraint_signal_v3`, about 56%
precision and 23% recall when measured) cannot flag mail that concerns an open
Constraint without naming its title. The semantic pass adds a second reader for
recall. It writes `semantic` signals into the same `constraint_signals` table, and
they are reviewed through the same `constraint_signals.list` and
`constraint_signals.review` as the title rules' signals.

### 8.1 What one pass does

The pass runs on the `cycles` plane, inside the `vector_index` step, straight after
each index pass and under the same lock and interval (default every 900 s). It never
runs inside the communications poll, so it cannot delay a mail slot. One pass:

1. Removes undecided semantic signals of an older rule version, prompt version or
   judge model whose message has left the 45-day window. This step needs no model.
2. Reads candidate messages, newest first. A message is a candidate only when all
   of these hold:
   - it falls inside the window;
   - its current text version is in the index under `MY_PA_LOCAL_MODEL_EMBED_MODEL`;
   - it has not been judged under the current versions and text.

   It must also be **linked to a Project that still has an open Constraint**. A
   message is linked when it, or another message in its conversation, already
   carries an undismissed `match` signal of that Project. This is the conversation
   link the title rules already establish; no subject pattern is involved. The old
   Fitness Center / `N302602` subject filter from the comparison run is gone.
   Unlinked mail is neither judged nor marked, so it is picked up once a link
   appears. The pass does not use sender, recipient or entity linkage, because the
   title rules have none to reuse.
3. Skips, and marks as `skipped`, calendar protocol mail and the owner's own
   digests (`Constraints Log Update`, `Daily Brief` and the others). These are the
   same two rules the index uses.
4. For each linked Project:
   - reads the message's stored vectors (the message is never sent to the model
     to be vectorised again) and ranks the Project's open Constraints by cosine;
   - asks the judge about the five nearest. The judge uses prompt `csig-judge-v2`
     (the comparison run's prompt v2), `MY_PA_LOCAL_MODEL_JUDGE_MODEL` with
     `MY_PA_LOCAL_MODEL_JUDGE_THINK`, temperature 0, `num_ctx` 8192 and JSON
     output. It is shown each Constraint's code, the first line of its
     description and at most 300 characters of its latest status, then the
     subject and the cleaned body, cut to 3,500 characters. The prompt names the
     Project and up to five of the Principal's other Projects, so it can tell the
     judge that mail about another project does not count.
5. Records a signal (score 60, reason `semantic_judge`, `signal_source=semantic`,
   with `judge_model` and `prompt_version`) for each code the judge returns that was
   among the five it was shown. Any other code is dropped and counted as
   `unknown_codes_dropped`.

Each message is written in one transaction: its signals, the retirement of its own
undecided semantic signals that the judge no longer names, and its scan row in
`constraint_semantic_scans`.

**One pair, one row.** An item and a Constraint share a single signal row,
whichever reader flagged them first:

- a pair the title rules already hold, or one a person has confirmed or dismissed,
  is left untouched (`signals_unchanged`), so a dismissal stays permanent;
- title-rule evidence for a pair takes over an undecided semantic row, turning it
  into `signal_source=rule`;
- a title-rule rescan never deletes a semantic signal, and a semantic rescan never
  deletes a title-rule signal.

**Rescans.** A new `semantic_v1` rule version, prompt version or judge model, or
changed message text, makes the pass judge the message again. An undecided
semantic signal is then refreshed or retired, and a decided one is never changed.

### 8.2 Configuration

| Setting | Default | Meaning |
| --- | --- | --- |
| `MY_PA_CONSTRAINT_SEMANTIC_SIGNALS_ENABLED` | `false` | The kill switch. It requires `MY_PA_LOCAL_MODEL_ENABLED`; without it, settings refuse to load. |
| `MY_PA_CONSTRAINT_SEMANTIC_SIGNALS_MAX_MESSAGES` | `60` | The most messages one pass judges (1 to 1,000). |
| `MY_PA_CONSTRAINT_SEMANTIC_SIGNALS_MAX_SECONDS` | `240` | The time budget for one pass (10 to 3,600). The pass stops at the first message boundary after it. |

Links come from the title rules, so the pass finds nothing unless
`MY_PA_CONSTRAINT_SIGNALS_ENABLED` is also on, in the communications poll.

### 8.3 Throughput and backfill

The comparison run judged 238 messages in 9.5 minutes with `gpt-oss:20b` and
think `low` on the owner's M4 Pro, about 2.4 s per message, and about 3 s with
cold loads. Budget about 3 s per judged message. The defaults therefore judge 60
messages in about 180 s, well inside the 240 s cap. At one pass per 900 s
interval, that is up to about 240 messages an hour while the Mac is awake. Only
linked mail is judged, so backfilling the window takes a few passes, not days. A
`budget_exhausted` count means the backlog is still draining.

### 8.4 What the log says

Each pass logs one line:

`{"event": "constraint_signals.semantic", "rule_version": "semantic_v1", "prompt_version": "csig-judge-v2", "model": ..., "counts": {...}}`

The counts are:

| Count | Meaning |
| --- | --- |
| `messages_judged` | Messages judged in this pass. |
| `judgements` | Judge calls that returned an answer. |
| `signals_created` / `_refreshed` / `_unchanged` | What happened to each signal the judge named. `_unchanged` covers pairs the title rules hold and decided pairs. |
| `signals_retired` | Undecided semantic signals the judge no longer names. |
| `signals_expired` | Undecided semantic signals of an older version whose message left the window. |
| `unknown_codes_dropped` | Codes the judge returned that were not among the five shown. |
| `skipped_calendar` / `_derived` / `_no_candidates` | Messages marked as deterministic skips. |
| `skipped_unlinked` / `_not_indexed` | Messages left unmarked; they are read again later. |
| `judge_bad_output` | Unreadable answers. The message is marked `bad_output` and judged again on later passes, at most 3 times under one version. |
| `budget_exhausted` | The pass stopped at its message or time budget. |
| `skipped_unavailable` / `model_unavailable` | See section 8.5. |
| `run_failed` | Anything else went wrong. The step still completes. |

### 8.5 What "unavailable" looks like

When the Mac is asleep, off the tailnet or has Ollama stopped, the pass logs
`{"skipped_unavailable": 1}` before it judges anything. It reads candidates, but it
writes nothing except the expiry. If the Mac goes away mid-pass, the line counts
`model_unavailable: 1`. Messages already written stay written, the message being
judged is not marked, and the next interval judges it again. Neither case fails
the step or touches the communications poll.

### 8.6 Enable

1. Apply revision `52622d5f6336`. It is additive: three columns on
   `constraint_signals`, one more reason code, and the `constraint_semantic_scans`
   table.
2. Pull the judge model on the Mac: `ollama pull gpt-oss:20b`.
3. On the `my-pa-cycle-scheduler` service, which already has the local-model
   settings and the egress overlay, set
   `MY_PA_CONSTRAINT_SEMANTIC_SIGNALS_ENABLED=true` (see
   `ops/nas/remote/compose.constraint-semantic-signals.remote.example.yml`).
   Then recreate the scheduler.
4. Watch the `constraint_signals.semantic` lines. To list only semantic signals,
   read `constraint_signals.list` and keep entries with
   `signal_source == "semantic"`. Each carries
   `judge: {model, prompt_version}`.

### 8.7 Rollback

- **Stop flagging:** set `MY_PA_CONSTRAINT_SEMANTIC_SIGNALS_ENABLED=false` and
  recreate the scheduler. Existing signals stay, and the title rules are
  unaffected.
- **Remove the rule's rows:** delete the undecided semantic signals and the
  ledger. Decided rows are a person's decisions and stay:

  ```sql
  DELETE FROM knowledge.constraint_signals
   WHERE signal_source = 'semantic' AND state = 'new';
  DELETE FROM knowledge.constraint_semantic_scans;
  ```

- **Remove the schema:** downgrade one revision. The downgrade deletes undecided
  semantic signals itself. It refuses with `restrict_violation`, deleting
  nothing, while any semantic signal is confirmed or dismissed.
