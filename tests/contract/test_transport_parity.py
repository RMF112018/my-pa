"""`SPEC-AC-001`: three transports, one request, one answer.

The criterion asks that HTTP, MCP, and the CLI produce **byte-equivalent
normalised requests** and semantically identical responses and errors over the
one hundred and sixty-six command-backed capabilities. The six other declared
names are held separately as unavailable contracts, so reducing the positive
matrix cannot hide a newly missing implemented command. There are two ways to
prove parity and only one stays true, so this file makes the structural claim
first and the comparative claim second.

**Structural: there is one normalisation, and all three call it.** A comparison
of three snapshots proves that three implementations agreed on the day the
snapshots were taken. What actually holds the property is that there is nothing
to disagree: `RequestMetadata` and the commands are constructed in exactly
one module, `adapters/normalization.py`, and every transport reaches the
application by handing that module a capability name and a document. The rules
below check both halves by parsing — no transport builds a request value of its
own, and each of the three calls `normalize` and then `invoke`. A transport that
grew a second normalisation fails them whether or not its output happens to
match today.

**Comparative: the same request, sent three ways, normalises to the same pair.**
Structure says the three call one function; it does not say they call it with
equal arguments, and a transport that dropped a field or coerced one would still
pass every rule above. So the pairs are recorded — each transport's own
reference to `normalize` is replaced by a recording wrapper, which is the only
way to see what a transport *built* rather than what it returned — and compared
as bytes: `RequestMetadata` through the contract's own canonical encoding, the
command through its fields.

**And the answers, over every fully composed capability and ten refusals.** This
harness composes one hundred and fifty-nine of the one hundred and sixty-six
handlers: the six managed-document names, the
fifty-five `entities.` names and the nine Relationship Memory names are
withheld without their explicit configuration, and this harness sets all of
them — including `MY_PA_RELATIONSHIP_INTELLIGENCE_WRITES_ENABLED`, which is a
second switch over the `entities.` family and withholds its thirty-eight writes on
its own. Each
transport answers from its own deep copy of the world, so all three see the same
starting state rather than the state the previous one left; without that,
`sources.enroll` alone would make the second and third callers idempotent
retries of the first and the comparison would be measuring an ordering.

Two answers are compared after masking the identifiers the *request minted* —
the correlation identifier of every response, the enrollment and operation a
successful enrollment creates. They are masked positionally rather than dropped,
so an answer that reuses one identifier in two places still has to agree about
that, and an identifier the request supplied is compared literally because it is
not minted. What "semantically identical" excludes is exactly this: the same
request made twice over *one* transport differs by the same fields.
"""

from __future__ import annotations

import ast
import json
import re
from base64 import b64encode
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import fields as dataclass_fields
from datetime import UTC, date, datetime
from enum import StrEnum
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tests.communications_reads_samples import (
    COMMUNICATIONS_READ_CAPABILITIES,
    communications_payloads,
)
from tests.communications_status_override_samples import (
    STATUS_OVERRIDE_CAPABILITIES,
    status_override_payloads,
)
from tests.conftest import (
    DEFAULT_LIMITS,
    WHEN,
    FakeProviders,
    FakeUnitOfWork,
    Scene,
    build_service,
    seed_gsqs_b0_workflow,
    staged_capture,
    staged_commitment,
    staged_continuity_project,
    staged_general_report,
    staged_goodnotes_raster,
    staged_goodnotes_work,
    staged_managed_document,
    staged_record,
    staged_review_case,
    staged_search,
    staged_task,
)
from tests.file_publication_samples import FILE_PUBLICATION_CAPABILITIES, publication_payloads
from tests.files_workspace_samples import FILES_WORKSPACE_CAPABILITIES, files_payloads
from tests.meeting_context_samples import (
    MEETING_CONTEXT_CAPABILITIES,
    meeting_context_payloads,
)
from tests.meeting_record_samples import MEETING_RECORD_UNAVAILABLE_ON_EMPTY_WORLD
from tests.notebook_reads_samples import (
    NOTEBOOK_READS_UNAVAILABLE_ON_EMPTY_WORLD,
    notebook_reads_payloads,
)
from tests.prep_samples import (
    PREP_LESSON_NOT_FOUND_ON_EMPTY_WORLD,
    PREP_REVIEW_NOT_FOUND_ON_EMPTY_WORLD,
    PREP_REVIEW_UNMAPPED_ON_EMPTY_WORLD,
    prep_payloads,
    prep_plan_id,
    stage_prep_plan,
)
from tests.project_reports_reads_samples import (
    PROJECT_REPORTS_READ_CAPABILITIES,
    project_reports_payloads,
)
from tests.schedule_p6_samples import (
    SCHEDULE_P6_CAPABILITIES,
    schedule_p6_payloads,
)
from tests.schedule_scenario_samples import SCHEDULE_SCENARIO_CAPABILITIES, scenario_payloads
from tests.semantic_search_samples import (
    ENTITY_LINKS_NOT_FOUND_ON_EMPTY_WORLD,
    PROJECT_DOCUMENTS_NOT_FOUND_ON_EMPTY_WORLD,
    SEMANTIC_SEARCH_UNAVAILABLE_ON_EMPTY_WORLD,
    semantic_search_payloads,
)
from tests.standup_signals_samples import (
    STANDUP_SIGNALS_UNAVAILABLE_ON_EMPTY_WORLD,
    standup_signals_payloads,
)
from tests.transports import CLI_OPTIONS, CLI_SCOPE_OPTIONS, TRANSPORTS, Answer

import my_pa.adapters.cli.app as cli_module
import my_pa.adapters.http.app as http_module
import my_pa.adapters.mcp.server as mcp_module
from my_pa.adapters.normalization import MAX_REQUEST_BYTES, normalize
from my_pa.application.capabilities import build_capability_manifest
from my_pa.application.commands import Command
from my_pa.application.errors import InvalidRequestError, SafeDetail
from my_pa.application.intelligence import begin_cycle, commit_artifact
from my_pa.application.service import _HANDLERS
from my_pa.contracts.ports import KnowledgeRecord, MemoryWriteRequest
from my_pa.contracts.v1.envelope import RequestMetadata
from my_pa.contracts.v1.errors import ErrorCode
from my_pa.domain.capture.proposal import MAX_NORMALIZED_VALUE_CHARACTERS
from my_pa.domain.capture.submission import CaptureKind
from my_pa.domain.common.classification import Classification
from my_pa.domain.common.identifiers import (
    IdKind,
    InvalidIdentifierError,
    make_identifier,
    validate_identifier,
)
from my_pa.domain.context.prepared import ContextPlane
from my_pa.domain.files.vocabulary import MAX_WRITE_TEXT_BYTES
from my_pa.domain.identity.operation import Capability, permitted_purposes
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.intelligence.catalog import (
    CYCLE_MORNING_INTELLIGENCE,
    ArtifactKind,
    ArtifactState,
    FocusAreaId,
    IntelligenceStage,
    ReportTypeOrigin,
)
from my_pa.domain.intelligence.models import ReportTypeDefinition
from my_pa.domain.project_controls.read_models import ConstraintListScope
from my_pa.domain.record_events import RecordEventFamily
from my_pa.domain.relationship.entity import (
    AddressTypeCode,
    AffiliationTypeCode,
    AliasType,
    Assignment,
    AssignmentType,
    CommunicationMethodTypeCode,
    CommunicationUsageContextCode,
    Entity,
    EntityAddress,
    EntityAlias,
    EntityCommunicationMethod,
    EntityName,
    EntityProjectParticipation,
    EntityRelationship,
    EntityRelationshipType,
    EntityStatus,
    EntityType,
    ExternalIdentifier,
    ExternalIdentifierNamespace,
    NameTypeCode,
    ParticipationStatusCode,
    PersonOrganizationAffiliation,
    RoleBasisCode,
    StakeholderClassCode,
    StakeholderSideCode,
    normalize_address,
    normalize_communication_value,
)
from my_pa.domain.relationship.governance import (
    EntityObservation,
    ObservationKind,
)
from my_pa.domain.relationship.memory import (
    DIRECT_USER_AUTHORITY,
    ContextLinkRole,
    ContextLinkTargetType,
    MemoryActorClass,
    MemoryKind,
    MemoryOperation,
    statement_digest,
)
from my_pa.domain.relationship.normalization import normalize_name
from my_pa.domain.situation.continuity import CommitmentDirection
from my_pa.domain.source.enrollment import MAX_ENROLLMENT_ITEMS
from my_pa.domain.source.registry import issue_identifier
from my_pa.domain.task.lifecycle import TaskPriority

PACKAGE = Path(cli_module.__file__).resolve().parents[2]
ADAPTERS = PACKAGE / "adapters"

#: Where each transport keeps its reference to `normalize`. `from ... import
#: normalize` binds the function into the importing module, so replacing the
#: name in `adapters.normalization` would replace nothing a transport calls.
#: `test_every_transport_module_that_normalises_is_recorded` checks this list
#: against the tree, so a fourth transport cannot be forgotten here.
NORMALIZE_SITES = (cli_module, http_module, mcp_module)

TRANSPORT_NAMES = frozenset({"http", "mcp", "cli"})
CORRECTED_VALUE_MARKER = "PRIVATE-CORRECTED-VALUE-MARKER"

#: PC-CM-RUN01-WP07 wired `constraints.create_published`, which was the last
#: declared name Run 01 had not reached, so this set is empty. It stays a set
#: -- and the rules below stay written against it -- because that is the shape
#: a future package needs to declare a name ahead of wiring it, and rebuilding
#: the declaration then is a larger change than adding a member to it.
FUTURE_CAPABILITIES: frozenset[Capability] = frozenset()
IMPLEMENTED_CAPABILITIES = tuple(capability for capability in Capability if capability in _HANDLERS)

#: Two sets of names used to stand here and neither does now.
#: `_UNIMPLEMENTED_CAPABILITIES` held `tasks.bulk_preview` and
#: `tasks.bulk_confirm` while `ApplicationService` answered them `unsupported`
#: unconditionally; WP-FE-03 implemented both, so parity for them is parity for
#: any other name. `_UNCOMPOSED_CAPABILITIES` held the eight
#: `relationship_memory.` names for a different reason: `FakeUnitOfWork` offered
#: no `relationship_memory` repository and `tests/conftest.build_service` left
#: the plane off, so every one of them was refused at the composition floor and
#: parity for the eight meant the same *refusal* over three transports. Both
#: facts have changed — the unit of work carries the plane and `build_service`
#: composes it by default — so that set is gone rather than kept empty, and the
#: payloads below name a memory that is actually staged. Parity for all ten is
#: now what it is for every other name here: the same answer, byte-identically,
#: over HTTP, MCP and the CLI.


def a_permitted_purpose(capability: Capability) -> Purpose:
    return sorted(permitted_purposes(capability))[0]


def a_forbidden_purpose(capability: Capability) -> Purpose:
    """A purpose the domain does not permit, derived from the domain's own rule."""
    permitted = permitted_purposes(capability)
    return next(purpose for purpose in sorted(Purpose) if purpose not in permitted)


def document(
    capability: Capability,
    principal_id: str,
    payload: Mapping[str, Any],
    *,
    purpose: Purpose | None = None,
) -> dict[str, Any]:
    """One request, in the shape every transport carries it."""
    return {
        "request_id": f"req-{capability.value}",
        "purpose": (purpose or a_permitted_purpose(capability)).value,
        "principal_id": principal_id,
        "requested_at": "2026-08-02T12:00:00Z",
        "payload": dict(payload),
    }


#: The address the staged person is recorded at, so `entities.resolve` answers
#: `resolved_exact` rather than `not_found`. Synthetic, in a reserved domain: no
#: live address reaches a test.
ENTITY_EMAIL = "parity.person@example.invalid"

#: One recorded name form on the staged person, so the alias lifecycle
#: capabilities (`WP-RI-A-02`) have something real to retire and supersede.
#: Staged here rather than by each payload table for the reason the pair above
#: is: a table that staged its own would name a different alias every time it
#: was read, and every comparison would be measuring the staging.
ENTITY_NICKNAME = "Parity Pal"


def staged_archived_entity(scene: Scene) -> Entity:
    """One entity already withdrawn, so `entities.restore` has something to restore.

    Its name deliberately carries no `parity` token: `entities.search`'s payload
    below queries that word, and a third match would make this staging visible
    in an answer nobody asked it about -- which is the failure `staged_entities`
    records for its own memoization, one row over.

    **And its type is deliberately neither of `staged_entities`' two.** That
    function memoizes on `{entity_type: entity}`, so a second `PERSON` in the
    world replaces the first in its lookup and every later caller is handed
    *this* row -- which carries no binding and no alias, and made
    `staged_child_records` raise `StopIteration` two files away. A team is the
    one shape that cannot collide with a person or an organization here.
    """
    principal_id = scene.principal.principal_id
    held = next(
        (
            entity
            for entity in scene.world.entities
            if entity.principal_id == principal_id and entity.status is EntityStatus.ARCHIVED
        ),
        None,
    )
    if held is not None:
        return held
    return FakeUnitOfWork(scene.world).entities.create(
        principal_id,
        Entity(
            entity_id=issue_identifier(IdKind.ENTITY),
            principal_id=principal_id,
            entity_type=EntityType.TEAM_OR_GROUP,
            canonical_name="withdrawn subject",
            display_name="Withdrawn Subject",
            status=EntityStatus.ARCHIVED,
            archived_from_status=EntityStatus.ACTIVE,
            created_at=WHEN,
            updated_at=WHEN,
            version=1,
        ),
    )


def staged_child_records(scene: Scene) -> tuple[str, str]:
    """The staged person's active binding and active alias, by identifier.

    Read back out of the world rather than returned from `staged_entities`,
    because the identifiers are minted inside that function and the payload
    tables need them by name. Both are the *active* row, which is what the
    lifecycle writes expect and what their `expected_…_version` of 1 describes.
    """
    person, _ = staged_entities(scene)
    principal_id = scene.principal.principal_id
    identifier = next(
        held.identifier_id
        for held in scene.world.entity_identifiers
        if held.principal_id == principal_id and held.entity_id == person.entity_id
    )
    alias = next(
        held.alias_id
        for held in scene.world.entity_aliases
        if held.principal_id == principal_id and held.entity_id == person.entity_id
    )
    return identifier, alias


def staged_entities(scene: Scene) -> tuple[Entity, Entity]:
    """One person, one organization, and the edge between them.

    Written through the entity repository rather than pushed into `World`
    directly, for the reason `staged_capture` is: the rows are then ones a
    writer can actually reach. One pair per Principal per scene, like
    `staged_task`: a payload table that staged a fresh pair on every call would
    name a different entity each time it was read, and every comparison below
    would be measuring the staging rather than the request.

    Shared with `tests/contract/test_http_transport.py` and
    `tests/security/test_http_negative_evidence.py` rather than repeated in
    each: those files stage their own `KnowledgeRecord` because theirs carries
    their own marker text, and an entity carries none — three copies of one
    staging would only be three things to keep in step.
    """
    principal_id = scene.principal.principal_id
    held = {
        entity.entity_type: entity
        for entity in scene.world.entities
        if entity.principal_id == principal_id
    }
    if EntityType.PERSON in held and EntityType.ORGANIZATION in held:
        return held[EntityType.PERSON], held[EntityType.ORGANIZATION]
    entities = FakeUnitOfWork(scene.world).entities
    person = entities.create(
        principal_id, _entity(principal_id, EntityType.PERSON, "Parity Person")
    )
    organization = entities.create(
        principal_id, _entity(principal_id, EntityType.ORGANIZATION, "Parity Works")
    )
    entities.bind_identifier(
        principal_id,
        person.entity_id,
        ExternalIdentifier(
            identifier_id=issue_identifier(IdKind.EXTERNAL_IDENTIFIER),
            entity_id=person.entity_id,
            namespace=ExternalIdentifierNamespace.EMAIL,
            normalized_value=ENTITY_EMAIL,
            display_value=ENTITY_EMAIL,
            principal_id=principal_id,
            verified=True,
        ),
    )
    entities.record_alias(
        principal_id,
        EntityAlias(
            alias_id=issue_identifier(IdKind.ENTITY_ALIAS),
            entity_id=person.entity_id,
            alias_type=AliasType.NICKNAME,
            normalized_value=ENTITY_NICKNAME.casefold(),
            display_value=ENTITY_NICKNAME,
            principal_id=principal_id,
        ),
    )
    entities.record_relationship(
        principal_id,
        EntityRelationship(
            relationship_id=issue_identifier(IdKind.ENTITY_RELATIONSHIP),
            from_entity_id=person.entity_id,
            relationship_type=EntityRelationshipType.WORKS_FOR,
            to_entity_id=organization.entity_id,
            principal_id=principal_id,
        ),
    )
    return person, organization


def staged_project_entity(scene: Scene) -> Entity:
    """One project-type entity so `entities.participations.create` has a legal project end.

    The MCP create path refuses a non-project `project_entity_id`. Revise and
    end still restage through `staged_participation`, which keeps the
    organization-as-project rows the existing transport tables already hold.
    """
    principal_id = scene.principal.principal_id
    held = next(
        (
            entity
            for entity in scene.world.entities
            if entity.principal_id == principal_id
            and entity.entity_type is EntityType.PROJECT
            and entity.display_name == "Parity Tower"
        ),
        None,
    )
    if held is not None:
        return held
    return FakeUnitOfWork(scene.world).entities.create(
        principal_id, _entity(principal_id, EntityType.PROJECT, "Parity Tower")
    )


def staged_assignment(scene: Scene, role: str) -> str:
    """One assignment the staged person holds on the staged organization.

    Written through the entity repository rather than pushed into `World`, on
    `staged_entities`' terms, and memoized on `role` for `staged_memory`'s: a
    payload table that staged a fresh assignment on every call would name a
    different one each time it was read.

    `role` is the memo key *and* the thing that makes two staged assignments two
    rows. The active semantic unique folds role case- and whitespace-
    insensitively, so two stagings that differed only in nothing would be one
    assignment at the database and the second write would be refused. A caller
    that needs a row to revise and a row to end therefore asks for two roles.
    """
    principal_id = scene.principal.principal_id
    person, organization = staged_entities(scene)
    held = next(
        (
            assignment
            for assignment in scene.world.entity_assignments
            if assignment.principal_id == principal_id and assignment.role == role
        ),
        None,
    )
    if held is not None:
        return held.assignment_id
    assignment = Assignment(
        assignment_id=issue_identifier(IdKind.ASSIGNMENT),
        entity_id=person.entity_id,
        assignment_type=AssignmentType.PROJECT_ASSIGNMENT,
        principal_id=principal_id,
        scope_entity_id=organization.entity_id,
        role=role,
    )
    FakeUnitOfWork(scene.world).entities.record_assignment(principal_id, assignment)
    return assignment.assignment_id


def staged_entity_address(scene: Scene, address_type_code: AddressTypeCode) -> str:
    """One recorded address the staged person carries, of the stated type.

    `staged_entity_name`'s contract over the address family, memoized on the
    type for the same reason: the active unique keys on
    `(entity, type, normalized_address_value)`, so two stagings that differ only
    in the type are two rows and two that differ in neither are one.
    """
    principal_id = scene.principal.principal_id
    person, _ = staged_entities(scene)
    held = next(
        (
            address
            for address in scene.world.entity_addresses
            if address.principal_id == principal_id
            and address.address_type_code is address_type_code
        ),
        None,
    )
    if held is not None:
        return held.entity_address_id
    entity_address_id = issue_identifier(IdKind.ENTITY_ADDRESS)
    raw_value = f"1 Parity {address_type_code.value} Way"
    FakeUnitOfWork(scene.world).entities.record_entity_address(
        principal_id,
        EntityAddress(
            entity_address_id=entity_address_id,
            entity_id=person.entity_id,
            principal_id=principal_id,
            address_type_code=address_type_code,
            raw_value=raw_value,
            normalized_address_value=normalize_address(
                line1=None,
                line2=None,
                city=None,
                region=None,
                postal_code=None,
                country=None,
                raw_value=raw_value,
            ),
        ),
    )
    return entity_address_id


