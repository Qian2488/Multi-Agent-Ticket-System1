"""权限管理：角色矩阵展示 + 角色分配 + 最近审计（仅管理员）。"""

from __future__ import annotations

from typing import Any

import streamlit as st

from admin import format as fmt
from admin import permissions, service
from utils.labels import AGENT_STATUS_CN, ROLE_CN, label


def _role_form(accounts: list[dict[str, Any]]) -> None:
    st.markdown("##### 角色分配")
    if not accounts:
        st.caption("还没有坐席档案，请先到「坐席管理」同步配置账号。")
        return
    by_id = {str(item["agent_id"]): item for item in accounts}
    options = list(by_id)

    def account_label(agent_id: str) -> str:
        item = by_id[agent_id]
        return (
            f"{agent_id} · {fmt.mask_account(item['account'])} · "
            f"{ROLE_CN.get(item['role'], item['role'])}"
        )

    choice = st.selectbox(
        "目标账号", options, format_func=account_label, key="admin_role_target",
    )
    target = by_id[choice]
    role = st.selectbox(
        "分配角色", ["agent", "supervisor", "admin"],
        format_func=lambda value: ROLE_CN.get(value, value),
        key="admin_role_value",
    )
    reason = st.text_input("变更原因", max_chars=100, key="admin_role_reason")
    confirm = st.checkbox("我确认执行角色变更", key="admin_role_confirm")
    if st.button("保存角色", type="primary", disabled=not confirm,
                 key="admin_role_submit", width="stretch"):
        try:
            service.assign_role(target["agent_id"], role, reason)
        except Exception as exc:  # noqa: BLE001 - 页面统一异常处理
            fmt.render_error(exc, "角色分配")
        else:
            st.success(
                f"{fmt.mask_account(target['account'])} 已调整为 {ROLE_CN.get(role, role)}"
            )
            st.rerun()


def render() -> None:
    permissions.require(permissions.ASSIGN_ROLE)
    st.title("权限管理")
    st.caption("角色决定菜单可见性、数据范围与写操作权限；身份只认服务端会话，前端参数不参与鉴权。")

    st.markdown("##### 角色权限矩阵")
    matrix = permissions.role_matrix()
    fmt.show_table(
        [
            {key: value for key, value in row.items() if key != "敏感操作"}
            for row in matrix
        ],
        "角色权限矩阵",
    )
    with st.expander("敏感操作明细", expanded=False):
        fmt.show_table(
            [{"角色": row["角色"], "敏感操作": row["敏感操作"]} for row in matrix],
            "角色敏感操作",
        )

    st.divider()
    try:
        accounts = service.agent_accounts()
    except Exception as exc:  # noqa: BLE001
        fmt.render_error(exc, "账号列表加载")
        accounts = []

    left, right = st.columns([1, 1])
    with left:
        _role_form(accounts)
    with right:
        st.markdown("##### 账号状态一览")
        fmt.show_table(
            [
                {
                    "工号": item["agent_id"],
                    "账号": fmt.mask_account(item["account"]),
                    "角色": ROLE_CN.get(item["role"], item["role"]),
                    "启用状态": label(AGENT_STATUS_CN, item["status"]),
                }
                for item in accounts
            ],
            "账号状态一览",
        )
        st.caption("账号启停请在「坐席管理」页操作，变更会写入操作日志。")

    st.divider()
    st.markdown("##### 最近 20 条关键操作")
    try:
        audits = service.recent_audits(20)
    except Exception as exc:  # noqa: BLE001
        fmt.render_error(exc, "审计记录加载")
        return
    fmt.show_table(
        [
            {
                "操作人": fmt.mask_account(row.get("operator_account")),
                "角色": ROLE_CN.get(str(row.get("operator_role") or ""), row.get("operator_role")),
                "动作": row.get("action"),
                "对象": f"{row.get('target_type')}:{row.get('target_id') or ''}",
                "结果": row.get("result"),
                "时间": row.get("created_at"),
            }
            for row in audits
        ],
        "最近审计记录",
    )
