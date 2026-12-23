"""WP-NIX-7a/7c against a live server: the outline field and what the register serves.

The revision (`be18c51d7e0f`) admits `outline` as a classification value field
and nothing else; its downgrade refuses while an outline value exists and
otherwise restores the previous field set. Then the real classification pass
over the synthetic SharePoint world (`cworld`) stores each staged document's
outline, and the register serves every type and CSI code with an explicit
outcome, the path hints apart, and the outline with its locators. Synthetic.
"""

from __future__ import annotations

from typing import Any, Final

import pytest
from alembic import command
from sqlalchemy import Engine, select, text
from sqlalchemy.exc import DBAPIError

from my_pa.domain.project_documents.classification import Outcome, OutlineKind
from my_pa.infrastructure.persistence.tables import project_document_classification_values
from tests.database.test_project_document_classification import CWorld
from tests.database.test_project_document_classification import cworld as cworld
from tests.database.test_project_document_classification_migration import (
    _CLASSIFIED,
    _execute,
    _seed,
    _value,
)
from tests.database.test_project_document_classification_migration import (
    empty_engine as empty_engine,
)
from tests.database.test_project_document_extraction import xworld as xworld
from tests.database.test_project_document_native_roots import _config
from tests.database.test_project_document_native_roots import world as world
from tests.database.test_project_document_register import _all_records

pytestmark = pytest.mark.database

REVISION: Final = "be18c51d7e0f"
PARENT: Final = "ec898bdc44f6"
_OUTLINE: Final = _value(field="'outline'", rule="'outline.heading'")


def _definition(engine: Engine) -> str:
    with engine.connect() as connection:
        return str(
            connection.execute(
                text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conname = 'a_pdi_classification_field_is_known'"
                )
            ).scalar_one()
        )


@pytest.mark.migration_edge
def test_the_revision_admits_outline_only_and_restores_on_downgrade(empty_engine: Engine) -> None:
    command.upgrade(_config(), PARENT)
    _seed(empty_engine)
    _execute(empty_engine, _CLASSIFIED)
    with pytest.raises(DBAPIError, match="a_pdi_classification_field_is_known"):
        _execute(empty_engine, _OUTLINE)
    before = _definition(empty_engine)
    command.upgrade(_config(), REVISION)
    after = _definition(empty_engine)
    assert "'outline'" in after and "'outline'" not in before
    assert after.replace("'outline'::text, ", "") == before
    _execute(empty_engine, _OUTLINE)
    with pytest.raises(DBAPIError, match="a_pdi_classification_field_is_known"):
        _execute(empty_engine, _value(field="'outline_extra'"))
    with pytest.raises(DBAPIError, match="refusing to downgrade be18c51d7e0f"):
        command.downgrade(_config(), PARENT)
    assert "'outline'" in _definition(empty_engine)
    _execute(empty_engine, "DELETE FROM knowledge.project_document_classification_values")
    command.downgrade(_config(), PARENT)
    assert _definition(empty_engine) == before


def _outline_rows(engine: Engine) -> list[Any]:
    values = project_document_classification_values
    with engine.connect() as connection:
        return list(
            connection.execute(
                select(values.c.qualifier, values.c.label, values.c.method).where(
                    values.c.field == "outline"
                )
            )
        )


def test_the_pass_stores_outlines_and_the_register_serves_types_codes_and_outcomes(
    cworld: CWorld,
) -> None:
    cworld.run()
    engine, project_id = cworld.engine, cworld.x.world.project.project_id
    stored = _outline_rows(engine)
    assert stored
    assert {row.qualifier for row in stored} <= {kind.value for kind in OutlineKind}
    assert {(row.label, row.method) for row in stored} == {("captured", "lexical_rule")}
    records = _all_records(engine, project_id)
    outcomes = {outcome.value for outcome in Outcome}
    classified = [r for r in records if r["classification"]["state"] == "classified"]
    assert classified
    for record in classified:
        classification = record["classification"]
        assert classification["doc_type_outcome"] in outcomes
        assert classification["csi_outcome"] in outcomes
        types = [t["value"] for t in classification["doc_types"]]
        assert classification["doc_type"] == (types[0] if types else None)
        assert len(types) == len(set(types))
        assert not set(types) & set(classification["doc_type_path_hints"])
        if classification["content_basis"] != "content":
            assert types == [] and classification["csi_codes"] == []
        if classification["csi_outcome"] == "not_applicable":
            assert classification["csi_codes"] == []
        for entry in record["outline"]:
            assert entry["kind"] in {kind.value for kind in OutlineKind}
            assert entry["text"] and entry["locator"]
    assert any(record["outline"] for record in classified)
    unclassified = [r for r in records if r["classification"]["state"] != "classified"]
    for record in unclassified:
        assert record["classification"]["doc_type_outcome"] is None
        assert record["outline"] == []
