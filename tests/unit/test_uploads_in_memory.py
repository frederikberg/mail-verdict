"""An uploaded file never touches the disk, and one larger than any route
takes is refused, whether or not the client said how large it is."""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.formparsers import MultiPartParser
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from mail_verdict.api.uploads import UploadsInMemory

pytestmark = pytest.mark.unit

_MEGABYTE = 1024 * 1024
_FORM = b'--x\r\nContent-Disposition: form-data; name="f"; filename="a"\r\n\r\n%b\r\n--x--\r\n'
_HEADERS = {"content-type": "multipart/form-data; boundary=x"}


@pytest.fixture()
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """A route that takes files of up to 4 MB; writing one to disk fails."""
    monkeypatch.setattr(MultiPartParser, "spool_max_size", MultiPartParser.spool_max_size)

    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("a temporary file")

    monkeypatch.setattr(tempfile, "TemporaryFile", refuse)

    async def take(request: Request) -> PlainTextResponse:
        form = await request.form()
        return PlainTextResponse(str(len(await form["f"].read())))  # type: ignore[union-attr]

    config: Any = SimpleNamespace(
        outbox=SimpleNamespace(max_attachments_total_bytes=4 * _MEGABYTE),
        order_files=SimpleNamespace(max_file_bytes=_MEGABYTE),
        assistant=SimpleNamespace(max_attachment_bytes=_MEGABYTE),
    )
    app = Starlette(routes=[Route("/", take, methods=["POST"])])
    app.add_middleware(UploadsInMemory, config=config)
    return TestClient(app)


def test_a_large_file_is_taken_without_the_disk(client: TestClient) -> None:
    answer = client.post("/", content=_FORM % bytes(4_000_000), headers=_HEADERS)
    assert (answer.status_code, answer.text) == (200, "4000000")


def test_a_file_larger_than_any_route_takes_is_refused(client: TestClient) -> None:
    body = _FORM % bytes(9_000_000)
    assert client.post("/", content=body, headers=_HEADERS).status_code == 413

    def in_pieces() -> Iterator[bytes]:
        for start in range(0, len(body), _MEGABYTE):
            yield body[start:start + _MEGABYTE]

    assert client.post("/", content=in_pieces(), headers=_HEADERS).status_code == 413
