"""SCI-WP09 slice 1: the frontier dossier document (SCI-T047). Synthetic data only."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from decimal import Decimal

import pytest

from my_pa.domain.common.citation import citation_tag, find_bare_ids
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.sci.receipt import CalculationStatus
from my_pa.domain.sci_dossier.document import (
    Alternative,
    ClaimLine,
    CoverageGap,
    Dossier,
    EvidenceHandle,
    ReceiptRef,
    ReceiptValue,
    SituationRef,
)
from my_pa.domain.sci_dossier.vocabulary import (
    Disclosure,
    DossierRefusal,
    DossierRefusalError,
    EpistemicLabel,
    SectionKind,
)
from my_pa.domain.sci_situations.records import RevisionRecord
from my_pa.domain.sci_situations.vocabulary import RevisionAction
from my_pa.domain.sci_sources.capabilities import (
    HISTORICAL_VERSION_UNAVAILABLE,
    SourceFamily,
    point_in_time_support,
)
from tests.unit.sci_dossier_scene import (
    ACTIVITY,
    DOC,
    FENCE,
    KNOWLEDGE,
    MAIL,
    REFUSED,
    SITUATION,
    dossier,
    evidence,
    finish_receipt,
    rid,
)


def _refused(code: DossierRefusal) -> pytest.RaisesExc[DossierRefusalError]:
    return pytest.raises(DossierRefusalError, match=f"^{code.value}:")


def test_a_complete_dossier_builds_and_digests() -> None:
    built = dossier()
    digest = built.digest()
    assert len(digest) == 64
    document = json.loads(built.canonical())
    assert document["schema_version"] == 1
    assert document["situation"] == {
        "root_id": "sciroot-0001",
        "revision_no": 3,
        "input_fence_digest": FENCE,
    }
    assert document["as_of_cutoff"] == 100
    assert set(document) == {
        "schema_version",
        "situation",
        "as_of_cutoff",
        "section_disclosure",
        "consequence",
        "window",
        "alternatives",
        "calculations",
        "coverage",
        "evidence",
    }


def test_every_claim_line_carries_a_server_built_citation_per_handle() -> None:
    built = dossier()
    handles = built.handle_map()
    document = json.loads(built.canonical())
    for line in document["consequence"]:
        assert line["citations"] == [handles[h].citation for h in line["handles"]]
        for record_id, cited in zip(line["handles"], line["citations"], strict=True):
            assert cited.startswith(f"[{record_id} | ")
            assert not find_bare_ids(cited)


def test_the_citation_is_the_wp_cite_citation() -> None:
    values = {"subject": "Steel release", "sender": "Fabricator"}
    built = EvidenceHandle.build(IdKind.COMMUNICATION_MESSAGE, MAIL, values)
    assert built.citation == citation_tag(IdKind.COMMUNICATION_MESSAGE, MAIL, values)
    assert (
        built.citation
        == f"[{MAIL} | Email from Fabricator at an unknown time with subject Steel release]"
    )


def test_digest_is_stable_under_reordering() -> None:
    base = dossier()
    shuffled = dossier(
        evidence=tuple(reversed(evidence())),
        consequence=tuple(reversed(base.consequence)),
        alternatives=tuple(reversed(base.alternatives)),
        receipts=tuple(reversed(base.receipts)),
        section_disclosure=dict(reversed(list(base.section_disclosure.items()))),
    )
    assert shuffled.digest() == base.digest()
    line = next(item for item in base.consequence if len(item.handles) > 1)
    flipped = ClaimLine(line.text, line.label, tuple(reversed(line.handles)), line.receipts)
    assert flipped == line


def test_each_component_moves_the_digest() -> None:
    base = dossier().digest()
    assert dossier(as_of_cutoff=101).digest() != base
    assert dossier(situation=SituationRef("sciroot-0001", 4, FENCE)).digest() != base
    moved = dict.fromkeys(SectionKind, Disclosure.CLOUD_ELIGIBLE)
    moved[SectionKind.WINDOW] = Disclosure.LOCAL_ONLY
    assert dossier(section_disclosure=moved).digest() != base
    assert dossier(gaps=()).digest() != base


def test_an_ungrounded_claim_is_refused() -> None:
    with _refused(DossierRefusal.UNGROUNDED_CLAIM):
        ClaimLine("Steel is late.", EpistemicLabel.JUDGMENT, ())


def test_a_claim_naming_a_handle_outside_the_evidence_list_is_refused() -> None:
    stranger = rid(IdKind.TASK, 99)
    with _refused(DossierRefusal.UNKNOWN_HANDLE):
        dossier(window=(ClaimLine("Invented.", EpistemicLabel.JUDGMENT, (stranger,)),))


def test_a_candidate_cannot_be_labelled_a_fact() -> None:
    with _refused(DossierRefusal.FACT_NOT_NATIVE):
        dossier(window=(ClaimLine("Fabricator runs late.", EpistemicLabel.FACT, (KNOWLEDGE,)),))
    with _refused(DossierRefusal.FACT_NOT_NATIVE):
        dossier(window=(ClaimLine("Mixed.", EpistemicLabel.FACT, (ACTIVITY, KNOWLEDGE)),))


def test_a_fact_rests_on_no_calculation_and_a_calculation_on_a_reportable_receipt() -> None:
    digest = finish_receipt().digest
    with _refused(DossierRefusal.FACT_WITH_CALCULATION):
        ClaimLine("Float is 3.5 days.", EpistemicLabel.FACT, (ACTIVITY,), (digest,))
    with _refused(DossierRefusal.CALCULATION_WITHOUT_RECEIPT):
        ClaimLine("Float is 3.5 days.", EpistemicLabel.CALCULATION, (ACTIVITY,))
    with _refused(DossierRefusal.CALCULATION_WITHOUT_RECEIPT):
        dossier(
            window=(
                ClaimLine(
                    "Refused math.", EpistemicLabel.CALCULATION, (ACTIVITY,), (REFUSED.digest,)
                ),
            )
        )
    with _refused(DossierRefusal.UNKNOWN_RECEIPT):
        dossier(
            window=(
                ClaimLine(
                    "Unknown math.",
                    EpistemicLabel.CALCULATION,
                    (ACTIVITY,),
                    (hashlib.sha256(b"other").hexdigest(),),
                ),
            )
        )


def test_a_refused_receipt_carries_no_number() -> None:
    with _refused(DossierRefusal.REFUSED_RECEIPT_WITH_VALUES):
        ReceiptRef(REFUSED.digest, CalculationStatus.NOT_REPORTABLE, (ReceiptValue("x", 1),))


def test_receipt_ref_reads_digest_and_status_from_the_receipt() -> None:
    ref = finish_receipt()
    assert ref.status is CalculationStatus.EXACT
    assert ref.quotable() == {"float_days": "3.50", "slip_days": "4"}
    assert finish_receipt(2401).digest != ref.digest


@pytest.mark.parametrize("value", [3.5, True, "3.5", Decimal("NaN"), Decimal("Infinity")])
def test_a_receipt_value_is_an_int_or_a_finite_decimal(value: object) -> None:
    with _refused(DossierRefusal.MALFORMED):
        ReceiptValue("x", value)  # type: ignore[arg-type]


def test_historical_version_unavailable_is_an_explicit_gap_never_filled() -> None:
    gap = CoverageGap.from_answer(point_in_time_support("communications"))
    assert gap.code == HISTORICAL_VERSION_UNAVAILABLE
    assert gap.family is SourceFamily.COMMUNICATIONS
    judged = (ClaimLine("Fabricator wrote.", EpistemicLabel.JUDGMENT, (MAIL,)),)
    document = json.loads(dossier(gaps=(gap,), consequence=judged, window=()).canonical())
    assert document["coverage"]["gaps"] == [
        {
            "family": "communications",
            "code": HISTORICAL_VERSION_UNAVAILABLE,
            "reason": "clock_unmapped",
            "disclosure": "cloud_eligible",
        }
    ]
    # A fact citing a communications message would fill the gap with a current read.
    with _refused(DossierRefusal.GAP_FILLED):
        dossier(
            gaps=(gap,),
            consequence=(ClaimLine("Fabricator wrote.", EpistemicLabel.FACT, (MAIL,)),),
            window=(),
        )


def test_an_available_family_is_not_a_gap() -> None:
    with _refused(DossierRefusal.NOT_A_GAP):
        CoverageGap.from_answer(point_in_time_support("project_reports"))
    with _refused(DossierRefusal.MALFORMED):
        CoverageGap(SourceFamily.PDI, "clock_unmapped", code="SOMETHING_ELSE")


def test_text_with_a_bare_record_id_is_refused() -> None:
    with _refused(DossierRefusal.BARE_RECORD_ID):
        ClaimLine(f"See {MAIL} for details.", EpistemicLabel.JUDGMENT, (MAIL,))
    with _refused(DossierRefusal.BARE_RECORD_ID):
        Alternative(
            "x", f"Per {ACTIVITY}", (ClaimLine("ok", EpistemicLabel.JUDGMENT, (ACTIVITY,)),)
        )


def test_a_handle_needs_a_citable_kind_and_its_own_citation() -> None:
    with _refused(DossierRefusal.KIND_NOT_CITABLE):
        EvidenceHandle.build(IdKind.REVIEW_CASE, rid(IdKind.REVIEW_CASE, 1), {})
    with _refused(DossierRefusal.CITATION_NOT_SERVER_BUILT):
        EvidenceHandle(IdKind.TASK, rid(IdKind.TASK, 1), f"[{rid(IdKind.TASK, 2)} | task_x]")
    with _refused(DossierRefusal.CITATION_NOT_SERVER_BUILT):
        EvidenceHandle(IdKind.TASK, rid(IdKind.TASK, 1), rid(IdKind.TASK, 1))
    with _refused(DossierRefusal.MALFORMED):
        EvidenceHandle.build(IdKind.TASK, rid(IdKind.COMMITMENT, 1), {"title": "x"})


def test_every_section_must_be_classified() -> None:
    partial = dict.fromkeys(SectionKind, Disclosure.CLOUD_ELIGIBLE)
    del partial[SectionKind.EVIDENCE]
    with _refused(DossierRefusal.MALFORMED):
        dossier(section_disclosure=partial)
    raw = {kind.value: Disclosure.CLOUD_ELIGIBLE for kind in SectionKind}
    with _refused(DossierRefusal.MALFORMED):
        dossier(section_disclosure=raw)


def test_duplicates_and_bounds_are_refused() -> None:
    with _refused(DossierRefusal.DUPLICATE):
        dossier(evidence=(*evidence(), evidence()[0]))
    with _refused(DossierRefusal.DUPLICATE):
        ClaimLine("x", EpistemicLabel.JUDGMENT, (MAIL, MAIL))
    base = dossier()
    with _refused(DossierRefusal.DUPLICATE):
        dossier(window=base.window + base.window)
    with _refused(DossierRefusal.BOUND_EXCEEDED):
        ClaimLine("x" * 2001, EpistemicLabel.JUDGMENT, (MAIL,))
    with _refused(DossierRefusal.MALFORMED):
        dossier(evidence=())


def test_situation_ref_reads_a_fenced_revision() -> None:
    record = RevisionRecord(
        situation_root_id="sciroot-0001",
        revision_no=3,
        action=RevisionAction.DETECTED,
        related_root_id=None,
        input_fence_digest=FENCE,
        review_case_id=None,
        idempotency_key="k-1",
        request_digest="d-1",
    )
    assert SituationRef.of(record) == SITUATION
    with _refused(DossierRefusal.MALFORMED):
        SituationRef.of(replace(record, input_fence_digest=None))
    with _refused(DossierRefusal.MALFORMED):
        SituationRef("sciroot-0001", 3, "not-hex")
    with _refused(DossierRefusal.MALFORMED):
        SituationRef("sciroot-0001", 0, FENCE)


def test_a_dossier_is_immutable_and_has_no_float() -> None:
    built = dossier()
    with pytest.raises(AttributeError):
        built.as_of_cutoff = 5  # type: ignore[misc]
    assert "." not in json.dumps(json.loads(built.canonical())["as_of_cutoff"])
    with _refused(DossierRefusal.MALFORMED):
        dossier(as_of_cutoff=1.0)
    assert isinstance(Dossier, type)
    assert DOC in built.handle_map()
