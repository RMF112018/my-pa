"""SCI derived situation ledger: roots, immutable revisions, dispositions (SCI-WP03).

Revision ID: 7a4c2e9b5d13
Revises: 5d8b1f3a6c92
Create Date: 2026-12-13

The one additive revision of SCI-WP03 slice 2, on the sole head `5d8b1f3a6c92`
(WP-PDI-4). It creates exactly the three-table derived ledger ADR-025 decision 4
specifies, in schema `knowledge`, principal-partitioned. In order it:

1. sets `lock_timeout` to 10 s for this revision's transaction only (`SET
   LOCAL`), so a lock that cannot be taken aborts the whole revision with
   `55P03` and leaves the database at `5d8b1f3a6c92`;
2. creates `sci_situation_roots` (one per `(principal_id, identity_digest)`;
   the digest is re-computed from the stored ASCII `identity_canonical` on
   insert), `sci_situation_revisions` (the gap-free, append-only `1..n` of each
   root: `predecessor_revision_no` is `revision_no - 1` and references the
   predecessor row, `UNIQUE (principal_id, situation_root_id, revision_no)` is
   the compare-and-swap backstop, `UNIQUE (principal_id, idempotency_key)` the
   idempotency scope, a live action carries the bounded input fence and content
   and no other does) and `sci_situation_dispositions` (`UNIQUE
   (review_case_id, sequence)` serializes reviewers racing on one case; the
   disposition names its revision and that revision's review case through one
   composite foreign key);
3. creates the guards: all three tables refuse `UPDATE`, `DELETE` and
   `TRUNCATE` with `restrict_violation` (the ADR-015 decision 10 precedent).

Every foreign key is composite with `principal_id` and `ON DELETE RESTRICT`.
Every closed set is a frozen literal and this revision imports nothing from the
live domain. No capability, purpose, `GRANT`, `REVOKE`, data change or backfill.

`downgrade` locks the three tables `ACCESS EXCLUSIVE` and refuses with
`restrict_violation`, deleting nothing, while any root, revision or disposition
exists (ADR-025 decision 4 rollback, the ADR-015 decision 13 precedent).
Otherwise it drops exactly what `upgrade` created, in reverse order.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "7a4c2e9b5d13"
down_revision: str | None = "5d8b1f3a6c92"
branch_labels: str | None = None
depends_on: str | None = None

SCHEMA: Final = "knowledge"

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"
_ID: Final = "[A-Za-z0-9]{8,64}$"
_SHA: Final = "^[0-9a-f]{64}$"
_CODE: Final = "^[a-z][a-z0-9_]{0,63}$"
_KEY: Final = "^[!-~]{1,128}$"
_LIVE: Final = "action IN ('detected', 'revised', 'split_from')"

_TABLES: Final = (
    "sci_situation_roots",
    "sci_situation_revisions",
    "sci_situation_dispositions",
)

# ---- the tables ---------------------------------------------------------------------

_ROOTS_DDL: Final = f"""
    CREATE TABLE knowledge.sci_situation_roots (
      situation_root_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      question_family TEXT NOT NULL,
      identity_digest TEXT NOT NULL,
      identity_canonical TEXT NOT NULL,
      created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
      created_by_pass_version TEXT NOT NULL,
      CONSTRAINT sci_situation_roots_pkey PRIMARY KEY (situation_root_id),
      CONSTRAINT situation_root_id_is_an_opaque_identifier CHECK (situation_root_id ~
        '^scir_{_ID}'),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~ '^prn_{_ID}'),
      CONSTRAINT a_sci_question_family_is_known CHECK (question_family IN ('conflict',
        'decision_opportunity', 'outcome_risk')),
      CONSTRAINT a_sci_identity_digest_is_sha256 CHECK (identity_digest ~ '{_SHA}'),
      CONSTRAINT a_sci_identity_is_its_canonical_document CHECK (COALESCE((octet_length(
        identity_canonical) <= 32768 AND identity_canonical ~ '^[ -~]+$' AND encode(
        sha256(convert_to(E'sci-situation-identity-v1\\n' || identity_canonical, 'UTF8')),
        'hex') = identity_digest AND (identity_canonical::jsonb ->> 'question_family') =
        question_family), false)),
      CONSTRAINT a_sci_root_names_its_pass_version CHECK (created_by_pass_version ~
        '^[a-z0-9][a-z0-9._:-]{{0,63}}$'),
      CONSTRAINT one_sci_situation_root_per_identity UNIQUE (principal_id, identity_digest),
      CONSTRAINT a_sci_situation_root_is_identified_within_its_principal UNIQUE
        (situation_root_id, principal_id)
    )
    """

_REVISIONS_DDL: Final = f"""
    CREATE TABLE knowledge.sci_situation_revisions (
      revision_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      situation_root_id TEXT NOT NULL,
      revision_no INTEGER NOT NULL,
      predecessor_revision_no INTEGER,
      action TEXT NOT NULL,
      related_root_id TEXT,
      business_state TEXT,
      epistemic_class TEXT,
      input_fence_digest TEXT,
      input_fence JSONB,
      content_schema_version INTEGER,
      content JSONB,
      as_of_cutoff TIMESTAMP WITH TIME ZONE,
      computed_at TIMESTAMP WITH TIME ZONE NOT NULL,
      recorded_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
      idempotency_key TEXT NOT NULL,
      request_digest TEXT NOT NULL,
      review_case_id TEXT,
      CONSTRAINT sci_situation_revisions_pkey PRIMARY KEY (revision_id),
      CONSTRAINT revision_id_is_an_opaque_identifier CHECK (revision_id ~ '^scrv_{_ID}'),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~ '^prn_{_ID}'),
      CONSTRAINT situation_root_id_is_an_opaque_identifier CHECK (situation_root_id ~
        '^scir_{_ID}'),
      CONSTRAINT related_root_id_is_an_opaque_identifier CHECK (related_root_id ~
        '^scir_{_ID}'),
      CONSTRAINT review_case_id_is_an_opaque_identifier CHECK (review_case_id ~ '^rvw_{_ID}'),
      CONSTRAINT a_sci_revision_follows_its_predecessor CHECK (COALESCE(((revision_no = 1 AND
        predecessor_revision_no IS NULL) OR (revision_no > 1 AND predecessor_revision_no =
        revision_no - 1)), false)),
      CONSTRAINT a_sci_revision_action_is_known CHECK (action IN ('detected', 'invalidated',
        'merged_into', 'restricted', 'revised', 'split_from', 'withdrawn')),
      CONSTRAINT only_an_opening_action_opens_a_sci_root CHECK ((revision_no = 1) = (action IN
        ('detected', 'split_from'))),
      CONSTRAINT a_sci_merge_or_split_names_another_root CHECK ((action IN ('merged_into',
        'split_from')) = (related_root_id IS NOT NULL) AND (related_root_id IS NULL OR
        related_root_id <> situation_root_id)),
      CONSTRAINT a_live_sci_revision_carries_its_reading CHECK (({_LIVE}) = (input_fence_digest
        IS NOT NULL) AND ({_LIVE}) = (input_fence IS NOT NULL) AND ({_LIVE}) = (content IS
        NOT NULL) AND ({_LIVE}) = (content_schema_version IS NOT NULL) AND (({_LIVE}) OR
        (business_state IS NULL AND epistemic_class IS NULL))),
      CONSTRAINT a_sci_revision_state_is_a_code CHECK ((business_state IS NULL OR
        business_state ~ '{_CODE}') AND (epistemic_class IS NULL OR epistemic_class ~
        '{_CODE}')),
      CONSTRAINT a_sci_input_fence_is_bounded CHECK (COALESCE(((input_fence_digest IS NULL OR
        input_fence_digest ~ '{_SHA}') AND (input_fence IS NULL OR (jsonb_typeof(
        input_fence) = 'object' AND input_fence - 'schema_version' - 'tokens' = '{{}}'::jsonb
        AND input_fence -> 'schema_version' = '1'::jsonb AND jsonb_typeof(input_fence ->
        'tokens') = 'array' AND jsonb_array_length(input_fence -> 'tokens') BETWEEN 1 AND
        512 AND octet_length(input_fence::text) <= 262144))), false)),
      CONSTRAINT a_sci_revision_content_is_bounded CHECK (COALESCE((content IS NULL OR (
        jsonb_typeof(content) = 'object' AND content_schema_version >= 1 AND content ->
        'schema_version' = to_jsonb(content_schema_version) AND octet_length(content::text)
        <= 131072)), false)),
      CONSTRAINT a_sci_revision_names_its_request CHECK (idempotency_key ~ '{_KEY}' AND
        request_digest ~ '{_SHA}'),
      CONSTRAINT one_sci_revision_per_number UNIQUE (principal_id, situation_root_id,
        revision_no),
      CONSTRAINT one_sci_revision_per_idempotency_key UNIQUE (principal_id, idempotency_key),
      CONSTRAINT a_sci_review_case_reviews_one_revision UNIQUE (review_case_id),
      CONSTRAINT a_sci_revision_is_identified_with_its_case UNIQUE (principal_id,
        situation_root_id, revision_no, review_case_id),
      CONSTRAINT a_sci_revision_revises_a_root_of_its_principal FOREIGN KEY(situation_root_id,
        principal_id) REFERENCES knowledge.sci_situation_roots (situation_root_id,
        principal_id) ON DELETE RESTRICT,
      CONSTRAINT a_sci_revision_relates_a_root_of_its_principal FOREIGN KEY(related_root_id,
        principal_id) REFERENCES knowledge.sci_situation_roots (situation_root_id,
        principal_id) ON DELETE RESTRICT,
      CONSTRAINT a_sci_revision_succeeds_a_recorded_predecessor FOREIGN KEY(principal_id,
        situation_root_id, predecessor_revision_no) REFERENCES
        knowledge.sci_situation_revisions (principal_id, situation_root_id, revision_no) ON
        DELETE RESTRICT
    )
    """

_DISPOSITIONS_DDL: Final = f"""
    CREATE TABLE knowledge.sci_situation_dispositions (
      disposition_id TEXT NOT NULL,
      principal_id TEXT NOT NULL,
      review_case_id TEXT NOT NULL,
      sequence INTEGER NOT NULL,
      situation_root_id TEXT NOT NULL,
      revision_no INTEGER NOT NULL,
      kind TEXT NOT NULL,
      disposition TEXT NOT NULL,
      expected_revision_no INTEGER NOT NULL,
      reason TEXT,
      related_root_id TEXT,
      adopted_situation_id TEXT,
      label JSONB,
      authority_class TEXT NOT NULL,
      decision_channel TEXT NOT NULL,
      decided_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
      idempotency_key TEXT NOT NULL,
      request_digest TEXT NOT NULL,
      CONSTRAINT sci_situation_dispositions_pkey PRIMARY KEY (disposition_id),
      CONSTRAINT disposition_id_is_an_opaque_identifier CHECK (disposition_id ~
        '^scdp_{_ID}'),
      CONSTRAINT principal_id_is_an_opaque_identifier CHECK (principal_id ~ '^prn_{_ID}'),
      CONSTRAINT review_case_id_is_an_opaque_identifier CHECK (review_case_id ~ '^rvw_{_ID}'),
      CONSTRAINT situation_root_id_is_an_opaque_identifier CHECK (situation_root_id ~
        '^scir_{_ID}'),
      CONSTRAINT related_root_id_is_an_opaque_identifier CHECK (related_root_id ~
        '^scir_{_ID}'),
      CONSTRAINT adopted_situation_id_is_an_opaque_identifier CHECK (adopted_situation_id ~
        '^sit_{_ID}'),
      CONSTRAINT a_sci_disposition_is_numbered CHECK (sequence >= 1 AND revision_no >= 1),
      CONSTRAINT a_sci_disposition_kind_is_known CHECK (kind IN ('action_statement',
        'adopt_issue', 'decision_statement', 'merge', 'outcome_label', 'review', 'split')),
      CONSTRAINT a_sci_disposition_belongs_to_its_kind CHECK ((kind = 'review' AND
        disposition IN ('accept_as_advisory', 'contest', 'defer', 'needs_evidence',
        'reject')) OR (kind IN ('action_statement', 'decision_statement') AND disposition =
        'recorded') OR (kind = 'outcome_label' AND disposition = 'labelled') OR (kind =
        'adopt_issue' AND disposition = 'adopted') OR (kind IN ('merge', 'split') AND
        disposition IN ('approved', 'reject'))),
      CONSTRAINT a_sci_disposition_disposes_the_expected_revision CHECK (expected_revision_no
        = revision_no),
      CONSTRAINT a_sci_disposition_reason_is_bounded CHECK ((reason IS NULL OR (char_length(
        reason) BETWEEN 1 AND 2000 AND reason ~ '[^[:space:]]')) AND (kind NOT IN
        ('action_statement', 'decision_statement') OR reason IS NOT NULL)),
      CONSTRAINT only_a_sci_merge_names_the_surviving_root CHECK ((kind = 'merge') = (
        related_root_id IS NOT NULL) AND (related_root_id IS NULL OR related_root_id <>
        situation_root_id)),
      CONSTRAINT only_a_sci_adoption_names_an_issue CHECK ((kind = 'adopt_issue') = (
        adopted_situation_id IS NOT NULL)),
      CONSTRAINT only_a_sci_outcome_label_is_labelled CHECK (COALESCE(((kind =
        'outcome_label') = (label IS NOT NULL) AND (label IS NULL OR (jsonb_typeof(label) =
        'object' AND label - 'schema_version' - 'outcome' - 'censoring' - 'evidence_refs' =
        '{{}}'::jsonb AND label -> 'schema_version' = '1'::jsonb AND (label ->> 'outcome') IN
        ('did_not_materialize', 'materialized', 'mitigated', 'unknown') AND (label ->>
        'censoring') IN ('right_censored', 'uncensored') AND jsonb_typeof(label ->
        'evidence_refs') = 'array' AND jsonb_array_length(label -> 'evidence_refs') <= 32))),
        false)),
      CONSTRAINT a_sci_disposition_authority_is_known CHECK (authority_class IN
        ('local_operator', 'ordinary_reviewer', 'remote_operator_attested') AND
        decision_channel IN ('local_cli', 'local_unattested', 'local_web',
        'remote_interactive', 'remote_operator_review')),
      CONSTRAINT a_sci_disposition_names_its_request CHECK (idempotency_key ~ '{_KEY}' AND
        request_digest ~ '{_SHA}'),
      CONSTRAINT one_sci_disposition_per_case_sequence UNIQUE (review_case_id, sequence),
      CONSTRAINT one_sci_disposition_per_idempotency_key UNIQUE (principal_id,
        idempotency_key),
      CONSTRAINT a_sci_disposition_disposes_a_revision_under_its_case FOREIGN KEY(principal_id,
        situation_root_id, revision_no, review_case_id) REFERENCES
        knowledge.sci_situation_revisions (principal_id, situation_root_id, revision_no,
        review_case_id) ON DELETE RESTRICT,
      CONSTRAINT a_sci_disposition_merges_into_a_root_of_its_principal FOREIGN
        KEY(related_root_id, principal_id) REFERENCES knowledge.sci_situation_roots
        (situation_root_id, principal_id) ON DELETE RESTRICT
    )
    """

_INDEXES: Final = (
    (
        "CREATE INDEX sci_situation_dispositions_by_revision ON "
        "knowledge.sci_situation_dispositions (principal_id, situation_root_id, revision_no)"
    ),
)

# ---- the guards ---------------------------------------------------------------------

_GUARD_FUNCTION: Final = "sci_situation_ledger_is_append_only"

_GUARDS: Final = (
    f"""
    CREATE FUNCTION {SCHEMA}.{_GUARD_FUNCTION}() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
      RAISE EXCEPTION '% refuses %', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'restrict_violation';
    END; $$
    """,
    *(
        f"""
        CREATE TRIGGER {table}_are_append_only
          BEFORE UPDATE OR DELETE ON {SCHEMA}.{table}
          FOR EACH ROW EXECUTE FUNCTION {SCHEMA}.{_GUARD_FUNCTION}()
        """
        for table in _TABLES
    ),
    *(
        f"""
        CREATE TRIGGER {table}_refuse_truncate
          BEFORE TRUNCATE ON {SCHEMA}.{table}
          FOR EACH STATEMENT EXECUTE FUNCTION {SCHEMA}.{_GUARD_FUNCTION}()
        """
        for table in _TABLES
    ),
)

_DROP_GUARDS: Final = (
    *(f"DROP TRIGGER {table}_refuse_truncate ON {SCHEMA}.{table}" for table in _TABLES),
    *(f"DROP TRIGGER {table}_are_append_only ON {SCHEMA}.{table}" for table in _TABLES),
    f"DROP FUNCTION {SCHEMA}.{_GUARD_FUNCTION}()",
)

#: `downgrade` refuses while any ledger row exists.
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.sci_situation_roots)
         OR EXISTS (SELECT 1 FROM knowledge.sci_situation_revisions)
         OR EXISTS (SELECT 1 FROM knowledge.sci_situation_dispositions) THEN
        RAISE EXCEPTION
          'SCI situation ledger rows exist; refusing to downgrade 7a4c2e9b5d13'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END $$
    """


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_ROOTS_DDL)
    op.execute(_REVISIONS_DDL)
    op.execute(_DISPOSITIONS_DDL)
    for statement in _INDEXES:
        op.execute(statement)
    for statement in _GUARDS:
        op.execute(statement)


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    for table in _TABLES:
        op.execute(f"LOCK TABLE {SCHEMA}.{table} IN ACCESS EXCLUSIVE MODE")
    op.execute(_REFUSE_DOWNGRADE)
    for statement in _DROP_GUARDS:
        op.execute(statement)
    op.execute(f"DROP INDEX {SCHEMA}.sci_situation_dispositions_by_revision RESTRICT")
    for table in reversed(_TABLES):
        op.execute(f"DROP TABLE {SCHEMA}.{table} RESTRICT")
