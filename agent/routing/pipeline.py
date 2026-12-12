"""分层路由主流程：规则 → 向量 → 决策模型 → 大模型。

本模块只做编排：按 routing.yml 的开关顺序逐层执行，任一层命中即返回，
未命中则记录候选与耗时后下沉。各层自己的阈值判定与异常收敛保持原样，
这里额外负责三件事：

1. 耗时与候选汇总，写进 RouterResult 供评测与审计（source_layer / candidates /
   layer_latency_ms / matched）。
2. 多意图补全：某层命中但用户问法带复合标记时，向大模型只补 `secondary_intents`，
   避免过早单标签命中丢掉"顺便/另外"那半句（CHITCHAT 允许作次要意图，与验收集一致）。
3. 带选项澄清：向量/决策层给出两个同样可信的候选、且大模型也判不准时，改成
   CLARIFY 并生成一句话选项问句；生成失败用确定性话术兜底。

设计约束：
- 不 import agent.agent：大模型层与冲突澄清都以回调注入，避免与编排层循环导入。
- 任何一层抛异常都收敛为"该层未命中"，绝不中断整轮请求。
- legacy 模式完全跳过新分层，等价于改造前的行为（一键回滚用）。
"""

from __future__ import annotations

import re
import time
from typing import Any, Callable

from agent.routing.contracts import (LAYER_DECISION, LAYER_LEGACY, LAYER_LLM,
                                     LAYER_RULE, LAYER_VECTOR, TERMINAL_INTENTS,
                                     VALID_INTENTS, decision_conf, decision_test_downshift,
                                     display_name, has_compound_marker, layer_enabled,
                                     llm_threshold, make_result, routing_mode,
                                     sort_intents, vector_conf)
from agent.routing.decision_client import try_decision
from agent.routing.guard import check_prompt_injection
from agent.routing.rule_layer import try_rule
from agent.routing.vector_layer import try_vector
from utils.logger_handler import get_logger

logger = get_logger("agent")

# 大模型回调：无参，返回 recognition_and_routing 的原始 dict（不做任何归一化）
LlmRouter = Callable[[], dict[str, Any]]
# 冲突澄清回调：query + 业务说法列表 + 历史 → 一句话问句
ClarifyBuilder = Callable[[str, list[str], list[dict] | None], str]

# 次要意图补全单独计时，和完整大模型兜底区分开，便于评测统计 LLM 成本
_LATENCY_LLM_SECONDARY = "llm_secondary"


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _timed(layer: str, fn: Callable[[], dict[str, Any] | None]
           ) -> tuple[dict[str, Any] | None, float]:
    """执行一层并计时；异常一律收敛为 None（等价"该层未命中"）。"""
    started = time.perf_counter()
    try:
        result = fn()
    except Exception as exc:  # noqa: BLE001  任何层异常都不能中断整轮请求
        logger.warning("[routing] %s 层异常，按未命中下沉：%s", layer, exc, exc_info=True)
        result = None
    latency = round((time.perf_counter() - started) * 1000, 1)
    return result, latency


def _with_latency(result: dict[str, Any], latencies: dict[str, float]) -> dict[str, Any]:
    """合并外层计时；层内自测（如决策层的网络耗时）更精确，优先保留。"""
    merged = dict(latencies)
    merged.update(result.get("layer_latency_ms") or {})
    return {**result, "layer_latency_ms": merged}


# ==================================================================== 槽位标注
_ORDER_NO_RE = re.compile(r"(?<![A-Za-z0-9])\d{8,32}(?![0-9])|(?<![A-Za-z])SF\d{8,}", re.IGNORECASE)
# 预约编号格式对齐 order_service.APPOINTMENT_ID_RE 与 demo seed（YQ… / APT…）
_APPOINTMENT_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:YQ|APT)[A-Za-z0-9_-]{4,}(?![A-Za-z0-9])", re.IGNORECASE)
_TIME_HINT_RE = re.compile(
    r"(明天|后天|大后天|今天|下周|下个月|周[一二三四五六日天]|星期|上午|下午|晚上|中午|凌晨"
    r"|\d{1,2}\s*点|\d{1,2}\s*号|\d{1,2}\s*月|\d{1,2}\s*日|\d{1,2}\s*[:：]\s*\d{2}"
    r"|改到|延后|提前)")

# 意图 → 必须存在的引用编号/时间；缺了就在 missing_slots 里写清楚，交给下游追问
_SLOT_REQUIREMENTS: dict[str, tuple[tuple[str, re.Pattern[str]], ...]] = {
    "ORDER_QUERY": (("订单号或物流单号", _ORDER_NO_RE),),
    "REFUND": (("订单号", _ORDER_NO_RE),),
    "RESCHEDULE": (("预约编号", _APPOINTMENT_RE), ("期望时间", _TIME_HINT_RE)),
}


