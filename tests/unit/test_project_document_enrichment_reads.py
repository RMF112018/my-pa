"""EIX-2, the pure halves: served enrichment status, payload shape, fact ranking,
citations, cursors, and the four reads over an in-memory repository.

FAST tier: no database, no file, no model. Every value is SYNTHETIC.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any, Final

import pytest

from my_pa.application.errors import ConflictError, InvalidRequestError, NotFoundError
from my_pa.application.project_document_register import (
    CorpusSearchRequest,
    DocumentRequest,
    FactsRequest,
    ProjectDocumentRegisterReads,
    RegisterRequest,
)
from my_pa.bootstrap.settings import Settings
from my_pa.contracts.ports import ProjectDocumentRegisterRepository
from my_pa.domain.project_documents.classification import Evidence
from my_pa.domain.project_documents.enrichment import FAMILIES
from my_pa.domain.project_documents.enrichment_reads import (
    ENRICHMENT_LABEL,
    REGISTER_FACTS,
    SERVE_FAMILIES_DEFAULT,
    SERVE_KINDS_DEFAULT,
    SERVE_SUMMARY_FAMILIES_DEFAULT,
    TRUST,
    WITHHELD_REASON,
    FactCandidate,
    FactPosition,
    NotesRecord,
    ServedFact,
    ServedStatus,
    ServingPolicy,
    StoredEnrichment,
    conflict_groups,
    decode_position,
    encode_position,
    enrichment_block,
    fact_payload,
    fact_sort_key,
    match_strength,
    matching_facts,
    native_passage_citation,
    parse_label,
    served_status,
    serving_counts,
    top_facts,
)
from my_pa.domain.project_documents.reads import parse_query
from my_pa.domain.project_documents.register import NativeHit, RegisterRow
from tests.unit.test_project_document_enrichment_service import World as ServiceWorld
from tests.unit.test_project_document_enrichment_service import _pages as service_pages

PROJECT: Final = "prj_" + "e1x2" * 8
OTHER_PROJECT: Final = "prj_" + "0th3" * 8
PRINCIPAL: Final = "prn_" + "5ynth371c" * 2
DRIVE: Final = "nas_synthetic_root"
PATH: Final = "Specs/03 30 00 Cast-in-Place Concrete.pdf"
SHA: Final = "a" * 64
KEY: Final = (SHA, "pdf-text", "pdf-text-v3")
MARKER: Final = "content:1"
SEEN: Final = datetime(2026, 12, 20, 9, 30, tzinfo=UTC)


def _fact(
    ordinal: int,
    kind: str = "amount",
    subject: str = "Contract sum",
    value: str = "$1,250,000",
    *,
    quote: str | None = None,
    locator: str = "page 2",
    group: str | None = None,
    condition: str | None = None,
    when: date | None = None,
) -> ServedFact:
    return ServedFact(
        fact_id=f"f{ordinal:03d}",
        ordinal=ordinal,
        kind=kind,
        subject=subject,
        value=value,
        unit=None,
        date=when,
        condition=condition,
        modality="stated",
        polarity="affirmed",
        conflict_group=group,
        evidence=(
            Evidence(
                passage=ordinal,
                locator=locator,
                start=0,
                end=10,
                quote=quote or f"{subject} {value}",
            ),
        ),
    )


def _record(**overrides: Any) -> StoredEnrichment:  # noqa: ANN401
    values: dict[str, Any] = {
        "status": "enriched",
        "input_marker": MARKER,
        "current_marker": MARKER,
        "tier": "whole",
        "complete": True,
        "chars_total": 900,
        "chars_read": 900,
        "passages_total": 4,
        "passages_read": 4,
        "sections_total": 1,
        "sections_read": 1,
        "chunks_total": 1,
        "chunks_done": 1,
        "summary_text": "A synthetic concrete specification [P1].",
        "summary_scope": "Based on 100% of 4 passages",
        "summary_evidence": ({"label": "P1", "first": 1, "last": 1},),
        "topics": ("concrete", "curing"),
        "model_name": "synthetic-judge:1b",
        "prompt_version": "pdi-enrich-prompt-v1",
        "generated_at": SEEN,
        "fact_count": 3,
        "conflict_count": 0,
    }
    values.update(overrides)
    return StoredEnrichment(**values)


# --- status ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("record", "enabled", "expected"),
    [
        (None, False, ServedStatus.OFF),
        (None, True, ServedStatus.PENDING),
        (_record(), False, ServedStatus.ENRICHED),
        (_record(), True, ServedStatus.ENRICHED),
        (_record(complete=False, chunks_done=3, chunks_total=9), True, ServedStatus.PARTIAL),
        (
            _record(status="partial", summary_scope=None, summary_text=None, chunks_done=2),
            True,
            ServedStatus.PARTIAL,
        ),
        (
            _record(
                status="queued", summary_scope=None, summary_text=None, chunks_done=0, fact_count=0
            ),
            True,
            ServedStatus.PENDING,
        ),
        (_record(status="empty", summary_text=None), True, ServedStatus.EMPTY),
        (_record(status="failed"), True, ServedStatus.FAILED),
        (_record(input_marker="content:0"), True, ServedStatus.STALE),
        (_record(current_marker=None), True, ServedStatus.STALE),
        (_record(status="empty", current_marker="content:2"), False, ServedStatus.STALE),
    ],
)
def test_every_file_has_exactly_one_served_status(
    record: StoredEnrichment | None, enabled: bool, expected: ServedStatus
) -> None:
    assert served_status(record, enabled=enabled) is expected


@pytest.mark.parametrize(
    "stale",
    [_record(input_marker="content:0"), _record(current_marker=None)],
    ids=["re-staged", "observation-not-current"],
)
def test_a_stale_record_serves_no_content_at_all(stale: StoredEnrichment) -> None:
    block = enrichment_block(stale, [_fact(1)], enabled=True, drive_id=DRIVE, path=PATH)
    assert block["status"] == "stale"
    assert block["summary"] is None and block["summary_scope"] is None
    assert block["topics"] == [] and block["facts"] == []
    assert block["fact_count"] == 0 and block["coverage"] is None and block["label"] is None


def test_the_off_and_pending_blocks_are_empty() -> None:
    off = enrichment_block(None, [], enabled=False, drive_id=DRIVE, path=PATH)
    pending = enrichment_block(None, [], enabled=True, drive_id=DRIVE, path=PATH)
    assert off["status"] == "off" and pending["status"] == "pending"
    assert off["summary"] is None and off["facts"] == [] and off["model"] is None


def test_a_current_block_has_the_designed_shape_and_label() -> None:
    block = enrichment_block(
        _record(),
        [_fact(1), _fact(2, "date", "Bid date", "2026-12-01")],
        enabled=False,
        drive_id=DRIVE,
        path=PATH,
    )
    assert set(block) == {
        "status",
        "reason",
        "withheld",
        "summary",
        "summary_reading",
        "summary_scope",
        "topics",
        "facts",
        "evidence",
        "fact_count",
        "conflict_count",
        "coverage",
        "method",
        "model",
        "prompt_version",
        "generated_at",
        "label",
    }
    assert block["status"] == "enriched"
    assert block["label"] == ENRICHMENT_LABEL
    assert block["method"] == "local_model" and block["model"] == "synthetic-judge:1b"
    assert block["topics"] == ["concrete", "curing"]
    assert block["summary_scope"] == "Based on 100% of 4 passages"
    coverage = block["coverage"]
    assert isinstance(coverage, dict)
    assert set(coverage) == {
        "tier",
        "complete",
        "chars_total",
        "chars_read",
        "passages_total",
        "passages_read",
        "sections_total",
        "sections_read",
        "chunks_total",
        "chunks_done",
        "chunks_failed",
    }
    facts = block["facts"]
    assert isinstance(facts, list) and len(facts) == 2
    assert set(facts[0]) == {
        "fact_id",
        "kind",
        "subject",
        "value",
        "unit",
        "date",
        "condition",
        "modality",
        "polarity",
        "conflict_group",
        "reading",
        "verified",
        "reading_status",
        "citations",
        "citation",
        "citation_tag",
    }
    assert block["evidence"] == []


def test_the_served_summary_is_bounded() -> None:
    block = enrichment_block(
        _record(summary_text="x" * 4000), [], enabled=True, drive_id=DRIVE, path=PATH
    )
    assert isinstance(block["summary"], str) and len(block["summary"]) == 1500


# --- citations -------------------------------------------------------------------------


def test_a_fact_cites_its_passage_in_the_platform_form() -> None:
    payload = fact_payload(_fact(4, locator="page 7"), drive_id=DRIVE, path=PATH)
    expected = "File 03 30 00 Cast-in-Place Concrete.pdf, page 7"
    tag = f"[nas_synthetic_root/Specs/03 30 00 Cast-in-Place Concrete.pdf | {expected}]"
    assert payload["citation"] == expected
    assert payload["citations"] == [
        {
            "locator": "page 7",
            "quote": "Contract sum $1,250,000",
            "passage": 4,
            "citation": expected,
            "citation_tag": tag,
        }
    ]
    assert payload["citation_tag"] == tag


def test_citation_delimiters_in_a_path_or_locator_are_escaped() -> None:
    cited = native_passage_citation("nas_x", "A|B/[draft].pdf", "Sheet|1!A1")
    assert cited == {
        "citation": "File [draft].pdf, Sheet|1!A1",
        "citation_tag": "[nas_x/A\\|B/\\[draft\\].pdf | File \\[draft\\].pdf, Sheet\\|1!A1]",
    }


# --- ranking ---------------------------------------------------------------------------


def test_register_facts_are_the_first_twelve_by_kind_priority_then_order() -> None:
    kinds = ["other", "place", "amount", "identifier", "date", "party"] * 3
    facts = [_fact(n, kind) for n, kind in enumerate(kinds, 1)]
    chosen = top_facts(facts)
    assert len(chosen) == REGISTER_FACTS
    assert [f.kind for f in chosen[:3]] == ["identifier"] * 3
    assert [f.ordinal for f in chosen[:3]] == [4, 10, 16]
    assert chosen[3].kind == "amount" and chosen[-1].kind == "party"


def test_query_matching_is_by_whole_tokens_and_needs_every_group() -> None:
    facts = [
        _fact(1, "identifier", "Submittal", "12", quote="Submittal 12"),
        _fact(2, "identifier", "Submittal", "1", quote="Submittal 1"),
        _fact(3, "quantity", "Slump", "4 inches", quote="slump of 4 inches"),
    ]
    assert [f.ordinal for f in matching_facts(facts, parse_query("submittal 1"))] == [2]
    assert matching_facts(facts, parse_query("curing")) == []
    assert [f.ordinal for f in matching_facts(facts, parse_query("slump"))] == [3]
    # Two groups: a fact holding only one of them does not match.
    assert matching_facts(facts, parse_query("slump curing")) == []
    assert [f.ordinal for f in matching_facts(facts, parse_query("slump inches"))] == [3]


def test_value_matches_outrank_subject_and_quote_matches() -> None:
    facts = [
        _fact(1, "other", "Retainage", "10%", quote="retainage 10% of the slab work"),
        _fact(2, "other", "Slab thickness", "6 in", quote="slab thickness 6 in"),
        _fact(3, "identifier", "Sheet", "slab", quote="Sheet slab"),
    ]
    ranked = matching_facts(facts, parse_query("slab"), limit=5)
    assert [f.ordinal for f in ranked] == [3, 2, 1]


def test_the_facts_order_puts_exact_identifiers_then_values_then_subjects() -> None:
    query = parse_query("A-101")
    newer, older = SEEN, SEEN - timedelta(days=3)
    exact_id = _fact(5, "identifier", "Sheet", "A-101")
    exact_other = _fact(6, "other", "Reference", "A-101")
    in_subject = _fact(7, "date", "A-101 issue date", "2026-12-01")
    keys = {
        fact.ordinal: fact_sort_key(fact, query, observed_at=when, drive_id=DRIVE, path=PATH)
        for fact, when in ((exact_id, older), (exact_other, newer), (in_subject, newer))
    }
    assert all(key is not None for key in keys.values())
    order = sorted(keys, key=lambda ordinal: keys[ordinal])  # type: ignore[arg-type,return-value]
    assert order == [5, 6, 7]
    assert (
        fact_sort_key(
            _fact(8, value="B-200", subject="Sheet"),
            query,
            observed_at=SEEN,
            drive_id=DRIVE,
            path=PATH,
        )
        is None
    )


def test_without_a_query_newer_observations_come_first_and_ties_are_stable() -> None:
    old = fact_sort_key(
        _fact(1), None, observed_at=SEEN - timedelta(days=1), drive_id=DRIVE, path=PATH
    )
    new = fact_sort_key(_fact(2), None, observed_at=SEEN, drive_id=DRIVE, path=PATH)
    same_a = fact_sort_key(_fact(3), None, observed_at=SEEN, drive_id=DRIVE, path=PATH)
    assert old is not None and new is not None and same_a is not None
    assert new < old
    assert new < same_a  # same file and time: stored order decides


def test_conflicts_are_grouped_and_never_reconciled() -> None:
    facts = [
        _fact(1, value="$10", group="g1"),
        _fact(2, value="$12", group="g1"),
        _fact(3, value="$5"),
        _fact(4, "date", "Start", "2027-01-02", group="g2"),
        _fact(5, "date", "Start", "2027-02-01", group="g2"),
    ]
    assert conflict_groups(facts) == [
        {"conflict_group": "g1", "fact_ids": ["f001", "f002"]},
        {"conflict_group": "g2", "fact_ids": ["f004", "f005"]},
    ]


def test_a_position_round_trips_and_garbage_is_not_one() -> None:
    position = FactPosition(digest="d" * 24, key=(2, -1, -5, "ab" * 12, 7))
    assert decode_position(encode_position(position)) == position
    for garbage in ("", "!!", "WyJ4Il0", encode_position(position)[:-3]):
        assert decode_position(garbage) is None


@pytest.mark.parametrize(
    ("label", "ordinal"), [("P1", 1), ("P12.3", 12), ("C2", None), ("G2.1", None), ("P", None)]
)
def test_only_passage_labels_name_an_ordinal(label: str, ordinal: int | None) -> None:
    assert parse_label(label) == ordinal


# --- the reads, over an in-memory repository ---------------------------------------------


def _row(path: str = PATH, record: StoredEnrichment | None = None, **overrides: Any) -> RegisterRow:  # noqa: ANN401
    values: dict[str, Any] = {
        "drive_id": DRIVE,
        "root_kind": "native",
        "root_name": "Synthetic root",
        "workspace_id": "ws_synthetic",
        "path": path,
        "size": 1000,
        "version": "v1",
        "sha256": SHA,
        "observation_state": "hashed",
        "observation_reason": None,
        "extractor_id": KEY[1],
        "extraction_status": "staged",
        "extraction_reason": None,
        "coverage": "complete",
        "pages": 3,
        "ocr_pages": 0,
        "chars": 900,
        "truncated": False,
        "gaps": ("page 9: unreadable",),
        "classification_state": None,
        "classification_status": None,
        "model_state": None,
        "model_name": None,
        "content_basis": None,
        "values": (),
        "csi_titles": {},
        "summary": "the classifier's own summary",
        "observed_at": SEEN.isoformat(),
        "enrichment": record,
        "enrichment_key": KEY if record is not None else None,
        "observed": SEEN,
    }
    values.update(overrides)
    return RegisterRow(**values)


class FakeRegister(ProjectDocumentRegisterRepository):
    """The register over lists; records every call that reached the enrichment tables."""

    def __init__(
        self,
        rows: Sequence[RegisterRow],
        facts: Sequence[ServedFact] = (),
        notes: Sequence[NotesRecord] = (),
        hits: Sequence[NativeHit] = (),
    ) -> None:
        self.rows = list(rows)
        self.facts = list(facts)
        self.notes = list(notes)
        self.hits = list(hits)
        self.generation = "1:2026-12-20T09:30:00+00:00"
        self.calls: list[str] = []

    def owns_project(self, principal_id: str, project_id: str) -> bool:
        return project_id == PROJECT

    def project_roots(self, principal_id: str, project_id: str) -> Sequence[Any]:
        return []

    def method_inputs(
        self, principal_id: str, project_id: str
    ) -> Sequence[tuple[str, str, str | None, str | None, str | None, str | None]]:
        return []

    def register_rows(
        self,
        principal_id: str,
        project_id: str,
        *,
        drive_id: str | None,
        path_prefix: str | None,
        after: tuple[str, str] | None,
        limit: int,
        files: Sequence[tuple[str, str]] | None = None,
    ) -> Sequence[RegisterRow]:
        rows = [r for r in self.rows if files is None or (r.drive_id, r.path) in files]
        return rows[:limit]

    def native_search(
        self,
        principal_id: str,
        project_id: str,
        *,
        query: str,
        drive_id: str | None,
        path_prefix: str | None,
        offset: int,
        limit: int,
    ) -> Sequence[NativeHit]:
        return self.hits[offset : offset + limit]

    def top_facts(
        self,
        principal_id: str,
        project_id: str,
        keys: Sequence[tuple[str, str, str]],
        per_key: int,
        *,
        kinds: Sequence[str] | None = None,
    ) -> Mapping[tuple[str, str, str], Sequence[ServedFact]]:
        self.calls.append("top_facts")
        found = _kinds(self.facts, kinds)
        return {KEY: top_facts(found, per_key)} if KEY in keys else {}

    def facts_mentioning(
        self,
        principal_id: str,
        project_id: str,
        keys: Sequence[tuple[str, str, str]],
        terms: Sequence[str],
        limit: int,
        *,
        kinds: Sequence[str] | None = None,
    ) -> Mapping[tuple[str, str, str], Sequence[ServedFact]]:
        self.calls.append("facts_mentioning")
        return {KEY: _kinds(self.facts, kinds)} if KEY in keys else {}

    def fact_candidates(
        self,
        principal_id: str,
        project_id: str,
        *,
        drive_id: str | None,
        path_prefix: str | None,
        kind: str | None,
        date_from: date | None,
        date_to: date | None,
        required: Sequence[Sequence[str]],
        limit: int,
        kinds: Sequence[str] | None = None,
        extractor_ids: Sequence[str] | None = None,
    ) -> Sequence[FactCandidate]:
        out = []
        self.calls.append("fact_candidates")
        for row in self.rows:
            record = row.enrichment
            # The SQL join's rule: a current job that is not failed (`serves_content`).
            if record is None or not record.current or record.status == "failed":
                continue
            if extractor_ids is not None and row.extractor_id not in extractor_ids:
                continue
            for fact in _kinds(self.facts, kinds):
                if kind is not None and fact.kind != kind:
                    continue
                out.append(
                    FactCandidate(
                        drive_id=row.drive_id,
                        root_name=row.root_name,
                        root_kind=row.root_kind,
                        workspace_id=row.workspace_id,
                        path=row.path,
                        version=row.version,
                        sha256=row.sha256 or "",
                        observed_at=row.observed,
                        extractor_id=row.extractor_id or KEY[1],
                        extractor_version=KEY[2],
                        enrichment_status=record.status,
                        summary_scope=record.summary_scope,
                        complete=record.complete,
                        fact=fact,
                    )
                )
        return out[:limit]

    def enrichment_generation(self, principal_id: str, project_id: str) -> str:
        return self.generation

    def document_facts(
        self,
        principal_id: str,
        project_id: str,
        key: tuple[str, str, str],
        *,
        after: int | None,
        limit: int,
        kinds: Sequence[str] | None = None,
    ) -> Sequence[ServedFact]:
        self.calls.append("document_facts")
        ordered = sorted(_kinds(self.facts, kinds), key=lambda f: f.ordinal)
        return [f for f in ordered if after is None or f.ordinal > after][:limit]

    def conflicting_facts(
        self,
        principal_id: str,
        project_id: str,
        key: tuple[str, str, str],
        *,
        kinds: Sequence[str] | None = None,
    ) -> Sequence[ServedFact]:
        return [f for f in _kinds(self.facts, kinds) if f.conflict_group is not None]

    def document_notes(
        self, principal_id: str, project_id: str, key: tuple[str, str, str]
    ) -> Sequence[NotesRecord]:
        return self.notes

    def passage_locators(
        self,
        principal_id: str,
        project_id: str,
        key: tuple[str, str, str],
        ordinals: Sequence[int],
    ) -> Mapping[int, str]:
        return {o: f"page {o}" for o in ordinals}


def _kinds(facts: Sequence[ServedFact], kinds: Sequence[str] | None) -> list[ServedFact]:
    """The repository's SQL kind filter (EIX-1b serving gates)."""
    return [f for f in facts if kinds is None or f.kind in kinds]


