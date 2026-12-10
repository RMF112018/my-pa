"""WP-RMNT-1: `notebooks.transcription.pages` answers one MCP image block per page.

Over the stdio tool directly and through the compact `my_pa.read` facade on the
remote transport. The text block carries each page's metadata with
`content_base64: null` and `inline_image` (the image block's position); the
base64 never rides in the text. A fake in-memory read store; synthetic PNGs.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, Final

import pytest
from mcp.client.session import ClientSession
from tests.conftest import Scene, build_service
from tests.contract.test_chatllm_mcp_gateway import _session
from tests.contract.test_transport_parity import document
from tests.transports import mcp_transport

from my_pa.adapters.mcp.chatllm_gateway import READ_TOOL
from my_pa.adapters.mcp.remote import RemoteAccessContext, create_remote_mcp_app
from my_pa.adapters.mcp.server import _INCONSISTENT_RASTER, _notebook_pages_from_result
from my_pa.application.service import ApplicationService
from my_pa.domain.identity.operation import Capability
from my_pa.domain.meeting.notebook_reads import (
    PAGES_SCHEMA,
    NotebookReadPage,
    NotebookReadRecord,
    NotebookReadStatus,
)
from my_pa.infrastructure.meeting_notebooks.pages import grayscale_png

READ_ID: Final = "nbrd_Synthetic0001"
AT: Final = datetime(2026, 12, 8, 15, 0, tzinfo=UTC)
PAGES: Final = (2, 4, 5)


def _png(shade: int) -> bytes:
    return grayscale_png(bytes([shade]) * 64, 8, 8)


class _Store:
    def __init__(self) -> None:
        self.record = NotebookReadRecord(
            read_id=READ_ID,
            meeting_id="mtg_Synthetic0001",
            remote_path="/TBR/TBR Standup/20261207-0900-Synthetic",
            notebook_name="20261207-0900-Synthetic",
            version=1,
            status=NotebookReadStatus.PENDING,
            reason_code=None,
            ink_set_sha256="a" * 64,
            ink_pages=PAGES,
            page_count=6,
            document_id="doc-1",
            remote_modified_client="2026-12-07T10:00:00Z",
            annotations_sha256="b" * 64,
            nas_folder=None,
            exported_transcription_id=None,
            created_at=AT,
            updated_at=AT,
            meeting_title="Synthetic standup",
            meeting_start_at=AT,
        )
        self.pngs = {page: _png(page * 20) for page in PAGES}

    def read(self, principal_id: str, read_id: str) -> NotebookReadRecord | None:
        return self.record if read_id == READ_ID else None

    def page_sizes(self, principal_id: str, read_id: str) -> dict[int, int]:
        return {page: len(png) for page, png in self.pngs.items()}

    def pages(
        self, principal_id: str, read_id: str, pages: Sequence[int]
    ) -> tuple[NotebookReadPage, ...]:
        return tuple(
            NotebookReadPage(
                number=page,
                png=self.pngs[page],
                png_sha256=hashlib.sha256(self.pngs[page]).hexdigest(),
                width=8,
                height=8,
                typed_text=f"Field Notes - Person {page}",
                heading=f"Field Notes - Person {page}",
            )
            for page in pages
        )


def _service(scene: Scene) -> ApplicationService:
    service = build_service(scene.world, scene.providers)
    store = _Store()

    @contextmanager
    def sessions() -> Iterator[_Store]:
        yield store

    service._notebook_reads = sessions  # type: ignore[assignment]
    return service


def _assert_pages(content: list[Any], pages: Sequence[int]) -> None:
    assert content[0].type == "text"
    images = content[1:]
    assert [block.type for block in images] == ["image"] * len(pages)
    envelope = json.loads(content[0].text)
    result = envelope["result"]
    assert result["schema"] == PAGES_SCHEMA
    assert 'content_base64": "' not in content[0].text
    for index, (page, block) in enumerate(zip(result["pages"], images, strict=True)):
        assert page["image"]["content_base64"] is None
        assert page["image"]["inline_image"] == index
        assert block.mime_type == "image/png"
        png = base64.b64decode(block.data)
        assert hashlib.sha256(png).hexdigest() == page["image"]["sha256"]
        assert len(png) == page["image"]["byte_length"]
    assert [page["page"] for page in result["pages"]] == list(pages)


def test_the_direct_tool_answers_one_image_per_page(scene: Scene) -> None:
    payload = {"read_id": READ_ID, "version": 1, "pages": [4, 2]}
    with mcp_transport(_service(scene), scene.principal) as session:
        result = session.call(
            Capability.NOTEBOOKS_TRANSCRIPTION_PAGES.value,
            document(
                Capability.NOTEBOOKS_TRANSCRIPTION_PAGES, scene.principal.principal_id, payload
            ),
        )
        refused = session.call(
            Capability.NOTEBOOKS_TRANSCRIPTION_PAGES.value,
            document(
                Capability.NOTEBOOKS_TRANSCRIPTION_PAGES,
                scene.principal.principal_id,
                {"read_id": READ_ID, "version": 2},
            ),
        )
    assert result.is_error is False
    _assert_pages(result.content, (2, 4))
    assert refused.is_error is True
    assert [block.type for block in refused.content] == ["text"]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_the_compact_facade_answers_the_same_image_blocks(scene: Scene) -> None:
    name = Capability.NOTEBOOKS_TRANSCRIPTION_PAGES.value
    app = create_remote_mcp_app(
        _service(scene),
        resolve_access=lambda _authorization: RemoteAccessContext(
            principal=scene.principal,
            allowed_capabilities=frozenset({name}),
            compact_publication=True,
        ),
        allowed_hosts=("testserver",),
        remote_enabled=True,
        resource="https://mcp.example.invalid/mcp",
        authorization_servers=("https://mcp.example.invalid",),
        scopes=frozenset({"my-pa.read"}),
    )

    async def exercise(session: ClientSession) -> Any:  # noqa: ANN401
        return await session.call_tool(
            READ_TOOL,
            {"capability": name, "arguments": {"payload": {"read_id": READ_ID, "version": 1}}},
        )

    result = await _session(app, exercise)
    assert result.is_error is False, result.content[0].text
    _assert_pages(result.content, PAGES)


def _result(pages: list[dict[str, Any]]) -> dict[str, Any]:
    return {"schema": PAGES_SCHEMA, "read_id": READ_ID, "pages": pages}


def _page(png: bytes, **overrides: Any) -> dict[str, Any]:  # noqa: ANN401
    image = {
        "media_type": "image/png",
        "content_base64": base64.b64encode(png).decode(),
        "sha256": hashlib.sha256(png).hexdigest(),
        "byte_length": len(png),
        "width": 8,
        "height": 8,
    }
    image.update(overrides)
    return {"page": 1, "image": image}


def test_the_projection_matches_only_its_own_schema() -> None:
    assert _notebook_pages_from_result({"pages": []}) is None
    assert _notebook_pages_from_result(None) is None
    shown, images = _notebook_pages_from_result(_result([_page(_png(1))]))  # type: ignore[misc]
    assert len(images) == 1 and shown["pages"][0]["image"]["content_base64"] is None


@pytest.mark.parametrize(
    "pages",
    [
        [],
        [_page(_png(1))] * 5,
        [_page(_png(1), byte_length=3)],
        [_page(_png(1), media_type="image/jpeg")],
        [_page(_png(1), sha256="x")],
        [_page(_png(1), sha256="0" * 64)],
        [_page(_png(1), content_base64="")],
        [{"page": 1}],
    ],
)
def test_an_inconsistent_page_answer_is_the_sentinel(pages: list[dict[str, Any]]) -> None:
    assert _notebook_pages_from_result(_result(pages)) is _INCONSISTENT_RASTER
