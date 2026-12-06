"""WP-SUS-1 eval harness: parse two standup tracking list exports and print their diff.

Offline and read-only: two CSV files in, one JSON document out; no database, no
workspace, no network. The same parser and diff the snapshot ingest uses
(`domain.meeting.standup_list`, `domain.meeting.standup_diff`), so a replay of
two real exports (for example 11/16 -> 12/4) is the ground truth the WP-SUS-2
quality gate scores drafted updates against.

    PYTHONPATH=src .venv/bin/python scripts/standup_snapshot_diff.py EARLIER.csv LATER.csv
    PYTHONPATH=src .venv/bin/python scripts/standup_snapshot_diff.py EARLIER.csv LATER.csv --keys

By default it prints counts only (rows, statuses, warning codes, change kinds);
`--keys` adds the item keys of each change kind. It never prints cell text.
Exit `0`, or `2` when a file cannot be read.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from my_pa.domain.meeting.standup_diff import ChangeKind, diff_items
from my_pa.domain.meeting.standup_list import MAX_EXPORT_BYTES, ParsedStandupList, parse_standup_csv


def _summary(parsed: ParsedStandupList) -> dict[str, object]:
    return {
        "rows_read": parsed.rows_read,
        "items": len(parsed.items),
        "rows_rejected": parsed.rows_rejected,
        "statuses": dict(sorted(Counter(item.status.value for item in parsed.items).items())),
        "warnings": dict(sorted(Counter(w.code.value for w in parsed.warnings).items())),
    }


def report(earlier: bytes, later: bytes, *, keys: bool = False) -> dict[str, object]:
    """The harness's document for two exports' bytes."""
    before, after = parse_standup_csv(earlier), parse_standup_csv(later)
    diff = diff_items(before.items, after.items)
    document: dict[str, object] = {
        "earlier": _summary(before),
        "later": _summary(after),
        "changes": dict(diff.counts),
    }
    if keys:
        document["keys"] = {kind.value: list(diff.keys_of(kind)) for kind in ChangeKind}
    return document


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("earlier", type=Path)
    parser.add_argument("later", type=Path)
    parser.add_argument("--keys", action="store_true", help="list the item keys per change kind")
    args = parser.parse_args(argv)
    try:
        sides = [path.read_bytes() for path in (args.earlier, args.later)]
    except OSError as error:
        print(f"unreadable: {error.strerror}", file=sys.stderr)
        return 2
    if any(len(side) > MAX_EXPORT_BYTES for side in sides):
        print("too_large", file=sys.stderr)
        return 2
    print(json.dumps(report(sides[0], sides[1], keys=args.keys), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover - the command line
    raise SystemExit(main())
