"""BWFP WP7 (F10): who may watch whose bulk publications, as the operator configured it.

`MY_PA_FILES_PUBLICATION_OBSERVERS` lists assignments, comma separated:

    <workspace>=<folder>;creator=<client id>;observers=<client id>|<client id>

The folder is workspace-relative; an empty one is the whole workspace. Nothing is
implied: there is no wildcard, and no assignment follows from a file grant.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from my_pa.domain.files.errors import FilesDomainError
from my_pa.domain.files.paths import parse_path
from my_pa.domain.files.workspaces import WorkspaceConfigError

__all__ = ["MAX_ASSIGNMENTS", "ObserverAssignment", "parse_observers"]

MAX_ASSIGNMENTS: Final = 64
_OPTIONS: Final = frozenset({"creator", "observers"})


@dataclass(frozen=True, slots=True)
class ObserverAssignment:
    """One client may watch what one other client publishes under one folder."""

    workspace_id: str
    root: str
    creator_client_id: str
    observer_client_id: str


def _client(text: str) -> str:
    client = text.strip()
    if not client or any(each.isspace() for each in client):
        raise WorkspaceConfigError("a publication observer list names whole client ids")
    return client


def parse_observers(text: str) -> tuple[ObserverAssignment, ...]:
    """Every assignment, one observer to a row; the refusal names the rule, never a value."""
    found: list[ObserverAssignment] = []
    for entry in (part.strip() for part in text.split(",")):
        if not entry:
            continue
        head, *option_texts = entry.split(";")
        workspace, separator, folder = head.partition("=")
        options: dict[str, str] = {}
        for option in option_texts:
            name, equals, value = option.partition("=")
            if not equals or name.strip() not in _OPTIONS or name.strip() in options:
                raise WorkspaceConfigError("a publication observer option is unknown or repeated")
            options[name.strip()] = value
        if not separator or not workspace.strip() or set(options) != _OPTIONS:
            raise WorkspaceConfigError(
                "publication observers are workspace=folder;creator=client;observers=client|client"
            )
        try:
            root = parse_path(folder.strip(), allow_root=True).text
        except FilesDomainError:
            raise WorkspaceConfigError(
                "a publication observer folder must be a workspace path"
            ) from None
        creator = _client(options["creator"])
        for observer in map(_client, options["observers"].split("|")):
            if observer == creator:
                raise WorkspaceConfigError("a client always sees its own publications")
            found.append(ObserverAssignment(workspace.strip(), root, creator, observer))
    if len(found) > MAX_ASSIGNMENTS:
        raise WorkspaceConfigError(f"at most {MAX_ASSIGNMENTS} publication observers")
    if len(set(found)) != len(found):
        raise WorkspaceConfigError("a publication observer is assigned twice")
    return tuple(found)
