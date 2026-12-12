"""把内部异常收敛成「固定话术 + 可检索错误码」，原文只进服务端日志。

安全口径（对应安全报告 P2 / 修复方案 §6）
    - 页面不得出现 ``[SQL: ...]``、主机名、表名、查询参数等内部细节；
    - 对外只给一个稳定错误码，便于值班按 code 在日志中检索；
    - 日志中的异常文本统一经 ``scrub_text`` 脱敏后落盘。
"""

from __future__ import annotations

import hashlib

from utils.logger_handler import get_logger
from utils.redact import scrub_text

logger = get_logger("service")


def error_code(exc: BaseException, prefix: str = "ERR") -> str:
    """由异常文本生成稳定短码；同一原因得到同一码，且不含原文。"""
    digest = hashlib.sha256(str(exc).encode("utf-8")).hexdigest()[:8].upper()
    return f"{prefix}-{digest}"


def public_error(exc: BaseException, prefix: str = "ERR") -> str:
    """记录脱敏后的异常并返回对外错误码；调用方页面只展示这个码。"""
    code = error_code(exc, prefix)
    logger.error(
        "[ui] code=%s type=%s detail=%s",
        code,
        type(exc).__name__,
        scrub_text(exc),
    )
    return code


def public_detail(exc: BaseException) -> str:
    """管理员 + debug 开关下才允许展示的脱敏异常文本。"""
    return scrub_text(exc)