def staged_communication_method(
    scene: Scene, usage_context_code: CommunicationUsageContextCode
) -> str:
    """One recorded contact channel the staged person carries, in the stated context.

    `staged_entity_name`'s contract over the communication family, memoized on
    the usage context rather than the method type: the active unique keys on
    `(entity, type, normalized_value)`, and every staging here is an `EMAIL`, so
    the context is what makes two stagings two rows and one staging one row.
    """
    principal_id = scene.principal.principal_id
    person, _ = staged_entities(scene)
    held = next(
        (
            method
            for method in scene.world.entity_communication_methods
            if method.principal_id == principal_id
            and method.usage_context_code is usage_context_code
        ),
        None,
    )
    if held is not None:
        return held.communication_method_id
    communication_method_id = issue_identifier(IdKind.ENTITY_COMMUNICATION_METHOD)
    display_value = f"parity.{usage_context_code.value}@example.test"
    FakeUnitOfWork(scene.world).entities.record_communication_method(
        principal_id,
        EntityCommunicationMethod(
            communication_method_id=communication_method_id,
            entity_id=person.entity_id,
            principal_id=principal_id,
            method_type_code=CommunicationMethodTypeCode.EMAIL,
            usage_context_code=usage_context_code,
            display_value=display_value,
            normalized_value=normalize_communication_value(
                CommunicationMethodTypeCode.EMAIL, display_value
            ),
        ),
    )
    return communication_method_id


def staged_participation(scene: Scene, role_text: str) -> str:
    """One recorded participation of the staged person on the staged organization.

    `staged_entity_name`'s contract over the participation family, memoized on
    `role_text` for the same reason the address helper memoizes on the type: the
    active unique key is on `(project, participant, role_basis, side)`, so two
    stagings that differ only in the role text would collide, and this helper
    varies the whole tuple by varying the side along with the text.

    The organization stands in for the project. Nothing on this plane restricts
    `project_entity_id` to a `PROJECT` entity -- the domain requires only that
    the two endpoints differ -- so the two staged entities are the two ends.
    """
    principal_id = scene.principal.principal_id
    person, organization = staged_entities(scene)
    held = next(
        (
            row
            for row in scene.world.entity_project_participations
            if row.principal_id == principal_id and row.role_text == role_text
        ),
        None,
    )
    if held is not None:
        return held.participation_id
    participation_id = issue_identifier(IdKind.ENTITY_PROJECT_PARTICIPATION)
    FakeUnitOfWork(scene.world).entities.record_project_participation(
        principal_id,
        EntityProjectParticipation(
            participation_id=participation_id,
            principal_id=principal_id,
            project_entity_id=organization.entity_id,
            participant_entity_id=person.entity_id,
            project_display_name=f"Parity {role_text}",
            role_basis_code=RoleBasisCode.CONTRACTUAL,
            stakeholder_side_code=(
                StakeholderSideCode.CONSULTANT
                if role_text == "consultant"
                else StakeholderSideCode.VENDOR
            ),
            stakeholder_class_code=StakeholderClassCode.CORE,
            relationship_status_code=ParticipationStatusCode.ACTIVE,
            role_text=role_text,
        ),
    )
    return participation_id


def staged_affiliation(scene: Scene, job_title: str) -> str:
    """One recorded affiliation the staged person holds with the staged organization.

    `staged_entity_name`'s contract over the affiliation family, memoized on
    `job_title`. Every staged row carries an `effective_to`, so none of them
    holds the open-ended slot `an_open_ended_affiliation_is_unique_per_person`
    keys on and the payload table's own create can take it.
    """
    principal_id = scene.principal.principal_id
    person, organization = staged_entities(scene)
    held = next(
        (
            row
            for row in scene.world.entity_person_organization_affiliations
            if row.principal_id == principal_id and row.job_title == job_title
        ),
        None,
    )
    if held is not None:
        return held.affiliation_id
    affiliation_id = issue_identifier(IdKind.PERSON_ORGANIZATION_AFFILIATION)
    FakeUnitOfWork(scene.world).entities.record_person_organization_affiliation(
        principal_id,
        PersonOrganizationAffiliation(
            affiliation_id=affiliation_id,
            principal_id=principal_id,
            person_entity_id=person.entity_id,
            affiliation_type_code=AffiliationTypeCode.EMPLOYMENT,
            organization_entity_id=organization.entity_id,
            job_title=job_title,
            effective_from=datetime(2026, 8, 1, 9, tzinfo=UTC),
            effective_to=datetime(2026, 8, 2, 9, tzinfo=UTC),
        ),
    )
    return affiliation_id


def staged_entity_name(scene: Scene, name_type_code: NameTypeCode) -> str:
    """One recorded name the staged person carries, of the stated type.

    Written through the entity repository rather than pushed into `World`, on
    `staged_assignment`'s terms, and memoized on the type for the same reason
    that one is memoized on the role.

    **The type is what makes two staged names two rows.**
    `an_active_entity_name_is_unique_per_entity_and_type` is partial on
    `state = 'active'`, so two stagings of one type would be one name at the
    database and the second write would be refused. A caller that needs a row to
    supersede and a row to retire therefore asks for two types -- and the type
    `entities.names.add` writes has to be a third, or the addition meets the
    unique instead of the handler.
    """
    principal_id = scene.principal.principal_id
    person, _ = staged_entities(scene)
    held = next(
        (
            name
            for name in scene.world.entity_names
            if name.principal_id == principal_id and name.name_type_code is name_type_code
        ),
        None,
    )
    if held is not None:
        return held.entity_name_id
    entity_name_id = issue_identifier(IdKind.ENTITY_NAME)
    FakeUnitOfWork(scene.world).entities.record_entity_name(
        principal_id,
        EntityName(
            entity_name_id=entity_name_id,
            entity_id=person.entity_id,
            principal_id=principal_id,
            name_type_code=name_type_code,
            display_value=f"Parity {name_type_code.value} Name",
            normalized_value=f"parity {name_type_code.value} name",
        ),
    )
    return entity_name_id


def staged_edge(scene: Scene, relationship_type: EntityRelationshipType) -> str:
    """One directed edge from the staged person to the staged organization.

    Memoized on the type, and the type is what makes two staged edges two rows:
    the active semantic unique is `(from, type, to, scope)`, so two stagings of
    the same type would be one edge and the second would be refused.
    `WORKS_FOR` is deliberately not asked for here -- `staged_entities` already
    writes it, and the reads above compare against it.
    """
    principal_id = scene.principal.principal_id
    person, organization = staged_entities(scene)
    held = next(
        (
            edge
            for edge in scene.world.entity_relationships
            if edge.principal_id == principal_id and edge.relationship_type is relationship_type
        ),
        None,
    )
    if held is not None:
        return held.relationship_id
    edge = EntityRelationship(
        relationship_id=issue_identifier(IdKind.ENTITY_RELATIONSHIP),
        from_entity_id=person.entity_id,
        relationship_type=relationship_type,
        to_entity_id=organization.entity_id,
        principal_id=principal_id,
    )
    FakeUnitOfWork(scene.world).entities.record_relationship(principal_id, edge)
    return edge.relationship_id


def _entity(principal_id: str, entity_type: EntityType, display_name: str) -> Entity:
    """One active entity, its canonical name in the form resolution compares."""
    return Entity(
        entity_id=issue_identifier(IdKind.ENTITY),
        principal_id=principal_id,
        entity_type=entity_type,
        canonical_name=display_name.casefold(),
        display_name=display_name,
        status=EntityStatus.ACTIVE,
        created_at=WHEN,
        updated_at=WHEN,
        version=1,
    )


#: What the staged memory says. It carries the token `parity` because
#: `relationship_memory.search` matches whole case-folded tokens and a query
#: that matched nothing would compare three empty pages — an agreement any
#: three transports reach without doing the read.
MEMORY_STATEMENT = "A parity memory about the staged person"


#: The unresolved mention the entity-plane payload tables name. A fixed suffix
#: rather than a minted identifier, for the reason `MEMORY_ID` is fixed: the
#: payload table and the command table are compared to each other, and one that
#: minted a fresh identifier on every call would be comparing two different
#: requests.
MENTION_ID = make_identifier(IdKind.ENTITY_OBSERVATION, "parityparitymention")


def staged_mention(scene: Scene) -> str:
    """One unresolved mention, recorded through the repository that owns it.

    Written through `EntitiesRepository.record_observation` rather than pushed
    into `World`, for the reason `staged_entities` and `staged_memory` are: a
    row no writer could have produced is a row the reads were never asked about.

    Memoized on `MENTION_ID` and left deliberately *unresolved* -- no
    `entity_id` -- because that is what makes it a mention rather than a placed
    observation, and it is what `entities.unresolved_mentions` and
    `entities.unresolved_mentions.resolve` are both about.

    `mention_display_name` is supplied, because the queue publishes that column
    and only that column: a mention staged without one would make the read's
    answer honest and its coverage empty.
    """
    principal_id = scene.principal.principal_id
    entities = FakeUnitOfWork(scene.world).entities
    held = entities.observation(principal_id, MENTION_ID)
    if held is not None:
        return held.observation_id
    entities.record_observation(
        principal_id,
        EntityObservation(
            observation_id=MENTION_ID,
            principal_id=principal_id,
            kind=ObservationKind.MESSAGE_PARTICIPANT,
            observed_value="Parity Person",
            normalized_value=normalize_name("Parity Person"),
            mention_display_name="Parity Person",
            source_id=scene.source.source_id,
            source_object_id=make_identifier(IdKind.SOURCE_OBJECT, "parityparitymention"),
            source_version_id=make_identifier(IdKind.VERSION, "parityparitymention"),
            observed_at=WHEN,
            recorded_at=WHEN,
        ),
    )
    return MENTION_ID


def staged_memory(scene: Scene, key: str = "parity-memory-staging-0001") -> str:
    """One memory about the staged person, and the identifier the plane gave it.

    Admitted through `RelationshipMemoryRepository` rather than pushed into
    `World`, for the reason `staged_entities` goes through `EntitiesRepository`:
    a row no writer could have produced is a row the reads were never asked
    about. One memory per `key` per Principal per scene, memoized the way
    `staged_entities` is and for the same reason — a payload table that admitted
    a fresh memory on every call would name a different one each time it was
    read, and every comparison below would be measuring the staging rather than
    the request.

    `key` is the write's idempotency key and the memo is the submission it binds,
    so a caller that needs *two* memories asks for two keys rather than
    discovering that the second call returned the first memory. This file needs
    one; `tests/security/test_http_negative_evidence.py` drives a revise, an
    archive and a restore in one pass over one scene and needs each to meet a
    memory still at version one.

    It is linked to the staged organization, because `relationship_memory.list`
    below supplies `context_entity_id` and a memory with no context link would
    make that payload's answer an empty page.

    Shared with `tests/security/test_http_negative_evidence.py`, as
    `staged_entities` is: one staging is one thing to keep in step.
    """
    principal_id = scene.principal.principal_id
    held = scene.world.relationship_memory_keys.get((principal_id, key))
    if held is not None:
        return held.memory_id
    person, organization = staged_entities(scene)
    admission = FakeUnitOfWork(scene.world).relationship_memory.admit(
        MemoryWriteRequest(
            operation=MemoryOperation.CREATE,
            memory_id=None,
            memory_version_id=issue_identifier(IdKind.RELATIONSHIP_MEMORY_VERSION),
            expected_version=None,
            principal_id=principal_id,
            subject_entity_id=person.entity_id,
            memory_kind=MemoryKind.PERSONAL_DETAIL,
            statement=MEMORY_STATEMENT,
            statement_sha256=statement_digest(MEMORY_STATEMENT),
            structured_value=None,
            authority=DIRECT_USER_AUTHORITY,
            classification=Classification.PRIVATE_LOCAL,
            created_by_actor=MemoryActorClass.USER,
            context_links=(
                {
                    "target_type": ContextLinkTargetType.ENTITY.value,
                    "target_id": organization.entity_id,
                    "role": ContextLinkRole.APPLIES_IN.value,
                },
            ),
            pinned=False,
            observed_at=None,
            effective_from=None,
            effective_to=None,
            correction_reason=None,
            idempotency_key=key,
            correlation_id=issue_identifier(IdKind.CORRELATION),
            server_received_at=WHEN,
        )
    )
    return admission.receipt.memory_id


