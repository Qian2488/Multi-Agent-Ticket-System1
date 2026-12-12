"""Docker 容器统一入口：等待 MySQL、初始化表结构、可选补演示数据，然后 exec 目标进程。

角色由环境变量 CS_CONTAINER_ROLE 决定：
    api（默认）  等待 MySQL -> python -m mysql.init_schema -> 可选 scripts.seed_demo -> run_api.py
    ui          直接 exec compose 传来的 streamlit 命令（依赖 api 健康后再启动）

为什么等待 MySQL
    compose 已经用 depends_on.service_healthy 保证 MySQL 就绪，但 entrypoint 仍做一次
    应用层重试：MySQL 首次初始化（建库 + 执行 4 个 init SQL）可能慢于健康检查，
    且本入口也支持单独 `docker run` 的场景。

不写死密钥：所有连接参数都从 CS_MYSQL_* / 环境变量读取，与 config/mysql.yml 的覆盖逻辑一致。
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _env(name: str, default: str = "") -> str:
    return str(os.environ.get(name) or default).strip()


def _mysql_settings() -> dict[str, object]:
    return {
        "host": _env("CS_MYSQL_HOST", "mysql"),
        "port": int(_env("CS_MYSQL_PORT", "3306") or 3306),
        "user": _env("CS_MYSQL_USER", "cs_app"),
        "password": os.environ.get("CS_MYSQL_PASSWORD", ""),
        "database": _env("CS_MYSQL_DATABASE", "agent_cs_shop"),
    }


def wait_for_mysql(timeout_s: int = 120) -> None:
    try:
        import pymysql
    except ImportError as exc:  # 镜像依赖缺失时给出明确原因，而不是裸 ModuleNotFoundError
        raise SystemExit(f"[entrypoint] 缺少 pymysql: {exc}") from exc

    cfg = _mysql_settings()
    deadline = time.monotonic() + max(5, timeout_s)
    attempt = 0
    last_error = ""
    while time.monotonic() < deadline:
        attempt += 1
        try:
            conn = pymysql.connect(
                host=str(cfg["host"]),
                port=int(cfg["port"]),
                user=str(cfg["user"]),
                password=str(cfg["password"]),
                database=str(cfg["database"]),
                charset="utf8mb4",
                connect_timeout=3,
                autocommit=True,
            )
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
            conn.close()
            print(f"[entrypoint] MySQL 就绪（第 {attempt} 次探测）: "
                  f"{cfg['host']}:{cfg['port']}/{cfg['database']}", flush=True)
            return
        except Exception as exc:  # noqa: BLE001 - 启动期重试，保留最后一条原因
            last_error = f"{type(exc).__name__}: {exc}"
            time.sleep(2)

    raise SystemExit(
        f"[entrypoint] 等待 MySQL 超时（{timeout_s}s）：{last_error}\n"
        "             检查 mysql 容器状态、.env 中的 CS_MYSQL_* 与 MYSQL_ROOT_PASSWORD。"
    )


def _run(module: str) -> None:
    print(f"[entrypoint] 执行 python -m {module}", flush=True)
    result = subprocess.run([sys.executable, "-m", module], cwd=PROJECT_ROOT)
    if result.returncode != 0:
        raise SystemExit(f"[entrypoint] python -m {module} 失败，退出码 {result.returncode}")


def main(argv: list[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    role = _env("CS_CONTAINER_ROLE", "api").lower()

    if role in ("api", "worker"):
        wait_for_mysql()
        # init_schema 幂等：建客服侧表 + 后台表 + 增量迁移，重复启动安全
        _run("mysql.init_schema")
        if _env("CS_SEED_DEMO", "1") != "0":
            # 演示数据补种（INSERT IGNORE）：兼容“卷已存在但演示数据被清掉”的场景
            _run("scripts.seed_demo")
        else:
            print("[entrypoint] CS_SEED_DEMO=0，跳过演示数据补种", flush=True)
    else:
        print(f"[entrypoint] role={role}，跳过数据库初始化，直接启动前端", flush=True)

    if args:
        os.execvp(args[0], args)

    os.chdir(PROJECT_ROOT)
    os.execvp(sys.executable, [sys.executable, "run_api.py"])
    return 0  # 不会到达


if __name__ == "__main__":
    raise SystemExit(main())
