"""
订单域服务层（唯一 SQL 来源）

职责边界：
1. 订单 / 物流 / 预约 / 退款资格相关的 SQL 与业务口径全部收敛在本模块，
   agent/tools/agent_tools.py 与 agent/tools/mcp_server.py 只做参数校验、信封包装与协议适配
2. 不依赖 LangChain / FastMCP / FastAPI，可被脚本、单测、MCP Server 直接调用
3. 金额、可退件数、状态一律来自 SQL 聚合或库内真实列，服务层只做「读结果 + 规则判定」，
   不做模型可改写的推算（refund_confirmation.txt 规则 1）
4. 错误统一抛 OrderServiceError(code, detail, public_message)：
   code 与 agent_tools.ErrorCode 取值一致，由上层翻译成 ToolError，
   这样服务层不需要反向 import 工具层，也不会产生循环依赖
"""

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Iterator

from sqlalchemy import text

from mysql.mysql_connector import connector
from utils.config_hanlder import agent_conf
from utils.logger_handler import get_logger

logger = get_logger("agent")

# ==================================================================== 错误契约
# 取值与 agent_tools.ErrorCode 一一对应：工具层负责把字符串翻译成枚举
CODE_INVALID_ARGS = "INVALID_ARGS"
CODE_NOT_FOUND = "NOT_FOUND"
CODE_BIZ_REJECT = "BIZ_REJECT"


class OrderServiceError(Exception):
    """订单域受控异常：detail 进日志，public_message 直接面向用户，不含字段名与堆栈。"""

    def __init__(self, code: str, detail: str = "", public_message: str | None = None) -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail
        self.public_message = public_message


# ==================================================================== 码表与业务常量
# 码表与库里的 CHECK 约束一一对应：orders.status 0-5、logistics.status 0-4、payment_method 1-3
# 现库没有字典表，语义待业务确认；调整口径只需要改下面三个常量
ORDER_STATUS_TEXT = {0: "待支付", 1: "已支付", 2: "已发货", 3: "已签收", 4: "已取消", 5: "退款中"}
LOGISTICS_STATUS_TEXT = {0: "待揽收", 1: "运输中", 2: "派送中", 3: "已签收", 4: "物流异常"}
PAY_METHOD_TEXT = {1: "支付宝", 2: "微信", 3: "银行卡"}
REFUNDABLE_ORDER_STATUSES = (1, 2, 3)  # 已支付 / 已发货 / 已签收
RESCHEDULABLE_APPOINTMENT_STATUSES = ("booked", "pending")

DATETIME_FMT = "%Y-%m-%d %H:%M"

ORDER_NO_RE = re.compile(r"^[A-Za-z0-9_-]{4,32}$")
TRACKING_RE = re.compile(r"^[A-Za-z0-9]{6,40}$")
APPOINTMENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{2,40}$")
USER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

DEFAULT_PAGE_LIMIT = 10
MAX_PAGE_LIMIT = 50

# ==================================================================== 调用方身份
# 归属校验的 caller 只能由编排层注入：模型参数里没有这个字段，工具签名也不变。
# 没有 caller 时一律 fail-closed（按 NOT_FOUND 处理），避免被用来探测他人数据。
_CALLER: ContextVar[str] = ContextVar("order_caller", default="")


@contextmanager
def caller_scope(user_id: Any) -> Iterator[str]:
    """在编排层圈定当前请求的调用方；节点内调用服务层即自动带上 owner 条件。"""
    token = _CALLER.set(str(user_id or "").strip())
    try:
        yield _CALLER.get()
    finally:
        _CALLER.reset(token)


def current_caller() -> str:
    return _CALLER.get()


def _require_caller(explicit: Any = None, *, numeric: bool = False) -> str:
    """取调用方身份；缺失/格式不符直接按「不存在」返回，不暴露鉴权语义。"""
    caller = str(explicit or "").strip() or current_caller()
    if not caller or not USER_ID_RE.match(caller):
        raise OrderServiceError(CODE_NOT_FOUND, "缺少调用方身份（caller）",
                                "没有查询到相关记录，请确认单号是否正确。")
    if numeric and not caller.isdigit():
        # orders / user_address 的 user_id 是数值主键，非数字 caller 不可能有归属
        raise OrderServiceError(CODE_NOT_FOUND, f"调用方不是业务用户: {caller!r}",
                                "没有查询到相关记录，请确认单号是否正确。")
    return caller


