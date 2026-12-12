"""对话接口：/api/conversation 与 /api/conversation/confirm。

两个入口最终都走 ConversationService.respond()，确认入口只是替客户端把
「确认」话术与 confirm_token 拼好，避免前端各写一套。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from api.deps import get_conversation_service, get_rate_limiter, require_customer
from api.limiter import RateLimiter
from api.schemas import (
    ConfirmRequest,
    ConversationRequest,
    ConversationResponse,
    ErrorResponse,
)
from api.service import ConversationService
from utils.auth import Principal

router = APIRouter(prefix="/api", tags=["conversation"])

# 文档里把异常结构也写出来，调用方不必猜错误体长什么样。
# 描述只服务 OpenAPI，不参与运行时逻辑；与 docs/API.md 的错误码表保持一致。
ERROR_RESPONSES = {
    401: {"model": ErrorResponse, "description": "缺少或无效的 Bearer 会话令牌"},
    403: {"model": ErrorResponse,
          "description": "角色不是业务用户，或请求体 user_id 与登录态不一致"},
    404: {"model": ErrorResponse, "description": "会话不存在或不属于当前用户"},
    409: {"model": ErrorResponse, "description": "会话已关闭"},
    410: {"model": ErrorResponse, "description": "会话已过期"},
    422: {"model": ErrorResponse, "description": "请求体字段不合法，detail 为 loc/msg/type 列表"},
    429: {"model": ErrorResponse, "description": "超过单用户每分钟请求上限，带 Retry-After"},
    500: {"model": ErrorResponse, "description": "编排内部错误（固定话术，不泄露异常原文）"},
    503: {"model": ErrorResponse, "description": "编排层或会话存储暂不可用"},
    504: {"model": ErrorResponse, "description": "单轮编排超时"},
}


@router.post(
    "/conversation",
    response_model=ConversationResponse,
    responses=ERROR_RESPONSES,
    summary="一轮对话（唯一编排入口）",
    description=(
        "服务端承担：会话归属校验、历史快照、消息落库、调用 agent.agent.ask_async、"
        "计时与指标。转人工与待确认属于业务结果，仍是 200，"
        "通过 handoff / pending_confirm 字段表达。\n\n"
        "会话不存在且 session.auto_create=true 时自动登记并归属首个调用者；"
        "不属于当前用户的会话统一返回 404 SESSION_NOT_FOUND，不泄露是否存在。"
    ),
    response_description="本轮答复与业务结果；handoff / pending_confirm 为空表示未触发。",
)
async def converse(
    payload: ConversationRequest,
    principal: Principal = Depends(require_customer),
    service: ConversationService = Depends(get_conversation_service),
    limiter: RateLimiter = Depends(get_rate_limiter),
) -> ConversationResponse:
    limiter.check(principal.user_id)
    return await service.respond(principal, payload)


@router.post(
    "/conversation/confirm",
    response_model=ConversationResponse,
    responses=ERROR_RESPONSES,
    summary="确认待执行动作（退款 / 改期等）",
    description=(
        "等价于 Streamlit 页面里 _enqueue('确认', confirm_token=...) 的行为："
        "question 默认为“确认”，其余字段与 /api/conversation 相同。"
        "令牌由上一轮 pending_confirm.token 返回，180 秒内有效且只能消费一次。"
    ),
    response_description="确认动作的执行结果；仍以 200 + answer 表达业务成败。",
)
async def confirm(
    payload: ConfirmRequest,
    principal: Principal = Depends(require_customer),
    service: ConversationService = Depends(get_conversation_service),
    limiter: RateLimiter = Depends(get_rate_limiter),
) -> ConversationResponse:
    limiter.check(principal.user_id)
    return await service.respond(principal, payload.to_conversation())