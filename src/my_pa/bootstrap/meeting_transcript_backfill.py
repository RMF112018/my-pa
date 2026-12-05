"""PREPLOOP WP1: the operator transcript backfill -- entry point and composition.

```text
PYTHONPATH=src python -m my_pa.bootstrap.meeting_transcript_backfill \\
    --expected-database NAME --expected-alembic-head REVISION \\
    --meetings-dir "/volume1/homes/bfetting/MCP/My PA/Meetings" \\
    [--plaud-state ".../_Plaud Sync/state.json"] \\
    --report /path/to/report.json [--apply]
```

An operator command, not a capability: it is not in the capability set and no
MCP client can reach it. The planning is `application.meeting_transcript_backfill`
(pure); this module scans the folder, reads the Principal's Meetings, writes the
report and -- only with `--apply` -- attaches.

**Targets are explicit and verified (AGENTS.md section 5).** `--expected-database`
and `--expected-alembic-head` are compared with `MY_PA_DATABASE_URL` before an
engine is built and re-checked on the live connection; a mismatch refuses
`target_mismatch` before anything is read. `--report` is required and must not
exist yet (`report_exists`): the command never overwrites a file; its
directory must exist and be writable (`report_dir_unwritable`). `--apply`
additionally requires the transcript source to be configured
(`MY_PA_MEETING_TRANSCRIPTS_WORKSPACE_ID`; else `transcripts_unconfigured`) and
`--meetings-dir` to be, after resolving links, that workspace's root joined
with `MY_PA_MEETING_TRANSCRIPTS_PREFIX` (else `meetings_dir_mismatch`), so the
folder the plan read is the folder the attach reads. The root is the composed
workspace store's (`files_workspace_stores`, compared by device and inode), not
a re-read of the root setting; a store that cannot be composed refuses
`transcripts_unavailable`. A dry run reports the comparison in `target`
instead of refusing on it.

**Dry run is the default and writes nothing.** It reads the Meetings on a
`READ ONLY` connection (`postgresql_readonly`), builds no application service,
and writes only the report. `--apply` builds the gateway runtime
(`build_gateway_runtime`, the one every transport is handed) and sends each
`proposed` folder through `adapters.cli.run` -- the operator CLI transport,
`normalize` then `ApplicationService.invoke` with the CLI operator surface --
as a `meetings.transcript.attach` request under purpose `meeting_authoring`.
So the attach's path rules, symbolic-link and escape refusals, size and
SHA-256 checks, parser, versioning, record-ready event and audit row are the
capability's own; nothing here writes a row.

**The Principal** is the process's local operator (`local_principal`, the one
`apps/cli/invoke.py` acts as); `MY_PA_AUTH_MODE=entra` refuses
`principal_unavailable`, as `invoke.py` does.

**Files.** The scan never follows a symbolic link (a linked folder or file is
`error:unsupported_entry`), refuses a hard-linked or non-regular file
(`unsupported_entry`) and a file over `MAX_TRANSCRIPT_BYTES` (`too_large`)
before reading it, and opens with `O_NOFOLLOW`. Entries whose names start with
`.` or `_` (`_Plaud Sync`) and plain files beside the folders are listed in
`ignored_entries`. Nothing is created, moved or modified but the report.

**Output.** The report file (`report_document`, keys sorted, two-space indent)
and one JSON line on standard output with the totals. Exit `0` done, `1`
refused (`{"refused": CODE, "message": ...}`; no report written), `3` an apply
in which some attach answered an error.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import stat
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Final

from sqlalchemy import Engine, text
from sqlalchemy.exc import OperationalError, ProgrammingError, SQLAlchemyError

from my_pa.adapters.cli import run as invoke_cli
from my_pa.application.meeting_transcript_backfill import (
    MAX_STATE_BYTES,
    TRANSCRIPT_FILE_NAMES,
    AttachOutcome,
    BackfillPlan,
    FolderScan,
    PlaudState,
    PlaudStateError,
    apply_plan,
    parse_plaud_state,
    plan_backfill,
    report_document,
)
from my_pa.application.service import ApplicationService
from my_pa.bootstrap.gateway import build_gateway_runtime, files_workspace_stores, local_principal
from my_pa.bootstrap.settings import AuthMode, Settings, load_settings
from my_pa.contracts.ports import MeetingMatchCandidate
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.common.time import format_rfc3339, utc_now
from my_pa.domain.files.paths import parse_path
from my_pa.domain.identity.principal import Principal
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.meeting.transcript import MAX_TRANSCRIPT_BYTES
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.persistence.meetings import SqlMeetingRepository

__all__ = [
    "EXIT_APPLY_ERRORS",
    "EXIT_OK",
    "EXIT_REFUSED",
    "build_parser",
    "cli_attacher",
    "main",
    "read_match_candidates",
    "scan_meetings_dir",
]

EXIT_OK: Final = 0
EXIT_REFUSED: Final = 1
EXIT_APPLY_ERRORS: Final = 3

#: The statement bound of this command's engine (the engine-bounded guard).
STATEMENT_TIMEOUT_MS: Final = 60_000
_ATTACH: Final = "meetings.transcript.attach"


class _RefusalError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code)
        self.code = code
        self.message = message


# ----------------------------------------------------------------------- the scan


def _read_regular(path: Path) -> tuple[bytes | None, str | None]:
    """The bytes of a regular, singly linked, bounded file; or a closed error code."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None, None
    except OSError:
        return None, "read"
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return None, "unsupported_entry"
    if info.st_size > MAX_TRANSCRIPT_BYTES:
        return None, "too_large"
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None, "unsupported_entry"
    with os.fdopen(descriptor, "rb") as handle:
        data = handle.read(MAX_TRANSCRIPT_BYTES + 1)
    if len(data) > MAX_TRANSCRIPT_BYTES:
        return None, "too_large"
    return data, None


