"""用户端页面 → FastAPI 对话服务的 HTTP 客户端。

为什么前端不再直连编排层
    鉴权、会话、限流、落库、指标都收敛到 API 一处，页面只负责渲染；
    两个进程可以独立重启——API 挂了页面显示 BOOT-xxxx 错误码，
    不会把整个 Streamlit 进程一起拖死。

错误口径
    服务端的 5xx 只返回固定话术 + trace_id，这里原样包成 ApiClientError，
    页面把 code / trace_id 显示在调试面板里，不展示堆栈。
"""

from __future__ import annotations

import os
from typing import Any

import httpx

DEFAULT_BASE_URL = "http://127.0.0.1:8000"
DEFAULT_TIMEOUT_S = 200.0        # 略大于 orchestration.timeout_s（180s），避免前端先断
TRACE_HEADER = "X-Trace-Id"
API_UNAVAILABLE = "API_UNAVAILABLE"

MAX_HISTORY_TURNS = 40
MAX_HISTORY_CHARS = 4000


class ApiClientError(Exception):
    """接口异常：code 供页面与测试断言，message 是服务端给的固定话术。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 0,
        trace_id: str = "",
        detail: Any = None,
    ) -> None:
        super().__init__(f"{code}: {message}")
        self.code = str(code or API_UNAVAILABLE)
        self.message = str(message or "")
        self.status_code = int(status_code or 0)
        self.trace_id = str(trace_id or "")
        self.detail = detail


def _history_payload(history: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    """只保留 role / content，并按服务端校验口径裁剪（超长会 422）。"""
    turns: list[dict[str, str]] = []
    for item in list(history or [])[-MAX_HISTORY_TURNS:]:
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        turns.append({
            "role": "user" if str(item.get("role")) == "user" else "assistant",
            "content": content[:MAX_HISTORY_CHARS],
        })
    return turns


class ConversationApiClient:
    def __init__(self, base_url: str = "", timeout_s: float | None = None) -> None:
        self.base_url = str(
            base_url or os.environ.get("CS_API_BASE_URL") or DEFAULT_BASE_URL
        ).rstrip("/")
        timeout = float(timeout_s or os.environ.get("CS_API_TIMEOUT_S") or DEFAULT_TIMEOUT_S)
        self._client = httpx.Client(base_url=self.base_url, timeout=timeout)

    # ------------------------------------------------------------ 底层
    def _request(
        self,
        method: str,
        path: str,
        *,
        token: str = "",
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            response = self._client.request(method, path, json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise ApiClientError(
                API_UNAVAILABLE, f"无法连接对话服务（{type(exc).__name__}）") from exc

        trace_id = response.headers.get(TRACE_HEADER, "")
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        code = str(payload.get("code") or "")
        if response.status_code >= 400 or (code and code != "OK"):
            raise ApiClientError(
                code or f"HTTP_{response.status_code}",
                str(payload.get("message") or "对话服务返回异常"),
                status_code=response.status_code,
                trace_id=str(payload.get("trace_id") or trace_id),
                detail=payload.get("detail"),
            )
        return payload if isinstance(payload, dict) else {}

    def close(self) -> None:
        self._client.close()

    # ------------------------------------------------------------ 业务
    def health_live(self) -> dict[str, Any]:
        return self._request("GET", "/api/health/live")

    def converse(
        self,
        token: str,
        *,
        question: str,
        session_id: str,
        history: list[dict[str, Any]] | None = None,
        confirm_token: str = "",
        client_msg_id: str = "",
        memory: str | None = None,
        persist: bool = True,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "question": question,
            "session_id": session_id,
            "persist": bool(persist),
        }
        turns = _history_payload(history)
        if turns:                      # 空历史交给服务端从数据库回捞
            body["history"] = turns
        if confirm_token:
            body["confirm_token"] = confirm_token
        if client_msg_id:
            body["client_msg_id"] = client_msg_id
        if memory:
            body["memory"] = memory
        return self._request("POST", "/api/conversation", token=token, body=body)

    def confirm(
        self,
        token: str,
        *,
        session_id: str,
        confirm_token: str,
        question: str = "确认",
        client_msg_id: str = "",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "session_id": session_id,
            "confirm_token": confirm_token,
            "question": question,
        }
        if client_msg_id:
            body["client_msg_id"] = client_msg_id
        return self._request("POST", "/api/conversation/confirm", token=token, body=body)

    def create_session(
        self,
        token: str,
        *,
        ttl_hours: int | None = None,
        greeting: bool = True,
        session_id: str = "",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"greeting": bool(greeting)}
        if ttl_hours:
            body["ttl_hours"] = int(ttl_hours)
        if session_id:
            body["session_id"] = session_id
        return self._request("POST", "/api/session", token=token, body=body)

    def get_session(self, token: str, session_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/session/{session_id}", token=token)

    def close_session(self, token: str, session_id: str) -> dict[str, Any]:
        return self._request("DELETE", f"/api/session/{session_id}", token=token)