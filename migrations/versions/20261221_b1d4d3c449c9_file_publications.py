"""File publications: the seven ledger tables (BWFP WP2). PROVISIONAL identity.

Revision ID: b1d4d3c449c9
Revises: 36fbb2ff93b7
Create Date: 2026-12-21

**The identifier and parent are not allocated.** Both were chosen locally against
the sole head `36fbb2ff93b7`; the designated integrator assigns the final
revision and parent before this file may merge.

Additive only: seven new tables, one function and their triggers. No existing
table, row, CHECK, vocabulary or grant changes. In order it:

1. sets `lock_timeout` to 10 s for this transaction (`SET LOCAL`);
2. creates `file_publications` (header, request identity, lease and fence),
   `file_publication_parents`, `file_publication_items`,
   `file_publication_issuances`, `file_publication_attempts`,
   `file_publication_outbox` and `file_publication_reservations`, as frozen DDL
   text, each partitioned by `owner_principal_id`;
3. creates `a_file_publication_row_moves_forward` and a row trigger on each
   table: a DELETE, a change to a column not named as mutable, any change to a
   settled row and a counter that goes back are refused; TRUNCATE is refused
   while the table holds a row (the files plane's own function).

`downgrade` locks the tables and refuses with `restrict_violation`, deleting
nothing, while any publication exists; every other row references one.

Applying this revision to a persistent, shared or production database requires
separate operator authority; nothing here grants it.
"""

from __future__ import annotations

from typing import Final

from alembic import op

revision: str = "b1d4d3c449c9"
down_revision: str | None = "36fbb2ff93b7"
branch_labels: str | None = None
depends_on: str | None = None

_LOCK_TIMEOUT: Final = "SET LOCAL lock_timeout = '10s'"

