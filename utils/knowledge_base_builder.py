"""
知识库构建入口：统一负责向量索引的增量加载与全量重建

用法（从项目根目录执行）：
    python -m utils.knowledge_base_builder              增量加载，已入库文件按md5跳过
    python -m utils.knowledge_base_builder --rebuild    清空向量库与md5记录后全量重建
"""

import argparse
import os

from utils.config_hanlder import chroma_conf
from utils.logger_handler import logger
from utils.path_tools import get_abs_path


def _new_service():
    """延迟导入，避免utils在模块加载期反向依赖RAG包"""
    from RAG.vector_store import VectorStoreService
    return VectorStoreService()


def load_knowledge_base():
    """按md5增量加载，已入库的文件自动跳过"""
    service = _new_service()
    service.load_document()
    return service


def rebuild_knowledge_base():
    """清空向量库与md5记录后全量重建；切分/清洗策略变更时必须走这里"""
    service = _new_service()
    service.vector_store.reset_collection()
    md5_path = get_abs_path(chroma_conf["md5_hex_story"])
    if os.path.exists(md5_path):
        os.remove(md5_path)
    logger.info("[重建知识库]已清空向量库与md5记录，开始全量重建")
    service.load_document()
    logger.info(f"[重建知识库]重建完成，当前集合条数：{service.vector_store._collection.count()}")
    return service


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="构建电商知识库向量索引")
    parser.add_argument("--rebuild", action="store_true", help="清空向量库与md5记录后全量重建")
    args = parser.parse_args()
    store = rebuild_knowledge_base() if args.rebuild else load_knowledge_base()
    print(f"当前集合条数：{store.vector_store._collection.count()}")