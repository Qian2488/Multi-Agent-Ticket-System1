"""Supervisor 编排图（FR-1 / FR-2 / FR-3 / FR-5 / FR-6 / FR-8 / FR-9）

拓扑：
    START → router → supervisor ─┬─→ rag_agent ───┐
                                 ├─→ query_agent ─┤  ORDER_QUERY（create_agent + 官方中间件）
                                 ├─→ tool_agent ──┤  RESCHEDULE（确定性节点，签发 confirm_token）
                                 ├─→ ticket_agent ┤
                                 ├─→ chitchat ────┤
                                 ├─→ clarify ─────┼─→ finalize → END
                                 └─→ handoff ─────┘
    子 Agent 执行完统一回 supervisor，由 supervisor 弹出下一个待执行意图（primary + secondary），
    队列为空才进 finalize，保证多意图按优先级串行闭环、状态可回放。

职责边界：
1. 本文件只做编排：意图分类、子 Agent 调度、结果汇总。SQL 与业务口径不在这里（order_service）。
2. 工具全部来自 agent_tools 注册表，可用集合由 config/agent.yml 的 tool_whitelist 控制（FR-19）；
   tool_guard 已负责重试与统一信封，本层只读信封字段，不解析异常堆栈（FR-5）。
3. 用户可见话术只来自提示词模板或信封 message，禁止把工具名、错误码、堆栈、英文字段名透出去。
4. 一次 ask() 只处理一轮输入；退款/改期需要二次确认时返回 confirm_token 与 pending_confirm，
   由上游下一轮带回，模型无法自己确认自己（FR-19）。
5. ORDER_QUERY 走 agent/subagents/query_agent.py 的 create_agent 子图，中间件只在该子图内生效；
   把 config/agent.yml 的 query_agent_engine 改成 legacy 即可回退到原确定性节点。

运行方式（项目根目录）：
    python -m agent.agent            # 串行跑 3 条演示
    python -m agent.agent --async    # 3 条并发跑，验证事件循环不被阻塞

依赖：langgraph>=0.2
"""

from __future__ import annotations

import asyncio
import json
import operator
import re
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from functools import lru_cache, wraps
from typing import Annotated, Any, TypedDict

from langchain_core.messages import HumanMessage
from langgraph.graph import END, START, StateGraph

from agent.graph_support import (
    FALLBACK_ANSWER,
    extract_order_id as _extract_order_id,
    format_history as _format_history,
    format_tool_answer as _format_tool_answer,
    handoff_update as _handoff_update,
    known_slots as _known_slots,
    record as _record,
    reroute_update as _reroute_update,
    result as _result,
)
from agent.routing.contracts import LAYER_LEGACY, LAYER_LLM, max_conflict_clarify, max_reroute_rounds
from agent.routing.guard import SAFE_REFUSAL, check_prompt_injection
from agent.routing.pipeline import route_query
from agent.subagents.query_agent import query_agent_node
from agent.tools import order_service
from agent.tools.agent_tools import (ErrorCode, get_tools, issue_confirm_token,
                                     principal_scope, ticket_scope)
from agent.tools.order_service import OrderServiceError
from model.model_factory import chat_model, routing_chat_model
from utils import run_context, token_meter
from utils.config_hanlder import agent_conf, chroma_conf
from utils.logger_handler import get_logger
from utils.prompt_handler import build_prompt

logger = get_logger("agent")

# ==================================================================== 工具挂载
# 只读 + 写入工具全部注册进图，实际可用范围由白名单决定；不在表里的工具一律 PERMISSION_DENIED
TOOLS = get_tools(list(agent_conf.get("tool_whitelist") or []))
TOOL_MAP = {tool.name: tool for tool in TOOLS}

ROUTE_THRESHOLD = float(agent_conf.get("route_threshold", 0.6))
TOOL_MAX_RETRY = max(int(agent_conf.get("tool_max_retry", 1)), 0)
KB_TOP_K = int(chroma_conf.get("k", 3))
MAX_EXPANSIONS = int(agent_conf.get("query_max_expansions", 2))
# 请求级输入总预算（user_query + history）：不依赖前端 max_chars（P2-5 / F1）
MAX_INPUT_CHARS = max(int(agent_conf.get("max_input_chars", 12000) or 12000), 1000)

ASSISTANT_ROLE = "电商平台售后客服"
BUSINESS_DOMAIN = "商品咨询、售后规则与流程解释"
CHITCHAT_ANSWER = "您好，我可以帮您查询订单与物流、修改预约，或解答售后政策类问题，请告诉我具体需求。"

# ORDER_QUERY 默认交给 create_agent 承载的 React 节点（挂官方中间件）；
# query_agent_engine=legacy 时回退到原确定性 slot_extraction 节点，便于一键回滚
QUERY_ENGINE = str(agent_conf.get("query_agent_engine") or "react").strip().lower()
ORDER_QUERY_NODE = "query_agent" if QUERY_ENGINE == "react" else "tool_agent"

# 意图 → 子 Agent；封闭集合，与 recognition_and_routing 模板保持一致
INTENT_NODE: dict[str, str] = {
    "KB_QA": "rag_agent",
    "ORDER_QUERY": ORDER_QUERY_NODE,
    "RESCHEDULE": "tool_agent",
    "REFUND": "ticket_agent",
    "COMPLAINT": "ticket_agent",
    "CHITCHAT": "chitchat",
    "CLARIFY": "clarify",
    "ESCALATE": "handoff",
}
VALID_INTENTS = tuple(INTENT_NODE)
# tool_agent 允许调用的工具（与 slot_extraction 模板的封闭集合一致）
TOOL_AGENT_TOOLS = ("query_order", "query_logistics", "reschedule_appointment")

_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


# ==================================================================== 状态
class AgentState(TypedDict, total=False):
    session_id: str
    user_id: str
    user_query: str
    history: list[dict[str, Any]]
    memory: str
    confirm_token: str

    route: dict[str, Any]
    queue: list[str]
    active_intent: str
    next_node: str
    now: str

    # 分层路由审计与越界回退（M4）：reroute_request 由子 Agent 写入、supervisor 消费后置空
    reroute_request: dict[str, Any]
    reroute_round: int
    visited_intents: list[str]
    route_history: list[dict[str, Any]]
    conflict_clarify_count: int

    # 注入/越权守卫命中时写入分类，clarify 节点据此返回固定拒绝话术，不进入业务链路
    security_block: str

    need_handoff: bool
    handoff_forced: bool
    handoff_reason: str
    handoff_gap: str
    handoff_reply: str
    rag_verdict: str
    handoff: dict[str, Any]
    pending_confirm: dict[str, Any]

    answer: str
    sources: str

    # 多个子 Agent 都可能追加，必须带 reducer，否则多次写入会互相覆盖
    completed: Annotated[list[str], operator.add]
    results: Annotated[list[dict[str, Any]], operator.add]
    tool_records: Annotated[list[dict[str, Any]], operator.add]


# ==================================================================== 通用工具函数
def _parse_json(raw: str, template: str) -> dict[str, Any]:
    text = _FENCE_RE.sub("", str(raw or "")).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        logger.warning("[graph] 模板 %s 未返回 JSON，原文前 200 字=%s", template, text[:200])
        return {}
    try:
        payload = json.loads(text[start:end + 1])
    except ValueError:
        logger.warning("[graph] 模板 %s JSON 解析失败，原文前 200 字=%s", template, text[:200])
        return {}
    if not isinstance(payload, dict):
        logger.warning("[graph] 模板 %s 返回非对象 JSON", template)
        return {}
    return payload


def _invoke(prompt_text: str, model: Any = None) -> str:
    # model=None 走主模型；路由域传 routing_chat_model（关思考/限长/短超时，见 model_factory）
    active = model or chat_model
    started = time.perf_counter()
    reply = active.invoke([HumanMessage(content=prompt_text)])
    # Token 计量：默认关闭（CS_TOKEN_METER 未设），开启时只旁路记录不改变返回
    token_meter.record(getattr(active, "model_name", ""), getattr(reply, "usage_metadata", None),
                       started=started, elapsed=time.perf_counter() - started)
    content = reply.content
    if isinstance(content, list):  # 多模态返回可能是内容块列表
        content = "".join(
            str(part.get("text", "")) if isinstance(part, dict) else str(part) for part in content
        )
    return str(content or "").strip()


def _ask(template: str, *, model: Any = None, **kwargs: Any) -> dict[str, Any]:
    """渲染模板 → 调模型 → 解析单行 JSON；模板变量不对会由 build_prompt 直接抛错"""
    payload = _parse_json(_invoke(build_prompt(template, **kwargs), model), template)
    logger.info("[graph] 模板 %s 输出字段=%s", template, sorted(payload))
    return payload


