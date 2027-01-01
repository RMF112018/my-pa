"""A principal-partitioned table is reached through `principal_scope`, or it is registered.

WP-04. The governing invariant is that every durable user-owned record is scoped
to the authenticated Principal. `infrastructure.persistence.principal_scope` is
the mechanism: it fails closed on a missing context, refuses a table that has no
partition column at all, and recognises both partition vocabularies in one
place. What it could not do, until this module existed, is notice a call site
that simply did not use it.

That is not hypothetical. `SqlRelationshipRepository` stamped `principal_id` on
every INSERT and then issued seven UPDATEs and most of its SELECTs with no
partition predicate at all, for the whole of WP-09 and WP-06, with no test that
would have said so. Three of its reads *did* carry the partition — written by
hand, as `relationship_people.c.principal_id == self._principal_id` — which is
the shape of the defect rather than a defence against it: a predicate written at
the call site is one a neighbouring call site can forget.

Four claims, separated because they fail for different reasons:

1. **Every production module that names a partitioned table is accounted for.**
   Either it reaches the partition through `principal_scope`, or it is in
   `QUARANTINED` with a reason. Exact set equality, so a module that starts
   naming a partitioned table has to be argued about here rather than merged
   quietly.
2. **A module registered as guarded actually calls the guard**, rather than
   importing it and then not using it.
3. **Raw SQL carries the partition on every table reference it makes.** The
   expression language is where `principal_scope` can intervene; a `text()`
   block is where it cannot, so each `FROM`/`JOIN`/`UPDATE` naming a partitioned
   table must constrain that alias's partition column against a bound
   parameter.
4. **A hand-written partition comparison is registered or refused.** Seventeen
   exist today, all in planes this package did not repair; the registry is exact,
   so an eighteenth fails the build. The comparison is matched off an arbitrary
   attribute chain, not off a bare name: `plane.table.c.principal_id == …` was
   invisible to the first version of the matcher, and an independent review
   substituted exactly that for `partition_criterion(...)` in
   `reap_abandoned_jobs` with all 140 tests still green.
5. **A guarded module is checked statement by statement, or is registered as
   only checked as a whole.** Claim 1 asks whether a module calls the guard
   *anywhere*, and `jobs.py` answered yes on the strength of `claim_job` and
   `enqueue_job` while `job_for` and `job_state` read the plane with nothing but
   an operation id — visible to neither the guarded set nor `QUARANTINED`. Four
   modules now account for every statement; the rest say so. `knowledge.py`'s
   account is quantified over every *mention* of a partitioned table rather than
   over a list of statement kinds, because the list-of-kinds form left three
   unpartitioned reads of `enrollments` invisible to this whole suite.

Nothing here opens a connection, reaches a source, or touches a database. It
parses the source tree, so a violation is caught even when nothing executes the
offending module.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from functools import cache
from pathlib import Path
from typing import Final

import pytest
from sqlalchemy import Table

from my_pa.infrastructure.persistence import tables as declarations

ROOT: Final = Path(__file__).resolve().parents[2]
SOURCE: Final = ROOT / "src"
PACKAGE: Final = SOURCE / "my_pa"

#: The module every partition predicate has to come from.
GUARD_MODULE: Final = "my_pa.infrastructure.persistence.principal_scope"

#: The names that module publishes which *reach* a partition. `PrincipalContext`
#: is deliberately absent: carrying the context is not using it.
GUARD_CALLS: Final = frozenset(
    {
        "capture_context",
        "matching_partition_criterion",
        "partition_criterion",
        "principal_bound_values",
        "principal_scoped",
    }
)

#: The two partition vocabularies, as column names. Kept here rather than
#: imported from `principal_scope` so this module measures the schema
#: independently of the code it is checking.
PARTITION_COLUMNS: Final = ("principal_id", "owner_principal_id")

#: Where a table declaration lives. Excluded from every module scan below,
#: because declaring a partitioned table is not querying one.
DECLARATIONS: Final = PACKAGE / "infrastructure" / "persistence" / "tables.py"

#: Modules that reach a partitioned table through `principal_scope`.
#:
#: `capture_pipeline.py` is here because it derives a `PrincipalContext` from the
#: *stored* owner of the version it is processing and hands it to the modules
#: that query — it names `capture_versions` to read that owner and nothing else.
REACHED_THROUGH_THE_GUARD: Final = frozenset(
    {
        # The LMO constraint source gateway grounds both source rows and the
        # title linkage in the authenticated owner-supplied processing grant.
        "bootstrap/constraint_local_model.py",
        "infrastructure/jobs/capture_pipeline.py",
        # WP-03's re-enrichment plane, and the same shape as the line above it:
        # it derives the Principal from the *stored* work row it holds the
        # lease on and scopes every subsequent statement through
        # `partition_criterion` -- the merged-away subquery over `entities`,
        # the candidate read and the rebinding `UPDATE` over
        # `entity_observations`, both correlated `EXISTS` subqueries over
        # `entities` and `entity_aliases`, and the settlement correction over
        # `entity_reenrichment_work`. It names
        # `entity_reenrichment_work.principal_id` to read that owner and
        # nothing else.
        "infrastructure/jobs/reenrichment.py",
        # UI-IMP-WP17 product-owned overlay; every read uses partition_criterion,
        # insert uses principal_bound_values.
        "infrastructure/persistence/canvas_workspace.py",
        # WP-CEREF's log-row to Constraint pairing: every read through
        # `principal_scoped`, the join through `matching_partition_criterion`, the
        # retire through `partition_criterion`, the insert through
        # `principal_bound_values`.
        "infrastructure/persistence/constraint_external_refs.py",
        # SCI-EB: the unfinished work before the daily briefing starts. Every count, read
        # and join through `partition_criterion`; it writes nothing.
        "infrastructure/persistence/daily_open_work.py",
        # WP-CITE: the citation lookups. Every read through `partition_criterion`
        # (each joined table too), the one outer join through
        # `matching_partition_criterion`; it writes nothing.
        "infrastructure/persistence/citations.py",
        # WP-CSIG: signals read through `principal_scoped`, join through
        # `matching_partition_criterion`, retire through `partition_criterion` and insert
        # through `principal_bound_values`.
        "infrastructure/persistence/constraint_signals.py",
        # WP-LMR-1: the vector index and its source registry. Every read through
        # `principal_scoped`, every join and correlated subquery through
        # `matching_partition_criterion` or `partition_criterion`, every delete
        # through `partition_criterion`, every insert through `principal_bound_values`.
        "infrastructure/persistence/embedding_chunks.py",
        # PREPLOOP WP2/WP3: prep plans, runs, items, the extraction ledger and the
        # evidence existence check. Every read through `principal_scoped`, every
        # insert through `principal_bound_values`; nothing updates or deletes.
        "infrastructure/persistence/meeting_prep.py",
        # PREPLOOP WP4: prep grades, reviewer leases, rulings and the grading
        # failure ledger. Reads through `principal_scoped`, joins and correlated
        # subqueries through `matching_partition_criterion`, the lease UPDATEs and
        # the over-budget reopen DELETE and UPDATE through `partition_criterion`,
        # every insert through `principal_bound_values`.
        "infrastructure/persistence/prep_reviews.py",
        # MPI-DDEP 07: a Meeting's prep versions, and one project's Constraints with their
        # parties and entities, all read-only. Every read through `principal_scoped`, every
        # join through `matching_partition_criterion`; it writes nothing.
        "infrastructure/persistence/prep_sources.py",
        # PREPLOOP WP5/WP6: gap searches and reports, lessons and lesson events.
        # Reads through `principal_scoped`, the applied-runs join through
        # `matching_partition_criterion`, the lesson CAS UPDATE through
        # `partition_criterion`, every insert through `principal_bound_values`.
        "infrastructure/persistence/prep_lessons.py",
        # SCI-WP03 slice 2's derived situation ledger: every read and lock (the
        # root's FOR UPDATE / FOR SHARE, the fence heads' FOR SHARE) through
        # `principal_scoped`, the dependency head's max through
        # `partition_criterion`, every insert through `principal_bound_values`;
        # nothing updates or deletes (the tables refuse both).
        "infrastructure/persistence/sci_situation_ledger.py",
        # WP-ELR-1's source entity links: every read through `principal_scoped`
        # (the index, the directory and the mention tables), every join and
        # correlated subquery through `matching_partition_criterion` or
        # `partition_criterion`, every delete through `partition_criterion`, every
        # insert (the state upsert included) through `principal_bound_values`.
        "infrastructure/persistence/entity_links.py",
        # WP-MPL's mail project links: every read through `principal_scoped`, the
        # reused Constraint signal joins through `matching_partition_criterion`,
        # every UPDATE and DELETE through `partition_criterion`, every insert
        # through `principal_bound_values`.
        "infrastructure/persistence/mail_project_links.py",
        # WP-PDI-1's Project Document Intelligence admission catalog: every
        # statement names the project and reaches the partition through the
        # module's `_mine` helper (`partition_criterion`), a `principal_scoped`
        # read, a `matching_partition_criterion` join or `principal_bound_values`.
        "infrastructure/persistence/project_documents.py",
        # WP-PDI-9's mirror registration, receipts, observations and bindings, in the
        # same shape: the inherited `_mine` (`partition_criterion`), joins through
        # `matching_partition_criterion`, inserts through `principal_bound_values`.
        "infrastructure/persistence/project_document_mirror.py",
        # WP-PDI-10's extraction queue, attempts and staged passages, in the same
        # shape: the inherited `_mine` or `partition_criterion`, joins through
        # `matching_partition_criterion`, inserts through `principal_bound_values`.
        "infrastructure/persistence/project_document_extraction.py",
        # WP-PDI-11's classification queue, attempts and values, and its reads, in
        # the same shape: `_mine` or `partition_criterion`, joins through
        # `matching_partition_criterion`, inserts through `principal_bound_values`.
        "infrastructure/persistence/project_document_classification.py",
        # EIX-1's enrichment queue, chunk notes and key facts, and its reads, in the
        # same shape: `_mine` or `partition_criterion`, joins through
        # `matching_partition_criterion`, inserts through `principal_bound_values`.
        "infrastructure/persistence/project_document_enrichment.py",
        # WP-PDI-12's CONTENT writer records and reads, in the same shape: `_mine` or
        # `partition_criterion`, joins through `matching_partition_criterion`,
        # inserts through `principal_bound_values`.
        "infrastructure/persistence/project_document_content_writer.py",
        # WP-PDI-4's passage semantic index: the state store (`_mine` or
        # `partition_criterion`, inserts through `principal_bound_values`) and the
        # reads' semantic candidates and live coverage (the guarded current-passage
        # select, chunks joined through `matching_partition_criterion`).
        "infrastructure/persistence/project_document_semantic.py",
        "infrastructure/persistence/project_document_reads.py",
        # WP-NIX-2's register and corpus search, read only: every statement composes
        # `partition_criterion` per table (or the inherited `_mine`), and joins
        # roots to observations through `matching_partition_criterion`.
        "infrastructure/persistence/project_document_register.py",
        # WP-PDI-5's relation, membership and state store and its read facts, in the
        # same shape: `_mine` or `partition_criterion`, joins through
        # `matching_partition_criterion`, inserts through `principal_bound_values`.
        "infrastructure/persistence/project_document_relations.py",
        # WP-PDI-14's append-only association records and their live-head reads:
        # `partition_criterion` / `_mine` on the caller's capture context, the
        # successor anti-join through `matching_partition_criterion`, inserts
        # through `principal_bound_values`.
        "infrastructure/persistence/project_document_associations.py",
        "infrastructure/persistence/project_document_association_store.py",
        # WP-ELR-3a's proposal pass reads: every SELECT through `principal_scoped`
        # (both sides of the party/constraint and attendee/meeting joins, each
        # join also `matching_partition_criterion`); it inserts nothing itself
        # (its one write is `SqlEntityRepository.record_proposal`). WP-ELR-3c's
        # apply store: reads `principal_scoped`, correlated subqueries and its one
        # UPDATE (a stale accepted proposal) `partition_criterion`.
        "infrastructure/persistence/entity_proposals.py",
        "infrastructure/persistence/capture.py",
        # CRL-WP-03's Capture root lifecycle repository. Every statement it
        # builds reaches the partition: the root lock, the latest-event and
        # history reads and the receipt lookup through `principal_scoped`, the
        # event and receipt inserts through `principal_bound_values`, and the job
        # lock and the job UPDATEs (suspend, resume, and the neutral policy pause)
        # through `partition_criterion` (the lock also joins `capture_versions`
        # under `matching_partition_criterion`).
        "infrastructure/persistence/capture_lifecycle.py",
        # WP-10's client plane. Three of its four statements reach the partition
        # — the insert through `principal_bound_values`, the revoke through
        # `partition_criterion`, the listing through `principal_scoped`. The
        # fourth is `authenticate_client`, which is registered below for the
        # reason `jobs.job_principal` is: it *derives* the Principal.
        "infrastructure/persistence/capture_clients.py",
        "infrastructure/persistence/apple_bridge_credentials.py",
        "infrastructure/persistence/capture_search.py",
        "infrastructure/persistence/continuity_read.py",
        # PC-CM-IMP-WP02's Constraint Management plane. Every statement it builds
        # -- the settings, category, constraint, party, revision and two receipt
        # tables -- composes `_mine` (a one-line wrapper over
        # `partition_criterion`, used by every SELECT through `principal_scoped`
        # and by every UPDATE and DELETE directly) or `_bound` (a one-line
        # wrapper over `principal_bound_values`). It writes no hand-written
        # partition comparison at all, which is why it is absent from
        # `HAND_WRITTEN_COMPARISONS`.
        "infrastructure/persistence/constraints.py",
        # The generalized entity plane. Every statement it builds — four reads,
        # four writes, and the entity-reference guard the writes call first —
        # goes through `partition_criterion` or `principal_bound_values`, so it
        # is registered statement-level below rather than per-module.
        "infrastructure/persistence/entity.py",
        # WP-MTG-02's Meeting records plane, in the `constraints.py` shape: every
        # SELECT and UPDATE composes `_mine` over `partition_criterion`, every
        # INSERT composes `_bound` over `principal_bound_values`, and every
        # correlated predicate between two tables composes
        # `matching_partition_criterion`. No hand-written partition comparison.
        "infrastructure/persistence/meetings.py",
        # Communications intelligence WP3a's ingestion lifecycle and
        # communications rows, in the `meetings.py` shape: every SELECT and
        # UPDATE composes `_mine` over `partition_criterion`, every INSERT
        # `_bound` over `principal_bound_values`, and the item-to-message and
        # observation-to-item joins `matching_partition_criterion`. No
        # hand-written partition comparison.
        "infrastructure/persistence/ingestion.py",
        "infrastructure/persistence/communications.py",
        "infrastructure/persistence/smoke_fixture_visibility.py",
        "infrastructure/persistence/smoke_fixture_retirement.py",
        # Communications intelligence WP3b's meeting sync staging and
        # reconciliation rows, in the same shape: every SELECT and UPDATE
        # composes `_mine`, every INSERT (the idempotent review mark included)
        # `_bound`, and the publication-to-snapshot join
        # `matching_partition_criterion`.
        "infrastructure/persistence/meeting_sync.py",
        # WP-RMNB's meeting notebook ledger and its Meeting reads, in the same
        # shape: every SELECT composes `_mine`, the ledger upsert `_bound`, the
        # ledger-to-Meeting join `matching_partition_criterion`.
        "infrastructure/persistence/meeting_notebooks.py",
        # WP-RMNT-1's notebook reads, pages and transcriptions, in the same shape:
        # every SELECT and UPDATE composes `_mine`, every INSERT `_bound`, and the
        # delivery-to-Meeting, read-to-Meeting and newest-transcription joins
        # `matching_partition_criterion`.
        "infrastructure/persistence/meeting_notebook_reads.py",
        # MPI-DDEP D2's prep job ledger and its Meeting roster read: every SELECT
        # composes `principal_scoped`, the UPDATE `partition_criterion`, the INSERT
        # `principal_bound_values`, the Meeting-to-series join
        # `matching_partition_criterion`. No DELETE, no hand-written comparison.
        "infrastructure/persistence/prep_dispatch.py",
        # MPI-DDEP 07's protected write, worker rows, research records and watch: every
        # SELECT composes `principal_scoped`, each UPDATE and DELETE `partition_criterion`,
        # each INSERT `principal_bound_values`. No hand-written comparison.
        "infrastructure/persistence/prep_writes.py",
        "infrastructure/persistence/prep_service.py",
        "infrastructure/persistence/prep_watch.py",
        # MPI-DDEP 08's requests and wakes: every SELECT composes `principal_scoped`, each
        # UPDATE `partition_criterion`, each INSERT `principal_bound_values`. No DELETE.
        "infrastructure/persistence/research_exchange.py",
        # What a request leaves behind: every SELECT composes `principal_scoped`, each UPDATE and
        # each DELETE `partition_criterion`. It inserts nothing.
        "infrastructure/persistence/research_cleaning.py",
        # MPI-DDEP D3 R02B's notebook edition ledger and its Meeting read: every SELECT
        # composes `principal_scoped`, the UPDATE `partition_criterion`, the INSERT
        # `principal_bound_values`; so do the holds of older notebooks and the outbox of
        # the notices, whose one join to the Meeting composes
        # `matching_partition_criterion`. No DELETE, no hand-written comparison.
        "infrastructure/persistence/meeting_notebook_editions.py",
        # SCI-EB's daily report notebook ledger: every SELECT and UPDATE composes
        # `_mine`, every INSERT `_bound`. No join, no DELETE.
        "infrastructure/persistence/report_notebooks.py",
        # WP-SUS-1's standup list snapshots and items: every SELECT composes
        # `principal_scoped`, every INSERT (the ON CONFLICT snapshot included)
        # `principal_bound_values`. No join, no UPDATE, no DELETE.
        "infrastructure/persistence/standup_snapshots.py",
        # WP-SUS-2's standup signal runs and signals: every SELECT composes
        # `principal_scoped`, each join `matching_partition_criterion`, the UPDATEs
        # and the superseded-signal DELETE `partition_criterion`, every INSERT
        # `principal_bound_values`.
        "infrastructure/persistence/standup_signals.py",
        # Project reports WP3P-S3's raw-export, derivation and binding rows, in
        # the same shape: every SELECT and UPDATE composes `_mine` (the
        # current-derivations view included), every INSERT (the get-or-create
        # record included) `_bound`. No join, no hand-written comparison.
        "infrastructure/persistence/project_reports.py",
        # Project reports WP4P-S2's reads, in the same shape: every SELECT
        # composes `_mine` over `partition_criterion`, and every join (the
        # current-derivations view, the detail row role, the record, the
        # lifecycle snapshot, path and binding rows) and every correlated value
        # predicate `matching_partition_criterion`. It writes nothing.
        "infrastructure/persistence/project_report_reads.py",
        # SCI-WP02 slice 1's project-report history (the as-known-at adapter's
        # read): every SELECT composes `_mine` over `partition_criterion`, the
        # lifecycle-snapshot join `matching_partition_criterion`. It writes nothing.
        "infrastructure/persistence/sci_project_report_history.py",
        # Record lineage S1's Issue plane, in the same shape: every SELECT and
        # UPDATE composes `_mine` or `principal_scoped`, every INSERT `_bound`,
        # and every correlated predicate `matching_partition_criterion`.
        "infrastructure/persistence/issues.py",
        # WP-RE-01's Record Event feed. Its two writes -- the allocator
        # upsert on `record_event_sequences` and the ordered insert into
        # `record_events` -- both compose `_bound` over `principal_bound_values`.
        # WP-RE-06's reads (the one-statement page, the position lookup and the
        # causation probe) scope every table they name -- both feed aliases, the
        # two memory tables of the OD-8 predicate, and (WP-RE-08) the two
        # `capture_versions` aliases of its capture analogue -- through
        # `partition_criterion`. It writes no hand-written partition comparison.
        "infrastructure/persistence/record_events.py",
        # Record lineage S1 (ADR-015). Its read-only head rebuild scopes
        # `record_links` through `principal_scoped` and joins
        # `record_link_revisions` by `matching_partition_criterion`. It writes no
        # hand-written partition comparison.
        "infrastructure/persistence/record_lineage.py",
        # Reports Modernization WP02's general report plane. Every SELECT
        # composes `_mine` over `partition_criterion` (including the
        # association-target existence reads over `projects`, `entities`,
        # `report_roots` and `intelligence_artifacts`), every INSERT `_bound`
        # over `principal_bound_values`, and the receipt replay's two joins
        # `matching_partition_criterion`. No raw SQL and no hand-written
        # partition comparison.
        "infrastructure/persistence/reports.py",
        # Reports Modernization WP06's transfer sessions and chunk ledger. Every
        # request SELECT, lock and UPDATE composes `_mine` over
        # `partition_criterion` (and the caller's `client_ref`), both INSERTs
        # `_bound` over `principal_bound_values`. The three operator GC queries
        # are unpartitioned on purpose (see `PER_MODULE_ONLY`).
        "infrastructure/persistence/report_transfers.py",
        # Files workspace WP4's tickets, preimages, trash and receipts. Every
        # SELECT and UPDATE composes `_mine` over `partition_criterion`, every
        # INSERT (the receipt's `ON CONFLICT` included) `_bound` over
        # `principal_bound_values`. The byte routes' bearer-ticket read is
        # unpartitioned on purpose (see `PER_MODULE_ONLY`).
        "infrastructure/persistence/file_workspace.py",
        # BWFP WP2's publication ledger. Every SELECT, lock and UPDATE composes
        # `_mine` over `partition_criterion`, every INSERT
        # `principal_bound_values`, and the sweep's joins
        # `matching_partition_criterion`. Three admission totals are
        # unpartitioned on purpose (see `PER_MODULE_ONLY`).
        "infrastructure/persistence/file_publications.py",
        # Record lineage S2's handoff ledger. Every SELECT composes `_mine`
        # over `partition_criterion`, the one INSERT `_bound` over
        # `principal_bound_values`, and the anchor join
        # `matching_partition_criterion`. It writes no hand-written partition
        # comparison.
        "infrastructure/persistence/issue_handoffs.py",
        # Record lineage S3's Issue timeline reads. Every SELECT composes `_mine`
        # over `partition_criterion` or `principal_scoped`, and the Constraint
        # revision party join `matching_partition_criterion`. It writes nothing
        # and no hand-written partition comparison.
        "infrastructure/persistence/issue_timeline.py",
        # CPM Workbench S5b-1's Schedule foundation, in the `constraints.py`
        # shape: every SELECT and UPDATE composes `_mine` over
        # `partition_criterion`, every INSERT (including the `ON CONFLICT`
        # Series, publication and Stable Activity inserts) composes `_bound` over
        # `principal_bound_values`, and the one join of two partitioned tables
        # (the canonicalization link) composes `matching_partition_criterion`.
        # `enrollment_objects` (no partition column) is read only joined to
        # `enrollments` under `_mine`, and `source_object_versions` only by the
        # exact pair the request names. No raw SQL and no hand-written partition
        # comparison.
        "infrastructure/persistence/schedule.py",
        # P6 XER S7-3 (schedule XER import contract sections 9.1 and 9.3): the
        # S5 repository's subclass. Every SELECT/UPDATE composes the S5 `_mine`
        # over `partition_criterion`, every INSERT (the `ON CONFLICT` snapshot
        # and Stable Activity inserts included) the S5 `_bound` over
        # `principal_bound_values`, and every join of two partitioned tables
        # (publication/snapshot, publication/project, publication/activity)
        # composes `matching_partition_criterion`. No raw SQL.
        "infrastructure/persistence/schedule_p6.py",
        # Schedule Scenarios S6-2 (contract section 14.8): the plane repository.
        # Every SELECT/UPDATE scopes each plane and S5 table through `_mine` over
        # `partition_criterion`, every INSERT is stamped through `_bound` over
        # `principal_bound_values`, each correlated or joined pair composes
        # `matching_partition_criterion`, and the fork's `INSERT ... SELECT`
        # takes its partition column from a `_mine` source row. The plane locks
        # use `func.pg_advisory_xact_lock`; no raw SQL and no hand-written
        # partition comparison.
        "infrastructure/persistence/schedule_scenarios.py",
        # KLP-WP-03's Knowledge Assertion plane. Every SELECT and UPDATE scopes
        # each table and alias it names through `partition_criterion`, every
        # INSERT (including the `ON CONFLICT` reservation and evidence upserts)
        # is stamped through `principal_bound_values`, and every join between two
        # partitioned tables composes `matching_partition_criterion`. It writes no
        # hand-written partition comparison.
        "infrastructure/persistence/knowledge_assertions.py",
        "infrastructure/persistence/write_requests.py",
        # The same plane's governed write path (`WP-RI-A-02`), separated from the
        # module above because a guarded write is a transaction rather than a
        # statement. Every statement it builds over an entity table goes through
        # `partition_criterion` or `principal_bound_values`, and both are
        # registered statement-level below alongside `entity.py`'s. The one
        # statement that does not is the evidence read, which reaches
        # `capture_spans` -- a table with no principal partition at all -- and
        # proves ownership by joining to `captures.owner_principal_id`. That
        # comparison is registered in `HAND_WRITTEN_COMPARISONS`.
        "infrastructure/persistence/entity_authoring.py",
        # `WP-RI-B-05`'s Review half of the same plane, separated from the two
        # above for the reason they are separated from each other: this module's
        # subject is a review case rather than a proposal or a canonical write.
        # Every statement it builds over `entity_proposals` and
        # `entity_proposal_review_decisions` goes through `partition_criterion`
        # or `principal_bound_values`, through the one-line `_mine`/`_bound`
        # wrappers `relationship_memory_review.py` established, and it has no
        # statement that proves ownership any other way -- it cites no capture
        # span and no knowledge record, so it adds nothing to
        # `HAND_WRITTEN_COMPARISONS`.
        "infrastructure/persistence/entity_proposal_review.py",
        "infrastructure/persistence/goodnotes.py",
        "infrastructure/persistence/goodnotes_pull.py",
        "infrastructure/persistence/goodnotes_semantics.py",
        "infrastructure/persistence/goodnotes_delivery.py",
        "infrastructure/persistence/intelligence.py",
        # Both job queues gained `principal_id` at revision `4f1a8b6d92e3`; the
        # dequeue and the reap carry the partition and the enqueue stamps it
        # from the subject's stored owner. It also names `enrollments` and
        # `capture_versions` — to *read* that owner, which is where the
        # partition comes from and so cannot itself be scoped by one.
        "infrastructure/persistence/jobs.py",
        # WP-23's corpus coverage read, and the only statement in this module that
        # names a partitioned table at all: every other read here is scoped by an
        # enrollment identifier the authorization path already confined to the
        # caller's own grants. `corpus_coverage` has no enrollment to be confined
        # by — its whole subject is "every enrollment this Principal holds" — so
        # the partition is the query's own, through `partition_criterion`.
        "infrastructure/persistence/knowledge.py",
        # WP-27's managed-document plane. Every statement but one reaches the
        # partition; the exception is the orphan sweep's identifier read, which
        # is registered with its reason in `_UNPARTITIONED_MANAGED_STATEMENTS`.
        "infrastructure/persistence/managed_documents.py",
        "infrastructure/persistence/worker_health.py",
        "infrastructure/persistence/relationships.py",
        # WP-29's Relationship Memory plane. Every statement it builds over the
        # eight memory tables — and over `knowledge.entities`, which it reads to
        # prove same-Principal ownership of a memory's subject before the insert
        # — composes `_mine` or `_bound`, and those two are one-line wrappers
        # over `partition_criterion` and `principal_bound_values` respectively.
        "infrastructure/persistence/relationship_memory.py",
        # Shared validation for Relationship Memory context targets. Its sole
        # statement reads `knowledge.entities` through `partition_criterion`
        # before accepting an Entity target as present and writable for the
        # already-resolved Principal.
        "infrastructure/persistence/relationship_memory_context.py",
        # The producer's one insert (`WP-RI-B-05`). Both of its statements are
        # stamped through `principal_bound_values`, which is the stronger half of
        # this guard rather than the weaker one: it *refuses* values that already
        # carry a partition column, so the row is written under the context's
        # Principal and cannot take one from a record a caller influenced.
        "infrastructure/persistence/relationship_memory_proposals.py",
        # The Relationship Memory review and promotion plane. Every statement it
        # builds — the case listing, the dispatch probe, the decision append, the
        # proposal stamp, the promoted aggregate and version, the evidence copy,
        # and the `knowledge.entities` read that re-proves the subject is this
        # Principal's before a promotion writes anything — composes the same
        # `_mine`/`_bound` wrappers `relationship_memory.py` uses.
        "infrastructure/persistence/relationship_memory_review.py",
        # The evidence traversal. Every one of its six statements is rooted at a
        # partitioned table — `captures`, `capture_versions`, `capture_assertions`
        # or `capture_assertion_spans` — and constrained through `principal_scoped`
        # before its joins are built, which is how `capture_spans`,
        # `capture_proposals` and `capture_proposal_spans` are reached at all:
        # none of the three carries a partition column, so the guard would refuse
        # a statement rooted at one.
        "infrastructure/persistence/reveal.py",
        "infrastructure/persistence/review.py",
        # MPI-DDEP 08: opens the sources of a Meeting's reading list. Every statement over a
        # partitioned table is built through `principal_scoped`, its one join through
        # `matching_partition_criterion`, and the documents through `_mine` of the document reads.
        "infrastructure/persistence/reading_sources.py",
    }
)

#: Modules that name a partitioned table without reaching it through the guard,
#: with the reason each is not closed by WP-04. Every entry is a residual, not an
#: exemption: the reason says what holds the partition instead, and what would
#: have to change for the entry to leave this registry.
#:
#: This is the legible half of the package's scope boundary. WP-04 repaired the
#: relationship plane and registered the rest; a module added to this dict is a
#: decision someone has to write down.
QUARANTINED: Final = {
    "bootstrap/gateway.py": (
        "composition imports the three Principal-partitioned re-enrichment table "
        "declarations only to construct ReenrichmentTables for "
        "SqlReenrichmentWorkRepository. It builds no SQL; that repository owns "
        "every predicate and receives the authenticated local Principal for "
        "startup registration."
    ),
    "bootstrap/apple_machine_control.py": (
        "every query is scoped through SqlNativeSourceControlStore._mine using the "
        "Principal derived from the verified Apple bridge credential; poll locks and "
        "atomically claims the exact Principal-bound staged grant row."
    ),
    "infrastructure/database/schedule_scenarios_predeploy.py": (
        "read-only operator pre-deploy aggregate: one cross-Principal `EXISTS` "
        "boolean over `schedule_publications` that returns no row and no "
        "identifier; it builds no other SQL over a partitioned table "
        "(schedule scenarios contract section 14.9, R9-F09, RR1-F02). Pinned by "
        "`tests/architecture/test_schedule_scenarios_persistence_scope.py::"
        "test_predeploy_module_touches_only_the_retired_role_probe` (RR2-F01)."
    ),
    "infrastructure/jobs/extraction.py": (
        "reads `enrollments` to resolve the enrollment a job names. Ownership is "
        "the enrollment's `principal_id`, checked by `application.authorization` "
        "before the job is queued rather than by this reader."
    ),
    "infrastructure/persistence/audit.py": (
        "writes `audit_events`, whose `principal_id` comes from the domain event "
        "the policy decision produced. An audit sink that filtered by Principal "
        "would be an audit trail the subject could shape; reads are operator-only."
    ),
    "infrastructure/persistence/context_runs.py": (
        "insert-only context-run metadata. `principal_id` is stamped from the "
        "Authorization already decided for `context.prepare`; there is no read, "
        "and a caller cannot name the partition."
    ),
    "infrastructure/persistence/context_preferences.py": (
        "append-only retrieval preferences. `principal_id` is stamped from the "
        "Authorization already decided for `context.feedback`; reads and folds "
        "are the same partition, and a caller cannot name it. Registered in "
        "HAND_WRITTEN_COMPARISONS below."
    ),
    "infrastructure/persistence/enrollment.py": (
        "scopes `enrollments` by a hand-written `principal_id` comparison "
        "registered in HAND_WRITTEN_COMPARISONS below. Not a hole, but not the "
        "guard either — converting it is WP-05's, since the enrollment plane's "
        "identity vocabulary changes there."
    ),
    "infrastructure/persistence/extraction.py": (
        "joins `enrollments` to attribute extraction outcomes. Same enrollment "
        "ownership chain as `jobs/extraction.py`."
    ),
    "infrastructure/persistence/native_sources.py": (
        "writes `audit_events` only; the twenty-three `native_*`/`source*` tables "
        "it owns carry no principal column at all and are registered as an "
        "unpartitioned plane in `test_user_owned_tables_are_partitioned.py`. "
        "Partitioning that plane is explicitly out of WP-04's scope."
    ),
    "infrastructure/persistence/proposals.py": (
        "capture validation now requires PrincipalContext and routes both "
        "`version_content` and `span_faults` through `principal_scoped`; the "
        "remaining module writes are pipeline-internal inserts whose rows derive "
        "their version ownership from the admitted capture rather than accepting "
        "a caller-stated Principal."
    ),
    "infrastructure/persistence/search.py": (
        "scopes the extraction plane by `enrollment_id`, relying on "
        "`application.authorization._scope_of_enrollment` resolving enrollment "
        "identifiers only within the caller's own enrollments. Asserted "
        "behaviourally in "
        "`tests/security/test_cross_principal_search_isolation.py`."
    ),
    "infrastructure/persistence/situation_repository.py": (
        "scopes all eleven R5/WP-11 continuity tables by hand-written "
        "`principal_id` comparisons, registered in HAND_WRITTEN_COMPARISONS "
        "below. Three of the eleven — Situations, Projects and the Pulse — are "
        "now reached by a capability (WP-11); the continuity *write* path is "
        "still driven only by `SituationService`, outside `invoke`."
    ),
    "infrastructure/persistence/continuity_authoring.py": (
        "scopes user-directed continuity submissions by a hand-written "
        "`principal_id` comparison, registered in HAND_WRITTEN_COMPARISONS "
        "below. The write stamps the authenticated Principal and recalls by "
        "that same partition; there is no caller-supplied owner field."
    ),
    "infrastructure/persistence/project_entity_reconciliation.py": (
        "WP-MCP-PROJ-05. Mirrors `continuity_authoring.py`'s "
        "`_mint_bound_project_entity` candidate-search shape by design (the "
        "task this module completes requires matching that shape exactly), so "
        "it inherits the same hand-written `principal_id` comparisons against "
        "`projects`, `entities`, and `project_entity_links`, registered in "
        "HAND_WRITTEN_COMPARISONS below. The connection is handed in by the "
        "caller (a migration's `upgrade()`, today; a future admin capability's "
        "unit of work, eventually) rather than resolved through "
        "`SqlAlchemyUnitOfWork`, so there is no `invoke` dispatch point here "
        "for `principal_scope` to intervene at."
    ),
    "infrastructure/persistence/task_management.py": (
        "scopes `tasks` and `task_history` by hand-written `principal_id` "
        "comparisons, registered in HAND_WRITTEN_COMPARISONS below, exactly the "
        "shape `situation_repository.py` is quarantined for above. WP-TM-02 "
        "wires this module into `application.tasks.TaskManagementService`, its "
        "own transaction boundary, not into `invoke` or `SqlAlchemyUnitOfWork`; "
        "composing it through `principal_scope` is wiring work for the package "
        "that joins it to the shared dispatcher, not this one's."
    ),
    "infrastructure/persistence/commitment_management.py": (
        "scopes `commitments_v2` and `commitment_history` by hand-written "
        "`principal_id` comparisons, the same shape `task_management.py` is "
        "quarantined for above. WP-TM-05 wires this into "
        "`application.commitments.CommitmentManagementService`."
    ),
    "infrastructure/persistence/entity_identity_history.py": (
        "the authoritative history is a UNION over three independently scoped "
        "ledger branches. Each branch carries an explicit Principal predicate, "
        "and focused SQL-structure tests require all three before execution."
    ),
    "infrastructure/persistence/unit_of_work.py": (
        "the shared Work unit of work validates an origin reference by querying "
        "accepted capture assertions and their owning captures with explicit "
        "Principal predicates, and reconstructs an idempotent Entity review "
        "handoff from the exact Principal-bound decision row. The identifiers are "
        "never caller-supplied authority; all comparisons are registered in "
        "HAND_WRITTEN_COMPARISONS below."
    ),
}

#: The guarded modules whose *statements* are checked one by one, rather than
#: only the module as a whole.
#:
#: Claim 1 asks whether a module calls the guard anywhere, and that is a weak
#: question: `jobs.py` qualified because `claim_job` and `enqueue_job` call it,
#: which made `job_for` and `job_state` — two unpartitioned reads — invisible to
#: both the guarded set and `QUARANTINED` at once. A module here has to account
#: for every statement it builds over a partitioned table.
STATEMENT_LEVEL: Final = frozenset(
    {
        "bootstrap/constraint_local_model.py",
        "infrastructure/persistence/entity.py",
        # The same plane's governed write path (`WP-RI-A-02`), separated from the
        # module above because a guarded write is a transaction rather than a
        # statement. Every statement it builds over an entity table goes through
        # `partition_criterion` or `principal_bound_values`, and both are
        # registered statement-level below alongside `entity.py`'s. The one
        # statement that does not is the evidence read, which reaches
        # `capture_spans` -- a table with no principal partition at all -- and
        # proves ownership by joining to `captures.owner_principal_id`. That
        # comparison is registered in `HAND_WRITTEN_COMPARISONS`.
        "infrastructure/persistence/entity_authoring.py",
        "infrastructure/persistence/jobs.py",
        "infrastructure/persistence/knowledge.py",
        "infrastructure/persistence/managed_documents.py",
        "infrastructure/persistence/relationships.py",
        # The producer's one insert (`WP-RI-B-05`). Statement-level rather than
        # per-module, and it is the easiest such claim in this file to check:
        # the module builds exactly two statements and both are `insert(...)`
        # values stamped through `principal_bound_values`. There is no read to
        # scope and no third statement to be uncertain about.
        "infrastructure/persistence/relationship_memory_proposals.py",
        "infrastructure/persistence/reveal.py",
    }
)

#: The guarded modules that are still only checked as a whole, and why each one
#: is not statement-level yet. Registered rather than left implicit: "this module
#: uses the guard somewhere" is a different claim from "every statement in it
#: does", and a reader is entitled to know which one they are being given.
#:
#: These counts are what a statement-level scan measures today, and they are the
#: work each entry represents rather than a hidden hole: every one of these
#: modules is reached only through an application path that has already resolved
#: the Principal, which is the same argument the `QUARANTINED` entries make.
PER_MODULE_ONLY: Final = {
    "infrastructure/persistence/sci_situation_ledger.py": (
        "SCI-WP03 slice 2: every SELECT (reads, the root's FOR UPDATE / FOR SHARE locks and "
        "the fence heads' FOR SHARE) is built by the module's `_scoped` helper "
        "(`principal_scoped`), the dependency head's max composes `partition_criterion`, and "
        "every INSERT is stamped by `_values` (`principal_bound_values`). Per module because "
        "the predicate is composed by helpers."
    ),
    "infrastructure/persistence/project_document_relations.py": (
        "WP-PDI-5: every SELECT and UPDATE over a relation, membership or state row composes "
        "`partition_criterion` on the caller's capture context (with the project named); "
        "the inputs reuse the guarded current select, the classification store's known "
        "parties and the shared source registry (`principal_scoped`); every INSERT is stamped "
        "through `principal_bound_values` with `principal_id` in its `ON CONFLICT` target. "
        "Per module because the predicate is composed by local helpers."
    ),
    "infrastructure/persistence/project_document_associations.py": (
        "WP-PDI-14: every SELECT over an association record composes `partition_criterion` "
        "on the caller's capture context and names the subject project (or the cross-project "
        "names it is listed in, still inside the Principal's partition); the chain-head "
        "anti-join reaches the successor through `matching_partition_criterion`. It writes "
        "nothing. Per module because the predicate is composed by local helpers."
    ),
    "infrastructure/persistence/project_document_association_store.py": (
        "WP-PDI-14: every INSERT is stamped through `principal_bound_values` (the table is "
        "append-only by trigger: no UPDATE or DELETE exists); every SELECT is a `_mine` read "
        "(which also names the project), a `principal_scoped` read of the Principal's "
        "projects, or the inherited guarded current select. Per module because the predicate "
        "is composed by inherited helpers."
    ),
    "infrastructure/persistence/project_document_semantic.py": (
        "WP-PDI-4: every SELECT and UPDATE over the semantic state composes "
        "`partition_criterion` (directly or through the inherited `_mine`); the live "
        "coverage reads the guarded current-passage select (every PDI join through "
        "`matching_partition_criterion`) and its chunk EXISTS through `partition_criterion`; "
        "the state upsert is stamped through `principal_bound_values` with `principal_id` in "
        "its `ON CONFLICT` target. Per module because the predicate is composed by helpers."
    ),
    "infrastructure/persistence/project_document_reads.py": (
        "WP-PDI-3/4: every read is the shared guarded select (`partition_criterion` on the "
        "projection, `matching_partition_criterion` on every PDI join) or a `_mine` read; "
        "WP-PDI-4's semantic candidates join `embedding_chunks` through "
        "`partition_criterion` on the caller's capture context. Per module because the "
        "predicate is composed by helpers in `persistence.project_documents`."
    ),
    "infrastructure/persistence/project_document_content_writer.py": (
        "WP-PDI-12: every SELECT, UPDATE and DELETE over a writer, catalog, mirror, extraction "
        "or classification table composes `partition_criterion`, through the inherited `_mine` "
        "helper (which also names the project) or directly for the Principal's claimed "
        "projects; every join (heads, admissions, objects, states, bindings, roots, "
        "observations, extraction and classification jobs) adds "
        "`matching_partition_criterion`; every INSERT is stamped through "
        "`principal_bound_values`, and each `ON CONFLICT` target includes `principal_id`. "
        "Per module because the predicate is composed by local helpers."
    ),
    "infrastructure/persistence/project_document_classification.py": (
        "WP-PDI-11: every SELECT, UPDATE and DELETE over a classification, extraction, mirror, "
        "catalog or entity table composes `partition_criterion`, through the inherited `_mine` "
        "helper (which also names the project) or `_all` for the Principal's whole queue; "
        "every join (extraction jobs, passages, observations, roots, bindings, participations, "
        "entities) adds `matching_partition_criterion`; every INSERT is stamped through "
        "`principal_bound_values`. The job insert's `ON CONFLICT` target is a key that "
        "includes `principal_id`. Per module because the predicate is composed by local helpers."
    ),
    "infrastructure/persistence/project_document_enrichment.py": (
        "EIX-1: every SELECT, UPDATE and DELETE over an enrichment, extraction, mirror or "
        "catalog table composes `partition_criterion`, through the inherited `_mine` helper "
        "(which also names the project) or `_all` for the Principal's whole queue; every join "
        "(extraction jobs, passages, observations, roots, bindings) adds "
        "`matching_partition_criterion`; every INSERT is stamped through "
        "`principal_bound_values`. The job insert's `ON CONFLICT` target is a key that "
        "includes `principal_id`. Per module because the predicate is composed by local helpers."
    ),
    "infrastructure/persistence/project_document_extraction.py": (
        "WP-PDI-10: every SELECT and UPDATE over an extraction, mirror or catalog table "
        "composes `partition_criterion`, through the inherited `_mine` helper (which also "
        "names the project) or directly for the Principal's whole queue; the observation "
        "read's joins to roots and bindings use `matching_partition_criterion`; every INSERT "
        "is stamped through `principal_bound_values`. The job insert's `ON CONFLICT` target "
        "is a key that includes `principal_id`. Per module because the predicate is composed "
        "by local helpers."
    ),
    "infrastructure/persistence/project_document_register.py": (
        "WP-NIX-2, read only: every SELECT composes `partition_criterion` per table it "
        "names (observations, roots, extraction jobs, classification jobs and values, "
        "staged passages), through the module's `_current` helper or the LATERAL and CTE "
        "builders, or the inherited `_mine` for the root listing; roots join observations "
        "through `matching_partition_criterion`. EIX-2 adds the enrichment jobs, chunks "
        "and facts the same way: `partition_criterion` or `_mine` per table, and the "
        "facts read joins jobs to observations and facts to jobs through "
        "`matching_partition_criterion`. It writes nothing. Per module because the "
        "predicate is composed by local helpers."
    ),
    "infrastructure/persistence/project_document_mirror.py": (
        "WP-PDI-9: every SELECT, UPDATE and DELETE over a mirror or catalog table composes "
        "`partition_criterion` through the inherited `_mine` helper (which also names the "
        "project), or directly for the Principal's root listing; the binding read's joins to "
        "roots and observations and the INDEX libraries read's join of heads to admissions "
        "`matching_partition_criterion`; every INSERT is stamped through "
        "`principal_bound_values`. The upserts' `ON CONFLICT` targets are keys that include "
        "`principal_id`. Per module because the predicate is composed by that one local helper."
    ),
    "infrastructure/persistence/project_documents.py": (
        "WP-PDI-1: every SELECT, UPDATE and DELETE over a catalog table composes "
        "`partition_criterion` through the module's `_mine` helper (which also names the "
        "project), the project ownership and registration listing reads compose "
        "`principal_scoped`, the projection rebuild's joins of observations to items and "
        "enrichment rows `matching_partition_criterion`, and every INSERT (the "
        "`INSERT ... SELECT` projection copies the partitioned observation's own "
        "`principal_id`) is stamped through `principal_bound_values`. The upserts' "
        "`ON CONFLICT` targets are keys that include `principal_id`. Per module because "
        "the predicate is composed by that one local helper."
    ),
    "infrastructure/persistence/entity_proposals.py": (
        "WP-ELR-3a: every SELECT composes `principal_scoped` over each table it reads "
        "(constraint parties and constraints, attendees and meetings, entity proposals), "
        "each join also `matching_partition_criterion`; the directory is `entity_links`' "
        "own partitioned read. It builds no INSERT or DELETE: the pass's one write "
        "is `SqlEntityRepository.record_proposal`. WP-ELR-3c's apply store adds reads "
        "through `principal_scoped` (its correlated subqueries over the Constraint history "
        "and the review ledger through `partition_criterion`) and one UPDATE, closing a "
        "stale accepted proposal, through `partition_criterion`."
    ),
    "infrastructure/persistence/embedding_chunks.py": (
        "WP-LMR-1: each source reader composes `principal_scoped` over the source table it "
        "reads, its joins and correlated subqueries `matching_partition_criterion` (or "
        "`partition_criterion` for a subquery over a second partitioned table); the index "
        "reads compose `principal_scoped`, the deletes `partition_criterion` and the "
        "inserts `principal_bound_values`. `capture_processing_text` has no partition "
        "column and is reached only by join from the partitioned `capture_versions`."
    ),
    "infrastructure/persistence/constraint_signals.py": (
        "WP-CSIG: every SELECT composes `principal_scoped` over the signal, scan, message, "
        "note and Constraint tables it reads (the sweep's unscanned reads and the thread "
        "read included), each join `matching_partition_criterion`, the review UPDATE "
        "`partition_criterion`, every INSERT `principal_bound_values`. The evidence link and "
        "its no-op receipt are inserted through the same bound values."
    ),
    "infrastructure/persistence/prep_dispatch.py": (
        "MPI-DDEP D2: every SELECT over the job ledger and the Meeting roster composes "
        "`principal_scoped`, the compare-and-set UPDATE `partition_criterion` (the module's "
        "`_mine`), the INSERT `principal_bound_values`, the Meeting-to-series join "
        "`matching_partition_criterion`; it never deletes. Per module because the predicate "
        "is composed by local helpers."
    ),
    "infrastructure/persistence/prep_writes.py": (
        "MPI-DDEP 07: every SELECT over jobs, orders, receipts and the commit lock composes "
        "`principal_scoped`, the lock's DELETE `partition_criterion`, each INSERT "
        "`principal_bound_values`. The `LOCK TABLE` statement names tables and reads no row. "
        "Per module because the predicate is composed by local helpers."
    ),
    "infrastructure/persistence/prep_service.py": (
        "MPI-DDEP 07: every SELECT over the worker's rows and the research records composes "
        "`principal_scoped`, the membership and withdrawal subqueries `partition_criterion`, "
        "the compare-and-set UPDATE `partition_criterion`, each INSERT "
        "`principal_bound_values`. Per module because the predicate is composed by local helpers."
    ),
    "infrastructure/persistence/prep_watch.py": (
        "MPI-DDEP 07: every SELECT over heartbeats, alerts, the inbox, enrolment checks and "
        "upload attempts composes `principal_scoped`, each UPDATE and DELETE "
        "`partition_criterion`, each INSERT `principal_bound_values`. Per module because the "
        "predicate is composed by local helpers."
    ),
    "infrastructure/persistence/research_exchange.py": (
        "MPI-DDEP 08: every SELECT over the requests and the wakes composes `principal_scoped`, "
        "each UPDATE `partition_criterion`, each INSERT `principal_bound_values`; it never "
        "deletes. Another Principal is tested to see none of its rows "
        "(`tests/database/test_research_exchange.py`)."
    ),
    "infrastructure/persistence/research_cleaning.py": (
        "MPI-DDEP 08: each SELECT over the requests and the Meetings composes `principal_scoped`, "
        "each UPDATE and DELETE `partition_criterion`. Another Principal is tested to erase "
        "nothing (`tests/database/test_meeting_reading_list.py`)."
    ),
    "infrastructure/persistence/meeting_notebook_editions.py": (
        "MPI-DDEP D3 R02B: every SELECT over the edition ledger, the holds, the notices, the "
        "older deliveries and the Meeting inputs composes `principal_scoped`, each "
        "compare-and-set UPDATE `partition_criterion`, each INSERT `principal_bound_values`, "
        "the notice-to-Meeting join `matching_partition_criterion`; it never deletes. Per "
        "module because the predicate is composed by local helpers."
    ),
    "infrastructure/persistence/standup_snapshots.py": (
        "WP-SUS-1: every SELECT composes `principal_scoped` over the snapshot, item and "
        "transcript tables it reads (the Meeting candidates come from the Meeting "
        "repository's own partitioned read), every INSERT `principal_bound_values`; it "
        "never updates or deletes."
    ),
    "infrastructure/persistence/standup_signals.py": (
        "WP-SUS-2: every SELECT composes `principal_scoped` over the run, signal, Meeting, "
        "transcript and snapshot tables it reads (the Meeting-to-snapshot and "
        "Meeting-to-transcript subqueries and the decided-signal subquery "
        "`matching_partition_criterion`), the run and review UPDATEs and the "
        "completing run's superseded-signal DELETEs `partition_criterion`, every "
        "INSERT `principal_bound_values`; the linked-message read is the Constraint "
        "signal module's own partitioned read."
    ),
    "infrastructure/persistence/entity_links.py": (
        "WP-ELR-1: every SELECT composes `principal_scoped` over the index, directory and "
        "mention table it reads (the directory's joins to `entities`, the standup item's "
        "snapshot join and the sweep's and coverage's index subqueries "
        "`matching_partition_criterion`; the state join of the stale listing and every "
        "link read and DELETE `partition_criterion`), every INSERT `principal_bound_values`. "
        "The state upsert's `ON CONFLICT DO UPDATE` is on its key, which includes "
        "`principal_id`, so it reaches only the inserting partition's row. Per module "
        "because the link reads and deletes share one locally composed predicate."
    ),
    "infrastructure/persistence/daily_open_work.py": (
        "every count and read passes through `partition_criterion` for each table it names, "
        "and `tests/database/test_daily_open_work.py` puts another principal's rows beside "
        "them; the statement-level tests here cover other planes"
    ),
    "infrastructure/persistence/citations.py": (
        "WP-CITE: read-only. Every SELECT composes `partition_criterion` for each table it "
        "reads (joined tables included) through the module's `_mine` helper, the one outer "
        "join of standup items to signals composes `matching_partition_criterion`, and the "
        "Capture lifecycle read goes through `capture_lifecycle_states`, itself scoped. "
        "There is no INSERT, UPDATE or DELETE. Per module because the statements are "
        "built per citable kind by small loaders rather than by one statement builder."
    ),
    "infrastructure/persistence/mail_project_links.py": (
        "WP-MPL: every SELECT composes `principal_scoped` over the table it reads (the "
        "Projects, the mail and the link table); the title-rule and participant joins are "
        "the Constraint signal module's own `matching_partition_criterion` expressions; every "
        "UPDATE and DELETE of the link table `partition_criterion`, every INSERT "
        "`principal_bound_values`. The chunk rewrite is `embedding_chunks`' own scoped "
        "statement. Per module because the reused joins are composed in another module."
    ),
    "infrastructure/persistence/meeting_prep.py": (
        "PREPLOOP WP2/WP3: every SELECT composes `principal_scoped` over the prep table it "
        "reads (and over the evidence kind's own table for the existence check, and over "
        "`meetings` for the existence and upcoming reads) through the module's `_scoped` "
        "helper; every INSERT is stamped through `principal_bound_values` by `_bound`. "
        "The one DELETE (expired `gave_up` ledger rows) composes `partition_criterion`; "
        "the only UPDATE is the extraction ledger INSERT's own "
        "`ON CONFLICT DO UPDATE` on its key, which includes `principal_id`, so it can "
        "reach only the inserting partition's row. Per module because the statements are "
        "built through those two local helpers rather than by calling the guard inline."
    ),
    "infrastructure/persistence/prep_reviews.py": (
        "PREPLOOP WP4: every SELECT composes `principal_scoped` over the grade, lease, "
        "ruling, failure or prep run table it reads through the module's `_scoped` helper; "
        "the candidate read's joins to `meetings` and `meeting_transcripts` and its "
        "correlated subqueries over `meeting_prep_versions`, `prep_grades`, "
        "`prep_review_rulings` and `prep_grading_failures` use "
        "`matching_partition_criterion`; the lease expiry and end UPDATEs and the "
        "over-budget reopen DELETE and UPDATE compose `partition_criterion`; every "
        "INSERT is stamped through `principal_bound_values` by `_bound`, and the "
        "failure ledger's "
        "`ON CONFLICT DO UPDATE` keys include `principal_id`. Per module because the "
        "statements are built through those local helpers."
    ),
    "infrastructure/persistence/prep_sources.py": (
        "MPI-DDEP 07: three SELECTs and no write. Each is composed first and scoped by "
        "`principal_scoped` where it is executed; its joins to prep runs, Constraints and "
        "entities compose `matching_partition_criterion`. Another Principal's register is "
        "tested to read as empty (`tests/database/test_prep_notebook_service.py`)."
    ),
    "infrastructure/persistence/reading_sources.py": (
        "MPI-DDEP 08: SELECTs only. Each over Meetings, notes, transcripts, mail, prep jobs, "
        "exchanges, attendees, contacts and current documents is scoped by `principal_scoped`; the "
        "join of a note or transcript to its Meeting, and of an address to its contact, composes "
        "`matching_partition_criterion`; a document's text is "
        "the guarded select and `_mine` of `project_document_reads`. Another Principal is tested "
        "to read nothing by any of its functions (`tests/database/test_meeting_reading_list.py`)."
    ),
    "infrastructure/persistence/prep_lessons.py": (
        "PREPLOOP WP5/WP6: every SELECT composes `principal_scoped` over the gap search, "
        "gap report, lesson, lesson event, prep run, grade, ruling or failure table it "
        "reads through the module's `_scoped` helper; the run read's joins to "
        "`meetings`, `meeting_transcripts` and `prep_grades`, the vetoed-identity join of "
        "`prep_lesson_events` to `prep_lessons` and the applied-runs join of `prep_runs` "
        "to `prep_plans` use `matching_partition_criterion`; the lesson compare-and-set "
        "UPDATE composes `partition_criterion`; every INSERT is stamped through "
        "`principal_bound_values` by `_bound` (`ON CONFLICT DO NOTHING`, never an "
        "update); nothing deletes. Per module because the statements "
        "are built through those local helpers."
    ),
    "infrastructure/persistence/constraint_external_refs.py": (
        "WP-CEREF: every SELECT composes `principal_scoped` over the pairing table "
        "(and over `project_constraints` for the existence read), the one join "
        "uses `matching_partition_criterion`, the retire UPDATE `partition_criterion`, "
        "and the INSERT `principal_bound_values`. The bind loop's repeated reads "
        "each re-enter those same helpers."
    ),
    "infrastructure/persistence/smoke_fixture_visibility.py": (
        "The predicate scopes each correlated retirement alias using the same Principal."
    ),
    "infrastructure/persistence/smoke_fixture_retirement.py": (
        "A transaction projects exact fixture metadata and stamps only its operator partition."
    ),
    "infrastructure/persistence/reports.py": (
        "Reports Modernization WP02: every SELECT composes `_mine` over "
        "`partition_criterion` on each table it names (the association-target "
        "existence reads included), every INSERT `_bound` over "
        "`principal_bound_values`, and the receipt replay's joins "
        "`matching_partition_criterion`. WP05 C7 adds one deliberately "
        "unpartitioned read, `known_managed_content_ids`: every `managed_blob` "
        "content id across Principals, opaque identifiers only, for the report "
        "content store's orphan scan (the shape of managed documents' "
        "`known_version_identifiers`); its row direction, `managed_content`, is "
        "`_mine`-scoped. It has not joined a dedicated statement-level scanner."
    ),
    "infrastructure/persistence/report_transfers.py": (
        "Reports Modernization WP06: every request statement composes `_mine` over "
        "`partition_criterion` and the caller's `client_ref`, every INSERT `_bound` "
        "over `principal_bound_values`. Three deliberately unpartitioned operator GC "
        "queries, `expire_due` (`FOR UPDATE SKIP LOCKED` over every owner's due "
        "sessions), `terminal_session_ids` and `known_session_ids`: opaque `grxfr_` "
        "identifiers only, for the transfer GC's expiry, staging reclamation and "
        "orphan detection (the shape of `known_managed_content_ids`). It has not "
        "joined a dedicated statement-level scanner."
    ),
    "infrastructure/persistence/file_workspace.py": (
        "Files workspace WP4: every SELECT and UPDATE composes `_mine` over "
        "`partition_criterion`, every INSERT `_bound` over `principal_bound_values`. "
        "One deliberately unpartitioned read, `authenticate_ticket`: a byte route "
        "carries a bearer ticket, not a session, so the ticket row names its owner; "
        "it returns the row only when the presented token digest matches (constant "
        "time) and the ticket is open, unexpired and of the route's kind. It has not "
        "joined a dedicated statement-level scanner."
    ),
    "infrastructure/persistence/file_publications.py": (
        "BWFP WP2: every row read, lock and UPDATE composes `_mine` over "
        "`partition_criterion`, every INSERT `principal_bound_values`, and the sweep's "
        "correlated reads `matching_partition_criterion`. Three deliberately "
        "unpartitioned statements go through `_everyone`: the live publication count, "
        "the held bytes and inodes, and the pending decision count. Storage "
        "is shared by every owner, so admission must add them all up; each returns "
        "counts and sums only, never a row or an identifier. It has not joined a "
        "dedicated statement-level scanner."
    ),
    "infrastructure/persistence/record_lineage.py": (
        "record lineage S1: the read-only head rebuild scopes `record_links` through "
        "`principal_scoped` and joins `record_link_revisions` by "
        "`matching_partition_criterion`. It has not joined a dedicated statement-level "
        "scanner."
    ),
    "infrastructure/persistence/knowledge_assertions.py": (
        "KLP-WP-03: every read, lock and control UPDATE composes `partition_criterion` "
        "on each table and alias it names (the remote `withheld_remote` predicate "
        "included), every insert and `ON CONFLICT` upsert composes `_bound` over "
        "`principal_bound_values`, and joins compose `matching_partition_criterion`; "
        "the predicate-head read is over the unpartitioned global registry. It has not "
        "joined a dedicated statement-level scanner."
    ),
    "infrastructure/persistence/record_events.py": (
        "the allocator upsert and the ordered event insert both compose `_bound`, a "
        "one-line wrapper over `principal_bound_values`; every read (the page, the "
        "position lookup and the causation probe, including the OD-8 memory "
        "predicate and its WP-RE-08 capture analogue) composes `partition_criterion`. "
        "It has not joined a dedicated "
        "statement-level scanner."
    ),
    "infrastructure/persistence/write_requests.py": (
        "every reservation/result read and completion update uses `_mine`, and both "
        "the reservation and typed evidence inserts use `_bound`; the module has "
        "not yet joined a dedicated statement-level scanner."
    ),
    "infrastructure/persistence/goodnotes.py": (
        "all reads use the shared partition criterion and all writes use "
        "principal_bound_values; helper-built joins consume those predicates."
    ),
    "infrastructure/persistence/goodnotes_pull.py": (
        "all executed reads compose `_mine`, a one-line wrapper over "
        "partition_criterion; the reusable assignment join additionally uses "
        "matching_partition_criterion and is only executed after `_mine` is "
        "applied. All inserts compose `_bound`, a one-line wrapper over "
        "principal_bound_values. The module has not yet joined a dedicated "
        "statement-level scanner."
    ),
    "infrastructure/persistence/goodnotes_semantics.py": (
        "all reads use the shared partition criterion and proposal inserts use "
        "principal_bound_values; helper-built joins consume those predicates."
    ),
    "infrastructure/persistence/goodnotes_delivery.py": (
        "all reads use the shared partition criterion and receipt/association "
        "inserts use principal_bound_values; helper-built predicates consume "
        "those calls."
    ),
    "infrastructure/persistence/constraints.py": (
        "every read composes `principal_scoped` and every UPDATE and DELETE "
        "`partition_criterion`, both through the one-line `_mine` wrapper; every "
        "insert composes `principal_bound_values` through `_bound`, so the "
        "authenticated Principal is stamped rather than taken from the record. "
        "The module has not yet joined a dedicated statement-level scanner."
    ),
    "infrastructure/persistence/meetings.py": (
        "every SELECT/UPDATE composes `_mine` over `partition_criterion`, every "
        "INSERT composes `_bound` over `principal_bound_values`, correlated "
        "Meeting-table predicates use `matching_partition_criterion`; not yet in "
        "a dedicated statement-level scanner."
    ),
    "infrastructure/persistence/ingestion.py": (
        "communications intelligence WP3a: every SELECT/UPDATE composes `_mine` over "
        "`partition_criterion`, every INSERT `_bound` over `principal_bound_values`; "
        "not yet in a dedicated statement-level scanner."
    ),
    "infrastructure/persistence/communications.py": (
        "communications intelligence WP3a: every SELECT/UPDATE composes `_mine` over "
        "`partition_criterion`, every INSERT (the set-like ON CONFLICT ones included) "
        "`_bound` over `principal_bound_values`, the item and observation joins "
        "`matching_partition_criterion`; not yet in a dedicated statement-level scanner."
    ),
    "infrastructure/persistence/meeting_sync.py": (
        "communications intelligence WP3b: every SELECT/UPDATE composes `_mine` over "
        "`partition_criterion`, every INSERT (the ON CONFLICT review mark included) "
        "`_bound` over `principal_bound_values`, the publication-to-snapshot join "
        "`matching_partition_criterion`; not yet in a dedicated statement-level scanner."
    ),
    "infrastructure/persistence/meeting_notebooks.py": (
        "WP-RMNB: every SELECT composes `_mine` over `partition_criterion`, the ledger "
        "upsert (ON CONFLICT) `_bound` over `principal_bound_values`, the ledger-to-Meeting "
        "join `matching_partition_criterion`; not yet in a dedicated statement-level scanner."
    ),
    "infrastructure/persistence/meeting_notebook_reads.py": (
        "WP-RMNT-1: every SELECT/UPDATE composes `_mine` over `partition_criterion`, every "
        "INSERT `_bound` over `principal_bound_values`, the delivery-to-Meeting, "
        "read-to-Meeting and newest-transcription joins `matching_partition_criterion`; "
        "not yet in a dedicated statement-level scanner."
    ),
    "infrastructure/persistence/report_notebooks.py": (
        "SCI-EB: every SELECT/UPDATE composes `_mine` over `partition_criterion`, every "
        "INSERT (ON CONFLICT included) `_bound` over `principal_bound_values`; no join; not "
        "yet in a dedicated statement-level scanner."
    ),
    "infrastructure/persistence/project_reports.py": (
        "project reports WP3P-S3: every SELECT/UPDATE composes `_mine` over "
        "`partition_criterion` (the current-derivations view included), every INSERT "
        "(the ON CONFLICT record included) `_bound` over `principal_bound_values`; "
        "not yet in a dedicated statement-level scanner."
    ),
    "infrastructure/persistence/project_report_reads.py": (
        "project reports WP4P-S2: every SELECT composes `_mine` over `partition_criterion`, "
        "every join and correlated value predicate `matching_partition_criterion`; it "
        "writes nothing; not yet in a dedicated statement-level scanner."
    ),
    "infrastructure/persistence/sci_project_report_history.py": (
        "SCI-WP02 slice 1: every SELECT composes `_mine` over `partition_criterion`, the "
        "lifecycle-snapshot join `matching_partition_criterion`; it writes nothing; not yet "
        "in a dedicated statement-level scanner."
    ),
    "infrastructure/persistence/issue_handoffs.py": (
        "record lineage S2: every SELECT composes `_mine` over `partition_criterion`, "
        "the INSERT `_bound` over `principal_bound_values`, the anchor join "
        "`matching_partition_criterion`; not yet in a dedicated statement-level scanner."
    ),
    "infrastructure/persistence/issue_timeline.py": (
        "record lineage S3: every SELECT composes `_mine` over `partition_criterion` or "
        "`principal_scoped`, the Constraint revision party join "
        "`matching_partition_criterion`; it writes nothing; not yet in a dedicated "
        "statement-level scanner."
    ),
    "infrastructure/persistence/issues.py": (
        "every SELECT/UPDATE composes `_mine` over `partition_criterion` or "
        "`principal_scoped`, every INSERT composes `_bound` over "
        "`principal_bound_values`, correlated event/link predicates use "
        "`matching_partition_criterion`; not yet in a dedicated statement-level "
        "scanner."
    ),
    "infrastructure/persistence/schedule.py": (
        "CPM Workbench S5b-1: every SELECT/UPDATE composes `_mine` over "
        "`partition_criterion`, every INSERT composes `_bound` over "
        "`principal_bound_values`, the canonicalization link joins its two "
        "partitioned tables with `matching_partition_criterion`; not yet in a "
        "dedicated statement-level scanner."
    ),
    "infrastructure/persistence/schedule_p6.py": (
        "P6 XER S7-3: every SELECT/UPDATE composes the S5 `_mine` over "
        "`partition_criterion`, every INSERT the S5 `_bound` over "
        "`principal_bound_values`, every join of two partitioned tables "
        "`matching_partition_criterion`; not yet in a dedicated statement-level "
        "scanner."
    ),
    "infrastructure/persistence/schedule_scenarios.py": (
        "Schedule Scenarios S6-2: every SELECT/UPDATE composes `_mine` over "
        "`partition_criterion`, every INSERT composes `_bound` over "
        "`principal_bound_values`, correlated intake and accepted-row joins use "
        "`matching_partition_criterion`, the fork copy selects its partition from "
        "a `_mine` row; not yet in a dedicated statement-level scanner."
    ),
    "infrastructure/persistence/continuity_read.py": (
        "one helper applies partition_criterion to every read-model table; the "
        "remaining expressions only map the already-scoped rows."
    ),
    "infrastructure/persistence/worker_health.py": (
        "job and heartbeat reads use partition_criterion and inserts use "
        "principal_bound_values; aggregate fragments consume those predicates."
    ),
    "infrastructure/jobs/capture_pipeline.py": (
        "derives a `PrincipalContext` from the stored owner of the version it is "
        "processing and hands it to the modules that query. Its own two "
        "statements read `capture_versions` by `version_id` to find that owner, "
        "so they are the derivation the partition comes from rather than uses."
    ),
    "infrastructure/jobs/reenrichment.py": (
        "every statement it builds over a partitioned table carries "
        "`partition_criterion` on a context derived from the stored work row, "
        "including the rebinding UPDATE and both correlated EXISTS subqueries. "
        "The one statement that does not is `work_partition`, which reads that "
        "row's own `principal_id` by `work_id` in order to establish the "
        "partition -- the derivation the partition comes from rather than uses, "
        "exactly as `jobs.job_principal` is registered for. The module has not "
        "yet joined a dedicated statement-level scanner."
    ),
    "infrastructure/persistence/canvas_workspace.py": (
        "all reads compose partition_criterion; insert/update use "
        "principal_bound_values; not yet on a dedicated statement-level scanner."
    ),
    "infrastructure/persistence/capture.py": (
        "three statements of eight — the receipt read, the submission upsert, and "
        "the max-version-number subquery — carry the partition through an "
        "idempotency key or a version identifier instead of `principal_scoped`. "
        "Converting them is capture-plane work, not WP-04's."
    ),
    "infrastructure/persistence/capture_lifecycle.py": (
        "every statement composes `principal_scoped`, `partition_criterion`, "
        "`matching_partition_criterion` or `principal_bound_values` and none carries "
        "a hand-written partition comparison; the module has not yet joined a "
        "dedicated statement-level scanner."
    ),
    "infrastructure/persistence/capture_clients.py": (
        "one statement of four — `authenticate_client`'s lookup by `client_id` — "
        "carries no partition predicate, because it is the read that *derives* "
        "the Principal a remote submission runs as and a predicate there would "
        "need the answer to ask the question. The same shape as "
        "`jobs.job_principal`, and it fails closed: an unknown client, a wrong "
        "secret and a revoked client are one `None`."
    ),
    "infrastructure/persistence/apple_bridge_credentials.py": (
        "credential registration uses partition_criterion/principal_bound_values; "
        "the one unscoped lookup derives the Principal and bridge from the exact "
        "credential identifier and verifies its secret digest, matching the capture "
        "client authentication shape."
    ),
    "infrastructure/persistence/capture_search.py": (
        "two statements of three build fragments over `capture_versions` that the "
        "scoped statement composes; the composed statement carries "
        "`partition_criterion`."
    ),
    "infrastructure/persistence/review.py": (
        "twelve statements of thirteen scope the review plane by "
        "`review_case_id`/`proposal_id`/`version_id` rather than by Principal, "
        "relying on the one `principal_scoped` read that resolves the case. That "
        "is the review plane's own chain and repairing it is WP-06's."
    ),
    "infrastructure/persistence/intelligence.py": (
        "every read is principal_scoped and every insert is principal_bound_values; "
        "run and artifact updates use partition_criterion. Helper mappers consume "
        "already-scoped rows."
    ),
    "infrastructure/persistence/relationship_memory.py": (
        "every statement naming one of the eight memory tables, or `entities` on "
        "the ownership-proving path, composes `_mine` or `_bound` — one-line "
        "wrappers over partition_criterion and principal_bound_values — and a "
        "walk of the module's query statements finds no exception. It is "
        "per-module rather than statement-level only because this plane has no "
        "bespoke statement-level scan of its own yet; writing one is the work "
        "this entry represents, not a hole it is covering."
    ),
    "infrastructure/persistence/relationship_memory_context.py": (
        "its sole statement reads `knowledge.entities` through "
        "partition_criterion before treating a context target as present and "
        "writable for the already-resolved Principal. It is per-module rather "
        "than statement-level because this shared helper has no bespoke "
        "statement scanner of its own."
    ),
    "infrastructure/persistence/entity_proposal_review.py": (
        "seven statements of ten — every write and every keyed read — compose "
        "`_mine` or `_bound`, the same one-line wrappers over "
        "partition_criterion and principal_bound_values that "
        "`relationship_memory_review.py` established and that the plane it "
        "reviews already uses. **Three do not**, and they are the same three "
        "shapes the sibling entry below names: the `review_version`, "
        "`escalated` and `latest_disposition` correlated subqueries built by "
        "`_case_columns`, each keyed on `review_case_id` alone. All three "
        "`.correlate(entity_proposals)` to the `_mine`-scoped select they hang "
        "off, so they are evaluated per candidate row of a page that predicate "
        "has already admitted and can only see decisions belonging to a case "
        "this Principal holds. **What isolates them is that scoped statement "
        "and nothing else** — not the key, which spans every Principal. Both "
        "reads that use them are `_mine`-scoped; there is no third caller, and "
        "a fourth would have to add one. Statement-level would say more, and "
        "saying it requires a statement-level test of its own, which is the "
        "work this entry represents rather than a hole it is covering."
    ),
    "infrastructure/persistence/relationship_memory_review.py": (
        "eleven statements of fourteen — every write, and every read of a "
        "proposal, an aggregate, a version, an evidence row or the `entities` "
        "row that re-proves the promoted subject — compose `_mine` or `_bound`, "
        "the same one-line wrappers over partition_criterion and "
        "principal_bound_values that the plane it promotes into uses. **Three do "
        "not**, and the sibling entry above deliberately claims more than this "
        "one: all three are reads of `relationship_memory_review_decisions` "
        "keyed on `review_case_id` alone. Two are the `latest_sequence` and "
        "`latest_disposition` correlated subqueries in "
        "`relationship_memory_review_cases`, which `.correlate()` to the "
        "`_mine`-scoped proposals select they hang off, so they can only be "
        "evaluated against rows that predicate already admitted. The third is "
        "the decision-chain read in `decide_relationship_memory_review`, which "
        "runs after the `_mine`-scoped `FOR UPDATE` proposal read in the same "
        "transaction has already raised `ReviewNotFoundError` for a case the "
        "caller does not own. **What isolates each of the three is a scoped "
        "statement it is downstream of, and nothing else.** The two subqueries "
        "are isolated by `.correlate()`: they are evaluated per candidate row of "
        "the `_mine`-scoped proposals select, so they can only see decisions "
        "belonging to a case that predicate already admitted. The third is "
        "isolated by transaction order: the `_mine`-scoped `FOR UPDATE` read "
        "runs first in the same transaction and refuses a case the caller does "
        "not own, so the decision-chain read is unreachable for one. Neither "
        "protection comes from the key, and the earlier version of this entry "
        "said it did while conceding in the same paragraph that it does not. "
        "`review_case_id` is issued by `issue_identifier` and is generated "
        "unique, but the schema does not enforce that — "
        "`relationship_memory_proposals` carries no `UniqueConstraint` on the "
        "column — and the column carries no Principal predicate of its own. "
        "Forcing a collision shows the difference: with two Principals holding "
        "the same `review_case_id`, A's disposition surfaces on B's "
        "`_mine`-scoped case list and B's own decision is refused by a decision "
        "row B does not own. That residual is unreachable rather than defended "
        "— no `src/` path inserts a proposal, only two test modules do — and it "
        "is written down here because unreachable and prevented are different "
        "claims. Per-module for the same reason its sibling is: this plane has "
        "no bespoke statement-level scan yet."
    ),
}

#: Statements in `jobs.py` that build a query over a partitioned job table
#: *without* reaching the partition, as `function -> (statement count, reason)`.
#:
#: Exact, and counted, so a second unpartitioned statement inside an already
#: registered function reddens as loudly as a new function does. This is the
#: legible residual of C-3: the four sites below are not reached by a Principal
#: predicate, and each one says what holds it instead.
UNPARTITIONED_JOB_STATEMENTS: Final = {
    "job_principal": (
        1,
        "reads the subject's own row by its primary key to find the Principal a "
        "queued job belongs to. It *is* the derivation the partition comes from, "
        "so a partition predicate here would be circular; it fails closed with "
        "`UnownedJobSubjectError` when there is no such row.",
    ),
    "hold_lease": (
        1,
        "matches `operation_id` and `lease_owner` together and holds the row "
        "`FOR UPDATE`. The lease owner is a token this worker was issued, not "
        "something a request carries, and the answer is a boolean about a lease "
        "rather than any of the job's content.",
    ),
    "complete_job": (
        1,
        "same three-way match as `hold_lease` on the write path: a worker that "
        "does not hold the lease updates no row. Adding the Principal means "
        "giving the worker loop one to state, which is WP-05's lane.",
    ),
    "release_job": (
        1,
        "the failure counterpart of `complete_job`, matched on the same lease "
        "owner and state, and unpartitioned for the same reason.",
    ),
}

#: Every hand-written partition comparison in the tree, as
#: `module -> ((table, column), ...)` sorted with multiplicity.
#:
#: A registry rather than a ban, because seventeen exist and removing them is
#: other packages' work. What the registry buys is that an eighteenth cannot
#: appear silently — which is exactly how the relationship plane ended up with
#: three hand-written predicates and twenty-odd statements with none.
HAND_WRITTEN_COMPARISONS: Final = {
    "infrastructure/persistence/context_preferences.py": (
        ("context_preference_current", "principal_id"),
        ("context_preference_current", "principal_id"),
        ("context_preference_current", "principal_id"),
        ("context_preference_current", "principal_id"),
        ("context_preference_events", "principal_id"),
        ("context_preference_events", "principal_id"),
        ("context_preference_events", "principal_id"),
    ),
    "infrastructure/persistence/continuity_authoring.py": (
        ("continuity_authoring_submissions", "principal_id"),
        ("entities", "principal_id"),
    ),
    "infrastructure/persistence/project_entity_reconciliation.py": (
        ("entities", "principal_id"),
        ("project_entity_links", "principal_id"),
        ("project_entity_links", "principal_id"),
        ("project_entity_links", "principal_id"),
        ("projects", "principal_id"),
    ),
    "infrastructure/persistence/remote_identity.py": (("remote_clients", "principal_id"),),
    "infrastructure/persistence/user_accounts.py": (
        ("user_accounts", "principal_id"),
        ("user_accounts", "principal_id"),
    ),
    # WP02 auth-state inspection is Connection-bound and not behind
    # PrincipalContext: it reads the fixed local-operator row to classify
    # uninitialized vs ready vs inconsistent. HTTP must not gain a path that
    # supplies that UUID from a payload.
    "infrastructure/persistence/auth_state.py": (("user_accounts", "principal_id"),),
    # WP02 identity-plane stores are Connection-bound and not yet behind
    # PrincipalContext. Each comparison is table.c.principal_id against a
    # UUID the caller already resolved (list/revoke-all) or a generation
    # lookup for recovery sets. HTTP/ApplicationService must not gain a path
    # that supplies that UUID from a payload (WP03/WP04).
    "infrastructure/persistence/webauthn_auth.py": (
        ("auth_sessions", "principal_id"),
        ("recovery_code_sets", "principal_id"),
        ("recovery_code_sets", "principal_id"),
        ("webauthn_credentials", "principal_id"),
    ),
    # WP04 bootstrap registration binds the challenge to the fixed local
    # operator. The UUID is the repository constant, never a request field.
    "infrastructure/security/webauthn_ceremony.py": (("webauthn_challenges", "principal_id"),),
    "infrastructure/persistence/enrollment.py": (
        ("enrollments", "principal_id"),
        ("enrollments", "principal_id"),
    ),
    "infrastructure/persistence/review.py": (("capture_review_cases", "principal_id"),),
    "infrastructure/persistence/entity_identity_history.py": (
        ("entity_identity_effects", "principal_id"),
        ("entity_identity_operations", "principal_id"),
        ("entity_merge_records", "principal_id"),
        ("entity_mutation_events", "principal_id"),
    ),
    "infrastructure/persistence/entity_reenrichment.py": (
        ("self._tables.subjects", "principal_id"),
        ("self._tables.work", "principal_id"),
    )
    + (("table", "principal_id"),) * 11,
    # `WP-RI-A-02`'s evidence check, and the one predicate on this plane that
    # cannot be reached through the guard. A governed entity write may cite a
    # capture span, and `capture_spans` carries no principal partition --
    # `tests/architecture/test_user_owned_tables_are_partitioned` records why --
    # so the only thing that says whose span it is is the capture at the end of
    # the join. The comparison is on `captures.owner_principal_id` against the
    # server-resolved Principal already stamped on the write request, and a span
    # behind another Principal's capture answers exactly what an absent one
    # answers.
    "infrastructure/persistence/entity_authoring.py": (("captures", "owner_principal_id"),),
    # WP-11 grew this entry from fourteen comparisons to thirty-four, and every
    # new one is the same shape as the fourteen that were here: a
    # `<table>.c.principal_id == principal_id` predicate written into the
    # statement. Three of them read `table.c.principal_id` through the closed
    # `_OBJECT_TABLE` map rather than through a table variable, which the scanner
    # sees as the literal name `table`; the map holds only partitioned tables and
    # is private to the module, so the predicate is on a partitioned table in
    # every branch. `capture_review_decisions` is the acceptance gate: `accept`
    # resolves the review decision inside the caller's partition, so a decision
    # belonging to another Principal cannot promote this Principal's proposal.
    "infrastructure/persistence/situation_repository.py": (
        ("capture_review_decisions", "principal_id"),
        ("commitments", "principal_id"),
        ("commitments", "principal_id"),
        ("commitments", "principal_id"),
        ("continuity_lifecycle_events", "principal_id"),
        ("decisions", "principal_id"),
        ("decisions", "principal_id"),
        ("decisions", "principal_id"),
        ("frames", "principal_id"),
        ("frames", "principal_id"),
        ("frames", "principal_id"),
        ("project_entity_links", "principal_id"),
        ("project_history", "principal_id"),
        ("projects", "principal_id"),
        ("projects", "principal_id"),
        ("projects", "principal_id"),
        ("projects", "principal_id"),
        ("projects", "principal_id"),
        ("projects", "principal_id"),
        ("pulse_items", "principal_id"),
        ("pulse_items", "principal_id"),
        ("pulse_items", "principal_id"),
        ("relationship_events", "principal_id"),
        ("relationship_events", "principal_id"),
        ("situations", "principal_id"),
        ("situations", "principal_id"),
        ("situations", "principal_id"),
        ("situations", "principal_id"),
        ("situations", "principal_id"),
        ("situations", "principal_id"),
        ("situations", "principal_id"),
        # Record lineage S1: `propose_decision` refuses an Issue context, read
        # inside the caller's partition (S1 contract section 9).
        ("situations", "principal_id"),
        ("table", "principal_id"),
        ("table", "principal_id"),
        ("table", "principal_id"),
        ("tasks", "principal_id"),
        ("tasks", "principal_id"),
        ("tasks", "principal_id"),
        ("traces", "principal_id"),
    ),
    "infrastructure/persistence/task_management.py": (
        ("task_bulk_operations", "principal_id"),
        ("task_bulk_operations", "principal_id"),
        ("task_bulk_operations", "principal_id"),
        ("task_bulk_operations", "principal_id"),
        # WP-TUX-01: three hand-written `task_comments.principal_id` predicates
        # (idempotency lookup, insert conflict re-read, and keyset list).
        ("task_comments", "principal_id"),
        ("task_comments", "principal_id"),
        ("task_comments", "principal_id"),
        ("task_history", "principal_id"),
        ("task_history", "principal_id"),
        ("task_history", "principal_id"),
        ("task_history", "principal_id"),
        ("tasks", "principal_id"),
        ("tasks", "principal_id"),
        ("tasks", "principal_id"),
        ("tasks", "principal_id"),
        ("tasks", "principal_id"),
        ("tasks", "principal_id"),
    ),
    "infrastructure/persistence/commitment_management.py": (
        ("commitment_history", "principal_id"),
        ("commitment_history", "principal_id"),
        ("commitment_history", "principal_id"),
        ("commitments", "principal_id"),
        ("commitments", "principal_id"),
        ("commitments", "principal_id"),
        ("commitments", "principal_id"),
        ("commitments", "principal_id"),
    ),
    "infrastructure/persistence/unit_of_work.py": (
        ("capture_assertions", "principal_id"),
        ("captures", "owner_principal_id"),
        ("entity_proposal_review_decisions", "principal_id"),
    ),
}

#: A `FROM`, `JOIN`, `UPDATE`, or `INTO` naming a schema-qualified table, with
#: the alias that follows it when there is one. The negative lookahead keeps a
#: keyword from being read as an alias.
_TABLE_REFERENCE: Final = re.compile(
    r"\b(?:FROM|JOIN|UPDATE|INTO)\s+(?:knowledge|identity)\.(\w+)"
    r"(?:\s+(?!ON\b|WHERE\b|SET\b|VALUES\b|LEFT\b|RIGHT\b|INNER\b|JOIN\b|USING\b"
    r"|GROUP\b|ORDER\b|LIMIT\b|EXCEPT\b|UNION\b|AND\b|OR\b)(\w+))?",
    re.IGNORECASE,
)


def _partitioned_tables() -> dict[str, str]:
    """Every declared table carrying a partition column, as `variable -> name`."""
    return {
        name: str(table.name)
        for name, table in vars(declarations).items()
        if isinstance(table, Table) and any(column in table.c for column in PARTITION_COLUMNS)
    }


def _modules() -> list[Path]:
    return [path for path in sorted(PACKAGE.rglob("*.py")) if path != DECLARATIONS]


def _relative(path: Path) -> str:
    return str(path.relative_to(PACKAGE))


def _imported_from(tree: ast.Module, module: str) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == module:
            names.update(alias.asname or alias.name for alias in node.names)
    return names


def _modules_naming_a_partitioned_table() -> dict[str, frozenset[str]]:
    """Measured, not listed: which module imports which partitioned declaration."""
    partitioned = _partitioned_tables()
    found: dict[str, frozenset[str]] = {}
    for path in _modules():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        imported = _imported_from(tree, "my_pa.infrastructure.persistence.tables")
        named = imported & set(partitioned)
        if named:
            found[_relative(path)] = frozenset(named)
    return found


def _calls_the_guard(path: Path) -> frozenset[str]:
    """The `principal_scope` names a module both imports and calls."""
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    imported = _imported_from(tree, GUARD_MODULE) & GUARD_CALLS
    called: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in imported
        ):
            called.add(node.func.id)
    return frozenset(called)


def partition_column_reference(node: ast.expr) -> tuple[str, str] | None:
    """`<anything>.c.<partition column>` as `(what it was read off, column)`, or `None`.

    The receiver is rendered rather than required to be a bare `ast.Name`, and
    that is the whole of the fix this function carries. The first version
    matched only `<Name>.c.<column>`, so `plane.table.c.principal_id == …` — a
    partition predicate written by hand off an attribute chain — was invisible
    to it. An independent review replaced `partition_criterion(...)` in
    `reap_abandoned_jobs` with exactly that expression and all 140 tests in this
    module stayed green.

    The subscript spelling of a column is read too, because `table.c["principal_id"]`
    is the same access with different punctuation.

    Public: a control below runs it over the expression that got through.
    """
    if isinstance(node, ast.Attribute):
        column, accessor = node.attr, node.value
    elif (
        isinstance(node, ast.Subscript)
        and isinstance(node.slice, ast.Constant)
        and isinstance(node.slice.value, str)
    ):
        column, accessor = node.slice.value, node.value
    else:
        return None
    if column not in PARTITION_COLUMNS:
        return None
    if not isinstance(accessor, ast.Attribute) or accessor.attr != "c":
        return None
    return ast.unparse(accessor.value), column


def _hand_written_comparisons(path: Path) -> tuple[tuple[str, str], ...]:
    """Every `<table>.c.<partition column> == …` written at a call site.

    Both sides of the comparison, because `principal_id == table.c.principal_id`
    is the same predicate typed backwards and SQLAlchemy builds the same clause
    from it.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: list[tuple[str, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        for operand in (node.left, *node.comparators):
            reference = partition_column_reference(operand)
            if reference is not None:
                found.append(reference)
    return tuple(sorted(found))


def unscoped_table_references(statement: str, partitioned: frozenset[str]) -> tuple[str, ...]:
    """Which partitioned tables one SQL string names without constraining their partition.

    Public, and used by this module's own control: the same detector is run over
    a statement that really is unscoped, so a zero from the production scan is a
    measurement rather than a regex that matched nothing.
    """
    unscoped: list[str] = []
    for match in _TABLE_REFERENCE.finditer(statement):
        table, alias = match.group(1), match.group(2)
        if table not in partitioned:
            continue
        qualifier = alias or table
        if not any(
            re.search(rf"\b{re.escape(qualifier)}\.{column}\s*=\s*:", statement)
            for column in PARTITION_COLUMNS
        ):
            unscoped.append(f"{table} AS {qualifier}" if alias else table)
    return tuple(unscoped)


def _sql_literals(path: Path) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return [
        (node.lineno, node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]


def test_the_scan_finds_a_partitioned_schema_and_a_source_tree() -> None:
    """Guards every test below against passing because nothing was parsed."""
    partitioned = _partitioned_tables()
    assert len(partitioned) >= 30, (
        f"only {len(partitioned)} partitioned tables were derived from the live "
        "declaration; the schema scan is not measuring the schema"
    )
    assert "relationship_people" in partitioned.values()
    assert "captures" in partitioned.values()
    assert len(_modules()) >= 100
    assert _modules_naming_a_partitioned_table(), "no module names a partitioned table at all"


def test_every_module_naming_a_partitioned_table_is_guarded_or_registered() -> None:
    """Claim 1: exact accounting. A new unscoped reader fails here, not in review."""
    measured = set(_modules_naming_a_partitioned_table())
    accounted = REACHED_THROUGH_THE_GUARD | set(QUARANTINED)

    unaccounted = sorted(measured - accounted)
    assert unaccounted == [], (
        f"{unaccounted} name a principal-partitioned table without reaching it "
        f"through {GUARD_MODULE} and without a registered reason. Scope the "
        "statements through `principal_scope`, or register the module in "
        "QUARANTINED with what holds the partition instead"
    )

    stale = sorted(accounted - measured)
    assert stale == [], (
        f"{stale} are registered here but no longer name a partitioned table. A "
        "registry that outlives what it describes stops being a measurement"
    )

    overlap = sorted(REACHED_THROUGH_THE_GUARD & set(QUARANTINED))
    assert overlap == [], f"{overlap} are both guarded and quarantined; one is wrong"


def test_a_module_registered_as_guarded_actually_calls_the_guard() -> None:
    """Claim 2: importing `principal_scope` is not using it."""
    for relative in sorted(REACHED_THROUGH_THE_GUARD):
        path = PACKAGE / relative
        assert path.is_file(), f"{relative} is registered as guarded but does not exist"
        called = _calls_the_guard(path)
        assert called, (
            f"{relative} is registered as reaching the partition through "
            f"{GUARD_MODULE}, but calls none of {sorted(GUARD_CALLS)}"
        )

    # The control: a module that is *not* registered as guarded calls none of
    # them, so the detector above distinguishes rather than always answering yes.
    unguarded = PACKAGE / "infrastructure" / "persistence" / "situation_repository.py"
    assert _calls_the_guard(unguarded) == frozenset()


@pytest.mark.parametrize("path", _modules(), ids=_relative)
def test_raw_sql_carries_the_partition_on_every_table_reference(path: Path) -> None:
    """Claim 3: the one place `principal_scope` cannot intervene states it itself."""
    partitioned = frozenset(_partitioned_tables().values())
    for lineno, statement in _sql_literals(path):
        unscoped = unscoped_table_references(statement, partitioned)
        assert unscoped == (), (
            f"{_relative(path)}:{lineno} names {list(unscoped)} in raw SQL with no "
            "principal predicate on that reference. A `text()` block is where the "
            "expression-language guard cannot reach, so the partition has to be "
            "written into the statement — including inside a JOIN condition, where "
            "omitting it lets another Principal's row decide the answer"
        )


def test_the_raw_sql_detector_reports_a_statement_that_really_is_unscoped() -> None:
    """The control for claim 3. Without it, a regex matching nothing would pass."""
    partitioned = frozenset(_partitioned_tables().values())

    bypass = "SELECT display_name FROM knowledge.relationship_people WHERE person_id = :person_id"
    assert unscoped_table_references(bypass, partitioned) == ("relationship_people",)

    aliased = (
        "SELECT 1 FROM knowledge.relationship_observation_links link "
        "JOIN knowledge.relationship_identity_resolutions receipt "
        "ON receipt.resolution_id = link.resolution_id "
        "WHERE link.principal_id = :principal_id"
    )
    assert unscoped_table_references(aliased, partitioned) == (
        "relationship_identity_resolutions AS receipt",
    )

    scoped = (
        "SELECT 1 FROM knowledge.relationship_people person "
        "WHERE person.principal_id = :principal_id AND person.person_id = :person_id"
    )
    assert unscoped_table_references(scoped, partitioned) == ()

    # An unpartitioned table is not this control's business and must not be
    # reported, or the production scan above would fail for the wrong reason.
    unpartitioned = "SELECT 1 FROM knowledge.sources WHERE source_id = :source_id"
    assert unscoped_table_references(unpartitioned, partitioned) == ()


def test_hand_written_partition_comparisons_match_their_registry_exactly() -> None:
    """Claim 4: the drift that caused the defect cannot grow without being named."""
    measured = {
        _relative(path): comparisons
        for path in _modules()
        if (comparisons := _hand_written_comparisons(path))
    }
    assert measured == HAND_WRITTEN_COMPARISONS, (
        "the hand-written partition comparisons in the tree no longer match their "
        "registry. A predicate written at a call site is one a neighbouring call "
        "site can forget — which is how the relationship plane acquired three "
        "hand-written comparisons and twenty-odd statements with none. Reach the "
        "partition through `principal_scope`, or add the site here with a reason"
    )

    # The control: the detector finds a comparison when there is one to find,
    # in each shape that is one. The attribute-chain case is here because it was
    # a reachable bypass — `plane.table.c.principal_id == principal_id`
    # substituted for `partition_criterion(...)` in `reap_abandoned_jobs` left
    # every test in this module green.
    for source, expected in (
        ("captures.c.owner_principal_id", ("captures", "owner_principal_id")),
        ("plane.table.c.principal_id", ("plane.table", "principal_id")),
        ("self._plane.table.c.principal_id", ("self._plane.table", "principal_id")),
        ("table.c['principal_id']", ("table", "principal_id")),
    ):
        parsed = ast.parse(source, mode="eval").body
        assert partition_column_reference(parsed) == expected, source

    # And it distinguishes: a non-partition column is not a partition predicate,
    # and a column read off something that is not a `.c` collection is not one
    # either. A detector that answered yes to everything would report the whole
    # tree and the registry would stop meaning anything.
    for ignored in ("jobs.c.state", "row.principal_id", "plane.table.principal_id"):
        assert partition_column_reference(ast.parse(ignored, mode="eval").body) is None, ignored


def test_every_relationship_statement_reaches_the_partition() -> None:
    """The module WP-04 repaired, statement by statement.

    Claim 1 says the module uses `principal_scope` somewhere; this says every
    statement in it does. The unit is one top-level statement inside a method,
    because that is how a query is built here: one `select`/`update`/`insert`
    chain per statement. A statement naming a partitioned declaration must also
    name `_mine` (the read and update predicate) or `_bound` (the insert
    stamp) — or be the one `text()` block, which claim 3 covers instead.
    """
    path = PACKAGE / "infrastructure" / "persistence" / "relationships.py"
    partitioned = set(_partitioned_tables())
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

    checked = 0
    offending: list[str] = []
    for function in ast.walk(tree):
        if not isinstance(function, ast.FunctionDef):
            continue
        for statement in ast.walk(function):
            if not isinstance(statement, ast.Expr | ast.Assign | ast.AnnAssign | ast.Return):
                continue
            rendered = ast.unparse(statement)
            if not any(
                f"{table}.c" in rendered or f"({table}," in rendered for table in partitioned
            ):
                continue
            if "text(" in rendered:
                continue
            checked += 1
            if "self._mine(" not in rendered and "self._bound(" not in rendered:
                offending.append(f"{function.name}:{statement.lineno}")

    assert checked >= 25, (
        f"only {checked} relationship statements were examined; the walk is not "
        "reaching the module's queries"
    )
    assert offending == [], (
        f"{offending} build a statement over a principal-partitioned relationship "
        "table without reaching the partition through `principal_scope`. Every "
        "read and update predicate goes through `_mine`; every insert goes "
        "through `_bound`"
    )


def test_every_memory_proposal_statement_reaches_the_partition() -> None:
    """The producer's insert, statement by statement, which is two statements.

    Claim 1 says the module uses `principal_scope` somewhere; this says every
    statement in it does. It is the cheapest such claim in this file to check and
    the strictest: the module builds exactly two statements, both `insert`s, and
    both are stamped through `_bound` -- there is no read to scope and no third
    statement whose classification could be argued about.

    `_bound` and never `_mine`, and the asymmetry is the port rather than an
    omission. `RelationshipMemoryProposalRepository` declares one method and it
    inserts; a `_mine`-scoped read here would be a read the port has no method
    for, which is the whole of what makes a producer unable to read back what a
    reviewer did with its candidate.
    """
    path = PACKAGE / "infrastructure" / "persistence" / "relationship_memory_proposals.py"
    partitioned = set(_partitioned_tables())
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

    checked = 0
    offending: list[str] = []
    for function in ast.walk(tree):
        if not isinstance(function, ast.FunctionDef):
            continue
        for statement in ast.walk(function):
            if not isinstance(statement, ast.Expr | ast.Assign | ast.AnnAssign | ast.Return):
                continue
            rendered = ast.unparse(statement)
            if not any(f"insert({table})" in rendered for table in partitioned):
                continue
            checked += 1
            if "_bound(" not in rendered:
                offending.append(f"{function.name}:{statement.lineno}")

    assert checked == 2, (
        f"{checked} statements over a partitioned table were examined, not two. "
        "The producer's whole persistence surface is one insert of a candidate "
        "and one insert per evidence row; a third is a reach this port does not "
        "declare a method for"
    )
    assert offending == [], (
        f"{offending} insert into a principal-partitioned memory table without "
        "stamping the partition through `principal_scope`. Every insert here goes "
        "through `_bound`, which refuses a value that already carries one"
    )


#: A floor under the anti-vacuity floor. The widened walk reaches **thirty-four**
#: statements touching a partitioned table at this head; thirty leaves room for
#: one or two to be removed without reddening the suite, while a walk that
#: silently stopped reaching the module fails loudly.
#:
#: Both numbers here have been wrong before, three times. The floor was 9
#: against 31, which would have let two thirds of the module go blind; then 28
#: against a comment claiming 31 when the true count was 32; then 30 against a
#: comment still claiming thirty-two when the walk had grown to 35, so five
#: statements could have been hidden without reddening. A floor is only
#: anti-vacuity if it sits just under the real figure, and the figure is derived
#: by running the walk rather than by counting queries by eye -- which is how
#: each of the three was found, and never by reading the comment.
_MINIMUM_ENTITY_STATEMENTS: Final = 34


#: Each partitioned table matched as a whole word, so `select(entities)` counts
#: as naming `entities` while `entity_aliases` does not match `entities`.
#: Cached, because the walk asks per statement per table.
@cache
def _names_table(table: str) -> re.Pattern[str]:
    return re.compile(rf"\b{re.escape(table)}\b")


#: The source a statement contributes *itself*, excluding any body it encloses.
#:
#: Walking every `ast.stmt` and unparsing it whole is wrong in the other
#: direction: a `FunctionDef` unparses to its entire body, so every function
#: containing a query matches, and so does its docstring. What the guard wants
#: is the part of each statement that can carry a query — the value of an
#: assignment, the iterable of a `for`, the test of an `if`, the subject of a
#: `with` — so a query hidden in any of those is read exactly once, and an
#: enclosing block is not read at all.
def _own_source(statement: ast.stmt) -> str:
    carried: list[ast.expr] = []
    if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant):
        # A docstring is an `Expr` over a string constant. It carries no query,
        # and prose about `entities.resolve` is not a read of `entities`.
        return ""
    if (
        (isinstance(statement, ast.Expr | ast.Return) and statement.value is not None)
        or isinstance(statement, ast.Assign | ast.AugAssign)
        or (isinstance(statement, ast.AnnAssign) and statement.value is not None)
    ):
        carried.append(statement.value)
    elif isinstance(statement, ast.For | ast.AsyncFor):
        carried.append(statement.iter)
    elif isinstance(statement, ast.If | ast.While):
        carried.append(statement.test)
    elif isinstance(statement, ast.With | ast.AsyncWith):
        carried.extend(item.context_expr for item in statement.items)
    elif isinstance(statement, ast.Raise) and statement.exc is not None:
        carried.append(statement.exc)
    elif isinstance(statement, ast.Assert):
        carried.append(statement.test)
    return " ".join(ast.unparse(expression) for expression in carried)


#: The two modules that make up the generalized entity plane's persistence.
#:
#: Both, and naming only the first was a live blind spot: `WP-RI-A-02` put the
#: plane's guarded writes in a second module, and a walk anchored on one file
#: would have reported the plane compliant while every write it added went
#: unread. A guard scoped to where the last defect was found is a guard shaped
#: by where the last defect was found.
_ENTITY_PLANE_MODULES: Final = (
    PACKAGE / "infrastructure" / "persistence" / "entity.py",
    PACKAGE / "infrastructure" / "persistence" / "entity_authoring.py",
)

#: `<module>:<function>` sites that name a partitioned table without carrying
#: `_mine` or `_bound`, each with what holds the partition instead.
#:
#: One entry, and it is not a hole. `_record_evidence` proves that a cited
#: capture span is this Principal's, and `capture_spans` carries no principal
#: partition at all — `tests/architecture/test_user_owned_tables_are_partitioned`
#: records why — so there is nothing on that table for `_mine` to constrain. The
#: partition comes from the far end of the join, `captures.owner_principal_id`,
#: compared against the Principal already stamped on the write request; that
#: comparison is registered in `HAND_WRITTEN_COMPARISONS` above, so removing it
#: reddens there rather than passing quietly here.
#:
#: **It stayed one entry through `WP-RI-B-05`, which added a second span walk.**
#: `EntitiesRepository.record_proposal_evidence_link` proves the same thing
#: about the same table for a *proposal's* evidence, and reaches the partition
#: through `_mine` on both joined tables instead — so it is guarded rather than
#: registered. Two spellings of one precondition were enough; three would have
#: been a pattern.
_UNGUARDED_ENTITY_PLANE_STATEMENTS: Final = frozenset({"entity_authoring.py:_record_evidence"})

#: The six closed table choices `proposal_target_version` binds before one
#: `_mine(table, principal_id)` query. The assignment is not itself a query, so
#: statement-local scans cannot see the downstream guard. The exact mapping and
#: guarded consumer are asserted together below; this is not a general dynamic
#: table exemption.
_DYNAMIC_PROPOSAL_TARGET_TABLES: Final = frozenset(
    {
        "entities",
        "entity_external_identifiers",
        "entity_aliases",
        "entity_assignments",
        "entity_relationships",
        "entity_observations",
    }
)


def _is_dynamic_proposal_target_binding(function: str, statement: ast.stmt) -> bool:
    if function != "proposal_target_version" or not isinstance(statement, ast.Assign):
        return False
    return any(
        isinstance(target, ast.Name) and target.id == "target" for target in statement.targets
    )


def _entity_plane_statements() -> Iterator[tuple[Path, str, ast.stmt]]:
    """Every statement of every function in the entity plane's two modules."""
    for path in _ENTITY_PLANE_MODULES:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for function in ast.walk(tree):
            if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for statement in ast.walk(function):
                if isinstance(statement, ast.stmt):
                    yield path, function.name, statement


def test_every_entity_statement_reaches_the_partition() -> None:
    """The generalized entity plane, statement by statement.

    The same claim `test_every_relationship_statement_reaches_the_partition`
    makes about the WP-9 substrate, made about the plane that generalizes it,
    and made the same way: a statement naming a partitioned declaration must
    also name `_mine` (the read predicate) or `_bound` (the insert stamp).

    **Every statement kind, and the table named any way at all.** This walk used
    to admit four kinds and to recognise a table only as `entities.c` or
    `(entities,`. Both halves let real reads through: `for row in
    conn.execute(select(entities.c.x)).all():` is a `For`, `if
    conn.execute(...).first():` is an `If`, and
    `conn.execute(select(entities)).all()` -- a whole-table read of every
    Principal's rows, in the idiom this plane uses for `assignments`,
    `relationships` and `observations` -- matches neither spelling. That last
    one was planted into `get` and the entire architecture tier passed. A guard
    whose job is to catch the statement nobody wrote a test for cannot afford a
    shape it does not read, so it reads them all and matches the table as a bare
    name.
    """
    partitioned = set(_partitioned_tables())
    checked = 0
    offending: list[str] = []
    for path, function, statement in _entity_plane_statements():
        rendered = _own_source(statement)
        if not any(_names_table(table).search(rendered) for table in partitioned):
            continue
        checked += 1
        if "_mine(" in rendered or "_bound(" in rendered:
            continue
        if _is_dynamic_proposal_target_binding(function, statement):
            continue
        if f"{path.name}:{function}" in _UNGUARDED_ENTITY_PLANE_STATEMENTS:
            continue
        offending.append(f"{path.name}:{function}:{statement.lineno}")

    # The floor tracks the real count rather than sitting far beneath it. At 9,
    # against the statements actually present, a refactor could hide two-thirds
    # of the plane's queries from this walk and still clear it -- an
    # anti-vacuity floor that cannot detect the vacuity it exists for.
    assert checked >= _MINIMUM_ENTITY_STATEMENTS, (
        f"only {checked} entity statements were examined, against at least "
        f"{_MINIMUM_ENTITY_STATEMENTS} present; the walk is not reaching the "
        "plane's queries"
    )
    assert offending == [], (
        f"{offending} build a statement over a principal-partitioned entity "
        "table without reaching the partition through `principal_scope`. Every "
        "read predicate goes through `_mine`; every insert goes through `_bound`"
    )


#: Statements in `reveal.py` that name a partitioned table without carrying the
#: predicate themselves, as `function -> (statement count, reason)`.
#:
#: Exact and counted, the way `_UNPARTITIONED_JOB_STATEMENTS` is, so a second
#: unscoped statement inside an already registered function reddens as loudly as
#: a new function does. **Neither entry is a hole**: each is a fragment that only
#: ever becomes a query inside a `principal_scoped(...)` call, and the test below
#: asserts that composition rather than accepting the claim.
_REVEAL_FRAGMENTS: Final[dict[str, tuple[int, str]]] = {
    "_proposals": (
        1,
        "the correlated `latest_disposition` subquery over `capture_review_cases`, "
        "composed into the scoped statement in the same function. Correlated to "
        "the outer case, so it carries the partition its consumer imposes.",
    ),
    "_assertion_selection": (
        1,
        "the assertion column and join list, which is not a query: both callers "
        "wrap it in `principal_scoped(..., capture_assertions, context)` before "
        "it is executed.",
    ),
}


def test_every_reveal_statement_reaches_the_partition() -> None:
    """The evidence traversal, statement by statement.

    Claim 1 says `reveal.py` uses `principal_scope` somewhere; this says every
    statement in it does — which is the claim the capability's isolation actually
    rests on, because a reveal walks eight tables and only five of them carry a
    partition column at all.

    **The three that do not are the point.** `capture_spans`,
    `capture_proposals` and `capture_proposal_spans` have no `principal_id`, so
    `principal_scoped` refuses a statement rooted at one — it raises
    `UnpartitionedTableError` — and the only way to read them is to root the
    statement at `capture_versions` and join outward. A statement here therefore
    passes not by naming a partitioned table plus a filter, but by handing
    `principal_scoped` a table that *can* carry the predicate. That makes "the
    scope is at the query" a property of the shape rather than of a comparison
    somebody remembered to write.

    The unit is one top-level statement inside a function, the same unit
    `test_every_relationship_statement_reaches_the_partition` uses, and the
    non-zero floor below is what stops this passing over a module the walk
    failed to parse.
    """
    path = PACKAGE / "infrastructure" / "persistence" / "reveal.py"
    partitioned = set(_partitioned_tables())
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))

    checked = 0
    offending: list[str] = []
    fragments: dict[str, int] = {}
    for function in ast.walk(tree):
        if not isinstance(function, ast.FunctionDef):
            continue
        for statement in ast.walk(function):
            if not isinstance(statement, ast.Expr | ast.Assign | ast.AnnAssign | ast.Return):
                continue
            rendered = ast.unparse(statement)
            if not any(f"{table}.c" in rendered for table in partitioned):
                continue
            checked += 1
            if "principal_scoped(" in rendered:
                continue
            if function.name in _REVEAL_FRAGMENTS:
                fragments[function.name] = fragments.get(function.name, 0) + 1
                continue
            offending.append(f"{function.name}:{statement.lineno}")

    assert checked >= 8, (
        f"only {checked} reveal statements were examined; the walk is not "
        "reaching the module's queries"
    )
    assert offending == [], (
        f"{offending} build a statement over a principal-partitioned capture "
        "table without reaching the partition through `principal_scope`"
    )
    assert fragments == {name: count for name, (count, _) in _REVEAL_FRAGMENTS.items()}, (
        f"{fragments} unscoped statements were found where "
        f"{ {name: count for name, (count, _) in _REVEAL_FRAGMENTS.items()} } are "
        "registered; a fragment gained or lost a statement"
    )
    # And the registered fragments really are composed under the guard, rather
    # than merely asserted to be. Without this the registry above would be an
    # exemption list that could name anything.
    bodies = {
        node.name: ast.unparse(node) for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
    }
    for name in _REVEAL_FRAGMENTS:
        composed_by_a_caller = re.search(rf"principal_scoped\(\s*{re.escape(name)}\(", source)
        composed_in_place = "principal_scoped(" in bodies.get(name, "")
        assert composed_by_a_caller or composed_in_place, (
            f"{name} is registered as a fragment whose consumer imposes the "
            "partition, but nothing composes it under principal_scoped"
        )
    # The control, and it is what makes the assertion above mean something: the
    # module does read the three unpartitioned evidence tables, so "every
    # statement is scoped" is a statement about a traversal that genuinely
    # leaves the partitioned tables rather than one that never does.
    for unscoped in ("capture_spans", "capture_proposals", "capture_proposal_spans"):
        assert unscoped not in partitioned, f"{unscoped} now carries a partition column"
        assert f"{unscoped}.c." in source, f"{unscoped} is no longer traversed here"


