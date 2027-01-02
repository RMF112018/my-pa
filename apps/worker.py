"""Composition root for the worker process.

    .venv/bin/python apps/worker.py run
    .venv/bin/python apps/worker.py run --once
    .venv/bin/python apps/worker.py run --plane capture
    .venv/bin/python apps/worker.py run --plane reenrichment
    .venv/bin/python apps/worker.py run --plane schedule
    .venv/bin/python apps/worker.py run --plane cycles
    .venv/bin/python apps/worker.py run --plane publications
    .venv/bin/python apps/worker.py run --max-iterations 20 --lease-seconds 60

This is the only place in the worker that chooses an implementation
(`module-boundaries.md` section 5.10): it loads validated configuration, builds
the engine, installs the signal handlers, and hands
`infrastructure.jobs.worker.run_worker` an owner and a handler. The loop itself
knows nothing about settings, signals, or standard output.

Argparse, like every other operational script here. The target is explicit —
`MY_PA_DATABASE_URL` is required and has no default (`P00-OD-008`) — and the
output is counts and states, never a row value.

**Shutdown.** `SIGINT` and `SIGTERM` set one event. The loop finishes the job it
holds and then stops, so no lease is abandoned and nothing is left `running` for
another worker to wait out; a second signal is left to Python's default handling,
because an operator asking twice is asking for the process to go now and this
script should not be the thing that refuses.

**What this worker executes, and on which plane.** One process serves one plane,
named by `--plane`; `_PLANES` is the closed set of names and is what `--plane`'s
`choices` are derived from, so a plane cannot exist that the flag will not
accept.

* `enrollment` (the default) runs `infrastructure.jobs.extraction.extract_enrollment`.
  One claimed job is one enrollment's outstanding objects: for each, the provider
  its source is configured with is asked to describe and read it,
  `domain.extraction.text` decides what came back, and the outcome is stored.
  Work commits per object, so a worker that is killed or loses its lease part-way
  leaves the objects it had already recorded and the next attempt starts from the
  ones that have no outcome yet.
* `capture` runs `infrastructure.jobs.capture_pipeline.process_capture_version`.
  One claimed job is one stored capture version, and the nine stages run over it
  in their own transactions — validate, normalize, detect language, segment,
  match deterministically, normalize moments, confirm the text is searchable,
  derive work-object proposals, and persist them with the spans they cite. **It
  reads no source, opens no socket, and calls no model.** Everything it works
  from is text already in the database, which is why WP-7 needed no new
  configuration and no new credential.
* `reenrichment` runs `infrastructure.jobs.reenrichment.run_reenrichment_worker`
  (`WP-03` / `RI-P3-BLK-001`). One claimed item is one durable Relationship
  Intelligence invalidation: the binding's exact subject, input, producer and
  policy versions are re-read and locked, and the item is applied only if none
  of them has moved since it was registered. What it applies is a deterministic
  re-resolution of mention/identity linkage against the corrected identity
  graph. **It reads no source, opens no socket and calls no model either**, and
  it settles `partial` rather than `succeeded` whenever it left something
  undone. Before this plane existed the claim-and-settle primitive had no caller
  anywhere in the repository and no durable work was ever executed.
* `schedule` runs `infrastructure.jobs.schedule.process_schedule_publication`
  (CPM Workbench S5b-2, worker and capabilities contract sections 3.2-3.4). One
  claimed job is one admitted schedule publication: the pinned source version is
  read through its provider, and the PDF is parsed **only** by the isolated,
  rlimit-bounded child process (`infrastructure.jobs.schedule_parser_child`) --
  this process never loads PDFium. Rows, issues, canonicalization and
  finalization are written in short lease-checked transactions within a 240 s
  budget. The plane is refused (exit 2, before an engine is built) unless
  `MY_PA_SCHEDULE_ENABLED` is on, and with a `--lease-seconds` below 300, which
  is the budget plus the parse reserve. Schedule Scenarios S6-3: the job handler
  is bound with `scenario_plane_effective` -- both `MY_PA_SCHEDULE_ENABLED` and
  `MY_PA_SCHEDULE_SCENARIOS_ENABLED` on -- so the intake series-match hook admits
  a decided match only while the plane is effective. Generic PDF extraction on the
  `enrollment` plane stays `unsupported`.

* `cycles` runs the cycles-plane steps (`infrastructure.jobs.cycle_scheduler`,
  ADR-010 amendment of 2026-11-20; communications contract section 19). It
  claims no job: it polls the clock and runs each step that is due, each under
  its own session advisory lock, so two `cycles` processes never run the same
  step together and a busy step never holds up the other. Its steps, each with
  its own switch:

  - the daily Morning Intelligence cycle (`MY_PA_CYCLE_SCHEDULER_ENABLED`):
    once per local date in `MY_PA_CYCLE_SCHEDULER_TIMEZONE` (at local
    midnight, or at once on start) it closes the operator Principal's stale
    open cycles and begins the date's cycle through `ApplicationService.invoke`
    (`application.daily_cycle`);
  - the communications ingestion poll (`MY_PA_COMMUNICATIONS_INGEST_ENABLED`):
    every `MY_PA_COMMUNICATIONS_INGEST_POLL_SECONDS` (default 900, and at once
    on start) one stability-gated `IngestionLifecycle.poll_enabled` over every
    enabled ingest source of the operator Principal. The lifecycle is built
    once and lives as long as the process, so its in-process stability memory
    (two consecutive polls with the same size and version token) survives
    between polls. After each poll the staged `meeting_sync_v1` publications
    are applied (`MeetingSyncApplier.apply_pending`, WP3b-S3) under the same
    step lock, once the reconciliation latch exists, with a second
    counts-only line (`meeting_sync.apply`), and then the bounded mail status
    sweep (`CommunicationsRestatus.sweep`, WP-MS2: at most 2,000 stale status
    keys) with a third (`comms_status.sweep`). The workspace stores are composed from
    `MY_PA_FILES_WORKSPACES` at start; a misconfigured root refuses the plane
    (exit 2, `plane cycles workspace_misconfigured`);
  - the project-reports ingestion poll (`MY_PA_PROJECT_REPORTS_INGEST_ENABLED`,
    WP3P ruling D5): every `MY_PA_PROJECT_REPORTS_INGEST_POLL_SECONDS`
    (default 900, and at once on start), under its own lock
    (`PROJECT_REPORTS_POLL_LOCK_KEY`, the one `bindings apply` takes), one
    stability-gated poll of every enabled project-report source over the
    project-reports lifecycle (`bootstrap.project_reports`), then the bounded
    re-derivation sweep (ruling D9), with two counts-only lines
    (`project_reports_ingest.run`, `project_reports.rederive`). Its workspace
    stores are composed eagerly, as for the communications poll;
  - the vector index step (`MY_PA_LOCAL_MODEL_ENABLED`, WP-LMR-1): every
    `MY_PA_LOCAL_MODEL_INDEX_INTERVAL_SECONDS` (default 900, and at once on
    start), under its own lock (`VECTOR_INDEX_LOCK_KEY`), one bounded pass of
    `application.embedding_sweep.IndexSweep` against the owner's local model at
    `MY_PA_LOCAL_MODEL_URL`, with one counts-only line (`vector_index.sweep`).
    The model asleep or unreachable is a counted skip; the step never fails.
    With `MY_PA_CONSTRAINT_SEMANTIC_SIGNALS_ENABLED` (WP-LMR-3) each index pass
    is followed by one bounded semantic constraint signals pass
    (`application.constraint_semantic_signals`, one `constraint_signals.semantic`
    line), which never fails the step either. With `MY_PA_STANDUP_SIGNALS_ENABLED`
    (WP-SUS-2) one bounded standup signal pass follows
    (`application.standup_signals`, one `standup_signals.run` line), likewise.
    With the switch off and `MY_PA_LOCAL_MODEL_INDEX_CAPTURES` off, the same
    interval and lock run a model-free purge of the owner-gated kinds' rows
    instead (`vector_index.purge`), whenever the plane runs for another switch;
  - the prep extraction step (`MY_PA_PREP_EXTRACTION_ENABLED` with
    `MY_PA_LOCAL_MODEL_ENABLED`, PREPLOOP WP3): every
    `MY_PA_PREP_EXTRACTION_INTERVAL_SECONDS` (default 900, and at once on
    start), under its own lock (`PREP_EXTRACTION_LOCK_KEY`), one bounded pass of
    `application.prep_extraction.PrepExtractionSweep`: the local judge extracts
    the open items of upcoming Meetings' prior occurrences into
    `prep_extractions`, with one counts-only line (`prep_extraction.sweep`). The
    model asleep is a counted skip; the step never fails;
  - the prep grading step (`MY_PA_PREP_GRADING_ENABLED` with
    `MY_PA_LOCAL_MODEL_ENABLED`, PREPLOOP WP4): every
    `MY_PA_PREP_GRADING_INTERVAL_SECONDS` (default 1,800, and at once on start),
    under its own lock (`PREP_GRADING_LOCK_KEY`), one bounded pass of
    `application.prep_grading.PrepGradingSweep`: the local judge grades
    record-ready prep runs against their transcripts into `prep_grades`, with
    one counts-only line (`prep_grading.sweep`). The model asleep is a counted
    skip; the step never fails;
  - the prep lessons step (`MY_PA_PREP_LESSONS_ENABLED` with
    `MY_PA_LOCAL_MODEL_ENABLED`, PREPLOOP WP5): every
    `MY_PA_PREP_LESSONS_INTERVAL_SECONDS` (default 1,800, and at once on start),
    under its own lock (`PREP_LESSONS_LOCK_KEY`), one bounded pass of
    `application.prep_lessons.PrepLessonsSweep`: gap search of settled runs
    (embeds within its own slice and the off-hours window) into
    `prep_gap_searches`, then lesson derivation, promotion, expiry, the cap
    and auto-revert, with one counts-only line (`prep_lessons.sweep`). The
    model asleep leaves runs unsearched; the step never fails;
  - the meeting notebook step (`MY_PA_MEETING_NOTEBOOKS_ENABLED`, WP-RMNB):
    every tick (`DEFAULT_CYCLE_POLL_SECONDS`), under its own lock
    (`MEETING_NOTEBOOKS_LOCK_KEY`, the one `notebooks deliver` takes), it
    builds the notebook of each Meeting starting within
    `MY_PA_MEETING_NOTEBOOKS_LEAD_MINUTES`, copies it to the files workspace
    and uploads it through rmapi (`application.meeting_notebook_delivery`),
    with one counts-only `meeting_notebooks.run` line when anything was due.
    Its stores are composed eagerly; missing DejaVu fonts or a misconfigured
    notebook workspace disable this step only, with one
    `meeting_notebooks.disabled` line (reason `fonts_missing` or
    `workspace_misconfigured`), and the rest of the plane runs;
  - the notebook reads step (`MY_PA_NOTEBOOK_READS_ENABLED`, WP-RMNT-1, and for the daily
    report's notebooks `MY_PA_REPORT_NOTEBOOK_READS_ENABLED`): every
    `MY_PA_NOTEBOOK_READS_INTERVAL_SECONDS` (default 3600, and at once on
    start), under the notebook lock (`MEETING_NOTEBOOKS_LOCK_KEY`), within
    `MY_PA_NOTEBOOK_READS_RUN_BUDGET_S`, it pulls the delivered notebooks of
    Meetings that ended 15 minutes to 7 days ago and stores a `pending` read
    for each new ink set (`application.meeting_notebook_reads`), with one
    counts-only `notebook_reads.run` line; a misconfigured workspace disables
    this step only (`notebook_reads.disabled`);
  - the notebook write steps (WP-RMNT-2): `notebook_append`
    (`MY_PA_NOTEBOOK_APPEND_ENABLED`) puts each `transcribed` read's
    transcription at the end of its notebook, and `notebook_summary`
    (`MY_PA_NOTEBOOK_SUMMARY_INSERT_ENABLED`) puts each delivered notebook's
    own Plaud summary in front (`application.meeting_notebook_writes`); each
    every `MY_PA_NOTEBOOK_WRITES_INTERVAL_SECONDS` (default 3600) under the
    notebook lock, within `MY_PA_NOTEBOOK_WRITES_RUN_BUDGET_S`, with one
    counts-only `notebook_append.run` / `notebook_summary.run` line; missing
    fonts or a misconfigured workspace disable these steps only
    (`notebook_writes.disabled`);
  - the standup snapshot step (`MY_PA_STANDUP_SNAPSHOTS_ENABLED`, WP-SUS-1):
    every `MY_PA_STANDUP_SNAPSHOTS_INTERVAL_SECONDS` (default 900, and at once
    on start), under its own lock (`STANDUP_SNAPSHOTS_LOCK_KEY`, the one
    `standup_snapshots run` takes), one bounded pass that ingests each new
    standup tracking list export found in the files workspace's meeting folders
    as an immutable snapshot (`application.standup_snapshots`), with one
    counts-only `standup_snapshots.run` line. A misconfigured workspace disables
    this step only (`standup_snapshots.disabled`, `workspace_misconfigured`);
  - the transcript publication retry step (`MY_PA_TRANSCRIPT_RETRY_ENABLED`,
    FFX; no model): every `MY_PA_TRANSCRIPT_RETRY_INTERVAL_SECONDS` (default
    900, and at once on start), under its own lock (`TRANSCRIPT_RETRY_LOCK_KEY`),
    one bounded pass over the Meetings folders dated within
    `MY_PA_TRANSCRIPT_RETRY_LOOKBACK_DAYS` that attaches each complete, not yet
    attached transcript through `meetings.transcript.attach` with the one-time
    backfill's planner (`application.meeting_transcript_retry`), with one
    counts-only `transcript_retry.run` line. A misconfigured transcripts
    workspace disables this step only (`transcript_retry.disabled`,
    `workspace_misconfigured`);
  - the entity link step (`MY_PA_ENTITY_LINKS_ENABLED`, WP-ELR-1; no local model
    needed): every `MY_PA_ENTITY_LINKS_INTERVAL_SECONDS` (default 900, and at
    once on start), under its own lock (`ENTITY_LINKS_LOCK_KEY`, the one
    `entity_links run` takes), one bounded, model-free pass that resolves which
    entities each indexed source mentions by exact rules and replaces its rows
    in `source_entity_links` (`application.entity_links`), with one counts-only
    `entity_links.run` line. It never fails the step.
  - the mail project link step (`MY_PA_MAIL_PROJECT_LINKS_ENABLED`, WP-MPL; no
    model): every `MY_PA_MAIL_PROJECT_LINKS_INTERVAL_SECONDS` (default 3600, and
    at once on start), under its own lock (`MAIL_PROJECT_LINKS_LOCK_KEY`, the one
    `mail_project_links run` takes), one pass of at most
    `MY_PA_MAIL_PROJECT_LINKS_MAX_PER_PASS` messages (default 5000; one
    transaction per key range, resuming from the stored cursor; a failing range
    is skipped, never blocking the rest) that derives
    which Projects each mail message belongs to by deterministic rules, replaces
    the difference in `communication_project_links` and sets the mail chunks'
    `project_id` in place (`application.mail_project_links`), with one counts-only
    `mail_project_links.run` line (plus stage and error class on a failure). It
    never fails the step.
  - the report-only prep dispatch step (`MY_PA_PREP_DISPATCH_REPORT_ENABLED`,
    MPI-DDEP D2; no model): every `MY_PA_PREP_DISPATCH_REPORT_INTERVAL_SECONDS`
    (default 900, and at once on start), under its own lock
    (`PREP_DISPATCH_REPORT_LOCK_KEY`), one read of the native Meetings that keeps
    `prep_dispatch_jobs` in step and logs one counts-only `prep_dispatch_report.run`
    line. It offers, wakes and writes no prep, and cannot. It never fails the step.
  - the prep dispatcher and the immutable notebooks (`MY_PA_PREP_DISPATCH_ENABLED`,
    `MY_PA_NOTEBOOK_EDITIONS_ENABLED`, MPI-DDEP; both off by default): up to three steps
    every `MY_PA_PREP_DISPATCH_INTERVAL_SECONDS`, for the series that
    `MY_PA_PREP_ENROLLED_SERIES_IDS` names and for no other. With the first switch off
    nothing of it is composed. No model. With `MY_PA_PREP_WAKE_ENABLED` (off by default)
    each offered job sends one wake email from a thread beside the plane; see
    `bootstrap.prep_notebooks`.
  - the Project Document Intelligence admission step
    (`MY_PA_PDI_ADMISSION_ENABLED`, WP-PDI-1; no model): every
    `MY_PA_PDI_ADMISSION_POLL_SECONDS` (default 900, and at once on start),
    under its own lock (`PDI_ADMISSION_LOCK_KEY`, the one `project_documents
    run` takes), one bounded pass over each enabled registration's INDEX and
    ENRICHMENT current pointers in the files workspace that validates and
    admits new generations (`application.project_documents`), with one
    counts-only `pdi_admission.run` line. A misconfigured workspace disables
    this step only (`pdi_admission.disabled`, `workspace_misconfigured`).
  - the Project Document Intelligence mirror reconciliation step
    (`MY_PA_PDI_MIRROR_RECONCILE_ENABLED`, WP-PDI-9; no model): every
    `MY_PA_PDI_MIRROR_RECONCILE_SECONDS` (default 900, and at once on start),
    under its own lock (`PDI_MIRROR_LOCK_KEY`, the one `project_document_mirror
    reconcile` takes), one pass bounded by files, bytes and wall clock over each
    enabled NAS mirror root: sync receipt, listing, hashing of settled files and
    source-to-mirror bindings (`application.project_document_mirror`), with one
    counts-only `pdi_mirror.run` line. It reads the workspace only. A
    misconfigured workspace disables this step only (`pdi_mirror.disabled`,
    `workspace_misconfigured`).
  - the Project Document Intelligence extraction step
    (`MY_PA_PDI_EXTRACTION_ENABLED`, WP-PDI-10; no model): every
    `MY_PA_PDI_EXTRACTION_SECONDS` (default 900, and at once on start), under
    its own lock (`PDI_EXTRACTION_LOCK_KEY`, the one `project_document_extraction
    run-once` takes), one pass bounded by files, bytes, pages, OCR pages and wall
    clock that extracts stably hashed mirror files into privately staged
    passages (`application.project_document_extraction`), with one counts-only
    `pdi_extraction.run` line. It reads the workspace only. A misconfigured
    workspace disables this step only (`pdi_extraction.disabled`,
    `workspace_misconfigured`).
  - the Project Document Intelligence classification step
    (`MY_PA_PDI_CLASSIFICATION_ENABLED`, WP-PDI-11): every
    `MY_PA_PDI_CLASSIFICATION_SECONDS` (default 900, and at once on start), under
    its own lock (`PDI_CLASSIFICATION_LOCK_KEY`, the one
    `project_document_classification run-once` takes), one pass bounded by
    documents and wall clock that classifies staged documents into native
    version-bound records (`application.project_document_classification`), with
    one counts-only `pdi_classification.run` line. Deterministic rules need no
    model; the bounded local-model stage runs only under
    `MY_PA_PDI_CLASSIFICATION_MODEL_ENABLED` (which requires
    `MY_PA_LOCAL_MODEL_ENABLED`). It reads no file and never writes a legacy
    ENRICHMENT row.
  - the Project Document Intelligence enrichment step
    (`MY_PA_PDI_ENRICHMENT_ENABLED`, EIX-1, which requires
    `MY_PA_LOCAL_MODEL_ENABLED`): every `MY_PA_PDI_ENRICHMENT_SECONDS` (default
    300, and at once on start), under its own lock (`PDI_ENRICHMENT_LOCK_KEY`, the
    one `project_document_enrichment run-once` takes), one pass bounded by
    documents, model calls and wall clock that writes each staged document's cited
    model summary, key facts and coverage, reading every section across passes
    (`application.project_document_enrichment`), with one counts-only
    `pdi_enrichment.run` line. It reads no file.
  - the Project Document Intelligence native CONTENT writer
    (`MY_PA_PDI_CONTENT_WRITER_ENABLED`, WP-PDI-12): every
    `MY_PA_PDI_CONTENT_WRITER_SECONDS` (default 900, and at once on start), under
    its own lock (`PDI_CONTENT_WRITER_LOCK_KEY`, the one
    `project_document_content_writer run-once` takes), one pass bounded by
    documents, bytes and wall clock that publishes PDI-PUB CONTENT for the
    operator-claimed projects from verified mirror versions and admits it at
    once (`application.project_document_content_writer`), with one counts-only
    `pdi_content_writer.run` line. A misconfigured workspace disables this step
    only (`pdi_content_writer.disabled`, `workspace_misconfigured`).
  - the Project Document Intelligence passage semantic index
    (`MY_PA_PDI_SEMANTIC_ENABLED` with `MY_PA_LOCAL_MODEL_ENABLED`,
    WP-PDI-4): every `MY_PA_PDI_SEMANTIC_SECONDS` (default 900, and at once
    on start), under its own lock (`PDI_SEMANTIC_LOCK_KEY`, the one
    `project_document_semantic run-once` takes), one pass bounded by passages,
    characters and wall clock that embeds the changed current passages of the
    operator-enabled projects into the shared vector index
    (`application.project_document_semantic`), with one counts-only
    `pdi_semantic.run` line. The model asleep is a counted outcome; the
    step never fails the plane.
  - the Project Document Intelligence family and relation pass
    (`MY_PA_PDI_RELATIONS_ENABLED`, WP-PDI-5; no local model): every
    `MY_PA_PDI_RELATIONS_SECONDS` (default 3600, and at once on start), under its
    own lock (`PDI_RELATIONS_LOCK_KEY`, the one `project_document_relations
    run-once` takes), one pass paced by documents, characters, native records
    and wall clock that derives each registered project's families and typed
    relations (`application.project_document_relations`; a complete, unchanged
    project is skipped and an unfinished sweep resumes where it stopped, so
    nothing is ever cut, WP-PDI-24), with one counts-only `pdi_relations.run`
    line. It writes only the
    relation tables and never fails the plane.
  - the entity proposal step (`MY_PA_ENTITY_PROPOSALS_ENABLED`, WP-ELR-3a; no
    local model needed): every `MY_PA_ENTITY_PROPOSALS_INTERVAL_SECONDS` (default
    3600, and at once on start), under its own lock (`ENTITY_PROPOSALS_LOCK_KEY`,
    the one `entity_proposals run` takes), one bounded, model-free pass that files
    `bind_constraint_party` / `bind_meeting_attendee` proposals for a person to
    review (`application.entity_proposals`; only the kinds
    `MY_PA_ENTITY_PROPOSALS_KINDS` enables, default parties; an unknown name
    falls back to parties with one `entity_proposals.kinds_invalid` line), with
    one counts-only
    `entity_proposals.run` line. It writes no identity record and never fails the
    step.
  - the entity proposal apply step (`MY_PA_ENTITY_PROPOSALS_APPLY_ENABLED`,
    WP-ELR-3c; default off, so accepting a binding stays intent only): every
    `MY_PA_ENTITY_PROPOSALS_INTERVAL_SECONDS`, under its own lock
    (`ENTITY_PROPOSAL_APPLY_LOCK_KEY`, the one `entity_proposals apply` takes),
    one bounded pass that binds each accepted-but-unapplied constraint party
    through Constraint Management's `update` or closes a stale proposal
    `invalidated` (`application.entity_proposal_apply`), with one counts-only
    `entity_proposal_apply.run` line. Attendee proposals are never applied. It
    never fails the step.

  Either ingestion step polls at fixed daily slots instead of every interval
  when its `MY_PA_COMMUNICATIONS_INGEST_POLL_AT` or
  `MY_PA_PROJECT_REPORTS_INGEST_POLL_AT` is set (WP-POLLSCHED ruling S-1:
  comma-separated `HH:MM` local times in `MY_PA_CYCLE_SCHEDULER_TIMEZONE`; it
  wins over that step's `*_POLL_SECONDS`, and a `<step>.schedule` start-up line
  says so). Each slot, and once at start, is one slot run
  (`infrastructure.jobs.cycle_scheduler.SlotStep`): a poll and its post-step,
  repeated at least `MY_PA_INGEST_SLOT_SETTLE_SECONDS` apart while a file is
  `skipped_unstable` or `skipped_changing`, up to
  `MY_PA_INGEST_SLOT_MAX_CONFIRMS` more polls, ending with one counts-only
  `<step>.slot` line. The settle is not a sleep, so one step's run never
  blocks the other's slot beyond a poll actually in progress.

  With every switch off the plane is refused (exit 2, `plane cycles
  disabled`, before an engine is built). It prints one JSON line per run,
  codes and counts only; `--lease-seconds` does not apply to it.

Three planes and one loop for the job planes: `run_worker` is parameterised over
the plane (`D-76`, `D-77`), so the lease protocol has one implementation and
three tables it runs against. The `reenrichment` plane is **not** on that loop, and the reason
is in the table rather than in a preference: `entity_reenrichment_work` is
deliberately not a `JobPlane` -- it carries its own lease columns, its own
`next_attempt_at`, a terminal vocabulary that includes `partial` and `stale`,
and a version-currency fence no job plane has. Parameterising `run_worker` over
a second lease protocol would have made one function mean two things, so the
re-enrichment loop is its own small one in `infrastructure.jobs.reenrichment`
and this file dispatches to whichever the chosen plane names. Running more than
one plane means running the command more than once.

**What it still does not do, stated rather than left as an absence.** PDFs are
recorded as `unsupported` and counted; nothing here extracts them, because
`P00-OD-003` is an open operator decision. An object whose bytes changed after it
was extracted keeps its stored text and its old version — reprocessing is an
explicit new operation and there is no scheduler for it. And a job whose
enrollment is enormous can still exhaust its three attempts before it finishes,
in which case it lands terminal `failed` with the coverage it did achieve, which
`sources.status` reports honestly as partial.

This worker finds work only where an operator has both registered a source
(`apps/cli/sources.py`) and enrolled part of it (`sources.enroll`); with neither,
it idles, and the counts it prints say so.
"""

