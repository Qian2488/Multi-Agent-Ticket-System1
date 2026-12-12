"""限流：单 worker 用进程内滑动窗口；多 worker 用 Redis 固定窗口。

为什么保留两个实现
    单 worker 部署下进程内计数就是准确的，也不需要额外依赖；
    多 worker 时每个进程各限一份，真实上限会被放大到 rpm × workers，
    因此 CS_API_WORKERS>1 必须切到 Redis 共享计数，否则直接拒绝启动。

Redis 选择
    固定窗口 INCR + EXPIRE：一次 pipeline 两个命令，key 带窗口编号自动过期；
    不需要 Lua，跨 worker 口径一致。Redis 不可用时按 fail-closed 返回 503，
    不会静默回落到进程内计数。
"""

from __future__ import annotations

import math
import os
import threading
import time
from collections import deque
from typing import Any

from api.errors import ApiError, ErrorCode
from utils.logger_handler import get_logger

logger = get_logger("api")

WINDOW_SECONDS = 60.0
_MAX_KEYS = 10000          # 键上限，超过就按最旧时间清一次，避免内存无界增长
_REDIS_KEY_PREFIX = "cs:ratelimit"

# 多 worker 共享限流地址：优先 API 专用变量，兼容确认令牌的 Redis 配置。
REDIS_URL_ENV_KEYS = (
    "CS_API_RATE_LIMIT_REDIS_URL",
    "CS_LOGIN_THROTTLE_REDIS_URL",
    "CONFIRM_TOKEN_REDIS_URL",
)


class RateLimiter:
    def __init__(self, rpm: int = 60) -> None:
        self.rpm = max(1, int(rpm or 60))
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}

    def check(self, key: str) -> None:
        """超限抛 ApiError(RATE_LIMITED)，由全局处理器转成 429。"""
        bucket_key = str(key or "-")[:64]
        now = time.monotonic()
        floor = now - WINDOW_SECONDS
        with self._lock:
            if len(self._hits) > _MAX_KEYS:
                self._hits = {k: v for k, v in self._hits.items() if v and v[-1] > floor}
            bucket = self._hits.get(bucket_key)
            if bucket is None:
                bucket = deque()
                self._hits[bucket_key] = bucket
            while bucket and bucket[0] <= floor:
                bucket.popleft()
            if len(bucket) >= self.rpm:
                retry_after = max(1, int(math.ceil(bucket[0] + WINDOW_SECONDS - now)))
                raise ApiError(
                    ErrorCode.RATE_LIMITED,
                    "请求过于频繁，请稍后重试",
                    detail={"limit": self.rpm, "window_s": int(WINDOW_SECONDS)},
                    headers={"Retry-After": str(retry_after)},
                )
            bucket.append(now)

    def reset(self, key: str | None = None) -> None:
        """测试与运维用：清空某个（或全部）计数。"""
        with self._lock:
            if key is None:
                self._hits.clear()
            else:
                self._hits.pop(str(key or "-")[:64], None)


