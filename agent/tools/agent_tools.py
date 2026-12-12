"""
Agent 工具层（薄壳）

职责边界：
1. 订单 / 物流 / 预约 / 退款资格的 SQL 与业务口径在 agent/tools/order_service.py，
   *_impl 只做委托与异常翻译；MCP 服务（agent/tools/mcp_server.py）复用同一套 *_impl
2. 本文件的 @tool 壳只做：参数校验 -> 调 impl -> 套统一信封
3. 所有异常在 tool_guard 内收敛，原始堆栈只进 logs，禁止透给用户（FR-5 / FR-19）
4. 金额、可退件数、物流状态一律来自 SQL，禁止模型推算（refund_confirmation.txt 规则 1）
"""

from __future__ import annotations

import functools, hashlib, json, re, time, traceback, uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from enum import Enum
from typing import Any, Callable, Iterator

from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from agent.tools import order_service
from agent.tools.order_service import OrderServiceError
from mysql.mysql_connector import connector
from utils.config_hanlder import agent_conf
from utils.logger_handler import get_logger
from utils.redact import scrub_text
from utils.token_store import confirm_token_store

logger = get_logger("agent")

CST = timezone(timedelta(hours=8))
DATETIME_FMT = "%Y-%m-%d %H:%M"

INTENTS = ("KB_QA", "ORDER_QUERY", "RESCHEDULE", "REFUND", "COMPLAINT", "CHITCHAT", "CLARIFY", "ESCALATE")
TICKET_STATUSES = ("new", "processing", "resolved", "closed")
PRIORITIES = ("low", "normal", "high", "urgent")

TICKET_TRANSITIONS: dict[str, set[str]] = {
    "new": {"processing", "closed"},
    "processing": {"resolved", "closed"},
    "resolved": {"processing", "closed"},
    "closed": set(),
}
STATUS_CN = {"new": "新建", "processing": "处理中", "resolved": "已解决", "closed": "已关闭"}

def _conf(key: str,default: Any=None) -> Any:
    conf = agent_conf or {}
    if not isinstance(conf,dict):
        return default
    return conf.get(key,default)

class ErrorCode(str,Enum):
    """与 prompts/tool_failure_recovery.txt 的决策分支一一对应"""
    ok = "OK"
    INVALID_ARGS = "INVALID_ARGS"          # -> fix_args，不重试
    NOT_FOUND = "NOT_FOUND"                # -> handoff，事实性结论
    BIZ_REJECT = "BIZ_REJECT"              # -> handoff，业务拒绝，不重试
    CONFIRM_REQUIRED = "CONFIRM_REQUIRED"  # -> 先向用户确认
    CONFIRM_INVALID = "CONFIRM_INVALID"    # -> fix_args
    PERMISSION_DENIED = "PERMISSION_DENIED"  # -> handoff，白名单外
    TIMEOUT = "TIMEOUT"                    # -> retry
    RATE_LIMIT = "RATE_LIMIT"              # -> retry
    CONN_ERROR = "CONN_ERROR"              # -> retry
    SCHEMA_ERROR = "SCHEMA_ERROR"          # SQL 与真实表结构不一致 -> 修代码，不重试
    UNKNOWN = "UNKNOWN"        

RETRYABLE_CODES = frozenset({ErrorCode.TIMEOUT, ErrorCode.RATE_LIMIT, ErrorCode.CONN_ERROR})

# 面向用户的话术：不含字段名、错误码、堆栈、SQL
PUBLIC_MESSAGE: dict[ErrorCode, str] = {
    ErrorCode.INVALID_ARGS: "您提供的信息格式不正确，请核对后重新提供。",
    ErrorCode.NOT_FOUND: "没有查询到对应的记录，请确认信息是否正确。",
    ErrorCode.BIZ_REJECT: "当前状态不支持该操作，已为您转接人工客服。",
    ErrorCode.CONFIRM_REQUIRED: "该操作需要您先确认，确认后我再为您执行。",
    ErrorCode.CONFIRM_INVALID: "确认已失效，请重新确认后再试。",
    ErrorCode.PERMISSION_DENIED: "该操作暂不在可受理范围内，已为您转接人工客服。",
    ErrorCode.TIMEOUT: "系统响应超时，请稍后重试。",
    ErrorCode.RATE_LIMIT: "当前咨询较多，请稍后重试。",
    ErrorCode.CONN_ERROR: "系统繁忙，请稍后重试。",
    ErrorCode.SCHEMA_ERROR: "系统配置异常，已为您转接人工客服核实。",
    ErrorCode.UNKNOWN: "操作未能完成，已为您转接人工客服进一步核实。",
}

class ToolError(Exception):
    """业务侧主动抛出的受控异常"""
    def __init__(self,code:ErrorCode,detail:str="",public_message:str|None=None) -> None:
        super().__init__(detail or code.value)
        self.code = code
        self.detail = detail
        self.public_message = public_message

def _classify_exception(exc:BaseException) -> ErrorCode:
    if isinstance(exc,ToolError):
        return exc.code
    if isinstance(exc,(TimeoutError,)):
        return ErrorCode.TIMEOUT 
    if isinstance(exc,ConnectionError):
        return ErrorCode.CONN_ERROR
    errno = getattr(getattr(exc, "orig", None), "args", [None])[0]
    if errno in (1054, 1146, 1064):
        return ErrorCode.SCHEMA_ERROR
    name = type(exc).__name__
    if "OperationalError" in name or "InterfaceError" in name:
        return ErrorCode.CONN_ERROR
    if "RateLimit" in name or "InterfaceError" in name:
        return ErrorCode.RATE_LIMIT
    return ErrorCode.UNKNOWN

def _public_message(code:ErrorCode,exc:BaseException|None) -> str:
    if isinstance(exc,ToolError) and exc.public_message:
        return exc.public_message
    return PUBLIC_MESSAGE.get(code,PUBLIC_MESSAGE[ErrorCode.UNKNOWN])

class ToolResult(BaseModel):
    """所有工具对外的唯一返回结构，交给模型的是 to_text() 的 JSON 字符串"""
    ok: bool
    code: ErrorCode
    retryable: bool=False
    message: str=""
    data: Any=None
    tool: str=""
    trace_id: str=""
    attempt: int=1
    latency_ms: int=0
    
    def to_text(self) -> str:
        return json.dumps(self.model_dump(mode="json"),ensure_ascii=False)
    
