"""业务会话登记：conversation_sessions 表的最小数据访问边界。

与 utils/session_store.py 的分工
    session_store      → user_sessions（登录身份）+ session_messages（消息体）
    conversation_store → conversation_sessions（业务会话生命周期：归属 / TTL / 关闭）

两者不合并：登录态是 12h 的鉴权凭证，业务会话是 24h 可续期的对话容器，
生命周期与失效策略都不同，混在一张表里会让「注销登录」误伤历史会话。

归属判定不在这里做：库层只存事实，越权一律由调用方（api/service.py）转成
SESSION_NOT_FOUND，避免通过错误码泄露会话是否存在。
"""

from __future__ import annotations

import secrets
from typing import Any


STATUS_ACTIVE = "active"
STATUS_CLOSED = "closed"
STATUS_EXPIRED = "expired"
SESSION_STATUSES = (STATUS_ACTIVE, STATUS_CLOSED, STATUS_EXPIRED)

DEFAULT_TTL_HOURS = 24
MAX_TTL_HOURS = 168          # 7 天


def new_session_id() -> str:
    """业务会话号：S + 128bit 随机十六进制（33 字符），与 app.py 现有口径一致。"""
    return "S" + secrets.token_hex(16).upper()


def _text(value: Any, field: str, max_length: int) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{field} 不能为空")
    if len(text) > max_length:
        raise ValueError(f"{field} 长度不能超过 {max_length}")
    return text


def _hours(ttl_hours: Any) -> int:
    return max(1, min(int(ttl_hours or DEFAULT_TTL_HOURS), MAX_TTL_HOURS))


class ConversationSessionStore:
    """conversation_sessions 的读写边界，构造时可注入 connector 便于测试。"""

    def __init__(self, connector: Any = None) -> None:
        if connector is None:
            from mysql.mysql_connector import connector as mysql_connector

            connector = mysql_connector
        self.connector = connector

    # ------------------------------------------------------------ 登记与续期
    def ensure(self, session_id: str, user_id: str, ttl_hours: int) -> dict[str, Any]:
        """不存在则登记（归属首个调用者）；已存在则原样返回，不做越权更新。

        并发下两个请求同时登记同一会话号也不能报错，所以用
        INSERT ... ON DUPLICATE KEY UPDATE session_id = session_id 落一条空更新，
        再回查一次拿最终事实，而不是「先查后插」。
        """
        session_id = _text(session_id, "session_id", 64)
        user_id = _text(user_id, "user_id", 64)
        hours = _hours(ttl_hours)
        self.connector.execute(
            """
            INSERT INTO conversation_sessions
                (session_id, user_id, status, created_at, last_active_at, expires_at, closed_at)
            VALUES
                (:session_id, :user_id, :status, NOW(), NOW(),
                 DATE_ADD(NOW(), INTERVAL :hours HOUR), NULL)
            ON DUPLICATE KEY UPDATE session_id = session_id
            """,
            {"session_id": session_id, "user_id": user_id,
             "status": STATUS_ACTIVE, "hours": hours},
        )
        return self.get(session_id) or {}

    def touch(self, session_id: str, ttl_hours: int) -> int:
        """滑动续期：本轮对话即重新计时，返回影响行数。"""
        session_id = _text(session_id, "session_id", 64)
        hours = _hours(ttl_hours)
        return self.connector.execute(
            """
            UPDATE conversation_sessions
            SET last_active_at = NOW(), expires_at = DATE_ADD(NOW(), INTERVAL :hours HOUR)
            WHERE session_id = :session_id AND status = :status
            """,
            {"session_id": session_id, "hours": hours, "status": STATUS_ACTIVE},
        )

    def close(self, session_id: str, user_id: str) -> int:
        """关闭会话：保留消息行用于审计，只置状态；已关闭返回 0（幂等）。"""
        session_id = _text(session_id, "session_id", 64)
        user_id = _text(user_id, "user_id", 64)
        return self.connector.execute(
            """
            UPDATE conversation_sessions
            SET status = :closed, closed_at = NOW()
            WHERE session_id = :session_id AND user_id = :user_id AND status = :active
            """,
            {"session_id": session_id, "user_id": user_id,
             "closed": STATUS_CLOSED, "active": STATUS_ACTIVE},
        )

    def expire(self, session_id: str) -> int:
        """把已过期会话标成 expired（读路径顺带清理，避免状态一直是 active）。"""
        session_id = _text(session_id, "session_id", 64)
        return self.connector.execute(
            """
            UPDATE conversation_sessions
            SET status = :expired
            WHERE session_id = :session_id AND status = :active AND expires_at <= NOW()
            """,
            {"session_id": session_id, "expired": STATUS_EXPIRED, "active": STATUS_ACTIVE},
        )

    # ------------------------------------------------------------ 查询
    def get(self, session_id: str) -> dict[str, Any] | None:
        session_id = _text(session_id, "session_id", 64)
        return self.connector.query_one(
            """
            SELECT session_id, user_id, status,
                   created_at, last_active_at, expires_at, closed_at,
                   (expires_at <= NOW()) AS is_expired
            FROM conversation_sessions
            WHERE session_id = :session_id
            LIMIT 1
            """,
            {"session_id": session_id},
        )

    def message_count(self, session_id: str, user_id: str) -> int:
        """会话消息条数；user_id 必填，与 message 表读取口径保持一致。"""
        session_id = _text(session_id, "session_id", 64)
        user_id = _text(user_id, "user_id", 64)
        row = self.connector.query_one(
            """
            SELECT COUNT(*) AS total
            FROM session_messages
            WHERE session_id = :session_id AND user_id = :user_id
            """,
            {"session_id": session_id, "user_id": user_id},
        )
        return int((row or {}).get("total") or 0)

    def list_history(self, session_id: str, user_id: str, limit: int = 20) -> list[dict[str, Any]]:
        """最近 N 条消息，按 id 升序返回，可直接作为 history 传给编排层。

        单独开一个 DESC + LIMIT 的查询，而不是复用 SessionStore.list_messages：
        后者是 ASC 分页，传 limit=20 拿到的是最早的 20 条，多轮会话会取反。
        """
        session_id = _text(session_id, "session_id", 64)
        user_id = _text(user_id, "user_id", 64)
        rows = self.connector.query_all(
            """
            SELECT id, session_id, user_id, sender_type, sender_id, content,
                   client_msg_id, created_at
            FROM session_messages
            WHERE session_id = :session_id AND user_id = :user_id
            ORDER BY id DESC
            LIMIT :_limit
            """,
            {"session_id": session_id, "user_id": user_id,
             "_limit": max(1, min(int(limit or 20), 500))},
        )
        return list(reversed(rows))

    def list_by_user(self, user_id: str, limit: int = 20) -> list[dict[str, Any]]:
        user_id = _text(user_id, "user_id", 64)
        return self.connector.query_all(
            """
            SELECT session_id, user_id, status,
                   created_at, last_active_at, expires_at, closed_at,
                   (expires_at <= NOW()) AS is_expired
            FROM conversation_sessions
            WHERE user_id = :user_id
            ORDER BY last_active_at DESC
            LIMIT :_limit
            """,
            {"user_id": user_id, "_limit": max(1, min(int(limit or 20), 100))},
        )