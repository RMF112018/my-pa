"""BWFP WP7 (F10): an assigned client follows another one's publication, and only that."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine

from my_pa.application.file_publication_observers import OBSERVER_GRANTS, PublicationObservers
from my_pa.application.file_publication_worker import FilePublicationWorker
from my_pa.application.file_workspace import ComposedFileWorkspace
from my_pa.contracts.ports import RemoteClientStanding, RemoteClientStandingReader
from my_pa.domain.files.publication_observers import ObserverAssignment, parse_observers
from my_pa.domain.identity.operation import Capability, permitted_purposes
from my_pa.domain.reports.creator import CreatorKind, derive_creator
from my_pa.domain.reports.transfer import client_ref_of
from tests.database.file_publication_harness import PRINCIPAL, Bench, body, entry
from tests.database.test_file_publication_operations import ALL, Remote, _named, _texts

pytestmark = [pytest.mark.database, pytest.mark.usefixtures("migrated_engine")]

WATCHER = "client-two"
WATCHES = frozenset(OBSERVER_GRANTS)
ASSIGNED = (
    "direct=pub;creator=client-one;observers=client-two,"
    "work=pub;creator=client-one;observers=client-two"
)
NOT_FOUND = ("not_found", ["not_found", "publication_id"])


def _ref(client: str) -> str:
    return client_ref_of(derive_creator(CreatorKind.REMOTE_CLIENT, client))


class Clients(RemoteClientStandingReader):
    """Registered clients with their grants, which an operator may change at any moment."""

    def __init__(self, **granted: frozenset[Capability]) -> None:
        self.granted = {_ref(name.replace("_", "-")): each for name, each in granted.items()}
        self.principal_id = PRINCIPAL

    def standing(self, client_ref: str, *, now: datetime) -> RemoteClientStanding | None:
        del now
        if client_ref not in self.granted:
            return None
        return RemoteClientStanding(
            oauth_client_id="synthetic",
            write_allowed=True,
            principal_id=self.principal_id,
            capability_purposes=frozenset(
                (each, next(iter(permitted_purposes(each)))) for each in self.granted[client_ref]
            ),
        )


def _watched(
    bench: Bench,
    text: str = ASSIGNED,
    *,
    clients: Clients | None = None,
    spaces: tuple[ComposedFileWorkspace, ...] | None = None,
) -> Remote:
    observers = PublicationObservers(
        parse_observers(text),
        workspaces=spaces or bench.spaces,
        standing=clients or Clients(client_two=WATCHES, client_three=WATCHES),
        clock=bench.now,
    )
    return Remote(bench, observers=observers, spaces=spaces)


@pytest.fixture
def bench(migrated_engine: Engine, tmp_path: Path) -> Bench:
    made = Bench(migrated_engine, tmp_path)
    for name in ("direct", "work"):
        (made.roots[name] / "pub/in").mkdir(parents=True)
    return made


def _look(remote: Remote, client: str = WATCHER, **asked: object) -> dict[str, Any]:
    return remote.call("monitor", asked, client=client, granted=WATCHES)


def _refused(remote: Remote, client: str = WATCHER, **asked: object) -> tuple[str, list[str]]:
    return remote.refused("monitor", asked, client=client, granted=WATCHES)


def _states(page: Mapping[str, Any]) -> dict[str, str]:
    return {row["item_id"]: row["state"] for row in page["rows"] if row["row"] == "item"}


def _send(remote: Remote, begun: dict[str, Any], paths: list[str]) -> None:
    items = {entry(path)["item_id"]: body(path) for path in paths}
    remote.call("stage", {**_named(begun), "items": _texts(items)})
    assert remote.call("finalize", _named(begun))["state"] == "SEALED"


def _worker(bench: Bench, remote: Remote) -> FilePublicationWorker:
    return FilePublicationWorker(
        name="worker-1",
        ledger=remote.ledger,
        workspaces=bench.spaces,
        standing=Clients(client_one=ALL),
        remote_writes_enabled=True,
        clock=bench.now,
    )


def test_an_observer_finds_and_follows_a_direct_publication_its_creator_left(bench: Bench) -> None:
    """R03 F10: no id was handed over, and pending, applied and failed look different."""
    remote = _watched(bench)
    assert _look(remote)["publications"] == []
    begun = remote.begin([entry("a"), entry("b")])
    assert begun["status_scope"] == "creator_and_observers"
    _send(remote, begun, ["a", "b"])
    # From here on the creator does nothing.
    (listed,) = _look(remote)["publications"]
    assert listed == {
        "publication_id": begun["publication_id"],
        "workspace_id": "direct",
        "state": "SEALED",
        "terminal": False,
        "began_at": listed["began_at"],
        "files": 2,
    }
    named = {"publication_id": listed["publication_id"]}
    assert _states(_look(remote, **named)) == {"a": "staged", "b": "staged"}
    (bench.roots["direct"] / "pub/b").write_bytes(b"someone was first")
    _worker(bench, remote).run_once(PRINCIPAL)
    page = _look(remote, **named)
    assert (page["state"], page["terminal"]) == ("PARTIAL", True)
    assert _states(page) == {"a": "verified", "b": "conflict"}
    assert page["rows"][0]["receipt"]["path"] == "pub/a"
    assert _look(remote)["publications"][0]["state"] == "PARTIAL"


def test_an_observer_follows_a_publication_through_the_operators_approval(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bench.operator, "_standing", Clients(client_one=ALL))
    remote = _watched(bench)
    begun = remote.begin([entry("a"), entry("b")], workspace="work")
    _send(remote, begun, ["a", "b"])
    named = {"publication_id": _look(remote)["publications"][0]["publication_id"]}
    assert _states(_look(remote, **named)) == {"a": "staged", "b": "staged"}
    bench.requester().run_once(PRINCIPAL)
    page = _look(remote, **named)
    assert (page["state"], _states(page)) == (
        "AWAITING_APPROVAL",
        {"a": "pending_approval", "b": "pending_approval"},
    )
    changes = {row["item_id"]: row["pending_change_id"] for row in bench.rows(
        "file_publication_items")}  # fmt: skip
    assert all(changes.values()) and not any(change in str(page) for change in changes.values())
    bench.approve(changes["a"])
    assert _states(_look(remote, **named)) == {"a": "verified", "b": "pending_approval"}


def test_it_is_shown_nothing_it_could_act_with(bench: Bench) -> None:
    remote = _watched(bench)
    begun = remote.begin([entry("a"), entry("d/b")])
    named = {"publication_id": begun["publication_id"]}
    page = _look(remote, **named)
    (stored,) = bench.rows("file_publications")
    uploads = [row["staged_upload_id"] for row in bench.rows("file_publication_items")]
    for secret in (
        stored["manifest_sha256"],
        stored["request_key"],
        stored["client_ref"],
        *uploads,
    ):
        assert secret not in str(page) + str(_look(remote))
    hidden = {"pending_change_id", "generation", "offset", "retryable", "manifest_sha256"}
    assert not hidden & {name for row in (page, *page["rows"]) for name in row}
    # Not even with every write grant can it do anything to it.
    for name, more in (
        ("stage", {"items": _texts({"a": body("a")})}),
        ("finalize", {}),
        ("cancel", None),
        ("status", None),
    ):
        payload = named if more is None else {**_named(begun), **more}
        assert remote.refused(name, payload, client=WATCHER) == NOT_FOUND
    assert remote.call("status", named)["state"] == "OPEN"


def test_who_is_not_assigned_learns_nothing(bench: Bench) -> None:
    """One answer: unknown, another creator's, outside the folder, or not assigned."""
    remote = _watched(bench, "direct=pub/in;creator=client-one;observers=client-two")
    inside = remote.begin([entry("a")], root="pub/in")["publication_id"]
    others = [
        remote.begin([entry("b")], root="pub", number=1),
        remote.begin([entry("c")], root="pub", workspace="work", number=2),
        remote.begin([entry("d")], root="pub/in", client="client-three", number=3),
    ]
    assert [each["status_scope"] for each in others] == ["creator"] * 3
    for hidden in (*(each["publication_id"] for each in others), "fwpub_" + "0" * 32):
        assert _refused(remote, publication_id=hidden) == NOT_FOUND
    assert [each["publication_id"] for each in _look(remote)["publications"]] == [inside]
    for stranger in ("client-three", "client-one"):
        assert _look(remote, client=stranger)["publications"] == []
        assert _refused(remote, client=stranger, publication_id=inside) == NOT_FOUND