def payloads_for(scene: Scene, record: KnowledgeRecord) -> dict[Capability, dict[str, Any]]:
    """A payload per capability that the application can actually answer.

    Optional fields are supplied deliberately rather than left out: a transport
    that dropped `max_bytes`, coerced `metadata_only`, or lost `representation`
    would answer identically to one that did not if the request never carried
    them.
    """
    capture = staged_capture(scene)
    review_case = staged_review_case(scene, capture)
    managed_document = staged_managed_document(scene)
    task = staged_task(scene)
    project = staged_continuity_project(scene)
    update_project = staged_continuity_project(scene, name="a synthetic update project")
    close_project = staged_continuity_project(scene, name="a synthetic close project")
    commitment = staged_commitment(scene)
    bulk_mutations = [
        {
            "kind": "update",
            "task_id": task.task_id,
            "expected_version": task.version,
            "values": {"priority": "p1"},
            "clear_fields": [],
        }
    ]
    preview_metadata, preview_command = normalize(
        Capability.TASKS_BULK_PREVIEW.value,
        document(
            Capability.TASKS_BULK_PREVIEW,
            scene.principal.principal_id,
            {
                "mutations": bulk_mutations,
                "idempotency_key": f"parity-task-bulk-setup-v{task.version:04d}",
            },
        ),
    )
    preview = build_service(scene.world, scene.providers).invoke(
        preview_metadata,
        preview_command,
        principal=scene.principal,
    )
    assert preview.error is None and preview.result is not None
    bulk_operation_id = preview.result["bulk_operation_id"]
    assert isinstance(bulk_operation_id, str)
    work = staged_goodnotes_work(scene)
    raster = staged_goodnotes_raster(scene)
    gsqs_run_id = str(seed_gsqs_b0_workflow()["run_id"])
    at = datetime(2026, 8, 2, 11, tzinfo=UTC)
    cycle_admission = begin_cycle(
        scene.world.intelligence,
        principal_id=scene.principal.principal_id,
        cycle_id=CYCLE_MORNING_INTELLIGENCE,
        business_date=date(2026, 8, 20),
        idempotency_key="parity-cycle-setup",
        at=at,
        automation_platform=None,
        external_orchestration_id=None,
    )
    assert cycle_admission.cycle is not None
    cycle_run_id = cycle_admission.cycle.cycle_run_id
    collector_admission = commit_artifact(
        scene.world.intelligence,
        principal_id=scene.principal.principal_id,
        cycle_run_id=cycle_run_id,
        stage=IntelligenceStage.COLLECTOR,
        artifact_kind=ArtifactKind.COLLECTOR_CANDIDATES,
        focus_area_id=FocusAreaId.COMMUNICATIONS,
        source_lane=None,
        producer_task_id="parity-setup-collector",
        producer_task_name="Parity setup collector",
        automation_platform="abacus_chatllm",
        automation_run_id=None,
        report_date=date(2026, 8, 20),
        title="Parity setup collector",
        body_markdown="synthetic collector",
        artifact_state=ArtifactState.FINAL,
        schema_version="1",
        idempotency_key="parity-setup-collector",
        at=at,
    )
    assert collector_admission.artifact is not None
    report_id = collector_admission.artifact.artifact_id
    person, organization = staged_entities(scene)
    project_entity = staged_project_entity(scene)
    identifier_id, alias_id = staged_child_records(scene)
    archived = staged_archived_entity(scene)
    memory_id = staged_memory(scene)
    # One staged record per directed write. Callers of this table drive the
    # whole of it in one pass over one scene, and a revise takes a record to
    # version two, so a revise and an end naming one row would leave the second
    # meeting a stale expectation. The staged `works_for` edge is left alone --
    # `entities.relationships` reads it.
    revise_assignment = staged_assignment(scene, "Parity Revise Role")
    end_assignment = staged_assignment(scene, "Parity End Role")
    revise_edge = staged_edge(scene, EntityRelationshipType.CONSULTANT_TO)
    end_edge = staged_edge(scene, EntityRelationshipType.REPRESENTS)
    # One staged name per record-family write that needs an existing row, of a
    # type of its own, for `staged_entity_name`'s stated reason. `add` writes a
    # third type that no staged row holds.
    supersede_name = staged_entity_name(scene, NameTypeCode.LEGAL)
    retire_name = staged_entity_name(scene, NameTypeCode.OPERATING)
    revise_address = staged_entity_address(scene, AddressTypeCode.BUSINESS)
    retire_address = staged_entity_address(scene, AddressTypeCode.MAILING)
    revise_channel = staged_communication_method(scene, CommunicationUsageContextCode.CORPORATE)
    retire_channel = staged_communication_method(scene, CommunicationUsageContextCode.OFFICE)
    revise_participation = staged_participation(scene, "consultant")
    end_participation = staged_participation(scene, "supplier")
    revise_affiliation = staged_affiliation(scene, "Parity Principal")
    end_affiliation = staged_affiliation(scene, "Parity Associate")
    return {
        Capability.CAPABILITIES_GET: {},
        Capability.SOURCES_LIST: {"source_id": scene.source.source_id, "page_size": 10},
        Capability.SOURCES_METADATA: {
            "source_id": scene.source.source_id,
            "source_object_id": scene.markdown.source_object_id,
        },
        Capability.SOURCES_FETCH: {
            "source_id": scene.source.source_id,
            "source_object_id": scene.markdown.source_object_id,
            "representation": "normalized_text",
            "max_bytes": 4096,
        },
        Capability.SOURCES_STATUS: {"source_id": scene.source.source_id},
        Capability.SOURCES_ENROLL: {
            "source_id": scene.source.source_id,
            "media_types": ["text/markdown"],
            "idempotency_key": "parity-probe-0001",
            "object_ids": [scene.markdown.source_object_id],
            "depth": 0,
        },
        Capability.KNOWLEDGE_SEARCH: {
            "enrollment_id": scene.enrollment.enrollment_id,
            "query": "quarterly",
            "page_size": 10,
        },
        Capability.KNOWLEDGE_READ: {
            "knowledge_id": record.knowledge_id,
            "enrollment_id": scene.enrollment.enrollment_id,
            "metadata_only": False,
        },
        # The capture plane names no source and no enrollment: a capture is a
        # product-owned record under `ADR-003` and belongs to neither. `capture`
        # is staged before the world is copied per transport, so all three see
        # the same stored chain and a revise is the same revise everywhere.
        Capability.CAPTURE_CREATE: {
            "text": "a synthetic parity note",
            "idempotency_key": "parity-capture-0001",
            "client_created_at": "2026-08-02T11:00:00Z",
            "occurred_at": "2026-08-02T10:00:00Z",
        },
        Capability.CAPTURE_REVISE: {
            "capture_id": capture.capture_id,
            "text": "a synthetic parity note, revised",
            "idempotency_key": "parity-capture-revise-0001",
        },
        Capability.CAPTURE_READ: {
            "capture_id": capture.capture_id,
            "version_id": capture.version_id,
        },
        Capability.CAPTURE_LIST: {"page_size": 10},
        Capability.CAPTURE_SEARCH: {"query": "synthetic", "page_size": 10},
        Capability.CAPTURE_RESTORE: {
            "capture_id": capture.capture_id,
            "expected_lifecycle_revision": 0,
            "idempotency_key": "parity-capture-restore-0001",
            "reason": "Synthetic lifecycle withdrawal",
        },
        Capability.CAPTURE_ARCHIVE: {
            "capture_id": capture.capture_id,
            "expected_lifecycle_revision": 0,
            "idempotency_key": "parity-capture-archive-0001",
            "reason": "Synthetic lifecycle withdrawal",
        },
        # The staged capture, whose derivation has not run in this world, so
        # every transport answers the same `unavailable` reveal rather than
        # the same empty one — which is the parity claim that matters here.
        Capability.KNOWLEDGE_REVEAL: {"subject_id": capture.capture_id},
        Capability.REVIEW_LIST: {"page_size": 10},
        # The continuity reads: the Pulse takes no payload at all, and the two
        # listings take only a bound. Nothing here names a scope, because
        # continuity belongs to no source.
        Capability.CONTINUITY_PULSE: {},
        Capability.CONTINUITY_SITUATIONS: {"page_size": 10},
        Capability.CONTINUITY_PROJECTS: {"page_size": 10},
        Capability.CONTINUITY_PROJECTS_READ: {"project_id": project.project_id},
        Capability.CONTINUITY_PROJECTS_CREATE: {
            "name": "Parity authoring project",
            "idempotency_key": "parity-project-0001",
        },
        Capability.CONTINUITY_PROJECTS_UPDATE: {
            "project_id": update_project.project_id,
            "expected_version": update_project.version,
            "idempotency_key": "parity-project-update-0001",
            "name": "Parity updated project",
        },
        Capability.CONTINUITY_PROJECTS_CLOSE: {
            "project_id": close_project.project_id,
            "expected_version": close_project.version,
            "idempotency_key": "parity-project-close-0001",
        },
        Capability.CONTINUITY_SITUATIONS_CREATE: {
            "title": "Parity authoring situation",
            "idempotency_key": "parity-situation-0001",
        },
        Capability.CONTINUITY_TASKS_CREATE: {
            "title": "Parity authoring task",
            "idempotency_key": "parity-task-0001",
        },
        # The corpus coverage answer has no payload at all: there is no scope to
        # name and no page to bound, because the ranking is the whole answer.
        Capability.KNOWLEDGE_COVERAGE: {},
        Capability.REVIEW_DECIDE: {
            "review_case_id": review_case.review_case_id,
            "expected_review_version": 0,
            "disposition": "reject",
        },
        # The managed-document plane (WP-28). `document` is staged before the
        # world is copied per transport, so all three see the same stored chain
        # and a revise is the same revise everywhere. `content` is base64 on the
        # wire — JSON has no byte string — and no payload here carries a
        # `principal_id`, because the commands have no such field: the partition
        # comes from the authorization and cannot be stated.
        Capability.DOCUMENTS_CREATE: {
            "title": "Synthetic parity document",
            "media_type": "text/markdown",
            "content": b64encode(b"# Synthetic parity document").decode("ascii"),
            "idempotency_key": "parity-document-0001",
        },
        Capability.DOCUMENTS_REVISE: {
            "document_id": managed_document.document_id,
            "expected_version_number": managed_document.version_number,
            "title": "Synthetic parity document, revised",
            "media_type": "text/markdown",
            "content": b64encode(b"# Synthetic parity document, revised").decode("ascii"),
            "idempotency_key": "parity-document-revise-0001",
        },
        Capability.DOCUMENTS_READ: {
            "document_id": managed_document.document_id,
            "version_id": managed_document.version_id,
            "include_bytes": True,
        },
        Capability.DOCUMENTS_LIST: {"limit": 10, "include_archived": True},
        Capability.DOCUMENTS_ARCHIVE: {"document_id": managed_document.document_id},
        Capability.DOCUMENTS_RESTORE: {"document_id": managed_document.document_id},
        # The task-management plane (WP-TM-01..05). `task`/`commitment` are
        # staged before the world is copied per transport, so all three see the
        # same stored rows and a read is the same read everywhere.
        Capability.TASKS_READ: {"task_id": task.task_id},
        Capability.TASKS_LIST: {},
        Capability.TASKS_SEARCH: {"query": "synthetic"},
        Capability.TASKS_HISTORY: {"task_id": task.task_id},
        Capability.TASKS_CREATE: {
            "title": "Parity task-plane task",
            "origin_evidence_ref": "cap_origin0001origin0001",
            "idempotency_key": "parity-task-create-0001",
        },
        Capability.TASKS_UPDATE: {
            "task_id": task.task_id,
            "expected_version": task.version,
            "idempotency_key": "parity-task-update-0001",
            "title": "Parity task-plane task, revised",
        },
        Capability.TASKS_TRANSITION: {
            "task_id": task.task_id,
            "to_state": "in_progress",
            "expected_version": task.version,
            "idempotency_key": "parity-task-transition-0001",
        },
        Capability.TASKS_BULK_PREVIEW: {
            "mutations": bulk_mutations,
            "idempotency_key": "parity-task-bulk-preview-op-0001",
        },
        Capability.TASKS_BULK_CONFIRM: {
            "bulk_operation_id": bulk_operation_id,
            "idempotency_key": "parity-task-bulk-confirm-0001",
            "mutations": bulk_mutations,
        },
        Capability.TASKS_COMMENTS_LIST: {"task_id": task.task_id},
        Capability.TASKS_COMMENTS_CREATE: {
            "task_id": task.task_id,
            "body": "parity task-plane comment",
            "idempotency_key": "parity-task-comment-create-0001",
        },
        Capability.COMMITMENTS_READ: {"commitment_id": commitment.commitment_id},
        Capability.COMMITMENTS_LIST: {},
        Capability.COMMITMENTS_SEARCH: {"query": "synthetic", "page_size": 10},
        Capability.COMMITMENTS_HISTORY: {
            "commitment_id": commitment.commitment_id,
            "page_size": 10,
        },
        Capability.COMMITMENTS_WAITING_ON: {},
        Capability.COMMITMENTS_CREATE: {
            "counterparty_entity_id": commitment.counterparty_entity_id,
            "direction": "owed_by_principal",
            "summary": "Parity commitment-plane commitment",
            "origin_evidence_ref": "cap_origin0001origin0001",
            "idempotency_key": "parity-commitment-create-0001",
        },
        Capability.COMMITMENTS_UPDATE: {
            "commitment_id": commitment.commitment_id,
            "expected_version": commitment.version,
            "summary": "Parity commitment-plane commitment, revised",
            "idempotency_key": "parity-commitment-update-0001",
        },
        Capability.COMMITMENTS_CLOSE: {
            "commitment_id": commitment.commitment_id,
            "expected_version": commitment.version,
            "closure_evidence_ref": "cap_origin0001origin0001",
            "idempotency_key": "parity-commitment-close-0001",
        },
        Capability.CONTEXT_PREPARE: {"query": "quarterly"},
        Capability.CONTEXT_FEEDBACK: {
            "action": "pin",
            "target_id": issue_identifier(IdKind.PROJECT),
            "idempotency_key": "parity-feedback-0001",
        },
        Capability.GOODNOTES_WORK: {
            "run_id": work.run_id,
            "page_version_id": work.page_version_id,
        },
        Capability.GOODNOTES_CONTENT: {
            "run_id": raster.run_id,
            "page_version_id": raster.page_version_id,
            "content_sha256": work.content_sha256,
        },
        Capability.GOODNOTES_PROPOSE: {
            "run_id": work.run_id,
            "page_version_id": work.page_version_id,
            "content_sha256": work.content_sha256,
            "schema_version": "note-unit.v1",
            "analyzer_name": "synthetic",
            "analyzer_version": "1",
            "idempotency_key": "parity-goodnotes-propose-0001",
            "segments": [
                {
                    "kind": "NOTE_UNIT",
                    "geometry": {
                        "x_min": 0.1,
                        "y_min": 0.1,
                        "width": 0.2,
                        "height": 0.2,
                    },
                    "transcription": "synthetic note",
                    "primary_class": "MEETING",
                }
            ],
        },
        Capability.GOODNOTES_PULL: {"batch_size": 1},
        Capability.GOODNOTES_COMPLETE: {"assignment_ids": ["a" * 64]},
        Capability.GOODNOTES_STATUS: {},
        Capability.GOODNOTES_NOTEBOOKS_LIST: {},
        Capability.GOODNOTES_PAGES_LIST: {"notebook_id": "gnnb_" + "a" * 24},
        Capability.GOODNOTES_RUNS_LIST: {},
        Capability.GOODNOTES_READ: {
            "run_id": work.run_id,
            "page_version_id": work.page_version_id,
        },
        Capability.GOODNOTES_SEARCH: {"query": "synthetic"},
        Capability.GOODNOTES_CORRECT: {
            "occurrence_id": "gnocc_" + "b" * 24,
            "transcription": "synthetic correction",
        },
        Capability.GSQS_START: {
            "authorization_id": "synthetic-b0-commissioning",
            "campaign_class": "SYNTHETIC",
            "repetition": 1,
            "idempotency_key": "parity-gsqs-start",
        },
        Capability.GSQS_STATUS: {"run_id": gsqs_run_id},
        Capability.REPORTS_BEGIN_CYCLE: {
            "cycle_id": CYCLE_MORNING_INTELLIGENCE,
            "business_date": "2026-08-20",
            "idempotency_key": "parity-cycle-0001",
        },
        Capability.REPORTS_COMMIT: {
            "cycle_run_id": cycle_run_id,
            "stage": "collector",
            "artifact_kind": "collector_candidates",
            "focus_area_id": "communications",
            "producer_task_id": "parity-collector",
            "producer_task_name": "Parity Collector",
            "automation_platform": "abacus_chatllm",
            "report_date": "2026-08-20",
            "title": "Parity collector",
            "body_markdown": "synthetic collector",
            "artifact_state": "final",
            "schema_version": "1",
            "idempotency_key": "parity-report-commit-0001",
        },
        Capability.REPORTS_RECORD_RUN_STATE: {
            "cycle_run_id": cycle_run_id,
            "stage": "researcher",
            "artifact_kind": "research_context",
            "focus_area_id": "communications",
            "source_lane": "teams",
            "producer_task_id": "parity-researcher",
            "producer_task_name": "Parity Researcher",
            "automation_platform": "abacus_chatllm",
            "report_date": "2026-08-20",
            "state": "failed",
            "idempotency_key": "parity-run-state-0001",
            "failure_code": "source_unavailable",
        },
        Capability.REPORTS_READ: {"report_id": report_id, "include_body": True},
        Capability.REPORTS_LATEST: {
            "cycle_run_id": cycle_run_id,
            "stage": "collector",
            "focus_area_id": "communications",
        },
        Capability.REPORTS_LIST: {"cycle_run_id": cycle_run_id, "page_size": 10},
        Capability.REPORTS_SEARCH: {
            "query": "synthetic",
            "cycle_run_id": cycle_run_id,
            "page_size": 10,
        },
        Capability.REPORTS_RESOLVE_SET: {
            "cycle_run_id": cycle_run_id,
            "set_id": "collectors",
        },
        # Every optional field supplied, so a transport that dropped
        # `display_name` or the `stage` filter would answer differently.
        Capability.REPORTS_TYPES_CREATE: {
            "artifact_kind": "parity_weekly_digest",
            "stage": "reporter",
            "description": "A synthetic weekly digest report type.",
            "display_name": "Parity weekly digest",
        },
        Capability.REPORTS_TYPES_LIST: {"stage": "reporter"},
        Capability.REPORTS_PUBLISH: {
            "title": "Parity standalone report",
            "content": {"format": "markdown", "body": "# Parity\n\nSynthetic body."},
            "idempotency_key": "parity-publish",
            "type": "parity_note",
            "topics": ["parity"],
            "client_intent_id": "parity-1",
        },
        # Reports Modernization WP03: a staged active report, and a staged
        # archived one for `reports.restore` (`staged_general_report`).
        Capability.REPORTS_UPDATE: {
            "report_id": staged_general_report(scene),
            "expected_version": 1,
            "patch": {"title": "Revised"},
            "change_reason": "Synthetic revision.",
            "idempotency_key": "parity-update",
        },
        Capability.REPORTS_HISTORY: {"report_id": staged_general_report(scene)},
        Capability.REPORTS_ARCHIVE: {
            "report_id": staged_general_report(scene, label="archive"),
            "expected_lifecycle_revision": 0,
            "idempotency_key": "parity-archive",
        },
        Capability.REPORTS_DELETE: {
            "report_id": staged_general_report(scene, label="trash"),
            "expected_lifecycle_revision": 0,
            "idempotency_key": "parity-delete",
        },
        Capability.REPORTS_RESTORE: {
            "report_id": staged_general_report(scene, archived=True),
            "expected_lifecycle_revision": 1,
            "idempotency_key": "parity-restore",
        },
        # Reports Modernization WP05b: the operator custody names on a staged report.
        Capability.REPORTS_HOLD_PLACE: {
            "report_id": staged_general_report(scene, label="hold"),
            "expected_hold_revision": 0,
            "reason": "Synthetic hold.",
            "idempotency_key": "parity-hold-place",
        },
        Capability.REPORTS_HOLD_RELEASE: {
            "report_id": staged_general_report(scene, held=True, label="release"),
            "expected_hold_revision": 1,
            "reason": "Synthetic release.",
            "idempotency_key": "parity-hold-release",
        },
        Capability.REPORTS_RETENTION_SET: {
            "expected_policy_revision": 0,
            "reason": "Synthetic retention.",
            "idempotency_key": "parity-retention-set",
            "period": {"count": 5, "unit": "years"},
        },
        Capability.REPORTS_RETENTION_GET: {},
        # Reports Modernization WP06: the bounded chunked transfer (the uploads
        # are uncomposed without a content store and staging; read_chunk answers).
        Capability.REPORTS_TRANSFER_BEGIN: {
            "format": "markdown",
            "encoding": "identity",
            "byte_count": 16,
            "sha256": "0000000000000000000000000000000000000000000000000000000000000000",
            "idempotency_key": "parity-transfer-begin",
        },
        Capability.REPORTS_TRANSFER_APPEND: {
            "session_id": "grxfr_paritysession01",
            "sequence": 0,
            "chunk": "c3ludGhldGlj",
            "chunk_sha256": "b3cc0475bb78a5026098858e9889acf666d31062d513d303314eca31d36e72f2",
        },
        Capability.REPORTS_TRANSFER_FINALIZE: {"session_id": "grxfr_paritysession01"},
        Capability.REPORTS_TRANSFER_ABORT: {"session_id": "grxfr_paritysession01"},
        Capability.REPORTS_TRANSFER_READ_CHUNK: {
            "report_id": staged_general_report(scene),
            "version_number": 1,
        },
        # The relationship-intelligence entity plane (WP-RI-05). `person` and
        # `organization` are staged before the world is copied per transport, so
        # all three read the same rows and a read is the same read everywhere.
        # Every optional field is supplied for the reason this docstring gives:
        # a transport that dropped `entity_type`, `namespace`, `as_of`, or
        # `direction` would answer identically to one that did not if the
        # request never carried them.
        Capability.ENTITIES_SEARCH: {
            "query": "parity",
            "entity_type": "person",
            "page_size": 10,
        },
        Capability.ENTITIES_GET: {"entity_id": person.entity_id},
        # The reference is the address bound to `person`, stated in its own
        # namespace rather than sniffed, so this resolves rather than answering
        # the `not_found` outcome an unknown reference answers with — which is a
        # `200` either way, and the weaker of the two things to compare.
        Capability.ENTITIES_RESOLVE: {
            "reference": ENTITY_EMAIL,
            "namespace": "email",
            "entity_type": "person",
            "scope_entity_id": organization.entity_id,
            "as_of": "2026-08-02T12:00:00Z",
        },
        Capability.ENTITIES_CONTEXT: {"entity_id": person.entity_id},
        Capability.ENTITIES_RELATIONSHIPS: {
            "entity_id": person.entity_id,
            "direction": "any",
        },
        Capability.ENTITIES_GRAPH: {
            "focus_entity_id": person.entity_id,
            "hops": 1,
            "page_size": 10,
        },
        Capability.CANVAS_WORKSPACE_GET: {"focus_entity_id": person.entity_id},
        Capability.CANVAS_WORKSPACE_PUT: {
            "focus_entity_id": person.entity_id,
            "expected_version": 0,
            "positions": {person.entity_id: {"x": 10.0, "y": 20.0}},
        },
        # No arguments: the queue is every unplaced mention in the Principal's
        # own partition, so there is nothing to name.
        Capability.ENTITIES_UNRESOLVED_MENTIONS: {},
        # PC-CM-IMP-WP04's six Constraint Management reads, naming the scene's own
        # seeded Project and Constraint so each answers rather than refuses.
        Capability.CONSTRAINTS_READ: {"constraint_id": scene.constraint_id},
        Capability.CONSTRAINTS_LIST: {"project_id": scene.constraint_project_id},
        Capability.CONSTRAINTS_SEARCH: {
            "project_id": scene.constraint_project_id,
            "query": "synthetic",
        },
        Capability.CONSTRAINTS_HISTORY: {"constraint_id": scene.constraint_id},
        Capability.CONSTRAINTS_OVERVIEW: {"project_id": scene.constraint_project_id},
        Capability.CONSTRAINT_CATEGORIES_LIST: {"project_id": scene.constraint_project_id},
        # PC-CM-RUN01-WP06's three cross-Project reads. They name no Project at
        # all -- the portfolio is the set the authenticated Principal owns,
        # enumerated server-side -- so the list and the overview carry no payload
        # and the search carries only its term. That is the whole point of these
        # three rows: there is no identifier here for a caller to vary.
        Capability.CONSTRAINTS_PORTFOLIO_LIST: {},
        Capability.CONSTRAINTS_PORTFOLIO_SEARCH: {"query": "synthetic"},
        Capability.CONSTRAINTS_PORTFOLIO_OVERVIEW: {},
        # PC-CM-RUN01-WP05. The status read names the configured Project; the
        # configure names the one Project of the scene that nobody has
        # configured, so it creates version 1 rather than colliding with a
        # calendar another row of this matrix is reading.
        Capability.PROJECT_CONTROLS_STATUS: {"project_id": scene.constraint_project_id},
        Capability.PROJECT_CONTROLS_CONFIGURE: {
            "project_id": scene.constraint_unconfigured_project_id,
            "timezone_name": "America/Chicago",
            "idempotency_key": "parity-project-controls-0001",
        },
        Capability.CONSTRAINT_SYNC_STATE: {
            "project_id": scene.constraint_project_id,
            "target_id": make_identifier(IdKind.CONSTRAINT_SYNC_TARGET, "synctarget0000000001"),
        },
        Capability.CONSTRAINT_SYNC_DELTA: {
            "project_id": scene.constraint_project_id,
            "target_id": make_identifier(IdKind.CONSTRAINT_SYNC_TARGET, "synctarget0000000001"),
        },
        Capability.CONSTRAINT_SYNC_CONFLICTS: {
            "project_id": scene.constraint_project_id,
            "target_id": make_identifier(IdKind.CONSTRAINT_SYNC_TARGET, "synctarget0000000001"),
        },
        Capability.CONSTRAINT_SYNC_PREVIEW: {
            "project_id": scene.constraint_project_id,
            "external_identity": "synthetic.xlsx#Constraints",
            "normalization_version": "1",
            "rows": [{"external_row_key": "row-1"}],
            "idempotency_key": "parity-sync-preview-0001",
        },
        Capability.CONSTRAINT_SYNC_APPLY: {
            "project_id": scene.constraint_project_id,
            "target_id": make_identifier(IdKind.CONSTRAINT_SYNC_TARGET, "synctarget0000000001"),
            "run_id": make_identifier(IdKind.CONSTRAINT_SYNC_RUN, "syncrun000000000001"),
            "lease_token": "a" * 64,
            "preview_digest": "b" * 64,
            "idempotency_key": "parity-sync-apply-0001",
        },
        Capability.CONSTRAINT_SYNC_ACKNOWLEDGE: {
            "project_id": scene.constraint_project_id,
            "target_id": make_identifier(IdKind.CONSTRAINT_SYNC_TARGET, "synctarget0000000001"),
            "run_id": make_identifier(IdKind.CONSTRAINT_SYNC_RUN, "syncrun000000000001"),
            "lease_token": "a" * 64,
            "canonical_digest": "c" * 64,
            "item_count": 0,
            "action_counts": {
                "no_op": 0,
                "import_external": 0,
                "export_canonical": 0,
                "merge": 0,
                "conflict": 0,
            },
            "provider_version": "v1",
            "idempotency_key": "parity-sync-ack-0001",
        },
        Capability.CONSTRAINT_SYNC_RESOLVE: {
            "project_id": scene.constraint_project_id,
            "conflict_id": make_identifier(IdKind.CONSTRAINT_SYNC_CONFLICT, "syncconflict00000001"),
            "resolution": "keep_canonical",
            "expected_version": 1,
            "idempotency_key": "parity-sync-resolve-0001",
        },
        Capability.CONSTRAINT_EXTERNAL_REFS_LIST: {"project_id": scene.constraint_project_id},
        Capability.CONSTRAINT_EXTERNAL_REFS_RESOLVE: {
            "project_id": scene.constraint_project_id,
            "external_scope": "sharepoint:site/drive/file",
            "row_keys": ["xl:1.1"],
        },
        Capability.CONSTRAINT_EXTERNAL_REFS_BIND: {
            "project_id": scene.constraint_project_id,
            "external_scope": "sharepoint:site/drive/file",
            "bindings": [
                {
                    "external_row_key": "xl:1.1",
                    "constraint_id": make_identifier(
                        IdKind.PROJECT_CONSTRAINT, "constraint0000000001"
                    ),
                }
            ],
        },
        Capability.CONSTRAINT_EXTERNAL_REFS_UNBIND: {
            "external_ref_id": make_identifier(
                IdKind.CONSTRAINT_EXTERNAL_REF, "extref00000000000001"
            ),
            "expected_version": 1,
        },
        Capability.CONSTRAINT_SIGNALS_LIST: {"project_id": scene.constraint_project_id},
        Capability.CONSTRAINT_SIGNALS_REVIEW: {
            "project_id": scene.constraint_project_id,
            "reviews": [
                {
                    "signal_id": make_identifier(IdKind.CONSTRAINT_SIGNAL, "signal0000000000001"),
                    "decision": "dismiss",
                    "expected_version": 1,
                }
            ],
        },
        # PC-CM-IMP-WP07's twelve Constraint Management mutations, and the
        # atomic create-and-publish PC-CM-RUN01-WP07 added beside them. Each names a
        # seeded record in the state its operation requires -- Publish a Draft,
        # Reopen a closed record, a reorder every Category of the Project exactly
        # once -- so each one *answers* here rather than refusing, which is what
        # makes this a comparison of answers. Every minted identifier and every
        # issued public code in the reply is masked before comparison, so three
        # transports each mutating their own copy of the world still agree.
        Capability.CONSTRAINTS_CREATE: {
            "project_id": scene.constraint_project_id,
            "category_id": scene.constraint_category_id,
            "description": "A drafted Project control.",
            "date_identified": "2026-08-02",
            "due_date": "2026-09-02",
        },
        # PC-CM-RUN01-WP07's atomic create-and-publish names no seeded record
        # at all -- it mints the one it publishes -- so it carries the complete
        # authoring payload Publish's preconditions require, and the identity
        # and the public code it mints are masked like every other one here.
        Capability.CONSTRAINTS_CREATE_PUBLISHED: {
            "project_id": scene.constraint_project_id,
            "category_id": scene.constraint_category_id,
            "description": "A Project control, published as it is raised.",
            "date_identified": "2026-08-02",
            "due_date": "2026-09-02",
            "bic": [{"kind": "principal"}],
            "to_state": "identified",
        },
        Capability.CONSTRAINTS_PUBLISH: {
            "constraint_id": scene.constraint_draft_id,
            "expected_version": 1,
            "to_state": "identified",
        },
        Capability.CONSTRAINTS_UPDATE: {
            "constraint_id": scene.constraint_update_id,
            "expected_version": 1,
            "current_update": "Awaiting the site survey.",
        },
        Capability.CONSTRAINTS_TRANSITION: {
            "constraint_id": scene.constraint_transition_id,
            "to_state": "pending",
            "expected_version": 1,
        },
        Capability.CONSTRAINTS_CLOSE: {
            "constraint_id": scene.constraint_close_id,
            "expected_version": 1,
            "completion_date": "2026-08-03",
            "closure_commentary": "Resolved on site.",
        },
        Capability.CONSTRAINTS_CLOSE_FOLLOW_UP: {
            "constraint_id": scene.constraint_follow_up_id,
            "expected_version": 1,
            "successor_description": "The follow-up control.",
            "completion_date": "2026-08-03",
            "successor_due_date": "2026-09-30",
            "successor_bic": [{"kind": "principal"}],
            "successor_responsible": [{"kind": "principal"}],
        },
        Capability.CONSTRAINTS_VOID: {
            "constraint_id": scene.constraint_void_id,
            "expected_version": 1,
            "void_reason": "Raised in error.",
            "voided_date": "2026-08-03",
        },
        Capability.CONSTRAINTS_REOPEN: {
            "constraint_id": scene.constraint_closed_id,
            "to_state": "identified",
            "expected_version": 1,
            "reason": "The work was not complete.",
        },
        Capability.CONSTRAINT_CATEGORIES_CREATE: {
            "project_id": scene.constraint_project_id,
            "code_segment": "MEP",
            "title": "Mechanical",
            "display_order": 3,
        },
        Capability.CONSTRAINT_CATEGORIES_UPDATE: {
            "category_id": scene.constraint_update_category_id,
            "expected_version": 1,
            "title": "Site Logistics",
        },
        Capability.CONSTRAINT_CATEGORIES_DEACTIVATE: {
            "category_id": scene.constraint_deactivate_category_id,
            "expected_version": 1,
        },
        Capability.CONSTRAINT_CATEGORIES_REORDER: {
            "project_id": scene.constraint_reorder_project_id,
            "ordered_category_ids": [
                scene.constraint_second_ordered_category_id,
                scene.constraint_first_ordered_category_id,
            ],
            "expected_versions": [1, 1],
        },
        # The entity plane's authoring half (`WP-RI-A-02`). Every one of the
        # twelve is executed here rather than refused, which is what makes this
        # a comparison of answers rather than of refusals -- so each names the
        # staged person, its staged binding or its staged alias, and each
        # `expected_…_version` is 1, which is what a staged row holds.
        #
        # Every minted identifier in the answer is masked before comparison, so
        # three transports each writing their own entity, alias or binding into
        # their own copy of the world still agree: what is compared is the shape
        # of the receipt, not which identifier the world happened to issue.
        Capability.ENTITIES_IDENTIFIERS_LIST: {
            "entity_id": person.entity_id,
            "states": ["active"],
            "page_size": 10,
        },
        Capability.ENTITIES_ALIASES_LIST: {
            "entity_id": person.entity_id,
            "states": ["active"],
            "alias_types": ["nickname"],
            "page_size": 10,
        },
        # `RI-ENT-WP-10`'s five record-family reads, over the same staged
        # person. `perspective` is spelled because the command has no default.
        Capability.ENTITIES_PROFILE: {"entity_id": person.entity_id},
        Capability.ENTITIES_NAMES_LIST: {
            "entity_id": person.entity_id,
            "page_size": 10,
        },
        Capability.ENTITIES_ADDRESSES_LIST: {
            "entity_id": person.entity_id,
            "page_size": 10,
        },
        Capability.ENTITIES_COMMUNICATION_LIST: {
            "entity_id": person.entity_id,
            "page_size": 10,
        },
        Capability.ENTITIES_PARTICIPATIONS_LIST: {
            "entity_id": person.entity_id,
            "perspective": "participant",
            "page_size": 10,
        },
        # `RI-ENT-WP-11`'s record-family writes, each meeting a record of its
        # own. Driven in one pass over one scene like the directed writes above,
        # and for the same reason: a supersession takes its predecessor out of
        # the active set, so two writes sharing a staged row would leave the
        # second meeting a row that is no longer there.
        Capability.ENTITIES_NAMES_ADD: {
            "entity_id": person.entity_id,
            "name_type_code": "brand",
            "display_value": "Parity Brand Name",
            "idempotency_key": "parity-entity-names-add-0001",
        },
        Capability.ENTITIES_NAMES_SUPERSEDE: {
            "entity_name_id": supersede_name,
            "expected_version": 1,
            "entity_id": person.entity_id,
            "name_type_code": "legal",
            "display_value": "Parity Legal Name Corrected",
            "idempotency_key": "parity-entity-names-supersede-0001",
        },
        Capability.ENTITIES_NAMES_RETIRE: {
            "entity_name_id": retire_name,
            "expected_version": 1,
            "idempotency_key": "parity-entity-names-retire-0001",
        },
        Capability.ENTITIES_ADDRESSES_ADD: {
            "entity_id": person.entity_id,
            "address_type_code": "headquarters",
            "raw_value": "1 Parity Headquarters Way",
            "idempotency_key": "parity-entity-addresses-add-0001",
        },
        Capability.ENTITIES_ADDRESSES_REVISE: {
            "entity_address_id": revise_address,
            "expected_version": 1,
            "entity_id": person.entity_id,
            "address_type_code": "business",
            "raw_value": "2 Parity Business Way",
            "idempotency_key": "parity-entity-addresses-revise-0001",
        },
        Capability.ENTITIES_ADDRESSES_RETIRE: {
            "entity_address_id": retire_address,
            "expected_version": 1,
            "idempotency_key": "parity-entity-addresses-retire-0001",
        },
        Capability.ENTITIES_COMMUNICATION_ADD: {
            "entity_id": person.entity_id,
            "method_type_code": "email",
            "usage_context_code": "personal",
            "display_value": "parity.personal@example.test",
            "idempotency_key": "parity-entity-communication-add-0001",
        },
        Capability.ENTITIES_COMMUNICATION_REVISE: {
            "communication_method_id": revise_channel,
            "expected_version": 1,
            "entity_id": person.entity_id,
            "method_type_code": "email",
            "usage_context_code": "corporate",
            "display_value": "parity.corrected@example.test",
            "idempotency_key": "parity-entity-communication-revise-0001",
        },
        Capability.ENTITIES_COMMUNICATION_RETIRE: {
            "communication_method_id": retire_channel,
            "expected_version": 1,
            "idempotency_key": "parity-entity-communication-retire-0001",
        },
        Capability.ENTITIES_PARTICIPATIONS_CREATE: {
            "project_entity_id": project_entity.entity_id,
            "participant_entity_id": person.entity_id,
            "project_display_name": "Parity Person on Parity Works",
            "role_basis_code": "source_verified",
            "stakeholder_side_code": "design",
            "stakeholder_class_code": "core",
            "relationship_status_code": "active",
            "idempotency_key": "parity-entity-participations-create-0001",
        },
        Capability.ENTITIES_PARTICIPATIONS_REVISE: {
            "participation_id": revise_participation,
            "expected_version": 1,
            "project_entity_id": organization.entity_id,
            "participant_entity_id": person.entity_id,
            "project_display_name": "Parity Person, corrected",
            "role_basis_code": "contractual",
            "stakeholder_side_code": "consultant",
            "stakeholder_class_code": "core",
            "relationship_status_code": "active",
            "idempotency_key": "parity-entity-participations-revise-0001",
        },
        Capability.ENTITIES_PARTICIPATIONS_END: {
            "participation_id": end_participation,
            "expected_version": 1,
            "idempotency_key": "parity-entity-participations-end-0001",
        },
        Capability.ENTITIES_AFFILIATIONS_CREATE: {
            "person_entity_id": person.entity_id,
            "affiliation_type_code": "employment",
            "idempotency_key": "parity-entity-affiliations-create-0001",
            "organization_entity_id": organization.entity_id,
            "job_title": "Parity Engineer",
        },
        Capability.ENTITIES_AFFILIATIONS_REVISE: {
            "affiliation_id": revise_affiliation,
            "expected_version": 1,
            "person_entity_id": person.entity_id,
            "affiliation_type_code": "employment",
            "organization_entity_id": organization.entity_id,
            "idempotency_key": "parity-entity-affiliations-revise-0001",
            "job_title": "Parity Principal, corrected",
        },
        Capability.ENTITIES_AFFILIATIONS_END: {
            "affiliation_id": end_affiliation,
            "expected_version": 1,
            "idempotency_key": "parity-entity-affiliations-end-0001",
        },
        # A name no staged entity carries, so duplicate resolution admits it.
        # A create naming "Parity Person" would be refused as ambiguous, which
        # is the plane behaving correctly and this table measuring the wrong
        # thing.
        Capability.ENTITIES_CREATE: {
            "entity_type": "person",
            "display_name": "Parity Newcomer",
            "aliases": [{"alias_type": "nickname", "display_value": "Newk"}],
            "identifiers": [
                {"namespace": "email", "display_value": "parity.newcomer@example.invalid"}
            ],
            "reason": "A synthetic creation.",
            "idempotency_key": "parity-entity-create-0001",
        },
        Capability.ENTITIES_UPDATE: {
            "entity_id": person.entity_id,
            "expected_version": 1,
            "display_name": "Parity Person",
            "status": "inactive",
            "reason": "A synthetic correction.",
            "idempotency_key": "parity-entity-update-0001",
        },
        Capability.ENTITIES_ARCHIVE: {
            "entity_id": person.entity_id,
            "expected_version": 1,
            "reason": "A synthetic withdrawal.",
            "idempotency_key": "parity-entity-archive-0001",
        },
        # Restore names the *organization*, which this table archives nowhere --
        # so it would be refused. It names the person after an archive instead,
        # which is why `restore_subject` is staged archived by
        # `staged_archived_entity` below.
        Capability.ENTITIES_RESTORE: {
            "entity_id": archived.entity_id,
            "expected_version": archived.version,
            "reason": "A synthetic restoration.",
            "idempotency_key": "parity-entity-restore-0001",
        },
        Capability.ENTITIES_IDENTIFIERS_BIND: {
            "entity_id": person.entity_id,
            "expected_version": 1,
            "namespace": "teams_user_id",
            "display_value": "parity-teams-user",
            "effective_from": "2026-08-02T12:00:00Z",
            "reason": "A synthetic binding.",
            "idempotency_key": "parity-entity-bind-0001",
        },
        Capability.ENTITIES_IDENTIFIERS_RETIRE: {
            "entity_id": person.entity_id,
            "expected_version": 1,
            "identifier_id": identifier_id,
            "expected_identifier_version": 1,
            "reason": "A synthetic retirement.",
            "idempotency_key": "parity-entity-retire-identifier-0001",
        },
        Capability.ENTITIES_IDENTIFIERS_SUPERSEDE: {
            "entity_id": person.entity_id,
            "expected_version": 1,
            "identifier_id": identifier_id,
            "expected_identifier_version": 1,
            "namespace": "email",
            "display_value": "parity.person.new@example.invalid",
            "reason": "A synthetic replacement.",
            "idempotency_key": "parity-entity-supersede-identifier-0001",
        },
        Capability.ENTITIES_ALIASES_ADD: {
            "entity_id": person.entity_id,
            "expected_version": 1,
            "alias_type": "initials",
            "display_value": "PP",
            "reason": "A synthetic addition.",
            "idempotency_key": "parity-entity-add-alias-0001",
        },
        Capability.ENTITIES_ALIASES_RETIRE: {
            "entity_id": person.entity_id,
            "expected_version": 1,
            "alias_id": alias_id,
            "expected_alias_version": 1,
            "reason": "A synthetic retirement.",
            "idempotency_key": "parity-entity-retire-alias-0001",
        },
        Capability.ENTITIES_ALIASES_SUPERSEDE: {
            "entity_id": person.entity_id,
            "expected_version": 1,
            "alias_id": alias_id,
            "expected_alias_version": 1,
            "alias_type": "nickname",
            "display_value": "Parity Buddy",
            "reason": "A synthetic correction.",
            "idempotency_key": "parity-entity-supersede-alias-0001",
        },
        # The directed-relationship family (WP-RI-A-03). The payloads carry no
        # marker for the reason the six reads above carry none: every field on
        # them is an opaque identifier, a closed vocabulary member or a version,
        # and the freest text a caller may send here -- a `role`, or the `reason`
        # an `end` carries -- is a descriptor of the *record*, not a statement
        # about the person.
        #
        # **Each of the six writes meets a record of its own.** They are driven
        # in one pass over one scene, and a revise takes the version to two, so
        # a revise and an end sharing a staged row would leave the second
        # meeting a stale expectation and answering `conflict` -- a refusal the
        # sweeps here would read as the plane declining to act.
        Capability.ENTITIES_ASSIGNMENTS_LIST: {"entity_id": person.entity_id},
        Capability.ENTITIES_ASSIGNMENTS_CREATE: {
            "entity_id": person.entity_id,
            "expected_entity_version": 1,
            "assignment_type": "team_membership",
            "idempotency_key": "parity-assignment-create-0001",
        },
        Capability.ENTITIES_ASSIGNMENTS_REVISE: {
            "assignment_id": revise_assignment,
            "expected_version": 1,
            "role": "Synthetic Revised Role",
            "idempotency_key": "parity-assignment-revise-0001",
        },
        Capability.ENTITIES_ASSIGNMENTS_END: {
            "assignment_id": end_assignment,
            "expected_version": 1,
            "reason": "A synthetic withdrawal.",
            "end_now": True,
            "idempotency_key": "parity-assignment-end-0001",
        },
        Capability.ENTITIES_RELATIONSHIPS_CREATE: {
            "from_entity_id": person.entity_id,
            "expected_from_version": 1,
            "relationship_type": "member_of",
            "to_entity_id": organization.entity_id,
            "expected_to_version": 1,
            "idempotency_key": "parity-relationship-create-0001",
        },
        Capability.ENTITIES_RELATIONSHIPS_REVISE: {
            "relationship_id": revise_edge,
            "expected_version": 1,
            "idempotency_key": "parity-relationship-revise-0001",
        },
        Capability.ENTITIES_RELATIONSHIPS_END: {
            "relationship_id": end_edge,
            "expected_version": 1,
            "reason": "A synthetic withdrawal.",
            "end_now": True,
            "idempotency_key": "parity-relationship-end-0001",
        },
        # The observation log, unfiltered: the same table the queue reads,
        # answering about everything rather than only what nothing has placed.
        Capability.ENTITIES_OBSERVATIONS_LIST: {},
        # `entities.observe` names a **product-owned capture** rather than a
        # source object version, and that is the deliberate choice: the
        # source-backed authority requires a source object this product has
        # actually read, and staging one here would be staging a refusal this
        # payload is not about. `user_authored_statement` is the authority a
        # capture origin admits, and `user_statement` is the kind it requires.
        Capability.ENTITIES_OBSERVE: {
            "kind": "user_statement",
            "authority": "user_authored_statement",
            "observed_value": "Parity Person",
            "mention_display_name": "Parity Person",
            "capture_id": "cap_parityobserve01",
            "capture_version_id": "capver_parityobserve01",
            "observed_at": "2026-08-02T10:00:00Z",
            "idempotency_key": "parity-entities-observe-0001",
        },
        # `defer` rather than a disposition that binds an identity: this table
        # is about the request reaching the capability, and a binding would make
        # the answer depend on what the resolver found rather than on the
        # transport. The mention is the staged one, at the version it was
        # written with.
        Capability.ENTITIES_UNRESOLVED_MENTIONS_RESOLVE: {
            "observation_id": staged_mention(scene),
            "expected_resolution_version": 0,
            "disposition": "defer",
            "reason": "there is not enough identity evidence yet",
            "idempotency_key": "parity-entities-resolve-0001",
        },
        # The Relationship Memory plane (WP-RM-01). A memory names an Entity and
        # never a source, so `person`/`organization` are the only staged rows
        # these payloads reach for; the memory itself is `staged_memory`'s, so
        # the seven reads and mutations below name something the plane actually
        # holds rather than a derived identifier every transport would refuse
        # identically.
        #
        # Every optional field is supplied for the reason this docstring gives,
        # and here it is not decoration: `kind`, `kinds` and `lifecycle` are
        # closed vocabularies `normalization._memory_vocabulary` coerces from
        # strings, and `observed_at`/`as_of` are RFC 3339 strings
        # `_memory_moments` coerces to datetimes. A transport that dropped one,
        # or that handed the coercion a value of another shape, would normalise
        # to a different pair — and a table that never sent them would compare
        # three transports on a conversion none of them had performed.
        Capability.RELATIONSHIP_MEMORY_CREATE: {
            "entity_id": person.entity_id,
            "statement": "Parity memory-plane statement",
            "idempotency_key": "parity-memory-create-0001",
            "kind": "personal_detail",
            "pinned": True,
            "observed_at": "2026-08-02T10:00:00Z",
        },
        # `WP-RI-B-05`'s two producer paths and `WP-RI-B-06`'s two identity
        # halves. The staged mention is the evidence a produced candidate rests
        # on, so the citation resolves inside this Principal's partition rather
        # than being a well-formed identifier naming nothing.
        Capability.RELATIONSHIP_MEMORY_PROPOSE: {
            "entity_id": person.entity_id,
            "expected_entity_version": person.version,
            "statement": "Parity produced candidate",
            "evidence": [{"role": "direct", "entity_observation_id": MENTION_ID}],
            "kind": "personal_detail",
        },
        Capability.ENTITIES_PROPOSALS_CREATE: {
            "kind": "record_alias",
            "payload": {
                "entity_id": person.entity_id,
                "alias_type": "initials",
                "display_value": "PP",
            },
            "evidence": [{"role": "direct", "entity_observation_id": MENTION_ID}],
        },
        Capability.ENTITIES_MERGE_PREVIEW: {
            "survivor_entity_id": person.entity_id,
            "expected_survivor_version": person.version,
            "merged_away": [
                {"entity_id": organization.entity_id, "expected_version": organization.version}
            ],
            "reason": "A synthetic identity correction.",
        },
        Capability.ENTITIES_MERGE: {
            "preview_id": "eipv_parity0001parity0001",
            "preview_digest": "0" * 64,
            "reason": "A synthetic identity correction.",
        },
        Capability.ENTITIES_IDENTITY_HISTORY: {
            "entity_id": person.entity_id,
            "page_size": 10,
        },
        Capability.ENTITIES_SPLIT_PREVIEW: {
            "source_identity_operation_id": make_identifier(
                IdKind.ENTITY_IDENTITY_OPERATION, "paritysplitsource"
            ),
            "reason": "A synthetic identity correction reversal.",
        },
        Capability.ENTITIES_SPLIT: {
            "preview_id": "eipv_parity0002parity0002",
            "preview_digest": "1" * 64,
            "reason": "A synthetic identity correction reversal.",
        },
        Capability.RELATIONSHIP_MEMORY_GET: {
            "memory_id": memory_id,
            "include_statement": True,
        },
        Capability.RELATIONSHIP_MEMORY_LIST: {
            "entity_id": person.entity_id,
            "kinds": ["personal_detail"],
            "lifecycle": "active",
            "context_entity_id": organization.entity_id,
            "as_of": "2026-08-02T12:00:00Z",
            "include_statement": True,
            "page_size": 10,
        },
        Capability.RELATIONSHIP_MEMORY_SEARCH: {
            "query": "parity",
            "entity_id": person.entity_id,
            "kinds": ["personal_detail"],
            "page_size": 10,
        },
        Capability.RELATIONSHIP_MEMORY_HISTORY: {
            "memory_id": memory_id,
            "page_size": 10,
        },
        Capability.RELATIONSHIP_MEMORY_REVISE: {
            "memory_id": memory_id,
            "expected_version": 1,
            "statement": "Parity memory-plane statement, revised",
            "idempotency_key": "parity-memory-revise-0001",
            "kind": "personal_detail",
            "correction_reason": "the parity table revised it",
        },
        Capability.RELATIONSHIP_MEMORY_ARCHIVE: {
            "memory_id": memory_id,
            "expected_version": 1,
            "idempotency_key": "parity-memory-archive-0001",
        },
        Capability.RELATIONSHIP_MEMORY_RESTORE: {
            "memory_id": memory_id,
            "expected_version": 1,
            "idempotency_key": "parity-memory-restore-0001",
        },
        # WP-MTG-04: the six Meeting names, over the scene's staged series-bound
        # Meeting (plan D-31).
        Capability.MEETINGS_CREATE: {
            "title": "A parity meeting",
            "start_at": "2026-08-03T09:00:00Z",
            "timezone_name": "UTC",
            "idempotency_key": "parity-meetings-create-0001",
        },
        Capability.MEETINGS_READ: {"meeting_id": scene.meeting_id},
        Capability.MEETINGS_LIST: {"page_size": 10},
        Capability.MEETINGS_SEARCH: {"query": "synthetic", "page_size": 10},
        Capability.MEETINGS_UPDATE: {
            "meeting_id": scene.meeting_id,
            "expected_version": 1,
            "idempotency_key": "parity-meetings-update-0001",
            "title": "A parity meeting, retitled",
        },
        Capability.MEETINGS_SERIES_UPDATE: {
            "meeting_series_id": scene.meeting_series_id,
            "expected_version": 1,
            "idempotency_key": "parity-meetings-series-update-0001",
            "title": "A parity meeting series, retitled",
        },
        # WP2-W3: a single-meeting provider bind of the staged Meeting.
        Capability.MEETINGS_PROVIDER_BIND: {
            "action": "bind",
            "meeting_id": scene.meeting_id,
            "expected_version": 1,
            "idempotency_key": "parity-meetings-provider-bind-0001",
            "calendar_ref": "cal-synthetic",
            "ical_uid": "uid-parity@example.invalid",
        },
        # WP3b-S4: the review page, and one mark of the staged Meeting.
        Capability.MEETINGS_PROVIDER_REVIEW: {"page_size": 10},
        Capability.MEETINGS_PROVIDER_RECONCILE: {
            "items": [{"action": "no_provider_event", "meeting_id": scene.meeting_id}],
            "idempotency_key": "parity-meetings-provider-reconcile-0001",
        },
        Capability.RECORD_EVENTS_LIST: {"page_size": 10},
        Capability.KNOWLEDGE_ASSERTIONS_READ: {"assertion_id": "kasr_parityknowledge0001"},
        Capability.KNOWLEDGE_ASSERTIONS_LIST: {"page_size": 10, "lifecycle": "active"},
        Capability.KNOWLEDGE_ASSERTIONS_SEARCH: {"query": "synthetic", "page_size": 5},
        Capability.KNOWLEDGE_ASSERTIONS_HISTORY: {"assertion_id": "kasr_parityknowledge0001"},
        Capability.KNOWLEDGE_ASSERTIONS_REVEAL: {"assertion_id": "kasr_parityknowledge0001"},
        Capability.KNOWLEDGE_ASSERTIONS_CREATE: {
            "subject_kind": "principal",
            "subject_id": scene.principal.principal_id,
            "predicate_code": "policy.requirement",
            "value": "A parity knowledge value",
            "effective_from": "2026-10-01T00:00:00+00:00",
            "idempotency_key": "parity-knowledge-create",
        },
        Capability.KNOWLEDGE_ASSERTIONS_SUBMIT: {
            "source_profile_id": "kdsp_parityknowledge0001",
            "external_run_id": "parity-run",
            "external_candidate_id": "parity-candidate",
            "subject_kind": "principal",
            "subject_id": scene.principal.principal_id,
            "predicate_code": "policy.requirement",
            "value": "A parity observed value",
            "effective_from": "2026-10-01T00:00:00+00:00",
            "evidence": [
                {
                    "identity_kind": "external_object",
                    "external_object_id": "parity-object",
                    "content_hash": "c" * 64,
                    "role": "direct",
                }
            ],
            "trigger_event_ids": ["rcev_parityknowledge0001"],
        },
        Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT: {
            "source_profile_id": "kdsp_parityknowledge0001",
            "expected_version": 0,
            "external_run_id": "parity-run",
            "submitted_candidate_count": 1,
            "checkpoint_kind": "synthetic",
            "private_envelope": "parity-opaque-state",
            "idempotency_key": "parity-knowledge-checkpoint",
        },
        Capability.RECORD_EVENTS_PROVENANCE: {"event_id": "rcev_parityknowledge0001"},
        # Record lineage S1, the Issue plane.
        Capability.ISSUES_CREATE: {
            "title": "A parity issue",
            "idempotency_key": "parity-issues-create-0001",
        },
        Capability.ISSUES_READ: {"issue_id": "sit_parityissue0001"},
        Capability.ISSUES_LIST: {},
        Capability.ISSUES_UPDATE: {
            "issue_id": "sit_parityissue0001",
            "expected_version": 1,
            "idempotency_key": "parity-issues-update-0001",
            "title": "A parity issue, retitled",
        },
        Capability.ISSUES_PROJECT_LINKS_ADD: {
            "issue_id": "sit_parityissue0001",
            "project_id": "prj_parityproject0001",
            "expected_membership_revision": 0,
            "idempotency_key": "parity-issues-project-links-add-0001",
        },
        Capability.ISSUES_PROJECT_LINKS_END: {
            "issue_id": "sit_parityissue0001",
            "project_id": "prj_parityproject0001",
            "expected_membership_revision": 1,
            "idempotency_key": "parity-issues-project-links-end-0001",
            "reason": "the parity issue left the project",
        },
        # Record lineage S1, memberships, associations, the reverse read and note history.
        Capability.ISSUES_MEMBERSHIPS_ADD: {
            "issue_id": "sit_parityissue0001",
            "member": {"family": "task", "record_id": "tsk_paritytask00001"},
            "role": "work",
            "idempotency_key": "parity-issues-memberships-add-0001",
        },
        Capability.ISSUES_MEMBERSHIPS_END: {
            "link_id": "irl_paritylink00001",
            "expected_revision": 1,
            "idempotency_key": "parity-issues-memberships-end-0001",
            "reason": "the parity task left the issue",
        },
        Capability.RECORDS_ASSOCIATIONS_ASSERT: {
            "from_record": {"family": "commitment", "record_id": "cmt_paritycommitment01"},
            "to_record": {"family": "meeting_note_version", "record_id": "mnote_paritynote00001"},
            "relation_type": "originated_from",
            "idempotency_key": "parity-records-associations-assert-0001",
            "evidence_anchors": [
                {
                    "family": "meeting_note_version",
                    "root_id": "mtg_paritymeeting0001",
                    "version_kind": "immutable_version",
                    "version_id": "mnote_paritynote00001",
                    "source_sha256": "a" * 64,
                    "passage_start_cp": 0,
                    "passage_end_cp": 4,
                    "passage_sha256": "b" * 64,
                    "role": "origin",
                }
            ],
        },
        Capability.RECORDS_ASSOCIATIONS_CORRECT: {
            "link_id": "irl_paritylink00001",
            "expected_revision": 1,
            "idempotency_key": "parity-records-associations-correct-0001",
            "reason": "the parity origin passage was narrowed",
            "evidence_anchors": [
                {
                    "family": "meeting_note_version",
                    "root_id": "mtg_paritymeeting0001",
                    "version_kind": "immutable_version",
                    "version_id": "mnote_paritynote00001",
                    "source_sha256": "a" * 64,
                    "passage_start_cp": 0,
                    "passage_end_cp": 4,
                    "passage_sha256": "b" * 64,
                    "role": "origin",
                }
            ],
        },
        Capability.RECORDS_ASSOCIATIONS_END: {
            "link_id": "irl_paritylink00001",
            "expected_revision": 1,
            "idempotency_key": "parity-records-associations-end-0001",
            "reason": "the parity association was wrong",
        },
        Capability.RECORDS_LINEAGE: {
            "origin": {"family": "task", "record_id": "tsk_paritytask00001"}
        },
        Capability.MEETINGS_NOTES_VERSIONS: {"meeting_id": "mtg_paritymeeting0001"},
        Capability.MEETINGS_NOTES_READ_VERSION: {
            "meeting_id": "mtg_paritymeeting0001",
            "note_version_id": "mnote_paritynote00001",
        },
        # Record lineage S2: close, reopen, readiness and membership correction.
        Capability.ISSUES_CLOSE: {
            "issue_id": "sit_parityissue0001",
            "expected_version": 1,
            "idempotency_key": "parity-issues-close-0001",
            "outcome": "the parity issue was resolved",
            "closure_evidence_anchors": [
                {
                    "family": "meeting_note_version",
                    "root_id": "mtg_paritymeeting0001",
                    "version_kind": "immutable_version",
                    "version_id": "mnote_paritynote00001",
                    "source_sha256": "a" * 64,
                    "passage_start_cp": 0,
                    "passage_end_cp": 4,
                    "passage_sha256": "b" * 64,
                    "role": "resolution",
                }
            ],
        },
        Capability.ISSUES_REOPEN: {
            "issue_id": "sit_parityissue0001",
            "expected_version": 2,
            "idempotency_key": "parity-issues-reopen-0001",
            "reason": "the parity issue recurred",
        },
        Capability.ISSUES_CLOSURE_READINESS: {"issue_id": "sit_parityissue0001"},
        Capability.ISSUES_MEMBERSHIPS_CORRECT: {
            "link_id": "irl_paritylink00001",
            "expected_revision": 1,
            "idempotency_key": "parity-issues-memberships-correct-0001",
            "reason": "the parity task was resolved",
        },
        Capability.ISSUES_HANDOFFS_RECORD: {
            "issue_id": "sit_parityissue0001",
            "commitment_id": "cmt_paritycommitment01",
            "from_side": "counterparty",
            "effective_at": "2026-08-09T12:00:00+00:00",
            "reason": "the parity counterparty handed back",
            "evidence_anchor": {
                "family": "meeting_note_version",
                "root_id": "mtg_paritymeeting0001",
                "version_kind": "immutable_version",
                "version_id": "mnote_paritynote00001",
                "source_sha256": "a" * 64,
                "role": "handoff",
            },
            "idempotency_key": "parity-issues-handoffs-record-0001",
        },
        Capability.ISSUES_HANDOFFS_LIST: {"issue_id": "sit_parityissue0001"},
        Capability.ISSUES_WORK_CREATE_TASK: {
            "issue_id": "sit_parityissue0001",
            "idempotency_key": "parity-issues-work-create-task-0001",
            "task": {"title": "the parity task", "origin_kind": "direct_principal"},
        },
        Capability.ISSUES_WORK_CREATE_COMMITMENT: {
            "issue_id": "sit_parityissue0001",
            "idempotency_key": "parity-issues-work-create-commitment-0001",
            "commitment": {
                "counterparty_entity_id": "ent_paritycounterparty01",
                "direction": "owed_to_principal",
                "summary": "the parity commitment",
                "origin_evidence_ref": "cap_parityorigin00001",
            },
        },
        # Record lineage S3 (S3 contract section 7).
        Capability.RECORDS_ASSOCIATIONS_CONTEST: {
            "link_id": "irl_paritylink00001",
            "expected_revision": 1,
            "idempotency_key": "parity-records-associations-contest-0001",
            "reason": "the parity association is disputed",
            "evidence_anchors": [
                {
                    "family": "meeting_note_version",
                    "root_id": "mtg_paritymeeting0001",
                    "version_kind": "immutable_version",
                    "version_id": "mnote_paritynote00001",
                    "source_sha256": "a" * 64,
                    "role": "contradicts",
                }
            ],
        },
        Capability.RECORDS_ASSOCIATIONS_REINSTATE: {
            "link_id": "irl_paritylink00001",
            "expected_revision": 2,
            "idempotency_key": "parity-records-associations-reinstate-0001",
            "reason": "the parity dispute was resolved",
            "evidence_anchors": [
                {
                    "family": "meeting_note_version",
                    "root_id": "mtg_paritymeeting0001",
                    "version_kind": "immutable_version",
                    "version_id": "mnote_paritynote00001",
                    "source_sha256": "a" * 64,
                    "role": "corroborates",
                }
            ],
        },
        Capability.RECORDS_ASSOCIATIONS_HISTORY: {"link_id": "irl_paritylink00001"},
        Capability.ISSUES_HISTORY: {"issue_id": "sit_parityissue0001"},
        Capability.ISSUES_TIMELINE: {"issue_id": "sit_parityissue0001"},
        Capability.ISSUES_HANDOFFS_CORRECT: {
            "handoff_id": "ihnd_parityhandoff0001",
            "action": "void",
            "reason": "the parity handoff did not happen",
            "evidence_anchor": {
                "family": "meeting_note_version",
                "root_id": "mtg_paritymeeting0001",
                "version_kind": "immutable_version",
                "version_id": "mnote_paritynote00001",
                "source_sha256": "a" * 64,
                "role": "contradicts",
            },
            "idempotency_key": "parity-issues-handoffs-correct-0001",
        },
        Capability.RECORDS_BACKFILL_PLAN: {"idempotency_key": "parity-records-backfill-plan-0001"},
        Capability.RECORDS_BACKFILL_REPORT: {"run_id": "lbfr_parityrun000001"},
        # Record lineage S4 (S4 contract section 7).
        Capability.PROGRAMS_MEMBERS_RESOLVE: {"program_entity_ids": ["ent_parityprogram0001"]},
        Capability.PROGRAMS_OVERVIEW: {"program_entity_ids": ["ent_parityprogram0001"]},
        Capability.COMMITMENTS_V2_READ: {"commitment_id": "cmt_paritycommit00001"},
        Capability.COMMITMENTS_V2_LIST: {"project_ids": ["prj_parityproject0001"]},
        Capability.COMMITMENTS_V2_SEARCH: {"query": "parity"},
        Capability.COMMITMENTS_V2_WAITING_ON: {},
        Capability.REPORTS_MANIFEST: {"report_id": "rpt_parityreport00001"},
        # Record lineage S3.1 (S3.1 contract section 7).
        Capability.RECORDS_ASSOCIATIONS_CONFIRM: {
            "link_id": "irl_paritylink00001",
            "expected_revision": 1,
            "idempotency_key": "parity-records-associations-confirm-0001",
            "reason": "the parity association was confirmed",
        },
        Capability.ISSUES_MEMBERSHIPS_CONFIRM: {
            "link_id": "irl_paritylink00001",
            "expected_revision": 1,
            "idempotency_key": "parity-issues-memberships-confirm-0001",
            "reason": "the parity membership was confirmed",
        },
        Capability.ISSUES_PROJECT_LINKS_CONFIRM: {
            "issue_id": "sit_parityissue0001",
            "project_id": "prj_parityproject0001",
            "expected_membership_revision": 1,
            "idempotency_key": "parity-issues-project-links-confirm-0001",
            "reason": "the parity project link was confirmed",
        },
        Capability.RECORDS_LINEAGE_RELATED: {
            "seeds": [{"family": "task", "record_id": "tsk_paritytask00001"}]
        },
        # CPM Workbench S5b-2 (contract section 3.5.1): synthetic identifiers.
        Capability.SCHEDULE_PUBLICATIONS_IMPORT: {
            "project_id": "prj_parityproject0001",
            "series_name": "Parity master schedule",
            "enrollment_id": scene.enrollment.enrollment_id,
            "source_object_id": "obj_parityobject0001",
            "source_version_id": "ver_parityversion001",
            "publication_role": "update",
            "idempotency_key": "parity-schedule-import-0001",
        },
        Capability.SCHEDULE_SERIES_LIST: {"project_id": "prj_parityproject0001"},
        Capability.SCHEDULE_PUBLICATIONS_LIST: {"series_id": "sser_parityseries0001"},
        Capability.SCHEDULE_PUBLICATIONS_READ: {"publication_id": "spub_paritypublic001"},
        Capability.SCHEDULE_ACTIVITIES_LIST: {"publication_id": "spub_paritypublic001"},
        Capability.SCHEDULE_ACTIVITIES_HISTORY: {"schedule_activity_id": "sact_parityactivity01"},
        Capability.SCHEDULE_CHANGES_LIST: {
            "from_publication_id": "spub_paritypublic001",
            "to_publication_id": "spub_paritypublic002",
        },
        # Schedule Scenarios S6-3: synthetic plane samples.
        **scenario_payloads("parity"),
        # Files workspace WP5: synthetic plane samples.
        **files_payloads("parity"),
        **publication_payloads("parity"),
        **communications_payloads("parity"),
        **schedule_p6_payloads("parity"),
        **project_reports_payloads("parity"),
        **meeting_context_payloads("parity"),
        **status_override_payloads("parity"),
        # PREPLOOP WP1: the Meeting record. The synthetic world composes no
        # transcript folder, so the attach answers `unavailable` on every transport.
        Capability.MEETINGS_TRANSCRIPT_ATTACH: {
            "meeting_id": scene.meeting_id,
            "workspace_path": "20261203-Synthetic/transcript.md",
            "sha256": "0" * 64,
            "size_bytes": 10,
            "format": "timestamped_md_v1",
            "recording": {"source": "plaud"},
        },
        Capability.MEETINGS_RECORD_READ: {
            "meeting_ids": [scene.meeting_id],
            "transcript_limit": 1000,
        },
        # WP-LMR-2: no local model is composed, so the search is `unavailable`.
        **semantic_search_payloads("parity"),
        # WP-SUS-2: no standup signal store is composed, so the three are `unavailable`.
        **standup_signals_payloads("parity"),
        # WP-RMNT-1: no notebook read store is composed, so the three are `unavailable`.
        **notebook_reads_payloads("parity"),
        # PREPLOOP WP2/WP3: the staged Meeting, and a staged plan to refine.
        **prep_payloads(
            scene.meeting_id,
            stage_prep_plan(
                scene.world,
                scene.principal.principal_id,
                scene.meeting_id,
                prep_plan_id("parity"),
            ),
        ),
    }


