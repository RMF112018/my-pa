"""The fictional 60-item list: its three sources and its structured record, read independently.

`observed` stands for the reader: it opens the files and takes the digest of the bytes and of
each passage that it finds. Nothing in it comes from the brief.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from my_pa.application.brief_items import ItemCheck, check_items
from my_pa.application.joint_research import Evidence, SourceReceipt
from my_pa.application.open_items import OpenItems, Passages, admitted_items

FOLDER = Path(__file__).parents[1] / "fixtures" / "notebook_codes" / "ncs_r02"
RECORD = ("SRC-LIST", "rev 1")
_VERSIONS = {"SRC-RFI": "rev 4", "SRC-MIN": "rev 2", "SRC-PER": "rev 7"}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def receipt(source: str, version: str, data: bytes, at: datetime) -> SourceReceipt:
    lines = [line for line in data.decode().splitlines() if ": " in line]
    places = {line.partition(": ")[0]: sha(line.encode()) for line in lines}
    return SourceReceipt(
        "PROJECT_CONTROLS", "fictional", source, version, sha(data), len(data), sha(data),
        source, "original", None, at, None, at + timedelta(minutes=1),
        tuple(places.items()) if source != RECORD[0] else (("items", sha(data)),),
        None if source == RECORD[0] else data.decode().partition(f", {version}")[0],
    )  # fmt: skip


def observed(cutoff: datetime, record: bytes | None = None) -> Evidence:
    at = cutoff - timedelta(days=1)
    found = [
        receipt(name, version, (FOLDER / f"{name}.txt").read_bytes(), at)
        for name, version in _VERSIONS.items()
    ]
    data = record or (FOLDER / "open-items.json").read_bytes()
    return Evidence("0" * 64, (*found, receipt(*RECORD, data, at)), ())


def no_items(cutoff: datetime) -> OpenItems:
    """A project whose register is there and has no open item."""
    record = b'{"schema": "open-items-v1", "items": []}'
    return admitted_items(record, *RECORD, observed(cutoff, record), cutoff, Passages({}, {}))


def held_to(
    body: str | bytes, items: OpenItems | None, zone: str, start: datetime, title: str = ""
) -> ItemCheck:
    """The check that every new brief gets, on the day of its Meeting."""
    data = body.encode() if isinstance(body, str) else body
    items = items or no_items(start)
    day = start.astimezone(ZoneInfo(zone)).date()
    return check_items(data, items, observed(items.cutoff), zone, day, title)


def passages(change: Mapping[tuple[str, str], str] | None = None) -> Passages:
    """What stands in the three files, and what they call themselves."""
    texts, titles = {}, {}
    for name, version in _VERSIONS.items():
        first, *lines = (FOLDER / f"{name}.txt").read_text().splitlines()
        key = f"{name}@{version}"
        titles[key] = first.partition(f", {version}")[0]
        texts.update({(key, line.partition(": ")[0]): line for line in lines if ": " in line})
    return Passages({**texts, **(change or {})}, titles)


def sixty(cutoff: datetime) -> OpenItems:
    record = (FOLDER / "open-items.json").read_bytes()
    return admitted_items(record, *RECORD, observed(cutoff), cutoff, passages())