#: The expression nodes a reference may sit inside without leaving the query it
#: belongs to.
#:
#: **This enumeration is the fail-closed one, and that is why it is allowed to be
#: an enumeration.** Ascending stops the moment a parent is not one of these, so
#: a node kind nobody thought of makes the expression this rule inspects
#: *smaller* — and a smaller expression is one the partition predicate is less
#: likely to appear inside, which reddens. The enumeration that was not
#: fail-closed is the one this rule replaces: a list of *statement* kinds, where
#: a shape nobody thought of was skipped entirely and passed in silence.
_CHAIN_LINKS: Final = (
    ast.Attribute,
    ast.Call,
    ast.keyword,
    ast.Starred,
    ast.Subscript,
    ast.Compare,
    ast.BoolOp,
    ast.BinOp,
    ast.UnaryOp,
    ast.Await,
)

#: The calls that apply a predicate to a statement. A `partition_criterion(...)`
#: has to be an argument of one of these to count: written anywhere else in the
#: expression it is a value nothing filters by, and a rule that accepted the mere
#: presence of the text would accept `connection.execute(select(...),
#: partition_criterion(enrollments, context))`.
_FILTERING_CALLS: Final = ("where", "having", "filter")

#: Which argument of each guard call names the table it partitions.
#: `partition_criterion(table, context)` builds the predicate; `principal_scoped`
#: takes the statement first and the table second and imposes it, which is how
#: `reveal.py` scopes a traversal it cannot root at a partitioned table.
_GUARD_TABLE_ARGUMENT: Final = {"partition_criterion": 0, "principal_scoped": 1}


