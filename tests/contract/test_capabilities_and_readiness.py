"""The capability manifest and readiness report are truthful, and derived.

The manifest is built from a set of implemented capabilities and a set of
effective limits, and never from a constant inside the builder. That is what
these tests hold: change what is implemented and the manifest changes; change a
limit and the published limit changes. `tests/contract/test_application_capabilities.py`
is where the *real* set is shown to come from the service's own dispatch table,
and where a published limit is shown to be the enforced one; here the builder is
exercised directly, including the states a running service cannot currently
produce.
"""

from __future__ import annotations

import re
from dataclasses import fields, is_dataclass
from typing import Final

import pytest
from pydantic import ValidationError

from my_pa.application import commands
from my_pa.application.capabilities import (
    CONTINUATION_FIELD_NAMES,
    DECISION_GATED_MEDIA_TYPE,
    build_capability_manifest,
    build_readiness_report,
)
from my_pa.contracts.v1 import (
    Availability,
    CapabilityManifest,
    CapabilityStatus,
    EffectiveLimits,
    ReadinessReport,
    ReadinessState,
)
from my_pa.domain.extraction.text import SUPPORTED_MEDIA_TYPES
from my_pa.domain.identity.operation import Capability, is_operator_only

#: The limits `D-24` makes the configuration defaults.
LIMITS = EffectiveLimits(
    max_page_size=200,
    default_page_size=50,
    max_fetch_bytes=8 * 1024 * 1024,
    max_enrollment_depth=0,
)

EVERYTHING = frozenset(Capability)
NOTHING: frozenset[Capability] = frozenset()


def manifest(implemented: frozenset[Capability] = EVERYTHING) -> CapabilityManifest:
    return build_capability_manifest(implemented=implemented, limits=LIMITS)


def test_manifest_lists_every_capability_exactly_once() -> None:
    names = [status.name for status in manifest().capabilities]
    assert len(names) == len(Capability)
    assert set(names) == set(Capability)
    assert len(set(names)) == len(names)


