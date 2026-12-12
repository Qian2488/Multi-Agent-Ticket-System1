# 企业级多智能体客服与工单自动化平台

面向电商售后场景的多智能体客服与工单自动化平台。FastAPI 负责对话编排、鉴权、会话、限流与落库；三个 Streamlit 应用分别提供用户端、人工坐席台和后台管理。

> **仓库边界**：本仓库是**源码仓库**，不是一次性发布产物。仓库不包含 `chroma_db/` 向量索引、运行日志、`.env`、内部测试与评测资产。首次运行必须自行构建知识库索引；构建完成后的索引同样已被 `.gitignore` 忽略，不会进入提交。

## 功能概览

- **多智能体编排**：基于 LangGraph 的对话编排，支持意图识别、任务分解、工具调用、失败恢复和人工转接。
- **分层意图路由**：规则层 → 向量层 → 本地决策模型 → 大模型兜底，任一层不可用时自动下沉。
- **RAG 知识问答**：商品资料与售后政策检索，向量召回 + 重排；重排服务不可用时降级到 BM25 + 向量融合。
- **业务工具**：订单查询、物流查询、工单创建/查询/流转、退款资格校验与退款提交、预约改期、知识库检索、转人工。
- **人工坐席台**：待接管队列、会话接管、工单处理、数据看板。
- **后台管理**：用户/坐席/权限管理、记录查询、审计日志、系统自检。
- **安全基线**：会话令牌鉴权、确认令牌、登录限速、多 worker 共享限流、日志脱敏、失败关闭（fail-closed）的口令注入。

## 1. 系统组成

四个应用进程共用一套代码；Docker 下也共用同一个镜像，只通过 `CS_CONTAINER_ROLE` 和启动命令区分角色。

| 进程 | 启动入口 | 真实页面/应用文件 | 默认地址 | 职责 |
| --- | --- | --- | --- | --- |
| 对话 API | `run_api.py` | `api/main.py` | <http://127.0.0.1:8000> | 唯一编排入口、鉴权、会话、限流、指标 |
| 用户端 | `run.py` | `app.py` | <http://127.0.0.1:8501> | 用户咨询、AI 对话、二次确认、转人工提示 |
| 人工坐席台 | `run_service.py` | `service_app.py` | <http://127.0.0.1:8502> | 待接管队列、工单处理、数据看板 |
| 后台管理 | `run_back_stage.py` | `back_stage_app.py` | <http://127.0.0.1:8503> | 用户/坐席/权限、记录查询、审计、系统自检 |

依赖组件：

- MySQL 8：业务表、会话、工单、退款、审计记录；
- Chroma：知识库与意图示例向量集合（目录 `chroma_db/`，运行时生成）；
- DashScope：对话模型、embedding 与重排（可通过 `config/model.yml` 切换其他 provider）；
- 可选 Redis：确认令牌、跨进程登录限速；
- 可选本地决策模型：默认地址 `http://127.0.0.1:8090`，未启动时路由自动下沉大模型。

## 2. 环境要求

- **Python 3.12**（Docker 镜像固定 3.12；不建议使用过新的 Python 版本安装全部依赖）；
- **MySQL 8**，字符集 `utf8mb4`；
- 可访问 DashScope 的网络出口与 `DASHSCOPE_API_KEY`；
- 可选：Docker Engine 24+ / Docker Desktop（含 Compose v2）。

## 3. 本地快速开始

### 3.1 安装依赖

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

Linux/macOS 使用 `python3 -m venv .venv && source .venv/bin/activate`。

### 3.2 配置环境变量

仓库不读取 `.env`（Docker Compose 除外）。本机运行时，请在当前 shell、进程管理器或 systemd `EnvironmentFile` 中显式注入：

```powershell
$env:DASHSCOPE_API_KEY = "sk-..."          # 不要写进仓库
$env:CS_MYSQL_PASSWORD = "<数据库口令>"     # 对应 config/mysql.yml 的 cs_app 账号
$env:CS_DEMO_PASSWORD = "<强口令>"
$env:CS_AGENT_PASSWORD = "<强口令>"
$env:CS_SUPERVISOR_PASSWORD = "<强口令>"
$env:CS_ADMIN_PASSWORD = "<强口令>"
```

