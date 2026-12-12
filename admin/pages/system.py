"""系统信息：运行环境与关键表行数；公告/系统配置只留入口，不写冗余逻辑。"""

from __future__ import annotations

import streamlit as st

from admin import format as fmt
from admin import permissions, service


def render() -> None:
    permissions.require(permissions.VIEW_SYSTEM_INFO)
    st.title("系统信息")
    st.caption("只展示运行所需的最小信息：数据库版本、表行数与会话配置，不含任何口令或连接串。")

    with st.container(horizontal=True, vertical_alignment="center"):
        if st.button("刷新信息", icon=":material/refresh:", key="admin_system_refresh"):
            st.rerun()
        run_check = st.button(
            "运行系统自检",
            icon=":material/health_and_safety:",
            key="admin_system_self_check",
        )

    try:
        with st.spinner("读取系统信息…"):
            info = service.system_info()
    except Exception as exc:  # noqa: BLE001 - 页面统一异常处理
        fmt.render_error(exc, "系统信息加载")
        return

    probe = info["probe"]
    first, second, third = st.columns(3)
    first.metric("数据库", str(probe.get("db_name") or "-"), border=True)
    second.metric("数据库版本", str(probe.get("db_version") or "-"), border=True)
    third.metric("会话 TTL", f"{info['session_ttl_hours']} 小时", border=True)
    st.caption(
        f"服务器时间 {probe.get('db_time')} · "
        f"已配置登录账号 {info['configured_accounts']} 个"
        f"（顾客 {info['customer_accounts']}、坐席/管理 {info['agent_accounts']}） · "
        "口令只从环境变量读取，页面不展示。"
    )

    st.markdown("##### 关键表行数")
    fmt.show_table(
        [
            {"表名": row["表名"], "行数": "不可读" if row["行数"] < 0 else row["行数"]}
            for row in info["tables"]
        ],
        "关键表行数",
    )

    if run_check:
        with st.spinner("正在探测 API 与模型配置…"):
            check = service.system_self_check()
        health = check.get("health") or {}
        status = str(health.get("status") or "unknown")
        if check.get("error") or check.get("http_status", 0) >= 400 or status == "down":
            failure = check.get("error") or f"HTTP {check.get('http_status')}"
            st.error(f"自检失败：API {check.get('base_url')} {failure}")
        elif status == "degraded":
            st.warning(f"API 可用但已降级（{check.get('elapsed_ms')} ms）")
        else:
            st.success(f"API 自检通过（{check.get('elapsed_ms')} ms）")

        model = check.get("model") or {}
        st.markdown("##### 模型信息")
        st.table(
            {
                "配置提供方": model.get("configured_provider") or model.get("error") or "-",
                "配置模型": model.get("configured_model") or "-",
                "进程已加载提供方": model.get("provider") or "-",
                "进程已加载模型": model.get("model") or "-",
            },
            border="horizontal",
            width="content",
        )
        dependencies = health.get("dependencies") or {}
        if dependencies:
            st.markdown("##### API 依赖")
            dependency_rows = [
                {
                    "依赖": name,
                    "状态": item.get("status") if isinstance(item, dict) else "",
                    "详情": item.get("detail") if isinstance(item, dict) else "",
                }
                for name, item in dependencies.items()
            ]
            fmt.show_table(
                dependency_rows,
                "API 依赖自检",
            )

    st.divider()
    st.markdown("##### 公告 / 通知")
    st.info("规划中：公告与站内通知尚未确定需求，这里只保留入口，不建表、不写业务逻辑。")
    st.markdown("##### 系统配置")
    st.info("规划中：可配置项（会话 TTL、接待上限等）暂以配置文件为准，后台暂不提供在线修改。")
