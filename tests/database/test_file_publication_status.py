"""BWFP WP6: status pages of a publication, by the contract's vectors and its schema."""

# ruff: noqa: ANN401 - vector steps are of any shape

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from sqlalchemy import Engine

from my_pa.application.file_publication import PublicationCreator
from my_pa.application.file_publication_status import FilePublicationStatus
from my_pa.domain.files.publication import PublicationRefusal
from my_pa.domain.files.publication_ledger import PublicationLimits
from my_pa.infrastructure.persistence.file_publications import SqlFilePublicationRepository
from tests.database.file_publication_harness import (
    CREATOR,
    LOCAL,
    OTHER_PRINCIPAL,
    PRINCIPAL,
    T0,
    Bench,
    body,
    entry,
)
from tests.database.test_file_publications import PAGED, VECTORS, Replay, _agrees

pytestmark = [pytest.mark.database, pytest.mark.usefixtures("migrated_engine")]

SCHEMAS = json.loads(
    (Path(__file__).parents[1] / "contract/files_publication/schemas.json").read_text()
)
ANSWER = Draft202012Validator({**SCHEMAS, "$ref": "#/$defs/status.response"})


@pytest.fixture
def bench(migrated_engine: Engine, tmp_path: Path) -> Bench:
    return Bench(migrated_engine, tmp_path)


def _page(bench: Bench, publication: str, creator: Any = CREATOR, **more: Any) -> dict[str, Any]:
    reader = FilePublicationStatus(
        unit_of_work=bench.unit_of_work, limits=PublicationLimits(), clock=bench.now
    )
    answer = reader.page(creator, publication, **more)
    ANSWER.validate(answer)
    return answer


def _refused(bench: Bench, publication: str, creator: Any = CREATOR, **more: Any) -> str:
    with pytest.raises(PublicationRefusal) as caught:
        _page(bench, publication, creator, **more)
    return caught.value.code


def _name(row: dict[str, Any]) -> str:
    return str(row["relative_path"] if row["row"] == "parent" else row["item_id"])


def _state(row: dict[str, Any]) -> str:
    return str(row["outcome"] if row["row"] == "parent" else row["state"])


class _Paged(Replay):
    """The vectors name a cursor by an example; ours are opaque, so they are matched up."""

    def __init__(self, bench: Bench) -> None:
        super().__init__(bench)
        self.cursors: dict[str, str] = {}
        self.wanted: str | None = None

    def _status(self, *, creator: str | None = None, **more: Any) -> dict[str, Any]:
        if "cursor" in more:
            more["cursor"] = self.cursors.get(more["cursor"], more["cursor"])
        answer = _page(self.bench, self.publication, self.creator, **more)
        if self.wanted is not None and answer["next_cursor"] is not None:
            self.cursors[self.wanted] = answer["next_cursor"]
            answer["next_cursor"] = self.wanted
        return {
            "rows": [_name(row) for row in answer["rows"]],
            "states": [_state(row) for row in answer["rows"]],
            "revision": answer["revision"],
            "next_cursor": answer["next_cursor"],
        }


@pytest.mark.parametrize(
    "vector",
    [each for each in VECTORS["transitions"] if each["id"] in PAGED],
    ids=lambda vector: vector["id"],
)
def test_a_paging_vector_holds(bench: Bench, vector: dict[str, Any]) -> None:
    replay = _Paged(bench)
    for number, step in enumerate(vector["steps"]):
        bench.at = T0 + step["at"]
        replay.wanted = step["expect"].get("next_cursor")
        _agrees(step["expect"], replay.step(step["op"], step["args"]), f"{number}:{step['op']}")


def test_every_row_is_shown_once_while_the_work_goes_on(bench: Bench) -> None:
    """AC-11: the pages are one moment, although every item has moved since the first."""
    paths = ["a", "b", "d/e/x", "d/y"]
    (bench.roots["direct"] / "pub").mkdir()
    publication = bench.sealed(paths, root="pub")
    first = _page(bench, publication, page_size=2)
    assert bench.worker().run_once(PRINCIPAL) == publication
    pages = [first]
    while pages[-1]["next_cursor"] is not None:
        pages.append(_page(bench, publication, page_size=2, cursor=pages[-1]["next_cursor"]))
    rows = [row for page in pages for row in page["rows"]]
    parents = [_name(row) for row in rows if row["row"] == "parent"]
    assert parents == sorted(parents) and {"d", "d/e"} <= set(parents)
    assert [_name(row) for row in rows if row["row"] == "item"] == ["a", "b", "d.e.x", "d.y"]
    assert {_state(row) for row in rows} <= {"staged", "waiting_parent"}
    for name in ("state", "revision", "observed_at", "item_counts", "parent_counts"):
        assert len({json.dumps(page[name], sort_keys=True) for page in pages}) == 1
    assert sum(first["item_counts"].values()) == first["files"] == 4
    assert first["verified_bytes"] == 0

    after = _page(bench, publication)
    assert (after["state"], after["terminal"]) == ("VERIFIED", True)
    assert after["verified_bytes"] == sum(len(body(path)) for path in paths)
    receipts = [row["receipt"] for row in after["rows"] if row["row"] == "item"]
    for path, receipt in zip(paths, receipts, strict=True):
        assert receipt["path"] == f"pub/{path}"
        assert receipt["version"] == bench.stores["direct"].stat(f"pub/{path}").version
    assert len({receipt["install_receipt_id"] for receipt in receipts}) == 4
    again = _page(bench, publication)
    assert [row["receipt"] for row in again["rows"] if row["row"] == "item"] == receipts


