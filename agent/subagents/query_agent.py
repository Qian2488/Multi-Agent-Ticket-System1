"""ORDER_QUERY 子 Agent：由 create_agent 承载的只读查询节点。

工具只开放只读查询（默认 query_order / query_logistics），中间件走 LangChain 1.x 官方
AgentMiddleware（观测 + 调用次数上限 + 重试 + 可选降级）。

改期、退款等写操作仍走 agent.py 的确定性节点：confirm_token 只能由编排层签发，
不能交给 ReAct 模型自确认（FR-19）。

节点输出契约与 tool_agent_node 保持一致：
    {"results": [...], "completed": [intent], "tool_records": [...]}
任何无法拿到可信事实的分支统一收敛为 handoff_update，不把异常抛给图。
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from typing import Any

from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from agent.graph_support import (
    FALLBACK_ANSWER,
    extract_order_id,
    format_history,
    format_tool_answer,
    handoff_update,
    known_slots,
    record,
    result,
)
from agent.middleware.stack import build_middleware_stack
from agent.tools.agent_tools import get_tools, query_logistics_impl, query_order_impl
from model.model_factory import chat_model
from utils.config_hanlder import agent_conf
from utils.logger_handler import get_logger
from utils.prompt_handler import build_prompt

logger = get_logger("agent")

ASSISTANT_ROLE = "电商平台售后客服"
BUSINESS_DOMAIN = "商品咨询、售后规则与流程解释"
QUERY_TOOLS = tuple(agent_conf.get("query_agent_tools") or ("query_order", "query_logistics"))
AGENT_RECURSION_LIMIT = max(int(agent_conf.get("query_agent_recursion_limit", 8) or 8), 4)

# 答案里出现这些内部字段名，说明模型在复述工具信封，直接退回确定性话术
_LEAK_RE = re.compile(r"\b(ok|code|retryable|trace_id|latency_ms|tool|data)\b", re.IGNORECASE)
_LOGISTICS_RE = re.compile(r"物流|快递|包裹|到哪|运单|签收|派送|发货|送到|送达|到货|几天到|多久到")


@lru_cache(maxsize=1)
def build_query_agent():
    """按配置构建一次并复用；中间件栈在构建时装配，运行期不再变化"""
    tools = get_tools(list(QUERY_TOOLS))
    if not tools:
        raise RuntimeError(f"query_agent 未取到任何可用工具：{QUERY_TOOLS}")
    logger.info("[query_agent] 构建 create_agent tools=%s", [item.name for item in tools])
    return create_agent(
        model=chat_model,
        tools=tools,
        system_prompt=build_prompt(
            "tool_query_agent_system",
            ASSISTANT_ROLE=ASSISTANT_ROLE,
            BUSINESS_DOMAIN=BUSINESS_DOMAIN,
        ),
        middleware=build_middleware_stack(),
        name="query_agent",
    )


def _parse_envelope(raw: Any) -> dict[str, Any]:
    """工具返回的是 tool_guard 信封 JSON 字符串；解析不了就按成功原样透传"""
    text = raw
    if isinstance(raw, list):
        text = "".join(
            str(part.get("text", "")) if isinstance(part, dict) else str(part)
            for part in raw
        )
    try:
        envelope = json.loads(str(text))
    except (TypeError, ValueError):
        return {"ok": True, "code": "OK", "message": "", "data": text}
    if not isinstance(envelope, dict):
        return {"ok": True, "code": "OK", "message": "", "data": envelope}
    return envelope


def _collect(messages: list[Any]) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """按 tool_call_id 把调用参数与 ToolMessage 信封配对，产出与确定性节点同形的审计记录"""
    calls: dict[str, tuple[str, dict[str, Any]]] = {}
    records: list[dict[str, Any]] = []
    latest: dict[str, Any] | None = None

    for message in messages:
        if isinstance(message, AIMessage):
            for call in message.tool_calls or []:
                calls[str(call.get("id"))] = (
                    str(call.get("name") or "unknown"),
                    call.get("args") or {},
                )
            continue
        if not isinstance(message, ToolMessage):
            continue

        tool_name, args = calls.get(str(message.tool_call_id), (str(message.name or "unknown"), {}))
        envelope = _parse_envelope(message.content)
        records.append(record(tool_name, args, envelope))
        if envelope.get("ok"):
            latest = {"tool": tool_name, "data": envelope.get("data")}

    return records, latest


def _final_text(messages: list[Any]) -> str:
    for message in reversed(messages):
        if not isinstance(message, AIMessage):
            continue
        content = message.content
        if isinstance(content, list):
            content = "".join(
                str(part.get("text", "")) if isinstance(part, dict) else str(part)
                for part in content
            )
        text = str(content or "").strip()
        if text:
            return text
    return ""


def _known_order_id(state: dict[str, Any]) -> str:
    """原话与历史里找订单号：编号可能只在历史里（上下文补槽）。"""
    history_texts = [str(turn.get("content", "")) for turn in reversed(state.get("history") or [])]
    return extract_order_id(state.get("user_query", ""), *history_texts)


def _clarify_order_id(state: dict[str, Any],
                      records: list[dict[str, Any]]) -> dict[str, Any]:
    """没拿到编号就不要转人工：回填缺槽让 clarify 节点统一追问。"""
    route = dict(state.get("route") or {})
    route["missing_slots"] = ["订单号"]
    route.pop("clarify_question", None)
    return {"route": route, "queue": ["CLARIFY"], "tool_records": records}


def _fallback_lookup(state: dict[str, Any],
                     prefer_tool: str = "") -> tuple[str, dict[str, Any], dict[str, Any]] | None:
    """模型没调查询工具时的确定性兜底：只查一次，不引入额外模型调用。

    编号可能只在历史里（上下文补槽），所以原话与历史都参与提取。
    prefer_tool：调用方已知正确工具时（如运单号误传补救）强制沿用，
    不再按关键词重选——参数传错不等于工具选错（P3）。
    """
    order_id = _known_order_id(state)
    if not order_id:
        return None

    query = str(state.get("user_query") or "")
    tool_name = prefer_tool if prefer_tool in QUERY_TOOLS else (
        "query_logistics" if _LOGISTICS_RE.search(query) else "query_order")
    if tool_name not in QUERY_TOOLS:
        tool_name = "query_order" if "query_order" in QUERY_TOOLS else ""
    if not tool_name:
        return None

    try:
        data = (query_logistics_impl(order_id=order_id) if tool_name == "query_logistics"
                else query_order_impl(order_id))
        envelope = {"ok": True, "code": "OK", "message": "", "data": data,
                    "retryable": False, "trace_id": "", "latency_ms": 0}
    except Exception as exc:  # noqa: BLE001  兜底失败统一收敛为 handoff，不上抛给图
        code = getattr(getattr(exc, "code", None), "value", None) or "UNKNOWN"
        envelope = {"ok": False, "code": code,
                    "message": str(getattr(exc, "public_message", "") or exc),
                    "data": None, "retryable": False, "trace_id": "", "latency_ms": 0}

    logger.info("[query_agent] 确定性兜底 tool=%s ok=%s", tool_name, envelope.get("ok"))
    return tool_name, envelope, record(tool_name, {"order_id": order_id}, envelope)


def _rescue(state: dict[str, Any], intent: str,
            records: list[dict[str, Any]],
            prefer_tool: str = "") -> dict[str, Any] | None:
    """模型没调工具 / 把订单号当运单号 / ReAct 中断时，用确定性查询补救一次。

    只有真正拿到工具事实才返回结果；查不到仍交给上层转人工，不造假结论。
    """
    lookup = _fallback_lookup(state, prefer_tool=prefer_tool)
    if not lookup:
        return None
    tool_name, envelope, item = lookup
    records.append(item)
    if not envelope.get("ok"):
        return None
    answer = format_tool_answer(tool_name, envelope.get("data"))
    return {"results": [result(intent, answer, tool_calls=records)],
            "completed": [intent], "tool_records": records}


def _wrong_tracking_arg(failed: dict[str, Any]) -> bool:
    """模型把订单号当成运单号传给 query_logistics：属于参数映射错误，不是业务失败。"""
    if str(failed.get("tool") or "") != "query_logistics":
        return False
    args = failed.get("args") or {}
    return bool(args.get("tracking_no")) and not args.get("order_id")


def query_agent_node(state: dict[str, Any]) -> dict[str, Any]:
    intent = str(state.get("active_intent") or "ORDER_QUERY")

    prompt = build_prompt(
        "tool_query_agent_user",
        USER_QUERY=state.get("user_query", ""),
        USER_INTENT=intent,
        KNOWN_SLOTS=known_slots(state.get("now") or ""),
        CONVERSATION_HISTORY=format_history(state.get("history")),
    )

    try:
        final = build_query_agent().invoke(
            {"messages": [HumanMessage(content=prompt)]},
            config={"recursion_limit": AGENT_RECURSION_LIMIT},
        )
    except Exception as exc:  # noqa: BLE001  模型/工具异常统一收敛为转人工
        logger.warning("[query_agent] 执行异常: %s", exc, exc_info=True)
        rescued = _rescue(state, intent, [])
        if rescued is not None:
            # ReAct 触到递归上限时消息树拿不到，但订单号是确定性的，补查一次即可作答
            logger.info("[query_agent] 执行异常后确定性兜底成功")
            return rescued
        return handoff_update(state, intent, reason="订单查询服务暂时不可用",
                              gap=f"{type(exc).__name__}", tool_records=[])

    messages = final.get("messages") or []
    records, latest = _collect(messages)

    failed = next((item for item in records if not item.get("ok")), None)
    if failed and _wrong_tracking_arg(failed):
        # 模型已选对 query_logistics、只是把订单号传进 tracking_no：
        # 补救必须沿用原工具纠正参数，不能按关键词重选成 query_order（P3）
        rescued = _rescue(state, intent, records, prefer_tool="query_logistics")
        if rescued is not None:
            logger.info("[query_agent] 运单号误传已用 order_id 补查成功")
            return rescued
    if failed:
        logger.info("[query_agent] 工具失败 tool=%s code=%s，转人工",
                    failed.get("tool"), failed.get("code"))
        return handoff_update(
            state, intent, reason="订单查询未成功",
            gap=f"{failed.get('tool')} 返回 {failed.get('code')}",
            tool_records=records,
        )

    query_records = [item for item in records if item.get("tool") in QUERY_TOOLS]
    if not query_records:
        # 模型只调了 get_current_time 或干脆没调工具：有编号就确定性补查，避免假成功
        rescued = _rescue(state, intent, records)
        if rescued is not None:
            return rescued
        if not _known_order_id(state):
            # 原话与历史都没有编号：这类只是缺槽，追问订单号比转人工更贴合诉求
            logger.info("[query_agent] 缺订单号，转澄清")
            return _clarify_order_id(state, records)
        return handoff_update(state, intent, reason="未能获取订单事实",
                              gap="模型未调用任何查询工具", tool_records=records)

    answer = _final_text(messages)
    if not answer:
        return handoff_update(state, intent, reason="订单查询无可用结论",
                              gap="模型返回空答复", tool_records=records)

    if _LEAK_RE.search(answer):
        logger.warning("[query_agent] 答案复述内部字段，退回确定性话术")
        answer = format_tool_answer(latest["tool"], latest["data"]) if latest else FALLBACK_ANSWER

    logger.info("[query_agent] 查询完成 intent=%s tools=%s answer_len=%d",
                intent, [item.get("tool") for item in records], len(answer))
    return {"results": [result(intent, answer, tool_calls=records)],
            "completed": [intent], "tool_records": records}


if __name__ == "__main__":
    demo = "帮我查一下订单 744510075789487942 到哪了"
    output = query_agent_node({
        "user_query": demo,
        "active_intent": "ORDER_QUERY",
        "history": [],
        "now": "",
    })
    print(json.dumps(output, ensure_ascii=False, indent=2, default=str))