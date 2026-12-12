"""``record``: a buffering reverse proxy that writes every exchange to a JSONL session.

Responses are passed back to the client byte-for-byte (status, headers, body); only
hop-by-hop headers are dropped. Sized responses are relayed whole. Unsized responses
(chunked transfer, server-sent events) are streamed to the client chunk by chunk as they
arrive, and recorded once the stream completes.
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
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from .redact import Redaction
from .store import (
    HOP_BY_HOP,
    Store,
    decompress,
    encode_body,
    filter_accept_encoding,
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
    redaction: Redaction | None = None
    by_method: Counter = field(default_factory=Counter)
    by_route: Counter = field(default_factory=Counter)
    by_status: Counter = field(default_factory=Counter)
    upstream_errors: int = 0
    incomplete_streams: int = 0

    def __post_init__(self) -> None:
        self._lock = threading.Lock()
        self._next = self.store.next_index(self.session)
        self.first_index = self._next

    @property
    def count(self) -> int:
        return self._next - self.first_index

    def record(
        self, request: dict[str, Any], response: dict[str, Any], duration_ms: float, *, streamed: bool = False
    ) -> dict[str, Any]:
        if self.redaction is not None and self.redaction.active:
            request = self.redaction.apply(request)
            response = self.redaction.apply(response)
        with self._lock:
            exchange = {
                "id": make_exchange_id(self._next),
                "recorded_at": utc_now_iso(),
                "request": request,
                "response": response,
                "duration_ms": round(duration_ms, 1),
            }
            if streamed:
                exchange["streamed"] = True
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
            "incomplete_streams": self.incomplete_streams,
            "by_method": dict(self.by_method.most_common()),
            "by_route": dict(self.by_route.most_common()),
            "by_status": {str(k): v for k, v in sorted(self.by_status.items())},
        }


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
            value = filter_accept_encoding(value)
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
        except httpx.HTTPError as exc:
            recorder.upstream_errors += 1
            return JSONResponse(
                {"error": "api-shadow: upstream request failed", "target": target, "detail": str(exc)},
                status_code=502,
            )

        # Forward the original header bytes: re-encoding decoded strings would corrupt
        # (or crash on) non-ASCII values.
        raw_headers = [
            (k, v) for k, v in upstream.headers.raw if k.decode("latin-1").lower() not in HOP_BY_HOP
        ]
        has_length = any(k.lower() == b"content-length" for k, _ in raw_headers)
        no_body = request.method == "HEAD" or upstream.status_code in (204, 304) or upstream.status_code < 200

        if has_length or no_body:
            # Sized response: read it, record it, send it.
            try:
                raw = b"".join([chunk async for chunk in upstream.aiter_raw()])
            except httpx.HTTPError as exc:
                recorder.upstream_errors += 1
                return JSONResponse(
                    {"error": "api-shadow: upstream response failed", "target": target, "detail": str(exc)},
                    status_code=502,
                )
            finally:
                await upstream.aclose()
            recorder.record(req_record, stored_response(upstream, raw), (time.perf_counter() - started) * 1000)
            response = Response(content=raw, status_code=upstream.status_code)
            if not has_length and not no_body:
                raw_headers.append((b"content-length", str(len(raw)).encode()))
            response.raw_headers = raw_headers
            return response

        # Unsized response (chunked, server-sent events): stream each chunk to the client as
        # it arrives, keep a copy, and record the exchange once the stream is complete.
        async def relay():
            chunks: list[bytes] = []
            complete = False
            try:
                async for chunk in upstream.aiter_raw():
                    chunks.append(chunk)
                    yield chunk
                complete = True
            except httpx.HTTPError:
                recorder.upstream_errors += 1
            finally:
                await upstream.aclose()
                if complete:
                    recorder.record(
                        req_record,
                        stored_response(upstream, b"".join(chunks)),
                        (time.perf_counter() - started) * 1000,
                        streamed=True,
                    )
                else:
                    recorder.incomplete_streams += 1

        response = StreamingResponse(relay(), status_code=upstream.status_code)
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
