from abc import ABC,abstractmethod
from typing import Any, Optional
from langchain_core.embeddings import Embeddings
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_community.embeddings import DashScopeEmbeddings
import os
from utils.config_hanlder import model_conf
from langchain_openai import ChatOpenAI


def _build_chat_model(
    model_name: str,
    *,
    routing: bool = False,
    provider: str = "dashscope",
    base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1",
    api_key: Optional[str] = None,
    **kwargs: Any,
) -> ChatOpenAI:
    """统一构造 ChatOpenAI：默认走 DashScope 的 OpenAI 兼容端点，主模型与降级模型共用同一套连接参数。

    base_url / api_key 可被调用方覆盖（DeepSeek / 智谱工厂走各自官方端点）；不传时行为与改造前一致：
    端点固定 DashScope、密钥读环境变量 DASHSCOPE_API_KEY。

    routing=True 时叠加 config/model.yml 的 routing_chat 参数（只作用于路由域）：
    qwen 系默认思考模式会先生成数百~数千 reasoning token（实测占输出 93%），
    是路由 LLM 层单次 8~68s 的根因；关思考 + 限输出 + 短超时后
    A/B 实测均值 15.5s -> 1.9s、金标判定 21/21 不降。
    关思考参数按 provider 翻译：DashScope/DeepSeek 用 enable_thinking，智谱与腾讯云 TokenHub
    用 thinking.type（发错参数等于没关思考，路由会重新变成高延迟）。
    """
    extra: dict[str, Any] = {"temperature": 0}
    if routing:
        params = dict(model_conf.get("routing_chat") or {})
        thinking_on = bool(params.get("enable_thinking", False))
        if provider in ("zhipu", "tencent"):
            # 腾讯云 TokenHub 的深度思考开关同样是 thinking.type（文档 product/1823/131208），
            # 它不认 enable_thinking：发了等于没关思考，路由会重新变成高延迟；
            # 另外 TokenHub 上 glm-5.3 / kimi-k3 等模型不支持关闭思考，不能当路由实例模型。
            extra["extra_body"] = {"thinking": {"type": "enabled" if thinking_on else "disabled"}}
        else:
            extra["extra_body"] = {"enable_thinking": thinking_on}
        if params.get("max_tokens") is not None:
            extra["max_tokens"] = int(params["max_tokens"])
        if params.get("timeout_s") is not None:
            extra["request_timeout"] = float(params["timeout_s"])
    # 显式参数优先：判分模型需要更大的 max_tokens、也允许固定 temperature
    # （默认仍为 0，与改造前一致；直接写 temperature= 会与下面的默认值重复传参）
    extra.update(kwargs)
    return ChatOpenAI(
        model=model_name,
        base_url=base_url,
        api_key=api_key or os.environ["DASHSCOPE_API_KEY"],
        **extra,
    )


def build_chat_model(model_name: str, *, provider: Optional[str] = None, **kwargs: Any) -> ChatOpenAI:
    """按名称构造独立的 ChatOpenAI 实例（判分模型等旁路用途，不进全局单例）。

    默认走当前 chat_provider 的端点与密钥（与答题链路同源）；provider 显式指定可覆盖，
    供契约测试之类不依赖真实环境变量的场景使用。
    kwargs 透传给 ChatOpenAI，供判分需要更大 max_tokens 时使用。
    """
    conn = _provider_connection(chat_provider() if provider is None else provider)
    return _build_chat_model(model_name, **conn, **kwargs)


class BaseModelFactory(ABC):
    @abstractmethod
    def generator(self) -> Optional[Embeddings | BaseChatModel]:
        pass

class ChatModelFactory(BaseModelFactory):
    def generator(self) -> Optional[Embeddings | BaseChatModel]:
        return _build_chat_model(active_chat_model_name(), **_provider_connection(chat_provider()))
class EmbeddingsFactory(BaseModelFactory):
    def generator(self) -> Optional[Embeddings | BaseChatModel]:
        return DashScopeEmbeddings(model=model_conf["embedding_model"])

# DeepSeek 官方 OpenAI 兼容端点的默认项；base_url / api_key_env 可在 config/model.yml
# 的 deepseek 段覆盖，模型名必须来自配置，不在代码里硬编码
_DEEPSEEK_DEFAULT_BASE_URL = "https://api.deepseek.com/v1"
_DEEPSEEK_DEFAULT_API_KEY_ENV = "DEEPSEEK_API_KEY"

# 智谱开放平台 OpenAI 兼容端点的默认项；base_url / api_key_env 可在 config/model.yml
# 的 zhipu 段覆盖。注意智谱端点没有 /v1 后缀，模型名同样只来自配置
_ZHIPU_DEFAULT_BASE_URL = "https://open.bigmodel.cn/api/paas/v4"
_ZHIPU_DEFAULT_API_KEY_ENV = "ZHIPU_API_KEY"

