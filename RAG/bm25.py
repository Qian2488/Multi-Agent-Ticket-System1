"""BM25 关键词通道：只在语义重排不可用时作为降级排序，不作为正常路径。

为什么单独成模块
    `RAG/rerank.py` 只负责「语义重排 + 状态机」，降级排序属于检索层的另一条通道；
    分开后 BM25 可以单测（不联网、不依赖 Chroma 进程）。

索引构建方式
    进程内内存索引，键为 collection 名。首次降级时从 Chroma 全量读取
    `ids / documents / metadatas`（当前语料 131 个分片、平均 325 字，建索引 < 20ms），
    之后同进程复用。不做磁盘持久化：`load_document()` 重建索引本来就要重启进程，
    落盘只会多一份可能过期的副本，反而制造「配置与执行不同源」的口径问题。

中文分词方案
    中文按「单字 + 相邻二元组」切分，英文/数字按整词小写。选它而非 jieba：
    - 零新增依赖（jieba 需装包 + 首次加载约 0.5~1s / 20MB 词表），Python 3.14 下少一个兼容面；
    - 二元组对短查询（客服场景多为 8~20 字）的召回已接近分词，且不会因未登录词（型号、类目名）切丢；
    - 代价是倒排体积约为分词的 2 倍，当前语料规模完全可忽略。
    替代方案对比见报告第 2.6 节。

融合方式
    倒数排名融合（RRF，k=60）：`w_vec/(k+向量名次) + w_bm25/(k+BM25 名次)`。
    两个分数量纲不同（l2 距离 vs 无界 BM25 分），直接加权相加必须做归一化，
    而 RRF 只依赖名次，天然免标定；权重留在配置里可调。
"""

from __future__ import annotations

import hashlib
import math
import re
import threading
from collections import Counter
from typing import Any, Callable

from langchain_core.documents import Document

_ASCII_RE = re.compile(r"[a-z0-9]+")
_CJK_START = "\u4e00"
_CJK_END = "\u9fff"


def tokenize(text: str) -> list[str]:
    """中文单字 + 相邻二元组；英文/数字整词小写。"""
    lowered = str(text or "").lower()
    tokens: list[str] = []
    previous_cjk = ""
    index, size = 0, len(lowered)
    while index < size:
        char = lowered[index]
        if _CJK_START <= char <= _CJK_END:
            tokens.append(char)
            if previous_cjk:
                tokens.append(previous_cjk + char)
            previous_cjk = char
            index += 1
            continue
        previous_cjk = ""
        match = _ASCII_RE.match(lowered, index)
        if match:
            tokens.append(match.group(0))
            index = match.end()
            continue
        index += 1
    return tokens


def doc_key(metadata: dict[str, Any] | None, content: str = "") -> str:
    """融合用的稳定键：同一分片在向量候选与 BM25 索引里必须落到同一个键上。

    为什么不用 `(source, chunk_index)`：PDF 按页加载时每页的 chunk_index 都从 0
    重来，实测 131 个分片有 11 组撞键（最大 5 条挤在一组），RRF 分会聚集到一条上。
    为什么不用 `hash()`：后者进程间随机化，日志与诊断里无法对账。
    用 sha1 摘要：跨进程稳定，且只有正文完全相同才合并（那本来就该去重）。
    """
    meta = metadata or {}
    source = str(meta.get("source") or "")
    digest = hashlib.sha1(str(content or "").encode("utf-8")).hexdigest()[:12]
    chunk = meta.get("chunk_index")
    if chunk is None:
        return f"{source}#{digest}"
    return f"{source}#{chunk}#{digest}"


class BM25Index:
    """Okapi BM25（k1/b 可调），对全量分片建倒排表。"""

    def __init__(self, documents: list[str], metadatas: list[dict[str, Any]],
                 *, k1: float = 1.5, b: float = 0.75) -> None:
        self.texts = [str(item or "") for item in documents]
        self.metadatas = [dict(item or {}) for item in metadatas]
        self.k1 = float(k1)
        self.b = float(b)
        self.term_freqs = [Counter(tokenize(text)) for text in self.texts]
        self.lengths = [sum(counter.values()) for counter in self.term_freqs]
        self.total = len(self.texts)
        self.avgdl = (sum(self.lengths) / self.total) if self.total else 0.0
        self.postings: dict[str, list[tuple[int, int]]] = {}
        for position, counter in enumerate(self.term_freqs):
            for term, freq in counter.items():
                self.postings.setdefault(term, []).append((position, freq))

    def scores(self, query: str) -> list[float]:
        scores = [0.0] * self.total
        avgdl = self.avgdl or 1.0
        for term in set(tokenize(query)):
            postings = self.postings.get(term)
            if not postings:
                continue
            df = len(postings)
            idf = math.log(1.0 + (self.total - df + 0.5) / (df + 0.5))
            for position, freq in postings:
                norm = freq + self.k1 * (
                    1.0 - self.b + self.b * self.lengths[position] / avgdl)
                scores[position] += idf * freq * (self.k1 + 1.0) / (norm or 1.0)
        return scores

    def top_k(self, query: str, limit: int) -> list[tuple[int, float]]:
        scores = self.scores(query)
        ranked = [(index, score) for index, score in enumerate(scores) if score > 0.0]
        ranked.sort(key=lambda pair: (-pair[1], pair[0]))
        return ranked[:max(int(limit), 1)]


