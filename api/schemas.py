"""请求 / 响应契约。

三条约定
1. 请求模型一律 extra="forbid"：客户端塞进来的内部参数（recursion_limit 等）
   直接 422，而不是被静默忽略后造成「以为生效了」。
2. 响应**不返回** ask() 里的 results 与 route_history：前者是工具原始返回，
   后者含模型规划原文，都属于内部字段。
3. session_id 的格式与 app.py 的 _valid_session_id 一致（字母数字 + -_），
   长度放宽到 8..64，兼容前端本地生成的 33 字符会话号。
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

SESSION_ID_PATTERN = r"^[A-Za-z0-9_-]{8,64}$"
CONFIRM_TOKEN_PATTERN = r"^[0-9a-f]{32}$"
MAX_HISTORY_TURNS = 40
MAX_QUESTION_CHARS = 2000
MAX_CONTENT_CHARS = 4000


def _blank_to_none(value: Any) -> Any:
    """空串一律当没传：前端表单常把未填项序列化成 ""，不该因此 422。"""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


class HistoryTurn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=MAX_CONTENT_CHARS)


class ConversationRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [{
                "question": "帮我查一下订单 744510075789487942 到哪了",
                "session_id": "S6B1F0C2D9A84E7F3B5C1D0A9E8F7B6C",
                "client_msg_id": "web-0001",
                "persist": True,
            }]
        },
    )

    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS,
                          description="本轮用户提问")
    session_id: str = Field(pattern=SESSION_ID_PATTERN, description="业务会话号")
    history: list[HistoryTurn] | None = Field(
        default=None, max_length=MAX_HISTORY_TURNS,
        description="显式指定的历史，不传则由服务端从数据库回捞",
    )
    user_id: str | None = Field(default=None, max_length=64,
                                description="仅用于与登录态一致性校验，不参与身份判定")
    confirm_token: str | None = Field(default=None, pattern=CONFIRM_TOKEN_PATTERN,
                                      description="待确认动作的一次性令牌")
    memory: str | None = Field(default=None, max_length=MAX_CONTENT_CHARS)
    client_msg_id: str | None = Field(default=None, max_length=64,
                                      description="客户端幂等号，用于消息去重")
    persist: bool = Field(default=True, description="False 时不落库（联调 / 压测）")

    @field_validator("question")
    @classmethod
    def _strip_question(cls, value: str) -> str:
        text = str(value or "").strip()
        if not text:
            raise ValueError("question 不能为空")
        return text

    @field_validator("user_id", "confirm_token", "memory", "client_msg_id", mode="before")
    @classmethod
    def _empty_as_none(cls, value: Any) -> Any:
        return _blank_to_none(value)


class ConfirmRequest(BaseModel):
    """确认入口：等价于 app.py 里 _enqueue("确认", confirm_token=...) 的行为。"""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [{
                "session_id": "S6B1F0C2D9A84E7F3B5C1D0A9E8F7B6C",
                "confirm_token": "0123456789abcdef0123456789abcdef",
                "client_msg_id": "confirm-0001",
            }]
        },
    )

    session_id: str = Field(pattern=SESSION_ID_PATTERN)
    confirm_token: str = Field(pattern=CONFIRM_TOKEN_PATTERN,
                               description="上一轮 pending_confirm.token，32 位十六进制")
    question: str = Field(default="确认", min_length=1, max_length=MAX_QUESTION_CHARS)
    client_msg_id: str | None = Field(default=None, max_length=64)

    @field_validator("question")
    @classmethod
    def _strip_question(cls, value: str) -> str:
        return str(value or "").strip() or "确认"

    @field_validator("client_msg_id", mode="before")
    @classmethod
    def _empty_as_none(cls, value: Any) -> Any:
        return _blank_to_none(value)

    def to_conversation(self) -> ConversationRequest:
        return ConversationRequest(
            question=self.question,
            session_id=self.session_id,
            confirm_token=self.confirm_token,
            client_msg_id=self.client_msg_id,
        )


class ConversationResponse(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [{
                "code": "OK",
                "trace_id": "4d5e6f7a8b9c0d1e",
                "session_id": "S6B1F0C2D9A84E7F3B5C1D0A9E8F7B6C",
                "answer": "您的订单 744510075789487942 已签收。",
                "intent": "ORDER_QUERY",
                "secondary_intents": [],
                "confidence": 0.99,
                "route_source": "rule",
                "completed": ["ORDER_QUERY"],
                "sources": "",
                "handoff": {},
                "pending_confirm": {},
                "tool_calls": [{"tool": "query_order", "ok": True, "code": "OK",
                                "latency_ms": 12.4}],
                "elapsed_ms": 850,
                "persisted": True,
                "user_client_msg_id": "web-0001",
                "answer_client_msg_id": "9f8e7d6c5b4a39281706f5e4d3c2b1a0",
            }]
        },
    )

    code: str = Field(default="OK", description="业务结果码；成功为 OK")
    trace_id: str = Field(default="", description="请求追踪号，与 x-trace-id 响应头一致")
    session_id: str = Field(description="业务会话号")
    answer: str = Field(default="", description="本轮面向用户的回答文本")
    intent: str = Field(default="", description="主意图标签，如 ORDER_QUERY / REFUND / ESCALATE")
    secondary_intents: list[Any] = Field(
        default_factory=list, description="次要意图标签列表")
    confidence: float = Field(default=0.0, description="路由置信度（0-1）")
    route_source: str = Field(default="", description="路由来源，如 rule / model / clarify / handoff_gate")
    completed: list[Any] = Field(default_factory=list, description="本轮完成的子任务")
    sources: Any = Field(default="", description="RAG 引用来源列表或文本")
    handoff: dict[str, Any] = Field(
        default_factory=dict,
        description="转人工结果；为空表示未转人工。成功时含 handoff_id/status/queue",
    )
    pending_confirm: dict[str, Any] = Field(
        default_factory=dict,
        description="待确认动作；含 action/token/args，token 由下一轮 confirm_token 带回",
    )
    tool_calls: list[Any] = Field(default_factory=list, description="本轮工具调用记录")
    elapsed_ms: int = Field(default=0, description="服务端编排耗时（毫秒）")
    persisted: bool = Field(default=False, description="本轮消息是否已落库")
    user_client_msg_id: str = Field(default="", description="用户消息幂等号")
    answer_client_msg_id: str = Field(default="", description="AI 回答幂等号")


class ErrorResponse(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [{
                "code": "UNAUTHENTICATED",
                "message": "缺少 Authorization: Bearer 会话令牌",
                "detail": None,
                "trace_id": "4d5e6f7a8b9c0d1e",
            }]
        },
    )

    code: str
    message: str
    detail: Any = None
    trace_id: str = ""


class SessionCreateRequest(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [{
                "greeting": True,
                "ttl_hours": 24,
            }]
        },
    )

    ttl_hours: int | None = Field(
        default=None, ge=1, le=168, examples=[24],
        description="业务会话有效期（小时，1-168）；不传则取 config/api.yml 的 session.ttl_hours（默认 24）",
    )
    greeting: bool = Field(default=True, description="是否用规则层生成开场白并落库")
    session_id: str | None = Field(default=None, pattern=SESSION_ID_PATTERN,
                                    description="不传则服务端生成，传了则沿用（兼容前端本地生成）")

    @field_validator("session_id", mode="before")
    @classmethod
    def _empty_as_none(cls, value: Any) -> Any:
        return _blank_to_none(value)


class SessionResponse(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [{
                "session_id": "S6B1F0C2D9A84E7F3B5C1D0A9E8F7B6C",
                "user_id": "1001",
                "status": "active",
                "created_at": "2026-11-24 09:00:00",
                "last_active_at": "2026-11-24 09:05:00",
                "expires_at": "2026-11-25 09:05:00",
                "closed_at": "",
                "expired": False,
                "message_count": 2,
            }]
        },
    )

    session_id: str = Field(description="业务会话号（S + 32 位十六进制）")
    user_id: str = Field(default="", description="归属业务用户 ID")
    status: str = Field(default="active", description="active / closed / expired")
    created_at: str = Field(default="", description="创建时间")
    last_active_at: str = Field(default="", description="最近活跃时间（24h 滑动续期）")
    expires_at: str = Field(default="", description="过期时间")
    closed_at: str = Field(default="", description="关闭时间；未关闭为空")
    expired: bool = Field(default=False, description="是否已过期")
    message_count: int = Field(default=0, description="该会话的消息数")


class SessionCreatedResponse(SessionResponse):
    """创建会话：greeting 由规则层生成（“你好”命中 chitchat_greeting，不调模型），
    失败时为 None——开场白不重要，不能因为它连会话都建不了。"""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [{
                "session_id": "S6B1F0C2D9A84E7F3B5C1D0A9E8F7B6C",
                "user_id": "1001",
                "status": "active",
                "created_at": "2026-11-24 09:00:00",
                "last_active_at": "2026-11-24 09:00:00",
                "expires_at": "2026-11-25 09:00:00",
                "closed_at": "",
                "expired": False,
                "message_count": 0,
                "greeting": {
                    "code": "OK",
                    "session_id": "S6B1F0C2D9A84E7F3B5C1D0A9E8F7B6C",
                    "answer": "您好，有什么可以帮您？",
                    "intent": "CHITCHAT",
                    "persisted": True,
                },
            }]
        },
    )

    greeting: "ConversationResponse | None" = None


class SessionCloseResponse(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [{
                "session_id": "S6B1F0C2D9A84E7F3B5C1D0A9E8F7B6C",
                "status": "closed",
                "closed": True,
            }]
        },
    )

    session_id: str
    status: str = "closed"
    closed: bool = True