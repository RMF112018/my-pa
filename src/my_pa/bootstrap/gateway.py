"""What a transport process is made of, and why it has two connection pools.

Composition, in the one place allowed to choose an implementation
(`module-boundaries.md` section 5.10). Nothing here parses a protocol and
nothing here decides a request; it builds the objects the transport is handed
and hands back the handles the process has to dispose.

**All three transports compose from here**, and the name stays `gateway` because
that is what this composition is — the gateway process serving HTTP under
`apps/gateway.py run` and MCP under `apps/gateway.py mcp`, and `apps/cli/invoke.py`
running one request through the same objects. A CLI that composed its own
`ApplicationService` could differ from the served one in a limit, a clock, or a
principal kind, and the difference would be invisible until it mattered; sharing
this function is what makes "the CLI is not a privileged bypass"
(`module-boundaries.md` section 5.7) a fact about the wiring rather than a
sentence in a review. The pool arithmetic below is derived for the concurrent
case and is simply generous for the CLI, which makes one request and exits.

## The pool

`create_database_engine` builds a pool of five with no overflow. WP-4B1's audit
sink takes a **second** connection per request, by design: an event that has to
outlive the rollback of the work it describes cannot be written on the
connection doing the work, and PostgreSQL has no autonomous transaction. Both
connections come from an engine, and until now there was one engine.

The arithmetic, with one shared pool of size `P` and `C` requests in flight:

* each request takes a work connection and holds it for its whole life;
* while still holding it, it needs an audit connection;
* free connections are `P - C`, so the audit checkout succeeds only while
  `P - C >= 1`;
* at `C >= P` there are none free, and no work connection can be released
  before its own audit completes. Every request waits for a connection that only
  another waiting request can return. That is a deadlock, and `pool_timeout` is
  what ends it — thirty seconds later, every one of them fails closed.

So the shared-pool composition breaks at exactly five concurrent requests, and
"fails closed" is the *good* half of what it does. Failing after thirty seconds
of a circular wait is not a bound; it is a bound that has already been violated.

**The fix is two pools, not a bigger one.** A single pool of ten with
concurrency held at five satisfies the arithmetic — five work plus five audit is
ten — but only for as long as the concurrency bound holds, and it is enforced
somewhere else: in a thread-pool size, a server flag, a number nobody re-derives
when it changes. Give the audit sink its own engine and the cycle cannot form at
all: a work connection can never occupy the pool an audit draws from, so a
request that holds a work connection always finishes, at any concurrency. The
concurrency bound stops being a correctness argument and becomes what it should
be, a resource decision.

**The sizes are derived, not round.** The work pool stays at
`create_database_engine`'s five, which is what bounds requests in flight: a
sixth waits for a work connection, which is an ordinary queue that ends in a
connection or in a bounded, closed failure. The audit pool is five for a reason
that follows from that number and not from symmetry — the sink needs at most one
connection per request that is holding a work connection, at most five requests
can hold one at once, so five is the smallest audit pool at which an audit never
waits behind another audit, and a sixth audit connection could never be used.
Ten backends in total, against a server whose other declared consumers are the
worker and the migration CLI.

**A third pool, for Program reads only** (record lineage S4 contract section
6.3). With `MY_PA_PROGRAM_REPORTING_ENABLED` on, a third engine of five
connections serves the read-only `REPEATABLE READ` snapshot of
`programs.members.resolve`, `programs.overview` and a commit's Program-reference
recompute, with a 2 s statement timeout and a 1 s checkout timeout. It is the
audit-pool argument again: a request holding a work connection takes at most
one Program connection, and nothing holding a Program connection waits for a
work or audit connection, so no cycle forms at any concurrency and, with at
most five work connections held, the Program pool never queues. With the switch
on that is fifteen backends per gateway process; off, the engine is not built.

`tests/concurrency/test_gateway_connection_pool.py` proves both halves: five
concurrent requests all complete here, and the same five against one shared pool
all fail.

## The principal

**Two modes, selected by configuration and never inferred**
(`MY_PA_AUTH_MODE`). Activating authentication is an edit to an environment
variable, not to this file.

`local_operator` is `D-30` unchanged and is the default: one `Principal`, issued
at startup, `OPERATOR`, authenticated. Loopback is the trust boundary and a local
principal is the only principal; no credential is issued, read, or required.
`OPERATOR` rather than `GATEWAY` because the process *is* the operator's local
transport — a `GATEWAY` principal cannot invoke `sources.enroll`, so the choice
is between naming what this is and shipping a transport that cannot reach one of
the capabilities.

`entra` composes `entra_authenticator` instead and issues **no** process
principal. Every request presents a bearer token, the token's validated
`(tid, oid)` resolves through `PrincipalIdentityService` to that person's durable
`principal_id`, and the `Principal` handed to the application is `OPERATOR` and
authenticated — the same kind, for the same reason, so authorization semantics
are identical to the loopback mode and only the identifier differs. Widening or
narrowing authority was not part of turning authentication on, and a different
kind would have done one or the other silently.

`P00-OD-010` — which mechanism authenticates — is answered for the mechanism and
still open for the activation: no tenant, application registration, or credential
is configured here, and an unconfigured `entra` refuses to start rather than
falling back (see `bootstrap.settings`).

The identifier is durable across process runs (`PKL-MYPA-D-WP03-001`): it is
derived from a fixed namespace UUID in `my_pa.domain.identity.binding`, not
issued per run and not derived from the host or the account — so no personal
value sits inside the opaque identifier (`INV-PKL-005`) and no stored capture is
stranded behind a principal that died with its process. What `P00-OD-010` still
settles is authentication of *multiple* principals; the single local operator's
name is no longer a per-run accident.

## The remote capture client

There is a **second credential plane** since WP-10, and calling it a second plane
rather than a second mode is the whole of its design. `MY_PA_AUTH_MODE` decides
how a *person* is established and has exactly two values; the remote ingress
decides how a *device* is established and is orthogonal to both — a
`local_operator` process may serve it and an `entra` process may serve it, and
neither one changes what the other does.

`MY_PA_REMOTE_INGRESS_ENABLED` is off by default, and off means
`remote_client=None`, and `None` means the ingress route refuses inside its own
handler. Nothing is inferred and nothing falls back.

The two planes are disjoint by construction rather than by convention:

* the schemes differ — `Bearer` for a person's token, `ClientCredential` for a
  device's secret — and each authenticator refuses the other's scheme before it
  reads the value, so a token presented at the ingress and a client secret
  presented at `/v1/{capability}` are both refused for what they are;
* the remote authenticator's signature takes the header and **not** the request
  document, so remote identity cannot be influenced by a payload at all;
* no browser session exists on this side. This process reads no cookie, mints
  none, and holds no session secret; the web tier's session plane is in
  `web/src/lib/auth` and this module imports nothing from it and could not.

Under `local_operator` a client binds to the one process Principal and a client
row naming another is refused at minting and at every authentication. That
refusal is deliberate and is recorded as such: `D-15` pins the web tier to
exactly one admissible Principal in that mode, and WP-08's NOTE 1 names "two
identities can hold sessions while the backend serves" as its release blocker.
Minting a credential for a second Principal is the cheapest way to create that
condition, so this composition refuses to.

## The providers

Nothing is wired here, and that is a stronger statement than the one it replaces
rather than a weaker one. This module used to hand `ApplicationService` a
`NoConfiguredSources` that answered `None` to everything, because nothing
registered a source and no root was authorized. The lookup is now
`UnitOfWork.providers` — `infrastructure.providers.RegisteredSourceProviders`
over the caller's own transaction — so which sources are served is read from
`knowledge.sources` rows, and the row exists exactly when an operator registered
one by exact path.

A build with no registered source therefore still answers `None`, and the
application still reports `unavailable` for the source it cannot serve. **The
same truth, now derived from rows rather than hard-coded**: this composition
names no root, holds no default, and has nothing left to invent a corpus with.
`P00-OD-009` is untouched — which roots are legitimate is still the operator's
decision, made by running the registration command and not by editing this file.

The lookup moved into the transaction for a reason this module's pool arithmetic
already derives: a provider resolves `obj_…` against `knowledge.source_objects`,
and one holding its own connection while a request holds a work connection is
exactly the cycle above, at exactly five concurrent requests.
"""

from __future__ import annotations

import functools
import logging
import os
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from uuid import UUID

from sqlalchemy import Connection, Engine

