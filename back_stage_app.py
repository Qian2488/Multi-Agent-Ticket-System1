"""云集商城 · 后台管理入口（独立 Streamlit 进程，默认 127.0.0.1:8503）。

分层约定
    back_stage_app.py   登录门禁 / 菜单导航 / 页面分发 / 数据库自检（只做壳）
    admin.pages.*       页面层：布局、表单、加载中/空数据/查询失败/权限不足状态
    admin.service       业务层：服务端鉴权、数据范围、写操作审计
    admin.repo          数据访问层：参数化 SQL、强制分页、敏感字段不查询

安全要点
    1. 身份只来自服务端 user_sessions 短码或登录表单，URL 与页面参数不参与鉴权；
    2. 每个页面入口都由 permissions.require(action) 复核角色与账号启用状态；
    3. 菜单只做展示过滤，越权访问会在服务层抛 AuthError，而不是靠隐藏入口。
"""

from __future__ import annotations

import time
from typing import Any

import streamlit as st

from admin import permissions, service
from admin.pages import agents as agents_page
from admin.pages import audit as audit_page
from admin.pages import dashboard as dashboard_page
from admin.pages import permissions as permissions_page
from admin.pages import records as records_page
from admin.pages import system as system_page
from admin.pages import users as users_page
from mysql import schema_admin
from mysql.mysql_connector import connector
from utils import auth
from utils.auth import AuthError, Principal
from utils.labels import ROLE_CN
from utils.logger_handler import get_logger
from utils.login_throttle import get_login_throttle, login_key
from utils.redact import scrub_text
from utils.session_store import SessionStore

logger = get_logger("admin")
session_store = SessionStore(connector)
login_throttle = get_login_throttle()

# 菜单 → 页面模块；页面模块只暴露 render()
PAGES: dict[str, Any] = {
    permissions.MENU_DASHBOARD: dashboard_page,
    permissions.MENU_RECORDS: records_page,
    permissions.MENU_USERS: users_page,
    permissions.MENU_AGENTS: agents_page,
    permissions.MENU_PERMISSIONS: permissions_page,
    permissions.MENU_AUDIT: audit_page,
    permissions.MENU_SYSTEM: system_page,
}


# ---------------------------------------------------------------- 登录态
def _principal_from_session_row(row: dict[str, Any]) -> Principal | None:
    """把 user_sessions 记录还原成 Principal，并以 agents 档案为准刷新角色。

    角色在后台可以被管理员调整，URL 里的旧短码不能继续沿用旧权限；
    账号停用则直接拒绝恢复，由调用方撤销短码。
    """
    account = str(row.get("account") or "").strip()
    role = str(row.get("role") or "").strip()
    agent_id = str(row.get("user_id") or "").strip()
    display_name = account
    if not account or role not in auth.AGENT_ROLES or not agent_id:
        return None
    profile = auth.account_profile(account)
    if profile is not None:
        if str(profile.get("status") or "active").strip().lower() != "active":
            return None
        profile_role = str(profile.get("role") or "").strip()
        if profile_role in auth.AGENT_ROLES:
            role = profile_role
        display_name = str(profile.get("display_name") or display_name)
        if profile.get("agent_id"):
            agent_id = str(profile["agent_id"]).strip()
    if role not in auth.AGENT_ROLES:
        return None
    return Principal(
        account=account,
        role=role,
        display_name=display_name or account,
        agent_id=agent_id,
    )


def _drop_url_token() -> None:
    """清除 URL 里的兼容短码：登录令牌只保留在 session_state。"""
    try:
        del st.query_params[auth.SESSION_PARAM]
    except Exception:  # noqa: BLE001 - 参数本来就不存在或后端不支持删除
        pass


def _restore_principal_from_url() -> None:
    """兼容读取旧链接里的 ?s=，读到后立即从 URL 删除；刷新需重新登录。"""
    token = str(st.query_params.get(auth.SESSION_PARAM) or "").strip()
    if not token:
        return
    # 先删除 URL 参数：即使短码无效/账号停用，也不会把令牌留在地址栏。
    _drop_url_token()
    if auth.current_principal() is not None:
        return
    row = session_store.resolve_session(token)
    if not row:
        return
    principal = _principal_from_session_row(row)
    if principal is None:
        try:
            session_store.revoke_session(token)
        except Exception:  # noqa: BLE001 - 撤销失败不影响回到登录页
            logger.warning("[back_stage] 撤销失效会话失败")
        return
    auth.bind_principal(principal)
    st.session_state.back_stage_session_token = token