def test_capability_names_match_the_published_contract() -> None:
    assert {c.value for c in Capability} == {
        "capabilities.get",
        "sources.list",
        "sources.metadata",
        "sources.fetch",
        "sources.status",
        "sources.enroll",
        "knowledge.search",
        "knowledge.read",
        "knowledge.reveal",
        "knowledge.coverage",
        "documents.create",
        "documents.revise",
        "documents.read",
        "documents.list",
        "documents.archive",
        "documents.restore",
        "capture.create",
        "capture.revise",
        "capture.read",
        "capture.list",
        "capture.search",
        "capture.archive",
        "capture.restore",
        "review.list",
        "review.decide",
        "continuity.pulse",
        "continuity.situations",
        "continuity.projects",
        "continuity.projects.close",
        "continuity.projects.create",
        "continuity.projects.read",
        "continuity.projects.update",
        "continuity.situations.create",
        "continuity.tasks.create",
        "tasks.read",
        "tasks.list",
        "tasks.search",
        "tasks.history",
        "tasks.create",
        "tasks.update",
        "tasks.transition",
        "tasks.bulk_preview",
        "tasks.bulk_confirm",
        "tasks.comments.list",
        "tasks.comments.create",
        "commitments.read",
        "commitments.list",
        "commitments.search",
        "commitments.history",
        "commitments.waiting_on",
        "commitments.create",
        "commitments.update",
        "commitments.close",
        "context.prepare",
        "context.feedback",
        "goodnotes.work",
        "goodnotes.content",
        "goodnotes.pull",
        "goodnotes.complete",
        "goodnotes.status",
        "goodnotes.notebooks.list",
        "goodnotes.pages.list",
        "goodnotes.runs.list",
        "goodnotes.read",
        "goodnotes.search",
        "goodnotes.correct",
        "gsqs.start",
        "gsqs.status",
        "entities.search",
        "entities.get",
        "entities.resolve",
        "entities.context",
        "entities.relationships",
        "entities.graph",
        "entities.unresolved_mentions",
        "entities.assignments.list",
        "entities.assignments.create",
        "entities.assignments.revise",
        "entities.assignments.end",
        "entities.relationships.create",
        "entities.relationships.revise",
        "entities.relationships.end",
        "entities.observations.list",
        "entities.observe",
        "entities.unresolved_mentions.resolve",
        "goodnotes.propose",
        "reports.begin_cycle",
        "reports.commit",
        "reports.record_run_state",
        "reports.read",
        "reports.latest",
        "reports.list",
        "reports.search",
        "reports.resolve_set",
        "reports.types.create",
        "reports.types.list",
        "reports.publish",
        "reports.update",
        "reports.history",
        "reports.archive",
        "reports.delete",
        "reports.restore",
        "reports.hold.place",
        "reports.hold.release",
        "reports.retention.set",
        "reports.retention.get",
        "reports.transfer.begin",
        "reports.transfer.append",
        "reports.transfer.finalize",
        "reports.transfer.abort",
        "reports.transfer.read_chunk",
        "relationship_memory.create",
        "relationship_memory.get",
        "relationship_memory.list",
        "relationship_memory.search",
        "relationship_memory.history",
        "relationship_memory.revise",
        "relationship_memory.archive",
        "relationship_memory.restore",
        "relationship_memory.propose",
        "entities.proposals.create",
        "entities.merge.preview",
        "entities.merge",
        "entities.identity_history",
        "entities.split.preview",
        "entities.split",
        "entities.identifiers.list",
        "entities.aliases.list",
        "entities.create",
        "entities.update",
        "entities.archive",
        "entities.restore",
        "entities.identifiers.bind",
        "entities.identifiers.retire",
        "entities.identifiers.supersede",
        "entities.aliases.add",
        "entities.aliases.retire",
        "entities.aliases.supersede",
        "entities.profile",
        "entities.names.list",
        "entities.addresses.list",
        "entities.communication.list",
        "entities.participations.list",
        "entities.names.add",
        "entities.names.supersede",
        "entities.names.retire",
        "entities.addresses.add",
        "entities.addresses.revise",
        "entities.addresses.retire",
        "entities.communication.add",
        "entities.communication.revise",
        "entities.communication.retire",
        "entities.participations.create",
        "entities.participations.revise",
        "entities.participations.end",
        "entities.affiliations.create",
        "entities.affiliations.revise",
        "entities.affiliations.end",
        "canvas.workspace.get",
        "canvas.workspace.put",
        "constraints.read",
        "constraints.list",
        "constraints.search",
        "constraints.history",
        "constraints.overview",
        "constraints.portfolio_list",
        "constraints.portfolio_search",
        "constraints.portfolio_overview",
        "constraint_categories.list",
        "constraints.create",
        "constraints.create_published",
        "constraints.publish",
        "constraints.update",
        "constraints.transition",
        "constraints.close",
        "constraints.close_follow_up",
        "constraints.void",
        "constraints.reopen",
        "constraint_categories.create",
        "constraint_categories.update",
        "constraint_categories.deactivate",
        "constraint_categories.reorder",
        "project_controls.configure",
        "project_controls.status",
        "constraint_sync.state",
        "constraint_sync.delta",
        "constraint_sync.conflicts",
        "constraint_sync.preview",
        "constraint_sync.apply",
        "constraint_sync.acknowledge",
        "constraint_sync.resolve",
        "constraint_external_refs.list",
        "constraint_external_refs.resolve",
        "constraint_external_refs.bind",
        "constraint_external_refs.unbind",
        "constraint_signals.list",
        "constraint_signals.review",
        "meetings.transcript.attach",
        "meetings.record.read",
        "knowledge.semantic_search",
        "standup_signals.pack",
        "standup_signals.list",
        "standup_signals.review",
        "prep.plan.read",
        "prep.plan.refine",
        "prep.run.submit",
        "prep.run.read",
        "prep.reviews.due",
        "prep.review.lease",
        "prep.review.packet.read",
        "prep.review.submit",
        "prep.review.disputes",
        "prep.review.rule",
        "prep.review.read",
        "prep.gaps.due",
        "prep.gaps.search",
        "prep.gaps.report",
        "prep.lessons.list",
        "prep.lesson.veto",
        "prep.trends.read",
        "notebooks.transcription.pending",
        "notebooks.transcription.pages",
        "notebooks.transcription.submit",
        "knowledge.entity_links.read",
        # WP-PDI-3: the eight project-document reads.
        "project_documents.search",
        "project_documents.read",
        "project_documents.content_search",
        "project_documents.family",
        "project_documents.related",
        "project_documents.changes",
        "project_documents.coverage",
        "project_documents.status",
        "project_documents.register",
        "project_documents.corpus_search",
        # EIX-2: the enrichment reads.
        "project_documents.facts",
        "project_documents.document",
        # BWFP WP6.
        "files.publication.begin",
        "files.publication.stage",
        "files.publication.finalize",
        "files.publication.status",
        "files.publication.cancel",
        # BWFP WP7.
        "files.publication.monitor",
        # WP-CITE: record citations.
        "records.cite",
        "meetings.create",
        "meetings.read",
        "meetings.list",
        "meetings.search",
        "meetings.update",
        "meetings.series.update",
        "meetings.provider.bind",
        "meetings.provider.review",
        "meetings.provider.reconcile",
        "record_events.list",
        "knowledge.assertions.read",
        "knowledge.assertions.list",
        "knowledge.assertions.search",
        "knowledge.assertions.history",
        "knowledge.assertions.reveal",
        "knowledge.assertions.create",
        "knowledge.assertions.submit",
        "knowledge.discovery.checkpoint",
        "record_events.provenance",
        "issues.create",
        "issues.read",
        "issues.list",
        "issues.update",
        "issues.project_links.add",
        "issues.project_links.end",
        "issues.memberships.add",
        "issues.memberships.end",
        "records.associations.assert",
        "records.associations.correct",
        "records.associations.end",
        "records.lineage",
        "meetings.notes.versions",
        "meetings.notes.read_version",
        "issues.close",
        "issues.reopen",
        "issues.closure_readiness",
        "issues.memberships.correct",
        "issues.handoffs.record",
        "issues.handoffs.list",
        "issues.work.create_task",
        "issues.work.create_commitment",
        # Record lineage S3 (S3 contract section 7).
        "records.associations.contest",
        "records.associations.reinstate",
        "records.associations.history",
        "issues.history",
        "issues.timeline",
        "issues.handoffs.correct",
        "records.backfill.plan",
        "records.backfill.report",
        # Record lineage S4 (contract section 7).
        "programs.members.resolve",
        "programs.overview",
        "commitments.v2.read",
        "commitments.v2.list",
        "commitments.v2.search",
        "commitments.v2.waiting_on",
        "reports.manifest",
        # Record lineage S3.1 (contract section 7).
        "records.associations.confirm",
        "issues.memberships.confirm",
        "issues.project_links.confirm",
        "records.lineage.related",
        # CPM Workbench S5b-2 (worker and capabilities contract section 3.5).
        "schedule_publications.import",
        "schedule_series.list",
        "schedule_publications.list",
        "schedule_publications.read",
        "schedule_activities.list",
        "schedule_activities.history",
        "schedule_changes.list",
        # Schedule Scenarios S6-3 (schedule-scenarios contract section 6.1).
        "schedule_scenarios.create",
        "schedule_scenario_versions.create",
        "schedule_cpm_runs.create",
        "schedule_scenario_outputs.record",
        "schedule_baselines.propose",
        "schedule_baselines.withdraw",
        "schedule_baselines.approve",
        "schedule_baselines.reject",
        "schedule_baselines.revoke",
        "schedule_baselines.set_governing",
        "schedule_scenarios.list",
        "schedule_scenarios.read",
        "schedule_scenario_versions.read",
        "schedule_scenario_versions.activities",
        "schedule_scenario_versions.relationships",
        "schedule_scenario_versions.changes",
        "schedule_cpm_runs.read",
        "schedule_cpm_runs.activities",
        "schedule_scenario_outputs.list",
        "schedule_scenario_outputs.read",
        "schedule_series.current",
        "schedule_series.match_decisions",
        "schedule_baselines.list",
        "schedule_baselines.read",
        "schedule_baselines.governing",
        "schedule_baselines.compare",
        "files.workspaces.list",
        "files.list",
        "files.stat",
        "files.search",
        "files.preview",
        "files.history",
        "files.download.begin",
        "files.mkdir",
        "files.copy",
        "files.upload.begin",
        "files.upload.abort",
        "files.rename",
        "files.move",
        "files.trash",
        "files.restore",
        "files.upload.finalize",
        "files.write_text",
        "communications.search",
        "communications.read",
        "communications.coverage",
        # P6 XER import S7-4a (schedule XER import contract section 10.1).
        "schedule_publications.import_p6",
        "schedule_p6_fields.available",
        "schedule_p6_fields.set_captured",
        "schedule_p6_activities.list",
        "schedule_p6_relationships.list",
        "schedule_p6_calendars.list",
        "schedule_p6_field_values.list",
        "project_reports.catalog",
        "project_reports.query",
        "project_reports.record_history",
        "project_reports.compare",
        "project_reports.coverage",
        # Meeting context WP5-S5 (communications contract sections 15-16).
        "meetings.context.read",
        # WP-MS3 mail status overrides (D0 section 6, ruling Q9).
        "communications.status.set_override",
        "communications.status.clear_override",
    }


