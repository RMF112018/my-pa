"""WP-PDI-3: the eight `project_documents.*` reads against a live server (PDI-PLAT-12-14, 17).

The `database` tier, on a disposable head-migrated clone: real admission (the
WP-PDI-1/2 service over a synthetic files workspace), then the reads through the
real `SqlProjectDocumentReads` on one transaction, exactly as the handler runs
them. Every name, id, eTag and passage here is SYNTHETIC.
"""

from __future__ import annotations

import base64
import json
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import pytest
from sqlalchemy import Engine, event, text

from my_pa.application import project_document_reads as reads_module
from my_pa.application.errors import (
    ApplicationError,
    ConflictError,
    InvalidRequestError,
    NotFoundError,
)
from my_pa.application.project_document_reads import (
    ChangesRequest,
    ContentSearchRequest,
    CoverageRequest,
    FamilyRequest,
    ProjectDocumentReads,
    ReadRequest,
    RelatedRequest,
    SearchRequest,
    StatusRequest,
)
from my_pa.contracts.ports import ProjectDocumentMirrorRepository
from my_pa.domain.common.citation import place_words
from my_pa.domain.project_documents.contract import PublicationKind
from my_pa.domain.project_documents.mirror import BindingStatus, MirrorBinding, MirrorCoverage
from my_pa.infrastructure.file_workspace.store import FilesystemFileWorkspaceStore
from my_pa.infrastructure.persistence.project_document_mirror import (
    UnregisteredProjectDocumentMirror,
)
from my_pa.infrastructure.persistence.project_document_reads import SqlProjectDocumentReads
from tests import pdi_publication_samples as samples
from tests.database.test_project_documents import (
    OTHER,
    PRINCIPAL,
    Scene,
    _Clock,
    _CountingStore,
    _project,
    _service,
)
from tests.pdi_publication_samples import (
    DRIVES,
    Enrichment,
    Item,
    SyntheticProject,
    two_libraries,
)

pytestmark = pytest.mark.database

INDEX: Final = PublicationKind.INDEX
ENRICHMENT: Final = PublicationKind.ENRICHMENT
CONTENT: Final = PublicationKind.CONTENT
ALL: Final = (INDEX, ENRICHMENT, CONTENT)
TEAM: Final = DRIVES["Team"]
SHARED: Final = DRIVES["Shared"]
SECOND_ROOT: Final = "Synthetic/PDI2/TST/DOCUMENT_INTELLIGENCE"
NOW: Final = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)

TEAM_ITEMS: Final = (
    Item("F-bids", "Team/Bids", "etag-fb", kind="folder"),
    Item("E-1", "Team/Bids/Electrical bid leveling.pdf", "etag-e1"),
    Item("G-1", "Team/Bids/Bid Leveling.xlsx", "etag-g1"),
    Item("G-2", "Team/Mechanical/Mechanical bid leveling.pdf", "etag-g2"),
    Item("P-1", "Team/Electrical/Panel Schedule E-101.pdf", "etag-p1"),
    Item("R-1", "Team/RFIs/RFI-012 Response.pdf", "etag-r1"),
    Item("D-1", "Team/Drawings/Site drawing.pdf", "etag-d1"),
    Item("SAME", "Team/Same Team Copy.pdf", "etag-same-team"),
)
SHARED_ITEMS: Final = (
    Item("S-1", "Shared/Electrical/Letter.docx", "etag-s1"),
    Item("SAME", "Shared/Same Shared Copy.pdf", "etag-same-shared"),
)
ENRICHED: Final = {
    "Team": (
        Enrichment("E-1", "etag-e1", doc_type="Bid Leveling"),
        Enrichment("G-1", "etag-g1", doc_type="Bid Leveling"),
    ),
}
E1_PASSAGES: Final = (
    ("page:1", "The electrical scope includes switchgear, conduit and lighting fixtures."),
    ("page:2", "Exclusions: trenching and utility fees. " + "Filler text. " * 200),
)
P1_PASSAGES: Final = (("page:1", "Panel schedule for lighting circuits; switchgear by others."),)


@pytest.fixture
def scene(migrated_engine: Engine, tmp_path: Path) -> Iterator[Scene]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    project = SyntheticProject(workspace, _project(migrated_engine))
    store = _CountingStore(FilesystemFileWorkspaceStore(workspace, disk_reserve_bytes=0))
    clock = _Clock()
    yield Scene(
        migrated_engine,
        workspace,
        project,
        clock,
        store,
        _service(migrated_engine, store, clock),  # type: ignore[arg-type]
    )


def _publish(
    scene: Scene,
    *,
    team: tuple[Item, ...] = TEAM_ITEMS,
    observed: str = "2026-12-01T00:00:00Z",
    content: bool = True,
) -> str:
    idx = scene.project.index(two_libraries(team, SHARED_ITEMS), observed=observed)
    enr = scene.project.enrichment(ENRICHED, dependency=idx, observed=observed)
    scene.project.point(INDEX, idx)
    scene.project.point(ENRICHMENT, enr)
    if content:
        e1 = scene.project.content_object("Team", "E-1", "etag-e1", E1_PASSAGES)
        p1 = scene.project.content_object("Team", "P-1", "etag-p1", P1_PASSAGES)
        c1 = scene.project.content([e1.upsert(), p1.upsert()], [e1, p1], index=idx)
        scene.project.point(CONTENT, c1)
    return idx


def _ready(scene: Scene, *, content: bool = True) -> str:
    idx = _publish(scene, content=content)
    scene.register(enable=ALL)
    report = scene.settle()
    assert report["index_admitted"] == 1, report
    return idx


def _call(
    scene: Scene,
    method: str,
    request: object,
    principal: str = PRINCIPAL,
    *,
    mirror: ProjectDocumentMirrorRepository | None = None,
    grants: tuple[tuple[str, str | None], ...] | None = None,
) -> Any:  # noqa: ANN401
    with scene.engine.begin() as connection:
        reads = ProjectDocumentReads(
            SqlProjectDocumentReads(connection),
            principal_id=principal,
            grants=grants,
            now=NOW,
            mirror=mirror if mirror is not None else UnregisteredProjectDocumentMirror(),
        )
        return getattr(reads, method)(request)


def _search(scene: Scene, query: str, **fields: object) -> dict[str, Any]:
    request = SearchRequest.build(project_id=scene.project_id, query=query, **fields)
    result: dict[str, Any] = _call(scene, "search", request)
    return result


def _names(result: dict[str, Any]) -> list[str]:
    return [hit["name"] for hit in result["hits"]]


def _content(scene: Scene, query: str, **fields: object) -> dict[str, Any]:
    request = ContentSearchRequest.build(project_id=scene.project_id, query=query, **fields)
    result: dict[str, Any] = _call(scene, "content_search", request)
    return result


def _read(scene: Scene, drive: str, item: str, **fields: object) -> dict[str, Any]:
    request = ReadRequest.build(project_id=scene.project_id, drive_id=drive, item_id=item, **fields)
    result: dict[str, Any] = _call(scene, "read", request)
    return result


# --- search: relevance (PLAT-13) ------------------------------------------------------