def _conf(key: str, default: Any = None) -> Any:
    conf = agent_conf or {}
    if not isinstance(conf, dict):
        return default
    return conf.get(key, default)


# ==================================================================== 入参规范化
def normalize_order_no(value: Any) -> str:
    """order_id 对应 orders.order_no（业务单号），自增主键 orders.id 只在内部流转。"""
    content = str(value or "").strip()
    if not content:
        raise OrderServiceError(CODE_INVALID_ARGS, "order_id 为空", "请提供订单号。")
    if not ORDER_NO_RE.match(content):
        raise OrderServiceError(CODE_INVALID_ARGS, f"order_id 非法: {content!r}",
                                "订单号格式不正确，请核对后重新提供。")
    return content


def normalize_tracking_no(value: Any) -> str:
    content = str(value or "").strip()
    if not content:
        return ""
    if not TRACKING_RE.match(content):
        raise OrderServiceError(CODE_INVALID_ARGS, f"tracking_no 非法: {content!r}",
                                "物流单号格式不正确，请核对后重新提供。")
    return content


def normalize_user_id(value: Any) -> str:
    content = str(value or "").strip()
    if not content:
        raise OrderServiceError(CODE_INVALID_ARGS, "user_id 为空", "请提供用户标识。")
    if not USER_ID_RE.match(content):
        raise OrderServiceError(CODE_INVALID_ARGS, f"user_id 非法: {content!r}",
                                "用户标识格式不正确，请核对后重新提供。")
    return content


def normalize_appointment_id(value: Any) -> str:
    content = str(value or "").strip()
    if not content:
        raise OrderServiceError(CODE_INVALID_ARGS, "appointment_id 为空", "请提供预约编号。")
    if not APPOINTMENT_ID_RE.match(content):
        raise OrderServiceError(CODE_INVALID_ARGS, f"appointment_id 非法: {content!r}",
                                "预约编号格式不正确，请核对后重新提供。")
    return content


def normalize_appointment_time(value: Any) -> str:
    """对齐 slot_extraction 规则 6：格式不符不得自行改写，也不替用户换算「明天」。"""
    content = str(value or "").strip()
    try:
        datetime.strptime(content, DATETIME_FMT)
    except ValueError:
        raise OrderServiceError(CODE_INVALID_ARGS, f"new_time 格式非法: {content!r}",
                                "请按 2026-11-25 14:30 的格式提供新的预约时间。") from None
    return content


def normalize_limit(limit: Any, default: int = DEFAULT_PAGE_LIMIT) -> int:
    try:
        value = int(limit)
    except (TypeError, ValueError):
        value = default
    return max(1, min(value, MAX_PAGE_LIMIT))


def _mask_phone(phone: Any) -> str:
    """NFR-5：手机号回模型 / 落日志前先脱敏。"""
    content = str(phone or "").strip()
    if len(content) < 7:
        return ""
    return f"{content[:3]}****{content[-4:]}"


def _load_json(raw: Any, default: Any) -> Any:
    if raw in (None, ""):
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


# ==================================================================== SQL
ORDER_SQL = """
SELECT o.id AS order_pk, o.order_no, o.user_id, o.address_id, o.status AS order_status,
       o.total_amount, o.discount_amount, o.freight, o.pay_amount,
       o.payment_method, o.created_at, o.updated_at,
       (SELECT p.pay_no FROM payment p
         WHERE p.order_id = o.id ORDER BY p.id DESC LIMIT 1) AS pay_no,
       (SELECT p.paid_at FROM payment p
         WHERE p.order_id = o.id AND p.paid_at IS NOT NULL ORDER BY p.id DESC LIMIT 1) AS paid_at,
       (SELECT l.shipped_at FROM logistics l
         WHERE l.order_id = o.id AND l.shipped_at IS NOT NULL ORDER BY l.id DESC LIMIT 1) AS shipped_at,
       (SELECT l.delivered_at FROM logistics l
         WHERE l.order_id = o.id AND l.delivered_at IS NOT NULL ORDER BY l.id DESC LIMIT 1) AS delivered_at,
       (SELECT l.logistics_no FROM logistics l
         WHERE l.order_id = o.id ORDER BY l.id DESC LIMIT 1) AS logistics_no,
       (SELECT l.carrier FROM logistics l
         WHERE l.order_id = o.id ORDER BY l.id DESC LIMIT 1) AS carrier
FROM orders o
WHERE o.order_no = :order_no AND o.user_id = CAST(:caller AS UNSIGNED)
LIMIT 1
"""

