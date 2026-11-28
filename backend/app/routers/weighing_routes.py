"""称重回单导入与核销路由：卸货交接模块的线下回单入口。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, HTTPException, Query, Request

from app.services import weighing

router = APIRouter(prefix="/api/weighing", tags=["称重核销"])


@router.post("/receipts/import")
def import_receipts(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """导入收货单位线下称重回单（CSV 文本或已解析的行）。"""
    content = payload.get("content")
    rows = payload.get("rows")
    if not content and not rows:
        raise HTTPException(status_code=400, detail="请提供回单文件内容 content 或已解析的 rows")
    manifest_id = payload.get("cargo_manifest_id") or payload.get("manifest_id")
    return weighing.import_receipts(
        content=content,
        rows=rows,
        filename=payload.get("filename"),
        manifest_id=int(manifest_id) if manifest_id not in (None, "") else None,
        receiving_unit=payload.get("收货单位") or payload.get("receiving_unit"),
        batch_no=payload.get("批次号") or payload.get("batch_no"),
        operator=payload.get("operator"),
    )


@router.post("/receipts/import-file")
async def import_receipt_file(
    request: Request,
    filename: str | None = Query(default=None),
    manifest_id: int | None = Query(default=None),
    receiving_unit: str | None = Query(default=None),
    batch_no: str | None = Query(default=None),
    operator: str | None = Query(default=None),
) -> dict[str, Any]:
    """直接上传回单文件正文（text/csv），免 multipart 依赖。

    例：curl --data-binary @回单.csv \\
        'http://127.0.0.1:8000/api/weighing/receipts/import-file?manifest_id=1'
    """
    raw = await request.body()
    try:
        content = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        content = raw.decode("gb18030", errors="replace")
    if not content.strip():
        raise HTTPException(status_code=400, detail="回单文件为空")
    return weighing.import_receipts(
        content=content, filename=filename, manifest_id=manifest_id,
        receiving_unit=receiving_unit, batch_no=batch_no, operator=operator,
    )


@router.get("/receipts")
def list_receipts(
    manifest_id: int | None = Query(default=None),
    receiving_unit: str | None = Query(default=None),
    batch_no: str | None = Query(default=None),
    shift: str | None = Query(default=None),
    revision: str | None = Query(default=None),
    receipt_type: str | None = Query(default=None),
    verification_status: str | None = Query(default=None),
    source_file: str | None = Query(default=None),
    include_rejected: bool = Query(default=True),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=50, ge=1, le=1000),
) -> dict[str, Any]:
    items, total = weighing.list_receipts(
        manifest_id=manifest_id, receiving_unit=receiving_unit, batch_no=batch_no,
        shift=shift, revision=revision, receipt_type=receipt_type,
        verification_status=verification_status, source_file=source_file,
        include_rejected=include_rejected, page=page, size=size,
    )
    return {"items": items, "total": total, "page": page, "size": size}


@router.get("/receipts/rejected")
def rejected_receipts(
    manifest_id: int | None = Query(default=None),
    source_file: str | None = Query(default=None),
) -> dict[str, Any]:
    """被拒绝的回单明细：重复修订号、字段缺失等都在这里可查。"""
    return weighing.rejected_details(manifest_id=manifest_id, source_file=source_file)


@router.get("/receipts/{receipt_id}")
def get_receipt(receipt_id: int) -> dict[str, Any]:
    entry = weighing.get_receipt(receipt_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"计重明细 {receipt_id} 不存在")
    return entry


@router.post("/receipts/{receipt_id}/verify")
def verify_receipt(receipt_id: int, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    entry, message = weighing.verify_receipt(
        receipt_id, operator=payload.get("operator"), remark=payload.get("remark"))
    if entry is None:
        raise HTTPException(status_code=404, detail=message)
    return {"ok": entry.get("verification_status") == weighing.STATUS_VERIFIED, "message": message, "entry": entry}


@router.post("/receipts/{receipt_id}/reject")
def reject_receipt(receipt_id: int, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    entry, message = weighing.reject_receipt(
        receipt_id, reason=str(payload.get("reason") or "人工拒绝"), operator=payload.get("operator"))
    if entry is None:
        raise HTTPException(status_code=404, detail=message)
    return {"ok": entry.get("verification_status") == weighing.STATUS_REJECTED, "message": message, "entry": entry}


@router.get("/receipts/{receipt_id}/discharge")
def receipt_discharge(receipt_id: int) -> dict[str, Any]:
    """按计重明细找到对应的卸货单。"""
    discharge = weighing.discharge_for_receipt(receipt_id)
    if discharge is None:
        raise HTTPException(status_code=404, detail=f"计重明细 {receipt_id} 尚未生成卸货单")
    return discharge


@router.get("/manifest/{manifest_id}/settlement")
def manifest_settlement(
    manifest_id: int,
    receiving_unit: str | None = Query(default=None),
    batch_no: str | None = Query(default=None),
) -> dict[str, Any]:
    """运单视角：关联收货单位、批次、核销回执，以及已交接/待核/剩余吨数。"""
    return weighing.settlement_summary(
        manifest_id, receiving_unit=receiving_unit, batch_no=batch_no)


@router.post("/manifest/{manifest_id}/reconcile")
def reconcile_manifest(manifest_id: int, payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """办理一次运单核销：只纳入已核对且未核销的明细。"""
    return weighing.reconcile(
        manifest_id,
        receiving_unit=payload.get("收货单位") or payload.get("receiving_unit"),
        batch_no=payload.get("批次号") or payload.get("batch_no"),
        operator=payload.get("operator"),
        remark=payload.get("remark"),
    )


@router.get("/manifest/{manifest_id}/reconciliations")
def list_reconciliations(
    manifest_id: int,
    receiving_unit: str | None = Query(default=None),
    batch_no: str | None = Query(default=None),
) -> dict[str, Any]:
    items, total = weighing.list_reconciliations(
        manifest_id=manifest_id, receiving_unit=receiving_unit, batch_no=batch_no)
    return {"items": items, "total": total}


@router.get("/reconciliations/{reconciliation_id}")
def get_reconciliation(reconciliation_id: int) -> dict[str, Any]:
    entry = weighing.get_reconciliation(reconciliation_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"核销回执 {reconciliation_id} 不存在")
    return entry


@router.get("/reconciliations/{reconciliation_id}/recompute")
def recompute_reconciliation(reconciliation_id: int) -> dict[str, Any]:
    """按签发时的称重明细快照复算，不受后续核对/导入影响。"""
    entry = weighing.get_reconciliation(reconciliation_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"核销回执 {reconciliation_id} 不存在")
    return entry["recomputed"]
