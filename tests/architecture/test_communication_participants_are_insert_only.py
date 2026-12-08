"""No production module updates or deletes a `communication_participants` row.

WP-ELR-1's entity link step fingerprints a message's participants by their row
count (`infrastructure.persistence.entity_links._participant_counts`): a message
whose participants change is re-linked because its count moves. That is sound only
while the table is insert-only -- ingestion adds a participant observed later
(`insert_participants`, `ON CONFLICT DO NOTHING`) and nothing rewrites or removes
one. An UPDATE could change an address without moving the count, and a DELETE
followed by an INSERT could too, leaving stale links that no pass revisits.

**What is checked.** Every module under `src/my_pa` (tests and migrations are out of
scope: a migration's downgrade may drop the table whole). It is parsed, not grepped
line by line: a SQLAlchemy `delete(...)`/`update(...)` call, or a `.delete()`/
`.update()` method call, whose target is the table or a local name bound to it
(`participants = communication_participants`, an `.alias(...)` of it, through
`cast(...)` too); and every string constant that spells `DELETE FROM` or `UPDATE`
against the table. A writer that needs either must first replace the row-count
fingerprint with a digest of the rows, then change this test.

Nothing here opens a connection or touches a database.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Final

ROOT: Final = Path(__file__).resolve().parents[2]
PACKAGE: Final = ROOT / "src" / "my_pa"
TABLE: Final = "communication_participants"
MUTATORS: Final = frozenset({"delete", "update"})
RAW_MUTATION: Final = re.compile(
    rf"\b(?:DELETE\s+FROM|UPDATE)\s+(?:ONLY\s+)?(?:\"?knowledge\"?\.)?\"?{TABLE}\b",
    re.IGNORECASE,
)


def _names_table(node: ast.AST, aliases: set[str]) -> bool:
    """Whether `node` is the table, a bound alias of it, or an expression built on it."""
    for inner in ast.walk(node):
        if isinstance(inner, ast.Name) and inner.id in aliases:
            return True
        if isinstance(inner, ast.Attribute) and inner.attr == TABLE:
            return True
    return False


def _aliases(tree: ast.Module) -> set[str]:
    aliases = {TABLE}
    changed = True
    while changed:
        changed = False
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign) or not _names_table(node.value, aliases):
                continue
            for target in node.targets:
                for name in ast.walk(target):
                    if isinstance(name, ast.Name) and name.id not in aliases:
                        aliases.add(name.id)
                        changed = True
    return aliases


def mutations(source: str) -> list[int]:
    """The line numbers in `source` that update or delete participant rows."""
    tree = ast.parse(source)
    if TABLE not in source:
        return []
    aliases = _aliases(tree)
    found: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if (
                isinstance(func, ast.Name)
                and func.id in MUTATORS
                and node.args
                and _names_table(node.args[0], aliases)
            ) or (
                isinstance(func, ast.Attribute)
                and func.attr in MUTATORS
                and _names_table(func.value, aliases)
            ):
                found.append(node.lineno)
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and RAW_MUTATION.search(node.value)
        ):
            found.append(node.lineno)
    return sorted(set(found))


def test_the_scan_reads_the_modules_that_name_the_table() -> None:
    naming = [p for p in PACKAGE.rglob("*.py") if TABLE in p.read_text(encoding="utf-8")]
    assert len(naming) >= 3, "the scan found too few modules naming the table to mean anything"


def test_no_production_module_updates_or_deletes_participants() -> None:
    offenders = {
        str(path.relative_to(ROOT)): lines
        for path in sorted(PACKAGE.rglob("*.py"))
        if (lines := mutations(path.read_text(encoding="utf-8")))
    }
    assert offenders == {}, (
        "communication_participants must stay insert-only (the entity link step "
        f"fingerprints a message by its participant count): {offenders}"
    )


def test_the_detector_reports_each_spelling_of_a_mutation() -> None:
    samples = {
        "delete(communication_participants).where(x)": True,
        "update(tables.communication_participants).values(address='a')": True,
        "participants = communication_participants\ndelete(participants)": True,
        "p = cast(Table, communication_participants.alias('p'))\nupdate(p)": True,
        "communication_participants.delete()": True,
        "text('DELETE FROM knowledge.communication_participants WHERE true')": True,
        "text('update communication_participants set address = 1')": True,
        "insert(communication_participants).values(x)": False,
        "select(communication_participants.c.address)": False,
        "delete(communication_messages)": False,
    }
    for source, expected in samples.items():
        assert bool(mutations(source)) is expected, source
