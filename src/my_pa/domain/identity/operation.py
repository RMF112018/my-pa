"""The public capabilities and the purposes that may invoke them.

Binding capability to purpose in the domain keeps the rule in one place instead
of scattering it through transport or adapter conditionals.

**The failure mode here is silent, which is why both maps are exhaustive.**
`permitted_purposes` answers with the empty set for a capability nobody mapped,
so an unmapped member is denied for every purpose with no error anywhere — the
policy denial reads exactly like a deliberate one. `_OPERATOR_ONLY` fails the
other way: an unlisted member defaults to *not* operator-only, so a capability
that should have been restricted is silently open. Neither absence raises, so a
member added to `Capability` without a decision in both maps below is a defect
that no test of this module alone can see. `tests/unit/test_policy.py` compares
the mapping against the enum for exactly that reason.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from my_pa.domain.identity.purpose import Purpose

__all__ = [
    "AuthorizedCapability",
    "Capability",
    "NativeSourceCapability",
    "granted_purposes",
    "is_destructive_capability",
    "is_operator_only",
    "is_write_capability",
    "permitted_purposes",
]


class Capability(StrEnum):
    """Public capability names in the `my-pa-public-capabilities` v1 family."""

    CAPABILITIES_GET = "capabilities.get"
    SOURCES_LIST = "sources.list"
    SOURCES_METADATA = "sources.metadata"
    SOURCES_FETCH = "sources.fetch"
    SOURCES_STATUS = "sources.status"
    SOURCES_ENROLL = "sources.enroll"
    KNOWLEDGE_SEARCH = "knowledge.search"
    KNOWLEDGE_READ = "knowledge.read"
    # The sixteenth, and `5e2c7b0a94f6` carries the forward `ALTER` that admits
    # it — written before the member, for the reason the two below record.
    #
    # **A capability rather than a widening of `knowledge.read`.** `read`
    # answers *what* one stored record says inside one enrollment's grant;
    # `reveal` answers *why* a derived record exists, by returning the evidence
    # spans under it, the version and capture they lie in, and the derivation
    # trace from proposal through review case and decision to assertion and
    # promotion receipt. Those are different rows, a different scope — a capture
    # belongs to no enrollment — and a different answer, so one grant covering
    # both would let a request issued to read a record also traverse lineage.
    #
    # **`knowledge.` rather than `capture.`** because the question is about the
    # product's knowledge of a subject rather than about the capture plane's own
    # storage, and a caller holding a subject identifier does not know which
    # plane it came from. What the *build* can traverse is narrower than that
    # name, and Reveal says so in its answer rather than in its name: a subject
    # this evidence model does not cover is reported `unavailable` rather than
    # answered with an empty result.
    KNOWLEDGE_REVEAL = "knowledge.reveal"
    # The capture plane (`D-70`). `capture.create` is the name the canonical
    # package fixes in six places; the other three are this repository's choice
    # under `ADR-003:107`, which gives capability names to "an implementing work
    # package and its pull request". Two segments each, like the eight above,
    # and a domain act rather than CRUD — `revise` is ADR-003 clause 3's own
    # frame for an edit that appends a successor version.
    CAPTURE_CREATE = "capture.create"
    CAPTURE_REVISE = "capture.revise"
    CAPTURE_READ = "capture.read"
    CAPTURE_LIST = "capture.list"
    # The thirteenth, and it is a capability rather than a widening of
    # `knowledge.search` (`D-91`). `domain.identity.purpose` already argues why:
    # the knowledge plane is the *extraction* plane, and one grant spanning both
    # would let a `knowledge.read`-shaped request return raw user-authored
    # capture text. There is also no scope to share — `knowledge.search` is
    # scoped by enrollment and a capture belongs to none. The word `search`
    # bound to the capture noun is the canonical package's own
    # (`docs/specs/quick-capture/18_PROPOSED_API_AND_CONTRACT_PACKAGE.md:334`),
    # and two segments of `noun.verb` is the rule the four above follow.
    CAPTURE_SEARCH = "capture.search"
    # CRL-WP-03. Archive withdraws an owned root without deleting it; restore
    # returns it under then-current policy. Both are `capture_authoring` writes
    # and neither is additive, so the generated MCP tool carries
    # `destructive_hint`. The audit check that admits these capability tokens is restated
    # in place in revision `0641c354ca85` (MR-C20).
    CAPTURE_ARCHIVE = "capture.archive"
    CAPTURE_RESTORE = "capture.restore"
    # `review.list` and `review.decide` are the fourteenth and fifteenth, and
    # `3c8f1e2a5b74` already carries the forward `ALTER` that admits them — the
    # freeze is written before the members, because a member with no `ALTER`
    # leaves every test green and is refused by the stored constraint on the
    # first audited operation in the field. The members, commands, and handlers
    # land together because `adapters/mcp/tools` derives its tool set at import.
    REVIEW_LIST = "review.list"
    REVIEW_DECIDE = "review.decide"
    # The seventeenth, eighteenth and nineteenth, and `8f2b6c4d1a37` carries the
    # forward `ALTER` that admits all three — written before the members, for the
    # reason `5e2c7b0a94f6` records: a member with no `ALTER` leaves every test
    # green, because every test builds its database from scratch, and is refused
    # by the stored constraint on the first audited operation in the field.
    #
    # **`continuity.` rather than `knowledge.`** because these read the durable
    # continuity plane — Situations, Projects, Commitments, Decisions, Tasks —
    # which belongs to no enrollment and holds no extracted record. Reaching them
    # under a `knowledge.` name would tell a caller that a grant issued over the
    # extraction plane covers the Principal's own obligations, and it does not.
    #
    # **Three rather than one.** A single `continuity.read` would make the Pulse,
    # the Situation board and the Project list one grant, and they are three
    # different answers over three different row sets: Pulse *derives* and ranks,
    # Situations lists a partition, Projects lists another. `D-91`'s test — does
    # one name reach rows another does not — separates them.
    #
    # None is operator-only: each reads the acting Principal's own accepted
    # records, grants nothing, and promotes nothing.
    CONTINUITY_PULSE = "continuity.pulse"
    CONTINUITY_SITUATIONS = "continuity.situations"
    CONTINUITY_PROJECTS = "continuity.projects"
    CONTINUITY_PROJECTS_READ = "continuity.projects.read"
    # User-directed continuity writes. Three rather than one, by `D-91`:
    # `projects.create` writes a Project row, `situations.create` writes a
    # Situation row, and `tasks.create` writes a Task row. One grant covering
    # all three would let a request permitted to start a project also open a
    # situation and accept a task. None is operator-only: each writes the
    # acting Principal's own partition and grants nothing.
    #
    # `7c2e9b4a1d80` carries the forward `ALTER` that admits these three writes
    # and `continuity_authoring`.
    CONTINUITY_PROJECTS_CREATE = "continuity.projects.create"
    #: Versioned mutations of an existing Continuity Project. Two rather than
    #: one, by `D-91`: `projects.update` changes name, description, and/or
    #: nonterminal state, and `projects.close` is the only path that records
    #: `closed_at`. One grant covering both would let a request permitted to
    #: rename a project also close it. Neither is additive: each replaces state
    #: on an existing row. `c4f1a8e52d90` admits both names.
    CONTINUITY_PROJECTS_UPDATE = "continuity.projects.update"
    CONTINUITY_PROJECTS_CLOSE = "continuity.projects.close"
    CONTINUITY_SITUATIONS_CREATE = "continuity.situations.create"
    CONTINUITY_TASKS_CREATE = "continuity.tasks.create"
    # The twentieth, and `2d9f4a7c1e58` carries the forward `ALTER` that admits
    # it — written before the member, for the reason `5e2c7b0a94f6` records: a
    # member with no `ALTER` leaves every test green, because every test builds
    # its database from scratch, and is refused by the stored constraint on the
    # first audited operation in the field.
    #
    # **A capability rather than a widening of `sources.status`.** `D-91`'s test
    # is whether one name reaches rows another does not. `sources.status` answers
    # about **one named subject** — a source, an enrollment, an operation or an
    # object — inside a scope the Principal already holds, and its requested
    # scope is derived from that subject. `knowledge.coverage` names no subject at
    # all: it reads every enrollment the acting Principal holds at once, and it
    # reads `source_objects` rows that lie *outside* every one of them, which no
    # status request can reach through any subject it is able to name. Widening
    # `sources.status` to answer it would mean a request that named one source
    # returning counts about all of them, which is the silent scope escalation
    # `_requested_scope` exists to prevent.
    #
    # **And not a widening of `knowledge.search`.** That capability is scoped by
    # the enrollment the request names, and WP-23 makes a search *say* that its
    # answer does not span the corpus rather than letting it reach past the
    # enrollment to find out. Admitting the corpus read under the search name
    # would authorize exactly the reach that token exists to deny.
    #
    # **`knowledge.` rather than `sources.` or `continuity.`** because the answer
    # is about the extraction plane's coverage of what the Principal holds —
    # enrollments, enumerated objects, and outcomes — and not about a configured
    # source's own state, which is what the `sources.` family answers.
    #
    # Not operator-only: it grants nothing, writes nothing, and returns counts
    # over the acting Principal's own enrollments and no one else's.
    KNOWLEDGE_COVERAGE = "knowledge.coverage"
    # The managed-document plane (WP-28), and `6b3d9a2f8c14` carries the forward
    # `ALTER` that admits all six — written before the members, for the reason
    # `5e2c7b0a94f6` records: a member with no `ALTER` leaves every test green,
    # because every test builds its database from scratch, and is refused by the
    # stored constraint on the first audited operation in the field.
    #
    # **Why they exist at all.** WP-27 shipped the managed-document write plane
    # with no seat, so `ManagedDocumentService` was reachable only from a
    # composition root and a managed write left no `knowledge.audit_events` row
    # — not even for a refusal. That was disclosed and bounded because nothing
    # could reach it; exposing the plane over a transport removes the bound, so
    # the seat lands before the transport does. `authorize()` writes the audit
    # row in the request's own transaction, so a seat *is* the audit.
    #
    # **`documents.` rather than `knowledge.` or `capture.`.** These reach
    # `knowledge.managed_documents` and its four sibling tables, which belong to
    # no enrollment, hold no extracted record and hold no user-authored capture.
    # A `knowledge.` name would tell a caller that a grant issued over the
    # extraction plane covers the product's own document custody, and a
    # `capture.` name would say the same of ADR-003's append-only records. Two
    # neutral segments of `noun.verb`, as `AGENTS.md` section 4 requires of every
    # external and MCP name.
    #
    # **Six rather than fewer, by `D-91`'s own test — does one name reach rows
    # another does not.** `create` writes a document that did not exist and
    # `revise` appends to one that did, which is the difference
    # `CreateManagedDocumentCommand` and `ReviseManagedDocumentCommand` already
    # make in the type rather than in a nullable field; conflating them would let
    # a grant issued to start a document rewrite every document the Principal
    # holds. `read` returns one version's metadata and, when asked, its bytes,
    # while `list` returns a page of documents and no bytes at all — one reaches
    # a body the other cannot. `archive` withdraws a document from the active set
    # and `restore` returns it: opposite transitions, and one grant covering both
    # would mean a request permitted to hide a document is also permitted to
    # un-hide one somebody else's session hid. And no write shares a name with a
    # read, which is the line `domain/identity/purpose.py` draws for the capture
    # plane and this plane is no different.
    #
    # None is operator-only. The test `_OPERATOR_ONLY` applies is whether the
    # capability *grants authority* — widens the scope a later request is
    # evaluated against — and none of these does: they write, read and transition
    # the acting Principal's own documents inside the acting Principal's own
    # partition, exactly as `capture.create` does for the capture plane. Archive
    # is a reversible transition and destroys nothing; there is no delete on this
    # plane at all, and `AGENTS.md` section 8.2 keeps irreversible destruction of
    # canonical data with the operator whether or not a seat exists for it.
    DOCUMENTS_CREATE = "documents.create"
    DOCUMENTS_REVISE = "documents.revise"
    DOCUMENTS_READ = "documents.read"
    DOCUMENTS_LIST = "documents.list"
    DOCUMENTS_ARCHIVE = "documents.archive"
    DOCUMENTS_RESTORE = "documents.restore"
    # The `tasks.` read plane (WP-TM-03), and the forward `ALTER` that admits all
    # four lands with them, in the shape `6b3d9a2f8c14` set for the `documents.`
    # plane and for the reason `5e2c7b0a94f6` records: a member added here with
    # no widened constraint leaves every test green — every test builds its
    # database from scratch — and is refused by the stored check the first time
    # a real deployment serves the capability.
    #
    # **Four rather than one `tasks.read`, by `D-91`'s own test — does one name
    # reach rows another does not.** `read` answers about one named task;
    # `list` answers a bounded page of every task this Principal holds, filtered
    # by lifecycle state and priority; `search` answers the same page filtered by
    # a lexical match on the title instead of by a structured column; and
    # `history` answers the append-only mutation receipts for one task, which is
    # `knowledge.task_history` and not `knowledge.tasks` at all. A single name
    # covering the four would let a grant issued to look up one task by
    # identifier also enumerate every task the Principal holds, search all of
    # them, and read the mutation trail behind any of them — four different
    # answers over two different tables under one name.
    #
    # **`tasks.` rather than `continuity.` or `knowledge.`.** `WP-TM-01`'s
    # `domain.task.task.Task` is the richer per-task model this build is
    # growing deliberately apart from `situation.continuity.Task`'s two-state
    # shape, and `continuity.situations`/`continuity.projects`/`continuity.pulse`
    # read the accepted end of that older, coarser model. A `continuity.` name
    # here would tell a caller that a grant issued for the Pulse also reaches
    # the finer lifecycle, priority, and scheduling fields this plane adds, which
    # is not true today and need not become true for this package to ship.
    # `knowledge.` is the extraction plane's, scoped by enrollment, and a task
    # belongs to no enrollment — exactly the reasoning `capture.` and
    # `documents.` already state for themselves.
    #
    # **Read-only, and MCP-exposed for the first time.** WP-TM-01 built the
    # domain and schema and WP-TM-02 built the canonical mutation mechanism,
    # both deliberately unreachable from any transport. This package is the
    # first time a `tasks.` request can be made from outside this process, and
    # it admits only the four reads above — no create, update, or transition
    # capability is named here, because exposing mutation over MCP is a later
    # package's job (the plan's WP-TM-04), not this one's.
    #
    # None is operator-only: each reads the acting Principal's own tasks inside
    # the acting Principal's own partition, grants nothing, and promotes
    # nothing — exactly the test `_OPERATOR_ONLY` applies to every other read
    # capability above.
    TASKS_READ = "tasks.read"
    TASKS_LIST = "tasks.list"
    TASKS_SEARCH = "tasks.search"
    TASKS_HISTORY = "tasks.history"
    # The task plane's write capabilities (WP-TM-04), and the forward `ALTER`
    # that admits all five lands with them, in the shape `6b3d9a2f8c14` set for
    # the `documents.` plane and for the reason `5e2c7b0a94f6` records: a member
    # added here with no widened constraint leaves every test green — every test
    # builds its database from scratch — and is refused by the stored check the
    # first time a real deployment serves the capability.
    #
    # **Five rather than fewer, by `D-91`'s own test — does one name reach rows
    # another does not.** `create` writes a task that did not exist and `update`
    # modifies one that did, which is the difference `CreateTask` and `UpdateTask`
    # already make in the type rather than in a nullable field; conflating them
    # would let a grant issued to start a task rewrite every task the Principal
    # holds. `transition` moves a task through its lifecycle and is a distinct
    # operation from `update` because it carries closure evidence and enforces
    # terminal-state rules. `bulk_preview` and `bulk_confirm` are the two-phase
    # bulk operation: preview returns changes without applying them, confirm
    # applies them atomically. A grant issued to preview changes should not also
    # authorize applying them without the caller's explicit confirmation, so they
    # are separate capabilities.
    #
    # None is operator-only. The test `_OPERATOR_ONLY` applies is whether the
    # capability *grants authority* — widens the scope a later request is
    # evaluated against — and none of these does: they write the acting
    # Principal's own tasks inside the acting Principal's own partition, exactly
    # as `documents.create` does for the managed-document plane. No write shares
    # a name with a read, which is the line `domain/identity/purpose.py` draws
    # for the capture plane and this plane is no different.
    TASKS_CREATE = "tasks.create"
    TASKS_UPDATE = "tasks.update"
    TASKS_TRANSITION = "tasks.transition"
    TASKS_BULK_PREVIEW = "tasks.bulk_preview"
    TASKS_BULK_CONFIRM = "tasks.bulk_confirm"
    # WP-TUX-01: append-only Task comments. `list` is a read over the comment
    # child of a Principal-owned Task; `create` inserts one comment row and
    # never advances `Task.version` or writes `TaskHistoryEntry`. Separate from
    # `tasks.read`/`tasks.create` by `D-91`: a grant to read or create a Task
    # is not a grant to read or append its comment thread.
    TASKS_COMMENTS_LIST = "tasks.comments.list"
    TASKS_COMMENTS_CREATE = "tasks.comments.create"
    # The Commitment plane (WP-TM-05). `COMMITMENTS_READ`/`COMMITMENTS_LIST`
    # are the two direct reads, over `knowledge.commitments`, exactly
    # parallel to `TASKS_READ`/`TASKS_LIST`. `COMMITMENTS_WAITING_ON` is a
    # third read rather than a filter on `COMMITMENTS_LIST`: it answers a
    # different question ("what am I waiting on", assembled from accepted
    # `OWED_TO_PRINCIPAL` Commitments plus linked `WAITING`/Follow-Up Task
    # state) over two tables rather than one, and no new table or store backs
    # it — see `application.service`'s handler. `COMMITMENTS_CREATE`/
    # `COMMITMENTS_CLOSE` are the two writes `CommitmentManagementService`
    # exposes; there is no update capability beyond closure because that
    # service names no other Commitment mutation. None of the five is
    # operator-only, for the identical reason the task plane's own nine are
    # not: each reads or writes the acting Principal's own Commitments inside
    # the acting Principal's own partition, granting nothing and promoting
    # nothing.
    COMMITMENTS_READ = "commitments.read"
    COMMITMENTS_LIST = "commitments.list"
    COMMITMENTS_SEARCH = "commitments.search"
    COMMITMENTS_HISTORY = "commitments.history"
    COMMITMENTS_WAITING_ON = "commitments.waiting_on"
    COMMITMENTS_CREATE = "commitments.create"
    COMMITMENTS_UPDATE = "commitments.update"
    COMMITMENTS_CLOSE = "commitments.close"
    # A capability rather than a widening of `knowledge.search`. **A new purpose
    # rather than `knowledge_search`.** `D-91`'s test is whether reuse would
    # widen the grant, and here it would: `knowledge.search` is scoped by one
    # enrollment on the extraction plane, while `context.prepare` is the
    # assembly that will (WP-KC-02) cite capture and continuity rows that
    # search cannot reach. One grant covering both would let a request issued
    # to search one enrollment also pack user-authored notes and accepted
    # continuity — the silent escalation `purpose.py` exists to refuse.
    #
    # Not operator-only: it grants nothing, writes nothing, and returns a
    # bounded package of the acting Principal's own authorized evidence.
    # Remotely grantable for the same reason `knowledge.search` is: a ChatLLM
    # needs this before answering questions that depend on personal context.
    #
    # Alembic revision `8a1c4e7b2d90` admits the live vocabulary. A stored
    # `capability_is_known` constraint before that revision refuses the name.
    CONTEXT_PREPARE = "context.prepare"
    # A capability rather than a widening of `context.prepare`. Prepare is a
    # read of authorized evidence; feedback writes a reversible ranking
    # preference. One grant covering both would let a request issued to assemble
    # a packet also mutate later ranking — the silent escalation `purpose.py`
    # exists to refuse. Not operator-only: it writes the acting Principal's own
    # partition and grants nothing. It cannot change canonical facts, authority,
    # source scope, or lifecycle.
    #
    # Alembic revision `c6f1a8d3e204` admits the live vocabulary. A stored
    # `capability_is_known` constraint before that revision refuses the name.
    CONTEXT_FEEDBACK = "context.feedback"
    # A pair of capabilities rather than a widening of `knowledge.search`,
    # `knowledge.read`, `review.decide`, or `context.prepare` (`D-91`). Search
    # and read are the extraction plane, scoped by enrollment. Review decides
    # canonical change state. Prepare assembles a cross-plane packet. None of
    # those is "return one immutable GoodNotes page-version handle" or "accept a
    # structured semantic proposal without reconciling it". One grant covering
    # both of these would let a request issued to fetch work also submit a
    # proposal, so the names stay distinct. Two-segment `noun.verb`, no
    # former-employer branding.
    #
    # Neither is operator-only: each operates on the acting Principal's own
    # partition and grants no authority. Alembic revision `d7e1a4c8b926` admits
    # the live vocabulary.
    GOODNOTES_WORK = "goodnotes.work"
    GOODNOTES_PROPOSE = "goodnotes.propose"
    # A capability rather than a widening of `goodnotes.work` or `knowledge.read`.
    # `D-91`'s test: would reuse widen the grant? Yes. `goodnotes.work` returns a
    # digest/handle and renderer provenance with no page bytes. `knowledge.read`
    # is one enrollment's extraction plane. Admitting the pinned visual raster
    # under either would let a grant issued to fetch metadata or search extracted
    # text also retrieve handwriting pixels. Alembic revision `a4d9c2e7b815`
    # admits the live vocabulary. Not operator-only: it reads the acting
    # Principal's own partition and grants no authority.
    GOODNOTES_CONTENT = "goodnotes.content"
    # Authenticated scheduled-client control plane. Pull claims or reuses a
    # bounded assignment, complete advances it, and status discloses only
    # content-free progress. Principal, client, work, result, and replay
    # identities are server-owned rather than fields on these public requests.
    GOODNOTES_PULL = "goodnotes.pull"
    GOODNOTES_COMPLETE = "goodnotes.complete"
    GOODNOTES_STATUS = "goodnotes.status"
    # Browser query/read/correct contracts (UI-IMP-WP21). Separate names rather
    # than a widening of `goodnotes.work`, `goodnotes.content`, or
    # `goodnotes.propose` (`D-91`): a grant issued to fetch a page-version
    # handle, retrieve raster bytes, or submit an analyzer proposal must not
    # also list notebooks, search metadata, or append an operator correction.
    # Lists and search are reads. `goodnotes.correct` is an additive
    # product-owned revision write and does not overwrite the source raster.
    GOODNOTES_NOTEBOOKS_LIST = "goodnotes.notebooks.list"
    GOODNOTES_PAGES_LIST = "goodnotes.pages.list"
    GOODNOTES_RUNS_LIST = "goodnotes.runs.list"
    GOODNOTES_READ = "goodnotes.read"
    GOODNOTES_SEARCH = "goodnotes.search"
    GOODNOTES_CORRECT = "goodnotes.correct"
    # Connected-MCP B0 prediction-acquisition workflow. A pair of names rather than a
    # widening of `goodnotes.work` / `goodnotes.content` (`D-91`): those remain
    # the stdio-isolated analyzer plane. ChatLLM initiates a repetition through
    # production `my-pa` MCP; the server owns campaign identity, stdio lifecycle,
    # and capture persistence. Alembic revision `c4b0a1d9e827` admits the live
    # vocabulary. Neither is operator-only: each operates on the acting
    # Principal's own partition. Real handwriting remains fail-closed.
    GSQS_START = "gsqs.start"
    GSQS_STATUS = "gsqs.status"
    # Intelligence Artifact / Report plane. Twenty-six `reports.*` names rather than a
    # widening of `capture.*`, `documents.*`, `knowledge.*`, or `context.*`
    # (`D-91`). Capture is user-authored notes. Documents are managed bytes.
    # Knowledge is enrollment-scoped extraction. Context assembles a retrieval
    # packet. None of those is "begin a Morning Intelligence cycle", "commit an
    # immutable pipeline artifact", or "resolve the exact fan-in set for one
    # cycle run". Writes and reads stay distinct: a grant issued to commit a
    # Collector must not also authorize reading another Principal's Brief, and
    # a grant issued to read a Brief must not authorize writing one. Alembic
    # revision `e9b2c4d7a150` admits the live vocabulary.
    #
    # None is operator-only: each reads or writes the acting Principal's own
    # partition and grants no authority. Production remote grants stay off;
    # this only names the capabilities.
    REPORTS_BEGIN_CYCLE = "reports.begin_cycle"
    REPORTS_COMMIT = "reports.commit"
    REPORTS_RECORD_RUN_STATE = "reports.record_run_state"
    REPORTS_READ = "reports.read"
    REPORTS_LATEST = "reports.latest"
    REPORTS_LIST = "reports.list"
    REPORTS_SEARCH = "reports.search"
    REPORTS_RESOLVE_SET = "reports.resolve_set"
    #: The per-Principal report type registry (revision `a591b81f10a2`). `create`
    #: registers one additive client kind at one of the five stages -- insert
    #: only, never a redefinition of a built-in kind or of a kind already
    #: registered differently -- and `list` returns the built-in kinds merged
    #: with the acting Principal's own client kinds. No retirement name: a kind
    #: names committed, immutable artifacts, so retiring one would orphan them.
    REPORTS_TYPES_CREATE = "reports.types.create"
    REPORTS_TYPES_LIST = "reports.types.list"
    #: The general (standalone) report plane (Reports Modernization WP02,
    #: revision `4c37731671fc`). `publish` writes a new Principal-owned report
    #: root at version 1 with a title and an inline content object -- no cycle
    #: run, stage, producer, focus area or source lane -- and never a row in a
    #: `knowledge.intelligence_*` table. `reports.read` reads it by its `grpt_`
    #: identifier. Insert-only: a publish reaches no existing report.
    REPORTS_PUBLISH = "reports.publish"
    #: Mutable management of a standalone report (Reports Modernization WP03).
    #: `update` appends version N+1 of an `active` report under an
    #: `expected_version` CAS (an archived or trashed report is refused until
    #: restored); `history` pages its version or lifecycle ledger, oldest first.
    #: `archive`, `delete` and `restore` move its lifecycle under an
    #: `expected_lifecycle_revision` CAS: `delete` moves it to the recoverable
    #: Trash and never removes a row, and `restore` returns it to the state the
    #: delete recorded. Every version, content object, manifest and association
    #: stays exactly as written. The three lifecycle writes take
    #: `report_lifecycle` only, never `report_authoring` (least privilege).
    REPORTS_UPDATE = "reports.update"
    REPORTS_HISTORY = "reports.history"
    REPORTS_ARCHIVE = "reports.archive"
    REPORTS_DELETE = "reports.delete"
    REPORTS_RESTORE = "reports.restore"
    #: Operator custody of a standalone report (Reports Modernization WP05b).
    #: `hold.place` puts a legal hold on a report after sealing a digest-verified
    #: preservation copy of all its content; a held report cannot be moved to the
    #: Trash (archive, restore, update and reads are unaffected). `hold.release`
    #: lifts it and keeps the preservation copy. `retention.set` appends a new
    #: revision of the Principal's retention policy (unset by default; it gates
    #: only purge eligibility, and purge does not exist) and `retention.get`
    #: reads the policy, its history and, for one report, its purge eligibility.
    #: All four are operator-only, attested to the local operator surface, under
    #: their own purposes `report_hold` and `report_retention`.
    REPORTS_HOLD_PLACE = "reports.hold.place"
    REPORTS_HOLD_RELEASE = "reports.hold.release"
    REPORTS_RETENTION_SET = "reports.retention.set"
    REPORTS_RETENTION_GET = "reports.retention.get"
    #: Bounded chunked transfer of standalone report content (Reports
    #: Modernization WP06). `transfer.begin` opens a keyed, client-bound upload
    #: session declaring the format, encoding, staged byte count and sha256;
    #: `transfer.append` stages one fixed-size chunk (262,144 raw bytes, every
    #: chunk but the last full, at most 64); `transfer.finalize` verifies the
    #: whole staged content through the one content pipeline and returns a
    #: one-use content token that `reports.publish` / `reports.update` consume;
    #: `transfer.abort` ends an uncommitted upload. None creates a report or
    #: destroys a content object, so the four writes are additive.
    #: `transfer.read_chunk` reads a verified byte range of one version's decoded
    #: or original content, with `reports.read`'s visibility. Client-usable,
    #: under the existing `report_authoring` / `report_read` purposes.
    REPORTS_TRANSFER_BEGIN = "reports.transfer.begin"
    REPORTS_TRANSFER_APPEND = "reports.transfer.append"
    REPORTS_TRANSFER_FINALIZE = "reports.transfer.finalize"
    REPORTS_TRANSFER_ABORT = "reports.transfer.abort"
    REPORTS_TRANSFER_READ_CHUNK = "reports.transfer.read_chunk"
    # The relationship-intelligence entity plane. Fifty-five `entities.` names
    # over `knowledge.entities` and the tables around it, declared in four
    # blocks by the package that added each: WP-RI-05's six reads here, then
    # WP-RI-A-02's twelve, WP-RI-A-03's seven and WP-RI-A-04's three.
    # Alembic revision `c1a7e4b93d58` admits the first five and the
    # `entity_read` purpose, `e4d7b2f9a316` the sixth, and `823e23b6cc63` the
    # remaining twenty-two together with `entity_authoring` and
    # `entity_observation_ingest`; the freeze is written before the members,
    # because a member with no `ALTER` leaves every test green and is refused by
    # the stored constraint on the first audited operation in the field.
    #
    # `D-91`'s test, applied once for the family: would reuse widen the grant?
    # Yes, in both directions. `knowledge.search` is the extraction plane and
    # would have to return who a person is; `entities.search` would have to
    # return extracted document text. They are different custody planes over
    # different tables.
    #
    # Six rather than one, because they answer different questions and a caller
    # granted one has no occasion to hold the others. `search` is a name-shaped
    # lookup over a Principal's own entities. `get` is one entity by identifier.
    # `resolve` answers "who is this reference", and is the one whose answer can
    # be *ambiguous on purpose*. `context` assembles a bounded card. `relationships`
    # walks one entity's typed edges to depth one. `unresolved_mentions` lists the
    # references nothing has placed, admitted later by `e4d7b2f9a316`. None of them
    # writes, which is why `_PERMITTED_PURPOSES` maps every one of them to a
    # single read purpose. **The plane as a whole is no longer read-only** --
    # the three blocks below add four further reads and eighteen writes, and
    # each records what its own package changed and what it did not.
    #
    # Not operator-only: each reads the acting Principal's own partition and
    # grants no authority. Withholding from a process that has not enabled the
    # plane is `_ENTITY_CAPABILITIES` in `application.service`, not this flag —
    # operator-only is about who may call a capability, and composition gating is
    # about whether this build serves it at all.
    ENTITIES_SEARCH = "entities.search"
    ENTITIES_GET = "entities.get"
    ENTITIES_RESOLVE = "entities.resolve"
    ENTITIES_CONTEXT = "entities.context"
    ENTITIES_RELATIONSHIPS = "entities.relationships"
    #: The queue of references nothing has placed. Named for exactly what it
    #: returns: `entities.mentions` would read as every mention, and this answers
    #: only the unresolved ones, which is the whole of its use.
    ENTITIES_UNRESOLVED_MENTIONS = "entities.unresolved_mentions"
    # WP-RI-A-02: the entity plane's authoring half, and the first block here to
    # write anything. Two more reads and ten writes, and the comment above --
    # "this plane has no write capability at all" -- was true of the reads-only
    # build it was written for and is not true after this package. The reason it
    # was true is worth keeping: nothing in this build could *author* an
    # identity, so a write purpose would have been a purpose no capability
    # permitted. There is one now, and it is
    # `entity_authoring`.
    #
    # **The two new reads exist because the writes do.** A caller that may
    # retire an identifier has to be able to see which identifiers there are and
    # which of them are still active, and `entities.context` cannot answer that:
    # it is one bounded card that truncates, and it discloses neither state nor
    # a continuation for either collection. So `identifiers.list` and
    # `aliases.list` are the paged, filterable reads the lifecycle writes are
    # driven from. They map to `entity_read` with the other six, on the argument
    # that module already makes for the family: they read the same rows under
    # the same authority and a purpose apiece would separate nothing.
    #
    # **Ten writes rather than four, and the split is by what a grant reaches.**
    # `create`/`update`/`archive`/`restore` change what an entity *is*;
    # `identifiers.*` change which external addresses resolve to it, which is
    # the half that decides whether a stranger's mail lands on this person; and
    # `aliases.*` change what it may be called, which resolves nothing on its
    # own because section 15.2 says names alone are insufficient. `bind`,
    # `retire` and `supersede` are three rather than one for the reason
    # `tasks.bulk_preview` and `tasks.bulk_confirm` are two: a grant issued to
    # record a new address has no occasion to also withdraw the one that is
    # there, and superseding is both at once and says so.
    #
    # `D-91`'s test, applied to the family: would reuse widen the grant? There
    # is nothing to reuse -- no capability in this build writes
    # `knowledge.entities` -- so the question is whether these should have been
    # folded into `entities.update`. They should not: an update naming an
    # `identifiers` array would make one grant reach identity bindings, and the
    # whole argument for the split is that it must not.
    #
    # Not operator-only, on the argument the six reads make: each writes the
    # acting Principal's own partition and none widens the scope a later request
    # is evaluated against, which is the property that puts `sources.enroll`
    # there. Withholding them from a build that has not enabled the plane is
    # `_ENTITY_CAPABILITIES` in `application.service`.
    ENTITIES_IDENTIFIERS_LIST = "entities.identifiers.list"
    ENTITIES_ALIASES_LIST = "entities.aliases.list"
    ENTITIES_CREATE = "entities.create"
    ENTITIES_UPDATE = "entities.update"
    ENTITIES_ARCHIVE = "entities.archive"
    ENTITIES_RESTORE = "entities.restore"
    ENTITIES_IDENTIFIERS_BIND = "entities.identifiers.bind"
    ENTITIES_IDENTIFIERS_RETIRE = "entities.identifiers.retire"
    ENTITIES_IDENTIFIERS_SUPERSEDE = "entities.identifiers.supersede"
    ENTITIES_ALIASES_ADD = "entities.aliases.add"
    ENTITIES_ALIASES_RETIRE = "entities.aliases.retire"
    ENTITIES_ALIASES_SUPERSEDE = "entities.aliases.supersede"

    # The directed-relationship write family (WP-RI-A-03). One read and six
    # writes over the two tables that carry *directed* fact: `entity_assignments`
    # and `entity_relationships`. Phase A's single revision `823e23b6cc63`
    # carries the forward `ALTER` admitting all seven; the members were written
    # here before it existed, for the reason the six reads above were, and the
    # consequence was stated plainly at the time -- without that revision the
    # stored `capability_is_known` CHECK refuses the audit row, so an end-to-end
    # call fails at the audit sink rather than in this file.
    #
    # **Three segments rather than two, and only on this family.** Every earlier
    # capability is `plane.verb`, and `entities.create` would have been that
    # shape -- but it would also have been a lie about what it creates. The
    # entity plane holds five record families and this package writes two of
    # them, so the name has to say which; `entities.assignments.create` and
    # `entities.relationships.create` are two different acts on two different
    # tables with two different semantic identities, and a single
    # `entities.create` covering both would be one grant reaching both. The
    # middle segment is the record family, and it is the only thing that makes
    # the pair distinguishable where grants are decided.
    #
    # `entities.assignments.list` is a read and takes `entity_read`, because it
    # returns rows `entities.context` and `entities.relationships` already reach
    # under that purpose. It is a capability of its own rather than a widening
    # of `entities.relationships` on `D-91`'s test read the other way: an
    # assignment is not an edge -- it binds one entity to a scope with a role,
    # where an edge binds two entities -- so serving both from one name would
    # make a caller that wanted one page of edges receive a second record family
    # it did not ask for and cannot page independently.
    #
    # **The six writes are `revise`/`end`, never `update`/`delete`.** ADR-003
    # clause 3's frame: an edit appends, and withdrawal is a lifecycle
    # transition that keeps the row. There is no capability that destroys an
    # assignment or an edge, for the reason there is no
    # `relationship_memory.delete` -- and correction of what a record *means*
    # (its type, its endpoints, its scope) is not an edit at all: it is `end`
    # followed by `create`, because those fields are the record's identity and
    # editing identity in place rewrites history rather than recording it.
    #
    # Not operator-only. These write canonical fact about the acting Principal's
    # own entities and grant no authority -- none of them widens the scope a
    # later request is evaluated against, which is the property that puts
    # `sources.enroll` there. Withholding them from a build that has not enabled
    # the plane is `_ENTITY_CAPABILITIES` in `application.service`.
    ENTITIES_ASSIGNMENTS_LIST = "entities.assignments.list"
    ENTITIES_ASSIGNMENTS_CREATE = "entities.assignments.create"
    ENTITIES_ASSIGNMENTS_REVISE = "entities.assignments.revise"
    ENTITIES_ASSIGNMENTS_END = "entities.assignments.end"
    ENTITIES_RELATIONSHIPS_CREATE = "entities.relationships.create"
    ENTITIES_RELATIONSHIPS_REVISE = "entities.relationships.revise"
    ENTITIES_RELATIONSHIPS_END = "entities.relationships.end"

    #: WP-RI-A-04. One read and two writes, the last of Phase A's four blocks.
    #:
    #: `entities.observations.list` is the second read of the observation table
    #: and is not a widening of `entities.unresolved_mentions`: that one answers
    #: "what could nobody place", and this one answers "what has this plane been
    #: told, and what happened to it" -- including the mentions that *were*
    #: placed, which the queue by definition never shows. Both withhold the
    #: observed text; neither is a way to read it back.
    #:
    #: `entities.observe` records evidence and creates nothing. Its own name
    #: rather than an `entities.create`, because those are different acts with
    #: different authority: section 12.2 says a source record "does not become
    #: the canonical person by itself", and a capability called `create` would
    #: be the first half of building one that did.
    #:
    #: `entities.unresolved_mentions.resolve` decides one mention. Named as the
    #: queue's own verb rather than `entities.link`, because four of its five
    #: dispositions link nothing: three are refusals and one creates. A name
    #: that promised a link would describe the minority of what it does.
    ENTITIES_OBSERVATIONS_LIST = "entities.observations.list"
    ENTITIES_OBSERVE = "entities.observe"
    ENTITIES_UNRESOLVED_MENTIONS_RESOLVE = "entities.unresolved_mentions.resolve"

    #: Phase B's three additions to this plane, and they divide into two very
    #: different authorities that happen to share a name prefix.
    #:
    #: `entities.proposals.create` is the *producer's* whole write surface. It
    #: asks for a mutation and performs none, which is why it is not operator-only
    #: and why it carries a purpose of its own rather than `entity_authoring`: a
    #: rule, a source worker or a local model may hold it, and holding it must
    #: not amount to holding the thirty-eight entity writes above. Operator §16 lists it
    #: among the capabilities a producer client may have, beside
    #: `entities.observe` and `review.list`, and beside no disposition at all.
    #:
    #: `entities.merge.preview` and `entities.merge` are **operator-only**, and
    #: they are the first knowledge-plane members of `_OPERATOR_ONLY` — every
    #: other member is source enrollment or a native-host command. The argument
    #: that kept the capture, review and memory planes out of that set is the
    #: one that puts these two in: `_OPERATOR_ONLY` asks whether a capability
    #: *widens the scope a later request is evaluated against*. Deciding a review
    #: promotes the Principal's own proposal about the Principal's own capture
    #: and widens nothing. A merge collapses two identities into one, and every
    #: alias, identifier, assignment, edge, observation and memory that named the
    #: merged-away entity is thereafter reached through the survivor — so a grant
    #: issued before the merge reaches records it did not reach before. That is
    #: the widening `sources.enroll` is here for, arriving on the knowledge
    #: plane for the first time.
    #:
    ENTITIES_PROPOSALS_CREATE = "entities.proposals.create"
    ENTITIES_MERGE_PREVIEW = "entities.merge.preview"
    ENTITIES_MERGE = "entities.merge"
    # Final identity-recovery surface. History is a Principal-scoped read over
    # the authoritative mutation and identity-operation ledgers. Split uses the
    # same two-gate preview/apply shape as merge: the preview persists an exact,
    # expiring plan and the apply consumes it atomically. Both split operations
    # are operator-only identity correction; history grants no authority.
    ENTITIES_IDENTITY_HISTORY = "entities.identity_history"
    ENTITIES_SPLIT_PREVIEW = "entities.split.preview"
    ENTITIES_SPLIT = "entities.split"

    #: `RI-ENT-WP-10`. Five reads over the six Entity-bound record families —
    #: typed names, the organization profile, addresses, communication methods,
    #: project participations and person/organization affiliations — which this
    #: plane has stored since `RI-ENT-WP-02`..`WP-06b` and published through no
    #: capability at all. Every one of the five is a read; none of them appears
    #: in `_WRITE_CAPABILITIES`, `_ADDITIVE_WRITE_CAPABILITIES`, `_OPERATOR_ONLY`
    #: or any other write register, and all five map to `Purpose.ENTITY_READ`.
    #:
    #: **`entities.profile` is a new name rather than a widening of
    #: `entities.context`.** The card that capability returns is a fixed twelve
    #: keys that existing callers parse, and adding collections to it would
    #: change a response every one of them already reads — the compatibility
    #: table classes that as breaking. `entities.context` summarises *who this
    #: is* out of aliases, identifiers, assignments, edges, observations and
    #: memories; `entities.profile` returns *what is recorded about them* out of
    #: the six record families, which is a different set of tables answering a
    #: different question. `D-91`'s test the other way: a caller granted one has
    #: no occasion to hold the other, and neither answer contains the other's.
    #:
    #: **The paged names exist because `entities.profile` is bounded.** The
    #: composite carries a per-collection ceiling and discloses when it hit one,
    #: exactly as the context card does, and it issues no cursor — so a caller
    #: whose entity has more names, addresses, communication methods or
    #: participations than the ceiling admits needs somewhere to go, and these
    #: are it. Each covers one family, keyset-paged on that family's own primary
    #: key. The organization profile has no such name and needs none: it is one
    #: row per entity by construction, and the affiliation families are read
    #: whole within the composite's own bound.
    ENTITIES_PROFILE = "entities.profile"
    ENTITIES_NAMES_LIST = "entities.names.list"
    ENTITIES_ADDRESSES_LIST = "entities.addresses.list"
    ENTITIES_COMMUNICATION_LIST = "entities.communication.list"
    ENTITIES_PARTICIPATIONS_LIST = "entities.participations.list"
    #: `UI-IMP-WP15`. A seeded, SQL-bounded 1-hop or 2-hop graph over
    #: `entity_assignments` and `entity_relationships`. Not a widening of
    #: `entities.relationships`: that page is depth-one and 1-hop only
    #: (`RI-PR135-MAJOR-001`), and a browser that chained it would invent a
    #: walk, treat a truncated hub as complete, and derive authority the
    #: server owns. A caller granted one has no occasion to hold the other.
    #: Maps to `Purpose.ENTITY_READ` with the other identity-plane reads.
    ENTITIES_GRAPH = "entities.graph"

    #: `RI-ENT-WP-11`, the write half of the same six record families
    #: `RI-ENT-WP-10` published as reads. `RI-ENT-WP-08` gave every family a
    #: writer and no capability reached one, so the plane could store a typed
    #: name and had no name for recording one. These are the names.
    #:
    #: **Three verbs per family, and the third is never `delete`.** ADR-003
    #: clause 3's frame, the one the directed family already keeps: an addition
    #: appends, a correction is a *supersession* -- a new row, the predecessor
    #: marked superseded -- and a withdrawal is a lifecycle transition that keeps
    #: the row and its history. There is no capability that destroys a name, an
    #: address, a channel, a participation or an affiliation, for the reason
    #: there is no `relationship_memory.delete`.
    #:
    #: **The verb spelling is inconsistent across the five families and is the
    #: accepted contract.** Names supersede where the other four revise, and the
    #: first three families retire where the last two end. That came out of the
    #: source audit that fixed this vocabulary, and normalizing it here would
    #: rename a published capability to make a table look tidy. What matters is
    #: that `supersede` and `revise` are the *same act* -- both reach the
    #: family's `correct_*` verb, both mint a successor row and mark the
    #: predecessor superseded, and neither edits anything in place.
    #:
    #: **There is no `entities.profile.save` and there will not be one.** A
    #: capability that took the whole profile as a field map would be a mass
    #: assignment: one grant able to rewrite every family at once, with no
    #: per-family authority and no `expected_version` for any row it touched.
    #: One narrow name per act is the shape that makes each write refusable on
    #: its own.
    #:
    #: Every one carries an `idempotency_key`, and every correction and
    #: withdrawal carries an `expected_version`. All fifteen are
    #: `Purpose.ENTITY_AUTHORING`, reusing the purpose the directed writes hold
    #: rather than minting one: they write canonical fact about the acting
    #: Principal's own entities, which is exactly what that purpose names.
    #:
    #: Not operator-only, on the argument the directed six make: none of them
    #: widens the scope a later request is evaluated against, which is the
    #: property that puts `sources.enroll` there. Withholding them from a build
    #: that has not enabled the plane -- or has enabled it with writes off -- is
    #: `_ENTITY_CAPABILITIES` and `_ENTITY_WRITE_CAPABILITIES` in
    #: `application.service`.
    ENTITIES_NAMES_ADD = "entities.names.add"
    ENTITIES_NAMES_SUPERSEDE = "entities.names.supersede"
    ENTITIES_NAMES_RETIRE = "entities.names.retire"
    ENTITIES_ADDRESSES_ADD = "entities.addresses.add"
    ENTITIES_ADDRESSES_REVISE = "entities.addresses.revise"
    ENTITIES_ADDRESSES_RETIRE = "entities.addresses.retire"
    ENTITIES_COMMUNICATION_ADD = "entities.communication.add"
    ENTITIES_COMMUNICATION_REVISE = "entities.communication.revise"
    ENTITIES_COMMUNICATION_RETIRE = "entities.communication.retire"
    ENTITIES_PARTICIPATIONS_CREATE = "entities.participations.create"
    ENTITIES_PARTICIPATIONS_REVISE = "entities.participations.revise"
    ENTITIES_PARTICIPATIONS_END = "entities.participations.end"
    ENTITIES_AFFILIATIONS_CREATE = "entities.affiliations.create"
    ENTITIES_AFFILIATIONS_REVISE = "entities.affiliations.revise"
    ENTITIES_AFFILIATIONS_END = "entities.affiliations.end"

    # The Relationship Memory plane: durable, entity-bound knowledge the user
    # meant to keep. **A family of its own rather than an `entities.update`**,
    # and the naming is a policy decision rather than a style one. These
    # capabilities reach a different record class from entity identity, aliases,
    # assignments and edges, and one grant spanning both would let a client
    # issued authority to correct a misspelled name also read and write private
    # notes about the person. The noun is what makes the sensitive class legible
    # where grants are decided.
    #
    # Eight original read/write capabilities, followed below by the ninth,
    # producer-only capability. Separately, there is no
    # `relationship_memory.delete`: archive is reversible and history is
    # retained, hard deletion is unresolved by ADR-003 and reserved to the
    # operator, and a capability name for it would be the first half of building
    # one.
    #
    # Not operator-only, on the argument `_OPERATOR_ONLY` makes for the capture
    # plane: these write and read content the acting Principal already owns and
    # grant no authority — none of them widens the scope a later request is
    # evaluated against, which is the property that puts `sources.enroll` there.
    # Withholding them from a build that has not enabled the plane is
    # `_RELATIONSHIP_MEMORY_CAPABILITIES` in `application.service`, for the
    # reason the entity comment beside it gives.
    RELATIONSHIP_MEMORY_CREATE = "relationship_memory.create"
    RELATIONSHIP_MEMORY_GET = "relationship_memory.get"
    RELATIONSHIP_MEMORY_LIST = "relationship_memory.list"
    RELATIONSHIP_MEMORY_SEARCH = "relationship_memory.search"
    RELATIONSHIP_MEMORY_HISTORY = "relationship_memory.history"
    RELATIONSHIP_MEMORY_REVISE = "relationship_memory.revise"
    RELATIONSHIP_MEMORY_ARCHIVE = "relationship_memory.archive"
    RELATIONSHIP_MEMORY_RESTORE = "relationship_memory.restore"

    #: The ninth, and it is the producer's and not the user's. Operator §12
    #: keeps `relationship_memory.create` for a person saying "remember this"
    #: and routes everything a rule, a source or a local model derived through
    #: here, where it lands as a candidate awaiting Review and never as an
    #: active memory. Not operator-only, on the argument the eight above are
    #: not: it writes a request about the acting Principal's own subject and
    #: grants nothing. The separation that matters for it is the *purpose*, not
    #: the operator flag — a producer holding this must not thereby hold
    #: `relationship_memory.create`, and `_PERMITTED_PURPOSES` is where that is
    #: decided.
    RELATIONSHIP_MEMORY_PROPOSE = "relationship_memory.propose"

    #: `UI-IMP-WP17`. A Principal-owned canvas overlay keyed by focus and/or
    #: scope entity, not a widening of `entities.graph`: that capability returns
    #: a seeded neighborhood, and this one stores arrangement the graph does
    #: not. Maps to `canvas_workspace_read` / `canvas_workspace_authoring`
    #: rather than `entity_read` / `entity_authoring` or `capture_authoring`;
    #: `purpose.py` records why. Get is a read (missing overlay is empty, not
    #: an error). Put is a write and is in `_WRITE_CAPABILITIES`; it is not
    #: additive, because a later put replaces the stored positions under
    #: optimistic concurrency. Neither is operator-only.
    CANVAS_WORKSPACE_GET = "canvas.workspace.get"
    CANVAS_WORKSPACE_PUT = "canvas.workspace.put"

    #: `PC-CM-IMP-WP04` and Run 01. The ten Constraint Management reads, and
    #: nothing else: a grant issued over this family cannot reach authoring or
    #: SharePoint synchronisation. Each implemented name
    #: is served by exactly one method of `application.constraints`'s read
    #: service, which is where every derived flag — Overdue, Due Soon, In My
    #: Court, the recent filters, the grouping, the cursor and the overview
    #: formulas — is decided; the capability admits that answer to a transport
    #: and recomputes no part of it.
    #:
    #: **`constraint_categories.list` rather than `constraints.categories.list`,**
    #: because a Category is not a Constraint. It is the Project's own
    #: classification scheme, readable when the Register is empty, and folding it
    #: under the `constraints.` prefix would make a grant issued to read the
    #: scheme look like one issued to read the records filed under it.
    #:
    #: None of these reads is in `_WRITE_CAPABILITIES`, `_ADDITIVE_WRITE_CAPABILITIES`
    #: or `_OPERATOR_ONLY`, and each absence is a decision rather than an
    #: omission. They change no product-owned state, so the write sets would be
    #: false; and none widens the scope a later request is evaluated against,
    #: which is the property that puts `sources.enroll` in the operator set. The
    #: absence from `_WRITE_CAPABILITIES` is also what makes the generated MCP
    #: tools carry `read_only_hint`.
    CONSTRAINTS_READ = "constraints.read"
    CONSTRAINTS_LIST = "constraints.list"
    CONSTRAINTS_SEARCH = "constraints.search"
    CONSTRAINTS_HISTORY = "constraints.history"
    CONSTRAINTS_OVERVIEW = "constraints.overview"
    CONSTRAINTS_PORTFOLIO_LIST = "constraints.portfolio_list"
    CONSTRAINTS_PORTFOLIO_SEARCH = "constraints.portfolio_search"
    CONSTRAINTS_PORTFOLIO_OVERVIEW = "constraints.portfolio_overview"
    CONSTRAINT_CATEGORIES_LIST = "constraint_categories.list"
    #: Run 01 reserves the atomic published-create and explicit Project Controls
    #: configuration/status names alongside the three portfolio reads above.
    #: Their handlers land in later work packages; enum admission here keeps the
    #: public and frozen audit vocabularies synchronized while the manifest
    #: truthfully reports them `not_implemented`.
    #: Constraint Management authoring (PC-CM-IMP-WP07 and Run 01). Fourteen
    #: canonical names are admitted; the two Run 01 names remain unavailable
    #: until their handlers land. Every one maps to `Purpose.CONSTRAINT_AUTHORING`
    #: and to nothing else, and none of the ten reads above gains it: a grant
    #: issued to read a Project's Register must not also change what is in it.
    #:
    #: **Twelve of the fourteen are destructive and two are additive**, which is a
    #: statement about existing state rather than about deletion. `is_destructive_
    #: capability` is `_WRITE_CAPABILITIES - _ADDITIVE_WRITE_CAPABILITIES`, and
    #: `_ADDITIVE_WRITE_CAPABILITIES` means what its comment below says: a write
    #: that only adds a new durable record and reaches no existing one. Only
    #: `constraints.create` and `constraint_categories.create` do that. Publish
    #: transitions a Draft and consumes an allocator sequence; update, transition,
    #: close, void and reopen move a record that already existed;
    #: `constraints.close_follow_up` is the two-write shape that comment names,
    #: marking the predecessor and minting the successor in one transaction; and
    #: `constraint_categories.deactivate` is its retirement case verbatim.
    #: Publishing any of those as additive would annotate a lifecycle transition
    #: as a plain insert on every generated MCP tool.
    #:
    #: None is operator-only. Constraint authoring is ordinary Principal work over
    #: the Principal's own partition: it widens no scope a later request is
    #: evaluated against, which is the property that puts `sources.enroll` and the
    #: identity-correction pair in `_OPERATOR_ONLY`.
    #:
    #: The seven `constraint_sync.*` members below are a separate WP11 plane,
    #: with their own read/authoring purposes; they do not widen these direct
    #: Constraint and Category mutation grants.
    CONSTRAINTS_CREATE = "constraints.create"
    CONSTRAINTS_CREATE_PUBLISHED = "constraints.create_published"
    CONSTRAINTS_PUBLISH = "constraints.publish"
    CONSTRAINTS_UPDATE = "constraints.update"
    CONSTRAINTS_TRANSITION = "constraints.transition"
    CONSTRAINTS_CLOSE = "constraints.close"
    CONSTRAINTS_CLOSE_FOLLOW_UP = "constraints.close_follow_up"
    CONSTRAINTS_VOID = "constraints.void"
    CONSTRAINTS_REOPEN = "constraints.reopen"
    CONSTRAINT_CATEGORIES_CREATE = "constraint_categories.create"
    CONSTRAINT_CATEGORIES_UPDATE = "constraint_categories.update"
    CONSTRAINT_CATEGORIES_DEACTIVATE = "constraint_categories.deactivate"
    CONSTRAINT_CATEGORIES_REORDER = "constraint_categories.reorder"
    PROJECT_CONTROLS_CONFIGURE = "project_controls.configure"
    PROJECT_CONTROLS_STATUS = "project_controls.status"
    # PC-CM-IMP-WP11. Provider-neutral synchronization receives normalized
    # logical rows; these capabilities never read or write a workbook.
    CONSTRAINT_SYNC_STATE = "constraint_sync.state"
    CONSTRAINT_SYNC_DELTA = "constraint_sync.delta"
    CONSTRAINT_SYNC_CONFLICTS = "constraint_sync.conflicts"
    CONSTRAINT_SYNC_PREVIEW = "constraint_sync.preview"
    CONSTRAINT_SYNC_APPLY = "constraint_sync.apply"
    CONSTRAINT_SYNC_ACKNOWLEDGE = "constraint_sync.acknowledge"
    CONSTRAINT_SYNC_RESOLVE = "constraint_sync.resolve"
    #: WP-CEREF. The pairing of an external log row (for example a workbook's
    #: item ID) with a Constraint, held in My PA so a connected client can
    #: read and maintain it without opening another file. **Its own family,
    #: `constraint_external_refs`, rather than `constraints.external_refs.*`,**
    #: on the `constraint_categories.list` argument above: a pairing is not a
    #: Constraint, and a grant issued over `constraints.` must not look like one
    #: issued to read or change it. The two reads map to `constraint_read` and
    #: the two writes to `constraint_authoring`, and to nothing else. `bind` only
    #: adds a record (additive); `unbind` retires one that existed.
    CONSTRAINT_EXTERNAL_REFS_LIST = "constraint_external_refs.list"
    CONSTRAINT_EXTERNAL_REFS_RESOLVE = "constraint_external_refs.resolve"
    CONSTRAINT_EXTERNAL_REFS_BIND = "constraint_external_refs.bind"
    CONSTRAINT_EXTERNAL_REFS_UNBIND = "constraint_external_refs.unbind"
    #: WP-CSIG. Mail and meeting notes the server has flagged as probably
    #: concerning a Constraint (or reading like an unrecorded one), so a client
    #: reviews the flagged items instead of every message since its last run.
    #: **Its own family, `constraint_signals`,** on the `constraint_external_refs`
    #: argument above: a signal is not a Constraint. `list` maps to
    #: `constraint_read` and `review` to `constraint_authoring`, and to nothing
    #: else. `review` changes a signal's state (and links evidence), so it is a
    #: write and, not being a pure insert, not additive.
    CONSTRAINT_SIGNALS_LIST = "constraint_signals.list"
    CONSTRAINT_SIGNALS_REVIEW = "constraint_signals.review"
    #: Meeting records (WP-MTG-04). Six canonical names over the product-owned
    #: Meeting plane (ADR-003): three reads and three writes. The reads map to
    #: `Purpose.MEETING_READ` and to nothing else and the writes to
    #: `Purpose.MEETING_AUTHORING` and to nothing else, so a grant issued to read
    #: a Principal's Meetings cannot change one.
    #:
    #: **Only `meetings.create` is additive.** It inserts a new Meeting (and, for
    #: a new series, a new MeetingSeries) and reaches no existing row: an
    #: occurrence of an existing series reads that series without locking or
    #: versioning it. `meetings.update` rewrites a Meeting's scalars and retires
    #: and replaces its child relations, and `meetings.series.update` retitles a
    #: series that already existed, so both are destructive in the sense
    #: `is_destructive_capability` reads.
    #:
    #: None is operator-only: Meeting authoring is ordinary Principal work in the
    #: Principal's own partition and widens no scope a later request is evaluated
    #: against. The values equal the WP-MTG-01 name constants
    #: (`domain.meeting.model.MEETINGS_*_NAME`, plan D-21), which the Meeting
    #: revision's frozen `meeting_write_requests.capability` CHECK also names.
    MEETINGS_CREATE = "meetings.create"
    MEETINGS_READ = "meetings.read"
    MEETINGS_LIST = "meetings.list"
    MEETINGS_SEARCH = "meetings.search"
    MEETINGS_UPDATE = "meetings.update"
    MEETINGS_SERIES_UPDATE = "meetings.series.update"
    #: Communications intelligence WP2-W3 (contract section 12.2 rule 4, Manager
    #: ruling D10; the name is ratified, ADR-022 Accepted -- v15 is activated at
    #: the consolidated deploy, with operator-profile grants only): the explicit
    #: reconciliation that binds an existing Meeting to a provider key, or
    #: unbinds it. A write under `Purpose.MEETING_AUTHORING` and nothing else;
    #: destructive (it versions an existing Meeting and an unbind deletes its
    #: binding), so not additive; not operator-only (ordinary Principal work in
    #: the Principal's own partition). Equals `MEETINGS_PROVIDER_BIND_NAME`.
    MEETINGS_PROVIDER_BIND = "meetings.provider.bind"
    #: Communications intelligence WP3b-S4 (spec section 12.7, Manager rulings
    #: D2, D3, D12): the reconciliation pass's read -- the pass state, the
    #: in-scope Meetings not yet bound or marked, and the staged provider events
    #: whose key is unbound, side by side and never paired. A read under
    #: `Purpose.MEETING_READ` only; scopeless; not operator-only.
    MEETINGS_PROVIDER_REVIEW = "meetings.provider.review"
    #: Communications intelligence WP3b-S4 (rulings D2, D4, D6): the batch of
    #: explicit binds and `no_provider_event` marks that completes the pass and
    #: records the one-way latch. A write under `Purpose.MEETING_AUTHORING`
    #: only; destructive (a bind versions an existing Meeting), so not
    #: additive; idempotency key required; not operator-only.
    MEETINGS_PROVIDER_RECONCILE = "meetings.provider.reconcile"
    #: The Record Event change feed (WP-RE-06): one read over the Principal's own
    #: invalidation feed -- which canonical record changed, to which version,
    #: through which operation, and nothing else. A read, never a write and
    #: never operator-only; scopeless, because an event names a product-owned
    #: record of the acting Principal's own partition and no configured source.
    #: Which families a caller sees is derived from its composition and grants
    #: on every request (`application.record_events`), so the grant for this
    #: name alone discloses no family.
    RECORD_EVENTS_LIST = "record_events.list"
    #: The Knowledge Assertion plane (KLP-WP-03): five reads and one explicit
    #: create over `knowledge.knowledge_assertions`, the Principal's own registered
    #: facts. Named one at a time and composed through an explicit name set, never
    #: through a `knowledge.` prefix: the extraction plane's `knowledge.search`,
    #: `knowledge.read`, `knowledge.reveal` and `knowledge.coverage` keep their
    #: names, purposes, commands and results byte-identical (KLP-AC-001). None is
    #: operator-only: a Knowledge Assertion is the Principal's own statement in
    #: the Principal's own partition and widens no scope a later request is
    #: evaluated against. Every one is scopeless for the same reason.
    KNOWLEDGE_ASSERTIONS_READ = "knowledge.assertions.read"
    KNOWLEDGE_ASSERTIONS_LIST = "knowledge.assertions.list"
    KNOWLEDGE_ASSERTIONS_SEARCH = "knowledge.assertions.search"
    KNOWLEDGE_ASSERTIONS_HISTORY = "knowledge.assertions.history"
    KNOWLEDGE_ASSERTIONS_REVEAL = "knowledge.assertions.reveal"
    KNOWLEDGE_ASSERTIONS_CREATE = "knowledge.assertions.create"
    #: KLP-WP-04: the bound discovery client's two writes. `submit` offers one
    #: observed candidate fact under a provisioned source profile; `checkpoint`
    #: advances that profile's opaque discovery checkpoint. Neither is
    #: operator-only -- a discovery client is an OAuth client, never the
    #: operator -- and neither is reachable by any client the exact Settings
    #: allowlist `MY_PA_KNOWLEDGE_DISCOVERY_OAUTH_CLIENT_IDS` does not bind
    #: (`bootstrap.knowledge_discovery_profiles`, R6 section 3.4), nor by any
    #: local transport (the second service gate, R6 section 6.1). Scopeless for
    #: the reason the rest of the plane is.
    KNOWLEDGE_ASSERTIONS_SUBMIT = "knowledge.assertions.submit"
    KNOWLEDGE_DISCOVERY_CHECKPOINT = "knowledge.discovery.checkpoint"
    #: KLP-WP-05: the cross-run provenance of one Knowledge Assertion Record
    #: Event -- the event's `kamut_` mutation, its `kasub_` submission (causal
    #: root and depth, the cited trigger events the caller may see, and the
    #: external run and candidate ids only for the client that supplied them),
    #: and for a Review promotion its proposal, case and accepting decision. A
    #: read, never operator-only, and scopeless for the reason
    #: `record_events.list` is: an event names a product-owned record of the
    #: acting Principal's own partition and no configured source.
    RECORD_EVENTS_PROVENANCE = "record_events.provenance"
    #: Record lineage S1 (ADR-015; S1 contract section 7): the Issue plane. An
    #: Issue is a `situations` row of kind `issue_workstream` with its own
    #: immutable revisions; its native Project scope is an append-only event
    #: ledger over `project_situations`. Two reads map to `Purpose.ISSUE_READ`
    #: and the four writes to `Purpose.ISSUE_AUTHORING`, and to nothing else.
    #: The two `issues.project_links.*` writes are attested: local-operator only
    #: (contract section 6.1). None is operator-only in the `_OPERATOR_ONLY`
    #: sense -- the attestation rule is the application's, applied per request
    #: -- and every one is scopeless: an Issue is a product-owned record of the
    #: Principal's own partition. All six are withheld unless
    #: `MY_PA_LINEAGE_ENABLED` is on (contract section 7.5).
    ISSUES_CREATE = "issues.create"
    ISSUES_READ = "issues.read"
    ISSUES_LIST = "issues.list"
    ISSUES_UPDATE = "issues.update"
    ISSUES_PROJECT_LINKS_ADD = "issues.project_links.add"
    ISSUES_PROJECT_LINKS_END = "issues.project_links.end"
    #: Record lineage S1 (S1 contract sections 3.1 and 7): Issue memberships and
    #: semantic associations, both `record_links` roots with immutable
    #: revisions and evidence. The two membership writes map to
    #: `Purpose.ISSUE_AUTHORING`; the three association writes to
    #: `Purpose.RECORD_LINEAGE_AUTHORING`. All five are attested
    #: (local-operator only, contract section 6.1), scopeless, and withheld
    #: unless `MY_PA_LINEAGE_ENABLED` is on.
    ISSUES_MEMBERSHIPS_ADD = "issues.memberships.add"
    ISSUES_MEMBERSHIPS_END = "issues.memberships.end"
    RECORDS_ASSOCIATIONS_ASSERT = "records.associations.assert"
    RECORDS_ASSOCIATIONS_CORRECT = "records.associations.correct"
    RECORDS_ASSOCIATIONS_END = "records.associations.end"
    #: Record lineage S1 (contract section 7.2): the bounded, single-page,
    #: Issue-scoped reverse read. No body and no title but an Issue's own.
    RECORDS_LINEAGE = "records.lineage"
    #: Record lineage S1 (contract section 7.2): a Meeting's note version
    #: history (metadata only, under `meeting_read`) and one exact note version
    #: (digest, and the body only on request, under
    #: `meeting_note_history_read`).
    MEETINGS_NOTES_VERSIONS = "meetings.notes.versions"
    MEETINGS_NOTES_READ_VERSION = "meetings.notes.read_version"
    #: Record lineage S2 (S2 contract section 7): Issue close and reopen behind
    #: the OD-03 gate and its read-only evaluation; the membership evidence
    #: correction; the responsibility handoff ledger; and the two composite
    #: Work writes. The six writes are attested (local-operator only, S2
    #: section 6.1); all eight are scopeless and withheld unless
    #: `MY_PA_LINEAGE_ENABLED` is on. The composites map to
    #: `Purpose.ISSUE_WORK_AUTHORING`, every other write to
    #: `Purpose.ISSUE_AUTHORING` and both reads to `Purpose.ISSUE_READ`.
    ISSUES_CLOSE = "issues.close"
    ISSUES_REOPEN = "issues.reopen"
    ISSUES_CLOSURE_READINESS = "issues.closure_readiness"
    ISSUES_MEMBERSHIPS_CORRECT = "issues.memberships.correct"
    ISSUES_HANDOFFS_RECORD = "issues.handoffs.record"
    ISSUES_HANDOFFS_LIST = "issues.handoffs.list"
    ISSUES_WORK_CREATE_TASK = "issues.work.create_task"
    ISSUES_WORK_CREATE_COMMITMENT = "issues.work.create_commitment"
    #: Record lineage S3 (S3 contract section 7): dispute and reinstate a
    #: semantic link, a link's and an Issue's history as of `known_at`, an
    #: Issue's timeline, the handoff correction, and the operator-only backfill
    #: dry run (plan and report). The four writes are attested (local operator
    #: only, S3 section 6.1); all eight are scopeless and withheld unless
    #: `MY_PA_LINEAGE_ENABLED` is on, and the two backfill names also unless
    #: `MY_PA_LINEAGE_BACKFILL_ENABLED` is (section 7.7).
    RECORDS_ASSOCIATIONS_CONTEST = "records.associations.contest"
    RECORDS_ASSOCIATIONS_REINSTATE = "records.associations.reinstate"
    RECORDS_ASSOCIATIONS_HISTORY = "records.associations.history"
    ISSUES_HISTORY = "issues.history"
    ISSUES_TIMELINE = "issues.timeline"
    ISSUES_HANDOFFS_CORRECT = "issues.handoffs.correct"
    RECORDS_BACKFILL_PLAN = "records.backfill.plan"
    RECORDS_BACKFILL_REPORT = "records.backfill.report"
    #: Record lineage S4 Program reporting (S4 contract section 7): the exact
    #: Program-to-Project resolver and the server-batched Program overview, the
    #: 4 v2 sibling Commitment reads (each v1 read's request and answer, plus
    #: `project_id`, `situation_id` and an optional `project_ids` filter), and an
    #: Intelligence artifact's report manifest. All 7 are scopeless reads,
    #: withheld unless both `MY_PA_LINEAGE_ENABLED` and
    #: `MY_PA_PROGRAM_REPORTING_ENABLED` are on (section 7.6).
    PROGRAMS_MEMBERS_RESOLVE = "programs.members.resolve"
    PROGRAMS_OVERVIEW = "programs.overview"
    COMMITMENTS_V2_READ = "commitments.v2.read"
    COMMITMENTS_V2_LIST = "commitments.v2.list"
    COMMITMENTS_V2_SEARCH = "commitments.v2.search"
    COMMITMENTS_V2_WAITING_ON = "commitments.v2.waiting_on"
    REPORTS_MANIFEST = "reports.manifest"
    #: Record lineage S3.1 (S3.1 contract section 7): the 3 attested `confirm`
    #: writes, by which the human channel promotes a client-identified link,
    #: membership or Project-link event with a new revision, and the bounded
    #: multi-seed related-records read. All 4 are scopeless and withheld unless
    #: `MY_PA_LINEAGE_ENABLED` is on; the 3 confirms are operator-only (section
    #: 7.13): a remote caller is never attested.
    RECORDS_ASSOCIATIONS_CONFIRM = "records.associations.confirm"
    ISSUES_MEMBERSHIPS_CONFIRM = "issues.memberships.confirm"
    ISSUES_PROJECT_LINKS_CONFIRM = "issues.project_links.confirm"
    RECORDS_LINEAGE_RELATED = "records.lineage.related"
    #: CPM Workbench S5b-2 (worker and capabilities contract section 3.5): the
    #: operator-only, attested-local, additive import of one enrolled schedule
    #: PDF version as a Schedule Series publication, and the 6 scopeless Schedule
    #: reads. All 7 are withheld unless `MY_PA_SCHEDULE_ENABLED` is on (section
    #: 3.1).
    SCHEDULE_PUBLICATIONS_IMPORT = "schedule_publications.import"
    SCHEDULE_SERIES_LIST = "schedule_series.list"
    SCHEDULE_PUBLICATIONS_LIST = "schedule_publications.list"
    SCHEDULE_PUBLICATIONS_READ = "schedule_publications.read"
    SCHEDULE_ACTIVITIES_LIST = "schedule_activities.list"
    SCHEDULE_ACTIVITIES_HISTORY = "schedule_activities.history"
    SCHEDULE_CHANGES_LIST = "schedule_changes.list"
    #: Schedule Scenarios S6-3 (schedule-scenarios contract sections 6.1, 15.3):
    #: 6 client-usable plane writes, 4 attested-operator-only baseline writes
    #: and 16 plane reads. All 26 are scopeless and withheld unless the plane is
    #: effective (`MY_PA_SCHEDULE_ENABLED` and `MY_PA_SCHEDULE_SCENARIOS_ENABLED`,
    #: section 15.8).
    SCHEDULE_SCENARIOS_CREATE = "schedule_scenarios.create"
    SCHEDULE_SCENARIO_VERSIONS_CREATE = "schedule_scenario_versions.create"
    SCHEDULE_CPM_RUNS_CREATE = "schedule_cpm_runs.create"
    SCHEDULE_SCENARIO_OUTPUTS_RECORD = "schedule_scenario_outputs.record"
    SCHEDULE_BASELINES_PROPOSE = "schedule_baselines.propose"
    SCHEDULE_BASELINES_WITHDRAW = "schedule_baselines.withdraw"
    SCHEDULE_BASELINES_APPROVE = "schedule_baselines.approve"
    SCHEDULE_BASELINES_REJECT = "schedule_baselines.reject"
    SCHEDULE_BASELINES_REVOKE = "schedule_baselines.revoke"
    SCHEDULE_BASELINES_SET_GOVERNING = "schedule_baselines.set_governing"
    SCHEDULE_SCENARIOS_LIST = "schedule_scenarios.list"
    SCHEDULE_SCENARIOS_READ = "schedule_scenarios.read"
    SCHEDULE_SCENARIO_VERSIONS_READ = "schedule_scenario_versions.read"
    SCHEDULE_SCENARIO_VERSIONS_ACTIVITIES = "schedule_scenario_versions.activities"
    SCHEDULE_SCENARIO_VERSIONS_RELATIONSHIPS = "schedule_scenario_versions.relationships"
    SCHEDULE_SCENARIO_VERSIONS_CHANGES = "schedule_scenario_versions.changes"
    SCHEDULE_CPM_RUNS_READ = "schedule_cpm_runs.read"
    SCHEDULE_CPM_RUNS_ACTIVITIES = "schedule_cpm_runs.activities"
    SCHEDULE_SCENARIO_OUTPUTS_LIST = "schedule_scenario_outputs.list"
    SCHEDULE_SCENARIO_OUTPUTS_READ = "schedule_scenario_outputs.read"
    SCHEDULE_SERIES_CURRENT = "schedule_series.current"
    SCHEDULE_SERIES_MATCH_DECISIONS = "schedule_series.match_decisions"
    SCHEDULE_BASELINES_LIST = "schedule_baselines.list"
    SCHEDULE_BASELINES_READ = "schedule_baselines.read"
    SCHEDULE_BASELINES_GOVERNING = "schedule_baselines.governing"
    SCHEDULE_BASELINES_COMPARE = "schedule_baselines.compare"
    # Files workspace (ADR-019, files-workspace contract section 1.1): the 17
    # `files.*` names, appended in contract order so every positional slice of
    # the earlier members holds. Reads under `file_workspace_read`, writes under
    # `file_workspace_authoring`; none is operator-only, each is scopeless.
    FILES_WORKSPACES_LIST = "files.workspaces.list"
    FILES_LIST = "files.list"
    FILES_STAT = "files.stat"
    FILES_SEARCH = "files.search"
    FILES_PREVIEW = "files.preview"
    FILES_HISTORY = "files.history"
    FILES_DOWNLOAD_BEGIN = "files.download.begin"
    FILES_MKDIR = "files.mkdir"
    FILES_COPY = "files.copy"
    FILES_UPLOAD_BEGIN = "files.upload.begin"
    FILES_UPLOAD_ABORT = "files.upload.abort"
    FILES_RENAME = "files.rename"
    FILES_MOVE = "files.move"
    FILES_TRASH = "files.trash"
    FILES_RESTORE = "files.restore"
    FILES_UPLOAD_FINALIZE = "files.upload.finalize"
    FILES_WRITE_TEXT = "files.write_text"
    #: Communications intelligence WP4-S5 (contract section 16, Manager ruling
    #: D7): ranked search over the Principal's own communications -- full text
    #: over the derived search text, exact technical identifiers, participant
    #: addresses, time, folder-role claim and conversation. A read under
    #: `Purpose.COMMUNICATIONS_READ` only; scopeless; not operator-only;
    #: withheld unless `MY_PA_COMMUNICATIONS_ENABLED`.
    COMMUNICATIONS_SEARCH = "communications.search"
    #: WP4-S5 (section 16): a batch of the Principal's own messages by id, or one
    #: conversation's messages a page at a time -- metadata, participants with
    #: provenance, the source pointer, coverage and the bounded derived text,
    #: never a raw body. Same purpose, scope and switch as the search.
    COMMUNICATIONS_READ = "communications.read"
    #: WP4-S5 (sections 9, 16): the coverage of a range over the Principal's own
    #: communications sources. Same purpose, scope and switch as the search.
    COMMUNICATIONS_COVERAGE = "communications.coverage"
    #: P6 XER import S7-4a (schedule XER import contract section 10.1, ADR-023):
    #: admit one P6 XER export from a files-workspace file (version- and
    #: SHA-256-bound) as a publication of a Schedule Series and queue its parse.
    #: A client-usable additive write under `Purpose.SCHEDULE_P6_IMPORT`;
    #: scopeless (a workspace file, never a configured source or an enrollment);
    #: idempotent and client-bound remotely; withheld unless the P6 switch is
    #: effective (`MY_PA_SCHEDULE_P6_ENABLED` on `MY_PA_SCHEDULE_ENABLED`).
    SCHEDULE_PUBLICATIONS_IMPORT_P6 = "schedule_publications.import_p6"
    #: S7-4a (sections 7.1, 7.4, 10.5): a P6 Series' available-field registry --
    #: the catalogue's selectable fields and every field observed in its imports,
    #: with capture status and observation statistics (never a value). A read
    #: under `Purpose.SCHEDULE_READ`; same scope and switch as the import.
    SCHEDULE_P6_FIELDS_AVAILABLE = "schedule_p6_fields.available"
    #: S7-4a (sections 7.2, 10.3): append one capture-selection event to a P6
    #: Series' chain (compare-and-swap on `expected_sequence`); applies from the
    #: Series' next import. An additive write under
    #: `Purpose.SCHEDULE_P6_CONFIGURATION`; idempotent and client-bound remotely.
    SCHEDULE_P6_FIELDS_SET_CAPTURED = "schedule_p6_fields.set_captured"
    #: S7-4a (sections 7.5, 10.5): one complete P6 publication's typed activities
    #: with the selected captured fields; filter and sort on captured fields
    #: (section 7.7). A read under `Purpose.SCHEDULE_READ`.
    SCHEDULE_P6_ACTIVITIES_LIST = "schedule_p6_activities.list"
    #: S7-4a (section 10.5): one complete P6 publication's relationships.
    SCHEDULE_P6_RELATIONSHIPS_LIST = "schedule_p6_relationships.list"
    #: S7-4a (section 10.5): one complete P6 publication's calendars -- parsed
    #: week and dated exception intervals, never `clndr_data` or exception text.
    SCHEDULE_P6_CALENDARS_LIST = "schedule_p6_calendars.list"
    #: S7-4a (sections 7.3, 7.5, 10.4, 10.5): captured values of any entity kind,
    #: of one publication or of one Stable Activity across a Series' versions; a
    #: `personal` field only to a holder of this name's grant and only when its
    #: selection carried `include_personal`.
    SCHEDULE_P6_FIELD_VALUES_LIST = "schedule_p6_field_values.list"
    #: Project-report reads WP4P-S4 (WP4P-W1 design section 2.1, Manager ruling
    #: D1): the Principal's report series per Project -- each with its versions,
    #: its latest version block and the measures and filters it offers. A read
    #: under `Purpose.PROJECT_REPORTS_READ` only; scopeless; not operator-only;
    #: withheld unless `MY_PA_PROJECT_REPORTS_ENABLED`.
    PROJECT_REPORTS_CATALOG = "project_reports.catalog"
    #: WP4P-S4: the detail lines of one Project's family (latest version of each
    #: series by default), filtered, with Decimal measures. Same purpose, scope
    #: and switch as the catalog.
    PROJECT_REPORTS_QUERY = "project_reports.query"
    #: WP4P-S4 (ruling D1): one record's observations across every version that
    #: observed it. Same purpose, scope and switch as the catalog.
    PROJECT_REPORTS_RECORD_HISTORY = "project_reports.record_history"
    #: WP4P-S4: two versions of one series compared (added, not observed,
    #: changed, measure deltas). Same purpose, scope and switch as the catalog.
    PROJECT_REPORTS_COMPARE = "project_reports.compare"
    #: WP4P-S4: per-source coverage of the Principal's report series. Same
    #: purpose, scope and switch as the catalog.
    PROJECT_REPORTS_COVERAGE = "project_reports.coverage"
    #: Meeting context WP5-S5 (communications contract sections 15-16; Manager
    #: rulings D2, D9): the communications context of a batch of the
    #: Principal's own Meetings -- attendee, identifier, Project-number and
    #: title-term matches in each Meeting's lookback window, with coverage and
    #: the `pulse` section. A read under `Purpose.COMMUNICATIONS_READ` only (no
    #: purpose of its own, ruling D2); scopeless; not operator-only; withheld
    #: unless `MY_PA_COMMUNICATIONS_ENABLED` (no switch of its own).
    MEETINGS_CONTEXT_READ = "meetings.context.read"
    #: PREPLOOP WP1: attach one transcript version to one of the Principal's own
    #: Meetings. The server reads the named file through the configured files
    #: workspace under the Meetings prefix, verifies its SHA-256 and size,
    #: parses it, and stores a versioned text snapshot; the same bytes again are
    #: `no_op`. A write under `Purpose.MEETING_AUTHORING` only (attaching the
    #: evidence of a Meeting is authoring its record); scopeless; not
    #: operator-only; idempotent by content, so its command has no
    #: `idempotency_key` and a caller-supplied one is refused. Not additive: a
    #: new version becomes the current transcript in place of the previous one.
    MEETINGS_TRANSCRIPT_ATTACH = "meetings.transcript.attach"
    #: PREPLOOP WP1 (ruling Q-1): the record of up to 10 of the Principal's own
    #: Meetings -- the current notes head text and the current transcript text
    #: (paged by code point), with versions, hashes and `record_state`. A read
    #: under `Purpose.MEETING_RECORD_READ` only; scopeless; not operator-only;
    #: no switch. `meetings.context.read` is unchanged (metadata only, D2).
    MEETINGS_RECORD_READ = "meetings.record.read"
    #: WP-MS3 (ADR-022 amendment, Manager rulings Q1, Q9, Q15; D0 section 6): set
    #: the owner's status override on one of the Principal's own messages or
    #: conversations, with a reason. Appends one event to the target's
    #: compare-and-swap chain (none when the status is unchanged) and recomputes
    #: the target's conversation in the same transaction. A client-usable
    #: additive write under `Purpose.COMMUNICATIONS_STATUS_AUTHORING` only;
    #: scopeless; not operator-only; idempotent and client-bound remotely;
    #: withheld unless `MY_PA_COMMUNICATIONS_ENABLED` (no switch of its own).
    COMMUNICATIONS_STATUS_SET_OVERRIDE = "communications.status.set_override"
    #: WP-MS3: clear the active override of a message or conversation, with a
    #: reason (no event when none is set). Same purpose, scope and switch.
    COMMUNICATIONS_STATUS_CLEAR_OVERRIDE = "communications.status.clear_override"
    #: WP-LMR-2: semantic (vector) search over the shared index of the
    #: Principal's own sources, best chunk per source, with a bounded snippet
    #: rebuilt from the current source version. A read under
    #: `Purpose.SEMANTIC_SEARCH_READ` only; scopeless; not operator-only; no
    #: switch (the local model absent or asleep is a runtime `unavailable`). A
    #: grant admits nothing on its own: each source kind is searched only while
    #: the caller also holds that kind's own read capability
    #: (`application.semantic_search.SOURCE_KIND_READS`).
    KNOWLEDGE_SEMANTIC_SEARCH = "knowledge.semantic_search"
    #: WP-SUS-2: standup update signals. The server reads each standup's notebook
    #: transcription, transcript and related mail against the live items of the
    #: standup tracking list and drafts what changed; the client reviews the
    #: drafts and writes the list itself (the server never does). **Its own
    #: family, `standup_signals`:** a signal is neither a Meeting nor a message.
    #: `pack` (one compact, paged update pack per standup) and `list` (the stored
    #: signals) map to `Purpose.STANDUP_SIGNALS_READ`; `review` (apply or
    #: dismiss, compare-and-swap on the version read) maps to
    #: `Purpose.STANDUP_SIGNALS_AUTHORING`, and each to nothing else. `pack` is
    #: also the read that admits `standup_item` to `knowledge.semantic_search`.
    #: Scopeless; not operator-only; no switch.
    STANDUP_SIGNALS_PACK = "standup_signals.pack"
    STANDUP_SIGNALS_LIST = "standup_signals.list"
    STANDUP_SIGNALS_REVIEW = "standup_signals.review"
    #: PREPLOOP WP3 (Amendment LM): the versioned research plan of one of the
    #: Principal's own Meetings -- the last <=3 occurrences with bounded note and
    #: transcript excerpts, the carry-forward (identifiers with spans and the
    #: local judge's cached extractions), per-topic my-pa searches and the
    #: SharePoint queries the client runs itself. Never calls the judge. A write
    #: under `Purpose.MEETING_PREP_PLANNING` only, by what it persists (a plan
    #: version a run cites, the `entities.merge.preview` reading); additive;
    #: scopeless; not operator-only; no switch.
    PREP_PLAN_READ = "prep.plan.read"
    #: PREPLOOP WP3: run my-pa searches for client-proposed terms, record them on
    #: the plan and bump its version. Same purpose; additive; scopeless.
    PREP_PLAN_REFINE = "prep.plan.refine"
    #: PREPLOOP WP2: submit one prep run -- a manifest of items with evidence --
    #: for one of the Principal's own Meetings; the rendered markdown becomes the
    #: Meeting's new prep version through the `meetings.update` prep path.
    #: Idempotent by content (no `idempotency_key`). A write under
    #: `Purpose.MEETING_AUTHORING` (authoring the Meeting's prep); not additive
    #: (it moves the prep head); scopeless; not operator-only; no switch.
    PREP_RUN_SUBMIT = "prep.run.submit"
    #: PREPLOOP WP2: the prep runs of one of the Principal's own Meetings, with
    #: their items. A read under `Purpose.MEETING_READ` (what `meetings.read`
    #: discloses of the prep); scopeless; not operator-only; no switch.
    PREP_RUN_READ = "prep.run.read"
    #: PREPLOOP WP4 (Amendment LM, Q-2, Q-3): the runs a client may grade as the
    #: second opinion -- record-ready, gradable, not yet client-graded, not
    #: closed and prepared on a platform other than the caller's (server-derived),
    #: oldest Meeting first. Never a grade. A read under
    #: `Purpose.MEETING_PREP_REVIEW`; scopeless; not operator-only; no switch.
    PREP_REVIEWS_DUE = "prep.reviews.due"
    #: PREPLOOP WP4: lease exactly one due run to the caller (one active lease
    #: per writer and per run; TTL `MY_PA_PREP_REVIEW_LEASE_MINUTES`). A write
    #: under `Purpose.MEETING_PREP_REVIEW_AUTHORING`; not additive (it expires
    #: stale leases); scopeless; not operator-only.
    PREP_REVIEW_LEASE = "prep.review.lease"
    #: PREPLOOP WP4: the blind grading packet of the caller's active lease -- the
    #: items (title, kind, expected_discussion), the transcript and the notes;
    #: never a rationale, evidence, brief, grade or lesson. Record text, so a read
    #: under `Purpose.MEETING_RECORD_READ` (as `meetings.record.read`); scopeless.
    PREP_REVIEW_PACKET_READ = "prep.review.packet.read"
    #: PREPLOOP WP4: submit the caller's grade for its leased run (spans checked
    #: against the transcript, writer from auth); ends the lease; idempotent by
    #: content. A write under `Purpose.MEETING_PREP_REVIEW_AUTHORING`; scopeless.
    PREP_REVIEW_SUBMIT = "prep.review.submit"
    #: PREPLOOP WP4: the disputed runs (both grades in, disagreeing, no ruling),
    #: with both grades. A read under `Purpose.MEETING_PREP_REVIEW`; scopeless.
    PREP_REVIEW_DISPUTES = "prep.review.disputes"
    #: PREPLOOP WP4: the operator's ruling on a disputed run. Operator-only and
    #: attested to the local operator surface (the schedule baseline decision
    #: precedent: the handler calls `attested_lineage_authority`), so no remote
    #: or stdio-MCP caller can satisfy it. A write under
    #: `Purpose.MEETING_PREP_REVIEW_AUTHORING`; additive (inserts the ruling).
    PREP_REVIEW_RULE = "prep.review.rule"
    #: PREPLOOP WP4: one run's reconciliation -- its state, and only once unsealed
    #: the grades, the item agreement and the metrics. A read under
    #: `Purpose.MEETING_PREP_REVIEW`; scopeless; not operator-only.
    PREP_REVIEW_READ = "prep.review.read"
    #: PREPLOOP WP5: the settled runs whose SharePoint gap queries no client has
    #: reported yet, oldest first, with the queries. A read under
    #: `Purpose.MEETING_PREP_REVIEW`; scopeless.
    PREP_GAPS_DUE = "prep.gaps.due"
    #: PREPLOOP WP5: one settled run's gap subjects, my-pa's stored finds (the
    #: cycle step searches; the read never does) and the SharePoint queries. A
    #: read under `Purpose.MEETING_PREP_REVIEW`; scopeless.
    PREP_GAPS_SEARCH = "prep.gaps.search"
    #: PREPLOOP WP5: the caller's SharePoint finds for one run's gap queries,
    #: stored as reported (writer from auth); idempotent by content. A write
    #: under `Purpose.MEETING_PREP_REVIEW_AUTHORING`; additive (inserts one row).
    PREP_GAPS_REPORT = "prep.gaps.report"
    #: PREPLOOP WP5/WP6: the lessons, their evidence and events, and the later
    #: settled grades of the runs each was applied to. A read under
    #: `Purpose.MEETING_PREP_REVIEW`; scopeless.
    PREP_LESSONS_LIST = "prep.lessons.list"
    #: PREPLOOP WP5: the operator's veto of one lesson: never applied again, never
    #: re-promoted from the same evidence. Operator-only and attested to the
    #: local operator surface (the `prep.review.rule` precedent). A write under
    #: `Purpose.MEETING_PREP_REVIEW_AUTHORING`; not additive (ends a lesson).
    PREP_LESSON_VETO = "prep.lesson.veto"
    #: PREPLOOP WP6: precision, recall and usefulness of settled runs per series
    #: and globally over a window, with counts (sealed runs counted, never
    #: measured). A read under `Purpose.MEETING_PREP_REVIEW`; scopeless.
    PREP_TRENDS_READ = "prep.trends.read"
    #: WP-RMNT-1: the reMarkable notebook reads waiting for a transcription
    #: (`pending`), oldest first: read id, Meeting, notebook, ink pages, version
    #: and ink set digest. A read under `Purpose.MEETING_RECORD_READ` (the
    #: Principal's own handwritten meeting notes are meeting record text);
    #: scopeless; not operator-only.
    NOTEBOOKS_TRANSCRIPTION_PENDING = "notebooks.transcription.pending"
    #: WP-RMNT-1: up to 4 ink pages of one read, each as a PNG (an MCP image
    #: content block on the MCP transports) with the page's typed text. A read
    #: under `Purpose.MEETING_RECORD_READ`; scopeless; not operator-only.
    NOTEBOOKS_TRANSCRIPTION_PAGES = "notebooks.transcription.pages"
    #: WP-RMNT-1: a client's `notebook_transcription_v1` of the current version of
    #: one read (writer from auth; idempotent by content). A write under
    #: `Purpose.MEETING_AUTHORING`, as `meetings.transcript.attach`; not additive
    #: (it moves the read to `transcribed`).
    NOTEBOOKS_TRANSCRIPTION_SUBMIT = "notebooks.transcription.submit"
    #: WP-ELR-2a: one entity's derived source links (`source_entity_links`): the
    #: entity's display name and type, counts by role and by source kind, and a
    #: page of link rows (kind, source id, role, method, and a bounded subject or
    #: title label only where the caller may read that kind). Metadata only, never
    #: body text. Roles default to every role but `mention`. A read under
    #: `Purpose.ENTITY_READ` (no new purpose); scopeless; not operator-only; no
    #: switch.
    KNOWLEDGE_ENTITY_LINKS_READ = "knowledge.entity_links.read"
    #: WP-PDI-3 (PDI-PLAT-12-14, 17): the eight Project Document Intelligence
    #: reads over the admitted catalog of one owned, registered project. Each is
    #: a read under `Purpose.PROJECT_DOCUMENTS_READ` only; scopeless (the project
    #: and its drives are the caller's own catalog rows, never a configured
    #: source); not operator-only; no switch (an unregistered project is
    #: `not_found`). Bounded, cursor-paged and cited (PLAT-14).
    #: Ranked inventory and enrichment discovery, independent of content.
    PROJECT_DOCUMENTS_SEARCH = "project_documents.search"
    #: One item's exact metadata, history and selected captured passages.
    PROJECT_DOCUMENTS_READ = "project_documents.read"
    #: Lexical passage search; `semantic` / `hybrid` report `semantic_unavailable`.
    PROJECT_DOCUMENTS_CONTENT_SEARCH = "project_documents.content_search"
    #: Document families and their evidenced members (WP-PDI-5).
    PROJECT_DOCUMENTS_FAMILY = "project_documents.family"
    #: Related documents and project records, typed and evidenced (WP-PDI-5).
    PROJECT_DOCUMENTS_RELATED = "project_documents.related"
    #: Observed diffs between admitted INDEX generations.
    PROJECT_DOCUMENTS_CHANGES = "project_documents.changes"
    #: Per-library and total inventory, enrichment, content and passage coverage.
    PROJECT_DOCUMENTS_COVERAGE = "project_documents.coverage"
    #: Per-kind publication, admission and downstream readiness.
    PROJECT_DOCUMENTS_STATUS = "project_documents.status"
    #: WP-NIX-2 (owner decision 2026-12-22): My PA's own register and corpus
    #: search over every observed file of an owned project's enabled roots,
    #: SharePoint and native alike, with or without a PDI registration or
    #: producer INDEX. Reads under `Purpose.PROJECT_DOCUMENTS_READ`; scopeless;
    #: not operator-only; no switch (an unowned project is `not_found`).
    #: One page of register records (method, extraction, classification) plus
    #: per-root method counts.
    PROJECT_DOCUMENTS_REGISTER = "project_documents.register"
    #: Lexical search of the privately staged passages of current observed files.
    PROJECT_DOCUMENTS_CORPUS_SEARCH = "project_documents.corpus_search"
    #: EIX-2 (PDI 7f, owner 2026-12-26: clients get organized evidence): the
    #: structured key facts of the project's current EIX-1 enrichments, ranked,
    #: cited and keyset paged. Reads under `Purpose.PROJECT_DOCUMENTS_READ`;
    #: scopeless; not operator-only; no switch (an unowned project is `not_found`).
    PROJECT_DOCUMENTS_FACTS = "project_documents.facts"
    #: One register file's whole enrichment: summary, section notes, all facts
    #: (paged), conflicts, coverage and gaps.
    PROJECT_DOCUMENTS_DOCUMENT = "project_documents.document"
    #: WP-CITE (operator ruling 2026-12-11): the human-readable citation of 1 to
    #: 50 named records, each `[{id} | {human-readable}]` or `unavailable`. A read
    #: under `Purpose.RECORD_LINEAGE_READ` (no new purpose: the narrowest read
    #: purpose already over arbitrary named records); scopeless (the records are
    #: the caller's own); not operator-only; no switch. Each record kind is
    #: further admitted only under the caller's grant on that kind's own read.
    RECORDS_CITE = "records.cite"
    #: BWFP WP6: publish up to 256 files as one prepared, receipted batch. The
    #: status is a read under `Purpose.FILE_PUBLICATION_READ`, the other four are
    #: writes under `Purpose.FILE_PUBLICATION_AUTHORING`; scopeless; none is
    #: operator-only. Served only where the publications are composed.
    FILES_PUBLICATION_BEGIN = "files.publication.begin"
    FILES_PUBLICATION_STAGE = "files.publication.stage"
    FILES_PUBLICATION_FINALIZE = "files.publication.finalize"
    FILES_PUBLICATION_STATUS = "files.publication.status"
    FILES_PUBLICATION_CANCEL = "files.publication.cancel"
    #: BWFP WP7: read another client's publication, where the operator assigned it. A
    #: read under `Purpose.FILE_PUBLICATION_READ`, granted on its own.
    FILES_PUBLICATION_MONITOR = "files.publication.monitor"


class NativeSourceCapability(StrEnum):
    """Authenticated native-host commands, separate from legacy public transports."""

    DISCOVER = "native_sources.discover"
    CONFIGURE = "native_sources.configure"
    PREFLIGHT = "native_sources.preflight"
    SYNC = "native_sources.sync"
    STATUS = "native_sources.status"
    RETRY = "native_sources.retry"
    RECONCILE = "native_sources.reconcile"
    PAUSE = "native_sources.pause"
    RESUME = "native_sources.resume"
    BACKFILL = "native_sources.backfill"
    DISABLE = "native_sources.disable"


type AuthorizedCapability = Capability | NativeSourceCapability


#: Capabilities restricted to an authenticated operator principal.
#:
#: `sources.enroll` alone, and no capture capability, which is a decision rather
#: than a default (`D-70`). Enrollment **grants authority** — it widens the
#: authorized scope a later request is evaluated against — while a capture
#: creates content the principal already owns and grants nothing. Making capture
#: operator-only would also contradict the canonical direction of travel, where a
#: non-operator device client holds a permitted capture capability.
#:
#: `capture.search` is decided on the same terms and reaches the same answer: it
#: reads rows `capture.read` and `capture.list` already return to the same
#: principal under the same purpose, so restricting the *search* over them while
#: leaving the *read* of them open would restrict nothing and would tell a
#: caller that finding a capture is a more privileged act than opening it.
#:
#: `review.list` and `review.decide` are decided the same way and reach the same
#: answer, and neither belongs here when it arrives. Deciding a review is the
#: most consequential capture-plane act there is, but it grants no authority: it
#: promotes the principal's own proposal about the principal's own capture.
#: Enrollment is operator-only because it *widens* the scope a later request is
#: evaluated against, and a review disposition widens nothing. Under
#: `P00-OD-010` there is one local principal in any case, so making it
#: operator-only would restrict nobody while implying an authority boundary this
#: build cannot draw.
#:
#: `knowledge.reveal` is decided last and reaches the same answer for the
#: narrowest reason: it grants nothing and reads nothing a permitted capability
#: does not already return. Restricting the *explanation* of a record while
#: leaving the record itself readable would tell a caller that understanding
#: what it is looking at is more privileged than looking at it.
#:
#: **`entities.merge.preview` and `entities.merge` are the first knowledge-plane
#: members, and the paragraphs above are the reason rather than an exception to
#: it.** Every argument that kept capture, review, continuity, documents, tasks,
#: commitments, entities and Relationship Memory out of this set turns on one
#: question: does the capability *widen the scope a later request is evaluated
#: against*? A capture creates content the Principal already owns. A review
#: disposition promotes the Principal's own proposal. A merge does something
#: neither does — after it, every alias, identifier, assignment, edge,
#: observation, proposal, review case and memory that named a merged-away entity
#: is reached through the survivor, so a grant issued before the merge returns
#: records it did not return before. That is the same property `sources.enroll`
#: has, and operator §24 states the conclusion independently: neither
#: `relationship_standard`, nor `relationship_reviewer` merely because a reviewer
#: can decide proposals, nor `relationship_producer`, nor an ordinary ChatLLM may
#: hold them.
#:
#: The preview is here beside the apply and not left out as "only a read". It
#: reads the exact identities of two people and the whole affected world of a
#: proposed merge, which is the disclosure the apply's authority exists to
#: protect; an operator boundary that admitted the inspection and refused only
#: the act would be a boundary on the least sensitive half.
_OPERATOR_ONLY: frozenset[AuthorizedCapability] = frozenset(
    {
        Capability.SOURCES_ENROLL,
        Capability.ENTITIES_MERGE_PREVIEW,
        Capability.ENTITIES_MERGE,
        Capability.ENTITIES_SPLIT_PREVIEW,
        Capability.ENTITIES_SPLIT,
        NativeSourceCapability.CONFIGURE,
        NativeSourceCapability.PREFLIGHT,
        NativeSourceCapability.SYNC,
        NativeSourceCapability.RETRY,
        NativeSourceCapability.RECONCILE,
        NativeSourceCapability.PAUSE,
        NativeSourceCapability.RESUME,
        NativeSourceCapability.BACKFILL,
        NativeSourceCapability.DISABLE,
        # Record lineage S3 (section 6.1): the backfill reads the Principal's whole
        # native corpus and writes a durable ledger.
        Capability.RECORDS_BACKFILL_PLAN,
        Capability.RECORDS_BACKFILL_REPORT,
        # Record lineage S3.1 (S3.1 contract section 7.13, D-16): Issue close and
        # reopen and the 3 confirms. A deliberate departure from this set's
        # stated test -- none of them widens a later request's scope -- because
        # each is attested to the local operator surface, so no remote caller
        # can ever satisfy it: publishing it remotely would advertise a write a
        # remote caller can only be denied. `issues.update` stays out (only its
        # closed-Issue correction is attested, in the handler).
        Capability.ISSUES_CLOSE,
        Capability.ISSUES_REOPEN,
        Capability.RECORDS_ASSOCIATIONS_CONFIRM,
        Capability.ISSUES_MEMBERSHIPS_CONFIRM,
        Capability.ISSUES_PROJECT_LINKS_CONFIRM,
        # CPM Workbench S5b-2 (contract section 3.12, E-12): the schedule import
        # feeds a source PDF to the contained parser and is tied to an operator
        # source-admission decision (OD-06). It is attested to the local operator
        # surface (S3.1 D-16: the handler calls `attested_lineage_authority`),
        # so it is never satisfiable remotely or over stdio MCP.
        Capability.SCHEDULE_PUBLICATIONS_IMPORT,
        # Reports Modernization WP05b (operator decision 2026-11-05, H1): report
        # holds and the retention policy, read included. Attested to the local
        # operator surface (the handlers call `attested_lineage_authority`, the
        # lineage confirm precedent), so no remote or stdio-MCP caller can ever
        # satisfy them and they are never published remotely.
        Capability.REPORTS_HOLD_PLACE,
        Capability.REPORTS_HOLD_RELEASE,
        Capability.REPORTS_RETENTION_SET,
        Capability.REPORTS_RETENTION_GET,
        # Schedule Scenarios S6-3 (contract sections 12.3, 15.3; operator decision
        # 2026-11-03): baseline approval, rejection, revocation and the governing
        # designation are the attested local operator's alone (the handlers call
        # `attested_lineage_authority`), so they are never published remotely.
        Capability.SCHEDULE_BASELINES_APPROVE,
        Capability.SCHEDULE_BASELINES_REJECT,
        Capability.SCHEDULE_BASELINES_REVOKE,
        Capability.SCHEDULE_BASELINES_SET_GOVERNING,
        # PREPLOOP WP4: the ruling on a disputed grade is the operator's alone,
        # attested to the local operator surface (the baseline decisions'
        # precedent), so it is never published remotely.
        Capability.PREP_REVIEW_RULE,
        # PREPLOOP WP5: a lesson veto follows the ruling's convention.
        Capability.PREP_LESSON_VETO,
    }
)

_PERMITTED_PURPOSES: Mapping[AuthorizedCapability, frozenset[Purpose]] = MappingProxyType(
    {
        Capability.CAPABILITIES_GET: frozenset(
            {Purpose.STATUS_OBSERVATION, Purpose.SECURITY_VALIDATION}
        ),
        Capability.SOURCES_LIST: frozenset({Purpose.SOURCE_INSPECTION}),
        Capability.SOURCES_METADATA: frozenset({Purpose.SOURCE_INSPECTION}),
        Capability.SOURCES_FETCH: frozenset(
            {Purpose.SOURCE_INSPECTION, Purpose.CONTENT_EXTRACTION}
        ),
        Capability.SOURCES_STATUS: frozenset({Purpose.STATUS_OBSERVATION}),
        Capability.SOURCES_ENROLL: frozenset({Purpose.BOUNDED_ENROLLMENT}),
        Capability.KNOWLEDGE_SEARCH: frozenset({Purpose.KNOWLEDGE_SEARCH}),
        Capability.KNOWLEDGE_READ: frozenset({Purpose.KNOWLEDGE_READ}),
        # `CAPTURE_REVIEW` rather than a purpose of its own, and rather than
        # `KNOWLEDGE_READ` despite the capability's name. The test is `D-91`'s:
        # does the reuse widen the grant? Reveal reads exactly the rows
        # `capture.read`, `capture.list`, `capture.search` and `review.list`
        # already return to the same Principal, and returns no capture text at
        # all — spans carry offsets, a basis and a digest, never a quote — so it
        # widens nothing. `KNOWLEDGE_READ` would be the escalation this module
        # refuses in the other direction: that purpose is the *extraction*
        # plane's, and admitting a capture-plane traversal under it would make a
        # grant issued for one plane reach the other.
        Capability.KNOWLEDGE_REVEAL: frozenset({Purpose.CAPTURE_REVIEW}),
        Capability.CAPTURE_CREATE: frozenset({Purpose.CAPTURE_AUTHORING}),
        Capability.CAPTURE_REVISE: frozenset({Purpose.CAPTURE_AUTHORING}),
        Capability.CAPTURE_READ: frozenset({Purpose.CAPTURE_REVIEW}),
        Capability.CAPTURE_LIST: frozenset({Purpose.CAPTURE_REVIEW}),
        # `CAPTURE_REVIEW` reused rather than a `capture_search` purpose added
        # (`D-91`). Searching captures is a read of the same rows under the same
        # authority as `capture.read` and `capture.list`, so a purpose of its own
        # would separate nothing — it would map to exactly one capability — while
        # costing another frozen-constraint `ALTER` on `purpose_is_known`.
        Capability.CAPTURE_SEARCH: frozenset({Purpose.CAPTURE_REVIEW}),
        # Archive and restore are authoring of a root the Principal already
        # owns. No new purpose: `capture_authoring` already admits the write.
        Capability.CAPTURE_ARCHIVE: frozenset({Purpose.CAPTURE_AUTHORING}),
        Capability.CAPTURE_RESTORE: frozenset({Purpose.CAPTURE_AUTHORING}),
        # `review.list` maps to `CAPTURE_REVIEW` and `review.decide` to a purpose
        # of its own; both land with the capabilities themselves, for the reason
        # the enum above records.
        Capability.REVIEW_LIST: frozenset({Purpose.CAPTURE_REVIEW}),
        Capability.REVIEW_DECIDE: frozenset({Purpose.REVIEW_DISPOSITION}),
        # The three continuity reads map to `CAPTURE_REVIEW`. **No purpose is
        # widened, and the residual is stated rather than smoothed over.**
        #
        # `D-91`'s test asks whether reuse widens the grant. Honestly answered:
        # partly. What the three reads return is the accepted end of the same
        # chain `capture_review` already covers — a Situation, a Project, a
        # Commitment is what a promoted proposal becomes — and they promote
        # nothing, write nothing, grant nothing, and return only the acting
        # Principal's own *accepted* rows. But `capture_review` did not reach the
        # continuity tables before this package, and after it a grant issued for
        # reviewing captures reaches them. That is the cost, and it is paid for
        # the reason the alternative is worse in both directions: a
        # `continuity_read` purpose would map one-to-three and separate nothing
        # any authority in this build can act on (under `P00-OD-010` there is one
        # local Principal), while reusing `KNOWLEDGE_READ` would be the
        # escalation `purpose.py` refuses — that purpose is the *extraction*
        # plane's and is scoped by enrollment, and continuity belongs to none.
        Capability.CONTINUITY_PULSE: frozenset({Purpose.CAPTURE_REVIEW}),
        Capability.CONTINUITY_SITUATIONS: frozenset({Purpose.CAPTURE_REVIEW}),
        Capability.CONTINUITY_PROJECTS: frozenset({Purpose.CAPTURE_REVIEW}),
        Capability.CONTINUITY_PROJECTS_READ: frozenset({Purpose.CAPTURE_REVIEW}),
        Capability.CONTINUITY_PROJECTS_CREATE: frozenset({Purpose.CONTINUITY_AUTHORING}),
        Capability.CONTINUITY_PROJECTS_UPDATE: frozenset({Purpose.CONTINUITY_AUTHORING}),
        Capability.CONTINUITY_PROJECTS_CLOSE: frozenset({Purpose.CONTINUITY_AUTHORING}),
        Capability.CONTINUITY_SITUATIONS_CREATE: frozenset({Purpose.CONTINUITY_AUTHORING}),
        Capability.CONTINUITY_TASKS_CREATE: frozenset({Purpose.CONTINUITY_AUTHORING}),
        # `STATUS_OBSERVATION`, reused, and the residual is stated rather than
        # smoothed over. `D-91`'s test asks whether the reuse widens the grant.
        # Honestly answered: partly. Corpus coverage is a status observation —
        # how far processing has got, over the extraction plane — which is
        # exactly what that purpose already admits for `sources.status`. But
        # `sources.status` answers about one named subject and this answers about
        # every enrollment the Principal holds plus the objects outside them all,
        # so after this package a grant issued to observe status reaches a wider
        # row set than it did.
        #
        # It is paid because both alternatives are worse. A `corpus_observation`
        # purpose would map one-to-one, separate nothing any authority in this
        # build can act on — under `P00-OD-010` there is one local Principal —
        # and cost a frozen-constraint `ALTER` on `purpose_is_known` for a
        # distinction nobody could enforce. `KNOWLEDGE_SEARCH` would be the
        # escalation this module refuses in the other direction: that purpose is
        # bound to the enrollment a search names, and admitting a corpus-wide read
        # under it would make a grant issued to search one scope reach every scope.
        Capability.KNOWLEDGE_COVERAGE: frozenset({Purpose.STATUS_OBSERVATION}),
        # The managed-document plane maps to a purpose pair of its own, and neither
        # is a reuse. `D-91`'s test asks whether reuse would widen the grant, and
        # here it plainly would in both directions: `capture_authoring` is
        # ADR-003's append-only user-authored plane and admitting a managed write
        # under it would let a grant issued to write a Quick Note write a document
        # into the managed root, while `knowledge_read` is the extraction plane's
        # and admitting a managed read under it would let a grant issued to read
        # an extracted record return a document body. Different tables, different
        # custody, different bytes.
        #
        # **Writing and reading are separated, and the transitions travel with
        # the writes.** A purpose wide enough to cover both is a purpose that
        # grants both, which is the rule `purpose.py` states for the capture
        # plane. `archive` and `restore` sit under `document_authoring` rather
        # than under a purpose of their own: they write, they touch only the acting
        # Principal's own documents, they destroy nothing and each undoes the
        # other, so a further purpose would map one-to-two, separate nothing any
        # authority in this build can act on — under `P00-OD-010` there is one
        # local Principal — and cost a third frozen-constraint literal. The
        # residual is stated rather than smoothed over: a grant issued to write a
        # document also reaches the reversible lifecycle state of every document
        # that Principal holds. It does not reach a *read* of any of them, which
        # is the separation that matters, and it reaches no other plane at all.
        Capability.DOCUMENTS_CREATE: frozenset({Purpose.DOCUMENT_AUTHORING}),
        Capability.DOCUMENTS_REVISE: frozenset({Purpose.DOCUMENT_AUTHORING}),
        Capability.DOCUMENTS_ARCHIVE: frozenset({Purpose.DOCUMENT_AUTHORING}),
        Capability.DOCUMENTS_RESTORE: frozenset({Purpose.DOCUMENT_AUTHORING}),
        Capability.DOCUMENTS_READ: frozenset({Purpose.DOCUMENT_READ}),
        Capability.DOCUMENTS_LIST: frozenset({Purpose.DOCUMENT_READ}),
        # The four `tasks.` reads map to one purpose of their own, `task_read`,
        # rather than to a reuse. `D-91`'s test is whether reuse would widen the
        # grant, and here it would in every direction available: `capture_review`
        # is the capture plane's, scoped to captures and to the continuity rows
        # that plane's own proposals promote into, and a task is promoted by no
        # capture-plane review; `document_read` is the managed-document plane's
        # own custody, over `knowledge.managed_documents` and its bytes, and a
        # task is neither a document nor written by that plane; `knowledge_read`
        # is the extraction plane's and scoped by an enrollment a task has none
        # of. One purpose for all four rather than one apiece, for the reason
        # `document_authoring`/`document_read` are a pair and not six: `read`,
        # `list`, `search` and `history` are four different queries over the
        # acting Principal's own rows and no write, so a purpose wide enough to
        # cover any one of them is wide enough to cover the rest without
        # widening what a grant reaches.
        Capability.TASKS_READ: frozenset({Purpose.TASK_READ}),
        Capability.TASKS_LIST: frozenset({Purpose.TASK_READ}),
        Capability.TASKS_SEARCH: frozenset({Purpose.TASK_READ}),
        Capability.TASKS_HISTORY: frozenset({Purpose.TASK_READ}),
        Capability.TASKS_COMMENTS_LIST: frozenset({Purpose.TASK_READ}),
        # The five `tasks.` write capabilities map to `task_authoring`, and all
        # five are covered by one purpose for the reason `document_authoring`
        # covers `documents.create`, `documents.revise`, `documents.archive`,
        # and `documents.restore`: they are all writes to the same partition
        # under the same principal, and a grant issued to create a task has no
        # reason to be narrower than one issued to update or transition it. The
        # two-phase bulk operation (`bulk_preview` and `bulk_confirm`) is
        # covered by the same purpose because both are writes — preview is a
        # write of the bulk operation's state, and confirm is a write of the
        # task mutations themselves — and a grant issued to preview changes
        # should not also authorize applying them without the caller's explicit
        # confirmation, so they are separate capabilities, but they are not
        # separate purposes. WP-TUX-01's `tasks.comments.create` joins the same
        # purpose: it appends a Principal-owned comment child of a Task.
        Capability.TASKS_CREATE: frozenset({Purpose.TASK_AUTHORING}),
        Capability.TASKS_UPDATE: frozenset({Purpose.TASK_AUTHORING}),
        Capability.TASKS_TRANSITION: frozenset({Purpose.TASK_AUTHORING}),
        Capability.TASKS_BULK_PREVIEW: frozenset({Purpose.TASK_AUTHORING}),
        Capability.TASKS_BULK_CONFIRM: frozenset({Purpose.TASK_AUTHORING}),
        Capability.TASKS_COMMENTS_CREATE: frozenset({Purpose.TASK_AUTHORING}),
        # The Commitment plane's purpose pair (WP-TM-05): `commitment_read`
        # covers the three reads (`commitments.read`, `commitments.list`,
        # and the derived `commitments.waiting_on`), and `commitment_authoring`
        # covers the two writes (`commitments.create`, `commitments.close`),
        # for the identical reason the task plane's own pair is split.
        Capability.COMMITMENTS_READ: frozenset({Purpose.COMMITMENT_READ}),
        Capability.COMMITMENTS_LIST: frozenset({Purpose.COMMITMENT_READ}),
        Capability.COMMITMENTS_SEARCH: frozenset({Purpose.COMMITMENT_READ}),
        Capability.COMMITMENTS_HISTORY: frozenset({Purpose.COMMITMENT_READ}),
        Capability.COMMITMENTS_WAITING_ON: frozenset({Purpose.COMMITMENT_READ}),
        Capability.COMMITMENTS_CREATE: frozenset({Purpose.COMMITMENT_AUTHORING}),
        Capability.COMMITMENTS_UPDATE: frozenset({Purpose.COMMITMENT_AUTHORING}),
        Capability.COMMITMENTS_CLOSE: frozenset({Purpose.COMMITMENT_AUTHORING}),
        # A purpose of its own, not a reuse of `KNOWLEDGE_SEARCH`. The mapping
        # comment sits with the member: `knowledge.search` is one enrollment's
        # extraction plane, and this capability is a cross-plane assembly.
        Capability.CONTEXT_PREPARE: frozenset({Purpose.CONTEXT_PREPARATION}),
        # A purpose of its own, not a reuse of `CAPTURE_AUTHORING`,
        # `CONTINUITY_AUTHORING`, or `REVIEW_DISPOSITION`. The mapping comment
        # sits with the member: those write notes, projects, and promotions.
        Capability.CONTEXT_FEEDBACK: frozenset({Purpose.CONTEXT_PREFERENCE}),
        # Matching purposes, not a reuse of `knowledge_search` or
        # `review_disposition`. The mapping comment sits with the members.
        Capability.GOODNOTES_WORK: frozenset({Purpose.GOODNOTES_WORK}),
        Capability.GOODNOTES_PROPOSE: frozenset({Purpose.GOODNOTES_PROPOSAL}),
        Capability.GOODNOTES_CONTENT: frozenset({Purpose.GOODNOTES_CONTENT}),
        Capability.GOODNOTES_NOTEBOOKS_LIST: frozenset({Purpose.GOODNOTES_BROWSE}),
        Capability.GOODNOTES_PAGES_LIST: frozenset({Purpose.GOODNOTES_BROWSE}),
        Capability.GOODNOTES_RUNS_LIST: frozenset({Purpose.GOODNOTES_BROWSE}),
        Capability.GOODNOTES_READ: frozenset({Purpose.GOODNOTES_READ}),
        Capability.GOODNOTES_SEARCH: frozenset({Purpose.GOODNOTES_READ}),
        Capability.GOODNOTES_CORRECT: frozenset({Purpose.GOODNOTES_CORRECTION}),
        Capability.GOODNOTES_PULL: frozenset({Purpose.GOODNOTES_PULL}),
        Capability.GOODNOTES_COMPLETE: frozenset({Purpose.GOODNOTES_PULL}),
        Capability.GOODNOTES_STATUS: frozenset({Purpose.GOODNOTES_PULL_OBSERVATION}),
        Capability.GSQS_START: frozenset({Purpose.GSQS_B0_EXECUTION}),
        Capability.GSQS_STATUS: frozenset({Purpose.GSQS_B0_OBSERVATION}),
        Capability.REPORTS_BEGIN_CYCLE: frozenset({Purpose.REPORT_AUTHORING}),
        Capability.REPORTS_COMMIT: frozenset({Purpose.REPORT_AUTHORING}),
        Capability.REPORTS_RECORD_RUN_STATE: frozenset({Purpose.REPORT_AUTHORING}),
        Capability.REPORTS_READ: frozenset({Purpose.REPORT_READ}),
        Capability.REPORTS_LATEST: frozenset({Purpose.REPORT_READ}),
        Capability.REPORTS_LIST: frozenset({Purpose.REPORT_READ}),
        Capability.REPORTS_SEARCH: frozenset({Purpose.REPORT_READ}),
        Capability.REPORTS_RESOLVE_SET: frozenset({Purpose.REPORT_READ}),
        Capability.REPORTS_TYPES_CREATE: frozenset({Purpose.REPORT_AUTHORING}),
        Capability.REPORTS_TYPES_LIST: frozenset({Purpose.REPORT_READ}),
        Capability.REPORTS_PUBLISH: frozenset({Purpose.REPORT_AUTHORING}),
        Capability.REPORTS_UPDATE: frozenset({Purpose.REPORT_AUTHORING}),
        Capability.REPORTS_HISTORY: frozenset({Purpose.REPORT_READ}),
        # Lifecycle moves take their own purpose and only it: a grant issued to
        # publish or revise a report must not also be able to Trash it (RD-14).
        Capability.REPORTS_ARCHIVE: frozenset({Purpose.REPORT_LIFECYCLE}),
        Capability.REPORTS_DELETE: frozenset({Purpose.REPORT_LIFECYCLE}),
        Capability.REPORTS_RESTORE: frozenset({Purpose.REPORT_LIFECYCLE}),
        # WP05b custody: purposes of their own, implied by no other purpose, so
        # a grant to publish or move a report can neither hold it nor change the
        # retention policy.
        Capability.REPORTS_HOLD_PLACE: frozenset({Purpose.REPORT_HOLD}),
        Capability.REPORTS_HOLD_RELEASE: frozenset({Purpose.REPORT_HOLD}),
        Capability.REPORTS_RETENTION_SET: frozenset({Purpose.REPORT_RETENTION}),
        Capability.REPORTS_RETENTION_GET: frozenset({Purpose.REPORT_RETENTION}),
        # WP06 transfer: uploading content is authoring it; reading a range of a
        # version is reading the report. No new purpose.
        Capability.REPORTS_TRANSFER_BEGIN: frozenset({Purpose.REPORT_AUTHORING}),
        Capability.REPORTS_TRANSFER_APPEND: frozenset({Purpose.REPORT_AUTHORING}),
        Capability.REPORTS_TRANSFER_FINALIZE: frozenset({Purpose.REPORT_AUTHORING}),
        Capability.REPORTS_TRANSFER_ABORT: frozenset({Purpose.REPORT_AUTHORING}),
        Capability.REPORTS_TRANSFER_READ_CHUNK: frozenset({Purpose.REPORT_READ}),
        Capability.ENTITIES_SEARCH: frozenset({Purpose.ENTITY_READ}),
        Capability.ENTITIES_UNRESOLVED_MENTIONS: frozenset({Purpose.ENTITY_READ}),
        Capability.ENTITIES_GET: frozenset({Purpose.ENTITY_READ}),
        Capability.ENTITIES_RESOLVE: frozenset({Purpose.ENTITY_READ}),
        Capability.ENTITIES_CONTEXT: frozenset({Purpose.ENTITY_READ}),
        Capability.ENTITIES_RELATIONSHIPS: frozenset({Purpose.ENTITY_READ}),
        # WP-RI-A-02. The two paged child listings join the read purpose; the
        # ten writes take the plane's new one. The argument for the split is
        # beside `Purpose.ENTITY_AUTHORING` and is the one this module makes for
        # every other plane that reads and writes the same rows.
        Capability.ENTITIES_IDENTIFIERS_LIST: frozenset({Purpose.ENTITY_READ}),
        Capability.ENTITIES_ALIASES_LIST: frozenset({Purpose.ENTITY_READ}),
        Capability.ENTITIES_CREATE: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_UPDATE: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_ARCHIVE: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_RESTORE: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_IDENTIFIERS_BIND: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_IDENTIFIERS_RETIRE: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_IDENTIFIERS_SUPERSEDE: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_ALIASES_ADD: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_ALIASES_RETIRE: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_ALIASES_SUPERSEDE: frozenset({Purpose.ENTITY_AUTHORING}),
        # `entities.assignments.list` reuses `ENTITY_READ`, and the reuse widens
        # nothing: it returns the assignment rows `entities.context` already
        # assembles into a card and `entities.resolve` already corroborates
        # against, for the same Principal over the same table. A read purpose of
        # its own would map to exactly one capability and separate nothing.
        Capability.ENTITIES_ASSIGNMENTS_LIST: frozenset({Purpose.ENTITY_READ}),
        # The six directed writes, all under `ENTITY_AUTHORING` and none of them
        # under `ENTITY_READ`. The separation is the rule `purpose.py` states
        # for the capture plane: a purpose wide enough to cover writing and
        # reading is a purpose that grants both, and a grant issued so an
        # assistant may look up who someone reports to must not also let it
        # assert that they do.
        #
        # **The `end` transitions travel with the writes rather than taking a
        # purpose of their own**, exactly as `documents.archive` and
        # `relationship_memory.archive` do. Ending an assignment is the same
        # authority over the same row as revising it -- it is how a correction to
        # a record's *identity* is expressed, since type, endpoints and scope are
        # not editable in place -- so splitting it off would separate a pair of
        # acts that are always held together.
        Capability.ENTITIES_ASSIGNMENTS_CREATE: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_ASSIGNMENTS_REVISE: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_ASSIGNMENTS_END: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_RELATIONSHIPS_CREATE: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_RELATIONSHIPS_REVISE: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_RELATIONSHIPS_END: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_OBSERVATIONS_LIST: frozenset({Purpose.ENTITY_READ}),
        # The two writes, each under exactly one purpose. `entities.observe` is
        # deliberately *not* permitted under `ENTITY_AUTHORING`: an ingest path
        # writes evidence continuously and must never be able to decide an
        # identity, and a capability permitted under both purposes would be
        # reachable by whichever grant a caller happened to hold.
        Capability.ENTITIES_OBSERVE: frozenset({Purpose.ENTITY_OBSERVATION_INGEST}),
        Capability.ENTITIES_UNRESOLVED_MENTIONS_RESOLVE: frozenset({Purpose.ENTITY_AUTHORING}),
        # One purpose each, and none of the three reuses `entity_authoring`.
        # `entity_proposal` is the producer's, and the pairing is what makes
        # operator §16's "a producer may not self-promote" a property of the
        # grant: a client granted this purpose can invoke exactly one capability
        # with it, and that capability writes a request.
        Capability.ENTITIES_PROPOSALS_CREATE: frozenset({Purpose.ENTITY_PROPOSAL}),
        # All four merge/split preview/apply capabilities take the same purpose
        # and only that purpose. The coupling is deliberate; `purpose.py` argues
        # it, and `_WRITE_CAPABILITIES` below records the persistence behaviour
        # that makes both previews writes.
        Capability.ENTITIES_MERGE_PREVIEW: frozenset({Purpose.ENTITY_IDENTITY_CORRECTION}),
        Capability.ENTITIES_MERGE: frozenset({Purpose.ENTITY_IDENTITY_CORRECTION}),
        Capability.ENTITIES_IDENTITY_HISTORY: frozenset({Purpose.ENTITY_READ}),
        Capability.ENTITIES_SPLIT_PREVIEW: frozenset({Purpose.ENTITY_IDENTITY_CORRECTION}),
        Capability.ENTITIES_SPLIT: frozenset({Purpose.ENTITY_IDENTITY_CORRECTION}),
        # `RI-ENT-WP-10`'s five reads, all under `ENTITY_READ` and no new
        # purpose. The reuse widens nothing: they return rows of the same
        # Principal's own entities that `entities.context` already summarises
        # and `entities.resolve` already corroborates against, and a read
        # purpose of its own would map to exactly these five and separate them
        # from nothing. None of them is permitted under `ENTITY_AUTHORING`,
        # which is what keeps them out of `_ENTITY_WRITE_CAPABILITIES` --
        # `tests/contract/test_entity_write_gate.py` derives that set from this
        # mapping, so a read admitted under a write purpose here would be a
        # write gate this plane never intended.
        Capability.ENTITIES_PROFILE: frozenset({Purpose.ENTITY_READ}),
        Capability.ENTITIES_NAMES_LIST: frozenset({Purpose.ENTITY_READ}),
        Capability.ENTITIES_ADDRESSES_LIST: frozenset({Purpose.ENTITY_READ}),
        Capability.ENTITIES_COMMUNICATION_LIST: frozenset({Purpose.ENTITY_READ}),
        Capability.ENTITIES_PARTICIPATIONS_LIST: frozenset({Purpose.ENTITY_READ}),
        Capability.ENTITIES_GRAPH: frozenset({Purpose.ENTITY_READ}),
        # `RI-ENT-WP-11`'s record-family writes, all under `ENTITY_AUTHORING`
        # and none under `ENTITY_READ`. The separation is the rule `purpose.py`
        # states and the directed six already keep: a purpose wide enough to
        # cover writing and reading is a purpose that grants both, and a grant
        # issued so an assistant may read somebody's recorded addresses must not
        # also let it record one.
        #
        # **Reusing `ENTITY_AUTHORING` rather than minting a purpose per family
        # widens nothing.** A purpose is the authority a grant carries, and
        # these write canonical fact about the acting Principal's own entities
        # -- the same act, on neighbouring tables, that `entities.update` and
        # the directed writes already perform under it. A purpose of its own
        # would map to exactly these fifteen and separate them from nothing a
        # holder of `ENTITY_AUTHORING` cannot already do.
        #
        # **The retire/end transitions travel with the writes**, exactly as the
        # directed `end` names and `documents.archive` do. Withdrawing a name is
        # the same authority over the same row as superseding it, so splitting
        # it off would separate a pair of acts always held together.
        Capability.ENTITIES_NAMES_ADD: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_NAMES_SUPERSEDE: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_NAMES_RETIRE: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_ADDRESSES_ADD: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_ADDRESSES_REVISE: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_ADDRESSES_RETIRE: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_COMMUNICATION_ADD: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_COMMUNICATION_REVISE: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_COMMUNICATION_RETIRE: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_PARTICIPATIONS_CREATE: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_PARTICIPATIONS_REVISE: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_PARTICIPATIONS_END: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_AFFILIATIONS_CREATE: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_AFFILIATIONS_REVISE: frozenset({Purpose.ENTITY_AUTHORING}),
        Capability.ENTITIES_AFFILIATIONS_END: frozenset({Purpose.ENTITY_AUTHORING}),
        # The Relationship Memory pair, and neither is a reuse. `D-91`'s test
        # asks whether reuse would widen the grant, and here it plainly would in
        # both directions: `entity_read` is the identity plane — aliases,
        # identifiers, assignments, edges — and admitting a memory read under it
        # would let a grant issued to learn who someone *is* also return what the
        # user privately wrote about them; `capture_authoring` is ADR-003's
        # append-only capture plane and admitting a memory write under it would
        # let a grant issued to store a Quick Note write an entity-bound
        # assertion about another person.
        #
        # **Writing and reading are separated, and the lifecycle transitions
        # travel with the writes.** A purpose wide enough to cover both is a
        # purpose that grants both, which is the rule `purpose.py` states for the
        # capture plane. `archive` and `restore` sit under
        # `relationship_memory_authoring` rather than under a purpose of their
        # own, exactly as `documents.archive`/`documents.restore` sit under
        # `document_authoring`: they write, they touch only the acting
        # Principal's own memories, they destroy nothing and each undoes the
        # other. The residual is stated rather than smoothed over: a grant issued
        # to write a memory also reaches the reversible lifecycle state of every
        # memory that Principal holds. It does not reach a *read* of any of them,
        # which is the separation that matters here more than anywhere else in
        # this schema.
        Capability.RELATIONSHIP_MEMORY_CREATE: frozenset({Purpose.RELATIONSHIP_MEMORY_AUTHORING}),
        Capability.RELATIONSHIP_MEMORY_REVISE: frozenset({Purpose.RELATIONSHIP_MEMORY_AUTHORING}),
        Capability.RELATIONSHIP_MEMORY_ARCHIVE: frozenset({Purpose.RELATIONSHIP_MEMORY_AUTHORING}),
        Capability.RELATIONSHIP_MEMORY_RESTORE: frozenset({Purpose.RELATIONSHIP_MEMORY_AUTHORING}),
        Capability.RELATIONSHIP_MEMORY_GET: frozenset({Purpose.RELATIONSHIP_MEMORY_READ}),
        Capability.RELATIONSHIP_MEMORY_LIST: frozenset({Purpose.RELATIONSHIP_MEMORY_READ}),
        Capability.RELATIONSHIP_MEMORY_SEARCH: frozenset({Purpose.RELATIONSHIP_MEMORY_READ}),
        Capability.RELATIONSHIP_MEMORY_HISTORY: frozenset({Purpose.RELATIONSHIP_MEMORY_READ}),
        # The producer path, mapped to the producer purpose and to nothing else.
        # A grant issued so a rule can raise candidates reaches this capability
        # and neither `relationship_memory.create` nor any of the four reads.
        Capability.RELATIONSHIP_MEMORY_PROPOSE: frozenset({Purpose.RELATIONSHIP_MEMORY_PROPOSAL}),
        Capability.CANVAS_WORKSPACE_GET: frozenset({Purpose.CANVAS_WORKSPACE_READ}),
        Capability.CANVAS_WORKSPACE_PUT: frozenset({Purpose.CANVAS_WORKSPACE_AUTHORING}),
        # `PC-CM-IMP-WP04`. One purpose across the Constraint read family, and
        # one purpose only.
        # `constraint_read` is minted rather than borrowed on the rule this
        # module applies everywhere (`D-91`): would reuse widen the grant? Every
        # candidate does. `task_read` and `commitment_read` are the work-tracking
        # planes, and a Constraint is a Project control whose parties, evidence
        # links and history are not a task's; `document_read` is the managed
        # custody plane; `entity_read` is identity. Admitting a Register read
        # under any of them would let a grant issued for one plane return
        # another's rows.
        #
        # The read half maps to `constraint_read` and to nothing else, and the
        # authoring half below maps to `constraint_authoring` and to nothing
        # else. No name appears under both purposes: that disjointness *is* the
        # read/authoring separation the acceptance criteria ask for, and it is
        # now proved by two mapped sets rather than, as at WP04, by the absence
        # of one of them (PC-CM-IMP-WP07).
        Capability.CONSTRAINTS_READ: frozenset({Purpose.CONSTRAINT_READ}),
        Capability.CONSTRAINTS_LIST: frozenset({Purpose.CONSTRAINT_READ}),
        Capability.CONSTRAINTS_SEARCH: frozenset({Purpose.CONSTRAINT_READ}),
        Capability.CONSTRAINTS_HISTORY: frozenset({Purpose.CONSTRAINT_READ}),
        Capability.CONSTRAINTS_OVERVIEW: frozenset({Purpose.CONSTRAINT_READ}),
        Capability.CONSTRAINTS_PORTFOLIO_LIST: frozenset({Purpose.CONSTRAINT_READ}),
        Capability.CONSTRAINTS_PORTFOLIO_SEARCH: frozenset({Purpose.CONSTRAINT_READ}),
        Capability.CONSTRAINTS_PORTFOLIO_OVERVIEW: frozenset({Purpose.CONSTRAINT_READ}),
        Capability.CONSTRAINT_CATEGORIES_LIST: frozenset({Purpose.CONSTRAINT_READ}),
        Capability.CONSTRAINTS_CREATE: frozenset({Purpose.CONSTRAINT_AUTHORING}),
        Capability.CONSTRAINTS_CREATE_PUBLISHED: frozenset({Purpose.CONSTRAINT_AUTHORING}),
        Capability.CONSTRAINTS_PUBLISH: frozenset({Purpose.CONSTRAINT_AUTHORING}),
        Capability.CONSTRAINTS_UPDATE: frozenset({Purpose.CONSTRAINT_AUTHORING}),
        Capability.CONSTRAINTS_TRANSITION: frozenset({Purpose.CONSTRAINT_AUTHORING}),
        Capability.CONSTRAINTS_CLOSE: frozenset({Purpose.CONSTRAINT_AUTHORING}),
        Capability.CONSTRAINTS_CLOSE_FOLLOW_UP: frozenset({Purpose.CONSTRAINT_AUTHORING}),
        Capability.CONSTRAINTS_VOID: frozenset({Purpose.CONSTRAINT_AUTHORING}),
        Capability.CONSTRAINTS_REOPEN: frozenset({Purpose.CONSTRAINT_AUTHORING}),
        Capability.CONSTRAINT_CATEGORIES_CREATE: frozenset({Purpose.CONSTRAINT_AUTHORING}),
        Capability.CONSTRAINT_CATEGORIES_UPDATE: frozenset({Purpose.CONSTRAINT_AUTHORING}),
        Capability.CONSTRAINT_CATEGORIES_DEACTIVATE: frozenset({Purpose.CONSTRAINT_AUTHORING}),
        Capability.CONSTRAINT_CATEGORIES_REORDER: frozenset({Purpose.CONSTRAINT_AUTHORING}),
        Capability.PROJECT_CONTROLS_CONFIGURE: frozenset({Purpose.CONSTRAINT_AUTHORING}),
        Capability.PROJECT_CONTROLS_STATUS: frozenset({Purpose.CONSTRAINT_READ}),
        Capability.CONSTRAINT_SYNC_STATE: frozenset({Purpose.CONSTRAINT_SYNC_READ}),
        Capability.CONSTRAINT_SYNC_DELTA: frozenset({Purpose.CONSTRAINT_SYNC_READ}),
        Capability.CONSTRAINT_SYNC_CONFLICTS: frozenset({Purpose.CONSTRAINT_SYNC_READ}),
        Capability.CONSTRAINT_SYNC_PREVIEW: frozenset({Purpose.CONSTRAINT_SYNC_AUTHORING}),
        Capability.CONSTRAINT_SYNC_APPLY: frozenset({Purpose.CONSTRAINT_SYNC_AUTHORING}),
        Capability.CONSTRAINT_SYNC_ACKNOWLEDGE: frozenset({Purpose.CONSTRAINT_SYNC_AUTHORING}),
        Capability.CONSTRAINT_SYNC_RESOLVE: frozenset({Purpose.CONSTRAINT_SYNC_AUTHORING}),
        Capability.CONSTRAINT_EXTERNAL_REFS_LIST: frozenset({Purpose.CONSTRAINT_READ}),
        Capability.CONSTRAINT_EXTERNAL_REFS_RESOLVE: frozenset({Purpose.CONSTRAINT_READ}),
        Capability.CONSTRAINT_EXTERNAL_REFS_BIND: frozenset({Purpose.CONSTRAINT_AUTHORING}),
        Capability.CONSTRAINT_EXTERNAL_REFS_UNBIND: frozenset({Purpose.CONSTRAINT_AUTHORING}),
        Capability.CONSTRAINT_SIGNALS_LIST: frozenset({Purpose.CONSTRAINT_READ}),
        Capability.CONSTRAINT_SIGNALS_REVIEW: frozenset({Purpose.CONSTRAINT_AUTHORING}),
        # Meeting records (WP-MTG-04): each name maps to exactly one purpose of
        # the plane's read/authoring pair and never to both, which is the
        # read/authoring separation `purpose.py` states for the pair.
        Capability.MEETINGS_READ: frozenset({Purpose.MEETING_READ}),
        Capability.MEETINGS_LIST: frozenset({Purpose.MEETING_READ}),
        Capability.MEETINGS_SEARCH: frozenset({Purpose.MEETING_READ}),
        Capability.MEETINGS_CREATE: frozenset({Purpose.MEETING_AUTHORING}),
        Capability.MEETINGS_UPDATE: frozenset({Purpose.MEETING_AUTHORING}),
        Capability.MEETINGS_SERIES_UPDATE: frozenset({Purpose.MEETING_AUTHORING}),
        Capability.MEETINGS_PROVIDER_BIND: frozenset({Purpose.MEETING_AUTHORING}),
        Capability.MEETINGS_PROVIDER_REVIEW: frozenset({Purpose.MEETING_READ}),
        Capability.MEETINGS_PROVIDER_RECONCILE: frozenset({Purpose.MEETING_AUTHORING}),
        # The Record Event feed (WP-RE-06): exactly one purpose of its own.
        Capability.RECORD_EVENTS_LIST: frozenset({Purpose.RECORD_EVENT_READ}),
        # The Knowledge Assertion plane (KLP-WP-03): each name maps to exactly
        # one purpose of the plane's read/authoring pair and never to both
        # (KLP-AC-015). The five reads never write; the explicit create is the
        # plane's only WP-03 write.
        Capability.KNOWLEDGE_ASSERTIONS_READ: frozenset({Purpose.KNOWLEDGE_ASSERTION_READ}),
        Capability.KNOWLEDGE_ASSERTIONS_LIST: frozenset({Purpose.KNOWLEDGE_ASSERTION_READ}),
        Capability.KNOWLEDGE_ASSERTIONS_SEARCH: frozenset({Purpose.KNOWLEDGE_ASSERTION_READ}),
        Capability.KNOWLEDGE_ASSERTIONS_HISTORY: frozenset({Purpose.KNOWLEDGE_ASSERTION_READ}),
        Capability.KNOWLEDGE_ASSERTIONS_REVEAL: frozenset({Purpose.KNOWLEDGE_ASSERTION_READ}),
        Capability.KNOWLEDGE_ASSERTIONS_CREATE: frozenset({Purpose.KNOWLEDGE_ASSERTION_AUTHORING}),
        # KLP-WP-04 (KLP-AC-015/016): the discovery pair maps to exactly one
        # purpose of its own, the remote-write `knowledge_assertion_observation`,
        # and never to the explicit-create authoring purpose: a grant issued to
        # author a fact by hand must never also submit observations, nor the
        # reverse.
        Capability.KNOWLEDGE_ASSERTIONS_SUBMIT: frozenset(
            {Purpose.KNOWLEDGE_ASSERTION_OBSERVATION}
        ),
        Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT: frozenset(
            {Purpose.KNOWLEDGE_ASSERTION_OBSERVATION}
        ),
        # KLP-WP-05 (KLP-AC-015): provenance maps to exactly one purpose of its
        # own, `record_event_provenance_read`, and never to the feed's
        # `record_event_read`: a grant issued to list the feed must never also
        # disclose submission lineage, and the reverse.
        Capability.RECORD_EVENTS_PROVENANCE: frozenset({Purpose.RECORD_EVENT_PROVENANCE_READ}),
        # Record lineage S1: each Issue name maps to exactly one purpose of the
        # plane's read/authoring pair, so a grant issued to read Issues cannot
        # change one.
        Capability.ISSUES_READ: frozenset({Purpose.ISSUE_READ}),
        Capability.ISSUES_LIST: frozenset({Purpose.ISSUE_READ}),
        Capability.ISSUES_CREATE: frozenset({Purpose.ISSUE_AUTHORING}),
        Capability.ISSUES_UPDATE: frozenset({Purpose.ISSUE_AUTHORING}),
        Capability.ISSUES_PROJECT_LINKS_ADD: frozenset({Purpose.ISSUE_AUTHORING}),
        Capability.ISSUES_PROJECT_LINKS_END: frozenset({Purpose.ISSUE_AUTHORING}),
        Capability.ISSUES_MEMBERSHIPS_ADD: frozenset({Purpose.ISSUE_AUTHORING}),
        Capability.ISSUES_MEMBERSHIPS_END: frozenset({Purpose.ISSUE_AUTHORING}),
        # The association writes and the lineage read carry a purpose pair of
        # their own: a grant issued to author Issues must not assert lineage
        # between other records, nor read it.
        Capability.RECORDS_ASSOCIATIONS_ASSERT: frozenset({Purpose.RECORD_LINEAGE_AUTHORING}),
        Capability.RECORDS_ASSOCIATIONS_CORRECT: frozenset({Purpose.RECORD_LINEAGE_AUTHORING}),
        Capability.RECORDS_ASSOCIATIONS_END: frozenset({Purpose.RECORD_LINEAGE_AUTHORING}),
        Capability.RECORDS_LINEAGE: frozenset({Purpose.RECORD_LINEAGE_READ}),
        # Version metadata is a Meeting read; a historical body is a widening
        # over `meeting_read` and carries its own purpose.
        Capability.MEETINGS_NOTES_VERSIONS: frozenset({Purpose.MEETING_READ}),
        Capability.MEETINGS_NOTES_READ_VERSION: frozenset({Purpose.MEETING_NOTE_HISTORY_READ}),
        # Record lineage S2 (S2 contract section 7). The composites write native
        # Work rows, so a grant for Issue authoring must not silently become a
        # grant to create Tasks and Commitments: their purpose is their own.
        Capability.ISSUES_CLOSE: frozenset({Purpose.ISSUE_AUTHORING}),
        Capability.ISSUES_REOPEN: frozenset({Purpose.ISSUE_AUTHORING}),
        Capability.ISSUES_CLOSURE_READINESS: frozenset({Purpose.ISSUE_READ}),
        Capability.ISSUES_MEMBERSHIPS_CORRECT: frozenset({Purpose.ISSUE_AUTHORING}),
        Capability.ISSUES_HANDOFFS_RECORD: frozenset({Purpose.ISSUE_AUTHORING}),
        Capability.ISSUES_HANDOFFS_LIST: frozenset({Purpose.ISSUE_READ}),
        Capability.ISSUES_WORK_CREATE_TASK: frozenset({Purpose.ISSUE_WORK_AUTHORING}),
        Capability.ISSUES_WORK_CREATE_COMMITMENT: frozenset({Purpose.ISSUE_WORK_AUTHORING}),
        # Record lineage S3 (S3 contract section 7). The backfill has a purpose of
        # its own: no lineage or Issue grant may become one.
        Capability.RECORDS_ASSOCIATIONS_CONTEST: frozenset({Purpose.RECORD_LINEAGE_AUTHORING}),
        Capability.RECORDS_ASSOCIATIONS_REINSTATE: frozenset({Purpose.RECORD_LINEAGE_AUTHORING}),
        Capability.RECORDS_ASSOCIATIONS_HISTORY: frozenset({Purpose.RECORD_LINEAGE_READ}),
        Capability.ISSUES_HISTORY: frozenset({Purpose.ISSUE_READ}),
        Capability.ISSUES_TIMELINE: frozenset({Purpose.ISSUE_READ}),
        Capability.ISSUES_HANDOFFS_CORRECT: frozenset({Purpose.ISSUE_AUTHORING}),
        Capability.RECORDS_BACKFILL_PLAN: frozenset({Purpose.LINEAGE_BACKFILL}),
        Capability.RECORDS_BACKFILL_REPORT: frozenset({Purpose.LINEAGE_BACKFILL}),
        # Record lineage S4 (S4 contract section 7). The 2 Program reads have a
        # purpose of their own (D-91: a Program read reaches the Entities,
        # Projects, Commitments, Issues and Constraints of many Projects, which
        # no existing purpose names); the v2 Commitment reads and the manifest
        # read reuse their v1 siblings' purposes: same data, same domain.
        Capability.PROGRAMS_MEMBERS_RESOLVE: frozenset({Purpose.PROGRAM_REPORTING_READ}),
        Capability.PROGRAMS_OVERVIEW: frozenset({Purpose.PROGRAM_REPORTING_READ}),
        Capability.COMMITMENTS_V2_READ: frozenset({Purpose.COMMITMENT_READ}),
        Capability.COMMITMENTS_V2_LIST: frozenset({Purpose.COMMITMENT_READ}),
        Capability.COMMITMENTS_V2_SEARCH: frozenset({Purpose.COMMITMENT_READ}),
        Capability.COMMITMENTS_V2_WAITING_ON: frozenset({Purpose.COMMITMENT_READ}),
        Capability.REPORTS_MANIFEST: frozenset({Purpose.REPORT_READ}),
        # Record lineage S3.1 (S3.1 contract section 7): no new purpose. Each
        # confirm takes the purpose of the write whose fact it promotes, and the
        # related read is a lineage read.
        Capability.RECORDS_ASSOCIATIONS_CONFIRM: frozenset({Purpose.RECORD_LINEAGE_AUTHORING}),
        Capability.ISSUES_MEMBERSHIPS_CONFIRM: frozenset({Purpose.ISSUE_AUTHORING}),
        Capability.ISSUES_PROJECT_LINKS_CONFIRM: frozenset({Purpose.ISSUE_AUTHORING}),
        Capability.RECORDS_LINEAGE_RELATED: frozenset({Purpose.RECORD_LINEAGE_READ}),
        # CPM Workbench S5b-2 (contract section 3.12): 2 purposes of their own
        # (D-91: schedule evidence is a source-bound derived plane no existing
        # purpose names). Import admits a source version; the 6 reads share one.
        Capability.SCHEDULE_PUBLICATIONS_IMPORT: frozenset({Purpose.SCHEDULE_IMPORT}),
        Capability.SCHEDULE_SERIES_LIST: frozenset({Purpose.SCHEDULE_READ}),
        Capability.SCHEDULE_PUBLICATIONS_LIST: frozenset({Purpose.SCHEDULE_READ}),
        Capability.SCHEDULE_PUBLICATIONS_READ: frozenset({Purpose.SCHEDULE_READ}),
        Capability.SCHEDULE_ACTIVITIES_LIST: frozenset({Purpose.SCHEDULE_READ}),
        Capability.SCHEDULE_ACTIVITIES_HISTORY: frozenset({Purpose.SCHEDULE_READ}),
        Capability.SCHEDULE_CHANGES_LIST: frozenset({Purpose.SCHEDULE_READ}),
        # Schedule Scenarios S6-3 (contract section 6.1): 3 purposes of their own --
        # client analysis authoring, the plane reads and the operator's baseline
        # approval.
        Capability.SCHEDULE_SCENARIOS_CREATE: frozenset({Purpose.SCHEDULE_ANALYSIS_AUTHORING}),
        Capability.SCHEDULE_SCENARIO_VERSIONS_CREATE: frozenset(
            {Purpose.SCHEDULE_ANALYSIS_AUTHORING}
        ),
        Capability.SCHEDULE_CPM_RUNS_CREATE: frozenset({Purpose.SCHEDULE_ANALYSIS_AUTHORING}),
        Capability.SCHEDULE_SCENARIO_OUTPUTS_RECORD: frozenset(
            {Purpose.SCHEDULE_ANALYSIS_AUTHORING}
        ),
        Capability.SCHEDULE_BASELINES_PROPOSE: frozenset({Purpose.SCHEDULE_ANALYSIS_AUTHORING}),
        Capability.SCHEDULE_BASELINES_WITHDRAW: frozenset({Purpose.SCHEDULE_ANALYSIS_AUTHORING}),
        Capability.SCHEDULE_BASELINES_APPROVE: frozenset({Purpose.SCHEDULE_BASELINE_APPROVAL}),
        Capability.SCHEDULE_BASELINES_REJECT: frozenset({Purpose.SCHEDULE_BASELINE_APPROVAL}),
        Capability.SCHEDULE_BASELINES_REVOKE: frozenset({Purpose.SCHEDULE_BASELINE_APPROVAL}),
        Capability.SCHEDULE_BASELINES_SET_GOVERNING: frozenset(
            {Purpose.SCHEDULE_BASELINE_APPROVAL}
        ),
        Capability.SCHEDULE_SCENARIOS_LIST: frozenset({Purpose.SCHEDULE_ANALYSIS_READ}),
        Capability.SCHEDULE_SCENARIOS_READ: frozenset({Purpose.SCHEDULE_ANALYSIS_READ}),
        Capability.SCHEDULE_SCENARIO_VERSIONS_READ: frozenset({Purpose.SCHEDULE_ANALYSIS_READ}),
        Capability.SCHEDULE_SCENARIO_VERSIONS_ACTIVITIES: frozenset(
            {Purpose.SCHEDULE_ANALYSIS_READ}
        ),
        Capability.SCHEDULE_SCENARIO_VERSIONS_RELATIONSHIPS: frozenset(
            {Purpose.SCHEDULE_ANALYSIS_READ}
        ),
        Capability.SCHEDULE_SCENARIO_VERSIONS_CHANGES: frozenset({Purpose.SCHEDULE_ANALYSIS_READ}),
        Capability.SCHEDULE_CPM_RUNS_READ: frozenset({Purpose.SCHEDULE_ANALYSIS_READ}),
        Capability.SCHEDULE_CPM_RUNS_ACTIVITIES: frozenset({Purpose.SCHEDULE_ANALYSIS_READ}),
        Capability.SCHEDULE_SCENARIO_OUTPUTS_LIST: frozenset({Purpose.SCHEDULE_ANALYSIS_READ}),
        Capability.SCHEDULE_SCENARIO_OUTPUTS_READ: frozenset({Purpose.SCHEDULE_ANALYSIS_READ}),
        Capability.SCHEDULE_SERIES_CURRENT: frozenset({Purpose.SCHEDULE_ANALYSIS_READ}),
        Capability.SCHEDULE_SERIES_MATCH_DECISIONS: frozenset({Purpose.SCHEDULE_ANALYSIS_READ}),
        Capability.SCHEDULE_BASELINES_LIST: frozenset({Purpose.SCHEDULE_ANALYSIS_READ}),
        Capability.SCHEDULE_BASELINES_READ: frozenset({Purpose.SCHEDULE_ANALYSIS_READ}),
        Capability.SCHEDULE_BASELINES_GOVERNING: frozenset({Purpose.SCHEDULE_ANALYSIS_READ}),
        Capability.SCHEDULE_BASELINES_COMPARE: frozenset({Purpose.SCHEDULE_ANALYSIS_READ}),
        # Files workspace (contract section 1.1): each permits exactly its one purpose.
        Capability.FILES_WORKSPACES_LIST: frozenset({Purpose.FILE_WORKSPACE_READ}),
        Capability.FILES_LIST: frozenset({Purpose.FILE_WORKSPACE_READ}),
        Capability.FILES_STAT: frozenset({Purpose.FILE_WORKSPACE_READ}),
        Capability.FILES_SEARCH: frozenset({Purpose.FILE_WORKSPACE_READ}),
        Capability.FILES_PREVIEW: frozenset({Purpose.FILE_WORKSPACE_READ}),
        Capability.FILES_HISTORY: frozenset({Purpose.FILE_WORKSPACE_READ}),
        Capability.FILES_DOWNLOAD_BEGIN: frozenset({Purpose.FILE_WORKSPACE_READ}),
        Capability.FILES_MKDIR: frozenset({Purpose.FILE_WORKSPACE_AUTHORING}),
        Capability.FILES_COPY: frozenset({Purpose.FILE_WORKSPACE_AUTHORING}),
        Capability.FILES_UPLOAD_BEGIN: frozenset({Purpose.FILE_WORKSPACE_AUTHORING}),
        Capability.FILES_UPLOAD_ABORT: frozenset({Purpose.FILE_WORKSPACE_AUTHORING}),
        Capability.FILES_RENAME: frozenset({Purpose.FILE_WORKSPACE_AUTHORING}),
        Capability.FILES_MOVE: frozenset({Purpose.FILE_WORKSPACE_AUTHORING}),
        Capability.FILES_TRASH: frozenset({Purpose.FILE_WORKSPACE_AUTHORING}),
        Capability.FILES_RESTORE: frozenset({Purpose.FILE_WORKSPACE_AUTHORING}),
        Capability.FILES_UPLOAD_FINALIZE: frozenset({Purpose.FILE_WORKSPACE_AUTHORING}),
        Capability.FILES_WRITE_TEXT: frozenset({Purpose.FILE_WORKSPACE_AUTHORING}),
        # Communications intelligence WP4-S5 (ruling D7): the three reads, each
        # to exactly the one purpose of their own.
        Capability.COMMUNICATIONS_SEARCH: frozenset({Purpose.COMMUNICATIONS_READ}),
        Capability.COMMUNICATIONS_READ: frozenset({Purpose.COMMUNICATIONS_READ}),
        Capability.COMMUNICATIONS_COVERAGE: frozenset({Purpose.COMMUNICATIONS_READ}),
        # P6 XER import S7-4a (contract section 10.1): the import and the
        # selection each to a write purpose of its own; the 5 reads to the
        # Schedule read purpose, as the S5 reads they sit beside.
        Capability.SCHEDULE_PUBLICATIONS_IMPORT_P6: frozenset({Purpose.SCHEDULE_P6_IMPORT}),
        Capability.SCHEDULE_P6_FIELDS_AVAILABLE: frozenset({Purpose.SCHEDULE_READ}),
        Capability.SCHEDULE_P6_FIELDS_SET_CAPTURED: frozenset({Purpose.SCHEDULE_P6_CONFIGURATION}),
        Capability.SCHEDULE_P6_ACTIVITIES_LIST: frozenset({Purpose.SCHEDULE_READ}),
        Capability.SCHEDULE_P6_RELATIONSHIPS_LIST: frozenset({Purpose.SCHEDULE_READ}),
        Capability.SCHEDULE_P6_CALENDARS_LIST: frozenset({Purpose.SCHEDULE_READ}),
        Capability.SCHEDULE_P6_FIELD_VALUES_LIST: frozenset({Purpose.SCHEDULE_READ}),
        # Project-report reads WP4P-S4 (design section 2.1): the five reads, each
        # to exactly the one purpose of their own.
        Capability.PROJECT_REPORTS_CATALOG: frozenset({Purpose.PROJECT_REPORTS_READ}),
        Capability.PROJECT_REPORTS_QUERY: frozenset({Purpose.PROJECT_REPORTS_READ}),
        Capability.PROJECT_REPORTS_RECORD_HISTORY: frozenset({Purpose.PROJECT_REPORTS_READ}),
        Capability.PROJECT_REPORTS_COMPARE: frozenset({Purpose.PROJECT_REPORTS_READ}),
        Capability.PROJECT_REPORTS_COVERAGE: frozenset({Purpose.PROJECT_REPORTS_READ}),
        # Meeting context WP5-S5 (ruling D2): the communications read purpose,
        # reused; never a purpose of its own.
        Capability.MEETINGS_CONTEXT_READ: frozenset({Purpose.COMMUNICATIONS_READ}),
        # PREPLOOP WP1: the attach is a Meeting write; the record read has the
        # one purpose of its own (ruling Q-1).
        Capability.MEETINGS_TRANSCRIPT_ATTACH: frozenset({Purpose.MEETING_AUTHORING}),
        Capability.MEETINGS_RECORD_READ: frozenset({Purpose.MEETING_RECORD_READ}),
        # WP-MS3 (ruling Q9): the two override writes, each to exactly the one
        # write purpose of their own.
        Capability.COMMUNICATIONS_STATUS_SET_OVERRIDE: frozenset(
            {Purpose.COMMUNICATIONS_STATUS_AUTHORING}
        ),
        Capability.COMMUNICATIONS_STATUS_CLEAR_OVERRIDE: frozenset(
            {Purpose.COMMUNICATIONS_STATUS_AUTHORING}
        ),
        # WP-LMR-2: a cross-plane read with the one purpose of its own.
        Capability.KNOWLEDGE_SEMANTIC_SEARCH: frozenset({Purpose.SEMANTIC_SEARCH_READ}),
        # WP-SUS-2: the two reads and the review, each with its one purpose.
        Capability.STANDUP_SIGNALS_PACK: frozenset({Purpose.STANDUP_SIGNALS_READ}),
        Capability.STANDUP_SIGNALS_LIST: frozenset({Purpose.STANDUP_SIGNALS_READ}),
        Capability.STANDUP_SIGNALS_REVIEW: frozenset({Purpose.STANDUP_SIGNALS_AUTHORING}),
        # PREPLOOP WP2/WP3: the plan reads and refines under the one planning
        # purpose of their own; a run is Meeting authoring and its read a Meeting read.
        Capability.PREP_PLAN_READ: frozenset({Purpose.MEETING_PREP_PLANNING}),
        Capability.PREP_PLAN_REFINE: frozenset({Purpose.MEETING_PREP_PLANNING}),
        Capability.PREP_RUN_SUBMIT: frozenset({Purpose.MEETING_AUTHORING}),
        Capability.PREP_RUN_READ: frozenset({Purpose.MEETING_READ}),
        # PREPLOOP WP4: the review reads and writes under purposes of their
        # own; the packet is record text, as `meetings.record.read`.
        Capability.PREP_REVIEWS_DUE: frozenset({Purpose.MEETING_PREP_REVIEW}),
        Capability.PREP_REVIEW_LEASE: frozenset({Purpose.MEETING_PREP_REVIEW_AUTHORING}),
        Capability.PREP_REVIEW_PACKET_READ: frozenset({Purpose.MEETING_RECORD_READ}),
        Capability.PREP_REVIEW_SUBMIT: frozenset({Purpose.MEETING_PREP_REVIEW_AUTHORING}),
        Capability.PREP_REVIEW_DISPUTES: frozenset({Purpose.MEETING_PREP_REVIEW}),
        Capability.PREP_REVIEW_RULE: frozenset({Purpose.MEETING_PREP_REVIEW_AUTHORING}),
        Capability.PREP_REVIEW_READ: frozenset({Purpose.MEETING_PREP_REVIEW}),
        # PREPLOOP WP5/WP6: the gap, lesson and trend reads and writes reuse the
        # review purposes (no new purpose; the audit purpose CHECK is unchanged).
        Capability.PREP_GAPS_DUE: frozenset({Purpose.MEETING_PREP_REVIEW}),
        Capability.PREP_GAPS_SEARCH: frozenset({Purpose.MEETING_PREP_REVIEW}),
        Capability.PREP_GAPS_REPORT: frozenset({Purpose.MEETING_PREP_REVIEW_AUTHORING}),
        Capability.PREP_LESSONS_LIST: frozenset({Purpose.MEETING_PREP_REVIEW}),
        Capability.PREP_LESSON_VETO: frozenset({Purpose.MEETING_PREP_REVIEW_AUTHORING}),
        Capability.PREP_TRENDS_READ: frozenset({Purpose.MEETING_PREP_REVIEW}),
        # WP-RMNT-1: no new purpose. The two reads disclose the Principal's own
        # handwritten meeting notes, which is what `meeting_record_read` already
        # discloses (note and transcript text); the submit records meeting
        # notes, as `meetings.transcript.attach` does under `meeting_authoring`.
        Capability.NOTEBOOKS_TRANSCRIPTION_PENDING: frozenset({Purpose.MEETING_RECORD_READ}),
        Capability.NOTEBOOKS_TRANSCRIPTION_PAGES: frozenset({Purpose.MEETING_RECORD_READ}),
        Capability.NOTEBOOKS_TRANSCRIPTION_SUBMIT: frozenset({Purpose.MEETING_AUTHORING}),
        # WP-ELR-2a: an entity's links are read under the entity read purpose.
        Capability.KNOWLEDGE_ENTITY_LINKS_READ: frozenset({Purpose.ENTITY_READ}),
        # WP-PDI-3: the eight project-document reads, under their own purpose.
        Capability.PROJECT_DOCUMENTS_SEARCH: frozenset({Purpose.PROJECT_DOCUMENTS_READ}),
        Capability.PROJECT_DOCUMENTS_READ: frozenset({Purpose.PROJECT_DOCUMENTS_READ}),
        Capability.PROJECT_DOCUMENTS_CONTENT_SEARCH: frozenset({Purpose.PROJECT_DOCUMENTS_READ}),
        Capability.PROJECT_DOCUMENTS_FAMILY: frozenset({Purpose.PROJECT_DOCUMENTS_READ}),
        Capability.PROJECT_DOCUMENTS_RELATED: frozenset({Purpose.PROJECT_DOCUMENTS_READ}),
        Capability.PROJECT_DOCUMENTS_CHANGES: frozenset({Purpose.PROJECT_DOCUMENTS_READ}),
        Capability.PROJECT_DOCUMENTS_COVERAGE: frozenset({Purpose.PROJECT_DOCUMENTS_READ}),
        Capability.PROJECT_DOCUMENTS_STATUS: frozenset({Purpose.PROJECT_DOCUMENTS_READ}),
        Capability.PROJECT_DOCUMENTS_REGISTER: frozenset({Purpose.PROJECT_DOCUMENTS_READ}),
        Capability.PROJECT_DOCUMENTS_CORPUS_SEARCH: frozenset({Purpose.PROJECT_DOCUMENTS_READ}),
        Capability.PROJECT_DOCUMENTS_FACTS: frozenset({Purpose.PROJECT_DOCUMENTS_READ}),
        Capability.PROJECT_DOCUMENTS_DOCUMENT: frozenset({Purpose.PROJECT_DOCUMENTS_READ}),
        # WP-CITE: record citations, under the record read purpose `records.*`
        # reads already use.
        Capability.RECORDS_CITE: frozenset({Purpose.RECORD_LINEAGE_READ}),
        Capability.FILES_PUBLICATION_BEGIN: frozenset({Purpose.FILE_PUBLICATION_AUTHORING}),
        Capability.FILES_PUBLICATION_STAGE: frozenset({Purpose.FILE_PUBLICATION_AUTHORING}),
        Capability.FILES_PUBLICATION_FINALIZE: frozenset({Purpose.FILE_PUBLICATION_AUTHORING}),
        Capability.FILES_PUBLICATION_STATUS: frozenset({Purpose.FILE_PUBLICATION_READ}),
        Capability.FILES_PUBLICATION_CANCEL: frozenset({Purpose.FILE_PUBLICATION_AUTHORING}),
        Capability.FILES_PUBLICATION_MONITOR: frozenset({Purpose.FILE_PUBLICATION_READ}),
        NativeSourceCapability.DISCOVER: frozenset({Purpose.SOURCE_INSPECTION}),
        NativeSourceCapability.CONFIGURE: frozenset({Purpose.BOUNDED_ENROLLMENT}),
        NativeSourceCapability.PREFLIGHT: frozenset({Purpose.SECURITY_VALIDATION}),
        NativeSourceCapability.SYNC: frozenset({Purpose.CONTENT_EXTRACTION}),
        NativeSourceCapability.STATUS: frozenset({Purpose.STATUS_OBSERVATION}),
        NativeSourceCapability.RETRY: frozenset({Purpose.CONTENT_EXTRACTION}),
        NativeSourceCapability.RECONCILE: frozenset({Purpose.CONTENT_EXTRACTION}),
        NativeSourceCapability.PAUSE: frozenset({Purpose.BOUNDED_ENROLLMENT}),
        NativeSourceCapability.RESUME: frozenset({Purpose.CONTENT_EXTRACTION}),
        NativeSourceCapability.BACKFILL: frozenset({Purpose.CONTENT_EXTRACTION}),
        NativeSourceCapability.DISABLE: frozenset({Purpose.BOUNDED_ENROLLMENT}),
    }
)

# Public capabilities that can change product-owned state. This is operation
# truth rather than an authorization-purpose shortcut.
_WRITE_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.SOURCES_ENROLL,
        Capability.CAPTURE_CREATE,
        Capability.CAPTURE_REVISE,
        Capability.CAPTURE_ARCHIVE,
        Capability.CAPTURE_RESTORE,
        Capability.REVIEW_DECIDE,
        Capability.CONTINUITY_PROJECTS_CREATE,
        Capability.CONTINUITY_PROJECTS_UPDATE,
        Capability.CONTINUITY_PROJECTS_CLOSE,
        Capability.CONTINUITY_SITUATIONS_CREATE,
        Capability.CONTINUITY_TASKS_CREATE,
        Capability.DOCUMENTS_CREATE,
        Capability.DOCUMENTS_REVISE,
        Capability.DOCUMENTS_ARCHIVE,
        Capability.DOCUMENTS_RESTORE,
        Capability.TASKS_CREATE,
        Capability.TASKS_UPDATE,
        Capability.TASKS_TRANSITION,
        Capability.TASKS_BULK_PREVIEW,
        Capability.TASKS_BULK_CONFIRM,
        Capability.TASKS_COMMENTS_CREATE,
        Capability.COMMITMENTS_CREATE,
        Capability.COMMITMENTS_UPDATE,
        Capability.COMMITMENTS_CLOSE,
        Capability.CONTEXT_FEEDBACK,
        Capability.GOODNOTES_PROPOSE,
        Capability.GOODNOTES_CORRECT,
        Capability.GOODNOTES_PULL,
        Capability.GOODNOTES_COMPLETE,
        Capability.GSQS_START,
        Capability.REPORTS_BEGIN_CYCLE,
        Capability.REPORTS_COMMIT,
        Capability.REPORTS_RECORD_RUN_STATE,
        Capability.REPORTS_TYPES_CREATE,
        Capability.REPORTS_PUBLISH,
        # Not additive: an update moves the head, and the lifecycle writes move
        # the root's state (the `capture.archive`/`capture.restore` precedent).
        Capability.REPORTS_UPDATE,
        Capability.REPORTS_ARCHIVE,
        Capability.REPORTS_DELETE,
        Capability.REPORTS_RESTORE,
        # WP05b: placing or releasing a hold flips the root's held state, and a
        # retention change supersedes the Principal's current policy; none is
        # additive (`reports.retention.get` is a read and stays out).
        Capability.REPORTS_HOLD_PLACE,
        Capability.REPORTS_HOLD_RELEASE,
        Capability.REPORTS_RETENTION_SET,
        # WP06: the four upload writes (additive below); `read_chunk` is a read.
        Capability.REPORTS_TRANSFER_BEGIN,
        Capability.REPORTS_TRANSFER_APPEND,
        Capability.REPORTS_TRANSFER_FINALIZE,
        Capability.REPORTS_TRANSFER_ABORT,
        Capability.RELATIONSHIP_MEMORY_CREATE,
        Capability.RELATIONSHIP_MEMORY_REVISE,
        Capability.RELATIONSHIP_MEMORY_ARCHIVE,
        Capability.RELATIONSHIP_MEMORY_RESTORE,
        Capability.ENTITIES_CREATE,
        Capability.ENTITIES_UPDATE,
        Capability.ENTITIES_ARCHIVE,
        Capability.ENTITIES_RESTORE,
        Capability.ENTITIES_IDENTIFIERS_BIND,
        Capability.ENTITIES_IDENTIFIERS_RETIRE,
        Capability.ENTITIES_IDENTIFIERS_SUPERSEDE,
        Capability.ENTITIES_ALIASES_ADD,
        Capability.ENTITIES_ALIASES_RETIRE,
        Capability.ENTITIES_ALIASES_SUPERSEDE,
        Capability.ENTITIES_ASSIGNMENTS_CREATE,
        Capability.ENTITIES_ASSIGNMENTS_REVISE,
        Capability.ENTITIES_ASSIGNMENTS_END,
        Capability.ENTITIES_RELATIONSHIPS_CREATE,
        Capability.ENTITIES_RELATIONSHIPS_REVISE,
        Capability.ENTITIES_RELATIONSHIPS_END,
        Capability.ENTITIES_OBSERVE,
        Capability.ENTITIES_UNRESOLVED_MENTIONS_RESOLVE,
        # Phase B's four, each classified from what it actually persists rather
        # than from what it is called (operator §25).
        #
        # `entities.proposals.create` inserts a row into
        # `knowledge.entity_proposals` (and its evidence links) through
        # `EntityGovernanceService.propose`. It is a write of a *request* and not
        # of canonical fact, and it is still a write.
        Capability.ENTITIES_PROPOSALS_CREATE,
        # `relationship_memory.propose` inserts a candidate and its evidence
        # rows. Same shape, other plane.
        Capability.RELATIONSHIP_MEMORY_PROPOSE,
        # **`entities.merge.preview` is a write, and this is the one people will
        # want to argue with.** It mutates no canonical record — that is what
        # makes it additive below — but it INSERTs a durable row into
        # `knowledge.entity_identity_previews` carrying a preview digest, a
        # conflict digest, an expiry and a consumption state, and
        # `entities.merge` later UPDATEs that row's `consumed_at`. A control row
        # a second request reads and consumes is product-owned state, so calling
        # this a read would be an annotation that contradicts the transaction.
        # `tasks.bulk_preview` is the established precedent and is here for the
        # same reason.
        Capability.ENTITIES_MERGE_PREVIEW,
        Capability.ENTITIES_SPLIT_PREVIEW,
        Capability.ENTITIES_MERGE,
        Capability.ENTITIES_SPLIT,
        # `RI-ENT-WP-11`'s record-family writes. Each inserts, supersedes or
        # retires a row in one of the five Entity-bound families and appends the
        # mutation-ledger row that accounts for it, so every one is a write by
        # what it persists rather than by what it is called (operator §25).
        Capability.ENTITIES_NAMES_ADD,
        Capability.ENTITIES_NAMES_SUPERSEDE,
        Capability.ENTITIES_NAMES_RETIRE,
        Capability.ENTITIES_ADDRESSES_ADD,
        Capability.ENTITIES_ADDRESSES_REVISE,
        Capability.ENTITIES_ADDRESSES_RETIRE,
        Capability.ENTITIES_COMMUNICATION_ADD,
        Capability.ENTITIES_COMMUNICATION_REVISE,
        Capability.ENTITIES_COMMUNICATION_RETIRE,
        Capability.ENTITIES_PARTICIPATIONS_CREATE,
        Capability.ENTITIES_PARTICIPATIONS_REVISE,
        Capability.ENTITIES_PARTICIPATIONS_END,
        Capability.ENTITIES_AFFILIATIONS_CREATE,
        Capability.ENTITIES_AFFILIATIONS_REVISE,
        Capability.ENTITIES_AFFILIATIONS_END,
        Capability.CANVAS_WORKSPACE_PUT,
        # The Constraint authoring names change product-owned state. The
        # original twelve plus Run 01 atomic create and settings configure are
        # here. The Constraint reads
        # are deliberately still absent, which is what keeps their generated MCP
        # tools annotated `read_only_hint`.
        Capability.CONSTRAINTS_CREATE,
        Capability.CONSTRAINTS_CREATE_PUBLISHED,
        Capability.CONSTRAINTS_PUBLISH,
        Capability.CONSTRAINTS_UPDATE,
        Capability.CONSTRAINTS_TRANSITION,
        Capability.CONSTRAINTS_CLOSE,
        Capability.CONSTRAINTS_CLOSE_FOLLOW_UP,
        Capability.CONSTRAINTS_VOID,
        Capability.CONSTRAINTS_REOPEN,
        Capability.CONSTRAINT_CATEGORIES_CREATE,
        Capability.CONSTRAINT_CATEGORIES_UPDATE,
        Capability.CONSTRAINT_CATEGORIES_DEACTIVATE,
        Capability.CONSTRAINT_CATEGORIES_REORDER,
        Capability.PROJECT_CONTROLS_CONFIGURE,
        Capability.CONSTRAINT_SYNC_PREVIEW,
        Capability.CONSTRAINT_SYNC_APPLY,
        Capability.CONSTRAINT_SYNC_ACKNOWLEDGE,
        Capability.CONSTRAINT_SYNC_RESOLVE,
        # PREPLOOP WP1: the attach changes product-owned state (and moves the
        # current transcript, so it is not additive). The record read is absent.
        Capability.MEETINGS_TRANSCRIPT_ATTACH,
        # PREPLOOP WP2/WP3: a plan read or refine persists a plan version a run
        # later cites (the `entities.merge.preview` reading: classified by what it
        # persists); a submit stores a run and moves the Meeting's prep head. The
        # run read is absent.
        Capability.PREP_PLAN_READ,
        Capability.PREP_PLAN_REFINE,
        Capability.PREP_RUN_SUBMIT,
        # PREPLOOP WP4: a lease, a grade and a ruling persist review state.
        Capability.PREP_REVIEW_LEASE,
        Capability.PREP_REVIEW_SUBMIT,
        Capability.PREP_REVIEW_RULE,
        # PREPLOOP WP5: a gap report and a lesson veto persist review state.
        Capability.PREP_GAPS_REPORT,
        Capability.PREP_LESSON_VETO,
        # WP-RMNT-1: a transcription submit stores a row and moves the read.
        Capability.NOTEBOOKS_TRANSCRIPTION_SUBMIT,
        # WP-CEREF: both pairing writes change product-owned state.
        Capability.CONSTRAINT_EXTERNAL_REFS_BIND,
        Capability.CONSTRAINT_EXTERNAL_REFS_UNBIND,
        # WP-CSIG: a review changes a signal's state and may link evidence.
        Capability.CONSTRAINT_SIGNALS_REVIEW,
        # WP-SUS-2: a review changes a standup signal's state.
        Capability.STANDUP_SIGNALS_REVIEW,
        # WP-MTG-04. The three Meeting writes change product-owned state; the
        # three Meeting reads are deliberately absent, which keeps their
        # generated MCP tools annotated `read_only_hint`.
        Capability.MEETINGS_CREATE,
        Capability.MEETINGS_UPDATE,
        Capability.MEETINGS_SERIES_UPDATE,
        # WP2-W3: a bind or unbind versions an existing Meeting.
        Capability.MEETINGS_PROVIDER_BIND,
        # WP3b-S4: a reconcile bind versions an existing Meeting, and its marks
        # and latch are product-owned rows. The review read stays out, which
        # keeps its generated MCP tool annotated `read_only_hint`.
        Capability.MEETINGS_PROVIDER_RECONCILE,
        # KLP-WP-03. The explicit Knowledge Assertion create persists a
        # submission ledger row and, when admitted, an assertion, its mutation
        # receipt and evidence links. The five Knowledge reads stay out, which
        # keeps their generated MCP tools annotated `read_only_hint`.
        Capability.KNOWLEDGE_ASSERTIONS_CREATE,
        # KLP-WP-04 (KLP-AC-103). Both discovery writes persist ledger rows and
        # are deliberately NOT additive: a submit may supersede a current fact,
        # enrich an existing one's evidence or raise a classification, and a
        # checkpoint advance redacts every earlier request envelope of its scope.
        # So both are destructive, and the matrix says the same.
        Capability.KNOWLEDGE_ASSERTIONS_SUBMIT,
        Capability.KNOWLEDGE_DISCOVERY_CHECKPOINT,
        # Record lineage S1: the four Issue writes each append an immutable
        # revision or membership event; the two reads stay out.
        Capability.ISSUES_CREATE,
        Capability.ISSUES_UPDATE,
        Capability.ISSUES_PROJECT_LINKS_ADD,
        Capability.ISSUES_PROJECT_LINKS_END,
        # Record lineage S1: the five link writes each append an immutable
        # root, revision or evidence row; `records.lineage` and the two note
        # reads stay out.
        Capability.ISSUES_MEMBERSHIPS_ADD,
        Capability.ISSUES_MEMBERSHIPS_END,
        Capability.RECORDS_ASSOCIATIONS_ASSERT,
        Capability.RECORDS_ASSOCIATIONS_CORRECT,
        Capability.RECORDS_ASSOCIATIONS_END,
        # Record lineage S2: the six writes; `issues.closure_readiness` and
        # `issues.handoffs.list` stay out.
        Capability.ISSUES_CLOSE,
        Capability.ISSUES_REOPEN,
        Capability.ISSUES_MEMBERSHIPS_CORRECT,
        Capability.ISSUES_HANDOFFS_RECORD,
        Capability.ISSUES_WORK_CREATE_TASK,
        Capability.ISSUES_WORK_CREATE_COMMITMENT,
        # Record lineage S3: the four writes; the four reads stay out.
        Capability.RECORDS_ASSOCIATIONS_CONTEST,
        Capability.RECORDS_ASSOCIATIONS_REINSTATE,
        Capability.ISSUES_HANDOFFS_CORRECT,
        Capability.RECORDS_BACKFILL_PLAN,
        # Record lineage S3.1: the 3 confirms each append a revision or event that
        # changes a fact's acceptance; `records.lineage.related` stays out.
        Capability.RECORDS_ASSOCIATIONS_CONFIRM,
        Capability.ISSUES_MEMBERSHIPS_CONFIRM,
        Capability.ISSUES_PROJECT_LINKS_CONFIRM,
        # CPM Workbench S5b-2: the import inserts a publication and queues its job.
        Capability.SCHEDULE_PUBLICATIONS_IMPORT,
        # Schedule Scenarios S6-3 (S6-3-D05): the 10 plane writes; the 16 reads
        # stay out.
        Capability.SCHEDULE_SCENARIOS_CREATE,
        Capability.SCHEDULE_SCENARIO_VERSIONS_CREATE,
        Capability.SCHEDULE_CPM_RUNS_CREATE,
        Capability.SCHEDULE_SCENARIO_OUTPUTS_RECORD,
        Capability.SCHEDULE_BASELINES_PROPOSE,
        Capability.SCHEDULE_BASELINES_WITHDRAW,
        Capability.SCHEDULE_BASELINES_APPROVE,
        Capability.SCHEDULE_BASELINES_REJECT,
        Capability.SCHEDULE_BASELINES_REVOKE,
        Capability.SCHEDULE_BASELINES_SET_GOVERNING,
        # Files workspace (contract section 1.1): the 10 `file_workspace_authoring`
        # names; the 7 reads (`files.download.begin` included) stay out.
        Capability.FILES_MKDIR,
        Capability.FILES_COPY,
        Capability.FILES_UPLOAD_BEGIN,
        Capability.FILES_UPLOAD_ABORT,
        Capability.FILES_RENAME,
        Capability.FILES_MOVE,
        Capability.FILES_TRASH,
        Capability.FILES_RESTORE,
        Capability.FILES_UPLOAD_FINALIZE,
        Capability.FILES_WRITE_TEXT,
        # BWFP WP6: all but the two reads, `status` and `monitor`.
        Capability.FILES_PUBLICATION_BEGIN,
        Capability.FILES_PUBLICATION_STAGE,
        Capability.FILES_PUBLICATION_FINALIZE,
        Capability.FILES_PUBLICATION_CANCEL,
        # P6 XER import S7-4a (contract section 10.1): the import inserts a
        # publication and queues its job; the selection appends one event.
        Capability.SCHEDULE_PUBLICATIONS_IMPORT_P6,
        Capability.SCHEDULE_P6_FIELDS_SET_CAPTURED,
        # WP-MS3 (D0 section 6): a set or a clear appends one immutable event to
        # the target's override chain (or nothing: `unchanged`, `not_set`) and
        # rewrites only the derived status projection; no evidence changes.
        Capability.COMMUNICATIONS_STATUS_SET_OVERRIDE,
        Capability.COMMUNICATIONS_STATUS_CLEAR_OVERRIDE,
    }
)

# Writes that only add a new durable record and do not replace, transition,
# supersede, archive, restore, promote, or otherwise change an existing state.
_ADDITIVE_WRITE_CAPABILITIES: Final[frozenset[Capability]] = frozenset(
    {
        Capability.SOURCES_ENROLL,
        Capability.CAPTURE_CREATE,
        Capability.CONTINUITY_PROJECTS_CREATE,
        Capability.CONTINUITY_SITUATIONS_CREATE,
        Capability.CONTINUITY_TASKS_CREATE,
        Capability.DOCUMENTS_CREATE,
        Capability.TASKS_CREATE,
        Capability.TASKS_BULK_PREVIEW,
        Capability.TASKS_COMMENTS_CREATE,
        Capability.COMMITMENTS_CREATE,
        Capability.GOODNOTES_PROPOSE,
        Capability.GOODNOTES_CORRECT,
        Capability.GSQS_START,
        Capability.REPORTS_BEGIN_CYCLE,
        Capability.REPORTS_RECORD_RUN_STATE,
        # Insert-only: a registered type is never rewritten or removed.
        Capability.REPORTS_TYPES_CREATE,
        # Insert-only: a publish mints a new report root, version 1 and its
        # receipt, and reaches no existing report; a replay writes nothing.
        Capability.REPORTS_PUBLISH,
        # WP06: an upload session creates no report and destroys nothing.
        # `begin` inserts a session, `append` a ledger row and a staged chunk,
        # `finalize` seals the upload with a token digest, and `abort` ends only
        # an uncommitted upload; no report, version or content object is reached.
        Capability.REPORTS_TRANSFER_BEGIN,
        Capability.REPORTS_TRANSFER_APPEND,
        Capability.REPORTS_TRANSFER_FINALIZE,
        Capability.REPORTS_TRANSFER_ABORT,
        Capability.RELATIONSHIP_MEMORY_CREATE,
        Capability.ENTITIES_CREATE,
        Capability.ENTITIES_IDENTIFIERS_BIND,
        Capability.ENTITIES_ALIASES_ADD,
        Capability.ENTITIES_ASSIGNMENTS_CREATE,
        Capability.ENTITIES_RELATIONSHIPS_CREATE,
        Capability.ENTITIES_OBSERVE,
        # Three of Phase B's four add and never change. The two producer paths
        # only insert: an open-equivalent repeat of `entities.proposals.create`
        # returns the proposal that is already open and writes nothing, and
        # `relationship_memory.propose` cannot reach an existing record at all.
        Capability.ENTITIES_PROPOSALS_CREATE,
        Capability.RELATIONSHIP_MEMORY_PROPOSE,
        # `entities.merge.preview` creates a control row and mutates no
        # canonical record — proved rather than asserted by the preview refusal
        # tests, which assert `entities`, `entity_aliases` and their neighbours
        # are untouched after one.
        Capability.ENTITIES_MERGE_PREVIEW,
        Capability.ENTITIES_SPLIT_PREVIEW,
        # PREPLOOP WP3: a plan read or refine inserts a plan version (and its
        # first plan row) and reaches nothing that existed; `prep.run.submit`
        # moves the Meeting's prep head, so it stays out.
        Capability.PREP_PLAN_READ,
        Capability.PREP_PLAN_REFINE,
        # PREPLOOP WP4: a ruling inserts one row and reaches nothing that existed;
        # a lease expires stale leases and a submit ends its lease, so both stay out.
        Capability.PREP_REVIEW_RULE,
        # PREPLOOP WP5: a gap report inserts one row and reaches nothing that
        # existed; a veto ends an existing lesson, so it stays out.
        Capability.PREP_GAPS_REPORT,
        # `entities.merge` is deliberately absent: it redirects entities,
        # reparents and coalesces children, supersedes self-edges and invalidates
        # dependent proposals. It is the destructive half of this plane.
        #
        # `RI-ENT-WP-11`: exactly the `add`/`create` third of the fifteen. Each
        # of those inserts one new row in its family and reaches no existing one
        # -- no predecessor is marked, no version is advanced, no state moves.
        #
        # **The `supersede`/`revise`/`retire`/`end` names are deliberately
        # absent, and that is what `is_destructive_capability` reads.** A
        # correction is *two* writes: it mints the successor and marks the
        # predecessor SUPERSEDED, so it changes a record that already existed.
        # A retirement moves a live row to RETIRED and releases whatever
        # preferred or open-ended slot it held. Calling either additive would
        # publish a `readOnlyHint`-adjacent annotation that contradicts the
        # transaction, which is the same reading that keeps `entities.merge` out.
        Capability.ENTITIES_NAMES_ADD,
        Capability.ENTITIES_ADDRESSES_ADD,
        Capability.ENTITIES_COMMUNICATION_ADD,
        Capability.ENTITIES_PARTICIPATIONS_CREATE,
        # WP-CEREF: a bind inserts one pairing and refuses, rather than replaces, an
        # occupied row key or Constraint. `unbind` retires one that existed, so it
        # is destructive and stays out.
        Capability.CONSTRAINT_EXTERNAL_REFS_BIND,
        Capability.ENTITIES_AFFILIATIONS_CREATE,
        # `PC-CM-IMP-WP07`: `constraints.create` and `constraint_categories.create`,
        # and no other authoring capability. A Draft is minted and reaches
        # nothing -- no code is issued, no allocator sequence is consumed, no
        # predecessor is marked -- and a new Category is inserted into the
        # Project's scheme without moving one that was already
        # there.
        #
        # **The other ten are deliberately absent, by the same reading the
        # `supersede`/`revise`/`retire`/`end` paragraph above states.** Publish
        # transitions a Draft *and* consumes the Category's allocator sequence;
        # update, transition, close, void and reopen each change a record that
        # already existed; `constraints.close_follow_up` is exactly the "two
        # writes" case -- it closes the predecessor and mints the successor with
        # its own code and a `FOLLOW_UP_OF` edge, in one transaction;
        # `constraint_categories.update` revises a live row;
        # `constraint_categories.deactivate` is the retirement case, moving an
        # ACTIVE Category out of the set new records may be filed under; and
        # `constraint_categories.reorder` rewrites the display order of every
        # Category in the Project. Calling any of them additive would publish a
        # `destructive_hint=False` annotation that contradicts the transaction.
        Capability.CONSTRAINTS_CREATE,
        Capability.CONSTRAINT_CATEGORIES_CREATE,
        # WP-MTG-04: `meetings.create` only. It inserts a Meeting (and, for a new
        # series, the series) with its first receipt and reaches no existing
        # row; an existing series is read without a lock or a version change.
        # `meetings.update` and `meetings.series.update` are deliberately
        # absent: each rewrites a row that already existed.
        Capability.MEETINGS_CREATE,
        # KLP-WP-03 (KLP-AC-103, KLP-AC-148). Additive because its duplicate
        # outcome writes nothing: an exact live duplicate returns
        # `duplicate_existing` with the existing assertion and writes only its own
        # completed submission row -- no evidence, link, version, classification
        # mutation or Record Event. It never enriches, supersedes or transitions
        # an existing assertion.
        Capability.KNOWLEDGE_ASSERTIONS_CREATE,
        # Record lineage S1 (contract section 7): `issues.create` inserts a new
        # Issue and its first revision; `issues.project_links.add` inserts a
        # Project link or appends a `reinstate` event, and never rewrites a row.
        # `issues.update` and `issues.project_links.end` change existing state.
        Capability.ISSUES_CREATE,
        Capability.ISSUES_PROJECT_LINKS_ADD,
        # `issues.memberships.add` and `records.associations.assert` insert a
        # new link root (or answer an existing one, `created: false`, writing
        # only their own request row); `.end` and `.correct` change a link.
        Capability.ISSUES_MEMBERSHIPS_ADD,
        Capability.RECORDS_ASSOCIATIONS_ASSERT,
        # Record lineage S2: a handoff appends one immutable event; a composite
        # inserts a native record, its membership and its links. Close, reopen
        # and the membership correction change existing state.
        Capability.ISSUES_HANDOFFS_RECORD,
        Capability.ISSUES_WORK_CREATE_TASK,
        Capability.ISSUES_WORK_CREATE_COMMITMENT,
        # Record lineage S3: a backfill plan appends ledger rows only. Contest,
        # reinstate and the handoff correction change what a link or handoff means.
        Capability.RECORDS_BACKFILL_PLAN,
        # CPM Workbench S5b-2: the import inserts a publication (and at most a
        # new Series) and one job; it never rewrites an existing publication.
        Capability.SCHEDULE_PUBLICATIONS_IMPORT,
        # Schedule Scenarios S6-3 (S6-3-D05): create, append, CPM run, output and
        # propose only insert immutable rows. Withdraw and the 4 operator writes
        # decide a proposal's or Baseline's lifecycle or the governing designation.
        Capability.SCHEDULE_SCENARIOS_CREATE,
        Capability.SCHEDULE_SCENARIO_VERSIONS_CREATE,
        Capability.SCHEDULE_CPM_RUNS_CREATE,
        Capability.SCHEDULE_SCENARIO_OUTPUTS_RECORD,
        Capability.SCHEDULE_BASELINES_PROPOSE,
        # Files workspace (contract section 1.1): mkdir and copy never overwrite,
        # upload.begin and upload.abort only open or close a ticket. The other 6
        # writes rename, trash, restore or replace content and carry the
        # destructive hint; `files.write_text` too, even when it creates.
        Capability.FILES_MKDIR,
        Capability.FILES_COPY,
        Capability.FILES_UPLOAD_BEGIN,
        Capability.FILES_UPLOAD_ABORT,
        # BWFP WP6: begin and stage change no workspace file and a cancel only
        # stops what is undecided. The seal can replace files: destructive.
        Capability.FILES_PUBLICATION_BEGIN,
        Capability.FILES_PUBLICATION_STAGE,
        Capability.FILES_PUBLICATION_CANCEL,
        # P6 XER import S7-4a (contract section 10.1): the import inserts a
        # publication (and at most a Series and a snapshot) and one job and
        # never rewrites one; the selection appends one immutable event to the
        # Series' chain and changes nothing already captured.
        Capability.SCHEDULE_PUBLICATIONS_IMPORT_P6,
        Capability.SCHEDULE_P6_FIELDS_SET_CAPTURED,
        # WP-MS3 (D0 section 6): a set or a clear appends one immutable event to
        # the target's override chain (or nothing: `unchanged`, `not_set`) and
        # rewrites only the derived status projection; no evidence changes.
        Capability.COMMUNICATIONS_STATUS_SET_OVERRIDE,
        Capability.COMMUNICATIONS_STATUS_CLEAR_OVERRIDE,
    }
)


def is_operator_only(capability: AuthorizedCapability) -> bool:
    """Return whether `capability` requires an authenticated operator."""
    return capability in _OPERATOR_ONLY


def is_write_capability(capability: Capability) -> bool:
    """Return whether a public capability can change product-owned state."""
    return capability in _WRITE_CAPABILITIES


def is_destructive_capability(capability: Capability) -> bool:
    """Return whether a public write can make a non-additive state change."""
    return capability in _WRITE_CAPABILITIES - _ADDITIVE_WRITE_CAPABILITIES


def permitted_purposes(capability: AuthorizedCapability) -> frozenset[Purpose]:
    """Return the purposes that may invoke `capability`.

    An unmapped capability yields the empty set, so policy denies it.
    """
    return _PERMITTED_PURPOSES.get(capability, frozenset())


def granted_purposes(
    capability: Capability,
    grants: frozenset[tuple[Capability, Purpose | None]] | None,
) -> frozenset[Purpose]:
    """The permitted purposes of `capability` that a remote grant set admits.

    The one purpose-aware grant rule, shared by the remote boundary
    (`adapters.remote_request.resolve_remote_purpose`) and the Record Event
    feed's visible-family derivation (WP-RE-06, P2c section 3.2): `None` (no
    grant ceiling attached) or a capability-wide grant `(capability, None)`
    admits every permitted purpose; otherwise only the `(capability, purpose)`
    pairs whose purpose is permitted count. A grant for a purpose the capability
    does not permit admits nothing.
    """
    permitted = permitted_purposes(capability)
    if grants is None or (capability, None) in grants:
        return permitted
    return frozenset(purpose for purpose in permitted if (capability, purpose) in grants)
