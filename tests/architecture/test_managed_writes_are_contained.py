"""Every filesystem write in this repository is one module's, or is registered.

WP-27 adds the first plane in this product that writes bytes to a filesystem.
The guarantee that matters is not "the managed store is careful" — it is that
**the managed store is the only thing that writes at all**, so a future package
asked to "save this file somewhere" cannot quietly acquire a second write path
that no containment check covers.

That guarantee is measured here rather than asserted, and the measurement is a
registry in the shape `test_user_owned_tables_are_partitioned.py` and
`test_principal_partition_is_reached_through_the_guard.py` already use: every
write call site in the tree is either the managed byte store's or is named below
with the reason it is not. Exact set equality in both directions, so a new writer
reddens and a registered writer that disappears reddens too.

**Four things this campaign's last four packages got wrong, and what is done
about each here.**

* *WP-17 exempted directories until the guard was hollow.* There is no directory
  exemption below. Every Python file under `src/`, `apps/`, `scripts/`, `ops/`
  and `migrations/` is walked, and the registry names **call sites**, not
  directories.
* *WP-18's leading block comment hid whole lines from a text guard.* The Python
  detector is `ast`-based, so a comment, a string, a line continuation, or an
  unusual spelling changes nothing about what it sees. The `.sql` detector is
  necessarily textual — SQL is not parsed here — so it is written to survive
  comments: it strips `--` and `/* */` before matching, and
  `test_the_sql_detector_sees_through_a_comment` plants exactly the WP-18 shape.
* *WP-23's guard could not see `.sql` files or migrations at all.* Both are in
  the universe here, and the universe is asserted non-empty and asserted to
  contain the 24,000-line target-schema corpus and the migration that installs
  the managed plane. A guard that walked nothing would fail before it reported
  zero.
* *A guard you author is not a guard you are subject to.* Every rule below has a
  planted control run through the **same** function that reads the real tree, so
  narrowing a rule breaks its control in the same commit.

**What this does not close, stated because an overclaimed control is the defect
this campaign keeps finding.** It reads static call sites. A write performed
through `getattr(os, "renam" + "e")`, through a C extension, or by a subprocess
this repository launches is outside it. Nothing in the tree does any of those,
which is a fact about today rather than a property of the detector.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Final

ROOT: Final = Path(__file__).resolve().parents[2]

#: Every tree a shipped or operational Python file can live in. `migrations/` and
#: `ops/` are here because WP-23 found 24,419 lines of `.sql` that no guard had
#: ever opened, and a filesystem write executed from a migration is a write.
PYTHON_ROOTS: Final = ("src", "apps", "scripts", "ops", "migrations")

#: The trees whose `.sql` is read. Same reasoning.
SQL_ROOTS: Final = ("migrations", "ops", "scripts", "src")

SKIPPED_DIRECTORIES: Final = frozenset(
    {"__pycache__", ".ruff_cache", ".mypy_cache", "node_modules"}
)

#: The one module allowed to write managed-document bytes to a filesystem.
MANAGED_STORE: Final = "src/my_pa/infrastructure/managed_document_stores/filesystem/store.py"

#: Reports Modernization WP05 C2: the report content store, the second contained
#: store. Not a registered writer: it holds user content, so it is held to the
#: managed store's discipline -- no path parameter, a resolved root clear of
#: every source root and the managed document root, directory-anchored
#: `O_NOFOLLOW` syscalls, exclusive create -- proved in
#: `tests/unit/test_report_content_filesystem_store.py`, and its root setting
#: reaches only the composition root (`test_the_report_content_root_setting_...`).
REPORT_CONTENT_STORE: Final = "src/my_pa/infrastructure/report_content_stores/filesystem.py"

#: Reports Modernization WP06 T13: the transfer staging, the third contained
#: store, under the report content root's constant `transfer` directory. Held
#: to the same discipline (no path parameter, only `grxfr_` ids, the content
#: store's root refusals, anchored `O_NOFOLLOW` syscalls, exclusive create);
#: its one removal, `discard`, is confined to pattern-named single-link chunk
#: files of one session -- proved in `tests/unit/test_report_transfer_staging.py`.
REPORT_TRANSFER_STAGING: Final = "src/my_pa/infrastructure/report_content_stores/staging.py"

#: Every module allowed to write user-owned bytes, each behind its own containment.
#: Files workspace WP3 (ADR-019): the file workspace store, the fourth contained
#: store. Unlike its peers it takes caller paths: each is re-validated against
#: files-workspace contract section 3 before any I/O, then reached by an
#: O_DIRECTORY|O_NOFOLLOW dirfd walk from a pinned root clear of the
#: source/managed/report roots it is given, with fstat-checked
#: O_NOFOLLOW|O_NONBLOCK leaf opens, an in-root 0700 `.my-pa` control dir, and
#: refusal of multiply-linked regular files on read. Creates publish by
#: no-overwrite link; directory move/restore/copy, the link-unsupported fallback
#: and replace (rename over the target after a preimage link) are documented
#: check-then-rename windows (contract section 5, trim T10). Proved in
#: tests/unit/test_file_workspace_store.py and
#: tests/security/test_file_workspace_containment.py. WP5 must add
#: `test_the_files_workspace_root_setting_is_its_own_and_reaches_only_the_store`
#: asserting source_roots=/managed_roots=/report_roots= at the composition root.
FILE_WORKSPACE_STORE: Final = "src/my_pa/infrastructure/file_workspace/store.py"
CONTAINED_STORES: Final = frozenset(
    {MANAGED_STORE, REPORT_CONTENT_STORE, REPORT_TRANSFER_STAGING, FILE_WORKSPACE_STORE}
)

#: Modules other than the managed byte store that call a filesystem-write API,
#: with what each writes and why it is not the managed plane.
#:
#: **Not an exemption list.** Each entry identifies the bounded artifact and
#: destination of one reviewed write path and explains why it cannot reach a
#: managed or source root. A module added here is a decision someone has to
#: write down.
REGISTERED_WRITERS: Final[dict[str, str]] = {
    "scripts/sdcc_publish.py": (
        "Issue #365 client-only publisher: after specification, HTTPS/token and "
        "repository identity preflight, writes three Git snapshot files under "
        "an admitted output root (_git/changes.patch, _git/changed-paths.txt, "
        "_git/IDENTITY.json). Uses descriptor-relative O_NOFOLLOW and O_EXCL, "
        "dev/inode checks, and real worktree/Git-dir and caller-supplied protected "
        "root overlap refusal. The operator/client must separately qualify any "
        "source roots unknown to the script. Oversized metadata stages in a "
        "process-owned TemporaryDirectory outside the output tree for ticketed "
        "MY-PA transfer; this script is not a product server writer."
    ),
    "src/my_pa/application/file_workspace_approval.py": (
        "ADR-019 Amendment 2 (files-workspace contract section 18.5): the operator's "
        "apply of an approved pending change. The detector matches its calls of the "
        "`FileWorkspaceStore` port's own `mkdir`, `copy` and `move` methods on the apply "
        "store; this module opens, writes and renames nothing itself. Every byte and "
        "rename is the contained store's (FILE_WORKSPACE_STORE), built by the one "
        "composition-root constructor with every overlap root, and never a managed or "
        "source root."
    ),
    "src/my_pa/application/file_publication.py": (
        "BWFP WP4 and WP5: `directory_outcome` holds no root and opens no path. The "
        "matched call is the `FileWorkspaceStore` port's own `mkdir`, on the store its "
        "caller passes: the direct workspace a sealed publication named, or the "
        "operator's apply store for an approved directory. That store enforces "
        "containment, and the ledger settles each directory. Nothing composes either "
        "caller with a publication ledger yet."
    ),
    "src/my_pa/infrastructure/file_workspace/pending.py": (
        "ADR-019 Amendment 2 (files-workspace contract section 18.2-18.3): pending "
        "change records (small JSON, 0600) and the append-only decision journal of "
        "an `approval` workspace, written only under `<state>/.my-pa/` of its "
        "configured state directory, walked from the state root's descriptor with "
        "O_NOFOLLOW. The state directory is composed through `files_workspace_store` "
        "(so it overlaps no source, managed, report or workspace root) and no "
        "`files.*` argument addresses it; it never writes a workspace, managed or "
        "source root."
    ),
    "src/my_pa/application/file_workspace.py": (
        "Files workspace WP5: the detector matches the handlers' calls of the "
        "`FileWorkspaceStore` port's own `mkdir`, `copy`, `move` and `write_text` "
        "methods. This module opens, writes and renames nothing itself; every byte "
        "and rename is the contained store's (FILE_WORKSPACE_STORE), behind its "
        "root, overlap and dirfd containment, and never a managed or source root."
    ),
    "src/my_pa/infrastructure/goodnotes/local.py": (
        "BoundedLocalOCRTranscriber._run_bounded calls os.write only on stdin.fileno() "
        "from its own Popen(stdin=PIPE), streaming bounded admitted input to the isolated "
        "OCR child; the descriptor names no filesystem path and this call mutates neither "
        "source files nor managed documents."
    ),
    "src/my_pa/infrastructure/jobs/schedule_parser_process.py": (
        "CPM Workbench S5b-2 `_pump` calls os.write only on stdin.fileno() of its own "
        "Popen(stdin=PIPE), streaming the admitted schedule PDF bytes to the contained "
        "parser child; the descriptor names no filesystem path and this call mutates "
        "neither source files nor managed documents."
    ),
    "ops/nas/remote/render-cloudflared-config.py": (
        "writes a non-secret tunnel configuration to an explicit operator output path and "
        "refuses overwrite; it is deployment configuration, not user or managed content."
    ),
    "ops/nas/render-frontend-cloudflared-config.py": (
        "writes a non-secret frontend tunnel configuration to an explicit operator output "
        "path and refuses overwrite; it is deployment configuration, not user or managed content."
    ),
    "src/my_pa/infrastructure/apple_transport_agent.py": (
        "writes only NAS-issued grant metadata and its content digest receipt into an "
        "absolute, existing, owner-only Mac journal; the constructor rejects symlinks "
        "and group/other access, and the journal contains no Apple payload bytes."
    ),
    "src/my_pa/infrastructure/apple_source_host.py": (
        "writes bounded configuration, grant, and checkpoint JSON only inside a "
        "fresh process-private temporary directory for one Apple host invocation; "
        "the directory is not caller-selected and cannot be a managed or source root."
    ),
    "src/my_pa/infrastructure/migration/sql_files.py": (
        "writes the rendered target-schema DDL to a path the caller supplies. A "
        "review artifact for `scripts/migration/generate_target_schema.py`; it "
        "holds no user content, reads no managed root, and is never reached from "
        "a request path."
    ),
    "scripts/migration/generate_target_schema.py": (
        "the operator script that renders that DDL, writing under an explicit `--output` directory."
    ),
    "scripts/my_pa_files.py": (
        "Files workspace WP6b: the operator's stdlib reference client for the byte "
        "routes. It writes only the explicit download OUT the operator names (via "
        "`OUT.part`, an `OUT.part.etag` resume marker and an atomic rename), refusing "
        "an existing OUT without --overwrite; it runs on a client machine, never "
        "inside the product, and opens no managed, source or workspace root."
    ),
    "scripts/migration/build_disposition_registry.py": (
        "writes the migration disposition registry to an explicit output path."
    ),
    "scripts/migration/profile_source.py": (
        "writes a source profile to an explicit output path. Migration tooling, "
        "run by an operator against a legacy corpus."
    ),
    "scripts/migration/reconcile.py": (
        "writes a reconciliation report to an explicit output path."
    ),
    "apps/cli/tbr_import.py": (
        "writes the TBR import report (tbr-import.json, TBR-IMPORT.md) to an "
        "explicit --output directory. Migration tooling run by an operator; the "
        "report holds counts, identifiers, codes and issue codes only, never "
        "workbook content, and it reads no managed root."
    ),
    "src/my_pa/bootstrap/meeting_transcript_backfill.py": (
        "PREPLOOP WP1 operator transcript backfill: writes only its JSON report to the "
        "explicit --report path, opened exclusive-create (mode `x`, never an overwrite) "
        "in a directory checked to exist and be writable before anything is read. The "
        "report holds folder names, statuses, Meeting identifiers, digests and codes, "
        "never transcript text; the command writes no workspace, managed or source "
        "bytes itself -- the attach is the capability's, through the contained store."
    ),
    "src/my_pa/application/meeting_notebook_delivery.py": (
        "WP-RMNB: writes the notebook's NAS copy only through the files workspace store "
        "(mkdir, begin/append/publish upload) under its containment, and records the "
        "preimage version; no direct filesystem write."
    ),
    "src/my_pa/application/report_notebook_delivery.py": (
        "SCI-EB: writes the day's notebook PDF, attempt records and `DELIVERY.json` only "
        "through the files workspace store (mkdir, begin/append/publish upload, create-only) "
        "under its containment and the workspace lock; no direct filesystem write."
    ),
    "src/my_pa/application/project_document_content_writer.py": (
        "WP-PDI-12: writes PDI-PUB CONTENT objects, deltas, envelopes and the "
        "`CONTENT/manifest.json` pointer only through the files workspace store (mkdir, "
        "begin/append/publish upload; objects create-only, the pointer a compare-and-swap "
        "with a recorded preimage) of a configured `direct` workspace, under its "
        "containment and the workspace lock; no direct filesystem write."
    ),
    "src/my_pa/application/meeting_notebook_reads.py": (
        "WP-RMNT-1: writes the notebook read's page PNGs, annotations PDF and transcription "
        "exports only through the files workspace store (mkdir, begin/append/publish "
        "upload, create-only) under its containment; no direct filesystem write."
    ),
    "src/my_pa/infrastructure/document_extraction/scratch.py": (
        "WP-PDI-10 extraction scratch: copies one file's verified bytes (0600, O_EXCL, "
        "O_NOFOLLOW, size-capped) into its own private 0700 directory, hands the copy "
        "to an extractor and deletes it; it also purges copies a crash left behind. No "
        "workspace, managed or source bytes: the workspace is read only."
    ),
    "src/my_pa/infrastructure/document_extraction/heartbeat.py": (
        "WP-PDI-20d B extraction child journal: before each recognition writes the "
        "page's OCR progress (JSON) to a staging file in the child's private "
        "extraction scratch directory (0600, O_NOFOLLOW), renames it into place and "
        "deletes it when the recognition returns; beats on the parent's pipe. No "
        "workspace, managed or source bytes."
    ),
    "src/my_pa/infrastructure/document_extraction/walk.py": (
        "WP-PDI-25 container walk, in the extraction child: writes one member's bytes at a "
        "time to a work file the private extraction scratch names (deleted after it is "
        "read), and appends each settled step (JSON) to the child's journal in the same "
        "private directory (0600, O_NOFOLLOW). No workspace, managed or source bytes."
    ),
    "src/my_pa/infrastructure/document_extraction/convert_client.py": (
        "WP-PDI-25 conversion client, in the extraction child: writes the converted copy the "
        "conversion service sends back (size-bounded) into a private work file the extraction "
        "scratch made (0600, O_EXCL) and deletes. No workspace, managed or source bytes: the "
        "source file is only read."
    ),
    "src/my_pa/infrastructure/document_extraction/convert_server.py": (
        "WP-PDI-25 conversion service, in a container of its own with no document mount: "
        "writes one job's document, received over its UNIX socket, into a new private "
        "directory (0700, random name; file 0600, O_EXCL, O_NOFOLLOW) on its tmpfs work area "
        "and removes the directory when the job ends. No workspace, managed or source bytes."
    ),
    "src/my_pa/infrastructure/document_extraction/launch.py": (
        "WP-PDI-25 converter launcher, in the conversion service's container: writes this "
        "process's own /proc/self/oom_score_adj. No other file is opened."
    ),
    "src/my_pa/infrastructure/document_extraction/raster.py": (
        "WP-PDI-20 page raster OCR: writes one rendered page image, or one tile of a "
        "page over the OCR pixel limit (a grayscale PGM), to a scratch work file the "
        "private extraction scratch names (opened O_NOFOLLOW), and deletes it after the "
        "engine has read it. No workspace, managed or source bytes."
    ),
    "src/my_pa/infrastructure/document_extraction/child.py": (
        "WP-PDI-10 per-document extraction child: writes its result (JSON, bounded by "
        "the document limits) into the private result file the parent created in the "
        "extraction scratch (0600, O_EXCL; opened O_NOFOLLOW). No workspace, managed or "
        "source bytes."
    ),
    "src/my_pa/infrastructure/document_extraction/engines.py": (
        "WP-PDI-25 converters, in the conversion service's container: writes the job's "
        "LibreOffice profile into the job's private directory (0700) on the tmpfs work area, "
        "which the service removes when the job ends. No workspace, managed or source bytes."
    ),
    "src/my_pa/infrastructure/document_extraction/tesseract.py": (
        "WP-PDI-10 OCR adapter: the engine's TSV goes to a new private file beside the "
        "page image in the extraction scratch (0600, O_EXCL, O_NOFOLLOW), size-checked "
        "before it is read and deleted after. No workspace, managed or source bytes."
    ),
    "src/my_pa/application/meeting_notebook_editions.py": (
        "MPI-DDEP D3 R02B: the matched call is the `FileWorkspaceStore` port's own `mkdir` in "
        "`WorkspaceCopies`, on the store its caller passes. This module opens, writes and "
        "renames nothing itself; that store enforces containment."
    ),
    "src/my_pa/infrastructure/meeting_notebooks/edition_rmapi.py": (
        "MPI-DDEP D3 edition adapter: writes the archive to upload and the one it reads back "
        "inside a private TemporaryDirectory (0600), and one small record per upload attempt in "
        "its own lasting folder (0700, owner and store id proven at each use, O_NOFOLLOW, "
        "O_EXCL, relative to the open folder). No workspace, managed or source bytes."
    ),
    "src/my_pa/infrastructure/meeting_notebooks/rmapi.py": (
        "WP-RMNB rmapi adapter: writes the PDF to upload (0600) and lets rmapi download "
        "a notebook to check it for ink or to read it (WP-RMNT-1 `get` and `geta`), all "
        "inside a private TemporaryDirectory that is removed after the call; plus its own "
        "cache directory. No workspace, managed "
        "or source bytes."
    ),
    "ops/nas/write-candidate-manifest.py": (
        "writes only a non-deployable image manifest into the operator-selected "
        "candidate artifact directory; it never reads or writes personal or managed bytes."
    ),
    "ops/nas/write-image-metadata.py": (
        "writes only Docker image identity metadata into the operator-selected "
        "candidate artifact directory; it never reads or writes personal or managed bytes."
    ),
    "ops/nas/write-operator-candidate.py": (
        "writes only non-admitted operator-image identity evidence into the explicit "
        "candidate artifact directory; it never reads or writes personal or managed bytes."
    ),
    "ops/nas/admit-operator-runtime.py": (
        "writes only a new root-controlled operator-runtime admission to an explicit "
        "operator path; it contains tool, image, repository, and engine identities only."
    ),
    "ops/nas/generate-postgres-resources.py": (
        "writes only engine-bound PostgreSQL admission evidence to an explicit, new "
        "owner-only operator path; it never reads or writes personal or managed bytes."
    ),
    "ops/nas/generate-runtime-admission.py": (
        "writes only engine-bound runtime identity evidence to an explicit, new "
        "owner-only operator path; it never reads or writes personal or managed bytes."
    ),
    "ops/nas/generate-postgres-bootstrap-admission.py": (
        "writes only engine-bound PostgreSQL bootstrap identity evidence to an explicit, new "
        "root-controlled operator path; it contains no database password or personal bytes."
    ),
    "ops/nas/write-postgres-backup-runtime-attestation.py": (
        "publishes only a new immutable, root-owned mode-0400 PostgreSQL backup/runtime "
        "identity attestation under the fixed /var/lib/my-pa/postgres-backup-attestations "
        "mode-0700 evidence directory, after no-follow root-owned ancestor checks; "
        "it never writes backup, source, managed-document, or credential bytes."
    ),
    "ops/nas/run_synthetic_acceptance.py": (
        "writes only synthetic pytest receipt digests into an explicit fresh evidence "
        "directory; it neither reads nor records personal or managed-document bytes."
    ),
    "ops/nas/nas10_acceptance_gate.py": (
        "writes only an unsigned acceptance candidate to an explicit new output path; "
        "the artifact contains repository/runtime digests and no personal or managed bytes."
    ),
    "src/my_pa/application/goodnotes_gsqs_live_b0.py": (
        "writes only public GSQS B0 control JSON (identities, digests, measurement "
        "records without gold) into an explicit caller-supplied evidence directory; "
        "it never writes private transcriptions or managed-document bytes."
    ),
    "src/my_pa/application/goodnotes_gsqs_b0_disclosure_journal.py": (
        "writes only append-only disclosure journal JSONL into an explicit "
        "caller-supplied evidence directory; it never writes private transcriptions, "
        "image bytes, gold, or managed-document bytes."
    ),
    "src/my_pa/application/goodnotes_gsqs_remote_eval_storage.py": (
        "writes only GSQS remote-eval session spool JSON (session, manifest, state, "
        "captures, receipts) under an explicit caller-supplied state root; it never "
        "writes private gold, source paths, or managed-document bytes."
    ),
    "src/my_pa/application/goodnotes_gsqs_remote_eval_staging.py": (
        "copies authorized synthetic PNG rasters into an isolated session spool under "
        "an explicit caller-supplied state root; it rejects symlinks and traversal and "
        "never writes private gold or managed-document bytes."
    ),
    "src/my_pa/application/goodnotes_gsqs_remote_eval_disclosure.py": (
        "writes only append-only v2 disclosure journal JSONL under the caller-supplied "
        "state root; it never writes gold, image bytes, paths, or managed-document bytes."
    ),
    "ops/goodnotes/gsqs/fixtures/remote-eval/generate.py": (
        "writes only synthetic 8x8 grayscale PNG canary fixtures into an explicit "
        "caller-supplied output directory; it never writes gold, personal, or "
        "managed-document bytes."
    ),
    "src/my_pa/application/goodnotes_gsqs_b0_stdio_session.py": (
        "creates only the caller-supplied stdio evidence directory and a bounded "
        "child-stderr file; it never writes raster bytes, gold, or managed-document "
        "bytes."
    ),
    "src/my_pa/application/goodnotes_gsqs_b0_orchestrator.py": (
        "writes only acquisition-state JSON and an accepted-case journal into an "
        "explicit caller-supplied output directory; it never writes gold, raster "
        "bytes, or managed-document bytes."
    ),
    "src/my_pa/application/goodnotes_gsqs_b0_capture.py": (
        "atomically writes gsqs-analyzer-capture-v1 repetition JSON into an explicit "
        "caller-supplied output directory; it refuses gold keys and never writes "
        "managed-document bytes."
    ),
    "src/my_pa/application/goodnotes_gsqs_b0_synthetic_campaign.py": (
        "writes only generated 1x1 synthetic PNG fixtures and a campaign JSON into "
        "an explicit caller-supplied directory; it refuses real-handwriting "
        "identities and never writes gold or managed-document bytes."
    ),
    "src/my_pa/application/goodnotes_gsqs_b0_workflow.py": (
        "writes only workflow-state JSON, an idempotency index, a lock file, and "
        "synthetic campaign/capture artifacts under MY_PA_GSQS_B0_WORKFLOW_ROOT; "
        "it never writes gold, real handwriting, or managed-document bytes."
    ),
    "src/my_pa/bootstrap/gateway.py": (
        "the detector matches AuthSessionStore.touch (session last-seen / idle TTL "
        "on a PostgreSQL row), not a filesystem write. Path(...) here only "
        "constructs the managed-store root argument; this module adds no "
        "filesystem write path and writes no user or managed-document bytes."
    ),
}

#: Attribute names that are a filesystem write whatever they are called on,
#: because no builtin or standard container has a method of that name. Matching
#: these on the receiver alone would be the false-positive problem that made an
#: earlier draft of this guard report `str.replace` and `list.remove`.
_UNAMBIGUOUS_WRITE_METHODS: Final = frozenset(
    {
        "write_bytes",
        "write_text",
        "mkdir",
        "makedirs",
        "touch",
        "symlink_to",
        "hardlink_to",
        "rmdir",
        "rmtree",
        "copytree",
        "copyfile",
    }
)

#: Names that are a filesystem write only when the receiver is a filesystem
#: object. `replace`, `remove`, `rename` and `copy` are also `str`, `list`, `set`
#: and `dict` methods, and this tree really does call all four of those.
_QUALIFIED_WRITE_METHODS: Final = frozenset(
    {"replace", "remove", "rename", "unlink", "copy", "copy2", "move", "truncate", "fsync", "write"}
)

#: Module-level functions that are a filesystem write when reached through their
#: own module. `os.open` is handled separately, because it is a write only when
#: its flags say so.
_MODULE_WRITE_FUNCTIONS: Final = {
    "os": frozenset(
        {
            "rename",
            "replace",
            "remove",
            "unlink",
            "rmdir",
            "mkdir",
            "makedirs",
            "removedirs",
            "truncate",
            "ftruncate",
            "symlink",
            "link",
            "write",
            "fsync",
            "fdatasync",
            "mkfifo",
            "mknod",
        }
    ),
    "shutil": frozenset(
        {
            "copy",
            "copy2",
            "copyfile",
            "copytree",
            "move",
            "rmtree",
            "make_archive",
            "unpack_archive",
        }
    ),
}

#: Open modes that write. `open(path)` and `open(path, "rb")` are reads.
_WRITING_MODES: Final = re.compile(r"[waxu+]")

#: `os.open` flags that mean a write.
_WRITE_FLAGS: Final = frozenset(
    {"O_WRONLY", "O_RDWR", "O_CREAT", "O_APPEND", "O_TRUNC", "O_EXCL", "O_TMPFILE"}
)

#: Server-side SQL that reaches a filesystem. A managed write executed from a
#: migration rather than from application code has to be caught here, because no
#: Python detector can see it.
#: `COPY … TO` requires a quoted destination or `TO PROGRAM`, because the bare
#: keyword pair appears in English prose — "a copy … to the shared declaration" —
#: and an earlier draft of this pattern reported three migration docstrings. What
#: it must still catch is the real statement, in every spelling
#: `test_the_sql_detector_sees_through_a_comment` plants.
_SQL_FILESYSTEM: Final = re.compile(
    r"\bCOPY\s+[^;]{1,300}?\bTO\s+(?:PROGRAM\s+)?'"
    r"|\b(?:lo_export|lo_import|pg_read_file|pg_read_binary_file"
    r"|pg_write_file|pg_ls_dir|pg_stat_file|pg_file_write)\b",
    re.IGNORECASE,
)

#: `--` to end of line, and `/* … */` including the leading-block form that
#: hid whole lines from every text guard in WP-18.
_SQL_COMMENT: Final = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)


def _python_files() -> Iterator[Path]:
    for root in PYTHON_ROOTS:
        base = ROOT / root
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            if SKIPPED_DIRECTORIES & set(path.parts):
                continue
            yield path


def _sql_files() -> Iterator[Path]:
    for root in SQL_ROOTS:
        base = ROOT / root
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.sql")):
            if SKIPPED_DIRECTORIES & set(path.parts):
                continue
            yield path


def _receiver_is_filesystem(node: ast.expr) -> bool:
    """Whether `<node>.<method>()` is being called on a filesystem object.

    Three shapes, and each is one the tree really uses: a bare `os`/`shutil`
    module, a `Path(...)` expression, and a name whose spelling says it is a
    path. The last is the loose one and it is loose on purpose — a false positive
    here costs one registry entry, and a false negative costs the whole guard.
    """
    rendered = ast.unparse(node)
    if rendered in {"os", "os.path", "shutil", "pathlib"}:
        return True
    if rendered.startswith(("Path(", "pathlib.Path(")):
        return True
    tail = rendered.rsplit(".", 1)[-1].removesuffix("()")
    return bool(
        re.search(r"(?:^|_)(?:path|dir|directory|root|file|target|destination|temporary)s?$", tail)
    )


def _module_constants(tree: ast.AST) -> dict[str, str]:
    """Module-level `NAME = <expr>` assignments, rendered.

    `os.open(path, _OPEN_FLAGS)` is the shape both the read-only source provider
    and the managed store use, and a detector that could not follow the constant
    would have to call every one of them a write. Resolving one level is enough
    for this tree and is deliberately not more: a flag expression built at
    runtime is unreadable, and `_opens_for_writing` counts an unreadable one as a
    write.
    """
    constants: dict[str, str] = {}
    if isinstance(tree, ast.Module):
        for node in tree.body:
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if node.value is not None:
                    constants[node.target.id] = ast.unparse(node.value)
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        constants[target.id] = ast.unparse(node.value)
    return constants


def write_calls(tree: ast.AST) -> list[str]:
    """Every filesystem-write call one parsed module makes, as rendered source.

    Public, because the controls below run it over planted modules — the same
    function that reads the real tree, so a narrowing breaks its own control.
    """
    constants = _module_constants(tree)
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        function = node.func
        if isinstance(function, ast.Name):
            if function.id == "open" and _opens_for_writing(node, constants):
                found.append(ast.unparse(node)[:120])
            continue
        if not isinstance(function, ast.Attribute):
            continue
        receiver = ast.unparse(function.value)
        if (
            receiver in _MODULE_WRITE_FUNCTIONS
            and function.attr in _MODULE_WRITE_FUNCTIONS[receiver]
        ):
            found.append(ast.unparse(node)[:120])
            continue
        if receiver in {"os", "shutil"} and function.attr == "open":
            if _opens_for_writing(node, constants):
                found.append(ast.unparse(node)[:120])
            continue
        if function.attr in _UNAMBIGUOUS_WRITE_METHODS:
            found.append(ast.unparse(node)[:120])
            continue
        if function.attr == "open" and _receiver_is_filesystem(function.value):
            if _opens_for_writing(node, constants):
                found.append(ast.unparse(node)[:120])
            continue
        if function.attr in _QUALIFIED_WRITE_METHODS and _receiver_is_filesystem(function.value):
            found.append(ast.unparse(node)[:120])
    return found


def _opens_for_writing(node: ast.Call, constants: dict[str, str]) -> bool:
    """Whether an `open`-shaped call asks for a writable descriptor.

    A mode literal is read for `w`, `a`, `x`, `u` or `+`; an `os.open` flag
    expression is read for any of the write flags. **An unreadable mode or flag
    expression counts as a write**, which is the fail-closed direction: a guard
    that assumed a computed mode was a read would be a guard an author defeats by
    computing one.
    """
    arguments = list(node.args) + [keyword.value for keyword in node.keywords]
    if len(arguments) < 2:
        # `open(path)` is a text read; `os.open(path)` does not exist without
        # flags, so a one-argument call here is the builtin's read form.
        return False
    expression = arguments[1]
    if isinstance(expression, ast.Constant) and isinstance(expression.value, str):
        return bool(_WRITING_MODES.search(expression.value))
    rendered = ast.unparse(expression)
    rendered = constants.get(rendered, rendered)
    if any(flag in rendered for flag in _WRITE_FLAGS):
        return True
    read_only = r"[\w.|\s]*O_(?:RDONLY|NOFOLLOW|NONBLOCK|DIRECTORY|CLOEXEC)[\w.|\s]*"
    return not re.fullmatch(read_only, rendered)


def _relative(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def _writers() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for path in _python_files():
        calls = write_calls(ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        if calls:
            found[_relative(path)] = calls
    return found


# --- the universe -----------------------------------------------------------


def test_the_walk_reaches_every_tree_it_claims_to() -> None:
    """A guard that walked nothing would report zero and mean nothing.

    Both universes are stated: WP-23's finding was a guard whose subject was
    `.sql` and which had never opened a `.sql` file, so the corpus is named and
    its size asserted rather than trusted.
    """
    python = {_relative(path) for path in _python_files()}
    assert len(python) > 140, f"the Python walk found {len(python)} files"
    assert MANAGED_STORE in python
    assert REPORT_CONTENT_STORE in python
    assert REPORT_TRANSFER_STAGING in python
    assert "migrations/versions/20260811_4c7b2e91d8a5_create_the_managed_document_tables.py" in (
        python
    ), "the revision that installs the managed plane is not in the walk"
    assert any(name.startswith("scripts/") for name in python)
    assert any(name.startswith("ops/") or name.startswith("apps/") for name in python)

    sql = {_relative(path) for path in _sql_files()}
    assert sql, "no .sql file was walked; the SQL rules below would prove nothing"
    lines = sum(len((ROOT / name).read_text(encoding="utf-8").splitlines()) for name in sorted(sql))
    assert lines > 20_000, (
        f"the .sql walk read {lines} lines; the target-schema corpus is over "
        "24,000 and its absence is exactly what WP-23 found"
    )


# --- rule 1: only the managed byte store writes -----------------------------


def test_every_filesystem_write_is_the_managed_store_or_is_registered() -> None:
    """Exact accounting, in both directions.

    A new writer anywhere under the five roots fails here rather than in review,
    and a registered writer that no longer writes fails too — a registry that
    outlives what it describes has stopped being a measurement.
    """
    measured = _writers()
    assert MANAGED_STORE in measured, (
        "the managed byte store performs no filesystem write the detector can "
        "see; every zero below is then a zero about the detector"
    )

    assert REPORT_CONTENT_STORE in measured, (
        "the report content store performs no filesystem write the detector can see"
    )
    assert REPORT_TRANSFER_STAGING in measured, (
        "the transfer staging performs no filesystem write the detector can see"
    )

    unaccounted = sorted(set(measured) - CONTAINED_STORES - set(REGISTERED_WRITERS))
    assert unaccounted == [], (
        f"{unaccounted} call a filesystem-write API and are neither the managed "
        f"byte store nor registered. Managed bytes are written in one place, "
        "behind one containment check; a second write path is a second place a "
        "traversal or a source-root write can happen. Route it through the store, "
        "or register it here with what it writes and why"
    )

    stale = sorted(set(REGISTERED_WRITERS) - set(measured))
    assert stale == [], (
        f"{stale} are registered as filesystem writers but no longer write. "
        "Remove the entry rather than leaving a registry that describes the old tree"
    )


def test_the_python_detector_finds_each_write_shape_it_claims_to() -> None:
    """The control for rule 1, over the same function that reads the tree.

    Every shape the registry's accuracy depends on, planted at once. If this
    reddens, the zero above is a zero about the detector rather than about the
    tree.
    """
    planted = ast.parse(
        "import os, shutil\n"
        "from pathlib import Path\n"
        "def a(p): return Path(p).write_bytes(b'x')\n"
        "def b(p): return Path(p).write_text('x')\n"
        "def c(p): os.rename(p, p)\n"
        "def d(p): os.replace(p, p)\n"
        "def e(p): os.remove(p)\n"
        "def f(p): os.makedirs(p)\n"
        "def g(p): shutil.copy(p, p)\n"
        "def h(p): shutil.rmtree(p)\n"
        "def i(p): shutil.move(p, p)\n"
        "def j(p): open(p, 'w').close()\n"
        "def k(p): open(p, 'ab').close()\n"
        "def l(p): os.open(p, os.O_WRONLY | os.O_CREAT)\n"
        "def m(target): target.unlink()\n"
        "def n(path): path.mkdir()\n"
        "def o(p): Path(p).touch()\n"
        "def q(destination): destination.replace('x')\n"
    )
    found = write_calls(planted)
    assert len(found) == 16, f"the detector found {len(found)} of 16 planted writes: {found}"


def test_the_python_detector_does_not_report_a_read_or_a_container_method() -> None:
    """The other half of the control: a detector that reported everything would
    make the registry meaningless and would be indistinguishable from a broken one.

    Every line here is a shape this tree really contains — `str.replace`,
    `list.remove`, a read-only `os.open`, a binary read — and none is a write.
    """
    planted = ast.parse(
        "import os\n"
        "from pathlib import Path\n"
        "def a(text): return text.replace('a', 'b')\n"
        "def b(columns): columns.remove('x')\n"
        "def c(constraints): constraints.discard('x')\n"
        "def d(p): return open(p, 'rb').read()\n"
        "def e(p): return open(p).read()\n"
        "def f(p): return Path(p).read_text()\n"
        "def g(p): return os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)\n"
        "def h(cursor, statement): return cursor.copy(statement)\n"
        "def i(p): return p.stat()\n"
    )
    assert write_calls(planted) == []


# --- rule 2: no source root reaches a write API -----------------------------


def _names_the_source_root_column(tree: ast.AST) -> bool:
    """Whether a module names `native_root` as a column, a keyword, or in SQL.

    Read from the parse rather than from the text, so a paragraph *about* the
    column — `bootstrap/settings.py` has one — is not a reader of it. That
    distinction is the difference between a registry that measures the tree and
    one that measures its prose.
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "native_root":
            return True
        if isinstance(node, ast.keyword) and node.arg == "native_root":
            return True
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and re.search(r"\bnative_root\b", node.value)
            and "\n" not in node.value
        ):
            return True
    return False


