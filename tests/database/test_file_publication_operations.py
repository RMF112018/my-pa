"""BWFP WP6: the five operations as a remote client calls them, through the service.

Every answer is checked against the contract's own schema. The database, the
stores, the ledger and the worker are the real ones.
"""

# ruff: noqa: ANN401 - payloads and answers are of any shape
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from sqlalchemy import Engine

from my_pa.adapters.normalization import _BUILDERS
from my_pa.application.citations import CitationEnforcement
from my_pa.application.file_publication import FilePublicationLedger
from my_pa.application.file_publication_observers import PublicationObservers
from my_pa.application.file_publication_operations import (
    FILE_PUBLICATION_CAPABILITIES,
    FilePublicationOperations,
)
from my_pa.application.file_publication_staging import FilePublicationStaging, PublicationTickets
from my_pa.application.file_publication_status import FilePublicationStatus
from my_pa.application.file_publication_worker import FilePublicationWorker
from my_pa.application.file_workspace import ComposedFileWorkspace
from my_pa.application.service import ApplicationService
from my_pa.contracts.v1.envelope import RequestMetadata
from my_pa.domain.capture.submission import CaptureTransport
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.files.publication_ledger import PublicationLimits
from my_pa.domain.files.workspaces import WriteMode
from my_pa.domain.identity.operation import Capability, permitted_purposes
from my_pa.domain.identity.principal import Principal, PrincipalKind
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.source.registry import issue_identifier
from tests.conftest import DEFAULT_LIMITS
from tests.database.file_publication_harness import (
    PRINCIPAL,
    ROOMY,
    Bench,
    body,
    entry,
    key,
)
from tests.database.test_file_publication_worker import Standing

pytestmark = [pytest.mark.database, pytest.mark.usefixtures("migrated_engine")]

SCHEMAS = json.loads(
    (Path(__file__).parents[1] / "contract/files_publication/schemas.json").read_text()
)
SINGLE_FILE = frozenset(
    {
        Capability.FILES_WRITE_TEXT,
        Capability.FILES_UPLOAD_BEGIN,
        Capability.FILES_UPLOAD_FINALIZE,
        Capability.FILES_MKDIR,
    }
)
ALL = FILE_PUBLICATION_CAPABILITIES | SINGLE_FILE
BARE = "see cmsg_" + "0a1b2c3d" * 4 + " for it"


class Remote:
    """One bench's service, as authenticated OAuth clients call it."""

    def __init__(
        self,
        bench: Bench,
        *,
        limits: PublicationLimits | None = None,
        enforcement: CitationEnforcement = CitationEnforcement.OFF,
        spaces: tuple[ComposedFileWorkspace, ...] | None = None,
        observers: PublicationObservers | None = None,
    ) -> None:
        self.bench = bench
        limits = limits or PublicationLimits(admitting=True)
        spaces = spaces or bench.spaces
        self.ledger = FilePublicationLedger(
            workspaces=spaces,
            unit_of_work=bench.unit_of_work,
            budgets=(ROOMY,),
            limits=limits,
            clock=bench.now,
            tickets=PublicationTickets("https://files.example"),
        )
        self.service = ApplicationService(
            unit_of_work=bench.unit_of_work,
            limits=DEFAULT_LIMITS,
            citation_enforcement=enforcement,
            file_publications=FilePublicationOperations(
                ledger=self.ledger,
                staging=FilePublicationStaging(self.ledger, limits=limits),
                status=FilePublicationStatus(
                    unit_of_work=bench.unit_of_work, limits=limits, clock=bench.now
                ),
                workspaces=spaces,
                limits=limits,
                observers=observers,
            ),
        )

    def call(
        self,
        name: str,
        payload: dict[str, Any],
        *,
        client: str = "client-one",
        granted: frozenset[Capability] = ALL,
    ) -> dict[str, Any]:
        capability = Capability(f"files.publication.{name}")
        (purpose,) = permitted_purposes(capability)
        envelope = self.service.invoke(
            RequestMetadata(
                request_id=issue_identifier(IdKind.CORRELATION),
                capability=capability,
                purpose=purpose,
                principal_id=PRINCIPAL,
                requested_at=datetime.now(UTC),
            ),
            _BUILDERS[capability](payload),
            principal=Principal(
                principal_id=PRINCIPAL, kind=PrincipalKind.OPERATOR, authenticated=True
            ),
            transport=CaptureTransport.REMOTE_CLIENT,
            authenticated_client_id=client,
            capability_grants=frozenset(
                (each, next(iter(permitted_purposes(each)))) for each in granted
            ),
        )
        answer = envelope.to_canonical_dict()
        if answer.get("error") is not None:
            return {"error": answer["error"]}
        result = dict(answer["result"])
        Draft202012Validator({**SCHEMAS, "$ref": f"#/$defs/{name}.response"}).validate(result)
        return result

    def refused(self, name: str, payload: dict[str, Any], **more: Any) -> tuple[str, list[str]]:
        error = self.call(name, payload, **more)["error"]
        return error["code"], list(error["safe_details"])

    def begin(self, entries: list[dict[str, Any]], **more: Any) -> dict[str, Any]:
        root = more.pop("root", "pub")
        workspace = more.pop("workspace", "direct")
        number = more.pop("number", 0)
        asked = {"monitoring_required": True} if more.pop("monitored", False) else {}
        return self.call(
            "begin",
            {
                "workspace_id": workspace,
                "destination_root": root,
                "schema_version": 1,
                "request_key": key(number),
                "entries": entries,
                **asked,
            },
            **more,
        )


