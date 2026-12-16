"""WP-PDI-16 cc2 RR-1: the revision-family lead is a superset key (synthetic names).

The revision-family read seeks the current projection by `(drive, folder, lead)`
and reads only the leads `family_leads` names; the exact family is decided by
`family_key`. Reading a *superset* is what keeps a found `Rev 2` from being
called current while a visible `Rev 3` exists, so the property is checked on a
generated corpus: every tokened member of a document's family carries one of the
document's leads. `tests/database/test_pdi_revision_family_index_migration.py`
holds the store's `knowledge.pdi_family_lead` equal to `name_lead` on the same
names.
"""

from __future__ import annotations

import random
from collections import defaultdict
from typing import Final

from my_pa.domain.project_documents import revisions
from my_pa.domain.project_documents.revisions import (
    RevisionState,
    Sibling,
    family_key,
    family_leads,
    name_lead,
    revision_of,
    revision_states,
)

_WORDS: Final = (
    "riser",
    "plan",
    "M",
    "101",
    "A-201",
    "north",
    "Review",
    "revit",
    "R101",
    "v2",
    "R2",
    "Rev",
    "7",
    "Version",
    "sheet",
    "Unit",
    "3rdFloor",
    "\u00e9tage",
    "\u00c9TAGE",
    "K\u212aey",
    "\u0130stanbul",
    # cc3 C2-1/C2-3: dotless i, long s, a combining mark, full-width digits,
    # ordinary words that start like a revision word.
    "\u0131nfo",
    "\u017fheet",
    "Fac\u0327ade",
    "\uff11\uff12",
    "Revenue",
    "INLET",
    "Revit",
    "Revised",
    "revs",
)
_TOKENS: Final = (
    "Rev 1",
    "Rev 2",
    "rev.3",
    "Rev-4",
    "Rev_5",
    "Rev6",
    "RevC",
    "Revision B",
    "Revised 2",
    "Version 4",
    "Version B",
    "Rev 03",
    "REV. 12",
    "Rev \u0130",
    "Rev \u0131",
    "Rev \u017f",
    "Rev \u212a",
    "Rev \uff13",
)
_SEPARATORS: Final = (" ", "_", "-", ".", " - ", "\u2013", "  ", "\u00a0")
_EXTENSIONS: Final = (".pdf", ".PDF", ".dwg", "")


def lead_names(count: int = 8000, seed: int = 16) -> list[str]:
    """Synthetic file names: words around a revision token at any position."""
    pick = random.Random(seed)  # noqa: S311 - a deterministic test corpus
    names: list[str] = []
    for _ in range(count):
        words = [pick.choice(_WORDS) for _ in range(pick.randint(0, 4))]
        shape = pick.random()
        if shape < 0.6:
            # cc3 addendum: a third of them lead with the token.
            at = 0 if shape < 0.2 else pick.randint(0, len(words))
            words.insert(at, pick.choice(_TOKENS))
        separator = pick.choice(_SEPARATORS)
        stem = separator.join(words)
        if shape >= 0.6 and shape < 0.75 and stem and stem[-1].isdigit():
            stem += f"_R{pick.randint(1, 12)}"
        elif shape >= 0.75 and stem and stem[-1].isalnum():
            stem += f"{separator if separator.strip() == '' else ' '}v{pick.randint(1, 12)}"
        names.append(stem + pick.choice(_EXTENSIONS))
    return names


def test_every_tokened_member_carries_one_of_the_document_s_leads() -> None:
    families: dict[tuple[str, str, str, str], list[str]] = defaultdict(list)
    for name in lead_names():
        if revision_of(name) is not None:
            families[family_key("drive", "Team/Drawings/" + name, name)].append(name)
    shared = [members for members in families.values() if len(set(members)) > 1]
    assert len(shared) > 100, len(shared)  # the corpus does form families
    for members in shared:
        for document in members:
            leads = family_leads("drive", "Team/Drawings/" + document, document)
            for member in members:
                assert name_lead(member) in leads, (document, member, sorted(leads))


