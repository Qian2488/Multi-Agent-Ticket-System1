"""启动 FastAPI 对话服务。

用法（项目根目录）
    python run_api.py                        # 默认 http://127.0.0.1:8000
    python run_api.py --port 8100            # 换端口
    python run_api.py --reload               # 开发模式（单进程自动重载）
    python run_api.py --check                # 只探测存活，不启动

端口与 worker 数默认读 config/api.yml，可用 CS_API_HOST / CS_API_PORT /
CS_API_WORKERS 覆盖（加载时求值，改完需重启）。
"""

from __future__ import annotations

import argparse
import os
import sys
import urllib.error
import urllib.request

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from utils.config_hanlder import load_api_config  # noqa: E402


def _check(host: str, port: int) -> int:
    url = f"http://{host}:{port}/api/health/live"
    print(f"[检查] GET {url}")
    try:
        with urllib.request.urlopen(url, timeout=3) as response:  # noqa: S310 - 本机固定地址
            body = response.read(200).decode("utf-8", "replace")
    except urllib.error.URLError as exc:
        print(f"[FAIL] 无法连接：{exc.reason}")
        print("       先执行 python run_api.py 启动服务")
        return 1
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] {type(exc).__name__}: {exc}")
        return 1
    print(f"[OK]   {body}")
    return 0


def main(argv: list[str] | None = None) -> int:
    conf = load_api_config()
    server = conf.get("server") or {}

    parser = argparse.ArgumentParser(description="启动 FastAPI 对话服务")
    parser.add_argument("--host", default=str(server.get("host") or "127.0.0.1"),
                        help="监听地址，默认取 config/api.yml")
    parser.add_argument("--port", type=int, default=int(server.get("port") or 8000),
                        help="监听端口，默认取 config/api.yml")
    parser.add_argument("--workers", type=int, default=int(server.get("workers") or 1),
                        help="worker 进程数；>1 时限流与指标按 worker 各自统计")
    parser.add_argument("--reload", action="store_true", help="开发模式：代码变更自动重载")
    parser.add_argument("--check", action="store_true", help="只探测 /api/health/live，不启动")
    args = parser.parse_args(argv)

    if args.check:
        return _check(args.host, args.port)

    try:
        import uvicorn
    except ImportError:
        print('[错误] 未安装 uvicorn，请执行：pip install -r requirements.txt')
        return 1

    if not os.environ.get("DASHSCOPE_API_KEY", "").strip():
        print("[提示] 未检测到 DASHSCOPE_API_KEY：服务会以降级模式启动，"
              "对话接口返回 503，健康检查持续报 not ready。")

    # LangSmith（FR-18）：与 api/main.py 共用同一份开关；无 key 时降级关闭
    from utils.tracing import init_langsmith_tracing
    if init_langsmith_tracing():
        from utils.config_hanlder import observability_conf
        project = (observability_conf.get("langsmith") or {}).get("project") or "default"
        print(f"[LangSmith] tracing 已启用，project={project}")
    else:
        print("[LangSmith] tracing 未启用（未配置 LANGSMITH_API_KEY 或开关关闭，"
              "不影响对话服务）")

    host = "localhost" if args.host in ("0.0.0.0", "127.0.0.1") else args.host
    print(f"[文档] http://{host}:{args.port}/docs   （Ctrl+C 停止）")

    if args.reload:
        # reload 必须单进程，workers 会被忽略
        uvicorn.run("api.main:app", host=args.host, port=args.port,
                    reload=True, log_level="info")
    else:
        uvicorn.run("api.main:app", host=args.host, port=args.port,
                    workers=max(1, args.workers), log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())