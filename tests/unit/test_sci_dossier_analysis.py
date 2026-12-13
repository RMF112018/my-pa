"""SCI-WP09 slice 1: the frontier analysis contract (SCI-T047, SCI-T049). Synthetic only."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.sci_dossier import analysis as analysis_module
from my_pa.domain.sci_dossier.analysis import (
    AnalysisRefusal,
    AnalysisRequest,
    ClientAnalysis,
    admit_request,
    parse_analysis_request,
    validate_analysis,
)
from my_pa.domain.sci_dossier.disclosure import DossierView, SectionAuthorization, redact
from my_pa.domain.sci_dossier.vocabulary import (
    CLIENT_ANALYSIS_STAMP,
    ClientClass,
    Disclosure,
    DossierRefusal,
    DossierRefusalError,
    QuestionKind,
)
from tests.unit.sci_dossier_scene import (
    ACTIVITY,
    DOC,
    FENCE,
    KNOWLEDGE,
    MAIL,
    PRIVATE_MAIL,
    SITUATION,
    dossier,
    finish_receipt,
    rid,
)

CLIENT = ClientClass.CLAUDE


def _view(client: ClientClass = CLIENT) -> DossierView:
    return redact(dossier(), client, SectionAuthorization.everything())


def _request(**overrides: object) -> AnalysisRequest:
    raw: dict[str, Any] = {
        "question_kind": "compare_alternatives",
        "situation": {"root_id": "sciroot-0001", "revision_no": 3, "input_fence_digest": FENCE},
        "alternative_ids": ["no_action", "expedite"],
    }
    raw.update(overrides)
    return parse_analysis_request(raw)


def _analysis(view: DossierView, **overrides: object) -> dict[str, Any]:
    citation = view.visible_handles[ACTIVITY]
    body: dict[str, Any] = {
        "schema_version": 1,
        "view_digest": view.digest(),
        "question_kind": "compare_alternatives",
        "summary": f"Expediting protects the erection start {citation}.",
        "points": [
            {
                "text": "Doing nothing consumes the float.",
                "cites": [ACTIVITY, MAIL],
                "figures": [
                    {"receipt": finish_receipt().digest, "name": "float_days", "value": "3.50"}
                ],
            }
        ],
    }
    body.update(overrides)
    return body


def _refusal(result: object) -> tuple[DossierRefusal, ...]:
    assert isinstance(result, AnalysisRefusal), result
    return result.reasons


def test_a_well_formed_request_parses_and_is_admitted() -> None:
    request = _request()
    assert request.question_kind is QuestionKind.COMPARE_ALTERNATIVES
    assert request.situation == SITUATION
    assert request.alternative_ids == ("expedite", "no_action")
    view = redact(dossier(), ClientClass.LOCAL, SectionAuthorization.everything())
    assert admit_request(request, view, ClientClass.LOCAL) is request


@pytest.mark.parametrize(
    "overrides",
    [
        {"question_kind": "predict_the_future"},
        {"question_kind": 3},
        {"extra": True},
        {"situation": {"root_id": "sciroot-0001", "revision_no": 3}},
        {"situation": {"root_id": "sciroot-0001", "revision_no": "3", "input_fence_digest": FENCE}},
        {"alternative_ids": "no_action"},
        {"alternative_ids": [f"alt{n}" for n in range(9)]},
        {"alternative_ids": ["a", "a"]},
    ],
)
def test_a_malformed_request_is_refused(overrides: dict[str, Any]) -> None:
    with pytest.raises(DossierRefusalError):
        _request(**overrides)


def test_a_request_must_match_the_view_it_was_shown() -> None:
    view = _view()
    with pytest.raises(DossierRefusalError, match=r"^unknown_alternative:"):
        admit_request(_request(alternative_ids=["accelerate"]), view, CLIENT)
    assert admit_request(_request(), view, CLIENT).alternative_ids == ("expedite", "no_action")
    admitted = _request(alternative_ids=["no_action"])
    assert admit_request(admitted, view, CLIENT) is admitted
    other = _request(
        alternative_ids=[],
        situation={"root_id": "sciroot-0002", "revision_no": 3, "input_fence_digest": FENCE},
    )
    with pytest.raises(DossierRefusalError, match=r"^situation_mismatch:"):
        admit_request(other, view, CLIENT)
    with pytest.raises(DossierRefusalError, match=r"^situation_mismatch:"):
        admit_request(admitted, view, ClientClass.LOCAL)


def test_a_grounded_analysis_is_accepted_as_advisory_client_analysis() -> None:
    view = _view()
    request = _request(alternative_ids=["no_action"])
    result = validate_analysis(_analysis(view), view=view, request=request, client=CLIENT)
    assert isinstance(result, ClientAnalysis)
    assert result.stamp == CLIENT_ANALYSIS_STAMP == "client_analysis"
    assert result.document()["stamp"] == "client_analysis"
    assert result.points[0].cites == (MAIL, ACTIVITY)
    assert len(result.digest()) == 64
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.stamp = "accepted"  # type: ignore[misc]
    with pytest.raises(TypeError):
        ClientAnalysis(  # type: ignore[call-arg]
            client=CLIENT,
            view_digest=view.digest(),
            question_kind=QuestionKind.EXPLAIN_CONSEQUENCE,
            summary="x",
            points=(),
            stamp="promoted",
        )


def test_nothing_in_the_contract_promotes() -> None:
    public = [name for name in dir(analysis_module) if not name.startswith("_")]
    assert not [name for name in public if "promot" in name.lower() or "dispos" in name.lower()]
    assert [f.name for f in dataclasses.fields(ClientAnalysis)][-1] == "stamp"


def test_every_remote_client_gets_the_same_answer() -> None:
    results = set()
    for client in (ClientClass.CHATLLM, ClientClass.CHATGPT, ClientClass.GROK, ClientClass.CLAUDE):
        view = _view(client)
        request = _request(alternative_ids=["no_action"])
        result = validate_analysis(_analysis(view), view=view, request=request, client=client)
        assert isinstance(result, ClientAnalysis)
        results.add((view.digest(), result.points, result.summary))
    assert len(results) == 1


def _validate(**overrides: object) -> object:
    view = _view()
    request = _request(alternative_ids=["no_action"])
    return validate_analysis(
        _analysis(view, **overrides), view=view, request=request, client=CLIENT
    )


def test_an_invented_citation_is_refused() -> None:
    stranger = rid(IdKind.TASK, 77)
    point = {"text": "x", "cites": [stranger]}
    assert _refusal(_validate(points=[point])) == (DossierRefusal.UNKNOWN_HANDLE,)
    forged = f"[{ACTIVITY} | sch_act_P-1_A100_Approval granted]"
    assert DossierRefusal.CITATION_NOT_SERVER_BUILT in _refusal(_validate(summary=f"See {forged}."))
    fake = f"[{stranger} | task_Invented]"
    assert DossierRefusal.UNKNOWN_HANDLE in _refusal(_validate(summary=f"See {fake}."))


def test_a_handle_hidden_from_the_client_cannot_be_cited() -> None:
    for hidden in (DOC, PRIVATE_MAIL):
        point = {"text": "x", "cites": [hidden]}
        assert _refusal(_validate(points=[point])) == (DossierRefusal.UNKNOWN_HANDLE,)


def test_a_bare_record_id_in_text_is_refused() -> None:
    assert _refusal(_validate(summary=f"Per {KNOWLEDGE} the fabricator is late.")) == (
        DossierRefusal.BARE_RECORD_ID,
    )


@pytest.mark.parametrize(
    "summary",
    [
        "The release is approved.",
        "Dates CONFIRMED by the PM.",
        "This is authoritative.",
        "Not approved yet.",
    ],
)
def test_an_authority_claim_is_refused(summary: str) -> None:
    assert _refusal(_validate(summary=summary)) == (DossierRefusal.AUTHORITY_CLAIM,)


@pytest.mark.parametrize("value", ["3.5", "4", "3.500", "-3.50"])
def test_a_foreign_number_is_refused(value: str) -> None:
    figure = {"receipt": finish_receipt().digest, "name": "float_days", "value": value}
    point = {"text": "x", "cites": [ACTIVITY], "figures": [figure]}
    assert _refusal(_validate(points=[point])) == (DossierRefusal.FOREIGN_NUMBER,)


def test_a_number_from_another_value_or_an_unshown_receipt_is_refused() -> None:
    misnamed = {"receipt": finish_receipt().digest, "name": "slip_days", "value": "3.50"}
    point = {"text": "x", "cites": [ACTIVITY], "figures": [misnamed]}
    assert _refusal(_validate(points=[point])) == (DossierRefusal.FOREIGN_NUMBER,)
    elsewhere = {"receipt": finish_receipt(9).digest, "name": "float_days", "value": "3.50"}
    point = {"text": "x", "cites": [ACTIVITY], "figures": [elsewhere]}
    assert _refusal(_validate(points=[point])) == (DossierRefusal.UNKNOWN_RECEIPT,)


@pytest.mark.parametrize(
    "overrides",
    [
        {"verdict": "approve"},
        {"schema_version": 2},
        {"question_kind": "predict"},
        {"points": [{"text": "x", "cites": [ACTIVITY], "confidence": "high"}]},
        {
            "points": [
                {
                    "text": "x",
                    "cites": [ACTIVITY],
                    "figures": [{"receipt": "r", "name": "n", "value": "1"}],
                }
            ]
        },
        {
            "points": [
                {
                    "text": "x",
                    "cites": [ACTIVITY],
                    "figures": [
                        {"receipt": finish_receipt().digest, "name": "float_days", "value": 3.5}
                    ],
                }
            ]
        },
        {
            "points": [
                {
                    "text": "x",
                    "cites": [ACTIVITY],
                    "figures": [
                        {
                            "receipt": finish_receipt().digest,
                            "name": "float_days",
                            "value": "3.50",
                            "unit": "d",
                        }
                    ],
                }
            ]
        },
        {"points": "x"},
        {"summary": ""},
    ],
)
def test_unknown_keys_and_wrong_types_are_refused(overrides: dict[str, Any]) -> None:
    assert _refusal(_validate(**overrides)) == (DossierRefusal.MALFORMED,)


def test_an_ungrounded_point_or_empty_analysis_is_refused() -> None:
    assert _refusal(_validate(points=[{"text": "x", "cites": []}])) == (
        DossierRefusal.UNGROUNDED_CLAIM,
    )
    assert _refusal(_validate(points=[])) == (DossierRefusal.UNGROUNDED_CLAIM,)


def test_a_stale_view_digest_or_other_question_is_refused() -> None:
    assert _refusal(_validate(view_digest="0" * 64)) == (DossierRefusal.SITUATION_MISMATCH,)
    assert _refusal(_validate(question_kind="identify_gaps")) == (
        DossierRefusal.SITUATION_MISMATCH,
    )


def test_every_reason_is_listed_sorted() -> None:
    reasons = _refusal(
        _validate(
            summary=f"Approved per {KNOWLEDGE}.",
            points=[{"text": "x", "cites": [DOC]}],
        )
    )
    assert reasons == (
        DossierRefusal.AUTHORITY_CLAIM,
        DossierRefusal.BARE_RECORD_ID,
        DossierRefusal.UNKNOWN_HANDLE,
    )


def test_a_withheld_alternative_cannot_be_asked_about() -> None:
    base = dossier()
    hidden = tuple(
        dataclasses.replace(alt, disclosure=Disclosure.WITHHELD)
        if alt.alternative_id == "expedite"
        else alt
        for alt in base.alternatives
    )
    view = redact(
        dossier(alternatives=hidden), ClientClass.LOCAL, SectionAuthorization.everything()
    )
    assert view.visible_alternatives == frozenset({"no_action"})
    with pytest.raises(DossierRefusalError, match=r"^unknown_alternative:"):
        admit_request(_request(), view, ClientClass.LOCAL)
