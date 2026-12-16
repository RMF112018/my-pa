"""WP-PDI-3: the pure parts of the project-document reads (FAST tier).

Query parsing, excerpts, safe webUrls, cursors, user-facing citations and
request validation. The SQL is proved in `tests/database/test_project_document_reads.py`.
Every value here is SYNTHETIC.
"""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime

import pytest

from my_pa.application.errors import ApplicationError, InvalidRequestError
from my_pa.application.project_document_reads import (
    ChangesRequest,
    ContentSearchRequest,
    ReadRequest,
    RelatedRequest,
    SearchRequest,
)
from my_pa.domain.project_documents.citation import (
    document_citation,
    escape_citation_text,
    passage_citation,
)
from my_pa.domain.project_documents.reads import (
    CursorMalformedError,
    MatchMode,
    QueryRefusedError,
    ReadCursor,
    cursor_binding,
    cursor_scope,
    decode_cursor,
    encode_cursor,
    excerpt,
    parse_bound,
    parse_observed_instant,
    parse_query,
    safe_web_url,
)

PROJECT = "prj_" + "d0c5" * 8
DRIVE = "b!synthetic-team-drive"


# --- query ---------------------------------------------------------------------------


def test_subjects_are_required_and_role_words_only_rank() -> None:
    parsed = parse_query("Electrical bid leveling scope comparison")
    assert [g.tokens for g in parsed.required] == [("electrical",)]
    assert [g.tokens for g in parsed.ranking_only] == [
        ("bid",),
        ("leveling",),
        ("scope",),
        ("comparison",),
    ]
    assert parse_query("bid leveling").ranking_only == ()
    strict = parse_query("electrical bid", MatchMode.ALL)
    assert len(strict.required) == 2 and strict.ranking_only == ()


def test_codes_are_phrases_and_plurals_and_spellings_alternate() -> None:
    (code,) = parse_query("E-101").required
    assert code.tokens == ("e", "101") and code.phrase == "e 101"
    (plural,) = parse_query("reports").required
    assert plural.alternates == ("report",)
    # WP-PDI-16: a lexicon term keeps the plural rule beside its own forms.
    (drawings,) = parse_query("drawings").required
    assert "drawing" in drawings.alternates
    (spelling,) = parse_query("levelling").required
    assert "leveling" in spelling.alternates


@pytest.mark.parametrize(
    "raw", ["", "   ", "a\x00b", "x" * 201, " ".join(f"w{i}" for i in range(13))]
)
def test_unusable_queries_are_refused(raw: str) -> None:
    with pytest.raises(QueryRefusedError):
        parse_query(raw)


def test_query_syntax_characters_are_punctuation() -> None:
    parsed = parse_query('"switch|gear" !panel & a:b*')
    tokens = {token for group in parsed.groups for token in group.tokens}
    assert tokens == {"switch", "gear", "panel", "a", "b"}


# --- excerpts and urls --------------------------------------------------------------


def test_an_excerpt_is_an_exact_bounded_substring_around_the_term() -> None:
    text = "Filler. " * 100 + "The trenching exclusion applies." + " More." * 100
    quoted = excerpt(text, ("trenching",), 80)
    assert quoted.truncated and len(quoted.text) == 80
    assert text[quoted.start : quoted.end] == quoted.text
    assert "trenching" in quoted.text
    short = excerpt("short", ("x",), 80)
    assert (short.text, short.truncated) == ("short", False)


def test_an_excerpt_anchors_case_insensitively_on_the_original_text() -> None:
    # "İ" lower-cases to two characters: an anchor found in a lower-cased copy
    # would land one character late for every such letter before the term.
    text = "İ" * 300 + " Trenching exclusion. " + "x" * 300
    quoted = excerpt(text, ("trenching",), 80)
    assert text[quoted.start : quoted.end] == quoted.text
    assert "Trenching" in quoted.text
    assert quoted.start == text.index("Trenching") - 80 // 4


DOC = "https://synthetic.sharepoint.example/sites/S/_layouts/15/Doc.aspx"


