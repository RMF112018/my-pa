"""The files byte routes' application half (files-workspace contract sections 7, 8, 10).

`adapters/http/files_transfer.py` carries HTTP; every decision about a byte
request is made here, synchronously, off the event loop:

- **Authentication.** The token is only an exact `Authorization: Bearer
  gfwtk_…` (`ticket_token_from_authorization`), the path id must be an id of
  the route's kind, and the ticket is the row `authenticate_ticket` opens
  (digest only, constant time, usable now, the route's kind). Every miss is
  the one `ticket_invalid`. A ticket bound to a local caller
  (`local_principal:…`) is not usable at these remote routes: `ticket_invalid`.
- **Grant re-check, every request.** `RemoteClientStandingReader` re-reads
  the client the ticket names durably: remote access on, the client enabled
  and not revoked, the Principal still the ticket's owner, an active grant for
  the capability that *issued* the ticket (`files.upload.begin`,
  `files.download.begin`) under its purpose, and for uploads writes allowed
  (client, global, and this process's `MY_PA_REMOTE_WRITES_ENABLED`). Any miss
  is `DeniedError` (HTTP 403), so a revocation takes effect on the next request.
- **Resource reads** (contract section 17.3): `authenticate_resource` opens a
  download ticket by id for an authenticated `/mcp` request -- no ticket token
  -- only when the ticket is the request's Principal's, issued to the same
  OAuth client (constant-time compare of the derived client reference), of this
  workspace and usable now; then the same standing re-check. Every miss is the
  one `ticket_invalid`, so another client's ticket and an unknown id are alike.
- **Browser links** (contract section 17.6): `authenticate_browser` opens the
  single-use link row by its id and the `gfwbd_` token's domain-separated
  digest (constant time), then the same standing re-check plus the client still
  in the browser allowlist; `consume_browser` settles it after a completed GET.
  Every miss is one refusal the route renders as its undistinguished 404.
- **Short transactions.** Authentication is one unit of work, the body is
  streamed with none open, and the offset CAS is a second one.
- **Finalize** is `files.upload.finalize` through `ApplicationService.invoke`
  with the ticket's owner, `REMOTE_CLIENT`, the client's OAuth id and its
  freshly read grants -- the same `authorize` audit, CAS and refusals as the MCP
  tool. Its idempotency key is derived from the upload id
  (`files-route-finalize:<upload id>`). A completing PATCH retried after that
  finalize committed does not reach it: the ticket is closed, so the retry is
  401 `ticket_invalid` and the caller verifies with `files.stat` (contract
  section 10.1).

- **Bulk publication tickets** (BWFP WP3) use the same upload route, token and
  standing re-check, and are told apart by their id. `FilePublicationStaging`
  says which item one may write to, on every request and every few seconds while
  a body streams; the bytes only ever reach private staging, and the completing
  PATCH stages the item instead of finalizing a file. Without a composed
  `publications` such a ticket is `ticket_invalid`.

Refusals are the domain's `FilesRefusal` (a section 7 token), `FilesArgumentError`
(a malformed header), `RangeNotSatisfiableError`, `DeniedError`, or the store's
`FileWorkspaceUnavailableError`; none names a path, a token or a body byte.
"""

from __future__ import annotations

import hmac
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Final

from my_pa.application.commands import FinalizeFileUpload
from my_pa.application.errors import DeniedError
from my_pa.application.file_publication import PublicationUpload
from my_pa.application.file_publication_staging import FilePublicationStaging
from my_pa.application.file_workspace import ComposedFileWorkspace
from my_pa.application.service import ApplicationService
from my_pa.contracts.ports import (
    FileTransferKind,
    FileTransferRecord,
    FileTransferState,
    FileWorkspaceReader,
    FileWorkspaceStore,
    RemoteClientStanding,
    RemoteClientStandingReader,
    UnitOfWork,
)
from my_pa.contracts.v1.envelope import RequestMetadata, ResponseEnvelope
from my_pa.domain.capture.submission import CaptureTransport
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.publication_ledger import parse_publication_ticket_id
from my_pa.domain.files.transfer import (
    DOWNLOAD_ID_PREFIX,
    UPLOAD_ID_PREFIX,
    UploadCompletion,
    check_upload_offset,
    parse_browser_link,
    parse_file_id,
    ticket_token_digest,
    ticket_token_from_authorization,
)
from my_pa.domain.files.vocabulary import MAX_UPLOAD_BYTES, MAX_UPLOAD_CHUNK_BYTES, FilesReason
from my_pa.domain.identity.operation import Capability
from my_pa.domain.identity.principal import Principal, PrincipalKind
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.reports.creator import CreatorKind, derive_creator
from my_pa.domain.reports.transfer import client_ref_of
from my_pa.domain.source.registry import issue_identifier

