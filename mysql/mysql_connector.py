"""
MySQL访问层：项目所有MySQL读写都从这里走
"""


from __future__ import annotations

import hashlib,re,logging,time
from contextlib import contextmanager
from datetime import datetime,date,timedelta
from datetime import time as dt_time
from decimal import Decimal
from typing import Any,Iterable,Iterator
from urllib.parse import quote_plus

from sqlalchemy import create_engine,inspect,text
from sqlalchemy.engine import Connection,Engine

from utils.config_hanlder import mysql_conf
from utils.logger_handler import get_logger
from utils.redact import scrub_text

logger = get_logger("mysql")

logger.propagate = False

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_SQLALCHEMY_LOGGER_NAME = "sqlalchemy.engine"

def _bind_sql_logger(source_logger: logging.Logger,enabled: bool) -> None:
    """把SQLAlchemy 的 SQL 日志合并进数据库日志文件。

    sql_log 关闭（生产默认）时不接管 SQLAlchemy 日志：否则 INFO 级别的
    语句与参数、ERROR 级别的异常文本都会带着完整 SQL 落盘。
    """
    sql_logger = logging.getLogger(_SQLALCHEMY_LOGGER_NAME)
    sql_logger.propagate = False

    if not enabled:
        for handler in list(sql_logger.handlers):
            if isinstance(handler, logging.FileHandler):
                sql_logger.removeHandler(handler)
        sql_logger.setLevel(logging.CRITICAL)
        return

    bound = {id(handler) for handler in sql_logger.handlers}
    for handler in source_logger.handlers:
        if isinstance(handler, logging.FileHandler) and id(handler) not in bound:
            sql_logger.addHandler(handler)

    sql_logger.setLevel(logging.INFO)


def _sql_tag(sql: str) -> str:
    """SQL 稳定指纹：排查时能按编号对回语句，但日志里不出现语句本身。"""
    return hashlib.sha1(" ".join(str(sql).split()).encode("utf-8")).hexdigest()[:10]


def _safe_ident(name: str, kind: str = "标识符") -> str:
    """表名/列名无法参数化，只能做字符集白名单校验，防止 SQL 注入。"""
    if not isinstance(name, str) or not _IDENT_RE.match(name):
        raise ValueError(f"非法的{kind}: {name!r}（只允许字母、数字、下划线，且不能以数字开头）")
    return name


