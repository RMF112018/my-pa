# Mail project links (WP-MPL)

**UNEXECUTED / OPERATOR-GATED.** Nothing here has been run against the canonical
database or the NAS. Applying migration `5d3a9c7e1b42` and turning the step on are
operator steps; this document authorizes neither. No MCP capability, profile or
grant is added.

## 1. What it does

Before WP-MPL every indexed mail chunk (`knowledge.embedding_chunks`,
`source_kind = 'communication_message'`) carried `project_id` NULL, so a Project
filter on `knowledge.semantic_search` found no mail at all. The only mail-to-Project
links were recomputed per query inside the Constraint signal sweeps
(`infrastructure.persistence.constraint_signals`).

WP-MPL derives those links once, durably, into
`knowledge.communication_project_links` (one row per Principal, message, Project
and method), by deterministic rules only (`domain.search.mail_project_links`):

| Method | Tier | Rule | Evidence (never text) |
| --- | --- | --- | --- |
| `number_subject` | 1 | the subject holds a Project's number token as a whole token, case-insensitive | `tok:` + 16-hex SHA-256 prefix of the token |
| `title_rule` | 2 | an undismissed title-rule `match` signal of the Project on the message or another message of its conversation (exactly `_linking_signals`) | `sig:<signal id>` |
| `number_body` | 2 | the stored, body-derived `search_text` holds the token (quoted history, so below the subject) | `tok:...` |
| `participant` | 3 | a sender or recipient, other than the owner's own addresses, with a current participation in the Project (exactly `_participant_projects`) | `ppt:<participation id>` |
| `conversation` | 4 | a message no rule above links inherits the Project of the other messages of its conversation, only from their tier 1-2 links (number and title rules; a lone participant link never stamps a thread) and only when those name one Project; disagreement propagates nothing (`conflicted`) | `msg:<source message id>` |

A number token is a Project's `project_number` when shaped like a number (4-64
letters, digits, `.` or `-`, at least one digit; a digits-only number needs at
least 6 digits, so a year or count such as `2025` or `1000` is never one), or an
alias shaped like a project number: a number token with at least one letter **and**
at least 4 digits (`N302602`, `BPC-2026-01107`). So `Phase-2`, `Lot-12`, `Tower-3`
and `2025.12` never match as aliases, and a digits-only token counts only as a
`project_number`. Name aliases ("Residences") are never matched. A token two
Projects claim is dropped (`tokens_ambiguous`). The
boundary is "no letter or digit immediately before or after", so `N30260` never
matches inside `N302602` and `N302602` matches in `N302602-01` and `file_N302602.pdf`.

The title-rule and participant facts are read through the very SQL expressions the
Constraint signal consumers use, so the two cannot drift; a database test pins the
stored rule-derived subset to `constraint_signals.linked_messages`. Those
consumers are unchanged.

**Chunk Project.** A mail chunk's `project_id` is the one Project of the message's
strongest deterministic tier, else NULL (two Projects at that tier: ambiguous,
never guessed). The index reader (`embedding_chunks._messages`) computes it, and
the pass sets the chunks of each message it examines **in place**
(`SqlChunkRepository.set_message_projects`, only chunks whose value differs):
`project_id` is not part of a message's `source_version`, so nothing is ever
re-embedded by a link change.

**Project filter.** `knowledge.semantic_search` with `project_id` (`nearest`) and
`nearest_sources` with `project_ids` share one predicate (`_mail_linked_to`, the
rule `filter_projects`, pinned by a database test). A mail chunk is admitted under
Project X when X is among its message's **strongest deterministic tier's** Projects:
all of them when several share that tier (so mail naming two job numbers is found
under both), never by a weaker tier (a participant link never beats a number or
title rule). When the strongest tier is the participant tier, the message is
admitted only if it names at most 3 Projects (`FILTER_MAX_PARTICIPANT_PROJECTS`):
mail from a subcontractor on twelve Projects says nothing about which one it is
about, so it is found under none of them by participation alone. (Decision: cap
rather than admit all, because a participant-only match is the weakest evidence
and twelve false positives per message would swamp a Project's results.) Every
other kind still filters on its own column. `nearest_sources`' only caller today
(the semantic Constraint sweep) reads `constraint` chunks only, so its answers do
not change.

**Bounded work.** A pass walks the mail in message-id order from the stored
cursor (`knowledge.communication_project_link_cursors`, one row per Principal),
one key range of at most 500 messages per transaction, until
`MY_PA_MAIL_PROJECT_LINKS_MAX_PER_PASS` messages are examined or the last message
is reached (`sweep_completed`, and the cursor resets so the next pass starts a new
sweep). Every statement reads one range and the other messages of its
conversations, never the whole mailbox, so each stays far below the cycles
plane's 30 s statement timeout. Each range re-reads the Projects' tokens and
commits its rows together with the advanced cursor, so a restarted worker
continues the sweep where it stopped and frequent restarts still reach the tail.
A cursor written under another rules version is ignored: a `RULES_VERSION` bump
starts a new sweep.

**A failing range never blocks the sweep.** Its transaction rolls back alone, the
pass counts it (`ranges_failed`, `messages_skipped`) and moves the cursor past it
in a transaction of its own, and the later ranges are still examined; the next
full sweep examines it again. A derived row the table's CHECKs would refuse (an
evidence descriptor out of shape) is dropped before the write and counted
(`links_invalid`), never raised.

The step writes only `communication_project_links`, its cursor row and the mail
chunks' `project_id`. Its log line and the CLI print counts only.

## 2. Settings