def scan_meetings_dir(root: Path) -> tuple[list[FolderScan], list[str]]:
    """Every folder of the Meetings directory with its chosen file; and the ignored names."""
    folders: list[FolderScan] = []
    ignored: list[str] = []
    for entry in sorted(os.scandir(root), key=lambda item: item.name):
        name = entry.name
        if name.startswith((".", "_")):
            ignored.append(name)
            continue
        if entry.is_symlink():
            folders.append(FolderScan(name, error="unsupported_entry"))
            continue
        if not entry.is_dir(follow_symlinks=False):
            ignored.append(name)
            continue
        chosen: FolderScan | None = None
        for file_name in TRANSCRIPT_FILE_NAMES:
            data, error = _read_regular(Path(entry.path) / file_name)
            if data is None and error is None:
                continue
            chosen = FolderScan(name, file_name, data, error)
            break
        folders.append(chosen or FolderScan(name, error="no_transcript"))
    return folders, ignored


# --------------------------------------------------------------------- the reads


def read_match_candidates(engine: Engine, principal_id: str) -> list[MeetingMatchCandidate]:
    """The Principal's Meetings, on a `READ ONLY` connection."""
    with engine.execution_options(postgresql_readonly=True).connect() as connection:
        candidates = SqlMeetingRepository(connection).list_match_candidates(principal_id)
        connection.rollback()
    return list(candidates)


# --------------------------------------------------------------------- the attach


def _refusal(problem: Mapping[str, object]) -> AttachOutcome:
    code = problem.get("code")
    raw_details = problem.get("safe_details") or []
    details = tuple(str(item) for item in raw_details) if isinstance(raw_details, list) else ()
    return AttachOutcome(f"error:{code if isinstance(code, str) else 'unknown'}", details=details)


def _outcome(document: Mapping[str, object]) -> AttachOutcome:
    """An envelope (or a transport's bare problem document) as an `AttachOutcome`."""
    error = document.get("error")
    if isinstance(error, dict):
        return _refusal(error)
    result = document.get("result")
    if not isinstance(result, dict):
        return _refusal(document)
    transcript = result.get("transcript")
    outcome = str(result.get("outcome"))
    if not isinstance(transcript, dict):
        return AttachOutcome(outcome)
    version = transcript.get("version_number")
    transcript_id = transcript.get("transcript_id")
    return AttachOutcome(
        outcome,
        transcript_id=transcript_id if isinstance(transcript_id, str) else None,
        version_number=version if isinstance(version, int) else None,
    )


