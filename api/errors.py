"""统一错误码与异常处理器。

响应结构固定 {code, message, detail, trace_id}，trace_id 同时写进 X-Trace-Id 头。

不泄露内部细节的三条硬规则
1. 5xx 的 message 是固定话术，detail 只允许白名单字段（依赖名 / 异常类名），
   绝不把 str(exc) 回给调用方。
2. 写日志前统一过 utils.redact.scrub_text()，SQL、口令、手机号、邮箱都会被脱敏。
3. 422 的 detail 只保留 {loc, msg, type}，不回显 input——用户输入里可能带敏感信息。
"""

from __future__ import annotations

from enum import Enum
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from api.trace import TRACE_HEADER, get_trace_id
from utils.logger_handler import get_logger
from utils.redact import scrub_text

logger = get_logger("api")


class ErrorCode(str, Enum):
    OK = "OK"
    PARAM_INVALID = "PARAM_INVALID"
    UNAUTHENTICATED = "UNAUTHENTICATED"
    FORBIDDEN = "FORBIDDEN"
    NOT_FOUND = "NOT_FOUND"
    METHOD_NOT_ALLOWED = "METHOD_NOT_ALLOWED"
    SESSION_NOT_FOUND = "SESSION_NOT_FOUND"
    SESSION_CLOSED = "SESSION_CLOSED"
    SESSION_EXPIRED = "SESSION_EXPIRED"
    RATE_LIMITED = "RATE_LIMITED"
    DEPENDENCY_UNAVAILABLE = "DEPENDENCY_UNAVAILABLE"
    ORCHESTRATION_TIMEOUT = "ORCHESTRATION_TIMEOUT"
    ORCHESTRATION_ERROR = "ORCHESTRATION_ERROR"
    INTERNAL_ERROR = "INTERNAL_ERROR"


HTTP_STATUS: dict[ErrorCode, int] = {
    ErrorCode.OK: 200,
    ErrorCode.PARAM_INVALID: 422,
    ErrorCode.UNAUTHENTICATED: 401,
    ErrorCode.FORBIDDEN: 403,
    ErrorCode.NOT_FOUND: 404,
    ErrorCode.METHOD_NOT_ALLOWED: 405,
    ErrorCode.SESSION_NOT_FOUND: 404,
    ErrorCode.SESSION_CLOSED: 409,
    ErrorCode.SESSION_EXPIRED: 410,
    ErrorCode.RATE_LIMITED: 429,
    ErrorCode.DEPENDENCY_UNAVAILABLE: 503,
    ErrorCode.ORCHESTRATION_TIMEOUT: 504,
    ErrorCode.ORCHESTRATION_ERROR: 500,
    ErrorCode.INTERNAL_ERROR: 500,
}

# 框架层自己抛的 HTTPException（404 路由不存在 / 405 方法不对）映射成业务码
_HTTP_TO_CODE: dict[int, ErrorCode] = {
    400: ErrorCode.PARAM_INVALID,
    401: ErrorCode.UNAUTHENTICATED,
    403: ErrorCode.FORBIDDEN,
    404: ErrorCode.NOT_FOUND,
    405: ErrorCode.METHOD_NOT_ALLOWED,
    409: ErrorCode.SESSION_CLOSED,
    410: ErrorCode.SESSION_EXPIRED,
    422: ErrorCode.PARAM_INVALID,
    429: ErrorCode.RATE_LIMITED,
    503: ErrorCode.DEPENDENCY_UNAVAILABLE,
}


def error_body(code: ErrorCode | str, message: str, detail: Any = None) -> dict[str, Any]:
    return {
        "code": code.value if isinstance(code, ErrorCode) else str(code),
        "message": message,
        "detail": detail,
        "trace_id": get_trace_id(),
    }


class ApiError(Exception):
    """业务异常：code 决定 HTTP 状态，message 是给用户看的话术。"""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        detail: Any = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail
        self.headers = dict(headers or {})

    @property
    def status_code(self) -> int:
        return HTTP_STATUS.get(self.code, 500)

    def payload(self) -> dict[str, Any]:
        return error_body(self.code, self.message, self.detail)


def _record_code(request: Request, code: str) -> None:
    """把业务码记进指标；测试里 app.state 可能没有 metrics，因此容错。"""
    registry = getattr(request.app.state, "metrics", None)
    recorder = getattr(registry, "record_code", None)
    if callable(recorder):
        try:
            recorder(code)
        except Exception:  # noqa: BLE001 - 指标失败不能影响主流程
            pass


def install_handlers(app: FastAPI) -> None:
    """注册四个处理器：业务异常 / 参数校验 / 框架 HTTP 异常 / 未捕获异常。"""

    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError) -> JSONResponse:
        _record_code(request, exc.code.value)
        headers = {TRACE_HEADER: get_trace_id(), **(exc.headers or {})}
        if exc.status_code >= 500:
            logger.error("[api] 业务异常 trace=%s code=%s detail=%s",
                         get_trace_id(), exc.code.value, scrub_text(exc.detail))
        return JSONResponse(exc.payload(), status_code=exc.status_code, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def _invalid(request: Request, exc: RequestValidationError) -> JSONResponse:
        _record_code(request, ErrorCode.PARAM_INVALID.value)
        detail = [
            {"loc": list(item.get("loc") or ()), "msg": str(item.get("msg") or ""),
             "type": str(item.get("type") or "")}
            for item in exc.errors()
        ]
        return JSONResponse(
            error_body(ErrorCode.PARAM_INVALID, "请求参数不合法", detail),
            status_code=422,
            headers={TRACE_HEADER: get_trace_id()},
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = _HTTP_TO_CODE.get(int(exc.status_code), ErrorCode.INTERNAL_ERROR)
        _record_code(request, code.value)
        message = {
            ErrorCode.NOT_FOUND: "接口不存在",
            ErrorCode.METHOD_NOT_ALLOWED: "请求方法不被允许",
        }.get(code) or ("服务内部错误，请稍后重试" if exc.status_code >= 500 else str(exc.detail))
        return JSONResponse(
            error_body(code, message),
            status_code=int(exc.status_code),
            headers={TRACE_HEADER: get_trace_id()},
        )

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        # 完整堆栈只进日志；调用方只拿到 trace_id，方便对日志排查
        _record_code(request, ErrorCode.INTERNAL_ERROR.value)
        logger.exception("[api] 未捕获异常 trace=%s type=%s detail=%s",
                         get_trace_id(), type(exc).__name__, scrub_text(exc))
        return JSONResponse(
            error_body(ErrorCode.INTERNAL_ERROR, "服务内部错误，请稍后重试",
                       {"trace_id": get_trace_id()}),
            status_code=500,
            headers={TRACE_HEADER: get_trace_id()},
        )