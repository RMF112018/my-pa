"""WP-KC-04/05: admit `context.prepare` and create insert-only context-run tables.

Two revisions. `8a1c4e7b2d90` widens the audited vocabulary; `9b2d5f8c3e01`
creates `knowledge.context_runs` / `context_run_items`. Neither is the head.
Neither imports a domain enum (`D-69`) or `tables.py` (`D-48`).
"""

from __future__ import annotations

import io
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, text
from sqlalchemy.exc import IntegrityError
from tests.pins import ALEMBIC_REVISION_COUNT
from tests.schema.files_workspace_vocabulary_contract import FILES_CAPABILITIES, FILES_PURPOSES
from tests.schema.knowledge_schema_ahead_contract import GAP_ROWS, admitted_ahead
from tests.schema.lineage_schema_ahead_contract import lineage_admitted_ahead
from tests.schema.vocabulary_admissions import admitted_ahead_of_the_domain

from my_pa.domain.capture.submission import CaptureTransport
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.context.prepared import (
    ContextPlane,
    EvidenceLifecycle,
    RetrievalMode,
    SourceAuthorityClass,
)
from my_pa.domain.identity.operation import Capability, NativeSourceCapability
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.database.engine import create_database_engine

ROOT: Final = Path(__file__).resolve().parents[2]
DISPOSABLE_DATABASE: Final = "my_pa_context_prepare_migration_test"
SCHEMA: Final = "knowledge"

VOCABULARY_REVISION: Final = "8a1c4e7b2d90"
TABLE_REVISION: Final = "9b2d5f8c3e01"
PREVIOUS: Final = "7c2e9b4a1d80"

CAPABILITIES_ADDED: Final[frozenset[str]] = frozenset({"context.prepare"})
PURPOSES_ADDED: Final[frozenset[str]] = frozenset({"context_preparation"})

WHEN: Final = datetime(2026, 8, 15, 12, 0, tzinfo=UTC)

_CONSTRAINT: Final = text(
    "SELECT pg_get_constraintdef(c.oid) FROM pg_constraint c "
    "JOIN pg_class t ON t.oid = c.conrelid "
    "JOIN pg_namespace n ON n.oid = t.relnamespace "
    "WHERE n.nspname = :schema AND t.relname = :table AND c.conname = :name"
)

_AUDIT_INSERT: Final = text(
    "INSERT INTO knowledge.audit_events (audit_id, correlation_id, principal_id, "
    " capability, purpose, outcome, policy_version, scope_source_id_count, recorded_at) "
    "VALUES (:audit, :correlation, :principal, :capability, :purpose, "
    " 'allowed', 'policy-v1', 0, :at)"
)


def _administer(maintenance: Engine, *statements: object) -> None:
    with maintenance.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        for statement in statements:
            connection.execute(statement)  # type: ignore[arg-type]


def _config() -> Config:
    return Config(str(ROOT / "alembic.ini"), output_buffer=io.StringIO())


def _revision_source(revision: str) -> str:
    matches = [
        path for path in (ROOT / "migrations" / "versions").glob("*.py") if revision in path.name
    ]
    assert len(matches) == 1, f"{revision} names {len(matches)} revision files"
    return matches[0].read_text(encoding="utf-8")


def _frozen_literals(constant: str, *, revision: str = VOCABULARY_REVISION) -> frozenset[str]:
    source = _revision_source(revision)
    start = source.index(f"{constant}: Final = (")
    end = source.index("\n)", start)
    return frozenset(re.findall(r"'([^']+)'", source[start:end]))


def _admitted(engine: Engine, constraint: str) -> frozenset[str]:
    with engine.connect() as connection:
        definition = connection.execute(
            _CONSTRAINT, {"schema": SCHEMA, "table": "audit_events", "name": constraint}
        ).scalar_one()
    return frozenset(re.findall(r"'([^']+)'::text", str(definition)))


def _item_admitted(engine: Engine, constraint: str) -> frozenset[str]:
    """The literal of one `context_run_items` CHECK, read back from `pg_constraint`."""
    with engine.connect() as connection:
        definition = connection.execute(
            _CONSTRAINT, {"schema": SCHEMA, "table": "context_run_items", "name": constraint}
        ).scalar_one()
    return frozenset(re.findall(r"'([^']+)'::text", str(definition)))


def _tables(engine: Engine) -> set[str]:
    with engine.connect() as connection:
        return set(
            connection.execute(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = :schema AND table_type = 'BASE TABLE'"
                ),
                {"schema": SCHEMA},
            ).scalars()
        )