def test_the_role_alternative_query_ranks_the_subject_match_first(scene: Scene) -> None:
    """ "electrical bid leveling scope comparison": electrical is required, roles rank."""
    _ready(scene)
    result = _search(scene, "electrical bid leveling scope comparison")
    names = _names(result)
    assert names[0] == "Electrical bid leveling.pdf"
    # Every hit says electrical; generic leveling files are not served.
    assert "Bid Leveling.xlsx" not in names
    assert "Mechanical bid leveling.pdf" not in names
    assert set(names) == {
        "Electrical bid leveling.pdf",
        "Panel Schedule E-101.pdf",
        "Letter.docx",
    }
    assert result["query"] == {
        "required": ["electrical"],
        "ranking_only": ["bid", "leveling", "scope", "comparison"],
        "match": "auto",
    }
    assert result["explanation"] == "matched"


def test_role_words_alone_are_all_required_and_match_all_is_strict(scene: Scene) -> None:
    _ready(scene)
    assert set(_names(_search(scene, "bid leveling"))) == {
        "Electrical bid leveling.pdf",
        "Bid Leveling.xlsx",
        "Mechanical bid leveling.pdf",
    }
    strict = _search(scene, "electrical bid leveling scope comparison", match="all")
    assert strict["hits"] == []
    assert strict["explanation"] == "no_match"


def test_and_is_the_default(scene: Scene) -> None:
    _ready(scene)
    assert _names(_search(scene, "electrical panel")) == ["Panel Schedule E-101.pdf"]
    assert _search(scene, "electrical nonexistentword")["hits"] == []


def test_codes_and_extensions_match_as_adjacent_tokens(scene: Scene) -> None:
    _ready(scene)
    assert _names(_search(scene, "E-101")) == ["Panel Schedule E-101.pdf"]
    assert _names(_search(scene, "RFI-012")) == ["RFI-012 Response.pdf"]
    assert _names(_search(scene, "leveling", extension="xlsx")) == ["Bid Leveling.xlsx"]
    assert _names(_search(scene, "Bid Leveling.xlsx")) == ["Bid Leveling.xlsx"]
    # A plural query word also matches the singular.
    assert _names(_search(scene, "drawings")) == ["Site drawing.pdf"]


def test_name_outranks_path_and_an_exact_id_ranks_first(scene: Scene) -> None:
    _ready(scene)
    # "electrical" is in E-1's and P... names: E-1 name; P-1 and S-1 only in the path.
    names = _names(_search(scene, "electrical"))
    assert names[0] == "Electrical bid leveling.pdf"
    exact = _search(scene, "R-1")
    assert exact["hits"][0]["item_id"] == "R-1"
    assert exact["hits"][0]["exact_match"] is True


def test_unenriched_files_are_searchable_and_filters_constrain(scene: Scene) -> None:
    _ready(scene)
    hits = _search(scene, "leveling")["hits"]
    enrichment = {hit["item_id"]: hit["enrichment"] for hit in hits}
    assert enrichment["G-2"] is None
    assert enrichment["E-1"]["evidence_kind"] == "metadata_classification"
    assert enrichment["E-1"]["advisory"] is True
    assert {
        hit["item_id"] for hit in _search(scene, "leveling", enrichment="unenriched")["hits"]
    } == {"G-2"}
    assert {
        hit["item_id"] for hit in _search(scene, "leveling", doc_type="bid leveling")["hits"]
    } == {
        "E-1",
        "G-1",
    }
    assert _search(scene, "electrical", drive_id=SHARED)["hits"][0]["item_id"] == "S-1"


def test_a_search_hit_carries_the_plat14_citation_fields(scene: Scene) -> None:
    _ready(scene)
    hit = _search(scene, "electrical bid leveling")["hits"][0]
    status = scene.service.status(PRINCIPAL, scene.project_id)
    assert hit["index_publication_id"] == status.kinds[INDEX].active_publication_id
    assert hit["enrichment_publication_id"] == status.kinds[ENRICHMENT].active_publication_id
    assert hit["content_publication_id"] == status.kinds[CONTENT].active_publication_id
    assert hit["source_etag"] == "etag-e1"
    assert hit["evidence_kind"] == "indexed_metadata"
    assert hit["current_eligibility"] == "current_exact_version"
    assert hit["coverage"] == {"enrichment": "current_content", "content": "complete_for_profile"}
    assert hit["authority"] == "not_an_approval"
    assert hit["web_url"] is None or hit["web_url"].startswith("https://")
    assert "?" not in json.dumps(hit["web_url"])
    # What a person reads, and the tag to hand in (owner, 2026-12-31), beside the native ids.
    assert hit["citation"] == "File Electrical bid leveling.pdf"
    where = f"{TEAM}/E-1" if hit["web_url"] is None else f"file: {hit['web_url']}"
    assert hit["citation_tag"] == f"[{where} | {hit['citation']}]"


def test_every_hit_and_record_carries_a_citation(scene: Scene) -> None:
    _ready(scene)
    for hit in _search(scene, "pdf")["hits"]:
        assert hit["citation"].startswith("File ")
        assert hit["citation_tag"].endswith(f" | {hit['citation']}]")
    for hit in _content(scene, "switchgear")["hits"]:
        assert hit["citation"].endswith(f", {place_words(hit['locator'])}")
    read = _read(scene, TEAM, "E-1", locators=["page:1"], include_history=True)
    for cited in (read["item"], read["current"], *read["passages"], *read["history"]):
        assert cited["citation"].startswith("File "), cited
    assert read["passages"][0]["citation"].endswith(", page 1")


# --- limits and cursors (PLAT-13/17) ------------------------------------------------------


def test_limits_are_enforced_at_the_server_boundary(scene: Scene) -> None:
    project = scene.project_id
    assert SearchRequest.build(project_id=project, query="x").limit == 25
    assert SearchRequest.build(project_id=project, query="x", limit=50).limit == 50
    assert ContentSearchRequest.build(project_id=project, query="x").limit == 10
    assert ContentSearchRequest.build(project_id=project, query="x", limit=30).limit == 30
    assert ChangesRequest.build(project_id=project, limit=50).limit == 50
    for refused in (
        lambda: SearchRequest.build(project_id=project, query="x", limit=51),
        lambda: SearchRequest.build(project_id=project, query="x", limit=0),
        lambda: ContentSearchRequest.build(project_id=project, query="x", limit=31),
        lambda: ContentSearchRequest.build(project_id=project, query="x", excerpt_chars=1201),
        lambda: ChangesRequest.build(project_id=project, limit=51),
        lambda: FamilyRequest.build(project_id=project, drive_id=TEAM, item_id="E-1", limit=51),
        lambda: SearchRequest.build(project_id=project, query="x" * 201),
    ):
        with pytest.raises(InvalidRequestError):
            refused()


def test_pages_follow_the_total_order_without_duplicates(scene: Scene) -> None:
    _ready(scene)
    full = [hit["item_id"] for hit in _search(scene, "pdf")["hits"]]
    assert len(full) >= 5
    seen: list[str] = []
    cursor = None
    while True:
        page = _search(scene, "pdf", limit=2, cursor=cursor)
        seen.extend(hit["item_id"] for hit in page["hits"])
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == full


