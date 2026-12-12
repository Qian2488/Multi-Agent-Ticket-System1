"""决策模型层：本地 StartLux-Decision 服务的 HTTP 客户端。

服务形态（不进程内加载，避免 Python 3.14 + Blackwell CUDA 兼容风险与显存重复占用）：
    llama-server(8081) ← startlux-decide serve(8090, backend=llamacpp)
    健康检查 GET /health；推理 POST /v1/systemone

本模块只做三件事：
1. 把路由所需上下文（query / 最近历史 / 已知槽位）压成一次 choice 请求；
2. 按 routing.yml 的阈值判定是否"可信直出"；
3. 把一切异常（连接拒绝、超时、5xx、字段缺失、choice 越界）收敛为"未命中"，
   绝不向上抛——路由层任何一层都不允许打断整轮请求。

熔断口径：连续 failure_threshold 次调用失败 → 冷却 cooldown_seconds 秒；
冷却结束后先做一次健康检查，通过才恢复放量，否则继续熔断。
"""

from __future__ import annotations

import threading
import time
from functools import lru_cache
from typing import Any

from agent.routing.contracts import (HIGH_RISK_INTENTS, LAYER_DECISION, VALID_INTENTS,
                                     decision_conf, has_compound_marker, make_result)
from utils.logger_handler import get_logger

logger = get_logger("agent")

# 与 prompts/recognition_and_routing.txt 的 8 标签定义保持同一口径
CRITERIA: dict[str, str] = {
    "KB_QA": "知识、政策、商品咨询，可由知识库回答",
    "ORDER_QUERY": "订单或物流状态查询",
    "RESCHEDULE": "修改预约、改期、改地址",
    "REFUND": "退款或退货申请",
    "COMPLAINT": "投诉",
    "CHITCHAT": "闲聊或与业务无关",
    "CLARIFY": "意图可归属但缺关键信息，需要向用户追问",
    "ESCALATE": "用户明确要求人工，或语义完全超出业务范围",
}

_INSTRUCTIONS = ("为这条电商客服请求选择最合适的处理意图；信息不足或都不合适时不要勉强选择。"
                 "只选一个选项，禁止自造标签。")

# 决策模型主意图只能来自 6 个可执行意图 + 2 个终态；CLARIFY/ESCALATE 属高风险，阈值更高


