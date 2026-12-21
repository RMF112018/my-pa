"""WP-PDI-25: synthetic documents for the extended-format readers (never real files).

Everything here is generated: an OLE compound-file writer (MS-CFB version 3,
with a mini stream) to build `.msg` files, a BIFF12 writer for `.xlsb`
workbooks, P6 `.xer` text, MPXJ-shaped JSON, and small helpers. No document,
name or value comes from a real project.
"""

from __future__ import annotations

import io
import json
import struct
import zipfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Final

_SECTOR: Final = 512
_MINI: Final = 64
_CUTOFF: Final = 4096
_FREE: Final = 0xFFFFFFFF
_END: Final = 0xFFFFFFFE
_FAT_SECTOR: Final = 0xFFFFFFFD
_NONE: Final = 0xFFFFFFFF


def ole_file(streams: Mapping[str, bytes]) -> bytes:
    """An OLE compound file holding `streams` (`"storage/sub/stream"` paths)."""
    storages: dict[tuple[str, ...], list[tuple[str, ...]]] = {(): []}
    for path in streams:
        parts = tuple(path.split("/"))
        for depth in range(1, len(parts)):
            parent, node = parts[: depth - 1], parts[:depth]
            if node not in storages:
                storages[node] = []
                storages[parent].append(node)
        storages[parts[:-1]].append(parts)
    order: list[tuple[str, ...]] = [()]
    for node in sorted(set(storages) | {tuple(p.split("/")) for p in streams}):
        if node != ():
            order.append(node)
    index = {node: number for number, node in enumerate(order)}

    mini = bytearray()
    mini_fat: list[int] = []
    big: list[tuple[tuple[str, ...], bytes]] = []
    starts: dict[tuple[str, ...], tuple[int, int]] = {}
    for path, data in streams.items():
        node = tuple(path.split("/"))
        if len(data) < _CUTOFF:
            first = len(mini) // _MINI
            count = max(1, -(-len(data) // _MINI)) if data else 0
            mini.extend(data.ljust(count * _MINI, b"\x00"))
            for k in range(count):
                mini_fat.append(first + k + 1 if k < count - 1 else _END)
            starts[node] = (first if count else _END, len(data))
        else:
            big.append((node, data))

    sectors: list[bytes] = []
    chains: list[int] = []

    def allocate(data: bytes) -> int:
        if not data:
            return _END
        count = -(-len(data) // _SECTOR)
        first = len(sectors)
        padded = data.ljust(count * _SECTOR, b"\x00")
        for k in range(count):
            sectors.append(padded[k * _SECTOR : (k + 1) * _SECTOR])
            chains.append(first + k + 1 if k < count - 1 else _END)
        return first

    for node, data in big:
        starts[node] = (allocate(data), len(data))
    mini_start = allocate(bytes(mini))
    mini_fat_bytes = b"".join(struct.pack("<I", v) for v in mini_fat)
    mini_fat_start = allocate(mini_fat_bytes) if mini_fat else _END
    mini_fat_count = -(-len(mini_fat_bytes) // _SECTOR) if mini_fat else 0

    def entry(node: tuple[str, ...]) -> bytes:
        name = "Root Entry" if node == () else node[-1]
        encoded = name.encode("utf-16-le") + b"\x00\x00"
        kind = 5 if node == () else (1 if node in storages else 2)
        children = sorted(storages.get(node, []))
        child = index[children[0]] if children else _NONE
        parent = node[:-1]
        siblings = sorted(storages.get(parent, [])) if node != () else []
        right = _NONE
        if node in siblings:
            position = siblings.index(node)
            if position + 1 < len(siblings):
                right = index[siblings[position + 1]]
        if node == ():
            start, size = mini_start, len(mini)
        elif kind == 2:
            start, size = starts[node]
        else:
            start, size = 0, 0
        return (
            encoded.ljust(64, b"\x00")
            + struct.pack("<HBB", len(encoded), kind, 1)
            + struct.pack("<III", _NONE, right, child)
            + b"\x00" * 16
            + struct.pack("<I", 0)
            + b"\x00" * 16
            + struct.pack("<IQ", start, size)
        )

    directory = b"".join(entry(node) for node in order)
    directory_start = allocate(directory.ljust(-(-len(directory) // _SECTOR) * _SECTOR, b"\x00"))
    fat_count = 1
    while fat_count * (_SECTOR // 4) < len(sectors) + fat_count:
        fat_count += 1
    fat_first = len(sectors)
    fat = [*chains, *([_FAT_SECTOR] * fat_count)]
    fat.extend([_FREE] * (fat_count * (_SECTOR // 4) - len(fat)))
    fat_bytes = b"".join(struct.pack("<I", v) for v in fat)
    for k in range(fat_count):
        sectors.append(fat_bytes[k * _SECTOR : (k + 1) * _SECTOR])
    difat = [fat_first + k for k in range(fat_count)] + [_FREE] * (109 - fat_count)
    header = (
        b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
        + b"\x00" * 16
        + struct.pack("<HHHHH", 0x3E, 3, 0xFFFE, 9, 6)
        + b"\x00" * 6
        + struct.pack("<IIII", 0, fat_count, directory_start, 0)
        + struct.pack("<IIIII", _CUTOFF, mini_fat_start, mini_fat_count, _END, 0)
        + b"".join(struct.pack("<I", v) for v in difat)
    )
    return header + b"".join(sectors)


# --- .msg --------------------------------------------------------------------------------


def _unicode(prop: int, value: str) -> tuple[str, bytes]:
    return f"__substg1.0_{prop:04X}001F", value.encode("utf-16-le")


def _binary(prop: int, value: bytes) -> tuple[str, bytes]:
    return f"__substg1.0_{prop:04X}0102", value


def _filetime(moment: datetime) -> int:
    return int((moment - datetime(1601, 1, 1, tzinfo=UTC)).total_seconds() * 10_000_000)


def _properties(header: int, fixed: Sequence[tuple[int, int, int]]) -> bytes:
    body = b"".join(
        struct.pack("<HHI", kind, prop, 6) + struct.pack("<Q", value & 0xFFFFFFFFFFFFFFFF)
        for kind, prop, value in fixed
    )
    return b"\x00" * header + body


def message_streams(
    *,
    subject: str = "Synthetic coordination note",
    sender: str = "Sample Sender",
    sender_email: str = "sender@example.invalid",
    to: str = "Sample Recipient",
    cc: str | None = None,
    body: str | None = "Line one of a synthetic body.\nLine two.",
    html: str | None = None,
    rtf: bytes | None = None,
    message_class: str = "IPM.Note",
    sent: datetime = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
    attachments: Sequence[tuple[str, bytes] | tuple[str, Mapping[str, bytes]]] = (),
    header: int = 32,
    prefix: str = "",
    codepage: int | None = None,
    internet_cpid: int | None = None,
) -> dict[str, bytes]:
    """The streams of one message; an attachment of `(name, streams)` is an attached message."""
    streams: dict[str, bytes] = {}

    def put(item: tuple[str, bytes]) -> None:
        streams[prefix + item[0]] = item[1]

    put(_unicode(0x0037, subject))
    put(_unicode(0x0C1A, sender))
    put(_unicode(0x5D01, sender_email))
    put(_unicode(0x0E04, to))
    put(_unicode(0x001A, message_class))
    if cc:
        put(_unicode(0x0E03, cc))
    if body is not None:
        put(_unicode(0x1000, body))
    if html is not None:
        put(_binary(0x1013, html.encode("utf-8")))
    if rtf is not None:
        put(_binary(0x1009, rtf))
    streams[prefix + "__properties_version1.0"] = _properties(
        header,
        [
            (0x0040, 0x0039, _filetime(sent)),
            *([] if codepage is None else [(0x0003, 0x3FFD, codepage)]),
            *([] if internet_cpid is None else [(0x0003, 0x3FDE, internet_cpid)]),
        ],
    )
    for number, (name, content) in enumerate(attachments):
        place = f"{prefix}__attach_version1.0_#{number:08X}/"
        streams[place + "__substg1.0_3707001F"] = name.encode("utf-16-le")
        if isinstance(content, bytes):
            streams[place + "__substg1.0_37010102"] = content
            streams[place + "__properties_version1.0"] = _properties(8, [(0x0003, 0x3705, 1)])
        else:
            streams[place + "__properties_version1.0"] = _properties(8, [(0x0003, 0x3705, 5)])
            for inner, data in content.items():
                streams[place + "__substg1.0_3701000D/" + inner] = data
    return streams


def msg_bytes(**fields: object) -> bytes:
    return ole_file(message_streams(**fields))  # type: ignore[arg-type]


def embedded(**fields: object) -> dict[str, bytes]:
    """An attached message's streams (24-byte properties header)."""
    return message_streams(header=24, **fields)  # type: ignore[arg-type]


def compressed_rtf_uncompressed(rtf: bytes) -> bytes:
    """`PR_RTF_COMPRESSED` in its uncompressed ("MELA") form."""
    return struct.pack("<IIII", len(rtf) + 12, len(rtf), 0x414C454D, 0) + rtf


def compressed_rtf_lzfu(literal: bytes) -> bytes:
    """A valid LZFu stream of `literal` bytes only (no back-references), then its end marker."""
    out = bytearray()
    data = list(literal)
    position = 207 + len(literal)
    while data:
        chunk, data = data[:8], data[8:]
        out.append(0)
        out.extend(chunk)
    # The end: a reference to the current write position.
    out.append(1)
    out.extend((((position % 4096) << 4) & 0xFFFF).to_bytes(2, "big"))
    return struct.pack("<IIII", len(out) + 12, len(literal), 0x75465A4C, 0) + bytes(out)


# --- .xlsb -------------------------------------------------------------------------------


def _record(record: int, payload: bytes) -> bytes:
    # A record id is stored as its own little-endian bytes (each but the last
    # carries the high bit already); the length is a 7-bit varint.
    out = bytearray(record.to_bytes(1 if record < 0x80 else 2, "little"))
    length = len(payload)
    while True:
        byte = length & 0x7F
        length >>= 7
        out.append(byte | (0x80 if length else 0))
        if not length:
            break
    return bytes(out) + payload


def _wide(text: str) -> bytes:
    return struct.pack("<I", len(text)) + text.encode("utf-16-le")


_RELS: Final = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def xlsb_bytes(sheets: Mapping[str, Sequence[Sequence[object]]], *, vba: bool = False) -> bytes:
    """A binary workbook: per sheet, rows of cells (str via shared strings, numbers, bools)."""
    strings: list[str] = []
    workbook = bytearray(_record(0x0183, b"") + _record(0x018F, b""))
    rels = [
        f'<Relationship Id="rId{n}" Type="{_RELS}/worksheet" Target="worksheets/sheet{n}.bin"/>'
        for n in range(1, len(sheets) + 1)
    ]
    rels.append(
        f'<Relationship Id="rIdS" Type="{_RELS}/sharedStrings" Target="sharedStrings.bin"/>'
    )
    parts: dict[str, bytes] = {}
    for number, (name, rows) in enumerate(sheets.items(), start=1):
        workbook += _record(
            0x019C, struct.pack("<II", 0, number) + _wide(f"rId{number}") + _wide(name)
        )
        sheet = bytearray(_record(0x0181, b"") + _record(0x0191, b""))
        for r, row in enumerate(rows):
            sheet += _record(0x0000, struct.pack("<I", r) + b"\x00" * 21)
            for c, value in enumerate(row):
                if value is None:
                    continue
                head = struct.pack("<II", c, 0)
                if isinstance(value, bool):
                    sheet += _record(0x0004, head + bytes([1 if value else 0]))
                elif isinstance(value, int | float):
                    sheet += _record(0x0005, head + struct.pack("<d", float(value)))
                else:
                    strings.append(str(value))
                    sheet += _record(0x0007, head + struct.pack("<I", len(strings) - 1))
        sheet += _record(0x0192, b"") + _record(0x0182, b"")
        parts[f"xl/worksheets/sheet{number}.bin"] = bytes(sheet)
    workbook += _record(0x0190, b"") + _record(0x0184, b"")
    shared = bytearray(_record(0x019F, struct.pack("<II", len(strings), len(strings))))
    for text in strings:
        shared += _record(0x0013, b"\x00" + _wide(text))
    shared += _record(0x01A0, b"")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.'
            'openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" '
            f'Type="{_RELS}/officeDocument" Target="xl/workbook.bin"/></Relationships>',
        )
        archive.writestr("xl/workbook.bin", bytes(workbook))
        archive.writestr(
            "xl/_rels/workbook.bin.rels",
            '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.'
            f'openxmlformats.org/package/2006/relationships">{"".join(rels)}</Relationships>',
        )
        archive.writestr("xl/sharedStrings.bin", bytes(shared))
        for name, data in parts.items():
            archive.writestr(name, data)
        if vba:
            archive.writestr("xl/vbaProject.bin", b"\xd0\xcf\x11\xe0 never executed")
    return buffer.getvalue()


# --- .zip --------------------------------------------------------------------------------


def zip_bytes(members: Mapping[str, bytes], *, compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return buffer.getvalue()


# --- .xer --------------------------------------------------------------------------------


def xer_text(activities: int = 3) -> bytes:
    rows = [
        "ERMHDR\t20.12\t2026-01-01\tProject\tsynthetic\tsynthetic\tdb\tProject Management\tUSD",
        "%T\tPROJECT",
        "%F\tproj_id\tproj_short_name\tplan_start_date",
        "%R\t1\tSYN-001\t2026-01-05 08:00",
        "%T\tPROJWBS",
        "%F\twbs_id\tproj_id\twbs_short_name\twbs_name\tparent_wbs_id",
        "%R\t10\t1\tA\tSynthetic Area\t",
        "%T\tTASK",
        "%F\ttask_id\tproj_id\twbs_id\ttask_code\ttask_name\tstatus_code\t"
        "target_start_date\ttarget_end_date",
    ]
    for n in range(1, activities + 1):
        rows.append(
            f"%R\t{100 + n}\t1\t10\tA{1000 + n}\tSynthetic activity {n}\tTK_NotStart\t"
            f"2026-02-{n:02d} 08:00\t2026-02-{n + 1:02d} 17:00"
        )
    rows += [
        "%T\tTASKPRED",
        "%F\ttask_pred_id\ttask_id\tpred_task_id\tproj_id\tpred_proj_id\tpred_type\tlag_hr_cnt",
        "%R\t1\t102\t101\t1\t1\tPR_FS\t0",
        "%E",
    ]
    return ("\r\n".join(rows) + "\r\n").encode("utf-8")


# --- MPXJ JSON ---------------------------------------------------------------------------


def mpxj_json(tasks: int = 2) -> bytes:
    document = {
        "property_values": {"project_title": "Synthetic schedule", "start_date": "2026-01-05"},
        "tasks": [
            {
                "unique_id": n,
                "id": n,
                "name": f"Synthetic task {n}",
                "start": f"2026-01-{n + 4:02d}T08:00:00.0",
                "finish": f"2026-01-{n + 5:02d}T17:00:00.0",
                "percent_complete": 0.0,
                **(
                    {
                        "predecessors": [
                            {"predecessor_task_unique_id": n - 1, "type": "FS", "lag": 0}
                        ]
                    }
                    if n > 1
                    else {}
                ),
            }
            for n in range(1, tasks + 1)
        ],
        "resources": [{"unique_id": 1, "name": "Synthetic crew"}],
        "assignments": [
            {"task_unique_id": 1, "resource_unique_id": 1, "units": 100, "work": "16.0h"}
        ],
        "calendars": [
            {
                "unique_id": 1,
                "name": "Synthetic week",
                "days": [{"day": "MONDAY", "hours": [{"from": "08:00", "to": "17:00"}]}],
                "exceptions": [{"from": "2026-01-19", "to": "2026-01-19"}],
            }
        ],
    }
    return json.dumps(document).encode("utf-8")
