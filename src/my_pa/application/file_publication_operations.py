"""BWFP WP6: the five `files.publication.*` operations, for an authenticated caller.

The ledger decides; this says who may ask it, and in which words it answers:

* **The creator** is the authenticated Principal and client, never a request
  field. Another client's publication, one in a workspace this client may not
  see, and one that does not exist have one answer, `not_found`.
* **A publication grants no authority of its own** (R02 clause 8). Staging a text
  takes `files.write_text`, a ticket `files.upload.begin` and `.finalize`; a seal
  takes `files.upload.finalize`, and `files.mkdir` where a directory is missing.
  All of it is asked again, of the client's standing then, when a file is applied.
* **Prose is checked for bare record ids** as the single-file writes check it: an
  inline text before it is staged, and every prose file again before the seal, so
  that one sent by ticket is not missed.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any, Final

from my_pa.application.authorization import Authorization
from my_pa.application.citations import PROSE_SUFFIXES
from my_pa.application.commands import (
    BeginFilePublication,
    CancelFilePublication,
    Command,
    FinalizeFilePublication,
    GetFilePublicationStatus,
    MonitorFilePublications,
    StageFilePublication,
)
from my_pa.application.errors import (
    ApplicationError,
    ConflictError,
    DeniedError,
    InternalError,
    InvalidRequestError,
    NotFoundError,
    SafeDetail,
    UnavailableError,
    UnsupportedError,
)
from my_pa.application.file_publication import (
    FilePublicationLedger,
    PublicationCreator,
    PublicationPlan,
    full_path,
)
from my_pa.application.file_publication_observers import OBSERVER_GRANTS, PublicationObservers
from my_pa.application.file_publication_staging import FilePublicationStaging
from my_pa.application.file_publication_status import FilePublicationStatus
from my_pa.application.file_workspace import (
    MAX_SCANNED_UPLOAD_BYTES,
    ComposedFileWorkspace,
    ContentCheck,
    client_ref_of_caller,
    translated_refusals,
)
from my_pa.application.lineage_visibility import require_read_grant, require_write_grant
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.publication import (
    MAX_FILES,
    MAX_MANIFEST_BYTES,
    MAX_PARENTS,
    MAX_STAGE_ITEMS,
    MAX_STAGE_TEXT_BYTES,
    MAX_TOTAL_BYTES,
    RECEIPT_RETENTION_SECONDS,
    SCHEMA_VERSION,
    PublicationRefusal,
)
from my_pa.domain.files.publication_ledger import PublicationLimits
from my_pa.domain.files.vocabulary import PAGE_SIZE, TICKET_TTL_MAX_SECONDS, FilesReason
from my_pa.domain.files.workspaces import WriteMode
from my_pa.domain.identity.operation import Capability, granted_purposes, is_write_capability

__all__ = ["FILE_PUBLICATION_CAPABILITIES", "FilePublicationOperations"]

FILE_PUBLICATION_CAPABILITIES: Final = frozenset(
    {
        Capability.FILES_PUBLICATION_BEGIN,
        Capability.FILES_PUBLICATION_STAGE,
        Capability.FILES_PUBLICATION_FINALIZE,
        Capability.FILES_PUBLICATION_STATUS,
        Capability.FILES_PUBLICATION_CANCEL,
        Capability.FILES_PUBLICATION_MONITOR,
    }
)

#: The refusals that are not `invalid_request` (contract `errors`).
_REFUSALS: Final[Mapping[str, type[ApplicationError]]] = {
    "expired_intent": ConflictError,
    "intent_conflict": ConflictError,
    "stages_incomplete": ConflictError,
    "digest_mismatch": ConflictError,
    "version_conflict": ConflictError,
    "exists": ConflictError,
    "cursor_expired": ConflictError,
    "unsupported_replacement_strategy": UnsupportedError,
    "unsupported_entry": UnsupportedError,
    "workspace_read_only": UnsupportedError,
    "quota": UnavailableError,
    "no_observer": UnsupportedError,
    "admissions_paused": UnavailableError,
    "not_found": NotFoundError,
}


def _public(refusal: PublicationRefusal) -> ApplicationError:
    """The closed reason, then the request's member it is about, and which entry."""
    details = [SafeDetail(refusal.code)]
    if refusal.field in SafeDetail and refusal.field != refusal.code:
        details.append(SafeDetail(refusal.field))
    error = _REFUSALS.get(refusal.code, InvalidRequestError)(*details)
    error.entry_index = refusal.index
    return error


