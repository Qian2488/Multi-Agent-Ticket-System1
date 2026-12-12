"""控制端模型提供方切换：读配置、列可用项、轻量探活、原子写回。

分层约定
    utils.model_switch   纯函数 + 一把锁，只依赖 yaml / httpx，不 import langchain。
    admin.service        鉴权、连通性校验编排、审计落库、失败回滚。
    back_stage_app       后台侧边栏下拉控件（仅 admin 可见）。

为什么这里不 import model.model_factory
    该模块在导入期就构造 chat_model / routing_chat_model / embedding_model，
    缺 DASHSCOPE_API_KEY 时会让后台进程直接起不来；探活只需要 base_url + 密钥。

为什么写回配置文件而不是热替换单例
    model_conf 是导入期快照，agent / RAG / 中间件都是
    `from model.model_factory import chat_model` 这类绑定引用；进程内重建单例传不到
    已导入的模块，只会造成「后台显示已切换、真实对话仍走旧模型」。因此切换只改
    config/model.yml 的 chat_provider 一行，并明确提示需重启对话进程才生效。
"""

from __future__ import annotations

import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import yaml

from utils.path_tools import get_abs_path
from utils.redact import scrub_text

CONFIG_PATH = get_abs_path("config/model.yml")

# 与 model/model_factory.py 的 _CHAT_PROVIDERS 顺序一致；未知 provider 直接报错，不回落
PROVIDER_ORDER = ("dashscope", "deepseek", "zhipu", "tencent")
PROVIDER_LABELS: dict[str, str] = {
    "dashscope": "阿里云百炼（DashScope）",
    "deepseek": "DeepSeek 官方",
    "zhipu": "智谱开放平台",
    "tencent": "腾讯云 TokenHub",
}

# 与 model/model_factory.py 的 _*_DEFAULT_BASE_URL / _*_DEFAULT_API_KEY_ENV 一一对应：
# 这里只是缺省值（配置段可覆盖），改一处必须同步另一处，契约测试会钉住两边一致
PROVIDER_DEFAULTS: dict[str, dict[str, str]] = {
    "dashscope": {
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "api_key_env": "DASHSCOPE_API_KEY",
    },
    "deepseek": {
        "base_url": "https://api.deepseek.com/v1",
        "api_key_env": "DEEPSEEK_API_KEY",
    },
    "zhipu": {
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "api_key_env": "ZHIPU_API_KEY",
    },
    "tencent": {
        "base_url": "https://tokenhub.tencentmaas.com/v1",
        "api_key_env": "TENCENT_API_KEY",
    },
}

# 关思考参数的写法：智谱与腾讯云 TokenHub 都是 thinking.type，其余走 enable_thinking
_THINKING_TYPE_PROVIDERS = ("zhipu", "tencent")

# 切换串行化：并发切换时避免「探活/写文件/回滚」交叉。只覆盖本进程，多实例部署另议
SWITCH_LOCK = threading.Lock()

# 只替换 chat_provider 一行的值，保留注释、顺序与其他配置；行尾由文件原样保留（config/model.yml 是 CRLF）
_CHAT_PROVIDER_LINE = re.compile(r"(?m)^(chat_provider[ \t]*:[ \t]*)([^ \t\r\n#]*)(.*)$")


# ---------------------------------------------------------------- 读配置
def _read_text(path: Path) -> str:
    """按原样读（newline="" 不转换 CRLF），避免写回时整文件换行被改写。"""
    with open(path, "r", encoding="utf-8", newline="") as handle:
        return handle.read()