def _reads(
    repository: FakeRegister,
    *,
    enabled: bool = True,
    serving: ServingPolicy | None = None,
) -> Any:  # noqa: ANN401
    """The reads, typed loosely so a test can index the payloads it asserts on.

    EIX-2's tests read under every gate open (`ServingPolicy.everything`), so they
    stay the controls of the earlier behaviour; EIX-1b's gate tests pass a policy.
    """
    return ProjectDocumentRegisterReads(
        repository,
        principal_id=PRINCIPAL,
        enrichment_enabled=enabled,
        grants=(("project_documents.facts", "project_documents_read"),),
        serving=serving if serving is not None else ServingPolicy.everything(),
    )


def test_each_register_record_gains_an_enrichment_block_and_keeps_its_keys() -> None:
    stale = replace(_record(), input_marker="content:0")
    repository = FakeRegister(
        [_row("a.pdf", _record()), _row("b.pdf", stale), _row("c.pdf", None)],
        facts=[_fact(1), _fact(2, "identifier", "Spec section", "03 30 00")],
    )
    page = _reads(repository, enabled=False).register(RegisterRequest.build(project_id=PROJECT))
    records = page["records"]
    assert [r["enrichment"]["status"] for r in records] == ["enriched", "stale", "off"]
    first = records[0]
    assert first["classification"]["summary"] == "the classifier's own summary"
    assert first["enrichment"]["facts"][0]["kind"] == "identifier"
    assert records[1]["enrichment"]["facts"] == [] and records[1]["enrichment"]["summary"] is None


