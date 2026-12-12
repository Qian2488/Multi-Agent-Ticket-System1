"""后台页面展示工具：脱敏、分页、状态渲染、CSV 导出。

脱敏口径
    手机号 138****5678、账号只留首尾、自由文本用 utils.redact 的手机/邮箱规则替换；
    password_hash / 完整地址 / receiver_phone 在数据访问层就不查询，这里只做兜底。
"""

from __future__ import annotations

import json
import math
import re
from datetime import datetime
from typing import Any, Mapping, Sequence

import pandas as pd
import streamlit as st

from utils.auth import AuthError
from utils.csv_export import rows_to_csv_bytes
from utils.labels import INTENT_CN
from utils.logger_handler import get_logger
from utils.redact import mask_account as _mask_account
from utils.redact import scrub_text

logger = get_logger("admin")

_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[A-Za-z]{2,}")
_ID_CARD_RE = re.compile(
    r"(?<!\d)[1-9]\d{5}(?:18|19|20)\d{2}"
    r"(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)
_DROP_KEYS = frozenset({
    "token", "session_token", "confirm_token", "password", "password_hash",
    "secret", "api_key", "authorization", "cookie",
})

PAGE_SIZE_OPTIONS = (10, 20, 50, 100)
DEFAULT_PAGE_SIZE = 20


# ---------------------------------------------------------------- 脱敏
def mask_phone(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if len(text) >= 7:
        return f"{text[:3]}****{text[-4:]}"
    return "*" * len(text)


def mask_account(value: Any) -> str:
    """兼容页面旧调用；实际规则只维护在 utils.redact。"""
    return _mask_account(value)


def _valid_id_card(candidate: str) -> bool:
    """校验 18 位身份证的真实出生日期和 GB 11643 校验位。"""
    if len(candidate) != 18 or not _ID_CARD_RE.fullmatch(candidate):
        return False
    try:
        birthday = datetime.strptime(candidate[6:14], "%Y%m%d").date()
    except ValueError:
        return False
    if birthday.year < 1800 or birthday > datetime.now().date():
        return False
    weights = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
    checks = "10X98765432"
    checksum = sum(
        int(char) * weight for char, weight in zip(candidate[:17], weights)
    ) % 11
    expected = checks[checksum]
    return candidate[-1].upper() == expected


def mask_free_text(value: Any, limit: int = 2000) -> str:
    """脱敏一段自由文本（会话内容、交接原因、工具参数等）。"""
    text = str(value if value is not None else "")
    text = _ID_CARD_RE.sub(
        lambda match: "******************" if _valid_id_card(match.group(0)) else match.group(0),
        text,
    )
    text = _PHONE_RE.sub("1**********", text)
    text = _EMAIL_RE.sub("***@***", text)
    return text if len(text) <= limit else text[:limit] + "..."


def mask_json(value: Any, depth: int = 0) -> Any:
    """递归脱敏 JSON：丢弃敏感键，文本值做手机/邮箱打码。"""
    if depth > 6:
        return "..."
    if isinstance(value, Mapping):
        return {
            str(key): mask_json(item, depth + 1)
            for key, item in value.items()
            if str(key).lower() not in _DROP_KEYS
        }
    if isinstance(value, (list, tuple)):
        return [mask_json(item, depth + 1) for item in value[:50]]
    if isinstance(value, str):
        return mask_free_text(value)
    return value


def parse_json(value: Any) -> dict[str, Any]:
    """把 context_json / detail 这类可能是字符串的列解析成 dict。"""
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    try:
        parsed = json.loads(str(value))
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def handoff_summary(payload: Mapping[str, Any] | None) -> dict[str, str]:
    """把交接 trace 提成可读摘要；原始 JSON 由页面放进折叠区。"""
    context = dict(payload or {})
    route = context.get("route")
    route = route if isinstance(route, Mapping) else {}

    intent = str(route.get("primary_intent") or context.get("intent") or "").strip()
    intent_text = INTENT_CN.get(intent, intent) or "-"
    confidence = route.get("confidence", context.get("confidence"))
    if isinstance(confidence, (int, float)):
        confidence_text = f"{float(confidence):.2f}"
    else:
        confidence_text = str(confidence or "-")

    missing = route.get("missing_slots") or []
    missing_text = (
        "、".join(str(item) for item in missing)
        if isinstance(missing, (list, tuple))
        else str(missing)
    )
    gap = context.get("gap") or ""
    if isinstance(gap, (dict, list)):
        gap = json.dumps(gap, ensure_ascii=False)
    gap_text = str(gap).strip() or (f"待补：{missing_text}" if missing_text else "无")

    tool_calls = context.get("tool_calls") or []
    tool_calls = tool_calls if isinstance(tool_calls, (list, tuple)) else []
    success = sum(1 for item in tool_calls if isinstance(item, Mapping) and item.get("ok"))
    failed = len(tool_calls) - success
    names = [
        str(item.get("tool"))
        for item in tool_calls
        if isinstance(item, Mapping) and item.get("tool")
    ]
    tool_text = f"{len(tool_calls)} 次（成功 {success}、失败 {failed}）"
    if names:
        tool_text += "；" + "、".join(dict.fromkeys(names))

    route_history = context.get("route_history") or []
    reroute_count = context.get("reroute_count")
    if reroute_count is None:
        reroute_count = len(route_history) if isinstance(route_history, (list, tuple)) else 0
    rag = context.get("rag_verdict") or "未提供"

    return {
        "主意图": intent_text,
        "置信度": confidence_text,
        "缺失槽位": missing_text or "无",
        "交接缺口": gap_text,
        "工具调用": tool_text,
        "RAG 判定": str(rag).strip() or "未提供",
        "Reroute": f"{int(reroute_count)} 轮",
    }


# ---------------------------------------------------------------- 分页
def clamp_page(page: Any, total: int, page_size: int) -> tuple[int, int, int]:
    """返回 (page, pages, offset)，page 越界时自动收敛到合法范围。"""
    size = max(1, min(int(page_size or DEFAULT_PAGE_SIZE), max(PAGE_SIZE_OPTIONS)))
    pages = max(1, math.ceil(max(0, int(total)) / size))
    current = min(max(1, int(page or 1)), pages)
    return current, pages, (current - 1) * size


def page_state_key(key: str) -> str:
    return f"admin_page_{key}"


def reset_page(key: str) -> None:
    """筛选条件变化时回到第一页，避免停在越界页码上看到空列表。"""
    st.session_state[page_state_key(key)] = 1


def pager(total: int, page_size: int, key: str) -> tuple[int, int]:
    """渲染上一页/下一页并返回 (page, offset)；页码存在 session_state 里。"""
    state_key = page_state_key(key)
    page, pages, offset = clamp_page(st.session_state.get(state_key, 1), total, page_size)
    st.session_state[state_key] = page
    prev_col, info_col, next_col = st.columns([1, 4, 1])
    if prev_col.button("上一页", key=f"{state_key}_prev", disabled=page <= 1, width="stretch"):
        st.session_state[state_key] = page - 1
        st.rerun()
    info_col.caption(f"第 {page} / {pages} 页 · 共 {total} 条 · 每页 {page_size} 条")
    if next_col.button("下一页", key=f"{state_key}_next", disabled=page >= pages, width="stretch"):
        st.session_state[state_key] = page + 1
        st.rerun()
    return page, offset


# ---------------------------------------------------------------- 渲染
def render_error(exc: BaseException, action: str = "操作") -> None:
    """统一异常展示：鉴权提示原样给人看，其他异常只给安全文案与日志。"""
    if isinstance(exc, AuthError):
        st.warning(exc.message)
        return
    if isinstance(exc, (ValueError, PermissionError)):
        st.error(f"{action}失败：{exc}")
        return
    # 不打印堆栈：SQLAlchemy 的异常文本会带 [SQL]/[parameters]，这里只留类型与脱敏摘要
    logger.error("[admin] %s失败 type=%s detail=%s", action, type(exc).__name__, scrub_text(exc))
    st.error(f"{action}失败，请稍后重试（错误已记录到日志）")


def show_empty(message: str = "没有符合条件的数据，请调整筛选条件。") -> None:
    st.info(message)


def show_table(rows: Sequence[Mapping[str, Any]], label: str) -> None:
    """空结果与有结果分开渲染，避免空 DataFrame 也画一张表。"""
    if not rows:
        show_empty()
        return
    st.dataframe(pd.DataFrame([dict(row) for row in rows]), hide_index=True, alt=label)


def download_csv(
    rows: Sequence[Mapping[str, Any]],
    filename: str,
    *,
    label: str = "导出 CSV",
    key: str | None = None,
    enabled: bool = True,
) -> None:
    """导出当前页数据；rows_to_csv_bytes 已做公式注入中和与 BOM。"""
    if not rows:
        st.button(label, key=key, disabled=True, width="stretch")
        return
    st.download_button(
        label,
        data=rows_to_csv_bytes(rows),
        file_name=filename,
        mime="text/csv; charset=utf-8",
        icon=":material/download:",
        width="stretch",
        key=key,
        disabled=not enabled,
    )


def csv_filename(prefix: str) -> str:
    """文件名只保留白名单字符，避免 Content-Disposition 被注入。"""
    safe_prefix = re.sub(r"[^A-Za-z0-9_-]", "", str(prefix or "")) or "export"
    return f"{safe_prefix}_export.csv"


def date_range_or_default(value: Any, default_days: int = 30) -> tuple[str, str]:
    """把 date_input 的值归一化成 (start, end) 字符串；未选时默认近 N 天。"""
    from datetime import date, timedelta

    if isinstance(value, (tuple, list)) and len(value) == 2:
        start, end = value[0], value[1]
    elif isinstance(value, (tuple, list)) and len(value) == 1:
        start = end = value[0]
    elif isinstance(value, date):
        start = end = value
    else:
        end = date.today()
        start = end - timedelta(days=default_days - 1)
    start_at = f"{start} 00:00:00"
    end_at = f"{end} 23:59:59"
    return start_at, end_at
