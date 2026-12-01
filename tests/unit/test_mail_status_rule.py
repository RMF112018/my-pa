"""FAST: the pure rule `mail_status_v1` (D0 sections 1 and 9; rulings Q4, Q7, Q11, Q12).

One synthetic fixture per path of the precedence. Every address is under
example.com / example.org; nothing here is real mail.
"""

from __future__ import annotations

import hashlib
import json
import random
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Final

import pytest

from my_pa.domain.communications.mail_status import (
    RULE_VERSION,
    MailStatus,
    MessageFacts,
    MessageStatus,
    SelfSet,
    SelfState,
    SignalObservation,
    StatusBasis,
    StatusReason,
    compute_conversation,
    finalize_conversation,
    finalize_message,
    forward_note_text,
    inputs_sha256,
    message_id_token,
)

OWNER = "owner@example.com"
ALICE = "alice@example.org"
BOT = "noreply@example.org"
T0 = datetime(2026, 11, 2, 9, 0, tzinfo=UTC)
SELF = SelfSet.of([OWNER], verified=True)
CONV = "conv-1"


def _at(minutes: int) -> datetime:
    return T0 + timedelta(minutes=minutes)


def inbound(
    message_id: str = "cmsg_a0000001",
    *,
    minutes: int = 0,
    to: tuple[str, ...] = (OWNER,),
    cc: tuple[str, ...] = (),
    bcc: tuple[str, ...] = (),
    sender: str | None = ALICE,
    subject: str = "Budget",
    signals: tuple[SignalObservation, ...] = (),
    conversation_id: str | None = CONV,
    imid: str | None = "<a1@example.org>",
) -> MessageFacts:
    return MessageFacts(
        message_id=message_id,
        conversation_id=conversation_id,
        message_time=_at(minutes),
        internet_message_id=imid,
        subject=subject,
        sender_address=sender,
        from_addresses=() if sender is None else (sender,),
        to_addresses=to,
        cc_addresses=cc,
        bcc_addresses=bcc,
        signals=signals,
    )


def owned(
    message_id: str = "cmsg_b0000001",
    *,
    minutes: int = 10,
    subject: str = "RE: Budget",
    note: str | None = None,
    signals: tuple[SignalObservation, ...] = (),
    conversation_id: str | None = CONV,
    to: tuple[str, ...] = (ALICE,),
    imid: str | None = "<b1@example.com>",
) -> MessageFacts:
    return MessageFacts(
        message_id=message_id,
        conversation_id=conversation_id,
        message_time=_at(minutes),
        internet_message_id=imid,
        subject=subject,
        sender_address=OWNER,
        from_addresses=(OWNER,),
        to_addresses=to,
        note=note,
        signals=signals,
    )


def signal(
    *,
    item: str = "citm_00000001",
    flag: str | None = None,
    verb: int | None = None,
    verb_minutes: int | None = None,
    modified_minutes: int | None = None,
    window_end: int = 60,
    ordinal: int = 0,
    in_reply_to: str | None = None,
    references: tuple[str, ...] = (),
    index: str | None = None,
    digest: str = "a" * 64,
) -> SignalObservation:
    return SignalObservation(
        item_id=item,
        item_modified_utc=None if modified_minutes is None else _at(modified_minutes),
        window_end=_at(window_end),
        window_start=_at(window_end - 1440),
        file_sha256=digest,
        record_ordinal=ordinal,
        flag_status=flag,
        last_verb=verb,
        last_verb_utc=None if verb_minutes is None else _at(verb_minutes),
        conversation_index_hex=index,
        in_reply_to=in_reply_to,
        references=references,
    )


def status_of(
    target: str,
    *messages: MessageFacts,
    linked: tuple[MessageFacts, ...] = (),
    self_set: SelfSet = SELF,
) -> MessageStatus:
    statuses, _ = compute_conversation(messages, linked, self_set)
    return next(s for s in statuses if s.message_id == target)


# --- the flag (precedence 2; Q7) ---------------------------------------------------------


def test_a_flagged_message_waits_on_me_even_when_replied() -> None:
    a = inbound(signals=(signal(flag="flagged", verb=102, verb_minutes=5),))
    got = status_of(a.message_id, a, owned())
    assert (got.status, got.basis, got.reasons) == (
        MailStatus.WAITING_ON_ME,
        StatusBasis.MAIL_CLIENT,
        ("flag_flagged",),
    )
    assert got.client.verb_name == "reply"  # the reply stays visible (Q7)


def test_a_complete_flag_beats_a_reply() -> None:
    a = inbound(signals=(signal(flag="complete", verb=102, verb_minutes=5),))
    assert status_of(a.message_id, a, owned()).status is MailStatus.NO_ACTION_NEEDED


