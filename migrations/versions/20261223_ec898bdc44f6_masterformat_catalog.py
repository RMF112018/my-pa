"""Create the MasterFormat reference catalog the native classifier checks CSI against (WP-NIX-5).

Revision ID: ec898bdc44f6
Revises: 9d4e1b6a2c70
Create Date: 2026-12-23

The one revision of WP-NIX-5, on `9d4e1b6a2c70` (WP-NIX-2). Owner direction
(2026-12-23): CSI classification is programmatic and model validated against
the available MasterFormat codes and their titles, held in database tables the
worker and the models consult. Before it, dates in folder and file names were
read as CSI sections. In order it:

1. creates `masterformat_editions`: one row per loaded edition (a closed name,
   the loaded file's SHA-256, the code count, when it was loaded);
2. creates `masterformat_codes`: every code of an edition (`NN NN NN` for levels
   1-4, `NN NN NN.NN` for level 5) with its title, level and division (its
   first pair), keyed by (edition, code) and deleted with its edition.

Both tables are global reference data: no Principal column, no row security,
no audit name, no purpose. They start empty: the operator loads the owner's
file (`project_document_classification load-csi`), and the code list is never
in the repository. Every closed rule is a literal here; this revision imports
nothing from the live domain. No other table, no `GRANT`, no `REVOKE`, no
backfill.

`downgrade` drops both tables. Their rows are a copy of the owner's file and
are reloaded from it; no classification value references them.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

import sqlalchemy as sa
from alembic import op

revision: str = "ec898bdc44f6"
down_revision: str | None = "9d4e1b6a2c70"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"


def upgrade() -> None:
    op.create_table(
        "masterformat_editions",
        sa.Column("edition", sa.Text(), nullable=False),
        sa.Column("source_sha256", sa.Text(), nullable=False),
        sa.Column("code_count", sa.Integer(), nullable=False),
        sa.Column("loaded_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "edition ~ '^[a-z0-9][a-z0-9-]{2,62}$'", name="a_masterformat_edition_name_is_closed"
        ),
        sa.CheckConstraint(
            "source_sha256 ~ '^[0-9a-f]{64}$'", name="a_masterformat_edition_digest_is_sha256"
        ),
        sa.CheckConstraint("code_count > 0", name="a_masterformat_edition_holds_codes"),
        sa.PrimaryKeyConstraint("edition", name="masterformat_editions_pkey"),
        schema=SCHEMA,
    )
    op.create_table(
        "masterformat_codes",
        sa.Column("edition", sa.Text(), nullable=False),
        sa.Column("code", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("level", sa.SmallInteger(), nullable=False),
        sa.Column("division", sa.Text(), nullable=False),
        sa.Column("division_title", sa.Text(), nullable=False),
        sa.CheckConstraint(
            "code ~ '^[0-9]{2} [0-9]{2} [0-9]{2}([.][0-9]{2})?$'",
            name="a_masterformat_code_is_well_formed",
        ),
        sa.CheckConstraint("level BETWEEN 1 AND 5", name="a_masterformat_level_is_one_to_five"),
        sa.CheckConstraint(
            "(level = 5) = (code ~ '[.][0-9]{2}$')",
            name="a_masterformat_level_five_is_a_dotted_code",
        ),
        sa.CheckConstraint(
            "division = left(code, 2)", name="a_masterformat_division_is_its_first_pair"
        ),
        sa.CheckConstraint(
            "length(trim(title)) > 0 AND length(trim(division_title)) > 0",
            name="a_masterformat_title_is_not_blank",
        ),
        sa.ForeignKeyConstraint(
            ["edition"],
            [f"{SCHEMA}.masterformat_editions.edition"],
            ondelete="CASCADE",
            name="a_masterformat_code_belongs_to_its_edition",
        ),
        sa.PrimaryKeyConstraint("edition", "code", name="masterformat_codes_pkey"),
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_table("masterformat_codes", schema=SCHEMA)
    op.drop_table("masterformat_editions", schema=SCHEMA)