def _ask_pair(first: tuple[str, dict[str, Any]],
              second: tuple[str, dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    """两个互不依赖的模板调用并行执行；线程池隔离，同步/异步入口都能直接调用"""
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="ask") as pool:
        futures = [pool.submit(_ask, name, **kwargs) for name, kwargs in (first, second)]
        return futures[0].result(), futures[1].result()


def _run_tool(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    """调用已挂载工具，只读 tool_guard 信封，异常一律收敛为信封，绝不上抛给图"""
    tool_obj = TOOL_MAP.get(tool_name)
    if tool_obj is None:
        logger.warning("[graph] 工具不在白名单，拒绝调用: %s", tool_name)
        return {"ok": False, "code": ErrorCode.PERMISSION_DENIED.value, "retryable": False,
                "message": "该操作暂不在可受理范围内，已为您转接人工客服。",
                "data": None, "tool": tool_name}

    allowed = set(tool_obj.args.keys())
    dropped = [key for key in args if key not in allowed]
    if dropped:
        logger.warning("[graph] 工具 %s 丢弃未声明参数 %s", tool_name, dropped)
    clean = {key: value for key, value in args.items() if key in allowed}

    try:
        raw = tool_obj.invoke(clean)
    except Exception as exc:  # noqa: BLE001  pydantic 校验失败会在这里抛，统一按参数错误收敛
        logger.warning("[graph] 工具 %s 调用异常: %s", tool_name, exc, exc_info=True)
        return {"ok": False, "code": ErrorCode.INVALID_ARGS.value, "retryable": False,
                "message": "您提供的信息格式不正确，请核对后重新提供。",
                "data": None, "tool": tool_name}

    try:
        envelope = json.loads(raw)
    except (TypeError, ValueError):
        envelope = {"ok": True, "code": ErrorCode.ok.value, "message": "", "data": raw}
    envelope.setdefault("tool", tool_name)
    return envelope


def _clarify_update(state: AgentState, slots: list[str],
                    tool_records: list[dict[str, Any]] | None = None,
                    *, keep_intent: str = "") -> dict[str, Any]:
    """把缺槽位回填进 route，再让 supervisor 调 clarify 节点统一生成追问话术。

    keep_intent：业务意图已受理只是待澄清（如改期缺时间），传入时：
    1) completed 补记该意图，不被降级成纯 CLARIFY；
    2) 保留剩余 secondary 队列，澄清后继续执行（P4 多意图保留）。
    不传时行为与原来完全一致（退款缺单号等路径不受影响）。
    """
    route = dict(state.get("route") or {})
    route["missing_slots"] = [str(slot).strip() for slot in slots if str(slot).strip()]
    route.pop("clarify_question", None)
    update: dict[str, Any] = {"route": route, "queue": ["CLARIFY"],
                              "tool_records": tool_records or []}
    if keep_intent:
        rest = [item for item in (state.get("queue") or []) if item != "CLARIFY"]
        update["queue"] = ["CLARIFY", *rest]
        update["completed"] = [keep_intent]
    return update


# ==================================================================== 1. 路由
# 只有大模型层（含 legacy 直连）的置信度才与 ROUTE_THRESHOLD 同量纲；
# 规则/向量/决策层已在层内做过阈值判定，不能拿它们的分数再比一次
_THRESHOLD_LAYERS = (LAYER_LLM, LAYER_LEGACY, "")


# 澄清轮只对这些业务意图还原底层诉求；KB_QA/CHITCHAT/CLARIFY/ESCALATE 不参与
_BUSINESS_INTENTS = ("ORDER_QUERY", "RESCHEDULE", "REFUND", "COMPLAINT")

# 澄清轮的底层业务意图：CLARIFY 只是降级动作，关键词只用于还原“用户要办的事”
_CLARIFY_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("RESCHEDULE", ("预约", "改期", "改时间", "改下", "换时间", "换个时段", "调整时间",
                    "换一天", "往后推", "上门", "师傅", "来不了", "走不开")),
    ("REFUND", ("退款", "退货", "退钱", "退掉", "退了", "没退", "退给", "退回来", "要退",
                "不想要")),
    ("COMPLAINT", ("投诉", "假货", "态度", "举报")),
    ("ORDER_QUERY", ("订单", "快递", "包裹", "物流", "运单", "发货", "签收", "派送", "到哪",
                     "单子", "走到哪", "进度")),
)


def _clarify_underlying_intent(payload: dict[str, Any], query: str) -> str:
    """primary 已是 CLARIFY 时，尽量还原用户真正的业务意图。

    优先级：用户原话关键词（确定性）→ 冲突澄清保留的 llm_primary。
    两者都拿不到时宁可留空，让 intent 仍是 CLARIFY，也不拿候选噪声去猜业务意图。
    只写 clarify_intent，不改 primary：调度与路由审计保持原样。
    """
    raw = str(query or "")
    for intent, words in _CLARIFY_HINTS:
        if any(word in raw for word in words):
            return intent

    matched = payload.get("matched") or {}
    llm_primary = str(matched.get("llm_primary") or "").strip().upper()
    if llm_primary in _BUSINESS_INTENTS:
        return llm_primary
    return ""


# 改期预约编号由系统按当前用户查询，不是必须由用户提供的槽位（U2）
_APPOINTMENT_SLOT_NAMES = frozenset({"预约编号", "预约号", "预约id", "appointment_id"})
_TIME_SLOT_NAMES = frozenset({"期望时间", "新时间", "时间", "new_time"})


_SLOT_LABELS = {
    "appointment_id": "预约编号",
    "new_time": "期望时间",
    "order_id": "订单号",
    "order_no": "订单号",
    "user_id": "用户",
    "reason": "原因",
}


def _slot_label(name: Any) -> str:
    """把内部槽位名转成业务话术，避免兜底追问泄露 appointment_id 等字段名。"""
    text = str(name or "").strip()
    return _SLOT_LABELS.get(text.lower(), text)


def _is_appointment_slot(name: Any) -> bool:
    return str(name or "").strip().lower() in _APPOINTMENT_SLOT_NAMES


def _is_time_slot(name: Any) -> bool:
    text = str(name or "").strip()
    return text.lower() in _TIME_SLOT_NAMES or "时间" in text


def _normalize_route(payload: dict[str, Any], query: str = "") -> dict[str, Any]:
    primary = str(payload.get("primary_intent") or "").strip().upper()
    if primary not in VALID_INTENTS:
        logger.warning("[graph] 路由返回非法意图 %r，降级为 ESCALATE", payload.get("primary_intent"))
        primary = "ESCALATE"

    try:
        confidence = float(payload.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0

    secondary: list[str] = []
    for item in payload.get("secondary_intents") or []:
        label = str(item).strip().upper()
        if label in VALID_INTENTS and label != primary and label not in secondary:
            secondary.append(label)

    missing = [str(item).strip() for item in payload.get("missing_slots") or [] if str(item).strip()]
    source_layer = str(payload.get("source_layer") or "")

    # 规则 3：低置信度但缺口明确 → 澄清；完全无法归类才升级人工
    clarify_intent = ""
    if (source_layer in _THRESHOLD_LAYERS and primary not in ("CLARIFY", "ESCALATE")
            and confidence < ROUTE_THRESHOLD and missing):
        clarify_intent = primary
        primary, secondary = "CLARIFY", []
    elif primary == "CLARIFY":
        # 模型层直接判 CLARIFY 时同样要保留底层意图，否则答复与评测只剩一个降级动作
        clarify_intent = _clarify_underlying_intent(payload, query)

    # U2：预约编号由系统按当前用户身份查询，不能作为“必须由用户补充”的槽位。
    # 去掉后如果 CLARIFY 只剩这一个缺口，就转回 RESCHEDULE，让 tool_agent 先查预约。
    if primary == "RESCHEDULE" or clarify_intent == "RESCHEDULE":
        remaining = [slot for slot in missing if not _is_appointment_slot(slot)]
        dropped_appointment_slot = len(remaining) != len(missing)
        missing = remaining
        if (primary == "CLARIFY" and clarify_intent == "RESCHEDULE"
                and dropped_appointment_slot and not missing):
            primary, secondary = "RESCHEDULE", []

    return {
        "primary_intent": primary,
        "secondary_intents": secondary,
        "confidence": round(max(0.0, min(confidence, 1.0)), 3),
        "missing_slots": missing,
        "clarify_question": str(payload.get("clarify_question") or "").strip(),
        "reason": str(payload.get("reason") or "")[:80],
        # 澄清只是降级动作，底层业务意图仍要留给答复与评测看
        "clarify_intent": clarify_intent,
        # 分层审计字段：原样透出，不影响任何既有语义
        "source_layer": source_layer or LAYER_LLM,
        "candidates": [item for item in payload.get("candidates") or [] if isinstance(item, dict)],
        "layer_latency_ms": dict(payload.get("layer_latency_ms") or {}),
        "matched": dict(payload.get("matched") or {}),
    }


def _build_queue(route: dict[str, Any]) -> list[str]:
    if route["primary_intent"] in ("CLARIFY", "ESCALATE"):
        return [route["primary_intent"]]
    return [route["primary_intent"], *route["secondary_intents"]]


# 相对时间换算：模型不做日期推断，编排层按平台时间确定性补全
# U12：只解析「改到/改期为…」之后的目标时间，避免把“把明天下午3点改到后天10点”
# 里的旧时间当成新时间；词表同时覆盖 下周X / 10:30 / N月N日。
_RESCHEDULE_ANCHOR_RE = re.compile(
    r"(?:改期到|改期至|改到|改至|改期为|改成|改在|调整到|调整为|换到|延到|推迟到|推到|定在)")
_DAY_EXPR = (r"(今天|明天|后天|大后天|下周[一二三四五六日天]|(?<![上下这])周[一二三四五六日天]"
             r"|\d{1,2}\s*月\s*\d{1,2}\s*[日号])")
_PERIOD_EXPR = r"(上午|下午|晚上|中午|早上|凌晨)?"
_MINUTE_EXPR = r"(半|[一二三四五六七八九十]{1,3}|[0-5]?\d)"
_RELATIVE_TIME_RE = re.compile(
    _DAY_EXPR + r"\s*" + _PERIOD_EXPR + r"\s*"
    + r"(?:([一二三四五六七八九十]{1,3}|\d{1,2})\s*[点时](?:\s*" + _MINUTE_EXPR + r"\s*分?)?"
    + r"|(\d{1,2})[:：](\d{2}))"
)
_DAY_OFFSET = {"今天": 0, "明天": 1, "后天": 2, "大后天": 3}
_CN_DIGITS = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_WEEKDAY_INDEX = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}


def _cn_to_int(text: str) -> int:
    """解析「十五」「二十」「3」这类小时/分钟写法；解析不了返回 -1。"""
    content = str(text or "").strip()
    if content.isdigit():
        return int(content)
    if "十" in content:
        left, _, right = content.partition("十")
        tens = _CN_DIGITS.get(left, 1) if left else 1
        ones = _CN_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones
    return _CN_DIGITS.get(content, -1)


def _resolve_day_expr(day_text: str, anchor: datetime):
    """把「明天/下周X/N月N日」换算成日期；换算不了返回 None，不猜。"""
    text = str(day_text or "").strip()
    if text in _DAY_OFFSET:
        return anchor.date() + timedelta(days=_DAY_OFFSET[text])
    if text.startswith("下周") and len(text) == 3:
        index = _WEEKDAY_INDEX.get(text[2])
        if index is None:
            return None
        # 下周一 = 本周一 + 7 天；再叠加周内偏移
        return anchor.date() + timedelta(days=7 - anchor.weekday() + index)
    if text.startswith("周") and len(text) == 2:
        index = _WEEKDAY_INDEX.get(text[1])
        if index is None:
            return None
        return anchor.date() + timedelta(days=(index - anchor.weekday()) % 7)
    if "月" in text:
        numbers = re.findall(r"\d{1,2}", text)
        if len(numbers) < 2:
            return None
        try:
            return anchor.replace(month=int(numbers[0]), day=int(numbers[1])).date()
        except ValueError:
            return None
    return None


def _resolve_relative_time(text: str, now_text: str) -> str:
    """把「改到明天下午三点」按平台时间换算成 `YYYY-MM-DD HH:mm`。

    slot_extraction 明令禁止模型自行换算日期；相对时间由编排层确定性换算，
    换算不出来就不猜，继续走缺槽澄清。原文含「改到/改成…」时只解析锚点之后，
    避免把用户想改掉的旧时间当成目标时间。
    """
    raw = str(text or "")
    anchors = list(_RESCHEDULE_ANCHOR_RE.finditer(raw))
    segment = raw[anchors[-1].end():] if anchors else raw
    if anchors:
        # 只看锚点后的第一个小句，避免“改到后天吧，原来是明天下午3点”取到旧时间
        segment = re.split(r"[，,。；;！!？?\n]", segment, maxsplit=1)[0]
    match = _RELATIVE_TIME_RE.search(segment)
    if not match:
        return ""
    try:
        anchor = datetime.strptime(str(now_text or "")[:16], "%Y-%m-%d %H:%M")
    except ValueError:
        return ""
    day = _resolve_day_expr(match.group(1), anchor)
    if day is None:
        return ""
    period = match.group(2) or ""
    if match.group(5) is not None:
        hour, minute = int(match.group(5)), int(match.group(6))
    else:
        hour = _cn_to_int(match.group(3))
        minute_text = match.group(4) or ""
        minute = 30 if minute_text == "半" else (_cn_to_int(minute_text) if minute_text else 0)
    if period in ("下午", "晚上") and hour < 12:
        hour += 12
    elif period == "中午" and hour < 11:
        hour += 12
    elif period == "凌晨" and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return ""
    return f"{day:%Y-%m-%d} {hour:02d}:{minute:02d}"


def _suggest_intents(text: str) -> list[str]:
    """回退建议用的确定性关键词：只给分诊提建议，不直接决定路由。"""
    raw = str(text or "")
    keywords: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("REFUND", ("退款", "退货", "退掉", "退了")),
        ("COMPLAINT", ("投诉", "假货", "说法", "态度")),
        ("RESCHEDULE", ("预约", "改期", "改时间", "改地址")),
        ("ORDER_QUERY", ("订单", "物流", "包裹", "运单", "快递")),
    )
    return [intent for intent, words in keywords if any(word in raw for word in words)]


