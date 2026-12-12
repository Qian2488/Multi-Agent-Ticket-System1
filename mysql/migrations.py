"""数据库增量迁移（幂等）。

为什么单独存在
    init_schema.py 只跑 CREATE TABLE IF NOT EXISTS，无法给已有表补列。
    安全修复需要在不重建业务库的前提下增列/加索引，这里用 information_schema
    先探测再变更，重复执行不会报错。

运行
    python -m mysql.migrations        # 也可由 mysql.init_schema 自动调用
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text

from mysql import schema_admin
from utils.logger_handler import get_logger

logger = get_logger("mysql")

# 一次性确认令牌：替代进程内 _CONFIRM_STORE，带 TTL、可多实例共享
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

USER_SESSIONS_DDL = """
CREATE TABLE IF NOT EXISTS user_sessions (
    session_token CHAR(32) NOT NULL COMMENT '128bit 随机短码（服务端签发）',
    user_id VARCHAR(64) NOT NULL COMMENT '业务用户标识',
    account VARCHAR(64) NOT NULL,
    role VARCHAR(16) NOT NULL,
    created_at DATETIME NOT NULL,
    last_seen_at DATETIME NOT NULL,
    expires_at DATETIME NOT NULL,
    business_session_id VARCHAR(64) NULL COMMENT '最近一次业务会话号（刷新恢复）',
    ui_state_json MEDIUMTEXT NULL COMMENT 'UI 页面/筛选状态（JSON，刷新恢复）',
    PRIMARY KEY (session_token),
    KEY idx_user_sessions_user (user_id),
    KEY idx_user_sessions_expires (expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='用户端登录会话（身份唯一来源）'
"""

# 业务会话登记：FastAPI 对话入口的归属 / TTL / 关闭语义（与 user_sessions 分离）
CONVERSATION_SESSIONS_DDL = """
CREATE TABLE IF NOT EXISTS conversation_sessions (
    session_id VARCHAR(64) NOT NULL COMMENT '业务会话号（S + 32 hex）',
    user_id VARCHAR(64) NOT NULL COMMENT '归属业务用户',
    status VARCHAR(16) NOT NULL DEFAULT 'active' COMMENT 'active|closed|expired',
    created_at DATETIME NOT NULL,
    last_active_at DATETIME NOT NULL,
    expires_at DATETIME NOT NULL,
    closed_at DATETIME NULL,
    PRIMARY KEY (session_id),
    KEY idx_conv_user (user_id, last_active_at),
    KEY idx_conv_expires (expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='业务会话登记（FastAPI 对话入口）'
"""

# 未结退款标记：pending/approved 为 1，其余为 NULL（NULL 不参与唯一索引），
# 与 order_no 组成唯一键，从数据库层拦住同一订单的重复未结退款。
REFUNDS_OPEN_FLAG_DDL = (
    "TINYINT GENERATED ALWAYS AS "
    "(CASE WHEN status IN ('pending','approved') THEN 1 ELSE NULL END) STORED "
    "COMMENT '未结退款标记（仅 pending/approved 为 1）'"
)


def _table_exists(conn: Any, table: str) -> bool:
    row = conn.execute(
        text(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = DATABASE() AND table_name = :t LIMIT 1"
        ),
        {"t": table},
    ).first()
    return row is not None


def _column_exists(conn: Any, table: str, column: str) -> bool:
    row = conn.execute(
        text(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_schema = DATABASE() AND table_name = :t AND column_name = :c LIMIT 1"
        ),
        {"t": table, "c": column},
    ).first()
    return row is not None


def _index_exists(conn: Any, table: str, index: str) -> bool:
    row = conn.execute(
        text(
            "SELECT 1 FROM information_schema.statistics "
            "WHERE table_schema = DATABASE() AND table_name = :t AND index_name = :i LIMIT 1"
        ),
        {"t": table, "i": index},
    ).first()
    return row is not None


def _constraint_exists(conn: Any, table: str, constraint: str) -> bool:
    row = conn.execute(
        text(
            "SELECT 1 FROM information_schema.table_constraints "
            "WHERE constraint_schema = DATABASE() AND table_name = :t "
            "AND constraint_name = :c LIMIT 1"
        ),
        {"t": table, "c": constraint},
    ).first()
    return row is not None


def add_column(conn: Any, table: str, column: str, ddl: str, applied: list[str]) -> bool:
    if _column_exists(conn, table, column):
        return False
    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
    applied.append(f"{table}.{column}")
    logger.info("[migrations] 新增列 %s.%s", table, column)
    return True


def add_index(conn: Any, table: str, index: str, ddl: str, applied: list[str]) -> bool:
    if _index_exists(conn, table, index):
        return False
    conn.execute(text(f"ALTER TABLE {table} ADD {ddl}"))
    applied.append(f"{table}.{index}")
    logger.info("[migrations] 新增索引 %s.%s", table, index)
    return True


def add_constraint(
    conn: Any, table: str, constraint: str, ddl: str, applied: list[str],
) -> bool:
    if _constraint_exists(conn, table, constraint):
        return False
    conn.execute(text(f"ALTER TABLE {table} ADD CONSTRAINT {constraint} {ddl}"))
    applied.append(f"{table}.{constraint}")
    logger.info("[migrations] 新增约束 %s.%s", table, constraint)
    return True


def run() -> list[str]:
    """执行全部幂等迁移，返回本次真正应用的变更清单（用于回归证据）。"""
    from mysql.mysql_connector import connector

    applied: list[str] = []
    with connector.transaction() as conn:
        # 后台管理表（agents / admin_audit_logs）：老库不重跑 init_schema 也能补齐
        created = schema_admin.ensure(conn)
        applied.extend(f"{name}(create)" for name in created)

        if not _table_exists(conn, "user_sessions"):
            conn.execute(text(USER_SESSIONS_DDL))
            applied.append("user_sessions(create)")
            logger.info("[migrations] 新建表 user_sessions")

        # 刷新恢复：登录短码绑定最近一次业务会话 + 坐席/后台页面状态
        add_column(
            conn, "user_sessions", "business_session_id",
            "VARCHAR(64) NULL COMMENT '最近一次业务会话号（刷新恢复）'", applied,
        )
        add_column(
            conn, "user_sessions", "ui_state_json",
            "MEDIUMTEXT NULL COMMENT 'UI 页面/筛选状态（JSON，刷新恢复）'", applied,
        )

        if not _table_exists(conn, "confirm_tokens"):
            conn.execute(text(CONFIRM_TOKENS_DDL))
            applied.append("confirm_tokens(create)")
            logger.info("[migrations] 新建表 confirm_tokens")

        if not _table_exists(conn, "conversation_sessions"):
            conn.execute(text(CONVERSATION_SESSIONS_DDL))
            applied.append("conversation_sessions(create)")
            logger.info("[migrations] 新建表 conversation_sessions")

        add_column(
            conn, "handoff_records", "assigned_agent",
            "VARCHAR(64) NULL COMMENT '接管该会话的坐席工号'", applied,
        )
        add_index(
            conn, "handoff_records", "idx_handoff_assigned",
            "INDEX idx_handoff_assigned (assigned_agent)", applied,
        )

        # 退款幂等：幂等键 + 同一订单最多一笔未结退款（生成列 + 唯一索引）
        add_column(
            conn, "refunds", "idempotency_key",
            "VARCHAR(64) NULL COMMENT '幂等键：同单同键只落一笔'", applied,
        )
        add_column(conn, "refunds", "open_flag", REFUNDS_OPEN_FLAG_DDL, applied)
        add_index(
            conn, "refunds", "uk_refund_open",
            "UNIQUE INDEX uk_refund_open (order_no, open_flag)", applied,
        )
        add_index(
            conn, "refunds", "uk_refund_idem",
            "UNIQUE INDEX uk_refund_idem (order_no, idempotency_key)", applied,
        )
        # 部分退款资金链：记录提交前状态、结案时间，并提供按订单/状态聚合索引。
        add_column(
            conn, "refunds", "before_order_status",
            "TINYINT NULL COMMENT '提交退款前的订单状态'", applied,
        )
        add_column(
            conn, "refunds", "settled_at",
            "DATETIME(3) NULL COMMENT '退款结案时间'", applied,
        )
        add_index(
            conn, "refunds", "idx_refunds_order_status",
            "INDEX idx_refunds_order_status (order_id, status)", applied,
        )
        # 历史未结退款没有快照时，以迁移时的订单状态回填，避免结案时无状态可回退。
        conn.execute(
            text("""
                UPDATE refunds r
                JOIN orders o ON o.id = r.order_id
                SET r.before_order_status = o.status
                WHERE r.before_order_status IS NULL
                  AND r.status IN ('pending', 'approved')
            """)
        )
        add_constraint(
            conn, "refunds", "chk_refund_amount_positive",
            "CHECK (amount > 0)", applied,
        )

    logger.info("[migrations] 完成，本次应用 %d 项: %s", len(applied), applied)
    return applied


if __name__ == "__main__":
    changes = run()
    print("迁移完成，本次应用:", changes or "无（已是最新）")
