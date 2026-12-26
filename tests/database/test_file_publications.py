"""The publication ledger on PostgreSQL: admission, replay, staging, leases, space (BWFP WP2).

Real database, real store, real operator; the worker is the harness's adapter.
Rows are read with separate connections and files with `os`, never through what
a method returned. Simultaneous and killed cases run in separate processes.
"""

# ruff: noqa: ANN401 - rows, steps and patched calls are of any type
from __future__ import annotations

import errno
import json
import os
import threading
from collections.abc import Iterator
from dataclasses import fields, replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.exc import DBAPIError

from my_pa.application import file_publication as service
from my_pa.application.file_publication import (
    FilePublicationLedger,
    ObservedInstall,
    PublicationCreator,
    PublicationLease,
    StalePublicationLease,
)
from my_pa.domain.files.errors import FilesRefusal
from my_pa.domain.files.publication import (
    PublicationRefusal,
    PublicationSupport,
    canonical_bytes,
)
from my_pa.domain.files.publication_ledger import (
    AttemptOutcome,
    Need,
    PoolBudget,
    PublicationLimits,
    ReservationKind,
    StorageObservation,
    fits,
)
from my_pa.infrastructure.file_workspace import store as store_module
from tests.database.file_publication_harness import (
    CREATOR,
    GIB,
    LOCAL,
    OTHER_PRINCIPAL,
    PRINCIPAL,
    ROOMY,
    T0,
    Bench,
    body,
    entry,
    key,
    killed,
    request,
    together,
)
from tests.security.files_publication_guard_harness import identity, recorded

pytestmark = pytest.mark.database

VECTORS = json.loads(
    (Path(__file__).parents[1] / "contract" / "files_publication" / "vectors.json").read_text()
)
REFUSED = "UNSUPPORTED_REPLACEMENT_STRATEGY"
DISPLACED = "EXTERNAL_CHANGE_DISPLACED"
NOTHING = dict.fromkeys(
    ("publications", "publication_items", "publication_parents", "publication_issuances",
     "publication_attempts", "publication_outbox", "publication_reservations"), 0
)  # fmt: skip


@pytest.fixture
def bench(migrated_engine: Engine, tmp_path: Path) -> Bench:
    return Bench(migrated_engine, tmp_path)


def _url(bench: Bench) -> str:
    return bench.engine.url.render_as_string(hide_password=False)


def _child(bench: Bench, **more: Any) -> dict[str, Any]:
    return {"url": _url(bench), "base": str(bench.base), "at": bench.at, **more}


def _refused(bench: Bench, entries: list[dict[str, Any]], **more: Any) -> str:
    with pytest.raises(PublicationRefusal) as caught:
        bench.begin(entries, **more)
    return caught.value.code


# ---- the contract's transition vectors, against the real ledger --------------------------

#: Cursors, filters and pinned revisions are the status operation's (WP6).
PAGED = {
    "tr-status-pages-pin-a-revision",
    "tr-status-cursor-boundaries",
    "tr-status-terminal-pages-last-for-retention",
}
TRANSITIONS = [vector for vector in VECTORS["transitions"] if vector["id"] not in PAGED]


