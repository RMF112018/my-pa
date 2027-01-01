"""Communications evidence stays a pure, self-contained slice (WP1 source contract).

* `my_pa.domain.communications` imports only the standard library and itself,
  and does no IO: no file, network, subprocess, environment or logging module;
* `my_pa.infrastructure.communications` imports only the standard library, the
  communications domain and itself -- no database, network or framework;
* nothing else in `src/` imports either package except the explicit
  `IMPORTERS` allowlist (Manager ruling M5): WP3a's table declarations read the
  closed vocabularies their CHECKs constrain, the communications ingestion
  consumer maps publications onto the tables, and bootstrap wires the parser;
* provider vocabulary stays in the parser: the domain names no provider.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[2] / "src" / "my_pa"
DOMAIN = PACKAGE / "domain" / "communications"
INFRASTRUCTURE = PACKAGE / "infrastructure" / "communications"
DOMAIN_NAME = "my_pa.domain.communications"
INFRASTRUCTURE_NAME = "my_pa.infrastructure.communications"

#: Standard-library modules that would let pure code do IO.
IO_MODULES = frozenset(
    {"os", "io", "pathlib", "shutil", "socket", "subprocess", "urllib", "http", "logging", "sys"}
)
#: Provider and producer vocabulary that belongs to the parser alone.
PROVIDER_WORDS = ("graph", "outlook", "receivedDateTime", "sentDateTime", "emailAddress", "procore")
#: Exact string values a domain module may carry although they are provider
#: words, each because a ruling names it as published vocabulary. WP-MS2: the
#: status basis `outlook` (operator decisions 1, ruling Q8) is the one; its
#: member, class and function names stay neutral (`StatusBasis.MAIL_CLIENT`).
RULED_PROVIDER_VALUES = {"mail_status.py": frozenset({"outlook"})}


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def _modules(root: Path) -> list[Path]:
    return sorted(root.rglob("*.py"))


def test_the_slice_exists() -> None:
    assert len(_modules(DOMAIN)) >= 7
    assert len(_modules(INFRASTRUCTURE)) >= 3


@pytest.mark.parametrize("path", _modules(DOMAIN), ids=lambda p: p.name)
def test_domain_imports_only_stdlib_and_itself_and_does_no_io(path: Path) -> None:
    for name in _imports(path):
        root = name.split(".")[0]
        if root == "my_pa":
            assert name.startswith(DOMAIN_NAME), name
        else:
            assert root in sys.stdlib_module_names, name
            assert root not in IO_MODULES, name


@pytest.mark.parametrize("path", _modules(DOMAIN), ids=lambda p: p.name)
def test_domain_names_no_provider(path: Path) -> None:
    """No identifier or string literal in the domain carries provider vocabulary."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    words: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            words.append(node.value)
        elif isinstance(node, ast.Name):
            words.append(node.id)
        elif isinstance(node, ast.Attribute):
            words.append(node.attr)
    for word in PROVIDER_WORDS:
        pattern = re.compile(rf"(?<![a-z]){word}(?![a-z])", re.I)
        allowed = RULED_PROVIDER_VALUES.get(path.name, frozenset())
        assert not any(pattern.search(w) and w not in allowed for w in words), (path.name, word)


@pytest.mark.parametrize("path", _modules(INFRASTRUCTURE), ids=lambda p: p.name)
def test_infrastructure_imports_only_stdlib_and_the_slice(path: Path) -> None:
    for name in _imports(path):
        root = name.split(".")[0]
        if root == "my_pa":
            assert name.startswith((DOMAIN_NAME, INFRASTRUCTURE_NAME)), name
        else:
            assert root in sys.stdlib_module_names, name


