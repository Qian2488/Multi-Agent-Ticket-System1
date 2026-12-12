# 对话服务 API

本文描述当前代码基线的 FastAPI 对话服务接口契约，面向前端、联调和运维。
所有路径、字段、状态码、默认值都以当前代码与运行中的 OpenAPI 为准。

| 来源 | 位置 |
| --- | --- |
| 应用装配与 OpenAPI 元数据 | `api/main.py` |
| 请求 / 响应模型 | `api/schemas.py` |
| 路由 | `api/routers/*.py` |
| 统一错误码 | `api/errors.py` |
| 鉴权与角色 | `api/deps.py`、`utils/auth.py`、`utils/session_store.py` |
| 业务会话 | `utils/conversation_store.py` |
| 确认令牌 | `agent/tools/agent_tools.py`、`utils/token_store.py` |
| 运行配置 | `config/api.yml`、`config/agent.yml`、`config/auth.yml` |

在 `CS_API_DOCS=1` 时，运行中的服务提供 `/docs`（Swagger UI）与 `/openapi.json`；Redoc 已关闭。
`/openapi.json` 已包含鉴权 scheme、各接口 summary/description、请求与响应示例。
若本文与 OpenAPI 不一致，以代码与运行中的 `/openapi.json` 为准。

## 1. 基础信息

| 项 | 值 |
| --- | --- |
| 默认监听 | `http://127.0.0.1:8000`（`config/api.yml` 的 `server.host` / `server.port`） |
| 部署内地址 | Docker 下前端使用 `CS_API_BASE_URL=http://api:8000` |
| 数据格式 | 请求与响应均为 JSON，`Content-Type: application/json` |
| 版本 | `1.0.0` |
| OpenAPI | `GET /openapi.json`、`GET /docs` |
| 追踪头 | 请求可带 `X-Trace-Id`，缺省由服务端生成；所有响应都会回写 `X-Trace-Id` |
| 时区 / 时间格式 | 数据库时间字符串，形如 `2026-11-24 09:05:00` |

服务默认只绑本机。生产环境必须经反向代理、TLS 和来源限制，不要直接暴露 8000 端口。

## 2. 鉴权

### 2.1 登录与令牌来源

**本项目 没有独立的登录 HTTP 接口**（没有 `/api/auth/login`）。登录由 Streamlit 前端完成：

1. 用户在用户端 `app.py` 提交账号 / 口令；
2. `utils.auth.authenticate()` 校验 `config/auth.yml` 中的账号，并用 `agents` 表的角色 /
   启用状态覆盖配置；
3. `utils.session_store.SessionStore.start_session()` 生成 **32 位十六进制（128 bit）**
   随机会话短码，写入 MySQL `user_sessions`，有效期 **12 小时**（`config/auth.yml` 的
   `session.ttl_hours`）；
4. 前端把短码放在 URL 参数 `?s=<token>`，调用 API 时改为
   `Authorization: Bearer <token>`；
5. 注销时删除 `user_sessions` 对应行，令牌立即失效。

因此，对话服务只认 `user_sessions` 中的短码，不认 `user_id`、`agent_id`、`?user=` 等
URL 参数，也不签发 JWT。

### 2.2 Bearer 头

```http
Authorization: Bearer <会话短码>
```

- 令牌格式：32 位小写十六进制；不符合格式、已过期、已注销或不存在，统一
  `401 UNAUTHENTICATED`，并带 `WWW-Authenticate: Bearer`。
- 角色来源：`user_sessions.role`，取值 `customer / agent / supervisor / admin`。
- 业务接口（对话、确认、会话管理）只允许 `customer`；坐席侧角色调用返回
  `403 FORBIDDEN`。
- 指标接口只允许 `agent / supervisor / admin`；业务用户调用返回 `403 FORBIDDEN`。
- `user_sessions` 查询失败（MySQL 不可用）返回 `503 DEPENDENCY_UNAVAILABLE`，
  不会误报成“令牌无效”。

### 2.3 本地获取一个可执行令牌

以下脚本仅用于本机联调：它复用与 Streamlit 登录相同的代码与表。需要本机 MySQL 已按
`docs/RUNBOOK.md` 初始化，并在仓库根目录执行。

```powershell
# PowerShell：使用演示账号 demo，先设置本机口令（无内置默认值）
$env:CS_DEMO_PASSWORD = "<本机演示口令>"
$Token = python -c "import os; from utils.auth import authenticate; from utils.session_store import SessionStore; p = authenticate('demo', os.environ['CS_DEMO_PASSWORD']); print(SessionStore().start_session(p.user_id, p.account, p.role))"
$Token
```

