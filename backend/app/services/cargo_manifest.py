"""货物运单领域服务：关联航次，运单随某航次运输。"""
from __future__ import annotations

from typing import Any

from app.services import weighing
from app.services.base import BaseModuleService
from app.store import store


class CargoManifestService(BaseModuleService):
    MODULE = "cargo_manifest"
    ENTITY = "运单"
    OPERATION_TERM = "签收运单"
    LIST_FIELDS = ["货物品名", "托运重量", "装货港", "卸货港", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["货物品名", "托运重量", "装货港", "卸货港"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"签收运单": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = []

    REF_FIELDS = ["voyage_id"]

    def get_load_plans(self, manifest_id: int) -> list[dict[str, Any]]:
        """获取该运单的配载方案。"""
        return [r for r in store.rows("load_plan") if r.get("cargo_manifest_id") == manifest_id]

    def get_discharges(self, manifest_id: int) -> list[dict[str, Any]]:
        """获取该运单的卸货记录。"""
        return [r for r in store.rows("discharge") if r.get("cargo_manifest_id") == manifest_id]

    def get_cargo_damages(self, manifest_id: int) -> list[dict[str, Any]]:
        """获取该运单的货损记录。"""
        return [r for r in store.rows("cargo_damage") if r.get("cargo_manifest_id") == manifest_id]

    def get_weighing_receipts(self, manifest_id: int) -> list[dict[str, Any]]:
        """获取该运单导入的计重明细（含被拒绝的明细，便于追查）。"""
        items, _ = weighing.list_receipts(manifest_id=manifest_id, page=1, size=1_000_000)
        return items

    def get_reconciliations(self, manifest_id: int) -> list[dict[str, Any]]:
        """获取该运单已签发的称重核销回执。"""
        items, _ = weighing.list_reconciliations(manifest_id=manifest_id, page=1, size=1_000_000)
        return items

    def get_weighing_settlement(
        self, manifest_id: int, *, receiving_unit: str | None = None,
        batch_no: str | None = None,
    ) -> dict[str, Any]:
        """按收货单位/批次核算已交接、待核与剩余待结吨数。"""
        return weighing.settlement_summary(
            manifest_id, receiving_unit=receiving_unit, batch_no=batch_no)