#: `(table, CREATE TABLE, its indexes)` in creation order.
_TABLES: Final[tuple[tuple[str, str, tuple[str, ...]], ...]] = (
    (
        "file_publications",
        """
        CREATE TABLE knowledge.file_publications (
          publication_id TEXT NOT NULL,
          owner_principal_id TEXT NOT NULL,
          client_ref TEXT NOT NULL,
          workspace_id TEXT NOT NULL,
          destination_root TEXT NOT NULL,
          request_key TEXT NOT NULL,
          schema_version INTEGER NOT NULL,
          manifest_sha256 TEXT NOT NULL,
          files INTEGER NOT NULL,
          total_bytes BIGINT NOT NULL,
          created_at TIMESTAMP WITH TIME ZONE NOT NULL,
          state TEXT NOT NULL,
          fence TEXT,
          revision INTEGER NOT NULL,
          touched_at TIMESTAMP WITH TIME ZONE NOT NULL,
          settled_at TIMESTAMP WITH TIME ZONE,
          lease_owner TEXT,
          lease_fence BIGINT NOT NULL,
          lease_expires_at TIMESTAMP WITH TIME ZONE,
          CONSTRAINT file_publications_pkey PRIMARY KEY (publication_id),
          CONSTRAINT publication_id_is_an_opaque_identifier CHECK (publication_id ~
              '^fwpub_[A-Za-z0-9]{8,64}$'),
          CONSTRAINT owner_principal_id_is_an_opaque_identifier CHECK (owner_principal_id ~
              '^prn_[A-Za-z0-9]{8,64}$'),
          CONSTRAINT a_file_publication_is_bound_to_a_client CHECK (client_ref ~
              '^(local_principal|remote_client)\\:gcrt_[0-9a-f]{40}$'),
          CONSTRAINT a_file_publication_workspace_is_an_alias CHECK (workspace_id ~
              '^[a-z][a-z0-9_]{0,63}$'),
          CONSTRAINT a_file_publication_root_is_bounded CHECK (destination_root = '' OR
              (octet_length(destination_root) BETWEEN 1 AND 4096 AND left(destination_root, 1) <>
              '/' AND right(destination_root, 1) <> '/')),
          CONSTRAINT a_file_publication_key_is_stamped CHECK (request_key ~
              '^fpk1_[0-9]{10}_[0-9a-f]{32}$'),
          CONSTRAINT a_file_publication_schema_is_known CHECK (schema_version = 1),
          CONSTRAINT a_file_publication_manifest_is_a_digest CHECK (manifest_sha256 ~
              '^[0-9a-f]{64}$'),
          CONSTRAINT a_file_publication_is_bounded CHECK (files BETWEEN 1 AND 256 AND total_bytes
              BETWEEN 0 AND 10737418240),
          CONSTRAINT a_file_publication_state_is_known CHECK (state IN ('APPLYING',
              'AWAITING_APPROVAL', 'CANCELLED', 'EXPIRED', 'FAILED', 'OPEN', 'PARTIAL', 'SEALED',
              'VERIFIED')),
          CONSTRAINT a_file_publication_fence_is_known CHECK (fence IS NULL OR fence IN
              ('cancelled', 'expired')),
          CONSTRAINT a_file_publication_settles_when_terminal CHECK ((settled_at IS NOT NULL) =
              (state IN ('CANCELLED', 'EXPIRED', 'FAILED', 'PARTIAL', 'VERIFIED'))),
          CONSTRAINT a_file_publication_counts_forward CHECK (revision >= 1 AND lease_fence >= 0),
          CONSTRAINT a_file_publication_lease_is_whole CHECK ((lease_owner IS NULL) =
              (lease_expires_at IS NULL) AND (lease_owner IS NULL OR lease_owner ~
              '^[A-Za-z0-9._-]{1,64}$')),
          CONSTRAINT one_file_publication_per_request_key UNIQUE (owner_principal_id, client_ref,
              workspace_id, request_key),
          CONSTRAINT a_file_publication_has_one_owner UNIQUE (publication_id, owner_principal_id)
        )
        """,
        (
            "CREATE INDEX file_publications_live ON knowledge.file_publications "
            "(owner_principal_id, touched_at) WHERE settled_at IS NULL",
        ),
    ),
    (
        "file_publication_parents",
        """
        CREATE TABLE knowledge.file_publication_parents (
          publication_id TEXT NOT NULL,
          owner_principal_id TEXT NOT NULL,
          path TEXT NOT NULL,
          parent_path TEXT,
          outcome TEXT NOT NULL,
          pending_change_id TEXT,
          settled_at TIMESTAMP WITH TIME ZONE,
          CONSTRAINT file_publication_parents_pkey PRIMARY KEY (publication_id, path),
          CONSTRAINT owner_principal_id_is_an_opaque_identifier CHECK (owner_principal_id ~
              '^prn_[A-Za-z0-9]{8,64}$'),
          CONSTRAINT pending_change_id_is_an_opaque_identifier CHECK (pending_change_id ~
              '^fwpnd_[A-Za-z0-9]{8,64}$'),
          CONSTRAINT a_file_publication_parent_path_is_bounded CHECK (octet_length(path) BETWEEN 1
              AND 4096 AND left(path, 1) <> '/' AND right(path, 1) <> '/'),
          CONSTRAINT a_file_publication_parent_outcome_is_known CHECK (outcome IN ('cancelled',
              'created', 'denied', 'externally_changed', 'indeterminate', 'pending', 'reused',
              'waiting_parent')),
          CONSTRAINT a_file_publication_parent_settles_once CHECK ((settled_at IS NULL) = (outcome
              IN ('pending', 'waiting_parent'))),
          CONSTRAINT a_file_publication_parent_belongs_to_it FOREIGN KEY(publication_id,
              owner_principal_id) REFERENCES knowledge.file_publications (publication_id,
              owner_principal_id) ON DELETE RESTRICT,
          CONSTRAINT a_file_publication_parent_has_its_own_parent FOREIGN KEY(publication_id,
              parent_path) REFERENCES knowledge.file_publication_parents (publication_id, path) ON
              DELETE RESTRICT,
          CONSTRAINT one_file_publication_parent_per_pending_change UNIQUE (pending_change_id)
        )
        """,
        (),
    ),
    (
        "file_publication_items",
        """
        CREATE TABLE knowledge.file_publication_items (
          publication_id TEXT NOT NULL,
          owner_principal_id TEXT NOT NULL,
          item_id TEXT NOT NULL,
          relative_path TEXT NOT NULL,
          parent_path TEXT,
          byte_length BIGINT NOT NULL,
          sha256 TEXT NOT NULL,
          intent TEXT NOT NULL,
          expected_version TEXT,
          replacement_strategy TEXT NOT NULL,
          staged_upload_id TEXT NOT NULL,
          state TEXT NOT NULL,
          reason TEXT,
          prior_stage TEXT,
          generation INTEGER NOT NULL,
          ticket_expires_at TIMESTAMP WITH TIME ZONE,
          received_bytes BIGINT NOT NULL,
          staged_version TEXT,
          pending_change_id TEXT,
          installed_version TEXT,
          observed_at TIMESTAMP WITH TIME ZONE,
          settled_at TIMESTAMP WITH TIME ZONE,
          CONSTRAINT file_publication_items_pkey PRIMARY KEY (publication_id, item_id),
          CONSTRAINT owner_principal_id_is_an_opaque_identifier CHECK (owner_principal_id ~
              '^prn_[A-Za-z0-9]{8,64}$'),
          CONSTRAINT staged_upload_id_is_an_opaque_identifier CHECK (staged_upload_id ~
              '^fwupl_[A-Za-z0-9]{8,64}$'),
          CONSTRAINT pending_change_id_is_an_opaque_identifier CHECK (pending_change_id ~
              '^fwpnd_[A-Za-z0-9]{8,64}$'),
          CONSTRAINT a_file_publication_item_id_is_bounded CHECK (item_id ~
              '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'),
          CONSTRAINT a_file_publication_item_path_is_bounded CHECK (octet_length(relative_path)
              BETWEEN 1 AND 4096 AND left(relative_path, 1) <> '/' AND right(relative_path, 1) <>
              '/'),
          CONSTRAINT a_file_publication_item_receives_at_most_its_length CHECK (byte_length BETWEEN
              0 AND 10737418240 AND received_bytes BETWEEN 0 AND byte_length),
          CONSTRAINT a_file_publication_item_content_is_a_digest CHECK (sha256 ~ '^[0-9a-f]{64}$'),
          CONSTRAINT a_file_publication_item_strategy_is_its_intents CHECK ((intent = 'create' AND
              expected_version IS NULL AND replacement_strategy = 'create_exclusive_v1') OR (intent
              = 'replace' AND expected_version IS NOT NULL AND replacement_strategy =
              'preserve_by_link_v1')),
          CONSTRAINT a_file_publication_item_expects_a_token CHECK (expected_version IS NULL OR
              expected_version ~ '^fv1_[0-9a-f]{64}$'),
          CONSTRAINT a_file_publication_stage_is_a_token CHECK (staged_version IS NULL OR
              staged_version ~ '^fv1_[0-9a-f]{64}$'),
          CONSTRAINT a_file_publication_install_is_a_token CHECK (installed_version IS NULL OR
              installed_version ~ '^fv1_[0-9a-f]{64}$'),
          CONSTRAINT a_file_publication_item_state_is_known CHECK (state IN ('applied_unverified',
              'applying', 'cancelled', 'conflict', 'declared', 'denied', 'expired', 'indeterminate',
              'pending_approval', 'receiving', 'refused', 'retryable_error', 'staged', 'verified',
              'waiting_parent')),
          CONSTRAINT a_file_publication_item_reason_is_a_code CHECK (reason IS NULL OR reason ~
              '^[A-Za-z_]{1,64}$'),
          CONSTRAINT a_refused_file_publication_item_says_why CHECK (state <> 'refused' OR (reason
              IS NOT NULL AND reason NOT IN ('INDETERMINATE', 'INSTALLED_VERSION_UNVERIFIED',
              'UNVERIFIED'))),
          CONSTRAINT only_a_verified_file_publication_item_has_a_version CHECK ((state = 'verified')
              = (installed_version IS NOT NULL) AND (installed_version IS NULL) = (observed_at IS
              NULL)),
          CONSTRAINT a_file_publication_item_settles_once CHECK ((settled_at IS NOT NULL) = (state
              IN ('cancelled', 'conflict', 'denied', 'expired', 'indeterminate', 'refused',
              'verified') OR (state = 'applied_unverified' AND reason IS NOT DISTINCT FROM
              'INSTALLED_VERSION_UNVERIFIED'))),
          CONSTRAINT a_file_publication_item_generation_is_bounded CHECK (generation BETWEEN 0 AND
              64 AND (generation = 0) = (ticket_expires_at IS NULL)),
          CONSTRAINT a_file_publication_item_belongs_to_it FOREIGN KEY(publication_id,
              owner_principal_id) REFERENCES knowledge.file_publications (publication_id,
              owner_principal_id) ON DELETE RESTRICT,
          CONSTRAINT a_file_publication_item_depends_on_its_parent FOREIGN KEY(publication_id,
              parent_path) REFERENCES knowledge.file_publication_parents (publication_id, path) ON
              DELETE RESTRICT,
          CONSTRAINT one_file_publication_item_per_path UNIQUE (publication_id, relative_path),
          CONSTRAINT one_file_publication_item_per_staged_upload UNIQUE (staged_upload_id),
          CONSTRAINT one_file_publication_item_per_pending_change UNIQUE (pending_change_id)
        )
        """,
        (),
    ),
    (
        "file_publication_issuances",
        """
        CREATE TABLE knowledge.file_publication_issuances (
          publication_id TEXT NOT NULL,
          owner_principal_id TEXT NOT NULL,
          item_id TEXT NOT NULL,
          issuance_id TEXT NOT NULL,
          fingerprint TEXT NOT NULL,
          supplied_generation INTEGER NOT NULL,
          issued_generation INTEGER NOT NULL,
          disposition TEXT NOT NULL,
          issued_at TIMESTAMP WITH TIME ZONE NOT NULL,
          CONSTRAINT file_publication_issuances_pkey PRIMARY KEY (publication_id, item_id,
              issuance_id),
          CONSTRAINT owner_principal_id_is_an_opaque_identifier CHECK (owner_principal_id ~
              '^prn_[A-Za-z0-9]{8,64}$'),
          CONSTRAINT a_file_publication_issuance_id_is_bounded CHECK (issuance_id ~
              '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$'),
          CONSTRAINT a_file_publication_issuance_command_is_a_digest CHECK (fingerprint ~
              '^[0-9a-f]{64}$'),
          CONSTRAINT a_file_publication_issuance_advances_by_one CHECK ((disposition = 'ISSUED' AND
              issued_generation = supplied_generation + 1) OR (disposition = 'STAGED' AND
              issued_generation = supplied_generation)),
          CONSTRAINT a_file_publication_issuance_has_its_owner FOREIGN KEY(publication_id,
              owner_principal_id) REFERENCES knowledge.file_publications (publication_id,
              owner_principal_id) ON DELETE RESTRICT,
          CONSTRAINT a_file_publication_issuance_belongs_to_its_item FOREIGN KEY(publication_id,
              item_id) REFERENCES knowledge.file_publication_items (publication_id, item_id) ON
              DELETE RESTRICT
        )
        """,
        (
            "CREATE UNIQUE INDEX one_file_publication_ticket_per_generation ON "
            "knowledge.file_publication_issuances (publication_id, item_id, "
            "issued_generation) WHERE disposition = 'ISSUED'",
        ),
    ),
    (
        "file_publication_attempts",
        """
        CREATE TABLE knowledge.file_publication_attempts (
          attempt_id TEXT NOT NULL,
          publication_id TEXT NOT NULL,
          owner_principal_id TEXT NOT NULL,
          item_id TEXT NOT NULL,
          lease_fence BIGINT NOT NULL,
          replacement_strategy TEXT NOT NULL,
          started_at TIMESTAMP WITH TIME ZONE NOT NULL,
          outcome TEXT,
          reason TEXT,
          installed BOOLEAN,
          observed_version TEXT,
          observed_length BIGINT,
          observed_sha256 TEXT,
          observed_at TIMESTAMP WITH TIME ZONE,
          settled_fence BIGINT,
          settled_at TIMESTAMP WITH TIME ZONE,
          CONSTRAINT file_publication_attempts_pkey PRIMARY KEY (attempt_id),
          CONSTRAINT attempt_id_is_an_opaque_identifier CHECK (attempt_id ~
              '^fwatt_[A-Za-z0-9]{8,64}$'),
          CONSTRAINT owner_principal_id_is_an_opaque_identifier CHECK (owner_principal_id ~
              '^prn_[A-Za-z0-9]{8,64}$'),
          CONSTRAINT a_file_publication_attempt_outcome_is_known CHECK (outcome IS NULL OR outcome
              IN ('indeterminate', 'refused', 'retryable', 'unverified', 'verified')),
          CONSTRAINT a_file_publication_attempt_settles_once CHECK ((outcome IS NULL) = (settled_at
              IS NULL) AND (outcome IS NULL) = (settled_fence IS NULL)),
          CONSTRAINT a_file_publication_attempt_says_what_was_installed CHECK (outcome IS NULL OR
              (outcome IN ('unverified', 'verified') AND installed IS TRUE) OR (outcome IN
              ('refused', 'retryable') AND installed IS FALSE) OR (outcome = 'indeterminate' AND
              installed IS NULL)),
          CONSTRAINT a_file_publication_observation_is_whole CHECK ((outcome IS NOT DISTINCT FROM
              'verified') = (observed_version IS NOT NULL) AND num_nonnulls(observed_version,
              observed_length, observed_sha256, observed_at) IN (0, 4)),
          CONSTRAINT a_file_publication_observes_a_token CHECK (observed_version IS NULL OR
              observed_version ~ '^fv1_[0-9a-f]{64}$'),
          CONSTRAINT a_file_publication_observes_a_digest CHECK (observed_sha256 IS NULL OR
              observed_sha256 ~ '^[0-9a-f]{64}$'),
          CONSTRAINT a_file_publication_attempt_has_its_owner FOREIGN KEY(publication_id,
              owner_principal_id) REFERENCES knowledge.file_publications (publication_id,
              owner_principal_id) ON DELETE RESTRICT,
          CONSTRAINT a_file_publication_attempt_belongs_to_its_item FOREIGN KEY(publication_id,
              item_id) REFERENCES knowledge.file_publication_items (publication_id, item_id) ON
              DELETE RESTRICT
        )
        """,
        (
            "CREATE UNIQUE INDEX one_open_file_publication_attempt_per_item ON "
            "knowledge.file_publication_attempts (publication_id, item_id) WHERE outcome IS "
            "NULL",
        ),
    ),
    (
        "file_publication_outbox",
        """
        CREATE TABLE knowledge.file_publication_outbox (
          publication_id TEXT NOT NULL,
          owner_principal_id TEXT NOT NULL,
          topic TEXT NOT NULL,
          created_at TIMESTAMP WITH TIME ZONE NOT NULL,
          delivered_at TIMESTAMP WITH TIME ZONE,
          CONSTRAINT file_publication_outbox_pkey PRIMARY KEY (publication_id, topic),
          CONSTRAINT owner_principal_id_is_an_opaque_identifier CHECK (owner_principal_id ~
              '^prn_[A-Za-z0-9]{8,64}$'),
          CONSTRAINT a_file_publication_outbox_topic_is_known CHECK (topic IN ('sealed',
              'settled')),
          CONSTRAINT a_file_publication_outbox_row_belongs_to_it FOREIGN KEY(publication_id,
              owner_principal_id) REFERENCES knowledge.file_publications (publication_id,
              owner_principal_id) ON DELETE RESTRICT
        )
        """,
        (),
    ),
    (
        "file_publication_reservations",
        """
        CREATE TABLE knowledge.file_publication_reservations (
          publication_id TEXT NOT NULL,
          owner_principal_id TEXT NOT NULL,
          subject TEXT NOT NULL,
          kind TEXT NOT NULL,
          pool_id TEXT NOT NULL,
          client_ref TEXT NOT NULL,
          reserved_bytes BIGINT NOT NULL,
          reserved_inodes INTEGER NOT NULL,
          state TEXT NOT NULL,
          closed_at TIMESTAMP WITH TIME ZONE,
          CONSTRAINT file_publication_reservations_pkey PRIMARY KEY (publication_id, subject, kind),
          CONSTRAINT owner_principal_id_is_an_opaque_identifier CHECK (owner_principal_id ~
              '^prn_[A-Za-z0-9]{8,64}$'),
          CONSTRAINT a_file_publication_reservation_names_its_subject CHECK (subject ~
              '^(item|parent):.' AND octet_length(subject) <= 4103),
          CONSTRAINT a_file_publication_reservation_kind_is_known CHECK (kind IN ('install',
              'parent', 'pending', 'preimage', 'stage')),
          CONSTRAINT a_file_publication_pool_is_an_alias CHECK (pool_id ~
              '^[a-z][a-z0-9_-]{0,63}$'),
          CONSTRAINT a_file_publication_reservation_is_bound_to_a_client CHECK (client_ref ~
              '^(local_principal|remote_client)\\:gcrt_[0-9a-f]{40}$'),
          CONSTRAINT a_file_publication_reservation_is_not_negative CHECK (reserved_bytes >= 0 AND
              reserved_inodes >= 0),
          CONSTRAINT a_file_publication_reservation_state_is_known CHECK (state IN ('held',
              'released', 'retained', 'transferred')),
          CONSTRAINT a_file_publication_reservation_closes_once CHECK ((closed_at IS NOT NULL) =
              (state IN ('released', 'transferred'))),
          CONSTRAINT a_file_publication_reservation_belongs_to_it FOREIGN KEY(publication_id,
              owner_principal_id) REFERENCES knowledge.file_publications (publication_id,
              owner_principal_id) ON DELETE RESTRICT
        )
        """,
        (
            "CREATE INDEX file_publication_reservations_open ON "
            "knowledge.file_publication_reservations (pool_id) WHERE closed_at IS NULL",
        ),
    ),
)

