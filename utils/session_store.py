"""会话消息持久化：用户端、AI 坐席与人工坐席共用同一份对话记录。"""

from __future__ import annotations

import json
import re
import secrets
import uuid
from typing import Any


MESSAGE_SENDERS = {"user", "agent", "human"}
SESSION_TOKEN_RE = re.compile(r"[0-9a-f]{32}")
BUSINESS_SESSION_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
UI_STATE_MAX_BYTES = 64 * 1024
_UI_STATE_DROP_KEYS = frozenset({
    "token", "session_token", "confirm_token", "password", "password_hash",
    "secret", "api_key", "authorization", "cookie",
})


def _text(value: Any, field: str, max_length: int) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{field} 不能为空")
    if len(text) > max_length:
        raise ValueError(f"{field} 长度不能超过 {max_length}")
    return text


def to_chat_message(row: dict[str, Any]) -> dict[str, Any]:
    """把数据库消息转换成用户端/坐席端通用的 chat_message 结构。"""
    sender_type = str(row.get("sender_type") or "agent").lower()
    created_at = str(row.get("created_at") or "")
    return {
        "role": "user" if sender_type == "user" else "assistant",
        "content": str(row.get("content") or ""),
        "time": created_at[11:16] if len(created_at) >= 16 else "",
        "meta": {
            "db_id": int(row.get("id") or 0),
            "client_msg_id": str(row.get("client_msg_id") or ""),
            "sender_type": sender_type,
            "sender_id": str(row.get("sender_id") or ""),
        },
    }