def _tamper(token: str) -> str:
    raw = json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
    raw["p"][0] = raw["p"][0] + 1
    return base64.urlsafe_b64encode(json.dumps(raw).encode()).decode().rstrip("=")


def test_a_tampered_or_rebound_cursor_is_refused(scene: Scene) -> None:
    _ready(scene)
    token = _search(scene, "pdf", limit=1)["next_cursor"]
    assert token is not None
    with pytest.raises(InvalidRequestError):
        _search(scene, "pdf", limit=1, cursor=_tamper(token))
    with pytest.raises(InvalidRequestError):
        _search(scene, "pdf", limit=1, cursor=token[:-3])
    # Another query, filter or project: the binding does not match.
    with pytest.raises(ConflictError):
        _search(scene, "leveling", limit=1, cursor=token)
    with pytest.raises(ConflictError):
        _search(scene, "pdf", limit=1, cursor=token, extension="pdf")


def test_a_head_change_answers_stale_cursor(scene: Scene) -> None:
    _ready(scene)
    token = _search(scene, "pdf", limit=1)["next_cursor"]
    newer = scene.project.index(
        two_libraries(TEAM_ITEMS[:-1], SHARED_ITEMS), observed="2026-12-05T00:00:00Z"
    )
    scene.project.point(INDEX, newer)
    scene.settle()
    stale = _search(scene, "pdf", limit=1, cursor=token)
    assert stale["explanation"] == "stale_cursor"
    assert stale["cursor_state"] == "stale_cursor"
    assert stale["hits"] == []


def test_a_continuation_rechecks_scope(scene: Scene) -> None:
    """Another Principal replaying a cursor meets `not_found` before any binding check."""
    _ready(scene)
    token = _search(scene, "pdf", limit=1)["next_cursor"]
    request = SearchRequest.build(project_id=scene.project_id, query="pdf", limit=1, cursor=token)
    with pytest.raises(NotFoundError):
        _call(scene, "search", request, principal=OTHER)


# --- scope (PLAT-17) ----------------------------------------------------------------------


def _second_scene(scene: Scene, tmp_path: Path) -> Scene:
    """Another registered, admitted project of the same Principal, at its own root in
    the same `mcp` workspace, whose files reuse the first project's drive ids and the
    bare item id `E-1`.

    The same workspace, as in production: every admission pass walks every
    registration of the Principal, so a second service over another directory
    would observe the first project's pointer as `not_published` (WP-PDI-7: then
    `stale`, never `ready`)."""
    del tmp_path  # the shared workspace replaced a separate directory (WP-PDI-7)
    workspace = scene.workspace
    # One registration per (Principal, workspace, root): the second project sits
    # at its own synthetic root (the sample writer reads the constant at init).
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(samples, "SYNTHETIC_ROOT", SECOND_ROOT)
        project = SyntheticProject(workspace, _project(scene.engine))
    store = _CountingStore(FilesystemFileWorkspaceStore(workspace, disk_reserve_bytes=0))
    clock = _Clock()
    other = Scene(
        scene.engine,
        workspace,
        project,
        clock,
        store,
        _service(scene.engine, store, clock),  # type: ignore[arg-type]
    )
    idx = project.index(
        two_libraries((Item("E-1", "Team/Other secret electrical.pdf", "etag-x1"),)),
        observed="2026-12-01T00:00:00Z",
    )
    project.point(INDEX, idx)
    x1 = project.content_object("Team", "E-1", "etag-x1", (("page:1", "Secret switchgear."),))
    project.point(CONTENT, project.content([x1.upsert()], [x1], index=idx))
    other.service.register(
        PRINCIPAL, other.project_id, workspace_id="mcp", project_root=SECOND_ROOT
    )
    for kind in ALL:
        other.service.set_enabled(PRINCIPAL, other.project_id, kind, enabled=True)
    assert other.settle()["index_admitted"] == 1
    return other


def test_no_cross_project_or_cross_drive_leak(scene: Scene, tmp_path: Path) -> None:
    _ready(scene)
    other = _second_scene(scene, tmp_path)
    # The other project answers its own file; this one never sees it.
    assert _names(_search(other, "electrical")) == ["Other secret electrical.pdf"]
    assert "Other secret electrical.pdf" not in _names(_search(scene, "secret electrical"))
    assert _search(scene, "secret")["hits"] == []
    assert _search(scene, "secret")["explanation"] == "no_match"
    assert {h["source_etag"] for h in _content(scene, "switchgear")["hits"]} == {
        "etag-e1",
        "etag-p1",
    }
    assert _content(scene, "secret")["hits"] == []
    # The same bare (drive, item) in two projects: each read answers only its own.
    assert _read(scene, TEAM, "E-1")["current"]["name"] == "Electrical bid leveling.pdf"
    assert _read(other, TEAM, "E-1")["current"]["name"] == "Other secret electrical.pdf"
    with pytest.raises(NotFoundError):
        _read(other, TEAM, "P-1")
    # Counts are per project: the other project's file is not in this one's totals.
    coverage = _call(scene, "coverage", CoverageRequest.build(project_id=scene.project_id))
    assert coverage["totals"]["current_files"] == 9
    mine = _call(other, "coverage", CoverageRequest.build(project_id=other.project_id))
    assert mine["totals"]["current_files"] == 1
    # The same bare id on another drive is another item; a wrong drive is not_found.
    assert _read(scene, TEAM, "SAME")["current"]["name"] == "Same Team Copy.pdf"
    assert _read(scene, SHARED, "SAME")["current"]["name"] == "Same Shared Copy.pdf"
    with pytest.raises(NotFoundError):
        _read(scene, SHARED, "E-1")
    # Another Principal: the project is not_found, exactly as an unknown project is.
    errors = []
    for project_id, principal in (
        (scene.project_id, OTHER),
        (_project(scene.engine), PRINCIPAL),
        (_project(scene.engine, OTHER), PRINCIPAL),
    ):
        with pytest.raises(NotFoundError) as caught:
            _call(scene, "status", StatusRequest.build(project_id=project_id), principal)
        errors.append((type(caught.value), caught.value.safe_details, str(caught.value)))
    assert len(set(errors)) == 1


def test_withheld_items_stay_excluded_current_and_history(scene: Scene) -> None:
    idx = _ready(scene)
    scene.service.withhold(PRINCIPAL, scene.project_id, TEAM, "E-1", "access_revoked")
    assert "E-1" not in {hit["item_id"] for hit in _search(scene, "leveling")["hits"]}
    withheld = _read(scene, TEAM, "E-1", include_history=True)
    assert withheld["item"] is None
    assert withheld["explanation"] == "permission_unavailable"
    assert "history" not in withheld
    assert all(hit["item_id"] != "E-1" for hit in _content(scene, "switchgear")["hits"])
    assert _content(scene, "switchgear", versions="historical")["hits"] == []
    # An INDEX advance that changes E-1 does not bring it back, nor list it as a change.
    team = tuple(
        Item(i.item_id, i.path, "etag-e1b", kind=i.kind) if i.item_id == "E-1" else i
        for i in TEAM_ITEMS
    )
    newer = scene.project.index(two_libraries(team, SHARED_ITEMS), observed="2026-12-05T00:00:00Z")
    scene.project.point(INDEX, newer)
    scene.settle()
    changes = _call(scene, "changes", ChangesRequest.build(project_id=scene.project_id))
    assert all(event["item_id"] != "E-1" for event in changes["events"])
    assert changes["from_publication_id"] == idx
    assert _content(scene, "switchgear", versions="historical")["hits"] == []
    assert "E-1" not in {hit["item_id"] for hit in _search(scene, "leveling")["hits"]}