def cli_attacher(
    service: ApplicationService,
    principal: Principal,
    *,
    clock: Callable[[], datetime] = utc_now,
) -> Callable[[Mapping[str, object]], AttachOutcome]:
    """`payload -> outcome` through the operator CLI transport (module docstring)."""

    def attach(payload: Mapping[str, object]) -> AttachOutcome:
        out = io.StringIO()
        invoke_cli(
            [
                _ATTACH,
                "--request-id",
                issue_identifier(IdKind.CORRELATION),
                "--purpose",
                Purpose.MEETING_AUTHORING.value,
                "--principal-id",
                principal.principal_id,
                "--requested-at",
                format_rfc3339(clock()),
                "--payload",
                json.dumps(dict(payload), separators=(",", ":")),
            ],
            service,
            principal=principal,
            out=out,
        )
        document = json.loads(out.getvalue())
        if not isinstance(document, dict):
            return AttachOutcome("error:unknown")
        return _outcome(document)

    return attach


# ----------------------------------------------------------------------- targets


def _assert_connected(engine: Engine, args: argparse.Namespace) -> None:
    with engine.connect() as connection:
        database = connection.execute(text("SELECT current_database()")).scalar_one()
        try:
            revisions = (
                connection.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
            )
        except ProgrammingError:
            revisions = []
    if (
        database != args.expected_database
        or len(revisions) != 1
        or revisions[0] != args.expected_alembic_head
    ):
        raise _RefusalError(
            "target_mismatch", "the connected database or its Alembic head is not the expected one"
        )


def _is_transcripts_folder(settings: Settings, engine: Engine, meetings_dir: Path) -> bool | None:
    """Whether `meetings_dir` is the attach's folder; `None` when the attach is off.

    Read through the composed workspace store (`files_workspace_stores`, the
    one constructor with every overlap refusal), never the root setting: the
    folder matches when, after resolving links, it ends in the prefix's
    components and what lies above them is the store's root directory (device
    and inode). A store that cannot be composed refuses `transcripts_unavailable`
    -- the attach could never run on this process either.
    """
    workspace_id = settings.meeting_transcripts_workspace_id
    if not workspace_id:
        return None
    try:
        store = files_workspace_stores(settings, engine).get(workspace_id)
    except SQLAlchemyError:
        raise
    except Exception:  # the message may carry a host path; only the code leaves
        raise _RefusalError(
            "transcripts_unavailable", "the transcripts workspace store cannot be composed"
        ) from None
    if store is None:
        return None
    prefix = parse_path(settings.meeting_transcripts_prefix).components
    resolved = Path(os.path.realpath(meetings_dir))
    if len(resolved.parts) <= len(prefix) or resolved.parts[-len(prefix) :] != prefix:
        return False
    try:
        above = resolved.parents[len(prefix) - 1].stat()
    except OSError:  # unreadable above the prefix: not the folder (fail closed, no traceback)
        return False
    return (above.st_dev, above.st_ino) == store.root_identity


def _target(settings: Settings, engine: Engine, meetings_dir: Path) -> dict[str, object]:
    return {
        "transcripts_workspace_id": settings.meeting_transcripts_workspace_id or None,
        "transcripts_prefix": settings.meeting_transcripts_prefix,
        "meetings_dir_matches_workspace": _is_transcripts_folder(settings, engine, meetings_dir),
    }


# ------------------------------------------------------------------------ the run


def _plaud_state(path: Path | None) -> PlaudState | None:
    if path is None:
        return None
    try:
        with open(path, "rb") as handle:  # noqa: PTH123 - bounded read below
            data = handle.read(MAX_STATE_BYTES + 1)
    except OSError:
        raise _RefusalError("state_unreadable", "the --plaud-state file cannot be read") from None
    try:
        return parse_plaud_state(data)
    except PlaudStateError as error:
        raise _RefusalError("state_invalid", str(error)) from None