from __future__ import annotations

import argparse
import functools
import json
import signal
import sys
import threading
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from types import FrameType, MappingProxyType
from typing import Final
from zoneinfo import ZoneInfo

from sqlalchemy import Engine, select

from my_pa.application.capture_lifecycle import always_eligible
from my_pa.application.communications_status import CommunicationsRestatus
from my_pa.application.communications_status import RestatusReport as StatusSweepReport
from my_pa.application.constraint_semantic_signals import (
    SemanticSignalReport,
    SemanticSignalSweep,
)
from my_pa.application.constraint_signals import (
    SWEEP_LIMIT,
    ConstraintSignalSweep,
    SignalSweepReport,
)
from my_pa.application.daily_cycle import DailyCycleRunner
from my_pa.application.daily_start import DailyStart
from my_pa.application.embedding_sweep import IndexSweep, IndexSweepReport
from my_pa.application.entity_links import EntityLinkPass
from my_pa.application.entity_proposal_apply import ConstraintPartyApplyPass
from my_pa.application.entity_proposals import DEFAULT_PROPOSAL_KINDS, EntityProposalPass
from my_pa.application.ingestion import IngestionLifecycle, IngestRunReport
from my_pa.application.mail_project_links import MailProjectLinkPass
from my_pa.application.meeting_notebook_delivery import (
    MeetingNotebookDelivery,
    NotebookRunReport,
)
from my_pa.application.meeting_notebook_reads import NotebookReadsPull, PullReport
from my_pa.application.meeting_notebook_writes import NotebookWriter, WriteReport
from my_pa.application.meeting_sync_apply import MeetingSyncApplier, MeetingSyncApplyReport
from my_pa.application.meeting_transcript_retry import TranscriptRetrySweep
from my_pa.application.prep_dispatch_report import LedgerInUseError, PrepDispatchReport
from my_pa.application.prep_extraction import PrepExtractionReport, PrepExtractionSweep
from my_pa.application.prep_grading import PrepGradingReport, PrepGradingSweep
from my_pa.application.prep_lessons import PrepLessonsReport, PrepLessonsSweep
from my_pa.application.project_document_classification import ProjectDocumentClassification
from my_pa.application.project_document_content_writer import ProjectDocumentContentWriter
from my_pa.application.project_document_enrichment import ProjectDocumentEnrichment
from my_pa.application.project_document_extraction import ProjectDocumentExtraction
from my_pa.application.project_document_mirror import ProjectDocumentMirrors
from my_pa.application.project_document_relations import ProjectDocumentRelationPass
from my_pa.application.project_document_semantic import (
    ProjectDocumentSemanticIndex,
    SemanticPassFailedError,
    failure_cause,
)
from my_pa.application.project_documents import ProjectDocumentAdmission
from my_pa.application.project_reports_rederive import ProjectReportsRederiver, RederiveReport
from my_pa.application.report_notebook_delivery import ReportNotebookDelivery
from my_pa.application.research_cleaning import Cleaned
from my_pa.application.service import ApplicationService
from my_pa.application.standup_signals import StandupSignalPass, StandupSignalReport
from my_pa.application.standup_snapshots import StandupSnapshotIngest
from my_pa.bootstrap.communications_ingest import (
    communications_restatus,
    constraint_signal_sweep,
    ingestion_lifecycle,
    meeting_sync_applier,
)
from my_pa.bootstrap.daily_start import DAILY_START_LOCK_KEY, daily_start, tell_somebody
from my_pa.bootstrap.entity_links import ENTITY_LINKS_LOCK_KEY, entity_link_pass
from my_pa.bootstrap.entity_proposals import (
    ENTITY_PROPOSAL_APPLY_LOCK_KEY,
    ENTITY_PROPOSALS_LOCK_KEY,
    entity_proposal_apply_pass,
    entity_proposal_pass,
)
from my_pa.bootstrap.file_publications import FILE_PUBLICATIONS_LOCK_KEY
from my_pa.bootstrap.gateway import file_publication_plane, local_principal
from my_pa.bootstrap.local_model import (
    gated_purge,
    index_sweep,
    pdi_semantic_composed,
    prep_extraction_sweep,
    prep_grading_sweep,
    prep_lessons_sweep,
    semantic_signal_sweep,
)
from my_pa.bootstrap.mail_project_links import (
    MAIL_PROJECT_LINKS_LOCK_KEY,
    mail_project_link_pass,
)
from my_pa.bootstrap.meeting_notebook_reads import notebook_reads_pull
from my_pa.bootstrap.meeting_notebook_writes import notebook_writer
from my_pa.bootstrap.meeting_notebooks import (
    MEETING_NOTEBOOKS_LOCK_KEY,
    NotebookCompositionError,
    meeting_notebook_delivery,
)
from my_pa.bootstrap.meeting_transcript_retry import (
    TRANSCRIPT_RETRY_LOCK_KEY,
    transcript_retry_sweep,
)
from my_pa.bootstrap.prep_dispatch_report import (
    PREP_DISPATCH_REPORT_LOCK_KEY,
    prep_dispatch_report,
    report_counts,
)
from my_pa.bootstrap.prep_notebooks import (
    NOTEBOOK_NOTICES_LOCK_KEY,
    PREP_DISPATCH_LOCK_KEY,
    PREP_WORKER_LOCK_KEY,
    RESEARCH_CLEANING_LOCK_KEY,
    RESEARCH_CLEANING_SECONDS,
    RESEARCH_EXCHANGE_LOCK_KEY,
    PrepNotebooks,
    PrepPorts,
    clean_research,
    compose_prep_notebooks,
    dispatch_counts,
    edition_counts,
    exchange_counts,
    with_research,
)
from my_pa.bootstrap.project_document_classification import (
    PDI_CLASSIFICATION_LOCK_KEY,
    project_document_classification,
)
from my_pa.bootstrap.project_document_content_writer import (
    PDI_CONTENT_WRITER_LOCK_KEY,
    project_document_content_writer,
)
from my_pa.bootstrap.project_document_enrichment import (
    PDI_ENRICHMENT_LOCK_KEY,
    project_document_enrichment,
)
from my_pa.bootstrap.project_document_extraction import (
    PDI_EXTRACTION_LOCK_KEY,
    project_document_extraction,
)
from my_pa.bootstrap.project_document_mirror import PDI_MIRROR_LOCK_KEY, project_document_mirrors
from my_pa.bootstrap.project_document_relations import (
    PDI_RELATIONS_LOCK_KEY,
    relation_pass,
)
from my_pa.bootstrap.project_document_relations import (
    report_document as relation_report_document,
)
from my_pa.bootstrap.project_document_semantic import (
    PDI_SEMANTIC_LOCK_KEY,
    semantic_passage_index,
)
from my_pa.bootstrap.project_documents import PDI_ADMISSION_LOCK_KEY, project_document_admission
from my_pa.bootstrap.project_reports import project_reports_lifecycle, rederiver
from my_pa.bootstrap.report_notebooks import report_notebook_delivery
from my_pa.bootstrap.settings import AuthMode, Settings, load_settings, parse_poll_at
from my_pa.bootstrap.standup_signals import standup_signal_pass
from my_pa.bootstrap.standup_snapshots import STANDUP_SNAPSHOTS_LOCK_KEY, standup_snapshot_ingest
from my_pa.contracts.ports import FileWorkspaceRootError, IngestRunOutcome
from my_pa.domain.common.time import utc_now
from my_pa.domain.project_documents.quiet_windows import QuietWindows
from my_pa.domain.search.entity_proposals import parse_proposal_kinds
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.jobs.capture_pipeline import (
    configure_processing_eligibility,
    process_capture_version,
)
from my_pa.infrastructure.jobs.cycle_scheduler import (
    COMMS_INGEST_LOCK_KEY,
    DEFAULT_CYCLE_POLL_SECONDS,
    PREP_EXTRACTION_LOCK_KEY,
    PREP_GRADING_LOCK_KEY,
    PREP_LESSONS_LOCK_KEY,
    PROJECT_REPORTS_POLL_LOCK_KEY,
    VECTOR_INDEX_LOCK_KEY,
    CycleSchedulerRun,
    DailyStep,
    IntervalStep,
    SchedulerStep,
    SlotPoll,
    SlotStep,
    run_scheduler_steps,
)
from my_pa.infrastructure.jobs.extraction import extract_enrollment
from my_pa.infrastructure.jobs.reenrichment import (
    DEFAULT_REENRICHMENT_POLL_SECONDS,
    ReenrichmentRun,
    run_reenrichment_worker,
)
from my_pa.infrastructure.jobs.schedule import (
    SCHEDULE_MIN_LEASE_SECONDS,
    process_schedule_publication,
)
from my_pa.infrastructure.jobs.worker import (
    DEFAULT_LEASE_SECONDS,
    DEFAULT_POLL_SECONDS,
    JobHandler,
    WorkerRun,
    issue_worker_owner,
    run_worker,
)
from my_pa.infrastructure.persistence.audit import SqlAlchemyAuditSink
from my_pa.infrastructure.persistence.jobs import (
    CAPTURE_JOBS,
    ENROLLMENT_JOBS,
    SCHEDULE_JOBS,
    JobPlane,
)
from my_pa.infrastructure.persistence.tables import JobState, entity_reenrichment_work
from my_pa.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork
from my_pa.infrastructure.persistence.worker_health import record_worker_heartbeat
from my_pa.infrastructure.prep_wake_mail import RefusedLogin