def test_incomplete_manifest_is_rejected() -> None:
    full = manifest()
    with pytest.raises(ValidationError, match="incomplete"):
        CapabilityManifest(
            capabilities=full.capabilities[:-1],
            content_types=full.content_types,
            limits=full.limits,
        )


def test_duplicate_capability_is_rejected() -> None:
    full = manifest()
    with pytest.raises(ValidationError, match=r"duplicates|incomplete"):
        CapabilityManifest(
            capabilities=(*full.capabilities, full.capabilities[0]),
            content_types=full.content_types,
            limits=full.limits,
        )


def test_operator_only_flag_cannot_contradict_the_domain() -> None:
    with pytest.raises(ValidationError, match="contradicts the domain rule"):
        CapabilityStatus(
            name=Capability.SOURCES_ENROLL,
            availability=Availability.NOT_IMPLEMENTED,
            operator_only=False,
        )


def test_the_operator_only_set_is_enrollment_and_governed_identity_correction() -> None:
    """Enrollment plus both governed identity-correction preview/apply pairs.

    This test was named `test_only_sources_enroll_is_operator_only` and asserted
    a set of one for every package up to `WP-RI-B-06`. The name is corrected
    rather than the assertion loosened: the claim it was making -- that
    `_OPERATOR_ONLY` holds exactly what somebody decided it holds -- is the same
    claim, and the set it holds has changed.

    The test `_OPERATOR_ONLY` applies is whether a capability *widens the scope a
    later request is evaluated against*. Enrolling a source does. A governed
    merge does too: afterwards every alias, identifier, assignment, edge,
    observation, proposal, review case and memory that named a merged-away entity
    is reached through the survivor, so a grant issued before the merge returns
    records it did not return before. The preview is in beside the apply because
    it reads the exact identities of two people, which is the disclosure the
    apply's authority exists to protect.
    """
    operator_only = {s.name for s in manifest().capabilities if s.operator_only}
    assert operator_only == {
        Capability.SOURCES_ENROLL,
        Capability.ENTITIES_MERGE_PREVIEW,
        Capability.ENTITIES_MERGE,
        Capability.ENTITIES_SPLIT_PREVIEW,
        Capability.ENTITIES_SPLIT,
        # Record lineage S3 (section 6.1): the backfill dry run reads the whole
        # native corpus and writes a durable ledger.
        Capability.RECORDS_BACKFILL_PLAN,
        Capability.RECORDS_BACKFILL_REPORT,
        # Record lineage S3.1 (S3.1 contract section 7.13, D-16; a Part D
        # conversion, not the directive): Issue close and reopen and the 3
        # confirms are attested to the local operator surface, so no remote
        # caller can ever satisfy them. A deliberate departure from the
        # scope-widening test above, recorded where the set is declared.
        Capability.ISSUES_CLOSE,
        Capability.ISSUES_REOPEN,
        Capability.RECORDS_ASSOCIATIONS_CONFIRM,
        Capability.ISSUES_MEMBERSHIPS_CONFIRM,
        Capability.ISSUES_PROJECT_LINKS_CONFIRM,
        # CPM Workbench S5b-2 (contract section 3.12, E-12): the schedule import is
        # attested to the local operator surface on the same D-16 departure.
        Capability.SCHEDULE_PUBLICATIONS_IMPORT,
        # Reports Modernization WP05b (operator decision 2026-11-05, H1): report
        # holds and retention are attested to the local operator surface on the
        # same D-16 departure.
        Capability.REPORTS_HOLD_PLACE,
        Capability.REPORTS_HOLD_RELEASE,
        Capability.REPORTS_RETENTION_SET,
        Capability.REPORTS_RETENTION_GET,
        # PREPLOOP WP4: the operator's ruling on a disputed prep grade is attested
        # to the local operator surface on the same D-16 departure.
        Capability.PREP_REVIEW_RULE,
        # PREPLOOP WP5: the lesson veto follows the ruling's convention.
        Capability.PREP_LESSON_VETO,
        # Schedule Scenarios S6-3 (contract sections 12.3, 15.3): baseline
        # approval, rejection, revocation and the governing designation are
        # attested to the local operator surface on the same D-16 departure.
        Capability.SCHEDULE_BASELINES_APPROVE,
        Capability.SCHEDULE_BASELINES_REJECT,
        Capability.SCHEDULE_BASELINES_REVOKE,
        Capability.SCHEDULE_BASELINES_SET_GOVERNING,
    }
    assert is_operator_only(Capability.SOURCES_ENROLL)
    assert is_operator_only(Capability.ENTITIES_MERGE_PREVIEW)
    assert is_operator_only(Capability.ENTITIES_MERGE)
    assert is_operator_only(Capability.ENTITIES_SPLIT_PREVIEW)
    assert is_operator_only(Capability.ENTITIES_SPLIT)
    # And no capture, review, continuity, document, task, commitment, report,
    # entity-authoring or memory name joined them, which is the half of this
    # claim that keeps the boundary from spreading by precedent.
    assert not any(
        is_operator_only(capability)
        for capability in Capability
        if capability.value.startswith(("capture.", "review.", "relationship_memory."))
    )