_FORWARD: Final = """
    CREATE FUNCTION knowledge.a_file_publication_row_moves_forward() RETURNS trigger
    LANGUAGE plpgsql AS $$
    DECLARE
      before jsonb := to_jsonb(OLD);
      after jsonb;
      counter text;
    BEGIN
      IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION '% rows are kept', TG_TABLE_NAME USING ERRCODE = 'restrict_violation';
      END IF;
      after := to_jsonb(NEW);
      IF before ->> TG_ARGV[0] IS NOT NULL AND before <> after THEN
        RAISE EXCEPTION 'a settled % row is immutable', TG_TABLE_NAME
          USING ERRCODE = 'restrict_violation';
      END IF;
      IF before - TG_ARGV[0:] <> after - TG_ARGV[0:] THEN
        RAISE EXCEPTION 'the intent of a % row is immutable', TG_TABLE_NAME
          USING ERRCODE = 'restrict_violation';
      END IF;
      FOREACH counter IN ARRAY ARRAY['generation', 'lease_fence', 'received_bytes', 'revision']
      LOOP
        IF (after ->> counter)::bigint < (before ->> counter)::bigint THEN
          RAISE EXCEPTION 'a % row only counts forward', TG_TABLE_NAME
            USING ERRCODE = 'restrict_violation';
        END IF;
      END LOOP;
      RETURN NEW;
    END; $$
    """

