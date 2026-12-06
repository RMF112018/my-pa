"""WP-SUS-2 replay harness: score one run's standup signals against the next export.

Offline and read-only: two tracking-list CSV exports and one run's signals in, one
JSON document of counts out; no database, no workspace, no network, no model.

- `BEFORE.csv` is the export the run read (the list as it stood at the standup);
- `AFTER.csv` is the next export (what the team actually wrote afterwards);
- `SIGNALS.json` is the run's signals, as `python -m my_pa.bootstrap.standup_signals
  export MEETING_ID` prints them (an object with a `signals` list, or the list).

    PYTHONPATH=src .venv/bin/python scripts/standup_signal_replay.py \
        BEFORE.csv AFTER.csv SIGNALS.json

It reports, over the items live in `BEFORE` (not closed):

- `changed_items`: items the team changed (status, update, blocker, project, title or
  member) between the two exports; `changed_with_signal`: those with an
  `item_update` signal; `changed_with_matching_status`: those whose status changed
  and whose signal's `suggested_status` is the status the team set;
- `status_hint_precision`: of `item_update` signals with a `suggested_status` that
  differs from the item's status in `BEFORE`, the share whose item reached it in
  `AFTER` (`null` with none);
- `unaddressed_false_rate`: of `unaddressed` signals, the share whose item the team
  did change (`null` with none);
- `new_items_drafted` and `items_added` (keys in `AFTER` only), for scale.

It never prints a key, a title or any drafted text: counts and rates only. Exit `0`,
or `2` when an input cannot be read or parsed.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from my_pa.domain.meeting.standup_diff import ChangeKind, diff_items
from my_pa.domain.meeting.standup_list import (
    MAX_EXPORT_BYTES,
    StandupStatus,
    parse_standup_csv,
)

#: The change kinds that mean the team acted on an existing item.
_ACTED: frozenset[ChangeKind] = frozenset(
    {
        ChangeKind.CLOSED,
        ChangeKind.REOPENED,
        ChangeKind.STATUS_CHANGED,
        ChangeKind.UPDATE_CHANGED,
        ChangeKind.BLOCKER_CHANGED,
        ChangeKind.PROJECT_CHANGED,
        ChangeKind.TITLE_CHANGED,
        ChangeKind.MEMBER_CHANGED,
    }
)


def _rate(hits: int, total: int) -> float | None:
    return round(hits / total, 4) if total else None


def report(
    before: bytes, after: bytes, signals: Sequence[Mapping[str, object]]
) -> dict[str, object]:
    """The harness's document for two exports' bytes and one run's signals."""
    earlier, later = parse_standup_csv(before).items, parse_standup_csv(after).items
    live = {item.item_key: item for item in earlier if item.status is not StandupStatus.CLOSED}
    final = {item.item_key: item for item in later}
    diff = diff_items(earlier, later)
    changed = {
        change.item_key
        for change in diff.changes
        if change.item_key in live and change.kinds & _ACTED
    }
    updates = {
        str(signal["item_key"]): signal
        for signal in signals
        if signal.get("signal_kind") == "item_update" and signal.get("item_key") is not None
    }
    unaddressed = {
        str(signal["item_key"])
        for signal in signals
        if signal.get("signal_kind") == "unaddressed" and signal.get("item_key") is not None
    }
    with_signal = changed & set(updates)
    matching = 0
    hinted = 0
    hinted_right = 0
    for key, signal in updates.items():
        hint = signal.get("suggested_status")
        item = live.get(key)
        if not isinstance(hint, str) or item is None or hint == item.status.value:
            continue
        hinted += 1
        reached = final.get(key)
        if reached is not None and reached.status.value == hint:
            hinted_right += 1
            if key in changed:
                matching += 1
    unaddressed_live = unaddressed & set(live)
    return {
        "live_items": len(live),
        "changed_items": len(changed),
        "changed_with_signal": len(with_signal),
        "changed_with_matching_status": matching,
        "item_update_signals": len(updates),
        "status_hints": hinted,
        "status_hint_precision": _rate(hinted_right, hinted),
        "unaddressed_signals": len(unaddressed_live),
        "unaddressed_false_rate": _rate(len(unaddressed_live & changed), len(unaddressed_live)),
        "new_items_drafted": sum(1 for s in signals if s.get("signal_kind") == "new_item"),
        "items_added": len(diff.keys_of(ChangeKind.ADDED)),
    }


def _signals(document: object) -> list[Mapping[str, object]]:
    found = document.get("signals") if isinstance(document, Mapping) else document
    if not isinstance(found, list) or not all(isinstance(s, Mapping) for s in found):
        raise ValueError("signals")
    return found


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("before", type=Path)
    parser.add_argument("after", type=Path)
    parser.add_argument("signals", type=Path)
    args = parser.parse_args(argv)
    try:
        sides = [path.read_bytes() for path in (args.before, args.after)]
        signals = _signals(json.loads(args.signals.read_text(encoding="utf-8")))
    except OSError as error:
        print(f"unreadable: {error.strerror}", file=sys.stderr)
        return 2
    except ValueError:
        print("unparseable_signals", file=sys.stderr)
        return 2
    if any(len(side) > MAX_EXPORT_BYTES for side in sides):
        print("too_large", file=sys.stderr)
        return 2
    print(json.dumps(report(sides[0], sides[1], signals), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":  # pragma: no cover - the command line
    raise SystemExit(main())
