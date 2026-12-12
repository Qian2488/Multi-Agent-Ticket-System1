"""运行上下文：给 LangSmith trace 注入 run 名、tag 与 metadata。

为什么用 ContextVar 而不是给 ask() 加参数
    `agent.ask()` 是对外契约，评测不能为了打标签改签名。ContextVar 让
    `_prepare` 在任何调用深度取到评测侧临时设置的上下文；默认空值下
    run_name 仍是 cs-agent-turn、不写 tags、metadata 只有 session_id/user_id，
    生产行为与接入前完全一致。

线程边界
    ContextVar 不跨线程自动传播：`chain_adapter` 的 ask 跑在
    ThreadPoolExecutor 工作线程里，所以 push/pop 必须在工作线程内完成，
    不能在主线程设置后指望子线程继承。

metadata 只允许 JSON 可序列化值
    LangSmith 会把 metadata 原样上传；放对象进去会在序列化处炸掉整条 trace。
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RunContext:
    """一条 trace 的命名与检索标签；空字段表示沿用生产默认值。"""

    run_name: str = ""
    tags: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


_CURRENT: ContextVar[RunContext | None] = ContextVar("cs_run_context", default=None)


def current() -> RunContext | None:
    return _CURRENT.get()


def push(*, run_name: str = "", tags: list[str] | tuple[str, ...] = (),
         metadata: dict[str, Any] | None = None) -> Token:
    """设置当前线程的上下文；返回的 token 交给 pop() 还原。"""
    context = RunContext(
        run_name=str(run_name or ""),
        tags=tuple(str(item) for item in tags if str(item).strip()),
        metadata=dict(metadata or {}),
    )
    return _CURRENT.set(context)


def pop(token: Token | None) -> None:
    """还原到 push 之前的值；token 失效时退化为清空，绝不把异常抛给业务。"""
    if token is None:
        return
    try:
        _CURRENT.reset(token)
    except (ValueError, RuntimeError):
        _CURRENT.set(None)


def config_run_name(default: str) -> str:
    context = current()
    return context.run_name if context and context.run_name else default


def config_tags() -> list[str]:
    context = current()
    return list(context.tags) if context else []


def config_metadata(base: dict[str, Any]) -> dict[str, Any]:
    """把上下文 metadata 并进基础 metadata；返回新 dict，不修改入参。"""
    merged = dict(base)
    context = current()
    if context:
        merged.update(context.metadata)
    return merged