def test_no_module_passes_a_configured_source_root_to_a_write_api() -> None:
    """The source-root half of the boundary, read out of the source.

    `sources.native_root` is the column that holds a configured read-only source
    root, and exactly two modules read it: the provider lookup that builds a
    read-only adapter over it, and the reader that hands the set to the managed
    store's *refusal*. A third reader, or either of those two acquiring a
    filesystem write, is how a source root becomes writable.
    """
    readers = sorted(
        _relative(path)
        for path in _python_files()
        if _names_the_source_root_column(
            ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        )
        and _relative(path) != "src/my_pa/infrastructure/persistence/tables.py"
    )
    assert readers == [
        # The operator command that *registers* a source, which is where a root
        # enters the system at all. It performs no filesystem write.
        "apps/cli/sources.py",
        # The reader that hands the set to the managed store's refusal.
        "src/my_pa/infrastructure/persistence/registry.py",
        # The lookup that builds a read-only adapter over one.
        "src/my_pa/infrastructure/providers/registered.py",
    ], (
        f"{readers} name the configured source root column. Registering a fourth "
        "means a fourth thing can learn where a read-only source lives; confirm "
        "it cannot write there"
    )

    writers = _writers()
    for reader in readers:
        assert reader not in writers, (
            f"{reader} both reads a configured source root and calls a "
            "filesystem-write API. That is the one combination this package "
            "exists to make impossible"
        )


