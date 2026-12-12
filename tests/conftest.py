from __future__ import annotations

import contextlib
import socket
import threading
import time
from collections.abc import Iterator

import pytest
import uvicorn

from api_shadow.store import Store


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def serve(app) -> Iterator[str]:
    """Run an ASGI app on a real localhost port in a background thread."""
    port = free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="on")
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("server did not start")
        time.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def store(tmp_path) -> Store:
    st = Store.at(tmp_path / ".api-shadow")
    st.ensure()
    return st


def make_exchange(
    idx: int,
    method: str = "GET",
    path: str = "/",
    status: int = 200,
    data=None,
    *,
    query: str = "",
    req_body=None,
    headers=None,
) -> dict:
    body = {"encoding": "json", "data": data} if data is not None else {"encoding": "empty", "data": None}
    req = {"encoding": "json", "data": req_body} if req_body is not None else {"encoding": "empty", "data": None}
    return {
        "id": f"ex_{idx:06d}",
        "recorded_at": "2026-12-11T10:00:00Z",
        "request": {
            "method": method,
            "path": path,
            "query": query,
            "headers": {"content-type": "application/json"} if req_body is not None else {},
            "body": req,
        },
        "response": {
            "status": status,
            "headers": headers if headers is not None else {"content-type": "application/json"},
            "body": body,
        },
        "duration_ms": 1.0,
    }
