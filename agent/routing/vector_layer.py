"""向量对比层：意图示例库 Top-K 检索 + 分意图聚合打分。

口径与 RAG 保持一致（DashScope text-embedding-v4 + Chroma L2），但使用**独立 collection**，
不污染知识库；相似度换算同样沿用 `similarity = 1 - distance / sqrt(2)`。

判定用的阈值由离线 dev 集校准后固化到 routing.yml，包括：
1. 全局 Top-K（默认 5）示例，按 intent 分组取均值，不按意图分别凑数。
2. 最高分 ≥ hit_similarity 且与第二名差 ≥ margin 才直出。
3. 出现复合标记且第二名 ≥ compound_hint_similarity 时主动下沉，把多意图判定留给后续层。
4. 组内样本 < 2 条时用单条相似度并标记 low_support（仍允许直出，便于冷启动）。

任何异常（embedding 失败、collection 未建、Chroma 读失败）都收敛为"未命中"。
"""

from __future__ import annotations

from functools import lru_cache
from math import sqrt
from typing import Any

from agent.routing.contracts import (LAYER_VECTOR, has_compound_marker, make_result,
                                     vector_conf)
from utils.logger_handler import get_logger
from utils.path_tools import get_abs_path

logger = get_logger("agent")

# Chroma 默认 l2 空间：两条单位向量最远距离为 sqrt(2)
_L2_MAX = sqrt(2.0)


def _to_similarity(distance: Any) -> float:
    try:
        value = 1.0 - float(distance) / _L2_MAX
    except (TypeError, ValueError):
        return 0.0
    return round(max(0.0, min(value, 1.0)), 4)


@lru_cache(maxsize=1)
def _chroma_class():
    """兼容两种 Chroma 接入：优先独立包，未安装时回退 langchain_community。"""
    try:
        from langchain_chroma import Chroma
    except ImportError:  # 环境只装了 langchain-community 时仍可用
        import warnings

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            from langchain_community.vectorstores import Chroma
    return Chroma


@lru_cache(maxsize=1)
def _store():
    """延迟构建 Chroma 客户端：import 本模块不会拉起 embedding 与向量库。"""
    Chroma = _chroma_class()

    from model.model_factory import embedding_model

    conf = vector_conf()
    return Chroma(
        collection_name=str(conf.get("collection_name") or "intent_examples"),
        embedding_function=embedding_model,
        persist_directory=get_abs_path(str(conf.get("persist_directory") or "chroma_db")),
    )


def _group_scores(pairs: list[tuple[Any, Any]]) -> tuple[dict[str, float], dict[str, int], list[dict]]:
    """按 metadata.intent 分组取均值；同时返回每个示例的明细，供审计复标。"""
    buckets: dict[str, list[float]] = {}
    details: list[dict] = []
    for document, distance in pairs:
        metadata = getattr(document, "metadata", {}) or {}
        intent = str(metadata.get("intent") or "").strip().upper()
        if not intent:
            continue
        similarity = _to_similarity(distance)
        buckets.setdefault(intent, []).append(similarity)
        details.append({
            "id": str(metadata.get("example_id") or ""),
            "intent": intent,
            "similarity": similarity,
            "text": str(getattr(document, "page_content", ""))[:60],
        })
    scores = {intent: round(sum(values) / len(values), 4) for intent, values in buckets.items()}
    support = {intent: len(values) for intent, values in buckets.items()}
    details.sort(key=lambda item: item["similarity"], reverse=True)
    return scores, support, details


def try_vector(query: str, *, exclude_intents: list[str] | None = None,
               diagnostics: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """尝试向量直出；未达阈值/冲突/异常一律返回 None 下沉。

    diagnostics：传入可变字典时回写打分明细（含下沉原因），供校准脚本与自检使用；
    正常路由不传，保持零开销。
    """

    def _record(reason: str, **extra: Any) -> None:
        if diagnostics is not None:
            diagnostics.update({"hit": False, "reason": reason, **extra})

    text = str(query or "").strip()
    if not text:
        _record("empty_query")
        return None

    conf = vector_conf()
    top_k = max(int(conf.get("top_k", 5) or 5), 1)
    hit_similarity = float(conf.get("hit_similarity", 0.60) or 0.60)
    margin = float(conf.get("margin", 0.06) or 0.0)
    compound_hint = float(conf.get("compound_hint_similarity", 0.55) or 0.0)
    excluded = {str(item).strip().upper() for item in exclude_intents or []}

    try:
        pairs = _store().similarity_search_with_score(text, k=top_k)
    except Exception as exc:  # noqa: BLE001  建库失败/网络异常都按未命中处理
        logger.warning("[routing] 向量层检索失败，按未命中下沉：%s", exc)
        _record("search_error", error=str(exc))
        return None

    if not pairs:
        logger.info("[routing] 向量层无检索结果（collection 可能未建）")
        _record("no_result")
        return None

    scores, support, details = _group_scores(pairs)
    ranked = [(intent, score) for intent, score in scores.items() if intent not in excluded]
    ranked.sort(key=lambda pair: pair[1], reverse=True)
    if not ranked:
        _record("all_excluded", group_scores=scores)
        return None

    best_intent, best_score = ranked[0]
    second_intent, second_score = ranked[1] if len(ranked) > 1 else ("", 0.0)
    candidates = [{"intent": intent, "confidence": score,
                   "evidence": {"support": support.get(intent, 0)}}
                  for intent, score in ranked[:3]]

    matched = {
        "top_examples": details[:top_k],
        "group_scores": scores,
        "support": support,
        "second_intent": second_intent,
        "second_score": second_score,
        "low_support": support.get(best_intent, 0) < 2,
    }
    diagnostics_base = {"best_intent": best_intent, "best_score": best_score,
                        "second_intent": second_intent, "second_score": second_score,
                        "candidates": candidates, "matched": matched}

    if has_compound_marker(text) and second_score >= compound_hint:
        logger.info("[routing] 向量层遇到复合标记且次高分 %.3f 接近（%s），主动下沉",
                    second_score, second_intent)
        _record("compound_marker", **diagnostics_base)
        return None

    if best_score < hit_similarity:
        logger.info("[routing] 向量层最高分 %.3f < %.3f，下沉", best_score, hit_similarity)
        _record("below_threshold", **diagnostics_base)
        return None

    if second_intent and (best_score - second_score) < margin:
        logger.info("[routing] 向量层前两名 %.3f/%.3f 差值不足 %.2f，下沉（候选 %s/%s）",
                    best_score, second_score, margin, best_intent, second_intent)
        _record("margin_too_small", **diagnostics_base)
        return None

    logger.info("[routing] 向量层命中 intent=%s similarity=%.3f second=%s(%.3f)",
                best_intent, best_score, second_intent or "-", second_score)
    if diagnostics is not None:
        diagnostics.update({"hit": True, "reason": "hit", **diagnostics_base})
    return make_result(
        primary_intent=best_intent,
        confidence=best_score,
        source_layer=LAYER_VECTOR,
        reason=f"示例相似度 {best_score:.2f}",
        candidates=candidates,
        matched=matched,
    )
