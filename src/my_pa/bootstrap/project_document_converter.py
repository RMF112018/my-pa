"""The `pdi-converter` container's commands (WP-PDI-25 cycle 2).

    python -m my_pa.bootstrap.project_document_converter serve
    python -m my_pa.bootstrap.project_document_converter health
    python -m my_pa.bootstrap.project_document_converter check

`serve` is the conversion service (`infrastructure.document_extraction.convert_server`);
it exits 3 when the container is not provably without a network, and 4 when it
could not end what a conversion started (the container restarts, empty). `health` exits
0 when the service answers and does not refuse (`ready`, or `busy` with a job).
`check` proves the container's isolation to whoever deploys it: it lists the
interfaces and exits 0 only when the service would work here.

It reads no settings, no environment variable and no database: where things are
in the image is a default below, and a deployment changes none of it. Every line
printed is JSON with closed fields: no file name, content or exception text.
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import NoReturn

from my_pa.infrastructure.document_extraction import convert, network
from my_pa.infrastructure.document_extraction.convert_client import greeting
from my_pa.infrastructure.document_extraction.convert_server import (
    ConverterServer,
    NetworkPresentError,
)
from my_pa.infrastructure.document_extraction.descendants import Descendants, SurvivorsError
from my_pa.infrastructure.document_extraction.engines import (
    Engines,
    HeifTool,
    LibreOffice,
    MpxjTool,
)

__all__ = ["main"]

_REFUSED_EXIT = 3
_SURVIVORS_EXIT = 4


def _print(line: dict[str, object]) -> None:
    print(json.dumps(line, sort_keys=True), flush=True)


def _stop(_number: int, _frame: object) -> NoReturn:
    raise SystemExit(0)  # through every `finally`: the converter is killed, its files removed


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="project_document_converter", description=__doc__)
    parser.add_argument("command", choices=("serve", "health", "check"))
    parser.add_argument("--socket", default="/run/my-pa/pdi-converter/converter.sock")
    parser.add_argument("--work", default="/work")
    parser.add_argument("--java", default="/opt/my-pa/tools/jre/bin/java")
    parser.add_argument("--mpxj-lib", default="/opt/my-pa/tools/mpxj/lib")
    parser.add_argument("--soffice", default="soffice")
    parser.add_argument("--heif-convert", default="heif-convert")
    return parser


def _check() -> int:
    reason = network.refusal()
    try:
        found: list[str] | None = network.interfaces()
    except (OSError, ValueError):
        found = None
    _print({"event": "pdi_converter.check", "interfaces": found, "refusal": reason})
    return 0 if reason is None else 1


def _health(socket: str) -> int:
    found = greeting(socket)
    state = "absent" if found is None else found[0]
    _print({"event": "pdi_converter.health", "state": state})
    return 0 if state in (convert.READY, convert.BUSY) else 1


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "check":
        return _check()
    if args.command == "health":
        return _health(args.socket)
    signal.signal(signal.SIGTERM, _stop)
    engines = Engines(
        MpxjTool(args.java, args.mpxj_lib), LibreOffice(args.soffice), HeifTool(args.heif_convert)
    )
    try:
        ConverterServer(
            Path(args.socket), Path(args.work), engines, log=_print, descendants=Descendants()
        ).serve()
    except NetworkPresentError:
        return _REFUSED_EXIT
    except SurvivorsError:
        return _SURVIVORS_EXIT
    return 0


if __name__ == "__main__":
    sys.exit(main())
