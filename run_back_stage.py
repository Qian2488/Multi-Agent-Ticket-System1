"""一键启动后台管理界面（Streamlit）。

安全默认值
    后台管理可见全量用户、工单与审计记录，默认只监听 127.0.0.1；
    对外一律通过反向代理（Nginx/Caddy）暴露，并在代理层做来源与身份限制。

用法
    python run_back_stage.py                 # http://127.0.0.1:8503
    python run_back_stage.py --port 8603
    python run_back_stage.py --address 0.0.0.0   # 仅在已配置反向代理时使用
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import subprocess
import sys

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
APP_FILE = os.path.join(PROJECT_ROOT, "back_stage_app.py")
DEFAULT_ADDRESS = "127.0.0.1"


def _check_streamlit() -> bool:
    return importlib.util.find_spec("streamlit") is not None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="启动后台管理界面（默认仅本机）")
    parser.add_argument("--port", type=int, default=8503, help="监听端口，默认 8503")
    parser.add_argument(
        "--address", default=DEFAULT_ADDRESS,
        help="监听地址，默认 127.0.0.1；改成 0.0.0.0 前请先确认反向代理与访问控制",
    )
    parser.add_argument("--headless", action="store_true", help="不自动打开浏览器")
    args = parser.parse_args(argv)

    if not os.path.exists(APP_FILE):
        print(f"[错误] 找不到页面文件：{APP_FILE}")
        return 1
    if not _check_streamlit():
        print("[错误] 未安装 streamlit，请先执行 pip install -r requirements.txt")
        return 1
    if args.address not in ("127.0.0.1", "localhost"):
        print(f"[警告] 后台正在监听 {args.address}，请确认已通过反向代理做身份与来源限制。")

    cmd = [
        sys.executable, "-m", "streamlit", "run", APP_FILE,
        "--server.address", str(args.address),
        "--server.port", str(args.port),
        "--server.headless", "true" if args.headless else "false",
        "--browser.gatherUsageStats", "false",
    ]
    print("[启动] " + " ".join(cmd))
    print(f"[地址] http://127.0.0.1:{args.port}   （Ctrl+C 停止）")
    try:
        return subprocess.call(cmd, cwd=PROJECT_ROOT)
    except KeyboardInterrupt:
        print("\n[退出] 已关闭后台管理界面。")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