from my_pa.adapters.http.auth_sessions import (
    dispatch_webauthn_http,
    session_service_http_handler,
)
from my_pa.adapters.http.webauthn import AUTHENTICATED_WEBAUTHN_ACTIONS, webauthn_http_handler
from my_pa.adapters.normalization import PAYLOAD_KEY
from my_pa.application.apple_machine import AppleBridgeIdentity, AppleMachineControl
from my_pa.application.entity_reenrichment import (
    ProductionReenrichmentCaller,
    ReenrichmentWork,
)
from my_pa.application.file_transfer import FileTransferGate
from my_pa.application.file_workspace import (
    BrowserDownloads,
    ComposedFileWorkspace,
    FileWorkspaceApplication,
)
from my_pa.application.file_workspace_approval import FileApprovalOperator
from my_pa.application.goodnotes_orchestrator import rollout_stage_permits
from my_pa.application.native_sources import NativeSourceController
from my_pa.application.producer_origin import ProducerOrigin, ProducerOriginRegistry
from my_pa.application.service import ApplicationService
from my_pa.application.session_service_auth import (
    SYNTHETIC_CATALOGUE,
    SessionServiceError,
    session_principal_payload,
)
from my_pa.application.webauthn_bff_attestation import verify_webauthn_attestation
from my_pa.bootstrap.apple_machine_control import SqlAppleMachineControl
from my_pa.bootstrap.file_publications import (
    compose_file_publications,
    file_publication_approvals,
    file_publication_pass,
)
from my_pa.bootstrap.goodnotes_rollout import allowed_activation_steps
from my_pa.bootstrap.local_model import index_reader, local_model, pdi_semantic_composed
from my_pa.bootstrap.settings import AuthMode, Settings
from my_pa.contracts.ports import (
    FileHandleFetcher,
    FilePendingChangeStore,
    FileWorkspaceRootError,
    FileWorkspaceStore,
    ManagedByteStore,
    ProgramReadUnitOfWork,
    ReportContentNamespace,
    ReportContentStore,
    ReportTransferStaging,
    ScenarioCpmRunner,
    ScenarioRecordBuilders,
    ScenarioUnitOfWork,
    ScheduleP6UnitOfWork,
    ScheduleUnitOfWork,
    UnitOfWork,
)
from my_pa.domain.capture.client import admit_client_binding, parse_client_credential
from my_pa.domain.capture.errors import CaptureError
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.common.time import utc_now
from my_pa.domain.files.sdcc_placement import SDCRPlacementGate
from my_pa.domain.files.workspaces import WriteMode
from my_pa.domain.identity.auth_sessions import AuthSession
from my_pa.domain.identity.binding import LOCAL_OPERATOR_UUID, capture_principal_id
from my_pa.domain.identity.principal import Principal, PrincipalKind
from my_pa.domain.identity.user_account import TokenClaimsError
from my_pa.domain.identity.webauthn_relying_party import (
    WebAuthnCeremonyError,
    WebAuthnRelyingParty,
)
from my_pa.domain.meeting.prep import parse_client_platforms
from my_pa.domain.meeting.prep_review import parse_self_review_platforms
from my_pa.domain.policy.decision import POLICY_VERSION
from my_pa.domain.project_documents.enrichment_reads import ServingPolicy
from my_pa.domain.schedule.p6_import import P6AdmissionLimits
from my_pa.domain.schedule.p6_reads import MAX_P6_IMPORTS_PER_DAY, MAX_P6_IMPORTS_PER_HOUR
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.file_workspace.handle_fetch import HandleFetchPolicy, SafeHandleFetcher
from my_pa.infrastructure.file_workspace.pending import FilesystemPendingChanges
from my_pa.infrastructure.file_workspace.sdcc_placement_config import load_sdcr_gate
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.jobs.reenrichment import (
    claim_reenrichment_work,
    settle_reenrichment_work,
)
from my_pa.infrastructure.managed_document_stores.filesystem.store import (
    FilesystemManagedByteStore,
)
from my_pa.infrastructure.persistence.apple_bridge_credentials import (
    authenticate_apple_bridge_credential,
)
from my_pa.infrastructure.persistence.audit import SqlAlchemyAuditSink
from my_pa.infrastructure.persistence.capture_clients import authenticate_client, clients_of
from my_pa.infrastructure.persistence.commitment_management import (
    SqlAlchemyCommitmentManagementUnitOfWork,
)
from my_pa.infrastructure.persistence.constraints import (
    SqlAlchemyConstraintManagementUnitOfWork,
)
from my_pa.infrastructure.persistence.entity_reenrichment import (
    ReenrichmentTables,
    SqlReenrichmentWorkRepository,
)
from my_pa.infrastructure.persistence.meeting_notebook_reads import SqlNotebookReadStore
from my_pa.infrastructure.persistence.principal_scope import capture_context
from my_pa.infrastructure.persistence.program_reads import SqlAlchemyProgramReadUnitOfWork
from my_pa.infrastructure.persistence.registry import configured_source_roots
from my_pa.infrastructure.persistence.schedule import SqlAlchemyScheduleUnitOfWork
from my_pa.infrastructure.persistence.schedule_cpm_lease import (
    compute_and_store_cpm_run,
    dispose_lease_engines,
)
from my_pa.infrastructure.persistence.schedule_p6 import SqlAlchemyScheduleP6UnitOfWork
from my_pa.infrastructure.persistence.schedule_scenarios import (
    SqlAlchemyScenarioUnitOfWork,
    new_scenario_output,
    new_scenario_version,
)
from my_pa.infrastructure.persistence.standup_signals import SqlStandupSignalStore
from my_pa.infrastructure.persistence.tables import (
    entity_reenrichment_subjects,
    entity_reenrichment_version_watermarks,
    entity_reenrichment_work,
)
from my_pa.infrastructure.persistence.task_management import SqlAlchemyTaskManagementUnitOfWork
from my_pa.infrastructure.persistence.unit_of_work import SqlAlchemyUnitOfWork
from my_pa.infrastructure.persistence.user_accounts import UserAccountRepository
from my_pa.infrastructure.persistence.webauthn_auth import AuthSessionStore
from my_pa.infrastructure.report_content_stores.filesystem import (
    FilesystemReportContentStore,
    ReportContentRootError,
)
from my_pa.infrastructure.report_content_stores.staging import FilesystemReportTransferStaging
from my_pa.infrastructure.security.entra_token import EntraTokenVerifier, jwks_signing_key_source
from my_pa.infrastructure.security.principal_identity import PrincipalIdentityService
from my_pa.infrastructure.security.remote_oauth import DurableRemoteClientStanding
from my_pa.infrastructure.security.webauthn_ceremony import (
    CeremonyResult,
    WebAuthnCeremonyService,
)

__all__ = [
    "Authenticator",
    "GatewayRuntime",
    "RemoteClientAuthenticator",
    "build_gateway_runtime",
    "entra_authenticator",
    "file_publication_plane",
    "files_apply_stores",
    "files_approval_operator",
    "files_workspace_store",
    "files_workspace_stores",
    "files_workspaces",
    "local_principal",
    "remote_client_authenticator",
    "report_content_backup_store",
    "report_content_store",
    "report_transfer_staging",
]

#: How a transport asks the composition root who is calling. The first argument
#: is the raw `Authorization` header value as the transport received it, or
#: `None`; the second is the request document. It returns the acting `Principal`
#: or raises `TokenClaimsError`, which is the only outcome a transport is
#: allowed to distinguish.
#:
#: A plain callable rather than a protocol or a port: there is one implementation
#: and one caller, and `AGENTS.md` section 2 says that is the point at which an
#: interface would be the defect.
Authenticator = Callable[[str | None, Mapping[str, Any]], Principal]

#: How the remote capture ingress asks the composition root who is calling. One
#: argument — the raw `Authorization` header value, or `None` — and no request
#: document, deliberately: a remote submission's identity comes from the
#: credential and from nothing the caller wrote in a body, and a signature that
#: cannot see the body is a stronger statement of that than a rule saying so.
RemoteClientAuthenticator = Callable[[str | None], Principal]

#: The scheme a bearer credential is presented under, per RFC 6750.
_BEARER = "bearer"

#: The scheme a registered capture client presents its credential under. Not
#: `Bearer` and not `Basic`, and that is the point: the two credential planes
#: must be impossible to confuse, so each refuses the other's scheme before it
#: reads a single byte of the value. RFC 7235 permits a private scheme name; a
#: shared one would have made "a browser session cannot authenticate the ingress"
#: an argument about what happens next instead of a fact about the header.
_CLIENT_CREDENTIAL_SCHEME = "clientcredential"


def local_principal() -> Principal:
    """The one principal this process acts as — the same one every process acts as.

    The identifier is derived, not minted (`PKL-MYPA-D-WP03-001`): it is the
    durable local-operator binding from `my_pa.domain.identity.binding`, so two
    gateway processes — or one process before and after a restart — present the
    same `principal_id`. Capture ownership is partitioned by that identifier,
    and a per-process random identifier here would strand every stored capture
    behind a principal that no longer exists the moment the process exits.
    """
    return Principal(
        principal_id=capture_principal_id(LOCAL_OPERATOR_UUID),
        kind=PrincipalKind.OPERATOR,
        authenticated=True,
    )


def relationship_producer_origins(principal: Principal | None) -> ProducerOriginRegistry:
    """Trusted producer registration for this process composition.

    Local-operator mode has one durable authenticated identity and registers it
    as the gateway's rule producer. Entra mode has no single process Principal;
    until trusted producer identities are configured, the empty registry makes
    the application withhold producer capabilities instead of publishing an
    unusable surface.
    """
    if principal is None:
        return ProducerOriginRegistry()
    return ProducerOriginRegistry(
        {
            principal.principal_id: ProducerOrigin(
                principal_id=principal.principal_id,
                principal_kind=principal.kind,
                method="rule",
                method_version="gateway.relationship-producer.1",
            )
        }
    )


def _bearer_token(credential: str | None) -> str:
    """The token inside an `Authorization: Bearer …` value, or a refusal.

    Refuses an absent header, a different scheme, and an empty token, all as the
    same error: a caller learns that it is not authenticated, not which of the
    three ways it failed to present a credential.
    """
    if credential is None:
        raise TokenClaimsError("a bearer token is required; access is denied")
    scheme, _, presented = credential.partition(" ")
    if scheme.strip().lower() != _BEARER or not presented.strip():
        raise TokenClaimsError("a bearer token is required; access is denied")
    return presented.strip()


def _client_credential(credential: str | None) -> str:
    """The value inside an `Authorization: ClientCredential …` header, or a refusal.

    Refuses an absent header, a different scheme — including `Bearer`, which is
    the one that matters — and an empty value, all as the same `CaptureError`
    the rest of the client path raises, so the caller cannot tell which.
    """
    if credential is None:
        raise CaptureError("a client credential is required; access is denied")
    scheme, _, presented = credential.partition(" ")
    if scheme.strip().lower() != _CLIENT_CREDENTIAL_SCHEME or not presented.strip():
        raise CaptureError("a client credential is required; access is denied")
    return presented.strip()


def _observe_reenrichment_versions(
    connection: Connection,
    *,
    principal_id: str,
    cause: str,
    at: datetime,
) -> tuple[ReenrichmentWork, ...]:
    """Observe server versions on the caller's already-open transaction."""
    tables = ReenrichmentTables(
        entity_reenrichment_work,
        entity_reenrichment_subjects,
        entity_reenrichment_version_watermarks,
    )
    return ProductionReenrichmentCaller(
        SqlReenrichmentWorkRepository(connection, tables),
        principal_id=principal_id,
        policy_version=POLICY_VERSION,
    ).observe_process_versions(principal_id, cause=cause, at=at)