class _CircuitBreaker:
    """进程内熔断器：够用且无外部依赖，重启即复位。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failures = 0
        self._opened_at: float | None = None
        self._half_open_ready = False

    def allow(self) -> bool:
        with self._lock:
            if self._opened_at is None:
                return True
            if time.monotonic() - self._opened_at < float(decision_conf().get("circuit_breaker",
                                                                             {}).get("cooldown_seconds", 60)):
                return False
            # 冷却结束：只放行一次探活，探活成功才真正复位
            self._half_open_ready = True
            return True

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_at = None
            self._half_open_ready = False

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            threshold = int(decision_conf().get("circuit_breaker", {}).get("failure_threshold", 3) or 3)
            if self._failures >= threshold and self._opened_at is None:
                self._opened_at = time.monotonic()
                logger.warning("[routing] 决策服务连续失败 %d 次，熔断 %ss", self._failures,
                               decision_conf().get("circuit_breaker", {}).get("cooldown_seconds", 60))

    @property
    def state(self) -> dict[str, Any]:
        with self._lock:
            return {"failures": self._failures, "open": self._opened_at is not None,
                    "opened_at": self._opened_at}


_BREAKER = _CircuitBreaker()


def reset_circuit_breaker() -> None:
    """测试与运维用：强制复位熔断器。"""
    _BREAKER.record_success()


def reset_client() -> None:
    """清空缓存的 httpx.Client（改了 base_url / 超时后需要重建）。"""
    _client.cache_clear()
    check_health._cache = (False, 0.0)  # type: ignore[attr-defined]


def breaker_open() -> bool:
    return _BREAKER.state["open"]


@lru_cache(maxsize=1)
def _client():
    import httpx

    conf = decision_conf()
    timeout = httpx.Timeout(
        timeout=float(conf.get("read_timeout_ms", 2500) or 2500) / 1000.0,
        connect=float(conf.get("connect_timeout_ms", 500) or 500) / 1000.0,
    )
    return httpx.Client(base_url=str(conf.get("base_url") or "http://127.0.0.1:8090"),
                        timeout=timeout)


def _format_history(history: list[dict] | None, max_chars: int) -> str:
    """历史只保留最近若干轮：llama-server 上下文 4096，必须留足余量。"""
    if not history:
        return ""
    lines: list[str] = []
    for item in history[-8:]:
        role = str(item.get("role") or "user")
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        lines.append(f"{'客服' if role in ('assistant', 'ai', 'system') else '用户'}: {content}")
    text = "\n".join(lines)
    return text[-max_chars:] if max_chars > 0 else text


def build_payload(query: str, *, history: list[dict] | None = None, known_slots: str = "",
                  exclude_intents: list[str] | None = None) -> dict[str, Any]:
    conf = decision_conf()
    max_chars = int(conf.get("max_state_chars", 1500) or 1500)
    excluded = {str(item).strip().upper() for item in exclude_intents or []}
    criteria = {label: desc for label, desc in CRITERIA.items() if label not in excluded}

    history_text = _format_history(history, max_chars // 2)
    known_text = str(known_slots or "").strip()
    query_text = str(query or "").strip()
    # 预算分配：query 优先，其次已知槽位，最后历史；超限按字符截断而不是报错
    budget = max(max_chars - len(query_text), 200)
    known_text = known_text[:budget // 2]
    history_text = history_text[:budget]

    return {
        "state": {
            "query": query_text,
            "history": history_text,
            "known_slots": known_text,
        },
        "questions": {
            "intent": {
                "type": "choice",
                "instructions": _INSTRUCTIONS if not excluded else
                              _INSTRUCTIONS + f"（本次不要选择：{'、'.join(sorted(excluded))}）",
                "criteria": criteria,
            },
        },
        "think_mode": str(conf.get("think_mode") or "auto"),
        "gate": float(conf.get("gate", 0.55) or 0.55),
        "think_budget": int(conf.get("think_budget", 512) or 512),
        "none_check": bool(conf.get("none_check", True)),
        "return_details": False,
    }


def parse_response(payload: Any) -> dict[str, Any] | None:
    """服务原生结构 → 本层内部结构；任何结构异常都返回 None 表示未命中。"""
    try:
        answer = (payload or {}).get("answers", {}).get("intent") or {}
        choice = str(answer.get("choice") or "").strip().upper()
        if not choice:
            return None
        probabilities = {str(k).strip().upper(): float(v)
                         for k, v in (answer.get("probabilities") or {}).items()}
        return {
            "choice": choice,
            "confidence": float(answer.get("confidence") or 0.0),
            "none_probability": float(answer.get("none_probability") or 0.0),
            "probabilities": probabilities,
            "model": str((payload or {}).get("model") or ""),
        }
    except (TypeError, ValueError, AttributeError):
        return None


def judge(parsed: dict[str, Any] | None, *, query: str,
          exclude_intents: list[str] | None = None) -> tuple[str, str] | None:
    """按配置阈值判定是否可信；返回 (intent, reason) 或 None。"""
    if not parsed:
        return None
    conf = decision_conf()
    excluded = {str(item).strip().upper() for item in exclude_intents or []}
    choice = parsed["choice"]
    confidence = parsed["confidence"]
    probabilities = parsed.get("probabilities") or {}

    if choice not in VALID_INTENTS or choice in excluded:
        logger.info("[routing] 决策层 choice=%s 非法或已排除，下沉", choice)
        return None

    none_max = float(conf.get("none_probability_max", 0.20) or 0.20)
    if parsed["none_probability"] >= none_max:
        logger.info("[routing] 决策层 none_probability=%.2f ≥ %.2f，下沉",
                    parsed["none_probability"], none_max)
        return None

    high_risk = choice in HIGH_RISK_INTENTS
    threshold = float(conf.get("hit_confidence_high_risk", 0.80) if high_risk
                      else conf.get("hit_confidence", 0.70))
    if confidence < threshold:
        logger.info("[routing] 决策层 confidence=%.2f < %.2f（%s），下沉",
                    confidence, threshold, choice)
        return None

    others = sorted((value for label, value in probabilities.items() if label != choice), reverse=True)
    runner_up = others[0] if others else 0.0
    hit_margin = float(conf.get("hit_margin", 0.10) or 0.10)
    if runner_up and (confidence - runner_up) < hit_margin:
        logger.info("[routing] 决策层 top1-top2=%.2f < %.2f，下沉（%s vs 次高）",
                    confidence - runner_up, hit_margin, choice)
        return None

    # 复合标记 + 次高概率不低：不抢答主意图，交给 LLM 补全 secondary_intents
    if has_compound_marker(query) and runner_up >= 0.15:
        logger.info("[routing] 决策层遇复合标记且次高概率 %.2f，下沉补全次意图", runner_up)
        return None

    return choice, f"决策模型 {choice} 置信 {confidence:.2f}"


def check_health(*, force: bool = False) -> bool:
    """健康检查：失败只记 warning，不阻塞调用方。结果缓存 30s 避免每个请求都探活。"""
    conf = decision_conf()
    now = time.monotonic()
    cached = getattr(check_health, "_cache", None)
    if not force and cached and now - cached[1] < 30:
        return cached[0]
    import httpx

    try:
        response = _client().get(str(conf.get("health_endpoint") or "/health"),
                                timeout=float(conf.get("health_timeout_ms", 2000) or 2000) / 1000.0)
        healthy = response.status_code < 500
    except httpx.HTTPError as exc:
        logger.warning("[routing] 决策服务健康检查失败：%s", exc)
        healthy = False
    check_health._cache = (healthy, time.monotonic())  # type: ignore[attr-defined]
    return healthy


def try_decision(query: str, *, history: list[dict] | None = None, known_slots: str = "",
                 exclude_intents: list[str] | None = None,
                 diagnostics: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """尝试决策层直出；未达阈值/熔断/任何异常都返回 None 下沉。"""
    def _record(reason: str, **extra: Any) -> None:
        if diagnostics is not None:
            diagnostics.update({"hit": False, "reason": reason, **extra})

    text = str(query or "").strip()
    if not text:
        _record("empty_query")
        return None
    if not _BREAKER.allow():
        _record("circuit_open")
        return None

    import httpx

    conf = decision_conf()
    started = time.perf_counter()
    try:
        response = _client().post(str(conf.get("endpoint") or "/v1/systemone"),
                                  json=build_payload(text, history=history, known_slots=known_slots,
                                                     exclude_intents=exclude_intents))
        response.raise_for_status()
        raw = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        _BREAKER.record_failure()
        _record("request_failed", error=str(exc))
        logger.warning("[routing] 决策层调用失败，按未命中下沉：%s", exc)
        return None

    _BREAKER.record_success()
    parsed = parse_response(raw)
    latency_ms = round((time.perf_counter() - started) * 1000, 1)
    base = {"parsed": parsed, "latency_ms": latency_ms}

    verdict = judge(parsed, query=text, exclude_intents=exclude_intents)
    if verdict is None:
        _record("below_threshold", **base)
        return None

    intent, reason = verdict
    probabilities = (parsed or {}).get("probabilities") or {}
    candidates = [{"intent": label, "confidence": value, "evidence": {"layer": LAYER_DECISION}}
                  for label, value in sorted(probabilities.items(), key=lambda kv: kv[1], reverse=True)[:3]]
    if diagnostics is not None:
        diagnostics.update({"hit": True, "reason": "hit", **base})
    logger.info("[routing] 决策层命中 intent=%s confidence=%.2f 耗时 %.0fms",
                intent, (parsed or {}).get("confidence", 0.0), latency_ms)
    return make_result(
        primary_intent=intent,
        confidence=float((parsed or {}).get("confidence") or 0.0),
        source_layer=LAYER_DECISION,
        reason=reason,
        candidates=candidates,
        matched={"probabilities": probabilities,
                 "none_probability": (parsed or {}).get("none_probability", 0.0),
                 "model": (parsed or {}).get("model", "")},
        layer_latency_ms={LAYER_DECISION: latency_ms},
    )