#: What a row's own trigger lets change; the first name is the column that settles it
#: (an issuance is settled when it is written).
_MUTABLE: Final[dict[str, tuple[str, ...]]] = {
    "file_publications": (
        "settled_at", "state", "fence", "revision", "touched_at",
        "lease_owner", "lease_fence", "lease_expires_at",
    ),
    "file_publication_parents": ("settled_at", "outcome", "pending_change_id"),
    "file_publication_items": (
        "settled_at", "state", "reason", "prior_stage", "generation", "ticket_expires_at",
        "received_bytes", "staged_version", "pending_change_id", "installed_version",
        "observed_at",
    ),
    "file_publication_issuances": ("issued_at",),
    "file_publication_attempts": (
        "settled_at", "outcome", "reason", "installed", "observed_version", "observed_length",
        "observed_sha256", "observed_at", "settled_fence",
    ),
    "file_publication_outbox": ("delivered_at",),
    "file_publication_reservations": (
        "closed_at", "state", "reserved_bytes", "reserved_inodes",
    ),
}  # fmt: skip

_LOCK: Final = (
    "LOCK TABLE "
    + ", ".join(f"knowledge.{name}" for name, _ddl, _indexes in _TABLES)
    + " IN ACCESS EXCLUSIVE MODE"
)
_REFUSE_DOWNGRADE: Final = """
    DO $$
    BEGIN
      IF EXISTS (SELECT 1 FROM knowledge.file_publications) THEN
        RAISE EXCEPTION 'refusing to downgrade b1d4d3c449c9: file publications exist'
          USING ERRCODE = 'restrict_violation';
      END IF;
    END; $$
    """


def upgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    for _name, ddl, indexes in _TABLES:
        op.execute(ddl)
        for index in indexes:
            op.execute(index)
    op.execute(_FORWARD)
    for name, mutable in _MUTABLE.items():
        arguments = ", ".join(f"'{column}'" for column in mutable)
        op.execute(
            f"CREATE TRIGGER {name}_move_forward BEFORE UPDATE OR DELETE ON knowledge.{name} "
            f"FOR EACH ROW EXECUTE FUNCTION "
            f"knowledge.a_file_publication_row_moves_forward({arguments})"
        )
        op.execute(
            f"CREATE TRIGGER {name}_refuse_truncate BEFORE TRUNCATE ON knowledge.{name} "
            f"FOR EACH STATEMENT EXECUTE FUNCTION "
            f"knowledge.file_workspace_relations_refuse_truncate()"
        )


def downgrade() -> None:
    op.execute(_LOCK_TIMEOUT)
    op.execute(_LOCK)
    op.execute(_REFUSE_DOWNGRADE)
    for name, _ddl, _indexes in reversed(_TABLES):
        op.execute(f"DROP TABLE knowledge.{name}")
    op.execute("DROP FUNCTION knowledge.a_file_publication_row_moves_forward()")
