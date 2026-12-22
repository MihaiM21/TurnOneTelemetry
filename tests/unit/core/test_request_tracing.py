"""RequestTracingMiddleware must never read from the client once the response has started.

It used to ``await request.body()`` after ``call_next`` to record the request size. A
download listens on the same channel for a disconnect (starlette's FileResponse does since
1.10), so each side waited for the other: every PNG and file endpoint hung, and so did CI,
for the full six hours a job may run.
"""
from __future__ import annotations

import asyncio

import pytest
from prometheus_client import REGISTRY

from src.core.observability.monitoring import RequestTracingMiddleware


def _scope(path: str, method: str = "GET", headers: tuple = ()) -> dict:
    return {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "scheme": "http",
        "method": method, "path": path, "raw_path": path.encode(), "root_path": "", "query_string": b"",
        "headers": [(k.encode(), v.encode()) for k, v in headers],
        "client": ("127.0.0.1", 1), "server": ("testserver", 80), "state": {},
    }


async def _respond(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"png", "more_body": False})


async def _call(scope: dict) -> tuple[list, int]:
    """Run the middleware against a client that stays connected and sends nothing more."""
    sent: list = []
    reads = 0

    async def receive():
        nonlocal reads
        reads += 1
        await asyncio.Event().wait()

    async def send(message):
        sent.append(message)

    await asyncio.wait_for(RequestTracingMiddleware(_respond)(scope, receive, send), timeout=5)
    return sent, reads


def _recorded_size(path: str, method: str):
    return REGISTRY.get_sample_value("api_request_size_bytes_sum", {"endpoint": path, "method": method})


async def test_the_response_does_not_wait_for_the_client_to_send_anything():
    sent, reads = await _call(_scope("/tracing/png"))
    assert b"".join(m.get("body", b"") for m in sent) == b"png"
    assert reads == 0


@pytest.mark.parametrize("headers, expected", [
    ((("content-length", "1234"),), 1234),
    ((), 0),                                      # a plain GET carries no body
    ((("content-length", "nonsense"),), 0),       # a client's bad header is not our error
])
async def test_request_size_comes_from_the_content_length_header(headers, expected):
    path = f"/tracing/size/{expected}/{len(headers)}"
    sent, _ = await _call(_scope(path, "POST", headers))
    assert sent[0]["status"] == 200
    assert _recorded_size(path, "POST") == expected


async def test_a_body_of_unknown_length_is_not_recorded_as_empty():
    path = "/tracing/size/chunked"
    await _call(_scope(path, "POST", (("transfer-encoding", "chunked"),)))
    assert _recorded_size(path, "POST") is None
