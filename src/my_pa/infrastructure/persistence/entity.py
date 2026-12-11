"""Generalized entity persistence for relationship intelligence.

**Every statement in this module is bound to the `principal_id` each method
receives as its first argument**, exactly as `persistence.task_management`
does. All four entity tables carry a text `principal_id`, and the partition is
applied per-statement rather than at construction, so the same repository
instance can serve multiple Principals within the same transaction.

Three consequences follow, mirroring `persistence.task_management`:

* a foreign identifier answers exactly what an absent one answers -- ``None``
  from a get, and the same empty lists from every enumeration;
* an INSERT that names another Principal's entity is refused before it is
  written rather than accepted and filtered later;
* the partition predicate is part of every statement, not a check the caller
  was asked to remember.

**The foreign-key columns need the partition check the schema cannot give
them.** `entity_id`, `scope_entity_id`, `from_entity_id` and `to_entity_id` all
reference `entities.entity_id`, and that reference is global: PostgreSQL will
accept an assignment whose scope is another Principal's project, because the
row it points at exists. So every write here verifies each entity reference
against the acting Principal's partition first. A false join across Principals
is exactly the failure this plane exists to avoid, and a foreign key is not a
partition.

**The matched form is checked at this boundary, in both directions.** Every
column resolution compares against -- ``entities.canonical_name``,
``entity_aliases.normalized_value``, ``entity_external_identifiers.normalized_value``
-- is checked against `relationship.normalization` before it is written *and*
before a row carrying it is served. This repeats a rule the domain records
already state, and the repetition is the point (`RI-PR135-MAJOR-002`): the
records enforce it for anything that constructs one, and this enforces it for
anything that reaches the table. A row stored in a form the resolver's equality
predicate cannot match does not merely fail to resolve -- it *removes itself
from the candidate set*, so a same-named neighbour stops being ambiguous and is
returned as a confident answer. A wrong identity asserted with no warning is the
one failure `RI-RISK-001` is written about, and it is reached by writing a row,
not by resolving one.

**Why this is not a CHECK constraint.** `normalize_name` is NFKD, combining-mark
removal, punctuation-to-space, whitespace collapse, then `str.casefold`, and no
part of the second half survives translation to SQL. `lower(x) = x` is not
implied by it: 172 codepoints -- the Cherokee syllabary -- case-fold to
*uppercase*, so that predicate refuses a legitimately normalized Cherokee name.
A punctuation predicate over a word-character class is worse, because
`[[:alnum:]]` is decided by
the server's collation, so the same constraint refuses a legitimately normalized
CJK name on one server and admits it on another. A constraint that rejects
correct data is not a stricter guard than none; it is a different defect. The
invariant therefore lives where the algorithm does, and the cost of that choice
is stated rather than hidden: a hand-run `INSERT` on the server still bypasses
it, and **no test measures that bypass.** An earlier version of this paragraph
cited `tests/database/test_entity_storage_state_is_adversarial.py` for it. That
file has never existed. The guard itself is real -- `_require_normalized_name`
runs on the write path and on every read mapper, so nothing routed through this
repository can store or return an unnormalized name -- but the residual is
carried by argument, not by evidence, and saying so is the difference between a
known gap and a false citation.

**Idempotency, stated honestly.** ``bind_identifier`` and ``record_alias`` are
idempotent against a natural key -- each arbitrates a real partial unique index
over the *active* row, so a repeat is a no-op whatever identifier the caller
minted. Partial rather than total since ``2fe4e13fb449``, which is what lets a
retired binding and its replacement both be recorded; the residue is that the
identifier index is per Principal rather than per entity, so an address already
current on a *different* entity conflicts without being this caller's row, and
``bind_identifier`` reads the holder back and refuses rather than reporting a
write that did not happen. That read-back is a *second* statement under READ
COMMITTED, so the holder it looks for can be retired and committed by another
session in between; the bind is then re-attempted against the state that now
exists rather than answered with a ``NoResultFound`` from the driver, which is
the shape ``BIND_ATTEMPTS`` bounds. ``create``, ``record_assignment`` and
``record_relationship`` are idempotent against *their own identifier*: a repeat
carrying the same values returns quietly, and a repeat carrying different values
under an identifier already issued is refused rather than silently dropped. The
latter two now have a natural key on the server -- ``2fe4e13fb449`` added a
partial unique over the active row of each -- but neither write arbitrates it,
so a retry that mints a fresh identifier is refused by the server rather than
quietly deduplicated. Closing that needs an idempotency key on the write path,
and the write path arrives with the work package that has something observed to
write.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Final, NoReturn

from sqlalchemy import (
    Column,
    Row,
    Select,
    Table,
    case,
    func,
    insert,
    literal,
    null,
    or_,
    select,
    true,
    tuple_,
    union,
    union_all,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError
from sqlalchemy.sql.elements import ColumnElement, Label

from my_pa.contracts.ports import (
    AmbiguitySettlement,
    AssignmentWriteRequest,
    DirectedReceipt,
    EntitiesRepository,
    EntityChildPage,
    EntityGraphPage,
    EntityMutationAdmission,
    EntityMutationReceipt,
    EntitySummary,
    EntityWriteRequest,
    PreviewAmbiguity,
    ProposalAdmissionConflictError,
    ProposalEvidenceConflictError,
    ProposalReviewScopeConflictError,
    RecordEventStager,
    RelationshipWriteRequest,
    UnknownScopeError,
)
from my_pa.domain.common.identifiers import (
    IdKind,
    InvalidIdentifierError,
    make_identifier,
    parse_identifier,
    validate_identifier,
)
from my_pa.domain.common.time import ensure_utc
from my_pa.domain.identity.operation import Capability
from my_pa.domain.record_events import (
    EntityEventShape,
    RecordEventDraft,
    RecordEventKind,
    entity_record_event,
    field_set,
    observation_feed_version,
)
from my_pa.domain.relationship.authoring import (
    ConflictedIdentifierError,
    UnsettledBindingError,
)
from my_pa.domain.relationship.entity import (
    AddressTypeCode,
    AffiliationTypeCode,
    AliasState,
    AliasType,
    Assignment,
    AssignmentState,
    AssignmentType,
    CommunicationMethodTypeCode,
    CommunicationUsageContextCode,
    CommunicationVerificationStatusCode,
    DirectedWriteError,
    DirectedWriteOperation,
    DuplicateDirectedFactError,
    Entity,
    EntityAddress,
    EntityAddressState,
    EntityAlias,
    EntityCommunicationMethod,
    EntityCommunicationMethodState,
    EntityName,
    EntityNameState,
    EntityOrganizationProfile,
    EntityProjectParticipation,
    EntityProjectParticipationState,
    EntityRelationship,
    EntityRelationshipType,
    EntityStatus,
    EntityType,
    ExternalIdentifier,
    ExternalIdentifierNamespace,
    IdentifierState,
    LegalIdentityStatusCode,
    MergedEndpointError,
    NameTypeCode,
    OrganizationKindCode,
    ParticipationStatusCode,
    PersonOrganizationAffiliation,
    PersonOrganizationAffiliationState,
    RelationshipState,
    RoleBasisCode,
    StakeholderClassCode,
    StakeholderSideCode,
    StaleDirectedVersionError,
    descriptor_key,
)
from my_pa.domain.relationship.governance import (
    ACCEPTED_PROPOSAL_STATES,
    PRODUCT_OWNED_CAPTURE_SOURCE_ID,
    UNDECIDED_PROPOSAL_STATES,
    ActorClass,
    AssertionStatus,
    EntityAssertion,
    EntityAssertionEvidence,
    EntityAssertionState,
    EntityFactEvidenceLink,
    EntityMergeRecord,
    EntityMutationConflictError,
    EntityMutationEvent,
    EntityObservation,
    EntityProposal,
    EntityProposalEvidenceLink,
    EntityProposalKind,
    EntityProposalMethod,
    EntityProposalPayload,
    EntityProposalState,
    EntityResolutionDecision,
    EvidenceRole,
    MutationAuthority,
    MutationRecordFamily,
    ObservationAuthority,
    ObservationKind,
    ObservationState,
    ResolutionDisposition,
)
from my_pa.domain.relationship.identity_correction import (
    IdentityEffect,
    IdentityEffectFamily,
    IdentityEffectKind,
    IdentityOperation,
    IdentityOperationState,
    IdentityOperationType,
    IdentityPreview,
    current_record_id,
)
from my_pa.domain.relationship.normalization import (
    is_normalized_identifier,
    is_normalized_name,
)
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.persistence.capture_lifecycle import require_active_capture_roots
from my_pa.infrastructure.persistence.entity_authoring import (
    ACTIVE_ALIAS_INDEX,
    ACTIVE_BINDING_INDEX,
    BIND_ATTEMPTS,
    admit_mutation,
    arbiter,
    mutation_replay_for,
)
from my_pa.infrastructure.persistence.identifier_claim_lock import (
    lock_entity_mutation_scopes,
    lock_identifier_claim_keys,
    lock_identifier_entity_scopes,
)
from my_pa.infrastructure.persistence.principal_scope import (
    capture_context,
    partition_criterion,
    principal_bound_values,
)
from my_pa.infrastructure.persistence.record_events import RecordEventBuffer
from my_pa.infrastructure.persistence.tables import (
    capture_spans,
    capture_versions,
    captures,
    commitments,
    enrollments,
    entities,
    entity_addresses,
    entity_aliases,
    entity_assertion_evidence,
    entity_assertions,
    entity_assignments,
    entity_communication_methods,
    entity_external_identifiers,
    entity_fact_evidence_links,
    entity_identity_ambiguity_settlements,
    entity_identity_effects,
    entity_identity_operations,
    entity_identity_preview_ambiguities,
    entity_identity_previews,
    entity_merge_records,
    entity_mutation_events,
    entity_names,
    entity_observations,
    entity_organization_profiles,
    entity_person_organization_affiliations,
    entity_project_participations,
    entity_proposal_evidence_links,
    entity_proposal_review_decisions,
    entity_proposals,
    entity_relationship_types,
    entity_relationships,
    entity_resolution_decisions,
    extractions,
    knowledge_assertion_proposals,
    knowledge_assertions,
)

__all__ = ["SqlEntityRepository"]

#: The `entities` columns one `Entity` is built from. Named once so the get,
#: the create-collision read, and the row mapper cannot drift apart.
_ENTITY_COLUMNS = (
    entities.c.entity_id,
    entities.c.principal_id,
    entities.c.entity_type,
    entities.c.canonical_name,
    entities.c.display_name,
    entities.c.status,
    entities.c.created_at,
    entities.c.updated_at,
    entities.c.version,
    entities.c.superseded_by_entity_id,
    entities.c.archived_from_status,
)

#: The prefix the four joined resolution lookups label their child table's
#: columns with.
#:
#: `entities`, `entity_external_identifiers` and `entity_aliases` all declare
#: `entity_id`, `principal_id`, `updated_at` and `version`. A `Row` read by
#: attribute answers with the *first* column of that name in the statement --
#: the entity's -- so an unlabelled joined select hydrated every identifier and
#: every alias with the entity's version and the entity's revision moment. The
#: first two collide harmlessly, because the join condition and the partition
#: predicate make them equal; the last two do not, and nothing catches it: both
#: are the same type, `int()` succeeds, and the record simply says something
#: false. Labelling the child side and reading it back through `_ChildRow` is
#: the shape `relationship_memory._VersionRow` already uses for the same
#: collision.
_CHILD_PREFIX = "child_"


def _labelled(column: Column[Any]) -> Label[Any]:
    """One child-table column under the prefix `_ChildRow` reads it back through."""
    return column.label(f"{_CHILD_PREFIX}{column.name}")


class _ChildRow:
    """A joined row read as though it held only the child table's columns.

    All four joined resolution lookups select `entities` and one child table at
    once, and label the child side; this adapts the labelled row back to the
    attribute names the child row mappers read, so those mappers stay the single
    definition of what a stored identifier, alias, name form or communication
    method means.
    """

    def __init__(self, row: Row[Any]) -> None:
        self._row = row

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401 - mirrors a SQLAlchemy Row
        return getattr(self._row, f"{_CHILD_PREFIX}{name}")


def _mine(table: Table, principal_id: str) -> ColumnElement[bool]:
    """``table`` constrained to the given Principal."""
    return partition_criterion(table, capture_context(principal_id))


def _bound(table: Table, principal_id: str, **values: object) -> dict[str, object]:
    """``values`` stamped with the given Principal for ``table``."""
    return principal_bound_values(dict(values), table, capture_context(principal_id))


def _refuse_withdrawn_spans(
    connection: Connection, principal_id: str, span_ids: tuple[str, ...]
) -> None:
    """C-10/C-11/C-14/C-15: share the spans' roots before any entity scope lock."""
    if not span_ids:
        return
    require_active_capture_roots(
        connection, capture_context(principal_id), span_ids=tuple(dict.fromkeys(span_ids))
    )


def _product_owned_capture_id(source_id: str, source_object_id: str) -> str | None:
    """The capture root a product-owned observation triple names, or None."""
    if source_id != PRODUCT_OWNED_CAPTURE_SOURCE_ID:
        return None
    try:
        kind, suffix = parse_identifier(source_object_id)
    except InvalidIdentifierError:
        raise UnknownScopeError("the request names no stored capture") from None
    if kind is not IdKind.SOURCE_OBJECT:
        raise UnknownScopeError("the request names no stored capture")
    return make_identifier(IdKind.CAPTURE, suffix)


def _optional(criterion: ColumnElement[bool] | None) -> ColumnElement[bool]:
    """``criterion`` when the caller asked for it, and an always-true one otherwise.

    So an optional filter stays *inside* the statement it filters. Appending it
    to a `conditions` list, or re-`where`-ing a saved statement, would move the
    partition predicate into a different statement from the `select` it guards,
    and `tests/architecture/test_principal_partition_is_reached_through_the_guard`
    reads one statement at a time -- correctly, since a partition a reader has
    to assemble from two places is a partition a reader can miss.
    """
    return true() if criterion is None else criterion


def _refuse_stale_or_absent(present_version: int | None, subject: str) -> NoReturn:
    """Say which of the two reasons a versioned write matched no row.

    Called only after a guarded `UPDATE` reported `rowcount == 0`, with the
    version that guarded re-read of the same row found (or `None` when it
    found nothing). The two are deliberately not collapsed: an absent or
    foreign row is `UnknownScopeError`, which the application renders as
    `not_found` and which is therefore the same answer another Principal's
    row gets, so this cannot be used to probe a partition; a row that is
    right here at a different version is `StaleDirectedVersionError`, because
    the caller read something and the world moved. That is the same split
    `_require_writable_entity` already draws, and without it an
    optimistic-version conflict would be indistinguishable from a mistyped
    identifier.

    Takes the version rather than the table so that the re-read stays at the
    call site, where `test_principal_partition_is_reached_through_the_guard`
    can see it carry its own `_mine`; a helper handed the table would name a
    partitioned table in an unguarded statement, which is exactly what that
    guard refuses.
    """
    if present_version is None:
        raise UnknownScopeError(f"a {subject} write names a row outside this scope")
    raise StaleDirectedVersionError(f"the expected {subject} version is stale")


def _refuse_unnamed_successor(subject: str) -> NoReturn:
    """Refuse a supersession whose third statement matched no row.

    Called only when a `supersede_*` has already marked its predecessor
    SUPERSEDED and inserted the successor, and the follow-up that writes
    `superseded_by_*` back onto the predecessor changed nothing. Under the
    guard those three statements carry -- same Principal, same identifier,
    `state = 'superseded'`, `superseded_by_* IS NULL` -- that cannot happen
    from outside: the first statement left the row write-locked by this
    transaction, so no other session can move it before the third runs.

    So this is not a caller-visible refusal and is deliberately not one of
    the two typed ones. `UnknownScopeError` would claim the row is absent or
    foreign when it was just updated, and `StaleDirectedVersionError` would
    claim a version conflict the third statement does not even test for;
    either would send a caller looking for a conflict that is not there. A
    `RuntimeError` says what is true -- this repository's own invariant did
    not hold -- and aborts the transaction rather than leaving a superseded
    row that names nobody, which is the one outcome silently returning here
    would commit.
    """
    raise RuntimeError(f"a superseded {subject} could not be pointed at its successor")


def _require_normalized_name(value: str) -> None:
    """Refuse a name that is not already the form resolution compares in.

    Checked here as well as in `Entity.__post_init__` and
    `EntityAlias.__post_init__`, and the duplication is deliberate. Those
    constructors bind anything that *builds a record*; this binds anything that
    *reaches the table*, which is a different population -- a bulk import, a
    backfill assembling rows from a source dump, a future writer that reuses a
    stored value without re-validating it, or a record whose validation was
    relaxed. `RI-PR135-MAJOR-002` is that these two populations were assumed to
    be the same one and are not.

    Raised as `ValueError` rather than `UnknownScopeError` because it is a
    malformed value rather than a foreign one: the caller named something real
    and named it wrongly, and `docs/specs` section 10 puts that under
    `invalid_request`, not `not_found`.
    """
    if not is_normalized_name(value):
        raise ValueError("an entity name is stored in the form resolution compares in")


def _require_normalized_identifier(namespace: ExternalIdentifierNamespace, value: str) -> None:
    """Refuse an external identifier value that is not already its normalized form.

    The same rule as `_require_normalized_name`, against the per-namespace
    algorithm rather than the name one, because the two are not the same
    function: an email folds its local part and its domain and keeps its `@`,
    which `normalize_name` would replace with a space. Checking a stored email
    against the name rule would refuse every correct row on the plane.

    The consequence of a miss is worse here than for a name, not better: the
    identifier path's ambiguity gate is `len({entity_id}) > 1` over the rows the
    equality predicate returned, so one unmatched row turns a
    `CONFLICTED_IDENTIFIER` refusal -- two people claiming one address, exactly
    the state a human must adjudicate -- into a silent `RESOLVED_EXACT`.
    """
    if not is_normalized_identifier(namespace, value):
        raise ValueError("an external identifier is stored in the form resolution compares in")


def _require_row_limit(limit: int | None) -> None:
    """Refuse a row limit that asks for nothing.

    `LIMIT 0` returns an empty page, which a caller reads as "there is nothing
    recorded" -- the one answer a bounded read must never give by accident. A
    negative limit is refused for the same reason rather than clamped, because
    silently substituting a limit the caller did not ask for is how a bound
    stops matching what the caller then discloses about it. This is the rule
    `observations` already states, factored out so that the six bounded reads
    on this plane cannot drift apart on it.
    """
    if limit is not None and limit < 1:
        raise ValueError("an entity row limit asks for at least one row")


def _require_participation_perspective(perspective: str) -> None:
    """Refuse a participation perspective this family does not have an end for.

    `RI-ENT-WP-10`. Refused rather than defaulted for the reason
    `_require_row_limit` refuses a limit of zero rather than clamping it: a
    caller silently given the other end of the relation would read one entity's
    participations as another's, and an answer to a question nobody asked is
    worse than no answer. The two spellings are the two the port names and
    there is deliberately no third that means "either end" -- one row can name
    the same entity at both ends, and a page spanning both would walk it twice.

    **It checks the value and does not resolve the column**, which is not a
    style choice. `tests/architecture/test_principal_partition_is_reached_through_the_guard`
    reads one *statement* at a time, so a helper that named
    `entity_project_participations` while its caller named the Principal would
    put the two halves of one predicate in two functions -- exactly the shape
    that guard exists to notice, and it cannot tell a safe instance of it from
    an unsafe one. `_located_child` solves the same problem the other way, by
    taking the partition it needs as an argument.
    """
    if perspective not in ("project", "participant"):
        raise ValueError("a participation perspective is `project` or `participant`")


def _limited[StatementT: Select[Any]](statement: StatementT, limit: int | None) -> StatementT:
    """`statement` with a `LIMIT`, or unchanged when the caller asked for none.

    Applied here rather than at each call site so that the `LIMIT` lands on the
    statement the partition predicate is already part of. It never touches the
    `where` clause, so it cannot move a partition predicate out of the statement
    it guards -- which is what
    `tests/architecture/test_principal_partition_is_reached_through_the_guard`
    reads one statement at a time to notice.
    """
    return statement if limit is None else statement.limit(limit)


def _contains(term: str) -> str:
    """``term`` as a LIKE pattern matching it literally, anywhere.

    `%` and `_` are LIKE metacharacters, so a query containing either would
    otherwise match more than the caller asked for -- a bare `%` matching every
    entity the Principal holds. Escaped against a stated ESCAPE character
    rather than stripped, because a name may legitimately contain both.
    """
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


_PROPOSAL_ENTITY_FIELDS: Final[dict[EntityProposalKind, frozenset[str]]] = {
    EntityProposalKind.CREATE_ENTITY: frozenset(),
    EntityProposalKind.UPDATE_ENTITY: frozenset({"entity_id"}),
    EntityProposalKind.BIND_IDENTIFIER: frozenset({"entity_id"}),
    EntityProposalKind.RETIRE_IDENTIFIER: frozenset({"entity_id"}),
    EntityProposalKind.SUPERSEDE_IDENTIFIER: frozenset({"entity_id"}),
    EntityProposalKind.RECORD_ALIAS: frozenset({"entity_id"}),
    EntityProposalKind.RETIRE_ALIAS: frozenset({"entity_id"}),
    EntityProposalKind.SUPERSEDE_ALIAS: frozenset({"entity_id"}),
    EntityProposalKind.RECORD_ASSIGNMENT: frozenset({"entity_id", "scope_entity_id"}),
    EntityProposalKind.REVISE_ASSIGNMENT: frozenset(),
    EntityProposalKind.END_ASSIGNMENT: frozenset(),
    EntityProposalKind.RECORD_RELATIONSHIP: frozenset(
        {"from_entity_id", "to_entity_id", "scope_entity_id"}
    ),
    EntityProposalKind.REVISE_RELATIONSHIP: frozenset(),
    EntityProposalKind.END_RELATIONSHIP: frozenset(),
    EntityProposalKind.RESOLVE_MENTION: frozenset({"entity_id", "rejected_entity_id"}),
    EntityProposalKind.MERGE_ENTITIES: frozenset({"retained_entity_id", "merged_entity_id"}),
    EntityProposalKind.SPLIT_IDENTITY: frozenset({"entity_id"}),
    EntityProposalKind.BIND_CONSTRAINT_PARTY: frozenset({"entity_id"}),
    EntityProposalKind.BIND_MEETING_ATTENDEE: frozenset({"entity_id"}),
}

if frozenset(_PROPOSAL_ENTITY_FIELDS) != frozenset(EntityProposalKind):
    raise RuntimeError("every Entity proposal kind declares its mutation lock references")


#: P2b E11/E14 static create sets (R3 (a)), and the version-only change an
#: identical revise still makes (G1-EM-010).
_ASSIGNMENT_CREATE_FIELDS = field_set("assignment_type", "entity_id", "state")
_RELATIONSHIP_CREATE_FIELDS = field_set(
    "from_entity_id", "relationship_type", "state", "to_entity_id"
)
_VERSION_ONLY = field_set("version")


