"""冻结核对共用逻辑：发运确认与工序追溯共享同一份冻结状态/原因取证。

设计要点：
- 所有冻结判断只通过 store.get_freeze_evidence* 取证据，一次拿到同一份
  「冻结状态 + 原因 + 期次」，不再分两次分别读状态和原因，避免部分读取时
  把另一期冻结的理由拼进来。
- 原因取证故障（reason_unavailable）时，冻结状态仍然可信：查询侧照常呈现
  冻结状态，确认侧直接拒绝且不杜撰原因。
- 保留旧文案与旧结果结构，调用方的输入输出不变。
"""
from __future__ import annotations

from typing import Any

from app.store import store


def describe_reason(evidence: dict[str, Any]) -> str:
    """把证据里的原因转成展示文案；原因取证失败时给出明确提示。"""
    if evidence.get("reason_unavailable"):
        return "冻结原因暂不可用"
    return str(evidence.get("reason") or "未知")


def guard_entry(module: str, entry_id: int, *, frozen_prefix: str,
                action_tail: str = "操作") -> tuple[bool, str | None]:
    """确认类操作的单记录冻结门禁。

    返回 (通过, 拒绝原因)；未冻结返回 (True, None)。
    frozen_prefix 用于拼接与历史一致的拒绝文案；
    action_tail 控制句尾动作（如「操作」「推进」），保持各调用方旧输出。
    """
    evidence = store.get_freeze_evidence(module, entry_id)
    if not evidence["frozen"]:
        return True, None
    return False, f"{frozen_prefix}（原因：{describe_reason(evidence)}），不允许{action_tail}"


def guard_lineage(nodes: list[dict[str, Any]], *, reject_template: str) -> tuple[bool, str | None, dict[str, Any] | None]:
    """对血缘节点序列做一次完整冻结核对。

    nodes: [{"module": str, "entry_id": int}, ...]
    reject_template: 含一个 {reason} 占位符的拒绝模板，保持历史发运文案。

    返回 (通过, 拒绝原因, 命中证据)。同一次核对内状态与原因来自同一份证据；
    若核对期间出现新的冻结期次，丢弃本次部分读取结果并重新取齐，
    确保拒绝理由与冻结状态属于同一期证据。
    """
    keys = [(n["module"], n["entry_id"]) for n in nodes]
    while True:
        generation_before = store.current_freeze_generation()
        evidence_map = store.get_freeze_evidence_batch(keys)
        hit: dict[str, Any] | None = None
        for key in keys:
            evidence = evidence_map[key]
            if evidence["frozen"]:
                hit = evidence
                break
        # 证据取齐后再核对期次：期间若有新冻结写入，本轮部分读取作废并重取
        if store.current_freeze_generation() == generation_before:
            if hit is None:
                return True, None, None
            reason = describe_reason(hit)
            return False, reject_template.format(reason=reason), hit


def trace_freeze_view(nodes: list[dict[str, Any]]) -> dict[str, Any]:
    """追溯侧冻结视图：状态始终真实呈现，原因按证据可得性标注。

    返回：
    - frozen_count: 冻结节点数（旧字段，含义不变）
    - frozen_nodes: 每个冻结节点的同期证据，含原因取证失败标记
    """
    keys = [(n["module"], n["entry_id"]) for n in nodes]
    evidence_map = store.get_freeze_evidence_batch(keys)
    frozen_nodes: list[dict[str, Any]] = []
    for module, entry_id in keys:
        evidence = evidence_map[(module, entry_id)]
        if evidence["frozen"]:
            frozen_nodes.append({
                "module": module,
                "entry_id": entry_id,
                "reason": evidence["reason"],
                "reason_unavailable": evidence["reason_unavailable"],
                "version": evidence["version"],
            })
    return {
        "frozen_count": len(frozen_nodes),
        "frozen_nodes": frozen_nodes,
    }