@contextmanager
def _translated() -> Iterator[None]:
    failure: ApplicationError | None = None
    with translated_refusals():
        try:
            yield
        except PublicationRefusal as refusal:
            failure = _public(refusal)
    if failure is not None:
        raise failure  # outside the handler, so nothing rides in `__context__`


def _is_prose(path: str) -> bool:
    return path.lower().endswith(PROSE_SUFFIXES)


class FilePublicationOperations:
    """Serve one `files.publication.*` command (see the module docstring)."""

    def __init__(
        self,
        *,
        ledger: FilePublicationLedger,
        staging: FilePublicationStaging,
        status: FilePublicationStatus,
        workspaces: Sequence[ComposedFileWorkspace],
        limits: PublicationLimits,
        observers: PublicationObservers | None = None,
    ) -> None:
        self._observers: Final = observers or PublicationObservers()
        self._ledger: Final = ledger
        self._staging: Final = staging
        self._status: Final = status
        self._spaces: Final = {space.workspace_id: space for space in workspaces}
        self._limits: Final = limits

    def handle(
        self,
        authorization: Authorization,
        command: Command,
        *,
        content_check: ContentCheck | None = None,
    ) -> dict[str, Any]:
        capability = command.capability
        # Defence in depth, as `FileWorkspaceApplication.handle`: `invoke` does not ask.
        if is_write_capability(capability):
            require_write_grant(authorization.capability_grants, capability)
        else:
            require_read_grant(authorization.capability_grants, capability)
        with _translated():
            if isinstance(command, BeginFilePublication):
                return self._begin(authorization, command)
            if isinstance(command, StageFilePublication):
                return self._stage(authorization, command, content_check)
            if isinstance(command, FinalizeFilePublication):
                return self._finalize(authorization, command, content_check)
            if isinstance(command, GetFilePublicationStatus):
                return self._page(authorization, command)
            if isinstance(command, MonitorFilePublications):
                return self._monitor(authorization, command)
            if isinstance(command, CancelFilePublication):
                return self._cancel(authorization, command)
        raise InternalError()  # pragma: no cover - bound to exactly these six

    # ---- who may ask --------------------------------------------------------------------

    @staticmethod
    def _creator(authorization: Authorization) -> PublicationCreator:
        return PublicationCreator(
            authorization.principal.principal_id, client_ref_of_caller(authorization)
        )

    def _space(self, authorization: Authorization, workspace_id: str) -> ComposedFileWorkspace:
        space = self._spaces.get(workspace_id)
        if space is None or not space.admits(authorization):
            raise PublicationRefusal("publication_id", "not_found")
        return space

    def _own(
        self, authorization: Authorization, publication_id: str
    ) -> tuple[PublicationCreator, ComposedFileWorkspace, PublicationPlan]:
        """The caller's own publication, in a workspace the caller may still see."""
        creator = self._creator(authorization)
        plan = self._ledger.look(creator.principal_id, publication_id)
        if plan is None or plan.publication.client_ref != creator.client_ref:
            raise PublicationRefusal("publication_id", "not_found")
        return creator, self._space(authorization, plan.publication.workspace_id), plan

    @staticmethod
    def _writable(space: ComposedFileWorkspace) -> None:
        if space.write_mode is WriteMode.READ_ONLY:
            raise PublicationRefusal("workspace_id", "workspace_read_only")

    @staticmethod
    def _authorized(authorization: Authorization, *capabilities: Capability) -> None:
        """The authority of the single-file writes this amounts to; a local caller has it."""
        grants = authorization.capability_grants
        if grants is not None and not all(
            granted_purposes(capability, grants) for capability in capabilities
        ):
            raise DeniedError()

    # ---- the operations -----------------------------------------------------------------

    def _begin(self, authorization: Authorization, command: BeginFilePublication) -> dict[str, Any]:
        creator = self._creator(authorization)
        space = self._spaces.get(command.workspace_id)
        if space is None or not space.admits(authorization):
            raise PublicationRefusal("workspace_id", "not_found")
        begun = self._ledger.begin(
            creator,
            command.request(),
            observers=self._observers.eligible(
                creator.principal_id,
                creator.client_ref,
                command.workspace_id,
                command.destination_root,
            ),
            monitoring_required=command.monitoring_required,
        )
        watched = self._status.watched(creator, begun["publication_id"])
        now = self._status.summary(creator, begun["publication_id"])
        return {
            "publication_id": begun["publication_id"],
            "manifest_sha256": begun["manifest_sha256"],
            "schema_version": SCHEMA_VERSION,
            "state": now["state"],
            "replayed": begun["replayed"],
            "expires_at": now["expires_at"],
            "retained_until": now["retained_until"],
            "files": begun["files"],
            "parents": sum(now["parent_counts"].values()),
            "total_bytes": begun["total_bytes"],
            "effective_limits": {
                "files": MAX_FILES,
                "parents": MAX_PARENTS,
                "manifest_bytes": MAX_MANIFEST_BYTES,
                "file_bytes": space.max_upload_bytes,
                "total_bytes": MAX_TOTAL_BYTES,
                "stage_items": MAX_STAGE_ITEMS,
                "stage_text_bytes": MAX_STAGE_TEXT_BYTES,
                "ticket_ttl_seconds": TICKET_TTL_MAX_SECONDS,
                "idle_expiry_seconds": self._limits.idle_expiry_seconds,
                "retention_seconds": RECEIPT_RETENTION_SECONDS,
            },
            "status_scope": "creator_and_observers" if watched else "creator",
        }

    def _stage(
        self,
        authorization: Authorization,
        command: StageFilePublication,
        content_check: ContentCheck | None,
    ) -> dict[str, Any]:
        creator, space, plan = self._own(authorization, command.publication_id)
        self._writable(space)
        items = command.entries()
        if any("text" in item for item in items):
            self._authorized(authorization, Capability.FILES_WRITE_TEXT)
        if any("request_ticket" in item for item in items):
            self._authorized(
                authorization, Capability.FILES_UPLOAD_BEGIN, Capability.FILES_UPLOAD_FINALIZE
            )
        paths = {item.item_id: item.relative_path for item in plan.items}
        warnings: dict[int, dict[str, Any]] = {}
        for index, item in enumerate(items):
            text = item.get("text")
            if content_check is None or not isinstance(text, str):
                continue
            if _is_prose(paths.get(str(item.get("item_id")), "")):
                warning = content_check(Capability.FILES_WRITE_TEXT, (text,))
                if warning is not None:
                    warnings[index] = warning
        answer = self._staging.stage(
            creator,
            {
                "publication_id": command.publication_id,
                "manifest_sha256": command.manifest_sha256,
                "items": items,
            },
        )
        for index, warning in warnings.items():
            if answer["results"][index]["disposition"] == "STAGED":
                answer["results"][index]["citation_warning"] = warning
        return answer

    def _finalize(
        self,
        authorization: Authorization,
        command: FinalizeFilePublication,
        content_check: ContentCheck | None,
    ) -> dict[str, Any]:
        creator, space, plan = self._own(authorization, command.publication_id)
        self._writable(space)
        warnings: list[dict[str, Any]] = []
        if plan.publication.state == "OPEN":
            self._authorized(authorization, Capability.FILES_UPLOAD_FINALIZE)
            if any(self._missing(space, plan, parent.path) for parent in plan.parents):
                self._authorized(authorization, Capability.FILES_MKDIR)
            if content_check is not None:
                warnings = self._checked(space, plan, content_check)
        sealed = self._ledger.finalize(creator, command.publication_id, command.manifest_sha256)
        now = self._status.summary(creator, command.publication_id)
        answer = {
            "publication_id": command.publication_id,
            "manifest_sha256": now["manifest_sha256"],
            "state": now["state"],
            "revision": now["revision"],
            "joined": sealed["joined"],
        }
        return {**answer, "citation_warnings": warnings} if warnings else answer

    @staticmethod
    def _missing(space: ComposedFileWorkspace, plan: PublicationPlan, parent: str) -> bool:
        try:
            space.store.stat(full_path(plan.publication.destination_root, parent))
        except FilesRefusal as refusal:
            if refusal.reason is FilesReason.NOT_FOUND:
                return True
            raise
        return False

    @staticmethod
    def _checked(
        space: ComposedFileWorkspace, plan: PublicationPlan, content_check: ContentCheck
    ) -> list[dict[str, Any]]:
        """Every staged prose file, by its bytes: the seal takes no others.

        One that is missing, not UTF-8 or over the single-file bound is left to the
        seal, as `files.upload.finalize` leaves it.
        """
        warnings = []
        for item in plan.items:
            if (
                item.state != "staged"
                or not _is_prose(item.relative_path)
                or item.byte_length > MAX_SCANNED_UPLOAD_BYTES
            ):
                continue
            try:
                reader = space.staging_store.open_staged_upload(item.staged_upload_id)
            except FilesRefusal:
                continue
            try:
                staged = b"".join(reader.read_range(0, reader.size))
            finally:
                reader.close()
            try:
                text = staged.decode("utf-8")
            except UnicodeDecodeError:
                continue
            warning = content_check(Capability.FILES_UPLOAD_FINALIZE, (text,))
            if warning is not None:
                warnings.append({"item_id": item.item_id, "citation_warning": warning})
        return warnings

    def _page(
        self, authorization: Authorization, command: GetFilePublicationStatus
    ) -> dict[str, Any]:
        creator, _space, _plan = self._own(authorization, command.publication_id)
        return self._status.page(
            creator,
            command.publication_id,
            cursor=command.cursor,
            page_size=PAGE_SIZE if command.page_size is None else command.page_size,
            states=command.states,
        )

    def _monitor(
        self, authorization: Authorization, command: MonitorFilePublications
    ) -> dict[str, Any]:
        """What the operator assigned to this client; it is told of nothing else."""
        self._authorized(authorization, *OBSERVER_GRANTS)
        reader = self._creator(authorization)
        scopes = self._observers.scopes(reader.client_ref)
        size = PAGE_SIZE if command.page_size is None else command.page_size
        if command.publication_id is None:
            return self._status.observed_list(
                reader.principal_id,
                reader.client_ref,
                scopes,
                cursor=command.cursor,
                page_size=size,
            )
        return self._status.observed_page(
            reader.principal_id,
            reader.client_ref,
            scopes,
            command.publication_id,
            cursor=command.cursor,
            page_size=size,
            states=command.states,
        )

    def _cancel(
        self, authorization: Authorization, command: CancelFilePublication
    ) -> dict[str, Any]:
        creator, _space, _plan = self._own(authorization, command.publication_id)
        ended = self._ledger.cancel(creator, command.publication_id)
        now = self._status.summary(creator, command.publication_id)
        return {
            "publication_id": command.publication_id,
            "disposition": ended["disposition"],
            "reason": ended.get("reason"),
            "changed": ended["changed"],
            "state": now["state"],
            "item_counts": now["item_counts"],
            "parent_counts": now["parent_counts"],
        }
