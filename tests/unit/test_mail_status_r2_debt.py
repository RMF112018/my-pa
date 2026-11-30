"""FAST: the WP-MS2 R2 test debt, paid in WP-MS3 (the R2 surviving mutants and the F7 colon).

Each test names the mutant it kills:

* `F7 colon` -- a reply subject needs its `:`: "Review notes" and "Award" are
  forward candidates, never replies (`REPLY_SUBJECT_PREFIXES` with the colon);
* `ap_linked_not_owner` -- a non-owner message of another conversation that
  names a member is not a linked owner message: it never enters the member
  conversation's inputs digest;
* `ap_self_change_unrecorded` -- a self-set change is counted (`self_changed`).

`ap_flag_state_ignored` is equivalent (recorded here, not killed): the signals
table's CHECK `a_communication_signal_flag_matches_its_state` makes
`flag_status` non-NULL exactly when `flag_state = 'present'`, so reading the
status without the state reads the same value; the fake enforces the same
CHECK (`signal_row_violations`). Every address is synthetic.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Final

import pytest

from my_pa.application.communications_status import CommunicationsRestatus
from my_pa.domain.communications.mail_status import (
    MailStatus,
    compute_conversation,
)
from tests.unit.communications_ingest_fakes import unit_of_work_factory
from tests.unit.test_communications_ingest import P, Scene
from tests.unit.test_communications_status import ALICE, OWNER, imid, pub, rec
from tests.unit.test_mail_status_rule import SELF, inbound, owned, signal

NOW: Final = datetime(2026, 11, 30, 12, tzinfo=UTC)


@pytest.mark.parametrize("subject", ["Review notes", "Award", "Re-bid", "Area: north", "Reply"])
def test_f7_a_subject_without_the_reply_colon_is_a_forward_candidate(subject: str) -> None:
    """Pins the `:` of `REPLY_SUBJECT_PREFIXES`: only `RE:`/`AW:` (any case) is a reply."""
    a = inbound(signals=(signal(verb=104, verb_minutes=10),))
    forward = owned(
        subject=subject,
        note="FYI",
        minutes=10,
        signals=(signal(in_reply_to="<a1@example.org>"),),
    )
    statuses, _ = compute_conversation([a, forward], [], SELF)
    got = {s.message_id: s for s in statuses}
    assert got[a.message_id].status is MailStatus.FORWARDED_FOR_REFERENCE
    assert got[a.message_id].evidence_message_ids == (a.message_id, forward.message_id)


def _restatus(scene: Scene) -> CommunicationsRestatus:
    return CommunicationsRestatus(unit_of_work=unit_of_work_factory(scene.world), clock=lambda: NOW)


def _digest(scene: Scene, conversation_id: str) -> str:
    return scene.world.conversation_statuses[(P, conversation_id)].inputs_sha256


def test_ap_linked_not_owner_a_foreign_reply_never_enters_the_digest() -> None:
    scene = Scene()
    scene.ingest(
        "a-comms.json",
        pub(
            17,
            [
                rec(1, when="2026-11-17T10:00:00Z"),
                rec(
                    9,
                    folder="sent",
                    sender=OWNER,
                    to=(ALICE,),
                    conv="conv-9",
                    subject="Hello",
                    when="2026-11-16T09:00:00Z",
                ),
            ],
        ),
    )
    _restatus(scene).restatus(P)
    before = _digest(scene, "conv-1")
    # Another sender's reply, in another conversation, naming message 1.
    scene.ingest(
        "b-comms.json",
        pub(
            18,
            [
                rec(
                    5,
                    sender="carol@example.org",
                    conv="conv-5",
                    subject="RE: Budget",
                    when="2026-11-18T09:00:00Z",
                    in_reply_to=imid(1),
                )
            ],
        ),
    )
    _restatus(scene).restatus(P)
    assert _digest(scene, "conv-1") == before
    assert _restatus(scene).restatus(P, verify=True).counts["verify_mismatches"] == 0


def test_ap_self_change_unrecorded_a_self_set_change_is_counted() -> None:
    scene = Scene()
    scene.ingest(
        "a-comms.json",
        pub(
            17,
            [
                rec(1),
                rec(2, folder="sent", sender=OWNER, to=(ALICE,), when="2026-11-17T13:00:00Z"),
            ],
        ),
    )
    first = _restatus(scene).restatus(P)
    assert first.counts["self_changed"] == 0  # the ingest already recorded the self set
    state = scene.world.status_state[(P,)]
    scene.world.status_state[(P,)] = replace(state, self_fingerprint="0" * 64)
    report = _restatus(scene).restatus(P)
    assert report.counts["self_changed"] == 1
    assert scene.world.status_state[(P,)].self_fingerprint == state.self_fingerprint