def _execute(args: argparse.Namespace) -> int:
    report_path = Path(args.report)
    if report_path.exists() or report_path.is_symlink():
        raise _RefusalError("report_exists", "--report names an existing path; choose a new one")
    report_dir = report_path.parent
    if not report_dir.is_dir() or not os.access(report_dir, os.W_OK | os.X_OK):
        # Refused before planning so an apply never attaches and then fails to report.
        raise _RefusalError(
            "report_dir_unwritable", "--report's directory does not exist or is not writable"
        )
    meetings_dir = Path(args.meetings_dir)
    if not meetings_dir.is_dir():
        raise _RefusalError("meetings_dir_missing", "--meetings-dir is not a directory")
    try:
        settings = load_settings()
    except Exception:  # the message may carry configuration; only the code leaves
        raise _RefusalError("settings_invalid", "the process settings do not validate") from None
    if settings.parsed_database_url().database != args.expected_database:
        raise _RefusalError("target_mismatch", "MY_PA_DATABASE_URL names another database")
    if settings.auth_mode is not AuthMode.LOCAL_OPERATOR:
        raise _RefusalError(
            "principal_unavailable", "MY_PA_AUTH_MODE is not local_operator; no process principal"
        )
    if args.apply and not settings.meeting_transcripts_workspace_id:
        raise _RefusalError(
            "transcripts_unconfigured",
            "MY_PA_MEETING_TRANSCRIPTS_WORKSPACE_ID is unset; the attach is off",
        )
    state = _plaud_state(None if args.plaud_state is None else Path(args.plaud_state))
    principal = local_principal()

    engine = create_database_engine(
        settings.parsed_database_url(), statement_timeout_ms=STATEMENT_TIMEOUT_MS
    )
    try:
        _assert_connected(engine, args)
        target = _target(settings, engine, meetings_dir)
        if args.apply and target["meetings_dir_matches_workspace"] is not True:
            raise _RefusalError(
                "meetings_dir_mismatch",
                "--meetings-dir is not the configured transcripts workspace folder",
            )
        meetings = read_match_candidates(engine, principal.principal_id)
    finally:
        engine.dispose()
    folders, ignored = scan_meetings_dir(meetings_dir)
    plan: BackfillPlan = plan_backfill(folders, meetings, state=state, ignored=ignored)

    if args.apply:
        runtime = build_gateway_runtime(settings)
        try:
            if runtime.principal is None:
                raise _RefusalError(
                    "principal_unavailable", "the runtime composed no process principal"
                )
            plan = apply_plan(plan, cli_attacher(runtime.service, runtime.principal))
        finally:
            runtime.close()

    document = report_document(
        plan,
        mode="apply" if args.apply else "dry_run",
        generated_at=utc_now(),
        meetings_dir=str(meetings_dir),
        target=target,
    )
    with open(report_path, "x", encoding="utf-8") as handle:  # noqa: PTH123 - exclusive create
        json.dump(document, handle, sort_keys=True, indent=2, ensure_ascii=False)
        handle.write("\n")
    print(json.dumps({"report": str(report_path), **document["totals"]}, sort_keys=True))
    errors = any(str(entry.status).startswith("error:") for entry in plan.entries)
    return EXIT_APPLY_ERRORS if args.apply and errors else EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="meeting_transcript_backfill",
        description="Plan (dry run) or apply the one-time Meeting transcript backfill.",
    )
    parser.add_argument("--expected-database", required=True)
    parser.add_argument("--expected-alembic-head", required=True)
    parser.add_argument("--meetings-dir", required=True, help="the local Meetings folder")
    parser.add_argument("--plaud-state", help="the Plaud client's state.json (schema 1)")
    parser.add_argument("--report", required=True, help="a new file for the JSON report")
    parser.add_argument(
        "--apply", action="store_true", help="attach the proposed folders (default: dry run)"
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(None if argv is None else list(argv))
    try:
        return _execute(args)
    except _RefusalError as refusal:
        print(json.dumps({"refused": refusal.code, "message": refusal.message}, sort_keys=True))
    except OperationalError:
        print(json.dumps({"refused": "database_unreachable"}, sort_keys=True))
    except SQLAlchemyError:
        print(json.dumps({"refused": "database_unavailable"}, sort_keys=True))
    return EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main())
