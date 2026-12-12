"""意图示例库构建脚本：jsonl → Chroma collection（intent_examples）。

用法（项目根目录）：
    python -m utils.intent_example_builder --validate        # 只校验 jsonl，不建库
    python -m utils.intent_example_builder --rebuild         # 先删后建，全量重建
    python -m utils.intent_example_builder --append FILE     # 增量追加（重复 id 自动跳过）

为什么单独一个 collection：
知识库 collection `agent` 只服务 RAG 问答，意图示例混进去会污染检索；两者共用 embedding
模型与 persist 目录，但向量空间互不干扰。示例库只做检索，不进任何训练。

校验口径：
1. 字段齐全、类型正确；intent / secondary_intents 必须是 8 标签之一。
2. id 与 text 不得重复（text 归一化后比较，避免全角空格等伪差异）。
3. 示例库只做检索，不进入任何训练；如需与外部验收集做隔离，请在外部脚本中完成。
4. 类别均衡只告警不拦截：任一意图少于 min_per_intent 时提示补样本。
"""

from __future__ import annotations

import argparse
import json
import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from agent.routing.contracts import VALID_INTENTS  # noqa: E402
from utils.config_hanlder import routing_conf  # noqa: E402
from utils.logger_handler import logger  # noqa: E402
from utils.path_tools import get_abs_path  # noqa: E402

# DashScope embedding 单次批量上限有限，自己分批更稳，避免一次请求过大被拒
BATCH_SIZE = 8
_REQUIRED_FIELDS = ("id", "text", "intent")
_VALID_SOURCES = ("manual", "production", "paraphrase")
_VALID_SPLITS = ("dev", "holdout")


def _vector_conf() -> dict:
    return routing_conf.get("vector") or {}


def _examples_path() -> str:
    return get_abs_path(str(_vector_conf().get("examples_path")
                            or "data/intent_routing/examples.jsonl"))


def _collection_name() -> str:
    return str(_vector_conf().get("collection_name") or "intent_examples")


def _persist_directory() -> str:
    return get_abs_path(str(_vector_conf().get("persist_directory") or "chroma_db"))


def _normalize(text: str) -> str:
    return "".join(str(text or "").split()).lower()


def load_examples(path: str) -> list[dict]:
    """读 jsonl；坏行直接跳过并计数，不因为一行脏数据丢掉整份示例。"""
    examples: list[dict] = []
    with open(path, "r", encoding="utf-8-sig") as f:
        for line_no, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except ValueError as exc:
                logger.warning("[意图示例] 第 %d 行 JSON 解析失败：%s，已跳过", line_no, exc)
                continue
            if isinstance(item, dict):
                examples.append(item)
            else:
                logger.warning("[意图示例] 第 %d 行不是对象，已跳过", line_no)
    return examples


def validate(examples: list[dict]) -> tuple[list[dict], list[str]]:
    """返回 (可用示例, 问题清单)。问题清单用于打印；致命问题由调用方决定是否中止。"""
    problems: list[str] = []
    valid: list[dict] = []
    seen_ids: set[str] = set()
    seen_texts: set[str] = set()

    for item in examples:
        missing = [field for field in _REQUIRED_FIELDS if not str(item.get(field) or "").strip()]
        if missing:
            problems.append(f"缺少字段 {missing}：{item}")
            continue
        example_id = str(item["id"]).strip()
        text = str(item["text"]).strip()
        intent = str(item["intent"]).strip().upper()
        if intent not in VALID_INTENTS:
            problems.append(f"{example_id} 的 intent={item['intent']!r} 不在封闭集合内")
            continue
        if example_id in seen_ids:
            problems.append(f"id 重复：{example_id}")
            continue
        normalized = _normalize(text)
        if normalized in seen_texts:
            problems.append(f"text 重复：{example_id} → {text}")
            continue
        secondary = []
        for label in item.get("secondary_intents") or []:
            label = str(label).strip().upper()
            if label not in VALID_INTENTS or label == intent or label in secondary:
                problems.append(f"{example_id} 的 secondary_intents 含非法/重复值 {label!r}")
                continue
            secondary.append(label)
        source = str(item.get("source") or "manual").strip()
        if source not in _VALID_SOURCES:
            problems.append(f"{example_id} 的 source={source!r} 非法，已按 manual 处理")
            source = "manual"
        split = str(item.get("split") or "dev").strip()
        if split not in _VALID_SPLITS:
            problems.append(f"{example_id} 的 split={split!r} 非法，已按 dev 处理")
            split = "dev"

        seen_ids.add(example_id)
        seen_texts.add(normalized)
        valid.append({
            "id": example_id,
            "text": text,
            "intent": intent,
            "secondary_intents": secondary,
            "expect_clarify": bool(item.get("expect_clarify")),
            "source": source,
            "split": split,
            "enabled": item.get("enabled", True) is not False,
            "note": str(item.get("note") or ""),
            "version": int(item.get("version") or 1),
        })
    return valid, problems