def test_not_flagged_falls_through() -> None:
    a = inbound(signals=(signal(flag="not_flagged", verb=102, verb_minutes=5),))
    got = status_of(a.message_id, a)
    assert (got.status, got.reasons) == (MailStatus.REPLIED, ("verb_reply",))


def test_a_flag_on_an_owner_authored_item_is_literal() -> None:
    s = owned(signals=(signal(flag="flagged"),))
    got = status_of(s.message_id, s)
    assert got.status is MailStatus.WAITING_ON_ME
    assert got.reasons == ("flag_flagged", "owner_authored")


# --- the verb (precedence 3) ---------------------------------------------------------


@pytest.mark.parametrize(("verb", "reason"), [(102, "verb_reply"), (103, "verb_reply_all")])
def test_reply_verbs(verb: int, reason: str) -> None:
    a = inbound(signals=(signal(verb=verb, verb_minutes=3),))
    got = status_of(a.message_id, a)
    assert (got.status, got.basis, got.reasons) == (
        MailStatus.REPLIED,
        StatusBasis.MAIL_CLIENT,
        (reason,),
    )


@pytest.mark.parametrize(
    ("note", "status", "reasons"),
    [
        ("FYI, see below.", MailStatus.FORWARDED_FOR_REFERENCE, ("keyword_for_reference",)),
        ("Please handle this today", MailStatus.FORWARDED_FOR_ACTION, ("keyword_for_action",)),
        (
            "FYI -- please review",
            MailStatus.FORWARDED_FOR_ACTION,
            ("keyword_for_action", "keyword_tie_action_wins"),
        ),
        ("Here you go", MailStatus.FORWARDED, ("keyword_none",)),
        (None, MailStatus.FORWARDED, ("forward_note_unavailable",)),
    ],
)
def test_a_forward_verb_reads_the_matched_forward_note(
    note: str | None, status: MailStatus, reasons: tuple[str, ...]
) -> None:
    a = inbound(signals=(signal(verb=104, verb_minutes=10),))
    b = owned(subject="FW: Budget", note=note, minutes=10)
    got = status_of(a.message_id, a, b)
    assert (got.status, got.basis) == (status, StatusBasis.MAIL_CLIENT)
    assert got.reasons == ("verb_forward", *reasons)
    assert got.evidence_message_ids == (a.message_id, b.message_id)


def test_a_forward_verb_without_its_message() -> None:
    a = inbound(signals=(signal(verb=104, verb_minutes=10),))
    got = status_of(a.message_id, a)
    assert (got.status, got.reasons) == (
        MailStatus.FORWARDED,
        ("verb_forward", "forward_message_not_captured"),
    )


def test_a_forward_verb_matches_a_same_conversation_forward_within_300_seconds_only() -> None:
    a = inbound(signals=(signal(verb=104, verb_minutes=10),))
    near = owned(subject="Fwd: Budget", note="fyi", minutes=14, imid=None)
    far = owned("cmsg_b0000002", subject="Fwd: Budget", note="fyi", minutes=16, imid=None)
    assert status_of(a.message_id, a, near).status is MailStatus.FORWARDED_FOR_REFERENCE
    assert status_of(a.message_id, a, far).reasons == (
        "verb_forward",
        "forward_message_not_captured",
    )


def test_reply_to_folder_falls_through_and_is_never_replied() -> None:
    a = inbound(signals=(signal(verb=108, verb_minutes=3),))
    got = status_of(a.message_id, a)
    assert got.status is MailStatus.WAITING_ON_ME
    assert "verb_reply_to_folder_ignored" in got.reasons


def test_an_unrecognized_verb_falls_through() -> None:
    a = inbound(signals=(signal(verb=999, verb_minutes=3),))
    got = status_of(a.message_id, a)
    assert got.status is MailStatus.WAITING_ON_ME
    assert "verb_unrecognized" in got.reasons
    assert got.client.verb_name == "unrecognized"


def test_a_verb_with_no_time_still_counts() -> None:
    a = inbound(signals=(signal(verb=102),))
    got = status_of(a.message_id, a)
    assert (got.status, got.reasons) == (MailStatus.REPLIED, ("verb_reply", "verb_time_absent"))


def test_a_recognised_verb_beats_an_unrecognised_one_on_another_item() -> None:
    a = inbound(
        signals=(
            signal(item="citm_00000001", verb=999, verb_minutes=9),
            signal(item="citm_00000002", verb=103, verb_minutes=2),
        )
    )
    assert status_of(a.message_id, a).reasons == ("verb_reply_all",)


# --- threaded (precedence 4) ---------------------------------------------------------