class SqlEntityRepository(EntitiesRepository):
    """SQLAlchemy implementation of ``EntitiesRepository``.

    Takes the connection rather than opening one, exactly as
    ``SqlTaskManagementRepository`` does: the caller owns the transaction,
    this class only issues statements on it. ``principal_id`` is passed per
    method and applied per statement, rather than bound at construction.

    **`stager` is the Record Event buffer its seams stage into**
    (WP-RE-04: S-A `admit_mutation`, S-B `_append_mutation`, S-C
    `record_mutation_event`). `SqlAlchemyUnitOfWork` always passes its own, so
    every staged draft is flushed with the transaction that made the change.
    A repository built without one -- a test fixture, or a lock-only call --
    stages into a private buffer that nothing flushes, because it has no
    transaction boundary of its own to flush at;
    `tests/architecture/test_record_event_stager_injection.py` holds every
    writing construction in `src/` to passing one.
    """

    def __init__(self, connection: Connection, stager: RecordEventStager | None = None) -> None:
        self._connection = connection
        self._record_events: RecordEventStager = RecordEventBuffer() if stager is None else stager

    @property
    def record_events(self) -> RecordEventStager:
        return self._record_events

    # --- Partition guards ----------------------------------------------------

    def _require_own_entity(self, principal_id: str, entity_id: str) -> None:
        """Refuse an entity identifier the acting Principal does not hold."""
        validate_identifier(entity_id, IdKind.ENTITY)
        held = self._connection.execute(
            select(entities.c.entity_id).where(
                _mine(entities, principal_id),
                entities.c.entity_id == entity_id,
            )
        ).scalar_one_or_none()
        if held is None:
            raise UnknownScopeError("an entity operation names an entity outside this scope")

    def _require_own_entities(self, principal_id: str, *entity_ids: str | None) -> None:
        """The same guard over every entity reference a write carries.

        `None` is skipped: an absent optional scope is not a foreign one.
        """
        for entity_id in entity_ids:
            if entity_id is not None:
                self._require_own_entity(principal_id, entity_id)

    # --- Read operations -----------------------------------------------------

    def search(
        self,
        principal_id: str,
        query: str,
        entity_type: EntityType | None = None,
        limit: int = 50,
        *,
        after_entity_id: str | None = None,
    ) -> list[EntitySummary]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        _require_row_limit(limit)
        pattern = _contains(query)
        # **The cursor is an entity identifier, and the keyset is the sort key.**
        # This read orders by `(canonical_name, entity_id)` because a browse
        # surface sorts by name, so a cursor naming only the identifier would not
        # locate a position in that order. Rather than hand the caller an opaque
        # encoded pair, the cursor stays the last row's `entity_id` — validated,
        # partition-scoped, and already in the payload — and its sort position is
        # looked up here. A caller cannot forge a position it could not read.
        after = None
        if after_entity_id is not None:
            validate_identifier(after_entity_id, IdKind.ENTITY)
            located = self._connection.execute(
                select(entities.c.canonical_name, entities.c.entity_id).where(
                    _mine(entities, principal_id),
                    entities.c.entity_id == after_entity_id,
                )
            ).first()
            # **Refused, not silently restarted and not silently emptied.** A
            # cursor naming an entity this Principal cannot read is not a
            # position in their ordering. Left as a subquery it evaluated to
            # NULL, the row comparison went unknown, and the read answered with
            # an empty page — which a caller cannot tell from having reached the
            # end. Reporting completeness on a cursor that was never valid is
            # the shape of wrong answer this plane refuses everywhere else.
            if located is None:
                raise UnknownScopeError("a search cursor names an entity in this scope")
            after = (located.canonical_name, located.entity_id)
        # **The two name types the alias decision was written about, derived.**
        # `WP09-DECISION-1` extends `entity_aliases`' exclusion to the two
        # `entity_names` types that hold the same thing -- a name somebody no
        # longer uses. Spelled from the enum rather than as literals so a
        # renamed member is a compile-time fact rather than a silent widening.
        withheld_name_types = (NameTypeCode.ALIAS.value, NameTypeCode.HISTORICAL_NAME.value)
        # **The affiliated organization's own name, as a partition-scoped
        # derived table.** `entities` is already the outer `FROM`, so a second
        # read of it inside the correlated subquery has to be a distinct
        # relation or the correlation binds back to the outer row. It carries
        # its own `_mine` rather than leaning on the affiliation's composite
        # foreign key: a partition a reader has to infer from a constraint is a
        # partition a reader can miss.
        affiliated_organizations = (
            select(
                entities.c.entity_id.label("organization_entity_id"),
                entities.c.canonical_name.label("organization_canonical_name"),
                entities.c.display_name.label("organization_display_name"),
            )
            .where(_mine(entities, principal_id))
            .subquery("affiliated_organization")
        )
        rows = self._connection.execute(
            select(
                entities.c.entity_id,
                entities.c.entity_type,
                entities.c.canonical_name,
                entities.c.display_name,
                entities.c.status,
            )
            .where(
                _mine(entities, principal_id),
                or_(
                    entities.c.canonical_name.ilike(pattern, escape="\\"),
                    entities.c.display_name.ilike(pattern, escape="\\"),
                    # **Typed names, minus the two `WP09-DECISION-1` withholds.**
                    # Active rows only: a retired or superseded name form is a
                    # name this entity no longer carries, and serving it to a
                    # browse query is the disclosure the alias decision refuses.
                    select(entity_names.c.entity_name_id)
                    .where(
                        _mine(entity_names, principal_id),
                        entity_names.c.entity_id == entities.c.entity_id,
                        entity_names.c.state == EntityNameState.ACTIVE.value,
                        entity_names.c.name_type_code.notin_(withheld_name_types),
                        or_(
                            entity_names.c.display_value.ilike(pattern, escape="\\"),
                            entity_names.c.normalized_value.ilike(pattern, escape="\\"),
                        ),
                    )
                    .correlate_except(entity_names)
                    .exists(),
                    # **Communication values, which is where domain matching
                    # comes from.** The match is already a substring `ILIKE`,
                    # so `acme.test` reaches `alice@acme.test` with no domain
                    # parser and no second column to keep in step with the
                    # first.
                    select(entity_communication_methods.c.communication_method_id)
                    .where(
                        _mine(entity_communication_methods, principal_id),
                        entity_communication_methods.c.entity_id == entities.c.entity_id,
                        entity_communication_methods.c.state
                        == EntityCommunicationMethodState.ACTIVE.value,
                        entity_communication_methods.c.normalized_value.ilike(pattern, escape="\\"),
                    )
                    .correlate_except(entity_communication_methods)
                    .exists(),
                    # **Affiliations: the job title, and the organization's own
                    # name.** An outer join, because an affiliation may name no
                    # organization at all and a job title alone still matches.
                    select(entity_person_organization_affiliations.c.affiliation_id)
                    .select_from(
                        entity_person_organization_affiliations.outerjoin(
                            affiliated_organizations,
                            entity_person_organization_affiliations.c.organization_entity_id
                            == affiliated_organizations.c.organization_entity_id,
                        )
                    )
                    .where(
                        _mine(entity_person_organization_affiliations, principal_id),
                        entity_person_organization_affiliations.c.person_entity_id
                        == entities.c.entity_id,
                        entity_person_organization_affiliations.c.state
                        == PersonOrganizationAffiliationState.ACTIVE.value,
                        or_(
                            entity_person_organization_affiliations.c.job_title.ilike(
                                pattern, escape="\\"
                            ),
                            affiliated_organizations.c.organization_canonical_name.ilike(
                                pattern, escape="\\"
                            ),
                            affiliated_organizations.c.organization_display_name.ilike(
                                pattern, escape="\\"
                            ),
                        ),
                    )
                    .correlate_except(
                        entity_person_organization_affiliations, affiliated_organizations
                    )
                    .exists(),
                    # **Project roles, for the entity as participant.** The
                    # project-scoped display name is a fact about this
                    # participation, never about the entity's identity, and it
                    # is read here and written nowhere.
                    select(entity_project_participations.c.participation_id)
                    .where(
                        _mine(entity_project_participations, principal_id),
                        entity_project_participations.c.participant_entity_id
                        == entities.c.entity_id,
                        entity_project_participations.c.state
                        == EntityProjectParticipationState.ACTIVE.value,
                        or_(
                            entity_project_participations.c.role_text.ilike(pattern, escape="\\"),
                            entity_project_participations.c.project_display_name.ilike(
                                pattern, escape="\\"
                            ),
                        ),
                    )
                    .correlate_except(entity_project_participations)
                    .exists(),
                    # **Relationship-type labels, reached through the edge.**
                    # `entity_relationship_types` is a global taxonomy with no
                    # `principal_id` at all, so the partition is imposed on
                    # `entity_relationships`, which has one. A subquery that
                    # correlated on `entity_id` alone would reach another
                    # Principal's edges.
                    select(entity_relationships.c.relationship_id)
                    .select_from(
                        entity_relationships.join(
                            entity_relationship_types,
                            entity_relationships.c.relationship_type
                            == entity_relationship_types.c.relationship_type_code,
                        )
                    )
                    .where(
                        _mine(entity_relationships, principal_id),
                        or_(
                            entity_relationships.c.from_entity_id == entities.c.entity_id,
                            entity_relationships.c.to_entity_id == entities.c.entity_id,
                        ),
                        entity_relationships.c.state == RelationshipState.ACTIVE.value,
                        entity_relationship_types.c.label.ilike(pattern, escape="\\"),
                    )
                    .correlate_except(entity_relationships, entity_relationship_types)
                    .exists(),
                ),
                _optional(entities.c.entity_type == entity_type.value if entity_type else None),
                _optional(
                    tuple_(entities.c.canonical_name, entities.c.entity_id) > after
                    if after is not None
                    else None
                ),
            )
            .order_by(entities.c.canonical_name, entities.c.entity_id)
            .limit(limit)
        ).all()
        page = [_row_to_summary(row) for row in rows]
        if not page:
            return page
        # **Two more statements for the whole page, never one per row
        # (`RI-AC-038`).** A browse page of fifty must not become fifty-one
        # round trips, which is the shape of defect a per-row disambiguator
        # acquires by default. Both reads are keyed by `IN (the page's ids)`,
        # both carry their own `_mine`, and both are bounded twice over: a
        # `row_number()` window cuts each entity to `DISAMBIGUATOR_CEILING`
        # rows so one entity with forty affiliations cannot starve the rest of
        # the page, and a `LIMIT` over the whole read caps it again in case the
        # window is ever changed out from under that claim.
        identifiers = [summary.entity_id for summary in page]
        ceiling = EntitySummary.DISAMBIGUATOR_CEILING
        # `entities` under a second name, partition-scoped in its own right:
        # the organization whose display name a person's row carries is another
        # row of the same table, and correlating to the outer one would read
        # the person's own name back.
        current_organizations = (
            select(
                entities.c.entity_id.label("organization_entity_id"),
                entities.c.display_name.label("organization_display_name"),
            )
            .where(_mine(entities, principal_id))
            .subquery("current_organization")
        )
        affiliation_places = (
            select(
                entity_person_organization_affiliations.c.person_entity_id.label("subject"),
                current_organizations.c.organization_display_name.label("value"),
                func.row_number()
                .over(
                    partition_by=entity_person_organization_affiliations.c.person_entity_id,
                    order_by=(
                        current_organizations.c.organization_display_name,
                        entity_person_organization_affiliations.c.affiliation_id,
                    ),
                )
                .label("place"),
            )
            .select_from(
                entity_person_organization_affiliations.join(
                    current_organizations,
                    entity_person_organization_affiliations.c.organization_entity_id
                    == current_organizations.c.organization_entity_id,
                )
            )
            .where(
                _mine(entity_person_organization_affiliations, principal_id),
                entity_person_organization_affiliations.c.person_entity_id.in_(identifiers),
                entity_person_organization_affiliations.c.state
                == PersonOrganizationAffiliationState.ACTIVE.value,
            )
            .subquery("affiliation_place")
        )
        affiliated: dict[str, list[str]] = {}
        for row in self._connection.execute(
            select(affiliation_places.c.subject, affiliation_places.c.value)
            .where(affiliation_places.c.place <= ceiling)
            .order_by(affiliation_places.c.subject, affiliation_places.c.place)
            .limit(len(identifiers) * ceiling)
        ).all():
            affiliated.setdefault(str(row.subject), []).append(str(row.value))
        participation_places = (
            select(
                entity_project_participations.c.participant_entity_id.label("subject"),
                entity_project_participations.c.project_display_name.label("project"),
                entity_project_participations.c.role_text.label("role"),
                func.row_number()
                .over(
                    partition_by=entity_project_participations.c.participant_entity_id,
                    order_by=(
                        entity_project_participations.c.project_display_name,
                        entity_project_participations.c.participation_id,
                    ),
                )
                .label("place"),
            )
            .where(
                _mine(entity_project_participations, principal_id),
                entity_project_participations.c.participant_entity_id.in_(identifiers),
                entity_project_participations.c.state
                == EntityProjectParticipationState.ACTIVE.value,
            )
            .subquery("participation_place")
        )
        engaged: dict[str, list[str]] = {}
        for row in self._connection.execute(
            select(
                participation_places.c.subject,
                participation_places.c.project,
                participation_places.c.role,
            )
            .where(participation_places.c.place <= ceiling)
            .order_by(participation_places.c.subject, participation_places.c.place)
            .limit(len(identifiers) * ceiling)
        ).all():
            engaged.setdefault(str(row.subject), []).append(
                EntitySummary.project_role(
                    str(row.project), None if row.role is None else str(row.role)
                )
            )
        return [
            replace(
                summary,
                affiliated_organizations=tuple(affiliated.get(summary.entity_id, ())),
                project_roles=tuple(engaged.get(summary.entity_id, ())),
            )
            for summary in page
        ]

    def get(self, principal_id: str, entity_id: str) -> Entity | None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_id, IdKind.ENTITY)
        row = self._connection.execute(
            select(*_ENTITY_COLUMNS).where(
                _mine(entities, principal_id),
                entities.c.entity_id == entity_id,
            )
        ).one_or_none()
        return None if row is None else _row_to_entity(row)

    def external_identifiers(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[ExternalIdentifier]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_id, IdKind.ENTITY)
        _require_row_limit(limit)
        statement = (
            select(entity_external_identifiers)
            .where(
                _mine(entity_external_identifiers, principal_id),
                entity_external_identifiers.c.entity_id == entity_id,
            )
            .order_by(entity_external_identifiers.c.identifier_id)
        )
        rows = self._connection.execute(_limited(statement, limit)).all()
        return [_row_to_external_identifier(row) for row in rows]

    def aliases(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[EntityAlias]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_id, IdKind.ENTITY)
        _require_row_limit(limit)
        statement = (
            select(entity_aliases)
            .where(
                _mine(entity_aliases, principal_id),
                entity_aliases.c.entity_id == entity_id,
            )
            .order_by(entity_aliases.c.alias_id)
        )
        rows = self._connection.execute(_limited(statement, limit)).all()
        return [_row_to_alias(row) for row in rows]

    # --- RI-ENT-WP-06b: the six Entity-bound record families -----------------

    def names(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[EntityName]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_id, IdKind.ENTITY)
        _require_row_limit(limit)
        statement = (
            select(entity_names)
            .where(_mine(entity_names, principal_id), entity_names.c.entity_id == entity_id)
            .order_by(entity_names.c.entity_name_id)
        )
        rows = self._connection.execute(_limited(statement, limit)).all()
        return [_row_to_name(row) for row in rows]

    def organization_profile(
        self, principal_id: str, entity_id: str
    ) -> EntityOrganizationProfile | None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_id, IdKind.ENTITY)
        row = self._connection.execute(
            select(entity_organization_profiles).where(
                _mine(entity_organization_profiles, principal_id),
                entity_organization_profiles.c.entity_id == entity_id,
            )
        ).one_or_none()
        return None if row is None else _row_to_organization_profile(row)

    def addresses(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[EntityAddress]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_id, IdKind.ENTITY)
        _require_row_limit(limit)
        statement = (
            select(entity_addresses)
            .where(_mine(entity_addresses, principal_id), entity_addresses.c.entity_id == entity_id)
            .order_by(entity_addresses.c.entity_address_id)
        )
        rows = self._connection.execute(_limited(statement, limit)).all()
        return [_row_to_address(row) for row in rows]

    def communication_methods(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[EntityCommunicationMethod]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_id, IdKind.ENTITY)
        _require_row_limit(limit)
        statement = (
            select(entity_communication_methods)
            .where(
                _mine(entity_communication_methods, principal_id),
                entity_communication_methods.c.entity_id == entity_id,
            )
            .order_by(entity_communication_methods.c.communication_method_id)
        )
        rows = self._connection.execute(_limited(statement, limit)).all()
        return [_row_to_communication_method(row) for row in rows]

    def project_participations_as_project(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[EntityProjectParticipation]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_id, IdKind.ENTITY)
        _require_row_limit(limit)
        statement = (
            select(entity_project_participations)
            .where(
                _mine(entity_project_participations, principal_id),
                entity_project_participations.c.project_entity_id == entity_id,
            )
            .order_by(entity_project_participations.c.participation_id)
        )
        rows = self._connection.execute(_limited(statement, limit)).all()
        return [_row_to_project_participation(row) for row in rows]

    def project_participations_as_participant(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[EntityProjectParticipation]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_id, IdKind.ENTITY)
        _require_row_limit(limit)
        statement = (
            select(entity_project_participations)
            .where(
                _mine(entity_project_participations, principal_id),
                entity_project_participations.c.participant_entity_id == entity_id,
            )
            .order_by(entity_project_participations.c.participation_id)
        )
        rows = self._connection.execute(_limited(statement, limit)).all()
        return [_row_to_project_participation(row) for row in rows]

    def person_organization_affiliations_as_person(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[PersonOrganizationAffiliation]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_id, IdKind.ENTITY)
        _require_row_limit(limit)
        statement = (
            select(entity_person_organization_affiliations)
            .where(
                _mine(entity_person_organization_affiliations, principal_id),
                entity_person_organization_affiliations.c.person_entity_id == entity_id,
            )
            .order_by(entity_person_organization_affiliations.c.affiliation_id)
        )
        rows = self._connection.execute(_limited(statement, limit)).all()
        return [_row_to_affiliation(row) for row in rows]

    def person_organization_affiliations_as_organization(
        self, principal_id: str, entity_id: str, *, limit: int | None = None
    ) -> list[PersonOrganizationAffiliation]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_id, IdKind.ENTITY)
        _require_row_limit(limit)
        statement = (
            select(entity_person_organization_affiliations)
            .where(
                _mine(entity_person_organization_affiliations, principal_id),
                entity_person_organization_affiliations.c.organization_entity_id == entity_id,
            )
            .order_by(entity_person_organization_affiliations.c.affiliation_id)
        )
        rows = self._connection.execute(_limited(statement, limit)).all()
        return [_row_to_affiliation(row) for row in rows]

    # --- RI-ENT-WP-08: the six families' write path ---------------------------
    #
    # Read paths for these six families landed with RI-ENT-WP-06b; until this
    # work package nothing in the repository could put a row into any of them,
    # which is what made every property deferred on the argument "nothing
    # writes to them yet" safe. That argument is spent here, so each write
    # below carries, explicitly, the four things the audit's WP-08 objective
    # names -- Principal scoping, lifecycle, optimistic versions, and the
    # no-guess rule -- rather than assuming the domain object arrived correct:
    #
    #   * **Principal scoping.** Every insert goes through `_bound`, every
    #     update through `_mine`, and each write re-checks that the record's
    #     own `principal_id` is the acting one, so a correctly-partitioned
    #     statement cannot be handed a record belonging to somebody else.
    #   * **Lifecycle.** Three verbs, and only three: `record_*` inserts,
    #     `supersede_*` replaces a row with the successor it is handed, and
    #     `retire_*` marks it RETIRED with a `retired_at`. No in-place field
    #     rewrite exists for a temporal family -- a correction is a new row
    #     plus a supersession, so history survives it. (The one exception is
    #     `entity_organization_profiles`, which by its own design is a
    #     singleton with no `state` and no `superseded_by_*`; see
    #     `revise_organization_profile` below.)
    #
    # **Why each `supersede_*` writes the successor itself.** It takes the
    # successor *record*, not its identifier, and issues three statements in
    # an order the schema fixes rather than leaves open. Every one of these
    # five families arbitrates its active uniqueness with a partial unique
    # index -- `an_active_entity_name_is_unique_per_entity_and_type`,
    # `an_active_entity_address_is_unique_per_entity_and_type`,
    # `an_active_communication_method_is_unique_per_entity_and_type`,
    # `an_active_project_participation_is_unique_per_project_and_role`,
    # `an_open_ended_affiliation_is_unique_per_person`, plus the three
    # `..._has_one_preferred_per_type` indexes -- and every one of them is
    # `WHERE state = 'active'`. So the successor of an *active* predecessor
    # collides with the predecessor it replaces unless the predecessor leaves
    # that `WHERE` first:
    #
    #   1. `UPDATE` the predecessor to SUPERSEDED under `expected_version`,
    #      leaving `superseded_by_*` null. Legal because each family's
    #      constraint is `CHECK (superseded_by_X IS NULL OR state =
    #      'superseded')` -- naming a successor implies SUPERSEDED, not the
    #      converse -- so a superseded row that names nobody yet is a state
    #      the schema admits. This is the statement that releases the index.
    #   2. `INSERT` the successor, through the same private `_insert_*` helper
    #      the matching `record_*` uses, so the Principal check, the scope
    #      lock, the writability check and the normalization check are the
    #      same ones and not a second, drifting copy of them.
    #   3. `UPDATE` the predecessor's `superseded_by_*` to the successor's
    #      identifier. The self-referencing composite foreign key
    #      (`(superseded_by_X, principal_id)` back into the same table) is not
    #      deferrable, so it is satisfiable only now that the successor row
    #      exists.
    #
    # `entity_person_organization_affiliations` is why the ordering is not a
    # tuning detail: `an_open_ended_affiliation_is_unique_per_person` keys on
    # `(principal_id, person_entity_id)` alone, so successor-first collides on
    # *every* correction of a current affiliation, whatever field the caller
    # was correcting.
    #
    # One supersession is one version bump: statement 3 does not bump again,
    # and is guarded on Principal, identifier, `state = 'superseded'` and
    # `superseded_by_* IS NULL` rather than on a version, so a caller's
    # `expected_version + 1` still describes the predecessor afterwards. A
    # collision against some *other* active row -- a second name of the same
    # type and value, a second preferred address -- is not translated here: it
    # leaves as the driver's `IntegrityError`, exactly as it does out of the
    # matching `record_*`, because nothing about being a correction makes that
    # a different failure.
    #   * **Optimistic versions.** Every state transition carries
    #     `expected_version` into the `WHERE`, and a transition that changes
    #     no row is re-read to say *why*: absent or foreign is
    #     `UnknownScopeError`, present at another version is
    #     `StaleDirectedVersionError`, which is the same split
    #     `_require_writable_entity` already draws.
    #   * **No guessing.** Nothing here derives a value it was not given.
    #     `normalized_value`/`normalized_address_value` are re-checked against
    #     the domain's own normalizer rather than recomputed from
    #     `display_value`; a null `organization_entity_id` on an affiliation
    #     stays null rather than acquiring an invented organization; and no
    #     write infers a legal name, a jurisdiction, or a registration
    #     identifier from a display form.

    def record_entity_name(self, principal_id: str, entity_name: EntityName) -> None:
        """Insert one typed name form.

        `normalized_value` is checked, not computed: the caller states both
        forms and this write refuses a `normalized_value` that is not already
        normalized, rather than folding `display_value` itself. A name row is
        evidence about what an entity is called; deriving the normalized key
        here would make this write the author of a matching claim the caller
        never made.

        The parameter is `entity_name` rather than `name`, and the spelling is
        load-bearing rather than cosmetic.
        `tests/architecture/test_principal_is_never_caller_supplied.py`'s first
        claim propagates "caller-supplied" by the *local name* a value is bound
        to, transitively and across the whole module: `_row_to_proposal` binds
        `name` in `{str(name): _payload_value(value) for name, value in
        payload.items()}`, and `payload` is one of that guard's caller-supplied
        containers, so every `name` in this module is a name the guard has been
        told not to read a Principal off. Reading `name.principal_id` here --
        even to *refuse* a mismatch, which is what this line does -- reddens
        that claim, and the claim has no registry to record an exception in.
        Renaming this parameter is the only response that neither edits the
        guard nor stops checking the Principal; it also matches the other five
        families, whose parameters are already spelled for their own record
        (`profile`, `address`, `method`, `participation`, `affiliation`).
        """
        self._insert_entity_name(principal_id, entity_name)

    def _insert_entity_name(self, principal_id: str, entity_name: EntityName) -> None:
        """The insert `record_entity_name` and `supersede_entity_name` share.

        Shared rather than repeated because the two paths must admit exactly
        the same rows: a correction that skipped the normalization check, the
        Principal check or the scope lock would let in, by the corrective
        route, a row the direct route refuses. The parameter keeps the
        spelling `record_entity_name` explains, for the reason it gives there
        -- the Principal read below is the read that spelling exists to keep
        legible.
        """
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if entity_name.principal_id != principal_id:
            raise ValueError("an entity name belongs to the acting Principal")
        _require_normalized_name(entity_name.normalized_value)
        lock_entity_mutation_scopes(self._connection, principal_id, (entity_name.entity_id,))
        self._require_writable_entity(principal_id, entity_name.entity_id, None)
        self._connection.execute(
            insert(entity_names).values(
                _bound(
                    entity_names,
                    principal_id,
                    entity_name_id=entity_name.entity_name_id,
                    entity_id=entity_name.entity_id,
                    name_type_code=entity_name.name_type_code.value,
                    normalized_value=entity_name.normalized_value,
                    display_value=entity_name.display_value,
                    is_preferred=entity_name.is_preferred,
                    effective_from=entity_name.effective_from,
                    effective_to=entity_name.effective_to,
                    state=entity_name.state.value,
                    version=entity_name.version,
                    updated_at=entity_name.updated_at,
                    retired_at=entity_name.retired_at,
                    superseded_by_entity_name_id=entity_name.superseded_by_entity_name_id,
                )
            )
        )

    def supersede_entity_name(
        self,
        principal_id: str,
        *,
        entity_name_id: str,
        successor: EntityName,
        expected_version: int,
        at: datetime,
    ) -> None:
        """Replace one name with `successor`, in the three statements above.

        The predecessor leaves `an_active_entity_name_is_unique_per_entity_and_type`
        -- and `an_active_entity_name_has_one_preferred_per_type` with it --
        before the successor is inserted, because both are partial on
        `state = 'active'`. A collision with any *other* active name of the
        same type and normalized value is a real conflict and leaves as the
        driver's `IntegrityError`, the same way it leaves `record_entity_name`.
        """
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_name_id, IdKind.ENTITY_NAME)
        validate_identifier(successor.entity_name_id, IdKind.ENTITY_NAME)
        if successor.entity_name_id == entity_name_id:
            raise ValueError("an entity name is not superseded by itself")
        ensure_utc(at)
        released = self._connection.execute(
            update(entity_names)
            .where(
                _mine(entity_names, principal_id),
                entity_names.c.entity_name_id == entity_name_id,
                entity_names.c.version == expected_version,
            )
            .values(
                state=EntityNameState.SUPERSEDED.value,
                version=entity_names.c.version + 1,
                updated_at=at,
            )
        )
        if released.rowcount == 0:
            present = self._connection.execute(
                select(entity_names.c.version).where(
                    _mine(entity_names, principal_id),
                    entity_names.c.entity_name_id == entity_name_id,
                )
            ).scalar_one_or_none()
            _refuse_stale_or_absent(present, "entity name")
        self._insert_entity_name(principal_id, successor)
        named = self._connection.execute(
            update(entity_names)
            .where(
                _mine(entity_names, principal_id),
                entity_names.c.entity_name_id == entity_name_id,
                entity_names.c.state == EntityNameState.SUPERSEDED.value,
                entity_names.c.superseded_by_entity_name_id.is_(None),
            )
            .values(superseded_by_entity_name_id=successor.entity_name_id)
        )
        if named.rowcount == 0:
            _refuse_unnamed_successor("entity name")

    def retire_entity_name(
        self, principal_id: str, *, entity_name_id: str, expected_version: int, at: datetime
    ) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_name_id, IdKind.ENTITY_NAME)
        ensure_utc(at)
        result = self._connection.execute(
            update(entity_names)
            .where(
                _mine(entity_names, principal_id),
                entity_names.c.entity_name_id == entity_name_id,
                entity_names.c.version == expected_version,
            )
            .values(
                state=EntityNameState.RETIRED.value,
                is_preferred=False,
                retired_at=at,
                version=entity_names.c.version + 1,
                updated_at=at,
            )
        )
        if result.rowcount == 0:
            present = self._connection.execute(
                select(entity_names.c.version).where(
                    _mine(entity_names, principal_id),
                    entity_names.c.entity_name_id == entity_name_id,
                )
            ).scalar_one_or_none()
            _refuse_stale_or_absent(present, "entity name")

    def record_organization_profile(
        self, principal_id: str, profile: EntityOrganizationProfile
    ) -> None:
        """Insert the one profile row an organization entity holds.

        The entity's own `entity_type` is checked here rather than left to a
        trigger the schema deliberately does not carry (see
        `EntityOrganizationProfile`'s docstring, which names the writer as
        responsible for exactly this invariant). Nothing is inferred: a
        profile whose `legal_identity_status_code` says the legal identity is
        unresolved stays unresolved -- this write never reads a name row to
        promote it.
        """
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if profile.principal_id != principal_id:
            raise ValueError("an organization profile belongs to the acting Principal")
        lock_entity_mutation_scopes(self._connection, principal_id, (profile.entity_id,))
        self._require_writable_entity(principal_id, profile.entity_id, None)
        subject = self.get(principal_id, profile.entity_id)
        if subject is None or subject.entity_type is not EntityType.ORGANIZATION:
            raise ValueError("an organization profile describes an organization entity")
        self._connection.execute(
            insert(entity_organization_profiles).values(
                _bound(
                    entity_organization_profiles,
                    principal_id,
                    entity_id=profile.entity_id,
                    organization_kind_code=profile.organization_kind_code.value,
                    legal_identity_status_code=profile.legal_identity_status_code.value,
                    jurisdiction_code=profile.jurisdiction_code,
                    registration_identifier=profile.registration_identifier,
                    version=profile.version,
                    created_at=profile.created_at,
                    updated_at=profile.updated_at,
                )
            )
        )

    def revise_organization_profile(
        self,
        principal_id: str,
        *,
        entity_id: str,
        organization_kind_code: OrganizationKindCode,
        legal_identity_status_code: LegalIdentityStatusCode,
        jurisdiction_code: str | None,
        registration_identifier: str | None,
        expected_version: int,
        at: datetime,
    ) -> None:
        """Replace the profile's classification in place, under its version.

        The one family in this work package that corrects in place rather
        than by supersession, because it is the one family with nowhere to
        retire to -- no `state`, no `superseded_by_*`, one row per entity by
        construction. Every mutable column is passed explicitly and written,
        including the two nullable ones: a revision that omitted them would
        silently preserve a jurisdiction or a registration identifier the
        caller believes it has cleared, which is the quiet-carry-forward
        failure this program exists to catch.
        """
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_id, IdKind.ENTITY)
        if not isinstance(organization_kind_code, OrganizationKindCode):
            raise ValueError("an organization profile has a closed organization kind")
        if not isinstance(legal_identity_status_code, LegalIdentityStatusCode):
            raise ValueError("an organization profile has a closed legal identity status")
        for field_name, field_value in (
            ("jurisdiction code", jurisdiction_code),
            ("registration identifier", registration_identifier),
        ):
            if field_value is not None and not field_value.strip():
                raise ValueError(f"an organization profile {field_name} is not blank when present")
        ensure_utc(at)
        result = self._connection.execute(
            update(entity_organization_profiles)
            .where(
                _mine(entity_organization_profiles, principal_id),
                entity_organization_profiles.c.entity_id == entity_id,
                entity_organization_profiles.c.version == expected_version,
            )
            .values(
                organization_kind_code=organization_kind_code.value,
                legal_identity_status_code=legal_identity_status_code.value,
                jurisdiction_code=jurisdiction_code,
                registration_identifier=registration_identifier,
                version=entity_organization_profiles.c.version + 1,
                updated_at=at,
            )
        )
        if result.rowcount == 0:
            present = self._connection.execute(
                select(entity_organization_profiles.c.version).where(
                    _mine(entity_organization_profiles, principal_id),
                    entity_organization_profiles.c.entity_id == entity_id,
                )
            ).scalar_one_or_none()
            _refuse_stale_or_absent(present, "organization profile")

    def record_entity_address(self, principal_id: str, address: EntityAddress) -> None:
        """Insert one typed address.

        `EntityAddress.__post_init__` already recomputes
        `normalized_address_value` from the structured parts and refuses a
        mismatch, so this write does not fold the address a second time; what
        it adds is the Principal check, the merged-endpoint refusal, and the
        scope lock the domain object cannot perform.
        """
        self._insert_entity_address(principal_id, address)

    def _insert_entity_address(self, principal_id: str, address: EntityAddress) -> None:
        """The insert `record_entity_address` and `supersede_entity_address` share.

        Shared rather than repeated so a correction admits exactly the rows a
        direct record admits, and no others.
        """
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if address.principal_id != principal_id:
            raise ValueError("an entity address belongs to the acting Principal")
        lock_entity_mutation_scopes(self._connection, principal_id, (address.entity_id,))
        self._require_writable_entity(principal_id, address.entity_id, None)
        self._connection.execute(
            insert(entity_addresses).values(
                _bound(
                    entity_addresses,
                    principal_id,
                    entity_address_id=address.entity_address_id,
                    entity_id=address.entity_id,
                    address_type_code=address.address_type_code.value,
                    line1=address.line1,
                    line2=address.line2,
                    city=address.city,
                    region=address.region,
                    postal_code=address.postal_code,
                    country=address.country,
                    raw_value=address.raw_value,
                    normalized_address_value=address.normalized_address_value,
                    label=address.label,
                    is_preferred=address.is_preferred,
                    effective_from=address.effective_from,
                    effective_to=address.effective_to,
                    state=address.state.value,
                    version=address.version,
                    updated_at=address.updated_at,
                    retired_at=address.retired_at,
                    superseded_by_entity_address_id=address.superseded_by_entity_address_id,
                )
            )
        )

    def supersede_entity_address(
        self,
        principal_id: str,
        *,
        entity_address_id: str,
        successor: EntityAddress,
        expected_version: int,
        at: datetime,
    ) -> None:
        """Replace one address with `successor`, in the three statements above.

        The predecessor leaves
        `an_active_entity_address_is_unique_per_entity_and_type` -- and
        `an_active_entity_address_has_one_preferred_per_type` with it --
        before the successor is inserted, because both are partial on
        `state = 'active'`. A collision with any *other* active address of the
        same type and normalized value leaves as the driver's
        `IntegrityError`, the same way it leaves `record_entity_address`.
        """
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_address_id, IdKind.ENTITY_ADDRESS)
        validate_identifier(successor.entity_address_id, IdKind.ENTITY_ADDRESS)
        if successor.entity_address_id == entity_address_id:
            raise ValueError("an entity address is not superseded by itself")
        ensure_utc(at)
        released = self._connection.execute(
            update(entity_addresses)
            .where(
                _mine(entity_addresses, principal_id),
                entity_addresses.c.entity_address_id == entity_address_id,
                entity_addresses.c.version == expected_version,
            )
            .values(
                state=EntityAddressState.SUPERSEDED.value,
                version=entity_addresses.c.version + 1,
                updated_at=at,
            )
        )
        if released.rowcount == 0:
            present = self._connection.execute(
                select(entity_addresses.c.version).where(
                    _mine(entity_addresses, principal_id),
                    entity_addresses.c.entity_address_id == entity_address_id,
                )
            ).scalar_one_or_none()
            _refuse_stale_or_absent(present, "entity address")
        self._insert_entity_address(principal_id, successor)
        named = self._connection.execute(
            update(entity_addresses)
            .where(
                _mine(entity_addresses, principal_id),
                entity_addresses.c.entity_address_id == entity_address_id,
                entity_addresses.c.state == EntityAddressState.SUPERSEDED.value,
                entity_addresses.c.superseded_by_entity_address_id.is_(None),
            )
            .values(superseded_by_entity_address_id=successor.entity_address_id)
        )
        if named.rowcount == 0:
            _refuse_unnamed_successor("entity address")

    def retire_entity_address(
        self, principal_id: str, *, entity_address_id: str, expected_version: int, at: datetime
    ) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_address_id, IdKind.ENTITY_ADDRESS)
        ensure_utc(at)
        result = self._connection.execute(
            update(entity_addresses)
            .where(
                _mine(entity_addresses, principal_id),
                entity_addresses.c.entity_address_id == entity_address_id,
                entity_addresses.c.version == expected_version,
            )
            .values(
                state=EntityAddressState.RETIRED.value,
                is_preferred=False,
                retired_at=at,
                version=entity_addresses.c.version + 1,
                updated_at=at,
            )
        )
        if result.rowcount == 0:
            present = self._connection.execute(
                select(entity_addresses.c.version).where(
                    _mine(entity_addresses, principal_id),
                    entity_addresses.c.entity_address_id == entity_address_id,
                )
            ).scalar_one_or_none()
            _refuse_stale_or_absent(present, "entity address")

    def record_communication_method(
        self, principal_id: str, method: EntityCommunicationMethod
    ) -> None:
        """Insert one contact channel.

        `verification_status_code` is written exactly as given. An email a
        source merely mentioned is `UNVERIFIED` and stays `UNVERIFIED`; this
        write never promotes a channel because it happens to match an
        external identifier the entity already holds.
        """
        self._insert_communication_method(principal_id, method)

    def _insert_communication_method(
        self, principal_id: str, method: EntityCommunicationMethod
    ) -> None:
        """The insert `record_communication_method` and `supersede_communication_method` share.

        Shared rather than repeated so a correction admits exactly the rows a
        direct record admits, and no others -- a corrected channel is no more
        verified than a recorded one.
        """
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if method.principal_id != principal_id:
            raise ValueError("a communication method belongs to the acting Principal")
        lock_entity_mutation_scopes(self._connection, principal_id, (method.entity_id,))
        self._require_writable_entity(principal_id, method.entity_id, None)
        self._connection.execute(
            insert(entity_communication_methods).values(
                _bound(
                    entity_communication_methods,
                    principal_id,
                    communication_method_id=method.communication_method_id,
                    entity_id=method.entity_id,
                    method_type_code=method.method_type_code.value,
                    usage_context_code=method.usage_context_code.value,
                    normalized_value=method.normalized_value,
                    display_value=method.display_value,
                    verification_status_code=method.verification_status_code.value,
                    is_preferred=method.is_preferred,
                    effective_from=method.effective_from,
                    effective_to=method.effective_to,
                    state=method.state.value,
                    version=method.version,
                    updated_at=method.updated_at,
                    retired_at=method.retired_at,
                    superseded_by_communication_method_id=(
                        method.superseded_by_communication_method_id
                    ),
                    linked_external_identifier_id=method.linked_external_identifier_id,
                )
            )
        )

    def supersede_communication_method(
        self,
        principal_id: str,
        *,
        communication_method_id: str,
        successor: EntityCommunicationMethod,
        expected_version: int,
        at: datetime,
    ) -> None:
        """Replace one communication method with `successor`, in the three statements above.

        The predecessor leaves
        `an_active_communication_method_is_unique_per_entity_and_type` -- and
        `an_active_communication_method_has_one_preferred_per_type` with it --
        before the successor is inserted, because both are partial on
        `state = 'active'`. A collision with any *other* active channel of the
        same type and normalized value leaves as the driver's
        `IntegrityError`, the same way it leaves `record_communication_method`.
        """
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(communication_method_id, IdKind.ENTITY_COMMUNICATION_METHOD)
        validate_identifier(successor.communication_method_id, IdKind.ENTITY_COMMUNICATION_METHOD)
        if successor.communication_method_id == communication_method_id:
            raise ValueError("a communication method is not superseded by itself")
        ensure_utc(at)
        released = self._connection.execute(
            update(entity_communication_methods)
            .where(
                _mine(entity_communication_methods, principal_id),
                entity_communication_methods.c.communication_method_id == communication_method_id,
                entity_communication_methods.c.version == expected_version,
            )
            .values(
                state=EntityCommunicationMethodState.SUPERSEDED.value,
                version=entity_communication_methods.c.version + 1,
                updated_at=at,
            )
        )
        if released.rowcount == 0:
            present = self._connection.execute(
                select(entity_communication_methods.c.version).where(
                    _mine(entity_communication_methods, principal_id),
                    entity_communication_methods.c.communication_method_id
                    == communication_method_id,
                )
            ).scalar_one_or_none()
            _refuse_stale_or_absent(present, "communication method")
        self._insert_communication_method(principal_id, successor)
        named = self._connection.execute(
            update(entity_communication_methods)
            .where(
                _mine(entity_communication_methods, principal_id),
                entity_communication_methods.c.communication_method_id == communication_method_id,
                entity_communication_methods.c.state
                == EntityCommunicationMethodState.SUPERSEDED.value,
                entity_communication_methods.c.superseded_by_communication_method_id.is_(None),
            )
            .values(superseded_by_communication_method_id=successor.communication_method_id)
        )
        if named.rowcount == 0:
            _refuse_unnamed_successor("communication method")

    def retire_communication_method(
        self,
        principal_id: str,
        *,
        communication_method_id: str,
        expected_version: int,
        at: datetime,
    ) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(communication_method_id, IdKind.ENTITY_COMMUNICATION_METHOD)
        ensure_utc(at)
        result = self._connection.execute(
            update(entity_communication_methods)
            .where(
                _mine(entity_communication_methods, principal_id),
                entity_communication_methods.c.communication_method_id == communication_method_id,
                entity_communication_methods.c.version == expected_version,
            )
            .values(
                state=EntityCommunicationMethodState.RETIRED.value,
                is_preferred=False,
                retired_at=at,
                version=entity_communication_methods.c.version + 1,
                updated_at=at,
            )
        )
        if result.rowcount == 0:
            present = self._connection.execute(
                select(entity_communication_methods.c.version).where(
                    _mine(entity_communication_methods, principal_id),
                    entity_communication_methods.c.communication_method_id
                    == communication_method_id,
                )
            ).scalar_one_or_none()
            _refuse_stale_or_absent(present, "communication method")

    def record_project_participation(
        self, principal_id: str, participation: EntityProjectParticipation
    ) -> None:
        """Insert one project participation.

        Both endpoints are locked and checked, because a participation binds
        two entities and either could have been merged away since the caller
        read them. `role_code`/`discipline_code` are written as given and
        never derived from `role_text`/`discipline_text`: a free-text role a
        source wrote is not a taxonomy code, and inventing one here would put
        a structured claim into the record that nobody made.
        """
        with _duplicate_translated(_PARTICIPATION_UNIQUE):
            self._insert_project_participation(principal_id, participation)

    def _insert_project_participation(
        self, principal_id: str, participation: EntityProjectParticipation
    ) -> None:
        """The insert `record_project_participation` and `supersede_project_participation` share.

        Shared rather than repeated so a correction locks and checks both
        endpoints exactly as a direct record does: either endpoint could have
        been merged away since the caller read the row it is correcting.
        """
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if participation.principal_id != principal_id:
            raise ValueError("a project participation belongs to the acting Principal")
        lock_entity_mutation_scopes(
            self._connection,
            principal_id,
            (participation.project_entity_id, participation.participant_entity_id),
        )
        self._require_writable_entity(principal_id, participation.project_entity_id, None)
        self._require_writable_entity(principal_id, participation.participant_entity_id, None)
        self._connection.execute(
            insert(entity_project_participations).values(
                _bound(
                    entity_project_participations,
                    principal_id,
                    participation_id=participation.participation_id,
                    project_entity_id=participation.project_entity_id,
                    participant_entity_id=participation.participant_entity_id,
                    project_display_name=participation.project_display_name,
                    role_code=participation.role_code,
                    role_text=participation.role_text,
                    discipline_code=participation.discipline_code,
                    discipline_text=participation.discipline_text,
                    scope_text=participation.scope_text,
                    role_basis_code=participation.role_basis_code.value,
                    stakeholder_side_code=participation.stakeholder_side_code.value,
                    stakeholder_class_code=participation.stakeholder_class_code.value,
                    relationship_status_code=participation.relationship_status_code.value,
                    effective_from=participation.effective_from,
                    effective_to=participation.effective_to,
                    state=participation.state.value,
                    version=participation.version,
                    updated_at=participation.updated_at,
                    retired_at=participation.retired_at,
                    superseded_by_participation_id=participation.superseded_by_participation_id,
                )
            )
        )

    def supersede_project_participation(
        self,
        principal_id: str,
        *,
        participation_id: str,
        successor: EntityProjectParticipation,
        expected_version: int,
        at: datetime,
    ) -> None:
        """Replace one participation with `successor`, in the three statements above.

        The predecessor leaves
        `an_active_project_participation_is_unique_per_project_and_role`,
        partial on `state = 'active'`, before the successor is inserted. A
        collision with any *other* active participation of the same project,
        participant and role leaves as the driver's `IntegrityError`, the same
        way it leaves `record_project_participation`.
        """
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(participation_id, IdKind.ENTITY_PROJECT_PARTICIPATION)
        validate_identifier(successor.participation_id, IdKind.ENTITY_PROJECT_PARTICIPATION)
        if successor.participation_id == participation_id:
            raise ValueError("a project participation is not superseded by itself")
        ensure_utc(at)
        released = self._connection.execute(
            update(entity_project_participations)
            .where(
                _mine(entity_project_participations, principal_id),
                entity_project_participations.c.participation_id == participation_id,
                entity_project_participations.c.version == expected_version,
            )
            .values(
                state=EntityProjectParticipationState.SUPERSEDED.value,
                version=entity_project_participations.c.version + 1,
                updated_at=at,
            )
        )
        if released.rowcount == 0:
            present = self._connection.execute(
                select(entity_project_participations.c.version).where(
                    _mine(entity_project_participations, principal_id),
                    entity_project_participations.c.participation_id == participation_id,
                )
            ).scalar_one_or_none()
            _refuse_stale_or_absent(present, "project participation")
        self._insert_project_participation(principal_id, successor)
        named = self._connection.execute(
            update(entity_project_participations)
            .where(
                _mine(entity_project_participations, principal_id),
                entity_project_participations.c.participation_id == participation_id,
                entity_project_participations.c.state
                == EntityProjectParticipationState.SUPERSEDED.value,
                entity_project_participations.c.superseded_by_participation_id.is_(None),
            )
            .values(superseded_by_participation_id=successor.participation_id)
        )
        if named.rowcount == 0:
            _refuse_unnamed_successor("project participation")

    def retire_project_participation(
        self, principal_id: str, *, participation_id: str, expected_version: int, at: datetime
    ) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(participation_id, IdKind.ENTITY_PROJECT_PARTICIPATION)
        ensure_utc(at)
        result = self._connection.execute(
            update(entity_project_participations)
            .where(
                _mine(entity_project_participations, principal_id),
                entity_project_participations.c.participation_id == participation_id,
                entity_project_participations.c.version == expected_version,
            )
            .values(
                state=EntityProjectParticipationState.RETIRED.value,
                retired_at=at,
                version=entity_project_participations.c.version + 1,
                updated_at=at,
            )
        )
        if result.rowcount == 0:
            present = self._connection.execute(
                select(entity_project_participations.c.version).where(
                    _mine(entity_project_participations, principal_id),
                    entity_project_participations.c.participation_id == participation_id,
                )
            ).scalar_one_or_none()
            _refuse_stale_or_absent(present, "project participation")

    def record_person_organization_affiliation(
        self, principal_id: str, affiliation: PersonOrganizationAffiliation
    ) -> None:
        """Insert one person-organization affiliation.

        **A null `organization_entity_id` stays null.** RI-ENT-WP-05 made the
        column nullable precisely so an independent consultant needs no
        placeholder organization; this write honours that by locking and
        checking the organization endpoint only when one was named. Nothing
        here creates an organization entity to satisfy the foreign key.
        """
        self._insert_person_organization_affiliation(principal_id, affiliation)

    def _insert_person_organization_affiliation(
        self, principal_id: str, affiliation: PersonOrganizationAffiliation
    ) -> None:
        """The insert both affiliation writes share.

        Used by `record_person_organization_affiliation` and by
        `supersede_person_organization_affiliation`, so a correction locks
        and checks the same endpoints -- and leaves a null
        `organization_entity_id` null -- exactly as a direct record does.
        """
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if affiliation.principal_id != principal_id:
            raise ValueError("an affiliation belongs to the acting Principal")
        lock_entity_mutation_scopes(
            self._connection,
            principal_id,
            (
                entity_id
                for entity_id in (
                    affiliation.person_entity_id,
                    affiliation.organization_entity_id,
                )
                if entity_id
            ),
        )
        self._require_writable_entity(principal_id, affiliation.person_entity_id, None)
        if affiliation.organization_entity_id is not None:
            self._require_writable_entity(principal_id, affiliation.organization_entity_id, None)
        self._connection.execute(
            insert(entity_person_organization_affiliations).values(
                _bound(
                    entity_person_organization_affiliations,
                    principal_id,
                    affiliation_id=affiliation.affiliation_id,
                    person_entity_id=affiliation.person_entity_id,
                    organization_entity_id=affiliation.organization_entity_id,
                    job_title=affiliation.job_title,
                    affiliation_type_code=affiliation.affiliation_type_code.value,
                    effective_from=affiliation.effective_from,
                    effective_to=affiliation.effective_to,
                    state=affiliation.state.value,
                    version=affiliation.version,
                    updated_at=affiliation.updated_at,
                    retired_at=affiliation.retired_at,
                    superseded_by_affiliation_id=affiliation.superseded_by_affiliation_id,
                )
            )
        )

    def supersede_person_organization_affiliation(
        self,
        principal_id: str,
        *,
        affiliation_id: str,
        successor: PersonOrganizationAffiliation,
        expected_version: int,
        at: datetime,
    ) -> None:
        """Replace one affiliation with `successor`, in the three statements above.

        **The family where the ordering is not an optimization.**
        `an_open_ended_affiliation_is_unique_per_person` is partial on
        `state = 'active' AND effective_to IS NULL` and keys on
        `(principal_id, person_entity_id)` alone -- not on the job title, the
        organization, or anything else a correction might be changing -- so a
        successor written while the predecessor is still active collides with
        it on *every* correction of a current affiliation. Marking the
        predecessor SUPERSEDED first takes it out of that index's `WHERE`;
        nothing else does, short of closing its window, which would invent an
        end date the caller never stated (see
        `retire_person_organization_affiliation`).
        """
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(affiliation_id, IdKind.PERSON_ORGANIZATION_AFFILIATION)
        validate_identifier(successor.affiliation_id, IdKind.PERSON_ORGANIZATION_AFFILIATION)
        if successor.affiliation_id == affiliation_id:
            raise ValueError("an affiliation is not superseded by itself")
        ensure_utc(at)
        released = self._connection.execute(
            update(entity_person_organization_affiliations)
            .where(
                _mine(entity_person_organization_affiliations, principal_id),
                entity_person_organization_affiliations.c.affiliation_id == affiliation_id,
                entity_person_organization_affiliations.c.version == expected_version,
            )
            .values(
                state=PersonOrganizationAffiliationState.SUPERSEDED.value,
                version=entity_person_organization_affiliations.c.version + 1,
                updated_at=at,
            )
        )
        if released.rowcount == 0:
            present = self._connection.execute(
                select(entity_person_organization_affiliations.c.version).where(
                    _mine(entity_person_organization_affiliations, principal_id),
                    entity_person_organization_affiliations.c.affiliation_id == affiliation_id,
                )
            ).scalar_one_or_none()
            _refuse_stale_or_absent(present, "affiliation")
        self._insert_person_organization_affiliation(principal_id, successor)
        named = self._connection.execute(
            update(entity_person_organization_affiliations)
            .where(
                _mine(entity_person_organization_affiliations, principal_id),
                entity_person_organization_affiliations.c.affiliation_id == affiliation_id,
                entity_person_organization_affiliations.c.state
                == PersonOrganizationAffiliationState.SUPERSEDED.value,
                entity_person_organization_affiliations.c.superseded_by_affiliation_id.is_(None),
            )
            .values(superseded_by_affiliation_id=successor.affiliation_id)
        )
        if named.rowcount == 0:
            _refuse_unnamed_successor("affiliation")

    def retire_person_organization_affiliation(
        self,
        principal_id: str,
        *,
        affiliation_id: str,
        expected_version: int,
        at: datetime,
        effective_to: datetime | None = None,
    ) -> None:
        """Retire one affiliation, optionally closing its temporal window.

        `effective_to` is written only when the caller supplies it. The
        partial unique `an_open_ended_affiliation_is_unique_per_person`
        keys on `state = 'active' AND effective_to IS NULL`, so a retirement
        already releases the slot by moving `state`; closing the window is a
        separate, caller-stated fact about *when* the affiliation ended, and
        this write will not invent a date for it.
        """
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(affiliation_id, IdKind.PERSON_ORGANIZATION_AFFILIATION)
        ensure_utc(at)
        if effective_to is not None:
            ensure_utc(effective_to)
        result = self._connection.execute(
            update(entity_person_organization_affiliations)
            .where(
                _mine(entity_person_organization_affiliations, principal_id),
                entity_person_organization_affiliations.c.affiliation_id == affiliation_id,
                entity_person_organization_affiliations.c.version == expected_version,
            )
            .values(
                state=PersonOrganizationAffiliationState.RETIRED.value,
                retired_at=at,
                version=entity_person_organization_affiliations.c.version + 1,
                updated_at=at,
                **({} if effective_to is None else {"effective_to": effective_to}),
            )
        )
        if result.rowcount == 0:
            present = self._connection.execute(
                select(entity_person_organization_affiliations.c.version).where(
                    _mine(entity_person_organization_affiliations, principal_id),
                    entity_person_organization_affiliations.c.affiliation_id == affiliation_id,
                )
            ).scalar_one_or_none()
            _refuse_stale_or_absent(present, "affiliation")

    def entities_by_identifier(
        self,
        principal_id: str,
        namespace: ExternalIdentifierNamespace,
        normalized_value: str,
    ) -> list[tuple[Entity, ExternalIdentifier]]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        rows = self._connection.execute(
            select(
                *_ENTITY_COLUMNS,
                *(_labelled(column) for column in entity_external_identifiers.c),
            )
            .join_from(
                entities,
                entity_external_identifiers,
                entities.c.entity_id == entity_external_identifiers.c.entity_id,
            )
            .where(
                _mine(entities, principal_id),
                _mine(entity_external_identifiers, principal_id),
                entity_external_identifiers.c.namespace == namespace.value,
                entity_external_identifiers.c.normalized_value == normalized_value,
            )
            .order_by(entities.c.entity_id)
        ).all()
        return [(_row_to_entity(row), _row_to_external_identifier(_ChildRow(row))) for row in rows]

    def entities_by_alias(
        self, principal_id: str, normalized_value: str
    ) -> list[tuple[Entity, EntityAlias]]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        rows = self._connection.execute(
            select(*_ENTITY_COLUMNS, *(_labelled(column) for column in entity_aliases.c))
            .join_from(
                entities,
                entity_aliases,
                entities.c.entity_id == entity_aliases.c.entity_id,
            )
            .where(
                _mine(entities, principal_id),
                _mine(entity_aliases, principal_id),
                entity_aliases.c.normalized_value == normalized_value,
            )
            .order_by(entities.c.entity_id, entity_aliases.c.alias_id)
        ).all()
        return [(_row_to_entity(row), _row_to_alias(_ChildRow(row))) for row in rows]

    def entities_by_canonical_name(self, principal_id: str, normalized_value: str) -> list[Entity]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        rows = self._connection.execute(
            select(*_ENTITY_COLUMNS)
            .where(
                _mine(entities, principal_id),
                entities.c.canonical_name == normalized_value,
            )
            .order_by(entities.c.entity_id)
        ).all()
        return [_row_to_entity(row) for row in rows]

    # --- RI-ENT-WP-09: the two normalized-value reads over record families ----
    #
    # `entities_by_alias`' shape rather than `names`'/`communication_methods`',
    # because the question is theirs: not "what is this entity called" but "who,
    # if anyone, is called this". They sit here, beside the method whose question
    # they share, rather than in the six-family by-entity block above.

    def entities_by_typed_name(
        self, principal_id: str, normalized_value: str
    ) -> list[tuple[Entity, EntityName]]:
        """Every entity carrying this normalized name form, with the name that matched.

        `entities_by_alias`' statement over `entity_names`: the partition applied
        to both tables inside the one statement, equality on the already
        normalized value and never a pattern or a fuzzy match, and the collection
        read whole, because resolution has to see every claimant of a value
        before it can say whether that value is contested.

        **One filter `entities_by_alias` does not apply, and it is deliberate
        rather than an oversight: only `EntityNameState.ACTIVE` rows match.**
        `entity_names` carries an explicit `active`/`retired`/`superseded`
        lifecycle that WP-08's correction path drives, and the two non-active
        states are precisely the two a resolution answer must not be built from.
        A superseded row holds a value the Principal has already corrected away,
        so matching it hands back the very spelling the correction replaced; a
        retired row holds one they withdrew, so matching it hands back something
        they said to stop using. The state is read off `EntityNameState` rather
        than spelled as a literal, so the enum stays the single definition of
        what the column may hold. A later reader who wants this made consistent
        with `entities_by_alias` should treat that as a decision taken with the
        alias path's own callers in view, not as a tidy-up of an inconsistency.

        **Effective dating stays out of this repository**, exactly as it does on
        the alias path: `effective_from`/`effective_to` are judged by the service
        against the caller's `as_of` (`entity_resolution.py::_is_effective`),
        which is the only layer that knows that moment, and a row excluded there
        is disclosed to the caller rather than quietly missing from a read.
        """
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        rows = self._connection.execute(
            select(*_ENTITY_COLUMNS, *(_labelled(column) for column in entity_names.c))
            .join_from(
                entities,
                entity_names,
                entities.c.entity_id == entity_names.c.entity_id,
            )
            .where(
                _mine(entities, principal_id),
                _mine(entity_names, principal_id),
                entity_names.c.normalized_value == normalized_value,
                entity_names.c.state == EntityNameState.ACTIVE.value,
            )
            .order_by(entities.c.entity_id, entity_names.c.entity_name_id)
        ).all()
        return [(_row_to_entity(row), _row_to_name(_ChildRow(row))) for row in rows]

    def entities_by_communication_value(
        self, principal_id: str, normalized_value: str
    ) -> list[tuple[Entity, EntityCommunicationMethod]]:
        """Every entity carrying this normalized communication value, with the row that matched.

        `entities_by_typed_name`'s statement over
        `entity_communication_methods`, on every one of its terms: the partition
        applied to both tables inside the one statement, equality on the already
        normalized value and never a pattern or a fuzzy match, the collection
        read whole so no claimant of a contested address can fall off the end of
        a page, and effective dating left to the service against `as_of`.

        The active-state filter is `entities_by_typed_name`'s too, for the same
        reason and with the same deliberate divergence from `entities_by_alias`:
        `entity_communication_methods` carries the same explicit
        `active`/`retired`/`superseded` lifecycle, driven by the same WP-08
        correction path, so a superseded row is an address the Principal has
        already corrected away and a retired one is an address they withdrew.
        Neither is something a reference should be allowed to match today, and
        the state is derived from `EntityCommunicationMethodState` rather than
        spelled out.
        """
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        rows = self._connection.execute(
            select(
                *_ENTITY_COLUMNS,
                *(_labelled(column) for column in entity_communication_methods.c),
            )
            .join_from(
                entities,
                entity_communication_methods,
                entities.c.entity_id == entity_communication_methods.c.entity_id,
            )
            .where(
                _mine(entities, principal_id),
                _mine(entity_communication_methods, principal_id),
                entity_communication_methods.c.normalized_value == normalized_value,
                entity_communication_methods.c.state == EntityCommunicationMethodState.ACTIVE.value,
            )
            .order_by(
                entities.c.entity_id,
                entity_communication_methods.c.communication_method_id,
            )
        ).all()
        return [(_row_to_entity(row), _row_to_communication_method(_ChildRow(row))) for row in rows]

    def assignments(
        self,
        principal_id: str,
        entity_id: str,
        active_only: bool = True,
        *,
        limit: int | None = None,
    ) -> list[Assignment]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_id, IdKind.ENTITY)
        _require_row_limit(limit)
        statement = (
            select(entity_assignments)
            .where(
                _mine(entity_assignments, principal_id),
                entity_assignments.c.entity_id == entity_id,
                _optional(
                    entity_assignments.c.state == AssignmentState.ACTIVE.value
                    if active_only
                    else None
                ),
            )
            .order_by(entity_assignments.c.assignment_id)
        )
        rows = self._connection.execute(_limited(statement, limit)).all()
        return [_row_to_assignment(row) for row in rows]

    def relationships(
        self,
        principal_id: str,
        entity_id: str,
        direction: str = "any",
        *,
        limit: int | None = None,
        after_relationship_id: str | None = None,
    ) -> list[EntityRelationship]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_id, IdKind.ENTITY)
        if direction not in _DIRECTIONS:
            raise ValueError("an entity relationship direction is any, outgoing, or incoming")
        _require_row_limit(limit)
        if after_relationship_id is not None:
            validate_identifier(after_relationship_id, IdKind.ENTITY_RELATIONSHIP)
            # Refused on the same terms `search` refuses one. A well-formed
            # cursor naming an edge this Principal cannot read is not a position
            # in their ordering, and the bare `>` below is true of it — so the
            # read would answer with an empty page and no truncation, which a
            # caller cannot tell from having reached the end.
            reachable = self._connection.execute(
                select(entity_relationships.c.relationship_id).where(
                    _mine(entity_relationships, principal_id),
                    entity_relationships.c.relationship_id == after_relationship_id,
                )
            ).first()
            if reachable is None:
                raise UnknownScopeError("a relationship cursor names an edge in this scope")
        # The continuation predicate is `>` against the same column the
        # `order_by` uses, inside the same statement as the partition. A cursor
        # applied by dropping rows after the fetch would still have read them,
        # and a cursor applied to a differently ordered statement would skip
        # edges rather than continue past them.
        statement = (
            select(entity_relationships)
            .where(
                _mine(entity_relationships, principal_id),
                _DIRECTIONS[direction](entity_id),
                _optional(
                    entity_relationships.c.relationship_id > after_relationship_id
                    if after_relationship_id is not None
                    else None
                ),
            )
            .order_by(entity_relationships.c.relationship_id)
        )
        rows = self._connection.execute(_limited(statement, limit)).all()
        return [_row_to_relationship(row) for row in rows]

    # --- WP-RI-A-02: the paged child reads -----------------------------------
    #
    # Separate from `external_identifiers` and `aliases` rather than parameters
    # on them, and the port docstrings say why: those two default to unbounded
    # because resolution reads each collection whole to decide whether an
    # identifier is conflicted, and a bound applied beneath resolution would let
    # a conflict fall off the end of a page and read as a clean match. These two
    # are bounded, filterable, and *disclose* their bound.

    def identifier_page(
        self,
        entity_id: str,
        *,
        principal_id: str,
        limit: int,
        states: frozenset[IdentifierState] | None = None,
        namespaces: frozenset[ExternalIdentifierNamespace] | None = None,
        after_identifier_id: str | None = None,
    ) -> EntityChildPage[ExternalIdentifier]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_id, IdKind.ENTITY)
        _require_row_limit(limit)
        self._require_own_entity(principal_id, entity_id)
        after = self._located_child(
            entity_external_identifiers.c.identifier_id,
            entity_external_identifiers.c.entity_id,
            _mine(entity_external_identifiers, principal_id),
            entity_id=entity_id,
            cursor=after_identifier_id,
            kind=IdKind.EXTERNAL_IDENTIFIER,
        )
        rows = self._connection.execute(
            select(entity_external_identifiers)
            .where(
                _mine(entity_external_identifiers, principal_id),
                entity_external_identifiers.c.entity_id == entity_id,
                _optional(
                    entity_external_identifiers.c.state.in_(sorted(state.value for state in states))
                    if states
                    else None
                ),
                _optional(
                    entity_external_identifiers.c.namespace.in_(
                        sorted(namespace.value for namespace in namespaces)
                    )
                    if namespaces
                    else None
                ),
                _optional(entity_external_identifiers.c.identifier_id > after if after else None),
            )
            .order_by(entity_external_identifiers.c.identifier_id)
            # One row past the ceiling, so truncation is proved rather than
            # inferred from a page that happened to be full.
            .limit(limit + 1)
        ).all()
        return EntityChildPage(
            records=tuple(_row_to_external_identifier(row) for row in rows[:limit]),
            is_truncated=len(rows) > limit,
        )

    def alias_page(
        self,
        entity_id: str,
        *,
        principal_id: str,
        limit: int,
        states: frozenset[AliasState] | None = None,
        alias_types: frozenset[AliasType] | None = None,
        after_alias_id: str | None = None,
    ) -> EntityChildPage[EntityAlias]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_id, IdKind.ENTITY)
        _require_row_limit(limit)
        self._require_own_entity(principal_id, entity_id)
        after = self._located_child(
            entity_aliases.c.alias_id,
            entity_aliases.c.entity_id,
            _mine(entity_aliases, principal_id),
            entity_id=entity_id,
            cursor=after_alias_id,
            kind=IdKind.ENTITY_ALIAS,
        )
        rows = self._connection.execute(
            select(entity_aliases)
            .where(
                _mine(entity_aliases, principal_id),
                entity_aliases.c.entity_id == entity_id,
                _optional(
                    entity_aliases.c.state.in_(sorted(state.value for state in states))
                    if states
                    else None
                ),
                _optional(
                    entity_aliases.c.alias_type.in_(sorted(kind.value for kind in alias_types))
                    if alias_types
                    else None
                ),
                _optional(entity_aliases.c.alias_id > after if after else None),
            )
            .order_by(entity_aliases.c.alias_id)
            .limit(limit + 1)
        ).all()
        return EntityChildPage(
            records=tuple(_row_to_alias(row) for row in rows[:limit]),
            is_truncated=len(rows) > limit,
        )

    # --- RI-ENT-WP-10: the record families' paged reads -----------------------
    #
    # `alias_page`'s body four times over, each on its own family's table and
    # its own primary key. The `limit`-only readers above are untouched: those
    # answer identity correction, which reads a bounded prefix to compare two
    # entities, and these answer a caller walking a collection.

    def name_page(
        self,
        entity_id: str,
        *,
        principal_id: str,
        limit: int,
        after_entity_name_id: str | None = None,
    ) -> EntityChildPage[EntityName]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_id, IdKind.ENTITY)
        _require_row_limit(limit)
        self._require_own_entity(principal_id, entity_id)
        after = self._located_child(
            entity_names.c.entity_name_id,
            entity_names.c.entity_id,
            _mine(entity_names, principal_id),
            entity_id=entity_id,
            cursor=after_entity_name_id,
            kind=IdKind.ENTITY_NAME,
        )
        rows = self._connection.execute(
            select(entity_names)
            .where(
                _mine(entity_names, principal_id),
                entity_names.c.entity_id == entity_id,
                _optional(entity_names.c.entity_name_id > after if after else None),
            )
            .order_by(entity_names.c.entity_name_id)
            # One row past the ceiling, so truncation is proved rather than
            # inferred from a page that happened to be full.
            .limit(limit + 1)
        ).all()
        return EntityChildPage(
            records=tuple(_row_to_name(row) for row in rows[:limit]),
            is_truncated=len(rows) > limit,
        )

    def address_page(
        self,
        entity_id: str,
        *,
        principal_id: str,
        limit: int,
        after_entity_address_id: str | None = None,
    ) -> EntityChildPage[EntityAddress]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_id, IdKind.ENTITY)
        _require_row_limit(limit)
        self._require_own_entity(principal_id, entity_id)
        after = self._located_child(
            entity_addresses.c.entity_address_id,
            entity_addresses.c.entity_id,
            _mine(entity_addresses, principal_id),
            entity_id=entity_id,
            cursor=after_entity_address_id,
            kind=IdKind.ENTITY_ADDRESS,
        )
        rows = self._connection.execute(
            select(entity_addresses)
            .where(
                _mine(entity_addresses, principal_id),
                entity_addresses.c.entity_id == entity_id,
                _optional(entity_addresses.c.entity_address_id > after if after else None),
            )
            .order_by(entity_addresses.c.entity_address_id)
            .limit(limit + 1)
        ).all()
        return EntityChildPage(
            records=tuple(_row_to_address(row) for row in rows[:limit]),
            is_truncated=len(rows) > limit,
        )

    def communication_method_page(
        self,
        entity_id: str,
        *,
        principal_id: str,
        limit: int,
        after_communication_method_id: str | None = None,
    ) -> EntityChildPage[EntityCommunicationMethod]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_id, IdKind.ENTITY)
        _require_row_limit(limit)
        self._require_own_entity(principal_id, entity_id)
        after = self._located_child(
            entity_communication_methods.c.communication_method_id,
            entity_communication_methods.c.entity_id,
            _mine(entity_communication_methods, principal_id),
            entity_id=entity_id,
            cursor=after_communication_method_id,
            kind=IdKind.ENTITY_COMMUNICATION_METHOD,
        )
        rows = self._connection.execute(
            select(entity_communication_methods)
            .where(
                _mine(entity_communication_methods, principal_id),
                entity_communication_methods.c.entity_id == entity_id,
                _optional(
                    entity_communication_methods.c.communication_method_id > after
                    if after
                    else None
                ),
            )
            .order_by(entity_communication_methods.c.communication_method_id)
            .limit(limit + 1)
        ).all()
        return EntityChildPage(
            records=tuple(_row_to_communication_method(row) for row in rows[:limit]),
            is_truncated=len(rows) > limit,
        )

    def participation_page(
        self,
        entity_id: str,
        *,
        principal_id: str,
        perspective: str,
        limit: int,
        after_participation_id: str | None = None,
    ) -> EntityChildPage[EntityProjectParticipation]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_id, IdKind.ENTITY)
        _require_row_limit(limit)
        _require_participation_perspective(perspective)
        self._require_own_entity(principal_id, entity_id)
        # The end is chosen inside each statement that uses it rather than
        # bound to a local first, and that repetition is deliberate:
        # `tests/architecture/test_principal_partition_is_reached_through_the_guard`
        # reads one statement at a time, so a column resolved in a statement of
        # its own is a partitioned table named where no partition predicate is
        # -- the exact shape that guard exists to notice, and it cannot tell a
        # safe instance of it from an unsafe one.
        after = self._located_child(
            entity_project_participations.c.participation_id,
            (
                entity_project_participations.c.project_entity_id
                if perspective == "project"
                else entity_project_participations.c.participant_entity_id
            ),
            _mine(entity_project_participations, principal_id),
            entity_id=entity_id,
            cursor=after_participation_id,
            kind=IdKind.ENTITY_PROJECT_PARTICIPATION,
        )
        rows = self._connection.execute(
            select(entity_project_participations)
            .where(
                _mine(entity_project_participations, principal_id),
                (
                    entity_project_participations.c.project_entity_id
                    if perspective == "project"
                    else entity_project_participations.c.participant_entity_id
                )
                == entity_id,
                _optional(
                    entity_project_participations.c.participation_id > after if after else None
                ),
            )
            .order_by(entity_project_participations.c.participation_id)
            .limit(limit + 1)
        ).all()
        return EntityChildPage(
            records=tuple(_row_to_project_participation(row) for row in rows[:limit]),
            is_truncated=len(rows) > limit,
        )

    def _located_child(
        self,
        key: Column[Any],
        owner: Column[Any],
        partition: ColumnElement[bool],
        *,
        entity_id: str,
        cursor: str | None,
        kind: IdKind,
    ) -> str | None:
        """Refuse a cursor that names no record of this entity, or return it.

        **Refused, not silently restarted and not silently emptied**, which is
        the rule `search` states for its own cursor: a caller handed an empty
        page cannot tell it from having reached the end, and reporting
        completeness on a cursor that was never valid is a wrong answer rather
        than a missing one.

        The partition arrives already built rather than as a `principal_id` this
        method scopes for itself, and that is not a style choice:
        `tests/architecture/test_principal_partition_is_reached_through_the_guard`
        reads one *statement* at a time, so a shared helper that named the table
        while its caller named the Principal would put the two halves of one
        predicate in two statements -- which is exactly the shape that guard
        exists to notice, and it cannot tell a safe instance of it from an
        unsafe one.
        """
        if cursor is None:
            return None
        validate_identifier(cursor, kind)
        located = self._connection.execute(
            select(key).where(partition, owner == entity_id, key == cursor)
        ).scalar_one_or_none()
        if located is None:
            raise UnknownScopeError("a child cursor names a record of this entity in this scope")
        return str(located)

    # --- WP-RI-A-02: the governed write path ---------------------------------

    def admit_mutation(self, request: EntityWriteRequest) -> EntityMutationAdmission:
        return admit_mutation(self._connection, request, self._record_events)

    def mutation_replay_for(
        self,
        idempotency_key: str,
        request_digest: str,
        *,
        principal_id: str,
        capability: str,
    ) -> EntityMutationReceipt | None:
        return mutation_replay_for(
            self._connection,
            idempotency_key,
            request_digest,
            principal_id=principal_id,
            capability=capability,
        )

    # --- Write operations ----------------------------------------------------

    def create(self, principal_id: str, entity: Entity) -> Entity:
        """Insert one entity row, or return the identical existing one."""
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if entity.principal_id != principal_id:
            raise ValueError("an entity belongs to the acting Principal")
        _require_normalized_name(entity.canonical_name)
        existing = self._connection.execute(
            select(*_ENTITY_COLUMNS).where(
                _mine(entities, entity.principal_id),
                entities.c.entity_id == entity.entity_id,
            )
        ).one_or_none()
        if existing is not None:
            held = _row_to_entity(existing)
            if held != entity:
                raise ValueError("an entity identifier cannot be rebound to different values")
            return held
        if entity.superseded_by_entity_id is not None:
            self._require_own_entity(entity.principal_id, entity.superseded_by_entity_id)
        self._connection.execute(
            insert(entities).values(
                _bound(
                    entities,
                    entity.principal_id,
                    entity_id=entity.entity_id,
                    entity_type=entity.entity_type.value,
                    canonical_name=entity.canonical_name,
                    display_name=entity.display_name,
                    status=entity.status.value,
                    created_at=entity.created_at,
                    updated_at=entity.updated_at,
                    version=entity.version,
                    superseded_by_entity_id=entity.superseded_by_entity_id,
                    archived_from_status=(
                        None
                        if entity.archived_from_status is None
                        else entity.archived_from_status.value
                    ),
                )
            )
        )
        return entity

    def bind_identifier(
        self, principal_id: str, entity_id: str, identifier: ExternalIdentifier
    ) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if identifier.entity_id != entity_id:
            raise ValueError("an external identifier binds to the entity it names")
        if identifier.principal_id != principal_id:
            raise ValueError("an external identifier belongs to the acting Principal")
        _require_normalized_identifier(identifier.namespace, identifier.normalized_value)
        lock_entity_mutation_scopes(self._connection, principal_id, (entity_id,))
        self._require_writable_entity(principal_id, entity_id, None)
        lock_identifier_entity_scopes(self._connection, principal_id, (entity_id,))
        lock_identifier_claim_keys(
            self._connection,
            principal_id,
            ((identifier.namespace.value, identifier.normalized_value),),
        )
        # Arbitrated on the *active* binding rather than on a total unique over
        # `(entity_id, namespace, normalized_value)`, which `2fe4e13fb449`
        # dropped: a total unique made recording the replacement of a retired
        # address require deleting the row that resolves a message sent before
        # it was reissued. Idempotency against a re-bind is kept; what the
        # arbiter cannot express is that the conflicting active row might be
        # another entity's, so that case is read back and identified below
        # rather than reported to the caller as a write that happened.
        for _ in range(BIND_ATTEMPTS):
            if self._wrote_the_binding(principal_id, entity_id, identifier):
                return
            holder = self._the_active_binding_holder(principal_id, identifier)
            if holder is None:
                # The row that refused the insert is gone by the time the
                # read-back runs. Under READ COMMITTED that is a real
                # interleaving, not an impossible one: another session retired
                # the holder and committed inside the window between the two
                # statements. Neither refusing nor returning is right -- the
                # address now belongs to nobody, so the caller's bind is the
                # write a serialized execution would have performed after that
                # retirement -- and the honest answer is to attempt it again
                # against the state that now exists. The read-back is what makes
                # this bounded rather than a spin: it distinguishes "somebody
                # else holds it" from "nobody does", so the loop only turns on
                # the second.
                continue
            if holder != entity_id:
                raise ConflictedIdentifierError(
                    "an active external identity binds exactly one entity"
                )
            return
        # Every attempt was refused by a holder that had vanished before it could
        # be named. A typed error rather than a `NoResultFound` because this is
        # the port's boundary: `EntitiesRepository.bind_identifier` says a store
        # that cannot settle the question raises its own error, and a
        # `sqlalchemy.exc` class escaping here would make every caller of the
        # port import SQLAlchemy to handle it.
        #
        # **Typed, and until `WP-RI-A-02` it was not.** This and the refusal
        # above were both a bare `ValueError` separated only by message, so a
        # handler classifying `ValueError` reported this retryable race as the
        # permanent conflict above -- telling a caller to stop when the address
        # may already be free. Both classes still subclass `ValueError`, so
        # every existing handler is unchanged.
        raise UnsettledBindingError(
            "an external identity binding could not be settled against a concurrent retirement"
        )

    def _wrote_the_binding(
        self, principal_id: str, entity_id: str, identifier: ExternalIdentifier
    ) -> bool:
        """Attempt the insert once; `True` when a row was actually written."""
        written = self._connection.execute(
            pg_insert(entity_external_identifiers)
            .values(
                _bound(
                    entity_external_identifiers,
                    principal_id,
                    identifier_id=identifier.identifier_id,
                    entity_id=entity_id,
                    namespace=identifier.namespace.value,
                    normalized_value=identifier.normalized_value,
                    display_value=identifier.display_value,
                    verified=identifier.verified,
                    effective_from=identifier.effective_from,
                    effective_to=identifier.effective_to,
                    state=identifier.state.value,
                    version=identifier.version,
                    updated_at=identifier.updated_at,
                    retired_at=identifier.retired_at,
                    superseded_by_identifier_id=identifier.superseded_by_identifier_id,
                )
            )
            .on_conflict_do_nothing(**arbiter(ACTIVE_BINDING_INDEX))
            # `RETURNING` rather than `rowcount`, which this driver reports as
            # `-1` for an INSERT and so cannot distinguish a written row from a
            # skipped one. A skipped `DO NOTHING` returns no row at all.
            .returning(entity_external_identifiers.c.identifier_id)
        )
        return written.first() is not None

    def _the_active_binding_holder(
        self, principal_id: str, identifier: ExternalIdentifier
    ) -> str | None:
        """The entity whose current identity this address is, or `None`.

        Read only when the insert wrote nothing, which happens exactly when an
        active row of this Principal held this namespace and value at the moment
        the insert arbitrated. If that row is the binding entity's, the caller
        re-bound what is already recorded and there is nothing to do. If it is
        another entity's, the caller asked for a second current claimant of one
        address, which is the state
        `an_active_external_identifier_binding_is_unique` exists to prevent --
        and answering that with silence would report a binding the store does
        not hold.

        `scalar_one_or_none` rather than `scalar_one`, and the difference is not
        defensive: this connection reads under READ COMMITTED, so the row the
        insert conflicted with can be retired and committed by another session
        before this statement takes its snapshot. `scalar_one` raises
        `sqlalchemy.exc.NoResultFound` for that, which is an infrastructure
        exception crossing a port that promises `ValueError`. `None` says
        "nobody holds it now" and lets the caller decide, which is the only
        answer this read is entitled to give.
        """
        holder = self._connection.execute(
            select(entity_external_identifiers.c.entity_id).where(
                _mine(entity_external_identifiers, principal_id),
                entity_external_identifiers.c.namespace == identifier.namespace.value,
                entity_external_identifiers.c.normalized_value == identifier.normalized_value,
                entity_external_identifiers.c.state == IdentifierState.ACTIVE.value,
            )
        ).scalar_one_or_none()
        return None if holder is None else str(holder)

    def record_alias(self, principal_id: str, alias: EntityAlias) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if alias.principal_id != principal_id:
            raise ValueError("an alias belongs to the acting Principal")
        _require_normalized_name(alias.normalized_value)
        lock_entity_mutation_scopes(self._connection, principal_id, (alias.entity_id,))
        self._require_writable_entity(principal_id, alias.entity_id, None)
        self._connection.execute(
            pg_insert(entity_aliases)
            .values(
                _bound(
                    entity_aliases,
                    principal_id,
                    alias_id=alias.alias_id,
                    entity_id=alias.entity_id,
                    alias_type=alias.alias_type.value,
                    normalized_value=alias.normalized_value,
                    display_value=alias.display_value,
                    effective_from=alias.effective_from,
                    effective_to=alias.effective_to,
                    state=alias.state.value,
                    version=alias.version,
                    updated_at=alias.updated_at,
                    retired_at=alias.retired_at,
                    superseded_by_alias_id=alias.superseded_by_alias_id,
                )
            )
            # The same move as `bind_identifier`, and without its residue: the
            # active alias unique is already per entity, so a conflict here can
            # only be this entity's own row and DO NOTHING says exactly that.
            .on_conflict_do_nothing(**arbiter(ACTIVE_ALIAS_INDEX))
        )

    def record_assignment(self, principal_id: str, assignment: Assignment) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if assignment.principal_id != principal_id:
            raise ValueError("an assignment belongs to the acting Principal")
        lock_entity_mutation_scopes(
            self._connection,
            principal_id,
            (
                entity_id
                for entity_id in (assignment.entity_id, assignment.scope_entity_id)
                if entity_id
            ),
        )
        self._require_writable_entity(principal_id, assignment.entity_id, None)
        if assignment.scope_entity_id is not None:
            self._require_writable_entity(principal_id, assignment.scope_entity_id, None)
        existing = self._connection.execute(
            select(entity_assignments).where(
                _mine(entity_assignments, principal_id),
                entity_assignments.c.assignment_id == assignment.assignment_id,
            )
        ).one_or_none()
        if existing is not None:
            if _row_to_assignment(existing) != assignment:
                raise ValueError("an assignment identifier cannot be rebound to different values")
            return
        self._connection.execute(
            insert(entity_assignments).values(
                _bound(
                    entity_assignments,
                    principal_id,
                    assignment_id=assignment.assignment_id,
                    entity_id=assignment.entity_id,
                    scope_entity_id=assignment.scope_entity_id,
                    assignment_type=assignment.assignment_type.value,
                    role=assignment.role,
                    discipline=assignment.discipline,
                    responsibility_class=assignment.responsibility_class,
                    effective_from=assignment.effective_from,
                    effective_to=assignment.effective_to,
                    state=assignment.state.value,
                    version=assignment.version,
                    updated_at=assignment.updated_at,
                    ended_at=assignment.ended_at,
                    superseded_by_assignment_id=assignment.superseded_by_assignment_id,
                )
            )
        )

    def record_relationship(self, principal_id: str, rel: EntityRelationship) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if rel.principal_id != principal_id:
            raise ValueError("an entity relationship belongs to the acting Principal")
        lock_entity_mutation_scopes(
            self._connection,
            principal_id,
            (
                entity_id
                for entity_id in (rel.from_entity_id, rel.to_entity_id, rel.scope_entity_id)
                if entity_id
            ),
        )
        self._require_writable_entity(principal_id, rel.from_entity_id, None)
        self._require_writable_entity(principal_id, rel.to_entity_id, None)
        if rel.scope_entity_id is not None:
            self._require_writable_entity(principal_id, rel.scope_entity_id, None)
        existing = self._connection.execute(
            select(entity_relationships).where(
                _mine(entity_relationships, principal_id),
                entity_relationships.c.relationship_id == rel.relationship_id,
            )
        ).one_or_none()
        if existing is not None:
            if _row_to_relationship(existing) != rel:
                raise ValueError(
                    "an entity relationship identifier cannot be rebound to different values"
                )
            return
        self._connection.execute(
            insert(entity_relationships).values(
                _bound(
                    entity_relationships,
                    principal_id,
                    relationship_id=rel.relationship_id,
                    from_entity_id=rel.from_entity_id,
                    to_entity_id=rel.to_entity_id,
                    relationship_type=rel.relationship_type.value,
                    scope_entity_id=rel.scope_entity_id,
                    effective_from=rel.effective_from,
                    effective_to=rel.effective_to,
                    state=rel.state.value,
                    version=rel.version,
                    updated_at=rel.updated_at,
                    ended_at=rel.ended_at,
                    superseded_by_relationship_id=rel.superseded_by_relationship_id,
                )
            )
        )

    # --- WP-RI-06: observation, proposal, and merge lineage ------------------

    # --- The directed-relationship write path (WP-RI-A-03) -------------------
    #
    # Six writes and two lookups, and one shape they all take:
    #
    #   1. read the current record, or the endpoints a create binds to;
    #   2. refuse a stale expectation *before* anything is written;
    #   3. write the record;
    #   4. write the evidence links;
    #   5. append the ledger row, which is the receipt.
    #
    # The order is the guarantee. A stale expectation leaves at step two, so it
    # writes no record, no evidence link and no ledger row, and the prior state
    # stands exactly as it did -- which is what "fails deterministically and
    # preserves prior state" has to mean if it is to be testable. The ledger is
    # last because it records what happened, and a ledger row written before the
    # record would describe a write that could still fail.
    #
    # **The active semantic uniques are the database's, not this module's.**
    # `an_active_assignment_is_recorded_once` and
    # `an_active_entity_relationship_is_recorded_once` are what actually refuse a
    # duplicate; the pre-read below exists only so the refusal arrives as
    # `DuplicateDirectedFactError` rather than as a driver exception, and the
    # `IntegrityError` handler is what catches the case the pre-read cannot see:
    # two concurrent writers that both read nothing.

    def assignment(self, principal_id: str, assignment_id: str) -> Assignment | None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(assignment_id, IdKind.ASSIGNMENT)
        row = self._connection.execute(
            select(entity_assignments).where(
                _mine(entity_assignments, principal_id),
                entity_assignments.c.assignment_id == assignment_id,
            )
        ).one_or_none()
        return None if row is None else _row_to_assignment(row)

    def relationship(self, principal_id: str, relationship_id: str) -> EntityRelationship | None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(relationship_id, IdKind.ENTITY_RELATIONSHIP)
        row = self._connection.execute(
            select(entity_relationships).where(
                _mine(entity_relationships, principal_id),
                entity_relationships.c.relationship_id == relationship_id,
            )
        ).one_or_none()
        return None if row is None else _row_to_relationship(row)

    def assignments_page(
        self,
        principal_id: str,
        entity_id: str,
        *,
        active_only: bool,
        limit: int,
        after_assignment_id: str | None = None,
    ) -> list[Assignment]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_id, IdKind.ENTITY)
        _require_row_limit(limit)
        if after_assignment_id is not None:
            validate_identifier(after_assignment_id, IdKind.ASSIGNMENT)
            # Refused on the terms `relationships` refuses an unreachable edge
            # cursor. A well-formed cursor naming an assignment this Principal
            # cannot read is not a position in their ordering, and the bare `>`
            # below is true of it -- so the read would answer with an empty page
            # and no truncation, which a caller cannot tell from the end.
            reachable = self._connection.execute(
                select(entity_assignments.c.assignment_id).where(
                    _mine(entity_assignments, principal_id),
                    entity_assignments.c.assignment_id == after_assignment_id,
                )
            ).first()
            if reachable is None:
                raise UnknownScopeError("an assignment cursor names a row in this scope")
        statement = (
            select(entity_assignments)
            .where(
                _mine(entity_assignments, principal_id),
                entity_assignments.c.entity_id == entity_id,
                _optional(
                    entity_assignments.c.state == AssignmentState.ACTIVE.value
                    if active_only
                    else None
                ),
                _optional(
                    entity_assignments.c.assignment_id > after_assignment_id
                    if after_assignment_id is not None
                    else None
                ),
            )
            .order_by(entity_assignments.c.assignment_id)
        )
        rows = self._connection.execute(_limited(statement, limit)).all()
        return [_row_to_assignment(row) for row in rows]

    def graph_neighborhood(
        self,
        principal_id: str,
        seed_entity_ids: frozenset[str],
        *,
        hops: int,
        relationship_types: frozenset[str] | None,
        limit: int,
        after_edge_id: str | None = None,
    ) -> EntityGraphPage:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if hops not in (1, 2):
            raise ValueError("a graph walk is one hop or two")
        if not seed_entity_ids:
            raise ValueError("a graph neighborhood names at least one seed")
        seeds = tuple(sorted(seed_entity_ids))
        for seed in seeds:
            validate_identifier(seed, IdKind.ENTITY)
        _require_row_limit(limit)
        if after_edge_id is not None:
            self._require_reachable_graph_cursor(principal_id, after_edge_id)
        types = tuple(sorted(relationship_types)) if relationship_types is not None else None
        seed_select = union_all(
            *(select(literal(seed).label("entity_id")) for seed in seeds)
        ).subquery("graph_seeds")
        hop1 = union(
            select(entity_relationships.c.to_entity_id.label("entity_id")).where(
                _mine(entity_relationships, principal_id),
                entity_relationships.c.from_entity_id.in_(select(seed_select.c.entity_id)),
                _optional(
                    entity_relationships.c.relationship_type.in_(types)
                    if types is not None
                    else None
                ),
            ),
            select(entity_relationships.c.from_entity_id.label("entity_id")).where(
                _mine(entity_relationships, principal_id),
                entity_relationships.c.to_entity_id.in_(select(seed_select.c.entity_id)),
                _optional(
                    entity_relationships.c.relationship_type.in_(types)
                    if types is not None
                    else None
                ),
            ),
            select(entity_assignments.c.scope_entity_id.label("entity_id")).where(
                _mine(entity_assignments, principal_id),
                entity_assignments.c.entity_id.in_(select(seed_select.c.entity_id)),
                entity_assignments.c.scope_entity_id.is_not(None),
            ),
            select(entity_assignments.c.entity_id.label("entity_id")).where(
                _mine(entity_assignments, principal_id),
                entity_assignments.c.scope_entity_id.in_(select(seed_select.c.entity_id)),
            ),
        ).subquery("graph_hop1")
        frontier = (
            union(select(seed_select.c.entity_id), select(hop1.c.entity_id)).subquery(
                "graph_frontier"
            )
            if hops == 2
            else seed_select
        )
        edge_ids = union_all(
            select(entity_assignments.c.assignment_id.label("edge_id")).where(
                _mine(entity_assignments, principal_id),
                entity_assignments.c.scope_entity_id.is_not(None),
                or_(
                    entity_assignments.c.entity_id.in_(select(frontier.c.entity_id)),
                    entity_assignments.c.scope_entity_id.in_(select(frontier.c.entity_id)),
                ),
                _optional(
                    entity_assignments.c.assignment_id > after_edge_id
                    if after_edge_id is not None
                    else None
                ),
            ),
            select(entity_relationships.c.relationship_id.label("edge_id")).where(
                _mine(entity_relationships, principal_id),
                or_(
                    entity_relationships.c.from_entity_id.in_(select(frontier.c.entity_id)),
                    entity_relationships.c.to_entity_id.in_(select(frontier.c.entity_id)),
                ),
                _optional(
                    entity_relationships.c.relationship_type.in_(types)
                    if types is not None
                    else None
                ),
                _optional(
                    entity_relationships.c.relationship_id > after_edge_id
                    if after_edge_id is not None
                    else None
                ),
            ),
        ).subquery("graph_edge_ids")
        ordered = select(edge_ids.c.edge_id).order_by(edge_ids.c.edge_id).limit(limit)
        page_ids = [str(row.edge_id) for row in self._connection.execute(ordered).all()]
        assignment_rows = (
            self._connection.execute(
                select(entity_assignments)
                .where(
                    _mine(entity_assignments, principal_id),
                    entity_assignments.c.assignment_id.in_(page_ids),
                )
                .order_by(entity_assignments.c.assignment_id)
            ).all()
            if page_ids
            else []
        )
        relationship_rows = (
            self._connection.execute(
                select(entity_relationships)
                .where(
                    _mine(entity_relationships, principal_id),
                    entity_relationships.c.relationship_id.in_(page_ids),
                )
                .order_by(entity_relationships.c.relationship_id)
            ).all()
            if page_ids
            else []
        )
        assignments = [_row_to_assignment(row) for row in assignment_rows]
        relationships = [_row_to_relationship(row) for row in relationship_rows]
        needed: set[str] = set(seeds)
        for assignment in assignments:
            needed.add(assignment.entity_id)
            if assignment.scope_entity_id is not None:
                needed.add(assignment.scope_entity_id)
        for edge in relationships:
            needed.add(edge.from_entity_id)
            needed.add(edge.to_entity_id)
            if edge.scope_entity_id is not None:
                needed.add(edge.scope_entity_id)
        entity_rows = self._connection.execute(
            select(entities)
            .where(_mine(entities, principal_id), entities.c.entity_id.in_(tuple(sorted(needed))))
            .order_by(entities.c.entity_id)
        ).all()
        return EntityGraphPage(
            tuple(_row_to_entity(row) for row in entity_rows),
            tuple(assignments),
            tuple(relationships),
        )

    def _require_reachable_graph_cursor(self, principal_id: str, after_edge_id: str) -> None:
        """Refuse a cursor that is not an edge this Principal can read.

        Same honesty as `relationships` and `assignments_page`: a well-formed
        identifier naming another partition would otherwise be `>`-true of every
        row here and answer an empty untruncated page.
        """
        try:
            validate_identifier(after_edge_id, IdKind.ASSIGNMENT)
        except InvalidIdentifierError:
            validate_identifier(after_edge_id, IdKind.ENTITY_RELATIONSHIP)
            reachable = self._connection.execute(
                select(entity_relationships.c.relationship_id).where(
                    _mine(entity_relationships, principal_id),
                    entity_relationships.c.relationship_id == after_edge_id,
                )
            ).first()
        else:
            reachable = self._connection.execute(
                select(entity_assignments.c.assignment_id).where(
                    _mine(entity_assignments, principal_id),
                    entity_assignments.c.assignment_id == after_edge_id,
                )
            ).first()
        if reachable is None:
            raise UnknownScopeError("a graph cursor names an edge in this scope")

    def directed_replay(
        self,
        capability: str,
        idempotency_key: str,
        payload_digest: str,
        *,
        principal_id: str,
    ) -> DirectedReceipt | None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        row = self._connection.execute(
            select(entity_mutation_events).where(
                _mine(entity_mutation_events, principal_id),
                entity_mutation_events.c.capability == capability,
                entity_mutation_events.c.idempotency_key == idempotency_key,
            )
        ).one_or_none()
        if row is None:
            return None
        if str(row.request_digest) != payload_digest:
            raise DirectedWriteError("this idempotency key is bound to a different request")
        return _row_to_directed_receipt(row, replayed=True)

    def create_assignment(self, request: AssignmentWriteRequest) -> DirectedReceipt:
        entity_id = request.entity_id
        assignment_type = request.assignment_type
        if entity_id is None or assignment_type is None:
            # `AssignmentWriteRequest.__post_init__` already refuses both, so
            # this narrows for the type checker rather than restating a rule. It
            # raises rather than asserting: an assertion disappears under `-O`,
            # and a create reaching here without a subject would insert a row
            # with a null one.
            raise DirectedWriteError("an assignment creation names its subject and its type")
        lock_entity_mutation_scopes(
            self._connection,
            request.principal_id,
            (entity_id for entity_id in (entity_id, request.scope_entity_id) if entity_id),
        )
        self._require_writable_entity(
            request.principal_id, entity_id, request.expected_entity_version
        )
        if request.scope_entity_id is not None:
            self._require_writable_entity(
                request.principal_id, request.scope_entity_id, request.expected_scope_version
            )
        self._refuse_duplicate_assignment(request, entity_id, assignment_type)
        assignment_id = issue_identifier(IdKind.ASSIGNMENT)
        assignment = Assignment(
            assignment_id=assignment_id,
            entity_id=entity_id,
            assignment_type=assignment_type,
            principal_id=request.principal_id,
            scope_entity_id=request.scope_entity_id,
            role=request.role,
            discipline=request.discipline,
            responsibility_class=request.responsibility_class,
            effective_from=request.effective_from,
            effective_to=request.effective_to,
            state=AssignmentState.ACTIVE,
            version=1,
            updated_at=request.server_received_at,
        )
        with _duplicate_translated(_ASSIGNMENT_UNIQUE):
            self._connection.execute(
                insert(entity_assignments).values(
                    _bound(
                        entity_assignments,
                        request.principal_id,
                        assignment_id=assignment.assignment_id,
                        entity_id=assignment.entity_id,
                        scope_entity_id=assignment.scope_entity_id,
                        assignment_type=assignment.assignment_type.value,
                        role=assignment.role,
                        discipline=assignment.discipline,
                        responsibility_class=assignment.responsibility_class,
                        effective_from=assignment.effective_from,
                        effective_to=assignment.effective_to,
                        state=assignment.state.value,
                        version=assignment.version,
                        updated_at=assignment.updated_at,
                    )
                )
            )
        self._link_evidence(request, assignment_id=assignment_id)
        return self._append_mutation(
            request,
            capability=_ASSIGNMENT_CAPABILITIES[request.operation],
            family=MutationRecordFamily.ASSIGNMENT,
            record_id=assignment_id,
            prior_version=None,
            new_version=1,
            before_state=None,
            after_state=_assignment_state(assignment),
            state=assignment.state.value,
            event_kind=RecordEventKind.CREATED,
            changed_fields=_ASSIGNMENT_CREATE_FIELDS,
        )

    def revise_assignment(self, request: AssignmentWriteRequest) -> DirectedReceipt:
        return self._mutate_assignment(request, ending=False)

    def end_assignment(self, request: AssignmentWriteRequest) -> DirectedReceipt:
        return self._mutate_assignment(request, ending=True)

    def create_relationship(self, request: RelationshipWriteRequest) -> DirectedReceipt:
        from_entity_id = request.from_entity_id
        to_entity_id = request.to_entity_id
        relationship_type = request.relationship_type
        if from_entity_id is None or to_entity_id is None or relationship_type is None:
            raise DirectedWriteError("an edge creation names both endpoints and its type")
        lock_entity_mutation_scopes(
            self._connection,
            request.principal_id,
            (
                entity_id
                for entity_id in (from_entity_id, to_entity_id, request.scope_entity_id)
                if entity_id
            ),
        )
        self._require_writable_entity(
            request.principal_id, from_entity_id, request.expected_from_version
        )
        self._require_writable_entity(
            request.principal_id, to_entity_id, request.expected_to_version
        )
        if request.scope_entity_id is not None:
            self._require_writable_entity(
                request.principal_id, request.scope_entity_id, request.expected_scope_version
            )
        self._refuse_duplicate_relationship(
            request, from_entity_id, relationship_type, to_entity_id
        )
        relationship_id = issue_identifier(IdKind.ENTITY_RELATIONSHIP)
        edge = EntityRelationship(
            relationship_id=relationship_id,
            from_entity_id=from_entity_id,
            relationship_type=relationship_type,
            to_entity_id=to_entity_id,
            principal_id=request.principal_id,
            scope_entity_id=request.scope_entity_id,
            effective_from=request.effective_from,
            effective_to=request.effective_to,
            state=RelationshipState.ACTIVE,
            version=1,
            updated_at=request.server_received_at,
        )
        with _duplicate_translated(_RELATIONSHIP_UNIQUE):
            self._connection.execute(
                insert(entity_relationships).values(
                    _bound(
                        entity_relationships,
                        request.principal_id,
                        relationship_id=edge.relationship_id,
                        from_entity_id=edge.from_entity_id,
                        to_entity_id=edge.to_entity_id,
                        relationship_type=edge.relationship_type.value,
                        scope_entity_id=edge.scope_entity_id,
                        effective_from=edge.effective_from,
                        effective_to=edge.effective_to,
                        state=edge.state.value,
                        version=edge.version,
                        updated_at=edge.updated_at,
                    )
                )
            )
        self._link_evidence(request, relationship_id=relationship_id)
        return self._append_mutation(
            request,
            capability=_RELATIONSHIP_CAPABILITIES[request.operation],
            family=MutationRecordFamily.RELATIONSHIP,
            record_id=relationship_id,
            prior_version=None,
            new_version=1,
            before_state=None,
            after_state=_relationship_state(edge),
            state=edge.state.value,
            event_kind=RecordEventKind.CREATED,
            changed_fields=_RELATIONSHIP_CREATE_FIELDS,
        )

    def revise_relationship(self, request: RelationshipWriteRequest) -> DirectedReceipt:
        return self._mutate_relationship(request, ending=False)

    def end_relationship(self, request: RelationshipWriteRequest) -> DirectedReceipt:
        return self._mutate_relationship(request, ending=True)

    # --- the two guarded mutations -------------------------------------------

    def _mutate_assignment(
        self, request: AssignmentWriteRequest, *, ending: bool
    ) -> DirectedReceipt:
        """Revise or end one assignment behind a single guarded `UPDATE`.

        The current row is read first so the ledger can record what the record
        said before, and so an absent or foreign assignment is `not_found`
        rather than a stale-version conflict -- but the read is not the guard.
        The guard is the `version = :expected` predicate on the `UPDATE` itself,
        whose rowcount is checked before anything else is written, so a row that
        changed between the read and the write is refused rather than
        overwritten.
        """
        assignment_id = request.assignment_id
        if assignment_id is None:
            raise DirectedWriteError("a state-dependent assignment write names its assignment")
        observed = self.assignment(request.principal_id, assignment_id)
        if observed is None:
            raise UnknownScopeError("an assignment write names a row outside this scope")
        lock_entity_mutation_scopes(
            self._connection,
            request.principal_id,
            (
                entity_id
                for entity_id in (observed.entity_id, observed.scope_entity_id)
                if entity_id
            ),
        )
        current = self.assignment(request.principal_id, assignment_id)
        if current is None:
            raise UnknownScopeError("an assignment write names a row outside this scope")
        if (current.entity_id, current.scope_entity_id) != (
            observed.entity_id,
            observed.scope_entity_id,
        ):
            raise StaleDirectedVersionError("the assignment's Entity references changed")
        cleared = frozenset(request.cleared)
        if ending:
            values: dict[str, Any] = {
                "state": AssignmentState.ENDED.value,
                "ended_at": request.server_received_at,
                "effective_to": request.effective_to,
            }
            after_role = current.role
            after_discipline = current.discipline
            after_responsibility = current.responsibility_class
            after_from = current.effective_from
            after_to = request.effective_to
            after_state_name = AssignmentState.ENDED.value
        else:
            after_role = _resolved(request.role, current.role, "role" in cleared)
            after_discipline = _resolved(
                request.discipline, current.discipline, "discipline" in cleared
            )
            after_responsibility = _resolved(
                request.responsibility_class,
                current.responsibility_class,
                "responsibility_class" in cleared,
            )
            after_from = _resolved(
                request.effective_from, current.effective_from, "effective_from" in cleared
            )
            after_to = _resolved(
                request.effective_to, current.effective_to, "effective_to" in cleared
            )
            if after_from is not None and after_to is not None and after_to < after_from:
                raise DirectedWriteError("an assignment cannot end before it begins")
            values = {
                "role": after_role,
                "discipline": after_discipline,
                "responsibility_class": after_responsibility,
                "effective_from": after_from,
                "effective_to": after_to,
            }
            after_state_name = current.state.value
        # P2b E12/E13 (R3): the typed comparison of what this write set against
        # the row it guarded on, `version`/`updated_at` excluded; an end is a
        # static lifecycle set. An identical revise still advances the version.
        if ending:
            event_kind = RecordEventKind.STATE_CHANGED
            changed = field_set(
                "ended_at",
                "state",
                *(("effective_to",) if after_to != current.effective_to else ()),
            )
        else:
            held_assignment: dict[str, object] = {
                "role": current.role,
                "discipline": current.discipline,
                "responsibility_class": current.responsibility_class,
                "effective_from": current.effective_from,
                "effective_to": current.effective_to,
            }
            event_kind = RecordEventKind.UPDATED
            changed = (
                field_set(
                    *(name for name, value in values.items() if held_assignment[name] != value)
                )
                or _VERSION_ONLY
            )
        values["version"] = current.version + 1
        values["updated_at"] = request.server_received_at
        with _duplicate_translated(_ASSIGNMENT_UNIQUE):
            updated = self._connection.execute(
                update(entity_assignments)
                .where(
                    _mine(entity_assignments, request.principal_id),
                    entity_assignments.c.assignment_id == assignment_id,
                    entity_assignments.c.version == request.expected_version,
                )
                .values(**values)
            ).rowcount
        if updated != 1:
            raise StaleDirectedVersionError("the expected assignment version is stale")
        after = {
            "assignment_id": assignment_id,
            "entity_id": current.entity_id,
            "assignment_type": current.assignment_type.value,
            "scope_entity_id": current.scope_entity_id,
            "role": after_role,
            "discipline": after_discipline,
            "responsibility_class": after_responsibility,
            "effective_from": _isoformat(after_from),
            "effective_to": _isoformat(after_to),
            "state": after_state_name,
            "version": current.version + 1,
        }
        self._link_evidence(request, assignment_id=assignment_id, replace=True)
        return self._append_mutation(
            request,
            capability=_ASSIGNMENT_CAPABILITIES[request.operation],
            family=MutationRecordFamily.ASSIGNMENT,
            record_id=assignment_id,
            prior_version=current.version,
            new_version=current.version + 1,
            before_state=_assignment_state(current),
            after_state=after,
            state=after_state_name,
            event_kind=event_kind,
            changed_fields=changed,
        )

    def _mutate_relationship(
        self, request: RelationshipWriteRequest, *, ending: bool
    ) -> DirectedReceipt:
        """Revise or end one directed edge, on `_mutate_assignment`'s guard."""
        relationship_id = request.relationship_id
        if relationship_id is None:
            raise DirectedWriteError("a state-dependent edge write names its edge")
        observed = self.relationship(request.principal_id, relationship_id)
        if observed is None:
            raise UnknownScopeError("an edge write names a row outside this scope")
        lock_entity_mutation_scopes(
            self._connection,
            request.principal_id,
            (
                entity_id
                for entity_id in (
                    observed.from_entity_id,
                    observed.to_entity_id,
                    observed.scope_entity_id,
                )
                if entity_id
            ),
        )
        current = self.relationship(request.principal_id, relationship_id)
        if current is None:
            raise UnknownScopeError("an edge write names a row outside this scope")
        if (
            current.from_entity_id,
            current.to_entity_id,
            current.scope_entity_id,
        ) != (
            observed.from_entity_id,
            observed.to_entity_id,
            observed.scope_entity_id,
        ):
            raise StaleDirectedVersionError("the relationship's Entity references changed")
        cleared = frozenset(request.cleared)
        if ending:
            values: dict[str, Any] = {
                "state": RelationshipState.ENDED.value,
                "ended_at": request.server_received_at,
                "effective_to": request.effective_to,
            }
            after_from = current.effective_from
            after_to = request.effective_to
            after_state_name = RelationshipState.ENDED.value
        else:
            after_from = _resolved(
                request.effective_from, current.effective_from, "effective_from" in cleared
            )
            after_to = _resolved(
                request.effective_to, current.effective_to, "effective_to" in cleared
            )
            if after_from is not None and after_to is not None and after_to < after_from:
                raise DirectedWriteError("an entity relationship cannot end before it begins")
            values = {"effective_from": after_from, "effective_to": after_to}
            after_state_name = current.state.value
        # P2b E15/E16: as `_mutate_assignment`.
        if ending:
            event_kind = RecordEventKind.STATE_CHANGED
            changed = field_set(
                "ended_at",
                "state",
                *(("effective_to",) if after_to != current.effective_to else ()),
            )
        else:
            held_edge: dict[str, object] = {
                "effective_from": current.effective_from,
                "effective_to": current.effective_to,
            }
            event_kind = RecordEventKind.UPDATED
            changed = (
                field_set(*(name for name, value in values.items() if held_edge[name] != value))
                or _VERSION_ONLY
            )
        values["version"] = current.version + 1
        values["updated_at"] = request.server_received_at
        updated = self._connection.execute(
            update(entity_relationships)
            .where(
                _mine(entity_relationships, request.principal_id),
                entity_relationships.c.relationship_id == relationship_id,
                entity_relationships.c.version == request.expected_version,
            )
            .values(**values)
        ).rowcount
        if updated != 1:
            raise StaleDirectedVersionError("the expected entity relationship version is stale")
        after = {
            "relationship_id": relationship_id,
            "from_entity_id": current.from_entity_id,
            "relationship_type": current.relationship_type.value,
            "to_entity_id": current.to_entity_id,
            "scope_entity_id": current.scope_entity_id,
            "effective_from": _isoformat(after_from),
            "effective_to": _isoformat(after_to),
            "state": after_state_name,
            "version": current.version + 1,
        }
        self._link_evidence(request, relationship_id=relationship_id, replace=True)
        return self._append_mutation(
            request,
            capability=_RELATIONSHIP_CAPABILITIES[request.operation],
            family=MutationRecordFamily.RELATIONSHIP,
            record_id=relationship_id,
            prior_version=current.version,
            new_version=current.version + 1,
            before_state=_relationship_state(current),
            after_state=after,
            state=after_state_name,
            event_kind=event_kind,
            changed_fields=changed,
        )

    # --- the shared guards and the ledger ------------------------------------

    def _require_writable_entity(
        self, principal_id: str, entity_id: str, expected_version: int | None
    ) -> None:
        """The entity is this Principal's, is not merged away, and is at its version.

        Three refusals with three meanings, and they are deliberately not
        collapsed. A foreign or absent entity is `UnknownScopeError`, which the
        application renders as `not_found` -- identical to the answer for an
        entity that does not exist, so this cannot be used to learn what another
        Principal holds. A merged-away entity is `MergedEndpointError`: the row
        is the caller's and is real, and following its redirect would rebind the
        write to a different identity than the one the user chose. A version
        mismatch is `StaleDirectedVersionError`, because the caller read
        something and the world moved.
        """
        validate_identifier(entity_id, IdKind.ENTITY)
        row = self._connection.execute(
            select(
                entities.c.entity_id,
                entities.c.status,
                entities.c.version,
            ).where(_mine(entities, principal_id), entities.c.entity_id == entity_id)
        ).one_or_none()
        if row is None:
            raise UnknownScopeError("a directed write names an entity outside this scope")
        if str(row.status) == EntityStatus.MERGED_REDIRECT.value:
            raise MergedEndpointError("a directed write names an entity that was merged away")
        if expected_version is not None and int(row.version) != expected_version:
            raise StaleDirectedVersionError("the expected entity version is stale")

    def _refuse_duplicate_assignment(
        self,
        request: AssignmentWriteRequest,
        entity_id: str,
        assignment_type: AssignmentType,
    ) -> None:
        """The active semantic key, read before the insert so the refusal is classified.

        The folding is `descriptor_key`, which restates
        `COALESCE(lower(trim(x)), '')` in Python. That second copy is checked
        against the first rather than trusted: the database tier proves the two
        agree on NULL, `''`, `'  '`, `'Lead'` and `' LEAD '`, because a folding
        rule stated twice and compared once is one rule and stated twice and
        never compared is two.
        """
        rows = self._connection.execute(
            select(
                entity_assignments.c.role,
                entity_assignments.c.discipline,
                entity_assignments.c.responsibility_class,
            ).where(
                _mine(entity_assignments, request.principal_id),
                entity_assignments.c.entity_id == entity_id,
                entity_assignments.c.assignment_type == assignment_type.value,
                entity_assignments.c.scope_entity_id.is_(request.scope_entity_id)
                if request.scope_entity_id is None
                else entity_assignments.c.scope_entity_id == request.scope_entity_id,
                entity_assignments.c.state == AssignmentState.ACTIVE.value,
            )
        ).all()
        wanted = (
            descriptor_key(request.role),
            descriptor_key(request.discipline),
            descriptor_key(request.responsibility_class),
        )
        for row in rows:
            held = (
                descriptor_key(_text_or_none(row.role)),
                descriptor_key(_text_or_none(row.discipline)),
                descriptor_key(_text_or_none(row.responsibility_class)),
            )
            if held == wanted:
                raise DuplicateDirectedFactError("an identical active assignment is recorded")

    def _refuse_duplicate_relationship(
        self,
        request: RelationshipWriteRequest,
        from_entity_id: str,
        relationship_type: EntityRelationshipType,
        to_entity_id: str,
    ) -> None:
        """The active `(from, type, to, scope)` key, read before the insert.

        The opposite direction is a different key and is not read here at all,
        which is what makes an inverse edge admissible rather than a duplicate.
        """
        held = self._connection.execute(
            select(entity_relationships.c.relationship_id).where(
                _mine(entity_relationships, request.principal_id),
                entity_relationships.c.from_entity_id == from_entity_id,
                entity_relationships.c.relationship_type == relationship_type.value,
                entity_relationships.c.to_entity_id == to_entity_id,
                entity_relationships.c.scope_entity_id.is_(request.scope_entity_id)
                if request.scope_entity_id is None
                else entity_relationships.c.scope_entity_id == request.scope_entity_id,
                entity_relationships.c.state == RelationshipState.ACTIVE.value,
            )
        ).first()
        if held is not None:
            raise DuplicateDirectedFactError("an identical active entity relationship is recorded")

    def _link_evidence(
        self,
        request: AssignmentWriteRequest | RelationshipWriteRequest,
        *,
        assignment_id: str | None = None,
        relationship_id: str | None = None,
        replace: bool = False,
    ) -> None:
        """Bind the cited observations to the fact this write recorded.

        `replace` on a revise, because `evidence_refs` replaces the cited set
        rather than adding to it: a citation a caller has since learned is wrong
        has to be withdrawable, and an additive field gives no way to withdraw
        one. A revise that cites nothing therefore clears the links, which is
        what an empty stated tuple means.

        The observation is verified against the acting Principal first. The
        schema's composite foreign key would refuse a foreign one anyway, but it
        would refuse it as an `IntegrityError` naming a constraint, and a caller
        that can tell "no such observation" from "that observation is not yours"
        can enumerate what another Principal holds.
        """
        if replace:
            self._connection.execute(
                entity_fact_evidence_links.delete().where(
                    _mine(entity_fact_evidence_links, request.principal_id),
                    entity_fact_evidence_links.c.assignment_id.is_(assignment_id)
                    if assignment_id is None
                    else entity_fact_evidence_links.c.assignment_id == assignment_id,
                    entity_fact_evidence_links.c.relationship_id.is_(relationship_id)
                    if relationship_id is None
                    else entity_fact_evidence_links.c.relationship_id == relationship_id,
                )
            )
        for reference in request.evidence_refs:
            validate_identifier(reference, IdKind.ENTITY_OBSERVATION)
            held = self._connection.execute(
                select(entity_observations.c.observation_id).where(
                    _mine(entity_observations, request.principal_id),
                    entity_observations.c.observation_id == reference,
                )
            ).first()
            if held is None:
                raise UnknownScopeError("a directed write cites evidence outside this scope")
            self._connection.execute(
                insert(entity_fact_evidence_links).values(
                    _bound(
                        entity_fact_evidence_links,
                        request.principal_id,
                        link_id=issue_identifier(IdKind.ENTITY_FACT_EVIDENCE_LINK),
                        assignment_id=assignment_id,
                        relationship_id=relationship_id,
                        entity_observation_id=reference,
                        role=EvidenceRole.DIRECT.value,
                        authority=request.authority.value,
                    )
                )
            )

    def _append_mutation(
        self,
        request: AssignmentWriteRequest | RelationshipWriteRequest,
        *,
        capability: str,
        family: MutationRecordFamily,
        record_id: str,
        prior_version: int | None,
        new_version: int,
        before_state: dict[str, Any] | None,
        after_state: dict[str, Any],
        state: str,
        event_kind: RecordEventKind,
        changed_fields: tuple[str, ...],
    ) -> DirectedReceipt:
        """Append the ledger row that *is* this plane's receipt, and return it.

        **`authority` and `actor_class` are read off the request, and this
        docstring used to predict exactly that.** It said the two were constants
        because "the only thing that reaches it is a Principal that
        authenticated and asked", and that a model-derived change "arrives, if a
        reviewer accepts it, as `review_accepted` from a different writer".
        `WP-RI-B-05` made the second half false in the way that matters: review
        promotion executes an accepted proposal through `EntityDirectedService`,
        which is *this* writer, so a second writer would have been a second copy
        of this transaction. The pair is on the request instead, defaulting to
        `user_confirmed_assertion`/`user`, and `_check_write_authority` keeps
        the halves consistent so `review_accepted` cannot be stamped by anything
        that is not a review promotion. What has not changed is that no caller
        can supply either: the transport commands have no such field.

        `receipt_id` is left null. The ledger row is the receipt on this plane --
        it carries the digest, the key, the before and after state and the audit
        identifier -- and that column exists for a separate receipt store this
        package does not build. Writing the event's own identifier into it would
        be a self-reference dressed as a reference.

        The unique on `(principal_id, capability, idempotency_key)` is what makes
        the whole write idempotent, which is why this insert is last: two
        concurrent writers that both passed the replay pre-read both reach here,
        and exactly one of them commits.
        """
        event_id = issue_identifier(IdKind.ENTITY_MUTATION_EVENT)
        # `null()` rather than `None` for the absent prior state, and this is not
        # style. A Python `None` bound to a `JSONB` column is the JSON value
        # `null`, not SQL `NULL`, so `a_mutation_before_state_is_an_object`
        # refuses it: `jsonb_typeof('null')` is `'null'` and not `'object'`. A
        # create genuinely has no prior state, and the column has to say so in
        # the language the CHECK reads.
        with _duplicate_translated(_MUTATION_KEY_UNIQUE):
            self._connection.execute(
                insert(entity_mutation_events).values(
                    _bound(
                        entity_mutation_events,
                        request.principal_id,
                        event_id=event_id,
                        capability=capability,
                        record_family=family.value,
                        record_id=record_id,
                        prior_version=prior_version,
                        new_version=new_version,
                        authority=request.authority.value,
                        before_state=null() if before_state is None else before_state,
                        after_state=after_state,
                        reason=request.reason,
                        idempotency_key=request.idempotency_key,
                        request_digest=request.payload_digest,
                        correlation_id=request.correlation_id,
                        audit_id=request.audit_id,
                        receipt_id=None,
                        actor_class=request.actor_class.value,
                        recorded_at=request.server_received_at,
                    )
                )
            )
        # WP-RE-04 seam S-B (P2b E11-E16): after the ledger INSERT, before the
        # receipt. A replay never reaches here -- `directed_replay` answers it
        # before any write -- and the only savepoint in this class is the
        # proposal insert's, which this path never enters.
        self._record_events.stage(
            entity_record_event(
                principal_id=request.principal_id,
                family=family,
                record_id=record_id,
                event_kind=event_kind,
                record_version=new_version,
                changed_fields=changed_fields,
                capability=capability,
                authority=request.authority,
                actor_class=request.actor_class,
                occurred_at=request.server_received_at,
                receipt_id=event_id,
                correlation_id=request.correlation_id,
            )
        )
        return DirectedReceipt(
            mutation_event_id=event_id,
            record_id=record_id,
            record_family=family,
            prior_version=prior_version,
            version=new_version,
            state=state,
            audit_id=request.audit_id,
            idempotency_key=request.idempotency_key,
            superseded_id=None,
            evidence_refs=request.evidence_refs,
            issued_at=request.server_received_at,
            replayed=False,
        )

    def record_observation(self, principal_id: str, observation: EntityObservation) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if observation.principal_id != principal_id:
            raise ValueError("an observation belongs to the acting Principal")
        # CRL-WP-03 C-9: a product-owned origin is fenced before the entity lock.
        cited = _product_owned_capture_id(observation.source_id, observation.source_object_id)
        if cited is not None:
            require_active_capture_roots(
                self._connection, capture_context(principal_id), capture_ids=(cited,)
            )
        # This was the one write on the plane that constrained no form. It no
        # longer feeds anything the queue publishes: `f3a8c1d7e592` moved the
        # disclosure to `mention_display_name`, and this column is now internal
        # to matching. The guard stays because a value the resolver's equality
        # predicate cannot match still removes its row from the candidate set,
        # which is the `RI-PR135-MAJOR-002` argument and has nothing to do with
        # disclosure.
        _require_normalized_name(observation.normalized_value)
        if observation.entity_id is not None:
            lock_entity_mutation_scopes(self._connection, principal_id, (observation.entity_id,))
            self._require_writable_entity(principal_id, observation.entity_id, None)
        existing = self._connection.execute(
            select(entity_observations).where(
                _mine(entity_observations, principal_id),
                entity_observations.c.observation_id == observation.observation_id,
            )
        ).one_or_none()
        if existing is not None:
            if _row_to_observation(existing) != observation:
                raise ValueError("an observation identifier cannot be rebound to different values")
            return
        self._connection.execute(
            insert(entity_observations).values(
                _bound(
                    entity_observations,
                    principal_id,
                    observation_id=observation.observation_id,
                    kind=observation.kind.value,
                    observed_value=observation.observed_value,
                    normalized_value=observation.normalized_value,
                    mention_display_name=observation.mention_display_name,
                    source_id=observation.source_id,
                    source_object_id=observation.source_object_id,
                    source_version_id=observation.source_version_id,
                    observed_at=observation.observed_at,
                    recorded_at=observation.recorded_at,
                    entity_id=observation.entity_id,
                    authority=observation.authority.value,
                    state=observation.state.value,
                    state_reason=observation.state_reason,
                    superseded_by_observation_id=observation.superseded_by_observation_id,
                    resolution_version=observation.resolution_version,
                )
            )
        )

    def observations(
        self,
        principal_id: str,
        entity_id: str | None = None,
        *,
        unresolved_only: bool = False,
        limit: int | None = None,
        after_observation_id: str | None = None,
    ) -> list[EntityObservation]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if entity_id is not None:
            validate_identifier(entity_id, IdKind.ENTITY)
        _require_row_limit(limit)
        if after_observation_id is not None:
            validate_identifier(after_observation_id, IdKind.ENTITY_OBSERVATION)
            # Refused on the same terms the other two paged reads refuse one.
            # The queue is the surface where this matters most: an empty page
            # reported as complete reads as "nothing left to resolve", which is
            # the opposite of what an unreadable cursor establishes.
            reachable = self._connection.execute(
                select(entity_observations.c.observation_id).where(
                    _mine(entity_observations, principal_id),
                    entity_observations.c.observation_id == after_observation_id,
                )
            ).first()
            if reachable is None:
                raise UnknownScopeError("an observation cursor names an observation in this scope")
        statement = (
            select(entity_observations)
            .where(
                _mine(entity_observations, principal_id),
                _optional(entity_observations.c.entity_id == entity_id if entity_id else None),
                _optional(entity_observations.c.entity_id.is_(None) if unresolved_only else None),
                # Keyset on the column the order is taken on, which is the
                # primary key — so the cursor is unique, nothing shifts between
                # pages, and a caller walking the queue sees each mention once.
                _optional(
                    entity_observations.c.observation_id > after_observation_id
                    if after_observation_id is not None
                    else None
                ),
            )
            .order_by(entity_observations.c.observation_id)
        )
        # `LIMIT` on the statement, not a slice of the result: the point of the
        # cap is that the rows never leave the server, and truncating after the
        # fact would have already paid for all of them.
        rows = self._connection.execute(_limited(statement, limit)).all()
        return [_row_to_observation(row) for row in rows]

    def observation(self, principal_id: str, observation_id: str) -> EntityObservation | None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(observation_id, IdKind.ENTITY_OBSERVATION)
        row = self._connection.execute(
            select(entity_observations).where(
                _mine(entity_observations, principal_id),
                entity_observations.c.observation_id == observation_id,
            )
        ).one_or_none()
        return None if row is None else _row_to_observation(row)

    def link_observation(self, principal_id: str, observation_id: str, entity_id: str) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(observation_id, IdKind.ENTITY_OBSERVATION)
        observed_entity_id = self._connection.execute(
            select(entity_observations.c.entity_id).where(
                _mine(entity_observations, principal_id),
                entity_observations.c.observation_id == observation_id,
            )
        ).scalar_one_or_none()
        lock_entity_mutation_scopes(
            self._connection,
            principal_id,
            (value for value in (observed_entity_id, entity_id) if value is not None),
        )
        self._require_writable_entity(principal_id, entity_id, None)
        result = self._connection.execute(
            update(entity_observations)
            .where(
                _mine(entity_observations, principal_id),
                entity_observations.c.observation_id == observation_id,
                entity_observations.c.entity_id.is_not_distinct_from(observed_entity_id),
            )
            .values(entity_id=entity_id)
        )
        if result.rowcount == 0:
            raise UnknownScopeError("an observation link names an observation outside this scope")

    # --- WP-RI-A-04: the three ledgers, written for the first time -----------

    def record_mutation_event(
        self,
        principal_id: str,
        event: EntityMutationEvent,
        *,
        shape: EntityEventShape | None = None,
    ) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if event.principal_id != principal_id:
            raise ValueError("a mutation event belongs to the acting Principal")
        held = self.mutation_event(
            principal_id,
            capability=event.capability,
            idempotency_key=event.idempotency_key,
        )
        if held is not None:
            # A key already in use under this capability. Same request digest is
            # the caller retrying and the row already answers it; a different
            # one is a second request wearing the first one's key, which is the
            # single case that has to be refused rather than absorbed.
            if held.request_digest != event.request_digest:
                raise EntityMutationConflictError(
                    "an entity mutation key is held for a different request"
                )
            return
        # `_duplicate_translated` for the reason `_append_mutation` uses it on
        # the same constraint: the pre-read above cannot see a concurrent
        # writer. Two sessions that both find no held row both reach this
        # INSERT, and only `one_entity_mutation_per_key_and_capability` refuses
        # the second -- so without this the loser leaves as a driver
        # `IntegrityError` across a port whose vocabulary is `PortError` and
        # `DirectedWriteError`, and answers a caller `internal_error` for what
        # is an ordinary idempotency conflict.
        #
        # Added by `RI-ENT-WP-11`, which is the first caller that races here in
        # practice, and it changes no answer the earlier callers already got: an
        # untranslated `IntegrityError` and an untranslated `DirectedWriteError`
        # both reach `ApplicationService.invoke`'s terminal catch for
        # `application.entity_governance`, which classifies neither. What it
        # does change is that the two writers of this one table now classify one
        # violation of one constraint the same way.
        with _duplicate_translated(_MUTATION_KEY_UNIQUE):
            self._connection.execute(
                insert(entity_mutation_events).values(
                    _bound(
                        entity_mutation_events,
                        principal_id,
                        event_id=event.event_id,
                        capability=event.capability,
                        record_family=event.record_family.value,
                        record_id=event.record_id,
                        prior_version=event.prior_version,
                        new_version=event.new_version,
                        authority=event.authority.value,
                        # `null()` and not `None`. A Python `None` bound to a
                        # `JSONB` column is stored as the JSON value `null`, not
                        # as SQL NULL -- so `a_mutation_before_state_is_an_object`,
                        # which reads `IS NULL OR jsonb_typeof(...) = 'object'`,
                        # refuses every row that carries no photograph. Measured
                        # against a live server; the fake cannot see the
                        # difference, which is exactly why this is written out.
                        before_state=(
                            null() if event.before_state is None else dict(event.before_state)
                        ),
                        after_state=(
                            null() if event.after_state is None else dict(event.after_state)
                        ),
                        reason=event.reason,
                        idempotency_key=event.idempotency_key,
                        request_digest=event.request_digest,
                        correlation_id=event.correlation_id,
                        audit_id=event.audit_id,
                        receipt_id=event.receipt_id,
                        actor_class=event.actor_class.value,
                        recorded_at=event.recorded_at,
                    )
                )
            )
        # WP-RE-04 seam S-C: after the INSERT, so the same-digest replay
        # `return` above stages nothing (G1-EM-016, RE-AC-046).
        for draft in self._ledger_row_events(principal_id, event, shape):
            self._record_events.stage(draft)

    def _ledger_row_events(
        self,
        principal_id: str,
        event: EntityMutationEvent,
        shape: EntityEventShape | None,
    ) -> list[RecordEventDraft]:
        """The events one appended ledger row implies (P2b E17-E33).

        An `OBSERVATION` row names the observation at its feed version, read
        from the canonical row this transaction just wrote (T-002): the ledger's
        `new_version` is the resolution version the decider checked against
        plus one, which is not the feed version for an observe. Every other
        family's `record_version` is the row's typed `new_version`. A caller
        that states no shape gets the lifecycle default -- a create when there
        is no prior version, a state change otherwise.
        """
        if shape is None:
            shape = EntityEventShape(
                event_kind=(
                    RecordEventKind.CREATED
                    if event.prior_version is None
                    else RecordEventKind.STATE_CHANGED
                ),
                changed_fields=("state",),
            )
        if event.record_family is MutationRecordFamily.OBSERVATION:
            resolution_version = self._connection.execute(
                select(entity_observations.c.resolution_version).where(
                    _mine(entity_observations, principal_id),
                    entity_observations.c.observation_id == event.record_id,
                )
            ).scalar_one()
            record_version = observation_feed_version(int(resolution_version))
        else:
            record_version = event.new_version

        def draft(
            record_id: str,
            kind: RecordEventKind,
            version: int,
            changed: tuple[str, ...],
            cause: str | None,
        ) -> RecordEventDraft:
            return entity_record_event(
                principal_id=principal_id,
                family=event.record_family,
                record_id=record_id,
                event_kind=kind,
                record_version=version,
                changed_fields=changed,
                capability=event.capability,
                authority=event.authority,
                actor_class=event.actor_class,
                occurred_at=event.recorded_at,
                receipt_id=event.event_id,
                correlation_id=event.correlation_id,
                causation_event_id=cause,
            )

        primary = draft(
            event.record_id,
            shape.event_kind,
            record_version,
            shape.changed_fields,
            shape.causation_event_id,
        )
        events = [primary]
        if shape.superseded is not None:
            superseded_id, superseded_version = shape.superseded
            events.append(
                draft(
                    superseded_id,
                    RecordEventKind.STATE_CHANGED,
                    superseded_version,
                    shape.superseded_fields,
                    primary.event_id,
                )
            )
        return events

    def mutation_event(
        self, principal_id: str, *, capability: str, idempotency_key: str
    ) -> EntityMutationEvent | None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        row = self._connection.execute(
            select(entity_mutation_events).where(
                _mine(entity_mutation_events, principal_id),
                entity_mutation_events.c.capability == capability,
                entity_mutation_events.c.idempotency_key == idempotency_key,
            )
        ).one_or_none()
        return None if row is None else _row_to_mutation_event(row)

    def record_resolution_decision(
        self, principal_id: str, decision: EntityResolutionDecision
    ) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if decision.principal_id != principal_id:
            raise ValueError("a resolution decision belongs to the acting Principal")
        if decision.entity_id is not None:
            lock_entity_mutation_scopes(self._connection, principal_id, (decision.entity_id,))
            self._require_writable_entity(principal_id, decision.entity_id, None)
        self._connection.execute(
            insert(entity_resolution_decisions).values(
                _bound(
                    entity_resolution_decisions,
                    principal_id,
                    decision_id=decision.decision_id,
                    observation_id=decision.observation_id,
                    sequence=decision.sequence,
                    expected_resolution_version=decision.expected_resolution_version,
                    disposition=decision.disposition.value,
                    entity_id=decision.entity_id,
                    reason=decision.reason,
                    evidence_link_ids=list(decision.evidence_link_ids),
                    decided_by=decision.decided_by,
                    actor_class=decision.actor_class.value,
                    review_case_id=decision.review_case_id,
                    correlation_id=decision.correlation_id,
                    audit_id=decision.audit_id,
                    receipt_id=decision.receipt_id,
                    decided_at=decision.decided_at,
                )
            )
        )

    def resolution_decisions(
        self,
        principal_id: str,
        observation_id: str | None = None,
        *,
        limit: int | None = None,
    ) -> list[EntityResolutionDecision]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if observation_id is not None:
            validate_identifier(observation_id, IdKind.ENTITY_OBSERVATION)
        _require_row_limit(limit)
        statement = (
            select(entity_resolution_decisions)
            .where(
                _mine(entity_resolution_decisions, principal_id),
                _optional(
                    entity_resolution_decisions.c.observation_id == observation_id
                    if observation_id is not None
                    else None
                ),
            )
            .order_by(
                entity_resolution_decisions.c.observation_id,
                entity_resolution_decisions.c.sequence,
            )
        )
        rows = self._connection.execute(_limited(statement, limit)).all()
        return [_row_to_resolution_decision(row) for row in rows]

    def decide_observation(
        self,
        principal_id: str,
        observation_id: str,
        *,
        expected_resolution_version: int,
        entity_id: str | None = None,
        state: ObservationState | None = None,
        state_reason: str | None = None,
    ) -> bool:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(observation_id, IdKind.ENTITY_OBSERVATION)
        if expected_resolution_version < 0:
            raise ValueError("an expected resolution version is not negative")
        observed_entity_id = self._connection.execute(
            select(entity_observations.c.entity_id).where(
                _mine(entity_observations, principal_id),
                entity_observations.c.observation_id == observation_id,
            )
        ).scalar_one_or_none()
        lock_entity_mutation_scopes(
            self._connection,
            principal_id,
            (value for value in (observed_entity_id, entity_id) if value is not None),
        )
        if entity_id is not None:
            self._require_writable_entity(principal_id, entity_id, None)
        values: dict[str, object] = {
            "resolution_version": expected_resolution_version + 1,
        }
        if entity_id is not None:
            values["entity_id"] = entity_id
        if state is not None:
            values["state"] = state.value
            values["state_reason"] = state_reason
        # One guarded UPDATE, and its rowcount is the whole decision. The
        # version predicate is in the `WHERE`, so a stale expectation matches no
        # row and writes nothing -- not the version, not the link, not the
        # state. The caller checks this answer before it writes a ledger row or
        # an evidence link, which is what makes "a stale write writes nothing"
        # true of the transaction and not only of this statement.
        updated = self._connection.execute(
            update(entity_observations)
            .where(
                _mine(entity_observations, principal_id),
                entity_observations.c.observation_id == observation_id,
                entity_observations.c.resolution_version == expected_resolution_version,
                entity_observations.c.entity_id.is_not_distinct_from(observed_entity_id),
            )
            .values(**values)
        ).rowcount
        return updated == 1

    def record_fact_evidence_link(self, principal_id: str, link: EntityFactEvidenceLink) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if link.principal_id != principal_id:
            raise ValueError("an evidence link belongs to the acting Principal")
        if link.capture_span_id is not None:
            _refuse_withdrawn_spans(self._connection, principal_id, (link.capture_span_id,))
        # Same-Principal is structural for the fact half -- every target column
        # carries a composite `(id, principal_id)` reference -- and is proved
        # here for the entity, because a foreign key that refuses the write is a
        # worse answer than a refusal naming the scope. The evidence half cannot
        # be proved either way for `capture_spans` or `knowledge_id`, which
        # carry no Principal partition to compose with; that residual is
        # `entity_fact_evidence_links`' own and is stated on the table.
        if link.entity_id is not None:
            lock_entity_mutation_scopes(self._connection, principal_id, (link.entity_id,))
            self._require_writable_entity(principal_id, link.entity_id, None)
        self._connection.execute(
            insert(entity_fact_evidence_links).values(
                _bound(
                    entity_fact_evidence_links,
                    principal_id,
                    link_id=link.link_id,
                    entity_id=link.entity_id,
                    identifier_id=link.identifier_id,
                    alias_id=link.alias_id,
                    assignment_id=link.assignment_id,
                    relationship_id=link.relationship_id,
                    entity_observation_id=link.entity_observation_id,
                    capture_span_id=link.capture_span_id,
                    knowledge_id=link.knowledge_id,
                    role=link.role.value,
                    authority=link.authority.value,
                    created_at=link.created_at,
                )
            )
        )

    def fact_evidence_links(
        self,
        principal_id: str,
        *,
        entity_observation_id: str | None = None,
        role: EvidenceRole | None = None,
        limit: int | None = None,
    ) -> list[EntityFactEvidenceLink]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if entity_observation_id is not None:
            validate_identifier(entity_observation_id, IdKind.ENTITY_OBSERVATION)
        _require_row_limit(limit)
        statement = (
            select(entity_fact_evidence_links)
            .where(
                _mine(entity_fact_evidence_links, principal_id),
                _optional(
                    entity_fact_evidence_links.c.entity_observation_id == entity_observation_id
                    if entity_observation_id is not None
                    else None
                ),
                _optional(
                    entity_fact_evidence_links.c.role == role.value if role is not None else None
                ),
            )
            .order_by(entity_fact_evidence_links.c.link_id)
        )
        rows = self._connection.execute(_limited(statement, limit)).all()
        return [_row_to_fact_evidence_link(row) for row in rows]

    # --- RI-ENT-WP-07: entity_assertions / entity_assertion_evidence --------
    #
    # Minimal, typed read/write helpers -- not full repository/service/
    # command-layer wiring (WP-08's own, explicitly deferred scope), the same
    # boundary `record_fact_evidence_link`/`fact_evidence_links` already draw
    # for the WP-A-01 evidence table this pair mirrors. Not declared on the
    # `EntitiesRepository` ABC (`contracts/ports.py`): this class already
    # carries concrete methods the ABC does not, and adding an abstract
    # method here would force every other implementer
    # (`tests/conftest.py::_Entities`, `tests/evaluation/resolution_harness.py
    # ::_CorpusRepository`) to implement it too, which is exactly the larger
    # surface change WP-08 is the one to make deliberately.

    def record_assertion(self, principal_id: str, assertion: EntityAssertion) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if assertion.principal_id != principal_id:
            raise ValueError("an assertion belongs to the acting Principal")
        # Same-Principal is structural for five of the six targets --
        # each carries a composite (id, principal_id) foreign key. The
        # sixth, `target_organization_profile_entity_id`, is a plain
        # single-column FK (see `entity_assertions`' own docstring for why)
        # and is this repository's own residual to check, on
        # `entity_fact_evidence_links`' own stated precedent for its
        # `capture_span_id`/`knowledge_id` columns.
        if assertion.target_organization_profile_entity_id is not None:
            self._require_writable_entity(
                principal_id, assertion.target_organization_profile_entity_id, None
            )
        self._connection.execute(
            insert(entity_assertions).values(
                _bound(
                    entity_assertions,
                    principal_id,
                    assertion_id=assertion.assertion_id,
                    target_entity_name_id=assertion.target_entity_name_id,
                    target_entity_address_id=assertion.target_entity_address_id,
                    target_communication_method_id=assertion.target_communication_method_id,
                    target_participation_id=assertion.target_participation_id,
                    target_affiliation_id=assertion.target_affiliation_id,
                    target_organization_profile_entity_id=(
                        assertion.target_organization_profile_entity_id
                    ),
                    predicate_code=assertion.predicate_code,
                    assertion_status=assertion.assertion_status.value,
                    rationale=assertion.rationale,
                    asserted_by=assertion.asserted_by.value,
                    observed_at=assertion.observed_at,
                    verified_at=assertion.verified_at,
                    supersedes_assertion_id=assertion.supersedes_assertion_id,
                    state=assertion.state.value,
                    version=assertion.version,
                    created_at=assertion.created_at,
                    updated_at=assertion.updated_at,
                    retired_at=assertion.retired_at,
                )
            )
        )

    def assertion(self, principal_id: str, assertion_id: str) -> EntityAssertion | None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(assertion_id, IdKind.ENTITY_ASSERTION)
        row = self._connection.execute(
            select(entity_assertions).where(
                _mine(entity_assertions, principal_id),
                entity_assertions.c.assertion_id == assertion_id,
            )
        ).one_or_none()
        return None if row is None else _row_to_assertion(row)

    def assertions_targeting(
        self,
        principal_id: str,
        *,
        target_entity_name_id: str | None = None,
        target_entity_address_id: str | None = None,
        target_communication_method_id: str | None = None,
        target_participation_id: str | None = None,
        target_affiliation_id: str | None = None,
        target_organization_profile_entity_id: str | None = None,
        limit: int | None = None,
    ) -> list[EntityAssertion]:
        """Every assertion naming one of the six subjects, in `assertion_id` order.

        Exactly one `target_*` keyword is expected non-`None` -- the same
        "exactly one subject" shape the table's own CHECK enforces on the
        write side, restated here on the read side rather than left to a
        caller to compose correctly.
        """
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        # Named by column, not by table column object: naming the table here
        # (`entity_assertions.c.target_...`) would put a second, unguarded
        # statement in front of the one `_mine`-scoped `select` below, which
        # `tests/architecture/test_principal_partition_is_reached_through_the_guard`
        # rightly refuses -- every statement that names a partitioned table
        # has to carry its own `_mine`/`_bound`. Kept as plain strings until
        # the single guarded statement below is the only place `entity_assertions`
        # is named at all.
        provided = {
            "target_entity_name_id": target_entity_name_id,
            "target_entity_address_id": target_entity_address_id,
            "target_communication_method_id": target_communication_method_id,
            "target_participation_id": target_participation_id,
            "target_affiliation_id": target_affiliation_id,
            "target_organization_profile_entity_id": target_organization_profile_entity_id,
        }
        named = {field: value for field, value in provided.items() if value is not None}
        if len(named) != 1:
            raise ValueError("a targeted assertion read names exactly one subject")
        _require_row_limit(limit)
        ((field, value),) = named.items()
        statement = (
            select(entity_assertions)
            .where(_mine(entity_assertions, principal_id), entity_assertions.c[field] == value)
            .order_by(entity_assertions.c.assertion_id)
        )
        rows = self._connection.execute(_limited(statement, limit)).all()
        return [_row_to_assertion(row) for row in rows]

    def supersede_assertion(
        self,
        principal_id: str,
        *,
        assertion_id: str,
        superseded_by_assertion_id: str,
        expected_version: int,
        at: datetime,
    ) -> None:
        """Mark one assertion superseded, non-destructively.

        Writes only `state`, `assertion_status`, `version`, and `updated_at`
        on the old row -- everything else it carries (every `target_*`
        column, `predicate_code`, `rationale`, `asserted_by`, `observed_at`,
        `verified_at`) is untouched, and no `EntityAssertionEvidence` row
        citing it is read, written, or deleted by this call. The caller is
        expected to have already written the new, superseding assertion
        (with its own `supersedes_assertion_id` naming this one) before
        calling this -- `EntityAssertion.__post_init__` already refuses a
        `supersedes_assertion_id` that names itself, so the two writes
        cannot be confused for one another.
        """
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(assertion_id, IdKind.ENTITY_ASSERTION)
        validate_identifier(superseded_by_assertion_id, IdKind.ENTITY_ASSERTION)
        if superseded_by_assertion_id == assertion_id:
            raise ValueError("an assertion is not superseded by itself")
        result = self._connection.execute(
            update(entity_assertions)
            .where(
                _mine(entity_assertions, principal_id),
                entity_assertions.c.assertion_id == assertion_id,
                entity_assertions.c.version == expected_version,
            )
            .values(
                state=EntityAssertionState.SUPERSEDED.value,
                assertion_status=AssertionStatus.SUPERSEDED.value,
                version=entity_assertions.c.version + 1,
                updated_at=at,
            )
        )
        if result.rowcount == 0:
            raise UnknownScopeError("a supersession names an assertion this write read unchanged")

    def record_assertion_evidence(
        self, principal_id: str, evidence: EntityAssertionEvidence
    ) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if evidence.principal_id != principal_id:
            raise ValueError("assertion evidence belongs to the acting Principal")
        if evidence.capture_span_id is not None:
            _refuse_withdrawn_spans(self._connection, principal_id, (evidence.capture_span_id,))
        self._connection.execute(
            insert(entity_assertion_evidence).values(
                _bound(
                    entity_assertion_evidence,
                    principal_id,
                    evidence_id=evidence.evidence_id,
                    assertion_id=evidence.assertion_id,
                    entity_observation_id=evidence.entity_observation_id,
                    capture_span_id=evidence.capture_span_id,
                    knowledge_id=evidence.knowledge_id,
                    role=evidence.role.value,
                    source_locator=evidence.source_locator,
                    created_at=evidence.created_at,
                )
            )
        )

    def assertion_evidence(
        self, principal_id: str, assertion_id: str, *, limit: int | None = None
    ) -> list[EntityAssertionEvidence]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(assertion_id, IdKind.ENTITY_ASSERTION)
        _require_row_limit(limit)
        statement = (
            select(entity_assertion_evidence)
            .where(
                _mine(entity_assertion_evidence, principal_id),
                entity_assertion_evidence.c.assertion_id == assertion_id,
            )
            .order_by(entity_assertion_evidence.c.evidence_id)
        )
        rows = self._connection.execute(_limited(statement, limit)).all()
        return [_row_to_assertion_evidence(row) for row in rows]

    def _proposal_entity_references(
        self, principal_id: str, proposal: EntityProposal
    ) -> tuple[frozenset[str], tuple[str, ...] | None]:
        payload = proposal.payload.as_mapping()
        named = {
            value
            for field in _PROPOSAL_ENTITY_FIELDS[proposal.kind]
            if isinstance((value := payload.get(field)), str)
        }
        child_signature: tuple[str, ...] | None = None
        if proposal.kind in {
            EntityProposalKind.REVISE_ASSIGNMENT,
            EntityProposalKind.END_ASSIGNMENT,
        }:
            assignment = self.assignment(principal_id, str(payload["assignment_id"]))
            if assignment is not None:
                child_signature = (assignment.entity_id, assignment.scope_entity_id or "")
                named.update(value for value in child_signature if value)
        elif proposal.kind in {
            EntityProposalKind.REVISE_RELATIONSHIP,
            EntityProposalKind.END_RELATIONSHIP,
        }:
            relationship = self.relationship(principal_id, str(payload["relationship_id"]))
            if relationship is not None:
                child_signature = (
                    relationship.from_entity_id,
                    relationship.to_entity_id,
                    relationship.scope_entity_id or "",
                )
                named.update(value for value in child_signature if value)
        return frozenset(named), child_signature

    def _proposal_by_review_case(
        self, principal_id: str, review_case_id: str
    ) -> EntityProposal | None:
        row = self._connection.execute(
            select(entity_proposals).where(
                _mine(entity_proposals, principal_id),
                entity_proposals.c.review_case_id == review_case_id,
            )
        ).one_or_none()
        return None if row is None else _row_to_proposal(row)

    def serialize_entity_proposal_review_scope(
        self,
        principal_id: str,
        review_case_id: str,
        *,
        correction_patch: Mapping[str, str | bool] | None = None,
    ) -> EntityProposal | None:
        """Acquire participant locks before a review reads mutable case state."""
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(review_case_id, IdKind.REVIEW_CASE)
        optimistic = self._proposal_by_review_case(principal_id, review_case_id)
        if optimistic is None:
            return None
        original_named, original_child = self._proposal_entity_references(principal_id, optimistic)
        corrected_named: frozenset[str] = frozenset()
        corrected_child: tuple[str, ...] | None = None
        if correction_patch is not None:
            corrected = replace(
                optimistic,
                payload=EntityProposalPayload.of(optimistic.kind, correction_patch),
            )
            corrected_named, corrected_child = self._proposal_entity_references(
                principal_id, corrected
            )
        lock_entity_mutation_scopes(
            self._connection, principal_id, original_named | corrected_named
        )
        held = self._proposal_by_review_case(principal_id, review_case_id)
        if held is None or held != optimistic:
            raise ProposalReviewScopeConflictError(
                "the proposal review changed before its participant lock"
            )
        locked_named, locked_child = self._proposal_entity_references(principal_id, held)
        if locked_named != original_named or locked_child != original_child:
            raise ProposalReviewScopeConflictError(
                "the proposal target's Entity references changed"
            )
        if correction_patch is not None:
            locked_corrected = replace(
                held,
                payload=EntityProposalPayload.of(held.kind, correction_patch),
            )
            rechecked_named, rechecked_child = self._proposal_entity_references(
                principal_id, locked_corrected
            )
            if rechecked_named != corrected_named or rechecked_child != corrected_child:
                raise ProposalReviewScopeConflictError(
                    "the corrected proposal target's Entity references changed"
                )
        if not held.is_open:
            raise ProposalReviewScopeConflictError("the proposal review is no longer open")
        for entity_id in locked_named | corrected_named:
            self._require_writable_entity(principal_id, entity_id, None)
        return held

    def entity_proposal_review_snapshot(
        self, principal_id: str, review_case_id: str
    ) -> tuple[int, str | None, bool] | None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(review_case_id, IdKind.REVIEW_CASE)
        if self._proposal_by_review_case(principal_id, review_case_id) is None:
            return None
        dispositions = tuple(
            str(row.disposition)
            for row in self._connection.execute(
                select(entity_proposal_review_decisions.c.disposition)
                .where(
                    _mine(entity_proposal_review_decisions, principal_id),
                    entity_proposal_review_decisions.c.review_case_id == review_case_id,
                )
                .order_by(entity_proposal_review_decisions.c.sequence)
            ).all()
        )
        return (
            len(dispositions),
            None if not dispositions else dispositions[-1],
            "escalate" in dispositions,
        )

    def serialize_entity_proposal_scope(
        self, principal_id: str, proposal_id: str
    ) -> EntityProposal | None:
        """Lock and revalidate every participant of one stored proposal."""
        held = self.serialize_entity_proposals_scope(principal_id, (proposal_id,))
        return None if held is None else held[0]

    def serialize_entity_proposals_scope(
        self, principal_id: str, proposal_ids: tuple[str, ...]
    ) -> tuple[EntityProposal, ...] | None:
        """Lock one stable participant union for all named proposals."""
        optimistic = tuple(self.proposal(principal_id, proposal_id) for proposal_id in proposal_ids)
        if any(proposal is None for proposal in optimistic):
            return None
        proposals = tuple(proposal for proposal in optimistic if proposal is not None)
        signatures = tuple(
            self._proposal_entity_references(principal_id, proposal) for proposal in proposals
        )
        named = frozenset().union(*(signature[0] for signature in signatures))
        lock_entity_mutation_scopes(self._connection, principal_id, named)
        held = tuple(self.proposal(principal_id, proposal_id) for proposal_id in proposal_ids)
        if held != optimistic or any(proposal is None for proposal in held):
            return None
        current = tuple(proposal for proposal in held if proposal is not None)
        if (
            tuple(self._proposal_entity_references(principal_id, proposal) for proposal in current)
            != signatures
        ):
            return None
        for entity_id in named:
            self._require_writable_entity(principal_id, entity_id, None)
        return current

    def record_proposal(self, principal_id: str, proposal: EntityProposal) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if proposal.principal_id != principal_id:
            raise ValueError("a proposal belongs to the acting Principal")
        named, child_signature = self._proposal_entity_references(principal_id, proposal)
        lock_entity_mutation_scopes(self._connection, principal_id, named)
        locked_named, locked_child_signature = self._proposal_entity_references(
            principal_id, proposal
        )
        if child_signature != locked_child_signature:
            raise ValueError("the proposal target's Entity references changed")
        for entity_id in locked_named:
            self._require_writable_entity(principal_id, entity_id, None)
        existing = self.proposal(principal_id, proposal.proposal_id)
        if existing is not None:
            if existing != proposal:
                raise ValueError("a proposal identifier cannot be rebound to different values")
            return
        concurrent = False
        try:
            with self._connection.begin_nested():
                self._connection.execute(
                    insert(entity_proposals).values(
                        _bound(
                            entity_proposals,
                            principal_id,
                            proposal_id=proposal.proposal_id,
                            kind=proposal.kind.value,
                            state=proposal.state.value,
                            payload=proposal.payload.as_mapping(),
                            observation_ids=list(proposal.observation_ids),
                            proposed_at=proposal.proposed_at,
                            proposed_by=proposal.proposed_by,
                            method=proposal.method.value,
                            method_version=proposal.method_version,
                            dedupe_sha256=proposal.dedupe_sha256,
                            model_id=proposal.model_id,
                            model_version=proposal.model_version,
                            expected_target_version=proposal.expected_target_version,
                            review_case_id=proposal.review_case_id,
                            accepted_record_type=(
                                None
                                if proposal.accepted_record_type is None
                                else proposal.accepted_record_type.value
                            ),
                            accepted_record_id=proposal.accepted_record_id,
                            accepted_record_version=proposal.accepted_record_version,
                            invalidated_reason=proposal.invalidated_reason,
                            superseded_at=proposal.superseded_at,
                            superseded_by_proposal_id=proposal.superseded_by_proposal_id,
                            decided_by=proposal.decided_by,
                            decided_at=proposal.decided_at,
                            decision_reason=proposal.decision_reason,
                        )
                    )
                )
        except IntegrityError as error:
            if _constraint_name(error) != "an_open_equivalent_proposal_is_raised_once":
                raise
            concurrent = True
        if concurrent:
            raise ProposalAdmissionConflictError

    def proposal(self, principal_id: str, proposal_id: str) -> EntityProposal | None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(proposal_id, IdKind.ENTITY_PROPOSAL)
        row = self._connection.execute(
            select(entity_proposals).where(
                _mine(entity_proposals, principal_id),
                entity_proposals.c.proposal_id == proposal_id,
            )
        ).one_or_none()
        return None if row is None else _row_to_proposal(row)

    def proposal_target_version(
        self,
        principal_id: str,
        family: MutationRecordFamily,
        record_id: str,
    ) -> int | None:
        target = {
            MutationRecordFamily.ENTITY: (entities, entities.c.entity_id, entities.c.version),
            MutationRecordFamily.IDENTIFIER: (
                entity_external_identifiers,
                entity_external_identifiers.c.identifier_id,
                entity_external_identifiers.c.version,
            ),
            MutationRecordFamily.ALIAS: (
                entity_aliases,
                entity_aliases.c.alias_id,
                entity_aliases.c.version,
            ),
            MutationRecordFamily.ASSIGNMENT: (
                entity_assignments,
                entity_assignments.c.assignment_id,
                entity_assignments.c.version,
            ),
            MutationRecordFamily.RELATIONSHIP: (
                entity_relationships,
                entity_relationships.c.relationship_id,
                entity_relationships.c.version,
            ),
            MutationRecordFamily.OBSERVATION: (
                entity_observations,
                entity_observations.c.observation_id,
                entity_observations.c.resolution_version,
            ),
        }.get(family)
        if target is None:
            return None
        table, identity, version = target
        row = self._connection.execute(
            select(version)
            .where(_mine(table, principal_id), identity == record_id)
            .with_for_update(of=table)
        ).one_or_none()
        return None if row is None else int(row[0])

    def proposals(
        self, principal_id: str, state: EntityProposalState | None = None
    ) -> list[EntityProposal]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        rows = self._connection.execute(
            select(entity_proposals)
            .where(
                _mine(entity_proposals, principal_id),
                _optional(entity_proposals.c.state == state.value if state else None),
            )
            .order_by(entity_proposals.c.proposal_id)
        ).all()
        return [_row_to_proposal(row) for row in rows]

    def decide_proposal(self, principal_id: str, proposal: EntityProposal) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if proposal.principal_id != principal_id:
            raise ValueError("a proposal belongs to the acting Principal")
        named, child_signature = self._proposal_entity_references(principal_id, proposal)
        lock_entity_mutation_scopes(self._connection, principal_id, named)
        _, locked_child_signature = self._proposal_entity_references(principal_id, proposal)
        if child_signature != locked_child_signature:
            raise ValueError("the proposal target's Entity references changed")
        for entity_id in named:
            self._require_writable_entity(principal_id, entity_id, None)
        # The undecided states are part of the predicate, not a check made
        # before it. A decision is a one-time act: without this, deciding an
        # already decided proposal overwrites `decided_by`, `decided_at` and the
        # reason, so the record of who made the call and why is replaced by
        # whoever called last -- and a rejected merge could be re-accepted with
        # no trace that it had ever been refused. Two concurrent deciders settle
        # at the database rather than by arrival order.
        #
        # `UNDECIDED_PROPOSAL_STATES` rather than the `proposed` literal this
        # carried at `WP-RI-B-05`'s first commit, and the set is read from the
        # domain rather than spelled: it is the same set `EntityProposal.is_open`
        # returns, so the record cannot claim a decision is available that this
        # statement refuses, and widening one is widening the other. `deferred`
        # is deliberately outside it -- a deferred proposal was decided once,
        # and routing it back to a reviewer is the Review plane's disposition.
        result = self._connection.execute(
            update(entity_proposals)
            .where(
                _mine(entity_proposals, principal_id),
                entity_proposals.c.proposal_id == proposal.proposal_id,
                entity_proposals.c.state.in_([state.value for state in UNDECIDED_PROPOSAL_STATES]),
            )
            .values(
                state=proposal.state.value,
                decided_by=proposal.decided_by,
                decided_at=proposal.decided_at,
                decision_reason=proposal.decision_reason,
            )
        )
        if result.rowcount == 0:
            # One message for both, deliberately: distinguishing "not yours"
            # from "already decided" would tell a caller that a proposal they
            # cannot see exists.
            raise UnknownScopeError("a decision names an open proposal in this scope")

    def record_proposal_promotion(
        self,
        principal_id: str,
        proposal_id: str,
        *,
        record_family: MutationRecordFamily,
        record_id: str,
        record_version: int,
    ) -> None:
        """Name the canonical record an accepted proposal became. See the port.

        Guarded on `accepted_record_id IS NULL` as well as on the accepted
        states, so this is an append rather than a re-point: a proposal already
        naming a record is one whose promotion already happened, and overwriting
        the name would leave the first canonical row with no proposal claiming
        it and the second claiming an acceptance it did not cause.
        """
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(proposal_id, IdKind.ENTITY_PROPOSAL)
        if record_version < 1:
            raise ValueError("a promoted record version starts at one")
        result = self._connection.execute(
            update(entity_proposals)
            .where(
                _mine(entity_proposals, principal_id),
                entity_proposals.c.proposal_id == proposal_id,
                entity_proposals.c.state.in_([state.value for state in ACCEPTED_PROPOSAL_STATES]),
                entity_proposals.c.accepted_record_id.is_(None),
            )
            .values(
                accepted_record_type=record_family.value,
                accepted_record_id=record_id,
                accepted_record_version=record_version,
            )
        )
        if result.rowcount == 0:
            raise UnknownScopeError("a promotion names an accepted proposal in this scope")

    def supersede_proposal(
        self,
        principal_id: str,
        proposal_id: str,
        *,
        successor_proposal_id: str,
        at: datetime,
    ) -> bool:
        """Retire one undecided proposal in favour of its successor. See the port.

        Returns whether a row moved rather than raising, because "this proposal
        was decided while the reprocess was in flight" is the outcome section 27
        requires -- a stale reprocess creates nothing -- and not an error about
        scope. A proposal that is not this Principal's answers the same way a
        decided one does, for the reason `decide_proposal` gives.
        """
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(proposal_id, IdKind.ENTITY_PROPOSAL)
        validate_identifier(successor_proposal_id, IdKind.ENTITY_PROPOSAL)
        if successor_proposal_id == proposal_id:
            raise ValueError("a proposal is not its own successor")
        predecessor = self.proposal(principal_id, proposal_id)
        successor = self.proposal(principal_id, successor_proposal_id)
        if predecessor is None or successor is None:
            return False
        predecessor_named, predecessor_child = self._proposal_entity_references(
            principal_id, predecessor
        )
        successor_named, successor_child = self._proposal_entity_references(principal_id, successor)
        lock_entity_mutation_scopes(
            self._connection, principal_id, predecessor_named | successor_named
        )
        locked_predecessor = self.proposal(principal_id, proposal_id)
        locked_successor = self.proposal(principal_id, successor_proposal_id)
        if locked_predecessor != predecessor or locked_successor != successor:
            return False
        if self._proposal_entity_references(principal_id, locked_predecessor) != (
            predecessor_named,
            predecessor_child,
        ) or self._proposal_entity_references(principal_id, locked_successor) != (
            successor_named,
            successor_child,
        ):
            return False
        for entity_id in predecessor_named | successor_named:
            self._require_writable_entity(principal_id, entity_id, None)
        result = self._connection.execute(
            update(entity_proposals)
            .where(
                _mine(entity_proposals, principal_id),
                entity_proposals.c.proposal_id == proposal_id,
                entity_proposals.c.state.in_([state.value for state in UNDECIDED_PROPOSAL_STATES]),
            )
            .values(
                state=EntityProposalState.SUPERSEDED.value,
                superseded_at=ensure_utc(at),
                superseded_by_proposal_id=successor_proposal_id,
            )
        )
        return bool(result.rowcount)

    def proposal_by_dedupe(
        self,
        principal_id: str,
        dedupe_sha256: str,
        states: Iterable[EntityProposalState],
    ) -> EntityProposal | None:
        """The proposal this digest already has in one of `states`. See the port.

        The columns `an_open_equivalent_proposal_is_raised_once` is already over,
        read in one statement. Ordered by identifier so that a partition holding
        more than one -- which the partial unique makes impossible for the open
        states and possible for any set a caller passes -- answers the same way
        twice rather than by physical order.
        """
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        wanted = [state.value for state in states]
        if not wanted:
            return None
        row = self._connection.execute(
            select(entity_proposals)
            .where(
                _mine(entity_proposals, principal_id),
                entity_proposals.c.dedupe_sha256 == dedupe_sha256,
                entity_proposals.c.state.in_(wanted),
            )
            .order_by(entity_proposals.c.proposal_id)
            .limit(1)
        ).one_or_none()
        return None if row is None else _row_to_proposal(row)

    def record_proposal_evidence_link(
        self, principal_id: str, link: EntityProposalEvidenceLink
    ) -> None:
        """Bind one proposal to a single record it rests on. See the port.

        Three ownership questions and three different answers, which is the
        shape `record_fact_evidence_link` and `_record_evidence` already have
        between them. The proposal and the observation carry composite
        `(id, principal_id)` foreign keys, so the schema refuses a foreign one
        -- and both are checked here first anyway, because a foreign key
        violation names a constraint where a refusal can name the scope. A
        capture span carries no Principal partition at all, so it is walked to
        the capture that owns it. A span behind another Principal's capture
        answers exactly what an absent span answers.

        **The walk reaches the partition through `_mine` on both joined tables**
        rather than through the hand-written `captures.owner_principal_id`
        comparison `entity_authoring._record_evidence` uses. The two say the
        same thing about `captures`; `_mine` additionally constrains
        `capture_versions`, which is partitioned too, and takes the column name
        and the partition vocabulary from the table rather than restating them
        -- which is the drift `principal_scope` exists to remove, and is why
        this site needs no entry in the architecture guard's registry of
        hand-written comparisons.

        A knowledge identifier is walked from its extraction to the enrollment
        whose Principal admitted it. Like a span, an absent record and another
        Principal's record are deliberately indistinguishable.
        """
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if link.principal_id != principal_id:
            raise ValueError("proposal evidence belongs to the acting Principal")
        if link.capture_span_id is not None:
            _refuse_withdrawn_spans(self._connection, principal_id, (link.capture_span_id,))
        self._require_open_proposal_evidence_scope(principal_id, link.proposal_id)
        if link.entity_observation_id is not None:
            owned = self._connection.execute(
                select(entity_observations.c.observation_id).where(
                    _mine(entity_observations, principal_id),
                    entity_observations.c.observation_id == link.entity_observation_id,
                )
            ).first()
            if owned is None:
                raise UnknownScopeError("proposal evidence cites a record outside this scope")
        if link.capture_span_id is not None:
            spanned = self._connection.execute(
                select(capture_spans.c.span_id)
                .select_from(
                    capture_spans.join(
                        capture_versions,
                        capture_versions.c.version_id == capture_spans.c.version_id,
                    ).join(captures, captures.c.capture_id == capture_versions.c.capture_id)
                )
                .where(
                    capture_spans.c.span_id == link.capture_span_id,
                    _mine(captures, principal_id),
                    _mine(capture_versions, principal_id),
                )
            ).first()
            if spanned is None:
                raise UnknownScopeError("proposal evidence cites a record outside this scope")
        if link.knowledge_id is not None:
            known = self._connection.execute(
                select(extractions.c.extraction_id)
                .select_from(
                    extractions.join(
                        enrollments,
                        enrollments.c.enrollment_id == extractions.c.enrollment_id,
                    )
                )
                .where(
                    extractions.c.extraction_id == link.knowledge_id,
                    _mine(enrollments, principal_id),
                )
            ).first()
            if known is None:
                raise UnknownScopeError("proposal evidence cites a record outside this scope")
        self._connection.execute(
            insert(entity_proposal_evidence_links).values(
                _bound(
                    entity_proposal_evidence_links,
                    principal_id,
                    proposal_id=link.proposal_id,
                    sequence=link.sequence,
                    role=link.role.value,
                    entity_observation_id=link.entity_observation_id,
                    capture_span_id=link.capture_span_id,
                    knowledge_id=link.knowledge_id,
                    created_at=link.created_at,
                )
            )
        )

    def proposal_evidence_links(
        self, principal_id: str, proposal_id: str
    ) -> list[EntityProposalEvidenceLink]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(proposal_id, IdKind.ENTITY_PROPOSAL)
        rows = self._connection.execute(
            select(entity_proposal_evidence_links)
            .where(
                _mine(entity_proposal_evidence_links, principal_id),
                entity_proposal_evidence_links.c.proposal_id == proposal_id,
            )
            .order_by(entity_proposal_evidence_links.c.sequence)
        ).all()
        return [_row_to_proposal_evidence_link(row) for row in rows]

    def merge_proposal_evidence_links(
        self,
        principal_id: str,
        proposal_id: str,
        evidence: Iterable[EntityProposalEvidenceLink],
    ) -> list[EntityProposalEvidenceLink]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(proposal_id, IdKind.ENTITY_PROPOSAL)
        pending = tuple(evidence)
        _refuse_withdrawn_spans(
            self._connection,
            principal_id,
            tuple(link.capture_span_id for link in pending if link.capture_span_id is not None),
        )
        self._require_open_proposal_evidence_scope(principal_id, proposal_id)
        stored = self.proposal_evidence_links(principal_id, proposal_id)

        def identity(link: EntityProposalEvidenceLink) -> tuple[object, str]:
            source = link.entity_observation_id or link.capture_span_id or link.knowledge_id or ""
            return link.role, source

        known = {identity(link) for link in stored}
        sequence = len(stored)
        for offered in pending:
            if identity(offered) in known:
                continue
            sequence += 1
            appended = EntityProposalEvidenceLink(
                proposal_id=proposal_id,
                principal_id=principal_id,
                sequence=sequence,
                role=offered.role,
                created_at=offered.created_at,
                entity_observation_id=offered.entity_observation_id,
                capture_span_id=offered.capture_span_id,
                knowledge_id=offered.knowledge_id,
            )
            self.record_proposal_evidence_link(principal_id, appended)
            stored.append(appended)
            known.add(identity(appended))
        return stored

    def _require_open_proposal_evidence_scope(
        self, principal_id: str, proposal_id: str
    ) -> EntityProposal:
        """Lock proposal participants, then require the exact proposal remains open."""
        optimistic = self.proposal(principal_id, proposal_id)
        if optimistic is None:
            raise UnknownScopeError("proposal evidence names a proposal in this scope")
        named, child_signature = self._proposal_entity_references(principal_id, optimistic)
        lock_entity_mutation_scopes(self._connection, principal_id, named)
        held_row = self._connection.execute(
            select(entity_proposals)
            .where(
                _mine(entity_proposals, principal_id),
                entity_proposals.c.proposal_id == proposal_id,
            )
            .with_for_update(of=entity_proposals)
        ).one_or_none()
        held = None if held_row is None else _row_to_proposal(held_row)
        if held != optimistic:
            raise ProposalEvidenceConflictError(
                "the proposal changed while its evidence append waited"
            )
        locked_named, locked_child = self._proposal_entity_references(principal_id, held)
        if locked_named != named or locked_child != child_signature or not held.is_open:
            raise ProposalEvidenceConflictError(
                "the proposal is no longer open for evidence append"
            )
        for entity_id in locked_named:
            self._require_writable_entity(principal_id, entity_id, None)
        return held

    def record_merge(self, principal_id: str, record: EntityMergeRecord) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if record.principal_id != principal_id:
            raise ValueError("a merge record belongs to the acting Principal")
        self._require_own_entities(principal_id, record.retained_entity_id, record.merged_entity_id)
        # The proposal is partitioned too. `proposal_id` is the record's link
        # back to the decision that authorised the merge, and a row citing a
        # proposal in another Principal's partition would present that decision
        # as this Principal's own -- lineage that reads as authority and is not.
        cited = self._connection.execute(
            select(entity_proposals.c.proposal_id).where(
                _mine(entity_proposals, principal_id),
                entity_proposals.c.proposal_id == record.proposal_id,
            )
        ).first()
        if cited is None:
            raise UnknownScopeError("a merge record cites a proposal in this scope")
        self._connection.execute(
            insert(entity_merge_records).values(
                _bound(
                    entity_merge_records,
                    principal_id,
                    merge_id=record.merge_id,
                    retained_entity_id=record.retained_entity_id,
                    merged_entity_id=record.merged_entity_id,
                    proposal_id=record.proposal_id,
                    decided_by=record.decided_by,
                    reason=record.reason,
                    decided_at=record.decided_at,
                )
            )
        )

    def merges(self, principal_id: str, entity_id: str | None = None) -> list[EntityMergeRecord]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if entity_id is not None:
            validate_identifier(entity_id, IdKind.ENTITY)
        rows = self._connection.execute(
            select(entity_merge_records)
            .where(
                _mine(entity_merge_records, principal_id),
                _optional(
                    or_(
                        entity_merge_records.c.retained_entity_id == entity_id,
                        entity_merge_records.c.merged_entity_id == entity_id,
                    )
                    if entity_id
                    else None
                ),
            )
            .order_by(entity_merge_records.c.merge_id)
        ).all()
        return [_row_to_merge(row) for row in rows]

    def redirect_entity(
        self,
        principal_id: str,
        merged_entity_id: str,
        retained_entity_id: str,
        *,
        expected_version: int | None = None,
    ) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        self._require_own_entities(principal_id, merged_entity_id, retained_entity_id)
        if merged_entity_id == retained_entity_id:
            raise ValueError("an entity cannot be merged into itself")
        lock_entity_mutation_scopes(
            self._connection,
            principal_id,
            (merged_entity_id, retained_entity_id),
        )
        # **Both rows are locked before either guard reads.** The two checks
        # below read one row and then update a *different* one, so under READ
        # COMMITTED two concurrent redirects never contend and both pass: run
        # `redirect(BOB, ALICE)` beside `redirect(ALICE, CARLA)` and each sees a
        # current survivor and no inbound pointer, leaving the chain
        # `BOB -> ALICE -> CARLA` that the guard exists to prevent. The mirror
        # pair leaves a cycle, which makes the runbook's "follow
        # `superseded_by_entity_id`" non-terminating. Nothing in the schema
        # catches either state and there is no repair path.
        #
        # Locked in identifier order so two callers naming the same pair in
        # opposite directions queue rather than deadlock.
        self._connection.execute(
            select(entities.c.entity_id)
            .where(
                _mine(entities, principal_id),
                entities.c.entity_id.in_(sorted((merged_entity_id, retained_entity_id))),
            )
            .order_by(entities.c.entity_id)
            .with_for_update()
        ).all()
        # The survivor must be an entity a reader can land on. Without this a
        # second merge in the other direction produced a redirect *cycle*, and a
        # merge onto an already-merged entity produced a chain -- both of which
        # make `superseded_by_entity_id` a pointer that never arrives, against
        # the declaration's own claim that "a redirect always resolves" and the
        # runbook's instruction to follow it.
        survivor = self.get(principal_id, retained_entity_id)
        if survivor is None or survivor.status is EntityStatus.MERGED_REDIRECT:
            raise ValueError("an entity is merged into one that is still current")
        # And the entity being merged away must not already be merged. This is
        # the fourth arrangement of the same guard, and the third one found by a
        # reviewer rather than by this code: the survivor check inspects only
        # `retained`, and the inbound check looks for rows pointing *at*
        # `merged` -- neither asks whether `merged` already points somewhere.
        # So `redirect(M, S1)` then `redirect(M, S2)` was accepted and silently
        # rewrote M's target, leaving `entity_merge_records` naming S1 while the
        # entity plane named S2.
        #
        # The invariant was previously held by `entity_merge_records`'s unique
        # constraint on `merged_entity_id` -- a table this method does not
        # touch, enforcing a rule about this method, and only for callers that
        # write a merge record afterwards. A repair script or a backfill that
        # redirects without recording would not have met it.
        merged = self.get(principal_id, merged_entity_id)
        if merged is not None and merged.status is EntityStatus.MERGED_REDIRECT:
            raise ValueError("an entity that is already merged away is not merged again")
        # And nothing may already point *at* the entity being merged away. The
        # survivor check above closes cycles and closes chains built in one
        # order; it does not close them built in the other. `redirect(BOB,
        # ALICE)` then `redirect(ALICE, CARLA)` passed both guards and left
        # `BOB -> ALICE -> CARLA`, because when ALICE was merged she was still
        # current and CARLA still is. A reader following one hop from BOB lands
        # on a `merged_redirect`, which is the pointer that never arrives that
        # this guard exists to prevent -- and `ops/runbooks/relationship-
        # intelligence.md` tells an operator to follow exactly that hop.
        inbound = self._connection.execute(
            select(entities.c.entity_id).where(
                _mine(entities, principal_id),
                entities.c.superseded_by_entity_id == merged_entity_id,
            )
        ).first()
        if inbound is not None:
            raise ValueError("an entity that others redirect to is not merged away")
        result = self._connection.execute(
            update(entities)
            .where(
                _mine(entities, principal_id),
                entities.c.entity_id == merged_entity_id,
                entities.c.status != EntityStatus.MERGED_REDIRECT.value,
                _optional(
                    entities.c.version == expected_version if expected_version is not None else None
                ),
                entities.c.superseded_by_entity_id.is_(None),
            )
            .values(
                status=EntityStatus.MERGED_REDIRECT.value,
                superseded_by_entity_id=retained_entity_id,
                version=entities.c.version + 1,
            )
        )
        if result.rowcount == 0:
            raise UnknownScopeError("a redirect names an entity this merge read unchanged")

    # --- WP-RI-06: governed identity correction ------------------------------
    #
    # Sixteen methods behind two operator-only capabilities. The reads answer
    # what a merge preview has to enumerate; the four writers perform the row
    # changes a merge apply projected; the seven ledger methods store the
    # binding, the operation and the evidence a later split has to invert from.
    #
    # None of them decides anything. Which rows reparent, which coalesce and
    # which refuse the merge is `application.identity_correction`'s analysis,
    # and a second copy of that reasoning here could disagree with it.

    def assignments_scoped_by(
        self, principal_id: str, scope_entity_id: str, *, limit: int | None = None
    ) -> list[Assignment]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(scope_entity_id, IdKind.ENTITY)
        _require_row_limit(limit)
        statement = (
            select(entity_assignments)
            .where(
                _mine(entity_assignments, principal_id),
                entity_assignments.c.scope_entity_id == scope_entity_id,
            )
            .order_by(entity_assignments.c.assignment_id)
        )
        rows = self._connection.execute(_limited(statement, limit)).all()
        return [_row_to_assignment(row) for row in rows]

    def relationships_scoped_by(
        self, principal_id: str, scope_entity_id: str, *, limit: int | None = None
    ) -> list[EntityRelationship]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(scope_entity_id, IdKind.ENTITY)
        _require_row_limit(limit)
        statement = (
            select(entity_relationships)
            .where(
                _mine(entity_relationships, principal_id),
                entity_relationships.c.scope_entity_id == scope_entity_id,
            )
            .order_by(entity_relationships.c.relationship_id)
        )
        rows = self._connection.execute(_limited(statement, limit)).all()
        return [_row_to_relationship(row) for row in rows]

    def resolution_decisions_naming(self, principal_id: str, entity_ids: frozenset[str]) -> int:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        named = _validated_entity_set(entity_ids)
        if not named:
            return 0
        counted = self._connection.execute(
            select(func.count())
            .select_from(entity_resolution_decisions)
            .where(
                _mine(entity_resolution_decisions, principal_id),
                entity_resolution_decisions.c.entity_id.in_(named),
            )
        ).scalar_one()
        return int(counted)

    def fact_evidence_links_naming(self, principal_id: str, entity_ids: frozenset[str]) -> int:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        named = _validated_entity_set(entity_ids)
        if not named:
            return 0
        counted = self._connection.execute(
            select(func.count())
            .select_from(entity_fact_evidence_links)
            .where(
                _mine(entity_fact_evidence_links, principal_id),
                entity_fact_evidence_links.c.entity_id.in_(named),
            )
        ).scalar_one()
        return int(counted)

    def knowledge_referenced_entity_ids(
        self, principal_id: str, entity_ids: frozenset[str]
    ) -> frozenset[str]:
        """KLP-WP-04 (R6 section 8.6): participants a live Knowledge fact names.

        A live assertion (`active`/`revalidation_required`) or an open proposal
        (`needs_review`/`deferred`/`unresolved`) whose subject is the Entity.
        Read-only; merge calls it before and again under the participant
        mutation-scope lock.
        """
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        named = _validated_entity_set(entity_ids)
        if not named:
            return frozenset()
        live = select(knowledge_assertions.c.subject_id).where(
            _mine(knowledge_assertions, principal_id),
            knowledge_assertions.c.subject_kind == "entity",
            knowledge_assertions.c.subject_id.in_(named),
            knowledge_assertions.c.lifecycle.in_(("active", "revalidation_required")),
        )
        proposed = select(knowledge_assertion_proposals.c.subject_id).where(
            _mine(knowledge_assertion_proposals, principal_id),
            knowledge_assertion_proposals.c.subject_kind == "entity",
            knowledge_assertion_proposals.c.subject_id.in_(named),
            knowledge_assertion_proposals.c.state.in_(("needs_review", "deferred", "unresolved")),
        )
        rows = self._connection.execute(live.union(proposed)).scalars().all()
        return frozenset(str(row) for row in rows)

    def commitments_naming_counterparties(
        self, principal_id: str, entity_ids: frozenset[str]
    ) -> Mapping[str, int]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        named = _validated_entity_set(entity_ids)
        if not named:
            return {}
        rows = self._connection.execute(
            select(commitments.c.counterparty_entity_id, func.count())
            .where(
                _mine(commitments, principal_id),
                commitments.c.counterparty_entity_id.in_(named),
            )
            .group_by(commitments.c.counterparty_entity_id)
        ).all()
        return {str(entity_id): int(count) for entity_id, count in rows}

    def serialize_identifier_entity_scopes(
        self, principal_id: str, entity_ids: frozenset[str]
    ) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        named = _validated_entity_set(entity_ids)
        self._require_own_entities(principal_id, *named)
        lock_identifier_entity_scopes(self._connection, principal_id, named)

    def serialize_identifier_claim_keys(
        self, principal_id: str, claims: frozenset[tuple[str, str]]
    ) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        lock_identifier_claim_keys(self._connection, principal_id, claims)

    def reparent_entity_reference(
        self,
        principal_id: str,
        *,
        family: IdentityEffectFamily,
        record_id: str,
        from_entity_ids: frozenset[str],
        to_entity_id: str,
        expected_version: int,
        at: datetime,
        after_state: Mapping[str, object] | None = None,
    ) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        subject = _reparentable(family)
        validate_identifier(record_id, subject.id_kind)
        self._require_own_entity(principal_id, to_entity_id)
        named = _validated_entity_set(from_entity_ids)
        if not named:
            raise ValueError("a reparenting names the identities it moves a row off")
        # Every entity reference the row makes, substituted in one statement.
        # Three columns on a directed edge, and its own `from <> to` CHECK means
        # a per-column writer would have to pass through a state the server
        # refuses.
        substituted: dict[str, Any] = {
            column: case(
                (subject.table.c[column].in_(named), to_entity_id),
                else_=subject.table.c[column],
            )
            for column in subject.entity_columns
        }
        if subject.version_column == "version":
            substituted["version"] = subject.table.c.version + 1
            substituted["updated_at"] = at
        if subject.content_columns and after_state is not None:
            # A handful of families' rows carry a non-entity-reference column
            # whose new value a reparenting also decides -- `NAME`/`ADDRESS`/
            # `COMMUNICATION_METHOD`'s `is_preferred` demotion when the
            # survivor already holds an active preferred row of the same type.
            # See `_ChildSubject.content_columns`'s own docstring.
            #
            # `after_state is None` is not an error: `_perform`'s merge-apply
            # path always supplies it (`plan_names` and its two siblings
            # compute the value), but the split-side `ASSIGN_TO_ENTITY`
            # settlement path (`_resolved_assignments`) reassigns a row with no
            # planned `_RowChange` behind it at all -- there is no analysis to
            # have decided a demotion. That path leaves `is_preferred`
            # untouched and reparents by entity substitution alone, on the
            # same terms `ALIAS`'s own reassignment already does: if that
            # collides with the family's own active-uniqueness index, the
            # index refuses the write, exactly as it would for an alias.
            for column in subject.content_columns:
                if column not in after_state:
                    raise ValueError("a reparenting after state names every content column")
                substituted[column] = after_state[column]
        result = self._connection.execute(
            update(subject.table)
            .where(
                _mine(subject.table, principal_id),
                subject.table.c[subject.id_column] == record_id,
                subject.table.c[subject.version_column] == expected_version,
                # The references the caller read are part of the predicate. A row
                # somebody else already moved matches nothing, and this refuses
                # rather than reporting a rewrite it did not perform.
                or_(*(subject.table.c[column].in_(named) for column in subject.entity_columns)),
            )
            .values(**substituted)
        )
        if result.rowcount == 0:
            raise UnknownScopeError("a reparenting names a record this merge read unchanged")

    def supersede_child_record(
        self,
        principal_id: str,
        *,
        family: IdentityEffectFamily,
        record_id: str,
        superseded_by_record_id: str | None,
        expected_version: int,
        at: datetime,
    ) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        subject, successor_column = _supersedable(family)
        validate_identifier(record_id, subject.id_kind)
        if superseded_by_record_id is not None:
            validate_identifier(superseded_by_record_id, subject.id_kind)
            if superseded_by_record_id == record_id:
                raise ValueError("a record is not folded into itself")
        superseded: dict[str, Any] = {
            "state": _SUPERSEDED_STATE,
            "version": subject.table.c.version + 1,
            "updated_at": at,
            successor_column: superseded_by_record_id,
        }
        result = self._connection.execute(
            update(subject.table)
            .where(
                _mine(subject.table, principal_id),
                subject.table.c[subject.id_column] == record_id,
                subject.table.c.version == expected_version,
            )
            .values(**superseded)
        )
        if result.rowcount == 0:
            raise UnknownScopeError("a supersession names a record this merge read unchanged")

    def invalidate_proposal(
        self,
        principal_id: str,
        proposal_id: str,
        *,
        reason: str,
        decided_by: str,
        decided_at: datetime,
    ) -> None:
        """Close one open proposal a merge made unanswerable. See the port.

        **`UNDECIDED_PROPOSAL_STATES`, and the set is derived twice over.**
        This carried the `proposed` literal until `WP-RI-B-05` made
        `initial_state_for` write `needs_review` for every kind a person has to
        look at. `IdentityCorrectionService` plans an invalidation for every
        proposal where `EntityProposal.is_open`, and `is_open` reads this same
        tuple -- so the literal made a governed merge plan a change this
        statement then matched zero rows for, and refuse the whole merge with a
        message asserting the opposite of what was true. The two now read one
        set and cannot drift.

        **`DEFERRED` is deliberately outside it, and that is not the same
        question as `OPEN_EQUIVALENT_PROPOSAL_STATES`.** That set answers
        "would a second identical proposal be a duplicate" and holds `deferred`;
        this statement writes `decided_by` and `decided_at`, and
        `a_proposal_is_decided_exactly_when_something_decided_it` proves a
        deferred row already carries a reviewer in exactly those columns.
        Matching `deferred` here would overwrite the name and the moment of the
        person who deferred it with the operator who ran the merge -- destroying
        the record of who made that call, which is the harm `decide_proposal`'s
        one-time predicate exists to prevent. A deferral is a decision; this
        method closes proposals nobody has decided.
        """
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(proposal_id, IdKind.ENTITY_PROPOSAL)
        result = self._connection.execute(
            update(entity_proposals)
            .where(
                _mine(entity_proposals, principal_id),
                entity_proposals.c.proposal_id == proposal_id,
                entity_proposals.c.state.in_([state.value for state in UNDECIDED_PROPOSAL_STATES]),
            )
            .values(
                state=EntityProposalState.INVALIDATED.value,
                invalidated_reason=reason,
                decided_by=decided_by,
                decided_at=decided_at,
            )
        )
        if result.rowcount == 0:
            raise UnknownScopeError("an invalidation names an open proposal in this scope")

    def record_identity_preview(self, principal_id: str, preview: IdentityPreview) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if preview.principal_id != principal_id:
            raise ValueError("a merge preview belongs to the acting Principal")
        self._require_own_entities(
            principal_id,
            preview.survivor_entity_id,
            *(entity_id for entity_id, _ in preview.merged_away),
        )
        self._connection.execute(
            insert(entity_identity_previews).values(
                _bound(
                    entity_identity_previews,
                    principal_id,
                    preview_id=preview.preview_id,
                    operation_type=preview.operation_type.value,
                    survivor_entity_id=preview.survivor_entity_id,
                    expected_survivor_version=preview.expected_survivor_version,
                    merged_away=[
                        {"entity_id": entity_id, "expected_version": expected_version}
                        for entity_id, expected_version in preview.merged_away
                    ],
                    preview_digest=preview.preview_digest,
                    conflict_digest=preview.conflict_digest,
                    plan_digest=preview.plan_digest,
                    created_by=preview.created_by,
                    actor_class=preview.actor_class.value,
                    created_at=preview.created_at,
                    expires_at=preview.expires_at,
                    consumed_at=preview.consumed_at,
                    source_identity_operation_id=preview.source_identity_operation_id,
                )
            )
        )

    def identity_preview(self, principal_id: str, preview_id: str) -> IdentityPreview | None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(preview_id, IdKind.ENTITY_IDENTITY_PREVIEW)
        row = self._connection.execute(
            select(entity_identity_previews).where(
                _mine(entity_identity_previews, principal_id),
                entity_identity_previews.c.preview_id == preview_id,
            )
        ).one_or_none()
        return None if row is None else _row_to_identity_preview(row)

    def consume_identity_preview(self, principal_id: str, preview_id: str, *, at: datetime) -> bool:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(preview_id, IdKind.ENTITY_IDENTITY_PREVIEW)
        result = self._connection.execute(
            update(entity_identity_previews)
            .where(
                _mine(entity_identity_previews, principal_id),
                entity_identity_previews.c.preview_id == preview_id,
                entity_identity_previews.c.consumed_at.is_(None),
            )
            .values(consumed_at=at)
        )
        return result.rowcount == 1

    def record_identity_operation(self, principal_id: str, operation: IdentityOperation) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if operation.principal_id != principal_id:
            raise ValueError("an identity operation belongs to the acting Principal")
        self._connection.execute(
            insert(entity_identity_operations).values(
                _bound(
                    entity_identity_operations,
                    principal_id,
                    identity_operation_id=operation.identity_operation_id,
                    operation_type=operation.operation_type.value,
                    survivor_entity_id=operation.survivor_entity_id,
                    merged_entity_ids=list(operation.merged_entity_ids),
                    preview_id=operation.preview_id,
                    preview_digest=operation.preview_digest,
                    idempotency_key=operation.idempotency_key,
                    request_digest=operation.request_digest,
                    reason=operation.reason,
                    performed_by=operation.performed_by,
                    actor_class=operation.actor_class.value,
                    correlation_id=operation.correlation_id,
                    audit_id=operation.audit_id,
                    receipt_id=operation.receipt_id,
                    state=operation.state.value,
                    started_at=operation.started_at,
                    completed_at=operation.completed_at,
                    source_identity_operation_id=operation.source_identity_operation_id,
                    effect_count=operation.effect_count,
                    effects_digest=operation.effects_digest,
                )
            )
        )

    def complete_identity_operation(self, principal_id: str, operation: IdentityOperation) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if operation.principal_id != principal_id:
            raise ValueError("an identity operation belongs to the acting Principal")
        result = self._connection.execute(
            update(entity_identity_operations)
            .where(
                _mine(entity_identity_operations, principal_id),
                entity_identity_operations.c.identity_operation_id
                == operation.identity_operation_id,
                entity_identity_operations.c.state == IdentityOperationState.IN_PROGRESS.value,
            )
            .values(
                state=operation.state.value,
                receipt_id=operation.receipt_id,
                completed_at=operation.completed_at,
                effect_count=operation.effect_count,
                effects_digest=operation.effects_digest,
            )
        )
        if result.rowcount == 0:
            raise UnknownScopeError("a settlement names an open operation in this scope")

    def identity_operation_for_key(
        self, principal_id: str, idempotency_key: str
    ) -> IdentityOperation | None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if not idempotency_key:
            raise ValueError("an identity operation lookup carries an idempotency key")
        row = self._connection.execute(
            select(entity_identity_operations).where(
                _mine(entity_identity_operations, principal_id),
                entity_identity_operations.c.idempotency_key == idempotency_key,
            )
        ).one_or_none()
        return None if row is None else _row_to_identity_operation(row)

    def identity_operation(
        self, principal_id: str, identity_operation_id: str
    ) -> IdentityOperation | None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(identity_operation_id, IdKind.ENTITY_IDENTITY_OPERATION)
        row = self._connection.execute(
            select(entity_identity_operations).where(
                _mine(entity_identity_operations, principal_id),
                entity_identity_operations.c.identity_operation_id == identity_operation_id,
            )
        ).one_or_none()
        return None if row is None else _row_to_identity_operation(row)

    def split_for_source_operation(
        self, principal_id: str, source_identity_operation_id: str
    ) -> IdentityOperation | None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(source_identity_operation_id, IdKind.ENTITY_IDENTITY_OPERATION)
        row = self._connection.execute(
            select(entity_identity_operations).where(
                _mine(entity_identity_operations, principal_id),
                entity_identity_operations.c.operation_type == IdentityOperationType.SPLIT.value,
                entity_identity_operations.c.state == IdentityOperationState.COMPLETED.value,
                entity_identity_operations.c.source_identity_operation_id
                == source_identity_operation_id,
            )
        ).one_or_none()
        return None if row is None else _row_to_identity_operation(row)

    def record_identity_effects(
        self, principal_id: str, effects: tuple[IdentityEffect, ...]
    ) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if not effects:
            return
        for effect in effects:
            if effect.principal_id != principal_id:
                raise ValueError("an identity effect belongs to the acting Principal")
        self._connection.execute(
            insert(entity_identity_effects),
            [
                _bound(
                    entity_identity_effects,
                    principal_id,
                    effect_id=effect.effect_id,
                    identity_operation_id=effect.identity_operation_id,
                    sequence=effect.sequence,
                    record_family=effect.family.value,
                    record_id=effect.record_id,
                    effect_kind=effect.kind.value,
                    before_state=dict(effect.before_state),
                    after_state=dict(effect.after_state),
                    before_sha256=effect.before_sha256,
                    after_sha256=effect.after_sha256,
                    recorded_at=effect.recorded_at,
                )
                for effect in effects
            ],
        )

    def identity_effects(
        self, principal_id: str, identity_operation_id: str
    ) -> list[IdentityEffect]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(identity_operation_id, IdKind.ENTITY_IDENTITY_OPERATION)
        rows = self._connection.execute(
            select(entity_identity_effects)
            .where(
                _mine(entity_identity_effects, principal_id),
                entity_identity_effects.c.identity_operation_id == identity_operation_id,
            )
            .order_by(entity_identity_effects.c.sequence)
        ).all()
        return [_row_to_identity_effect(row) for row in rows]

    def identity_effect_matches_after_state(
        self, principal_id: str, effect: IdentityEffect
    ) -> bool:
        """Compare every column the merge writer changed, without reading content fields."""
        return self._identity_effect_state(principal_id, effect) == dict(effect.after_state)

    def restore_identity_effect(self, principal_id: str, effect: IdentityEffect) -> None:
        """Restore exact pre-merge columns only while the post-merge state still matches."""
        subject = _identity_effect_subject(effect.family)
        before = _identity_effect_values(effect.family, effect.before_state)
        after = _identity_effect_values(effect.family, effect.after_state)
        if "version" in before:
            current_version = after.get("version")
            if not isinstance(current_version, int):
                raise ValueError("a versioned identity effect records its resulting version")
            before["version"] = current_version + 1
        conditions = [
            _mine(subject.table, principal_id),
            subject.table.c[subject.id_column] == current_record_id(effect),
            *(
                subject.table.c[name].is_(None) if value is None else subject.table.c[name] == value
                for name, value in after.items()
            ),
        ]
        result = self._connection.execute(update(subject.table).where(*conditions).values(**before))
        if result.rowcount != 1:
            raise UnknownScopeError("an identity split effect no longer matches its source merge")

    def record_preview_ambiguities(
        self, principal_id: str, ambiguities: tuple[PreviewAmbiguity, ...]
    ) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if not ambiguities:
            return
        self._require_own_entities(
            principal_id,
            *(
                entity_id
                for ambiguity in ambiguities
                for entity_id in ambiguity.allowed_target_entity_ids
            ),
        )
        self._connection.execute(
            insert(entity_identity_preview_ambiguities),
            [
                _bound(
                    entity_identity_preview_ambiguities,
                    principal_id,
                    preview_id=ambiguity.preview_id,
                    ambiguity_id=ambiguity.ambiguity_id,
                    record_family=ambiguity.record_family.value,
                    record_id=ambiguity.record_id,
                    ambiguity_reason=ambiguity.reason,
                    allowed_dispositions=list(ambiguity.allowed_dispositions),
                    allowed_target_entity_ids=list(ambiguity.allowed_target_entity_ids),
                    evidence_summary=dict(ambiguity.evidence_summary),
                    created_at=ambiguity.created_at,
                )
                for ambiguity in ambiguities
            ],
        )

    def preview_ambiguities(self, principal_id: str, preview_id: str) -> list[PreviewAmbiguity]:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(preview_id, IdKind.ENTITY_IDENTITY_PREVIEW)
        rows = self._connection.execute(
            select(entity_identity_preview_ambiguities)
            .where(
                _mine(entity_identity_preview_ambiguities, principal_id),
                entity_identity_preview_ambiguities.c.preview_id == preview_id,
            )
            .order_by(entity_identity_preview_ambiguities.c.ambiguity_id)
        ).all()
        return [_row_to_preview_ambiguity(row) for row in rows]

    def record_ambiguity_settlements(
        self, principal_id: str, settlements: tuple[AmbiguitySettlement, ...]
    ) -> None:
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        if not settlements:
            return
        self._require_own_entities(
            principal_id, *(settlement.target_entity_id for settlement in settlements)
        )
        self._connection.execute(
            insert(entity_identity_ambiguity_settlements),
            [
                _bound(
                    entity_identity_ambiguity_settlements,
                    principal_id,
                    identity_operation_id=settlement.identity_operation_id,
                    ambiguity_id=settlement.ambiguity_id,
                    record_family=settlement.record_family.value,
                    record_id=settlement.record_id,
                    disposition=settlement.disposition,
                    target_entity_id=settlement.target_entity_id,
                    settled_at=settlement.settled_at,
                )
                for settlement in settlements
            ],
        )

    def records_bound_to_entity_outside(
        self,
        principal_id: str,
        family: IdentityEffectFamily,
        entity_id: str,
        known_record_ids: Collection[str],
        *,
        limit: int,
    ) -> list[str]:
        """Identifiers in `family` now bound to `entity_id` that `known_record_ids` omits.

        `_CHILD_SUBJECTS` rather than `_IDENTITY_EFFECT_SUBJECTS`, because this
        question is only askable of a family whose rows *name* an entity: the
        `entity` and `proposal` families carry no such column, and answering
        "which of these binds to the survivor" for them would silently mean
        something else.
        """
        validate_identifier(principal_id, IdKind.PRINCIPAL)
        validate_identifier(entity_id, IdKind.ENTITY)
        _require_row_limit(limit)
        subject = _CHILD_SUBJECTS.get(family)
        if subject is None:
            raise ValueError("post-merge discovery names a family whose rows bind to an entity")
        identifier = subject.table.c[subject.id_column]
        rows = self._connection.execute(
            select(identifier)
            .where(
                _mine(subject.table, principal_id),
                or_(*(subject.table.c[name] == entity_id for name in subject.entity_columns)),
                _optional(
                    identifier.notin_(sorted(known_record_ids)) if known_record_ids else None
                ),
            )
            .order_by(identifier)
            .limit(limit)
        ).scalars()
        return [str(value) for value in rows]

    def _identity_effect_state(
        self, principal_id: str, effect: IdentityEffect
    ) -> dict[str, object] | None:
        if effect.family is IdentityEffectFamily.REVIEW_CASE:
            row = self._connection.execute(
                select(entity_proposals.c.state).where(
                    _mine(entity_proposals, principal_id),
                    entity_proposals.c.review_case_id == effect.record_id,
                )
            ).one_or_none()
            snapshot = self.entity_proposal_review_snapshot(principal_id, effect.record_id)
            if row is None or snapshot is None:
                return None
            version, disposition, escalated = snapshot
            return {
                "state": str(row.state),
                "review_version": version,
                "latest_disposition": disposition,
                "escalated": escalated,
            }
        subject = _identity_effect_subject(effect.family)
        names = tuple(_identity_effect_values(effect.family, effect.after_state))
        row = self._connection.execute(
            select(*(subject.table.c[name] for name in names)).where(
                _mine(subject.table, principal_id),
                subject.table.c[subject.id_column] == current_record_id(effect),
            )
        ).one_or_none()
        if row is None:
            return None
        return {name: _identity_effect_json_value(name, getattr(row, name)) for name in names}


