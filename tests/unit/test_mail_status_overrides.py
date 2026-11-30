"""FAST: precedence step 1 of `mail_status_v1`, the owner's override (WP-MS3; rulings Q5, Q12, Q15).

One synthetic fixture per override path: a message override wins over every
other step (flag, verb, threaded, inferred, no response) and over stage B; a
conversation override decides the conversation and leaves the messages alone;
`newer_activity_since_override` is a strict comparison of stored times; the
digest of an override-free conversation is exactly the WP-MS2 digest; any
arrival order of the facts gives the same projection. Every address is under
example.com / example.org.
"""

from __future__ import annotations

import hashlib
import json
import random
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta

import pytest

from my_pa.domain.communications.forward_keywords import FORWARD_KEYWORDS_VERSION
from my_pa.domain.communications.mail_status import (
    RULE_VERSION,
    SETTABLE_STATUSES,
    ConversationStatus,
    FinalStatus,
    MailStatus,
    MessageFacts,
    MessageStatus,
    OverrideFact,
    StatusBasis,
    compute_conversation,
    conversation_decider,
    finalize_conversation,
    finalize_message,
    inputs_sha256,
    newer_activity_since,
)
from tests.unit.test_mail_status_rule import (
    BOT,
    CONV,
    SELF,
    inbound,
    owned,
    signal,
)

T0 = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)


def _override(
    status: MailStatus, *, minutes: int = 5, event: str = "csov_e0000001"
) -> OverrideFact:
    return OverrideFact(event, status, T0 + timedelta(minutes=minutes))


def _only(
    members: Sequence[MessageFacts],
    *,
    message_overrides: Mapping[str, OverrideFact] | None = None,
    conversation_override: OverrideFact | None = None,
) -> tuple[dict[str, MessageStatus], ConversationStatus | None]:
    statuses, conversation = compute_conversation(
        members,
        (),
        SELF,
        message_overrides=message_overrides,
        conversation_override=conversation_override,
    )
    return {s.message_id: s for s in statuses}, conversation


def test_an_override_never_sets_unknown() -> None:
    assert MailStatus.UNKNOWN not in SETTABLE_STATUSES
    assert len(SETTABLE_STATUSES) == 7
    with pytest.raises(ValueError, match="unknown"):
        OverrideFact("csov_e0000001", MailStatus.UNKNOWN, T0)


@pytest.mark.parametrize(
    "facts",
    [
        # 2. the flag (flagged would be waiting_on_me).
        inbound(signals=(signal(flag="flagged"),)),
        # 3. the verb (reply).
        inbound(signals=(signal(verb=102, verb_minutes=3),)),
        # 6. no response, owner on To (waiting_on_me, automation-sensitive).
        inbound(sender=BOT),
    ],
    ids=["flag", "verb", "no_response"],
)
def test_a_message_override_wins_over_every_later_step(facts: MessageFacts) -> None:
    override = _override(MailStatus.FORWARDED_FOR_REFERENCE)
    statuses, _ = _only([facts], message_overrides={facts.message_id: override})
    status = statuses[facts.message_id]
    assert status.status is MailStatus.FORWARDED_FOR_REFERENCE
    assert status.basis is StatusBasis.OVERRIDE
    assert status.reasons == ()
    assert status.evidence_message_ids == (facts.message_id,)
    assert status.automation_sensitive is False
    assert status.override == override


def test_a_message_override_wins_over_a_threaded_reply() -> None:
    a = inbound()
    b = owned(signals=(signal(in_reply_to="<a1@example.org>"),))
    override = _override(MailStatus.WAITING_ON_ME)
    statuses, conversation = _only([a, b], message_overrides={a.message_id: override})
    assert statuses[a.message_id].status is MailStatus.WAITING_ON_ME
    # The owner's reply keeps its own status; the conversation follows the members.
    assert statuses[b.message_id].basis is not StatusBasis.OVERRIDE
    assert conversation is not None and conversation.status is MailStatus.WAITING_ON_ME
    assert conversation.override is None


def test_an_owner_authored_message_override_wins_too() -> None:
    s = owned(minutes=0, subject="Plan")
    statuses, _ = _only(
        [s], message_overrides={s.message_id: _override(MailStatus.NO_ACTION_NEEDED)}
    )
    assert statuses[s.message_id].status is MailStatus.NO_ACTION_NEEDED
    assert statuses[s.message_id].basis is StatusBasis.OVERRIDE


