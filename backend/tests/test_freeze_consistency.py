"""冻结核对收拢后的一致性测试。

覆盖题面场景：
1. 发运确认与工序追溯读取同一份冻结证据；状态与原因同期，部分读取不串理由；
2. 同一期冻结写入交叠时，一次确认所用状态与原因来自同一期证据；
3. 失败重交不能确认仍冻结的批；原已发运和无关批次在相同操作下可核；
4. 待续办回执撤下后，续办不能使其重新生效；已确认发运不参与撤下；
5. 原因取证故障时，发运核对首次失败、追溯仍呈现真实冻结状态；
6. 故障恢复后从失败回执续办，重新取齐当前批次冻结证据；
7. 撤下后原入口只可查旧拒绝、不能再次提交；另一张待续办回执不受影响；
8. 旧兼容接口（is_frozen/get_frozen_reason/frozen_count/原因文本/冻结范围）不变。
"""
from __future__ import annotations

import unittest

from app.store import store
from app.services import service_for
from app.services.pipeline import pipeline
from app.services import freeze_guard


def _make_shipment(batch_no: str, tracking_no: str) -> dict:
    """登记一张属于指定批次的发运单并推进到待确认。"""
    svc = service_for("shipment")
    entry, errors = svc.create_entry({
        "收货方": "测试收货方",
        "物流单号": tracking_no,
        "发运日期": "2026-11-27",
        "承运单位": "测试物流",
        "批次号": batch_no,
    })
    assert entry is not None, errors
    entry["批次号"] = batch_no
    entry["status"] = "待确认"
    return entry


def _ensure_gates_open() -> None:
    """检测报告/认证资质/溯源码段门禁全部放开。"""
    for r in store.rows("testing"):
        r["status"] = "已确认"
    for r in store.rows("certification"):
        r["status"] = "已确认"
        r["有效期至"] = "2027-12-31"
    for r in store.rows("trace_code"):
        r["status"] = "已确认"
        break


def _lineage_key(module: str, exclude: set[tuple[str, int]] | None = None) -> tuple[str, int]:
    for row in store.rows(module):
        key = (module, int(row["id"]))
        if exclude and key in exclude:
            continue
        return key
    raise AssertionError(f"模块 {module} 无可用记录")


class FreezeEvidenceTestBase(unittest.TestCase):
    def setUp(self) -> None:
        _ensure_gates_open()
        # 清理历史冻结与回执，保证用例相互隔离
        store._frozen.clear()
        store._freeze_meta.clear()
        store._freeze_generation = 0
        store._freeze_reason_fault = False
        store._shipment_receipts.clear()
        store._receipt_seq = 0
        for mod in store.module_names():
            for row in store.rows(mod):
                if row.get("frozen"):
                    row["frozen"] = False
                    row.pop("freeze_reason", None)

    def _register_simple_lineage(self, batch_no: str, modules: list[str]) -> list[tuple[str, int]]:
        keys: list[tuple[str, int]] = []
        used: set[tuple[str, int]] = set()
        for mod in modules:
            key = _lineage_key(mod, used)
            used.add(key)
            row = store.find(mod, key[1])
            row["批次号"] = batch_no
            row["status"] = "已确认"
            store.register_lineage(batch_no, mod, key[1])
            keys.append(key)
        return keys


