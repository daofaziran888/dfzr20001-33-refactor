"""发运交接领域服务：确认发运信息，校验收货方与物流信息完整性，关联溯源码段。

冻结核对统一走 app.services.freeze_guard：发运确认与工序追溯读取同一份
冻结状态/原因证据，确认期间若有新一期冻结到达会重新取齐证据，绝不把另一期
冻结的理由拼进本次结论。

发运失败回执（receipt）生命周期：
- 确认发运被业务规则拒绝时，登记一张「待续办」回执，保存当时拒绝原因与冻结期次；
- 续办只重新核对当前批次的最新冻结证据，不缓存旧理由；已处于冻结的批仍会被拒绝；
- 回执可撤下；撤下后原入口只允许查看旧拒绝，不能再次提交本次发运操作；
- 已经确认的发运不参与撤下，已确认发运的续办直接幂等返回成功。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.services import freeze_guard
from app.store import store


class ShipmentService(BaseModuleService):
    MODULE = "shipment"
    ENTITY = "发运单"
    OPERATION_TERM = "确认发运"
    LIST_FIELDS = ["收货方", "物流单号", "发运日期", "承运单位", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["收货方", "物流单号", "发运日期", "承运单位"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认发运": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = []

    def validate_entry(self, values: dict[str, Any]) -> list[str]:
        errors = []
        tracking_no = str(values.get("物流单号", "")).strip()
        if tracking_no:
            existing = [r for r in store.rows(self.MODULE)
                        if r.get("物流单号") == tracking_no and r.get("status") == "已确认"]
            if existing:
                errors.append(f"物流单号 {tracking_no} 已有已确认发运记录")
        return errors

    # ── 发运前置核对（查询与确认共用，保证两边结论同源）──

    def check_shipment_readiness(self, entry: dict[str, Any]) -> tuple[bool, str | None]:
        """核对一张发运单当前是否允许确认，返回 (通过, 拒绝原因)。

        纯读取不改动任何状态；查询页与实际确认调用同一份逻辑。
        """
        batch_no = entry.get("批次号", "")
        if not batch_no:
            return True, None

        # 检测报告门禁
        all_testing = [r for r in store.rows("testing") if r.get("status") == "已确认"]
        if not all_testing:
            return False, "缺少已签收的检测报告，不允许确认发运"

        # 认证资质门禁（有效期检查）
        all_cert = [r for r in store.rows("certification") if r.get("status") == "已确认"]
        valid_cert = False
        for c in all_cert:
            try:
                expiry = str(c.get("有效期至", ""))[:10]
                if datetime.strptime(expiry, "%Y-%m-%d") >= datetime.now():
                    valid_cert = True
                    break
            except ValueError:
                continue
        if not valid_cert:
            return False, "缺少有效期内的认证资质证书，不允许确认发运"

        # 溯源码段已激活
        trace_codes = [r for r in store.rows("trace_code") if r.get("status") == "已确认"]
        if not trace_codes:
            return False, "缺少已激活的溯源码段，不允许确认发运"

        # 包装已确认
        lineage = store.get_batch_lineage_nodes(batch_no)
        for n in lineage:
            if n["module"] == "packing":
                pack_entry = store.find("packing", n["entry_id"])
                if pack_entry and pack_entry.get("status") != "已确认":
                    return False, "该批次的包装规格尚未确认，请先确认包装后再发运"

        # 冻结检查：整条血缘的状态与原因来自同一份证据，
        # 核对期间若有新冻结写入，guard_lineage 会自动重新取齐后再下结论
        ok, reject_msg, _ = freeze_guard.guard_lineage(
            lineage, reject_template="批次中存在冻结记录（{reason}），不允许发运")
        if not ok:
            return False, reject_msg
        return True, None

    def on_confirm(self, entry: dict[str, Any], action: str) -> tuple[bool, str | None]:
        """发运确认前必须经过门禁。"""
        if action == "确认发运":
            return self.check_shipment_readiness(entry)
        return True, None

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        """通用动作入口：被撤下回执对应的发运单，原入口不能再次提交本次操作。"""
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"

        if action == "确认发运":
            withdrawn = store.list_shipment_receipts(
                shipment_entry_id=entry_id, status="已撤下")
            if withdrawn:
                latest = withdrawn[-1]
                return None, (
                    f"该发运失败回执已撤下，只能查看旧拒绝原因"
                    f"（{latest.get('reject_reason', '未知')}），不能再次提交确认发运"
                )

        entry_out, message = super().run_action(entry_id, action)

        # 确认发运被拒：登记失败回执，供后续续办或撤下（输入输出仍与旧接口一致）
        if action == "确认发运" and entry_out is None:
            self._record_failure_receipt(entry, message)
        return entry_out, message

    def _record_failure_receipt(self, entry: dict[str, Any], reject_reason: str) -> dict[str, Any]:
        return store.create_shipment_receipt(
            shipment_entry_id=int(entry["id"]),
            batch_no=str(entry.get("批次号", "")),
            reject_reason=reject_reason,
            generation=store.current_freeze_generation(),
        )

    # ── 发运核对页（查询侧，只读，保留旧兼容结论）──

    def precheck_shipment(self, entry_id: int) -> dict[str, Any]:
        """发运页核对：只读返回当前是否可发运及拒绝原因，不改动发运单状态。

        与实际确认共用 check_shipment_readiness，因此查询结论与确认结论同源；
        原因取证故障时核对失败，但不产生回执（回执只在实际确认被拒时生成）。
        """
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return {
                "ok": False,
                "shipment_id": entry_id,
                "shipment_status": None,
                "message": f"{self.ENTITY} {entry_id} 不存在或已归档",
                "frozen_generation": store.current_freeze_generation(),
            }
        ok, reason = self.check_shipment_readiness(entry)
        return {
            "ok": ok,
            "shipment_id": entry_id,
            "shipment_status": entry.get("status", ""),
            "batch_no": entry.get("批次号", ""),
            "message": "可以确认发运" if ok else reason,
            "frozen_generation": store.current_freeze_generation(),
        }

    # ── 失败回执：续办 / 撤下 / 查询 ──

    def resume_receipt(self, receipt_id: int) -> tuple[dict[str, Any] | None, str]:
        """从失败回执继续核对：从当前批次重新取齐冻结证据后再尝试确认。"""
        receipt = store.get_shipment_receipt(receipt_id)
        if receipt is None:
            return None, f"发运失败回执 {receipt_id} 不存在"
        if receipt["status"] == "已撤下":
            return None, "发运失败回执已撤下，不能续办；原入口仅可查看旧拒绝原因"
        if receipt["status"] == "已确认":
            return None, "该发运已确认，回执已办结，无需续办"

        entry = store.find(self.MODULE, receipt["shipment_id"])
        if entry is None:
            return None, f"{self.ENTITY} {receipt['shipment_id']} 不存在或已归档"

        # 已经确认的发运：幂等办结，不允许再被失败/撤下流程影响
        if entry.get("status") == "已确认":
            store.update_shipment_receipt(
                receipt_id, status="已确认",
                resolved_reason="发运单已确认，回执自动办结")
            return entry, "发运单已确认，回执已办结"

        # 续办不使用回执里缓存的旧拒绝原因，而是对当前批次重新核对
        ok, reason = self.check_shipment_readiness(entry)
        if not ok:
            # 失败重交：批仍处于冻结（或其他门禁未过）时不能确认，回执保持待续办
            store.update_shipment_receipt(
                receipt_id,
                reject_reason=reason,
                frozen_generation=store.current_freeze_generation())
            return None, f"续办核对未通过：{reason}"

        # 核对通过，执行与原「确认发运」完全一致的状态流转
        target = self.ACTION_RULES["确认发运"]
        current = entry.get("status", "")
        entry["status"] = target
        entry["pending"] = target != self.STATUS_ORDER[-1]
        store.log_event(self.MODULE, int(entry["id"]), "确认发运",
                        {"from": current, "to": target, "via_receipt": receipt_id})
        store.update_shipment_receipt(
            receipt_id, status="已确认",
            resolved_reason="续办核对通过，发运已确认")
        return entry, f"{self.ENTITY}已确认（续办回执#{receipt_id}）"

    def withdraw_receipt(self, receipt_id: int) -> tuple[dict[str, Any] | None, str]:
        """撤下待续办的失败回执。已经确认的发运不参与撤下。"""
        receipt = store.get_shipment_receipt(receipt_id)
        if receipt is None:
            return None, f"发运失败回执 {receipt_id} 不存在"
        if receipt["status"] == "已撤下":
            return None, "发运失败回执已撤下，无需重复操作"
        if receipt["status"] == "已确认":
            return None, "已经确认的发运不参与撤下"

        entry = store.find(self.MODULE, receipt["shipment_id"])
        if entry is not None and entry.get("status") == "已确认":
            return None, "已经确认的发运不参与撤下"

        updated = store.update_shipment_receipt(receipt_id, status="已撤下")
        store.log_event("shipment", receipt["shipment_id"], "撤下回执",
                        {"receipt_id": receipt_id})
        return updated, f"发运失败回执 {receipt_id} 已撤下"

    def list_receipts(self, shipment_entry_id: int | None = None,
                      status: str | None = None) -> list[dict[str, Any]]:
        """查询失败回执（含已撤下回执的旧拒绝原因，始终可读）。"""
        return store.list_shipment_receipts(shipment_entry_id, status)

    def get_receipt(self, receipt_id: int) -> dict[str, Any] | None:
        return store.get_shipment_receipt(receipt_id)

    # ── 既有查询能力（保持不变）──

    def get_shipped_batches(self) -> list[dict[str, Any]]:
        """获取已发运的批次清单。"""
        return [r for r in store.rows(self.MODULE) if r.get("status") == "已确认"]

    def get_trace_codes_for_shipment(self, shipment_entry_id: int) -> list[dict[str, Any]]:
        """获取关联到发运单的溯源码段。"""
        return [r for r in store.rows("trace_code") if r.get("shipment_id") == shipment_entry_id]

    def get_shipment_lineage(self, shipment_entry_id: int) -> list[dict[str, Any]]:
        """获取发运单关联的完整批次追溯链。"""
        entry = store.find(self.MODULE, shipment_entry_id)
        if entry is None:
            return []
        batch_no = entry.get("批次号", "")
        if not batch_no:
            return []
        lineage = store.get_lineage(batch_no)
        result = []
        for node in lineage:
            row = store.find(node["module"], node["entry_id"])
            if row:
                result.append({
                    "module": node["module"],
                    "entry_id": node["entry_id"],
                    "status": row.get("status", ""),
                    "data": dict(row),
                })
        return result