```bash
# bash / WSL / Git Bash：同样的逻辑
export CS_DEMO_PASSWORD='<本机演示口令>'
TOKEN=$(python -c "import os; from utils.auth import authenticate; from utils.session_store import SessionStore; p = authenticate('demo', os.environ['CS_DEMO_PASSWORD']); print(SessionStore().start_session(p.user_id, p.account, p.role))")
echo "$TOKEN"
```

生产环境不要用脚本代签令牌；口令只通过 `CS_DEMO_PASSWORD` 等环境变量注入。
`config/auth.yml` 不保存默认口令，环境变量缺失或为空时登录 fail closed。

## 3. 通用约定

### 3.1 成功与业务结果

- 成功统一返回 `200`，业务体带 `code: "OK"`。
- **转人工、待确认、退款资格不足等属于业务结果，不是 HTTP 错误**：仍是 `200`，通过
  `handoff`、`pending_confirm`、`answer` 表达。
- 只有鉴权、参数、限流、依赖不可用、编排超时 / 异常才是 4xx / 5xx。

### 3.2 错误体

所有 4xx / 5xx（包括 422）都返回同一结构：

```json
{
  "code": "PARAM_INVALID",
  "message": "请求参数不合法",
  "detail": [
    {"loc": ["body", "session_id"], "msg": "String should match pattern ...", "type": "string_pattern_mismatch"}
  ],
  "trace_id": "4d5e6f7a8b9c0d1e"
}
```

- `trace_id` 与响应头 `X-Trace-Id` 相同，用于对日志。
- 422 的 `detail` 只保留 `loc / msg / type`，不回显用户输入。
- 5xx 的 `message` 是固定话术，`detail` 只放白名单字段（依赖名、异常类名、失败依赖列表），
  不返回异常原文、SQL、连接串或口令。

### 3.3 请求约束

| 字段 | 约束 | 位置 |
| --- | --- | --- |
| `question` | 1 ~ 2000 字符，服务端 `strip()` 后不能为空 | 对话 / 确认 |
| `session_id` | 正则 `^[A-Za-z0-9_-]{8,64}$` | 对话 / 会话 |
| `history` | 最多 40 轮；每轮 `role ∈ user/assistant`，`content` 1 ~ 4000 字符 | 对话 |
| `memory` | 最多 4000 字符 | 对话 |
| `client_msg_id` | 最多 64 字符；同一会话内用于消息去重 | 对话 / 确认 |
| `confirm_token` | 正则 `^[0-9a-f]{32}$` | 对话 / 确认 |
| `user_id` | 最多 64 字符，仅与登录态做一致性校验 | 对话 |
| `ttl_hours` | 1 ~ 168 | 创建会话 |
| 未知字段 | `extra="forbid"`，直接 422 | 所有请求体 |

请求模型不接受 `recursion_limit` 等内部参数；塞进来会 422，而不是被静默忽略。

### 3.4 限流

- 默认 **60 次 / 分钟 / 登录用户**（`config/api.yml` 的 `rate_limit.rpm`，
  环境变量 `CS_API_RPM` 可覆盖）。
- 限流是**进程内滑动窗口**，按 `principal.user_id` 计数；多 worker 部署时每个 worker
  各限一份，实际总配额约为 `rpm × worker 数`，需要严格一致时应换 Redis 计数器。
- 触发限流返回 `429 RATE_LIMITED`，`detail` 为 `{"limit": 60, "window_s": 60}`，
  响应头带 `Retry-After`（秒）。
- 计入限流的入口：`POST /api/conversation`、`POST /api/conversation/confirm`、
  `POST /api/session`。会话查询 / 关闭和健康、指标接口不计入。

### 3.5 编排超时

`orchestration.timeout_s` 默认 **180 秒**。超时只结束 HTTP 等待并返回
`504 ORCHESTRATION_TIMEOUT`，图内已经启动的工具可能继续执行并落库。前端提示应引导用户
刷新会话消息确认结果，不能提示“未提交”。

## 4. 接口总览

