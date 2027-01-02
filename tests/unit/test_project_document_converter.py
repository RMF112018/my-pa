"""WP-PDI-25 cycle 2: the conversion service, its wire, and its refusal to run near a network.

Everything is synthetic: no LibreOffice, Java or container is needed. The server is
the real one on a real UNIX socket; its converters are small shell scripts.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import resource
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from itertools import pairwise
from pathlib import Path
from typing import Any, cast

import pytest

from my_pa.bootstrap import project_document_converter as commands
from my_pa.domain.project_documents.extraction import (
    ExtractionLimits,
    JobStatus,
    PassAllowance,
)
from my_pa.infrastructure.document_extraction import (
    convert,
    convert_client,
    convert_server,
    descendants,
    encrypted,
    heartbeat,
    launch,
    network,
    tools,
)
from my_pa.infrastructure.document_extraction import tools as tools_module
from my_pa.infrastructure.document_extraction.convert import Conversion, ProtocolError
from my_pa.infrastructure.document_extraction.convert_client import SocketConverter, greeting
from my_pa.infrastructure.document_extraction.convert_server import NetworkPresentError
from my_pa.infrastructure.document_extraction.descendants import Descendants, SurvivorsError
from my_pa.infrastructure.document_extraction.engines import Engines, LibreOffice, MpxjTool
from my_pa.infrastructure.document_extraction.isolated import ChildLimits, IsolatedExtractors
from my_pa.infrastructure.document_extraction.legacy import extract_legacy
from my_pa.infrastructure.document_extraction.scratch import ProtectedScratch
from my_pa.infrastructure.document_extraction.tesseract import TesseractOcr
from my_pa.infrastructure.document_extraction.tools import SubprocessRunner
from tests.unit.pdi_converter_harness import (
    FakeRunner,
    KillsItsClient,
    Service,
    alive,
    office,
    service,
)
from tests.unit.test_project_document_extraction import docx, para

LIMITS = ExtractionLimits()
ZERO = "0" * 32
ONE = "0" * 31 + "1"

# --- no network, or no work ---------------------------------------------------------------

DEV = (
    "Inter-|   Receive                                                |  Transmit\n"
    " face |bytes    packets errs drop fifo frame compressed multicast|bytes packets\n"
)
ROUTE = "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
FIB = """Main:
  +-- 0.0.0.0/0 3 0 5
     +-- 127.0.0.0/8 2 0 2
        |-- 127.0.0.0
           /32 link BROADCAST
           /8 host LOCAL
        |-- 127.0.0.1
           /32 host LOCAL
     |-- 127.255.255.255
        /32 link BROADCAST
