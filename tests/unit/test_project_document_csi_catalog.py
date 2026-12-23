"""WP-NIX-5: CSI is read only against the loaded MasterFormat catalog. Synthetic.

The defect this closes: any six digits in a folder or file name whose first
pair was a division became a CSI section, so dates ("Rec'd 11.12.25",
"Package_071526", "5.28.2026 Drawings") were classified as CSI. Now a path
number is a value only when the catalog holds its code and its segment
corroborates it; an uncorroborated code is a model candidate; no catalog, no
CSI value. The model's CSI answer is kept only for a catalog code its cited
passages print or describe.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Final

import pytest

from my_pa.domain.project_documents.classification import (
    ClassifiedValue,
    ContentBasis,
    DocumentInput,
    Field,
    Method,
    Passage,
    classify,
)
from my_pa.domain.project_documents.classification_model import (
    ShownPassage,
    csi_reference,
    parse_output,
    user_prompt,
)
from my_pa.domain.project_documents.csi_catalog import (
    CatalogError,
    CsiCatalog,
    CsiEntry,
    Tier,
    parse_catalog_csv,
    path_candidates,
    reads_as_date,
    stems,
    title_supported,
)
from tests.project_document_csi_samples import EDITION, catalog, catalog_csv

CATALOG: Final = catalog()


def _codes(segment: str) -> dict[str, Tier]:
    return {c.code: c.tier for c in path_candidates(CATALOG, [segment])}


# --- the catalog -------------------------------------------------------------------


def test_the_loader_keeps_every_row_and_hashes_the_file() -> None:
    raw = catalog_csv()
    loaded = parse_catalog_csv(raw, EDITION)
    assert loaded.edition == EDITION
    assert len(loaded.source_sha256) == 64
    assert loaded.entries["09 21 16.23"].level == 5
    assert loaded.get("09 21 16").title == "Gypsum Board Assemblies"  # type: ignore[union-attr]
    # An unknown level 5 code falls back to its level 1-4 parent.
    assert loaded.get("09 21 16.99").code == "09 21 16"  # type: ignore[union-attr]
    assert loaded.get("44 44 44") is None
    assert "09" in loaded.divisions


@pytest.mark.parametrize(
    ("mutate", "code"),
    [
        (lambda t: t.replace("Code,Title", "Kode,Title", 1), "header_mismatch"),
        (lambda t: t.replace("09 30 00,", "09 30,", 1), "code_invalid"),
        (lambda t: t + "09 30 00,Again,2,09,Synthetic Finishes\n", "code_duplicate"),
        (lambda t: t.replace("09 30 00,Tiling,2", "09 30 00,Tiling,7", 1), "level_invalid"),
        (
            lambda t: t.replace(
                "09 21 16.23,Gypsum Board Shaft Wall Assemblies,5",
                "09 21 16.23,Gypsum Board Shaft Wall Assemblies,4",
                1,
            ),
            "level_invalid",
        ),
        (
            lambda t: t.replace("09 30 00,Tiling,2,09", "09 30 00,Tiling,2,08", 1),
            "division_mismatch",
        ),
        (lambda t: t.replace("09 30 00,Tiling,", "09 30 00, ,", 1), "title_blank"),
        (lambda t: "\n".join(t.splitlines()[:10]) + "\n", "too_few_entries"),
    ],
)
def test_the_loader_refuses_a_malformed_file_with_a_closed_code(mutate: object, code: str) -> None:
    text = catalog_csv().decode()
    with pytest.raises(CatalogError, match=f"^{code}$"):
        parse_catalog_csv(mutate(text).encode(), EDITION)  # type: ignore[operator]


def test_the_loader_refuses_a_bad_edition_name_and_non_utf8() -> None:
    with pytest.raises(CatalogError, match=r"^edition_invalid$"):
        parse_catalog_csv(catalog_csv(), "Bad Name")
    with pytest.raises(CatalogError, match=r"^not_utf8$"):
        parse_catalog_csv(b"\xff\xfe\x00", EDITION)


def test_stems_fold_plurals_and_gerunds() -> None:
    assert stems("Tiling") == stems("tile") == {"til"}
    assert stems("Storefronts and Doors") == {"storefront", "door"}


# --- programmatic path rules --------------------------------------------------------


@pytest.mark.parametrize(
    "segment",
    [
        "Session Link Rec'd 11.12.25",
        "Change Events Package_071526",
        "Golf Maintenance_SPA Packages_250515",
        "5.28.2026 Real Drawings",
        "25-03-07",
        "Permit_2026-05-04_1633",
        "20260902T053250Z-9b56a572",
        "P250357 - Shared Documents",
        "Copy of GMP- DIV 08 Windows-Rev.01 12 16 2026.xlsx",
    ],
)
def test_a_date_or_timestamp_in_a_path_is_never_a_verified_section(segment: str) -> None:
    verified = {code for code, tier in _codes(segment).items() if tier is not Tier.CANDIDATE}
    assert verified <= {"08 00 00"}  # only the "DIV 08" cue, never the date


@pytest.mark.parametrize(
    ("segment", "code", "tier"),
    [
        ("05.4400 - Metal Trusses", "05 44 00", Tier.DOTTED),
        ("Alina - 520-05.4400-1 - Roof Truss Calcs.pdf", "05 44 00", Tier.DOTTED),
        ("Div 01 54 16 Hoists", "01 54 16", Tier.PREFIXED),
        ("Submittal #07 54 00-1 Revision 0_ Roofing.pdf", "07 54 00", Tier.PREFIXED),
        ("09 20 00 Plaster and Gypsum Board", "09 20 00", Tier.TITLED),
        ("09 30 00 Tile Scope Template.xlsx", "09 30 00", Tier.TITLED),
        ("Moss 23 00 00 HVAC SCOPE SHEET - 12-4-26.xlsx", "23 00 00", Tier.TITLED),
        ("Copy of GMP- DIV 08 Windows-Rev.01 12 16 2026.xlsx", "08 00 00", Tier.DIVISION),
    ],
)
def test_a_corroborated_catalog_code_is_verified(segment: str, code: str, tier: Tier) -> None:
    assert _codes(segment).get(code) is tier


#: WP-NIX-5b: the spellings a date takes in the owner's folder and file names
#: (integrator sweep 2026-12-23 against the 2016 edition: each of these made a
#: verified code for some days). `{m} {d} {y}` are two digits, `{Y}` four.
DATE_FORMS: Final = (
    "Submittal {m}.{d}.{y}",
    "Sub {m}{d}{y}",
    "Spec {m}.{d}.{y}",
    "Section {m}{d}{y}",
    "# {m}.{d}.{y}",
    "Submittal #{m}{d}{y} received",
    "Drawings {m}.{d}{y}",
    "Meeting {m}.{Y}",
    "Submittal {y}{m}{d}",
    "Rec'd {m}.{d}.{y}",
    "Package_{m}{d}{y}",
)


def _days() -> list[date]:
    day, last = date(2015, 1, 1), date(2027, 12, 31)
    found = []
    while day <= last:
        found.append(day)
        day += timedelta(days=1)
    return found


def _segment(form: str, day: date) -> str:
    return form.format(m=f"{day:%m}", d=f"{day:%d}", y=f"{day:%y}", Y=f"{day:%Y}")


def test_no_date_in_any_spelling_is_a_verified_section_on_any_day() -> None:
    """Every day 2015-2027 in every form, against a catalog that holds every code
    those dates spell (the worst case: the real edition holds only some)."""
    segments = [_segment(form, day) for day in _days() for form in DATE_FORMS]
    codes = set()
    for segment in segments:
        digits = "".join(ch for ch in segment if ch.isdigit())[:6]
        codes.add(f"{digits[0:2]} {digits[2:4]} {digits[4:6]}")
    everything = CsiCatalog.of(
        "synthetic-dates",
        "0" * 64,
        [CsiEntry(code, "Synthetic Assembly", 3, code[:2], "Synthetic") for code in codes],
    )
    verified = [
        (segment, candidate.code, candidate.tier)
        for segment in segments
        for candidate in path_candidates(everything, [segment])
        if candidate.verified
    ]
    assert verified == []
    # The codes are there: each date is still offered to the model, as a candidate.
    assert path_candidates(everything, ["Submittal 12.21.26"])[0].tier is Tier.CANDIDATE


def test_a_date_like_code_with_its_title_after_it_is_still_verified() -> None:
    titled = CsiCatalog.of(
        "synthetic-dates", "0" * 64, [CsiEntry("08 14 16", "Flush Wood Doors", 4, "08", "Openings")]
    )
    found = path_candidates(titled, ["Submittal 08.14.16 Flush Wood Doors"])
    assert [(c.code, c.tier) for c in found] == [("08 14 16", Tier.PREFIXED)]
    # Without the title it reads as 14 Aug 2016: the model must confirm it.
    found = path_candidates(titled, ["Submittal 08.14.16"])
    assert [(c.code, c.tier) for c in found] == [("08 14 16", Tier.CANDIDATE)]


@pytest.mark.parametrize(
    ("pairs", "is_date"),
    [
        (("12", "21", "26"), True),  # MMDDYY
        (("25", "12", "21"), True),  # YYMMDD
        (("06", "20", "23"), True),  # MM.YYYY (and MMDDYY)
        (("02", "30", "26"), False),  # no 30 February; nor YYMMDD
        (("05", "44", "00"), False),  # 05.4400 Metal Trusses
        (("23", "00", "00"), False),
        (("01", "54", "16"), False),
        (("07", "54", "00"), False),
    ],
)
def test_reads_as_date(pairs: tuple[str, str, str], is_date: bool) -> None:
    assert reads_as_date(*pairs) is is_date


def test_an_uncorroborated_catalog_code_is_only_a_candidate() -> None:
    # 11 12 00 exists, but nothing in the name says parking control: a model candidate.
    assert _codes("Meeting notes 111200.pdf") == {"11 12 00": Tier.CANDIDATE}
    # A number the catalog does not hold is nothing at all.
    assert _codes("Report 44 44 44 final.pdf") == {}


# --- the deterministic stage -----------------------------------------------------------


def _csi_values(values: tuple[ClassifiedValue, ...]) -> list[tuple[str, Method, str | None]]:
    return [(v.value, v.method, v.rule_id) for v in values if v.field is Field.CSI_DIVISION]


def test_without_a_catalog_no_csi_value_is_produced() -> None:
    passages = (Passage(1, "page 1", "SECTION 09 21 16 GYPSUM BOARD ASSEMBLIES"),)
    document = DocumentInput(
        ContentBasis.CONTENT, "Synthetic/05.4400 - Metal Trusses/a.pdf", passages
    )
    assert _csi_values(classify(document, max_scan_chars=10_000)) == []


def test_with_a_catalog_path_and_heading_codes_are_checked() -> None:
    passages = (
        Passage(1, "page 1", "SECTION 09 21 16 GYPSUM BOARD ASSEMBLIES\nDIVISION 05 METALS"),
        Passage(2, "page 2", "SECTION 44 44 44 not a section"),
    )
    path = "Synthetic/Session Link Rec'd 11.12.25/05.4400 - Metal Trusses/a.pdf"
    document = DocumentInput(ContentBasis.CONTENT, path, passages, (), CATALOG)
    found = _csi_values(classify(document, max_scan_chars=10_000))
    assert ("05 44 00", Method.PATH_METADATA, "path.csi_dotted") in found
    assert ("09 21 16", Method.LEXICAL_RULE, "csi.section_heading") in found
    # A division heading alone is its catalog code; an unknown code and the date are nothing.
    assert ("05 00 00", Method.LEXICAL_RULE, "csi.division_heading") in found
    assert all(code not in {"11 12 25", "44 44 44"} for code, _, _ in found)


def test_a_division_heading_alone_is_the_division_code() -> None:
    passages = (Passage(1, "page 1", "DIVISION 09 FINISHES"),)
    document = DocumentInput(ContentBasis.CONTENT, None, passages, (), CATALOG)
    assert _csi_values(classify(document, max_scan_chars=10_000)) == [
        ("09 00 00", Method.LEXICAL_RULE, "csi.division_heading")
    ]


# --- model validation ---------------------------------------------------------------------


def _shown(text: str) -> tuple[ShownPassage, ...]:
    return (ShownPassage("P1", 1, "page 1", text),)


def _answer(value: str) -> dict[str, object]:
    return {
        "doc_type": {"value": None, "evidence": [], "confidence": "low"},
        "csi_division": {"value": value, "evidence": ["P1"], "confidence": "high"},
        "vendor": {"value": None, "evidence": [], "confidence": "low"},
        "roles": [],
        "identifiers": [],
        "keywords": [],
        "summary": {"text": None, "evidence": []},
    }


def test_the_model_csi_answer_must_be_a_catalog_code() -> None:
    shown = _shown("Refer to 44 44 44 for details")
    parsed = parse_output(_answer("44 44 44"), shown, model="judge", catalog=CATALOG)
    assert (parsed.values, dict(parsed.dropped)) == ((), {"not_in_vocabulary": 1})
    # No catalog loaded: nothing is kept.
    none = parse_output(_answer("09 21 16"), _shown("09 21 16"), model="judge")
    assert (none.values, dict(none.dropped)) == ((), {"not_in_vocabulary": 1})


def test_the_model_may_name_a_section_the_passages_describe_by_its_title() -> None:
    shown = _shown("Install gypsum board assemblies on metal studs at corridor walls.")
    parsed = parse_output(_answer("09 21 16"), shown, model="judge", catalog=CATALOG)
    [value] = parsed.values
    assert (value.value, value.method) == ("09 21 16", Method.LOCAL_MODEL)
    # A code whose title the passages do not carry (and whose number is absent) is dropped.
    wrong = parse_output(_answer("11 12 00"), shown, model="judge", catalog=CATALOG)
    assert dict(wrong.dropped) == {"not_in_evidence": 1}


def test_title_support_needs_the_titles_words() -> None:
    assert title_supported(CATALOG, "09 21 16", "gypsum board assemblies")
    assert not title_supported(CATALOG, "09 21 16", "painting of corridor walls")


def test_the_prompt_shows_path_codes_then_the_title_shortlist() -> None:
    shown = _shown("Acoustical ceilings and painting and coating of soffits")
    reference = csi_reference(CATALOG, "Synthetic/Notes 111200/a.pdf", shown)
    codes = [entry.code for entry in reference]
    assert codes[0] == "11 12 00"  # the path's (uncorroborated) candidate first
    assert {"09 51 00", "09 90 00"} <= set(codes)
    text = user_prompt(shown, reference)
    assert "CSI reference (MasterFormat code: title):" in text
    assert "09 51 00: Acoustical Ceilings" in text
    assert csi_reference(None, "x/05.4400 - Metal Trusses/a.pdf", shown) == ()