def _on_validation_error(exc:ValidationError) -> str:
    """pydantic 校验失败也走统一信封，不让异常穿透到 Agent 节点"""
    detail = "；".join(
        f"{'.'.join(str(x) for x in err['loc'])}：{err['msg']}" for err in exc.errors()
    )
    logger.warning("[tool] 参数校验失败 detail=%s",detail)
    return ToolResult(
        ok=False,
        code=ErrorCode.INVALID_ARGS,
        retryable=False,
        message=PUBLIC_MESSAGE[ErrorCode.INVALID_ARGS],
    ).to_text()
    
def _assert_whitelisted(name:str) -> None:
    allow = _conf("tool_whitelist")
    if allow and name not in allow:
        raise ToolError(ErrorCode.PERMISSION_DENIED, f"工具 {name} 不在白名单内")

def tool_guard(name: str) -> Callable[[Callable[..., Any]], Callable[..., str]]:
    """统一处理：白名单 / 限重试 / 计时 / 日志 / 信封"""

    def decorator(fn: Callable[..., Any]) -> Callable[..., str]:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> str:
            trace_id = uuid.uuid4().hex[:12]
            started = time.perf_counter()
            max_retry = max(int(_conf("tool_max_retry", 1)), 0)  # FR-5：默认自动重试一次
            last_code, last_exc, attempts_done = ErrorCode.UNKNOWN, None, 0

            for attempt in range(1, max_retry + 2):
                attempts_done = attempt
                try:
                    _assert_whitelisted(name)
                    data = fn(*args, **kwargs)
                    latency = int((time.perf_counter() - started) * 1000)
                    logger.info("[tool:%s] ok trace=%s attempt=%d latency=%dms",
                                name, trace_id, attempt, latency)
                    return ToolResult(
                        ok=True, code=ErrorCode.ok, 
                        data=data, 
                        tool=name,
                        trace_id=trace_id, 
                        attempt=attempt, 
                        latency_ms=latency,
                    ).to_text()
                except Exception as exc:  # noqa: BLE001
                    last_code = _classify_exception(exc)
                    last_exc = exc
                    # 错误文本可能带 [SQL]/[parameters]；落盘前统一脱敏，堆栈同样过一遍
                    logger.warning("[tool:%s] fail trace=%s attempt=%d code=%s detail=%s",
                                   name, trace_id, attempt, last_code.value, scrub_text(exc))
                    logger.debug("[tool:%s] fail stack trace=%s\n%s",
                                 name, trace_id, scrub_text(traceback.format_exc(), limit=4000))
                    if last_code not in RETRYABLE_CODES or attempt > max_retry:
                        break
                    time.sleep(min(0.2 * attempt, 1.0))

            latency = int((time.perf_counter() - started) * 1000)
            return ToolResult(
                ok=False, code=last_code, retryable=last_code in RETRYABLE_CODES,
                message=_public_message(last_code, last_exc), data=None,
                tool=name, trace_id=trace_id, attempt=attempts_done, latency_ms=latency,
            ).to_text()

        return wrapper

    return decorator

def _build_tool(
    name: str,
    description: str,
    args_schema: type[BaseModel],
    func: Callable[..., str],
    ) -> StructuredTool:
    kwargs: dict[str, Any] = dict(
        func=func, name=name, description=description, args_schema=args_schema,
    )
    try:
        return StructuredTool.from_function(handle_validation_error=_on_validation_error, **kwargs)
    except TypeError:  # langchain-core < 0.3.28 不支持该入参
        logger.warning("当前 langchain-core 不支持 handle_validation_error，参数错误将由上层捕获")
        return StructuredTool.from_function(**kwargs)

# ==================================================================== 确认令牌
# 令牌绑定签发时的 user_id + session_id：消费时三者全等才放行。
# 存储不再是进程内字典（重启即失效、多实例不共享）：Redis 优先、MySQL 兜底，均带 TTL。
_PRINCIPAL: ContextVar[tuple[str, str]] = ContextVar("confirm_principal", default=("", ""))

@contextmanager
def principal_scope(user_id: str, session_id: str = "") -> Iterator[None]:
    """编排层注入调用方身份：令牌签发/消费都以它为准，模型无法自填。"""
    token = _PRINCIPAL.set((str(user_id or "").strip(), str(session_id or "").strip()))
    try:
        yield
    finally:
        _PRINCIPAL.reset(token)

def current_principal() -> tuple[str, str]:
    return _PRINCIPAL.get()

def _canonical(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

def issue_confirm_token(action: str, payload: dict[str, Any], ttl_seconds: int | None = None,
                        *, user_id: str | None = None, session_id: str | None = None) -> str:
    """给上层（确认步骤）调用：把待确认的快照换成一次性令牌，不暴露成 tool"""
    current_user, current_session = current_principal()
    uid = str(user_id or current_user).strip()
    sid = str(session_id or current_session).strip()
    if not uid:
        raise RuntimeError("签发确认令牌需要已登录身份：user_id 缺失")
    ttl = int(ttl_seconds or _conf("confirm_token_ttl", 180))
    token = uuid.uuid4().hex
    confirm_token_store.issue(token, {
        "action": action,
        "payload": _canonical(payload),
        "user_id": uid,
        "session_id": sid,
    }, ttl)
    logger.info("[confirm] 签发令牌 action=%s ttl=%ss user=%s session=%s",
                action, ttl, uid, sid)
    return token

def peek_confirm_token(token: str | None) -> dict[str, Any] | None:
    """只读查询（不消费）：用于归属核对与安全测试取证。"""
    token = (token or "").strip()
    return confirm_token_store.peek(token) if token else None

def _consume_confirm_token(token: str | None, action: str, payload: dict[str, Any]) -> None:
    """先核对归属/动作/快照，再原子取走：归属不符时不烧掉合法用户的令牌。"""
    token = (token or "").strip()
    if not token:
        raise ToolError(ErrorCode.CONFIRM_REQUIRED, f"{action} 缺少确认令牌")
    record = confirm_token_store.peek(token)
    if not record:
        raise ToolError(ErrorCode.CONFIRM_INVALID, "确认令牌不存在、已过期或已被使用")
    uid, sid = current_principal()
    if not uid or record.get("user_id") != uid or record.get("session_id") != sid:
        raise ToolError(ErrorCode.CONFIRM_INVALID, "确认令牌与当前用户/会话不匹配")
    if record["action"] != action:
        raise ToolError(ErrorCode.CONFIRM_INVALID, f"令牌动作不匹配: {record['action']} != {action}")
    if record["payload"] != _canonical(payload):
        raise ToolError(ErrorCode.CONFIRM_INVALID, "确认内容与令牌快照不一致")
    if confirm_token_store.take(token) is None:
        raise ToolError(ErrorCode.CONFIRM_INVALID, "确认令牌已被使用")

# ==================================================================== 参数校验工具
ORDER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,32}$")

