"""WP-PDI-16 corrective cycle 1: ranking v4 invariants on SYNTHETIC corpora.

* F1: a run of hidden rows above the visible ones never strands them: the
  visible hit is served on the first call (lexical and hybrid, and through
  `gather_project_evidence`, which reads only the first page), and an empty
  page that continues is never `no_match`.
* F2: a hidden document (decided `unrelated`, withheld, or excluded by another
  project's record) leaves no trace in any served row: every served row's
  score, ranks, ranking features and order are identical whether the hidden
  documents are in the corpus or absent from it, in lexical, semantic and
  hybrid mode, on every page.
* F7: a document's role is the same whichever of its passages a query finds.
* F9: a cursor continues only under the ranking it was issued with.
* F11: a merged lexicon group never loses a match the unexpanded query had.

Everything is synthetic; the semantic model is the fake `ConceptModel`.
"""

from __future__ import annotations

import random
import string
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final

import pytest

from my_pa.application.project_document_reads import ContentSearchRequest, ProjectDocumentReads
from my_pa.domain.project_documents.association import DecidedBy, OtherProject, Scope
from my_pa.domain.project_documents.ranking import RankingConfig
from my_pa.infrastructure.persistence.project_document_mirror import (
    UnregisteredProjectDocumentMirror,
)
from my_pa.infrastructure.persistence.project_document_reads import SqlProjectDocumentReads
from tests.database.test_project_document_associations import NOW, A, U, _decide, _gather
from tests.database.test_project_document_reads import CONTENT, INDEX, TEAM, _second_scene
from tests.database.test_project_document_reads import scene as scene
from tests.database.test_project_document_semantic import (
    ConceptModel,
    _semantics,
    semantic_index,
)
from tests.database.test_project_documents import PRINCIPAL, Scene
from tests.pdi_publication_samples import Item, two_libraries

pytestmark = pytest.mark.database

Document = tuple[Item, tuple[tuple[str, str], ...]]


def _publish(scene: Scene, documents: Sequence[Document], observed: str) -> None:
    project = scene.project
    folder = Item("F-team", "Team/Field", "etag-folder", kind="folder")
    idx = project.index(
        two_libraries((folder, *(item for item, _ in documents)), ()), observed=observed
    )
    project.point(INDEX, idx)
    objects = [
        project.content_object("Team", item.item_id, item.etag, passages)
        for item, passages in documents
    ]
    project.point(CONTENT, project.content([o.upsert() for o in objects], objects, index=idx))


def _first(scene: Scene, documents: Sequence[Document]) -> None:
    _publish(scene, documents, "2026-12-01T00:00:00Z")
    scene.register(enable=(INDEX, CONTENT))
    assert scene.settle()["index_admitted"] == 1


def _index_semantics(scene: Scene) -> None:
    service = semantic_index(scene.engine, ConceptModel())
    assert service.set_enabled(PRINCIPAL, scene.project_id, enabled=True)
    assert service.run(PRINCIPAL).outcome == "indexed"
    # Planner statistics, as autovacuum keeps them in production: a freshly
    # loaded corpus of hundreds of documents otherwise plans the semantic
    # candidate join as nested loops over the whole project.
    with scene.engine.begin() as connection:
        connection.exec_driver_sql("ANALYZE")


def _content(
    scene: Scene,
    query: str,
    *,
    mode: str = "lexical",
    ranking: RankingConfig | None = None,
    **fields: object,
) -> dict[str, Any]:
    request = ContentSearchRequest.build(
        project_id=scene.project_id, query=query, mode=mode, **fields
    )
    with scene.engine.begin() as connection:
        reads = ProjectDocumentReads(
            SqlProjectDocumentReads(connection),
            principal_id=PRINCIPAL,
            grants=None,
            now=NOW,
            mirror=UnregisteredProjectDocumentMirror(),
            semantic=None if mode == "lexical" else _semantics(query),
            ranking=ranking,
        )
        found: dict[str, Any] = reads.content_search(request)
    return found


# --- F1: a hidden run never strands a visible hit ------------------------------------

