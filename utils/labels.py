"""共享中文文案：用户端、坐席台与后台管理共用同一套枚举译名。

放在 utils 而不是各自页面里，是为了避免三个入口各写一份状态映射后逐渐漂移。
只做「枚举值 -> 展示文案」的纯映射，不包含任何查询或鉴权逻辑。
"""

from __future__ import annotations

from typing import Any, Mapping

TICKET_STATUS_CN = {
    "new": "新建",
    "processing": "处理中",
    "resolved": "已解决",
    "closed": "已关闭",
}
# 兼容既有命名：service_app 一直用 STATUS_CN 指代工单状态
STATUS_CN = TICKET_STATUS_CN

PRIORITY_CN = {"low": "低", "normal": "普通", "high": "高", "urgent": "紧急"}

INTENT_CN = {
    "KB_QA": "知识问答",
    "ORDER_QUERY": "订单查询",
    "RESCHEDULE": "预约改期",
    "REFUND": "退款",
    "COMPLAINT": "投诉",
    "CHITCHAT": "闲聊",
    "CLARIFY": "澄清",
    "ESCALATE": "转人工",
}

HANDOFF_STATUS_CN = {"queued": "待接管", "taken": "处理中", "closed": "已结束"}

EVENT_CN = {
    "create": "创建工单",
    "status_change": "状态流转",
    "assign": "转派",
    "note": "处理备注",
}

ROLE_CN = {
    "customer": "用户",
    "agent": "普通坐席",
    "supervisor": "主管",
    "admin": "管理员",
}

USER_STATUS_CN = {"0": "禁用", "1": "正常"}

AGENT_STATUS_CN = {"active": "启用", "disabled": "禁用"}

GENDER_CN = {"0": "未知", "1": "男", "2": "女"}


def label(mapping: Mapping[Any, str], value: Any, default: str = "-") -> str:
    """按枚举值取中文；数字状态统一转成字符串再查表，避免 int/str 混用漏匹配。"""
    if value is None:
        return default
    if value in mapping:
        return mapping[value]
    key = str(value)
    return mapping.get(key, key or default)


def user_status_cn(value: Any) -> str:
    """user.status 是 tinyint（0 禁用 / 1 正常），未知值原样展示。"""
    return label(USER_STATUS_CN, value, "未知")


def sender_label(sender_type: Any, sender_id: Any = "") -> str:
    """消息发送者展示名：区分顾客、人工坐席、AI 与系统提示。

    接管/结束会话时写入的是 ``sender_type=agent, sender_id=system`` 的系统消息，
    不能展示成「AI 客服」或「人工坐席」，否则用户会误以为坐席手动发送。
    """
    kind = str(sender_type or "").strip().lower()
    sid = str(sender_id or "").strip()
    if kind == "user":
        return "用户"
    if kind == "human":
        return f"人工坐席 {sid}".strip()
    if kind == "agent":
        if sid == "system":
            return "系统提示"
        return "AI 客服"
    return "系统"