def _require_text(value: Any, field: str, max_len: int) -> str:
    content = str(value or "").strip()
    if not content:
        raise ToolError(ErrorCode.INVALID_ARGS, f"{field} 为空")
    if len(content) > max_len:
        raise ToolError(ErrorCode.INVALID_ARGS, f"{field} 超过 {max_len} 字符")
    return content

def _require_enum(value: Any, allowed: tuple[str, ...], field: str, upper: bool = False) -> str:
    content = str(value or "").strip()
    content = content.upper() if upper else content.lower()
    if content not in allowed:
        raise ToolError(ErrorCode.INVALID_ARGS, f"{field} 非法: {value!r}，允许: {list(allowed)}")
    return content

def _require_order_id(value: Any) -> str:
    """订单号规范与话术都由服务层维护，这里只做异常翻译"""
    return _service_call(order_service.normalize_order_no, value)


def _require_money(value: Any) -> Decimal:
    """退款金额统一量化到分；锁内比较和令牌规范化共用该值。"""
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ToolError(ErrorCode.INVALID_ARGS, f"退款金额不是有效数字: {value!r}",
                        "退款金额格式不正确，请核对后重新确认。") from None
    if not amount.is_finite():
        raise ToolError(ErrorCode.INVALID_ARGS, f"退款金额不是有限数字: {value!r}",
                        "退款金额格式不正确，请核对后重新确认。")
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _service_call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """把服务层的 OrderServiceError 翻译成 ToolError，服务层不反向依赖本文件"""
    try:
        return fn(*args, **kwargs)
    except OrderServiceError as exc:
        raise ToolError(ErrorCode(exc.code), exc.detail, exc.public_message) from None

def _load_json(raw: Any, default: Any) -> Any:
    if raw in (None, ""):
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default

_VECTOR_STORE: Any = None

def _get_vector_store():
    """懒加载：避免 import 本文件时就连接 Chroma"""
    global _VECTOR_STORE
    if _VECTOR_STORE is None:
        from RAG.vector_store import VectorStoreService

        _VECTOR_STORE = VectorStoreService()
    return _VECTOR_STORE

# ==================================================================== 只读：订单 / 物流 / 退款资格
# SQL 与业务口径全部收敛在 agent/tools/order_service.py，
# 这里只做参数信封与异常翻译，Agent 侧与 MCP 侧共用同一套取数逻辑

def query_order_impl(order_id: str) -> dict[str, Any]:
    """order_id 传入业务单号 orders.order_no；明细与收货信息由服务层回查"""
    return _service_call(order_service.get_order, order_id)

def query_logistics_impl(tracking_no: str | None = None, order_id: str | None = None) -> dict[str, Any]:
    return _service_call(order_service.get_logistics, tracking_no, order_id)

# ==================================================================== 只读：工单 / 退款 / 知识库
# 工单归属同样只能由编排层注入：list_tickets 的 user_id 参数不参与过滤，
# query_ticket 按注入身份判定可见性，不匹配统一 NOT_FOUND（不区分「无权限」）。
_TICKET_SCOPE: ContextVar[dict[str, str]] = ContextVar("ticket_scope", default={})


@contextmanager
def ticket_scope(user_id: Any = "", agent_id: Any = "", role: str = "customer"
                 ) -> Iterator[dict[str, str]]:
    """在编排层圈定工单调用方：customer 看自己的，agent 看未分配/自己名下。"""
    scope = {
        "user_id": str(user_id or "").strip(),
        "agent_id": str(agent_id or "").strip(),
        "role": str(role or "customer").strip(),
    }
    token = _TICKET_SCOPE.set(scope)
    try:
        yield scope
    finally:
        _TICKET_SCOPE.reset(token)


TICKET_SQL = """
SELECT ticket_id, ticket_no, user_id, session_id, intent, summary,
       priority, status, related_order_id, assignee, created_at, updated_at, closed_at
FROM tickets
WHERE ticket_id = :ticket_id
LIMIT 1
"""
TICKET_EVENT_SQL = """
SELECT event_type, from_status, to_status, operator, detail, created_at
FROM ticket_events
WHERE ticket_id = :ticket_id
ORDER BY created_at ASC
"""

def _ticket_visible(ticket: dict[str, Any]) -> bool:
    """归属判定：无注入身份、或既不是 owner 也不是分配坐席，一律不可见。"""
    scope = _TICKET_SCOPE.get() or {}
    role = scope.get("role") or "customer"
    if role == "admin":
        return True
    if role == "agent":
        agent = scope.get("agent_id") or ""
        assignee = str(ticket.get("assignee") or "")
        return bool(agent) and (not assignee or assignee == agent)
    owner = scope.get("user_id") or ""
    return bool(owner) and str(ticket.get("user_id") or "") == owner


def query_ticket_impl(ticket_id: int) -> dict[str, Any]:
    try:
        tid = int(ticket_id)
    except (TypeError, ValueError):
        raise ToolError(ErrorCode.INVALID_ARGS, f"ticket_id 非整数: {ticket_id!r}")
    if tid <= 0:
        raise ToolError(ErrorCode.INVALID_ARGS, f"ticket_id 非法: {tid}")

    ticket = connector.query_one(TICKET_SQL, {"ticket_id": tid})
    if not ticket or not _ticket_visible(ticket):
        # 不存在与无权限返回同一个码，避免用自增 ID 枚举他人工单
        raise ToolError(ErrorCode.NOT_FOUND, f"工单不存在: {tid}")
    ticket["events"] = connector.query_all(TICKET_EVENT_SQL, {"ticket_id": tid})
    return ticket