def test_a_corpus_hit_gains_its_document_and_matching_facts_unless_lean() -> None:
    hit = NativeHit(
        DRIVE,
        "Synthetic root",
        "native",
        "ws",
        PATH,
        "v1",
        SHA,
        KEY[1],
        2,
        "page 2",
        "<<slump>> four inches",
        0.5,
    )
    repository = FakeRegister(
        [_row(PATH, _record())],
        facts=[
            _fact(1, "quantity", "Slump", "4 inches"),
            _fact(2),
            _fact(3, "other", "Slump", "max"),
        ],
        hits=[hit],
    )
    reads = _reads(repository)
    full = reads.corpus_search(CorpusSearchRequest.build(project_id=PROJECT, query="slump"))
    first = full["hits"][0]
    assert first["document"] == {
        "summary": "A synthetic concrete specification [P1].",
        "summary_reading": {"reading": "model", "verified": False, "reading_status": "unverified"},
        "summary_scope": "Based on 100% of 4 passages",
        "enrichment_status": "enriched",
        "reason": None,
        "withheld": [],
        "label": ENRICHMENT_LABEL,
    }
    assert [f["fact_id"] for f in first["facts"]] == ["f001", "f003"]
    assert first["evidence"] == []
    assert first["excerpt"] == "<<slump>> four inches"
    repository.calls.clear()
    lean = reads.corpus_search(
        CorpusSearchRequest.build(project_id=PROJECT, query="slump", include_enrichment=False)
    )
    assert "document" not in lean["hits"][0] and "facts" not in lean["hits"][0]
    assert repository.calls == []