`config/auth.yml` 只保存 `password_env` 变量名，不含任何默认口令；四个 `CS_*_PASSWORD` 缺失或为空时登录直接失败。`config/mysql.yml` 的 `password` 恒为空，必须通过 `CS_MYSQL_PASSWORD` 注入。如果本机使用 `root` 账号，请同时设置 `CS_MYSQL_USER=root`。

常用可选变量：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `CS_API_HOST` / `CS_API_PORT` / `CS_API_WORKERS` | `127.0.0.1` / `8000` / `1` | 覆盖 `config/api.yml`；多 worker 必须配置共享限流 Redis |
| `CS_API_RATE_LIMIT_REDIS_URL` | 空 | `CS_API_WORKERS>1` 时必填，跨进程共享限流 |
| `CS_LOGIN_THROTTLE_REDIS_URL` | 空 | 登录限速 Redis（可选）；空则进程内退避 |
| `CS_API_BASE_URL` | `http://127.0.0.1:8000` | 三个 Streamlit 调用对话 API 的地址 |
| `CS_MYSQL_HOST` / `CS_MYSQL_PORT` / `CS_MYSQL_DATABASE` / `CS_MYSQL_USER` | `127.0.0.1` / `3306` / `agent_cs_shop` / `cs_app` | 覆盖 `config/mysql.yml` |
| `ROUTING_MODE` | `layered` | `layered` / `legacy`；优先级高于 `config/routing.yml` |
| `ROUTING_DECISION_BASE_URL` | `http://127.0.0.1:8090` | 本地决策模型地址；未启动时自动下沉 |
| `CS_RAG_RERANK` | 取 `config/rag.yml` | `0` 临时关闭重排，便于同进程 A/B |
| `CS_MCP_AUTH_TOKEN` | 空 | 网络 MCP（`sse` / `streamable-http`）必填 |
| `CONFIRM_TOKEN_REDIS_URL` | 空 | 空 = 确认令牌落 MySQL `confirm_tokens` |
| `CS_API_DOCS` | `0` | `1` 才开放 `/docs` 与 `/openapi.json` |
| `LANGSMITH_API_KEY` / `LANGSMITH_TRACING` / `LANGSMITH_PROJECT` | 空 | 可选 LangSmith 追踪；未配置自动 no-op |

### 3.3 初始化数据库

先确保 MySQL 已启动并创建数据库（`init_schema` 只建表，不建库）：

```sql
CREATE DATABASE agent_cs_shop
  CHARACTER SET utf8mb4
  COLLATE utf8mb4_unicode_ci;
```

然后执行幂等建表与增量迁移：

```powershell
python -m mysql.init_schema
```

需要本地演示数据（用户、订单、物流、预约）时再执行：

```powershell
python -m scripts.seed_demo
```

演示数据会创建用户 `1001`、订单 `744510075789487942`、物流 `SF1234567890` 等。接入真实商城库时不要执行该脚本；商城侧的 `orders`、`order_item`、`logistics`、`payment`、`user_address`、`user`、`sku` 等表需要由现有业务库提供。

### 3.4 构建知识库索引

仓库不附带 `chroma_db/`。首次运行、知识文件更新或切分策略变化后，执行：

```powershell
python -m utils.knowledge_base_builder --rebuild       # 知识库集合 agent
python -m utils.intent_example_builder --rebuild       # 路由示例集合 intent_examples
```

构建会调用 DashScope embedding，需要有效的 `DASHSCOPE_API_KEY`，并生成 `chroma_db/` 与 `md5.text`（两者均已被 `.gitignore` 忽略）。只想校验意图示例、不建库时可执行 `python -m utils.intent_example_builder --validate`。

> 没有向量库时 API 仍可启动，但知识问答会降级或转人工；`/api/health` 中 Chroma 状态会显示 `degraded`。

### 3.5 启动四个进程

按顺序启动；API 必须先起来，三个 Streamlit 都通过 HTTP 调它。

```powershell
# 终端 1：对话 API（8000）
python run_api.py
# 启动后可另开终端执行 python run_api.py --check 验证存活

# 终端 2：用户端（8501）
python run.py

# 终端 3：人工坐席台（8502）
python run_service.py

# 终端 4：后台管理（8503）
python run_back_stage.py
```

常用参数：

```powershell
python run.py --check                         # 检查 streamlit、key、API 存活与必需路径
python run.py --headless --address 0.0.0.0    # 远程/服务器场景；对外必须加反向代理
python run_service.py --port 8602             # 换端口
python run_back_stage.py --port 8603
```