def _parents(tree: ast.AST) -> dict[int, ast.AST]:
    return {id(child): node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}


def executable_literals(tree: ast.Module) -> list[tuple[int, str]]:
    """Every string constant that is not a docstring.

    Public, because the rule below is stated over it. Docstrings are excluded and
    the exclusion is the point: `knowledge.py`'s own docstring explains the
    partition at length and names `enrollments` a dozen times, so prose that
    explains a rule must not be the reason the rule cannot be written.
    """
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        first = node.body[0] if node.body else None
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            docstrings.add(id(first.value))
    return [
        (node.lineno, node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
    ]


def tables_named_in_strings(tree: ast.Module, partitioned: dict[str, str]) -> list[str]:
    """Where a partitioned table is named in a string rather than in an expression.

    The reference scan follows `Name` and `Attribute` nodes, and there is no such
    node in `METADATA.tables["enrollments"]` or in a `text()` block. Both are ways
    of reaching the table that the scan structurally cannot see, so the rule is
    that the module does not write the name at all in anything it executes —
    which is a property a reader can check by eye and a scan can check exactly.
    """
    wanted = set(partitioned) | set(partitioned.values())
    return [
        f"{lineno}:{name}"
        for lineno, literal in executable_literals(tree)
        for name in sorted(wanted)
        if name in literal
    ]


def _enclosing_expression(node: ast.AST, parents: dict[int, ast.AST]) -> ast.AST:
    """The whole chained expression one node belongs to."""
    current = node
    while isinstance(parents.get(id(current)), _CHAIN_LINKS):
        current = parents[id(current)]
    return current


def local_names_for(tree: ast.Module, partitioned: frozenset[str]) -> frozenset[str]:
    """Every name this module can reach a partitioned table by.

    The declared names plus whatever the module renamed them to on import.
    Public, because a scan that read only the canonical spelling would be
    defeated by `from ...tables import enrollments as e`, which is one line and
    changes nothing else about the read.
    """
    renamed = {
        alias.asname
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.asname and alias.name in partitioned
    }
    return partitioned | frozenset(renamed)


def table_reference(node: ast.AST, names: frozenset[str]) -> str | None:
    """The partitioned table one node names, however it names it.

    Public: a control below runs it over each spelling. A bare `enrollments`, an
    `enrollments` renamed on import, and a `tables.enrollments` read through the
    declaration module are the same table, and the rendering returned is what the
    guard call has to name for the reference to count as reached.
    """
    if isinstance(node, ast.Name) and node.id in names:
        return node.id
    if isinstance(node, ast.Attribute) and node.attr in names:
        return ast.unparse(node)
    return None


def _is_the_table_a_guard_call_names(node: ast.AST, parent: ast.AST | None) -> bool:
    """Whether this mention *is* the table argument of a guard call.

    `partition_criterion(enrollments, context)` names the table in order to
    partition it, so the mention inside the call is reached by definition. Held
    separately from the chain rule because a criterion bound to a name —
    `mine = partition_criterion(table, context)`, which is how `jobs.py` writes
    it — is applied by a `.where()` somewhere else entirely, and a rule that
    demanded the filtering call be in the same expression would refuse the one
    spelling this repository already treats as correct.
    """
    if not isinstance(parent, ast.Call) or not isinstance(parent.func, ast.Name):
        return False
    position = _GUARD_TABLE_ARGUMENT.get(parent.func.id)
    return position is not None and len(parent.args) > position and parent.args[position] is node


def _tables_the_guard_reaches(chain: ast.AST) -> set[str]:
    reached: set[str] = set()
    for node in ast.walk(chain):
        if not isinstance(node, ast.Call):
            continue
        name = node.func.attr if isinstance(node.func, ast.Attribute) else None
        if isinstance(node.func, ast.Name) and node.func.id == "principal_scoped":
            position = _GUARD_TABLE_ARGUMENT["principal_scoped"]
            if len(node.args) > position:
                reached.add(ast.unparse(node.args[position]))
            continue
        if name not in _FILTERING_CALLS:
            continue
        for argument in node.args:
            applied = argument.value if isinstance(argument, ast.Starred) else argument
            if (
                isinstance(applied, ast.Call)
                and isinstance(applied.func, ast.Name)
                and applied.func.id == "partition_criterion"
                and applied.args
            ):
                reached.add(ast.unparse(applied.args[_GUARD_TABLE_ARGUMENT["partition_criterion"]]))
    return reached


def unpartitioned_references(
    tree: ast.Module, partitioned: frozenset[str]
) -> tuple[int, list[str]]:
    """Every mention of a partitioned table that no guard call in its expression reaches.

    Public, because a control below runs it over a module with the partition
    predicates removed, so the zero it reports for the real module is a
    measurement rather than a scan that matched nothing.

    The unit is the *reference*, not the statement. A statement-kind enumeration
    is what let three unpartitioned `SELECT`s over `enrollments` — one annotated
    assignment, one through `enrollments.alias()`, one as a `for` iterator — pass
    the whole of this suite while a plain assignment beside them reddened. A
    module cannot reach a table it never names, so quantifying over the names
    leaves nothing for a statement shape to hide behind: the alias case is caught
    at `alias = enrollments.alias()` itself, which is where the table is named,
    and no chain of rebinding can reach the table without that line existing.

    What is *not* covered here is a table named in raw SQL rather than in Python,
    which is claim 3's, and a module other than this one, which is claim 1's.
    """
    parents = _parents(tree)
    names = local_names_for(tree, partitioned)
    checked = 0
    offending: list[str] = []
    for node in ast.walk(tree):
        named = table_reference(node, names)
        if named is None:
            continue
        checked += 1
        if _is_the_table_a_guard_call_names(node, parents.get(id(node))):
            continue
        chain = _enclosing_expression(node, parents)
        if named not in _tables_the_guard_reaches(chain):
            offending.append(f"{getattr(node, 'lineno', 0)}:{ast.unparse(node)}")
    return checked, offending


def test_every_entity_statement_reaches_the_partition_of_each_table_it_names() -> None:
    """The entity plane, per *table* rather than per statement.

    `test_every_entity_statement_reaches_the_partition` above asks whether a
    statement naming a partitioned table also names `_mine` or `_bound`
    somewhere. The ninth review measured the gap that leaves, and two reviewers
    found it independently: `entities_by_identifier` and `entities_by_alias`
    each join two partitioned tables in one statement and carry two `_mine(...)`
    calls to match — one for the parent entity, one for the child row. Delete
    either and the statement still contains a `_mine(`, so the older claim stays
    green while a partition is gone.

    The child-side predicate is the one that matters most. It is the only thing
    standing between a caller and *a row another Principal owns hanging off an
    entity the caller owns* — the arrangement `tests/security/
    test_entity_privacy_regression.py` names as the threat. With it removed,
    `entities.resolve` answers `resolved_exact` from another Principal's alias
    row.

    `_mine` and `_bound` both take the table as their first argument, so the
    stronger claim needs no new vocabulary: for each partitioned table a
    statement names, that same statement must guard *that* table. One `_mine`
    can no longer stand in for a second table's missing one.

    The statement-level test is kept rather than replaced. This one is strictly
    stronger, but the two are read together: a reader who sees only this one
    would not learn that the weaker claim was ever insufficient, which is the
    fact the campaign keeps paying to rediscover.
    """
    path = PACKAGE / "infrastructure" / "persistence" / "entity.py"
    partitioned = set(_partitioned_tables())
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

    # **Every name the module can reach a table by, not just the declared one.**
    # This walk matches the table as a bare name inside a function body, so a
    # `Table.alias()` bound once at module scope reaches the table under a name
    # no query statement spells -- and the tenth review used exactly that to
    # delete a child-side partition with the whole architecture tier green. An
    # in-function alias was already caught, because the assignment naming the
    # table is itself a statement inside the function; a module-level one was
    # not. Aliases are resolved to the table they wrap, so the guard call still
    # has to name that table.
    def _aliased_table(value: ast.expr | None) -> str | None:
        """The table a module-level binding *is*, if it is one.

        Narrow deliberately. A binding that merely selects columns --
        `_ENTITY_COLUMNS = (entities.c.entity_id, ...)`, `_DIRECTIONS` holding
        lambdas over `entity_relationships.c.*` -- names a table without being a
        second way to query it, and treating those as aliases demanded a
        partition predicate beside every use of a column tuple. Only the table
        itself and `<table>.alias(...)` widen the reachable set.
        """
        if isinstance(value, ast.Name) and value.id in partitioned:
            return value.id
        if (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and value.func.attr == "alias"
            and isinstance(value.func.value, ast.Name)
            and value.func.value.id in partitioned
        ):
            return value.func.value.id
        return None

    def _columns_of(value: ast.expr | None) -> str | None:
        """The table a module-level binding selects columns from, if it does.

        **This was excluded, and the exclusion's stated reason was false.** The
        comment read "a binding that merely selects columns ... is not a second
        way to query it". It is: `select(*_ENTITY_COLUMNS)` compiles to
        `SELECT knowledge.entities.entity_id, ... FROM knowledge.entities` --
        SQLAlchemy derives the `FROM` from the columns selected -- and that is
        this module's *dominant* query idiom, used at three call sites. The
        eleventh review measured the cost: a new whole-plane read written as
        `select(*_ENTITY_COLUMNS)` with no partition predicate at all passed the
        walk 252/252, because the statement never spells `entities`.

        Kept separate from `_aliased_table` because the requirement differs: a
        column tuple only reaches the table when it is handed to a query
        constructor, so demanding a predicate beside every mention of one would
        redden ordinary indexing and slicing.
        """
        if value is None:
            return None
        for inner in ast.walk(value):
            if (
                isinstance(inner, ast.Attribute)
                and isinstance(inner.value, ast.Attribute)
                and inner.value.attr == "c"
                and isinstance(inner.value.value, ast.Name)
                and inner.value.value.id in partitioned
            ):
                return inner.value.value.id
        return None

    aliases: dict[str, str] = {}
    column_tuples: dict[str, str] = {}
    for statement in tree.body:
        if not isinstance(statement, ast.Assign | ast.AnnAssign):
            continue
        targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
        names = [target.id for target in targets if isinstance(target, ast.Name)]
        table = _aliased_table(statement.value)
        if table is not None:
            for name in names:
                aliases[name] = table
            continue
        columns = _columns_of(statement.value)
        if columns is not None:
            for name in names:
                column_tuples[name] = columns

    checked = 0
    offending: list[str] = []
    for function in ast.walk(tree):
        if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for statement in ast.walk(function):
            if not isinstance(statement, ast.stmt):
                continue
            rendered = _own_source(statement)
            named = {table for table in partitioned if _names_table(table).search(rendered)}
            named |= {
                table
                for alias, table in aliases.items()
                if re.search(rf"\b{re.escape(alias)}\b", rendered)
            }
            if re.search(r"\b(?:select|insert|update|delete)\(", rendered):
                named |= {
                    table
                    for binding, table in column_tuples.items()
                    if re.search(rf"\b{re.escape(binding)}\b", rendered)
                }
            if not named:
                continue
            checked += 1
            if _is_dynamic_proposal_target_binding(function.name, statement):
                assert named == _DYNAMIC_PROPOSAL_TARGET_TABLES
                continue
            for table in sorted(named):
                reachable = [table, *[a for a, t in aliases.items() if t == table]]
                guarded = any(
                    re.search(rf"_(?:mine|bound)\(\s*{re.escape(spelling)}\s*,", rendered)
                    for spelling in reachable
                )
                if not guarded:
                    offending.append(f"{function.name}:{statement.lineno}:{table}")

    assert checked >= _MINIMUM_ENTITY_STATEMENTS, (
        f"only {checked} statements naming a partitioned table were examined, "
        f"against {_MINIMUM_ENTITY_STATEMENTS} expected; the walk is not "
        "reaching the entity plane's queries"
    )
    assert sorted(set(offending)) == [], (
        f"{sorted(set(offending))} name a principal-partitioned table that the "
        "same statement does not guard. A join whose parent side is partitioned "
        "and whose child side is not answers from another Principal's row under "
        "this Principal's name"
    )


def test_the_dynamic_proposal_target_map_is_closed_and_its_consumer_is_scoped() -> None:
    path = PACKAGE / "infrastructure" / "persistence" / "entity.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    function = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "proposal_target_version"
    )
    binding = next(
        statement
        for statement in function.body
        if isinstance(statement, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "target" for target in statement.targets
        )
    )
    rendered_binding = ast.unparse(binding)
    named = {
        table
        for table in _DYNAMIC_PROPOSAL_TARGET_TABLES
        if _names_table(table).search(rendered_binding)
    }
    assert named == _DYNAMIC_PROPOSAL_TARGET_TABLES

    rendered_function = ast.unparse(function)
    assert "_mine(table, principal_id)" in rendered_function
    assert "identity == record_id" in rendered_function
    assert ".with_for_update(of=table)" in rendered_function


