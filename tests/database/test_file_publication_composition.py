"""BWFP WP6: bulk publication as the settings compose it, with the operator's own commands."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from apps import worker as worker_app
from sqlalchemy import update

from my_pa.application.commands import (
    BeginFilePublication,
    Command,
    FinalizeFilePublication,
    GetFilePublicationStatus,
    MonitorFilePublications,
    StageFilePublication,
)
from my_pa.application.service import ApplicationService
from my_pa.bootstrap import gateway
from my_pa.bootstrap.file_publications import compose_file_publications, file_publication_pass
from my_pa.bootstrap.settings import load_settings
from my_pa.contracts.v1.envelope import RequestMetadata
from my_pa.domain.capture.submission import CaptureTransport
from my_pa.domain.common.identifiers import IdKind
from my_pa.domain.identity.operation import Capability, permitted_purposes
from my_pa.domain.identity.purpose import Purpose
from my_pa.domain.source.registry import issue_identifier
from my_pa.infrastructure.persistence.remote_identity import (
    RemoteIdentityRepository,
    remote_security_controls,
)
from tests.database.file_publication_harness import body, entry
from tests.database.test_files_work_approval import LIMITS, _Deployment

pytestmark = pytest.mark.database

type Pass = Callable[[str], int]


class _Bulk(_Deployment):
    """The deployment of the files suite with bulk publication switched on."""

    def __init__(self, url: str, base: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("MY_PA_FILES_PUBLICATION_ENABLED", "true")
        monkeypatch.setenv("MY_PA_FILES_PUBLICATION_ADMITTING", "true")
        super().__init__(url, base, monkeypatch)
        self.principal = gateway.local_principal()
        spaces = gateway.files_workspaces(self.settings, self.engine)
        composed = compose_file_publications(self.settings, spaces, audit_engine=self.engine)
        assert composed is not None
        self.composed = composed
        self.work_pass: Pass = file_publication_pass(self.settings, composed, spaces, name="wrk")
        self.service = ApplicationService(
            unit_of_work=composed.unit_of_work,
            limits=LIMITS,
            file_publications=composed.operations,
        )

    def ok(self, command: Command) -> dict[str, Any]:
        (purpose,) = permitted_purposes(command.capability)
        envelope = self.service.invoke(
            RequestMetadata(
                request_id=issue_identifier(IdKind.CORRELATION),
                capability=command.capability,
                purpose=purpose,
                principal_id=self.principal.principal_id,
                requested_at=datetime.now(UTC),
            ),
            command,
            principal=self.principal,
            transport=CaptureTransport.LOCAL,
        )
        assert envelope.error is None, envelope.error
        return dict(envelope.to_canonical_dict()["result"])

    def sealed(self, workspace: str, paths: list[str]) -> str:
        now = int(datetime.now(UTC).timestamp())
        entries = [entry(path) for path in paths]
        begun = self.ok(
            BeginFilePublication(
                workspace_id=workspace,
                destination_root="",
                schema_version=1,
                request_key=f"fpk1_{now}_{len(paths):032x}",
                entries=tuple(entries),
            )
        )
        name = str(begun["publication_id"])
        self.ok(
            StageFilePublication(
                publication_id=name,
                manifest_sha256=str(begun["manifest_sha256"]),
                items=tuple(
                    {
                        "item_id": each["item_id"],
                        "issuance_id": f"synthetic-{number:08d}",
                        "expected_generation": 0,
                        "text": body(path).decode(),
                    }
                    for number, (each, path) in enumerate(zip(entries, paths, strict=True))
                ),
            )
        )
        self.ok(
            FinalizeFilePublication(
                publication_id=name, manifest_sha256=str(begun["manifest_sha256"])
            )
        )
        return name

    def state_of(self, name: str) -> str:
        return str(self.ok(GetFilePublicationStatus(publication_id=name))["state"])


@pytest.fixture
def bulk(
    cloned_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[_Bulk]:
    built = _Bulk(cloned_database_url, tmp_path, monkeypatch)
    try:
        yield built
    finally:
        built.composed.engine.dispose()
        built.engine.dispose()


def test_the_plane_installs_into_a_direct_workspace(bulk: _Bulk) -> None:
    name = bulk.sealed("mcp", ["a", "d/b"])
    assert not (bulk.mcp / "a").exists()
    assert bulk.work_pass(bulk.principal.principal_id) == 1
    assert bulk.state_of(name) == "VERIFIED"
    assert (bulk.mcp / "a").read_bytes() == body("a")
    assert (bulk.mcp / "d/b").read_bytes() == body("d/b")
    assert bulk.work_pass(bulk.principal.principal_id) == 0


def test_an_approval_workspace_is_decided_with_the_operators_commands(bulk: _Bulk) -> None:
    name = bulk.sealed("work", ["a"])
    assert bulk.work_pass(bulk.principal.principal_id) == 1
    assert list(bulk.work.iterdir()) == []
    code, listed = bulk.cli("files-pending", "--workspace", "work")
    (item,) = listed["pending"]
    assert code == 0 and item["arguments"]["publication"]["publication_id"] == name
    named = ("--workspace", "work", "--pending-change-id", item["pending_change_id"])
    bound = (*named, "--binding", item["binding"])
    assert bulk.cli("files-close-unknown", *bound) == (2, {"refused": "not_unknown"})
    assert bulk.cli("files-reconcile", "--workspace", "work") == (0, listed)
    code, applied = bulk.cli("files-approve", *bound)
    assert (code, applied["status"]) == (0, "applied")
    assert (bulk.work / "a").read_bytes() == body("a")
    assert bulk.state_of(name) == "VERIFIED"
    assert bulk.cli("files-reconcile", "--workspace", "work") == (0, {"pending": []})
    assert bulk.cli("files-reconcile", "--workspace", "mcp")[1] == {
        "refused": "not_an_approval_workspace"
    }


def test_with_the_switch_off_nothing_is_composed(
    bulk: _Bulk, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """What was asked for before stays listed, and only the ledger could decide it."""
    bulk.sealed("work", ["a"])
    bulk.work_pass(bulk.principal.principal_id)
    monkeypatch.setenv("MY_PA_FILES_PUBLICATION_ADMITTING", "false")
    monkeypatch.setenv("MY_PA_FILES_PUBLICATION_ENABLED", "false")
    settings = load_settings()
    spaces = gateway.files_workspaces(settings, bulk.engine)
    assert compose_file_publications(settings, spaces, audit_engine=bulk.engine) is None
    assert worker_app.main(["run", "--plane", "publications"]) == 2
    assert capsys.readouterr().out == "plane publications disabled\n"
    (item,) = bulk.cli("files-pending", "--workspace", "work")[1]["pending"]
    named = ("--workspace", "work", "--pending-change-id", item["pending_change_id"])
    refused = (2, {"refused": "publications_unavailable"})
    assert bulk.cli("files-approve", *named, "--binding", item["binding"]) == refused
    assert bulk.cli("files-deny", *named) == refused
    assert bulk.cli("files-reconcile", "--workspace", "work") == refused


RESOURCE = "https://files.example/mcp"
SCOPE = "my-pa.read"


def _registered(bulk: _Bulk, client: str, *names: Capability) -> None:
    now = datetime.now(UTC)
    with bulk.engine.begin() as connection:
        repository = RemoteIdentityRepository(connection)
        row = repository.register_client(
            oauth_client_id=client,
            client_name=f"synthetic {client}",
            redirect_uris='["https://client.invalid/callback"]',
            registered_scopes=SCOPE,
            now=now,
        )
        for name in names:
            repository.grant(
                remote_client_id=row,
                external_scope=SCOPE,
                capability=name,
                now=now,
                is_write=False,
                resource=RESOURCE,
                purpose=next(iter(permitted_purposes(name))),
            )
        connection.execute(
            update(remote_security_controls).values(remote_enabled=True, updated_at=now)
        )


def test_the_settings_let_one_registered_client_watch_another(
    bulk: _Bulk, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BWFP WP7: assignment, registration, grants and revocation, as deployed."""
    for name, value in {
        "MY_PA_FILES_PUBLICATION_OBSERVERS": "mcp=;creator=client-one;observers=client-two",
        "MY_PA_OAUTH_AUDIENCE": RESOURCE,
        "MY_PA_OAUTH_SCOPES": SCOPE,
    }.items():
        monkeypatch.setenv(name, value)
    settings = load_settings()
    spaces = gateway.files_workspaces(settings, bulk.engine)
    composed = compose_file_publications(settings, spaces, audit_engine=bulk.engine)
    assert composed is not None
    service = ApplicationService(
        unit_of_work=composed.unit_of_work, limits=LIMITS, file_publications=composed.operations
    )
    writes = {Capability.FILES_PUBLICATION_BEGIN: Purpose.FILE_PUBLICATION_AUTHORING}

    def ask(client: str, command: Command) -> dict[str, Any]:
        with composed.engine.begin() as connection:
            known = RemoteIdentityRepository(connection).authenticate(
                oauth_client_id=client,
                token_scopes=frozenset({SCOPE}),
                resource=RESOURCE,
                now=datetime.now(UTC),
            )
        if known is None:
            return {"error": "unauthenticated"}
        grants = set(known.capability_purposes)
        if client == "client-one":
            grants |= set(writes.items())
        envelope = service.invoke(
            RequestMetadata(
                request_id=issue_identifier(IdKind.CORRELATION),
                capability=command.capability,
                purpose=next(iter(permitted_purposes(command.capability))),
                principal_id=bulk.principal.principal_id,
                requested_at=datetime.now(UTC),
            ),
            command,
            principal=bulk.principal,
            transport=CaptureTransport.REMOTE_CLIENT,
            authenticated_client_id=client,
            capability_grants=frozenset(grants),
        )
        said = envelope.to_canonical_dict()
        return dict(said["result"] or {"error": said["error"]["code"]})

    def begin(number: int) -> BeginFilePublication:
        now = int(datetime.now(UTC).timestamp())
        return BeginFilePublication(
            workspace_id="mcp",
            destination_root="",
            schema_version=1,
            request_key=f"fpk1_{now}_{number:032x}",
            entries=(entry("a"),),
            monitoring_required=True,
        )

    try:
        _registered(bulk, "client-one")
        assert ask("client-one", begin(1)) == {"error": "unsupported"}
        _registered(bulk, "client-two", Capability.FILES_PUBLICATION_MONITOR, Capability.FILES_STAT)
        begun = ask("client-one", begin(2))
        assert begun["status_scope"] == "creator_and_observers"
        (listed,) = ask("client-two", MonitorFilePublications())["publications"]
        assert listed["publication_id"] == begun["publication_id"]
        look = MonitorFilePublications(publication_id=listed["publication_id"])
        assert ask("client-two", look)["state"] == "OPEN"
        with bulk.engine.begin() as connection:
            RemoteIdentityRepository(connection).revoke_client(
                oauth_client_id="client-two", now=datetime.now(UTC)
            )
        assert ask("client-two", look) == {"error": "unauthenticated"}
        assert ask("client-one", begin(3)) == {"error": "unsupported"}
    finally:
        composed.engine.dispose()
