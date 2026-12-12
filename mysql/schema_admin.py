"""后台管理侧表结构：agents（账号档案）与 admin_audit_logs（关键操作审计）。

为什么单独放一个模块
    mysql.init_schema 负责「业务表一次建好」，mysql.migrations 负责「老库幂等补齐」；
    两处都要建这两张表，所以把 DDL 与执行逻辑收敛到这里，避免复制两份 SQL。

与 config/auth.yml 的边界
    口令仍然只存在 auth.yml / 环境变量里；agents 表只承载「角色、启用状态、展示名、
    工号」这类可被后台管理的档案信息。登录时 utils.auth 会先校验口令，再读这张表覆盖
    角色与状态，表不存在时自动回退到配置，保证老库可继续使用。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text

TABLE_NAMES = ("agents", "admin_audit_logs")

ADMIN_SCHEMA_SQL = """
-- 坐席账号档案：后台「坐席管理 / 权限管理」的唯一可写来源
CREATE TABLE IF NOT EXISTS agents (
  agent_id       VARCHAR(64)  NOT NULL COMMENT '坐席工号',
  account        VARCHAR(64)  NOT NULL COMMENT '登录账号（与 config/auth.yml 对应）',
  display_name   VARCHAR(64)  NOT NULL COMMENT '展示名',
  role           ENUM('agent','supervisor','admin') NOT NULL DEFAULT 'agent',
  status         ENUM('active','disabled') NOT NULL DEFAULT 'active',
  max_concurrent SMALLINT UNSIGNED NOT NULL DEFAULT 5 COMMENT '同时接待上限',
  remark         VARCHAR(200) DEFAULT NULL,
  created_at     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (agent_id),
  UNIQUE KEY uk_agents_account (account),
  KEY idx_agents_status (status)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='坐席账号档案（角色与启用状态）';

-- 关键操作审计：启用禁用、角色分配、会话/工单转派
CREATE TABLE IF NOT EXISTS admin_audit_logs (
  id                BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  operator_account  VARCHAR(64)  NOT NULL,
  operator_role     VARCHAR(16)  NOT NULL,
  operator_agent_id VARCHAR(64)  DEFAULT NULL,
  action            VARCHAR(48)  NOT NULL COMMENT 'manage_agent_status / assign_role 等',
  target_type       VARCHAR(32)  NOT NULL COMMENT 'agent / handoff / ticket',
  target_id         VARCHAR(64)  DEFAULT NULL,
  result            ENUM('ok','denied','failed') NOT NULL DEFAULT 'ok',
  detail            VARCHAR(1000) DEFAULT NULL COMMENT '动作摘要，不含敏感明文',
  created_at        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  KEY idx_audit_time (created_at),
  KEY idx_audit_operator (operator_account),
  KEY idx_audit_action (action)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='后台关键操作审计';
"""


def statements() -> list[str]:
    """按分号切分语句，跳过注释行与空行（与 init_schema 的处理方式一致）。"""
    cleaned = "\n".join(
        line for line in ADMIN_SCHEMA_SQL.splitlines() if not line.strip().startswith("--")
    )
    return [stmt.strip() for stmt in cleaned.split(";") if stmt.strip()]


def _existing(conn: Any) -> set[str]:
    rows = conn.execute(
        text(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = DATABASE() "
            "AND table_name IN ('agents', 'admin_audit_logs')"
        )
    ).fetchall()
    return {str(row[0]) for row in rows}


def ensure(conn: Any) -> list[str]:
    """幂等建表，返回本次真正新建的表名（用于迁移证据）。"""
    before = _existing(conn)
    for stmt in statements():
        conn.execute(text(stmt))
    return [name for name in TABLE_NAMES if name not in before]