def _init_state() -> None:
    _restore_principal_from_url()
    defaults: dict[str, Any] = {
        "admin_page": permissions.MENU_DASHBOARD,
        "back_stage_session_token": "",
        "admin_seen_at": 0.0,
        "admin_bootstrapped": False,
    }
    for key, value in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = value


def _refresh_principal() -> None:
    """按 agents 档案刷新当前登录态；账号被停用则立即退出。"""
    principal = auth.current_principal()
    if principal is None:
        return
    profile = auth.account_profile(principal.account)
    if profile is None:
        return
    if str(profile.get("status") or "active").strip().lower() != "active":
        _logout(revoke=True)
        st.session_state.admin_login_notice = "账号已被停用，请联系管理员"
        st.rerun()
    role = str(profile.get("role") or principal.role).strip()
    if role not in auth.AGENT_ROLES:
        role = principal.role
    agent_id = str(profile.get("agent_id") or principal.agent_id).strip()
    display_name = str(profile.get("display_name") or principal.display_name)
    if (role, agent_id, display_name) == (principal.role, principal.agent_id, principal.display_name):
        return
    auth.bind_principal(Principal(
        account=principal.account,
        role=role,
        display_name=display_name,
        agent_id=agent_id,
    ))


def _logout(revoke: bool = True) -> None:
    token = str(st.session_state.get("back_stage_session_token") or "")
    if revoke and token:
        try:
            session_store.revoke_session(token)
        except Exception:  # noqa: BLE001
            logger.warning("[back_stage] 注销服务端会话失败")
    auth.clear_principal()
    for key in ("back_stage_session_token", "admin_seen_at"):
        st.session_state.pop(key, None)
    try:
        del st.query_params[auth.SESSION_PARAM]
    except Exception:  # noqa: BLE001
        pass
    logger.info("[back_stage] 后台账号已退出登录")


def _handle_auth_error(exc: AuthError) -> None:
    """登录态类错误回到登录门禁；其余越权只在当前页提示。"""
    if exc.code in ("UNAUTHENTICATED", "ACCOUNT_DISABLED"):
        _logout(revoke=False)
        st.session_state.admin_login_notice = exc.message
        st.rerun()
    st.error(exc.message)


def _login_gate() -> None:
    """未登录一律不见后台页面；工号与角色只由登录账号映射，不接收页面输入。

    登录失败统一走 ``check → fail → reset`` 限速；非 ``AuthError`` 的意外异常
    只记录脱敏文本，页面固定话术，避免把堆栈/驱动细节带到浏览器。
    """
    if auth.current_principal() is not None:
        return
    notice = st.session_state.pop("admin_login_notice", "")
    st.markdown("### 后台管理登录")
    if notice:
        st.warning(notice)
    st.caption("仅限内部账号：管理员 admin、主管 supervisor1、坐席 agent1。")
    st.caption("口令可由 CS_ADMIN_PASSWORD / CS_SUPERVISOR_PASSWORD / CS_AGENT_PASSWORD 覆盖。")
    with st.form("back_stage_login", clear_on_submit=False):
        account = st.text_input("账号", max_chars=64, key="admin_login_account")
        password = st.text_input("密码", type="password", max_chars=128, key="admin_login_password")
        submitted = st.form_submit_button("登录", type="primary", width="stretch")
    if submitted:
        key = login_key(account)
        try:
            login_throttle.check(key)
        except AuthError as exc:
            logger.warning("[back_stage] 登录被限速 account=%s code=%s", account, exc.code)
            st.error(exc.message)
        else:
            try:
                principal = auth.authenticate(account, password)
            except AuthError as exc:
                login_throttle.fail(key)
                logger.warning("[back_stage] 登录失败 account=%s code=%s", account, exc.code)
                st.error(exc.message)
            except Exception as exc:  # noqa: BLE001 - 页面只显示通用话术
                logger.error(
                    "[back_stage] 登录未预期异常 account=%s detail=%s",
                    account,
                    scrub_text(exc),
                )
                st.error("登录失败，请稍后重试")
            else:
                login_throttle.reset(key)
                if principal.role not in auth.AGENT_ROLES:
                    st.error("该账号没有后台管理权限")
                else:
                    token = session_store.start_session(
                        principal.agent_id, principal.account, principal.role,
                        ttl_hours=auth.session_ttl_hours(),
                    )
                    auth.bind_principal(principal)
                    st.session_state.back_stage_session_token = token
                    st.session_state.admin_seen_at = time.time()
                    # 安全取舍：令牌只留在 session_state，不再写 URL。
                    logger.info("[back_stage] 登录 account=%s agent=%s role=%s",
                                principal.account, principal.agent_id, principal.role)
                    st.rerun()
    st.stop()