class RedisRateLimiter:
    """多 worker 共享限流：固定窗口计数，所有 worker 读同一个 key。"""

    def __init__(
        self,
        rpm: int = 60,
        redis_url: str = "",
        *,
        window_s: float = WINDOW_SECONDS,
        client: Any | None = None,
    ) -> None:
        self.rpm = max(1, int(rpm or 60))
        self.window_s = max(1.0, float(window_s))
        self._client = client if client is not None else self._connect(redis_url)

    @staticmethod
    def _connect(redis_url: str) -> Any:
        url = str(redis_url or "").strip()
        if not url:
            raise RuntimeError(
                "CS_API_WORKERS>1 需要共享限流，但未配置 Redis；"
                "请设置 CS_API_RATE_LIMIT_REDIS_URL 或保持 CS_API_WORKERS=1"
            )
        try:
            import redis  # 可选依赖：docker/requirements.runtime.txt 已包含
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                "CS_API_WORKERS>1 需要 redis 客户端：请安装 redis>=5.0，"
                "或保持 CS_API_WORKERS=1"
            ) from exc
        client = redis.Redis.from_url(
            url, decode_responses=True, socket_connect_timeout=1, socket_timeout=1)
        client.ping()
        logger.info("[api] 限流后端=redis（多 worker 共享计数）")
        return client

    def _bucket_key(self, key: str, window_id: int) -> str:
        bucket = str(key or "-")[:64]
        return f"{_REDIS_KEY_PREFIX}:{bucket}:{int(window_id)}"

    def check(self, key: str) -> None:
        now = time.time()
        window_id = int(now // self.window_s)
        redis_key = self._bucket_key(key, window_id)
        try:
            pipe = self._client.pipeline()
            pipe.incr(redis_key)
            pipe.expire(redis_key, int(self.window_s) + 1)
            count, _ = pipe.execute()
        except Exception as exc:  # noqa: BLE001 - 限流后端故障 fail-closed
            logger.error("[api] Redis 限流不可用 type=%s detail=%s",
                         type(exc).__name__, str(exc)[:200])
            raise ApiError(
                ErrorCode.DEPENDENCY_UNAVAILABLE,
                "限流服务暂不可用，请稍后重试",
                detail={"dependency": "redis"},
            ) from exc
        if int(count) > self.rpm:
            retry_after = max(
                1, int(math.ceil((window_id + 1) * self.window_s - now)))
            raise ApiError(
                ErrorCode.RATE_LIMITED,
                "请求过于频繁，请稍后重试",
                detail={"limit": self.rpm, "window_s": int(self.window_s)},
                headers={"Retry-After": str(retry_after)},
            )

    def reset(self, key: str | None = None) -> None:
        """测试与运维用：删除指定 key 的所有窗口计数。"""
        bucket = str(key or "")[:64]
        pattern = f"{_REDIS_KEY_PREFIX}:{bucket}*" if bucket else f"{_REDIS_KEY_PREFIX}:*"
        try:
            for redis_key in self._client.scan_iter(match=pattern, count=100):
                self._client.delete(redis_key)
        except Exception:  # noqa: BLE001 - 清理失败不影响请求路径
            return


def redis_rate_limit_url() -> str:
    """读取共享限流 Redis 地址；未配置返回空串。"""
    for name in REDIS_URL_ENV_KEYS:
        value = str(os.getenv(name) or "").strip()
        if value:
            return value
    return ""


def build_rate_limiter(
    rpm: int = 60,
    workers: int = 1,
    redis_url: str | None = None,
) -> RateLimiter | RedisRateLimiter:
    """按 worker 数选择限流后端；多 worker 缺少共享后端时 fail-closed。

    - workers<=1：默认进程内；若显式配置了 Redis，则顺手用 Redis（便于联调）。
    - workers>1：必须 Redis，连接失败直接抛 RuntimeError 拒绝启动。
    """
    worker_count = max(1, int(workers or 1))
    url = str(redis_url if redis_url is not None else redis_rate_limit_url()).strip()

    if worker_count <= 1:
        if not url:
            return RateLimiter(rpm=rpm)
        try:
            return RedisRateLimiter(rpm=rpm, redis_url=url)
        except Exception as exc:  # noqa: BLE001 - 单 worker 可安全回退进程内
            logger.warning("[api] Redis 限流不可用，单 worker 回退进程内：%s", exc)
            return RateLimiter(rpm=rpm)

    if not url:
        message = (
            f"CS_API_WORKERS={worker_count}>1 但未配置共享限流 Redis："
            "每个 worker 会各限一份，真实上限被放大。"
            "请设置 CS_API_RATE_LIMIT_REDIS_URL（或 CONFIRM_TOKEN_REDIS_URL），"
            "或保持 CS_API_WORKERS=1。"
        )
        logger.error("[api] %s", message)
        raise RuntimeError(message)

    try:
        return RedisRateLimiter(rpm=rpm, redis_url=url)
    except Exception as exc:  # noqa: BLE001 - 多 worker 下 Redis 必须可用
        message = (
            f"CS_API_WORKERS={worker_count}>1 需要可用的共享限流 Redis，"
            f"但初始化失败：{type(exc).__name__}: {str(exc)[:200]}"
        )
        logger.error("[api] %s", message)
        raise RuntimeError(message) from exc
