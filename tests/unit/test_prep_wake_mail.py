"""MPI-DDEP D2: the wake email, against a fake mail server on this machine only.

The server speaks real SMTP over real TLS with a certificate made for the test, so
the order "TLS, then password, then message" is observed and not assumed. All
addresses are under `.example`; no name is resolved and nothing leaves the host.
"""

from __future__ import annotations

import base64
import os
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from email import message_from_string
from ipaddress import ip_address
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from my_pa.application.prep_dispatch import AlertCode
from my_pa.domain.meeting.prep_dispatch import WakeNotSentError
from my_pa.domain.meeting.research_exchange import SUBJECTS
from my_pa.infrastructure.prep_wake_mail import WAKE_SUBJECT, SmtpWakeEmitter, WakeMailAccount
from tests.unit.test_prep_dispatch import MINUTE, MONDAY_8, World, codes, meeting

NONCE = "synthetic-nonce-0001"
PASSWORD = "synthetic-word"  # noqa: S105 - synthetic
NOW = datetime(2027, 1, 11, 9, tzinfo=UTC)


@dataclass
class FakeMailServer:
    """One conversation per connection. `fault` names the step that goes wrong."""

    certificate: Path
    fault: str = ""
    ways: str = "PLAIN"
    #: `(inside TLS, line)` for everything the client said.
    said: list[tuple[bool, str]] = field(default_factory=list)
    mailbox: list[str] = field(default_factory=list)
    port: int = 0

    def start(self) -> None:
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with suppress(OSError):
            self._listener.shutdown(socket.SHUT_RDWR)
        self._listener.close()
        self._thread.join(timeout=5)

    def _serve(self) -> None:
        while True:
            try:
                connection, _ = self._listener.accept()
            except OSError:
                return
            connection.settimeout(5)
            with suppress(OSError, ssl.SSLError):
                self._talk(connection)
            connection.close()

    def _talk(self, connection: socket.socket) -> None:
        inside = False
        stream = connection.makefile("rwb")

        def answer(text: str) -> None:
            stream.write(text.encode() + b"\r\n")
            stream.flush()

        if self.fault == "mute":
            stream.readline()  # says nothing and waits, until the client gives up
            return
        answer("220 fake")
        while raw := stream.readline():
            line = raw.decode().rstrip("\r\n")
            self.said.append((inside, line))
            verb = line.split(" ")[0].upper()
            if verb == "EHLO":
                offers = f"AUTH {self.ways}" if inside or self.fault == "no_tls" else "STARTTLS"
                answer(f"250-fake\r\n250 {offers}")
            elif verb == "STARTTLS":
                answer("220 go")
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.load_cert_chain(self.certificate)
                connection = context.wrap_socket(connection, server_side=True)
                stream, inside = connection.makefile("rwb"), True
            elif verb == "AUTH":
                if line.upper() == "AUTH LOGIN" or line.upper().startswith("AUTH LOGIN "):
                    answer("334 UGFzc3dvcmQ6")
                    self.said.append((inside, stream.readline().decode().strip()))
                answers = {"login": "535 no", "busy": "454 later"}
                answer(answers.get(self.fault, "235 yes"))
            elif verb == "RCPT":
                answer("550 no" if self.fault == "recipient" else "250 ok")
            elif verb == "DATA":
                answer("354 go")
                body = []
                while (part := stream.readline().decode()) not in (".\r\n", ""):
                    body.append(part)
                if self.fault == "silent":
                    return
                self.mailbox.append("".join(body))
                answer("250 kept")
            else:
                answer("250 ok")


@pytest.fixture(scope="module")
def certificate(tmp_path_factory: pytest.TempPathFactory) -> Path:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "synthetic")])
    now = datetime.now(UTC)
    made = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), critical=False
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    path = tmp_path_factory.mktemp("tls") / "both.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + made.public_bytes(serialization.Encoding.PEM)
    )
    return path


@pytest.fixture
def server(certificate: Path) -> Iterator[FakeMailServer]:
    fake = FakeMailServer(certificate)
    fake.start()
    yield fake
    fake.stop()


