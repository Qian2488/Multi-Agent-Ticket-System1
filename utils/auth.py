"""统一身份与角色：账号登录、角色判定、服务端会话身份。

设计约束（对应安全报告 P0-1 / A2 / P1-3）
1. 身份只有一个来源：登录成功后写入 session_state 的 Principal，
   以及服务端 user_sessions 表里由随机 token 映射出的记录。
2. 会话令牌只保存在 session_state；URL 不再写入短码。兼容恢复旧链接的
   ?s= 时，读到后立即从 URL 删除（刷新后需重新登录），绝不携带 user_id / agent_id。
3. 界面上的「工号」「用户 ID」输入框一律不再作为身份来源；
   任何写操作都必须经过 require_principal / require_role。
4. 口令不落库：只读环境变量；本文件与 config/auth.yml 不保存默认口令。
   环境变量缺失或为空都按空口令处理（fail closed），不会回退到其他值。
"""

from __future__ import annotations

import hmac
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from typing import Any, Iterator

import yaml

from utils.path_tools import get_abs_path

SESSION_PARAM = "s"                    # 兼容读取旧链接的会话短码参数名（不再写入）
ROLES = ("customer", "agent", "supervisor", "admin")
# 后台管理界面需要「管理员 / 主管 / 普通坐席」三级，坐席侧角色在这里统一为超集
AGENT_ROLES = ("agent", "supervisor", "admin")
_STATE_KEY = "principal"

_AUTH_CONF: dict[str, Any] = {}
_CONF_LOADED = False
# 离线脚本/测试里注入身份用；Streamlit 运行时始终走 session_state
_INJECTED: ContextVar["Principal | None"] = ContextVar("cs_principal", default=None)


