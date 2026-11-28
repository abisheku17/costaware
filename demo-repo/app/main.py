"""Orders API: a small FastAPI service backed by Postgres (RDS) and S3."""

from __future__ import annotations

from decimal import Decimal

from fastapi import FastAPI, HTTPException, UploadFile
from pydantic import BaseModel

from app.db import Order, SessionLocal
from app.storage import put_receipt, receipt_url

app = FastAPI(title="orders")


class OrderIn(BaseModel):
    customer_email: str
    total: Decimal


class OrderOut(BaseModel):
    id: int
    customer_email: str
    total: Decimal
    receipt_url: str | None = None


def _to_out(order: Order) -> OrderOut:
    url = receipt_url(order.receipt_key) if order.receipt_key else None
    return OrderOut(id=order.id, customer_email=order.customer_email, total=order.total, receipt_url=url)


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/orders", response_model=OrderOut, status_code=201)
def create_order(payload: OrderIn) -> OrderOut:
    with SessionLocal() as session:
        order = Order(customer_email=payload.customer_email, total=payload.total)
        session.add(order)
        session.commit()
        return _to_out(order)


@app.get("/orders/{order_id}", response_model=OrderOut)
def get_order(order_id: int) -> OrderOut:
    with SessionLocal() as session:
        order = session.get(Order, order_id)
        if order is None:
            raise HTTPException(status_code=404, detail="order not found")
        return _to_out(order)


@app.post("/orders/{order_id}/receipt", response_model=OrderOut)
async def upload_receipt(order_id: int, file: UploadFile) -> OrderOut:
    body = await file.read()
    with SessionLocal() as session:
        order = session.get(Order, order_id)
        if order is None:
            raise HTTPException(status_code=404, detail="order not found")
        order.receipt_key = put_receipt(order_id, body)
        session.commit()
        return _to_out(order)