def list_tickets_impl(user_id: str, status: str = "", limit: int = 10) -> dict[str, Any]:
    # 入参只做格式校验：真正的过滤条件来自编排层注入的 scope
    user_id = _require_text(user_id, "user_id", 64)
    scope = _TICKET_SCOPE.get() or {}
    scope_user = scope.get("user_id") or ""
    scope_agent = scope.get("agent_id") or ""
    role = scope.get("role") or "customer"
    if role == "admin":
        sql = """
        SELECT ticket_id, ticket_no, intent, summary, priority, status, created_at, updated_at
        FROM tickets
        WHERE 1 = 1
        """
        params: dict[str, Any] = {}
    elif role == "agent" and scope_agent:
        sql = """
        SELECT ticket_id, ticket_no, intent, summary, priority, status, created_at, updated_at
        FROM tickets
        WHERE (assignee IS NULL OR assignee = :scope_agent)
        """
        params = {"scope_agent": scope_agent}
    elif scope_user:
        sql = """
        SELECT ticket_id, ticket_no, intent, summary, priority, status, created_at, updated_at
        FROM tickets
        WHERE user_id = :scope_user
        """
        params = {"scope_user": scope_user}
    else:
        raise ToolError(ErrorCode.NOT_FOUND, "未注入调用方身份，按无工单处理")
    if status:
        params["status"] = _require_enum(status, TICKET_STATUSES, "status")
        sql += " AND status = :status"
    sql += " ORDER BY created_at DESC LIMIT :_limit"
    params["_limit"] = max(1, min(int(limit or 10), 50))
    rows = connector.query_all(sql, params)
    return {"count": len(rows), "tickets": rows}

def check_refund_eligibility_impl(order_id: str) -> dict[str, Any]:
    """只判断能不能退、退多少；金额由 SQL 聚合得出，模型不得再算一次"""
    return _service_call(order_service.get_refund_eligibility, order_id)

def search_knowledge_base_impl(query: str, top_k: int = 5, category: str = "") -> dict[str, Any]:
    """只做检索，不做生成：生成交给 RAG 子 Agent，避免双层生成改写口径"""
    query = _require_text(query, "query", 200)
    top_k = max(1, min(int(top_k or 5), int(_conf("kb_top_k_max", 10))))

    docs = _get_vector_store().search(query, k=top_k)
    import os

    snippets: list[dict[str, Any]] = []
    for index, doc in enumerate(docs, 1):
        source = doc.metadata.get("source", "未标注来源")
        title = os.path.splitext(os.path.basename(source))[0]
        if category and category not in title:
            continue
        snippets.append({
            "id": f"S{index}",
            "title": title,
            "source": os.path.basename(source),
            "content": doc.page_content.strip()[:800],
        })

    # 编号统一大写 [SN]：与 RagService.__format__context 及三个 prompt 的引用契约一致，
    # 可直接当 RETRIEVED_CONTEXT（2026-12-06 实测：小写会触发自检引用完整性失败）
    context = "\n\n".join(
        f"[{item['id']}] 来源文档：《{item['title']}》\n{item['content']}" for item in snippets
    )
    sources = "\n".join(f"[{item['id']}] 《{item['title']}》" for item in snippets)

    # 检索为空不是故障：命中与否交给子 Agent 决定是否转人工
    return {"hit": bool(snippets), "count": len(snippets), "snippets": snippets,
            "context": context, "sources": sources}

def get_current_time_impl() -> dict[str, Any]:
    """slot_extraction 规则 1 禁止把「明天」自行换算成日期，需要可信基准时间"""
    now = datetime.now(CST)
    return {
        "datetime": now.strftime(DATETIME_FMT),
        "date": now.strftime("%Y-%m-%d"),
        "weekday": "周" + "一二三四五六日"[now.weekday()],
        "iso": now.isoformat(timespec="seconds"),
        "timezone": "Asia/Shanghai",
    }

# ==================================================================== 写入：预约 / 工单 / 退款 / 转人工
def reschedule_appointment_impl(
    appointment_id: str,
    new_time: str,
    reason: str = "",
    confirm_token: str = "",
    ) -> dict[str, Any]:
    # 先校验再消费令牌：令牌按 (appointment_id, new_time) 快照签发，不能被错误参数消耗掉
    appt_id = _service_call(order_service.normalize_appointment_id, appointment_id)
    new_time = _service_call(order_service.normalize_appointment_time, new_time)

    # 归属先于令牌消费：无调用方身份或非本人预约时，不得消耗任何令牌
    _service_call(order_service.get_appointment, appt_id)

    _consume_confirm_token(confirm_token, "reschedule_appointment",
                           {"appointment_id": appt_id, "new_time": new_time})

    return _service_call(order_service.reschedule_appointment, appt_id, new_time, reason)

def _require_principal(action: str, *, require_session: bool = True) -> tuple[str, str]:
    """写操作唯一可信调用方：由编排层 principal_scope 注入，模型参数不得自证。"""
    user_id, session_id = current_principal()
    if not user_id:
        raise ToolError(ErrorCode.PERMISSION_DENIED,
                        f"{action} 缺少已注入的调用方身份，已按失败关闭处理")
    if require_session and not session_id:
        raise ToolError(ErrorCode.PERMISSION_DENIED,
                        f"{action} 缺少已注入的会话身份，已按失败关闭处理")
    return user_id, session_id


def _bind_principal(user_id: Any, session_id: Any, action: str) -> tuple[str, str]:
    """把传入的 user_id/session_id 钉到注入身份上；不一致直接拒绝，避免伪造。"""
    principal_user, principal_session = _require_principal(action)
    declared_user = _require_text(user_id, "user_id", 64)
    declared_session = _require_text(session_id, "session_id", 64)
    if declared_user != principal_user:
        raise ToolError(ErrorCode.PERMISSION_DENIED,
                        f"{action} 的 user_id 与注入调用方不一致")
    if declared_session != principal_session:
        raise ToolError(ErrorCode.PERMISSION_DENIED,
                        f"{action} 的 session_id 与注入会话不一致")
    return principal_user, principal_session


def _ticket_operator() -> str:
    """操作人只从注入 scope 派生；调用方不能再通过参数冒充坐席。"""
    scope = _TICKET_SCOPE.get() or {}
    role = scope.get("role") or "customer"
    if role == "admin":
        operator = scope.get("agent_id") or scope.get("user_id") or ""
    elif role == "agent":
        operator = scope.get("agent_id") or ""
    else:
        operator = scope.get("user_id") or ""
        operator = f"customer:{operator}" if operator else ""
    if not operator:
        raise ToolError(ErrorCode.PERMISSION_DENIED,
                        "未注入调用方身份，禁止变更工单")
    return operator[:64]


