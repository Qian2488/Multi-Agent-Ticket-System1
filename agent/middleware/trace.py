"""模型 / 工具调用的可观测中间件。

LangChain 1.x 的中间件只在 create_agent 编译出的图里执行，本模块用于 query_agent 节点：
统一记录每次模型调用与工具调用的耗时、token 与结果状态，异常一律原样上抛，
不改变业务分支。日志前缀 [mw]，与编排层的 [graph] 日志区分。
"""

from __future__ import annotations

import time
from typing import Any, Awaitable, Callable

from langchain.agents.middleware import (
    AgentMiddleware,
    ModelRequest,
    ModelResponse,
    ToolCallRequest,
)
from langchain_core.messages import AIMessage, ToolMessage

from utils import token_meter
from utils.logger_handler import get_logger

logger = get_logger("agent")


def _ms(started: float) -> float:
    return (time.perf_counter() - started) * 1000


def _model_name(model: Any) -> str:
    return str(
        getattr(model, "model_name", None)
        or getattr(model, "model", None)
        or type(model).__name__
    )


def _usage_of(messages: list[Any]) -> dict[str, Any]:
    """取本轮 AIMessage 的 usage_metadata；缺失返回空 dict，不猜 0。"""
    for message in messages:
        if not isinstance(message, AIMessage):
            continue
        usage = getattr(message, "usage_metadata", None) or {}
        if usage:
            return dict(usage)
    return {}


def _token_usage(messages: list[Any]) -> str:
    """日志展示用：input/output；缺失时返回 -"""
    usage = _usage_of(messages)
    if usage:
        return f"{usage.get('input_tokens', 0)}/{usage.get('output_tokens', 0)}"
    return "-"


def _tool_name(request: ToolCallRequest) -> str:
    call = getattr(request, "tool_call", None) or {}
    return str(call.get("name") or getattr(request.tool, "name", "unknown"))


class TraceMiddleware(AgentMiddleware):
    """记录模型/工具调用的耗时、token 与结果状态。"""

    name = "trace"

    def wrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], ModelResponse],
    ) -> ModelResponse:
        started = time.perf_counter()
        try:
            response = handler(request)
        except Exception as exc:
            logger.warning("[mw] model_call fail model=%s msgs=%d cost=%.0fms err=%s",
                           _model_name(request.model), len(request.messages),
                           _ms(started), type(exc).__name__)
            raise
        logger.info("[mw] model_call ok model=%s msgs=%d tokens=%s cost=%.0fms",
                    _model_name(request.model), len(request.messages),
                    _token_usage(response.result), _ms(started))
        # create_agent 子图的模型调用不经过 agent._invoke，在这里补一条 token 计量
        token_meter.record(_model_name(request.model), _usage_of(response.result),
                           started=started, elapsed=_ms(started) / 1000)
        return response

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        started = time.perf_counter()
        try:
            response = await handler(request)
        except Exception as exc:
            logger.warning("[mw] model_call fail model=%s msgs=%d cost=%.0fms err=%s",
                           _model_name(request.model), len(request.messages),
                           _ms(started), type(exc).__name__)
            raise
        logger.info("[mw] model_call ok model=%s msgs=%d tokens=%s cost=%.0fms",
                    _model_name(request.model), len(request.messages),
                    _token_usage(response.result), _ms(started))
        token_meter.record(_model_name(request.model), _usage_of(response.result),
                           started=started, elapsed=_ms(started) / 1000)
        return response

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Any],
    ) -> Any:
        started = time.perf_counter()
        try:
            message = handler(request)
        except Exception as exc:
            logger.warning("[mw] tool_call fail tool=%s cost=%.0fms err=%s",
                           _tool_name(request), _ms(started), type(exc).__name__)
            raise
        status = getattr(message, "status", "success") if isinstance(message, ToolMessage) else "command"
        logger.info("[mw] tool_call ok tool=%s status=%s cost=%.0fms",
                    _tool_name(request), status, _ms(started))
        return message

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[Any]],
    ) -> Any:
        started = time.perf_counter()
        try:
            message = await handler(request)
        except Exception as exc:
            logger.warning("[mw] tool_call fail tool=%s cost=%.0fms err=%s",
                           _tool_name(request), _ms(started), type(exc).__name__)
            raise
        status = getattr(message, "status", "success") if isinstance(message, ToolMessage) else "command"
        logger.info("[mw] tool_call ok tool=%s status=%s cost=%.0fms",
                    _tool_name(request), status, _ms(started))
        return message