"""
ROUTE6 = (
    f"{ZERO} 00 {ZERO} 00 {ZERO} ffffffff 00000001 00000000 00200200       lo\n"
    f"{ONE} 80 {ZERO} 00 {ZERO} 00000000 00000002 00000000 80200001       lo\n"
    f"{ZERO} 00 {ZERO} 00 {ZERO} ffffffff 00000001 00000000 00200200       lo\n"
)


class Namespace:
    """What the kernel shows in a container with no network and the `sit` module loaded."""

    def __init__(self, tmp: Path) -> None:
        self.proc, self.devices = tmp / "net", tmp / "class"
        self.proc.mkdir()
        self.write("route", ROUTE)
        self.write("fib_trie", FIB)
        self.write("if_inet6", f"{ONE} 01 80 10 80       lo\n")
        self.write("ipv6_route", ROUTE6)
        self.names: list[str] = []
        self.interface("lo", "0x9")
        self.interface("sit0", "0x80")
        self.addresses: dict[str, str] = {}
        self.errors = {socket.AF_INET: errno.ENETUNREACH, socket.AF_INET6: errno.ENETUNREACH}
        self.asked: list[tuple[int, str]] = []

    def write(self, name: str, text: str) -> None:
        (self.proc / name).write_text(text)

    def append(self, name: str, text: str) -> None:
        self.write(name, (self.proc / name).read_text() + text)

    def interface(self, name: str, flags: str) -> None:
        if name not in self.names:
            self.names.append(name)
        (self.devices / name).mkdir(parents=True, exist_ok=True)
        (self.devices / name / "flags").write_text(flags + "\n")
        self.write("dev", DEV + "".join(f"{n:>6}: 0 0 0 0\n" for n in self.names))

    def connect(self, family: int, address: str) -> None:
        self.asked.append((family, address))
        if self.errors[family]:
            raise OSError(self.errors[family], "connect")

    def refusal(self) -> str | None:
        return network.refusal(
            self.proc, self.devices, ipv4_address=self.addresses.get, connect=self.connect
        )


@pytest.fixture
def namespace(tmp_path: Path) -> Namespace:
    return Namespace(tmp_path)


def test_a_container_with_only_loopback_and_a_sleeping_fallback_tunnel_may_work(
    namespace: Namespace,
) -> None:
    assert namespace.refusal() is None
    assert namespace.asked == [(socket.AF_INET, "192.0.2.1"), (socket.AF_INET6, "2001:db8::1")]
    # A kernel without IPv6 answers so, but it has no `if_inet6` either: that is a
    # refusal (below). Here only the answer differs.
    namespace.errors[socket.AF_INET6] = errno.EAFNOSUPPORT
    assert namespace.refusal() is None


@pytest.mark.parametrize("answer", [errno.EADDRNOTAVAIL, errno.ENETUNREACH])
def test_the_container_on_bf_nas_may_work(namespace: Namespace, answer: int) -> None:
    # What a `--network none` container of its Docker 24.0.2 shows (kernel 4.4.302+):
    # IPv6 is there and off, so `lo` has no address and no route to `::1`.
    reject = f"{ZERO} 00 {ZERO} 00 {ZERO} ffffffff 00000001 00000001 00200200       lo\n"
    namespace.write("if_inet6", "")
    namespace.write("ipv6_route", reject * 2)
    namespace.write("route", ROUTE)
    namespace.write("dev", DEV + "  sit0: 0 0 0 0\n    lo: 0 0 0 0\n")
    namespace.errors[socket.AF_INET6] = answer
    assert namespace.refusal() is None
    # The same answer for IPv4 proves nothing.
    namespace.errors[socket.AF_INET] = errno.EADDRNOTAVAIL
    assert namespace.refusal() == "network_unreadable"


def test_an_interface_without_an_address_is_told_from_one_that_cannot_be_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fcntl

    def answers(answer: bytes | int) -> str | None:
        def ioctl(_handle: int, request: int, name: bytes) -> bytes:
            assert (request, name[:5]) == (0x8915, b"sit0\0")
            if isinstance(answer, int):
                raise OSError(answer, "ioctl")
            return answer

        monkeypatch.setattr(fcntl, "ioctl", ioctl)
        return network._ipv4_address("sit0")

    assert answers(errno.EADDRNOTAVAIL) is None
    assert answers(b"\0" * 20 + bytes([198, 51, 100, 7]) + b"\0" * 232) == "198.51.100.7"
    for error in (errno.ENODEV, errno.EPERM):
        with pytest.raises(OSError, match="ioctl"):
            answers(error)


ETH0 = "FE800000000000000242ACFFFE110002"


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda n: n.interface("eth0", "0x1003"), "network_interface"),
        (lambda n: n.interface("eth0", "0x1002"), "network_interface"),  # down, still not ours
        # The list is closed and exact: no other tunnel, and no prefix of a listed one.
        (lambda n: n.interface("sit1", "0x80"), "network_interface"),
        (lambda n: n.interface("sit00", "0x80"), "network_interface"),
        (lambda n: n.interface("tun0", "0x80"), "network_interface"),
        (lambda n: n.interface("sit0", "0x81"), "network_interface_up"),
        (lambda n: n.addresses.update(sit0="198.51.100.7"), "network_address"),
        (
            lambda n: n.append("route", "sit0\t00000000\t00000000\t0001\t0\t0\t0\t00000000\n"),
            "network_route",
        ),
        # A route or address in any table, though the main one is empty.
        (
            lambda n: n.append("fib_trie", "Id 9:\n  |-- 0.0.0.0\n     /0 universe UNICAST\n"),
            "network_route",
        ),
        (
            lambda n: n.append("fib_trie", "     |-- 172.17.0.2\n        /32 host LOCAL\n"),
            "network_route",
        ),
        (lambda n: n.append("if_inet6", f"{ETH0} 05 40 20 80     sit0\n"), "network_address"),
        (lambda n: n.append("if_inet6", f"{ETH0} 01 80 00 80       lo\n"), "network_address"),
        # Loopback's address and its route, but on another device.
        (lambda n: n.append("if_inet6", f"{ONE} 05 80 10 80     sit0\n"), "network_address"),
        (
            lambda n: n.append(
                "ipv6_route",
                f"{ONE} 80 {ZERO} 00 {ZERO} 00000000 00000002 00000000 80200001     sit0\n",
            ),
            "network_route",
        ),
        (
            lambda n: n.append(
                "ipv6_route",
                f"{ZERO} 00 {ZERO} 00 {ETH0} 00000400 00000000 00000000 00000003     sit0\n",
            ),
            "network_route",
        ),
        # A default route on `lo` that does not reject, and another address' local route.
        (
            lambda n: n.append(
                "ipv6_route",
                f"{ZERO} 00 {ZERO} 00 {ZERO} 00000400 00000000 00000000 00200001       lo\n",
            ),
            "network_route",
        ),
        (
            lambda n: n.append(
                "ipv6_route",
                f"{ETH0} 80 {ZERO} 00 {ZERO} 00000000 00000001 00000000 80200001       lo\n",
            ),
            "network_route",
        ),
        (lambda n: n.errors.update({socket.AF_INET: 0}), "network_reachable"),
        (lambda n: n.errors.update({socket.AF_INET6: 0}), "network_reachable"),
        # Any other failure proves nothing.
        (lambda n: n.errors.update({socket.AF_INET: errno.EPERM}), "network_unreadable"),
        (lambda n: n.errors.update({socket.AF_INET6: errno.EPERM}), "network_unreadable"),
        (lambda n: n.errors.update({socket.AF_INET: errno.EADDRNOTAVAIL}), "network_unreadable"),
        *[
            (lambda n, name=name: (n.proc / name).unlink(), "network_unreadable")
            for name in ("dev", "route", "fib_trie", "if_inet6", "ipv6_route")
        ],
        *[
            (lambda n, name=name: n.write(name, "gibberish\n"), "network_unreadable")
            for name in ("dev", "route", "fib_trie", "if_inet6", "ipv6_route")
        ],
        (lambda n: n.write("dev", DEV + "  sit0: 0 0 0\n"), "network_unreadable"),
        (lambda n: (n.devices / "sit0" / "flags").unlink(), "network_unreadable"),
        (lambda n: n.interface("sit0", "down"), "network_unreadable"),
    ],
)
def test_anything_else_in_the_namespace_is_a_refusal(
    namespace: Namespace, change: Callable[[Namespace], object], reason: str
) -> None:
    change(namespace)
    assert namespace.refusal() == reason


def test_this_machine_is_refused_by_the_real_check() -> None:
    # Wherever the tests run it is no container without a network.
    assert network.refusal() is not None


def test_the_service_does_not_start_near_a_network() -> None:
    running = Service(refusal=lambda: "network_interface")
    try:
        with pytest.raises(NetworkPresentError):
            running.server.serve(lambda: False)
        assert not running.path.exists() and not running.work.exists()
        assert running.lines == [{"event": "pdi_converter.refused", "reason": "network_interface"}]
    finally:
        shutil.rmtree(running.directory)


def test_a_network_that_appears_later_stops_the_next_job(tmp_path: Path) -> None:
    reasons: list[str | None] = [None]
    ran = tmp_path / "ran"
    with service(_script(tmp_path, f"touch {ran}"), refusal=lambda: reasons[-1]) as running:
        reasons.append("network_interface_up")
        started = time.monotonic()
        assert _convert(running, tmp_path) is Conversion.UNAVAILABLE
        assert time.monotonic() - started < 5  # a refusal is no `busy`: not asked again
        assert greeting(str(running.path)) == (convert.REFUSED, {"libreoffice": "libreoffice"})
        # A client that asks all the same is not served.
        link = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        link.settimeout(10)
        link.connect(str(running.path))
        assert _frame(link)[0] == convert.HELLO
        with contextlib.suppress(BrokenPipeError):
            link.sendall(convert.encode(convert.REQUEST, "doc-docx"))
        assert _closed(link)
    assert not ran.exists()


def test_the_commands_say_whether_the_container_is_fit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert commands.main(["health", "--socket", str(tmp_path / "none")]) == 1
    with Service() as running:
        assert commands.main(["health", "--socket", str(running.path)]) == 0
        running.server._refusal = lambda: "network_interface"
        assert commands.main(["health", "--socket", str(running.path)]) == 1
    monkeypatch.setattr(network, "refusal", lambda: None)
    monkeypatch.setattr(network, "interfaces", lambda: ["lo", "sit0"])
    capsys.readouterr()
    assert commands.main(["check"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "event": "pdi_converter.check",
        "interfaces": ["lo", "sit0"],
        "refusal": None,
    }
    monkeypatch.setattr(network, "refusal", lambda: "network_route")
    assert commands.main(["check"]) == 1
    served = ["serve", "--socket", str(tmp_path / "s"), "--work", str(tmp_path / "w")]
    monkeypatch.setattr(commands.signal, "signal", lambda *_a: None)
    monkeypatch.setattr(
        convert_server.ConverterServer.__init__,
        "__kwdefaults__",
        {
            **convert_server.ConverterServer.__init__.__kwdefaults__,
            "refusal": lambda: "network_route",
        },
    )
    assert commands.main(served) == 3


# --- the wire -----------------------------------------------------------------------------


def test_a_frame_is_checked_before_a_byte_of_it_is_read() -> None:
    good = convert.header(convert.INPUT, 10)
    assert convert.parse_header(good, convert.INPUT, 10) == 10
    for data, kind, most in (
        (good, convert.INPUT, 9),
        (good, convert.OUTPUT, 10),
        (b"XXXX" + good[4:], convert.INPUT, 10),
        (good[:-1], convert.INPUT, 10),
    ):
        with pytest.raises(ProtocolError):
            convert.parse_header(data, kind, most)


@pytest.mark.parametrize(
    "data",
    [
        b"not json",
        b"[]",
        b'{"state": "open", "versions": {}}',
        b'{"state": "ready"}',
        b'{"state": "ready", "versions": {"mpxj": 4}}',
        b'{"state": "ready", "versions": {"mpxj": "a\\nb"}}',
        json.dumps({"state": "ready", "versions": {"mpxj": "x" * 161}}).encode(),
    ],
)
def test_a_greeting_outside_the_protocol_is_refused(data: bytes) -> None:
    with pytest.raises(ProtocolError):
        convert.decode_hello(data)
    good = convert.encode_hello("ready", {"mpxj": "1", "other": "\n"})[convert.HEADER :]
    assert convert.decode_hello(good) == ("ready", {"mpxj": "1"})


# --- the service --------------------------------------------------------------------------


def _script(tmp: Path, body: str) -> Path:
    path = tmp / "soffice"
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)
    return path


#: Finds `--outdir`'s value, as LibreOffice would, and puts a file there.
GIVES = 'while [ "$1" != "--outdir" ]; do shift; done; cp {source} "$2/document.docx"; exit 0'


def _convert(running: Service, tmp: Path, *, seconds: float = 20.0) -> Conversion:
    target = tmp / "target"
    target.touch()
    return running.client.convert("doc-docx", b"synthetic", target, seconds=seconds)


def _raw(running: Service) -> socket.socket:
    link = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    link.settimeout(10)
    link.connect(str(running.path))
    kind, hello = _frame(link)
    assert kind == convert.HELLO and convert.decode_hello(hello)[0] == convert.READY
    return link


def _exactly(link: socket.socket, size: int) -> bytes:
    data = b""
    while len(data) < size:
        more = link.recv(size - len(data))
        assert more, "closed"
        data += more
    return data


def _frame(link: socket.socket) -> tuple[int, bytes]:
    _magic, kind, size = convert._FRAME.unpack(_exactly(link, convert.HEADER))
    return kind, _exactly(link, size)


def _closed(link: socket.socket) -> bool:
    try:
        return link.recv(1) == b""
    except ConnectionResetError:
        return True


def _until(condition: Callable[[], object]) -> None:
    for _ in range(500):
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError("it never came")


def test_a_document_goes_in_and_its_copy_comes_back(tmp_path: Path) -> None:
    made = tmp_path / "made.docx"
    made.write_bytes(docx(para("converted by the service")) + b"\0" * 700_000)
    seen = tmp_path / "seen"
    body = f'for last; do :; done; cp "$last" {seen}; ls -ld "$PWD" "$last" > {seen}.ls\n'
    source = tmp_path / "secret name.doc"
    source.write_bytes(os.urandom(600_000))
    target = tmp_path / "target"
    target.touch()
    script = _script(tmp_path, body + GIVES.format(source=made))
    with service(script) as running:
        outcome = running.client.convert("doc-docx", source, target, seconds=20.0)
        assert outcome is Conversion.CONVERTED
        assert running.client.versions() == {"libreoffice": "libreoffice"}
        assert stat.S_IMODE(running.path.stat().st_mode) == 0o600
        assert list(running.work.iterdir()) == []  # before the next job, not only at the end
    assert target.read_bytes() == made.read_bytes()
    assert seen.read_bytes() == source.read_bytes()
    listing = Path(f"{seen}.ls").read_text().splitlines()
    assert listing[0].startswith("drwx------") and listing[1].startswith("-rw-------")
    assert "secret" not in listing[1]
    (line,) = [line for line in running.lines if line["event"] == "pdi_converter.job"]
    assert (line["operation"], line["outcome"]) == ("doc-docx", "converted")
    assert set(line) == {"event", "operation", "outcome", "seconds"}


def test_the_service_is_sent_decrypted_bytes_and_never_a_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[bytes] = []
    real = convert_server.ConverterServer._some

    def spy(self: Any, *args: Any) -> bytes:  # noqa: ANN401
        sent.append(real(self, *args))
        return sent[-1]

    monkeypatch.setattr(convert_server.ConverterServer, "_some", spy)
    monkeypatch.setattr(encrypted, "decrypt_legacy", lambda *_a: b"the plain bytes")
    made = tmp_path / "made.docx"
    made.write_bytes(docx(para("was locked")))
    path = tmp_path / "locked.doc"
    path.write_bytes(b"the encrypted bytes")
    scratch = ProtectedScratch(tmp_path / "s")
    with service(_script(tmp_path, GIVES.format(source=made))) as running:
        result = extract_legacy(
            path, "doc", LIMITS, running.client, scratch, 20.0, None, lambda: ("pass-word",)
        )
    assert result.status is JobStatus.STAGED
    assert all(unit.method.endswith("_decrypted") for unit in result.units)
    wire = b"".join(sent)
    assert wire.endswith(b"the plain bytes")
    assert b"pass-word" not in wire and b"encrypted" not in wire and b"locked" not in wire


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("exit 1", Conversion.FAILED),
        ("exit 0", Conversion.FAILED),
        ("exit 97", "unavailable"),
        # It wrote a file, and then said it had failed.
        (
            'while [ "$1" != "--outdir" ]; do shift; done; echo half > "$2/document.docx"; exit 1',
            Conversion.FAILED,
        ),
    ],
)
def test_a_converter_that_gives_nothing_is_told_apart(
    tmp_path: Path, body: str, expected: str
) -> None:
    with service(_script(tmp_path, body)) as running:
        assert _convert(running, tmp_path) == expected
        assert (
            running.client.convert("mpp-json", b"x", tmp_path / "t", seconds=5.0) == "unavailable"
        )


def test_an_unknown_operation_runs_nothing(tmp_path: Path) -> None:
    ran = tmp_path / "ran"
    with service(_script(tmp_path, f"touch {ran}")) as running:
        for name in ("doc-pdf", "/bin/sh", "DOC-DOCX"):
            link = _raw(running)
            link.sendall(convert.encode(convert.REQUEST, name))
            assert _frame(link) == (convert.RESULT, b"unknown_operation")
            assert _closed(link)
        target = tmp_path / "t"
        target.touch()
        assert running.client.convert("doc-pdf", b"x", target, seconds=5) == "unavailable"
        assert _convert(running, tmp_path) is Conversion.FAILED  # and it still serves
    assert ran.exists()
    assert running.outcomes() == ["protocol"] * 4 + ["failed"]


def test_an_oversized_document_is_refused_before_it_is_read(tmp_path: Path) -> None:
    with service(_script(tmp_path, "exit 1"), max_input=8) as running:
        link = _raw(running)
        link.sendall(convert.encode(convert.REQUEST, "doc-docx"))
        link.sendall(convert.header(convert.INPUT, 2**62))
        assert _frame(link) == (convert.RESULT, b"too_large")
        assert _closed(link)
        assert _convert(running, tmp_path) is Conversion.TOO_LARGE  # nine bytes
        assert list(running.work.iterdir()) == []


def test_an_oversized_copy_is_not_given_back(tmp_path: Path) -> None:
    made = tmp_path / "made"
    made.write_bytes(b"x" * 100)
    script = _script(tmp_path, GIVES.format(source=made))
    with service(script, max_output=99) as running:
        assert _convert(running, tmp_path) is Conversion.TOO_LARGE
    with service(script, max_output=100) as running:
        assert _convert(running, tmp_path) is Conversion.CONVERTED


def test_a_full_work_area_is_a_resource_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(*_args: object) -> None:
        raise OSError(errno.ENOSPC, "write")

    monkeypatch.setattr(convert_server.ConverterServer, "_store", full)
    with service(_script(tmp_path, "exit 1")) as running:
        result = extract_legacy(
            _doc(tmp_path), "doc", LIMITS, running.client, ProtectedScratch(tmp_path / "s"), 5.0
        )
    assert (result.status, result.reason) == (JobStatus.DEFERRED, "resource_limit")


def test_a_fault_that_is_not_a_full_disk_is_an_error_not_an_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def denied(*_args: object) -> None:
        raise OSError(errno.EACCES, "open")

    monkeypatch.setattr(convert_server.ConverterServer, "_store", denied)
    target = tmp_path / "target"
    target.touch()
    with service(_script(tmp_path, "exit 1")) as running:
        found = running.client.convert("doc-docx", b"x", target, seconds=30.0)
        _until(lambda: running.outcomes())
        assert running.outcomes() == ["error"]
    assert found is Conversion.UNAVAILABLE


@pytest.mark.parametrize("from_file", [False, True])
def test_a_job_ended_while_the_document_is_still_sent_is_told_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, from_file: bool
) -> None:
    def full(*_args: object) -> None:
        raise OSError(errno.ENOSPC, "write")

    monkeypatch.setattr(convert_server.ConverterServer, "_store", full)
    data = b"\0" * 20_000_000  # more than any socket buffer: the sending always fails
    source, target = tmp_path / "big", tmp_path / "target"
    source.write_bytes(data)
    target.touch()
    with service(_script(tmp_path, "exit 1")) as running:
        found = running.client.convert(
            "doc-docx", source if from_file else data, target, seconds=30.0
        )
    assert found is Conversion.TOO_LARGE


def test_a_document_that_became_shorter_is_not_waited_for(tmp_path: Path) -> None:
    source, target = tmp_path / "short", tmp_path / "target"
    source.write_bytes(b"x")
    target.touch()

    class Longer(type(source)):  # type: ignore[misc]
        def stat(self, **_options: Any) -> Any:  # noqa: ANN401
            return os.stat_result((0o600, 0, 0, 1, 0, 0, 100, 0, 0, 0))

    with service(_script(tmp_path, "exit 1")) as running:
        started = time.monotonic()
        found = running.client.convert("doc-docx", Longer(source), target, seconds=30.0)
        assert found is Conversion.UNAVAILABLE and time.monotonic() - started < 10


@pytest.mark.parametrize(
    "data",
    [
        b"GET / HTTP/1.1\r\nHost: synthetic\r\n\r\n",
        convert.header(convert.REQUEST, 33),
        convert.header(convert.INPUT, 3) + b"abc",
        convert.header(convert.REQUEST, 2) + b"\xff\xfe",
        convert.encode(convert.REQUEST, "doc-docx") + b"garbage in the way",
    ],
)
def test_garbage_ends_the_connection_and_runs_nothing(tmp_path: Path, data: bytes) -> None:
    ran = tmp_path / "ran"
    with service(_script(tmp_path, f"touch {ran}")) as running:
        link = _raw(running)
        link.sendall(data)
        assert _closed(link)
        assert not ran.exists()
        assert list(running.work.iterdir()) == []
        assert greeting(str(running.path)) is not None


def test_a_document_cut_short_runs_nothing(tmp_path: Path) -> None:
    ran = tmp_path / "ran"
    with service(_script(tmp_path, f"touch {ran}")) as running:
        link = _raw(running)
        link.sendall(convert.encode(convert.REQUEST, "doc-docx"))
        link.sendall(convert.header(convert.INPUT, 100))
        assert _frame(link) == (convert.RESULT, b"accepted")
        link.sendall(b"x" * 99)
        _until(lambda: list(running.work.iterdir()))
        link.close()
        _until(lambda: running.outcomes() == ["abandoned"])
        assert list(running.work.iterdir()) == []
    assert not ran.exists()


def test_a_client_that_stalls_does_not_hold_the_service(tmp_path: Path) -> None:
    with service(_script(tmp_path, "exit 1"), transfer_seconds=0.5) as running:
        link = _raw(running)
        link.sendall(convert.encode(convert.REQUEST, "doc-docx"))
        assert _closed(link)
        assert _convert(running, tmp_path) is Conversion.FAILED


def test_a_greeted_client_that_asks_nothing_is_let_go_long_before_a_transfer_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(convert_server, "REQUEST_SECONDS", 0.3)
    with service(_script(tmp_path, "exit 1"), transfer_seconds=60.0) as running:
        started = time.monotonic()
        assert _closed(_raw(running))
        assert time.monotonic() - started < 8


def test_a_document_that_stops_coming_ends_the_job(tmp_path: Path) -> None:
    ran = tmp_path / "ran"
    with service(_script(tmp_path, f"touch {ran}"), transfer_seconds=0.5) as running:
        link = _raw(running)
        link.sendall(convert.encode(convert.REQUEST, "doc-docx"))
        link.sendall(convert.header(convert.INPUT, 100))
        assert _frame(link) == (convert.RESULT, b"accepted")
        link.sendall(b"x")
        assert _closed(link)
        assert running.outcomes() == ["abandoned"]
    assert not ran.exists()


def test_a_client_that_stops_reading_its_copy_does_not_hold_the_service(tmp_path: Path) -> None:
    made = tmp_path / "made"
    made.write_bytes(b"\0" * 20_000_000)  # more than any socket buffer
    script = _script(tmp_path, GIVES.format(source=made))
    with service(script, transfer_seconds=1.0) as running:
        link = _raw(running)
        link.sendall(convert.encode(convert.REQUEST, "doc-docx"))
        link.sendall(convert.header(convert.INPUT, 1))
        assert _frame(link) == (convert.RESULT, b"accepted")
        link.sendall(b"x")
        assert _frame(link) == (convert.RESULT, b"converted")
        _until(lambda: running.outcomes())
        assert running.outcomes() == ["abandoned"]
        assert list(running.work.iterdir()) == []
        link.close()


def test_a_copy_that_is_no_package_is_tried_again_never_final(tmp_path: Path) -> None:
    made = tmp_path / "made"
    made.write_bytes(b"not a package")
    with service(_script(tmp_path, GIVES.format(source=made))) as running:
        result = extract_legacy(
            _doc(tmp_path), "doc", LIMITS, running.client, ProtectedScratch(tmp_path / "s"), 5.0
        )
    assert (result.status, result.reason) == (JobStatus.DEFERRED, "conversion_failed")


def _held(running: Service, tmp: Path) -> tuple[socket.socket, list[int]]:
    """A job whose converter has started a helper and stays; both process ids."""
    link = _raw(running)
    link.sendall(convert.encode(convert.REQUEST, "doc-docx"))
    link.sendall(convert.header(convert.INPUT, 1))
    assert _frame(link) == (convert.RESULT, b"accepted")
    link.sendall(b"x")
    pids = tmp / "pids"
    _until(lambda: pids.exists() and len(pids.read_text().split()) == 2)
    return link, [int(pid) for pid in pids.read_text().split()]


def _staying(tmp: Path) -> Path:
    return _script(tmp, f"sleep 60 & echo $! $$ > {tmp / 'pids'}; wait")


@pytest.mark.parametrize("ending", ["close", "speak", "deadline"])
def test_a_converter_ends_with_its_client_or_its_time(tmp_path: Path, ending: str) -> None:
    options = {"job_seconds": 1.5} if ending == "deadline" else {}
    with service(_staying(tmp_path), **options) as running:
        link, pids = _held(running, tmp_path)
        assert all(alive(pid) for pid in pids)
        started = time.monotonic()
        if ending == "close":
            link.close()
        elif ending == "speak":
            link.sendall(b"!")
        else:
            assert _frame(link) == (convert.RESULT, b"timeout")
        _until(lambda: running.outcomes())
        assert time.monotonic() - started < 5
        expected = {"close": "abandoned", "speak": "protocol", "deadline": "timeout"}
        assert running.outcomes() == [expected[ending]]
        assert not [pid for pid in pids if alive(pid)]
        assert list(running.work.iterdir()) == []


def test_another_client_is_told_the_service_is_busy_and_gets_its_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with service(_staying(tmp_path)) as running:
        link, pids = _held(running, tmp_path)
        assert greeting(str(running.path)) == (convert.BUSY, {"libreoffice": "libreoffice"})
        assert commands.main(["health", "--socket", str(running.path)]) == 0
        monkeypatch.setattr(convert_client, "HELLO_SECONDS", 1.0)
        assert _convert(running, tmp_path) is Conversion.UNAVAILABLE
        assert all(alive(pid) for pid in pids)  # the job goes on
        monkeypatch.setattr(convert_client, "HELLO_SECONDS", 10.0)
        _script(tmp_path, "exit 1")
        threading.Timer(1.0, link.close).start()  # its client goes while another waits
        assert _convert(running, tmp_path) is Conversion.FAILED
        assert greeting(str(running.path)) == (convert.READY, {"libreoffice": "libreoffice"})


def test_a_greeting_alone_never_turns_a_client_away(tmp_path: Path) -> None:
    with service(_script(tmp_path, "exit 1")) as running:
        probe = _raw(running)  # a health check that has not closed yet
        threading.Timer(0.5, probe.close).start()
        link = _raw(running)
        link.sendall(convert.encode(convert.REQUEST, "nothing"))
        assert _frame(link)[0] == convert.RESULT
    assert running.outcomes() == ["protocol"]


def test_what_a_crash_left_is_removed_and_nothing_else_is_taken_over(tmp_path: Path) -> None:
    running = service(_script(tmp_path, "exit 1"))
    (running.work / "job-left").mkdir(parents=True)
    (running.work / "job-left" / "document.doc").write_bytes(b"left")
    stale = socket.socket(socket.AF_UNIX)
    stale.bind(str(running.path))
    stale.close()
    with running:
        assert list(running.work.iterdir()) == []
        assert _convert(running, tmp_path) is Conversion.FAILED
    other = service(_script(tmp_path, "exit 1"))
    try:
        other.path.write_text("not a socket")
        with pytest.raises(ValueError, match="socket_path_taken"):
            other.server.serve(lambda: False)
        assert other.path.read_text() == "not a socket"
    finally:
        shutil.rmtree(other.directory)


def test_an_error_inside_a_job_ends_that_job_only(tmp_path: Path) -> None:
    class Fails(Engines):
        def run(self, *_args: Any) -> Any:  # noqa: ANN401
            raise RuntimeError("synthetic secret text")

    engines = Fails(MpxjTool(None, None), LibreOffice(None))
    with Service(engines) as running:
        for _ in range(2):
            assert _convert(running, tmp_path) is Conversion.UNAVAILABLE
        assert running.outcomes() == ["error", "error"]
        assert "secret" not in json.dumps(running.lines)
        assert list(running.work.iterdir()) == []


# --- the client ---------------------------------------------------------------------------


def _doc(tmp: Path) -> Path:
    path = tmp / "a.doc"
    path.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1x")
    return path


class Liar:
    """A service that says what the test gives it, after a well-formed request or none."""

    def __init__(self, *says: bytes, hello: bytes | None = None) -> None:
        self.running = Service()
        self.path = self.running.path
        self.says = says
        self.hello = convert.encode_hello("ready", {}) if hello is None else hello

    def __enter__(self) -> Liar:
        self.listener = socket.socket(socket.AF_UNIX)
        self.listener.bind(str(self.path))
        self.listener.listen()
        threading.Thread(target=self._serve, daemon=True).start()
        return self

    def _serve(self) -> None:
        link, _ = self.listener.accept()
        with link:
            link.sendall(self.hello)
            try:
                for data in self.says:
                    link.recv(65536)
                    link.sendall(data)
            except OSError:
                return

    def __exit__(self, *_exc: object) -> None:
        self.listener.close()
        shutil.rmtree(self.running.directory)


ACCEPTS = convert.encode(convert.RESULT, "accepted")
CONVERTED = convert.encode(convert.RESULT, "converted")


@pytest.mark.parametrize(
    "liar",
    [
        lambda: Liar(hello=b"HTTP/1.1 200 OK\r\n\r\n"),
        lambda: Liar(hello=convert.header(convert.HELLO, 1025) + b" " * 1025),
        lambda: Liar(hello=convert.encode_hello("busy", {})),
        lambda: Liar(hello=convert.encode_hello("refused", {})),
        lambda: Liar(hello=b""),
        lambda: Liar(convert.encode(convert.RESULT, "converted")),  # before it has the bytes
        lambda: Liar(convert.encode(convert.RESULT, "whatever")),
        lambda: Liar(ACCEPTS),  # then it is gone: a restart
        lambda: Liar(ACCEPTS, convert.encode(convert.RESULT, "accepted")),
        lambda: Liar(ACCEPTS, CONVERTED + convert.header(convert.OUTPUT, 2**40)),
        lambda: Liar(ACCEPTS, CONVERTED + convert.header(convert.OUTPUT, 10) + b"short"),
    ],
)
def test_a_service_that_is_not_one_leaves_the_document_waiting(
    tmp_path: Path, liar: Callable[[], Liar]
) -> None:
    with liar() as lies:
        result = extract_legacy(
            _doc(tmp_path),
            "doc",
            LIMITS,
            SocketConverter(str(lies.path)),
            ProtectedScratch(tmp_path / "s"),
            5.0,
        )
    assert (result.status, result.reason, result.retry) == (
        JobStatus.DEFERRED,
        "converter_unavailable",
        True,
    )


def test_a_copy_over_the_clients_own_bound_is_not_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(convert, "MAX_OUTPUT_BYTES", 9)
    target = tmp_path / "t"
    target.touch()
    for size, expected in ((10, Conversion.UNAVAILABLE), (9, Conversion.CONVERTED)):
        copy = CONVERTED + convert.header(convert.OUTPUT, size) + b"x" * size
        with Liar(ACCEPTS, copy) as lies:
            client = SocketConverter(str(lies.path))
            assert client.convert("doc-docx", b"d", target, seconds=5.0) is expected
        assert target.stat().st_size == (9 if expected is Conversion.CONVERTED else 0)


def test_a_conversion_past_the_childs_time_is_stopped_and_beaten_until_then(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    beats: list[float] = []
    monkeypatch.setattr(heartbeat, "beat", lambda: beats.append(time.monotonic()))
    with service(_staying(tmp_path)) as running:
        started = time.monotonic()
        result = extract_legacy(
            _doc(tmp_path), "doc", LIMITS, running.client, ProtectedScratch(tmp_path / "s"), 3.0
        )
        assert 2.5 < time.monotonic() - started < 6
        assert (result.status, result.reason) == (JobStatus.DEFERRED, "extraction_timeout")
        waits = [later - sooner for sooner, later in pairwise(beats)]
        assert max(waits) < 1.5 and len(beats) > 4
        _until(lambda: running.outcomes() == ["abandoned"])
        pids = [int(pid) for pid in (tmp_path / "pids").read_text().split()]
        assert not [pid for pid in pids if alive(pid)]


# --- the worker's own child ---------------------------------------------------------------


def _isolated(tmp: Path, path: Path | None, **options: Any) -> IsolatedExtractors:  # noqa: ANN401
    scratch = ProtectedScratch(tmp / "iso")
    scratch.prepare()
    return IsolatedExtractors(
        **{
            "ocr": TesseractOcr("tesseract-absent-in-this-test"),
            "tesseract": "tesseract",
            "ocr_timeout_seconds": 1.0,
            "scratch": scratch,
            "child": ChildLimits(seconds=30.0),
            "converter_socket": None if path is None else str(path),
            **options,
        }
    )


def test_no_converter_survives_a_hard_kill_of_its_client(tmp_path: Path) -> None:
    pids = tmp_path / "pids"
    with Service(KillsItsClient(pids)) as running:
        started = time.monotonic()
        result = _isolated(tmp_path, running.path).extract(
            _doc(tmp_path), "doc", LIMITS, PassAllowance(1, 1)
        )
        assert result.status is JobStatus.DEFERRED
        _until(lambda: running.outcomes() == ["abandoned"])
        assert time.monotonic() - started < 20
        found = [int(pid) for pid in pids.read_text().split()]
        assert len(found) == 2 and not [pid for pid in found if alive(pid)]
        assert list(running.work.iterdir()) == []


def test_the_child_converts_through_the_service_and_records_its_versions(tmp_path: Path) -> None:
    made = tmp_path / "made.docx"
    made.write_bytes(docx(para("through both processes")))
    with service(_script(tmp_path, GIVES.format(source=made))) as running:
        extractors = _isolated(tmp_path, running.path)
        assert extractors.engine_version("doc") == "libreoffice"
        assert extractors.engine_version("mpp") is None
        result = extractors.extract(_doc(tmp_path), "doc", LIMITS, PassAllowance(1, 1))
    assert result.status is JobStatus.STAGED
    assert "through both processes" in result.units[0].text


def test_without_the_service_nothing_is_converted_here(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran = tmp_path / "ran"
    _script(tmp_path, f"touch {ran}")
    (tmp_path / "java").symlink_to(tmp_path / "soffice")
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    taken = tmp_path / "file"
    taken.write_text("not a socket")
    for path in (None, tmp_path / "absent.sock", taken):
        extractors = _isolated(tmp_path, path)
        for kind in ("doc", "xls", "ppt", "mpp"):
            result = extractors.extract(_doc(tmp_path), kind, LIMITS, PassAllowance(1, 1))
            assert (result.status, result.reason) == (JobStatus.DEFERRED, "converter_unavailable")
            assert extractors.engine_version(kind) is None
    assert not ran.exists()


def test_the_worker_and_its_child_never_load_what_runs_a_converter() -> None:
    code = (
        "import sys\n"
        "import my_pa.bootstrap.project_document_extraction\n"
        "from my_pa.infrastructure.document_extraction import child, extractors, isolated\n"
        "from my_pa.infrastructure.document_extraction import convert_client\n"
        "print([n for n in sys.modules if n.rpartition('.')[2] in "
        "('engines', 'tools', 'launch', 'convert_server') and 'document_extraction' in n])"
    )
    root = Path(__file__).resolve().parents[2]
    done = subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, "-c", code],
        env={**os.environ, "PYTHONPATH": str(root / "src")},
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout.strip() == "[]"


def test_an_engine_the_child_started_does_not_outlive_it(tmp_path: Path) -> None:
    from PIL import Image

    pid = tmp_path / "engine"
    engine = tmp_path / "tesseract"
    engine.write_text(
        "#!/bin/sh\n"
        'case "$*" in *--version*) echo "tesseract 5.3.0"; exit 0;; '
        "*--list-langs*) echo eng; exit 0;; esac\n"
        f"echo $$ > {pid}; kill -9 $PPID; sleep 60\n"
    )
    engine.chmod(0o755)
    source = tmp_path / "a.png"
    Image.new("L", (200, 100), 255).save(source)
    extractors = _isolated(tmp_path, None, ocr=TesseractOcr(str(engine)), tesseract=str(engine))
    result = extractors.extract(source, "image", LIMITS, PassAllowance(1, 1))
    assert result.status is not JobStatus.STAGED
    assert not alive(int(pid.read_text()))


# --- nothing outlives a job ----------------------------------------------------------------


def test_what_is_below_a_process_is_read_from_proc(tmp_path: Path) -> None:
    for pid, name, parent in (
        (10, "service", 1),
        (11, "soffice (x) S 99 9", 10),  # a name chosen to look like the fields after it
        (12, "helper", 11),
        (13, "another tree", 1),
        (14, "reparented", 10),
    ):
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / "stat").write_text(f"{pid} ({name}) S {parent} 7 7 0 -1\n")
    (tmp_path / "15").mkdir()  # it ended before it was read
    (tmp_path / "meminfo").write_text("not a process")
    found = descendants.parents(tmp_path)
    assert found == {10: 1, 11: 10, 12: 11, 13: 1, 14: 10}
    assert sorted(descendants.below(found, 10)) == [11, 12, 14]
    assert descendants.below(found, 12) == []


def test_every_round_kills_and_reaps_until_nothing_is_left(monkeypatch: pytest.MonkeyPatch) -> None:
    rounds = [{7: 5, 8: 7, 9: 1}, {8: 5, 10: 5}, {9: 1}]
    killed: list[tuple[int, int]] = []
    waited: list[tuple[int, int]] = []

    def kill(pid: int, number: int) -> None:
        killed.append((pid, number))
        if pid == 7:
            raise ProcessLookupError  # gone meanwhile: the others are killed all the same

    def waitpid(pid: int, options: int) -> tuple[int, int]:
        waited.append((pid, options))
        if len(waited) % 2:
            return 7, 0
        raise ChildProcessError

    monkeypatch.setattr(descendants.os, "getpid", lambda: 5)
    monkeypatch.setattr(descendants.os, "kill", kill)
    monkeypatch.setattr(descendants.os, "waitpid", waitpid)
    monkeypatch.setattr(descendants, "parents", lambda: rounds.pop(0))
    Descendants().end()
    assert killed == [(pid, signal.SIGKILL) for pid in (7, 8, 8, 10)]
    assert waited == [(-1, os.WNOHANG)] * 4
    monkeypatch.setattr(descendants, "parents", lambda: {7: 5})
    with pytest.raises(SurvivorsError):
        Descendants().end(0.05)


def test_a_killed_group_is_reaped_so_the_next_job_need_not_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Linux: a group of zombies still answers a signal, and a subreaper is their parent.
    zombies, signals = [9, 8], []

    class Process:
        pid = 5

        def wait(self) -> int:
            return 0

    def killpg(group: int, _number: int) -> None:
        signals.append(group)
        if not zombies:
            raise ProcessLookupError

    def waitpid(pid: int, options: int) -> tuple[int, int]:
        assert (pid, options) == (-5, os.WNOHANG)  # nothing but this group
        if not zombies:
            raise ChildProcessError
        return zombies.pop(), 0

    monkeypatch.setattr(tools.os, "killpg", killpg)
    monkeypatch.setattr(tools.os, "waitpid", waitpid)
    tools._kill_group(cast("subprocess.Popen[bytes]", Process()))
    assert signals == [5, 5]


def test_a_service_that_cannot_adopt_does_not_start(monkeypatch: pytest.MonkeyPatch) -> None:
    import ctypes

    calls: list[tuple[int, ...]] = []
    result = 0

    class Libc:
        def prctl(self, *args: int) -> int:
            calls.append(args)
            return result

    monkeypatch.setattr(ctypes, "CDLL", lambda *_a, **_k: Libc())
    monkeypatch.setattr(descendants.sys, "platform", "linux")
    Descendants().adopt()
    assert calls == [(36, 1, 0, 0, 0)]
    result = -1
    running = Service(descendants=Descendants())
    try:
        with pytest.raises(OSError, match="prctl"):
            running.server.serve(lambda: False)
        assert not running.path.exists()
        monkeypatch.setattr(descendants.sys, "platform", "darwin")
        with pytest.raises(OSError, match="subreaper"):
            Descendants().adopt()
    finally:
        shutil.rmtree(running.directory)


class Swept(Descendants):
    """Records each sweep, and whether the converter was already gone."""

    def __init__(self, tmp: Path, *, fails: bool = False) -> None:
        self.adopted, self.sweeps, self.fails = False, 0, fails
        self.pids = tmp / "pids"

    def adopt(self) -> None:
        self.adopted = True

    def end(self, seconds: float = 1.0) -> None:
        self.sweeps += 1
        if self.pids.exists():
            assert not [pid for pid in self.pids.read_text().split() if alive(int(pid))]
        if self.fails:
            raise SurvivorsError


@pytest.mark.parametrize("ending", ["exit 0", "exit 1", "close", "deadline"])
def test_every_job_is_swept_however_it_ends(tmp_path: Path, ending: str) -> None:
    swept = Swept(tmp_path)
    script = _script(tmp_path, ending) if ending.startswith("exit") else _staying(tmp_path)
    seconds = 1.0 if ending == "deadline" else 60.0
    with service(script, descendants=swept, job_seconds=seconds) as running:
        assert swept.adopted and swept.sweeps == 0
        if ending == "close":
            _held(running, tmp_path)[0].close()
        else:
            _convert(running, tmp_path)
        _until(lambda: running.outcomes())
        assert swept.sweeps == 1
        # A sweep that found the converter still there would have ended the job so.
        assert running.outcomes() != ["error"]


def test_a_service_that_could_not_end_everything_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    running = service(_script(tmp_path, "exit 0"), descendants=Swept(tmp_path, fails=True))
    stopped: list[BaseException] = []

    def serve() -> None:
        try:
            running.server.serve()
        except SurvivorsError as error:
            stopped.append(error)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        _until(running.path.exists)
        assert _convert(running, tmp_path) is Conversion.UNAVAILABLE  # no answer it could trust
        thread.join(10)
        assert not thread.is_alive() and stopped
        assert not running.path.exists() and list(running.work.iterdir()) == []
        assert running.outcomes() == ["survivors"]
    finally:
        shutil.rmtree(running.directory)

    given: list[Any] = []

    class Stops:
        def __init__(self, *_args: object, **options: object) -> None:
            given.append(options["descendants"])

        def serve(self) -> None:
            raise SurvivorsError

    monkeypatch.setattr(commands, "ConverterServer", Stops)
    monkeypatch.setattr(commands.signal, "signal", lambda *_a: None)
    assert commands.main(["serve"]) == 4
    assert type(given[0]) is Descendants


#: Run in a process of its own (it ends every child it has): programs that leave the
#: converter's group, session and parent, one of them always moving on.
ESCAPES = """
import os, sys, time
from pathlib import Path
from my_pa.infrastructure.document_extraction.descendants import (
    Descendants, SurvivorsError, below, parents)
