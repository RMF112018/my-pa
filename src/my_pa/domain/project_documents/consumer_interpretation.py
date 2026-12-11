"""CONSUMER INTERPRETATION PENDING PRODUCER CONFIRMATION (WP-PDI-2).

PDI-PUB v1.0.0 names a content object's identity (section 5.3) and its folder
layout (section 4) but its package ships no reference function for them. The
three formulas below are this consumer's reading, isolated here so that a
producer ruling changes exactly one module. Each is listed, with worked
examples, in the WP-PDI-2 handoff under "Contract questions for the producer".

* `payload_sha256(artifacts)`: SHA-256 of the contract's canonical JSON of the
  object's artifact descriptors `{name, sha256, bytes}` sorted by `name`,
  *excluding* `metadata.json`; names are bare file names.
* `version_key(...)`: `v_` + SHA-256 of the canonical JSON object of the eight
  identity values under the metadata's own field names.
* `item_segment(item_id)`: the item id verbatim when it matches
  `[A-Za-z0-9][A-Za-z0-9_-]{0,127}` and does not start with `i_`; otherwise
  `i_` + SHA-256 of its UTF-8 bytes (so the two forms never collide).

"Canonical JSON" is `contract.canonical_json` (sorted keys, no whitespace,
`ensure_ascii=False`), the package's own `canonical`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Final

from my_pa.domain.project_documents.contract import canonical_json, sha256_hex

__all__ = ["METADATA_NAME", "content_object_dir", "item_segment", "payload_sha256", "version_key"]

#: The object file `payload_sha256` excludes (it carries the digest itself).
METADATA_NAME: Final = "metadata.json"
_SAFE_SEGMENT: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


def item_segment(item_id: str) -> str:
    """The item's path segment (module docstring; pending producer confirmation)."""
    if _SAFE_SEGMENT.fullmatch(item_id) and not item_id.startswith("i_"):
        return item_id
    return "i_" + sha256_hex(item_id.encode("utf-8"))


def content_object_dir(side: str, item_id: str, version_key: str) -> str:
    """`LIBRARIES/<side>/<item-segment>/<version_key>` (PDI-PUB section 4)."""
    return f"LIBRARIES/{side}/{item_segment(item_id)}/{version_key}"


def payload_sha256(artifacts: Sequence[Mapping[str, object]]) -> str:
    """The object's payload digest (module docstring; pending producer confirmation)."""
    descriptors = sorted(
        (
            {key: artifact[key] for key in ("name", "sha256", "bytes")}
            for artifact in artifacts
            if artifact["name"] != METADATA_NAME
        ),
        key=lambda descriptor: str(descriptor["name"]),
    )
    return sha256_hex(canonical_json(descriptors))


def version_key(
    *,
    project_number: str,
    drive_id: str,
    item_id: str,
    source_etag: str,
    source_sha256: str,
    extraction_profile: str,
    extractor_version: str,
    payload_sha256: str,
) -> str:
    """The object's version key (module docstring; pending producer confirmation)."""
    identity = {
        "project_number": project_number,
        "drive_id": drive_id,
        "item_id": item_id,
        "source_etag": source_etag,
        "source_sha256": source_sha256,
        "extraction_profile": extraction_profile,
        "extractor_version": extractor_version,
        "payload_sha256": payload_sha256,
    }
    return "v_" + sha256_hex(canonical_json(identity))
