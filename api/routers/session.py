"""会话管理：创建（可带开场白）、查询、关闭。

有效期与登录态分离
    登录态是 user_sessions 的 12h（config/auth.yml），业务会话是
    conversation_sessions 的 24h 且每轮滑动续期（config/api.yml）。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Path

from api.deps import get_conversation_service, get_rate_limiter, require_customer
from api.limiter import RateLimiter
from api.schemas import (
    SESSION_ID_PATTERN,
    ErrorResponse,
    SessionCloseResponse,
    SessionCreateRequest,
    SessionCreatedResponse,
    SessionResponse,
)
from api.service import ConversationService
from utils.auth import Principal

router = APIRouter(prefix="/api/session", tags=["session"])

ERROR_RESPONSES = {
    401: {"model": ErrorResponse, "description": "缺少或无效的 Bearer 会话令牌"},
    403: {"model": ErrorResponse, "description": "角色不是业务用户，或登录态缺少业务用户标识"},
    404: {"model": ErrorResponse, "description": "会话不存在或不属于当前用户"},
    409: {"model": ErrorResponse, "description": "会话已关闭"},
    410: {"model": ErrorResponse, "description": "会话已过期"},
    422: {"model": ErrorResponse, "description": "路径或请求体字段不合法，detail 为 loc/msg/type 列表"},
    429: {"model": ErrorResponse, "description": "超过单用户每分钟请求上限，带 Retry-After"},
    500: {"model": ErrorResponse, "description": "未捕获异常（固定话术，不泄露异常原文）"},
    503: {"model": ErrorResponse, "description": "会话存储暂不可用"},
}


@router.post(
    "",
    response_model=SessionCreatedResponse,
    responses=ERROR_RESPONSES,
    summary="创建业务会话（可选生成开场白）",
    description=(
        "greeting=true 时走同一条编排链路说「你好」：命中规则层 chitchat_greeting，"
        "不产生模型调用，也不需要 DASHSCOPE_API_KEY。"
        "session_id 不传由服务端生成（S + 32 位十六进制）；传了则沿用，"
        "若已被其他用户登记返回 404 SESSION_NOT_FOUND。"
    ),
    response_description="会话登记信息；greeting 失败时为 null，不影响会话创建。",
)
async def create_session(
    payload: SessionCreateRequest,
    principal: Principal = Depends(require_customer),
    service: ConversationService = Depends(get_conversation_service),
    limiter: RateLimiter = Depends(get_rate_limiter),
) -> SessionCreatedResponse:
    limiter.check(principal.user_id)
    return await service.create_session(principal, payload)


@router.get(
    "/{session_id}",
    response_model=SessionResponse,
    responses=ERROR_RESPONSES,
    summary="查询本人会话",
    description=(
        "只读：不登记、不续期。已关闭的会话仍返回 200，通过 status=closed 表达；"
        "不存在或不属于当前用户返回 404，已过期返回 410。"
    ),
)
async def get_session(
    session_id: str = Path(..., pattern=SESSION_ID_PATTERN, description="业务会话号"),
    principal: Principal = Depends(require_customer),
    service: ConversationService = Depends(get_conversation_service),
) -> SessionResponse:
    return await service.get_session(principal, session_id)


@router.delete(
    "/{session_id}",
    response_model=SessionCloseResponse,
    responses=ERROR_RESPONSES,
    summary="关闭会话（保留消息审计）",
    description=(
        "只把 conversation_sessions.status 置为 closed，session_messages 保留用于审计；"
        "重复关闭返回 409 SESSION_CLOSED。"
    ),
)
async def close_session(
    session_id: str = Path(..., pattern=SESSION_ID_PATTERN, description="业务会话号"),
    principal: Principal = Depends(require_customer),
    service: ConversationService = Depends(get_conversation_service),
) -> SessionCloseResponse:
    return await service.close_session(principal, session_id)