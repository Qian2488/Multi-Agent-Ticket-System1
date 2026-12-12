"""构建标识：让运行中的容器能回答「这是哪个版本、哪个提交」。

值全部来自构建期注入的环境变量（compose build args -> 镜像 ENV），模块加载时读取一次，
缺失或为空时回退到安全默认值。这里不做任何格式校验：即使 CS_BUILD_SHA 不是 7-40 位
十六进制，也只原样展示，绝不抛异常。字段仅供排查与审计，不参与任何业务分支。
"""

from __future__ import annotations

import os

DEFAULT_VERSION = "dev"
DEFAULT_COMMIT = "unknown"
DEFAULT_BUILT_AT = ""


def _read_env(name: str, default: str) -> str:
    """读取环境变量并在缺失/空值时回退默认值；永远返回 str。"""
    value = os.environ.get(name)
    if value is None:
        return default
    text = str(value).strip()
    return text or default


version = _read_env("CS_VERSION", DEFAULT_VERSION)
commit = _read_env("CS_BUILD_SHA", DEFAULT_COMMIT)
built_at = _read_env("CS_BUILD_TIME", DEFAULT_BUILT_AT)


def short_commit(value: str | None = None) -> str:
    """返回前 7 位提交号；没有可用提交（空 / unknown）时返回 ``unknown``。"""
    raw = commit if value is None else value
    text = str(raw or "").strip()
    if not text or text.lower() == DEFAULT_COMMIT:
        return DEFAULT_COMMIT
    return text[:7]


def as_dict() -> dict[str, str]:
    """健康检查使用的稳定 JSON 结构；纯内存计算，不触发任何 I/O。"""
    return {
        "version": version,
        "commit": commit,
        "short_commit": short_commit(),
        "built_at": built_at,
    }