configure_processing_eligibility(always_eligible)

#: The three *job* planes this process can serve, and the handler each one's work
#: needs. A mapping rather than an `if`, so that a plane cannot be added without
#: `--plane`'s `choices` learning about it. The handler travels with the plane
#: because the pairing is not a preference: a `capver_…` claimed off
#: `knowledge.jobs` would be a subject of the wrong kind, and
#: `JobPlane.subject_kind` is what refuses one.
_JOB_PLANES: Mapping[str, tuple[JobPlane, JobHandler]] = MappingProxyType(
    {
        "enrollment": (ENROLLMENT_JOBS, extract_enrollment),
        "capture": (CAPTURE_JOBS, process_capture_version),
        # CPM Workbench S5b-2 (contract section 3.2, surface 1).
        "schedule": (SCHEDULE_JOBS, process_schedule_publication),
    }
)

#: Every plane `--plane` accepts, which is the three above plus `reenrichment`.
#: That one is named here and not in `_JOB_PLANES` because it does not
#: claim off a `JobPlane` at all -- see the module docstring -- and putting it in
#: that mapping would have required a `JobPlane` for a table that deliberately
#: is not one. `sorted(_PLANES)` is still the single source of `--plane`'s
#: choices, so the two cannot disagree.
_PLANES: frozenset[str] = frozenset({*_JOB_PLANES, "reenrichment", "cycles", "publications"})

#: The signals an operator stops this process with. `SIGHUP` is deliberately
#: absent: it has no defined meaning for this process, and claiming one would be
#: inventing an operational contract nothing asked for.
_STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM)


def _install_stop_handlers(stop: threading.Event) -> None:
    """Make `SIGINT` and `SIGTERM` request a clean stop, once each."""

    def _request_stop(number: int, frame: FrameType | None) -> None:
        stop.set()
        # Restore the default so a second signal is not swallowed by a process
        # that is already trying to finish.
        signal.signal(number, signal.SIG_DFL)

    for number in _STOP_SIGNALS:
        signal.signal(number, _request_stop)


def _report(owner: str, plane: str, run: WorkerRun) -> None:
    """Print what the run did. Counts, an owner token, and nothing else."""
    print(f"owner        {owner}")
    print(f"plane        {plane}")
    print(f"iterations   {run.iterations}")
    print(f"claimed      {run.claimed}")
    print(f"completed    {run.completed}")
    print(f"released     {run.released}")
    print(f"lost         {run.lost}")
    print(f"paused       {run.paused}")
    print(f"idle         {run.idle}")


def _report_reenrichment(owner: str, run: ReenrichmentRun) -> None:
    """The re-enrichment plane's own counts.

    A separate function rather than a shared one, because the two runs do not
    settle in the same vocabulary and printing them under one set of headings
    would have to call a `partial` settlement either `completed` or `released`.
    `partial` and `stale` are the two an operator most needs to see, so they get
    their own lines.
    """
    print(f"owner        {owner}")
    print("plane        reenrichment")
    print(f"iterations   {run.iterations}")
    print(f"claimed      {run.claimed}")
    print(f"succeeded    {run.succeeded}")
    print(f"partial      {run.partial}")
    print(f"stale        {run.stale}")
    print(f"failed       {run.failed}")
    print(f"idle         {run.idle}")
    print(f"rebound      {run.rebound}")


def _run_reenrichment(args: argparse.Namespace) -> int:
    """Serve the re-enrichment plane. Same process, same signals, own loop.

    The heartbeat is the same content-free row the other two planes write and
    `worker_health.record_worker_heartbeat` already admits `reenrichment` as a
    plane. It differs in where it finds the Principals to report for: there is
    no `JobPlane.table` to select from, so the outstanding partition comes from
    `entity_reenrichment_work` itself.

    `poll_seconds` has its own default because it belongs to a different loop;
    `--poll-seconds` still overrides it, so an operator sets one flag either
    way.
    """
    settings = load_settings()
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=30_000)
    owner = issue_worker_owner()
    stop = threading.Event()
    _install_stop_handlers(stop)
    principal_id = (
        local_principal().principal_id if settings.auth_mode is AuthMode.LOCAL_OPERATOR else None
    )
    heartbeat_principals: set[str] = {principal_id} if principal_id is not None else set()

    def heartbeat(*, stopped: bool = False) -> None:
        with engine.begin() as connection:
            if not stopped:
                heartbeat_principals.update(
                    str(value)
                    for value in connection.scalars(
                        select(entity_reenrichment_work.c.principal_id)
                        .where(entity_reenrichment_work.c.state.in_(["queued", "running"]))
                        .distinct()
                    )
                )
            for heartbeat_principal in heartbeat_principals:
                record_worker_heartbeat(
                    connection,
                    owner=owner,
                    principal_id=heartbeat_principal,
                    plane="reenrichment",
                    stopped=stopped,
                )

    try:
        heartbeat()
        run = run_reenrichment_worker(
            engine,
            owner=owner,
            stop=stop,
            max_iterations=1 if args.once else args.max_iterations,
            lease_seconds=args.lease_seconds,
            poll_seconds=(
                DEFAULT_REENRICHMENT_POLL_SECONDS
                if args.poll_seconds == DEFAULT_POLL_SECONDS
                else args.poll_seconds
            ),
            heartbeat=heartbeat,
        )
    finally:
        heartbeat(stopped=True)
        engine.dispose()
    _report_reenrichment(owner, run)
    return 0


def _log_line(fields: object) -> None:
    """One structured log line on standard output. Identifiers, counts and codes only."""
    print(json.dumps(fields, sort_keys=True, default=str), flush=True)


def _report_cycles(run: CycleSchedulerRun) -> None:
    print("plane        cycles")
    print(f"iterations   {run.iterations}")
    print(f"runs         {run.runs}")
    print(f"skipped      {run.skipped}")
    print(f"failed       {run.failed}")
    for name, counts in run.steps.items():
        print(f"step         {name} runs={counts.runs}", end="")
        print(f" skipped={counts.skipped} failed={counts.failed}")


def comms_ingest_log_fields(reports: tuple[IngestRunReport, ...]) -> dict[str, object]:
    """The poll step's one log line: outcomes and summed counts, never a path or id."""
    outcomes: dict[str, int] = {}
    counts: dict[str, int] = {}
    for report in reports:
        outcomes[report.outcome.value] = outcomes.get(report.outcome.value, 0) + 1
        for key, value in report.counts.items():
            counts[key] = counts.get(key, 0) + value
    return {
        "event": "comms_ingest.run",
        "sources": len(reports),
        "outcomes": dict(sorted(outcomes.items())),
        "counts": dict(sorted(counts.items())),
    }


def meeting_sync_apply_log_fields(report: MeetingSyncApplyReport) -> dict[str, object]:
    """The applier's one log line after a poll: closed count names, never an id."""
    return {"event": "meeting_sync.apply", "counts": dict(sorted(report.counts.items()))}


def _unsettled(reports: tuple[IngestRunReport, ...]) -> int:
    """Files a poll left for a later one: `skipped_unstable` plus `skipped_changing`."""
    return sum(
        report.counts.get("skipped_unstable", 0) + report.counts.get("skipped_changing", 0)
        for report in reports
    )