def test_threaded_by_in_reply_to() -> None:
    a = inbound()
    b = owned(signals=(signal(in_reply_to="<a1@example.org>"),), subject="Budget")
    got = status_of(a.message_id, a, b)
    assert (got.status, got.basis, got.reasons) == (
        MailStatus.REPLIED,
        StatusBasis.THREADED,
        ("threaded_in_reply_to",),
    )


def test_threaded_by_references() -> None:
    a = inbound()
    b = owned(signals=(signal(references=("<x@example.org>", "<a1@example.org>")),))
    assert status_of(a.message_id, a, b).reasons == ("threaded_references",)


def test_threaded_by_conversation_index_child() -> None:
    parent = "01" * 22
    a = inbound(signals=(signal(index=parent),))
    b = owned(signals=(signal(index=parent + "ab" * 5),), subject="Budget")
    assert status_of(a.message_id, a, b).reasons == ("threaded_conversation_index",)


def test_threaded_across_conversations_q11() -> None:
    a = inbound()
    b = owned(
        conversation_id="conv-other",
        signals=(signal(in_reply_to="a1@example.org"),),
        subject="Budget",
    )
    got = status_of(a.message_id, a, linked=(b,))
    assert (got.status, got.basis) == (MailStatus.REPLIED, StatusBasis.THREADED)
    assert got.evidence_message_ids == (a.message_id, b.message_id)


def test_a_threaded_forward_reads_its_note() -> None:
    a = inbound()
    b = owned(
        signals=(signal(in_reply_to="<a1@example.org>"),),
        subject="FW: Budget",
        note="for your review",
    )
    got = status_of(a.message_id, a, b)
    assert (got.status, got.reasons) == (
        MailStatus.FORWARDED_FOR_ACTION,
        ("threaded_in_reply_to", "keyword_for_action"),
    )


def test_a_threaded_link_admits_equal_times_but_inference_does_not() -> None:
    a = inbound(minutes=5)
    linked_b = owned(minutes=5, signals=(signal(in_reply_to="<a1@example.org>"),))
    plain_b = owned(minutes=5)
    assert status_of(a.message_id, a, linked_b).status is MailStatus.REPLIED
    assert status_of(a.message_id, a, plain_b).status is MailStatus.WAITING_ON_ME


# --- inferred (precedence 5) ---------------------------------------------------------


@pytest.mark.parametrize(
    ("subject", "status", "reason"),
    [
        ("RE: Budget", MailStatus.REPLIED, "inferred_reply_prefix"),
        ("Budget", MailStatus.REPLIED, "inferred_default_reply"),
        ("FW: Budget", MailStatus.FORWARDED, "inferred_forward_prefix"),
    ],
)
def test_inferred(subject: str, status: MailStatus, reason: str) -> None:
    a = inbound()
    got = status_of(a.message_id, a, owned(subject=subject))
    assert (got.status, got.basis, got.reasons[0]) == (status, StatusBasis.INFERRED, reason)


def test_an_owner_message_before_a_is_no_response() -> None:
    a = inbound(minutes=20)
    assert status_of(a.message_id, a, owned(minutes=10)).status is MailStatus.WAITING_ON_ME


# --- addressing (precedence 6; Q4) and stage B (Q10) -----------------------------------


@pytest.mark.parametrize(
    ("to", "cc", "bcc", "status", "reason"),
    [
        ((OWNER,), (), (), MailStatus.WAITING_ON_ME, "owner_on_to"),
        ((ALICE,), (OWNER.upper(),), (), MailStatus.NO_ACTION_NEEDED, "owner_cc_only"),
        ((ALICE,), (), (OWNER,), MailStatus.NO_ACTION_NEEDED, "owner_bcc_only"),
        (("list@example.org",), (), (), MailStatus.UNKNOWN, "owner_not_addressed"),
    ],
)
def test_addressing(
    to: tuple[str, ...], cc: tuple[str, ...], bcc: tuple[str, ...], status: MailStatus, reason: str
) -> None:
    a = inbound(to=to, cc=cc, bcc=bcc)
    got = status_of(a.message_id, a)
    assert (got.status, got.reasons[0]) == (status, reason)
    assert got.automation_sensitive is (reason == "owner_on_to")


def test_no_sender_is_unknown() -> None:
    a = inbound(sender=None)
    assert status_of(a.message_id, a).reasons == ("sender_absent",)


