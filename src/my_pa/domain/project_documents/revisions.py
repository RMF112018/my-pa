"""WP-PDI-16: revision awareness -- current versus superseded within a family.

Standard library only. A label is claimed only with a basis; otherwise the
state is `unknown`. Superseded documents are *labelled and ranked after* the
current revision, never hidden.

**Revision token** (`revision_of`). Read from the file name (without its
extension), on the catalog's tokens: `Rev 3`, `Rev. 3`, `Revision 3`,
`Rev3`, `R3` (one or two digits), `Rev C`, `v2`/`V2` (a version word with a
number). Numbers and letters are two scales: a label compares only with labels
of the same scale.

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
  token of its own is `unknown` as well.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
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
_JOINED: Final = re.compile(r"\A(?:rev([0-9]{1,3}|[a-z])|r([0-9]{1,2})|v([0-9]{1,3}))\Z")
_LABEL: Final = re.compile(r"\A(?:[0-9]{1,3}|[a-z])\Z")
_WORDS: Final = frozenset({"rev", "revision"})


def _tokens(name: str) -> tuple[list[str], str]:
    found = _EXTENSION.search(name)
    extension = found.group(1).lower() if found else ""
    stem = name[: found.start()] if found else name
    return [token for token in _SPLIT.split(stem.lower()) if token], extension


def _token(label: str) -> RevisionToken:
    if label.isdigit():
        return RevisionToken(0, int(label), "rev " + str(int(label)))
    return RevisionToken(1, ord(label) - ord("a"), "rev " + label.upper())


def _find(tokens: list[str]) -> tuple[RevisionToken, int, int] | None:
    """The last revision token in `tokens`: `(token, start, width)`."""
    found: tuple[RevisionToken, int, int] | None = None
    for index, token in enumerate(tokens):
        if token in _WORDS and index + 1 < len(tokens) and _LABEL.match(tokens[index + 1]):
            found = (_token(tokens[index + 1]), index, 2)
            continue
        joined = _JOINED.match(token)
        if joined is not None:
            label = next(group for group in joined.groups() if group is not None)
            found = (_token(label), index, 1)
    return found


def revision_of(name: str) -> RevisionToken | None:
    """The revision token of a file name, or `None` (module docstring)."""
    found = _find(_tokens(name)[0])
    return None if found is None else found[0]


def family_key(drive_id: str, path: str, name: str) -> tuple[str, str, str, str]:
    """`(drive, folder, name without its revision token, extension)` (module docstring)."""
    folder = path.rsplit("/", 1)[0] if "/" in path else ""
    tokens, extension = _tokens(name)
    found = _find(tokens)
    if found is not None:
        _, start, width = found
        tokens = tokens[:start] + tokens[start + width :]
    return (drive_id, folder.lower(), " ".join(tokens), extension)


def _superseded_folder(path: str) -> bool:
    segments = path.lower().split("/")[:-1]
    return any(
        " ".join(_SPLIT.split(segment)).strip() in SUPERSEDED_SEGMENTS for segment in segments
    )


def revision_states(
    documents: Iterable[Sibling], siblings: Iterable[Sibling]
) -> Mapping[tuple[str, str], Status]:
    """Each document's revision status (module docstring).

    `siblings` are the visible current documents of the documents' folders
    (the documents themselves included or not: they are added).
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
        family = families[family_key(document.drive_id, document.path, document.name)]
        if own is None or len(family) < 2:
            found[key] = UNKNOWN
            continue
        comparable = [
            token
            for member in family.values()
            if not _superseded_folder(member.path)
            and (token := revision_of(member.name)) is not None
            and token.scale == own.scale
        ]
        if len(comparable) < 2:
            found[key] = UNKNOWN
            continue
        highest = max(comparable)
        if own == highest:
            found[key] = Status(
                RevisionState.CURRENT,
                "revision_token",
                label=own.label,
                family_size=len(comparable),
            )
        else:
            found[key] = Status(
                RevisionState.SUPERSEDED,
                "revision_token",
                label=own.label,
                family_size=len(comparable),
                superseded_by=highest.label,
            )
    return found