@pytest.fixture
def staged(scene: Scene) -> tuple[Scene, KnowledgeRecord]:
    """A scene with a readable record and a staged search page."""
    record = staged_record(scene, text="quarterly revenue review")
    scene.world.searches[scene.enrollment.enrollment_id] = staged_search(scene)
    return scene, record


def answers_for(
    scene: Scene, capability: str, request: Mapping[str, Any] | None
) -> dict[str, Answer]:
    """Send one request over every transport, each from its own copy of the world.

    The world is deep-copied per transport rather than shared, because three
    callers against one mutable world are three different requests: the second
    `sources.enroll` is an idempotent retry of the first and answers with a null
    operation, which is the application behaving correctly and the comparison
    measuring the wrong thing. The provider is not copied — it is read-only over
    a real fixture tree, which is the point of it.
    """
    answers: dict[str, Answer] = {}
    for build in TRANSPORTS:
        world = deepcopy(scene.world)
        service = build_service(
            world,
            FakeProviders({scene.source.source_id: scene.provider}),
            # The governed merge is *not* composed, and the refusal that follows
            # is itself compared over all three transports by
            # `test_the_governed_merge_refuses_identically_over_all_three_transports`.
            # It cannot be composed against this `World`: `_Entities` implements
            # none of the sixteen identity-correction port methods, and a fake
            # that approximated a governed merge would let this matrix report
            # agreement about something the server does not do.
            relationship_identity_correction_enabled=False,
        )
        with build(service, scene.principal) as transport:
            answers[transport.name] = transport.send(capability, request)
    assert set(answers) == TRANSPORT_NAMES, f"only {sorted(answers)} answered"
    return answers


