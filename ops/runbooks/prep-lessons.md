# Prep lessons: gap correction, the lesson store and trends (PREPLOOP WP5/WP6)

**UNEXECUTED / OPERATOR-GATED.** Nothing here has been run against the canonical
database or the NAS. Applying migration `5c1e7a9d3b42`, setting the settings
below on the serving processes, applying `chatllm-data-v30` to the four clients,
turning on the `prep_lessons` step, running the backtest and turning on
`MY_PA_PREP_LESSONS_APPLY` are operator steps; this document authorizes none of
them.

## 1. What it is

Once a prep run's grading is **settled** (both graders agree, one grader past
the deadline, or the operator ruled; [`prep-grading.md`](prep-grading.md) §6),
my-pa asks two questions about what the prep missed:

- **Was it findable when we prepped?** (gap correction, §3). Each *gap
  subject* -- every item the settled grade marks `not_covered`, and every
  unanticipated topic -- is searched in my-pa's own index (content dated
  **before the Meeting started** only) by the cycle step, and in SharePoint by a
  client, through deterministic queries.
- **What should the next prep do differently?** (lessons, §4). Deterministic
  rules turn settled grades and gap finds into structured lessons, scoped to the
  series, Project, attendee set or everything. Lessons are listed in every plan
  (`lessons_shadow`), and applied only once `MY_PA_PREP_LESSONS_APPLY` is on.

A run whose grading is `sealed` or `disputed` yields no gaps and no lessons until
it settles or is ruled. The grades a lesson rests on are only the ones the
reconciliation picks (`reconciled_grades`), and a run any
`prep_grading_failures` row names (over budget, or a counted failure) yields no
lesson evidence at all.

Migration `5c1e7a9d3b42` (down `a7e2c4b19d36`, PR-B) adds four tables in
`knowledge`:

| Table | Holds | Guards |
| --- | --- | --- |
| `prep_gap_searches` | one my-pa gap search of a settled run under its (grades, embed model) key: the subjects (kind, terms, spans, agreement; **never text**) and the finds (source refs and scores only) | append-only; UNIQUE per (run, grades key, model) |
| `prep_gap_reports` | one client SharePoint report, stored as reported: server-derived writer and platform, up to 20 finds each citing a gap query id | append-only; UNIQUE per (run, content digest) |
| `prep_lessons` | one lesson's current state: scope, kind, structured payload, status, the newest 50 grade ids, **every** grade id it ever held (`held_grade_ids`), the held set when last reverted (`reverted_grade_ids`), evidence, confirmations, expiry, activation and revert times | never deleted; CHECKs: evidence carries at least one grade id **and** one span or find ref (AC5.1); payload structured per kind (no free text; a source is an https `*.sharepoint.com` URL with only `side`, `url` and a whitespace-free `drive_item_id`); `held_grade_ids` holds `grade_ids`, and `reverted_grade_ids` is set exactly when `reverted_at` is; one live lesson per identity (partial UNIQUE) |
| `prep_lesson_events` | `created`, `confirmed`, `promoted`, `vetoed`, `expired`, `dropped`, `reverted`, with reason and actor | append-only |

and admits the six `prep.gaps.*`, `prep.lesson*` and `prep.trends.read` names to the audit vocabulary (359 capabilities, 82
purposes; no new purpose):

| Capability | Kind | Purpose | Who |
| --- | --- | --- | --- |
| `prep.gaps.due` | read | `meeting_prep_review` | the four clients |
| `prep.gaps.search` | read | `meeting_prep_review` | the four clients |
| `prep.gaps.report` | additive write | `meeting_prep_review_authoring` | the four clients |
| `prep.lessons.list` | read | `meeting_prep_review` | the four clients |
| `prep.trends.read` | read | `meeting_prep_review` | the four clients |
| `prep.lesson.veto` | write, **operator-only**, attested to the local operator surface | `meeting_prep_review_authoring` | the operator, locally |

The five client names are `DATA_REQUIRED` with no switch in `chatllm-data-v30`
(v29 plus the five), which is **defined, not applied**. `prep.lesson.veto`
follows `prep.review.rule`: excluded from every client
(`UNEXPECTED_CONTROL_PLANE_GRANT`) and never remotely published. Apply v30 to
ChatLLM, ChatGPT, Grok and Claude together (the grant parity rule).

Record text (subject and query text, evidence quotes) is answered only under the
caller's own `meetings.record.read` grant (the plan excerpts' gate); without it
those fields are `null` and the answer says `excerpts: withheld_no_grant`. The
capture plane never stores them (`text`, `title`, `quote` omitted).

