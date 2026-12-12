"""Mail project links: which Projects a mail message belongs to (WP-MPL).

Revision ID: 5d3a9c7e1b42
Revises: 2f7152aa90da
Create Date: 2026-12-12

The one additive revision of WP-MPL, on the sole head `2f7152aa90da` (WP-PDI-9).
In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken (the foreign key takes `SHARE ROW
   EXCLUSIVE` on `projects`) aborts the whole revision with `55P03` and leaves the
   database at `2f7152aa90da`;
2. creates `communication_project_links` -- one row per (Principal, message,
   Project, method): the Project a mail message belongs to, by which method, its
   confidence tier (1..9; 1..4 are the deterministic rules, the rest reserved for
   model suggestions), an evidence descriptor that carries no message text, the
   rules version and when. `method` and `evidence` are checked by shape rather
   than by a closed set, so a new method needs only a rules-version bump. The
   Project is a composite foreign key on `projects (project_id, principal_id)`
   with `ON DELETE CASCADE`: a link is derived, so it never holds a Project in
   place; plus an index by Project. The primary key's leading
   `(principal_id, message_id)` serves the per-message reads;
3. creates `communication_project_link_cursors` -- one row per Principal: the
   pass's sweep cursor (the last message id of the last range finished, `NULL`
   to start a new sweep) and the rules version it was written under, so a
   restarted worker continues the sweep instead of re-walking its head.

Both tables are derived and rebuildable from the mail, the Projects, the title-rule
signals and the participations. This revision imports nothing from the live
domain. No capability or purpose is added, no `GRANT`, no `REVOKE`, no backfill,
and nothing existing is altered.

`downgrade` drops both tables (derived rows only; the pass rebuilds them).

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "5d3a9c7e1b42"
down_revision: str | None = "2f7152aa90da"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"

_LINKS_DDL: Final = """
    CREATE TABLE knowledge.communication_project_links (
      principal_id TEXT NOT NULL,
      message_id TEXT NOT NULL,
      project_id TEXT NOT NULL,
      method TEXT NOT NULL,
      tier SMALLINT NOT NULL,
      evidence TEXT NOT NULL,
      rules_version TEXT NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE NOT NULL,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT communication_project_links_pkey PRIMARY KEY (principal_id, message_id,
        project_id, method),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT message_id_is_an_opaque_identifier CHECK (message_id ~
        '^cmsg_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT project_id_is_an_opaque_identifier CHECK (project_id ~
        '^prj_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_communication_project_link_method_is_shaped CHECK (method ~
        '^[a-z][a-z0-9_]{2,39}$'),
      CONSTRAINT a_communication_project_link_tier_is_known CHECK (tier BETWEEN 1 AND 9),
      CONSTRAINT a_communication_project_link_evidence_is_a_descriptor CHECK (evidence ~
        '^[a-z]{2,8}:[A-Za-z0-9_]{1,128}$'),
      CONSTRAINT a_communication_project_link_rules_version_is_shaped CHECK (rules_version ~
        '^[a-z0-9][a-z0-9._-]{0,39}$'),
      CONSTRAINT a_communication_project_link_names_a_project_of_its_principal FOREIGN KEY
        (project_id, principal_id) REFERENCES knowledge.projects (project_id, principal_id)
        ON DELETE CASCADE
    )
    """

_BY_PROJECT: Final = """
    CREATE INDEX communication_project_links_by_project
      ON knowledge.communication_project_links (principal_id, project_id)
    """


_CURSORS_DDL: Final = """
    CREATE TABLE knowledge.communication_project_link_cursors (
      principal_id TEXT NOT NULL,
      resume_after TEXT,
      rules_version TEXT NOT NULL,
      updated_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT communication_project_link_cursors_pkey PRIMARY KEY (principal_id),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT resume_after_is_an_opaque_identifier CHECK (resume_after ~
        '^cmsg_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_communication_project_link_cursor_rules_version_is_shaped CHECK
        (rules_version ~ '^[a-z0-9][a-z0-9._-]{0,39}$')
    )
    """


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LINKS_DDL)
    op.execute(_BY_PROJECT)
    op.execute(_CURSORS_DDL)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute("DROP TABLE knowledge.communication_project_link_cursors RESTRICT")
    op.execute("DROP INDEX knowledge.communication_project_links_by_project")
    op.execute("DROP TABLE knowledge.communication_project_links RESTRICT")
