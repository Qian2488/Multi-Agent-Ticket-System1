"""trace_id：一次 HTTP 请求一个短码，同时写进响应体、响应头与日志。

为什么用 ContextVar 而不是 request.state
    编排层（agent.agent）深处抛出的异常、工具函数的日志，都拿不到 Request 对象；
    ContextVar 让「同一次请求」在任何调用深度都能拿到同一个 trace_id。

异常路径不主动 reset
    /api 的 500 兜底 handler 注册在 ServerErrorMiddleware 上（比业务中间件更外层），
    中间件若在 finally 里清空，兜底 handler 就取不到 trace_id 了。
    ContextVar 按请求任务隔离，任务结束自动丢弃，不需要手工清理。
"""

from __future__ import annotations

import secrets
from contextvars import ContextVar

TRACE_HEADER = "X-Trace-Id"

_TRACE_ID: ContextVar[str] = ContextVar("cs_trace_id", default="")


def new_trace_id() -> str:
    """16 位十六进制：够区分请求，又不至于把日志行撑爆。"""
    return secrets.token_hex(8)


def set_trace_id(value: str) -> str:
    trace_id = str(value or "").strip()[:64] or new_trace_id()
    _TRACE_ID.set(trace_id)
    return trace_id


def get_trace_id() -> str:
    return _TRACE_ID.get() or ""


def clear_trace_id() -> None:
    _TRACE_ID.set("")