Terms follow the same gate. A topic's terms are tokens of the transcript, so
without `meetings.record.read`: a topic subject's `terms` is `null`, a topic
yields **no** SharePoint query (only a missed item's title identifiers may stand
in for its text), and a term lesson's payload is `{"terms": null}` /
`{"term": null}` in `prep.lessons.list`, `lessons_shadow` and
`carry_forward.lesson_topics`. The read is never refused for it.

`prep.gaps.search` answers my-pa's stored finds only for the source kinds the
caller may read, by the plan's own rule (`admit_kinds`): a task find needs
`tasks.read`, a transcript chunk `meetings.record.read`, and so on.
`my_pa.searched_kinds` and `my_pa.excluded_kinds` (with `not_granted`,
`not_served` or `not_indexed`) say which.

`prep.gaps.due` lists, oldest Meeting first, only runs with at least one query
**for this caller**, and `due_total` counts that same set, so runs with nothing
to search can never fill the 50 slots. A run any grading failure names is never
due and never searched.

`prep.gaps.report` refuses a find whose URL is not https on a `*.sharepoint.com`
host (`sharepoint_url`; SharePoint Online serves every tenant there). The rule
is one regular expression, `SHAREPOINT_URL_RULE`, matched on the raw URL with
explicit ASCII classes and no case folding, and the database CHECK holds the same
text verbatim, so the two cannot disagree: a U+212A KELVIN SIGN, U+0130, U+017F,
a non-ASCII path, user info, a port or a trailing dot is refused by both and a find
modified at or after the Meeting start (`sharepoint_modified_after_start`,
AC5.2). A find **without** `last_modified` is accepted and stored, but its date
is unknown, so it is never lesson evidence; the clients should always send it.

## 2. Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `MY_PA_PREP_LESSONS_ENABLED` | `false` | the `prep_lessons` step (with `MY_PA_LOCAL_MODEL_ENABLED`) |
| `MY_PA_PREP_LESSONS_APPLY` | `false` | apply active lessons to `prep.plan.read` (§6) |
| `MY_PA_PREP_LESSONS_INTERVAL_SECONDS` | `1800` | one pass per interval (60..86,400) |
| `MY_PA_PREP_LESSONS_MAX_EMBEDS` | `20` | subject embeds per pass inside the off-hours window (1..200; at least 20 when on) |
| `MY_PA_PREP_LESSONS_DAYTIME_MAX_EMBEDS` | `0` | outside it (none by day) |
| `MY_PA_PREP_LESSONS_MAX_SECONDS` | `300` | one pass's deadline; must exceed `MY_PA_LOCAL_MODEL_TIMEOUT_S` when on |
| `MY_PA_PREP_LESSON_TTL_DAYS` | `90` | a lesson's life without reconfirmation (1..730) |
| `MY_PA_PREP_LESSON_CAP_PER_SCOPE` | `12` | live lessons per scope (1..100) |
| `MY_PA_PREP_LESSON_REVERT_MIN_RUNS` | `3` | settled applied runs before auto-revert judges a lesson |
| `MY_PA_PREP_LESSON_REVERT_METRIC_DROP` | `0.15` | mean precision or recall drop that reverts |
| `MY_PA_PREP_LESSON_REVERT_USEFUL_DROP` | `1.0` | mean usefulness drop that reverts |

The step shares `MY_PA_PREP_EXTRACTION_WINDOW` and `MY_PA_PREP_EXTRACTION_TIMEZONE`.
N-6 (this work package): Settings now also refuse `MY_PA_PREP_EXTRACTION_MAX_SECONDS`
and `MY_PA_PREP_GRADING_MAX_SECONDS` not above `MY_PA_LOCAL_MODEL_TIMEOUT_S`
while their steps are on.

## 3. The `prep_lessons` step and its budget

One pass per interval, under its own advisory lock (`PREP_LESSONS_LOCK_KEY`),
one counts-only log line `prep_lessons.sweep`:

1. **Gap search.** Settled runs without a gap search under their current
   (grades key, embed model), oldest Meeting first, at most 40 per pass. For each:
   the subjects (at most 20) are embedded in one call (each text counted as one
   embed), then `nearest_many` over the caller's own partition with
   `to_utc = Meeting start` and a 365-day lookback, at most 5 finds a subject.
   Refs and scores are stored, never text. `LocalModelUnavailable` stops the
   search and leaves the run unsearched (no row, so no lessons) until a later
   pass; nothing searches inline in a read.
2. **Derivation, promotion, expiry, cap, auto-revert** (§4, §7), one transaction,
   no model call; it runs every pass whatever the window.

