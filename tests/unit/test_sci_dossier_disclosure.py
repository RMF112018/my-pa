"""SCI-WP09 slice 1: disclosure, redaction and remote-client parity (SCI-T048). Synthetic only."""

from __future__ import annotations

import itertools
import json
from dataclasses import replace

import pytest

from my_pa.domain.sci_dossier.disclosure import (
    CLIENT_POLICIES,
    LABEL_PREFIX,
    REMOTE_CLIENTS,
    REMOTE_POLICY,
    Audience,
    ClientPolicy,
    SectionAuthorization,
    redact,
)
from my_pa.domain.sci_dossier.vocabulary import (
    ClientClass,
    Disclosure,
    DossierRefusalError,
    EpistemicLabel,
    SectionKind,
)
from tests.unit.sci_dossier_scene import ACTIVITY, DOC, KNOWLEDGE, MAIL, PRIVATE_MAIL, dossier

EVERYTHING = SectionAuthorization.everything()


def _texts(value: object) -> set[str]:
    """Every string leaf of a JSON value (the information a view carries)."""
    if isinstance(value, str):
        return {value}
    if isinstance(value, dict):
        return set().union(*(_texts(item) for item in value.values()), set())
    if isinstance(value, list):
        return set().union(*(_texts(item) for item in value), set())
    return set()


def _placeholders(value: object) -> list[str]:
    if isinstance(value, dict):
        if set(value) == {"placeholder"}:
            return [str(value["placeholder"])]
        return [p for item in value.values() for p in _placeholders(item)]
    if isinstance(value, list):
        return [p for item in value for p in _placeholders(item)]
    return []


_VIEW_ONLY = {"sci-dossier-view-v1", "local", "remote", "not_authorized", "withheld", "local_only"}


def test_the_four_remote_clients_share_one_identical_policy() -> None:
    assert {ClientClass.CHATLLM, ClientClass.CHATGPT, ClientClass.GROK, ClientClass.CLAUDE} == (
        REMOTE_CLIENTS
    )
    assert set(CLIENT_POLICIES) == set(ClientClass)
    policies = {CLIENT_POLICIES[client] for client in REMOTE_CLIENTS}
    assert policies == {REMOTE_POLICY}
    assert all(CLIENT_POLICIES[client] is REMOTE_POLICY for client in REMOTE_CLIENTS)
    assert REMOTE_POLICY.visible == frozenset({Disclosure.CLOUD_ELIGIBLE})
    assert REMOTE_POLICY.audience is Audience.REMOTE


@pytest.mark.parametrize(
    "sections",
    [
        frozenset(SectionKind),
        frozenset({SectionKind.CONSEQUENCE, SectionKind.EVIDENCE}),
        frozenset(),
    ],
)
def test_remote_clients_receive_byte_identical_views(sections: frozenset[SectionKind]) -> None:
    built = dossier()
    authorization = SectionAuthorization(sections)
    views = [redact(built, client, authorization) for client in sorted(REMOTE_CLIENTS)]
    assert len({view.canonical for view in views}) == 1
    assert len({view.digest() for view in views}) == 1
    assert len({view.rendered for view in views}) == 1


def test_remote_view_hides_local_only_and_withheld_with_typed_placeholders() -> None:
    view = redact(dossier(), ClientClass.CLAUDE, EVERYTHING)
    document = json.loads(view.canonical)
    assert MAIL in view.visible_handles and ACTIVITY in view.visible_handles
    assert DOC not in view.visible_handles and PRIVATE_MAIL not in view.visible_handles
    assert PRIVATE_MAIL not in view.canonical and DOC not in view.canonical
    reasons = _placeholders(document)
    assert "withheld" in reasons and "local_only" in reasons
    # Five evidence handles: two hidden, each by a typed placeholder rather than a gap.
    assert len(document["evidence"]) == 5
    assert sorted(_placeholders(document["evidence"])) == ["local_only", "withheld"]
    # The expedite alternative cites the local-only document: its claim is a placeholder.
    expedite = next(a for a in document["alternatives"] if a.get("alternative_id") == "expedite")
    assert expedite["claims"] == [{"placeholder": "local_only"}]


def test_local_view_shows_local_only_but_never_withheld() -> None:
    view = redact(dossier(), ClientClass.LOCAL, EVERYTHING)
    assert DOC in view.visible_handles
    assert PRIVATE_MAIL not in view.visible_handles
    assert PRIVATE_MAIL not in view.canonical
    assert _placeholders(json.loads(view.canonical)) == ["withheld", "withheld"]


def test_a_withheld_item_is_a_placeholder_with_reason_not_a_silent_omission() -> None:
    view = redact(dossier(), ClientClass.LOCAL, EVERYTHING)
    document = json.loads(view.canonical)
    assert {"placeholder": "withheld"} in document["consequence"]
    assert len(document["consequence"]) == len(dossier().consequence)
    assert "[withheld: withheld]" in view.rendered


