"""一键启动用户端客服页面（Streamlit）

用法（任意目录都可以，脚本自己切 cwd）：
    python run_api.py             # 先起对话服务（另一个窗口）
    python run.py                 # 默认 http://127.0.0.1:8501
    python run.py --port 8600     # 换端口
    python run.py --headless      # 不自动打开浏览器（远程/服务器场景）
    python run.py --api-base http://127.0.0.1:8100   # 指定对话服务地址
    python run.py --check         # 只做环境自检（含对话服务存活探测），不启动

为什么不用 `python app.py`：
    Streamlit 脚本必须由 streamlit 运行时接管，所以这里统一用
    `python -m streamlit run app.py`，并把 cwd 固定为项目根，
    保证 app.py 的模块导入按项目根解析。
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import subprocess
import sys
import urllib.error
import urllib.request

PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
APP_FILE = os.path.join(PROJECT_ROOT, "app.py")
MIN_STREAMLIT = "1.49"
DEFAULT_API_BASE = "http://127.0.0.1:8000"
REQUIRED_PATHS = ("app.py", "config/agent.yml", "config/api.yml",
                  "config/model.yml", "chroma_db", "data")


def _streamlit_status() -> tuple[bool, str]:
    if importlib.util.find_spec("streamlit") is None:
        return False, f'未安装（pip install "streamlit>={MIN_STREAMLIT}"）'
    try:
        from importlib.metadata import version

        return True, version("streamlit")
    except Exception:  # noqa: BLE001
        return True, "已安装（版本未知）"


def _api_status(api_base: str) -> tuple[bool, str]:
    """探测 /api/health/live。页面依赖对话服务，提前暴露比白屏好排查。"""
    url = str(api_base).rstrip("/") + "/api/health/live"
    try:
        with urllib.request.urlopen(url, timeout=2) as response:  # noqa: S310 - 本机固定地址
            body = response.read(160).decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        return False, f"不可用（{type(exc).__name__}），先执行 python run_api.py"
    return True, body


def _collect_checks(api_base: str) -> list[tuple[str, bool, str]]:
    ok, detail = _streamlit_status()
    key = os.environ.get("DASHSCOPE_API_KEY", "").strip()
    api_ok, api_detail = _api_status(api_base)
    checks: list[tuple[str, bool, str]] = [
        ("Python", True, sys.version.split()[0]),
        ("streamlit", ok, detail),
        ("DASHSCOPE_API_KEY", bool(key), "已配置" if key else "未配置，模型调用会失败"),
        ("FastAPI 对话服务", api_ok, api_detail),
    ]
    for name in REQUIRED_PATHS:
        path = os.path.join(PROJECT_ROOT, name)
        exists = os.path.exists(path)
        checks.append((name, exists, "存在" if exists else "缺失"))
    return checks


def _print_checks(api_base: str) -> int:
    print(f"项目根目录: {PROJECT_ROOT}")
    print(f"对话服务:   {api_base}\n")
    failed = 0
    for name, passed, detail in _collect_checks(api_base):
        print(f"{'[OK]  ' if passed else '[FAIL]'} {name:<18}{detail}")
        if not passed:
            failed += 1
    print()
    if failed:
        print(f"自检未通过项 {failed} 个，请先修复后再启动。")
        return 1
    print("自检通过，可执行：python run.py")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="启动用户端客服对话页面")
    parser.add_argument("--port", type=int, default=8501, help="监听端口，默认 8501")
    parser.add_argument("--address", default="127.0.0.1", help="监听地址，默认仅本机")
    parser.add_argument("--headless", action="store_true", help="不自动打开浏览器")
    parser.add_argument("--api-base",
                        default=os.environ.get("CS_API_BASE_URL") or DEFAULT_API_BASE,
                        help="对话服务地址，默认读 CS_API_BASE_URL 或 http://127.0.0.1:8000")
    parser.add_argument("--check", action="store_true", help="只做环境自检，不启动")
    args = parser.parse_args(argv)
    api_base = str(args.api_base).rstrip("/")

    if args.check:
        return _print_checks(api_base)

    if not os.path.exists(APP_FILE):
        print(f"[错误] 找不到页面文件：{APP_FILE}")
        return 1

    ok, detail = _streamlit_status()
    if not ok:
        print(f"[错误] streamlit {detail}")
        print(f"       pip install -r {os.path.join(PROJECT_ROOT, 'requirements.txt')}")
        print("       网络慢可换镜像： "
              f'pip install -i https://pypi.tuna.tsinghua.edu.cn/simple "streamlit>={MIN_STREAMLIT}"')
        return 1

    if not os.environ.get("DASHSCOPE_API_KEY", "").strip():
        print("[提示] 未检测到 DASHSCOPE_API_KEY，对话服务会以降级模式启动。")

    # 把地址通过环境变量交给 Streamlit 子进程（app.py 读 CS_API_BASE_URL）
    os.environ["CS_API_BASE_URL"] = api_base
    api_ok, api_detail = _api_status(api_base)
    if not api_ok:
        print(f"[提示] 对话服务 {api_base} 探测失败：{api_detail}")
        print("       页面仍会启动，但会停在 BOOT-xxxx 错误页。")

    cmd = [
        sys.executable, "-m", "streamlit", "run", APP_FILE,
        "--server.address", str(args.address),
        "--server.port", str(args.port),
        "--server.headless", "true" if args.headless else "false",
        "--browser.gatherUsageStats", "false",
    ]
    host = "localhost" if args.address in ("0.0.0.0", "127.0.0.1") else args.address
    print("[启动] " + " ".join(cmd))
    print(f"[地址] http://{host}:{args.port}   对话服务 {api_base}   （Ctrl+C 停止）")

    try:
        return subprocess.call(cmd, cwd=PROJECT_ROOT)
    except KeyboardInterrupt:
        print("\n[退出] 已关闭客服页面。")
        return 0
    except FileNotFoundError:
        print("[错误] 无法执行 streamlit，请确认当前 Python 环境已安装依赖。")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())