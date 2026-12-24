"""Text-shaped files and content sniffing (WP-PDI-25).

* `markup` -- `.json`, `.xml`, `.url`: decoded as text (`extraction.decode_text`)
  and packed by lines exactly as `.txt` is (`lines A-B`). Nothing is parsed,
  validated, resolved or fetched (an XML entity, a URL is text).
* `html` -- `.html`, `.htm`: decoded by its mark, as UTF-8, or by the charset it
  declares (`charsets.decoded_html`; one unknown here or that does not fit is a
  gap, and the text is read as `.txt` is), tags dropped (`richtext.html_text`; no
  script or style content), packed by lines. WP-NIX-6: a file over
  `STREAM_HTML_BYTES` (a "viewer" page that is almost all embedded script) is
  streamed instead: its codec read from its head (`charsets.streamed_html_codec`),
  decoded incrementally, script and style bodies skipped as they stream
  (`richtext.html_text_streamed`), so it is never held whole.
* `sniff` -- every other suffix that is not deliberately unsupported: the bytes
  decide. Text (`sniff_text`: decodable, and at most 1% control characters in
  its first 1 MiB) is read as text; anything else is `unsupported`
  `binary_unrecognised`. No folder or path rule: only the bytes.
"""

from __future__ import annotations

import codecs
from collections.abc import Iterator
from pathlib import Path
from typing import Final

from my_pa.domain.project_documents.extraction import (
    BINARY_UNRECOGNISED,
    EXTRACTORS,
    ExtractionLimits,
    ExtractionResult,
    JobStatus,
    UndecodableError,
    UnitCollector,
    decode_text,
    partial_reason,
)
from my_pa.infrastructure.document_extraction import heartbeat
from my_pa.infrastructure.document_extraction.charsets import (
    UNDECODABLE,
    decoded_html,
    streamed_html_codec,
)
from my_pa.infrastructure.document_extraction.richtext import html_text, html_text_streamed
from my_pa.infrastructure.document_extraction.textfiles import pack_lines

__all__ = ["STREAM_HTML_BYTES", "extract_html", "extract_markup", "extract_sniffed", "sniff_text"]

_SAMPLE: Final = 1024 * 1024
#: WP-NIX-6: an HTML file larger than this is streamed (module docstring).
STREAM_HTML_BYTES: Final = 64 * 1024 * 1024
_STREAM_CHUNK: Final = 4 * 1024 * 1024
#: The most control characters (other than tab, line feed, carriage return and
#: form feed) per character of the sample a sniffed text may hold.
_CONTROL_SHARE: Final = 0.01
_ALLOWED: Final = frozenset("\t\n\r\f")


def sniff_text(data: bytes) -> str | None:
    """`data` decoded when it is text (module docstring), else `None`."""
    try:
        text, encoding = decode_text(data)
    except UndecodableError:
        return None
    sample = text[:_SAMPLE]
    controls = sum(
        1
        for character in sample
        if (ord(character) < 0x20 and character not in _ALLOWED)
        or ord(character) == 0x7F
        or (encoding == "latin-1" and 0x80 <= ord(character) < 0xA0)
    )
    if sample and controls > _CONTROL_SHARE * len(sample):
        return None
    return text


def _lines(
    text: str,
    method: str,
    limits: ExtractionLimits,
    window: tuple[int, int] | None,
    gaps: tuple[str, ...] = (),
) -> ExtractionResult:
    collector = UnitCollector.of(limits, window, heartbeat.beat)
    total, inspected = pack_lines(collector, text, method)
    more = collector.more
    return ExtractionResult(
        status=JobStatus.PARTIAL if more or gaps else JobStatus.STAGED,
        reason=partial_reason(gaps, more=more),
        units=tuple(collector.units),
        total_units=total,
        inspected_units=inspected,
        gaps=gaps,
        retry=more,
        done_through=collector.done_through,
    )


def extract_markup(
    path: Path, limits: ExtractionLimits, window: tuple[int, int] | None = None
) -> ExtractionResult:
    try:
        text, _encoding = decode_text(path.read_bytes())
    except UndecodableError as error:
        return ExtractionResult(JobStatus.FAILED, str(error))
    return _lines(text, EXTRACTORS["markup"].method, limits, window)


def _streamed_html(
    path: Path, limits: ExtractionLimits, window: tuple[int, int] | None
) -> ExtractionResult:
    problems: list[str] = []
    with path.open("rb") as handle:
        codec = streamed_html_codec(handle.read(_SAMPLE), problems)
        handle.seek(0)
        decoder = codecs.getincrementaldecoder(codec)(errors="replace")
        replaced = [False]

        def pieces() -> Iterator[str]:
            while chunk := handle.read(_STREAM_CHUNK):
                heartbeat.beat()
                text = decoder.decode(chunk)
                replaced[0] = replaced[0] or "\ufffd" in text
                yield text
            yield decoder.decode(b"", final=True)

        text = html_text_streamed(pieces())
    if replaced[0]:
        problems.append(UNDECODABLE)
    gaps = tuple(f"document: {problem}" for problem in dict.fromkeys(problems))
    return _lines(text, EXTRACTORS["html"].method, limits, window, gaps)


def extract_html(
    path: Path, limits: ExtractionLimits, window: tuple[int, int] | None = None
) -> ExtractionResult:
    if path.stat().st_size > STREAM_HTML_BYTES:
        return _streamed_html(path, limits, window)
    data = path.read_bytes()
    problems: list[str] = []
    try:
        # A NUL is UTF-16 or -32 with its mark, or no text at all.
        text = None if b"\x00" in data else decoded_html(data, None, problems)
        if text is None:
            text, _encoding = decode_text(data)
    except UndecodableError as error:
        return ExtractionResult(JobStatus.FAILED, str(error))
    gaps = tuple(f"document: {problem}" for problem in dict.fromkeys(problems))
    return _lines(html_text(text), EXTRACTORS["html"].method, limits, window, gaps)


def extract_sniffed(
    path: Path, limits: ExtractionLimits, window: tuple[int, int] | None = None
) -> ExtractionResult:
    with path.open("rb") as handle:
        head = handle.read(_SAMPLE)
    # A binary file is told from its head, never read whole. A head cut at the
    # sample's size may end inside a character of up to four bytes.
    cuts = range(4) if len(head) == _SAMPLE else range(1)
    is_text = any(sniff_text(head[: len(head) - cut]) is not None for cut in cuts)
    text = sniff_text(path.read_bytes()) if is_text else None
    if text is None:
        return ExtractionResult(JobStatus.UNSUPPORTED, BINARY_UNRECOGNISED)
    return _lines(text, EXTRACTORS["sniff"].method, limits, window)
