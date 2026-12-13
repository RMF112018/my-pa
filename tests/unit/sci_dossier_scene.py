"""Synthetic scene shared by the SCI-WP09 dossier tests. No real data, no I/O."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.sci.receipt import (
    AnalyticalClass,
    AuthorityClass,
    CalculationStatus,
    InputRef,
    reportable_receipt,
)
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
from my_pa.domain.sci_dossier.vocabulary import Disclosure, EpistemicLabel, SectionKind
from my_pa.domain.sci_sources.capabilities import SourceFamily, point_in_time_support

FENCE: Final = hashlib.sha256(b"synthetic fence").hexdigest()
SITUATION: Final = SituationRef("sciroot-0001", 3, FENCE)


def rid(kind: IdKind, n: int) -> str:
    return f"{kind.value}_{n:032x}"


MAIL: Final = rid(IdKind.COMMUNICATION_MESSAGE, 1)
ACTIVITY: Final = rid(IdKind.SCHEDULE_ACTIVITY, 2)
KNOWLEDGE: Final = rid(IdKind.KNOWLEDGE_ASSERTION, 3)
DOC: Final = rid(IdKind.MANAGED_DOCUMENT, 4)
PRIVATE_MAIL: Final = rid(IdKind.COMMUNICATION_MESSAGE, 5)


def handle(
    kind: IdKind,
    record_id: str,
    values: Mapping[str, object],
    disclosure: Disclosure = Disclosure.CLOUD_ELIGIBLE,
    family: SourceFamily | None = None,
) -> EvidenceHandle:
    return EvidenceHandle.build(kind, record_id, values, disclosure=disclosure, family=family)


@dataclass(frozen=True)
class _Result:
    finish: int

    def canonical(self) -> dict[str, object]:
        return {"finish": self.finish}


def finish_receipt(finish: int = 2400) -> ReceiptRef:
    receipt = reportable_receipt(
        method="synthetic_backplan",
        method_version="1",
        analytical_class=AnalyticalClass.DERIVATION,
        authority=AuthorityClass.WORKING_SCHEDULE,
        as_of=100,
        inputs=(InputRef("synthetic_fixture", "activity", "v1"),),
        calendars=(),
        engine_version=None,
        assumptions=(),
        gaps=(),
        result=_Result(finish),
    )
    return ReceiptRef.of(
        receipt,
        (ReceiptValue("float_days", Decimal("3.50")), ReceiptValue("slip_days", 4)),
    )


REFUSED: Final = ReceiptRef(hashlib.sha256(b"refused").hexdigest(), CalculationStatus.UNSUPPORTED)

ALL_CLOUD: Final = dict.fromkeys(SectionKind, Disclosure.CLOUD_ELIGIBLE)


def evidence() -> tuple[EvidenceHandle, ...]:
    return (
        handle(
            IdKind.COMMUNICATION_MESSAGE,
            MAIL,
            {"subject": "Steel release", "sender": "Fabricator"},
            family=SourceFamily.COMMUNICATIONS,
        ),
        handle(
            IdKind.SCHEDULE_ACTIVITY,
            ACTIVITY,
            {"project_number": "P-1", "activity_code": "A100", "activity_name": "Erect steel"},
            family=SourceFamily.SCHEDULE,
        ),
        handle(IdKind.KNOWLEDGE_ASSERTION, KNOWLEDGE, {"statement": "Fabricator runs late"}),
        handle(
            IdKind.MANAGED_DOCUMENT,
            DOC,
            {"title": "Shop drawing log"},
            disclosure=Disclosure.LOCAL_ONLY,
        ),
        handle(
            IdKind.COMMUNICATION_MESSAGE,
            PRIVATE_MAIL,
            {"subject": "Personnel matter", "sender": "HR"},
            disclosure=Disclosure.WITHHELD,
            family=SourceFamily.COMMUNICATIONS,
        ),
    )


def dossier(**overrides: object) -> Dossier:
    receipt = finish_receipt()
    fields: dict[str, object] = {
        "situation": SITUATION,
        "as_of_cutoff": 100,
        "section_disclosure": ALL_CLOUD,
        "evidence": evidence(),
        "consequence": (
            ClaimLine(
                "Steel erection starts after the fabricator ships.",
                EpistemicLabel.FACT,
                (ACTIVITY, MAIL),
            ),
            ClaimLine(
                "A release slip consumes the float.",
                EpistemicLabel.CALCULATION,
                (ACTIVITY,),
                (receipt.digest,),
            ),
            ClaimLine("The fabricator may run late again.", EpistemicLabel.CANDIDATE, (KNOWLEDGE,)),
            ClaimLine("Shop drawings lag the release.", EpistemicLabel.JUDGMENT, (DOC,)),
            ClaimLine(
                "A personnel matter affects the crew.", EpistemicLabel.JUDGMENT, (PRIVATE_MAIL,)
            ),
        ),
        "window": (
            ClaimLine(
                "The release window closes on the need date.", EpistemicLabel.FACT, (ACTIVITY,)
            ),
        ),
        "alternatives": (
            Alternative(
                "no_action",
                "Do nothing",
                (
                    ClaimLine(
                        "Erection slips by the release slip.", EpistemicLabel.JUDGMENT, (ACTIVITY,)
                    ),
                ),
            ),
            Alternative(
                "expedite",
                "Expedite fabrication",
                (ClaimLine("Expediting costs premium time.", EpistemicLabel.JUDGMENT, (DOC,)),),
            ),
        ),
        "receipts": (receipt, REFUSED),
        "coverage": (
            ClaimLine("Schedule coverage is current only.", EpistemicLabel.JUDGMENT, (ACTIVITY,)),
        ),
        "gaps": (CoverageGap.from_answer(point_in_time_support("pdi")),),
    }
    fields.update(overrides)
    return Dossier(**fields)  # type: ignore[arg-type]
