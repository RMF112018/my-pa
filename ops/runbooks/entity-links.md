# Source entity links (WP-ELR-1, WP-ELR-1b, WP-ELR-2a, WP-ELR-2b, WP-ELR-3a, WP-ELR-3c)

**UNEXECUTED / OPERATOR-GATED.** Nothing here has been run against the canonical
database or the NAS. Applying migration `a7e2c4b19d36` and turning the step on are
operator steps; this document authorizes neither. ELR-1b adds no migration, no
table and no setting: only resolvers on the same framework (section 1.3).

## 1. What it does

The shared vector index (`knowledge.embedding_chunks`,
[`local-model-index.md`](local-model-index.md)) holds mail, meetings, transcripts,
notes and standup items, but nothing records which people and organizations each
one mentions. With `MY_PA_ENTITY_LINKS_ENABLED=true`, every interval the `cycles`
plane runs one bounded, deterministic, **model-free** pass that answers that from
exact rules only and stores the answer beside the vectors, in
`knowledge.source_entity_links` (one row per source, entity and role, with the
rule that made it) and `knowledge.source_entity_link_states` (one row per source:
the link version and the directory-scope digest it was resolved against).

### 1.1 A registry any source kind plugs into

The link layer is a framework, not a standup or constraint feature. Each linked
source kind registers two small functions, and nothing else changes:

* a **loader** (`infrastructure.persistence.entity_links.LOADERS[kind]`): reads one
  source's `SourceInput` -- the Principal, the source id and link version, its
  free `text` and/or its structured `records` -- inside the pass's transaction;
* one or more **rules** (`domain.search.entity_links.RESOLVERS[kind]`, a tuple of
  `KindRule`; ELR-1b): each a resolver, pure, from that
  input and the `EntityDirectory` to a `Resolution`: distinct
  `(entity_id, role, method)` links plus counted outcomes from the closed count
  names. It composes the shared exact rules through `LinkCollector`
  (`email`, `person_name`) or reads the directory's `names` and `entity_types`
  for a rule of its own.

A kind with several rules (mail: participants and mentions) gets the **union** of
their outputs in one replace per source: links merged (one entity and role keeps
the stronger method), counts summed. A rule that reads only the text the vector
index embeds (`KindRule.reads_index_text`, the mention rule) needs no loader: the
store reads that text for every such source in batches through the index's own
readers (`SqlChunkRepository.load_sources` and `document_chunks`), so the links are
derived from exactly the text that is searchable.

Each rule also declares the **directory scope** it reads
(`DirectoryScope`): `email` (mail participants, meeting attendees),
`person_name` (persons' names, aliases and display names: transcript and note
speakers, standup members) or `name` (persons and organizations, for ELR-1b's
mention resolver and constraint parties). Each scope has its own digest, and a
kind's sources are re-resolved only when the digest of *its* scope moves; a kind
whose rules read several scopes re-resolves when any of them moves.

Optionally, a kind whose link input is not covered by the index's source version
registers a fingerprint statement in `FINGERPRINTS` (mail: its participant count,
sound because participant rows are insert-only, pinned by
`tests/architecture/test_communication_participants_are_insert_only.py`; a
meeting: a digest of its attendee rows; a standup item: its team member; a
constraint: a digest of its party rows).
The table admits every index source kind and every role below already, and the
step and the `coverage` CLI iterate over the registered kinds, so a new resolver
needs no migration, no step change and no CLI change. (The registry is two
entries, not one, because loading is I/O and belongs to the persistence layer
while the rules are pure domain code.)

Roles (closed CHECK): `sender`, `recipient`, `cc`, `attendee`, `organizer`,
`speaker`, `member`, `author`, `bic`, `responsible`, `mention`. Methods (closed
CHECK): `email_exact`, `name_exact`, `alias_exact`.

ELR-1 registered the four resolvers of section 1.2; ELR-1b adds those of section
1.3. `author` stays admitted but unused (section 1.3).

### 1.2 The ELR-1 rules

The rules (`domain.search.entity_links`):