def test_a_producer_removed_withholding_excludes_an_item_still_present(scene: Scene) -> None:
    """A producer `removed` invalidation withholds the item while its INDEX presence
    stays `current`: only the withholding guard keeps it out of every read."""
    idx = scene.project.index(
        two_libraries(TEAM_ITEMS, SHARED_ITEMS), observed="2026-12-01T00:00:00Z"
    )
    enr = scene.project.enrichment(ENRICHED, dependency=idx, observed="2026-12-01T00:00:00Z")
    scene.project.point(INDEX, idx)
    scene.project.point(ENRICHMENT, enr)
    e1 = scene.project.content_object("Team", "E-1", "etag-e1", E1_PASSAGES)
    p1 = scene.project.content_object("Team", "P-1", "etag-p1", P1_PASSAGES)
    c1 = scene.project.content([e1.upsert(), p1.upsert()], [e1, p1], index=idx)
    scene.project.point(CONTENT, c1)
    scene.register(enable=ALL)
    scene.settle()
    assert "E-1" in {hit["item_id"] for hit in _search(scene, "leveling")["hits"]}
    c2 = scene.project.content(
        [e1.invalidate("removed")], [], index=idx, predecessor=c1, observed="2026-12-04T00:00:00Z"
    )
    scene.project.point(CONTENT, c2, previous=c1)
    assert scene.settle()["content_admitted"] == 1
    assert "E-1" not in {hit["item_id"] for hit in _search(scene, "leveling")["hits"]}
    assert _read(scene, TEAM, "E-1")["explanation"] == "permission_unavailable"
    assert all(hit["item_id"] != "E-1" for hit in _content(scene, "switchgear")["hits"])


# --- content search (PLAT-13/14) ----------------------------------------------------------


def test_content_search_returns_bounded_exact_cited_excerpts(scene: Scene) -> None:
    _ready(scene)
    result = _content(scene, "switchgear")
    assert result["mode_applied"] == "lexical"
    assert result["semantic_readiness"] == "disabled"
    assert {(hit["item_id"], hit["locator"]) for hit in result["hits"]} == {
        ("E-1", "page:1"),
        ("P-1", "page:1"),
    }
    hit = result["hits"][0]
    assert hit["evidence_kind"] == "source_passage_as_captured"
    assert hit["current_eligibility"] == "current_exact_version"
    assert hit["retrieval"] == "lexical"
    assert hit["version_key"].startswith("v_")
    assert hit["content_publication_id"].startswith("cnt_")
    assert hit["index_publication_id"].startswith("idx_")
    assert hit["coverage"] == "complete_for_profile"
    # The long passage: an exact substring, clamped to the requested size.
    long = _content(scene, "trenching", excerpt_chars=100)["hits"][0]
    assert long["excerpt_truncated"] is True
    assert len(long["excerpt"]) == 100
    assert "trenching" in long["excerpt"]
    full = E1_PASSAGES[1][1]
    assert full[long["excerpt_start"] : long["excerpt_end"]] == long["excerpt"]


def _passage_plans(scene: Scene, query: str, **fields: object) -> list[str]:
    """EXPLAIN (no ANALYZE) of every ranked-passage statement one content search runs.

    Taken with sequential scans off, so the plan shows which index each step
    *can* use (the synthetic corpus is too small for the costs to decide);
    whether a passage's text is parsed per row does not depend on the costs.
    """
    captured: list[tuple[str, Any]] = []

    def grab(conn: Any, cursor: Any, statement: str, parameters: Any, *_: Any) -> None:  # noqa: ANN401
        if "pdi_matched_passages" in statement or "ts_rank_cd" in statement:
            captured.append((statement, parameters))

    event.listen(scene.engine, "before_cursor_execute", grab)
    try:
        _content(scene, query, **fields)
    finally:
        event.remove(scene.engine, "before_cursor_execute", grab)
    assert captured
    plans = []
    for statement, parameters in captured:
        with scene.engine.begin() as connection:
            connection.execute(text("SET LOCAL enable_seqscan = off"))
            cursor = connection.connection.cursor()
            cursor.execute("EXPLAIN " + statement, parameters)
            plans.append("\n".join(str(row[0]) for row in cursor.fetchall()))
    return plans


def _subplan(plan: str, header: str) -> str:
    """The lines of `plan` under the node `header` (deeper indentation only)."""
    lines = plan.splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == header)
    depth = len(lines[start]) - len(lines[start].lstrip())
    body = []
    for line in lines[start + 1 :]:
        if len(line) - len(line.lstrip()) <= depth:
            break
        body.append(line)
    return "\n".join(body)


@pytest.mark.parametrize("versions", ["current", "historical"])
def test_the_passage_search_matches_through_the_stored_vector_index_first(
    scene: Scene, versions: str
) -> None:
    """WP-PDI-13 E4: a deterministic plan guard for the lexical passage search.

    The 41-50 s tails came from plans that parsed every candidate passage's text
    per query (`to_tsvector` in a per-row filter, and again in the rank of every
    match) and reached the CONTENT projection by a key it could not seek. The
    search now matches in a materialized CTE over the passages alone, on the
    stored vector (which the GIN index of `3f8a6d2c9e17` serves; whether the
    planner picks it is a cost decision the tiny synthetic corpus cannot make,
    so the migration test pins the index and the handoff measures its use at
    scale), ranks the stored vectors, and seeks the projection by version.
    """
    _ready(scene)
    for plan in _passage_plans(scene, "switchgear", versions=versions):
        assert "to_tsvector" not in plan, plan
        assert "CTE pdi_matched_passages" in plan, plan
        cte = _subplan(plan, "CTE pdi_matched_passages")
        scans = [line for line in cte.splitlines() if " on " in line]
        assert scans and all(" on project_document_content_passages " in line for line in scans), (
            cte
        )
        assert "search_vector @@" in cte, cte
        if versions == "current":
            assert "project_document_content_current_by_version" in plan, plan


def test_semantic_and_hybrid_without_the_switch_never_report_a_semantic_success(
    scene: Scene,
) -> None:
    _ready(scene)
    semantic = _content(scene, "switchgear", mode="semantic")
    assert semantic["hits"] == []
    assert semantic["explanation"] == "semantic_unavailable"
    assert semantic["mode_applied"] is None
    assert semantic["warnings"] == ["semantic_unavailable", "semantic_disabled"]
    hybrid = _content(scene, "switchgear", mode="hybrid")
    assert hybrid["mode_applied"] == "lexical"
    assert hybrid["warnings"][:2] == ["semantic_unavailable_lexical_fallback", "semantic_disabled"]
    assert {hit["retrieval"] for hit in hybrid["hits"]} == {"lexical"}