@dataclass(frozen=True, slots=True)
class _Slots:
    """A plane's fixed daily slots (WP-POLLSCHED ruling S-1) and its slot-run bounds."""

    slots: tuple[time, ...]
    zone: ZoneInfo
    settle_seconds: int
    max_confirms: int


def _ingest_step(
    *,
    name: str,
    lock_key: int,
    seconds: int,
    slots: _Slots | None,
    poll: Callable[[], SlotPoll],
) -> IntervalStep | SlotStep:
    """The interval step, or -- when the plane names slots -- the slot step (ruling S-1)."""
    if slots is None:
        return IntervalStep(
            name=name,
            event=name,
            lock_key=lock_key,
            interval_seconds=seconds,
            run_once=lambda: poll().completed,
        )
    return SlotStep(
        name=name,
        event=name,
        lock_key=lock_key,
        zone=slots.zone,
        slots=slots.slots,
        settle_seconds=slots.settle_seconds,
        max_confirms=slots.max_confirms,
        poll_once=poll,
        log=_log_line,
        clock=utc_now,
    )


def comms_status_sweep_log_fields(report: StatusSweepReport) -> dict[str, object]:
    """The status sweep's one log line after a poll: closed count names, never an id."""
    return {
        "event": "comms_status.sweep",
        "rule_version": report.rule_version,
        "self_state": report.self_state,
        "counts": dict(sorted(report.counts.items())),
    }


#: The most passes one poll's signals sweep makes (3,000 messages and 3,000 notes).
SIGNAL_SWEEP_PASSES: Final = 10


def constraint_signals_sweep_log_fields(report: SignalSweepReport) -> dict[str, object]:
    """The signals sweep's one log line after a poll: closed count names, never an id or text."""
    return {
        "event": "constraint_signals.sweep",
        "rule_version": report.rule_version,
        "counts": dict(sorted(report.counts.items())),
    }


def _sweep_signals(signals: ConstraintSignalSweep, principal_id: str) -> None:
    """Run the WP-CSIG sweep without ever failing the poll step it rides on.

    Each pass is bounded (`SWEEP_LIMIT` items per kind). The poll runs at fixed
    slots, so a backlog would otherwise take days to read: the sweep repeats
    while a pass filled its bound, at most `SIGNAL_SWEEP_PASSES` times, each pass
    its own transaction and its own counts-only line.

    A flagging bug must not stop mail ingestion or burn its slot retries, so a
    failure is one closed line (`constraint_signals.sweep` with `run_failed`) and
    the step's own outcome is untouched.
    """
    try:
        for _ in range(SIGNAL_SWEEP_PASSES):
            report = signals.sweep(principal_id)
            _log_line(constraint_signals_sweep_log_fields(report))
            full = (
                report.counts.get("messages_scanned", 0) >= SWEEP_LIMIT
                or report.counts.get("notes_scanned", 0) >= SWEEP_LIMIT
            )
            if not full:
                return
    except Exception:
        _log_line({"event": "constraint_signals.sweep", "counts": {"run_failed": 1}})


def vector_index_log_fields(report: IndexSweepReport) -> dict[str, object]:
    """The index pass's one line: the model, the chunking version and closed counts."""
    return {
        "event": "vector_index.sweep",
        "model": report.model,
        "chunking_version": report.chunking_version,
        "counts": dict(sorted(report.counts.items())),
    }


def _sweep_index(sweep: IndexSweep, principal_id: str) -> bool:
    """Run one WP-LMR-1 index pass without ever failing the step.

    The pass is bounded by its own budget (`MY_PA_LOCAL_MODEL_INDEX_MAX_ITEMS` and
    `_MAX_SECONDS`) and the step repeats on its interval, so a backlog is read a
    pass at a time without holding up the plane's other steps. The model asleep or
    unreachable is a counted skip inside the report. Anything else is one closed
    line (`vector_index.sweep` with `run_failed`); the step still completes,
    because a derived index is never a reason to retry or alarm.
    """
    try:
        _log_line(vector_index_log_fields(sweep.sweep(principal_id)))
    except Exception:
        _log_line({"event": "vector_index.sweep", "counts": {"run_failed": 1}})
    return True


def semantic_signals_log_fields(report: SemanticSignalReport) -> dict[str, object]:
    """The semantic pass's one line: its versions, the judge model and closed counts."""
    return {
        "event": "constraint_signals.semantic",
        "rule_version": report.rule_version,
        "prompt_version": report.prompt_version,
        "model": report.model,
        "counts": dict(sorted(report.counts.items())),
    }


def _sweep_semantic(sweep: SemanticSignalSweep, principal_id: str) -> None:
    """Run one WP-LMR-3 semantic signals pass without ever failing the step.

    Bounded by `MY_PA_CONSTRAINT_SEMANTIC_SIGNALS_MAX_MESSAGES` and `_MAX_SECONDS`;
    the model asleep is a counted skip inside the report, and anything else is one
    closed line (`constraint_signals.semantic` with `run_failed`).
    """
    try:
        _log_line(semantic_signals_log_fields(sweep.sweep(principal_id)))
    except Exception:
        _log_line({"event": "constraint_signals.semantic", "counts": {"run_failed": 1}})


def standup_signals_log_fields(report: StandupSignalReport) -> dict[str, object]:
    """The standup signal pass's one line: its versions, the judge model and closed counts."""
    return {
        "event": "standup_signals.run",
        "rule_version": report.rule_version,
        "prompt_version": report.prompt_version,
        "model": report.model,
        "counts": dict(sorted(report.counts.items())),
    }


def _sweep_standups(standups: StandupSignalPass, principal_id: str) -> None:
    """Run one WP-SUS-2 standup signal pass without ever failing the step.

    Bounded by `MY_PA_STANDUP_SIGNALS_MAX_ITEMS` and `_MAX_SECONDS`; the model
    asleep is a counted skip inside the report, and anything else is one closed
    line (`standup_signals.run` with `run_failed`).
    """
    try:
        _log_line(standup_signals_log_fields(standups.sweep(principal_id)))
    except Exception:
        _log_line({"event": "standup_signals.run", "counts": {"run_failed": 1}})


def _vector_index_step(
    sweep: IndexSweep,
    principal_id: str,
    seconds: int,
    semantic: SemanticSignalSweep | None = None,
    standups: StandupSignalPass | None = None,
) -> IntervalStep:
    """The index step: its own lock, its own interval, one bounded pass per run.

    With `MY_PA_CONSTRAINT_SEMANTIC_SIGNALS_ENABLED` (WP-LMR-3) the index pass is
    followed, under the same lock, by one bounded semantic signals pass, so the
    message vectors it reads are as fresh as the index can make them. With
    `MY_PA_STANDUP_SIGNALS_ENABLED` (WP-SUS-2) one bounded standup signal pass
    follows, for the same reason (it reads the items' and transcripts' vectors).
    """

    def run_once() -> bool:
        _sweep_index(sweep, principal_id)
        if semantic is not None:
            _sweep_semantic(semantic, principal_id)
        if standups is not None:
            _sweep_standups(standups, principal_id)
        return True

    return IntervalStep(
        name="vector_index",
        event="vector_index",
        lock_key=VECTOR_INDEX_LOCK_KEY,
        interval_seconds=seconds,
        run_once=run_once,
    )


def _purge_gated(purge: Callable[[str], IndexSweepReport], principal_id: str) -> bool:
    """Run one model-free purge of the owner-gated kinds without ever failing the step."""
    try:
        report = purge(principal_id)
        _log_line({"event": "vector_index.purge", "counts": dict(sorted(report.counts.items()))})
    except Exception:
        _log_line({"event": "vector_index.purge", "counts": {"run_failed": 1}})
    return True


def vector_index_steps(settings: Settings, engine: Engine, principal_id: str) -> list[IntervalStep]:
    """The vector index's step on the cycles plane, if any.

    `MY_PA_LOCAL_MODEL_ENABLED` on: the sweep (which purges the gated kinds itself
    while `MY_PA_LOCAL_MODEL_INDEX_CAPTURES` is off). Off, with the capture gate off:
    a model-free purge of the gated kinds' rows on the same interval and lock, so
    switching the index off never leaves capture or assertion rows behind (it runs
    whenever the plane does). Off, with the gate on: nothing.
    """
    seconds = settings.local_model_index_interval_seconds
    if settings.local_model_enabled:
        semantic = (
            semantic_signal_sweep(settings, engine)
            if settings.constraint_semantic_signals_enabled
            else None
        )
        standups = (
            standup_signal_pass(settings, engine) if settings.standup_signals_enabled else None
        )
        return [
            _vector_index_step(
                index_sweep(settings, engine), principal_id, seconds, semantic, standups
            )
        ]
    if settings.local_model_index_captures:
        return []
    purge = gated_purge(engine)
    return [
        IntervalStep(
            name="vector_index_purge",
            event="vector_index",
            lock_key=VECTOR_INDEX_LOCK_KEY,
            interval_seconds=seconds,
            run_once=lambda: _purge_gated(purge, principal_id),
        )
    ]


def _run_entity_links(links: EntityLinkPass, principal_id: str) -> bool:
    """Run one WP-ELR-1 link pass without ever failing the step.

    Bounded by `MY_PA_ENTITY_LINKS_MAX_SOURCES` and `_MAX_SECONDS`; a store
    failure inside the pass is a count in its report, and anything else is one
    closed line (`entity_links.run` with `run_failed`). The links are derived, so
    a failed pass is never a reason to retry or alarm.
    """
    try:
        report = links.run(principal_id)
        _log_line({"event": "entity_links.run", "counts": dict(sorted(report.counts.items()))})
    except Exception:
        _log_line({"event": "entity_links.run", "counts": {"run_failed": 1}})
    return True


def entity_links_steps(settings: Settings, engine: Engine, principal_id: str) -> list[IntervalStep]:
    """The entity link step on the cycles plane: on only with its own switch.

    It needs no local model: the rules are exact and model-free. It is composed
    after the vector index step, whose sources it reads, on its own lock and
    interval, so neither ever waits on the other.
    """
    if not settings.entity_links_enabled:
        return []
    links = entity_link_pass(settings, engine)
    return [
        IntervalStep(
            name="entity_links",
            event="entity_links",
            lock_key=ENTITY_LINKS_LOCK_KEY,
            interval_seconds=settings.entity_links_interval_seconds,
            run_once=lambda: _run_entity_links(links, principal_id),
        )
    ]


def _run_mail_project_links(links: MailProjectLinkPass, principal_id: str) -> bool:
    """Run one WP-MPL link pass without ever failing the step.

    Bounded by `MY_PA_MAIL_PROJECT_LINKS_MAX_PER_PASS` messages; a failure is the
    pass's `run_failed` count with its stage and error class (never a message), and
    anything else the same closed line. The links are derived, so a failed pass is
    never a reason to retry or alarm; a persistent error class is the signal.
    """
    try:
        report = links.run(principal_id)
        line: dict[str, object] = {
            "event": "mail_project_links.run",
            "counts": dict(sorted(report.counts.items())),
        }
        if report.error is not None:
            line.update({"stage": report.stage, "error": report.error})
        _log_line(line)
    except Exception as exc:
        _log_line(
            {
                "event": "mail_project_links.run",
                "counts": {"run_failed": 1},
                "stage": "step",
                "error": type(exc).__name__,
            }
        )
    return True


def mail_project_links_steps(
    settings: Settings, engine: Engine, principal_id: str
) -> list[IntervalStep]:
    """The mail project link step on the cycles plane: on only with its own switch.

    It needs no model: the rules are deterministic. It is composed after the vector
    index step, whose mail chunks it rewrites in place, on its own lock and
    interval, so neither ever waits on the other.
    """
    if not settings.mail_project_links_enabled:
        return []
    links = mail_project_link_pass(settings, engine)
    return [
        IntervalStep(
            name="mail_project_links",
            event="mail_project_links",
            lock_key=MAIL_PROJECT_LINKS_LOCK_KEY,
            interval_seconds=settings.mail_project_links_interval_seconds,
            run_once=lambda: _run_mail_project_links(links, principal_id),
        )
    ]


def _run_prep_dispatch_report(service: PrepDispatchReport) -> bool:
    """Run one report-only prep dispatch pass without ever failing the step.

    One closed line of counts (`prep_dispatch_report.run`): no Meeting, title or time.
    """
    try:
        _log_line({"event": "prep_dispatch_report.run", **report_counts(service.run())})
    except LedgerInUseError:
        _log_line({"event": "prep_dispatch_report.run", "refused": "ledger_in_use"})
    except Exception as exc:
        _log_line(
            {
                "event": "prep_dispatch_report.run",
                "counts": {"run_failed": 1},
                "error": type(exc).__name__,
            }
        )
    return True


def prep_dispatch_report_steps(
    settings: Settings, engine: Engine, principal_id: str
) -> list[IntervalStep]:
    """The report-only prep dispatch step (MPI-DDEP D2): on only with its own switch.

    It reads the native Meetings and writes the job ledger. It holds its own advisory
    lock and never the production prep lock, which it has no way to name.
    """
    if not settings.prep_dispatch_report_enabled:
        return []
    service = prep_dispatch_report(settings, engine, principal_id)
    return [
        IntervalStep(
            name="prep_dispatch_report",
            event="prep_dispatch_report",
            lock_key=PREP_DISPATCH_REPORT_LOCK_KEY,
            interval_seconds=settings.prep_dispatch_report_interval_seconds,
            run_once=lambda: _run_prep_dispatch_report(service),
        )
    ]


def _run_prep_dispatch(parts: PrepNotebooks) -> bool:
    try:
        parts.look_again()
        report = parts.dispatch.tick()
        _log_line({"event": "prep_dispatch.tick", **dispatch_counts(report)})
        parts.beat("prep_dispatch")
    except Exception:
        _log_line({"event": "prep_dispatch.tick", "outcome": "run_failed"})
    if parts.desk is not None and (sent := parts.desk.outcomes()):
        # Of the wakes laid by earlier turns: they are sent beside the plane.
        _log_line({"event": "prep_wake.sent", "outcomes": dict(sent)})
    return True