# ---- structural: one normalisation, and every transport calls it -------------


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _called(path: Path) -> set[str]:
    """Every name called in `path`, whether bare or as an attribute."""
    tree = _tree(path)
    bare = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    attributes = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    return bare | attributes


#: The request values a second normalisation would have to build. Derived from
#: the command union rather than listed, so a ninth command is covered by having
#: been declared.
REQUEST_VALUES = frozenset(
    {"RequestMetadata", *(member.__name__ for member in Command.__value__.__args__)}
)

#: Pydantic's other two constructors. `RequestMetadata.model_validate(document)`
#: builds one exactly as calling the class does, and `model_construct` builds one
#: while **skipping every validator** — which would be a second normalisation
#: that is not merely a copy of the first but a weaker one.
MODEL_CONSTRUCTORS = frozenset({"model_validate", "model_validate_json", "model_construct"})


def _builds_a_request_value(path: Path) -> set[str]:
    """How `path` constructs a request value, by whatever route.

    A previous version collected call *names* only, and an independent review
    walked past it twice in one plant: `RequestMetadata.model_validate(...)` is
    not a call to `RequestMetadata`, and `import RequestMetadata as _RM; _RM(...)`
    is not a call to that name either. Both built a real second normalisation in
    `adapters/mcp/server.py` while every structural rule here passed.

    So the check resolves the *binding* first — every local name a request value
    was imported under, alias included, which is what made the name check
    evadable — and then flags a call on any of those bindings, plus any of
    pydantic's constructors reached through an attribute on anything at all.
    `model_construct` is on that list and matters most: it builds a model while
    skipping every validator, so it would be a second normalisation that is not
    a copy of the first but a weaker one.

    **Reading is not building, and the line is drawn there deliberately.**
    `adapters/mcp/tools.py` imports `RequestMetadata` to call
    `model_json_schema()` on it, because the tool schema it publishes has to be
    the document `normalize` actually accepts; deriving that from the model is
    the opposite of building a second one. Making the bare import an offence
    would have forced that derivation somewhere worse to satisfy a rule about
    something it does not do.
    """
    tree = _tree(path)
    bindings = {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.name in REQUEST_VALUES
    } | REQUEST_VALUES
    offences: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name) and node.func.id in bindings:
            offences.add(node.func.id)
        elif isinstance(node.func, ast.Attribute) and node.func.attr in MODEL_CONSTRUCTORS:
            offences.add(f"{node.func.attr}()")
    return offences


