"""人工坐席工作台（Streamlit）

启动（项目根目录，conda venv 环境）：
    conda run -n venv python -m streamlit run service_app.py --server.port 8502

页面职责：
    待接管队列：查看 AI 交接上下文、接管会话、与用户实时对话、结束会话。
    工单管理：筛选工单、查看流转 trace、接单/转派/备注/状态回滚。
    数据看板：人工干预率、任务完成率、队列与工单分布，支持 CSV 导出。
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import datetime
from typing import Any

import pandas as pd
import streamlit as st
from sqlalchemy import text

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from admin import permissions as admin_permissions  # noqa: E402
from agent.tools.agent_tools import ticket_scope, update_ticket_status_impl  # noqa: E402
from mysql.mysql_connector import connector  # noqa: E402
from utils import auth  # noqa: E402
from utils.auth import AuthError, Principal  # noqa: E402
from utils.csv_export import csv_safe_value  # noqa: E402
from utils.labels import (  # noqa: E402
    EVENT_CN,
    HANDOFF_STATUS_CN,
    INTENT_CN,
    PRIORITY_CN,
    STATUS_CN,
    sender_label,
)
from utils.logger_handler import get_logger  # noqa: E402
from utils.login_throttle import get_login_throttle, login_key  # noqa: E402
from utils.public_errors import public_detail, public_error  # noqa: E402
from utils.redact import scrub_text  # noqa: E402
from utils.safe_render import safe_md  # noqa: E402
from utils.session_store import SessionStore, to_chat_message  # noqa: E402

logger = get_logger("service")
session_store = SessionStore(connector)
login_throttle = get_login_throttle()

TICKET_ACTIONS = {
    "new": ("processing", "closed"),
    "processing": ("resolved", "closed"),
    "resolved": ("processing", "closed"),
    "closed": (),
}
ACTION_LABEL = {
    "processing": "开始处理 / 重新打开",
    "resolved": "标记已解决",
    "closed": "关闭工单",
}
PAGE_OPTIONS = ("待接管队列", "工单管理", "数据看板")
HANDOFF_FILTERS = ("queued", "taken", "closed")
TICKET_FILTER_DEFAULTS = {
    "status": "",
    "priority": "",
    "user_id": "",
    "keyword": "",
}


# ---------------------------------------------------------------- 异常对外口径
def _admin_debug_enabled() -> bool:
    """错误详情只对管理员且显式打开调试开关时展示（与 app.py 一致）。"""
    principal = auth.current_principal()
    return bool(
        principal
        and principal.role == "admin"
        and st.session_state.get("debug")
    )


def _render_exception_detail(exc: BaseException) -> None:
    if not _admin_debug_enabled():
        return
    with st.expander("管理员排查信息", expanded=False):
        st.code(public_detail(exc), language="text")


def _show_error(prefix: str, exc: BaseException) -> None:
    """固定话术 + 错误码；异常原文只进日志（管理员 debug 例外）。"""
    st.error(f"{prefix}，错误码 {public_error(exc)}")
    _render_exception_detail(exc)


def _error_notice(prefix: str, exc: BaseException) -> str:
    """回调里跨 rerun 的失败提示：同样只保留固定话术 + 错误码。"""
    return f"{prefix}，错误码 {public_error(exc)}"


def parse_context(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    try:
        parsed = json.loads(str(value))
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def allowed_ticket_actions(status: str) -> list[str]:
    return list(TICKET_ACTIONS.get(str(status or "").lower(), ()))


def handoff_wait_minutes(created_at: Any, now: datetime | None = None) -> int:
    if not created_at:
        return 0
    try:
        created = datetime.fromisoformat(str(created_at))
    except (TypeError, ValueError):
        return 0
    seconds = ((now or datetime.now()) - created).total_seconds()
    return max(0, int(seconds // 60))


def _principal_from_session_row(row: dict[str, Any]) -> Principal | None:
    """把 user_sessions 行还原成坐席 Principal，并以 agents 当前状态/角色为准。

    停用账号直接返回 None（调用方撤销短码）；角色被后台调整时使用新角色，
    避免旧 URL 短码继续保留降级前的高权限。
    """
    account = str(row.get("account") or "").strip()
    role = str(row.get("role") or "").strip()
    agent_id = str(row.get("user_id") or "").strip()
    if not account or role not in auth.AGENT_ROLES:
        return None
    profile = auth.account_profile(account)
    # 与登录页一致：agents 档案优先，其次 auth.yml，最后退回账号名
    display_name = str((profile or {}).get("display_name") or "").strip()
    if not display_name:
        display_name = auth.display_name_for(account) or account
    if profile is not None:
        if str(profile.get("status") or "active").strip().lower() != "active":
            return None
        profile_role = str(profile.get("role") or "").strip()
        if profile_role in auth.AGENT_ROLES:
            role = profile_role
        elif profile_role:
            return None
        if profile.get("agent_id"):
            agent_id = str(profile["agent_id"]).strip()
    if role not in auth.AGENT_ROLES or not agent_id:
        return None
    return Principal(
        account=account,
        role=role,
        display_name=display_name or account,
        agent_id=agent_id,
    )


def _principal() -> Principal:
    """坐席台所有读写的唯一身份来源；未登录/角色不符直接抛 AuthError。

    每次请求都回查 agents.status/role：后台停用或降级账号后，已登录页面
    的下一次操作立即生效，而不是等 12h 登录令牌过期。
    """
    principal = auth.require_role(*auth.AGENT_ROLES)
    profile = auth.account_profile(principal.account)
    if profile is None:
        # 老库没有 agents 表/数据库临时不可用时，沿用登录态（与后台一致）
        return principal
    if str(profile.get("status") or "active").strip().lower() != "active":
        auth.clear_principal()
        raise AuthError("ACCOUNT_DISABLED", "账号已被停用，请重新登录")

    role = str(profile.get("role") or "").strip()
    if role not in auth.AGENT_ROLES:
        if role:
            auth.clear_principal()
            raise AuthError("FORBIDDEN", "当前账号已没有坐席权限")
        role = principal.role
    agent_id = str(profile.get("agent_id") or principal.agent_id).strip()
    display_name = str(profile.get("display_name") or principal.display_name)
    if (role, agent_id, display_name) != (
            principal.role, principal.agent_id, principal.display_name):
        principal = Principal(
            account=principal.account,
            role=role,
            display_name=display_name,
            agent_id=agent_id,
        )
        auth.bind_principal(principal)
    return principal


def _agent_id() -> str:
    return _principal().agent_id


def _assert_declared_agent(principal: Principal, agent_id: Any) -> str:
    """调用方传入的工号只能「自证」，不能冒用；操作人一律取服务端身份。"""
    declared = str(agent_id or "").strip()
    if declared and declared != principal.agent_id:
        raise AuthError("FORBIDDEN", "不允许冒用其他坐席工号")
    return principal.agent_id


def _assert_ticket_scope(ticket_id: int, principal: Principal) -> dict[str, Any]:
    """工单归属校验：坐席只能操作未分配或已分配给自己的工单。"""
    ticket = connector.query_one(
        "SELECT ticket_id, assignee FROM tickets WHERE ticket_id = :ticket_id LIMIT 1",
        {"ticket_id": int(ticket_id)},
    )
    if not ticket:
        raise ValueError("工单不存在")
    if principal.role != "admin":
        assignee = str(ticket.get("assignee") or "")
        if assignee and assignee != principal.agent_id:
            raise AuthError("FORBIDDEN", "该工单已分配给其他坐席")
    return ticket


def _clean_agent_id(value: Any) -> str:
    agent_id = str(value or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", agent_id):
        raise ValueError("坐席工号只能包含字母、数字、下划线和短横线")
    return agent_id


def _drop_url_token() -> None:
    """清除 URL 里的兼容短码：登录令牌只保留在 session_state。"""
    try:
        del st.query_params[auth.SESSION_PARAM]
    except Exception:  # noqa: BLE001 - 参数本来就不存在或后端不支持删除
        pass


def _restore_principal_from_url() -> None:
    """兼容读取旧链接里的 ?s=，读到后立即从 URL 删除；刷新需重新登录。

    A12：``user_sessions.role`` 是登录那一刻的快照，后台停用账号或改角色后
    最长要等 12h TTL 才失效。恢复时必须再查一次 ``agents`` 档案（auth 层已
    提供 ``account_profile``），停用账号直接拒绝，角色/工号/展示名以档案为准。
    """
    token = str(st.query_params.get(auth.SESSION_PARAM) or "").strip()
    if not token:
        return
    # 先删除 URL 参数：即使后续 DB 异常/短码无效，也不会把令牌留在地址栏。
    _drop_url_token()
    if auth.current_principal() is not None:
        return
    try:
        row = session_store.resolve_session(token)
    except Exception:  # noqa: BLE001 - DB 抖动时回登录门，不让整页抛栈
        logger.exception("[service] 恢复登录会话失败")
        st.session_state.service_auth_notice = "暂时无法恢复登录状态，请重新登录。"
        return
    if not row:
        return
    principal = _principal_from_session_row(row)
    if principal is None:
        # 账号已停用/已失去坐席权限：撤销短码并回到登录页
        try:
            session_store.revoke_session(token)
        except Exception:  # noqa: BLE001 - 撤销失败不影响拒绝登录
            logger.warning("[service] 撤销失效会话失败")
        st.session_state.service_auth_notice = "账号已被停用，请联系管理员。"
        return
    auth.bind_principal(principal)
    st.session_state.service_session_token = token


def _valid_ticket_filters(value: Any) -> dict[str, str] | None:
    """校验持久化的工单筛选结构；非法值返回 None，调用方保留默认。"""
    if not isinstance(value, dict):
        return None
    status = str(value.get("status") or "")
    priority = str(value.get("priority") or "")
    if status not in ("", *STATUS_CN) or priority not in ("", *PRIORITY_CN):
        return None
    return {
        "status": status,
        "priority": priority,
        "user_id": str(value.get("user_id") or "")[:64],
        "keyword": str(value.get("keyword") or "")[:200],
    }


def _apply_saved_ui_state(saved: dict[str, Any]) -> None:
    """把服务端保存的页面状态写回 session_state；必须在任何 widget 之前调用。"""
    if not isinstance(saved, dict):
        return
    page = saved.get("service_page")
    if page in PAGE_OPTIONS:
        st.session_state["service_page"] = page
    handoff_filter = saved.get("handoff_filter")
    if handoff_filter in HANDOFF_FILTERS:
        st.session_state["handoff_filter"] = handoff_filter
    greeting = saved.get("handoff_send_greeting")
    if isinstance(greeting, bool):
        st.session_state["handoff_send_greeting"] = greeting
    filters = _valid_ticket_filters(saved.get("ticket_filters"))
    if filters is not None:
        st.session_state["ticket_filters"] = filters
    for key in ("selected_handoff_id", "selected_ticket_id"):
        value = saved.get(key)
        if value not in (None, ""):
            st.session_state[key] = value


def _ui_state_snapshot() -> dict[str, Any]:
    return {
        "service_page": st.session_state.get("service_page"),
        "handoff_filter": st.session_state.get("handoff_filter"),
        "handoff_send_greeting": bool(
            st.session_state.get("handoff_send_greeting", True)),
        "ticket_filters": dict(st.session_state.get("ticket_filters")
                               or TICKET_FILTER_DEFAULTS),
        "selected_handoff_id": st.session_state.get("selected_handoff_id"),
        "selected_ticket_id": st.session_state.get("selected_ticket_id"),
    }


def _persist_ui_state() -> None:
    """页面/筛选变化时写回服务端，F5 后由 _init_state 恢复。"""
    token = str(st.session_state.get("service_session_token") or "")
    if not token:
        return
    state = _ui_state_snapshot()
    if st.session_state.get("_ui_state_saved") == state:
        return
    try:
        session_store.save_ui_state(token, state)
    except Exception:  # noqa: BLE001 - 状态保存失败不阻断工作台
        logger.warning("[service] 页面状态保存失败 token=%s", token[:8])
        return
    st.session_state["_ui_state_saved"] = state


def _on_handoff_select_change() -> None:
    st.session_state["selected_handoff_id"] = st.session_state.get("handoff_select")
    _persist_ui_state()


def _on_ticket_select_change() -> None:
    st.session_state["selected_ticket_id"] = st.session_state.get("ticket_select")
    _persist_ui_state()


def _on_take_handoff(handoff_id: str) -> None:
    """接管按钮回调：在 widget 实例化前切换筛选/选中项并留下跨 rerun 的提示。"""
    send_greeting = bool(st.session_state.get("handoff_send_greeting", True))
    try:
        _take_handoff(handoff_id, _agent_id(), send_greeting=send_greeting)
    except Exception as exc:  # noqa: BLE001 - 失败文案走 flash，不抛整页异常
        st.session_state["handoff_notice"] = ""
        st.session_state["handoff_notice_error"] = _error_notice("接管失败", exc)
        return
    st.session_state["handoff_notice_error"] = ""
    st.session_state["handoff_filter"] = "taken"
    st.session_state["handoff_select"] = handoff_id
    st.session_state["selected_handoff_id"] = handoff_id
    st.session_state["handoff_notice"] = f"已接管会话 {handoff_id}，可直接回复用户。"
    _persist_ui_state()


def _on_close_handoff(handoff_id: str) -> None:
    try:
        _close_handoff(handoff_id, _agent_id())
    except Exception as exc:  # noqa: BLE001
        st.session_state["handoff_notice"] = ""
        st.session_state["handoff_notice_error"] = _error_notice("结束失败", exc)
        return
    st.session_state["handoff_notice_error"] = ""
    st.session_state["handoff_filter"] = "closed"
    st.session_state["handoff_select"] = handoff_id
    st.session_state["selected_handoff_id"] = handoff_id
    st.session_state["handoff_notice"] = f"会话 {handoff_id} 已结束。"
    _persist_ui_state()


def _init_state() -> None:
    _restore_principal_from_url()
    fresh_run = "service_page" not in st.session_state
    defaults: dict[str, Any] = {
        "service_page": "待接管队列",
        "service_session_token": "",
        "service_seen_at": 0.0,
        "handoff_filter": "queued",
        "handoff_send_greeting": True,
        "handoff_notice": "",
        "handoff_notice_error": "",
        "selected_handoff_id": None,
        "selected_ticket_id": None,
        "ticket_filters": dict(TICKET_FILTER_DEFAULTS),
    }
    for key, value in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = value
    if not fresh_run:
        return
    token = str(st.session_state.get("service_session_token") or "")
    if not token:
        return
    try:
        saved = session_store.load_ui_state(token)
    except Exception:  # noqa: BLE001 - 状态读取失败回退默认值
        logger.warning("[service] 页面状态读取失败 token=%s", token[:8])
        return
    _apply_saved_ui_state(saved)
    st.session_state["_ui_state_saved"] = _ui_state_snapshot()


def _logout() -> None:
    token = str(st.session_state.get("service_session_token") or "")
    if token:
        try:
            # A18：退出时清掉本 token 的页面状态，避免同浏览器换账号继承
            session_store.save_ui_state(token, {})
        except Exception:  # noqa: BLE001
            logger.warning("[service] 清理页面状态失败")
        try:
            session_store.revoke_session(token)
        except Exception:  # noqa: BLE001
            logger.exception("[service] 注销服务端会话失败")
    auth.clear_principal()
    for key in (
        "service_session_token", "service_seen_at", "service_page",
        "selected_handoff_id", "selected_ticket_id",
        "handoff_filter", "handoff_select", "handoff_send_greeting",
        "handoff_notice", "handoff_notice_error",
        "ticket_select", "ticket_filters", "_ui_state_saved",
    ):
        try:
            del st.session_state[key]
        except Exception:  # noqa: BLE001
            pass
    try:
        del st.query_params[auth.SESSION_PARAM]
    except Exception:  # noqa: BLE001
        pass
    logger.info("[service] 坐席已退出登录")


def _login_gate() -> None:
    """未登录一律不见工作台；工号只能由登录账号映射，不接收页面输入。

    登录失败统一走 ``check → fail → reset`` 限速；非 ``AuthError`` 的意外异常
    只记录脱敏文本，页面固定话术，避免把堆栈/驱动细节带到浏览器。
    """
    if auth.current_principal() is not None:
        return
    st.markdown("### 坐席登录")
    notice = str(st.session_state.pop("service_auth_notice", "") or "")
    if notice:
        st.warning(notice)
    st.caption("演示账号 agent1（坐席）/ admin（主管）；口令可由 CS_AGENT_PASSWORD / CS_ADMIN_PASSWORD 覆盖。")
    with st.form("agent_login", clear_on_submit=False):
        account = st.text_input("账号", max_chars=64, key="agent_login_account")
        password = st.text_input("密码", type="password", max_chars=128, key="agent_login_password")
        submitted = st.form_submit_button("登录", type="primary", width="stretch")
    if submitted:
        key = login_key(account)
        try:
            login_throttle.check(key)
        except AuthError as exc:
            logger.warning("[service] 登录被限速 account=%s code=%s", account, exc.code)
            st.error(exc.message)
        else:
            try:
                principal = auth.authenticate(account, password)
            except AuthError as exc:
                login_throttle.fail(key)
                logger.warning("[service] 登录失败 account=%s code=%s", account, exc.code)
                st.error(exc.message)
            except Exception as exc:  # noqa: BLE001 - 页面只显示通用话术
                logger.error(
                    "[service] 登录未预期异常 account=%s detail=%s",
                    account,
                    scrub_text(exc),
                )
                st.error("登录失败，请稍后重试")
            else:
                login_throttle.reset(key)
                if principal.role not in auth.AGENT_ROLES:
                    st.error("该账号没有坐席权限")
                else:
                    token = session_store.start_session(
                        principal.agent_id, principal.account, principal.role,
                        ttl_hours=auth.session_ttl_hours(),
                    )
                    auth.bind_principal(principal)
                    st.session_state.service_session_token = token
                    # 安全取舍：令牌只留在 session_state，不再写 URL。
                    logger.info("[service] 坐席登录 account=%s agent=%s role=%s",
                                principal.account, principal.agent_id, principal.role)
                    st.rerun()
    st.stop()


def _touch_service_session() -> None:
    """节流刷新服务端会话 last_seen_at。

    后台的「坐席在线状态」读的就是这个时间戳；不刷新的话在线会一直停在登录那一刻。
    节流到 60 秒，避免每次 Streamlit rerun 都打一条 UPDATE。
    """
    token = str(st.session_state.get("service_session_token") or "")
    if not token:
        return
    now = time.time()
    if now - float(st.session_state.get("service_seen_at") or 0) < 60:
        return
    try:
        session_store.touch_session(token)
    except Exception:  # noqa: BLE001 - 心跳失败不影响工作台使用
        logger.warning("[service] 会话心跳更新失败")
    st.session_state.service_seen_at = now


def _db_check() -> tuple[bool, str]:
    try:
        connector.query_one("SELECT 1 AS ok")
        if not connector.has_table("session_messages"):
            return False, "缺少 session_messages 表，请先执行数据库初始化脚本"
        return True, ""
    except Exception as exc:  # noqa: BLE001
        return False, f"数据库连接失败，错误码 {public_error(exc)}"


def _fetch_handoffs(status: str = "queued", limit: int = 100) -> list[dict[str, Any]]:
    principal = _principal()
    if status not in HANDOFF_STATUS_CN:
        raise ValueError("非法人工会话状态")
    sql = """
        SELECT handoff_id, session_id, user_id, reason, confidence,
               queue, status, assigned_agent, created_at
        FROM handoff_records
        WHERE status = :status
    """
    params: dict[str, Any] = {"status": status, "_limit": max(1, min(int(limit), 200))}
    if admin_permissions.data_scope(principal) != "all":
        # 普通坐席只能看到「未分配」与「自己名下」的队列；主管看全量
        sql += " AND (assigned_agent IS NULL OR assigned_agent = :me)"
        params["me"] = principal.agent_id
    sql += " ORDER BY created_at ASC, id ASC LIMIT :_limit"
    return connector.query_all(sql, params)


def _fetch_handoff(handoff_id: str) -> dict[str, Any] | None:
    principal = _principal()
    row = connector.query_one(
        """
        SELECT handoff_id, session_id, user_id, reason, confidence,
               context_json, queue, status, assigned_agent, created_at
        FROM handoff_records
        WHERE handoff_id = :handoff_id
        LIMIT 1
        """,
        {"handoff_id": handoff_id},
    )
    if row and admin_permissions.data_scope(principal) != "all":
        owner = str(row.get("assigned_agent") or "")
        if owner and owner != principal.agent_id:
            return None
    return row


def _assert_handoff_session_owner(conn: Any, session_id: str, user_id: str) -> None:
    """接管前的会话归属/有效期校验，避免伪造 handoff 把消息写进别人的会话。

    1. ``conversation_sessions`` 已登记：user_id 必须一致，且不能 closed/expired；
    2. 未登记（Streamlit 直连会话）：按 session_messages 已有归属校验，禁止串号。
    """
    if not session_id or not user_id:
        raise ValueError("人工会话缺少会话号或用户信息")
    row = conn.execute(
        text("""
            SELECT user_id, status,
                   (expires_at <= NOW()) AS is_expired
            FROM conversation_sessions
            WHERE session_id = :session_id
            LIMIT 1
        """),
        {"session_id": session_id},
    ).mappings().first()
    if row:
        if str(row.get("user_id") or "") != user_id:
            raise PermissionError("人工会话归属校验失败")
        status = str(row.get("status") or "").lower()
        try:
            expired = bool(int(row.get("is_expired") or 0))
        except (TypeError, ValueError):
            expired = False
        if status in {"closed", "expired"} or expired:
            raise ValueError("该会话已结束或已过期，无法接管")
        return
    owners = conn.execute(
        text("""
            SELECT DISTINCT user_id
            FROM session_messages
            WHERE session_id = :session_id
            LIMIT 2
        """),
        {"session_id": session_id},
    ).mappings().all()
    owner_ids = {str(item.get("user_id") or "") for item in owners} - {""}
    if owner_ids and user_id not in owner_ids:
        raise PermissionError("人工会话归属校验失败")


def _take_handoff(handoff_id: str, agent_id: str | None = None,
                  send_greeting: bool = True) -> None:
    principal = _principal()
    me = _assert_declared_agent(principal, agent_id)
    handoff_id = str(handoff_id or "").strip()
    with connector.transaction() as conn:
        handoff = conn.execute(
            text("""
                SELECT handoff_id, session_id, user_id
                FROM handoff_records
                WHERE handoff_id = :handoff_id
                LIMIT 1
                FOR UPDATE
            """),
            {"handoff_id": handoff_id},
        ).mappings().first()
        if not handoff:
            raise ValueError("该会话不存在或已被清理")
        session_id = str(handoff.get("session_id") or "")
        user_id = str(handoff.get("user_id") or "")
        _assert_handoff_session_owner(conn, session_id, user_id)
        result = conn.execute(
            text("""
                UPDATE handoff_records
                SET status = 'taken', assigned_agent = :me
                WHERE handoff_id = :handoff_id AND status = 'queued'
                  AND (assigned_agent IS NULL OR assigned_agent = :me)
            """),
            {"handoff_id": handoff_id, "me": me},
        )
        if not result.rowcount:
            raise ValueError("该会话已被其他坐席接管或已结束")
        if send_greeting:
            # A3：自动接入语是系统提示，不是坐席手动发送的消息
            greeting = f"系统提示：人工坐席 {me} 已接入，请描述您还需要补充的信息。"
            conn.execute(
                text("""
                    INSERT INTO session_messages
                        (session_id, user_id, sender_type, sender_id, content,
                         client_msg_id, created_at)
                    VALUES
                        (:session_id, :user_id, :sender_type, :sender_id, :content,
                         :client_msg_id, NOW())
                    ON DUPLICATE KEY UPDATE content = VALUES(content)
                """),
                {
                    "session_id": session_id,
                    "user_id": user_id,
                    "sender_type": "agent",
                    "sender_id": "system",
                    "content": greeting,
                    "client_msg_id": f"take-{handoff_id}",
                },
            )
    logger.info("[service] 坐席接管 handoff=%s agent=%s greeting=%s",
                handoff_id, me, bool(send_greeting))


def _close_handoff(handoff_id: str, agent_id: str | None = None) -> None:
    principal = _principal()
    me = _assert_declared_agent(principal, agent_id)
    closing = "本次人工服务已结束。如仍有问题，您可以继续向我提问。"
    sql = """
        UPDATE handoff_records
        SET status = 'closed'
        WHERE handoff_id = :handoff_id AND status = 'taken'
    """
    params: dict[str, Any] = {"handoff_id": handoff_id}
    if principal.role != "admin":
        # 只有被分配者能结束；未分配（历史脏数据）不允许坐席动
        sql += " AND assigned_agent = :me"
        params["me"] = me
    with connector.transaction() as conn:
        result = conn.execute(text(sql), params)
        if not result.rowcount:
            raise ValueError("只有处理中且由本人接管的会话可以结束")
        conn.execute(
            text("""
                INSERT INTO session_messages
                    (session_id, user_id, sender_type, sender_id, content, client_msg_id, created_at)
                SELECT session_id, user_id, 'agent', 'system', :content, :client_msg_id, NOW()
                FROM handoff_records
                WHERE handoff_id = :handoff_id
            """),
            {
                "handoff_id": handoff_id,
                "content": closing,
                "client_msg_id": f"close-{handoff_id}",
            },
        )
    logger.info("[service] 坐席结束会话 handoff=%s agent=%s", handoff_id, me)


def _fetch_tickets(filters: dict[str, Any], limit: int = 200) -> list[dict[str, Any]]:
    principal = _principal()
    sql = """
    SELECT ticket_id, ticket_no, user_id, session_id, intent, summary,
           priority, status, related_order_id, assignee, created_at, updated_at, closed_at
    FROM tickets
    WHERE 1 = 1
    """
    params: dict[str, Any] = {}
    if admin_permissions.data_scope(principal) != "all":
        sql += " AND (assignee IS NULL OR assignee = :me)"
        params["me"] = principal.agent_id
    status = str(filters.get("status") or "").strip()
    priority = str(filters.get("priority") or "").strip()
    user_id = str(filters.get("user_id") or "").strip()
    keyword = str(filters.get("keyword") or "").strip()
    if status:
        sql += " AND status = :status"
        params["status"] = status
    if priority:
        sql += " AND priority = :priority"
        params["priority"] = priority
    if user_id:
        sql += " AND user_id = :user_id"
        params["user_id"] = user_id
    if keyword:
        sql += " AND (ticket_no LIKE :keyword OR summary LIKE :keyword OR user_id LIKE :keyword)"
        params["keyword"] = f"%{keyword}%"
    sql += " ORDER BY created_at DESC, ticket_id DESC LIMIT :_limit"
    params["_limit"] = max(1, min(int(limit), 500))
    return connector.query_all(sql, params)


def _fetch_ticket_events(ticket_id: int) -> list[dict[str, Any]]:
    return connector.query_all(
        """
        SELECT event_type, from_status, to_status, operator, detail, created_at
        FROM ticket_events
        WHERE ticket_id = :ticket_id
        ORDER BY created_at ASC, id ASC
        """,
        {"ticket_id": int(ticket_id)},
    )


def _add_ticket_note(ticket_id: int, agent_id: str | None = None, note: str = "") -> None:
    principal = _principal()
    me = _assert_declared_agent(principal, agent_id)
    _assert_ticket_scope(int(ticket_id), principal)
    note = str(note or "").strip()[:2000]
    if not note:
        raise ValueError("处理备注不能为空")
    connector.insert(
        """
        INSERT INTO ticket_events
            (ticket_id, event_type, from_status, to_status, operator, detail, created_at)
        VALUES (:ticket_id, 'note', NULL, NULL, :operator, :detail, NOW())
        """,
        {"ticket_id": int(ticket_id), "operator": me, "detail": note},
    )
    logger.info("[service] 工单备注 ticket=%s agent=%s", ticket_id, me)


def _reassign_ticket(ticket_id: int, agent_id: str | None = None, assignee: str = "",
                     reason: str = "") -> None:
    principal = _principal()
    me = _assert_declared_agent(principal, agent_id)
    target = _clean_agent_id(assignee)
    if principal.role != "admin":
        raise AuthError("FORBIDDEN", "只有主管可以转派工单")
    _assert_ticket_scope(int(ticket_id), principal)
    with connector.transaction() as conn:
        result = conn.execute(
            text("UPDATE tickets SET assignee = :assignee, updated_at = NOW() WHERE ticket_id = :ticket_id"),
            {"ticket_id": int(ticket_id), "assignee": target},
        )
        if not result.rowcount:
            raise ValueError("工单不存在")
        conn.execute(
            text("""
                INSERT INTO ticket_events
                    (ticket_id, event_type, from_status, to_status, operator, detail, created_at)
                VALUES (:ticket_id, 'assign', NULL, NULL, :operator, :detail, NOW())
            """),
            {
                "ticket_id": int(ticket_id),
                "operator": me,
                "detail": reason.strip()[:500] or f"转派给 {target}",
            },
        )
    logger.info("[service] 工单转派 ticket=%s from=%s to=%s", ticket_id, me, target)


def _change_ticket_status(ticket_id: int, to_status: str, agent_id: str | None = None,
                          reason: str = "") -> Any:
    principal = _principal()
    me = _assert_declared_agent(principal, agent_id)
    _assert_ticket_scope(int(ticket_id), principal)
    with ticket_scope(agent_id=principal.agent_id, role=principal.role):
        result = update_ticket_status_impl(
            int(ticket_id),
            to_status,
            str(reason or "").strip()[:500],
        )
    if to_status == "processing":
        ticket = connector.query_one(
            "SELECT assignee FROM tickets WHERE ticket_id = :ticket_id LIMIT 1",
            {"ticket_id": int(ticket_id)},
        )
        if ticket and not ticket.get("assignee"):
            connector.execute(
                "UPDATE tickets SET assignee = :me, updated_at = NOW() WHERE ticket_id = :ticket_id",
                {"ticket_id": int(ticket_id), "me": me},
            )
            connector.insert(
                """
                INSERT INTO ticket_events
                    (ticket_id, event_type, from_status, to_status, operator, detail, created_at)
                VALUES (:ticket_id, 'assign', NULL, NULL, :operator, '坐席接单', NOW())
                """,
                {"ticket_id": int(ticket_id), "operator": me},
            )
    logger.info("[service] 工单状态流转 ticket=%s to=%s agent=%s", ticket_id, to_status, me)
    return result


def _load_dashboard() -> dict[str, Any]:
    principal = _principal()
    ticket_scope = ""
    handoff_scope = ""
    params: dict[str, Any] = {}
    if admin_permissions.data_scope(principal) != "all":
        # 坐席只看自己可见范围的聚合值；主管与管理员看全量
        ticket_scope = " AND (assignee IS NULL OR assignee = :me)"
        handoff_scope = " AND (assigned_agent IS NULL OR assigned_agent = :me)"
        params["me"] = principal.agent_id
    totals = connector.query_one(
        f"""
        SELECT
          (SELECT COUNT(*) FROM handoff_records WHERE status = 'queued'{handoff_scope}) AS queued,
          (SELECT COUNT(*) FROM tickets WHERE DATE(created_at) = CURDATE(){ticket_scope}) AS today_tickets,
          (SELECT COUNT(*) FROM tickets WHERE status IN ('resolved', 'closed'){ticket_scope}) AS done_tickets,
          (SELECT COUNT(*) FROM tickets WHERE 1 = 1{ticket_scope}) AS total_tickets
        """,
        params,
    ) or {}
    message_sessions = {
        str(row.get("session_id") or "").strip()
        for row in connector.query_all("SELECT DISTINCT session_id FROM session_messages")
        if row.get("session_id")
    }
    handoff_sessions = {
        str(row.get("session_id") or "").strip()
        for row in connector.query_all("SELECT DISTINCT session_id FROM handoff_records")
        if row.get("session_id")
    }
    # 历史交接记录可能没有持久化消息，但仍属于真实会话，必须计入分母。
    totals["total_sessions"] = len(message_sessions | handoff_sessions)
    totals["handoff_sessions"] = len(handoff_sessions)
    status_rows = connector.query_all(
        f"SELECT status, COUNT(*) AS count FROM tickets WHERE 1 = 1{ticket_scope} "
        "GROUP BY status ORDER BY status",
        params,
    )
    intent_rows = connector.query_all(
        f"""
        SELECT intent, COUNT(*) AS count
        FROM tickets
        WHERE 1 = 1{ticket_scope}
        GROUP BY intent
        ORDER BY count DESC
        """,
        params,
    )
    daily_rows = connector.query_all(
        f"""
        SELECT DATE(created_at) AS day, COUNT(*) AS count
        FROM handoff_records
        WHERE created_at >= DATE_SUB(CURDATE(), INTERVAL 6 DAY){handoff_scope}
        GROUP BY DATE(created_at)
        ORDER BY day ASC
        """,
        params,
    )
    return {
        "totals": totals,
        "status_rows": status_rows,
        "intent_rows": intent_rows,
        "daily_rows": daily_rows,
    }


def _render_sidebar() -> None:
    principal = auth.current_principal()
    with st.sidebar:
        st.markdown("#### 坐席信息")
        if principal:
            st.caption(f"工号　{principal.agent_id}")
            st.caption(f"角色　{'主管' if principal.role == 'admin' else '坐席'}")
            st.caption(f"账号　{principal.account}")
        if principal and principal.role == "admin":
            # 与 app.py 一致：异常原文只对管理员且显式打开调试时展示（已脱敏）
            st.toggle("显示错误详情", key="debug",
                      help="仅管理员可见：异常原文经脱敏后展示，日常请保持关闭")
        st.divider()
        st.radio("工作台", PAGE_OPTIONS, key="service_page",
                 on_change=_persist_ui_state)
        st.divider()
        st.button("退出登录", width="stretch", on_click=_logout)
        st.caption("启动命令")
        st.code(
            "python run_service.py  # 仅监听 127.0.0.1:8502，前面挂反向代理",
            language="powershell",
        )
        st.caption("用户端：python run.py（默认 8501）")


@st.fragment(run_every="2s")
def _render_conversation(session_id: str, user_id: str) -> None:
    try:
        rows = session_store.list_messages(session_id, user_id=user_id, limit=300)
    except Exception as exc:  # noqa: BLE001
        _show_error("会话消息加载失败", exc)
        return
    with st.container(height=520):
        if not rows:
            st.info("暂无消息。用户发送后会自动出现在这里。")
        for row in rows:
            message = to_chat_message(row)
            avatar = ":material/person:" if message["role"] == "user" else ":material/support_agent:"
            with st.chat_message(message["role"], avatar=avatar):
                st.markdown(safe_md(message["content"]))
                meta = message["meta"]
                sender = sender_label(meta.get("sender_type"), meta.get("sender_id"))
                st.caption(f"{sender} · {message['time']}")


def _render_trace(context: dict[str, Any]) -> None:
    route = context.get("route") or {}
    st.markdown("#### AI 交接 trace")
    st.info(safe_md(f"**用户原话**\n\n{context.get('user_query') or '（未提供）'}"))
    left, middle, right = st.columns(3)
    left.metric("主意图", INTENT_CN.get(str(route.get("primary_intent") or ""), route.get("primary_intent") or "-"))
    confidence = route.get("confidence")
    middle.metric("置信度", f"{float(confidence):.2f}" if isinstance(confidence, (int, float)) else "-")
    right.metric("待补槽位", len(route.get("missing_slots") or []))
    if route.get("secondary_intents"):
        st.caption(safe_md("次要意图：" + "、".join(
            INTENT_CN.get(str(item), str(item)) for item in route["secondary_intents"])))
    if route.get("missing_slots"):
        st.warning(safe_md("缺失信息：" + "、".join(
            str(item) for item in route["missing_slots"])))

    history = context.get("history") or []
    with st.expander(f"会话历史（{len(history)} 条）", expanded=False):
        if not history:
            st.caption("无历史消息")
        for item in history[-20:]:
            role = "user" if item.get("role") == "user" else "assistant"
            with st.chat_message(role):
                st.markdown(safe_md(str(item.get("content") or "")))
                st.caption("用户" if role == "user" else "AI 客服")

    records = context.get("tool_calls") or []
    with st.expander(f"工具调用（{len(records)} 次）", expanded=False):
        if not records:
            st.caption("本轮无工具调用")
        else:
            st.dataframe(
                pd.DataFrame([
                    {
                        "工具": item.get("tool") or "-",
                        "参数": json.dumps(item.get("args") or {}, ensure_ascii=False),
                        "结果": "成功" if item.get("ok") else "失败",
                        "错误码": item.get("code") or "",
                        "耗时(ms)": item.get("latency_ms") or 0,
                        "trace": item.get("trace_id") or "",
                    }
                    for item in records
                ]),
                hide_index=True,
                alt="AI 工具调用记录",
            )
    if context.get("gap"):
        st.warning(safe_md(f"**交接缺口**\n\n{context['gap']}"))
    if context.get("rag_verdict"):
        st.caption(safe_md(f"RAG 判定：{context['rag_verdict']}"))
    with st.expander("引用来源", expanded=False):
        st.text(str(context.get("sources") or "（无）"))
    with st.expander("原始上下文 JSON", expanded=False):
        st.json(context)


def _render_queue_page() -> None:
    st.title("待接管队列")
    # flash 放在所有 widget 之前，且存放在普通 session_state，不随 rerun 消失
    notice_error = str(st.session_state.get("handoff_notice_error") or "")
    notice = str(st.session_state.get("handoff_notice") or "")
    if notice_error:
        st.error(notice_error)
    elif notice:
        st.success(notice)
    st.caption("AI 无法确定处理方式时会携带完整上下文进入这里；接管后可直接回复用户。")
    status = st.radio(
        "会话状态",
        list(HANDOFF_FILTERS),
        format_func=lambda value: HANDOFF_STATUS_CN[value],
        key="handoff_filter",
        horizontal=True,
        on_change=_persist_ui_state,
    )
    refresh, spacer = st.columns([1, 6])
    if refresh.button("刷新队列", icon=":material/refresh:"):
        st.rerun()

    try:
        rows = _fetch_handoffs(status or "queued")
    except Exception as exc:  # noqa: BLE001
        _show_error("队列加载失败", exc)
        return
    if not rows:
        st.info("当前没有该状态的人工会话。")
        return

    queued_view = status == "queued"
    oldest = (max(handoff_wait_minutes(row.get("created_at")) for row in rows)
              if queued_view else 0)
    confidences = [float(row.get("confidence") or 0) for row in rows]
    first, second, third = st.columns(3)
    first.metric("当前会话数", len(rows), border=True)
    second.metric("最长等待", f"{oldest} 分钟" if queued_view else "—", border=True)
    third.metric("平均置信度", f"{sum(confidences) / len(confidences):.2f}", border=True)

    display_rows = [
        {
            "凭证": row["handoff_id"],
            "用户": row["user_id"],
            "会话": row["session_id"],
            "交接原因": row["reason"],
            "置信度": f"{float(row.get('confidence') or 0):.2f}",
            "等待": (f"{handoff_wait_minutes(row.get('created_at'))} 分钟"
                     if queued_view else "—"),
            "状态": HANDOFF_STATUS_CN.get(row["status"], row["status"]),
            "入队时间": row["created_at"],
        }
        for row in rows
    ]
    st.dataframe(pd.DataFrame(display_rows), hide_index=True, alt="人工会话接管队列")

    options = [row["handoff_id"] for row in rows]
    # A1：以 selected_handoff_id 为唯一真源；stale 值不在 options 时回退首项，
    # 并在 selectbox 实例化之前把 key 同步好，避免 Streamlit 自动回退造成错选。
    current = str(st.session_state.get("selected_handoff_id") or "")
    if current not in options:
        current = options[0]
    st.session_state["handoff_select"] = current
    selected_id = st.selectbox(
        "选择会话",
        options,
        format_func=lambda value: next(
            (f"{value} · {row['user_id']} · {row['reason']}"
             for row in rows if row["handoff_id"] == value),
            str(value),
        ),
        key="handoff_select",
        on_change=_on_handoff_select_change,
    )
    st.session_state["selected_handoff_id"] = selected_id
    try:
        detail = _fetch_handoff(selected_id)
    except Exception as exc:  # noqa: BLE001
        _show_error("会话详情加载失败", exc)
        return
    if not detail:
        st.warning("该会话已不存在，请刷新队列。")
        return

    conversation_col, trace_col = st.columns([1.1, 1])
    with conversation_col:
        st.markdown("#### 实时会话")
        st.caption(safe_md(f"用户 {detail['user_id']} · 会话 {detail['session_id']}"))
        st.badge(HANDOFF_STATUS_CN.get(detail["status"], detail["status"]), color="green" if detail["status"] == "taken" else "blue")
        _render_conversation(detail["session_id"], detail["user_id"])
        if detail["status"] == "queued":
            st.checkbox(
                "接管后自动发送接入提示（系统消息）",
                key="handoff_send_greeting",
                on_change=_persist_ui_state,
                help="关闭后由坐席手动发送第一条消息；开启时以“系统提示”身份发送，不伪装成坐席手动回复。",
            )
            st.button(
                "接管会话",
                type="primary",
                icon=":material/support_agent:",
                on_click=_on_take_handoff,
                args=(detail["handoff_id"],),
            )
        elif detail["status"] == "taken":
            st.caption("结束会话后，用户端会恢复 AI 接待。")
            st.button(
                "结束人工会话",
                icon=":material/task_alt:",
                on_click=_on_close_handoff,
                args=(detail["handoff_id"],),
            )
        else:
            st.success("该人工会话已结束。")
            st.caption("已结束会话不可继续回复；如需继续服务，请让用户发起新会话。")

    with trace_col:
        st.caption(safe_md(
            f"本次交接快照 · {detail.get('handoff_id') or '-'} · "
            f"{detail.get('created_at') or '-'}（不代表当前会话状态）"
        ))
        _render_trace(parse_context(detail.get("context_json")))

    if detail["status"] == "taken":
        prompt = st.chat_input(
            "输入回复用户的消息…",
            key=f"human_chat_{detail['session_id']}",
            max_chars=2000,
        )
        if prompt:
            try:
                session_store.save_message(
                    detail["session_id"],
                    detail["user_id"],
                    "human",
                    _agent_id(),
                    prompt,
                )
            except Exception as exc:  # noqa: BLE001
                _show_error("消息发送失败", exc)
            else:
                logger.info("[service] 坐席消息 session=%s agent=%s", detail["session_id"], _agent_id())
                st.rerun()
    elif detail["status"] == "closed":
        st.caption("该会话已结束，不可继续回复。")


def _render_ticket_page() -> None:
    st.title("工单管理")
    st.caption("状态流转复用 Agent 工具层规则；所有接单、转派和备注都会写入 ticket_events。")
    filters = _valid_ticket_filters(st.session_state.get("ticket_filters")) \
        or dict(TICKET_FILTER_DEFAULTS)
    status_options = ["", *STATUS_CN]
    priority_options = ["", *PRIORITY_CN]
    status_index = (status_options.index(filters["status"])
                    if filters["status"] in status_options else 0)
    priority_index = (priority_options.index(filters["priority"])
                      if filters["priority"] in priority_options else 0)
    with st.form("ticket_filter_form", border=False):
        col1, col2, col3, col4 = st.columns(4)
        status = col1.selectbox(
            "状态",
            status_options,
            index=status_index,
            format_func=lambda value: "全部" if value == "" else STATUS_CN[value],
        )
        priority = col2.selectbox(
            "优先级",
            priority_options,
            index=priority_index,
            format_func=lambda value: "全部" if value == "" else PRIORITY_CN[value],
        )
        user_id = col3.text_input("用户 ID", value=filters["user_id"])
        keyword = col4.text_input("关键词", value=filters["keyword"], placeholder="工单号/摘要/用户")
        submitted = st.form_submit_button("查询", icon=":material/search:")
        if submitted:
            st.session_state.ticket_filters = {
                "status": status,
                "priority": priority,
                "user_id": user_id.strip(),
                "keyword": keyword.strip(),
            }
            _persist_ui_state()

    try:
        rows = _fetch_tickets(st.session_state.ticket_filters)
    except Exception as exc:  # noqa: BLE001
        _show_error("工单加载失败", exc)
        return
    if not rows:
        st.info("没有符合条件的工单。")
        return

    st.dataframe(
        pd.DataFrame([
            {
                "工单号": row["ticket_no"],
                "ID": row["ticket_id"],
                "用户": row["user_id"],
                "意图": INTENT_CN.get(row["intent"], row["intent"]),
                "摘要": row["summary"],
                "优先级": PRIORITY_CN.get(row["priority"], row["priority"]),
                "状态": STATUS_CN.get(row["status"], row["status"]),
                "处理人": row.get("assignee") or "未分配",
                "创建时间": row["created_at"],
            }
            for row in rows
        ]),
        hide_index=True,
        alt="工单列表",
    )
    ticket_ids = [row["ticket_id"] for row in rows]
    # A13：与 A1 同一模式，选中值先归一化再实例化，避免动态 options 回退首条
    current_ticket = st.session_state.get("selected_ticket_id")
    try:
        current_ticket = int(current_ticket)
    except (TypeError, ValueError):
        current_ticket = ticket_ids[0]
    if current_ticket not in ticket_ids:
        current_ticket = ticket_ids[0]
    st.session_state["ticket_select"] = current_ticket
    selected_id = st.selectbox(
        "选择工单",
        ticket_ids,
        format_func=lambda value: next(
            (f"{row['ticket_no']} · {row['user_id']} · "
             f"{STATUS_CN.get(row['status'], row['status'])}"
             for row in rows if row["ticket_id"] == value),
            str(value),
        ),
        key="ticket_select",
        on_change=_on_ticket_select_change,
    )
    st.session_state.selected_ticket_id = selected_id
    ticket = next((row for row in rows if row["ticket_id"] == selected_id), None)
    if not ticket:
        st.warning("该工单已不存在，请刷新列表。")
        return
    try:
        events = _fetch_ticket_events(selected_id)
    except Exception as exc:  # noqa: BLE001
        _show_error("工单事件加载失败", exc)
        return

    info_col, action_col = st.columns([1.2, 1])
    with info_col:
        st.markdown(safe_md(f"#### {ticket['ticket_no']}"))
        st.write(safe_md(str(ticket["summary"] or "")))
        st.caption(safe_md(
            f"用户 {ticket['user_id']} · 意图 {INTENT_CN.get(ticket['intent'], ticket['intent'])} · "
            f"优先级 {PRIORITY_CN.get(ticket['priority'], ticket['priority'])} · "
            f"处理人 {ticket.get('assignee') or '未分配'}"
        ))
        if ticket.get("related_order_id"):
            st.caption(safe_md(f"关联订单：{ticket['related_order_id']}"))
        st.markdown("##### 流转记录")
        if not events:
            st.caption("暂无流转记录")
        for event in events:
            with st.container(border=True):
                event_type = event.get("event_type") or ""
                st.markdown(safe_md(f"**{EVENT_CN.get(event_type, event_type)}**"))
                if event.get("from_status") or event.get("to_status"):
                    st.caption(safe_md(
                        f"{STATUS_CN.get(event.get('from_status'), event.get('from_status') or '-')} → "
                        f"{STATUS_CN.get(event.get('to_status'), event.get('to_status') or '-')}"
                    ))
                detail = parse_context(event.get("detail"))
                if detail:
                    st.json(detail)
                elif event.get("detail"):
                    st.text(str(event["detail"]))
                st.caption(safe_md(
                    f"{event.get('operator') or 'system'} · {event.get('created_at')}"))
        if ticket.get("session_id"):
            with st.expander("关联会话消息", expanded=False):
                try:
                    messages = session_store.list_messages(
                        ticket["session_id"], user_id=ticket["user_id"], limit=200)
                except Exception as exc:  # noqa: BLE001
                    _show_error("会话消息加载失败", exc)
                else:
                    for row in messages:
                        message = to_chat_message(row)
                        st.caption(safe_md(
                            f"{sender_label(message['meta'].get('sender_type'), message['meta'].get('sender_id'))}"
                            f" · {message['time']}"
                        ))
                        st.markdown(safe_md(message["content"]))

    with action_col:
        st.markdown("#### 工单操作")
        st.badge(STATUS_CN.get(ticket["status"], ticket["status"]), color="blue")
        reason = st.text_area(
            "处理说明",
            key=f"ticket_reason_{selected_id}",
            max_chars=500,
            placeholder="状态流转或转派原因，可选",
        )
        for target in allowed_ticket_actions(ticket["status"]):
            if st.button(
                ACTION_LABEL[target],
                key=f"ticket_action_{selected_id}_{target}",
                type="primary" if target != "closed" else "secondary",
                width="stretch",
            ):
                try:
                    _change_ticket_status(selected_id, target, _agent_id(), reason)
                except Exception as exc:  # noqa: BLE001
                    _show_error("状态流转失败", exc)
                else:
                    st.success(f"已更新为「{STATUS_CN[target]}」")
                    st.rerun()

        st.divider()
        assignee = st.text_input(
            "转派给",
            key=f"ticket_assignee_{selected_id}",
            max_chars=64,
            placeholder="例如 A1002",
        )
        if st.button("转派工单", key=f"ticket_assign_btn_{selected_id}", width="stretch"):
            try:
                _reassign_ticket(selected_id, _agent_id(), assignee, reason)
            except Exception as exc:  # noqa: BLE001
                _show_error("转派失败", exc)
            else:
                st.success("转派完成")
                st.rerun()

        note = st.text_area(
            "添加处理备注",
            key=f"ticket_note_{selected_id}",
            max_chars=2000,
            placeholder="记录核实过程、用户诉求或处理结论",
        )
        if st.button("保存备注", key=f"ticket_note_btn_{selected_id}", width="stretch"):
            try:
                _add_ticket_note(selected_id, _agent_id(), note)
            except Exception as exc:  # noqa: BLE001
                _show_error("备注保存失败", exc)
            else:
                st.success("备注已保存")
                st.rerun()


def _render_dashboard_page() -> None:
    st.title("数据看板")
    st.caption("任务完成率与人工干预率均由数据库实时聚合；CSV 导出已做公式注入防护。")
    if st.button("刷新指标", icon=":material/refresh:"):
        st.rerun()
    try:
        data = _load_dashboard()
        tickets = _fetch_tickets({}, limit=500)
    except Exception as exc:  # noqa: BLE001
        _show_error("指标加载失败", exc)
        return

    totals = data["totals"]
    total_tickets = int(totals.get("total_tickets") or 0)
    done_tickets = int(totals.get("done_tickets") or 0)
    total_sessions = int(totals.get("total_sessions") or 0)
    handoff_sessions = int(totals.get("handoff_sessions") or 0)
    completion_rate = done_tickets / total_tickets * 100 if total_tickets else 0
    intervention_rate = handoff_sessions / total_sessions * 100 if total_sessions else 0

    first, second = st.columns(2)
    first.metric("待接管会话", int(totals.get("queued") or 0), border=True)
    second.metric("今日新增工单", int(totals.get("today_tickets") or 0), border=True)
    third, fourth = st.columns(2)
    third.metric("任务完成率", f"{completion_rate:.1f}%", border=True)
    fourth.metric("人工干预率", f"{intervention_rate:.1f}%", border=True)

    left, right = st.columns(2)
    with left:
        st.markdown("##### 工单状态分布")
        status_df = pd.DataFrame([
            {"状态": STATUS_CN.get(row["status"], row["status"]), "数量": int(row["count"])}
            for row in data["status_rows"]
        ])
        if status_df.empty:
            st.info("暂无工单数据")
        else:
            st.bar_chart(status_df, x="状态", y="数量", alt="工单状态分布")
    with right:
        st.markdown("##### 工单意图分布")
        intent_df = pd.DataFrame([
            {"意图": INTENT_CN.get(row["intent"], row["intent"]), "数量": int(row["count"])}
            for row in data["intent_rows"]
        ])
        if intent_df.empty:
            st.info("暂无工单数据")
        else:
            st.bar_chart(intent_df, x="意图", y="数量", alt="工单意图分布")

    st.markdown("##### 近 7 日转人工趋势")
    daily_df = pd.DataFrame([
        {"日期": str(row["day"]), "转人工": int(row["count"])}
        for row in data["daily_rows"]
    ])
    if daily_df.empty:
        st.info("近 7 日暂无转人工记录")
    else:
        st.bar_chart(daily_df, x="日期", y="转人工", alt="近七日转人工趋势")

    safe_rows = [
        {key: csv_safe_value(value) for key, value in row.items()}
        for row in tickets
    ]
    csv_text = pd.DataFrame(safe_rows).to_csv(index=False)
    st.download_button(
        "导出工单 CSV",
        data="\ufeff" + csv_text,
        file_name=f"tickets_{datetime.now():%Y%m%d_%H%M%S}.csv",
        mime="text/csv; charset=utf-8",
        icon=":material/download:",
        width="stretch",
    )


def main() -> None:
    st.set_page_config(
        page_title="云集商城 · 人工坐席工作台",
        page_icon=":material/support_agent:",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    _init_state()
    _login_gate()
    _touch_service_session()
    _render_sidebar()
    ok, error = _db_check()
    if not ok:
        st.error("坐席工作台暂时无法连接业务数据库。")
        st.warning(error)
        st.markdown(
            "请确认 MySQL 已启动，并在项目根目录执行：\n\n"
            "```powershell\nconda run -n venv python -m mysql.init_schema\n```"
        )
        st.stop()

    page = st.session_state.service_page
    try:
        if page == "工单管理":
            _render_ticket_page()
        elif page == "数据看板":
            _render_dashboard_page()
        else:
            _render_queue_page()
    except Exception as exc:  # noqa: BLE001
        _show_error(f"页面加载失败（{page}）", exc)


if __name__ == "__main__":
    main()