@pytest.mark.parametrize("read", ["parents", "items", "attempts"])
def test_a_first_page_is_one_moment_although_the_work_ends_while_it_is_read(
    bench: Bench, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    publication = bench.sealed(["a", "d/b"])
    real, worked = getattr(SqlFilePublicationRepository, read), []

    def after_the_work(*arguments: Any, **more: Any) -> Any:
        if not worked:
            worked.append(True)
            assert bench.worker().run_once(PRINCIPAL) == publication
        return real(*arguments, **more)

    monkeypatch.setattr(SqlFilePublicationRepository, read, after_the_work)
    page = _page(bench, publication, page_size=1)
    assert worked and page["next_cursor"] is not None
    assert (page["state"], page["verified_bytes"]) == ("SEALED", 0)
    assert page["item_counts"] == {"staged": 2} and page["parent_counts"] == {"waiting_parent": 1}
    summary = FilePublicationStatus(
        unit_of_work=bench.unit_of_work, limits=PublicationLimits(), clock=bench.now
    ).summary(CREATOR, publication)
    assert (summary["state"], summary["item_counts"]) == ("VERIFIED", {"verified": 2})


def test_what_was_kept_for_a_page_goes_once_its_cursor_is_over(bench: Bench) -> None:
    publication = bench.begin([entry("a"), entry("b")])
    cursor = _page(bench, publication, page_size=1)["next_cursor"]
    bench.at += 300
    bench.ledger.sweep(PRINCIPAL)
    assert _page(bench, publication, page_size=1, cursor=cursor)["rows"]
    bench.at += 1
    bench.ledger.sweep(OTHER_PRINCIPAL)
    assert len(bench.rows("file_publication_snapshots")) == 1
    bench.ledger.sweep(PRINCIPAL)
    assert bench.rows("file_publication_snapshots") == []


def test_settled_pages_need_nothing_kept_and_open_ones_keep_a_bounded_number(
    bench: Bench,
) -> None:
    publication = bench.sealed(["a", "b", "c"])
    cursors = []
    for _again in range(20):
        bench.at += 1
        cursors.append(_page(bench, publication, page_size=1)["next_cursor"])
    assert len(bench.rows("file_publication_snapshots")) == 16
    assert _refused(bench, publication, page_size=1, cursor=cursors[0]) == "cursor_expired"
    assert _page(bench, publication, page_size=1, cursor=cursors[-1])["rows"][0]["item_id"] == "b"
    bench.at += 301
    _page(bench, publication, page_size=1)
    assert len(bench.rows("file_publication_snapshots")) == 1
    bench.at += 1
    bench.worker().run_once(PRINCIPAL)
    settled = _page(bench, publication, page_size=1)["next_cursor"]
    assert len(bench.rows("file_publication_snapshots")) == 1  # the one from before
    bench.at += 24 * 3600
    assert _page(bench, publication, page_size=1, cursor=settled)["rows"][0]["item_id"] == "b"


def test_a_cursor_gives_nobody_else_anything(bench: Bench) -> None:
    """Unknown, another client's and another Principal's have one answer, cursor or not."""
    publication, other = bench.sealed(["a", "b"]), None
    cursor = _page(bench, publication, page_size=1)["next_cursor"]
    strangers = (
        PublicationCreator(PRINCIPAL, "local_principal:gcrt_" + "b" * 40),
        PublicationCreator(OTHER_PRINCIPAL, LOCAL),
    )
    for creator in strangers:
        assert _refused(bench, publication, creator) == "not_found"
        assert _refused(bench, publication, creator, page_size=1, cursor=cursor) == "not_found"
    assert _refused(bench, "fwpub_synthetic0001") == "not_found"
    other = bench.begin([entry("z"), entry("y")], request_key="fpk1_1798000000_" + "9" * 32)
    assert _refused(bench, other, page_size=1, cursor=cursor) == "invalid_cursor"
    start = cursor.split(".")
    for forged in (".".join([start[0], "9", start[2]]), ".".join(["settled", "1", start[2]])):
        assert _refused(bench, publication, page_size=1, cursor=forged) == "invalid_cursor"


def test_nothing_kept_for_a_page_names_a_path(bench: Bench) -> None:
    publication = bench.sealed(["secret-directory/secret-name", "b"])
    _page(bench, publication, page_size=1)
    (kept,) = bench.rows("file_publication_snapshots")
    assert "secret" not in json.dumps(kept["seen"])


def test_the_largest_set_can_be_paged(bench: Bench) -> None:
    publication = bench.begin([entry(f"p{n:03}/f") for n in range(256)])
    page = _page(bench, publication)
    names = [_name(row) for row in page["rows"]]
    while page["next_cursor"] is not None:
        page = _page(bench, publication, cursor=page["next_cursor"])
        names += [_name(row) for row in page["rows"]]
    assert len(names) == len(set(names)) == 512