def test_a_folder_does_not_cover_one_that_only_begins_like_it(bench: Bench) -> None:
    (bench.roots["direct"] / "pub_").mkdir()
    (bench.roots["direct"] / "publ").mkdir()
    remote = _watched(bench)
    for number, root in enumerate(("publ", "pub_")):
        begun = remote.begin([entry("a")], root=root, number=number)
        assert begun["status_scope"] == "creator"
    whole = _watched(bench, "direct=;creator=client-one;observers=client-two")
    begun = whole.begin([entry("a")], root="publ", number=5)
    assert _look(whole)["publications"][0]["publication_id"] == begun["publication_id"]
    narrowed = _watched(bench, "direct=pub_;creator=client-one;observers=client-two")
    assert _look(narrowed)["publications"] == []
    assert _refused(narrowed, publication_id=begun["publication_id"]) == NOT_FOUND


def test_an_assignment_reaches_only_what_begins_after_it(bench: Bench) -> None:
    early = Remote(bench).begin([entry("a")])
    assert early["status_scope"] == "creator"
    remote = _watched(bench)
    assert _look(remote)["publications"] == []
    assert _refused(remote, publication_id=early["publication_id"]) == NOT_FOUND
    # Repeating the begin does not add anyone either.
    assert remote.begin([entry("a")]) == {**early, "replayed": True}
    assert _look(remote)["publications"] == []
    # Nor does being assigned later help where someone else is an observer already.
    theirs = remote.begin([entry("b")], number=1)["publication_id"]
    more = _watched(bench, "direct=pub;creator=client-one;observers=client-two|client-three")
    assert _look(more, client="client-three")["publications"] == []
    assert _refused(more, client="client-three", publication_id=theirs) == NOT_FOUND
    # And whose publications it may see is asked again, for the list as for one.
    other = _watched(bench, "direct=pub;creator=client-three;observers=client-two")
    assert _look(other)["publications"] == []
    assert _refused(other, publication_id=theirs) == NOT_FOUND