def test_a_stale_file_hit_shows_its_status_and_no_content() -> None:
    hit = NativeHit(DRIVE, "r", "native", "ws", PATH, "v1", SHA, KEY[1], 2, "page 2", "x", 0.5)
    repository = FakeRegister(
        [_row(PATH, _record(current_marker=None))], facts=[_fact(1, "other", "x", "x")], hits=[hit]
    )
    found = _reads(repository).corpus_search(
        CorpusSearchRequest.build(project_id=PROJECT, query="x")
    )
    assert found["hits"][0]["document"]["enrichment_status"] == "stale"
    assert found["hits"][0]["document"]["summary"] is None
    assert found["hits"][0]["facts"] == []
    assert "facts_mentioning" not in repository.calls


def test_include_enrichment_must_be_a_boolean() -> None:
    with pytest.raises(InvalidRequestError):
        CorpusSearchRequest.build(project_id=PROJECT, query="x", include_enrichment="yes")


def test_the_facts_read_pages_by_keyset_and_binds_the_cursor() -> None:
    facts = [_fact(n, "identifier", f"Sheet {n}", f"A-{100 + n}") for n in range(1, 8)]
    repository = FakeRegister([_row(PATH, _record())], facts=facts)
    reads = _reads(repository)
    seen: list[str] = []
    cursor: str | None = None
    while True:
        page = reads.facts(FactsRequest.build(project_id=PROJECT, limit=3, cursor=cursor))
        seen.extend(item["fact_id"] for item in page["facts"])
        assert page["current_only"] is True and page["label"] == ENRICHMENT_LABEL
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == [f"f{n:03d}" for n in range(1, 8)]
    first = reads.facts(FactsRequest.build(project_id=PROJECT, limit=3))
    assert first["next_cursor"]
    # Another request, other grants or a new generation: the cursor is refused.
    with pytest.raises(ConflictError):
        reads.facts(
            FactsRequest.build(project_id=PROJECT, kind="date", cursor=first["next_cursor"])
        )
    other: Any = ProjectDocumentRegisterReads(
        repository, principal_id=PRINCIPAL, grants=(), serving=ServingPolicy.everything()
    )
    with pytest.raises(ConflictError):
        other.facts(FactsRequest.build(project_id=PROJECT, limit=3, cursor=first["next_cursor"]))
    repository.generation = "2:2026-12-21T00:00:00+00:00"
    with pytest.raises(ConflictError):
        reads.facts(FactsRequest.build(project_id=PROJECT, limit=3, cursor=first["next_cursor"]))
    with pytest.raises(InvalidRequestError):
        reads.facts(FactsRequest.build(project_id=PROJECT, cursor="garbage"))


def test_the_facts_read_ranks_the_exact_identifier_first_and_serves_file_identity() -> None:
    facts = [
        _fact(1, "other", "Note", "see A-101 for details"),
        _fact(2, "identifier", "Sheet", "A-101"),
        _fact(3, "other", "Sheet", "B-200"),
    ]
    page = _reads(FakeRegister([_row(PATH, _record())], facts=facts)).facts(
        FactsRequest.build(project_id=PROJECT, query="A-101")
    )
    assert [item["fact_id"] for item in page["facts"]] == ["f002", "f001"]
    item = page["facts"][0]
    assert item["file"]["drive_id"] == DRIVE and item["file"]["path"] == PATH
    assert item["file"]["sha256"] == SHA and item["file"]["version"] == "v1"
    assert item["enrichment"]["currentness"] == "current"
    assert item["citation"].startswith("File ")
    assert item["citation_tag"].startswith("[nas_synthetic_root/")


def test_the_facts_read_serves_nothing_of_a_stale_enrichment() -> None:
    repository = FakeRegister([_row(PATH, _record(input_marker="content:0"))], facts=[_fact(1)])
    assert _reads(repository).facts(FactsRequest.build(project_id=PROJECT))["facts"] == []


@pytest.mark.parametrize(
    "fields",
    [
        {"kind": "money"},
        {"date_from": "2026-13-01"},
        {"date_from": "2026-12-02", "date_to": "2026-12-01"},
        {"query": " "},
        {"limit": 51},
        {"query": "x" * 201},
    ],
)
def test_a_malformed_facts_request_is_refused(fields: dict[str, object]) -> None:
    with pytest.raises(InvalidRequestError):
        FactsRequest.build(project_id=PROJECT, **fields)


def test_an_unowned_project_is_not_found_on_every_read() -> None:
    reads = _reads(FakeRegister([_row(PATH, _record())], facts=[_fact(1)]))
    with pytest.raises(NotFoundError):
        reads.facts(FactsRequest.build(project_id=OTHER_PROJECT))
    with pytest.raises(NotFoundError):
        reads.document(DocumentRequest.build(project_id=OTHER_PROJECT, drive_id=DRIVE, path=PATH))