def create_ticket_impl(
    user_id: str,
    session_id: str,
    intent: str,
    summary: str,
    priority: str = "normal",
    related_order_id: str = "",
    trace: str = "",
    ) -> dict[str, Any]:
    user_id, session_id = _bind_principal(user_id, session_id, "create_ticket")
    summary = _require_text(summary, "summary", 2000)
    intent = _require_enum(intent, INTENTS, "intent", upper=True)
    priority = _require_enum(priority or "normal", PRIORITIES, "priority")
    related_order_id = str(related_order_id or "").strip()
    if related_order_id and not ORDER_ID_RE.match(related_order_id):
        raise ToolError(ErrorCode.INVALID_ARGS, f"related_order_id 非法: {related_order_id!r}",
                        "关联的订单号格式不正确。")

    trace_payload = _load_json(trace, [])
    ticket_no = f"TK{datetime.now(CST):%Y%m%d}{uuid.uuid4().hex[:6].upper()}"

    with connector.transaction() as conn:
        result = conn.execute(
            text("""
                INSERT INTO tickets
                    (ticket_no, user_id, session_id, intent, summary, priority, status,
                     related_order_id, assignee, created_at, updated_at)
                VALUES (:ticket_no, :user_id, :session_id, :intent, :summary, :priority, 'new',
                        :related_order_id, NULL, NOW(), NOW())
            """),
            {
                "ticket_no": ticket_no, "user_id": user_id, "session_id": session_id,
                "intent": intent, "summary": summary, "priority": priority,
                "related_order_id": related_order_id or None,
            },
        )
        ticket_id = int(result.lastrowid or 0)
        conn.execute(
            text("""
                INSERT INTO ticket_events
                    (ticket_id, event_type, from_status, to_status, operator, detail, created_at)
                VALUES (:ticket_id, 'create', NULL, 'new', 'agent', :detail, NOW())
            """),
            {"ticket_id": ticket_id,
             "detail": json.dumps({"trace": trace_payload}, ensure_ascii=False)[:60000]},
        )

    logger.info("[ticket] 创建成功 ticket_no=%s id=%s intent=%s", ticket_no, ticket_id, intent)
    return {"ticket_id": ticket_id, "ticket_no": ticket_no, "status": "new",
            "intent": intent, "priority": priority}

def update_ticket_status_impl(
    ticket_id: int,
    to_status: str,
    reason: str = "",
    ) -> dict[str, Any]:
    try:
        tid = int(ticket_id)
    except (TypeError, ValueError):
        raise ToolError(ErrorCode.INVALID_ARGS, f"ticket_id 非整数: {ticket_id!r}")
    to_status = _require_enum(to_status, TICKET_STATUSES, "to_status")
    reason = str(reason or "").strip()[:500]

    scope = _TICKET_SCOPE.get() or {}
    if not (scope.get("user_id") or scope.get("agent_id")):
        raise ToolError(ErrorCode.PERMISSION_DENIED,
                        "未注入调用方身份，禁止变更工单")

    row = connector.query_one(
        "SELECT ticket_id, user_id, assignee, status FROM tickets WHERE ticket_id = :ticket_id LIMIT 1",
        {"ticket_id": tid},
    )
    if not row or not _ticket_visible(row):
        # 与 query_ticket 一致：不存在与无权限同一个码，避免枚举他人工单
        raise ToolError(ErrorCode.NOT_FOUND, f"工单不存在或无权限变更: {tid}")

    operator = _ticket_operator()
    current = row["status"]
    if to_status == current:
        return {"ticket_id": tid, "from": current, "to": to_status, "changed": False}
    if to_status not in TICKET_TRANSITIONS.get(current, set()):
        raise ToolError(
            ErrorCode.BIZ_REJECT,
            f"状态流转不允许: {current} -> {to_status}",
            f"工单当前为「{STATUS_CN.get(current, current)}」，无法直接变更为「{STATUS_CN.get(to_status, to_status)}」。",
        )

    closed_at_sql = ", closed_at = NOW()" if to_status == "closed" else ""
    with connector.transaction() as conn:
        result = conn.execute(
            text(f"""
                UPDATE tickets
                SET status = :to_status, updated_at = NOW(){closed_at_sql}
                WHERE ticket_id = :ticket_id AND status = :from_status
            """),
            {"to_status": to_status, "ticket_id": tid, "from_status": current},
        )
        if not result.rowcount:
            raise ToolError(ErrorCode.BIZ_REJECT, "工单状态已被并发修改")
        conn.execute(
            text("""
                INSERT INTO ticket_events
                    (ticket_id, event_type, from_status, to_status, operator, detail, created_at)
                VALUES (:ticket_id, 'status_change', :from_status, :to_status, :operator, :detail, NOW())
            """),
            {"ticket_id": tid, "from_status": current, "to_status": to_status,
             "operator": operator, "detail": reason},
        )

    logger.info("[ticket] 状态流转 %s: %s -> %s by %s", tid, current, to_status, operator)
    return {"ticket_id": tid, "from": current, "to": to_status, "changed": True}

