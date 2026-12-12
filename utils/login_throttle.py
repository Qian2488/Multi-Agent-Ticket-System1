"""登录失败限速：5 次失败 / 5 分钟窗口 / 锁定 15 分钟。

设计（对应安全报告 P2 / 修复方案 §5）
    1. 三端登录门（用户端 / 坐席台 / 后台）统一调用 ``check → fail → reset``；
    2. key 默认是 ``login:{account}``，能取到 ``st.context.ip_address`` 时追加 IP，
       避免同一出口 IP 下多个账号互相影响；
    3. 后端优先 Redis（``CS_LOGIN_THROTTLE_REDIS_URL``，回退
       ``CONFIRM_TOKEN_REDIS_URL``）；Redis 未配置/未安装/不可连通时退回
       进程内计数，并记录一次警告——单进程语义足以覆盖当前 Streamlit 部署；
    4. 锁定与失败计数都不区分账号是否存在，对外统一
       ``AuthError("RATE_LIMITED", "尝试过多，请稍后再试")``。
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from typing import Any, Callable

from utils.auth import AuthError
from utils.logger_handler import get_logger

logger = get_logger("service")

RATE_LIMITED_CODE = "RATE_LIMITED"
RATE_LIMITED_MESSAGE = "尝试过多，请稍后再试"

_REDIS_PREFIX = "cs:login:"
_DEFAULT_MAX_FAILURES = 5
_DEFAULT_WINDOW_S = 300
_DEFAULT_LOCK_S = 900


def client_ip() -> str:
    """尽力读取 Streamlit 提供的客户端 IP；bare 模式/旧版本返回空串。"""
    try:
        import streamlit as st

        value = getattr(st.context, "ip_address", "") or ""
        return str(value).strip()
    except Exception:  # noqa: BLE001 - 无 Streamlit 运行时/无该属性都按未知处理
        return ""


def login_key(account: str) -> str:
    """登录限速键：账号为主，取得到 IP 时追加，格式 ``login:{account}|{ip}``。"""
    name = str(account or "").strip().lower()
    ip = client_ip()
    return f"login:{name}|{ip}" if ip else f"login:{name}"


class LoginThrottle:
    """滑动失败窗口 + 固定锁定时长；Redis 优先，进程内字典兜底。"""

    def __init__(
        self,
        max_failures: int = _DEFAULT_MAX_FAILURES,
        window_s: int = _DEFAULT_WINDOW_S,
        lock_s: int = _DEFAULT_LOCK_S,
        redis_url: str | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.max_failures = max(1, int(max_failures))
        self.window_s = max(1, int(window_s))
        self.lock_s = max(1, int(lock_s))
        self._clock = clock or time.time
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}
        self._locked_until: dict[str, float] = {}
        # redis_url 显式传空串表示强制进程内后端（测试与离线脚本使用）
        self._redis_url_arg = redis_url
        self._redis: Any | None = None
        self._redis_checked = False

    # ------------------------------------------------------------ 后端
    def _redis_url(self) -> str:
        if self._redis_url_arg is not None:
            return str(self._redis_url_arg).strip()
        return str(
            os.environ.get("CS_LOGIN_THROTTLE_REDIS_URL")
            or os.environ.get("CONFIRM_TOKEN_REDIS_URL")
            or ""
        ).strip()

    def _client(self) -> Any | None:
        if self._redis_checked:
            return self._redis
        self._redis_checked = True
        url = self._redis_url()
        if not url:
            return None
        try:
            import redis  # 可选依赖；未安装时走进程内后端

            client = redis.Redis.from_url(
                url,
                decode_responses=True,
                socket_connect_timeout=1,
                socket_timeout=1,
            )
            client.ping()
        except Exception as exc:  # noqa: BLE001 - Redis 不可用不能阻断登录
            logger.warning(
                "[login-throttle] Redis 不可用，回退进程内限速: %s",
                type(exc).__name__,
            )
            return None
        self._redis = client
        logger.info("[login-throttle] 后端=redis")
        return self._redis

    def backend(self) -> str:
        """当前实际生效的后端，供日志与安全测试取证。"""
        return "redis" if self._client() is not None else "memory"

    # ------------------------------------------------------------ Redis 键
    @staticmethod
    def _fail_key(key: str) -> str:
        return f"{_REDIS_PREFIX}fail:{key}"

    @staticmethod
    def _lock_key(key: str) -> str:
        return f"{_REDIS_PREFIX}lock:{key}"

    # ------------------------------------------------------------ 对外接口
    def check(self, key: str) -> None:
        """锁定中直接抛 ``RATE_LIMITED``；否则顺带清理过期失败记录。"""
        key = str(key or "").strip()
        if not key:
            return
        now = float(self._clock())
        client = self._client()
        if client is not None:
            try:
                if client.exists(self._lock_key(key)):
                    raise AuthError(RATE_LIMITED_CODE, RATE_LIMITED_MESSAGE)
                return
            except AuthError:
                raise
            except Exception as exc:  # noqa: BLE001 - Redis 抖动时退回进程内
                logger.warning(
                    "[login-throttle] Redis 读取失败，按进程内计数: %s",
                    type(exc).__name__,
                )

        with self._lock:
            locked_until = float(self._locked_until.get(key) or 0)
            if locked_until > now:
                raise AuthError(RATE_LIMITED_CODE, RATE_LIMITED_MESSAGE)
            if locked_until:
                # 锁已到期：失败窗口一并清零，避免解锁后立刻再次锁定
                self._locked_until.pop(key, None)
                self._failures.pop(key, None)
                return
            self._prune(key, now)

    def fail(self, key: str) -> None:
        """记一次失败；达到阈值立即置锁并清空窗口计数。"""
        key = str(key or "").strip()
        if not key:
            return
        now = float(self._clock())
        client = self._client()
        if client is not None:
            try:
                self._redis_fail(client, key, now)
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "[login-throttle] Redis 写入失败，按进程内计数: %s",
                    type(exc).__name__,
                )

        with self._lock:
            self._prune(key, now)
            failures = self._failures.setdefault(key, [])
            failures.append(now)
            if len(failures) >= self.max_failures:
                self._locked_until[key] = now + self.lock_s
                self._failures.pop(key, None)

    def reset(self, key: str) -> None:
        """登录成功：清零该账号的失败计数与锁定（若存在）。"""
        key = str(key or "").strip()
        if not key:
            return
        client = self._client()
        if client is not None:
            try:
                client.delete(self._fail_key(key), self._lock_key(key))
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "[login-throttle] Redis 清理失败，按进程内计数: %s",
                    type(exc).__name__,
                )
        with self._lock:
            self._failures.pop(key, None)
            self._locked_until.pop(key, None)

    # ------------------------------------------------------------ 内部
    def _prune(self, key: str, now: float) -> None:
        cutoff = now - self.window_s
        failures = [
            item for item in self._failures.get(key, []) if float(item) > cutoff
        ]
        if failures:
            self._failures[key] = failures
        else:
            self._failures.pop(key, None)

    def _redis_fail(self, client: Any, key: str, now: float) -> None:
        fail_key = self._fail_key(key)
        lock_key = self._lock_key(key)
        pipe = client.pipeline()
        pipe.zadd(fail_key, {uuid.uuid4().hex: now})
        pipe.zremrangebyscore(fail_key, 0, now - self.window_s)
        pipe.zcard(fail_key)
        pipe.expire(fail_key, self.window_s + 1)
        _, _, count, _ = pipe.execute()
        if int(count or 0) >= self.max_failures:
            client.set(lock_key, "1", ex=self.lock_s)
            client.delete(fail_key)


_DEFAULT_THROTTLE: LoginThrottle | None = None


def get_login_throttle() -> LoginThrottle:
    """进程内单例：三端页面各自 import，但同一进程共享同一份计数。"""
    global _DEFAULT_THROTTLE
    if _DEFAULT_THROTTLE is None:
        _DEFAULT_THROTTLE = LoginThrottle()
    return _DEFAULT_THROTTLE