坐席台与后台管理包含全量会话、工单和审计数据，默认只监听 `127.0.0.1`，不要直接暴露公网。

## 4. Docker Compose

### 4.1 启动

```powershell
Copy-Item .env.example .env
# 编辑 .env：至少填写 DASHSCOPE_API_KEY、MYSQL_ROOT_PASSWORD、CS_MYSQL_PASSWORD
# 以及四个 CS_*_PASSWORD；留空时 compose 拒绝启动或登录失败
docker compose up -d --build
docker compose ps
```

默认端口：API `8000`、用户端 `8501`、坐席台 `8502`、后台 `8503`、MySQL `3306`，均只绑定 `127.0.0.1`。三个 Streamlit 应用与 API 共用同一个镜像，通过 `CS_CONTAINER_ROLE` 和 `command` 区分角色。

### 4.2 在 Docker 中构建向量索引

Docker 镜像不包含预构建索引。二选一：

**方式 A：先在本机构建，再构建镜像**

```powershell
python -m utils.knowledge_base_builder --rebuild
python -m utils.intent_example_builder --rebuild
docker compose up -d --build
```

镜像构建时会把本机 `chroma_db/` 复制进去；具名卷 `chroma_data` 首次创建时会继承镜像内容。

**方式 B：容器启动后重建**

```powershell
docker compose stop api
docker compose run --rm api python -m utils.knowledge_base_builder --rebuild
docker compose run --rm api python -m utils.intent_example_builder --rebuild
docker compose start api
```

重建前建议先按 [`docs/DEPLOY.md`](docs/DEPLOY.md) 第 9 节备份 `chroma_data` 卷。

## 5. 演示账号

账号定义在 `config/auth.yml`，口令全部来自环境变量：

| 入口 | 账号 | 角色 | 口令变量（必填） |
| --- | --- | --- | --- |
| 用户端 | `demo` | customer | `CS_DEMO_PASSWORD` |
| 坐席台 / 后台 | `agent1` | agent | `CS_AGENT_PASSWORD` |
| 坐席台 / 后台 | `supervisor1` | supervisor | `CS_SUPERVISOR_PASSWORD` |
| 后台 | `admin` | admin | `CS_ADMIN_PASSWORD` |

生成强口令：

```powershell
python -c "import secrets; print(secrets.token_urlsafe(24))"
```

## 6. MCP 工具服务（可选）

```powershell
# 默认 stdio：由启动它的本地父进程授权，适合标准 MCP 客户端/本机调试
python -m agent.tools.mcp_server

# 网络传输：必须显式提供 Bearer 令牌；默认只监听 127.0.0.1
$env:CS_MCP_AUTH_TOKEN = "<long-random-token>"
python -m agent.tools.mcp_server --transport sse --port 8000
python -m agent.tools.mcp_server --transport streamable-http --port 8000
```

MCP 网络面提供 10 个工具：7 个只读工具（`query_order`、`query_logistics`、`query_ticket`、`list_tickets`、`check_refund_eligibility`、`search_knowledge_base`、`get_current_time`）+ `reschedule_appointment` + `submit_refund` + `check_service_health`。`create_ticket`、`update_ticket_status`、`escalate_to_human` 只在本地对话编排层使用，因为它们需要注入的 principal / ticket scope，不暴露给任意 MCP 客户端。

## 7. 项目结构

```text
.
├── app.py                    # 用户端 Streamlit
├── service_app.py            # 人工坐席台
├── back_stage_app.py         # 后台管理
├── run.py / run_service.py / run_back_stage.py / run_api.py
├── api/                      # FastAPI 应用、路由、鉴权、限流、指标
├── agent/                    # LangGraph 编排、分层路由、工具、MCP 服务
├── RAG/                      # BM25、向量库封装、重排
├── admin/                    # 后台页面与仓储层
├── model/                    # 模型工厂与 provider 切换
├── mysql/                    # 建表、迁移、连接封装
├── utils/                    # 配置、日志、会话、脱敏、路径、令牌
├── config/                   # 运行期配置模板（不含口令）
├── prompts/                  # 提示词模板
├── data/                     # 知识库源文档与意图示例
├── docker/                   # 运行期依赖与 MySQL 初始化 SQL
├── scripts/                  # 启动、演示、打包、自检脚本
├── docs/                     # 架构、API、部署、运行手册
├── Dockerfile
├── docker-compose.yml
└── requirements.txt
```

## 8. 配置说明