ITEM_SQL = """
SELECT id AS item_id, sku_id, product_name, spec_json, price, quantity, total_amount
FROM order_item
WHERE order_id = :order_id
ORDER BY id
"""

ADDRESS_SQL = """
SELECT receiver_name, receiver_phone, province, city, district, detail_address
FROM user_address
WHERE id = :address_id AND user_id = CAST(:caller AS UNSIGNED)
LIMIT 1
"""

LOGISTICS_SQL = """
SELECT l.id AS logistics_pk, o.order_no, l.logistics_no, l.carrier,
       l.status AS logistics_status, l.freight,
       l.shipped_at, l.delivered_at, l.created_at, l.updated_at
FROM logistics l
JOIN orders o ON o.id = l.order_id
WHERE {cond}
  AND o.user_id = CAST(:caller AS UNSIGNED)
ORDER BY l.updated_at DESC, l.id DESC
LIMIT 1
"""

LIST_ORDERS_SQL = """
SELECT o.order_no, o.status AS order_status, o.pay_amount, o.created_at,
       (SELECT l.logistics_no FROM logistics l
         WHERE l.order_id = o.id ORDER BY l.id DESC LIMIT 1) AS logistics_no,
       (SELECT l.status FROM logistics l
         WHERE l.order_id = o.id ORDER BY l.id DESC LIMIT 1) AS logistics_status
FROM orders o
WHERE o.user_id = CAST(:caller AS UNSIGNED){status_cond}
ORDER BY o.created_at DESC, o.id DESC
LIMIT :_limit
"""

# 原库没有 after_sale_status、refundable_qty 两列：售后状态改查 refunds，签收时间取 logistics.delivered_at
REFUND_CHECK_SQL = """
SELECT o.id AS order_pk, o.order_no, o.user_id,
       o.status AS order_status, o.pay_amount,
       (SELECT MAX(l.delivered_at) FROM logistics l WHERE l.order_id = o.id) AS signed_at,
       DATEDIFF(NOW(), (SELECT MAX(l.delivered_at) FROM logistics l WHERE l.order_id = o.id))
           AS days_after_sign,
       (SELECT COALESCE(SUM(r.amount), 0) FROM refunds r
         WHERE r.order_id = o.id
           AND r.status IN ('pending', 'approved', 'refunded')) AS refunded_total,
       (SELECT COUNT(*) FROM order_item i WHERE i.order_id = o.id) AS refundable_item_count,
       (SELECT COUNT(*) FROM refunds r
         WHERE r.order_id = o.id AND r.status IN ('pending', 'approved')) AS open_refund_count
FROM orders o
WHERE o.order_no = :order_no AND o.user_id = CAST(:caller AS UNSIGNED)
LIMIT 1
"""

MONEY_QUANT = Decimal("0.01")


def _money(value: Any) -> Decimal:
    """把数据库金额或外部入参统一到“分”，金额比较不在 float 上做。"""
    if isinstance(value, Decimal):
        amount = value
    else:
        try:
            amount = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            raise OrderServiceError(CODE_INVALID_ARGS, f"金额不是有效数字: {value!r}",
                                    "退款金额格式不正确，请核对后重新提供。") from None
    if not amount.is_finite():
        raise OrderServiceError(CODE_INVALID_ARGS, f"金额不是有限数字: {value!r}",
                                "退款金额格式不正确，请核对后重新提供。")
    return amount.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)