**Budget.** The step makes **no judge calls**, so the 500 judge calls an hour cap
of extraction plus grading holds unchanged. It has its own embed slice: at most
`max(MAX_EMBEDS, DAYTIME_MAX_EMBEDS) x passes per hour`, refused by Settings above
60 an hour (defaults: 20 x 2 = 40). Restated worst case for the local model:
judge 320 (extraction) + 180 (grading) = 500, index ~240, lessons 40: 780 an
hour, under the ~800 it is sized for.

Idempotence: a gap search is keyed by (run, grades key, model), and a lesson
gains evidence only by entries it does not hold, so the same (grades, finds)
version adds nothing a second time; every lesson change is a compare-and-set on
its `revision`, so two concurrent passes never promote (or drop, expire, revert)
one twice.

## 4. Lessons

**Kinds** (payloads are structured; free text is refused by the domain and by the
CHECK):

| Kind | Payload | Derived from |
| --- | --- | --- |
| `require_topic` | `{"terms": [1..4 tokens]}` | an unanticipated topic with spans; terms are the topic's tokens that occur in the spanned transcript lines |
| `boost_term` | `{"term": token}` | a gap subject with terms that a my-pa or SharePoint search found |
| `demote_term` | `{"term": token}` | an expected item graded `not_covered` in a run with usefulness <= 2 (evidence: the whole transcript, `absent`) |
| `prefer_source` | `{"source": {"side": "sharepoint", "url", "drive_item_id"?}}` | a reported SharePoint find |
| `drop_item_kind` | `{"item_kind": one of the prep item kinds}` | as `demote_term` |

A term is a normalized token (`[a-z0-9][a-z0-9._:#/-]{0,63}`) taken from the
validated transcript span or an identifier; a source is a stored ref.

**Scope.** A lesson belongs to the Meeting's most specific scope: the series,
else the Project, else the attendee set (the other attendees' addresses, hashed),
else `global`.

**Promotion** (`shadow` to `active`): its evidence includes a run both graders
agreed on (both kinds graded it, it did not settle `single_grader`, and both
grades agree on the underlying verdict: the same item `not_covered`, or topics at
spans within a minute of each other), or it recurs in two distinct Meetings of
its scope. A `single_grader` settlement counts only toward recurrence.

**Expiry.** `MY_PA_PREP_LESSON_TTL_DAYS` after its last confirmation from a new
Meeting (`expired`, reason `ttl`).

**Held grade ids.** `held_grade_ids` is bounded at 2,000 (a CHECK). A pass reads
at most 300 runs, so every grade id it can still derive evidence from fits well
inside the bound. A confirmation that would pass it ends the lesson instead
(`expired`, reason `held_overflow`, a `dropped` event) holding the newest 2,000:
a live lesson never keeps fewer consumed ids than it rested on.
Known limit (review DD-1): the newest 2,000 are kept by insertion order while a
pass reads runs by meeting start, so after a backfill or a mass re-grade a
successor lesson can, rarely, be recreated from old in-window evidence; and a
lesson confirmed often enough ends `held_overflow` for bookkeeping alone. Veto
it again if that happens; a consumed watermark is the follow-up if it recurs.

**Refused rows.** Each lesson insert and update runs in its own savepoint. A row
the database refuses (a CHECK) is skipped, counted as `refused_rows` and logged
in the step's line (`refused`: identity prefix, kind, constraint name; never a
value), and the rest of the pass commits. One bad stored report can never stop
the pass.

**Cap** (AC5.4). Past `MY_PA_PREP_LESSON_CAP_PER_SCOPE` live lessons in a scope,
the weakest (fewest confirmations, then oldest `last_confirmed_at`, then id) are
dropped: `expired` with reason `cap_overflow` and a `dropped` event.

## 5. Veto (operator only)

`prep.lesson.veto` with `{"lesson_id": "plsn_...", "reason": "..."}`, from the
attested local operator surface only (as `prep.review.rule`; no remote or stdio
MCP caller can satisfy it). A vetoed lesson is never applied
and never re-promoted from the same evidence: a later pass that derives the same
lesson from the same grade ids creates nothing. Only **new grade ids** (a later
settled run) create a fresh shadow candidate (AC5.3).

## 6. Apply (`MY_PA_PREP_LESSONS_APPLY`)

Off (default), `prep.plan.read` is the WP5 plan exactly; `lessons_shadow` lists
the Meeting's live lessons (`lesson_id`, `scope`, `kind`, `payload`, `status`)
for information. On, the **active** lessons of the Meeting's scopes change the
plan:

