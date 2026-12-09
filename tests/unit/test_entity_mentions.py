"""WP-ELR-1b: constraint parties, dictionary mentions and the multi-rule union.

Pure rules only (`domain.search.entity_links`, `domain.search.entity_mentions`):
a person key needs two tokens, a one-token organization key needs six characters
and its exact stored spelling, a multi-token organization key ignores case, a key
two entities hold is ambiguous, the longest match wins, an email address or URL is
never matched, a match never crosses a clause, at most 25 entities per source, the
method follows the key's source, speaker labels are not mentions, two rules of one
kind union, a party label resolves only to exactly one active entity, and each
scope digest moves only the kinds that read it. Every name, address and text here
is invented.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Final

import pytest

from my_pa.application.entity_links import outcome_payload
from my_pa.bootstrap.entity_links import _mention_sample, pseudonym
from my_pa.domain.search.entity_links import (
    INDEX_TEXT_KINDS,
    LINK_COUNTS,
    LINKED_KINDS,
    DirectoryEntry,
    DirectoryScope,
    EntityDirectory,
    KeyKind,
    Link,
    LinkMethod,
    LinkRole,
    Record,
    SourceInput,
    resolve,
)
from my_pa.domain.search.entity_mentions import (
    MENTION_CAP,
    key_digest,
    phrase_key,
    strip_speaker_labels,
    text_tokens,
)
from my_pa.domain.search.semantic_sources import SemanticSourceKind as Kind

NOW: Final = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
JO: Final = "ent_josample000001"
SAM: Final = "ent_samexample0001"
GLAZING: Final = "ent_glazingco00001"
GLAZING_SHORT: Final = "ent_glazingshort01"
NORTHWIND: Final = "ent_northwindco001"
TWIN: Final = "ent_josampletwin01"
PRINCIPAL: Final = "prn_mentiontest0001"


def _key(
    entity: str, value: str, kind: KeyKind = KeyKind.NAME, entity_type: str = "person"
) -> DirectoryEntry:
    return DirectoryEntry(entity, entity_type, "active", kind, value)


def _org(entity: str, value: str, kind: KeyKind = KeyKind.NAME) -> DirectoryEntry:
    return _key(entity, value, kind, "organization")


BASE: Final = (
    _key(JO, "Jo Sample"),
    _key(JO, "jo.sample@example.test", KeyKind.EMAIL),
    _key(JO, "Jo", KeyKind.ALIAS),
    _key(SAM, "Sam Example"),
    _key(SAM, "Sammy Example", KeyKind.ALIAS),
    _org(GLAZING, "Example Glazing Co."),
    _org(GLAZING_SHORT, "Example Glazing"),
    _org(NORTHWIND, "Northwind"),
    _org(NORTHWIND, "NWX", KeyKind.ALIAS),
)


def _directory(*extra: DirectoryEntry) -> EntityDirectory:
    return EntityDirectory.build((*BASE, *extra), NOW)


def _text(kind: Kind, *chunks: str, records: tuple[Record, ...] = ()) -> SourceInput:
    return SourceInput(PRINCIPAL, kind, "src-1", "v1", records=records, chunks=chunks)


def _mentioned(text: str, *extra: DirectoryEntry, kind: Kind = Kind.TASK) -> set[str]:
    result = resolve(_text(kind, text), _directory(*extra))
    assert all(link.role is LinkRole.MENTION for link in result.links)
    return {link.entity_id for link in result.links}


# --- tokens -------------------------------------------------------------------------


def test_phrase_keys_fold_case_width_and_surrounding_punctuation_only() -> None:
    assert phrase_key("  Example   Glazing Co. ") == "example glazing co"
    assert phrase_key("Example & Sons") == "example sons"
    assert phrase_key("\uff2a\uff4f Sample") == "jo sample"  # fullwidth, NFKC
    assert phrase_key("Jo-Sample") == "jo-sample"
    assert phrase_key("Sample's") == "sample's"


def test_text_tokens_mark_clause_barriers_and_skip_addresses() -> None:
    tokens = text_tokens("(Jo Sample), J. Sample jo@example.test https://example.test/x - Sam")
    assert [t.text for t in tokens] == ["Jo", "Sample", "J", "Sample", "Sam"]
    assert [t.joins_next for t in tokens] == [True, False, True, False, True]


def test_speaker_labels_are_removed_line_by_line() -> None:
    lines = strip_speaker_labels("intro\n[00:01] Jo Sample: met Sam Example\n[01:02:03] plain")
    assert lines == ("intro", " met Sam Example", " plain")


# --- matching rules -----------------------------------------------------------------


def test_a_person_needs_two_tokens_whatever_an_alias_says() -> None:
    assert _mentioned("Jo said hello") == set()
    assert _mentioned("then Jo Sample said hello") == {JO}


def test_person_and_multi_token_org_keys_ignore_case() -> None:
    assert _mentioned("JO SAMPLE met example glazing co today") == {JO, GLAZING}


def test_a_one_token_org_key_needs_six_characters_and_its_exact_spelling() -> None:
    assert _mentioned("Northwind shipped the frames") == {NORTHWIND}
    assert _mentioned("a northwind blew") == set()
    assert _mentioned("NORTHWIND shipped") == set()
    # `NWX` is three characters: never matched alone, however written.
    assert _mentioned("NWX shipped") == set()


def test_a_normalized_canonical_name_is_never_a_mention_spelling() -> None:
    """Production shape: `canonical_name` is stored case-folded and stripped, so it
    differs from the display name; only the display spelling may match."""
    wombat = "ent_wombatco000001"
    display = _org(wombat, "Wombatco")
    canonical = DirectoryEntry(
        wombat, "organization", "active", KeyKind.NAME, "wombatco", as_written=False
    )
    assert _mentioned("we will wombatco the files", display, canonical) == set()
    assert _mentioned("we hired Wombatco today", display, canonical) == {wombat}
    # The canonical name stays a key of the exact (ELR-1) name rules.
    assert wombat in _directory(display, canonical).names["wombatco"]


def test_a_possessive_is_cut_and_ends_the_name() -> None:
    assert _mentioned("read Jo Sample's report") == {JO}
    assert _mentioned("read Jo Sample\u2019s report") == {JO}
    assert _mentioned("read JO SAMPLE'S report") == {JO}
    assert _mentioned("Jo's Sample tray") == set()
    assert _mentioned("Northwind's offer") == {NORTHWIND}
    assert _mentioned("northwind's offer") == set()
    # One token is still one token: a possessive never makes a first name match.
    assert _mentioned("Jo's report") == set()


def test_a_curly_apostrophe_reads_as_a_straight_one_in_names_and_text() -> None:
    curly = _key(TWIN, "Jo O\u2019Sample")
    straight = _key(TWIN, "Jo O'Sample")
    assert _mentioned("met Jo O'Sample", curly) == {TWIN}
    assert _mentioned("met Jo O\u2019Sample", straight) == {TWIN}
    assert phrase_key("Jo O\u2019Sample") == phrase_key("Jo O'Sample") == "jo o'sample"


def test_a_one_token_org_spelling_change_moves_only_the_name_scope() -> None:
    before = _directory().digests
    after = EntityDirectory.build(
        (*(e for e in BASE if e.value != "Northwind"), _org(NORTHWIND, "NorthWind")), NOW
    ).digests
    assert after[DirectoryScope.NAME] != before[DirectoryScope.NAME]
    assert after[DirectoryScope.PERSON_NAME] == before[DirectoryScope.PERSON_NAME]
    assert after[DirectoryScope.EMAIL] == before[DirectoryScope.EMAIL]


def test_a_key_two_entities_hold_is_ambiguous_once_per_source() -> None:
    twin = _key(TWIN, "Jo Sample", KeyKind.ALIAS)
    result = resolve(_text(Kind.TASK, "Jo Sample and Jo Sample again"), _directory(twin))
    assert result.links == ()
    assert dict(result.counts) == {"ambiguous": 1}
    assert result.misses == (("ambiguous", key_digest("jo sample")),)


def test_a_person_and_an_org_with_one_key_are_ambiguous() -> None:
    assert _mentioned("met Jo Sample", _org(TWIN, "Jo Sample")) == set()


def test_the_longest_match_at_a_position_wins() -> None:
    result = resolve(_text(Kind.TASK, "Example Glazing Co. sent the bid"), _directory())
    assert result.links == (Link(GLAZING, LinkRole.MENTION, LinkMethod.NAME_EXACT),)
    assert _mentioned("Example Glazing sent the bid") == {GLAZING_SHORT}


def test_a_match_never_crosses_a_clause() -> None:
    assert _mentioned("ask Jo, Sample the frames") == set()
    assert _mentioned("ask Jo. Sample the frames") == set()
    assert _mentioned("thanks Jo\nSample attached") == {JO}  # a wrapped line still joins
    assert _mentioned("met J. Sample", _key(TWIN, "J. Sample")) == {TWIN}


def test_an_email_address_or_url_is_never_a_mention() -> None:
    org = _org(TWIN, "Examplecorp")
    assert _mentioned("write to Examplecorp@example.test", org) == set()
    assert _mentioned("see https://Examplecorp.example.test/x", org) == set()
    assert _mentioned("see www.Examplecorp.test", org) == set()
    assert _mentioned("Examplecorp replied", org) == {TWIN}


def test_the_method_follows_the_keys_source() -> None:
    result = resolve(_text(Kind.TASK, "Sammy Example and Jo Sample"), _directory())
    assert result.links == (
        Link(JO, LinkRole.MENTION, LinkMethod.NAME_EXACT),
        Link(SAM, LinkRole.MENTION, LinkMethod.ALIAS_EXACT),
    )


def test_at_most_25_entities_per_source_keeping_first_occurrences() -> None:
    people = [_key(f"ent_person{n:08d}", f"Person{n:02d} Example") for n in range(30)]
    text = " and ".join(f"Person{n:02d} Example" for n in range(30))
    result = resolve(_text(Kind.CAPTURE, text), _directory(*people))
    assert len(result.links) == MENTION_CAP == 25
    assert {link.entity_id for link in result.links} == {f"ent_person{n:08d}" for n in range(25)}
    assert dict(result.counts) == {"mention_cap": 1}


def test_mentions_span_every_chunk_in_order() -> None:
    result = resolve(_text(Kind.INTELLIGENCE_ARTIFACT, "Jo Sample", "Sam Example"), _directory())
    assert {link.entity_id for link in result.links} == {JO, SAM}


# --- the registry: union and scopes ---------------------------------------------------


def test_a_transcript_links_speakers_and_mentions_but_no_label_as_a_mention() -> None:
    text = "[00:01] Jo Sample: I spoke with Sam Example\n[00:05] Sam Example: yes\n"
    source = SourceInput(PRINCIPAL, Kind.MEETING_TRANSCRIPT, "t-1", "v1", text=text, chunks=(text,))
    result = resolve(source, _directory())
    assert set(result.links) == {
        Link(JO, LinkRole.SPEAKER, LinkMethod.NAME_EXACT),
        Link(SAM, LinkRole.SPEAKER, LinkMethod.NAME_EXACT),
    }
    assert result.counts["mention_redundant"] == 1


def test_mail_participants_and_mentions_union_into_one_resolution() -> None:
    twin = _key(TWIN, "Sam Example", KeyKind.ALIAS)
    source = _text(
        Kind.COMMUNICATION_MESSAGE,
        "Hi Jo Sample, copying Sam Example.",
        records=(
            {"field": "from", "address": "jo.sample@example.test"},
            {"field": "to", "address": "nobody@example.test"},
        ),
    )
    result = resolve(source, _directory(twin))
    assert set(result.links) == {
        Link(JO, LinkRole.SENDER, LinkMethod.EMAIL_EXACT),
    }
    assert dict(result.counts) == {"no_match": 1, "ambiguous": 1, "mention_redundant": 1}


def test_a_mention_of_a_non_participant_is_kept() -> None:
    source = _text(
        Kind.COMMUNICATION_MESSAGE,
        "Hi, copying Sam Example.",
        records=({"field": "from", "address": "jo.sample@example.test"},),
    )
    assert set(resolve(source, _directory()).links) == {
        Link(JO, LinkRole.SENDER, LinkMethod.EMAIL_EXACT),
        Link(SAM, LinkRole.MENTION, LinkMethod.NAME_EXACT),
    }


def test_an_excluded_entity_is_never_mentioned_but_still_resolves_by_email() -> None:
    directory = EntityDirectory.build(BASE, NOW, frozenset({SAM}))
    source = _text(
        Kind.COMMUNICATION_MESSAGE,
        "Jo Sample met Sam Example.",
        records=({"field": "from", "address": "jo.sample@example.test"},),
    )
    assert {(link.entity_id, link.role) for link in resolve(source, directory).links} == {
        (JO, LinkRole.SENDER)
    }
    plain = EntityDirectory.build(BASE, NOW)
    kind = Kind.COMMUNICATION_MESSAGE
    assert plain.digest_for(kind) != directory.digest_for(kind)


def test_every_index_text_kind_is_a_linked_kind_and_counts_are_closed() -> None:
    assert set(LINKED_KINDS) >= INDEX_TEXT_KINDS
    assert Kind.STANDUP_ITEM not in INDEX_TEXT_KINDS
    assert {"unresolved_party", "party_skipped", "mention_cap"} <= set(LINK_COUNTS)


def _kind_digests(directory: EntityDirectory) -> dict[Kind, str]:
    return {kind: directory.digest_for(kind) for kind in LINKED_KINDS}


def test_an_org_name_moves_only_the_kinds_with_a_name_rule() -> None:
    before = _kind_digests(_directory())
    after = _kind_digests(_directory(_org(TWIN, "Example Roofing")))
    moved = {kind for kind in LINKED_KINDS if before[kind] != after[kind]}
    assert moved == {
        kind for kind in LINKED_KINDS if kind in INDEX_TEXT_KINDS or kind is Kind.CONSTRAINT
    }
    assert Kind.STANDUP_ITEM not in moved


def test_an_email_moves_only_the_kinds_with_an_email_rule() -> None:
    before = _kind_digests(_directory())
    after = _kind_digests(_directory(_key(TWIN, "tay@example.test", KeyKind.EMAIL)))
    moved = {kind for kind in LINKED_KINDS if before[kind] != after[kind]}
    assert moved == {Kind.COMMUNICATION_MESSAGE, Kind.MEETING}


def test_a_person_name_moves_person_and_name_kinds() -> None:
    before = _kind_digests(_directory())
    after = _kind_digests(_directory(_key(TWIN, "Tay Example")))
    moved = {kind for kind in LINKED_KINDS if before[kind] != after[kind]}
    assert moved == set(LINKED_KINDS)


# --- constraint parties ----------------------------------------------------------------


def _party(
    label: str | None, role: str = "bic", kind: str = "unresolved", entity_id: str | None = None
) -> Record:
    return {"party_role": role, "party_kind": kind, "entity_id": entity_id, "label": label}


def _parties(
    *records: Record, extra: tuple[DirectoryEntry, ...] = ()
) -> tuple[set[Link], dict[str, int]]:
    result = resolve(_text(Kind.CONSTRAINT, records=records), _directory(*extra))
    return set(result.links), dict(result.counts)


def test_a_party_label_links_the_one_entity_it_names_with_its_role() -> None:
    links, counts = _parties(
        _party("Jo Sample"),
        _party("example glazing co", role="responsible"),
        _party("Northwind", role="responsible"),
    )
    assert links == {
        Link(JO, LinkRole.BIC, LinkMethod.NAME_EXACT),
        Link(GLAZING, LinkRole.RESPONSIBLE, LinkMethod.NAME_EXACT),
        Link(NORTHWIND, LinkRole.RESPONSIBLE, LinkMethod.NAME_EXACT),
    }
    assert counts == {}


def test_a_party_label_that_is_ambiguous_unknown_or_a_first_name_is_not_linked() -> None:
    links, counts = _parties(
        _party("Jo Sample"),
        _party("Nobody Here"),
        _party("Jo"),
        extra=(_key(TWIN, "Jo Sample"),),
    )
    assert links == set()
    assert counts == {"ambiguous": 1, "unresolved_party": 2}


def test_a_bound_or_principal_party_links_only_when_its_label_confirms_it() -> None:
    links, counts = _parties(
        _party("Sammy Example", kind="entity", entity_id=SAM),
        _party("Jo Sample", role="responsible", kind="entity", entity_id=SAM),
        _party(None, kind="principal"),
        _party(None, role="responsible", kind="entity", entity_id=JO),
    )
    assert links == {Link(SAM, LinkRole.BIC, LinkMethod.ALIAS_EXACT)}
    assert counts == {"party_skipped": 3}


def test_a_constraint_links_parties_and_mentions_together() -> None:
    source = _text(
        Kind.CONSTRAINT, "C-1 Waiting on Example Glazing Co.", records=(_party("Jo Sample"),)
    )
    assert set(resolve(source, _directory()).links) == {
        Link(JO, LinkRole.BIC, LinkMethod.NAME_EXACT),
        Link(GLAZING, LinkRole.MENTION, LinkMethod.NAME_EXACT),
    }


# --- counts-only output --------------------------------------------------------------


def test_the_outcome_payload_is_counts_and_key_pseudonyms_only() -> None:
    twin = _key(TWIN, "Jo Sample", KeyKind.ALIAS)
    directory = _directory(twin)
    resolutions = [
        resolve(_text(Kind.TASK, "Jo Sample and Sam Example"), directory),
        resolve(_text(Kind.TASK, "Jo Sample"), directory),
    ]
    payload = outcome_payload("task", resolutions)
    assert payload == {
        "source_kind": "task",
        "sampled": 2,
        "linked_sources": 1,
        "links_by_role": {"mention": 1},
        "outcomes": {"ambiguous": 2},
        "top_unlinked": [{"outcome": "ambiguous", "key": key_digest("jo sample"), "sources": 2}],
    }
    assert "jo sample" not in repr(payload).lower()


class _SampleStore:
    def mention_sample(
        self, principal_id: str, kind: Kind, limit: int
    ) -> list[tuple[str, tuple[tuple[str, str], ...]]]:
        return [("tsk_sample000001", ((JO, "name_exact"), (SAM, "alias_exact")))]


def test_the_mention_sample_prints_hashed_ids_and_counts_only() -> None:
    lines = _mention_sample(_SampleStore(), PRINCIPAL, Kind.TASK, 5)  # type: ignore[arg-type]
    assert lines == [
        {
            "source": pseudonym("tsk_sample000001"),
            "mentions": 2,
            "methods": {"name_exact": 1, "alias_exact": 1},
            "entities": [pseudonym(JO), pseudonym(SAM)],
        },
        {"source_kind": "task", "totals": {"sources": 1, "mentions": 2}},
    ]
    entities = lines[0]["entities"]
    assert isinstance(entities, list) and all(len(h) == 12 for h in entities)
    assert "tsk_" not in repr(lines) and "ent_" not in repr(lines)


# --- performance -----------------------------------------------------------------------


_FILLER: Final = (
    "the frames for level two arrive next week pending the revised shop drawings and "
    "the crane booking please confirm the delivery window with the site team "
)


@pytest.mark.parametrize("sources", [2000])
def test_a_full_pass_over_2000_synthetic_sources_is_fast(sources: int) -> None:
    """Not a timing gate: counts are asserted, the bound is very loose (30 s)."""
    people = [_key(f"ent_bench{n:09d}", f"Bench{n:03d} Person") for n in range(400)]
    orgs = [_org(f"ent_benchorg{n:06d}", f"Benchorg{n:03d} Supply Co") for n in range(150)]
    directory = _directory(*people, *orgs)
    inputs = []
    for n in range(sources):
        body = _FILLER * 40  # ~8.5 KB, a long mail body
        text = f"Bench{n % 400:03d} Person asked Benchorg{n % 150:03d} Supply Co. {body}"
        inputs.append(
            SourceInput(PRINCIPAL, Kind.COMMUNICATION_MESSAGE, f"s{n}", "v", chunks=(text,))
        )
    started = time.perf_counter()
    linked = sum(len(resolve(source, directory).links) for source in inputs)
    elapsed = time.perf_counter() - started
    print(f"mention pass: {sources} sources in {elapsed:.2f}s")
    assert linked == 2 * sources
    assert elapsed < 30.0