| 文件 | 用途 |
| --- | --- |
| `config/api.yml` | API 监听、会话 TTL、限流、编排超时、健康检查缓存 |
| `config/auth.yml` | 账号、角色、`password_env`（不含口令） |
| `config/mysql.yml` | MySQL 连接目标（不含口令） |
| `config/model.yml` | 对话/embedding provider 与模型名 |
| `config/routing.yml` | 分层路由开关、阈值、决策模型地址 |
| `config/rag.yml` / `config/chroma.yml` | 检索、重排、切分与距离阈值 |
| `config/agent.yml` | 工具白名单、重试、确认令牌 TTL、退款窗口 |
| `config/observability.yml` | 可选 LangSmith 追踪 |
| `config/prompts.yml` | 提示词文件映射 |

修改配置后需要重启对应进程；环境变量在配置加载时求值，不支持热更新。

## 9. 常见问题

| 现象 | 原因 / 处理 |
| --- | --- |
| 页面停在 `BOOT-xxxx` 或提示 API 不可用 | 先启动 `python run_api.py`；用 `python run_api.py --check` 或 `GET /api/health/live` 确认 8000 端口 |
| `/api/health/ready` 返回 503 | 关键依赖 `orchestrator` / `mysql` 未就绪；先看 `/api/health?deep=true`，缺 `DASHSCOPE_API_KEY` 或 MySQL 未连上最常见 |
| `decision_model` 显示 `degraded` | 正常：8090 是项目外依赖，未启动时路由自动下沉大模型，不影响可用 |
| 知识问答总是转人工 | 确认已执行两个索引构建脚本；检查 `DASHSCOPE_API_KEY`、embedding 额度与 `logs/` 中的 `bm25_fallback` / `search_error` |
| 查订单/物流/退款返回 `NOT_FOUND` | 商城侧表或演示数据缺失；本机执行 `python -m scripts.seed_demo`，或按 `docs/DEPLOY.md` 接入现有商城库 |
| MySQL 建表失败 / 认证失败 | 检查 `config/mysql.yml` 或 `CS_MYSQL_*`；库必须先存在，`init_schema` 只建表不建库 |
| 登录失败 | 四个 `CS_*_PASSWORD` 是否已注入且非空；`config/auth.yml` 没有内置默认口令 |
| 端口被占用 | 用 `--port` 换端口；API 还可用 `CS_API_PORT` 覆盖 |
| Windows 中文乱码 | 设置 `$env:PYTHONUTF8="1"` 和 `$env:PYTHONIOENCODING="utf-8"` |
| Docker 首次启动很慢 | 首次需要拉取 `mysql:8.0`、安装 Python 依赖并初始化数据库；之后复用镜像与卷 |

## 10. 文档

| 文档 | 内容 |
| --- | --- |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | 组件图、对话时序、LangGraph 编排、分层路由、RAG、人工接管、数据表 |
| [`docs/API.md`](docs/API.md) | FastAPI 接口契约、鉴权、错误码、健康检查、指标 |
| [`docs/DEPLOY.md`](docs/DEPLOY.md) | Docker Compose 部署、演示数据、Chroma 持久化、备份恢复、反向代理与 TLS |
| [`docs/RUNBOOK.md`](docs/RUNBOOK.md) | 本地启动、健康检查、日志、索引重建、备份与常见故障 |
| [`RELEASE.md`](RELEASE.md) | 源码仓库与发布产物的边界、打包与校验流程 |

## 11. 安全与发布

- 所有口令必须通过环境变量或密钥管理系统注入；仓库内不含默认口令。
- 坐席台、后台管理和 MySQL 端口默认只绑定 `127.0.0.1`；对外部署必须经过反向代理 + TLS + 来源限制。
- API 文档面默认关闭（`CS_API_DOCS=0`）；需要调试时再临时打开。
- 多 worker 模式必须配置共享限流 Redis，否则 API 拒绝启动。
- 提交前可执行公开内容自检：

```powershell
python scripts/verify_repo_content.py
```

- 打包发布产物前，可用 `python scripts/check_release_artifacts.py dist/` 检查 `.env`、日志、PII 与明文密钥；流程见 [`RELEASE.md`](RELEASE.md)。

## 12. 许可证

本项目采用 [MIT License](LICENSE)。

`api/static/swagger-ui/` 目录下的第三方 Swagger UI 静态资源遵循其目录内 `LICENSE` 的原始许可，与本项目许可证无关。