- `require_topic`: `carry_forward.lesson_topics` with its terms and lesson id;
- `boost_term` / `demote_term`: `topics` and the semantic results re-ordered by
  `prep_rank_lessons_v1` (stable; nothing added or removed). For a caller
  without `meetings.record.read` they are not applied at all (their terms are
  withheld): the default order, and no `ranked_up` / `ranked_down` entry;
- `prefer_source`: one more SharePoint query naming the source and the lesson;
- `drop_item_kind`: guidance in `lessons_applied` only.

`lessons_applied` lists each lesson id and its change, and `versions` records
`lessons_rank_rule`. A run is attributed to the lessons of the plan version it was
submitted against (AC6.2); `prep.lessons.list` shows each lesson's applied runs
with their later settled metrics.

**Enable apply only after the backtest (§8) shows no regression with at least 4
series x at least 3 settled occurrences each.**

## 7. Auto-revert (AC6.3)

An active lesson with at least `MY_PA_PREP_LESSON_REVERT_MIN_RUNS` settled runs it
was applied to is compared with the last (up to 5) settled runs of its scope
before it was activated (at least 2 needed). If mean recall or precision dropped
by `MY_PA_PREP_LESSON_REVERT_METRIC_DROP` or more, or mean usefulness by
`MY_PA_PREP_LESSON_REVERT_USEFUL_DROP` or more, it returns to `shadow` with a
`reverted` event naming the metric. Each `lessons_applied` entry carries the
lesson's `activated_at`, so a re-activated lesson always gets a new plan version.
Only runs whose plan version was created since the lesson's current activation
count as applied; a run an earlier
activation applied it to is neither "after" nor baseline. A reverted lesson is
re-promotable only from evidence resting on a grade id it did **not** hold when it
was reverted (`reverted_grade_ids`, the veto's rule): a late SharePoint report
on an old run, or a re-search of old runs after an embed-model change, never
re-promotes it.

## 8. Backtest

```text
PYTHONPATH=src python -m my_pa.bootstrap.prep_lessons backtest
```

`prep_backtest_v1`: every settled Meeting in time order; for each, lessons are
re-derived from only what was known before it started (earlier Meetings' runs,
grades, rulings, gap searches and reports created earlier, vetoes recorded
earlier), promoted, aged and capped by the store's rules as of that start, and
the run's precision and recall are computed with and without the active ones,
per series and globally. Read-only (every transaction `SET TRANSACTION READ
ONLY`), no model call, no switch needed. `series_with_3_or_more_runs` counts the
series the apply gate (§6) needs. `PYTHONPATH=src python -m
my_pa.bootstrap.prep_lessons run` is one step pass now, under the step's lock.

**Known limits.**

- The backtest pairs a run with the gap search made under the grades key it
  had as of the replayed Meeting. A run whose settlement changed since
  (`single_grader` then, `agreement` now) has no search under that key, so it is
  replayed without its finds: lessons are under-applied. That is conservative
  (never a leak) but biases the apply gate toward "no change".
- AC5.2 on the my-pa side rests on the index's `item_time`. Meeting notes and
  transcripts are dated by their Meeting's start, so a note or transcript of an
  *earlier* Meeting attached after the searched Meeting started still counts as
  "before". The SharePoint side is enforced on `last_modified` (§1).

## 9. The clients

The reviewer prompt v2 adds, after the review drain, a drain of `prep.gaps.due`:
run each SharePoint query (documents modified before the Meeting), report the
finds with `prep.gaps.report` (an empty list when nothing was found), stop when
nothing is due. The prep prompt v3 honors `lessons_applied`, never invents a
lesson, and treats `lessons_shadow` as information only.

## 10. Operator steps (UNEXECUTED / OPERATOR-GATED)

1. Apply migration `5c1e7a9d3b42` (after PR-B's `a7e2c4b19d36`).
2. Apply `chatllm-data-v30` to ChatLLM, ChatGPT, Grok and Claude together.
3. Set `MY_PA_PREP_LESSONS_ENABLED=true` on the cycles plane; watch
   `prep_lessons.sweep` counts (`runs_searched`, `lessons_created`,
   `lessons_promoted`).
4. Install the reviewer prompt v2 and the prep prompt v3 on the clients.
5. Run the backtest; only with no regression over at least 4 series x 3 settled
   occurrences, set `MY_PA_PREP_LESSONS_APPLY=true` on the serving processes.
6. Review `prep.lessons.list` and `prep.trends.read` weekly; veto as needed.

Rollback: `MY_PA_PREP_LESSONS_APPLY=false` restores the WP5 plan at once;
`MY_PA_PREP_LESSONS_ENABLED=false` stops the step. The downgrade of
`5c1e7a9d3b42` refuses while any of its rows or audit events exist.