| 方法 | 路径 | 鉴权 | 限流 | 用途 |
| --- | --- | --- | --- | --- |
| POST | `/api/conversation` | customer | 是 | 一轮对话，唯一编排入口 |
| POST | `/api/conversation/confirm` | customer | 是 | 用一次性令牌确认退款 / 改期等写操作 |
| POST | `/api/session` | customer | 是 | 创建 / 登记业务会话，可选开场白 |
| GET | `/api/session/{session_id}` | customer | 否 | 查询本人会话 |
| DELETE | `/api/session/{session_id}` | customer | 否 | 关闭会话（保留消息审计） |
| GET | `/api/health/live` | 无 | 否 | 存活探针，不探依赖 |
| GET | `/api/health/ready` | 无 | 否 | 就绪探针，关键依赖全通过才 200 |
| GET | `/api/health?deep=true` | 无 | 否 | 依赖汇总，`deep=true` 强制重探 |
| GET | `/api/metrics?format=json` | agent / supervisor / admin | 否 | 进程内运行时指标 |

`session_messages` 不是 HTTP 端点，而是消息落库表；其契约见第 7 节。
转人工 / 工单在 本项目 也没有独立 HTTP 端点，见第 8 节。

### 4.1 示例变量

后文示例复用以下变量，请先替换成自己的服务地址与真实令牌：

```bash
BASE=http://127.0.0.1:8000
TOKEN=0123456789abcdef0123456789abcdef        # customer 的 user_sessions 短码
STAFF_TOKEN=abcdef0123456789abcdef0123456789  # agent/supervisor/admin 的短码
SESSION_ID=S6B1F0C2D9A84E7F3B5C1D0A9E8F7B6C
```

```powershell
$Base = "http://127.0.0.1:8000"
$Token = "0123456789abcdef0123456789abcdef"
$StaffToken = "abcdef0123456789abcdef0123456789"
$SessionId = "S6B1F0C2D9A84E7F3B5C1D0A9E8F7B6C"
```

## 5. 对话接口

### 5.1 `POST /api/conversation`

请求体（`ConversationRequest`）：

| 字段 | 类型 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| `question` | string | 是 | — | 本轮用户提问，1 ~ 2000 字符 |
| `session_id` | string | 是 | — | 业务会话号，8 ~ 64 位字母数字 / `-` / `_` |
| `history` | array | 否 | `null` | 显式历史；不传则服务端从数据库回捞最近 `history_limit`（20）条 |
| `user_id` | string | 否 | `null` | 仅与登录态一致性校验；不一致返回 403 |
| `confirm_token` | string | 否 | `null` | 待确认动作令牌，32 位十六进制 |
| `memory` | string | 否 | `null` | 额外记忆文本 |
| `client_msg_id` | string | 否 | `null` | 客户端幂等号；不传则服务端生成 UUID hex |
| `persist` | boolean | 否 | `true` | `false` 时不写 `session_messages`（联调 / 压测） |

`history` 元素：

```json
{"role": "user", "content": "订单 744510075789487942"}
```

响应体（`ConversationResponse`）：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `code` | string | 成功为 `OK` |
| `trace_id` | string | 本次请求追踪号 |
| `session_id` | string | 回显业务会话号 |
| `answer` | string | AI 答复 |
| `intent` | string | 主意图，如 `ORDER_QUERY` / `REFUND` |
| `secondary_intents` | array | 多意图时的次意图 |
| `confidence` | number | 路由置信度（0 ~ 1） |
| `route_source` | string | 命中的路由层：`rule` / `vector` / `decision` / `llm` / `legacy` |
| `completed` | array | 本轮完成的子任务 |
| `sources` | string / any | RAG 来源清单；非知识问答通常为空串 |
| `handoff` | object | 转人工结果；为空对象表示未转人工 |
| `pending_confirm` | object | 待确认动作；见第 6 节 |
| `tool_calls` | array | 工具调用摘要，如 `{"tool":"query_order","ok":true,"code":"OK","latency_ms":12.4}` |
| `elapsed_ms` | integer | 服务端处理耗时（毫秒） |
| `persisted` | boolean | 用户消息与 AI 答复是否都成功落库 |
| `user_client_msg_id` | string | 实际使用的用户消息幂等号 |
| `answer_client_msg_id` | string | AI 答复的幂等号；无答复时为空 |

服务端行为：

1. 校验 Bearer 与 `user_id` 一致性（不一致 403）；
2. 校验业务会话：不存在且 `session.auto_create=true` 时自动登记并归属首个调用者；
   不属于当前用户统一 `404 SESSION_NOT_FOUND`；已关闭 `409 SESSION_CLOSED`；
   已过期 `410 SESSION_EXPIRED`；
