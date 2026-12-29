"""MPI-DDEP D2: wake a prep worker with one small email.

The only thing sent is a fixed subject and a random word. No Meeting, person, time
or count is in the message, and the word grants nothing: it lets the dispatcher
tell a genuine wake from any other mail. A lost, late or repeated message is
harmless, because the offer stands in the ledger and is claimed there once.

Nothing composes this yet. It needs an account that is not the mailbox it writes
to: a message a mailbox sent to itself did not start the worker (D1, 12/26/26).
"""

from __future__ import annotations

import re
import smtplib
import ssl
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from pathlib import Path
from typing import Final

from my_pa.domain.meeting.prep_dispatch import WakeNotSentError

__all__ = ["WAKE_SUBJECT", "SmtpWakeEmitter", "WakeMailAccount"]

WAKE_SUBJECT: Final = "MYPA-PREP-WAKE"
_ADDRESS: Final = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+")
_NONCE: Final = re.compile(r"[A-Za-z0-9_-]{16,128}")
_MAX_PASSWORD_BYTES: Final = 1024


def _mailbox(address: str) -> str:
    """The mailbox an address delivers to, so that an alias does not pass as another."""
    local, _, domain = address.lower().partition("@")
    local = local.partition("+")[0]
    if domain in ("gmail.com", "googlemail.com"):
        return f"{local.replace('.', '')}@gmail.com"
    return f"{local}@{domain}"


@dataclass(frozen=True, slots=True)
class WakeMailAccount:
    """Where to send from and to. The password is a file, read for each message."""

    host: str
    sender: str
    recipient: str
    username: str
    password_file: Path
    port: int = 587
    timeout_seconds: float = 10.0

    def __post_init__(self) -> None:
        if not all(_ADDRESS.fullmatch(a) for a in (self.sender, self.recipient)):
            raise ValueError("the wake mail needs one plain address on each side")
        if _mailbox(self.sender) == _mailbox(self.recipient):
            raise ValueError("a mailbox that writes to itself does not wake the worker")
        if not self.host.strip() or not self.username.strip():
            raise ValueError("the wake mail needs a host and a user name")
        if not 0 < self.timeout_seconds <= 30:
            raise ValueError("the wake mail runs inside a tick: at most 30 seconds per step")


@dataclass(frozen=True, slots=True)
class SmtpWakeEmitter:
    """`WakeEmitter` over mail submission. The password is sent only inside verified TLS."""

    account: WakeMailAccount
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    tls: Callable[[], ssl.SSLContext] = field(default=ssl.create_default_context)

    def emit(self, nonce: str) -> None:
        if not _NONCE.fullmatch(nonce):
            raise WakeNotSentError("nonce_refused")
        message = self._message(nonce)
        password = self._password()
        account = self.account
        try:
            # The fixed local name keeps the name of this machine out of the message.
            client = smtplib.SMTP(
                account.host,
                account.port,
                local_hostname="localhost",
                timeout=account.timeout_seconds,
            )
        except (OSError, smtplib.SMTPException):
            raise WakeNotSentError("server_unreachable") from None
        try:
            self._send(client, message, password)
        finally:
            # Not `quit`: its answer could turn an accepted message into a failure.
            client.close()

    def _send(self, client: smtplib.SMTP, message: EmailMessage, password: str) -> None:
        try:
            client.starttls(context=self.tls())
        except (OSError, smtplib.SMTPException):
            raise WakeNotSentError("no_verified_tls") from None
        try:
            client.login(self.account.username, password)
        except smtplib.SMTPAuthenticationError:
            raise WakeNotSentError("login_refused") from None
        except (OSError, smtplib.SMTPException, UnicodeError):
            raise WakeNotSentError("login_failed") from None
        try:
            client.send_message(message, self.account.sender, [self.account.recipient])
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError):
            raise WakeNotSentError("message_refused") from None
        except (OSError, smtplib.SMTPException):
            # It may have gone out. A second one would do no harm.
            raise WakeNotSentError("send_unconfirmed") from None

    def _message(self, nonce: str) -> EmailMessage:
        message = EmailMessage()
        message["From"] = self.account.sender
        message["To"] = self.account.recipient
        message["Subject"] = WAKE_SUBJECT
        message["Date"] = format_datetime(self.clock())
        message["Message-ID"] = make_msgid(domain=self.account.sender.partition("@")[2])
        message.set_content(f"wake={nonce}\n")
        return message

    def _password(self) -> str:
        path = self.account.password_file
        try:
            status = path.lstat()
            if not stat.S_ISREG(status.st_mode) or status.st_mode & 0o077:
                raise WakeNotSentError("password_file_not_private")
            if not 0 < status.st_size <= _MAX_PASSWORD_BYTES:
                raise WakeNotSentError("password_file_unusable")
            password = path.read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            raise WakeNotSentError("password_file_unusable") from None
        if not password:
            raise WakeNotSentError("password_file_unusable")
        return password
