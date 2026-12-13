"""WP-MPL: the pure mail project link rules (`domain.search.mail_project_links`).

Every identifier, number and subject here is invented.
"""

from __future__ import annotations

import re

import pytest

from my_pa.domain.search.mail_project_links import (
    DETERMINISTIC_MAX_TIER,
    DETERMINISTIC_METHODS,
    EVIDENCE_SHAPE,
    METHOD_SHAPE,
    METHOD_TIERS,
    SUGGESTED_TIER,
    Hit,
    Link,
    LinkMethod,
    MessageFact,
    ProjectKeys,
    chunk_project,
    decides,
    derive,
    evidence_for_token,
    filter_projects,
    is_alias_token,
    is_number_token,
    is_storable,
    project_tokens,
    token_pattern,
)

A = "prj_mplunitaaaa0001"
B = "prj_mplunitbbbb0002"


def _found(text: str, tokens: list[str]) -> list[str]:
    return [m.group(1).lower() for m in re.finditer(token_pattern(tokens), text, re.IGNORECASE)]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("RE: N302602 submittal", ["n302602"]),
        ("re: n302602-01 pay app", ["n302602"]),
        ("file_N302602_rev.pdf", ["n302602"]),
        ("(N302602)", ["n302602"]),
        ("N3026021 is another job", []),
        ("AN302602 is not it", []),
        ("N30260 alone", ["n30260"]),
        ("N302602 and N30260 both", ["n302602", "n30260"]),
        ("N302602 N30260", ["n302602", "n30260"]),
        ("nothing here", []),
    ],
)
def test_a_token_matches_only_as_a_whole_token_case_insensitive(
    text: str, expected: list[str]
) -> None:
    assert _found(text, ["N302602", "N30260"]) == expected


def test_the_short_token_never_matches_inside_the_long_one() -> None:
    assert _found("Job N302602 kickoff", ["N30260"]) == []
    assert _found("Job N302602 kickoff", ["N302602"]) == ["n302602"]


def test_a_dot_in_a_token_is_literal() -> None:
    assert _found("job 23.045 starts", ["23.045"]) == ["23.045"]
    assert _found("job 23x045 starts", ["23.045"]) == []


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("N302602", True),
        ("23-045", True),
        ("2304", False),
        ("2025", False),
        ("1000", False),
        ("23045", False),
        ("230450", True),
        ("23-04", True),
        ("N302602\n", False),
        ("Residences", False),
        ("N30", False),
        ("N302 602", False),
        ("N302602-", False),
        ("N_302602", False),
    ],
)
def test_the_number_token_shape(value: str, ok: bool) -> None:
    assert is_number_token(value) is ok


def test_token_pattern_refuses_a_non_token() -> None:
    with pytest.raises(ValueError):
        token_pattern(["Residences"])
    with pytest.raises(ValueError):
        token_pattern([])


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("N302602", True),
        ("BPC-2026-01107", True),
        ("TBR-2026", True),
        ("Phase-2", False),
        ("Lot-12", False),
        ("Tower-3", False),
        ("2025.12", False),
        ("230450", False),  # digit-only: a project number, never an alias
        ("N302", False),
        ("Residences", False),
    ],
)
def test_the_alias_token_shape(value: str, ok: bool) -> None:
    assert is_alias_token(value) is ok


def test_tokens_come_from_numbers_and_number_shaped_aliases_and_a_shared_token_is_dropped() -> None:
    tokens, ambiguous = project_tokens(
        [
            ProjectKeys(
                A, "N302602", ("Residences", "TBR-2026", "SHR-2026-01", "Phase-2", "Lot-12")
            ),
            ProjectKeys(B, "230450", ("shr-2026-01", "Golf", "Tower-3", "2025.12", "230451")),
        ]
    )
    assert tokens == {"n302602": A, "tbr-2026": A, "230450": B}
    assert ambiguous == 1


@pytest.mark.parametrize(
    ("link", "ok"),
    [
        (Link("m1", A, "title_rule", 2, "sig:csg_x1"), True),
        (Link("m1", A, "title_rule", 2, "sig:RE N302602 pay app"), False),
        (Link("m1", A, "title_rule", 2, "sig:x1\n"), False),
        (Link("m1", A, "title_rule", 2, "sig:" + "x" * 129), False),
        (Link("m1", A, "Title Rule", 2, "sig:x1"), False),
        (Link("m1", A, "title_rule", 0, "sig:x1"), False),
        (Link("m1", A, "neighbour_vote", 9, "nn:x1"), True),
    ],
)
def test_a_link_is_storable_only_when_the_table_would_admit_it(link: Link, ok: bool) -> None:
    assert is_storable(link) is ok


def test_evidence_is_a_hash_never_the_token() -> None:
    evidence = evidence_for_token("N302602")
    assert re.match(EVIDENCE_SHAPE, evidence)
    assert "302602" not in evidence
    assert evidence == evidence_for_token("n302602")