def read_config(path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """现读 config/model.yml，不用导入期快照：刚切换过时快照仍是旧值。"""
    target = Path(path or CONFIG_PATH)
    conf = yaml.safe_load(_read_text(target)) or {}
    if not isinstance(conf, dict):
        raise RuntimeError(f"{target} 不是 YAML 映射，无法解析模型配置")
    return conf


def _require_provider(provider: str) -> str:
    value = str(provider or "").strip().lower()
    if value not in PROVIDER_ORDER:
        raise ValueError(
            f"不支持的 provider={provider!r}，只能是 {' / '.join(PROVIDER_ORDER)}")
    return value


def _model_of(conf: dict[str, Any], provider: str) -> str:
    """dashscope 取顶层 chat_model，其余取各自配置段的 chat_model。"""
    if provider == "dashscope":
        return str(conf.get("chat_model") or "").strip()
    return str((conf.get(provider) or {}).get("chat_model") or "").strip()


def configured_provider(conf: dict[str, Any] | None = None) -> str:
    """配置文件里当前生效的 provider；值非法时抛 RuntimeError（不静默回落）。"""
    conf = read_config() if conf is None else conf
    value = str(conf.get("chat_provider") or "dashscope").strip().lower()
    return _require_provider(value)


def loaded_snapshot() -> dict[str, str]:
    """本进程导入期加载的 provider 与模型名，只用于展示「需重启才生效」。"""
    from utils.config_hanlder import model_conf  # 延迟导入：仅展示用

    provider = str(model_conf.get("chat_provider") or "dashscope").strip().lower()
    if provider == "dashscope":
        name = str(model_conf.get("chat_model") or "")
    else:
        name = str((model_conf.get(provider) or {}).get("chat_model") or "")
    return {"provider": provider, "model": name.strip()}


def provider_options(conf: dict[str, Any] | None = None,
                     environ: Any = None) -> list[dict[str, Any]]:
    """下拉项：四家 provider 的配置齐全情况。

    available = 模型名非空 + 密钥环境变量非空；缺什么写进 reason，供页面直接展示，
    不隐藏缺失项（否则管理员看不出「为什么腾讯云没出现」）。
    """
    conf = read_config() if conf is None else conf
    environ = os.environ if environ is None else environ
    try:
        current = configured_provider(conf)
    except (RuntimeError, ValueError):
        current = ""  # 配置写错时仍要能渲染下拉，由 service 报错提示
    options: list[dict[str, Any]] = []
    for provider in PROVIDER_ORDER:
        defaults = PROVIDER_DEFAULTS[provider]
        section = {} if provider == "dashscope" else dict(conf.get(provider) or {})
        model = _model_of(conf, provider)
        base_url = str(section.get("base_url") or "").strip() or defaults["base_url"]
        api_key_env = str(section.get("api_key_env") or "").strip() or defaults["api_key_env"]
        api_key = str(environ.get(api_key_env) or "").strip()
        reasons: list[str] = []
        if not model:
            field = "chat_model" if provider == "dashscope" else f"{provider}.chat_model"
            reasons.append(f"缺少 {field}")
        if not api_key:
            reasons.append(f"环境变量 {api_key_env} 为空")
        options.append({
            "provider": provider,
            "label": PROVIDER_LABELS[provider],
            "model": model,
            "base_url": base_url,
            "api_key_env": api_key_env,
            "available": not reasons,
            "reason": "；".join(reasons),
            "is_current": provider == current,
        })
    return options


def require_option(provider: str, conf: dict[str, Any] | None = None,
                   environ: Any = None) -> dict[str, Any]:
    """校验目标 provider 配置齐全，返回其选项；不可用时抛 ValueError（含缺什么）。"""
    target = _require_provider(provider)
    for option in provider_options(conf, environ):
        if option["provider"] == target:
            if not option["available"]:
                raise ValueError(f"{option['label']} 配置不完整，无法切换：{option['reason']}")
            return option
    raise ValueError(f"不支持的 provider={provider!r}")


def _mask_secrets(value: object, secrets: tuple[str, ...] = (), limit: int = 200) -> str:
    """报错文本先按明文密钥逐字替换，再走通用脱敏：

    上游 401 响应常见 `invalid api_key sk-xxx` 这种写法，scrub_text 的
    `api_key=...` 规则挡不住，所以不能只靠它。
    """
    text = str(value if value is not None else "")
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return scrub_text(text, limit=limit)


# ---------------------------------------------------------------- 连通性校验
def probe_provider(provider: str, conf: dict[str, Any] | None = None,
                   timeout_s: float = 8.0) -> dict[str, Any]:
    """最小真实调用（max_tokens=8 ping）：同时验证密钥、端点与模型名。

    用 /chat/completions 而不是 /v1/models：模型名写错时 /models 仍会 200，
    只有真实调用能挡住「端点通但模型不存在」这种最常见的配置错误。
    """
    option = require_option(provider, conf)
    url = option["base_url"].rstrip("/") + "/chat/completions"
    payload: dict[str, Any] = {
        "model": option["model"],
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 8,
        "temperature": 0,
        "stream": False,
    }
    if option["provider"] in _THINKING_TYPE_PROVIDERS:
        # 腾讯云 TokenHub / 智谱用 thinking.type 关思考：探活不该先烧 reasoning token
        payload["thinking"] = {"type": "disabled"}
    started = time.perf_counter()
    api_key = str(os.environ.get(option["api_key_env"]) or "").strip()
    try:
        response = httpx.post(
            url,
            json=payload,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            timeout=timeout_s,
        )
    except httpx.HTTPError as exc:
        raise RuntimeError(
            f"{option['label']} 连通性校验失败：{type(exc).__name__} "
            f"{_mask_secrets(exc, (api_key,))}"
        ) from exc
    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    if response.status_code != 200:
        raise RuntimeError(
            f"{option['label']} 连通性校验失败（HTTP {response.status_code}）："
            f"{_mask_secrets(response.text, (api_key,))}"
        )
    return {"provider": option["provider"], "model": option["model"],
            "status": response.status_code, "elapsed_ms": elapsed_ms}


# ---------------------------------------------------------------- 写回配置
def _validate_text(text: str, provider: str, target: Path) -> None:
    """写后回读校验：必须仍是合法 YAML，且 chat_provider 确实是目标值。"""
    try:
        conf = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise RuntimeError(f"写回后 {target} 无法解析为 YAML：{type(exc).__name__}") from exc
    if not isinstance(conf, dict):
        raise RuntimeError(f"写回后 {target} 不是 YAML 映射")
    actual = str(conf.get("chat_provider") or "").strip().lower()
    if actual != provider:
        raise RuntimeError(f"写回后 chat_provider={actual!r} 与目标 {provider!r} 不一致")


def _atomic_write(text: str, target: Path) -> None:
    """同目录临时文件 + os.replace：读者要么看到旧内容，要么看到新内容。"""
    handle_fd, temp_name = tempfile.mkstemp(
        prefix=target.name + ".", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(handle_fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.replace(temp_name, target)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def write_provider(provider: str, path: str | os.PathLike[str] | None = None) -> str:
    """只改 chat_provider 一行的值，返回旧全文（供审计失败时回滚）。

    整文件 YAML 重写会丢注释，所以用单行正则替换；匹配不到该行直接报错，
    不静默追加——否则配置里出现两处 chat_provider，YAML 解析结果会不可预期。
    """
    target_provider = _require_provider(provider)
    target = Path(path or CONFIG_PATH)
    text = _read_text(target)
    match = _CHAT_PROVIDER_LINE.search(text)
    if not match:
        raise RuntimeError(f"{target} 缺少 chat_provider 配置行，无法写回（请先手工补上该行）")
    new_text = text[:match.start(2)] + target_provider + text[match.end(2):]
    _validate_text(new_text, target_provider, target)
    _atomic_write(new_text, target)
    return text


def restore_text(text: str, path: str | os.PathLike[str] | None = None) -> None:
    """把配置回滚到切换前的全文（审计写不进去时用，保证「无审计不生效」）。"""
    target = Path(path or CONFIG_PATH)
    _atomic_write(text, target)