APPOINTMENT_SQL = """
SELECT appointment_id, user_id, service_type, scheduled_at, status, store_id, remark
FROM appointments
WHERE appointment_id = :appointment_id AND user_id = :caller
LIMIT 1
"""

LIST_APPOINTMENTS_SQL = """
SELECT appointment_id, user_id, service_type, scheduled_at, status, store_id, remark
FROM appointments
WHERE user_id = :caller
ORDER BY scheduled_at DESC
LIMIT :_limit
"""

UPDATE_APPOINTMENT_SQL = """
UPDATE appointments
SET scheduled_at = :new_time, updated_at = NOW()
WHERE appointment_id = :appointment_id AND user_id = :caller
  AND status IN ('booked', 'pending')
"""

INSERT_APPOINTMENT_EVENT_SQL = """
INSERT INTO appointment_events
    (appointment_id, event_type, before_value, after_value, remark, created_at)
VALUES (:appointment_id, 'reschedule', :before_value, :after_value, :remark, NOW())
"""


# ==================================================================== 只读：订单 / 物流
def get_order(order_no: str, *, caller_user_id: str | None = None) -> dict[str, Any]:
    """按业务单号查订单详情；明细与收货地址都用内部主键回查。

    caller_user_id 只能由编排层注入，不来自模型参数：订单不存在或不属于调用方，
    统一返回 NOT_FOUND，避免把老单号当成越权探测入口。
    """
    order_no = normalize_order_no(order_no)
    caller = _require_caller(caller_user_id, numeric=True)
    order = connector.query_one(ORDER_SQL, {"order_no": order_no, "caller": caller})
    if not order:
        raise OrderServiceError(CODE_NOT_FOUND, f"订单不存在或不属于调用方: {order_no}",
                                "没有查询到该订单，请确认订单号是否正确。")

    items = connector.query_all(ITEM_SQL, {"order_id": order["order_pk"]})
    for item in items:
        item["spec"] = _load_json(item.pop("spec_json", None), {})

    order["order_id"] = order.pop("order_no")
    order["status"] = order.pop("order_status")
    order["status_text"] = ORDER_STATUS_TEXT.get(order["status"], "未知状态")
    order["payment_method_text"] = PAY_METHOD_TEXT.get(order.get("payment_method"), "")
    order["items"] = items
    order["address"] = _get_address(order.pop("address_id", None), caller)
    return order


def _get_address(address_id: Any, caller: str) -> dict[str, Any] | None:
    """收货信息：地址表按 owner 关联，手机号脱敏后再回给模型。"""
    try:
        key = int(address_id) if address_id not in (None, "", 0) else 0
    except (TypeError, ValueError):
        key = 0
    if key <= 0:
        return None
    row = connector.query_one(ADDRESS_SQL, {"address_id": key, "caller": caller})
    if not row:
        return None
    row["full_address"] = "".join(
        str(row.get(part) or "").strip() for part in ("province", "city", "district", "detail_address")
    )
    row["receiver_phone"] = _mask_phone(row.get("receiver_phone"))
    return row


def get_logistics(tracking_no: str | None = None, order_no: str | None = None,
                  *, caller_user_id: str | None = None) -> dict[str, Any]:
    """按物流单号或订单号查最新一条物流记录，两者至少提供一个。"""
    tracking = normalize_tracking_no(tracking_no)
    order = str(order_no or "").strip()
    if not tracking and not order:
        raise OrderServiceError(CODE_INVALID_ARGS, "tracking_no 与 order_id 至少提供一个",
                                "请提供物流单号或订单号。")
    caller = _require_caller(caller_user_id, numeric=True)

    if tracking:
        cond, params = "l.logistics_no = :logistics_no", {"logistics_no": tracking}
    else:
        cond, params = "o.order_no = :order_no", {"order_no": normalize_order_no(order)}
    params["caller"] = caller

    record = connector.query_one(LOGISTICS_SQL.format(cond=cond), params)
    if not record:
        raise OrderServiceError(
            CODE_NOT_FOUND,
            f"物流记录不存在或不属于调用方 tracking_no={tracking} order_id={order}",
            "没有查询到物流信息，请确认订单号或物流单号。",
        )

    record["status"] = record.pop("logistics_status")
    record["status_text"] = LOGISTICS_STATUS_TEXT.get(record["status"], "未知状态")
    return record


