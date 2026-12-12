"""后台业务服务层：页面层唯一允许调用的入口。

每个方法都遵循同一个顺序
    1. permissions.require(action) —— 服务端鉴权，越权抛 AuthError（不依赖菜单隐藏）
    2. 按 data_scope 注入归属过滤 —— 普通坐席只看本人经手的数据
    3. 走 admin.repo 的参数化查询 / connector.transaction()
    4. 写操作在同事务内落 admin_audit_logs，审计文本先脱敏再截断

这里不 import streamlit，可以被离线单测直接调用。
"""

from __future__ import annotations

import os
import time
from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import text

from admin import permissions, repo
from mysql.mysql_connector import connector
from utils import auth, model_switch
from utils.auth import AuthError, Principal
from utils.labels import ROLE_CN
from utils.logger_handler import get_logger
from utils.redact import mask_account, scrub_text

logger = get_logger("admin")

ONLINE_WINDOW_MINUTES = 15
AGENT_ROLE_VALUES = ("agent", "supervisor", "admin")
AGENT_STATUS_VALUES = ("active", "disabled")
AUDIT_ACTIONS = (
    permissions.MANAGE_AGENT_STATUS,
    permissions.ASSIGN_ROLE,
    permissions.REASSIGN_HANDOFF,
    permissions.REASSIGN_TICKET,
    permissions.SWITCH_CHAT_PROVIDER,
)


# ---------------------------------------------------------------- 内部工具
def _scope_agent(principal: Principal) -> str:
    """全量范围返回空串；self 范围返回本人工号（交给 repo 注入归属条件）。"""
    return "" if permissions.data_scope(principal) == "all" else principal.agent_id


def _detail(value: Any, limit: int = 500) -> str:
    """审计/日志里的自由文本：先按手机号邮箱脱敏，再截断。"""
    return scrub_text(value, limit=limit)


def _write_audit(principal: Principal, action: str, target_type: str, target_id: str,
                 result: str = "ok", detail: Any = "") -> None:
    """独立事务写审计（用于校验失败这类没有业务事务的场景）。"""
    connector.insert(
        """
        INSERT INTO admin_audit_logs
            (operator_account, operator_role, operator_agent_id, action,
             target_type, target_id, result, detail, created_at)
        VALUES
            (:account, :role, :agent_id, :action, :target_type, :target_id, :result, :detail, NOW())
        """,
        {
            "account": principal.account,
            "role": principal.role,
            "agent_id": principal.agent_id or None,
            "action": action,
            "target_type": target_type,
            "target_id": str(target_id or "")[:64],
            "result": result,
            "detail": _detail(detail),
        },
    )


def _audit_in_tx(conn: Any, principal: Principal, action: str, target_type: str,
                 target_id: str, detail: Any = "") -> None:
    conn.execute(
        text(
            """
            INSERT INTO admin_audit_logs
                (operator_account, operator_role, operator_agent_id, action,
                 target_type, target_id, result, detail, created_at)
            VALUES
                (:account, :role, :agent_id, :action, :target_type, :target_id, 'ok', :detail, NOW())
            """
        ),
        {
            "account": principal.account,
            "role": principal.role,
            "agent_id": principal.agent_id or None,
            "action": action,
            "target_type": target_type,
            "target_id": str(target_id or "")[:64],
            "detail": _detail(detail),
        },
    )
    logger.info("[admin] 审计 action=%s target=%s:%s operator=%s",
                action, target_type, target_id, principal.account)


def _revoke_sessions_in_tx(conn: Any, target: dict[str, Any]) -> int:
    """停用/降级账号时撤销其全部服务端会话，让其他进程也不再接受旧短码。

    只删 user_sessions，不碰业务数据；与 agents 更新在同一事务里提交，避免
    「档案已禁用但旧令牌还能用」的窗口。客户会话的 user_id 是业务用户主键，
    因此只在有 agent_id 时才附带 user_id 条件。
    """
    account = str(target.get("account") or "").strip()
    agent_id = str(target.get("agent_id") or "").strip()
    conditions = []
    params: dict[str, Any] = {}
    if account:
        conditions.append("account = :account")
        params["account"] = account
    if agent_id:
        conditions.append("user_id = :agent_id")
        params["agent_id"] = agent_id
    if not conditions:
        return 0
    return int(conn.execute(
        text("DELETE FROM user_sessions WHERE " + " OR ".join(conditions)),
        params,
    ).rowcount)