def test_every_corpus_coverage_statement_reaches_the_partition() -> None:
    """WP-23's corpus read, one mention of the partitioned table at a time.

    Claim 1 says `knowledge.py` uses `principal_scope` somewhere; this says every
    place in it that names a partitioned table reaches the partition. That is the
    claim the corpus capability's isolation rests on, and it is a stronger claim
    here than elsewhere in this module because `corpus_coverage` is the one read
    in the extraction plane with no enrollment identifier to be narrowed by: the
    authorization path confines every *other* read here to the caller's own
    enrollments before it runs, and confines this one to nothing at all, because
    its subject is every enrollment at once.

    **The unit is the reference and not the statement, and the difference is the
    whole of this rule's history.** As first written it inspected
    `ast.Expr | ast.Assign | ast.AnnAssign | ast.Return` — the four statement kinds the queries
    in this module happened to be written as — and a review planted three
    unpartitioned reads of `enrollments` in the shapes that list omits: an
    annotated assignment, a select over `enrollments.alias()`, and a `select`
    evaluated as a `for` loop's iterator. All three passed the whole of
    `tests/architecture`; the plain assignment planted as a control reddened. The
    sibling scan over `jobs.py`, in this same file, already included
    `ast.AnnAssign`, so the newer rule was strictly weaker than the older one it
    was copied from — which is the way this class of hole is actually born.

    Enumerating more node kinds would have closed those three plants and left the
    fourth open. Quantifying over the mentions of the table closes the class: a
    statement of any shape that reads `enrollments` has to name `enrollments`.

    The floor is what stops this passing over a module the walk failed to parse,
    and the control below is what stops it passing over a module that simply
    never names the partitioned table.
    """
    path = PACKAGE / "infrastructure" / "persistence" / "knowledge.py"
    partitioned = frozenset(_partitioned_tables())
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))

    checked, offending = unpartitioned_references(tree, partitioned)
    assert checked >= 12, (
        f"only {checked} mentions of a partitioned table were examined; the walk "
        "is not reaching the module's queries"
    )
    assert offending == [], (
        f"{offending} name a principal-partitioned table without reaching the "
        "partition through `principal_scope`. A corpus answer is bounded by the "
        "acting Principal and by nothing else, so a read here that lost its "
        "predicate would return another Principal's enrollments under this "
        "Principal's name"
    )
    in_strings = tables_named_in_strings(tree, _partitioned_tables())
    assert in_strings == [], (
        f"{in_strings} name a partitioned table inside a string this module "
        "executes. A table fetched by key or written into raw SQL has no `Name` "
        "node for the rule above to find, so the partition it carries — if any — "
        "would be unreadable to every scan in this file"
    )
    # The control, and it is what makes the count above a measurement: this
    # module really does read unpartitioned tables beside the partitioned one, so
    # "every read is scoped" is a claim about a module that queries more than
    # `enrollments` rather than one that barely queries it.
    for unpartitioned in ("enrollment_objects", "source_objects", "extractions"):
        assert unpartitioned not in partitioned, f"{unpartitioned} gained a partition column"
        assert f"{unpartitioned}.c." in source, f"{unpartitioned} is no longer read here"