def entra_authenticator(settings: Settings, work_engine: Engine) -> Authenticator:
    """Compose the per-request authentication `entra` mode performs.

    Three steps, in an order a caller cannot reshuffle: verify the token against
    the configured issuer and audience, then hand its claims to
    `PrincipalIdentityService`, which rejects a payload carrying identity,
    validates the home tenant, and resolves the durable `principal_id`.

    **Which payload is checked, and why it is the payload rather than the whole
    document.** `contracts.v1.RequestMetadata` makes `principal_id` a *required*
    envelope field on every public request and its own docstring says what it is:
    correlation input the application does not read. So the envelope always names
    a principal, and refusing every document that does so would refuse every
    legal request. `adapters.normalization.PAYLOAD_KEY` is where a capability's
    own arguments live and is what MU-AC-02 means by a request payload — an
    identity field there is a caller trying to name the partition its request
    runs in, and it is refused. The envelope's stated `principal_id` cannot shift
    the resolved Principal either, and that is a stronger property than refusing
    it: it is proved by the resolution never reading it.

    **The transaction is this function's, not the request's.** The resolution
    runs in its own short transaction and commits before the request begins,
    because `ApplicationService.invoke` opens the request's transaction *after*
    it has been given a Principal, and there is no Principal until this has run.
    The consequence is small and worth naming: a request that then fails leaves
    the account row behind. That is the correct direction — an account seen is an
    account seen, and the alternative would be re-minting a `principal_id` on
    every failed request.

    It takes one work connection and returns it before the request takes its own,
    so no request ever holds two at once and the pool arithmetic in this module's
    docstring is unchanged.
    """
    verifier = EntraTokenVerifier(
        audience=settings.entra_client_id,
        issuer=settings.entra_issuer,
        signing_key=jwks_signing_key_source(settings.entra_jwks_uri),
    )
    identity = PrincipalIdentityService(home_tenant_id=settings.entra_tenant_id)

    def authenticate(credential: str | None, document: Mapping[str, Any]) -> Principal:
        claims = verifier.claims(_bearer_token(credential))
        declared = document.get(PAYLOAD_KEY)
        payload = declared if isinstance(declared, Mapping) else {}
        moment = datetime.now(UTC)
        with work_engine.begin() as connection:
            authenticated = identity.authenticate(
                connection, claims=claims, payload=payload, now=moment
            )
            principal = Principal(
                principal_id=capture_principal_id(authenticated.account.principal_id),
                kind=PrincipalKind.OPERATOR,
                authenticated=True,
            )
            _observe_reenrichment_versions(
                connection,
                principal_id=principal.principal_id,
                cause=issue_identifier(IdKind.OPERATION),
                at=moment,
            )
            return principal

    return authenticate


def remote_client_authenticator(
    settings: Settings, work_engine: Engine
) -> RemoteClientAuthenticator:
    """Compose the per-request authentication the remote capture ingress performs.

    **A second credential plane, and disjoint from the first by construction.**
    The credential is `Authorization: ClientCredential <client_id>:<secret>` — a
    scheme neither `_bearer_token` nor any browser produces — so an Entra bearer
    token presented here is refused for its scheme before anything is read, and a
    client credential presented at `/v1/{capability}` is refused by
    `_bearer_token` for the same reason. Nothing in this function reads a cookie,
    mints a session, or touches the web tier's signing secret, and nothing in the
    web tier can obtain a client credential: they are minted by an operator
    command onto a terminal.

    Four refusals and one answer, and the four are indistinguishable. A malformed
    credential, an unknown client, a wrong secret, and a revoked client all raise
    `TokenClaimsError`, which the transport renders as one `401` with one body.
    The fifth refusal is `admit_client_binding`'s and is the same error for the
    same reason: a caller learns that it is not authenticated, never which of the
    five ways.

    **The binding check is the WP-08 NOTE 1 avoidance, applied at authentication
    and not only at minting.** Under `local_operator` this process may act as
    exactly one Principal, so a stored client row naming another one — written
    before a mode change, or by hand against the database — is refused rather
    than served. Minting applies the same rule (`apps/cli/clients.py`), and
    applying it twice is deliberate: a rule enforced only where rows are created
    is a rule that a row created another way does not inherit.

    **The transaction is this function's, not the request's**, exactly as
    `entra_authenticator`'s is and for the same reason: `ApplicationService.invoke`
    opens the request's transaction after it has been given a Principal. It takes
    one work connection and returns it before the request takes its own, so no
    request ever holds two at once and the pool arithmetic above is unchanged.
    Unlike the Entra path it writes nothing at all — the client row already
    exists, and authenticating does not update it.
    """
    admissible = settings.admissible_client_principal_id()

    def authenticate(credential: str | None) -> Principal:
        """Resolve one presented client credential, or refuse it identically.

        The signature takes **only** the header, and that is the property rather
        than an omission: `entra_authenticator` receives the request document
        because it has to refuse an identity field inside it, and this one cannot
        receive it at all — so remote identity structurally cannot be influenced
        by anything the caller sent in a body. `metadata.principal_id` stays read
        nowhere (`D-13`/`D-14`) on this plane for a reason a reader can check
        from the type.
        """
        resolved: Principal | None = None
        try:
            parsed = parse_client_credential(_client_credential(credential))
            with work_engine.begin() as connection:
                client = authenticate_client(
                    connection, client_id=parsed.client_id, secret=parsed.secret
                )
            if client is not None:
                # Refused here rather than at the row, and refused as the same
                # error as everything else: a caller must not be able to tell a
                # rejected *binding* from a rejected *credential*, because the
                # difference is "this client is real but belongs to another
                # Principal", which is exactly the existence fact the refusal
                # exists to withhold.
                admit_client_binding(bound=client.principal_id, admissible=admissible)
                resolved = Principal(
                    principal_id=client.principal_id,
                    kind=PrincipalKind.OPERATOR,
                    authenticated=True,
                )
        except CaptureError:
            # A malformed credential and a refused binding are both `CaptureError`
            # and both become the one refusal. Raised below rather than here, as
            # everywhere else in this repository: the original would otherwise sit
            # on `__context__` for a rendered traceback to read, and a malformed
            # credential's message is a caller-supplied string.
            resolved = None
        if resolved is None:
            raise TokenClaimsError("a registered capture client is required; access is denied")
        return resolved

    return authenticate


def managed_byte_store(settings: Settings, work_engine: Engine) -> ManagedByteStore | None:
    """The managed-document byte store, or `None` when no managed root is configured.

    **`None` is the fail-closed default and the only inference made here.** An
    unset, blank or mistyped `MY_PA_MANAGED_DOCUMENT_ROOT` produces an empty
    string, an empty string produces `None`, and `None` means
    `ApplicationService.available_capabilities` withholds all six `documents.`
    names from `capabilities.get` and from the MCP tool list. A process that was
    never told where managed bytes go therefore serves no managed capability at
    all rather than serving one into a directory this function guessed.

    **The overlap check runs at composition and refuses to start.** The store's
    constructor resolves the root, compares it against every configured source
    root — after full path resolution and through symbolic links — and raises
    when the two trees intersect. Reading `knowledge.sources` here is what makes
    that check real: a store built without the source roots would be a store that
    had checked nothing. Raising rather than returning `None` is deliberate: an
    overlapping managed root is a misconfiguration an operator must fix, and
    quietly disabling the plane would hide it.
    """
    configured = settings.managed_document_root.strip()
    if not configured:
        return None
    with work_engine.begin() as connection:
        source_roots = configured_source_roots(connection)
    return FilesystemManagedByteStore(
        Path(configured), source_roots=[Path(root) for root in source_roots]
    )


def report_content_store(settings: Settings, work_engine: Engine) -> ReportContentStore | None:
    """The report content store, or `None` when no report content root is configured (WP05 C3).

    `None` is the backward-compatible default: an unset or blank
    `MY_PA_REPORT_CONTENT_ROOT` keeps every report content inline and refuses
    decoded content above the inline threshold, and a `gzip+base64` upload
    whose gunzipped bytes are above it. A configured root is built
    into `FilesystemReportContentStore` with the configured source roots and
    the managed document root, whose constructor refuses to start on an
    unusable root or any overlap -- a misconfiguration the operator must fix,
    never quietly a disabled store. Composed whatever else the runtime
    permits: a `managed_blob` report written through one composition must
    verify and read through every other.
    """
    configured = settings.report_content_root.strip()
    if not configured:
        return None
    with work_engine.begin() as connection:
        source_roots = configured_source_roots(connection)
    managed = settings.managed_document_root.strip()
    return FilesystemReportContentStore(
        Path(configured),
        ReportContentNamespace.CONTENT,
        source_roots=[Path(root) for root in source_roots],
        managed_documents_root=Path(managed) if managed else None,
    )


def report_preservation_store(settings: Settings, work_engine: Engine) -> ReportContentStore | None:
    """The `preservation` namespace of the report content store, or `None` (WP05b B5).

    The same root, constructor and refusals as `report_content_store`, under
    `ReportContentNamespace.PRESERVATION` (admitting only `grprv_` objects).
    `None` when `MY_PA_REPORT_CONTENT_ROOT` is unset: no hold can be placed.
    """
    configured = settings.report_content_root.strip()
    if not configured:
        return None
    with work_engine.begin() as connection:
        source_roots = configured_source_roots(connection)
    managed = settings.managed_document_root.strip()
    return FilesystemReportContentStore(
        Path(configured),
        ReportContentNamespace.PRESERVATION,
        source_roots=[Path(root) for root in source_roots],
        managed_documents_root=Path(managed) if managed else None,
    )


def report_transfer_staging(
    settings: Settings, work_engine: Engine
) -> ReportTransferStaging | None:
    """The transfer staging under the report content root, or `None` (WP06 T13).

    The same root and the same refusals as `report_content_store` (source
    roots, the managed document root, a link or missing root), its chunks
    under the root's constant `transfer` directory. `None` when
    `MY_PA_REPORT_CONTENT_ROOT` is unset: no transfer can be staged.
    """
    configured = settings.report_content_root.strip()
    if not configured:
        return None
    with work_engine.begin() as connection:
        source_roots = configured_source_roots(connection)
    managed = settings.managed_document_root.strip()
    return FilesystemReportTransferStaging(
        Path(configured),
        source_roots=[Path(root) for root in source_roots],
        managed_documents_root=Path(managed) if managed else None,
    )