| Source kind | Mention | Rule | Role |
| --- | --- | --- | --- |
| `communication_message` | each participant address | exact email | `from`/`sender` -> `sender`, `to` -> `recipient`, `cc`/`bcc` -> `cc`; `reply_to` is not linked |
| `meeting` | each attendee not removed | exact email | `organizer` or `attendee` |
| `meeting_transcript`, `meeting_note` | each utterance speaker label (the transcript parser's `[hh:mm:ss] Name: text` grammar) | exact person name or alias | `speaker` |
| `standup_item` | the item's team member | exact person name or alias | `member` |

(`meeting_note` uses the speaker resolver too; a note with no stamped utterance
has no speaker and links nothing.)

* An email key is an `active` `email` communication method, in its effective
  window, of an `active` person or organization; compared case-folded.
* A name key is an `active` person's or organization's display or canonical
  name, or an `active` typed name (`name_exact`) or alias (`alias_exact`) in its
  effective window; compared after NFKC, case folding and whitespace collapsing
  only. Speaker and member labels match **persons** only. Never fuzzy, never a
  first name alone (a label of one word never matches), never the model.
* A key two entities share is **ambiguous**: no link, counted.

A pass lists the indexed sources whose links are missing, whose input moved (the
index's source version plus the kind's fingerprint) or whose scope digest moved,
at most `MY_PA_ENTITY_LINKS_MAX_SOURCES`: never-linked sources first, then those
whose input moved, then digest-only refreshes, newest first within each, so a
refresh backlog never delays a first link. It resolves them while
`MY_PA_ENTITY_LINKS_MAX_SECONDS` lasts, replacing each source's links and state in
one transaction. It then sweeps the links of sources no longer indexed and of
entities no longer `active`. A second pass with nothing changed writes nothing.

It writes **no identity data**: never `entities`, any `entity_*` or
`relationship_*` table, nor `meeting_attendees.entity_id`. Nothing reads the links
yet (no capability, no search change); that is ELR-2.

One `entity_links.run` line per pass carries closed counts only: `sources_seen`,
`sources_linked`, `links_written`, `ambiguous`, `unresolved_speaker`, `no_match`,
`links_removed`, `unresolved_party`, `party_skipped`, `mention_cap` (ELR-1b),
`mention_redundant` (ELR-1c), `directory_changed` (ELR-2b, section 3.2), and `deferred` (time budget), `source_failed`, `lookup_failed`,
`sweep_failed`. No address, name, id or database error text is ever logged.

### 1.3 What ELR-1b adds

| Source kind | Mention | Rule | Role | Scope |
| --- | --- | --- | --- | --- |
| `constraint` | each BIC / Responsible party label (`project_constraint_parties`, read only) | exact person or organization key | `bic`, `responsible` | `name` |
| `constraint`, `task`, `capture`, `knowledge_assertion`, `meeting`, `meeting_note`, `meeting_prep`, `meeting_transcript`, `intelligence_artifact`, `schedule_activity`, `communication_message` | the text the index embeds for the source | dictionary mention rule | `mention` | `name` |

The mention rule is added **beside** the ELR-1 rules: mail keeps its participant
links, meetings their attendees, transcripts and notes their speakers.
`standup_item` gets no mention rule (its member rule is unchanged, scope
`person_name` only).

**Party rule.** The label (`display_label`, else `original_label`) is normalized
(NFKC, case-folded, whitespace collapsed, each token's surrounding punctuation
stripped) and must equal exactly one active person's or organization's display
name, canonical name, typed name or alias; a person label needs two tokens. Two
holders: `ambiguous`; none: `unresolved_party`. A party already bound to an entity
(`party_kind = entity`) is linked only when its label resolves by the same rule to
that very entity (so `name_exact`/`alias_exact` stay truthful); otherwise, and for
a `principal` party, it is `party_skipped`. No method value means "bound upstream",
and adding one would need a migration, so ELR-1b adds none. The pass never writes
`project_constraint_parties`.

**Mention rules** (`domain.search.entity_mentions`), all deterministic:

* one dictionary per pass from the active keys of active persons and
  organizations as **written**: display names, typed names and aliases, never the
  `canonical_name` (stored case-folded and stripped of diacritics, it would give a
  one-token organization a lower-case spelling); tokenised as above, with the
  curly apostrophe read as `'`; the text is tokenised once and every position is
  looked up as word n-grams of 1 to 6 tokens (time linear in the text, no per-name
  pattern). A key longer than 6 tokens is never found in running text (a
  documented limit; party labels still match it exactly);
* a trailing possessive `'s` (or `’s`) is cut from a text token before lookup and
  ends the name there (`Jo Sample's` matches `Jo Sample`; `Jo's Sample` does not);
  no other suffix is removed;
* a person key needs at least 2 tokens; an organization key of one token needs at
  least 6 characters **and** the text must spell it exactly as stored
  (case-sensitive); organization keys of two tokens or more ignore case;
* a key two distinct entities hold is `ambiguous` (counted once per key per
  source; no link); the longest key at a position wins and a key inside a longer
  match yields nothing;
* a token holding `@`, `://` or starting `www.` (an address, a URL) is never
  matched and breaks any match across it; so do clause punctuation (`Jo, Sample`,
  `Jo. Sample`; an initial `J.` is allowed) and an opening bracket or quote;
* for transcripts and notes, each utterance line's stamp and speaker label are
  removed first (the speaker rule links them) and each line is scanned alone. As
  in the transcript parser, the text before the first `:` of a stamped line is
  its speaker label, so a speaker-less stamped line holding a colon loses the
  text before it (a documented limit, consistent with the parser);
* at most 25 distinct entities per source, first occurrences kept; a source that
  hits the cap counts `mention_cap` once;
* method `name_exact` or `alias_exact` after the key's source;
* there is no owner entity in the directory (ELR-1 has no notion of one either),
  so a mention of the owner is linked like any other.

**Authors: none.** Task comment authors are `principal`, `assistant` or `system`
with an opaque principal-side identifier, and report version authors are
`local_principal` or `remote_client` with a pseudonym: neither names an entity,
and neither table's author is part of an indexed source. No author rule is
registered; the `author` role stays unused.

**Scopes.** Both ELR-1b rules read `name` (persons and organizations, as
tokenised, with the stored spelling of every one-token key, and the mention
rules' version). A person or organization name change therefore re-resolves
every kind with a mention or party rule, never `standup_item`; an email change
re-resolves mail and meetings only. The first ELR-1b pass re-resolves every
source of the mention kinds once (their digest moved).

**New counts** (closed): `unresolved_party`, `party_skipped`, `mention_cap`, beside
`ambiguous` (now also from parties and mentions).

## 2. Settings

| Env | Default | Meaning |
| --- | --- | --- |
| `MY_PA_ENTITY_LINKS_ENABLED` | `false` | the switch; needs no local model |
| `MY_PA_ENTITY_LINKS_INTERVAL_SECONDS` | `900` | how often the step runs (own lock) |
| `MY_PA_ENTITY_LINKS_MAX_SOURCES` | `2000` | sources resolved per pass |
| `MY_PA_ENTITY_LINKS_MAX_SECONDS` | `120` | the longest a pass resolves sources |
| `MY_PA_ENTITY_LINKS_CROWDED_ORGANIZATION_PERSONS` | `2` | an organization with at least this many active affiliated persons is never mentioned by name (its people link by email and name); `0` turns it off |
| `MY_PA_ENTITY_LINKS_MENTION_EXCLUDE` | empty | comma-separated `ent_...` ids no text mention links to (the owner, the project's own name). Their email and exact-name participant links are unchanged. Changing it re-resolves every source with a name rule |

## 3. Enable

1. Back up, then apply migration `a7e2c4b19d36` (revises `9f3c7d2e5a18`; additive:
   two new tables, nothing existing altered).
2. Backfill before the switch, under the step's lock, **while the entity
   directory is quiet** (no entity import or edit running):
   `PYTHONPATH=src python -m my_pa.bootstrap.entity_links run`, repeated until
   `sources_seen` is `0` (each run resolves at most
   `MY_PA_ENTITY_LINKS_MAX_SOURCES`). A directory change during the backfill
   only re-queues the affected kinds, so it still converges, but more slowly.
   It prints counts only; any failure is `{"refused": "run_failed"}`, a held
   lock `{"refused": "lock_held"}`.
3. Set `MY_PA_ENTITY_LINKS_ENABLED=true` on the cycle scheduler and recreate it.
4. Check: `PYTHONPATH=src python -m my_pa.bootstrap.entity_links coverage` prints,
   per source kind, the indexed sources, those with at least one link, the distinct
   entities linked, the linked share and, per role, its links and distinct
   entities. Then one `dry_run` line per kind: its newest `--sample` sources
   (default 200; `--sample 0` skips) resolved in a `READ ONLY`, rolled-back
   transaction, with outcome counts and the ten most frequent unlinked outcomes,
   each named only by a 12-hex SHA-256 prefix of its normalized key. Counts only.

### 3.1 Rolling out ELR-1b

1. Enable ELR-1 first (above) and let it converge (`sources_seen` `0`).
2. Before deploying ELR-1b, nothing to migrate. After deploying, run
   `coverage --sample 200` and read the `dry_run` lines: a high `ambiguous` count
   for one key pseudonym points at a duplicate name in the directory; a high
   `unresolved_party` at party labels with no entity.
3. Backfill per kind, under the lock: `run`, repeated until `sources_seen` is `0`.
   The pass works never-linked sources first (the new kinds: constraints, tasks,
   captures, assertions, prep, artifacts, activities), then the ELR-1 kinds whose
   digest moved (mail, meetings, transcripts, notes). Mail is the largest kind
   (thousands of messages, bodies up to tens of KB) and schedule activities next;
   expect several passes of `MY_PA_ENTITY_LINKS_MAX_SOURCES`.
4. Mention kinds last: review precision before anything reads the links (ELR-2).

### 3.2 Reviewing mention precision without text

`PYTHONPATH=src python -m my_pa.bootstrap.entity_links mentions-sample --kind task --limit 20`
prints, for up to `--limit` (at most 500) sources of a mention kind with stored
mention links (spread by a hash of their id, so repeatable), one line each: the
SHA-256 prefix of the source id, the mention count per method and the SHA-256
prefixes of the entity ids; then a totals line. No name, no text, no raw id. The
owner reviews precision through a separate, owner-side path: hash their own
source and entity ids locally to find the sampled rows, then read them in the
product. A prefix is a pseudonym, not anonymisation: keep the output
operator-side.

**False positives to watch.** A common two-word phrase that is also a person's
full name, an organization whose multi-word name is a common phrase (case is
ignored for those), and a one-token organization name that is also a capitalised
word at the start of a sentence (six characters or more, spelled as stored). The
remedy is the directory (retire or narrow the alias), not the rules.

**Any single active-key change** -- not only a bulk import -- re-resolves every
indexed source of the kinds whose scope it touches: one new, edited or retired
email re-queues all mail and meetings; one new person name or alias, or a person
deactivated, re-queues every linked kind (since ELR-1b, every mention kind reads
names: that includes all mail); one organization name re-queues every kind but
standup items. With mail bodies that is the expensive case. They are worked
off over the following passes, `MY_PA_ENTITY_LINKS_MAX_SOURCES` at a time, after
any never-linked source. A directory that changes every interval therefore keeps
the older sources of the affected kinds in a refresh backlog; their links stay
as last resolved meanwhile (an entity no longer `active` is swept at once).

**Directory changes re-resolve already-linked sources (measured, WP-ELR-2b).**
Binding a new address to an entity links existing mail from that address at the
next pass, and retiring it unlinks it there; nothing changes before the pass.
The email key reads every `active` `email` method in its window, whatever its
`verification_status_code` (unlike `entities.resolve`), so an unverified binding
links too. This needed no fix: each source's state row stores the digest of its
kind's scope(s) (section 1.1), and a bind, edit or retire moves the `email` digest,
so every mail and meeting source is listed again as a digest-only refresh (an
unchanged directory lists nothing: `sources_seen` `0`). Pinned by
`tests/database/test_entity_links.py::test_binding_an_address_links_existing_mail_after_the_next_pass_and_retiring_unlinks`.
ELR-2b adds one count, `directory_changed`: the sources a pass resolved only
because their scope digest moved (their own input did not). It changes no digest
and no rule version, so deploying it re-resolves nothing. What it does not make
cheaper: the refresh is per kind, not per key, so one bound address still
re-queues every mail and meeting source (the expensive case above). Narrowing it
to the sources that carry the changed key would need the previous key set (a new
table, so a migration) or a per-source SQL fingerprint of the directory's answers
(which re-resolves all mail once on deploy); neither is built.

**Links follow the index.** A source no longer in `embedding_chunks` loses its
links at the next sweep. A local-model switch or a kind purge in the vector
index (`local-model-index.md`) therefore removes the links of the affected
sources until they are re-indexed; the next passes then link them again as
never-linked sources.

## 4. Rollback

* Step: set `MY_PA_ENTITY_LINKS_ENABLED=false` and recreate the scheduler. The
  rows stay; the ELR-2a consumers (below) keep reading them as they stand.
* Rows (optional): `DELETE FROM knowledge.source_entity_links;` and
  `DELETE FROM knowledge.source_entity_link_states;` -- derived data, rebuilt by
  the next pass.
* Schema: `alembic downgrade 9f3c7d2e5a18` drops both tables.


## Mention tuning (ELR-1c)

A mention of an entity the same source already links by a participant role (sender,
recipient, cc, attendee, organizer, speaker, member, party) is dropped and counted
`mention_redundant`: the stronger link says more. `MY_PA_ENTITY_LINKS_MENTION_EXCLUDE`
removes the owner and the project's own name from the mention dictionary, since they
appear in nearly every source and cannot discriminate. An organization with two or more
affiliated persons (the common firms) is likewise never mentioned by name, since its people
already link by email and exact name (`entity_person_organization_affiliations`, active rows). Mention rules are `v3`, so every
source with a name rule re-resolves once after deploy (about the ELR-1 backfill, 2 hours).


## Consumers (ELR-2a)

**UNEXECUTED / OPERATOR-GATED.** Migration `e9c043e18778` (on `e3b7a1c95d20`, WP-RMNT-1)
admits `knowledge.entity_links.read` to `audit_events.capability_is_known`; it
adds no table, no index and no purpose. Applying it, and the `chatllm-data-v34`
grant, are operator steps; this document authorizes neither.

Two reads consume the links. Both are scoped to the caller's own Principal
partition, never a body, and both share one role default.

**The role default: every role except `mention`.** The ELR-1/1b audit found the
participant links (sender, recipient, cc, attendee, organizer, speaker, member,
bic, responsible; `author` is admitted but never produced) accurate. Mention links
are accurate in *identity* (the right entity), but about half sit in RFI
distribution lists and digests, where the entity is named without being
relevant. So a consumer reads `mention` only when the caller names it
(`link_roles` / `roles` containing `"mention"`); naming it replaces the default,
so pass the participant roles too when you want both.

### `knowledge.semantic_search`: the entity filter

Two optional inputs:

* `entity_ids`: 1 to 10 entity ids (`ent_...`, no repeats). Only sources linked
  to **any** of them are scored;
* `link_roles`: the roles that count (non-empty, no repeats, from the stored
  vocabulary). Absent: the default above. Without `entity_ids` it is
  `invalid_request` (`link_roles`) rather than silently ignored.

The filter is an SQL prefilter on the index read (`SqlChunkRepository.nearest` /
`nearest_many`): an `EXISTS` over `source_entity_links` in the same partition,
matching the chunk's `source_kind` and `source_id` (the link table's
`source_kind` is the index's own vocabulary, so no mapping is needed), probed
by the primary-key prefix. It narrows the candidates before scoring, so the
filtered answer is the closest *linked* sources, not a post-filtered top N.

A searched kind that carries no links at all (no resolver registered:
`entity`, `managed_document`, `file`) cannot match; with a filter it moves to
`excluded_kinds` with reason `not_linkable` instead of silently returning
nothing. Admission still comes first: a kind that is not served or not granted
keeps that reason. The order is fixed: index availability, then
service and grant, then linkability. A requested kind the index does not hold is
reported `not_indexed` even with `entity_ids`, never `not_linkable` (observed in
the ELR-2a production test). The answer then carries `entity_filter` (`entity_ids` and the
`link_roles` actually applied). **Without `entity_ids` the request, the index
query and the answer are exactly as before** (no predicate, no `entity_filter`
key).

**A hit's identity is `(source_kind, source_id)`.** A Meeting, its note and its
prep share the Meeting's `source_id` (the index keys all three by it), so one
answer can hold a `meeting` and a `meeting_note` hit with the same `source_id`.
Key, deduplicate or compare hits (and link rows) by the pair, never by
`source_id` alone.

### `knowledge.entity_links.read`

A read under `entity_read` (no new purpose), scopeless, not operator-only, no
switch. Input: `entity_id` (required), optional `source_kind` (a linked kind),
optional `roles` (default above), `limit` 1..100 (default 25), `cursor`.

Answer:

* `entity`: `entity_id`, `display_name`, `entity_type`, `status` from the entity
  directory. An entity the Principal does not own (or that does not exist) is
  `not_found`;
* `filter`: the `source_kind` and the `roles` applied;
* `counts`: `total`, `by_role` and `by_source_kind` of the links the read pages
  through (after the admission and both filters). A point-in-time count: it is a
  separate statement from each page, so while the link pass writes (a sweep
  re-deriving this entity's links), `total` can differ from the rows a walk of
  every page returns. Treat it as a size hint, not a checksum;
* `links`: `source_kind`, `source_id`, `role`, `method`, `item_time` (the
  source's newest indexed item time), and `label` (a mail subject, or the
  Meeting title for a Meeting, its note, prep or transcript; whitespace
  collapsed, at most 120 characters). No label: the key is absent. Order:
  newest source first, sources with no item time last, then `source_kind`,
  `source_id`, `role`;
* `excluded_kinds`: each linked kind left out, with the semantic search's reason
  (`not_served`, `not_granted`);
* `next_cursor`: a keyset cursor bound to the Principal, the entity, the kind
  filter and the roles; any other filter's cursor is `invalid_request`
  (`cursor`). Pages stay stable while other links change.

**Admission.** A link says that a source of its kind names the entity, so the
read applies the semantic search's per-kind admission to everything it returns:
a kind is read only when this build serves the kind's read capability and, for
a remote client, the client holds a grant on it (`communications.read` for mail,
`meetings.read` for Meetings, notes and preps, `constraints.read`, and so on).
Rows, counts and labels come from admitted kinds alone; a client without
`communications.read` sees no mail link, not even counted. For a remote client a
link to a Knowledge Assertion that is `withheld_remote` (R6 section 5.2) is left
out of rows and counts, as the semantic search leaves out its chunks.

No index was added: the read selects by `(principal_id, entity_id)`
(`source_entity_links_by_entity`), and each row's item time is a primary-key
prefix probe of `embedding_chunks`. The order is by that time, so it is computed
for every link the filters admit before the page is cut: a page costs one probe
per admitted link of the entity, not per row returned. That is linear in the
entity's link count; if one entity ever carries too many for that, denormalising `item_time` onto the link row is the
fix, not a change to this read's contract.

### Grants (`chatllm-data-v34`)

`chatllm-data-v34` = v33 + `knowledge.entity_links.read` (`entity_read`,
`DATA_REQUIRED`, always composed). One profile serves ChatLLM, ChatGPT, Grok and
Claude, so the grant is identical across the four (parity rule). Rollout, after
the migration: run `profile-diff` / `profile-plan` per client (it plans exactly
the one add for a v33-converged client) and apply it to all four. v31 and v32
were reserved and never issued; v34 is the number because v33 (WP-RMNT-1)
shipped first.

### Rollback

Revoke the grant on all four clients. `alembic downgrade e3b7a1c95d20` restores
the previous CHECK and refuses (`restrict_violation`) while any audit event names
`knowledge.entity_links.read`. The semantic search filter has no switch: a client
that stops sending `entity_ids` gets the unfiltered search.

## Not built

**Mail to Project through an organization.** ELR-2 planned to relate mail to a
Project by expanding a linked organization to the Projects it participates in.
It is intentionally not built: organization-wide expansion is noisy (every
message from anyone at a large firm would attach to each of its Projects), and
the owner ruled to avoid matching on common company names. Mail reaches a
Project through the existing conversation and participant links of the semantic
constraint sweep, and through person links; revisit only with a precision
measurement that shows the expansion helps.
WP-MPL ([`mail-project-links.md`](mail-project-links.md)) now stores those
conversation and participant links, with project-number tokens, durably.

## Entity proposals (ELR-3a, ELR-3b)

**UNEXECUTED / OPERATOR-GATED.** Applying migration `c4e8a2f61b93` and turning
the step on are operator steps; this section authorizes neither.

### What it does

With `MY_PA_ENTITY_PROPOSALS_ENABLED=true`, every interval the `cycles` plane runs
one bounded, deterministic, **model-free** pass
(`application.entity_proposals`) that turns exact matches the link layer can
already see into **proposals for a person to decide**. It never binds anything
itself. Two kinds, on the link layer's exact rules (section 1.3's party rule and
the email rule of section 1.2), so a proposal and a link never disagree:

| Kind | Source row (read only) | Rule |
| --- | --- | --- |
| `bind_constraint_party` | an `unresolved` BIC / Responsible party of a constraint that is not `void` (open **and closed** constraints alike) | its label (`display_label` when it is non-blank, else `original_label`), normalized, equals exactly one active person's or organization's name, canonical name, typed name or alias (a person label needs two tokens) |
| `bind_meeting_attendee` | attendees not removed, with no `entity_id`, with an `email_normalized`; **one proposal per (entity, normalized address)** (ELR-3b), not per row | the address, case-folded, is exactly one active `email` method (in its window) of an active person or organization |

**Attendees are collapsed (ELR-3b).** The same few addresses recur across
thousands of meetings (the production dry run found 4,688 attendee rows), so
one proposal per row would flood Review with the same decision. Instead the pass
files one `bind_meeting_attendee` proposal per (entity, normalized address): a
reviewer decides the address once. `ambiguous`, `no_match`, `excluded` and
`attendees_seen` still count attendee rows; `candidates` counts collapsed
proposals and `attendee_rows_matched` the rows they cover.

Two holders: no proposal (`ambiguous`). None: `no_match`. A holder listed in
`MY_PA_ENTITY_PROPOSALS_EXCLUDE` (the owner, who attends every meeting): no
proposal (`excluded`). The directory is built with no mention exclusions: a
party label that is exactly a crowded organization's name is still proposed.
Unresolved transcript speakers are out of scope for 3a.

**Closed constraints are included on purpose.** Only `void` constraints are
skipped: binding a closed constraint's party to its entity still makes that
history findable by entity, so a closed constraint's unresolved party is
proposed exactly like an open one's.

**Where they go.** Each candidate is filed through the one proposal write
(`EntityGovernanceService.propose`, the behaviour behind
`entities.proposals.create`) into `entity_proposals`: state `needs_review`,
method `deterministic`, method version `elr-3a.1`, `proposed_by`
`entity_proposals`, a review case on the **canonical Review surface**. A client
holding `review.list` sees each as an `entity_proposal` case (`proposed_kind`,
`method`, `target_entity_id` = the entity it would bind; never the label or the
address), and decides it with `review.decide` (`accept`, `reject`, `defer`, ...).
No new capability, no profile change. Both kinds are **server-produced only**:
`entities.proposals.create` refuses them and its published schema omits them.

The payload names the row and the entity and nothing a person wrote:
`constraint_id` + `party_assignment_id` (or `meeting_id` + `attendee_id`),
`entity_id`, and `evidence_sha256` (SHA-256 of the rule version, kind, rule and
the normalized key it matched). A reviewer reads the label or address through
the constraint or meeting itself. A collapsed attendee proposal's
`meeting_id` + `attendee_id` are a **representative** row (the newest meeting's
at filing time), and it also carries `attendee_count` and `meeting_count`
(decimal strings: how many current unbound rows and distinct meetings the
address covered when filed). The address itself is never in the payload; open
the representative meeting to see it. The representative is a pointer for the
reviewer, not the binding target: if that row is later removed or bound, the
proposal still lists, reviews and decides normally. **The future apply step
must re-resolve the rows by (entity, address)**, the unbound, not-removed
attendees whose address is that entity's, and must not bind the payload's row
alone or trust its counts.

**Idempotent, and a rejection sticks.** The pass never files a candidate whose
dedupe digest any `bind_*` proposal already carries, in any state. For a party
the digest is over the kind and the whole payload; for a collapsed attendee it
is over the kind, `entity_id` and `evidence_sha256` only: the representative
row and the two counts are left out (`proposal_payload._UNDIGESTED_FIELDS`), so
new meetings with the same address move the counts but raise nothing. So a
second pass files nothing, an accepted or rejected proposal is not raised
again, and it returns only when its evidence moves: a different source row (for
a party), a different entity, or a key that now matches differently (for
example a label matching through a new alias, or a new address). A label that
only changes case or spacing is the same evidence. A stored proposal's counts
are as of filing and are not refreshed; `coverage` shows today's.

**Bounded.** At most `MY_PA_ENTITY_PROPOSALS_MAX_PER_PASS` are written per pass,
constraint parties first, then attendees newest meeting first; the rest are
`deferred` to later passes. Only a written proposal spends the budget: a
candidate that fails (`propose_failed`), is `suppressed` or is an
`open_equivalent` does not, so one that fails every pass cannot starve the
candidates behind it.

**Accepting writes nothing.** `bind_constraint_party` and
`bind_meeting_attendee` are intent-only (`SOURCE_BINDING_PROPOSAL_KINDS`, beside
the identity corrections in `INTENT_ONLY_PROPOSAL_KINDS`): acceptance records
the reviewed decision (`accepted`, no `accepted_record_*`) and promotes nothing.
**The party apply is a separate, switched pass (ELR-3c, below).** For an
attendee, `meeting_attendees.entity_id` is platform-wide and owned by the meeting
plane's resolution path, so an accepted `bind_meeting_attendee` stays intent only
until that owner builds its apply. An open proposal whose row is bound, edited
or removed meanwhile stays open; the apply pass re-checks the row before writing.

One `entity_proposals.run` line per pass carries closed counts only:
`parties_seen`, `attendees_seen`, `attendee_rows_matched`, `candidates`,
`ambiguous`, `no_match`,
`excluded`, `already_raised`, `proposed`, `open_equivalent`, `suppressed`,
`deferred`, `propose_failed`, `lookup_failed` (or `run_failed`).

### Settings

| Env | Default | Meaning |
| --- | --- | --- |
| `MY_PA_ENTITY_PROPOSALS_ENABLED` | `false` | compose the step on the `cycles` plane |
| `MY_PA_ENTITY_PROPOSALS_INTERVAL_SECONDS` | `3600` | how often it runs (300..86400) |
| `MY_PA_ENTITY_PROPOSALS_MAX_PER_PASS` | `50` | proposals written per pass (1..1000) |
| `MY_PA_ENTITY_PROPOSALS_EXCLUDE` | empty | comma-separated `ent_...` ids no proposal binds |
| `MY_PA_ENTITY_PROPOSALS_KINDS` | `constraint_party` | comma-separated kinds the pass (step and `run`) files: `constraint_party`, `meeting_attendee` (ELR-3b). A kind left out is not even read |

`MY_PA_ENTITY_PROPOSALS_KINDS` is parsed tolerantly: spaces, case, repeats and
empty items are ignored, and a blank value means the default. An unknown name
never stops a process that loads Settings: the cycles step falls back to
`constraint_party` only and logs one `entity_proposals.kinds_invalid` line
(with the fallback), and `run` / `coverage` refuse with
`{"refused": "kinds_invalid"}` (exit 2) before connecting.

`coverage` derives **both** kinds whatever `MY_PA_ENTITY_PROPOSALS_KINDS` says,
and prints an `enabled_kinds` line plus `enabled: true|false` per kind, so the
attendee dry run can be inspected before attendees are enabled.

**The `coverage` output shape changed in ELR-3b.** ELR-3a printed three lines
(`rows`, a flat `dry_run` with summed counts and `candidates_by_kind`, and
`proposals`). ELR-3b prints four: `rows`, `enabled_kinds`, `dry_run` keyed by
kind (`dry_run.bind_constraint_party.*`, `dry_run.bind_meeting_attendee.*`; the
old flat keys, `already_raised` included, moved under each kind and
`candidates_by_kind` became each kind's `candidates`), and `proposals`
(unchanged). Nothing in the repository parses it; update any operator script
that read the old keys.

### Enable

1. Apply `c4e8a2f61b93` (admits the two kinds to
   `entity_proposals.a_proposal_kind_is_known`; no other change).
2. Check the Review surface serves entity proposals: the gateway needs
   `MY_PA_RELATIONSHIP_INTELLIGENCE_ENABLED` for `review.list` to list
   `entity_proposal` cases, and `MY_PA_RELATIONSHIP_INTELLIGENCE_WRITES_ENABLED`
   for `review.decide` to decide them. With those off the proposals are stored
   but no client sees them.
3. `PYTHONPATH=src python -m my_pa.bootstrap.entity_proposals coverage` (read
   only, counts only): row totals, the enabled kinds, a dry run per kind (seen,
   candidates, ambiguous, no_match, excluded, already raised, enabled; for
   attendees also `attendee_rows_matched`) and the proposals per kind and state.
4. Set `MY_PA_ENTITY_PROPOSALS_EXCLUDE` to the owner's entity id.
5. **Parties only first.** Leave `MY_PA_ENTITY_PROPOSALS_KINDS` unset (or set it
   to `constraint_party`), then either run one pass (`... entity_proposals run`,
   under the step's lock) or set `MY_PA_ENTITY_PROPOSALS_ENABLED=true` and
   recreate the cycles worker. Only `bind_constraint_party` proposals are filed;
   attendee rows are not read.
6. **Then attendees**, once the party proposals have been worked through: rerun
   `coverage` (the `bind_meeting_attendee` dry run shows the collapsed count and
   whether the owner is excluded), set
   `MY_PA_ENTITY_PROPOSALS_KINDS=constraint_party,meeting_attendee` and recreate
   the worker (or run one pass). Parties already raised are not raised again.

### Rollback

Set the switch off and recreate the worker (or drop `meeting_attendee` from
`MY_PA_ENTITY_PROPOSALS_KINDS` to stop attendee proposals alone). Open proposals can be rejected or
invalidated through `review.decide`. `alembic downgrade 02b6d8252972` restores
the previous CHECK and refuses (`restrict_violation`) while any `bind_*`
proposal exists; nothing else references them.

## Applying accepted constraint-party bindings (ELR-3c)

### What it does

Accepting a `bind_constraint_party` proposal on `review.decide` is still intent
only: the decision writes no Constraint. With
`MY_PA_ENTITY_PROPOSALS_APPLY_ENABLED=true` a separate `cycles` step
(`entity_proposal_apply`, own lock, every
`MY_PA_ENTITY_PROPOSALS_INTERVAL_SECONDS`, at most
`MY_PA_ENTITY_PROPOSALS_MAX_PER_PASS` per pass, the rest `deferred`) applies each
accepted (`accepted` / `corrected_accepted`, the correction's payload for the
latter) proposal that has not been applied yet
(`application.entity_proposal_apply`). The step is independent of
`MY_PA_ENTITY_PROPOSALS_ENABLED`: filing can be off while accepted ones apply.

**The write is Constraint Management's, never ELR's.** Each proposal is one
transaction on the Constraint unit of work: the proposal row and the Constraint
row are locked, then the preconditions are re-checked and, if they hold,
`ConstraintManagementService.update` replaces the one party slot (`bic` or
`responsible`, located by `party_assignment_id`'s role and ordinal) with an
`entity` party naming the proposal's entity, keeping the preserved wording as its
label. It runs with `expected_version` = the locked version, actor `system`,
idempotency key `entity-proposal-apply-<proposal_id>` and Record Event source
`entity_proposals.apply`, so the Constraint gets what any update gets: version
+1, a revision, an `applied` receipt in `project_constraint_history`, an
`updated` Record Event (`changed_fields` `bic` or `responsible`), and Constraint
Management's own check that the entity is in the Principal's partition. Slot
identities are derived from (constraint, role, ordinal), so the rewrite keeps
every sibling slot's `party_assignment_id`. No migration, capability, profile or
grant: the pass is an internal worker step, like the proposal pass.

**Preconditions, re-checked under the locks.** In order; the first that fails is
a closed stale reason, nothing is written to the Constraint, and the proposal is
closed `invalidated` with `invalidated_reason = apply_stale:<reason>` (its
`decided_by` / `decided_at` / `decision_reason` keep the reviewer's acceptance):

| Reason | Meaning |
| --- | --- |
| `constraint_missing` | the Constraint is gone from this partition |
| `constraint_void` | the Constraint was voided |
| `party_missing` | the slot no longer exists |
| `party_already_bound` | the slot already names this entity (bound by hand) |
| `party_resolved` | the slot is no longer `unresolved` (another entity, or the Principal) |
| `label_changed` | the slot's wording no longer hashes to the proposal's `evidence_sha256` |
| `entity_unavailable` | the entity is gone, not `active`, or not in this partition |

A stale proposal's digest stays raised, so the proposal pass never re-files it;
if the wording changed and still names exactly one entity, the new evidence is a
new digest and a fresh proposal is filed for review.

**Idempotent.** The applied marker is the Constraint receipt under the apply key
(no `accepted_record_*` is written: their CHECK admits only entity-plane record
families, and widening it would be a migration). An applied proposal is not
listed again; a pass that finds the receipt under the Constraint lock counts
`already_applied` and writes nothing. Rejected, deferred and open proposals are
never read.

**Failures never block the queue.** The entity row is read `FOR SHARE` inside
the apply transaction, so a merge or archive waits until the binding commits.
A deterministic refusal from Constraint Management (an operation rule, an entity
outside the partition, a domain invariant, an idempotency conflict) applies
nothing and closes the proposal `invalidated` with
`apply_refused:<stable code>`; it is never retried. Any other failure rolls its
transaction back (`apply_failed`): that proposal is then tried after every
proposal that has not failed, and after 3 failures in one worker process it is
set aside (`quarantined`, spending no budget) until the process restarts, so a
bad row can never hold the budget against the good ones behind it. A
`corrected_accepted` proposal whose correction is missing or malformed is never
applied from its original payload (the entity the reviewer corrected away from):
it is counted `corrected_payload_missing` and left accepted; a malformed
original payload is `payload_invalid`. Investigate either by hand.

One `entity_proposal_apply.run` line per pass, closed counts only:
`accepted_unapplied`, `applied`, `already_applied`, `not_accepted`, `deferred`,
`apply_failed`, `apply_refused`, `quarantined`, `corrected_payload_missing`,
`payload_invalid`, `lookup_failed`, `stale_<reason>` per reason above (or
`run_failed`).

### How the review plane shows it

`review.list` shows an applied proposal as `accepted` (with no
`accepted_record_id`); the binding itself is visible on the Constraint (the
party is an entity party, its history has a `system` receipt whose idempotency
key names the proposal). A stale one shows `invalidated`, latest disposition
`accept`; its `invalidated_reason` (`apply_stale:<reason>`, or
`apply_refused:<code>` for a deterministic refusal) is on the proposal row. `entity_proposals coverage` prints an `apply` line: `enabled` and
`accepted_unapplied` (accepted party proposals not applied yet).

### Enable (and what happens to earlier acceptances)

1. `... entity_proposals coverage`: note `apply.accepted_unapplied`.
2. Set `MY_PA_ENTITY_PROPOSALS_APPLY_ENABLED=true` on the cycles worker and
   recreate it. Every proposal accepted while the switch was off is picked up by
   the first passes (oldest decision first, `MAX_PER_PASS` at a time); nothing
   needs re-deciding. One pass on demand:
   `PYTHONPATH=src python -m my_pa.bootstrap.entity_proposals apply` (under the
   step's lock; refuses `{"refused": "apply_disabled"}` while the switch is off,
   so accepting stays intent only for the operator too).
3. Check the `entity_proposal_apply.run` line and that
   `apply.accepted_unapplied` falls to 0.

### Rollback

Set the switch off and recreate the worker: accepting goes back to intent only
and nothing already applied is touched. An applied binding is undone like any
Constraint edit, through `constraints.update` (set the party back), which is
itself versioned and receipted; to find what the pass applied, read
`project_constraint_history` rows whose `idempotency_key` starts
`entity-proposal-apply-` (each names its proposal and the revision it produced).
A proposal closed `apply_stale:*` is not reopened; if the binding is still
wanted, bind the party through `constraints.update` or let the next proposal
pass file a fresh proposal on new evidence.

