"""线下称重回单导入与称重核销。

收货单位在卸货现场手工称重后，往往先在自己系统里出一份回单，再交给调度
补录。这里把回单文件作为一条条*计重结果*导入，并按运单 + 收货单位 + 批次
汇总成称重核销回执。

几个约束：

* 每条计重结果都带收货单位、班次、修订号，可独立追溯；
* 只有核对状态为「已核」的重量才参与运单核销；
* 核销回执是快照：签发后再次读取，只按签发时的明细复算；
* 同一运单、收货单位、班次、修订号、回单类型的回单只接收一次，
  重复送来的明细记入拒绝清单，可在拒绝明细接口中查询；
* 导入、核对、核销共用一把可重入锁，避免同一运单的导入与核销互相穿插。
"""
from __future__ import annotations

import csv
import io
import threading
from datetime import datetime
from typing import Any, Iterable

from app.store import store

RECEIPT_TABLE = "discharge_receipt"
RECONCILIATION_TABLE = "reconcile_receipt"

TYPE_ORIGINAL = "原称重"
TYPE_SUPPLEMENT = "补签"
TYPE_REVERSAL = "冲销"
RECEIPT_TYPES = (TYPE_ORIGINAL, TYPE_SUPPLEMENT, TYPE_REVERSAL)

STATUS_PENDING = "待核"
STATUS_VERIFIED = "已核"
STATUS_REJECTED = "已拒绝"
VERIFY_STATUSES = (STATUS_PENDING, STATUS_VERIFIED, STATUS_REJECTED)

# 同一运单、收货单位、班次、修订号、回单类型只认第一次送来的那张回单。
_DEDUP_FIELDS = ("cargo_manifest_id", "收货单位", "班次", "修订号", "回单类型")

# 导入、核对、拒绝、核销共用一把可重入锁：同一运单的导入与核销请求串行处理，
# 避免刚核对完的明细被另一张并发回执重复纳入，或同一回单被两次冲销。
_operation_lock = threading.RLock()


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _next_id(module: str) -> int:
    rows = store.rows(module)
    return max((int(row.get("id", 0)) for row in rows), default=0) + 1


def _number(prefix: str, value: int, width: int = 4) -> str:
    return f"{prefix}-{value:0{width}d}"


def _as_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or "").strip().lower().replace("吨", "").replace("t", "").replace(",", "")
    if not text:
        return default
    try:
        return float(text)
    except ValueError:
        return default


def _text(value: Any) -> str:
    return str(value if value is not None else "").strip()


def _normalize_type(value: Any) -> str | None:
    text = _text(value)
    if not text:
        return None
    if text in RECEIPT_TYPES:
        return text
    aliases = {
        "原始": TYPE_ORIGINAL,
        "原发": TYPE_ORIGINAL,
        "原单": TYPE_ORIGINAL,
        "初称": TYPE_ORIGINAL,
        "原称": TYPE_ORIGINAL,
        "称重": TYPE_ORIGINAL,
        "normal": TYPE_ORIGINAL,
        "original": TYPE_ORIGINAL,
        "补单": TYPE_SUPPLEMENT,
        "补录": TYPE_SUPPLEMENT,
        "补签单": TYPE_SUPPLEMENT,
        "手签": TYPE_SUPPLEMENT,
        "supplement": TYPE_SUPPLEMENT,
        "追加": TYPE_SUPPLEMENT,
        "复磅": TYPE_REVERSAL,
        "更正": TYPE_REVERSAL,
        "更正单": TYPE_REVERSAL,
        "红冲": TYPE_REVERSAL,
        "reverse": TYPE_REVERSAL,
        "reversal": TYPE_REVERSAL,
    }
    return aliases.get(text) or aliases.get(text.casefold())


def _normalize_verify(value: Any, receipt_type: str) -> str:
    text = _text(value)
    if text in (STATUS_VERIFIED, "已核对", "核对", "确认", "已确认", "verified", "yes", "true"):
        return STATUS_VERIFIED
    if text in (STATUS_PENDING, "未核", "未核对", "pending", "no", "false"):
        return STATUS_PENDING
    if text in (STATUS_REJECTED, "拒绝"):
        return STATUS_REJECTED
    # 没有显式给出时：原称重视为已核，复磅/补签都需要人工核对后才参与核销。
    return STATUS_VERIFIED if receipt_type == TYPE_ORIGINAL else STATUS_PENDING


def _direction(receipt_type: str) -> int:
    return -1 if receipt_type == TYPE_REVERSAL else 1