def files_workspace_store(
    root: Path,
    *,
    source_roots: Sequence[Path],
    managed_roots: Sequence[Path],
    report_roots: Sequence[Path],
    other_roots: Sequence[Path],
    disk_reserve_bytes: int,
    require_read_only_mount: bool,
    sdcr_placement_gate: SDCRPlacementGate | None = None,
) -> FileWorkspaceStore:
    """The one constructor of a files workspace store (contract sections 9 and 18).

    Every workspace root, every `approval` state directory and every apply
    mount is built here, with every overlap root: the constructor refuses to
    start unless the root exists, is a directory and not a link, and neither
    is, contains nor lies inside a configured source, managed-document, report
    content or other workspace root -- and, for an `approval` or `read_only`
    root, unless it is mounted read-only. A misconfiguration the operator must
    fix, never a quietly absent plane.
    """
    return FilesystemFileWorkspaceStore(
        root,
        source_roots=source_roots,
        managed_roots=managed_roots,
        report_roots=report_roots,
        other_roots=other_roots,
        disk_reserve_bytes=disk_reserve_bytes,
        require_read_only_mount=require_read_only_mount,
        sdcr_placement_gate=sdcr_placement_gate,
    )


def files_workspaces(settings: Settings, work_engine: Engine) -> tuple[ComposedFileWorkspace, ...]:
    """The composed workspaces (contract section 18.1), empty when the plane is absent.

    Empty is the plane absent (contract section 9): no workspace configured
    composes no store, serves no `files.*` name and leaves the ChatLLM
    `FILES_WORKSPACE` prerequisite false. The settings reach the stores only
    through `Settings.files_workspace_configs()` and this function.
    """
    configs = settings.files_workspace_configs()
    if not configs:
        return ()
    with work_engine.begin() as connection:
        source_roots = [Path(root) for root in configured_source_roots(connection)]
    managed = settings.managed_document_root.strip()
    report = settings.report_content_root.strip()
    trees = [config.root for config in configs] + [
        config.state_root for config in configs if config.state_root is not None
    ]
    composed: list[ComposedFileWorkspace] = []
    for config in configs:
        sdcr_gate = (
            load_sdcr_gate(
                settings.files_sdcr_policy_file,
                config.root,
                forbidden_roots=[
                    *trees,
                    *source_roots,
                    *([managed] if managed else []),
                    *([report] if report else []),
                ],
            )
            if config.workspace_id == "mcp" and settings.files_sdcr_policy_file.strip()
            else None
        )

        def build(
            root: str,
            *,
            read_only: bool,
            reserve: int,
            placement_guard: SDCRPlacementGate | None = None,
        ) -> FileWorkspaceStore:
            return files_workspace_store(
                Path(root),
                source_roots=source_roots,
                managed_roots=[Path(managed)] if managed else [],
                report_roots=[Path(report)] if report else [],
                other_roots=[Path(tree) for tree in trees if tree != root],
                disk_reserve_bytes=reserve,
                require_read_only_mount=read_only,
                sdcr_placement_gate=placement_guard,
            )

        store = build(
            config.root,
            read_only=config.write_mode.requires_read_only_mount,
            reserve=config.disk_reserve_bytes,
            placement_guard=sdcr_gate,
        )
        staging: FileWorkspaceStore | None = None
        pending: FilePendingChangeStore | None = None
        if config.state_root is not None:
            staging = build(config.state_root, read_only=False, reserve=config.disk_reserve_bytes)
            pending = FilesystemPendingChanges(Path(config.state_root))
        composed.append(
            ComposedFileWorkspace(
                workspace_id=config.workspace_id,
                store=store,
                write_mode=config.write_mode,
                max_upload_bytes=config.max_upload_bytes,
                staging=staging,
                pending=pending,
                max_pending_bytes=config.max_pending_bytes,
                allowed_clients=config.clients,
                sdcr_placement_gate=sdcr_gate,
            )
        )
    return tuple(composed)


def composed_file_workspaces(
    settings: Settings, work_engine: Engine
) -> dict[str, ComposedFileWorkspace]:
    """`workspace_id -> ComposedFileWorkspace` over the composed workspaces (WP-PDI-12).

    For a writer that must know each workspace's write mode as well as its
    primary store; every containment check and overlap refusal composed above
    holds, exactly as for `files_workspace_stores`.
    """
    return {space.workspace_id: space for space in files_workspaces(settings, work_engine)}


def files_workspace_stores(
    settings: Settings, work_engine: Engine
) -> dict[str, FileWorkspaceStore]:
    """`workspace_id -> store` over `files_workspaces`, for the ingestion lifecycle.

    Communications contract section 19 (WP3a): the cycles-plane poll and the
    operator ingestion command read the publications through these stores, so
    each root keeps every containment check and overlap refusal (and the
    `ST_RDONLY` refusal of a `read_only` workspace) composed above. Only the
    primary store of each workspace is exposed: the lifecycle never reaches a
    staging tree or a pending-change store.
    """
    return {space.workspace_id: space.store for space in files_workspaces(settings, work_engine)}


def files_apply_stores(
    settings: Settings, workspaces: Sequence[ComposedFileWorkspace]
) -> dict[str, FileWorkspaceStore]:
    """Contract section 18.5: the apply mounts, for the operator apply command only.

    Each `MY_PA_FILES_APPLY_ROOTS` entry names an `approval` workspace's
    read-write mount, present only in the one-shot apply container. It is built
    by the one store constructor with every overlap root, refused unless it is
    writable and the same directory (device and inode) as that workspace's
    read-only root. Never called by a serving process.
    """
    roots = settings.files_apply_root_map()
    spaces = {space.workspace_id: space for space in workspaces}
    trees = [str(root) for root in roots.values()]
    configs = settings.files_workspace_configs()
    stores: dict[str, FileWorkspaceStore] = {}
    for workspace_id, root in roots.items():
        space = spaces.get(workspace_id)
        if space is None or space.write_mode is not WriteMode.APPROVAL:
            raise FileWorkspaceRootError("an apply root names no approval workspace")
        config = next(config for config in configs if config.workspace_id == workspace_id)
        store = files_workspace_store(
            Path(root),
            source_roots=[],
            managed_roots=[Path(settings.managed_document_root)]
            if settings.managed_document_root.strip()
            else [],
            report_roots=[Path(settings.report_content_root)]
            if settings.report_content_root.strip()
            else [],
            other_roots=[
                *(Path(tree) for tree in trees if tree != root),
                *([] if config.state_root is None else [Path(config.state_root)]),
            ],
            disk_reserve_bytes=config.disk_reserve_bytes,
            require_read_only_mount=False,
            sdcr_placement_gate=(
                load_sdcr_gate(
                    settings.files_sdcr_policy_file,
                    config.root,
                    forbidden_roots=[
                        *trees,
                        *([config.state_root] if config.state_root else []),
                        *(
                            [settings.managed_document_root]
                            if settings.managed_document_root
                            else []
                        ),
                        *([settings.report_content_root] if settings.report_content_root else []),
                    ],
                )
                if workspace_id == "mcp" and settings.files_sdcr_policy_file.strip()
                else None
            ),
        )
        if store.root_identity != space.store.root_identity:
            raise FileWorkspaceRootError(
                "the apply root is not the same directory as the workspace's read-only root"
            )
        if os.statvfs(root).f_flag & os.ST_RDONLY:
            raise FileWorkspaceRootError("the apply root is mounted read-only")
        stores[workspace_id] = store
    return stores


def file_publication_plane(
    settings: Settings, engine: Engine, *, name: str, stopping: Callable[[], bool]
) -> tuple[Callable[[str], int], Engine]:
    """One pass of the `publications` worker plane, and the ledger's engine to dispose.

    For `apps/worker.py` alone, once it has seen that the switch is on.
    """
    workspaces = files_workspaces(settings, engine)
    publications = compose_file_publications(settings, workspaces, audit_engine=engine)
    if publications is None:
        raise ValueError("file publications are not composed")
    work = file_publication_pass(settings, publications, workspaces, name=name, stopping=stopping)
    return work, publications.engine


def files_approval_operator(settings: Settings) -> tuple[FileApprovalOperator, Engine]:
    """The operator's approval service (contract section 18.5) and its engine to dispose.

    Composed by `apps/cli/remote_mcp.py` only. With `MY_PA_FILES_APPLY_ROOTS`
    unset it can list and deny but not approve (`no_apply_root`).
    """
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=30_000)
    audit = SqlAlchemyAuditSink(engine)
    workspaces = files_workspaces(settings, engine)
    standing = (
        DurableRemoteClientStanding(
            connections=engine.begin,
            resource=settings.oauth_audience,
            scopes=frozenset(settings.oauth_scopes.split()),
        )
        if settings.oauth_audience.strip()
        else None
    )

    def unit_of_work() -> UnitOfWork:
        return SqlAlchemyUnitOfWork(engine, audit=audit)

    operator = FileApprovalOperator(
        workspaces=workspaces,
        unit_of_work=unit_of_work,
        publications=file_publication_approvals(
            settings, workspaces, unit_of_work, principal_id=local_principal().principal_id
        ),
        standing=standing,
        remote_writes_enabled=settings.remote_writes_enabled,
        apply_stores=files_apply_stores(settings, workspaces),
    )
    return operator, engine


def _file_workspace_application(
    settings: Settings, work_engine: Engine
) -> FileWorkspaceApplication | None:
    """The `files.*` handlers over the composed workspaces, or `None` with none."""
    workspaces = files_workspaces(settings, work_engine)
    if not workspaces:
        return None
    return FileWorkspaceApplication(
        workspaces=workspaces,
        handle_fetcher=files_handle_fetcher(settings),
        # Contract section 17.5: tickets name their absolute byte-route URL
        # when the remote MCP public host is configured.
        public_origin=(
            f"https://{settings.remote_mcp_public_host.strip()}"
            if settings.remote_mcp_public_host.strip()
            else None
        ),
        browser_downloads=files_browser_downloads(settings),
        approval_ttl_seconds=settings.files_approval_ttl_seconds,
    )


#: Composition notices for the operator (contract section 17.6); never a value.
_COMPOSITION_LOGGER: Final = logging.getLogger("my_pa.bootstrap.files")


def files_browser_download_client_ids(settings: Settings) -> frozenset[str]:
    """Contract section 17.6: the allowlist, or empty when the feature cannot run.

    Empty when unset (the default, feature off), and also when no remote MCP
    public host is configured -- a link needs an absolute https URL -- which is
    a configuration the operator is told about once, on the server log.
    """
    ids = frozenset(
        item.strip()
        for item in settings.files_browser_download_client_ids.split(",")
        if item.strip()
    )
    if ids and not settings.remote_mcp_public_host.strip():
        _COMPOSITION_LOGGER.warning(
            "files browser downloads off: MY_PA_FILES_BROWSER_DOWNLOAD_CLIENT_IDS is set "
            "but MY_PA_REMOTE_MCP_PUBLIC_HOST is not"
        )
        return frozenset()
    return ids