3. 先读历史快照，再写用户消息，最后调用 `agent.agent.ask_async`；
4. 编排层未初始化返回 `503 DEPENDENCY_UNAVAILABLE`；超时 `504`；其他编排异常 `500`；
5. 落库失败只把 `persisted` 置为 `false` 并告警，不阻断答复。

示例（bash / Git Bash / WSL）：

```bash
BASE=http://127.0.0.1:8000
TOKEN=0123456789abcdef0123456789abcdef       # 替换成 user_sessions 中的真实短码
SESSION_ID=S6B1F0C2D9A84E7F3B5C1D0A9E8F7B6C

curl -sS -X POST "$BASE/api/conversation" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -H "X-Trace-Id: demo-conversation-1" \
  -d '{
    "question": "where is my order 744510075789487942",
    "session_id": "S6B1F0C2D9A84E7F3B5C1D0A9E8F7B6C",
    "client_msg_id": "web-0001",
    "persist": true
  }'
```

示例（PowerShell，使用 `curl.exe`）：

```powershell
$Base = "http://127.0.0.1:8000"
$Token = "0123456789abcdef0123456789abcdef"
$SessionId = "S6B1F0C2D9A84E7F3B5C1D0A9E8F7B6C"

curl.exe -sS -X POST "$Base/api/conversation" `
  -H "Authorization: Bearer $Token" `
  -H "Content-Type: application/json" `
  -H "X-Trace-Id: demo-conversation-1" `
  -d "{\"question\":\"where is my order 744510075789487942\",\"session_id\":\"$SessionId\",\"client_msg_id\":\"web-0001\",\"persist\":true}"
```

示例（PowerShell，`Invoke-RestMethod`，中文请求体按 UTF-8 发送）：

```powershell
$Base = "http://127.0.0.1:8000"
$Token = "0123456789abcdef0123456789abcdef"
$SessionId = "S6B1F0C2D9A84E7F3B5C1D0A9E8F7B6C"

$payload = @{
    question      = "帮我查一下订单 744510075789487942 到哪了"
    session_id    = $SessionId
    client_msg_id = [guid]::NewGuid().ToString("N")
    persist       = $true
} | ConvertTo-Json

$response = Invoke-RestMethod -Method Post `
    -Uri "$Base/api/conversation" `
    -Headers @{ Authorization = "Bearer $Token"; "X-Trace-Id" = "demo-conversation-2" } `
    -ContentType "application/json; charset=utf-8" `
    -Body ([System.Text.Encoding]::UTF8.GetBytes($payload))

$response | ConvertTo-Json -Depth 8
```

### 5.2 `POST /api/conversation/confirm`

等价于 Streamlit 的 `_enqueue("确认", confirm_token=...)`：`question` 默认 `"确认"`，
其余走同一条 `ConversationService.respond()`；客户端也可以显式传自定义 `question`。

请求体（`ConfirmRequest`）：

| 字段 | 类型 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| `session_id` | string | 是 | — | 与签发令牌时相同的业务会话号 |
| `confirm_token` | string | 是 | — | 上一轮 `pending_confirm.token`，32 位十六进制 |
| `question` | string | 否 | `"确认"` | 空串按 `"确认"` 处理 |
| `client_msg_id` | string | 否 | `null` | 客户端幂等号 |

示例（bash）：

```bash
curl -sS -X POST "$BASE/api/conversation/confirm" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "session_id": "S6B1F0C2D9A84E7F3B5C1D0A9E8F7B6C",
    "confirm_token": "0123456789abcdef0123456789abcdef",
    "client_msg_id": "confirm-0001"
  }'
```

示例（PowerShell）：

```powershell
$body = @{
    session_id    = $SessionId
    confirm_token = "0123456789abcdef0123456789abcdef"
    client_msg_id = "confirm-0001"
} | ConvertTo-Json

Invoke-RestMethod -Method Post -Uri "$Base/api/conversation/confirm" `
    -Headers @{ Authorization = "Bearer $Token" } `
    -ContentType "application/json; charset=utf-8" `
    -Body ([System.Text.Encoding]::UTF8.GetBytes($body)) |
    ConvertTo-Json -Depth 8
