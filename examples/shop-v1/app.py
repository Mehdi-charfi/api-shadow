"""shop v1 — the "before" app: FastAPI < 0.100 on Pydantic v1.

Run:  SHOP_DB=data/v1.json uvicorn app:app --port 8000
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import List, Optional

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, validator

DB = Path(os.environ.get("SHOP_DB", Path(__file__).resolve().parent.parent / "data" / "v1.json"))

app = FastAPI(title="shop", version="1.0")


# --------------------------------------------------------------------------- models


class Product(BaseModel):
    sku: str
    name: str
    price: Decimal
    launched_at: datetime
    tags: List[str] = []

    class Config:
        orm_mode = True


class CustomerIn(BaseModel):
    name: str
    nickname: Optional[str]  # optional in v1: defaults to None

    @validator("name")
    def name_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("name must not be blank")
        return v.strip()


class Customer(CustomerIn):
    id: int


class OrderIn(BaseModel):
    sku: str
    qty: int


class Order(BaseModel):
    id: int
    sku: str
    qty: int
    total: Decimal
    created_at: datetime


# --------------------------------------------------------------------------- storage


def load() -> dict:
    return json.loads(DB.read_text(encoding="utf-8"))


def save(db: dict) -> None:
    DB.write_text(json.dumps(db, indent=2), encoding="utf-8")


def next_id(db: dict, kind: str) -> int:
    db["next_ids"][kind] += 1
    return db["next_ids"][kind] - 1


# --------------------------------------------------------------------------- routes


@app.middleware("http")
async def request_id(request: Request, call_next):
    response = await call_next(request)
    response.headers["x-request-id"] = str(uuid.uuid4())
    return response


@app.get("/health")
def health():
    return {"status": "ok", "server_time": datetime.now(timezone.utc).isoformat()}


@app.get("/products", response_model=List[Product])
def list_products():
    return [Product(**p) for p in load()["products"].values()]


@app.get("/products/{sku}", response_model=Product)
def get_product(sku: str):
    product = load()["products"].get(sku)
    if product is None:
        raise HTTPException(status_code=404, detail="product not found")
    return Product(**product)


@app.get("/customers/{customer_id}", response_model=Customer)
def get_customer(customer_id: int):
    customer = load()["customers"].get(str(customer_id))
    if customer is None:
        raise HTTPException(status_code=404, detail="customer not found")
    return Customer(**customer)


@app.post("/customers", response_model=Customer, status_code=201)
def create_customer(payload: CustomerIn):
    db = load()
    customer = Customer(id=next_id(db, "customers"), **payload.dict())
    db["customers"][str(customer.id)] = json.loads(customer.json())
    save(db)
    return customer


@app.post("/orders", response_model=Order, status_code=201)
def create_order(payload: OrderIn):
    db = load()
    product = db["products"].get(payload.sku)
    if product is None:
        raise HTTPException(status_code=404, detail="product not found")
    order = Order(
        id=next_id(db, "orders"),
        sku=payload.sku,
        qty=payload.qty,
        total=Decimal(product["price"]) * payload.qty,
        created_at=datetime.now(timezone.utc),
    )
    db["orders"][str(order.id)] = json.loads(order.json())
    save(db)
    return order


@app.get("/orders/{order_id}", response_model=Order)
def get_order(order_id: int):
    order = load()["orders"].get(str(order_id))
    if order is None:
        raise HTTPException(status_code=404, detail="order not found")
    return Order(**order)