# ---------------------------------------------------------------- 坐席档案
def bootstrap_agents_from_config() -> int:
    """把 config/auth.yml 里的坐席类账号补录进 agents。

    只插入缺失行、绝不覆盖已有 status/role：否则后台刚禁用的账号会在下次
    打开页面时被配置重新「激活」。返回本次新增行数。
    """
    permissions.require(permissions.VIEW_AGENTS)
    inserted = 0
    for item in auth.accounts():
        role = str(item.get("role") or "").strip()
        account = str(item.get("account") or "").strip()
        agent_id = str(item.get("agent_id") or "").strip()
        if role not in AGENT_ROLE_VALUES or not account or not agent_id:
            continue
        inserted += connector.execute(
            """
            INSERT INTO agents (agent_id, account, display_name, role, status)
            VALUES (:agent_id, :account, :display_name, :role, 'active')
            ON DUPLICATE KEY UPDATE agent_id = agent_id
            """,
            {
                "agent_id": agent_id,
                "account": account,
                "display_name": str(item.get("display_name") or account)[:64],
                "role": role,
            },
        )
    if inserted:
        logger.info("[admin] 从配置补录坐席档案 %d 个", inserted)
    return inserted


def agents_overview(start: str, end: str) -> list[dict[str, Any]]:
    """坐席列表：启用状态 + 在线状态 + 当前接待量 + 区间内处理量。"""
    permissions.require(permissions.VIEW_AGENTS)
    agents = repo.agents_list()
    presence = {str(row.get("agent_id") or ""): row for row in repo.session_presence()}
    busy = {str(row.get("agent_id") or ""): int(row.get("taken") or 0)
            for row in repo.agent_busy_counts()}
    perf = {str(row.get("agent_id") or ""): row for row in repo.agent_performance(start, end)}
    now = datetime.now()
    rows: list[dict[str, Any]] = []
    for agent in agents:
        agent_id = str(agent.get("agent_id") or "")
        seen = repo.parse_dt((presence.get(agent_id) or {}).get("last_seen_at"))
        if seen and now - seen <= timedelta(minutes=ONLINE_WINDOW_MINUTES):
            online = "在线"
        else:
            online = "离线"
        taken = busy.get(agent_id, 0)
        limit = int(agent.get("max_concurrent") or 5)
        if taken <= 0:
            work_state = "空闲"
        elif taken >= limit:
            work_state = "满载"
        else:
            work_state = "接待中"
        stats = perf.get(agent_id) or {}
        rows.append({
            "工号": agent_id,
            "账号": mask_account(agent.get("account")),
            "姓名": agent.get("display_name"),
            "角色": ROLE_CN.get(str(agent.get("role") or ""), agent.get("role")),
            "启用状态": "启用" if agent.get("status") == "active" else "禁用",
            "在线状态": online,
            "接待状态": work_state,
            "当前接待量": f"{taken}/{limit}",
            "区间工单量": int(stats.get("tickets") or 0),
            "区间完成量": int(stats.get("done") or 0),
            "最近活跃": (presence.get(agent_id) or {}).get("last_seen_at") or "-",
        })
    return rows


def agent_accounts() -> list[dict[str, Any]]:
    """账号下拉框数据：工号 + 账号 + 角色 + 状态（不含任何口令）。"""
    permissions.require(permissions.VIEW_AGENTS)
    return [
        {
            "agent_id": str(row.get("agent_id") or ""),
            "account": str(row.get("account") or ""),
            "display_name": str(row.get("display_name") or ""),
            "role": str(row.get("role") or ""),
            "status": str(row.get("status") or ""),
        }
        for row in repo.agents_list()
    ]


