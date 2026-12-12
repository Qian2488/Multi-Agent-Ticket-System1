"""
MCP 工具服务（FR-4：工具以 MCP Server 形式提供，标准 MCP 客户端可调用）

启动方式（项目根目录，必须用 -m 模块方式）：
    python -m agent.tools.mcp_server                      # 默认 stdio，给标准 MCP 客户端
    python -m agent.tools.mcp_server --transport sse       # 网络传输，需先设置 CS_MCP_AUTH_TOKEN
    python -m agent.tools.mcp_server --list                # 打印工具清单，不需要装 MCP SDK
    python -m agent.tools.mcp_server --selftest            # 直接跑只读工具，不启动服务

MCP Inspector 连接（stdio）：
    npx @modelcontextprotocol/inspector python -m agent.tools.mcp_server

信任边界：
- stdio 是本地进程间通道，由启动它的父进程负责授权；本文件把 stdio 视为可信本地入口。
- sse / streamable-http 是网络入口，默认只允许 loopback，且必须显式提供 Bearer 令牌
  （CS_MCP_AUTH_TOKEN 或 --auth-token）。没有令牌直接拒绝启动；启动后所有 HTTP 请求
  （initialize / tools/list / tools/call）都先经过 Bearer 校验，未授权一律 401。
- create_ticket / update_ticket_status / escalate_to_human 会改写工单或伪造用户身份，
  只保留在对话编排层（principal/ticket scope 由编排层注入），不再暴露到 MCP 网络面。

设计要点：
1. 本文件只做 MCP 协议适配。工具实现全部来自 agent/tools/agent_tools.py 的 @tool_guard 薄壳，
   订单域 SQL 在 agent/tools/order_service.py，同一套规则不写三份
2. 复用 tool_guard 的统一信封：MCP 侧返回的就是 {"ok":..., "code":..., "message":..., "data":...}
   的 JSON 字符串，模型与坐席看到同一套错误码，不需要为 MCP 再写一套异常处理（FR-5）
3. confirm_token 不通过 MCP 暴露：写操作令牌必须由对话编排层用
   agent_tools.issue_confirm_token 签发，否则模型可以自己确认自己，违反 FR-19 二次确认
"""

import argparse
import hmac
import json
import os
import sys
from typing import Any

from agent.tools import agent_tools as tools
from agent.tools import order_service
from utils.logger_handler import get_logger

logger = get_logger("agent")

SERVER_NAME = "agent-cs-tools"
SERVER_VERSION = "1.0.0"
AUTH_TOKEN_ENV = "CS_MCP_AUTH_TOKEN"
NETWORK_TRANSPORTS = ("sse", "streamable-http")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

# 这三个工具依赖编排层注入的 principal/ticket scope；放到网络 MCP 面等于给任意
# 客户端修改工单、伪造 user_id/session_id/operator 的能力，必须留在本地编排层。
MCP_EXCLUDED_WRITE_TOOLS = frozenset({"create_ticket", "update_ticket_status", "escalate_to_human"})

INSTRUCTIONS = (
    "企业级多智能体客服平台的订单/物流/预约/工单工具服务。"
    "只读工具可直接调用；改期、退款写工具必须先取得用户明确确认，"
    "confirm_token 由编排层签发，未拿到令牌不要调用写工具。"
    "建单、工单状态变更与转人工只由本地编排层执行，不在本 MCP 服务暴露。"
    "金额、可退件数、物流状态一律以工具返回为准，不要自行推算或改写。"
)

SAMPLE_ORDER_NO = "744510075789487942"  # 库里真实存在的 orders.order_no，仅用于自检


# ==================================================================== MCP SDK 装配
def _load_fastmcp() -> Any:
    """延迟加载 MCP SDK：--list / --selftest 不装依赖也能跑。

    兼容三种发行版，优先用官方 SDK：
    - mcp >= 2：from mcp.server.mcpserver import MCPServer（FastMCP 已改名）
    - mcp 1.x：from mcp.server.fastmcp import FastMCP
    - jlowin/fastmcp：from fastmcp import FastMCP
    """
    try:
        from mcp.server.mcpserver import MCPServer  # 官方 SDK 2.x
        return MCPServer
    except ImportError:
        pass
    try:
        from mcp.server.fastmcp import FastMCP  # 官方 SDK 1.x
        return FastMCP
    except ImportError:
        pass
    try:
        from fastmcp import FastMCP  # FastMCP 2.x
        return FastMCP
    except ImportError as exc:
        raise RuntimeError(
            "未检测到 MCP SDK，请先执行 pip install \"mcp>=2\"（或 pip install fastmcp）"
        ) from exc


