"""Order query building, shared by the API (count + small path) and the worker."""

from datetime import datetime
from typing import Any

from sqlalchemy import Select, func, select

from app.models import Order

HEADERS = ["id", "customer", "amount", "status", "created_at"]


def _where(stmt: Select, filters: dict[str, Any]) -> Select:
    if filters.get("date_from"):
        stmt = stmt.where(Order.created_at >= datetime.fromisoformat(filters["date_from"]))
    if filters.get("date_to"):
        stmt = stmt.where(Order.created_at <= datetime.fromisoformat(filters["date_to"]))
    if filters.get("status"):
        stmt = stmt.where(Order.status.in_(filters["status"]))
    return stmt


def build_orders_query(filters: dict[str, Any]) -> Select:
    stmt = select(Order.id, Order.customer, Order.amount, Order.status, Order.created_at)
    return _where(stmt, filters).order_by(Order.id)


def build_count_query(filters: dict[str, Any]) -> Select:
    return _where(select(func.count()).select_from(Order), filters)