def files_browser_downloads(settings: Settings) -> BrowserDownloads | None:
    """The section 17.6 composition for the handlers, or `None` (feature off)."""
    ids = files_browser_download_client_ids(settings)
    if not ids:
        return None
    return BrowserDownloads(
        client_ids=ids,
        ttl_seconds=settings.files_browser_download_ttl_seconds,
        public_origin=f"https://{settings.remote_mcp_public_host.strip()}",
    )


def files_handle_fetcher(settings: Settings) -> FileHandleFetcher | None:
    """The native file handle fetcher (contract section 17.2), or `None` when no host is allowed.

    `None` fails closed: a `source_file` is refused `file_handle_unsupported`.
    """
    suffixes = tuple(
        suffix.strip()
        for suffix in settings.files_handle_host_suffixes.split(",")
        if suffix.strip()
    )
    if not suffixes:
        return None
    return SafeHandleFetcher(
        HandleFetchPolicy(
            allowed_host_suffixes=suffixes,
            deadline_seconds=float(settings.files_handle_fetch_deadline_seconds),
        )
    )


def report_content_backup_store(
    settings: Settings, work_engine: Engine, location: Path
) -> FilesystemReportContentStore:
    """An operator-designated backup or restore-source report content store (WP05 C7).

    The same constructor and refusals as the live store, and additionally
    clear of the live report content root, so "back up in place" is refused
    by the same overlap check. Requires a configured live root.
    """
    live = report_content_store(settings, work_engine)
    if not isinstance(live, FilesystemReportContentStore):
        raise ReportContentRootError(
            "MY_PA_REPORT_CONTENT_ROOT is unset; there is no report content store "
            "in this process to operate on"
        )
    with work_engine.begin() as connection:
        source_roots = configured_source_roots(connection)
    managed = settings.managed_document_root.strip()
    return FilesystemReportContentStore(
        location,
        ReportContentNamespace.CONTENT,
        source_roots=[Path(root) for root in source_roots],
        managed_documents_root=Path(managed) if managed else None,
        other_roots=[live.root],
    )


def mcp_surface_enabled(
    settings: Settings, work_engine: Engine, principal: Principal | None
) -> bool:
    """Whether the MCP surface serves at all, decided once at composition (WP-28).

    Two independent reasons to answer `False`, and both fail closed:

    * **The kill switch is engaged.** `MY_PA_MCP_SURFACE_DISABLED` is off by
      default and the surface serves; engaging it withdraws the surface from a
      client already using it, without stopping the gateway. `adapters.mcp.server`
      then publishes no tool *and* refuses every `tools/call`.
    * **The bound client is gone or revoked.** `MY_PA_MCP_CLIENT_ID` names a row
      in `knowledge.capture_clients` — WP-10's registry, and the same one
      `revoke_client` writes to. An identifier naming no client, one belonging to
      another Principal, and one that has been revoked are **one answer**, on the
      registry's own rule that "this credential used to work" is exactly what a
      refusal must not disclose. Empty means no client is bound, which is every
      process this build has run so far.

    **Binding is identification, not authentication, and the difference is not
    cosmetic.** stdio carries no credential (`D-30`), so this process presents no
    secret and verifies none; what it does is refuse to serve *as* a client the
    operator has withdrawn. Authenticating an external MCP client needs an ingress
    that carries a credential, which is EXT-07/EXT-08 and does not exist. Nothing
    here should be read as per-client authentication.

    In `entra` mode there is no process principal, so there is no partition to
    look a bound client up in; a bound client is refused rather than resolved
    against a guess. The surface itself is unaffected when nothing is bound.
    """
    if settings.mcp_surface_disabled:
        return False
    bound = settings.mcp_client_id.strip()
    if not bound:
        return True
    if principal is None:
        return False
    with work_engine.connect() as connection:
        held = clients_of(connection, context=capture_context(principal.principal_id))
    return any(client.client_id == bound and client.usable for client in held)


_COMMITTED_CEREMONY_FAILURES: Final = frozenset(
    {"invalid_registration", "user_verification_missing"}
)


def _webauthn_execute(
    engine: Engine,
    *,
    relying_party: WebAuthnRelyingParty | None,
    bff_secret: str,
    clock: Callable[[], datetime] = utc_now,
    require_local_operator: bool = False,
) -> Callable[..., Mapping[str, Any]]:
    """Attestation lookup and ceremony dispatch, composed off the process file."""

    def execute(
        action: str,
        origin: str,
        document: Mapping[str, Any],
        attestation: str | None,
        authorizing_sid: str | None = None,
    ) -> Mapping[str, Any]:
        if relying_party is None:
            raise WebAuthnCeremonyError("backend_unavailable")
        committed_error: WebAuthnCeremonyError | None = None
        result: CeremonyResult | None = None
        with engine.begin() as connection:
            try:
                principal_id = None
                if action in AUTHENTICATED_WEBAUTHN_ACTIONS:
                    if not attestation:
                        raise WebAuthnCeremonyError("unauthenticated")
                    attested = verify_webauthn_attestation(bff_secret, attestation, now=clock())
                    account = UserAccountRepository(connection).get(attested)
                    if account is None:
                        raise WebAuthnCeremonyError("unauthenticated")
                    principal_id = attested
                service = WebAuthnCeremonyService(
                    connection,
                    relying_party,
                    clock=clock,
                    require_local_operator=require_local_operator,
                )
                result = _dispatch_webauthn(
                    service,
                    action,
                    origin,
                    document,
                    principal_id,
                    authorizing_sid,
                )
            except WebAuthnCeremonyError as error:
                if error.code in _COMMITTED_CEREMONY_FAILURES:
                    committed_error = error
                else:
                    raise
        if committed_error is not None:
            raise committed_error
        if result is None:
            raise WebAuthnCeremonyError("invalid_request")
        return _ceremony_response_body(result)

    return execute


def _ceremony_response_body(result: CeremonyResult) -> dict[str, Any]:
    """Loopback JSON for a ceremony outcome, including the raw SID once."""
    body: dict[str, Any] = dict(result.payload)
    if result.recovery_codes is not None:
        body["codes"] = list(result.recovery_codes)
    if result.issued_session is not None:
        body["sessionCreated"] = True
        body["issuedSid"] = result.issued_session.raw_sid
    return body


def _session_service_execute(
    engine: Engine,
    *,
    clock: Callable[[], datetime] = utc_now,
) -> Callable[[str, Mapping[str, Any]], Mapping[str, Any]]:
    """SID resolve/touch/rotate/revoke and synthetic mint on the work engine."""

    def execute(action: str, document: Mapping[str, Any]) -> Mapping[str, Any]:
        now = clock()
        with engine.begin() as connection:
            store = AuthSessionStore(connection)
            accounts = UserAccountRepository(connection)
            if action == "sessions/issue-synthetic":
                key = document.get("key")
                if not isinstance(key, str):
                    raise SessionServiceError("invalid_request")
                claims = SYNTHETIC_CATALOGUE.get(key)
                if claims is None:
                    raise SessionServiceError("invalid_request")
                account = accounts.resolve_or_create(claims, now=now)
                issued = store.create(principal_id=account.principal_id, now=now)
                return {
                    "issuedSid": issued.raw_sid,
                    "principal": session_principal_payload(account),
                }
            sid = document.get("sid")
            if not isinstance(sid, str):
                raise SessionServiceError("unauthenticated")
            if action == "sessions/resolve":
                return _live_principal(accounts, store.resolve(sid, now=now))
            if action == "sessions/touch":
                return _live_principal(accounts, store.touch(sid, now=now))
            if action == "sessions/rotate":
                rotated = store.rotate(sid, now=now)
                if rotated is None:
                    raise SessionServiceError("unauthenticated")
                return {"issuedSid": rotated.raw_sid}
            if action == "sessions/revoke":
                if not store.revoke(sid, now=now):
                    raise SessionServiceError("unauthenticated")
                return {"revoked": True}
            raise SessionServiceError("invalid_request")

    return execute


def _live_principal(accounts: UserAccountRepository, session: AuthSession | None) -> dict[str, Any]:
    if session is None:
        raise SessionServiceError("unauthenticated")
    account = accounts.get(session.principal_id)
    if account is None:
        raise SessionServiceError("unauthenticated")
    return {"principal": session_principal_payload(account)}


