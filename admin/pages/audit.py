"""操作日志：按操作人/动作/结果/时间查询后台关键操作审计。

管理员看全量；主管只能看到自己产生的记录（服务层用 operator_account 收敛）。
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import streamlit as st

from admin import format as fmt
from admin import permissions, service
from utils.labels import ROLE_CN

RESULT_OPTIONS = {"ok": "成功", "denied": "被拒绝", "failed": "失败"}


def _filters() -> dict[str, Any]:
    if "admin_audit_filters" not in st.session_state:
        st.session_state.admin_audit_filters = {
            "operator": "", "action": "", "result": "",
            "start": f"{date.today() - timedelta(days=6)} 00:00:00",
            "end": f"{date.today()} 23:59:59",
        }
    with st.form("admin_audit_form"):
        col1, col2, col3 = st.columns(3)
        operator = col1.text_input("操作人账号", max_chars=64, placeholder="精确匹配")
        action = col2.selectbox("动作", ["", *service.AUDIT_ACTIONS])
        result = col3.selectbox("结果", ["", *RESULT_OPTIONS],
                                format_func=lambda value: "全部" if not value else RESULT_OPTIONS[value])
        col4, col5 = st.columns(2)
        dates = col4.date_input(
            "时间范围", value=(date.today() - timedelta(days=6), date.today()),
            key="admin_audit_dates",
        )
        st.caption(
            "记录后台管理端（管理员/主管）发起的写操作；"
            "坐席台工单流转请在工单详情/流转记录查看。"
        )
        if st.form_submit_button("查询", icon=":material/search:"):
            start, end = fmt.date_range_or_default(dates, 7)
            st.session_state.admin_audit_filters = {
                "operator": operator.strip(), "action": action, "result": result,
                "start": start, "end": end,
            }
            fmt.reset_page("admin_audit")
    return dict(st.session_state.admin_audit_filters)


def render() -> None:
    permissions.require(permissions.VIEW_AUDIT)
    st.title("操作日志")
    st.caption(
        "记录后台管理端（管理员/主管）发起的写操作；"
        "坐席台工单流转请在工单详情/流转记录查看。"
    )
    filters = _filters()
    page_size = int(st.session_state.get("admin_audit_page_size") or fmt.DEFAULT_PAGE_SIZE)
    page_no = int(st.session_state.get(fmt.page_state_key("admin_audit")) or 1)
    try:
        with st.spinner("加载操作日志…"):
            result = service.audit_logs(filters, page_no, page_size)
    except Exception as exc:  # noqa: BLE001 - 页面统一异常处理
        fmt.render_error(exc, "操作日志查询")
        return

    rows = result["rows"]
    table_rows = [
        {
            "操作人": fmt.mask_account(row.get("operator_account")),
            "角色": ROLE_CN.get(str(row.get("operator_role") or ""), row.get("operator_role")),
            "工号": row.get("operator_agent_id") or "-",
            "动作": row.get("action"),
            "对象": f"{row.get('target_type')}:{row.get('target_id') or ''}",
            "结果": RESULT_OPTIONS.get(str(row.get("result") or ""), row.get("result")),
            "说明": fmt.mask_free_text(row.get("detail"), 120),
            "时间": row.get("created_at"),
        }
        for row in rows
    ]
    if table_rows:
        fmt.show_table(table_rows, "操作日志列表")
    else:
        fmt.show_empty(
            "暂无后台管理端写操作审计；坐席台工单流转请在工单详情/流转记录查看。"
        )
    fmt.pager(result["total"], page_size, "admin_audit")