@pytest.fixture
def emitter(server: FakeMailServer, tmp_path: Path) -> SmtpWakeEmitter:
    secret = tmp_path / "password"
    secret.write_text(f"{PASSWORD}\n")
    secret.chmod(0o600)
    account = WakeMailAccount(
        host="127.0.0.1",
        port=server.port,
        sender="wake@sender.example",
        recipient="worker@mailbox.example",
        username="wake-user",
        password_file=secret,
        timeout_seconds=3,
    )
    return SmtpWakeEmitter(account, lambda: NOW, trusting(server.certificate))


def trusting(certificate: Path) -> Callable[[], ssl.SSLContext]:
    return lambda: ssl.create_default_context(cafile=str(certificate))


def refused(emitter: SmtpWakeEmitter, nonce: str = NONCE) -> str:
    with pytest.raises(WakeNotSentError) as caught:
        emitter.emit(nonce)
    shown = f"{caught.value!r} {caught.value.__cause__!r}"
    assert PASSWORD not in shown
    assert "example" not in shown
    return caught.value.reason


def test_one_wake_is_one_message_with_nothing_but_the_word(
    server: FakeMailServer, emitter: SmtpWakeEmitter
) -> None:
    emitter.emit(NONCE)
    (text,) = server.mailbox
    message = message_from_string(text)
    assert message.get_payload().strip() == f"wake={NONCE}"
    assert dict(message.items()) == {
        "From": "wake@sender.example",
        "To": "worker@mailbox.example",
        "Subject": WAKE_SUBJECT,
        "Date": "Mon, 11 Jan 2027 09:00:00 +0000",
        "Message-ID": message["Message-ID"],
        "Content-Type": 'text/plain; charset="utf-8"',
        "Content-Transfer-Encoding": "7bit",
        "MIME-Version": "1.0",
    }
    assert message["Message-ID"].endswith("@sender.example>")
    everything = text + "".join(line for _, line in server.said)
    assert socket.gethostname() not in everything


def test_each_role_is_woken_by_its_own_subject_and_by_nothing_else(
    server: FakeMailServer, emitter: SmtpWakeEmitter
) -> None:
    for subject in SUBJECTS.values():
        emitter.emit(NONCE, subject)
    found = [message_from_string(text) for text in server.mailbox]
    assert [one["Subject"] for one in found] == list(SUBJECTS.values())
    assert {one.get_payload().strip() for one in found} == {f"wake={NONCE}"}


@pytest.mark.parametrize(
    "subject", ["Gate B opens", "MYPA-X\r\nBcc: x@y.example", "MYPA-", "mypa-research", "MYPA-1"]
)
def test_a_subject_that_says_anything_is_not_sent(
    subject: str, server: FakeMailServer, emitter: SmtpWakeEmitter
) -> None:
    with pytest.raises(WakeNotSentError, match="subject_refused") as caught:
        emitter.emit(NONCE, subject)
    assert not caught.value.maybe_sent
    assert server.said == [] and server.mailbox == []


def test_the_password_and_the_message_go_only_inside_tls(
    server: FakeMailServer, emitter: SmtpWakeEmitter
) -> None:
    emitter.emit(NONCE)
    outside = [line for inside, line in server.said if not inside]
    assert [line.split(" ")[0].upper() for line in outside] == ["EHLO", "STARTTLS"]
    (auth,) = [line for inside, line in server.said if line.upper().startswith("AUTH")]
    assert base64.b64decode(auth.split(" ")[-1]).decode().split("\0")[1:] == ["wake-user", PASSWORD]