# 腾讯云大模型服务平台 TokenHub 的 OpenAI 兼容端点默认项（文档 product/1823/130058）：
# base_url 必须带 /v1 后缀，实际请求 {base_url}/chat/completions；中国大陆为
# tokenhub.tencentmaas.com，新加坡为 tokenhub-intl.tencentmaas.com（不支持跨地域调用）。
# base_url / api_key_env 可在 config/model.yml 的 tencent 段覆盖，模型名只来自配置
_TENCENT_DEFAULT_BASE_URL = "https://tokenhub.tencentmaas.com/v1"
_TENCENT_DEFAULT_API_KEY_ENV = "TENCENT_API_KEY"

# 支持的答题 provider；写错时直接报错，避免静默回落到 DashScope + DASHSCOPE_API_KEY
_CHAT_PROVIDERS = ("dashscope", "deepseek", "zhipu", "tencent")


def _require_known_provider(provider: str) -> str:
    if provider not in _CHAT_PROVIDERS:
        raise RuntimeError(
            f"不支持的 chat_provider={provider!r}，只能是 {' / '.join(_CHAT_PROVIDERS)}"
        )
    return provider


def chat_provider() -> str:
    """当前答题模型所在的提供方：dashscope（默认）、deepseek、zhipu 或 tencent。"""
    provider = str(model_conf.get("chat_provider") or "dashscope").strip().lower()
    return _require_known_provider(provider)


def active_chat_model_name() -> str:
    """当前 provider 下实际使用的模型名。

    provider=dashscope 取顶层 chat_model；deepseek / zhipu / tencent 取各自配置段的 chat_model。
    模型名只在这些地方定义，工厂与评测 meta 都调本函数，避免“记录的名字”与“调用的名字”不一致。
    """
    provider = chat_provider()
    if provider in ("deepseek", "zhipu", "tencent"):
        name = str((model_conf.get(provider) or {}).get("chat_model") or "").strip()
        if not name:
            raise RuntimeError(
                f"config/model.yml 缺少 {provider}.chat_model，provider={provider} 时必填")
        return name
    return str(model_conf["chat_model"])


def _provider_connection(provider: str) -> dict[str, Any]:
    """provider 对应的连接参数；dashscope 返回空 dict，保持改造前行为。"""
    _require_known_provider(provider)
    if provider == "dashscope":
        return {}
    if provider == "zhipu":
        params = dict(model_conf.get("zhipu") or {})
        base_url = str(params.get("base_url") or "").strip() or _ZHIPU_DEFAULT_BASE_URL
        api_key_env = str(params.get("api_key_env") or "").strip() or _ZHIPU_DEFAULT_API_KEY_ENV
        api_key = str(os.environ.get(api_key_env) or "").strip()
        if not api_key:
            raise RuntimeError(
                f"环境变量 {api_key_env} 为空，智谱 GLM 模型不可用："
                "请先配置该变量（config/model.yml 的 zhipu.api_key_env 可指定其他变量名）"
            )
        return {"provider": "zhipu", "base_url": base_url, "api_key": api_key}
    if provider == "tencent":
        params = dict(model_conf.get("tencent") or {})
        base_url = str(params.get("base_url") or "").strip() or _TENCENT_DEFAULT_BASE_URL
        api_key_env = str(params.get("api_key_env") or "").strip() or _TENCENT_DEFAULT_API_KEY_ENV
        api_key = str(os.environ.get(api_key_env) or "").strip()
        if not api_key:
            raise RuntimeError(
                f"环境变量 {api_key_env} 为空，腾讯云 TokenHub 模型不可用："
                "请先配置该变量（config/model.yml 的 tencent.api_key_env 可指定其他变量名）"
            )
        return {"provider": "tencent", "base_url": base_url, "api_key": api_key}
    params = dict(model_conf.get("deepseek") or {})
    base_url = str(params.get("base_url") or "").strip() or _DEEPSEEK_DEFAULT_BASE_URL
    api_key_env = str(params.get("api_key_env") or "").strip() or _DEEPSEEK_DEFAULT_API_KEY_ENV
    api_key = str(os.environ.get(api_key_env) or "").strip()
    if not api_key:
        raise RuntimeError(
            f"环境变量 {api_key_env} 为空，DeepSeek 模型不可用："
            "请先配置该变量（config/model.yml 的 deepseek.api_key_env 可指定其他变量名）"
        )
    return {"provider": "deepseek", "base_url": base_url, "api_key": api_key}

class DeepSeekChatModelFactory(BaseModelFactory):
    """DeepSeek 官方 OpenAI 兼容端点工厂，供旁路/对比调用按需构造，不进主链路单例。

    连接参数读 config/model.yml 的 deepseek 段（chat_model 必填、base_url/api_key_env 可选），
    api_key 本身只走环境变量，缺失时抛带变量名的 RuntimeError 而不是裸 KeyError。
    不在导入期实例化：未配置 DEEPSEEK_API_KEY 的环境 import 本模块不受影响。
    """

    def generator(self) -> Optional[Embeddings | BaseChatModel]:
        params = dict(model_conf.get("deepseek") or {})
        model_name = str(params.get("chat_model") or "").strip()
        if not model_name:
            raise RuntimeError("config/model.yml 缺少 deepseek.chat_model，无法构造 DeepSeek 模型")
        return _build_chat_model(model_name, **_provider_connection("deepseek"))