# --- rule 3: no SQL reaches a filesystem ------------------------------------


def strip_sql_comments(text: str) -> str:
    """SQL with its comments removed, so a guard cannot be commented past.

    Public, because the control below runs it. WP-18's fail-open was a leading
    block comment that hid whole lines from every text guard in four packages;
    this is the specific answer to it.
    """
    return _SQL_COMMENT.sub(" ", text)


def test_no_sql_file_reaches_a_filesystem() -> None:
    """`COPY … TO`, large-object export, and the `pg_*_file` family, in `.sql`.

    A managed write executed by the *server* is a write no Python detector can
    see, and 24,419 lines of this repository's `.sql` had never been opened by
    any guard before this package.
    """
    offending = {
        _relative(path): sorted(
            set(_SQL_FILESYSTEM.findall(strip_sql_comments(path.read_text(encoding="utf-8"))))
        )
        for path in _sql_files()
    }
    found = {name: hits for name, hits in offending.items() if hits}
    assert found == {}, (
        f"{found} reach a filesystem from SQL. The managed plane is where this "
        "product writes bytes, and it writes them from one Python module behind "
        "one containment check — not from a statement the server executes with "
        "the database server's own filesystem privileges"
    )


def test_no_migration_reaches_a_filesystem_from_raw_sql() -> None:
    """The same rule over the SQL a migration *emits*, which is not in a `.sql` file.

    `9d4e7a3b1c62` does all of its work in `op.execute` with no `Table` at all,
    so a rule that only read `.sql` files and Python call sites would miss a
    migration that wrote a file through a statement string.
    """
    offending: dict[str, list[str]] = {}
    for path in sorted((ROOT / "migrations").rglob("*.py")):
        if SKIPPED_DIRECTORIES & set(path.parts):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        hits = sorted(
            {
                match
                for node in ast.walk(tree)
                if isinstance(node, ast.Constant) and isinstance(node.value, str)
                for match in _SQL_FILESYSTEM.findall(strip_sql_comments(node.value))
            }
        )
        if hits:
            offending[_relative(path)] = hits
    assert offending == {}, f"{offending} emit SQL that reaches a filesystem"


