"""query_agent 的中间件装配。

顺序即嵌套顺序（列表第一个是最外层）：观测包住限流，限流包住重试，重试包住降级。
限流用 run_limit 防止 ReAct 打转烧钱；重试只兜模型侧瞬时错误；
降级模型在 config/model.yml 的 fallback_chat_model 非空时才启用。

不加 ToolRetryMiddleware：工具层 tool_guard 已按 retryable 自行重试，
再叠一层会让写操作重复提交，与 FR-5 的口径冲突。
"""

from __future__ import annotations

from langchain.agents.middleware import (
    AgentMiddleware,
    ModelCallLimitMiddleware,
    ModelFallbackMiddleware,
    ModelRetryMiddleware,
)

from agent.middleware.trace import TraceMiddleware
from model.model_factory import fallback_chat_model
from utils.config_hanlder import agent_conf
from utils.logger_handler import get_logger

logger = get_logger("agent")


def build_middleware_stack() -> list[AgentMiddleware]:
    stack: list[AgentMiddleware] = [TraceMiddleware()]

    run_limit = int(agent_conf.get("model_run_call_limit", 6) or 0)
    if run_limit > 0:
        stack.append(ModelCallLimitMiddleware(run_limit=run_limit, exit_behavior="end"))

    retries = int(agent_conf.get("model_max_retry", 1) or 0)
    if retries > 0:
        stack.append(ModelRetryMiddleware(max_retries=retries))

    if fallback_chat_model is not None:
        stack.append(ModelFallbackMiddleware(fallback_chat_model))

    logger.info("[mw] 中间件栈已装配 %s", [item.name for item in stack])
    return stack