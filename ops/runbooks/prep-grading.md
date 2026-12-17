# Prep grading: the local judge and the client second opinion (PREPLOOP WP4)

**UNEXECUTED / OPERATOR-GATED.** Nothing here has been run against the canonical
database or the NAS. Applying migration `4b8e1d6c2f90`, setting the settings
below on the serving processes, applying `chatllm-data-v29` to the four clients,
turning on the grading step and running the 22:00 drain are operator steps;
this document authorizes none of them.

## 1. What it is

Every gradable prep run (PREPLOOP WP2, [`prep-runs-and-planner.md`](prep-runs-and-planner.md))
whose Meeting is record-ready (it has a current transcript, PREPLOOP WP1) gets up
to two independent grades:

- **my-pa's own grade**, from the local judge (Amendment LM), written by the
  `prep_grading` cycle step (§3);
- **a client second opinion**, from a client on another platform than the one
  that prepared the run, through the `prep.review.*` capabilities (§4).

Neither grader sees the other's grade until both answered or the deadline
passed (sealing, §5). The two are then reconciled (§6).

Migration `4b8e1d6c2f90` (down `9f3c7d2e5a18`, PR-A) adds four tables in `knowledge`:

| Table | Holds | Guards |
| --- | --- | --- |
| `prep_grades` | one grade: `grader_kind` (`local_judge` or `client`), the server-derived `grader_platform` (NULL for the local judge) and `writer_ref`, the model tuple (`model`, `runtime_version`; local only), `prompt_version`, the graded transcript version, per-item verdicts (`covered`, `partial`, `not_covered`) with spans and confidence, `unanticipated` topics with spans and importance, `useful` 1..5 with reasons, counts | append-only (UPDATE, DELETE, TRUNCATE refused); partial UNIQUE per local ledger key (run, transcript version, model, prompt version) and one client grade per run |
| `prep_review_leases` | a reviewer's lease: run, writer, platform, `active` / `submitted` / `expired`, expiry | partial UNIQUEs: one active lease per run and one per writer |
| `prep_review_rulings` | the operator's ruling on a disputed run, one per run | append-only |
| `prep_grading_failures` | the step's counted failures per ledger key, `attempts`, `gave_up` | one row per key |

and admits the `prep.review*` names below and the purposes `meeting_prep_review`
and `meeting_prep_review_authoring` to the audit vocabulary (353
capabilities, 82 purposes):

| Capability | Kind | Purpose | Who |
| --- | --- | --- | --- |
| `prep.reviews.due` | read | `meeting_prep_review` (new) | the four clients |
| `prep.review.lease` | write | `meeting_prep_review_authoring` (new) | the four clients |
| `prep.review.packet.read` | read | `meeting_record_read` | the four clients |
| `prep.review.submit` | write | `meeting_prep_review_authoring` | the four clients |
| `prep.review.disputes` | read | `meeting_prep_review` | the four clients |
| `prep.review.read` | read | `meeting_prep_review` | the four clients |
| `prep.review.rule` | additive write, **operator-only**, attested to the local operator surface | `meeting_prep_review_authoring` | the operator, locally |

The six client names are `DATA_REQUIRED` with no switch in `chatllm-data-v29`
(v28 plus the six), which is **defined, not applied**. `prep.review.rule` is
excluded from every client (`UNEXPECTED_CONTROL_PLANE_GRANT`) and never remotely
published. Apply v29 to ChatLLM, ChatGPT, Grok and Claude together (the grant
parity rule) when the operator decides.

## 2. Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `MY_PA_PREP_GRADING_ENABLED` | `false` | the `prep_grading` step (with `MY_PA_LOCAL_MODEL_ENABLED`) |
| `MY_PA_PREP_GRADING_INTERVAL_SECONDS` | `1800` | one pass per interval (60..86,400) |
| `MY_PA_PREP_GRADING_MAX_CALLS` | `90` | judge calls per pass inside the off-hours window |
| `MY_PA_PREP_GRADING_DAYTIME_MAX_CALLS` | `0` | judge calls per pass outside it (none by day) |
| `MY_PA_PREP_GRADING_MAX_SECONDS` | `900` | one pass's deadline |
| `MY_PA_PREP_GRADING_MAX_ATTEMPTS` | `3` | counted failures before a ledger key gives up (1..20) |
| `MY_PA_PREP_REVIEW_DEADLINE_HOURS` | `72` | hours after a run's first grade when it unseals with one grade and closes (1..720) |
| `MY_PA_PREP_REVIEW_LEASE_MINUTES` | `45` | a reviewer lease's lifetime (5..240) |
| `MY_PA_PREP_EXTRACTION_MAX_CALLS` | `80` | lowered from 120 by this work package (§3) |