def _build_server(fastmcp_cls: Any = None) -> Any:
    """注册全部工具并返回 MCP Server 实例；每次调用都新建，便于测试时拿独立实例。"""
    factory = fastmcp_cls or _load_fastmcp()
    try:
        # 官方 SDK 2.x / FastMCP 2.x 支持 version；1.x 的 Settings 不一定接受
        server = factory(name=SERVER_NAME, version=SERVER_VERSION, instructions=INSTRUCTIONS)
    except TypeError:
        server = factory(name=SERVER_NAME, instructions=INSTRUCTIONS)
    _register_read_tools(server)
    _register_write_tools(server)
    _register_ops_tools(server)
    logger.info("[mcp] 服务已装配 name=%s version=%s", SERVER_NAME, SERVER_VERSION)
    return server


def _register_read_tools(server: Any) -> None:
    @server.tool(name="query_order",
                 description="按订单号查询订单详情：状态、金额、支付方式、收货信息、商品明细。")
    def query_order(order_id: str) -> str:
        """按订单号查询订单详情。

        Args:
            order_id: 业务订单号，例如 744510075789487942
        """
        return tools.query_order(order_id)

    @server.tool(name="query_logistics",
                 description="按物流单号或订单号查询物流状态与节点。二者至少提供一个。")
    def query_logistics(tracking_no: str = "", order_id: str = "") -> str:
        """按物流单号或订单号查询物流状态。

        Args:
            tracking_no: 物流单号，可空，与 order_id 至少提供一个
            order_id: 订单号，可空，与 tracking_no 至少提供一个
        """
        return tools.query_logistics(tracking_no or None, order_id or None)

    @server.tool(name="query_ticket",
                 description="按工单 ID 查询工单详情与全部流转记录。坐席接管时用它拉取完整 trace。")
    def query_ticket(ticket_id: int) -> str:
        """按工单 ID 查询工单详情。

        Args:
            ticket_id: 工单 ID，正整数
        """
        return tools.query_ticket(ticket_id)

    @server.tool(name="list_tickets",
                 description="按用户 ID 列出工单，可按状态过滤。用户问「我的工单处理到哪了」时使用。")
    def list_tickets(user_id: str, status: str = "", limit: int = 10) -> str:
        """按用户列出工单。

        Args:
            user_id: 用户 ID
            status: 工单状态 new/processing/resolved/closed，空表示全部
            limit: 返回条数上限，最大 50
        """
        return tools.list_tickets(user_id, status, limit)

    @server.tool(name="check_refund_eligibility",
                 description="校验订单是否可退款，并返回可退金额与件数。金额由数据库聚合，不要自行计算。")
    def check_refund_eligibility(order_id: str) -> str:
        """校验订单退款资格。

        Args:
            order_id: 业务订单号
        """
        return tools.check_refund_eligibility(order_id)

    @server.tool(name="search_knowledge_base",
                 description="检索商品资料与平台规则知识库，返回带来源编号的片段。政策、参数、流程类问题用它。")
    def search_knowledge_base(query: str, top_k: int = 5, category: str = "") -> str:
        """检索知识库，只做检索不做生成。

        Args:
            query: 检索问题，用用户原话或改写后的问题
            top_k: 返回片段数，1-10
            category: 类目关键词过滤，可空
        """
        return tools.search_knowledge_base(query, top_k, category)

    @server.tool(name="get_current_time",
                 description="获取平台当前时间（Asia/Shanghai）。涉及「今天/明天/本周」时必须先调用。")
    def get_current_time() -> str:
        """获取平台当前时间，禁止自行推算日期。"""
        return tools.get_current_time()