@pytest.mark.parametrize(
    ("raw", "served"),
    [
        (
            "https://synthetic.sharepoint.example/sites/S/Doc.pdf",
            "https://synthetic.sharepoint.example/sites/S/Doc.pdf",
        ),
        ("http://synthetic.sharepoint.example/Doc.pdf", None),
        ("https://user:secret@synthetic.example/Doc.pdf", None),
        # A token or temporary parameter is dropped, never served.
        ("https://synthetic.example/Doc.pdf?tempauth=TOKEN", "https://synthetic.example/Doc.pdf"),
        ("https://synthetic.example/Doc.pdf#frag", "https://synthetic.example/Doc.pdf"),
        # The standard Doc.aspx viewer parameters survive exactly as captured.
        (
            f"{DOC}?sourcedoc=%7BAB12%7D&file=Bid.xlsx&action=default&mobileredirect=true",
            f"{DOC}?sourcedoc=%7BAB12%7D&file=Bid.xlsx&action=default&mobileredirect=true",
        ),
        (
            f"{DOC}?sourcedoc=%7BAB12%7D&tempauth=TOKEN&access_token=T&web=1&file=Bid.xlsx#x",
            f"{DOC}?sourcedoc=%7BAB12%7D&file=Bid.xlsx",
        ),
        # Only on a Doc.aspx path: elsewhere every parameter is dropped.
        ("https://synthetic.example/x.pdf?sourcedoc=A", "https://synthetic.example/x.pdf"),
        ("javascript:alert(1)", None),
        ("https://synthetic.example/a b.pdf", None),
        (None, None),
    ],
)
def test_only_safe_https_web_urls_are_served(raw: str | None, served: str | None) -> None:
    assert safe_web_url(raw) == served


def test_modified_bounds_are_utc_instants_and_a_date_only_end_covers_its_day() -> None:
    assert parse_bound("2026-12-01", end=False) == datetime(2026, 12, 1, tzinfo=UTC)
    assert parse_bound("2026-12-01", end=True) == datetime(
        2026, 12, 1, 23, 59, 59, 999999, tzinfo=UTC
    )
    assert parse_bound("2026-12-01T05:00Z", end=True) == datetime(2026, 12, 1, 5, tzinfo=UTC)
    assert parse_bound("2026-12-01T05:00", end=False) == datetime(2026, 12, 1, 5, tzinfo=UTC)
    # "…T05:00Z" and "…T05:00:00Z" are the same instant (a string compare says otherwise).
    assert parse_observed_instant("2026-12-01T05:00:00Z") == parse_bound(
        "2026-12-01T05:00Z", end=False
    )
    assert parse_observed_instant("2026-12-01T00:00:00-05:00") == datetime(
        2026, 12, 1, 5, tzinfo=UTC
    )
    for junk in ("", "yesterday", "2026-12-01", "2026-12-01T05:00:00Z\n", None):
        assert parse_observed_instant(junk) is None


# --- citations (operator ruling 2026-12-11) -----------------------------------------


def test_a_document_citation_uses_the_safe_web_url() -> None:
    url = "https://synthetic.example/sites/S/Shared Documents/Bid.pdf"
    assert document_citation(web_url=url, drive_id=DRIVE, item_id="I-1", name="Bid.pdf") == (
        f"[file: {url}]"
    )


def test_without_a_web_url_the_citation_names_drive_item_and_file() -> None:
    assert (
        document_citation(web_url=None, drive_id=DRIVE, item_id="I-1", name="Bid leveling.pdf")
        == "[b!synthetic-team-drive/I-1 | file_Bid leveling.pdf]"
    )


def test_a_passage_citation_adds_its_locator() -> None:
    url = "https://synthetic.example/Spec.pdf"
    assert passage_citation(
        web_url=url, drive_id=DRIVE, item_id="I-2", name="Spec.pdf", locator="page:3"
    ) == (f"[file: {url} | page:3]")
    assert passage_citation(
        web_url=None, drive_id=DRIVE, item_id="I-2", name="Spec.pdf", locator="sheet:A1"
    ) == ("[b!synthetic-team-drive/I-2 | file_Spec.pdf | sheet:A1]")


def test_citation_delimiters_are_escaped() -> None:
    assert escape_citation_text("a|b[c]d") == "a\\|b\\[c\\]d"
    # A literal backslash is escaped too, so an escape in the source is unambiguous.
    assert escape_citation_text("a\\|b") == "a\\\\\\|b"
    assert escape_citation_text("x\\]") == "x\\\\\\]"
    assert escape_citation_text("line\nbreak\x7f") == "line break "
    assert (
        document_citation(web_url=None, drive_id="d|1", item_id="[i]", name="x|[y].pdf")
        == "[d\\|1/\\[i\\] | file_x\\|\\[y\\].pdf]"
    )
    assert (
        passage_citation(
            web_url="https://synthetic.example/[a]|b.pdf",
            drive_id=DRIVE,
            item_id="I",
            name="n",
            locator="p|1]",
        )
        == "[file: https://synthetic.example/\\[a\\]\\|b.pdf | p\\|1\\]]"
    )


