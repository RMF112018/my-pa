"""WP-RMNB N3/N5: the rmapi adapter against a fake `rmapi` script; never the real cloud.

The fake (`tests.meeting_notebook_fake_rmapi`) answers as rmapi v0.0.35 was
observed to: `stat` prints JSON for an entry and `Error:  file doesn't exist`
(exit 1) for a missing one. "Missing" is only ever that exact answer; every
other failure raises, so a transient error can never be read as "no document,
no ink" (review round 1, finding 1).
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

from my_pa.contracts.ports import NotebookDeliveryError, RemoteDocument
from my_pa.infrastructure.meeting_notebooks.rmapi import RmapiDelivery, classify, redact
from tests.meeting_notebook_fake_rmapi import FakeRmapi

DOC = "/TBR/TBR Meetings/20261204-1530-Synthetic"


@pytest.fixture
def fake(tmp_path: Path) -> FakeRmapi:
    return FakeRmapi(tmp_path)


def test_put_uses_fixed_arguments_and_a_scrubbed_environment(
    fake: FakeRmapi, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("RMAPI_HOST", "RMAPI_AUTH", "RMAPI_DOC", "RMAPI_TRACE", "HTTPS_PROXY"):
        monkeypatch.setenv(name, "https://attacker.example")
    path = fake.delivery().put("/TBR/TBR Meetings", "20261204-1530-Synthetic", b"%PDF-1.4 x")
    assert path == DOC
    calls = fake.calls()
    assert fake.verbs() == ["stat", "stat", "put"]
    put = calls[-1]
    assert put["args"][:2] == ["put", "--force"] and put["args"][3] == "/TBR/TBR Meetings"
    assert put["uploaded_name"] == "20261204-1530-Synthetic.pdf"
    assert put["uploaded"] == "%PDF-1.4 x" and put["mode"] == "0o600"
    for call in calls:
        env = call["env"]
        assert env["RMAPI_CONFIG"] == str(fake.root / "rmapi.conf")
        assert not {"RMAPI_HOST", "RMAPI_AUTH", "RMAPI_DOC", "RMAPI_TRACE", "HTTPS_PROXY"} & set(
            env
        )
        assert os.path.realpath(env["HOME"]) == os.path.realpath(call["cwd"])
        assert env["TMPDIR"] == tempfile.gettempdir()  # rmapi's temp files: our tmpfs
    assert not Path(put["args"][2]).exists()


def test_missing_folders_are_made_component_by_component_and_only_when_missing(
    tmp_path: Path,
) -> None:
    fake = FakeRmapi(tmp_path, folders=("/TBR",))
    fake.delivery().put("/TBR/TBR Standup/Archive", "20261204-tbr-standup", b"%PDF")
    assert [call["args"] for call in fake.calls() if call["args"][0] != "put"] == [
        ["stat", "/TBR"],
        ["stat", "/TBR/TBR Standup"],
        ["mkdir", "/TBR/TBR Standup"],
        ["stat", "/TBR/TBR Standup/Archive"],
        ["mkdir", "/TBR/TBR Standup/Archive"],
    ]


# ---- stat: "missing" only on rmapi's own answer (finding 1) -----------------------------------


def test_stat_reads_the_documents_id_version_and_modified_client(fake: FakeRmapi) -> None:
    fake.document(DOC, id_="abc-123", version=0, modified="2026-12-05T15:47:44Z")
    assert fake.delivery().stat(DOC) == RemoteDocument(
        document_id="abc-123", version=0, modified_client="2026-12-05T15:47:44Z"
    )


# The exact answers rmapi v0.0.35 gave against the real cloud on 2026-12-05.
REAL_DOCUMENT = (
    '{"ID":"0d9f2b8e-4c1a-4f7e-9b3d-2a6c8e1f5b70","Name":"20261205-1000-Synthetic",'
    '"Version":0,"ModifiedClient":"2026-12-05T15:47:44Z","Type":"DocumentType",'
    '"CurrentPage":3,"Starred":false,"Parent":"6b1e9c2d-8f3a-4d5e-a7b9-c0d1e2f3a4b5",'
    '"Tags":[]}'
)
REAL_FOLDER = (
    '{"ID":"6b1e9c2d-8f3a-4d5e-a7b9-c0d1e2f3a4b5","Name":"TBR Meetings","Version":0,'
    '"ModifiedClient":"2026-11-30T09:12:01Z","Type":"CollectionType","CurrentPage":0,'
    '"Starred":false,"Parent":"","Tags":["STAFF MEETING"]}'
)


def test_stat_reads_the_real_clouds_document_and_folder_answers(fake: FakeRmapi) -> None:
    fake.answer("stat", code=0, stdout=REAL_DOCUMENT + "\n")
    assert fake.delivery().stat(DOC) == RemoteDocument(
        "0d9f2b8e-4c1a-4f7e-9b3d-2a6c8e1f5b70", 0, "2026-12-05T15:47:44Z"
    )
    fake.answer("stat", code=0, stdout=REAL_FOLDER + "\n")
    assert fake.delivery().stat("/TBR/TBR Meetings") == RemoteDocument(
        "6b1e9c2d-8f3a-4d5e-a7b9-c0d1e2f3a4b5", 0, "2026-11-30T09:12:01Z"
    )


def test_stat_is_none_only_on_the_exact_not_found_answer(fake: FakeRmapi) -> None:
    assert fake.delivery().stat(DOC) is None
    fake.answer("stat", code=1, stderr="Error:  file doesn't exist\n")
    assert fake.delivery().stat(DOC) is None


@pytest.mark.parametrize(
    ("code", "stdout", "stderr"),
    [
        (1, "", "500 Internal Server Error"),
        (1, "", ""),
        (1, "", "entry not found"),
        (2, "", "Error:  file doesn't exist"),
        (0, "not json", ""),
        (0, '{"Name": "x"}', ""),
        (1, "", "context deadline exceeded (Client.Timeout exceeded)"),
    ],
    ids=["http-500", "silent", "other-wording", "exit-2", "garbage", "no-id", "deadline"],
)
def test_every_other_stat_answer_raises(
    fake: FakeRmapi, code: int, stdout: str, stderr: str
) -> None:
    fake.answer("stat", code=code, stdout=stdout, stderr=stderr)
    with pytest.raises(NotebookDeliveryError):
        fake.delivery().stat(DOC)


def test_an_unknown_stat_failure_raises_from_has_ink_and_put_and_never_puts(
    fake: FakeRmapi,
) -> None:
    fake.document(DOC)
    fake.members("u.content", "u/p1.rm")
    fake.answer("stat", code=1, stderr="500 Internal Server Error")
    with pytest.raises(NotebookDeliveryError):
        fake.delivery().has_ink(DOC)
    with pytest.raises(NotebookDeliveryError):
        fake.delivery().put("/TBR/TBR Meetings", "20261204-1530-Synthetic", b"%PDF")
    assert "put" not in fake.verbs() and "mkdir" not in fake.verbs()


def test_a_silent_stat_failure_raises(fake: FakeRmapi) -> None:
    fake.answer("stat", code=1)
    with pytest.raises(NotebookDeliveryError):
        fake.delivery().has_ink(DOC)


# ---- failures, timeouts, validation --------------------------------------------------------


@pytest.mark.parametrize(
    ("stderr", "code"),
    [
        ("Error: failed to get user token: 401 Unauthorized", "auth_refused"),
        (
            "Enter one-time code (go to https://my.remarkable.com/device/desktop/connect):",
            "auth_refused",
        ),
        ("dial tcp: lookup internal.cloud.remarkable.com: no such host", "unreachable"),
        ("something else went wrong", "rmapi_error"),
    ],
)
def test_a_failed_put_raises_a_closed_code(fake: FakeRmapi, stderr: str, code: str) -> None:
    fake.answer("put", code=1, stderr=stderr)
    with pytest.raises(NotebookDeliveryError) as raised:
        fake.delivery().put("/TBR/TBR Meetings", "n", b"%PDF")
    assert raised.value.code == code
    assert "https://" not in raised.value.detail and len(raised.value.detail) <= 300


def test_a_hung_rmapi_is_killed_at_the_timeout(fake: FakeRmapi) -> None:
    fake.answer("put", sleep=5, code=0)
    with pytest.raises(NotebookDeliveryError) as raised:
        fake.delivery(timeout=1).put("/TBR/TBR Meetings", "n", b"%PDF")
    assert raised.value.code == "timeout"


def test_an_absent_binary_is_rmapi_missing(tmp_path: Path) -> None:
    delivery = RmapiDelivery(
        config_path=tmp_path / "c", binary=str(tmp_path / "absent"), cache_root=tmp_path / "x"
    )
    with pytest.raises(NotebookDeliveryError) as raised:
        delivery.put("/TBR", "n", b"%PDF")
    assert raised.value.code == "rmapi_missing"


def test_a_hung_stat_raises_timeout(fake: FakeRmapi) -> None:
    fake.answer("stat", sleep=5, code=0)
    with pytest.raises(NotebookDeliveryError) as raised:
        fake.delivery(timeout=1).stat("/TBR")
    assert raised.value.code == "timeout"


def test_a_call_cut_short_by_the_tick_budget_is_budget_exhausted_not_timeout(
    fake: FakeRmapi,
) -> None:
    """Round 3, N3: the cap is min(timeout, time left), and its expiry opens no circuit."""
    import time

    fake.answer("stat", sleep=5, code=0)
    started = time.monotonic()
    with pytest.raises(NotebookDeliveryError) as raised:
        fake.delivery(timeout=20).with_time_left(1).stat(DOC)
    assert raised.value.code == "budget_exhausted"
    assert time.monotonic() - started < 3


def test_no_time_left_runs_nothing(fake: FakeRmapi) -> None:
    with pytest.raises(NotebookDeliveryError) as raised:
        fake.delivery().with_time_left(0).stat(DOC)
    assert raised.value.code == "budget_exhausted"
    assert fake.calls() == []


def test_the_configured_timeout_still_applies_under_a_longer_budget(fake: FakeRmapi) -> None:
    fake.answer("stat", sleep=5, code=0)
    with pytest.raises(NotebookDeliveryError) as raised:
        fake.delivery(timeout=1).with_time_left(60).stat(DOC)
    assert raised.value.code == "timeout"


@pytest.mark.parametrize(
    ("folder", "name"),
    [
        ("TBR", "n"),
        ("/TBR/../x", "n"),
        ("/TBR//x", "n"),
        ("/TBR\n", "n"),
        ("/TBR", "-rf"),
        ("/TBR", "a/b"),
        ("/TBR", ".hidden"),
        ("/TBR", "bad\x07"),
    ],
)
def test_targets_are_validated_before_rmapi_runs(fake: FakeRmapi, folder: str, name: str) -> None:
    with pytest.raises(NotebookDeliveryError) as raised:
        fake.delivery().put(folder, name, b"%PDF")
    assert raised.value.code == "invalid_target"
    assert fake.calls() == []


def test_relative_config_and_bad_timeout_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="absolute"):
        RmapiDelivery(config_path=Path("rel.conf"))
    with pytest.raises(ValueError, match="positive"):
        RmapiDelivery(config_path=tmp_path / "c", timeout_seconds=0)


def test_redaction_removes_tokens_urls_and_addresses() -> None:
    text = (
        "user rmf@example.com token eyJhbGciOiJIUzI1NiJ9.payload.sig at "
        "https://internal.cloud.remarkable.com/sync/v3/files?x=1 failed\n\n twice"
    )
    assert redact(text) == "user [email] token [redacted] at [url] failed twice"
    assert len(redact("x " * 500)) == 300


def test_classify_prefers_unreachable_over_auth() -> None:
    assert classify("auth request: dial tcp 1.2.3.4:443: connection refused") == "unreachable"


# ---- WP-RMNT-2b: a throttled cloud is not a refused credential --------------------------


@pytest.mark.parametrize(
    ("output", "code"),
    [
        ("Error: failed to renew user token: 429", "rate_limited"),
        ("Error: status code: 429", "rate_limited"),
        ("Error: 429 Too Many Requests", "rate_limited"),
        ("http 429", "rate_limited"),
        ("Error: failed to renew user token: request failed with status 429", "rate_limited"),
        ("Error: failed to get user token: Too Many Requests", "rate_limited"),
        ("failed to renew user token: TOO MANY REQUESTS", "rate_limited"),
        ("sync: HTTP 429 Too Many Requests", "rate_limited"),
        ("Error: rate limit exceeded, retry later", "rate_limited"),
        ("Error: rate-limited by the server", "rate_limited"),
        ("auth request: dial tcp: 429 too many requests", "rate_limited"),
        ("Error: failed to renew user token", "auth_refused"),
        ("Error: failed to get user token: 401 Unauthorized", "auth_refused"),
        ("Error: 403 Forbidden", "auth_refused"),
        ("Enter one-time code:", "auth_refused"),
        # Corrective cycle 1: once it is not a throttle, any token or
        # authentication failure is a refused credential.
        ("Error: unable to authenticate device", "auth_refused"),
        ("Error: failed to create a new device token", "auth_refused"),
        ("Error: invalid user token", "auth_refused"),
        ("Error: unexpected token in JSON at position 4", "auth_refused"),
        # "auth" alone (an author) and a 429 outside HTTP context are not markers.
        ("Error: author field missing", "rmapi_error"),
        ("Error: upload id 14290 failed", "rmapi_error"),
        (
            "upload failed for /TBR/TBR Meetings/20261204-Room 429 sync: internal server error",
            "rmapi_error",
        ),
    ],
)
def test_classify_tells_throttling_from_a_refused_credential(output: str, code: str) -> None:
    assert classify(output) == code


def test_the_calls_own_names_are_hidden_before_classifying() -> None:
    path = "/TBR/TBR Meetings/Token 429 review"
    output = "upload of Token 429 review failed: internal server error"
    assert classify(output, hide=(path,)) == "rmapi_error"
    assert classify("Error: status 429 for Token 429 review", hide=(path,)) == "rate_limited"


def test_a_notebook_named_429_is_not_a_throttle(fake: FakeRmapi) -> None:
    # "status 429" in the echoed name would read as HTTP context: only hiding the
    # call's own names keeps it from starving every other notebook.
    fake.answer(
        "put",
        code=1,
        stderr="Error: upload failed for Status 429 sync: internal server error",
    )
    with pytest.raises(NotebookDeliveryError) as raised:
        fake.delivery().put_content_only("/TBR/TBR Meetings", "Status 429 sync", b"%PDF")
    assert raised.value.code == "rmapi_error"


def test_a_failed_move_hides_the_unescaped_name_too(fake: FakeRmapi) -> None:
    fake.answer("mv", code=1, stderr="Error: cannot move Plan [draft] review: conflict")
    with pytest.raises(NotebookDeliveryError) as raised:
        fake.delivery().move("/TBR/TBR Meetings/Plan [draft] review", "/TBR/Archive")
    assert "Plan" not in raised.value.detail and "draft" not in raised.value.detail


def test_tokens_are_redacted_before_any_name_is_hidden() -> None:
    hidden = redact("Error: bearer eyJtmpAAAABBBBCCCCDDDD rejected", hide=("/TBR/tmp/Weekly",))
    assert "AAAABBBB" not in hidden and "eyJ" not in hidden and "[redacted]" in hidden


def test_the_local_temporary_path_is_never_hidden(
    fake: FakeRmapi, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "tmp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "tmp"))
    fake.answer(
        "put", code=1, stderr="Error: bearer eyJtmpAAAABBBBCCCCDDDD rejected while reading tmp"
    )
    with pytest.raises(NotebookDeliveryError) as raised:
        fake.delivery().put_content_only("/TBR/TBR Meetings", "Weekly sync", b"%PDF")
    detail = raised.value.detail
    assert "AAAABBBB" not in detail and "[redacted]" in detail
    assert detail.endswith("while reading tmp")


def test_a_throttled_call_raises_rate_limited_with_a_redacted_detail(fake: FakeRmapi) -> None:
    fake.answer(
        "stat",
        code=1,
        stderr=(
            "Error: failed to renew user token: 429 Too Many Requests "
            "token eyJhbGciOiJIUzI1NiJ9.payloadpayload.signature for "
            "/TBR/TBR Meetings/Weekly sync with Pat"
        ),
    )
    with pytest.raises(NotebookDeliveryError) as raised:
        fake.delivery().stat("/TBR/TBR Meetings/Weekly sync with Pat")
    assert raised.value.code == "rate_limited"
    detail = raised.value.detail
    assert "429" in detail and "eyJ" not in detail
    assert "Weekly sync" not in detail and "with Pat" not in detail and "[target]" in detail


def test_redaction_hides_the_calls_own_paths_and_names() -> None:
    output = (
        "Error: put /work/w/Budget review.pdf into /TBR/TBR Meetings failed: Budget review exists"
    )
    hidden = redact(
        output,
        hide=("/TBR/TBR Meetings", "Budget review.pdf"),
    )
    assert "Budget" not in hidden and "TBR Meetings" not in hidden
    assert hidden.startswith("Error: put ")


# ---- has_ink: `put --force` deletes handwriting, so the service asks first -------------


def test_has_ink_reads_the_downloaded_rmdoc_for_page_files(fake: FakeRmapi) -> None:
    fake.document(DOC)
    fake.members("u.content", "u/p1.rm")
    assert fake.delivery().has_ink(DOC) is True
    get = [call for call in fake.calls() if call["args"][0] == "get"]
    assert get and get[0]["args"] == ["get", DOC]
    assert get[0]["cwd"] != get[0]["env"]["HOME"]  # a private download directory
    fake.members("u.content", "u.pdf")
    assert fake.delivery().has_ink(DOC) is False


def test_has_ink_is_false_without_downloading_when_rmapi_says_it_does_not_exist(
    fake: FakeRmapi,
) -> None:
    assert fake.delivery().has_ink("/TBR/TBR Meetings/absent") is False
    assert fake.verbs() == ["stat"]


def test_has_ink_failures_raise_rather_than_answer_no(fake: FakeRmapi) -> None:
    fake.document(DOC)
    fake.answer("get", code=1, stderr="dial tcp: i/o timeout")
    with pytest.raises(NotebookDeliveryError) as raised:
        fake.delivery().has_ink(DOC)
    assert raised.value.code == "unreachable"
    fake.answer("get", no_file=True)
    with pytest.raises(NotebookDeliveryError) as raised:
        fake.delivery().has_ink(DOC)
    assert raised.value.code == "ink_unknown"
