"""Short PostgreSQL transactions for one local model host's admission budget.

Only trusted application composition supplies host policy, opaque intent digests,
observed host readiness, and drain confirmations. No model call belongs inside
this adapter. The application owns schema lifecycle and consumer authorization.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from enum import StrEnum
from typing import Final, cast
from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    ColumnElement,
    Connection,
    Engine,
    Index,
    MetaData,
    RowMapping,
    String,
    Table,
    UniqueConstraint,
    and_,
    false,
    func,
    insert,
    or_,
    select,
    update,
)

from my_pa.domain.modeling.local_model_admission import (
    AdmissionPolicy,
    Capacity,
    HostSnapshot,
    HostState,
    Lane,
    PendingRequest,
    Reason,
    Reservation,
    WindowUsage,
    decide_local_model_admission,
)

_ID: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_DIGEST: Final = re.compile(r"[0-9a-f]{64}")
_MAX_BIGINT: Final = 2**63 - 1


class _State(StrEnum):
    QUEUED = "queued"
    RESERVED = "reserved"
    UNCERTAIN = "uncertain"
    DRAINED = "drained"


_ACTIVE: Final = (_State.RESERVED, _State.UNCERTAIN)
# Deliberately unregistered. This tranche declares the contract but installs no DDL.
_REQUESTS: Final = Table(
    "local_model_admission_requests",
    MetaData(),
    Column("host_id", String(128), primary_key=True),
    Column("request_id", String(128), primary_key=True),
    Column("consumer_id", String(128), nullable=False),
    Column("intent_sha256", String(64), nullable=False),
    Column("policy_revision", String(128), nullable=False),
    Column("policy_sha256", String(64), nullable=False),
    Column("window_ms", BigInteger, nullable=False),
    Column("queued_at_ms", BigInteger, nullable=False),
    Column("deadline_ms", BigInteger, nullable=False),
    Column("attempt_ms", BigInteger, nullable=False),
    Column("max_attempts", BigInteger, nullable=False),
    Column("setup_ms", BigInteger, nullable=False),
    Column("peak_memory_bytes", BigInteger, nullable=False),
    Column("compute_ms", BigInteger, nullable=False),
    Column("state", String(12), nullable=False),
    Column("granted_at_ms", BigInteger),
    Column("grant_order", BigInteger),
    Column("granted_lane", String(12)),
    Column("fence", String(32)),
    Column("expires_at_ms", BigInteger),
    Column("drained_at_ms", BigInteger),
    Column("publication_completed", Boolean, nullable=False, server_default=false()),
    CheckConstraint(
        "window_ms > 0 AND queued_at_ms >= 0 AND deadline_ms > queued_at_ms AND "
        "attempt_ms > 0 AND max_attempts > 0 AND setup_ms >= 0 AND "
        "peak_memory_bytes > 0 AND compute_ms > 0",
        name="local_model_admission_bounds",
    ),
    CheckConstraint(
        "(state = 'queued' AND granted_at_ms IS NULL AND grant_order IS NULL AND "
        "granted_lane IS NULL AND fence IS NULL AND expires_at_ms IS NULL) OR "
        "(state IN ('reserved', 'uncertain', 'drained') AND granted_at_ms IS NOT NULL AND "
        "grant_order IS NOT NULL AND grant_order > 0 AND "
        "granted_lane IS NOT NULL AND granted_lane IN ('interactive', 'background') AND "
        "fence IS NOT NULL AND fence ~ '^[0-9a-f]{32}$' AND "
        "granted_at_ms >= queued_at_ms AND granted_at_ms < deadline_ms AND "
        "expires_at_ms IS NOT NULL AND expires_at_ms > granted_at_ms)",
        name="local_model_admission_state_shape",
    ),
    CheckConstraint(
        "(state = 'drained') = (drained_at_ms IS NOT NULL) AND "
        "(drained_at_ms IS NULL OR drained_at_ms >= granted_at_ms)",
        name="local_model_admission_drain_shape",
    ),
    CheckConstraint(
        "NOT publication_completed OR state = 'drained'",
        name="local_model_admission_publication_shape",
    ),
    UniqueConstraint("host_id", "grant_order", name="local_model_admission_grant_order"),
    Index("local_model_admission_state_idx", "host_id", "state", "deadline_ms"),
    Index("local_model_admission_window_idx", "host_id", "drained_at_ms"),
)


class BrokerStatus(StrEnum):
    BUSY = "busy"
    ENQUEUED = "enqueued"
    REPLAYED = "replayed"
    CONFLICT = "conflict"
    FENCE_LOST = "fence_lost"
    WAIT_TURN = "wait_turn"
    DRAINED = "drained"
    NOT_PUBLISHED = "not_published"


@dataclass(frozen=True, slots=True)
class AdmissionLease:
    host_id: str
    request_id: str
    consumer_id: str
    fence: str = field(repr=False)
    expires_at_ms: int
    deadline_ms: int
    capacity: Capacity


@dataclass(frozen=True, slots=True)
class ReservationResult:
    status: Reason | BrokerStatus
    lease: AdmissionLease | None = None


def _bounded(value: object, minimum: int) -> bool:
    return type(value) is int and minimum <= value <= _MAX_BIGINT


def _lock_key(host_id: str) -> int:
    digest = hashlib.blake2b(f"my-pa:lmo-admission:{host_id}".encode(), digest_size=8).digest()
    return int.from_bytes(digest, byteorder="big", signed=True)


def _policy_sha256(policy: AdmissionPolicy) -> str:
    ordered = replace(
        policy, consumers=tuple(sorted(policy.consumers, key=lambda c: c.consumer_id))
    )
    encoded = json.dumps(asdict(ordered), sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _now_ms(connection: Connection) -> int:
    epoch = func.extract("epoch", func.clock_timestamp())
    return cast(int, connection.scalar(select(func.floor(epoch * 1000).cast(BigInteger))))


class _CompletionFenceExpiredError(Exception):
    pass


def _pending(row: RowMapping) -> PendingRequest:
    return PendingRequest(
        row["request_id"],
        row["consumer_id"],
        row["queued_at_ms"],
        row["deadline_ms"],
        row["attempt_ms"],
        row["max_attempts"],
        row["setup_ms"],
        row["peak_memory_bytes"],
    )


def _valid_request(request: PendingRequest) -> bool:
    return (
        bool(_ID.fullmatch(request.request_id))
        and bool(_ID.fullmatch(request.consumer_id))
        and _bounded(request.deadline_ms, 1)
        and _bounded(request.attempt_ms, 1)
        and _bounded(request.max_attempts, 1)
        and _bounded(request.setup_ms, 0)
        and _bounded(request.peak_memory_bytes, 1)
        and _bounded(request.required.compute_ms, 1)
    )


class SqlLocalModelAdmissionBroker:
    """Durable admission accounting with one fenced dispatch per opaque request.

    The first row pins the operator-supplied policy and window for the host.
    Changing this configuration requires a separate reconciliation. An
    unconfirmed submission holds admission until verified drain. An expired fence
    cannot confirm drain; that case requires a separate recovery authority.
    """

    def __init__(self, engine: Engine, *, host_id: str, window_ms: int) -> None:
        if not _ID.fullmatch(host_id) or not _bounded(window_ms, 1):
            raise ValueError("local model admission host or window is invalid")
        self._engine = engine
        self._host_id = host_id
        self._window_ms = window_ms
        self._lock_key = _lock_key(host_id)

    @contextmanager
    def _transaction(self) -> Iterator[Connection]:
        # Engine.begin() alone does not turn off DBAPI autocommit. Apply the
        # isolation on the checked-out connection before starting its transaction
        # so inherited Engine option listeners cannot override it.
        with self._engine.connect() as connection:
            connection.execution_options(isolation_level="READ COMMITTED")
            with connection.begin():
                yield connection

    def _lock(self, connection: Connection) -> bool:
        return bool(connection.scalar(select(func.pg_try_advisory_xact_lock(self._lock_key))))

    def _configuration_matches(
        self, connection: Connection, *, policy_sha256: str | None = None
    ) -> bool:
        columns = _REQUESTS.c
        established = connection.execute(
            select(columns.window_ms, columns.policy_sha256)
            .where(columns.host_id == self._host_id)
            .order_by(columns.request_id)
            .limit(1)
        ).one_or_none()
        return established is None or (
            established.window_ms == self._window_ms
            and (policy_sha256 is None or established.policy_sha256 == policy_sha256)
        )

    def enqueue(
        self, policy: AdmissionPolicy, request: PendingRequest, *, intent_sha256: str
    ) -> Reason | BrokerStatus:
        """Assign a DB enqueue time and retain exact replay identity after drain.

        The input request's queue timestamp is ignored. The caller binds the
        authorized execution intent to the opaque digest before submitting it.
        """
        if (
            not _valid_request(request)
            or not _DIGEST.fullmatch(intent_sha256)
            or not _ID.fullmatch(policy.revision)
            or not _bounded(policy.queue_limit, 0)
        ):
            return Reason.INVALID_SNAPSHOT
        if all(consumer.consumer_id != request.consumer_id for consumer in policy.consumers):
            return Reason.UNKNOWN_CONSUMER
        columns = _REQUESTS.c
        configured = _policy_sha256(policy)
        with self._transaction() as connection:
            if not self._lock(connection):
                return BrokerStatus.BUSY
            now = _now_ms(connection)
            if not self._configuration_matches(connection, policy_sha256=configured):
                return Reason.POLICY_CHANGED
            prior = (
                connection.execute(
                    select(_REQUESTS).where(
                        columns.host_id == self._host_id, columns.request_id == request.request_id
                    )
                )
                .mappings()
                .one_or_none()
            )
            if prior is not None:
                if (
                    _pending(prior) == replace(request, queued_at_ms=prior["queued_at_ms"])
                    and prior["intent_sha256"] == intent_sha256
                    and prior["policy_revision"] == policy.revision
                ):
                    return BrokerStatus.REPLAYED
                return BrokerStatus.CONFLICT
            if request.deadline_ms <= now:
                return Reason.DEADLINE
            queued = connection.scalar(
                select(func.count())
                .select_from(_REQUESTS)
                .where(
                    columns.host_id == self._host_id,
                    columns.state == _State.QUEUED,
                    columns.deadline_ms > now,
                )
            )
            if queued is None or queued >= policy.queue_limit:
                return Reason.BACKPRESSURE
            connection.execute(
                insert(_REQUESTS).values(
                    host_id=self._host_id,
                    request_id=request.request_id,
                    consumer_id=request.consumer_id,
                    intent_sha256=intent_sha256,
                    policy_revision=policy.revision,
                    policy_sha256=configured,
                    window_ms=self._window_ms,
                    queued_at_ms=now,
                    deadline_ms=request.deadline_ms,
                    attempt_ms=request.attempt_ms,
                    max_attempts=request.max_attempts,
                    setup_ms=request.setup_ms,
                    peak_memory_bytes=request.peak_memory_bytes,
                    compute_ms=request.required.compute_ms,
                    state=_State.QUEUED,
                )
            )
            return BrokerStatus.ENQUEUED

    def _snapshot(
        self,
        connection: Connection,
        policy: AdmissionPolicy,
        *,
        now: int,
        state: HostState,
        available_memory_bytes: int,
        last_lane: Lane | None,
    ) -> HostSnapshot | None:
        columns = _REQUESTS.c
        host = columns.host_id == self._host_id
        active = (
            connection.execute(
                select(_REQUESTS)
                .where(host, columns.state.in_(_ACTIVE))
                .limit(policy.total.slots + 1)
            )
            .mappings()
            .all()
        )
        if len(active) > policy.total.slots:
            return None
        if any(row["state"] == _State.UNCERTAIN for row in active):
            state = HostState.DRAIN_UNCERTAIN
        floor = now - now % self._window_ms
        totals = connection.execute(
            select(
                columns.consumer_id, func.sum(columns.compute_ms), func.sum(columns.max_attempts)
            )
            .where(
                host,
                or_(
                    columns.state.in_(_ACTIVE),
                    and_(columns.state == _State.DRAINED, columns.drained_at_ms >= floor),
                ),
            )
            .group_by(columns.consumer_id)
        )
        known = {consumer.consumer_id for consumer in policy.consumers}
        charged = {
            consumer_id: (int(compute), int(attempts)) for consumer_id, compute, attempts in totals
        }
        if charged.keys() - known:
            return None
        queued = (
            connection.execute(
                select(_REQUESTS)
                .where(
                    host,
                    columns.state == _State.QUEUED,
                    columns.policy_revision == policy.revision,
                    columns.deadline_ms > now,
                )
                .limit(policy.queue_limit + 1)
            )
            .mappings()
            .all()
        )
        return HostSnapshot(
            policy.revision,
            now,
            state,
            available_memory_bytes,
            tuple(
                WindowUsage(consumer_id, *charged.get(consumer_id, (0, 0))) for consumer_id in known
            ),
            tuple(
                Reservation(
                    row["request_id"],
                    row["consumer_id"],
                    row["expires_at_ms"],
                    _pending(row).required,
                )
                for row in active
            ),
            tuple(_pending(row) for row in queued),
            last_lane,
        )

    def reserve(
        self,
        policy: AdmissionPolicy,
        *,
        request_id: str,
        intent_sha256: str,
        state: HostState,
        available_memory_bytes: int,
        lease_ms: int,
    ) -> ReservationResult:
        """Acquire a dispatch fence only when this exact caller request wins.

        The winner is calculated globally, while dispatch ownership remains
        with the caller holding the exact opaque request and intent digest.
        """
        if (
            not _ID.fullmatch(request_id)
            or not _DIGEST.fullmatch(intent_sha256)
            or not _bounded(lease_ms, 1)
            or not _bounded(policy.queue_limit, 0)
            or not _bounded(policy.total.slots, 0)
        ):
            return ReservationResult(Reason.INVALID_SNAPSHOT)
        columns = _REQUESTS.c
        configured = _policy_sha256(policy)
        with self._transaction() as connection:
            if not self._lock(connection):
                return ReservationResult(BrokerStatus.BUSY)
            now = _now_ms(connection)
            if not self._configuration_matches(connection, policy_sha256=configured):
                return ReservationResult(Reason.POLICY_CHANGED)
            last = connection.execute(
                select(columns.grant_order, columns.granted_lane)
                .where(columns.host_id == self._host_id, columns.grant_order.is_not(None))
                .order_by(columns.grant_order.desc())
                .limit(1)
            ).one_or_none()
            snapshot = self._snapshot(
                connection,
                policy,
                now=now,
                state=state,
                available_memory_bytes=available_memory_bytes,
                last_lane=None if last is None else Lane(last.granted_lane),
            )
            if snapshot is None:
                return ReservationResult(Reason.INVALID_SNAPSHOT)
            decision = decide_local_model_admission(policy, snapshot)
            selected, capacity = decision.selected, decision.reserve
            if selected is None or capacity is None:
                return ReservationResult(decision.reason)
            if selected.request_id != request_id:
                return ReservationResult(BrokerStatus.WAIT_TURN)
            if lease_ms < capacity.compute_ms or not _bounded(now + lease_ms, 1):
                return ReservationResult(Reason.DEADLINE)
            expires = now + lease_ms
            fence = uuid4().hex
            order = 1 if last is None else int(last.grant_order) + 1
            lane = next(
                consumer.lane
                for consumer in policy.consumers
                if consumer.consumer_id == selected.consumer_id
            )
            granted = connection.execute(
                update(_REQUESTS)
                .where(
                    columns.host_id == self._host_id,
                    columns.request_id == selected.request_id,
                    columns.intent_sha256 == intent_sha256,
                    columns.policy_sha256 == configured,
                    columns.state == _State.QUEUED,
                )
                .values(
                    state=_State.RESERVED,
                    granted_at_ms=now,
                    grant_order=order,
                    granted_lane=lane,
                    fence=fence,
                    expires_at_ms=expires,
                )
                .returning(columns.request_id)
            ).scalar_one_or_none()
            if granted is None:
                return ReservationResult(BrokerStatus.CONFLICT)
            return ReservationResult(
                Reason.ADMIT,
                AdmissionLease(
                    self._host_id,
                    selected.request_id,
                    selected.consumer_id,
                    fence,
                    expires,
                    selected.deadline_ms,
                    capacity,
                ),
            )

    def _owned(self, lease: AdmissionLease) -> ColumnElement[bool]:
        columns = _REQUESTS.c
        return and_(
            columns.host_id == lease.host_id,
            columns.request_id == lease.request_id,
            columns.consumer_id == lease.consumer_id,
            columns.fence == lease.fence,
            columns.expires_at_ms == lease.expires_at_ms,
            columns.deadline_ms == lease.deadline_ms,
        )

    def settle_completed(
        self,
        lease: AdmissionLease,
        *,
        intent_sha256: str,
        publish: Callable[[Connection], None],
    ) -> Reason | BrokerStatus:
        """Publish a confirmed completion and release capacity in one transaction.

        The trusted caller has already verified the exchange ended and drained.
        The publisher does bounded work on this connection only, without a
        separate commit, model invocation or other external side effect.
        Uncertain submissions cannot publish even with the original fence.
        """
        if lease.host_id != self._host_id or not _DIGEST.fullmatch(intent_sha256):
            return BrokerStatus.FENCE_LOST
        columns = _REQUESTS.c
        exact = and_(self._owned(lease), columns.intent_sha256 == intent_sha256)
        try:
            with self._transaction() as connection:
                if connection.get_isolation_level() != "READ COMMITTED":
                    return Reason.INVALID_SNAPSHOT
                if not self._lock(connection):
                    return BrokerStatus.BUSY
                if not self._configuration_matches(connection):
                    return Reason.POLICY_CHANGED
                now = _now_ms(connection)
                prior = connection.execute(
                    select(columns.state, columns.publication_completed).where(exact)
                ).one_or_none()
                if prior is not None and prior.state == _State.DRAINED:
                    return (
                        BrokerStatus.REPLAYED
                        if prior.publication_completed
                        else BrokerStatus.NOT_PUBLISHED
                    )
                if prior is None or prior.state != _State.RESERVED or lease.expires_at_ms <= now:
                    return BrokerStatus.FENCE_LOST

                publish(connection)
                now = _now_ms(connection)
                settled = connection.execute(
                    update(_REQUESTS)
                    .where(exact, columns.state == _State.RESERVED, columns.expires_at_ms > now)
                    .values(state=_State.DRAINED, drained_at_ms=now, publication_completed=True)
                    .returning(columns.request_id)
                ).scalar_one_or_none()
                if settled is None:
                    raise _CompletionFenceExpiredError
                return BrokerStatus.DRAINED
        except _CompletionFenceExpiredError:
            return BrokerStatus.FENCE_LOST

    def settle(self, lease: AdmissionLease, *, confirmed_drained: bool) -> Reason | BrokerStatus:
        """Release active capacity only with the current, unexpired owner fence.

        A caller reporting uncertainty cannot release capacity. A repeat confirmed
        settlement is an exact replay and leaves the original charge unchanged.
        """
        if lease.host_id != self._host_id or type(confirmed_drained) is not bool:
            return BrokerStatus.FENCE_LOST
        columns = _REQUESTS.c
        with self._transaction() as connection:
            if not self._lock(connection):
                return BrokerStatus.BUSY
            now = _now_ms(connection)
            if not self._configuration_matches(connection):
                return Reason.POLICY_CHANGED
            owned = self._owned(lease)
            prior = connection.scalar(select(columns.state).where(owned))
            if prior == _State.DRAINED and confirmed_drained:
                return BrokerStatus.REPLAYED
            if prior not in _ACTIVE or lease.expires_at_ms <= now:
                return BrokerStatus.FENCE_LOST
            next_state = _State.DRAINED if confirmed_drained else _State.UNCERTAIN
            settled = connection.execute(
                update(_REQUESTS)
                .where(owned, columns.state.in_(_ACTIVE), columns.expires_at_ms > now)
                .values(state=next_state, drained_at_ms=now if confirmed_drained else None)
                .returning(columns.request_id)
            ).scalar_one_or_none()
            if settled is None:
                return BrokerStatus.FENCE_LOST
            return BrokerStatus.DRAINED if confirmed_drained else Reason.DRAIN_UNCERTAIN
