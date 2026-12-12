"""ConversationService：把「会话校验 + 历史 + 落库 + 编排 + 计时」串成一次请求。

顺序很关键
    历史必须是「本轮之前」的快照：先读历史，再写用户消息，最后调编排层。
    反过来会把本轮的提问当成历史重复喂给模型。

容错口径（与 app.py 的 _save_db_message 一致）
    落库失败只置 persisted=False 并告警，不阻断对话——用户不该因为审计表
    写不进去就看不到答案。反过来，编排失败必须显式报错，不能静默返回空答案。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

from api import ASSISTANT_NAME
from api.errors import ApiError, ErrorCode
from api.metrics import MetricsRegistry
from api.orchestrator import AgentOrchestrator
from api.schemas import (
    ConversationRequest,
    ConversationResponse,
    SessionCloseResponse,
    SessionCreateRequest,
    SessionCreatedResponse,
    SessionResponse,
)
from api.settings import ApiSettings
from api.trace import get_trace_id
from utils.auth import Principal
from utils.conversation_store import (
    STATUS_ACTIVE,
    STATUS_CLOSED,
    STATUS_EXPIRED,
    ConversationSessionStore,
    new_session_id,
)
from utils.logger_handler import get_logger
from utils.redact import scrub_text
from utils.session_store import SessionStore

logger = get_logger("api")

# 人工接管中：AI 与确认提交都必须暂停，等坐席处理完（A9）
HUMAN_ACTIVE_STATUSES = frozenset({"queued", "taken"})


def _is_expired(session: dict[str, Any]) -> bool:
    if str(session.get("status") or "").lower() == STATUS_EXPIRED:
        return True
    flag = session.get("is_expired")
    if isinstance(flag, bool):
        return flag
    try:
        return bool(int(flag or 0))
    except (TypeError, ValueError):
        return False


def _session_fields(session: dict[str, Any]) -> dict[str, Any]:
    return {
        "session_id": str(session.get("session_id") or ""),
        "user_id": str(session.get("user_id") or ""),
        "status": str(session.get("status") or STATUS_ACTIVE),
        "created_at": str(session.get("created_at") or ""),
        "last_active_at": str(session.get("last_active_at") or ""),
        "expires_at": str(session.get("expires_at") or ""),
        "closed_at": str(session.get("closed_at") or ""),
        "expired": _is_expired(session),
    }


class ConversationService:
    def __init__(
        self,
        settings: ApiSettings,
        messages: SessionStore,
        sessions: ConversationSessionStore,
        orchestrator: AgentOrchestrator | None,
        metrics: MetricsRegistry,
    ) -> None:
        self.settings = settings
        self.messages = messages
        self.sessions = sessions
        self.orchestrator = orchestrator
        self.metrics = metrics

    # ------------------------------------------------------------ 对话
    async def respond(
        self, principal: Principal, payload: ConversationRequest
    ) -> ConversationResponse:
        started = time.perf_counter()
        if payload.user_id and payload.user_id != principal.user_id:
            raise ApiError(ErrorCode.FORBIDDEN, "请求体 user_id 与登录态不一致")

        await self._require_session(principal, payload.session_id)

        # A9：排队/接管期间直接调用 API 也必须停在服务端，不能靠客户端 human_mode。
        handoff = await self._soft_store(
            None, self.messages.latest_handoff, payload.session_id)
        if str((handoff or {}).get("status") or "").lower() in HUMAN_ACTIVE_STATUSES:
            return self._handoff_paused_response(payload.session_id, handoff or {}, started)

        user_client_id = payload.client_msg_id or uuid.uuid4().hex
        if payload.persist and payload.client_msg_id:
            # A10：同一 client_msg_id 重试时新内容不能被静默丢弃
            conflict = await asyncio.to_thread(
                self._client_msg_conflict,
                payload.session_id, principal.user_id,
                payload.client_msg_id, payload.question,
            )
            if conflict:
                raise ApiError(
                    ErrorCode.PARAM_INVALID,
                    "client_msg_id 已被使用且内容不一致，请换一个新的消息 ID",
                    detail={"field": "client_msg_id", "reason": "content_conflict"},
                )

        history = (
            [{"role": turn.role, "content": turn.content} for turn in payload.history]
            if payload.history is not None
            else await self._soft_store(
                [], self.sessions.list_history, payload.session_id, principal.user_id,
                self.settings.session.history_limit,
            )
        )

        persisted = False
        if payload.persist:
            persisted = await self._save(
                payload.session_id, principal.user_id,
                "user", principal.user_id, payload.question, user_client_id,
            )

        if self.orchestrator is None:
            raise ApiError(
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "编排服务暂不可用，请稍后重试",
                detail={"dependency": "agent_orchestrator"},
            )

        try:
            result = await self.orchestrator.ask(
                user_query=payload.question,
                user_id=principal.user_id,
                session_id=payload.session_id,
                history=history,
                memory=payload.memory,
                confirm_token=payload.confirm_token or "",
            )
        except (asyncio.TimeoutError, TimeoutError) as exc:
            self.metrics.record_error(ErrorCode.ORCHESTRATION_TIMEOUT.value)
            logger.error("[api] 编排超时 trace=%s session=%s timeout=%.0fs",
                         get_trace_id(), payload.session_id,
                         self.settings.orchestration.timeout_s)
            raise ApiError(ErrorCode.ORCHESTRATION_TIMEOUT,
                           "处理超时，请稍后重试或转人工") from exc
        except ApiError:
            raise
        except Exception as exc:  # noqa: BLE001 - 任何编排异常都收敛成 500 固定话术
            self.metrics.record_error(ErrorCode.ORCHESTRATION_ERROR.value)
            logger.error("[api] 编排失败 trace=%s type=%s detail=%s",
                         get_trace_id(), type(exc).__name__, scrub_text(exc))
            raise ApiError(ErrorCode.ORCHESTRATION_ERROR,
                           "服务处理异常，请稍后重试",
                           detail={"error_class": type(exc).__name__}) from exc

        answer = str(result.get("answer") or "")
        answer_client_id = uuid.uuid4().hex
        if payload.persist and answer:
            answer_persisted = await self._save(
                payload.session_id, principal.user_id,
                "agent", ASSISTANT_NAME, answer, answer_client_id,
            )
            persisted = persisted and answer_persisted

        await self._soft_store(
            0, self.sessions.touch, payload.session_id, self.settings.session.ttl_hours)

        elapsed_ms = int((time.perf_counter() - started) * 1000)
        self.metrics.record_conversation(
            str(result.get("intent") or ""),
            bool(result.get("handoff")),
            bool(result.get("pending_confirm")),
            elapsed_ms,
        )
        return ConversationResponse(
            code=ErrorCode.OK.value,
            trace_id=get_trace_id(),
            session_id=payload.session_id,
            answer=answer,
            intent=str(result.get("intent") or ""),
            secondary_intents=list(result.get("secondary_intents") or []),
            confidence=float(result.get("confidence") or 0.0),
            route_source=str(result.get("route_source") or ""),
            completed=list(result.get("completed") or []),
            sources=result.get("sources") or "",
            handoff=dict(result.get("handoff") or {}),
            pending_confirm=dict(result.get("pending_confirm") or {}),
            tool_calls=list(result.get("tool_calls") or []),
            elapsed_ms=elapsed_ms,
            persisted=persisted,
            user_client_msg_id=user_client_id,
            answer_client_msg_id=answer_client_id if answer else "",
        )

    # ------------------------------------------------------------ 会话管理
    async def create_session(
        self, principal: Principal, payload: SessionCreateRequest
    ) -> SessionCreatedResponse:
        session_id = payload.session_id or new_session_id()
        ttl_hours = min(
            payload.ttl_hours or self.settings.session.ttl_hours,
            self.settings.session.max_ttl_hours,
        )
        session = await self._soft_store(
            {}, self.sessions.ensure, session_id, principal.user_id, ttl_hours)
        if not session:
            raise ApiError(ErrorCode.DEPENDENCY_UNAVAILABLE, "会话存储暂不可用，请稍后重试",
                           detail={"dependency": "mysql"})
        if str(session.get("user_id") or "") != principal.user_id:
            raise ApiError(ErrorCode.SESSION_NOT_FOUND, "会话不存在")

        greeting = await self._greeting(principal, session_id) if payload.greeting else None
        return SessionCreatedResponse(**_session_fields(session), greeting=greeting)

    async def get_session(self, principal: Principal, session_id: str) -> SessionResponse:
        # 查询不登记：否则 GET 一个随手拼的 session_id 就会把它变成真实会话
        session = await self._require_session(
            principal, session_id, allow_closed=True, auto_create=False)
        count = await self._soft_store(
            0, self.sessions.message_count, session_id, principal.user_id)
        return SessionResponse(**_session_fields(session), message_count=count)

    async def close_session(
        self, principal: Principal, session_id: str
    ) -> SessionCloseResponse:
        await self._require_session(principal, session_id, auto_create=False)
        changed = await self._read_store(
            "mysql", self.sessions.close, session_id, principal.user_id)
        if not changed:
            raise ApiError(ErrorCode.SESSION_CLOSED, "会话已关闭，请创建新会话")
        return SessionCloseResponse(session_id=session_id, status=STATUS_CLOSED, closed=True)

    # ------------------------------------------------------------ 内部
    def _handoff_paused_response(
        self, session_id: str, handoff: dict[str, Any], started: float,
    ) -> ConversationResponse:
        """queued/taken 时的业务结果：200 + handoff，不跑 AI、不签发/提交确认。"""
        status = str(handoff.get("status") or "").lower()
        answer = (
            "人工坐席正在处理您的会话，请直接留言等待回复。"
            if status == "taken" else
            "已为您转接人工坐席，请耐心等待，坐席接入后会直接回复您。"
        )
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        self.metrics.record_conversation("ESCALATE", True, False, elapsed_ms)
        return ConversationResponse(
            code=ErrorCode.OK.value,
            trace_id=get_trace_id(),
            session_id=session_id,
            answer=answer,
            intent="ESCALATE",
            secondary_intents=[],
            confidence=0.0,
            route_source="handoff_gate",
            completed=[],
            sources="",
            handoff={
                "handoff_id": str(handoff.get("handoff_id") or ""),
                "status": status,
                "queue": str(handoff.get("queue") or ""),
            },
            pending_confirm={},
            tool_calls=[],
            elapsed_ms=elapsed_ms,
            persisted=False,
            user_client_msg_id="",
            answer_client_msg_id="",
        )

    def _client_msg_conflict(
        self, session_id: str, user_id: str, client_msg_id: str, content: str,
    ) -> bool:
        """同一 (session_id, client_msg_id) 已存在且内容不同 → 冲突。

        ``SessionStore.save_message`` 的 ``ON DUPLICATE KEY UPDATE id`` 只保幂等，
        不会更新 content；这里在写入前显式识别，避免调用方以为新内容已落库。
        """
        connector = getattr(self.messages, "connector", None)
        query_one = getattr(connector, "query_one", None)
        if not callable(query_one):
            return False
        try:
            row = query_one(
                """
                SELECT content
                FROM session_messages
                WHERE session_id = :session_id AND user_id = :user_id
                  AND client_msg_id = :client_msg_id
                LIMIT 1
                """,
                {"session_id": session_id, "user_id": user_id,
                 "client_msg_id": client_msg_id},
            )
        except Exception as exc:  # noqa: BLE001 - 查询失败退回“无冲突”，落库仍是软失败
            logger.warning("[api] 重复 client_msg_id 检查失败 type=%s detail=%s",
                           type(exc).__name__, scrub_text(exc))
            return False
        if not row:
            return False
        return str(row.get("content") or "") != str(content)

    async def _require_session(
        self, principal: Principal, session_id: str, *,
        allow_closed: bool = False, auto_create: bool = True,
    ) -> dict[str, Any]:
        """校验归属 / 关闭 / 过期；任何越权都报 SESSION_NOT_FOUND，不泄露是否存在。"""
        session = await self._read_store("mysql", self.sessions.get, session_id)
        if session is None:
            if not (auto_create and self.settings.session.auto_create):
                raise ApiError(ErrorCode.SESSION_NOT_FOUND, "会话不存在，请创建新会话")
            session = await self._read_store(
                "mysql", self.sessions.ensure, session_id, principal.user_id,
                self.settings.session.ttl_hours,
            )
            if not session:
                raise ApiError(ErrorCode.DEPENDENCY_UNAVAILABLE, "会话存储暂不可用，请稍后重试",
                               detail={"dependency": "mysql"})
        if str(session.get("user_id") or "") != principal.user_id:
            raise ApiError(ErrorCode.SESSION_NOT_FOUND, "会话不存在")

        status = str(session.get("status") or "").lower()
        if status == STATUS_CLOSED and not allow_closed:
            raise ApiError(ErrorCode.SESSION_CLOSED, "会话已关闭，请创建新会话")
        if status != STATUS_CLOSED and _is_expired(session):
            raise ApiError(ErrorCode.SESSION_EXPIRED, "会话已过期，请创建新会话")
        return session

    async def _greeting(
        self, principal: Principal, session_id: str
    ) -> ConversationResponse | None:
        """开场白：走同一条编排链路（“你好”命中规则层，不产生模型调用）。"""
        if self.orchestrator is None:
            return None
        started = time.perf_counter()
        try:
            result = await self.orchestrator.ask(
                user_query="你好", user_id=principal.user_id, session_id=session_id)
        except Exception as exc:  # noqa: BLE001 - 开场白失败不能连累会话创建
            logger.warning("[api] 开场白生成失败 trace=%s type=%s detail=%s",
                           get_trace_id(), type(exc).__name__, scrub_text(exc))
            return None

        answer = str(result.get("answer") or "")
        client_id = uuid.uuid4().hex
        if answer:
            await self._save(session_id, principal.user_id,
                             "agent", ASSISTANT_NAME, answer, client_id)
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        return ConversationResponse(
            code=ErrorCode.OK.value,
            trace_id=get_trace_id(),
            session_id=session_id,
            answer=answer,
            intent=str(result.get("intent") or ""),
            secondary_intents=list(result.get("secondary_intents") or []),
            confidence=float(result.get("confidence") or 0.0),
            route_source=str(result.get("route_source") or ""),
            completed=list(result.get("completed") or []),
            sources=result.get("sources") or "",
            handoff=dict(result.get("handoff") or {}),
            pending_confirm=dict(result.get("pending_confirm") or {}),
            tool_calls=list(result.get("tool_calls") or []),
            elapsed_ms=elapsed_ms,
            persisted=bool(answer),
            user_client_msg_id="",
            answer_client_msg_id=client_id if answer else "",
        )

    async def _read_store(self, dependency: str, func: Any, *args: Any) -> Any:
        """会话关键读写失败 → 503：确认不了归属就不能继续。

        detail 只给依赖名，异常原文（可能含连接串）只进日志并先过 scrub_text。
        """
        try:
            return await asyncio.to_thread(func, *args)
        except Exception as exc:  # noqa: BLE001 - 存储故障全部收敛成 503
            logger.error("[api] 会话存储不可用 trace=%s dependency=%s type=%s detail=%s",
                         get_trace_id(), dependency, type(exc).__name__, scrub_text(exc))
            raise ApiError(ErrorCode.DEPENDENCY_UNAVAILABLE,
                           "会话存储暂不可用，请稍后重试",
                           detail={"dependency": dependency}) from exc

    async def _soft_store(self, default: Any, func: Any, *args: Any) -> Any:
        """旁路读写失败只告警：历史读取 / 续期 / 计数不该让用户看不到答案。"""
        try:
            return await asyncio.to_thread(func, *args)
        except Exception as exc:  # noqa: BLE001 - 旁路字段降级为默认值
            logger.warning("[api] 会话旁路读写失败 trace=%s func=%s type=%s detail=%s",
                           get_trace_id(), getattr(func, "__name__", "?"),
                           type(exc).__name__, scrub_text(exc))
            return default

    async def _save(
        self,
        session_id: str,
        user_id: str,
        sender_type: str,
        sender_id: str,
        content: str,
        client_msg_id: str,
    ) -> bool:
        """落库失败只告警，不阻断对话。"""
        try:
            await asyncio.to_thread(
                self.messages.save_message,
                session_id, user_id, sender_type, sender_id, content, client_msg_id,
            )
            return True
        except Exception as exc:  # noqa: BLE001 - 审计写失败不该让用户看不到答案
            logger.warning("[api] 消息落库失败 trace=%s session=%s type=%s detail=%s",
                           get_trace_id(), session_id, type(exc).__name__, scrub_text(exc))
            return False