#!/usr/bin/env python3
"""Build the producer's kit: the daily brief's own modules, as one reproducible zip.

The scheduled producer has no checkout. It unpacks this kit in its sandbox, composes the
body from the synthesis projection, draws the notebook, and writes the manifest and READY
with the very code the worker will check them with. The kit holds the import closure of
`KIT_MODULES`, the producer's tool, the two DejaVu fonts when given, `KIT.json` (each
file's digest, the revision) and nothing else: no settings, no credential, no database or
cloud module.

    python scripts/build_daily_brief_kit.py --out kit.zip --fonts DIR
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import zipfile
from pathlib import Path
from typing import Final

ROOT: Final = Path(__file__).resolve().parents[1]
SOURCE: Final = ROOT / "src"
KIT_MODULES: Final = (
    "my_pa.domain.reports.content",
    "my_pa.domain.reports.daily_accountability",
    "my_pa.domain.reports.daily_brief",
    "my_pa.domain.reports.daily_brief_markdown",
    "my_pa.domain.reports.daily_brief_notebook",
    "my_pa.domain.reports.daily_carry_over",
    "my_pa.domain.reports.daily_notebook_check",
    "my_pa.infrastructure.meeting_notebooks.render",
)
TOOL: Final = ROOT / "scripts" / "daily_brief_producer.py"
FONTS: Final = ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf")
FORBIDDEN: Final = ("my_pa.bootstrap", "my_pa.application", "my_pa.infrastructure.persistence")


def _file(module: str) -> Path | None:
    base = SOURCE / Path(*module.split("."))
    for path in (base.with_suffix(".py"), base / "__init__.py"):
        if path.is_file():
            return path
    return None


def closure(modules: tuple[str, ...] = KIT_MODULES) -> dict[str, Path]:
    """Every `my_pa` module those import, with the packages above them."""
    found: dict[str, Path] = {}
    waiting = list(modules)
    while waiting:
        module = waiting.pop()
        path = _file(module)
        if module in found or path is None:
            continue
        found[module] = path
        if "." in module:
            waiting.append(module.rpartition(".")[0])
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                waiting += [name.name for name in node.names if name.name.startswith("my_pa")]
            elif isinstance(node, ast.ImportFrom) and (node.module or "").startswith("my_pa"):
                waiting += [str(node.module), *(f"{node.module}.{n.name}" for n in node.names)]
    return found


def build(out: Path, *, fonts: Path | None, revision: str) -> str:
    modules = closure()
    bad = sorted(name for name in modules if name.startswith(FORBIDDEN))
    if bad:
        raise SystemExit(f"the kit would hold {bad}")
    files = {str(p.relative_to(SOURCE)): p.read_bytes() for p in modules.values()}
    files[TOOL.name] = TOOL.read_bytes()
    if fonts is not None:
        files |= {f"fonts/{name}": (fonts / name).read_bytes() for name in FONTS}
    digests = {name: hashlib.sha256(data).hexdigest() for name, data in sorted(files.items())}
    said = json.dumps({"revision": revision, "files": digests}, indent=1, sort_keys=True) + "\n"
    files["KIT.json"] = said.encode()
    with zipfile.ZipFile(out, "x", zipfile.ZIP_DEFLATED) as archive:
        for name, data in sorted(files.items()):
            entry = zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o644 << 16
            archive.writestr(entry, data)
    return hashlib.sha256(out.read_bytes()).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--fonts", type=Path)
    parser.add_argument("--revision", default="unrecorded")
    args = parser.parse_args()
    print(build(args.out, fonts=args.fonts, revision=args.revision))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