def agent_detail(agent_id: str) -> dict[str, Any]:
    permissions.require(permissions.VIEW_AGENTS)
    agent = repo.agent_by_id(agent_id)
    if not agent:
        raise ValueError("坐席不存在")
    return {
        "agent": agent,
        "handoffs": repo.agent_handoff_history(agent_id),
        "assign_events": repo.agent_assign_events(agent_id),
    }


def set_agent_status(agent_id: str, status: str, reason: str = "") -> None:
    """启用/禁用账号：仅管理员；禁止停用当前登录账号，避免把自己锁在门外。"""
    principal = permissions.require(permissions.MANAGE_AGENT_STATUS)
    status = str(status or "").strip().lower()
    if status not in AGENT_STATUS_VALUES:
        raise ValueError("非法的账号状态")
    target = repo.agent_by_id(agent_id)
    if not target:
        raise ValueError("坐席不存在")
    if status == "disabled" and target.get("account") == principal.account:
        _write_audit(principal, permissions.MANAGE_AGENT_STATUS, "agent", agent_id,
                     "denied", "尝试停用当前登录账号")
        raise AuthError("FORBIDDEN", "不能停用当前登录账号")
    with connector.transaction() as conn:
        affected = conn.execute(
            text("UPDATE agents SET status = :status, updated_at = NOW() WHERE agent_id = :agent_id"),
            {"status": status, "agent_id": str(agent_id)},
        ).rowcount
        if not affected:
            raise ValueError("坐席不存在")
        revoked = _revoke_sessions_in_tx(conn, target) if status == "disabled" else 0
        _audit_in_tx(
            conn, principal, permissions.MANAGE_AGENT_STATUS, "agent", agent_id,
            f"{target.get('status')} -> {status}; {reason}".strip(),
        )
    logger.info("[admin] 账号状态变更 agent=%s status=%s by=%s revoked=%d",
                agent_id, status, principal.account, revoked)


def assign_role(agent_id: str, role: str, reason: str = "") -> None:
    """角色分配：仅管理员；不允许改自己的角色，避免权限自锁。"""
    principal = permissions.require(permissions.ASSIGN_ROLE)
    role = str(role or "").strip()
    if role not in AGENT_ROLE_VALUES:
        raise ValueError("非法的角色")
    target = repo.agent_by_id(agent_id)
    if not target:
        raise ValueError("坐席不存在")
    if target.get("account") == principal.account:
        _write_audit(principal, permissions.ASSIGN_ROLE, "agent", agent_id,
                     "denied", "尝试修改当前登录账号的角色")
        raise AuthError("FORBIDDEN", "不能修改当前登录账号的角色")
    with connector.transaction() as conn:
        affected = conn.execute(
            text("UPDATE agents SET role = :role, updated_at = NOW() WHERE agent_id = :agent_id"),
            {"role": role, "agent_id": str(agent_id)},
        ).rowcount
        if not affected:
            raise ValueError("坐席不存在")
        # 角色变化（含降级）后旧令牌的角色声明已不可信，统一撤销现有会话
        revoked = _revoke_sessions_in_tx(conn, target) if target.get("role") != role else 0
        _audit_in_tx(
            conn, principal, permissions.ASSIGN_ROLE, "agent", agent_id,
            f"{target.get('role')} -> {role}; {reason}".strip(),
        )
    logger.info("[admin] 角色分配 agent=%s role=%s by=%s revoked=%d",
                agent_id, role, principal.account, revoked)


