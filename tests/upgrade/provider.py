"""An AI provider of the test's own: calls no mail spam and remembers what it
was sent."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from mail_verdict.core.provider_address import provider_address


class Provider:
    """An OpenAI-compatible server on this machine."""

    def __init__(self, port: int) -> None:
        self.base_url = f"http://127.0.0.1:{port}/v1"
        address = provider_address("custom", self.base_url)
        assert address is not None
        self.address: str = address
        self.received: list[str] = []


@contextmanager
def running_provider() -> Iterator[Provider]:
    """Start it on a free port."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            provider.received.append(
                self.rfile.read(int(self.headers["Content-Length"])).decode()
            )
            verdict = {"verdict": "not-spam", "reasoning": "A friend writes."}
            body = json.dumps({
                "id": "1", "object": "chat.completion", "created": 1, "model": "m",
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                "choices": [{
                    "index": 0, "finish_reason": "stop",
                    "message": {"role": "assistant", "content": json.dumps(verdict)},
                }],
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    provider = Provider(server.server_address[1])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield provider
    finally:
        server.shutdown()
        server.server_close()