def _touch_session() -> None:
    """节流刷新 last_seen_at：后台打开期间，坐席在「坐席管理」里显示为在线。"""
    token = str(st.session_state.get("back_stage_session_token") or "")
    if not token:
        return
    now = time.time()
    if now - float(st.session_state.get("admin_seen_at") or 0) < 60:
        return
    try:
        session_store.touch_session(token)
    except Exception:  # noqa: BLE001 - 心跳失败不影响后台使用
        logger.warning("[back_stage] 会话心跳更新失败")
    st.session_state.admin_seen_at = now


# ---------------------------------------------------------------- 页面壳
def _render_model_switch(principal: Principal) -> bool:
    """控制端模型切换（侧边栏）：仅 admin 可见可操作。

    生效范围是「写回 config/model.yml + 重启对话进程」，不是进程内热替换：
    chat_model 等单例在导入期构造，agent / RAG / 中间件拿的是绑定引用，
    后台重建单例传不过去，只会让页面显示与实际调用不一致。
    因此这里只负责展示配置值/已加载值与提交，鉴权、探活、审计全在 service 层。
    返回是否渲染了控件（用于控制分隔线）。
    """
    if not permissions.can(principal.role, permissions.SWITCH_CHAT_PROVIDER):
        return False
    notice = st.session_state.pop("admin_model_switch_notice", None)
    st.markdown("##### 模型提供方")
    try:
        control = service.chat_provider_control()
    except AuthError as exc:
        st.error(exc.message)
        return True
    except Exception as exc:  # noqa: BLE001 - 侧边栏读取失败不应白屏
        logger.error("[back_stage] 模型提供方配置读取失败 error=%s", type(exc).__name__)
        st.caption("模型配置暂不可读，请检查 config/model.yml。")
        return True
    if notice:
        kind, text = notice
        if kind == "ok":
            st.success(text)
        else:
            st.error(text)
    st.caption(f"配置文件　{control['configured'] or '-'} · {control['configured_model'] or '-'}")
    loaded = control["loaded"]
    st.caption(f"本进程已加载　{loaded['provider']} · {loaded['model'] or '-'}")
    if control["config_error"]:
        st.warning(control["config_error"])
    elif loaded["provider"] != control["configured"]:
        st.warning("配置文件与已加载值不一致：重启运行 8501/8502 的进程后生效。")

    # 只展示配置齐全（模型名 + 密钥环境变量都在）的项；缺什么不隐藏，只是不列进下拉
    available = [item for item in control["options"] if item["available"]]
    choices = {
        f"{item['label']}（{item['provider']}）· {item['model']}": item["provider"]
        for item in available
    }
    if not choices:
        st.caption("没有配置齐全的 provider，请先补齐模型名与密钥环境变量。")
        return True
    labels = list(choices)
    index = next((i for i, label in enumerate(labels)
                  if choices[label] == control["configured"]), 0)
    with st.form("chat_provider_switch", clear_on_submit=False):
        choice = st.selectbox("模型提供方", labels, index=index, key="admin_chat_provider_choice")
        submitted = st.form_submit_button("应用", type="primary", width="stretch")
    st.caption(
        "写回 config/model.yml，需重启对话进程才生效；"
        "判分模型与答题模型同源，切换会改变评测口径，请在新一轮开跑前冻结。"
    )
    if not submitted:
        return True
    try:
        result = service.switch_chat_provider(choices[choice], reason="后台侧边栏切换")
    except (AuthError, ValueError, RuntimeError) as exc:
        message = str(getattr(exc, "message", exc))
        st.session_state.admin_model_switch_notice = ("error", message)
    except Exception as exc:  # noqa: BLE001 - 兜底，不泄露堆栈
        logger.error("[back_stage] 模型提供方切换失败 error=%s", type(exc).__name__)
        st.session_state.admin_model_switch_notice = ("error", f"切换失败：{type(exc).__name__}")
    else:
        logger.info("[back_stage] 模型提供方切换 %s -> %s by=%s",
                    result["from"], result["to"], principal.account)
        st.session_state.admin_model_switch_notice = (
            "ok",
            f"已写回 {result['from']} -> {result['to']}（{result['model']}，探活 "
            f"{result['elapsed_ms']}ms），重启对话进程后生效。",
        )
    st.rerun()
    return True