def list_user_orders(user_id: str, status: int | None = None,
                     limit: int = DEFAULT_PAGE_LIMIT, *,
                     caller_user_id: str | None = None) -> dict[str, Any]:
    """按调用方列出订单，供「我最近的订单」类问题使用；模型传入的 user_id 不决定归属。"""
    normalize_user_id(user_id)
    caller = _require_caller(caller_user_id, numeric=True)
    params: dict[str, Any] = {"caller": caller, "_limit": normalize_limit(limit)}
    status_cond = ""
    if status is not None:
        params["order_status"] = int(status)
        status_cond = " AND o.status = :order_status"

    rows = connector.query_all(LIST_ORDERS_SQL.format(status_cond=status_cond), params)
    for row in rows:
        row["order_id"] = row.pop("order_no")
        row["status"] = row.pop("order_status")
        row["status_text"] = ORDER_STATUS_TEXT.get(row["status"], "未知状态")
        logistics_status = row.pop("logistics_status", None)
        row["logistics_status_text"] = LOGISTICS_STATUS_TEXT.get(logistics_status, "")
    return {"count": len(rows), "orders": rows}


# ==================================================================== 只读：退款资格
def get_refund_eligibility(order_no: str, window_days: int | None = None,
                           *, caller_user_id: str | None = None,
                           session: Any = None) -> dict[str, Any]:
    """只判断能不能退、退多少；金额由 SQL 聚合得出，模型不得再算一次。

    session 只服务写路径：退款提交在事务内拿到订单行锁后，用同一连接做权威判定，
    让「资格校验 + 写退款 + 建工单」共用一份事务快照；不作为工具参数对外暴露。
    """
    order_no = normalize_order_no(order_no)
    caller = _require_caller(caller_user_id, numeric=True)
    params = {"order_no": order_no, "caller": caller}
    if session is None:
        row = connector.query_one(REFUND_CHECK_SQL, params)
    else:
        hit = session.execute(text(REFUND_CHECK_SQL), params).mappings().first()
        row = dict(hit) if hit else None
    if not row:
        raise OrderServiceError(CODE_NOT_FOUND, f"订单不存在或不属于调用方: {order_no}",
                                "没有查询到该订单，请确认订单号是否正确。")

    window = int(window_days if window_days is not None else _conf("refund_window_days", 7))
    status = row.get("order_status")
    status_text = ORDER_STATUS_TEXT.get(status, "未知状态")
    pay_amount = _money(row.get("pay_amount") or 0)
    refunded_total = _money(row.get("refunded_total") or 0)
    # 部分退款与运费退还：可退上限 = 实付（含运费、已扣优惠）- 已退/在途。
    remaining_amount = max(pay_amount - refunded_total, Decimal("0.00"))
    reasons: list[str] = []

    if int(row.get("open_refund_count") or 0) > 0:
        reasons.append("该订单已有处理中的退款申请")
    if status not in REFUNDABLE_ORDER_STATUSES:
        reasons.append(f"订单当前状态为「{status_text}」，不支持退款")

    signed_at = row.get("signed_at")
    days = row.get("days_after_sign")
    if signed_at is None:
        # fail-closed：缺少签收事实时不自动放行。
        reasons.append("缺少签收时间，需人工核实退款资格")
    else:
        try:
            signed_days = int(days if days is not None else -1)
        except (TypeError, ValueError):
            signed_days = -1
        if signed_days < 0:
            reasons.append("签收时间异常，需人工核实")
        elif signed_days > window:
            reasons.append(f"已超过签收后 {window} 天无理由退货期")

    if remaining_amount <= 0:
        reasons.append("该订单已无剩余可退金额")

    return {
        "eligible": not reasons,
        "reasons": reasons,
        "order_id": order_no,
        "order_pk": row.get("order_pk"),
        "user_id": row.get("user_id"),
        "order_status": status,
        "order_status_text": status_text,
        "remaining_amount": float(remaining_amount),
        # 兼容旧调用：amount 不再代表商品原价，而是本次最多可退金额。
        "amount": float(remaining_amount),
        "item_count": int(row.get("refundable_item_count") or 0),
        "days_after_sign": days,
        "window_days": window,
        "signed_at": signed_at,
        "refunded_total": float(refunded_total),
        "amount_source": "pay_amount − 已退/在途，非商品原价",
    }


