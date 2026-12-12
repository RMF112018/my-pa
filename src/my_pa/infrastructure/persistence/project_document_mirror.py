"""The not-yet-registered NAS mirror of project documents (PDI-PLAT-24, WP-PDI-3).

WP-PDI-9 brings the mirror scanner and its observation and binding tables. Until
then every project's mirror is unregistered: no binding and no coverage, so
every read reports `mirror_not_registered` and never infers availability from a
directory listing.
"""

from __future__ import annotations

from my_pa.contracts.ports import ProjectDocumentMirrorRepository
from my_pa.domain.project_documents.mirror import MirrorBinding, MirrorCoverage

__all__ = ["UnregisteredProjectDocumentMirror"]


class UnregisteredProjectDocumentMirror(ProjectDocumentMirrorRepository):
    """No project is mirrored yet."""

    def mirror_registered(self, principal_id: str, project_id: str) -> bool:
        return False

    def mirror_binding(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str
    ) -> MirrorBinding | None:
        return None

    def mirror_coverage(self, principal_id: str, project_id: str) -> MirrorCoverage | None:
        return None