def test_the_sql_detector_sees_through_a_comment() -> None:
    """WP-18's exact fail-open, planted.

    A leading block comment hid whole lines from every text guard in four
    packages. Each plant here is a real reach into a filesystem wearing a comment
    that a naive line-based reader would have skipped.
    """
    for planted in (
        "/* a leading block comment\n */ COPY knowledge.captures TO '/tmp/out.csv';",
        "-- harmless\nCOPY knowledge.captures TO PROGRAM 'cat > /tmp/out';",
        "SELECT lo_export(1234, '/tmp/out');",
        "SELECT pg_read_file('/etc/passwd');",
        "/*\nCOPY x TO 'a';\n*/ SELECT pg_write_file('/tmp/x', 'y');",
    ):
        assert _SQL_FILESYSTEM.search(strip_sql_comments(planted)), planted

    # And it distinguishes: an ordinary `COPY … FROM STDIN`, which the migration
    # loader really uses, is not a filesystem write.
    for benign in (
        "COPY knowledge.captures FROM STDIN",
        "CREATE TABLE knowledge.copy_of_things (id text)",
        "-- COPY knowledge.captures TO '/tmp/out.csv';",
        "/* COPY knowledge.captures TO '/tmp/out.csv'; */",
    ):
        assert not _SQL_FILESYSTEM.search(strip_sql_comments(benign)), benign