def _record(engine: Engine, capability: str, purpose: str) -> None:
    with engine.begin() as connection:
        connection.execute(
            _AUDIT_INSERT,
            {
                "audit": issue_identifier(IdKind.AUDIT),
                "correlation": issue_identifier(IdKind.CORRELATION),
                "principal": issue_identifier(IdKind.PRINCIPAL),
                "capability": capability,
                "purpose": purpose,
                "at": WHEN,
            },
        )


def test_the_chain_has_one_head_and_these_revisions_are_in_order() -> None:
    script = ScriptDirectory.from_config(_config())
    assert VOCABULARY_REVISION in {entry.revision for entry in script.walk_revisions()}
    assert TABLE_REVISION in {entry.revision for entry in script.walk_revisions()}
    assert script.get_revision(VOCABULARY_REVISION).down_revision == PREVIOUS
    assert script.get_revision(TABLE_REVISION).down_revision == VOCABULARY_REVISION
    # 79 since `7e114f822af2` (RI-ENT-WP-02) added the entity_names/
    # entity_organization_profiles migration on top of this chain; 80 since
    # `441b071bf37b` (RI-ENT-WP-03) added the entity_addresses/
    # entity_communication_methods migration on top of that; 81 since
    # `f5b06925857e` (RI-ENT-WP-04) added the entity_project_participations/
    # taxonomy migration on top of that; 82 since `17149a48fa30`
    # (RI-ENT-WP-05) added the entity_person_organization_affiliations
    # migration on top of that; 83 since `8dc3619891bb` (RI-ENT-WP-06a)
    # added the entity_relationship_types taxonomy migration on top of that;
    # 84 since `9a3f6c1e8d24` (RI-ENT-WP-06b) widened the identity-correction
    # family vocabulary on top of that; 85 since `1cda4d536268`
    # (RI-ENT-WP-07) added the entity_assertions/entity_assertion_evidence
    # migration on top of that; 86 since `c99cd8ed8d1c` (commit `37ead78`,
    # RI-ENT-WP-08's blocker-clearing pass) renamed the seeded
    # entity_relationship_types row `design_coordinates_with` to
    # `design_coordination_with` on top of that; 87 since `2c00c9ac64bc`
    # (UI-IMP-WP02) added WebAuthn credential, challenge, recovery-code, and
    # opaque session tables on top of that; 88 since `16f05c46b8c3`
    # (RI-ENT-WP-10/11) widened three closed-set CHECKs --
    # `audit_events.capability_is_known` 115 -> 135,
    # `entity_mutation_events.a_mutated_record_family_is_known` 6 -> 11 and
    # `entity_proposals.an_accepted_proposal_record_family_is_known` 6 -> 11 --
    # for RI-ENT-WP-10's five entity reads and RI-ENT-WP-11's fifteen entity
    # mutation contracts on top of that, creating and altering no table; 89
    # since `b8e4d1a6c073` (RI-ENT-WP-12) backfilled one `display`-typed
    # `entity_names` row per active `entities` row on top of that, re-parented
    # from `c99cd8ed8d1c` onto `16f05c46b8c3` so the chain keeps one head
    # (RULING-M11); 91 since `6a2f9d1c4b80` added the GoodNotes pull schema on
    # top of that -- counted on the merged tree, not derived (RULING-M2).
    # R8 adds one receipt migration on the previous 91-revision chain.
    assert len(list((ROOT / "migrations" / "versions").glob("*.py"))) == ALEMBIC_REVISION_COUNT


def test_the_frozen_literals_are_the_domain_at_head() -> None:
    admitted = _frozen_literals("_CAPABILITIES_AT_THIS_REVISION")
    declared = {member.value for member in Capability} | {
        member.value for member in NativeSourceCapability
    }
    assert admitted <= declared
    purposes = _frozen_literals("_PURPOSES_AT_THIS_REVISION")
    assert purposes <= {member.value for member in Purpose}
    assert admitted - _frozen_literals("_CAPABILITIES_BEFORE_THIS_REVISION") == CAPABILITIES_ADDED
    assert purposes - _frozen_literals("_PURPOSES_BEFORE_THIS_REVISION") == PURPOSES_ADDED
    source = _revision_source(VOCABULARY_REVISION)
    for constant in (
        "_CAPABILITIES_AT_THIS_REVISION",
        "_CAPABILITIES_BEFORE_THIS_REVISION",
        "_PURPOSES_AT_THIS_REVISION",
        "_PURPOSES_BEFORE_THIS_REVISION",
    ):
        start = source.index(f"{constant}: Final = (")
        end = source.index("\n)", start)
        names = re.findall(r"'([^']+)'", source[start:end])
        assert names == sorted(names), f"{constant} is not in sorted order"


