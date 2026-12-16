"""WP-PDI-16: the versioned construction lexicon of Project Document Intelligence.

Standard library only. Data, not tuning: every entry is a general construction
term, abbreviation or numbering convention, never a project, a file, a folder or
a person. An architecture guard
(`tests/architecture/test_pdi_ranking_is_general.py`) fails if this module or
the ranking modules hold a project number, a SharePoint path or a file name.

**Format** (`LEXICON_VERSION`). `TERMS` is a tuple of `Term`s. A term has
`forms` (equivalent spellings, each a tuple of lower-case tokens split exactly as
the catalog splits text: on `. / _ -` and any other non-word character),
`abbreviations` (single tokens), an optional document `role` (the role the term
names, `domain.project_documents.document_roles`) and `ambiguous`: an
abbreviation that also means something else in ordinary text (`co` is also
"company").

**Expansion rule** (`expand`). Applied to the query only (both sides are
matched on the same catalog tokenization, so a form on the query side matches
the same form in an index), group by group:

* A query group is one AND conjunct, and stays one. Expansion only adds OR
  alternatives *inside* a group (`QueryGroup.alternates` for single tokens,
  `QueryGroup.phrases` for several), never across groups, so a query is still
  the AND of its groups; a group has at most `MAX_GROUP_FORMS` forms in all.
* A group that is one form of a term gains the term's other forms and its
  unambiguous abbreviations. A group that is an abbreviation gains every form
  (an ambiguous abbreviation is expanded *from*, never *to*: "change order"
  never matches "Co.").
* Adjacent whitespace groups that together spell a multi-token form, a sheet
  number (`E 101`), a CSI section (`03 30 00`) or a revision token (`Rev 3`)
  are first merged into one group (one conjunct, never two), then expanded.
* Sheet numbers (`SHEET_PREFIXES`): `E-101`, `E101` and `E 101` are one group
  with the forms `e 101` and `e101`.
* CSI MasterFormat sections: `03 30 00`, `03-30-00` and `033000` are one group
  with the forms `03 30 00` and `033000`.
* Numbered documents (`NUMBERED_PREFIXES`): `RFI-012`, `RFI 012`, `RFI012`
  are one group with the forms `rfi 012`, `rfi012`, `rfi 12` and `rfi12` (a
  number is matched bare and zero-padded to three digits).
* Revision tokens: `Rev 3`, `Rev. 3`, `Revision 3`, `Revised 3` and `Rev3`
  (and the letter forms `Rev C`, `Rev. C`) are one group with the forms
  `rev 3`, `revision 3` and `rev3`. A bare `R3` is no revision (pdi-lexicon-v2,
  WP-PDI-16 cc1 F4): it is an `R`-prefixed sheet number like `R101`, the same
  rule `revisions.revision_of` applies to file names.
* Plurals keep the catalog rule (`parse_query`): a single token of more than
  three characters ending in `s` (not `ss`) also matches its singular.

Bumping anything here bumps `LEXICON_VERSION`, and the ranking version
(`domain.project_documents.reads.RANKING_VERSION`) with it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

__all__ = [
    "FUNCTION_WORDS",
    "LEXICON_VERSION",
    "MAX_GROUP_FORMS",
    "NUMBERED_PREFIXES",
    "REVISION_WORDS",
    "SHEET_PREFIXES",
    "SUPERSEDED_SEGMENTS",
    "TERMS",
    "Expansion",
    "Term",
    "csi_forms",
    "expand",
    "numbered_forms",
    "revision_forms",
    "sheet_forms",
    "term_index",
]

LEXICON_VERSION: Final = "pdi-lexicon-v4"
#: The most forms (the group's own included) one query group may match.
MAX_GROUP_FORMS: Final = 8


@dataclass(frozen=True, slots=True)
class Term:
    """One construction term: its equivalent forms, abbreviations and role."""

    forms: tuple[tuple[str, ...], ...]
    abbreviations: tuple[str, ...] = ()
    role: str | None = None
    ambiguous: bool = False


TERMS: Final[tuple[Term, ...]] = (
    Term(forms=(("geotechnical",), ("geotech",))),
    Term(forms=(("mechanical", "electrical", "plumbing"),), abbreviations=("mep",)),
    Term(
        forms=(("heating", "ventilation", "and", "air", "conditioning"),),
        abbreviations=("hvac",),
    ),
    Term(
        forms=(("florida", "department", "of", "environmental", "protection"),),
        abbreviations=("fdep",),
    ),
    Term(forms=(("request", "for", "information"),), abbreviations=("rfi",), role="rfi"),
    Term(forms=(("change", "order"),), abbreviations=("co",), role="change_order", ambiguous=True),
    Term(forms=(("potential", "change", "order"),), abbreviations=("pco",), role="change_order"),
    Term(forms=(("guaranteed", "maximum", "price"),), abbreviations=("gmp",), role="contract"),
    Term(forms=(("construction", "documents"),), abbreviations=("cd", "cds"), ambiguous=True),
    Term(forms=(("design", "development"),), abbreviations=("dd",), ambiguous=True),
    Term(forms=(("schematic", "design"),), abbreviations=("sd",), ambiguous=True),
    Term(forms=(("specification",), ("spec",)), role="spec"),
    Term(forms=(("specifications",), ("specs",)), role="spec"),
    Term(forms=(("drawing",), ("dwg",)), role="drawing"),
    Term(forms=(("drawings",), ("dwgs",)), role="drawing"),
    Term(forms=(("leveling",), ("levelling",)), role="leveling"),
    Term(forms=(("submittal",), ("submission",)), role="submittal"),
    Term(forms=(("subcontractor",), ("sub", "contractor")), abbreviations=("subcontr",)),
    Term(forms=(("architect", "supplemental", "instruction"),), abbreviations=("asi",)),
    Term(forms=(("notice", "to", "proceed"),), abbreviations=("ntp",)),
    Term(forms=(("schedule", "of", "values"),), abbreviations=("sov",)),
    Term(forms=(("building", "permit"),), role="permit"),
    # cc1 addendum: a trade named by its work, its tradesperson or the usual
    # worksheet-tab abbreviation (`ELEC`, `MECH`) is one trade.
    Term(forms=(("scope", "of", "work"), ("scope",)), abbreviations=("sow",), ambiguous=True),
    Term(forms=(("electrical",), ("electrician",), ("electricians",)), abbreviations=("elec",)),
    Term(forms=(("mechanical",),), abbreviations=("mech",)),
    Term(forms=(("plumbing",), ("plumber",), ("plumbers",))),
    Term(forms=(("roofing",), ("roofer",), ("roofers",))),
    Term(forms=(("painting",), ("painter",), ("painters",))),
    Term(forms=(("carpentry",), ("carpenter",), ("carpenters",))),
    # cc2 RR-5: a bare `mason` is also a person's or a firm's name, so the
    # tradesperson joins the trade only as an explicit two-word form.
    Term(forms=(("masonry",), ("mason", "contractor"), ("masonry", "contractor"))),
    Term(forms=(("glazing",), ("glazier",), ("glaziers",))),
)

#: English function words (cc1 addendum). A natural question ("what is in the
#: electrician's scope of work") is mostly these; they still match as typed,
#: but they are no evidence of what a passage is about, so ranking v4's
#: coverage, proximity and name features leave them out (`ranking.content_groups`).
FUNCTION_WORDS: Final = frozenset(
    {
        "a", "about", "an", "and", "any", "are", "as", "at", "be", "by", "can", "did",
        "do", "does", "for", "from", "has", "have", "how", "i", "if", "in", "into", "is",
        "it", "its", "me", "my", "of", "on", "or", "our", "should", "so", "that", "the",
        "their", "there", "these", "this", "those", "to", "was", "we", "were", "what",
        "when", "where", "which", "who", "whom", "why", "will", "with", "would", "you",
    }
)  # fmt: skip

#: Discipline sheet prefixes (US National CAD Standard designators and the
#: usual two-letter ones). A sheet number is a prefix and 1-4 digits.
SHEET_PREFIXES: Final = frozenset(
    {
        "a",
        "ad",
        "c",
        "d",
        "e",
        "ep",
        "fa",
        "fp",
        "g",
        "i",
        "l",
        "m",
        "mp",
        "p",
        "q",
        "r",
        "s",
        "t",
        "x",
    }
)
#: Prefixes of numbered construction documents (`RFI-012`, `CO 3`, `ASI 4`).
NUMBERED_PREFIXES: Final = frozenset({"asi", "ccd", "co", "cor", "pco", "pr", "rfi", "rfp", "sk"})
#: Words that introduce a revision label.
REVISION_WORDS: Final = frozenset({"rev", "revision", "revised"})
#: Folder names that mark what they hold as superseded (a revision basis).
SUPERSEDED_SEGMENTS: Final = frozenset(
    {"superseded", "supersede", "archive", "archived", "obsolete", "void", "voided", "old"}
)

#: ASCII only (cc3 C2-1), like every revision pattern.
_SHEET_JOINED: Final = re.compile(r"\A([a-z]{1,2})([0-9]{1,4})\Z", re.ASCII)
_SHEET_NUMBER: Final = re.compile(r"\A[0-9]{1,4}\Z", re.ASCII)
_CSI_PAIR: Final = re.compile(r"\A[0-9]{2}\Z", re.ASCII)
_CSI_JOINED: Final = re.compile(r"\A([0-4][0-9])([0-9]{2})([0-9]{2})\Z", re.ASCII)
_NUMBERED_JOINED: Final = re.compile(r"\A([a-z]{2,3})([0-9]{1,4})\Z", re.ASCII)
#: `rev12` (a bare `r3` is a sheet number, cc1 F4).
_REVISION_JOINED: Final = re.compile(r"\A(?:rev([0-9]{1,3}))\Z", re.ASCII)
_REVISION_LABEL: Final = re.compile(r"\A(?:[0-9]{1,3}|[a-z])\Z", re.ASCII)


@dataclass(frozen=True, slots=True)
class Expansion:
    """One merged or expanded query group: its tokens and its alternative forms."""

    tokens: tuple[str, ...]
    forms: tuple[tuple[str, ...], ...]
    role: str | None
    #: Which rule produced the forms: `term`, `sheet`, `csi`, `revision` or `None`.
    rule: str | None


def term_index() -> Mapping[tuple[str, ...], tuple[Term, bool]]:
    """Every form and abbreviation (as a token tuple) to its term and whether it
    is an abbreviation. A form listed by two terms keeps the first."""
    found: dict[tuple[str, ...], tuple[Term, bool]] = {}
    for term in TERMS:
        for form in term.forms:
            found.setdefault(form, (term, False))
        for abbreviation in term.abbreviations:
            found.setdefault((abbreviation,), (term, True))
    return found


_INDEX: Final = term_index()
_LONGEST: Final = max(len(form) for form in _INDEX)


def sheet_forms(tokens: Sequence[str]) -> tuple[tuple[str, ...], ...] | None:
    """The forms of a sheet number (`e 101`, `e101`), or `None`."""
    if len(tokens) == 2 and tokens[0] in SHEET_PREFIXES and _SHEET_NUMBER.match(tokens[1]):
        return ((tokens[0], tokens[1]), (tokens[0] + tokens[1],))
    if len(tokens) == 1 and (joined := _SHEET_JOINED.match(tokens[0])) is not None:
        prefix, number = joined.groups()
        if prefix in SHEET_PREFIXES:
            return ((prefix, number), (tokens[0],))
    return None


def csi_forms(tokens: Sequence[str]) -> tuple[tuple[str, ...], ...] | None:
    """The forms of a CSI MasterFormat section (`03 30 00`, `033000`), or `None`."""
    if len(tokens) == 3 and all(_CSI_PAIR.match(token) for token in tokens) and tokens[0] < "50":
        return (tuple(tokens), ("".join(tokens),))
    if len(tokens) == 1 and (joined := _CSI_JOINED.match(tokens[0])) is not None:
        return (joined.groups(), (tokens[0],))
    return None


def numbered_forms(tokens: Sequence[str]) -> tuple[tuple[str, ...], ...] | None:
    """The forms of a numbered document (`rfi 012`, `rfi012`, `rfi 12`), or `None`."""
    prefix: str | None = None
    number: str | None = None
    if len(tokens) == 2 and tokens[0] in NUMBERED_PREFIXES and _SHEET_NUMBER.match(tokens[1]):
        prefix, number = tokens[0], tokens[1]
    elif (
        len(tokens) == 1
        and (joined := _NUMBERED_JOINED.match(tokens[0])) is not None
        and joined.group(1) in NUMBERED_PREFIXES
    ):
        prefix, number = joined.groups()
    if prefix is None or number is None:
        return None
    forms: list[tuple[str, ...]] = [(prefix, number), (prefix + number,)]
    bare = number.lstrip("0") or "0"
    for other in (bare, bare.zfill(3)):
        if other != number and (prefix, other) not in forms:
            forms.extend([(prefix, other), (prefix + other,)])
    return tuple(forms)


def revision_forms(tokens: Sequence[str]) -> tuple[tuple[str, ...], ...] | None:
    """The forms of a revision token (`rev 3`, `revision 3`, `rev3`), or `None`."""
    label: str | None = None
    if len(tokens) == 2 and tokens[0] in REVISION_WORDS and _REVISION_LABEL.match(tokens[1]):
        label = tokens[1]
    elif len(tokens) == 1 and (joined := _REVISION_JOINED.match(tokens[0])) is not None:
        label = joined.group(1)
    if label is None:
        return None
    return (("rev", label), ("revision", label), ("rev" + label,))


def _plural(tokens: tuple[str, ...]) -> tuple[str, ...] | None:
    """The catalog's plural rule (`parse_query`) for a single token."""
    if len(tokens) != 1:
        return None
    token = tokens[0]
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return (token[:-1],)
    return None