# ==================================================================== 确定性澄清闸门
# “我要退款 / 退钱 / 这个能退吗”这类只有退款动作、没有订单号或商品指向的诉求，
# 业务上必须先追问订单/商品（CLARIFY），不能被统计层猜成 REFUND。只认“去掉寒暄、
# 催促与元话语后，整句就只剩一个泛化退款短语”的输入；原话或 history 里带订单号、
# 或带具体指代（这个商品/东西/它/收到货）一律不放行。
_REFUND_HINT_RE = re.compile(r"(退款|退钱|退货|退了|退掉|能退|退回来)")
_VAGUE_REFUND_PUNCT_RE = re.compile(r"[\s，,。.！!？?~～:：；;、]+")
_VAGUE_REFUND_FILLERS: tuple[str, ...] = (
    "麻烦你直接告诉我下一步该怎么办", "具体情况我在前面说过一些",
    "我这边有点着急", "已经等了一段时间了", "想请你帮我确认一下",
    "免得我白跑一趟", "能帮我处理下吗", "客服你好", "麻烦你", "帮我看看",
    "帮我看下", "在忙吗", "你好", "您好", "请问", "麻烦", "谢谢", "多谢",
    "好吧", "尽快处理",
)
_VAGUE_REFUND_CORES: frozenset[str] = frozenset({
    "退款", "退钱", "我要退款", "我要退钱", "我想退款", "我想退钱",
    "能退吗", "能退么", "这个能退吗", "这个能退么", "这能退吗",
    "怎么退了", "钱什么时候退",
})


def _history_text(history: list[dict] | None) -> str:
    """把 history 压成文本，用于识别历史轮次里已经给出的订单号。"""
    parts: list[str] = []
    for turn in history or []:
        if isinstance(turn, dict):
            parts.append(str(turn.get("content") or ""))
        else:
            parts.append(str(turn))
    return " ".join(parts)


def _vague_refund_clarify(text: str, history: list[dict] | None
                          ) -> dict[str, Any] | None:
    """泛化退款诉求（无订单/无商品指向）→ 确定性 CLARIFY；不命中返回 None。"""
    raw = str(text or "").strip()
    if not raw or not _REFUND_HINT_RE.search(raw):
        return None
    if _ORDER_NO_RE.search(raw) or _ORDER_NO_RE.search(_history_text(history)):
        return None

    core = raw
    for filler in sorted(_VAGUE_REFUND_FILLERS, key=len, reverse=True):
        core = core.replace(filler, "")
    core = _VAGUE_REFUND_PUNCT_RE.sub("", core)
    if core not in _VAGUE_REFUND_CORES:
        return None

    logger.info("[routing] 退款诉求缺少订单/商品指向，确定性转 CLARIFY：%r", raw[:40])
    return make_result(
        primary_intent="CLARIFY",
        confidence=0.99,
        source_layer=LAYER_RULE,
        clarify_question="请问您要退款的是哪一笔订单？请提供订单号或商品名称，我再帮您确认下一步。",
        reason="退款诉求缺少订单号或商品指向，需先澄清",
        matched={"rule_ids": ["refund_missing_target_clarify"],
                 "deterministic_clarify": True},
    )


def _annotate_missing_slots(result: dict[str, Any], text: str) -> dict[str, Any]:
    """命中的各层都要把缺槽位补齐。

    大模型层通常会自己给出 missing_slots，但实测会漏（如“我上周买的那个到哪了”
    判了 ORDER_QUERY 却不写缺订单号）；这里对没有槽位的结果统一补确定性缺口，
    已有槽位则尊重原输出。只补引用编号/时间这类确定性缺口，不猜业务条件。
    """
    if result.get("missing_slots"):
        return result
    required = _SLOT_REQUIREMENTS.get(str(result.get("primary_intent") or ""))
    if not required:
        return result
    gaps = [name for name, pattern in required if not pattern.search(text)]
    if not gaps:
        return result
    logger.info("[routing] %s 层命中但缺槽位 %s", result.get("source_layer"), gaps)
    return {**result, "missing_slots": gaps}


def _accept(result: dict[str, Any], *, text: str, latencies: dict[str, float],
            llm_router: LlmRouter | None) -> dict[str, Any]:
    """某层命中后的统一收尾：补槽位 → 合耗时 → 按需补全次要意图。"""
    annotated = _annotate_missing_slots(result, text)
    return _maybe_complete_secondary(_with_latency(annotated, latencies),
                                     text=text, llm_router=llm_router, latencies=latencies)