def test_the_corpus_scan_reports_a_read_that_really_is_unscoped() -> None:
    """The control for the rule above, over the shapes that defeated its first draft.

    Three of these four were planted by an independent review and passed; the
    plain assignment is their control, which reddened. All four are here so that
    a future narrowing of the scan has to explain which of them it stopped
    catching.

    The four are *added* to the real module's source rather than written as a
    synthetic function, so the fixture the scan is measured against is the code
    it actually guards.
    """
    path = PACKAGE / "infrastructure" / "persistence" / "knowledge.py"
    partitioned = frozenset(_partitioned_tables())
    source = path.read_text(encoding="utf-8")
    anchor = "    validate_identifier(principal_id, IdKind.PRINCIPAL)\n"
    assert source.count(anchor) >= 1, "the function this control plants into has moved"

    plants = {
        "annotated assignment": (
            "    leaked: Select[tuple[str]] = select(enrollments.c.source_id)\n"
        ),
        "alias": (
            "    every_row = enrollments.alias()\n"
            "    leaked = connection.execute(select(every_row.c.source_id)).scalars().all()\n"
        ),
        "for iterator": (
            "    for _row in connection.execute(select(enrollments.c.enrollment_id)):\n"
            "        pass\n"
        ),
        "plain assignment": "    leaked = select(enrollments.c.source_id)\n",
        # Not one of the review's: a different spelling of the same read, found
        # by attacking the fix for the three above. One line renames the table
        # and every scan written around the word `enrollments` stops seeing it.
        "renamed import": (
            "    from my_pa.infrastructure.persistence.tables import enrollments as e\n"
            "    leaked = select(e.c.source_id)\n"
        ),
        # And through the declaration module rather than through a name bound
        # from it, which is the other way to touch the table without writing it
        # as a bare word.
        "attribute of the declaration module": (
            "    from my_pa.infrastructure.persistence import tables\n"
            "    leaked = select(tables.enrollments.c.source_id)\n"
        ),
    }
    for shape, planted in plants.items():
        tree = ast.parse(source.replace(anchor, anchor + planted, 1))
        _checked, offending = unpartitioned_references(tree, partitioned)
        assert offending, f"the scan did not report the {shape} plant"

    # And a criterion that filters nothing does not launder the read it sits
    # beside, which is the shape a text search for `partition_criterion(` would
    # have accepted.
    beside = "    leaked = connection.execute(select(enrollments.c.source_id), mine)\n"
    tree = ast.parse(
        source.replace(
            anchor, anchor + beside.replace("mine", "partition_criterion(enrollments, context)"), 1
        )
    )
    _checked, offending = unpartitioned_references(tree, partitioned)
    assert offending, "a criterion written outside a filtering call laundered the read"

    # And the exemption for a mention that *is* a guard call's table argument
    # does not extend to the read beside it. Both directions, because an
    # exemption nothing can be caught next to is an exemption that swallows the
    # rule: `mine = partition_criterion(enrollments, context)` alone is reached,
    # and the same line followed by an unscoped read is not.
    bound = "    mine = partition_criterion(enrollments, context)\n"
    _checked, exempt = unpartitioned_references(
        ast.parse(source.replace(anchor, anchor + bound, 1)), partitioned
    )
    assert exempt == [], "binding a criterion to a name is how `jobs.py` writes it"
    _checked, beside_it = unpartitioned_references(
        ast.parse(
            source.replace(
                anchor,
                anchor + bound + "    leaked = select(enrollments.c.source_id)\n",
                1,
            )
        ),
        partitioned,
    )
    assert beside_it, "a bound criterion laundered the unscoped read written beside it"

    # A table fetched by string key has no name node to find, and the string rule
    # is what catches it. Both directions are asserted, because a rule nothing
    # can trip is a rule that says nothing.
    by_key = '    leaked = select(METADATA.tables["enrollments"].c.source_id)\n'
    keyed = ast.parse(source.replace(anchor, anchor + by_key, 1))
    _checked, missed = unpartitioned_references(keyed, partitioned)
    assert missed == [], "the reference scan is claiming to follow a string key; it cannot"
    assert tables_named_in_strings(keyed, _partitioned_tables()), (
        "a table named only in a string reached neither rule"
    )

    # And it distinguishes: the real module reports nothing, or every assertion
    # above would be satisfied by a scan that reports everything.
    parsed = ast.parse(source)
    _checked, clean = unpartitioned_references(parsed, partitioned)
    assert clean == []
    assert tables_named_in_strings(parsed, _partitioned_tables()) == []