from my_pa.infrastructure.document_extraction.tools import SubprocessRunner

home = Path(sys.argv[1])
START = "import os, time\\nif os.fork():\\n time.sleep(0.5); os._exit(0)\\n"
STAY = "open('pids', 'a').write(f'{os.getpid()}\\\\n'); time.sleep(300)\\n"
HOP = "for _ in range(400):\\n if os.fork(): os._exit(0)\\n time.sleep(0.003)\\n"
FAN = "for _ in range(6):\\n os.fork()\\n"
ways = {
    "own session": START + "os.setsid()\\n" + STAY,
    "own group": START + "os.setpgid(0, 0)\\n" + STAY,
    "daemon": START + "os.setsid()\\nif os.fork(): os._exit(0)\\n" + STAY,
    "moving on": START + "os.setsid()\\n" + HOP + STAY,
    "sixty-four": START + "os.setsid()\\n" + FAN + STAY,
}
mine = Descendants()
mine.adopt()
for way, code in ways.items():
    argv = [sys.executable, "-c", code]
    SubprocessRunner()(argv, seconds=20, home=home)
    left = below(parents(), os.getpid())
    assert left, f"{way}: it did not escape the group, so this proves nothing"
    mine.end()
    assert not below(parents(), os.getpid()), way
    assert SubprocessRunner(sweep=mine.end)(argv, seconds=20, home=home) == 0
    assert not below(parents(), os.getpid()), way
    gone = [pid for pid in (home / "pids").read_text().split() if Path("/proc", pid).exists()]
    assert not gone, (way, gone)
