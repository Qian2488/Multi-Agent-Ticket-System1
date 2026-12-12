"""用户查询：脱敏资料、最近活跃、会话/工单/转人工历史。

口径
    - 账号支持精确匹配（打码展示后仍可按完整账号反查），昵称支持模糊匹配；
    - 手机号在 SQL 里就拼成脱敏串，password_hash / 完整地址永不查询；
    - 「最近活跃」取会话、转人工、工单三张表的最大时间。
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import streamlit as st

from admin import format as fmt
from admin import permissions, service
from utils.labels import (
    GENDER_CN,
    HANDOFF_STATUS_CN,
    INTENT_CN,
    PRIORITY_CN,
    STATUS_CN,
    label,
    user_status_cn,
)


def _filters() -> dict[str, Any]:
    if "admin_user_filters" not in st.session_state:
        st.session_state.admin_user_filters = {
            "account": "", "user_id": "", "nickname": "", "status": "",
            "start": "", "end": "",
        }
    with st.form("admin_user_form"):
        col1, col2, col3 = st.columns(3)
        account = col1.text_input("账号", max_chars=50, placeholder="完整账号，精确匹配")
        user_id = col2.text_input("用户 ID", max_chars=20, placeholder="数字主键")
        nickname = col3.text_input("昵称", max_chars=50, placeholder="模糊匹配")
        col4, col5, col6 = st.columns(3)
        status = col4.selectbox("状态", ["", "1", "0"],
                                format_func=lambda value: "全部" if not value else user_status_cn(value))
        by_time = col5.checkbox("按注册时间筛选")
        dates = col6.date_input(
            "注册时间",
            value=(date.today() - timedelta(days=29), date.today()),
            disabled=not by_time,
            key="admin_user_dates",
        )
        if st.form_submit_button("查询", icon=":material/search:"):
            start_at = end_at = ""
            if by_time:
                start_at, end_at = fmt.date_range_or_default(dates, 30)
            st.session_state.admin_user_filters = {
                "account": account.strip(),
                "user_id": user_id.strip(),
                "nickname": nickname.strip(),
                "status": status,
                "start": start_at,
                "end": end_at,
            }
            fmt.reset_page("admin_users")
    return dict(st.session_state.admin_user_filters)


def _detail(user_id: str) -> None:
    try:
        detail = service.user_detail(user_id)
    except Exception as exc:  # noqa: BLE001 - 页面统一异常处理
        fmt.render_error(exc, "用户详情加载")
        return

    profile = detail["profile"]
    st.markdown(f"##### 用户 {profile.get('id')}")
    first, second, third = st.columns(3)
    first.metric("账号", fmt.mask_account(profile.get("username")), border=True)
    second.metric("手机号", profile.get("phone_masked") or "-", border=True)
    third.metric("状态", user_status_cn(profile.get("status")), border=True)
    st.caption(
        f"最近活跃：{detail['last_active'] or '-'}",
        help="取会话消息、转人工记录与工单记录中的最新时间，按完整日期时间展示。",
    )
    st.caption(
        f"昵称 {fmt.mask_free_text(profile.get('nickname'), 50) or '-'} · "
        f"性别 {label(GENDER_CN, profile.get('gender'), '未知')} · "
        f"年龄 {profile.get('age') or '-'} · 注册于 {profile.get('created_at')}"
    )

    tab_session, tab_ticket, tab_handoff = st.tabs(["会话记录", "工单记录", "转人工历史"])
    with tab_session:
        fmt.show_table(
            [
                {
                    "会话 ID": row.get("session_id"),
                    "消息数": int(row.get("msg_count") or 0),
                    "首次消息": row.get("first_at"),
                    "最后消息": row.get("last_at"),
                }
                for row in detail["sessions"]
            ],
            "用户会话记录",
        )
    with tab_ticket:
        fmt.show_table(
            [
                {
                    "工单号": row.get("ticket_no"),
                    "意图": label(INTENT_CN, row.get("intent")),
                    "状态": label(STATUS_CN, row.get("status")),
                    "优先级": label(PRIORITY_CN, row.get("priority")),
                    "处理人": row.get("assignee") or "未分配",
                    "创建时间": row.get("created_at"),
                }
                for row in detail["tickets"]
            ],
            "用户工单记录",
        )
    with tab_handoff:
        fmt.show_table(
            [
                {
                    "转人工 ID": row.get("handoff_id"),
                    "会话": row.get("session_id"),
                    "状态": label(HANDOFF_STATUS_CN, row.get("status")),
                    "接管坐席": row.get("assigned_agent") or "未分配",
                    "创建时间": row.get("created_at"),
                }
                for row in detail["handoffs"]
            ],
            "用户转人工历史",
        )


def render() -> None:
    st.title("用户查询")
    st.caption("手机号、账号一律脱敏展示；密码哈希与完整地址不参与查询，也不会出现在导出里。")
    filters = _filters()
    page_size = int(st.session_state.get("admin_user_page_size") or fmt.DEFAULT_PAGE_SIZE)
    page_no = int(st.session_state.get(fmt.page_state_key("admin_users")) or 1)
    try:
        with st.spinner("加载用户列表…"):
            result = service.users(filters, page_no, page_size)
    except Exception as exc:  # noqa: BLE001
        fmt.render_error(exc, "用户查询")
        return

    rows = result["rows"]
    safe_rows = [
        {
            "用户 ID": row.get("id"),
            "账号": fmt.mask_account(row.get("username")),
            "昵称": fmt.mask_free_text(row.get("nickname"), 50),
            "性别": label(GENDER_CN, row.get("gender"), "未知"),
            "状态": user_status_cn(row.get("status")),
            "注册时间": row.get("created_at"),
            "更新时间": row.get("updated_at"),
        }
        for row in rows
    ]
    fmt.show_table(safe_rows, "用户列表")
    principal = permissions.require(permissions.QUERY_USERS)
    if permissions.can(principal.role, permissions.EXPORT_CSV):
        fmt.download_csv(
            safe_rows,
            fmt.csv_filename("admin_users"),
            label="导出当前页用户 CSV",
            key="admin_users_export",
        )
    fmt.pager(result["total"], page_size, "admin_users")
    if not rows:
        return

    options = [f"{row.get('id')} · {fmt.mask_account(row.get('username'))}" for row in rows]
    choice = st.selectbox("查看用户详情", options, key="admin_user_choice")
    _detail(str(rows[options.index(choice)].get("id")))
