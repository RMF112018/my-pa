# RI final-completion Relationship Memory access delta

This additive record supersedes only the identity-correction table-reach clauses in
`RM-API-AC-002`; the 2026-08-22 acceptance package remains historical evidence for
everything else.

`entities.merge.preview` reads three of the eight (`relationship_memories`,
`relationship_memory_context_links`, `relationship_memory_proposals`) and
`entities.merge.preview` writes none of the eight. `entities.merge` reads four of the eight (`relationship_memories`,
`relationship_memory_context_links`, `relationship_memory_proposals`, `relationship_memory_versions`) and
`entities.merge` writes three of the eight (`relationship_memories`, `relationship_memory_context_links`,
`relationship_memory_proposals`). `entities.split.preview` reads three of the eight
(`relationship_memories`, `relationship_memory_context_links`,
`relationship_memory_proposals`) and writes none of the eight. `entities.split` reads four
of the eight (`relationship_memories`, `relationship_memory_context_links`,
`relationship_memory_proposals`, `relationship_memory_versions`) and writes three of the eight (`relationship_memories`,
`relationship_memory_context_links`, `relationship_memory_proposals`).

Merge and split change only exact opaque subject/context bindings under guarded
before/after state while retaining immutable origin subjects. They read or write no memory
statement or evidence payload.

**WP-RE-04 Phase 4B (Record Event feed, 2026-09-29):** merge and split additionally read
`relationship_memory_versions`, and from it select only the `classification` column -- of
the memory's current version -- matched on the join key `memory_version_id` under the
Principal partition (`memory_feed_facts` / `context_link_owner`; the context-link owner
lookup also joins on `memory_version_id` and `memory_id`). Every `relationship_memory`
Record Event they stage stores that classification (operator ruling OD-8 (i), Manager
ruling MR-06). No statement, structured value, evidence payload or any other version column
is read; `tests/security/test_record_events_carry_no_payload.py` holds the read to those
columns.

**WP-RE-06 (Record Event feed read, 2026-09-30):** `record_events.list` reads two of the eight
(`relationship_memories`, `relationship_memory_versions`) and writes none of the eight. The
reach exists only for a remote caller, inside the operator-ruled OD-8 (i) `EXISTS` that
withholds every Record Event of a memory whose current version is `restricted_local`: it
joins `relationship_memories.memory_id` and `current_version_id` to
`relationship_memory_versions.memory_version_id` under the Principal partition and compares
that version's `classification`. No memory column enters a returned row -- a feed item
carries only the event's own metadata -- and no statement, structured value, evidence
payload or any other memory or version column is read;
`tests/security/test_record_events_carry_no_payload.py` holds the reader to those columns.

**KLP-WP-03 (Knowledge Assertion plane, 2026-10-04):**
`knowledge.assertions.read` reads one of the eight (`relationship_memory_versions`) and writes
none of the eight; `knowledge.assertions.list` reads one of the eight
(`relationship_memory_versions`) and writes none of the eight; `knowledge.assertions.search`
reads one of the eight (`relationship_memory_versions`) and writes none of the eight;
`knowledge.assertions.history` reads one of the eight (`relationship_memory_versions`) and
writes none of the eight; `knowledge.assertions.reveal` reads one of the eight
(`relationship_memory_versions`) and writes none of the eight. Each of those five reaches it
only for a remote caller, inside the R6 section 5.2 `withheld_remote` `EXISTS`, comparing the
`classification` of every version of a cited memory under the Principal partition to withhold
the assertion; no memory column enters a returned row.
`knowledge.assertions.create` reads one of the eight (`relationship_memory_versions`) and writes
none of the eight: for a cited memory
it reads each version's `statement_sha256` and `classification` under the Principal partition,
to verify the cited digest and take the rank-max class onto the Knowledge evidence row. No
statement, structured value or evidence payload is read.