def test_the_document_read_serves_notes_citations_conflicts_and_pages_facts() -> None:
    facts = [_fact(n, value=f"${n}", group="g1" if n in (1, 2) else None) for n in range(1, 206)]
    notes = [NotesRecord(0, 1, 40, 8000, "Part one covers scope [P3].", ("P3", "P7.2"))]
    record = _record(
        fact_count=205,
        conflict_count=1,
        complete=False,
        chunks_total=3,
        chunks_done=1,
        passages_total=100,
        passages_read=40,
    )
    repository = FakeRegister([_row(PATH, record)], facts=facts, notes=notes)
    reads = _reads(repository)
    first = reads.document(DocumentRequest.build(project_id=PROJECT, drive_id=DRIVE, path=PATH))
    enrichment = first["enrichment"]
    assert enrichment["currentness"] == "current" and enrichment["status"] == "partial"
    assert len(enrichment["facts"]) == 200 and first["next_cursor"]
    assert enrichment["conflicts"] == [{"conflict_group": "g1", "fact_ids": ["f001", "f002"]}]
    section = enrichment["sections"][0]
    assert section["first_locator"] == "page 1" and section["last_locator"] == "page 40"
    assert [c["passage"] for c in section["citations"]] == [3, 7]
    assert section["citations"][1]["citation"].endswith(", page 7")
    assert enrichment["summary_citations"][0]["locator"] == "page 1"
    assert enrichment["gaps"]["unread_chunks"] == 2
    assert enrichment["gaps"]["unread_passages"] == 60
    assert enrichment["gaps"]["extraction_gaps"] == ["page 9: unreadable"]
    assert first["file"]["path"] == PATH and "outline" in first["file"]
    second = reads.document(
        DocumentRequest.build(
            project_id=PROJECT, drive_id=DRIVE, path=PATH, cursor=first["next_cursor"]
        )
    )
    assert [f["fact_id"] for f in second["enrichment"]["facts"]] == [
        f"f{n:03d}" for n in range(201, 206)
    ]
    assert second["next_cursor"] is None and second["enrichment"]["sections"] == []


@pytest.mark.parametrize(
    "record",
    [None, _record(input_marker="content:0")],
    ids=["nothing-stored", "stale"],
)
def test_the_document_read_without_current_enrichment_serves_no_content(
    record: StoredEnrichment | None,
) -> None:
    repository = FakeRegister(
        [_row(PATH, record)], facts=[_fact(1)], notes=[NotesRecord(0, 1, 2, 10, "notes", ("P1",))]
    )
    answer = _reads(repository).document(
        DocumentRequest.build(project_id=PROJECT, drive_id=DRIVE, path=PATH)
    )
    enrichment = answer["enrichment"]
    assert enrichment["status"] == ("pending" if record is None else "stale")
    assert enrichment["summary"] is None and enrichment["facts"] == []
    assert enrichment["sections"] == [] and enrichment["topics"] == []
    assert "document_facts" not in repository.calls


def test_an_unknown_document_is_not_found() -> None:
    reads = _reads(FakeRegister([]))
    with pytest.raises(NotFoundError):
        reads.document(DocumentRequest.build(project_id=PROJECT, drive_id=DRIVE, path="nope.pdf"))


# --- review R01: failed serves nothing, unreadable parts are gaps, numbers match ---------


def test_a_failed_record_serves_no_content_like_a_stale_one() -> None:
    failed = _record(status="failed")
    block = enrichment_block(failed, [_fact(1)], enabled=True, drive_id=DRIVE, path=PATH)
    assert block["status"] == "failed"
    assert block["summary"] is None and block["summary_scope"] is None
    assert block["topics"] == [] and block["facts"] == [] and block["coverage"] is None
    repository = FakeRegister(
        [_row(PATH, failed)], facts=[_fact(1)], notes=[NotesRecord(0, 1, 2, 10, "notes", ("P1",))]
    )
    answer = _reads(repository).document(
        DocumentRequest.build(project_id=PROJECT, drive_id=DRIVE, path=PATH)
    )
    enrichment = answer["enrichment"]
    assert (enrichment["status"], enrichment["currentness"]) == ("failed", "current")
    assert enrichment["summary"] is None and enrichment["facts"] == []
    assert enrichment["sections"] == [] and "document_facts" not in repository.calls


def test_an_unreadable_part_is_its_own_gap_and_its_section_says_so() -> None:
    notes = [
        NotesRecord(0, 1, 40, 8000, "Part one covers scope [P3].", ("P3",)),
        NotesRecord(1, 41, 80, 8000, None, (), read=False),
    ]
    record = _record(
        complete=False,
        chunks_total=3,
        chunks_done=1,
        chunks_failed=1,
        passages_total=100,
        passages_read=40,
        summary_scope="Based on 40% of the document; 1 of 3 parts not yet read; "
        "1 of 3 parts could not be read",
    )
    repository = FakeRegister([_row(PATH, record)], facts=[_fact(1)], notes=notes)
    answer = _reads(repository).document(
        DocumentRequest.build(project_id=PROJECT, drive_id=DRIVE, path=PATH)
    )
    enrichment = answer["enrichment"]
    assert enrichment["status"] == "partial"
    assert enrichment["gaps"]["unread_chunks"] == 1
    assert enrichment["gaps"]["unreadable_chunks"] == 1
    assert enrichment["coverage"]["chunks_failed"] == 1
    assert [section["read"] for section in enrichment["sections"]] == [True, False]


def test_a_number_matches_whatever_its_thousands_separators() -> None:
    printed = _fact(1, "amount", "Contract sum", "$1,250,000", quote="Contract sum $1,250,000")
    plain = _fact(2, "amount", "Allowance", "1250000", quote="Allowance 1250000")
    other = _fact(3, "amount", "Bond", "$12,500", quote="Bond $12,500")
    for query in ("1250000", "1,250,000", "$1,250,000"):
        found = matching_facts([printed, plain, other], parse_query(query), limit=5)
        assert sorted(f.ordinal for f in found) == [1, 2], query
        strengths = [match_strength(f, parse_query(query)) for f in (printed, plain)]
        assert all(s is not None and s.exact == 1 for s in strengths), query


# --- EIX-1b/1c: the serving gates and evidence first ------------------------------------

#: The EIX-1c defaults: identifiers and dates of every family structured; no summary.
DEFAULTS: Final = ServingPolicy.parse()
#: An evidence item's keys: the document's text and where it stands, the kind a hint.
EVIDENCE_KEYS: Final = {
    "fact_id",
    "kind",
    "quote",
    "locator",
    "citation",
    "citation_tag",
    "citations",
}
#: The model's fields of a fact (served only structured, or on request).
READING_KEYS: Final = {
    "subject",
    "value",
    "unit",
    "date",
    "condition",
    "modality",
    "polarity",
    "conflict_group",
}
LABELS: Final = {"reading": "model", "verified": False, "reading_status": "unverified"}


def _mixed() -> list[ServedFact]:
    """An amount, an identifier, a date and a party (two qualified kinds of four)."""
    return [
        _fact(1),
        _fact(2, "identifier", "Spec section", "03 30 00"),
        _fact(3, "date", "Bid date", "2026-12-01", when=date(2026, 12, 1)),
        _fact(4, "party", "Owner", "Synthetic Owner LLC", condition="if awarded"),
    ]


def _block(
    facts: Sequence[ServedFact] | None = None,
    *,
    record: StoredEnrichment | None = None,
    extractor_id: str = "pdf",
    policy: ServingPolicy = DEFAULTS,
    model_reading: bool = False,
) -> dict[str, Any]:
    return enrichment_block(
        record if record is not None else _record(),
        _mixed() if facts is None else facts,
        enabled=True,
        drive_id=DRIVE,
        path=PATH,
        extractor_id=extractor_id,
        policy=policy,
        model_reading=model_reading,
    )


