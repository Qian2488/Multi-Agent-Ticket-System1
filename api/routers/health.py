"""健康检查：存活 / 就绪 / 汇总。

依赖分级（避免「全都 critical」导致永远不就绪）
    关键（失败 → 503）：orchestrator（图编译成功）、mysql（connector.ping()）
    非关键（失败只置 degraded，仍 200）：chroma / dashscope / decision_model
    decision_model 挂了只是路由下沉到 LLM，不影响可用性。

缓存
    默认读 health.cache_seconds 的快照，?deep=true 强制重探。探针会真的连库 /
    连 Chroma / 打一次 HTTP，不适合被监控高频直连。
"""

from __future__ import annotations

import os
import sys
import threading
import time
from functools import lru_cache
from typing import Any, Callable

import httpx
from fastapi import APIRouter, Depends, Query, Request

from api.deps import get_metrics, get_settings
from api.errors import ApiError, ErrorCode
from api.metrics import MetricsRegistry
from api.schemas import ErrorResponse
from api.settings import ApiSettings
from api.trace import get_trace_id
from utils import build_info
from utils.logger_handler import get_logger
from utils.redact import scrub_text

logger = get_logger("api")

router = APIRouter(prefix="/api/health", tags=["health"])

CRITICAL_DEPENDENCIES = ("orchestrator", "mysql")
NON_CRITICAL_DEPENDENCIES = ("chroma", "dashscope", "decision_model")
# skipped = 该依赖本轮不参与（例如 routing.mode != layered），不能被当成故障，
# 否则一个未启用的可选组件会把整体状态永久拉成 degraded。
_HEALTHY_STATUSES = ("ok", "skipped")

Probe = Callable[[Request, ApiSettings], tuple[str, str]]


# ---------------------------------------------------------------- 探针
def _probe_orchestrator(request: Request, _: ApiSettings) -> tuple[str, str]:
    if getattr(request.app.state, "orchestrator", None) is None:
        error = str(getattr(request.app.state, "startup_error", "") or "").strip()
        return "down", error or "编排层未初始化"
    return "ok", ""


def _probe_mysql(_: Request, __: ApiSettings) -> tuple[str, str]:
    from mysql.mysql_connector import connector

    ok = connector.ping()
    return ("ok" if ok else "down"), ""


def _probe_chroma(request: Request, _: ApiSettings) -> tuple[str, str]:
    store = getattr(request.app.state, "vector_store", None)
    if store is None:
        # 只在第一次探针时构造（会打开 Chroma 目录），之后复用同一个实例
        from RAG.vector_store import VectorStoreService

        store = VectorStoreService()
        request.app.state.vector_store = store
    count = store.vector_store._collection.count()   # noqa: SLF001 - 只读计数，无更轻的公开接口
    return "ok", f"documents={count}"


def _probe_dashscope(_: Request, settings: ApiSettings) -> tuple[str, str]:
    if not os.environ.get("DASHSCOPE_API_KEY", "").strip():
        return "down", "DASHSCOPE_API_KEY 未配置"
    chat_model = str(settings.model.get("chat_model") or settings.rag.get("chat_model") or "")
    if not chat_model:
        return "down", "model.yml 缺少 chat_model"
    return "ok", chat_model


