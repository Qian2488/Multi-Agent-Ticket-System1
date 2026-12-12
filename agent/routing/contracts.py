"""分层路由的层间契约。

四层（规则 / 向量 / 决策模型 / 大模型）都返回同一份 RouterResult，由编排层的
`_normalize_route` 做最终归一化。本模块只放"不依赖重资源"的东西：意图集合、
优先级、配置读取与结果拼装，保证任何一层都能安全 import（不会拉起 Chroma 或模型）。

设计约束：
1. 不 import agent.agent，避免与编排层循环导入；意图集合在两边各自维护，
   由离线回归校验两者一致。
2. 配置读取全部在 import 时快照一次；进程内改配置需重启，评测通过环境变量覆盖。
"""

from __future__ import annotations

import os
from typing import Any, TypedDict

from utils.config_hanlder import routing_conf

# ==================================================================== 层标识
# 写进 RouterResult.source_layer，评测按它统计分层命中占比与分层精度
LAYER_RULE = "rule"
LAYER_VECTOR = "vector"
LAYER_DECISION = "decision"
LAYER_LLM = "llm"
LAYER_LEGACY = "legacy"
LAYER_NAMES = (LAYER_RULE, LAYER_VECTOR, LAYER_DECISION, LAYER_LLM, LAYER_LEGACY)

# ==================================================================== 意图集合
# 8 个封闭意图，与 agent/agent.py 的 INTENT_NODE 一致
VALID_INTENTS: tuple[str, ...] = (
    "KB_QA",
    "ORDER_QUERY",
    "RESCHEDULE",
    "REFUND",
    "COMPLAINT",
    "CHITCHAT",
    "CLARIFY",
    "ESCALATE",
)

# 多意图并存时的动作优先级；不新增第二套顺序，直接沿用提示词口径
PRIORITY_ORDER: tuple[str, ...] = (
    "ESCALATE",
    "REFUND",
    "COMPLAINT",
    "RESCHEDULE",
    "ORDER_QUERY",
    "KB_QA",
    "CHITCHAT",
)
PRIORITY_RANK: dict[str, int] = {intent: index for index, intent in enumerate(PRIORITY_ORDER)}

# 这两个标签各自闭环，不携带次要意图（与 _build_queue 一致）
TERMINAL_INTENTS: tuple[str, ...] = ("CLARIFY", "ESCALATE")
# 高风险决策：决策模型层对它们要求更高的置信度
HIGH_RISK_INTENTS: tuple[str, ...] = ("CLARIFY", "ESCALATE")

# ==================================================================== 配置快照
_ROUTING: dict[str, Any] = routing_conf.get("routing") or {}
_LAYERS: dict[str, Any] = _ROUTING.get("layers") or {}
_VECTOR: dict[str, Any] = routing_conf.get("vector") or {}
_DECISION: dict[str, Any] = routing_conf.get("decision_model") or {}
_LLM: dict[str, Any] = routing_conf.get("llm") or {}
_CONFLICT: dict[str, Any] = routing_conf.get("conflict") or {}
_DISPLAY_NAMES: dict[str, Any] = _CONFLICT.get("display_names") or {}

_DEFAULT_COMPOUND_MARKERS = ("同时", "顺便", "另外", "还有", "然后", "再帮我", "以及", "并且")


# ==================================================================== 返回结构
class RouteCandidate(TypedDict, total=False):
    """单层给出的一个候选：用于冲突判定、带选项澄清与审计复标。"""

    intent: str           # 8 标签之一
    confidence: float
    evidence: dict[str, Any]  # rule_id / top_examples / probabilities 等


class RouterResult(TypedDict, total=False):
    """层间统一返回结构；字段与 recognition_and_routing 的输出保持同名同义。"""

    primary_intent: str
    secondary_intents: list[str]
    confidence: float
    missing_slots: list[str]
    clarify_question: str
    reason: str
    source_layer: str                    # rule | vector | decision | llm | legacy
    candidates: list[RouteCandidate]     # 冲突/审计用
    layer_latency_ms: dict[str, float]
    matched: dict[str, Any]              # 规则 id、向量 top 示例、模型 choice 等


