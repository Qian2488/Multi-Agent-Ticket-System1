"""后台权限矩阵：菜单可见性、操作权限、数据范围。

约束（对应需求「禁止通过前端参数伪造身份」）
1. 身份只来自 utils.auth.current_principal()，页面筛选参数不参与鉴权。
2. 服务层每个方法都调用 require(action)，越权在这里抛 AuthError，而不是只靠隐藏菜单。
3. 每次 require 都回查 agents.status：账号在后台被停用后，已登录页面下一次操作即被拒绝。
"""

from __future__ import annotations

from typing import Any

from utils import auth
from utils.auth import AuthError, Principal
from utils.labels import ROLE_CN

MENU_DASHBOARD = "数据看板"
MENU_RECORDS = "后台信息查询"
MENU_USERS = "用户查询"
MENU_AGENTS = "坐席管理"
MENU_PERMISSIONS = "权限管理"
MENU_AUDIT = "操作日志"
MENU_SYSTEM = "系统信息"

MENUS = (
    MENU_DASHBOARD,
    MENU_RECORDS,
    MENU_USERS,
    MENU_AGENTS,
    MENU_PERMISSIONS,
    MENU_AUDIT,
    MENU_SYSTEM,
)

MENU_ACCESS: dict[str, tuple[str, ...]] = {
    "admin": MENUS,
    "supervisor": (MENU_DASHBOARD, MENU_RECORDS, MENU_USERS, MENU_AGENTS, MENU_AUDIT),
    "agent": (MENU_DASHBOARD,),
}

# 操作动作常量：服务层与页面共用，避免各处手写字符串拼错后静默失效
VIEW_DASHBOARD = "view_dashboard"
QUERY_RECORDS = "query_records"
QUERY_USERS = "query_users"
EXPORT_CSV = "export_csv"
VIEW_AGENTS = "view_agents"
REASSIGN_HANDOFF = "reassign_handoff"
REASSIGN_TICKET = "reassign_ticket"
MANAGE_AGENT_STATUS = "manage_agent_status"
ASSIGN_ROLE = "assign_role"
VIEW_AUDIT = "view_audit"
VIEW_SYSTEM_INFO = "view_system_info"
# 控制端专用：切换当前生效的模型提供方（会写回 config/model.yml，需重启对话进程才生效）
SWITCH_CHAT_PROVIDER = "switch_chat_provider"

ALL_ACTIONS = frozenset({
    VIEW_DASHBOARD, QUERY_RECORDS, QUERY_USERS, EXPORT_CSV, VIEW_AGENTS,
    REASSIGN_HANDOFF, REASSIGN_TICKET, MANAGE_AGENT_STATUS, ASSIGN_ROLE,
    VIEW_AUDIT, VIEW_SYSTEM_INFO, SWITCH_CHAT_PROVIDER,
})

ACTION_ACCESS: dict[str, frozenset[str]] = {
    "admin": ALL_ACTIONS,
    "supervisor": frozenset({
        VIEW_DASHBOARD, QUERY_RECORDS, QUERY_USERS, EXPORT_CSV,
        VIEW_AGENTS, REASSIGN_HANDOFF, VIEW_AUDIT,
    }),
    "agent": frozenset({VIEW_DASHBOARD}),
}

# 能看全量数据的角色；其余角色一律只看自己经手的数据
FULL_SCOPE_ROLES = ("admin", "supervisor")


def menus_for(role: str) -> list[str]:
    """按角色返回可见菜单，顺序与 MENUS 一致。"""
    allowed = set(MENU_ACCESS.get(str(role or ""), ()))
    return [menu for menu in MENUS if menu in allowed]


def can(role: str, action: str) -> bool:
    return action in ACTION_ACCESS.get(str(role or ""), frozenset())


def data_scope(principal: Principal) -> str:
    """all = 看全量；self = 只看本人经手（assignee / assigned_agent = 本人）。"""
    return "all" if principal.role in FULL_SCOPE_ROLES else "self"


def _agent_status(account: str) -> str:
    """回查 agents 档案状态；表缺失或库不可用时返回空串（不阻断登录态）。"""
    if not account:
        return ""
    try:
        from mysql.mysql_connector import connector

        row = connector.query_one(
            "SELECT status FROM agents WHERE account = :account LIMIT 1",
            {"account": account},
        )
    except Exception:  # noqa: BLE001 - 老库无 agents 表时按配置放行
        return ""
    return str((row or {}).get("status") or "").strip().lower()


def require(action: str) -> Principal:
    """服务层统一入口：先确认已登录+角色合法，再判动作权限，最后确认账号仍启用。"""
    principal = auth.require_role(*auth.AGENT_ROLES)
    if not can(principal.role, action):
        raise AuthError("FORBIDDEN", "当前角色没有该操作权限")
    if _agent_status(principal.account) == "disabled":
        auth.clear_principal()
        raise AuthError("ACCOUNT_DISABLED", "账号已被停用，请重新登录")
    return principal


def role_matrix() -> list[dict[str, Any]]:
    """权限管理页展示用：角色 × 数据范围 × 可见菜单 × 操作动作数。"""
    rows: list[dict[str, Any]] = []
    for role in ("admin", "supervisor", "agent"):
        actions = ACTION_ACCESS.get(role, frozenset())
        rows.append({
            "角色": ROLE_CN.get(role, role),
            "角色标识": role,
            "数据范围": "全量" if role in FULL_SCOPE_ROLES else "仅本人",
            "可见菜单": "、".join(menus_for(role)) or "无",
            "可执行操作数": len(actions),
            "敏感操作": "、".join(sorted({
                name for name in (MANAGE_AGENT_STATUS, ASSIGN_ROLE, REASSIGN_TICKET,
                                  SWITCH_CHAT_PROVIDER)
                if name in actions
            })) or "无",
        })
    return rows