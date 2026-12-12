"""分层意图路由包（规则 → 向量 → 决策模型 → 大模型）。

各层均为"命中即返回、未命中则下沉"，任何层内异常都在层内收敛为未命中，
绝不上抛中断整轮请求。对外只暴露 `pipeline.route_query()`。

这里只导出零重依赖的契约，避免 import 本包就拉起 Chroma / 向量模型；
需要具体层级时按需 import `agent.routing.rule_layer` 等子模块。
"""

from agent.routing.contracts import (HIGH_RISK_INTENTS, LAYER_DECISION,
                                     LAYER_LEGACY, LAYER_LLM, LAYER_RULE,
                                     LAYER_VECTOR, PRIORITY_ORDER, TERMINAL_INTENTS,
                                     VALID_INTENTS, RouteCandidate, RouterResult,
                                     decision_conf, display_name, has_compound_marker,
                                     layer_enabled, llm_threshold, make_result,
                                     max_conflict_clarify, max_reroute_rounds,
                                     routing_mode, sort_intents, vector_conf)

__all__ = [
    "HIGH_RISK_INTENTS",
    "LAYER_DECISION",
    "LAYER_LEGACY",
    "LAYER_LLM",
    "LAYER_RULE",
    "LAYER_VECTOR",
    "PRIORITY_ORDER",
    "TERMINAL_INTENTS",
    "VALID_INTENTS",
    "RouteCandidate",
    "RouterResult",
    "decision_conf",
    "display_name",
    "has_compound_marker",
    "layer_enabled",
    "llm_threshold",
    "make_result",
    "max_conflict_clarify",
    "max_reroute_rounds",
    "routing_mode",
    "sort_intents",
    "vector_conf",
]
