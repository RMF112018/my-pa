"""WP-ELR-1: the pure entity link rules (`domain.search.entity_links`).

Exact and conservative: an email hit links, an address two entities share links
neither, an inactive entity, a retired method or one whose window has closed is
not a key, a first name alone never matches, case does not matter, and an
organizer, a removed attendee and every mail field map as the module states.
Every name and address here is invented.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Final

import pytest

from my_pa.domain.search.entity_links import (
    LINKED_KINDS,
    PARTICIPANT_ROLES,
    RESOLVERS,
    DirectoryEntry,
    DirectoryScope,
    EntityDirectory,
    KeyKind,
    Link,
    LinkCollector,
    LinkMethod,
    LinkRole,
    Record,
    Resolution,
    SourceInput,
    resolve,
    speaker_labels,
)
from my_pa.domain.search.semantic_sources import SemanticSourceKind as Kind

NOW: Final = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
JO: Final = "ent_josample000001"
SAM: Final = "ent_samexample0001"
ACME: Final = "ent_acmeexample001"
TWIN: Final = "ent_josampletwin01"


def _email(entity: str, value: str, **extra: object) -> DirectoryEntry:
    kind = str(extra.pop("entity_type", "person"))
    status = str(extra.pop("entity_status", "active"))
    return DirectoryEntry(entity, kind, status, KeyKind.EMAIL, value, **extra)  # type: ignore[arg-type]


def _name(entity: str, value: str, kind: KeyKind = KeyKind.NAME, **extra: object) -> DirectoryEntry:
    entity_type = str(extra.pop("entity_type", "person"))
    status = str(extra.pop("entity_status", "active"))
    return DirectoryEntry(entity, entity_type, status, kind, value, **extra)  # type: ignore[arg-type]


BASE: Final = (
    _email(JO, "jo.sample@example.test"),
    _email(SAM, "sam@example.test"),
    _email(ACME, "office@acme.example.test", entity_type="organization"),
    _name(JO, "Jo Sample"),
    _name(SAM, "Sam Example"),
    _name(SAM, "Sammy Example", KeyKind.ALIAS),
    _name(ACME, "Acme Builders", entity_type="organization"),
)


def _directory(*extra: DirectoryEntry) -> EntityDirectory:
    return EntityDirectory.build((*BASE, *extra), NOW)


PRINCIPAL: Final = "prn_resolvertest001"


def _source(
    kind: Kind, *, text: str | None = None, records: tuple[Record, ...] = ()
) -> SourceInput:
    return SourceInput(PRINCIPAL, kind, "src-1", "v1", text=text, records=records)


def _mail(*pairs: tuple[str, str]) -> SourceInput:
    return _source(
        Kind.COMMUNICATION_MESSAGE,
        records=tuple({"field": f, "address": a} for f, a in pairs),
    )


def _attendee(email: str | None, *, organizer: bool = False, removed: bool = False) -> Record:
    return {"email": email, "organizer": organizer, "removed": removed}


def test_an_exact_email_links_with_the_fields_role() -> None:
    result = resolve(
        _mail(("from", "jo.sample@example.test"), ("to", "office@acme.example.test")),
        _directory(),
    )
    assert result.links == (
        Link(ACME, LinkRole.RECIPIENT, LinkMethod.EMAIL_EXACT),
        Link(JO, LinkRole.SENDER, LinkMethod.EMAIL_EXACT),
    )
    assert dict(result.counts) == {}


def test_every_mail_field_maps_and_reply_to_is_not_a_participant() -> None:
    assert dict(PARTICIPANT_ROLES) == {
        "from": LinkRole.SENDER,
        "sender": LinkRole.SENDER,
        "to": LinkRole.RECIPIENT,
        "cc": LinkRole.CC,
        "bcc": LinkRole.CC,
    }
    result = resolve(
        _mail(
            ("cc", "sam@example.test"),
            ("bcc", "sam@example.test"),
            ("reply_to", "jo.sample@example.test"),
        ),
        _directory(),
    )
    assert result.links == (Link(SAM, LinkRole.CC, LinkMethod.EMAIL_EXACT),)


def test_an_address_two_entities_share_is_ambiguous_and_links_neither() -> None:
    directory = _directory(_email(TWIN, "jo.sample@example.test"))
    result = resolve(_mail(("from", "jo.sample@example.test")), directory)
    assert result.links == ()
    assert dict(result.counts) == {"ambiguous": 1}


@pytest.mark.parametrize(
    "entry",
    [
        _email(TWIN, "twin@example.test", entity_status="inactive"),
        _email(TWIN, "twin@example.test", entity_status="merged_redirect"),
        _email(TWIN, "twin@example.test", state="retired"),
        _email(TWIN, "twin@example.test", state="superseded"),
        _email(TWIN, "twin@example.test", effective_to=NOW - timedelta(days=1)),
        _email(TWIN, "twin@example.test", effective_to=NOW),
        _email(TWIN, "twin@example.test", effective_from=NOW + timedelta(days=1)),
    ],
)
def test_an_inactive_entity_or_method_or_a_closed_window_is_no_key(entry: DirectoryEntry) -> None:
    result = resolve(_mail(("to", "twin@example.test")), _directory(entry))
    assert result.links == ()
    assert dict(result.counts) == {"no_match": 1}


def test_an_open_window_is_a_key() -> None:
    entry = _email(
        TWIN,
        "twin@example.test",
        effective_from=NOW - timedelta(days=1),
        effective_to=NOW + timedelta(days=1),
    )
    result = resolve(_mail(("to", "twin@example.test")), _directory(entry))
    assert result.links == (Link(TWIN, LinkRole.RECIPIENT, LinkMethod.EMAIL_EXACT),)


def test_an_inactive_entity_does_not_make_an_active_address_ambiguous() -> None:
    directory = _directory(_email(TWIN, "jo.sample@example.test", entity_status="archived"))
    result = resolve(_mail(("from", "jo.sample@example.test")), directory)
    assert result.links == (Link(JO, LinkRole.SENDER, LinkMethod.EMAIL_EXACT),)


def test_no_match_is_counted_per_distinct_address() -> None:
    result = resolve(
        _mail(("to", "nobody@example.test"), ("cc", "nobody@example.test")), _directory()
    )
    assert result.links == ()
    assert dict(result.counts) == {"no_match": 2}


def test_email_comparison_is_case_insensitive() -> None:
    result = resolve(_mail(("from", "Jo.Sample@EXAMPLE.test")), _directory())
    assert result.links == (Link(JO, LinkRole.SENDER, LinkMethod.EMAIL_EXACT),)


def test_organizer_and_attendee_roles_and_a_removed_attendee_is_skipped() -> None:
    mentions = _source(
        Kind.MEETING,
        records=(
            _attendee("jo.sample@example.test", organizer=True),
            _attendee("sam@example.test"),
            _attendee("office@acme.example.test", removed=True),
            _attendee(None),
        ),
    )
    result = resolve(mentions, _directory())
    assert result.links == (
        Link(JO, LinkRole.ORGANIZER, LinkMethod.EMAIL_EXACT),
        Link(SAM, LinkRole.ATTENDEE, LinkMethod.EMAIL_EXACT),
    )
    assert dict(result.counts) == {"no_match": 1}


def _speakers(*labels: str, kind: Kind = Kind.MEETING_TRANSCRIPT) -> SourceInput:
    text = "\n".join(f"[00:{n:02d}] {label}: words" for n, label in enumerate(labels))
    return _source(kind, text=text)


def test_a_speaker_with_an_exact_name_links_and_an_alias_says_so() -> None:
    result = resolve(_speakers("Jo Sample", "Sammy Example"), _directory())
    assert result.links == (
        Link(JO, LinkRole.SPEAKER, LinkMethod.NAME_EXACT),
        Link(SAM, LinkRole.SPEAKER, LinkMethod.ALIAS_EXACT),
    )


def test_a_speaker_name_is_case_and_space_insensitive_and_nothing_else() -> None:
    hit = resolve(_speakers("  jo   SAMPLE ", kind=Kind.MEETING_NOTE), _directory())
    assert hit.links == (Link(JO, LinkRole.SPEAKER, LinkMethod.NAME_EXACT),)
    for near in ("Jo Sampel", "Jo Sample Jr", "Jo-Sample", "Jö Sample"):
        miss = resolve(_speakers(near), _directory())
        assert miss.links == ()
        assert dict(miss.counts) == {"unresolved_speaker": 1}


def test_a_speaker_two_persons_share_is_ambiguous() -> None:
    result = resolve(_speakers("Jo Sample"), _directory(_name(TWIN, "jo sample", KeyKind.ALIAS)))
    assert result.links == ()
    assert dict(result.counts) == {"ambiguous": 1}


def test_a_first_name_alone_never_matches_even_as_an_alias() -> None:
    directory = _directory(_name(JO, "Jo", KeyKind.ALIAS), _name(SAM, "Sam"))
    for label in ("Jo", "Sam", "jo"):
        result = resolve(_speakers(label), directory)
        assert result.links == ()
        assert dict(result.counts) == {"unresolved_speaker": 1}


def test_an_organization_name_never_links_a_speaker() -> None:
    result = resolve(_speakers("Acme Builders"), _directory())
    assert result.links == ()
    assert dict(result.counts) == {"unresolved_speaker": 1}


def test_a_generic_speaker_label_is_unresolved() -> None:
    result = resolve(_speakers("Speaker 2"), _directory())
    assert dict(result.counts) == {"unresolved_speaker": 1}


def test_a_standup_member_links_by_exact_full_name_only() -> None:
    hit = resolve(_source(Kind.STANDUP_ITEM, records=({"member": "Sam Example"},)), _directory())
    assert hit.links == (Link(SAM, LinkRole.MEMBER, LinkMethod.NAME_EXACT),)
    miss = resolve(_source(Kind.STANDUP_ITEM, records=({"member": "Sam"},)), _directory())
    assert miss.links == ()
    assert dict(miss.counts) == {"no_match": 1}


def test_a_name_and_an_alias_of_one_entity_is_one_name_link() -> None:
    directory = _directory(_name(JO, "Jo Sample", KeyKind.ALIAS))
    result = resolve(_speakers("Jo Sample"), directory)
    assert result.links == (Link(JO, LinkRole.SPEAKER, LinkMethod.NAME_EXACT),)


def _scopes(directory: EntityDirectory) -> tuple[str, str, str]:
    d = directory.digests
    return d[DirectoryScope.EMAIL], d[DirectoryScope.PERSON_NAME], d[DirectoryScope.NAME]


def test_each_scope_digest_moves_only_when_a_key_of_its_scope_does() -> None:
    email, person, name = _scopes(_directory())
    assert _scopes(_directory()) == (email, person, name)
    # A retired key, or one outside its window, moves nothing.
    assert _scopes(_directory(_email(TWIN, "t@example.test", state="retired"))) == (
        email,
        person,
        name,
    )
    # A new email moves the email scope only.
    moved = _scopes(_directory(_email(TWIN, "t@example.test")))
    assert moved[0] != email and moved[1:] == (person, name)
    # A new person name moves both name scopes, never the email scope.
    moved = _scopes(_directory(_name(TWIN, "Tay Example")))
    assert moved[0] == email and moved[1] != person and moved[2] != name
    # An organization name moves the all-names scope (ELR-1b's) only.
    moved = _scopes(_directory(_name(TWIN, "Tay Builders", entity_type="organization")))
    assert moved[:2] == (email, person) and moved[2] != name


def test_each_kind_reads_the_digest_of_its_registered_scopes() -> None:
    """A kind of one scope reads that scope's digest unchanged (ELR-1's standup
    items keep theirs); a kind of several reads a digest distinct from each."""
    directory = _directory()
    email, person, name = _scopes(directory)
    digests = {k: directory.digest_for(k) for k in LINKED_KINDS}
    assert digests[Kind.STANDUP_ITEM] == person
    for kind in (
        Kind.CONSTRAINT,
        Kind.TASK,
        Kind.CAPTURE,
        Kind.KNOWLEDGE_ASSERTION,
        Kind.MEETING_PREP,
        Kind.INTELLIGENCE_ARTIFACT,
        Kind.SCHEDULE_ACTIVITY,
    ):
        assert digests[kind] == name
    assert digests[Kind.COMMUNICATION_MESSAGE] == digests[Kind.MEETING]
    assert digests[Kind.MEETING_TRANSCRIPT] == digests[Kind.MEETING_NOTE]
    combined = {digests[Kind.MEETING], digests[Kind.MEETING_NOTE]}
    assert len(combined) == 2
    assert combined.isdisjoint({email, person, name})


def test_speaker_labels_use_the_transcript_grammar() -> None:
    text = (
        "# Weekly sync\n\n### Transcript\n\n[00:01] Jo Sample: hello\n"
        "[00:05] Sam Example: hi\ncontinued line\n[00:09] Jo Sample: again\n[00:12] no speaker\n"
    )
    assert speaker_labels(text) == ("Jo Sample", "Sam Example")
    assert speaker_labels("Plain notes without any stamped line.") == ()
    assert speaker_labels(None) == ()


def test_a_kind_without_links_is_refused() -> None:
    with pytest.raises(ValueError, match="carries no entity links"):
        resolve(_source(Kind.ENTITY), _directory())


def test_the_registry_holds_the_elr1_and_elr1b_resolvers() -> None:
    assert (
        set(RESOLVERS)
        == set(LINKED_KINDS)
        == {
            Kind.COMMUNICATION_MESSAGE,
            Kind.MEETING,
            Kind.MEETING_TRANSCRIPT,
            Kind.MEETING_NOTE,
            Kind.MEETING_PREP,
            Kind.STANDUP_ITEM,
            Kind.CONSTRAINT,
            Kind.TASK,
            Kind.CAPTURE,
            Kind.KNOWLEDGE_ASSERTION,
            Kind.INTELLIGENCE_ARTIFACT,
            Kind.SCHEDULE_ACTIVITY,
        }
    )
    # The ELR-1 kinds keep their single rule first; ELR-1b only appends.
    assert [len(RESOLVERS[k]) for k in (Kind.STANDUP_ITEM, Kind.MEETING, Kind.CONSTRAINT)] == [
        1,
        2,
        2,
    ]
    assert RESOLVERS[Kind.STANDUP_ITEM][0].scope is DirectoryScope.PERSON_NAME


def test_a_new_kind_is_one_registered_function_over_the_shared_rules() -> None:
    """The ELR-1b shape: a resolver for another kind composes `LinkCollector` and
    returns roles the table already admits, with no framework change."""

    def parties(source: SourceInput, directory: EntityDirectory) -> Resolution:
        collect = LinkCollector(directory)
        for record in source.records:
            name = record.get("party")
            if isinstance(name, str):
                collect.person_name(name, LinkRole.BIC)
        return collect.resolution()

    result = parties(
        _source(Kind.CONSTRAINT, records=({"party": "Jo Sample"}, {"party": "Nobody Here"})),
        _directory(),
    )
    assert result.links == (Link(JO, LinkRole.BIC, LinkMethod.NAME_EXACT),)
    assert dict(result.counts) == {"no_match": 1}


def test_the_directory_exposes_names_and_types_for_a_dictionary_resolver() -> None:
    directory = _directory()
    assert directory.names["acme builders"] == {ACME: LinkMethod.NAME_EXACT}
    assert directory.entity_types[ACME] == "organization"
