"""Semantic constraint signals: the judge's provenance and its scan ledger (WP-LMR-3).

Revision ID: 52622d5f6336
Revises: 21384d55cef8
Create Date: 2026-12-06

The one additive revision of WP-LMR-3, on the sole head `21384d55cef8` (WP-LMR-2).
In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `21384d55cef8`; then takes `ACCESS
   EXCLUSIVE` on `constraint_signals`, the one table it alters;
2. adds three columns to `constraint_signals`: `signal_source` (`rule` or
   `semantic`, `NOT NULL DEFAULT 'rule'`, so every existing row is a title-rule
   signal without a rewrite), and the nullable `judge_model` and
   `prompt_version` a semantic signal must carry and a rule signal must not; a
   semantic signal is always a `match`;
3. restates `a_constraint_signal_reasons_are_closed_codes` with one more closed
   code, `semantic_judge`;
4. creates `constraint_semantic_scans`, the semantic sweep's own ledger (one row
   per message: the digest it read, the rule version, prompt version and judge
   model it judged under, the outcome, and a count of unreadable answers). It is
   kept apart from `constraint_signal_scans`, whose one row per item belongs to
   the title rules.

Every closed set is a frozen literal and this revision imports nothing from the
live domain. No capability or purpose is added (the signals are listed and
reviewed through the existing `constraint_signals.*`), no `GRANT`, no `REVOKE`, no
backfill.

`downgrade` locks the table and refuses with `restrict_violation`, deleting
nothing, while any semantic signal has been decided (`confirmed` or `dismissed`):
a dismissal is a person's permanent decision and a confirmation carries an
evidence link, neither of which a schema rollback may erase. Otherwise it deletes
the undecided semantic signals (derived pointers the sweep can write again), drops
the scan ledger, restores the previous reasons CHECK and drops the three columns.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "52622d5f6336"
down_revision: str | None = "21384d55cef8"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_LOCK_SIGNALS: Final = "LOCK TABLE knowledge.constraint_signals IN ACCESS EXCLUSIVE MODE"

_REASONS_NAME: Final = "a_constraint_signal_reasons_are_closed_codes"
_REASONS_BEFORE: Final = (
    "cardinality(reasons) BETWEEN 1 AND 8 AND reasons <@ ARRAY['code_cited', 'reference', "
    "'title_phrase', 'title_words', 'thread_carry', 'in_subject', "
    "'candidate_language']::text[]"
)
_REASONS_AT: Final = (
    "cardinality(reasons) BETWEEN 1 AND 8 AND reasons <@ ARRAY['code_cited', 'reference', "
    "'title_phrase', 'title_words', 'thread_carry', 'in_subject', "
    "'candidate_language', 'semantic_judge']::text[]"
)

_ADD_COLUMNS: Final = """
    ALTER TABLE knowledge.constraint_signals
      ADD COLUMN signal_source TEXT DEFAULT 'rule' NOT NULL,
      ADD COLUMN judge_model TEXT,
      ADD COLUMN prompt_version TEXT
    """

_SIGNAL_CHECKS: Final = (
    ("a_constraint_signal_source_is_known", "signal_source IN ('rule', 'semantic')"),
    (
        "a_semantic_constraint_signal_names_its_judge",
        "(signal_source = 'semantic') = (judge_model IS NOT NULL) AND (judge_model IS NULL) = "
        "(prompt_version IS NULL) AND (signal_source = 'rule' OR signal_kind = 'match')",
    ),
    (
        "a_constraint_signal_judge_model_is_a_name",
        "judge_model IS NULL OR judge_model ~ '^[A-Za-z0-9._:/-]{1,128}$'",
    ),
    (
        "a_constraint_signal_prompt_version_is_a_name",
        "prompt_version IS NULL OR prompt_version ~ '^[a-z0-9._:-]{1,64}$'",
    ),
)

_SCANS_DDL: Final = """
    CREATE TABLE knowledge.constraint_semantic_scans (
      principal_id TEXT NOT NULL,
      message_id TEXT NOT NULL,
      content_digest TEXT NOT NULL,
      rule_version TEXT NOT NULL,
      prompt_version TEXT NOT NULL,
      judge_model TEXT NOT NULL,
      outcome TEXT NOT NULL,
      bad_output_count SMALLINT DEFAULT 0 NOT NULL,
      scanned_at TIMESTAMP WITH TIME ZONE NOT NULL,
      CONSTRAINT constraint_semantic_scans_pkey PRIMARY KEY (principal_id, message_id),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~
        '^prn_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT message_id_is_an_opaque_identifier CHECK (message_id ~
        '^cmsg_[A-Za-z0-9]{8,64}$'),
      CONSTRAINT a_constraint_semantic_scan_digest_is_sha256 CHECK (content_digest ~
        '^[0-9a-f]{64}$'),
      CONSTRAINT a_constraint_semantic_scan_rule_is_a_name CHECK (rule_version ~
        '^[a-z0-9_]{1,64}$'),
      CONSTRAINT a_constraint_semantic_scan_prompt_is_a_name CHECK (prompt_version ~
        '^[a-z0-9._:-]{1,64}$'),
      CONSTRAINT a_constraint_semantic_scan_model_is_a_name CHECK (judge_model ~
        '^[A-Za-z0-9._:/-]{1,128}$'),
      CONSTRAINT a_constraint_semantic_scan_outcome_is_known CHECK (outcome IN ('judged',
        'skipped', 'bad_output')),
      CONSTRAINT a_constraint_semantic_scan_counts_only_bad_output CHECK ((outcome =
        'bad_output') = (bad_output_count > 0) AND bad_output_count >= 0)
    )
    """

#: `downgrade` refuses while a person has decided a semantic signal.
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (
           SELECT 1 FROM knowledge.constraint_signals
            WHERE signal_source = 'semantic' AND state <> 'new') THEN
        RAISE EXCEPTION
          'decided semantic constraint signals exist; refusing to downgrade 52622d5f6336'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """

_DELETE_UNDECIDED: Final = (
    "DELETE FROM knowledge.constraint_signals WHERE signal_source = 'semantic' AND state = 'new'"
)


def _restate(name: str, expression: str) -> None:
    op.drop_constraint(name, "constraint_signals", schema=SCHEMA, type_="check")
    op.create_check_constraint(name, "constraint_signals", expression, schema=SCHEMA)


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_SIGNALS)
    op.execute(_ADD_COLUMNS)
    for name, expression in _SIGNAL_CHECKS:
        op.create_check_constraint(name, "constraint_signals", expression, schema=SCHEMA)
    _restate(_REASONS_NAME, _REASONS_AT)
    op.execute(_SCANS_DDL)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK_SIGNALS)
    op.execute(_REFUSE_DOWNGRADE)
    op.execute(_DELETE_UNDECIDED)
    op.execute("DROP TABLE knowledge.constraint_semantic_scans")
    _restate(_REASONS_NAME, _REASONS_BEFORE)
    for name, _expression in reversed(_SIGNAL_CHECKS):
        op.drop_constraint(name, "constraint_signals", schema=SCHEMA, type_="check")
    op.execute(
        "ALTER TABLE knowledge.constraint_signals DROP COLUMN prompt_version, "
        "DROP COLUMN judge_model, DROP COLUMN signal_source"
    )