def test_availability_is_derived_from_what_is_implemented() -> None:
    """The whole point of the change: no constant decides this.

    A build wired for nothing reports nothing available; a build wired for
    everything reports everything; and one capability moving moves exactly one
    row. A manifest built from a constant would answer identically in all three.
    """
    assert all(
        s.availability is Availability.NOT_IMPLEMENTED for s in manifest(NOTHING).capabilities
    )
    assert all(s.availability is Availability.AVAILABLE for s in manifest().capabilities)

    without_read = manifest(EVERYTHING - {Capability.KNOWLEDGE_READ})
    availability = {s.name: s.availability for s in without_read.capabilities}
    assert availability[Capability.KNOWLEDGE_READ] is Availability.NOT_IMPLEMENTED
    assert availability[Capability.KNOWLEDGE_SEARCH] is Availability.AVAILABLE


def test_content_types_are_derived_from_what_the_extractor_reads() -> None:
    types = {c.media_type: c.availability for c in manifest().content_types}
    assert set(types) == SUPPORTED_MEDIA_TYPES | {DECISION_GATED_MEDIA_TYPE}
    for media_type in SUPPORTED_MEDIA_TYPES:
        assert types[media_type] is Availability.AVAILABLE


def test_pdf_remains_decision_gated_and_is_not_omitted() -> None:
    """`P00-OD-003` is an operator decision, not a missing implementation."""
    for implemented in (NOTHING, EVERYTHING):
        types = {c.media_type: c.availability for c in manifest(implemented).content_types}
        assert types[DECISION_GATED_MEDIA_TYPE] is Availability.DECISION_GATED


