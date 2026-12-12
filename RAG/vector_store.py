
from typing import Any

from langchain_chroma import Chroma
from langchain_core.documents import Document
from utils.config_hanlder import chroma_conf, rag_conf
from model.model_factory import embedding_model
from langchain_text_splitters import RecursiveCharacterTextSplitter
import os,re
from RAG import bm25, rerank
from utils.path_tools import get_abs_path
from utils.file_handler import get_file_md5_hex,txt_loader,pdf_loader,md_loader,docx_loader,listdir_with_allowed_type
from utils.logger_handler import logger

def _shingles(text: str, size: int = 5) -> frozenset[str]:
    """把文本压成 5-gram 集合，用于判断两个分片是否近重复"""
    compact = re.sub(r"\s+", "", text)
    return frozenset(compact[i:i + size] for i in range(max(0, len(compact) - size + 1)))

def _is_near_duplicate(signature: frozenset[str], seen: list[frozenset[str]], threshold: float) -> bool:
    """Jaccard 相似度超过阈值即判为重复；过短的碎片不参与判定，避免误杀"""
    if len(signature) < 8:
        return False
    for other in seen:
        if len(other) < 8:
            continue
        union = signature | other
        if union and len(signature & other) / len(union) >= threshold:
            return True
    return False


class DynamicStructureSplitter:
    def __init__(self,min_size: int,max_size: int):
        self.min_size = min_size
        self.max_size = max_size
    @staticmethod
    def _split_paragraphs(text: str) -> list[str]:
        return [p.strip() for p in re.split(r"\n\s*\n+",text) if p.strip()]
    @staticmethod
    def _split_sentences(text: str) -> list[str]:
        return [s for s in re.split(r"(?<=[。！？；!?;])",text) if s.strip()]
    @staticmethod
    def _hard_cut(text: str,max_size: int) -> list[str]:
        return [text[i:i + max_size] for i in range(0 ,len(text),max_size)]
    
    def _to_units(self,text: str) -> list[str]:
        units: list[str] = []
        for para in self._split_paragraphs(text):
            if len(para) <= self.max_size:
                units.append(para)
            else:
                for sent in self._split_sentences(para):
                    if len(para) <= self.max_size:
                        units.append(sent)
                    else:
                        units.extend(self._hard_cut(sent,self.max_size))
        return units
    def _merge(self, units: list[str], joiner: str) -> list[str]:
        chunks: list[str] = []
        current = ""
        for unit in units:
            candidate = unit if not current else current + joiner + unit
            if current and len(candidate) > self.max_size:
                chunks.append(current)
                current = unit
            else:
                current = candidate
        if current:
            if chunks and len(current) < self.min_size:
                chunks[-1] = chunks[-1] + joiner + current
            else:
                chunks.append(current)
        return chunks
    def split_text(self, text: str) -> list[str]:
        chunks: list[str] = []
        for para in self._split_paragraphs(text):
            if len(para) <= self.max_size:
                chunks.append(para)
                continue
            sentences = self._split_sentences(para)
            if len(sentences) <= 1:
                chunks.extend(self._hard_cut(para, self.max_size))
                continue
            merged = self._merge(sentences, joiner="")
            if merged and len(merged[-1]) < self.min_size:
                tail = merged.pop()
                if chunks:
                    chunks[-1] = chunks[-1] + "\n" + tail
                elif merged:
                    merged[-1] = merged[-1] + tail
                else:
                    merged = [tail]
            chunks.extend(merged)
        return [c for c in chunks if c.strip()]
    def split_documents(self, documents: list[Document]) -> list[Document]:
        result: list[Document] = []
        for doc in documents:
            for i, chunk in enumerate(self.split_text(doc.page_content)):
                metadata = {**doc.metadata, "chunk_index": i}
                result.append(Document(page_content=chunk, metadata=metadata))
        return result