def test_historical_passages_only_on_explicit_request_and_labelled(scene: Scene) -> None:
    _ready(scene)
    team = tuple(
        Item(i.item_id, i.path, "etag-e1b", kind=i.kind) if i.item_id == "E-1" else i
        for i in TEAM_ITEMS
    )
    newer = scene.project.index(two_libraries(team, SHARED_ITEMS), observed="2026-12-05T00:00:00Z")
    scene.project.point(INDEX, newer)
    scene.settle()
    current = _content(scene, "switchgear")
    assert {hit["item_id"] for hit in current["hits"]} == {"P-1"}
    history = _content(scene, "switchgear", versions="historical")
    assert {hit["item_id"] for hit in history["hits"]} == {"E-1"}
    assert history["hits"][0]["evidence_kind"] == "historical"
    assert history["hits"][0]["current_eligibility"] == "historical"
    assert history["hits"][0]["source_etag"] == "etag-e1"


# --- explanations (PLAT-13) ---------------------------------------------------------------


def test_publication_absent_is_not_no_match(scene: Scene) -> None:
    scene.register(enable=ALL)
    result = _search(scene, "anything")
    assert result["explanation"] == "publication_absent"
    assert _content(scene, "anything")["explanation"] == "publication_absent"


def test_not_admitted_is_not_no_match(scene: Scene) -> None:
    idx = scene.project.index(two_libraries(TEAM_ITEMS, SHARED_ITEMS), observed="2026-12-01Z")
    del idx
    scene.project.write("INDEX/CURRENT/publication.json", b"{not json")
    scene.register(enable=ALL)
    scene.settle()
    assert _search(scene, "anything")["explanation"] == "not_admitted"


def test_disabled_content_is_permission_unavailable(scene: Scene) -> None:
    _ready(scene)
    scene.service.set_enabled(PRINCIPAL, scene.project_id, CONTENT, enabled=False)
    result = _content(scene, "switchgear")
    assert result["hits"] == []
    assert result["explanation"] == "permission_unavailable"


def test_partial_coverage_and_stale_are_distinct_from_no_match(scene: Scene) -> None:
    _ready(scene)
    # Only 2 of the current files have content: a miss is partial coverage.
    assert _content(scene, "nonexistentword")["explanation"] == "partial_coverage"
    assert _search(scene, "nonexistentword")["explanation"] == "no_match"
    # A pointer to a corrupt generation leaves INDEX stale: a miss says so.
    scene.project.write("INDEX/CURRENT/publication.json", b"{not json")
    scene.settle()
    stale = _search(scene, "nonexistentword")
    assert stale["explanation"] == "stale"
    assert "index_stale" in stale["warnings"]


# --- read ------------------------------------------------------------------------------


def test_read_returns_metadata_variants_history_and_named_passages(scene: Scene) -> None:
    _ready(scene)
    result = _read(
        scene,
        TEAM,
        "E-1",
        locators=["page:2", "page:9"],
        include_history=True,
        excerpt_chars=200,
    )
    assert result["item"]["presence"] == "current"
    assert result["current"]["name"] == "Electrical bid leveling.pdf"
    variant = result["content"]["variants"][0]
    assert variant["selected"] is True
    assert variant["current_eligibility"] == "current_exact_version"
    assert [p["locator"] for p in result["passages"]] == ["page:2"]
    assert len(result["passages"][0]["excerpt"]) == 200
    assert result["missing_locators"] == ["page:9"]
    assert len(result["history"]) == 1
    assert result["history"][0]["evidence_kind"] == "historical"
    with pytest.raises(NotFoundError):
        _read(scene, TEAM, "E-1", source_etag="etag-never")
    exact = _read(scene, TEAM, "E-1", source_etag="etag-e1")
    assert exact["version"]["current_eligibility"] == "current_exact_version"
    # Without locators no passage text is returned.
    assert _read(scene, TEAM, "E-1")["passages"] == []


def test_read_a_past_version_by_etag_and_variant(scene: Scene) -> None:
    _ready(scene)
    first = _read(scene, TEAM, "E-1")["content"]["variants"][0]["version_key"]
    team = tuple(
        Item(i.item_id, i.path, "etag-e1b", kind=i.kind) if i.item_id == "E-1" else i
        for i in TEAM_ITEMS
    )
    newer = scene.project.index(two_libraries(team, SHARED_ITEMS), observed="2026-12-05T00:00:00Z")
    scene.project.point(INDEX, newer)
    scene.settle()
    past = _read(scene, TEAM, "E-1", source_etag="etag-e1", version_key=first, locators=["page:1"])
    assert past["version"]["current_eligibility"] == "historical"
    assert past["passages"][0]["evidence_kind"] == "historical"
    assert past["content"]["variants"][0]["current_eligibility"] == "historical"


# --- family and related (PDI-5 readiness) -------------------------------------------------


def test_family_and_related_report_relations_not_built(scene: Scene) -> None:
    _ready(scene)
    family = _call(
        scene,
        "family",
        FamilyRequest.build(project_id=scene.project_id, drive_id=TEAM, item_id="E-1"),
    )
    assert family["readiness"] == "relations_not_built"
    assert family["members"] == []
    assert family["next_cursor"] is None
    related = _call(
        scene,
        "related",
        RelatedRequest.build(project_id=scene.project_id, drive_id=TEAM, item_id="E-1"),
    )
    assert related["readiness"] == "relations_not_built"
    assert related["related"] == []
    with pytest.raises(NotFoundError):
        _call(
            scene,
            "related",
            RelatedRequest.build(project_id=scene.project_id, drive_id=SHARED, item_id="E-1"),
        )


# --- changes, coverage, status ------------------------------------------------------------