def test_access_ends_between_two_pages(bench: Bench) -> None:
    remote = _watched(bench)
    begun = remote.begin([entry("a"), entry("b"), entry("c")])
    named = {"publication_id": begun["publication_id"], "page_size": 1}
    following = {**named, "cursor": _look(remote, **named)["next_cursor"]}
    assert _states(_look(remote, **following)) == {"b": "declared"}
    # The monitoring grant, or the ordinary read grant.
    for lost in OBSERVER_GRANTS:
        code, _details = remote.refused(
            "monitor", following, client=WATCHER, granted=WATCHES - {lost}
        )
        # Without its own grant the name is not there for this client.
        own = lost is Capability.FILES_PUBLICATION_MONITOR
        assert code == ("unsupported" if own else "denied")
        assert remote.refused("monitor", {}, client=WATCHER, granted=WATCHES - {lost})[0] == code
    # The assignment, and the workspace itself.
    unassigned = _watched(bench, "")
    assert _refused(unassigned, **following) == NOT_FOUND
    assert _look(unassigned)["publications"] == []
    closed = tuple(
        replace(space, allowed_clients=frozenset({"client-one"})) for space in bench.spaces
    )
    hidden = _watched(bench, spaces=closed)
    assert _refused(hidden, **following) == NOT_FOUND
    assert _look(hidden)["publications"] == []
    assert _states(_look(remote, **following)) == {"b": "declared"}


