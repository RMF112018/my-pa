"""Project Document Intelligence: encrypted documents wait for a password (WP-PDI-22).

Revision ID: 36fbb2ff93b7
Revises: c3a91e7b4d20
Create Date: 2026-12-17

The one revision of WP-PDI-22, on `c3a91e7b4d20` (project report registers). An encrypted
document is no longer final `unsupported` (`encrypted`): the extractors decrypt
with the owner's candidate passwords, and one none opens is `deferred`
(`password_required`), due again only when the owner's password set changes.
In order this revision:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `c3a91e7b4d20`;
2. adds `knowledge.project_document_extraction_jobs.password_set`, `TEXT`,
   nullable (no default: no table rewrite), with its CHECK
   `a_pdi_extraction_job_password_set_is_a_fingerprint` (16 lower-case hex
   digits: a digest of the password file's metadata, never of a password);
3. reopens every job settled `unsupported` with reason `encrypted` that holds
   no claim: `eligible`, reason, retry time and lease cleared, so the next pass
   reads it once more. A PDF restricted only by an owner password is then
   extracted; one that needs a password and has none that opens it becomes
   `deferred` `password_required`. Attempts, failures and passages are kept.

No index, no `GRANT`, no `REVOKE`. It imports nothing from the live domain.

`downgrade` locks the table and returns every resting `password_required` job
to `unsupported` `encrypted` (no retry time), the state the code before this
revision gives such a file, then drops the CHECK and the column. A reopened job
not yet attempted stays `eligible`: the code before this revision settles it
`unsupported` `encrypted` again at its next pass. It never discards passages
or checkpoints: a job extracted through a password in the meantime keeps its
status and content.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "36fbb2ff93b7"
down_revision: str | None = "c3a91e7b4d20"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_TABLE: Final = "knowledge.project_document_extraction_jobs"
_COLUMN: Final = "password_set"
_CHECK: Final = "a_pdi_extraction_job_password_set_is_a_fingerprint"
_REOPEN: Final = f"""
    UPDATE {_TABLE}
       SET status = 'eligible', reason = NULL, next_attempt_at = NULL,
           lease_until = NULL, updated_at = now()
     WHERE status = 'unsupported' AND reason = 'encrypted' AND claimed_from IS NULL
    """  # noqa: S608 - module constants only

_RESTORE: Final = f"""
    UPDATE {_TABLE}
       SET status = 'unsupported', reason = 'encrypted', next_attempt_at = NULL,
           updated_at = now()
     WHERE status = 'deferred' AND reason = 'password_required' AND claimed_from IS NULL
    """  # noqa: S608 - module constants only


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(f"ALTER TABLE {_TABLE} ADD COLUMN {_COLUMN} TEXT")
    op.execute(
        f"ALTER TABLE {_TABLE} ADD CONSTRAINT {_CHECK} CHECK "
        f"({_COLUMN} IS NULL OR {_COLUMN} ~ '^[0-9a-f]{{16}}$')"
    )
    op.execute(_REOPEN)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(f"LOCK TABLE {_TABLE} IN ACCESS EXCLUSIVE MODE")
    op.execute(_RESTORE)
    op.execute(f"ALTER TABLE {_TABLE} DROP CONSTRAINT {_CHECK}")
    op.execute(f"ALTER TABLE {_TABLE} DROP COLUMN {_COLUMN}")