class Replay:
    """The vector steps as service calls. Abstract manifests become real inventories."""

    def __init__(self, bench: Bench) -> None:
        self.bench, self.ledger = bench, bench.ledger
        self.publication = ""
        self.creator = CREATOR
        self.known: dict[tuple[str, str], tuple[str, dict[str, bytes]]] = {}
        self.manifests: dict[str, str] = {}
        self.contents: dict[str, bytes] = {}
        self.lease: PublicationLease | None = None

    @staticmethod
    def _creator(name: str) -> PublicationCreator:
        letter = {"client-a": "a", "client-b": "b"}[name]
        return PublicationCreator(PRINCIPAL, "local_principal:gcrt_" + letter * 40)

    def step(self, op: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            answer: dict[str, Any] = getattr(self, f"_{op}")(**args)
        except PublicationRefusal as refusal:
            return {"error": refusal.code}
        except FilesRefusal as refusal:
            return {"error": refusal.code}
        return answer

    def _begin(
        self,
        *,
        key: str,
        manifest: str,
        items: list[str],
        parents: list[str] | None = None,
        creator: str = "client-a",
    ) -> dict[str, Any]:
        under = f"{parents[-1]}/" if parents else ""
        contents = {item: body(manifest + item) for item in items}
        entries = [entry(under + item, contents[item], item=item) for item in items]
        who = self._creator(creator)
        answer = self.ledger.begin(who, request(entries, request_key=key))
        self.creator, self.contents = who, contents
        self.publication = answer["publication_id"]
        self.manifests[manifest] = answer["manifest_sha256"]
        return answer

    def _stage(self, *, manifest: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        sent = []
        for each in items:
            one = {name: value for name, value in each.items() if name not in ("matches", "ttl")}
            if "ttl" in each:
                one["ttl_seconds"] = each["ttl"]
            if "text" in each:
                right = self.contents.get(each["item_id"], b"").decode()
                one["text"] = right if each.get("matches", True) else each["text"]
            sent.append(one)
        found = self.manifests.get(manifest, "0" * 64)
        results = self.ledger.stage(self.creator, self.publication, found, sent)
        for result in results:
            assert "token" not in result  # the ledger never has one to give
            if result["disposition"] == "ISSUED":
                result["token"] = True  # what the transport would mint here
        return {"results": results}

    def _write(self, *, item: str, generation: int, offset: int) -> dict[str, Any]:
        return self.ledger.record_progress(
            self.creator, self.publication, item, generation=generation, received_bytes=offset
        )

    def _complete(self, *, item: str, generation: int, matches: bool = True) -> dict[str, Any]:
        row = self.bench.item(self.publication, item)
        if row["state"] == "receiving":
            store = self.bench.stores["direct"]
            store.discard_upload(row["staged_upload_id"])
            store.begin_upload(row["staged_upload_id"], publication=True)
            content = self.contents[item] if matches else b"other"
            store.append_upload(row["staged_upload_id"], 0, [content], limit=len(content))
        return self.ledger.complete_stage(
            self.creator, self.publication, item, generation=generation
        )

    def _finalize(self, *, manifest: str) -> dict[str, Any]:
        found = self.manifests.get(manifest, "0" * 64)
        return self.ledger.finalize(self.creator, self.publication, found)

    def _claim(self) -> dict[str, Any]:
        self.lease = self.ledger.claim(PRINCIPAL, "worker-1")
        state = self.bench.scalar(
            "SELECT state FROM knowledge.file_publications WHERE publication_id = :p",
            p=self.publication,
        )
        return {"claimed": self.lease is not None, "state": state}

    def _cancel(self) -> dict[str, Any]:
        return self.ledger.cancel(self.creator, self.publication)

    def _status(self, *, creator: str | None = None) -> dict[str, Any]:
        who = self.creator if creator is None else self._creator(creator)
        found = self.ledger.status(who, self.publication)
        rows = [(each["path"], each["outcome"]) for each in found["parents"]]
        rows += [(each["item_id"], each["state"]) for each in found["items"]]
        return {
            "rows": [name for name, _ in rows],
            "states": [state for _, state in rows],
            "revision": found["revision"],
        }

    def _outcomes(
        self, *, items: dict[str, Any] | None = None, parents: dict[str, str] | None = None
    ) -> dict[str, Any]:
        assert self.lease is not None
        lease, state = self.lease, ""
        for number, (path, outcome) in enumerate((parents or {}).items()):
            if outcome == "pending":
                state = self.ledger.link_pending(lease, f"fwpnd_parent{number:06d}", parent=path)
            else:
                state = self.ledger.settle_parent(lease, path, outcome)
        for number, (item, outcome) in enumerate((items or {}).items()):
            wanted, reason = outcome if isinstance(outcome, list) else (outcome, None)
            held = self.bench.item(self.publication, item)
            if wanted == held["state"] or wanted == "waiting_parent":
                continue
            if wanted == "pending_approval":
                state = self.ledger.link_pending(lease, f"fwpnd_item{number:08d}", item_id=item)
            elif reason in ("approval_expired", "approval_denied"):
                state = self.ledger.decline(lease, item, reason)
            else:
                state = self._attempt(lease, item, wanted, reason, held)
        if not state:
            state = self.ledger.refresh(lease)
        return {"state": state, "terminal": state in service.TERMINAL_STATES}

    def _attempt(
        self, lease: PublicationLease, item: str, wanted: str, reason: str | None, held: Any
    ) -> str:
        attempt = next(
            (
                row["attempt_id"]
                for row in self.bench.rows("file_publication_attempts", self.publication)
                if row["item_id"] == item and row["outcome"] is None
            ),
            None,
        )
        if attempt is None:
            attempt = self.ledger.start_attempt(lease, item).attempt_id
        assert attempt is not None
        if wanted == "applying":
            return "APPLYING"
        observed = None
        if wanted == "verified":
            observed = ObservedInstall(
                "fv1_" + "1" * 64, held["byte_length"], held["sha256"], self.bench.now()
            )
        outcome = {
            "verified": AttemptOutcome.VERIFIED,
            "applied_unverified": AttemptOutcome.UNVERIFIED,
            "indeterminate": AttemptOutcome.INDETERMINATE,
            "retryable_error": AttemptOutcome.RETRYABLE,
        }.get(wanted, AttemptOutcome.REFUSED)
        return self.ledger.settle_attempt(lease, attempt, outcome, reason=reason, observed=observed)


def _agrees(expected: Any, found: Any, where: str) -> None:
    if isinstance(expected, dict):
        for name, value in expected.items():
            if value is None:
                assert found.get(name) is None, f"{where}.{name}"
            else:
                assert name in found, f"{where}.{name} missing from {found}"
                _agrees(value, found[name], f"{where}.{name}")
    elif isinstance(expected, list):
        assert len(expected) == len(found), where
        for index, (one, other) in enumerate(zip(expected, found, strict=True)):
            _agrees(one, other, f"{where}[{index}]")
    else:
        assert expected == found, where


@pytest.mark.parametrize("vector", TRANSITIONS, ids=lambda vector: vector["id"])
def test_a_transition_vector_holds_for_the_real_ledger(
    bench: Bench, vector: dict[str, Any]
) -> None:
    """`unstaged` is the one expected member left out: the refusal carries no count."""
    replay = Replay(bench)
    for number, step in enumerate(vector["steps"]):
        bench.at = T0 + step["at"]
        expected = {name: value for name, value in step["expect"].items() if name != "unstaged"}
        _agrees(expected, replay.step(step["op"], step["args"]), f"{number}:{step['op']}")


def test_every_vector_operation_is_replayed_or_named_as_paging() -> None:
    assert len(TRANSITIONS) == len(VECTORS["transitions"]) - len(PAGED) == 37


# ---- begin: whole or nothing ------------------------------------------------------------


def test_an_admission_writes_its_intent_and_the_rows_rebuild_the_digest(bench: Bench) -> None:
    entries = [entry("a/b/one"), entry("a/two", b"")]
    publication_id = bench.begin(entries)
    (header,) = bench.rows("file_publications")
    assert (header["owner_principal_id"], header["client_ref"]) == (PRINCIPAL, LOCAL)
    assert (header["state"], header["lease_fence"], header["settled_at"]) == ("OPEN", 0, None)
    items = bench.rows("file_publication_items", publication_id)
    canonical = canonical_bytes(
        {
            "schema_version": header["schema_version"],
            "workspace_id": header["workspace_id"],
            "destination_root": header["destination_root"],
            "entries": [
                {name: row[name] for name in
                 ("item_id", "relative_path", "byte_length", "sha256", "intent")}
                for row in sorted(items, key=lambda row: row["item_id"])
            ],
        }
    )  # fmt: skip
    assert service.hashlib.sha256(canonical).hexdigest() == header["manifest_sha256"]
    parents = bench.rows("file_publication_parents", publication_id)
    assert {(row["path"], row["parent_path"]) for row in parents} == {("a", None), ("a/b", "a")}
    assert {row["relative_path"]: row["parent_path"] for row in items} == {
        "a/b/one": "a/b", "a/two": "a",
    }  # fmt: skip
    assert {row["replacement_strategy"] for row in items} == {"create_exclusive_v1"}
    assert not (bench.roots["direct"] / "a").exists()


@pytest.mark.parametrize(
    ("entries", "code"),
    [
        ([entry("a"), entry("a", item="b")], "duplicate_path"),
        ([entry("a"), entry("b", item="a")], "duplicate_item_id"),
        ([entry("a"), entry("a/b")], "path_collision"),
        ([entry("../a", item="a")], "invalid_path"),
        ([entry("cafe\u0301", item="a")], "noncanonical_name"),
        ([entry("there")], "exists"),
        ([entry("there/below")], "exists"),
        ([], "empty_manifest"),
    ],
    ids=["path", "id", "collision", "escape", "alias", "exists", "under-a-file", "empty"],
)
def test_a_refused_inventory_leaves_no_row_file_or_reservation(
    bench: Bench, entries: list[dict[str, Any]], code: str
) -> None:
    (bench.roots["direct"] / "there").write_bytes(b"x")
    assert _refused(bench, entries) == code
    assert bench.counts() == NOTHING and bench.staged() == []


def test_one_replace_refuses_the_whole_set_where_names_cannot_be_exchanged(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC-02, R04, S04: refused whole before anything is reserved, target never named."""
    area = bench.roots["direct"]
    target = area / "f"
    target.write_bytes(b"synthetic original\n")
    version = bench.stores["direct"].stat("f").version
    before = identity(target)
    monkeypatch.setattr(
        bench.stores["direct"],
        "publication_support",
        lambda: PublicationSupport(create_exclusive=True, conditional_replace=False),
    )
    with recorded(area, "f") as calls, pytest.raises(PublicationRefusal) as caught:
        bench.begin(
            [entry("new"), entry("f", intent="replace", expected_version=version)],
            workspace="direct",
        )
    assert (caught.value.code, caught.value.index) == (REFUSED.lower(), 1)
    assert not any(e["original_is_source"] or e["original_is_destination"] for e in calls.events)
    assert identity(target) == before and bench.stores["direct"].stat("f").version == version
    assert bench.counts() == NOTHING


def test_a_replace_is_admitted_where_names_exchange(bench: Bench) -> None:
    """S04 (owner decision 2026-12-22): both kinds of workspace, beside a create."""
    for workspace, area in (("direct", "direct"), ("work", "work")):
        target = bench.roots[area] / "f"
        target.write_bytes(b"synthetic original\n")
        version = bench.stores[area].stat("f").version
        before = identity(target)
        publication_id = bench.begin(
            [entry("new"), entry("f", intent="replace", expected_version=version)],
            workspace=workspace,
        )
        row = bench.item(publication_id, "f")
        assert (row["intent"], row["replacement_strategy"]) == ("replace", "preserve_by_link_v1")
        assert identity(target) == before


def test_a_key_outlives_its_receipt_only_as_a_refusal(bench: Bench) -> None:
    """AC-14: a replay at 30 days, `expired_intent` after, with or without a sweep."""
    publication_id = bench.sealed(["a"])
    assert bench.apply_direct(bench.claim(), "a") == "VERIFIED"
    month = 30 * 24 * 3600
    bench.at = T0 + month
    assert bench.begin([entry("a")]) == publication_id
    bench.at = T0 + month + 1
    for _ in range(2):
        assert _refused(bench, [entry("a")]) == "expired_intent"
        bench.ledger.sweep(PRINCIPAL)
    with pytest.raises(PublicationRefusal, match="expired_intent"):
        bench.ledger.status(CREATOR, publication_id)
    assert bench.counts()["publications"] == 1  # the row stays; nothing revives it


def test_another_principal_or_client_sees_nothing(bench: Bench) -> None:
    publication_id = bench.begin([entry("a")])
    for other in (
        PublicationCreator(OTHER_PRINCIPAL, LOCAL),
        PublicationCreator(PRINCIPAL, "remote_client:gcrt_" + "a" * 40),
    ):
        with pytest.raises(FilesRefusal) as caught:
            bench.ledger.status(other, publication_id)
        assert caught.value.code == "not_found"
        with pytest.raises(FilesRefusal):
            bench.ledger.cancel(other, publication_id)
    assert bench.ledger.claim(OTHER_PRINCIPAL, "worker-1") is None


# ---- simultaneous sessions -----------------------------------------------------------------


def test_simultaneous_begins_of_one_intent_admit_once(bench: Bench) -> None:
    sent = request([entry("a"), entry("d/b")])
    results = together("begin", [_child(bench, request=sent)] * 8)
    assert len({result["publication_id"] for result in results}) == 1
    assert sorted(result["replayed"] for result in results) == [False] + [True] * 7
    counts = bench.counts()
    assert (counts["publications"], counts["publication_items"]) == (1, 2)
    assert counts["publication_parents"] == 1
    assert counts["publication_reservations"] == 2 * 2 + 1


def test_simultaneous_begins_of_changed_intents_conflict(bench: Bench) -> None:
    sent = [request([entry("a", body(str(number)))]) for number in range(6)]
    results = together("begin", [_child(bench, request=each) for each in sent])
    assert sum("publication_id" in result for result in results) == 1
    assert [r for r in results if "error" in r] == [{"error": "intent_conflict"}] * 5
    assert bench.counts()["publications"] == 1


@pytest.mark.parametrize("scarce", ["bytes", "inodes", "batches"])
def test_simultaneous_admissions_never_pass_a_limit(bench: Bench, scarce: str) -> None:
    """AC-03, AC-10: eight processes, room for three; five leave nothing behind."""
    block = bench.stores["direct"].storage_observation().block_size
    each = 2 * (2 * block)  # a stage and an install, each one data and one metadata block
    budget = {"bytes": 100 * GIB, "inodes": 100_000, "headroom_bytes": 0, "headroom_inodes": 0}
    limits = {"live_per_client": 99, "live_global": 99}
    if scarce == "bytes":
        budget["bytes"] = 3 * each + each - 1
    elif scarce == "inodes":
        budget["inodes"] = 7
    else:
        limits["live_global"] = 3
    results = together(
        "begin",
        [
            _child(
                bench,
                request=request([entry(f"f{number}")], request_key=key(number)),
                budget=budget,
                limits=limits,
            )
            for number in range(8)
        ],
    )
    assert sum("publication_id" in result for result in results) == 3
    assert [r for r in results if "error" in r] == [{"error": "quota"}] * 5
    counts = bench.counts()
    assert (counts["publications"], counts["publication_items"]) == (3, 3)
    assert bench.space() == {"held": (3 * each, 6)}


def test_simultaneous_requests_with_one_issuance_id_issue_once(bench: Bench) -> None:
    publication_id = bench.begin([entry("a")])
    ticket = {
        "item_id": "a",
        "issuance_id": "same",
        "expected_generation": 0,
        "request_ticket": True,
    }
    options = _child(
        bench, publication=publication_id, manifest=bench.manifest(publication_id), items=[ticket]
    )
    results = together("stage", [options] * 6)
    given = sorted(result[0]["disposition"] for result in results)
    assert given == ["ALREADY_ISSUED"] * 5 + ["ISSUED"]
    (issued,) = bench.rows("file_publication_issuances")
    assert (issued["issued_generation"], bench.item(publication_id, "a")["generation"]) == (1, 1)
    rotations = [
        {**options, "items": [{**ticket, "issuance_id": f"r{n}", "expected_generation": 1}]}
        for n in range(6)
    ]
    given = sorted(result[0]["disposition"] for result in together("stage", rotations))
    assert given == ["GENERATION_CONFLICT"] * 5 + ["ISSUED"]
    assert bench.item(publication_id, "a")["generation"] == 2


def test_simultaneous_finalizes_and_claims_have_one_winner(bench: Bench) -> None:
    publication_id = bench.begin([entry("a")])
    bench.stage(publication_id, {"a": body("a")})
    options = _child(bench, publication=publication_id, manifest=bench.manifest(publication_id))
    results = together("finalize", [options] * 5)
    assert sorted(result["joined"] for result in results) == [False] + [True] * 4
    assert len(bench.rows("file_publication_outbox")) == 1
    claims = together("claim", [_child(bench, worker=f"w{number}") for number in range(6)])
    assert [claim for claim in claims if claim] == [{"p": publication_id, "fence": 1}]


def test_simultaneous_sweeps_release_once(bench: Bench) -> None:
    publication_id = bench.sealed(["a", "b", "c"])
    bench.ledger.cancel(CREATOR, publication_id)
    held = bench.space()["held"]
    results = together("sweep", [_child(bench)] * 5)
    assert sum(result["released"] for result in results) == held[1]
    assert bench.space() == {"released": held} and bench.staged() == []
    assert bench.ledger.sweep(PRINCIPAL) == {"expired": 0, "released": 0}


# ---- leases and fences ----------------------------------------------------------------------


def test_a_replaced_worker_can_neither_start_nor_settle(bench: Bench) -> None:
    publication_id = bench.sealed(["a", "b"])
    first = bench.claim("worker-1")
    start = bench.ledger.start_attempt(first, "a")
    assert bench.ledger.claim(PRINCIPAL, "worker-2") is None  # still leased
    bench.at += 61
    second = bench.claim("worker-2")
    assert (second.publication_id, second.fence) == (publication_id, first.fence + 1)
    before = bench.rows("file_publication_attempts")
    assert start.attempt_id is not None
    for stale in (
        lambda: bench.ledger.start_attempt(first, "b"),
        lambda: bench.ledger.settle_attempt(
            first, start.attempt_id, AttemptOutcome.REFUSED, reason="denied"
        ),
        lambda: bench.ledger.renew(first),
        lambda: bench.ledger.settle_attempt(
            replace(first, worker="worker-2"), start.attempt_id, AttemptOutcome.INDETERMINATE
        ),
        lambda: bench.ledger.renew(replace(second, worker="worker-1")),
        lambda: bench.ledger.settle_attempt(
            second, start.attempt_id, AttemptOutcome.REFUSED, reason="denied"
        ),
    ):
        with pytest.raises(StalePublicationLease):
            stale()
    assert bench.rows("file_publication_attempts") == before
    assert bench.ledger.unresolved(second) == (start.attempt_id,)


def test_a_lapsed_lease_may_settle_but_not_start_until_it_is_replaced(bench: Bench) -> None:
    bench.sealed(["a", "b"])
    lease = bench.claim()
    start = bench.ledger.start_attempt(lease, "a")
    bench.at += 61
    with pytest.raises(StalePublicationLease):
        bench.ledger.start_attempt(lease, "b")
    assert bench.install(lease, "a", start) == "APPLYING"
    assert bench.item(lease.publication_id, "a")["state"] == "verified"


def test_an_item_has_one_open_attempt(bench: Bench) -> None:
    bench.sealed(["a"])
    lease = bench.claim()
    bench.ledger.start_attempt(lease, "a")
    with pytest.raises(FilesRefusal):
        bench.ledger.start_attempt(lease, "a")
    assert len(bench.rows("file_publication_attempts")) == 1


# ---- the seal and its outbox, around a commit ---------------------------------------------------


@pytest.mark.parametrize("die", ["before", "after"])
def test_a_seal_and_its_outbox_row_are_one_fact(bench: Bench, die: str) -> None:
    publication_id = bench.begin([entry("a")])
    bench.stage(publication_id, {"a": body("a")})
    manifest = bench.manifest(publication_id)
    options = _child(bench, publication=publication_id, manifest=manifest)
    killed("finalize", {**options, "die": die})
    state = bench.rows("file_publications")[0]["state"]
    outbox = [row["topic"] for row in bench.rows("file_publication_outbox")]
    assert (state, outbox) == (("SEALED", ["sealed"]) if die == "after" else ("OPEN", []))
    again = bench.ledger.finalize(CREATOR, publication_id, manifest)
    assert again == {"state": "SEALED", "joined": die == "after"}
    assert len(bench.rows("file_publication_outbox")) == 1
    bench.claim()
    assert bench.rows("file_publication_outbox")[0]["delivered_at"] is not None


def test_a_begin_that_died_before_its_commit_left_nothing(bench: Bench) -> None:
    killed("begin", _child(bench, request=request([entry("a")]), die="before"))
    assert bench.counts() == NOTHING
    assert bench.begin([entry("a")])


def test_a_stage_that_died_before_its_commit_is_repeated_over_its_own_bytes(bench: Bench) -> None:
    """AC-06: the bytes are durable and the row is not; the retry replaces them."""
    publication_id = bench.begin([entry("a")])
    text_item = {
        "item_id": "a",
        "issuance_id": "text-a",
        "expected_generation": 0,
        "text": body("a").decode(),
    }
    options = _child(
        bench,
        publication=publication_id,
        manifest=bench.manifest(publication_id),
        items=[text_item],
    )
    killed("stage", {**options, "die": "before"})
    upload = bench.item(publication_id, "a")["staged_upload_id"]
    assert bench.staged() == [f"{upload}.publication"]  # accounted for by its id
    assert bench.item(publication_id, "a")["state"] == "declared"
    assert bench.rows("file_publication_issuances") == []
    assert bench.stage(publication_id, {"a": body("a")})[0]["disposition"] == "STAGED"
    assert len(bench.staged()) == 1


@pytest.mark.parametrize("damage", ["changed", "missing"])
def test_a_finalize_reads_the_staged_bytes_again(bench: Bench, damage: str) -> None:
    publication_id = bench.begin([entry("a")])
    bench.stage(publication_id, {"a": body("a")})
    (staged,) = (bench.roots["direct"] / ".my-pa" / "staging").iterdir()
    if damage == "changed":
        staged.write_bytes(body("other"))
    else:
        staged.unlink()
    with pytest.raises(PublicationRefusal, match="digest_mismatch"):
        bench.ledger.finalize(CREATOR, publication_id, bench.manifest(publication_id))
    assert bench.rows("file_publication_outbox") == []


# ---- an apply that dies, and what may be said afterwards ---------------------------------------


@pytest.mark.parametrize(
    ("point", "installed", "after"),
    [
        ("after-journal", False, "retryable_error"),
        ("before-link", False, "indeterminate"),
        ("after-link", True, "verified"),
        ("before-receipt-commit", True, "indeterminate"),
        ("after-receipt-commit", True, "verified"),
    ],
)
def test_a_killed_apply_is_reconciled_never_repeated_or_credited(
    bench: Bench, point: str, installed: bool, after: str
) -> None:
    """AC-06. `before-link` did nothing visible, but the store had already set the
    staged file's published mode, so it cannot be *proved* here. `after-link` left the
    staged object with both names, which proves the install (WP4)."""
    publication_id = bench.sealed(["a"])
    killed("apply", _child(bench, worker="worker-1", item="a", point=point))
    target = bench.roots["direct"] / "a"
    assert target.exists() is installed
    before = identity(target)
    if point == "after-receipt-commit":
        assert bench.item(publication_id, "a")["state"] == after
        assert bench.ledger.claim(PRINCIPAL, "worker-2") is None
        assert bench.item(publication_id, "a")["installed_version"] == (
            bench.stores["direct"].stat("a").version
        )
        return
    assert bench.item(publication_id, "a")["state"] == "applying"
    bench.at += 61
    lease = bench.claim("worker-2")
    (attempt,) = bench.ledger.unresolved(lease)
    with pytest.raises(FilesRefusal):
        bench.ledger.start_attempt(lease, "a")
    state = bench.ledger.reconcile(lease, attempt)
    row = bench.item(publication_id, "a")
    version = bench.stores["direct"].stat("a").version if after == "verified" else None
    assert (row["state"], row["installed_version"]) == (after, version)
    # Settling it may take the staging name off, and does nothing else to the file.
    moved = {"nlink", "ctime_ns"} if after == "verified" else set()
    assert {key: value for key, value in identity(target).items() if key not in moved} == {
        key: value for key, value in before.items() if key not in moved
    }
    if after == "verified":
        assert (state, bench.staged()) == ("VERIFIED", [])
    elif after == "indeterminate":
        assert state == "PARTIAL"
        space = bench.space()
        assert set(space) == {"retained"}
        assert bench.ledger.sweep(PRINCIPAL) == {"expired": 0, "released": 0}
        assert bench.space() == space  # the evidence and its space stay
        with pytest.raises(StalePublicationLease):
            bench.ledger.reconcile(lease, attempt)
    else:
        assert bench.apply_direct(lease, "a") == "VERIFIED"
        assert target.read_bytes() == body("a")
        assert len(bench.rows("file_publication_attempts")) == 2


def test_a_lost_observation_is_unverified_and_gives_no_version(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    publication_id = bench.sealed(["a"])
    monkeypatch.setattr(bench.stores["direct"], "_observed_install", lambda *_: None)
    assert bench.apply_direct(bench.claim(), "a") == "PARTIAL"
    row = bench.item(publication_id, "a")
    assert (row["state"], row["reason"]) == ("applied_unverified", "INSTALLED_VERSION_UNVERIFIED")
    (attempt,) = bench.rows("file_publication_attempts")
    assert (attempt["installed"], attempt["observed_version"]) == (True, None)


def test_a_receipt_must_match_the_declaration(bench: Bench) -> None:
    bench.sealed(["a"])
    lease = bench.claim()
    start = bench.ledger.start_attempt(lease, "a")
    assert start.attempt_id is not None
    wrong = ObservedInstall("fv1_" + "1" * 64, 64, "0" * 64, bench.now())
    with pytest.raises(ValueError, match="not the declared"):
        bench.ledger.settle_attempt(
            lease, start.attempt_id, AttemptOutcome.VERIFIED, observed=wrong
        )
    with pytest.raises(ValueError, match="has an observation"):
        bench.ledger.settle_attempt(lease, start.attempt_id, AttemptOutcome.VERIFIED)
    assert bench.item(lease.publication_id, "a")["state"] == "applying"


# ---- replacements, past begin -----------------------------------


def _forged_replace(bench: Bench, workspace: str, area: str) -> tuple[str, Path]:
    """A sealed set holding a replace, written below the service that refuses it.

    What a stale or forged ledger could contain; the target exists and matches.
    """
    target = bench.roots[area] / "f"
    target.write_bytes(b"synthetic original\n")
    version = bench.stores[area].stat("f").version
    real = service.PublicationBinding.require
    service.PublicationBinding.require = lambda *_a, **_k: None  # type: ignore[method-assign]
    kept = FilePublicationLedger._preflight
    FilePublicationLedger._preflight = staticmethod(lambda *_a: None)  # type: ignore[assignment,method-assign]
    try:
        entries = [entry("f", intent="replace", expected_version=version), entry("d/new")]
        publication_id = bench.begin(entries, workspace=workspace)
    finally:
        service.PublicationBinding.require = real  # type: ignore[method-assign]
        FilePublicationLedger._preflight = staticmethod(kept)  # type: ignore[method-assign]
    bench.stage(publication_id, {"f": body("f"), "d.new": body("d/new")})
    bench.ledger.finalize(CREATOR, publication_id, bench.manifest(publication_id))
    return publication_id, target


def _replace_set(bench: Bench, workspace: str, area: str) -> tuple[str, Path]:
    """A sealed set holding a replace of `f` and a create of `d/new`."""
    target = bench.roots[area] / "f"
    target.write_bytes(b"synthetic original\n")
    version = bench.stores[area].stat("f").version
    entries = [entry("f", intent="replace", expected_version=version), entry("d/new")]
    publication_id = bench.begin(entries, workspace=workspace)
    bench.stage(publication_id, {"f": body("f"), "d.new": body("d/new")})
    bench.ledger.finalize(CREATOR, publication_id, bench.manifest(publication_id))
    return publication_id, target


@pytest.mark.parametrize("workspace", ["direct", "work"])
def test_a_replace_installs_through_the_ledger_and_keeps_its_preimage(
    bench: Bench, workspace: str
) -> None:
    """AC-05/06, S04: a restarted worker, a created parent and an applied sibling."""
    area = "direct" if workspace == "direct" else "work"
    publication_id, target = _replace_set(bench, workspace, area)
    original = identity(target)
    lease = bench.claim("worker-1")
    if workspace == "direct":
        bench.apply_directory(lease, "d")
        assert bench.apply_direct(lease, "d.new") == "APPLYING"
    else:
        bench.stores["work"].mkdir("d", parents=False)
        bench.ledger.settle_parent(lease, "d", "created")
        change = bench.request_approval(publication_id, "d.new")
        bench.at += 30
        assert bench.approve(change)["status"] == "applied"
    bench.at += 61
    lease = Bench(bench.engine, bench.base, at=bench.at).claim("worker-2")
    if workspace == "direct":
        bench.apply_direct(lease, "f")
    else:
        change = bench.request_approval(publication_id, "f")
        bench.at += 30
        assert bench.approve(change)["status"] == "applied"
        assert bench.scalar("SELECT count(*) FROM knowledge.file_workspace_versions") == 1
    assert target.read_bytes() == body("f")
    row = bench.item(publication_id, "f")
    assert row["state"] == "verified"
    assert row["installed_version"] == bench.stores[area].stat("f").version
    versions = bench.roots[area] / ".my-pa" / "versions"
    (kept,) = [p for p in versions.iterdir() if not p.name.startswith(".")]
    assert kept.read_bytes() == b"synthetic original\n"
    assert identity(kept)["ino"] == original["ino"]
    (header,) = bench.rows("file_publications", publication_id)
    assert header["state"] == "VERIFIED"


@pytest.mark.parametrize("workspace", ["direct", "work"])
def test_a_writer_in_the_window_makes_the_item_a_conflict_and_loses_nothing(
    bench: Bench, workspace: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S04: displaced and kept, never put back; the ledger credits no version."""
    area = "direct" if workspace == "direct" else "work"
    publication_id, target = _replace_set(bench, workspace, area)
    real_fsync, fired = store_module.os.fsync, []

    def after_link(descriptor: int) -> None:
        real_fsync(descriptor)
        versions = bench.roots[area] / ".my-pa" / "versions"
        if not fired and versions.is_dir() and len(list(versions.iterdir())) >= 2:
            fired.append(True)
            other = bench.roots[area] / "other"
            other.write_bytes(b"a competing writer\n")
            other.rename(target)

    lease = bench.claim("worker-1")
    if workspace == "direct":
        bench.apply_directory(lease, "d")
    else:
        bench.stores["work"].mkdir("d", parents=False)
        bench.ledger.settle_parent(lease, "d", "created")
    monkeypatch.setattr(store_module.os, "fsync", after_link)
    if workspace == "direct":
        bench.apply_direct(lease, "f")
    else:
        change = bench.request_approval(publication_id, "f")
        bench.at += 30
        answer = bench.approve(change)
        assert (answer["status"], answer["reason"]) == ("failed", DISPLACED)
    monkeypatch.undo()
    assert fired and target.read_bytes() == body("f")
    row = bench.item(publication_id, "f")
    assert (row["state"], row["reason"], row["installed_version"]) == ("conflict", DISPLACED, None)
    versions = bench.roots[area] / ".my-pa" / "versions"
    kept = sorted(p.read_bytes() for p in versions.iterdir() if not p.name.startswith("."))
    assert kept == sorted([b"synthetic original\n", b"a competing writer\n"])


@pytest.mark.parametrize("workspace", ["direct", "work"])
def test_a_replace_that_skipped_the_ledger_is_refused_by_the_store_and_the_operator(
    bench: Bench, workspace: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The last two layers on a volume that can only overwrite, the ledger's check removed."""
    area = "direct" if workspace == "direct" else "work"
    publication_id, target = _forged_replace(bench, workspace, area)
    for asked in ("_can_exchange", "_can_move_out"):
        monkeypatch.setattr(store_module.FilesystemFileWorkspaceStore, asked, lambda *_a: False)
    before, token = identity(target), bench.stores[area].stat("f").version
    bench.claim()
    item = bench.item(publication_id, "f")
    if workspace == "direct":
        length, sha256, staged = bench.stores["direct"].upload_digest(item["staged_upload_id"])
        binding = service.PublicationBinding(publication_id, "f", "x", item["replacement_strategy"])
        with recorded(bench.roots[area], "f") as calls, pytest.raises(service.StrategyRefusal):
            bench.stores["direct"].publish_upload(
                item["staged_upload_id"], "f", length=length, sha256=sha256,
                expected_version=token, preimage_version_id="fwver_synthetic0001",
                staged_version=staged, publication=binding,
            )  # fmt: skip
    else:
        change_id = bench.request_approval(publication_id, "f")
        bench.at += 600
        change = bench.pending.get(change_id)
        assert change is not None
        with recorded(bench.roots[area], "f") as calls:
            answer = bench.operator.approve("work", change_id, service_binding(change))
        assert (answer["status"], answer["reason"]) == ("failed", REFUSED)
        assert bench.staged("work") == []  # the refused copy is discarded
    assert not any(e["original_is_source"] or e["original_is_destination"] for e in calls.events)
    assert identity(target) == before and bench.stores[area].stat("f").version == token
    assert bench.scalar("SELECT count(*) FROM knowledge.file_workspace_versions") == 0


def service_binding(change: Any) -> str:
    from my_pa.application.file_workspace import pending_binding

    return pending_binding(change)


def test_creates_apply_in_both_modes_and_history_stays_empty(bench: Bench) -> None:
    """The qualified control: exclusive creates, a real operator, real receipts."""
    direct = bench.sealed(["d/a", "b"])
    lease = bench.claim()
    bench.apply_directory(lease, "d")
    bench.apply_direct(lease, "d.a")
    assert bench.apply_direct(lease, "b") == "VERIFIED"
    work = bench.sealed(["c"], workspace="work", request_key=key(1))
    lease = bench.claim()
    change = bench.request_approval(work, "c")
    bench.at += 30
    assert bench.approve(change)["status"] == "applied"
    for publication_id, area, paths in ((direct, "direct", ["d/a", "b"]), (work, "work", ["c"])):
        assert bench.rows("file_publications", publication_id)[0]["state"] == "VERIFIED"
        for path in paths:
            row = bench.item(publication_id, path.replace("/", "."))
            assert (bench.roots[area] / path).read_bytes() == body(path)
            assert row["installed_version"] == bench.stores[area].stat(path).version
    assert bench.scalar("SELECT count(*) FROM knowledge.file_workspace_versions") == 0


def test_a_create_that_lost_its_name_conflicts_and_keeps_the_other_file(bench: Bench) -> None:
    publication_id = bench.sealed(["a", "b"])
    (bench.roots["direct"] / "a").write_bytes(b"another writer\n")
    before = identity(bench.roots["direct"] / "a")
    lease = bench.claim()
    bench.apply_direct(lease, "a")
    assert bench.apply_direct(lease, "b") == "PARTIAL"
    row = bench.item(publication_id, "a")
    assert (row["state"], row["reason"]) == ("conflict", "exists")
    assert identity(bench.roots["direct"] / "a") == before


def test_an_unsatisfied_parent_ends_what_is_below_it(bench: Bench) -> None:
    publication_id = bench.sealed(["p/q/a", "b"])
    lease = bench.claim()
    with pytest.raises(FilesRefusal):
        bench.ledger.start_attempt(lease, "p.q.a")  # its directory is not there yet
    bench.ledger.settle_parent(lease, "p", "denied")
    parents = {r["path"]: r["outcome"] for r in bench.rows("file_publication_parents")}
    assert parents == {"p": "denied", "p/q": "cancelled"}
    row = bench.item(publication_id, "p.q.a")
    assert (row["state"], row["reason"]) == ("denied", "parent_unsatisfied")
    assert bench.apply_direct(lease, "b") == "PARTIAL"


def test_the_ledger_tells_a_publication_from_a_standalone_record(bench: Bench) -> None:
    publication_id = bench.sealed(["c"], workspace="work")
    bench.claim()
    change = bench.request_approval(publication_id, "c")
    upload = bench.item(publication_id, "c")["staged_upload_id"]
    with bench.unit_of_work() as unit_of_work:
        rows = unit_of_work.file_publications
        assert rows.origin(PRINCIPAL, staged_upload_id=upload) == (publication_id, "c")
        assert rows.origin(PRINCIPAL, pending_change_id=change) == (publication_id, "c")
        assert rows.origin(OTHER_PRINCIPAL, staged_upload_id=upload) is None
        assert rows.origin(PRINCIPAL, staged_upload_id="fwupl_standalone0001") is None
        assert rows.origin(PRINCIPAL, pending_change_id="fwpnd_standalone0001") is None


def test_a_cancel_after_the_claim_ends_a_retry_and_lets_claimed_work_settle(bench: Bench) -> None:
    publication_id = bench.sealed(["a", "b", "c"])
    lease = bench.claim()
    failed = bench.ledger.start_attempt(lease, "a")
    assert failed.attempt_id is not None
    bench.ledger.settle_attempt(lease, failed.attempt_id, AttemptOutcome.RETRYABLE)
    claimed = bench.ledger.start_attempt(lease, "b")
    bench.ledger.cancel(CREATOR, publication_id)
    states = {r["item_id"]: r["state"] for r in bench.rows("file_publication_items")}
    assert states == {"a": "cancelled", "b": "applying", "c": "cancelled"}
    with pytest.raises(StalePublicationLease):
        bench.ledger.start_attempt(lease, "c")
    assert bench.install(lease, "b", claimed) == "PARTIAL"


# ---- space -----------------------------------------------------------------------------------


def _pool(size: int, *, headroom: int = 0) -> PoolBudget:
    return PoolBudget(bytes=size, inodes=10_000, headroom_bytes=headroom, headroom_inodes=0)


def _resizable(bench: Bench, workspace: str = "direct") -> PublicationLease:
    """A sealed one-file set whose item is resized as a small replace would be."""
    bench.sealed(["a"], workspace=workspace)
    return bench.claim()


def test_a_large_old_file_counts_at_its_own_size(migrated_engine: Engine, tmp_path: Path) -> None:
    """R02.6: 64 bytes replacing 1 GiB holds the 1 GiB, or refuses and changes nothing."""
    bench = Bench(migrated_engine, tmp_path, budget=_pool(GIB + 64 * 1024))
    lease = _resizable(bench)
    before = bench.space()["held"]
    bench.ledger.resize(lease, "a", replaced_length=GIB)
    block = bench.stores["direct"].storage_observation().block_size
    assert bench.space()["held"] == (before[0] + GIB + block, before[1] + 1)
    bench.ledger.resize(lease, "a", replaced_length=GIB)  # the same need again
    bench.ledger.resize(lease, "a", replaced_length=10)  # and a smaller one
    held = bench.space()["held"]
    assert held == (before[0] + GIB + block, before[1] + 1)
    with pytest.raises(PublicationRefusal, match="quota"):
        bench.ledger.resize(lease, "a", replaced_length=2 * GIB)
    assert bench.space()["held"] == held


def test_every_area_is_in_one_budget(migrated_engine: Engine, tmp_path: Path) -> None:
    """An approval's stage, request and install count together, and with a direct workspace."""
    block = Bench(migrated_engine, tmp_path).stores["state"].storage_observation().block_size
    bench = Bench(migrated_engine, tmp_path, budget=_pool(5 * block))
    bench.begin([entry("a")], workspace="work")
    assert bench.space()["held"][0] == 5 * block
    assert _refused(bench, [entry("b")], request_key=key(1)) == "quota"


def test_an_observation_cannot_say_which_disk_it_is() -> None:
    """No device and no size: there is nothing to build a second budget from."""
    names = {field.name for field in fields(StorageObservation)}
    assert names == {"block_size", "free_bytes", "free_inodes"}
    assert {field.name for field in fields(Need)} == {"subject", "kind", "bytes", "inodes"}


def test_no_budget_or_no_observation_is_no_room() -> None:
    need = [Need("item:a", ReservationKind.STAGE, 1)]
    budget, seen = PoolBudget(9, 9, 0, 0), StorageObservation(1, 9, None)
    assert fits(need, held=(8, 8), budgets=[budget], observed=[seen])
    assert not fits(need, held=(9, 0), budgets=[budget], observed=[seen])
    assert not fits(need, held=(0, 9), budgets=[budget], observed=[seen])
    assert not fits(need, held=(0, 0), budgets=[], observed=[seen])
    assert not fits(need, held=(0, 0), budgets=[budget], observed=[])
    # An area without an inode limit does not lift another's.
    full = StorageObservation(1, 9, 0)
    assert not fits(need, held=(0, 0), budgets=[budget], observed=[seen, full])


def test_headroom_for_ordinary_traffic_is_never_admitted_away(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    probe = Bench(migrated_engine, tmp_path).stores["direct"].storage_observation()
    block = probe.block_size
    for free, admitted in ((4 * block, True), (4 * block - 1, False)):
        budget = PoolBudget(100 * GIB, 100, headroom_bytes=GIB, headroom_inodes=5)
        bench = Bench(migrated_engine, tmp_path / str(admitted), budget=budget)
        seen = replace(probe, free_bytes=GIB + free, free_inodes=7)
        bench.stores["direct"].storage_observation = lambda seen=seen: seen  # type: ignore[method-assign,misc]
        if admitted:
            lease_free = bench.begin([entry("a")], request_key=key(1))
            bench.ledger.cancel(CREATOR, lease_free)
            bench.ledger.sweep(PRINCIPAL)
            low = replace(seen, free_inodes=6)
            bench.stores["direct"].storage_observation = lambda low=low: low  # type: ignore[method-assign]
        assert _refused(bench, [entry("a")], request_key=key(2)) == "quota"


def test_a_cap_admits_at_it_and_refuses_one_byte_below(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    """AC-03, with two files, a shared parent and an empty file."""
    block = Bench(migrated_engine, tmp_path).stores["direct"].storage_observation().block_size
    entries = [entry("d/a"), entry("d/b", b"")]
    exact = 2 * 2 * block + 2 * block + block
    short = Bench(migrated_engine, tmp_path, budget=_pool(exact - 1))
    assert _refused(short, entries) == "quota"
    assert short.counts() == NOTHING
    Bench(migrated_engine, tmp_path, budget=_pool(exact)).begin(entries)
    assert short.space()["held"] == (exact, 5)


def test_ordinary_writes_go_on_while_publications_are_full(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    """AC-10: the budget binds publications; a standalone create and replace do not ask it."""
    block = Bench(migrated_engine, tmp_path).stores["direct"].storage_observation().block_size
    bench = Bench(migrated_engine, tmp_path, budget=_pool(4 * block))
    publication_id = bench.sealed(["a"])
    assert _refused(bench, [entry("b")], request_key=key(1)) == "quota"
    store, version = bench.stores["direct"], None
    for number in (1, 2):
        upload = f"fwupl_standalone000{number}"
        content = body(upload)
        store.begin_upload(upload)
        store.append_upload(upload, 0, [content], limit=len(content))
        length, sha256, staged = store.upload_digest(upload)
        done = store.publish_upload(
            upload,
            "single",
            length=length,
            sha256=sha256,
            expected_version=version,
            preimage_version_id=None if version is None else "fwver_standalone0001",
            staged_version=staged,
        )
        version = done.entry.version
        assert (bench.roots["direct"] / "single").read_bytes() == content
    assert bench.space()["held"] == (4 * block, 2)
    assert bench.apply_direct(bench.claim(), "a") == "VERIFIED"
    assert bench.rows("file_publications")[0]["publication_id"] == publication_id


def test_decisions_are_limited_per_client_and_for_everyone(
    migrated_engine: Engine, tmp_path: Path
) -> None:
    """A parent is a decision too; a direct workspace has none."""
    limits = PublicationLimits(admitting=True, decisions_per_client=3, decisions_global=4)
    bench = Bench(migrated_engine, tmp_path, limits=limits)
    bench.begin([entry("d/a"), entry("d/b")], workspace="work")
    assert _refused(bench, [entry("c")], workspace="work", request_key=key(1)) == "quota"
    other = PublicationCreator(OTHER_PRINCIPAL, LOCAL)
    bench.ledger.begin(other, request([entry("c")], workspace="work"))
    with pytest.raises(PublicationRefusal, match="quota"):
        bench.ledger.begin(other, request([entry("e")], workspace="work", request_key=key(1)))
    bench.begin([entry("c")], request_key=key(1))


def test_live_batches_are_limited_per_client_and_workspace(bench: Bench) -> None:
    """The mechanism at a small limit; the default is owner-liberal (dependency 21)."""
    bench = Bench(
        bench.engine, bench.base, limits=PublicationLimits(admitting=True, live_per_client=2)
    )
    first = bench.begin([entry("a")], request_key=key(1))
    bench.begin([entry("b")], request_key=key(2))
    assert _refused(bench, [entry("c")], request_key=key(3)) == "quota"
    bench.begin([entry("c")], workspace="work", request_key=key(3))
    bench.ledger.cancel(CREATOR, first)
    bench.begin([entry("c")], request_key=key(3))


def test_space_is_conserved_from_admission_to_the_last_sweep(bench: Bench) -> None:
    """Every reserved byte ends in exactly one place: installed, given back or kept."""
    publication_id = bench.sealed(["d/a", "b", "c"])
    total = bench.space(publication_id)["held"]
    lease = bench.claim()
    bench.apply_directory(lease, "d")
    bench.apply_direct(lease, "d.a")
    (bench.roots["direct"] / "b").write_bytes(b"another writer\n")
    bench.apply_direct(lease, "b")
    unknown = bench.ledger.start_attempt(lease, "c")
    assert unknown.attempt_id is not None
    bench.ledger.settle_attempt(lease, unknown.attempt_id, AttemptOutcome.INDETERMINATE)
    block = bench.stores["direct"].storage_observation().block_size
    for _ in range(3):
        bench.ledger.sweep(PRINCIPAL)
        space = bench.space(publication_id)
        assert tuple(map(sum, zip(*space.values(), strict=True))) == total
        assert space == {
            "transferred": (block + 2 * block, 2),  # the directory and `d/a`
            "released": (2 * block + 4 * block, 3),  # `d/a`'s stage, and `b`
            "retained": (4 * block, 2),  # `c`
        }
    assert bench.staged() == [bench.item(publication_id, "c")["staged_upload_id"] + ".publication"]


def test_a_rollback_holds_nothing_and_the_retry_is_admitted(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    from my_pa.infrastructure.persistence.file_publications import SqlFilePublicationRepository

    real = SqlFilePublicationRepository.insert

    def failing(self: Any, *arguments: Any, **more: Any) -> None:
        real(self, *arguments, **more)
        raise RuntimeError("after every row was written")

    monkeypatch.setattr(SqlFilePublicationRepository, "insert", failing)
    for _ in range(3):
        with pytest.raises(RuntimeError):
            bench.begin([entry("a")])
        assert bench.counts() == NOTHING
    monkeypatch.undo()
    bench.begin([entry("a")])


def test_a_sweep_that_cannot_remove_the_bytes_keeps_their_space(
    bench: Bench, monkeypatch: pytest.MonkeyPatch
) -> None:
    publication_id = bench.sealed(["a"])
    bench.ledger.cancel(CREATOR, publication_id)
    held = bench.space()

    def failing(_name: str) -> bool:
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    monkeypatch.setattr(bench.stores["direct"], "discard_upload", failing)
    with pytest.raises(OSError, match="error"):
        bench.ledger.sweep(PRINCIPAL)
    assert bench.space() == held
    monkeypatch.undo()
    assert bench.ledger.sweep(PRINCIPAL)["released"] == held["held"][1]


def test_an_idle_publication_is_expired_by_the_sweep_and_frees_its_slot(bench: Bench) -> None:
    publication_id = bench.begin([entry("a")], request_key=key(1))
    bench.stage(publication_id, {"a": body("a")})
    bench.at += 24 * 3600 + 1
    assert bench.ledger.sweep(PRINCIPAL) == {"expired": 1, "released": 2}
    (header,) = bench.rows("file_publications")
    assert (header["state"], header["fence"]) == ("EXPIRED", "expired")
    assert bench.staged() == []


def test_a_begin_does_not_wait_on_a_locked_publication(bench: Bench) -> None:
    """Row locks and the admission lock are taken in one order: no deadlock, no wait."""
    bench.sealed(["a"])
    lease = bench.claim()
    done = threading.Event()
    with bench.unit_of_work() as unit_of_work:
        unit_of_work.file_publications.get(PRINCIPAL, lease.publication_id, for_update=True)
        worker = threading.Thread(
            target=lambda: (bench.begin([entry("b")], request_key=key(1)), done.set())
        )
        worker.start()
        assert done.wait(10)
    worker.join()


# ---- the schema's own refusals --------------------------------------------------------------


@pytest.fixture
def settled(bench: Bench) -> Iterator[Bench]:
    bench.sealed(["d/a"])
    lease = bench.claim()
    bench.apply_directory(lease, "d")
    bench.apply_direct(lease, "d.a")
    yield bench


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE knowledge.file_publications SET state = 'OPEN', settled_at = NULL",
        "UPDATE knowledge.file_publications SET revision = revision + 1",
        "UPDATE knowledge.file_publication_items SET sha256 = repeat('0', 64)",
        "UPDATE knowledge.file_publication_items SET reason = 'x'",
        "UPDATE knowledge.file_publication_parents SET outcome = 'reused'",
        "UPDATE knowledge.file_publication_issuances SET issued_generation = 3",
        "UPDATE knowledge.file_publication_attempts SET outcome = 'refused'",
        "UPDATE knowledge.file_publication_outbox SET topic = 'sealed' WHERE topic = 'settled'",
        "UPDATE knowledge.file_publication_reservations SET state = 'held', closed_at = NULL "
        "WHERE closed_at IS NOT NULL",
        "DELETE FROM knowledge.file_publication_outbox",
        "DELETE FROM knowledge.file_publication_issuances",
        "TRUNCATE knowledge.file_publications CASCADE",
    ],
)
def test_the_schema_refuses_to_rewrite_what_happened(settled: Bench, statement: str) -> None:
    with pytest.raises(DBAPIError) as caught, settled.engine.begin() as connection:
        connection.execute(text(statement))
    assert getattr(caught.value.orig, "sqlstate", None) == "23001"


def test_an_open_row_keeps_its_intent_and_counts_forward(bench: Bench) -> None:
    publication_id = bench.begin([entry("a")])
    bench.ledger.stage(
        CREATOR,
        publication_id,
        bench.manifest(publication_id),
        [{"item_id": "a", "issuance_id": "i", "expected_generation": 0, "request_ticket": True}],
    )
    for statement, code in (
        ("UPDATE knowledge.file_publications SET request_key = 'x'", "23001"),
        ("UPDATE knowledge.file_publications SET revision = 0", "23001"),
        ("UPDATE knowledge.file_publication_items SET replacement_strategy = 'x'", "23001"),
        ("UPDATE knowledge.file_publication_items SET generation = 0", "23001"),
        ("UPDATE knowledge.file_publication_reservations SET pool_id = 'other'", "23001"),
        ("UPDATE knowledge.file_publication_items SET state = 'verified'", "23514"),
        ("UPDATE knowledge.file_publications SET state = 'VERIFIED'", "23514"),
    ):
        with pytest.raises(DBAPIError) as caught, bench.engine.begin() as connection:
            connection.execute(text(statement))
        assert getattr(caught.value.orig, "sqlstate", None) == code, statement


def test_no_row_holds_a_token_a_body_or_a_host_path(settled: Bench) -> None:
    secret = body("d/a").decode()
    for name in settled.counts():
        for row in settled.rows(f"file_{name}"):
            text_ = json.dumps(row, default=str)
            assert secret not in text_ and str(settled.base) not in text_, name
            assert not [column for column in row if "token" in column or column == "text"]


def test_the_budget_control_is_roomy() -> None:
    assert ROOMY.bytes > GIB  # the other tests are not limited by accident


def test_lease_expiry_is_the_configured_length(bench: Bench) -> None:
    bench.sealed(["a"])
    lease = bench.claim()
    assert lease.expires_at - bench.now() == timedelta(seconds=60)
    bench.at += 30
    assert bench.ledger.renew(lease).expires_at - bench.now() == timedelta(seconds=60)
