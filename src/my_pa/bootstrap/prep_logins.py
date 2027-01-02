"""MPI-DDEP 08: the preparation's own database logins, and the owner's approval of real research.

    python -m my_pa.bootstrap.prep_logins roles        # prints the statements; runs nothing
    python -m my_pa.bootstrap.prep_logins ready        # what is missing; exit 0: nothing
    python -m my_pa.bootstrap.prep_logins approve --yes
    python -m my_pa.bootstrap.prep_logins withdraw --yes

`MY_PA_PREP_RESEARCH_LOGINS_DIR` holds one password file each for the worker, the controller and
the reader: one line of 32 characters or more. Folder and files are private and of this process's
own user, and nothing else is in the folder. Their names are those of
`infrastructure.database.prep_roles`; the database is that of `MY_PA_DATABASE_URL`.

**The owner's password is never in that folder.** With a file of that name nothing is opened.
`approve` and `withdraw` read it from the standard input and keep it nowhere. Only they can store
what the owner decides, and no plane runs them: a deployer does, once, after the owner's yes.

The output is counts and closed words. No password, address or driver message leaves.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import stat
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from sqlalchemy import Engine

from my_pa.application.real_research import APPROVAL, MEETING_PIPELINE, Gate, approval_bytes
from my_pa.bootstrap.gateway import local_principal
from my_pa.bootstrap.settings import Settings, SettingsError, load_settings
from my_pa.domain.common.time import utc_now
from my_pa.infrastructure.database.engine import create_database_engine
from my_pa.infrastructure.database.prep_roles import LOGINS, RIGHTS, role_statements
from my_pa.infrastructure.persistence.prep_service import (
    SqlResearchRecords,
    lacks_rights,
    part_faults,
    role_faults,
    store_record,
)

__all__ = ["Logins", "LoginsError", "logins_faults", "open_logins", "research_faults"]

_LEAST: Final = 32
_MOST: Final = 256
_PARTS: Final = ("worker", "controller", "reader")


class LoginsError(Exception):
    """The logins cannot be opened. `code` is a closed word."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class Logins:
    worker: Engine
    controller: Engine
    reader: Engine

    def close(self) -> None:
        for engine in (self.worker, self.controller, self.reader):
            engine.dispose()


def open_logins(settings: Settings) -> Logins:
    folder = Path(settings.prep_research_logins_dir)
    _check_folder(folder)
    said = {part: _password(folder / part) for part in _PARTS}
    if len(set(said.values())) != len(said):
        raise LoginsError("one_password_for_two_logins")
    return Logins(**{part: _engine(settings, part, word) for part, word in said.items()})


def _check_folder(folder: Path) -> None:
    """Of this user alone, and nothing in it but the three files."""
    try:
        status = folder.stat(follow_symlinks=False)
        names = {one.name for one in folder.iterdir()}
    except OSError:
        raise LoginsError("folder_unusable") from None
    if not stat.S_ISDIR(status.st_mode) or status.st_mode & 0o077 or status.st_uid != os.geteuid():
        raise LoginsError("folder_not_private")
    if any("owner" in name.casefold() for name in names):
        raise LoginsError("owner_password_in_reach")
    if names - set(_PARTS):  # an editor's copy of one of them, perhaps
        raise LoginsError("another_file_in_the_folder")


def _engine(settings: Settings, part: str, password: str) -> Engine:
    url = settings.parsed_database_url().set(username=LOGINS[part], password=password)
    return create_database_engine(url, statement_timeout_ms=30_000)


def _password(path: Path) -> str:
    part = path.name
    found = ""
    try:
        opened = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(opened, "rb") as file:
            status = os.fstat(file.fileno())
            private = stat.S_ISREG(status.st_mode) and not status.st_mode & 0o077
            if not private or status.st_uid != os.geteuid():
                raise LoginsError(f"password_file_not_private:{part}")
            found = file.read(_MOST + 1).decode("ascii").removesuffix("\n")
    except (OSError, UnicodeError):
        raise LoginsError(f"password_file_unusable:{part}") from None
    if not _LEAST <= len(found) < _MOST or not found.isprintable() or " " in found:
        raise LoginsError(f"password_file_unusable:{part}")
    return found