def test_changes_diff_the_previous_and_current_generations(scene: Scene) -> None:
    idx = _ready(scene)
    first = _call(scene, "changes", ChangesRequest.build(project_id=scene.project_id))
    assert first["baseline_only"] is True
    assert first["events"] == []

    def changed(item: Item) -> Item:
        if item.item_id == "R-1":
            return Item(item.item_id, "Team/Moved/RFI-012 Response.pdf", item.etag)
        if item.item_id == "G-1":
            return Item(item.item_id, item.path, "etag-g1b", kind=item.kind)
        return item

    kept = [changed(i) for i in TEAM_ITEMS if i.item_id != "D-1"]
    team = (*kept, Item("N-1", "Team/New file.pdf", "etag-n1"))
    newer = scene.project.index(two_libraries(team, SHARED_ITEMS), observed="2026-12-05T00:00:00Z")
    scene.project.point(INDEX, newer)
    scene.settle()
    result = _call(scene, "changes", ChangesRequest.build(project_id=scene.project_id))
    assert result["from_publication_id"] == idx
    assert result["to_publication_id"] == newer
    assert {(e["item_id"], e["kind"]) for e in result["events"]} == {
        ("N-1", "added"),
        ("G-1", "etag_changed"),
        ("R-1", "path_moved"),
        ("D-1", "not_observed"),
    }
    assert result["counts"] == {"added": 1, "etag_changed": 1, "not_observed": 1, "path_moved": 1}
    moved = next(e for e in result["events"] if e["kind"] == "path_moved")
    assert moved["before"]["path"] == "Team/RFIs/RFI-012 Response.pdf"
    assert moved["after"]["path"] == "Team/Moved/RFI-012 Response.pdf"
    # Paged and filtered.
    page = _call(scene, "changes", ChangesRequest.build(project_id=scene.project_id, limit=3))
    rest = _call(
        scene,
        "changes",
        ChangesRequest.build(project_id=scene.project_id, limit=3, cursor=page["next_cursor"]),
    )
    assert [e["item_id"] for e in page["events"] + rest["events"]] == [
        e["item_id"] for e in result["events"]
    ]
    only = _call(
        scene, "changes", ChangesRequest.build(project_id=scene.project_id, kinds=["added"])
    )
    assert [e["item_id"] for e in only["events"]] == ["N-1"]
    with pytest.raises(NotFoundError):
        _call(
            scene,
            "changes",
            ChangesRequest.build(
                project_id=scene.project_id, from_publication_id="idx_" + "0" * 64
            ),
        )


def test_coverage_and_status_report_per_kind_and_library(scene: Scene) -> None:
    _ready(scene)
    coverage = _call(scene, "coverage", CoverageRequest.build(project_id=scene.project_id))
    libraries = {row["library"]: row for row in coverage["libraries"]}
    assert libraries["Team"]["inventory"]["current_files"] == 7
    assert libraries["Team"]["enrichment"]["enriched_files"] == 2
    assert libraries["Team"]["content"]["items"] == 2
    assert libraries["Team"]["content"]["current_passages"] == 3
    assert libraries["Shared"]["inventory"]["current_files"] == 2
    assert coverage["semantic_readiness"] == "disabled"
    assert coverage["semantic"]["model"] is None
    assert coverage["relation_readiness"] == "relations_not_built"
    status = _call(scene, "status", StatusRequest.build(project_id=scene.project_id))
    index = status["kinds"]["index"]
    assert index["readiness"] == "ready"
    assert index["source_observed_utc"].startswith("2026-12-01")
    assert index["mirror_committed_utc"].startswith("2026-12-02")
    assert index["admission_age_seconds"] is not None
    assert status["downstream"] == {
        "lexical_metadata": "ready",
        "lexical_passages": "ready",
        "semantic": "disabled",
        "relations": "relations_not_built",
    }


def test_errors_are_closed_codes(scene: Scene) -> None:
    _ready(scene)
    for bad in (
        lambda: SearchRequest.build(project_id="nope", query="x"),
        lambda: SearchRequest.build(project_id=scene.project_id, query="  "),
        lambda: SearchRequest.build(project_id=scene.project_id, query="a\x00b"),
        lambda: ContentSearchRequest.build(project_id=scene.project_id, query="x", mode="vector"),
        lambda: ContentSearchRequest.build(project_id=scene.project_id, query="x", item_id="E-1"),
        lambda: ReadRequest.build(
            project_id=scene.project_id, drive_id=TEAM, item_id="E-1", version_key="v_1"
        ),
    ):
        with pytest.raises(ApplicationError):
            bad()


# --- mirrored originals (PDI-PLAT-24) -------------------------------------------------


class _FakeMirror(ProjectDocumentMirrorRepository):
    """A registered mirror holding one verified binding (E-1 at etag-e1)."""

    def __init__(self, *, registered: bool = True) -> None:
        self.registered = registered
        self.lookups: list[tuple[str, str, str, str]] = []

    def mirror_registered(self, principal_id: str, project_id: str) -> bool:
        return self.registered

    def mirror_binding(
        self, principal_id: str, project_id: str, drive_id: str, item_id: str
    ) -> MirrorBinding | None:
        self.lookups.append((principal_id, project_id, drive_id, item_id))
        if (drive_id, item_id) != (TEAM, "E-1"):
            return None
        return MirrorBinding(
            status=BindingStatus.VERIFIED,
            workspace_id="mcp",
            path="Mirror/TST/Team/Bids/Electrical bid leveling.pdf",
            local_version="fv1_synthetic",
            sha256="b" * 64,
            source_etag="etag-e1",
            observed_utc=NOW,
        )

    def mirror_coverage(self, principal_id: str, project_id: str) -> MirrorCoverage | None:
        return MirrorCoverage(
            verified=1, unbound=8, conflicting=0, missing=0, last_sync_observed_utc=NOW
        )


def test_without_a_registered_mirror_every_block_says_so(scene: Scene) -> None:
    _ready(scene)
    read = _read(scene, TEAM, "E-1", locators=["page:1"])
    assert read["original_mirror"]["status"] == "mirror_not_registered"
    assert read["passages"][0]["original_mirror"]["status"] == "mirror_not_registered"
    for hit in _search(scene, "leveling")["hits"]:
        assert hit["original_mirror"]["status"] == "mirror_not_registered"
    coverage = _call(scene, "coverage", CoverageRequest.build(project_id=scene.project_id))
    assert coverage["original_mirror_coverage"]["readiness"] == "mirror_not_registered"
    assert coverage["original_mirror_coverage"]["verified"] is None
    status = _call(scene, "status", StatusRequest.build(project_id=scene.project_id))
    assert status["original_mirror_coverage"]["readiness"] == "mirror_not_registered"


def test_a_mirrored_original_resolves_through_files_and_only_when_permitted(
    scene: Scene,
) -> None:
    _ready(scene)
    mirror = _FakeMirror()
    request = ReadRequest.build(
        project_id=scene.project_id, drive_id=TEAM, item_id="E-1", locators=["page:1"]
    )
    read = _call(scene, "read", request, mirror=mirror)
    block = read["original_mirror"]
    assert block["status"] == "available"
    assert block["is_live_source_read"] is False
    assert block["resolve_with"]["capability"] == "files.download.begin"
    assert block["resolve_with"]["arguments"]["expected_version"] == "fv1_synthetic"
    assert read["passages"][0]["original_mirror"]["status"] == "available"
    # Every lookup was the caller's own project.
    assert {(p, q) for p, q, _, _ in mirror.lookups} == {(PRINCIPAL, scene.project_id)}
    # A granted remote caller without the files read: restricted, nothing locating.
    grants = (("project_documents.read", "project_documents_read"),)
    restricted = _call(scene, "read", request, mirror=mirror, grants=grants)["original_mirror"]
    assert restricted["status"] == "restricted"
    assert "path" not in restricted and "resolve_with" not in restricted
    with_files = (*grants, ("files.download.begin", "files_read"))
    assert (
        _call(scene, "read", request, mirror=mirror, grants=with_files)["original_mirror"]["status"]
        == "available"
    )
    # An unbound item and a mirror coverage report.
    other = ReadRequest.build(project_id=scene.project_id, drive_id=TEAM, item_id="P-1")
    assert _call(scene, "read", other, mirror=mirror)["original_mirror"]["status"] == "unbound"
    coverage = _call(
        scene, "coverage", CoverageRequest.build(project_id=scene.project_id), mirror=mirror
    )["original_mirror_coverage"]
    assert (coverage["verified"], coverage["unbound"], coverage["sync_age_seconds"]) == (1, 8, 0)