__all__ = [
    "FINALIZE_KEY_PREFIX",
    "FileTransferAccess",
    "FileTransferGate",
    "UploadOffsetMismatch",
]

#: The idempotency key of a route finalize: this prefix and the upload id
#: (at most 6 + 64 characters, well under the 128-character key bound).
FINALIZE_KEY_PREFIX: Final = "files-route-finalize:"
_REMOTE_CLIENT_REF: Final = f"{CreatorKind.REMOTE_CLIENT.value}:"

#: The capability that issued each kind of ticket, and its one purpose.
_ISSUER: Final = {
    FileTransferKind.UPLOAD: (Capability.FILES_UPLOAD_BEGIN, Purpose.FILE_WORKSPACE_AUTHORING),
    FileTransferKind.DOWNLOAD: (Capability.FILES_DOWNLOAD_BEGIN, Purpose.FILE_WORKSPACE_READ),
}
_PREFIX: Final = {
    FileTransferKind.UPLOAD: UPLOAD_ID_PREFIX,
    FileTransferKind.DOWNLOAD: DOWNLOAD_ID_PREFIX,
}


class UploadOffsetMismatch(FilesRefusal):
    """`offset_mismatch`, carrying the staged offset the response must name."""

    def __init__(self, current: int) -> None:
        super().__init__("Upload-Offset", FilesReason.OFFSET_MISMATCH)
        self.current = current


@dataclass(frozen=True, slots=True)
class FileTransferAccess:
    """One authenticated byte request: the ticket and its client's fresh standing."""

    ticket: FileTransferRecord
    standing: RemoteClientStanding = field(repr=False)
    #: The publication item this ticket stages; `None` for a single-file ticket.
    publication: PublicationUpload | None = None

    @property
    def staged_upload_id(self) -> str:
        """The staged object's own id, which a publication's ticket id only names."""
        held = self.publication
        return self.ticket.transfer_id if held is None else held.staged_upload_id

    @property
    def principal(self) -> Principal:
        return Principal(
            principal_id=self.ticket.owner_principal_id,
            kind=PrincipalKind.OPERATOR,
            authenticated=True,
        )


def _ticket_invalid() -> FilesRefusal:
    return FilesRefusal("ticket", FilesReason.TICKET_INVALID)