class VectorStoreService:
    def __init__(self):
         self.vector_store = Chroma(
            collection_name = chroma_conf["collection_name"],
            embedding_function = embedding_model,
            persist_directory = chroma_conf["persist_directory"]
         )
         if chroma_conf.get("split_mode", "fixed") == "dynamic":
             self.spliter = DynamicStructureSplitter(
                min_size = chroma_conf["min_chunk_size"],
                max_size = chroma_conf["max_chunk_size"],
             )
         else:
             self.spliter = RecursiveCharacterTextSplitter(
                chunk_size = chroma_conf["chunk_size"],
                chunk_overlap = chroma_conf["chunk_overlap"],
                separators = chroma_conf["separators"],
                length_function = len
             )
    
    def get_retriever(self):
         #不再用 mmr：mmr 只做多样性筛选、不卡相关性，库里无相关知识时也会硬凑 k 条
         return self.vector_store.as_retriever(
            search_type="similarity_score_threshold",
            search_kwargs={
                "k": chroma_conf["k"],
                "score_threshold": chroma_conf.get("score_threshold", 0.3),
            },
        )
    
    def search_with_score(self, query: str, k: int | None = None):
        """返回 [(Document, l2距离)]，距离越小越相关，供标定阈值用"""
        return self.vector_store.similarity_search_with_score(
            query, k=k or chroma_conf.get("fetch_k", 20)
        )

    def _recall(self, query: str, k: int) -> list[Document]:
        """向量召回。

        候选数口径：`max(k * candidate_multiplier, candidate_min)`（2026-12-07 起
        candidate_min=40，之前为 20）。距离门时机由 `rerank.distance_gate` 决定：
        post（默认）不在召回阶段过滤，留给重排后处理；pre 即改造前的候选前置过滤，
        保留给口径对比用。
        """
        rerank_conf = rag_conf.get("rerank") or {}
        multiplier = max(int(rerank_conf.get("candidate_multiplier") or 4), 1)
        candidate_min = int(rerank_conf.get("candidate_min") or chroma_conf.get("fetch_k", 20))
        pairs = self.vector_store.similarity_search_with_score(
            query, k=max(k * multiplier, candidate_min)
        )
        max_distance = chroma_conf.get("max_distance")
        gate_pre = str(rerank_conf.get("distance_gate", "post") or "post").lower() == "pre"
        docs: list[Document] = []
        for doc, distance in pairs:
            if gate_pre and max_distance and float(distance) > float(max_distance):
                continue
            metadata = dict(doc.metadata or {})
            metadata["vector_distance"] = round(float(distance), 4)
            docs.append(Document(page_content=doc.page_content, metadata=metadata))

        # 重排开启时补一路关键词候选：向量 top-40 仍可能漏掉短事实问句的金标分片。
        # 关闭重排时保持旧口径（纯向量 + max_distance），避免改变默认交付态。
        if rerank.enabled():
            keyword_docs = self._keyword_recall(query)
            if keyword_docs:
                # 关键词命中的分片必须占住前列；如果它本来就在向量候选里，
                # 也要从原位置前移，否则 RRF 仍会把它压到 top-k 之外。
                merged: list[Document] = []
                seen: set[str] = set()
                for doc in keyword_docs + docs:
                    key = bm25.doc_key(doc.metadata, doc.page_content)
                    if key in seen:
                        continue
                    seen.add(key)
                    merged.append(doc)
                if len(merged) != len(docs):
                    logger.info("[检索] 关键词召回补充候选 %d 条（重排窗口共用）",
                                len(merged) - len(docs))
                docs = merged
        return docs

    def _load_bm25_payload(self) -> dict[str, Any]:
        """降级索引的数据源：Chroma 全量分片（当前 131 条，首次建索引 < 20ms）。"""
        return self.vector_store.get(include=["documents", "metadatas"])

    def _keyword_recall(self, query: str) -> list[Document]:
        """BM25 关键词召回补充候选。

        向量召回对「颜色材质能不能空着」这类短事实问句容易漏掉同义/列举型分片，
        而 BM25 往往能把金标排到第 1。这里只做候选补充，不直接定稿：重排可用时
        交给 Cross-Encoder 判定，重排不可用时由 `_bm25_fallback` 的 RRF 融合排序。
        """
        conf = rag_conf.get("rerank") or {}
        limit = max(int(conf.get("keyword_recall_top", 0) or 0), 0)
        if limit <= 0:
            return []
        try:
            bundle = bm25.get_bundle(str(chroma_conf["collection_name"]),
                                     self._load_bm25_payload)
            if bundle is None:
                return []
            docs: list[Document] = []
            for rank, (position, score) in enumerate(bundle.index.top_k(query, limit), 1):
                doc = bundle.document(position)
                metadata = dict(doc.metadata or {})
                metadata.update({"bm25_rank": rank,
                                 "bm25_score": round(float(score), 4),
                                 "recall_source": "keyword"})
                docs.append(Document(page_content=doc.page_content, metadata=metadata))
            return docs
        except Exception as exc:  # noqa: BLE001 关键词通道失败不能打断检索
            logger.warning("[检索] 关键词召回补充失败，沿用向量候选：%s", exc)
            return []

    def _bm25_fallback(self, query: str, docs: list[Document], k: int,
                       reason: str) -> list[Document]:
        """BM25 + 向量名次融合的降级排序。

        `fallback.mode=vector_only` 或「主动关闭且 trigger_on_disabled=false」时返回空，
        调用方会退纯向量顺序——后者就是改造前的行为，用于保住「关闭即回旧口径」。
        """
        params = rerank.fallback_conf()
        if str(params.get("mode", "bm25") or "bm25").lower() != "bm25":
            return []
        if reason == "disabled" and not bool(params.get("trigger_on_disabled", False)):
            return []
        bundle = bm25.get_bundle(str(chroma_conf["collection_name"]), self._load_bm25_payload)
        if bundle is None:
            return []
        return bm25.hybrid_rank(query, docs, bundle, limit=k, conf=params)

    def search_with_rerank(self, query: str, k: int | None = None,
                           diagnostics: dict[str, Any] | None = None) -> list[Document]:
        """召回 + 语义重排（失败走 BM25 降级）：三态见 RAG/rerank.py 模块说明。"""
        k = max(int(k or chroma_conf["k"]), 1)
        docs = self._recall(query, k)
        if not docs:
            return []
        gate_pre = str((rag_conf.get("rerank") or {}).get("distance_gate", "post")
                       or "post").lower() == "pre"
        max_distance = chroma_conf.get("max_distance")
        return rerank.rerank_documents(
            query, docs, top_n=k, diagnostics=diagnostics,
            distance_limit=None if gate_pre or not max_distance else float(max_distance),
            fallback=lambda reason: self._bm25_fallback(query, docs, k, reason),
        )

    def search(self, query: str, k: int | None = None) -> list[Document]:
        """带距离阈值与语义重排的检索：知识库里确实没有相关内容时返回空列表，不硬凑 k 条"""
        return self.search_with_rerank(query, k=k)

    def load_document(self):
        def check_md5_hex(md5_for_check: str):
            if not os.path.exists(get_abs_path(chroma_conf["md5_hex_story"])):
                open(get_abs_path(chroma_conf["md5_hex_story"]),'w',encoding='utf-8').close()
                return False
            with open(get_abs_path(chroma_conf["md5_hex_story"]),'r',encoding='utf-8') as f:
                for line in f.readlines():
                    line = line.strip()
                    if line == md5_for_check:
                        return True
                return False
        def save_md5_hex(md5_for_check: str):
            with open(get_abs_path(chroma_conf["md5_hex_story"]),'a',encoding='utf-8') as f:
                f.write(md5_for_check+'\n')
        def get_file_document(read_path: str, data_root: str):
            suffix = os.path.splitext(read_path)[1].lower()
            if suffix == ".txt":
                return txt_loader(read_path, trusted_root=data_root)
            if suffix == ".pdf":
                return pdf_loader(read_path, trusted_root=data_root)
            if suffix in (".md", ".markdown"):
                return md_loader(read_path, trusted_root=data_root)
            if suffix == ".docx":
                return docx_loader(read_path, trusted_root=data_root)
            return []
        data_root = get_abs_path(chroma_conf["data_path"])
        allow_files_path: list[str] = listdir_with_allowed_type(
            data_root,
            tuple(chroma_conf["allow_knowledge_file_type"]),
            trusted_root=data_root,
        )
        seen_signatures: list[frozenset[str]] = []
        dedupe_threshold = chroma_conf.get("dedupe_threshold", 0.9)
        for path in allow_files_path:
            md5_hex = get_file_md5_hex(path, trusted_root=data_root)
            
            if check_md5_hex(md5_hex):
                logger.info(f"[加载知识库]{path}内容已经存在知识库中，跳过")
                continue
            try:
                documents: list[Document] = get_file_document(path, data_root)
                if not documents:
                    logger.warning(f"[加载知识库]{path}内没有有效文本内容，跳过")
                    continue
                split_document: list[Document] = self.spliter.split_documents(documents)
                if not split_document:
                    logger.warning(f"[加载知识库]{path}分片后没有有效文本内容，跳过")
                    continue
                kept: list[Document] = []
                for chunk in split_document:
                    signature = _shingles(chunk.page_content)
                    if _is_near_duplicate(signature, seen_signatures, dedupe_threshold):
                        continue
                    kept.append(chunk)
                    seen_signatures.append(signature)
                dropped = len(split_document) - len(kept)
                if dropped:
                    logger.info(f"[加载知识库]{path}剔除重复/模板分片 {dropped} 个")
                if not kept:
                    logger.warning(f"[加载知识库]{path}分片全部为重复模板内容，跳过")
                    save_md5_hex(md5_hex)
                    continue
                self.vector_store.add_documents(kept)
                save_md5_hex(md5_hex)
                logger.info(f"[加载知识库]{path}内容加载成功")
            except Exception as e:
                logger.error(f"[加载知识库]{path}加载失败：{str(e)}",exc_info=True)
                continue
            
if __name__ == '__main__':
    vs = VectorStoreService()
    vs.load_document()
    input = "预算 500 内，要防水加长续航，有哪些可选？"
    for i, (doc, score) in enumerate(vs.search_with_score(input, k=5), 1):
        source = os.path.basename(doc.metadata.get("source", ""))
        print(f"[{i}] 距离={score:.4f} 来源={source}")
        print(doc.page_content)
        print("-"*20)