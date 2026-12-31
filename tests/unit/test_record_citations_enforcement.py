"""WP-CITE corrective cycle 1: enforcement routes and degradation, in process.

Through `normalize` and `ApplicationService.invoke` over the `FakeUnitOfWork`
(the WP06 transfer rig), so without a database:

* M1: inline `gzip+base64` report content is scanned as its decoded body, and a
  chunked `reports.transfer.finalize` scans the assembled content before it
  mints a token (`warn` answers `citation_warning`; `refuse` writes nothing);
* M3: a refusal is an `invalid_request` problem naming `bare_record_id`, with
  the bounded `bare_record_ids` extension;
* L1: only a remote client's submission is scanned (a local caller under
  `refuse` is not refused);
* L4: a citation lookup that fails answers the read uncited, never
  `internal_error`.

The citation lookup of the in-memory double is absent unless a test installs
one, so offending ids are listed with a `null` citation. Every identifier and
byte here is synthetic.
"""

from __future__ import annotations

import base64
import gzip
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

import pytest

from my_pa.adapters.mcp.chatllm_gateway import feature_label
from my_pa.adapters.normalization import normalize
from my_pa.contracts.ports import CitationLookupRepository
from my_pa.domain.common.citation import CitationEnforcement
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.identity.operation import Capability
from my_pa.domain.identity.operator_surface import OperatorSurface
from my_pa.domain.reports.vocabulary import TransferState
from tests.conftest import FakeUnitOfWork, Scene
from tests.unit.test_reports_transfer_application import (
    CLIENT_A,
    Rig,
    _finalize,
    _invoke,
    _ok,
    _rig,
    _snapshot,
    _uploaded,
)

MESSAGE: Final = f"{IdKind.COMMUNICATION_MESSAGE.value}_{'a' * 32}"
TASK: Final = f"{IdKind.TASK.value}_{'b' * 32}"


def _with(scene: Scene, tmp_path: Path, enforcement: CitationEnforcement) -> Rig:
    rig = _rig(scene, tmp_path)
    rig.service._citation_enforcement = enforcement
    return rig


def _gzip_content(body: str) -> dict[str, Any]:
    encoded = base64.b64encode(gzip.compress(body.encode(), mtime=0)).decode()
    return {"format": "markdown", "encoding": "gzip+base64", "encoded": encoded}


def _publish(rig: Rig, content: dict[str, Any], key: str, client: str | None) -> dict[str, Any]:
    return _invoke(
        rig,
        Capability.REPORTS_PUBLISH,
        {"title": "Synthetic report", "content": content, "idempotency_key": key},
        client=client,
    )


def _warning(*record_ids: str) -> dict[str, Any]:
    return {
        "code": "bare_record_id",
        "bare_record_ids": [
            {"record_id": record_id, "citation_tag": None} for record_id in record_ids
        ],
        "truncated": False,
    }


def test_inline_gzip_content_is_scanned_as_its_decoded_body(scene: Scene, tmp_path: Path) -> None:
    rig = _with(scene, tmp_path, CitationEnforcement.WARN)
    answer = _ok(_publish(rig, _gzip_content(f"Follow up on {MESSAGE}"), "gz-1", CLIENT_A))
    assert answer["citation_warning"] == _warning(MESSAGE)


def test_a_transfer_is_scanned_once_assembled(scene: Scene, tmp_path: Path) -> None:
    rig = _with(scene, tmp_path, CitationEnforcement.WARN)
    staged = f"# Notes\n\nSee {TASK} and {MESSAGE}.\n".encode()
    session_id = _uploaded(rig, staged, fmt="markdown", client=CLIENT_A)
    answer = _ok(_finalize(rig, session_id, client=CLIENT_A))
    assert answer["content_token"].startswith("grxtk_")
    assert answer["citation_warning"] == _warning(TASK, MESSAGE)


def test_a_refused_transfer_is_not_finalized(scene: Scene, tmp_path: Path) -> None:
    rig = _with(scene, tmp_path, CitationEnforcement.REFUSE)
    staged = f"See {TASK}.".encode()
    session_id = _uploaded(rig, staged, fmt="text", client=CLIENT_A)
    before = _snapshot(rig)
    answer = _finalize(rig, session_id, client=CLIENT_A)
    error = answer["error"]
    assert error is not None and answer["result"] is None
    assert error["code"] == "invalid_request"
    assert error["safe_details"] == ["bare_record_id"]
    assert error["bare_record_ids"] == [{"record_id": TASK, "citation_tag": None}]
    assert _snapshot(rig) == before
    assert rig.scene.world.report_transfer_sessions[session_id].state is TransferState.OPEN