started = time.monotonic()
SubprocessRunner(sweep=mine.end)([sys.executable, "-c", START + STAY], seconds=20, home=home)
assert time.monotonic() - started < 3, "a helper in the group held the service"
SubprocessRunner()([sys.executable, "-c", ways["own session"]], seconds=20, home=home)
try:
    mine.end(0)
except SurvivorsError:
    mine.end()
else:
    raise AssertionError("a survivor was not told")
print("all ended:", ", ".join(ways))
"""


@pytest.mark.skipif(sys.platform != "linux", reason="a child subreaper is Linux's")
def test_what_leaves_the_converters_group_is_ended_with_the_job(tmp_path: Path) -> None:
    done = subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, "-c", ESCAPES, str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith("all ended: own session")


# --- starting a converter -----------------------------------------------------------------


def test_a_converter_starts_under_its_limits_in_a_group_of_its_own(tmp_path: Path) -> None:
    out = tmp_path / "out"
    code = (
        "import json, os, resource as r, sys; json.dump([os.getpgrp() == os.getpid(), "
        "r.getrlimit(r.RLIMIT_CORE), r.getrlimit(r.RLIMIT_CPU), r.getrlimit(r.RLIMIT_FSIZE), "
        "r.getrlimit(r.RLIMIT_AS)], open(sys.argv[1], 'w'))"
    )
    run = SubprocessRunner()
    assert run([sys.executable, "-c", code, str(out)], seconds=20.0, home=tmp_path) == 0
    alone, core, cpu, size, memory = json.loads(out.read_text())
    assert alone and core == [0, 0] and cpu == [25, 25]
    assert size == [tools_module.FILE_BYTES] * 2
    if sys.platform == "linux":
        assert memory == [tools_module.MEMORY_BYTES] * 2


def test_a_converter_that_cannot_be_limited_or_tied_is_not_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran: list[str] = []
    tied: list[int] = []
    monkeypatch.setattr(os, "execvpe", lambda name, _argv, _env: ran.append(name))
    monkeypatch.setattr(resource, "setrlimit", lambda *_a: None)
    monkeypatch.setattr(launch, "_tie_to_parent", tied.append)
    monkeypatch.setattr(sys, "platform", "linux")
    command = ["42", "1", "1", "1", "converter"]
    launch.main(command)
    assert (ran, tied) == (["converter"], [42])

    def refuse(*_args: object) -> None:
        raise OSError(errno.EPERM, "refused")

    monkeypatch.setattr(launch, "_tie_to_parent", refuse)
    assert launch.main(command) == launch.NOT_STARTED
    monkeypatch.setattr(launch, "_tie_to_parent", tied.append)
    monkeypatch.setattr(resource, "setrlimit", refuse)
    assert launch.main(command) == launch.NOT_STARTED
    assert ran == ["converter"]


def test_a_converter_whose_service_is_gone_is_not_started(monkeypatch: pytest.MonkeyPatch) -> None:
    import ctypes

    calls: list[tuple[int, ...]] = []

    class Libc:
        def prctl(self, *args: int) -> int:
            calls.append(args)
            return 0

    monkeypatch.setattr(ctypes, "CDLL", lambda *_a, **_k: Libc())
    with pytest.raises(ProcessLookupError):
        launch._tie_to_parent(os.getppid() + 1)
    assert calls == [(1, int(signal.SIGKILL), 0, 0, 0)]


def test_engines_take_no_name_from_the_document(tmp_path: Path) -> None:
    runner = FakeRunner(None, 1)
    source = tmp_path / "--headless; rm.doc"
    source.write_bytes(b"x")
    office("/bin/sh", runner).convert("doc-docx", source, tmp_path / "t", seconds=1.0)
    # The temporary directory itself can contain "rm". Only its path may vary.
    [(argv, _, home)] = runner.calls
    assert argv == [
        "/bin/sh",
        "--headless",
        "--invisible",
        "--nologo",
        "--norestore",
        "--nodefault",
        "--nolockcheck",
        "--nofirststartwizard",
        f"-env:UserInstallation={(home / 'profile').as_uri()}",
        "--convert-to",
        "docx:MS Word 2007 XML",
        "--outdir",
        str(home / "out"),
        str(home / "document.doc"),
    ]
