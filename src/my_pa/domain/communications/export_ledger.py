"""Every message before a cutoff, from the native store and the original exports together.

Pure. The store is not the whole evidence: a message can be in an export that was readable
in time and reach the store later, or be held there under a conflict. This puts both side by
side, one line for each message identity, and says of each what it rests on. A count of the
lines is the denominator; `complete` is true only when no line is open and the coverage of
the range has no hole, so a corpus with a gap is never called complete.

An export counts only with the moment by which it was proven readable: its own snapshot's
clocks, or a verified publication receipt. A file date proves nothing, and when the importer
first met a file does not show that nobody could read it before.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from my_pa.domain.communications.model import (
    BodyState,
    CanonicalKey,
    Publication,
    RecordClassification,
)

__all__ = ["Copy", "ExportLedger", "LedgerLine", "MessageState", "copies_of", "reconcile_exports"]


class MessageState(StrEnum):
    #: Stored, and readable as stored before the cutoff.
    NATIVE = "native"
    #: Not readable in the store before the cutoff, and proven by an original export.
    FROM_EXPORT = "from_export"
    #: Proven, but its body is cut or withheld.
    BODY_PARTIAL = "body_partial"
    #: Two copies readable before the cutoff disagree on the body or the sender.
    CONFLICT = "conflict"
    #: Readable only at or after the cutoff.
    AFTER_CUTOFF = "after_cutoff"
    #: No copy has a proven moment before the cutoff, and one is not known to be later.
    UNPROVEN = "unproven"


_OPEN = frozenset({MessageState.BODY_PARTIAL, MessageState.CONFLICT, MessageState.UNPROVEN})


@dataclass(frozen=True, slots=True)
class Copy:
    """One copy of one message: a stored one, or a record of an original export."""

    key: CanonicalKey
    conversation_id: str | None
    sender: str | None
    body_sha256: str
    whole_body: bool
    #: The export's file digest and the record's ordinal in it.
    file_sha256: str
    ordinal: int
    #: It was readable by then; `None` is not known.
    readable_by: datetime | None
    #: It was not readable before then; `None` is not known.
    not_before: datetime | None = None
    native: bool = False
    #: Its body is cut, so its digest is of the part and says nothing of the whole.
    cut: bool = False


@dataclass(frozen=True, slots=True)
class LedgerLine:
    key: CanonicalKey
    state: MessageState
    conversation_id: str | None
    #: The copy it rests on; `None` for a conflict and for what was not readable in time.
    rests_on: Copy | None
    copies: int


@dataclass(frozen=True, slots=True)
class ExportLedger:
    lines: tuple[LedgerLine, ...]
    #: Records no message can be made of (no usable identity, a conflict within the file).
    unusable: tuple[tuple[str, int], ...]
    range_covered: bool

    @property
    def messages(self) -> Mapping[str, int]:
        return dict(sorted(Counter(line.state.value for line in self.lines).items()))

    @property
    def conversations(self) -> int:
        """The distinct conversations with at least one message proven before the cutoff.

        A message that names no conversation is one of its own.
        """
        return len(
            {line.conversation_id or line.key for line in self.lines if line.rests_on is not None}
        )

    @property
    def complete(self) -> bool:
        return (
            self.range_covered
            and not self.unusable
            and all(line.state not in _OPEN for line in self.lines)
        )


def copies_of(
    publication: Publication,
    file_sha256: str,
    *,
    readable_by: datetime | None,
) -> tuple[tuple[Copy, ...], tuple[tuple[str, int], ...]]:
    """An export's messages, one copy per mailbox item, and its unusable records.

    One item seen in several folders is one message (`reconciliation.build_items`); a
    quoted copy inside another body is no message at all.
    """
    records = {outcome.ordinal: outcome.message for outcome in publication.records}
    copies: list[Copy] = []
    for item in publication.items:
        message = records[item.primary_ordinal]
        if message is None:  # pragma: no cover - an item is built from its messages
            continue
        copies.append(
            Copy(
                key=item.canonical_key,
                conversation_id=message.conversation_id,
                sender=message.sender_address,
                body_sha256=message.body.sha256,
                whole_body=message.body.state in (BodyState.PRESENT, BodyState.EMPTY),
                file_sha256=file_sha256,
                ordinal=item.primary_ordinal,
                readable_by=readable_by,
                cut=message.body.state is BodyState.TRUNCATED,
            )
        )
    lost = tuple(
        (file_sha256, outcome.ordinal)
        for outcome in publication.records
        if outcome.classification is RecordClassification.QUARANTINED
    )
    return tuple(copies), lost


def _line(key: CanonicalKey, copies: Sequence[Copy], cutoff: datetime) -> LedgerLine:
    known = [c for c in copies if c.readable_by is not None and c.readable_by < cutoff]
    named = next((c.conversation_id for c in known or copies if c.conversation_id), None)
    if not known:
        later = all(c.not_before is not None and c.not_before >= cutoff for c in copies)
        state = MessageState.AFTER_CUTOFF if later else MessageState.UNPROVEN
        return LedgerLine(key, state, named, None, len(copies))
    senders = {c.sender for c in known if c.sender is not None}
    if len({c.body_sha256 for c in known if not c.cut}) > 1 or len(senders) > 1:
        return LedgerLine(key, MessageState.CONFLICT, named, None, len(copies))
    # The stored copy first, then the earliest export; a whole body before a cut one.
    best = min(known, key=lambda c: (not c.whole_body, not c.native, c.readable_by, c.file_sha256))
    state = MessageState.NATIVE if best.native else MessageState.FROM_EXPORT
    if not best.whole_body:
        state = MessageState.BODY_PARTIAL
    return LedgerLine(key, state, named, best, len(copies))


def reconcile_exports(
    copies: Iterable[Copy],
    *,
    cutoff: datetime,
    range_covered: bool,
    unusable: Iterable[tuple[str, int]] = (),
) -> ExportLedger:
    """One line per identity. The same record of the same file given twice counts once."""
    grouped: dict[CanonicalKey, dict[tuple[bool, str, int], Copy]] = {}
    for one in copies:
        grouped.setdefault(one.key, {})[(one.native, one.file_sha256, one.ordinal)] = one
    lines = [
        _line(key, tuple(found.values()), cutoff)
        for key, found in sorted(
            grouped.items(), key=lambda pair: (pair[0].mailbox_ref, pair[0].kind, pair[0].value)
        )
    ]
    return ExportLedger(tuple(lines), tuple(sorted(set(unusable))), range_covered)
