"""所有可替换依赖的唯一定义处：路由只依赖这里的函数，不直接摸 app.state。

为什么用 Depends 而不是模块级单例
1. 测试里可以用 app.dependency_overrides 精准替换某一条依赖，不必真的连库；
2. 每条依赖只在「需要它的接口」上被解析，健康检查不会被鉴权拖累；
3. 状态挂在 app.state 上，创建多个 app 实例互不干扰。
"""

from __future__ import annotations

import asyncio

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from api.errors import ApiError, ErrorCode
from api.limiter import RateLimiter
from api.metrics import MetricsRegistry
from api.orchestrator import AgentOrchestrator
from api.service import ConversationService
from api.settings import ApiSettings, load_settings
from api.trace import get_trace_id
from utils.auth import AGENT_ROLES, ROLES, Principal, account_profile
from utils.conversation_store import ConversationSessionStore
from utils.logger_handler import get_logger
from utils.redact import scrub_text
from utils.session_store import SessionStore

logger = get_logger("api")

_bearer = HTTPBearer(
    auto_error=False,
    scheme_name="SessionToken",
    description="user_sessions 的 32 位十六进制会话短码（与 Streamlit 登录态同一个 token）",
    bearerFormat="32 hex chars",
)

_UNAUTHENTICATED = "会话令牌无效或已过期"


def get_settings(request: Request) -> ApiSettings:
    settings = getattr(request.app.state, "settings", None)
    if settings is None:
        settings = load_settings()          # 未经过 lifespan 时（测试）也能拿到配置
        request.app.state.settings = settings
    return settings


def get_message_store(request: Request) -> SessionStore:
    store = getattr(request.app.state, "message_store", None)
    if store is None:
        store = SessionStore()
        request.app.state.message_store = store
    return store


def get_conversation_store(request: Request) -> ConversationSessionStore:
    store = getattr(request.app.state, "conversation_store", None)
    if store is None:
        store = ConversationSessionStore()
        request.app.state.conversation_store = store
    return store


def get_metrics(request: Request) -> MetricsRegistry:
    registry = getattr(request.app.state, "metrics", None)
    if registry is None:
        registry = MetricsRegistry()
        request.app.state.metrics = registry
    return registry


def get_rate_limiter(request: Request) -> RateLimiter:
    limiter = getattr(request.app.state, "limiter", None)
    if limiter is None:
        limiter = RateLimiter(rpm=get_settings(request).rate_limit.rpm)
        request.app.state.limiter = limiter
    return limiter


def get_orchestrator(request: Request) -> AgentOrchestrator | None:
    """编排层可能为 None（缺 API Key / 图编译失败时降级启动）。

    不在这里抛 503：/api/session 创建会话时开场白失败必须能吞掉，
    真正的硬性拦截放在 ConversationService.respond 里。
    """
    return getattr(request.app.state, "orchestrator", None)


async def get_principal(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    store: SessionStore = Depends(get_message_store),
) -> Principal:
    """Bearer 短码 → Principal。令牌本身不写日志。"""
    token = str(getattr(credentials, "credentials", "") or "").strip()
    if not token:
        raise ApiError(ErrorCode.UNAUTHENTICATED,
                       "缺少 Authorization: Bearer 会话令牌",
                       headers={"WWW-Authenticate": "Bearer"})
    try:
        row = await asyncio.to_thread(store.resolve_session, token)
    except Exception as exc:  # noqa: BLE001 - 存储故障不能当成「令牌无效」，否则用户会去重新登录
        logger.error("[api] 会话校验不可用 trace=%s type=%s detail=%s",
                     get_trace_id(), type(exc).__name__, scrub_text(exc))
        raise ApiError(ErrorCode.DEPENDENCY_UNAVAILABLE,
                       "会话服务暂不可用，请稍后重试",
                       detail={"dependency": "mysql"}) from exc
    if not row:
        raise ApiError(ErrorCode.UNAUTHENTICATED, _UNAUTHENTICATED,
                       headers={"WWW-Authenticate": "Bearer"})

    role = str(row.get("role") or "").strip()
    if role not in ROLES:
        raise ApiError(ErrorCode.UNAUTHENTICATED, _UNAUTHENTICATED,
                       headers={"WWW-Authenticate": "Bearer"})

    account = str(row.get("account") or "").strip()
    owner = str(row.get("user_id") or "").strip()

    # 坐席侧：user_sessions 只是登录凭据，权限以 agents 表当前值为准。
    # 后台停用/降级账号后，旧令牌在下一次请求就失效或降级，不必等 12h 过期。
    # 客户路径保持不变（不额外查库，也不受 agents 表缺失影响）。
    if role in AGENT_ROLES:
        profile = await asyncio.to_thread(account_profile, account)
        if profile is not None:
            status = str(profile.get("status") or "active").strip().lower()
            if status != "active":
                raise ApiError(ErrorCode.UNAUTHENTICATED, _UNAUTHENTICATED,
                               headers={"WWW-Authenticate": "Bearer"})
            fresh_role = str(profile.get("role") or "").strip()
            if fresh_role in AGENT_ROLES:
                role = fresh_role
            elif fresh_role:
                # 档案里的角色不再属于坐席侧：宁可拒绝，也不沿用旧令牌权限
                raise ApiError(ErrorCode.UNAUTHENTICATED, _UNAUTHENTICATED,
                               headers={"WWW-Authenticate": "Bearer"})
    # 口径与 service_app.py 一致：user_sessions.user_id 对坐席存的是工号
    return Principal(
        account=account,
        role=role,
        display_name=account or owner,
        user_id=owner if role == "customer" else "",
        agent_id="" if role == "customer" else owner,
    )


def require_customer(principal: Principal = Depends(get_principal)) -> Principal:
    """对话与会话管理只对业务用户开放：staff 走图内的 caller_scope 会 fail-closed。"""
    if principal.role != "customer":
        raise ApiError(ErrorCode.FORBIDDEN, "该接口仅对业务用户开放")
    if not principal.user_id:
        raise ApiError(ErrorCode.FORBIDDEN, "登录态缺少业务用户标识")
    return principal


def require_staff(principal: Principal = Depends(get_principal)) -> Principal:
    """指标接口只对坐席侧开放。"""
    if principal.role not in AGENT_ROLES:
        raise ApiError(ErrorCode.FORBIDDEN, "该接口仅对坐席侧开放")
    return principal


def get_conversation_service(
    settings: ApiSettings = Depends(get_settings),
    messages: SessionStore = Depends(get_message_store),
    sessions: ConversationSessionStore = Depends(get_conversation_store),
    orchestrator: AgentOrchestrator | None = Depends(get_orchestrator),
    metrics: MetricsRegistry = Depends(get_metrics),
) -> ConversationService:
    return ConversationService(settings, messages, sessions, orchestrator, metrics)