# ---------------------------------------------------------------- 会话 / 工单转派
def reassign_handoff(handoff_id: str, target_agent: str, reason: str = "") -> None:
    """会话转派：管理员与主管可用；目标坐席必须是启用状态。"""
    principal = permissions.require(permissions.REASSIGN_HANDOFF)
    target_agent = str(target_agent or "").strip()
    if not target_agent:
        raise ValueError("请填写目标坐席工号")
    target = repo.agent_by_id(target_agent)
    if not target:
        raise ValueError("目标坐席不存在")
    if target.get("status") != "active":
        raise ValueError("目标坐席已被停用")
    with connector.transaction() as conn:
        affected = conn.execute(
            text(
                """
                UPDATE handoff_records
                SET assigned_agent = :target
                WHERE handoff_id = :handoff_id AND status IN ('queued', 'taken')
                """
            ),
            {"target": target_agent, "handoff_id": str(handoff_id)},
        ).rowcount
        if not affected:
            raise ValueError("会话不存在或已结束，无法转派")
        _audit_in_tx(conn, principal, permissions.REASSIGN_HANDOFF, "handoff",
                     handoff_id, f"转派给 {target_agent}; {reason}".strip())
    logger.info("[admin] 会话转派 handoff=%s target=%s by=%s",
                handoff_id, target_agent, principal.account)


def reassign_ticket(ticket_id: int, target_agent: str, reason: str = "") -> None:
    """工单转派：沿用坐席台既有规则（仅管理员），这里只补审计。"""
    principal = permissions.require(permissions.REASSIGN_TICKET)
    target_agent = str(target_agent or "").strip()
    if not target_agent:
        raise ValueError("请填写目标坐席工号")
    target = repo.agent_by_id(target_agent)
    if not target or target.get("status") != "active":
        raise ValueError("目标坐席不存在或已被停用")
    from service_app import _reassign_ticket  # 延迟导入：复用既有工单状态规则

    _reassign_ticket(int(ticket_id), principal.agent_id, target_agent, reason)
    _write_audit(principal, permissions.REASSIGN_TICKET, "ticket", str(ticket_id),
                 "ok", f"转派给 {target_agent}; {reason}".strip())


# ---------------------------------------------------------------- 数据看板
def dashboard(start: str, end: str) -> dict[str, Any]:
    principal = permissions.require(permissions.VIEW_DASHBOARD)
    me = _scope_agent(principal)
    totals = repo.dashboard_overview(start, end, me)
    total_sessions = int(totals.get("total_sessions") or 0)
    handoff_sessions = int(totals.get("handoff_sessions") or 0)
    total_tickets = int(totals.get("total_tickets") or 0)
    done_tickets = int(totals.get("done_tickets") or 0)
    # 干预率按「会话」去重：同一会话多次转人工只算一次，避免出现 >100% 的指标
    intervention = (handoff_sessions / total_sessions * 100) if total_sessions else 0.0
    rates = {
        "intervention": min(100.0, intervention),
        "completion": (done_tickets / total_tickets * 100) if total_tickets else 0.0,
        "handoff_sessions": handoff_sessions,
    }
    return {
        "totals": totals,
        "rates": rates,
        "ticket_trend": repo.ticket_trend(start, end, me),
        "session_trend": repo.session_trend(start, end, me),
        "handoff_trend": repo.handoff_trend(start, end, me),
        "ticket_status": repo.ticket_status_dist(start, end, me),
        "ticket_intent": repo.ticket_intent_dist(start, end, me),
        "agent_workload": repo.agent_workload(start, end, me),
    }


def dashboard_tickets(start: str, end: str, limit: int = 500) -> list[dict[str, Any]]:
    """看板 CSV 导出用：区间内工单明细（仍受数据范围限制与条数上限）。"""
    principal = permissions.require(permissions.EXPORT_CSV)
    page = repo.tickets_page(
        {"start": start, "end": end}, 1, min(max(1, int(limit)), repo.MAX_PAGE_SIZE),
        _scope_agent(principal),
    )
    return page["rows"]


# ---------------------------------------------------------------- 后台信息查询
def sessions(filters: dict[str, Any], page: int, page_size: int) -> dict[str, Any]:
    principal = permissions.require(permissions.QUERY_RECORDS)
    return repo.sessions_page(filters, page, page_size, _scope_agent(principal))


def session_detail(session_id: str, user_id: str) -> dict[str, Any]:
    permissions.require(permissions.QUERY_RECORDS)
    session_id = str(session_id or "").strip()
    user_id = str(user_id or "").strip()
    if not session_id or not user_id:
        raise ValueError("缺少会话 ID 或用户 ID")
    return {
        "messages": repo.session_messages(session_id, user_id),
        "handoff": repo.latest_handoff_of_session(session_id),
    }