def submit_refund_impl(
    order_id: str,
    reason: str,
    confirm_token: str = "",
    refund_type: str = "refund_only",
    amount: float | None = None,
    ) -> dict[str, Any]:
    order_id = _require_order_id(order_id)
    reason = _require_text(reason, "reason", 500)
    refund_type = _require_enum(refund_type or "refund_only",
                                ("refund_only", "return_refund"), "refund_type")

    check = check_refund_eligibility_impl(order_id)
    if not check["eligible"]:
        raise ToolError(ErrorCode.BIZ_REJECT, "退款条件不满足: " + "; ".join(check["reasons"]),
                        "该订单当前不满足退款条件，已为您转接人工客服核实。")

    # 锁外预检只用于解析缺省金额；锁内仍以同一事务的权威剩余额度为准。
    preflight_remaining = _require_money(check["remaining_amount"])
    requested_amount = preflight_remaining if amount is None else _require_money(amount)
    if requested_amount <= 0 or requested_amount > preflight_remaining:
        raise ToolError(
            ErrorCode.INVALID_ARGS,
            f"退款金额越界: {requested_amount} / remaining={preflight_remaining}",
            "退款金额不正确，请核对后重新确认。",
        )
    amount_text = f"{requested_amount:.2f}"
    _consume_confirm_token(
        confirm_token, "submit_refund", {"order_id": order_id, "amount": amount_text})

    caller = order_service.current_caller()
    # 幂等键不进模型参数：由订单 + 本次确认令牌派生，网络重试/并发命中同一笔
    idem = hashlib.sha256(f"{order_id}|{confirm_token}".encode("utf-8")).hexdigest()[:32]
    refund_no = f"RF{datetime.now(CST):%Y%m%d}{uuid.uuid4().hex[:6].upper()}"
    ticket_no = f"TK{datetime.now(CST):%Y%m%d}{uuid.uuid4().hex[:6].upper()}"

    try:
        with connector.transaction() as conn:
            # 行锁：同一订单的退款提交在这里串行化，锁内二次核对未结退款
            locked = conn.execute(
                text("""
                    SELECT id FROM orders
                    WHERE order_no = :order_no AND user_id = CAST(:caller AS UNSIGNED)
                    FOR UPDATE
                """),
                {"order_no": order_id, "caller": caller},
            ).first()
            if not locked:
                raise ToolError(ErrorCode.NOT_FOUND, f"订单不存在或不属于调用方: {order_id}",
                                "没有查询到该订单，请确认订单号是否正确。")
            order_pk = int(locked[0])
            # 锁内权威判定：资格校验、写退款、建工单共用同一连接与同一事务快照；
            # 锁外的预检只做快速失败，金额与归属一律以锁内结果为准
            locked_check = order_service.get_refund_eligibility(
                order_id, caller_user_id=caller, session=conn)
            if not locked_check["eligible"]:
                raise ToolError(ErrorCode.BIZ_REJECT,
                                "退款条件不满足: " + "; ".join(locked_check["reasons"]),
                                "该订单当前不满足退款条件，已为您转接人工客服核实。")
            locked_remaining = _require_money(locked_check["remaining_amount"])
            if requested_amount <= 0 or requested_amount > locked_remaining:
                raise ToolError(
                    ErrorCode.INVALID_ARGS,
                    f"锁内退款金额越界: {requested_amount} / remaining={locked_remaining}",
                    "退款金额已变化，请核对后重新确认。",
                )
            order_status_before = int(locked_check["order_status"])
            owner_user_id = locked_check.get("user_id")

            updated_order = conn.execute(
                text("""
                    UPDATE orders
                    SET status = 5, updated_at = NOW()
                    WHERE id = :order_pk AND status IN (1, 2, 3)
                """),
                {"order_pk": order_pk},
            )
            if not updated_order.rowcount:
                raise ToolError(ErrorCode.BIZ_REJECT, "订单状态已被并发修改",
                                "订单状态已变化，请刷新后重试。")

            refund_result = conn.execute(
                text("""
                    INSERT INTO refunds
                        (refund_no, order_id, order_no, user_id, amount, refund_type, reason,
                         status, idempotency_key, before_order_status, created_at)
                    VALUES (:refund_no, :order_id, :order_no, :user_id, :amount, :refund_type,
                            :reason, 'pending', :idempotency_key, :before_order_status, NOW())
                """),
                {"refund_no": refund_no, "order_id": order_pk, "order_no": order_id,
                 "user_id": owner_user_id, "amount": float(requested_amount),
                 "refund_type": refund_type, "reason": reason, "idempotency_key": idem,
                 "before_order_status": order_status_before},
            )
            refund_id = int(refund_result.lastrowid or 0)
            ticket_result = conn.execute(
                text("""
                    INSERT INTO tickets
                        (ticket_no, user_id, session_id, intent, summary, priority, status,
                         related_order_id, assignee, created_at, updated_at)
                    VALUES (:ticket_no, :user_id, '', 'REFUND', :summary, 'high', 'new',
                            :order_id, NULL, NOW(), NOW())
                """),
                {"ticket_no": ticket_no, "user_id": owner_user_id,
                 "summary": f"退款申请 amount={amount_text} reason={reason}"[:2000],
                 "order_id": order_id},
            )
            ticket_id = int(ticket_result.lastrowid or 0)
            conn.execute(
                text("""
                    INSERT INTO ticket_events
                        (ticket_id, event_type, from_status, to_status, operator, detail, created_at)
                    VALUES (:ticket_id, 'create', NULL, 'new', 'agent', :detail, NOW())
                """),
                {"ticket_id": ticket_id,
                 "detail": json.dumps({"refund_id": refund_id, "refund_no": refund_no,
                                       "amount": amount_text}, ensure_ascii=False)},
            )
    except IntegrityError as exc:
        # 唯一索引兜底：同幂等键重试返回原单；同单并发重复退款拒绝
        existing = connector.query_one(
            "SELECT id, refund_no, amount, status FROM refunds "
            "WHERE order_no = :order_no AND idempotency_key = :idem LIMIT 1",
            {"order_no": order_id, "idem": idem},
        )
        if existing:
            ticket = connector.query_one(
                "SELECT ticket_id, ticket_no FROM tickets WHERE related_order_id = :order_no "
                "ORDER BY ticket_id DESC LIMIT 1", {"order_no": order_id},
            )
            logger.info("[refund] 幂等重试命中 refund_no=%s order=%s",
                        existing["refund_no"], order_id)
            return {"refund_id": int(existing["id"]), "refund_no": existing["refund_no"],
                    "ticket_id": int(ticket["ticket_id"]) if ticket else 0,
                    "ticket_no": ticket["ticket_no"] if ticket else "",
                    "order_id": order_id, "amount": existing["amount"],
                    "status": existing["status"], "idempotent": True}
        logger.warning("[refund] 唯一约束拦截重复退款 order=%s: %s",
                       order_id, str(getattr(exc, "orig", exc))[:300])
        raise ToolError(ErrorCode.BIZ_REJECT, f"重复退款被唯一约束拦截: {order_id}",
                        "该订单已有处理中的退款申请，请勿重复提交。") from None

    logger.info("[refund] 提交成功 refund_no=%s order=%s amount=%s",
                refund_no, order_id, amount_text)
    return {"refund_id": refund_id, "refund_no": refund_no, "ticket_id": ticket_id,
            "ticket_no": ticket_no, "order_id": order_id,
            "amount": float(requested_amount), "status": "pending"}

