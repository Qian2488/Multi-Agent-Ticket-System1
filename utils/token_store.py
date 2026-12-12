"""确认令牌存储：Redis 优先、MySQL 兜底，统一 TTL 与一次性消费。

为什么不放进程内字典
    `_CONFIRM_STORE` 只存在于单进程：重启即全丢、多实例互不可见，也无法审计。
    本模块把令牌落到 Redis（配置了 `confirm_token_redis_url` 或环境变量
    `CONFIRM_TOKEN_REDIS_URL` 且可连通时）或 MySQL `confirm_tokens` 表，
    签发时写入 user_id + session_id，消费前由 agent_tools 做三者全等校验。

一次性语义
    take() 先 `SELECT ... FOR UPDATE` 再 DELETE，同一令牌并发消费只有一个线程拿得到；
    peek() 只读，用于归属核对，不能用来放行。
"""

from __future__ import annotations

import json
import os
from typing import Any

from sqlalchemy import text

from utils.config_hanlder import agent_conf
from utils.logger_handler import get_logger

logger = get_logger("agent")

_KEY_PREFIX = "confirm:token:"

CONFIRM_TOKENS_DDL = """
CREATE TABLE IF NOT EXISTS confirm_tokens (
    token       VARCHAR(64)  NOT NULL COMMENT '一次性确认令牌',
    action      VARCHAR(64)  NOT NULL COMMENT '确认动作（submit_refund 等）',
    payload     TEXT         NOT NULL COMMENT '确认快照（canonical json）',
    user_id     VARCHAR(64)  NOT NULL COMMENT '签发对象用户',
    session_id  VARCHAR(64)  NOT NULL COMMENT '签发对象会话',
    expire_at   DATETIME(3)  NOT NULL,
    created_at  DATETIME(3)  NOT NULL,
    PRIMARY KEY (token),
    KEY idx_confirm_expire (expire_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='一次性确认令牌（Redis 不可用时的落盘后端）'
"""


class ConfirmTokenStore:
    """令牌存储门面。连接只建一次；Redis 不可用时自动回退 MySQL。"""

    def __init__(self) -> None:
        self._redis: Any | None = None
        self._redis_disabled = False
        self._mysql_ready = False

    # ------------------------------------------------------------ 后端选择
    def _redis_url(self) -> str:
        conf = agent_conf if isinstance(agent_conf, dict) else {}
        return str(
            os.environ.get("CONFIRM_TOKEN_REDIS_URL")
            or conf.get("confirm_token_redis_url")
            or ""
        ).strip()

    def _client(self) -> Any | None:
        if self._redis is not None or self._redis_disabled:
            return self._redis
        url = self._redis_url()
        if not url:
            # 未配置 Redis：静默使用 MySQL，避免每次签发都尝试连接
            self._redis_disabled = True
            return None
        try:
            import redis  # 可选依赖，未安装时走 MySQL

            client = redis.Redis.from_url(
                url, decode_responses=True, socket_connect_timeout=1, socket_timeout=1)
            client.ping()
        except Exception as exc:  # noqa: BLE001
            self._redis_disabled = True
            logger.warning("[confirm] Redis 不可用，回退 MySQL confirm_tokens: %s", exc)
            return None
        self._redis = client
        logger.info("[confirm] 令牌存储后端=redis")
        return self._redis

    def backend(self) -> str:
        """当前实际生效的后端，用于日志与安全测试取证。"""
        return "redis" if self._client() is not None else "mysql"

    def _ensure_mysql(self) -> None:
        if self._mysql_ready:
            return
        from mysql.mysql_connector import connector

        connector.execute(CONFIRM_TOKENS_DDL)
        self._mysql_ready = True

    # ------------------------------------------------------------ 写入
    def issue(self, token: str, record: dict[str, Any], ttl_seconds: int) -> None:
        ttl = max(1, int(ttl_seconds))
        client = self._client()
        if client is not None:
            client.setex(_KEY_PREFIX + token, ttl, json.dumps(record, ensure_ascii=False))
            return

        from mysql.mysql_connector import connector

        self._ensure_mysql()
        connector.execute("DELETE FROM confirm_tokens WHERE expire_at <= NOW(3)")
        connector.execute(
            """
            INSERT INTO confirm_tokens
                (token, action, payload, user_id, session_id, expire_at, created_at)
            VALUES
                (:token, :action, :payload, :user_id, :session_id,
                 DATE_ADD(NOW(3), INTERVAL :ttl SECOND), NOW(3))
            ON DUPLICATE KEY UPDATE
                action = VALUES(action), payload = VALUES(payload),
                user_id = VALUES(user_id), session_id = VALUES(session_id),
                expire_at = VALUES(expire_at)
            """,
            {
                "token": token,
                "action": str(record.get("action") or ""),
                "payload": str(record.get("payload") or ""),
                "user_id": str(record.get("user_id") or ""),
                "session_id": str(record.get("session_id") or ""),
                "ttl": ttl,
            },
        )

    # ------------------------------------------------------------ 读取
    def peek(self, token: str) -> dict[str, Any] | None:
        """只读查询：不存在/已过期返回 None；过期记录顺手清掉。"""
        token = str(token or "").strip()
        if not token:
            return None
        client = self._client()
        if client is not None:
            raw = client.get(_KEY_PREFIX + token)
            if raw is None:
                return None
            try:
                return json.loads(raw)
            except ValueError:
                client.delete(_KEY_PREFIX + token)
                return None

        from mysql.mysql_connector import connector

        self._ensure_mysql()
        row = connector.query_one(
            """
            SELECT action, payload, user_id, session_id
            FROM confirm_tokens
            WHERE token = :token AND expire_at > NOW(3)
            LIMIT 1
            """,
            {"token": token},
        )
        if row is None:
            connector.execute(
                "DELETE FROM confirm_tokens WHERE token = :token AND expire_at <= NOW(3)",
                {"token": token},
            )
            return None
        return dict(row)

    def take(self, token: str) -> dict[str, Any] | None:
        """原子一次性消费：并发下只有一个调用能拿到记录。"""
        token = str(token or "").strip()
        if not token:
            return None
        client = self._client()
        if client is not None:
            try:
                raw = client.getdel(_KEY_PREFIX + token)     # Redis >= 6.2
            except AttributeError:
                raw = client.get(_KEY_PREFIX + token)
                if raw is not None:
                    client.delete(_KEY_PREFIX + token)
            if raw is None:
                return None
            try:
                return json.loads(raw)
            except ValueError:
                return None

        from mysql.mysql_connector import connector

        self._ensure_mysql()
        with connector.transaction() as conn:
            row = conn.execute(
                text(
                    "SELECT action, payload, user_id, session_id FROM confirm_tokens "
                    "WHERE token = :token AND expire_at > NOW(3) FOR UPDATE"
                ),
                {"token": token},
            ).mappings().first()
            # 无论是否命中都删除：命中即消费，未命中则清理过期残行
            conn.execute(text("DELETE FROM confirm_tokens WHERE token = :token"),
                         {"token": token})
        return dict(row) if row else None


confirm_token_store = ConfirmTokenStore()