def test_the_serving_settings_parse_closed_and_fail_closed() -> None:
    assert DEFAULTS.families == frozenset(FAMILIES)
    assert DEFAULTS.kinds == {"identifier", "date"}
    assert DEFAULTS.summary_families == frozenset()
    odd = ServingPolicy.parse(" PDF, sheet  bogus ", "amount;date", "")
    # Comma or space separated, case-insensitive; an unknown name qualifies nothing.
    assert odd.families == {"pdf", "sheet"} and odd.kinds == frozenset()
    assert odd.summary_families == frozenset()
    # Facts are never withheld (an unqualified one is evidence); the summary is.
    assert ServingPolicy.parse("", "", "").withheld("text") == ["summary"]
    assert DEFAULTS.withheld("text") == ["summary"]
    assert DEFAULTS.withheld("text", model_reading=True) == []
    assert ServingPolicy.parse(summary_families="text").withheld("text") == []
    everything = ServingPolicy.everything()
    assert everything.fact_extractors is None and everything.withheld("pdf") == []
    assert DEFAULTS.structured("pdf", "identifier") and DEFAULTS.structured("eml", "date")
    assert not DEFAULTS.structured("pdf", "amount")
    assert not ServingPolicy.parse("text").structured("pdf", "identifier")
    # A row without an extractor id is the `other` family's (`family_of("none")`).
    assert DEFAULTS.structured(None, "date")
    assert not ServingPolicy.parse("pdf").structured(None, "date")
    assert DEFAULTS.marker != everything.marker


def test_the_settings_defaults_are_the_policy_defaults() -> None:
    fields = Settings.model_fields
    assert fields["pdi_enrichment_serve_families"].default == SERVE_FAMILIES_DEFAULT
    assert fields["pdi_enrichment_serve_kinds"].default == SERVE_KINDS_DEFAULT == "identifier,date"
    assert fields["pdi_enrichment_serve_summary_families"].default == SERVE_SUMMARY_FAMILIES_DEFAULT
    assert SERVE_SUMMARY_FAMILIES_DEFAULT == ""
    assert ServingPolicy.parse(
        fields["pdi_enrichment_serve_families"].default,
        fields["pdi_enrichment_serve_kinds"].default,
        fields["pdi_enrichment_serve_summary_families"].default,
    ) == ServingPolicy(
        families=frozenset(FAMILIES),
        kinds=frozenset({"identifier", "date"}),
        summary_families=frozenset(),
    )


def test_an_evidence_item_is_document_text_with_its_location_and_no_model_field() -> None:
    block = _block()
    evidence = block["evidence"]
    assert [item["fact_id"] for item in evidence] == ["f001", "f004"]
    for item in evidence:
        assert set(item) == EVIDENCE_KEYS
        assert not READING_KEYS & set(item) and "reading" not in item
    amount = evidence[0]
    assert amount["kind"] == "amount" and amount["quote"] == "Contract sum $1,250,000"
    assert amount["locator"] == "page 2"
    assert amount["citation"] == native_passage_citation(DRIVE, PATH, "page 2")["citation"]
    assert amount["citations"] == [
        {
            "locator": "page 2",
            "quote": "Contract sum $1,250,000",
            "passage": 1,
            "citation": amount["citation"],
            "citation_tag": amount["citation_tag"],
        }
    ]
    # The document's own text only: no subject, value or condition anywhere in it.
    assert "if awarded" not in repr(evidence)


def test_structured_facts_are_the_qualified_kinds_labelled_and_never_repeated() -> None:
    block = _block()
    facts = block["facts"]
    assert [(f["fact_id"], f["kind"]) for f in facts] == [("f002", "identifier"), ("f003", "date")]
    for fact in facts:
        assert {key: fact[key] for key in LABELS} == LABELS
        assert set(fact) >= READING_KEYS
    assert facts[1]["date"] == "2026-12-01"
    served = [f["fact_id"] for f in facts] + [e["fact_id"] for e in block["evidence"]]
    assert sorted(served) == ["f001", "f002", "f003", "f004"]
    assert len(served) == len(set(served))
    # An unqualified family's identifiers are evidence, not structured.
    text_only = _block(policy=ServingPolicy.parse("text", "identifier,date", ""))
    assert text_only["facts"] == []
    assert [e["fact_id"] for e in text_only["evidence"]] == ["f002", "f001", "f003", "f004"]
    csv = _block(extractor_id="text", policy=ServingPolicy.parse("text", "identifier,date", ""))
    assert [f["fact_id"] for f in csv["facts"]] == ["f002", "f003"]


def test_the_summary_is_withheld_by_default_as_an_unverified_reading() -> None:
    block = _block()
    assert block["status"] == "enriched"
    assert block["withheld"] == ["summary"] and block["reason"] == "unverified_reading"
    assert block["reason"] != WITHHELD_REASON
    assert block["summary"] is None and block["topics"] == []
    assert block["summary_reading"] is None
    # The scope line is deterministic, never model-written: it stays.
    assert block["summary_scope"] == "Based on 100% of 4 passages"
    assert block["label"] == ENRICHMENT_LABEL and block["coverage"] is not None
    # A family qualified for summaries serves it, labelled.
    qualified = _block(policy=ServingPolicy.parse(summary_families="pdf"))
    assert qualified["withheld"] == [] and qualified["reason"] is None
    assert qualified["summary"] == "A synthetic concrete specification [P1]."
    assert qualified["summary_reading"] == LABELS


def test_model_readings_are_served_on_request_and_labelled() -> None:
    block = _block(model_reading=True)
    assert block["withheld"] == [] and block["reason"] is None
    assert block["summary"] == "A synthetic concrete specification [P1]."
    assert block["summary_reading"] == LABELS
    assert block["topics"] == ["concrete", "curing"]
    # Structured facts are unchanged; each evidence item also carries the reading.
    assert [f["fact_id"] for f in block["facts"]] == ["f002", "f003"]
    for item in block["evidence"]:
        assert set(item) == EVIDENCE_KEYS | READING_KEYS | set(LABELS)
        assert {key: item[key] for key in LABELS} == LABELS
    party = block["evidence"][1]
    assert (party["subject"], party["value"], party["condition"]) == (
        "Owner",
        "Synthetic Owner LLC",
        "if awarded",
    )


@pytest.mark.parametrize(
    "record",
    [_record(input_marker="content:0"), _record(current_marker=None), _record(status="failed")],
    ids=["re-staged", "observation-not-current", "failed"],
)
@pytest.mark.parametrize("model_reading", [False, True])
def test_stale_and_failed_records_serve_no_evidence_and_no_reading(
    record: StoredEnrichment, model_reading: bool
) -> None:
    block = _block(record=record, model_reading=model_reading)
    assert block["status"] in {"stale", "failed"}
    assert block["facts"] == [] and block["evidence"] == []
    assert block["summary"] is None and block["topics"] == [] and block["summary_reading"] is None
    assert block["withheld"] == [] and block["reason"] is None and block["label"] is None
    repository = FakeRegister(
        [_row(PATH, record)],
        facts=_mixed(),
        notes=[NotesRecord(0, 1, 2, 10, "notes", ("P1",))],
        hits=[_hit("pdf")],
    )
    reads = _reads(repository, serving=DEFAULTS)
    found = reads.corpus_search(
        CorpusSearchRequest.build(
            project_id=PROJECT, query="owner", include_model_reading=model_reading
        )
    )
    hit = found["hits"][0]
    assert hit["facts"] == [] and hit["evidence"] == [] and hit["document"]["summary"] is None
    facts = reads.facts(FactsRequest.build(project_id=PROJECT, include_model_reading=model_reading))
    assert facts["facts"] == [] and facts["evidence"] == []
    document = reads.document(
        DocumentRequest.build(
            project_id=PROJECT, drive_id=DRIVE, path=PATH, include_model_reading=model_reading
        )
    )["enrichment"]
    assert document["facts"] == [] and document["evidence"] == []
    assert document["summary"] is None and document["sections"] == []
    assert "document_facts" not in repository.calls