def escalate_to_human_impl(
    session_id: str,
    user_id: str,
    reason: str,
    confidence: float = 0.0,
    context: str = "",
    ) -> dict[str, Any]:
    session_id, user_id = _bind_principal(user_id, session_id, "escalate_to_human")
    reason = _require_text(reason, "reason", 500)
    try:
        score = float(confidence or 0.0)
    except (TypeError, ValueError):
        raise ToolError(ErrorCode.INVALID_ARGS, f"confidence 非数值: {confidence!r}")
    if not 0.0 <= score <= 1.0:
        raise ToolError(ErrorCode.INVALID_ARGS, f"confidence 越界: {score}")

    context_payload = _load_json(context, {})
    context_json = json.dumps(context_payload, ensure_ascii=False, default=str)[:60000]
    # A11：同一 session 只保留一条 open handoff；已有 queued/taken 时复用它，
    # 避免坐席台看到多行而用户端 latest_handoff 只取最新一条造成两边不一致。
    with connector.transaction() as conn:
        existing = conn.execute(
            text("""
                SELECT handoff_id, status
                FROM handoff_records
                WHERE session_id = :session_id AND status IN ('queued', 'taken')
                ORDER BY created_at DESC, id DESC
                LIMIT 1
                FOR UPDATE
            """),
            {"session_id": session_id},
        ).mappings().first()
        if existing:
            handoff_id = str(existing.get("handoff_id"))
            status = str(existing.get("status") or "queued")
            # 历史脏数据可能有多条 open；除保留的这条外一律关闭，保证唯一
            conn.execute(
                text("""
                    UPDATE handoff_records
                    SET status = 'closed'
                    WHERE session_id = :session_id
                      AND status IN ('queued', 'taken')
                      AND handoff_id <> :handoff_id
                """),
                {"session_id": session_id, "handoff_id": handoff_id},
            )
            conn.execute(
                text("""
                    UPDATE handoff_records
                    SET user_id = :user_id, reason = :reason,
                        confidence = :confidence, context_json = :context_json,
                        queue = 'human_cs'
                    WHERE handoff_id = :handoff_id
                """),
                {
                    "handoff_id": handoff_id, "user_id": user_id, "reason": reason,
                    "confidence": score, "context_json": context_json,
                },
            )
            logger.info("[handoff] 复用 open handoff handoff_id=%s session=%s status=%s",
                        handoff_id, session_id, status)
            return {"handoff_id": handoff_id, "status": status, "queue": "human_cs",
                    "context_saved": True, "session_id": session_id, "reused": True}

        handoff_id = f"HO{uuid.uuid4().hex[:10].upper()}"
        conn.execute(
            text("""
                INSERT INTO handoff_records
                    (handoff_id, session_id, user_id, reason, confidence, context_json, queue, status, created_at)
                VALUES (:handoff_id, :session_id, :user_id, :reason, :confidence, :context_json, 'human_cs', 'queued', NOW())
            """),
            {
                "handoff_id": handoff_id, "session_id": session_id, "user_id": user_id,
                "reason": reason, "confidence": score, "context_json": context_json,
            },
        )
    logger.info("[handoff] 转人工 handoff_id=%s session=%s confidence=%.2f", handoff_id, session_id, score)
    # FR-8：坐席可见完整 trace，这里返回可拉取的凭证
    return {"handoff_id": handoff_id, "status": "queued", "queue": "human_cs",
            "context_saved": True, "session_id": session_id}

# ==================================================================== args_schema
# 注意：业务格式校验不放在这里。pydantic 抛 ValidationError 会绕过 tool_guard，
# 只有 langchain-core 支持 handle_validation_error 时才能兜住，所以 impl 里再校验一层。
class QueryOrderInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order_id: str = Field(..., min_length=4, max_length=32, description="订单号，如 10086")

class QueryLogisticsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tracking_no: str | None = Field(default=None, description="物流单号，与 order_id 至少提供一个")
    order_id: str | None = Field(default=None, description="订单号，与 tracking_no 至少提供一个")

class RescheduleAppointmentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    appointment_id: str = Field(..., min_length=2, max_length=40, description="预约编号")
    new_time: str = Field(..., description="新预约时间，严格格式 YYYY-MM-DD HH:mm，不得自行换算")
    reason: str = Field(default="", max_length=200, description="改期原因，可空")
    confirm_token: str = Field(default="", description="用户确认后由系统签发的令牌，未确认时不要调用")

class QueryTicketInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ticket_id: int = Field(..., ge=1, description="工单 ID")

class ListTicketsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: str = Field(..., min_length=1, max_length=64, description="用户 ID")
    status: str = Field(default="", description="工单状态：new/processing/resolved/closed，空表示全部")
    limit: int = Field(default=10, ge=1, le=50, description="返回条数上限，最大 50")

class CheckRefundInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order_id: str = Field(..., min_length=4, max_length=32, description="订单号")

class SearchKnowledgeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(..., min_length=1, max_length=200, description="检索问题，用用户原话或改写后的问题")
    top_k: int = Field(default=5, ge=1, le=10, description="返回片段数")
    category: str = Field(default="", max_length=40, description="类目关键词过滤，可空")

class GetCurrentTimeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

class CreateTicketInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: str = Field(..., min_length=1, max_length=64, description="用户 ID")
    session_id: str = Field(..., min_length=1, max_length=64, description="会话 ID")
    intent: str = Field(..., description="意图标签：REFUND/COMPLAINT/RESCHEDULE/ORDER_QUERY/KB_QA 等")
    summary: str = Field(..., min_length=1, max_length=2000, description="工单摘要，含关键事实，不含内部字段名")
    priority: str = Field(default="normal", description="优先级：low/normal/high/urgent")
    related_order_id: str = Field(default="", max_length=32, description="关联订单号，可空")
    trace: str = Field(default="", description="工具调用与决策过程 JSON 字符串，可空")

class UpdateTicketStatusInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ticket_id: int = Field(..., ge=1, description="工单 ID")
    to_status: str = Field(..., description="目标状态：processing/resolved/closed")
    reason: str = Field(default="", max_length=500, description="变更原因")

class SubmitRefundInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order_id: str = Field(..., min_length=4, max_length=32, description="订单号")
    reason: str = Field(..., min_length=1, max_length=500, description="退款原因，取用户原话")
    refund_type: str = Field(default="refund_only", description="refund_only 仅退款 / return_refund 退货退款")
    amount: float | None = Field(default=None, gt=0, description="本次退款金额，省略表示退剩余全额")
    confirm_token: str = Field(default="", description="用户明确确认后由系统签发的令牌")

class EscalateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(..., min_length=1, max_length=64, description="会话 ID")
    user_id: str = Field(..., min_length=1, max_length=64, description="用户 ID")
    reason: str = Field(..., min_length=1, max_length=500, description="转人工原因")
    confidence: float = Field(default=0.0, ge=0.0, le=1.0, description="当前意图置信度")
    context: str = Field(default="", description="完整上下文 JSON 字符串：历史、工具结果、trace")

