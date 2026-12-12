"""M1: store + recording proxy."""

from __future__ import annotations

import gzip
import json

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from api_shadow.proxy import Recorder, create_proxy_app
from api_shadow.store import (
    Store,
    StoreError,
    decode_body,
    decompress,
    encode_body,
    normalize_headers,
    route_template,
    validate_session_name,
)

from .conftest import serve

# =========================================================================== body encoding


def test_encode_empty():
    assert encode_body(b"", "application/json") == {"encoding": "empty", "data": None}
    assert encode_body(None, None) == {"encoding": "empty", "data": None}


def test_encode_json():
    assert encode_body(b'{"a": 1}', "application/json; charset=utf-8") == {"encoding": "json", "data": {"a": 1}}


def test_encode_vendor_json():
    assert encode_body(b"[1]", "application/problem+json")["encoding"] == "json"


def test_encode_invalid_json_falls_back_to_text():
    assert encode_body(b"{oops", "application/json") == {"encoding": "text", "data": "{oops"}


def test_encode_text_and_unknown_type():
    assert encode_body("héllo".encode(), "text/plain") == {"encoding": "text", "data": "héllo"}
    assert encode_body(b"plain", None) == {"encoding": "text", "data": "plain"}


def test_encode_text_respects_charset():
    assert encode_body("é".encode("latin-1"), "text/plain; charset=latin-1")["data"] == "é"


def test_encode_binary_base64_roundtrip():
    raw = bytes(range(256))
    body = encode_body(raw, "image/png")
    assert body["encoding"] == "base64"
    assert decode_body(body) == raw


def test_invalid_utf8_text_is_base64():
    assert encode_body(b"\xff\xfe\x00", "text/plain")["encoding"] == "base64"


def test_decode_json_compact():
    assert decode_body({"encoding": "json", "data": {"a": [1, "é"]}}) == '{"a":[1,"é"]}'.encode()


def test_decode_json_null_body():
    assert decode_body({"encoding": "json", "data": None}) == b"null"


def test_decompress():
    assert decompress(gzip.compress(b"hi"), "gzip") == b"hi"
    assert decompress(b"raw", None) == b"raw"
    assert decompress(b"x", "br") is None


# =========================================================================== headers


def test_normalize_headers_lowercases_and_drops_hop_by_hop():
    got = normalize_headers(
        [("Content-Type", "application/json"), ("Connection", "keep-alive, X-Private"),
         ("Transfer-Encoding", "chunked"), ("Keep-Alive", "5"), ("X-Private", "1"), ("X-Ok", "1")]
    )
    assert got == {"content-type": "application/json", "x-ok": "1"}


def test_normalize_headers_keeps_repeats_as_list():
    got = normalize_headers([("Set-Cookie", "a=1"), ("set-cookie", "b=2"), ("Set-Cookie", "c=3")])
    assert got == {"set-cookie": ["a=1", "b=2", "c=3"]}


def test_normalize_headers_extra_drop():
    assert normalize_headers({"Host": "x", "A": "1"}, drop=["host"]) == {"a": "1"}


def test_route_template():
    assert route_template("/orders/17/items/0b7c7f9e-1a2b-4c3d-8e9f-001122334455") == "/orders/{id}/items/{id}"
    assert route_template("/users/alice") == "/users/alice"


@pytest.mark.parametrize("bad", ["", "../x", "a/b", "a b", ".hidden"])
def test_session_name_validation(bad):
    with pytest.raises(StoreError):
        validate_session_name(bad)


def test_store_writes_gitignore_and_numbers(store: Store):
    assert (store.root / ".gitignore").read_text().strip().endswith("*")
    assert store.next_index("s") == 1
    store.append("s", {"id": "ex_000007", "request": {}, "response": {}})
    assert store.next_index("s") == 8
    assert store.list_sessions() == ["s"]


def test_store_load_errors(store: Store):
    with pytest.raises(StoreError, match="not found"):
        store.load("nope")
    store.session_path("bad").write_text("{not json\n")
    with pytest.raises(StoreError, match="invalid JSON"):
        store.load("bad")


# =========================================================================== proxy end-to-end


async def echo(request: Request):
    body = await request.body()
    return JSONResponse(
        {
            "method": request.method,
            "path": request.url.path,
            "query": request.url.query,
            "body": body.decode(),
            "x_test": request.headers.get("x-test"),
            "host": request.headers.get("host"),
        },
        status_code=201 if request.method == "POST" else 200,
        headers={"x-request-id": "abc"},
    )


async def gz(_request: Request):
    payload = json.dumps({"compressed": True}).encode()
    return Response(gzip.compress(payload), headers={"content-encoding": "gzip", "content-type": "application/json"})


async def cookies(_request: Request):
    resp = PlainTextResponse("ok")
    resp.set_cookie("a", "1", httponly=True)
    resp.set_cookie("b", "2", path="/x")
    return resp


async def binary(_request: Request):
    return Response(bytes(range(10)), media_type="application/octet-stream")