def _run_prep_workers(parts: PrepNotebooks) -> bool:
    """Each worker's own turn. One that fails leaves its stage stored, and the others run."""
    done = 0
    try:
        parts.look_again()
    except Exception:
        _log_line({"event": "prep_worker.turn", "outcome": "run_failed"})
        return True
    for one in parts.workers:
        try:
            _log_line({"event": "prep_worker.turn", "worker": one.name, "outcome": one.run_once()})
            done += 1
        except Exception:
            _log_line({"event": "prep_worker.turn", "worker": one.name, "outcome": "run_failed"})
    with suppress(Exception):
        if done == len(parts.workers):
            parts.beat("prep_worker")
    return True


def _run_research_exchange(parts: PrepNotebooks) -> bool:
    try:
        tick = parts.run_exchange()
        if tick is not None:
            _log_line({"event": "research_exchange.tick", **exchange_counts(tick)})
        parts.beat("research_exchange")
    except Exception:
        _log_line({"event": "research_exchange.tick", "outcome": "run_failed"})
    return True


def _run_research_cleaning(clean: Callable[[], Cleaned]) -> bool:
    """What a request of research leaves behind goes when its time is over."""
    try:
        cleaned = clean()
        kept = {why: max(1, len(names)) for why, names in cleaned.kept.items()}
        if cleaned.did or kept:
            _log_line({"event": "research_cleaning.tick", "did": dict(cleaned.did), "kept": kept})
    except Exception:
        _log_line({"event": "research_cleaning.tick", "outcome": "run_failed"})
    return True


def _run_notebook_editions(parts: PrepNotebooks) -> bool:
    """The immutable notebooks, then the notices of what is held. Each fails by itself."""
    try:
        tick = parts.run_editions()
        if tick is not None:
            _log_line({"event": "notebook_editions.tick", **edition_counts(tick)})
            parts.beat("notebook_editions")
    except Exception:
        _log_line({"event": "notebook_editions.tick", "outcome": "run_failed"})
    return True


def _run_notebook_notices(parts: PrepNotebooks) -> bool:
    try:
        if parts.notices is not None:
            parts.notices.run()  # it logs its own heartbeat
            parts.beat("notebook_notices")
    except Exception:
        _log_line({"event": "notebook_notices.tick", "outcome": "run_failed"})
    return True


def prep_notebook_steps(
    settings: Settings, engine: Engine, principal_id: str, ports: PrepPorts | None = None
) -> list[IntervalStep]:
    """MPI-DDEP: the preparation, and the erasing of what its research leaves behind.

    The second hangs on `MY_PA_RESEARCH_EXCHANGE_FOLDER` alone: it goes on while the dispatcher
    is off, and when its parts cannot be composed.
    """
    steps = _preparation_steps(settings, engine, principal_id, ports)
    if settings.research_exchange_folder:
        given = PrepPorts() if ports is None else ports
        steps.append(
            IntervalStep(
                name="research_cleaning",
                event="research_cleaning",
                lock_key=RESEARCH_CLEANING_LOCK_KEY,
                interval_seconds=RESEARCH_CLEANING_SECONDS,
                run_once=lambda: _run_research_cleaning(
                    lambda: clean_research(settings, engine, principal_id, given)
                ),
            )
        )
    return steps


def _preparation_steps(
    settings: Settings, engine: Engine, principal_id: str, ports: PrepPorts | None
) -> list[IntervalStep]:
    """The prep dispatcher, the immutable notebooks and their notices.

    With `MY_PA_PREP_DISPATCH_ENABLED` off there is no step, and nothing is composed, read or
    opened. The report-only step above does not depend on any of it. A failed composition
    leaves these steps out, with one closed line, and the rest of the plane runs.
    """
    if not settings.prep_dispatch_enabled:
        if settings.prep_wake_enabled:
            # Allowed, for `wake-test` before the dispatcher is on; said, because it looks alive.
            _log_line({"event": "prep_wake.idle", "reason": "dispatcher_off"})
        return []
    try:
        mine, ports = with_research(
            settings, engine, principal_id, PrepPorts() if ports is None else ports, _log_line
        )
        parts = compose_prep_notebooks(settings, mine, principal_id, ports=ports, log=_log_line)
    except FileWorkspaceRootError:
        _log_line({"event": "prep_notebooks.disabled", "reason": "workspace_misconfigured"})
        return []
    except NotebookCompositionError as error:
        _log_line({"event": "prep_notebooks.disabled", "reason": error.code})
        return []
    except Exception:
        _log_line({"event": "prep_notebooks.disabled", "reason": "composition_failed"})
        return []
    seconds = settings.prep_dispatch_interval_seconds
    steps = [
        IntervalStep(
            name="prep_dispatch",
            event="prep_dispatch",
            lock_key=PREP_DISPATCH_LOCK_KEY,
            interval_seconds=seconds,
            run_once=lambda: _run_prep_dispatch(parts),
        )
    ]
    if parts.workers:
        steps.append(
            IntervalStep(
                name="prep_worker",
                event="prep_worker",
                lock_key=PREP_WORKER_LOCK_KEY,
                interval_seconds=seconds,
                run_once=lambda: _run_prep_workers(parts),
            )
        )
    if parts.exchange is not None:
        steps.append(
            IntervalStep(
                name="research_exchange",
                event="research_exchange",
                lock_key=RESEARCH_EXCHANGE_LOCK_KEY,
                interval_seconds=seconds,
                run_once=lambda: _run_research_exchange(parts),
            )
        )
    if parts.editions is not None:
        # The lock of every notebook step: one process at a time uses the cloud's credential.
        steps.append(
            IntervalStep(
                name="notebook_editions",
                event="notebook_editions",
                lock_key=MEETING_NOTEBOOKS_LOCK_KEY,
                interval_seconds=seconds,
                run_once=lambda: _run_notebook_editions(parts),
            )
        )
        steps.append(
            IntervalStep(
                name="notebook_notices",
                event="notebook_notices",
                lock_key=NOTEBOOK_NOTICES_LOCK_KEY,
                interval_seconds=seconds,
                run_once=lambda: _run_notebook_notices(parts),
            )
        )
    return steps


def _run_entity_proposals(proposals: EntityProposalPass, principal_id: str) -> bool:
    """Run one WP-ELR-3a proposal pass without ever failing the step.

    Bounded by `MY_PA_ENTITY_PROPOSALS_MAX_PER_PASS`; a store failure inside the
    pass is a count in its report, and anything else is one closed line
    (`entity_proposals.run` with `run_failed`). Proposals are re-derived every
    pass, so a failed pass is never a reason to retry or alarm.
    """
    try:
        report = proposals.run(principal_id)
        _log_line({"event": "entity_proposals.run", "counts": dict(sorted(report.counts.items()))})
    except Exception:
        _log_line({"event": "entity_proposals.run", "counts": {"run_failed": 1}})
    return True


def entity_proposals_steps(
    settings: Settings, engine: Engine, principal_id: str
) -> list[IntervalStep]:
    """The entity proposal step on the cycles plane: on only with its own switch.

    It needs no local model and reads no index; it is composed after the link
    step on its own lock and interval, so neither ever waits on the other.
    """
    if not settings.entity_proposals_enabled:
        return []
    try:
        kinds = parse_proposal_kinds(settings.entity_proposals_kinds)
    except ValueError:
        # A typo in the kinds switch must not stop the plane: fall back to the
        # default (parties only, the safe subset) and say so once.
        kinds = DEFAULT_PROPOSAL_KINDS
        _log_line(
            {
                "event": "entity_proposals.kinds_invalid",
                "fallback": sorted(kind.value for kind in kinds),
            }
        )
    proposals = entity_proposal_pass(settings, engine, kinds=kinds)
    return [
        IntervalStep(
            name="entity_proposals",
            event="entity_proposals",
            lock_key=ENTITY_PROPOSALS_LOCK_KEY,
            interval_seconds=settings.entity_proposals_interval_seconds,
            run_once=lambda: _run_entity_proposals(proposals, principal_id),
        )
    ]


def _run_entity_proposal_apply(apply: ConstraintPartyApplyPass, principal_id: str) -> bool:
    """Run one WP-ELR-3c apply pass without ever failing the step.

    Each binding is its own transaction and its own count; anything else is one
    closed line (`entity_proposal_apply.run` with `run_failed`). An unapplied
    accepted proposal is listed again next pass, so a failure is never a reason
    to retry or alarm.
    """
    try:
        report = apply.apply_accepted(principal_id)
        _log_line(
            {"event": "entity_proposal_apply.run", "counts": dict(sorted(report.counts.items()))}
        )
    except Exception:
        _log_line({"event": "entity_proposal_apply.run", "counts": {"run_failed": 1}})
    return True


def entity_proposal_apply_steps(
    settings: Settings, engine: Engine, principal_id: str
) -> list[IntervalStep]:
    """The WP-ELR-3c apply step: on only with `MY_PA_ENTITY_PROPOSALS_APPLY_ENABLED`.

    Independent of the proposal step's own switch (accepted proposals can be
    applied with filing stopped), on its own lock, at the proposal interval.
    """
    if not settings.entity_proposals_apply_enabled:
        return []
    apply = entity_proposal_apply_pass(settings, engine)
    return [
        IntervalStep(
            name="entity_proposal_apply",
            event="entity_proposal_apply",
            lock_key=ENTITY_PROPOSAL_APPLY_LOCK_KEY,
            interval_seconds=settings.entity_proposals_interval_seconds,
            run_once=lambda: _run_entity_proposal_apply(apply, principal_id),
        )
    ]


def prep_extraction_log_fields(report: PrepExtractionReport) -> dict[str, object]:
    """The extraction pass's one line: the judge model, the prompt version and counts.

    `systemic_failure` is `true` (with its closed `systemic_reason`) when the pass
    ended on a judge fault that failed every record it tried (D-1).
    """
    fields: dict[str, object] = {
        "event": "prep_extraction.sweep",
        "model": report.model,
        "prompt_version": report.prompt_version,
        "systemic_failure": report.systemic_failure,
        "counts": dict(sorted(report.counts.items())),
    }
    if report.systemic_reason is not None:
        fields["systemic_reason"] = report.systemic_reason
    return fields


def _sweep_prep_extraction(sweep: PrepExtractionSweep, principal_id: str) -> bool:
    """Run one PREPLOOP WP3 extraction pass without ever failing the step."""
    try:
        _log_line(prep_extraction_log_fields(sweep.sweep(principal_id)))
    except Exception:
        _log_line({"event": "prep_extraction.sweep", "counts": {"run_failed": 1}})
    return True


def prep_extraction_steps(
    settings: Settings, engine: Engine, principal_id: str
) -> list[IntervalStep]:
    """The prep extraction step on the cycles plane: on only with both switches."""
    if not (settings.prep_extraction_enabled and settings.local_model_enabled):
        return []
    sweep = prep_extraction_sweep(settings, engine)
    return [
        IntervalStep(
            name="prep_extraction",
            event="prep_extraction",
            lock_key=PREP_EXTRACTION_LOCK_KEY,
            interval_seconds=settings.prep_extraction_interval_seconds,
            run_once=lambda: _sweep_prep_extraction(sweep, principal_id),
        )
    ]


def prep_grading_log_fields(report: PrepGradingReport) -> dict[str, object]:
    """The grading pass's one line: the judge model, the prompt version and counts."""
    return {
        "event": "prep_grading.sweep",
        "model": report.model,
        "prompt_version": report.prompt_version,
        "counts": dict(sorted(report.counts.items())),
    }


def _sweep_prep_grading(sweep: PrepGradingSweep, principal_id: str) -> bool:
    """Run one PREPLOOP WP4 grading pass without ever failing the step."""
    try:
        _log_line(prep_grading_log_fields(sweep.sweep(principal_id)))
    except Exception:
        _log_line({"event": "prep_grading.sweep", "counts": {"run_failed": 1}})
    return True


def prep_grading_steps(settings: Settings, engine: Engine, principal_id: str) -> list[IntervalStep]:
    """The prep grading step on the cycles plane: on only with both switches."""
    if not (settings.prep_grading_enabled and settings.local_model_enabled):
        return []
    sweep = prep_grading_sweep(settings, engine)
    return [
        IntervalStep(
            name="prep_grading",
            event="prep_grading",
            lock_key=PREP_GRADING_LOCK_KEY,
            interval_seconds=settings.prep_grading_interval_seconds,
            run_once=lambda: _sweep_prep_grading(sweep, principal_id),
        )
    ]


def prep_lessons_log_fields(report: PrepLessonsReport) -> dict[str, object]:
    """The lessons pass's one line: counts, and each refused row's closed facts (D-1)."""
    fields: dict[str, object] = {
        "event": "prep_lessons.sweep",
        "counts": dict(sorted(report.counts.items())),
    }
    if report.refused:
        fields["refused"] = [dict(entry) for entry in report.refused]
    return fields


def _sweep_prep_lessons(sweep: PrepLessonsSweep, principal_id: str) -> bool:
    """Run one PREPLOOP WP5 lessons pass without ever failing the step."""
    try:
        _log_line(prep_lessons_log_fields(sweep.sweep(principal_id)))
    except Exception:
        _log_line({"event": "prep_lessons.sweep", "counts": {"run_failed": 1}})
    return True


def prep_lessons_steps(settings: Settings, engine: Engine, principal_id: str) -> list[IntervalStep]:
    """The prep lessons step on the cycles plane: on only with both switches."""
    if not (settings.prep_lessons_enabled and settings.local_model_enabled):
        return []
    sweep = prep_lessons_sweep(settings, engine)
    return [
        IntervalStep(
            name="prep_lessons",
            event="prep_lessons",
            lock_key=PREP_LESSONS_LOCK_KEY,
            interval_seconds=settings.prep_lessons_interval_seconds,
            run_once=lambda: _sweep_prep_lessons(sweep, principal_id),
        )
    ]


