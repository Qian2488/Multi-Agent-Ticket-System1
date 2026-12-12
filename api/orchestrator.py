"""AgentOrchestrator：全服务唯一的编排入口。

约束
    任何路由都不允许复制编排逻辑（拼 prompt、判意图、调工具、写库顺序都在
    agent/graph 里），这里只做三件事：延迟导入、预热编译图、套一层超时。

为什么延迟导入
    model/model_factory.py 在模块级读 os.environ["DASHSCOPE_API_KEY"]，
    导入即执行。放在 lifespan 内导入，缺 key 时进程仍能起来并对外报告
    「依赖不可用」，而不是整个服务起不来。
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any, Awaitable, Callable

from api.settings import ApiSettings
from utils.logger_handler import get_logger

logger = get_logger("api")

# 只把 ask() 对外声明的参数透传进去，防止调用方顺手塞内部字段
ASK_KWARGS = ("user_query", "user_id", "session_id", "history", "memory", "confirm_token")

AskAsync = Callable[..., Awaitable[dict[str, Any]]]


class AgentOrchestrator:
    def __init__(self, ask_async: AskAsync, timeout_s: float) -> None:
        self._ask_async = ask_async
        self._timeout_s = max(1.0, float(timeout_s or 180.0))

    async def ask(self, **kwargs: Any) -> dict[str, Any]:
        """超时只结束 HTTP 等待，已经进入图的工具可能继续跑完——

        所以前端超时提示要引导「刷新会话消息确认结果」，不能提示「未提交」。
        """
        payload = {key: kwargs[key] for key in ASK_KWARGS if key in kwargs}
        return await asyncio.wait_for(self._ask_async(**payload), timeout=self._timeout_s)


def build_orchestrator(settings: ApiSettings) -> AgentOrchestrator:
    """在 lifespan 里用 asyncio.to_thread 调用：导入 + 编译图是同步阻塞的重活。"""
    if not os.environ.get("DASHSCOPE_API_KEY", "").strip():
        raise RuntimeError("DASHSCOPE_API_KEY 未配置，编排层无法启动")

    started = time.perf_counter()
    from agent.agent import ask_async, build_graph   # noqa: PLC0415 - 必须延迟导入

    build_graph()                                    # lru_cache(maxsize=1)：失败在启动期暴露
    logger.info("[api] 编排层就绪，图编译耗时 %.1fs", time.perf_counter() - started)
    return AgentOrchestrator(ask_async, timeout_s=settings.orchestration.timeout_s)