def _transport_modules() -> list[Path]:
    """Every adapter module that is not the normalisation itself."""
    return sorted(p for p in ADAPTERS.rglob("*.py") if p != ADAPTERS / "normalization.py")


def test_there_are_three_transports_to_compare() -> None:
    """Guard every rule below: an empty list passes them all."""
    subtrees = {p.relative_to(ADAPTERS).parts[0] for p in _transport_modules()}
    assert subtrees >= TRANSPORT_NAMES, f"only {sorted(subtrees)} exist"
    # The command union and `RequestMetadata` beside them.
    # Schedule Scenarios S6-3: 26 plane commands, 256 -> 282. Files workspace
    # WP5: 17 `files.*` commands, 282 -> 299. Communications intelligence
    # WP2-W3: `BindMeetingProvider`, 299 -> 300. One command per wired
    # capability, plus `RequestMetadata`.
    assert len(REQUEST_VALUES) == len(Capability) - len(FUTURE_CAPABILITIES) + 1, (
        f"the command union changed shape: {sorted(REQUEST_VALUES)}"
    )


@pytest.mark.parametrize("path", _transport_modules(), ids=lambda p: str(p.name))
def test_no_transport_builds_a_request_value_of_its_own(path: Path) -> None:
    """`SPEC-AC-001` structurally: there is one place a request is built.

    Parity between three transports is provable rather than sampled only while
    none of them can construct a `RequestMetadata` or a command. A transport
    that could would be a second validation path, and the criterion would fall
    back to "the snapshots agreed when they were taken".
    """
    offending = sorted(_builds_a_request_value(path))
    assert not offending, (
        f"{path.relative_to(PACKAGE)} builds {offending}; requests are normalised in "
        "adapters/normalization.py and nowhere else"
    )


@pytest.mark.parametrize(
    ("name", "source"),
    [
        ("called directly", "def go(f: dict) -> object:\n    return RequestMetadata(**f)\n"),
        (
            "called under an alias",
            "from my_pa.contracts.v1.envelope import RequestMetadata as _RM\n\n\n"
            "def go(f: dict) -> object:\n    return _RM(**f)\n",
        ),
        (
            "built by model_validate",
            "from my_pa.contracts.v1.envelope import RequestMetadata\n\n\n"
            "def go(f: dict) -> object:\n    return RequestMetadata.model_validate(f)\n",
        ),
        (
            "built by model_construct, skipping every validator",
            "def go(f: dict, m: object) -> object:\n    return m.model_construct(**f)\n",
        ),
        (
            "a command under an alias",
            "from my_pa.application.commands import ListSources as _LS\n\n\n"
            "def go(f: dict) -> object:\n    return _LS(**f)\n",
        ),
    ],
    ids=lambda value: str(value),
)
def test_the_structural_guard_catches_every_route_to_a_second_normalisation(
    tmp_path: Path, name: str, source: str
) -> None:
    """The four ways a second normalisation can be written, each planted.

    An independent review demonstrated that the first three of these evaded the
    guard entirely — it read call names, and two of these are not calls to a
    name at all. A rule this file's whole structural claim rests on has to be
    checked against the ways round it, not only the obvious one.
    """
    planted = tmp_path / "planted.py"
    planted.write_text(source, encoding="utf-8")
    assert _builds_a_request_value(planted), f"{name} escaped the structural guard"


@pytest.mark.parametrize(
    ("name", "source"),
    [
        (
            "a transport that calls normalize",
            "from my_pa.adapters.normalization import normalize\n\n\n"
            "def go(name: str, document: dict) -> object:\n"
            "    return normalize(name, document)\n",
        ),
        (
            "reading the schema off the model",
            "from my_pa.contracts.v1.envelope import RequestMetadata\n\n\n"
            "def schema() -> dict:\n    return RequestMetadata.model_json_schema()\n",
        ),
        (
            "annotating a value it was handed",
            "from my_pa.contracts.v1.envelope import RequestMetadata\n\n\n"
            "def go(metadata: RequestMetadata) -> str:\n    return metadata.request_id\n",
        ),
    ],
    ids=lambda value: str(value),
)
def test_the_structural_guard_does_not_fire_on_reading_or_annotating(
    tmp_path: Path, name: str, source: str
) -> None:
    """The narrowing is bounded and deliberate: reading a model is not building one.

    Without this, a guard that flagged every mention would pass every planted
    violation above while making the rule unusable, and the next author would
    weaken the rule rather than the code. `adapters/mcp/tools.py` is the real
    instance of the middle case.
    """
    planted = tmp_path / "planted.py"
    planted.write_text(source, encoding="utf-8")
    assert not _builds_a_request_value(planted), f"{name} was wrongly flagged"


@pytest.mark.parametrize("subtree", sorted(TRANSPORT_NAMES))
def test_every_transport_reaches_the_application_through_normalize(subtree: str) -> None:
    """The positive half: a transport that built nothing would pass the rule above."""
    called: set[str] = set()
    for path in sorted((ADAPTERS / subtree).rglob("*.py")):
        called |= _called(path)
    assert "normalize" in called, f"adapters/{subtree} never calls normalize"
    assert "invoke" in called, f"adapters/{subtree} never calls the application"


def test_the_structural_guard_catches_a_planted_normalisation(tmp_path: Path) -> None:
    """Plant the second normalisation the rule exists to forbid."""
    planted = tmp_path / "planted.py"
    planted.write_text(
        "def build(fields: dict) -> object:\n"
        "    return RequestMetadata(**fields), ListSources(**fields)\n",
        encoding="utf-8",
    )
    assert _called(planted) & REQUEST_VALUES == {"RequestMetadata", "ListSources"}


def test_every_transport_module_that_normalises_is_recorded() -> None:
    """The recording below covers every transport, not the ones a reader remembered."""
    recorded = {Path(module.__file__ or "").resolve() for module in NORMALIZE_SITES}
    calling = {path for path in _transport_modules() if "normalize" in _called(path)}
    assert calling == recorded, f"{sorted(calling ^ recorded)} normalises and is not recorded"


# ---- comparative: the same request normalises to the same pair ---------------

Pair = tuple[RequestMetadata, Command]