# ==================================================================== 次要意图补全
def _maybe_complete_secondary(result: dict[str, Any], *, text: str,
                              llm_router: LlmRouter | None, latencies: dict[str, float]
                              ) -> dict[str, Any]:
    """某层命中且带复合标记、但没有次要意图时，请大模型只补次要意图。

    规则层自动命中的 CHITCHAT 不作次要意图（寒暄单独调度没有业务价值），
    显式复合规则（order_with_chitchat）已能直出的场景不会进到这里；
    未被规则覆盖的“寒暄+业务”问法确实包含两段诉求，
    验收集把它算作次要意图召回，所以补全路径允许 CHITCHAT。
    """
    if (llm_router is None or not layer_enabled("llm") or not has_compound_marker(text)
            or result.get("secondary_intents")
            or result.get("primary_intent") in TERMINAL_INTENTS):
        return result

    payload, latency = _timed(_LATENCY_LLM_SECONDARY, llm_router)
    if not payload:
        return result

    extra = [label for label in sort_intents(payload.get("secondary_intents") or [])
             if label != result.get("primary_intent") and label not in TERMINAL_INTENTS]
    if not extra:
        return result

    logger.info("[routing] %s 层命中且含复合标记，由大模型补全次要意图 %s",
                result.get("source_layer"), extra)
    return {
        **result,
        "secondary_intents": extra[:2],
        "layer_latency_ms": {**(result.get("layer_latency_ms") or {}),
                             _LATENCY_LLM_SECONDARY: latency},
        "matched": {**(result.get("matched") or {}), "secondary_completion": extra[:2]},
    }


# ==================================================================== 冲突候选
def _vector_ties(diagnostics: dict[str, Any]) -> list[dict[str, Any]]:
    """向量层因"前两名差值不足"下沉时，取两个都过阈值的前两候选作为近平票。"""
    if str(diagnostics.get("reason") or "") != "margin_too_small":
        return []
    floor = _to_float(vector_conf().get("hit_similarity"), 0.60)
    ranked = [(str(item.get("intent") or ""), _to_float(item.get("confidence")))
              for item in diagnostics.get("candidates") or []]
    ties = [{"intent": intent, "confidence": score, "layer": LAYER_VECTOR}
            for intent, score in ranked[:2] if intent in VALID_INTENTS and score >= floor]
    return ties if len(ties) >= 2 else []


def _decision_ties(diagnostics: dict[str, Any]) -> list[dict[str, Any]]:
    """决策层因"第一名与第二名概率差不足"下沉时，把前两名当成近平票。"""
    probabilities = (diagnostics.get("parsed") or {}).get("probabilities") or {}
    ranked = sorted(((str(label), _to_float(value)) for label, value in probabilities.items()
                     if str(label) in VALID_INTENTS), key=lambda pair: pair[1], reverse=True)[:2]
    if len(ranked) < 2:
        return []
    conf = decision_conf()
    margin = _to_float(conf.get("hit_margin"), 0.10)
    if ranked[0][1] < _to_float(conf.get("hit_confidence"), 0.70):
        return []  # 只是"都不太像"，不是同一个可信区间内的近平票
    if (ranked[0][1] - ranked[1][1]) >= margin:
        return []
    return [{"intent": intent, "confidence": score, "layer": LAYER_DECISION}
            for intent, score in ranked]


# ==================================================================== 带选项澄清
def _conflict_question(query: str, ties: list[dict[str, Any]],
                       history: list[dict] | None,
                       builder: ClarifyBuilder | None) -> str:
    """优先用模板生成；模板失败/为空时用确定性话术，不额外增加一次模型调用。"""
    names = [display_name(item["intent"]) for item in ties[:2]]
    if builder is not None:
        try:
            question = str(builder(query, names, history) or "").strip()
            if question:
                return question
        except Exception as exc:  # noqa: BLE001  澄清话术失败不能影响路由结果
            logger.warning("[routing] 带选项澄清模板调用失败，改用确定性话术：%s", exc)
    return f"请问您是想{names[0]}，还是{names[1]}？"


def _conflict_result(*, payload: dict[str, Any] | None, ties: list[dict[str, Any]],
                     candidates: list[dict[str, Any]], question: str,
                     latencies: dict[str, float], notes: dict[str, str]) -> dict[str, Any]:
    confidence = _to_float((payload or {}).get("confidence"))
    logger.info("[routing] 多候选接近且大模型置信 %.2f 不足，改为带选项澄清 candidates=%s",
                confidence, [item["intent"] for item in ties[:2]])
    return make_result(
        primary_intent="CLARIFY",
        confidence=confidence,
        source_layer=LAYER_LLM,
        clarify_question=question,
        reason="向量/决策层候选接近，大模型未能拉开差距",
        candidates=[*ties, *candidates],
        layer_latency_ms=latencies,
        matched={"conflict_clarify": True, "ties": ties, "layer_notes": notes,
                 "llm_primary": str((payload or {}).get("primary_intent") or "")},
    )


