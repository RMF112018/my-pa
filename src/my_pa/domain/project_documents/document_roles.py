"""WP-PDI-16: document-role recognition (PDI-PLAT §13; retrieval quality).

Standard library only. A document's *role* (bid, leveling, proposal, report,
drawing, spec, permit, RFI, submittal, meeting minutes, contract, change order,
schedule, other) is inferred from general cues only -- never a project, a
file or a folder of any corpus (`tests/architecture/test_pdi_ranking_is_general.py`).

**Inference** (`infer_role`). The cues of each role (`ROLE_CUES`) are matched
as whole token sequences (the catalog's tokenization) against, in order of
evidence strength:

1. the file name (without its extension): confidence `0.9`, basis `name`;
2. the advisory enrichment `doc_type`: `0.8`, basis `doc_type` (advisory, so
   below the name);
3. the folder path (the segments above the file): `0.6`, basis `path`;
4. the opening of the document's own text (the first `CONTENT_WINDOW`
   characters of the passage at hand): `0.5`, basis `content`.

The first source with a cue decides; within one source the most specific role
wins (`ROLES` order: "bid leveling" is `leveling`, not `bid`), ties by the
earliest cue in the text. No cue anywhere: `other`, confidence `0`,
basis `none`. The basis names the source and the lexicon cue that matched (a
cue is lexicon data, never document text).

**Query roles** (`requested_roles`). The roles a query names: any query group
whose form is a role's query cue (`QUERY_CUES`: "bid", "leveling", "report",
"RFI", "change order", ...). They only *rank* (`domain.project_documents.ranking`):
a role word never filters (`parse_query`).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

__all__ = [
    "CONTENT_WINDOW",
    "QUERY_CUES",
    "ROLES",
    "ROLE_CUES",
    "Role",
    "RoleInference",
    "infer_role",
    "requested_roles",
    "tokens_of",
]


class Role(StrEnum):
    BID = "bid"
    LEVELING = "leveling"
    PROPOSAL = "proposal"
    REPORT = "report"
    DRAWING = "drawing"
    SPEC = "spec"
    PERMIT = "permit"
    RFI = "rfi"
    SUBMITTAL = "submittal"
    MEETING_MINUTES = "meeting_minutes"
    CONTRACT = "contract"
    CHANGE_ORDER = "change_order"
    SCHEDULE = "schedule"
    OTHER = "other"


#: Precedence within one source: more specific roles first.
ROLES: Final = (
    Role.LEVELING,
    Role.CHANGE_ORDER,
    Role.RFI,
    Role.SUBMITTAL,
    Role.MEETING_MINUTES,
    Role.PERMIT,
    Role.SPEC,
    Role.DRAWING,
    Role.CONTRACT,
    Role.PROPOSAL,
    Role.BID,
    Role.REPORT,
    Role.SCHEDULE,
)

#: Document cues per role (lower-case token sequences).
ROLE_CUES: Final[Mapping[Role, tuple[tuple[str, ...], ...]]] = {
    Role.LEVELING: (
        ("leveling",),
        ("levelling",),
        ("bid", "tab"),
        ("bid", "tabulation"),
        ("bid", "comparison"),
        ("scope", "comparison"),
    ),
    Role.CHANGE_ORDER: (
        ("change", "order"),
        ("change", "orders"),
        ("pco",),
        ("cor",),
        ("change", "order", "request"),
    ),
    Role.RFI: (("rfi",), ("rfis",), ("request", "for", "information")),
    Role.SUBMITTAL: (("submittal",), ("submittals",), ("shop", "drawings"), ("product", "data")),
    Role.MEETING_MINUTES: (
        ("minutes",),
        ("meeting", "minutes"),
        ("meeting", "notes"),
        ("oac", "meeting"),
    ),
    Role.PERMIT: (("permit",), ("permits",), ("permitting",)),
    Role.SPEC: (
        ("spec",),
        ("specs",),
        ("specification",),
        ("specifications",),
        ("project", "manual"),
    ),
    Role.DRAWING: (("drawing",), ("drawings",), ("dwg",), ("plans",), ("sheet",), ("sheets",)),
    Role.CONTRACT: (
        ("contract",),
        ("subcontract",),
        ("agreement",),
        ("gmp",),
        ("purchase", "order"),
    ),
    Role.PROPOSAL: (("proposal",), ("proposals",), ("quote",), ("quotation",), ("estimate",)),
    Role.BID: (("bid",), ("bids",), ("bid", "form"), ("itb",)),
    Role.REPORT: (("report",), ("reports",), ("study",), ("assessment",), ("investigation",)),
    Role.SCHEDULE: (("schedule",), ("baseline", "schedule"), ("lookahead",), ("gantt",)),
}

#: Query cues per role: the words a question uses to ask for a role.
QUERY_CUES: Final[Mapping[Role, tuple[tuple[str, ...], ...]]] = {
    **ROLE_CUES,
    Role.CHANGE_ORDER: (*ROLE_CUES[Role.CHANGE_ORDER], ("co",), ("cos",)),
    Role.DRAWING: (*ROLE_CUES[Role.DRAWING], ("dwgs",), ("plan",)),
}

_CONFIDENCE: Final = {"name": 0.9, "doc_type": 0.8, "path": 0.6, "content": 0.5}
#: How much of a document's text the content cue reads.
CONTENT_WINDOW: Final = 400
_SPLIT: Final = re.compile(r"[\W_]+", re.UNICODE)
_EXTENSION: Final = re.compile(r"\.[A-Za-z0-9]{1,8}\Z")


@dataclass(frozen=True, slots=True)
class RoleInference:
    role: Role
    confidence: float
    #: `name`, `doc_type`, `path`, `content` or `none`.
    source: str
    #: The lexicon cue that matched (space-joined tokens), never document text.
    cue: str | None

    def basis(self) -> dict[str, object]:
        return {"source": self.source, "confidence": self.confidence, "cue": self.cue}


OTHER: Final = RoleInference(Role.OTHER, 0.0, "none", None)


def tokens_of(text: str) -> list[str]:
    """`text` split as the catalog splits it, lower case."""
    return [token for token in _SPLIT.split(text.lower()) if token]


def _first_cue(
    tokens: Sequence[str], cues: Mapping[Role, tuple[tuple[str, ...], ...]]
) -> tuple[Role, tuple[str, ...]] | None:
    """The first role (in `ROLES` order) with a cue in `tokens`, and its earliest cue."""
    starts: dict[str, list[int]] = {}
    for position, token in enumerate(tokens):
        starts.setdefault(token, []).append(position)
    for role in ROLES:
        best: tuple[int, tuple[str, ...]] | None = None
        for cue in cues.get(role, ()):
            width = len(cue)
            for start in starts.get(cue[0], ()):
                if tuple(tokens[start : start + width]) == cue:
                    if best is None or start < best[0]:
                        best = (start, cue)
                    break
        if best is not None:
            return role, best[1]
    return None


def infer_role(
    *,
    name: str | None,
    path: str | None,
    doc_type: str | None,
    text: str | None,
) -> RoleInference:
    """A document's role, confidence and basis (module docstring)."""
    folder = None
    if path:
        segments = path.split("/")
        folder = " ".join(segments[:-1]) if len(segments) > 1 else None
    stem = _EXTENSION.sub("", name) if name else None
    for source, value in (
        ("name", stem),
        ("doc_type", doc_type),
        ("path", folder),
        ("content", text[:CONTENT_WINDOW] if text else None),
    ):
        if not value:
            continue
        found = _first_cue(tokens_of(value), ROLE_CUES)
        if found is not None:
            role, cue = found
            return RoleInference(role, _CONFIDENCE[source], source, " ".join(cue))
    return OTHER


def requested_roles(forms: Iterable[Sequence[tuple[str, ...]]]) -> frozenset[Role]:
    """The roles a query names: `forms` is each query group's forms (`QueryGroup.forms`)."""
    wanted: set[Role] = set()
    for group in forms:
        for role, cues in QUERY_CUES.items():
            if any(form in cues for form in group):
                wanted.add(role)
    return frozenset(wanted)
