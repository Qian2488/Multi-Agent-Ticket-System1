"""坐席管理：在线/忙碌状态、接待量、绩效、账号启停与会话/工单转派。

写操作权限
    - 启用/禁用账号：仅管理员（service 层二次校验，页面只是不渲染入口）；
    - 会话转派：管理员与主管；
    - 工单转派：仅管理员（沿用坐席台既有规则）。
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import streamlit as st

from admin import format as fmt
from admin import permissions, service
from utils.labels import HANDOFF_STATUS_CN, ROLE_CN, label


def _target_select(accounts: list[dict[str, Any]], key: str, caption: str) -> dict[str, Any] | None:
    if not accounts:
        st.caption("还没有可用的坐席账号，请先点「同步配置账号」。")
        return None
    by_id = {str(item["agent_id"]): item for item in accounts}
    options = list(by_id)

    def account_label(agent_id: str) -> str:
        item = by_id[agent_id]
        return (
            f"{agent_id} · {fmt.mask_account(item['account'])} · "
            f"{ROLE_CN.get(item['role'], item['role'])}"
        )

    choice = st.selectbox(caption, options, format_func=account_label, key=key)
    return by_id[choice]


def _status_form(accounts: list[dict[str, Any]]) -> None:
    st.markdown("##### 账号启停")
    target = _target_select(accounts, "admin_agent_status_target", "目标账号")
    if target is None:
        return
    action = st.radio("操作", ["启用", "停用"], horizontal=True, key="admin_agent_status_action")
    reason = st.text_input("操作原因", max_chars=100, key="admin_agent_status_reason")
    confirm = st.checkbox("我确认执行该变更", key="admin_agent_status_confirm")
    if st.button("执行账号变更", key="admin_agent_status_submit",
                 type="primary", disabled=not confirm, width="stretch"):
        status = "active" if action == "启用" else "disabled"
        try:
            service.set_agent_status(target["agent_id"], status, reason)
        except Exception as exc:  # noqa: BLE001 - 页面统一异常处理
            fmt.render_error(exc, "账号状态变更")
        else:
            masked = fmt.mask_account(target["account"])
            st.success(f"账号 {masked} 已{'启用' if status == 'active' else '停用'}")
            st.rerun()


def _handoff_form(accounts: list[dict[str, Any]]) -> None:
    st.markdown("##### 会话转派")
    handoff_id = st.text_input("转人工 ID", max_chars=32, key="admin_handoff_id")
    target = _target_select(accounts, "admin_handoff_target", "转派给")
    reason = st.text_input("转派说明", max_chars=100, key="admin_handoff_reason")
    if st.button("转派会话", key="admin_handoff_submit", width="stretch"):
        if target is None:
            st.warning("请先选择目标坐席。")
            return
        try:
            service.reassign_handoff(handoff_id.strip(), target["agent_id"], reason)
        except Exception as exc:  # noqa: BLE001
            fmt.render_error(exc, "会话转派")
        else:
            st.success(f"已转派给 {target['agent_id']}")
            st.rerun()


def _ticket_form(accounts: list[dict[str, Any]]) -> None:
    st.markdown("##### 工单转派")
    ticket_id = st.number_input("工单 ID", min_value=0, step=1, key="admin_ticket_id")
    target = _target_select(accounts, "admin_ticket_target", "转派给")
    reason = st.text_input("转派说明", max_chars=100, key="admin_ticket_reason")
    if st.button("转派工单", key="admin_ticket_submit", width="stretch"):
        if target is None or not int(ticket_id):
            st.warning("请填写工单 ID 并选择目标坐席。")
            return
        try:
            service.reassign_ticket(int(ticket_id), target["agent_id"], reason)
        except Exception as exc:  # noqa: BLE001
            fmt.render_error(exc, "工单转派")
        else:
            st.success(f"工单 {int(ticket_id)} 已转派给 {target['agent_id']}")
            st.rerun()


def _agent_detail(accounts: list[dict[str, Any]]) -> None:
    st.markdown("##### 坐席处理记录")
    target = _target_select(accounts, "admin_agent_detail_target", "查看坐席")
    if target is None:
        return
    try:
        detail = service.agent_detail(target["agent_id"])
    except Exception as exc:  # noqa: BLE001
        fmt.render_error(exc, "坐席记录加载")
        return
    left, right = st.columns(2)
    with left:
        st.caption("转人工接管记录")
        fmt.show_table(
            [
                {
                    "转人工 ID": row.get("handoff_id"),
                    "会话": row.get("session_id"),
                    "用户": row.get("user_id"),
                    "状态": label(HANDOFF_STATUS_CN, row.get("status")),
                    "创建时间": row.get("created_at"),
                }
                for row in detail["handoffs"]
            ],
            "坐席接管记录",
        )
    with right:
        st.caption("工单转派/接单记录")
        fmt.show_table(
            [
                {
                    "工单号": row.get("ticket_no") or row.get("ticket_id"),
                    "操作人": row.get("operator"),
                    "说明": fmt.mask_free_text(row.get("detail"), 80),
                    "时间": row.get("created_at"),
                }
                for row in detail["assign_events"]
            ],
            "坐席转派记录",
        )


def render() -> None:
    principal = permissions.require(permissions.VIEW_AGENTS)
    st.title("坐席管理")
    st.caption(
        "在线状态：最近 15 分钟内有服务端会话活动；接待状态：当前处理中的人工会话数。",
        help="在线状态只判断最近活动时间；接待状态只按 taken 会话数与并发上限计算，两者含义不同。",
    )

    if st.button("同步配置账号", icon=":material/sync:",
                 help="把 config/auth.yml 里新增的坐席补录进 agents（只补缺失，不覆盖状态）"):
        try:
            inserted = service.bootstrap_agents_from_config()
        except Exception as exc:  # noqa: BLE001
            fmt.render_error(exc, "账号同步")
        else:
            st.success(f"已补录 {inserted} 个账号" if inserted else "账号档案已是最新")

    dates = st.date_input(
        "绩效区间", value=(date.today() - timedelta(days=29), date.today()),
        key="admin_agent_dates",
    )
    start, end = fmt.date_range_or_default(dates, 30)
    try:
        with st.spinner("加载坐席列表…"):
            rows = service.agents_overview(start, end)
            accounts = service.agent_accounts()
    except Exception as exc:  # noqa: BLE001
        fmt.render_error(exc, "坐席列表加载")
        return

    fmt.show_table(rows, "坐席列表")
    if not rows:
        st.info("还没有坐席档案：先执行 python -m mysql.init_schema，再点上方「同步配置账号」。")
        return

    left, middle, right = st.columns(3)
    with left:
        if permissions.can(principal.role, permissions.MANAGE_AGENT_STATUS):
            _status_form(accounts)
        else:
            st.markdown("##### 账号启停")
            st.caption("仅管理员可以启停账号。")
    with middle:
        if permissions.can(principal.role, permissions.REASSIGN_HANDOFF):
            _handoff_form(accounts)
        else:
            st.markdown("##### 会话转派")
            st.caption("当前角色无权转派会话。")
    with right:
        if permissions.can(principal.role, permissions.REASSIGN_TICKET):
            _ticket_form(accounts)
        else:
            st.markdown("##### 工单转派")
            st.caption("仅管理员可以转派工单。")

    st.divider()
    _agent_detail(accounts)