def test_an_ocr_amount_is_neither_a_structured_fact_nor_evidence() -> None:
    """EIX-1b E stays: an OCR'd identifier or amount is never merged into the stored
    facts, so the reads (which serve only stored facts) serve it in no form."""
    for method, expected in (("ocr_tesseract_v1", 0), ("pdf_text_v3", 1)):
        world = ServiceWorld()
        passages = [replace(p, method=method) for p in service_pages(40, plant_last=True)]
        key = world.store.add(1, passages)
        for _ in range(3):
            world.run(chunk_chars=2000)
        stored = [
            ServedFact(
                fact_id=item.fact_id,
                ordinal=ordinal,
                kind=item.fact.kind.value,
                subject=item.fact.subject,
                value=item.fact.value,
                unit=item.fact.unit,
                date=item.fact.date,
                condition=item.fact.condition,
                modality=item.fact.modality.value,
                polarity=item.fact.polarity.value,
                conflict_group=item.conflict_group,
                evidence=item.fact.evidence,
            )
            for ordinal, item in enumerate(world.stored(key).facts, 1)
        ]
        for reading in (False, True):
            block = _block(stored, model_reading=reading)
            quotes = [e["quote"] for e in block["evidence"]] + [
                c["quote"] for f in block["facts"] for c in f["citations"]
            ]
            planted = [q for q in quotes if q and "$2,500" in q]
            assert len(planted) == expected, (method, reading)
            # Never structured: an amount is not a qualified kind, OCR'd or not.
            assert block["facts"] == []


def test_the_register_serves_evidence_of_every_family_and_the_trust_note_once() -> None:
    repository = FakeRegister(
        [
            _row("a.pdf", _record(), extractor_id="pdf"),
            _row("b.pdf", _record(), extractor_id="pdf"),
        ],
        facts=_mixed(),
    )
    page = _reads(repository, serving=DEFAULTS).register(RegisterRequest.build(project_id=PROJECT))
    for record in page["records"]:
        block = record["enrichment"]
        assert block["status"] == "enriched" and block["withheld"] == ["summary"]
        assert [f["fact_id"] for f in block["facts"]] == ["f002", "f003"]
        assert [e["fact_id"] for e in block["evidence"]] == ["f001", "f004"]
    assert page["trust"] == TRUST
    assert json.dumps(page).count(TRUST) == 1


def test_the_register_serves_an_unqualified_family_s_facts_as_evidence() -> None:
    """E1: a family outside the structured gate still serves its facts, as evidence;
    the repository is asked for them (no family filter before the split)."""
    repository = FakeRegister([_row("a.pdf", _record(), extractor_id="pdf")], facts=_mixed())
    narrow = ServingPolicy.parse("text", "identifier,date", "")
    page = _reads(repository, serving=narrow).register(RegisterRequest.build(project_id=PROJECT))
    block = page["records"][0]["enrichment"]
    assert block["status"] == "enriched" and block["facts"] == []
    assert [e["fact_id"] for e in block["evidence"]] == ["f002", "f001", "f003", "f004"]
    assert "top_facts" in repository.calls


def test_a_corpus_hit_splits_its_matches_and_states_the_trust_note_once() -> None:
    repository = FakeRegister(
        [_row(PATH, _record(), extractor_id="pdf")],
        facts=[_fact(1, "quantity", "Slump", "4 inches"), _fact(2, "date", "Slump test", "2026")],
        hits=[_hit("pdf"), _hit("pdf")],
    )
    reads = _reads(repository, serving=DEFAULTS)
    found = reads.corpus_search(CorpusSearchRequest.build(project_id=PROJECT, query="slump"))
    for hit in found["hits"]:
        assert hit["document"] == {
            "summary": None,
            "summary_reading": None,
            "summary_scope": "Based on 100% of 4 passages",
            "enrichment_status": "enriched",
            "reason": "unverified_reading",
            "withheld": ["summary"],
            "label": ENRICHMENT_LABEL,
        }
        assert [f["fact_id"] for f in hit["facts"]] == ["f002"]
        assert [e["fact_id"] for e in hit["evidence"]] == ["f001"]
        assert set(hit["evidence"][0]) == EVIDENCE_KEYS
    assert found["trust"] == TRUST and json.dumps(found).count(TRUST) == 1
    asked = reads.corpus_search(
        CorpusSearchRequest.build(project_id=PROJECT, query="slump", include_model_reading=True)
    )
    first = asked["hits"][0]
    assert first["document"]["summary"] == "A synthetic concrete specification [P1]."
    assert first["document"]["summary_reading"] == LABELS and first["document"]["withheld"] == []
    assert first["evidence"][0]["subject"] == "Slump" and first["evidence"][0]["verified"] is False
    lean = reads.corpus_search(
        CorpusSearchRequest.build(project_id=PROJECT, query="slump", include_enrichment=False)
    )
    assert lean["trust"] is None


def test_the_facts_read_serves_every_kind_as_evidence_and_qualified_ones_structured() -> None:
    repository = FakeRegister(
        [
            _row("a.pdf", _record(), extractor_id="pdf"),
            _row("b.csv", _record(), extractor_id="text"),
        ],
        facts=_mixed(),
    )
    narrow = ServingPolicy.parse("text", "identifier,date", "")
    reads = _reads(repository, serving=narrow)
    page = reads.facts(FactsRequest.build(project_id=PROJECT))
    structured = {(f["fact_id"], f["file"]["path"]) for f in page["facts"]}
    evidence = {(e["fact_id"], e["file"]["path"]) for e in page["evidence"]}
    assert structured == {("f002", "b.csv"), ("f003", "b.csv")}
    assert evidence == {
        ("f001", "a.pdf"),
        ("f002", "a.pdf"),
        ("f003", "a.pdf"),
        ("f004", "a.pdf"),
        ("f001", "b.csv"),
        ("f004", "b.csv"),
    }
    for item in page["evidence"]:
        assert set(item) == EVIDENCE_KEYS | {"file", "enrichment"}
    for item in page["facts"]:
        assert {key: item[key] for key in LABELS} == LABELS
    assert page["served_kinds"] == ["date", "identifier"] and page["served_families"] == ["text"]
    assert page["trust"] == TRUST and json.dumps(page).count(TRUST) == 1
    assert "status" not in page
    # A kind not structured is a search hint over the evidence, never `withheld`.
    amounts = reads.facts(FactsRequest.build(project_id=PROJECT, kind="amount"))
    assert amounts["facts"] == []
    assert {e["fact_id"] for e in amounts["evidence"]} == {"f001"}
    asked = reads.facts(
        FactsRequest.build(project_id=PROJECT, kind="party", include_model_reading=True)
    )
    assert {e["value"] for e in asked["evidence"]} == {"Synthetic Owner LLC"}
    assert all(e["reading_status"] == "unverified" for e in asked["evidence"])


