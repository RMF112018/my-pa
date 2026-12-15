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

from my_pa.domain.project_documents.revisions import (
    family_key,
    family_leads,
    name_lead,
    revision_of,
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
    "Version",
    "sheet",
    "Unit",
    "3rdFloor",
    "\u00e9tage",
    "K\u212aey",
    "\u0130stanbul",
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
)
_SEPARATORS: Final = (" ", "_", "-", ".", " - ", "\u2013", "  ")
_EXTENSIONS: Final = (".pdf", ".PDF", ".dwg", "")


def lead_names(count: int = 4000, seed: int = 16) -> list[str]:
    """Synthetic file names: words around a revision token at any position."""
    pick = random.Random(seed)  # noqa: S311 - a deterministic test corpus
    names: list[str] = []
    for _ in range(count):
        words = [pick.choice(_WORDS) for _ in range(pick.randint(0, 4))]
        shape = pick.random()
        if shape < 0.6:
            words.insert(pick.randint(0, len(words)), pick.choice(_TOKENS))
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
    assert name_lead("Rev 2 Riser plan.pdf") == ""
    assert name_lead("Level 3 north riser plan.pdf") == "level 3 north"
    assert name_lead("R\u00e9sum\u00e9 Rev 2.pdf") == ""
    assert family_leads("d", "T/F/Riser plan Rev 2.pdf", "Riser plan Rev 2.pdf") == {
        "",
        "riser",
        "riser plan",
    }


def test_sheets_of_one_folder_carry_different_leads() -> None:
    """Sheet-numbered drawings are keyed apart, so one sheet's family read never
    reads the rest of the folder (the reviewer's probe shape)."""
    leads = {name_lead(f"M-{sheet} Rev 1.pdf") for sheet in range(100, 400)}
    assert len(leads) == 300
    assert name_lead("M-205 Rev 4.pdf") in family_leads(
        "d", "T/F/M-205 Rev 1.pdf", "M-205 Rev 1.pdf"
    )