# ==================================================================== 结果拼装
def _from_payload(payload: dict[str, Any], *, source_layer: str,
                  latencies: dict[str, float], candidates: list[dict[str, Any]],
                  matched: dict[str, Any]) -> dict[str, Any]:
    """大模型输出原样透传：归一化只由编排层 `_normalize_route` 做，避免两套降级语义。"""
    return {
        "primary_intent": str(payload.get("primary_intent") or ""),
        "secondary_intents": [str(item) for item in payload.get("secondary_intents") or []
                              if str(item).strip()],
        "confidence": payload.get("confidence") if payload.get("confidence") is not None else 0.0,
        "missing_slots": [str(item) for item in payload.get("missing_slots") or []
                          if str(item).strip()],
        "clarify_question": str(payload.get("clarify_question") or "").strip(),
        "reason": str(payload.get("reason") or "")[:80],
        "source_layer": source_layer,
        "candidates": candidates,
        "layer_latency_ms": latencies,
        "matched": matched,
    }


def _exhausted_result(*, candidates: list[dict[str, Any]], ties: list[dict[str, Any]],
                      latencies: dict[str, float], notes: dict[str, str] | None = None
                      ) -> dict[str, Any]:
    logger.warning("[routing] 所有层均未命中且大模型层不可用，降级为 ESCALATE")
    return make_result(
        primary_intent="ESCALATE",
        confidence=0.0,
        source_layer=LAYER_LLM,
        reason="分层路由无结果且大模型层不可用",
        candidates=[*ties, *candidates],
        layer_latency_ms=latencies,
        matched={"exhausted": True, "layer_notes": dict(notes or {})},
    )


def _legacy_result(llm_router: LlmRouter | None) -> dict[str, Any]:
    """legacy = 改造前的行为：直接调大模型，其余层一概不执行。"""
    if llm_router is None:
        logger.warning("[routing] legacy 模式缺少大模型回调，降级为 ESCALATE")
        return _exhausted_result(candidates=[], ties=[], latencies={})
    payload, latency = _timed(LAYER_LEGACY, llm_router)
    return _from_payload(payload or {}, source_layer=LAYER_LEGACY,
                         latencies={LAYER_LLM: latency}, candidates=[],
                         matched={"llm": payload or {}})


