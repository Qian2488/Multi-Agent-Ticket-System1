"""日志脱敏：SQL 文本、查询参数、连接串、口令与 PII 在落盘前统一替换。

安全测试 D1 的判定口径：运行日志不得出现完整 SQL、查询参数与敏感明文。
这里只提供纯函数，调用方负责在写日志之前过一遍；返回的文本可直接落盘。
"""

from __future__ import annotations

import re

# SQLAlchemy 异常会把语句与参数拼进消息：[SQL: SELECT ...] [parameters: ('root', '<password>')]
_SQL_BLOCK = re.compile(r"\[SQL:[\s\S]*?\]", re.I)
_PARAMS_BLOCK = re.compile(r"\[parameters:[\s\S]*?\]", re.I)
# 连接串里的账号口令：mysql+pymysql://root:<password>@host/db
_URL_CREDENTIALS = re.compile(r"([a-z][a-z0-9+.-]*://)[^\s/@]+@", re.I)
# password=<value> / api_key: sk-xxx / token=xxx
_SECRET_PAIR = re.compile(
    r"(password|passwd|pwd|api[_-]?key|secret|token)\s*[=:]\s*['\"]?[^\s,'\"\)]+", re.I)
_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[A-Za-z]{2,}")


def mask_account(value: object) -> str:
    """账号展示口径：只保留首尾，供所有管理页面统一复用。"""
    text = str(value or "").strip()
    if not text:
        return ""
    if len(text) <= 2:
        return "*" * len(text)
    if len(text) <= 5:
        return text[0] + "*" * (len(text) - 1)
    return f"{text[:2]}***{text[-2:]}"


def scrub_text(value: object, limit: int = 500) -> str:
    """把一段错误文本脱敏到可安全落盘的长度。

    - 整段 SQL / 参数块替换为 ***
    - 连接串中的账号口令、password=... / token=... 形式的口令替换为 ***
    - 手机号与邮箱打码
    """
    text = str(value if value is not None else "")
    text = _SQL_BLOCK.sub("[SQL: ***]", text)
    text = _PARAMS_BLOCK.sub("[parameters: ***]", text)
    text = _URL_CREDENTIALS.sub(r"\1***@", text)
    text = _SECRET_PAIR.sub(r"\1=***", text)
    text = _PHONE.sub("1**********", text)
    text = _EMAIL.sub("***@***", text)
    return text if len(text) <= limit else text[:limit] + "..."
