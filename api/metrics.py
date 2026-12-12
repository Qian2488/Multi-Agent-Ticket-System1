"""进程内指标注册表：请求数、耗时分位、意图分布、转人工与失败率。

为什么不用 prometheus_client
    本期只求「单进程内可观测」，引入 prometheus 会带来采集端口与依赖升级；
    接口层预留了扩展点（/api/metrics?format=prometheus），后续替换时
    只要把 snapshot() 换成 expose() 即可。

多 worker 的口径
    每个 worker 各自统计，聚合应在网关层做。会话与确认令牌本身在 MySQL，
    功能不受 worker 数影响，只有这里的数字按 worker 分裂。
"""

from __future__ import annotations

import threading
import time
from collections import Counter, deque
from typing import Any


def _percentile(sorted_values: list[float], ratio: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return round(sorted_values[0], 1)
    position = (len(sorted_values) - 1) * ratio
    lower = int(position)
    upper = min(lower + 1, len(sorted_values) - 1)
    weight = position - lower
    value = sorted_values[lower] * (1 - weight) + sorted_values[upper] * weight
    return round(value, 1)


class _EndpointStat:
    __slots__ = ("count", "errors", "total_ms", "samples")

    def __init__(self, window: int) -> None:
        self.count = 0
        self.errors = 0
        self.total_ms = 0.0
        self.samples: deque[float] = deque(maxlen=window)


class MetricsRegistry:
    """线程安全：中间件、路由与编排异常会在不同线程/任务里写入。"""

    def __init__(self, window: int = 1000) -> None:
        self._window = max(50, int(window or 1000))
        self._started_at = time.time()
        self._lock = threading.Lock()
        self._endpoints: dict[str, _EndpointStat] = {}
        self._intents: Counter[str] = Counter()
        self._codes: Counter[str] = Counter()
        self._conversation = {"total": 0, "handoff": 0, "pending_confirm": 0, "failures": 0}

    # ------------------------------------------------------------ 写入
    def record_request(self, path: str, status_code: int, elapsed_ms: float) -> None:
        key = str(path or "-")
        cost = max(0.0, float(elapsed_ms))
        with self._lock:
            stat = self._endpoints.get(key)
            if stat is None:
                stat = _EndpointStat(self._window)
                self._endpoints[key] = stat
            stat.count += 1
            stat.total_ms += cost
            stat.samples.append(cost)
            if int(status_code or 0) >= 400:
                stat.errors += 1

    def record_code(self, code: str) -> None:
        key = str(code or "").strip()
        if not key:
            return
        with self._lock:
            self._codes[key] += 1
            if key != "OK":
                self._conversation["failures"] += 1

    def record_error(self, code: str) -> None:
        """编排层异常单独记一笔：它不一定走到 HTTP 层（例如会话内兜底）。"""
        self.record_code(code)

    def record_conversation(
        self,
        intent: str,
        handoff: bool = False,
        pending_confirm: bool = False,
        elapsed_ms: float = 0.0,
    ) -> None:
        with self._lock:
            self._conversation["total"] += 1
            if handoff:
                self._conversation["handoff"] += 1
            if pending_confirm:
                self._conversation["pending_confirm"] += 1
            key = str(intent or "").strip()
            if key:
                self._intents[key] += 1
        self.record_code("OK")
        _ = elapsed_ms  # 耗时已在 record_request 里按端点采样，这里不重复统计

    # ------------------------------------------------------------ 读取
    @property
    def uptime_s(self) -> float:
        return round(time.time() - self._started_at, 1)

    def snapshot(self, dependencies: dict[str, str] | None = None) -> dict[str, Any]:
        with self._lock:
            endpoints = {
                path: {
                    "count": stat.count,
                    "errors": stat.errors,
                    "avg_ms": round(stat.total_ms / stat.count, 1) if stat.count else 0.0,
                    "p50_ms": _percentile(sorted(stat.samples), 0.50),
                    "p95_ms": _percentile(sorted(stat.samples), 0.95),
                    "p99_ms": _percentile(sorted(stat.samples), 0.99),
                }
                for path, stat in sorted(self._endpoints.items())
            }
            conversation = dict(self._conversation)
            intents = dict(self._intents.most_common())
            codes = dict(self._codes.most_common())

        total = conversation.get("total") or 0
        failures = conversation.get("failures") or 0
        conversation["failure_rate"] = round(failures / total, 4) if total else 0.0
        return {
            "uptime_s": self.uptime_s,
            "endpoints": endpoints,
            "conversation": conversation,
            "intents": intents,
            "codes": codes,
            "dependencies": dict(dependencies or {}),
        }