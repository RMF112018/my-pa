"""WP-ELR-3a: the deterministic entity proposal pass, its rules and its step.

The rules: a party label naming exactly one entity, an attendee address that is
exactly one entity's, ambiguity and exclusion yielding nothing, and an evidence
digest that moves with the matched key and only with it. The pass: parties
first, never a digest already raised (whatever its state), at most
`max_proposals` written with the rest deferred (only a written row spends the
budget), a failing filing counted and the pass going on, a failing lookup one
count, and closed counts only. The step: composed only with its own switch, on
its own lock and interval, never failing. WP-ELR-3b: attendee rows collapse to
one candidate per (entity, address) whose digest ignores the drifting
representative and counts, and `MY_PA_ENTITY_PROPOSALS_KINDS` (default parties
only) chooses which kinds a pass files.

Every name and address here is invented.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import ClassVar, Final, cast

import apps.worker as worker
import pytest
from pydantic import ValidationError

import my_pa.application.entity_proposals as module
import my_pa.bootstrap.entity_proposals as cli
from my_pa.application.entity_governance import ProposalSuppressedError
from my_pa.application.entity_proposals import (
    ALL_PROPOSAL_KINDS,
    DEFAULT_MAX_PROPOSALS,
    DEFAULT_PROPOSAL_KINDS,
    EntityProposalPass,
    EntityProposalReport,
    EntityProposalSettings,
)
from my_pa.bootstrap.entity_links import ENTITY_LINKS_LOCK_KEY
from my_pa.bootstrap.entity_proposals import ENTITY_PROPOSALS_LOCK_KEY
from my_pa.bootstrap.settings import Settings, SettingsError
from my_pa.domain.relationship.governance import EntityProposalMethod
from my_pa.domain.relationship.proposal_payload import EntityProposalKind
from my_pa.domain.search.entity_links import DirectoryEntry, EntityDirectory, KeyKind
from my_pa.domain.search.entity_proposals import (
    PROPOSAL_COUNTS,
    PROPOSAL_RULES_VERSION,
    PROPOSER,
    AttendeeRow,
    PartyRow,
    attendee_candidates,
    parse_proposal_kinds,
    party_candidates,
)

PRINCIPAL: Final = "prn_proposalsunit001"
DATABASE: Final = "postgresql+psycopg://user@db.invalid/my_pa"
NOW: Final = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
JO: Final = "ent_josample000001"
GLAZING: Final = "ent_glazingco00001"
TWIN_A: Final = "ent_pattwin0000001"
TWIN_B: Final = "ent_pattwin0000002"
OWNER: Final = "ent_owner000000001"
CONSTRAINT: Final = "cst_constraint0001"
MEETING: Final = "mtg_meeting0000001"


def _entry(
    entity_id: str, kind: KeyKind, value: str, *, entity_type: str = "person"
) -> DirectoryEntry:
    return DirectoryEntry(entity_id, entity_type, "active", kind, value)


ENTRIES: Final = [
    _entry(JO, KeyKind.NAME, "Jo Sample"),
    _entry(JO, KeyKind.EMAIL, "jo@example.test"),
    _entry(GLAZING, KeyKind.NAME, "Example Glazing Co.", entity_type="organization"),
    _entry(TWIN_A, KeyKind.NAME, "Pat Twin"),
    _entry(TWIN_B, KeyKind.NAME, "Pat Twin"),
    _entry(TWIN_A, KeyKind.EMAIL, "twin@example.test"),
    _entry(TWIN_B, KeyKind.EMAIL, "twin@example.test"),
    _entry(OWNER, KeyKind.NAME, "Owner Person"),
    _entry(OWNER, KeyKind.EMAIL, "owner@example.test"),
    DirectoryEntry("ent_retired0000001", "person", "inactive", KeyKind.EMAIL, "old@example.test"),
]


def _directory() -> EntityDirectory:
    return EntityDirectory.build(ENTRIES, NOW)


def _party(label: str, n: int = 1) -> PartyRow:
    return PartyRow(f"cpty_party{n:010d}", CONSTRAINT, label)


def _attendee(email: str, n: int = 1) -> AttendeeRow:
    return AttendeeRow(f"matt_attendee{n:07d}", MEETING, email)


# --- the rules ------------------------------------------------------------------


def test_a_party_label_naming_one_entity_is_one_candidate() -> None:
    found, counts = party_candidates(
        [_party("Jo Sample", 1), _party("Example Glazing Co", 2)], _directory()
    )
    assert [c.payload.as_mapping()["entity_id"] for c in found] == [JO, GLAZING]
    assert all(c.kind is EntityProposalKind.BIND_CONSTRAINT_PARTY for c in found)
    assert found[0].payload.as_mapping()["party_assignment_id"] == "cpty_party0000000001"
    assert found[0].payload.as_mapping()["constraint_id"] == CONSTRAINT
    assert counts == {"parties_seen": 2, "candidates": 2}


@pytest.mark.parametrize(
    ("label", "outcome"),
    [
        ("Pat Twin", "ambiguous"),
        ("Somebody Unknown", "no_match"),
        ("Jo", "no_match"),  # one token never names a person
        ("Jo Sampleson", "no_match"),  # never fuzzy
    ],
)
def test_a_party_label_that_is_not_exactly_one_entity_is_no_candidate(
    label: str, outcome: str
) -> None:
    found, counts = party_candidates([_party(label)], _directory())
    assert found == []
    assert counts[outcome] == 1


def test_an_excluded_holder_is_no_candidate() -> None:
    parties, party_counts = party_candidates(
        [_party("Owner Person")], _directory(), frozenset({OWNER})
    )
    attendees, attendee_counts = attendee_candidates(
        [_attendee("owner@example.test")], _directory(), frozenset({OWNER})
    )
    assert parties == attendees == []
    assert party_counts["excluded"] == attendee_counts["excluded"] == 1


def test_an_attendee_address_of_one_active_entity_is_one_candidate() -> None:
    found, counts = attendee_candidates(
        [
            _attendee("JO@Example.test", 1),
            _attendee("twin@example.test", 2),
            _attendee("nobody@example.test", 3),
            _attendee("old@example.test", 4),  # an inactive entity holds nothing
        ],
        _directory(),
    )
    assert len(found) == 1
    assert found[0].kind is EntityProposalKind.BIND_MEETING_ATTENDEE
    assert found[0].payload.as_mapping()["entity_id"] == JO
    assert found[0].payload.as_mapping()["attendee_id"] == "matt_attendee0000001"
    assert found[0].payload.as_mapping()["meeting_id"] == MEETING
    assert found[0].payload.as_mapping()["attendee_count"] == "1"
    assert found[0].payload.as_mapping()["meeting_count"] == "1"
    assert counts == {
        "attendees_seen": 4,
        "attendee_rows_matched": 1,
        "candidates": 1,
        "ambiguous": 1,
        "no_match": 2,
    }


def _row(email: str, meeting: int, attendee: int) -> AttendeeRow:
    return AttendeeRow(f"matt_attendee{attendee:07d}", f"mtg_meeting{meeting:07d}", email)


def test_many_rows_of_one_address_collapse_to_one_candidate() -> None:
    """WP-ELR-3b: one proposal per (entity, address), however many rows carry it."""
    rows = [_row("jo@example.test" if n % 2 else "JO@example.TEST ", n // 2, n) for n in range(40)]
    found, counts = attendee_candidates(rows, _directory())
    [candidate] = found
    payload = candidate.payload.as_mapping()
    assert payload["entity_id"] == JO
    # The representative is the first row read (the newest meeting's).
    assert payload["attendee_id"] == "matt_attendee0000000"
    assert payload["meeting_id"] == "mtg_meeting0000000"
    assert payload["attendee_count"] == "40"
    assert payload["meeting_count"] == "20"
    assert counts["attendees_seen"] == counts["attendee_rows_matched"] == 40
    assert counts["candidates"] == 1


def test_two_addresses_of_one_entity_are_two_candidates() -> None:
    directory = EntityDirectory.build([*ENTRIES, _entry(JO, KeyKind.EMAIL, "jo@other.test")], NOW)
    rows = [
        _row("jo@example.test", 1, 1),
        _row("jo@other.test", 1, 2),
        _row("jo@example.test", 2, 3),
    ]
    found, counts = attendee_candidates(rows, directory)
    assert [c.payload.as_mapping()["entity_id"] for c in found] == [JO, JO]
    assert [c.payload.as_mapping()["attendee_count"] for c in found] == ["2", "1"]
    assert len({c.digest for c in found}) == 2
    assert counts["candidates"] == 2


def test_the_attendee_digest_ignores_the_representative_and_the_counts() -> None:
    """Counts drift as meetings sync; the digest does not, so a rejection holds."""
    [few], _ = attendee_candidates([_row("jo@example.test", 1, 1)], _directory())
    [many], _ = attendee_candidates(
        [_row("jo@example.test", 9, 9), *[_row("jo@example.test", n, n + 10) for n in range(5)]],
        _directory(),
    )
    assert few.payload != many.payload
    assert few.digest == many.digest
    other = EntityDirectory.build(
        [entry for entry in ENTRIES if entry.entity_id != JO]
        + [_entry(GLAZING, KeyKind.EMAIL, "jo@example.test", entity_type="organization")],
        NOW,
    )
    [moved], _ = attendee_candidates([_row("jo@example.test", 1, 1)], other)
    assert moved.digest != few.digest  # a different entity is a different request


def test_an_excluded_owner_address_raises_nothing_however_many_rows() -> None:
    rows = [_row("owner@example.test", n, n) for n in range(10)]
    found, counts = attendee_candidates(rows, _directory(), frozenset({OWNER}))
    assert found == []
    assert counts["excluded"] == 10


def test_the_evidence_digest_moves_with_the_matched_key_and_only_with_it() -> None:
    def evidence(label: str) -> str:
        [candidate], _ = party_candidates([_party(label)], _directory())
        return str(candidate.payload.as_mapping()["evidence_sha256"])

    assert evidence("Jo Sample") == evidence("  jo   SAMPLE ")
    directory = EntityDirectory.build([*ENTRIES, _entry(JO, KeyKind.ALIAS, "Joanna Sample")], NOW)
    [by_alias], _ = party_candidates([_party("Joanna Sample")], directory)
    assert by_alias.payload.as_mapping()["evidence_sha256"] != evidence("Jo Sample")
    assert by_alias.payload.as_mapping()["entity_id"] == JO


def test_a_candidate_names_no_label_and_no_address() -> None:
    [party], _ = party_candidates([_party("Jo Sample")], _directory())
    [attendee], _ = attendee_candidates([_attendee("jo@example.test")], _directory())
    for candidate in (party, attendee):
        text = repr(candidate) + json.dumps(candidate.payload.as_mapping())
        assert "Sample" not in text
        assert "example.test" not in text


# --- the pass -------------------------------------------------------------------


class _Store:
    def __init__(
        self,
        parties: list[PartyRow],
        attendees: list[AttendeeRow],
        raised: frozenset[str] = frozenset(),
        *,
        fail_lookup: bool = False,
    ) -> None:
        self.parties = parties
        self.attendees = attendees
        self.raised = raised
        self.fail_lookup = fail_lookup
        self.entities = object()

    def directory(self, principal_id: str) -> list[DirectoryEntry]:
        if self.fail_lookup:
            raise RuntimeError("private detail")
        return list(ENTRIES)

    def unresolved_parties(self, principal_id: str) -> list[PartyRow]:
        return self.parties

    def unbound_attendees(self, principal_id: str) -> list[AttendeeRow]:
        return self.attendees

    def raised_digests(self, principal_id: str) -> frozenset[str]:
        return self.raised


class _Governance:
    """Stands in for `EntityGovernanceService`: records each filing."""

    filed: ClassVar[list[dict[str, object]]] = []
    fail_on: ClassVar[frozenset[str]] = frozenset()
    suppress_on: ClassVar[frozenset[str]] = frozenset()

    def __init__(self, entities: object) -> None:
        self.entities = entities

    def propose(self, principal_id: str, **kwargs: object) -> object:
        payload = cast("Mapping[str, str]", kwargs["payload"])
        target = payload.get("party_assignment_id") or payload["attendee_id"]
        if target in self.fail_on:
            raise RuntimeError("private detail")
        if target in self.suppress_on:
            raise ProposalSuppressedError("refused")
        _Governance.filed.append({"principal_id": principal_id, **kwargs})

        class _Admission:
            created = True

        return _Admission()


@pytest.fixture
def governance(monkeypatch: pytest.MonkeyPatch) -> type[_Governance]:
    _Governance.filed = []
    _Governance.fail_on = frozenset()
    _Governance.suppress_on = frozenset()
    monkeypatch.setattr(module, "EntityGovernanceService", _Governance)
    return _Governance


BOTH: Final = frozenset(ALL_PROPOSAL_KINDS)


def _pass(
    store: _Store,
    max_proposals: int = DEFAULT_MAX_PROPOSALS,
    kinds: frozenset[EntityProposalKind] = BOTH,
) -> EntityProposalPass:
    @contextmanager
    def session() -> Iterator[_Store]:
        yield store

    return EntityProposalPass(
        sessions=session,  # type: ignore[arg-type]
        settings=EntityProposalSettings(max_proposals=max_proposals, kinds=kinds),
        clock=lambda: NOW,
    )


WORLD: Final = (
    [_party("Jo Sample", 1), _party("Pat Twin", 2), _party("Example Glazing Co", 3)],
    [_attendee("jo@example.test", 1), _attendee("nobody@example.test", 2)],
)


def test_a_pass_files_each_candidate_deterministically_parties_first(
    governance: type[_Governance],
) -> None:
    report = _pass(_Store(*WORLD)).run(PRINCIPAL)
    kinds = [call["kind"] for call in governance.filed]
    assert kinds == [
        EntityProposalKind.BIND_CONSTRAINT_PARTY,
        EntityProposalKind.BIND_CONSTRAINT_PARTY,
        EntityProposalKind.BIND_MEETING_ATTENDEE,
    ]
    for call in governance.filed:
        assert call["principal_id"] == PRINCIPAL
        assert call["method"] is EntityProposalMethod.DETERMINISTIC
        assert call["method_version"] == PROPOSAL_RULES_VERSION
        assert call["proposed_by"] == PROPOSER
        assert call["observation_ids"] == ()
        assert call["at"] == NOW
    assert set(report.counts) == set(PROPOSAL_COUNTS)
    assert report.counts["proposed"] == 3
    assert report.counts["ambiguous"] == 1
    assert report.counts["no_match"] == 1


def test_a_raised_digest_is_never_filed_again(governance: type[_Governance]) -> None:
    _pass(_Store(*WORLD)).run(PRINCIPAL)
    first = list(governance.filed)
    governance.filed = []
    raised = frozenset(
        module.candidates_for(_Store(*WORLD), PRINCIPAL, NOW, frozenset(), BOTH)[0][i].digest
        for i in range(3)
    )
    report = _pass(_Store(*WORLD, raised=raised)).run(PRINCIPAL)
    assert governance.filed == []
    assert len(first) == 3
    assert report.counts["already_raised"] == 3
    assert report.counts["proposed"] == 0


def test_the_bound_defers_the_rest(governance: type[_Governance]) -> None:
    report = _pass(_Store(*WORLD), max_proposals=1).run(PRINCIPAL)
    assert len(governance.filed) == 1
    assert report.counts["proposed"] == 1
    assert report.counts["deferred"] == 2


def test_a_failing_or_suppressed_filing_is_counted_and_the_pass_goes_on(
    governance: type[_Governance],
) -> None:
    governance.fail_on = frozenset({"cpty_party0000000001"})
    governance.suppress_on = frozenset({"cpty_party0000000003"})
    report = _pass(_Store(*WORLD)).run(PRINCIPAL)
    assert report.counts["propose_failed"] == 1
    assert report.counts["suppressed"] == 1
    assert report.counts["proposed"] == 1
    assert "private detail" not in json.dumps(report.counts)


def test_only_a_written_proposal_spends_the_budget(governance: type[_Governance]) -> None:
    """A candidate that fails or is suppressed every pass cannot starve the rest."""
    governance.fail_on = frozenset({"cpty_party0000000001"})
    governance.suppress_on = frozenset({"cpty_party0000000003"})
    report = _pass(_Store(*WORLD), max_proposals=1).run(PRINCIPAL)
    assert [call["kind"] for call in governance.filed] == [EntityProposalKind.BIND_MEETING_ATTENDEE]
    assert report.counts["propose_failed"] == 1
    assert report.counts["suppressed"] == 1
    assert report.counts["proposed"] == 1
    assert report.counts["deferred"] == 0


class _CountingStore(_Store):
    attendee_reads = 0

    def unbound_attendees(self, principal_id: str) -> list[AttendeeRow]:
        self.attendee_reads += 1
        return super().unbound_attendees(principal_id)


def test_the_default_kinds_file_parties_only_and_never_read_attendees(
    governance: type[_Governance],
) -> None:
    """WP-ELR-3b: parties can be enabled alone, and are by default."""
    assert {EntityProposalKind.BIND_CONSTRAINT_PARTY} == DEFAULT_PROPOSAL_KINDS
    assert EntityProposalSettings().kinds == DEFAULT_PROPOSAL_KINDS
    store = _CountingStore(*WORLD)
    report = _pass(store, kinds=DEFAULT_PROPOSAL_KINDS).run(PRINCIPAL)
    assert {call["kind"] for call in governance.filed} == {EntityProposalKind.BIND_CONSTRAINT_PARTY}
    assert report.counts["proposed"] == 2
    assert report.counts["attendees_seen"] == 0
    assert store.attendee_reads == 0


def test_attendees_alone_file_no_party(governance: type[_Governance]) -> None:
    only = frozenset({EntityProposalKind.BIND_MEETING_ATTENDEE})
    report = _pass(_Store(*WORLD), kinds=only).run(PRINCIPAL)
    assert [call["kind"] for call in governance.filed] == [EntityProposalKind.BIND_MEETING_ATTENDEE]
    assert report.counts["parties_seen"] == 0
    assert report.counts["proposed"] == 1


def test_a_collapsed_attendee_is_filed_once_and_not_again_as_counts_drift(
    governance: type[_Governance],
) -> None:
    attendees = [_row("jo@example.test", n, n) for n in range(30)]
    first = _pass(_Store([], attendees)).run(PRINCIPAL)
    assert first.counts["proposed"] == 1
    assert first.counts["attendee_rows_matched"] == 30
    [filed] = governance.filed
    payload = cast("Mapping[str, str]", filed["payload"])
    assert payload["attendee_count"] == "30"
    [candidate], _ = module.candidates_for(_Store([], attendees), PRINCIPAL, NOW, frozenset(), BOTH)
    governance.filed = []
    grown = [_row("jo@example.test", 99, 99), *attendees]
    again = _pass(_Store([], grown, raised=frozenset({candidate.digest}))).run(PRINCIPAL)
    assert governance.filed == []
    assert again.counts["already_raised"] == 1
    assert again.counts["proposed"] == 0


def test_a_failing_lookup_is_one_count_and_never_raises(governance: type[_Governance]) -> None:
    report = _pass(_Store(*WORLD, fail_lookup=True)).run(PRINCIPAL)
    assert report.counts["lookup_failed"] == 1
    assert report.counts["proposed"] == 0
    assert governance.filed == []


# --- the step -------------------------------------------------------------------


class _Proposals:
    def __init__(self, outcome: EntityProposalReport | Exception) -> None:
        self.outcome = outcome

    def run(self, principal_id: str) -> EntityProposalReport:
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _lines(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]


def test_a_step_run_logs_one_counts_only_line(capsys: pytest.CaptureFixture[str]) -> None:
    proposals = _Proposals(EntityProposalReport({"proposed": 2, "candidates": 3}))
    assert worker._run_entity_proposals(proposals, PRINCIPAL) is True  # type: ignore[arg-type]
    assert _lines(capsys) == [
        {"event": "entity_proposals.run", "counts": {"candidates": 3, "proposed": 2}}
    ]


def test_a_failing_run_is_one_closed_line_and_still_completes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    proposals = _Proposals(RuntimeError("private detail"))
    assert worker._run_entity_proposals(proposals, PRINCIPAL) is True  # type: ignore[arg-type]
    assert _lines(capsys) == [{"event": "entity_proposals.run", "counts": {"run_failed": 1}}]


def _settings(**values: object) -> Settings:
    return Settings(database_url=DATABASE, **values)  # type: ignore[arg-type]


def test_the_switch_off_composes_nothing() -> None:
    assert worker.entity_proposals_steps(_settings(), None, PRINCIPAL) == []  # type: ignore[arg-type]


def test_the_step_runs_on_its_own_switch_lock_and_interval() -> None:
    on = _settings(entity_proposals_enabled=True, entity_proposals_interval_seconds=1800)
    assert on.local_model_enabled is False
    assert on.entity_links_enabled is False
    [step] = worker.entity_proposals_steps(on, None, PRINCIPAL)  # type: ignore[arg-type]
    assert step.name == "entity_proposals"
    assert step.lock_key == ENTITY_PROPOSALS_LOCK_KEY
    assert ENTITY_PROPOSALS_LOCK_KEY != ENTITY_LINKS_LOCK_KEY
    assert step.interval_seconds == 1800


def test_the_settings_default_off_with_the_documented_budget() -> None:
    fields = Settings.model_fields
    assert fields["entity_proposals_enabled"].default is False
    assert fields["entity_proposals_interval_seconds"].default == 3600
    assert fields["entity_proposals_max_per_pass"].default == DEFAULT_MAX_PROPOSALS == 50
    assert parse_proposal_kinds(_settings().entity_proposals_kinds) == DEFAULT_PROPOSAL_KINDS
    assert _settings().entity_proposals_exclude_ids == frozenset()
    assert _settings(entity_proposals_exclude=f"{OWNER},{JO}").entity_proposals_exclude_ids == {
        OWNER,
        JO,
    }


@pytest.mark.parametrize(
    "values",
    [
        {"entity_proposals_interval_seconds": 10},
        {"entity_proposals_max_per_pass": 0},
        {"entity_proposals_exclude": "not-an-entity"},
    ],
)
def test_bad_settings_are_refused(values: Mapping[str, object]) -> None:
    with pytest.raises((SettingsError, ValidationError)):
        _settings(**values)


BOTH_NAMES: Final = frozenset(ALL_PROPOSAL_KINDS)


@pytest.mark.parametrize(
    ("raw", "kinds"),
    [
        ("constraint_party", DEFAULT_PROPOSAL_KINDS),
        ("constraint_party,meeting_attendee", BOTH_NAMES),
        ("constraint_party, meeting_attendee", BOTH_NAMES),
        (" meeting_attendee , constraint_party ,", BOTH_NAMES),
        ("Meeting_Attendee,meeting_attendee", {EntityProposalKind.BIND_MEETING_ATTENDEE}),
        ("", DEFAULT_PROPOSAL_KINDS),
        (" , ,", DEFAULT_PROPOSAL_KINDS),
    ],
)
def test_the_kinds_switch_is_parsed_tolerantly(
    raw: str, kinds: frozenset[EntityProposalKind]
) -> None:
    """Spaces, case, trailing commas and repeats are fine; blank is the default."""
    assert _settings(entity_proposals_kinds=raw).entity_proposals_kinds == raw  # never refused
    assert parse_proposal_kinds(raw) == kinds


@pytest.mark.parametrize("raw", ["constraint_party,everything", "bind_meeting_attendee", "all"])
def test_an_unknown_kind_name_is_refused_by_name_only(raw: str) -> None:
    # Settings still load: a typo in one step's switch stops no process.
    assert _settings(entity_proposals_kinds=raw).entity_proposals_kinds == raw
    with pytest.raises(ValueError, match="names only constraint_party, meeting_attendee") as error:
        parse_proposal_kinds(raw)
    assert raw not in str(error.value)


def _step_kinds(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> frozenset[EntityProposalKind]:
    seen: dict[str, frozenset[EntityProposalKind]] = {}

    def fake(settings: Settings, engine: object, *, kinds: frozenset[EntityProposalKind]) -> object:
        seen["kinds"] = kinds
        return object()

    monkeypatch.setattr(worker, "entity_proposal_pass", fake)
    [_step] = worker.entity_proposals_steps(settings, None, PRINCIPAL)  # type: ignore[arg-type]
    return seen["kinds"]


def test_the_step_files_the_configured_kinds(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    on = _settings(
        entity_proposals_enabled=True, entity_proposals_kinds="constraint_party, meeting_attendee"
    )
    assert _step_kinds(monkeypatch, on) == BOTH_NAMES
    assert _lines(capsys) == []


def test_an_invalid_kinds_switch_falls_back_to_parties_with_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    on = _settings(entity_proposals_enabled=True, entity_proposals_kinds="meeting_atendee")
    assert _step_kinds(monkeypatch, on) == DEFAULT_PROPOSAL_KINDS
    assert _lines(capsys) == [
        {"event": "entity_proposals.kinds_invalid", "fallback": ["bind_constraint_party"]}
    ]


def test_the_cli_refuses_an_invalid_kinds_switch_before_any_connection(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = _settings(entity_proposals_kinds="everything")
    monkeypatch.setattr(cli, "load_settings", lambda: bad)

    def no_engine(*args: object, **kwargs: object) -> object:
        raise AssertionError("no engine for a refused switch")

    monkeypatch.setattr(cli, "create_database_engine", no_engine)
    for command in ("run", "coverage"):
        assert cli.main([command]) == 2
        assert _lines(capsys) == [{"refused": "kinds_invalid"}]