#: More than twice the lexical pool, above the one visible match.
HIDDEN_RUN: Final = 420


def _stranding_corpus() -> list[Document]:
    hidden = [
        (
            Item(f"H-{n:03d}", f"Team/Hidden/Valve log {n:03d}.pdf", f"etag-h{n:03d}"),
            (("page:1", f"Valve valve valve: valve log {n}, valve tag {n}, valve checked."),),
        )
        for n in range(HIDDEN_RUN)
    ]
    visible = (
        Item("V-1", "Team/Visible/Pump note.pdf", "etag-v1"),
        (("page:1", "The pump has one isolation valve on its discharge."),),
    )
    return [*hidden, visible]


@pytest.mark.parametrize("mode", ["lexical", "hybrid"])
def test_a_hidden_run_above_the_visible_hit_is_screened_on_the_first_call(
    scene: Scene, mode: str
) -> None:
    _first(scene, _stranding_corpus())
    if mode == "hybrid":
        _index_semantics(scene)
    _decide(
        scene,
        None,
        A.UNRELATED,
        U.NONE,
        scope=Scope.PATH_RULE,
        prefix="Team/Hidden",
        decided_by=DecidedBy.RULE,
    )
    page = _content(scene, "valve", mode=mode, limit=1)
    assert [hit["item_id"] for hit in page["hits"]] == ["V-1"], page["explanation"]
    assert page["explanation"] != "no_match"
    assert page["next_cursor"] is None or page["hits"]
    # The context surfaces read the first page only, and see it too.
    gathered = _gather(scene, "valve")
    assert [entry["ref"]["item_id"] for entry in gathered["evidence"]] == ["V-1"]