def _comms_ingest_step(
    lifecycle: IngestionLifecycle,
    applier: MeetingSyncApplier,
    principal_id: str,
    seconds: int,
    slots: _Slots | None = None,
    restatus: CommunicationsRestatus | None = None,
    signals: ConstraintSignalSweep | None = None,
) -> IntervalStep | SlotStep:
    """The ingestion poll step over one long-lived lifecycle (its stability memory).

    After the poll, the staged meeting-sync publications are applied (WP3b-S3,
    ruling D1), under the same step lock; nothing applies before the latch.
    Then (WP-MS2, D0 section 4) the bounded status sweep recomputes at most
    `SWEEP_LIMIT` stale status keys, still under the lock; a failed batch
    fails the step.
    """

    def poll() -> SlotPoll:
        reports = lifecycle.poll_enabled(principal_id)
        _log_line(comms_ingest_log_fields(reports))
        applied = applier.apply_pending(principal_id)
        _log_line(meeting_sync_apply_log_fields(applied))
        swept = None
        if restatus is not None:
            swept = restatus.sweep(principal_id)
            _log_line(comms_status_sweep_log_fields(swept))
        if signals is not None:
            _sweep_signals(signals, principal_id)
        completed = (
            all(report.outcome is not IngestRunOutcome.FAILED for report in reports)
            and not applied.counts.get("publications_failed")
            and not (swept is not None and swept.counts.get("batches_failed"))
        )
        return SlotPoll(completed=completed, unsettled=_unsettled(reports))

    return _ingest_step(
        name="comms_ingest",
        lock_key=COMMS_INGEST_LOCK_KEY,
        seconds=seconds,
        slots=slots,
        poll=poll,
    )


def project_reports_ingest_log_fields(reports: tuple[IngestRunReport, ...]) -> dict[str, object]:
    """The project-reports poll's line: outcomes and summed counts, never a path or id."""
    fields = comms_ingest_log_fields(reports)
    fields["event"] = "project_reports_ingest.run"
    return fields


def project_reports_rederive_log_fields(report: RederiveReport) -> dict[str, object]:
    """The re-derivation sweep's line after a poll: closed count names, never an id."""
    return {"event": "project_reports.rederive", "counts": dict(sorted(report.counts.items()))}


def _project_reports_step(
    lifecycle: IngestionLifecycle,
    sweep: ProjectReportsRederiver,
    principal_id: str,
    seconds: int,
    slots: _Slots | None = None,
) -> IntervalStep | SlotStep:
    """The project-reports poll step (ruling D5), then the re-derivation sweep (D9).

    One long-lived lifecycle (its stability memory) and one lock, the
    project-reports poll lock, for both; a failed run or a failed re-derivation
    fails the step.
    """

    def poll() -> SlotPoll:
        reports = lifecycle.poll_enabled(principal_id)
        _log_line(project_reports_ingest_log_fields(reports))
        swept = sweep.sweep(principal_id)
        _log_line(project_reports_rederive_log_fields(swept))
        completed = all(
            report.outcome is not IngestRunOutcome.FAILED for report in reports
        ) and not swept.counts.get("derivations_failed")
        return SlotPoll(completed=completed, unsettled=_unsettled(reports))

    return _ingest_step(
        name="project_reports_ingest",
        lock_key=PROJECT_REPORTS_POLL_LOCK_KEY,
        seconds=seconds,
        slots=slots,
        poll=poll,
    )


def meeting_notebooks_log_fields(report: NotebookRunReport) -> dict[str, object]:
    """The notebook step's one line per tick: due count and outcome counts, never an id."""
    return {
        "event": "meeting_notebooks.run",
        "due": report.due,
        "counts": dict(sorted(report.counts.items())),
    }


def _meeting_notebooks_step(service: MeetingNotebookDelivery, principal_id: str) -> IntervalStep:
    """WP-RMNB: the notebook step, every tick, under its own lock; it never fails the plane.

    A tick with nothing due logs nothing. An unexpected error is one closed line
    (`meeting_notebooks.run` with `run_failed`) and the step reports failed;
    the scheduler counts it and carries on with the other steps.
    """

    def run_once() -> bool:
        try:
            report = service.run_due(principal_id)
        except Exception:
            _log_line({"event": "meeting_notebooks.run", "counts": {"run_failed": 1}})
            return False
        if report.due:
            _log_line(meeting_notebooks_log_fields(report))
        return True

    return IntervalStep(
        name="meeting_notebooks",
        event="meeting_notebooks",
        lock_key=MEETING_NOTEBOOKS_LOCK_KEY,
        interval_seconds=DEFAULT_CYCLE_POLL_SECONDS,
        run_once=run_once,
    )


def _daily_start_disabled(engine: Engine, reason: str) -> None:
    _log_line({"event": "daily_start.disabled", "reason": reason})
    with suppress(Exception):  # the log has it in any case
        tell_somebody(engine)(utc_now().date(), "disabled", None, reason)


def daily_start_step(service: DailyStart, principal_id: str) -> IntervalStep:
    """The start of the daily briefing, every tick, under its own lock; never fails the plane.

    A tick that waits says nothing: the sources are looked at every minute from 3:00 a.m.
    """

    def run_once() -> bool:
        try:
            run = service.run_due(principal_id)
        except Exception:
            _log_line({"event": "daily_start.run", "outcome": "run_failed"})
            return False
        if run.outcome not in ("idle", "waiting"):
            _log_line(
                {
                    "event": "daily_start.run",
                    "outcome": run.outcome,
                    "day": None if run.day is None else run.day.isoformat(),
                    "stage": None if run.stage is None else run.stage.value,
                    "reason": run.reason,
                }
            )
        return True

    return IntervalStep(
        name="daily_start",
        event="daily_start",
        lock_key=DAILY_START_LOCK_KEY,
        interval_seconds=DEFAULT_CYCLE_POLL_SECONDS,
        run_once=run_once,
    )


def report_notebooks_step(service: ReportNotebookDelivery, principal_id: str) -> IntervalStep:
    """The daily report notebook, every tick, under the notebook lock; never fails the plane.

    One rmapi process at a time on the shared credential, as for every notebook step. A tick
    says something only when a day's delivery moved: its outcome and closed reason, no title.
    """

    def run_once() -> bool:
        try:
            run = service.run_due(principal_id)
        except Exception:
            _log_line({"event": "report_notebooks.run", "outcome": "run_failed"})
            return False
        if run.outcome not in ("idle", "waiting"):
            _log_line(
                {
                    "event": "report_notebooks.run",
                    "outcome": run.outcome,
                    "day": None if run.day is None else run.day.isoformat(),
                    "reason": run.reason,
                }
            )
        return True

    return IntervalStep(
        name="report_notebooks",
        event="report_notebooks",
        lock_key=MEETING_NOTEBOOKS_LOCK_KEY,
        interval_seconds=DEFAULT_CYCLE_POLL_SECONDS,
        run_once=run_once,
    )


def notebook_reads_log_fields(report: PullReport) -> dict[str, object]:
    """The pull's one line per run with anything due: due count and outcome counts."""
    return {
        "event": "notebook_reads.run",
        "due": report.due,
        "counts": dict(sorted(report.counts.items())),
    }


def notebook_reads_step(
    service: NotebookReadsPull, principal_id: str, seconds: int
) -> IntervalStep:
    """WP-RMNT-1: one bounded pull per interval under the notebook lock; never fails the plane.

    The lock is the delivery step's (`MEETING_NOTEBOOKS_LOCK_KEY`): one rmapi
    process at a time on the shared credential file, and a pull never overlaps
    a delivery. An unexpected error is one closed line (`notebook_reads.run`
    with `run_failed`) and the step reports failed.
    """

    def run_once() -> bool:
        try:
            report = service.run_due(principal_id)
        except Exception:
            _log_line({"event": "notebook_reads.run", "counts": {"run_failed": 1}})
            return False
        if report.due or report.counts:
            _log_line(notebook_reads_log_fields(report))
        return True

    return IntervalStep(
        name="notebook_reads",
        event="notebook_reads",
        lock_key=MEETING_NOTEBOOKS_LOCK_KEY,
        interval_seconds=seconds,
        run_once=run_once,
    )


def notebook_write_step(
    run: Callable[[str], WriteReport], name: str, principal_id: str, seconds: int
) -> IntervalStep:
    """WP-RMNT-2: one bounded write run (`notebook_append` or `notebook_summary`) per interval.

    Under the notebook lock (`MEETING_NOTEBOOKS_LOCK_KEY`), like the delivery and
    the pull: one rmapi process at a time, and a write never overlaps a pull.
    An unexpected error is one closed line (`{name}.run`, `run_failed`).
    """

    def run_once() -> bool:
        try:
            report = run(principal_id)
        except Exception:
            _log_line({"event": f"{name}.run", "counts": {"run_failed": 1}})
            return False
        if report.counts:
            _log_line({"event": f"{name}.run", "due": report.due, "counts": dict(report.counts)})
        return True

    return IntervalStep(
        name=name,
        event=name,
        lock_key=MEETING_NOTEBOOKS_LOCK_KEY,
        interval_seconds=seconds,
        run_once=run_once,
    )


def _notebook_write_steps(
    writer: NotebookWriter, settings: Settings, principal_id: str
) -> list[IntervalStep]:
    seconds = settings.notebook_writes_interval_seconds
    steps = []
    if settings.notebook_summary_insert_enabled:
        steps.append(
            notebook_write_step(writer.summary_due, "notebook_summary", principal_id, seconds)
        )
    if settings.notebook_append_enabled:
        steps.append(
            notebook_write_step(writer.append_due, "notebook_append", principal_id, seconds)
        )
    return steps


def standup_snapshots_step(
    service: StandupSnapshotIngest, principal_id: str, seconds: int
) -> IntervalStep:
    """WP-SUS-1: one bounded ingest pass per interval, under its own lock.

    Never fails the plane: an unexpected error is one closed line
    (`standup_snapshots.run` with `run_failed`) and the step reports failed.
    """

    def run_once() -> bool:
        try:
            report = service.run(principal_id)
        except Exception:
            _log_line({"event": "standup_snapshots.run", "counts": {"run_failed": 1}})
            return False
        _log_line({"event": "standup_snapshots.run", "counts": dict(sorted(report.counts.items()))})
        return True

    return IntervalStep(
        name="standup_snapshots",
        event="standup_snapshots",
        lock_key=STANDUP_SNAPSHOTS_LOCK_KEY,
        interval_seconds=seconds,
        run_once=run_once,
    )


def transcript_retry_step(sweep: TranscriptRetrySweep, seconds: int) -> IntervalStep:
    """FFX: one bounded transcript retry pass per interval, under its own lock.

    Never fails the plane: a folder's refusal or surprise is a count inside the
    pass, and an unexpected error is one closed line (`transcript_retry.run` with
    `run_failed` and the exception class name, never its message).
    The line carries outcome counts only: no folder name, title, path or text.
    """

    def run_once() -> bool:
        try:
            report = sweep.run()
        except Exception as error:  # the class name only: never the message
            _log_line(
                {
                    "event": "transcript_retry.run",
                    "counts": {"run_failed": 1},
                    "error": type(error).__name__,
                }
            )
            return False
        _log_line({"event": "transcript_retry.run", "counts": dict(sorted(report.counts.items()))})
        return True

    return IntervalStep(
        name="transcript_retry",
        event="transcript_retry",
        lock_key=TRANSCRIPT_RETRY_LOCK_KEY,
        interval_seconds=seconds,
        run_once=run_once,
    )


def pdi_admission_step(
    service: ProjectDocumentAdmission, principal_id: str, seconds: int
) -> IntervalStep:
    """WP-PDI-1: one bounded admission pass per interval, under its own lock.

    Never fails the plane: each unit's failure is isolated inside the pass, and an
    unexpected error is one closed line (`pdi_admission.run` with `run_failed`).
    """

    def run_once() -> bool:
        try:
            report = service.run(principal_id)
        except Exception:
            _log_line({"event": "pdi_admission.run", "counts": {"run_failed": 1}})
            return False
        _log_line({"event": "pdi_admission.run", "counts": dict(sorted(report.counts.items()))})
        return True

    return IntervalStep(
        name="pdi_admission",
        event="pdi_admission",
        lock_key=PDI_ADMISSION_LOCK_KEY,
        interval_seconds=seconds,
        run_once=run_once,
    )


#: WP-NIX-4: the steps that read the PDI corpus or call the Mac for it.
PDI_QUIET_STEPS: Final = frozenset(
    {
        "pdi_mirror",
        "pdi_extraction",
        "pdi_classification",
        "pdi_enrichment",
        "pdi_content_writer",
        "pdi_semantic",
        "pdi_relations",
    }
)


def quiet_pdi_steps[S](
    steps: list[S],
    quiet: QuietWindows,
    clock: Callable[[], datetime] = utc_now,
) -> list[S]:
    """WP-NIX-4: every PDI step skips a run that would start in a quiet window.

    The skip is one counts-only line (`<step>.run` with `quiet_window`) and
    counts as a run, so the step is due again at its next interval; every other
    step is returned unchanged.
    """
    if not quiet.windows:
        return steps

    def guarded(step: IntervalStep) -> IntervalStep:
        inner = step.run_once

        def run_once() -> bool:
            if quiet.active(clock()):
                _log_line({"event": f"{step.event}.run", "counts": {"quiet_window": 1}})
                return True
            return inner()

        return replace(step, run_once=run_once)

    return [
        guarded(step)  # type: ignore[misc]
        if isinstance(step, IntervalStep) and step.name in PDI_QUIET_STEPS
        else step
        for step in steps
    ]


def pdi_mirror_step(
    service: ProjectDocumentMirrors, principal_id: str, seconds: int
) -> IntervalStep:
    """WP-PDI-9: one bounded mirror reconciliation pass per interval, under its own lock.

    Never fails the plane: each root's failure is isolated inside the pass, and an
    unexpected error is one closed line (`pdi_mirror.run` with `run_failed`).
    """

    def run_once() -> bool:
        try:
            report = service.run(principal_id)
        except Exception:
            _log_line({"event": "pdi_mirror.run", "counts": {"run_failed": 1}})
            return False
        _log_line({"event": "pdi_mirror.run", "counts": dict(sorted(report.counts.items()))})
        return True

    return IntervalStep(
        name="pdi_mirror",
        event="pdi_mirror",
        lock_key=PDI_MIRROR_LOCK_KEY,
        interval_seconds=seconds,
        run_once=run_once,
    )