def settle_refund(refund_id: int, status: str, operator: str) -> dict[str, Any]:
    """结案或审批退款，并在同一事务内维护订单状态机。

    部分退款结案后若仍有余额，订单回退到提交退款前状态；只有累计退满才置 4。
    """
    target_status = str(status or "").strip().lower()
    if target_status not in ("approved", "rejected", "refunded"):
        raise ValueError("非法退款状态")
    try:
        settlement_id = int(refund_id)
    except (TypeError, ValueError):
        raise ValueError("非法退款单 ID") from None
    if settlement_id <= 0:
        raise ValueError("非法退款单 ID")
    operator_name = str(operator or "").strip()
    if not operator_name:
        raise ValueError("操作人不能为空")

    with connector.transaction() as conn:
        row = conn.execute(
            text("""
                SELECT id, order_id, before_order_status
                FROM refunds
                WHERE id = :id AND status IN ('pending', 'approved')
                FOR UPDATE
            """),
            {"id": settlement_id},
        ).mappings().first()
        if not row:
            raise ValueError("退款单不存在或已结案")

        before_status = row.get("before_order_status")
        if before_status in (None, ""):
            raise ValueError("退款单缺少提交前订单状态，无法结案")
        before_status = int(before_status)
        order_id = int(row["order_id"])
        settled_at_sql = ", settled_at = NOW()" if target_status != "approved" else ""
        conn.execute(
            text(
                "UPDATE refunds SET status = :status, updated_at = NOW()"
                f"{settled_at_sql} WHERE id = :id"
            ),
            {"status": target_status, "id": settlement_id},
        )

        if target_status == "approved":
            # 审批通过仍处于退款中，等待实际退款完成。
            next_status = 5
        elif target_status == "refunded":
            order_row = conn.execute(
                text("SELECT pay_amount FROM orders WHERE id = :oid FOR UPDATE"),
                {"oid": order_id},
            ).mappings().first()
            if not order_row:
                raise ValueError("退款关联订单不存在")
            settled_row = conn.execute(
                text("""
                    SELECT COALESCE(SUM(amount), 0) AS total
                    FROM refunds
                    WHERE order_id = :oid AND status = 'refunded'
                """),
                {"oid": order_id},
            ).first()
            paid = _money(order_row.get("pay_amount") or 0)
            refunded = _money(settled_row[0] if settled_row else 0)
            remaining = max(paid - refunded, Decimal("0.00"))
            next_status = 4 if remaining <= 0 else before_status
        else:
            next_status = before_status

        if target_status != "approved":
            current_order = conn.execute(
                text("SELECT status FROM orders WHERE id = :oid FOR UPDATE"),
                {"oid": order_id},
            ).first()
            if not current_order or int(current_order[0]) != 5:
                raise ValueError("订单不处于退款中，无法结案")
            conn.execute(
                text("""
                    UPDATE orders SET status = :status, updated_at = NOW()
                    WHERE id = :oid AND status = 5
                """),
                {"status": next_status, "oid": order_id},
            )

    logger.info("[refund] 结案 refund=%s status=%s by=%s order_status=%s",
                settlement_id, target_status, operator_name, next_status)
    return {
        "refund_id": settlement_id,
        "status": target_status,
        "order_id": order_id,
        "before_order_status": before_status,
        "order_status": next_status,
        "operator": operator_name,
    }


# ==================================================================== 预约：读 + 改期
def get_appointment(appointment_id: str, *,
                    caller_user_id: str | None = None) -> dict[str, Any]:
    appt_id = normalize_appointment_id(appointment_id)
    caller = _require_caller(caller_user_id)
    appt = connector.query_one(APPOINTMENT_SQL, {"appointment_id": appt_id, "caller": caller})
    if not appt:
        raise OrderServiceError(CODE_NOT_FOUND, f"预约不存在或不属于调用方: {appt_id}",
                                "没有查询到该预约，请确认预约编号。")
    return appt