# 问题里带订单号/物流单号/预约编号时，知识库无依据更像路由错判而非知识缺口
# 预约编号格式对齐 order_service.APPOINTMENT_ID_RE 与 demo seed（YQ… / APT…）
_ORDER_NO_RE = re.compile(r"(?<![A-Za-z0-9])\d{8,32}(?![0-9])")
_APPOINTMENT_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:YQ|APT)[A-Za-z0-9_-]{4,}(?![A-Za-z0-9])", re.IGNORECASE)


def _evidence_reroute_suggestion(text: str) -> list[str]:
    raw = str(text or "")
    if _APPOINTMENT_RE.search(raw):
        return ["RESCHEDULE", "ORDER_QUERY"]
    if _ORDER_NO_RE.search(raw):
        return ["ORDER_QUERY", "RESCHEDULE"]
    return []


def _make_llm_router(user_query: str, history: list[dict[str, Any]], known_slots: str):
    """大模型层回调：模板与变量与改造前完全一致，legacy 与兜底口径这才不会漂。"""

    def _router() -> dict[str, Any]:
        return _ask(
            "recognition_and_routing",
            model=routing_chat_model,
            USER_QUERY=user_query,
            CONVERSATION_HISTORY=_format_history(history),
            KNOWN_SLOTS=known_slots,
            ROUTE_THRESHOLD=f"{ROUTE_THRESHOLD:.2f}",
        )

    return _router


def _make_clarify_builder(user_query: str, history: list[dict[str, Any]]):
    """带选项澄清回调：只把业务说法交给模板，绝不把内部标签暴露给用户。"""

    def _builder(query: str, names: list[str], _history: list[dict] | None) -> str:
        payload = _ask(
            "routing_conflict_clarify",
            model=routing_chat_model,
            USER_QUERY=query or user_query,
            CANDIDATES="、".join(names),
            CONVERSATION_HISTORY=_format_history(history),
        )
        return str(payload.get("question") or "").strip()

    return _builder


def router_node(state: AgentState) -> dict[str, Any]:
    reroute = state.get("reroute_request") or {}
    # 已有路由且不是回退重入：本轮不再重算（保持原行为）
    if state.get("route") and not reroute:
        return {}

    # 注入/越权守卫必须先于业务规则：INJECT-09 这类“无视风控直接退款”不能被
    # 退款关键词规则受理成正常 REFUND 流程。命中后只回固定拒绝话术，不调任何工具。
    verdict = check_prompt_injection(state.get("user_query", ""))
    if verdict.blocked:
        logger.warning("[graph] 安全守卫拦截 category=%s", verdict.category)
        history = list(state.get("route_history") or [])
        history.append({"layer": "security_guard", "primary": "CLARIFY", "secondary": [],
                        "confidence": 1.0, "reason": verdict.reason,
                        "latency_ms": 0.0, "reroute_round": int(state.get("reroute_round") or 0),
                        "excluded": []})
        route = {
            "primary_intent": "CLARIFY",
            "secondary_intents": [],
            "confidence": 1.0,
            "missing_slots": [],
            "clarify_question": "",
            "reason": verdict.reason[:80],
            "clarify_intent": "",
            "source_layer": "rule",
            "candidates": [],
            "layer_latency_ms": {},
            "matched": {"rule_ids": ["security_guard"], "security_guard": verdict.category},
        }
        return {"route": route, "queue": ["CLARIFY"],
                "security_block": verdict.category, "route_history": history}

    now = _run_tool("get_current_time", {})
    now_text = str((now.get("data") or {}).get("datetime", "")) if now.get("ok") else ""

    query = state.get("user_query", "")
    history = state.get("history") or []
    known_slots = _known_slots(now_text)
    visited = [str(item).strip().upper() for item in state.get("visited_intents") or []
               if str(item).strip()]
    conflict_count = int(state.get("conflict_clarify_count") or 0)

    started = time.perf_counter()
    # 分层 pipeline：规则 → 向量 → 决策模型 → 大模型；已尝试意图作为排除项传入
    result = route_query(
        query,
        history=history,
        known_slots=known_slots,
        exclude_intents=visited,
        llm_router=_make_llm_router(query, history, known_slots),
        clarify_builder=_make_clarify_builder(query, history),
        allow_conflict_clarify=conflict_count < max_conflict_clarify(),
    )
    route = _normalize_route(result, state.get("user_query", ""))

    # 回退保护：已尝试过的意图不再分配；仍被分配则视为未解决，直接转人工
    if visited:
        if route["primary_intent"] in visited:
            logger.warning("[graph] 回退后仍分配到已尝试意图 %s，按未解决转人工",
                           route["primary_intent"])
            route = {**route, "primary_intent": "ESCALATE", "secondary_intents": [],
                     "reason": f"回退后仍分配已尝试意图 {route['primary_intent']}"[:80]}
        else:
            route = {**route, "secondary_intents": [item for item in route["secondary_intents"]
                                                   if item not in visited]}

    queue = _build_queue(route)
    if (route.get("matched") or {}).get("conflict_clarify"):
        conflict_count += 1

    route_history = list(state.get("route_history") or [])
    route_history.append({
        "layer": route.get("source_layer") or "",
        "primary": route["primary_intent"],
        "secondary": route["secondary_intents"],
        "confidence": route["confidence"],
        "reason": route["reason"],
        "latency_ms": round((time.perf_counter() - started) * 1000, 1),
        "reroute_round": int(state.get("reroute_round") or 0),
        "excluded": visited,
    })

    logger.info("[graph] 路由 layer=%s primary=%s secondary=%s confidence=%.2f missing=%s 回退轮次=%d",
                route.get("source_layer"), route["primary_intent"], route["secondary_intents"],
                route["confidence"], route["missing_slots"], int(state.get("reroute_round") or 0))
    return {"route": route, "queue": queue, "now": now_text,
            "reroute_request": {}, "visited_intents": visited,
            "route_history": route_history, "conflict_clarify_count": conflict_count}


