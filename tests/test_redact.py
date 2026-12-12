"""Record-time redaction of secrets and PII."""

from __future__ import annotations

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from typer.testing import CliRunner

from api_shadow.cli import app as cli_app
from api_shadow.diff import Mask, PathError
from api_shadow.proxy import Recorder, create_proxy_app
from api_shadow.redact import (
    REDACTED,
    Redaction,
    redact_exchange,
    redact_headers,
    redact_json,
    redacted_headers_in,
)
from api_shadow.replay import ReplayConfig, replay

from .conftest import make_exchange, serve


def test_redact_headers_defaults_and_cookie_shape():
    r = Redaction.build(defaults=True)
    out = redact_headers(
        {"authorization": "Bearer s3cret", "cookie": "sid=abc; theme=dark", "set-cookie": ["sid=abc; Path=/; HttpOnly", "x=1"], "accept": "*/*"},
        r.headers,
    )
    assert out["authorization"] == REDACTED
    assert out["cookie"] == f"sid={REDACTED}; theme={REDACTED}"
    assert out["set-cookie"] == [f"sid={REDACTED}; Path=/; HttpOnly", f"x={REDACTED}"]
    assert out["accept"] == "*/*"
    assert "s3cret" not in str(out) and "abc" not in str(out)


def test_redact_json_paths_with_wildcards():
    data = {"user": {"password": "p", "name": "n"}, "items": [{"email": "a@x"}, {"email": "b@x"}], "tokens": {"a": 1, "b": 2}}
    r = Redaction.build(defaults=False, fields=["$.user.password", "$.items[*].email", "$.tokens.*", "$.missing.x"])
    out = redact_json(data, r._parsed)
    assert out == {"user": {"password": REDACTED, "name": "n"}, "items": [{"email": REDACTED}, {"email": REDACTED}], "tokens": {"a": REDACTED, "b": REDACTED}}


def test_bad_field_path_rejected():
    with pytest.raises(PathError):
        Redaction.build(defaults=False, fields=["password"])


def test_inactive_redaction_changes_nothing():
    assert not Redaction.build(defaults=False).active


async def login(request: Request):
    body = await request.json()
    resp = JSONResponse({"user": body["user"], "token": "tok-" + body["password"], "role": "admin"})
    resp.set_cookie("sid", "session-secret", httponly=True)
    return resp


def test_proxy_never_writes_secrets_to_disk(store):
    redaction = Redaction.build(defaults=True, fields=["$.password", "$.token"])
    recorder = Recorder(store, "auth", redaction=redaction)
    with serve(Starlette(routes=[Route("/login", login, methods=["POST"])])) as up, serve(create_proxy_app(up, recorder)) as proxy:
        r = httpx.post(proxy + "/login", json={"user": "ada", "password": "hunter2"}, headers={"authorization": "Bearer live-token"})
    # The client still gets the real response...
    assert r.json()["token"] == "tok-hunter2"
    assert r.cookies.get("sid") == "session-secret"
    # ...but none of the secrets are on disk.
    raw = store.session_path("auth").read_text(encoding="utf-8")
    for secret in ("hunter2", "live-token", "tok-hunter2", "session-secret"):
        assert secret not in raw
    (ex,) = store.load("auth")
    assert ex["request"]["body"]["data"] == {"user": "ada", "password": REDACTED}
    assert ex["response"]["body"]["data"]["role"] == "admin"
    assert redacted_headers_in([ex]) == {"authorization"}


def test_record_cli_masks_redacted_response_fields(store):
    """--redact-field adds the paths to the noise mask, so replay never flags them."""
    import socket

    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]
        CliRunner().invoke(
            cli_app,
            ["--root", str(store.root), "record", "-t", "http://127.0.0.1:9", "-s", "auth", "--port", str(port),
             "--redact", "--redact-field", "$.token"],
        )
    mask = store.load_mask("auth")
    assert {"path": "$.token", "scope": "*", "source": "redact"} in mask["paths"]
    assert Mask.from_data(mask).masks("$.token", "POST /login")


def test_replay_warns_about_redacted_request_headers():
    ex = make_exchange(1, "GET", "/x", 200, {"ok": True})
    ex["request"]["headers"] = {"authorization": REDACTED}

    async def x(_request):
        return JSONResponse({"ok": True})

    with serve(Starlette(routes=[Route("/x", x)])) as url:
        warned = replay("s", [ex], url)
        fine = replay("s", [ex], url, ReplayConfig(header_overrides={"authorization": "Bearer new"}))
    assert any("redacted when recording" in w for w in warned.warnings)
    assert not any("redacted when recording" in w for w in fine.warnings)


def test_redact_exchange_returns_copy_without_mutating_original():
    ex = make_exchange(
        1,
        "GET",
        "/secret",
        200,
        {"ok": True},
        headers={
            "content-type": "application/json",
            "set-cookie": ["sid=resp-cookie-secret; Path=/; HttpOnly", "prefs=light; SameSite=Lax"],
            "x-api-key": "resp-api-secret",
        },
    )
    ex["request"]["headers"] = {
        "authorization": "Bearer req-auth-secret",
        "proxy-authorization": "Basic proxy-secret",
        "cookie": "sid=req-cookie-secret; theme=dark",
        "x-api-key": "req-api-secret",
        "x-request-id": "req-123",
    }

    redacted = redact_exchange(ex)

    assert redacted is not ex
    assert redacted["request"] is not ex["request"]
    assert redacted["response"] is not ex["response"]
    assert redacted["request"]["headers"] == {
        "authorization": REDACTED,
        "proxy-authorization": REDACTED,
        "cookie": f"sid={REDACTED}; theme={REDACTED}",
        "x-api-key": REDACTED,
        "x-request-id": "req-123",
    }
    assert redacted["response"]["headers"] == {
        "content-type": "application/json",
        "set-cookie": [f"sid={REDACTED}; Path=/; HttpOnly", f"prefs={REDACTED}; SameSite=Lax"],
        "x-api-key": REDACTED,
    }
    # Original exchange remains untouched
    assert ex["request"]["headers"]["authorization"] == "Bearer req-auth-secret"
    assert ex["request"]["headers"]["proxy-authorization"] == "Basic proxy-secret"
    assert ex["request"]["headers"]["cookie"] == "sid=req-cookie-secret; theme=dark"
    assert ex["request"]["headers"]["x-api-key"] == "req-api-secret"
    assert ex["response"]["headers"]["set-cookie"] == [
        "sid=resp-cookie-secret; Path=/; HttpOnly",
        "prefs=light; SameSite=Lax",
    ]
    assert ex["response"]["headers"]["x-api-key"] == "resp-api-secret"
