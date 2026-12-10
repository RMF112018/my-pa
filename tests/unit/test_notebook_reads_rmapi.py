"""WP-RMNT-1: rmapi `get` (whole `.rmdoc`) and `geta` (annotations PDF), against the fake rmapi."""

from __future__ import annotations

from pathlib import Path

import pytest

from my_pa.contracts.ports import NotebookDeliveryError
from tests.meeting_notebook_fake_rmapi import FakeRmapi
from tests.notebook_reads_fixtures import annotated_pdf, rmdoc

DOC = "/TBR/TBR Standup/20261207-0900-Synthetic"


@pytest.fixture
def fake(tmp_path: Path) -> FakeRmapi:
    return FakeRmapi(tmp_path)


def test_download_returns_the_one_rmdoc_from_a_private_directory(fake: FakeRmapi) -> None:
    archive = rmdoc()
    fake.document(DOC)
    fake.archive(DOC, archive)
    assert fake.delivery().download(DOC) == archive
    (call,) = [call for call in fake.calls() if call["args"][0] == "get"]
    assert call["args"] == ["get", DOC]
    assert call["cwd"] != call["env"]["HOME"]


def test_annotations_run_geta_and_return_the_pdf(fake: FakeRmapi) -> None:
    pdf = annotated_pdf(2)
    fake.document(DOC)
    fake.annotated(DOC, pdf)
    assert fake.delivery().annotations(DOC) == pdf
    (call,) = [call for call in fake.calls() if call["args"][0] == "geta"]
    assert call["args"] == ["geta", DOC]


def test_a_silent_get_or_geta_is_a_closed_code(fake: FakeRmapi) -> None:
    fake.document(DOC)
    fake.answer("get", no_file=True)
    with pytest.raises(NotebookDeliveryError) as raised:
        fake.delivery().download(DOC)
    assert raised.value.code == "download_unreadable"
    fake.answer("geta", no_file=True)
    with pytest.raises(NotebookDeliveryError) as raised:
        fake.delivery().annotations(DOC)
    assert raised.value.code == "annotations_unreadable"


def test_a_failed_geta_is_classified(fake: FakeRmapi) -> None:
    fake.document(DOC)
    fake.answer("geta", code=1, stderr="dial tcp: i/o timeout")
    with pytest.raises(NotebookDeliveryError) as raised:
        fake.delivery().annotations(DOC)
    assert raised.value.code == "unreachable"


@pytest.mark.parametrize("path", ["relative/doc", "/TBR/../etc", "/TBR/a\nb"])
def test_paths_are_validated_before_rmapi_runs(fake: FakeRmapi, path: str) -> None:
    with pytest.raises((ValueError, NotebookDeliveryError)):
        fake.delivery().download(path)
    with pytest.raises((ValueError, NotebookDeliveryError)):
        fake.delivery().annotations(path)
    assert fake.verbs() == []