def _term_forms(tokens: tuple[str, ...]) -> tuple[tuple[tuple[str, ...], ...], str | None] | None:
    found = _INDEX.get(tokens)
    if found is None:
        return None
    term, abbreviation = found
    forms = list(term.forms)
    if abbreviation:
        forms.insert(0, tokens)
    forms.extend((short,) for short in term.abbreviations if not term.ambiguous or abbreviation)
    return tuple(forms), term.role


def _special(tokens: tuple[str, ...]) -> tuple[tuple[tuple[str, ...], ...], str] | None:
    for rule, forms in (
        ("revision", revision_forms(tokens)),
        ("sheet", sheet_forms(tokens)),
        ("csi", csi_forms(tokens)),
        ("numbered", numbered_forms(tokens)),
    ):
        if forms is not None:
            return forms, rule
    return None


def _bounded(
    tokens: tuple[str, ...], forms: Sequence[tuple[str, ...]]
) -> tuple[tuple[str, ...], ...]:
    """The group's own tokens first, then distinct forms, at most `MAX_GROUP_FORMS`."""
    seen: dict[tuple[str, ...], None] = {tokens: None}
    for form in forms:
        if len(seen) >= MAX_GROUP_FORMS:
            break
        seen.setdefault(form, None)
    plural = _plural(tokens)
    if plural is not None and len(seen) < MAX_GROUP_FORMS:
        seen.setdefault(plural, None)
    return tuple(seen)