class TestSharedFreezeEvidence(FreezeEvidenceTestBase):
    """场景1/2：共用证据、同期自洽、写入交叠不串理由。"""

    def test_shipment_and_trace_share_same_evidence(self):
        batch_no = "BATCH-SHARED-EVIDENCE"
        keys = self._register_simple_lineage(
            batch_no, ["picking", "withering", "fixing", "packing"])
        frozen_module, frozen_id = keys[2]  # fixing 节点冻结
        store.freeze_entry(frozen_module, frozen_id, "不合格处置#7: 含水率不合格")

        svc = service_for("shipment")
        shipment = _make_shipment(batch_no, f"TRK-SHARED-{id(self)}")

        # 发运核对（查询侧）与实际确认结论一致，且原因含用户登记文本
        pre = svc.precheck_shipment(int(shipment["id"]))
        self.assertFalse(pre["ok"])
        self.assertIn("含水率不合格", pre["message"])

        entry, message = svc.run_action(int(shipment["id"]), "确认发运")
        self.assertIsNone(entry)
        self.assertEqual(message, pre["message"])

        # 工序追溯读到同一份冻结状态：frozen_count 与证据节点一致
        trace = pipeline.get_trace_chain(batch_no)
        self.assertEqual(trace["frozen_count"], 1)
        node = trace["frozen_nodes"][0]
        self.assertEqual((node["module"], node["entry_id"]), (frozen_module, frozen_id))
        self.assertIn("含水率不合格", node["reason"])
        self.assertFalse(node["reason_unavailable"])

    def test_evidence_state_and_reason_always_same_period(self):
        """部分读取期间新冻结到达：状态与原因不允许跨期拼接。"""
        batch_no = "BATCH-RACE-EVIDENCE"
        keys = self._register_simple_lineage(
            batch_no, ["picking", "withering", "fixing", "rolling", "packing"])
        target = keys[2]

        # 第一期冻结
        g1 = store.current_freeze_generation()
        store.freeze_entry(target[0], target[1], "不合格处置#1: 一期冻结理由")
        ev1 = store.get_freeze_evidence(target[0], target[1])
        self.assertTrue(ev1["frozen"])
        self.assertEqual(ev1["reason"], "不合格处置#1: 一期冻结理由")
        self.assertGreater(ev1["version"], g1)

        # 另一缺陷的新冻结（第二期）到达，原因整体替换，不允许出现新旧理由混搭
        store.freeze_entry(target[0], target[1], "不合格处置#2: 二期冻结理由")
        ev2 = store.get_freeze_evidence(target[0], target[1])
        self.assertTrue(ev2["frozen"])
        self.assertEqual(ev2["reason"], "不合格处置#2: 二期冻结理由")
        self.assertNotIn("一期", ev2["reason"])
        self.assertGreater(ev2["version"], ev1["version"])

        # guard_lineage 在核对期检测到新期次会重新取齐，最终拒绝理由来自最新同期证据
        svc = service_for("shipment")
        shipment = _make_shipment(batch_no, f"TRK-RACE-{id(self)}")
        pre = svc.precheck_shipment(int(shipment["id"]))
        self.assertFalse(pre["ok"])
        self.assertIn("二期冻结理由", pre["message"])
        self.assertNotIn("一期", pre["message"])

    def test_guard_lineage_retries_when_freeze_arrives_mid_check(self):
        """模拟核对途中另一期冻结写入：guard 必须重新取齐而非用部分结果下结论。"""
        batch_no = "BATCH-MIDCHECK"
        keys = self._register_simple_lineage(
            batch_no, ["picking", "withering", "fixing", "packing"])
        nodes = [{"module": m, "entry_id": i} for m, i in keys]

        calls = {"n": 0}
        original_batch = store.get_freeze_evidence_batch

        def flaky_batch(batch_keys):
            calls["n"] += 1
            result = original_batch(batch_keys)
            if calls["n"] == 1:
                # 第一次取证据后、结论形成前，另一条缺陷的新冻结到达
                store.freeze_entry(keys[1][0], keys[1][1], "不合格处置#9: 中途到达冻结")
            return result

        store.get_freeze_evidence_batch = flaky_batch  # type: ignore[assignment]
        try:
            ok, message, evidence = freeze_guard.guard_lineage(
                nodes, reject_template="批次中存在冻结记录（{reason}），不允许发运")
        finally:
            store.get_freeze_evidence_batch = original_batch  # type: ignore[assignment]

        self.assertFalse(ok)
        self.assertIsNotNone(evidence)
        self.assertIn("中途到达冻结", message)
        self.assertGreaterEqual(calls["n"], 2, "检测到期次变化后必须重新取齐证据")


