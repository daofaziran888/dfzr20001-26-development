"""待验封口单路由：空态处置登记、设备补报、替补换箱、双向追溯。

路径统一采用三段式且尾段为字面量，避免被通用资源路由
/api/{module}/{entry_id} 抢先匹配。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query

from app.services import service_for

router = APIRouter(prefix="/api", tags=["待验封口单"])


def _seal_svc():
    svc = service_for("seal_order")
    if svc is None:
        raise HTTPException(status_code=404, detail="待验封口单模块未注册")
    return svc


@router.post("/packing/{packing_id}/seal-exception")
def register_seal_exception(
    packing_id: int,
    box_no: str = Query(...),
    kind: str = Query(...),
    operator: str = Query(default=""),
) -> dict[str, Any]:
    """封口漏测/测得不合格的空态处置：为选定实际箱登记待验封口单。"""
    packing_svc = service_for("packing")
    if packing_svc is None:
        raise HTTPException(status_code=404, detail="包装规格模块未注册")
    entry, message = packing_svc.register_seal_exception(packing_id, box_no, kind, operator)
    if entry is None:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "message": message, "entry": entry}


@router.post("/seal-orders/{order_id}/report-measurement")
def report_measurement(
    order_id: int,
    result: str = Query(...),
    box_no: str = Query(default=""),
    request_id: str = Query(default=""),
) -> dict[str, Any]:
    """设备补报测量结果；重复填写幂等，不额外激活码。"""
    entry, message = _seal_svc().report_measurement(
        order_id, result, box_no or None, request_id)
    if entry is None:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "message": message, "entry": entry}


@router.post("/seal-orders/{order_id}/substitute")
def substitute_box(
    order_id: int,
    new_box_no: str = Query(...),
    operator: str = Query(default=""),
    request_id: str = Query(default=""),
) -> dict[str, Any]:
    """替补换箱：把当前有效箱替换为已验合格的替用箱，历史留痕。"""
    entry, message = _seal_svc().substitute_box(order_id, new_box_no, operator, request_id)
    if entry is None:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "message": message, "entry": entry}


# 注意：/lookup/by-box 必须先于 /{order_id}/history 注册，
# 否则 "lookup" 会被当作 order_id 解析。
@router.get("/seal-orders/lookup/by-box")
def lookup_by_box(
    packing_no: str = Query(...),
    box_no: str = Query(...),
) -> dict[str, Any]:
    """反向追溯：从箱查回涉及的待验封口单与真正启用的箱。"""
    return {"ok": True, **_seal_svc().trace_box_history(packing_no, box_no)}


@router.get("/seal-orders/{order_id}/history")
def seal_history(order_id: int) -> dict[str, Any]:
    """正向追溯：原始漏测 → 替补链 → 当前真正启用的箱与绑定码段。"""
    history = _seal_svc().trace_seal_history(order_id)
    if history is None:
        raise HTTPException(status_code=404, detail=f"待验封口单 {order_id} 不存在")
    return {"ok": True, "history": history}