The grading step shares `MY_PA_PREP_EXTRACTION_WINDOW` (default `20:00-06:00`)
and `MY_PA_PREP_EXTRACTION_TIMEZONE` (default `America/New_York`) with
`prep_extraction`. Reviewer platforms come from `MY_PA_PREP_CLIENT_PLATFORMS`
(PR-A); a client not named there is `other` and reviews nothing, and a local
caller (stdio, CLI) is `local` and reviews nothing either (§4).
With grading on, Settings refuse `MY_PA_PREP_GRADING_MAX_CALLS` below 60 (the
calls of the longest single-group run, §3).

## 3. The `prep_grading` step and its budget

One bounded pass per interval, under its own advisory lock
(`PREP_GRADING_LOCK_KEY`), one counts-only log line `prep_grading.sweep`:

1. **Eligible runs:** record-ready, gradable (the run's prep is still the
   Meeting's current prep), not closed (no grade older than the deadline), no
   local grade under the ledger key (run, current transcript version, judge
   model, `prep-grade-v3`; `prep-grade-v1` and `-v2` grades are kept, and a run
   graded only under an earlier version is graded again under v3 while it is
   not closed and not paired or ruled; its newest local grade is the one
   reconciliation, `prep.review.read` and `prep.review.disputes` compare), not given up, and not already paired or ruled: a
   run with a local and a client grade on one transcript version, or with an
   operator ruling, is never regraded, so a new transcript version (or a new
   model or prompt) never displaces a settled or disputed pair. These exclusions are applied in the
   query before its limit, so given-up and already-graded runs never fill the
   window. Oldest Meeting first; untried runs before failed ones (fewer counted
   failures first). At most 40 runs a pass.
2. **Map-reduce per run.** The transcript is cut on utterance boundaries into
   chunks of at most 4,500 code points (at most 60; past that the grade's
   `counts.truncated` is 1). **Long utterances** (v3, JUDGEFIX2): an utterance
   longer than 4,500 code points (one stamp over a long block, as some sources
   stamp a closing segment once) is split into parts on line and sentence ends
   (between words only for a sentence longer than a part; never inside a word),
   each within the bound, each part after the first headed by the utterance's
   own stamp and `(continued)` and repeating the last two sentences of the part
   before it (at most 900 code points), so a subject cut at a part's end is
   read whole. Each part is a chunk whose one valid stamp is the utterance's,
   so a stamp cited from any part is a valid span. v2 cut such an utterance at
   4,500 code points and never showed the rest to the judge or the second
   look, uncounted. The grade's counts carry `utterances_split` (utterances
   shown in parts) and `chars_cut` (the transcript's code points no chunk
   shows: those of chunks past the 60th, plus any of the transcript past the
   read of 60 x 4,500 code points; either sets `truncated` to 1; it is 0 for
   any transcript that fits). The items are cut into groups whose block fits 2,000
   code points, so every prompt fits the 8,000-code-point judge input. Each
   (chunk, group) is one judge call, task `prep_grade_judge`, prompt
   `prep-grade-v3` (v1's prompts, unchanged): a verdict per item with the `[hh:mm:ss]` stamps that show it,
   and, from every group, the chunk's topics. The reduce keeps each item's best
   verdict over the chunks; a topic is anticipated (dropped from the
   unanticipated list) when any group matched it to an item, when another group
   of the same chunk matched the same topic, or when its stamp is a span some
   item was graded `covered` or `partial` on. Because each group phrases a
   topic on its own, unmatched topics are deduplicated on (chunk, stamp) as well
   as on text, and a topic at a (chunk, stamp) any group matched to an item is
   anticipated whatever its wording. A topic whose own text names an item of
   the run (one of its identifiers, or two of its title's words: rule
   `prep_grade_support_v1`) is anticipated too (`topics_matched_to_items`, the
   distinct ones). **Second look** (v2): after the map, each item still
   `not_covered` that some graded line supports (same rule) gets one more call
   with that item alone and an excerpt of its supporting lines, each with one
   neighbour either side, gathered across the whole transcript (so evidence on
   both sides of a chunk boundary is read together), at most 4,500 code points
   (v3: the supporting lines first, then neighbours as room allows, a line
   supporting by its own words; a part of a split utterance is a line);
   the items with the most supporting lines first, at most 8 a run
   (`second_look_calls`). An item no line supports gets none. `useful` is
   `prep_grade_useful_v1`: 1 + 4 x the mean of precision and recall, rounded half
   up.
3. **Spans.** A stamp that is not an utterance line of its chunk is dropped and
   counted (`spans_dropped`) and never stored; a `covered` or `partial` verdict
   left with no span becomes `not_covered` (`unsupported_verdicts`).
   **Support** (v2, `prep_grade_support_v1`): a `covered` or `partial` verdict
   keeps only the cited lines that name one of the item's identifiers or hold
   two of its title's words (all when it has fewer); dropped stamps are counted
   (`spans_unsupported`), and a verdict left with none becomes `not_covered`
   (`support_failed`), so a line that shares one word of an item never credits
   it. v3 checks a cited stamp against the lines that judgement was shown on
   it, not every line of the transcript on that stamp (a split utterance's
   parts share one stamp; the union of all of them would support nearly any
   item).
4. **Failure** (the extraction step's held-failure pattern). On
   `LocalModelUnavailable` the run in hand stays ungraded; a fresh availability
   check ends the pass when the model is down (`model_unavailable`, nothing
   counted). When only the call failed (`model_call_failed`) the failure is
   counted at once if any call of the pass has answered (bad output included),
   otherwise it is held and counted as soon as a later call answers; a run alone
   in its pass has its held failure counted at pass end. When two runs fail with
   no answer, one synthetic probe call decides: it answers and the held failures
   count, or it fails (`systemic_failure`) and nothing is counted
   (`failures_uncounted`). `LocalModelBadOutput` is counted (`bad_output_calls`)
   and the pass moves on. A run whose every call was bad (`all_chunks_bad`),
   more than half its calls bad (`mostly_bad`: no grade is stored), or that
   alone ran the pass out of seconds after its first judge call (`deadline`),
   is a counted failure; after `MY_PA_PREP_GRADING_MAX_ATTEMPTS` the key gives
   up. A new model or prompt version is a new key.
5. **Allowance.** A run is all its calls or nothing. Its calls are chunks x item
   groups, plus the second looks it reserves: at most 8, at most one per item,
   and never more than the largest allowance leaves after the map (so a run the
   map alone fits is never made over budget by them; unused reservations are
   not spent). One needing more than the largest allowance any pass can have
   (`MY_PA_PREP_GRADING_MAX_CALLS` or `MY_PA_PREP_GRADING_DAYTIME_MAX_CALLS`,
   whichever is larger) is recorded given up at once with reason `over_budget`
   and the calls it needs (`runs_over_budget`); each pass reopens those that now
   fit (`over_budget_reopened`). Reopening takes back only the `over_budget`
   count: a key's earlier counted attempts stand. The floor of 60 covers every single-group run (at
   most 60 chunks); a run with more items than one group holds needs up to 60 x
   groups calls, so to grade a large meeting raise `MAX_CALLS` (within the
   combined cap, §Budget) and the next pass reopens it. One that fits the
   pass's allowance but not the daytime allowance is skipped
   (`run_exceeds_allowance`); one that does not fit what is left of the pass is
   skipped (`budget_exhausted`) and the pass goes on to smaller runs behind it.

**Budget.** Extraction and grading share one judge. Off-hours at the defaults:
extraction 80 calls per 900 s (320/h) plus grading 90 per 1,800 s (180/h) is
**500/h combined**; by day extraction 20 per 900 s (80/h) and grading none.
With grading on, Settings refuse any configuration whose worst case (calls per
pass x passes per hour, rounded up) exceeds 500/h in either window. With the
index step's ~240/h the total stays under the ~800/h local-model budget.

## 4. The client second opinion

A client reviews runs prepared on **another** platform (AC4.5). Its platform and
writer come from its sign-in, never from the payload (AC4.3).

- `prep.reviews.due {}` lists up to 50 due runs, oldest Meeting first: record-ready,
  gradable, no client grade yet, not closed, prepared on another mapped platform
  (a run prepared by an unmapped client is never due: independence is
  unprovable). A Meeting with no transcript never appears (AC4.4). No grade is
  shown.
- `prep.review.lease {run_id?}` leases one run (the oldest due one without
  `run_id`). One active lease per writer (AC4.6: a second is refused
  `lease_held`; the same run again answers `held`, but only while that run is
  still due: a held lease on a run that has closed or been graded is ended
  `expired` and the call goes on to lease the next due run); one per run
  (`run_leased`); own platform `own_platform`; closed or graded `not_due`.
  **Reviewers are the mapped remote platforms only**: an unmapped client
  (`other`) and a local caller (`local`: stdio, CLI) are refused
  `platform_unmapped` and see nothing due. The exclusions (own platform,
  unmapped preparer, client-graded, closed) are applied in the query before
  its limit, so runs a reviewer can never take never fill its list. A lease
  lives `MY_PA_PREP_REVIEW_LEASE_MINUTES`; an expired lease returns the run to
  the queue.
- `prep.review.packet.read {lease_id, transcript_offset?, transcript_limit?}`:
  the items (`item_id`, `ordinal`, `kind`, `title`, `expected_discussion` only),
  one page of the transcript (each line starts with its stamp) and the notes.
  Never the rationale, evidence, brief, any grade, reconciliation or lesson.
  Everything quoted is inert data.
- `prep.review.submit {lease_id, verdicts, unanticipated?, useful, useful_reasons}`:
  every item exactly once; `covered` and `partial` cite 1..5 spans
  (`{start, end?}`, stamps of transcript lines), `not_covered` none; a span that
  names no transcript line is refused `invalid_request` `span` and nothing is
  stored (AC4.1). The lease ends `submitted`. The same grade again answers
  `replayed`; another `already_graded`. The answer is a receipt only. A submit
  refused because the run can no longer take the grade (`review_closed`,
  `already_graded`, `own_platform`, `not_due`) also ends the lease (`expired`,
  committed with the refusal), so the reviewer goes straight back to
  `prep.review.lease {}`. The capture of the submit omits its texts (topics,
  reasons).

The client prompt is `client-reviewer-prompt-v1` (kept with the PREPLOOP
manager files, not in this repository).

## 5. Sealing

`prep.review.read {run_id}` answers `state` and, once unsealed, the grades, the
item agreement, the settled verdicts and the metrics. A run is **unsealed** when
a local and a client grade exist on the transcript version it is reconciled on
(§6), or `MY_PA_PREP_REVIEW_DEADLINE_HOURS` have passed since its first grade. Sealed, the answer is `{rule, state: "sealed"}`
and nothing else -- the same with no grade or one, so it reveals neither a
grade's existence nor its time -- for the prep client and the reviewer alike
(AC4.2). Unsealed, it adds the deadline and how many grader kinds answered.

## 6. Reconciliation, disputes and rulings

Derived on every read (`prep_reconcile_v1`), never stored:

- both grades, every item the same verdict and `useful` within 1: **settled**
  (`agreement`);
- otherwise **disputed** until the operator rules;
- the deadline passed with one grade: **settled** (`single_grader`); the run is
  closed to further grades;
- a ruling: **settled** (`operator_ruling`); a ruling takes precedence over
  any grade that lands after it.

Grades pair only within one transcript version. The run is reconciled on its
current version when both kinds graded it, else on the latest version both
kinds graded (a re-versioned transcript never turns a settled or disputed pair
into `single_grader`, and a disputed run stays disputed until ruled), else on
the current version's grades. A local grade on one version and a client grade
on another are never paired: the run stays sealed until the deadline or a pair.

The local judge's topics are the settled unanticipated list. Metrics:
precision = (covered + 1/2 partial) / expected items; recall = anticipated /
(anticipated + unanticipated); usefulness = the mean of the two `useful` (the
single grader's, or the ruling's when given).

`prep.review.disputes {}` lists up to 25 disputed runs with both grades.

**Dispute evidence** (JUDGEFIX). A disputed run's answer, in
`prep.review.read` and in each `prep.review.disputes` entry, carries
`evidence`: one entry per item the two reconciled grades disagree on, in
ordinal order -- `item_id`, `ordinal`, `local` and `client` (each `verdict`,
`confidence` and `spans`, the spans as stamps and seconds), `overlap` (any
local span meets any client span) and `gap_seconds` (between the nearest two;
0 when they overlap, `null` when either side cites none). Stamp ranges only:
no transcript text. A settled or sealed run has no `evidence`.

**Ruling (operator only).** `prep.review.rule {run_id, verdicts, useful?}` from
the local operator CLI (`apps/cli/invoke.py`), attested to the local operator
surface: a remote client, or a local caller without that surface, is `denied`.
Only a `disputed` run; every item exactly once; stored once (the same ruling
again answers `replayed`, another `already_ruled`).

## 7. The 22:00 drain (operator routine, **UNEXECUTED**)

Clients are not scheduled by my-pa. Once a night at 22:00 New York the operator
opens each reviewing client with `client-reviewer-prompt-v1` and lets it drain
the queue **one lease at a time, oldest first**: `prep.reviews.due`, then
`prep.review.lease` without a `run_id` (the oldest due run), then
`prep.review.packet.read` (paging the transcript), then `prep.review.submit`,
then repeat until `nothing_due`. A client never holds two leases; an abandoned
lease expires in 45 minutes and the run returns to the queue.

## 8. Enable, verify, roll back (**OPERATOR-GATED**)

1. Operator: back up, then `alembic upgrade 4b8e1d6c2f90` (head) under the
   migration authority; confirm a single head.
2. Confirm `MY_PA_PREP_CLIENT_PLATFORMS` names the four live clients (PR-A).
3. Apply `chatllm-data-v29` to the four clients (grant parity).
4. Turn on the step: `MY_PA_PREP_GRADING_ENABLED=true` (with the local model on)
   on the cycles plane; restart it; watch `prep_grading.sweep` (`runs_graded`,
   `spans_dropped`, `support_failed`, `topics_matched_to_items`,
   `second_look_calls`, `utterances_split`, `chars_cut` (expect 0),
   `model_unavailable`, `runs_failed`).
5. Verify: `prep.review.read` on a graded run answers `sealed`; a client on
   another platform sees it in `prep.reviews.due`, leases it, reads the packet
   and submits; `prep.review.read` then answers `settled` or `disputed`.

Roll back: turn the step off (stored grades stay), revoke v29, and only if no
grade, lease, ruling, failure or audit event of the new names exists,
`alembic downgrade 9f3c7d2e5a18` (it refuses otherwise and deletes nothing).

## 9. Known limitations

- A long single-stamp utterance's parts share one stamp, so every span cited
  inside it is that one stamp: the grade cannot say where in the block an item
  was discussed, and a topic on that stamp is anticipated whenever any item
  covered there cites it (the reduce's shared-stamp rule).
- Split parts are chunks and cost calls like any other: a run's map is about
  (transcript code points / ~4,400) x item groups. A three-hour meeting
  (~160,000 code points) is ~37 chunks: ~45 calls with one item group, ~82
  with two (second looks included), within the default 90. Past ~60 chunks
  (~260,000 code points, about five hours) the rest is cut and counted
  (`truncated`, `chars_cut`).
- When a run holds a superseded local grade (v2, then v3 on the same
  transcript), reconciliation and the reads compare the newest, but the
  lessons' gap subjects (`gap_subjects`) read every grade of the reconciled
  version, the older local one included (JUDGEFIX2 D: reported, not changed).

- A topic matched to an item by no group, on a stamp no item cites, whose text
  shares no identifier and fewer than two title words with any item, stays
  unanticipated even if a human would match it; the anticipation test is the
  judge's match, a shared stamp or that lexical match, not semantic comparison.
- The support check and the second look are lexical: an item discussed only in
  words its title does not use is neither supported nor second-looked, and a
  title of one distinctive word is supported by any line holding it.
- The accuracy figures behind v2 come from a synthetic eval
  (`tests/unit/test_prep_grade_eval.py`) with a scripted judge that reproduces
  the failure shapes seen in production; they measure the grading path, not the
  real judge model.
- A run whose call fails while the model answers is counted once the judge has
  answered in the pass and gives up after `MAX_ATTEMPTS`; until then it costs up
  to its calls once a pass, behind every untried run.
- Grades quote transcript stamps and short topic and reason texts; the capture
  of the review reads omits them (`topic`, `useful_reasons`, `text`, `title`).