def test_the_override_is_stage_b_proof() -> None:
    """A set waiting_on_me on an automated sender's mail stays waiting (Q10 never reaches it)."""
    a = inbound(sender=BOT)
    statuses, _ = _only([a], message_overrides={a.message_id: _override(MailStatus.WAITING_ON_ME)})
    stored = statuses[a.message_id]
    final = finalize_message(
        stored.status,
        stored.basis,
        stored.reasons,
        stored.evidence_message_ids,
        automation_sensitive=stored.automation_sensitive,
        sender_address=BOT,
        automated=frozenset({BOT}),
    )
    assert final.status is MailStatus.WAITING_ON_ME
    # Without the override, stage B knocks it to no action.
    plain, _ = _only([a])
    knocked = finalize_message(
        plain[a.message_id].status,
        plain[a.message_id].basis,
        plain[a.message_id].reasons,
        plain[a.message_id].evidence_message_ids,
        automation_sensitive=plain[a.message_id].automation_sensitive,
        sender_address=BOT,
        automated=frozenset({BOT}),
    )
    assert knocked.status is MailStatus.NO_ACTION_NEEDED


def test_a_conversation_override_decides_the_conversation_only() -> None:
    a = inbound()
    override = _override(MailStatus.NO_ACTION_NEEDED, minutes=1)
    statuses, conversation = _only([a], conversation_override=override)
    assert statuses[a.message_id].status is MailStatus.WAITING_ON_ME  # the message's own
    assert statuses[a.message_id].override is None
    assert conversation is not None
    assert conversation.status is MailStatus.NO_ACTION_NEEDED
    assert conversation.basis is StatusBasis.OVERRIDE
    assert conversation.reasons == ()
    assert conversation.evidence_message_ids == (a.message_id,)
    assert conversation.override == override
    # Stage B never reaches it: a waiting member does not win over the override.
    final = finalize_conversation(
        [(statuses[a.message_id], a.message_time, a.sender_address)],
        automated=frozenset(),
        override=FinalStatus(conversation.status, conversation.basis, (), ("x",)),
    )
    assert final.status is MailStatus.NO_ACTION_NEEDED


def test_a_message_without_a_conversation_has_no_conversation_override() -> None:
    lone = inbound(conversation_id=None)
    with pytest.raises(ValueError, match="no conversation override"):
        compute_conversation([lone], (), SELF, conversation_override=_override(MailStatus.REPLIED))


def test_a_message_override_names_a_member() -> None:
    with pytest.raises(ValueError, match="names a member"):
        compute_conversation(
            [inbound()],
            (),
            SELF,
            message_overrides={"cmsg_other001": _override(MailStatus.REPLIED)},
        )


def test_newer_activity_is_strictly_after_the_recorded_time() -> None:
    """Ruling Q5: a stored-fact comparison, `>` and never `>=`, never the clock."""
    override = _override(MailStatus.REPLIED, minutes=10)
    at = override.recorded_at
    assert newer_activity_since(override, [at + timedelta(microseconds=1)]) is True
    assert newer_activity_since(override, [at]) is False
    assert newer_activity_since(override, [at - timedelta(minutes=1)]) is False
    assert newer_activity_since(None, [at + timedelta(days=1)]) is False


def test_newer_activity_on_both_levels() -> None:
    a = inbound(minutes=0)
    later = inbound("cmsg_a0000002", minutes=20, imid="<a2@example.org>")
    message_override = _override(MailStatus.NO_ACTION_NEEDED, minutes=10, event="csov_e0000001")
    conversation_override = _override(MailStatus.REPLIED, minutes=10, event="csov_e0000002")
    statuses, conversation = _only(
        [a, later],
        message_overrides={a.message_id: message_override},
        conversation_override=conversation_override,
    )
    assert statuses[a.message_id].newer_activity_since_override is True
    assert conversation is not None and conversation.newer_activity_since_override is True
    # The later mail does not clear either override (ruling Q5: until cleared).
    assert statuses[a.message_id].status is MailStatus.NO_ACTION_NEEDED
    assert conversation.status is MailStatus.REPLIED
    calm, conversation = _only(
        [a],
        message_overrides={a.message_id: message_override},
        conversation_override=conversation_override,
    )
    assert calm[a.message_id].newer_activity_since_override is False
    assert conversation is not None and conversation.newer_activity_since_override is False


def test_q12_a_verb_reply_and_a_later_threaded_reply_are_never_waiting() -> None:
    """Ruling Q12 holds with the override step in front: without one, either answer is replied."""
    a = inbound(signals=(signal(verb=102, verb_minutes=3),))
    b = owned(minutes=30, signals=(signal(in_reply_to="<a1@example.org>"),))
    statuses, conversation = _only([a, b])
    assert statuses[a.message_id].status is MailStatus.REPLIED
    assert conversation is not None and conversation.status is not MailStatus.WAITING_ON_ME