def _merge_span(groups: Sequence[tuple[str, ...]], start: int) -> int:
    """How many adjacent single-token groups from `start` form one lexicon unit (1: none)."""
    singles: list[str] = []
    for tokens in groups[start : start + max(_LONGEST, 3)]:
        if len(tokens) != 1:
            break
        singles.append(tokens[0])
    for width in range(len(singles), 1, -1):
        candidate = tuple(singles[:width])
        if candidate in _INDEX or _special(candidate) is not None:
            return width
    return 1


def expand(groups: Sequence[tuple[str, ...]]) -> list[Expansion]:
    """The query's whitespace groups, merged and expanded (module docstring).

    `groups` are each whitespace chunk's catalog tokens, in query order. Returns
    one `Expansion` per resulting group, in order; `forms` always begins with
    the group's own tokens.
    """
    found: list[Expansion] = []
    index = 0
    while index < len(groups):
        width = _merge_span(groups, index)
        tokens = (
            tuple(token for chunk in groups[index : index + width] for token in chunk)
            if width > 1
            else tuple(groups[index])
        )
        index += width
        special = _special(tokens)
        if special is not None:
            forms, rule = special
            found.append(Expansion(tokens, _bounded(tokens, forms), None, rule))
            continue
        term = _term_forms(tokens)
        if term is not None:
            forms, role = term
            found.append(Expansion(tokens, _bounded(tokens, forms), role, "term"))
            continue
        found.append(Expansion(tokens, _bounded(tokens, ()), None, None))
    return found
