"""隔离放行流转的 HTTP 入口：放行、续办、延期与按隔离编号回查。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.services import release_flow
from app.store import store

router = APIRouter(prefix="/api/quarantine", tags=["隔离"])


class ReleaseRequest(BaseModel):
    """人工放行请求：拒绝原因与当前正文必须与隔离记录逐项一致。"""

    拒绝原因: str = Field(min_length=1)
    放行正文: str = Field(min_length=1)
    放行人: str | None = None
    登记编号: str | None = None
    附注: str | None = None
    入队中断: int = Field(default=0, ge=0, le=100)


class AcceptRequest(BaseModel):
    """续办/重复受理：只认放行单号，正文取放行单上留存的那一份。"""

    放行单号: int | None = Field(default=None, ge=1)
    入队中断: int = Field(default=0, ge=0, le=100)


class ExtendRequest(BaseModel):
    处置时限: str | None = None
    入队中断: int = Field(default=0, ge=0, le=100)


class FlowResult(BaseModel):
    ok: bool
    message: str
    entry: dict[str, Any] | None = None
    隔离: dict[str, Any] | None = None
    放行单: dict[str, Any] | None = None
    投递: dict[str, Any] | None = None


def _result(code: int, payload: dict[str, Any]) -> FlowResult:
    return FlowResult(
        ok=payload.get("ok", code < 400),
        message=payload.get("message", ""),
        entry=payload.get("隔离") or payload.get("放行单"),
        隔离=payload.get("隔离"),
        放行单=payload.get("放行单"),
        投递=payload.get("投递"),
    )


@router.post("/{entry_id}/release", response_model=FlowResult)
def release(entry_id: int, payload: ReleaseRequest) -> FlowResult:
    """登记人工放行并交投递受理；核验不通过只保留待处置。"""
    code, result = release_flow.release(
        entry_id, payload.model_dump(exclude_none=True), queue_faults=payload.入队中断
    )
    return _result(code, result)


@router.post("/{entry_id}/extend", response_model=FlowResult)
def extend(entry_id: int, payload: ExtendRequest) -> FlowResult:
    code, result = release_flow.extend(
        entry_id, new_deadline=payload.处置时限, queue_faults=payload.入队中断
    )
    return _result(code, result)


@router.get("/{entry_id}/trace")
def trace(entry_id: int) -> dict[str, Any]:
    """按隔离编号回查当前去向、放行单、投递与原拒绝原因。"""
    result = release_flow.trace(entry_id)
    if result is None:
        raise HTTPException(404, f"隔离记录 {entry_id} 不存在或已归档")
    return result


@router.get("/{entry_id}/todo")
def todo(entry_id: int) -> dict[str, Any]:
    """待办口径：延期后的处理资格与已经接单的责任分开返回。"""
    entry = store.find(release_flow.QUARANTINE, entry_id)
    if entry is None:
        raise HTTPException(404, f"隔离记录 {entry_id} 不存在或已归档")
    return release_flow.todo(entry)


release_router = APIRouter(prefix="/api/release", tags=["隔离放行单"])

ROUTERS = [router, release_router]


@release_router.get("/{order_id}/trace")
def order_trace(order_id: int) -> dict[str, Any]:
    order = store.find(release_flow.RELEASE, order_id)
    if order is None:
        raise HTTPException(404, f"隔离放行单 {order_id} 不存在或已归档")
    return dict(
        放行单=order,
        投递=release_flow._delivery(order),
        拒绝说明=order.get("拒绝说明") or order.get("首次拒绝说明") or "",
        原拒绝原因=order.get("拒绝原因"),
    )


@release_router.post("/{order_id}/accept", response_model=FlowResult)
def accept(order_id: int, payload: AcceptRequest) -> FlowResult:
    """投递受理核销放行单；入队失败后值班人用同一张放行单继续。"""
    code, result = release_flow.accept(order_id, queue_faults=payload.入队中断)
    return _result(code, result)


@release_router.get("/pending")
def pending() -> list[dict[str, Any]]:
    """待受理的放行单，值班人可按同一张单续办。"""
    return release_flow.pending_orders()


@release_router.get("/{order_id}")
def order_detail(order_id: int) -> dict[str, Any]:
    order = store.find(release_flow.RELEASE, order_id)
    if order is None:
        raise HTTPException(404, f"隔离放行单 {order_id} 不存在或已归档")
    return order