def _probe_decision_model(_: Request, settings: ApiSettings) -> tuple[str, str]:
    conf = settings.routing.get("decision_model") or {}
    base_url = str(conf.get("base_url") or "").strip()
    if not base_url:
        return "down", "routing.yml 缺少 decision_model.base_url"
    if str((settings.routing.get("routing") or {}).get("mode") or "") != "layered":
        return "skipped", "routing.mode != layered"
    path = str(conf.get("health_endpoint") or "/health")
    timeout = min(float(conf.get("health_timeout_ms") or 1000) / 1000.0, 1.0)
    try:
        response = httpx.get(base_url.rstrip("/") + path, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - 非关键依赖，异常即降级
        return "degraded", f"{type(exc).__name__}"
    return ("ok" if response.status_code < 500 else "degraded"), f"http={response.status_code}"


_PROBES: dict[str, Probe] = {
    "orchestrator": _probe_orchestrator,
    "mysql": _probe_mysql,
    "chroma": _probe_chroma,
    "dashscope": _probe_dashscope,
    "decision_model": _probe_decision_model,
}


# ---------------------------------------------------------------- 汇总
@lru_cache(maxsize=1)
def _versions() -> dict[str, str]:
    from importlib.metadata import PackageNotFoundError, version

    def _ver(name: str) -> str:
        try:
            return version(name)
        except PackageNotFoundError:
            return ""

    return {
        "python": sys.version.split()[0],
        "fastapi": _ver("fastapi"),
        "pydantic": _ver("pydantic"),
        "uvicorn": _ver("uvicorn"),
    }


def _collect(request: Request, settings: ApiSettings) -> dict[str, Any]:
    dependencies: dict[str, dict[str, str]] = {}
    for name, probe in _PROBES.items():
        try:
            status, detail = probe(request, settings)
        except Exception as exc:  # noqa: BLE001 - 探针自身异常也只算该依赖不可用
            status, detail = "down", f"{type(exc).__name__}"
            logger.warning("[api] 健康探针异常 trace=%s dependency=%s detail=%s",
                           get_trace_id(), name, scrub_text(exc))
        dependencies[name] = {"status": status, "detail": detail}

    critical_ok = all(dependencies[name]["status"] == "ok" for name in CRITICAL_DEPENDENCIES)
    all_ok = all(item["status"] in _HEALTHY_STATUSES for item in dependencies.values())
    return {
        "status": "ok" if all_ok else ("degraded" if critical_ok else "down"),
        "critical_ok": critical_ok,
        "dependencies": dependencies,
        "versions": dict(_versions()),
        "build": build_info.as_dict(),
        "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def _snapshot(request: Request, settings: ApiSettings, *, deep: bool) -> dict[str, Any]:
    lock = getattr(request.app.state, "health_lock", None)
    if lock is None:
        lock = threading.RLock()
        request.app.state.health_lock = lock
    cache = getattr(request.app.state, "health_cache", None)
    if cache is None:
        cache = {"at": 0.0, "payload": {}}
        request.app.state.health_cache = cache

    ttl = settings.health.cache_seconds
    with lock:                       # RLock：探针内部可能再次取同一把锁
        now = time.monotonic()
        if not deep and cache["payload"] and (now - cache["at"]) < ttl:
            return cache["payload"]
        payload = _collect(request, settings)
        cache["at"] = now
        cache["payload"] = payload
        return payload


def collect_dependencies(request: Request, settings: ApiSettings) -> dict[str, str]:
    """指标接口复用同一份快照，避免 /api/metrics 自己再探一轮。"""
    snapshot = _snapshot(request, settings, deep=False)
    return {name: item["status"] for name, item in snapshot["dependencies"].items()}


# ---------------------------------------------------------------- 路由
HEALTH_ERROR_RESPONSES = {
    422: {"model": ErrorResponse, "description": "查询参数格式不合法（如 deep 不是布尔值）"},
    503: {"model": ErrorResponse, "description": "关键依赖未就绪；detail.dependencies 给出失败项"},
}


@router.get(
    "/live",
    summary="存活探针（不探测依赖）",
    description="只证明进程能响应请求，不访问 MySQL / Chroma / 模型；用于存活探针与快速排障。",
    response_description="进程存活与 uptime_s（秒）。",
    responses={422: HEALTH_ERROR_RESPONSES[422]},
)
def live(metrics: MetricsRegistry = Depends(get_metrics)) -> dict[str, Any]:
    return {"status": "alive", "uptime_s": metrics.uptime_s}


@router.get(
    "/ready",
    summary="就绪探针（关键依赖全通过才 200）",
    description=(
        "关键依赖 orchestrator + mysql 全为 ok 才返回 200；任一失败返回 503 "
        "DEPENDENCY_UNAVAILABLE，detail.dependencies 只列出失败的关键项。"
        "chroma / dashscope / decision_model 失败不影响就绪。"
    ),
    response_description="status=ready、uptime_s、各依赖状态与 build 构建标识；失败时为统一错误体。",
    responses=HEALTH_ERROR_RESPONSES,
)
def ready(
    request: Request,
    settings: ApiSettings = Depends(get_settings),
    metrics: MetricsRegistry = Depends(get_metrics),
) -> dict[str, Any]:
    snapshot = _snapshot(request, settings, deep=False)
    if not snapshot["critical_ok"]:
        failing = {
            name: item["status"]
            for name, item in snapshot["dependencies"].items()
            if name in CRITICAL_DEPENDENCIES and item["status"] != "ok"
        }
        raise ApiError(ErrorCode.DEPENDENCY_UNAVAILABLE, "服务尚未就绪，请稍后重试",
                       detail={"dependencies": failing})
    return {
        "status": "ready",
        "uptime_s": metrics.uptime_s,
        "dependencies": {name: item["status"] for name, item in snapshot["dependencies"].items()},
        "build": build_info.as_dict(),
    }


@router.get(
    "",
    summary="汇总健康（默认读缓存，?deep=true 强制重探）",
    description=(
        "汇总五个依赖并给出 status=ok/degraded/down、critical_ok、versions、build、checked_at。"
        "默认读 health.cache_seconds（5s）内的快照；deep=true 绕过缓存重新探测。"
        "本接口自身始终 200（即使关键依赖失败也只表达 status=down），"
        "是否可用以 /api/health/ready 为准。"
    ),
    response_description="依赖汇总、版本信息、构建标识、检查时间与 uptime_s。",
    responses={422: HEALTH_ERROR_RESPONSES[422]},
)
def health(
    request: Request,
    deep: bool = Query(
        default=False,
        description="true 时绕过缓存强制重探；探针会真的连库 / Chroma / 决策模型",
    ),
    settings: ApiSettings = Depends(get_settings),
    metrics: MetricsRegistry = Depends(get_metrics),
) -> dict[str, Any]:
    snapshot = _snapshot(request, settings, deep=deep)
    return {**snapshot, "uptime_s": metrics.uptime_s}