# --- cursors ---------------------------------------------------------------------------


def _cursor() -> str:
    binding = cursor_binding(
        capability="project_documents.search",
        principal_id="prn_synthetic0001",
        project_id=PROJECT,
        request={"query": "x"},
    )
    scope = cursor_scope(generations={"index": "idx_1"}, grants=None)
    return encode_cursor(ReadCursor(binding=binding, scope=scope, position=(7, DRIVE, "I-1")))


def test_a_cursor_round_trips() -> None:
    decoded = decode_cursor(_cursor())
    assert decoded.position == (7, DRIVE, "I-1")


def _edit(token: str, key: str, value: object) -> str:
    raw = json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
    raw[key] = value
    return base64.urlsafe_b64encode(json.dumps(raw).encode()).decode().rstrip("=")


@pytest.mark.parametrize(
    "mutate",
    [
        lambda t: _edit(t, "p", [8, DRIVE, "I-1"]),
        lambda t: _edit(t, "v", 2),
        lambda t: _edit(t, "b", "0" * 64),
        lambda t: _edit(t, "p", [-1, DRIVE, "I-1"]),
        lambda t: t[:-2],
        lambda t: t + "!",
        lambda t: "A" * 2049,
        lambda t: 12,
    ],
)
def test_a_tampered_cursor_is_malformed(mutate: object) -> None:
    with pytest.raises(CursorMalformedError):
        decode_cursor(mutate(_cursor()))  # type: ignore[operator]


def test_the_binding_names_principal_project_and_request() -> None:
    def bind(principal: str, project: str, request: dict[str, object]) -> str:
        return cursor_binding(
            capability="project_documents.search",
            principal_id=principal,
            project_id=project,
            request=request,
        )

    base = bind("prn_a", PROJECT, {"query": "x"})
    assert base != bind("prn_b", PROJECT, {"query": "x"})
    assert base != bind("prn_a", "prj_" + "e" * 32, {"query": "x"})
    assert base != bind("prn_a", PROJECT, {"query": "y"})
    assert cursor_scope(generations={"index": "a"}, grants=None) != cursor_scope(
        generations={"index": "b"}, grants=None
    )


# --- request validation --------------------------------------------------------------


@pytest.mark.parametrize(
    "build",
    [
        lambda: SearchRequest.build(project_id=PROJECT, query="x", limit=51),
        lambda: SearchRequest.build(project_id=PROJECT, query="x", match="any"),
        lambda: SearchRequest.build(project_id=PROJECT, query="x", extension="p/df"),
        lambda: SearchRequest.build(project_id="not-a-project", query="x"),
        lambda: ContentSearchRequest.build(project_id=PROJECT, query="x", limit=31),
        lambda: ContentSearchRequest.build(project_id=PROJECT, query="x", excerpt_chars=79),
        lambda: ContentSearchRequest.build(project_id=PROJECT, query="x", excerpt_chars=1201),
        lambda: ContentSearchRequest.build(project_id=PROJECT, query="x", mode="vector"),
        lambda: ReadRequest.build(
            project_id=PROJECT, drive_id=DRIVE, item_id="I", locators=["p"] * 21
        ),
        lambda: ReadRequest.build(project_id=PROJECT, drive_id=DRIVE, item_id="a\x00b"),
        lambda: ChangesRequest.build(project_id=PROJECT, kinds=["exploded"]),
        lambda: RelatedRequest.build(
            project_id=PROJECT, drive_id=DRIVE, item_id="I", direction="sideways"
        ),
    ],
)
def test_invalid_requests_are_refused_with_a_closed_code(build: object) -> None:
    with pytest.raises(ApplicationError):
        build()  # type: ignore[operator]


def test_limits_default_and_clamp_at_the_documented_maxima() -> None:
    assert SearchRequest.build(project_id=PROJECT, query="x").limit == 25
    assert SearchRequest.build(project_id=PROJECT, query="x", limit=50).limit == 50
    assert ContentSearchRequest.build(project_id=PROJECT, query="x").limit == 10
    with pytest.raises(InvalidRequestError):
        SearchRequest.build(project_id=PROJECT, query="x", limit=0)