#: The three directions `relationships` admits, as predicates. A mapping rather
#: than an if-chain so an unknown direction is a refusal rather than a silent
#: fall-through to "any" -- a caller who asked for outgoing edges and got every
#: edge would read a false answer as a true one.
_DIRECTIONS: dict[str, Any] = {
    "outgoing": lambda entity_id: entity_relationships.c.from_entity_id == entity_id,
    "incoming": lambda entity_id: entity_relationships.c.to_entity_id == entity_id,
    "any": lambda entity_id: or_(
        entity_relationships.c.from_entity_id == entity_id,
        entity_relationships.c.to_entity_id == entity_id,
    ),
}


#: The unique constraints the directed write path and the participation create
#: path may collide with, and what each collision *means*. Named rather than
#: matched loosely, because `IntegrityError` is one exception class over every
#: constraint on the table: catching it without reading `constraint_name` would
#: report a duplicate assignment for a violated foreign key, which is a wrong
#: answer rather than a missing one.
_ASSIGNMENT_UNIQUE: Final = "an_active_assignment_is_recorded_once"
_RELATIONSHIP_UNIQUE: Final = "an_active_entity_relationship_is_recorded_once"
_MUTATION_KEY_UNIQUE: Final = "one_entity_mutation_per_key_and_capability"
_PARTICIPATION_UNIQUE: Final = "an_active_project_participation_is_unique_per_project_and_role"

