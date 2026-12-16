"""WP-PDI-18: scoped (contextual) evidentiary authority, the pure rules.

Standard library only. Nothing here touches a database, a clock or a model.

**Why.** An owner's ruling such as "this site environmental report is
controlling *for site environmental, soil and dewatering conditions*" bounds the
document's authority to those subject areas. The same document may hold a
schedule appendix or a site plan: asked about a municipal permit, it is subject
evidence that is *not* controlling. An association record therefore carries an
optional `authority_scope` (`domain.project_documents.association`): a list of
subject areas from this closed, versioned vocabulary. No scope means the
record's authority applies to every question, exactly as before.

**Vocabulary** (`SCOPE_VOCABULARY_VERSION`). `SCOPE_AREAS` is the closed set of
construction subject areas. `AREA_TERMS` maps each area to the general
construction words that name it (lower-case token sequences, split exactly as
the catalog splits text: `document_roles.tokens_of`), and `ROLE_AREAS` maps a
document role (`domain.project_documents.document_roles`) to the areas the role
itself names. Both are data, never a project, a file, a folder or a person; the
generality guard (`tests/architecture/test_pdi_ranking_is_general.py`) pins them
by digest with the lexicon. `general` is named only by its own terms
("general conditions", "general requirements"); it is never a wildcard.

**Resolution** (deterministic, no model):

* the *request* scope (`request_scope`): the areas the query's terms name; when
  the query names none, the areas of the request's context text (a meeting's
  topic or title, a prep item's title); else `unknown`. The context is a
  fallback, never added to a query that already names an area, so a broad
  meeting title can never widen a narrow question;
* the *passage* scope (`passage_scope`): the areas the served passage's own
  terms name, plus the areas of its document's role (inferred from the file
  name and path only). Empty when nothing is named (a metadata hit has no
  passage: `None`).

Each resolution records its basis: which source, which cue, which area.

**Ambiguous terms** (`AMBIGUOUS_TERMS`, corrective cycle 1, B-6). Some cue
words name an area only in one of their senses ("settlement" of soil or of a
claim, "bond" of a surety or of masonry, "column" of a building or of a table).
Such a term alone never resolves its area: the area is named only when the
same text also holds an unambiguous cue of that area ("differential settlement
of the soil" is `soil_geotechnical`; "settlement agreement" is not).

**Contextual authority** (`contextual`, the one rule). For a record with no
scope the contextual authority is the stored authority (`unscoped`). For a
scoped record it is the stored authority only when the request scope is known
and *every* requested area lies inside the record's scope (corrective cycle 1,
B-2: a subset, not an intersection) *and* the passage scope is empty or
intersects the scope (`request_in_scope`); otherwise -- the request is out of
scope (`request_out_of_scope`), names an area outside it as well as one inside
(`request_partly_out_of_scope`: a "dewatering permit" question against a
dewatering-scoped report), cannot be determined (`request_scope_unknown`) or the
passage is about something else (`passage_out_of_scope`) -- it is capped at
`supporting`: subject evidence, never controlling. A scope only ever narrows:
the cap never raises an authority below `supporting`, and no input can make a
scoped record more than its stored authority.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from my_pa.domain.project_documents.document_roles import infer_role, tokens_of

__all__ = [
    "AMBIGUOUS_TERMS",
    "AREA_TERMS",
    "CONTEXTUAL_FIELDS",
    "MAX_SCOPE_NOTE",
    "NOTHING",
    "ROLE_AREAS",
    "SCOPE_AREAS",
    "SCOPE_VOCABULARY_VERSION",
    "UNKNOWN",
    "Cue",
    "ScopeResolution",
    "contextual",
    "normalized_scope",
    "passage_scope",
    "request_scope",
    "scope_areas",
]

#: Bumped with any change to the areas, their terms, the ambiguous terms or the
#: role map; reported in every contextual basis and in the ranking digest (a
#: cursor and a benchmark pin never continue across vocabularies). The guard
#: `test_pdi_ranking_is_general.py` pins each version to its content digest, so
#: a content change without a new version fails. v2 (corrective cycle 1): the
#: ambiguous terms and the schedule phrases.
SCOPE_VOCABULARY_VERSION: Final = "pdi-authority-scope-v2"
#: The longest owner's note on a scope (free text, never served on a hit).
MAX_SCOPE_NOTE: Final = 512
#: The request or passage scope when nothing names an area.
UNKNOWN: Final = "unknown"
#: The additive output fields of every served association block (runbook section 18).
CONTEXTUAL_FIELDS: Final = (
    "authority_scope",
    "contextual_authority",
    "contextual_basis",
    "stored_authority",
)

#: The closed subject areas, in their canonical order.
SCOPE_AREAS: Final = (
    "site_environmental",
    "soil_geotechnical",
    "dewatering",
    "permits_municipal",
    "schedule",
    "cost_budget",
    "structural",
    "mep",
    "civil_site",
    "life_safety",
    "contract_commercial",
    "general",
)

#: The general construction words that name each area (token sequences).
AREA_TERMS: Final[Mapping[str, tuple[tuple[str, ...], ...]]] = {
    "site_environmental": (
        ("environmental",),
        ("contamination",),
        ("contaminated",),
        ("contaminant",),
        ("contaminants",),
        ("remediation",),
        ("remedial",),
        ("hazardous",),
        ("asbestos",),
        ("phase", "i", "esa"),
        ("environmental", "site", "assessment"),
        ("esa",),
        ("soil", "management", "plan"),
        ("smp",),
        ("rap",),
        ("groundwater",),
    ),
    "soil_geotechnical": (
        ("geotechnical",),
        ("geotech",),
        ("soil",),
        ("soils",),
        ("boring",),
        ("borings",),
        ("compaction",),
        ("subgrade",),
        ("bearing", "capacity"),
        ("settlement",),
    ),
    "dewatering": (
        ("dewatering",),
        ("dewater",),
        ("wellpoint",),
        ("wellpoints",),
        ("water", "table"),
        ("groundwater",),
    ),
    "permits_municipal": (
        ("permit",),
        ("permits",),
        ("permitting",),
        ("zoning",),
        ("variance",),
        ("municipal",),
        ("building", "department"),
        ("certificate", "of", "occupancy"),
        ("inspection",),
        ("inspections",),
    ),
    "schedule": (
        ("schedule",),
        ("schedules",),
        ("project", "schedule"),
        ("baseline", "schedule"),
        ("construction", "schedule"),
        ("schedule", "update"),
        ("milestone",),
        ("milestones",),
        ("lookahead",),
        ("gantt",),
        ("critical", "path"),
        ("substantial", "completion"),
        ("delay",),
        ("delays",),
    ),
    "cost_budget": (
        ("cost",),
        ("costs",),
        ("budget",),
        ("budgets",),
        ("pricing",),
        ("estimate",),
        ("estimates",),
        ("schedule", "of", "values"),
        ("sov",),
        ("gmp",),
        ("allowance",),
        ("allowances",),
        ("invoice",),
        ("pay", "application"),
    ),
    "structural": (
        ("structural",),
        ("steel",),
        ("concrete",),
        ("rebar",),
        ("beam",),
        ("beams",),
        ("column",),
        ("columns",),
        ("slab",),
        ("foundation",),
        ("foundations",),
        ("footing",),
        ("footings",),
        ("pile",),
        ("piles",),
    ),
    "mep": (
        ("mep",),
        ("mechanical",),
        ("electrical",),
        ("plumbing",),
        ("hvac",),
        ("ductwork",),
        ("conduit",),
        ("switchgear",),
    ),
    "civil_site": (
        ("civil",),
        ("grading",),
        ("paving",),
        ("drainage",),
        ("stormwater",),
        ("sitework",),
        ("site", "work"),
        ("utilities",),
        ("sewer",),
        ("curb",),
    ),
    "life_safety": (
        ("life", "safety"),
        ("fire", "alarm"),
        ("fire", "protection"),
        ("fire", "rated"),
        ("sprinkler",),
        ("sprinklers",),
        ("egress",),
    ),
    "contract_commercial": (
        ("contract",),
        ("contracts",),
        ("subcontract",),
        ("agreement",),
        ("change", "order"),
        ("change", "orders"),
        ("pco",),
        ("claim",),
        ("claims",),
        ("insurance",),
        ("bond",),
        ("bonds",),
        ("retainage",),
        ("indemnity",),
        ("notice", "to", "proceed"),
    ),
    "general": (
        ("general", "conditions"),
        ("general", "requirements"),
        ("project", "overview"),
    ),
}

#: Cue words that name their area in one sense only (module doc). Each one alone
#: never resolves an area: an unambiguous cue of the same area must appear in the
#: same text. Reviewed over the whole vocabulary (corrective cycle 1, B-6):
#: `rap` (also reclaimed asphalt pavement), `esa` (also other statutes),
#: `hazardous` (also safety hazards), `boring` (also the adjective), `settlement`
#: (also a commercial settlement), `inspection(s)` (also QA/QC or environmental
#: inspection), `variance` (also a cost or schedule variance), `municipal` (also
#: municipal water or utilities), `schedule(s)` (also a panel, door or finish
#: schedule), `delay(s)` (also a claim), `estimate(s)` (also a quantity or time
#: estimate), `allowance(s)` (also an allowable load), `column(s)` (also a table
#: column), `pile(s)` (also a stockpile), `utilities` (also utility fees or MEP
#: services), `agreement` (any agreement), `claim(s)` (also "the report claims"),
#: `bond(s)` (also concrete or masonry bond). Phrases are never ambiguous.
AMBIGUOUS_TERMS: Final = frozenset(
    {
        ("rap",),
        ("esa",),
        ("hazardous",),
        ("boring",),
        ("settlement",),
        ("inspection",),
        ("inspections",),
        ("variance",),
        ("municipal",),
        ("schedule",),
        ("schedules",),
        ("delay",),
        ("delays",),
        ("estimate",),
        ("estimates",),
        ("allowance",),
        ("allowances",),
        ("column",),
        ("columns",),
        ("pile",),
        ("piles",),
        ("utilities",),
        ("agreement",),
        ("claim",),
        ("claims",),
        ("bond",),
        ("bonds",),
    }
)

#: The areas a document role itself names (`document_roles.Role` values).
ROLE_AREAS: Final[Mapping[str, tuple[str, ...]]] = {
    "permit": ("permits_municipal",),
    "schedule": ("schedule",),
    "change_order": ("contract_commercial",),
    "contract": ("contract_commercial",),
    "leveling": ("cost_budget",),
    "bid": ("cost_budget",),
    "proposal": ("cost_budget",),
}

_AUTHORITY_ORDER: Final = ("controlling", "supporting", "reference_only", "none")
_CAP: Final = "supporting"
_UNSCOPED: Final = "unscoped"
_IN_SCOPE: Final = "request_in_scope"
_OUT_OF_SCOPE: Final = "request_out_of_scope"
_PARTLY_OUT: Final = "request_partly_out_of_scope"
_UNKNOWN_REQUEST: Final = "request_scope_unknown"
_PASSAGE_OUT: Final = "passage_out_of_scope"


@dataclass(frozen=True, slots=True)
class Cue:
    """One basis entry: where an area was named, by which cue (vocabulary words only)."""

    source: str
    cue: str
    area: str

    def document(self) -> dict[str, str]:
        return {"source": self.source, "cue": self.cue, "area": self.area}


@dataclass(frozen=True, slots=True)
class ScopeResolution:
    """The subject areas of a request or a passage, and why (module doc)."""

    areas: frozenset[str]
    basis: tuple[Cue, ...] = ()
    #: Corrective cycle 2 (RR-1): areas only an ambiguous term names (no
    #: unambiguous cue of the same area in the same text). Never evidence of an
    #: area, always a possible one: the out-of-scope checks count them.
    possible: frozenset[str] = frozenset()

    @property
    def unknown(self) -> bool:
        return not self.areas

    @property
    def mentions(self) -> bool:
        """Whether the text names or possibly names any area."""
        return bool(self.areas or self.possible)

    def possible_listed(self) -> list[str]:
        return [area for area in SCOPE_AREAS if area in self.possible]

    def listed(self) -> list[str]:
        """The areas in canonical order, or `[unknown]`."""
        return [area for area in SCOPE_AREAS if area in self.areas] or [UNKNOWN]

    def document(self) -> dict[str, object]:
        return {
            "vocabulary": SCOPE_VOCABULARY_VERSION,
            "areas": self.listed(),
            "possible_areas": self.possible_listed(),
            "basis": [cue.document() for cue in self.basis],
        }


#: Nothing named.
NOTHING: Final = ScopeResolution(frozenset())


def _cues(tokens: Sequence[str], source: str) -> tuple[list[Cue], frozenset[str]]:
    """Every area a cue names, longest cue first: words a longer cue spans name
    only that cue's areas ("schedule of values" is cost, not also schedule); one
    span may name several areas ("groundwater")."""
    starts: dict[str, list[int]] = {}
    for position, token in enumerate(tokens):
        starts.setdefault(token, []).append(position)
    matches: list[tuple[int, int, int, str, tuple[str, ...]]] = []
    for order, area in enumerate(SCOPE_AREAS):
        for cue in AREA_TERMS[area]:
            width = len(cue)
            for at in starts.get(cue[0], ()):
                if tuple(tokens[at : at + width]) == cue:
                    matches.append((-width, at, order, area, cue))
    claimed: dict[int, tuple[int, int]] = {}
    named: dict[str, Cue] = {}
    maybe: set[str] = set()
    for negative, at, _, area, cue in sorted(matches):
        span = (at, -negative)
        if any(claimed.get(spot, span) != span for spot in range(at, at - negative)):
            continue
        for spot in range(at, at - negative):
            claimed[spot] = span
        # An ambiguous term claims its words but names its area only as a
        # possibility (corrective cycle 2, RR-1): never as evidence.
        if cue in AMBIGUOUS_TERMS:
            maybe.add(area)
        else:
            named.setdefault(area, Cue(source, " ".join(cue), area))
    cues = [named[area] for area in SCOPE_AREAS if area in named]
    return cues, frozenset(maybe - set(named))


def scope_areas(text: str | None, source: str) -> ScopeResolution:
    """The areas `text` names (each area once, by its first listed cue)."""
    if not text:
        return NOTHING
    cues, possible = _cues(tokens_of(text), source)
    return ScopeResolution(frozenset(cue.area for cue in cues), tuple(cues), possible)


def request_scope(query: str | None, context: str | None = None) -> ScopeResolution:
    """The request's areas: the query's, else the context's (a fallback only).

    A query that names an area only through ambiguous terms is `unknown`
    (capped) and never falls back to the context (corrective cycle 2, RR-1).
    """
    asked = scope_areas(query, "query")
    if asked.mentions:
        return asked
    return scope_areas(context, "context")


def passage_scope(text: str | None, *, name: str | None, path: str | None) -> ScopeResolution:
    """A served passage's areas: its own terms and its document's role (name, path)."""
    own = scope_areas(text, "passage_terms")
    role = infer_role(name=name, path=path, doc_type=None, text=None).role.value
    cues = list(own.basis)
    for area in ROLE_AREAS.get(role, ()):
        cues.append(Cue("document_role", role, area))
    areas = frozenset(cue.area for cue in cues)
    return ScopeResolution(areas, tuple(cues), own.possible - areas)


def normalized_scope(values: Iterable[str]) -> tuple[str, ...]:
    """`values` as a canonical scope (vocabulary order, each once).

    `ValueError` for a value outside `SCOPE_AREAS`; the caller maps it to its
    closed refusal code.
    """
    listed = list(values)
    unknown = [value for value in listed if value not in SCOPE_AREAS]
    if unknown:
        raise ValueError(unknown[0])
    return tuple(area for area in SCOPE_AREAS if area in listed)


def _capped(authority: str) -> str:
    """`authority` at most `supporting` (never raised)."""
    if _AUTHORITY_ORDER.index(authority) < _AUTHORITY_ORDER.index(_CAP):
        return _CAP
    return authority


def contextual(
    authority: str,
    authority_scope: Sequence[str],
    request: ScopeResolution | None,
    passage: ScopeResolution | None,
) -> tuple[str, dict[str, object]]:
    """The contextual authority and its basis (module doc, the one rule).

    `request` `None`: the surface has no request text (a read by id), which
    is `unknown`. `passage` `None`: no passage is served (a metadata hit).
    """
    if not authority_scope:
        return authority, {"rule": _UNSCOPED}
    scoped = frozenset(authority_scope)
    asked = request if request is not None else NOTHING
    if asked.unknown:
        rule = _UNKNOWN_REQUEST
    elif not asked.areas & scoped:
        rule = _OUT_OF_SCOPE
    elif not (asked.areas | asked.possible) <= scoped:
        # Every named and every possible area must lie inside the scope.
        rule = _PARTLY_OUT
    elif passage is not None and passage.mentions and not passage.areas & scoped:
        # A passage about anything must certify an in-scope area by an
        # unambiguous cue; a possible area never certifies one.
        rule = _PASSAGE_OUT
    else:
        rule = _IN_SCOPE
    basis: dict[str, object] = {
        "rule": rule,
        "vocabulary": SCOPE_VOCABULARY_VERSION,
        "request_areas": asked.listed(),
        "request_possible_areas": asked.possible_listed(),
        "passage_areas": None if passage is None else passage.listed(),
        "passage_possible_areas": None if passage is None else passage.possible_listed(),
        "matched_areas": [area for area in SCOPE_AREAS if area in asked.areas & scoped],
    }
    return (authority if rule == _IN_SCOPE else _capped(authority)), basis