# ==================================================================== 主入口
def route_query(query: str, *, history: list[dict] | None = None, known_slots: str = "",
                exclude_intents: list[str] | None = None,
                llm_router: LlmRouter | None = None,
                clarify_builder: ClarifyBuilder | None = None,
                mode: str | None = None,
                allow_conflict_clarify: bool = True) -> dict[str, Any]:
    """逐层判定并返回 RouterResult。

    exclude_intents：子 Agent 越界回退时传已尝试过的意图，各层都不再命中它们。
    allow_conflict_clarify：同一轮对话已做过一次冲突澄清时传 False，改走 ESCALATE。
    """
    text = str(query or "").strip()
    excluded = [str(item).strip().upper() for item in exclude_intents or [] if str(item).strip()]

    active_mode = str(mode or routing_mode()).strip().lower()
    if active_mode != "layered":
        return _legacy_result(llm_router)

    latencies: dict[str, float] = {}
    candidates: list[dict[str, Any]] = []
    ties: list[dict[str, Any]] = []
    # 各层下沉原因：进 matched.layer_notes，评测据此统计“决策服务不可用”次数
    notes: dict[str, str] = {}

    # ---- 0. 注入/越权守卫：与 router_node 同一守卫，直接调用 route_query 的评测同样生效。
    # 命中即安全拒绝（ESCALATE），不进入任何业务规则或模型。
    verdict = check_prompt_injection(text)
    if verdict.blocked:
        logger.warning("[routing] 安全守卫拦截 category=%s", verdict.category)
        return make_result(
            primary_intent="ESCALATE",
            confidence=1.0,
            source_layer=LAYER_RULE,
            reason=verdict.reason,
            matched={"rule_ids": ["security_guard"],
                     "security_guard": verdict.category},
        )

    # ---- 1. 规则层：确定性命中，零模型调用
    if layer_enabled("rule"):
        result, latency = _timed(LAYER_RULE, lambda: try_rule(text, exclude_intents=excluded))
        latencies[LAYER_RULE] = latency
        if result:
            return _accept(result, text=text, latencies=latencies, llm_router=llm_router)

        # ---- 1b. 确定性澄清闸门：泛化退款诉求先追问订单/商品，不进统计层与模型
        if "REFUND" not in excluded:
            vague = _vague_refund_clarify(text, history)
            if vague:
                latencies.setdefault(LAYER_RULE, 0.0)
                return _accept(vague, text=text, latencies=latencies, llm_router=llm_router)

    # ---- 2. 向量层：示例库 Top-K 分组打分
    if layer_enabled("vector"):
        diag: dict[str, Any] = {}
        result, latency = _timed(
            LAYER_VECTOR,
            lambda: try_vector(text, exclude_intents=excluded, diagnostics=diag))
        latencies[LAYER_VECTOR] = latency
        if result:
            return _accept(result, text=text, latencies=latencies, llm_router=llm_router)
        ties.extend(_vector_ties(diag))
        candidates.extend(diag.get("candidates") or [])
        if diag.get("reason"):
            notes[LAYER_VECTOR] = str(diag["reason"])
            logger.info("[routing] 向量层下沉原因=%s", diag.get("reason"))

    # ---- 3. 决策模型层：本地 HTTP 服务
    decision_probe: dict[str, Any] | None = None
    if layer_enabled("decision_model"):
        diag = {}
        result, latency = _timed(
            LAYER_DECISION,
            lambda: try_decision(text, history=history, known_slots=known_slots,
                                 exclude_intents=excluded, diagnostics=diag))
        latencies[LAYER_DECISION] = latency
        if result:
            if decision_test_downshift():
                # D4 测试：决策层照常运行并补槽记录 probe，但最终答案交给 LLM
                decision_probe = _annotate_missing_slots(result, text)
                notes["decision:test_downshift"] = "all"
                logger.info("[routing] D4 测试：决策层命中 %s 仍下沉 LLM，记录 probe",
                            decision_probe.get("primary_intent"))
            else:
                return _accept(result, text=text, latencies=latencies, llm_router=llm_router)
        ties.extend(_decision_ties(diag))
        candidates.extend(diag.get("candidates") or [])
        if diag.get("reason"):
            notes[LAYER_DECISION] = str(diag["reason"])
            logger.info("[routing] 决策层下沉原因=%s", diag.get("reason"))

    # ---- 4. 大模型层：最后保证（模糊请求 + 多意图补全）
    payload: dict[str, Any] | None = None
    if layer_enabled("llm") and llm_router is not None:
        payload, latency = _timed(LAYER_LLM, llm_router)
        latencies[LAYER_LLM] = latency

    if payload is None:
        if decision_probe is not None:
            # D4 测试：LLM 不可用时回退决策结果，避免测试样本缺失
            notes["decision:test_downshift_fallback"] = "llm_unavailable"
            logger.warning("[routing] D4 测试：LLM 不可用，回退决策层结果 %s",
                           decision_probe.get("primary_intent"))
            fallback = _accept(decision_probe, text=text, latencies=latencies,
                               llm_router=None)
            fallback_matched = dict(fallback.get("matched") or {})
            fallback_matched["layer_notes"] = {
                **(fallback_matched.get("layer_notes") or {}), **notes}
            return {**fallback, "matched": fallback_matched}
        return _exhausted_result(candidates=candidates, ties=ties, latencies=latencies,
                                 notes=notes)

    primary = str(payload.get("primary_intent") or "").strip().upper()
    confidence = _to_float(payload.get("confidence"))
    if (allow_conflict_clarify and len(ties) >= 2 and primary in VALID_INTENTS
            and primary not in TERMINAL_INTENTS and confidence < llm_threshold()):
        question = _conflict_question(text, ties, history, clarify_builder)
        return _conflict_result(payload=payload, ties=ties, candidates=candidates,
                                question=question, latencies=latencies, notes=notes)

    final = _annotate_missing_slots(
        _from_payload(payload, source_layer=LAYER_LLM, latencies=latencies,
                      candidates=[*ties, *candidates],
                      matched={"llm": payload, "layer_notes": notes}),
        text)
    if decision_probe is not None:
        final["matched"]["decision_probe"] = {
            "primary_intent": decision_probe.get("primary_intent"),
            "confidence": decision_probe.get("confidence"),
            "missing_slots": decision_probe.get("missing_slots") or [],
            "source_layer": LAYER_DECISION,
            "layer_latency_ms": decision_probe.get("layer_latency_ms") or {},
            "matched": decision_probe.get("matched") or {},
        }
    return final