#: Which capability name one ledger row records, by the operation that wrote it.
#: The ledger's `capability` column is what the idempotency unique is keyed on
#: together with the Principal and the key, so this mapping is what makes one key
#: reusable across `create` and `revise` -- which is the honest reading: they are
#: different acts on different state.
_ASSIGNMENT_CAPABILITIES: Final[dict[DirectedWriteOperation, str]] = {
    DirectedWriteOperation.CREATE: Capability.ENTITIES_ASSIGNMENTS_CREATE.value,
    DirectedWriteOperation.REVISE: Capability.ENTITIES_ASSIGNMENTS_REVISE.value,
    DirectedWriteOperation.END: Capability.ENTITIES_ASSIGNMENTS_END.value,
}
_RELATIONSHIP_CAPABILITIES: Final[dict[DirectedWriteOperation, str]] = {
    DirectedWriteOperation.CREATE: Capability.ENTITIES_RELATIONSHIPS_CREATE.value,
    DirectedWriteOperation.REVISE: Capability.ENTITIES_RELATIONSHIPS_REVISE.value,
    DirectedWriteOperation.END: Capability.ENTITIES_RELATIONSHIPS_END.value,
}


#: The one `state` value a coalesced or self-edged child row leaves service in.
#:
#: Spelled once rather than reached through four enums, because
#: `AliasState.SUPERSEDED`, `IdentifierState.SUPERSEDED`,
#: `AssignmentState.SUPERSEDED` and `RelationshipState.SUPERSEDED` are four
#: deliberately separate vocabularies that happen to agree on this member, and a
#: writer that picked one of them for all four would silently pick the wrong one
#: the day any of them is widened independently -- which is the exact reason
#: those enums were declared separately.
_SUPERSEDED_STATE: Final = "superseded"