def _dispatch_webauthn(
    service: WebAuthnCeremonyService,
    action: str,
    origin: str,
    document: Mapping[str, Any],
    principal_id: UUID | None,
    authorizing_sid: str | None,
) -> CeremonyResult:
    if action == "auth-state":
        return service.auth_state()
    if action == "bootstrap/registration/options":
        return service.bootstrap_registration_options(
            origin=origin, grant=_raw_field(document, "grant")
        )
    if action == "bootstrap/registration/complete":
        credential = document.get("credential")
        if not isinstance(credential, dict):
            raise WebAuthnCeremonyError("invalid_registration")
        label = document.get("label")
        return service.bootstrap_registration_complete(
            origin=origin,
            credential=credential,
            label=label if isinstance(label, str) else None,
        )
    if action == "operator-recovery/registration/options":
        return service.operator_recovery_registration_options(
            origin=origin, grant=_raw_field(document, "grant")
        )
    if action == "operator-recovery/registration/complete":
        credential = document.get("credential")
        if not isinstance(credential, dict):
            raise WebAuthnCeremonyError("invalid_registration")
        label = document.get("label")
        return service.operator_recovery_registration_complete(
            origin=origin,
            credential=credential,
            label=label if isinstance(label, str) else None,
        )
    if action == "registration/options":
        if principal_id is None:
            raise WebAuthnCeremonyError("unauthenticated")
        return service.registration_options(
            principal_id,
            origin=origin,
            grant=_raw_field(document, "grant"),
            authorizing_sid=authorizing_sid,
        )
    if action == "registration/complete":
        if principal_id is None:
            raise WebAuthnCeremonyError("unauthenticated")
        credential = document.get("credential")
        if not isinstance(credential, dict):
            raise WebAuthnCeremonyError("invalid_registration")
        label = document.get("label")
        return service.registration_complete(
            principal_id,
            origin=origin,
            credential=credential,
            label=label if isinstance(label, str) else None,
        )
    if action == "authentication/options":
        return service.authentication_options(origin=origin)
    if action == "authentication/complete":
        credential = document.get("credential")
        if not isinstance(credential, dict):
            raise WebAuthnCeremonyError("invalid_assertion")
        return service.authentication_complete(origin=origin, credential=credential)
    if action == "credentials/list":
        if principal_id is None:
            raise WebAuthnCeremonyError("unauthenticated")
        return service.list_credentials(principal_id)
    if action == "credentials/revoke":
        if principal_id is None:
            raise WebAuthnCeremonyError("unauthenticated")
        return service.revoke_credential(
            principal_id,
            origin=origin,
            credential_id=_b64_field(document, "credentialId"),
            administration_grant=_raw_field(document, "administrationGrant"),
            authorizing_sid=authorizing_sid,
        )
    if action == "recovery/issue":
        if principal_id is None:
            raise WebAuthnCeremonyError("unauthenticated")
        return service.issue_recovery(
            principal_id,
            origin=origin,
            administration_grant=_raw_field(document, "administrationGrant"),
            authorizing_sid=authorizing_sid,
        )
    if action == "recovery/consume":
        presented = document.get("code")
        if not isinstance(presented, str):
            raise WebAuthnCeremonyError("invalid_recovery_code")
        return service.consume_recovery(presented, origin=origin)
    if action == "step-up/options":
        if principal_id is None:
            raise WebAuthnCeremonyError("unauthenticated")
        return service.step_up_options(principal_id, origin=origin)
    if action == "step-up/complete":
        if principal_id is None:
            raise WebAuthnCeremonyError("unauthenticated")
        credential = document.get("credential")
        if not isinstance(credential, dict):
            raise WebAuthnCeremonyError("invalid_assertion")
        return service.step_up_complete(
            principal_id,
            origin=origin,
            credential=credential,
            authorizing_sid=authorizing_sid,
        )
    if action == "sessions/revoke-all":
        if principal_id is None:
            raise WebAuthnCeremonyError("unauthenticated")
        return service.revoke_all_sessions(
            principal_id,
            origin=origin,
            administration_grant=_raw_field(document, "administrationGrant"),
            authorizing_sid=authorizing_sid,
        )
    raise WebAuthnCeremonyError("invalid_request")


def _raw_field(document: Mapping[str, Any], name: str) -> str:
    value = document.get(name)
    if not isinstance(value, str) or not value:
        raise WebAuthnCeremonyError("invalid_request")
    return value


def _b64_field(document: Mapping[str, Any], name: str) -> bytes:
    import base64

    value = document.get(name)
    if not isinstance(value, str) or not value:
        raise WebAuthnCeremonyError("invalid_request")
    padding = "=" * (-len(value) % 4)
    try:
        return base64.urlsafe_b64decode(value + padding)
    except Exception as error:
        raise WebAuthnCeremonyError("invalid_request") from error


def _compose_webauthn_handler(settings: Settings, work_engine: Engine) -> Callable[..., Any]:
    """Wire ceremony and session-service handlers; dispatch by path action."""
    relying_party = settings.webauthn_relying_party()
    ceremony = webauthn_http_handler(
        relying_party=relying_party,
        execute=_webauthn_execute(
            work_engine,
            relying_party=relying_party,
            bff_secret=settings.webauthn_bff_secret,
            require_local_operator=settings.auth_mode is AuthMode.LOCAL_OPERATOR,
        ),
    )
    sessions = session_service_http_handler(
        relying_party=relying_party,
        service_secret=settings.session_service_secret,
        execute=_session_service_execute(work_engine),
        clock=utc_now,
    )
    return dispatch_webauthn_http(session_service=sessions, ceremony=ceremony)


@dataclass(frozen=True, slots=True)
class GatewayRuntime:
    """The application, the principal, and the two engines behind them.

    Both engines are exposed rather than hidden, because the reason there are
    two is a claim that has to be testable: a test that could not reach them
    could only assert that requests succeed, which a lucky ordering also does.
    """

    service: ApplicationService
    #: The one process principal, in `local_operator` mode, and `None` in
    #: `entra` mode — where there is no process principal at all, because every
    #: request carries its own. `None` rather than a leftover local operator, so
    #: a transport composed with the wrong field in the authenticated mode fails
    #: at composition instead of serving every caller as the operator.
    principal: Principal | None
    #: How a request is authenticated, in `entra` mode, and `None` in
    #: `local_operator` mode. Exactly one of this and `principal` is set.
    authenticate: Authenticator | None
    #: How a *remote capture client* is authenticated, and `None` whenever
    #: `MY_PA_REMOTE_INGRESS_ENABLED` is off — which is its default and therefore
    #: the state of every process that has not deliberately turned it on. It is
    #: independent of the two fields above rather than a third alternative to
    #: them: the ingress is a second credential plane and either mode may run
    #: with or without it.
    #:
    #: `None` is not the whole kill switch, only the composition half. The
    #: transport mounts the ingress route unconditionally and refuses inside the
    #: handler when this is `None`, so "disabled" is something a request meets
    #: rather than something a routing table hides.
    remote_client: RemoteClientAuthenticator | None
    apple_authenticate: Callable[[str | None], AppleBridgeIdentity] | None
    apple_control: AppleMachineControl | None
    #: Whether the MCP surface serves at all (WP-28). Decided once at
    #: composition by `mcp_surface_enabled`, which reads the kill switch and the
    #: bound client's state; `apps/gateway.py mcp` passes it straight through and
    #: the transport holds a boolean and no configuration.
    mcp_enabled: bool
    work_engine: Engine
    audit_engine: Engine
    #: Record lineage S4 (contract section 6.3): the Program read engine, built
    #: only while `MY_PA_PROGRAM_REPORTING_ENABLED` is on; `None` otherwise.
    program_read_engine: Engine | None = None
    #: BWFP WP6: the publications' own pool (`bootstrap.file_publications`).
    file_publication_engine: Engine | None = None
    #: HTTP WebAuthn ceremony handler. Composed here so `apps/gateway.py` only
    #: selects the runtime and never maps attested tenant/object identifiers.
    #: Default `None` keeps test constructions that omit ceremony safe.
    webauthn: Callable[..., Any] | None = None
    #: Files workspace (contract section 10): the byte routes' gate, composed
    #: exactly when the files plane is (`MY_PA_FILES_WORKSPACE_ROOT` set, not a
    #: restricted composition) and an OAuth audience is configured. Only the
    #: remote MCP process mounts routes over it; `None` mounts none (404).
    file_transfer: FileTransferGate | None = None

    def close(self) -> None:
        """Release every pool. Safe to call after a failed start."""
        self.work_engine.dispose()
        self.audit_engine.dispose()
        if self.program_read_engine is not None:
            self.program_read_engine.dispose()
        if self.file_publication_engine is not None:
            self.file_publication_engine.dispose()
        # Schedule Scenarios S6-3 (contract section 15.8): the CPM lease engines.
        dispose_lease_engines()

    def run_reenrichment_once(
        self,
        *,
        owner: str,
        at: datetime | None = None,
    ) -> str | None:
        """Claim and settle at most one bounded work item; name the state it reached.

        The one-shot form of the re-enrichment plane, and it is a *delegation*
        rather than a second implementation. Until WP-03 this method built the
        claim and the apply itself and had no caller anywhere in the repository
        (`RI-P3-BLK-001`), which meant the protocol it spelled was never
        executed and could drift from any protocol that later was. It now runs
        the same two steps `infrastructure.jobs.reenrichment` runs in its loop,
        so an operator running one item and the worker running a thousand are
        exercising the same code.

        Returns the terminal state -- `"succeeded"`, `"partial"`, `"stale"` or
        `"failed"` -- or `None` when there was nothing claimable. A boolean
        could not distinguish an item that settled `partial` from one that
        settled `succeeded`, which is exactly the distinction WP-05 exists to
        preserve.
        """
        moment = datetime.now(UTC) if at is None else at
        work = claim_reenrichment_work(self.work_engine, owner=owner, at=moment)
        if work is None:
            return None
        state, _outcome = settle_reenrichment_work(self.work_engine, work, owner=owner, at=moment)
        return state

    def observe_reenrichment_versions(
        self,
        *,
        principal_id: str,
        cause: str,
        at: datetime | None = None,
    ) -> tuple[ReenrichmentWork, ...]:
        """Observe server-owned versions and register only real advances."""
        moment = datetime.now(UTC) if at is None else at
        with self.work_engine.begin() as connection:
            return _observe_reenrichment_versions(
                connection,
                principal_id=principal_id,
                cause=cause,
                at=moment,
            )

    def observe_authenticated_principal(
        self,
        principal: Principal,
        *,
        cause: str,
        at: datetime | None = None,
    ) -> tuple[ReenrichmentWork, ...]:
        """Observe versions for exactly one identity established by authentication."""
        if not principal.authenticated:
            raise TokenClaimsError("an authenticated Principal is required; access is denied")
        return self.observe_reenrichment_versions(
            principal_id=principal.principal_id,
            cause=cause,
            at=at,
        )


def _program_read_factory(engine: Engine) -> Callable[[], ProgramReadUnitOfWork]:
    """The Program read unit of work on `engine`, built per invocation (S4 6.3)."""

    def program_read_unit_of_work() -> ProgramReadUnitOfWork:
        return SqlAlchemyProgramReadUnitOfWork(engine)

    return program_read_unit_of_work


def standup_signal_sessions(
    engine: Engine,
    *,
    mention_exclude: frozenset[str] = frozenset(),
    crowded_organization_persons: int = 2,
) -> Callable[[], AbstractContextManager[SqlStandupSignalStore]]:
    """WP-SUS-2: one transaction per call over the standup signal tables.

    WP-ELR-2b: the pack's name checks apply the entity link pass's mention
    exclusions (`MY_PA_ENTITY_LINKS_MENTION_EXCLUDE`, crowded organizations).
    """

    @contextmanager
    def session() -> Iterator[SqlStandupSignalStore]:
        with engine.begin() as connection:
            yield SqlStandupSignalStore(
                connection,
                mention_exclude=mention_exclude,
                crowded_organization_persons=crowded_organization_persons,
            )

    return session


def notebook_read_sessions(
    engine: Engine,
) -> Callable[[], AbstractContextManager[SqlNotebookReadStore]]:
    """WP-RMNT-1: one transaction per call over the notebook read tables."""

    @contextmanager
    def session() -> Iterator[SqlNotebookReadStore]:
        with engine.begin() as connection:
            yield SqlNotebookReadStore(connection)

    return session