class Bundle:
    """某一 collection 的 BM25 索引 + 原文，供降级时直接构造 Document。"""

    def __init__(self, index: BM25Index) -> None:
        self.index = index
        self._keys = [doc_key(meta, text)
                      for text, meta in zip(index.texts, index.metadatas)]

    def key(self, position: int) -> str:
        return self._keys[position]

    def document(self, position: int) -> Document:
        metadata = dict(self.index.metadatas[position] or {})
        return Document(page_content=self.index.texts[position], metadata=metadata)


_CACHE: dict[str, Bundle] = {}
_LOCK = threading.Lock()


def get_bundle(collection_name: str, loader: Callable[[], dict[str, Any]],
               *, force: bool = False) -> Bundle | None:
    """取（并缓存）BM25 索引；`loader` 返回 Chroma `.get()` 的原始字典。

    加载或建索引失败一律返回 None——降级通道本身不允许再抛异常，
    否则「重排失败 → 降级失败 → 整轮检索失败」会击穿上层。
    """
    name = str(collection_name or "default")
    with _LOCK:
        if not force and name in _CACHE:
            return _CACHE[name]
    try:
        payload = loader() or {}
        documents = list(payload.get("documents") or [])
        metadatas = list(payload.get("metadatas") or [])
        if len(metadatas) != len(documents):
            metadatas = [{} for _ in documents]
        if not documents:
            return None
        conf = _fallback_conf()
        bundle = Bundle(BM25Index(
            documents, metadatas,
            k1=float(conf.get("k1", 1.5) or 1.5), b=float(conf.get("b", 0.75) or 0.75)))
    except Exception:  # noqa: BLE001  降级索引失败不能让检索链路中断
        return None
    with _LOCK:
        _CACHE[name] = bundle
    return bundle


def reset_cache() -> None:
    """测试与 KB 重建后用：丢掉进程内索引。"""
    with _LOCK:
        _CACHE.clear()


def _fallback_conf() -> dict[str, Any]:
    from utils.config_hanlder import rag_conf
    return ((rag_conf.get("rerank") or {}).get("fallback") or {})


def hybrid_rank(query: str, vector_docs: list[Document], bundle: Bundle, *,
                limit: int, conf: dict[str, Any] | None = None) -> list[Document]:
    """BM25 + 向量名次的 RRF 融合，返回不超过 `limit` 条候选（距离门由调用方做）。"""
    params = conf if conf is not None else _fallback_conf()
    rrf_k = max(int(params.get("rrf_k", 60) or 60), 1)
    weight_vector = float(params.get("weight_vector", 1.0) or 0.0)
    weight_bm25 = float(params.get("weight_bm25", 1.0) or 0.0)
    extra = max(int(params.get("max_extra", 5) or 0), 0)
    pool = max(int(limit), 1) + extra

    fused: dict[str, dict[str, Any]] = {}
    for rank, doc in enumerate(vector_docs, 1):
        key = doc_key(doc.metadata, doc.page_content)
        entry = fused.setdefault(key, {"doc": doc, "score": 0.0, "vector_rank": rank,
                                       "bm25_rank": None, "bm25_score": None})
        entry["score"] += weight_vector / (rrf_k + rank)

    for rank, (position, bm25_score) in enumerate(bundle.index.top_k(query, pool * 2), 1):
        key = bundle.key(position)
        entry = fused.get(key)
        if entry is None:
            entry = {"doc": bundle.document(position), "score": 0.0,
                     "vector_rank": None, "bm25_rank": rank, "bm25_score": bm25_score}
            fused[key] = entry
        else:
            entry["bm25_rank"] = rank
            entry["bm25_score"] = bm25_score
        entry["score"] += weight_bm25 / (rrf_k + rank)

    ordered = sorted(fused.values(), key=lambda item: item["score"], reverse=True)
    result: list[Document] = []
    for position, entry in enumerate(ordered[:pool], 1):
        metadata = dict(entry["doc"].metadata or {})
        metadata["rrf_score"] = round(float(entry["score"]), 6)
        metadata["rerank_rank_before"] = entry["vector_rank"]
        metadata["bm25_rank"] = entry["bm25_rank"]
        metadata["bm25_score"] = (
            round(float(entry["bm25_score"]), 4) if entry["bm25_score"] is not None else None)
        metadata["fallback_rank"] = position
        result.append(Document(page_content=entry["doc"].page_content, metadata=metadata))
    return result