async def empty(_request: Request):
    return Response(status_code=204)


async def redirect(_request: Request):
    return Response(status_code=302, headers={"location": "/echo"})


upstream_app = Starlette(
    routes=[
        Route("/echo", echo, methods=["GET", "POST", "PUT", "DELETE", "PATCH"]),
        Route("/gz", gz),
        Route("/cookies", cookies),
        Route("/bin", binary),
        Route("/empty", empty, methods=["DELETE"]),
        Route("/redirect", redirect),
    ]
)


@pytest.fixture
def recording(store: Store):
    recorder = Recorder(store, "rec")
    with serve(upstream_app) as upstream:
        with serve(create_proxy_app(upstream, recorder)) as proxy:
            yield proxy, recorder, store


def test_proxy_forwards_and_records(recording):
    proxy, recorder, store = recording
    with httpx.Client(base_url=proxy) as c:
        r = c.post("/echo?x=1&y=two", json={"sku": "A1", "qty": "2"}, headers={"X-Test": "yes"})
    assert r.status_code == 201
    assert r.headers["x-request-id"] == "abc"
    assert r.json()["body"] == '{"sku":"A1","qty":"2"}'
    assert r.json()["x_test"] == "yes"

    (ex,) = store.load("rec")
    assert ex["id"] == "ex_000001"
    assert ex["request"]["method"] == "POST"
    assert ex["request"]["path"] == "/echo"
    assert ex["request"]["query"] == "x=1&y=two"
    assert ex["request"]["body"] == {"encoding": "json", "data": {"sku": "A1", "qty": "2"}}
    assert "host" not in ex["request"]["headers"]
    assert ex["request"]["headers"]["x-test"] == "yes"
    assert ex["response"]["status"] == 201
    assert ex["response"]["body"]["data"]["method"] == "POST"
    assert ex["response"]["headers"]["x-request-id"] == "abc"
    assert all(k == k.lower() for k in ex["response"]["headers"])
    assert "content-length" not in ex["response"]["headers"]
    assert isinstance(ex["duration_ms"], float)
    assert ex["recorded_at"].endswith("Z")


def test_proxy_passes_compressed_bytes_but_stores_decoded(recording):
    proxy, _, store = recording
    with httpx.Client(base_url=proxy) as c:
        r = c.get("/gz", headers={"accept-encoding": "gzip, br"})
    assert r.headers["content-encoding"] == "gzip"
    assert r.json() == {"compressed": True}  # httpx decoded the untouched gzip bytes
    (ex,) = store.load("rec")
    assert ex["response"]["body"] == {"encoding": "json", "data": {"compressed": True}}
    assert "content-encoding" not in ex["response"]["headers"]


def test_proxy_keeps_repeated_set_cookie(recording):
    proxy, _, store = recording
    with httpx.Client(base_url=proxy) as c:
        r = c.get("/cookies")
    assert len(r.headers.get_list("set-cookie")) == 2
    (ex,) = store.load("rec")
    cookies_ = ex["response"]["headers"]["set-cookie"]
    assert isinstance(cookies_, list) and len(cookies_) == 2
    assert ex["response"]["body"] == {"encoding": "text", "data": "ok"}


def test_proxy_binary_empty_and_redirect(recording):
    proxy, recorder, store = recording
    with httpx.Client(base_url=proxy, follow_redirects=False) as c:
        assert c.get("/bin").content == bytes(range(10))
        assert c.delete("/empty").status_code == 204
        r = c.get("/redirect")
        assert r.status_code == 302 and r.headers["location"] == "/echo"
    bin_ex, empty_ex, redirect_ex = store.load("rec")
    assert bin_ex["response"]["body"]["encoding"] == "base64"
    assert empty_ex["response"]["body"] == {"encoding": "empty", "data": None}
    assert redirect_ex["response"]["headers"]["location"] == "/echo"
    summary = recorder.summary()
    assert summary["recorded"] == 3
    assert summary["by_method"] == {"GET": 2, "DELETE": 1}
    assert summary["by_status"] == {"200": 1, "204": 1, "302": 1}


def test_proxy_upstream_down_returns_502_and_records_nothing(store):
    recorder = Recorder(store, "down")
    with serve(create_proxy_app("http://127.0.0.1:1", recorder)) as proxy:
        r = httpx.get(proxy + "/x")
    assert r.status_code == 502
    assert recorder.count == 0 and recorder.upstream_errors == 1
    assert not store.exists("down")


def test_recording_appends_to_existing_session(store):
    store.append("rec", {"id": "ex_000005", "request": {"method": "GET", "path": "/"}, "response": {"status": 200}})
    recorder = Recorder(store, "rec")
    with serve(upstream_app) as upstream, serve(create_proxy_app(upstream, recorder)) as proxy:
        httpx.get(proxy + "/echo")
    ids = [e["id"] for e in store.load("rec")]
    assert ids == ["ex_000005", "ex_000006"]
