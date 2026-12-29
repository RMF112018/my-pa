"""MPI-DDEP SI-03/SI-04: what the prep dispatcher reads of My PA itself. It writes nothing.

`SqlNativePrep` reads the stored preps of a Meeting. It has no way to write: every submit is
refused, and the dispatcher does not get that far (`CommitOutcome.HEAD_NOT_PROTECTED`). The
write is `application.prep_write`.

`SqlOpenItemRegister` reads the open Constraints of one project, straight from their rows.
Each becomes one item with its own place: what the row says, in one fixed form. A brief is
compared with that, and never the other way round. **"Nothing there" is told apart from "nothing
read"**: an empty register is the answer of a complete read of a project that is this
principal's own, and a Meeting without a project has a record that says so. The register has no
past, so its time is that of its latest change, closed rows included: a register that changed
after the cutoff is not the one that the research read, and is refused by the cutoff.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Final

from sqlalchemy import Connection, Engine, and_, select

from my_pa.domain.meeting.prep_sources import (
    OPEN_ITEMS_SCHEMA,
    NativePrepVersion,
    OpenItemsError,
    Passages,
    RegisterReading,
    SourceReceipt,
    SubmitRefusedError,
    no_register_id,
    register_id,
)
from my_pa.domain.project_controls.constraint import (
    DRAFT_CONSTRAINT_LIFECYCLE_STATES,
    TERMINAL_CONSTRAINT_LIFECYCLE_STATES,
    ConstraintLifecycleState,
)
from my_pa.domain.project_controls.party import PartyKind
from my_pa.infrastructure.persistence.principal_scope import (
    PrincipalContext,
    capture_context,
    matching_partition_criterion,
    principal_scoped,
)
from my_pa.infrastructure.persistence.tables import (
    constraint_categories,
    entities,
    meeting_prep_versions,
    meetings,
    prep_runs,
    project_constraint_parties,
    project_constraints,
    projects,
)

__all__ = [
    "MAX_OPEN_ITEMS",
    "SqlNativePrep",
    "SqlOpenItemRegister",
    "read_for_meeting",
    "read_register",
]

#: One brief lists at most so many; more is refused, never cut.
MAX_OPEN_ITEMS: Final = 500
_LANE: Final = "PROJECT_CONTROLS"
_NOT_OPEN: Final = DRAFT_CONSTRAINT_LIFECYCLE_STATES | TERMINAL_CONSTRAINT_LIFECYCLE_STATES


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class SqlNativePrep:
    def __init__(self, engine: Engine, principal_id: str) -> None:
        self._engine = engine.execution_options(postgresql_readonly=True)
        self._context = capture_context(principal_id)

    def history(self, meeting_id: str) -> Sequence[NativePrepVersion]:
        prep = meeting_prep_versions
        joined = prep.outerjoin(
            prep_runs,
            and_(
                matching_partition_criterion(prep_runs, prep),
                prep_runs.c.prep_version_id == prep.c.prep_version_id,
            ),
        )
        statement = (
            select(
                prep.c.version_number,
                prep.c.content_sha256,
                prep.c.recorded_at,
                prep.c.prep_version_id,
                prep_runs.c.run_id,
                prep_runs.c.brief_sha256,
            )
            .select_from(joined)
            .where(prep.c.meeting_id == meeting_id)
            .order_by(prep.c.version_number)
        )
        with self._engine.connect() as connection:
            rows = connection.execute(principal_scoped(statement, prep, self._context)).all()
        return tuple(
            NativePrepVersion(
                row.version_number,
                row.brief_sha256 or row.content_sha256,
                row.recorded_at,
                row.content_sha256,
                prep_version_id=row.prep_version_id,
                prep_run_id=row.run_id,
            )
            for row in rows
        )

    def submit(self, meeting_id: str, digest: str) -> None:
        raise SubmitRefusedError


class SqlOpenItemRegister:
    """What a hand-over and the independent reader read. The write reads it again itself."""

    def __init__(self, engine: Engine, principal_id: str) -> None:
        self._engine = engine.execution_options(postgresql_readonly=True)
        self._context = capture_context(principal_id)

    def read(self, project_id: str) -> RegisterReading:
        with self._moment() as link:
            return read_register(link, self._context, project_id)

    def for_meeting(self, meeting_id: str, project_id: str | None) -> RegisterReading:
        """The register that applies to this Meeting. `project_id`: what the request says."""
        with self._moment() as link:
            return read_for_meeting(link, self._context, meeting_id, project_id)

    def of_meeting(self, meeting_id: str) -> RegisterReading:
        """The same, by what the Meeting's own row says its project is."""
        with self._moment() as link:
            of = principal_scoped(select(meetings.c.project_id), meetings, self._context)
            project_id = link.scalar(of.where(meetings.c.meeting_id == meeting_id))
            return read_for_meeting(link, self._context, meeting_id, project_id)

    @contextmanager
    def _moment(self) -> Iterator[Connection]:
        """One moment for all reads: a party changed between them would be mixed in."""
        with (
            self._engine.connect().execution_options(isolation_level="REPEATABLE READ") as link,
            link.begin(),
        ):
            yield link