def test_an_unauthorized_section_is_one_placeholder_without_a_count() -> None:
    view = redact(
        dossier(), ClientClass.GROK, SectionAuthorization(frozenset({SectionKind.WINDOW}))
    )
    document = json.loads(view.canonical)
    for section in ("consequence", "alternatives", "calculations", "coverage", "evidence"):
        assert document[section] == {"placeholder": "not_authorized"}
    assert view.visible_handles == {}
    assert view.visible_receipts == {}
    assert view.visible_alternatives == frozenset()


def test_a_local_only_section_reaches_no_remote_client() -> None:
    levels = dict.fromkeys(SectionKind, Disclosure.CLOUD_ELIGIBLE)
    levels[SectionKind.CALCULATIONS] = Disclosure.LOCAL_ONLY
    built = dossier(section_disclosure=levels)
    view = redact(built, ClientClass.CHATGPT, EVERYTHING)
    assert view.visible_receipts == {}
    # The calculation line rests on a local-only receipt, so it is hidden too.
    assert not any(
        line.startswith(LABEL_PREFIX[EpistemicLabel.CALCULATION]) for line in view.rendered
    )
    assert redact(built, ClientClass.LOCAL, EVERYTHING).visible_receipts


def test_the_view_digest_differs_from_the_full_digest() -> None:
    built = dossier()
    for client in ClientClass:
        assert redact(built, client, EVERYTHING).digest() != built.digest()
    assert redact(built, ClientClass.LOCAL, EVERYTHING).digest() != (
        redact(built, ClientClass.CLAUDE, EVERYTHING).digest()
    )


def test_redaction_is_monotone() -> None:
    built = dossier()
    full = _texts(json.loads(built.canonical()))
    kinds = sorted(SectionKind)
    subsets = [
        frozenset(combo)
        for size in range(len(kinds) + 1)
        for combo in itertools.combinations(kinds, size)
    ]
    for client in (ClientClass.LOCAL, ClientClass.CLAUDE):
        shown = {
            sections: _texts(
                json.loads(redact(built, client, SectionAuthorization(sections)).canonical)
            )
            for sections in subsets
        }
        for sections, texts in shown.items():
            assert texts - _VIEW_ONLY <= full, (client, sections)
        for small, large in itertools.product(subsets, repeat=2):
            if small <= large:
                assert shown[small] - _VIEW_ONLY <= shown[large], (client, small, large)
    for sections in subsets:
        authorization = SectionAuthorization(sections)
        remote = _texts(json.loads(redact(built, ClientClass.CLAUDE, authorization).canonical))
        local = _texts(json.loads(redact(built, ClientClass.LOCAL, authorization).canonical))
        assert remote - _VIEW_ONLY <= local


def test_a_candidate_is_rendered_as_a_candidate_never_as_a_fact() -> None:
    view = redact(dossier(), ClientClass.CHATLLM, EVERYTHING)
    candidate = [line for line in view.rendered if "may run late again" in line]
    assert candidate == [
        f"Candidate (unreviewed): The fabricator may run late again. "
        f"{dossier().handle_map()[KNOWLEDGE].citation}"
    ]
    facts = [line for line in view.rendered if line.startswith("Fact:")]
    assert facts and not any("may run late" in line for line in facts)


def test_a_gap_is_rendered_explicitly() -> None:
    view = redact(dossier(), ClientClass.CLAUDE, EVERYTHING)
    assert "Gap: pdi HISTORICAL_VERSION_UNAVAILABLE (clock_unmapped)" in view.rendered


def test_redaction_refuses_raw_inputs() -> None:
    with pytest.raises(DossierRefusalError):
        redact(dossier(), "claude", EVERYTHING)  # type: ignore[arg-type]
    with pytest.raises(DossierRefusalError):
        SectionAuthorization({SectionKind.WINDOW})  # type: ignore[arg-type]
    with pytest.raises(DossierRefusalError):
        SectionAuthorization(frozenset({"window"}))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="withheld"):
        ClientPolicy(Audience.LOCAL, frozenset(Disclosure), may_request_analysis=True)


def test_a_policy_change_for_one_remote_client_breaks_parity() -> None:
    """Planted control: a diverging policy object would be seen by the parity test."""
    diverged = dict(CLIENT_POLICIES) | {
        ClientClass.GROK: replace(
            REMOTE_POLICY, visible=frozenset({Disclosure.CLOUD_ELIGIBLE, Disclosure.LOCAL_ONLY})
        )
    }
    assert len({diverged[client] for client in REMOTE_CLIENTS}) == 2