def test_stage_b_listed_against_unlisted_sender() -> None:
    a = inbound(sender=BOT)
    got = status_of(a.message_id, a)
    listed = finalize_message(
        got.status,
        got.basis,
        got.reasons,
        got.evidence_message_ids,
        automation_sensitive=got.automation_sensitive,
        sender_address=BOT,
        automated=frozenset({BOT}),
    )
    unlisted = finalize_message(
        got.status,
        got.basis,
        got.reasons,
        got.evidence_message_ids,
        automation_sensitive=got.automation_sensitive,
        sender_address=BOT,
        automated=frozenset({"other@example.org"}),
    )
    assert listed.status is MailStatus.NO_ACTION_NEEDED
    assert listed.reasons[-1] == "automated_sender"
    assert unlisted.status is MailStatus.WAITING_ON_ME


def test_stage_b_never_touches_a_flag_waiting() -> None:
    a = inbound(sender=BOT, signals=(signal(flag="flagged"),))
    got = status_of(a.message_id, a)
    assert got.automation_sensitive is False


def test_self_unknown_and_unverified() -> None:
    a = inbound()
    unknown = status_of(a.message_id, a, self_set=SelfSet.of([], verified=False))
    assert (unknown.status, unknown.reasons) == (MailStatus.UNKNOWN, ("self_unknown",))
    unverified = status_of(a.message_id, a, self_set=SelfSet.of([OWNER], verified=False))
    assert unverified.status is MailStatus.WAITING_ON_ME
    assert unverified.reasons[-1] == "self_unverified"
    assert SelfSet.of([], verified=True).state is SelfState.UNKNOWN


# --- owner-authored and waiting_on_others ------------------------------------------------


def test_waiting_on_others_plain_and_resolved_by_a_later_inbound() -> None:
    s = owned(minutes=10, subject="Question")
    assert status_of(s.message_id, s).status is MailStatus.WAITING_ON_OTHERS
    reply = inbound("cmsg_a0000009", minutes=30, subject="RE: Question")
    got = status_of(s.message_id, s, reply)
    assert (got.status, got.reasons) == (
        MailStatus.NO_ACTION_NEEDED,
        ("owner_authored", "superseded_by_later_message"),
    )
    assert got.evidence_message_ids == (s.message_id, reply.message_id)


def test_an_owner_forward_by_prefix_and_by_verb_match() -> None:
    s = owned(subject="FW: Budget", note="FYI")
    assert status_of(s.message_id, s).status is MailStatus.FORWARDED_FOR_REFERENCE
    a = inbound(signals=(signal(verb=104, verb_minutes=10),))
    plain = owned(
        subject="Budget", note="please approve", signals=(signal(in_reply_to="<a1@example.org>"),)
    )
    got = status_of(plain.message_id, a, plain)
    assert (got.status, got.basis) == (MailStatus.FORWARDED_FOR_ACTION, StatusBasis.MAIL_CLIENT)
    assert "owner_forward_verb" in got.reasons


# --- newest wins per item -------------------------------------------------------------


def test_a_supplementary_complete_after_flagged_wins() -> None:
    a = inbound(
        signals=(
            signal(flag="flagged", modified_minutes=10, window_end=60, ordinal=1),
            signal(flag="complete", modified_minutes=50, window_end=30, ordinal=4),
        )
    )
    assert status_of(a.message_id, a).status is MailStatus.NO_ACTION_NEEDED


def test_an_older_file_backfilled_later_does_not_regress() -> None:
    newer = signal(flag="complete", window_end=120, digest="b" * 64)
    older = signal(flag="flagged", window_end=60, digest="c" * 64)
    for order in ((newer, older), (older, newer)):
        assert status_of("cmsg_a0000001", inbound(signals=order)).status is (
            MailStatus.NO_ACTION_NEEDED
        )


def test_a_null_last_modified_sorts_first() -> None:
    a = inbound(
        signals=(
            signal(flag="complete", modified_minutes=None, window_end=500),
            signal(flag="flagged", modified_minutes=1, window_end=10),
        )
    )
    assert status_of(a.message_id, a).status is MailStatus.WAITING_ON_ME


def test_flags_combine_across_items() -> None:
    a = inbound(
        signals=(
            signal(item="citm_00000001", flag="complete"),
            signal(item="citm_00000002", flag="flagged"),
        )
    )
    assert status_of(a.message_id, a).status is MailStatus.WAITING_ON_ME


# --- conversation status --------------------------------------------------------------


def test_the_conversation_waits_when_any_message_does() -> None:
    a = inbound(minutes=0)
    s = owned("cmsg_b0000009", minutes=-30, subject="Earlier")
    _, conversation = compute_conversation([a, s], [], SELF)
    assert conversation is not None
    assert conversation.status is MailStatus.WAITING_ON_ME
    assert conversation.latest_message_id == a.message_id
    assert conversation.evidence_message_ids == (a.message_id,)


