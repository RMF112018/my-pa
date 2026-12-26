"""The one home of the capability and purpose families admitted after the files workspace revision.

Why this exists (SCOPE "pins and counts", row B4, phase P3). A migration test
at an older revision asserts that revision's spelled audit vocabulary equals
the domain's `Capability` set **minus** every name a later revision admitted.
Before this module each such test spelled the later names itself
(`declared -= {"meetings.provider.bind"}`), so every new capability family cost
one edit in each of them. Now a family is recorded here once, with the revision
that admits it, and each test subtracts `capabilities_admitted_after(<its own
revision>)`.

Scope: families admitted by revisions after `SINCE` (the files workspace
revision, `640aaacc78e8`). Earlier families keep their own frozen homes (for
example `files_workspace_vocabulary_contract.FILES_CAPABILITIES`,
`schedule_scenarios_vocabulary_contract.S63_CAPABILITIES`), which their tests
already import; they never change again.

`tests/schema/test_vocabulary_admissions.py` holds the table complete: the
newest revision's spelled capability set minus the `SINCE` revision's is
exactly the union of the rows, and each row's names are spelled in its own
revision. A new vocabulary revision therefore adds one row here, in the same
change. This is a helper module, not a test module: pytest does not collect it.

`PURPOSE_ADMISSIONS` is the purpose analogue (communications WP4 ruling R17):
an older revision's purpose test subtracts `purposes_admitted_after(<its own
revision>)` the same way, under the same scope and frozen-literal rules.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from tests import pins

#: The files workspace revision. Every row below is admitted after it.
SINCE: Final = "640aaacc78e8"

#: Family -> (the revision that admits it, its capability names). Frozen
#: literals copied from each revision, never derived from the enums they are
#: checked against.
CAPABILITY_ADMISSIONS: Final[Mapping[str, tuple[str, frozenset[str]]]] = MappingProxyType(
    {
        # Communications intelligence WP2-W3 (ADR-022): the provider-binding revision.
        "meetings_provider_bind": ("6418b57081c3", frozenset({"meetings.provider.bind"})),
        # Communications intelligence WP3b (ADR-022): the meeting sync staging revision.
        "meetings_provider_review_reconcile": (
            "61fafdfd2986",
            frozenset({"meetings.provider.reconcile", "meetings.provider.review"}),
        ),
        # P6 XER import S7-2: the schedule P6 revision admits the seven S7-4
        # names of contract section 10.1, ahead of the domain (see below).
        "schedule_p6": (
            "d8383150cf72",
            frozenset(
                {
                    "schedule_publications.import_p6",
                    "schedule_p6_fields.available",
                    "schedule_p6_fields.set_captured",
                    "schedule_p6_activities.list",
                    "schedule_p6_relationships.list",
                    "schedule_p6_calendars.list",
                    "schedule_p6_field_values.list",
                }
            ),
        ),
        # Communications intelligence WP4 (ADR-022): the communications search revision.
        "communications_reads": (
            "fa18ef3d9bc0",
            frozenset({"communications.coverage", "communications.read", "communications.search"}),
        ),
        # Project-report reads WP4P-S4: the read vocabulary revision. The domain
        # declares the names in the same change, so they are not ahead of it.
        "project_reports_reads": (
            "3b3373d8268e",
            frozenset(
                {
                    "project_reports.catalog",
                    "project_reports.compare",
                    "project_reports.coverage",
                    "project_reports.query",
                    "project_reports.record_history",
                }
            ),
        ),
        # Communications intelligence WP5-S1 (ADR-022): the Meeting context read
        # revision admits the name ahead of the domain, which declares it in WP5-S5.
        "meetings_context_read": ("859e93b47a21", frozenset({"meetings.context.read"})),
        # WP-MS3 (ADR-022 decision 15a): the mail status override revision. The
        # domain declares the names in the same change.
        "communications_status_overrides": (
            "e8c38d87a8c4",
            frozenset(
                {"communications.status.set_override", "communications.status.clear_override"}
            ),
        ),
        # WP-CEREF: the constraint external reference revision. The domain declares
        # those names in the same change.
        "constraint_external_refs": (
            "5c2d8e91a4b7",
            frozenset(
                {
                    "constraint_external_refs.list",
                    "constraint_external_refs.resolve",
                    "constraint_external_refs.bind",
                    "constraint_external_refs.unbind",
                }
            ),
        ),
        # WP-CSIG: the constraint signals revision. The domain declares these names in
        # the same change.
        "constraint_signals": (
            "b17c9e04a2f6",
            frozenset({"constraint_signals.list", "constraint_signals.review"}),
        ),
        # PREPLOOP WP1: the Meeting record revision. The domain declares those
        # names in the same change.
        "meeting_record": (
            "7e4b1c9d2a60",
            frozenset({"meetings.transcript.attach", "meetings.record.read"}),
        ),
        # WP-LMR-2: the semantic search revision. The domain declares the name in
        # the same change.
        "semantic_search": ("21384d55cef8", frozenset({"knowledge.semantic_search"})),
        # WP-SUS-2: the standup signals revision. The domain declares the names in
        # the same change.
        "standup_signals": (
            "cbec1fa7014e",
            frozenset({"standup_signals.pack", "standup_signals.list", "standup_signals.review"}),
        ),
        # PREPLOOP WP2/WP3: the prep runs and planner revision.
        "prep_runs_and_plans": (
            "9f3c7d2e5a18",
            frozenset({"prep.plan.read", "prep.plan.refine", "prep.run.submit", "prep.run.read"}),
        ),
        # PREPLOOP WP4: the prep grades and reviews revision.
        "prep_grades_and_reviews": (
            "4b8e1d6c2f90",
            frozenset(
                {
                    "prep.reviews.due",
                    "prep.review.lease",
                    "prep.review.packet.read",
                    "prep.review.submit",
                    "prep.review.disputes",
                    "prep.review.rule",
                    "prep.review.read",
                }
            ),
        ),
        # PREPLOOP WP5/WP6: the prep gaps and lessons revision.
        "prep_gaps_and_lessons": (
            "5c1e7a9d3b42",
            frozenset(
                {
                    "prep.gaps.due",
                    "prep.gaps.search",
                    "prep.gaps.report",
                    "prep.lessons.list",
                    "prep.lesson.veto",
                    "prep.trends.read",
                }
            ),
        ),
        # WP-RMNT-1: the notebook reads revision. The domain declares the names in
        # the same change.
        "notebook_transcription": (
            "e3b7a1c95d20",
            frozenset(
                {
                    "notebooks.transcription.pending",
                    "notebooks.transcription.pages",
                    "notebooks.transcription.submit",
                }
            ),
        ),
        # WP-ELR-2a: the entity link read revision. The domain declares the name
        # in the same change.
        "entity_links_read": ("e9c043e18778", frozenset({"knowledge.entity_links.read"})),
        # WP-PDI-3: the project-document reads revision. The domain declares the
        # names in the same change.
        "project_documents_reads": (
            "f7c3a9d1e2b4",
            frozenset(
                {
                    "project_documents.search",
                    "project_documents.read",
                    "project_documents.content_search",
                    "project_documents.family",
                    "project_documents.related",
                    "project_documents.changes",
                    "project_documents.coverage",
                    "project_documents.status",
                }
            ),
        ),
        # WP-CITE: the record citation read revision. The domain declares the
        # name in the same change.
        "records_cite": ("8775d17c3ec0", frozenset({"records.cite"})),
        # WP-NIX-2: the native register and corpus search revision. The domain
        # declares both names in the same change.
        "native_register": (
            "9d4e1b6a2c70",
            frozenset({"project_documents.register", "project_documents.corpus_search"}),
        ),
        # BWFP WP6: the bulk file publication revision.
        "file_publication": (
            "4e8d21b7c06f",
            frozenset(
                {
                    "files.publication.begin",
                    "files.publication.stage",
                    "files.publication.finalize",
                    "files.publication.status",
                    "files.publication.cancel",
                }
            ),
        ),
        # BWFP WP7: the observers' revision.
        "file_publication_observers": (
            "3013c0589d52",
            frozenset({"files.publication.monitor"}),
        ),
        # EIX-2: the enrichment reads revision.
        "pdi_enrichment_reads": (
            "3f2f8e7a54d9",
            frozenset({"project_documents.facts", "project_documents.document"}),
        ),
    }
)

#: Family -> (the revision that admits it, its purpose names), for the purpose
#: families admitted after `SINCE` (which is also the latest purpose revision
#: before them). Same rules as `CAPABILITY_ADMISSIONS`.
PURPOSE_ADMISSIONS: Final[Mapping[str, tuple[str, frozenset[str]]]] = MappingProxyType(
    {
        # P6 XER import S7-2: the new purpose names of contract section 10.1.
        "schedule_p6": (
            "d8383150cf72",
            frozenset({"schedule_p6_import", "schedule_p6_configuration"}),
        ),
        # Communications intelligence WP4 (ADR-022): the communications search revision.
        "communications_read": ("fa18ef3d9bc0", frozenset({"communications_read"})),
        # Project-report reads WP4P-S4: the read vocabulary revision.
        "project_reports_read": ("3b3373d8268e", frozenset({"project_reports_read"})),
        # WP-MS3 (ADR-022 decision 15a): the mail status override revision.
        "communications_status_authoring": (
            "e8c38d87a8c4",
            frozenset({"communications_status_authoring"}),
        ),
        # PREPLOOP WP1: the Meeting record revision.
        "meeting_record_read": ("7e4b1c9d2a60", frozenset({"meeting_record_read"})),
        # WP-LMR-2: the semantic search revision.
        "semantic_search_read": ("21384d55cef8", frozenset({"semantic_search_read"})),
        # WP-SUS-2: the standup signals revision.
        "standup_signals": (
            "cbec1fa7014e",
            frozenset({"standup_signals_read", "standup_signals_authoring"}),
        ),
        # PREPLOOP WP3: the prep runs and planner revision.
        "meeting_prep_planning": ("9f3c7d2e5a18", frozenset({"meeting_prep_planning"})),
        # PREPLOOP WP4: the prep grades and reviews revision.
        "meeting_prep_review": (
            "4b8e1d6c2f90",
            frozenset({"meeting_prep_review", "meeting_prep_review_authoring"}),
        ),
        # WP-PDI-3: the project-document reads revision.
        "project_documents_read": ("f7c3a9d1e2b4", frozenset({"project_documents_read"})),
        # BWFP WP6: the bulk file publication revision.
        "file_publication": (
            "4e8d21b7c06f",
            frozenset({"file_publication_read", "file_publication_authoring"}),
        ),
    }
)

#: The families whose names the schema admits ahead of the domain: the audit
#: vocabulary holds them while `Capability` and `Purpose` do not declare them
#: yet. A test comparing the newest frozen audit vocabulary with the domain
#: adds `admitted_ahead_of_the_domain(...)` instead of spelling the names.
#: `schedule_p6` left this set in S7-4a, the change that declares its names.
#: `meetings_context_read` left it in WP5-S5, the change that declares its name.
AHEAD_OF_THE_DOMAIN: Final[frozenset[str]] = frozenset()


def capabilities_admitted_after(revision: str) -> frozenset[str]:
    """Every recorded capability name a revision later than `revision` admits."""
    position = pins.ALEMBIC_CHAIN.index(revision)
    return frozenset().union(
        *(
            names
            for admitting, names in CAPABILITY_ADMISSIONS.values()
            if pins.ALEMBIC_CHAIN.index(admitting) > position
        )
    )


def purposes_admitted_after(revision: str) -> frozenset[str]:
    """Every recorded purpose name a revision later than `revision` admits."""
    position = pins.ALEMBIC_CHAIN.index(revision)
    return frozenset().union(
        *(
            names
            for admitting, names in PURPOSE_ADMISSIONS.values()
            if pins.ALEMBIC_CHAIN.index(admitting) > position
        )
    )


def admitted_ahead_of_the_domain(kind: str) -> frozenset[str]:
    """The `capability` or `purpose` names the schema admits and the domain does not yet."""
    table = {"capability": CAPABILITY_ADMISSIONS, "purpose": PURPOSE_ADMISSIONS}[kind]
    return frozenset().union(
        *(names for family, (_revision, names) in table.items() if family in AHEAD_OF_THE_DOMAIN)
    )
