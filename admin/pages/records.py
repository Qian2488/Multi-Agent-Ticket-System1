"""后台信息查询：会话记录 / 工单 / 转人工记录 / 系统运行信息。

每个列表统一走「表单筛选 → 加载 → 表格 → 分页 → 详情」四段，筛选条件存
session_state，翻页时不会丢失。所有查询都带时间范围，避免大表全表扫描。
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import streamlit as st

from admin import format as fmt
from admin import permissions, service
from utils.labels import (
    EVENT_CN,
    HANDOFF_STATUS_CN,
    INTENT_CN,
    PRIORITY_CN,
    STATUS_CN,
    label,
)

DEFAULT_DAYS = 7


def _default_range() -> tuple[date, date]:
    today = date.today()
    return today - timedelta(days=DEFAULT_DAYS - 1), today


def _page_size(key: str) -> int:
    return int(st.session_state.get(key) or fmt.DEFAULT_PAGE_SIZE)


def _current_page(key: str) -> int:
    return int(st.session_state.get(fmt.page_state_key(key)) or 1)


def _filter_box(state_key: str, fields: dict[str, Any]) -> dict[str, Any]:
    """把表单结果写进 session_state；未提交时沿用上一次的条件。"""
    if state_key not in st.session_state:
        start, end = _default_range()
        st.session_state[state_key] = {
            **{name: "" for name in fields},
            "start": f"{start} 00:00:00",
            "end": f"{end} 23:59:59",
        }
    return dict(st.session_state[state_key])


def _render_handoff_context(raw_context: Any) -> None:
    """默认展示交接摘要，原始脱敏 JSON 只在折叠区按需查看。"""
    context = fmt.mask_json(fmt.parse_json(raw_context))
    st.table(fmt.handoff_summary(context), border="horizontal", width="content")
    with st.expander("原始上下文（已脱敏）", expanded=False):
        st.json(context)


def _session_tab() -> None:
    st.markdown("#### 会话记录")
    with st.form("records_session_form"):
        col1, col2, col3 = st.columns(3)
        session_id = col1.text_input("会话 ID", max_chars=64, placeholder="精确匹配")
        user_id = col2.text_input("用户 ID", max_chars=64, placeholder="精确匹配")
        agent = col3.text_input("坐席工号", max_chars=64, placeholder="接管过该会话的坐席")
        col4, col5 = st.columns(2)
        only_handoff = col4.checkbox("仅看转人工会话")
        dates = col5.date_input("时间范围", value=_default_range(), key="records_session_dates")
        if st.form_submit_button("查询", icon=":material/search:"):
            start, end = fmt.date_range_or_default(dates, DEFAULT_DAYS)
            st.session_state.records_session_filters = {
                "session_id": session_id.strip(),
                "user_id": user_id.strip(),
                "agent": agent.strip(),
                "only_handoff": only_handoff,
                "start": start,
                "end": end,
            }
            fmt.reset_page("records_sessions")
    filters = _filter_box("records_session_filters",
                          {"session_id": "", "user_id": "", "agent": "", "only_handoff": False})
    page_size = _page_size("records_session_page_size")
    try:
        with st.spinner("加载会话记录…"):
            result = service.sessions(filters, _current_page("records_sessions"), page_size)
    except Exception as exc:  # noqa: BLE001 - 页面统一异常处理
        fmt.render_error(exc, "会话查询")
        return

    rows = result["rows"]
    safe_rows = [
        {
            "会话 ID": row.get("session_id"),
            "用户": row.get("user_id"),
            "消息数": int(row.get("msg_count") or 0),
            "人工消息": int(row.get("human_count") or 0),
            "首次消息": row.get("first_at"),
            "最后消息": row.get("last_at"),
        }
        for row in rows
    ]
    fmt.show_table(safe_rows, "会话记录列表")
    if permissions.can(permissions.require(permissions.QUERY_RECORDS).role,
                        permissions.EXPORT_CSV):
        fmt.download_csv(
            safe_rows,
            fmt.csv_filename("records_sessions"),
            label="导出当前页会话 CSV",
            key="records_sessions_export",
        )
    fmt.pager(result["total"], page_size, "records_sessions")
    if not rows:
        return

    options = [f"{row.get('session_id')} · 用户 {row.get('user_id')}" for row in rows]
    choice = st.selectbox("查看会话详情", options, key="records_session_choice")
    target = rows[options.index(choice)]
    try:
        detail = service.session_detail(str(target.get("session_id") or ""),
                                        str(target.get("user_id") or ""))
    except Exception as exc:  # noqa: BLE001
        fmt.render_error(exc, "会话详情加载")
        return

    st.caption(f"会话 {target.get('session_id')} · 用户 {target.get('user_id')}")
    for message in detail["messages"]:
        sender = str(message.get("sender_type") or "")
        role = "user" if sender == "user" else "assistant"
        avatar = ":material/person:" if role == "user" else ":material/support_agent:"
        with st.chat_message(role, avatar=avatar):
            st.markdown(fmt.mask_free_text(message.get("content")))
            who = {"user": "用户", "human": f"人工坐席 {message.get('sender_id') or ''}",
                   "agent": "AI 客服"}.get(sender, sender)
            st.caption(f"{who} · {message.get('created_at')}")

    handoff = detail.get("handoff")
    if handoff:
        with st.expander("最近一次转人工记录", expanded=False):
            st.write(fmt.mask_free_text(handoff.get("reason")))
            st.caption(
                f"状态 {label(HANDOFF_STATUS_CN, handoff.get('status'))} · "
                f"接管坐席 {handoff.get('assigned_agent') or '未分配'} · "
                f"置信度 {handoff.get('confidence')}"
            )
            _render_handoff_context(handoff.get("context_json"))


def _ticket_tab() -> None:
    st.markdown("#### 工单")
    with st.form("records_ticket_form"):
        col1, col2, col3 = st.columns(3)
        ticket_no = col1.text_input("工单号", max_chars=32, placeholder="精确匹配")
        user_id = col2.text_input("用户 ID", max_chars=64)
        assignee = col3.text_input("坐席工号", max_chars=64)
        col4, col5, col6 = st.columns(3)
        status = col4.selectbox("状态", ["", *STATUS_CN],
                                format_func=lambda value: "全部" if not value else STATUS_CN[value])
        priority = col5.selectbox("优先级", ["", *PRIORITY_CN],
                                  format_func=lambda value: "全部" if not value else PRIORITY_CN[value])
        dates = col6.date_input("时间范围", value=_default_range(), key="records_ticket_dates")
        if st.form_submit_button("查询", icon=":material/search:"):
            start, end = fmt.date_range_or_default(dates, DEFAULT_DAYS)
            st.session_state.records_ticket_filters = {
                "ticket_no": ticket_no.strip(), "user_id": user_id.strip(),
                "assignee": assignee.strip(), "status": status, "priority": priority,
                "start": start, "end": end,
            }
            fmt.reset_page("records_tickets")
    filters = _filter_box("records_ticket_filters",
                          {"ticket_no": "", "user_id": "", "assignee": "", "status": "", "priority": ""})
    page_size = _page_size("records_ticket_page_size")
    try:
        with st.spinner("加载工单…"):
            result = service.tickets(filters, _current_page("records_tickets"), page_size)
    except Exception as exc:  # noqa: BLE001
        fmt.render_error(exc, "工单查询")
        return

    rows = result["rows"]
    safe_rows = [
        {
            "工单号": row.get("ticket_no"),
            "用户": row.get("user_id"),
            "意图": label(INTENT_CN, row.get("intent")),
            "优先级": label(PRIORITY_CN, row.get("priority")),
            "状态": label(STATUS_CN, row.get("status")),
            "处理人": row.get("assignee") or "未分配",
            "创建时间": row.get("created_at"),
        }
        for row in rows
    ]
    fmt.show_table(safe_rows, "工单列表")
    if permissions.can(permissions.require(permissions.QUERY_RECORDS).role,
                        permissions.EXPORT_CSV):
        fmt.download_csv(
            safe_rows,
            fmt.csv_filename("records_tickets"),
            label="导出当前页工单 CSV",
            key="records_tickets_export",
        )
    fmt.pager(result["total"], page_size, "records_tickets")
    if not rows:
        return

    options = [f"{row.get('ticket_no')} · {label(STATUS_CN, row.get('status'))}" for row in rows]
    choice = st.selectbox("查看工单详情", options, key="records_ticket_choice")
    target = rows[options.index(choice)]
    st.markdown(f"##### {target.get('ticket_no')}")
    st.write(fmt.mask_free_text(target.get("summary")))
    st.caption(
        f"用户 {target.get('user_id')} · 会话 {target.get('session_id') or '-'} · "
        f"关联订单 {target.get('related_order_id') or '-'}"
    )
    try:
        events = service.ticket_detail(int(target.get("ticket_id") or 0))
    except Exception as exc:  # noqa: BLE001
        fmt.render_error(exc, "工单流转记录加载")
        return
    if not events:
        st.caption("暂无流转记录")
    for event in events:
        with st.container(border=True):
            st.markdown(f"**{label(EVENT_CN, event.get('event_type'))}**")
            if event.get("from_status") or event.get("to_status"):
                st.caption(
                    f"{label(STATUS_CN, event.get('from_status'))} → "
                    f"{label(STATUS_CN, event.get('to_status'))}"
                )
            if event.get("detail"):
                st.text(fmt.mask_free_text(event.get("detail")))
            st.caption(f"{event.get('operator') or 'system'} · {event.get('created_at')}")


def _handoff_tab() -> None:
    st.markdown("#### 转人工记录")
    with st.form("records_handoff_form"):
        col1, col2, col3 = st.columns(3)
        handoff_id = col1.text_input("转人工 ID", max_chars=32, placeholder="精确匹配")
        session_id = col2.text_input("会话 ID", max_chars=64)
        user_id = col3.text_input("用户 ID", max_chars=64)
        col4, col5, col6 = st.columns(3)
        agent = col4.text_input("接管坐席", max_chars=64)
        status = col5.selectbox("状态", ["", *HANDOFF_STATUS_CN],
                                format_func=lambda value: "全部" if not value else HANDOFF_STATUS_CN[value])
        dates = col6.date_input("时间范围", value=_default_range(), key="records_handoff_dates")
        if st.form_submit_button("查询", icon=":material/search:"):
            start, end = fmt.date_range_or_default(dates, DEFAULT_DAYS)
            st.session_state.records_handoff_filters = {
                "handoff_id": handoff_id.strip(), "session_id": session_id.strip(),
                "user_id": user_id.strip(), "agent": agent.strip(), "status": status,
                "start": start, "end": end,
            }
            fmt.reset_page("records_handoffs")
    filters = _filter_box("records_handoff_filters",
                          {"handoff_id": "", "session_id": "", "user_id": "", "agent": "", "status": ""})
    page_size = _page_size("records_handoff_page_size")
    try:
        with st.spinner("加载转人工记录…"):
            result = service.handoffs(filters, _current_page("records_handoffs"), page_size)
    except Exception as exc:  # noqa: BLE001
        fmt.render_error(exc, "转人工记录查询")
        return

    rows = result["rows"]
    safe_rows = [
        {
            "转人工 ID": row.get("handoff_id"),
            "会话": row.get("session_id"),
            "用户": row.get("user_id"),
            "原因": fmt.mask_free_text(row.get("reason"), 60),
            "状态": label(HANDOFF_STATUS_CN, row.get("status")),
            "接管坐席": row.get("assigned_agent") or "未分配",
            "创建时间": row.get("created_at"),
        }
        for row in rows
    ]
    fmt.show_table(safe_rows, "转人工记录列表")
    if permissions.can(permissions.require(permissions.QUERY_RECORDS).role,
                        permissions.EXPORT_CSV):
        fmt.download_csv(
            safe_rows,
            fmt.csv_filename("records_handoffs"),
            label="导出当前页转人工 CSV",
            key="records_handoffs_export",
        )
    fmt.pager(result["total"], page_size, "records_handoffs")
    if not rows:
        return

    options = [f"{row.get('handoff_id')} · {label(HANDOFF_STATUS_CN, row.get('status'))}" for row in rows]
    choice = st.selectbox("查看转人工详情", options, key="records_handoff_choice")
    target = rows[options.index(choice)]
    try:
        detail = service.handoff_detail(str(target.get("handoff_id") or ""))
    except Exception as exc:  # noqa: BLE001
        fmt.render_error(exc, "转人工详情加载")
        return
    st.write(fmt.mask_free_text(detail.get("reason")))
    st.caption(
        f"会话 {detail.get('session_id')} · 用户 {detail.get('user_id')} · "
        f"队列 {detail.get('queue')} · 接管坐席 {detail.get('assigned_agent') or '未分配'} · "
        f"置信度 {detail.get('confidence')}"
    )
    _render_handoff_context(detail.get("context_json"))


def _system_tab() -> None:
    st.markdown("#### 系统运行信息")
    try:
        info = service.system_info()
    except Exception as exc:  # noqa: BLE001 - 越权时 render_error 会提示“没有该操作权限”
        fmt.render_error(exc, "系统信息加载")
        return
    probe = info["probe"]
    st.caption(
        f"数据库 {probe.get('db_name')} · 版本 {probe.get('db_version')} · "
        f"服务器时间 {probe.get('db_time')} · 会话 TTL {info['session_ttl_hours']} 小时 · "
        f"已配置登录账号 {info['configured_accounts']} 个"
        f"（顾客 {info['customer_accounts']}、坐席/管理 {info['agent_accounts']}）"
    )
    fmt.show_table(
        [
            {"表名": row["表名"], "行数": "不可读" if row["行数"] < 0 else row["行数"]}
            for row in info["tables"]
        ],
        "关键表行数",
    )


def render() -> None:
    principal = permissions.require(permissions.QUERY_RECORDS)
    st.title("后台信息查询")
    st.caption("所有查询均按服务端身份做数据范围收敛；列表分页加载，导出仅限管理员与主管。")
    labels = ["会话记录", "工单", "转人工记录"]
    can_view_system = permissions.can(principal.role, permissions.VIEW_SYSTEM_INFO)
    if can_view_system:
        labels.append("系统运行信息")
    tabs = st.tabs(labels)
    tab_session, tab_ticket, tab_handoff = tabs[:3]
    with tab_session:
        _session_tab()
    with tab_ticket:
        _ticket_tab()
    with tab_handoff:
        _handoff_tab()
    if can_view_system:
        with tabs[3]:
            _system_tab()
