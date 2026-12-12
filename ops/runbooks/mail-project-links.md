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
| `conversation` | 4 | a message no rule above links inherits the Project of the other messages of its conversation, only when all their links name one Project; disagreement propagates nothing (`conflicted`) | `msg:<source message id>` |

A number token is a Project's `project_number`, or an alias shaped like one (4-64
letters, digits, `.` or `-`, at least one digit). Name aliases ("Residences") are
never matched. A token two Projects claim is dropped (`tokens_ambiguous`). The
boundary is "no letter or digit immediately before or after", so `N30260` never
matches inside `N302602` and `N302602` matches in `N302602-01` and `file_N302602.pdf`.

The title-rule and participant facts are read through the very SQL expressions the
Constraint signal consumers use, so the two cannot drift; a database test pins the
stored rule-derived subset to `constraint_signals.linked_messages`. Those
consumers are unchanged.

**Chunk Project.** A mail chunk's `project_id` is the one Project of the message's
strongest deterministic tier, else NULL (two Projects at that tier: ambiguous,
never guessed). The index reader (`embedding_chunks._messages`) computes it, and
the pass rewrites stale chunks **in place** (`SqlChunkRepository.refresh_message_projects`):
`project_id` is not part of a message's `source_version`, so nothing is ever
re-embedded by a link change.

**Project filter.** `knowledge.semantic_search` with `project_id` now also
admits a mail chunk whose message has *any* deterministic link to that Project
(an `EXISTS` on the link table), so multi-project mail is found under each of its
Projects. Every other kind still filters on its own column.

The step writes only `communication_project_links` and the mail chunks'
`project_id`. Its log line and the CLI print counts only.

## 2. Settings

| Env | Default | Meaning |
| --- | --- | --- |
| `MY_PA_MAIL_PROJECT_LINKS_ENABLED` | `false` | the switch; needs no model |
| `MY_PA_MAIL_PROJECT_LINKS_INTERVAL_SECONDS` | `3600` | how often the step runs (own lock `my-pa-mail-project-links`), 60..86400 |
| `MY_PA_MAIL_PROJECT_LINKS_MAX_PER_PASS` | `20000` | the most link-row changes one pass writes, and separately the most messages whose chunks it rewrites; the rest is `deferred` / `chunks_deferred` |

A pass reads every message id and conversation of the Principal and runs two
regular-expression scans (subject, stored text) in one transaction under the
cycles plane's 30 s statement timeout; the CLI uses 120 s.

## 3. Enable

1. Back up, then apply migration `5d3a9c7e1b42` (revises `2f7152aa90da`; additive:
   one new table, nothing existing altered).
2. Backfill under the step's lock:
   `PYTHONPATH=src python -m my_pa.bootstrap.mail_project_links run`, repeated
   until `deferred` and `chunks_deferred` are `0`. It prints one counts line;
   any failure is `{"refused": "run_failed"}`, a held lock `{"refused": "lock_held"}`.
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
* Rows (optional): `DELETE FROM knowledge.communication_project_links;` (derived,
  rebuilt by the next pass), then
  `UPDATE knowledge.embedding_chunks SET project_id = NULL WHERE source_kind = 'communication_message';`
  restores the pre-WP-MPL chunk column without re-embedding.
* Schema: `alembic downgrade 2f7152aa90da` drops the table (clear the chunk column
  first as above: the reader would otherwise fail on the missing table).

## 5. Extension points (phase 2, not built)

A later phase may suggest links with the local models (a nearest-neighbour vote
over existing vectors, an optional judge for ambiguous cases). Phase 1 leaves room
for it without a schema change:

* **Tiers.** `1..4` are deterministic; `8..9` (`SUGGESTED_TIER`) are reserved for
  suggestions. Only tiers `<= DETERMINISTIC_MAX_TIER` (4) ever decide a chunk's
  `project_id` or satisfy the Project filter.
* **Methods** are checked by shape (`^[a-z][a-z0-9_]{2,39}$`), not by a closed
  SQL set: a new method needs a rules-version bump and no migration. Evidence is
  any `prefix:opaque` descriptor (`^[a-z]{2,8}:[A-Za-z0-9_]{1,128}$`), so text can
  never be stored there.
* **Per-method ownership.** The deterministic pass reads, writes and deletes only
  the rows of its own methods (`DETERMINISTIC_METHODS`); a model method's rows can
  be rebuilt or purged (`DELETE ... WHERE method = '<m>'`) without touching them.

## 6. Relation to entity links

[`entity-links.md`](entity-links.md) records why mail is not linked to Projects
through an organization's participations. WP-MPL keeps to that: its participant
rule is the person-level participation link the Constraint signal sweep already
uses, never an organization expansion.
