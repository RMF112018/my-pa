"""WP-NIX-5: a SYNTHETIC MasterFormat-shaped catalog for tests.

The owner's real code list is never in the repository. These rows have the real
file's columns and code shapes (levels 1-5, `NN NN NN[.NN]`) with plain,
generic titles, enough for the rules, the shortlist and the loader to be tested.
"""

from __future__ import annotations

from typing import Final

from my_pa.domain.project_documents.csi_catalog import CsiCatalog, parse_catalog_csv

EDITION: Final = "synthetic-2016"

_DIVISIONS: Final = (
    ("00", "Synthetic Procurement"),
    ("01", "Synthetic General Requirements"),
    ("02", "Synthetic Existing Conditions"),
    ("03", "Synthetic Concrete"),
    ("04", "Synthetic Masonry"),
    ("05", "Synthetic Metals"),
    ("06", "Synthetic Wood and Plastics"),
    ("07", "Synthetic Thermal Protection"),
    ("08", "Synthetic Openings"),
    ("09", "Synthetic Finishes"),
    ("10", "Synthetic Specialties"),
    ("11", "Synthetic Equipment"),
    ("12", "Synthetic Furnishings"),
    ("21", "Synthetic Fire Suppression"),
    ("22", "Synthetic Plumbing"),
    ("23", "Synthetic HVAC"),
    ("26", "Synthetic Electrical"),
)
_SECTIONS: Final = (
    ("01 54 16", "Temporary Hoists", 4),
    ("03 21 00", "Reinforcing Steel", 3),
    ("03 30 00", "Cast Concrete", 3),
    ("05 44 00", "Metal Trusses", 3),
    ("05 50 00", "Metal Fabrications", 3),
    ("07 54 00", "Membrane Roofing", 3),
    ("08 10 00", "Doors and Frames", 2),
    ("09 20 00", "Plaster and Gypsum Board", 2),
    ("09 21 16", "Gypsum Board Assemblies", 4),
    ("09 21 16.23", "Gypsum Board Shaft Wall Assemblies", 5),
    ("09 30 00", "Tiling", 2),
    ("09 51 00", "Acoustical Ceilings", 3),
    ("09 90 00", "Painting and Coating", 2),
    ("10 14 00", "Signage", 3),
    ("11 12 00", "Parking Control Equipment", 3),
)


def catalog_csv() -> bytes:
    """The synthetic file, in the owner's file's exact column order."""
    lines = ["Code,Title,Level,Division,Division_Title"]
    titles = dict(_DIVISIONS)
    for division, title in _DIVISIONS:
        lines.append(f"{division} 00 00,{title},1,{division},{title}")
    for code, title, level in _SECTIONS:
        division = code[:2]
        lines.append(f"{code},{title},{level},{division},{titles[division]}")
    return ("\n".join(lines) + "\n").encode()


def catalog() -> CsiCatalog:
    return parse_catalog_csv(catalog_csv(), EDITION)
