"""WP-PDI-16: revision awareness -- current versus superseded within a family.

Standard library only. A label is claimed only with a basis; otherwise the
state is `unknown`. Superseded documents are *labelled and ranked after* the
current revision, never hidden.

**Revision token** (`revision_of`). Read from the file name (without its
extension), only in an explicit revision context (corrective cycle 1, F4):

* a revision word and its label: `Rev 3`, `Rev. 3`, `Rev-3`, `Rev_3`,
  `Revision C`, `Revised 2`, `Version 4`, and the joined `Rev3`; a joined
  letter only as `RevC` (an upper-case letter, so `Revs` is no revision);
* `_R3` (one or two digits) *only* at the end of the name, joined by an
  underscore to a sheet or document number that ends in a digit
  (`M-101_R3`, `0456_R12`): a bare `R1`, `Unit R2 Floor Plan` or an
  `R`-prefixed sheet number (`R101`) is never a revision;
* a trailing lower-case `v` and number after a separator (`Plan v2`,
  `Plan_v12`); an upper-case `V2` is a name (a unit, a sheet), not a version.

Numbers and letters are two scales (letters before issue, numbers after is
common practice, but not a basis): a family whose members carry both is
`unknown` throughout.

**Family** (`family_key`). Documents in the same folder (drive and parent path)
whose names are equal once the revision token, the extension, and separators
are removed, and whose extension is the same. The family is computed over the
*current* catalog of those folders (siblings the caller may see), not only over
the documents a query found, so a found Rev 2 is never called current when a
visible Rev 3 exists.

**States** (`revision_states`):

* `superseded`, basis `path_segment`: a folder on the path is a superseded
  folder (`lexicon.SUPERSEDED_SEGMENTS`: superseded, archive, void, old, ...);
* in a family of at least two members carrying comparable tokens: the highest
  is `current` (basis `revision_token`, with `family_size`), every lower one
  `superseded` (basis `revision_token`, with the label that supersedes it);
* otherwise `unknown` (no basis, so no claim). A member of a family without a
  token of its own is `unknown` as well, and so is every member of a family that
  mixes the two scales, or whose folder could not be read in full (`truncated`:
  the sibling read is bounded per folder, and a family seen in part decides
  nothing).
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from my_pa.domain.project_documents.lexicon import SUPERSEDED_SEGMENTS

__all__ = [
    "RevisionState",
    "RevisionToken",
    "Sibling",
    "Status",
    "family_key",
    "family_leads",
    "name_lead",
    "revision_of",
    "revision_states",
]


class RevisionState(StrEnum):
    CURRENT = "current"
    SUPERSEDED = "superseded"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True, order=True)
class RevisionToken:
    #: 0: numbers, 1: letters (two scales; never compared with each other).
    scale: int
    value: int
    label: str


@dataclass(frozen=True, slots=True)
class Sibling:
    """One visible current document of a folder the ranking looked at."""

    drive_id: str
    item_id: str
    name: str
    path: str


@dataclass(frozen=True, slots=True)
class Status:
    state: RevisionState
    #: `revision_token`, `path_segment` or `None` (unknown).
    source: str | None
    label: str | None = None
    family_size: int | None = None
    superseded_by: str | None = None

    def basis(self) -> dict[str, object] | None:
        if self.source is None:
            return None
        found: dict[str, object] = {"source": self.source}
        if self.label is not None:
            found["label"] = self.label
        if self.family_size is not None:
            found["family_size"] = self.family_size
        if self.superseded_by is not None:
            found["superseded_by"] = self.superseded_by
        return found


UNKNOWN: Final = Status(RevisionState.UNKNOWN, None)

_SPLIT: Final = re.compile(r"[\W_]+", re.UNICODE)
_EXTENSION: Final = re.compile(r"\.([A-Za-z0-9]{1,8})\Z")
#: A revision word, an optional separator, and its label (one to three digits or
#: one letter), standing alone: `Rev 3`, `Revision C`, `Rev3`, `RevC`.
_WORD: Final = re.compile(
    r"(?<![A-Za-z0-9])(rev|revision|revised|version)\.?([\s_\-]*)([0-9]{1,3}|[A-Za-z])"
    r"(?![A-Za-z0-9])",
    re.IGNORECASE,
)
#: `_R3` at the very end, after a number (a sheet or document number).
_SUFFIX_R: Final = re.compile(r"(?<=[0-9])_[Rr]([0-9]{1,2})\Z")
#: A trailing lower-case `v2` after a separator.
_SUFFIX_V: Final = re.compile(r"(?<=[A-Za-z0-9])[\s_\-]v([0-9]{1,3})\Z")


def _split(name: str) -> tuple[str, str]:
    """`(stem, extension)` of a file name."""
    found = _EXTENSION.search(name)
    extension = found.group(1).lower() if found else ""
    return (name[: found.start()] if found else name), extension


def _tokens(text: str) -> list[str]:
    return [token for token in _SPLIT.split(text.lower()) if token]


def _token(label: str) -> RevisionToken:
    if label.isdigit():
        return RevisionToken(0, int(label), "rev " + str(int(label)))
    return RevisionToken(1, ord(label.lower()) - ord("a"), "rev " + label.upper())


def _find(stem: str) -> tuple[RevisionToken, int, int] | None:
    """The last revision token in `stem` (module docstring): `(token, start, end)`."""
    found: tuple[RevisionToken, int, int] | None = None
    for match in _WORD.finditer(stem):
        label = match.group(3)
        if not match.group(2) and label.isalpha() and not label.isupper():
            # `Revs`, `reva`: a joined letter must be upper case (`RevC`).
            continue
        found = (_token(label), match.start(), match.end())
    for pattern in (_SUFFIX_R, _SUFFIX_V):
        suffix = pattern.search(stem)
        if suffix is not None and (found is None or suffix.start() > found[1]):
            found = (_token(suffix.group(1)), suffix.start(), suffix.end())
    return found


def revision_of(name: str) -> RevisionToken | None:
    """The revision token of a file name, or `None` (module docstring)."""
    found = _find(_split(name)[0])
    return None if found is None else found[0]


def family_key(drive_id: str, path: str, name: str) -> tuple[str, str, str, str]:
    """`(drive, folder, name without its revision token, extension)` (module docstring)."""
    folder = path.rsplit("/", 1)[0] if "/" in path else ""
    stem, extension = _split(name)
    found = _find(stem)
    if found is not None:
        _, start, end = found
        stem = stem[:start] + " " + stem[end:]
    return (drive_id, folder.lower(), " ".join(_tokens(stem)), extension)


#: A run a lead stops at: a revision word, or `r`/`v` and digits (`_R3`, `v2`).
_LEAD_STOP: Final = re.compile(r"(?:rev|version)|[rv][0-9]+\Z")
#: What separates the store's runs: anything but an ASCII letter or digit.
_LEAD_SPLIT: Final = re.compile(r"[^a-z0-9]+")
#: Runs a lead keeps at most.
LEAD_RUNS: Final = 3


def _lead(runs: Iterable[str]) -> str:
    kept: list[str] = []
    for run in runs:
        if _LEAD_STOP.match(run) or len(kept) == LEAD_RUNS:
            break
        kept.append(run)
    return " ".join(kept)


def name_lead(name: str) -> str:
    """The store's family lead of a file name (`knowledge.pdi_family_lead`).

    Corrective cycle 2 (RR-1): the lower-cased ASCII letter-or-digit runs of
    the name up to the first revision-like run (`_LEAD_STOP`), at most
    `LEAD_RUNS`, joined by one space; `''` for a name with any non-ASCII
    character. The revision-family read seeks the current projection by
    `(drive, folder, lead)` (index `project_document_current_by_family`).
    """
    if not name.isascii():
        return ""
    return _lead(run for run in _LEAD_SPLIT.split(name.lower()) if run)


def family_leads(drive_id: str, path: str, name: str) -> frozenset[str]:
    """Every `name_lead` a member of this name's family can carry.

    A member's name runs are `A + T + B`, where `T` is its revision token (whose
    first run is revision-like) and `A + B` the family stem `family_key`
    compares (on ASCII text `_tokens` splits exactly where the store's runs
    end). Its lead is therefore the stem's first `i` words for some `i` up to
    `LEAD_RUNS` and the stem's first revision-like word, or `''` for a
    non-ASCII name: reading all of them reads a superset of the family.
    """
    stem = family_key(drive_id, path, name)[2]
    words = stem.split(" ") if stem else []
    longest = _lead(words).split(" ") if words else []
    return frozenset(" ".join(longest[:size]) for size in range(len(longest) + 1)) | {""}


def _superseded_folder(path: str) -> bool:
    segments = path.lower().split("/")[:-1]
    return any(" ".join(_tokens(segment)) in SUPERSEDED_SEGMENTS for segment in segments)


def revision_states(
    documents: Iterable[Sibling],
    siblings: Iterable[Sibling],
    truncated: Collection[tuple[str, str]] = frozenset(),
) -> Mapping[tuple[str, str], Status]:
    """Each document's revision status (module docstring).

    `siblings` are the visible current documents of the documents' folders
    (the documents themselves included or not: they are added); `truncated`
    the `(drive, folder)` pairs whose siblings were not all read.
    """
    wanted = {(doc.drive_id, doc.item_id): doc for doc in documents}
    families: dict[tuple[str, str, str, str], dict[tuple[str, str], Sibling]] = defaultdict(dict)
    for member in (*siblings, *wanted.values()):
        families[family_key(member.drive_id, member.path, member.name)][
            (member.drive_id, member.item_id)
        ] = member
    found: dict[tuple[str, str], Status] = {}
    for key, document in wanted.items():
        if _superseded_folder(document.path):
            found[key] = Status(RevisionState.SUPERSEDED, "path_segment")
            continue
        own = revision_of(document.name)
        folder = document.path.rsplit("/", 1)[0] if "/" in document.path else ""
        if own is None or (document.drive_id, folder) in truncated:
            found[key] = UNKNOWN
            continue
        family = families[family_key(document.drive_id, document.path, document.name)]
        tokens = [
            token
            for member in family.values()
            if not _superseded_folder(member.path)
            and (token := revision_of(member.name)) is not None
        ]
        if len(tokens) < 2 or len({token.scale for token in tokens}) > 1:
            # One member, or letters and numbers mixed: no order to claim.
            found[key] = UNKNOWN
            continue
        highest = max(tokens)
        if own == highest:
            found[key] = Status(
                RevisionState.CURRENT,
                "revision_token",
                label=own.label,
                family_size=len(tokens),
            )
        else:
            found[key] = Status(
                RevisionState.SUPERSEDED,
                "revision_token",
                label=own.label,
                family_size=len(tokens),
                superseded_by=highest.label,
            )
    return found