def list_user_appointments(user_id: str, limit: int = DEFAULT_PAGE_LIMIT, *,
                           caller_user_id: str | None = None) -> dict[str, Any]:
    normalize_user_id(user_id)
    caller = _require_caller(caller_user_id)
    rows = connector.query_all(
        LIST_APPOINTMENTS_SQL,
        {"caller": caller, "_limit": normalize_limit(limit)},
    )
    return {"count": len(rows), "appointments": rows}


def reschedule_appointment(appointment_id: str, new_time: str, reason: str = "", *,
                          caller_user_id: str | None = None) -> dict[str, Any]:
    """改期写操作：状态校验 + 并发保护 + 事件留痕在一个事务内完成。

    二次确认（confirm_token）属于工具层职责，服务层只保证「被调用时一定落库成功」。
    归属由 caller 决定，不是本人预约一律按 NOT_FOUND 返回。
    """
    appt_id = normalize_appointment_id(appointment_id)
    new_time = normalize_appointment_time(new_time)
    target = datetime.strptime(new_time, DATETIME_FMT)
    caller = _require_caller(caller_user_id)

    appt = connector.query_one(APPOINTMENT_SQL, {"appointment_id": appt_id, "caller": caller})
    if not appt:
        raise OrderServiceError(CODE_NOT_FOUND, f"预约不存在或不属于调用方: {appt_id}",
                                "没有查询到该预约，请确认预约编号。")
    if appt.get("status") not in RESCHEDULABLE_APPOINTMENT_STATUSES:
        raise OrderServiceError(CODE_BIZ_REJECT, f"预约状态不支持改期: {appt.get('status')}",
                                "该预约当前状态无法改期，已为您转接人工客服。")
    if target <= datetime.now():
        raise OrderServiceError(CODE_INVALID_ARGS, "new_time 早于当前时间",
                                "新的预约时间需要晚于当前时间。")

    with connector.transaction() as conn:
        result = conn.execute(
            text(UPDATE_APPOINTMENT_SQL),
            {"new_time": new_time, "appointment_id": appt_id, "caller": caller},
        )
        if not result.rowcount:
            raise OrderServiceError(CODE_BIZ_REJECT, "预约状态已被并发修改")
        conn.execute(
            text(INSERT_APPOINTMENT_EVENT_SQL),
            {
                "appointment_id": appt_id,
                "before_value": str(appt.get("scheduled_at") or ""),
                "after_value": new_time,
                "remark": str(reason or "").strip()[:200],
            },
        )

    logger.info("[order_service] 预约改期 %s: %s -> %s", appt_id, appt.get("scheduled_at"), new_time)
    return {
        "appointment_id": appt_id,
        "before": appt.get("scheduled_at"),
        "after": new_time,
        "status": "booked",
        "operator": "agent",
    }


# ==================================================================== 运维自检
REQUIRED_TABLES = (
    "orders", "order_item", "logistics", "payment", "user_address",
    "appointments", "appointment_events", "refunds",
)


def probe() -> dict[str, Any]:
    """MCP / 运维探活：连接是否可用 + 订单域依赖表是否齐全，不触碰业务写入。"""
    connected = connector.ping()
    tables = connector.get_table_names() if connected else []
    existing = set(tables)
    missing = [name for name in REQUIRED_TABLES if name not in existing]
    result = {
        "ok": bool(connected and not missing),
        "connected": connected,
        "database": str(connector.url).split("@")[-1],
        "tables": len(tables),
        "missing_tables": missing,
    }
    if not result["ok"]:
        logger.error("[order_service] 探活失败: %s", result)
    return result


if __name__ == "__main__":
    print(probe())
    sample = "744510075789487942"  # 库里真实存在的 orders.order_no
    print(get_order(sample))
    print(get_logistics(order_no=sample))
    print(get_refund_eligibility(sample))