def test_the_digest_of_an_override_free_conversation_is_unchanged() -> None:
    """No `overrides` member unless one is present: every WP-MS2 row keeps its digest."""
    a, b = inbound(), owned()
    assert inputs_sha256([a, b], (), SELF) == inputs_sha256(
        [a, b], (), SELF, message_overrides={}, conversation_override=None
    )
    # The WP-MS2 document, spelled independently: no `overrides` member at all.
    ms2_document = {
        "forward_keywords": FORWARD_KEYWORDS_VERSION,
        "linked": [],
        "members": sorted((m.canonical() for m in (a, b)), key=lambda d: str(d["message_id"])),
        "rule": RULE_VERSION,
        "self": SELF.fingerprint,
    }
    encoded = json.dumps(ms2_document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert inputs_sha256([a, b], (), SELF) == hashlib.sha256(encoded.encode()).hexdigest()
    with_override = inputs_sha256(
        [a, b], (), SELF, message_overrides={a.message_id: _override(MailStatus.REPLIED)}
    )
    assert with_override != inputs_sha256([a, b], (), SELF)
    other_event = inputs_sha256(
        [a, b],
        (),
        SELF,
        message_overrides={a.message_id: _override(MailStatus.REPLIED, event="csov_e0000009")},
    )
    assert other_event != with_override
    assert inputs_sha256(
        [a, b], (), SELF, conversation_override=_override(MailStatus.REPLIED)
    ) != inputs_sha256(
        [a, b], (), SELF, message_overrides={a.message_id: _override(MailStatus.REPLIED)}
    )
    # C1 N-1: `overrides.conversation` is the conversation override's canonical
    # document, spelled independently (another event is another digest).
    whole = _override(MailStatus.REPLIED)
    with_conversation = {
        **ms2_document,
        "overrides": {"conversation": whole.canonical(), "messages": {}},
    }
    encoded = json.dumps(
        with_conversation, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    assert (
        inputs_sha256([a, b], (), SELF, conversation_override=whole)
        == hashlib.sha256(encoded.encode()).hexdigest()
    )
    assert inputs_sha256([a, b], (), SELF, conversation_override=whole) != inputs_sha256(
        [a, b], (), SELF, conversation_override=_override(MailStatus.REPLIED, event="csov_e0000009")
    )


def test_determinism_with_overrides_in_any_order() -> None:
    """Property: shuffled members and override maps give byte-identical statuses and digests."""
    members = [
        inbound("cmsg_a0000001", minutes=0),
        inbound("cmsg_a0000002", minutes=5, imid="<a2@example.org>", sender=BOT),
        owned("cmsg_b0000001", minutes=10, signals=(signal(in_reply_to="<a1@example.org>"),)),
        inbound("cmsg_a0000003", minutes=15, imid="<a3@example.org>"),
    ]
    overrides = {
        "cmsg_a0000002": _override(MailStatus.WAITING_ON_ME, minutes=7, event="csov_e0000001"),
        "cmsg_b0000001": _override(MailStatus.WAITING_ON_OTHERS, minutes=12, event="csov_e0000002"),
    }
    whole = _override(MailStatus.NO_ACTION_NEEDED, minutes=14, event="csov_e0000003")
    expected = compute_conversation(
        members, (), SELF, message_overrides=overrides, conversation_override=whole
    )
    digest = inputs_sha256(
        members, (), SELF, message_overrides=overrides, conversation_override=whole
    )
    rng = random.Random(20261129)  # noqa: S311 - a shuffle, not a secret
    for _ in range(50):
        shuffled = members[:]
        rng.shuffle(shuffled)
        keys = list(overrides)
        rng.shuffle(keys)
        reordered = {k: overrides[k] for k in keys}
        assert (
            compute_conversation(
                shuffled, (), SELF, message_overrides=reordered, conversation_override=whole
            )
            == expected
        )
        assert (
            inputs_sha256(
                shuffled, (), SELF, message_overrides=reordered, conversation_override=whole
            )
            == digest
        )
    assert members[0].conversation_id == CONV


def test_the_conversation_decider_is_the_member_finalize_conversation_takes() -> None:
    """C1 N-2: the newest member still waiting on me, else the latest member."""

    def stored(message_id: str, status: MailStatus, basis: StatusBasis) -> MessageStatus:
        return MessageStatus(message_id, CONV, status, basis, (), (message_id,), False)

    older = stored("cmsg_a0000001", MailStatus.WAITING_ON_ME, StatusBasis.INFERRED)
    newer = stored("cmsg_a0000002", MailStatus.WAITING_ON_ME, StatusBasis.OVERRIDE)
    latest = stored("cmsg_b0000001", MailStatus.WAITING_ON_OTHERS, StatusBasis.INFERRED)
    members = [
        (latest, T0 + timedelta(minutes=20), None),
        (older, T0, None),
        (newer, T0 + timedelta(minutes=10), None),
    ]
    whole = finalize_conversation(members, automated=frozenset())
    assert (whole.status, whole.basis) == (MailStatus.WAITING_ON_ME, StatusBasis.OVERRIDE)
    assert conversation_decider(members, automated=frozenset()) == newer.message_id
    calm = [m for m in members if m[0] is not newer and m[0] is not older]
    assert conversation_decider(calm, automated=frozenset()) == latest.message_id
    with pytest.raises(ValueError):
        conversation_decider([], automated=frozenset())