def test_the_corpus_scan_reads_each_spelling_of_the_table_it_guards() -> None:
    """`table_reference` finds the table however the module happens to name it.

    A renamed import and an attribute read through the declaration module are the
    two ways to touch `enrollments` without writing the bare word, and a scan
    that read only the bare word would be a scan against one spelling.
    """
    partitioned = frozenset(_partitioned_tables())
    assert "enrollments" in partitioned, "the table this control is written around is gone"
    for source, expected in (
        ("enrollments", "enrollments"),
        ("tables.enrollments", "tables.enrollments"),
        ("declarations.enrollments.c.source_id", "declarations.enrollments"),
    ):
        found = [
            table_reference(node, partitioned)
            for node in ast.walk(ast.parse(source, mode="eval"))
            if table_reference(node, partitioned) is not None
        ]
        assert found == [expected], source

    # And it distinguishes: an unpartitioned table and a column that merely
    # shares a name are not references to a partitioned table.
    for ignored in ("extractions.c.enrollment_id", "row.enrollment_id", "source_objects.c.kind"):
        assert [
            node
            for node in ast.walk(ast.parse(ignored, mode="eval"))
            if table_reference(node, partitioned) is not None
        ] == [], ignored

    # A rename on import is a spelling, not an escape.
    renamed = ast.parse("from x.tables import enrollments as e\nselect(e.c.source_id)\n")
    assert local_names_for(renamed, partitioned) == partitioned | {"e"}
    assert "e" not in local_names_for(
        ast.parse("from x.tables import extractions as e"), partitioned
    )