#: The modules outside the slice that may import it (Manager ruling M5), each
#: with its reason. Exact: an importer added elsewhere fails, and an entry that
#: stops importing must be removed.
IMPORTERS = {
    # WP3a: the communications tables derive their closed-vocabulary CHECKs
    # from the domain enums (the `_one_of` convention).
    "infrastructure/persistence/tables.py",
    # WP3a-I2: the communications consumer of the ingestion lifecycle maps a
    # parsed publication onto the communications tables and reads coverage.
    "application/communications_ingest.py",
    # SCI-EB research corrections: the port and its adapter answer a batch's
    # clocks as the slice's own value (`SnapshotClocks`), and the export
    # comparison puts stored messages beside a parsed publication.
    "contracts/ports.py",
    "infrastructure/persistence/ingestion.py",
    "application/communications_exports.py",
    # SCI-EB: the data check before the briefing summarizes the mail's coverage.
    "application/daily_start.py",
    # WP3a-I2: the composition root injects the WP1 parser into that consumer.
    "bootstrap/communications_ingest.py",
    # WP4-S3: the rederive re-derives stored messages to the current search
    # text and identifier versions (rulings D2, D3).
    "application/communications_rederive.py",
    # WP4-S4: the communications reads normalize identifier queries, parse the
    # quoted phrases, compute coverage and encode the grant-bound cursor.
    "application/communications_search.py",
    # WP5-S2: the Meeting context inputs extract identifiers from a Meeting's
    # own text with the versioned extractor (design section 3.4, ruling D4).
    "domain/meeting/context.py",
    # WP5-S3: the Meeting context assembly keys attendees with the C9 bridge,
    # summarizes coverage and maps the matched identifiers.
    "application/meeting_context.py",
    # WP5-S6: `measure-context` keys its in-memory probe attendees, bridges
    # them and writes their identifiers in a surface form the extractor reads.
    "application/meeting_context_measure.py",
    # WP-RMNB: the notebook skip rule compares attendee emails with the owner's
    # address set through `address_match_key` (operator answer Q2).
    "application/meeting_notebook_delivery.py",
    # MPI-DDEP D3 R02B: the editions apply the same attendee rule the same way.
    "application/meeting_notebook_editions.py",
    # MPI-DDEP 08: a mail of which only a part is stored is no whole source for the
    # researchers; the reader of their list knows it by the slice's own flag.
    "infrastructure/persistence/reading_sources.py",
    # WP-MS1: the operator aggregate counts signal rows by the contract's
    # last-verb names and the signal pass version.
    "infrastructure/persistence/communications.py",
    # WP-MS2: the status recompute runs the pure `mail_status_v1` over the
    # stored facts and writes its output to the status tables.
    "application/communications_status.py",
    # WP-MS3: the override writes check the settable statuses and the reason
    # bound of `mail_status_v1` (D0 section 6); the commands read them from here.
    "application/communications_status_overrides.py",
    # WP-LMR-1: the vector index cleans mail with the same quoted-chain cut the
    # search text uses (`strip_quoted_chain`), so the two never disagree.
    "domain/search/semantic_sources.py",
    # PREPLOOP WP3: the prep planner reads a Meeting's prior occurrences with
    # the versioned identifier extractor (as the Meeting context does) and keys
    # the owner's addresses through `address_match_key` (as the notebook does).
    "domain/meeting/prep_plan.py",
    "application/meeting_prep.py",
    # PREPLOOP WP5: a lesson's attendee-set scope keys the owner's addresses
    # through `address_match_key`, exactly as the planner does, so the scope a
    # lesson is derived under is the scope the planner looks it up under.
    "application/prep_lessons.py",
}


def _importers(package: Path) -> set[str]:
    return {
        str(path.relative_to(package))
        for path in _modules(package)
        if DOMAIN not in path.parents
        and INFRASTRUCTURE not in path.parents
        and any(n.startswith((DOMAIN_NAME, INFRASTRUCTURE_NAME)) for n in _imports(path))
    }


def test_only_the_allowlisted_modules_import_the_slice() -> None:
    assert _importers(PACKAGE) == IMPORTERS


def test_a_module_outside_the_allowlist_that_imports_the_slice_is_caught(tmp_path: Path) -> None:
    """Prove-red for the allowlist: a planted importer is reported, not absorbed."""
    planted = tmp_path / "application" / "planted.py"
    planted.parent.mkdir(parents=True)
    planted.write_text(f"from {DOMAIN_NAME}.model import Dialect\n", encoding="utf-8")
    assert _importers(tmp_path) == {"application/planted.py"}