def test_the_conversation_follows_its_latest_message_otherwise() -> None:
    a = inbound(minutes=0)
    b = owned(minutes=10)
    _, conversation = compute_conversation([a, b], [], SELF)
    assert conversation is not None
    assert conversation.status is MailStatus.WAITING_ON_OTHERS


def test_stage_b_on_a_conversation_falls_back_to_the_latest_message() -> None:
    a = inbound(sender=BOT, minutes=0)
    later = inbound("cmsg_a0000002", minutes=5, to=(ALICE,), cc=(OWNER,))
    statuses, _ = compute_conversation([a, later], [], SELF)
    times = {a.message_id: a.message_time, later.message_id: later.message_time}
    senders = {a.message_id: BOT, later.message_id: ALICE}
    members = [(s, times[s.message_id], senders[s.message_id]) for s in statuses]
    assert finalize_conversation(members, automated=frozenset()).status is MailStatus.WAITING_ON_ME
    assert finalize_conversation(members, automated=frozenset({BOT})).status is (
        MailStatus.NO_ACTION_NEEDED
    )


def test_a_message_without_a_conversation_has_no_conversation_row() -> None:
    a = inbound(conversation_id=None)
    statuses, conversation = compute_conversation([a], [], SELF)
    assert conversation is None
    assert statuses[0].status is MailStatus.WAITING_ON_ME


def test_two_messages_without_a_conversation_are_refused() -> None:
    with pytest.raises(ValueError):
        compute_conversation(
            [inbound(conversation_id=None), inbound("cmsg_a0000002", conversation_id=None)],
            [],
            SELF,
        )


# --- the forward-note text ------------------------------------------------------------


@pytest.mark.parametrize(
    ("basis", "flags", "new_only", "expected"),
    [
        ("unique_body", (), None, "note"),
        ("body_content", ("quoted_chain_removed",), None, "note"),
        ("producer_derived_text", ("quoted_chain_removed",), None, "note"),
        ("body_content", ("quoted_chain_retained",), None, None),
        ("body_content", (), None, None),
        ("body_content", (), True, "note"),
        ("body_content", (), False, None),
    ],
)
def test_forward_note_text(
    basis: str, flags: tuple[str, ...], new_only: bool | None, expected: str | None
) -> None:
    assert forward_note_text("note", basis, flags, new_only) == expected
    assert forward_note_text(None, "unique_body", (), True) is None


def test_message_id_token() -> None:
    assert message_id_token(" <a@example.org> ") == "a@example.org"
    assert message_id_token("a@example.org") == "a@example.org"
    assert message_id_token("<>") is None
    assert message_id_token(None) is None


# --- determinism ----------------------------------------------------------------------


def _corpus() -> list[MessageFacts]:
    return [
        inbound("cmsg_a0000001", minutes=0, signals=(signal(verb=104, verb_minutes=12),)),
        owned("cmsg_b0000001", minutes=12, subject="FW: Budget", note="please review"),
        inbound("cmsg_a0000002", minutes=20, subject="RE: Budget", cc=(OWNER,), to=(ALICE,)),
        owned("cmsg_b0000002", minutes=25, subject="RE: Budget"),
        inbound("cmsg_a0000003", minutes=40, sender=BOT),
    ]


def test_shuffled_inputs_give_an_identical_projection_and_digest() -> None:
    corpus = _corpus()
    reference = compute_conversation(corpus, [], SELF)
    digest = inputs_sha256(corpus, [], SELF)
    rng = random.Random(20261129)  # noqa: S311 - a shuffle, not security
    for _ in range(25):
        shuffled = corpus[:]
        rng.shuffle(shuffled)
        shuffled = [
            replace(m, signals=tuple(rng.sample(m.signals, len(m.signals)))) for m in shuffled
        ]
        assert compute_conversation(shuffled, [], SELF) == reference
        assert inputs_sha256(shuffled, [], SELF) == digest


def test_the_digest_moves_with_the_facts_and_the_self_set() -> None:
    corpus = _corpus()
    digest = inputs_sha256(corpus, [], SELF)
    assert inputs_sha256(corpus, [], SelfSet.of([OWNER], verified=False)) != digest
    changed = [replace(corpus[0], note="x"), *corpus[1:]]
    assert inputs_sha256(changed, [], SELF) != digest
    assert RULE_VERSION == "mail_status_v1"


# --- WP-MS2 C1: a reply is never a forward (F7) ---------------------------------------


