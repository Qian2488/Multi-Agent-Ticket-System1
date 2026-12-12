"""数据看板：时间范围筛选、核心指标、趋势/分布图与 CSV 导出。"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import pandas as pd
import streamlit as st

from admin import format as fmt
from admin import permissions, service
from utils.labels import INTENT_CN, STATUS_CN, label

PRESETS = {"近 7 天": 7, "近 30 天": 30, "近 90 天": 90}


def _range() -> tuple[str, str]:
    today = date.today()
    preset = st.segmented_control(
        "时间范围", [*PRESETS, "自定义"], default="近 30 天", key="admin_dash_preset",
    ) or "近 30 天"
    if preset == "自定义":
        value = st.date_input(
            "日期区间",
            value=(today - timedelta(days=29), today),
            max_value=today,
            key="admin_dash_custom_range",
        )
    else:
        days = PRESETS[preset]
        value = (today - timedelta(days=days - 1), today)
    return fmt.date_range_or_default(value, default_days=30)


def _trend_frame(ticket_rows: list[dict[str, Any]], session_rows: list[dict[str, Any]],
                 handoff_rows: list[dict[str, Any]]) -> pd.DataFrame:
    merged: dict[str, dict[str, int]] = {}
    for name, rows in (("工单", ticket_rows), ("会话", session_rows), ("转人工", handoff_rows)):
        for row in rows:
            day = str(row.get("day") or "")
            if day:
                merged.setdefault(day, {})[name] = int(row.get("count") or 0)
    if not merged:
        return pd.DataFrame()
    frame = pd.DataFrame([
        {"日期": day, **values} for day, values in sorted(merged.items())
    ])
    for column in ("工单", "会话", "转人工"):
        if column not in frame:
            frame[column] = 0
    return frame[["日期", "工单", "会话", "转人工"]]


def _bar_frame(rows: list[dict[str, Any]], key: str, mapping: dict[str, str],
               label_name: str) -> pd.DataFrame:
    return pd.DataFrame([
        {label_name: label(mapping, row.get(key)), "数量": int(row.get("count") or 0)}
        for row in rows
    ])


def render() -> None:
    principal = permissions.require(permissions.VIEW_DASHBOARD)
    st.title("数据看板")
    st.caption("指标实时聚合自业务库；普通坐席只统计本人经手的工单与会话。")
    start, end = _range()
    if st.button("刷新指标", icon=":material/refresh:"):
        st.rerun()

    try:
        with st.spinner("正在聚合指标…"):
            data = service.dashboard(start, end)
    except Exception as exc:  # noqa: BLE001 - 页面统一异常处理
        fmt.render_error(exc, "指标加载")
        return

    totals = data["totals"]
    rates = data["rates"]
    first, second, third, fourth = st.columns(4)
    first.metric("用户总数", int(totals.get("total_users") or 0), border=True)
    second.metric("活跃用户", int(totals.get("active_users") or 0), border=True)
    third.metric("新增用户", int(totals.get("new_users") or 0), border=True)
    fourth.metric("会话量", int(totals.get("total_sessions") or 0), border=True)

    fifth, sixth, seventh, eighth = st.columns(4)
    fifth.metric("坐席数量", int(totals.get("total_agents") or 0),
                 f"启用 {int(totals.get('active_agents') or 0)}", border=True)
    sixth.metric("工单量", int(totals.get("total_tickets") or 0), border=True)
    seventh.metric("待接管队列", int(totals.get("queued_handoffs") or 0),
                   help="当前排队中的转人工会话（全时段）", border=True)
    eighth.metric("人工干预率", f"{rates['intervention']:.1f}%",
                  f"任务完成率 {rates['completion']:.1f}%", border=True,
                  help="发生过转人工的会话数 / 会话总数（同一会话多次转人工只算一次）")

    trend = _trend_frame(data["ticket_trend"], data["session_trend"], data["handoff_trend"])
    st.markdown("##### 工单 / 会话 / 转人工趋势")
    if trend.empty:
        fmt.show_empty("所选区间内没有趋势数据。")
    else:
        st.line_chart(trend, x="日期", y=["工单", "会话", "转人工"],
                      alt="工单与会话趋势")

    left, right = st.columns(2)
    with left:
        st.markdown("##### 工单状态分布")
        status_df = _bar_frame(data["ticket_status"], "status", STATUS_CN, "状态")
        if status_df.empty:
            fmt.show_empty("所选区间内没有工单。")
        else:
            st.bar_chart(status_df, x="状态", y="数量", alt="工单状态分布")
    with right:
        st.markdown("##### 工单意图分布")
        intent_df = _bar_frame(data["ticket_intent"], "intent", INTENT_CN, "意图")
        if intent_df.empty:
            fmt.show_empty("所选区间内没有工单。")
        else:
            st.bar_chart(intent_df, x="意图", y="数量", alt="工单意图分布")

    st.markdown("##### 坐席负载 Top 10")
    workload = pd.DataFrame([
        {"坐席": row.get("agent_id"), "工单量": int(row.get("tickets") or 0),
         "已完成": int(row.get("done") or 0)}
        for row in data["agent_workload"]
    ])
    if workload.empty:
        fmt.show_empty("所选区间内没有已分配的工单。")
    else:
        st.bar_chart(workload, x="坐席", y=["工单量", "已完成"], alt="坐席负载")

    if permissions.can(principal.role, permissions.EXPORT_CSV):
        try:
            export_rows = service.dashboard_tickets(start, end)
        except Exception as exc:  # noqa: BLE001
            fmt.render_error(exc, "导出数据准备")
        else:
            fmt.download_csv(
                [
                    {
                        "工单号": row.get("ticket_no"),
                        "用户": row.get("user_id"),
                        "意图": label(INTENT_CN, row.get("intent")),
                        "状态": label(STATUS_CN, row.get("status")),
                        "处理人": row.get("assignee") or "",
                        "创建时间": row.get("created_at"),
                    }
                    for row in export_rows
                ],
                f"dashboard_tickets_{start[:10]}_{end[:10]}.csv",
                key="admin_dash_export",
            )