def build_gateway_runtime(
    settings: Settings,
    *,
    data_engine: Engine | None = None,
    independent_audit_engine: Engine | None = None,
    controls_engine: Engine | None = None,
    permit_reenrichment: bool = True,
    permit_managed_documents: bool = True,
) -> GatewayRuntime:
    """Compose the gateway from validated configuration.

    Two engines against the same database, for the reason the module docstring
    derives. The unit of work is built per invocation, as `ApplicationService`
    requires: one transaction per request, never a shared open one.
    Restricted MCP compositions explicitly suppress re-enrichment and managed
    storage construction; both remain enabled for existing callers by default.
    """
    if data_engine is not None:
        if independent_audit_engine is None or controls_engine is None:
            raise ValueError("injected data engine requires separate audit and control paths")
        if (
            data_engine is independent_audit_engine
            or data_engine is controls_engine
            or data_engine.pool is independent_audit_engine.pool
            or data_engine.pool is controls_engine.pool
        ):
            raise ValueError(
                "injected data engine requires independent audit and control engines and pools"
            )
    work_engine = (
        data_engine
        if data_engine is not None
        else create_database_engine(settings.parsed_database_url(), statement_timeout_ms=30_000)
    )
    control_engine = controls_engine if controls_engine is not None else work_engine
    audit_engine = (
        independent_audit_engine
        if independent_audit_engine is not None
        else create_database_engine(settings.parsed_database_url(), statement_timeout_ms=30_000)
    )
    audit = SqlAlchemyAuditSink(audit_engine)
    # Record lineage S4 (contract section 6.3): the third engine, for Program
    # reads only, and only while the switch is on. The S3 per-statement budget
    # (2 s) and a 1 s checkout timeout (R4-F22).
    #
    # Never in a restricted composition: an injected `data_engine` is a fixed
    # MCP database role (`bootstrap.mcp_database_profiles`), and this engine,
    # built from the configured URL, would read with the broader configured
    # credentials. No MCP profile ceiling admits a Program read or
    # `reports.commit`, and `intelligence_*` objects are protected from the MCP
    # roles (`infrastructure.database.mcp_object_grants`), so the composition
    # withholds the 2 Program reads and the commit recompute records
    # `not_attempted` (no Program read factory) instead of injecting a third
    # restricted engine.
    program_read_engine = (
        create_database_engine(
            settings.parsed_database_url(), statement_timeout_ms=2000, pool_timeout_seconds=1
        )
        if settings.program_reporting_enabled and data_engine is None
        else None
    )
    program_read_unit_of_work = (
        None if program_read_engine is None else _program_read_factory(program_read_engine)
    )

    # CPM Workbench S5b-2 (worker contract section 3.1): the Schedule unit of
    # work, composed only while `MY_PA_SCHEDULE_ENABLED` is on and never in a
    # restricted composition -- an injected `data_engine` is a fixed MCP
    # database role, and no MCP role holds a privilege on the CPM tables
    # (S5b-1 section 4.11), so the factory would only fail there.
    def schedule_factory() -> ScheduleUnitOfWork:
        return SqlAlchemyScheduleUnitOfWork(work_engine)

    schedule_unit_of_work: Callable[[], ScheduleUnitOfWork] | None = (
        schedule_factory if settings.schedule_enabled and data_engine is None else None
    )

    # P6 XER import S7-4a (schedule XER import contract section 10.2): the P6
    # unit of work beside it, on the same condition (the S5 reads serve P6
    # publications through it whatever the P6 switch says), never in a
    # restricted composition -- no MCP database role holds a privilege on the
    # P6 tables.
    def schedule_p6_factory() -> ScheduleP6UnitOfWork:
        return SqlAlchemyScheduleP6UnitOfWork(work_engine)

    schedule_p6_unit_of_work: Callable[[], ScheduleP6UnitOfWork] | None = (
        schedule_p6_factory if schedule_unit_of_work is not None else None
    )

    # Schedule Scenarios S6-3 (schedule-scenarios contract section 15.8): the plane
    # unit of work and the CPM runner (the work engine bound to the leased
    # compute), composed only while the plane is effective -- both switches on
    # and no restricted `data_engine`. This module is the only one (with
    # `apps/worker.py` reaching the jobs module) that imports the plane
    # persistence; the application reaches it through these two ports.
    scenario_plane_effective = (
        settings.schedule_enabled and settings.schedule_scenarios_enabled and data_engine is None
    )

    def scenario_factory() -> ScenarioUnitOfWork:
        return SqlAlchemyScenarioUnitOfWork(work_engine)

    scenario_unit_of_work: Callable[[], ScenarioUnitOfWork] | None = (
        scenario_factory if scenario_plane_effective else None
    )
    scenario_cpm_runner: ScenarioCpmRunner | None = (
        functools.partial(compute_and_store_cpm_run, work_engine)
        if scenario_plane_effective
        else None
    )
    scenario_record_builders = (
        ScenarioRecordBuilders(new_version=new_scenario_version, new_output=new_scenario_output)
        if scenario_plane_effective
        else None
    )

    # The same conjunction `ApplicationService.available_capabilities` applies,
    # spelled once here so the review surface turns on with the plane's own
    # capability names rather than separately. A memory binds its subject to an
    # Entity, so the memory switch alone does not compose the plane — and a
    # review surface that offered a memory case in a build whose
    # `relationship_memory.` names are withheld would be the one route into the
    # plane that the manifest denies exists.
    relationship_memory_composed = (
        settings.relationship_intelligence_enabled and settings.relationship_memory_enabled
    )

    def unit_of_work() -> UnitOfWork:
        return SqlAlchemyUnitOfWork(
            work_engine,
            audit=audit,
            relationship_memory_enabled=relationship_memory_composed,
            # The Entity half of the Review surface, and it is the same one
            # switch `ApplicationService` is given below rather than a
            # conjunction: an Entity proposal's subject is an entity of this
            # plane and nothing else, so the plane's own flag is the whole
            # composition. Until `WP-RI-B-07` this argument was not passed at
            # all, so `_Reviews` defaulted closed and `review.list` returned no
            # Entity case in any real build however the flag was set — a silent
            # failure rather than a loud one, which is why
            # `tests/contract/test_review_capabilities.py` now proves the wiring
            # end to end through `build_gateway_runtime` instead of by reading
            # this line.
            relationship_intelligence_enabled=settings.relationship_intelligence_enabled,
            goodnotes_pull_enabled=settings.goodnotes_pull_enabled,
            # CPM Workbench S5b-2 (contract section 3.2): the worker-health read
            # names `schedule` exactly when the Schedule factory is composed.
            schedule_enabled=schedule_unit_of_work is not None,
        )

    def task_management_unit_of_work() -> SqlAlchemyTaskManagementUnitOfWork:
        return SqlAlchemyTaskManagementUnitOfWork(work_engine)

    def commitment_management_unit_of_work() -> SqlAlchemyCommitmentManagementUnitOfWork:
        return SqlAlchemyCommitmentManagementUnitOfWork(work_engine)

    def constraint_management_unit_of_work() -> SqlAlchemyConstraintManagementUnitOfWork:
        # PC-CM-IMP-WP04. Unconditional, exactly as the two factories above are:
        # there is no settings flag that withholds the Constraint read plane, so
        # a composed gateway always serves the six reads and
        # `available_capabilities` has no gate to apply. The unit of work is
        # built per invocation, as `ApplicationService` requires -- one
        # transaction per request, never a shared open one.
        return SqlAlchemyConstraintManagementUnitOfWork(work_engine)

    entra = settings.auth_mode is AuthMode.ENTRA
    principal = None if entra else local_principal()
    producer_origins = relationship_producer_origins(principal)

    class _NoRemoteHost:
        def __getattr__(self, name: str) -> Any:  # noqa: ANN401 - refusing protocol sentinel
            raise RuntimeError(f"remote Apple control cannot call a local host: {name}")

    class _NoProposals:
        def open_review_proposals(self, version_ids: tuple[str, ...]) -> tuple[str, ...]:
            del version_ids
            return ()

    def apple_controller(store: Any) -> NativeSourceController:  # noqa: ANN401 - callback protocol
        return NativeSourceController(
            store=store, host=_NoRemoteHost(), audit=audit, proposals=_NoProposals()
        )

    apple_control = (
        SqlAppleMachineControl(work_engine, apple_controller)
        if settings.apple_ingress_enabled
        else None
    )
    # Files workspace (contract section 9): composed only when
    # `MY_PA_FILES_WORKSPACE_ROOT` is set and never in a restricted composition
    # -- an injected `data_engine` is a fixed MCP database role holding no
    # privilege on the files plane tables.
    file_workspace = (
        _file_workspace_application(settings, work_engine) if data_engine is None else None
    )
    # BWFP WP6: `None` while its switch is off.
    file_publications = (
        None
        if file_workspace is None
        else compose_file_publications(
            settings, file_workspace.workspaces, audit_engine=audit_engine
        )
    )
    runtime = GatewayRuntime(
        service=ApplicationService(
            unit_of_work=unit_of_work,
            limits=settings.effective_limits(),
            managed_store=(
                managed_byte_store(settings, work_engine) if permit_managed_documents else None
            ),
            task_management_unit_of_work=task_management_unit_of_work,
            commitment_management_unit_of_work=commitment_management_unit_of_work,
            constraint_management_unit_of_work=constraint_management_unit_of_work,
            relationship_intelligence_enabled=settings.relationship_intelligence_enabled,
            relationship_intelligence_writes_enabled=(
                settings.relationship_intelligence_writes_enabled
            ),
            relationship_memory_enabled=settings.relationship_memory_enabled,
            # KLP-WP-03. `Settings._check` already refuses the switch without the
            # entity plane; the conjunction is restated so a hand-built settings
            # object cannot compose the Knowledge plane alone.
            knowledge_assertions_enabled=(
                settings.knowledge_assertions_enabled and settings.relationship_intelligence_enabled
            ),
            # Record lineage S1 (contract section 7.5): its own switch, no other.
            lineage_enabled=settings.lineage_enabled,
            # Record lineage S3 (contract section 7.7): the backfill sub-switch,
            # which the service conjoins with the lineage switch.
            lineage_backfill_enabled=settings.lineage_backfill_enabled,
            # Record lineage S4 (contract section 7.6): the Program-reporting
            # sub-switch, conjoined with the lineage switch by the service, and
            # the Program read factory on its own pool (`None` when off).
            program_reporting_enabled=settings.program_reporting_enabled,
            program_read_unit_of_work=program_read_unit_of_work,
            # CPM Workbench S5b-2 (contract section 3.1): its own switch and the
            # Schedule factory composed above (`None` when off or restricted).
            schedule_enabled=settings.schedule_enabled,
            schedule_unit_of_work=schedule_unit_of_work,
            # P6 XER import S7-4a (contract section 10.2): the P6 switch -- never in
            # a restricted composition -- the P6 unit of work composed above, and
            # the section 7.7 limits (the quota is the operator's setting).
            schedule_p6_enabled=settings.schedule_p6_enabled and data_engine is None,
            schedule_p6_unit_of_work=schedule_p6_unit_of_work,
            schedule_p6_limits=P6AdmissionLimits(
                snapshot_quota_bytes=settings.schedule_p6_snapshot_quota_bytes,
                imports_per_hour=MAX_P6_IMPORTS_PER_HOUR,
                imports_per_day=MAX_P6_IMPORTS_PER_DAY,
            ),
            # Schedule Scenarios S6-3 (contract section 15.8): the plane switch and
            # the 3 plane ports composed above (`None` unless effective).
            schedule_scenarios_enabled=settings.schedule_scenarios_enabled,
            scenario_unit_of_work=scenario_unit_of_work,
            scenario_cpm_runner=scenario_cpm_runner,
            scenario_record_builders=scenario_record_builders,
            # KLP-WP-04 (R6 section 6.1): the second service gate's allowlist.
            knowledge_discovery_client_ids=settings.knowledge_discovery_oauth_client_id_set(),
            # KLP-WP-04 slice C (R6 section 3.2): the operator-review allowlist the
            # Knowledge `review.decide` authority derivation reads.
            knowledge_operator_review_client_ids=(
                settings.knowledge_operator_review_oauth_client_id_set()
            ),
            # KLP Step 8: the Knowledge Manager allowlist, the one server-owned source
            # both the submit/checkpoint gate and the Review authority derivation read.
            knowledge_manager_client_ids=settings.knowledge_manager_oauth_client_id_set(),
            # KLP-WP-04 slice B3 (R6 section 7): the checkpoint seal. `Settings._check`
            # requires the key whenever the discovery or manager list binds a client;
            # without one the service refuses every checkpoint.
            knowledge_checkpoint_signing_key=(
                settings.knowledge_checkpoint_signing_key.encode("utf-8")
                if settings.knowledge_discovery_oauth_client_id_set()
                or settings.knowledge_manager_oauth_client_id_set()
                else None
            ),
            knowledge_checkpoint_seal_version=settings.knowledge_checkpoint_seal_version,
            relationship_identity_correction_enabled=(
                settings.relationship_identity_correction_enabled
            ),
            relationship_reenrichment_enabled=(
                permit_reenrichment
                and settings.relationship_intelligence_enabled
                and settings.relationship_intelligence_writes_enabled
            ),
            producer_origins=producer_origins,
            goodnotes_canonical_semantic_writes_enabled=any(
                rollout_stage_permits(stage, "canonical_writes")
                for stage in allowed_activation_steps(settings)
            ),
            goodnotes_pull_enabled=settings.goodnotes_pull_enabled,
            goodnotes_pull_cursor_signing_key=(
                settings.goodnotes_pull_cursor_signing_key.encode("utf-8")
                if settings.goodnotes_pull_enabled
                else None
            ),
            goodnotes_pull_assignment_lease_seconds=(
                settings.goodnotes_pull_assignment_lease_seconds
            ),
            # WP05 C3: the report content store (`None` when no root is
            # configured) and the inline threshold settings validated.
            report_content_store=report_content_store(settings, work_engine),
            report_content_inline_max_bytes=settings.report_content_inline_max_bytes,
            # WP05b H4: the same root's `preservation` namespace, where a hold
            # placement seals its copy (`None` when no root: placement refused).
            report_preservation_store=report_preservation_store(settings, work_engine),
            # WP06 T13/T14: the same root's `transfer` staging (`None` when no
            # root: the four transfer uploads are withheld).
            report_transfer_staging=report_transfer_staging(settings, work_engine),
            # Files workspace (contract section 9): composed above.
            file_workspace=file_workspace,
            file_publications=None if file_publications is None else file_publications.operations,
            # Communications intelligence WP4-S5 (contract section 16, ruling
            # D7): the read switch, never in a restricted composition -- an
            # injected `data_engine` is a fixed MCP database role holding no
            # privilege on the communications tables -- and the identifier read
            # version (rulings D3, R10).
            communications_enabled=settings.communications_enabled and data_engine is None,
            communications_identifier_version=settings.communications_identifier_version,
            # WP5-2 V2-2: the automated senders `meetings.context.read` demotes.
            communications_automated_senders=settings.communications_automated_sender_addresses(),
            # Project-report reads WP4P-S4 (design section 2.9): the read switch,
            # never in a restricted composition -- an injected `data_engine` is a
            # fixed MCP database role holding no privilege on the project-report
            # tables (the WP3P revision grants it nothing).
            project_reports_enabled=settings.project_reports_enabled and data_engine is None,
            # PREPLOOP WP1: the transcript source of `meetings.transcript.attach`
            # (empty is the attach off) and the Meetings folder inside it.
            meeting_transcripts_workspace_id=settings.meeting_transcripts_workspace_id or None,
            meeting_transcripts_prefix=settings.meeting_transcripts_prefix,
            # WP-LMR-2: the local model and the read-only vector index, only while
            # `MY_PA_LOCAL_MODEL_ENABLED` is on and never in a restricted
            # composition (an injected `data_engine` is a fixed MCP database role
            # holding no privilege on the index or its sources). Absent, the
            # search answers `unavailable`.
            local_model=(
                local_model(settings, for_queries=True)
                if settings.local_model_enabled and data_engine is None
                else None
            ),
            local_model_embed_model=settings.local_model_embed_model,
            # WP-PDI-4: semantic passage scoring, only with the local model above and
            # never in a restricted composition (no privilege on the vector index).
            pdi_semantic_enabled=pdi_semantic_composed(
                settings, restricted=data_engine is not None
            ),
            # WP-PDI-6: project documents in semantic search, context and prep.
            pdi_context_enabled=settings.pdi_context_enabled,
            # EIX-2: the enrichment switch, which only tells a register file's
            # enrichment `off` from `pending` (stored enrichment is read either way).
            pdi_enrichment_enabled=settings.pdi_enrichment_enabled,
            # EIX-1b: the serving gates of the enrichment reads.
            pdi_enrichment_serving=ServingPolicy.parse(
                settings.pdi_enrichment_serve_families,
                settings.pdi_enrichment_serve_kinds,
                settings.pdi_enrichment_serve_summary_families,
            ),
            semantic_index=(
                index_reader(work_engine)
                if settings.local_model_enabled and data_engine is None
                else None
            ),
            # WP-SUS-2: the standup signal tables, never in a restricted composition
            # (an injected `data_engine` holds no privilege on them). Absent, the
            # three `standup_signals.*` names answer `unavailable`.
            standup_signals=(
                standup_signal_sessions(
                    work_engine,
                    mention_exclude=settings.entity_links_mention_exclude_ids,
                    crowded_organization_persons=settings.entity_links_crowded_organization_persons,
                )
                if data_engine is None
                else None
            ),
            # WP-RMNT-1: the notebook read tables, never in a restricted
            # composition. Absent, the three `notebooks.transcription.*` names
            # answer `unavailable`.
            notebook_reads=notebook_read_sessions(work_engine) if data_engine is None else None,
            # PREPLOOP WP2/WP3: the client -> prep platform map, and the judge
            # model whose extraction ledger rows the planner reads (it never
            # calls the judge; the cycles plane's `prep_extraction` step does).
            local_model_judge_model=settings.local_model_judge_model,
            prep_client_platforms=parse_client_platforms(settings.prep_client_platforms),
            prep_extraction_enabled=(
                settings.prep_extraction_enabled and settings.local_model_enabled
            ),
            # PREPLOOP WP4: the review deadline (sealing and closure) and the
            # reviewer lease lifetime.
            prep_review_deadline_hours=settings.prep_review_deadline_hours,
            prep_review_lease_minutes=settings.prep_review_lease_minutes,
            prep_review_self_platforms=parse_self_review_platforms(
                settings.prep_review_self_platforms
            ),
            prep_lessons_apply=settings.prep_lessons_apply,
            citation_enforcement=settings.citation_enforcement,
        ),
        principal=principal,
        authenticate=entra_authenticator(settings, control_engine) if entra else None,
        # Composed only when the operator turned the ingress on. There is no
        # `or`, no fallback and no third state: an unset variable produces
        # `False` and `False` produces `None`, so a process that was never
        # configured for remote capture cannot serve it.
        remote_client=(
            remote_client_authenticator(settings, control_engine)
            if settings.remote_ingress_enabled
            else None
        ),
        apple_authenticate=(
            (lambda header: authenticate_apple_bridge_credential(control_engine, header))
            if settings.apple_ingress_enabled
            else None
        ),
        apple_control=apple_control,
        mcp_enabled=mcp_surface_enabled(settings, control_engine, principal),
        work_engine=work_engine,
        audit_engine=audit_engine,
        program_read_engine=program_read_engine,
        file_publication_engine=None if file_publications is None else file_publications.engine,
        webauthn=_compose_webauthn_handler(settings, control_engine),
    )
    if file_workspace is None or not settings.oauth_audience.strip():
        return runtime
    # Contract section 10: the byte routes share the handlers' store and unit of
    # work, and re-read the ticket's client on the control engine per request.
    return replace(
        runtime,
        file_transfer=FileTransferGate(
            service=runtime.service,
            workspaces=file_workspace.workspaces,
            unit_of_work=unit_of_work,
            standing=DurableRemoteClientStanding(
                connections=control_engine.begin,
                resource=settings.oauth_audience,
                scopes=frozenset(settings.oauth_scopes.split()),
            ),
            remote_writes_enabled=settings.remote_writes_enabled,
            browser_client_ids=files_browser_download_client_ids(settings),
            publications=None if file_publications is None else file_publications.staging,
        ),
    )
