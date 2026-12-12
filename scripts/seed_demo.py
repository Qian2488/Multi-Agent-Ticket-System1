"""把最小演示数据补种到当前 MySQL（幂等，可重复执行）。

用途
    * MySQL 容器首次初始化时由 docker-entrypoint-initdb.d 自动执行同样内容；
    * 卷已存在、演示数据被清空或手工建库时，用本脚本补齐：
          python -m mysql.init_schema      # 先建客服侧表（appointments 等）
          python -m scripts.seed_demo

数据来源（与 compose 挂载的 init SQL 完全一致，避免两份 seed 漂移）：
    docker/mysql-init/00_schema_shop.sql
    docker/mysql-init/01_seed_demo.sql
    docker/mysql-init/03_seed_appointments.sql

注意
    生产接入既有商城库时不要执行本脚本：它会创建演示用户 1001 / 演示订单 744510075789487942。
    连接参数沿用 utils.config_hanlder.load_mysql_config 的规则（CS_MYSQL_* 可覆盖）。
"""

from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

SEED_FILES = (
    PROJECT_ROOT / "docker" / "mysql-init" / "00_schema_shop.sql",
    PROJECT_ROOT / "docker" / "mysql-init" / "01_seed_demo.sql",
    PROJECT_ROOT / "docker" / "mysql-init" / "03_seed_appointments.sql",
)


def _verify_encoding(cur) -> None:
    """INSERT IGNORE 不会覆盖旧坏值，补种后显式确认演示昵称编码。

    默认只告警、不阻断容器启动：旧卷里的坏值由
    `python -m scripts.repair_demo_encoding --apply` 在维护窗口修复。
    需要把告警升级为启动失败时设置 CS_SEED_DEMO_STRICT=1。
    """
    expected_hex = "演示用户".encode("utf-8").hex().upper()
    cur.execute("SELECT HEX(nickname) AS nickname_hex FROM `user` WHERE id = 1001")
    row = cur.fetchone()
    actual_hex = str((row[0] if row else "") or "").upper()
    if actual_hex == expected_hex:
        return
    message = (
        "演示用户昵称编码校验失败："
        f"expected={expected_hex} actual={actual_hex or '<missing>'}；"
        "请先运行 python -m scripts.repair_demo_encoding 的 dry-run"
    )
    if str(os.environ.get("CS_SEED_DEMO_STRICT") or "").strip() == "1":
        raise RuntimeError(message)
    print(f"[seed][警告] {message}", flush=True)


def _statements(sql_text: str) -> list[str]:
    """按分号切分语句，跳过 `--` 注释行；与 mysql.init_schema 的处理方式一致。"""
    cleaned = "\n".join(
        line for line in sql_text.splitlines() if not line.strip().startswith("--")
    )
    return [stmt.strip() for stmt in cleaned.split(";") if stmt.strip()]


def seed() -> dict[str, int]:
    """执行 seed SQL，返回每张表执行后的行数（便于日志确认）。"""
    import pymysql

    from utils.config_hanlder import mysql_conf

    cfg = mysql_conf or {}
    conn = pymysql.connect(
        host=str(cfg.get("host") or "127.0.0.1"),
        port=int(cfg.get("port") or 3306),
        user=str(cfg.get("user") or "root"),
        password=str(cfg.get("password") or ""),
        database=str(cfg.get("database") or "agent_cs_shop"),
        charset=str(cfg.get("charset") or "utf8mb4"),
        connect_timeout=10,
        autocommit=True,
    )
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM information_schema.tables "
                "WHERE table_schema = DATABASE() AND table_name = 'appointments'"
            )
            if not cur.fetchone()[0]:
                raise RuntimeError(
                    "appointments 表不存在：先执行 python -m mysql.init_schema 再补种演示数据"
                )

            for path in SEED_FILES:
                sql_text = path.read_text(encoding="utf-8")
                for stmt in _statements(sql_text):
                    cur.execute(stmt)
                print(f"[seed] 已执行 {path.relative_to(PROJECT_ROOT)}", flush=True)

            _verify_encoding(cur)
            counts: dict[str, int] = {}
            for table in ("user", "orders", "order_item", "payment", "logistics", "appointments"):
                cur.execute(f"SELECT COUNT(*) FROM `{table}`")
                counts[table] = int(cur.fetchone()[0])
            return counts
    finally:
        conn.close()


def main() -> int:
    counts = seed()
    print("[seed] 当前行数: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