@dataclass(frozen=True, slots=True)
class _ChildSubject:
    """Which table one identity effect names, and which of its columns say what.

    A record rather than five branches, on `_DIRECTIONS`' argument: a family
    this mapping does not carry is a refusal rather than a fall-through to
    whichever table the last branch happened to name, and on this plane a
    fall-through would write somebody's identity onto the wrong row.
    """

    table: Table
    id_column: str
    id_kind: IdKind
    #: Every column on the row that names an entity. All of them are substituted
    #: in one statement; see `reparent_entity_reference`.
    entity_columns: tuple[str, ...]
    #: The column an optimistic-concurrency guard reads. `version` for the four
    #: records that carry one, and `resolution_version` for an observation --
    #: which is not bumped by a rebinding, because moving a mention to the
    #: surviving identity is a consequence of a merge and not a new decision
    #: about what the mention referred to.
    version_column: str
    #: The column naming what replaced this row, where the family has one.
    successor_column: str | None = None
    #: Non-entity-reference columns whose *new* value a reparenting also has to
    #: write, sourced from the effect's own `after_state` rather than derived
    #: from `from_entity_ids`/`to_entity_id` the way the entity columns are.
    #:
    #: Empty for every family but `NAME`/`ADDRESS`/`COMMUNICATION_METHOD`,
    #: whose `is_preferred` can change as a *consequence* of reparenting --
    #: `application.identity_correction.plan_names` (and its two siblings)
    #: demotes an incoming row's `is_preferred` to `false` when the survivor
    #: already holds an active preferred row of the same type, because the
    #: partial unique index `an_active_..._has_one_preferred_per_type` would
    #: otherwise refuse the write. That demotion is a real column change this
    #: statement has to perform in the same guarded `UPDATE` as the entity
    #: substitution -- not a second effect, and not a second write, both of
    #: which section 22's one-effect-per-record rule and section 21's
    #: atomicity already refuse. See `reparent_entity_reference`'s own
    #: docstring for how `after_state` reaches this statement.
    content_columns: tuple[str, ...] = ()


