"""客服侧业务表初始化（tickets / ticket_events / refunds / handoff_records / appointments）

运行方式（项目根目录）：
    python -m mysql.init_schema

脚本只执行 CREATE TABLE IF NOT EXISTS，可重复运行；执行后会打印每张表的列名做校验。
已有的旧表由 mysql.migrations 做幂等增量迁移（补列/加索引）。
"""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import text

from mysql.mysql_connector import connector
from mysql import schema_admin
from utils.logger_handler import get_logger

logger = get_logger("mysql")

SCHEMA_FILE = Path(__file__).with_name("schema_agent_tables.sql")
EXPECTED_TABLES = (
    "tickets",
    "ticket_events",
    "refunds",
    "handoff_records",
    "session_messages",
    "conversation_sessions",
    "appointments",
    "appointment_events",
    "user_sessions",
    "confirm_tokens",
    *schema_admin.TABLE_NAMES,
)


def _statements(sql_text: str) -> list[str]:
    """按分号切分语句，跳过注释与空行。"""
    cleaned = "\n".join(
        line for line in sql_text.splitlines() if not line.strip().startswith("--")
    )
    return [stmt.strip() for stmt in cleaned.split(";") if stmt.strip()]


def init_schema() -> None:
    sql_text = SCHEMA_FILE.read_text(encoding="utf-8")
    with connector.engine.begin() as conn:
        for stmt in _statements(sql_text):
            conn.execute(text(stmt))
            logger.info("建表语句已执行: %s", " ".join(stmt.split())[:80])
        created = schema_admin.ensure(conn)
        if created:
            logger.info("后台管理表已创建: %s", created)

    missing = [name for name in EXPECTED_TABLES if not connector.has_table(name)]
    if missing:
        raise RuntimeError(f"建表失败，缺少表: {missing}")

    for table in EXPECTED_TABLES:
        logger.info("表 %s 的列: %s", table, connector.list_columns(table))

    from mysql import migrations

    changes = migrations.run()
    logger.info("增量迁移完成: %s", changes or "无（已是最新）")


if __name__ == "__main__":
    try:
        init_schema()
        print("建表完成，现有表清单:", connector.get_table_names())
    finally:
        connector.close()