```

注意：令牌格式不合法（不是 32 位小写十六进制）会在进入业务前直接 `422`；
令牌不存在、过期、已使用、用户 / 会话 / 动作 / 参数快照不匹配属于**业务失败**，
HTTP 仍是 `200`，结果通过 `answer` 或后续转人工表达。

## 6. 业务会话接口

业务会话与登录态分离：

- `user_sessions`：登录凭证，默认 12 小时；
- `conversation_sessions`：业务会话，默认 24 小时，每轮对话滑动续期，最长申请 168 小时；
- 关闭业务会话不会删除 `session_messages`，消息保留用于审计。

### 6.1 `POST /api/session`

请求体（`SessionCreateRequest`）：

| 字段 | 类型 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- | --- |
| `ttl_hours` | integer | 否 | 24 | 1 ~ 168；超过上限按 `max_ttl_hours` 截断 |
| `greeting` | boolean | 否 | `true` | 是否生成开场白并落库 |
| `session_id` | string | 否 | 服务端生成 | 传了则沿用；需满足 8 ~ 64 位正则 |

响应（`SessionCreatedResponse`）在会话字段外增加 `greeting`：

- `greeting` 为 `null` 表示开场白生成失败或编排层不可用，**不影响会话创建**；
- 开场白走规则层 `chitchat_greeting`，不产生模型调用，也不需要 `DASHSCOPE_API_KEY`。

```bash
curl -sS -X POST "$BASE/api/session" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"greeting": true, "ttl_hours": 24}'
```

```powershell
$body = @{ greeting = $true; ttl_hours = 24 } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri "$Base/api/session" `
    -Headers @{ Authorization = "Bearer $Token" } `
    -ContentType "application/json" `
    -Body $body | ConvertTo-Json -Depth 6
```

### 6.2 `GET /api/session/{session_id}`

只读：不登记、不续期。响应字段：

| 字段 | 说明 |
| --- | --- |
| `session_id` | 业务会话号 |
| `user_id` | 归属业务用户 |
| `status` | `active` / `closed` / `expired` |
| `created_at` / `last_active_at` / `expires_at` / `closed_at` | 数据库时间字符串 |
| `expired` | 是否已过期 |
| `message_count` | 该会话消息数（来自 `session_messages`） |

已关闭的会话仍返回 200（`status=closed`）；不存在或不属于当前用户返回 404；
已过期返回 410。

```powershell
Invoke-RestMethod "$Base/api/session/$SessionId" -Headers @{ Authorization = "Bearer $Token" } |
    ConvertTo-Json -Depth 6
```

### 6.3 `DELETE /api/session/{session_id}`

只置 `conversation_sessions.status=closed`，不删除消息。响应：

```json
{"session_id": "S6B1F0C2D9A84E7F3B5C1D0A9E8F7B6C", "status": "closed", "closed": true}
```

重复关闭返回 `409 SESSION_CLOSED`。

```bash
curl -sS -X DELETE "$BASE/api/session/$SESSION_ID" -H "Authorization: Bearer $TOKEN"
```

```powershell
Invoke-RestMethod -Method Delete -Uri "$Base/api/session/$SessionId" `
    -Headers @{ Authorization = "Bearer $Token" }
