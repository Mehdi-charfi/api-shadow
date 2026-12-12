"""Tiny in-process FastAPI apps used by the end-to-end tests.

``make_shop(version)`` returns an app whose v2 flavour reproduces classic Pydantic v1 → v2
regressions. State lives in a JSON file so a shell ``--reset-cmd`` can restore it.
"""

from __future__ import annotations

import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

INITIAL_STATE = {"next_id": 1, "orders": {}}


def write_reset_script(state_file: Path) -> str:
    """Create a reset script and return the shell command that runs it."""
    script = state_file.with_suffix(".reset.py")
    script.write_text(
        "import json, pathlib, sys\n"
        f"pathlib.Path(sys.argv[1]).write_text(json.dumps({INITIAL_STATE!r}))\n",
        encoding="utf-8",
    )
    return f'"{sys.executable}" "{script}" "{state_file}"'


def make_shop(version: int, state_file: Path, *, bugs: frozenset[str] | None = None) -> FastAPI:
    """version=1: reference behaviour. version=2: same API with the bugs in ``bugs``.

    Bug names: decimal, datetime, exclude_none, required_optional, qty_str.
    """
    if bugs is None:
        bugs = frozenset({"decimal", "datetime", "exclude_none"}) if version == 2 else frozenset()
    app = FastAPI()
    if not state_file.exists():
        state_file.write_text(json.dumps(INITIAL_STATE))

    def load() -> dict:
        return json.loads(state_file.read_text())

    def save(state: dict) -> None:
        state_file.write_text(json.dumps(state))

    @app.middleware("http")
    async def request_id(request: Request, call_next):
        response = await call_next(request)
        response.headers["x-request-id"] = str(uuid.uuid4())
        return response

    @app.get("/health")
    def health():
        return {"status": "ok", "time": datetime.now(timezone.utc).isoformat(), "trace": uuid.uuid4().hex}

    @app.get("/products/{sku}")
    def product(sku: str):
        if sku != "A1":
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        launched = "2026-01-01T09:00:00Z" if "datetime" in bugs else "2026-01-01T09:00:00+00:00"
        price = "12.50" if "decimal" in bugs else 12.5
        return {"sku": "A1", "name": "Anvil", "price": price, "launched_at": launched, "tags": ["iron", "heavy"]}

    @app.get("/customers/{cid}")
    def customer(cid: int):
        data = {"id": cid, "name": "Wile", "nickname": None}
        if "exclude_none" in bugs:
            data = {k: v for k, v in data.items() if v is not None}
        return data

    @app.post("/orders", status_code=201)
    async def create_order(request: Request):
        payload = await request.json()
        if "required_optional" in bugs and "note" not in payload:
            return JSONResponse(
                {"detail": [{"type": "missing", "loc": ["body", "note"], "msg": "Field required"}]},
                status_code=422,
            )
        state = load()
        oid = state["next_id"]
        state["next_id"] += 1
        qty = int(payload.get("qty", 1))
        order = {
            "id": oid,
            "sku": payload.get("sku"),
            "qty": str(qty) if "qty_str" in bugs else qty,
            "note": payload.get("note"),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        state["orders"][str(oid)] = order
        save(state)
        return order

    @app.get("/orders/{oid}")
    def get_order(oid: int):
        order = load()["orders"].get(str(oid))
        if order is None:
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        return order

    @app.delete("/orders/{oid}", status_code=204)
    def delete_order(oid: int):
        state = load()
        state["orders"].pop(str(oid), None)
        save(state)
        return Response(status_code=204)

    return app
