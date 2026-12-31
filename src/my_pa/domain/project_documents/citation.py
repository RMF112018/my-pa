"""How a project file is cited (WP-PDI-3; the forms of 2026-12-31).

* The *visible text*, ``File Gate log.pdf`` or, for a passage, ``File Gate log.pdf, page 4``: the
  name and the place, never an address, a drive or a folder.
* The *tag*, only for text handed in to My PA: ``[file: {webUrl} | {visible text}]`` from the
  safe captured webUrl (`reads.safe_web_url`); without one ``[{drive_id}/{item_id} | {visible
  text}]``. Escapes are the platform's own (`domain.common.citation`).

WP-PDI-14: a document's association label (`association.Effective.label`) is said after the name,
in words: ``File R.pdf (external reference reference only), page 2``. A file without a known name
has the one its address ends in, else is ``File without a name``.
"""

from __future__ import annotations

from my_pa.domain.common.citation import (
    escape_field,
    file_name_citation,
    name_in_address,
    place_words,
)

__all__ = [
    "cited_file",
    "document_citation",
    "document_citation_tag",
    "passage_citation",
    "passage_citation_tag",
]


def _words(name: str | None, web_url: str | None, label: str | None, locator: str | None) -> str:
    shown = name or (name_in_address(web_url) if web_url else None) or "without a name"
    if label:
        shown = f"{shown} ({label.replace('_', ' ')})"
    return file_name_citation(shown, None if locator is None else place_words(locator))


def _tag(web_url: str | None, drive_id: str, item_id: str, words: str) -> str:
    where = (
        f"file: {escape_field(web_url)}"
        if web_url
        else f"{escape_field(drive_id)}/{escape_field(item_id)}"
    )
    return f"[{where} | {escape_field(words)}]"


def document_citation(*, web_url: str | None, name: str | None, label: str | None = None) -> str:
    """The visible text. `web_url` must already be the safe form (`reads.safe_web_url`)."""
    return _words(name, web_url, label, None)


def passage_citation(
    *, web_url: str | None, name: str | None, locator: str, label: str | None = None
) -> str:
    """The visible text, with the place in the file."""
    return _words(name, web_url, label, locator)


def document_citation_tag(
    *,
    web_url: str | None,
    drive_id: str,
    item_id: str,
    name: str | None,
    label: str | None = None,
) -> str:
    """The tag of a file."""
    return _tag(web_url, drive_id, item_id, _words(name, web_url, label, None))


def passage_citation_tag(
    *,
    web_url: str | None,
    drive_id: str,
    item_id: str,
    name: str | None,
    locator: str,
    label: str | None = None,
) -> str:
    """The tag of a place in a file."""
    return _tag(web_url, drive_id, item_id, _words(name, web_url, label, locator))


def cited_file(
    *,
    web_url: str | None,
    drive_id: str,
    item_id: str,
    name: str | None,
    locator: str | None = None,
    label: str | None = None,
) -> dict[str, object]:
    """The two fields of an answer: `citation`, to show, and `citation_tag`, to hand in."""
    words = _words(name, web_url, label, locator)
    return {"citation": words, "citation_tag": _tag(web_url, drive_id, item_id, words)}