def logins_faults(logins: Logins, principal_id: str) -> tuple[str, ...]:
    """Why these three may not be used. Each is asked about itself, under its own login."""
    return (
        *role_faults(logins.worker, principal_id),
        *part_faults(logins.controller, principal_id, "controller"),
        *part_faults(logins.reader, principal_id, "reader"),
        *(
            f"rights_missing:{part}"
            for part, engine in (
                ("worker", logins.worker),
                ("controller", logins.controller),
                ("reader", logins.reader),
            )
            if lacks_rights(engine, RIGHTS[part])
        ),
    )


def research_faults(settings: Settings, principal_id: str) -> tuple[str, ...]:
    """What `prep_notebooks.with_research` would say of these settings now."""
    if not settings.prep_research_logins_dir:
        return ("not_set_up",)
    try:
        logins = open_logins(settings)
    except LoginsError as error:
        return (error.code,)
    try:
        return logins_faults(logins, principal_id)
    except Exception:
        return ("database_refused",)
    finally:
        logins.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="prep_logins", description=(__doc__ or "").split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("roles", "ready"):
        commands.add_parser(name)
    for name in ("approve", "withdraw"):
        commands.add_parser(name).add_argument("--yes", action="store_true")
    given = parser.parse_args(argv)
    principal = local_principal().principal_id
    if given.command == "roles":
        # In one transaction: a running worker never sees the moment without its rights.
        print(";\n".join(("BEGIN", *role_statements(principal), "COMMIT")) + ";", flush=True)
        return 0
    try:
        settings = load_settings()
    except SettingsError:
        return _say({"refused": "settings"}, 1)
    try:
        if given.command == "ready":
            return _ready(settings, principal)
        if not given.yes:
            return _say({"refused": "only_after_the_owner's_yes", "add": "--yes"}, 2)
        return _decide(settings, principal, given.command)
    except Exception as error:
        # Never a traceback: a driver error can quote a row or an address.
        return _say({"refused": "run_failed", "error": type(error).__name__}, 1)


def _ready(settings: Settings, principal: str) -> int:
    faults = list(research_faults(settings, principal))
    engine = create_database_engine(settings.parsed_database_url(), statement_timeout_ms=30_000)
    try:
        approved = _gate(engine, principal).fault(False, MEETING_PIPELINE)
    finally:
        engine.dispose()
    if approved is not None:
        faults.append(approved)
    switches = {
        "dispatch": settings.prep_dispatch_enabled,
        "editions": settings.notebook_editions_enabled,
        "exchange": settings.research_exchange_enabled,
        "wake": settings.prep_wake_enabled,
    }
    return _say({"ready": not faults, "missing": faults, "switches": switches}, 2 if faults else 0)


def _gate(engine: Engine, principal: str) -> Gate:
    return Gate(SqlResearchRecords(engine, principal).real_research)


def _decide(settings: Settings, principal: str, command: str) -> int:
    word = getpass.getpass("owner login: ") if sys.stdin.isatty() else sys.stdin.readline()
    engine = _engine(settings, "owner", word.rstrip("\n"))
    try:
        if faults := part_faults(engine, principal, "owner"):
            return _say({"refused": list(faults)}, 2)
        gate = _gate(engine, principal)
        stands = gate.fault(False, MEETING_PIPELINE) is None
        if stands is (command == "approve"):
            return _say({"approved": stands, "changed": False}, 0)
        with engine.begin() as link:
            if command == "approve":
                store_record(link, principal, "approval", APPROVAL, approval_bytes(utc_now()))
            else:
                store_record(link, principal, "withdrawal", _newest(engine, principal), b"{}")
        stands = gate.fault(False, MEETING_PIPELINE) is None
        return _say(
            {"approved": stands, "changed": True}, 0 if stands is (command == "approve") else 1
        )
    finally:
        engine.dispose()


def _newest(engine: Engine, principal: str) -> str:
    kept = SqlResearchRecords(engine, principal).real_research()
    assert kept is not None  # noqa: S101 - `_decide` has just seen it
    return kept.sha256


def _say(said: Mapping[str, object], code: int) -> int:
    print(json.dumps(said, sort_keys=True), flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