def tickets(filters: dict[str, Any], page: int, page_size: int) -> dict[str, Any]:
    principal = permissions.require(permissions.QUERY_RECORDS)
    return repo.tickets_page(filters, page, page_size, _scope_agent(principal))


def ticket_detail(ticket_id: int) -> list[dict[str, Any]]:
    permissions.require(permissions.QUERY_RECORDS)
    return repo.ticket_events(int(ticket_id))


def handoffs(filters: dict[str, Any], page: int, page_size: int) -> dict[str, Any]:
    principal = permissions.require(permissions.QUERY_RECORDS)
    return repo.handoffs_page(filters, page, page_size, _scope_agent(principal))


def handoff_detail(handoff_id: str) -> dict[str, Any]:
    permissions.require(permissions.QUERY_RECORDS)
    row = repo.handoff_detail(handoff_id)
    if not row:
        raise ValueError("转人工记录不存在")
    return row


def system_info() -> dict[str, Any]:
    permissions.require(permissions.VIEW_SYSTEM_INFO)
    probe = repo.db_probe()
    accounts = auth.accounts()
    customer_accounts = sum(
        1 for item in accounts
        if str(item.get("role") or "").strip() == "customer"
    )
    agent_accounts = sum(
        1 for item in accounts
        if str(item.get("role") or "").strip() in auth.AGENT_ROLES
    )
    return {
        "probe": probe,
        "tables": repo.table_counts(),
        "session_ttl_hours": auth.session_ttl_hours(),
        "configured_accounts": len(accounts),
        "customer_accounts": customer_accounts,
        "agent_accounts": agent_accounts,
    }