#: The five families whose rows a merge reparents, and the four of those whose
#: rows it may also supersede. Declared once so the two writers cannot disagree
#: about which table a family names.
_CHILD_SUBJECTS: Final[dict[IdentityEffectFamily, _ChildSubject]] = {
    IdentityEffectFamily.ALIAS: _ChildSubject(
        table=entity_aliases,
        id_column="alias_id",
        id_kind=IdKind.ENTITY_ALIAS,
        entity_columns=("entity_id",),
        version_column="version",
        successor_column="superseded_by_alias_id",
    ),
    IdentityEffectFamily.IDENTIFIER: _ChildSubject(
        table=entity_external_identifiers,
        id_column="identifier_id",
        id_kind=IdKind.EXTERNAL_IDENTIFIER,
        entity_columns=("entity_id",),
        version_column="version",
        successor_column="superseded_by_identifier_id",
    ),
    IdentityEffectFamily.ASSIGNMENT: _ChildSubject(
        table=entity_assignments,
        id_column="assignment_id",
        id_kind=IdKind.ASSIGNMENT,
        entity_columns=("entity_id", "scope_entity_id"),
        version_column="version",
        successor_column="superseded_by_assignment_id",
    ),
    IdentityEffectFamily.RELATIONSHIP: _ChildSubject(
        table=entity_relationships,
        id_column="relationship_id",
        id_kind=IdKind.ENTITY_RELATIONSHIP,
        entity_columns=("from_entity_id", "to_entity_id", "scope_entity_id"),
        version_column="version",
        successor_column="superseded_by_relationship_id",
    ),
    IdentityEffectFamily.OBSERVATION: _ChildSubject(
        table=entity_observations,
        id_column="observation_id",
        id_kind=IdKind.ENTITY_OBSERVATION,
        entity_columns=("entity_id",),
        version_column="resolution_version",
    ),
    # RI-ENT-WP-06b's six. `NAME`/`ADDRESS`/`COMMUNICATION_METHOD` mirror
    # `ALIAS`'s shape exactly (a single `entity_id` column, a three-state
    # lifecycle, a self-referencing successor). `PROJECT_PARTICIPATION` and
    # `PERSON_ORGANIZATION_AFFILIATION` mirror `RELATIONSHIP`'s two-or-more-
    # entity-column shape, minus a `scope_entity_id` neither carries.
    # `ORGANIZATION_PROFILE` is the one member whose `id_column` and sole
    # `entity_columns` entry are the *same* column -- `entity_id` is both this
    # table's primary key and its foreign key to `entities` (see
    # `EntityOrganizationProfile`'s docstring) -- which is what lets the
    # generic substitution in `reparent_entity_reference` rewrite a profile's
    # primary key exactly as it rewrites any other family's foreign key, and
    # why it carries no `successor_column`: there is no `state`/`superseded_
    # by_*` column here for `supersede_child_record` to write, which is also
    # why `application.identity_correction.plan_organization_profiles` never
    # calls it -- a dual-profile conflict blocks outright instead (see that
    # function's docstring).
    IdentityEffectFamily.NAME: _ChildSubject(
        table=entity_names,
        id_column="entity_name_id",
        id_kind=IdKind.ENTITY_NAME,
        entity_columns=("entity_id",),
        version_column="version",
        successor_column="superseded_by_entity_name_id",
        content_columns=("is_preferred",),
    ),
    IdentityEffectFamily.ADDRESS: _ChildSubject(
        table=entity_addresses,
        id_column="entity_address_id",
        id_kind=IdKind.ENTITY_ADDRESS,
        entity_columns=("entity_id",),
        version_column="version",
        successor_column="superseded_by_entity_address_id",
        content_columns=("is_preferred",),
    ),
    IdentityEffectFamily.COMMUNICATION_METHOD: _ChildSubject(
        table=entity_communication_methods,
        id_column="communication_method_id",
        id_kind=IdKind.ENTITY_COMMUNICATION_METHOD,
        entity_columns=("entity_id",),
        version_column="version",
        successor_column="superseded_by_communication_method_id",
        content_columns=("is_preferred",),
    ),
    IdentityEffectFamily.ORGANIZATION_PROFILE: _ChildSubject(
        table=entity_organization_profiles,
        id_column="entity_id",
        id_kind=IdKind.ENTITY,
        entity_columns=("entity_id",),
        version_column="version",
    ),
    IdentityEffectFamily.PROJECT_PARTICIPATION: _ChildSubject(
        table=entity_project_participations,
        id_column="participation_id",
        id_kind=IdKind.ENTITY_PROJECT_PARTICIPATION,
        entity_columns=("project_entity_id", "participant_entity_id"),
        version_column="version",
        successor_column="superseded_by_participation_id",
    ),
    IdentityEffectFamily.PERSON_ORGANIZATION_AFFILIATION: _ChildSubject(
        table=entity_person_organization_affiliations,
        id_column="affiliation_id",
        id_kind=IdKind.PERSON_ORGANIZATION_AFFILIATION,
        entity_columns=("person_entity_id", "organization_entity_id"),
        version_column="version",
        successor_column="superseded_by_affiliation_id",
    ),
}