def test_the_document_read_serves_evidence_and_readings_only_on_request() -> None:
    facts = [*_mixed(), _fact(5, value="$12", group="g1"), _fact(6, value="$13", group="g1")]
    facts += [
        _fact(7, "date", "Start", "2027-01-02", group="g2"),
        _fact(8, "date", "Start", "2027-02-01", group="g2"),
    ]
    repository = FakeRegister(
        [_row(PATH, _record(fact_count=8), extractor_id="pdf")],
        facts=facts,
        notes=[NotesRecord(0, 1, 2, 10, "notes [P1].", ("P1",))],
    )
    reads = _reads(repository, serving=DEFAULTS)
    answer = reads.document(DocumentRequest.build(project_id=PROJECT, drive_id=DRIVE, path=PATH))
    enrichment = answer["enrichment"]
    assert enrichment["status"] == "enriched"
    assert enrichment["withheld"] == ["summary"] and enrichment["reason"] == "unverified_reading"
    assert enrichment["summary"] is None and enrichment["topics"] == []
    assert enrichment["summary_citations"] == [] and enrichment["sections"] == []
    assert [f["fact_id"] for f in enrichment["facts"]] == ["f002", "f003", "f007", "f008"]
    assert [e["fact_id"] for e in enrichment["evidence"]] == ["f001", "f004", "f005", "f006"]
    # A conflict group is a model reading: only structured facts' groups by default.
    assert enrichment["conflicts"] == [{"conflict_group": "g2", "fact_ids": ["f007", "f008"]}]
    assert answer["trust"] == TRUST and json.dumps(answer).count(TRUST) == 1
    asked = reads.document(
        DocumentRequest.build(
            project_id=PROJECT, drive_id=DRIVE, path=PATH, include_model_reading=True
        )
    )["enrichment"]
    assert asked["withheld"] == [] and asked["summary_reading"] == LABELS
    assert asked["summary"] == "A synthetic concrete specification [P1]."
    assert asked["sections"][0]["notes"] == "notes [P1]." and asked["topics"]
    assert [g["conflict_group"] for g in asked["conflicts"]] == ["g1", "g2"]
    assert all(e["reading"] == "model" for e in asked["evidence"])


def test_the_model_reading_flag_must_be_a_boolean() -> None:
    builders = (
        lambda flag: RegisterRequest.build(project_id=PROJECT, include_model_reading=flag),
        lambda flag: CorpusSearchRequest.build(
            project_id=PROJECT, query="x", include_model_reading=flag
        ),
        lambda flag: FactsRequest.build(project_id=PROJECT, include_model_reading=flag),
        lambda flag: DocumentRequest.build(
            project_id=PROJECT, drive_id=DRIVE, path=PATH, include_model_reading=flag
        ),
    )
    for build in builders:
        assert build(True).include_model_reading is True
        for bad in ("true", 1, None):
            with pytest.raises(InvalidRequestError):
                build(bad)


def test_a_facts_cursor_is_bound_to_the_serving_gates_and_the_reading_flag() -> None:
    facts = [_fact(n, "identifier", "Spec section", f"0{n} 00 00") for n in range(1, 6)]
    repository = FakeRegister([_row("b.csv", _record(), extractor_id="text")], facts=facts)
    first = _reads(repository, serving=DEFAULTS).facts(
        FactsRequest.build(project_id=PROJECT, limit=2)
    )
    assert first["next_cursor"]
    same = _reads(repository, serving=DEFAULTS).facts(
        FactsRequest.build(project_id=PROJECT, limit=2, cursor=first["next_cursor"])
    )
    assert [f["fact_id"] for f in same["facts"]] == ["f003", "f004"]
    narrower = _reads(repository, serving=ServingPolicy.parse(kinds="identifier"))
    with pytest.raises(ConflictError):
        narrower.facts(FactsRequest.build(project_id=PROJECT, limit=2, cursor=first["next_cursor"]))
    with pytest.raises(ConflictError):
        _reads(repository, serving=DEFAULTS).facts(
            FactsRequest.build(
                project_id=PROJECT, limit=2, cursor=first["next_cursor"], include_model_reading=True
            )
        )


def test_a_document_cursor_is_bound_to_the_serving_gates_and_the_reading_flag() -> None:
    facts = [_fact(n, "identifier", "Spec section", f"{n:02d} 00 00") for n in range(1, 206)]
    repository = FakeRegister([_row(PATH, _record(fact_count=205), extractor_id="text")], facts)
    first = _reads(repository, serving=DEFAULTS).document(
        DocumentRequest.build(project_id=PROJECT, drive_id=DRIVE, path=PATH)
    )
    assert first["next_cursor"]
    wider = _reads(repository, serving=ServingPolicy.parse(summary_families="text"))
    with pytest.raises(ConflictError):
        wider.document(
            DocumentRequest.build(
                project_id=PROJECT, drive_id=DRIVE, path=PATH, cursor=first["next_cursor"]
            )
        )
    with pytest.raises(ConflictError):
        _reads(repository, serving=DEFAULTS).document(
            DocumentRequest.build(
                project_id=PROJECT,
                drive_id=DRIVE,
                path=PATH,
                cursor=first["next_cursor"],
                include_model_reading=True,
            )
        )


def test_an_unavailable_summary_is_its_own_status_with_its_facts() -> None:
    record = _record(
        status="summary_unavailable",
        complete=False,
        summary_text=None,
        summary_scope="Based on 100% of 4 passages; summary unavailable",
        topics=(),
    )
    assert served_status(record, enabled=True) is ServedStatus.SUMMARY_UNAVAILABLE
    block = _block(record=record, extractor_id="text", model_reading=True)
    assert block["status"] == "summary_unavailable" and block["summary"] is None
    assert block["summary_reading"] is None
    assert block["summary_scope"] == "Based on 100% of 4 passages; summary unavailable"
    assert [f["fact_id"] for f in block["facts"]] == ["f002", "f003"]


def _hit(extractor: str) -> NativeHit:
    return NativeHit(
        DRIVE, "r", "native", "ws", PATH, "v1", SHA, extractor, 2, "page 2", "slump", 0.5
    )


# --- EIX-1c: the counts a policy serves --------------------------------------------------


def test_serving_counts_project_stored_records_per_family_and_kind() -> None:
    documents = [
        (_record(), "pdf", _mixed()),
        (_record(), "text", _mixed()),
        (_record(input_marker="content:0"), "pdf", _mixed()),
        (_record(status="failed"), "eml", _mixed()),
        (None, "pdf", ()),
    ]
    counts = serving_counts(documents, DEFAULTS)
    assert counts["documents"] == 5 and counts["documents_serving"] == 2
    assert counts["documents_not_serving"] == {"failed": 1, "pending": 1, "stale": 1}
    assert (counts["structured"], counts["evidence"]) == (4, 4)
    assert (counts["summaries_served"], counts["summaries_withheld"]) == (0, 2)
    assert counts["by_family"] == {
        "pdf": {"documents": 1, "evidence": 2, "structured": 2, "summaries_served": 0},
        "text": {"documents": 1, "evidence": 2, "structured": 2, "summaries_served": 0},
    }
    assert list(counts["by_kind"]) == ["identifier", "amount", "date", "party"]
    assert counts["by_kind"]["amount"] == {"evidence": 2, "structured": 0}
    assert counts["by_kind"]["date"] == {"evidence": 0, "structured": 2}
    assert counts["policy"] == DEFAULTS.marker and counts["model_reading"] is False
    narrow = serving_counts(documents, ServingPolicy.parse("text", "identifier", "text"))
    assert (narrow["structured"], narrow["evidence"]) == (1, 7)
    assert (narrow["summaries_served"], narrow["summaries_withheld"]) == (1, 1)
    asked = serving_counts(documents, DEFAULTS, model_reading=True)
    assert asked["summaries_served"] == 2 and asked["summaries_withheld"] == 0
    # Counts only: no text of a record or fact leaves the helper.
    text = json.dumps(counts)
    assert "Contract sum" not in text and "synthetic concrete" not in text
