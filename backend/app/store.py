"""内存数据仓库：支持批次血缘、事件日志、状态冻结与幂等校验。

真实项目里这里会换成数据库访问层；当前实现只依赖标准库，保证克隆下来就能起。
"""
from __future__ import annotations

import copy
import time
from typing import Any

from app.seed import SEED_ROWS


class Store:
    def __init__(self) -> None:
        self._tables: dict[str, list[dict[str, Any]]] = {
            name: [dict(row) for row in rows] for name, rows in SEED_ROWS.items()
        }
        # 批次号 -> 跨模块记录引用列表，每项 {"module": str, "entry_id": int}
        self._lineage: dict[str, list[dict[str, Any]]] = {}
        # 事件日志：每项 {"ts": float, "module": str, "entry_id": int, "action": str, "detail": dict}
        self._events: list[dict[str, Any]] = []
        # 幂等请求缓存：request_id -> 上次执行结果
        self._idempotency: dict[str, dict[str, Any]] = {}
        # 冻结标记：被不合格处置关联的记录键 -> 冻结原因文本
        # 保留字典形态（既有测试会直接清理它）；冻结期次版本保存在 _freeze_meta 中
        self._frozen: dict[tuple[str, int], str] = {}
        # 冻结取证元数据：(module, entry_id) -> {"version": 期次, "ts": 时间戳}
        self._freeze_meta: dict[tuple[str, int], dict[str, Any]] = {}
        # 全局冻结期次：任何一次冻结写入都会单调递增，作为同一份证据的一致性标记
        self._freeze_generation: int = 0
        # 冻结原因取证故障开关：打开后原因无法返回，但冻结状态仍可读（模拟原因服务故障）
        self._freeze_reason_fault: bool = False
        # 发运失败回执（待续办/已撤下/已确认）
        self._shipment_receipts: dict[int, dict[str, Any]] = {}
        self._receipt_seq: int = 0
        # 初始化建种子血缘索引
        self._build_lineage_from_seed()

    # ── 表操作 ──

    def module_names(self) -> list[str]:
        return sorted(self._tables)

    def rows(self, module: str) -> list[dict[str, Any]]:
        return self._tables.setdefault(module, [])

    def find(self, module: str, entry_id: int) -> dict[str, Any] | None:
        for row in self.rows(module):
            if int(row.get("id", 0)) == entry_id:
                return row
        return None

    # ── 概览 ──

    def overview(self) -> dict[str, object]:
        modules: list[dict[str, object]] = []
        for name in self.module_names():
            rows = self.rows(name)
            modules.append({
                "name": name,
                "created": len(rows),
                "pending": sum(1 for row in rows if row.get("pending")),
                "abnormal": sum(1 for row in rows if row.get("abnormal")),
                "frozen": sum(1 for row in rows if row.get("frozen")),
            })
        cards = [
            {"label": "业务模块", "value": len(modules)},
            {"label": "今日新增", "value": sum(int(item["created"]) for item in modules)},
            {"label": "待处理", "value": sum(int(item["pending"]) for item in modules)},
            {"label": "异常量", "value": sum(int(item["abnormal"]) for item in modules)},
            {"label": "冻结数", "value": sum(int(item["frozen"]) for item in modules)},
        ]
        return {"cards": cards, "modules": modules}

    # ── 事件日志 ──

    def log_event(self, module: str, entry_id: int, action: str, detail: dict[str, Any] | None = None) -> None:
        self._events.append({
            "ts": time.time(),
            "module": module,
            "entry_id": entry_id,
            "action": action,
            "detail": detail or {},
        })

    def get_events(self, module: str | None = None, entry_id: int | None = None) -> list[dict[str, Any]]:
        result = self._events
        if module:
            result = [e for e in result if e["module"] == module]
        if entry_id is not None:
            result = [e for e in result if e["entry_id"] == entry_id]
        return result

    # ── 批次血缘 ──

    def register_lineage(self, batch_no: str, module: str, entry_id: int) -> None:
        if batch_no not in self._lineage:
            self._lineage[batch_no] = []
        # 避免重复注册
        if not any(e["module"] == module and e["entry_id"] == entry_id for e in self._lineage[batch_no]):
            self._lineage[batch_no].append({"module": module, "entry_id": entry_id})

    def get_lineage(self, batch_no: str) -> list[dict[str, Any]]:
        """返回批次的完整血缘链，包含每条记录的当前数据。"""
        entries = self._lineage.get(batch_no, [])
        result = []
        for entry in entries:
            row = self.find(entry["module"], entry["entry_id"])
            if row:
                result.append({
                    "module": entry["module"],
                    "entry_id": entry["entry_id"],
                    "data": dict(row),
                })
        return result

    def get_batch_lineage_nodes(self, batch_no: str) -> list[dict[str, Any]]:
        """返回批次血缘链中所有原始记录引用（不含当前数据副本）。"""
        return [dict(e) for e in self._lineage.get(batch_no, [])]

    # ── 幂等 ──

    def check_idempotent(self, request_id: str) -> dict[str, Any] | None:
        return self._idempotency.get(request_id)

    def record_idempotent(self, request_id: str, result: dict[str, Any]) -> None:
        self._idempotency[request_id] = dict(result)

    # ── 冻结 ──
    # 所有冻结读取统一走 get_freeze_evidence：一次取出同一份「状态 + 原因 + 期次」证据，
    # 避免状态与原因分两次读取时夹入另一期冻结写入。

    def freeze_entry(self, module: str, entry_id: int, reason: str) -> bool:
        row = self.find(module, entry_id)
        if row is None:
            return False
        # 同一批的多处冻结写入可能交叠：每次写入都推进全局期次并登记该键的取证版本
        self._freeze_generation += 1
        self._frozen[(module, entry_id)] = reason
        self._freeze_meta[(module, entry_id)] = {
            "version": self._freeze_generation,
            "ts": time.time(),
        }
        row["frozen"] = True
        row["freeze_reason"] = reason
        return True

    def current_freeze_generation(self) -> int:
        """返回当前全局冻结期次，用于确认一次核对期间是否有新冻结写入。"""
        return self._freeze_generation

    def get_freeze_evidence(self, module: str, entry_id: int) -> dict[str, Any]:
        """读取一条记录的完整冻结证据（同一份证据内状态与原因必然同期）。

        返回字段：
        - frozen: 是否冻结
        - reason: 冻结原因（含用户登记文本）；未冻结或原因取证失败时为 None
        - reason_unavailable: 原因取证是否失败（冻结状态仍可信）
        - version: 该记录当前冻结期次；未冻结为 0
        """
        key = (module, entry_id)
        reason = self._frozen.get(key)
        if reason is None:
            return {
                "frozen": False,
                "reason": None,
                "reason_unavailable": False,
                "version": 0,
            }
        meta = self._freeze_meta.get(key, {})
        if self._freeze_reason_fault:
            # 模拟冻结原因未能返回：状态真实可读，原因不可得，绝不拿其他期次理由顶替
            return {
                "frozen": True,
                "reason": None,
                "reason_unavailable": True,
                "version": int(meta.get("version", 0)),
            }
        return {
            "frozen": True,
            "reason": reason,
            "reason_unavailable": False,
            "version": int(meta.get("version", 0)),
        }

    def get_freeze_evidence_batch(self, keys: list[tuple[str, int]]) -> dict[tuple[str, int], dict[str, Any]]:
        """批量读取冻结证据，键为 (module, entry_id)，各条目仍是同期自洽的快照。"""
        return {key: self.get_freeze_evidence(key[0], key[1]) for key in keys}

    def set_freeze_reason_fault(self, enabled: bool) -> None:
        """测试/运维开关：模拟冻结原因取证通道故障或恢复。"""
        self._freeze_reason_fault = bool(enabled)

    def freeze_reason_fault_active(self) -> bool:
        return self._freeze_reason_fault

    # ── 冻结（旧兼容接口：查询结果与历史行为保持一致）──

    def is_frozen(self, module: str, entry_id: int) -> bool:
        return self.get_freeze_evidence(module, entry_id)["frozen"]

    def get_frozen_reason(self, module: str, entry_id: int) -> str | None:
        evidence = self.get_freeze_evidence(module, entry_id)
        if evidence["reason_unavailable"]:
            # 旧接口只给字符串；取证失败时回退到「原因暂不可用」提示而非串用其他理由
            return "冻结原因暂不可用"
        return evidence["reason"]

    # ── 发运失败回执（续办/撤下）──

    def create_shipment_receipt(self, shipment_entry_id: int, batch_no: str,
                                reject_reason: str, generation: int) -> dict[str, Any]:
        """登记一张发运失败回执，状态为「待续办」。"""
        self._receipt_seq += 1
        receipt_id = self._receipt_seq
        shipment = self.find("shipment", shipment_entry_id)
        receipt = {
            "id": receipt_id,
            "shipment_id": shipment_entry_id,
            "batch_no": batch_no,
            "status": "待续办",
            "reject_reason": reject_reason,
            "frozen_generation": generation,
            "shipment_status_at_create": shipment.get("status", "") if shipment else "",
            "created_ts": time.time(),
            "updated_ts": time.time(),
        }
        self._shipment_receipts[receipt_id] = receipt
        return dict(receipt)

    def get_shipment_receipt(self, receipt_id: int) -> dict[str, Any] | None:
        receipt = self._shipment_receipts.get(receipt_id)
        return dict(receipt) if receipt else None

    def list_shipment_receipts(self, shipment_entry_id: int | None = None,
                               status: str | None = None) -> list[dict[str, Any]]:
        receipts = list(self._shipment_receipts.values())
        if shipment_entry_id is not None:
            receipts = [r for r in receipts if r["shipment_id"] == shipment_entry_id]
        if status:
            receipts = [r for r in receipts if r["status"] == status]
        return [dict(r) for r in receipts]

    def update_shipment_receipt(self, receipt_id: int, **changes: Any) -> dict[str, Any] | None:
        receipt = self._shipment_receipts.get(receipt_id)
        if receipt is None:
            return None
        receipt.update(changes)
        receipt["updated_ts"] = time.time()
        return dict(receipt)

    # ── 重量/损耗计算辅助 ──

    def parse_weight(self, val: Any) -> float:
        """将业务字段值转为公斤数。"""
        try:
            return float(str(val).replace("kg", "").replace("斤", "").strip())
        except (ValueError, TypeError):
            return 0.0

    def record_weight_after_loss(self, row: dict[str, Any], input_weight_field: str,
                                  loss_field: str) -> float:
        """根据投入重量和损耗率计算产出重量并写入记录。"""
        input_weight = self.parse_weight(row.get(input_weight_field, 0))
        loss_rate = self.parse_weight(row.get(loss_field, 0)) / 100.0
        output_weight = round(input_weight * (1.0 - loss_rate), 3)
        row["产出重量"] = output_weight
        return output_weight

    # ── 种子血缘初始化 ──

    def _build_lineage_from_seed(self) -> None:
        """从种子数据中提取批次号并建立初始血缘索引。"""
        batch_modules = ["picking", "withering", "fixing", "rolling",
                         "fermentation", "drying", "grading", "blending",
                         "packing", "trace_code", "shipment"]
        for mod in batch_modules:
            for row in self.rows(mod):
                batch_no = row.get("批次号") or row.get("登记编号", "")
                if batch_no and "BATCH-" in str(batch_no):
                    self.register_lineage(batch_no, mod, int(row["id"]))


store = Store()