@pytest.mark.parametrize("case", ["no_tls", "unknown_certificate", "wrong_name"])
def test_without_verified_tls_nothing_is_said(
    case: str, server: FakeMailServer, emitter: SmtpWakeEmitter
) -> None:
    if case == "no_tls":
        server.fault = "no_tls"
    elif case == "unknown_certificate":
        emitter = SmtpWakeEmitter(emitter.account, lambda: NOW)
    else:
        emitter = replace(emitter, account=replace(emitter.account, host="localhost"))
    assert refused(emitter) == "no_verified_tls"
    assert not any("AUTH" in line.upper().split(" ")[:1] for _, line in server.said)
    assert server.mailbox == []


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("login", "login_refused"),
        ("recipient", "message_refused"),
        ("silent", "send_unconfirmed"),
    ],
)
def test_each_refusal_has_a_fixed_word(
    fault: str, reason: str, server: FakeMailServer, emitter: SmtpWakeEmitter
) -> None:
    server.fault = fault
    assert refused(emitter) == reason
    assert server.mailbox == []


def logins(server: FakeMailServer) -> int:
    return sum(line.upper().startswith("AUTH") for _, line in server.said)


def test_a_refused_password_is_tried_once_until_its_file_is_another(
    server: FakeMailServer, emitter: SmtpWakeEmitter
) -> None:
    server.fault, server.ways = "login", "LOGIN PLAIN CRAM-MD5"
    assert [refused(emitter) for _ in range(3)] == ["login_refused", "login_paused", "login_paused"]
    assert logins(server) == 1  # one way of logging in, once
    server.fault = ""
    emitter.account.password_file.write_text("synthetic-second")
    emitter.emit(NONCE)
    assert (logins(server), len(server.mailbox)) == (2, 1)


def test_a_login_that_is_only_put_off_is_tried_again(
    server: FakeMailServer, emitter: SmtpWakeEmitter
) -> None:
    server.fault = "busy"
    assert [refused(emitter), refused(emitter)] == ["login_failed", "login_failed"]
    server.fault = ""
    emitter.emit(NONCE)
    assert len(server.mailbox) == 1


@pytest.mark.parametrize(("ways", "sent"), [("LOGIN", True), ("XOAUTH2", False)])
def test_the_login_takes_what_the_server_offers(
    ways: str, sent: bool, server: FakeMailServer, emitter: SmtpWakeEmitter
) -> None:
    server.ways = ways
    if sent:
        emitter.emit(NONCE)
    else:
        assert refused(emitter) == "login_failed"
    assert (len(server.mailbox), logins(server)) == (int(sent), int(sent))


def test_only_a_message_that_may_have_gone_out_is_called_so(
    server: FakeMailServer, emitter: SmtpWakeEmitter
) -> None:
    for fault, maybe in (("silent", True), ("recipient", False)):
        server.fault = fault
        with pytest.raises(WakeNotSentError) as caught:
            emitter.emit(NONCE)
        assert caught.value.maybe_sent is maybe


def test_a_server_that_says_nothing_is_given_up(
    server: FakeMailServer, emitter: SmtpWakeEmitter
) -> None:
    server.fault = "mute"
    emitter = replace(emitter, account=replace(emitter.account, timeout_seconds=0.3))
    began = time.monotonic()
    assert refused(emitter) == "server_unreachable"
    assert time.monotonic() - began < 3  # the fake server itself hangs up only after 5


def test_a_password_file_of_another_user_is_refused(
    server: FakeMailServer, emitter: SmtpWakeEmitter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    assert refused(emitter) == "password_file_of_another_user"
    assert server.said == []


def test_a_server_that_is_not_there(server: FakeMailServer, emitter: SmtpWakeEmitter) -> None:
    server.stop()
    assert refused(emitter) == "server_unreachable"


@pytest.mark.parametrize("nonce", ["", "short", "x" * 129, "synthetic nonce 0001", "a" * 20 + "\n"])
def test_only_a_random_word_can_be_sent(
    nonce: str, server: FakeMailServer, emitter: SmtpWakeEmitter
) -> None:
    assert refused(emitter, nonce) == "nonce_refused"
    assert server.said == []


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("missing", "password_file_unusable"),
        ("empty", "password_file_unusable"),
        ("blank", "password_file_unusable"),
        ("long", "password_file_unusable"),
        ("shared", "password_file_not_private"),
        ("link", "password_file_not_private"),
    ],
)
def test_the_password_file_must_be_private_and_whole(
    case: str, reason: str, server: FakeMailServer, emitter: SmtpWakeEmitter
) -> None:
    path = emitter.account.password_file
    if case == "missing":
        path.unlink()
    elif case == "shared":
        path.chmod(0o640)
    elif case == "link":
        path.rename(path.with_name("real"))
        path.symlink_to(path.with_name("real"))
    else:
        path.write_text({"empty": "", "blank": " \n", "long": "x" * 1025}[case])
    assert refused(emitter) == reason
    assert server.said == []