def pdi_extraction_step(
    service: ProjectDocumentExtraction, principal_id: str, seconds: int
) -> IntervalStep:
    """WP-PDI-10: one bounded extraction pass per interval, under its own lock.

    Never fails the plane: each document's failure is recorded on its job inside
    the pass, and an unexpected error is one closed line (`pdi_extraction.run`
    with `run_failed`).
    """

    def run_once() -> bool:
        try:
            report = service.run(principal_id)
        except Exception:
            _log_line({"event": "pdi_extraction.run", "counts": {"run_failed": 1}})
            return False
        _log_line({"event": "pdi_extraction.run", "counts": dict(sorted(report.counts.items()))})
        return True

    return IntervalStep(
        name="pdi_extraction",
        event="pdi_extraction",
        lock_key=PDI_EXTRACTION_LOCK_KEY,
        interval_seconds=seconds,
        run_once=run_once,
    )


def pdi_classification_step(
    service: ProjectDocumentClassification, principal_id: str, seconds: int
) -> IntervalStep:
    """WP-PDI-11: one bounded classification pass per interval, under its own lock.

    Never fails the plane: each document's failure is recorded on its job inside
    the pass, a sleeping model only defers the model stage, and an unexpected
    error is one closed line (`pdi_classification.run` with `run_failed`).
    """

    def run_once() -> bool:
        try:
            report = service.run(principal_id)
        except Exception:
            _log_line({"event": "pdi_classification.run", "counts": {"run_failed": 1}})
            return False
        _log_line(
            {"event": "pdi_classification.run", "counts": dict(sorted(report.counts.items()))}
        )
        return True

    return IntervalStep(
        name="pdi_classification",
        event="pdi_classification",
        lock_key=PDI_CLASSIFICATION_LOCK_KEY,
        interval_seconds=seconds,
        run_once=run_once,
    )


def pdi_enrichment_step(
    service: ProjectDocumentEnrichment, principal_id: str, seconds: int
) -> IntervalStep:
    """EIX-1: one bounded enrichment pass per interval, under its own lock.

    Never fails the plane: each document's failure is recorded on its job inside
    the pass, a sleeping model only defers the work, and an unexpected error is
    one closed line (`pdi_enrichment.run` with `run_failed`).
    """

    def run_once() -> bool:
        try:
            report = service.run(principal_id)
        except Exception:
            _log_line({"event": "pdi_enrichment.run", "counts": {"run_failed": 1}})
            return False
        _log_line({"event": "pdi_enrichment.run", "counts": dict(sorted(report.counts.items()))})
        return True

    return IntervalStep(
        name="pdi_enrichment",
        event="pdi_enrichment",
        lock_key=PDI_ENRICHMENT_LOCK_KEY,
        interval_seconds=seconds,
        run_once=run_once,
    )


def pdi_content_writer_step(
    service: ProjectDocumentContentWriter, principal_id: str, seconds: int
) -> IntervalStep:
    """WP-PDI-12: one bounded CONTENT writer pass per interval, under its own lock.

    Never fails the plane: each project's failure is recorded on its writer
    state with backoff inside the pass, and an unexpected error is one closed
    line (`pdi_content_writer.run` with `run_failed`).
    """

    def run_once() -> bool:
        try:
            report = service.run(principal_id)
        except Exception:
            _log_line({"event": "pdi_content_writer.run", "counts": {"run_failed": 1}})
            return False
        _log_line(
            {"event": "pdi_content_writer.run", "counts": dict(sorted(report.counts.items()))}
        )
        return True

    return IntervalStep(
        name="pdi_content_writer",
        event="pdi_content_writer",
        lock_key=PDI_CONTENT_WRITER_LOCK_KEY,
        interval_seconds=seconds,
        run_once=run_once,
    )


def pdi_semantic_step(
    service: ProjectDocumentSemanticIndex, principal_id: str, seconds: int
) -> IntervalStep:
    """WP-PDI-4: one bounded passage semantic index pass per interval, under its own lock.

    Never fails the plane: the model asleep is the pass outcome
    `model_unavailable` (recorded per project, the built index kept), and an
    unexpected error is one closed line (`pdi_semantic.run` with
    `run_failed`), so admission and every other step carry on. WP-PDI-13: that
    line names the failing `stage`, the `error` class and its closed `cause`
    (`failure_cause`: a SQLSTATE name, a model code, `timeout` or `internal`),
    and whether the failed pass was `recorded` on the state rows; never the
    error's message, which may quote a value.
    """

    def run_once() -> bool:
        try:
            report = service.run(principal_id)
        except SemanticPassFailedError as failure:
            _log_line(
                {
                    "event": "pdi_semantic.run",
                    "counts": {"run_failed": 1},
                    "stage": failure.stage,
                    "error": failure.error,
                    "cause": failure.cause,
                    "recorded": failure.recorded,
                }
            )
            return False
        except Exception as exc:
            _log_line(
                {
                    "event": "pdi_semantic.run",
                    "counts": {"run_failed": 1},
                    "stage": "step",
                    "error": type(exc).__name__[:64],
                    "cause": failure_cause(exc),
                    "recorded": False,
                }
            )
            return False
        _log_line(
            {
                "event": "pdi_semantic.run",
                "outcome": report.outcome,
                "model": report.model,
                "index_version": report.index_version,
                "projects": report.projects,
                "counts": dict(sorted(report.counts.items())),
            }
        )
        return True

    return IntervalStep(
        name="pdi_semantic",
        event="pdi_semantic",
        lock_key=PDI_SEMANTIC_LOCK_KEY,
        interval_seconds=seconds,
        run_once=run_once,
    )


def pdi_relations_step(
    service: ProjectDocumentRelationPass, principal_id: str, seconds: int
) -> IntervalStep:
    """WP-PDI-5: one bounded family and relation pass per interval, under its own lock.

    Never fails the plane: a failing project is recorded on its state row, and an
    unexpected error is one closed line (`pdi_relations.run` with `run_failed`).
    """

    def run_once() -> bool:
        try:
            report = service.run(principal_id)
        except Exception:
            _log_line({"event": "pdi_relations.run", "counts": {"run_failed": 1}})
            return False
        _log_line({"event": "pdi_relations.run", **relation_report_document(report)})
        return True

    return IntervalStep(
        name="pdi_relations",
        event="pdi_relations",
        lock_key=PDI_RELATIONS_LOCK_KEY,
        interval_seconds=seconds,
        run_once=run_once,
    )


def _slots(settings: Settings, *, event: str, poll_at: str, seconds_field: str) -> _Slots | None:
    """The plane's slots, or `None` (interval mode); slot mode logs one start-up line.

    The line names the slots and says whether the plane's `*_POLL_SECONDS` was
    set too, in which case it is unused (ruling S-1: `POLL_AT` wins).
    """
    slots = parse_poll_at(poll_at)
    if not slots:
        return None
    _log_line(
        {
            "event": f"{event}.schedule",
            "mode": "slots",
            "slots": [slot.strftime("%H:%M") for slot in slots],
            "timezone": settings.cycle_scheduler_timezone,
            "settle_seconds": settings.ingest_slot_settle_seconds,
            "max_confirms": settings.ingest_slot_max_confirms,
            "poll_seconds_set_but_unused": seconds_field in settings.model_fields_set,
        }
    )
    return _Slots(
        slots=slots,
        zone=ZoneInfo(settings.cycle_scheduler_timezone),
        settle_seconds=settings.ingest_slot_settle_seconds,
        max_confirms=settings.ingest_slot_max_confirms,
    )