def read_for_meeting(
    link: Connection, context: PrincipalContext, meeting_id: str, project_id: str | None
) -> RegisterReading:
    """Only the Meeting's own row says which project it is of, or that it is of none."""
    of = select(meetings.c.project_id, meetings.c.created_at)
    row = link.execute(
        principal_scoped(of, meetings, context).where(meetings.c.meeting_id == meeting_id)
    ).one_or_none()
    if row is None:
        raise OpenItemsError("meeting_not_found")
    if row.project_id != project_id:
        raise OpenItemsError(
            "meeting_has_a_project" if project_id is None else "register_of_another_project"
        )
    if row.project_id is not None:
        return read_register(link, context, row.project_id)
    body = {"schema": OPEN_ITEMS_SCHEMA, "scope": "not_applicable", "meeting_id": meeting_id,
            "items": [], "others": []}  # fmt: skip
    record = json.dumps(body, sort_keys=True, ensure_ascii=False, indent=1).encode()
    name, version = no_register_id(meeting_id), f"sha256:{_sha(record)}"
    receipt = _receipt(name, version, record, row.created_at, "items")
    return RegisterReading(record, name, version, Passages({}, {}), (receipt,))


def read_register(link: Connection, context: PrincipalContext, project_id: str) -> RegisterReading:
    """The whole register of a project of this principal. No row is an answer; a project that
    is not there, or not theirs, is none (`project_not_found`)."""
    owned = link.execute(
        principal_scoped(select(projects.c.created_at), projects, context).where(
            projects.c.project_id == project_id
        )
    ).one_or_none()
    if owned is None:
        raise OpenItemsError("project_not_found")
    categories = link.execute(
        principal_scoped(
            select(constraint_categories.c.prefix, constraint_categories.c.updated_at),
            constraint_categories,
            context,
        )
        .where(constraint_categories.c.project_id == project_id)
        .order_by(constraint_categories.c.prefix)
    ).all()
    rows, party_rows = project_constraints, project_constraint_parties
    statement = (
        select(rows)
        .where(rows.c.project_id == project_id)
        .order_by(rows.c.constraint_code, rows.c.constraint_id)
    )
    parties = (
        select(
            party_rows,
            entities.c.display_name.label("entity_name"),
            entities.c.updated_at.label("entity_updated_at"),
        )
        .select_from(
            party_rows.join(
                rows,
                and_(
                    matching_partition_criterion(party_rows, rows),
                    rows.c.constraint_id == party_rows.c.constraint_id,
                ),
            ).outerjoin(
                entities,
                and_(
                    matching_partition_criterion(entities, party_rows),
                    entities.c.entity_id == party_rows.c.entity_id,
                ),
            )
        )
        .where(rows.c.project_id == project_id, party_rows.c.role == "responsible")
        .order_by(party_rows.c.constraint_id, party_rows.c.ordinal)
    )
    found = link.execute(principal_scoped(statement, rows, context)).all()
    named = link.execute(principal_scoped(parties, party_rows, context)).all()
    owners: dict[str, list[Any]] = {}
    for party in named:
        owners.setdefault(party.constraint_id, []).append(party)
    changed = max(
        [
            owned.created_at,
            *(row.updated_at for row in (*categories, *found)),
            *(_changed(party) for party in named),
        ]
    )
    open_rows = [
        row for row in found if ConstraintLifecycleState(row.lifecycle_state) not in _NOT_OPEN
    ]
    if len(open_rows) > MAX_OPEN_ITEMS:
        raise OpenItemsError("register_too_long")
    items: list[dict[str, object]] = []
    texts: dict[tuple[str, str], str] = {}
    titles: dict[str, str] = {}
    receipts: list[SourceReceipt] = []
    for row in open_rows:
        item, text, at = _item(row, owners.get(row.constraint_id, []))
        source = item["source"]
        assert isinstance(source, dict)  # noqa: S101 - for the type checker
        key = f"{source['source_id']}@{source['version']}"
        texts[key, source["locator"]] = text
        titles[key] = source["title"]
        items.append(item)
        receipts.append(
            _receipt(
                row.constraint_id,
                source["version"],
                text.encode(),
                at,
                source["locator"],
                source["title"],
            )
        )
    # A brief may say of a closed one that it is closed, and nothing else.
    others = [
        {"item_id": row.constraint_code, "status": row.lifecycle_state.replace("_", " ")}
        for row in found
        if row.constraint_code is not None
        and ConstraintLifecycleState(row.lifecycle_state) in TERMINAL_CONSTRAINT_LIFECYCLE_STATES
    ]
    # Every row was read, drafts too. A draft is no commitment: it is counted, never told.
    drafts = sum(
        ConstraintLifecycleState(row.lifecycle_state) in DRAFT_CONSTRAINT_LIFECYCLE_STATES
        for row in found
    )
    body = {
        "schema": OPEN_ITEMS_SCHEMA,
        "scope": "project",
        "project_id": project_id,
        "items": items,
        "others": others,
        "prefixes": sorted({row.prefix for row in categories}),
        "read": {"rows": len(found), "drafts": drafts, "complete": True},
    }
    record = json.dumps(body, sort_keys=True, ensure_ascii=False, indent=1).encode()
    source_id, version = register_id(project_id), f"sha256:{_sha(record)}"
    receipts.append(_receipt(source_id, version, record, changed, "items"))
    return RegisterReading(record, source_id, version, Passages(texts, titles), tuple(receipts))


