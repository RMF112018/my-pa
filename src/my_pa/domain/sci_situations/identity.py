"""The stable SCI situation identity (ADR-025 decision 1, SCI-R018).

An SCI situation is identified by its Principal plus one canonical identity
document::

    {"schema_version": 1,
     "question_family": <QuestionFamily token>,
     "scope": [{"kind": <IdKind prefix>, "id": <identifier>}, ...],   # sorted
     "roots": [{"kind": <IdKind prefix>, "id": <identifier>}, ...]}   # sorted

encoded with ADR-014 decision 6 canonical JSON (`domain.lineage.canonical`, the
encoding ADR-015 decision 4 uses for `normalized_identity`) and hashed as
`sha256(b"sci-situation-identity-v1\\n" + canonical_json(document))`.

As ADR-025 decision 4 keys the root table (`UNIQUE (principal_id,
identity_digest)`), the Principal is *not* inside the document: the identity
key is the pair `(principal_id, identity_digest)`.

The document holds only closed tokens and validated opaque identifiers (all
ASCII), so it is the `identity_canonical` the root row stores. By construction
it never holds a source version, a digest of cited text, subject text or a
revision number, so a source refresh cannot move it. Scope and root references
are typed by the repository `IdKind` prefix and validated by
`validate_identifier`. They are sorted by `(kind, id)`, so input order never
changes the digest. A repeated reference is refused, never folded.

Pure: no I/O.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final

from my_pa.domain.common.identifiers import IdKind, InvalidIdentifierError, validate_identifier
from my_pa.domain.lineage.canonical import canonical_json
from my_pa.domain.sci_situations.vocabulary import (
    MAX_ROOTS,
    MAX_SCOPE_REFS,
    InvalidSciValueError,
    QuestionFamily,
    opaque_token,
    require_member,
)

__all__ = [
    "IDENTITY_DOMAIN",
    "IDENTITY_SCHEMA_VERSION",
    "SCOPE_KINDS",
    "SituationIdentity",
    "TypedRef",
]

#: Domain separator of the identity digest (ADR-025 decision 1, verbatim).
IDENTITY_DOMAIN: Final = b"sci-situation-identity-v1\n"
IDENTITY_SCHEMA_VERSION: Final = 1
#: The scope kinds this slice admits. Project only: two Projects sharing a
#: native code are two scope refs and so two identities.
SCOPE_KINDS: Final = frozenset({IdKind.PROJECT})


@dataclass(frozen=True, slots=True)
class TypedRef:
    """A native record reference typed by its `IdKind` prefix."""

    kind: IdKind
    id: str

    def __post_init__(self) -> None:
        require_member(IdKind, self.kind, "kind")
        try:
            validate_identifier(self.id, self.kind)
        except InvalidIdentifierError as exc:
            raise InvalidSciValueError(f"reference id is not a {self.kind.value} id") from exc

    def as_object(self) -> dict[str, object]:
        return {"kind": self.kind.value, "id": self.id}

    def order_key(self) -> tuple[str, str]:
        return (self.kind.value, self.id)


def _canonical_refs(refs: Iterable[TypedRef], field: str, limit: int) -> tuple[TypedRef, ...]:
    collected = tuple(refs)
    for ref in collected:
        if type(ref) is not TypedRef:
            raise InvalidSciValueError(f"{field} holds TypedRef values only")
    ordered = tuple(sorted(collected, key=TypedRef.order_key))
    if not 0 < len(ordered) <= limit:
        raise InvalidSciValueError(f"{field} holds 1-{limit} references")
    if len({ref.order_key() for ref in ordered}) != len(ordered):
        raise InvalidSciValueError(f"{field} repeats a reference")
    return ordered


@dataclass(frozen=True, slots=True)
class SituationIdentity:
    """One situation's identity. `scope` and `roots` are stored sorted."""

    principal_id: str
    question_family: QuestionFamily
    scope: tuple[TypedRef, ...]
    roots: tuple[TypedRef, ...]
    schema_version: int = IDENTITY_SCHEMA_VERSION

    def __post_init__(self) -> None:
        opaque_token(self.principal_id, "principal_id")
        require_member(QuestionFamily, self.question_family, "question_family")
        if type(self.schema_version) is not int or self.schema_version != IDENTITY_SCHEMA_VERSION:
            raise InvalidSciValueError("unsupported identity schema_version")
        scope = _canonical_refs(self.scope, "scope", MAX_SCOPE_REFS)
        if any(ref.kind not in SCOPE_KINDS for ref in scope):
            raise InvalidSciValueError("scope admits Project references only")
        object.__setattr__(self, "scope", scope)
        object.__setattr__(self, "roots", _canonical_refs(self.roots, "roots", MAX_ROOTS))

    def document(self) -> dict[str, object]:
        """The identity document (no Principal; see the module docstring)."""
        return {
            "schema_version": self.schema_version,
            "question_family": self.question_family.value,
            "scope": [ref.as_object() for ref in self.scope],
            "roots": [ref.as_object() for ref in self.roots],
        }

    def canonical(self) -> str:
        """`identity_canonical`: the ASCII canonical JSON of the document."""
        encoded = canonical_json(self.document())
        if not encoded.isascii():
            raise InvalidSciValueError("identity_canonical must be ASCII")
        return encoded

    def digest(self) -> str:
        """`identity_digest`: lowercase hex SHA-256 over the domain-separated document."""
        return hashlib.sha256(IDENTITY_DOMAIN + self.canonical().encode("ascii")).hexdigest()

    def key(self) -> tuple[str, str]:
        """The identity key the root table is unique on: `(principal_id, identity_digest)`."""
        return (self.principal_id, self.digest())
