"""Source entity links: which entities an indexed source mentions (WP-ELR-1).

Revision ID: a7e2c4b19d36
Revises: 9f3c7d2e5a18
Create Date: 2026-12-08

The one additive revision of WP-ELR-1, on the sole head `9f3c7d2e5a18`
(PREPLOOP WP2/WP3). In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken (the foreign key takes `SHARE ROW
   EXCLUSIVE` on `entities`) aborts the whole revision with `55P03` and leaves
   the database at `9f3c7d2e5a18`;
2. creates `source_entity_links` -- one row per (Principal, source kind, source,
   entity, role): the entity an indexed source mentions, the role it plays there
   (a closed set, including `author`, `bic`, `responsible` and `mention` for the
   ELR-1b resolvers) and the exact rule that linked it (a closed set). Its source
   kind admits the index's whole vocabulary, so registering a resolver for
   another indexed kind needs no CHECK change. Its entity
   is a composite foreign key on `entities (entity_id, principal_id)` with
   `ON DELETE CASCADE`: a link is derived, so it never holds an entity in place;
   plus an index by entity;
3. creates `source_entity_link_states` -- one row per linked source: the
   source's link version and the entity directory digest it was resolved
   against, so a pass re-resolves exactly the sources whose input or directory
   moved, and a source with no link is not re-read every pass.

Both tables are derived and rebuildable from the index and the entity
directory. Every closed set is a frozen literal and this revision imports
nothing from the live domain. No capability or purpose is added, no `GRANT`, no
`REVOKE`, no backfill, and nothing existing is altered.

`downgrade` drops the two tables (derived rows only; the step rebuilds them).

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "a7e2c4b19d36"
down_revision: str | None = "4b8e1d6c2f90"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"

#: The index's whole source-kind vocabulary (`embedding_chunks`' CHECK at
#: `361d8c179150`), so a resolver for any indexed kind needs no CHECK change.
_KINDS: Final = (
    "'capture', 'communication_message', 'constraint', 'entity', 'file', "
    "'intelligence_artifact', 'knowledge_assertion', 'managed_document', 'meeting', "
    "'meeting_note', 'meeting_prep', 'meeting_transcript', 'schedule_activity', "
    "'standup_item', 'task'"
)

_LINKS_DDL: Final = f"""
    CREATE TABLE knowledge.source_entity_links (
      principal_id TEXT NOT NULL,
      source_kind TEXT NOT NULL,
      source_id TEXT NOT NULL,
      entity_id TEXT NOT NULL,
      role TEXT NOT NULL,
      method TEXT NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT source_entity_links_pkey PRIMARY KEY (principal_id, source_kind, source_id,
        entity_id, role),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{{8,64}}$'),
      CONSTRAINT entity_id_is_an_opaque_identifier CHECK (entity_id ~
        '^ent_[A-Za-z0-9]{{8,64}}$'),
      CONSTRAINT a_source_entity_link_kind_is_known CHECK (source_kind IN ({_KINDS})),
      CONSTRAINT a_source_entity_link_source_is_bounded CHECK (char_length(source_id) BETWEEN 1
        AND 256),
      CONSTRAINT a_source_entity_link_role_is_known CHECK (role IN ('attendee', 'author', 'bic',
        'cc', 'member', 'mention', 'organizer', 'recipient', 'responsible', 'sender',
        'speaker')),
      CONSTRAINT a_source_entity_link_method_is_known CHECK (method IN ('alias_exact',
        'email_exact', 'name_exact')),
      CONSTRAINT a_source_entity_link_names_an_entity_of_its_principal FOREIGN KEY (entity_id,
        principal_id) REFERENCES knowledge.entities (entity_id, principal_id) ON DELETE CASCADE
    )
    """

_LINKS_INDEX: Final = """
    CREATE INDEX source_entity_links_by_entity ON knowledge.source_entity_links
      (principal_id, entity_id)
    """

_STATES_DDL: Final = f"""
    CREATE TABLE knowledge.source_entity_link_states (
      principal_id TEXT NOT NULL,
      source_kind TEXT NOT NULL,
      source_id TEXT NOT NULL,
      link_version TEXT NOT NULL,
      directory_digest TEXT NOT NULL,
      link_count INTEGER NOT NULL,
      resolved_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT source_entity_link_states_pkey PRIMARY KEY (principal_id, source_kind,
        source_id),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{{8,64}}$'),
      CONSTRAINT a_source_link_state_kind_is_known CHECK (source_kind IN ({_KINDS})),
      CONSTRAINT a_source_link_state_reference_is_bounded CHECK (char_length(source_id) BETWEEN 1
        AND 256 AND char_length(link_version) BETWEEN 1 AND 400),
      CONSTRAINT a_source_link_state_digest_is_sha256 CHECK (directory_digest ~ '^[0-9a-f]{{64}}$'),
      CONSTRAINT a_source_link_state_count_is_bounded CHECK (link_count BETWEEN 0 AND 100000)
    )
    """


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LINKS_DDL)
    op.execute(_LINKS_INDEX)
    op.execute(_STATES_DDL)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute("DROP TABLE knowledge.source_entity_link_states RESTRICT")
    op.execute("DROP INDEX knowledge.source_entity_links_by_entity")
    op.execute("DROP TABLE knowledge.source_entity_links RESTRICT")
