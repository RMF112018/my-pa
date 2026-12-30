"""MPI-DDEP: how a prep worker keeps, and loses, its claim (the caller's half of `renew`).

`ClaimKeeper` is what a worker holds instead of a bare token. It decides nothing about the
prep. It says one thing: may this worker still work (`may_work`)?

**A worker stops by itself, before its lease is over by the ledger's clock.** That is what
lets the dispatcher give the slot away then. The ledger answers with its own time and the
end of the lease. The keeper counts that span from the moment *before* it asked, on this
machine's monotonic clock, less a margin: so a slow answer shortens its time and a wrong
wall clock changes nothing.

**It checks in every few minutes**, not only when a renewal is due, because that is how it
learns that the Meeting was moved or cancelled. It then says that it has stopped.

**When the ledger does not answer** it asks again after 15, 30, 60, 120 and at most 240
seconds, and works on until its last known lease is over. A renewal whose answer was lost
needs nothing: the next one is told "too early" together with the new end.

**A new process** goes on only with the job id and token it had written down (`resume`).
Without them the claim is nobody's: it expires, and a named release is needed.

**A commit is made once.** An outcome that proves that nothing was sent and may pass is
tried again; any other ends the work. A commit that ends in an error may have been sent:
the keeper then stops, hands nothing back and never tries again.

Nothing starts this. No worker exists that calls it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Protocol

from my_pa.application.prep_dispatch import CommitOutcome, Draft, Renewal, RenewalOutcome
from my_pa.domain.meeting.prep_dispatch import PrepJob

__all__ = ["ClaimKeeper", "Dispatcher", "KeeperPolicy"]

#: The claim stands, renewed or not.
_STANDS: Final = frozenset(
    {
        RenewalOutcome.RENEWED,
        RenewalOutcome.RENEWED_UNREAD,
        RenewalOutcome.TOO_EARLY,
        RenewalOutcome.AT_LIMIT,
        RenewalOutcome.COMMIT_IN_PROGRESS,
    }
)
_DONE: Final = frozenset(
    {CommitOutcome.VERIFIED, CommitOutcome.NO_CHANGE, CommitOutcome.REVIEWED_UNCHANGED}
)
#: Nothing was sent, and the same draft may be right in a minute.
_LATER: Final = frozenset({CommitOutcome.SOURCE_UNAVAILABLE, CommitOutcome.LOCK_BUSY})


class Dispatcher(Protocol):
    """The calls of `PrepDispatch` that a worker may make."""

    def claim_next(self, claim_token: str | None = None) -> PrepJob | None: ...

    def renew(self, job_id: str, claim_token: str) -> Renewal: ...

    def commit(self, job_id: str, claim_token: str, draft: Draft) -> CommitOutcome: ...

    def give_up(self, job_id: str, claim_token: str) -> bool: ...


@dataclass(frozen=True, slots=True)
class KeeperPolicy:
    check_in: timedelta = timedelta(minutes=5)
    first_retry: timedelta = timedelta(seconds=15)
    longest_retry: timedelta = timedelta(seconds=240)
    #: The worker stops this long before its lease is over.
    margin: timedelta = timedelta(seconds=30)

    def __post_init__(self) -> None:
        if not timedelta(0) < self.first_retry <= self.longest_retry <= self.check_in:
            raise ValueError("retries grow from a positive wait to at most one check-in")
        if self.margin <= timedelta(0):
            raise ValueError("a worker stops before its lease is over")


class ClaimKeeper:
    def __init__(
        self,
        dispatcher: Dispatcher,
        job_id: str,
        claim_token: str,
        *,
        monotonic: Callable[[], float],
        policy: KeeperPolicy | None = None,
    ) -> None:
        self.job_id = job_id
        self._token = claim_token
        self._dispatcher, self._monotonic = dispatcher, monotonic
        self._policy = policy or KeeperPolicy()
        #: Until when, on the monotonic clock, this worker may work.
        self._until = float("-inf")
        self._next = float("-inf")
        self._failures = 0
        #: Why the work ended; `None` while it goes on.
        self.stopped: str | None = None
        #: The slot was handed back, or never was this worker's to hand back.
        self.acknowledged = False

    @classmethod
    def claim(
        cls,
        dispatcher: Dispatcher,
        claim_token: str,
        *,
        monotonic: Callable[[], float],
        policy: KeeperPolicy | None = None,
    ) -> tuple[ClaimKeeper, PrepJob] | None:
        """Claim the next offer. Write `claim_token` down first: after a lost answer, or in a
        new process, the same call with the same token finds the same claim."""
        job = dispatcher.claim_next(claim_token)
        if job is None:
            return None
        keeper = cls.resume(dispatcher, job.job_id, claim_token, monotonic=monotonic, policy=policy)
        return keeper, job

    @classmethod
    def resume(
        cls,
        dispatcher: Dispatcher,
        job_id: str,
        claim_token: str,
        *,
        monotonic: Callable[[], float],
        policy: KeeperPolicy | None = None,
    ) -> ClaimKeeper:
        """A claim that is known from before. It may be worked on once the ledger confirms it."""
        keeper = cls(dispatcher, job_id, claim_token, monotonic=monotonic, policy=policy)
        keeper.beat()
        return keeper

    @property
    def may_work(self) -> bool:
        return self.stopped is None and self._monotonic() < self._until

    def go_on(self) -> bool:
        """Between two steps of the work: check in when it is time, and say whether to go on."""
        if self.stopped is None and self._monotonic() >= self._until > float("-inf"):
            self._stop("lease_over")
        elif self.stopped is None and self._monotonic() >= self._next:
            self.beat()
        elif self.stopped is not None and not self.acknowledged:
            self._hand_back()
        return self.may_work

    def beat(self) -> None:
        """One check-in. It never raises: no answer is a reason to ask again, not to stop."""
        if self.stopped is not None:
            return
        asked = self._monotonic()
        try:
            renewal = self._dispatcher.renew(self.job_id, self._token)
        except Exception:
            self._ask_again(asked)
            return
        if renewal.lease_until is not None and renewal.as_of is not None:
            left = self._left(renewal.lease_until, renewal.as_of)
            if renewal.outcome in _STANDS or renewal.outcome is RenewalOutcome.CONFLICT:
                self._until = asked + left
        if renewal.outcome is RenewalOutcome.CONFLICT and renewal.lease_until is not None:
            self._ask_again(asked)
        elif renewal.outcome in _STANDS:
            self._failures = 0
            self._next = asked + self._wait(renewal)
        else:
            self._stop(renewal.outcome.value)

    def commit(self, draft: Draft) -> CommitOutcome | None:
        """Send the draft, once. `None`: it was not tried, or its outcome is not known."""
        if not self.may_work:
            if self.stopped is None:
                self._stop("lease_over")
            return None
        try:
            outcome = self._dispatcher.commit(self.job_id, self._token, draft)
        except Exception:
            # It may have been sent. Only a read of the native record settles that.
            self.stopped, self.acknowledged = "commit_unanswered", True
            return None
        if outcome in _DONE or outcome is CommitOutcome.UNCERTAIN:
            self.stopped, self.acknowledged = outcome.value, True
        elif outcome not in _LATER:
            self._stop(outcome.value)
        return outcome

    def leave(self, why: str) -> None:
        """End the work by the worker's own choice, for example after a refusal."""
        if self.stopped is None:
            self._stop(why)

    def _left(self, until: datetime, as_of: datetime) -> float:
        return (until - as_of - self._policy.margin).total_seconds()

    def _wait(self, renewal: Renewal) -> float:
        wait = self._policy.check_in
        if renewal.renew_from is not None and renewal.as_of is not None:
            due = renewal.renew_from - renewal.as_of
            wait = max(self._policy.first_retry, min(wait, due))
        return wait.total_seconds()

    def _ask_again(self, asked: float) -> None:
        wait = self._policy.first_retry * (1 << min(self._failures, 8))
        self._failures += 1
        self._next = asked + min(wait, self._policy.longest_retry).total_seconds()

    def _stop(self, why: str) -> None:
        self.stopped = why
        self._hand_back()

    def _hand_back(self) -> None:
        """Say that nobody works on it. When that is not heard, the lease ends it."""
        try:
            self._dispatcher.give_up(self.job_id, self._token)
        except Exception:
            return
        self.acknowledged = True