def _texts(contents: dict[str, bytes]) -> list[dict[str, Any]]:
    return [
        {
            "item_id": item,
            "issuance_id": f"synthetic-{number:08d}",
            "expected_generation": 0,
            "text": content.decode(),
        }
        for number, (item, content) in enumerate(contents.items())
    ]


@pytest.fixture
def bench(migrated_engine: Engine, tmp_path: Path) -> Bench:
    made = Bench(migrated_engine, tmp_path)
    (made.roots["direct"] / "pub").mkdir()  # the destination root has to be there
    return made


def _named(begun: dict[str, Any]) -> dict[str, Any]:
    return {name: begun[name] for name in ("publication_id", "manifest_sha256")}


def test_a_batch_is_published_and_reported(bench: Bench) -> None:
    """AC-01/02: declared, staged, sealed, applied and receipted, all by contract."""
    remote = Remote(bench)
    entries = [entry("a"), entry("d/b")]
    begun = remote.begin(entries)
    assert (begun["state"], begun["replayed"], begun["files"]) == ("OPEN", False, 2)
    assert begun["parents"] == 1  # `d`; the destination root is not one of them
    again = remote.begin(entries)
    assert again == {**begun, "replayed": True}
    named = _named(begun)
    staged = remote.call("stage", {**named, "items": _texts({"a": body("a"), "d.b": body("d/b")})})
    assert [each["disposition"] for each in staged["results"]] == ["STAGED", "STAGED"]
    sealed = remote.call("finalize", named)
    assert (sealed["state"], sealed["joined"]) == ("SEALED", False)
    assert remote.call("finalize", named)["joined"] is True
    worker = FilePublicationWorker(
        name="worker-1",
        ledger=remote.ledger,
        workspaces=bench.spaces,
        standing=Standing(
            capability_purposes=frozenset(
                (each, Purpose.FILE_WORKSPACE_AUTHORING) for each in SINGLE_FILE
            )
        ),
        remote_writes_enabled=True,
        clock=bench.now,
    )
    assert worker.run_once(PRINCIPAL) == begun["publication_id"]
    only = {"publication_id": begun["publication_id"]}
    page = remote.call("status", {**only, "page_size": 2})
    rest = remote.call("status", {**only, "page_size": 2, "cursor": page["next_cursor"]})
    assert (page["state"], len(page["rows"]), len(rest["rows"])) == ("VERIFIED", 2, 1)
    assert (bench.roots["direct"] / "pub/d/b").read_bytes() == body("d/b")
    done = remote.call("cancel", only)
    assert (done["disposition"], done["changed"]) == ("VERIFIED", False)