# ==================================================================== 配置读取
def routing_mode() -> str:
    """legacy = 完全回退到现状；layered = 启用分层。非法值按 legacy 处理，回退优先。"""
    mode = str(_ROUTING.get("mode") or "legacy").strip().lower()
    return mode if mode in ("legacy", "layered") else "legacy"


def layer_enabled(name: str) -> bool:
    """某层是否启用；未登记的层默认启用（新增层不需要同步改配置）。"""
    return bool(_LAYERS.get(name, True))


def compound_markers() -> tuple[str, ...]:
    markers = _ROUTING.get("compound_markers") or _DEFAULT_COMPOUND_MARKERS
    return tuple(str(item) for item in markers if str(item).strip())


def has_compound_marker(query: str) -> bool:
    """用户问法里是否出现复合标记（同时/顺便/另外…），用于向量与决策层的多意图守卫。"""
    text = str(query or "")
    return any(marker in text for marker in compound_markers())


def max_reroute_rounds() -> int:
    return max(int(_ROUTING.get("max_reroute_rounds", 2) or 0), 0)


def max_conflict_clarify() -> int:
    return max(int(_ROUTING.get("max_conflict_clarify", 1) or 0), 0)


def display_name(intent: str) -> str:
    """内部标签 → 面向用户的业务说法；未登记时用标签本身兜底（不抛错）。"""
    label = str(intent or "").strip().upper()
    return str(_DISPLAY_NAMES.get(label) or label)


def llm_threshold() -> float:
    return _to_float(_LLM.get("threshold"), 0.60)


def vector_conf() -> dict[str, Any]:
    """向量层配置快照（阈值、top_k、collection 名）。"""
    return _VECTOR


def decision_conf() -> dict[str, Any]:
    """决策模型层配置快照（服务地址、超时、熔断与阈值）。"""
    return _DECISION


def decision_test_downshift() -> bool:
    """D4 测试开关：决策层命中后仍下沉 LLM，只记录 decision_probe。

    生产默认 false（routing.yml 的 decision_model.test_downshift_all）；
    环境变量 ROUTING_DECISION_TEST_DOWNSHIFT=1/0 优先，便于评测单轮覆盖。
    只影响测试口径，报告不得与生产口径直接比较。
    """
    env = str(os.getenv("ROUTING_DECISION_TEST_DOWNSHIFT", "")).strip().lower()
    if env in ("1", "true", "yes", "on"):
        return True
    if env in ("0", "false", "no", "off"):
        return False
    return bool(_DECISION.get("test_downshift_all"))


# ==================================================================== 通用工具
def _to_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def sort_intents(intents: list[str]) -> list[str]:
    """按动作优先级去重排序；未登记的标签丢弃，避免脏数据流进调度队列。"""
    unique = [label for label in dict.fromkeys(str(item).strip().upper() for item in intents)
              if label in PRIORITY_RANK]
    return sorted(unique, key=lambda label: PRIORITY_RANK[label])


def make_result(
    *,
    primary_intent: str,
    confidence: float,
    source_layer: str,
    secondary_intents: list[str] | None = None,
    missing_slots: list[str] | None = None,
    clarify_question: str = "",
    reason: str = "",
    candidates: list[RouteCandidate] | None = None,
    matched: dict[str, Any] | None = None,
    layer_latency_ms: dict[str, float] | None = None,
) -> RouterResult:
    """按契约拼装结果；secondary 统一走优先级过滤，CLARIFY/ESCALATE 不携带次要意图。"""
    primary = str(primary_intent or "").strip().upper()
    secondary = [] if primary in TERMINAL_INTENTS else [
        label for label in sort_intents(list(secondary_intents or [])) if label != primary
    ]
    return {
        "primary_intent": primary,
        "secondary_intents": secondary[:2],
        "confidence": round(max(0.0, min(_to_float(confidence, 0.0), 1.0)), 3),
        "missing_slots": [str(slot).strip() for slot in missing_slots or [] if str(slot).strip()],
        "clarify_question": str(clarify_question or "").strip(),
        "reason": str(reason or "")[:80],
        "source_layer": source_layer if source_layer in LAYER_NAMES else LAYER_LLM,
        "candidates": list(candidates or []),
        "layer_latency_ms": dict(layer_latency_ms or {}),
        "matched": dict(matched or {}),
    }
