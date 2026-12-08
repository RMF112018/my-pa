# Source entity links (WP-ELR-1)

**UNEXECUTED / OPERATOR-GATED.** Nothing here has been run against the canonical
database or the NAS. Applying migration `a7e2c4b19d36` and turning the step on are
operator steps; this document authorizes neither.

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
* a **resolver** (`domain.search.entity_links.RESOLVERS[kind]`): pure, from that
  input and the `EntityDirectory` to a `Resolution`: distinct
  `(entity_id, role, method)` links plus counted outcomes from the closed count
  names. It composes the shared exact rules through `LinkCollector`
  (`email`, `person_name`) or reads the directory's `names` and `entity_types`
  for a rule of its own.

Each resolver also declares the **directory scope** it reads
(`DirectoryScope`): `email` (mail participants, meeting attendees),
`person_name` (persons' names, aliases and display names: transcript and note
speakers, standup members) or `name` (persons and organizations, for ELR-1b's
mention resolver). Each scope has its own digest, and a kind's sources are
re-resolved only when the digest of *its* scope moves.

Optionally, a kind whose link input is not covered by the index's source version
registers a fingerprint statement in `FINGERPRINTS` (mail: its participant count,
sound because participant rows are insert-only, pinned by
`tests/architecture/test_communication_participants_are_insert_only.py`; a
meeting: a digest of its attendee rows; a standup item: its team member).
The table admits every index source kind and every role below already, and the
step and the `coverage` CLI iterate over the registered kinds, so a new resolver
needs no migration, no step change and no CLI change. (The registry is two
entries, not one, because loading is I/O and belongs to the persistence layer
while the rules are pure domain code.)

Roles (closed CHECK): `sender`, `recipient`, `cc`, `attendee`, `organizer`,
`speaker`, `member`, `author`, `bic`, `responsible`, `mention`. Methods (closed
CHECK): `email_exact`, `name_exact`, `alias_exact`.

ELR-1 registers only the four resolvers below. **ELR-1b** (a follow-up package)
is planned to register, with no framework change: constraint parties (roles
`bic`/`responsible`), task comment and report authors (`author`), and a
dictionary mention resolver (`mention`: exact, word-boundary, unambiguous, with a
minimum name length) over constraint, task, capture, knowledge assertion, meeting
note/prep/transcript, intelligence artifact and schedule activity text.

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
`links_removed`, and `deferred` (time budget), `source_failed`, `lookup_failed`,
`sweep_failed`. No address, name, id or database error text is ever logged.

## 2. Settings

| Env | Default | Meaning |
| --- | --- | --- |
| `MY_PA_ENTITY_LINKS_ENABLED` | `false` | the switch; needs no local model |
| `MY_PA_ENTITY_LINKS_INTERVAL_SECONDS` | `900` | how often the step runs (own lock) |
| `MY_PA_ENTITY_LINKS_MAX_SOURCES` | `2000` | sources resolved per pass |
| `MY_PA_ENTITY_LINKS_MAX_SECONDS` | `120` | the longest a pass resolves sources |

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
   entities linked and the linked share. Counts only.

**Any single active-key change** -- not only a bulk import -- re-resolves every
indexed source of the kinds whose scope it touches: one new, edited or retired
email re-queues all mail and meetings; one new person name or alias, or a person
deactivated, re-queues all transcripts, notes and standup items. They are worked
off over the following passes, `MY_PA_ENTITY_LINKS_MAX_SOURCES` at a time, after
any never-linked source. A directory that changes every interval therefore keeps
the older sources of the affected kinds in a refresh backlog; their links stay
as last resolved meanwhile (an entity no longer `active` is swept at once).

**Links follow the index.** A source no longer in `embedding_chunks` loses its
links at the next sweep. A local-model switch or a kind purge in the vector
index (`local-model-index.md`) therefore removes the links of the affected
sources until they are re-indexed; the next passes then link them again as
never-linked sources.

## 4. Rollback

* Step: set `MY_PA_ENTITY_LINKS_ENABLED=false` and recreate the scheduler. The
  rows stay and nothing reads them.
* Rows (optional): `DELETE FROM knowledge.source_entity_links;` and
  `DELETE FROM knowledge.source_entity_link_states;` -- derived data, rebuilt by
  the next pass.
* Schema: `alembic downgrade 9f3c7d2e5a18` drops both tables.
