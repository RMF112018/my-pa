"""MPI-DDEP 08: opens the sources of a Meeting's reading list, by id, straight from their rows.

It writes nothing. The one who makes the list and the one who opens its sources again use the
same statements, each over a login of its own. Whatever is withheld, truncated, of
another project or of another principal, and a note or transcript that has a later version, is
not found here, and so stands on no list. What My PA has only in part says so (`whole`).
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, Final, cast

from sqlalchemy import Connection, Engine, Table, exists, func, select

from my_pa.domain.common.citation import human_readable, invitation_citation
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.communications.search_text import SearchTextFlag
from my_pa.domain.meeting.reading import SourceRef, SourceText, Subject
from my_pa.domain.project_documents.extraction import COVERAGE_COMPLETE
from my_pa.infrastructure.persistence.citations import SqlCitationLookup
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    matching_partition_criterion,
    principal_scoped,
)
from my_pa.infrastructure.persistence.project_document_reads import SqlProjectDocumentReads
from my_pa.infrastructure.persistence.tables import (
    communication_messages,
    meeting_note_versions,
    meeting_transcripts,
    meetings,
    prep_dispatch_jobs,
    project_document_content_objects,
    project_document_current,
    research_exchanges,
)

__all__ = ["SqlReadingSources"]

_NOTE, _TRANSCRIPT, _MEETING = "mnote_", "mtr_", "mtg_"
_ID: Final = re.compile(r"[A-Za-z0-9_!.-]{1,200}")


class SqlReadingSources:
    def __init__(self, engine: Engine, principal_id: str) -> None:
        self._engine = engine.execution_options(postgresql_readonly=True)
        self._me, self._context = principal_id, capture_context(principal_id)

    # ---- what a list is made of ----------------------------------------------------------

    def subject(self, meeting_id: str) -> Subject | None:
        with self._engine.connect() as link:
            row = link.execute(
                principal_scoped(select(meetings), meetings, self._context).where(
                    meetings.c.meeting_id == meeting_id
                )
            ).one_or_none()
        if row is None:
            return None
        return Subject(
            row.meeting_id, row.version, row.project_id, row.meeting_series_id,
            row.description or "",
        )  # fmt: skip

    def records_of(self, meeting_ids: Sequence[str]) -> Sequence[SourceRef]:
        """The current notes and transcript of these Meetings, in their order."""
        notes, texts = meeting_note_versions, meeting_transcripts
        found: dict[str, list[SourceRef]] = {one: [] for one in meeting_ids}
        with self._engine.connect() as link:
            for row in link.execute(
                principal_scoped(select(notes.c.meeting_id, notes.c.note_version_id), notes,
                                 self._context)
                .where(notes.c.meeting_id.in_(meeting_ids))
                .distinct(notes.c.meeting_id)
                .order_by(notes.c.meeting_id, notes.c.version_number.desc())
            ):  # fmt: skip
                found[row.meeting_id].append(SourceRef("MEETINGS", row.note_version_id))
            for row in link.execute(
                principal_scoped(select(texts.c.meeting_id, texts.c.transcript_id), texts,
                                 self._context)
                .where(texts.c.meeting_id.in_(meeting_ids), texts.c.is_current)
            ):  # fmt: skip
                found[row.meeting_id].append(SourceRef("MEETINGS", row.transcript_id))
        return tuple(ref for refs in found.values() for ref in refs)

    def threads(
        self, message_ids: Sequence[str], before: datetime, each: int
    ) -> tuple[Sequence[SourceRef], int]:
        """These messages and the newest others of their conversations, `each` at most, and how
        many older ones were left out."""
        mail = communication_messages
        with self._engine.connect() as link:
            chosen = link.execute(
                principal_scoped(select(mail.c.message_id, mail.c.conversation_id), mail,
                                 self._context).where(mail.c.message_id.in_(message_ids))
            ).all()  # fmt: skip
            of = {row.message_id: row.conversation_id for row in chosen}
            rows = link.execute(
                principal_scoped(select(mail.c.message_id, mail.c.conversation_id), mail,
                                 self._context)
                .where(
                    mail.c.conversation_id.in_({one for one in of.values() if one}),
                    mail.c.message_time < before,
                )
                .order_by(mail.c.message_time.desc(), mail.c.message_id)
            ).all()  # fmt: skip
        found: dict[str, None] = {}
        left = 0
        for one in message_ids:
            if one not in of:
                continue
            others = [r.message_id for r in rows if of[one] and r.conversation_id == of[one]]
            thread = [one, *(other for other in others if other != one)]
            left += max(0, len(thread) - each)
            found |= dict.fromkeys(thread[:each])
        return tuple(SourceRef("CORRESPONDENCE", one) for one in found), left

    def documents_named(self, project_id: str, names: Collection[str]) -> Sequence[SourceRef]:
        """The current documents of the project that have exactly one of these file names."""
        of = project_document_current
        if not names:
            return ()
        with self._engine.connect() as link:
            rows = link.scalars(
                principal_scoped(select(of.c.item_id), of, self._context)
                .where(of.c.project_id == project_id, func.lower(of.c.item_name).in_(names))
                .order_by(of.c.item_name, of.c.item_id)
            ).all()
        return tuple(SourceRef("DOCUMENTS", one) for one in dict.fromkeys(rows))

    def exchanges_of(self, meeting_id: str, series_id: str | None) -> Sequence[str]:
        """The folders in which researchers may have suggested something, the newest first."""
        of, asked = meetings, research_exchanges
        same = of.c.meeting_id == meeting_id
        if series_id is not None:
            same = same | (of.c.meeting_series_id == series_id)
        ids = principal_scoped(select(of.c.meeting_id), of, self._context).where(same)
        jobs = principal_scoped(
            select(prep_dispatch_jobs.c.job_id), prep_dispatch_jobs, self._context
        ).where(prep_dispatch_jobs.c.meeting_id.in_(ids))
        with self._engine.connect() as link:
            return tuple(
                link.scalars(
                    principal_scoped(select(asked.c.request_id), asked, self._context)
                    .where(asked.c.job_id.in_(jobs), asked.c.closed_at.is_not(None))
                    .order_by(asked.c.opened_at.desc())
                    .limit(6)
                )
            )

    # ---- opening ---------------------------------------------------------------------------

    def open(
        self, refs: Iterable[SourceRef], project_id: str | None
    ) -> Mapping[SourceRef, SourceText]:
        """Those that are there now and may be read. A missing one is the answer "no"."""
        by_lane: dict[str, list[str]] = {}
        for ref in dict.fromkeys(refs):
            if _ID.fullmatch(ref.source_id):
                by_lane.setdefault(ref.lane, []).append(ref.source_id)
        found: list[SourceText] = []
        with self._engine.connect() as link:
            found += self._meetings(link, by_lane.get("MEETINGS", []))
            found += self._mail(link, by_lane.get("CORRESPONDENCE", []))
            if project_id is not None:
                found += _Documents(link).whole(self._me, project_id, by_lane.get("DOCUMENTS", []))
        return {one.ref: one for one in found if one.size}

    def _meetings(self, link: Connection, ids: Sequence[str]) -> list[SourceText]:
        found = []
        of, notes, texts = meetings, meeting_note_versions, meeting_transcripts
        rows = link.execute(
            principal_scoped(select(of), of, self._context).where(
                of.c.meeting_id.in_([one for one in ids if one.startswith(_MEETING)])
            )
        ).all()
        known = SqlCitationLookup(link).values(
            self._me, IdKind.MEETING, [row.meeting_id for row in rows]
        )
        for row in rows:
            name = _line(invitation_citation(known[row.meeting_id]))
            found.append(
                SourceText(SourceRef("MEETINGS", row.meeting_id), f"v{row.version}",
                           name, row.updated_at, None,
                           (("title", row.title), ("text", row.description or "")))
            )  # fmt: skip
        later = cast(Table, notes.alias())
        for table, key, body, at, prefix, current in (
            (notes, notes.c.note_version_id, notes.c.content_markdown,
             notes.c.recorded_at, _NOTE,
             ~exists().where(
                 later.c.meeting_id == notes.c.meeting_id,
                 later.c.version_number > notes.c.version_number,
                 matching_partition_criterion(later, notes),
             )),
            (texts, texts.c.transcript_id, texts.c.content_text,
             texts.c.attached_at, _TRANSCRIPT, texts.c.is_current),
        ):  # fmt: skip
            statement = (
                select(key.label("key"), table.c.version_number, body.label("body"),
                       at.label("at"), of.c.meeting_id, of.c.start_at)
                .select_from(table.join(of, (of.c.meeting_id == table.c.meeting_id)
                                        & matching_partition_criterion(table, of)))
                .where(key.in_([one for one in ids if one.startswith(prefix)]), current)
            )  # fmt: skip
            rows = link.execute(principal_scoped(statement, table, self._context)).all()
            if table is notes:  # a version of the notes is cited as the notes of its Meeting
                said = self._words(link, IdKind.MEETING, {row.meeting_id for row in rows})
                said = {row.key: said[row.meeting_id] for row in rows}
            else:
                said = self._words(link, IdKind.MEETING_TRANSCRIPT, [row.key for row in rows])
            for row in rows:
                found.append(
                    SourceText(SourceRef("MEETINGS", row.key), f"v{row.version_number}",
                               said[row.key],
                               row.at, row.start_at,
                               (("", row.body),))
                )  # fmt: skip
        return found

    def _mail(self, link: Connection, ids: Sequence[str]) -> list[SourceText]:
        mail = communication_messages
        found = []
        rows = link.execute(
            principal_scoped(select(mail), mail, self._context).where(
                mail.c.message_id.in_(ids),
                # A withheld or truncated body has none (`communication_messages`).
                mail.c.search_text.is_not(None),
                ~mail.c.source_unavailable,
            )
        ).all()
        titles = self._words(link, IdKind.COMMUNICATION_MESSAGE, [row.message_id for row in rows])
        for row in rows:
            subject = _line(row.subject or "no subject")
            head = f"From: {row.sender_address or 'not stated'}\nSubject: {subject}"
            found.append(
                SourceText(SourceRef("CORRESPONDENCE", row.message_id),
                           str(row.search_text_sha256)[:10], titles[row.message_id],
                           row.message_time, row.message_time,
                           (("head", head), ("text", row.search_text)),
                           SearchTextFlag.TEXT_CAPPED.value not in row.search_text_flags)
            )  # fmt: skip
        return found

    def _words(self, link: Connection, kind: IdKind, ids: Iterable[str]) -> Mapping[str, str]:
        """How each record is named wherever My PA cites it (`domain.common.citation`)."""
        found = SqlCitationLookup(link).values(self._me, kind, list(ids))
        return {one: _line(human_readable(kind, values)) for one, values in found.items()}


class _Documents(SqlProjectDocumentReads):
    """The whole current text of a document, behind the guards of the document reads."""

    def whole(self, me: str, project_id: str, item_ids: Sequence[str]) -> list[SourceText]:
        found = []
        for item_id in item_ids:
            base = self._current_passage_select(me, project_id, item_id=item_id)
            rows: Sequence[Any] = () if base is None else self._connection.execute(base).all()
            if not rows or len({(row.drive_id, row.version_key) for row in rows}) != 1:
                continue  # not there, or one id for two files
            rows = sorted(rows, key=lambda row: row.ordinal)
            of, now = project_document_content_objects, project_document_current
            content = self._connection.execute(
                select(of.c.admitted_at, of.c.coverage).where(
                    self._mine(of, me, project_id), of.c.version_key == rows[0].version_key
                )
            ).one()
            name = self._connection.execute(
                select(now.c.item_name).where(
                    self._mine(now, me, project_id),
                    now.c.drive_id == rows[0].drive_id,
                    now.c.item_id == item_id,
                )
            ).scalar_one_or_none()
            if name is None:
                continue
            found.append(
                SourceText(SourceRef("DOCUMENTS", item_id), str(rows[0].version_key)[-12:],
                           f"File {_line(name)}", content.admitted_at, None,
                           tuple((row.locator, row.text) for row in rows),
                           content.coverage == COVERAGE_COMPLETE)
            )  # fmt: skip
        return found


def _line(text: str) -> str:
    """A title stands in brackets and between semicolons in a brief, so it has none itself."""
    return " ".join(re.sub(r"[\[\]<>|`\\;]", " ", text).split())[:200]