def test_a_refusal_lists_at_most_ten_ids(scene: Scene, tmp_path: Path) -> None:
    rig = _with(scene, tmp_path, CitationEnforcement.REFUSE)
    ids = [f"tsk_{index:032x}" for index in range(12)]
    before = dict(rig.scene.world.general_report_versions)
    answer = _publish(rig, {"format": "text", "body": " ".join(ids)}, "many-1", CLIENT_A)
    error = answer["error"]
    assert error is not None and answer["result"] is None
    assert [entry["record_id"] for entry in error["bare_record_ids"]] == ids[:10]
    assert dict(rig.scene.world.general_report_versions) == before


def test_a_local_submission_is_not_scanned(scene: Scene, tmp_path: Path) -> None:
    """L1: the operator CLI and the local web gateway are not connected clients."""
    rig = _with(scene, tmp_path, CitationEnforcement.REFUSE)
    answer = _ok(_publish(rig, {"format": "text", "body": f"See {TASK}."}, "local-1", None))
    assert "citation_warning" not in answer
    warned = _with(scene, tmp_path, CitationEnforcement.WARN)
    local = _ok(_publish(warned, {"format": "text", "body": f"See {TASK}."}, "local-2", None))
    assert "citation_warning" not in local


class _Failing(CitationLookupRepository):
    def values(
        self, principal_id: str, kind: IdKind, record_ids: Sequence[str]
    ) -> Mapping[str, Mapping[str, object]]:
        raise RuntimeError("synthetic lookup failure")


class _Labels(CitationLookupRepository):
    def values(
        self, principal_id: str, kind: IdKind, record_ids: Sequence[str]
    ) -> Mapping[str, Mapping[str, object]]:
        return {record_id: {"title": "Synthetic report"} for record_id in record_ids}


@pytest.mark.parametrize("lookup", [_Failing(), _Labels()], ids=["failing", "working"])
def test_a_failed_lookup_answers_the_read_uncited(
    scene: Scene,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lookup: CitationLookupRepository,
) -> None:
    """L4: the read never fails for its citations; the working lookup is the control."""
    rig = _with(scene, tmp_path, CitationEnforcement.WARN)
    published = _ok(_publish(rig, {"format": "text", "body": "Plain."}, "read-1", None))
    monkeypatch.setattr(FakeUnitOfWork, "citations", property(lambda _self: lookup), raising=False)
    read = _ok(_invoke(rig, Capability.REPORTS_READ, {"report_id": published["report_id"]}))
    cited = _values(read, "citation")
    if isinstance(lookup, _Failing):
        assert cited == []
    else:
        assert cited and all("Synthetic report" in str(value) for value in cited)
        assert not any("grpt_" in str(value) for value in cited)
        tags = _values(read, "citation_tag")
        assert tags and all(str(value).startswith("[grpt_") for value in tags)


def _values(value: object, key: str) -> list[object]:
    if isinstance(value, Mapping):
        found = [value[key]] if key in value else []
        for child in value.values():
            found += _values(child, key)
        return found
    if isinstance(value, list):
        return [item for child in value for item in _values(child, key)]
    return []


# ---- corrective cycle 2 -------------------------------------------------------------


@pytest.mark.parametrize("surface", [OperatorSurface.HTTP_GATEWAY, OperatorSurface.CLI])
def test_an_operator_surface_read_is_not_cited(
    scene: Scene, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, surface: OperatorSurface
) -> None:
    """The CLI and the local web gateway render their own (strictly decoded) shapes."""
    rig = _with(scene, tmp_path, CitationEnforcement.WARN)
    published = _ok(_publish(rig, {"format": "text", "body": "Plain."}, "surface-1", None))
    monkeypatch.setattr(
        FakeUnitOfWork, "citations", property(lambda _self: _Labels()), raising=False
    )
    wire = {
        "request_id": "req-surface",
        "purpose": "report_read",
        "principal_id": rig.scene.principal.principal_id,
        "requested_at": "2026-11-07T12:00:00.000Z",
        "payload": {"report_id": published["report_id"]},
    }
    metadata, command = normalize(Capability.REPORTS_READ.value, wire)
    on_surface = rig.service.invoke(
        metadata, command, principal=rig.scene.principal, operator_surface=surface
    ).model_dump(mode="json")
    assert _values(_ok(on_surface), "citation") == []
    # The control: the same read by a caller that is no operator surface is cited.
    assert _values(_ok(_invoke(rig, Capability.REPORTS_READ, wire["payload"])), "citation")


def test_records_cite_is_not_presented_as_lineage() -> None:
    """ChatLLM is granted `records.cite` and must see no `lineage` feature (R31-F08)."""
    assert feature_label("records.cite") == "citations"
    assert feature_label("records.lineage") == "lineage"