# ==================================================================== @tool 薄壳
@tool_guard("query_order")
def query_order(order_id: str) -> dict[str, Any]:
    return query_order_impl(order_id)

@tool_guard("query_logistics")
def query_logistics(tracking_no: str | None = None, order_id: str | None = None) -> dict[str, Any]:
    return query_logistics_impl(tracking_no, order_id)

@tool_guard("reschedule_appointment")
def reschedule_appointment(appointment_id: str, new_time: str,
                           reason: str = "", confirm_token: str = "") -> dict[str, Any]:
    return reschedule_appointment_impl(appointment_id, new_time, reason, confirm_token)

@tool_guard("query_ticket")
def query_ticket(ticket_id: int) -> dict[str, Any]:
    return query_ticket_impl(ticket_id)

@tool_guard("list_tickets")
def list_tickets(user_id: str, status: str = "", limit: int = 10) -> dict[str, Any]:
    return list_tickets_impl(user_id, status, limit)

@tool_guard("check_refund_eligibility")
def check_refund_eligibility(order_id: str) -> dict[str, Any]:
    return check_refund_eligibility_impl(order_id)

@tool_guard("search_knowledge_base")
def search_knowledge_base(query: str, top_k: int = 5, category: str = "") -> dict[str, Any]:
    return search_knowledge_base_impl(query, top_k, category)

@tool_guard("get_current_time")
def get_current_time() -> dict[str, Any]:
    return get_current_time_impl()

@tool_guard("create_ticket")
def create_ticket(user_id: str, session_id: str, intent: str, summary: str,
                  priority: str = "normal", related_order_id: str = "",
                  trace: str = "") -> dict[str, Any]:
    return create_ticket_impl(user_id, session_id, intent, summary, priority, related_order_id, trace)

@tool_guard("update_ticket_status")
def update_ticket_status(ticket_id: int, to_status: str, reason: str = "") -> dict[str, Any]:
    return update_ticket_status_impl(ticket_id, to_status, reason)

@tool_guard("submit_refund")
def submit_refund(order_id: str, reason: str, refund_type: str = "refund_only",
                  confirm_token: str = "", amount: float | None = None) -> dict[str, Any]:
    return submit_refund_impl(order_id, reason, confirm_token, refund_type, amount)

@tool_guard("escalate_to_human")
def escalate_to_human(session_id: str, user_id: str, reason: str,
                      confidence: float = 0.0, context: str = "") -> dict[str, Any]:
    return escalate_to_human_impl(session_id, user_id, reason, confidence, context)

# ==================================================================== 工具注册表
# FR-19：只读与写入分开，白名单从 config/agent.yml 读
READ_TOOLS: list[StructuredTool] = [
    _build_tool("query_order",
                "按订单号查询订单详情：状态、金额、支付方式、收货信息、商品明细。用于「我的订单到哪了」「订单多少钱」等查询。",
                QueryOrderInput, query_order),
    _build_tool("query_logistics",
                "按物流单号或订单号查询物流状态与轨迹节点。二者至少提供一个。",
                QueryLogisticsInput, query_logistics),
    _build_tool("query_ticket",
                "按工单 ID 查询工单详情与全部流转记录。坐席接管时用它拉取完整 trace。",
                QueryTicketInput, query_ticket),
    _build_tool("list_tickets",
                "按用户 ID 列出工单，可按状态过滤。用户问「我的工单处理到哪了」时使用。",
                ListTicketsInput, list_tickets),
    _build_tool("check_refund_eligibility",
                "校验订单是否可退款，并返回可退金额与件数。金额由数据库聚合，不要自行计算或改写。",
                CheckRefundInput, check_refund_eligibility),
    _build_tool("search_knowledge_base",
                "检索商品资料与平台规则知识库，返回带来源编号的片段。政策、参数、流程类问题用它，不要用实时数据类问题。",
                SearchKnowledgeInput, search_knowledge_base),
    _build_tool("get_current_time",
                "获取平台当前时间（Asia/Shanghai）。涉及「今天/明天/本周」时必须先调用，禁止自行推算日期。",
                GetCurrentTimeInput, get_current_time),
]

WRITE_TOOLS: list[StructuredTool] = [
    _build_tool("reschedule_appointment",
                "修改预约时间。属于写操作，必须先在对话中取得用户明确确认并拿到 confirm_token，否则不要调用。",
                RescheduleAppointmentInput, reschedule_appointment),
    _build_tool("create_ticket",
                "创建工单，状态初始为 new。退款、投诉等需要流转的诉求在确认事实后调用。",
                CreateTicketInput, create_ticket),
    _build_tool("update_ticket_status",
                "变更工单状态，只能按 new->processing->resolved->closed 流转，closed 为终态。",
                UpdateTicketStatusInput, update_ticket_status),
    _build_tool("submit_refund",
                "提交退款申请并自动生成退款工单。属于资金类不可逆操作，必须先调用 check_refund_eligibility 并获得用户明确确认与 confirm_token。",
                SubmitRefundInput, submit_refund),
    _build_tool("escalate_to_human",
                "转人工坐席，携带完整上下文。置信度过低、用户主动要求、业务拒绝或未知异常时调用。",
                EscalateInput, escalate_to_human),
]

AGENT_TOOLS: list[StructuredTool] = READ_TOOLS + WRITE_TOOLS

TOOL_MAP: dict[str, StructuredTool] = {item.name: item for item in AGENT_TOOLS}

def get_tools(names: list[str] | None = None) -> list[StructuredTool]:
    """按白名单取工具；names 为空时返回全部"""
    if not names:
        return AGENT_TOOLS
    missing = [name for name in names if name not in TOOL_MAP]
    if missing:
        logger.warning("[tools] 请求了未注册的工具: %s", missing)
    return [TOOL_MAP[name] for name in names if name in TOOL_MAP]

if __name__ == "__main__":
    # 只用只读工具自测，避免污染业务表；全部失败也只会返回信封，不会抛异常
    sample_order = "744510075789487942"  # 取库里真实存在的 orders.order_no
    for tool_obj in READ_TOOLS:
        print(f"--- {tool_obj.name}")
        print(f"    args: {list(tool_obj.args.keys())}")
    print(get_current_time())
    print(query_order(sample_order))
    print(query_logistics(order_id=sample_order))
    print(check_refund_eligibility(sample_order))
    print(search_knowledge_base("保健食品页面必须标注的警示语是什么？", top_k=3))
