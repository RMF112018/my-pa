# Local model runtime and the shared vector index (WP-LMR-1)

**UNEXECUTED / OPERATOR-GATED.** Nothing here is switched on by merging. The
switch defaults off, and no capability, MCP tool or HTTP route reads the index
yet.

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
files are not indexed yet. The per-kind rules live in
`infrastructure/persistence/embedding_chunks.py`.

## 2. Configuration

| Setting | Default | Meaning |
| --- | --- | --- |
| `MY_PA_LOCAL_MODEL_ENABLED` | `false` | Adds the `vector_index` step to the `cycles` plane. When it is on, `MY_PA_LOCAL_MODEL_URL` is required. |
| `MY_PA_LOCAL_MODEL_URL` | empty | The runtime's base URL: `http(s)://host:port`, with no path, query or credentials. |
| `MY_PA_LOCAL_MODEL_EMBED_MODEL` | `qwen3-embedding:0.6b` | The vector model. Rows are keyed by model name, so changing it re-embeds everything under the new name. Every pass deletes the rows of any other model name. This happens even while the Mac is asleep, so searches see an emptier index until re-embedding catches up. |
| `MY_PA_LOCAL_MODEL_JUDGE_MODEL` | `gpt-oss:20b` | The judgement model. Nothing in WP-LMR-1 calls it. |
| `MY_PA_LOCAL_MODEL_JUDGE_THINK` | `low` | The reasoning level sent to the judgement model: `low`, `medium` or `high`. `off` sends `false`, for models that accept only a boolean. |
| `MY_PA_LOCAL_MODEL_TIMEOUT_S` | `60` | The timeout for one model call. |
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
