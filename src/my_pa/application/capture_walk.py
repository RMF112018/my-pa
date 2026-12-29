"""The continuation of `capture.list`: an opaque position in its fixed order.

The order is `created_at` descending, then `capture_id`, and neither ever changes on a
stored capture. So a walk neither repeats nor skips a root, whatever is written while it
runs: a new capture lands before the first page, and a new version changes a root's entry,
not its place. Only a filter on `active` or `archived` can lose a root that changes sides
during the walk; `all` cannot. What changed since is `record_events.list` (family
`capture`), which names every revision, archive and restore once.

A cursor is bound to its Principal and its filter, and only names a position: every page
is authorized and scoped again, so a cursor grants nothing.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from datetime import datetime
from typing import Final

from my_pa.application.errors import InvalidRequestError, SafeDetail
from my_pa.domain.capture.lifecycle import CaptureLifecycleSelector
from my_pa.domain.common.identifiers import IdKind, InvalidIdentifierError, validate_identifier
from my_pa.domain.common.time import ensure_utc

__all__ = ["MAX_CURSOR_CHARACTERS", "decode_cursor", "encode_cursor"]

MAX_CURSOR_CHARACTERS: Final = 512
_ORDER: Final = "created_at_desc_capture_id_asc_v1"


def _binding(principal_id: str, lifecycle: CaptureLifecycleSelector) -> str:
    said = json.dumps([_ORDER, principal_id, lifecycle.value])
    return hashlib.sha256(said.encode("utf-8")).hexdigest()[:32]


def encode_cursor(
    created_at: datetime,
    capture_id: str,
    *,
    principal_id: str,
    lifecycle: CaptureLifecycleSelector,
) -> str:
    position = [
        _binding(principal_id, lifecycle),
        ensure_utc(created_at).isoformat(timespec="microseconds"),
        capture_id,
    ]
    return base64.urlsafe_b64encode(json.dumps(position).encode("ascii")).decode("ascii")


def decode_cursor(
    token: str, *, principal_id: str, lifecycle: CaptureLifecycleSelector
) -> tuple[datetime, str]:
    """The position after which to go on; one refusal for every cursor that is not ours."""
    try:
        said = json.loads(base64.b64decode(token.encode("ascii"), altchars=b"-_", validate=True))
        binding, created_at, capture_id = said
        validate_identifier(capture_id, IdKind.CAPTURE)
        position = ensure_utc(datetime.fromisoformat(created_at)), str(capture_id)
    except (
        binascii.Error,
        InvalidIdentifierError,
        OverflowError,
        TypeError,
        ValueError,
    ):
        raise InvalidRequestError(SafeDetail.CURSOR) from None
    if binding != _binding(principal_id, lifecycle):
        raise InvalidRequestError(SafeDetail.CURSOR)
    return position