def _register_write_tools(server: Any) -> None:
    @server.tool(name="reschedule_appointment",
                 description="修改预约时间。写操作：必须先取得用户明确确认并拿到 confirm_token。")
    def reschedule_appointment(appointment_id: str, new_time: str, reason: str = "",
                               confirm_token: str = "") -> str:
        """修改预约时间。

        Args:
            appointment_id: 预约编号
            new_time: 新预约时间，严格格式 YYYY-MM-DD HH:mm，不得自行换算
            reason: 改期原因，可空
            confirm_token: 用户确认后由编排层签发的令牌，未确认时不要调用
        """
        return tools.reschedule_appointment(appointment_id, new_time, reason, confirm_token)

    @server.tool(name="submit_refund",
                 description="提交退款申请并自动生成退款工单。资金类不可逆操作，必须先查退款资格并取得用户确认。")
    def submit_refund(order_id: str, reason: str, refund_type: str = "refund_only",
                      confirm_token: str = "") -> str:
        """提交退款申请。

        Args:
            order_id: 业务订单号
            reason: 退款原因，取用户原话
            refund_type: refund_only 仅退款 / return_refund 退货退款
            confirm_token: 用户明确确认后由编排层签发的令牌
        """
        return tools.submit_refund(order_id, reason, refund_type, confirm_token)


def _register_ops_tools(server: Any) -> None:
    @server.tool(name="check_service_health",
                 description="订单域探活：数据库连通性与依赖表是否齐全。MCP 运维专用，不进 Agent 白名单。")
    def check_service_health() -> str:
        """订单域探活，只读，不触碰业务数据。"""
        return json.dumps(order_service.probe(), ensure_ascii=False)


# ==================================================================== 本地运维入口
def tool_catalog() -> list[dict[str, str]]:
    """MCP 实际暴露的工具清单：与网络面同源，避免文档和实现漂移。

    create_ticket / update_ticket_status / escalate_to_human 只在本编排层内部注册，
    因为它们的 user_id/session_id/operator 必须由 principal/ticket scope 注入，
    不能由任意 MCP 客户端自填。这里显式排除，保证 --list 不会误导。
    """
    catalog = [
        {"name": item.name, "kind": "read", "description": item.description}
        for item in tools.READ_TOOLS
    ]
    catalog += [
        {"name": item.name, "kind": "write", "description": item.description}
        for item in tools.WRITE_TOOLS if item.name not in MCP_EXCLUDED_WRITE_TOOLS
    ]
    catalog.append({
        "name": "check_service_health",
        "kind": "ops",
        "description": "订单域探活：数据库连通性与依赖表是否齐全（MCP 独有）",
    })
    return catalog


def _print_catalog() -> None:
    for entry in tool_catalog():
        print(f"[{entry['kind']:5}] {entry['name']}")
        print(f"        {entry['description']}")
    print("\n本地 CLI 自检（--list / --selftest）不启动 MCP 服务，属于本地可信入口。")
    print("stdio 由启动它的父进程授权；sse / streamable-http 必须设置 "
          f"{AUTH_TOKEN_ENV}（或 --auth-token），否则拒绝启动。")
    print("create_ticket / update_ticket_status / escalate_to_human 依赖编排层注入的"
          "principal 与工单 scope，不在 MCP 网络面暴露。")
    print("写工具必需的 confirm_token 不通过 MCP 暴露：由对话编排层调用 "
          "agent_tools.issue_confirm_token 签发一次令牌，再随工具参数传入。")


def _selftest() -> int:
    sample = os.environ.get("SAMPLE_ORDER_NO", SAMPLE_ORDER_NO)
    checks = [
        ("get_current_time", tools.get_current_time()),
        ("query_order", tools.query_order(sample)),
        ("query_logistics", tools.query_logistics(order_id=sample)),
        ("check_refund_eligibility", tools.check_refund_eligibility(sample)),
    ]
    failed = 0
    for name, raw in checks:
        payload = json.loads(raw)
        if not payload.get("ok"):
            failed += 1
        print(f"[{'OK' if payload.get('ok') else 'FAIL'}] {name} "
              f"code={payload.get('code')} latency={payload.get('latency_ms')}ms")
    print(f"\n{len(checks) - failed}/{len(checks)} 通过，信封示例：\n{checks[1][1][:400]}")
    return 0 if failed == 0 else 1


def resolve_auth_token(explicit: str | None = None) -> str:
    """显式参数优先，其次环境变量；空串视为未配置。"""
    return str(explicit or os.environ.get(AUTH_TOKEN_ENV) or "").strip()