def test_the_pages_of_both_are_apart(bench: Bench) -> None:
    """Neither can use the other's cursor, and neither can end the other's."""
    remote = _watched(bench)
    begun = remote.begin([entry("a"), entry("b")])
    named = {"publication_id": begun["publication_id"], "page_size": 1}
    own = {**named, "cursor": remote.call("status", named)["next_cursor"]}
    cursors = []
    for _again in range(20):
        bench.at += 1
        cursors.append(_look(remote, **named)["next_cursor"])
    assert _states(remote.call("status", own)) == {"b": "declared"}
    assert _refused(remote, **own) == ("invalid_request", ["invalid_cursor", "cursor"])
    theirs = {**named, "cursor": cursors[-1]}
    assert remote.refused("status", theirs)[1] == ["invalid_cursor", "cursor"]
    assert _refused(remote, **{**named, "cursor": cursors[0]})[1][0] == "cursor_expired"
    assert _states(_look(remote, **theirs)) == {"b": "declared"}
    # Once it is over, nothing is kept for a page, and a cursor still has one reader.
    remote.call("cancel", {"publication_id": begun["publication_id"]})
    settled = {**named, "cursor": _look(remote, **named)["next_cursor"]}
    assert _states(_look(remote, **settled)) == {"b": "cancelled"}
    assert remote.refused("status", settled)[1] == ["invalid_cursor", "cursor"]


def test_the_list_is_paged_newest_first_and_ends_with_the_receipts(bench: Bench) -> None:
    remote = _watched(bench)
    began = []
    for number in range(5):
        bench.at += number % 2  # two of them at the same moment
        began.append(remote.begin([entry("a")], number=number)["publication_id"])
    seen, cursor = [], None
    for _page in range(5):
        page = _look(remote, page_size=1, **({} if cursor is None else {"cursor": cursor}))
        seen += [each["publication_id"] for each in page["publications"]]
        cursor = page["next_cursor"]
    assert cursor is None
    assert sorted(seen) == sorted(began) and len(set(seen)) == 5
    assert seen[0] in began[3:] and seen[-1] == began[0]
    for wrong in ("x", "1.fwpub_short", f"0.{began[0]}", f"{'9' * 17}.{began[0]}"):
        assert _refused(remote, cursor=wrong) == ("invalid_request", ["invalid_cursor", "cursor"])
    remote.call("cancel", {"publication_id": began[0]})
    bench.at += 30 * 24 * 3600
    assert began[0] in str(_look(remote))
    bench.at += 1
    assert began[0] not in str(_look(remote))
    assert _refused(remote, publication_id=began[0]) == (
        "conflict",
        ["expired_intent", "publication_id"],
    )


@pytest.mark.parametrize("why", ["unassigned", "no grant", "no read", "revoked", "other"])
def test_monitoring_can_be_required(bench: Bench, why: str) -> None:
    """A begin that needs a witness is refused whole unless one could look right now."""
    clients = Clients(client_two=WATCHES)
    text = ASSIGNED
    if why == "unassigned":
        text = "work=pub;creator=client-one;observers=client-two"
    elif why == "no grant":
        clients = Clients(client_two=frozenset({Capability.FILES_STAT}))
    elif why == "no read":
        clients = Clients(client_two=frozenset({Capability.FILES_PUBLICATION_MONITOR}))
    elif why == "revoked":
        clients = Clients()
    else:
        clients.principal_id = "prn_someoneelse0001"
    remote = _watched(bench, text, clients=clients)
    refused = remote.begin([entry("a")], monitored=True)["error"]
    assert (refused["code"], refused["safe_details"]) == (
        "unsupported",
        ["no_observer", "monitoring_required"],
    )
    assert bench.rows("file_publications") == []
    assert remote.begin([entry("a")])["status_scope"] == "creator"
    assert bench.rows("file_publication_observers") == []
    monitored = _watched(bench).begin([entry("b")], monitored=True, number=1)
    assert monitored["status_scope"] == "creator_and_observers"


def test_an_assignment_to_an_unknown_workspace_is_nothing(bench: Bench) -> None:
    assignment = ObserverAssignment("nowhere", "", "client-one", "client-two")
    observers = PublicationObservers([assignment], workspaces=bench.spaces)
    assert observers.scopes(_ref("client-two")) == ()