def system_self_check() -> dict[str, Any]:
    """从后台主动探测 API 健康与当前模型配置，不写业务库。"""
    permissions.require(permissions.VIEW_SYSTEM_INFO)
    base_url = str(
        os.environ.get("CS_API_BASE_URL") or "http://127.0.0.1:8000"
    ).rstrip("/")
    started = time.perf_counter()
    result: dict[str, Any] = {
        "base_url": base_url,
        "http_status": 0,
        "elapsed_ms": 0.0,
        "health": {},
        "error": "",
    }
    try:
        response = httpx.get(f"{base_url}/api/health", timeout=8.0)
        result["http_status"] = int(response.status_code)
        payload = response.json()
        result["health"] = payload if isinstance(payload, dict) else {}
    except Exception as exc:  # noqa: BLE001 - 自检失败是可读结果，不抛到页面外
        result["error"] = _detail(f"{type(exc).__name__}: {exc}", limit=300)
    result["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)

    model: dict[str, str] = {}
    try:
        conf = model_switch.read_config()
        provider = model_switch.configured_provider(conf)
        section = {} if provider == "dashscope" else dict(conf.get(provider) or {})
        model = {
            "configured_provider": provider,
            "configured_model": str(
                conf.get("chat_model") if provider == "dashscope"
                else section.get("chat_model")
            ),
            **model_switch.loaded_snapshot(),
        }
    except Exception as exc:  # noqa: BLE001 - 模型配置错误同样以可读结果返回
        model = {"error": _detail(exc, limit=200)}
    result["model"] = model
    return result


# ---------------------------------------------------------------- 模型提供方（仅控制端）
def chat_provider_control() -> dict[str, Any]:
    """控制端下拉数据：可用项 + 配置文件当前值 + 本进程已加载值。

    「已加载值」取导入期快照（utils.config_hanlder.model_conf）：“配置文件”是磁盘上
    的最新值，两者不一致说明改过配置但进程未重启，页面据此提示需重启才生效。
    """
    permissions.require(permissions.SWITCH_CHAT_PROVIDER)
    options = model_switch.provider_options()
    configured, config_error = "", ""
    try:
        configured = model_switch.configured_provider()
    except (RuntimeError, ValueError) as exc:
        config_error = _detail(exc, limit=200)
    current = next((item for item in options if item["provider"] == configured), None)
    return {
        "options": options,
        "configured": configured,
        "configured_model": str((current or {}).get("model") or ""),
        "loaded": model_switch.loaded_snapshot(),
        "config_error": config_error,
    }


def switch_chat_provider(provider: str, reason: str = "") -> dict[str, Any]:
    """切换当前生效的模型提供方：探活 -> 原子写回 config/model.yml -> 审计。

    生效范围：只改配置文件。四个模型单例都在各自进程的导入期构造，且 agent / RAG /
    中间件都是 `from model.model_factory import chat_model` 的绑定引用，所以会话进程
    必须重启后才会用新 provider；这里不重建单例，也就不存在新旧单例混用。

    失败处理：探活不通过则文件不动、保留原 provider，并记一条 result=failed 的审计；
    审计写不进去则回滚配置，保证「无审计不生效」。
    """
    principal = permissions.require(permissions.SWITCH_CHAT_PROVIDER)
    with model_switch.SWITCH_LOCK:
        option = model_switch.require_option(provider)
        target = str(option["provider"])
        previous = model_switch.configured_provider()
        if target == previous:
            raise ValueError(f"当前已是 {option['label']}（{option['model']}），无需切换")
        try:
            probe = model_switch.probe_provider(target)
        except RuntimeError as exc:
            message = _detail(exc, limit=300)
            _write_audit(principal, permissions.SWITCH_CHAT_PROVIDER, "chat_provider", target,
                         "failed", f"{previous} -> {target}; {message}")
            raise RuntimeError(f"连通性校验失败，已保留 {previous}：{message}") from exc
        detail = f"{previous} -> {target}; model={option['model']}; {reason}".strip()
        previous_text = model_switch.write_provider(target)
        try:
            _write_audit(principal, permissions.SWITCH_CHAT_PROVIDER, "chat_provider", target,
                         "ok", detail)
        except Exception:
            model_switch.restore_text(previous_text)
            logger.error("[admin] 模型提供方切换审计写入失败，已回滚配置 provider=%s", target)
            raise
    logger.info("[admin] 模型提供方切换 %s -> %s model=%s by=%s",
                previous, target, option["model"], principal.account)
    return {
        "from": previous,
        "to": target,
        "model": str(option["model"]),
        "elapsed_ms": probe["elapsed_ms"],
        "restart_required": True,
    }


# ---------------------------------------------------------------- 用户查询
def users(filters: dict[str, Any], page: int, page_size: int) -> dict[str, Any]:
    permissions.require(permissions.QUERY_USERS)
    return repo.users_page(filters, page, page_size)


def user_detail(user_id: str) -> dict[str, Any]:
    permissions.require(permissions.QUERY_USERS)
    profile = repo.user_profile(user_id)
    if not profile:
        raise ValueError("用户不存在")
    return {
        "profile": profile,
        "last_active": repo.user_last_active(user_id),
        "sessions": repo.user_sessions_page(user_id),
        "tickets": repo.user_tickets(user_id),
        "handoffs": repo.user_handoffs(user_id),
    }


# ---------------------------------------------------------------- 操作日志
def audit_logs(filters: dict[str, Any], page: int, page_size: int) -> dict[str, Any]:
    """管理员看全量；主管只看自己产生的审计记录（数据范围在服务端收敛）。"""
    principal = permissions.require(permissions.VIEW_AUDIT)
    me = principal.account if principal.role != "admin" else ""
    return repo.audit_page(filters, page, page_size, me)


def recent_audits(limit: int = 20) -> list[dict[str, Any]]:
    """最近审计与 audit_logs 使用同一数据范围：主管只读自己的记录。"""
    principal = permissions.require(permissions.VIEW_AUDIT)
    me = principal.account if principal.role != "admin" else ""
    result = repo.audit_page(
        {
            "start": "1970-01-01 00:00:00",
            "end": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        },
        1,
        max(1, min(int(limit), 100)),
        me,
    )
    return result["rows"]