def test_only_its_own_client_can_see_or_touch_a_publication(bench: Bench) -> None:
    """AC-12: another client's, an unknown one and a hidden workspace's look the same."""
    remote = Remote(bench)
    named = _named(remote.begin([entry("a")]))
    unknown = {**named, "publication_id": "fwpub_" + "0" * 32}
    calls = {
        "stage": {"items": _texts({"a": body("a")})},
        "finalize": {},
        "status": None,
        "cancel": None,
    }
    for name, more in calls.items():
        for target, client in ((named, "client-two"), (unknown, "client-one")):
            payload = (
                {"publication_id": target["publication_id"]} if more is None else {**target, **more}
            )
            assert remote.refused(name, payload, client=client) == (
                "not_found",
                ["not_found", "publication_id"],
            )
    assert remote.call("status", {"publication_id": named["publication_id"]})["state"] == "OPEN"


def test_a_workspace_the_client_no_longer_sees_hides_its_publications(bench: Bench) -> None:
    publication = _named(Remote(bench).begin([entry("a")]))["publication_id"]
    direct = bench.spaces[0]
    hidden = ComposedFileWorkspace(
        workspace_id="direct", store=direct.store, allowed_clients=frozenset({"client-two"})
    )
    remote = Remote(bench, spaces=(hidden,))
    only = {"publication_id": publication}
    for name in ("status", "cancel"):
        assert remote.refused(name, only) == ("not_found", ["not_found", "publication_id"])
    assert remote.begin([entry("b")], number=1)["error"]["safe_details"] == [
        "not_found",
        "workspace_id",
    ]


@pytest.mark.parametrize("name", sorted(each.value for each in FILE_PUBLICATION_CAPABILITIES))
def test_each_operation_needs_its_own_grant(bench: Bench, name: str) -> None:
    remote = Remote(bench)
    named = _named(remote.begin([entry("a")]))
    capability = Capability(name)
    short = name.removeprefix("files.publication.")
    payloads: dict[str, dict[str, Any]] = {
        "stage": {**named, "items": _texts({"a": body("a")})},
        "finalize": named,
        "status": {"publication_id": named["publication_id"]},
        "cancel": {"publication_id": named["publication_id"]},
        "monitor": {},
    }
    without = ALL - {capability}
    if short == "begin":
        assert remote.begin([entry("b")], number=1, granted=without)["error"]["code"] in {
            "denied",
            "unsupported",
        }
    else:
        assert remote.refused(short, payloads[short], granted=without)[0] in {
            "denied",
            "unsupported",
        }


def test_a_publication_gives_no_authority_the_client_does_not_have(bench: Bench) -> None:
    """R02 clause 8: each thing it does needs the grant of the single-file write."""
    remote = Remote(bench)
    named = _named(remote.begin([entry("d/a")]))
    text = {**named, "items": _texts({"d.a": body("d/a")})}
    ticket = {
        **named,
        "items": [
            {
                "item_id": "d.a",
                "issuance_id": "synthetic-ticket-0001",
                "expected_generation": 0,
                "request_ticket": True,
            }
        ],
    }
    for name, payload, missing in (
        ("stage", text, Capability.FILES_WRITE_TEXT),
        ("stage", ticket, Capability.FILES_UPLOAD_BEGIN),
        ("stage", ticket, Capability.FILES_UPLOAD_FINALIZE),
    ):
        assert remote.refused(name, payload, granted=ALL - {missing}) == ("denied", [])
    assert remote.call("stage", text)["results"][0]["disposition"] == "STAGED"
    for missing in (Capability.FILES_UPLOAD_FINALIZE, Capability.FILES_MKDIR):
        assert remote.refused("finalize", named, granted=ALL - {missing}) == ("denied", [])
    (bench.roots["direct"] / "pub/d").mkdir()  # so nothing has to be made
    sealed = remote.call("finalize", named, granted=ALL - {Capability.FILES_MKDIR})
    assert sealed["state"] == "SEALED"