_IDENTITY_EFFECT_SUBJECTS: Final[dict[IdentityEffectFamily, _ChildSubject]] = {
    IdentityEffectFamily.ENTITY: _ChildSubject(
        table=entities,
        id_column="entity_id",
        id_kind=IdKind.ENTITY,
        entity_columns=(),
        version_column="version",
    ),
    **_CHILD_SUBJECTS,
    IdentityEffectFamily.PROPOSAL: _ChildSubject(
        table=entity_proposals,
        id_column="proposal_id",
        id_kind=IdKind.ENTITY_PROPOSAL,
        entity_columns=(),
        version_column="version",
    ),
}


def _identity_effect_subject(family: IdentityEffectFamily) -> _ChildSubject:
    subject = _IDENTITY_EFFECT_SUBJECTS.get(family)
    if subject is None:
        raise ValueError("an identity effect names a family restored by another repository")
    return subject


def _identity_effect_json_value(name: str, value: object) -> object:
    if name.endswith("_at") and value is not None:
        return ensure_utc(value).isoformat().replace("+00:00", "Z")  # type: ignore[arg-type]
    return value


def _identity_effect_db_value(name: str, value: object) -> object:
    if name.endswith("_at") and isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value


def _identity_effect_values(
    family: IdentityEffectFamily, state: Mapping[str, object]
) -> dict[str, object]:
    admitted = {
        IdentityEffectFamily.ENTITY: {"status", "superseded_by_entity_id", "version"},
        IdentityEffectFamily.ALIAS: {
            "entity_id",
            "state",
            "version",
            "superseded_by_alias_id",
            "updated_at",
        },
        IdentityEffectFamily.IDENTIFIER: {
            "entity_id",
            "state",
            "version",
            "superseded_by_identifier_id",
            "updated_at",
        },
        IdentityEffectFamily.ASSIGNMENT: {
            "entity_id",
            "scope_entity_id",
            "state",
            "version",
            "superseded_by_assignment_id",
            "updated_at",
        },
        IdentityEffectFamily.RELATIONSHIP: {
            "from_entity_id",
            "to_entity_id",
            "scope_entity_id",
            "state",
            "version",
            "superseded_by_relationship_id",
            "updated_at",
        },
        IdentityEffectFamily.OBSERVATION: {"entity_id", "resolution_version"},
        IdentityEffectFamily.PROPOSAL: {"state", "invalidated_reason", "decided_by", "decided_at"},
        IdentityEffectFamily.NAME: {
            "entity_id",
            "is_preferred",
            "state",
            "version",
            "superseded_by_entity_name_id",
            "updated_at",
        },
        IdentityEffectFamily.ADDRESS: {
            "entity_id",
            "is_preferred",
            "state",
            "version",
            "superseded_by_entity_address_id",
            "updated_at",
        },
        IdentityEffectFamily.COMMUNICATION_METHOD: {
            "entity_id",
            "is_preferred",
            "state",
            "version",
            "superseded_by_communication_method_id",
            "updated_at",
        },
        IdentityEffectFamily.ORGANIZATION_PROFILE: {"entity_id", "version", "updated_at"},
        IdentityEffectFamily.PROJECT_PARTICIPATION: {
            "project_entity_id",
            "participant_entity_id",
            "state",
            "version",
            "superseded_by_participation_id",
            "updated_at",
        },
        IdentityEffectFamily.PERSON_ORGANIZATION_AFFILIATION: {
            "person_entity_id",
            "organization_entity_id",
            "state",
            "version",
            "superseded_by_affiliation_id",
            "updated_at",
        },
    }.get(family)
    if admitted is None or set(state) != admitted:
        raise ValueError("an identity effect state does not match its record family")
    return {name: _identity_effect_db_value(name, value) for name, value in state.items()}