```

## 7. `session_messages` 存储契约（无 HTTP 端点）

本项目 **没有** `GET /api/session/{id}/messages` 之类的消息接口。消息由对话 API、坐席台和
编排工具共同写入 MySQL `session_messages`，用户端 / 坐席台通过带 `after_id` 游标的
数据库轮询读取。外部系统不要把数据库当公共 API；需要消息接口时应在后续版本新增。

表结构（`mysql/schema_agent_tables.sql`）：

| 列 | 类型 | 说明 |
| --- | --- | --- |
| `id` | BIGINT UNSIGNED | 自增主键，轮询游标 |
| `session_id` | VARCHAR(64) | 业务会话号 |
| `user_id` | VARCHAR(64) | 归属业务用户，读取时必须过滤 |
| `sender_type` | ENUM | `user` / `agent` / `human` |
| `sender_id` | VARCHAR(64) | 人工消息必填坐席工号；AI 消息为助手名 |
| `content` | TEXT | 消息正文，单条最多 10000 字符 |
| `client_msg_id` | VARCHAR(64) | 客户端幂等号，未传则服务端生成 UUID hex |
| `created_at` | DATETIME | 写入时间 |

关键约束与语义：

- 唯一键 `(session_id, client_msg_id)`：同一会话重复提交同一 `client_msg_id` 不会产生
  两条消息，`INSERT ... ON DUPLICATE KEY UPDATE id = LAST_INSERT_ID(id)` 返回原行 ID。
- 写入前校验归属：会话已有消息时，只允许原 `user_id` 继续写入；新会话无消息时放行。
- 读取 `list_messages(session_id, user_id, after_id, limit)` 强制带 `user_id` 过滤，
  `limit` 上限 500；轮询方保存已读最大 `id` 作为下一次的 `after_id`。
- `sender_type=human` 必须提供 `sender_id`，坐席台用它标识人工回复。
- 转人工后用户端暂停 AI，只轮询人工消息；`handoff_records.status` 变为 `closed` 后恢复。

## 8. 确认令牌（confirm_token）生命周期

### 8.1 签发

写操作（退款 `submit_refund`、改期 `reschedule_appointment`）在用户尚未确认时，
编排层调用 `agent.tools.agent_tools.issue_confirm_token()` 签发令牌，并把它放进响应：

```json
{
  "pending_confirm": {
    "action": "submit_refund",
    "token": "0123456789abcdef0123456789abcdef",
    "args": {"order_id": "744510075789487942"}
  }
}
```

**实际字段名是 `token`**，不是 `confirm_token`。下一轮请求再把它放进
`confirm_token` 字段（或调用 `/api/conversation/confirm`）。

### 8.2 属性

| 属性 | 实现 |
| --- | --- |
| TTL | 默认 **180 秒**（`config/agent.yml` 的 `confirm_token_ttl`）；签发时可传内部覆盖值 |
| 格式 | `uuid.uuid4().hex`，32 位小写十六进制 |
| 存储 | Redis（`CONFIRM_TOKEN_REDIS_URL` 环境变量或 `config/agent.yml` 的 `confirm_token_redis_url`，可连通时）优先，否则 MySQL `confirm_tokens` |
| 归属绑定 | 签发时写入 `user_id` + `session_id`；消费前要求与当前 `Principal` / 当前会话完全相等 |
| 动作绑定 | `action` 必须与工具名一致（退款令牌不能用于改期，反之亦然） |
| 参数绑定 | `payload` 是 canonical JSON（`sort_keys=True`、无多余空格）；与本次工具参数不一致即拒绝 |
| 一次性 | `take()` 先校验后原子取走：Redis 用 `GETDEL`，MySQL 用 `SELECT ... FOR UPDATE` + `DELETE`；并发只有一个成功 |
| 失败语义 | 缺失 / 过期 / 已用 / 归属或快照不匹配都按工具业务错误处理，HTTP 仍为 200，不返回令牌内容 |

`peek()` 只读，仅用于归属核对与安全取证，不能用来放行；`take()` 才是消费。
日志只记录 `action / ttl / user / session`，不打印令牌本身。

### 8.3 时序

```text
用户：我要退款，订单 744510075789487942
  → POST /api/conversation
  ← 200 { pending_confirm: { action: "submit_refund", token: "...", args: {...} } }

用户：确认
  → POST /api/conversation/confirm { session_id, confirm_token: "..." }
  ← 200 { answer: "退款申请已提交...", tool_calls: [...] }