def test_the_vocabularies_the_corpus_scan_uses_are_closed_at_the_sizes_they_declare() -> None:
    """A vocabulary with no floor passes when it is emptied.

    Exact equalities: emptying `_FILTERING_CALLS` would make every criterion
    invisible and every read offending, which is safe, but emptying
    `_CHAIN_LINKS` would shrink every expression to the bare name and emptying
    `_GUARD_TABLE_ARGUMENT` would raise rather than pass — so the sizes are
    pinned and growing one is a decision recorded here.
    """
    assert len(_CHAIN_LINKS) == 10
    assert len(_FILTERING_CALLS) == 3
    assert len(_GUARD_TABLE_ARGUMENT) == 2
    assert set(_GUARD_TABLE_ARGUMENT) <= GUARD_CALLS


#: The names `jobs.py` reaches a partitioned table through. It never names a
#: declaration: every statement is built against `plane.table`, so a scan that
#: looked for `jobs.c` — the way the relationship scan looks for its
#: declarations — would examine nothing and report zero offenders.
_PLANE_TABLES: Final = ("plane.table", "plane.owner_table")

#: What makes a statement a query rather than a fragment. `_abandoned`'s `and_`,
#: `release_job`'s `exhausted`, and `job_for`'s `reported` are predicate and
#: value pieces that the statements below compose; each is checked where it is
#: used, and counting them separately would ask a `case()` expression to carry a
#: partition it has nowhere to put.
_QUERY_MARKERS: Final = ("connection.execute(", "select(", ".update()", ".insert()")