def test_an_empty_page_that_continues_is_never_no_match(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    from my_pa.application import project_document_reads as reads

    _first(scene, _stranding_corpus())
    _decide(
        scene,
        None,
        A.UNRELATED,
        U.NONE,
        scope=Scope.PATH_RULE,
        prefix="Team/Hidden",
        decided_by=DecidedBy.RULE,
    )
    # A scan bound below the hidden run: the first page reaches no visible row.
    monkeypatch.setattr(reads, "MAX_POLICY_SCAN", 50)
    walked: list[str] = []
    cursor = None
    for _ in range(40):
        page = _content(scene, "valve", limit=1, cursor=cursor)
        if not page["hits"] and page["next_cursor"] is not None:
            assert page["explanation"] != "no_match"
            assert "association_scan_bounded" in page["warnings"]
        walked += [hit["item_id"] for hit in page["hits"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert walked == ["V-1"]


# --- F2: a hidden document leaves no trace -------------------------------------------

VISIBLE: Final[tuple[Document, ...]] = (
    (
        Item("V-1", "Team/Power/Feeder note.pdf", "etag-v1"),
        (
            ("page:1", "Power circuits feed the panel from the main switchgear."),
            ("page:2", "Lighting circuits share the conduit with power circuits."),
        ),
    ),
    (
        Item("V-2", "Team/Power/Conduit memo.pdf", "etag-v2"),
        (("page:1", "Conduit runs for the lighting circuits are shown on the plan."),),
    ),
    (
        Item("V-3", "Team/Site/Trench memo.pdf", "etag-v3"),
        (("page:1", "Trenching for the utility conduit crosses wet soil."),),
    ),
    (
        Item("V-4", "Team/Site/Digging report.pdf", "etag-v4"),
        (("page:1", "Excavation and digging near the power panel need a permit."),),
    ),
    (
        Item("V-5", "Team/Power/Panel schedule Rev 2.pdf", "etag-v5"),
        (("page:1", "Panel schedule: circuits, breakers and power loads."),),
    ),
)
HIDDEN: Final[tuple[Document, ...]] = tuple(
    (
        Item(f"H-{n}", f"Team/Power/Power log {n}.pdf", f"etag-h{n}"),
        (
            (
                "page:1",
                f"Power power circuits circuits panel conduit switchgear electrical log {n}.",
            ),
            ("page:2", f"Trenching excavation digging soil utility conduit entry {n}."),
        ),
    )
    for n in range(1, 9)
)
QUERIES: Final = (
    ("power circuits", "lexical"),
    ("conduit", "lexical"),
    ("circuits report", "lexical"),
    ("power circuits", "hybrid"),
    ("conduit", "hybrid"),
    ("trenching soil", "hybrid"),
    ("switchgear power circuits", "semantic"),
    ("digging excavation", "semantic"),
)
#: What a served row's rank depends on, and nothing that names a generation.
_FIELDS: Final = (
    "item_id",
    "locator",
    "score",
    "lexical_rank",
    "semantic_rank",
    "semantic_score",
    "retrieval",
    "ranking",
    "role",
    "revision_state",
    "revision_basis",
)


def _served(
    scene: Scene, queries: Sequence[tuple[str, str]] = QUERIES
) -> dict[tuple[str, str, int], list[list[dict[str, Any]]]]:
    """Every query and mode, page by page (limit 2 and 10)."""
    found: dict[tuple[str, str, int], list[list[dict[str, Any]]]] = {}
    for query, mode in queries:
        for limit in (2, 10):
            pages: list[list[dict[str, Any]]] = []
            cursor = None
            for _ in range(20):
                page = _content(scene, query, mode=mode, limit=limit, cursor=cursor)
                assert page["mode_applied"] == mode, (query, mode, page["warnings"])
                pages.append([{key: hit.get(key) for key in _FIELDS} for hit in page["hits"]])
                cursor = page["next_cursor"]
                if cursor is None:
                    break
            found[(query, mode, limit)] = pages
    return found


def _hide(scene: Scene, how: str, tmp_path: Path) -> None:
    other = _second_scene(scene, tmp_path) if how == "other_project" else None
    for item, _ in HIDDEN:
        if how == "unrelated":
            _decide(scene, item.item_id, A.UNRELATED, U.NONE)
        elif how == "withheld":
            scene.service.withhold(
                PRINCIPAL, scene.project_id, TEAM, item.item_id, "access_revoked"
            )
        else:
            assert other is not None
            _decide(
                other,
                item.item_id,
                A.EXTERNAL_REFERENCE,
                U.REFERENCE_ONLY,
                project=other.project_id,
                others=(OtherProject(scene.project_id, A.UNRELATED, U.NONE),),
            )


@pytest.mark.parametrize("how", ["unrelated", "withheld", "other_project"])
def test_a_hidden_document_changes_no_served_score_rank_or_order(
    scene: Scene, tmp_path: Path, how: str
) -> None:
    _first(scene, (*VISIBLE, *HIDDEN))
    _index_semantics(scene)
    # The hidden documents outrank the visible ones before they are hidden (so
    # a ranking over the unscreened pool would move every visible row).
    assert _content(scene, "power circuits", limit=1)["hits"][0]["item_id"].startswith("H-")
    _hide(scene, how, tmp_path)
    hidden = _served(scene)
    assert all(
        not row["item_id"].startswith("H-")
        for pages in hidden.values()
        for page in pages
        for row in page
    )
    # The same corpus without the hidden documents at all.
    _publish(scene, VISIBLE, "2026-12-02T00:00:00Z")
    assert scene.settle()["index_admitted"] == 1
    _index_semantics(scene)
    absent = _served(scene)
    for key, pages in absent.items():
        assert hidden[key] == pages, key
    assert any(row for pages in absent.values() for page in pages for row in page)


#: Hidden documents whose passages say exactly what the semantic and hybrid
#: queries say: by cosine they come before every visible passage.
CLOSER: Final[tuple[Document, ...]] = tuple(
    (
        Item(f"H-{n}", f"Team/Power/Power log {n}.pdf", f"etag-h{n}"),
        tuple(
            (f"page:{ordinal}", f"{query.capitalize()}.")
            for ordinal, (query, _) in enumerate(
                (pair for pair in QUERIES if pair[1] != "lexical"), start=1
            )
        ),
    )
    for n in range(1, 9)
)


def test_hidden_candidates_overflowing_the_semantic_pool_change_nothing_served(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    """cc2 test gap: more hidden semantic candidates than `SEMANTIC_POOL`, each
    closer to the query than any visible one. The pool is cut after screening,
    so the hidden ones never take the visible ones' places."""
    from my_pa.application import project_document_reads as reads

    queries = [(query, mode) for query, mode in QUERIES if mode != "lexical"]
    _first(scene, (*VISIBLE, *CLOSER))
    _index_semantics(scene)
    monkeypatch.setattr(reads, "SEMANTIC_POOL", 4)
    for query, mode in queries:
        before = _content(scene, query, mode="semantic", limit=30)["hits"]
        # The pool of 4 is all hidden before they are hidden.
        assert before and all(hit["item_id"].startswith("H-") for hit in before), (query, mode)
    for item, _ in CLOSER:
        _decide(scene, item.item_id, A.UNRELATED, U.NONE)
    hidden = _served(scene, queries)
    _publish(scene, VISIBLE, "2026-12-02T00:00:00Z")
    assert scene.settle()["index_admitted"] == 1
    _index_semantics(scene)
    absent = _served(scene, queries)
    for key, pages in absent.items():
        assert hidden[key] == pages, key
    assert all(any(row for page in pages for row in page) for pages in absent.values())


# --- F7: a role per document version ------------------------------------------------


def test_a_content_role_is_the_same_whichever_passage_a_query_finds(scene: Scene) -> None:
    _first(
        scene,
        (
            (
                Item("M-1", "Team/Field/Weekly record 07.pdf", "etag-m1"),
                (
                    ("page:1", "Meeting minutes of the weekly coordination meeting."),
                    ("page:2", "Attendees discussed the crane schedule."),
                    ("page:3", "Action: the generator pad pour moves to Friday."),
                ),
            ),
        ),
    )
    roles = {
        (hit["role"], (hit["role_basis"] or {}).get("source"))
        for query in ("crane schedule", "generator pad", "coordination")
        for hit in _content(scene, query)["hits"]
    }
    assert roles == {("meeting_minutes", "content")}


# --- F9: the cursor scope holds the ranking -----------------------------------------


def test_a_cursor_never_continues_under_another_ranking(scene: Scene) -> None:
    _first(scene, VISIBLE)
    first = _content(scene, "circuits", limit=1)
    assert first["next_cursor"] is not None
    same = _content(scene, "circuits", limit=1, cursor=first["next_cursor"])
    assert same["cursor_state"] is None and same["hits"]
    other = _content(
        scene, "circuits", limit=1, cursor=first["next_cursor"], ranking=RankingConfig(rrf_k=10)
    )
    assert other["explanation"] == "stale_cursor" and other["hits"] == []


# --- F11: merging never drops a match ------------------------------------------------


def test_a_merged_group_still_matches_what_the_unexpanded_query_matched(scene: Scene) -> None:
    _first(
        scene,
        (
            (
                Item("O-1", "Team/Field/Order log.pdf", "etag-o1"),
                (("page:1", "The order for the pumps was placed."),),
            ),
            (
                Item("O-2", "Team/Field/Question log.pdf", "etag-o2"),
                (("page:1", "A request was sent; more information for the slab follows."),),
            ),
            (
                Item("O-3", "Team/Field/Change order 4.pdf", "etag-o3"),
                (("page:1", "Change order 4 adds a valve."),),
            ),
        ),
    )
    assert {hit["item_id"] for hit in _content(scene, "change order")["hits"]} >= {"O-1", "O-3"}
    assert "O-2" in {hit["item_id"] for hit in _content(scene, "request for information")["hits"]}


# --- F4: a folder read in part decides no revision -----------------------------------


def _drawings() -> tuple[Document, ...]:
    return (
        *(
            (
                Item(f"S-{n}", f"Team/Field/Note {n}.pdf", f"etag-s{n}"),
                (("page:1", f"Site note {n}."),),
            )
            for n in range(1, 5)
        ),
        # Names that are not family members: keyed by a lead the family's
        # members can carry (`riser plan`; `riser plan pdf`, a member's lead
        # when it leads with its token; `''` for a name holding U+0130) and read
        # as candidates, or keyed apart (cc3 C2-3: `Revit`, `Review` and
        # `Résumé` names have real leads; a leading revision run is skipped).
        *(
            (Item(f"C-{n}", f"Team/Field/{name}", f"etag-c{n}"), (("page:1", "Site note."),))
            for n, name in enumerate(
                (
                    "Riser sketch.pdf",
                    "Revit export.pdf",
                    "Riser plan Rev 3.dwg",
                    "R\u00e9sum\u00e9.pdf",
                    "Review comments.pdf",
                    "\u0130stanbul.pdf",
                    "Rev 4 riser.pdf",
                    "Riser plan.pdf",
                )
            )
        ),
        (
            Item("W-1", "Team/Field/Riser plan Rev 1.pdf", "etag-w1"),
            (("page:1", "Riser plan: the riser climbs the north stair."),),
        ),
        (
            Item("W-2", "Team/Field/Riser plan Rev 2.pdf", "etag-w2"),
            (("page:1", "Riser plan: the riser climbs the south stair."),),
        ),
    )


def _states(scene: Scene, query: str = "riser plan") -> dict[str, str]:
    return {hit["item_id"]: hit["revision_state"] for hit in _content(scene, query)["hits"]}


def test_a_family_larger_than_one_read_never_says_current(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    from my_pa.application import project_document_reads as reads

    third = (
        Item("W-3", "Team/Field/Riser_plan-rev 3.pdf", "etag-w3"),
        (("page:1", "Riser plan: the riser climbs the east stair."),),
    )
    _first(scene, (*_drawings(), third))
    whole = _states(scene)
    assert (whole["W-3"], whole["W-2"], whole["W-1"]) == ("current", "superseded", "superseded")
    # More visible members than one read decides on: the family may be missing one.
    monkeypatch.setattr(reads, "REVISION_SIBLINGS", 2)
    part = _states(scene)
    assert {part[item] for item in ("W-1", "W-2", "W-3")} == {"unknown"}, part


def test_a_folder_is_read_in_pages_until_complete(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    """cc2 RR-1: the candidates (members and other keyed names) span several
    pages of a one-row read; the family is decided once read in full."""
    from my_pa.application import project_document_reads as reads

    _first(scene, _drawings())
    calls: list[int] = []
    original = SqlProjectDocumentReads.folder_siblings

    def counted(
        self: SqlProjectDocumentReads,
        *args: Any,  # noqa: ANN401
        **kwargs: Any,  # noqa: ANN401
    ) -> list[tuple[str, str, str, str, str]]:
        found = original(self, *args, **kwargs)
        calls.append(len(found))
        return found

    monkeypatch.setattr(SqlProjectDocumentReads, "folder_siblings", counted)
    monkeypatch.setattr(reads, "REVISION_SIBLINGS", 2)
    states = _states(scene)
    assert (states["W-2"], states["W-1"]) == ("current", "superseded")
    # Five candidates at two per page: the two members, `Riser plan Rev 3.dwg`
    # (lead `riser plan`, another extension), `Riser plan.pdf` (`riser plan
    # pdf`) and the name holding U+0130 (`''`). `Rev 4 riser.pdf` (`riser
    # pdf`), `Riser sketch.pdf` (`riser sketch pdf`), `Revit export.pdf`
    # (`revit export pdf`), `Review comments.pdf`, `Résumé.pdf` (`r sum pdf`)
    # and the notes (`note 1 pdf`, ...) are never read (cc3).
    assert calls == [2, 2, 1], calls


def test_hidden_siblings_never_flip_a_served_state(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    """cc2 RR-4: hidden newer revisions past the read bound neither decide nor
    turn a served `current` into `unknown`."""
    from my_pa.application import project_document_reads as reads

    hidden = tuple(
        (
            Item(f"X-{n}", f"Team/Field/Riser plan Rev {n}.pdf", f"etag-x{n}"),
            (("page:1", "Elsewhere."),),
        )
        for n in range(3, 7)
    )
    _first(scene, (*_drawings(), *hidden))
    for item, _ in hidden:
        _decide(scene, item.item_id, A.UNRELATED, U.NONE)
    monkeypatch.setattr(reads, "REVISION_SIBLINGS", 2)
    states = _states(scene)
    assert (states["W-2"], states["W-1"]) == ("current", "superseded"), states


# --- cc3 C2-1: a Unicode name never fails a search or orders a family ------------------

#: Labels a Unicode-aware pattern took for revision letters or digits: dotted
#: capital I (its lower case is two characters), dotless i, long s, the Kelvin
#: sign, a letter and a combining mark, a full-width digit.
UNICODE_LABELS: Final = ("\u0130", "\u0131", "\u017f", "\u212a", "e\u0301", "\uff19")


def _unicode_names() -> tuple[Document, ...]:
    return tuple(
        (
            Item(f"U-{n}", f"Team/Field/Riser plan Rev {label}.pdf", f"etag-u{n}"),
            (("page:1", "Riser plan: a sketch."),),
        )
        for n, label in enumerate(UNICODE_LABELS)
    )


def test_a_unicode_label_in_the_folder_neither_fails_nor_decides(scene: Scene) -> None:
    _first(scene, (*_drawings(), *_unicode_names()))
    found = _content(scene, "riser plan")
    states = {hit["item_id"]: hit["revision_state"] for hit in found["hits"]}
    # No label is a revision: `Rev 2` stays current, the names are no members.
    assert (states["W-2"], states["W-1"]) == ("current", "superseded"), states
    assert {states[f"U-{n}"] for n in range(len(UNICODE_LABELS))} == {"unknown"}, states
    assert "revision_state_unavailable" not in found["warnings"]


def test_a_judgment_that_raises_serves_unknown_and_warns(
    scene: Scene, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The boundary (cc3 C2-1): whatever raises while judging a name leaves the
    documents it concerns `unknown`, warns and logs counts, and the search
    still answers. A tokened document whose folder holds the name is undecided;
    a document elsewhere is judged as ever."""
    from my_pa.application import project_document_reads as reads
    from my_pa.domain.project_documents.revisions import revision_of as original

    def fragile(name: str) -> object:
        if "\u0130" in name:
            raise TypeError("planted")
        return original(name)

    elsewhere = (
        (
            Item("E-1", "Team/Other/Riser plan Rev 1.pdf", "etag-e1"),
            (("page:1", "Riser plan: the old sheet."),),
        ),
        (
            Item("E-2", "Team/Other/Riser plan Rev 2.pdf", "etag-e2"),
            (("page:1", "Riser plan: the new sheet."),),
        ),
    )
    fragile_names = (
        # A pool hit of its own folder: its own judgment raises.
        (
            Item("U-0", "Team/Misc/Riser plan Rev \u0130.pdf", "etag-u0"),
            (("page:1", "Riser plan: a sketch."),),
        ),
        # No hit, but a candidate of the W family's folder (lead `''`).
        (Item("U-1", "Team/Field/\u0130nfo sheet.pdf", "etag-u1"), (("page:1", "Elsewhere."),)),
    )
    _first(scene, (*_drawings(), *fragile_names, *elsewhere))
    monkeypatch.setattr(reads, "revision_of", fragile)
    with caplog.at_level("WARNING", logger="my_pa.pdi.reads"):
        found = _content(scene, "riser plan")
    states = {hit["item_id"]: hit["revision_state"] for hit in found["hits"]}
    assert "U-1" not in states
    assert (states["U-0"], states["W-2"], states["W-1"]) == ("unknown",) * 3, states
    assert (states["E-2"], states["E-1"]) == ("current", "superseded"), states
    assert "revision_state_unavailable" in found["warnings"]
    logged = [record.getMessage() for record in caplog.records]
    # U-0 itself, and W-1 and W-2, whose folder holds U-1.
    assert "pdi revision judgment degraded documents=3 errors=TypeError" in logged, logged
    assert not any("Riser" in line or "Team/" in line for line in logged), logged


def test_a_family_judgment_that_raises_serves_unknown_and_warns(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The boundary around the family and folder judgments themselves."""
    from my_pa.application import project_document_reads as reads

    def broken(*args: object, **kwargs: object) -> object:
        raise ValueError("planted")

    _first(scene, _drawings())
    monkeypatch.setattr(reads, "revision_states", broken)
    found = _content(scene, "riser plan")
    assert {hit["revision_state"] for hit in found["hits"]} == {"unknown"}
    assert "revision_state_unavailable" in found["warnings"]


def test_a_member_led_by_its_token_joins_its_family(scene: Scene) -> None:
    """cc3 addendum: `Rev 3 - Riser plan.pdf` is keyed by `riser plan pdf`,
    not `''`; the family read still finds it and it decides the family."""
    leading = (
        (
            Item("L-3", "Team/Field/Rev 3 - Riser plan.pdf", "etag-l3"),
            (("page:1", "Site note."),),
        ),
    )
    _first(scene, (*_drawings(), *leading))
    # `stair` finds the W sheets only: L-3 is read as a sibling, not a hit.
    states = _states(scene, "stair")
    assert "L-3" not in states
    assert (states["W-2"], states["W-1"]) == ("superseded", "superseded"), states


# --- cc3 C2-2: an admitted path of any length is indexed -------------------------------


def test_a_path_of_thousands_of_characters_is_published_and_searched(scene: Scene) -> None:
    # Incompressible (an index entry is compressed before the size check).
    pick = random.Random(22)  # noqa: S311 - a deterministic synthetic path
    folders = "/".join(
        "".join(pick.choices(string.ascii_letters + string.digits, k=190)) for _ in range(22)
    )
    deep = tuple(
        (
            Item(f"D-{n}", f"Team/{folders}/Riser plan Rev {n}.pdf", f"etag-d{n}"),
            (("page:1", "Riser plan: a deep sheet."),),
        )
        for n in (1, 2)
    )
    assert min(len(item.path) for item, _ in deep) > 4000
    _first(scene, (*_drawings(), *deep))
    states = _states(scene)
    # The family two folders deep is read through the digests and decided.
    assert (states["D-2"], states["D-1"]) == ("current", "superseded"), states
    assert (states["W-2"], states["W-1"]) == ("current", "superseded"), states


# --- cc2 RR-3: a repeat behind the cursor is still a repeat ----------------------------

REPEATED: Final[tuple[Document, ...]] = (
    (
        Item("D-1", "Team/Field/Pump datasheet.pdf", "etag-d1"),
        (
            ("page:1", "Pump datasheet: pump curve and pump duty point."),
            ("page:2", "Pump datasheet: pump curve and pump duty point."),
            ("page:3", "Pump seals and the pump base plate."),
        ),
    ),
    (
        Item("D-2", "Team/Field/Pump memo.pdf", "etag-d2"),
        (("page:1", "The spare pump: its datasheet and its curve."),),
    ),
)


def _walk(scene: Scene, query: str, mode: str, limit: int) -> list[tuple[str, str]]:
    served: list[tuple[str, str]] = []
    cursor = None
    for _ in range(20):
        page = _content(scene, query, mode=mode, limit=limit, cursor=cursor)
        served += [(hit["item_id"], hit["locator"]) for hit in page["hits"]]
        cursor = page["next_cursor"]
        if cursor is None:
            return served
    raise AssertionError(served)


@pytest.mark.parametrize("mode", ["lexical", "hybrid", "semantic"])
def test_a_walk_drops_the_same_repeats_as_one_long_page(scene: Scene, mode: str) -> None:
    _first(scene, REPEATED)
    _index_semantics(scene)
    whole = _walk(scene, "pump datasheet curve", mode, 30)
    assert len({locator for item, locator in whole if item == "D-1"} & {"page:1", "page:2"}) == 1
    for limit in (1, 2):
        assert _walk(scene, "pump datasheet curve", mode, limit) == whole, (mode, limit)