def require_network_auth_token(transport: str, explicit: str | None = None) -> str:
    """网络传输没有令牌就拒绝启动：不能再出现匿名控制面。"""
    if transport == "stdio":
        return ""
    token = resolve_auth_token(explicit)
    if not token:
        raise SystemExit(
            f"拒绝启动 {transport}：网络 MCP 必须显式提供 Bearer 令牌，"
            f"请设置环境变量 {AUTH_TOKEN_ENV} 或传 --auth-token。"
        )
    return token


class BearerTokenMiddleware:
    """等价 ASGI 中间件：所有 HTTP 请求先校验 Authorization: Bearer <token>。

    放在 MCP app 最外层，initialize / tools/list / tools/call 以及 SSE 建连
    都会先经过这里；没有令牌或令牌不匹配统一返回 401，不会触达 MCP 处理器。
    """

    def __init__(self, app: Any, token: str) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        headers = {key.lower(): value for key, value in (scope.get("headers") or [])}
        raw = headers.get(b"authorization", b"").decode("latin-1").strip()
        scheme, _, supplied = raw.partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(
                supplied.strip().encode("utf-8"), self.token.encode("utf-8")):
            body = json.dumps({"error": "unauthorized",
                               "error_description": "Bearer token required"}).encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"www-authenticate", b'Bearer realm="mcp"'),
                ],
            })
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


def _server_http_app(server: Any, transport: str, host: str) -> Any:
    """取 SDK 的 SSE / StreamableHTTP ASGI app；不同小版本 host 参数可能不同。"""
    factory_name = "streamable_http_app" if transport == "streamable-http" else "sse_app"
    factory = getattr(server, factory_name, None)
    if factory is None:
        raise SystemExit(
            f"当前 MCP SDK 不支持 {transport} 的 ASGI app（缺少 {factory_name}），"
            "请升级到 mcp>=2 或改用 stdio。"
        )
    try:
        return factory(host=host)
    except TypeError:
        return factory()


def build_network_app(server: Any, transport: str, host: str, auth_token: str) -> Any:
    """构造带 Bearer 校验的网络 MCP app；无令牌时 fail-closed。"""
    token = require_network_auth_token(transport, auth_token)
    app = _server_http_app(server, transport, host)
    return BearerTokenMiddleware(app, token)


def _run(server: Any, transport: str, host: str, port: int, auth_token: str = "") -> None:
    """stdio 保持原样；网络传输一律经 BearerTokenMiddleware 后再交给 uvicorn。"""
    if transport == "stdio":
        server.run(transport="stdio")
        return

    token = require_network_auth_token(transport, auth_token)
    if host not in LOOPBACK_HOSTS:
        logger.warning("[mcp] 网络传输绑定到非 loopback 地址 %s，请确认令牌分发与网络边界", host)
    app = build_network_app(server, transport, host, token)
    import uvicorn

    uvicorn.run(app, host=host, port=port, log_level="info")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m agent.tools.mcp_server",
        description="企业级客服平台 MCP 工具服务（订单/物流/预约/工单/知识库）",
    )
    parser.add_argument("--transport", default="stdio",
                        choices=("stdio", "sse", "streamable-http"),
                        help="传输方式；stdio 给标准 MCP 客户端，sse/streamable-http 给远程客户端")
    parser.add_argument("--host", default="127.0.0.1", help="网络传输监听地址，默认 loopback 127.0.0.1")
    parser.add_argument("--port", type=int, default=8000, help="网络传输监听端口，默认 8000")
    parser.add_argument("--auth-token", default=None,
                        help=f"网络传输 Bearer 令牌；优先使用环境变量 {AUTH_TOKEN_ENV}")
    parser.add_argument("--list", action="store_true", dest="list_tools", help="只打印工具清单")
    parser.add_argument("--selftest", action="store_true", help="只跑只读工具自检，不启动服务")
    args = parser.parse_args(argv)

    if args.list_tools:
        _print_catalog()
        return 0
    if args.selftest:
        return _selftest()

    auth_token = ""
    if args.transport in NETWORK_TRANSPORTS:
        try:
            auth_token = require_network_auth_token(args.transport, args.auth_token)
        except SystemExit as exc:
            print(str(exc), file=sys.stderr)
            return 2

    server = _build_server()
    logger.info("[mcp] 启动 transport=%s host=%s port=%s auth=%s",
                args.transport, args.host, args.port, "bearer" if auth_token else "none")
    _run(server, args.transport, args.host, args.port, auth_token)
    return 0


if __name__ == "__main__":
    sys.exit(main())