#: KLP-WP-06: the plane and authority class the single Knowledge revision
#: (ALTERs A4/A5) admitted -- never this table revision.
KNOWLEDGE_REVISION_PLANES: Final = GAP_ROWS["wp02"]["context_plane"]
KNOWLEDGE_REVISION_AUTHORITIES: Final = GAP_ROWS["wp02"]["source_authority_class"]


#: WP-PDI-6: the plane and authority class `e2a7c4f9b1d6` admitted -- never this
#: table revision. KLP owner sign-off: approved by the owner 2026-12-13 (recorded
#: on the coordination board).
PDI_CONTEXT_LITERALS: Final = frozenset({"project_document", "project_document_capture"})


def test_the_table_revision_freezes_transport_and_plane_literals() -> None:
    source = _revision_source(TABLE_REVISION)
    assert "CHECK (transport IN ('local', 'remote_client'))" in source
    later = KNOWLEDGE_REVISION_PLANES | KNOWLEDGE_REVISION_AUTHORITIES | PDI_CONTEXT_LITERALS
    members = (
        *CaptureTransport,
        *ContextPlane,
        *RetrievalMode,
        *SourceAuthorityClass,
        *EvidenceLifecycle,
    )
    for member in members:
        if member.value in later:
            # Declared by KLP-WP-06 or WP-PDI-6; the 2026-08-15 literal stays frozen.
            assert f"'{member.value}'" not in source
        else:
            assert f"'{member.value}'" in source
    assert {member.value for member in ContextPlane} >= KNOWLEDGE_REVISION_PLANES
    assert {member.value for member in SourceAuthorityClass} >= KNOWLEDGE_REVISION_AUTHORITIES


def test_the_revisions_read_no_enum_and_no_tables_module() -> None:
    for revision in (VOCABULARY_REVISION, TABLE_REVISION):
        source = _revision_source(revision)
        assert "my_pa.domain" not in source
        assert "infrastructure.persistence.tables" not in source
        for forbidden in ("Capability", "Purpose"):
            assert f"import {forbidden}" not in source


def test_context_run_ddl_stores_no_query_or_excerpt_text() -> None:
    source = _revision_source(TABLE_REVISION)
    assert "query_fingerprint" in source
    assert "excerpt_sha256" in source
    assert "conversation_context" not in source
    assert "query text" not in source
    assert "excerpt text" not in source


@pytest.mark.database
def test_the_revisions_run_empty_to_head_and_prior_to_head(disposable_database: str) -> None:
    """Empty to head, and the previous head to this pair and back."""
    engine = create_database_engine(disposable_database)
    try:
        command.upgrade(_config(), "head")
        declared = {member.value for member in Capability} | {
            member.value for member in NativeSourceCapability
        }
        assert _admitted(engine, "capability_is_known") == declared | (
            admitted_ahead("capability")
            | lineage_admitted_ahead("capability")
            | FILES_CAPABILITIES
            | admitted_ahead_of_the_domain("capability")
        )
        assert _admitted(engine, "purpose_is_known") == {member.value for member in Purpose} | (
            admitted_ahead("purpose")
            | lineage_admitted_ahead("purpose")
            | FILES_PURPOSES
            | admitted_ahead_of_the_domain("purpose")
        )
        assert {"context_runs", "context_run_items"} <= _tables(engine)
        # KLP-AC-109 / 132: at head the context item CHECKs equal the domain
        # union the current gap row (empty at wp06).
        assert _item_admitted(engine, "context_run_item_plane_is_known") == {
            member.value for member in ContextPlane
        } | admitted_ahead("context_plane")
        assert _item_admitted(engine, "context_run_item_authority_is_known") == {
            member.value for member in SourceAuthorityClass
        } | admitted_ahead("source_authority_class")

        command.downgrade(_config(), PREVIOUS)
        assert "context_runs" not in _tables(engine)
        assert "context_run_items" not in _tables(engine)
        with pytest.raises(IntegrityError):
            _record(engine, "context.prepare", "capture_review")
        with pytest.raises(IntegrityError):
            _record(engine, "capture.create", "context_preparation")

        command.upgrade(_config(), VOCABULARY_REVISION)
        assert "context_runs" not in _tables(engine)
        _record(engine, "context.prepare", "context_preparation")

        command.upgrade(_config(), "head")
        assert {"context_runs", "context_run_items"} <= _tables(engine)
        _record(engine, "context.prepare", "context_preparation")
    finally:
        engine.dispose()


@pytest.fixture
def disposable_database(empty_database_url: str) -> str:
    """Empty disposable catalog; migration tests still drive Alembic themselves."""
    return empty_database_url