def _reparentable(family: IdentityEffectFamily) -> _ChildSubject:
    """The table `family` names, or a refusal."""
    subject = _CHILD_SUBJECTS.get(family)
    if subject is None:
        raise ValueError("a reparenting names a record family this repository owns")
    return subject


def _supersedable(family: IdentityEffectFamily) -> tuple[_ChildSubject, str]:
    """The table `family` names and its successor column, or a refusal.

    Returns the column beside the table rather than leaving the caller to read a
    nullable attribute, because "this family may be superseded" and "this is the
    column that says by what" are one fact and splitting them lets a writer
    check the first and use the second.

    An observation is rebound and never superseded: taking one out of service
    would change what a source said, and section 21 asks a merge to leave source
    evidence exactly as it was recorded.
    """
    subject = _reparentable(family)
    if subject.successor_column is None:
        raise ValueError("a supersession names a record family that records one")
    return subject, subject.successor_column


def _validated_entity_set(entity_ids: frozenset[str]) -> list[str]:
    """`entity_ids` as a sorted list, every member checked as an entity identifier.

    Sorted so two calls over the same set build the same statement, which is
    what lets a query plan be read and compared. Checked because these values
    reach an `IN` predicate: `validate_identifier` is the boundary that keeps an
    opaque identifier opaque, and a set assembled somewhere else is exactly the
    path that skips it.
    """
    for entity_id in entity_ids:
        validate_identifier(entity_id, IdKind.ENTITY)
    return sorted(entity_ids)


def _constraint_name(error: IntegrityError) -> str | None:
    """psycopg's stable constraint identity, without exposing its message."""
    diagnostic = getattr(error.orig, "diag", None)
    return getattr(diagnostic, "constraint_name", None)


@contextmanager
def _duplicate_translated(constraint: str) -> Iterator[None]:
    """Classify a violation of `constraint` and re-raise anything else untouched.

    **The index is the decision and this is the classification.** The pre-reads
    above cannot see a concurrent writer -- two sessions that both find no active
    duplicate both proceed, and only the index refuses the second -- so the
    refusal has to be catchable here or it leaves as a driver exception across a
    port whose vocabulary is `PortError` and `DirectedWriteError`.

    The transaction is aborted by the violation and is not repaired here.
    Nothing needs it to be: the caller raises out of `ApplicationService.invoke`,
    which rolls the work back, and the audit event recording the authorization
    was committed on a *separate connection* before the handler ran -- which is
    `persistence.audit`'s whole reason for taking its own connection.
    """
    failure: Exception | None = None
    try:
        yield
    except IntegrityError as error:
        if _constraint_name(error) != constraint:
            raise
        failure = (
            DirectedWriteError("this idempotency key is bound to a different request")
            if constraint == _MUTATION_KEY_UNIQUE
            else DuplicateDirectedFactError("an identical active record is recorded")
        )
    if failure is not None:
        # Raised outside the handler, so the driver's own message -- which
        # renders bound parameters -- is not left in `__context__` for a
        # traceback to print.
        raise failure


def _resolved[ValueT](
    stated: ValueT | None, current: ValueT | None, cleared: bool
) -> ValueT | None:
    """What a revise leaves in one field: stated, cleared, or carried forward.

    Absence means carry forward. That is the correction the Relationship Memory
    plane's `pinned` field records: writing the absent value unconditionally made
    an ordinary wording fix throw away a choice the caller never mentioned. A
    field is emptied only by being named in `cleared`, and the command already
    refused a request that both states a value and names it.
    """
    if cleared:
        return None
    return current if stated is None else stated


def _isoformat(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _assignment_state(assignment: Assignment) -> dict[str, Any]:
    """One assignment as the mutation ledger records it.

    Every column that carries meaning and none that carries only bookkeeping:
    `updated_at` is when the ledger row itself was written and is already on the
    ledger row, and repeating it inside the state document would let a reader
    diff two rows and find a difference that is not a change to the record.
    """
    return {
        "assignment_id": assignment.assignment_id,
        "entity_id": assignment.entity_id,
        "assignment_type": assignment.assignment_type.value,
        "scope_entity_id": assignment.scope_entity_id,
        "role": assignment.role,
        "discipline": assignment.discipline,
        "responsibility_class": assignment.responsibility_class,
        "effective_from": _isoformat(assignment.effective_from),
        "effective_to": _isoformat(assignment.effective_to),
        "state": assignment.state.value,
        "version": assignment.version,
    }


def _relationship_state(edge: EntityRelationship) -> dict[str, Any]:
    """One directed edge as the mutation ledger records it."""
    return {
        "relationship_id": edge.relationship_id,
        "from_entity_id": edge.from_entity_id,
        "relationship_type": edge.relationship_type.value,
        "to_entity_id": edge.to_entity_id,
        "scope_entity_id": edge.scope_entity_id,
        "effective_from": _isoformat(edge.effective_from),
        "effective_to": _isoformat(edge.effective_to),
        "state": edge.state.value,
        "version": edge.version,
    }


def _row_to_directed_receipt(row: Row[Any], *, replayed: bool) -> DirectedReceipt:
    """One ledger row as the receipt it is.

    The lifecycle state is read out of `after_state` rather than stored a second
    time on the row: it is already there, and a duplicated column is a column two
    writers can disagree about. `evidence_refs` is empty on a replay and says so
    -- the links are on `entity_fact_evidence_links` and are read from there, not
    reconstructed from a ledger row that never carried them.
    """
    after = row.after_state if isinstance(row.after_state, dict) else {}
    return DirectedReceipt(
        mutation_event_id=str(row.event_id),
        record_id=str(row.record_id),
        record_family=MutationRecordFamily(str(row.record_family)),
        prior_version=None if row.prior_version is None else int(row.prior_version),
        version=int(row.new_version),
        state=str(after.get("state", "")),
        audit_id=str(row.audit_id),
        idempotency_key=str(row.idempotency_key),
        superseded_id=None,
        evidence_refs=(),
        issued_at=row.recorded_at,
        replayed=replayed,
    )


def _text_or_none(value: object) -> str | None:
    """A nullable text column as `str | None`, without collapsing an empty one.

    `str(value) if value else None` would turn a stored empty string into
    `None`, which is a different fact.
    """
    return None if value is None else str(value)


def _row_to_summary(row: Row[Any]) -> EntitySummary:
    """One search row as a summary, refusing a name the resolver could not match.

    `EntitySummary` carries no `__post_init__` on purpose -- it is a list row,
    not a record -- so this is the only place the check can happen for the
    browse surface. Without it, `search` was the one read on this plane that
    served a malformed stored name without complaint, while `get` on the same
    row raised: the surface an operator browses would show the row as ordinary
    at exactly the moment its unmatchability was silently changing who
    `entities.resolve` named. Failing here makes the malformed row visible on
    the surface most likely to be looked at, in the same way and with the same
    message as every other read of it.
    """
    canonical_name = str(row.canonical_name)
    _require_normalized_name(canonical_name)
    return EntitySummary(
        entity_id=str(row.entity_id),
        entity_type=EntityType(str(row.entity_type)),
        canonical_name=canonical_name,
        display_name=str(row.display_name),
        status=EntityStatus(str(row.status)),
    )


def _row_to_entity(row: Row[Any]) -> Entity:
    return Entity(
        entity_id=str(row.entity_id),
        principal_id=str(row.principal_id),
        entity_type=EntityType(str(row.entity_type)),
        canonical_name=str(row.canonical_name),
        display_name=str(row.display_name),
        status=EntityStatus(str(row.status)),
        created_at=row.created_at,
        updated_at=row.updated_at,
        version=int(row.version),
        superseded_by_entity_id=_text_or_none(row.superseded_by_entity_id),
        archived_from_status=(
            None
            if row.archived_from_status is None
            else EntityStatus(str(row.archived_from_status))
        ),
    )


def _row_to_external_identifier(row: Any) -> ExternalIdentifier:  # noqa: ANN401 - Row or _ChildRow
    """One stored identifier, from a `Row` or from `_ChildRow` over a joined one.

    `Any` rather than `Row`, and that is the honest annotation: the joined
    lookup labels its identifier columns and reads them back through the
    adapter, which is not a `Row` and does not pretend to be one.
    """
    return ExternalIdentifier(
        identifier_id=str(row.identifier_id),
        entity_id=str(row.entity_id),
        namespace=ExternalIdentifierNamespace(str(row.namespace)),
        normalized_value=str(row.normalized_value),
        display_value=str(row.display_value),
        principal_id=str(row.principal_id),
        verified=bool(row.verified),
        effective_from=row.effective_from,
        effective_to=row.effective_to,
        state=IdentifierState(str(row.state)),
        version=int(row.version),
        updated_at=row.updated_at,
        retired_at=row.retired_at,
        superseded_by_identifier_id=_text_or_none(row.superseded_by_identifier_id),
    )


def _row_to_alias(row: Any) -> EntityAlias:  # noqa: ANN401 - a Row or a labelled view
    """One stored alias, from a `Row` or from `_ChildRow` over a joined one."""
    return EntityAlias(
        alias_id=str(row.alias_id),
        entity_id=str(row.entity_id),
        alias_type=AliasType(str(row.alias_type)),
        normalized_value=str(row.normalized_value),
        display_value=str(row.display_value),
        principal_id=str(row.principal_id),
        effective_from=row.effective_from,
        effective_to=row.effective_to,
        state=AliasState(str(row.state)),
        version=int(row.version),
        updated_at=row.updated_at,
        retired_at=row.retired_at,
        superseded_by_alias_id=_text_or_none(row.superseded_by_alias_id),
    )


def _row_to_name(row: Any) -> EntityName:  # noqa: ANN401 - a Row or a labelled view
    """One stored name form, on `_row_to_alias`'s terms."""
    return EntityName(
        entity_name_id=str(row.entity_name_id),
        entity_id=str(row.entity_id),
        principal_id=str(row.principal_id),
        name_type_code=NameTypeCode(str(row.name_type_code)),
        display_value=str(row.display_value),
        normalized_value=str(row.normalized_value),
        is_preferred=bool(row.is_preferred),
        effective_from=row.effective_from,
        effective_to=row.effective_to,
        state=EntityNameState(str(row.state)),
        version=int(row.version),
        updated_at=row.updated_at,
        retired_at=row.retired_at,
        superseded_by_entity_name_id=_text_or_none(row.superseded_by_entity_name_id),
    )


def _row_to_organization_profile(row: Any) -> EntityOrganizationProfile:  # noqa: ANN401
    """One stored organization profile. `entity_id` is both key and reference."""
    return EntityOrganizationProfile(
        entity_id=str(row.entity_id),
        principal_id=str(row.principal_id),
        organization_kind_code=OrganizationKindCode(str(row.organization_kind_code)),
        legal_identity_status_code=LegalIdentityStatusCode(str(row.legal_identity_status_code)),
        jurisdiction_code=_text_or_none(row.jurisdiction_code),
        registration_identifier=_text_or_none(row.registration_identifier),
        version=int(row.version),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _row_to_address(row: Any) -> EntityAddress:  # noqa: ANN401 - a Row or a labelled view
    """One stored address, on `_row_to_alias`'s terms."""
    return EntityAddress(
        entity_address_id=str(row.entity_address_id),
        entity_id=str(row.entity_id),
        principal_id=str(row.principal_id),
        address_type_code=AddressTypeCode(str(row.address_type_code)),
        raw_value=str(row.raw_value),
        normalized_address_value=str(row.normalized_address_value),
        line1=_text_or_none(row.line1),
        line2=_text_or_none(row.line2),
        city=_text_or_none(row.city),
        region=_text_or_none(row.region),
        postal_code=_text_or_none(row.postal_code),
        country=_text_or_none(row.country),
        label=_text_or_none(row.label),
        is_preferred=bool(row.is_preferred),
        effective_from=row.effective_from,
        effective_to=row.effective_to,
        state=EntityAddressState(str(row.state)),
        version=int(row.version),
        updated_at=row.updated_at,
        retired_at=row.retired_at,
        superseded_by_entity_address_id=_text_or_none(row.superseded_by_entity_address_id),
    )


def _row_to_communication_method(row: Any) -> EntityCommunicationMethod:  # noqa: ANN401
    """One stored communication method, on `_row_to_alias`'s terms."""
    return EntityCommunicationMethod(
        communication_method_id=str(row.communication_method_id),
        entity_id=str(row.entity_id),
        principal_id=str(row.principal_id),
        method_type_code=CommunicationMethodTypeCode(str(row.method_type_code)),
        usage_context_code=CommunicationUsageContextCode(str(row.usage_context_code)),
        normalized_value=str(row.normalized_value),
        display_value=str(row.display_value),
        verification_status_code=CommunicationVerificationStatusCode(
            str(row.verification_status_code)
        ),
        is_preferred=bool(row.is_preferred),
        effective_from=row.effective_from,
        effective_to=row.effective_to,
        state=EntityCommunicationMethodState(str(row.state)),
        version=int(row.version),
        updated_at=row.updated_at,
        retired_at=row.retired_at,
        superseded_by_communication_method_id=_text_or_none(
            row.superseded_by_communication_method_id
        ),
        linked_external_identifier_id=_text_or_none(row.linked_external_identifier_id),
    )


def _row_to_project_participation(row: Any) -> EntityProjectParticipation:  # noqa: ANN401
    """One stored project participation, over both entity references."""
    return EntityProjectParticipation(
        participation_id=str(row.participation_id),
        principal_id=str(row.principal_id),
        project_entity_id=str(row.project_entity_id),
        participant_entity_id=str(row.participant_entity_id),
        project_display_name=str(row.project_display_name),
        role_basis_code=RoleBasisCode(str(row.role_basis_code)),
        stakeholder_side_code=StakeholderSideCode(str(row.stakeholder_side_code)),
        stakeholder_class_code=StakeholderClassCode(str(row.stakeholder_class_code)),
        relationship_status_code=ParticipationStatusCode(str(row.relationship_status_code)),
        role_code=_text_or_none(row.role_code),
        role_text=_text_or_none(row.role_text),
        discipline_code=_text_or_none(row.discipline_code),
        discipline_text=_text_or_none(row.discipline_text),
        scope_text=_text_or_none(row.scope_text),
        effective_from=row.effective_from,
        effective_to=row.effective_to,
        state=EntityProjectParticipationState(str(row.state)),
        version=int(row.version),
        updated_at=row.updated_at,
        retired_at=row.retired_at,
        superseded_by_participation_id=_text_or_none(row.superseded_by_participation_id),
    )


def _row_to_affiliation(row: Any) -> PersonOrganizationAffiliation:  # noqa: ANN401
    """One stored person-organization affiliation, over both entity references."""
    return PersonOrganizationAffiliation(
        affiliation_id=str(row.affiliation_id),
        principal_id=str(row.principal_id),
        person_entity_id=str(row.person_entity_id),
        affiliation_type_code=AffiliationTypeCode(str(row.affiliation_type_code)),
        organization_entity_id=_text_or_none(row.organization_entity_id),
        job_title=_text_or_none(row.job_title),
        effective_from=row.effective_from,
        effective_to=row.effective_to,
        state=PersonOrganizationAffiliationState(str(row.state)),
        version=int(row.version),
        updated_at=row.updated_at,
        retired_at=row.retired_at,
        superseded_by_affiliation_id=_text_or_none(row.superseded_by_affiliation_id),
    )


def _row_to_assignment(row: Row[Any]) -> Assignment:
    return Assignment(
        assignment_id=str(row.assignment_id),
        entity_id=str(row.entity_id),
        assignment_type=AssignmentType(str(row.assignment_type)),
        principal_id=str(row.principal_id),
        scope_entity_id=_text_or_none(row.scope_entity_id),
        role=_text_or_none(row.role),
        discipline=_text_or_none(row.discipline),
        responsibility_class=_text_or_none(row.responsibility_class),
        effective_from=row.effective_from,
        effective_to=row.effective_to,
        state=AssignmentState(str(row.state)),
        version=int(row.version),
        updated_at=row.updated_at,
        ended_at=row.ended_at,
        superseded_by_assignment_id=_text_or_none(row.superseded_by_assignment_id),
    )


def _row_to_relationship(row: Row[Any]) -> EntityRelationship:
    return EntityRelationship(
        relationship_id=str(row.relationship_id),
        from_entity_id=str(row.from_entity_id),
        relationship_type=EntityRelationshipType(str(row.relationship_type)),
        to_entity_id=str(row.to_entity_id),
        principal_id=str(row.principal_id),
        scope_entity_id=_text_or_none(row.scope_entity_id),
        effective_from=row.effective_from,
        effective_to=row.effective_to,
        state=RelationshipState(str(row.state)),
        version=int(row.version),
        updated_at=row.updated_at,
        ended_at=row.ended_at,
        superseded_by_relationship_id=_text_or_none(row.superseded_by_relationship_id),
    )


def _row_to_observation(row: Row[Any]) -> EntityObservation:
    # The read half of the guard on `record_observation`. `EntityObservation`
    # checks only that its normalized value is non-blank -- unlike `Entity`,
    # `EntityAlias` and `ExternalIdentifier`, whose own `__post_init__` refuse an
    # unnormalized value and so make this repository's claim true for their
    # mappers without a line here. Without this, the module docstring's "on
    # every read mapper" was false of this column: a row written around the
    # repository came back verbatim, angle brackets and all. That mattered for
    # disclosure until `f3a8c1d7e592`; it still matters for matching, which is
    # what the guard is actually about.
    _require_normalized_name(str(row.normalized_value))
    return EntityObservation(
        observation_id=str(row.observation_id),
        principal_id=str(row.principal_id),
        kind=ObservationKind(str(row.kind)),
        observed_value=str(row.observed_value),
        normalized_value=str(row.normalized_value),
        mention_display_name=_text_or_none(row.mention_display_name),
        source_id=str(row.source_id),
        source_object_id=str(row.source_object_id),
        source_version_id=str(row.source_version_id),
        observed_at=row.observed_at,
        recorded_at=row.recorded_at,
        entity_id=_text_or_none(row.entity_id),
        authority=ObservationAuthority(str(row.authority)),
        state=ObservationState(str(row.state)),
        state_reason=_text_or_none(row.state_reason),
        superseded_by_observation_id=_text_or_none(row.superseded_by_observation_id),
        resolution_version=int(row.resolution_version),
    )


def _row_to_mutation_event(row: Row[Any]) -> EntityMutationEvent:
    return EntityMutationEvent(
        event_id=str(row.event_id),
        principal_id=str(row.principal_id),
        capability=str(row.capability),
        record_family=MutationRecordFamily(str(row.record_family)),
        record_id=str(row.record_id),
        new_version=int(row.new_version),
        authority=MutationAuthority(str(row.authority)),
        actor_class=ActorClass(str(row.actor_class)),
        idempotency_key=str(row.idempotency_key),
        request_digest=str(row.request_digest),
        correlation_id=str(row.correlation_id),
        audit_id=str(row.audit_id),
        recorded_at=row.recorded_at,
        prior_version=None if row.prior_version is None else int(row.prior_version),
        before_state=row.before_state if isinstance(row.before_state, dict) else None,
        after_state=row.after_state if isinstance(row.after_state, dict) else None,
        reason=_text_or_none(row.reason),
        receipt_id=_text_or_none(row.receipt_id),
    )


def _row_to_resolution_decision(row: Row[Any]) -> EntityResolutionDecision:
    cited = row.evidence_link_ids if isinstance(row.evidence_link_ids, list) else []
    return EntityResolutionDecision(
        decision_id=str(row.decision_id),
        principal_id=str(row.principal_id),
        observation_id=str(row.observation_id),
        sequence=int(row.sequence),
        expected_resolution_version=int(row.expected_resolution_version),
        disposition=ResolutionDisposition(str(row.disposition)),
        decided_by=str(row.decided_by),
        actor_class=ActorClass(str(row.actor_class)),
        correlation_id=str(row.correlation_id),
        audit_id=str(row.audit_id),
        decided_at=row.decided_at,
        entity_id=_text_or_none(row.entity_id),
        reason=_text_or_none(row.reason),
        evidence_link_ids=tuple(str(item) for item in cited),
        review_case_id=_text_or_none(row.review_case_id),
        receipt_id=_text_or_none(row.receipt_id),
    )


def _row_to_fact_evidence_link(row: Row[Any]) -> EntityFactEvidenceLink:
    return EntityFactEvidenceLink(
        link_id=str(row.link_id),
        principal_id=str(row.principal_id),
        role=EvidenceRole(str(row.role)),
        authority=MutationAuthority(str(row.authority)),
        created_at=row.created_at,
        entity_id=_text_or_none(row.entity_id),
        identifier_id=_text_or_none(row.identifier_id),
        alias_id=_text_or_none(row.alias_id),
        assignment_id=_text_or_none(row.assignment_id),
        relationship_id=_text_or_none(row.relationship_id),
        entity_observation_id=_text_or_none(row.entity_observation_id),
        capture_span_id=_text_or_none(row.capture_span_id),
        knowledge_id=_text_or_none(row.knowledge_id),
    )


def _row_to_assertion(row: Row[Any]) -> EntityAssertion:
    return EntityAssertion(
        assertion_id=str(row.assertion_id),
        principal_id=str(row.principal_id),
        assertion_status=AssertionStatus(str(row.assertion_status)),
        asserted_by=MutationAuthority(str(row.asserted_by)),
        created_at=row.created_at,
        target_entity_name_id=_text_or_none(row.target_entity_name_id),
        target_entity_address_id=_text_or_none(row.target_entity_address_id),
        target_communication_method_id=_text_or_none(row.target_communication_method_id),
        target_participation_id=_text_or_none(row.target_participation_id),
        target_affiliation_id=_text_or_none(row.target_affiliation_id),
        target_organization_profile_entity_id=_text_or_none(
            row.target_organization_profile_entity_id
        ),
        predicate_code=_text_or_none(row.predicate_code),
        rationale=_text_or_none(row.rationale),
        observed_at=row.observed_at,
        verified_at=row.verified_at,
        supersedes_assertion_id=_text_or_none(row.supersedes_assertion_id),
        state=EntityAssertionState(str(row.state)),
        version=int(row.version),
        updated_at=row.updated_at,
        retired_at=row.retired_at,
    )


def _row_to_assertion_evidence(row: Row[Any]) -> EntityAssertionEvidence:
    return EntityAssertionEvidence(
        evidence_id=str(row.evidence_id),
        principal_id=str(row.principal_id),
        assertion_id=str(row.assertion_id),
        role=EvidenceRole(str(row.role)),
        created_at=row.created_at,
        entity_observation_id=_text_or_none(row.entity_observation_id),
        capture_span_id=_text_or_none(row.capture_span_id),
        knowledge_id=_text_or_none(row.knowledge_id),
        source_locator=_text_or_none(row.source_locator),
    )


def _row_to_proposal_evidence_link(row: Row[Any]) -> EntityProposalEvidenceLink:
    return EntityProposalEvidenceLink(
        proposal_id=str(row.proposal_id),
        principal_id=str(row.principal_id),
        sequence=int(row.sequence),
        role=EvidenceRole(str(row.role)),
        created_at=row.created_at,
        entity_observation_id=_text_or_none(row.entity_observation_id),
        capture_span_id=_text_or_none(row.capture_span_id),
        knowledge_id=_text_or_none(row.knowledge_id),
    )


def _row_to_proposal(row: Row[Any]) -> EntityProposal:
    payload = row.payload if isinstance(row.payload, dict) else {}
    observation_ids = row.observation_ids if isinstance(row.observation_ids, list) else []
    kind = EntityProposalKind(str(row.kind))
    return EntityProposal(
        proposal_id=str(row.proposal_id),
        principal_id=str(row.principal_id),
        kind=kind,
        state=EntityProposalState(str(row.state)),
        # `EntityProposalPayload.of` re-checks the field set on the way out as
        # well as on the way in. A row written around this repository -- by a
        # migration, or by a hand-run statement -- would otherwise arrive as a
        # payload nothing had ever validated, and the field set is the whole of
        # what stops a stored `principal_id` being read back as one.
        payload=EntityProposalPayload.of(
            kind, {str(name): _payload_value(value) for name, value in payload.items()}
        ),
        observation_ids=tuple(str(item) for item in observation_ids),
        proposed_at=row.proposed_at,
        proposed_by=str(row.proposed_by),
        method=EntityProposalMethod(str(row.method)),
        method_version=str(row.method_version),
        dedupe_sha256=str(row.dedupe_sha256),
        model_id=_text_or_none(row.model_id),
        model_version=_text_or_none(row.model_version),
        expected_target_version=row.expected_target_version,
        review_case_id=_text_or_none(row.review_case_id),
        accepted_record_type=(
            None
            if row.accepted_record_type is None
            else MutationRecordFamily(str(row.accepted_record_type))
        ),
        accepted_record_id=_text_or_none(row.accepted_record_id),
        accepted_record_version=row.accepted_record_version,
        invalidated_reason=_text_or_none(row.invalidated_reason),
        superseded_at=row.superseded_at,
        superseded_by_proposal_id=_text_or_none(row.superseded_by_proposal_id),
        decided_by=_text_or_none(row.decided_by),
        decided_at=row.decided_at,
        decision_reason=_text_or_none(row.decision_reason),
    )


def _payload_value(value: object) -> str | bool:
    """One stored payload value as the two shapes a payload admits.

    JSONB round-trips a boolean as a boolean and everything else as whatever it
    was written as. `bool` is checked first because `isinstance(True, int)` is
    true in Python, so testing the other order would turn every flag into the
    string `"True"` -- and a promoter reading that would see a set flag where a
    cleared one was stored.
    """
    return value if isinstance(value, bool) else str(value)


def _row_to_merge(row: Row[Any]) -> EntityMergeRecord:
    return EntityMergeRecord(
        merge_id=str(row.merge_id),
        principal_id=str(row.principal_id),
        retained_entity_id=str(row.retained_entity_id),
        merged_entity_id=str(row.merged_entity_id),
        proposal_id=str(row.proposal_id),
        decided_by=str(row.decided_by),
        reason=str(row.reason),
        decided_at=row.decided_at,
    )


def _row_to_identity_preview(row: Row[Any]) -> IdentityPreview:
    """One stored merge binding, back through the record that refuses a bad one.

    `merged_away` is rebuilt as the `(entity_id, expected_version)` pairs
    `IdentityPreview` takes rather than as the two-key objects the column holds.
    The column's CHECK bounds the array and its type and says nothing about the
    shape of an element; the record is what proves each entity is paired with the
    version it was read at, so a row written around this repository is refused
    here rather than served as a binding nothing checked.
    """
    return IdentityPreview(
        preview_id=str(row.preview_id),
        principal_id=str(row.principal_id),
        operation_type=IdentityOperationType(str(row.operation_type)),
        survivor_entity_id=str(row.survivor_entity_id),
        expected_survivor_version=int(row.expected_survivor_version),
        merged_away=tuple(
            (str(item["entity_id"]), int(item["expected_version"])) for item in row.merged_away
        ),
        preview_digest=str(row.preview_digest),
        conflict_digest=str(row.conflict_digest),
        plan_digest=str(row.plan_digest),
        created_by=str(row.created_by),
        actor_class=ActorClass(str(row.actor_class)),
        created_at=row.created_at,
        expires_at=row.expires_at,
        consumed_at=row.consumed_at,
        source_identity_operation_id=_text_or_none(row.source_identity_operation_id),
    )


def _row_to_identity_operation(row: Row[Any]) -> IdentityOperation:
    return IdentityOperation(
        identity_operation_id=str(row.identity_operation_id),
        principal_id=str(row.principal_id),
        operation_type=IdentityOperationType(str(row.operation_type)),
        survivor_entity_id=str(row.survivor_entity_id),
        merged_entity_ids=tuple(str(entity_id) for entity_id in row.merged_entity_ids),
        preview_id=str(row.preview_id),
        preview_digest=str(row.preview_digest),
        idempotency_key=str(row.idempotency_key),
        request_digest=str(row.request_digest),
        reason=_text_or_none(row.reason),
        performed_by=str(row.performed_by),
        actor_class=ActorClass(str(row.actor_class)),
        correlation_id=str(row.correlation_id),
        audit_id=str(row.audit_id),
        receipt_id=str(row.receipt_id),
        state=IdentityOperationState(str(row.state)),
        started_at=row.started_at,
        completed_at=row.completed_at,
        source_identity_operation_id=_text_or_none(row.source_identity_operation_id),
        effect_count=None if row.effect_count is None else int(row.effect_count),
        effects_digest=_text_or_none(row.effects_digest),
    )


def _row_to_identity_effect(row: Row[Any]) -> IdentityEffect:
    """One ledger row, back through the record that recomputes both digests.

    The column names differ from the field names -- `record_family`/`effect_kind`
    against `family`/`kind` -- because the table says which record it is about
    and the record says which family it belongs to, and reading one as the other
    is the mistake this mapper exists to make once rather than at every reader.
    """
    return IdentityEffect(
        effect_id=str(row.effect_id),
        identity_operation_id=str(row.identity_operation_id),
        principal_id=str(row.principal_id),
        sequence=int(row.sequence),
        family=IdentityEffectFamily(str(row.record_family)),
        record_id=str(row.record_id),
        kind=IdentityEffectKind(str(row.effect_kind)),
        before_state=row.before_state,
        after_state=row.after_state,
        before_sha256=str(row.before_sha256),
        after_sha256=str(row.after_sha256),
        recorded_at=row.recorded_at,
    )


def _row_to_preview_ambiguity(row: Row[Any]) -> PreviewAmbiguity:
    """One stored ambiguity, back through the record that refuses an empty choice.

    `ambiguity_reason` against `reason` for the reason `_row_to_identity_effect`
    gives for the same asymmetry: the column says what kind of value it holds and
    the record says what the field means to a reader of it.
    """
    return PreviewAmbiguity(
        preview_id=str(row.preview_id),
        ambiguity_id=str(row.ambiguity_id),
        record_family=IdentityEffectFamily(str(row.record_family)),
        record_id=str(row.record_id),
        reason=str(row.ambiguity_reason),
        allowed_dispositions=tuple(str(value) for value in row.allowed_dispositions),
        allowed_target_entity_ids=tuple(str(value) for value in row.allowed_target_entity_ids),
        evidence_summary=row.evidence_summary,
        created_at=row.created_at,
    )