# 智谱 zhipu 段内支持的模型配置项：chat_model 为主模型，alt_chat_model 为可选旁路模型
_ZHIPU_MODEL_KEYS = ("chat_model", "alt_chat_model")


def zhipu_model_name(key: str = "chat_model") -> str:
    """读 zhipu 段内的模型名；chat_model 主模型，alt_chat_model 可选旁路模型（如 GLM-5.3-Flash）。

    模型名只来自配置，不在代码里硬编码；未配置时抛带 key 的 RuntimeError。
    注意：GLM-5.3 系列强制思考（thinking.type 只支持 enabled），不能用于路由关思考实例。
    """
    if key not in _ZHIPU_MODEL_KEYS:
        raise RuntimeError(
            f"不支持的 zhipu 模型配置项 {key!r}，只能是 {' / '.join(_ZHIPU_MODEL_KEYS)}")
    name = str((model_conf.get("zhipu") or {}).get(key) or "").strip()
    if not name:
        raise RuntimeError(f"config/model.yml 缺少 zhipu.{key}，无法构造智谱 GLM 模型")
    return name


class ZhipuChatModelFactory(BaseModelFactory):
    """智谱开放平台 OpenAI 兼容端点工厂，供旁路/对比调用按需构造，不进主链路单例。

    默认构造 zhipu.chat_model（GLM-4.7-Flash，官方长期免费，混合思考）；
    model_key="alt_chat_model" 可构造可选旁路模型（如付费的 GLM-5.3-Flash，强制思考，
    只适合旁路/对比，不能用于路由关思考实例）。模型名读 config/model.yml 的 zhipu 段
    （chat_model 必填、base_url/api_key_env 可选），api_key 本身只走环境变量，
    缺失时抛带变量名的 RuntimeError 而不是裸 KeyError。
    不在导入期实例化：未配置 ZHIPU_API_KEY 的环境 import 本模块不受影响。
    """

    def __init__(self, model_key: str = "chat_model"):
        self.model_key = model_key

    def generator(self) -> Optional[Embeddings | BaseChatModel]:
        return _build_chat_model(zhipu_model_name(self.model_key), **_provider_connection("zhipu"))

# 腾讯云 tencent 段内支持的模型配置项：chat_model 为主模型，alt_chat_model 为可选旁路模型
_TENCENT_MODEL_KEYS = ("chat_model", "alt_chat_model")


def tencent_model_name(key: str = "chat_model") -> str:
    """读 tencent 段内的模型名；chat_model 主模型，alt_chat_model 可选旁路模型。

    模型名只来自配置，不在代码里硬编码；未配置时抛带 key 的 RuntimeError。
    注意：TokenHub 上 glm-5.3 / kimi-k3 等模型不支持关闭思考，不能用于路由关思考实例。
    """
    if key not in _TENCENT_MODEL_KEYS:
        raise RuntimeError(
            f"不支持的 tencent 模型配置项 {key!r}，只能是 {' / '.join(_TENCENT_MODEL_KEYS)}")
    name = str((model_conf.get("tencent") or {}).get(key) or "").strip()
    if not name:
        raise RuntimeError(f"config/model.yml 缺少 tencent.{key}，无法构造腾讯云 TokenHub 模型")
    return name


class TencentChatModelFactory(BaseModelFactory):
    """腾讯云 TokenHub OpenAI 兼容端点工厂，供旁路/对比调用按需构造，不进主链路单例。

    默认构造 tencent.chat_model；model_key="alt_chat_model" 可构造可选旁路模型。
    模型名读 config/model.yml 的 tencent 段（chat_model 必填、base_url/api_key_env 可选），
    api_key 本身只走环境变量，缺失时抛带变量名的 RuntimeError 而不是裸 KeyError。
    不在导入期实例化：未配置 TENCENT_API_KEY 的环境 import 本模块不受影响。
    """

    def __init__(self, model_key: str = "chat_model"):
        self.model_key = model_key

    def generator(self) -> Optional[Embeddings | BaseChatModel]:
        return _build_chat_model(tencent_model_name(self.model_key),
                                 **_provider_connection("tencent"))

chat_model = ChatModelFactory().generator()
# 路由域专用实例：同模型同端点，仅调用参数不同（关思考/限长/短超时）；
# RAG、子 Agent 等其他调用继续用 chat_model，行为不变
routing_chat_model = _build_chat_model(
    active_chat_model_name(), routing=True, **_provider_connection(chat_provider()))
embedding_model = EmbeddingsFactory().generator()

# 降级模型：配置留空表示不启用 ModelFallbackMiddleware
_fallback_model_name = str(model_conf.get("fallback_chat_model") or "").strip()
fallback_chat_model = (
    _build_chat_model(_fallback_model_name, **_provider_connection(chat_provider()))
    if _fallback_model_name else None
)