def report_balance(examples: list[dict], min_per_intent: int = 10) -> list[str]:
    counts = {label: 0 for label in VALID_INTENTS}
    for item in examples:
        if item["enabled"]:
            counts[item["intent"]] += 1
    warnings = [f"意图 {label} 只有 {count} 条（建议 ≥{min_per_intent}）"
                for label, count in counts.items() if count < min_per_intent]
    logger.info("[意图示例] 类别分布：%s", counts)
    return warnings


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


def _build_store(reset: bool = False):
    """延迟 import：只为建库时拉起 embedding 与 Chroma，不影响其他模块导入。"""
    Chroma = _chroma_class()
    from model.model_factory import embedding_model

    if reset:
        try:
            existing = Chroma(collection_name=_collection_name(),
                              embedding_function=embedding_model,
                              persist_directory=_persist_directory())
            existing.delete_collection()
            logger.info("[意图示例] 已删除旧 collection=%s", _collection_name())
        except Exception as exc:  # noqa: BLE001  collection 不存在时删除会抛，属正常路径
            logger.info("[意图示例] 旧 collection 不存在或已删除：%s", exc)

    return Chroma(collection_name=_collection_name(),
                  embedding_function=embedding_model,
                  persist_directory=_persist_directory())


def _to_metadata(item: dict) -> dict:
    """Chroma 只接受标量元数据，列表要压成字符串。"""
    return {
        "example_id": item["id"],
        "intent": item["intent"],
        "secondary_intents": ",".join(item["secondary_intents"]),
        "expect_clarify": bool(item["expect_clarify"]),
        "source": item["source"],
        "split": item["split"],
        "version": int(item["version"]),
        "note": item["note"],
    }


def index_examples(examples: list[dict], *, reset: bool) -> int:
    enabled = [item for item in examples if item["enabled"]]
    if not enabled:
        logger.warning("[意图示例] 没有 enabled=true 的示例，跳过建库")
        return 0

    store = _build_store(reset=reset)
    existing_ids = set()
    if not reset:
        try:
            existing_ids = {str(item) for item in store.get(include=[])["ids"]}
        except Exception as exc:  # noqa: BLE001  空库/新库读 ids 可能报错，按空处理
            logger.info("[意图示例] 读取已有 id 失败（按空库处理）：%s", exc)

    pending = [item for item in enabled if item["id"] not in existing_ids]
    if not pending:
        logger.info("[意图示例] 所有示例已存在，无需追加")
        return 0

    for start in range(0, len(pending), BATCH_SIZE):
        batch = pending[start:start + BATCH_SIZE]
        store.add_texts(
            texts=[item["text"] for item in batch],
            metadatas=[_to_metadata(item) for item in batch],
            ids=[item["id"] for item in batch],
        )
        logger.info("[意图示例] 已写入 %d/%d", min(start + BATCH_SIZE, len(pending)), len(pending))
    return len(pending)


def main() -> int:
    parser = argparse.ArgumentParser(description="意图示例库校验与建库")
    parser.add_argument("--validate", action="store_true", help="只校验，不建库")
    parser.add_argument("--rebuild", action="store_true", help="先删后建，全量重建")
    parser.add_argument("--append", metavar="FILE", help="增量追加指定 jsonl 文件")
    parser.add_argument("--path", help="覆盖示例库路径（默认取 config/routing.yml）")
    args = parser.parse_args()

    target = args.append or args.path or _examples_path()
    if not os.path.exists(target):
        logger.error("[意图示例] 文件不存在：%s", target)
        return 2

    examples, problems = validate(load_examples(target))
    for problem in problems:
        logger.warning("[意图示例] %s", problem)

    if args.append:
        added = index_examples(examples, reset=False)
        logger.info("[意图示例] 追加完成：新增 %d 条，collection=%s", added, _collection_name())
        return 0

    warnings = report_balance(examples)
    for warning in warnings:
        logger.warning("[意图示例] %s", warning)

    if problems:
        logger.error("[意图示例] 校验发现 %d 个问题，先修数据再建库", len(problems))
        return 3

    if args.validate:
        logger.info("[意图示例] 校验通过，共 %d 条（enabled=%d）", len(examples),
                    len([item for item in examples if item["enabled"]]))
        return 0

    if args.rebuild:
        count = index_examples(examples, reset=True)
        logger.info("[意图示例] 重建完成：%d 条 → collection=%s", count, _collection_name())
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
