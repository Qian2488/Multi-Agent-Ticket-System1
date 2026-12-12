"""模型 Token 用量采集：生产与评测共用同一口径。

为什么采集点在模型返回处
    `usage_metadata` 只挂在 AIMessage 上，`agent._invoke` 把它转成字符串后
    就丢了；query_agent 的 create_agent 更是完全绕过 `_invoke`。因此只在两个
    「模型返回」的最小边界各记一行：
        agent._invoke          模板类调用（路由、槽位、答复、转人工话术）
        TraceMiddleware         create_agent 子图内的 ReAct 调用
    两处都不改变返回值，只旁路记录。

为什么用时间窗归属，而不是「开始时清空、结束时取走」
    `chain_adapter` 单题跑在独立线程里，超时后线程仍在跑；若结束时立刻取走，
    迟到的记录会落到下一题。记录统一带 perf_counter 时间戳，整批跑完后再按
    每题的 [start, end] 窗口切片，迟到记录也能按时间归位，不串题。

开关与开销
    默认关闭（环境变量 CS_TOKEN_METER 未设置）。关闭时 `record()` 只做一次
    字符串比较即返回，生产路径不产生任何写入。评测进程启动时置 1 并 reset()。

线程模型
    写入用锁保护 deque；perf_counter 在同一进程内跨线程可比，因此窗口切片
    不依赖线程归属。
"""

from __future__ import annotations

import os
import threading
import time
from collections import deque
from typing import Any

# 一次全量评测约 1008 题 × 个位数模型调用；2 万条足够，且能限制内存
MAX_RECORDS = 20000
ENV_FLAG = "CS_TOKEN_METER"

_lock = threading.Lock()
_records: deque[dict[str, Any]] = deque(maxlen=MAX_RECORDS)
_missing = 0


def enabled() -> bool:
    """是否处于采集窗口；未显式打开时一律视为关闭。"""
    return str(os.environ.get(ENV_FLAG) or "").strip().lower() in ("1", "true", "yes", "on")


def reset() -> None:
    """开始新一轮采集前清空；只应在无并发调用的批处理边界调用。"""
    global _missing
    with _lock:
        _records.clear()
        _missing = 0


def _int(value: Any) -> int:
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return 0


def record(model: Any, usage: Any, *, started: float | None = None,
           elapsed: float = 0.0) -> None:
    """记录一次模型调用的 usage；未开启时零副作用。

    usage 缺失也记一条（missing=True），否则「没采到」会被误读成「零消耗」。
    """
    if not enabled():
        return
    global _missing
    data = usage if isinstance(usage, dict) else {}
    input_tokens = _int(data.get("input_tokens"))
    output_tokens = _int(data.get("output_tokens"))
    total = _int(data.get("total_tokens")) or (input_tokens + output_tokens)
    stamp = float(started if started is not None else time.perf_counter())
    item = {
        "model": str(model or "unknown").strip() or "unknown",
        "input": input_tokens,
        "output": output_tokens,
        "total": total,
        "missing": not bool(data),
        "started": stamp,
        "elapsed": round(max(float(elapsed or 0.0), 0.0), 3),
    }
    with _lock:
        if item["missing"]:
            _missing += 1
        _records.append(item)


def snapshot() -> list[dict[str, Any]]:
    """全部记录的浅拷贝（诊断用）；评测归属请用 records_between。"""
    with _lock:
        return [dict(item) for item in _records]


def missing_count() -> int:
    with _lock:
        return _missing


def records_between(start: float, end: float) -> list[dict[str, Any]]:
    """取 [start, end] 内起始的模型调用记录；时间戳来自 record 的 started。"""
    if end < start:
        start, end = end, start
    with _lock:
        return [dict(item) for item in _records if start <= item["started"] <= end]


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    """把一次任务（或一轮会话）的记录压成报告字段。

    返回 calls / input / output / total / missing / models / by_model；
    缺失记录只计入 missing，不把 0 混进均值。
    """
    calls = len(records)
    missing = sum(1 for item in records if item.get("missing"))
    input_total = sum(_int(item.get("input")) for item in records if not item.get("missing"))
    output_total = sum(_int(item.get("output")) for item in records if not item.get("missing"))
    total = sum(_int(item.get("total")) for item in records if not item.get("missing"))
    models: list[str] = []
    by_model: dict[str, dict[str, int]] = {}
    for item in records:
        if item.get("missing"):
            continue
        model = str(item.get("model") or "unknown")
        if model not in models:
            models.append(model)
        bucket = by_model.setdefault(model, {"calls": 0, "input": 0, "output": 0, "total": 0})
        bucket["calls"] += 1
        bucket["input"] += _int(item.get("input"))
        bucket["output"] += _int(item.get("output"))
        bucket["total"] += _int(item.get("total"))
    return {
        "calls": calls,
        "input": input_total,
        "output": output_total,
        "total": total,
        "missing": missing,
        "models": models,
        "by_model": by_model,
    }