def _named_assignments(function: ast.FunctionDef) -> tuple[tuple[str, ast.expr], ...]:
    bindings: list[tuple[str, ast.expr]] = []
    for node in ast.walk(function):
        if isinstance(node, ast.Assign):
            bindings.extend(
                (target.id, node.value) for target in node.targets if isinstance(target, ast.Name)
            )
        elif (
            isinstance(node, ast.AnnAssign)
            and node.value is not None
            and isinstance(node.target, ast.Name)
        ):
            bindings.append((node.target.id, node.value))
    return tuple(bindings)


def _to_a_fixed_point(
    bindings: tuple[tuple[str, ast.expr], ...], seed: frozenset[str], qualifies: object
) -> frozenset[str]:
    names = set(seed)
    changed = True
    while changed:
        changed = False
        for name, value in bindings:
            if name in names:
                continue
            if qualifies(value, frozenset(names)):  # type: ignore[operator]
                names.add(name)
                changed = True
    return frozenset(names)


def _plane_table_aliases(function: ast.FunctionDef) -> frozenset[str]:
    """Local names bound to a job plane's table — `table = plane.table`, and so on."""

    def qualifies(value: ast.expr, known: frozenset[str]) -> bool:
        rendered = ast.unparse(value)
        return rendered in _PLANE_TABLES or rendered in known

    return _to_a_fixed_point(_named_assignments(function), frozenset(), qualifies)


def _partition_predicate_names(function: ast.FunctionDef) -> frozenset[str]:
    """Local names holding a predicate or a value set the guard built.

    `claim_job` binds `mine = partition_criterion(...)` once and uses it in two
    statements, which is the right way to write it and would otherwise look to a
    text scan like two statements with no guard in them.

    Bound from a *direct* guard call, or from such a name alone. Not from
    anything that merely mentions one: `row = connection.execute(statement)`
    would then be "guarded" because `statement` was, and the rule would launder
    every following statement in the function.
    """

    def qualifies(value: ast.expr, known: frozenset[str]) -> bool:
        rendered = ast.unparse(value)
        return any(f"{call}(" in rendered for call in GUARD_CALLS) or rendered in known

    return _to_a_fixed_point(_named_assignments(function), frozenset(), qualifies)


def unpartitioned_job_statements() -> dict[str, int]:
    """`jobs.py`'s query statements that do not reach the partition, by function.

    Public, because a control below runs it against a `jobs.py` whose partition
    predicates have been read out of the file, so the small number it reports for
    the real module is a measurement rather than a scan that matched nothing.
    """
    path = PACKAGE / "infrastructure" / "persistence" / "jobs.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    return _unpartitioned_statements_in(tree)


def _unpartitioned_statements_in(tree: ast.Module) -> dict[str, int]:
    offending: dict[str, int] = {}
    for function in ast.walk(tree):
        if not isinstance(function, ast.FunctionDef):
            continue
        aliases = _plane_table_aliases(function)
        predicates = _partition_predicate_names(function)
        for statement in ast.walk(function):
            if not isinstance(statement, ast.Expr | ast.Assign | ast.AnnAssign | ast.Return):
                continue
            rendered = ast.unparse(statement)
            if not any(marker in rendered for marker in _QUERY_MARKERS):
                continue
            used = {node.id for node in ast.walk(statement) if isinstance(node, ast.Name)}
            chains = {
                ast.unparse(node) for node in ast.walk(statement) if isinstance(node, ast.Attribute)
            }
            if not (used & aliases) and not (chains & set(_PLANE_TABLES)):
                continue
            reaches = any(f"{call}(" in rendered for call in GUARD_CALLS) or bool(used & predicates)
            if not reaches:
                offending[function.name] = offending.get(function.name, 0) + 1
    return offending


def test_every_job_statement_reaches_the_partition_or_is_registered() -> None:
    """C-3: the job plane, statement by statement rather than module by module.

    `jobs.py` was "reached through the guard" because two of its nine functions
    call `principal_scope`. That is how `job_for` and `job_state` came to read
    the whole table with only an operation id and be visible to neither this
    module's guarded set nor its `QUARANTINED` registry — a module-level
    accounting cannot see inside a module it has already accounted for.

    Exact equality against `UNPARTITIONED_JOB_STATEMENTS`, with counts, so a new
    unpartitioned statement reddens whether it is written in a new function or
    beside one that is already registered.
    """
    measured = unpartitioned_job_statements()
    registered = {name: count for name, (count, _) in UNPARTITIONED_JOB_STATEMENTS.items()}
    assert measured == registered, (
        f"the unpartitioned statements in `jobs.py` are now {measured} and the "
        f"registry says {registered}. Scope the statement through "
        "`principal_scope` — a required `principal_id` and a "
        "`partition_criterion`, the way `claim_job` and `job_for` take it — or "
        "register the function here with what holds the partition instead"
    )


def test_the_job_statement_scan_reports_a_statement_that_really_is_unscoped() -> None:
    """The control for C-3, on the exact regression the guard was blind to.

    `job_for` reading the plane with only an operation id is the defect this
    scan exists to catch, and it is reconstructed here by deleting the partition
    predicate from a parsed copy of the real module rather than by writing a
    synthetic function that resembles one.
    """
    path = PACKAGE / "infrastructure" / "persistence" / "jobs.py"
    source = path.read_text(encoding="utf-8")
    assert "partition_criterion(table, capture_context(principal_id))," in source, (
        "`job_for` no longer states its partition the way this control removes it"
    )
    unscoped = ast.parse(
        source.replace("partition_criterion(table, capture_context(principal_id)),", "")
    )
    measured = _unpartitioned_statements_in(unscoped)
    assert measured.get("job_for") == 1, (
        "the scan did not report `job_for` once its partition predicate was "
        f"removed; it reported {measured}, so the small number it reports for the "
        "real module means nothing"
    )

    # And the scan is looking at the real module's queries rather than at a
    # handful of them: the guarded statements outnumber the registered residual.
    guarded = len(
        [
            name
            for name in ("enqueue_job", "reap_abandoned_jobs", "claim_job", "job_for")
            if name not in unpartitioned_job_statements()
        ]
    )
    assert guarded == 4


def _unguarded_constraint_owner_queries(tree: ast.Module) -> tuple[int, list[int]]:
    """Check every statement dispatched by the constraint owner source adapter."""
    aliases = {
        "message": "messages",
        "messages": "messages",
        "constraint": "constraints",
        "constraints": "constraints",
    }
    checked = 0
    unguarded = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"execute", "scalar", "scalars"}
            and node.args
        ):
            continue
        checked += 1
        statement = node.args[0]
        required = {
            aliases[part.id]
            for part in ast.walk(statement)
            if isinstance(part, ast.Name) and part.id in aliases
        }
        if not required or not required <= _tables_the_guard_reaches(statement):
            unguarded.append(node.lineno)
    return checked, unguarded


def test_each_constraint_owner_query_reaches_the_authenticated_partition() -> None:
    source = (PACKAGE / "bootstrap" / "constraint_local_model.py").read_text("utf-8")
    assert _unguarded_constraint_owner_queries(ast.parse(source)) == (3, [])

    # Removing the constraint predicate must be detected even though the other
    # two statements in the same function still use the principal guard.
    unsafe = source.replace("partition_criterion(constraints, context),", "", 1)
    checked, unguarded = _unguarded_constraint_owner_queries(ast.parse(unsafe))
    assert checked == 3 and len(unguarded) == 1


def test_every_guarded_module_is_checked_per_statement_or_registered_as_not() -> None:
    """The other half of C-3: which guarded modules got the stronger check.

    Exact set equality against `REACHED_THROUGH_THE_GUARD`, so a module joining
    the guarded set has to be classified rather than inheriting the weaker
    per-module claim silently — which is the exact way `jobs.py` came to hold two
    unpartitioned reads that nothing in this file could see.
    """
    classified = STATEMENT_LEVEL | set(PER_MODULE_ONLY)
    assert classified == REACHED_THROUGH_THE_GUARD, (
        f"{sorted(classified ^ REACHED_THROUGH_THE_GUARD)} are guarded but not "
        "classified, or classified but not guarded. Say whether every statement "
        "in the module reaches the partition (STATEMENT_LEVEL) or only the module "
        "as a whole does (PER_MODULE_ONLY), with the reason"
    )
    overlap = sorted(STATEMENT_LEVEL & set(PER_MODULE_ONLY))
    assert overlap == [], f"{overlap} are both statement-level and per-module; one is wrong"

    # Each statement-level module has a test above that actually does it, and
    # the two are named here so removing one of those tests without removing the
    # claim reddens.
    assert (
        frozenset(
            {
                "bootstrap/constraint_local_model.py",
                "infrastructure/persistence/jobs.py",
                "infrastructure/persistence/knowledge.py",
                "infrastructure/persistence/managed_documents.py",
                "infrastructure/persistence/relationships.py",
                "infrastructure/persistence/reveal.py",
                "infrastructure/persistence/entity.py",
                # The same plane's governed write path (`WP-RI-A-02`), separated from the
                # module above because a guarded write is a transaction rather than a
                # statement. Every statement it builds over an entity table goes through
                # `partition_criterion` or `principal_bound_values`, and both are
                # registered statement-level below alongside `entity.py`'s. The one
                # statement that does not is the evidence read, which reaches
                # `capture_spans` -- a table with no principal partition at all -- and
                # proves ownership by joining to `captures.owner_principal_id`. That
                # comparison is registered in `HAND_WRITTEN_COMPARISONS`.
                "infrastructure/persistence/entity_authoring.py",
                # `WP-RI-B-05`'s producer insert, held by
                # `test_every_memory_proposal_statement_reaches_the_partition`.
                "infrastructure/persistence/relationship_memory_proposals.py",
            }
        )
        == STATEMENT_LEVEL
    ), (
        "a module was added to STATEMENT_LEVEL without a statement-level test; "
        "`test_every_relationship_statement_reaches_the_partition`, "
        "`test_every_job_statement_reaches_the_partition_or_is_registered`, "
        "`test_every_reveal_statement_reaches_the_partition`, "
        "`test_every_corpus_coverage_statement_reaches_the_partition`, "
        "`test_every_managed_document_statement_reaches_the_partition_or_is_registered` "
        "`test_every_entity_statement_reaches_the_partition` and "
        "`test_every_memory_proposal_statement_reaches_the_partition` are the seven "
        "that exist"
    )


#: Statements in `managed_documents.py` that name a partitioned managed table
#: *without* reaching the partition, as `function -> (statement count, reason)`.
#:
#: Exact, and counted, in the shape `UNPARTITIONED_JOB_STATEMENTS` uses, so a
#: second unpartitioned statement inside an already registered function reddens
#: as loudly as a new function does. One entry, and it is a residual with a reason
#: rather than a hole: WP-27's reconciliation asks the *reverse* question — which
#: stored objects belong to no row at all — and a partitioned answer to that
#: question reports every other Principal's objects as orphans, which is how a
#: reclamation deletes live data.
_UNPARTITIONED_MANAGED_STATEMENTS: Final[dict[str, tuple[int, str]]] = {
    "all_managed_version_identifiers": (
        1,
        "reads every managed version identifier across Principals, for the "
        "orphan sweep. It returns opaque identifiers and nothing else — no "
        "title, no digest, no owner, no content — and its one caller is the "
        "operator reconciliation path, never a request.",
    ),
}


#: Statements in `managed_documents.py` that name a partitioned managed table
#: and are **not** queries: each is a fragment its own function composes into a
#: `principal_scoped` statement, in the shape `_REVEAL_FRAGMENTS` records for the
#: evidence traversal. Neither entry is a hole, and the test below asserts the
#: composition rather than accepting the claim.
_MANAGED_FRAGMENTS: Final[dict[str, tuple[int, str]]] = {
    "managed_version": (
        2,
        "the two refinements — the head's `ORDER BY … LIMIT 1` and the named "
        "version's predicate — applied to the statement `principal_scoped` "
        "returned three lines above, in the same function.",
    ),
    "managed_document_page": (
        1,
        "the `max(version_number)` column expression, selected inside the scoped "
        "statement in the same function. A column expression is not a query.",
    ),
}


def test_every_managed_document_statement_reaches_the_partition_or_is_registered() -> None:
    """WP-27's write plane, statement by statement.

    The claim this plane's isolation actually rests on. It is the first plane in
    the product whose rows name bytes on a filesystem, so a statement that read
    or wrote across the partition would hand one Principal another's document —
    and claim 1 above would have been satisfied by any single statement in the
    module calling the guard.

    A statement is one `Expr`/`Assign`/`Return` inside a function that renders a
    partitioned managed table. It must name `principal_scoped(`,
    `principal_bound_values(` or `partition_criterion(` — or its function must be
    registered above with a reason and an exact count.
    """
    path = PACKAGE / "infrastructure" / "persistence" / "managed_documents.py"
    managed = {
        name
        for name, table in vars(declarations).items()
        if isinstance(table, Table) and str(table.name).startswith("managed_document")
    }
    assert len(managed) == 5, f"the managed plane declares {len(managed)} tables, not five"

    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    checked = 0
    offending: list[str] = []
    unpartitioned: dict[str, int] = {}
    fragments: dict[str, int] = {}
    for function in ast.walk(tree):
        if not isinstance(function, ast.FunctionDef):
            continue
        for statement in ast.walk(function):
            if not isinstance(statement, ast.Expr | ast.Assign | ast.AnnAssign | ast.Return):
                continue
            rendered = ast.unparse(statement)
            if not any(f"{table}.c" in rendered or f"({table}," in rendered for table in managed):
                continue
            checked += 1
            if any(
                call in rendered
                for call in ("principal_scoped(", "principal_bound_values(", "partition_criterion(")
            ):
                continue
            if function.name in _UNPARTITIONED_MANAGED_STATEMENTS:
                unpartitioned[function.name] = unpartitioned.get(function.name, 0) + 1
                continue
            if function.name in _MANAGED_FRAGMENTS:
                fragments[function.name] = fragments.get(function.name, 0) + 1
                continue
            offending.append(f"{function.name}:{statement.lineno}")

    # A fragment is excused only because its own function composes it into a
    # scoped statement. Asserted rather than accepted: without this, registering
    # a function here would excuse every statement in it.
    for name in _MANAGED_FRAGMENTS:
        owner = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == name
        )
        assert "principal_scoped(" in ast.unparse(owner), (
            f"{name} is registered as building fragments, but composes none of "
            "them into a `principal_scoped` statement"
        )

    assert checked >= 12, (
        f"only {checked} managed-document statements were examined; the walk is "
        "not reaching the module's queries"
    )
    assert offending == [], (
        f"{offending} build a statement over a principal-partitioned managed "
        "table without reaching the partition through `principal_scope`. Every "
        "read goes through `principal_scoped`; every insert goes through "
        "`principal_bound_values`"
    )
    assert fragments == {name: count for name, (count, _reason) in _MANAGED_FRAGMENTS.items()}, (
        f"the composed managed fragments are now {fragments}. Each entry is a "
        "statement that only becomes a query inside a `principal_scoped` call in "
        "the same function; the counts are exact so a fourth cannot appear inside "
        "an already registered function"
    )
    assert unpartitioned == {
        name: count for name, (count, _reason) in _UNPARTITIONED_MANAGED_STATEMENTS.items()
    }, (
        f"the unpartitioned managed statements are now {unpartitioned}. Each one "
        "is a place a Principal boundary is not enforced by the guard; the "
        "registry above is exact so a second one cannot appear inside an already "
        "registered function"
    )
