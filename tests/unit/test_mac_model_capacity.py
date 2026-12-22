"""The Mac model capacity endpoint (`ops/launchd/mac-model-capacity/`): hardening."""

from __future__ import annotations

import importlib.util
import json
import threading
from http.client import HTTPConnection
from http.server import HTTPServer
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "ops"
    / "launchd"
    / "mac-model-capacity"
    / "mac_model_capacity.py"
)


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("mac_model_capacity", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


capacity = _module()


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        # After a reboot: no swap file exists, nothing has been swapped out.
        ("total = 0.00M  used = 0.00M  free = 0.00M  (encrypted)", capacity.NO_SWAP_FILE_MB),
        ("total = 4096.00M  used = 3198.06M  free = 897.94M  (encrypted)", 897),
        ("total = 2048.00M  used = 1900.00M  free = 148.00M  (encrypted)", 148),
        ("garbled", 0),
    ],
)
def test_swap_free_reads_no_swap_file_as_unconstrained(usage: str, expected: int) -> None:
    assert capacity.parse_swap_free_mb(usage) == expected


def test_no_swap_file_passes_and_low_swap_still_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    facts = {
        "pressure_level": lambda: 1,
        "available_mb": lambda: 8192,
        "load1": lambda: 1.0,
        "model_slots_held": lambda: 0,
    }
    for name, value in facts.items():
        monkeypatch.setattr(capacity, name, value)
    monkeypatch.setattr(capacity, "swap_free_mb", lambda: capacity.NO_SWAP_FILE_MB)
    assert capacity.decide(3072)["ok"] is True
    monkeypatch.setattr(capacity, "swap_free_mb", lambda: 100)
    decision = capacity.decide(3072)
    assert decision["ok"] is False and decision["reasons"] == ["low_swap"]


def _get(port: int) -> tuple[int, bytes]:
    connection = HTTPConnection("127.0.0.1", port, timeout=5)
    connection.request("GET", "/capacity")
    response = connection.getresponse()
    return response.status, response.read()


@pytest.mark.parametrize(
    ("allowed", "status"),
    [(frozenset(), 200), (frozenset({"127.0.0.1"}), 200), (frozenset({"100.64.0.1"}), 403)],
)
def test_the_allowlist_refuses_other_clients(
    monkeypatch: pytest.MonkeyPatch, allowed: frozenset[str], status: int
) -> None:
    monkeypatch.setattr(capacity, "decide", lambda _min: {"ok": True, "reasons": []})
    server = HTTPServer(("127.0.0.1", 0), capacity.handler(3072, allowed))
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    try:
        got, body = _get(server.server_address[1])
    finally:
        thread.join(timeout=5)
        server.server_close()
    assert got == status
    if status == 200:
        assert json.loads(body) == {"ok": True, "reasons": []}


def test_the_server_is_single_threaded() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    assert "ThreadingHTTPServer" not in source
    assert "HTTPServer(" in source