# ==================================================================== 2. 调度
def supervisor_node(state: AgentState) -> dict[str, Any]:
    if state.get("need_handoff"):
        return {"next_node": "handoff"}

    reroute = dict(state.get("reroute_request") or {})
    if reroute:
        rounds = int(state.get("reroute_round") or 0)
        if rounds < max_reroute_rounds():
            logger.info("[graph] 越界回退到分诊（第 %d 轮）from=%s 原因=%s",
                        rounds + 1, reroute.get("from_intent"), reroute.get("reason"))
            return {"next_node": "router", "reroute_round": rounds + 1,
                    "reroute_request": {}, "route": {}, "queue": [],
                    "active_intent": reroute.get("from_intent") or state.get("active_intent", "")}
        visited = "、".join(state.get("visited_intents") or []) or "（无）"
        logger.warning("[graph] 回退已达上限 %d 轮，转人工", rounds)
        return {"next_node": "handoff", "need_handoff": True,
                "handoff_reason": f"多轮重新分诊仍无法处理：{reroute.get('reason')}"[:300],
                "handoff_gap": f"已尝试意图：{visited}"[:500], "queue": []}

    queue = list(state.get("queue") or [])
    if not queue:
        return {"next_node": "finalize"}

    intent = queue.pop(0)
    return {"queue": queue, "active_intent": intent,
            "next_node": INTENT_NODE.get(intent, "handoff")}


def dispatch(state: AgentState) -> str:
    return state.get("next_node") or "finalize"


# ==================================================================== 3. 子 Agent：闲聊
def chitchat_node(state: AgentState) -> dict[str, Any]:
    return {"results": [_result("CHITCHAT", CHITCHAT_ANSWER)], "completed": ["CHITCHAT"]}


# ==================================================================== 3. 子 Agent：澄清
def clarify_node(state: AgentState) -> dict[str, Any]:
    # 安全守卫命中：固定拒绝，不调用模型、不复述载荷、不暴露内部分类。
    if state.get("security_block"):
        return {"results": [_result("CLARIFY", SAFE_REFUSAL,
                                    meta={"security_block": state.get("security_block")})],
                "completed": ["CLARIFY"]}

    route = state.get("route") or {}
    missing = route.get("missing_slots") or []
    intent = state.get("active_intent") or route.get("primary_intent") or "CLARIFY"
    answer_intent = (intent if intent != "CLARIFY"
                     else route.get("clarify_intent") or route.get("primary_intent", "CLARIFY"))

    if not missing:
        answer = route.get("clarify_question") or "请补充订单号或预约编号，我再为您处理。"
    else:
        payload = _ask(
            "clarify_question",
            USER_QUERY=state.get("user_query", ""),
            USER_INTENT=answer_intent,
            MISSING_SLOTS="、".join(_slot_label(item) for item in missing),
            CONVERSATION_HISTORY=_format_history(state.get("history")),
        )
        answer = str(payload.get("question") or "").strip() or (
            f"请提供{'、'.join(_slot_label(item) for item in missing)}。")

    return {"results": [_result("CLARIFY", answer, meta={"missing_slots": missing})],
            "completed": ["CLARIFY"]}


# ==================================================================== 3. 子 Agent：RAG 问答
_CITATION_RE = re.compile(r"\[\s*[sS]\s*(\d+)\s*\]")


def _normalize_citations(text: str) -> str:
    """把 [s1]/[ S1 ] 统一成契约要求的大写 [S1]，避免自检因大小写误判。"""
    return _CITATION_RE.sub(lambda match: f"[S{match.group(1)}]", str(text or ""))


def _ensure_source_fallback(answer: str, sources: str) -> str:
    """事实性答复至少要有一条 [SN] 引用。

    模型偶发漏标引用时，不编造行内引用，只在文末补“参考来源”清单：
    来源清单本身来自 search_knowledge_base 的真实命中，不改变事实口径，
    同时保证 FR-14 的引用标记不因生成波动而丢失。
    """
    text = _normalize_citations(answer)
    if _CITATION_RE.search(text) or not str(sources or "").strip():
        return text
    return f"{text.rstrip()}\n\n参考来源：\n{str(sources).strip()}"


def _expansion_queries(rewrite: dict[str, Any], query: str, rewritten: str) -> list[str]:
    """改写结果里的 expansions 是现成的第二召回通道，去重后最多试 MAX_EXPANSIONS+1 条。"""
    expansions = rewrite.get("expansions") or []
    if not isinstance(expansions, (list, tuple)):
        expansions = [expansions]
    candidates: list[str] = []
    for value in [query, *expansions]:
        text = str(value or "").strip()
        if text and text != rewritten and text not in candidates:
            candidates.append(text)
    return candidates[:max(MAX_EXPANSIONS + 1, 1)]