@pytest.mark.parametrize("subject", ["RE: Budget", "re: Budget", "AW: Budget", " Re: RE: Budget"])
def test_a_verb_104_with_only_a_threaded_reply_stays_forwarded(subject: str) -> None:
    a = inbound(signals=(signal(verb=104, verb_minutes=10),))
    reply = owned(
        subject=subject,
        note="please handle this",
        minutes=10,
        signals=(signal(in_reply_to="<a1@example.org>"),),
    )
    statuses, _ = compute_conversation([a, reply], [], SELF)
    got = {s.message_id: s for s in statuses}
    assert (got[a.message_id].status, got[a.message_id].reasons) == (
        MailStatus.FORWARDED,
        ("verb_forward", "forward_message_not_captured"),
    )
    assert got[a.message_id].evidence_message_ids == (a.message_id,)
    # The reply keeps its owner-reply status: no forward classification.
    assert (got[reply.message_id].status, got[reply.message_id].reasons) == (
        MailStatus.WAITING_ON_OTHERS,
        ("owner_authored", "no_reply_since"),
    )


def test_a_reply_is_skipped_for_a_later_threaded_forward() -> None:
    a = inbound(signals=(signal(verb=104, verb_minutes=10),))
    reply = owned(
        "cmsg_b0000001",
        subject="RE: Budget",
        note="please handle",
        minutes=10,
        signals=(signal(in_reply_to="<a1@example.org>"),),
    )
    forward = owned(
        "cmsg_b0000002",
        subject="Budget",
        note="FYI",
        minutes=20,
        imid="<b2@example.com>",
        signals=(signal(in_reply_to="<a1@example.org>"),),
    )
    got = status_of(a.message_id, a, reply, forward)
    assert (got.status, got.evidence_message_ids) == (
        MailStatus.FORWARDED_FOR_REFERENCE,
        (a.message_id, forward.message_id),
    )


# --- WP-MS2 C1: rule-branch fixtures (F5) ---------------------------------------------


def test_an_inbound_at_the_same_time_does_not_supersede_an_owner_message() -> None:
    """`owner_since_ge`: since is strict for the owner precedence too."""
    s = owned(minutes=10, subject="Question")
    same = inbound("cmsg_a0000009", minutes=10, subject="RE: Question")
    got = status_of(s.message_id, s, same)
    assert (got.status, got.reasons) == (
        MailStatus.WAITING_ON_OTHERS,
        ("owner_authored", "no_reply_since"),
    )


def test_a_flag_reads_the_flagged_item_over_a_newer_not_flagged_one() -> None:
    """Any item's current `flagged` wins over another item's newer state.

    R1's `flag_only_newest_item` mutant is equivalent to the rule as written (the
    deciding signal is drawn from the flagged items first; checked exhaustively over
    1,885 signal sets of up to three items in WP-MS2 C1), so this pins the behaviour.
    """
    a = inbound(
        signals=(
            signal(item="citm_00000001", flag="flagged", modified_minutes=1),
            signal(item="citm_00000002", flag="not_flagged", modified_minutes=50),
        )
    )
    got = status_of(a.message_id, a)
    assert (got.status, got.reasons) == (MailStatus.WAITING_ON_ME, ("flag_flagged",))
    assert got.client.flag_status == "flagged"


def test_within_one_file_the_lowest_ordinal_wins() -> None:
    """`ordinal_highest`: equal item, time, window and file: the lowest ordinal is current."""
    first = signal(flag="complete", ordinal=1)
    second = signal(flag="flagged", ordinal=2)
    for order in ((first, second), (second, first)):
        got = status_of("cmsg_a0000001", inbound(signals=order))
        assert (got.status, got.client.flag_status) == (MailStatus.NO_ACTION_NEEDED, "complete")


def test_a_conversation_index_child_in_another_conversation_is_not_threaded() -> None:
    """`index_cross_conv`: the index link holds within A's conversation only (Q11)."""
    parent = "01" * 22
    a = inbound(signals=(signal(index=parent),))
    other = owned(
        conversation_id="conv-other",
        subject="Budget",
        signals=(signal(index=parent + "ab" * 5),),
    )
    got = status_of(a.message_id, a, linked=(other,))
    assert (got.status, got.reasons) == (MailStatus.WAITING_ON_ME, ("owner_on_to", "no_response"))


def test_an_equal_conversation_index_is_not_a_child() -> None:
    """`index_equal_links`: the same index is not threaded; inference answers instead."""
    parent = "01" * 22
    a = inbound(signals=(signal(index=parent),))
    b = owned(subject="Budget", signals=(signal(index=parent),))
    got = status_of(a.message_id, a, b)
    assert (got.status, got.basis, got.reasons) == (
        MailStatus.REPLIED,
        StatusBasis.INFERRED,
        ("inferred_default_reply",),
    )