def _render_sidebar() -> None:
    principal = auth.require_principal()
    menus = permissions.menus_for(principal.role)
    if not menus:
        st.error("当前账号没有任何后台菜单权限，请联系管理员。")
        st.stop()
    if st.session_state.get("admin_page") not in menus:
        st.session_state.admin_page = menus[0]
    with st.sidebar:
        st.markdown(f"#### {principal.display_name}")
        st.caption(f"账号　{principal.account}")
        st.caption(f"角色　{ROLE_CN.get(principal.role, principal.role)}")
        st.caption(f"工号　{principal.agent_id}")
        st.divider()
        if _render_model_switch(principal):
            st.divider()
        st.radio("功能菜单", menus, key="admin_page")
        st.divider()
        if st.button("退出登录", width="stretch"):
            _logout()
            st.rerun()
        st.caption("启动命令")
        st.code("python run_back_stage.py  # 仅监听 127.0.0.1:8503", language="powershell")
        st.caption("坐席工作台：python run_service.py（8502）")
        st.caption("用户端：python run.py（8501）")


def _db_check() -> tuple[bool, str]:
    """后台依赖 agents / admin_audit_logs；缺表时明确告诉运维该执行什么命令。"""
    try:
        connector.query_one("SELECT 1 AS ok")
    except Exception as exc:  # noqa: BLE001 - 自检失败只展示结论，不打印连接串
        logger.error("[back_stage] 数据库自检失败 %s", type(exc).__name__)
        return False, f"{type(exc).__name__}: 数据库连接失败"
    required = (*schema_admin.TABLE_NAMES, "session_messages")
    missing = [name for name in required if not connector.has_table(name)]
    if missing:
        return False, "缺少数据表：" + "、".join(missing)
    return True, ""


def _bootstrap_agents() -> None:
    """首次进入后台时把 auth.yml 里的坐席账号补录进 agents（只补缺失行）。

    必须走 service 层：它自带 VIEW_AGENTS 权限校验与「不覆盖已有状态」的约束。
    普通坐席没有该权限，直接跳过。
    """
    if st.session_state.get("admin_bootstrapped"):
        return
    principal = auth.current_principal()
    if principal is None or not permissions.can(principal.role, permissions.VIEW_AGENTS):
        return
    try:
        inserted = service.bootstrap_agents_from_config()
    except AuthError:
        return
    except Exception:  # noqa: BLE001 - 补录失败不阻断后台使用
        logger.error("[back_stage] 补录坐席档案失败")
        return
    st.session_state.admin_bootstrapped = True
    if inserted:
        logger.info("[back_stage] 补录坐席档案 %s 条", inserted)


def main() -> None:
    st.set_page_config(
        page_title="云集商城 · 后台管理",
        page_icon=":material/admin_panel_settings:",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    _init_state()
    _login_gate()
    _refresh_principal()
    _touch_session()
    _render_sidebar()

    ok, error = _db_check()
    if not ok:
        st.error("后台暂时无法连接业务数据库。")
        st.warning(error)
        st.markdown(
            "请确认 MySQL 已启动，并在项目根目录执行：\n\n"
            "```powershell\nconda run -n venv python -m mysql.init_schema\n```"
        )
        st.stop()
    _bootstrap_agents()

    principal = auth.require_principal()
    page = str(st.session_state.get("admin_page") or "")
    module = PAGES.get(page)
    if module is None or page not in permissions.menus_for(principal.role):
        st.error("当前角色无权访问该页面。")
        st.stop()
    try:
        module.render()
    except AuthError as exc:
        _handle_auth_error(exc)
    except Exception as exc:  # noqa: BLE001 - 兜底，避免整页白屏并泄露堆栈
        logger.error("[back_stage] 页面渲染失败 page=%s error=%s", page, type(exc).__name__)
        st.error(f"页面加载失败：{type(exc).__name__}")


if __name__ == "__main__":
    main()