```

令牌过期或已被使用后再次提交，不会重复执行写操作；编排层会给出失败说明或转人工。

## 9. 转人工与工单相关接口的用途

本项目 的 HTTP API **不提供**独立的转人工 / 工单 CRUD 端点。相关能力分三层：

1. **对话 API 内触发**：编排图的 `handoff_node` 调用 `escalate_to_human` 工具，写入
   `handoff_records`（`queue=human_cs`、`status=queued`），并把结果放进响应的 `handoff`：

   ```json
   {
     "handoff_id": "HO1A2B3C4D5E",
     "status": "queued",
     "queue": "human_cs",
     "context_saved": true,
     "session_id": "S6B1F0C2D9A84E7F3B5C1D0A9E8F7B6C"
   }
   ```

   转人工失败时返回 `{"status": "failed", "degraded": true, "reason": "..."}`，
   不会伪装成“未转人工”。

2. **坐席台 `service_app.py`（8502）**：直接读写 MySQL，读取待接管队列，把记录改为
   `status=taken` 并绑定坐席工号；人工回复写入 `session_messages`（`sender_type=human`）；
   结束后改为 `status=closed`。该进程不经过对话 API，属于内部工具。

3. **工单工具与工单表**：`create_ticket`、`submit_refund`、投诉流程在编排图内创建
   `tickets` / `ticket_events` / `refunds`；坐席台负责后续流转
   （`new → processing → resolved → closed`）。退款工具同时受 `confirm_token` 和
   `refunds.open_flag` / `idempotency_key` 约束。

   这里的 `create_ticket`、`update_ticket_status`、`escalate_to_human` 是**本地编排层工具**，
   依赖编排图注入的 principal / ticket scope，不属于 MCP 网络面。MCP 当前只暴露 10 个工具：
   7 个只读工具 + `reschedule_appointment` + `submit_refund` + `check_service_health`。
   网络 MCP（`sse` / `streamable-http`）必须配置 `CS_MCP_AUTH_TOKEN` 或 `--auth-token`，
   默认只监听 loopback，未授权请求在 `initialize` / `tools/list` / `tools/call` 阶段即被拒绝；
   `stdio` 是受信本地传输。

因此：

- 前端只需消费 `/api/conversation` 返回的 `handoff` 与 `pending_confirm`；
- 坐席侧操作走 8502 的内部页面与数据库事务，不调用对话 API；
- 不要为转人工 / 工单另造 REST 路径；当前没有 `/api/handoff`、`/api/tickets`。

## 10. 健康检查

三个探针都不需要鉴权。依赖分两级：

- **关键**：`orchestrator`（图编译成功）、`mysql`（`connector.ping()`）；失败 →
  `/api/health/ready` 返回 503。
- **非关键**：`chroma`、`dashscope`、`decision_model`；失败只让 `/api/health` 显示
  `degraded`，不影响就绪。
- `skipped` 表示该依赖本轮不参与（例如 `routing.mode != layered`），按健康处理。

### 10.1 `GET /api/health/live`

```json
{"status": "alive", "uptime_s": 12.3}
```

只证明进程能响应，不连库、不连 Chroma、不调模型。

```bash
curl -sS "$BASE/api/health/live"
```

```powershell
Invoke-RestMethod "$Base/api/health/live"
```

### 10.2 `GET /api/health/ready`

关键依赖全为 `ok` 时：

```json
{
  "status": "ready",
  "uptime_s": 95.2,
  "dependencies": {
    "orchestrator": "ok",
    "mysql": "ok",
    "chroma": "ok",
    "dashscope": "ok",
    "decision_model": "skipped"
  }
}
```

任一关键依赖失败时返回 `503 DEPENDENCY_UNAVAILABLE`，`detail.dependencies` 只列失败项：

```json
{
  "code": "DEPENDENCY_UNAVAILABLE",
  "message": "服务尚未就绪，请稍后重试",
  "detail": {"dependencies": {"mysql": "down"}},
  "trace_id": "4d5e6f7a8b9c0d1e"
}
```

```bash
curl -sS -i "$BASE/api/health/ready"
```

```powershell
try {
    Invoke-RestMethod "$Base/api/health/ready"
} catch {
    $_.Exception.Response.StatusCode.value__
    $_.ErrorDetails.Message
}
```

### 10.3 `GET /api/health` 与 `?deep=true`

汇总五个依赖；默认读取 `health.cache_seconds`（5 秒）内的快照。`deep=true` 绕过缓存
强制重探（会真的连库 / Chroma / 决策模型），只建议排障时使用。

```json
{
  "status": "ok",
  "critical_ok": true,
  "dependencies": {
    "orchestrator": {"status": "ok", "detail": ""},
    "mysql": {"status": "ok", "detail": ""},
    "chroma": {"status": "ok", "detail": "documents=1234"},
    "dashscope": {"status": "ok", "detail": "qwen-plus"},
    "decision_model": {"status": "skipped", "detail": "routing.mode != layered"}
  },
  "versions": {
    "python": "3.12.7",
    "fastapi": "0.115.0",
    "pydantic": "2.9.0",
    "uvicorn": "0.30.0"
  },
  "checked_at": "2026-12-08 17:30:00",
  "uptime_s": 3600.0
}
```

`status` 取值：

| 值 | 条件 | HTTP |
| --- | --- | --- |
| `ok` | 所有依赖为 `ok` / `skipped` | 200 |
| `degraded` | 关键依赖都 ok，但有非关键依赖失败 | 200 |
| `down` | 任一关键依赖失败 | 200 |

汇总接口**自身始终 200**，是否可服务以 `/ready` 为准；这样监控能读到完整依赖明细。

```bash
curl -sS "$BASE/api/health"
curl -sS "$BASE/api/health?deep=true"
```

```powershell
Invoke-RestMethod "$Base/api/health" | ConvertTo-Json -Depth 8
Invoke-RestMethod "$Base/api/health?deep=true" | ConvertTo-Json -Depth 8
```

## 11. 指标接口

### 11.1 `GET /api/metrics?format=json`

仅坐席侧角色（`agent / supervisor / admin`）可读。指标是**进程内**注册表快照：

```json
{
  "uptime_s": 3600.0,
  "endpoints": {
    "/api/conversation": {
      "count": 120,
      "errors": 2,
      "avg_ms": 850.3,
      "p50_ms": 720.1,
      "p95_ms": 1800.5,
      "p99_ms": 2200.0
    }
  },
  "conversation": {
    "total": 120,
    "handoff": 6,
    "pending_confirm": 9,
    "failures": 2,
    "failure_rate": 0.0167
  },
  "intents": {"ORDER_QUERY": 50, "REFUND": 10},
  "codes": {"OK": 118, "ORCHESTRATION_TIMEOUT": 1, "RATE_LIMITED": 1},
  "dependencies": {"orchestrator": "ok", "mysql": "ok"},
  "format": "json"
}
```

- `format` 默认 `json`；`format=prometheus` 目前只回填字段，响应仍是上述 JSON 快照，
  不是 Prometheus 文本，后续接入 `prometheus_client` 时才会改变。
- 多 worker 部署时每个 worker 各算一份，聚合应在网关层做。
- `dependencies` 复用 `/api/health` 的缓存快照，不会为指标接口再探一轮。

```bash
# 坐席令牌，不是业务用户令牌
curl -sS "$BASE/api/metrics?format=json" -H "Authorization: Bearer $STAFF_TOKEN"
```

```powershell
Invoke-RestMethod "$Base/api/metrics?format=json" `
    -Headers @{ Authorization = "Bearer $StaffToken" } |
    ConvertTo-Json -Depth 8
```

