"""检索排序层：语义重排（rerank）+ 降级排序（BM25 融合）+ 后置距离门。

位置：向量召回之后、把候选交给下游（search_knowledge_base → RETRIEVED_CONTEXT）之前。

三种状态（写进 diagnostics 与日志，禁止混称）
    reranked      DashScope Cross-Encoder 成功，按 rerank_score 取舍
    bm25_fallback 重排不可用（熔断/无 key/超时/非 200/空返回/达标条数不足），
                  走 BM25 + 向量名次的 RRF 融合
    vector_only   熔断器之外的「主动关闭」或降级通道也不可用，按原始召回顺序

口径（2026-12-07 冻结，变更需新开一轮）
    候选数     max(k * candidate_multiplier, candidate_min)
    距离门     `distance_gate=post`：不在召回阶段过滤；重排生效时以 rerank_score 取舍
               （vector_distance 仅作诊断），纯向量路径仍按 chroma.yml 的 max_distance
               硬过滤；BM25 降级只在「全部候选都超距」时返回空（no_distance_hit），
               其余情况不再逐条卡距离——关键词命中本身就是相关性证据，否则降级会把
               可用结果砍空（实跑反例见 2026-12-07 三态取证场景 C1）。
               `distance_gate=pre` 可回到改造前的候选前置过滤。
    最终条数   截断到 k（chroma.yml）
    达标保护   min_score 过滤后不足 min_keep 条 → 整体降级，不返回空

失败口径：任何异常都不得向上抛——检索层不允许因为重排或降级通道打断整轮请求。
"""

from __future__ import annotations

import os
import threading
import time
from functools import lru_cache
from typing import Any, Callable

import httpx
from langchain_core.documents import Document

from utils.config_hanlder import rag_conf
from utils.logger_handler import logger

_DEFAULT_BASE_URL = (
    "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
)
_DEFAULT_MODEL = "qwen3.7-text-rerank"  # 实测可用；qwen3-rerank 已 FreeTierOnly 不可用
_CONF: dict[str, Any] = rag_conf.get("rerank") or {}

MODE_RERANKED = "reranked"
MODE_BM25 = "bm25_fallback"
MODE_VECTOR = "vector_only"


def conf() -> dict[str, Any]:
    """当前进程读到的 rerank 配置快照（报告 meta 与探针共用同一来源）。"""
    return _CONF


def fallback_conf() -> dict[str, Any]:
    return (_CONF.get("fallback") or {})


def _conf(key: str, default: Any) -> Any:
    """读重排配置；yml 里写 null / 空串一律落到默认值，保证行为确定。"""
    value = _CONF.get(key)
    return default if value in (None, "") else value


def model_name() -> str:
    return str(_conf("model", _DEFAULT_MODEL))