@contextmanager
def recording(into: dict[str, list[Pair]], monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Replace each transport's `normalize` with one that records what it built.

    Each module's own binding, because `from ... import normalize` copies the
    function into the importing module and patching the source would patch
    nothing. The wrapper calls the real function and changes no behaviour; what
    it adds is the only view of the pair a transport constructs, which is
    otherwise invisible from outside.
    """
    for module in NORMALIZE_SITES:
        name = module.__name__.split(".")[2]

        def record(capability: str, arguments: Mapping[str, Any], _transport: str = name) -> Pair:
            pair = normalize(capability, arguments)
            into.setdefault(_transport, []).append(pair)
            return pair

        monkeypatch.setattr(module, "normalize", record)
    yield


def as_bytes(pair: Pair) -> tuple[str, str]:
    """One normalised request, rendered so equality is byte equality.

    The metadata through the contract's own canonical encoding — sorted keys,
    fixed separators — and the command through its fields, because a dataclass
    has no serialisation of its own and `repr` omits `SearchKnowledge.query`
    deliberately, which is exactly the field a comparison must not skip.
    """
    metadata, command = pair
    payload = {field.name: getattr(command, field.name) for field in dataclass_fields(command)}
    return metadata.to_canonical_json(), json.dumps(payload, sort_keys=True, default=str)


def normalised_by_each(
    scene: Scene,
    capability: str,
    request: Mapping[str, Any] | None,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, tuple[str, str]]:
    built: dict[str, list[Pair]] = {}
    with recording(built, monkeypatch):
        answers_for(scene, capability, request)
    assert set(built) == TRANSPORT_NAMES, f"only {sorted(built)} normalised anything"
    assert all(len(pairs) == 1 for pairs in built.values()), "a transport normalised twice"
    return {name: as_bytes(pairs[0]) for name, pairs in built.items()}


@pytest.mark.parametrize("capability", IMPLEMENTED_CAPABILITIES, ids=lambda c: c.value)
def test_every_capability_normalises_identically_over_all_three_transports(
    capability: Capability,
    staged: tuple[Scene, KnowledgeRecord],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`SPEC-AC-001`, the byte-equivalence half, one row per capability."""
    scene, record = staged
    request = document(
        capability, scene.principal.principal_id, payloads_for(scene, record)[capability]
    )
    rendered = normalised_by_each(scene, capability.value, request, monkeypatch)
    distinct = set(rendered.values())
    assert len(distinct) == 1, f"{capability.value} normalised differently: {rendered}"


def test_the_recording_would_have_seen_a_difference(
    staged: tuple[Scene, KnowledgeRecord], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guard the comparison: one that could not see a difference always passes.

    A transport is handed a request differing in one envelope field and the
    recorded pairs are required to differ. Without this, the equality above
    would also hold on a harness that recorded one object three times.
    """
    scene, _record = staged
    built: dict[str, list[Pair]] = {}
    plain = document(Capability.CAPABILITIES_GET, scene.principal.principal_id, {})
    other = {**plain, "request_id": "req-a-different-one"}
    assert other != plain, "the control sends the same request twice"
    with recording(built, monkeypatch):
        for index, build in enumerate(TRANSPORTS):
            service = build_service(deepcopy(scene.world), scene.providers)
            with build(service, scene.principal) as transport:
                transport.send(Capability.CAPABILITIES_GET.value, other if index == 0 else plain)
    rendered = {name: as_bytes(pairs[0]) for name, pairs in built.items()}
    assert len(set(rendered.values())) == 2, rendered


# ---- comparative: the same answer --------------------------------------------


def _identifiers(value: Any) -> set[str]:  # noqa: ANN401 - walks a decoded document
    """Every opaque identifier anywhere in a decoded document.

    Recognised by asking the domain rather than by a pattern written here, so
    what counts as an identifier is what the contract says one is.
    """
    if isinstance(value, str):
        try:
            validate_identifier(value)
        except InvalidIdentifierError:
            return set()
        return {value}
    if isinstance(value, dict):
        return {found for item in value.values() for found in _identifiers(item)}
    if isinstance(value, list):
        return {found for item in value for found in _identifiers(item)}
    return set()


def _kind_of(identifier: str) -> str:
    """The kind prefix an identifier declares, as the domain defines it.

    `corr_…` is a correlation identifier and `op_…` is an operation; the domain
    already carries the distinction and this reads it rather than restating it.
    """
    return identifier.partition("_")[0]


def masked(answer: Mapping[str, Any], supplied: set[str]) -> Any:  # noqa: ANN401 - a document
    """The answer with request-minted identifiers replaced by stable placeholders.

    Positional rather than dropped: the placeholder is numbered by order of
    first appearance, so an answer that repeats one identifier in two places
    still has to agree about that. An identifier the *request* carried is left
    alone and compared literally, because it was not minted and a transport that
    returned a different one would be answering about a different subject.

    **The placeholder carries the kind, and leaving it out was a hole.** An
    independent review had one transport swap `correlation_id` with
    `result.operation_id` before returning, and the whole tier stayed green:
    with a purely positional placeholder, exchanging two identifiers that each
    appear once also exchanges their first-appearance order, so the two
    renderings are byte-identical. The mask was erasing the one property that
    made the swap wrong — that a correlation identifier is not an operation
    identifier. Numbering *within* a kind keeps the ordering claim and makes a
    permutation across kinds visible, which is what `corr` and `op` being
    different prefixes already meant.
    """
    minted: dict[str, str] = {}
    counts: dict[str, int] = {}

    def placeholder(identifier: str) -> str:
        kind = _kind_of(identifier)
        counts[kind] = counts.get(kind, 0) + 1
        return f"<minted-{kind}-{counts[kind] - 1}>"

    def walk(value: Any) -> Any:  # noqa: ANN401 - a decoded JSON document
        if isinstance(value, str) and value not in supplied and _identifiers(value):
            if value not in minted:
                minted[value] = placeholder(value)
            return minted[value]
        if isinstance(value, dict):
            standalone = value.get("plane") == "standalone"
            return {
                # A standalone report's manifest names its minted identifiers,
                # so its digest is minted too; the content digest beside it is
                # still compared literally.
                key: "<minted-manifest-digest>"
                if standalone and key == "manifest_sha256"
                else walk(item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [walk(item) for item in value]
        return value

    return walk(dict(answer))


def assert_same_answer(
    answers: Mapping[str, Answer], request: Mapping[str, Any] | None, where: str
) -> None:
    """Every transport returned the same answer and the same success signal."""
    supplied = _identifiers(dict(request or {}))
    documents = {name: masked(answer.document, supplied) for name, answer in answers.items()}
    first = next(iter(documents.values()))
    for name, body in documents.items():
        assert body == first, (
            f"{where}: {name} answered differently\n{json.dumps(body, indent=1)}\n"
            f"{json.dumps(first, indent=1)}"
        )
    signals = {name: answer.failed for name, answer in answers.items()}
    assert len(set(signals.values())) == 1, f"{where}: transports disagreed on success {signals}"


#: Capabilities this matrix compares a *refusal* for rather than an answer.
#: The harness composes neither a governed merge/split ledger nor the
#: authenticated GoodNotes pull plane. Named rather than skipped, so the
#: comparison below still covers them and the reason is legible.
UNCOMPOSED_HERE: frozenset[Capability] = frozenset(
    {
        # Reports Modernization WP06 T14: the four transfer uploads need a report
        # content store and the transfer staging; this harness composes neither.
        Capability.REPORTS_TRANSFER_BEGIN,
        Capability.REPORTS_TRANSFER_APPEND,
        Capability.REPORTS_TRANSFER_FINALIZE,
        Capability.REPORTS_TRANSFER_ABORT,
        Capability.ENTITIES_MERGE_PREVIEW,
        Capability.ENTITIES_MERGE,
        Capability.ENTITIES_SPLIT_PREVIEW,
        Capability.ENTITIES_SPLIT,
        Capability.GOODNOTES_PULL,
        Capability.GOODNOTES_COMPLETE,
        Capability.GOODNOTES_STATUS,
        # KLP-WP-03: the Knowledge plane is off in this harness (its `World`
        # has no Knowledge repository); every transport refuses alike.
        Capability.KNOWLEDGE_ASSERTIONS_READ,
        Capability.KNOWLEDGE_ASSERTIONS_LIST,
        Capability.KNOWLEDGE_ASSERTIONS_SEARCH,
        Capability.KNOWLEDGE_ASSERTIONS_HISTORY,
        Capability.KNOWLEDGE_ASSERTIONS_REVEAL,
        Capability.KNOWLEDGE_ASSERTIONS_CREATE,
        # KLP-WP-04: the discovery pair, on the same switch.
        Capability.KNOWLEDGE_ASSERTIONS_SUBMIT,
        Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT,
        # KLP-WP-05: provenance, on the same switch.
        Capability.RECORD_EVENTS_PROVENANCE,
        # Record lineage S1: the Issue plane, behind `MY_PA_LINEAGE_ENABLED` (off here).
        Capability.ISSUES_CREATE,
        Capability.ISSUES_READ,
        Capability.ISSUES_LIST,
        Capability.ISSUES_UPDATE,
        Capability.ISSUES_PROJECT_LINKS_ADD,
        Capability.ISSUES_PROJECT_LINKS_END,
        # Record lineage S1: memberships, associations, the reverse read and note
        # history, behind the same switch.
        Capability.ISSUES_MEMBERSHIPS_ADD,
        Capability.ISSUES_MEMBERSHIPS_END,
        Capability.RECORDS_ASSOCIATIONS_ASSERT,
        Capability.RECORDS_ASSOCIATIONS_CORRECT,
        Capability.RECORDS_ASSOCIATIONS_END,
        Capability.RECORDS_LINEAGE,
        Capability.MEETINGS_NOTES_VERSIONS,
        Capability.MEETINGS_NOTES_READ_VERSION,
        # Record lineage S2, behind the same switch.
        Capability.ISSUES_CLOSE,
        Capability.ISSUES_REOPEN,
        Capability.ISSUES_CLOSURE_READINESS,
        Capability.ISSUES_MEMBERSHIPS_CORRECT,
        Capability.ISSUES_HANDOFFS_RECORD,
        Capability.ISSUES_HANDOFFS_LIST,
        Capability.ISSUES_WORK_CREATE_TASK,
        Capability.ISSUES_WORK_CREATE_COMMITMENT,
        # Record lineage S3, behind the same switch.
        Capability.RECORDS_ASSOCIATIONS_CONTEST,
        Capability.RECORDS_ASSOCIATIONS_REINSTATE,
        Capability.RECORDS_ASSOCIATIONS_HISTORY,
        Capability.ISSUES_HISTORY,
        Capability.ISSUES_TIMELINE,
        Capability.ISSUES_HANDOFFS_CORRECT,
        Capability.RECORDS_BACKFILL_PLAN,
        Capability.RECORDS_BACKFILL_REPORT,
        # Record lineage S4, behind the same switch and its own sub-switch.
        Capability.PROGRAMS_MEMBERS_RESOLVE,
        Capability.PROGRAMS_OVERVIEW,
        Capability.COMMITMENTS_V2_READ,
        Capability.COMMITMENTS_V2_LIST,
        Capability.COMMITMENTS_V2_SEARCH,
        Capability.COMMITMENTS_V2_WAITING_ON,
        Capability.REPORTS_MANIFEST,
        Capability.RECORDS_ASSOCIATIONS_CONFIRM,
        Capability.ISSUES_MEMBERSHIPS_CONFIRM,
        Capability.ISSUES_PROJECT_LINKS_CONFIRM,
        Capability.RECORDS_LINEAGE_RELATED,
        # CPM Workbench S5b-2: the Schedule plane, behind `MY_PA_SCHEDULE_ENABLED`
        # (off here).
        Capability.SCHEDULE_PUBLICATIONS_IMPORT,
        Capability.SCHEDULE_SERIES_LIST,
        Capability.SCHEDULE_PUBLICATIONS_LIST,
        Capability.SCHEDULE_PUBLICATIONS_READ,
        Capability.SCHEDULE_ACTIVITIES_LIST,
        Capability.SCHEDULE_ACTIVITIES_HISTORY,
        Capability.SCHEDULE_CHANGES_LIST,
        # Schedule Scenarios S6-3: the 26 plane names (scopeless, plane switch off).
        *SCHEDULE_SCENARIO_CAPABILITIES,
        # Files workspace WP5: the 17 `files.*` names (no workspace root here).
        *FILES_WORKSPACE_CAPABILITIES,
        # BWFP WP6: the 5 publication names (scopeless, switch off).
        *FILE_PUBLICATION_CAPABILITIES,
        # Communications intelligence WP4-S5: the 3 reads (scopeless, read switch off).
        *COMMUNICATIONS_READ_CAPABILITIES,
        # P6 XER import S7-4a: the 7 P6 names (scopeless, P6 switch off).
        *SCHEDULE_P6_CAPABILITIES,
        # Project-report reads WP4P-S4: the 5 reads (scopeless, read switch off).
        *PROJECT_REPORTS_READ_CAPABILITIES,
        # Meeting context WP5-S5: the one read (scopeless, communications switch off).
        *MEETING_CONTEXT_CAPABILITIES,
        *STATUS_OVERRIDE_CAPABILITIES,
    }
)


#: Reports Modernization WP05b: the operator custody capabilities are attested to
#: the local operator surface (`attested_lineage_authority`), so the CLI and the
#: HTTP gateway's stamped operator surface answer them and stdio MCP -- no
#: operator surface -- is `denied` before anything is read. Compared separately.
ATTESTED_LOCAL_HERE: frozenset[Capability] = frozenset(
    {
        Capability.REPORTS_HOLD_PLACE,
        Capability.REPORTS_HOLD_RELEASE,
        Capability.REPORTS_RETENTION_SET,
        Capability.REPORTS_RETENTION_GET,
    }
)


@pytest.mark.parametrize(
    "capability",
    [
        c
        for c in IMPLEMENTED_CAPABILITIES
        if c not in UNCOMPOSED_HERE
        and c not in ATTESTED_LOCAL_HERE
        and c not in MEETING_RECORD_UNAVAILABLE_ON_EMPTY_WORLD
        and c not in SEMANTIC_SEARCH_UNAVAILABLE_ON_EMPTY_WORLD
        and c not in STANDUP_SIGNALS_UNAVAILABLE_ON_EMPTY_WORLD
        and c not in NOTEBOOK_READS_UNAVAILABLE_ON_EMPTY_WORLD
        and c not in PREP_REVIEW_NOT_FOUND_ON_EMPTY_WORLD
        and c not in PREP_REVIEW_UNMAPPED_ON_EMPTY_WORLD
        and c not in PREP_LESSON_NOT_FOUND_ON_EMPTY_WORLD
        and c not in ENTITY_LINKS_NOT_FOUND_ON_EMPTY_WORLD
        and c not in PROJECT_DOCUMENTS_NOT_FOUND_ON_EMPTY_WORLD
    ],
    ids=lambda c: c.value,
)
def test_every_capability_answers_identically_over_all_three_transports(
    capability: Capability, staged: tuple[Scene, KnowledgeRecord]
) -> None:
    """`SPEC-AC-001`, the answer half, one row per capability."""
    scene, record = staged
    request = document(
        capability, scene.principal.principal_id, payloads_for(scene, record)[capability]
    )
    answers = answers_for(scene, capability.value, request)
    assert not any(answer.failed for answer in answers.values()), answers
    for name, answer in answers.items():
        assert answer.document["error"] is None, f"{name} refused {capability.value}"
        assert answer.document["request_id"] == request["request_id"]
    assert_same_answer(answers, request, capability.value)


@pytest.mark.parametrize("capability", sorted(ATTESTED_LOCAL_HERE), ids=lambda c: c.value)
def test_attested_custody_answers_identically_locally_and_is_denied_over_stdio_mcp(
    capability: Capability, staged: tuple[Scene, KnowledgeRecord]
) -> None:
    """WP05b H1: the CLI and the HTTP gateway agree; stdio MCP is `denied`."""
    scene, record = staged
    request = document(
        capability, scene.principal.principal_id, payloads_for(scene, record)[capability]
    )
    answers = answers_for(scene, capability.value, request)
    local = {name: answer for name, answer in answers.items() if name != "mcp"}
    for name, answer in local.items():
        assert answer.document["error"] is None, f"{name} refused {capability.value}"
        assert answer.document["request_id"] == request["request_id"]
    supplied = _identifiers(dict(request))
    documents = {name: masked(answer.document, supplied) for name, answer in local.items()}
    for body in documents.values():
        preservation = (body.get("result") or {}).get("preservation")
        if preservation is not None:
            # The seal lists the minted identifiers the mask hides, so its digest
            # differs per world by construction; its shape is compared.
            assert re.fullmatch(r"[0-9a-f]{64}", preservation.pop("seal_sha256"))
    assert documents["http"] == documents["cli"], documents
    refused = answers["mcp"].document
    assert refused["error"] is not None
    assert refused["error"]["code"] == "denied"
    assert refused["result"] is None


@pytest.mark.parametrize("capability", sorted(UNCOMPOSED_HERE), ids=lambda c: c.value)
def test_uncomposed_capabilities_refuse_identically_over_all_three_transports(
    capability: Capability, staged: tuple[Scene, KnowledgeRecord]
) -> None:
    """`SPEC-AC-001` for capabilities this harness does not compose.

    A refusal is an answer, and the claim `SPEC-AC-001` makes is about the
    application's semantics reaching every transport unchanged -- so the row that
    matters for these capabilities is that all three refuse, refuse for the same reason,
    and refuse in the same envelope. That is also the only end-to-end evidence
    there is that composition switches gate the HTTP path, which routes by path
    segment straight into `_HANDLERS` and never reads `available_capabilities`.

    `unsupported` and not `denied`: a process without the switch has no governed
    merge, which is a fact about the build rather than a shortfall in the
    caller's authority. Who may call one is `_OPERATOR_ONLY`'s separate answer.
    """
    scene, record = staged
    request = document(
        capability, scene.principal.principal_id, payloads_for(scene, record)[capability]
    )
    answers = answers_for(scene, capability.value, request)
    for name, answer in answers.items():
        assert answer.document["error"] is not None, f"{name} answered {capability.value}"
        assert answer.document["error"]["code"] == "unsupported", name
        assert answer.document["request_id"] == request["request_id"]
    assert_same_answer(answers, request, capability.value)


@pytest.mark.parametrize(
    "capability",
    sorted(
        MEETING_RECORD_UNAVAILABLE_ON_EMPTY_WORLD
        | SEMANTIC_SEARCH_UNAVAILABLE_ON_EMPTY_WORLD
        | STANDUP_SIGNALS_UNAVAILABLE_ON_EMPTY_WORLD
        | NOTEBOOK_READS_UNAVAILABLE_ON_EMPTY_WORLD
    ),
    ids=lambda c: c.value,
)
def test_an_unconfigured_transcript_folder_refuses_identically_over_all_three_transports(
    capability: Capability, staged: tuple[Scene, KnowledgeRecord]
) -> None:
    """PREPLOOP WP1: no transcript folder composed, so the attach is `unavailable` everywhere."""
    scene, record = staged
    request = document(
        capability, scene.principal.principal_id, payloads_for(scene, record)[capability]
    )
    answers = answers_for(scene, capability.value, request)
    for name, answer in answers.items():
        assert answer.document["error"] is not None, f"{name} answered {capability.value}"
        assert answer.document["error"]["code"] == "unavailable", name
        assert answer.document["request_id"] == request["request_id"]
    assert_same_answer(answers, request, capability.value)


@pytest.mark.parametrize(
    "capability",
    sorted(PREP_REVIEW_NOT_FOUND_ON_EMPTY_WORLD - {Capability.PREP_REVIEW_RULE}),
    ids=lambda c: c.value,
)
def test_a_prep_review_of_nothing_refuses_identically_over_all_three_transports(
    capability: Capability, staged: tuple[Scene, KnowledgeRecord]
) -> None:
    """PREPLOOP WP4: no record-ready run and no lease here, so `not_found` everywhere."""
    scene, record = staged
    request = document(
        capability, scene.principal.principal_id, payloads_for(scene, record)[capability]
    )
    answers = answers_for(scene, capability.value, request)
    for name, answer in answers.items():
        assert answer.document["error"] is not None, f"{name} answered {capability.value}"
        assert answer.document["error"]["code"] == "not_found", name
        assert answer.document["request_id"] == request["request_id"]
    assert_same_answer(answers, request, capability.value)


def test_a_prep_review_lease_from_no_reviewer_platform_refuses_identically(
    staged: tuple[Scene, KnowledgeRecord],
) -> None:
    """PREPLOOP WP4 corrective cycle 1 (B-6): `conflict` `platform_unmapped` everywhere."""
    scene, record = staged
    capability = Capability.PREP_REVIEW_LEASE
    request = document(
        capability, scene.principal.principal_id, payloads_for(scene, record)[capability]
    )
    answers = answers_for(scene, capability.value, request)
    for name, answer in answers.items():
        assert answer.document["error"] is not None, f"{name} answered {capability.value}"
        assert answer.document["error"]["code"] == "conflict", name
        assert answer.document["error"]["safe_details"] == ["platform_unmapped"], name
    assert_same_answer(answers, request, capability.value)


@pytest.mark.parametrize(
    "capability",
    sorted(PREP_LESSON_NOT_FOUND_ON_EMPTY_WORLD - {Capability.PREP_LESSON_VETO}),
    ids=lambda c: c.value,
)
def test_a_prep_gap_of_nothing_refuses_identically_over_all_three_transports(
    capability: Capability, staged: tuple[Scene, KnowledgeRecord]
) -> None:
    """PREPLOOP WP5: no settled run here, so `not_found` `run_id` everywhere."""
    scene, record = staged
    request = document(
        capability, scene.principal.principal_id, payloads_for(scene, record)[capability]
    )
    answers = answers_for(scene, capability.value, request)
    for name, answer in answers.items():
        assert answer.document["error"] is not None, f"{name} answered {capability.value}"
        assert answer.document["error"]["code"] == "not_found", name
        assert answer.document["request_id"] == request["request_id"]
    assert_same_answer(answers, request, capability.value)


@pytest.mark.parametrize(
    "capability",
    sorted(ENTITY_LINKS_NOT_FOUND_ON_EMPTY_WORLD | PROJECT_DOCUMENTS_NOT_FOUND_ON_EMPTY_WORLD),
    ids=lambda c: c.value,
)
def test_an_entity_link_read_of_nothing_refuses_identically_over_all_three_transports(
    capability: Capability, staged: tuple[Scene, KnowledgeRecord]
) -> None:
    """WP-ELR-2a: no entity here, so `not_found` everywhere.

    WP-PDI-3: no project-document registration either, so the eight reads too.
    """
    scene, record = staged
    request = document(
        capability, scene.principal.principal_id, payloads_for(scene, record)[capability]
    )
    answers = answers_for(scene, capability.value, request)
    for name, answer in answers.items():
        assert answer.document["error"] is not None, f"{name} answered {capability.value}"
        assert answer.document["error"]["code"] == "not_found", name
    assert_same_answer(answers, request, capability.value)


def test_the_prep_lesson_veto_is_attested_to_the_local_operator_surface(
    staged: tuple[Scene, KnowledgeRecord],
) -> None:
    """PREPLOOP WP5: the CLI and the HTTP gateway reach the lesson (`not_found` here);
    stdio MCP, with no operator surface, is `denied` before anything is read."""
    scene, record = staged
    capability = Capability.PREP_LESSON_VETO
    request = document(
        capability, scene.principal.principal_id, payloads_for(scene, record)[capability]
    )
    answers = answers_for(scene, capability.value, request)
    for name in ("http", "cli"):
        assert answers[name].document["error"]["code"] == "not_found", name
    assert answers["mcp"].document["error"]["code"] == "denied"


def test_the_prep_review_ruling_is_attested_to_the_local_operator_surface(
    staged: tuple[Scene, KnowledgeRecord],
) -> None:
    """PREPLOOP WP4: the CLI and the HTTP gateway reach the run (`not_found` here);
    stdio MCP, with no operator surface, is `denied` before anything is read."""
    scene, record = staged
    capability = Capability.PREP_REVIEW_RULE
    request = document(
        capability, scene.principal.principal_id, payloads_for(scene, record)[capability]
    )
    answers = answers_for(scene, capability.value, request)
    for name in ("http", "cli"):
        assert answers[name].document["error"]["code"] == "not_found", name
    assert answers["mcp"].document["error"]["code"] == "denied"


def test_the_mask_hides_a_minted_identifier_and_nothing_else(
    staged: tuple[Scene, KnowledgeRecord],
) -> None:
    """Guard the mask: one that hid everything would report agreement on anything.

    An enrollment is the case that needs it — the answer carries an enrollment
    and an operation identifier that did not exist when the request was made —
    so the mask must hide those three (with the correlation identifier) and
    leave the source identifier the request supplied alone.
    """
    scene, record = staged
    request = document(
        Capability.SOURCES_ENROLL,
        scene.principal.principal_id,
        payloads_for(scene, record)[Capability.SOURCES_ENROLL],
    )
    answers = answers_for(scene, Capability.SOURCES_ENROLL.value, request)
    supplied = _identifiers(request)
    rendered = json.dumps(masked(answers["http"].document, supplied))
    placeholders = set(re.findall(r"<minted-[a-z]+-\d+>", rendered))
    assert len(placeholders) >= 3, rendered
    # And each names the kind it stands for, so a permutation across kinds is a
    # difference rather than a relabelling.
    assert {"<minted-corr-0>", "<minted-enr-0>", "<minted-op-0>"} <= placeholders, placeholders
    assert scene.source.source_id in rendered, "a supplied identifier was masked"
    assert not _identifiers(json.loads(rendered)) - supplied, "an identifier escaped the mask"


def test_the_mask_does_not_absorb_a_permutation_of_two_identifiers(
    staged: tuple[Scene, KnowledgeRecord],
) -> None:
    """The hole an independent review found, planted here so it stays closed.

    One transport is made to return the correlation identifier where the
    operation identifier belongs and vice versa. Under the purely positional
    mask this file first shipped, the two renderings were byte-identical — the
    swap also swapped the order of first appearance — and the entire tier passed
    while a transport was returning an operation identifier as a correlation
    identifier. Keying the placeholder on the kind is what makes the exchange a
    difference, and this is what says so.
    """
    scene, record = staged
    request = document(
        Capability.SOURCES_ENROLL,
        scene.principal.principal_id,
        payloads_for(scene, record)[Capability.SOURCES_ENROLL],
    )
    answers = answers_for(scene, Capability.SOURCES_ENROLL.value, request)
    honest = answers["http"].document
    assert honest["correlation_id"] != honest["result"]["operation_id"]

    swapped = deepcopy(honest)
    swapped["correlation_id"] = honest["result"]["operation_id"]
    swapped["result"]["operation_id"] = honest["correlation_id"]
    swapped["error"] = None

    supplied = _identifiers(request)
    assert masked(swapped, supplied) != masked(honest, supplied), (
        "the mask absorbed a permutation: an operation identifier was returned "
        "as a correlation identifier and the rendering did not change"
    )


def test_the_answer_comparison_would_have_seen_a_difference(
    staged: tuple[Scene, KnowledgeRecord],
) -> None:
    """Guard `assert_same_answer`: one that compared nothing would always pass.

    A result and a denial for the same capability must be reported as different.
    Without this, an assertion that masked too much would report agreement
    between an answer and a refusal.
    """
    scene, _record = staged
    allowed = document(Capability.CAPABILITIES_GET, scene.principal.principal_id, {})
    denied = document(
        Capability.CAPABILITIES_GET,
        scene.principal.principal_id,
        {},
        purpose=a_forbidden_purpose(Capability.CAPABILITIES_GET),
    )
    permitted = answers_for(scene, Capability.CAPABILITIES_GET.value, allowed)
    refused = answers_for(scene, Capability.CAPABILITIES_GET.value, denied)
    mixed = {"allowed": permitted["http"], "denied": refused["mcp"]}
    with pytest.raises(AssertionError):
        assert_same_answer(mixed, allowed, "a control")


#: Requests no transport should be able to answer, and the code each is. The
#: five `P05-SPEC-AC-002` refusals have their own file; these are the ones a
#: *transport* is most able to get wrong, because each is a shape rather than a
#: policy.
REFUSALS: tuple[tuple[str, str, ErrorCode], ...] = (
    ("an unknown capability", "sources.destroy", ErrorCode.INVALID_REQUEST),
    ("no envelope at all", Capability.CAPABILITIES_GET.value, ErrorCode.INVALID_REQUEST),
    ("an unknown payload field", Capability.SOURCES_LIST.value, ErrorCode.INVALID_REQUEST),
    ("an unknown envelope field", Capability.SOURCES_LIST.value, ErrorCode.INVALID_REQUEST),
    ("a malformed identifier", Capability.SOURCES_LIST.value, ErrorCode.INVALID_REQUEST),
    ("two subjects at once", Capability.SOURCES_STATUS.value, ErrorCode.INVALID_REQUEST),
    (
        "a representation that is not one",
        Capability.SOURCES_FETCH.value,
        ErrorCode.INVALID_REQUEST,
    ),
    ("a page size of zero", Capability.SOURCES_LIST.value, ErrorCode.INVALID_REQUEST),
    (
        "an oversized corrected review value",
        Capability.REVIEW_DECIDE.value,
        ErrorCode.INVALID_REQUEST,
    ),
    ("a scope the principal does not hold", Capability.SOURCES_LIST.value, ErrorCode.DENIED),
)


def refusal_requests(scene: Scene) -> dict[str, dict[str, Any] | None]:
    """The document for each named refusal above."""
    principal_id = scene.principal.principal_id
    source_id = scene.source.source_id
    unknown_envelope = document(Capability.SOURCES_LIST, principal_id, {"source_id": source_id})
    unknown_envelope["not_a_field"] = "x"
    return {
        "an unknown capability": document(Capability.SOURCES_LIST, principal_id, {}),
        "no envelope at all": {},
        "an unknown payload field": document(
            Capability.SOURCES_LIST, principal_id, {"source_id": source_id, "nope": 1}
        ),
        "an unknown envelope field": unknown_envelope,
        "a malformed identifier": document(
            Capability.SOURCES_LIST, principal_id, {"source_id": "not-an-identifier"}
        ),
        "two subjects at once": document(
            Capability.SOURCES_STATUS,
            principal_id,
            {"source_id": source_id, "enrollment_id": scene.enrollment.enrollment_id},
        ),
        "a representation that is not one": document(
            Capability.SOURCES_FETCH,
            principal_id,
            {
                "source_id": source_id,
                "source_object_id": scene.markdown.source_object_id,
                "representation": "raw_everything",
            },
        ),
        "a page size of zero": document(
            Capability.SOURCES_LIST, principal_id, {"source_id": source_id, "page_size": 0}
        ),
        "an oversized corrected review value": document(
            Capability.REVIEW_DECIDE,
            principal_id,
            {
                "review_case_id": staged_review_case(scene).review_case_id,
                "expected_review_version": 0,
                "disposition": "correct_and_accept",
                "corrected_value": CORRECTED_VALUE_MARKER + "x" * MAX_NORMALIZED_VALUE_CHARACTERS,
            },
        ),
        "a scope the principal does not hold": document(
            Capability.SOURCES_LIST, principal_id, {"source_id": issue_identifier(IdKind.SOURCE)}
        ),
    }


@pytest.mark.parametrize(("name", "capability", "code"), REFUSALS, ids=lambda value: str(value))
def test_every_refusal_is_the_same_refusal_over_all_three_transports(
    name: str, capability: str, code: ErrorCode, staged: tuple[Scene, KnowledgeRecord]
) -> None:
    """`SPEC-AC-001`'s errors half. A refusal is an answer and must not differ either."""
    scene, _record = staged
    request = refusal_requests(scene)[name]
    answers = answers_for(scene, capability, request)
    assert all(answer.failed for answer in answers.values()), answers
    for transport, answer in answers.items():
        error = answer.document.get("error") or answer.document
        assert error["code"] == code.value, f"{transport} answered {error['code']} for {name}"
        if name == "an oversized corrected review value":
            assert CORRECTED_VALUE_MARKER not in answer.rendered
            assert CORRECTED_VALUE_MARKER not in json.dumps(answer.document)
    assert_same_answer(answers, request, name)


#: A value no closed vocabulary holds. It must never reach a refusal: the list a
#: refusal carries is the vocabulary's, not the request's.
REJECTED_VOCABULARY_MARKER = "zz_rejected_vocabulary_marker"


def _closed_vocabulary_refusals(scene: Scene) -> dict[str, tuple[Capability, dict[str, Any]]]:
    """One out-of-vocabulary request per plane, each refused for one field."""
    marker = REJECTED_VOCABULARY_MARKER
    return {
        "tasks": (Capability.TASKS_LIST, {"priority": marker}),
        "commitments": (Capability.COMMITMENTS_LIST, {"direction": marker}),
        "reports": (
            Capability.REPORTS_LIST,
            {"cycle_run_id": issue_identifier(IdKind.INTELLIGENCE_CYCLE_RUN), "stage": marker},
        ),
        "constraints": (
            Capability.CONSTRAINTS_LIST,
            {"project_id": scene.constraint_project_id, "scope": marker},
        ),
        "entities": (
            Capability.ENTITIES_GRAPH,
            {"focus_entity_id": issue_identifier(IdKind.ENTITY), "relationship_types": [marker]},
        ),
        "record_events": (Capability.RECORD_EVENTS_LIST, {"record_families": [marker]}),
        "captures": (
            Capability.CAPTURE_CREATE,
            {
                "text": "a synthetic note",
                "idempotency_key": "parity-vocabulary-0001",
                "capture_kind": marker,
            },
        ),
        "context": (
            Capability.CONTEXT_PREPARE,
            {"query": "revenue", "requested_planes": [marker]},
        ),
    }


#: The field each refusal above names, and the vocabulary it must list.
CLOSED_VOCABULARY_EXPECTATIONS: dict[str, tuple[str, type[StrEnum]]] = {
    "tasks": ("priority", TaskPriority),
    "commitments": ("selector", CommitmentDirection),
    "reports": ("stage", IntelligenceStage),
    "constraints": ("selector", ConstraintListScope),
    "entities": ("relationship_types", EntityRelationshipType),
    "record_events": ("record_families", RecordEventFamily),
    "captures": ("capture_kind", CaptureKind),
    "context": ("requested_planes", ContextPlane),
}


@pytest.mark.parametrize("plane", sorted(CLOSED_VOCABULARY_EXPECTATIONS))
def test_a_closed_vocabulary_refusal_lists_the_acceptable_values_over_all_three_transports(
    plane: str, staged: tuple[Scene, KnowledgeRecord]
) -> None:
    """R3: every transport carries the vocabulary of the rejected field, and only it.

    Eight planes, reached through both the explicit route (a vocabulary helper
    hands its enum over) and the static table (`entities` and `record_events`
    refuse in the command or the plane, naming only the detail). One renderer
    serves all three transports, so the answers must also be the same answer.
    """
    scene, _record = staged
    capability, payload = _closed_vocabulary_refusals(scene)[plane]
    detail, vocabulary = CLOSED_VOCABULARY_EXPECTATIONS[plane]
    request = document(capability, scene.principal.principal_id, payload)
    answers = answers_for(scene, capability.value, request)
    for transport, answer in answers.items():
        assert answer.failed, f"{transport} accepted {plane}"
        error = answer.document.get("error") or answer.document
        assert error["code"] == ErrorCode.INVALID_REQUEST.value, (transport, error)
        assert error["safe_details"] == [detail], (transport, error)
        assert error["allowed_values"] == [
            {
                "detail": detail,
                "values": [member.value for member in vocabulary],
                "truncated": False,
            }
        ], (transport, error)
        assert REJECTED_VOCABULARY_MARKER not in answer.rendered, transport
        assert REJECTED_VOCABULARY_MARKER not in json.dumps(answer.document), transport
    assert_same_answer(answers, request, plane)


def test_an_unregistered_report_kind_lists_only_the_principals_kinds_over_all_three_transports(
    staged: tuple[Scene, KnowledgeRecord],
) -> None:
    """R2/R3: the per-Principal kind list, the same on every transport, and only its own.

    The acting Principal's client kind is listed beside the built-ins; another
    Principal's kind, staged in the same world, is never listed and never echoed.
    """
    scene, _record = staged
    when = datetime(2026, 10, 11, 12, tzinfo=UTC)
    store = scene.world.intelligence
    store.insert_report_type(
        scene.principal.principal_id,
        ReportTypeDefinition(
            artifact_kind="parity_own_scan",
            stage=IntelligenceStage.COLLECTOR,
            description="The acting Principal's own kind.",
            origin=ReportTypeOrigin.CLIENT,
        ),
        created_at=when,
    )
    store.insert_report_type(
        issue_identifier(IdKind.PRINCIPAL),
        ReportTypeDefinition(
            artifact_kind="zz_foreign_parity_kind",
            stage=IntelligenceStage.COLLECTOR,
            description="Another Principal's kind.",
            origin=ReportTypeOrigin.CLIENT,
        ),
        created_at=when,
    )
    request = document(
        Capability.REPORTS_LIST,
        scene.principal.principal_id,
        {"stage": "collector", "artifact_kind": REJECTED_VOCABULARY_MARKER},
    )
    answers = answers_for(scene, Capability.REPORTS_LIST.value, request)
    for transport, answer in answers.items():
        assert answer.failed, transport
        error = answer.document.get("error") or answer.document
        assert error["code"] == ErrorCode.INVALID_REQUEST.value, (transport, error)
        assert error["safe_details"] == ["artifact_kind"], (transport, error)
        assert error["allowed_values"] == [
            {
                "detail": "artifact_kind",
                "values": ["collector_candidates", "parity_own_scan"],
                "truncated": False,
            }
        ], (transport, error)
        for leaked in (REJECTED_VOCABULARY_MARKER, "zz_foreign_parity_kind"):
            assert leaked not in answer.rendered, (transport, leaked)
            assert leaked not in json.dumps(answer.document), (transport, leaked)
    assert_same_answer(answers, request, "unregistered report kind")


def test_an_unknown_purpose_lists_the_permitted_purposes_over_all_three_transports(
    staged: tuple[Scene, KnowledgeRecord],
) -> None:
    """R3: an envelope `purpose` outside `Purpose` names `purpose` and the capability's own."""
    scene, _record = staged
    for capability, permitted in (
        (Capability.REPORTS_TYPES_CREATE, ["report_authoring"]),
        (Capability.REPORTS_TYPES_LIST, ["report_read"]),
    ):
        request = document(capability, scene.principal.principal_id, {})
        request["purpose"] = REJECTED_VOCABULARY_MARKER
        answers = answers_for(scene, capability.value, request)
        for transport, answer in answers.items():
            assert answer.failed, transport
            error = answer.document.get("error") or answer.document
            assert error["code"] == ErrorCode.INVALID_REQUEST.value, (transport, error)
            assert error["safe_details"] == ["purpose"], (transport, error)
            assert error["allowed_values"] == [
                {"detail": "purpose", "values": permitted, "truncated": False}
            ], (transport, error)
            assert REJECTED_VOCABULARY_MARKER not in answer.rendered, transport
        assert_same_answer(answers, request, f"unknown purpose for {capability.value}")


def test_largest_corrected_review_value_is_accepted_with_transport_parity(
    staged: tuple[Scene, KnowledgeRecord],
) -> None:
    scene, _record = staged
    case = staged_review_case(scene)
    request = document(
        Capability.REVIEW_DECIDE,
        scene.principal.principal_id,
        {
            "review_case_id": case.review_case_id,
            "expected_review_version": 0,
            "disposition": "correct_and_accept",
            "corrected_value": "x" * MAX_NORMALIZED_VALUE_CHARACTERS,
        },
    )
    answers = answers_for(scene, Capability.REVIEW_DECIDE.value, request)
    assert all(not answer.failed for answer in answers.values()), answers
    assert_same_answer(answers, request, "largest corrected review value")


# ---- the one request ceiling -------------------------------------------------


def test_the_request_ceiling_admits_the_largest_request_the_contract_allows() -> None:
    """The derivation, checked against real values rather than trusted.

    Written by WP-4B2a against `adapters/http/app.py` and moved here with the
    constant, unchanged: `MAX_REQUEST_BYTES` restates a bound that is private to
    `domain.common.identifiers`, and a restated constant is a claim. This builds
    an enrollment at the domain's own ceiling — the largest request the contract
    can express — and requires it to fit.

    It belongs beside the parity matrix now because the number is no longer any
    one transport's: it is derived from the contract and all three enforce it.
    """
    longest = make_identifier(IdKind.SOURCE_OBJECT, "a" * 64)
    request = {
        "request_id": "r" * 128,
        "purpose": Purpose.BOUNDED_ENROLLMENT.value,
        "principal_id": issue_identifier(IdKind.PRINCIPAL),
        "requested_at": "2026-08-02T12:00:00Z",
        "payload": {
            "source_id": issue_identifier(IdKind.SOURCE),
            "idempotency_key": "k" * 128,
            "media_types": [f"application/{'x' * 100}" for _ in range(32)],
            "object_ids": [longest for _ in range(MAX_ENROLLMENT_ITEMS)],
        },
    }
    encoded = len(json.dumps(request).encode())
    assert encoded <= MAX_REQUEST_BYTES, (
        f"the largest request the contract allows is {encoded} bytes and the "
        f"transports admit {MAX_REQUEST_BYTES}"
    )
    # And not wastefully larger: a ceiling far above the worst case would bound
    # nothing in practice.
    assert 2 * encoded > MAX_REQUEST_BYTES


def _worst_case_write_text(text_bytes: int) -> dict[str, Any]:
    """`files.write_text` with every field at its bound in its costliest escape.

    The text is C0 controls (one UTF-8 byte, six `ensure_ascii` JSON bytes); the
    path is 16 components of 127 two-byte characters and a `"` (255 bytes each,
    4,095 in all, three JSON bytes per byte); the free-form strings are astral
    characters, a 12-byte surrogate pair each, at their character bounds.
    """
    astral = "\U0010ffff"
    return {
        "request_id": astral * 128,
        "purpose": Purpose.FILE_WORKSPACE_AUTHORING.value,
        "principal_id": make_identifier(IdKind.PRINCIPAL, "a" * 64),
        "requested_at": "2026-08-02T12:00:00.000000+00:00",
        "payload": {
            "workspace_id": astral * 64,
            "path": "/".join(["é" * 127 + '"'] * 16),
            "text": "\x00" * text_bytes,
            "idempotency_key": astral * 128,
            "expected_version": "fv1_" + "a" * 64,
        },
    }


def test_files_write_text_at_its_advertised_limit_fits_every_transport() -> None:
    """Files-workspace contract section 8 (trim T13): the advertised bound is reachable.

    At exactly `MAX_WRITE_TEXT_BYTES` the worst-case request passes the MCP and
    CLI re-encoding bound, the HTTP declared-length bound, the remote MCP body
    bound (direct tool and compact facade, as JSON-RPC) and `normalize`; one
    byte more still passes every transport and is refused by the command,
    naming `text`, rather than by an unnamed transport refusal.
    """
    capability = Capability.FILES_WRITE_TEXT.value
    for size in (MAX_WRITE_TEXT_BYTES, MAX_WRITE_TEXT_BYTES + 1):
        request = _worst_case_write_text(size)
        assert len(request["payload"]["path"].encode()) == 4095
        encoded = json.dumps(request).encode()
        assert len(encoded) <= MAX_REQUEST_BYTES, (size, len(encoded))
        assert mcp_module._document(request) is request
        assert cli_module._bounded(request) is request
        declared = SimpleNamespace(headers={"content-length": str(len(encoded))})
        assert http_module._declared_length(declared) == len(encoded)  # type: ignore[arg-type]
        remote_payload = {
            key: value for key, value in request["payload"].items() if key != "idempotency_key"
        }
        for arguments in (
            {"payload": remote_payload},
            {"capability": capability, "arguments": {"payload": remote_payload}},
        ):
            body = {
                "jsonrpc": "2.0",
                "id": "\U0010ffff" * 64,
                "method": "tools/call",
                "params": {"name": capability, "arguments": arguments},
            }
            assert len(json.dumps(body).encode()) <= MAX_REQUEST_BYTES, size
        if size == MAX_WRITE_TEXT_BYTES:
            normalize(capability, request)
        else:
            with pytest.raises(InvalidRequestError) as refused:
                normalize(capability, request)
            assert refused.value.safe_details == (SafeDetail.TOO_LARGE, SafeDetail.TEXT)


def test_the_ceiling_belongs_to_the_normalisation_and_not_to_a_transport() -> None:
    """One number, read from one module, by all three.

    The structural half of the move. A transport that reintroduced a ceiling of
    its own — a literal, or an import from a sibling transport — would still
    pass the derivation above while the three drifted apart, which is exactly
    what `SPEC-AC-001` is about. So the rule is where the name comes from: only
    `adapters/normalization.py` may define it, and every transport that bounds a
    request must import it from there.

    It also removes a structural falsehood. While the constant lived in
    `adapters/http/app.py`, `adapters/mcp` and `adapters/cli` imported it from
    there, which said that deleting the HTTP transport would break the other
    two. It would not have.
    """
    defining = [
        path
        for path in sorted(ADAPTERS.rglob("*.py"))
        if re.search(r"^MAX_REQUEST_BYTES\s*[:=]", path.read_text(encoding="utf-8"), re.M)
    ]
    assert defining == [ADAPTERS / "normalization.py"], (
        f"MAX_REQUEST_BYTES is defined in {[p.name for p in defining]}; the bound is "
        "derived from the contract and has one home"
    )
    bounding = [
        path
        for path in _transport_modules()
        if "MAX_REQUEST_BYTES" in path.read_text(encoding="utf-8")
    ]
    assert len(bounding) == 5, f"only {[p.name for p in bounding]} bound a request"
    for path in bounding:
        source = path.read_text(encoding="utf-8")
        assert "from my_pa.adapters.normalization import" in source, path.name
        assert "adapters.http" not in source, (
            f"{path.relative_to(PACKAGE)} takes a bound from another transport"
        )


def test_no_transport_reaches_into_another_transport() -> None:
    """The general form of the same rule, so the next shared value cannot repeat it.

    `adapters/http`, `adapters/mcp`, and `adapters/cli` are siblings. Anything
    two of them need is either the application's or `normalization.py`'s; one
    importing another is a dependency that says the wrong thing about what can
    be removed.
    """
    for path in _transport_modules():
        subtree = path.relative_to(ADAPTERS).parts[0]
        for other in TRANSPORT_NAMES - {subtree}:
            assert f"my_pa.adapters.{other}" not in path.read_text(encoding="utf-8"), (
                f"{path.relative_to(PACKAGE)} imports the {other} transport"
            )


def test_the_cli_offers_every_option_the_harness_sends() -> None:
    """The parity harness sends every envelope field the CLI accepts.

    Without this, a field the CLI grew would be untested by every comparison in
    this file while all of them stayed green — the request would simply never
    carry it.
    """
    parser = cli_module.build_parser()
    declared = {
        action.option_strings[0]
        for action in parser._actions
        if action.option_strings and action.option_strings[0] not in {"-h", "--help"}
    }
    covered = set(CLI_OPTIONS.values()) | set(CLI_SCOPE_OPTIONS.values()) | {"--payload"}
    assert declared == covered, f"the harness and the CLI disagree on {sorted(declared ^ covered)}"


def test_the_cli_accepts_every_envelope_field_the_contract_declares() -> None:
    """There is no request HTTP can express and the CLI cannot.

    `capability` is the positional argument, which is the same position an HTTP
    path segment and an MCP tool name occupy. Everything else is an option.
    """
    supplied = set(CLI_OPTIONS) | {"scope"}
    assert supplied == set(RequestMetadata.model_fields) - {"capability"}
    scope = RequestMetadata.model_fields["scope"].annotation
    assert scope is not None
    assert set(CLI_SCOPE_OPTIONS) == set(scope.model_fields)


def test_the_world_is_copied_per_transport(staged: tuple[Scene, KnowledgeRecord]) -> None:
    """Guard `answers_for`: a shared world would make the second caller a retry.

    Stated as the thing that would go wrong rather than as an implementation
    detail — with one world, `sources.enroll` answers `created: true` once and
    `created: false` twice, which is the application being right and the
    comparison being about ordering.
    """
    scene, record = staged
    before = len(scene.world.enrollments)
    request = document(
        Capability.SOURCES_ENROLL,
        scene.principal.principal_id,
        payloads_for(scene, record)[Capability.SOURCES_ENROLL],
    )
    answers = answers_for(scene, Capability.SOURCES_ENROLL.value, request)
    assert len(scene.world.enrollments) == before, "a transport wrote into the shared world"
    for name, answer in answers.items():
        assert answer.document["result"]["created"] is True, f"{name} saw another's enrollment"
        assert answer.document["result"]["operation_id"], f"{name} queued nothing"


def test_every_transport_answers_a_world_that_is_not_empty(
    staged: tuple[Scene, KnowledgeRecord],
) -> None:
    """Guard the matrix: 109 capabilities answered from an empty world prove little."""
    scene, record = staged
    assert scene.world.enrollments and scene.world.records
    assert set(payloads_for(scene, record)) == set(IMPLEMENTED_CAPABILITIES)
    assert scene.world.sources and scene.world.objects


def test_declared_unwired_capabilities_stay_separate_from_positive_parity(
    staged: tuple[Scene, KnowledgeRecord],
) -> None:
    """No declared name is unwired now, and the separation still holds vacuously.

    `PC-CM-RUN01-WP07` wired `constraints.create_published`, the last member
    this set held. The set equality below is the load-bearing claim and is not
    vacuous: it asserts that *every* declared capability has a handler, which is
    a stronger statement than the one this test made while a name was missing.
    The three loops over the set are kept rather than deleted, so a future
    package that declares a name ahead of wiring it gets these rules for free.
    """
    from my_pa.adapters.mcp import TOOLS
    from my_pa.adapters.normalization import _BUILDERS
    from my_pa.application.errors import UnsupportedError

    assert set(Capability) - set(_HANDLERS) == FUTURE_CAPABILITIES
    assert len(IMPLEMENTED_CAPABILITIES) == len(Capability) - len(FUTURE_CAPABILITIES)
    assert set(_BUILDERS) == set(IMPLEMENTED_CAPABILITIES)
    assert {Capability(tool.name) for tool in TOOLS} == set(IMPLEMENTED_CAPABILITIES)

    manifest = build_capability_manifest(implemented=frozenset(_HANDLERS), limits=DEFAULT_LIMITS)
    availability = {status.name: status.availability.value for status in manifest.capabilities}
    assert {availability[capability] for capability in FUTURE_CAPABILITIES} <= {"not_implemented"}

    scene, _record = staged
    for capability in FUTURE_CAPABILITIES:
        with pytest.raises(UnsupportedError):
            normalize(
                capability.value,
                document(capability, scene.principal.principal_id, {}),
            )
