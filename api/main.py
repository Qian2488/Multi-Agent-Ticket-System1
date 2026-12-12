"""应用装配：create_app + lifespan + trace 中间件 + 异常处理器 + 路由挂载。

上下文管理器的三条原则
1. 只做「创建 / 预热 / 释放」，不抛异常中断启动：编排层失败也要能起来，
   用 /api/health/ready 的 503 与对话接口的 DEPENDENCY_UNAVAILABLE 表达降级。
2. 延迟导入 agent：model/model_factory.py 顶层读 DASHSCOPE_API_KEY。
3. 释放 MySQL 连接池，避免 reload 时句柄泄漏。
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, HTTPException, Request
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles

from api.errors import install_handlers
from api.limiter import build_rate_limiter
from api.metrics import MetricsRegistry
from api.orchestrator import build_orchestrator
from api.routers import conversation, health
from api.routers import metrics as metrics_router
from api.routers import session
from api.settings import ApiSettings, load_settings
from api.trace import TRACE_HEADER, clear_trace_id, set_trace_id
from utils import build_info
from utils.conversation_store import ConversationSessionStore
from utils.logger_handler import get_logger
from utils.redact import scrub_text
from utils.session_store import SessionStore
from utils.tracing import init_langsmith_tracing

logger = get_logger("api")
STATIC_DIR = Path(__file__).resolve().parent / "static"

# /docs 与 /openapi.json 默认关闭（fail-closed）；仅显式 CS_API_DOCS=1 时才挂载。
DOCS_ENV_VAR = "CS_API_DOCS"
_TRUE_VALUES = {"1", "true", "yes", "on"}

# API 面安全响应头：不允许被页面内联资源、框架嵌套或 Referer 外带。
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
}

# 显式开启文档时，Swagger UI 需要加载本站静态 JS/CSS；其余仍保持最小权限。
_DOCS_CSP = (
    "default-src 'self'; img-src 'self' data:; "
    "script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
    "frame-ancestors 'none'"
)


def docs_enabled() -> bool:
    """读 CS_API_DOCS：默认 0（关闭），只有显式真值才开放文档面。"""
    return str(os.getenv(DOCS_ENV_VAR, "0") or "").strip().lower() in _TRUE_VALUES


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: ApiSettings = getattr(app.state, "settings", None) or load_settings()
    app.state.settings = settings

    app.state.message_store = SessionStore()
    app.state.conversation_store = ConversationSessionStore()
    if getattr(app.state, "metrics", None) is None:
        app.state.metrics = MetricsRegistry(window=settings.metrics.window)
    if getattr(app.state, "limiter", None) is None:
        app.state.limiter = build_rate_limiter(
            rpm=settings.rate_limit.rpm, workers=settings.server.workers)
    app.state.orchestrator = None
    app.state.startup_error = ""
    logger.info("[api] 启动中 %s", settings.describe())
    logger.info("[api] 构建标识 version=%s commit=%s built_at=%s",
                build_info.version, build_info.short_commit(), build_info.built_at or "-")

    try:
        # 导入图 + lru_cache 编译，同步阻塞，丢到线程池避免卡住事件循环
        app.state.orchestrator = await asyncio.to_thread(build_orchestrator, settings)
    except Exception as exc:  # noqa: BLE001 - 降级启动：健康检查会持续报 503
        app.state.startup_error = scrub_text(exc)
        logger.exception("[api] 编排层初始化失败，服务以降级模式启动：%s",
                         scrub_text(exc))

    try:
        yield
    finally:
        try:
            from mysql.mysql_connector import connector

            await asyncio.to_thread(connector.close)
        except Exception as exc:  # noqa: BLE001 - 释放失败不该影响退出
            logger.warning("[api] 释放 MySQL 连接池失败：%s", scrub_text(exc))
        logger.info("[api] 已释放资源")


def _install_security_headers(app: FastAPI) -> None:
    """给每个响应补安全头；setdefault 允许单个路由（如 /docs）覆盖自己的 CSP。"""

    @app.middleware("http")
    async def _security_headers(request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        return response


def _install_trace_middleware(app: FastAPI) -> None:
    @app.middleware("http")
    async def _trace(request: Request, call_next: Any) -> Response:
        trace_id = set_trace_id(request.headers.get(TRACE_HEADER, ""))
        started = time.perf_counter()
        # 异常不在这里吞：交给 install_handlers 注册的处理器，
        # 它们会用同一个 trace_id（ContextVar 按请求任务隔离）
        response: Response = await call_next(request)
        elapsed_ms = (time.perf_counter() - started) * 1000
        response.headers[TRACE_HEADER] = trace_id
        registry = getattr(request.app.state, "metrics", None)
        if registry is not None:
            registry.record_request(request.url.path, response.status_code, elapsed_ms)
        clear_trace_id()
        return response


def create_app() -> FastAPI:
    settings = load_settings()
    # FR-18：在图编译/首次模型调用前完成 LangSmith 环境变量接线；
    # 无 key 时自动降级 no-op，不影响服务启动
    init_langsmith_tracing()
    docs_on = docs_enabled()
    # 多 worker 必须在创建 app 时就确定限流后端：没有共享后端时直接拒绝启动，
    # 避免「每个 worker 各限一份」把真实上限放大到 rpm × workers。
    limiter = build_rate_limiter(
        rpm=settings.rate_limit.rpm, workers=settings.server.workers)
    app = FastAPI(
        title="企业级多智能体客服 · 对话服务",
        version="1.0.0",
        summary="把 Streamlit 的对话入口收敛成正式的 HTTP 服务",
        description=(
            "对话编排仍由 agent.agent.ask_async 与 LangGraph Supervisor 图承担，"
            "本服务只负责鉴权、会话、限流、落库、指标与错误码统一。\n\n"
            "鉴权：`Authorization: Bearer <32 位十六进制 user_sessions 会话短码>`；"
            "登录本身由 Streamlit 前端完成，本服务不签发登录令牌。\n\n"
            "完整接口说明、错误码与可执行示例见仓库 `docs/API.md`。"
        ),
        openapi_tags=[
            {"name": "conversation", "description": "对话与二次确认：唯一的编排入口。"},
            {"name": "session", "description": "业务会话登记、查询与关闭（24h 滑动续期）。"},
            {"name": "health", "description": "存活、就绪与依赖汇总；live 不探依赖。"},
            {"name": "metrics", "description": "进程内运行时指标，仅坐席侧角色可读。"},
        ],
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url="/openapi.json" if docs_on else None,
    )
    logger.info("[api] 文档面 %s（%s=0 关闭时 /docs 与 /openapi.json 返回 404）",
                "enabled" if docs_on else "disabled", DOCS_ENV_VAR)

    # 轻量状态在创建时就位：测试不进入 lifespan 也能直接打接口
    app.state.settings = settings
    app.state.metrics = MetricsRegistry(window=settings.metrics.window)
    app.state.limiter = limiter
    app.state.orchestrator = None
    app.state.startup_error = ""
    app.state.vector_store = None
    app.state.health_cache = {"at": 0.0, "payload": {}}
    app.state.health_lock = threading.RLock()

    install_handlers(app)
    _install_security_headers(app)
    _install_trace_middleware(app)

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    if docs_on:
        @app.get("/docs", include_in_schema=False)
        def swagger_docs() -> Response:
            """使用仓库内固定版本资源，内网/断网环境不依赖外网 CDN。"""
            response = get_swagger_ui_html(
                openapi_url=app.openapi_url or "/openapi.json",
                title="企业级多智能体客服 · API 文档",
                swagger_js_url="/static/swagger-ui/swagger-ui-bundle.js",
                swagger_css_url="/static/swagger-ui/swagger-ui.css",
                swagger_favicon_url="/static/swagger-ui/favicon-32x32.png",
                swagger_ui_parameters={
                    "persistAuthorization": True,
                    "defaultModelExpandDepth": 2,
                    "docExpansion": "list",
                },
            )
            # 中间件用 setdefault，不会覆盖这里的文档页 CSP
            response.headers.setdefault("Content-Security-Policy", _DOCS_CSP)
            return response
    else:
        @app.get("/docs", include_in_schema=False)
        def swagger_docs_disabled() -> Response:
            """默认 fail-closed：未显式开启时文档面等同于不存在。"""
            raise HTTPException(status_code=404)

    app.include_router(conversation.router)
    app.include_router(session.router)
    app.include_router(health.router)
    app.include_router(metrics_router.router)
    return app


app = create_app()
