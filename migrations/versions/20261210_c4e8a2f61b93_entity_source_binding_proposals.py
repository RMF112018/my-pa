"""Admit the two source-binding Entity proposal kinds (WP-ELR-3a).

Revision ID: c4e8a2f61b93
Revises: b5d9f3a7c218
Create Date: 2026-12-10

The one additive revision of WP-ELR-3a, on the head `b5d9f3a7c218` (WP-RMNT-2).
In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision and leaves
   the database at `b5d9f3a7c218`; then takes `ACCESS EXCLUSIVE` on
   `entity_proposals`, the one table it alters;
2. restates `entity_proposals.a_proposal_kind_is_known` with the frozen sorted
   set of 19 kinds: the 17 `c7a1f04b9e63` admitted plus `bind_constraint_party`
   and `bind_meeting_attendee`.

Those two kinds are raised only by the server's deterministic proposal pass
(`application.entity_proposals`): an unresolved constraint party label or a
meeting attendee address that exactly matches one active entity becomes a
proposal on the canonical Review surface (`review.list` / `review.decide`).
Accepting one records reviewed intent and writes no record (it promotes
nothing); `a_proposal_expected_target_version_matches_kind` already admits the
two kinds (they are outside its listed set), so it is not restated.

No capability, purpose, profile or table changes. Every closed set is a frozen
literal; nothing is imported from the live domain. No `GRANT`, no `REVOKE`, no
backfill.

`downgrade` locks the table and refuses with `restrict_violation`, deleting
nothing, while any proposal of either kind exists. Otherwise it restores the
previous CHECK.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "c4e8a2f61b93"
down_revision: str | None = "b5d9f3a7c218"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_LOCK_TABLES: Final = "LOCK TABLE knowledge.entity_proposals IN ACCESS EXCLUSIVE MODE"

_KINDS_BEFORE_THIS_REVISION: Final = (
    "kind IN ('bind_identifier', 'create_entity', 'end_assignment', 'end_relationship', "
    "'merge_entities', 'record_alias', 'record_assignment', 'record_relationship', "
    "'resolve_mention', 'retire_alias', 'retire_identifier', 'revise_assignment', "
    "'revise_relationship', 'split_identity', 'supersede_alias', 'supersede_identifier', "
    "'update_entity')"
)

_KINDS_AT_THIS_REVISION: Final = (
    "kind IN ('bind_constraint_party', 'bind_identifier', 'bind_meeting_attendee', "
    "'create_entity', 'end_assignment', 'end_relationship', 'merge_entities', "
    "'record_alias', 'record_assignment', 'record_relationship', 'resolve_mention', "
    "'retire_alias', 'retire_identifier', 'revise_assignment', 'revise_relationship', "
    "'split_identity', 'supersede_alias', 'supersede_identifier', 'update_entity')"
)

_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (
           SELECT 1 FROM knowledge.entity_proposals
            WHERE kind IN ('bind_constraint_party', 'bind_meeting_attendee')) THEN
        RAISE EXCEPTION 'source-binding proposals exist; refusing to downgrade c4e8a2f61b93'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def _restate(table: str, name: str, expression: str) -> None:
    op.drop_constraint(name, table, schema=SCHEMA, type_="check")
    op.create_check_constraint(name, table, expression, schema=SCHEMA)


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_TABLES)
    _restate("entity_proposals", "a_proposal_kind_is_known", _KINDS_AT_THIS_REVISION)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_TABLES)
    op.execute(_REFUSE_DOWNGRADE)
    _restate("entity_proposals", "a_proposal_kind_is_known", _KINDS_BEFORE_THIS_REVISION)