class TestReceiptLifecycle(FreezeEvidenceTestBase):
    """场景3/4/7：失败重交、续办、撤下与相互隔离。"""

    def _frozen_batch_shipment(self, batch_no: str, target_module: str = "fixing"):
        keys = self._register_simple_lineage(
            batch_no, ["picking", "withering", target_module, "packing"])
        target = next(k for k in keys if k[0] == target_module)
        store.freeze_entry(target[0], target[1], f"不合格处置#3: {batch_no}冻结理由")
        shipment = _make_shipment(batch_no, f"TRK-{batch_no}")
        svc = service_for("shipment")
        entry, message = svc.run_action(int(shipment["id"]), "确认发运")
        self.assertIsNone(entry)
        receipts = svc.list_receipts(int(shipment["id"]))
        self.assertEqual(len(receipts), 1)
        return svc, shipment, receipts[0]

    def test_failed_retry_cannot_confirm_still_frozen_batch(self):
        svc, shipment, receipt = self._frozen_batch_shipment("BATCH-RETRY-FROZEN")
        # 失败重交：冻结未解除，续办仍被拒绝，回执保持待续办
        entry, message = svc.resume_receipt(int(receipt["id"]))
        self.assertIsNone(entry)
        self.assertIn("续办核对未通过", message)
        self.assertEqual(svc.get_receipt(int(receipt["id"]))["status"], "待续办")
        # 发运单仍未确认
        self.assertNotEqual(store.find("shipment", int(shipment["id"]))["status"], "已确认")

    def test_already_shipped_and_unrelated_batch_still_checkable(self):
        # 批次 A 冻结失败
        svc, frozen_shipment, _ = self._frozen_batch_shipment("BATCH-A-FROZEN")

        # 原已发运的批次：续办其（若有）回执时幂等办结；直接核对已确认发运单不报错
        shipped_batch = "BATCH-SHIPPED-OK"
        shipped_keys = self._register_simple_lineage(
            shipped_batch, ["picking", "withering", "packing"])
        shipped = _make_shipment(shipped_batch, f"TRK-{shipped_batch}")
        shipped["status"] = "已确认"
        shipped_receipt = store.create_shipment_receipt(
            int(shipped["id"]), shipped_batch, "历史拒绝", store.current_freeze_generation())
        entry, message = svc.resume_receipt(int(shipped_receipt["id"]))
        self.assertIsNotNone(entry, message)
        self.assertEqual(entry["status"], "已确认")
        self.assertEqual(svc.get_receipt(int(shipped_receipt["id"]))["status"], "已确认")

        # 另一个无关批次在相同操作下可正常核对通过
        other_batch = "BATCH-UNRELATED-OK"
        self._register_simple_lineage(other_batch, ["picking", "withering", "packing"])
        other = _make_shipment(other_batch, f"TRK-{other_batch}")
        pre = svc.precheck_shipment(int(other["id"]))
        self.assertTrue(pre["ok"], pre["message"])
        entry, message = svc.run_action(int(other["id"]), "确认发运")
        self.assertIsNotNone(entry, message)
        self.assertEqual(entry["status"], "已确认")

        # 冻结批的发运单依旧不能确认
        self.assertNotEqual(
            store.find("shipment", int(frozen_shipment["id"]))["status"], "已确认")

    def test_withdraw_blocks_resume_and_confirmed_shipment_not_withdrawable(self):
        svc, _, receipt = self._frozen_batch_shipment("BATCH-WITHDRAW")
        # 撤下待续办回执
        updated, message = svc.withdraw_receipt(int(receipt["id"]))
        self.assertIsNotNone(updated, message)
        self.assertEqual(updated["status"], "已撤下")

        # 续办请求不能让撤下的回执重新生效
        entry, resume_msg = svc.resume_receipt(int(receipt["id"]))
        self.assertIsNone(entry)
        self.assertIn("已撤下", resume_msg)
        self.assertEqual(svc.get_receipt(int(receipt["id"]))["status"], "已撤下")

        # 已确认发运的回执不参与撤下
        done_batch = "BATCH-DONE"
        self._register_simple_lineage(done_batch, ["picking", "packing"])
        done = _make_shipment(done_batch, f"TRK-{done_batch}")
        done["status"] = "已确认"
        done_receipt = store.create_shipment_receipt(
            int(done["id"]), done_batch, "历史拒绝", store.current_freeze_generation())
        store.update_shipment_receipt(int(done_receipt["id"]), status="已确认")
        entry, msg = svc.withdraw_receipt(int(done_receipt["id"]))
        self.assertIsNone(entry)
        self.assertIn("已经确认", msg)

    def test_withdrawn_receipt_entry_cannot_resubmit_but_other_receipt_unaffected(self):
        svc, shipment, receipt = self._frozen_batch_shipment("BATCH-RESUBMIT")
        svc.withdraw_receipt(int(receipt["id"]))

        # 撤下后原入口只可查旧拒绝，不能再次提交这次确认发运
        viewed = svc.get_receipt(int(receipt["id"]))
        self.assertEqual(viewed["status"], "已撤下")
        self.assertTrue(viewed["reject_reason"])
        entry, message = svc.run_action(int(shipment["id"]), "确认发运")
        self.assertIsNone(entry)
        self.assertIn("已撤下", message)
        self.assertIn("不能再次提交", message)
        # 被拦的提交不应再产生新回执
        self.assertEqual(len(svc.list_receipts(int(shipment["id"]))), 1)

        # 另一张尚待续办的回执不受影响
        other_batch = "BATCH-OTHER-PENDING"
        _, other_shipment, other_receipt = self._frozen_batch_shipment(other_batch)
        self.assertEqual(other_receipt["status"], "待续办")
        # 解除其冻结后续办可以成功
        for key in list(store._frozen.keys()):
            if key in [(n["module"], n["entry_id"])
                       for n in store.get_batch_lineage_nodes(other_batch)]:
                store._frozen.pop(key)
                store._freeze_meta.pop(key, None)
                row = store.find(key[0], key[1])
                row["frozen"] = False
                row.pop("freeze_reason", None)
        entry, message = svc.resume_receipt(int(other_receipt["id"]))
        self.assertIsNotNone(entry, message)
        self.assertEqual(entry["status"], "已确认")
        # 第一张撤下回执状态依旧
        self.assertEqual(svc.get_receipt(int(receipt["id"]))["status"], "已撤下")