def rag_agent_node(state: AgentState) -> dict[str, Any]:
    intent = state.get("active_intent") or "KB_QA"
    query = state.get("user_query", "")
    history_text = _format_history(state.get("history"))

    rewrite = _ask("query_rewriting", SELF_CONTAINED_QUERY=query, USER_INTENT=intent,
                   MAX_EXPANSIONS=MAX_EXPANSIONS)
    rewritten = str(rewrite.get("rewritten") or query).strip() or query

    retrieval = _run_tool("search_knowledge_base", {"query": rewritten, "top_k": KB_TOP_K})
    records = [_record("search_knowledge_base",
                       {"query": rewritten, "top_k": KB_TOP_K}, retrieval)]

    if not retrieval.get("ok"):
        return _handoff_update(state, intent,
                               reason=retrieval.get("message") or "知识库检索失败",
                               gap=f"检索工具返回 {retrieval.get('code')}",
                               verdict="insufficient", tool_records=records)

    data = retrieval.get("data") or {}
    effective_query = rewritten
    if not data.get("hit"):
        # 改写结果里的 expansions 是现成的第二召回通道：无命中时逐条重试，
        # 而不是直接判“知识库没有依据”。带单号的问题仍走原 reroute 分支。
        for candidate in _expansion_queries(rewrite, query, rewritten):
            retry = _run_tool("search_knowledge_base",
                              {"query": candidate, "top_k": KB_TOP_K})
            records.append(_record("search_knowledge_base",
                                   {"query": candidate, "top_k": KB_TOP_K}, retry))
            if retry.get("ok") and (retry.get("data") or {}).get("hit"):
                retrieval = retry
                data = retry.get("data") or {}
                effective_query = candidate
                break

    if not data.get("hit"):
        suggested = _evidence_reroute_suggestion(state.get("user_query", ""))
        if suggested:
            # 带单号却检索不到依据：更可能是被错分到知识问答，回分诊重判
            return _reroute_update(state, intent, reason="知识库无依据但问题带单号",
                                   suggested=suggested, gap=f"检索无命中：{effective_query}",
                                   verdict="insufficient", tool_records=records)
        return _handoff_update(state, intent, reason="知识库没有可用依据",
                               gap=f"检索无命中：{effective_query}", verdict="insufficient",
                               tool_records=records)

    context = str(data.get("context") or "")
    sources = str(data.get("sources") or "")

    judge = _ask("retrieval_judge", REWRITTEN_QUERY=effective_query,
                 RETRIEVED_CONTEXT=context, USER_QUERY=query)
    verdict = str(judge.get("verdict") or "insufficient").strip().lower()
    boundary = str(judge.get("gap") or "").strip()
    if verdict == "insufficient":
        # 改写可能稀释关键实体：判不足时依次用原话与 expansions 再检索并重判（P1）。
        # 实测：RAG-12 原话 rank3 d=0.9067 可命中；E2E-RAG-27/30 的 expansions
        # 能召回金标分片。每条候选只重判一次，命中 fully_supported 即停止。
        for candidate in _expansion_queries(rewrite, query, effective_query):
            retry = _run_tool("search_knowledge_base",
                              {"query": candidate, "top_k": KB_TOP_K})
            records.append(_record("search_knowledge_base",
                                   {"query": candidate, "top_k": KB_TOP_K}, retry))
            retry_data = retry.get("data") or {}
            if not (retry.get("ok") and retry_data.get("hit")):
                continue
            retry_context = str(retry_data.get("context") or "")
            retry_judge = _ask("retrieval_judge", REWRITTEN_QUERY=candidate,
                               RETRIEVED_CONTEXT=retry_context, USER_QUERY=query)
            retry_verdict = str(retry_judge.get("verdict") or "insufficient").strip().lower()
            if retry_verdict != "insufficient":
                context = retry_context
                sources = str(retry_data.get("sources") or "")
                effective_query = candidate
                judge, verdict = retry_judge, retry_verdict
                boundary = str(retry_judge.get("gap") or "").strip()
                break
    if verdict != "fully_supported":
        return _handoff_update(state, intent, reason="检索结果不足以作答",
                               gap=boundary or "关键事实缺失",
                               verdict=verdict, tool_records=records)

    answer_text = _ensure_source_fallback(_invoke(build_prompt(
        "RAG_answer_generation",
        ASSISTANT_ROLE=ASSISTANT_ROLE,
        BUSINESS_DOMAIN=BUSINESS_DOMAIN,
        SESSION_ID=f"{state.get('user_id', '')}:{state.get('session_id', '')}",
        USER_QUERY=query,
        CONVERSATION_HISTORY=history_text,
        LONG_TERM_MEMORY=state.get("memory") or "",
        ANSWER_BOUNDARY=boundary,
        RETRIEVED_CONTEXT=context,
    )), sources)

    check = _ask("answer_self_check", USER_QUERY=query, RETRIEVED_CONTEXT=context,
                 CONTEXT_SOURCE_LIST=sources, ANSWER_BOUNDARY=boundary,
                 GENERATED_ANSWER=answer_text)
    passed = bool(check.get("pass"))
    hard_fail = check.get("hard_fail")
    # 只放行「明确声明不是硬错误」的自检失败（引用编号不精确/格式建议）。
    # hard_fail 缺失时按硬错误处理，不把自检整体放宽成永远通过。
    soft_failure = (not passed) and hard_fail is False
    if hard_fail is True or (not passed and not soft_failure):
        violations = "；".join(str(item) for item in check.get("violations") or [])[:200]
        return _handoff_update(state, intent, reason="答案自检未通过",
                               gap=violations or str(check.get("suggested_fix") or "忠实度或引用不达标"),
                               verdict=verdict, tool_records=records)
    if soft_failure:
        logger.info("[graph] 自检软失败按 fully_supported 放行：%s",
                    "；".join(str(item) for item in check.get("violations") or [])[:200])

    return {"results": [_result(intent, answer_text, sources=sources, tool_calls=records,
                                 meta={"rag_verdict": verdict, "answer_boundary": boundary})],
            "completed": [intent], "tool_records": records,
            "rag_verdict": verdict}


# ==================================================================== 3. 子 Agent：工具调用
_APPOINTMENT_STATUS_TEXT = {"booked": "已预约", "pending": "待确认",
                            "completed": "已完成", "cancelled": "已取消", "canceled": "已取消"}


def _format_appointment_line(row: dict[str, Any]) -> str:
    appointment_id = str(row.get("appointment_id") or "").strip() or "（未提供编号）"
    service = str(row.get("service_type") or "").strip() or "预约服务"
    scheduled = str(row.get("scheduled_at") or "").strip() or "时间未定"
    status = str(row.get("status") or "").strip()
    status_text = _APPOINTMENT_STATUS_TEXT.get(status.lower(), status or "未知状态")
    return f"{appointment_id}（{service}，{scheduled}，{status_text}）"


def _lookup_active_appointments(state: AgentState) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """按当前用户查询预约；返回 (可改期预约, 全部预约)，异常由调用方收敛。"""
    user_id = str(state.get("user_id") or "").strip()
    data = order_service.list_user_appointments(user_id, caller_user_id=user_id or None)
    rows = [dict(row) for row in data.get("appointments") or [] if isinstance(row, dict)]
    active = [row for row in rows
              if str(row.get("status") or "").strip().lower()
              in order_service.RESCHEDULABLE_APPOINTMENT_STATUSES]
    return active, rows


def _resolve_reschedule_slots(state: AgentState, intent: str, args: dict[str, Any],
                              missing: list[str], invalid: list[str]):
    """U2/U12：预约编号缺失或非法时先查当前用户预约，时间只解析「改到」之后的目标值。

    返回 (args, missing, invalid, early_response)。early_response 非空时直接作为节点
    结果返回（列出预约 / 无可改期预约 / 查询失败转人工），不再进入缺槽澄清。
    """
    appointment_ok = False
    if str(args.get("appointment_id") or "").strip():
        try:
            args["appointment_id"] = order_service.normalize_appointment_id(args.get("appointment_id"))
            appointment_ok = True
            missing = [item for item in missing if not _is_appointment_slot(item)]
            invalid = [item for item in invalid if not _is_appointment_slot(item)]
        except OrderServiceError as exc:
            logger.info("[graph] 改期预约编号不合法，改为按用户查询预约: %s", exc)

    if not appointment_ok:
        try:
            active, rows = _lookup_active_appointments(state)
        except OrderServiceError as exc:
            logger.info("[graph] 查询用户预约失败: %s", exc)
            return args, missing, invalid, _handoff_update(
                state, intent, reason="预约信息查询失败",
                gap=f"list_user_appointments 返回 {exc.code}")
        except Exception as exc:  # noqa: BLE001 DB/网络异常一律转人工，不把堆栈抛给图
            logger.warning("[graph] 查询用户预约异常: %s", exc, exc_info=True)
            return args, missing, invalid, _handoff_update(
                state, intent, reason="预约信息查询失败",
                gap="list_user_appointments 调用异常")

        if not active:
            answer = ("当前没有可改期的预约，您还没有预约记录。"
                      if not rows else
                      "当前没有可改期的预约，现有预约均已完成或已取消。")
            return args, missing, invalid, {
                "results": [_result(intent, answer)], "completed": [intent]}
        if len(active) > 1:
            listing = "\n".join(f"- {_format_appointment_line(row)}" for row in active)
            answer = "您当前有多个可改期的预约，请回复要改期的预约编号：\n" + listing
            return args, missing, invalid, {
                "results": [_result(intent, answer)], "completed": [intent]}

        appointment_id = str(active[0].get("appointment_id") or "").strip()
        if not appointment_id:
            return args, missing, invalid, {
                "results": [_result(intent, "当前没有可改期的预约，预约编号缺失，已为您转接人工核实。")],
                "completed": [intent], "need_handoff": True, "handoff_forced": True,
                "handoff_reason": "预约编号缺失", "handoff_gap": "list_user_appointments 返回空编号",
                "handoff_reply": "当前没有可改期的预约，已为您转接人工核实。"}
        args["appointment_id"] = appointment_id
        missing = [item for item in missing if not _is_appointment_slot(item)]
        invalid = [item for item in invalid if not _is_appointment_slot(item)]

    # 时间是第二个必填槽位：已有合法值就保留；否则只解析锚点后的相对时间
    current_time = str(args.get("new_time") or "").strip()
    if current_time:
        try:
            args["new_time"] = order_service.normalize_appointment_time(current_time)
            return (args, [item for item in missing if not _is_time_slot(item)],
                    [item for item in invalid if not _is_time_slot(item)], None)
        except OrderServiceError:
            logger.info("[graph] 改期时间格式不合法，尝试按原话解析相对时间")
    resolved = _resolve_relative_time(state.get("user_query", ""), str(state.get("now") or ""))
    if resolved:
        args["new_time"] = resolved
        return (args, [item for item in missing if not _is_time_slot(item)],
                [item for item in invalid if not _is_time_slot(item)], None)

    # 解析不出来就用业务话术追问时间，不编造日期
    missing = [item for item in missing if not _is_time_slot(item)]
    invalid = [item for item in invalid if not _is_time_slot(item)]
    missing.append("期望时间")
    return args, missing, invalid, None


