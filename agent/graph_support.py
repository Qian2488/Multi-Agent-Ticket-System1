"""编排层共享契约。

supervisor 图与各子 Agent 节点（含 create_agent 承载的 React 节点）共用同一套
结果结构、工具审计记录、转人工状态更新与面向用户的话术格式化，避免两处各自拼装
导致对外契约漂移。
"""

from __future__ import annotations

import re
from typing import Any

FALLBACK_ANSWER = "这个问题我暂时没有查到可靠依据，已为您转接人工客服进一步核实，请稍候。"

_ORDER_NO_IN_TEXT = re.compile(r"\d{4,32}")
_SENSITIVE_ARG_WORDS = ("token", "password", "secret")


def mask_args(args: dict[str, Any] | None) -> dict[str, Any]:
    """审计记录不保留令牌/口令等敏感值：会进工单 trace、坐席页与导出。"""
    masked: dict[str, Any] = {}
    for key, value in (args or {}).items():
        if any(word in str(key).lower() for word in _SENSITIVE_ARG_WORDS):
            masked[key] = "***"
        else:
            masked[key] = value
    return masked


def format_history(history: list[dict[str, Any]] | None, limit: int = 5) -> str:
    if not history:
        return "（无历史对话，本次为会话首轮）"
    lines: list[str] = []
    for turn in history[-limit:]:
        role = "用户" if turn.get("role") == "user" else "客服"
        lines.append(f"{role}: {turn.get('content', '')}")
    return "\n".join(lines)


def known_slots(now_text: str, missing: list[str] | None = None) -> str:
    """router / clarify / 子 Agent 共用的已知槽位描述：把可信时间基准一并给模型，禁止自行换算日期"""
    return "；".join([
        f"平台当前时间：{now_text or '未知'}",
        "待补充信息：" + ("、".join(missing) if missing else "（无）"),
    ])


def record(tool_name: str, args: dict[str, Any], envelope: dict[str, Any]) -> dict[str, Any]:
    return {
        "tool": tool_name,
        "args": mask_args(args),
        "ok": bool(envelope.get("ok")),
        "code": envelope.get("code"),
        "retryable": bool(envelope.get("retryable")),
        "trace_id": envelope.get("trace_id", ""),
        "latency_ms": envelope.get("latency_ms", 0),
    }


def result(intent: str, answer: str, *, sources: str = "",
           tool_calls: list[dict[str, Any]] | None = None,
           meta: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"intent": intent, "answer": answer, "sources": sources,
            "tool_calls": tool_calls or [], "meta": meta or {}}


def handoff_update(state: dict[str, Any], intent: str, *, reason: str, gap: str = "",
                   verdict: str = "", reply: str = "", forced: bool = False,
                   tool_records: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "need_handoff": True,
        "handoff_forced": bool(forced),
        "handoff_reason": str(reason or "无法确定处理方式")[:300],
        "handoff_gap": str(gap or "")[:500],
        "handoff_reply": str(reply or ""),
        "rag_verdict": verdict or state.get("rag_verdict") or "",
        "queue": [],
        "completed": [intent],
        "tool_records": tool_records or [],
    }


def reroute_update(state: dict[str, Any], intent: str, *, reason: str,
                   suggested: list[str] | None = None, gap: str = "",
                   verdict: str = "",
                   tool_records: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """子 Agent 发现"确定性范围不匹配"时回分诊重新分配，而不是直接转人工。

    只给确定性的越界信号用（工具非法、意图不在子 Agent 范围、检索无依据但带单号）；
    业务拒绝（如退款不满足条件）仍走 handoff，避免把"不符合规则"误判成路由错误。
    当前意图写进 visited_intents，由 supervisor 计轮次、router 做排除，防止踢皮球。
    """
    visited = [str(item).strip().upper() for item in state.get("visited_intents") or []
               if str(item).strip()]
    label = str(intent or "").strip().upper()
    if label and label not in visited:
        visited.append(label)

    suggestions = [str(item).strip().upper() for item in suggested or []
                   if str(item).strip() and str(item).strip().upper() != label]
    return {
        "need_handoff": False,
        "reroute_request": {
            "from_intent": label,
            "reason": str(reason or "子 Agent 无法处理该意图")[:300],
            "suggested_intents": suggestions,
            "gap": str(gap or "")[:500],
        },
        "visited_intents": visited,
        "rag_verdict": verdict or state.get("rag_verdict") or "",
        "queue": [],
        "completed": [label] if label else [],
        "tool_records": tool_records or [],
    }


def extract_order_id(*texts: str) -> str:
    """从原话/历史里取最长的纯数字串当候选订单号；格式是否合法交给服务层判定"""
    for text in texts:
        found = _ORDER_NO_IN_TEXT.findall(str(text or ""))
        if found:
            return max(found, key=len)
    return ""


def format_tool_answer(tool_name: str, data: Any) -> str:
    """面向用户的一句话结论：字段只取业务说法，不暴露英文字段名"""
    if not isinstance(data, dict):
        return "已为您完成查询，相关信息已同步给人工客服核实。"

    if tool_name == "query_order":
        items = data.get("items") or []
        names = "、".join(str(item.get("product_name", "")) for item in items[:3])
        parts = [f"订单 {data.get('order_id', '')} 当前状态为「{data.get('status_text') or data.get('status') or '未知'}」。",
                 f"实付金额 {data.get('pay_amount', '未知')} 元，共 {len(items)} 件商品"
                 + (f"（{names}）" if names else "") + "。"]
        if data.get("logistics_no"):
            parts.append(f"物流单号 {data.get('logistics_no')}，承运商 {data.get('carrier') or '未标注'}。")
        else:
            parts.append("该订单暂未生成物流单号。")
        return "".join(parts)

    if tool_name == "query_logistics":
        return (f"物流单号 {data.get('logistics_no', '')} 当前状态为"
                f"「{data.get('status_text') or data.get('status') or '未知'}」，"
                f"承运商 {data.get('carrier') or '未标注'}，最近更新 {data.get('updated_at') or '未标注'}。")

    if tool_name == "reschedule_appointment":
        return (f"预约 {data.get('appointment_id', '')} 已由 {data.get('before') or '原时间'} "
                f"调整到 {data.get('after') or '新时间'}，当前状态为「{data.get('status', 'booked')}」。")

    return "已为您完成查询，相关信息已同步给人工客服核实。"