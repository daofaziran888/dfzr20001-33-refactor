"""发运核对与失败回执路由：只读核对、回执查询、续办、撤下。

动作类资源接口仍走统一 /api/shipment/{id}/actions；本路由只承载回执生命周期
与发运页只读核对，输入输出沿用 {ok, message, ...} 约定。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from app.services import service_for

router = APIRouter(prefix="/api/shipment", tags=["发运核对与失败回执"])


def _service():
    return service_for("shipment")


@router.get("/{entry_id}/precheck")
def precheck_shipment(entry_id: int) -> dict:
    """发运页只读核对：结论与实际确认同源，不改动发运单状态。"""
    result = _service().precheck_shipment(entry_id)
    result["ok"] = bool(result.get("ok"))
    return result


@router.get("/receipts/list")
def list_receipts(
    shipment_id: int | None = Query(default=None),
    status: str | None = Query(default=None),
) -> dict:
    """查询发运失败回执；已撤下回执仍可查旧拒绝原因。"""
    items = _service().list_receipts(shipment_id, status)
    return {"ok": True, "items": items, "total": len(items)}


@router.get("/receipts/{receipt_id}")
def get_receipt(receipt_id: int) -> dict:
    """查看单张失败回执（撤下后仍可查旧拒绝）。"""
    receipt = _service().get_receipt(receipt_id)
    if receipt is None:
        raise HTTPException(status_code=404, detail=f"发运失败回执 {receipt_id} 不存在")
    return {"ok": True, "receipt": receipt}


@router.post("/receipts/{receipt_id}/resume")
def resume_receipt(receipt_id: int) -> dict:
    """从失败回执继续核对：重新取齐当前批次冻结证据后再确认。"""
    entry, message = _service().resume_receipt(receipt_id)
    if entry is None:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "message": message, "entry": entry}


@router.post("/receipts/{receipt_id}/withdraw")
def withdraw_receipt(receipt_id: int) -> dict:
    """撤下待续办回执；已经确认的发运不参与撤下。"""
    receipt, message = _service().withdraw_receipt(receipt_id)
    if receipt is None:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "message": message, "receipt": receipt}
