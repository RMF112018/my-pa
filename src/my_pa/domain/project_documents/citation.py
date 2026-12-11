"""User-facing citation strings for project-document reads (WP-PDI-3, operator ruling 2026-12-11).

Every hit and record a `project_documents.*` read returns carries a `citation`
string a client may show verbatim, beside (never instead of) the native id
fields:

* a document: ``[file: {webUrl}]`` from the safe canonical captured webUrl
  (`reads.safe_web_url`); without one, ``[{drive_id}/{item_id} | file_{name}]``;
* a passage: the same file citation plus its locator,
  ``[file: {webUrl} | {locator}]`` (or ``[{drive_id}/{item_id} | file_{name} |
  {locator}]``).

Inside a citation a literal ``\\`` is written ``\\\\`` first, then ``|`` is
``\\|`` and ``[`` / ``]`` are ``\\[`` / ``\\]``, so the delimiters stay
unambiguous and the escaping reverses. A control character (captured names are
producer data) becomes a space, so a citation is one line.

No citation carries a date. (The ruling's America/New_York ``mm/dd/yy_hh:mm``
format applies to dated human-readable labels; no WP-PDI-3 payload shows one,
so no formatter is kept here.)

Pure and dependency-free so the later platform-wide citation work package can
reuse or replace it wholesale.
"""

from __future__ import annotations

from typing import Final

__all__ = [
    "document_citation",
    "escape_citation_text",
    "passage_citation",
]

_ESCAPES: Final = {"\\": "\\\\", "|": "\\|", "[": "\\[", "]": "\\]"}


def escape_citation_text(value: str) -> str:
    """`value` with ``\\``, ``|``, ``[`` and ``]`` escaped and control characters as spaces."""
    out: list[str] = []
    for character in value:
        if ord(character) < 0x20 or ord(character) == 0x7F:
            out.append(" ")
        else:
            out.append(_ESCAPES.get(character, character))
    return "".join(out)


def _file_part(
    *, web_url: str | None, drive_id: str, item_id: str, name: str | None
) -> tuple[str, str]:
    """The citation's opening text and, without a webUrl, its file-name field."""
    if web_url:
        return f"file: {escape_citation_text(web_url)}", ""
    identity = f"{escape_citation_text(drive_id)}/{escape_citation_text(item_id)}"
    return identity, f" | file_{escape_citation_text(name or '')}"


def document_citation(*, web_url: str | None, drive_id: str, item_id: str, name: str | None) -> str:
    """``[file: {webUrl}]``, or ``[{drive_id}/{item_id} | file_{name}]`` without one.

    `web_url` must already be the safe canonical form (`reads.safe_web_url`);
    `None` (or empty) selects the identity form.
    """
    head, tail = _file_part(web_url=web_url, drive_id=drive_id, item_id=item_id, name=name)
    return f"[{head}{tail}]"


def passage_citation(
    *, web_url: str | None, drive_id: str, item_id: str, name: str | None, locator: str
) -> str:
    """The document citation plus `` | {locator}`` before the closing bracket."""
    head, tail = _file_part(web_url=web_url, drive_id=drive_id, item_id=item_id, name=name)
    return f"[{head}{tail} | {escape_citation_text(locator)}]"