def test_every_method_is_shaped_and_deterministic_tiers_sit_below_the_suggested_tier() -> None:
    assert all(re.match(METHOD_SHAPE, method) for method in DETERMINISTIC_METHODS)
    assert max(METHOD_TIERS.values()) == DETERMINISTIC_MAX_TIER < SUGGESTED_TIER
    assert (
        METHOD_TIERS[LinkMethod.NUMBER_SUBJECT]
        < METHOD_TIERS[LinkMethod.TITLE_RULE]
        < METHOD_TIERS[LinkMethod.PARTICIPANT]
        < METHOD_TIERS[LinkMethod.CONVERSATION]
    )


def _hit(message: str, project: str, method: LinkMethod, evidence: str = "sig:x1") -> Hit:
    return Hit(message, project, method, evidence)


def test_each_method_yields_its_own_row_with_the_smallest_evidence() -> None:
    derived = derive(
        [MessageFact("m1", None)],
        [
            _hit("m1", A, LinkMethod.NUMBER_SUBJECT, "tok:bbbb"),
            _hit("m1", A, LinkMethod.NUMBER_SUBJECT, "tok:aaaa"),
            _hit("m1", A, LinkMethod.TITLE_RULE, "sig:s2"),
            _hit("m1", A, LinkMethod.PARTICIPANT, "ppt:p1"),
        ],
    )
    assert [(link.method, link.evidence) for link in derived.links] == [
        ("number_subject", "tok:aaaa"),
        ("participant", "ppt:p1"),
        ("title_rule", "sig:s2"),
    ]
    assert chunk_project(derived.links) == A
    assert derived.counts["links"] == 3
    assert derived.counts["method_number_subject"] == 1


def test_a_hit_on_an_unknown_message_is_ignored() -> None:
    derived = derive([MessageFact("m1", None)], [_hit("m9", A, LinkMethod.TITLE_RULE)])
    assert derived.links == ()
    assert derived.counts["unlinked"] == 1


def test_the_strongest_tier_decides_the_chunk_project() -> None:
    links = [
        Link("m1", A, "number_subject", 1, "tok:aaaa"),
        Link("m1", B, "participant", 3, "ppt:p1"),
    ]
    assert chunk_project(links) == A


def test_two_projects_at_the_strongest_tier_are_ambiguous_and_never_guessed() -> None:
    derived = derive(
        [MessageFact("m1", None)],
        [
            _hit("m1", A, LinkMethod.TITLE_RULE, "sig:s1"),
            _hit("m1", B, LinkMethod.NUMBER_BODY, "tok:bbbb"),
            _hit("m1", A, LinkMethod.PARTICIPANT, "ppt:p1"),
        ],
    )
    assert chunk_project(derived.links) is None
    assert derived.counts["ambiguous"] == 1


def test_a_suggested_tier_never_decides_the_chunk_project() -> None:
    assert chunk_project([Link("m1", A, "neighbour_vote", SUGGESTED_TIER, "nn:x1")]) is None
    assert (
        chunk_project(
            [
                Link("m1", A, "neighbour_vote", SUGGESTED_TIER, "nn:x1"),
                Link("m1", B, "conversation", 4, "msg:m2"),
            ]
        )
        == B
    )


def _participants(count: int) -> list[Link]:
    return [Link("m1", f"prj_mplunitpppp{n:04d}", "participant", 3, "ppt:p1") for n in range(count)]


def test_the_filter_admits_only_the_strongest_tiers_projects() -> None:
    links = [
        Link("m1", A, "number_subject", 1, "tok:aaaa"),
        Link("m1", B, "number_subject", 1, "tok:bbbb"),
        *_participants(2),
    ]
    assert filter_projects(links) == {A, B}  # both top-tier Projects; no participant
    assert filter_projects([Link("m1", A, "neighbour_vote", SUGGESTED_TIER, "nn:x1")]) == set()
    assert filter_projects([]) == set()


def test_participant_links_are_hints_that_never_decide() -> None:
    # Participant-only messages, however few Projects: no filter Project, no chunk Project.
    for count in (1, 2, 3, 12):
        assert filter_projects(_participants(count)) == set()
        assert chunk_project(_participants(count)) is None
    # A stronger tier decides, whatever the participant count.
    assert filter_projects([*_participants(12), Link("m1", A, "title_rule", 2, "sig:s1")]) == {A}
    assert chunk_project([*_participants(12), Link("m1", A, "title_rule", 2, "sig:s1")]) == A


def test_a_conversation_link_now_decides_over_a_participant_hint() -> None:
    links = [Link("m1", A, "participant", 3, "ppt:p1"), Link("m1", B, "conversation", 4, "msg:m2")]
    assert filter_projects(links) == {B}
    assert chunk_project(links) == B


def test_a_message_number_linked_to_two_projects_stays_two_project() -> None:
    links = [
        Link("m1", A, "number_subject", 1, "tok:aaaa"),
        Link("m1", B, "number_subject", 1, "tok:bbbb"),
        *_participants(3),
    ]
    assert filter_projects(links) == {A, B}  # shared site/permit items stay multi-project
    assert chunk_project(links) is None  # ambiguous never guesses


