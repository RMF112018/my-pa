"""Who may sign: only a controlling source in force that day says so. All of it is fictional."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Final

import pytest

from my_pa.domain.relationship.entity import (
    EntityProjectParticipation,
    EntityProjectParticipationState,
    ParticipationStatusCode,
    RoleBasisCode,
    StakeholderClassCode,
    StakeholderSideCode,
)
from my_pa.domain.reports.daily_authority import (
    Basis,
    Question,
    Source,
    Standing,
    of_participation,
    one_person,
    owner_basis,
    resolve,
)

CUTOFF: Final = datetime(2027, 2, 9, 9, tzinfo=UTC)
DANA, KIM = "ent_dana0001aaaa", "ent_kim00002bbbb"
ASKED: Final = Question(DANA, "sign change order", "Harbor Hall", date(2027, 2, 9), CUTOFF)
SIGNED: Final = Source(
    DANA,
    Basis.EXECUTED_INSTRUMENT,
    "Harbor Hall",
    "Agreement, article 8",
    CUTOFF - timedelta(days=3),
    acts=frozenset({"sign change order"}),
    instrument="agreement",
    revision=1,
    in_force_from=date(2026, 6, 1),
)


def _standing(*sources: Source, **asked: Any) -> Standing:  # noqa: ANN401
    return resolve(replace(ASKED, **asked), sources).standing


def test_an_executed_instrument_or_a_written_delegation_authorizes() -> None:
    assert _standing(SIGNED) is Standing.AUTHORIZED
    delegated = replace(SIGNED, basis=Basis.WRITTEN_DELEGATION, instrument="letter")
    assert _standing(delegated) is Standing.AUTHORIZED


@pytest.mark.parametrize(
    "basis", [b for b in Basis if b not in (Basis.EXECUTED_INSTRUMENT, Basis.WRITTEN_DELEGATION)]
)
def test_nothing_else_ever_does(basis: Basis) -> None:
    found = resolve(ASKED, [replace(SIGNED, basis=basis)])
    assert found.standing is Standing.NOT_VERIFIED
    assert [one.basis for one in found.other] == [basis]  # kept, and said
    assert found.next_probe


@pytest.mark.parametrize(
    ("change", "asked", "expected"),
    [
        ({"in_force_to": date(2027, 2, 8)}, {}, Standing.EXPIRED),
        ({"in_force_to": date(2027, 2, 9)}, {}, Standing.AUTHORIZED),
        ({"in_force_from": date(2027, 2, 10)}, {}, Standing.NOT_YET),
        ({"limit": Decimal(5000)}, {"amount": Decimal(5001)}, Standing.OVER_LIMIT),
        ({"limit": Decimal(5000)}, {"amount": Decimal(5000)}, Standing.AUTHORIZED),
        ({"limit": Decimal(5000)}, {}, Standing.LIMIT_UNKNOWN),
        ({}, {"amount": Decimal(1)}, Standing.LIMIT_NOT_STATED),
        ({"unlimited": True}, {"amount": Decimal(10**9)}, Standing.AUTHORIZED),
        # Said both ways, the stated limit holds.
        *(
            ({"unlimited": True, "limit": Decimal(5000)}, amount, expected)
            for amount, expected in (
                ({"amount": Decimal(5001)}, Standing.OVER_LIMIT),
                ({"amount": Decimal(5000)}, Standing.AUTHORIZED),
                ({}, Standing.LIMIT_UNKNOWN),
            )
        ),
        ({"unlimited": True}, {}, Standing.AUTHORIZED),
        ({"in_force_from": None}, {}, Standing.START_NOT_STATED),
        ({}, {"act": "sign the agreement"}, Standing.NOT_VERIFIED),
        ({"project": "North Pier"}, {}, Standing.NOT_VERIFIED),
        ({"entity_id": KIM}, {}, Standing.NOT_VERIFIED),
        ({"readable_by": CUTOFF}, {}, Standing.NOT_VERIFIED),
        ({"readable_by": None}, {}, Standing.NOT_VERIFIED),
    ],
)
def test_scope_dates_limits_and_the_cutoff_hold(
    change: dict[str, Any], asked: dict[str, Any], expected: Standing
) -> None:
    assert _standing(replace(SIGNED, **change), **asked) is expected


def test_the_last_executed_revision_speaks_and_a_later_draft_does_not() -> None:
    replaced = replace(SIGNED, entity_id=KIM, revision=2)
    assert _standing(SIGNED, replaced) is Standing.NOT_VERIFIED
    assert _standing(SIGNED, replaced, entity_id=KIM) is Standing.AUTHORIZED
    draft = replace(replaced, basis=Basis.DRAFT_INSTRUMENT)
    assert _standing(SIGNED, draft) is Standing.AUTHORIZED
    assert _standing(SIGNED, draft, entity_id=KIM) is Standing.NOT_VERIFIED
    # A revision nobody could read before the cutoff replaces nothing yet.
    assert _standing(SIGNED, replace(replaced, readable_by=CUTOFF)) is Standing.AUTHORIZED
    # A revised date moves the authority with it.
    moved = replace(SIGNED, revision=2, in_force_from=date(2027, 3, 1))
    assert _standing(moved) is Standing.NOT_YET
    # Until then the one in force speaks, and from then on only the new one.
    assert _standing(SIGNED, moved) is Standing.AUTHORIZED
    gone = replace(moved, entity_id=KIM)
    assert _standing(SIGNED, gone) is Standing.AUTHORIZED
    assert _standing(SIGNED, gone, on_day=date(2027, 3, 1)) is Standing.NOT_VERIFIED


def test_a_power_taken_away_is_said() -> None:
    ended = replace(
        SIGNED,
        instrument="notice",
        acts=frozenset(),
        revokes="agreement",
        in_force_from=date(2027, 2, 9),
    )
    found = resolve(ASKED, [SIGNED, ended])
    assert (found.standing, found.basis) == (Standing.REVOKED, (SIGNED, ended))
    assert found.next_probe
    for still in (
        replace(ended, in_force_from=date(2027, 2, 10)),
        replace(ended, entity_id=KIM),
        replace(ended, basis=Basis.DRAFT_INSTRUMENT),
        replace(ended, readable_by=CUTOFF),
        replace(ended, revokes="another"),
    ):
        assert _standing(SIGNED, still) is Standing.AUTHORIZED


def test_two_documents_that_disagree_are_a_conflict() -> None:
    sole = replace(SIGNED, entity_id=KIM, instrument="letter", sole=True)
    found = resolve(ASKED, [SIGNED, sole])
    assert found.standing is Standing.CONFLICT
    assert {one.entity_id for one in found.basis} == {DANA, KIM}
    limited = replace(SIGNED, instrument="letter", limit=Decimal(100))
    boundless = replace(SIGNED, unlimited=True)
    assert _standing(boundless, limited, amount=Decimal(200)) is Standing.CONFLICT
    # One that says nothing of a limit agrees with nobody and contradicts nobody.
    assert _standing(SIGNED, limited, amount=Decimal(50)) is Standing.AUTHORIZED
    assert _standing(SIGNED, limited, amount=Decimal(200)) is Standing.LIMIT_NOT_STATED
    # An expired rival is none.
    assert _standing(SIGNED, replace(sole, in_force_to=date(2027, 1, 1))) is Standing.AUTHORIZED


def test_an_ambiguous_name_is_nobody() -> None:
    known = {DANA: ["Dana Reyes", "D. Reyes"], KIM: ["Kim Sato", "D. Reyes"]}
    assert one_person("dana  reyes", known) == DANA
    assert one_person("D. Reyes", known) is Standing.AMBIGUOUS_PERSON
    assert one_person("Dana Reyez", known) is Standing.UNKNOWN_PERSON  # a near name is no match
    assert owner_basis(one_person("D. Reyes", known), ["assigned"]) == "unknown"


def test_only_who_was_given_the_action_is_its_owner() -> None:
    assert owner_basis(DANA, ["copied", "assigned"]) == "verified"
    for near in ("copied", "attended", "supports", "chases", "sent_it", "requested_of"):
        assert owner_basis(DANA, [near]) == "unverified"
    assert owner_basis(DANA, []) == "unknown"
    with pytest.raises(ValueError, match="not a way"):
        owner_basis(DANA, ["looks_senior"])


def test_a_role_in_my_pa_is_never_a_power_to_sign() -> None:
    held = EntityProjectParticipation(
        participation_id="eppt_synthetic0001aa",
        principal_id="prn_synthetic0001aaa",
        project_entity_id="ent_harbor0001aaaa",
        participant_entity_id=DANA,
        project_display_name="Dana Reyes",
        role_basis_code=RoleBasisCode.CONTRACTUAL,
        stakeholder_side_code=next(iter(StakeholderSideCode)),
        stakeholder_class_code=next(iter(StakeholderClassCode)),
        relationship_status_code=ParticipationStatusCode.ACTIVE,
        role_text="Representative",
        effective_from=datetime(2027, 3, 1, tzinfo=UTC),
    )
    source = of_participation(held, readable_by=CUTOFF - timedelta(days=1))
    assert source is not None
    assert (source.basis, source.acts) == (Basis.NATIVE_ROLE, frozenset())
    assert source.in_force_from == date(2027, 3, 1)  # future staff, said as such
    found = resolve(replace(ASKED, project="ent_harbor0001aaaa"), [source])
    assert (found.standing, found.other) == (Standing.NOT_VERIFIED, (source,))
    for change in (
        {"state": EntityProjectParticipationState.RETIRED, "retired_at": CUTOFF},
        {"relationship_status_code": ParticipationStatusCode.COMPLETED},
        {"role_basis_code": RoleBasisCode.INFERRED},
    ):
        assert of_participation(replace(held, **change), readable_by=CUTOFF) is None  # type: ignore[arg-type]