class TestReasonFaultAndRecovery(FreezeEvidenceTestBase):
    """场景5/6：原因取证故障与恢复后续办。"""

    def test_fault_makes_precheck_fail_but_trace_shows_frozen_state(self):
        batch_no = "BATCH-REASON-FAULT"
        keys = self._register_simple_lineage(
            batch_no, ["picking", "withering", "fixing", "packing"])
        target = keys[2]
        store.freeze_entry(target[0], target[1], "不合格处置#5: 故障期理由")

        # 打开原因取证故障：状态仍真实可读
        store.set_freeze_reason_fault(True)
        ev = store.get_freeze_evidence(target[0], target[1])
        self.assertTrue(ev["frozen"])
        self.assertTrue(ev["reason_unavailable"])
        self.assertIsNone(ev["reason"])

        svc = service_for("shipment")
        shipment = _make_shipment(batch_no, f"TRK-FAULT-{id(self)}")

        # 发运页第一次核对失败（确认也失败并留下回执）
        pre = svc.precheck_shipment(int(shipment["id"]))
        self.assertFalse(pre["ok"])
        self.assertIn("冻结原因暂不可用", pre["message"])
        entry, message = svc.run_action(int(shipment["id"]), "确认发运")
        self.assertIsNone(entry)
        receipts = svc.list_receipts(int(shipment["id"]))
        self.assertEqual(len(receipts), 1)
        receipt = receipts[0]

        # 工序追溯的当前冻结状态仍然真实呈现
        trace = pipeline.get_trace_chain(batch_no)
        self.assertEqual(trace["frozen_count"], 1)
        node = trace["frozen_nodes"][0]
        self.assertTrue(node["frozen"] if "frozen" in node else True)
        self.assertTrue(node["reason_unavailable"])
        self.assertIsNone(node["reason"])

        # 读取恢复正常后，从失败回执继续核对，重新取齐当前批次冻结证据
        store.set_freeze_reason_fault(False)
        # 冻结仍在：续办应拿到真实理由并再次被拒（证据已重新取齐）
        entry, message = svc.resume_receipt(int(receipt["id"]))
        self.assertIsNone(entry)
        self.assertIn("故障期理由", message)

        # 解除冻结后再续办即可确认成功
        store._frozen.pop(target)
        store._freeze_meta.pop(target, None)
        row = store.find(target[0], target[1])
        row["frozen"] = False
        row.pop("freeze_reason", None)
        entry, message = svc.resume_receipt(int(receipt["id"]))
        self.assertIsNotNone(entry, message)
        self.assertEqual(entry["status"], "已确认")
        self.assertEqual(svc.get_receipt(int(receipt["id"]))["status"], "已确认")

        # 另一笔已确认发运在恢复后仍可正常核对
        other_batch = "BATCH-RECOVER-OTHER"
        self._register_simple_lineage(other_batch, ["picking", "withering", "packing"])
        other = _make_shipment(other_batch, f"TRK-{other_batch}")
        entry, message = svc.run_action(int(other["id"]), "确认发运")
        self.assertIsNotNone(entry, message)
        self.assertEqual(entry["status"], "已确认")


