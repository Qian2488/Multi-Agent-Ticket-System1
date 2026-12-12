"""后台数据访问层：只做参数化查询与分页。

三条硬约束
1. 动态部分只允许是代码里写死的 WHERE 片段；所有值走 :name 绑定，绝不拼字符串。
2. 列表查询一律 `LIMIT :_limit OFFSET :_offset`，由 paginate() 强制校验，防止一次性拉全量。
3. 用户表只查询白名单列：password_hash / phone 永远不出现在 SELECT 里。

这里不 import streamlit：页面层与业务层之外的代码可以被离线单测直接调用。
"""

from __future__ import annotations

import math
import re
from datetime import datetime
from typing import Any, Iterable

from mysql.mysql_connector import connector

DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100
_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")

USER_COLUMNS = "id, username, nickname, gender, age, status, created_at, updated_at"
SYSTEM_TABLES = (
    "user", "orders", "tickets", "ticket_events", "handoff_records",
    "session_messages", "user_sessions", "agents", "admin_audit_logs",
)
AGENT_ROLE_VALUES = ("agent", "supervisor", "admin")


# ---------------------------------------------------------------- 分页
def paginate(
    rows_sql: str,
    count_sql: str,
    params: dict[str, Any] | None,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> dict[str, Any]:
    """执行「计数 + 当前页」两段查询，返回统一分页结构。"""
    if ":_limit" not in rows_sql or ":_offset" not in rows_sql:
        raise ValueError("分页查询必须包含 LIMIT :_limit OFFSET :_offset")
    size = max(1, min(int(page_size or DEFAULT_PAGE_SIZE), MAX_PAGE_SIZE))
    base = dict(params or {})
    total = int((connector.query_one(count_sql, base) or {}).get("total") or 0)
    pages = max(1, math.ceil(total / size))
    current = min(max(1, int(page or 1)), pages)
    query_params = dict(base)
    query_params["_limit"] = size
    query_params["_offset"] = (current - 1) * size
    rows = connector.query_all(rows_sql, query_params) if total else []
    return {
        "rows": rows,
        "total": total,
        "page": current,
        "pages": pages,
        "page_size": size,
    }


def empty_page(page: int = 1, page_size: int = DEFAULT_PAGE_SIZE) -> dict[str, Any]:
    return {"rows": [], "total": 0, "page": max(1, int(page or 1)), "pages": 1,
            "page_size": max(1, int(page_size or DEFAULT_PAGE_SIZE))}


def _scopes(me: str) -> dict[str, str]:
    """self 范围（普通坐席）下追加的归属条件；me 为空表示全量范围。"""
    if not me:
        return {"ticket": "", "handoff": "", "session": ""}
    return {
        "ticket": " AND assignee = :me",
        "handoff": " AND assigned_agent = :me",
        "session": " AND session_id IN (SELECT session_id FROM handoff_records WHERE assigned_agent = :me)",
    }


def _with_me(params: dict[str, Any], me: str) -> dict[str, Any]:
    if me:
        params["me"] = me
    return params


# ---------------------------------------------------------------- 数据看板
def dashboard_overview(start: str, end: str, me: str = "") -> dict[str, Any]:
    scope = _scopes(me)
    params = _with_me({"start": start, "end": end}, me)
    row = connector.query_one(
        f"""
        SELECT
          (SELECT COUNT(*) FROM user) AS total_users,
          (SELECT COUNT(*) FROM user WHERE created_at BETWEEN :start AND :end) AS new_users,
          (SELECT COUNT(*) FROM agents) AS total_agents,
          (SELECT COUNT(*) FROM agents WHERE status = 'active') AS active_agents,
          (SELECT COUNT(*) FROM tickets
             WHERE created_at BETWEEN :start AND :end{scope['ticket']}) AS total_tickets,
          (SELECT COUNT(*) FROM tickets
             WHERE status IN ('resolved', 'closed')
               AND created_at BETWEEN :start AND :end{scope['ticket']}) AS done_tickets,
          (SELECT COUNT(*) FROM handoff_records
             WHERE created_at BETWEEN :start AND :end{scope['handoff']}) AS total_handoffs,
          -- 干预率分子：发生过转人工的「会话数」（同一会话多次转人工只算一次）
          (SELECT COUNT(DISTINCT session_id) FROM handoff_records
             WHERE created_at BETWEEN :start AND :end{scope['handoff']}) AS handoff_sessions,
          (SELECT COUNT(*) FROM handoff_records
             WHERE status = 'queued'{scope['handoff']}) AS queued_handoffs,
          (SELECT COUNT(*) FROM (
             SELECT session_id FROM session_messages
               WHERE created_at BETWEEN :start AND :end{scope['session']}
             UNION
             SELECT session_id FROM handoff_records
               WHERE created_at BETWEEN :start AND :end{scope['handoff']}
          ) scoped_sessions) AS total_sessions,
          (SELECT COUNT(*) FROM (
             SELECT user_id FROM session_messages
               WHERE created_at BETWEEN :start AND :end{scope['session']}
             UNION
             SELECT user_id FROM handoff_records
               WHERE created_at BETWEEN :start AND :end{scope['handoff']}
          ) scoped_users) AS active_users
        """,
        params,
    ) or {}
    return row


def ticket_trend(start: str, end: str, me: str = "") -> list[dict[str, Any]]:
    scope = _scopes(me)
    params = _with_me({"start": start, "end": end}, me)
    return connector.query_all(
        f"""
        SELECT DATE(created_at) AS day, COUNT(*) AS count
        FROM tickets
        WHERE created_at BETWEEN :start AND :end{scope['ticket']}
        GROUP BY DATE(created_at)
        ORDER BY day ASC
        """,
        params,
    )


def session_trend(start: str, end: str, me: str = "") -> list[dict[str, Any]]:
    scope = _scopes(me)
    params = _with_me({"start": start, "end": end}, me)
    return connector.query_all(
        f"""
        SELECT DATE(created_at) AS day, COUNT(DISTINCT session_id) AS count
        FROM session_messages
        WHERE created_at BETWEEN :start AND :end{scope['session']}
        GROUP BY DATE(created_at)
        ORDER BY day ASC
        """,
        params,
    )


def handoff_trend(start: str, end: str, me: str = "") -> list[dict[str, Any]]:
    scope = _scopes(me)
    params = _with_me({"start": start, "end": end}, me)
    return connector.query_all(
        f"""
        SELECT DATE(created_at) AS day, COUNT(*) AS count
        FROM handoff_records
        WHERE created_at BETWEEN :start AND :end{scope['handoff']}
        GROUP BY DATE(created_at)
        ORDER BY day ASC
        """,
        params,
    )


def ticket_status_dist(start: str, end: str, me: str = "") -> list[dict[str, Any]]:
    scope = _scopes(me)
    params = _with_me({"start": start, "end": end}, me)
    return connector.query_all(
        f"""
        SELECT status, COUNT(*) AS count
        FROM tickets
        WHERE created_at BETWEEN :start AND :end{scope['ticket']}
        GROUP BY status
        ORDER BY count DESC
        """,
        params,
    )


def ticket_intent_dist(start: str, end: str, me: str = "") -> list[dict[str, Any]]:
    scope = _scopes(me)
    params = _with_me({"start": start, "end": end}, me)
    return connector.query_all(
        f"""
        SELECT intent, COUNT(*) AS count
        FROM tickets
        WHERE created_at BETWEEN :start AND :end{scope['ticket']}
        GROUP BY intent
        ORDER BY count DESC
        """,
        params,
    )


def agent_workload(start: str, end: str, me: str = "",
                   limit: int = 10) -> list[dict[str, Any]]:
    """坐席负载 Top N：区间内接单量 + 已完成量；self 范围只统计本人。"""
    params: dict[str, Any] = {
        "start": start, "end": end, "_limit": max(1, min(int(limit), 50)),
    }
    scope = ""
    if me:
        scope = " AND t.assignee = :me"
        params["me"] = me
    return connector.query_all(
        f"""
        SELECT t.assignee AS agent_id, COUNT(*) AS tickets,
               SUM(CASE WHEN t.status IN ('resolved', 'closed') THEN 1 ELSE 0 END) AS done
        FROM tickets t
        WHERE t.assignee IS NOT NULL AND t.created_at BETWEEN :start AND :end{scope}
        GROUP BY t.assignee
        ORDER BY tickets DESC
        LIMIT :_limit
        """,
        params,
    )


# ---------------------------------------------------------------- 会话
def sessions_page(filters: dict[str, Any], page: int, page_size: int,
                  me: str = "") -> dict[str, Any]:
    where = ["created_at BETWEEN :start AND :end"]
    params: dict[str, Any] = {
        "start": str(filters.get("start") or ""),
        "end": str(filters.get("end") or ""),
    }
    _with_me(params, me)
    if me:
        where.append("session_id IN (SELECT session_id FROM handoff_records WHERE assigned_agent = :me)")
    session_id = str(filters.get("session_id") or "").strip()
    user_id = str(filters.get("user_id") or "").strip()
    agent = str(filters.get("agent") or "").strip()
    if session_id:
        where.append("session_id = :session_id")
        params["session_id"] = session_id
    if user_id:
        where.append("user_id = :user_id")
        params["user_id"] = user_id
    if agent:
        where.append("session_id IN (SELECT session_id FROM handoff_records WHERE assigned_agent = :agent)")
        params["agent"] = agent
    if filters.get("only_handoff"):
        where.append("session_id IN (SELECT session_id FROM handoff_records)")
    clause = " AND ".join(where)
    rows_sql = f"""
        SELECT session_id, user_id, MIN(created_at) AS first_at, MAX(created_at) AS last_at,
               COUNT(*) AS msg_count,
               SUM(CASE WHEN sender_type = 'human' THEN 1 ELSE 0 END) AS human_count,
               SUM(CASE WHEN sender_type = 'user' THEN 1 ELSE 0 END) AS user_count
        FROM session_messages
        WHERE {clause}
        GROUP BY session_id, user_id
        ORDER BY last_at DESC
        LIMIT :_limit OFFSET :_offset
    """
    count_sql = (
        "SELECT COUNT(*) AS total FROM ("
        f"SELECT 1 FROM session_messages WHERE {clause} GROUP BY session_id, user_id"
        ") t"
    )
    return paginate(rows_sql, count_sql, params, page, page_size)


def session_messages(session_id: str, user_id: str, limit: int = 200) -> list[dict[str, Any]]:
    return connector.query_all(
        """
        SELECT id, sender_type, sender_id, content, created_at
        FROM session_messages
        WHERE session_id = :session_id AND user_id = :user_id
        ORDER BY id ASC
        LIMIT :_limit
        """,
        {"session_id": session_id, "user_id": user_id,
         "_limit": max(1, min(int(limit or 200), 500))},
    )


def latest_handoff_of_session(session_id: str) -> dict[str, Any] | None:
    return connector.query_one(
        """
        SELECT handoff_id, session_id, user_id, reason, confidence, queue,
               status, assigned_agent, context_json, created_at
        FROM handoff_records
        WHERE session_id = :session_id
        ORDER BY created_at DESC, id DESC
        LIMIT 1
        """,
        {"session_id": session_id},
    )


# ---------------------------------------------------------------- 工单
def tickets_page(filters: dict[str, Any], page: int, page_size: int,
                 me: str = "") -> dict[str, Any]:
    where = ["created_at BETWEEN :start AND :end"]
    params: dict[str, Any] = {
        "start": str(filters.get("start") or ""),
        "end": str(filters.get("end") or ""),
    }
    _with_me(params, me)
    if me:
        where.append("assignee = :me")
    ticket_no = str(filters.get("ticket_no") or "").strip()
    user_id = str(filters.get("user_id") or "").strip()
    assignee = str(filters.get("assignee") or "").strip()
    status = str(filters.get("status") or "").strip()
    priority = str(filters.get("priority") or "").strip()
    if ticket_no:
        where.append("ticket_no = :ticket_no")
        params["ticket_no"] = ticket_no
    if user_id:
        where.append("user_id = :user_id")
        params["user_id"] = user_id
    if assignee:
        where.append("assignee = :assignee")
        params["assignee"] = assignee
    if status:
        where.append("status = :status")
        params["status"] = status
    if priority:
        where.append("priority = :priority")
        params["priority"] = priority
    clause = " AND ".join(where)
    rows_sql = f"""
        SELECT ticket_id, ticket_no, user_id, session_id, intent, summary,
               priority, status, related_order_id, assignee, created_at, updated_at, closed_at
        FROM tickets
        WHERE {clause}
        ORDER BY created_at DESC, ticket_id DESC
        LIMIT :_limit OFFSET :_offset
    """
    count_sql = f"SELECT COUNT(*) AS total FROM tickets WHERE {clause}"
    return paginate(rows_sql, count_sql, params, page, page_size)


def ticket_events(ticket_id: int) -> list[dict[str, Any]]:
    return connector.query_all(
        """
        SELECT event_type, from_status, to_status, operator, detail, created_at
        FROM ticket_events
        WHERE ticket_id = :ticket_id
        ORDER BY created_at ASC, id ASC
        LIMIT :_limit
        """,
        {"ticket_id": int(ticket_id), "_limit": 200},
    )


# ---------------------------------------------------------------- 转人工
def handoffs_page(filters: dict[str, Any], page: int, page_size: int,
                  me: str = "") -> dict[str, Any]:
    where = ["created_at BETWEEN :start AND :end"]
    params: dict[str, Any] = {
        "start": str(filters.get("start") or ""),
        "end": str(filters.get("end") or ""),
    }
    _with_me(params, me)
    if me:
        where.append("assigned_agent = :me")
    handoff_id = str(filters.get("handoff_id") or "").strip()
    session_id = str(filters.get("session_id") or "").strip()
    user_id = str(filters.get("user_id") or "").strip()
    agent = str(filters.get("agent") or "").strip()
    status = str(filters.get("status") or "").strip()
    if handoff_id:
        where.append("handoff_id = :handoff_id")
        params["handoff_id"] = handoff_id
    if session_id:
        where.append("session_id = :session_id")
        params["session_id"] = session_id
    if user_id:
        where.append("user_id = :user_id")
        params["user_id"] = user_id
    if agent:
        where.append("assigned_agent = :agent")
        params["agent"] = agent
    if status:
        where.append("status = :status")
        params["status"] = status
    clause = " AND ".join(where)
    rows_sql = f"""
        SELECT handoff_id, session_id, user_id, reason, confidence, queue,
               status, assigned_agent, created_at
        FROM handoff_records
        WHERE {clause}
        ORDER BY created_at DESC, id DESC
        LIMIT :_limit OFFSET :_offset
    """
    count_sql = f"SELECT COUNT(*) AS total FROM handoff_records WHERE {clause}"
    return paginate(rows_sql, count_sql, params, page, page_size)


def handoff_detail(handoff_id: str) -> dict[str, Any] | None:
    return connector.query_one(
        """
        SELECT handoff_id, session_id, user_id, reason, confidence, queue,
               status, assigned_agent, context_json, created_at
        FROM handoff_records
        WHERE handoff_id = :handoff_id
        LIMIT 1
        """,
        {"handoff_id": str(handoff_id or "")},
    )


# ---------------------------------------------------------------- 用户
def users_page(filters: dict[str, Any], page: int, page_size: int) -> dict[str, Any]:
    where = ["1 = 1"]
    params: dict[str, Any] = {}
    account = str(filters.get("account") or "").strip()
    user_id = str(filters.get("user_id") or "").strip()
    nickname = str(filters.get("nickname") or "").strip()
    status = str(filters.get("status") or "").strip()
    start = str(filters.get("start") or "").strip()
    end = str(filters.get("end") or "").strip()
    if account:
        where.append("username = :account")
        params["account"] = account
    if user_id:
        try:
            params["user_id"] = int(user_id)
        except ValueError as exc:
            raise ValueError("用户 ID 必须是数字") from exc
        where.append("id = :user_id")
    if nickname:
        where.append("nickname LIKE :nickname")
        params["nickname"] = f"%{nickname}%"
    if status in ("0", "1"):
        where.append("status = :status")
        params["status"] = int(status)
    if start and end:
        where.append("created_at BETWEEN :start AND :end")
        params["start"] = start
        params["end"] = end
    clause = " AND ".join(where)
    rows_sql = f"""
        SELECT {USER_COLUMNS}
        FROM user
        WHERE {clause}
        ORDER BY id DESC
        LIMIT :_limit OFFSET :_offset
    """
    count_sql = f"SELECT COUNT(*) AS total FROM user WHERE {clause}"
    return paginate(rows_sql, count_sql, params, page, page_size)


def user_profile(user_id: str) -> dict[str, Any] | None:
    """只取白名单列；手机号用脱敏后的表达式，密码哈希永不出库。"""
    return connector.query_one(
        """
        SELECT id, username, nickname, gender, age, status, created_at, updated_at,
               CONCAT(LEFT(phone, 3), '****', RIGHT(phone, 4)) AS phone_masked
        FROM user
        WHERE id = :user_id
        LIMIT 1
        """,
        {"user_id": int(user_id)},
    )


def user_last_active(user_id: str) -> str:
    row = connector.query_one(
        """
        SELECT GREATEST(
          COALESCE((SELECT MAX(created_at) FROM session_messages WHERE user_id = :uid), '1970-01-01'),
          COALESCE((SELECT MAX(created_at) FROM handoff_records WHERE user_id = :uid), '1970-01-01'),
          COALESCE((SELECT MAX(created_at) FROM tickets WHERE user_id = :uid), '1970-01-01')
        ) AS last_active
        """,
        {"uid": str(user_id)},
    ) or {}
    value = str(row.get("last_active") or "")
    return "" if value.startswith("1970") else value


def user_sessions_page(user_id: str, limit: int = 20) -> list[dict[str, Any]]:
    return connector.query_all(
        """
        SELECT session_id, user_id, MIN(created_at) AS first_at, MAX(created_at) AS last_at,
               COUNT(*) AS msg_count
        FROM session_messages
        WHERE user_id = :uid
        GROUP BY session_id, user_id
        ORDER BY last_at DESC
        LIMIT :_limit
        """,
        {"uid": str(user_id), "_limit": max(1, min(int(limit), 100))},
    )


def user_tickets(user_id: str, limit: int = 20) -> list[dict[str, Any]]:
    return connector.query_all(
        """
        SELECT ticket_no, intent, status, priority, assignee, created_at
        FROM tickets
        WHERE user_id = :uid
        ORDER BY created_at DESC, ticket_id DESC
        LIMIT :_limit
        """,
        {"uid": str(user_id), "_limit": max(1, min(int(limit), 100))},
    )


def user_handoffs(user_id: str, limit: int = 20) -> list[dict[str, Any]]:
    return connector.query_all(
        """
        SELECT handoff_id, session_id, status, assigned_agent, confidence, created_at
        FROM handoff_records
        WHERE user_id = :uid
        ORDER BY created_at DESC, id DESC
        LIMIT :_limit
        """,
        {"uid": str(user_id), "_limit": max(1, min(int(limit), 100))},
    )


# ---------------------------------------------------------------- 坐席
def agents_list() -> list[dict[str, Any]]:
    return connector.query_all(
        """
        SELECT agent_id, account, display_name, role, status, max_concurrent,
               remark, created_at, updated_at
        FROM agents
        ORDER BY FIELD(role, 'admin', 'supervisor', 'agent'), agent_id
        LIMIT :_limit
        """,
        {"_limit": 500},
    )


def agent_by_id(agent_id: str) -> dict[str, Any] | None:
    return connector.query_one(
        """
        SELECT agent_id, account, display_name, role, status, max_concurrent, remark
        FROM agents
        WHERE agent_id = :agent_id
        LIMIT 1
        """,
        {"agent_id": str(agent_id or "")},
    )


def session_presence() -> list[dict[str, Any]]:
    """坐席工作台的在线口径数据源：未过期服务端会话 + 最近活动时间。"""
    return connector.query_all(
        """
        SELECT user_id AS agent_id, account, role,
               MAX(last_seen_at) AS last_seen_at, MAX(expires_at) AS expires_at
        FROM user_sessions
        WHERE expires_at > NOW() AND role IN ('agent', 'supervisor', 'admin')
        GROUP BY user_id, account, role
        LIMIT :_limit
        """,
        {"_limit": 500},
    )


def agent_busy_counts() -> list[dict[str, Any]]:
    return connector.query_all(
        """
        SELECT assigned_agent AS agent_id, COUNT(*) AS taken
        FROM handoff_records
        WHERE status = 'taken' AND assigned_agent IS NOT NULL
        GROUP BY assigned_agent
        LIMIT :_limit
        """,
        {"_limit": 500},
    )


def agent_performance(start: str, end: str) -> list[dict[str, Any]]:
    return connector.query_all(
        """
        SELECT assignee AS agent_id, COUNT(*) AS tickets,
               SUM(CASE WHEN status IN ('resolved', 'closed') THEN 1 ELSE 0 END) AS done
        FROM tickets
        WHERE assignee IS NOT NULL AND created_at BETWEEN :start AND :end
        GROUP BY assignee
        LIMIT :_limit
        """,
        {"start": start, "end": end, "_limit": 500},
    )


def agent_handoff_history(agent_id: str, limit: int = 50) -> list[dict[str, Any]]:
    return connector.query_all(
        """
        SELECT handoff_id, session_id, user_id, status, confidence, created_at
        FROM handoff_records
        WHERE assigned_agent = :agent_id
        ORDER BY created_at DESC, id DESC
        LIMIT :_limit
        """,
        {"agent_id": str(agent_id), "_limit": max(1, min(int(limit), 200))},
    )


def agent_assign_events(agent_id: str, limit: int = 50) -> list[dict[str, Any]]:
    """工单转派/接单记录：ticket_events 里 event_type='assign' 的流水。"""
    return connector.query_all(
        """
        SELECT e.ticket_id, t.ticket_no, e.operator, e.detail, e.created_at
        FROM ticket_events e
        LEFT JOIN tickets t ON t.ticket_id = e.ticket_id
        WHERE e.event_type = 'assign' AND e.operator = :agent_id
        ORDER BY e.created_at DESC, e.id DESC
        LIMIT :_limit
        """,
        {"agent_id": str(agent_id), "_limit": max(1, min(int(limit), 200))},
    )


# ---------------------------------------------------------------- 操作日志
def audit_page(filters: dict[str, Any], page: int, page_size: int,
               me: str = "") -> dict[str, Any]:
    where = ["created_at BETWEEN :start AND :end"]
    params: dict[str, Any] = {
        "start": str(filters.get("start") or ""),
        "end": str(filters.get("end") or ""),
    }
    if me:
        where.append("operator_account = :me")
        params["me"] = me
    operator = str(filters.get("operator") or "").strip()
    action = str(filters.get("action") or "").strip()
    result = str(filters.get("result") or "").strip()
    if operator:
        where.append("operator_account = :operator")
        params["operator"] = operator
    if action:
        where.append("action = :action")
        params["action"] = action
    if result:
        where.append("result = :result")
        params["result"] = result
    clause = " AND ".join(where)
    rows_sql = f"""
        SELECT id, operator_account, operator_role, operator_agent_id,
               action, target_type, target_id, result, detail, created_at
        FROM admin_audit_logs
        WHERE {clause}
        ORDER BY created_at DESC, id DESC
        LIMIT :_limit OFFSET :_offset
    """
    count_sql = f"SELECT COUNT(*) AS total FROM admin_audit_logs WHERE {clause}"
    return paginate(rows_sql, count_sql, params, page, page_size)


def recent_audit(limit: int = 20) -> list[dict[str, Any]]:
    return connector.query_all(
        """
        SELECT operator_account, operator_role, action, target_type, target_id, result, created_at
        FROM admin_audit_logs
        ORDER BY created_at DESC, id DESC
        LIMIT :_limit
        """,
        {"_limit": max(1, min(int(limit), 100))},
    )


# ---------------------------------------------------------------- 系统运行信息
def db_probe() -> dict[str, Any]:
    return connector.query_one(
        "SELECT DATABASE() AS db_name, VERSION() AS db_version, NOW() AS db_time"
    ) or {}


def table_counts(tables: Iterable[str] = SYSTEM_TABLES) -> list[dict[str, Any]]:
    """表行数：表名必须过白名单正则，逐个 COUNT，避免 information_schema 的估算误差。"""
    rows: list[dict[str, Any]] = []
    for table in tables:
        if not _IDENT_RE.fullmatch(str(table)):
            rows.append({"表名": str(table), "行数": -1})
            continue
        try:
            row = connector.query_one(f"SELECT COUNT(*) AS total FROM {table}") or {}
            rows.append({"表名": table, "行数": int(row.get("total") or 0)})
        except Exception:  # noqa: BLE001 - 缺表时展示为「不可读」，不阻塞整页
            rows.append({"表名": table, "行数": -1})
    return rows


def parse_dt(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None