def test_a_changed_or_withheld_item_has_no_available_original(scene: Scene) -> None:
    _ready(scene)
    mirror = _FakeMirror()
    team = tuple(
        Item(i.item_id, i.path, "etag-e1b", kind=i.kind) if i.item_id == "E-1" else i
        for i in TEAM_ITEMS
    )
    newer = scene.project.index(two_libraries(team, SHARED_ITEMS), observed="2026-12-05T00:00:00Z")
    scene.project.point(INDEX, newer)
    scene.settle()
    current = ReadRequest.build(project_id=scene.project_id, drive_id=TEAM, item_id="E-1")
    assert _call(scene, "read", current, mirror=mirror)["original_mirror"]["status"] == "changed"
    # The past version the mirror still holds is available by its eTag.
    past = ReadRequest.build(
        project_id=scene.project_id, drive_id=TEAM, item_id="E-1", source_etag="etag-e1"
    )
    assert _call(scene, "read", past, mirror=mirror)["original_mirror"]["status"] == "available"
    scene.service.withhold(PRINCIPAL, scene.project_id, TEAM, "E-1", "access_revoked")
    withheld = _call(scene, "read", current, mirror=mirror)["original_mirror"]
    assert withheld["status"] == "revoked"
    assert withheld["binding_status"] is None


# --- corrective cycle 1 ---------------------------------------------------------------------

SITE: Final = samples.SITE_URL


def _move_e1(scene: Scene, *, renamed: bool = False) -> tuple[Item, ...]:
    """Advance INDEX so E-1 is at `etag-e1b` (optionally under a new name and webUrl)."""
    moved = (
        Item("E-1", "Team/Bids/Electrical leveling v2.pdf", "etag-e1b", url=f"{SITE}/E-1-v2")
        if renamed
        else Item("E-1", "Team/Bids/Electrical bid leveling.pdf", "etag-e1b")
    )
    team = tuple(moved if i.item_id == "E-1" else i for i in TEAM_ITEMS)
    newer = scene.project.index(two_libraries(team, SHARED_ITEMS), observed="2026-12-05T00:00:00Z")
    scene.project.point(INDEX, newer)
    assert scene.settle()["index_admitted"] == 1
    return team


def _first_version_key(scene: Scene) -> str:
    key: str = _read(scene, TEAM, "E-1")["content"]["variants"][0]["version_key"]
    return key


def test_disabled_content_serves_no_historical_text_or_variant(scene: Scene) -> None:
    """HIGH 1: a disabled CONTENT kind serves nothing captured, current or historical."""
    _ready(scene)
    first = _first_version_key(scene)
    _move_e1(scene)
    assert _content(scene, "switchgear", versions="historical")["hits"]
    scene.service.set_enabled(PRINCIPAL, scene.project_id, CONTENT, enabled=False)
    for versions in ("current", "historical"):
        answer = _content(scene, "switchgear", versions=versions)
        assert answer["hits"] == []
        assert answer["explanation"] == "permission_unavailable"
    read = _read(scene, TEAM, "E-1", version_key=first, locators=["page:1"])
    assert read["passages"] == []
    assert read["content"]["variants"] == []
    assert read["content"]["availability"] == "permission_unavailable"
    assert read["explanation"] == "permission_unavailable"
    assert read["missing_locators"] == ["page:1"]
    # Metadata stays readable.
    assert read["current"]["source_etag"] == "etag-e1b"
    current = _read(scene, TEAM, "P-1", locators=["page:1"])
    assert current["passages"] == [] and current["explanation"] == "permission_unavailable"
    # Re-enabled: only the version whose eTag left the INDEX is historical.
    scene.service.set_enabled(PRINCIPAL, scene.project_id, CONTENT, enabled=True)
    history = _content(scene, "switchgear", versions="historical")["hits"]
    assert {(hit["item_id"], hit["source_etag"]) for hit in history} == {("E-1", "etag-e1")}


def test_the_current_variant_by_version_key_is_labelled_current(scene: Scene) -> None:
    """MEDIUM 3: a current variant named by key keeps its current labels."""
    idx = _ready(scene)
    key = _first_version_key(scene)
    passage = _read(scene, TEAM, "E-1", version_key=key, locators=["page:1"])["passages"][0]
    assert passage["evidence_kind"] == "source_passage_as_captured"
    assert passage["current_eligibility"] != "historical"
    assert passage["index_publication_id"] == idx
    # After the INDEX moves on, the same key is historical.
    _move_e1(scene)
    old = _read(scene, TEAM, "E-1", version_key=key, locators=["page:1"])["passages"][0]
    assert old["evidence_kind"] == "historical"
    assert old["index_publication_id"] is None


def test_old_versions_stay_reachable_past_many_unchanged_generations(scene: Scene) -> None:
    """MEDIUM 2: history is distinct versions; an old eTag has its own lookup."""
    _ready(scene)
    key = _first_version_key(scene)
    team = _move_e1(scene, renamed=True)
    for day in range(6, 28):
        bumped = tuple(
            Item(i.item_id, i.path, f"etag-d1-{day}") if i.item_id == "D-1" else i for i in team
        )
        generation = scene.project.index(
            two_libraries(bumped, SHARED_ITEMS), observed=f"2026-12-{day:02d}T00:00:00Z"
        )
        scene.project.point(INDEX, generation)
        assert scene.settle()["index_admitted"] == 1
    read = _read(scene, TEAM, "E-1", include_history=True)
    assert [row["source_etag"] for row in read["history"]] == ["etag-e1b", "etag-e1"]
    assert len(_read(scene, TEAM, "D-1", include_history=True)["history"]) == 20
    old = _read(scene, TEAM, "E-1", source_etag="etag-e1")["version"]
    assert old["name"] == "Electrical bid leveling.pdf"
    assert old["citation_tag"] == f"[file: {SITE}/E-1 | File Electrical bid leveling.pdf]"
    # Each historical passage cites its own version, not the item's latest.
    passage = _read(scene, TEAM, "E-1", version_key=key, locators=["page:1"])["passages"][0]
    assert passage["citation"] == "File Electrical bid leveling.pdf, page 1"
    assert passage["citation_tag"] == f"[file: {SITE}/E-1 | {passage['citation']}]"
    hit = _content(scene, "switchgear", versions="historical")["hits"][0]
    assert (hit["name"], hit["web_url"]) == ("Electrical bid leveling.pdf", f"{SITE}/E-1")
    assert hit["citation_tag"] == passage["citation_tag"]
    latest = _read(scene, TEAM, "E-1")["item"]["citation_tag"]
    assert latest.startswith(f"[file: {SITE}/E-1-v2 | File ")