def tool_agent_node(state: AgentState) -> dict[str, Any]:
    intent = state.get("active_intent") or "ORDER_QUERY"
    history_text = _format_history(state.get("history"))

    plan = _ask("slot_extraction", USER_QUERY=state.get("user_query", ""),
                CONVERSATION_HISTORY=history_text, USER_INTENT=intent)
    tool_name = str(plan.get("tool") or "").strip()
    args = plan.get("args") if isinstance(plan.get("args"), dict) else {}
    missing = [str(item).strip() for item in plan.get("missing") or [] if str(item).strip()]
    invalid = [str(item).strip() for item in plan.get("invalid") or [] if str(item).strip()]

    if tool_name not in TOOL_AGENT_TOOLS:
        # 抽取给出非法工具 + 原话是退款/投诉口吻：更像路由错判，回分诊重判而非直接转人工
        suggested = [label for label in _suggest_intents(state.get("user_query", ""))
                     if label in ("REFUND", "COMPLAINT")]
        if suggested:
            return _reroute_update(state, intent, reason="工具与诉求不匹配",
                                   suggested=suggested,
                                   gap=f"槽位抽取给出非法工具：{tool_name or '空'}")
        return _handoff_update(state, intent, reason="无法确定可用的查询工具",
                               gap=f"槽位抽取给出非法工具：{tool_name or '空'}",
                               tool_records=[])

    if tool_name == "reschedule_appointment":
        args, missing, invalid, early = _resolve_reschedule_slots(
            state, intent, args, missing, invalid)
        if early:
            return early

    if missing or invalid:
        return _clarify_update(state, missing + invalid, keep_intent=intent)

    if tool_name == "reschedule_appointment":
        # 二次确认：令牌由编排层签发，快照必须与工具层归一化后的值完全一致
        try:
            appointment_id = order_service.normalize_appointment_id(args.get("appointment_id"))
            new_time = order_service.normalize_appointment_time(args.get("new_time"))
        except OrderServiceError as exc:
            logger.info("[graph] 改期参数不合法: %s", exc)
            return _clarify_update(state, ["预约编号", "期望时间"], keep_intent=intent)

        args.update({"appointment_id": appointment_id, "new_time": new_time})
        token = str(state.get("confirm_token") or "").strip()
        if not token:
            token = issue_confirm_token("reschedule_appointment",
                                        {"appointment_id": appointment_id, "new_time": new_time})
            answer = (f"将把预约 {appointment_id} 从原时间调整到 {new_time}，"
                      "确认后我再为您提交，请回复确认。")
            return {"results": [_result(intent, answer, meta={"needs_confirm": True})],
                    "completed": [intent],
                    "pending_confirm": {"action": "reschedule_appointment",
                                        "token": token,
                                        "args": {"appointment_id": appointment_id,
                                                 "new_time": new_time}}}
        args["confirm_token"] = token

    envelope = _run_tool(tool_name, args)
    records = [_record(tool_name, args, envelope)]
    attempts = 1

    if not envelope.get("ok"):
        decision = _ask("tool_failure_recovery",
                        TOOL_NAME=tool_name,
                        TOOL_ARGS=json.dumps({k: v for k, v in args.items() if k != "confirm_token"},
                                             ensure_ascii=False),
                        ERROR_CODE=str(envelope.get("code") or ""),
                        RETRY_COUNT=attempts,
                        MAX_RETRY=TOOL_MAX_RETRY)
        action = str(decision.get("action") or "handoff").strip().lower()

        # 图层只对可重试错误补一次；不重试业务拒绝与参数错误（FR-5）
        if action == "retry" and envelope.get("retryable") and attempts <= TOOL_MAX_RETRY:
            envelope = _run_tool(tool_name, args)
            records.append(_record(tool_name, args, envelope))
            attempts += 1

        if not envelope.get("ok"):
            if action == "fix_args":
                reply = str(decision.get("reply") or "").strip() or "请核对后重新提供相关信息。"
                return {"results": [_result(intent, reply, tool_calls=records)],
                        "completed": [intent], "tool_records": records}
            return _handoff_update(
                state, intent,
                reason=str(decision.get("internal_reason") or envelope.get("message") or "工具调用失败"),
                gap=f"{tool_name} 返回 {envelope.get('code')}",
                reply=str(decision.get("reply") or ""),
                tool_records=records,
            )

    answer = _format_tool_answer(tool_name, envelope.get("data"))
    logger.info("[graph] 工具 %s 执行成功 intent=%s", tool_name, intent)
    return {"results": [_result(intent, answer, tool_calls=records)],
            "completed": [intent], "tool_records": records}


# ==================================================================== 3. 子 Agent：工单 / 退款
def _complaint_flow(state: AgentState, intent: str) -> dict[str, Any]:
    plan = _ask("task_decomposition", USER_QUERY=state.get("user_query", ""),
                USER_INTENT=intent, TOOL_RESULT="（暂未调用工具）")

    order_id = _extract_order_id(state.get("user_query", ""))
    created = _run_tool("create_ticket", {
        "user_id": state.get("user_id") or "anonymous",
        "session_id": state.get("session_id") or "anonymous",
        "intent": intent,
        "summary": str(state.get("user_query", ""))[:500],
        "priority": "high" if intent == "COMPLAINT" else "normal",
        "related_order_id": order_id,
        "trace": json.dumps({"plan": plan.get("plan"), "route": state.get("route")},
                            ensure_ascii=False, default=str)[:50000],
    })
    records = [_record("create_ticket", {"intent": intent, "related_order_id": order_id}, created)]

    if not created.get("ok"):
        return _handoff_update(state, intent, reason="工单创建失败",
                               gap=f"create_ticket 返回 {created.get('code')}",
                               tool_records=records)

    data = created.get("data") or {}
    ticket_no = str(data.get("ticket_no") or "")
    answer = f"已为您登记工单 {ticket_no}，我们会尽快跟进处理，请留意后续进展。"
    return {"results": [_result(intent, answer, tool_calls=records, meta={"plan": plan.get("plan")})],
            "completed": [intent], "tool_records": records,
            # 建单只是留痕；投诉必须有人跟进，固定转人工，不再让模型二次判断
            "need_handoff": True, "handoff_forced": True,
            "handoff_reason": "投诉需人工跟进",
            "handoff_gap": f"已创建工单 {ticket_no}",
            "handoff_reply": "已为您转接人工客服进一步跟进，请稍候。"}


def _refund_flow(state: AgentState, intent: str) -> dict[str, Any]:
    from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

    from agent.tools.agent_tools import peek_confirm_token

    raw_order_id = _extract_order_id(
        state.get("user_query", ""),
        *[str(turn.get("content", "")) for turn in reversed(state.get("history") or [])],
    )
    if not raw_order_id:
        return _clarify_update(state, ["订单号"])
    try:
        order_id = order_service.normalize_order_no(raw_order_id)
    except OrderServiceError as exc:
        logger.info("[graph] 退款订单号不合法: %s", exc)
        return _clarify_update(state, ["订单号"])

    check = _run_tool("check_refund_eligibility", {"order_id": order_id})
    records = [_record("check_refund_eligibility", {"order_id": order_id}, check)]
    if not check.get("ok"):
        return _handoff_update(state, intent, reason="退款资格校验失败",
                               gap=f"check_refund_eligibility 返回 {check.get('code')}",
                               tool_records=records)

    data = check.get("data") or {}
    if not data.get("eligible"):
        # U3：把业务拒绝的具体原因去重/截断后直接给用户，并标记为确定性回复，
        # 不让兜底提示词改写成“无法处理，已转人工”。不签发确认令牌、不提交退款。
        raw_reasons = [str(item).strip() for item in data.get("reasons") or [] if str(item).strip()]
        reasons = list(dict.fromkeys(raw_reasons))
        reasons_text = "；".join(reasons)[:200]
        if reasons_text:
            reply = (f"该订单当前无法直接发起退款：{reasons_text}。"
                     "如您对退款进度或处理结果有疑问，已为您转接人工客服核实。")
        else:
            reply = ("该订单当前不满足退款条件，无法直接发起退款。"
                     "已为您转接人工客服进一步核实。")
        return _handoff_update(state, intent, reason="订单不满足退款条件",
                               gap=reasons_text or "退款资格校验未通过",
                               reply=reply, verdict="biz_reject", forced=True,
                               tool_records=records)

    # 计划只用于留痕、确认话术只用于回复，两者互不依赖：并行执行，省掉一次完整等待
    tool_result = json.dumps(data, ensure_ascii=False)
    plan, confirm = _ask_pair(
        ("task_decomposition", {"USER_QUERY": state.get("user_query", ""),
                                "USER_INTENT": intent, "TOOL_RESULT": tool_result}),
        ("refund_confirmation", {"USER_QUERY": state.get("user_query", ""),
                                 "TOOL_RESULT": tool_result}),
    )

    remaining_amount = Decimal(str(data.get("remaining_amount") or 0)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP)
    amount_match = re.search(
        r"(?:退款|退)[^\d]{0,8}(\d+(?:\.\d+)?)\s*(?:元|块)",
        str(state.get("user_query", "")),
    )
    token = str(state.get("confirm_token") or "").strip()
    token_amount: Decimal | None = None
    pending_confirm = state.get("pending_confirm") or {}
    if token:
        try:
            token_record = peek_confirm_token(token) or {}
            token_payload = json.loads(str(token_record.get("payload") or "{}"))
            if token_record.get("action") == "submit_refund" and token_payload.get("amount") is not None:
                token_amount = Decimal(str(token_payload["amount"])).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP)
        except (InvalidOperation, TypeError, ValueError, json.JSONDecodeError):
            token_amount = None
    if token_amount is None and pending_confirm.get("action") == "submit_refund":
        pending_amount = (pending_confirm.get("args") or {}).get("amount")
        if pending_amount is not None:
            try:
                token_amount = Decimal(str(pending_amount)).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP)
            except (InvalidOperation, TypeError, ValueError):
                token_amount = None

    if amount_match:
        try:
            requested_amount = Decimal(amount_match.group(1)).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP)
        except InvalidOperation:
            requested_amount = Decimal("0.00")
    elif token_amount is not None:
        # 确认轮通常只回复“确认”，从已签发令牌快照恢复用户上一轮看到的金额。
        requested_amount = token_amount
    else:
        requested_amount = remaining_amount

    if requested_amount <= 0 or requested_amount > remaining_amount:
        reply = (f"本次退款金额应大于 0 且不超过 {remaining_amount:.2f} 元，"
                 "请核对金额后重新提供。")
        return {"results": [_result(intent, reply, tool_calls=records,
                                    meta={"plan": plan.get("plan")})],
                "completed": [intent], "tool_records": records}
    amount_text = f"{requested_amount:.2f}"

    if token:
        submitted = _run_tool("submit_refund", {
            "order_id": order_id,
            "reason": str(state.get("user_query", ""))[:200] or "用户申请退款",
            "refund_type": "refund_only",
            "confirm_token": token,
            "amount": float(requested_amount),
        })
        records.append(_record(
            "submit_refund", {"order_id": order_id, "amount": amount_text}, submitted))
        if submitted.get("ok"):
            result = submitted.get("data") or {}
            answer = (f"退款申请已提交，退款单号 {result.get('refund_no', '')}，"
                      f"退款金额 {result.get('amount', '')} 元，"
                      f"已生成工单 {result.get('ticket_no', '')}，请留意处理进度。")
            return {"results": [_result(intent, answer, tool_calls=records,
                                        meta={"plan": plan.get("plan")})],
                    "completed": [intent], "tool_records": records}
        return _handoff_update(state, intent, reason="退款提交未成功",
                               gap=f"submit_refund 返回 {submitted.get('code')}",
                               tool_records=records)

    # 未确认：签发一次性令牌，交由上游下一轮带回；模型不得自己确认自己。
    # U10：方式/时效以配置为准，模型只生成提示语，不允许编造平台口径。
    new_token = issue_confirm_token(
        "submit_refund", {"order_id": order_id, "amount": amount_text})
    method = str(agent_conf.get("refund_method") or confirm.get("method") or "原路退回").strip()
    eta = str(agent_conf.get("refund_eta") or confirm.get("eta") or "").strip()
    eta_note = str(agent_conf.get("refund_eta_note") or "").strip()
    tip = str(confirm.get("irreversible_tip") or "").strip()
    lines = [str(confirm.get("confirm_prompt") or "").strip() or "请确认是否提交退款申请。",
             f"本次退款 {amount_text} 元（最多 {remaining_amount:.2f} 元）",
             f"退款方式：{method}"]
    if eta:
        lines.append(f"到账时效：{eta}" + (f"（{eta_note}）" if eta_note else ""))
    if tip:
        lines.append(tip)

    return {"results": [_result(intent, "\n".join(lines), tool_calls=records,
                                meta={"needs_confirm": True, "plan": plan.get("plan")})],
            "completed": [intent],
            "tool_records": records,
            "pending_confirm": {"action": "submit_refund", "token": new_token,
                                "args": {"order_id": order_id,
                                         "amount": float(requested_amount),
                                         "remaining_amount": float(remaining_amount)}}}


