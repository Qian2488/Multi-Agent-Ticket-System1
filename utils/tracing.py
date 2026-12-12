"""LangSmith 全链路追踪接线（需求规格 FR-18）

设计取舍
1. 开关由 config/observability.yml 控制，环境变量 LANGSMITH_TRACING 可临时覆盖；
   没有 API key 时自动降级为 no-op，服务照常启动（与 DASHSCOPE_API_KEY 的降级口径一致）。
2. 只在 api/main.py 的 create_app() 里初始化：模型调用都发生在 API 进程；
   评测脚本不经过这里，不会把批量调用的 trace 打上云（LangSmith 免费层有月度额度）。
3. 同时写新旧两套环境变量（LANGSMITH_* 与 LANGCHAIN_*）：langchain-core 1.x 认新名，
   其他依赖链仍可能读旧名，双写无副作用。
4. key 只从环境变量读，不落配置文件、不进日志。
"""

from __future__ import annotations

import os

from utils.config_hanlder import observability_conf
from utils.logger_handler import get_logger

logger = get_logger("tracing")

# None=未初始化；True/False=首次初始化的结论（同进程内不重复求值）
_state: bool | None = None


def _env_bool(name: str) -> bool | None:
    """读环境变量的布尔值；未设置返回 None（用于区分配置文件默认值）。"""
    value = str(os.environ.get(name) or "").strip().lower()
    if not value:
        return None
    return value in ("1", "true", "yes", "on")


def init_langsmith_tracing() -> bool:
    """初始化 LangSmith tracing。幂等，返回是否启用。

    必须在第一次模型调用之前调用；api/main.py 的 create_app() 已统一接线。
    """
    global _state
    if _state is not None:
        return _state

    conf = dict(observability_conf.get("langsmith") or {})

    enabled = _env_bool("LANGSMITH_TRACING")
    if enabled is None:
        enabled = bool(conf.get("enabled", False))
    if not enabled:
        logger.info("[tracing] LangSmith 未启用（config/observability.yml langsmith.enabled=false）")
        _state = False
        return _state

    key_env = str(conf.get("api_key_env") or "LANGSMITH_API_KEY").strip()
    api_key = str(os.environ.get(key_env) or os.environ.get("LANGCHAIN_API_KEY") or "").strip()
    if not api_key:
        # 显式降级：把开关置 false，避免 langchain-core 读到半开状态反复告警
        os.environ["LANGSMITH_TRACING"] = "false"
        os.environ["LANGCHAIN_TRACING_V2"] = "false"
        logger.warning("[tracing] 未配置 %s，LangSmith tracing 降级关闭；配置后重启服务即可启用",
                       key_env)
        _state = False
        return _state

    project = str(os.environ.get("LANGSMITH_PROJECT") or conf.get("project") or "default").strip()
    endpoint = str(os.environ.get("LANGSMITH_ENDPOINT") or conf.get("endpoint") or "").strip()

    os.environ["LANGSMITH_TRACING"] = "true"
    os.environ["LANGCHAIN_TRACING_V2"] = "true"
    os.environ["LANGSMITH_API_KEY"] = api_key
    os.environ["LANGCHAIN_API_KEY"] = api_key
    os.environ["LANGSMITH_PROJECT"] = project
    os.environ["LANGCHAIN_PROJECT"] = project
    if endpoint:
        os.environ["LANGSMITH_ENDPOINT"] = endpoint
        os.environ["LANGCHAIN_ENDPOINT"] = endpoint

    logger.info("[tracing] LangSmith tracing 已启用 project=%s endpoint=%s",
                project, endpoint or "https://api.smith.langchain.com")
    _state = True
    return _state