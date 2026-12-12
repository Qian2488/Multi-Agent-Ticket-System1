"""用户端在线客服页面（Streamlit）

定位
    只做「真实用户视角」的对话界面：消息收发、二次确认、转人工提示。
    业务判断全部交给 FastAPI（POST /api/conversation），页面不碰 SQL、不改写客服话术。

启动（项目根目录）
    python run_api.py     # 先起对话服务：http://127.0.0.1:8000
    python run.py         # 再起页面：http://127.0.0.1:8501
    python -m streamlit run app.py

依赖
    streamlit>=1.49（用到 width="stretch"，旧版 use_container_width 已弃用）
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sys
import time
import uuid
from datetime import datetime
from functools import lru_cache
from typing import Any

import streamlit as st

# 以项目根为基准的绝对导入：无论 streamlit 从哪个 cwd 拉起脚本都能解析 agent / utils
PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from utils import auth  # noqa: E402
from utils.api_client import ApiClientError, ConversationApiClient  # noqa: E402
from utils.auth import AuthError, Principal  # noqa: E402
from utils.config_hanlder import agent_conf, model_conf  # noqa: E402
from utils.conversation_store import ConversationSessionStore  # noqa: E402
from utils.logger_handler import get_logger  # noqa: E402
from utils.login_throttle import get_login_throttle, login_key  # noqa: E402
from utils.redact import scrub_text  # noqa: E402
from utils.safe_render import (  # noqa: E402
    ALLOWED_IMAGE_HOSTS as _ALLOWED_IMAGE_HOSTS,
    image_allowed as _image_allowed,
    safe_md as _md,
    strip_external_images as _strip_external_images,
)
from utils.session_store import SessionStore, apply_message_poll  # noqa: E402

logger = get_logger("frontend")
session_store = SessionStore()
login_throttle = get_login_throttle()

STORE_NAME = "云集商城"
ASSISTANT_NAME = "客服小云"
PLACEHOLDER = "请描述您遇到的问题，例如：订单 744510075789487942 到哪了"
EMPTY_ANSWER = "非常抱歉，这边暂时没能查到结果，已为您转接人工客服，请稍候。"
MAX_HISTORY_MESSAGES = 20
HUMAN_POLL_SECONDS = 2
CONFIRM_TTL = int(agent_conf.get("confirm_token_ttl", 180) or 180)
# 用户在聊天框回复这些词时，等同点击确认卡（卡片按钮仍是主入口）
CONFIRM_WORDS = frozenset({"确认", "确认退款", "确认办理", "提交", "同意"})

QUICK_QUESTIONS: list[tuple[str, str]] = [
    ("订单物流查询", "帮我查一下订单 744510075789487942 到哪了"),
    ("退款政策咨询", "保健食品页面必须标注的警示语是什么？"),
    ("申请退款", "我要申请退款，订单号 744510075789487942"),
    ("修改预约时间", "我想把明天的预约改到后天上午 10 点"),
    ("投诉商家", "我要投诉，快递员态度很差"),
    ("找人工客服", "我要找人工客服"),
]

CSS = """
<style>
  .stApp { background: #f4f6fa; }
  .block-container { padding-top: 1.6rem; padding-bottom: 4.5rem; max-width: 800px; }

  .cs-header {
    display: flex; align-items: center; gap: 12px;
    padding: 14px 18px; margin-bottom: 14px;
    background: #ffffff; border: 1px solid #e7ecf5; border-radius: 16px;
    box-shadow: 0 2px 10px rgba(23, 43, 77, .05);
  }
  .cs-header .avatar {
    width: 44px; height: 44px; flex: 0 0 44px; border-radius: 14px;
    background: linear-gradient(135deg, #e8f1ff, #d6e6ff);
    display: flex; align-items: center; justify-content: center; font-size: 22px;
  }
  .cs-header .title { font-size: 16px; font-weight: 600; color: #17233d; }
  .cs-header .sub { font-size: 12.5px; color: #5b6b8c; margin-top: 3px; }
  .cs-header .dot { color: #12a150; }

  div[data-testid="stChatMessage"] {
    background: #ffffff; border: 1px solid #e9edf6; border-radius: 16px;
    padding: 12px 16px; margin-bottom: 4px;
    box-shadow: 0 1px 3px rgba(23, 43, 77, .04);
  }
  div[data-testid="stChatMessage"] p { font-size: 15px; line-height: 1.8; color: #22304a; }
  div[data-testid="stChatMessage"] [data-testid="stCaptionContainer"] p { font-size: 12px; color: #8a97ad; }

  div[data-testid="stBottomBlockContainer"] { background: #f4f6fa; }
  section[data-testid="stSidebar"] { background: #ffffff; border-right: 1px solid #eef1f7; }
  [data-testid="stAppDeployButton"] { display: none; }
  #MainMenu, footer { visibility: hidden; }
</style>
"""


# ---------------------------------------------------------------- 会话状态
def _new_session_id() -> str:
    """128bit 随机会话号：不可枚举、不可按时间前缀猜测。"""
    return "S" + secrets.token_hex(16).upper()


def _valid_session_id(value: str) -> bool:
    """只校验格式；归属由 session_store.assert_session_owner 判定。"""
    return 1 <= len(value) <= 64 and all(ch.isalnum() or ch in "-_" for ch in value)


def _drop_url_token() -> None:
    """清除 URL 里的兼容短码：登录令牌只保留在 session_state。"""
    try:
        del st.query_params[auth.SESSION_PARAM]
    except Exception:  # noqa: BLE001 - 参数本来就不存在或后端不支持删除
        pass


def _restore_principal_from_url() -> None:
    """兼容读取旧链接里的 ?s=，读到后立即从 URL 删除。

    新登录不再把令牌写进 URL；保留这段读取只是为了不让历史链接直接失效。
    无论恢复成功与否，参数都会先被清掉，刷新页面后必须重新登录。
    """
    token = str(st.query_params.get(auth.SESSION_PARAM) or "").strip()
    if not token:
        return
    # 先删除 URL 参数：即使后续 DB 异常/短码无效，也不会把令牌留在地址栏。
    _drop_url_token()
    if auth.current_principal() is not None:
        return
    try:
        row = session_store.resolve_session(token)
    except Exception:  # noqa: BLE001
        logger.exception("[frontend] 恢复登录会话失败")
        st.session_state.auth_error = "暂时无法恢复登录状态，请重新登录。"
        return
    if not row:
        logger.warning("[frontend] 会话短码无效或已过期，按未登录处理")
        st.session_state.auth_error = "登录已过期，请重新登录。"
        return

    role = str(row.get("role") or "")
    account = str(row.get("account") or "").strip()
    if role != "customer":
        logger.warning("[frontend] 拒绝非顾客会话短码 role=%s account=%s", role, account)
        auth.clear_principal()
        st.session_state.session_token = ""
        st.session_state.session_id = ""
        st.session_state.auth_error = "该登录凭证不是用户端账号，请使用顾客账号登录。"
        return

    user_id = str(row.get("user_id") or "")
    display_name = auth.display_name_for(account) or account
    auth.bind_principal(Principal(
        account=account,
        role=role,
        display_name=display_name,
        user_id=user_id,
        agent_id="",
    ))
    st.session_state.session_token = token
    st.session_state.auth_error = ""
    st.session_state["_restored_from_url"] = True
    business_session_id = str(row.get("business_session_id") or "").strip()
    if _valid_session_id(business_session_id):
        st.session_state.session_id = business_session_id
        return

    try:
        recent_sessions = ConversationSessionStore().list_by_user(user_id)
    except Exception:  # noqa: BLE001
        logger.exception("[frontend] 查询最近业务会话失败 user_id=%s", user_id)
        return
    for item in recent_sessions:
        session_id = str(item.get("session_id") or "").strip()
        expired = str(item.get("is_expired") or "").strip().lower()
        if (
            str(item.get("status") or "").lower() == "active"
            and expired not in {"1", "true"}
            and _valid_session_id(session_id)
        ):
            st.session_state.session_id = session_id
            try:
                session_store.bind_business_session(token, session_id)
            except Exception:  # noqa: BLE001
                logger.exception("[frontend] 绑定兜底业务会话失败 session=%s", session_id)
            return


def _init_state() -> None:
    _restore_principal_from_url()
    defaults: dict[str, Any] = {
        "messages": [],          # [{"role", "content", "time", "meta"}]
        "session_id": "",        # 业务会话号只在服务端状态里，不进 URL
        "session_token": "",     # 登录短码：只存在 session_state，不进 URL
        "message_cursor": 0,     # 已同步到的 session_messages.id
        "human_mode": False,     # 接管后暂停 AI，消息只落库等待人工回复
        "handoff_status": "",
        "poll_error_notified": False,
        "pending": None,         # 待确认动作：{"action","token","title","deadline",...}
        "queued": None,          # 已入队待执行的用户输入
        "debug": False,          # 是否显示 AI 决策详情
        "auth_error": "",
    }
    for key, value in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = value
    if not _valid_session_id(str(st.session_state.session_id or "")):
        st.session_state.session_id = _new_session_id()
    if st.session_state.pop("_restored_from_url", False):
        _restore_pending_confirm()


def _bind_principal(principal: Principal) -> None:
    """登录/恢复身份后：签发服务端会话短码，并重置本地业务会话。"""
    session_id = _new_session_id()
    token = session_store.start_session(
        principal.user_id, principal.account, principal.role,
        ttl_hours=auth.session_ttl_hours(),
        business_session_id=session_id,
    )
    auth.bind_principal(principal)
    st.session_state.session_token = token
    st.session_state.session_id = session_id
    st.session_state.messages = []
    st.session_state.message_cursor = 0
    st.session_state.human_mode = False
    st.session_state.handoff_status = ""
    st.session_state.pending = None
    st.session_state.queued = None
    # 安全取舍：令牌只留在 session_state；URL 不再承载 Bearer，刷新后重新登录。
    logger.info("[frontend] 登录成功 account=%s role=%s", principal.account, principal.role)


def _logout() -> None:
    token = str(st.session_state.get("session_token") or "")
    if token:
        try:
            session_store.revoke_session(token)
        except Exception:  # noqa: BLE001
            logger.exception("[frontend] 注销服务端会话失败")
    auth.clear_principal()
    for key in ("session_token", "session_id", "messages", "message_cursor",
                "human_mode", "handoff_status", "pending", "queued", "debug"):
        try:
            del st.session_state[key]
        except Exception:  # noqa: BLE001
            pass
    try:
        del st.query_params[auth.SESSION_PARAM]
    except Exception:  # noqa: BLE001
        pass
    logger.info("[frontend] 已退出登录")


def _login_gate() -> None:
    """未认证一律停在登录页：?user= / ?session= 不再产生任何身份。

    登录失败统一走 ``check → fail → reset`` 限速；非 ``AuthError`` 的意外异常
    只记录脱敏文本，页面固定话术，避免把堆栈/驱动细节带到浏览器。
    """
    if auth.current_principal() is not None:
        return
    auth_error = str(st.session_state.pop("auth_error", "") or "")
    if auth_error:
        st.error(auth_error)
    st.markdown("### 登录后开始咨询")
    st.caption("演示账号 demo；生产环境请通过 CS_DEMO_PASSWORD 注入口令。")
    with st.form("customer_login", clear_on_submit=False):
        account = st.text_input("账号", max_chars=64, key="login_account")
        password = st.text_input("密码", type="password", max_chars=128, key="login_password")
        submitted = st.form_submit_button("登录", type="primary", width="stretch")
    if submitted:
        key = login_key(account)
        try:
            login_throttle.check(key)
        except AuthError as exc:
            logger.warning("[frontend] 登录被限速 account=%s code=%s", account, exc.code)
            st.error(exc.message)
        else:
            try:
                principal = auth.authenticate(account, password)
            except AuthError as exc:
                login_throttle.fail(key)
                logger.warning("[frontend] 登录失败 account=%s code=%s", account, exc.code)
                st.error(exc.message)
            except Exception as exc:  # noqa: BLE001 - 页面只显示通用话术
                logger.error(
                    "[frontend] 登录未预期异常 account=%s detail=%s",
                    account,
                    scrub_text(exc),
                )
                st.error("登录失败，请稍后重试")
            else:
                login_throttle.reset(key)
                if principal.role != "customer":
                    st.error("该账号不是用户端账号")
                else:
                    _bind_principal(principal)
                    st.rerun()
    st.stop()


def _reset_session() -> None:
    st.session_state.messages = []
    new_session_id = _new_session_id()
    st.session_state.session_id = new_session_id
    st.session_state.message_cursor = 0
    st.session_state.human_mode = False
    st.session_state.handoff_status = ""
    st.session_state.poll_error_notified = False
    st.session_state.pending = None
    st.session_state.queued = None
    token = str(st.session_state.get("session_token") or "")
    if token:
        try:
            session_store.bind_business_session(token, new_session_id)
        except Exception:  # noqa: BLE001
            logger.exception("[frontend] 新会话绑定登录短码失败 session=%s", new_session_id)


def _user_id() -> str:
    """业务用户只来自登录态；没有登录态就返回空，不再回退到 anonymous/u1001。"""
    principal = auth.current_principal()
    if principal is None or not principal.user_id:
        return ""
    return principal.user_id


def _admin_debug_enabled() -> bool:
    """「显示 AI 决策详情」只对服务端判定为 admin 的账号开放（P2-3 / E2）。"""
    principal = auth.current_principal()
    return bool(principal and principal.role == "admin")


# ---------------------------------------------------------------- 对话服务加载
@lru_cache(maxsize=1)
def _load_api() -> tuple[Any, str]:
    """API 客户端只建一次（内部握着 httpx 连接池）；不可用时把原因带回页面。

    不再 import agent.agent：模型调用与图编译都在 API 进程里，
    页面拉不起来只会显示 BOOT-xxxx，不会连带拖死整个 Streamlit。
    """
    try:
        client = ConversationApiClient()
        client.health_live()
    except ApiClientError as exc:
        logger.error("[frontend] 对话服务不可用 code=%s trace=%s", exc.code, exc.trace_id)
        return None, f"{exc.code}: {exc.message}"
    except Exception as exc:  # noqa: BLE001
        logger.exception("[frontend] 初始化对话服务客户端失败")
        return None, f"{type(exc).__name__}: {exc}"
    return client, ""


# ---------------------------------------------------------------- 文本渲染
# 图片白名单与 Markdown 清洗统一收敛到 utils/safe_render.py；这里保留
# _md / _image_allowed / _strip_external_images 别名，已有调用方与回归脚本
# 无需改动。默认不内置任何图片域名：站内相对路径可以渲染，回环/内网与外部
# 域名一律不自动加载；确需展示受信图片时由 config/agent.yml 的
# image_host_whitelist 显式列出。


def _handoff_ui_state(status: str) -> dict[str, Any]:
    """把转人工状态收敛成页头、提示、输入框和 AI 暂停策略。"""
    normalized = str(status or "").strip().lower()
    if normalized == "queued":
        return {
            "human_mode": True,
            "header": "人工坐席排队中 · 可先留言，接入后将查看",
            "banner": "已转人工排队，正在等待人工坐席接入；您可以先留言，坐席接入后会查看。",
            "placeholder": "给人工坐席留言…",
            "banner_kind": "info",
        }
    if normalized == "taken":
        return {
            "human_mode": True,
            "header": "人工坐席已接入 · 消息将直接发送给坐席",
            "banner": "人工坐席已接入，您发送的消息将直接进入坐席工作台。",
            "placeholder": "请输入给人工坐席的消息…",
            "banner_kind": "info",
        }
    if normalized in {"failed", "degraded"}:
        return {
            "human_mode": False,
            "header": f"{ASSISTANT_NAME} 在线 · 7×24 小时 · 需要时随时转人工",
            "banner": "转人工失败，请稍后重试或继续咨询 AI。",
            "placeholder": PLACEHOLDER,
            "banner_kind": "warning",
        }
    return {
        "human_mode": False,
        "header": f"{ASSISTANT_NAME} 在线 · 7×24 小时 · 需要时随时转人工",
        "banner": "",
        "placeholder": PLACEHOLDER,
        "banner_kind": "",
    }


def _handoff_banner(status: str) -> str:
    return str(_handoff_ui_state(status)["banner"])


def _input_placeholder(status: str) -> str:
    return str(_handoff_ui_state(status)["placeholder"])


def _header_status(status: str) -> str:
    return str(_handoff_ui_state(status)["header"])


def _render_header() -> None:
    status_text = _header_status(str(st.session_state.get("handoff_status") or ""))
    st.markdown(
        f"""
        <div class="cs-header">
          <div class="avatar">🎧</div>
          <div>
            <div class="title">{STORE_NAME} · 在线客服</div>
            <div class="sub"><span class="dot">●</span> {status_text}</div>
          </div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def _render_intro() -> None:
    with st.chat_message("assistant", avatar="🎧"):
        st.markdown(_md(
            f"您好，我是{ASSISTANT_NAME}\U0001f642 很高兴为您服务。\n"
            "我可以帮您处理：\n"
            "- 订单状态、物流进度查询\n"
            "- 商品参数与售后政策咨询\n"
            "- 修改预约时间、申请退款、登记投诉\n\n"
            "直接把问题发给我就行，需要补充信息时我会再问您一句。"
        ))
    st.caption("也可以点这里快速提问：")
    samples = QUICK_QUESTIONS[:4]
    for column, (label, text) in zip(st.columns(len(samples)), samples):
        if column.button(label, key=f"intro_{label}", width="stretch"):
            _enqueue(text)
            st.rerun()


def _render_message(message: dict[str, Any]) -> None:
    meta = message.get("meta") or {}
    content = str(message.get("content") or "")
    stamp = str(message.get("time") or "")
    if message.get("role") == "user":
        with st.chat_message("user", avatar="🙋"):
            st.markdown(_md(content))
            if stamp:
                st.caption(f"我 · {stamp}")
        return

    with st.chat_message("assistant", avatar="🎧"):
        st.markdown(_md(content))
        sender_type = str(meta.get("sender_type") or "agent")
        sender_name = (
            f"人工坐席 {meta.get('sender_id') or ''}".strip()
            if sender_type == "human"
            else ASSISTANT_NAME
        )
        if stamp:
            st.caption(f"{sender_name} · {stamp}")
        handoff = meta.get("handoff") or {}
        if handoff:
            handoff_status = str(handoff.get("status") or "").lower()
            if handoff_status in {"failed", "degraded"}:
                st.caption("转人工未成功 · 请稍后重试或继续咨询 AI")
            else:
                st.caption(
                    f"已转人工 · 凭证 {handoff.get('handoff_id', '')} · "
                    "坐席可查看完整上下文"
                )
        _render_debug(meta)


def _render_debug(meta: dict[str, Any]) -> None:
    """仅管理员且打开调试开关时出现：普通用户看不到这些内部字段"""
    if not _admin_debug_enabled() or not st.session_state.get("debug") or not meta:
        return

    with st.expander("🧠 AI 决策详情（演示用）", expanded=False):
        left, middle, right = st.columns(3)
        left.metric("意图", str(meta.get("intent") or "-"))
        confidence = meta.get("confidence")
        middle.metric("置信度", f"{float(confidence):.2f}" if isinstance(confidence, (int, float)) else "-")
        right.metric("耗时", f"{float(meta.get('elapsed') or 0):.1f}s")

        if meta.get("secondary_intents"):
            st.caption("次要意图：" + "、".join(str(item) for item in meta["secondary_intents"]))
        if meta.get("completed"):
            st.caption("已执行子任务：" + " → ".join(str(item) for item in meta["completed"]))

        records = meta.get("tool_calls") or []
        if records:
            st.markdown("**工具调用**")
            st.dataframe(
                [
                    {
                        "工具": item.get("tool"),
                        "结果": "✅" if item.get("ok") else "❌",
                        "错误码": item.get("code") or "",
                        "耗时(ms)": item.get("latency_ms"),
                        "trace": item.get("trace_id") or "",
                    }
                    for item in records
                ],
                hide_index=True,
                width="stretch",
            )
        if meta.get("sources"):
            st.markdown("**引用来源**")
            st.text(str(meta["sources"]))
        if meta.get("handoff"):
            st.markdown("**转人工记录**")
            st.json(meta["handoff"])
        if meta.get("pending_confirm"):
            st.markdown("**待确认（令牌已脱敏）**")
            st.json({key: ("***" if key == "token" else value)
                     for key, value in meta["pending_confirm"].items()})
        if meta.get("error"):
            st.markdown("**异常**")
            st.code(str(meta["error"]), language="text")
        if meta.get("trace_id"):
            st.caption(f"trace_id：{meta['trace_id']}（可提供给值班管理员查日志）")


# ---------------------------------------------------------------- 一轮对话
def _history_payload() -> list[dict[str, str]]:
    """交给编排层的历史：只保留角色与正文，调试字段不外传"""
    turns = [{"role": str(item.get("role", "")), "content": str(item.get("content", ""))}
             for item in st.session_state.messages if item.get("content")]
    return turns[-MAX_HISTORY_MESSAGES:]


def _save_db_message(sender_type: str, content: str, sender_id: str = "",
                     client_msg_id: str = "") -> tuple[int, str]:
    """消息落库失败不阻断当前对话，返回数据库 ID 与客户端幂等 ID。

    client_msg_id 由调用方指定时沿用它：API 落库的同一条消息在轮询回来时
    才能按 client_msg_id 去重，不会出现两条。
    """
    client_id = str(client_msg_id or "").strip() or uuid.uuid4().hex
    user_id = _user_id()
    if not user_id:
        logger.error("[frontend] 无登录身份，拒绝落库 sender=%s", sender_type)
        return 0, client_id
    try:
        session_store.assert_session_owner(st.session_state.session_id, user_id)
        message_id = session_store.save_message(
            st.session_state.session_id,
            user_id,
            sender_type,
            sender_id,
            content,
            client_msg_id=client_id,
        )
    except Exception:  # noqa: BLE001
        logger.exception("[frontend] 会话消息落库失败 sender=%s", sender_type)
        return 0, client_id
    st.session_state.message_cursor = max(st.session_state.message_cursor, message_id)
    return message_id, client_id


def _sync_messages() -> None:
    """轮询数据库中的新消息，并同步最新一次人工接管状态。"""
    try:
        rows = session_store.list_messages(
            st.session_state.session_id,
            after_id=st.session_state.message_cursor,
            limit=200,
            user_id=_user_id(),
        )
        handoff = session_store.latest_handoff(st.session_state.session_id)
    except Exception:  # noqa: BLE001
        if not st.session_state.poll_error_notified:
            logger.exception("[frontend] 同步会话消息失败")
            st.toast("暂时无法同步人工消息，请检查数据库连接", icon=":material/cloud_off:")
            st.session_state.poll_error_notified = True
        return

    was_human = bool(st.session_state.human_mode)
    was_status = str(st.session_state.handoff_status or "").lower()
    messages, cursor, _ = apply_message_poll(
        st.session_state.messages,
        rows,
        handoff,
        cursor=st.session_state.message_cursor,
        human_mode=st.session_state.human_mode,
    )
    handoff_status = str((handoff or {}).get("status") or "").lower()
    human_mode = bool(_handoff_ui_state(handoff_status)["human_mode"])
    st.session_state.messages = messages
    st.session_state.message_cursor = cursor
    st.session_state.human_mode = human_mode
    st.session_state.handoff_status = handoff_status
    st.session_state.poll_error_notified = False
    if handoff_status == "taken" and was_status != "taken":
        st.toast("人工坐席已接入，您现在可以直接与坐席沟通", icon=":material/support_agent:")
    if human_mode != was_human or handoff_status != was_status:
        # 页头和输入框在 fragment 外，模式变化必须整页刷新才能立即恢复。
        st.rerun(scope="app")


def _enqueue(text: str, *, confirm_token: str = "", shown: str | None = None) -> None:
    """把用户输入落进界面并排队；真正的模型调用放在消息渲染之后执行。

    落库归属：AI 链路的消息由 API 写入（前端不再双写）；
    只有坐席接管中（human_mode）才由页面直接写库——那时已经没有 API 调用。
    """
    content = str(text or "").strip()
    if not content:
        return
    history = _history_payload()          # 快照：不含刚追加的这一句
    display_content = (shown or content).strip()
    client_id = uuid.uuid4().hex
    human_only = bool(st.session_state.human_mode)
    db_id = 0
    if human_only:
        db_id, client_id = _save_db_message("user", display_content, _user_id(), client_id)
    st.session_state.messages.append({
        "role": "user",
        "content": display_content,
        "time": datetime.now().strftime("%H:%M"),
        "meta": {
            "db_id": db_id,
            "client_msg_id": client_id,
            "sender_type": "user",
            "sender_id": _user_id(),
        },
    })
    st.session_state.queued = {
        "query": content,
        "history": history,
        "token": confirm_token,
        "client_msg_id": client_id,
        "human_only": human_only,
    }
    st.session_state.pending = None       # 新一轮输入后旧的确认卡作废


def _pack_meta(result: dict[str, Any], elapsed: float) -> dict[str, Any]:
    return {
        "intent": result.get("intent") or "",
        "secondary_intents": result.get("secondary_intents") or [],
        "confidence": result.get("confidence"),
        "completed": result.get("completed") or [],
        "tool_calls": result.get("tool_calls") or [],
        "sources": result.get("sources") or "",
        "handoff": result.get("handoff") or {},
        "pending_confirm": result.get("pending_confirm") or {},
        "elapsed": round(elapsed, 1),
    }


def _run_turn(api) -> None:
    job = st.session_state.queued or {}
    st.session_state.queued = None

    if job.get("human_only"):
        st.toast("消息已发送给人工坐席，请稍候", icon=":material/hourglass_top:")
        st.rerun()

    started = time.perf_counter()
    result: dict[str, Any] | None = None
    error = ""
    error_code = ""
    trace_id = ""

    with st.chat_message("assistant", avatar="🎧"):
        status = st.status("正在为您核实，请稍候…", expanded=False)
        with status:
            st.write("已收到您的问题，正在识别意图并查询相关资料…")
        try:
            result = api.converse(
                st.session_state.session_token,
                question=job.get("query", ""),
                session_id=st.session_state.session_id,
                history=job.get("history") or [],
                confirm_token=job.get("token") or "",
                client_msg_id=job.get("client_msg_id") or "",
            )
        except ApiClientError as exc:
            # 服务端已把内部细节收敛成固定话术，页面只保留 code / trace_id
            error_code, trace_id = exc.code, exc.trace_id
            error = f"{exc.code}: {exc.message}"
            logger.warning("[frontend] 对话请求失败 code=%s trace=%s",
                           exc.code, exc.trace_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("[frontend] 调用对话服务失败")
            error = f"{type(exc).__name__}: {exc}"
        elapsed = time.perf_counter() - started
        status.update(
            label=f"处理完成 · {elapsed:.1f} 秒" if not error else "处理失败",
            state="error" if error else "complete",
            expanded=False,
        )

    if error:
        # 超时/失败不等于没执行：引导用户刷新会话确认结果，不提示「未提交」
        text = "非常抱歉，系统这边出了点问题，请稍后再发一次，或者直接告诉我帮您转人工。"
        meta: dict[str, Any] = {"error": error, "elapsed": round(elapsed, 1)}
        if error_code:
            meta["error_code"] = error_code
        if trace_id:
            meta["trace_id"] = trace_id
        db_id, client_id = _save_db_message("agent", text, ASSISTANT_NAME)
    else:
        result = result or {}
        text = str(result.get("answer") or "").strip() or EMPTY_ANSWER
        server_elapsed = float(result.get("elapsed_ms") or 0) / 1000
        meta = _pack_meta(result, server_elapsed or elapsed)
        if result.get("trace_id"):
            meta["trace_id"] = str(result["trace_id"])
        # AI 消息由 API 落库，这里只沿用服务端回传的幂等号用于轮询去重
        db_id = 0
        client_id = str(result.get("answer_client_msg_id") or "")
        logger.info("[frontend] 本轮完成 intent=%s elapsed=%.1fs trace=%s",
                    meta.get("intent") or "-", meta.get("elapsed") or 0,
                    meta.get("trace_id") or "-")

    meta.update({
        "db_id": db_id,
        "client_msg_id": client_id,
        "sender_type": "agent",
        "sender_id": ASSISTANT_NAME,
    })
    st.session_state.messages.append({
        "role": "assistant",
        "content": text,
        "time": datetime.now().strftime("%H:%M"),
        "meta": meta,
    })
    if meta.get("handoff"):
        handoff_status = str((meta.get("handoff") or {}).get("status") or "").lower()
        st.session_state.handoff_status = handoff_status
        st.session_state.human_mode = bool(_handoff_ui_state(handoff_status)["human_mode"])
        if handoff_status in {"failed", "degraded"}:
            st.toast(
                "转人工失败，请稍后重试或继续咨询 AI",
                icon=":material/support_agent:",
            )
    if meta.get("pending_confirm"):
        st.session_state.pending = _build_pending(meta["pending_confirm"], text)
    st.rerun()


# ---------------------------------------------------------------- 二次确认
def _amount_text(value: Any) -> str:
    """把金额规范成短文本用于确认卡片；非法值原样展示，不在这里做校验。"""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    return f"{number:.2f}".rstrip("0").rstrip(".")


def _build_pending(payload: dict[str, Any], answer: str) -> dict[str, Any]:
    action = str(payload.get("action") or "")
    args = payload.get("args") or {}
    if action == "submit_refund":
        order_id = args.get("order_id", "")
        title = f"退款申请 · 订单 {order_id}"
        amount = args.get("amount")
        if amount not in (None, ""):
            title += f" · 本次退款 {_amount_text(amount)} 元"
            remaining = args.get("remaining_amount", args.get("max_amount"))
            if remaining not in (None, ""):
                title += f"（最多 {_amount_text(remaining)} 元）"
    elif action == "reschedule_appointment":
        title = f"预约改期 · {args.get('appointment_id', '')} → {args.get('new_time', '')}"
    else:
        title = "待确认的操作"
    deadline = time.time() + CONFIRM_TTL
    return {
        "action": action,
        "token": str(payload.get("token") or ""),
        "title": title,
        "answer": answer,
        "deadline": deadline,
        "deadline_text": datetime.fromtimestamp(deadline).strftime("%H:%M:%S"),
    }


def _restore_pending_confirm() -> None:
    """F5 后从 confirm_tokens 兜底表恢复仍有效的待确认卡（U13）。"""
    if st.session_state.get("pending"):
        return
    principal = auth.current_principal()
    session_id = str(st.session_state.get("session_id") or "")
    if principal is None or not principal.user_id or not session_id:
        return
    try:
        row = session_store.latest_pending_confirm(session_id, principal.user_id)
    except Exception:  # noqa: BLE001 - 恢复失败不影响正常会话
        logger.exception("[frontend] 恢复待确认动作失败 session=%s", session_id)
        return
    if not row:
        return
    action = str(row.get("action") or "").strip()
    token = str(row.get("token") or "").strip()
    if not action or not token:
        return
    try:
        args = json.loads(str(row.get("payload") or "{}"))
    except (TypeError, ValueError):
        args = {}
    pending = _build_pending(
        {"action": action, "token": token,
         "args": args if isinstance(args, dict) else {}},
        "",
    )
    expire_at = row.get("expire_at")
    try:
        if isinstance(expire_at, datetime):
            deadline = expire_at.timestamp()
        elif expire_at:
            deadline = datetime.fromisoformat(str(expire_at).replace("Z", "")).timestamp()
        else:
            deadline = 0.0
    except (TypeError, ValueError):
        deadline = 0.0
    if deadline > 0:
        pending["deadline"] = deadline
        pending["deadline_text"] = datetime.fromtimestamp(deadline).strftime("%H:%M:%S")
    st.session_state.pending = pending


def _render_confirm_card() -> None:
    pending = st.session_state.get("pending")
    if not pending or st.session_state.get("human_mode"):
        return

    remain = int(float(pending.get("deadline", 0)) - time.time())
    token_tail = str(pending.get("token") or "")[:8] or "none"
    with st.container(border=True):
        st.markdown(f"**⚠️ 操作待确认 · {pending.get('title', '')}**")
        st.caption("请核对上面的内容，确认后立即提交；超过有效期需要重新发起。")
        if remain > 0:
            # 用绝对时间而不是倒计时：页面不会自己刷新，秒数会失真
            st.caption(f"请在 {pending.get('deadline_text', '')} 前完成确认")
        else:
            st.warning("本次确认已过期，请重新告诉我您的需求。")

        left, right = st.columns(2)
        if left.button("✅ 确认，提交办理", type="primary", width="stretch",
                       key=f"confirm_{token_tail}", disabled=remain <= 0):
            _enqueue("确认", confirm_token=str(pending.get("token") or ""), shown="确认，请帮我提交")
            st.rerun()
        if right.button("✋ 先不办理", width="stretch", key=f"cancel_{token_tail}"):
            st.session_state.pending = None
            st.toast("好的，已取消本次操作", icon="👌")
            st.rerun()


# ---------------------------------------------------------------- 侧边栏
def _render_sidebar() -> None:
    principal = auth.current_principal()
    with st.sidebar:
        st.markdown("#### 👤 账号信息")
        if principal:
            st.caption(f"账号　{principal.account}")
            st.caption(f"用户　{principal.display_name} · {principal.user_id}")
        st.caption("会话号")
        st.code(str(st.session_state.get("session_id", "-")), language=None)
        st.caption(f"当前模型　{model_conf.get('chat_model', '-')}")

        if st.button("🔄 开始新会话", width="stretch"):
            _reset_session()
            st.rerun()

        if st.button("🚪 退出登录", width="stretch"):
            _logout()
            st.rerun()

        st.divider()
        st.markdown("#### 💬 常见问题")
        for index, (label, text) in enumerate(QUICK_QUESTIONS):
            if st.button(label, key=f"quick_{index}", width="stretch"):
                _enqueue(text)
                st.rerun()

        if _admin_debug_enabled():
            st.divider()
            st.markdown("#### ⚙️ 调试设置")
            st.toggle("显示 AI 决策详情", key="debug",
                      help="仅管理员可见：意图、置信度、工具调用与引用来源")

        if st.session_state.messages:
            st.download_button(
                "⬇️ 导出会话记录",
                data=_export_payload(),
                file_name=f"chat_{st.session_state.session_id}.json",
                mime="application/json",
                width="stretch",
            )
        st.caption("LangGraph Supervisor 编排 · 登录令牌只保存在当前会话，刷新后需重新登录")


def _export_payload() -> str:
    """导出前把确认令牌等内部凭证掩码，避免会话记录被转发后泄露（P1-1）。"""
    messages: list[dict[str, Any]] = []
    for item in st.session_state.messages:
        message = dict(item)
        meta = message.get("meta")
        if isinstance(meta, dict):
            meta = dict(meta)
            pending = meta.get("pending_confirm")
            if isinstance(pending, dict):
                meta["pending_confirm"] = {
                    key: ("***" if "token" in str(key).lower() else value)
                    for key, value in pending.items()
                }
            message["meta"] = meta
        messages.append(message)
    return json.dumps(
        {
            "user_id": _user_id(),
            "session_id": st.session_state.session_id,
            "exported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "messages": messages,
        },
        ensure_ascii=False,
        indent=2,
        default=str,
    )


# ---------------------------------------------------------------- 启动异常页
def _boot_error_code(error: str) -> str:
    """对外只暴露可检索的错误码；异常原文只由 _load_api 写日志。"""
    return "BOOT-" + hashlib.sha256(str(error).encode("utf-8")).hexdigest()[:8].upper()


def _render_boot_error(error: str) -> None:
    code = _boot_error_code(error)
    logger.error("[frontend] 编排层不可用 code=%s", code)
    st.error(f"客服系统启动失败，页面暂时无法接待咨询。错误码：{code}")
    st.caption("请把错误码提供给值班管理员；详细原因只记录在服务端日志中。")
    if _admin_debug_enabled() and st.session_state.get("debug"):
        with st.expander("管理员排查信息", expanded=False):
            st.code(error, language="text")
    if st.button("重新连接"):
        _load_api.cache_clear()
        st.rerun()


# ---------------------------------------------------------------- 消息区轮询
@st.fragment(run_every=HUMAN_POLL_SECONDS)
def _chat_panel() -> None:
    _sync_messages()
    handoff_status = str(st.session_state.get("handoff_status") or "")
    banner = _handoff_banner(handoff_status)
    if banner:
        if _handoff_ui_state(handoff_status)["banner_kind"] == "warning":
            st.warning(banner)
        else:
            st.info(banner, icon=":material/support_agent:")
    if st.session_state.messages:
        for message in st.session_state.messages:
            _render_message(message)
    else:
        _render_intro()


# ---------------------------------------------------------------- 主流程
def _pending_confirm_token(text: str) -> str:
    """聊天框回复「确认」时复用待确认卡的令牌；卡片按钮仍是主入口。"""
    pending = st.session_state.get("pending") or {}
    if not isinstance(pending, dict) or st.session_state.get("human_mode"):
        return ""
    if str(text or "").strip() not in CONFIRM_WORDS:
        return ""
    try:
        deadline = float(pending.get("deadline") or 0)
    except (TypeError, ValueError):
        deadline = 0
    if deadline and time.time() > deadline:
        return ""
    return str(pending.get("token") or "")


def main() -> None:
    st.set_page_config(
        page_title="云集商城 · 在线客服",
        page_icon="🎧",
        layout="centered",
        initial_sidebar_state="expanded",
    )
    _init_state()
    st.markdown(CSS, unsafe_allow_html=True)
    _login_gate()
    _render_header()
    _render_sidebar()

    api, load_error = _load_api()
    if load_error:
        _render_boot_error(load_error)
        st.stop()

    input_placeholder = _input_placeholder(str(st.session_state.get("handoff_status") or ""))
    prompt = st.chat_input(input_placeholder, max_chars=500)
    if prompt:                       # 先落消息再 rerun，用户立刻能看到自己的话
        # 确认卡存在时，聊天框回复「确认」等价于点击「确认，提交办理」
        _enqueue(prompt, confirm_token=_pending_confirm_token(prompt))
        st.rerun()

    _chat_panel()

    if st.session_state.queued:      # 消息渲染完再真正调模型，期间显示“正在核实”
        _run_turn(api)

    _render_confirm_card()


if __name__ == "__main__":
    main()
