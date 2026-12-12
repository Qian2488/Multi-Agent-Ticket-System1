"""演示脚本：三个核心场景在已启动的 Docker 栈上跑通。

场景
    1. 查订单 + 物流：订单 744510075789487942 → ORDER_QUERY，
       query_order / query_logistics 均成功，答复含金额、签收时间、承运商。
    2. 知识库引用：「七天无理由退货的时限是多久」→ KB_QA，
       答复带 [SN] 引用，响应 sources 非空。
    3. 退款确认：申请退款 → pending_confirm.token → /api/conversation/confirm
       → submit_refund 成功，输出退款单号与工单号。

用法（在仓库根目录，Docker 栈已启动）
    python scripts/demo.py
    python scripts/demo.py --only 1,2
    python scripts/demo.py --base http://127.0.0.1:8000 --project cs-agent
    python scripts/demo.py --token 0123456789abcdef0123456789abcdef --no-reset

令牌
    默认用 `docker compose -p cs-agent exec api python -c ...` 走与 Streamlit 登录相同的
    代码签发 12 小时演示令牌；也可以用 --token 传入已有 customer 短码，此时不依赖 docker。

可复跑
    退款是写操作，同一演示订单只允许一笔处理中的退款。脚本默认在场景 3 前清理
    「演示用户 1001 + 演示订单 744510075789487942」的 pending/approved 退款，以及这些
    退款自动生成的 new 状态 REFUND 工单；只动演示数据，--no-reset 可关闭。
    除上述演示复位与退款确认外，脚本不调用任何其他写接口。

退出码
    0 三个场景全部通过；1 有场景断言失败；2 前置条件不满足（栈未就绪 / 取令牌失败）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid

DEMO_ORDER = "744510075789487942"
DEMO_USER_PK = 1001
QUESTION_ORDER = "帮我查一下订单 744510075789487942 的金额、签收时间和承运商，顺便看看物流到哪了"
QUESTION_KB = "七天无理由退货的时限是多久"
QUESTION_REFUND = "我要退款，订单 744510075789487942"
DEFAULT_BASE = "http://127.0.0.1:8000"
DEFAULT_PROJECT = "cs-agent"

TOKEN_RE = re.compile(r"CS_DEMO_TOKEN=([0-9a-f]{32})")
CITATION_RE = re.compile(r"\[S\d+\]")
REFUND_NO_RE = re.compile(r"\bRF\d{8,}[0-9A-F]*\b")
TICKET_NO_RE = re.compile(r"\bTK\d{8,}[0-9A-F]*\b")

RESET_SQL = f"""
DELETE te FROM ticket_events te
 JOIN tickets t ON t.ticket_id = te.ticket_id
 WHERE t.related_order_id = '{DEMO_ORDER}' AND t.intent = 'REFUND' AND t.status = 'new';
DELETE FROM tickets
 WHERE related_order_id = '{DEMO_ORDER}' AND intent = 'REFUND' AND status = 'new';
DELETE FROM refunds
 WHERE order_no = '{DEMO_ORDER}' AND user_id = {DEMO_USER_PK}
   AND status IN ('pending', 'approved');