class _CircuitBreaker:
    """进程内熔断：DashScope 欠费或抖动时，避免每次检索都等满超时。重启即复位。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failures = 0
        self._opened_at: float | None = None

    def allow(self) -> bool:
        with self._lock:
            if self._opened_at is None:
                return True
            params = _CONF.get("circuit_breaker") or {}
            cooldown = float(params.get("cooldown_seconds", 60) or 60)
            if time.monotonic() - self._opened_at < cooldown:
                return False
            # 冷却结束先放行一次探活：成功由 record(True) 复位，失败会重新打开
            self._opened_at = None
            self._failures = 0
            return True

    def record(self, ok: bool) -> None:
        with self._lock:
            if ok:
                self._failures = 0
                self._opened_at = None
                return
            self._failures += 1
            params = _CONF.get("circuit_breaker") or {}
            threshold = int(params.get("failure_threshold", 3) or 3)
            if self._failures >= threshold and self._opened_at is None:
                self._opened_at = time.monotonic()
                logger.warning("[重排] 连续失败 %d 次，熔断 %ss 内不再调用",
                               self._failures, params.get("cooldown_seconds", 60))

    @property
    def state(self) -> dict[str, Any]:
        with self._lock:
            return {"failures": self._failures, "open": self._opened_at is not None}


_BREAKER = _CircuitBreaker()


def enabled() -> bool:
    """总开关：环境变量 CS_RAG_RERANK=0/1 优先，便于不重启配置做 A/B。"""
    flag = str(os.getenv("CS_RAG_RERANK") or "").strip().lower()
    if flag in ("0", "false", "off", "no"):
        return False
    if flag in ("1", "true", "on", "yes"):
        return True
    return bool(_CONF.get("enabled", False))


def api_key() -> str:
    return str(os.environ.get(str(_conf("api_key_env", "DASHSCOPE_API_KEY"))) or "").strip()


def _blocked_reason() -> str:
    """重排不可用的原因；空串表示可以调用。顺序固定，便于日志归因。"""
    if not enabled():
        return "disabled"
    if not api_key():
        return "no_key"
    if not _BREAKER.allow():
        return "circuit_open"
    return ""


@lru_cache(maxsize=1)
def _client() -> httpx.Client:
    """复用连接：每轮检索都新建 client 会多一次 TLS 握手（约 50~100ms）。"""
    return httpx.Client(timeout=float(_conf("timeout_ms", 800)) / 1000.0)


def _score(query: str, documents: list[str]) -> list[float]:
    """调用 DashScope rerank，返回与 documents 等长同序的分数；失败抛异常由上层降级。"""
    key = api_key()
    if not key:
        raise RuntimeError(f"环境变量 {_conf('api_key_env', 'DASHSCOPE_API_KEY')} 为空，无法调用重排模型")

    payload = {
        "model": model_name(),
        "input": {"query": query, "documents": documents},
        "parameters": {"return_documents": False, "top_n": len(documents)},
    }
    response = _client().post(
        str(_conf("base_url", _DEFAULT_BASE_URL)),
        headers={"Authorization": f"Bearer {key}"},
        json=payload,
    )
    response.raise_for_status()
    body = response.json()

    results = ((body or {}).get("output") or {}).get("results") or []
    if not results:
        raise RuntimeError(f"重排返回空结果：{str(body)[:200]}")
    scores = [0.0] * len(documents)
    for item in results:
        index = int(item.get("index", -1))
        if 0 <= index < len(scores):
            scores[index] = float(item.get("relevance_score", 0.0) or 0.0)
    return scores


def _record(diagnostics: dict[str, Any] | None, **fields: Any) -> None:
    if diagnostics is not None:
        diagnostics["rerank"] = fields


def _truncate(docs: list[Document], limit: int, distance_limit: float | None) -> list[Document]:
    """降级/纯向量路径的收尾：距离门 + 截断。有 rerank_score 的候选按分数取舍，不再卡距离。"""
    if limit <= 0:
        return []
    kept: list[Document] = []
    for doc in docs:
        if doc.metadata.get("rerank_score") is None and distance_limit is not None:
            distance = doc.metadata.get("vector_distance")
            if distance is not None and float(distance) > float(distance_limit):
                continue
        kept.append(doc)
        if len(kept) >= limit:
            break
    return kept


def _degrade(reason: str, query: str, docs: list[Document], limit: int,
             diagnostics: dict[str, Any] | None,
             fallback: Callable[[str], list[Document]] | None,
             distance_limit: float | None, **extra: Any) -> list[Document]:
    """重排不可用时的统一出口：先试降级通道（BM25），再退纯向量顺序。"""
    candidates = len(docs)
    fused: list[Document] = []
    if fallback is not None:
        started = time.perf_counter()
        try:
            fused = fallback(reason) or []
        except Exception as exc:  # noqa: BLE001  降级通道失败不能再抛
            logger.warning("[检索] 降级通道失败，回到纯向量顺序：%s", exc)
            fused = []
            extra.setdefault("fallback_error", str(exc)[:200])
        elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
        if fused:
            # 不做逐条距离过滤：入口的 no_distance_hit 守卫已证明知识库有可用依据，
            # BM25 命中是另一路独立证据，再卡 max_distance 会把降级结果砍空。
            kept = _truncate(fused, limit, None)
            logger.info("[检索] mode=%s reason=%s 候选=%d 降级候选=%d 保留=%d 耗时=%.1fms",
                        MODE_BM25, reason, candidates, len(fused), len(kept), elapsed_ms)
            _record(diagnostics, mode=MODE_BM25, applied=False, reason=reason,
                    model=model_name(), candidates=candidates, kept=len(kept),
                    fallback_candidates=len(fused), elapsed_ms=elapsed_ms, **extra)
            return kept
        extra.setdefault("fallback_candidates", 0)
        extra.setdefault("bm25_ms", elapsed_ms)

    kept = _truncate(docs, limit, distance_limit)
    logger.info("[检索] mode=%s reason=%s 候选=%d 保留=%d（纯向量顺序）",
                MODE_VECTOR, reason, candidates, len(kept))
    _record(diagnostics, mode=MODE_VECTOR, applied=False, reason=reason,
            model=model_name(), candidates=candidates, kept=len(kept), **extra)
    return kept


def rerank_documents(query: str, docs: list[Document], *,
                     top_n: int | None = None,
                     diagnostics: dict[str, Any] | None = None,
                     distance_limit: float | None = None,
                     fallback: Callable[[str], list[Document]] | None = None
                     ) -> list[Document]:
    """按语义相关性重排候选；不可用时走 BM25 降级，再不行回纯向量顺序。

    docs           向量召回候选（距离门是否已做由调用方决定），顺序即原始召回顺序
    top_n          最终保留条数；None 时取配置 rerank.top_n，再缺省为候选数
    distance_limit 降级路径的硬距离门（rerank 生效时不生效，见模块 docstring）
    fallback       降级回调 `reason -> list[Document]`；返回空则继续退纯向量
    diagnostics    传入可变字典时回写 mode/applied/reason/candidates/kept/elapsed_ms/moves
    """
    if not docs:
        _record(diagnostics, mode=MODE_VECTOR, applied=False, reason="empty", candidates=0, kept=0)
        return []

    limit = max(min(int(top_n or _conf("top_n", len(docs)) or len(docs)), len(docs)), 1)
    mode_hint = str(_conf("distance_gate", "post") or "post").lower()

    reason = _blocked_reason()
    # 距离门后置时先确认「确实有候选进得了门」：全部超距按知识库无依据处理。
    # 重排可用时放宽到 recall_max_distance（默认 1.35）：向量距离在 1.15–1.35 的
    # 金标片段仍可交给 Cross-Encoder 判定；重排不可用时保持 max_distance 旧口径。
    guard_limit = distance_limit
    if enabled():
        relaxed = _conf("recall_max_distance", None)
        try:
            if relaxed not in (None, "") and distance_limit is not None:
                guard_limit = max(float(distance_limit), float(relaxed))
        except (TypeError, ValueError):
            logger.warning("[检索] recall_max_distance 非法：%r，沿用 distance_limit", relaxed)
    if guard_limit is not None and mode_hint != "pre":
        distances = [float(doc.metadata["vector_distance"])
                     for doc in docs if doc.metadata.get("vector_distance") is not None]
        if distances and min(distances) > float(guard_limit):
            logger.info("[检索] 全部候选距离 > %.2f，按无依据返回空", float(guard_limit))
            _record(diagnostics, mode=MODE_VECTOR, applied=False, reason="no_distance_hit",
                    candidates=len(docs), kept=0, min_distance=round(min(distances), 4),
                    guard_limit=round(float(guard_limit), 4))
            return []

    if reason:
        return _degrade(reason, query, docs, limit, diagnostics, fallback, distance_limit)

    window_size = max(int(_conf("max_candidates", 40)), 1)
    window, tail = docs[:window_size], docs[window_size:]
    limit_chars = max(int(_conf("max_doc_chars", 1000)), 1)
    payload = [str(doc.page_content or "").strip()[:limit_chars] for doc in window]

    started = time.perf_counter()
    try:
        scores = _score(str(query or ""), payload)
    except Exception as exc:  # noqa: BLE001  重排失败必须降级，不能打断检索
        _BREAKER.record(False)
        logger.warning("[重排] 调用失败，转降级通道：%s", exc)
        return _degrade("error", query, docs, limit, diagnostics, fallback, distance_limit,
                        error=str(exc)[:200])
    _BREAKER.record(True)
    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)

    min_score = float(_conf("min_score", 0.0))
    min_keep = max(int(_conf("min_keep", 1)), 1)

    before = {id(doc): index + 1 for index, doc in enumerate(window)}
    ordered = sorted(zip(window, scores), key=lambda pair: pair[1], reverse=True)
    passed = [(doc, score) for doc, score in ordered if score >= min_score]

    if len(passed) < min_keep:
        logger.info("[重排] 达标 %d 条 < min_keep %d，转降级通道", len(passed), min_keep)
        return _degrade("below_min_keep", query, docs, limit, diagnostics, fallback,
                        distance_limit, passed=len(passed), min_score=min_score,
                        rerank_elapsed_ms=elapsed_ms)

    kept = passed[:limit]
    result: list[Document] = []
    for after, (doc, score) in enumerate(kept, 1):
        metadata = dict(doc.metadata or {})
        metadata["rerank_score"] = round(score, 4)
        metadata["rank_before"] = before.get(id(doc), -1)
        metadata["rank_after"] = after
        result.append(Document(page_content=doc.page_content, metadata=metadata))

    logger.info("[重排] mode=%s model=%s 候选=%d 达标=%d 保留=%d 丢弃=%d 耗时=%.1fms",
                MODE_RERANKED, model_name(), len(window), len(passed), len(result),
                len(window) - len(passed), elapsed_ms)
    _record(diagnostics, mode=MODE_RERANKED, applied=True, reason="ok", model=model_name(),
            candidates=len(docs), kept=len(result), dropped=len(window) - len(passed),
            min_score=min_score, elapsed_ms=elapsed_ms,
            moves=[{"rank_before": before.get(id(doc), -1), "rank_after": index,
                    "rerank_score": round(score, 4)}
                   for index, (doc, score) in enumerate(kept, 1)])
    return result + _truncate(tail, limit - len(result), None)