class TestLegacyCompatibility(FreezeEvidenceTestBase):
    """旧兼容结果、原因文本与冻结范围保持不变。"""

    def test_legacy_frozen_api_and_reason_text_unchanged(self):
        batch_no = "BATCH-LEGACY"
        keys = self._register_simple_lineage(
            batch_no, ["picking", "withering", "fixing", "rolling", "packing"])
        target = keys[2]
        user_text = "用户登记的原始冻结说明"
        ok = store.freeze_entry(target[0], target[1], f"不合格处置#6: {user_text}")
        self.assertTrue(ok)

        # 旧接口语义不变
        self.assertTrue(store.is_frozen(target[0], target[1]))
        self.assertIn(user_text, store.get_frozen_reason(target[0], target[1]))
        self.assertFalse(store.is_frozen(keys[0][0], keys[0][1]))
        self.assertIsNone(store.get_frozen_reason(keys[0][0], keys[0][1]))

        # 行内标记字段保留
        row = store.find(target[0], target[1])
        self.assertTrue(row["frozen"])
        self.assertIn(user_text, row["freeze_reason"])

        # 旧推进拒绝文案保持
        entry, msg = pipeline.advance_batch(target[0], target[1], batch_no)
        self.assertIsNone(entry)
        self.assertEqual(
            msg,
            f"记录 {target[1]} 已被冻结（原因：不合格处置#6: {user_text}），不允许推进")

    def test_freeze_scope_not_redefined(self):
        """冻结范围仍由 freeze_batch_downstream 既有逻辑决定，数量与范围不重新定义。"""
        batch_no = "BATCH-SCOPE"
        modules = ["picking", "withering", "fixing", "rolling", "fermentation", "packing"]
        keys = self._register_simple_lineage(batch_no, modules)

        defect_svc = service_for("defect")
        defect, errors = defect_svc.create_entry({
            "缺陷类型": "外形缺陷",
            "发现节点": "杀青",
            "处置方式": "返工",
            "责任人": "品控甲",
        })
        self.assertIsNotNone(defect, errors)
        defect["批次号"] = batch_no
        defect["发现节点"] = "杀青"
        defect["status"] = "待确认"

        count, frozen_keys = pipeline.freeze_batch_downstream(
            batch_no, int(defect["id"]), "外形缺陷")
        # 重构不改冻结范围：发现节点可解析时，血缘内全部节点维持原冻结行为
        lineage_keys = {f"{m}/{i}" for m, i in keys}
        self.assertEqual(count, len(frozen_keys))
        self.assertEqual(set(frozen_keys), lineage_keys)
        for module, entry_id in keys:
            self.assertTrue(store.is_frozen(module, entry_id))
            # 原因文本仍含用户登记内容
            self.assertIn("外形缺陷", store.get_frozen_reason(module, entry_id))

        # 追溯冻结计数与实际冻结范围一致
        trace = pipeline.get_trace_chain(batch_no)
        self.assertEqual(trace["frozen_count"], count)


if __name__ == "__main__":
    unittest.main()