def merge_chat_messages(
    existing: list[dict[str, Any]],
    incoming: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """按数据库 ID / 客户端消息 ID 去重，避免轮询重复追加同一条消息。"""
    merged = list(existing)
    db_ids: set[int] = set()
    client_ids: set[str] = set()
    for item in merged:
        meta = item.get("meta") or {}
        db_id = int(meta.get("db_id") or 0)
        client_id = str(meta.get("client_msg_id") or "")
        if db_id:
            db_ids.add(db_id)
        if client_id:
            client_ids.add(client_id)

    for item in incoming:
        meta = item.get("meta") or {}
        db_id = int(meta.get("db_id") or 0)
        client_id = str(meta.get("client_msg_id") or "")
        if (db_id and db_id in db_ids) or (client_id and client_id in client_ids):
            continue
        merged.append(item)
        if db_id:
            db_ids.add(db_id)
        if client_id:
            client_ids.add(client_id)
    return merged


def apply_message_poll(
    existing: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    handoff: dict[str, Any] | None,
    *,
    cursor: int = 0,
    human_mode: bool = False,
) -> tuple[list[dict[str, Any]], int, bool]:
    """应用一次轮询：合并新消息、推进游标，并同步人工接管状态。"""
    incoming = [to_chat_message(row) for row in rows]
    merged = merge_chat_messages(existing, incoming)
    next_cursor = max([cursor, *[int(row.get("id") or 0) for row in rows]])
    status = str((handoff or {}).get("status") or "").lower()
    if status in {"queued", "taken"}:
        human_mode = True
    elif status == "closed":
        human_mode = False
    return merged, next_cursor, human_mode


class SessionStore:
    """session_messages 表的最小数据访问边界，便于替换为其他存储。"""

    def __init__(self, connector: Any = None) -> None:
        if connector is None:
            from mysql.mysql_connector import connector as mysql_connector

            connector = mysql_connector
        self.connector = connector

    # ------------------------------------------------------------ 登录会话
    def start_session(self, user_id: str, account: str, role: str,
                      ttl_hours: int = 12, business_session_id: str = "") -> str:
        """签发 128bit 随机会话短码并落库；URL 只允许携带这个短码。"""
        user_id = _text(user_id, "user_id", 64)
        account = _text(account, "account", 64)
        role = _text(role, "role", 16)
        session_id = str(business_session_id or "").strip()
        if session_id and not BUSINESS_SESSION_RE.fullmatch(session_id):
            raise ValueError("业务会话号格式不正确")
        token = secrets.token_hex(16)          # 32 hex 字符 = 128 bit
        hours = max(1, min(int(ttl_hours or 12), 168))
        self.connector.execute(
            """
            INSERT INTO user_sessions
                (session_token, user_id, account, role, business_session_id,
                 created_at, last_seen_at, expires_at)
            VALUES (:token, :user_id, :account, :role, :business_session_id,
                    NOW(), NOW(), DATE_ADD(NOW(), INTERVAL :hours HOUR))
            """,
            {"token": token, "user_id": user_id, "account": account,
             "role": role, "hours": hours,
             "business_session_id": session_id or None},
        )
        return token

    def resolve_session(self, token: str) -> dict[str, Any] | None:
        """服务端校验短码：存在且未过期才返回身份，URL 参数本身不构成身份。"""
        token = str(token or "").strip()
        if not SESSION_TOKEN_RE.fullmatch(token):
            return None
        row = self.connector.query_one(
            """
            SELECT session_token, user_id, account, role, business_session_id,
                   ui_state_json, expires_at
            FROM user_sessions
            WHERE session_token = :token AND expires_at > NOW()
            LIMIT 1
            """,
            {"token": token},
        )
        if row:
            self.connector.execute(
                "UPDATE user_sessions SET last_seen_at = NOW() WHERE session_token = :token",
                {"token": token},
            )
        return row

    def revoke_session(self, token: str) -> int:
        token = str(token or "").strip()
        if not SESSION_TOKEN_RE.fullmatch(token):
            return 0
        return self.connector.execute(
            "DELETE FROM user_sessions WHERE session_token = :token", {"token": token})

    # ------------------------------------------------------------ 刷新恢复
    def bind_business_session(self, token: str, session_id: str) -> int:
        """把登录短码绑定到当前业务会话，供 F5/新标签页恢复。

        业务会话号不是身份凭证，真正鉴权仍由短码 + session_owner 校验；
        这里只保存“这个登录态最近在看哪个会话”。
        """
        token = str(token or "").strip()
        session_id = str(session_id or "").strip()
        if not SESSION_TOKEN_RE.fullmatch(token):
            return 0
        if not BUSINESS_SESSION_RE.fullmatch(session_id):
            raise ValueError("业务会话号格式不正确")
        return self.connector.execute(
            """
            UPDATE user_sessions
            SET business_session_id = :session_id, last_seen_at = NOW()
            WHERE session_token = :token AND expires_at > NOW()
            """,
            {"session_id": session_id, "token": token},
        )

    def load_ui_state(self, token: str) -> dict[str, Any]:
        """读取登录态下保存的页面/筛选状态；无记录或坏 JSON 一律返回空 dict。"""
        token = str(token or "").strip()
        if not SESSION_TOKEN_RE.fullmatch(token):
            return {}
        row = self.connector.query_one(
            """
            SELECT ui_state_json
            FROM user_sessions
            WHERE session_token = :token AND expires_at > NOW()
            LIMIT 1
            """,
            {"token": token},
        ) or {}
        raw = str(row.get("ui_state_json") or "").strip()
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def save_ui_state(self, token: str, state: dict[str, Any]) -> int:
        """保存页面/筛选状态；只接受可 JSON 序列化的安全字典。"""
        token = str(token or "").strip()
        if not SESSION_TOKEN_RE.fullmatch(token):
            return 0
        safe = {
            str(key): value for key, value in (state or {}).items()
            if str(key).lower() not in _UI_STATE_DROP_KEYS
        }
        raw = json.dumps(safe, ensure_ascii=False, separators=(",", ":"))
        if len(raw.encode("utf-8")) > UI_STATE_MAX_BYTES:
            raise ValueError("UI 状态过大，拒绝保存")
        return self.connector.execute(
            """
            UPDATE user_sessions
            SET ui_state_json = :state, last_seen_at = NOW()
            WHERE session_token = :token AND expires_at > NOW()
            """,
            {"state": raw, "token": token},
        )

    def latest_pending_confirm(self, session_id: str, user_id: str) -> dict[str, Any] | None:
        """恢复 F5 后仍有效的待确认动作；Redis 后端未配置时读 MySQL 兜底表。"""
        session_id = str(session_id or "").strip()
        user_id = str(user_id or "").strip()
        if not session_id or not user_id:
            return None
        try:
            return self.connector.query_one(
                """
                SELECT token, action, payload, expire_at
                FROM confirm_tokens
                WHERE session_id = :session_id AND user_id = :user_id
                  AND expire_at > NOW()
                ORDER BY created_at DESC
                LIMIT 1
                """,
                {"session_id": session_id, "user_id": user_id},
            )
        except Exception:  # noqa: BLE001 - 表缺失/Redis 后端/DB 抖动都按“无待确认”处理
            return None

    def touch_session(self, token: str) -> int:
        """刷新服务端会话的最近活动时间。

        后台的坐席在线状态读的就是 user_sessions.last_seen_at，所以坐席工作台
        需要在页面刷新时节流调用一次，否则「在线」会一直停在登录那一刻。
        """
        token = str(token or "").strip()
        if not SESSION_TOKEN_RE.fullmatch(token):
            return 0
        return self.connector.execute(
            "UPDATE user_sessions SET last_seen_at = NOW() "
            "WHERE session_token = :token AND expires_at > NOW()",
            {"token": token},
        )

    # ------------------------------------------------------------ 归属校验
    def session_owners(self, session_id: str) -> set[str]:
        """会话在 session_messages 中已出现的 user_id 集合（最多探测 2 个）。"""
        session_id = _text(session_id, "session_id", 64)
        rows = self.connector.query_all(
            "SELECT DISTINCT user_id FROM session_messages WHERE session_id = :sid LIMIT 2",
            {"sid": session_id},
        )
        return {str(row.get("user_id") or "") for row in rows} - {""}

    def assert_session_owner(self, session_id: str, user_id: str) -> None:
        """会话已有消息时，只允许归属用户继续使用；新会话（无消息）直接放行。"""
        user_id = _text(user_id, "user_id", 64)
        owners = self.session_owners(session_id)
        if owners and user_id not in owners:
            raise PermissionError("该会话不属于当前登录用户")

    def save_message(
        self,
        session_id: str,
        user_id: str,
        sender_type: str,
        sender_id: str,
        content: str,
        client_msg_id: str = "",
    ) -> int:
        session_id = _text(session_id, "session_id", 64)
        user_id = _text(user_id, "user_id", 64)
        sender_type = str(sender_type or "").strip().lower()
        if sender_type not in MESSAGE_SENDERS:
            raise ValueError(f"非法 sender_type: {sender_type!r}")
        sender_id = str(sender_id or "").strip()[:64]
        if sender_type == "human" and not sender_id:
            raise ValueError("人工消息必须包含坐席工号")
        content = _text(content, "content", 10000)
        client_msg_id = str(client_msg_id or "").strip()[:64] or uuid.uuid4().hex
        # 写入前校验会话归属：不允许往别人的会话里插消息（会话串号）
        self.assert_session_owner(session_id, user_id)

        return int(
            self.connector.insert(
                """
                INSERT INTO session_messages
                    (session_id, user_id, sender_type, sender_id, content, client_msg_id, created_at)
                VALUES
                    (:session_id, :user_id, :sender_type, :sender_id, :content, :client_msg_id, NOW())
                ON DUPLICATE KEY UPDATE id = LAST_INSERT_ID(id)
                """,
                {
                    "session_id": session_id,
                    "user_id": user_id,
                    "sender_type": sender_type,
                    "sender_id": sender_id or None,
                    "content": content,
                    "client_msg_id": client_msg_id,
                },
            )
        )

    def list_messages(
        self,
        session_id: str,
        *,
        user_id: str,
        after_id: int = 0,
        limit: int = 200,
        sender_type: str = "",
    ) -> list[dict[str, Any]]:
        """读取会话消息：user_id 必填并强制过滤，会话读也必须绑定归属。"""
        session_id = _text(session_id, "session_id", 64)
        user_id = _text(user_id, "user_id", 64)
        sender_type = str(sender_type or "").strip().lower()
        if sender_type and sender_type not in MESSAGE_SENDERS:
            raise ValueError(f"非法 sender_type: {sender_type!r}")
        sql = """
        SELECT id, session_id, user_id, sender_type, sender_id, content,
               client_msg_id, created_at
        FROM session_messages
        WHERE session_id = :session_id AND user_id = :user_id AND id > :after_id
        """
        params: dict[str, Any] = {
            "session_id": session_id,
            "user_id": user_id,
            "after_id": max(0, int(after_id or 0)),
        }
        if sender_type:
            sql += " AND sender_type = :sender_type"
            params["sender_type"] = sender_type
        sql += " ORDER BY id ASC LIMIT :_limit"
        params["_limit"] = max(1, min(int(limit or 200), 500))
        return self.connector.query_all(sql, params)

    def latest_handoff(self, session_id: str) -> dict[str, Any] | None:
        session_id = _text(session_id, "session_id", 64)
        return self.connector.query_one(
            """
            SELECT handoff_id, session_id, user_id, reason, confidence,
                   context_json, queue, status, created_at
            FROM handoff_records
            WHERE session_id = :session_id
            ORDER BY created_at DESC, id DESC
            LIMIT 1
            """,
            {"session_id": session_id},
        )