def test_a_refused_entry_is_named_by_its_position(bench: Bench) -> None:
    remote = Remote(bench)
    twice = remote.begin([entry("a"), entry("b", item="a")])["error"]
    assert (twice["code"], twice["safe_details"], twice["entry_index"]) == (
        "invalid_request",
        ["duplicate_item_id", "item_id"],
        1,
    )
    (bench.roots["direct"] / "taken").write_bytes(b"there")
    held = remote.begin([entry("a"), entry("taken")], root="")["error"]
    assert (held["code"], held["safe_details"][0], held["entry_index"]) == ("conflict", "exists", 1)
    whole = remote.refused("status", {"publication_id": "fwpub_" + "0" * 32})
    assert whole == ("not_found", ["not_found", "publication_id"])


def test_nothing_new_begins_while_admissions_are_off_and_the_rest_goes_on(bench: Bench) -> None:
    entries = [entry("a")]
    named = _named(Remote(bench).begin(entries))
    remote = Remote(bench, limits=PublicationLimits())
    error = remote.begin([entry("b")], number=1)["error"]
    assert (error["code"], error["safe_details"]) == ("unavailable", ["admissions_paused"])
    assert remote.begin(entries)["replayed"] is True
    remote.call("stage", {**named, "items": _texts({"a": body("a")})})
    assert remote.call("finalize", named)["state"] == "SEALED"


def test_a_read_only_workspace_takes_no_write_but_still_answers(bench: Bench) -> None:
    named = _named(Remote(bench).begin([entry("a")]))
    frozen = ComposedFileWorkspace(
        workspace_id="direct", store=bench.spaces[0].store, write_mode=WriteMode.READ_ONLY
    )
    remote = Remote(bench, spaces=(frozen,))
    refusal = ("unsupported", ["workspace_read_only", "workspace_id"])
    assert remote.refused("stage", {**named, "items": _texts({"a": body("a")})}) == refusal
    assert remote.refused("finalize", named) == refusal
    only = {"publication_id": named["publication_id"]}
    assert remote.call("status", only)["state"] == "OPEN"
    assert remote.call("cancel", only)["state"] == "CANCELLED"


# ---- WP-CITE ------------------------------------------------------------------------------


def test_a_bare_record_id_in_prose_is_refused_before_anything_is_staged(bench: Bench) -> None:
    remote = Remote(bench, enforcement=CitationEnforcement.REFUSE)
    named = _named(remote.begin([entry("n.md", BARE.encode()), entry("n.json", BARE.encode())]))
    refused = remote.call("stage", {**named, "items": _texts({"n.md": BARE.encode()})})["error"]
    assert refused["safe_details"] == ["bare_record_id"]
    assert {row["state"] for row in _rows(remote, named)} == {"declared"}
    # Not prose: a machine file may hold ids, as `files.write_text` lets it.
    data = remote.call("stage", {**named, "items": _texts({"n.json": BARE.encode()})})
    assert data["results"][0]["disposition"] == "STAGED"


def test_prose_sent_by_ticket_is_checked_at_the_seal(bench: Bench) -> None:
    """The bytes no operation carried: nothing is sealed, and nothing staged is lost."""
    named = _named(Remote(bench).begin([entry("n.md", BARE.encode()), entry("ok.md")]))
    unchecked = Remote(bench)
    unchecked.call(
        "stage", {**named, "items": _texts({"n.md": BARE.encode(), "ok.md": body("ok.md")})}
    )
    refusing = Remote(bench, enforcement=CitationEnforcement.REFUSE)
    assert refusing.refused("finalize", named) == ("invalid_request", ["bare_record_id"])
    assert {row["state"] for row in _rows(refusing, named)} == {"staged"}
    warned = Remote(bench, enforcement=CitationEnforcement.WARN).call("finalize", named)
    assert warned["state"] == "SEALED"
    (warning,) = warned["citation_warnings"]
    assert warning["item_id"] == "n.md"


def _rows(remote: Remote, named: dict[str, Any]) -> list[dict[str, Any]]:
    page = remote.call("status", {"publication_id": named["publication_id"]})
    return [row for row in page["rows"] if row["row"] == "item"]