def test_a_lead_stops_at_a_revision_like_run_and_keeps_three_runs() -> None:
    assert name_lead("Riser plan Rev 2.pdf") == "riser plan"
    assert name_lead("M-101_R3.pdf") == "m 101"
    assert name_lead("Plan v2 north Rev 3.pdf") == "plan"
    # cc3 addendum: a leading revision run is skipped, not a stop.
    assert name_lead("Rev 2 Riser plan.pdf") == "riser plan pdf"
    assert name_lead("Rev 3 - Plans.pdf") == "plans pdf"
    assert name_lead("R2 Site Plan.pdf") == "site plan pdf"
    assert name_lead("Version B Plans north.pdf") == "plans north pdf"
    assert name_lead("Rev 3.pdf") == "pdf"
    assert name_lead("Rev 3 Rev 4 plan.pdf") == ""
    assert name_lead("Level 3 north riser plan.pdf") == "level 3 north"
    # cc3 C2-3: non-ASCII letters separate runs; the exact stop rule keeps
    # ordinary words that start like a revision word.
    assert name_lead("R\u00e9sum\u00e9 Rev 2.pdf") == "r sum"
    assert name_lead("Review comments 001 Rev 2.pdf") == "review comments 001"
    assert name_lead("Revit export Rev 2.pdf") == "revit export"
    assert name_lead("Revenue plan Rev 2.pdf") == "revenue plan"
    assert name_lead("Rev3 plan.pdf") == "plan pdf"
    assert name_lead("RevC plan.pdf") == "plan pdf"
    assert name_lead("K\u212aey Rev 2.pdf") == ""
    assert name_lead("\u0130stanbul Rev 2.pdf") == ""
    assert family_leads("d", "T/F/Riser plan Rev 2.pdf", "Riser plan Rev 2.pdf") == {
        "",
        "riser",
        "riser plan",
        "riser plan pdf",  # a member led by its token (`Rev 3 Riser plan.pdf`)
    }
    assert name_lead("Rev 3 Riser plan.pdf") in family_leads(
        "d", "T/F/Riser plan Rev 2.pdf", "Riser plan Rev 2.pdf"
    )


def test_sheets_of_one_folder_carry_different_leads() -> None:
    """Sheet-numbered drawings are keyed apart, so one sheet's family read never
    reads the rest of the folder (the reviewer's probe shape)."""
    leads = {name_lead(f"M-{sheet} Rev 1.pdf") for sheet in range(100, 400)}
    assert len(leads) == 300
    assert name_lead("M-205 Rev 4.pdf") in family_leads(
        "d", "T/F/M-205 Rev 1.pdf", "M-205 Rev 1.pdf"
    )


# --- cc3 C2-1: Unicode labels never raise and never order a family -------------------

_UNICODE_LABELS: Final = ("\u0130", "\u0131", "\u017f", "\u212a", "e\u0301", "\uff13", "\uff21")


def test_a_unicode_label_is_no_revision_and_never_raises() -> None:
    for label in _UNICODE_LABELS:
        name = f"Plan Rev {label}.pdf"
        assert revision_of(name) is None, label
        family_key("drive", "Team/Dwg/" + name, name)
        name_lead(name)
        family_leads("drive", "Team/Dwg/" + name, name)
        assert revision_of(f"Plan Rev{label}.pdf") is None, label


def test_a_unicode_label_never_outranks_a_real_revision() -> None:
    documents = [
        Sibling("d", f"u{n}", f"Plan Rev {label}.pdf", f"T/D/Plan Rev {label}.pdf")
        for n, label in enumerate(_UNICODE_LABELS)
    ]
    real = [
        Sibling("d", "z", "Plan Rev Z.pdf", "T/D/Plan Rev Z.pdf"),
        Sibling("d", "y", "Plan Rev Y.pdf", "T/D/Plan Rev Y.pdf"),
    ]
    states = revision_states([*documents, *real], [])
    assert states[("d", "z")].state is RevisionState.CURRENT
    assert states[("d", "y")].state is RevisionState.SUPERSEDED
    assert all(states[("d", f"u{n}")].state is RevisionState.UNKNOWN for n in range(7))


def test_a_token_is_ascii_through_and_through() -> None:
    """Every revision pattern is `re.ASCII` and `_token` refuses what is not an
    ASCII label (cc3 C2-1): a non-ASCII space never joins a token either."""
    for label in (*_UNICODE_LABELS, "", "ab", "3a", "\u0661"):
        assert revisions._token(label) is None, label
    assert revision_of("Plan Rev\u00a03.pdf") is None
    assert revision_of("Plan 101\u00a0v2.pdf") is None
    assert revision_of("Plan Rev 3.pdf") is not None
    assert revision_of("Plan 101 v2.pdf") is not None