def _find_manifest(value: Any, fallback_id: int | None) -> dict[str, Any] | None:
    if fallback_id is not None:
        return store.find("cargo_manifest", int(fallback_id))
    text = _text(value)
    if not text:
        return None
    if text.isdigit():
        return store.find("cargo_manifest", int(text))
    for row in store.rows("cargo_manifest"):
        if _text(row.get("登记编号")) == text:
            return row
    return None


def _row_value(row: dict[str, Any], *names: str) -> str:
    for name in names:
        if name in row and _text(row.get(name)):
            return _text(row.get(name))
    # 兼容大小写/空格差异的表头
    normalized = {_text(key).casefold(): value for key, value in row.items()}
    for name in names:
        value = normalized.get(name.casefold())
        if _text(value):
            return _text(value)
    return ""


def _read_csv(content: str) -> list[dict[str, str]]:
    text = content.lstrip("﻿")
    if not text.strip():
        return []
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    reader = csv.DictReader(io.StringIO(text), dialect=dialect)
    if not reader.fieldnames:
        return []
    return [dict(row) for row in reader]


def _rows_from_payload(
    *,
    content: str | None,
    rows: Iterable[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    if rows is not None:
        return [dict(row) for row in rows]
    if content:
        return _read_csv(content)
    return []


def _public_line(row: dict[str, Any]) -> dict[str, Any]:
    """内部中文列名 → 对外的稳定结构（同时保留原始列，便于导出）。"""
    receipt_type = _text(row.get("回单类型"))
    weight = _as_float(row.get("重量"))
    direction = int(row.get("计量方向") or _direction(receipt_type))
    verified = _text(row.get("核对状态")) == STATUS_VERIFIED
    public = dict(row)
    public.update({
        "receipt_id": row.get("id"),
        "receipt_no": row.get("回单编号"),
        "manifest_id": row.get("cargo_manifest_id"),
        "receiving_unit": row.get("收货单位"),
        "port": row.get("卸货港口"),
        "batch_no": row.get("批次号"),
        "shift": row.get("班次"),
        "revision": row.get("修订号"),
        "type": receipt_type,
        "weight": weight,
        "direction": direction,
        "signed_weight": round(weight * direction, 3),
        "verification_status": row.get("核对状态"),
        "verified": verified,
        "rejected_reason": row.get("拒绝原因"),
        "discharge_id": row.get("卸货单id"),
        "reconciliation_id": row.get("核销回执id"),
        "source_file": row.get("来源文件"),
        "line_no": row.get("行号"),
        "imported_at": row.get("导入时间"),
        "verified_at": row.get("核对时间"),
    })
    return public


def _public_receipt(row: dict[str, Any], *, recomputed: dict[str, Any] | None = None) -> dict[str, Any]:
    public = dict(row)
    public.update({
        "reconciliation_id": row.get("id"),
        "reconciliation_no": row.get("回执编号"),
        "manifest_id": row.get("cargo_manifest_id"),
        "receiving_unit": row.get("收货单位"),
        "batch_no": row.get("批次号"),
        "issued_at": row.get("签发时间"),
        "detail_count": row.get("明细数"),
        "original_weight": row.get("原称重吨数"),
        "reversal_weight": row.get("冲销吨数"),
        "supplement_weight": row.get("补签吨数"),
        "net_weight": row.get("净核销吨数"),
        "settled_weight": row.get("已交接累计吨数"),
        "pending_weight": row.get("待核吨数"),
        "pending_net_weight": row.get("待核净吨数"),
        "remaining_weight": row.get("剩余待结吨数"),
        "difference": row.get("结清差额"),
        "details": row.get("明细快照", []),
    })
    if recomputed is not None:
        public["recomputed"] = recomputed
        public["totals_match_snapshot"] = bool(recomputed.get("与签发一致"))
    return public


# ── 卸货单关联 ───────────────────────────────────────────────────────

def _create_discharge(line: dict[str, Any], manifest: dict[str, Any]) -> dict[str, Any]:
    """每条被接收的计重结果落一张卸货单，冲销单记负数，便于净额汇总。"""
    rows = store.rows("discharge")
    entry_id = max((int(row.get("id", 0)) for row in rows), default=0) + 1
    signed = round(_as_float(line.get("重量")) * int(line.get("计量方向") or 1), 3)
    verified = line.get("核对状态") == STATUS_VERIFIED
    entry = {
        "id": entry_id,
        "status": "已确认" if verified else "待确认",
        "pending": not verified,
        "abnormal": False,
        "voyage_id": manifest.get("voyage_id") or line.get("voyage_id"),
        "cargo_manifest_id": manifest.get("id"),
        "回单id": line.get("id"),
        "批次号": line.get("批次号"),
        "班次": line.get("班次"),
        "修订号": line.get("修订号"),
        "回单类型": line.get("回单类型"),
        "卸货港口": line.get("卸货港口") or manifest.get("卸货港", ""),
        "收货单位": line.get("收货单位"),
        "实卸重量": signed,
        "交接时间": line.get("导入时间"),
        "登记编号": _number("DISC", entry_id),
        "负责人": line.get("操作人") or "",
        "生效版本": f"R{line.get('修订号')}",
        "备注说明": (
            f"称重回单{line.get('回单编号')}：{line.get('回单类型')} "
            f"{line.get('重量')}吨（{line.get('班次')}/修订{line.get('修订号')}）"
        ),
    }
    rows.append(entry)
    return entry


def _sync_discharge(line: dict[str, Any]) -> None:
    discharge = store.find("discharge", int(line.get("卸货单id") or 0))
    if discharge is None:
        return
    verified = line.get("核对状态") == STATUS_VERIFIED
    discharge["status"] = "已确认" if verified else "待确认"
    discharge["pending"] = not verified
    discharge["abnormal"] = line.get("核对状态") == STATUS_REJECTED


# ── 回单导入 ─────────────────────────────────────────────────────────

def import_receipts(
    *,
    content: str | None = None,
    rows: Iterable[dict[str, Any]] | None = None,
    filename: str | None = None,
    manifest_id: int | None = None,
    receiving_unit: str | None = None,
    batch_no: str | None = None,
    operator: str | None = None,
) -> dict[str, Any]:
    """导入收货单位线下称重回单。

    行内字段优先，缺省时使用导入参数；运单可以用 id、登记编号或参数指定。
    """
    imported: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    raw_rows = _rows_from_payload(content=content, rows=rows)

    with _operation_lock:
        receipt_rows = store.rows(RECEIPT_TABLE)
        for index, raw in enumerate(raw_rows, start=1):
            manifest = _find_manifest(
                _row_value(raw, "运单id", "cargo_manifest_id", "manifest_id", "运单号", "运单编号", "登记编号"),
                manifest_id,
            )
            line_no = _row_value(raw, "行号", "line_no") or str(index)
            if manifest is None:
                rejected.append(_reject_line(
                    raw, filename, line_no, "无法识别运单：请提供 cargo_manifest_id 或运单登记编号",
                    operator=operator,
                ))
                continue

            unit = _row_value(raw, "收货单位", "receiving_unit", "收货方") or _text(receiving_unit)
            shift = _row_value(raw, "班次", "shift")
            revision = _row_value(raw, "修订号", "revision", "修订")
            receipt_type = _normalize_type(_row_value(raw, "回单类型", "类型", "type"))
            weight = _as_float(_row_value(raw, "重量", "称重重量", "weight", "吨数"))
            batch = _row_value(raw, "批次号", "批次", "batch_no", "batch") or _text(batch_no)
            verification = _normalize_verify(
                _row_value(raw, "核对状态", "核对", "verification_status", "verified"),
                receipt_type or "",
            )

            missing = []
            if not unit:
                missing.append("收货单位")
            if not shift:
                missing.append("班次")
            if not revision:
                missing.append("修订号")
            if receipt_type is None:
                missing.append("回单类型")
            if weight <= 0:
                missing.append("重量")
            if missing:
                rejected.append(_reject_line(
                    raw, filename, line_no,
                    f"缺少或无法识别字段：{'、'.join(missing)}",
                    operator=operator, manifest=manifest, unit=unit, shift=shift,
                    revision=revision, receipt_type=receipt_type or "", weight=weight,
                ))
                continue

            batch = batch or f"BATCH-{int(manifest.get('id', 0)):04d}"
            duplicate = next(
                (
                    row for row in receipt_rows
                    if row.get("核对状态") != STATUS_REJECTED
                    and int(row.get("cargo_manifest_id") or 0) == int(manifest.get("id", 0))
                    and _text(row.get("收货单位")) == unit
                    and _text(row.get("班次")) == shift
                    and _text(row.get("修订号")) == revision
                    and _text(row.get("回单类型")) == receipt_type
                ),
                None,
            )
            if duplicate is not None:
                rejected.append(_reject_line(
                    raw, filename, line_no,
                    f"重复回单：运单{manifest.get('id')} 收货单位{unit} 班次{shift} "
                    f"修订号{revision} 的{receipt_type}已登记（回单{duplicate.get('回单编号')}），拒收",
                    operator=operator, manifest=manifest, unit=unit, shift=shift,
                    revision=revision, receipt_type=receipt_type, weight=weight,
                    duplicate_of=int(duplicate.get("id", 0)),
                    batch=batch,
                ))
                continue

            entry_id = max((int(row.get("id", 0)) for row in receipt_rows), default=0) + 1
            entry = {
                "id": entry_id,
                "status": verification,
                "pending": verification == STATUS_PENDING,
                "abnormal": verification == STATUS_REJECTED,
                "回单编号": _number("RCPT", entry_id),
                "cargo_manifest_id": int(manifest.get("id", 0)),
                "voyage_id": manifest.get("voyage_id"),
                "收货单位": unit,
                "卸货港口": _row_value(raw, "卸货港口", "port") or _text(manifest.get("卸货港")),
                "批次号": batch,
                "班次": shift,
                "修订号": revision,
                "回单类型": receipt_type,
                "重量": round(weight, 3),
                "计量方向": _direction(receipt_type),
                "核对状态": verification,
                "拒绝原因": None,
                "重复回单id": None,
                "来源文件": _text(filename),
                "行号": line_no,
                "导入时间": _now(),
                "核对时间": _now() if verification == STATUS_VERIFIED else None,
                "操作人": _text(operator or _row_value(raw, "负责人", "操作人")),
                "备注说明": _row_value(raw, "备注说明", "备注", "remark"),
                "卸货单id": None,
                "核销回执id": None,
            }
            receipt_rows.append(entry)
            discharge = _create_discharge(entry, manifest)
            entry["卸货单id"] = discharge.get("id")
            imported.append(entry)

    return {
        "ok": bool(imported),
        "message": (
            f"回单导入完成：接收 {len(imported)} 条，拒绝 {len(rejected)} 条"
            if imported else f"回单导入失败：{len(rejected)} 条明细均被拒绝"
        ),
        "source_file": _text(filename),
        "imported_count": len(imported),
        "rejected_count": len(rejected),
        "imported": [_public_line(row) for row in imported],
        "rejected": [_public_line(row) for row in rejected],
    }


def _reject_line(
    raw: dict[str, Any],
    filename: str | None,
    line_no: str,
    reason: str,
    *,
    operator: str | None,
    manifest: dict[str, Any] | None = None,
    unit: str = "",
    shift: str = "",
    revision: str = "",
    receipt_type: str = "",
    weight: float = 0.0,
    duplicate_of: int | None = None,
    batch: str = "",
) -> dict[str, Any]:
    """被拒绝的明细也落库，保留原始行内容与拒绝原因，供后续查询。"""
    rows = store.rows(RECEIPT_TABLE)
    entry_id = max((int(row.get("id", 0)) for row in rows), default=0) + 1
    entry = {
        "id": entry_id,
        "status": STATUS_REJECTED,
        "pending": False,
        "abnormal": True,
        "回单编号": _number("RCPT", entry_id),
        "cargo_manifest_id": int(manifest.get("id", 0)) if manifest else None,
        "voyage_id": manifest.get("voyage_id") if manifest else None,
        "收货单位": unit,
        "卸货港口": _row_value(raw, "卸货港口", "port") or (_text(manifest.get("卸货港")) if manifest else ""),
        "批次号": batch or _row_value(raw, "批次号", "批次", "batch_no", "batch"),
        "班次": shift,
        "修订号": revision,
        "回单类型": receipt_type,
        "重量": round(weight, 3) if weight else 0.0,
        "计量方向": _direction(receipt_type) if receipt_type in RECEIPT_TYPES else 0,
        "核对状态": STATUS_REJECTED,
        "拒绝原因": reason,
        "重复回单id": duplicate_of,
        "来源文件": _text(filename),
        "行号": line_no,
        "导入时间": _now(),
        "核对时间": None,
        "操作人": _text(operator),
        "备注说明": _row_value(raw, "备注说明", "备注", "remark"),
        "原始行": {str(key): value for key, value in raw.items()},
        "卸货单id": None,
        "核销回执id": None,
    }
    rows.append(entry)
    return entry


# ── 核对 / 拒绝 ──────────────────────────────────────────────────────

def verify_receipt(receipt_id: int, *, operator: str | None = None, remark: str | None = None) -> tuple[dict[str, Any] | None, str]:
    row = store.find(RECEIPT_TABLE, receipt_id)
    if row is None:
        return None, f"计重明细 {receipt_id} 不存在"
    with _operation_lock:
        row = store.find(RECEIPT_TABLE, receipt_id)
        if row.get("核对状态") == STATUS_REJECTED:
            return _public_line(row), f"计重明细 {receipt_id} 已拒绝（{row.get('拒绝原因')}），不能核对"
        if row.get("核对状态") == STATUS_VERIFIED:
            return _public_line(row), f"计重明细 {receipt_id} 已核对，无需重复核对"
        row["核对状态"] = STATUS_VERIFIED
        row["status"] = STATUS_VERIFIED
        row["pending"] = False
        row["abnormal"] = False
        row["核对时间"] = _now()
        if operator:
            row["操作人"] = _text(operator)
        if remark:
            row["备注说明"] = _text(remark)
        _sync_discharge(row)
        return _public_line(row), f"计重明细 {receipt_id} 已核对，可参与运单核销"


def reject_receipt(receipt_id: int, *, reason: str, operator: str | None = None) -> tuple[dict[str, Any] | None, str]:
    row = store.find(RECEIPT_TABLE, receipt_id)
    if row is None:
        return None, f"计重明细 {receipt_id} 不存在"
    with _operation_lock:
        row = store.find(RECEIPT_TABLE, receipt_id)
        if row.get("核销回执id"):
            return _public_line(row), "该明细已签发核销回执，不能拒绝"
        row["核对状态"] = STATUS_REJECTED
        row["status"] = STATUS_REJECTED
        row["pending"] = False
        row["abnormal"] = True
        row["拒绝原因"] = _text(reason) or "人工拒绝"
        row["核对时间"] = _now()
        if operator:
            row["操作人"] = _text(operator)
        _sync_discharge(row)
        return _public_line(row), f"计重明细 {receipt_id} 已拒绝"


# ── 查询 ─────────────────────────────────────────────────────────────

def list_receipts(
    *,
    manifest_id: int | None = None,
    receiving_unit: str | None = None,
    batch_no: str | None = None,
    shift: str | None = None,
    revision: str | None = None,
    receipt_type: str | None = None,
    verification_status: str | None = None,
    status: str | None = None,
    source_file: str | None = None,
    include_rejected: bool = True,
    page: int = 1,
    size: int = 50,
) -> tuple[list[dict[str, Any]], int]:
    rows = list(store.rows(RECEIPT_TABLE))
    if not include_rejected:
        rows = [row for row in rows if row.get("核对状态") != STATUS_REJECTED]
    predicates = [
        (manifest_id, lambda row: int(row.get("cargo_manifest_id") or 0) == int(manifest_id)),
        (receiving_unit, lambda row: _text(receiving_unit) in _text(row.get("收货单位"))),
        (batch_no, lambda row: _text(batch_no) in _text(row.get("批次号"))),
        (shift, lambda row: _text(shift) == _text(row.get("班次"))),
        (revision, lambda row: _text(revision) == _text(row.get("修订号"))),
        (receipt_type, lambda row: _text(receipt_type) == _text(row.get("回单类型"))),
        (verification_status or status, lambda row: _text(verification_status or status) == _text(row.get("核对状态"))),
        (source_file, lambda row: _text(source_file) in _text(row.get("来源文件"))),
    ]
    for value, predicate in predicates:
        if value not in (None, ""):
            rows = [row for row in rows if predicate(row)]
    total = len(rows)
    start = (page - 1) * size
    return [_public_line(row) for row in rows[start:start + size]], total


def get_receipt(receipt_id: int) -> dict[str, Any] | None:
    row = store.find(RECEIPT_TABLE, receipt_id)
    return _public_line(row) if row else None


def rejected_details(
    *, manifest_id: int | None = None, source_file: str | None = None,
) -> dict[str, Any]:
    items, _ = list_receipts(
        manifest_id=manifest_id, source_file=source_file,
        verification_status=STATUS_REJECTED, page=1, size=1_000_000,
    )
    return {"total": len(items), "items": items}


def discharge_for_receipt(receipt_id: int) -> dict[str, Any] | None:
    row = store.find(RECEIPT_TABLE, receipt_id)
    if row is None or not row.get("卸货单id"):
        return None
    return store.find("discharge", int(row["卸货单id"]))


# ── 核销 ─────────────────────────────────────────────────────────────

def _snapshot_detail(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "回单id": row.get("id"),
        "回单编号": row.get("回单编号"),
        "收货单位": row.get("收货单位"),
        "批次号": row.get("批次号"),
        "班次": row.get("班次"),
        "修订号": row.get("修订号"),
        "回单类型": row.get("回单类型"),
        "重量": _as_float(row.get("重量")),
        "计量方向": int(row.get("计量方向") or _direction(_text(row.get("回单类型")))),
        "净重量": round(_as_float(row.get("重量")) * int(row.get("计量方向") or 1), 3),
        "核对状态": row.get("核对状态"),
        "卸货单id": row.get("卸货单id"),
        "来源文件": row.get("来源文件"),
        "行号": row.get("行号"),
    }


def recompute_snapshot(details: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """只按快照明细复算，绝不回读当前回单表。"""
    original = reversal = supplement = net = 0.0
    count = 0
    for detail in details:
        count += 1
        receipt_type = _text(detail.get("回单类型") or detail.get("type"))
        weight = _as_float(detail.get("重量", detail.get("weight")))
        direction = int(detail.get("计量方向") or (detail.get("direction") if detail.get("direction") is not None else _direction(receipt_type)))
        if receipt_type == TYPE_ORIGINAL:
            original += weight
        elif receipt_type == TYPE_REVERSAL:
            reversal += weight
        elif receipt_type == TYPE_SUPPLEMENT:
            supplement += weight
        net += weight * direction
    return {
        "原称重吨数": round(original, 3),
        "冲销吨数": round(reversal, 3),
        "补签吨数": round(supplement, 3),
        "净核销吨数": round(net, 3),
        "明细数": count,
    }


def _manifest_lines(manifest_id: int) -> list[dict[str, Any]]:
    return [
        row for row in store.rows(RECEIPT_TABLE)
        if int(row.get("cargo_manifest_id") or 0) == int(manifest_id)
        and row.get("核对状态") != STATUS_REJECTED
    ]


def _weight_totals(rows: Iterable[dict[str, Any]]) -> dict[str, float]:
    original = reversal = supplement = net = 0.0
    for row in rows:
        receipt_type = _text(row.get("回单类型"))
        weight = _as_float(row.get("重量"))
        if receipt_type == TYPE_ORIGINAL:
            original += weight
        elif receipt_type == TYPE_REVERSAL:
            reversal += weight
        elif receipt_type == TYPE_SUPPLEMENT:
            supplement += weight
        net += weight * int(row.get("计量方向") or _direction(receipt_type))
    return {
        "原称重吨数": round(original, 3),
        "冲销吨数": round(reversal, 3),
        "补签吨数": round(supplement, 3),
        "净吨数": round(net, 3),
    }


def _settled_net(manifest_id: int) -> float:
    return round(sum(
        _as_float(row.get("净核销吨数"))
        for row in store.rows(RECONCILIATION_TABLE)
        if int(row.get("cargo_manifest_id") or 0) == int(manifest_id)
        and row.get("状态") != "已作废"
    ), 3)


def settlement_summary(manifest_id: int, *, receiving_unit: str | None = None,
                       batch_no: str | None = None) -> dict[str, Any]:
    """运单视角：收货单位、批次、回执，以及已交接、待核、已核销与剩余吨数。

    这里的吨数一律按*称重回单*口径统计：

    * 已交接吨数 = 已核明细的净吨数（含已核销和已核未核销）；
    * 已核销吨数 = 已签发核销回执覆盖的净吨数；
    * 仍待核吨数 = 尚未核对明细的毛吨数，正向待核量（冲销单也按绝对值计）；
    * 剩余待结吨数 = 托运重量 - 已核销吨数。

    历史卸货单（没有回单 id 的手工登记）单独列出，不混入回单口径。
    """
    manifest = store.find("cargo_manifest", manifest_id)
    if manifest is None:
        return {"found": False, "manifest_id": manifest_id}

    lines = _manifest_lines(manifest_id)
    if receiving_unit:
        lines = [row for row in lines if _text(receiving_unit) == _text(row.get("收货单位"))]
    if batch_no:
        lines = [row for row in lines if _text(batch_no) == _text(row.get("批次号"))]

    verified = [row for row in lines if row.get("核对状态") == STATUS_VERIFIED]
    pending = [row for row in lines if row.get("核对状态") == STATUS_PENDING]
    unreconciled = [row for row in verified if not row.get("核销回执id")]

    verified_totals = _weight_totals(verified)
    pending_totals = _weight_totals(pending)
    unreconciled_totals = _weight_totals(unreconciled)
    reconciled = _settled_net(manifest_id)
    delivered = verified_totals["净吨数"]
    shipped = _as_float(manifest.get("托运重量"))
    pending_gross = round(sum(abs(_as_float(row.get("重量"))) for row in pending), 3)

    legacy_discharges = [
        row for row in store.rows("discharge")
        if int(row.get("cargo_manifest_id") or 0) == int(manifest_id)
        and not row.get("回单id")
    ]

    receipts = [
        _public_receipt(row) for row in store.rows(RECONCILIATION_TABLE)
        if int(row.get("cargo_manifest_id") or 0) == int(manifest_id)
        and row.get("状态") != "已作废"
        and (not receiving_unit or _text(row.get("收货单位")) in ("", receiving_unit))
        and (not batch_no or _text(row.get("批次号")) in ("", batch_no))
    ]

    details = []
    for row in lines:
        public = _public_line(row)
        discharge = store.find("discharge", int(row.get("卸货单id") or 0))
        public["discharge"] = (
            {
                "id": discharge.get("id"),
                "登记编号": discharge.get("登记编号"),
                "实卸重量": discharge.get("实卸重量"),
                "status": discharge.get("status"),
                "收货单位": discharge.get("收货单位"),
                "班次": discharge.get("班次"),
                "修订号": discharge.get("修订号"),
            }
            if discharge else None
        )
        details.append(public)

    batches: dict[str, dict[str, Any]] = {}
    for row in lines:
        key = f"{_text(row.get('收货单位'))}|{_text(row.get('批次号'))}"
        item = batches.setdefault(key, {
            "收货单位": row.get("收货单位"),
            "批次号": row.get("批次号"),
            "已核净吨数": 0.0,
            "已核销吨数": 0.0,
            "待核吨数": 0.0,
            "回执": [],
        })
        if row.get("核对状态") == STATUS_VERIFIED:
            net = round(_as_float(row.get("重量")) * int(row.get("计量方向") or 1), 3)
            item["已核净吨数"] = round(float(item["已核净吨数"]) + net, 3)
            if row.get("核销回执id"):
                item["已核销吨数"] = round(float(item["已核销吨数"]) + net, 3)
        elif row.get("核对状态") == STATUS_PENDING:
            item["待核吨数"] = round(float(item["待核吨数"]) + abs(_as_float(row.get("重量"))), 3)
    for receipt in receipts:
        key = f"{_text(receipt.get('收货单位'))}|{_text(receipt.get('批次号'))}"
        if key in batches:
            batches[key]["回执"].append(receipt.get("回执编号"))

    return {
        "found": True,
        "manifest_id": manifest_id,
        "voyage_id": manifest.get("voyage_id"),
        "goods": manifest.get("货物品名"),
        "shipped_weight": shipped,
        "receiving_units": sorted({_text(row.get("收货单位")) for row in lines}),
        "batches": list(batches.values()),
        "已交接吨数": delivered,
        "已核销吨数": reconciled,
        "仍待核吨数": pending_gross,
        "待核净吨数": pending_totals["净吨数"],
        "待核明细数": len(pending),
        "已核未核销吨数": unreconciled_totals["净吨数"],
        "剩余待结吨数": round(max(shipped - reconciled, 0), 3),
        "结清差额": round(shipped - reconciled, 3),
        "历史卸货记录吨数": round(sum(_as_float(row.get("实卸重量")) for row in legacy_discharges), 3),
        "核销回执": receipts,
        "明细": details,
        "receipts": receipts,
        "details": details,
        # 英文别名，方便前端/外部系统直接取用
        "delivered_weight": delivered,
        "settled_weight": reconciled,
        "pending_weight": pending_gross,
        "pending_net_weight": pending_totals["净吨数"],
        "verified_unreconciled_weight": unreconciled_totals["净吨数"],
        "remaining_weight": round(max(shipped - reconciled, 0), 3),
        "difference": round(shipped - reconciled, 3),
        "legacy_discharged_weight": round(
            sum(_as_float(row.get("实卸重量")) for row in legacy_discharges), 3),
    }


def reconcile(
    manifest_id: int,
    *,
    receiving_unit: str | None = None,
    batch_no: str | None = None,
    operator: str | None = None,
    remark: str | None = None,
) -> dict[str, Any]:
    """把当前所有「已核但尚未核销」的明细签发一张称重核销回执。"""
    manifest = store.find("cargo_manifest", manifest_id)
    if manifest is None:
        return {"ok": False, "message": f"运单 {manifest_id} 不存在", "settlement": None}

    with _operation_lock:
        eligible = [
            row for row in _manifest_lines(manifest_id)
            if row.get("核对状态") == STATUS_VERIFIED
            and not row.get("核销回执id")
            and (not receiving_unit or _text(row.get("收货单位")) == _text(receiving_unit))
            and (not batch_no or _text(row.get("批次号")) == _text(batch_no))
        ]
        if not eligible:
            summary = settlement_summary(manifest_id, receiving_unit=receiving_unit, batch_no=batch_no)
            return {
                "ok": False,
                "message": "没有可核销的已核对明细；未经核对的重量不参与运单核销",
                "settlement": summary,
            }

        detail_snapshot = [_snapshot_detail(row) for row in eligible]
        recomputed = recompute_snapshot(detail_snapshot)
        receipt_id = _next_id(RECONCILIATION_TABLE)
        units = sorted({_text(row.get("收货单位")) for row in eligible})
        batches = sorted({_text(row.get("批次号")) for row in eligible})
        shipped = _as_float(manifest.get("托运重量"))

        # 先标记明细，避免并发核销重复纳入（锁内完成）。
        for row in eligible:
            row["核销回执id"] = receipt_id
            row["核销时间"] = _now()

        settled_before = _settled_net(manifest_id)
        settled_after = round(settled_before + recomputed["净核销吨数"], 3)
        delivered_after = _weight_totals([
            row for row in _manifest_lines(manifest_id)
            if row.get("核对状态") == STATUS_VERIFIED
            and (not receiving_unit or _text(row.get("收货单位")) == _text(receiving_unit))
            and (not batch_no or _text(row.get("批次号")) == _text(batch_no))
        ])["净吨数"]

        pending = [
            row for row in _manifest_lines(manifest_id)
            if row.get("核对状态") == STATUS_PENDING
            and (not receiving_unit or _text(row.get("收货单位")) == _text(receiving_unit))
            and (not batch_no or _text(row.get("批次号")) == _text(batch_no))
        ]
        pending_totals = _weight_totals(pending)

        receipt = {
            "id": receipt_id,
            "status": "已核销",
            "pending": False,
            "abnormal": False,
            "回执编号": _number("WR", receipt_id),
            "cargo_manifest_id": manifest_id,
            "voyage_id": manifest.get("voyage_id"),
            "收货单位": "、".join(units),
            "批次号": "、".join(batches),
            "状态": "已核销",
            "托运重量": shipped,
            "明细快照": detail_snapshot,
            "明细数": len(detail_snapshot),
            "原称重吨数": recomputed["原称重吨数"],
            "冲销吨数": recomputed["冲销吨数"],
            "补签吨数": recomputed["补签吨数"],
            "净核销吨数": recomputed["净核销吨数"],
            "已交接累计吨数": delivered_after,
            "已核销累计吨数": settled_after,
            "仍待核吨数": round(sum(abs(_as_float(row.get("重量"))) for row in pending), 3),
            "待核净吨数": pending_totals["净吨数"],
            "已核未核销吨数": 0.0,
            "剩余待结吨数": round(max(shipped - settled_after, 0), 3),
            "结清差额": round(shipped - settled_after, 3),
            "签发时间": _now(),
            "操作人": _text(operator),
            "备注说明": _text(remark),
        }
        store.rows(RECONCILIATION_TABLE).append(receipt)

        summary = settlement_summary(manifest_id, receiving_unit=receiving_unit, batch_no=batch_no)
        return {
            "ok": True,
            "message": (
                f"称重核销回执 {receipt['回执编号']} 已签发："
                f"净核销 {receipt['净核销吨数']} 吨，已核销累计 {settled_after} 吨，"
                f"仍待核 {receipt['仍待核吨数']} 吨"
            ),
            "receipt": _public_receipt(receipt),
            "settlement": summary,
        }


def list_reconciliations(
    *, manifest_id: int | None = None, receiving_unit: str | None = None,
    batch_no: str | None = None, page: int = 1, size: int = 50,
) -> tuple[list[dict[str, Any]], int]:
    rows = list(store.rows(RECONCILIATION_TABLE))
    if manifest_id is not None:
        rows = [row for row in rows if int(row.get("cargo_manifest_id") or 0) == int(manifest_id)]
    if receiving_unit:
        rows = [row for row in rows if receiving_unit in _text(row.get("收货单位"))]
    if batch_no:
        rows = [row for row in rows if batch_no in _text(row.get("批次号"))]
    total = len(rows)
    start = (page - 1) * size
    return [_public_receipt(row) for row in rows[start:start + size]], total


def get_reconciliation(reconciliation_id: int) -> dict[str, Any] | None:
    row = store.find(RECONCILIATION_TABLE, reconciliation_id)
    if row is None:
        return None
    recomputed = recompute_snapshot(row.get("明细快照", []))
    recomputed["与签发一致"] = (
        recomputed["原称重吨数"] == _as_float(row.get("原称重吨数"))
        and recomputed["冲销吨数"] == _as_float(row.get("冲销吨数"))
        and recomputed["补签吨数"] == _as_float(row.get("补签吨数"))
        and recomputed["净核销吨数"] == _as_float(row.get("净核销吨数"))
    )
    recomputed["签发时净核销吨数"] = row.get("净核销吨数")
    return _public_receipt(row, recomputed=recomputed)


def recompute_reconciliation(reconciliation_id: int) -> dict[str, Any] | None:
    return get_reconciliation(reconciliation_id)