def test_a_verb_104_prefers_a_threaded_fw_over_an_earlier_plain_one() -> None:
    """`fw_pref_removed`: among threaded candidates an FW/Fwd one first."""
    a = inbound(signals=(signal(verb=104, verb_minutes=10),))
    plain = owned(
        "cmsg_b0000001",
        subject="Budget",
        note="please approve",
        minutes=10,
        signals=(signal(in_reply_to="<a1@example.org>"),),
    )
    forward = owned(
        "cmsg_b0000002",
        subject="FW: Budget",
        note="FYI",
        minutes=30,
        imid="<b2@example.com>",
        signals=(signal(in_reply_to="<a1@example.org>"),),
    )
    got = status_of(a.message_id, a, plain, forward)
    assert (got.status, got.evidence_message_ids) == (
        MailStatus.FORWARDED_FOR_REFERENCE,
        (a.message_id, forward.message_id),
    )


def test_a_verb_104_takes_the_earliest_of_two_threaded_forwards() -> None:
    """`fw_latest_not_earliest`: the earliest matched forward."""
    a = inbound(signals=(signal(verb=104, verb_minutes=10),))
    early = owned(
        "cmsg_b0000002",
        subject="FW: Budget",
        note="FYI",
        minutes=10,
        signals=(signal(in_reply_to="<a1@example.org>"),),
    )
    late = owned(
        "cmsg_b0000001",
        subject="FW: Budget",
        note="please approve",
        minutes=40,
        imid="<b2@example.com>",
        signals=(signal(in_reply_to="<a1@example.org>"),),
    )
    got = status_of(a.message_id, a, early, late)
    assert (got.status, got.evidence_message_ids) == (
        MailStatus.FORWARDED_FOR_REFERENCE,
        (a.message_id, early.message_id),
    )


#: The digest of `_corpus()` under SELF (a golden: the stored `inputs_sha256`).
#: WP-SELFADDR moved it: the `sender` key and the self rule `self_from_sent_lane_v3`;
#: C1 (R1 F1) again: the `acting` key (the sent-lane acting address is an input).
CORPUS_DIGEST: Final = "ac0d7a1638dfaeab5c12129506deb9d5e3aed50bdcd9484be49ab771cb31c351"


def test_the_digest_canonical_document_is_pinned() -> None:
    """`digest_no_signals`: every canonical key, and the corpus digest itself, are fixed."""
    assert set(_corpus()[0].canonical()) == {
        "acting",
        "bcc",
        "cc",
        "conversation_id",
        "from",
        "internet_message_id",
        "message_id",
        "message_time",
        "note_sha256",
        "sender",
        "sender_address",
        "signals",
        "subject_prefix",
        "to",
    }
    assert inputs_sha256(_corpus(), [], SELF) == CORPUS_DIGEST


# --- the acting address (WP-SELFADDR, `self_from_sent_lane_v3`) -----------------------

COLLEAGUE: Final = "colleague@example.org"


def test_the_acting_address_is_the_sender_when_present_else_the_from() -> None:
    on_behalf = replace(owned(), from_addresses=(COLLEAGUE,), sender_addresses=(OWNER,))
    assert on_behalf.acting_addresses == (OWNER,)
    assert owned().acting_addresses == (OWNER,)  # no sender: the from
    assert SELF.authored(on_behalf)
    own_mail = replace(inbound(sender=COLLEAGUE), sender_addresses=(COLLEAGUE,))
    assert not SELF.authored(own_mail)


def test_a_reply_sent_on_behalf_is_the_owner_replying() -> None:
    """`from` the colleague, `sender` the owner: A is replied, the reply waits on others."""
    a = inbound()
    b = replace(
        owned(signals=(signal(in_reply_to="<a1@example.org>"),)),
        from_addresses=(COLLEAGUE,),
        sender_addresses=(OWNER,),
    )
    got = status_of(a.message_id, a, b)
    assert (got.status, got.basis, got.evidence_message_ids) == (
        MailStatus.REPLIED,
        StatusBasis.THREADED,
        (a.message_id, b.message_id),
    )
    assert status_of(b.message_id, a, b).status is MailStatus.WAITING_ON_OTHERS


def test_the_colleagues_own_mail_is_not_the_owners_even_when_from_is_in_the_set() -> None:
    """A from address in the set does not make the message the owner's when the sender is not."""
    both = SelfSet.of([OWNER, COLLEAGUE], verified=True)
    a = replace(inbound(sender=COLLEAGUE), sender_addresses=(ALICE,))
    got = status_of(a.message_id, a, self_set=both)
    assert StatusReason.OWNER_AUTHORED not in got.reasons


def test_a_linked_reply_sent_on_behalf_in_another_conversation_answers() -> None:
    """Q11 over the acting address: the linked owner message of another conversation."""
    a = inbound()
    b = replace(
        owned(conversation_id="conv-2", signals=(signal(in_reply_to="<a1@example.org>"),)),
        from_addresses=(COLLEAGUE,),
        sender_addresses=(OWNER,),
    )
    got = status_of(a.message_id, a, linked=(b,))
    assert (got.status, got.basis) == (MailStatus.REPLIED, StatusBasis.THREADED)