def _name(party: Any) -> str:  # noqa: ANN401
    """As the register words it, else the entity's own name. The principal has no other name."""
    said = party.display_label or party.original_label or party.entity_name
    if not said and party.party_kind == PartyKind.PRINCIPAL.value:
        said = "Principal"
    return " ".join(str(said or "").split())


def _changed(party: Any) -> datetime:  # noqa: ANN401
    own: datetime = party.updated_at
    entity: datetime | None = party.entity_updated_at
    return own if entity is None else max(own, entity)


def _item(row: Any, parties: Sequence[Any]) -> tuple[dict[str, object], str, datetime]:  # noqa: ANN401
    """One row as an item, and the words that stand for it at its place."""
    names = [_name(party) for party in parties]
    if not row.constraint_code or not row.description:
        raise OpenItemsError("item_not_complete")
    if not all(names):
        raise OpenItemsError("owner_without_a_name")
    owner = ", ".join(names) or None
    asks = " ".join(row.description.split())
    status = row.lifecycle_state.replace("_", " ")
    due = None if row.due_date is None else row.due_date.isoformat()
    at = max([row.updated_at, *(_changed(party) for party in parties)])
    # The words of a Constraint may themselves hold "Owner:". Then its place is not clear, and
    # `admitted_items` refuses it.
    text = (
        f"{row.constraint_code}. {asks}\nOwner: {owner or 'not stated'}\nStatus: {status}"
        f"\nDue: {due or 'not stated'}"
    )
    source = {
        "source_id": row.constraint_id,
        # As a reader would cite it. A party can change without it: then the digests differ.
        "version": f"rev {row.version}",
        "title": f"Constraint {row.constraint_code}",
        "locator": "register row",
        "passage_sha256": _sha(text.encode()),
    }
    item = {"item_id": row.constraint_code, "asks": asks, "owner": owner, "status": status,
            "due": due, "source": source}  # fmt: skip
    return item, text, at


def _receipt(
    source: str, version: str, data: bytes, at: datetime, place: str, title: str | None = None
) -> SourceReceipt:
    digest = _sha(data)
    return SourceReceipt(
        lane=_LANE,
        scope_id="project",
        source_id=source,
        version=version,
        content_sha256=digest,
        size=len(data),
        words_sha256=digest,
        origin_id=source,
        origin_relation="original",
        authority=None,
        available_at=at,
        effective_at=None,
        observed_at=at,
        places=((place, digest),),
        title=title,
    )
