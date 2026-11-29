"""Forward-note classification `mail_forward_keywords_v1` (pure, standard library only).

D0 section 2, ruled by Q6. The owner's note above a forwarded chain is scanned
for a closed, versioned list of phrases; the list is published in the contract.

**Matching.** The note is case-folded and every whitespace run becomes one
space. Each phrase matches with Unicode word boundaries -- `(?<!\\w)`, the
phrase's words joined by `\\s+`, then `(?!\\w)` -- so "fyi" does not match
inside "fyit". Phrases are tried longest first (by word count, then length,
then the phrase itself) and a match consumes its span: no later phrase may
overlap it, so "no action needed" (for reference) consumes the "action needed"
(for action) inside it.

**Classes.** `for_action` when only action phrases matched, `for_reference`
when only reference phrases matched, and `for_action` when both did: a missed
action costs more than an extra follow-up (the tie rule). Neither is `none`.
Bare "action" (it collides with "action plan" and "legal action") and "fya"
(ambiguous) are excluded on purpose.

Only the classes matched are reported, never the text.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

__all__ = [
    "FORWARD_KEYWORDS_VERSION",
    "FOR_ACTION_PHRASES",
    "FOR_REFERENCE_PHRASES",
    "ForwardClass",
    "ForwardMatch",
    "classify_forward_note",
]

FORWARD_KEYWORDS_VERSION: Final = "mail_forward_keywords_v1"

#: The reference phrases of v1 (Q6), as published in the contract.
FOR_REFERENCE_PHRASES: Final = (
    "fyi",
    "f.y.i.",
    "for your information",
    "for information",
    "for your reference",
    "for reference",
    "for your records",
    "for your files",
    "for the record",
    "for your awareness",
    "just so you know",
    "heads up",
    "keeping you in the loop",
    "no action needed",
    "no action required",
    "no action necessary",
)

#: The action phrases of v1 (Q6), as published in the contract.
FOR_ACTION_PHRASES: Final = (
    "please handle",
    "please action",
    "please review",
    "please advise",
    "please respond",
    "please reply",
    "please confirm",
    "please approve",
    "please sign",
    "please process",
    "please address",
    "please follow up",
    "please take care of",
    "please look into",
    "can you handle",
    "could you handle",
    "can you take care of",
    "could you take care of",
    "action required",
    "action needed",
    "action item",
    "action items",
    "for action",
    "for your action",
    "for your review",
    "for your approval",
    "for your signature",
)


class ForwardClass(StrEnum):
    FOR_ACTION = "for_action"
    FOR_REFERENCE = "for_reference"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class ForwardMatch:
    """The class of one note and which phrase classes matched (never the text)."""

    forward_class: ForwardClass
    matched_action: bool
    matched_reference: bool

    @property
    def tie(self) -> bool:
        return self.matched_action and self.matched_reference


def _pattern(phrase: str) -> re.Pattern[str]:
    words = phrase.split(" ")
    return re.compile(r"(?<!\w)" + r"\s+".join(re.escape(word) for word in words) + r"(?!\w)")


#: `(pattern, is_action)`, longest first; a frozen order, so matching is deterministic.
_PHRASES: Final = tuple(
    (_pattern(phrase), is_action)
    for phrase, is_action in sorted(
        [(p, False) for p in FOR_REFERENCE_PHRASES] + [(p, True) for p in FOR_ACTION_PHRASES],
        key=lambda pair: (-len(pair[0].split(" ")), -len(pair[0]), pair[0]),
    )
)
_WHITESPACE: Final = re.compile(r"\s+")


def classify_forward_note(note: str) -> ForwardMatch:
    """`note`'s class under v1 (module docstring)."""
    text = _WHITESPACE.sub(" ", note.casefold())
    taken: list[tuple[int, int]] = []
    action = reference = False
    for pattern, is_action in _PHRASES:
        for found in pattern.finditer(text):
            start, end = found.span()
            if any(start < other_end and other_start < end for other_start, other_end in taken):
                continue
            taken.append((start, end))
            if is_action:
                action = True
            else:
                reference = True
    if action:
        kind = ForwardClass.FOR_ACTION
    elif reference:
        kind = ForwardClass.FOR_REFERENCE
    else:
        kind = ForwardClass.NONE
    return ForwardMatch(kind, matched_action=action, matched_reference=reference)
