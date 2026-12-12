#!/usr/bin/env python
"""最小退款结案运营入口。

默认仅展示计划，不写数据库；显式传 --yes 才调用订单服务。
运行示例：
    python scripts/settle_refund.py --refund-id 42 --status refunded \
        --operator ops_001 --reason "线下退款已到账"
    python scripts/settle_refund.py --refund-id 42 --status refunded \
        --operator ops_001 --reason "线下退款已到账" --yes
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _load_dotenv(path: Path) -> None:
    """在导入项目模块前读取仓库 .env；外部环境变量优先。"""
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = raw_line.partition("=")
        if not separator:
            continue
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


_load_dotenv(PROJECT_ROOT / ".env")


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("refund-id 必须是正整数") from None
    if parsed <= 0:
        raise argparse.ArgumentTypeError("refund-id 必须是正整数")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="审批或结案退款单（默认 dry-run）")
    parser.add_argument("--refund-id", type=_positive_int, required=True,
                        help="退款单自增 ID")
    parser.add_argument(
        "--status",
        choices=("approved", "rejected", "refunded"),
        required=True,
        help="目标退款状态",
    )
    parser.add_argument("--operator", required=True, help="操作人")
    parser.add_argument("--reason", required=True, help="操作原因，用于本次执行留痕")
    parser.add_argument(
        "--yes",
        action="store_true",
        help="确认执行；未传入时只打印计划，不写数据库",
    )
    return parser


def settle_refund(refund_id: int, status: str, operator: str) -> dict[str, Any]:
    """延迟导入项目服务，确保 .env 已先解析，也便于单测替换。"""
    from agent.tools.order_service import settle_refund as settle_refund_impl

    return settle_refund_impl(refund_id, status, operator)


def _json_print(payload: dict[str, Any]) -> None:
    # ASCII 转义仍是合法 JSON，可避免 Windows conda 包装器按 GBK 转印中文失败。
    print(json.dumps(payload, ensure_ascii=True, indent=2), flush=True)


def main(
    argv: list[str] | None = None,
    *,
    settle_func: Callable[[int, str, str], dict[str, Any]] | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    operation = {
        "operation": "settle_refund",
        "refund_id": args.refund_id,
        "status": args.status,
        "operator": args.operator,
        "reason": args.reason,
    }
    if not args.yes:
        _json_print({
            "dry_run": True,
            "would_execute": operation,
            "message": "未传 --yes，未写数据库；确认无误后追加 --yes 执行。",
        })
        return 0

    executor = settle_func or settle_refund
    try:
        result = executor(args.refund_id, args.status, args.operator)
    except Exception as exc:  # noqa: BLE001
        _json_print({
            "ok": False,
            "dry_run": False,
            **operation,
            "error": type(exc).__name__,
            "message": str(exc) or "退款结案失败",
        })
        return 1

    _json_print({
        "ok": True,
        "dry_run": False,
        **operation,
        "result": result,
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