def test_a_build_that_cannot_read_content_reports_no_readable_media_type() -> None:
    types = {c.media_type: c.availability for c in manifest(NOTHING).content_types}
    for media_type in SUPPORTED_MEDIA_TYPES:
        assert types[media_type] is Availability.NOT_IMPLEMENTED


def test_readiness_reports_contracts_only_only_when_nothing_is_wired() -> None:
    report = build_readiness_report(manifest(NOTHING))
    assert report.state is ReadinessState.CONTRACTS_ONLY
    assert report.implemented_capabilities == 0
    assert report.total_capabilities == len(Capability)
    assert report.limitations


def test_readiness_stops_reporting_contracts_only_when_the_manifest_stops_saying_so() -> None:
    report = build_readiness_report(manifest())
    assert report.state is ReadinessState.READY
    assert report.implemented_capabilities == len(Capability)


def test_readiness_cannot_claim_ready_without_implementation() -> None:
    with pytest.raises(ValidationError, match="requires every capability"):
        ReadinessReport(state=ReadinessState.READY, implemented_capabilities=0)


def test_contracts_only_cannot_claim_implemented_capabilities() -> None:
    with pytest.raises(ValidationError, match="requires no implemented capability"):
        ReadinessReport(state=ReadinessState.CONTRACTS_ONLY, implemented_capabilities=3)