def _normalize(value: Any) -> Any:
    """把数据库返回值变成可 JSON 序列化的形式。"""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, (date, dt_time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return str(value)
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    return str(value)


class MySQLConnector:
    """MySQL 单一入口。构造时不连库，首次使用才建连接池。"""

    def __init__(self, config: dict | None = None) -> None:
        self._config: dict = dict(config or mysql_conf or {})
        self._engine: Engine | None = None
        self._db: Any | None = None

    # ---------------------------------------------------------------- 连接管理
    @property
    def url(self) -> str:
        cfg = self._config
        database = cfg.get("database")
        if not database:
            raise RuntimeError("config/mysql.yml 的 database 还没有填")

        raw_password = cfg.get("password")
        if raw_password in (None, "") and not bool(cfg.get("allow_empty_password", False)):
            # fail-closed：绝不把空口令拼进连接串，避免以 root/cs_app 空口令连库
            raise RuntimeError(
                "CS_MYSQL_PASSWORD 未设置；本地开发若确需空口令，"
                "请在 config/mysql.yml 显式设置 allow_empty_password: true"
            )

        user = quote_plus(str(cfg.get("user", "cs_app")))
        password = quote_plus(str(raw_password or ""))
        host = cfg.get("host", "127.0.0.1")
        port = int(cfg.get("port", 3306))
        charset = cfg.get("charset", "utf8mb4")
        return f"mysql+pymysql://{user}:{password}@{host}:{port}/{database}?charset={charset}"

    @property
    def engine(self) -> Engine:
        if self._engine is None:
            cfg = self._config
            _bind_sql_logger(logger, bool(cfg.get("sql_log", False)))

            self._engine = create_engine(
                self.url,
                pool_size=int(cfg.get("pool_size", 5)),
                max_overflow=int(cfg.get("max_overflow", 10)),
                pool_recycle=int(cfg.get("pool_recycle", 3600)),
                pool_pre_ping=True,
                echo=bool(cfg.get("echo", False)),
                connect_args={"connect_timeout": int(cfg.get("connect_timeout", 10))},
            )
            logger.info(
                "MySQL 连接池已创建: %s:%s/%s (pool_size=%s)",
                cfg.get("host"), cfg.get("port"), cfg.get("database"), cfg.get("pool_size", 5),
            )
        return self._engine

    @property
    def db(self) -> Any:
        """LangChain 的 SQLDatabase，和 self.engine 共用同一个连接池。"""
        if self._db is None:
            from langchain_community.utilities import SQLDatabase

            self._db = SQLDatabase(engine=self.engine, sample_rows_in_table_info=2)
            logger.info("LangChain SQLDatabase 已挂载到同一个 Engine")
        return self._db

    def ping(self) -> bool:
        try:
            with self.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            logger.info("MySQL 探活成功")
            return True
        except Exception as exc:  # noqa: BLE001
            logger.error("MySQL 探活失败: %s", scrub_text(exc))
            return False

    def close(self) -> None:
        if self._engine is not None:
            self._engine.dispose()
            self._engine = None
            self._db = None
            logger.info("MySQL 连接池已释放")

    # ---------------------------------------------------------------- 日志辅助
    def _log_cost(self, action: str, sql: str, params: Any, started: float) -> None:
        """慢查询只记动作、耗时与 SQL 指纹；语句文本与参数一律不落盘。"""
        cost_ms = (time.perf_counter() - started) * 1000
        threshold = float(self._config.get("slow_query_ms", 500))
        if cost_ms >= threshold:
            logger.warning(
                "慢查询 %.1fms（阈值 %.0fms）| action=%s sql_id=%s",
                cost_ms, threshold, action, _sql_tag(sql),
            )

    # ---------------------------------------------------------------- 元信息
    def get_table_names(self) -> list[str]:
        tables = sorted(inspect(self.engine).get_table_names())
        logger.debug("读取表清单: %s", tables)
        return tables

    def has_table(self, table: str) -> bool:
        return inspect(self.engine).has_table(_safe_ident(table, "表名"))

    def list_columns(self, table: str) -> list[str]:
        table = _safe_ident(table, "表名")
        columns = [column["name"] for column in inspect(self.engine).get_columns(table)]
        logger.debug("表 %s 的列: %s", table, columns)
        return columns

    def get_table_info(self, table: str | None = None) -> str:
        """建表信息（DDL + 样例行），可直接拼进 LLM 的 prompt。"""
        if table is None:
            return self.db.get_table_info()
        return self.db.get_table_info([_safe_ident(table, "表名")])

    # ---------------------------------------------------------------- 查询
    def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """执行 SELECT，返回 dict 列表。参数用 :name 占位，不要拼字符串。"""
        started = time.perf_counter()
        with self.engine.connect() as conn:
            result = conn.execute(text(sql), params or {})
            rows = (
                [{k: _normalize(v) for k, v in row.items()} for row in result.mappings()]
                if result.returns_rows
                else []
            )
        self._log_cost("query_all", sql, params, started)
        logger.debug("query_all 返回 %d 行 | 耗时 %.1fms | sql_id=%s",
                     len(rows), (time.perf_counter() - started) * 1000, _sql_tag(sql))
        return rows

    def query_one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """执行 SELECT 并取第一行。"""
        rows = self.query_all(sql, params)
        return rows[0] if rows else None

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> int:
        """INSERT / UPDATE / DELETE，返回影响行数，自动提交。"""
        started = time.perf_counter()
        with self.engine.begin() as conn:
            result = conn.execute(text(sql), params or {})
            affected = max(int(result.rowcount or 0), 0)
        self._log_cost("execute", sql, params, started)
        logger.info("execute 影响 %d 行 | sql_id=%s", affected, _sql_tag(sql))
        return affected

    def insert(self, sql: str, params: dict[str, Any] | None = None) -> int:
        """INSERT，返回自增主键；没有自增主键时返回 0。"""
        started = time.perf_counter()
        with self.engine.begin() as conn:
            result = conn.execute(text(sql), params or {})
            new_id = int(result.lastrowid or 0)
        self._log_cost("insert", sql, params, started)
        logger.info("insert 成功，自增 id=%d | sql_id=%s", new_id, _sql_tag(sql))
        return new_id

    def execute_many(self, sql: str, params_seq: Iterable[dict[str, Any]]) -> int:
        """批量执行同一条 SQL，返回影响行数。"""
        rows = list(params_seq)
        if not rows:
            logger.debug("execute_many 收到空参数，直接返回 0")
            return 0

        started = time.perf_counter()
        with self.engine.begin() as conn:
            result = conn.execute(text(sql), rows)
            affected = max(int(result.rowcount or 0), 0)
        self._log_cost("execute_many", sql, len(rows), started)
        logger.info("execute_many 影响 %d 行（%d 组参数）| sql_id=%s",
                    affected, len(rows), _sql_tag(sql))
        return affected

    @contextmanager
    def transaction(self) -> Iterator[Connection]:
        """多语句事务块，块内异常自动回滚。

        with connector.transaction() as conn:
            conn.execute(text("UPDATE ..."), {...})
            conn.execute(text("INSERT ..."), {...})
        """
        logger.debug("事务开始")
        try:
            with self.engine.begin() as conn:
                yield conn
            logger.debug("事务提交")
        except Exception as exc:  # noqa: BLE001
            # 异常消息里可能带 [SQL]/[parameters]；不打堆栈，避免语句随 traceback 落盘
            logger.error("事务回滚 type=%s detail=%s", type(exc).__name__, scrub_text(exc))
            raise

    def read_table(
        self,
        table: str,
        columns: list[str] | None = None,
        limit: int | None = None,
        offset: int = 0,
        where: str | None = None,
        params: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """按表名读数据，列名会被校验。

        where 只接受代码里写死的条件片段（例如 "status = 'open'"），
        需要动态值时用 params 占位：where="status = :s", params={"s": status}。
        """
        table = _safe_ident(table, "表名")

        if columns:
            available = set(self.list_columns(table))
            unknown = [column for column in columns if column not in available]
            if unknown:
                logger.error("读取表 %s 失败，列不存在: %s", table, unknown)
                raise ValueError(f"表 {table} 不存在这些列: {unknown}；实际列: {sorted(available)}")
            select_columns = ", ".join(_safe_ident(column, "列名") for column in columns)
        else:
            select_columns = "*"

        sql = f"SELECT {select_columns} FROM {table}"
        if where:
            sql += f" WHERE {where}"

        merged = dict(params or {})
        if limit is not None or offset:
            sql += " LIMIT :_limit OFFSET :_offset"
            # MySQL 的 OFFSET 必须跟 LIMIT，无上限时给一个足够大的值
            merged["_limit"] = int(limit) if limit is not None else 18446744073709551615
            merged["_offset"] = int(offset)

        logger.debug("read_table: table=%s params_keys=%s", table, sorted(merged))
        return self.query_all(sql, merged)


# 模块级单例：业务层直接 import 这个对象即可
connector = MySQLConnector()


if __name__ == "__main__":
    print("连接目标:", connector.url.split("@")[-1])
    print("探活:", connector.ping())
    print("表清单:", connector.get_table_names())
    print("日志文件目录:", "logs/mysql_*.log")