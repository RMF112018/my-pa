"""MPI-DDEP 08: the four logins of the meeting preparation, as statements. Nothing runs them here.

`role_statements` is what an operator runs, in one transaction, as the login that owns the schema,
and again when the readiness check says that a login lacks a right. It can be run twice. No password
is made or named: each is set by hand (`\\password`) and stands in a file that only its reader has.

What parts them is who may write `research_records`: the owner the approval, the controller the
requests, the reader what it found. The worker, who makes the prep, may write none of these, so
it cannot write what it is judged by. The trigger of that table refuses them any other kind, by
`research_role_members`. None of the four may change or delete a record, and who was taken out of
`research_role_members` is not put back by running this again.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

__all__ = ["LOGINS", "RIGHTS", "role_statements"]

LOGINS: Final = {
    "owner": "my_pa_prep_owner",
    "controller": "my_pa_prep_controller",
    "reader": "my_pa_prep_reader",
    "worker": "my_pa_prep_worker",
}
_RECORDS: Final = ("research_records", "research_role_members")
#: What a reading list is made of, and what the sources on it are: both logins of My PA open them.
_SOURCES: Final = (
    "communication_messages",
    "communication_participants",
    "constraint_categories",
    "entities",
    "entity_communication_methods",
    "meeting_attendees",
    "meeting_note_versions",
    "meeting_transcripts",
    "meetings",
    "project_constraint_parties",
    "project_constraints",
    "project_document_content_current",
    "project_document_content_objects",
    "project_document_content_passages",
    "project_document_content_states",
    "project_document_content_withheld",
    "project_document_content_writer_items",
    "project_document_current",
    "project_document_heads",
    "project_document_items",
    "project_document_kind_states",
    "project_document_mirror_bindings",
    "project_document_observations",
    "projects",
    "source_entity_links",
)
#: The controller also chooses what is put on the list.
_CHOICE: Final = (
    "communication_identifiers",
    "communication_mailbox_items",
    "communication_observations",
    "communication_status_conversations",
    "communication_status_messages",
    "communication_status_override_events",
    "communication_status_state",
    "ingest_coverage_windows",
    "ingest_sources",
    "meeting_prep_versions",
    "meeting_provider_bindings",
    "meeting_provider_review_marks",
    "meeting_series",
    "meeting_series_provider_bindings",
    "prep_dispatch_jobs",
    "research_exchanges",
    "smoke_fixture_retirements",
)
#: What the steps of the preparation read and never write. The three of the mail say which
#: addresses are the owner's own.
_READ: Final = (
    "communication_mailbox_items",
    "communication_observations",
    "constraint_categories",
    "entities",
    "managed_document_lifecycle_events",
    "managed_document_versions",
    "meeting_attachments",
    "meeting_attendees",
    "meeting_note_versions",
    "meeting_notebook_deliveries",
    "meeting_series",
    "meetings",
    "prep_enrollment_checks",
    "project_constraint_parties",
    "project_constraints",
    "projects",
    "smoke_fixture_retirements",
    "sources",
)
#: What they write under the worker's login: a new row here,
_ADDED: Final = (
    "meeting_history",
    "meeting_notebook_editions",
    "meeting_notebook_holds",
    "meeting_notebook_notices",
    "meeting_prep_versions",
    "meeting_write_requests",
    "notebook_upload_attempts",
    "prep_commit_locks",
    "prep_dispatch_jobs",
    "prep_items",
    "prep_notice_inbox",
    "prep_research_attempts",
    "prep_research_earlier",
    "prep_research_returns",
    "prep_runs",
    "prep_service_alerts",
    "prep_service_heartbeats",
    "prep_worker_runs",
    "prep_write_orders",
    "prep_write_receipts",
    "record_event_sequences",
    "record_events",
    "research_exchange_wakes",
    "research_exchanges",
)
#: a changed one or its lock here,
_CHANGED: Final = (
    "meeting_notebook_editions",
    "meeting_notebook_holds",
    "meeting_notebook_notices",
    "meeting_write_requests",
    "meetings",
    "notebook_upload_attempts",
    "prep_dispatch_jobs",
    "prep_notice_inbox",
    "prep_research_earlier",
    "prep_service_alerts",
    "prep_service_heartbeats",
    "prep_worker_runs",
    "prep_write_orders",
    "record_event_sequences",
    "research_exchange_wakes",
    "research_exchanges",
)
#: and these are taken away again.
_DELETED: Final = ("notebook_upload_attempts", "prep_commit_locks")
#: Held in SHARE mode while a prep is written (`prep_writes`), which PostgreSQL gives only to who
#: may change the table. The worker changes none of them.
_HELD: Final = (
    "constraint_categories",
    "entities",
    "project_constraint_parties",
    "project_constraints",
)
#: All that each login may do, table by table. Nothing is given for the whole schema, so a table
#: that a later migration makes is closed to them until it is named here.
RIGHTS: Final[Mapping[str, tuple[tuple[str, tuple[str, ...]], ...]]] = MappingProxyType(
    {
        "owner": (("SELECT", _RECORDS), ("INSERT", ("research_records",))),
        "controller": (
            ("SELECT", (*_RECORDS, *_SOURCES, *_CHOICE)),
            ("INSERT", ("research_records",)),
        ),
        "reader": (
            ("SELECT", (*_RECORDS, *_SOURCES, "prep_research_returns")),
            ("INSERT", ("research_records",)),
        ),
        "worker": (
            ("SELECT", tuple(sorted({*_RECORDS, *_READ, *_ADDED}))),
            ("INSERT", _ADDED),
            ("UPDATE", (*_CHANGED, *_HELD)),
            ("DELETE", _DELETED),
        ),
    }
)


def _tables(names: tuple[str, ...]) -> str:
    return ", ".join(f"knowledge.{name}" for name in names)


def role_statements(principal_id: str, logins: dict[str, str] | None = None) -> tuple[str, ...]:
    """`logins`: other names of the four parts, for a test."""
    names = LOGINS if logins is None else logins
    if re.fullmatch(r"[A-Za-z0-9_-]{1,80}", principal_id) is None:
        raise ValueError("not a principal id")
    if names.keys() != LOGINS.keys() or not all(
        re.fullmatch(r"[a-z][a-z0-9_-]{2,40}", name) for name in names.values()
    ):
        raise ValueError("four parts, each with a plain login name")
    said = []
    for part, name in names.items():
        said.append(
            f'DO $$ BEGIN CREATE ROLE "{name}" LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE'
            " NOREPLICATION NOBYPASSRLS;"
            " EXCEPTION WHEN duplicate_object OR unique_violation THEN NULL; END $$"
        )
        said.append(f'GRANT USAGE ON SCHEMA knowledge TO "{name}"')
        # What somebody gave it beside this is taken back, for any single column, too.
        said.append(f'REVOKE ALL ON ALL TABLES IN SCHEMA knowledge FROM "{name}"')
        said += [f'GRANT {right} ON {_tables(of)} TO "{name}"' for right, of in RIGHTS[part]]
        said.append(
            # Both names are plain words by the checks above.
            "INSERT INTO knowledge.research_role_members (principal_id, member, part)"  # noqa: S608
            f" SELECT '{principal_id}', '{name}', '{part}' WHERE NOT EXISTS (SELECT 1 FROM"
            f" knowledge.research_role_members WHERE principal_id = '{principal_id}'"
            f" AND member = '{name}')"
        )
    return tuple(said)