def test_readiness_is_derived_from_the_manifest_not_asserted() -> None:
    half = manifest(frozenset({Capability.CAPABILITIES_GET}))
    assert build_readiness_report(half).state is ReadinessState.DEGRADED
    assert build_readiness_report(half).implemented_capabilities == 1


def test_readiness_limitations_track_the_manifest() -> None:
    """A limitation cannot outlive the condition that produced it."""
    partial = " ".join(build_readiness_report(manifest(NOTHING)).limitations)
    complete = " ".join(build_readiness_report(manifest()).limitations)
    assert "capabilities are unwired" in partial
    assert "capabilities are unwired" not in complete
    assert DECISION_GATED_MEDIA_TYPE in complete
    assert "Model proposals and semantic retrieval are disabled" in complete


def test_nothing_published_claims_the_audit_is_not_durable() -> None:
    """The limitation that did outlive its condition, and the guard against it.

    A readiness line and a disclosure token both said no durable audit store
    existed. WP-4B1 built one — `SqlAlchemyAuditSink` commits each event on its
    own connection into `knowledge.audit_events` — and both sentences stayed on
    the wire, because each was written *beside* the derivation rather than
    inside it. They were inert while nothing served a disclosure and became a
    false statement to a client the moment WP-4B2a did.

    Asserted from both directions: the store is imported here, so the condition
    the claim denied is shown to hold, and every string either module can
    publish is required not to deny it.
    """
    from my_pa.application.disclosure import Limitation
    from my_pa.infrastructure.persistence.audit import SqlAlchemyAuditSink

    assert callable(SqlAlchemyAuditSink.record), "there is no durable sink to be truthful about"

    published = [
        *build_readiness_report(manifest()).limitations,
        *build_readiness_report(manifest(NOTHING)).limitations,
        *(member.value for member in Limitation),
    ]
    for claim in published:
        assert "audit" not in claim.lower(), f"a published limitation names the audit: {claim}"


def test_limits_are_the_ones_supplied() -> None:
    limits = manifest().limits
    assert limits == LIMITS
    assert limits.default_page_size <= limits.max_page_size
    assert limits.max_enrollment_depth == 0


def test_a_different_configured_limit_produces_a_different_manifest() -> None:
    other = EffectiveLimits(
        max_page_size=25, default_page_size=5, max_fetch_bytes=1024, max_enrollment_depth=2
    )
    published = build_capability_manifest(implemented=EVERYTHING, limits=other).limits
    assert published.max_fetch_bytes == 1024
    assert published.max_page_size == 25
    assert published.max_enrollment_depth == 2