## 12. 错误码

| code | HTTP | 含义 / 典型触发 |
| --- | --- | --- |
| `OK` | 200 | 成功 |
| `PARAM_INVALID` | 422 | 请求体 / 路径 / 查询参数不合法；`detail` 为 `{loc,msg,type}` 列表 |
| `UNAUTHENTICATED` | 401 | 缺少 Bearer、令牌格式错误、已过期、已注销或不存在 |
| `FORBIDDEN` | 403 | 角色不符（business 接口要求 customer，指标要求坐席侧），或 `user_id` 与登录态不一致 |
| `NOT_FOUND` | 404 | 路由不存在 |
| `METHOD_NOT_ALLOWED` | 405 | 方法不被允许 |
| `SESSION_NOT_FOUND` | 404 | 会话不存在或不属于当前用户（不泄露是否存在） |
| `SESSION_CLOSED` | 409 | 会话已关闭；重复关闭也返回此码 |
| `SESSION_EXPIRED` | 410 | 会话已过期 |
| `RATE_LIMITED` | 429 | 超过单用户每分钟请求上限；带 `Retry-After` |
| `DEPENDENCY_UNAVAILABLE` | 503 | 编排层未初始化、MySQL / 会话存储不可用 |
| `ORCHESTRATION_TIMEOUT` | 504 | 单轮编排超过 `orchestration.timeout_s`（默认 180s） |
| `ORCHESTRATION_ERROR` | 500 | 编排层抛出未预期异常（固定话术，`detail` 只给异常类名） |
| `INTERNAL_ERROR` | 500 | 未捕获异常；`trace_id` 用于对日志 |

补充：

- 422 不会回显用户输入；5xx 不会回显异常原文。
- 业务失败（退款不满足条件、令牌过期、转人工失败等）通常仍是 200，通过
  `answer` / `handoff` / `pending_confirm` / `tool_calls` 表达，不占用上面的错误码。
- 所有错误体都带 `trace_id`，服务端日志与工具记录使用同一个 trace。

## 13. 自检清单

1. 启动 API：`python run_api.py`（或 `python -m uvicorn api.main:app --port 8000`）；
2. 存活：`GET /api/health/live` 返回 `status=alive`；
3. 就绪：`GET /api/health/ready` 返回 200；若 503，先看 `GET /api/health?deep=true`；
4. OpenAPI：`GET /openapi.json`，确认路径与本文第 4 节一致；`GET /docs` 可看到鉴权 scheme
   和请求 / 响应示例（需 `CS_API_DOCS=1`）；
5. 语法检查：`python -m compileall -q api`（退出码 0）。

```powershell
# 一次性跑完最小自检
Invoke-RestMethod "$Base/api/health/live" | ConvertTo-Json
Invoke-RestMethod "$Base/api/health?deep=true" | ConvertTo-Json -Depth 8
(Invoke-WebRequest "$Base/openapi.json").StatusCode
python -m compileall -q api
```
