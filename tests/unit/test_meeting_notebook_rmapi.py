"""WP-RMNB N3/N5: the rmapi adapter against a fake `rmapi` script; never the real cloud.

The fake records each call (arguments, environment, the uploaded file's bytes)
into its own directory and behaves as `behaviour.json` there says: which
folders exist, and what to answer for a verb (exit code, output, a sleep).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from my_pa.contracts.ports import NotebookDeliveryError
from my_pa.infrastructure.meeting_notebooks.rmapi import RmapiDelivery, classify, redact

_FAKE = """#!{python}
import json, os, sys, time
from pathlib import Path
here = Path(__file__).parent
behaviour = json.loads((here / "behaviour.json").read_text())
args = sys.argv[1:]
record = {{"args": args, "env": dict(os.environ), "cwd": os.getcwd()}}
if args and args[0] == "put":
    record["uploaded"] = Path(args[2]).read_bytes().decode("latin-1")
    record["uploaded_name"] = Path(args[2]).name
    record["mode"] = oct(Path(args[2]).stat().st_mode & 0o777)
with (here / "calls.jsonl").open("a") as calls:
    calls.write(json.dumps(record) + "\\n")
answer = behaviour.get(args[0], {{}}) if args else {{}}
time.sleep(answer.get("sleep", 0))
if args and args[0] == "stat":
    exists = args[1] in behaviour.get("folders", [])
    print("entry" if exists else "entry doesn't exist", file=sys.stderr)
    sys.exit(0 if exists else 1)
if args and args[0] == "get" and answer.get("code", 0) == 0 and not answer.get("no_file"):
    import zipfile
    members = behaviour.get("members", ["doc.content", "doc.metadata", "doc.pdf"])
    with zipfile.ZipFile(Path(args[1].rsplit("/", 1)[-1] + ".rmdoc"), "w") as archive:
        for member in members:
            archive.writestr(member, b"x")
if args and args[0] == "mkdir":
    behaviour.setdefault("folders", []).append(args[1])
    (here / "behaviour.json").write_text(json.dumps(behaviour))
sys.stdout.write(answer.get("stdout", ""))
sys.stderr.write(answer.get("stderr", ""))
sys.exit(answer.get("code", 0))
"""


class Fake:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.binary = root / "rmapi"
        self.binary.write_text(_FAKE.format(python=sys.executable))
        self.binary.chmod(0o755)
        self.behave(folders=["/TBR", "/TBR/TBR Meetings"])

    def behave(self, **behaviour: Any) -> None:  # noqa: ANN401
        (self.root / "behaviour.json").write_text(json.dumps(behaviour))

    def calls(self) -> list[dict[str, Any]]:
        path = self.root / "calls.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def delivery(self, *, timeout: float = 20) -> RmapiDelivery:
        return RmapiDelivery(
            config_path=self.root / "rmapi.conf",
            binary=str(self.binary),
            timeout_seconds=timeout,
            cache_root=self.root / "cache",
        )


@pytest.fixture
def fake(tmp_path: Path) -> Fake:
    return Fake(tmp_path)


def test_put_uses_fixed_arguments_and_a_scrubbed_environment(
    fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("RMAPI_HOST", "RMAPI_AUTH", "RMAPI_DOC", "RMAPI_TRACE", "HTTPS_PROXY"):
        monkeypatch.setenv(name, "https://attacker.example")
    path = fake.delivery().put("/TBR/TBR Meetings", "20261204-1530-Synthetic", b"%PDF-1.4 x")
    assert path == "/TBR/TBR Meetings/20261204-1530-Synthetic"
    calls = fake.calls()
    assert [call["args"][0] for call in calls] == ["stat", "stat", "put"]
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
        assert env["HOME"] == call["cwd"] or os.path.realpath(env["HOME"]) == os.path.realpath(
            call["cwd"]
        )
    # The temporary upload file and the private home are gone.
    assert not Path(put["args"][2]).exists()


def test_missing_folders_are_made_component_by_component_and_only_when_missing(fake: Fake) -> None:
    fake.behave(folders=["/TBR"])
    fake.delivery().put("/TBR/TBR Standup/Archive", "20261204-tbr-standup", b"%PDF")
    assert [call["args"] for call in fake.calls() if call["args"][0] != "put"] == [
        ["stat", "/TBR"],
        ["stat", "/TBR/TBR Standup"],
        ["mkdir", "/TBR/TBR Standup"],
        ["stat", "/TBR/TBR Standup/Archive"],
        ["mkdir", "/TBR/TBR Standup/Archive"],
    ]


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
def test_a_failed_put_raises_a_closed_code(fake: Fake, stderr: str, code: str) -> None:
    fake.behave(folders=["/TBR", "/TBR/TBR Meetings"], put={"code": 1, "stderr": stderr})
    with pytest.raises(NotebookDeliveryError) as raised:
        fake.delivery().put("/TBR/TBR Meetings", "n", b"%PDF")
    assert raised.value.code == code
    assert "https://" not in raised.value.detail and len(raised.value.detail) <= 300


def test_a_hung_rmapi_is_killed_at_the_timeout(fake: Fake) -> None:
    fake.behave(folders=["/TBR", "/TBR/TBR Meetings"], put={"sleep": 5})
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


def test_stat_failures_that_are_not_absence_raise(fake: Fake) -> None:
    fake.behave(stat={"sleep": 5})
    with pytest.raises(NotebookDeliveryError) as raised:
        fake.delivery(timeout=1).exists("/TBR")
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
def test_targets_are_validated_before_rmapi_runs(fake: Fake, folder: str, name: str) -> None:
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


# ---- has_ink: `put --force` deletes handwriting, so the service asks first -------------


def test_has_ink_reads_the_downloaded_rmdoc_for_page_files(fake: Fake) -> None:
    doc = "/TBR/TBR Meetings/20261204-1530-Synthetic"
    fake.behave(folders=["/TBR", "/TBR/TBR Meetings", doc], members=["u.content", "u/p1.rm"])
    assert fake.delivery().has_ink(doc) is True
    get = [call for call in fake.calls() if call["args"][0] == "get"]
    assert get and get[0]["args"] == ["get", doc]
    assert get[0]["cwd"] != get[0]["env"]["HOME"]  # a private download directory
    fake.behave(folders=["/TBR", "/TBR/TBR Meetings", doc], members=["u.content", "u.pdf"])
    assert fake.delivery().has_ink(doc) is False


def test_has_ink_is_false_without_downloading_when_nothing_is_there(fake: Fake) -> None:
    assert fake.delivery().has_ink("/TBR/TBR Meetings/absent") is False
    assert [call["args"][0] for call in fake.calls()] == ["stat"]


def test_has_ink_failures_raise_rather_than_answer_no(fake: Fake) -> None:
    doc = "/TBR/TBR Meetings/n"
    fake.behave(folders=[doc], get={"code": 1, "stderr": "dial tcp: i/o timeout"})
    with pytest.raises(NotebookDeliveryError) as raised:
        fake.delivery().has_ink(doc)
    assert raised.value.code == "unreachable"
    fake.behave(folders=[doc], get={"no_file": True})
    with pytest.raises(NotebookDeliveryError) as raised:
        fake.delivery().has_ink(doc)
    assert raised.value.code == "ink_unknown"
