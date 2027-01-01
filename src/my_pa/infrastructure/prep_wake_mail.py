"""MPI-DDEP D2: wake a prep worker with one small email.

The only thing sent is a fixed subject and a random word. No Meeting, person, time
or count is in the message, and the word grants nothing: it lets the dispatcher
tell a genuine wake from any other mail. A lost, late or repeated message is
harmless, because the offer stands in the ledger and is claimed there once.

`bootstrap.prep_notebooks` composes it, behind `MY_PA_PREP_WAKE_ENABLED`.
It needs an account that is not the mailbox it writes to: a message a mailbox
sent to itself did not start the worker (D1, 12/26/26).
"""

from __future__ import annotations

import os
import re
import smtplib
import ssl
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from typing import Final

from my_pa.domain.meeting.prep_dispatch import WakeNotSentError
from my_pa.domain.meeting.prep_wake_account import WakeMailAccount

__all__ = ["WAKE_SUBJECT", "RefusedLogin", "SmtpWakeEmitter", "WakeMailAccount"]

WAKE_SUBJECT: Final = "MYPA-PREP-WAKE"
_NONCE: Final = re.compile(r"[A-Za-z0-9_-]{16,128}")
#: A subject says which task is meant, and nothing of what it is to do.
_SUBJECT: Final = re.compile(r"MYPA(-[A-Z]{2,20}){1,4}")
_MAX_PASSWORD_BYTES: Final = 1024

type RefusedLogin = list[tuple[int, int, int]]


@dataclass(frozen=True, slots=True)
class SmtpWakeEmitter:
    """`WakeEmitter` over mail submission. The password is sent only inside verified TLS.

    A refused password is not tried again until its file is another one: a mail provider can lock
    an account after some wrong logins.
    """

    account: WakeMailAccount
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    tls: Callable[[], ssl.SSLContext] = field(default=ssl.create_default_context)
    #: Fixed for each kind of work: a task watches for its own and starts on no other.
    subject: str = WAKE_SUBJECT

    #: The password file whose login was refused last; empty after none. Senders that share the
    #: account share this list, so one wrong password is one wrong login and not one for each.
    refused: RefusedLogin = field(default_factory=list, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not _SUBJECT.fullmatch(self.subject):
            raise ValueError("the wake mail needs a fixed subject of capitals and hyphens")

    def emit(self, nonce: str, *subject: str) -> None:
        """`subject`: the one that a role waits for; without it, the sender's own."""
        if not _NONCE.fullmatch(nonce):
            raise WakeNotSentError("nonce_refused")
        said = " ".join(subject) or self.subject
        if not _SUBJECT.fullmatch(said):
            raise WakeNotSentError("subject_refused")
        message = self._message(nonce, said)
        password, which = self._password()
        if which in self.refused:
            raise WakeNotSentError("login_paused")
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
        except WakeNotSentError as error:
            if error.reason == "login_refused":
                self.refused[:] = [which]
            raise
        finally:
            # Not `quit`: its answer could turn an accepted message into a failure.
            client.close()

    def _send(self, client: smtplib.SMTP, message: EmailMessage, password: str) -> None:
        try:
            client.starttls(context=self.tls())
        except (OSError, smtplib.SMTPException):
            raise WakeNotSentError("no_verified_tls") from None
        try:
            self._login(client, password)
        except smtplib.SMTPAuthenticationError as error:
            # 4xx is "not now" and says nothing about the password.
            refused = error.smtp_code >= 500
            raise WakeNotSentError("login_refused" if refused else "login_failed") from None
        except (OSError, smtplib.SMTPException, UnicodeError):
            raise WakeNotSentError("login_failed") from None
        try:
            client.send_message(message, self.account.sender, [self.account.recipient])
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError):
            raise WakeNotSentError("message_refused") from None
        except (OSError, smtplib.SMTPException):
            # It may have gone out. A second one would do no harm.
            raise WakeNotSentError("send_unconfirmed", maybe_sent=True) from None

    def _login(self, client: smtplib.SMTP, password: str) -> None:
        """One way only. `SMTP.login` tries each one offered: two wrong logins for one wake."""
        client.ehlo_or_helo_if_needed()
        offered = client.esmtp_features.get("auth", "").upper().split()
        client.user, client.password = self.account.username, password
        if "PLAIN" in offered:
            client.auth("PLAIN", client.auth_plain)
        elif "LOGIN" in offered:
            client.auth("LOGIN", client.auth_login)
        else:
            raise WakeNotSentError("login_failed")

    def _message(self, nonce: str, subject: str) -> EmailMessage:
        message = EmailMessage()
        message["From"] = self.account.sender
        message["To"] = self.account.recipient
        message["Subject"] = subject
        message["Date"] = format_datetime(self.clock())
        message["Message-ID"] = make_msgid(domain=self.account.sender.partition("@")[2])
        message.set_content(f"wake={nonce}\n")
        return message

    def _password(self) -> tuple[str, tuple[int, int, int]]:
        path = self.account.password_file
        try:
            status = path.lstat()
            if not stat.S_ISREG(status.st_mode) or status.st_mode & 0o077:
                raise WakeNotSentError("password_file_not_private")
            if status.st_uid != os.geteuid():
                # An operator's own login could read a file that the worker cannot.
                raise WakeNotSentError("password_file_of_another_user")
            if not 0 < status.st_size <= _MAX_PASSWORD_BYTES:
                raise WakeNotSentError("password_file_unusable")
            password = path.read_text(encoding="ascii").strip()
        except (OSError, UnicodeError):
            raise WakeNotSentError("password_file_unusable") from None
        if not password:
            raise WakeNotSentError("password_file_unusable")
        return password, (status.st_ino, status.st_mtime_ns, status.st_size)