**KLP-WP-04 slice B2 (autonomous submit, 2026-10-05):**
`knowledge.assertions.submit` reads two of the eight (`relationship_memories`,
`relationship_memory_versions`) and writes none of the eight: for a cited memory it reads each
version's `statement_sha256` and `classification` under the Principal partition (digest check,
rank-max class onto the evidence row); its trigger-visibility check applies the feed's remote
predicate (a memory event's current version class, keys only), and the `current_lifecycle`
mask compares version classes inside the R6 section 5.2 `withheld_remote` `EXISTS`. No
statement, structured value or evidence payload is read.

**KLP-WP-04 slice C (Knowledge Review, 2026-10-05):**
`review.list` reads three of the eight (`relationship_memory_proposals`,
`relationship_memory_review_decisions`, `relationship_memory_versions`) and writes
none of the eight; `review.decide` reads four of the eight (`relationship_memory_proposals`,
`relationship_memory_review_decisions`, `relationship_memory_proposal_evidence`,
`relationship_memory_versions`) and writes seven of the eight (`relationship_memories`,
`relationship_memory_versions`, `relationship_memory_context_links`,
`relationship_memory_evidence_links`, `relationship_memory_review_decisions`,
`relationship_memory_proposals`, `relationship_memory_proposal_evidence`). The one added read
of each is `relationship_memory_versions.classification` (keys and that column only), inside
the R6 section 5.3 proposal-effective-class `EXISTS` that withholds a Knowledge Review case
from a remote caller before the page LIMIT and before any decide lock. No memory column enters
a returned row; the memory branches are otherwise unchanged.

**KLP-WP-05 (cross-run Record Event provenance, 2026-10-06):**
`record_events.provenance` reads two of the eight (`relationship_memories`,
`relationship_memory_versions`) and writes none of the eight. The reach exists only for a
remote caller: the event and each of its cited trigger events pass the feed's own visibility
predicate, whose OD-8 (i) `EXISTS` joins `relationship_memories.memory_id` and
`current_version_id` to `relationship_memory_versions.memory_version_id` under the Principal
partition and compares that version's `classification`, and whose R6 section 5.2 Knowledge
term compares the `classification` of every version of a cited memory. No memory column enters
the answer, and no statement, structured value or evidence payload is read.

**KLP-WP-06 (Knowledge Assertion context plane, 2026-10-06):**
`context.prepare` reads one of the eight (`relationship_memory_versions`) and
writes none of the eight, and only through its Knowledge Assertion plane: a remote search applies the R6
section 5.2 `withheld_remote` `EXISTS` before its LIMIT, and every caller's item annotation
applies the section 5.2 class term, each comparing the `classification` of every version of a
cited memory under the Principal partition. No memory column enters the package, and no
statement, structured value or evidence payload is read.

**Record lineage S3 (`issues.timeline`, 2026-10-19):**
`issues.timeline` reads two of the eight (`relationship_memories`,
`relationship_memory_versions`) and writes none of the eight. The reach exists only for a
remote caller: the timeline's native plane passes the feed's own visibility predicate,
imported whole (S3 contract section 7.3, R3-F03), whose OD-8 (i) `EXISTS` joins
`relationship_memories.memory_id` and `current_version_id` to
`relationship_memory_versions.memory_version_id` under the Principal partition and compares
that version's `classification`. Its families are an Issue member's (Task, Commitment,
Constraint, Meeting, Capture) and never `relationship_memory`, so the term matches no event.
No memory column enters the answer, and no statement, structured value or evidence payload is
read.

**WP-ELR-2a (`knowledge.entity_links.read`, 2026-12-10):**
`knowledge.entity_links.read` reads one of the eight (`relationship_memory_versions`) and
writes none of the eight. The reach exists only for a remote caller: its link count and link
page apply the R6 section 5.2 `withheld_remote` `EXISTS` to every link whose source is a
Knowledge Assertion, comparing the `classification` of every version of a cited memory under
the Principal partition. No memory column enters the answer, and no statement, structured
value or evidence payload is read.