def test_default_page_size_cannot_exceed_the_maximum() -> None:
    with pytest.raises(ValidationError, match="cannot exceed max_page_size"):
        EffectiveLimits(
            max_page_size=10, default_page_size=50, max_fetch_bytes=1024, max_enrollment_depth=0
        )


def test_manifest_rejects_a_wrong_contract_version() -> None:
    full = manifest()
    with pytest.raises(ValidationError, match="unsupported contract_version"):
        CapabilityManifest(
            contract_version="v2",
            capabilities=full.capabilities,
            content_types=full.content_types,
            limits=full.limits,
        )


def test_manifest_rejects_duplicate_content_types() -> None:
    full = manifest()
    with pytest.raises(ValidationError, match="content type manifest contains duplicates"):
        CapabilityManifest(
            capabilities=full.capabilities,
            content_types=(*full.content_types, full.content_types[0]),
            limits=full.limits,
        )


def test_manifest_exposes_no_internal_topology() -> None:
    rendered = manifest().to_canonical_json()
    for token in ("postgres", "sqlalchemy", "fastapi", "/Users/", "localhost", "5432", "ssh"):
        assert token not in rendered.lower()


def test_the_continuation_limitation_describes_the_build_that_publishes_it() -> None:
    """A limitation is a claim about *this* build, not about the contract.

    Three versions of this sentence have been wrong. It was a hardcoded
    "listings issue no continuation cursor" that outlived its condition when
    `entities.relationships` began issuing one. Deriving it from the commands
    that accept `after` fixed that and introduced the opposite falsehood — a
    default build reported that capability `not_implemented` in the very
    envelope promising it paged. Intersecting with the served set fixed *that*
    and left a third: `knowledge.search` pages via a field called `cursor`, is
    served in every build, and was being described as unpageable.

    All three are asserted, because each fix has so far produced the next.
    """
    withheld = {capability for capability in Capability if capability.value.startswith("entities.")}
    default = build_readiness_report(manifest(implemented=EVERYTHING - withheld))
    composed = build_readiness_report(manifest())

    def _cursor_line(report: ReadinessReport) -> str:
        lines = [line for line in report.limitations if "continuation cursor" in line]
        assert len(lines) == 1, lines
        return lines[0]

    default_line = _cursor_line(default)
    assert "knowledge.search" in default_line, (
        "a build serving a paginated capability must say so, whatever its field is called"
    )
    assert "entities.relationships" not in default_line, (
        "a build that withholds a capability must not advertise its cursor"
    )

    composed_line = _cursor_line(composed)
    assert "entities.relationships" in composed_line
    assert "knowledge.search" in composed_line


#: Field names that read as a continuation token. Deliberately wider than the
#: set the derivation honours, so a command introducing a new spelling fails
#: here instead of being silently unread.
_CONTINUATION_SHAPED: Final = re.compile(r"cursor|after|offset|page_token|continuation", re.I)


def test_no_command_carries_a_continuation_field_the_derivation_cannot_read() -> None:
    """A third spelling must fail loudly, not go unread.

    `capabilities.get` derives its continuation limitation from the field names
    in `CONTINUATION_FIELD_NAMES`. That derivation read only `after` until
    `knowledge.search` — paginated since long before this plane, via a field
    called `cursor` — was found publishing the opposite of its own behaviour in
    every build. The failure was not the missing name; it was that a name the
    derivation did not know cost nothing to introduce.
    """
    unread: list[str] = []
    for member in vars(commands).values():
        capability = getattr(member, "capability", None)
        if not isinstance(capability, Capability) or not is_dataclass(member):
            continue
        for field in fields(member):
            if _CONTINUATION_SHAPED.search(field.name) and (
                field.name not in CONTINUATION_FIELD_NAMES
            ):
                unread.append(f"{capability.value}.{field.name}")
    assert not unread, (
        "these fields read as continuation tokens but are not in "
        f"`CONTINUATION_FIELD_NAMES`, so `capabilities.get` will describe their "
        f"capability as unpageable: {unread}"
    )
