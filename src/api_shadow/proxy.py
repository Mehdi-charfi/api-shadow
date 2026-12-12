"""``record``: a buffering reverse proxy that writes every exchange to a JSONL session.

Responses are passed back to the client byte-for-byte (status, headers, body), except that
hop-by-hop headers are dropped and the whole body is buffered before it is sent. Streaming
responses (SSE, chunked downloads) therefore arrive all at once: fine for recording, not
for latency-sensitive clients. This is a documented v0.1 limitation.
"""

from __future__ import annotations

import contextlib
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .store import (
    HOP_BY_HOP,
    Store,
    decompress,
    encode_body,
    make_exchange_id,
    normalize_headers,
    route_template,
    utc_now_iso,
)

ALL_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE"]

# Not forwarded upstream: httpx sets them for the new connection.
_FORWARD_DROP = HOP_BY_HOP | {"host", "content-length"}
# Not stored with the request: recomputed on replay.
_REQUEST_STORE_DROP = ("host", "content-length")


@dataclass
class Recorder:
    """Assigns ids, appends exchanges to the session file and keeps summary counters."""

    store: Store
    session: str
    on_record: Callable[[dict[str, Any]], None] | None = None
    by_method: Counter = field(default_factory=Counter)
    by_route: Counter = field(default_factory=Counter)
    by_status: Counter = field(default_factory=Counter)
    upstream_errors: int = 0

    def __post_init__(self) -> None:
        self._lock = threading.Lock()
        self._next = self.store.next_index(self.session)
        self.first_index = self._next

    @property
    def count(self) -> int:
        return self._next - self.first_index

    def record(self, request: dict[str, Any], response: dict[str, Any], duration_ms: float) -> dict[str, Any]:
        with self._lock:
            exchange = {
                "id": make_exchange_id(self._next),
                "recorded_at": utc_now_iso(),
                "request": request,
                "response": response,
                "duration_ms": round(duration_ms, 1),
            }
            self.store.append(self.session, exchange)
            self._next += 1
            method = request["method"]
            self.by_method[method] += 1
            self.by_route[f"{method} {route_template(request['path'])}"] += 1
            self.by_status[response["status"]] += 1
        if self.on_record:
            self.on_record(exchange)
        return exchange

    def summary(self) -> dict[str, Any]:
        return {
            "session": self.session,
            "recorded": self.count,
            "upstream_errors": self.upstream_errors,
            "by_method": dict(self.by_method.most_common()),
            "by_route": dict(self.by_route.most_common()),
            "by_status": {str(k): v for k, v in sorted(self.by_status.items())},
        }


def _forward_accept_encoding(value: str) -> str | None:
    """Ask upstream only for codings we can decode for storage (gzip/deflate)."""
    kept = [t.strip() for t in value.split(",") if t.split(";", 1)[0].strip().lower() in ("gzip", "deflate", "identity", "x-gzip")]
    return ", ".join(kept) or None


def build_upstream_headers(request: Request) -> list[tuple[str, str]]:
    connection_tokens = {
        t.strip().lower() for t in request.headers.get("connection", "").split(",") if t.strip()
    }
    out = []
    for name, value in request.headers.items():
        key = name.lower()
        if key in _FORWARD_DROP or key in connection_tokens:
            continue
        if key == "accept-encoding":
            value = _forward_accept_encoding(value)
            if value is None:
                continue
        out.append((key, value))
    return out


def stored_request(request: Request, body: bytes) -> dict[str, Any]:
    raw_path = request.scope.get("raw_path")
    path = raw_path.decode("latin-1") if raw_path else request.url.path
    query = request.scope.get("query_string", b"").decode("latin-1")
    headers = normalize_headers(request.headers.items(), drop=_REQUEST_STORE_DROP)
    return {
        "method": request.method.upper(),
        "path": path,
        "query": query,
        "headers": headers,
        "body": encode_body(body, request.headers.get("content-type")),
    }


def stored_response(upstream: httpx.Response, raw: bytes) -> dict[str, Any]:
    pairs = upstream.headers.multi_items()
    content_encoding = upstream.headers.get("content-encoding")
    decoded = decompress(raw, content_encoding)
    if decoded is None:
        # Unknown coding: keep the bytes as-is and the header that explains them.
        headers = normalize_headers(pairs, drop=("content-length",))
        body = {"encoding": "base64", "data": encode_body(raw, "application/octet-stream")["data"]}
    else:
        headers = normalize_headers(pairs, drop=("content-length", "content-encoding"))
        body = encode_body(decoded, upstream.headers.get("content-type"))
    return {"status": upstream.status_code, "headers": headers, "body": body}


def create_proxy_app(target: str, recorder: Recorder, *, timeout: float = 30.0) -> Starlette:
    target = target.rstrip("/")
    state: dict[str, httpx.AsyncClient] = {}

    def client() -> httpx.AsyncClient:
        if "client" not in state:
            state["client"] = httpx.AsyncClient(
                follow_redirects=False, timeout=timeout, trust_env=False
            )
        return state["client"]

    async def handle(request: Request) -> Response:
        body = await request.body()
        req_record = stored_request(request, body)
        url = target + req_record["path"]
        if req_record["query"]:
            url += "?" + req_record["query"]
        upstream_request = client().build_request(
            request.method, httpx.URL(url), headers=build_upstream_headers(request), content=body
        )
        started = time.perf_counter()
        try:
            upstream = await client().send(upstream_request, stream=True)
            try:
                raw = b"".join([chunk async for chunk in upstream.aiter_raw()])
            finally:
                await upstream.aclose()
        except httpx.HTTPError as exc:
            recorder.upstream_errors += 1
            return JSONResponse(
                {"error": "api-shadow: upstream request failed", "target": target, "detail": str(exc)},
                status_code=502,
            )
        duration_ms = (time.perf_counter() - started) * 1000

        recorder.record(req_record, stored_response(upstream, raw), duration_ms)

        response = Response(content=raw, status_code=upstream.status_code)
        # Forward the original header bytes: re-encoding decoded strings would corrupt
        # (or crash on) non-ASCII values.
        raw_headers = [
            (k, v) for k, v in upstream.headers.raw if k.decode("latin-1").lower() not in HOP_BY_HOP
        ]
        has_length = any(k == b"content-length" for k, _ in raw_headers)
        if not has_length and upstream.status_code >= 200 and upstream.status_code not in (204, 304):
            raw_headers.append((b"content-length", str(len(raw)).encode()))
        response.raw_headers = raw_headers
        return response

    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette):
        try:
            yield
        finally:
            if "client" in state:
                await state.pop("client").aclose()

    routes = [
        Route("/", handle, methods=ALL_METHODS),
        Route("/{path:path}", handle, methods=ALL_METHODS),
    ]
    return Starlette(routes=routes, lifespan=lifespan)
