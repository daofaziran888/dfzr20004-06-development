"""称重回单导入与运单核销：线下回单、复磅冲销、补签待核、重复修订号与快照复算。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def _manifest(shipped: str = "1000") -> int:
    resp = client.post("/api/cargo_manifest", json={"values": {
        "货物品名": "测试动力煤", "托运重量": shipped, "装货港": "重庆朝天门",
        "卸货港": "武汉阳逻港", "voyage_id": 1,
    }})
    assert resp.status_code == 200 and resp.json()["ok"], resp.text
    return resp.json()["entry"]["id"]


def _import(manifest_id: int, csv_text: str, filename: str = "receipt.csv") -> dict:
    resp = client.post("/api/weighing/receipts/import", json={
        "content": csv_text, "cargo_manifest_id": manifest_id, "filename": filename,
    })
    assert resp.status_code == 200, resp.text
    return resp.json()


def _settlement(manifest_id: int) -> dict:
    resp = client.get(f"/api/weighing/manifest/{manifest_id}/settlement")
    assert resp.status_code == 200, resp.text
    return resp.json()


def _reconcile(manifest_id: int) -> dict:
    resp = client.post(f"/api/weighing/manifest/{manifest_id}/reconcile", json={"operator": "调度A"})
    assert resp.status_code == 200, resp.text
    return resp.json()


# 第一班原称 100 吨；第二班上传更正第一班 20 吨的复磅单，以及还未核对的手签补单 5 吨。
THREE_LINE_CSV = """收货单位,班次,修订号,回单类型,重量,核对状态,批次号
武汉钢铁集团,第一班,1,原称重,100,已核,B-0912
武汉钢铁集团,第二班,1,冲销,20,已核,B-0912
武汉钢铁集团,第二班,1,补签,5,待核,B-0912
"""


def test_receipts_trace_unit_shift_and_revision():
    """每条计重结果都能追到收货单位、班次、修订号，并各自生成卸货单。"""
    manifest_id = _manifest()
    result = _import(manifest_id, THREE_LINE_CSV)
    assert result["ok"] and result["imported_count"] == 3

    lines = result["imported"]
    assert [(line["shift"], line["revision"], line["type"]) for line in lines] == [
        ("第一班", "1", "原称重"),
        ("第二班", "1", "冲销"),
        ("第二班", "1", "补签"),
    ]
    assert all(line["receiving_unit"] == "武汉钢铁集团" for line in lines)
    assert all(line["manifest_id"] == manifest_id for line in lines)

    # 冲销记负数，原称重记正数
    assert [line["signed_weight"] for line in lines] == [100.0, -20.0, 5.0]

    # 每条明细都能按 id 找到对应卸货单
    for line in lines:
        discharge = client.get(f"/api/weighing/receipts/{line['receipt_id']}/discharge").json()
        assert discharge["回单id"] == line["receipt_id"]
        assert discharge["实卸重量"] == line["signed_weight"]
        assert discharge["收货单位"] == "武汉钢铁集团"
        assert discharge["班次"] == line["shift"]
        assert discharge["修订号"] == line["revision"]


def test_pending_weight_not_reconciled():
    """未经核对的 5 吨补签不参与运单核销。"""
    manifest_id = _manifest()
    _import(manifest_id, THREE_LINE_CSV)

    before = _settlement(manifest_id)
    assert before["已核未核销吨数"] == 80.0
    assert before["仍待核吨数"] == 5.0

    result = _reconcile(manifest_id)
    assert result["ok"], result["message"]
    assert result["receipt"]["净核销吨数"] == 80.0
    assert result["receipt"]["原称重吨数"] == 100.0
    assert result["receipt"]["冲销吨数"] == 20.0
    assert result["receipt"]["补签吨数"] == 0.0
    # 待核的 5 吨仍在账上，不因为办过一次核销就被吞掉
    settlement = result["settlement"]
    assert settlement["已交接吨数"] == 80.0
    assert settlement["已核销吨数"] == 80.0
    assert settlement["仍待核吨数"] == 5.0
    assert settlement["剩余待结吨数"] == 920.0

    pending = client.get(
        f"/api/weighing/receipts?manifest_id={manifest_id}&verification_status=待核").json()
    assert pending["total"] == 1
    assert pending["items"][0]["type"] == "补签"


def test_duplicate_shift_revision_reversed_only_once():
    """收货单位重送相同班次和修订号：20 吨复磅只冲销一次，重复明细可查。"""
    manifest_id = _manifest()
    _import(manifest_id, THREE_LINE_CSV, filename="第一次.csv")
    again = _import(manifest_id, THREE_LINE_CSV, filename="重送.csv")
    assert again["ok"] is False
    assert again["imported_count"] == 0
    assert again["rejected_count"] == 3

    rejected = client.get(f"/api/weighing/receipts/rejected?manifest_id={manifest_id}").json()
    assert rejected["total"] == 3
    reversal_rejections = [item for item in rejected["items"] if item["type"] == "冲销"]
    assert len(reversal_rejections) == 1
    assert "重复回单" in reversal_rejections[0]["rejected_reason"]
    assert reversal_rejections[0]["weight"] == 20.0
    assert reversal_rejections[0]["source_file"] == "重送.csv"

    # 冲销只减一次
    settlement = _settlement(manifest_id)
    assert settlement["已交接吨数"] == 80.0

    result = _reconcile(manifest_id)
    assert result["ok"]
    assert result["receipt"]["冲销吨数"] == 20.0
    assert result["receipt"]["净核销吨数"] == 80.0


def test_verify_then_second_reconcile_settles_remaining():
    """复磅确认后再次办理核销：核对已交接和仍待核的吨数。"""
    manifest_id = _manifest()
    _import(manifest_id, THREE_LINE_CSV)

    first = _reconcile(manifest_id)
    assert first["ok"]
    first_receipt_id = first["receipt"]["reconciliation_id"]
    assert first["settlement"]["已交接吨数"] == 80.0
    assert first["settlement"]["仍待核吨数"] == 5.0

    supplement = client.get(
        f"/api/weighing/receipts?manifest_id={manifest_id}&receipt_type=补签").json()["items"][0]
    verified = client.post(f"/api/weighing/receipts/{supplement['receipt_id']}/verify", json={}).json()
    assert verified["ok"], verified["message"]
    assert verified["entry"]["verification_status"] == "已核"

    second = _reconcile(manifest_id)
    assert second["ok"], second["message"]
    assert second["receipt"]["净核销吨数"] == 5.0
    settlement = second["settlement"]
    assert settlement["已交接吨数"] == 85.0
    assert settlement["已核销吨数"] == 85.0
    assert settlement["仍待核吨数"] == 0.0
    assert settlement["剩余待结吨数"] == 915.0

    # 第三班没有新明细，不能凭空再签回执
    third = _reconcile(manifest_id)
    assert third["ok"] is False

    # 第一张回执仍按签发时明细复算，不被后来的补签改变
    snapshot = client.get(f"/api/weighing/reconciliations/{first_receipt_id}").json()
    assert snapshot["recomputed"]["净核销吨数"] == 80.0
    assert snapshot["recomputed"]["补签吨数"] == 0.0
    assert snapshot["totals_match_snapshot"] is True
    assert [detail["班次"] for detail in snapshot["details"]] == ["第一班", "第二班"]
    assert [detail["回单类型"] for detail in snapshot["details"]] == ["原称重", "冲销"]


def test_manifest_references_receipts_and_batches():
    """运单引用收货单位和批次关联的核销回执，并能按明细找到卸货单。"""
    manifest_id = _manifest()
    _import(manifest_id, THREE_LINE_CSV)
    _reconcile(manifest_id)

    settlement = _settlement(manifest_id)
    assert settlement["receiving_units"] == ["武汉钢铁集团"]
    batch = settlement["batches"][0]
    assert batch["批次号"] == "B-0912"
    assert batch["已核净吨数"] == 80.0
    assert batch["已核销吨数"] == 80.0
    assert batch["待核吨数"] == 5.0
    assert len(batch["回执"]) == 1

    check = client.get(f"/api/pipeline/manifest/{manifest_id}/delivery-check").json()
    assert check["weighing"]["delivered_weight"] == 80.0
    assert check["weighing"]["pending_weight"] == 5.0
    assert len(check["weighing"]["reconciliation_receipts"]) == 1

    from app.services.cargo_manifest import CargoManifestService
    service = CargoManifestService()
    receipts = service.get_reconciliations(manifest_id)
    assert len(receipts) == 1
    assert receipts[0]["收货单位"] == "武汉钢铁集团"
    details = service.get_weighing_receipts(manifest_id)
    assert {detail["receipt_id"] for detail in details} >= {
        line["receipt_id"] for line in settlement["明细"]}
    assert all(detail["discharge_id"] for detail in details)


def test_reject_detail_and_recompute_is_pure_snapshot():
    """拒绝的明细不进核销；回执复算只读签发快照。"""
    manifest_id = _manifest()
    _import(manifest_id, THREE_LINE_CSV)
    supplement = client.get(
        f"/api/weighing/receipts?manifest_id={manifest_id}&receipt_type=补签").json()["items"][0]

    rejected = client.post(
        f"/api/weighing/receipts/{supplement['receipt_id']}/reject",
        json={"reason": "手签单字迹不清"}).json()
    assert rejected["ok"]
    assert _settlement(manifest_id)["仍待核吨数"] == 0.0

    result = _reconcile(manifest_id)
    assert result["ok"]
    assert result["receipt"]["净核销吨数"] == 80.0

    # 已签发回执的明细不能再被拒绝
    original = client.get(
        f"/api/weighing/receipts?manifest_id={manifest_id}&receipt_type=原称重").json()["items"][0]
    blocked = client.post(
        f"/api/weighing/receipts/{original['receipt_id']}/reject",
        json={"reason": "改口"}).json()
    assert blocked["ok"] is False

    recompute = client.get(
        f"/api/weighing/reconciliations/{result['receipt']['reconciliation_id']}/recompute").json()
    assert recompute["净核销吨数"] == 80.0
    assert recompute["明细数"] == 2


def test_import_without_manifest_is_rejected():
    """没有运单的回单不能落账，但拒绝原因可查。"""
    result = _import(0, """收货单位,班次,修订号,回单类型,重量
武汉钢铁集团,第一班,1,原称重,100
""")
    # card=0 不是有效运单
    assert result["ok"] is False
    assert result["rejected_count"] == 1
    assert "无法识别运单" in result["rejected"][0]["rejected_reason"]