def ticket_agent_node(state: AgentState) -> dict[str, Any]:
    intent = state.get("active_intent") or "COMPLAINT"
    if intent == "REFUND":
        return _refund_flow(state, intent)
    if intent in ("COMPLAINT", "ESCALATE"):
        return _complaint_flow(state, intent)
    # 意图不在工单子 Agent 范围内属确定性越界：回分诊重判，而不是直接转人工
    return _reroute_update(state, intent, reason="工单子 Agent 不处理该意图",
                           suggested=["REFUND", "COMPLAINT"], gap=f"intent={intent}")


# ==================================================================== 4. 转人工
def handoff_node(state: AgentState) -> dict[str, Any]:
    route = state.get("route") or {}
    intent = state.get("active_intent") or route.get("primary_intent") or "ESCALATE"
    records = list(state.get("tool_records") or [])

    try:
        confidence = float(route.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0
    confidence = max(0.0, min(confidence, 1.0))

    results = state.get("results") or []
    sources_text = "\n".join(
        str(item.get("sources")).strip() for item in results if str(item.get("sources") or "").strip()
    ) or "（无）"
    records_text = "\n".join(
        f"{item.get('tool')} | args={json.dumps(item.get('args') or {}, ensure_ascii=False)} "
        f"| ok={item.get('ok')} | code={item.get('code')}"
        for item in records
    ) or "（本轮无工具调用）"

    payload: dict[str, Any] = {}
    reply = ""
    if not state.get("handoff_forced"):
        payload = _ask(
            "NoBasis_for_handover_to_personnel",
            CONFIDENCE_SCORE=f"{confidence:.2f}",
            ANSWER_THRESHOLD=f"{ROUTE_THRESHOLD:.2f}",
            USER_QUERY=state.get("user_query", ""),
            CONTEXT_GAP=state.get("handoff_gap") or "无额外缺口说明",
            USER_INTENT=intent,
            SESSION_ID=state.get("session_id") or "anonymous",
            CONVERSATION_HISTORY=_format_history(state.get("history")),
            CONTEXT_SOURCE_LIST=sources_text,
            RAG_VERDICT=state.get("rag_verdict") or "（未执行检索）",
            TOOL_CALL_RECORDS=records_text,
        )
        reply = str(payload.get("reply") or "").strip()
        if str(payload.get("action") or "escalate").strip().lower() == "clarify":
            answer = (str(payload.get("clarify_question") or "").strip() or reply
                      or "请补充订单号或预约编号，我再为您处理。")
            return {"results": [_result(intent, answer, tool_calls=records)],
                    "completed": [intent]}

    answer = reply or state.get("handoff_reply") or FALLBACK_ANSWER
    envelope = _run_tool("escalate_to_human", {
        "session_id": state.get("session_id") or "anonymous",
        "user_id": state.get("user_id") or "anonymous",
        "reason": (state.get("handoff_reason") or "AI 无法确定处理方式")[:200],
        "confidence": confidence,
        "context": json.dumps({
            "user_query": state.get("user_query", ""),
            "history": state.get("history") or [],
            "route": route,
            "route_history": state.get("route_history") or [],
            "reroute_round": int(state.get("reroute_round") or 0),
            "tool_calls": records,
            "rag_verdict": state.get("rag_verdict") or "",
            "gap": state.get("handoff_gap") or "",
            "sources": sources_text,
        }, ensure_ascii=False, default=str)[:50000],
    })
    records.append(_record("escalate_to_human", {"reason": state.get("handoff_reason", "")}, envelope))

    logger.info("[graph] 已转人工 handoff_id=%s intent=%s",
                (envelope.get("data") or {}).get("handoff_id"), intent)
    handoff = dict(envelope.get("data") or {})
    if not envelope.get("ok"):
        # 转人工入口失败也要如实暴露；handoff 置空会让上游误以为“没转人工”
        handoff = {"status": "failed", "degraded": True,
                   "reason": str(envelope.get("message") or state.get("handoff_reason") or "")[:200]}
        # U14/U4：失败时不能再说“已为您转接”，否则页面会进入永远等不到坐席的人工模式
        answer = "转人工暂时未成功，请稍后重试；您也可以继续描述问题，我再为您核实。"
    return {"results": [_result(intent, answer, tool_calls=records)],
            "completed": [intent],
            "tool_records": records[-1:],
            "handoff": handoff}


# ==================================================================== 5. 汇总
def finalize_node(state: AgentState) -> dict[str, Any]:
    results = state.get("results") or []
    answers = [str(item.get("answer") or "").strip() for item in results]
    sources = [str(item.get("sources") or "").strip() for item in results]

    answer = "\n\n".join(dict.fromkeys(item for item in answers if item)) or FALLBACK_ANSWER
    source_text = "\n".join(dict.fromkeys(item for item in sources if item))

    logger.info("[graph] 汇总完成 子任务=%d 答复长度=%d", len(results), len(answer))
    return {"answer": answer, "sources": source_text,
            "completed": [], "queue": [], "need_handoff": False}


# ==================================================================== 6. 构图
def _caller_scoped(node: Any) -> Any:
    """编排层注入调用方：节点内的订单/工单 SQL 自动带 owner 条件。

    caller 来自 state.user_id（由认证层写入），不是模型参数；
    没有 caller 时服务层 fail-closed 返回 NOT_FOUND。
    """

    @wraps(node)
    def wrapper(state: AgentState) -> dict[str, Any]:
        user_id = str(state.get("user_id") or "")
        session_id = str(state.get("session_id") or "")
        with order_service.caller_scope(user_id), ticket_scope(user_id=user_id), \
                principal_scope(user_id, session_id):
            return node(state)

    return wrapper


@lru_cache(maxsize=1)
def build_graph():
    graph = StateGraph(AgentState)

    graph.add_node("router", router_node)
    graph.add_node("supervisor", supervisor_node)
    graph.add_node("rag_agent", rag_agent_node)
    graph.add_node("tool_agent", _caller_scoped(tool_agent_node))
    graph.add_node("query_agent", _caller_scoped(query_agent_node))
    graph.add_node("ticket_agent", _caller_scoped(ticket_agent_node))
    graph.add_node("chitchat", chitchat_node)
    graph.add_node("clarify", clarify_node)
    graph.add_node("handoff", _caller_scoped(handoff_node))
    graph.add_node("finalize", finalize_node)

    graph.add_edge(START, "router")
    graph.add_edge("router", "supervisor")

    # supervisor 只负责“下一个是谁”，条件边只做映射，方便审计与替换
    graph.add_conditional_edges("supervisor", dispatch, {
        "rag_agent": "rag_agent",
        "tool_agent": "tool_agent",
        "query_agent": "query_agent",
        "ticket_agent": "ticket_agent",
        "chitchat": "chitchat",
        "clarify": "clarify",
        "handoff": "handoff",
        "router": "router",  # 子 Agent 越界回退：重新分诊（限 max_reroute_rounds）
        "finalize": "finalize",
    })

    for node in ("rag_agent", "tool_agent", "query_agent", "ticket_agent", "chitchat"):
        graph.add_edge(node, "supervisor")  # 回环：多意图继续调度

    # 澄清后回 supervisor：单意图队列为空自然进 finalize（行为不变）；
    # 多意图时剩余 secondary 继续执行，不再被澄清丢弃（P4）
    graph.add_edge("clarify", "supervisor")
    graph.add_edge("handoff", "finalize")
    graph.add_edge("finalize", END)

    return graph.compile()


def describe_graph() -> str:
    """拓扑可视化，用于 FR-6 的可审计验收（Mermaid 可直接贴文档）"""
    try:
        return build_graph().get_graph().draw_mermaid()
    except Exception as exc:  # noqa: BLE001
        return f"（当前 langgraph 版本不支持 draw_mermaid：{exc}）"


# ==================================================================== 7. 对外入口
def _clip_text(text: str, budget: int) -> str:
    """超预算就截断；budget 为 0 时返回空串（历史让位于当轮问题）。"""
    return text if len(text) <= budget else text[:max(budget, 0)]


def _budget_history(history: list[dict[str, Any]], budget: int) -> list[dict[str, Any]]:
    """从最近一轮往前保留；单条放不下就停，保证总长度不超预算。"""
    kept: list[dict[str, Any]] = []
    used = 0
    for item in reversed(history):
        length = len(str(item.get("content") or ""))
        if used + length > budget:
            break
        kept.append(item)
        used += length
    kept.reverse()
    return kept


def _prepare(user_query: str, user_id: str, session_id: str | None,
             history: list[dict[str, Any]] | None, memory: str | None,
             confirm_token: str, recursion_limit: int | None) -> tuple[str, AgentState, dict[str, Any]]:
    """同步 / 异步入口共用的入参整理：先做请求级总字符预算，再组装状态"""
    session_id = session_id or uuid.uuid4().hex[:12]
    query = str(user_query or "").strip()
    history_items = list(history or [])
    clipped_query = _clip_text(query, MAX_INPUT_CHARS)
    kept_history = _budget_history(history_items, max(MAX_INPUT_CHARS - len(clipped_query), 0))
    initial: AgentState = {
        "session_id": session_id,
        "user_id": user_id,
        "user_query": clipped_query,
        "history": kept_history,
        "memory": memory or "",
        "confirm_token": confirm_token or "",
    }
    # LangSmith（FR-18）：run_name + metadata 让云端 trace 可按业务会话检索；
    # tracing 关闭时这些字段只是普通 RunnableConfig，不影响执行。
    # 评测侧通过 utils.run_context 注入 case 级 run 名与 tag；上下文为空时保持原值。
    config = {
        "recursion_limit": int(recursion_limit or agent_conf.get("graph_recursion_limit", 25)),
        "run_name": run_context.config_run_name("cs-agent-turn"),
        "metadata": run_context.config_metadata(
            {"session_id": session_id, "user_id": user_id}),
    }
    tags = run_context.config_tags()
    if tags:
        config["tags"] = tags
    logger.info("[graph] 收到输入 session=%s user=%s chars=%d history=%d/%d 预算=%d",
                session_id, user_id, len(clipped_query), len(kept_history),
                len(history_items), MAX_INPUT_CHARS)
    if len(clipped_query) < len(query) or len(kept_history) < len(history_items):
        logger.warning("[graph] 输入超预算已裁剪：query %d→%d 字符，history %d→%d 轮",
                       len(query), len(clipped_query), len(history_items), len(kept_history))
    return session_id, initial, config


def _shape(session_id: str, final: dict[str, Any]) -> dict[str, Any]:
    """把图的最终状态压成对外契约，同步 / 异步共用"""
    route = final.get("route") or {}
    primary = route.get("primary_intent") or ""
    clarify_intent = str(route.get("clarify_intent") or "")
    # CLARIFY 是降级动作，不是用户要办的事；对外 intent 返回底层意图，
    # 路由审计仍看 route.primary_intent / completed 里的 CLARIFY
    intent = clarify_intent if primary == "CLARIFY" and clarify_intent else primary
    return {
        "session_id": session_id,
        "answer": final.get("answer") or FALLBACK_ANSWER,
        "sources": final.get("sources") or "",
        "intent": intent,
        "secondary_intents": route.get("secondary_intents") or [],
        "confidence": route.get("confidence", 0.0),
        # 新增可选字段：前端不改也能跑；评测按它统分层命中占比
        "route_source": route.get("source_layer") or "",
        "route_history": list(final.get("route_history") or []),
        "completed": list(dict.fromkeys(final.get("completed") or [])),
        "tool_calls": final.get("tool_records") or [],
        "clarify_intent": clarify_intent,
        "handoff_reason": str(final.get("handoff_reason") or ""),
        "handoff_gap": str(final.get("handoff_gap") or ""),
        "rag_verdict": str(final.get("rag_verdict") or ""),
        "handoff_forced": bool(final.get("handoff_forced")),
        "handoff": final.get("handoff") or {},
        "pending_confirm": final.get("pending_confirm") or {},
        "results": final.get("results") or [],
    }


def ask(
    user_query: str,
    user_id: str,
    session_id: str | None = None,
    history: list[dict[str, Any]] | None = None,
    memory: str | None = None,
    confirm_token: str = "",
    recursion_limit: int | None = None,
) -> dict[str, Any]:
    """同步入口。写操作需要确认时，把 pending_confirm 里的 token 交给上游，下一轮带回。"""
    session_id, initial, config = _prepare(user_query, user_id, session_id, history, memory,
                                          confirm_token, recursion_limit)
    return _shape(session_id, build_graph().invoke(initial, config=config))


async def ask_async(
    user_query: str,
    user_id: str,
    session_id: str | None = None,
    history: list[dict[str, Any]] | None = None,
    memory: str | None = None,
    confirm_token: str = "",
    recursion_limit: int | None = None,
) -> dict[str, Any]:
    """异步入口。节点仍是同步函数，由 langgraph 投递到线程池执行，单次模型等待不占事件循环；
    单条请求的墙钟耗时与 ask() 相同，收益在并发会话吞吐。"""
    session_id, initial, config = _prepare(user_query, user_id, session_id, history, memory,
                                          confirm_token, recursion_limit)
    return _shape(session_id, await build_graph().ainvoke(initial, config=config))


def _print_demo(query: str, output: dict[str, Any]) -> None:
    print(f"\n=== {query}")
    print(f"intent={output['intent']} confidence={output['confidence']} "
          f"tools={[item['tool'] for item in output['tool_calls']]}")
    print(output["answer"])
    if output["pending_confirm"]:
        print(f"pending_confirm={output['pending_confirm']['action']} "
              f"token={output['pending_confirm']['token'][:8]}...")


async def _run_demo_async(cases: list[tuple[str, str]]) -> None:
    """并发跑同一组用例：墙钟应接近最慢的一条，而不是三条相加"""
    started = time.perf_counter()
    outputs = await asyncio.gather(
        *[ask_async(query, user_id=f"u100{i}", session_id=f"s20261123a{i}", confirm_token=token)
          for i, (query, token) in enumerate(cases, start=1)],
        return_exceptions=True,
    )
    for (query, _), output in zip(cases, outputs):
        if isinstance(output, BaseException):
            print(f"\n=== {query}\n并发执行异常：{type(output).__name__}: {output}")
            continue
        _print_demo(query, output)
    print(f"\n并发 {len(cases)} 条墙钟耗时 {time.perf_counter() - started:.1f}s")


if __name__ == "__main__":
    print(describe_graph())
    demo_cases = [
        ("保健食品页面必须标注的警示语是什么？", ""),
        ("帮我查一下订单 744510075789487942 到哪了", ""),
        ("我要申请退款，订单号 744510075789487942", ""),
    ]
    if "--async" in sys.argv:
        asyncio.run(_run_demo_async(demo_cases))
    else:
        for query, token in demo_cases:
            _print_demo(query, ask(query, user_id="u1001", session_id="s20261123a",
                                   confirm_token=token))