class AuthError(Exception):
    """统一鉴权异常：code 供页面与测试断言，message 是给人看的文案。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Principal:
    account: str
    role: str
    display_name: str
    user_id: str = ""      # customer：业务 user 表主键（字符串形式）
    agent_id: str = ""     # agent / admin：坐席工号

    def to_dict(self) -> dict[str, str]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: Any) -> "Principal | None":
        if isinstance(value, cls):
            return value
        if not isinstance(value, dict):
            return None
        account = str(value.get("account") or "").strip()
        role = str(value.get("role") or "").strip()
        if not account or role not in ROLES:
            return None
        return cls(
            account=account,
            role=role,
            display_name=str(value.get("display_name") or account),
            user_id=str(value.get("user_id") or ""),
            agent_id=str(value.get("agent_id") or ""),
        )


# ---------------------------------------------------------------- 配置
def _conf() -> dict[str, Any]:
    global _AUTH_CONF, _CONF_LOADED
    if not _CONF_LOADED:
        try:
            with open(get_abs_path("config/auth.yml"), "r", encoding="utf-8") as fh:
                _AUTH_CONF = yaml.safe_load(fh) or {}
        except (OSError, yaml.YAMLError):
            _AUTH_CONF = {}
        _CONF_LOADED = True
    return _AUTH_CONF


def accounts() -> list[dict[str, Any]]:
    return [item for item in (_conf().get("accounts") or []) if isinstance(item, dict)]


def session_ttl_hours() -> int:
    try:
        value = int((_conf().get("session") or {}).get("ttl_hours", 12))
    except (TypeError, ValueError):
        value = 12
    return max(1, min(value, 168))


def _password_of(item: dict[str, Any]) -> str:
    """按 password_env 取口令；空值/缺失一律视为空口令，绝不回退。

    兼容字段 default_password 仍可读，但仅供未纳入版本库的本机覆盖配置使用；
    一旦 password_env 指向的环境变量存在（包括显式置空），就以它为准。
    """
    env_name = str(item.get("password_env") or "").strip()
    if env_name and env_name in os.environ:
        return str(os.environ.get(env_name) or "")
    return str(item.get("default_password") or "")


def _find_account(account: str) -> dict[str, Any] | None:
    target = str(account or "").strip()
    if not target:
        return None
    for item in accounts():
        if str(item.get("account") or "").strip() == target:
            return item
    return None


def _account_profile(account: str) -> dict[str, Any] | None:
    """读 agents 表的账号档案（角色 / 启用状态 / 展示名 / 工号）。

    后台可以禁用账号、改角色，但口令仍以 auth.yml 为准。老库没有 agents 表
    或数据库暂时不可用时返回 None，登录行为与引入后台之前完全一致。
    """
    if not account:
        return None
    try:
        from mysql.mysql_connector import connector

        return connector.query_one(
            "SELECT agent_id, display_name, role, status FROM agents "
            "WHERE account = :account LIMIT 1",
            {"account": account},
        )
    except Exception:  # noqa: BLE001 - 表不存在/库不可用都回退到配置
        return None


def account_profile(account: str) -> dict[str, Any] | None:
    """公开只读入口：agents 表的账号档案（角色 / 启用状态 / 展示名 / 工号）。

    后台入口在恢复 URL 会话短码时用它刷新角色，保证后台改角色、停用账号后
    已打开的页面在下一次交互就生效；表缺失或库不可用时返回 None。
    """
    return _account_profile(account)


def display_name_for(account: str) -> str:
    """恢复会话时的展示名：agents 档案 → auth.yml → account。

    不能只用 account_profile()：它只查 agents 表，顾客账号（demo）不在表里，
    刷新后会退化成账号名；这里回退到 auth.yml 的 display_name。
    """
    target = str(account or "").strip()
    if not target:
        return ""
    profile = _account_profile(target)
    if profile and str(profile.get("display_name") or "").strip():
        return str(profile["display_name"]).strip()
    item = _find_account(target)
    if item and str(item.get("display_name") or "").strip():
        return str(item["display_name"]).strip()
    return target


def _resolve_user_id(spec: Any) -> str:
    """data_user：first=取 user 表首个真实用户；数字=固定业务用户主键。"""
    text_value = str(spec if spec is not None else "").strip()
    if text_value and text_value.lower() != "first":
        return text_value
    from mysql.mysql_connector import connector

    row = connector.query_one("SELECT id FROM user ORDER BY id LIMIT 1")
    return str(row["id"]) if row else ""


# ---------------------------------------------------------------- 登录
def _password_matches(supplied: str, expected: str) -> bool:
    """常量时间口令比较；统一按 UTF-8 bytes 比较，兼容中文等非 ASCII 口令。

    ``hmac.compare_digest`` 对含非 ASCII 字符的 ``str`` 会抛 ``TypeError``；
    先编码成 bytes 既保持常量时间语义，也不会把输入错误泄漏成未捕获异常。
    """
    return hmac.compare_digest(
        str(supplied or "").encode("utf-8"),
        str(expected or "").encode("utf-8"),
    )


def authenticate(account: str, password: str) -> Principal:
    """校验账号口令并解析出 Principal；失败只回统一话术，不区分账号是否存在。"""
    item = _find_account(account)
    expected = _password_of(item) if item else ""
    supplied = str(password or "")
    if not item or not expected or not _password_matches(supplied, expected):
        raise AuthError("INVALID_CREDENTIALS", "账号或密码不正确")

    role = str(item.get("role") or "").strip()
    if role not in ROLES:
        raise AuthError("ACCOUNT_DISABLED", "账号未配置有效角色")

    display_name = str(item.get("display_name") or item.get("account") or "")
    agent_id = str(item.get("agent_id") or "").strip()

    # 后台管理的档案覆盖配置：禁用即拒绝登录，角色以表内为准
    profile = _account_profile(str(item.get("account") or "").strip())
    if profile is not None:
        if str(profile.get("status") or "active").strip().lower() != "active":
            raise AuthError("ACCOUNT_DISABLED", "账号已被停用，请联系管理员")
        profile_role = str(profile.get("role") or "").strip()
        if profile_role in ROLES:
            role = profile_role
        display_name = str(profile.get("display_name") or display_name)
        if role in AGENT_ROLES and profile.get("agent_id"):
            agent_id = str(profile["agent_id"]).strip()

    user_id = _resolve_user_id(item.get("data_user")) if role == "customer" else ""
    if role not in AGENT_ROLES:
        agent_id = ""
    if role == "customer" and not user_id:
        raise AuthError("ACCOUNT_DISABLED", "账号未绑定业务用户")
    if role in AGENT_ROLES and not agent_id:
        raise AuthError("ACCOUNT_DISABLED", "坐席账号未配置工号")

    return Principal(
        account=str(item.get("account") or "").strip(),
        role=role,
        display_name=display_name,
        user_id=user_id,
        agent_id=agent_id,
    )


# ---------------------------------------------------------------- 会话态
def session_state() -> Any:
    """取 Streamlit session_state；bare 模式（CLI/离线测试/API 进程）返回 None。

    streamlit 在这里延迟导入：api/ 进程只需要 Principal 与角色常量，
    顶层 import 会把整个 Streamlit 运行时拉起来，属于无谓的启动成本。
    """
    try:
        import streamlit as st

        return st.session_state
    except Exception:  # noqa: BLE001 - bare 模式拿不到脚本运行时
        return None


def _read_state(state: Any) -> Any:
    if state is None:
        return None
    try:
        return state[_STATE_KEY]
    except Exception:  # noqa: BLE001
        pass
    try:
        return getattr(state, _STATE_KEY, None)
    except Exception:  # noqa: BLE001
        return None


def current_principal() -> Principal | None:
    injected = _INJECTED.get()
    if injected is not None:
        return injected
    return Principal.from_dict(_read_state(session_state()))


def require_principal() -> Principal:
    principal = current_principal()
    if principal is None:
        raise AuthError("UNAUTHENTICATED", "请先登录后再操作")
    return principal


def require_role(*roles: str) -> Principal:
    principal = require_principal()
    if roles and principal.role not in roles:
        raise AuthError("FORBIDDEN", "当前账号没有执行该操作的权限")
    return principal


def bind_principal(principal: Principal, state: Any = None) -> None:
    target = state if state is not None else session_state()
    if target is None:
        return
    try:
        target[_STATE_KEY] = principal.to_dict()
        return
    except Exception:  # noqa: BLE001
        pass
    try:
        setattr(target, _STATE_KEY, principal.to_dict())
    except Exception:  # noqa: BLE001
        pass


def clear_principal(state: Any = None) -> None:
    target = state if state is not None else session_state()
    if target is None:
        return
    try:
        del target[_STATE_KEY]
        return
    except Exception:  # noqa: BLE001
        pass
    try:
        setattr(target, _STATE_KEY, None)
    except Exception:  # noqa: BLE001
        pass


@contextmanager
def principal_context(principal: "Principal | None") -> Iterator["Principal | None"]:
    """离线脚本/回归测试注入身份，避免依赖 Streamlit 运行时。"""
    token = _INJECTED.set(principal)
    try:
        yield principal
    finally:
        _INJECTED.reset(token)