def test_a_changed_password_is_used_without_a_restart(
    server: FakeMailServer, emitter: SmtpWakeEmitter
) -> None:
    emitter.account.password_file.write_text("synthetic-second")
    emitter.emit(NONCE)
    (auth,) = [line for _, line in server.said if line.upper().startswith("AUTH")]
    assert base64.b64decode(auth.split(" ")[-1]).endswith(b"synthetic-second")


@pytest.mark.parametrize(
    ("sender", "recipient"),
    [
        ("worker@mailbox.example", "Worker@Mailbox.example"),
        ("worker+wake@mailbox.example", "worker@mailbox.example"),
        ("a.b.c@gmail.com", "abc+x@googlemail.com"),
        ("one@icloud.com", "one+x@me.com"),
        ("one@mac.com", "one@icloud.com"),
        ("two@a.example, three@a.example", "worker@mailbox.example"),
        ("Name <wake@sender.example>", "worker@mailbox.example"),
        ("wake@sender.example\nBcc: x@y.example", "worker@mailbox.example"),
    ],
)
def test_the_account_must_be_another_single_mailbox(
    sender: str, recipient: str, emitter: SmtpWakeEmitter
) -> None:
    with pytest.raises(ValueError, match="wake"):
        replace(emitter.account, sender=sender, recipient=recipient)


@pytest.mark.parametrize(
    "changes",
    [
        {"host": " "},
        {"host": "mail.example:587"},
        {"host": "mail..example"},
        {"host": "m\u00e4il.example"},
        {"port": 0},
        {"username": ""},
        {"timeout_seconds": 31},
    ],
)
def test_an_unusable_account_is_refused(
    changes: dict[str, object], emitter: SmtpWakeEmitter
) -> None:
    with pytest.raises(ValueError, match="wake mail"):
        replace(emitter.account, **changes)  # type: ignore[arg-type]


def test_from_the_dispatcher_to_the_mailbox_and_back(
    server: FakeMailServer, emitter: SmtpWakeEmitter
) -> None:
    world = World()
    world.token = lambda: f"synthetic-token-{world.ledger.jobs and 1:08d}-{len(server.mailbox)}"  # type: ignore[method-assign]
    world.wakes = emitter  # type: ignore[assignment]
    world.restart()
    world.source.put(meeting(1, title="Secret synthetic subject"))
    report = world.at(MONDAY_8 - 240 * MINUTE)
    assert AlertCode.WAKE_FAILED not in codes(report)
    (text,) = server.mailbox
    assert "ecret" not in text
    assert meeting(1).meeting_id not in text
    word = message_from_string(text).get_payload().strip().removeprefix("wake=")
    sender = emitter.account.sender
    assert world.service.accept_wake(word, sender, trusted_sender=sender)
    assert not world.service.accept_wake(word, "other@sender.example", trusted_sender=sender)
    assert world.service.claim_next() is not None
    assert not world.service.accept_wake(word, sender, trusted_sender=sender)


def test_a_mail_failure_leaves_the_offer_and_is_reported(
    server: FakeMailServer, emitter: SmtpWakeEmitter
) -> None:
    server.fault = "login"
    world = World()
    world.token = lambda: "synthetic-token-0001"  # type: ignore[method-assign]
    world.wakes = emitter  # type: ignore[assignment]
    world.restart()
    world.source.put(meeting(1))
    report = world.at(MONDAY_8 - 240 * MINUTE)
    failed = [alert.detail for alert in report.alerts if alert.code is AlertCode.WAKE_FAILED]
    assert failed == ["login_refused"]
    assert world.service.claim_next() is not None
