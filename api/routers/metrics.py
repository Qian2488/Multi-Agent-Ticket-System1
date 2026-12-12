"""指标接口：只对坐席侧开放，返回进程内注册表的快照。

多 worker 部署时每个 worker 各算一份，聚合应在网关层做；
后续接 prometheus_client 时只需在 format=prometheus 分支里换成 expose()。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from api.deps import get_metrics, get_settings, require_staff
from api.metrics import MetricsRegistry
from api.routers.health import collect_dependencies
from api.schemas import ErrorResponse
from api.settings import ApiSettings
from utils.auth import Principal

router = APIRouter(prefix="/api", tags=["metrics"])


@router.get(
    "/metrics",
    summary="运行时指标（请求数 / 分位耗时 / 意图分布 / 转人工 / 失败率）",
    description=(
        "需要坐席侧令牌（role ∈ agent / supervisor / admin）。返回当前进程内的注册表快照："
        "endpoints 的 count/errors/avg_ms/p50/p95/p99、conversation 的 total/handoff/"
        "pending_confirm/failures/failure_rate、intents、codes、dependencies 与 uptime_s。\n\n"
        "多 worker 部署时每个 worker 各算一份，聚合应在网关层做；"
        "format=prometheus 目前只回填字段，仍返回 JSON 快照，不是 Prometheus 文本格式。"
    ),
    response_description="进程内指标快照；format 字段回显请求的输出格式。",
    responses={
        401: {"model": ErrorResponse, "description": "缺少或无效的 Bearer 会话令牌"},
        403: {"model": ErrorResponse, "description": "角色不在坐席侧（agent/supervisor/admin）"},
        422: {"model": ErrorResponse, "description": "查询参数不合法，detail 为 loc/msg/type 列表"},
        500: {"model": ErrorResponse, "description": "未捕获异常（固定话术）"},
        503: {"model": ErrorResponse, "description": "会话存储暂不可用"},
    },
)
def metrics(
    request: Request,
    output: str = Query(default="json", alias="format",
                        description="本期只支持 json；prometheus 为预留扩展点，仍返回 JSON 快照",
                        examples=["json"]),
    _: Principal = Depends(require_staff),
    registry: MetricsRegistry = Depends(get_metrics),
    settings: ApiSettings = Depends(get_settings),
) -> dict[str, Any]:
    dependencies = collect_dependencies(request, settings)
    snapshot = registry.snapshot(dependencies)
    snapshot["format"] = output if output in {"json", "prometheus"} else "json"
    return snapshot