"""Synthetic owner-authorized constraint sources on the private PostgreSQL fixture."""

from __future__ import annotations

import hashlib

import pytest
from sqlalchemy import Column, Connection, Engine, MetaData, Table, insert
from sqlalchemy.schema import CreateSchema

from my_pa.application.constraint_semantic_signals import (
    ConstraintReviewBinding,
    ConstraintReviewSeed,
)
from my_pa.bootstrap.constraint_local_model import ConstraintPairGrant
from my_pa.domain.common.classification import Classification
from my_pa.domain.identity.principal import Principal, PrincipalKind
from my_pa.domain.modeling.local_model_evidence import EvidenceUnitIdentity
from my_pa.infrastructure.persistence.local_model_execution_receipts import _RECEIPTS
from my_pa.infrastructure.persistence.tables import (
    communication_messages,
    constraint_signals,
    project_constraints,
)
from tests.contract.test_local_model_execution import _GRANT


def _projection(metadata: MetaData, source: Table, fields: str) -> Table:
    # PostgreSQL fixture uses the exact canonical names, column types and SQL
    # queries, with only fields involved in these scopes and no production DDL.
    return Table(
        source.name,
        metadata,
        *(Column(name, source.c[name].type) for name in fields.split()),
        schema=source.schema,
    )


_METADATA = MetaData()
_MESSAGES = _projection(
    _METADATA,
    communication_messages,
    "message_id principal_id conversation_id search_text search_text_sha256 search_text_version "
    "text_snapshot_id text_record_ordinal source_unavailable identity_conflict",
)
_CONSTRAINTS = _projection(
    _METADATA,
    project_constraints,
    "constraint_id principal_id project_id lifecycle_state description current_update "
    "version current_revision_id",
)
_SIGNALS = _projection(
    _METADATA,
    constraint_signals,
    "signal_id principal_id project_id signal_kind item_kind item_ref state signal_source",
)
_GRANTS = Table(
    "fixture_constraint_local_grants", _METADATA, Column("principal", _MESSAGES.c.principal_id.type)
)
_SEALS = Table(
    "fixture_constraint_local_seals",
    _METADATA,
    Column("result_id", _MESSAGES.c.message_id.type),
    Column("digest", _MESSAGES.c.search_text_sha256.type),
)


@pytest.fixture(scope="module")
def composition_engine(broker_engine: Engine) -> Engine:
    with broker_engine.begin() as connection:
        for schema in {_MESSAGES.schema, _CONSTRAINTS.schema, _SIGNALS.schema} - {None}:
            connection.execute(CreateSchema(str(schema), if_not_exists=True))
        _METADATA.create_all(connection)
        _RECEIPTS.metadata.create_all(connection)
    return broker_engine


def _seed(connection: Connection, name: str) -> ConstraintPairGrant:
    variant = name.replace("-", "")
    principal = f"prn_Fixture{variant}"
    project = f"prj_Fixture{variant}"
    message_id = f"cmsg_Fixture{variant}"
    constraint_id = f"cst_Fixture{variant}"
    snapshot = f"isnap_Fixture{variant}"
    revision = f"crev_Fixture{variant}"
    mail = "Synthetic authorized window"
    digest = hashlib.sha256(mail.encode()).hexdigest()
    metadata = (
        b'{"current_update":"synthetic update","description":"synthetic scope",'
        b'"state":"identified"}'
    )
    pair = ConstraintReviewBinding(
        ConstraintReviewSeed(principal, project, message_id, digest, constraint_id),
        EvidenceUnitIdentity(
            message_id,
            snapshot + ":3:parsed-v1",
            "search-text",
            "communication.search_text",
            digest,
        ),
        EvidenceUnitIdentity(
            constraint_id,
            revision + ":4",
            "status",
            "constraint.description,current_update,lifecycle_state",
            hashlib.sha256(metadata).hexdigest(),
        ),
    )
    connection.execute(
        insert(_MESSAGES).values(
            principal_id=principal,
            message_id=message_id,
            conversation_id="fixture-conversation",
            search_text=mail,
            search_text_sha256=digest,
            search_text_version="parsed-v1",
            text_snapshot_id=snapshot,
            text_record_ordinal=3,
            source_unavailable=False,
            identity_conflict=False,
        )
    )
    connection.execute(
        insert(_CONSTRAINTS).values(
            principal_id=principal,
            constraint_id=constraint_id,
            project_id=project,
            lifecycle_state="identified",
            description="synthetic scope",
            current_update="synthetic update",
            version=4,
            current_revision_id=revision,
        )
    )
    connection.execute(
        insert(_SIGNALS).values(
            principal_id=principal,
            signal_id=f"csg_Fixture{variant}",
            project_id=project,
            signal_kind="match",
            item_kind="communication_message",
            item_ref=message_id,
            state="new",
            signal_source="rule",
        )
    )
    connection.execute(insert(_GRANTS).values(principal=principal))
    return ConstraintPairGrant(
        pair,
        _GRANT,
        Classification.SYNTHETIC_TEST,
        Principal(principal, PrincipalKind.OPERATOR, authenticated=True),
    )