def test_no_acting_address_is_sender_absent_and_a_sender_alone_is_enough() -> None:
    nobody = inbound(sender=None, to=("list@example.org",))
    assert status_of(nobody.message_id, nobody).reasons[0] == "sender_absent"
    sender_only = replace(nobody, sender_addresses=(ALICE,))
    assert status_of(sender_only.message_id, sender_only).reasons[0] == "owner_not_addressed"


def test_the_sender_is_an_input_of_the_digest() -> None:
    a = inbound()
    assert inputs_sha256([a], [], SELF) != inputs_sha256(
        [replace(a, sender_addresses=(OWNER,))], [], SELF
    )


def test_the_self_fingerprint_names_rule_v3_so_every_v2_row_is_stale() -> None:
    """WP-SELFADDR (3): the stored v2 fingerprint never equals a v3 one, same addresses."""

    def fingerprint(rule: str) -> str:
        document = {"addresses": [OWNER], "rule": rule, "state": "derived"}
        encoded = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(encoded.encode()).hexdigest()

    v2, v3 = fingerprint("self_from_sent_lane_v2"), fingerprint("self_from_sent_lane_v3")
    assert SELF.fingerprint == v3 != v2


# --- C1/C2: the sent-lane acting address and the authorship case-fold (R1 F3) ----------

BOUNCE: Final = "list-bounces@lists.example.net"


def test_a_sent_lane_message_acts_only_through_its_sent_observations() -> None:
    """C2: a sent-lane message's acting addresses are its sent observations' own, only."""
    # The echo's bounce `sender` (merged in) never authors the owner's own post.
    echo = replace(
        owned(), sender_addresses=(BOUNCE,), sent_lane=True, sent_acting_addresses=(OWNER,)
    )
    assert echo.acting_addresses == (OWNER,)
    assert SELF.authored(echo)
    # The on-behalf post whose inbox copy came first: the merged rows say `from` the
    # colleague and no `sender`, the sent observation says the owner.
    on_behalf = replace(
        owned(),
        from_addresses=(COLLEAGUE,),
        sent_lane=True,
        sent_acting_addresses=(OWNER,),
    )
    assert on_behalf.acting_addresses == (OWNER,)
    assert SELF.authored(on_behalf)
    # No fallback to the merged rows: a sent observation with no address acts for nobody.
    assert replace(echo, sent_acting_addresses=()).acting_addresses == ()
    # Off the sent lane, the `sender` acts (WP-SELFADDR): the list relays a colleague.
    relayed = replace(
        inbound(sender=COLLEAGUE), sender_addresses=(BOUNCE,), sent_acting_addresses=(OWNER,)
    )
    assert relayed.acting_addresses == (BOUNCE,)
    assert not SELF.authored(relayed)


def test_the_owners_own_list_post_waits_on_others_despite_the_echo() -> None:
    """The status of the echoed post is the owner's, not an unaddressed inbound one."""
    echo = replace(
        owned(),
        sender_addresses=(BOUNCE,),
        sent_lane=True,
        sent_acting_addresses=(OWNER,),
        to_addresses=("team@lists.example.net",),
    )
    got = status_of(echo.message_id, echo)
    assert got.status is MailStatus.WAITING_ON_OTHERS
    assert StatusReason.OWNER_AUTHORED in got.reasons


def test_the_acting_address_is_an_input_of_the_digest() -> None:
    a = replace(owned(), sender_addresses=(BOUNCE,), sent_lane=True, sent_acting_addresses=(OWNER,))
    assert inputs_sha256([a], [], SELF) != inputs_sha256(
        [replace(a, sent_acting_addresses=(BOUNCE,))], [], SELF
    )


def test_authorship_case_folds_the_acting_address() -> None:
    """R1 F3: `SelfSet.authored` folds the message's addresses as the set folds its own.

    The German sharp s is where case-folding and `.lower()` differ: `"ß".lower()`
    stays `"ß"`, `"ß".casefold()` is `"ss"`. Dropping the fold (or using
    `.lower()`) leaves `straße@...` outside a set that holds `strasse@...`.
    """
    owner = "straße@example.com"
    assert owner.lower() != owner.casefold()
    folded = SelfSet.of([owner], verified=True)
    assert folded.addresses == frozenset({"strasse@example.com"})
    assert folded.authored(replace(owned(), from_addresses=(owner,)))
    assert folded.authored(replace(owned(), from_addresses=("  STRASSE@EXAMPLE.COM ",)))