# --- rule 4: the version table has no update path ---------------------------


MANAGED_APPEND_ONLY_TABLES: Final = (
    "managed_document_versions",
    "managed_document_lifecycle_events",
)

MUTATING_BUILDERS: Final = frozenset({"update", "delete"})

_RAW_MANAGED_SQL: Final = re.compile(
    r"\b(?:UPDATE|DELETE\s+FROM)\s+(?:\w+\.)?managed_document_(?:versions|lifecycle_events)\b",
    re.IGNORECASE,
)


def statements_against(tree: ast.AST, table: str) -> list[str]:
    """Every statement builder one module applies to one named table.

    Both call shapes SQLAlchemy accepts — `table.update()` and `update(table)` —
    because a guard that knew only one is a guard a writer evades by preferring
    the other without ever intending to. The same shape
    `test_capture_has_no_update_path.py` uses, deliberately: this is the managed
    plane's half of a rule that plane already holds for captures.
    """
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        function = node.func
        if isinstance(function, ast.Attribute) and _names(function.value) == table:
            found.append(function.attr)
        elif isinstance(function, ast.Name) and any(
            _names(argument) == table for argument in node.args
        ):
            found.append(function.id)
    return found


def _names(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def test_no_module_updates_or_deletes_a_managed_version_or_lifecycle_row() -> None:
    """Immutability read out of the source, beside the trigger that enforces it.

    Two independent halves, and neither implies the other: a build that dropped
    the trigger would still pass here, and a build that grew an `update()` would
    still pass against the server. `tests/database/test_managed_documents.py`
    holds the other half.
    """
    offending: dict[str, list[str]] = {}
    for path in _python_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        hits = sorted(
            {
                builder
                for table in MANAGED_APPEND_ONLY_TABLES
                for builder in statements_against(tree, table)
            }
            & MUTATING_BUILDERS
        ) + [
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and _RAW_MANAGED_SQL.search(node.value)
        ]
        if hits:
            offending[_relative(path)] = hits
    assert offending == {}, (
        f"{offending} build a statement that changes or removes a stored managed "
        "version or lifecycle row. A correction is a new version and a restore is "
        "a new transition; the predecessor stays exactly as it was written"
    )


def test_the_immutability_detector_resolves_this_plane_and_fires_on_a_plant() -> None:
    """Two controls: it finds the real appends, and it reports a planted mutation."""
    writer = ROOT / "src" / "my_pa" / "infrastructure" / "persistence" / "managed_documents.py"
    tree = ast.parse(writer.read_text(encoding="utf-8"), filename=str(writer))
    assert "insert" in statements_against(tree, "managed_document_versions"), (
        "the detector cannot resolve the table name in the module that really "
        "writes it; every zero above is then about name resolution"
    )
    assert "insert" in statements_against(tree, "managed_document_lifecycle_events")

    planted = ast.parse(
        "from sqlalchemy import delete, update\n"
        "from my_pa.infrastructure.persistence.tables import (\n"
        "    managed_document_lifecycle_events, managed_document_versions)\n"
        "def a(connection):\n"
        "    connection.execute(managed_document_versions.update().values(title='x'))\n"
        "def b(connection):\n"
        "    connection.execute(delete(managed_document_lifecycle_events))\n"
        "def c(connection):\n"
        "    connection.execute(\n"
        "        text('UPDATE knowledge.managed_document_versions SET title = :t'))\n"
    )
    assert set(statements_against(planted, "managed_document_versions")) & MUTATING_BUILDERS == {
        "update"
    }
    assert set(
        statements_against(planted, "managed_document_lifecycle_events")
    ) & MUTATING_BUILDERS == {"delete"}
    assert _RAW_MANAGED_SQL.search("UPDATE knowledge.managed_document_versions SET title = :t")


# --- rule 5: one Alembic head -----------------------------------------------


def test_the_migration_chain_still_has_exactly_one_head() -> None:
    """A second head is a schema nobody can name, and this package adds a revision.

    Derived from the revision files rather than from a stored number, so it says
    what the chain is today and cannot go stale.
    """
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    script = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
    assert len(script.get_heads()) == 1, f"the chain has heads: {script.get_heads()}"
    revision = script.get_revision("4c7b2e91d8a5")
    assert revision is not None, "this package's revision is not in the chain"
    assert revision.down_revision == "2d9f4a7c1e58"


# --- rule 6: the managed root is never a source root ------------------------


def test_the_managed_root_setting_is_its_own_and_reaches_only_the_store() -> None:
    """The configuration seam, read out of the source.

    The managed root is process configuration; a source root is a database row an
    operator registered. Two channels, so there is no single value that could be
    read as both — and the setting reaches exactly one constructor.
    """
    from my_pa.bootstrap.settings import Settings

    assert "managed_document_root" in Settings.model_fields
    assert Settings.model_fields["managed_document_root"].default == "", (
        "the managed root now has a default location. An unconfigured process "
        "would then acquire a write plane by forgetting something"
    )

    readers = sorted(
        _relative(path)
        for path in _python_files()
        if "managed_document_root" in path.read_text(encoding="utf-8")
    )
    # WP-28 added the third and last of these. `bootstrap/gateway.py` is the
    # composition root, and giving the managed plane a capability seat meant the
    # served process had to build a store rather than only the operator CLI. It
    # is held to the same rule as the other two and meets it: `managed_byte_store`
    # reads the setting, refuses an empty one by composing nothing, and constructs
    # `FilesystemManagedByteStore` with the configured source roots — so the
    # containment resolution and the source-root refusal both run there.
    assert readers == [
        "apps/cli/managed_documents.py",
        "src/my_pa/bootstrap/gateway.py",
        "src/my_pa/bootstrap/settings.py",
    ], (
        f"{readers} read the managed root setting. Every reader is a place a "
        "managed root can be pointed somewhere; each has to construct the store, "
        "which is where the containment and the source-root refusal live"
    )
    composition = (ROOT / "src/my_pa/bootstrap/gateway.py").read_text(encoding="utf-8")
    assert "FilesystemManagedByteStore(" in composition, (
        "the composition root reads the managed root setting without building the "
        "store from it, which is the one thing every reader of this setting must do"
    )
    assert "source_roots=" in composition, (
        "the composition root builds the managed store without giving it the "
        "configured source roots, so the source-root overlap refusal compares "
        "against nothing"
    )


def test_the_report_content_root_setting_is_its_own_and_reaches_only_the_store() -> None:
    """WP05 C3: the report content root, read out of the source as the managed root is.

    Empty by default (no store is composed), read only by the settings and the
    composition root, which builds `FilesystemReportContentStore` from it with
    the configured source roots and the managed document root -- so the
    resolution and both overlap refusals run wherever the setting is read. The
    operator command `apps/cli/report_content.py` reaches the store only
    through the composition root's builders.
    """
    from my_pa.bootstrap.settings import Settings

    assert Settings.model_fields["report_content_root"].default == ""
    readers = sorted(
        _relative(path)
        for path in _python_files()
        if "report_content_root" in path.read_text(encoding="utf-8")
    )
    assert readers == ["src/my_pa/bootstrap/gateway.py", "src/my_pa/bootstrap/settings.py"], (
        f"{readers} read the report content root setting; each reader must build "
        "the store, which is where containment and the overlap refusals live"
    )
    composition = (ROOT / "src/my_pa/bootstrap/gateway.py").read_text(encoding="utf-8")
    assert "FilesystemReportContentStore(" in composition
    assert "managed_documents_root=" in composition, (
        "the composition root builds the report content store without the managed "
        "document root, so that overlap refusal compares against nothing"
    )
    command = (ROOT / "apps/cli/report_content.py").read_text(encoding="utf-8")
    assert "report_content_backup_store" in command
    assert "report_content_store" in command


def test_the_files_workspace_root_setting_is_its_own_and_reaches_only_the_store() -> None:
    """Files workspace WP5 (contract section 9), amended by section 18.1.

    Empty by default (no store is composed and no `files.*` name is served).
    The root settings (`MY_PA_FILES_WORKSPACE_ROOT` and `MY_PA_FILES_WORKSPACES`)
    are read only by the settings, which turn them into
    `Settings.files_workspace_configs()`; in the composition root only
    `files_workspaces` reads those, and only `files_workspace_store` builds
    `FilesystemFileWorkspaceStore`, with the configured source roots, the
    managed document root, the report content root and every other workspace
    tree -- so the resolution and all four overlap refusals run wherever a root
    is composed.
    """
    from my_pa.bootstrap.settings import Settings

    for name in ("files_workspace_root", "files_workspaces", "files_apply_roots"):
        assert Settings.model_fields[name].default == "", (
            f"{name} now has a default location. An unconfigured "
            "process would then acquire a writable workspace by forgetting something"
        )
    readers = sorted(
        _relative(path)
        for path in _python_files()
        if "files_workspace_root" in path.read_text(encoding="utf-8")
        or "files_workspaces" in path.read_text(encoding="utf-8")
        or "files_workspace_configs" in path.read_text(encoding="utf-8")
    )
    assert readers == ["src/my_pa/bootstrap/gateway.py", "src/my_pa/bootstrap/settings.py"], (
        f"{readers} read the files workspace root setting; each reader must build "
        "the store, which is where containment and the overlap refusals live"
    )
    # Scoped to the one function, not the module: `source_roots=` is passed to
    # every other store the composition root builds, so a textual search
    # would pass with the keyword missing from the files workspace store.
    composition = ast.parse((ROOT / "src/my_pa/bootstrap/gateway.py").read_text(encoding="utf-8"))
    functions = [
        node
        for node in ast.walk(composition)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    ]
    setting_readers = sorted(
        function.name
        for function in functions
        if any(
            isinstance(node, ast.Attribute)
            and node.attr
            in {
                "files_workspace_root",
                "files_workspaces",
                "files_apply_roots",
                "files_workspace_configs",
                "files_apply_root_map",
            }
            for node in ast.walk(function)
        )
    )
    assert setting_readers == ["files_apply_stores", "files_workspaces"], (
        f"{setting_readers} read the files workspace roots in the composition root; "
        "only `files_workspaces` (and, for the operator apply mount, "
        "`files_apply_stores`) may, as they build the stores from them"
    )
    constructions = {
        function.name: [
            node
            for node in ast.walk(function)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "FilesystemFileWorkspaceStore"
        ]
        for function in functions
    }
    builders = sorted(name for name, calls in constructions.items() if calls)
    assert builders == ["files_workspace_store"], (
        f"{builders} construct `FilesystemFileWorkspaceStore` in the composition root; "
        "only `files_workspace_store` may, with every overlap root"
    )
    (call,) = constructions["files_workspace_store"]
    keywords = {keyword.arg for keyword in call.keywords}
    for keyword in ("source_roots", "managed_roots", "report_roots", "other_roots"):
        assert keyword in keywords, (
            f"the composition root builds the files workspace store without `{keyword}=`, "
            "so that overlap refusal compares against nothing"
        )
