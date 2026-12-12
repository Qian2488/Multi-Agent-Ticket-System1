"""
RAG总结服务类:用户提问，搜索参考资料，将用户提问和参考资料提交给模型，让模型总结回复
"""
import os
from RAG.vector_store import VectorStoreService
from utils.prompt_handler import build_prompt
from model.model_factory import chat_model
from langchain_core.messages import HumanMessage
from utils.logger_handler import logger
"""
from langchain_core.prompts import PromptTemplate
from langchain_core.output_parsers import StrOutputParser
from langchain_core.documents import Document
"""

# 检索不到任何依据时的兜底话术（对应模板中的 TPL-05）
FALLBACK_ANSWER = "这个问题我暂时没有查到可靠依据，已为您转接人工客服进一步核实，请稍候。"

class RagSummarizeService(object):
    def __init__(self):
        self.vector_store = VectorStoreService()
        self.retriever = self.vector_store.get_retriever()
        self.model = chat_model
        
    @staticmethod
    def __format__context(docs) -> tuple[str, str]:
        """把检索片段拼成带编号的文本，并同步产出编号→标题清单供自检使用"""
        blocks: list[str] = []
        sources: list[str] = []
        for i,doc in enumerate(docs,1):
            source = doc.metadata.get("source","未标注来源")
            title = os.path.splitext(os.path.basename(source))[0]
            # 编号统一大写 [S{i}]：与 RAG_answer_generation / retrieval_judge / answer_self_check
            # 三个 prompt 的引用契约一致（2026-12-06 实测：小写 [s{i}] 会触发自检引用完整性失败）
            blocks.append(f"[S{i}] 来源文档：《{title}》 \n{doc.page_content.strip()}")
            sources.append(f"[S{i}] 《{title}》")
        return "\n\n".join(blocks),"\n".join(sources)
    
    @staticmethod
    def _format_history(history,limit: int=5) -> str:
        """最近 N 轮对话转成文本；history 结构按项目实际存储调整"""
        if not history:
            return "（无历史对话，本次为会话首轮）"
        lines: list[str] = []
        for turn in history[-limit:]:
            role = "用户" if turn.get("role") == "user" else "客服"
            lines.append(f"{role}: {turn.get('content', '')}")
        return "\n".join(lines)
    
    def answer(
        self,
        query: str,
        user_id: str,
        session_id: str | None = None,
        history: list[dict] | None = None,
        memory: str | None = None,
    ) -> tuple[str, str]:
        """返回 (答复正文, 来源清单)"""
        docs = self.retriever.invoke(query)
        if not docs:
            logger.warning(f"[RAG] 未检索到有效片段 session={session_id} query={query}")
            return FALLBACK_ANSWER, ""
        context, source_list = self.__format__context(docs)
        prompt_text = build_prompt(
            "RAG_answer_generation",
            ASSISTANT_ROLE="电商平台售后客服",
            BUSINESS_DOMAIN="商品咨询、售后规则与流程解释",
            SESSION_ID=f"{user_id}:{session_id}" if session_id else user_id,
            USER_QUERY=query,
            CONVERSATION_HISTORY=self._format_history(history),
            LONG_TERM_MEMORY=memory,
            RETRIEVED_CONTEXT=context,
        )
        logger.info(f"[RAG] 命中 {len(docs)} 条片段 session={session_id}")
        reply = self.model.invoke([HumanMessage(content=prompt_text)])
        return reply.content.strip(), source_list
    
if __name__ == '__main__':
    service = RagSummarizeService()
    answer, sources = service.answer(
    query="保健食品页面必须标注的警示语是什么？",
    user_id="u1001",
    session_id="s20261123a",
    history=[{"role": "user", "content": "我上周买的"}, {"role": "assistant", "content": "好的，请说明问题"}],
    memory=None,   # 没有画像就传 None，模板会整段省略
    )
    print(answer, sources)