"""Whether a named person may do an act on a day, and what that rests on.

Pure. An answer is `authorized` only by a **controlling** source -- an executed instrument or
a written delegation -- that names this one person, covers this act on this project, was in
force that day and was readable before the cutoff. A draft, a job title, a copy line, a
meeting's attendance, a proposed roster, a routing lead or a sender shows who to ask, never
what they may sign; My PA's own roles and assignments say who works on what, and no more.

Everything else is said as what it is: expired, revoked, not yet in force, over its limit, a
limit or a start that nobody stated, in conflict, or not verified; and an ambiguous name is
nobody until somebody says who it is.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Final

from my_pa.domain.relationship.entity import (
    EntityProjectParticipation,
    EntityProjectParticipationState,
    ParticipationStatusCode,
    RoleBasisCode,
)

__all__ = [
    "Authority",
    "Basis",
    "Question",
    "Source",
    "Standing",
    "of_participation",
    "one_person",
    "owner_basis",
    "resolve",
]


class Basis(StrEnum):
    EXECUTED_INSTRUMENT = "executed_instrument"
    WRITTEN_DELEGATION = "written_delegation"
    DRAFT_INSTRUMENT = "draft_instrument"
    NATIVE_ROLE = "native_role"
    PROPOSED_ROSTER = "proposed_roster"
    TITLE = "title"
    ROUTING_LEAD = "routing_lead"
    ATTENDANCE = "attendance"
    COPIED = "copied"
    SENDER = "sender"


_CONTROLLING: Final = frozenset({Basis.EXECUTED_INSTRUMENT, Basis.WRITTEN_DELEGATION})


class Standing(StrEnum):
    AUTHORIZED = "authorized"
    EXPIRED = "expired"
    NOT_YET = "not_yet_in_force"
    OVER_LIMIT = "over_limit"
    LIMIT_UNKNOWN = "amount_not_stated"
    #: The source says neither a limit nor that there is none.
    LIMIT_NOT_STATED = "limit_not_stated"
    START_NOT_STATED = "start_not_stated"
    REVOKED = "revoked"
    CONFLICT = "conflict"
    NOT_VERIFIED = "not_verified"
    AMBIGUOUS_PERSON = "ambiguous_person"
    UNKNOWN_PERSON = "unknown_person"


@dataclass(frozen=True, slots=True)
class Source:
    """One statement about one person, with where it stands in its document."""

    entity_id: str
    basis: Basis
    project: str
    evidence: str
    #: When it was proven readable; `None` is not known, and then it is not used.
    readable_by: datetime | None
    #: The acts it names. A role names none.
    acts: frozenset[str] = frozenset()
    #: The document it stands in and its revision: a later executed one replaces it.
    instrument: str = ""
    revision: int = 0
    limit: Decimal | None = None
    #: It says in words that no limit applies. Without that, no `limit` is an unknown one;
    #: with a `limit` as well, the limit holds.
    unlimited: bool = False
    in_force_from: date | None = None
    in_force_to: date | None = None
    #: This person alone may do these acts.
    sole: bool = False
    #: The instrument whose powers it takes from this person, from `in_force_from` on.
    revokes: str = ""


@dataclass(frozen=True, slots=True)
class Question:
    entity_id: str
    act: str
    project: str
    on_day: date
    cutoff: datetime
    amount: Decimal | None = None


@dataclass(frozen=True, slots=True)
class Authority:
    standing: Standing
    #: What decides it.
    basis: tuple[Source, ...] = ()
    #: What else speaks about it and does not decide it.
    other: tuple[Source, ...] = ()
    next_probe: str | None = None


def one_person(name: str, known: Mapping[str, Iterable[str]]) -> str | Standing:
    """The one entity of exactly that name or alias; several or none is said, never guessed."""
    asked = " ".join(name.split()).casefold()
    found = [
        entity_id
        for entity_id, names in sorted(known.items())
        if any(" ".join(one.split()).casefold() == asked for one in names)
    ]
    if len(found) == 1:
        return found[0]
    return Standing.AMBIGUOUS_PERSON if found else Standing.UNKNOWN_PERSON


def _day_in(source: Source, day: date) -> Standing:
    if source.in_force_from is None:
        return Standing.START_NOT_STATED
    if day < source.in_force_from:
        return Standing.NOT_YET
    if source.in_force_to is not None and day > source.in_force_to:
        return Standing.EXPIRED
    return Standing.AUTHORIZED


def _allows(source: Source, asked: Question) -> Standing:
    held = _day_in(source, asked.on_day)
    if held is not Standing.AUTHORIZED:
        return held
    if source.limit is None:
        stated = source.unlimited or asked.amount is None
        return held if stated else Standing.LIMIT_NOT_STATED
    if asked.amount is None:
        return Standing.LIMIT_UNKNOWN
    return Standing.OVER_LIMIT if asked.amount > source.limit else held


#: The reason to give when no source authorizes: the one nearest to doing so.
_NEAREST: Final = (
    Standing.LIMIT_UNKNOWN,
    Standing.LIMIT_NOT_STATED,
    Standing.START_NOT_STATED,
    Standing.OVER_LIMIT,
    Standing.NOT_YET,
    Standing.EXPIRED,
)
_PROBE: Final = {
    Standing.LIMIT_UNKNOWN: "find the amount: this authority has a limit",
    Standing.LIMIT_NOT_STATED: "find the limit, or the words that there is none",
    Standing.START_NOT_STATED: "find the date from which it is in force",
    Standing.REVOKED: "ask who holds the authority now",
    Standing.OVER_LIMIT: "ask who may act above this limit",
    Standing.NOT_YET: "ask who holds the authority until it starts",
    Standing.EXPIRED: "ask for its renewal or the present signer",
    Standing.CONFLICT: "ask the owner which document governs",
    Standing.NOT_VERIFIED: "find the executed instrument or a written delegation",
}


def resolve(asked: Question, sources: Sequence[Source]) -> Authority:
    readable = [
        one
        for one in sources
        if one.project == asked.project
        and one.readable_by is not None
        and one.readable_by < asked.cutoff
    ]
    controlling = [one for one in readable if one.basis in _CONTROLLING]
    # Within one document, only its last executed revision speaks that is in force that day;
    # while none is, the first to come.
    last: dict[str, int] = {}
    for name in {one.instrument for one in controlling if one.instrument}:
        found = [one for one in controlling if one.instrument == name]
        begun = [
            one.revision for one in found if _day_in(one, asked.on_day) is not Standing.NOT_YET
        ]
        last[name] = max(begun) if begun else min(one.revision for one in found)
    ended = [
        one
        for one in controlling
        if one.revokes
        and one.entity_id == asked.entity_id
        and _day_in(one, asked.on_day) in (Standing.AUTHORIZED, Standing.START_NOT_STATED)
    ]
    speaking = [
        one
        for one in controlling
        if asked.act in one.acts and one.revision == last.get(one.instrument, one.revision)
    ]
    mine = [one for one in speaking if one.entity_id == asked.entity_id]
    other = tuple(one for one in readable if one.entity_id == asked.entity_id and one not in mine)
    gone = {one.revokes for one in ended}
    allowed = {
        one: Standing.REVOKED if one.instrument in gone else _allows(one, asked) for one in mine
    }
    yes = tuple(one for one in mine if allowed[one] is Standing.AUTHORIZED)
    rivals = tuple(
        one
        for one in speaking
        if one.entity_id != asked.entity_id
        and one.sole
        and _day_in(one, asked.on_day) in (Standing.AUTHORIZED, Standing.START_NOT_STATED)
    )
    # Documents in force that day that answer this same question differently.
    denied = tuple(
        one for one in mine if allowed[one] in (Standing.OVER_LIMIT, Standing.LIMIT_UNKNOWN)
    )
    if yes and (rivals or denied):
        said = Standing.CONFLICT
        return Authority(said, (*yes, *denied, *rivals), other, _PROBE[said])
    if yes:
        return Authority(Standing.AUTHORIZED, yes, other)
    for standing in _NEAREST:
        nearest = tuple(one for one in mine if allowed[one] is standing)
        if nearest:
            return Authority(standing, nearest, other, _PROBE[standing])
    if mine:  # every one of them was taken away
        return Authority(Standing.REVOKED, (*mine, *ended), other, _PROBE[Standing.REVOKED])
    return Authority(Standing.NOT_VERIFIED, (), other, _PROBE[Standing.NOT_VERIFIED])


def of_participation(
    held: EntityProjectParticipation, *, readable_by: datetime | None
) -> Source | None:
    """My PA's own project role as a source: who works on what, never a power to sign.

    `None` for a row that is retired or replaced, or whose role nobody verified.
    """
    if (
        held.state is not EntityProjectParticipationState.ACTIVE
        or held.relationship_status_code is not ParticipationStatusCode.ACTIVE
        or held.role_basis_code in (RoleBasisCode.INFERRED, RoleBasisCode.UNRESOLVED)
    ):
        return None
    return Source(
        entity_id=held.participant_entity_id,
        basis=Basis.NATIVE_ROLE,
        project=held.project_entity_id,
        evidence=held.participation_id,
        readable_by=readable_by,
        in_force_from=None if held.effective_from is None else held.effective_from.date(),
        in_force_to=None if held.effective_to is None else held.effective_to.date(),
    )


#: What makes a named person accountable for one action: it was given to them, or they took it.
_GIVEN: Final = frozenset({"assigned", "accepted", "recorded_owner"})
_NEAR: Final = frozenset({"requested_of", "supports", "chases", "copied", "attended", "sent_it"})


def owner_basis(entity: str | Standing, shown_by: Iterable[str]) -> str:
    """The register's `owner_basis` for a person: `verified`, `unverified` or `unknown`."""
    shown = set(shown_by)
    if unknown := shown - _GIVEN - _NEAR:
        raise ValueError(f"not a way to show an owner: {sorted(unknown)}")
    if isinstance(entity, Standing) or not shown:
        return "unknown"
    return "verified" if shown & _GIVEN else "unverified"