| Env | Default | Meaning |
| --- | --- | --- |
| `MY_PA_MAIL_PROJECT_LINKS_ENABLED` | `false` | the switch; needs no model |
| `MY_PA_MAIL_PROJECT_LINKS_INTERVAL_SECONDS` | `3600` | how often the step runs (own lock `my-pa-mail-project-links`), 60..86400 |
| `MY_PA_MAIL_PROJECT_LINKS_MAX_PER_PASS` | `5000` | the most messages one pass examines (its work budget), in key ranges of at most 500 messages, one transaction each; at the default a mailbox of about 9,500 messages is swept in two passes |

The log line is `mail_project_links.run` with counts only (`messages_examined`,
`ranges`, `sweep_completed`, `inserted`, `updated`, `deleted`, `chunks_updated`,
`ranges_failed`, `messages_skipped`, `links_invalid`, `tokens`, `tokens_ambiguous`,
the derivation's counts). A failure adds `"stage"` and `"error"`: the exception's
class name only (for a database failure the driver's class, e.g. `QueryCanceled`
for a statement timeout), never a message. Stage `range` means ranges were
skipped and the pass went on (the first failure's class); `cursor`, `skip` or
`step` mean the pass itself stopped (`run_failed`). The same class name pass after
pass is the signal to investigate.

## 3. Deploy order and enable

**Hard requirement: migration `5d3a9c7e1b42` before the image.** From this image
on, the vector index's mail reader (`embedding_chunks._messages`, used by the
index sweep and by every search snippet) and the Project filter of
`knowledge.semantic_search` read `knowledge.communication_project_links`,
whether or not the step is enabled. An image started against a database without
the table fails those reads with
`psycopg.errors.UndefinedTable: relation "knowledge.communication_project_links" does not exist`
(SQLSTATE `42P01`): the vector index step logs a failed sweep and mail
search/snippets refuse. There is no runtime switch around it; apply the
migration first, as every release does.

1. Back up, then apply migration `5d3a9c7e1b42` (revises `2f7152aa90da`; additive:
   two new tables, the links and their cursor, nothing existing altered). Then
   deploy the image.
2. Backfill under the step's lock:
   `PYTHONPATH=src python -m my_pa.bootstrap.mail_project_links run`. One `run`
   finishes the current sweep (bounded passes from the stored cursor until
   `sweep_completed`; from the first message when none is under way, as on a
   fresh install). It prints the counts summed over its passes, except `tokens`
   and `tokens_ambiguous` (the last pass's values), and exits 1 with `stage` and
   `error` when ranges were skipped (`range`), a pass stopped (`run_failed`) or no
   sweep completed within its pass cap (`"error": "sweep_incomplete"`). A held
   lock is `{"refused": "lock_held"}`; anything else `{"refused": "run_failed"}`.
3. Set `MY_PA_MAIL_PROJECT_LINKS_ENABLED=true` on the cycle scheduler and recreate it.
4. Check: `PYTHONPATH=src python -m my_pa.bootstrap.mail_project_links coverage`
   prints `stored` (`rows`, `rows_<method>`, `messages_with_rows`,
   `indexed_messages`, `chunks_with_project`) and `derived` (a read-only
   derivation: `messages`, `messages_linked`, `links`, `method_<method>`,
   `ambiguous`, `conflicted`, `unlinked`, `tokens`, `tokens_ambiguous`), in a
   `READ ONLY`, rolled-back transaction.

## 4. Rollback

* Step: set `MY_PA_MAIL_PROJECT_LINKS_ENABLED=false` and recreate the scheduler.
  The rows stay and the Project filter keeps reading them.
* Rows (optional): `DELETE FROM knowledge.communication_project_links;` and
  `DELETE FROM knowledge.communication_project_link_cursors;` (derived, rebuilt by
  the next sweep), then
  `UPDATE knowledge.embedding_chunks SET project_id = NULL WHERE source_kind = 'communication_message';`
  restores the pre-WP-MPL chunk column without re-embedding.
* Schema: `alembic downgrade 2f7152aa90da` drops both tables. Roll the image back
  first (clearing the chunk column as above): a WP-MPL image fails its mail
  reads without the table (section 3).

## 5. Extension points (phase 2, not built)

A later phase may suggest links with the local models (a nearest-neighbour vote
over existing vectors, an optional judge for ambiguous cases). Phase 1 leaves room
for it without a schema change:

* **Tiers.** `1..4` are deterministic; `8..9` (`SUGGESTED_TIER`) are reserved for
  suggestions. Only tiers `<= DETERMINISTIC_MAX_TIER` (4) ever decide a chunk's
  `project_id` or satisfy the Project filter (and only the strongest of them
  present on a message, `filter_projects`).
* **Methods** are checked by shape (`^[a-z][a-z0-9_]{2,39}$`), not by a closed
  SQL set: a new method needs a rules-version bump and no migration. Evidence is
  any `prefix:opaque` descriptor (`^[a-z]{2,8}:[A-Za-z0-9_]{1,128}$`), so text can
  never be stored there; the pass validates it before writing (`is_storable`).
* **Rules version.** Bumping `RULES_VERSION` re-derives every row and restarts the
  sweep (the stored cursor is version-stamped).
* **Per-method ownership.** The deterministic pass reads, writes and deletes only
  the rows of its own methods (`DETERMINISTIC_METHODS`); a model method's rows can
  be rebuilt or purged (`DELETE ... WHERE method = '<m>'`) without touching them.

## 6. Relation to entity links

[`entity-links.md`](entity-links.md) records why mail is not linked to Projects
through an organization's participations. WP-MPL keeps to that: its participant
rule is the person-level participation link the Constraint signal sweep already
uses, never an organization expansion.
