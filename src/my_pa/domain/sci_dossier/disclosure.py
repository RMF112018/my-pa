"""Disclosure policy and redaction of an SCI dossier (SCI-R048).

**Classification.** Every section carries a `Disclosure` (`cloud_eligible`,
`local_only`, `withheld`) and so does every item in it (claim line, alternative,
receipt, gap, evidence handle). An item's *effective* disclosure is the
strictest of its own, its section's, and everything it shows: a claim line also
takes the strictest of its cited handles (with the evidence section) and its
cited receipts (with the calculations section), because its citations and
receipt digests are part of the line. So a visible line never exposes a handle
or receipt that is itself hidden.

**Policy per client class.** `CLIENT_POLICIES` maps each `ClientClass` to a
`ClientPolicy`. The four remote clients (ChatLLM, ChatGPT, Grok, Claude) share
one object, `REMOTE_POLICY` (the standing grant-parity rule): they see
`cloud_eligible` only. `LOCAL` (the operator's web/BFF and local models) also
sees `local_only`. Nobody sees `withheld`.

**Authorization.** `SectionAuthorization` is a plain value naming the sections
the caller may see; it is derived elsewhere (the ordinary authorization path)
and only read here.

**Redaction** (`redact`) is pure and monotone: it only removes. A section the
caller is not authorized for becomes one `not_authorized` placeholder (no item
count). A hidden item becomes a typed placeholder with its reason (`withheld`
or `local_only`), never a silent omission. The view document is digested with
its own domain separator (`sci-dossier-view-v1`) and records the audience, so
a view's digest never equals the full dossier's. The view names the audience
(`local` / `remote`), not the client, so the four remote clients receive
byte-identical views.

Pure: no I/O.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from my_pa.domain.lineage.canonical import canonical_json
from my_pa.domain.sci_dossier.document import (
    Alternative,
    ClaimLine,
    CoverageGap,
    Dossier,
    EvidenceHandle,
    ReceiptRef,
)
from my_pa.domain.sci_dossier.vocabulary import (
    ClientClass,
    Disclosure,
    DossierRefusal,
    DossierRefusalError,
    EpistemicLabel,
    PlaceholderReason,
    SectionKind,
    stricter,
)

__all__ = [
    "CLIENT_POLICIES",
    "LABEL_PREFIX",
    "LOCAL_POLICY",
    "REMOTE_CLIENTS",
    "REMOTE_POLICY",
    "VIEW_DOMAIN",
    "Audience",
    "ClientPolicy",
    "DossierView",
    "SectionAuthorization",
    "redact",
]

VIEW_DOMAIN: Final = b"sci-dossier-view-v1\n"


class Audience(StrEnum):
    LOCAL = "local"
    REMOTE = "remote"


@dataclass(frozen=True, slots=True)
class ClientPolicy:
    """What one client class may be shown and do."""

    audience: Audience
    visible: frozenset[Disclosure]
    may_request_analysis: bool

    def __post_init__(self) -> None:
        if Disclosure.WITHHELD in self.visible:
            raise ValueError("no client is shown a withheld item")


REMOTE_POLICY: Final = ClientPolicy(
    audience=Audience.REMOTE,
    visible=frozenset({Disclosure.CLOUD_ELIGIBLE}),
    may_request_analysis=True,
)
LOCAL_POLICY: Final = ClientPolicy(
    audience=Audience.LOCAL,
    visible=frozenset({Disclosure.CLOUD_ELIGIBLE, Disclosure.LOCAL_ONLY}),
    may_request_analysis=True,
)
#: The remote MCP clients bound by the grant-parity rule.
REMOTE_CLIENTS: Final = frozenset(
    {ClientClass.CHATLLM, ClientClass.CHATGPT, ClientClass.GROK, ClientClass.CLAUDE}
)
CLIENT_POLICIES: Final[Mapping[ClientClass, ClientPolicy]] = MappingProxyType(
    {ClientClass.LOCAL: LOCAL_POLICY} | dict.fromkeys(REMOTE_CLIENTS, REMOTE_POLICY)
)

#: How each label is shown. A candidate is never shown as a fact.
LABEL_PREFIX: Final[Mapping[EpistemicLabel, str]] = MappingProxyType(
    {
        EpistemicLabel.FACT: "Fact:",
        EpistemicLabel.CALCULATION: "Calculation:",
        EpistemicLabel.CANDIDATE: "Candidate (unreviewed):",
        EpistemicLabel.JUDGMENT: "Judgment:",
    }
)


@dataclass(frozen=True, slots=True)
class SectionAuthorization:
    """The sections a caller may see, derived by the ordinary authorization path."""

    sections: frozenset[SectionKind]

    def __post_init__(self) -> None:
        if type(self.sections) is not frozenset or any(
            type(kind) is not SectionKind for kind in self.sections
        ):
            raise DossierRefusalError(
                DossierRefusal.MALFORMED, "sections is a frozenset of SectionKind"
            )

    @classmethod
    def everything(cls) -> SectionAuthorization:
        return cls(frozenset(SectionKind))


@dataclass(frozen=True, slots=True)
class DossierView:
    """The client-visible dossier: what `redact` kept, with typed placeholders."""

    audience: Audience
    situation: Mapping[str, object]
    as_of_cutoff: int
    canonical: str
    rendered: tuple[str, ...]
    #: Handle id -> citation, for the evidence handles the view shows.
    visible_handles: Mapping[str, str] = field(default_factory=dict)
    #: Receipt digest -> (value name -> exact text), for the receipts the view shows.
    visible_receipts: Mapping[str, Mapping[str, str]] = field(default_factory=dict)
    visible_alternatives: frozenset[str] = frozenset()

    def digest(self) -> str:
        return hashlib.sha256(VIEW_DOMAIN + self.canonical.encode("utf-8")).hexdigest()


def _placeholder(reason: PlaceholderReason) -> dict[str, object]:
    return {"placeholder": reason.value}


def _hidden_reason(level: Disclosure, policy: ClientPolicy) -> PlaceholderReason | None:
    if level in policy.visible:
        return None
    if level is Disclosure.WITHHELD:
        return PlaceholderReason.WITHHELD
    return PlaceholderReason.LOCAL_ONLY


class _Redactor:
    def __init__(
        self, dossier: Dossier, policy: ClientPolicy, authorization: SectionAuthorization
    ) -> None:
        self.dossier = dossier
        self.policy = policy
        self.authorized = authorization.sections
        self.sections = dossier.section_disclosure
        self.handles = dossier.handle_map()
        self.receipts = dossier.receipt_map()
        self.rendered: list[str] = []
        self.visible_handles: dict[str, str] = {}
        self.visible_receipts: dict[str, Mapping[str, str]] = {}
        self.visible_alternatives: set[str] = set()

    def handle_level(self, handle: EvidenceHandle) -> Disclosure:
        return stricter(self.sections[SectionKind.EVIDENCE], handle.disclosure)

    def receipt_level(self, ref: ReceiptRef) -> Disclosure:
        return stricter(self.sections[SectionKind.CALCULATIONS], ref.disclosure)

    def line_level(self, line: ClaimLine, *outer: Disclosure) -> Disclosure:
        return stricter(
            line.disclosure,
            *outer,
            *(self.handle_level(self.handles[h]) for h in line.handles),
            *(self.receipt_level(self.receipts[r]) for r in line.receipts),
        )

    def line(self, line: ClaimLine, *outer: Disclosure) -> dict[str, object]:
        reason = _hidden_reason(self.line_level(line, *outer), self.policy)
        if reason is not None:
            self.rendered.append(f"[withheld: {reason.value}]")
            return _placeholder(reason)
        citations = [self.handles[h].citation for h in line.handles]
        self.rendered.append(" ".join([LABEL_PREFIX[line.label], line.text, *citations]))
        return line.document(self.handles)

    def lines(
        self, kind: SectionKind, items: Iterable[ClaimLine]
    ) -> list[dict[str, object]] | dict[str, object]:
        if kind not in self.authorized:
            self.rendered.append(f"[{kind.value} withheld: not_authorized]")
            return _placeholder(PlaceholderReason.NOT_AUTHORIZED)
        return [self.line(line, self.sections[kind]) for line in items]

    def alternative(self, alt: Alternative) -> dict[str, object]:
        level = stricter(self.sections[SectionKind.ALTERNATIVES], alt.disclosure)
        reason = _hidden_reason(level, self.policy)
        if reason is not None:
            self.rendered.append(f"[withheld: {reason.value}]")
            return _placeholder(reason)
        self.visible_alternatives.add(alt.alternative_id)
        self.rendered.append(f"Alternative {alt.alternative_id}: {alt.title}")
        return {
            "alternative_id": alt.alternative_id,
            "title": alt.title,
            "claims": [self.line(line, level) for line in alt.claims],
            "disclosure": alt.disclosure.value,
        }

    def section_items[T](
        self, kind: SectionKind, items: Iterable[T], show: Callable[[T], dict[str, object]]
    ) -> list[dict[str, object]] | dict[str, object]:
        if kind not in self.authorized:
            self.rendered.append(f"[{kind.value} withheld: not_authorized]")
            return _placeholder(PlaceholderReason.NOT_AUTHORIZED)
        return [show(item) for item in items]

    def receipt(self, ref: ReceiptRef) -> dict[str, object]:
        reason = _hidden_reason(self.receipt_level(ref), self.policy)
        if reason is not None:
            self.rendered.append(f"[withheld: {reason.value}]")
            return _placeholder(reason)
        self.visible_receipts[ref.digest] = MappingProxyType(ref.quotable())
        shown = ", ".join(f"{item.name}={item.rendered}" for item in ref.values)
        self.rendered.append(f"Receipt {ref.digest} ({ref.status.value}): {shown or 'no values'}")
        return ref.document()

    def gap(self, gap: CoverageGap) -> dict[str, object]:
        level = stricter(self.sections[SectionKind.COVERAGE], gap.disclosure)
        reason = _hidden_reason(level, self.policy)
        if reason is not None:
            self.rendered.append(f"[withheld: {reason.value}]")
            return _placeholder(reason)
        self.rendered.append(f"Gap: {gap.family.value} {gap.code} ({gap.reason})")
        return gap.document()

    def handle(self, handle: EvidenceHandle) -> dict[str, object]:
        reason = _hidden_reason(self.handle_level(handle), self.policy)
        if reason is not None:
            self.rendered.append(f"[withheld: {reason.value}]")
            return _placeholder(reason)
        self.visible_handles[handle.record_id] = handle.citation
        self.rendered.append(f"Evidence {handle.citation}")
        return handle.document()

    def coverage(self) -> dict[str, object]:
        if SectionKind.COVERAGE not in self.authorized:
            self.rendered.append(f"[{SectionKind.COVERAGE.value} withheld: not_authorized]")
            return _placeholder(PlaceholderReason.NOT_AUTHORIZED)
        level = self.sections[SectionKind.COVERAGE]
        return {
            "claims": [self.line(line, level) for line in self.dossier.coverage],
            "gaps": [self.gap(gap) for gap in self.dossier.gaps],
        }

    def view(self) -> DossierView:
        d = self.dossier
        document: dict[str, object] = {
            "schema_version": d.schema_version,
            "view": "sci-dossier-view-v1",
            "audience": self.policy.audience.value,
            "situation": d.situation.as_object(),
            "as_of_cutoff": d.as_of_cutoff,
            "consequence": self.lines(SectionKind.CONSEQUENCE, d.consequence),
            "window": self.lines(SectionKind.WINDOW, d.window),
            "alternatives": self.section_items(
                SectionKind.ALTERNATIVES, d.alternatives, self.alternative
            ),
            "calculations": self.section_items(SectionKind.CALCULATIONS, d.receipts, self.receipt),
            "coverage": self.coverage(),
            "evidence": self.section_items(SectionKind.EVIDENCE, d.evidence, self.handle),
        }
        return DossierView(
            audience=self.policy.audience,
            situation=MappingProxyType(d.situation.as_object()),
            as_of_cutoff=d.as_of_cutoff,
            canonical=canonical_json(document),
            rendered=tuple(self.rendered),
            visible_handles=MappingProxyType(dict(self.visible_handles)),
            visible_receipts=MappingProxyType(dict(self.visible_receipts)),
            visible_alternatives=frozenset(self.visible_alternatives),
        )


def redact(
    dossier: Dossier, client: ClientClass, authorization: SectionAuthorization
) -> DossierView:
    """The view of `dossier` that `client` may see under `authorization` (monotone)."""
    if type(dossier) is not Dossier:
        raise DossierRefusalError(DossierRefusal.MALFORMED, "redact reads a Dossier")
    if type(client) is not ClientClass:
        raise DossierRefusalError(DossierRefusal.MALFORMED, "client must be a ClientClass")
    if type(authorization) is not SectionAuthorization:
        raise DossierRefusalError(DossierRefusal.MALFORMED, "authorization is required")
    return _Redactor(dossier, CLIENT_POLICIES[client], authorization).view()
