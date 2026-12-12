"""规则匹配层：关键词/正则直出高确定意图，零模型调用。

定位是"高精度、低召回"：命中即直出（确定性置信度），任何不确定一律返回 None 下沉。
层内不抛异常——规则文件缺失、正则写错都只记 warning 并按未命中处理，绝不中断整轮请求。

冲突合并（层内）：
1. 同一意图多条规则命中：取 priority 最高者作为证据，置信度取最大值。
2. 不同意图同时命中：按 PRIORITY_ORDER 排主意图，其余业务意图进 secondary（≤2）；
   自动命中的 CHITCHAT 不进次要意图（寒暄单独调度没有业务价值），
   但规则显式声明的 CHITCHAT 保留（只能来自复合规则，见 order_with_chitchat）。
3. 规则层不输出 CLARIFY：缺槽位由 _normalize_route 与子 Agent 的 _clarify_update 负责，
   所以需要槽位的规则直接把订单号/预约编号写进匹配条件。
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import Any

import yaml

from agent.routing.contracts import (LAYER_RULE, PRIORITY_RANK, VALID_INTENTS,
                                     make_result, sort_intents)
from utils.config_hanlder import routing_conf
from utils.logger_handler import get_logger
from utils.path_tools import get_abs_path

logger = get_logger("agent")

# 规则是确定性命中，置信度固定；调用方不用它跟向量/模型的分数比较
RULE_CONFIDENCE = 0.99
_DEFAULT_RULES_PATH = "config/rules/intent_rules.yml"
_POSITIVE_KEYS = ("any", "all", "any_regex", "all_regex")


def _compile(pattern: str, rule_id: str) -> re.Pattern[str] | None:
    try:
        return re.compile(str(pattern), re.IGNORECASE)
    except re.error as exc:
        logger.warning("[routing] 规则 %s 的正则非法 %r：%s，已忽略该条正则", rule_id, pattern, exc)
        return None


def _compile_rule(raw: dict[str, Any]) -> dict[str, Any] | None:
    """把一条 YAML 规则编译成可执行结构；非法规则直接丢弃，不让脏配置影响路由。"""
    if not isinstance(raw, dict):
        return None
    rule_id = str(raw.get("id") or "").strip()
    if not rule_id:
        logger.warning("[routing] 发现缺少 id 的规则，已忽略")
        return None
    if raw.get("enabled", True) is False:
        return None

    intent = str(raw.get("intent") or "").strip().upper()
    if intent not in VALID_INTENTS:
        logger.warning("[routing] 规则 %s 的意图 %r 不在封闭集合内，已忽略", rule_id, raw.get("intent"))
        return None

    match = raw.get("match") or {}
    if not isinstance(match, dict):
        logger.warning("[routing] 规则 %s 的 match 不是对象，已忽略", rule_id)
        return None

    rule: dict[str, Any] = {
        "id": rule_id,
        "intent": intent,
        "priority": int(raw.get("priority", 0) or 0),
        "confidence": float(raw.get("confidence", RULE_CONFIDENCE) or RULE_CONFIDENCE),
        "note": str(raw.get("note") or ""),
    }
    for key in ("any", "all", "none"):
        rule[key] = [str(item) for item in match.get(key) or [] if str(item).strip()]
    for key in ("any_regex", "all_regex", "none_regex"):
        rule[key] = [compiled for compiled in
                     (_compile(item, rule_id) for item in match.get(key) or []) if compiled]

    if not any(rule[key] for key in _POSITIVE_KEYS):
        # 只有反向守卫没有正向条件的规则会命中一切，必须丢弃
        logger.warning("[routing] 规则 %s 没有任何正向匹配条件，已忽略", rule_id)
        return None

    secondary = []
    for item in raw.get("secondary_intents") or []:
        label = str(item).strip().upper()
        if label in VALID_INTENTS and label != intent and label not in secondary:
            secondary.append(label)
    rule["secondary_intents"] = secondary
    return rule


@lru_cache(maxsize=1)
def load_rules() -> tuple[dict[str, Any], ...]:
    """加载并缓存规则；文件不可用时返回空元组（规则层等价于关闭）。"""
    path = str((routing_conf.get("rules") or {}).get("path") or _DEFAULT_RULES_PATH)
    try:
        with open(get_abs_path(path), "r", encoding="utf-8-sig") as f:
            conf = yaml.load(f, Loader=yaml.FullLoader) or {}
    except (OSError, yaml.YAMLError) as exc:
        logger.warning("[routing] 规则文件加载失败 %s：%s，规则层按未命中处理", path, exc)
        return ()

    rules = tuple(rule for rule in
                  (_compile_rule(raw) for raw in conf.get("rules") or []) if rule)
    logger.info("[routing] 规则层加载完成 path=%s 生效规则=%d", path, len(rules))
    return rules


def _match(rule: dict[str, Any], text: str) -> bool:
    """字段组之间 AND，组内按 any/all/any_regex/all_regex 自身逻辑；none 为反向守卫。"""
    if any(word in text for word in rule["none"]):
        return False
    if any(regex.search(text) for regex in rule["none_regex"]):
        return False
    if rule["any"] and not any(word in text for word in rule["any"]):
        return False
    if rule["all"] and not all(word in text for word in rule["all"]):
        return False
    if rule["any_regex"] and not any(regex.search(text) for regex in rule["any_regex"]):
        return False
    if rule["all_regex"] and not all(regex.search(text) for regex in rule["all_regex"]):
        return False
    return True


def try_rule(query: str, *, exclude_intents: list[str] | None = None) -> dict[str, Any] | None:
    """尝试规则直出；未命中返回 None（调用方继续下沉下一层）。

    exclude_intents 用于子 Agent 越界回退：已尝试过的意图不再由规则命中。
    """
    text = str(query or "").strip()
    if not text:
        return None

    excluded = {str(item).strip().upper() for item in exclude_intents or []}

    best: dict[str, dict[str, Any]] = {}
    for rule in load_rules():
        if rule["intent"] in excluded or not _match(rule, text):
            continue
        current = best.get(rule["intent"])
        if current is None or (rule["priority"], rule["confidence"]) > \
                (current["priority"], current["confidence"]):
            best[rule["intent"]] = rule

    if not best:
        return None

    primary = min(best, key=lambda label: PRIORITY_RANK.get(label, len(PRIORITY_RANK)))
    primary_rule = best[primary]
    others = [label for label in best if label != primary]
    explicit = list(primary_rule["secondary_intents"])
    # 自动命中的 CHITCHAT 不进次要意图；规则显式声明的保留，
    # 让“寒暄+业务”复合问法由规则直出，不再触发一次大模型补全
    auto = [label for label in others if label != "CHITCHAT"]
    merged = auto + [label for label in explicit if label not in auto]
    secondary = [label for label in sort_intents(merged)
                 if label != primary and label not in excluded]

    candidates = [{"intent": label, "confidence": round(best[label]["confidence"], 3),
                   "evidence": {"rule_id": best[label]["id"], "priority": best[label]["priority"]}}
                  for label in sorted(best, key=lambda label: PRIORITY_RANK.get(label, 99))]

    logger.info("[routing] 规则命中 primary=%s secondary=%s 规则=%s", primary, secondary,
                [best[label]["id"] for label in best])
    return make_result(
        primary_intent=primary,
        confidence=max(rule["confidence"] for rule in best.values()),
        source_layer=LAYER_RULE,
        secondary_intents=secondary,
        reason=f"规则命中 {primary_rule['id']}",
        candidates=candidates,
        matched={
            "rule_ids": [best[label]["id"] for label in best],
            "primary_rule": primary_rule["id"],
            "intents": sorted(best, key=lambda label: PRIORITY_RANK.get(label, 99)),
        },
    )
