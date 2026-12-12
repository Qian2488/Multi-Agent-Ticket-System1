"""统一的 Markdown/HTML 渲染入口：渲染前过滤外部图片。

安全口径（对应安全报告 P2-4 / 修复方案 §4）
    1. 站内相对路径可以渲染；外部域名默认一律不加载，避免坐席台、
       后台等页面把数据库/用户内容里的 ``![](http://evil/x)`` 渲染成
       向第三方发起的请求（存储型 Markdown 外链 / 像素探针）。
    2. 同时覆盖引用式 ``![alt][label]`` + ``[label]: url`` 定义、
       快捷式 ``![alt]``，以及 HTML ``<img srcset="url 1x, ...">``：
       外链定义整行删除，外链候选从 srcset 中剔除。
    3. 确需展示受信图片时，由运维在 ``config/agent.yml`` 的
       ``image_host_whitelist`` 显式列出主机名。
    4. 被剥离的图片保留 alt 文本，避免正文语义丢失。

调用方
    - ``app.py``：``safe_md`` 作为 ``_md`` 复用；
    - ``service_app.py`` / 后台页面：所有数据库与用户内容统一走 ``safe_md``。
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from utils.config_hanlder import agent_conf

# 默认不内置任何图片域名：回环/内网/外部域名都不自动加载。
_ALLOWED_IMAGE_HOSTS: frozenset[str] = frozenset()
# 兼容 app.py 原有名字的公开别名（回归脚本会断言该集合为空）
ALLOWED_IMAGE_HOSTS = _ALLOWED_IMAGE_HOSTS

_MD_IMAGE = re.compile(
    r"!\[(?P<alt>[^\]]*)\]\(\s*(?P<url>[^)\s]+)(?:\s+[\"'][^\"']*[\"'])?\s*\)"
)
# 引用式图片 `![alt][label]` / `![alt][]` 与快捷式 `![alt]`；定义行 `[label]: URL`。
_MD_REF_IMAGE = re.compile(r"!\[(?P<alt>[^\]\n]*)\]\[(?P<label>[^\]\n]*)\]")
_MD_SHORTCUT_IMAGE = re.compile(r"!\[(?P<alt>[^\]\n]*)\](?!\()(?!\[)")
_MD_REF_DEF = re.compile(
    r"^[ \t]{0,3}\[(?P<label>[^\]\n]+)\]:[ \t]*"
    r"(?P<url><[^>\n]*>|[^\s\n]+)"
    r"(?:[ \t]+(?:\"[^\"\n]*\"|'[^'\n]*'|\([^)\n]*\)))?[ \t]*$",
    re.M,
)
_HTML_IMAGE = re.compile(r"<img\b[^>]*>", re.I)
_HTML_SRC = re.compile(
    r"""\s+src\s*=\s*(?P<quote>[\"'])(?P<value>.*?)(?P=quote)""", re.I | re.S
)
_HTML_SRCSET = re.compile(
    r"""\s+srcset\s*=\s*(?P<quote>[\"'])(?P<value>.*?)(?P=quote)""", re.I | re.S
)


def configured_image_hosts() -> set[str]:
    """读取运维显式配置的受信图片主机名（兼容带协议/端口的写法）。"""
    hosts: set[str] = set()
    conf = agent_conf if isinstance(agent_conf, dict) else {}
    for item in conf.get("image_host_whitelist") or []:
        value = str(item or "").strip().lower()
        if not value:
            continue
        parsed = urlsplit(value if "://" in value else f"//{value}")
        host = (parsed.hostname or "").lower()
        if host:
            hosts.add(host)
    return hosts


def image_allowed(url: str, hosts: set[str] | frozenset[str] | None = None) -> bool:
    """只允许站内相对路径与显式白名单主机，外部图片不加载。"""
    allowed = (
        _ALLOWED_IMAGE_HOSTS | configured_image_hosts()
        if hosts is None
        else _ALLOWED_IMAGE_HOSTS | {str(item).lower() for item in hosts}
    )
    parts = urlsplit(str(url or "").strip())
    if not parts.scheme:
        if not parts.netloc:
            return True
        # //host/path 是协议相对 URL，不能当成站内相对路径
        return (parts.hostname or "").lower() in allowed
    if parts.scheme not in ("http", "https"):
        return False
    return (parts.hostname or "").lower() in allowed


def _normalize_label(label: str) -> str:
    """CommonMark 引用标签归一化：去首尾、压缩空白、大小写折叠。"""
    return " ".join(str(label or "").split()).casefold()


def _definition_url(raw: str) -> str:
    value = str(raw or "").strip()
    if value.startswith("<") and value.endswith(">"):
        value = value[1:-1].strip()
    return value


def _filter_srcset(value: str, hosts: set[str] | frozenset[str] | None) -> str:
    """只保留白名单/站内的 srcset 候选（URL 后的 1x/2x 描述符原样保留）。"""
    kept: list[str] = []
    for candidate in str(value or "").split(","):
        candidate = candidate.strip()
        if not candidate:
            continue
        url = candidate.split()[0]
        if image_allowed(url, hosts):
            kept.append(candidate)
    return ", ".join(kept)


def _sanitize_img_tag(tag: str, hosts: set[str] | frozenset[str] | None) -> str:
    """清理单个 <img>：外链 src 删除，srcset 逐项过滤；全外链则整段删除。"""
    src = _HTML_SRC.search(tag)
    src_allowed = not src or image_allowed(src.group("value"), hosts)
    srcset = _HTML_SRCSET.search(tag)
    kept_srcset = _filter_srcset(srcset.group("value"), hosts) if srcset else ""

    # 没有任何可用来源（src 外链/缺失且 srcset 全被过滤）时整段删除。
    if not src_allowed and not kept_srcset:
        return ""
    if srcset and not kept_srcset and not src:
        return ""

    result = tag
    if srcset:
        if kept_srcset:
            # 正则吃掉了属性前的空白，替换时必须补回，避免拼成 <imgsrcset=...>
            result = _HTML_SRCSET.sub(
                lambda _match: f' srcset="{kept_srcset}"', result, count=1
            )
        else:
            result = _HTML_SRCSET.sub("", result, count=1)
    if not src_allowed:
        result = _HTML_SRC.sub("", result, count=1)
    return result


def strip_external_images(
    text: str, hosts: set[str] | frozenset[str] | None = None
) -> str:
    """Markdown 渲染前过滤外部图片：保留 alt 文本，避免向第三方发请求。

    覆盖三种写法：
        1. 内联 ``![alt](url)``；
        2. 引用式 ``![alt][label]`` / ``![alt][]`` / 快捷式 ``![alt]``
           及其定义 ``[label]: url``（外链定义整行删除）；
        3. HTML ``<img src=...>`` 与 ``<img srcset="url 1x, ...">``。
    """
    text = str(text or "")

    # 先收集定义：CommonMark 同名定义以第一个为准。
    definitions: dict[str, tuple[str, bool]] = {}
    for match in _MD_REF_DEF.finditer(text):
        label = _normalize_label(match.group("label"))
        url = _definition_url(match.group("url"))
        definitions.setdefault(label, (url, image_allowed(url, hosts)))

    def _reference_repl(match: re.Match) -> str:
        alt = match.group("alt")
        label = _normalize_label(match.group("label") or alt)
        info = definitions.get(label)
        if info is None or info[1]:
            return match.group(0)
        return alt

    def _shortcut_repl(match: re.Match) -> str:
        alt = match.group("alt")
        info = definitions.get(_normalize_label(alt))
        if info is None or info[1]:
            return match.group(0)
        return alt

    def _definition_repl(match: re.Match) -> str:
        url = _definition_url(match.group("url"))
        return "" if image_allowed(url, hosts) is False else match.group(0)

    def _md_repl(match: re.Match) -> str:
        return (
            match.group(0)
            if image_allowed(match.group("url"), hosts)
            else match.group("alt")
        )

    def _html_repl(match: re.Match) -> str:
        return _sanitize_img_tag(match.group(0), hosts)

    # 顺序：引用式图片先替换，再删除外链定义，最后处理内联/HTML。
    text = _MD_REF_IMAGE.sub(_reference_repl, text)
    text = _MD_SHORTCUT_IMAGE.sub(_shortcut_repl, text)
    text = _MD_REF_DEF.sub(_definition_repl, text)
    text = _MD_IMAGE.sub(_md_repl, text)
    return _HTML_IMAGE.sub(_html_repl, text)


def safe_md(text: str, hosts: set[str] | frozenset[str] | None = None) -> str:
    """Markdown 渲染唯一入口：先过滤外部图片域名，再把换行转成硬换行。"""
    text = strip_external_images(str(text or "").replace("\r\n", "\n"), hosts)
    if "```" in text or "|---" in text:
        return text
    return text.replace("\n", "  \n")
