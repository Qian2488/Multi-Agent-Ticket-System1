"""ApiSettings：把 config/*.yml 一次性组装成不可变配置对象。

加载时机
    utils/config_hanlder 在进程内首次 import 时读盘一次并常驻（现有行为），
    这里用 @lru_cache(maxsize=1) 再包一层，保证同一进程只组装一次。
    环境变量在「加载时求值」，改值需重启（见 config/api.yml 注释）。

为什么保留原始字典
    健康检查要看 model.yml 的 chat_model、routing.yml 的 decision_model.base_url，
    日志要打 mysql/chroma 的关键项；把 dict 原样带在身上，避免二次读盘。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from utils.config_hanlder import (
    agent_conf,
    api_conf,
    chroma_conf,
    model_conf,
    mysql_conf,
    rag_conf,
    routing_conf,
)


@dataclass(frozen=True)
class ServerSettings:
    host: str = "127.0.0.1"
    port: int = 8000
    workers: int = 1


@dataclass(frozen=True)
class SessionSettings:
    ttl_hours: int = 24
    max_ttl_hours: int = 168
    history_limit: int = 20
    auto_create: bool = True


@dataclass(frozen=True)
class RateLimitSettings:
    rpm: int = 60


@dataclass(frozen=True)
class OrchestrationSettings:
    timeout_s: float = 180.0


@dataclass(frozen=True)
class HealthSettings:
    cache_seconds: float = 5.0


@dataclass(frozen=True)
class MetricsSettings:
    window: int = 1000


@dataclass(frozen=True)
class ApiSettings:
    server: ServerSettings
    session: SessionSettings
    rate_limit: RateLimitSettings
    orchestration: OrchestrationSettings
    health: HealthSettings
    metrics: MetricsSettings
    auth_scheme: str = "session_token"
    # 原始配置字典：健康检查 / 日志 / 透传给 ask() 的参数都从这里取
    agent: dict[str, Any] = field(default_factory=dict)
    model: dict[str, Any] = field(default_factory=dict)
    mysql: dict[str, Any] = field(default_factory=dict)
    rag: dict[str, Any] = field(default_factory=dict)
    chroma: dict[str, Any] = field(default_factory=dict)
    routing: dict[str, Any] = field(default_factory=dict)

    def describe(self) -> dict[str, Any]:
        """写启动日志用：只取非敏感关键项，不打印连接串与口令。"""
        chat_model = self.model.get("chat_model") or self.rag.get("chat_model") or ""
        return {
            "host": self.server.host,
            "port": self.server.port,
            "workers": self.server.workers,
            "chat_model": str(chat_model),
            "anchor_model": str(self.model.get("anchor_model") or ""),
            "rate_limit_rpm": self.rate_limit.rpm,
            "session_ttl_hours": self.session.ttl_hours,
            "orchestration_timeout_s": self.orchestration.timeout_s,
        }


def _section(source: dict[str, Any], name: str) -> dict[str, Any]:
    value = source.get(name)
    return value if isinstance(value, dict) else {}


def _as_int(value: Any, default: int, *, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(number, high))


def _as_float(value: Any, default: float, *, low: float, high: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(number, high))


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


@lru_cache(maxsize=1)
def load_settings() -> ApiSettings:
    """组装 ApiSettings；config/api.yml 缺失时全走代码默认值。"""
    conf = api_conf if isinstance(api_conf, dict) else {}
    server = _section(conf, "server")
    session = _section(conf, "session")
    rate_limit = _section(conf, "rate_limit")
    orchestration = _section(conf, "orchestration")
    health = _section(conf, "health")
    metrics = _section(conf, "metrics")
    auth = _section(conf, "auth")

    return ApiSettings(
        server=ServerSettings(
            host=str(server.get("host") or "127.0.0.1"),
            port=_as_int(server.get("port"), 8000, low=1, high=65535),
            workers=_as_int(server.get("workers"), 1, low=1, high=32),
        ),
        session=SessionSettings(
            ttl_hours=_as_int(session.get("ttl_hours"), 24, low=1, high=168),
            max_ttl_hours=_as_int(session.get("max_ttl_hours"), 168, low=1, high=720),
            history_limit=_as_int(session.get("history_limit"), 20, low=1, high=200),
            auto_create=_as_bool(session.get("auto_create"), True),
        ),
        rate_limit=RateLimitSettings(
            rpm=_as_int(rate_limit.get("rpm"), 60, low=1, high=60000),
        ),
        orchestration=OrchestrationSettings(
            timeout_s=_as_float(orchestration.get("timeout_s"), 180.0, low=1.0, high=1800.0),
        ),
        health=HealthSettings(
            cache_seconds=_as_float(health.get("cache_seconds"), 5.0, low=0.0, high=60.0),
        ),
        metrics=MetricsSettings(
            window=_as_int(metrics.get("window"), 1000, low=50, high=20000),
        ),
        auth_scheme=str(auth.get("scheme") or "session_token"),
        agent=dict(agent_conf or {}),
        model=dict(model_conf or {}),
        mysql=dict(mysql_conf or {}),
        rag=dict(rag_conf or {}),
        chroma=dict(chroma_conf or {}),
        routing=dict(routing_conf or {}),
    )