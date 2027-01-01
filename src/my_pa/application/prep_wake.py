"""MPI-DDEP D2: wakes are sent beside the plane, so that no mail server holds up a step.

The steps of the plane take turns in one thread. The dispatcher therefore only lays a wake
here, after its offer is stored, and one thread of this process sends it. Nothing is lost that
matters: a wake that a crash or a failure takes away was only a hint. Its offer lapses, and the
next one is woken again, up to the policy's limit. A wake that certainly did not go out is
told to the dispatcher (`unsent`), which does not count it.
"""

from __future__ import annotations

import queue
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Mapping
from datetime import timedelta
from typing import Final, Protocol

from my_pa.domain.meeting.prep_dispatch import WakeNotSentError

__all__ = ["WakeDesk"]

_MOST_WAITING: Final = 32


class _Sender(Protocol):
    def emit(self, nonce: str, *subject: str) -> None: ...


class WakeDesk:
    """`WakeEmitter` that never waits. `ttl`: how long an offer stands, and so its wake."""

    def __init__(
        self,
        sender: _Sender,
        ttl: timedelta,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        most: int = _MOST_WAITING,
    ) -> None:
        self._sender, self._ttl, self._monotonic = sender, ttl.total_seconds(), monotonic
        self._waiting: queue.Queue[tuple[str, tuple[str, ...], float]] = queue.Queue(most)
        self._lock = threading.Lock()
        self._outcomes: Counter[str] = Counter()
        self._unsent: deque[tuple[str, str]] = deque(maxlen=most)
        self._thread: threading.Thread | None = None

    def emit(self, nonce: str, *subject: str) -> None:
        """`subject`: whom the wake is for, where one sender wakes several."""
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                # A daemon: a wake that is on its way never keeps the process from ending.
                thread = threading.Thread(target=self._work, name="prep-wake", daemon=True)
                try:
                    thread.start()
                except RuntimeError:
                    raise WakeNotSentError("no_thread") from None  # the next wake tries again
                self._thread = thread
        try:
            self._waiting.put_nowait((nonce, subject, self._monotonic()))
        except queue.Full:
            raise WakeNotSentError("too_many_waiting") from None

    def outcomes(self) -> Mapping[str, int]:
        """What became of the wakes since the last call: `sent`, or why not. Closed words."""
        with self._lock:
            found, self._outcomes = self._outcomes, Counter()
        return dict(sorted(found.items()))

    def unsent(self) -> Mapping[str, str]:
        """The wakes that certainly did not go out since the last call, and why."""
        with self._lock:
            found = dict(self._unsent)
            self._unsent.clear()
        return found

    def finish(self) -> None:
        """Wait until nothing is waiting any more. The plane never calls it."""
        self._waiting.join()

    def _work(self) -> None:
        while True:
            nonce, subject, since = self._waiting.get()
            outcome, maybe_sent = self._send(nonce, subject, since)
            with self._lock:
                self._outcomes[outcome] += 1
                if not maybe_sent:
                    self._unsent.append((nonce, outcome))
            self._waiting.task_done()

    def _send(self, nonce: str, subject: tuple[str, ...], since: float) -> tuple[str, bool]:
        """What became of it, and whether it went out or may have."""
        if self._monotonic() - since >= self._ttl:
            return "too_late", False  # its offer has lapsed, and the next one has a wake of its own
        try:
            self._sender.emit(nonce, *subject)
        except WakeNotSentError as error:
            return error.reason, error.maybe_sent
        except Exception:
            return "failed", True  # nobody knows how far it came
        return "sent", True