def test_a_participant_hint_is_decided_by_no_helper_but_still_a_link() -> None:
    hint = Link("m1", A, "participant", 3, "ppt:p1")
    assert not decides(hint)
    assert decides(Link("m1", A, "conversation", 4, "msg:m2"))
    assert not decides(Link("m1", A, "neighbour_vote", SUGGESTED_TIER, "nn:x1"))


def test_an_unlinked_message_inherits_its_conversations_one_project() -> None:
    derived = derive(
        [MessageFact("m1", "c1"), MessageFact("m2", "c1"), MessageFact("m3", "c1")],
        [
            _hit("m1", A, LinkMethod.NUMBER_SUBJECT, "tok:aaaa"),
            _hit("m3", A, LinkMethod.PARTICIPANT, "ppt:p1"),
        ],
    )
    inherited = [link for link in derived.links if link.method == "conversation"]
    assert inherited == [Link("m2", A, "conversation", 4, "msg:m1")]
    assert derived.counts["unlinked"] == 0
    assert derived.counts["conflicted"] == 0


def test_a_conversation_that_disagrees_propagates_nothing_and_counts_its_orphans() -> None:
    derived = derive(
        [
            MessageFact("m1", "c1"),
            MessageFact("m2", "c1"),
            MessageFact("m3", "c1"),
            MessageFact("m4", "c1"),
        ],
        [
            _hit("m1", A, LinkMethod.NUMBER_SUBJECT, "tok:aaaa"),
            _hit("m2", B, LinkMethod.NUMBER_SUBJECT, "tok:bbbb"),
        ],
    )
    assert all(link.method != "conversation" for link in derived.links)
    assert derived.counts["conflicted"] == 2
    assert derived.counts["unlinked"] == 2


def test_a_message_already_linked_inherits_nothing_and_no_conversation_is_no_propagation() -> None:
    derived = derive(
        [MessageFact("m1", "c1"), MessageFact("m2", "c1"), MessageFact("m3", None)],
        [
            _hit("m1", A, LinkMethod.NUMBER_SUBJECT, "tok:aaaa"),
            _hit("m2", B, LinkMethod.PARTICIPANT, "ppt:p1"),
        ],
    )
    assert {(link.message_id, link.project_id) for link in derived.links} == {("m1", A), ("m2", B)}
    assert derived.counts["unlinked"] == 1


def test_a_lone_participant_link_never_stamps_its_thread() -> None:
    derived = derive(
        [MessageFact("m1", "c1"), MessageFact("m2", "c1")],
        [_hit("m1", A, LinkMethod.PARTICIPANT, "ppt:p1")],
    )
    assert [link.method for link in derived.links] == ["participant"]
    assert derived.counts["unlinked"] == 1
    assert derived.counts["conflicted"] == 0


def test_a_participant_link_on_another_project_does_not_block_propagation() -> None:
    derived = derive(
        [MessageFact("m1", "c1"), MessageFact("m2", "c1"), MessageFact("m3", "c1")],
        [
            _hit("m1", A, LinkMethod.TITLE_RULE, "sig:s1"),
            _hit("m2", B, LinkMethod.PARTICIPANT, "ppt:p1"),
        ],
    )
    assert Link("m3", A, "conversation", 4, "msg:m1") in derived.links
    assert derived.counts["conflicted"] == 0


def test_the_scope_limits_links_and_counts_while_context_still_propagates() -> None:
    messages = [MessageFact("m1", "c1"), MessageFact("m2", "c1"), MessageFact("m3", None)]
    hits = [
        _hit("m1", A, LinkMethod.NUMBER_SUBJECT, "tok:aaaa"),
        _hit("m3", B, LinkMethod.NUMBER_SUBJECT, "tok:bbbb"),
    ]
    derived = derive(messages, hits, scope=["m2"])
    assert derived.links == (Link("m2", A, "conversation", 4, "msg:m1"),)
    assert derived.counts["messages"] == 1
    assert derived.counts["unlinked"] == 0
    full = derive(messages, hits)
    assert {link for link in full.links if link.message_id == "m2"} == set(derived.links)


def test_a_supplied_conversation_hit_is_refused() -> None:
    with pytest.raises(ValueError):
        derive([MessageFact("m1", "c1")], [_hit("m1", A, LinkMethod.CONVERSATION, "msg:m2")])


def test_derivation_is_order_independent() -> None:
    messages = [MessageFact("m1", "c1"), MessageFact("m2", "c1")]
    hits = [
        _hit("m1", A, LinkMethod.NUMBER_SUBJECT, "tok:aaaa"),
        _hit("m1", A, LinkMethod.TITLE_RULE, "sig:s1"),
    ]
    assert derive(messages, hits) == derive(list(reversed(messages)), list(reversed(hits)))
