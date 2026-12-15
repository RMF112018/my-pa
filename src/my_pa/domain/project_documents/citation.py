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

WP-CITE: the escaping is the platform rule's own (`domain.common.citation`);
this module keeps only the file forms.

WP-PDI-14: a document's association label (`association.Effective.label`, e.g.
``external_reference_reference_only``) goes in the *human* part only, so the
id part and the rule are unchanged: in the identity form it is one more field
of the human part, ``file_{name}_{label}``; in the webUrl form (whose id part is
the URL and which has no human part otherwise) it is the human part,
``[file: {webUrl} | {label}]`` (``[file: {webUrl} | {label} | {locator}]`` for a
passage). No label: the forms above, byte for byte.
"""

from __future__ import annotations

from my_pa.domain.common.citation import escape_field

__all__ = [
    "document_citation",
    "escape_citation_text",
    "passage_citation",
]


def escape_citation_text(value: str) -> str:
    """`value` escaped for a citation: the platform rule (`domain.common.citation`)."""
    return escape_field(value)


def _file_part(
    *,
    web_url: str | None,
    drive_id: str,
    item_id: str,
    name: str | None,
    label: str | None = None,
) -> tuple[str, str]:
    """The citation's opening text and its human part (module doc)."""
    shown = None if not label else escape_citation_text(label)
    if web_url:
        return f"file: {escape_citation_text(web_url)}", "" if shown is None else f" | {shown}"
    identity = f"{escape_citation_text(drive_id)}/{escape_citation_text(item_id)}"
    suffix = "" if shown is None else f"_{shown}"
    return identity, f" | file_{escape_citation_text(name or '')}{suffix}"


def document_citation(
    *,
    web_url: str | None,
    drive_id: str,
    item_id: str,
    name: str | None,
    label: str | None = None,
) -> str:
    """``[file: {webUrl}]``, or ``[{drive_id}/{item_id} | file_{name}]`` without one.

    `web_url` must already be the safe canonical form (`reads.safe_web_url`);
    `None` (or empty) selects the identity form. `label`: the association
    label, in the human part (module doc).
    """
    head, tail = _file_part(
        web_url=web_url, drive_id=drive_id, item_id=item_id, name=name, label=label
    )
    return f"[{head}{tail}]"


def passage_citation(
    *,
    web_url: str | None,
    drive_id: str,
    item_id: str,
    name: str | None,
    locator: str,
    label: str | None = None,
) -> str:
    """The document citation plus `` | {locator}`` before the closing bracket."""
    head, tail = _file_part(
        web_url=web_url, drive_id=drive_id, item_id=item_id, name=name, label=label
    )
    return f"[{head}{tail} | {escape_citation_text(locator)}]"