def test_modified_filters_compare_instants_and_a_date_only_end_covers_the_day(
    scene: Scene,
) -> None:
    """LOW 5: never a string compare."""
    team = tuple(
        Item(i.item_id, i.path, i.etag, kind=i.kind, modified="2026-12-04T05:00:00Z")
        if i.item_id == "D-1"
        else i
        for i in TEAM_ITEMS
    )
    idx = scene.project.index(two_libraries(team, SHARED_ITEMS), observed="2026-12-01T00:00:00Z")
    scene.project.point(INDEX, idx)
    scene.register(enable=ALL)
    scene.settle()
    # Every other file is modified 2026-12-01T00:00:00Z: a date-only end includes that day.
    assert "Electrical bid leveling.pdf" in _names(_search(scene, "pdf", modified_to="2026-12-01"))
    assert _search(scene, "pdf", modified_to="2026-11-30")["hits"] == []
    # "…T05:00Z" is the stored "…T05:00:00Z".
    assert _names(_search(scene, "pdf", modified_from="2026-12-04T05:00Z")) == ["Site drawing.pdf"]
    assert _search(scene, "pdf", modified_from="2026-12-04T05:01Z")["hits"] == []


def test_library_filters_ignore_case_and_phrases_stay_inside_one_field(scene: Scene) -> None:
    _ready(scene)
    assert _names(_search(scene, "letter", library="shared")) == ["Letter.docx"]
    assert _names(_search(scene, "letter", library="Shared")) == ["Letter.docx"]
    # The name's last word is adjacent to the path's first word in the combined
    # vector; a phrase across that boundary is not a match.
    assert _search(scene, "pdf-team")["hits"] == []
    assert "Mechanical bid leveling.pdf" in _names(_search(scene, "mechanical-bid"))


def _changed_world(scene: Scene) -> tuple[str, str, tuple[Item, ...], tuple[Item, ...]]:
    first = _ready(scene)
    team = (
        *(
            Item("E-1", "Team/Bids/Electrical leveling final.pdf", "etag-e1b")
            if i.item_id == "E-1"
            else Item(i.item_id, i.path, "etag-d1b", modified="2026-12-04T05:00:00Z")
            if i.item_id == "D-1"
            else i
            for i in TEAM_ITEMS
            if i.item_id != "G-2"
        ),
        Item("N-1", "Team/New file.pdf", "etag-n1"),
    )
    shared = tuple(
        Item(i.item_id, i.path, "etag-s1b") if i.item_id == "S-1" else i for i in SHARED_ITEMS
    )
    second = scene.project.index(two_libraries(team, shared), observed="2026-12-05T00:00:00Z")
    scene.project.point(INDEX, second)
    assert scene.settle()["index_admitted"] == 1
    return first, second, team, shared


EXPECTED_CHANGES: Final = {
    ("E-1", "etag_changed"),
    ("E-1", "path_moved"),
    ("D-1", "etag_changed"),
    ("G-2", "not_observed"),
    ("N-1", "added"),
    ("S-1", "etag_changed"),
}


def _all_changes(scene: Scene, **fields: object) -> tuple[list[tuple[str, str]], Any]:
    request = ChangesRequest.build(project_id=scene.project_id, **fields)
    first = _call(scene, "changes", request)
    seen = [(e["item_id"], e["kind"]) for e in first["events"]]
    page = first
    for _ in range(50):
        if page["next_cursor"] is None:
            break
        request = ChangesRequest.build(
            project_id=scene.project_id, cursor=page["next_cursor"], **fields
        )
        page = _call(scene, "changes", request)
        assert page["counts"] is None
        seen.extend((e["item_id"], e["kind"]) for e in page["events"])
    return seen, first


def test_changes_from_to_filters_paging_and_counts(scene: Scene) -> None:
    """8: explicit from+to, `to` alone, library and time filters, paging, counts."""
    first, second, _, _ = _changed_world(scene)
    explicit = _call(
        scene,
        "changes",
        ChangesRequest.build(
            project_id=scene.project_id, from_publication_id=first, to_publication_id=second
        ),
    )
    assert {(e["item_id"], e["kind"]) for e in explicit["events"]} == EXPECTED_CHANGES
    # `to` alone diffs against the admission immediately before it, not a baseline.
    only_to = _call(
        scene,
        "changes",
        ChangesRequest.build(project_id=scene.project_id, to_publication_id=second),
    )
    assert only_to["baseline_only"] is False
    assert only_to["from_publication_id"] == first
    assert {(e["item_id"], e["kind"]) for e in only_to["events"]} == EXPECTED_CHANGES
    # One event per page: the pages partition the diff, and the first page's
    # counts (aggregated in SQL) equal what the pages emit.
    paged, head = _all_changes(scene, limit=1)
    assert len(paged) == len(set(paged)) and set(paged) == EXPECTED_CHANGES
    assert head["counts"] == dict(sorted(Counter(kind for _, kind in paged).items()))
    # Library (any case) and time filters, both in the page and in the counts.
    shared, head = _all_changes(scene, library="shared")
    assert shared == [("S-1", "etag_changed")] and head["counts"] == {"etag_changed": 1}
    late, head = _all_changes(scene, modified_from="2026-12-04T05:00Z")
    assert late == [("D-1", "etag_changed")] and head["counts"] == {"etag_changed": 1}
    early, _ = _all_changes(scene, modified_to="2026-12-01")
    assert set(early) == EXPECTED_CHANGES - {("D-1", "etag_changed")}
    kinds, head = _all_changes(scene, kinds=["path_moved"])
    assert kinds == [("E-1", "path_moved")] and head["counts"] == {"path_moved": 1}


def test_changes_cursors_go_stale_and_the_scan_is_bounded(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, team, shared = _changed_world(scene)
    page = _call(scene, "changes", ChangesRequest.build(project_id=scene.project_id, limit=1))
    token = page["next_cursor"]
    assert token is not None
    # Bounded work: one key per round trip and per call. A call that reaches the
    # bound before filling its page resumes by cursor, never loses an event.
    monkeypatch.setattr(reads_module, "CHANGES_KEY_BATCH", 1)
    monkeypatch.setattr(reads_module, "CHANGES_SCAN_KEYS", 1)
    bounded, _ = _all_changes(scene, kinds=["added"])
    assert bounded == [("N-1", "added")]
    partial = _call(
        scene, "changes", ChangesRequest.build(project_id=scene.project_id, kinds=["added"])
    )
    assert partial["events"] == [] and partial["explanation"] == "partial_coverage"
    assert "changes_scan_bounded" in partial["warnings"]
    monkeypatch.undo()
    # A newer INDEX: the old cursor is stale.
    bumped = tuple(Item(i.item_id, i.path, "etag-r1c") if i.item_id == "R-1" else i for i in team)
    newer = scene.project.index(two_libraries(bumped, shared), observed="2026-12-06T00:00:00Z")
    scene.project.point(INDEX, newer)
    assert scene.settle()["index_admitted"] == 1
    stale = _call(
        scene,
        "changes",
        ChangesRequest.build(project_id=scene.project_id, limit=1, cursor=token),
    )
    assert stale["events"] == [] and stale["cursor_state"] == "stale_cursor"