def _run_cycles(args: argparse.Namespace) -> int:
    """Serve the cycles-plane steps (ADR-010 amendment; communications contract 19).

    Refused before an engine is built unless `MY_PA_CYCLE_SCHEDULER_ENABLED`,
    `MY_PA_COMMUNICATIONS_INGEST_ENABLED`, `MY_PA_PROJECT_REPORTS_INGEST_ENABLED`,
    `MY_PA_LOCAL_MODEL_ENABLED`, `MY_PA_MEETING_NOTEBOOKS_ENABLED`,
    `MY_PA_NOTEBOOK_READS_ENABLED`, `MY_PA_REPORT_NOTEBOOK_READS_ENABLED`,
    `MY_PA_NOTEBOOK_APPEND_ENABLED`,
    `MY_PA_NOTEBOOK_SUMMARY_INSERT_ENABLED`,
    `MY_PA_STANDUP_SNAPSHOTS_ENABLED`, `MY_PA_TRANSCRIPT_RETRY_ENABLED`,
    `MY_PA_ENTITY_LINKS_ENABLED`,
    `MY_PA_MAIL_PROJECT_LINKS_ENABLED`, `MY_PA_PREP_DISPATCH_REPORT_ENABLED`,
    `MY_PA_PREP_DISPATCH_ENABLED`,
    `MY_PA_PDI_ADMISSION_ENABLED`, `MY_PA_PDI_MIRROR_RECONCILE_ENABLED`,
    `MY_PA_PDI_EXTRACTION_ENABLED`, `MY_PA_PDI_CLASSIFICATION_ENABLED`,
    `MY_PA_PDI_CONTENT_WRITER_ENABLED`,
    `MY_PA_ENTITY_PROPOSALS_ENABLED` or `MY_PA_ENTITY_PROPOSALS_APPLY_ENABLED` is on. The
    Principal is the fixed local operator (`local_principal`): every remote OAuth client row is
    constrained to it, so it owns ChatLLM's cycles and the ingested
    communications. The daily begin step goes through a minimal
    `ApplicationService` -- the default composition already serves
    `reports.begin_cycle` -- with the audit sink on its own engine, as the
    gateway composes it. The ingestion poll writes no audit row
    (`bootstrap.communications_ingest`).
    """
    settings = load_settings()
    if not (
        settings.cycle_scheduler_enabled
        or settings.communications_ingest_enabled
        or settings.project_reports_ingest_enabled
        or settings.local_model_enabled
        or settings.meeting_notebooks_enabled
        or settings.report_notebooks_enabled
        or settings.daily_start_enabled
        or settings.notebook_reads_enabled
        or settings.report_notebook_reads_enabled
        or settings.notebook_append_enabled
        or settings.notebook_summary_insert_enabled
        or settings.standup_snapshots_enabled
        or settings.transcript_retry_enabled
        or settings.entity_links_enabled
        or settings.mail_project_links_enabled
        or settings.prep_dispatch_report_enabled
        or settings.prep_dispatch_enabled
        or settings.pdi_admission_enabled
        or settings.pdi_mirror_reconcile_enabled
        or settings.pdi_extraction_enabled
        or settings.pdi_classification_enabled
        or settings.pdi_enrichment_enabled
        or settings.pdi_content_writer_enabled
        or settings.entity_proposals_enabled
        or settings.entity_proposals_apply_enabled
    ):
        print("plane cycles disabled")
        return 2
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=30_000)
    engines = [engine]
    steps: list[SchedulerStep] = []
    try:
        if settings.cycle_scheduler_enabled:
            audit_engine = create_database_engine(
                settings.parsed_database_url(), statement_timeout_ms=30_000
            )
            engines.append(audit_engine)
            audit = SqlAlchemyAuditSink(audit_engine)

            def unit_of_work() -> SqlAlchemyUnitOfWork:
                return SqlAlchemyUnitOfWork(engine, audit=audit)

            runner = DailyCycleRunner(
                service=ApplicationService(
                    unit_of_work=unit_of_work, limits=settings.effective_limits()
                ),
                unit_of_work=unit_of_work,
                principal=local_principal(),
                clock=utc_now,
            )

            def run_for(business_date: date) -> bool:
                outcome = runner(business_date)
                _log_line(outcome.log_fields())
                return outcome.begun

            steps.append(
                DailyStep(zone=ZoneInfo(settings.cycle_scheduler_timezone), run_for=run_for)
            )
        if settings.communications_ingest_enabled:
            try:
                lifecycle = ingestion_lifecycle(settings, engine, eager=True)
            except FileWorkspaceRootError:
                print("plane cycles workspace_misconfigured")
                return 2
            steps.append(
                _comms_ingest_step(
                    lifecycle,
                    meeting_sync_applier(engine),
                    local_principal().principal_id,
                    settings.communications_ingest_poll_seconds,
                    _slots(
                        settings,
                        event="comms_ingest",
                        poll_at=settings.communications_ingest_poll_at,
                        seconds_field="communications_ingest_poll_seconds",
                    ),
                    communications_restatus(engine),
                    constraint_signal_sweep(engine)
                    if settings.constraint_signals_enabled
                    else None,
                )
            )
        if settings.project_reports_ingest_enabled:
            try:
                reports_lifecycle = project_reports_lifecycle(settings, engine, eager=True)
            except FileWorkspaceRootError:
                print("plane cycles workspace_misconfigured")
                return 2
            steps.append(
                _project_reports_step(
                    reports_lifecycle,
                    rederiver(engine),
                    local_principal().principal_id,
                    settings.project_reports_ingest_poll_seconds,
                    _slots(
                        settings,
                        event="project_reports_ingest",
                        poll_at=settings.project_reports_ingest_poll_at,
                        seconds_field="project_reports_ingest_poll_seconds",
                    ),
                )
            )
        steps.extend(vector_index_steps(settings, engine, local_principal().principal_id))
        steps.extend(entity_links_steps(settings, engine, local_principal().principal_id))
        steps.extend(mail_project_links_steps(settings, engine, local_principal().principal_id))
        steps.extend(entity_proposals_steps(settings, engine, local_principal().principal_id))
        steps.extend(entity_proposal_apply_steps(settings, engine, local_principal().principal_id))
        steps.extend(prep_extraction_steps(settings, engine, local_principal().principal_id))
        steps.extend(prep_grading_steps(settings, engine, local_principal().principal_id))
        steps.extend(prep_lessons_steps(settings, engine, local_principal().principal_id))
        steps.extend(prep_dispatch_report_steps(settings, engine, local_principal().principal_id))
        # The preps and the daily start wake by one account: one refused login stops both.
        refused: RefusedLogin = []
        mornings: list[DailyStart] = []
        steps.extend(
            prep_notebook_steps(
                settings,
                engine,
                local_principal().principal_id,
                PrepPorts(
                    refused=refused,
                    # Composed below. Without it the researchers belong to the morning until 6:45.
                    daily_done=lambda: any(one.research_done() for one in mornings),
                ),
            )
        )
        if settings.meeting_notebooks_enabled:
            # Review round 1, finding 10: a notebook composition failure disables
            # this step only (one closed line); the rest of the plane runs.
            notebooks: MeetingNotebookDelivery | None = None
            try:
                notebooks = meeting_notebook_delivery(settings, engine, log=_log_line, eager=True)
            except FileWorkspaceRootError:
                _log_line(
                    {"event": "meeting_notebooks.disabled", "reason": "workspace_misconfigured"}
                )
            except NotebookCompositionError as error:
                _log_line({"event": "meeting_notebooks.disabled", "reason": error.code})
            if notebooks is not None:
                steps.append(_meeting_notebooks_step(notebooks, local_principal().principal_id))
        if settings.daily_start_enabled:
            # Before the notebook's step, after the ingestion that it looks at.
            try:
                begins = daily_start(settings, engine, eager=True, refused=refused)
                mornings.append(begins)
            except FileWorkspaceRootError:
                _daily_start_disabled(engine, "workspace_misconfigured")
            except ValueError:
                # The account's own words may hold an address: only this is logged.
                _daily_start_disabled(engine, "account_refused")
            else:
                steps.append(daily_start_step(begins, local_principal().principal_id))
        if settings.report_notebooks_enabled:
            # A composition failure disables this step only, as for the Meetings' notebooks.
            try:
                daily = report_notebook_delivery(settings, engine, log=_log_line, eager=True)
            except FileWorkspaceRootError:
                _log_line(
                    {"event": "report_notebooks.disabled", "reason": "workspace_misconfigured"}
                )
            except NotebookCompositionError as error:
                _log_line({"event": "report_notebooks.disabled", "reason": error.code})
            except Exception:
                # An unusable report store or font file must not take the other steps with it.
                _log_line({"event": "report_notebooks.disabled", "reason": "composition_failed"})
            else:
                steps.append(report_notebooks_step(daily, local_principal().principal_id))
        if settings.notebook_reads_enabled or settings.report_notebook_reads_enabled:
            # One pull for both switches. WP-RMNT-1: after the delivery step, so a due
            # delivery goes first in a tick; a composition failure disables this step only.
            try:
                pull = notebook_reads_pull(settings, engine, log=_log_line, eager=True)
            except FileWorkspaceRootError:
                _log_line({"event": "notebook_reads.disabled", "reason": "workspace_misconfigured"})
            else:
                steps.append(
                    notebook_reads_step(
                        pull,
                        local_principal().principal_id,
                        settings.notebook_reads_interval_seconds,
                    )
                )
        if settings.notebook_append_enabled or settings.notebook_summary_insert_enabled:
            # WP-RMNT-2: after the pull, so a tick reads new ink before writing.
            try:
                writer = notebook_writer(settings, engine, log=_log_line, eager=True)
            except NotebookCompositionError as error:
                _log_line({"event": "notebook_writes.disabled", "reason": error.code})
            except FileWorkspaceRootError:
                _log_line(
                    {"event": "notebook_writes.disabled", "reason": "workspace_misconfigured"}
                )
            else:
                steps.extend(
                    _notebook_write_steps(writer, settings, local_principal().principal_id)
                )
        if settings.standup_snapshots_enabled:
            try:
                standup = standup_snapshot_ingest(settings, engine, eager=True)
            except FileWorkspaceRootError:
                _log_line(
                    {"event": "standup_snapshots.disabled", "reason": "workspace_misconfigured"}
                )
            else:
                steps.append(
                    standup_snapshots_step(
                        standup,
                        local_principal().principal_id,
                        settings.standup_snapshots_interval_seconds,
                    )
                )
        if settings.transcript_retry_enabled:
            try:
                retry = transcript_retry_sweep(settings, engine)
            except FileWorkspaceRootError:
                _log_line(
                    {"event": "transcript_retry.disabled", "reason": "workspace_misconfigured"}
                )
            else:
                steps.append(
                    transcript_retry_step(retry, settings.transcript_retry_interval_seconds)
                )
        if settings.pdi_admission_enabled:
            try:
                admission = project_document_admission(settings, engine, eager=True)
            except FileWorkspaceRootError:
                _log_line({"event": "pdi_admission.disabled", "reason": "workspace_misconfigured"})
            else:
                steps.append(
                    pdi_admission_step(
                        admission,
                        local_principal().principal_id,
                        settings.pdi_admission_poll_seconds,
                    )
                )
        if settings.pdi_mirror_reconcile_enabled:
            try:
                mirrors = project_document_mirrors(settings, engine, eager=True)
            except FileWorkspaceRootError:
                _log_line({"event": "pdi_mirror.disabled", "reason": "workspace_misconfigured"})
            else:
                steps.append(
                    pdi_mirror_step(
                        mirrors,
                        local_principal().principal_id,
                        settings.pdi_mirror_reconcile_seconds,
                    )
                )
        if settings.pdi_extraction_enabled:
            try:
                extraction = project_document_extraction(settings, engine, eager=True)
            except FileWorkspaceRootError:
                _log_line({"event": "pdi_extraction.disabled", "reason": "workspace_misconfigured"})
            else:
                steps.append(
                    pdi_extraction_step(
                        extraction,
                        local_principal().principal_id,
                        settings.pdi_extraction_seconds,
                    )
                )
        if settings.pdi_classification_enabled:
            steps.append(
                pdi_classification_step(
                    project_document_classification(settings, engine),
                    local_principal().principal_id,
                    settings.pdi_classification_seconds,
                )
            )
        if settings.pdi_enrichment_enabled:
            steps.append(
                pdi_enrichment_step(
                    project_document_enrichment(settings, engine),
                    local_principal().principal_id,
                    settings.pdi_enrichment_seconds,
                )
            )
        if settings.pdi_content_writer_enabled:
            try:
                content_writer = project_document_content_writer(settings, engine, eager=True)
            except FileWorkspaceRootError:
                _log_line(
                    {"event": "pdi_content_writer.disabled", "reason": "workspace_misconfigured"}
                )
            else:
                steps.append(
                    pdi_content_writer_step(
                        content_writer,
                        local_principal().principal_id,
                        settings.pdi_content_writer_seconds,
                    )
                )
        if pdi_semantic_composed(settings):
            steps.append(
                pdi_semantic_step(
                    semantic_passage_index(settings, engine),
                    local_principal().principal_id,
                    settings.pdi_semantic_seconds,
                )
            )
        if settings.pdi_relations_enabled:
            steps.append(
                pdi_relations_step(
                    relation_pass(settings, engine),
                    local_principal().principal_id,
                    settings.pdi_relations_seconds,
                )
            )
        steps = quiet_pdi_steps(
            steps,
            QuietWindows.parse(settings.pdi_quiet_windows, settings.pdi_quiet_timezone),
        )
        stop = threading.Event()
        _install_stop_handlers(stop)
        run = run_scheduler_steps(
            engine,
            steps=steps,
            stop=stop,
            clock=utc_now,
            log=_log_line,
            poll_seconds=(
                DEFAULT_CYCLE_POLL_SECONDS
                if args.poll_seconds == DEFAULT_POLL_SECONDS
                else args.poll_seconds
            ),
            max_iterations=1 if args.once else args.max_iterations,
        )
    finally:
        for built in engines:
            built.dispose()
    _report_cycles(run)
    return 0


def _run_publications(args: argparse.Namespace) -> int:
    """Apply sealed file publications (BWFP WP6), one worker at a time.

    A plane of its own because one large file can keep it for minutes, which would
    hold up every other step of `cycles`. The scheduler's session lock makes the
    second process of a restart or a rollout wait instead of working beside the
    first. The log has counts and an error's type, never a path or a publication's id.
    A stop is obeyed between two files.
    """
    settings = load_settings()
    if not (settings.files_publication_enabled and settings.files_workspace_is_composed()):
        print("plane publications disabled")
        return 2
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=30_000)
    engines = [engine]
    stop = threading.Event()
    try:
        try:
            work, own = file_publication_plane(
                settings, engine, name=issue_worker_owner(), stopping=stop.is_set
            )
        except FileWorkspaceRootError:
            print("plane publications workspace_misconfigured")
            return 2
        engines.append(own)
        principal_id = local_principal().principal_id

        def run_once() -> bool:
            try:
                moved = work(principal_id)
            except Exception as exc:
                _log_line(
                    {
                        "event": "file_publications.run",
                        "counts": {"run_failed": 1},
                        "error": type(exc).__name__,
                    }
                )
                return False
            if moved:
                _log_line({"event": "file_publications.run", "counts": {"moved": moved}})
            return True

        _install_stop_handlers(stop)
        run_scheduler_steps(
            engine,
            steps=[
                IntervalStep(
                    name="file_publications",
                    event="file_publications",
                    lock_key=FILE_PUBLICATIONS_LOCK_KEY,
                    interval_seconds=settings.files_publication_poll_seconds,
                    run_once=run_once,
                )
            ],
            stop=stop,
            clock=utc_now,
            log=_log_line,
            poll_seconds=float(settings.files_publication_poll_seconds),
            max_iterations=1 if args.once else args.max_iterations,
        )
    finally:
        for built in engines:
            built.dispose()
    print("plane        publications")
    return 0


def _schedule_refusal(args: argparse.Namespace, *, schedule_enabled: bool) -> str | None:
    """Why the `schedule` plane may not run in this process, or `None`.

    CPM Workbench S5b-2 contract sections 3.1 and 3.2: the plane is off unless
    `MY_PA_SCHEDULE_ENABLED` is on, and its lease must outlast the handler's
    240 s budget plus the 60 s parse reserve, because the handler cannot extend
    a lease. Decided before an engine is built, a job is claimed or a heartbeat
    is written; the message names the reason and nothing else.
    """
    if args.plane != "schedule":
        return None
    if not schedule_enabled:
        return "plane schedule disabled"
    if args.lease_seconds < SCHEDULE_MIN_LEASE_SECONDS:
        return f"plane schedule requires --lease-seconds >= {SCHEDULE_MIN_LEASE_SECONDS}"
    return None


def _run(args: argparse.Namespace) -> int:
    if args.plane == "reenrichment":
        return _run_reenrichment(args)
    if args.plane == "cycles":
        return _run_cycles(args)
    if args.plane == "publications":
        return _run_publications(args)
    settings = load_settings()
    refusal = _schedule_refusal(args, schedule_enabled=settings.schedule_enabled)
    if refusal is not None:
        print(refusal)
        return 2
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=30_000)
    plane, handler = _JOB_PLANES[args.plane]
    if args.plane == "schedule":
        # Schedule Scenarios S6-3 (contract section 15.8, S6-2-D12): the
        # series-match hook admits a decided match only while the plane is
        # effective; the scenario switch alone never starts a worker.
        handler = functools.partial(
            process_schedule_publication,
            scenario_plane_effective=(
                settings.schedule_enabled and settings.schedule_scenarios_enabled
            ),
            # P6 XER S7-3 (schedule XER import contract section 10.2): a `p6_*`
            # publication is processed only with both switches on, else its job
            # fails closed transient and nothing parses.
            p6_enabled=settings.schedule_enabled and settings.schedule_p6_enabled,
        )
    owner = issue_worker_owner()
    stop = threading.Event()
    _install_stop_handlers(stop)
    # Local/synthetic operation intentionally remains one partition. Entra mode
    # consumes the Principal already stamped on each queued row; no command-line
    # flag or request is allowed to name a Principal.
    principal_id = (
        local_principal().principal_id if settings.auth_mode is AuthMode.LOCAL_OPERATOR else None
    )
    heartbeat_principals: set[str] = {principal_id} if principal_id is not None else set()

    def heartbeat(*, stopped: bool = False) -> None:
        with engine.begin() as connection:
            if not stopped:
                heartbeat_principals.update(
                    str(value)
                    for value in connection.scalars(
                        select(plane.table.c.principal_id)
                        .where(
                            plane.table.c.state.in_([JobState.QUEUED.value, JobState.RUNNING.value])
                        )
                        .distinct()
                    )
                )
            for heartbeat_principal in heartbeat_principals:
                record_worker_heartbeat(
                    connection,
                    owner=owner,
                    principal_id=heartbeat_principal,
                    plane=args.plane,
                    stopped=stopped,
                )

    try:
        heartbeat()
        run = run_worker(
            engine,
            owner=owner,
            handler=handler,
            stop=stop,
            # Local mode is fixed to the process Principal. Entra mode is the
            # trusted global consumer described above; either way there is no
            # caller-controlled Principal argument.
            principal_id=principal_id,
            plane=plane,
            max_iterations=1 if args.once else args.max_iterations,
            lease_seconds=args.lease_seconds,
            poll_seconds=args.poll_seconds,
            heartbeat=heartbeat,
        )
    finally:
        heartbeat(stopped=True)
        engine.dispose()
    _report(owner, args.plane, run)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the my-pa worker.")
    subcommands = parser.add_subparsers(dest="command", required=True)

    run = subcommands.add_parser("run", help="claim and execute queued work")
    bound = run.add_mutually_exclusive_group()
    bound.add_argument("--once", action="store_true", help="do at most one iteration and exit")
    bound.add_argument(
        "--max-iterations",
        type=int,
        default=None,
        help="stop after this many iterations; omit to run until signalled",
    )
    run.add_argument(
        "--plane",
        choices=sorted(_PLANES),
        default="enrollment",
        help="which job plane to claim from; one process serves one plane",
    )
    run.add_argument("--lease-seconds", type=int, default=DEFAULT_LEASE_SECONDS)
    run.add_argument("--poll-seconds", type=float, default=DEFAULT_POLL_SECONDS)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Parse and dispatch.

    Dispatched by name rather than through a callable stored on the namespace,
    so that adding a subcommand without wiring it is a `match` that does not
    compile rather than an `AttributeError` at run time.
    """
    args = build_parser().parse_args(argv)
    match args.command:
        case "run":
            return _run(args)
        case unknown:  # pragma: no cover - argparse rejects an unknown command first
            raise SystemExit(f"unhandled command {unknown!r}")


if __name__ == "__main__":
    sys.exit(main())