class FileTransferGate:
    """Authenticate, re-check and serve one byte request (see the module docstring)."""

    def __init__(
        self,
        *,
        service: ApplicationService,
        unit_of_work: Callable[[], UnitOfWork],
        standing: RemoteClientStandingReader,
        remote_writes_enabled: bool,
        store: FileWorkspaceStore | None = None,
        workspace_id: str = "mcp",
        max_upload_bytes: int = MAX_UPLOAD_BYTES,
        workspaces: Sequence[ComposedFileWorkspace] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        browser_client_ids: frozenset[str] = frozenset(),
        publications: FilePublicationStaging | None = None,
        stream_recheck_seconds: float = 5.0,
    ) -> None:
        #: `None` is bulk publication off.
        self._publications: Final = publications
        self._stream_recheck: Final = stream_recheck_seconds
        self._service = service
        if workspaces is None:
            if store is None:
                raise ValueError("a store or the composed workspaces are required")
            workspaces = (
                ComposedFileWorkspace(
                    workspace_id=workspace_id, store=store, max_upload_bytes=max_upload_bytes
                ),
            )
        elif store is not None:
            raise ValueError("name either one store or the composed workspaces")
        #: Contract section 18: each ticket is served by its own workspace.
        self._spaces: Final[Mapping[str, ComposedFileWorkspace]] = {
            space.workspace_id: space for space in workspaces
        }
        self._unit_of_work = unit_of_work
        self._standing = standing
        self._remote_writes_enabled: Final = remote_writes_enabled
        self._clock = clock
        #: Section 17.6: empty is the browser route off.
        self.browser_client_ids: Final = browser_client_ids

    # ---- authentication ---------------------------------------------------------

    @staticmethod
    def parse_id(kind: FileTransferKind, path_id: object) -> str | None:
        """The path id if it is an id of `kind`'s prefix, else `None`."""
        return parse_file_id(path_id, _PREFIX[kind])

    def authenticate(
        self, kind: FileTransferKind, path_id: object, authorization: object
    ) -> FileTransferAccess:
        """The ticket the request's token opens for this id, and its client's standing."""
        transfer_id = self.parse_id(kind, path_id)
        token = ticket_token_from_authorization(authorization)
        digest = None if token is None else ticket_token_digest(token)
        if transfer_id is None or digest is None:
            raise _ticket_invalid()
        now = self._clock()
        with self._unit_of_work() as unit_of_work:
            ticket = unit_of_work.file_workspace.authenticate_ticket(
                transfer_id, digest, kind=kind, now=now
            )
        if (
            ticket is None
            or ticket.transfer_id != transfer_id
            or ticket.workspace_id not in self._spaces
            or not ticket.client_ref.startswith(_REMOTE_CLIENT_REF)
        ):
            raise _ticket_invalid()
        return self._admitted(kind, ticket, now)

    def _admitted(
        self, kind: FileTransferKind, ticket: FileTransferRecord, now: datetime
    ) -> FileTransferAccess:
        """The client's standing and, for a publication's ticket, the item it stages."""
        if parse_publication_ticket_id(ticket.transfer_id) is None:
            return self._standing_checked(kind, ticket, now)
        upload = (
            None
            if self._publications is None
            else self._publications.upload(
                ticket.owner_principal_id, ticket.client_ref, ticket.transfer_id
            )
        )
        if upload is None or upload.workspace_id != ticket.workspace_id:
            raise _ticket_invalid()
        return replace(self._standing_checked(kind, ticket, now), publication=upload)

    def authenticate_resource(
        self, path_id: object, *, principal_id: str, oauth_client_id: str | None
    ) -> FileTransferAccess:
        """A download ticket read as an MCP resource by the client it was issued to."""
        transfer_id = self.parse_id(FileTransferKind.DOWNLOAD, path_id)
        if transfer_id is None or not oauth_client_id:
            raise _ticket_invalid()
        client_ref = client_ref_of(derive_creator(CreatorKind.REMOTE_CLIENT, oauth_client_id))
        now = self._clock()
        with self._unit_of_work() as unit_of_work:
            ticket = unit_of_work.file_workspace.get_transfer(
                transfer_id, principal_id=principal_id
            )
        if (
            ticket is None
            or ticket.transfer_id != transfer_id
            or ticket.kind is not FileTransferKind.DOWNLOAD
            or ticket.workspace_id not in self._spaces
            or not ticket.usable_at(now)
            or not hmac.compare_digest(ticket.client_ref.encode(), client_ref.encode())
        ):
            raise _ticket_invalid()
        return self._standing_checked(FileTransferKind.DOWNLOAD, ticket, now)

    def authenticate_browser(self, segment: object) -> FileTransferAccess:
        """A browser link's row, its client's fresh standing, and the allowlist (17.6)."""
        parsed = parse_browser_link(segment)
        if parsed is None or not self.browser_client_ids:
            raise _ticket_invalid()
        download_id, digest = parsed
        now = self._clock()
        with self._unit_of_work() as unit_of_work:
            ticket = unit_of_work.file_workspace.authenticate_ticket(
                download_id, digest, kind=FileTransferKind.DOWNLOAD, now=now
            )
        if (
            ticket is None
            or ticket.transfer_id != download_id
            or ticket.workspace_id not in self._spaces
            or not ticket.client_ref.startswith(_REMOTE_CLIENT_REF)
        ):
            raise _ticket_invalid()
        access = self._standing_checked(FileTransferKind.DOWNLOAD, ticket, now)
        if access.standing.oauth_client_id not in self.browser_client_ids:
            raise DeniedError()
        return access

    def consume_browser(self, access: FileTransferAccess) -> bool:
        """Settle a browser link after its completed GET: whether this call consumed it."""
        ticket = access.ticket
        with self._unit_of_work() as unit_of_work:
            settled = unit_of_work.file_workspace.settle_transfer(
                ticket.transfer_id,
                principal_id=ticket.owner_principal_id,
                state=FileTransferState.EXPIRED,
                now=self._clock(),
            )
        return settled is not None

    def _standing_checked(
        self, kind: FileTransferKind, ticket: FileTransferRecord, now: datetime
    ) -> FileTransferAccess:
        """The ticket's client's fresh standing, or `DeniedError` (see the docstring)."""
        standing = self._standing.standing(ticket.client_ref, now=now)
        capability, purpose = _ISSUER[kind]
        if (
            standing is None
            or standing.principal_id != ticket.owner_principal_id
            or not (
                (capability, purpose) in standing.capability_purposes
                or (capability, None) in standing.capability_purposes
            )
            or (
                kind is FileTransferKind.UPLOAD
                and not (standing.write_allowed and self._remote_writes_enabled)
            )
            or not self._client_admitted(ticket, standing)
        ):
            raise DeniedError()
        return FileTransferAccess(ticket=ticket, standing=standing)

    # ---- uploads ------------------------------------------------------------------

    def _client_admitted(self, ticket: FileTransferRecord, standing: RemoteClientStanding) -> bool:
        """Contract section 18.1 `clients=`, re-read per request like the grants."""
        space = self._spaces.get(ticket.workspace_id)
        return space is not None and (
            space.allowed_clients is None or standing.oauth_client_id in space.allowed_clients
        )

    def _space(self, access: FileTransferAccess) -> ComposedFileWorkspace:
        space = self._spaces.get(access.ticket.workspace_id)
        if space is None:  # pragma: no cover - authentication admitted only these
            raise _ticket_invalid()
        return space

    def upload_offset(self, access: FileTransferAccess) -> int:
        """The staged byte count: the upload's current `Upload-Offset`."""
        return self._space(access).staging_store.upload_offset(access.staged_upload_id)

    def upload_ceiling(self, access: FileTransferAccess, offset: int) -> int:
        """The most bytes the upload may hold after one PATCH starting at `offset`.

        The 32 MiB per-request cap, the ticket's declared size and
        `MY_PA_FILES_MAX_UPLOAD_BYTES`, whichever is least.
        """
        ceiling = min(offset + MAX_UPLOAD_CHUNK_BYTES, self._space(access).max_upload_bytes)
        declared = access.ticket.declared_size
        if declared is not None:
            ceiling = min(ceiling, declared)
        return max(ceiling, offset)

    def check_append(
        self, access: FileTransferAccess, presented: int, content_length: int | None
    ) -> int:
        """Before any body byte: the offset matches, and a declared length fits.

        Answers the current offset. `offset_mismatch` (with the current offset)
        when `presented` is not it; `too_large` when a declared `Content-Length`
        could not fit; `quota` when it would leave less than the disk reserve.
        """
        current = self.upload_offset(access)
        try:
            check_upload_offset(presented, current)
        except FilesRefusal:
            raise UploadOffsetMismatch(current) from None
        if content_length is not None and (
            content_length > MAX_UPLOAD_CHUNK_BYTES
            or current + content_length > self.upload_ceiling(access, current)
        ):
            raise FilesRefusal("body", FilesReason.TOO_LARGE)
        self._space(access).staging_store.ensure_free_space(
            0 if content_length is None else content_length
        )
        return current

    def append(self, access: FileTransferAccess, offset: int, chunks: Iterable[bytes]) -> int:
        """Stream `chunks` onto the staging at `offset`, then move the row's offset (CAS).

        The store refuses past the ceiling (`too_large`) and puts the staged
        length back to `offset`; it re-checks the disk reserve per chunk. No
        transaction is open while the body streams. The row's offset moves
        from what it holds now to the new staged length, in one short unit of
        work; a row that cannot move there is `offset_mismatch`.
        """
        if access.publication is not None and self._publications is not None:
            return self._publications.append(
                access.publication,
                offset,
                self._watched(access, chunks),
                limit=self.upload_ceiling(access, offset),
            )
        upload_id = access.ticket.transfer_id
        position = self._space(access).staging_store.append_upload(
            upload_id, offset, chunks, limit=self.upload_ceiling(access, offset)
        )
        owner = access.ticket.owner_principal_id
        now = self._clock()
        with self._unit_of_work() as unit_of_work:
            rows = unit_of_work.file_workspace
            row = rows.get_transfer(upload_id, principal_id=owner, for_update=True)
            if row is None or not row.usable_at(now):
                raise _ticket_invalid()
            if row.received_bytes == position:
                return position
            if (
                row.received_bytes > position
                or rows.advance_offset(
                    upload_id,
                    principal_id=owner,
                    expected_offset=row.received_bytes,
                    new_offset=position,
                    now=now,
                )
                is None
            ):
                raise UploadOffsetMismatch(position)
        return position

    def _watched(self, access: FileTransferAccess, chunks: Iterable[bytes]) -> Iterator[bytes]:
        """`chunks` until the ticket, its item or its client's grants stop allowing it."""
        due = time.monotonic() + self._stream_recheck
        for chunk in chunks:
            if time.monotonic() >= due:
                self._admitted(FileTransferKind.UPLOAD, access.ticket, self._clock())
                due = time.monotonic() + self._stream_recheck
            yield chunk

    @staticmethod
    def _may_finalize(access: FileTransferAccess) -> None:
        grants = access.standing.capability_purposes
        if not (
            (Capability.FILES_UPLOAD_FINALIZE, Purpose.FILE_WORKSPACE_AUTHORING) in grants
            or (Capability.FILES_UPLOAD_FINALIZE, None) in grants
        ):
            # The same 403 as a missing issuing grant; `invoke` would refuse it
            # too (`unsupported`), after this request had been audited.
            raise DeniedError()

    def complete_publication(
        self, access: FileTransferAccess, completion: UploadCompletion
    ) -> dict[str, Any]:
        """Stage the item, under the grants a single upload needs to finish."""
        if access.publication is None or self._publications is None:
            raise _ticket_invalid()
        self._may_finalize(access)
        return self._publications.complete(access.publication, completion)

    def finalize(
        self, access: FileTransferAccess, completion: UploadCompletion
    ) -> ResponseEnvelope:
        """`files.upload.finalize` through `invoke`, as the ticket's client (see the docstring)."""
        if access.publication is not None:
            raise _ticket_invalid()  # a publication's bytes are installed only after its seal
        self._may_finalize(access)
        grants = access.standing.capability_purposes
        upload_id = access.ticket.transfer_id
        command = FinalizeFileUpload(
            workspace_id=access.ticket.workspace_id,
            upload_id=upload_id,
            length=completion.length,
            sha256=completion.sha256,
            idempotency_key=FINALIZE_KEY_PREFIX + upload_id,
        )
        return self._service.invoke(
            RequestMetadata(
                request_id=issue_identifier(IdKind.CORRELATION),
                capability=Capability.FILES_UPLOAD_FINALIZE,
                purpose=Purpose.FILE_WORKSPACE_AUTHORING,
                principal_id=access.ticket.owner_principal_id,
                requested_at=self._clock(),
            ),
            command,
            principal=access.principal,
            transport=CaptureTransport.REMOTE_CLIENT,
            capability_grants=grants,
            authenticated_client_id=access.standing.oauth_client_id,
        )

    # ---- downloads ----------------------------------------------------------------

    def open_download(self, access: FileTransferAccess) -> FileWorkspaceReader:
        """The ticket's file, held at the ticket's version (`external_change_detected`).

        A preserved-version ticket opens the preimage; a path ticket opens the
        path at its bound version. Either way the reader's version must be the
        ticket's, and every later read re-checks it.
        """
        ticket = access.ticket
        expected = ticket.expected_version
        if expected is None:  # pragma: no cover - a download ticket always binds one
            raise _ticket_invalid()
        if ticket.preserved_version_id is not None:
            reader = self._space(access).store.open_preserved_version(ticket.preserved_version_id)
        else:
            reader = self._space(access).store.open_download(ticket.path, expected_version=expected)
        if reader.version != expected:
            reader.close()
            raise FilesRefusal("version", FilesReason.EXTERNAL_CHANGE_DETECTED)
        return reader