"""


class DemoError(RuntimeError):
    """演示前置条件或接口调用失败。"""


def _say(text: str = "") -> None:
    print(text, flush=True)


def _short(text: str, limit: int = 320) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


class Api:
    """最小 HTTP 客户端：只用标准库，便于在宿主机直接运行。"""

    def __init__(self, base: str, token: str) -> None:
        self.base = base.rstrip("/")
        self.token = token

    def _request(self, method: str, path: str, payload: dict | None = None,
                 *, auth: bool = True, timeout: int = 200) -> tuple[int, dict]:
        data = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"}
        if auth:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(self.base + path, data=data, method=method,
                                         headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read().decode("utf-8", errors="replace")
                return response.status, json.loads(body) if body else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(body) if body else {}
            except ValueError:
                parsed = {"raw": body}
            return exc.code, parsed

    def get(self, path: str, *, auth: bool = False) -> tuple[int, dict]:
        return self._request("GET", path, auth=auth)

    def post(self, path: str, payload: dict) -> tuple[int, dict]:
        return self._request("POST", path, payload)


def _compose(project: str, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    command = ["docker", "compose", "-p", project, *args]
    return subprocess.run(command, input=stdin, text=True, encoding="utf-8",
                          errors="replace", capture_output=True, check=False)


def docker_token(project: str) -> str:
    """用与 Streamlit 登录相同的代码，在 api 容器里签发演示令牌。"""
    if not shutil.which("docker"):
        raise DemoError("未找到 docker 命令；请先启动 Docker 栈，或用 --token 传入演示令牌")
    code = (
        "import os; "
        "from utils.auth import authenticate; "
        "from utils.session_store import SessionStore; "
        "p = authenticate('demo', os.environ['CS_DEMO_PASSWORD']); "
        "print('CS_DEMO_TOKEN=' + SessionStore().start_session(p.user_id, p.account, p.role))"
    )
    result = _compose(project, "exec", "-T", "api", "python", "-c", code)
    match = TOKEN_RE.search(result.stdout or "")
    if not match:
        detail = (result.stderr or result.stdout or "").strip()
        raise DemoError("演示令牌签发失败：\n" + detail[-1200:])
    return match.group(1)


def reset_demo_refund(project: str) -> None:
    """清理演示订单上一次演示留下的退款与 new 状态工单，保证可复跑。"""
    if not shutil.which("docker"):
        raise DemoError("--no-reset 之外需要 docker 清理演示退款；请启动 Docker 栈或加 --no-reset")
    result = _compose(
        project, "exec", "-T", "mysql", "sh", "-c",
        'mysql -N -B -uroot -p"$MYSQL_ROOT_PASSWORD" agent_cs_shop',
        stdin=RESET_SQL,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise DemoError("演示退款复位失败：\n" + detail[-1200:])
    _say(f"[reset] 已清理演示订单 {DEMO_ORDER} 的未结退款与 new 状态 REFUND 工单")


def check_health(api: Api) -> None:
    status, live = api.get("/api/health/live")
    if status != 200 or live.get("status") != "alive":
        raise DemoError(f"API 未存活：{status} {live}")
    _say(f"[health] live ok, uptime_s={live.get('uptime_s')}")

    status, ready = api.get("/api/health/ready")
    if status != 200:
        dependencies = (ready.get("detail") or {}).get("dependencies") or {}
        raise DemoError(f"API 未就绪：HTTP {status} {ready.get('code')} {dependencies}")
    dependencies = ready.get("dependencies") or {}
    _say("[health] ready ok, dependencies="
         + json.dumps(dependencies, ensure_ascii=False, sort_keys=True))


def _tool_lines(calls: list[dict]) -> list[str]:
    lines = []
    for call in calls or []:
        args = call.get("args") or {}
        lines.append(
            f"      - {call.get('tool')} ok={call.get('ok')} code={call.get('code')} "
            f"latency_ms={call.get('latency_ms')} args={json.dumps(args, ensure_ascii=False)}"
        )
    return lines


def _show_turn(title: str, response: dict) -> None:
    _say(f"  {title}")
    _say(f"    intent={response.get('intent')} route_source={response.get('route_source')} "
         f"confidence={response.get('confidence')} elapsed_ms={response.get('elapsed_ms')}")
    _say(f"    answer: {_short(response.get('answer'))}")
    calls = response.get("tool_calls") or []
    _say(f"    tool_calls ({len(calls)}):")
    for line in _tool_lines(calls):
        _say(line)
    if response.get("sources"):
        _say(f"    sources: {_short(response.get('sources'), 200)}")
    if response.get("pending_confirm"):
        pending = response["pending_confirm"]
        _say("    pending_confirm: "
             + json.dumps({"action": pending.get("action"), "token": pending.get("token"),
                           "args": pending.get("args")}, ensure_ascii=False))
    if response.get("handoff"):
        _say("    handoff: " + json.dumps(response["handoff"], ensure_ascii=False))


def _new_ids(tag: str) -> tuple[str, str]:
    suffix = uuid.uuid4().hex[:10]
    return f"DEMO-{tag}-{suffix}", f"demo-{tag}-{suffix}"


def _tool_ok(response: dict, name: str) -> bool:
    return any(call.get("tool") == name and call.get("ok") for call in response.get("tool_calls") or [])


def scenario_order(api: Api) -> list[tuple[str, bool, str]]:
    _say("\n=== 场景 1：查订单 + 物流 ===")
    session_id, client_msg_id = _new_ids("ORDER")
    _say(f"question: {QUESTION_ORDER}")
    _say(f"session_id: {session_id}")

    status, response = api.post("/api/conversation", {
        "question": QUESTION_ORDER,
        "session_id": session_id,
        "client_msg_id": client_msg_id,
    })
    if status != 200 or response.get("code") != "OK":
        _say(f"  HTTP {status}: {json.dumps(response, ensure_ascii=False)}")
        return [("接口成功", False, f"HTTP {status} {response.get('code')}")]
    _show_turn("第 1 轮", response)

    combined = dict(response)
    combined["tool_calls"] = list(response.get("tool_calls") or [])
    answer = str(response.get("answer") or "")

    # 模型偶尔只调一个查询工具：同一会话补一问，把缺失的事实补齐，演示仍可复现
    need_tools = not (_tool_ok(response, "query_order") and _tool_ok(response, "query_logistics"))
    missing_fact = not ("288" in answer and "顺丰" in answer and "签收" in answer
                        and re.search(r"\d{4}[-年]\d{1,2}[-月]\d{1,2}", answer))
    if need_tools or missing_fact:
        followup = "再帮我确认一下这个订单的实付金额、物流签收时间和承运商"
        _say(f"followup question: {followup}")
        status, extra = api.post("/api/conversation", {
            "question": followup,
            "session_id": session_id,
            "client_msg_id": client_msg_id + "-f",
        })
        if status == 200 and extra.get("code") == "OK":
            _show_turn("补充轮", extra)
            combined["tool_calls"].extend(extra.get("tool_calls") or [])
            answer += "\n" + str(extra.get("answer") or "")
        else:
            _say(f"  补充轮失败 HTTP {status}: {json.dumps(extra, ensure_ascii=False)}")

    return [
        ("intent=ORDER_QUERY", response.get("intent") == "ORDER_QUERY",
         f"实际 {response.get('intent')}"),
        ("query_order ok", _tool_ok(combined, "query_order"), "未看到成功的 query_order"),
        ("query_logistics ok", _tool_ok(combined, "query_logistics"), "未看到成功的 query_logistics"),
        ("答案含金额 288", "288" in answer, _short(answer)),
        ("答案含承运商 顺丰", "顺丰" in answer, _short(answer)),
        ("答案含签收时间", bool(re.search(r"签收", answer)
                             and re.search(r"\d{4}[-年]\d{1,2}[-月]\d{1,2}", answer)),
         _short(answer)),
    ]


def scenario_kb(api: Api) -> list[tuple[str, bool, str]]:
    _say("\n=== 场景 2：知识库引用 ===")
    session_id, client_msg_id = _new_ids("KB")
    _say(f"question: {QUESTION_KB}")
    _say(f"session_id: {session_id}")

    status, response = api.post("/api/conversation", {
        "question": QUESTION_KB,
        "session_id": session_id,
        "client_msg_id": client_msg_id,
    })
    if status != 200 or response.get("code") != "OK":
        _say(f"  HTTP {status}: {json.dumps(response, ensure_ascii=False)}")
        return [("接口成功", False, f"HTTP {status} {response.get('code')}")]
    _show_turn("第 1 轮", response)

    answer = str(response.get("answer") or "")
    sources = str(response.get("sources") or "")
    return [
        ("intent=KB_QA", response.get("intent") == "KB_QA", f"实际 {response.get('intent')}"),
        ("答案带 [SN] 引用", bool(CITATION_RE.search(answer)), _short(answer)),
        ("sources 非空", bool(CITATION_RE.search(sources)), _short(sources, 200)),
        ("search_knowledge_base ok", _tool_ok(response, "search_knowledge_base"),
         "未看到成功的 search_knowledge_base"),
    ]


def scenario_refund(api: Api) -> list[tuple[str, bool, str]]:
    _say("\n=== 场景 3：退款确认 ===")
    session_id, client_msg_id = _new_ids("REFUND")
    _say(f"question: {QUESTION_REFUND}")
    _say(f"session_id: {session_id}")

    status, response = api.post("/api/conversation", {
        "question": QUESTION_REFUND,
        "session_id": session_id,
        "client_msg_id": client_msg_id,
    })
    if status != 200 or response.get("code") != "OK":
        _say(f"  HTTP {status}: {json.dumps(response, ensure_ascii=False)}")
        return [("接口成功", False, f"HTTP {status} {response.get('code')}")]
    _show_turn("第 1 轮（申请退款）", response)

    pending = response.get("pending_confirm") or {}
    token = str(pending.get("token") or "")
    checks: list[tuple[str, bool, str]] = [
        ("intent=REFUND", response.get("intent") == "REFUND", f"实际 {response.get('intent')}"),
        ("pending_confirm 为 submit_refund",
         pending.get("action") == "submit_refund", json.dumps(pending, ensure_ascii=False)),
        ("签发 32 位确认令牌", bool(re.fullmatch(r"[0-9a-f]{32}", token)), f"token={token!r}"),
    ]
    if not token:
        return checks

    _say(f"confirm: POST /api/conversation/confirm token={token}")
    status, confirmed = api.post("/api/conversation/confirm", {
        "session_id": session_id,
        "confirm_token": token,
        "client_msg_id": client_msg_id + "-c",
    })
    if status != 200 or confirmed.get("code") != "OK":
        _say(f"  HTTP {status}: {json.dumps(confirmed, ensure_ascii=False)}")
        checks.append(("确认接口成功", False, f"HTTP {status} {confirmed.get('code')}"))
        return checks
    _show_turn("第 2 轮（确认退款）", confirmed)

    answer = str(confirmed.get("answer") or "")
    refund_match = REFUND_NO_RE.search(answer)
    ticket_match = TICKET_NO_RE.search(answer)
    checks.extend([
        ("submit_refund ok", _tool_ok(confirmed, "submit_refund"), "未看到成功的 submit_refund"),
        ("输出退款单号 RF…", bool(refund_match), refund_match.group(0) if refund_match else _short(answer)),
        ("输出工单号 TK…", bool(ticket_match), ticket_match.group(0) if ticket_match else _short(answer)),
        ("pending_confirm 已消费", not confirmed.get("pending_confirm"),
         json.dumps(confirmed.get("pending_confirm"), ensure_ascii=False)),
    ])
    return checks


def _print_checks(checks: list[tuple[str, bool, str]]) -> bool:
    _say("  断言:")
    passed = True
    for label, ok, detail in checks:
        passed = passed and ok
        _say(f"    [{'PASS' if ok else 'FAIL'}] {label}" + ("" if ok else f" —— {_short(detail, 180)}"))
    return passed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="三个核心场景的 Docker 栈演示脚本（幂等可复跑）")
    parser.add_argument("--base", default=os.environ.get("CS_DEMO_BASE", DEFAULT_BASE),
                        help=f"API 地址，默认 {DEFAULT_BASE}")
    parser.add_argument("--project", default=DEFAULT_PROJECT,
                        help=f"docker compose 项目名，默认 {DEFAULT_PROJECT}")
    parser.add_argument("--token", default=os.environ.get("CS_DEMO_TOKEN", ""),
                        help="已有 customer 令牌；不传则用 docker compose exec 签发")
    parser.add_argument("--only", default="1,2,3",
                        help="只跑指定场景，逗号分隔，默认 1,2,3")
    parser.add_argument("--no-reset", action="store_true",
                        help="不清理演示订单的历史退款（第二次跑场景 3 会失败）")
    args = parser.parse_args(argv)

    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass

    selected = {item.strip() for item in args.only.split(",") if item.strip()}
    unknown = selected - {"1", "2", "3"}
    if unknown:
        _say(f"未知场景：{','.join(sorted(unknown))}（可选 1/2/3）")
        return 2

    started = time.time()
    try:
        token = (args.token or "").strip()
        if token and not re.fullmatch(r"[0-9a-f]{32}", token):
            raise DemoError("--token 必须是 32 位小写十六进制 customer 短码")
        if not token:
            _say(f"[token] 通过 docker compose -p {args.project} exec api 签发演示令牌…")
            token = docker_token(args.project)
        _say(f"[token] customer 令牌已就绪：{token[:6]}…{token[-4:]}")

        api = Api(args.base, token)
        check_health(api)

        if "3" in selected and not args.no_reset:
            reset_demo_refund(args.project)
    except DemoError as exc:
        _say(f"[error] {exc}")
        return 2

    results: list[tuple[str, bool]] = []
    scenario_map = [
        ("1", "场景 1 查订单 + 物流", scenario_order),
        ("2", "场景 2 知识库引用", scenario_kb),
        ("3", "场景 3 退款确认", scenario_refund),
    ]
    for key, name, runner in scenario_map:
        if key not in selected:
            continue
        try:
            checks = runner(api)
            ok = _print_checks(checks)
        except (DemoError, urllib.error.URLError, TimeoutError, OSError) as exc:
            _say(f"  [FAIL] 场景执行异常：{exc}")
            ok = False
        results.append((name, ok))

    _say("\n==== 演示结果 ====")
    for name, ok in results:
        _say(f"  {name}: {'PASS' if ok else 'FAIL'}")
    _say(f"  用时 {time.time() - started:.1f}s")
    return 0 if all(ok for _, ok in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
