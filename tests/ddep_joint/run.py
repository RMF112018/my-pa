"""MPI-DDEP 07: take the workers' returns for one pair of packets through the isolated stage.

    PYTHONPATH=src:. python -m tests.ddep_joint.run --database-url URL --packets FOLDER \
        --initial M1 --return FOLDER [--restates FOLDER] \
        [--refresh N2 [--refresh-return FOLDER]] --out FOLDER

`URL` names a local, throwaway, migrated and empty database. A return folder holds RETURN.json
and, where there is one, PREP.md. `--restates` names the first return of the same worker, when
the given one is its restatement. Without `--refresh-return` it writes what the refresh worker
gets besides its packet: REQUEST.json, EARLIER_PREP.md and EARLIER_RECEIPT.json. The first prep
is replayed for the refresh; the same bytes give the same request.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from my_pa.application.joint_research import digest, stored
from my_pa.domain.meeting.notebook_edition import EditionPhase
from tests.ddep_joint.packets import Packet
from tests.ddep_joint.stage import Done, Stage, evidence_document


def _files(folder: Path) -> tuple[bytes, bytes | None]:
    prep = folder / "PREP.md"
    return (folder / "RETURN.json").read_bytes(), prep.read_bytes() if prep.is_file() else None


def _take(
    stage: Stage, packet: Packet, folder: Path, out: Path, before: Path | None = None
) -> Done:
    answer, body = _files(folder)
    done = stage.run(packet, answer, body, _files(before) if before else None)
    stage.save(done, out / packet.packet_id, body)
    print(packet.packet_id, done.outcome, *done.reasons)
    return done


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--packets", type=Path, required=True)
    parser.add_argument("--initial", required=True)
    parser.add_argument("--return", dest="first", type=Path, required=True)
    parser.add_argument("--restates", type=Path)
    parser.add_argument("--refresh")
    parser.add_argument("--refresh-return", type=Path)
    parser.add_argument(
        "--as-frozen",
        action="store_true",
        help="store the first prep as it was when the refresh was asked for",
    )
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    out: Path = args.out
    out.mkdir(parents=True)
    first = Packet.load(args.packets / args.initial)
    stage = Stage(args.database_url, out / "files", first, as_frozen=args.as_frozen)
    stage.historical = args.as_frozen  # those runs have no receipts, and are written no more
    done = _take(stage, first, args.first, out, args.restates)
    if args.refresh and done.outcome == "verified":
        again = Packet.load(args.packets / args.refresh)
        if again.document["paired_initial_packet"] != first.packet_id:
            parser.error("the refresh of another packet")
        if args.refresh_return:
            _take(stage, again, args.refresh_return, out)
        else:
            assert done.evidence is not None
            request, given = stage.request(again), out / f"{again.packet_id}-input"
            given.mkdir()
            (given / "REQUEST.json").write_bytes(stored(request))
            (given / "REQUEST.sha256").write_text(digest(request) + "\n")
            (given / "EARLIER_PREP.md").write_text(stage.stored_brief())
            receipt = {"prior_prep": request["binding"]["prior_prep"],
                       "sources": evidence_document(done.evidence)["receipts"]}  # fmt: skip
            (given / "EARLIER_RECEIPT.json").write_text(json.dumps(receipt, indent=1) + "\n")
    for phase in EditionPhase:
        pdf = stage.pdf(phase)
        if pdf is not None:
            (out / f"notebook.{phase.value}.pdf").write_bytes(pdf)
            print(phase.value, len(pdf), hashlib.sha256(pdf).hexdigest())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
