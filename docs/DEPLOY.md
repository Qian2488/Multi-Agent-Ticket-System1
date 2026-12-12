# 部署手册（Docker Compose）

本手册描述如何用 Docker Compose 在一台干净机器上启动完整栈：MySQL 8 + FastAPI 对话服务 + 三个 Streamlit 前端 + Chroma 持久化，并可选启用 Redis。

> 部署前请先阅读仓库根 [`README.md`](../README.md) 的“仓库边界”和“环境要求”。仓库不包含向量索引；首次部署需要额外构建 `chroma_db/`。

## 1. 目标栈与端口

| 服务 | compose 服务名 | 容器内端口 | 宿主机默认 | 说明 |
| --- | --- | --- | --- | --- |
| MySQL 8 | `mysql` | 3306 | `127.0.0.1:3306` | 库名默认 `agent_cs_shop` |
| FastAPI 对话服务 | `api` | 8000 | `127.0.0.1:8000` | `run_api.py`，健康检查 `/api/health/live` |
| 用户端 | `user-ui` | 8501 | `127.0.0.1:8501` | `app.py` |
| 人工坐席台 | `service-ui` | 8502 | `127.0.0.1:8502` | `service_app.py` |
| 后台管理 | `backstage-ui` | 8503 | `127.0.0.1:8503` | `back_stage_app.py` |
| Chroma | `api` 内 | — | 具名卷 `chroma_data` → `/app/chroma_db` | 索引需在部署时构建 |
| Redis（可选） | `redis` | 6379 | `127.0.0.1:6379` | `--profile redis` 才启动；确认令牌，MySQL 兜底 |

四个应用容器共用同一个镜像（`Dockerfile`），通过 `CS_CONTAINER_ROLE` 与 compose `command` 区分角色。所有端口默认只绑定 `127.0.0.1`。

## 2. 前置条件

- Docker Engine 24+ / Docker Desktop（含 Compose v2，`docker compose version` 可用）；
- 至少 6 GB 可用内存（三个 Streamlit + FastAPI + MySQL；Chroma 与依赖加载较吃内存）；
- 可访问 DashScope 的公网出口（对话、embedding、重排）；没有密钥时服务会降级启动，对话接口返回 503，但健康检查、页面与数据库仍可起来；
- 不需要预装 Python / MySQL：容器内自带。

## 3. 首次启动

### 3.1 准备环境变量

```bash
cp .env.example .env
# Windows PowerShell: Copy-Item .env.example .env
```

至少填写：

- `DASHSCOPE_API_KEY`
- `MYSQL_ROOT_PASSWORD`
- `CS_MYSQL_PASSWORD`
- `CS_DEMO_PASSWORD` / `CS_AGENT_PASSWORD` / `CS_SUPERVISOR_PASSWORD` / `CS_ADMIN_PASSWORD`

所有口令留空时 compose 会拒绝启动，或登录直接失败。生成强口令：

```bash
python -c "import secrets; print(secrets.token_urlsafe(24))"
```

### 3.2 构建并启动

```bash
docker compose up -d --build
docker compose ps
```

首次启动耗时主要取决于镜像构建与 pip 安装；MySQL 初始化脚本只在 `mysql_data` 卷为空时执行一次。

### 3.3 构建向量索引

镜像不包含预构建的 `chroma_db/`。二选一：

**方式 A：先在本机构建，再构建镜像**

```bash
python -m utils.knowledge_base_builder --rebuild
python -m utils.intent_example_builder --rebuild
docker compose up -d --build
```

镜像构建时会把本机 `chroma_db/` 复制进去；具名卷 `chroma_data` 首次创建时会继承镜像内容。

**方式 B：容器启动后重建**

```bash
docker compose stop api
docker compose run --rm api python -m utils.knowledge_base_builder --rebuild
docker compose run --rm api python -m utils.intent_example_builder --rebuild
docker compose start api
```

重建会调用 DashScope embedding，需要有效的 `DASHSCOPE_API_KEY`。重建前建议先按第 9 节备份 `chroma_data` 卷。

## 4. 访问与演示账号

- 用户端：<http://127.0.0.1:8501>
- 坐席台：<http://127.0.0.1:8502>
- 后台管理：<http://127.0.0.1:8503>
- API 文档：<http://127.0.0.1:8000/docs>（需 `CS_API_DOCS=1`）
- 存活探针：<http://127.0.0.1:8000/api/health/live>
- 就绪探针：<http://127.0.0.1:8000/api/health/ready>

演示账号来自 `config/auth.yml`，口令必须由 `.env` 的 `CS_*_PASSWORD` 显式注入；仓库和镜像内没有默认口令。

| 入口 | 账号 | 角色 | `.env` 变量（必填） |
| --- | --- | --- | --- |
| 用户端 | `demo` | customer | `CS_DEMO_PASSWORD` |
| 坐席台 / 后台 | `agent1` | agent | `CS_AGENT_PASSWORD` |
| 坐席台 / 后台 | `supervisor1` | supervisor | `CS_SUPERVISOR_PASSWORD` |
| 后台 | `admin` | admin | `CS_ADMIN_PASSWORD` |

## 5. 演示数据

### 5.1 为什么需要 seed

`mysql/schema_agent_tables.sql` 只建客服侧表（`tickets`、`refunds`、`appointments` 等）。订单、物流、退款资格依赖的 `orders`、`order_item`、`logistics`、`payment`、`user_address`、`user`、`sku` 来自既有商城库。干净机器没有这些表，启动后查订单/查物流/申请退款/改期都会返回 `NOT_FOUND`。

### 5.2 本仓库的最小 demo seed

MySQL 容器首次初始化时按文件名顺序执行：

| 顺序 | 文件 | 作用 |
| --- | --- | --- |
| `00` | `docker/mysql-init/00_schema_shop.sql` | 建商城侧最小表（user/sku/address/orders/order_item/payment/logistics） |
| `01` | `docker/mysql-init/01_seed_demo.sql` | 插入演示用户 `1001`、两张订单、明细、支付、物流 |
| `02` | `mysql/schema_agent_tables.sql`（挂载进 initdb） | 建客服侧正式表，避免两份 DDL 漂移 |
| `03` | `docker/mysql-init/03_seed_appointments.sql` | 插入两条演示预约 |

API 容器 entrypoint 还会在每次启动时幂等执行 `python -m mysql.init_schema`（补迁移），并在 `CS_SEED_DEMO=1`（默认）时执行 `python -m scripts.seed_demo` 补种演示数据。两者都使用 `CREATE TABLE IF NOT EXISTS` / `INSERT IGNORE`，可重复执行，不会覆盖真实业务行。

可直接演示的数据：

| 场景 | 数据 |
| --- | --- |
| 查订单 | 订单号 `744510075789487942`（已签收，金额 288.00） |
| 查物流 | 同订单 `SF1234567890`（顺丰，已签收 2 天） |
| 查在途物流 | 订单号 `744510075789487943`，`JD9876543210`（派送中） |
| 申请退款 | `744510075789487942`：状态 3 + 签收 2 天 + 可退 288.00，满足默认 7 天窗口 |
| 改期 | 预约 `APT20261208001` / `APT20261208002`，启动后 3/7 天，状态 booked |
| 登录用户 | `demo` → `data_user: first` → 演示用户 `id=1001` |

手动补种：

```bash
docker compose exec api python -m mysql.init_schema
docker compose exec api python -m scripts.seed_demo
```

### 5.3 接入现有商城库

如果组织已有商城库，**不要执行 00/01/03 三个 seed 文件**，改为：

1. 在 `.env` 设 `CS_SEED_DEMO=0`，避免 entrypoint 运行期补种演示数据；
   注意：该开关**不会阻止** MySQL 空卷首次初始化执行 00/01/03。若仍使用本仓库的 `mysql` 服务，请同时删除/注释 `docker-compose.yml` 中 `mysql.volumes` 的 00/01/03 三行挂载，或直接使用外部既有库（只启动 `api` 与三个前端，把 `CS_MYSQL_HOST` 指向外部库）；
2. 把 `CS_MYSQL_HOST / CS_MYSQL_PORT / CS_MYSQL_DATABASE / CS_MYSQL_USER / CS_MYSQL_PASSWORD` 指向现有库；
3. 确认现有库至少包含：`orders`、`order_item`、`logistics`、`payment`、`user_address`、`user`、`sku`，且 `orders.id` 为 `BIGINT UNSIGNED`（`refunds` 外键要求严格同类型）；
4. 执行 `python -m mysql.init_schema`（容器 entrypoint 已自动执行）补客服侧表。

`orders.status` / `logistics.status` / `payment_method` 的码表语义见 `agent/tools/order_service.py` 顶部常量；如果现有库码表不同，需要先做映射。

## 6. 配置与密钥

所有运行期配置通过 `.env` 或 compose `environment` 注入，**不写入镜像**。

| 变量 | 必填 | 默认 | 说明 |
| --- | --- | --- | --- |
| `DASHSCOPE_API_KEY` | 是（否则降级） | 无 | 对话模型、embedding 与重排；缺失时 `/api/health/ready` 503 |
| `MYSQL_ROOT_PASSWORD` | 是 | 无（留空 compose 拒绝启动） | 仅初始化/备份使用 |
| `CS_MYSQL_DATABASE` | 否 | `agent_cs_shop` | 库名 |
| `CS_MYSQL_USER` / `CS_MYSQL_PASSWORD` | 是 | 用户 `cs_app`；口令无 | 应用账号口令必须注入 |
| `CS_DEMO_PASSWORD` 等四个 | 是 | 无 | `config/auth.yml` 的 `password_env`，缺失即无法登录 |
| `CS_SEED_DEMO` | 否 | `1` | `0` = 不补演示数据（接真实库时） |
| `CS_API_PORT` / `CS_*_UI_PORT` | 否 | 8000/8501/8502/8503 | 宿主机端口，仍只绑 `127.0.0.1` |
| `CS_MYSQL_HOST_PORT` / `CS_REDIS_HOST_PORT` | 否 | 3306 / 6379 | 宿主机映射端口；容器内端口固定 |
| `CS_API_DOCS` | 否 | `0` | `1` 才开放 `/docs` 与 `/openapi.json` |
| `CS_API_WORKERS` | 否 | `1` | `>1` 时必须配置 `CS_API_RATE_LIMIT_REDIS_URL` |
| `CS_API_RATE_LIMIT_REDIS_URL` | 多 worker 必填 | 空 | 共享限流 Redis |
| `CS_MCP_AUTH_TOKEN` | 网络 MCP 必填 | 空 | `sse` / `streamable-http` 的 Bearer 令牌 |
| `CONFIRM_TOKEN_REDIS_URL` | 否 | 空 | 空 = MySQL `confirm_tokens` 兜底 |
| `ROUTING_DECISION_BASE_URL` | 否 | `http://host.docker.internal:8090` | 8090 决策模型不在栈内 |
| `LANGSMITH_*` | 否 | 空 | 可选追踪，未配置自动 no-op |

`config/mysql.yml` 只保留非敏感连接目标，`password` 恒为空；本机运行也必须显式设置 `CS_MYSQL_PASSWORD`。容器内由 `CS_MYSQL_*` 注入，覆盖逻辑位于 `utils/config_hanlder.py::load_mysql_config`。

> 生产要求：所有口令由环境变量或密钥管理系统注入。不要把 `.env` 提交到仓库（`.gitignore` 已忽略）。

## 7. Chroma 持久化与初始化

- 仓库不包含 `chroma_db/`；首次部署必须按第 3.3 节构建索引；
- compose 把具名卷 `chroma_data` 挂到 `/app/chroma_db`；空卷首次创建时 Docker 会复制镜像内目录内容；
- API 不因向量库缺失而启动失败：`api/routers/health.py` 把 Chroma 当非关键依赖，缺失或异常时 `/api/health` 显示 `degraded`，编排层以降级模式启动；
- 知识文件更新后，重新执行两个构建脚本；重建前先备份旧卷；
- 没有索引时，知识问答可能返回“无依据转人工”，这是降级行为，不是接口故障。

## 8. 健康检查

compose 内置 healthcheck：

| 服务 | 检查 | 通过条件 |
| --- | --- | --- |
| `mysql` | `mysql -e 'SELECT 1'` | MySQL 可登录 |
| `api` | `GET /api/health/live` | HTTP 200（只证明进程存活） |
| `user-ui` / `service-ui` / `backstage-ui` | `GET /_stcore/health` | HTTP 200 |

`/api/health/live` 不探测依赖；依赖状态看 `/api/health` 与 `/api/health/ready`。

```bash
curl -s http://127.0.0.1:8000/api/health | python -m json.tool
docker compose ps
docker compose logs --tail=200 api
```

构建标识：compose 会把 `CS_VERSION` / `CS_BUILD_SHA` / `CS_BUILD_TIME` 传给 Docker build args，并写入镜像 label 与容器环境变量。发布时建议显式打戳：

```powershell
$env:CS_VERSION = "v1.0.0"
$env:CS_BUILD_SHA = (git rev-parse --short HEAD)
$env:CS_BUILD_TIME = (Get-Date -Format o)
docker compose build
```

## 9. 备份与恢复

### 9.1 MySQL 逻辑备份

```bash
# 备份（在宿主机执行；容器内 root 密码来自 .env）
docker compose exec -T mysql sh -c \
  'mysqldump -uroot -p"$MYSQL_ROOT_PASSWORD" --single-transaction --routines --triggers agent_cs_shop' \
  > backup_agent_cs_shop_$(date +%Y%m%d_%H%M%S).sql

# 恢复（先停应用，避免连接池写入）
docker compose stop api user-ui service-ui backstage-ui
docker compose exec -T mysql sh -c \
  'mysql -uroot -p"$MYSQL_ROOT_PASSWORD" agent_cs_shop' \
  < backup_agent_cs_shop_YYYYmmdd_HHMMSS.sql
docker compose start api user-ui service-ui backstage-ui
```

### 9.2 Chroma 卷备份

```bash
# 找到 compose 创建的 Chroma 卷（形如 <项目名>_chroma_data）
docker volume ls | grep chroma

# 停止 API，避免 SQLite 写入中途打包
docker compose stop api

# 把卷内容打包到当前目录
docker run --rm \
  -v <项目名>_chroma_data:/data \
  -v "$PWD":/backup alpine \
  tar czf /backup/chroma_data_$(date +%Y%m%d_%H%M%S).tgz -C /data .

docker compose start api
```

恢复：

```bash
docker compose stop api
docker run --rm \
  -v <项目名>_chroma_data:/data \
  -v "$PWD":/backup alpine \
  sh -c 'rm -rf /data/* && tar xzf /backup/chroma_data_YYYYmmdd_HHMMSS.tgz -C /data'
docker compose start api
```

### 9.3 恢复顺序

1. 先恢复 MySQL；
2. 再恢复 Chroma 卷；
3. 启动 `api`，确认 `/api/health/ready` 为 200；
4. 启动三个前端，抽查登录、知识问答、订单查询与工单流转。

## 10. 反向代理 / TLS / 来源限制（生产必读）

默认端口只绑定 `127.0.0.1`。对外提供服务时，至少做到：

- 使用 Nginx / Caddy / Traefik 做 TLS 终止；
- 用户端可按域名公开；坐席台与后台管理建议单独域名 + SSO / Basic Auth / IP 白名单；
- 限制请求体大小、超时与并发，防止长对话拖垮 API；
- 保留 `X-Forwarded-*` 与 `X-Trace-Id`，便于排障；
- 不要直接暴露 MySQL 3306、Redis 6379、内部 MCP 端口。

Caddy 最小示例：

```caddyfile
cs.example.com {
    reverse_proxy 127.0.0.1:8501
}

agent.example.com {
    basic_auth {
        ops $2a$14$replace_with_your_hash
    }
    reverse_proxy 127.0.0.1:8502
}
```

API 与三个 Streamlit 的 CSP/安全响应头不同：API 由 FastAPI 中间件统一补；Streamlit 需要反向代理补 `X-Content-Type-Options`、`X-Frame-Options`、`Referrer-Policy` 等，并允许 Streamlit 所需的 `'unsafe-inline'` / `'unsafe-eval'`。

## 11. 上线检查清单

- [ ] `.env` 已填写全部必填项，且未提交到仓库；
- [ ] `docker compose ps` 五个容器均为 `healthy`；
- [ ] 知识库与意图示例索引已构建；
- [ ] `/api/health/live`、`/api/health/ready`、三个 `/_stcore/health` 均通过；
- [ ] 登录、知识问答、订单查询、退款确认、工单流转各完成一次冒烟；
- [ ] MySQL 与 Chroma 完成一次备份/恢复演练；
- [ ] 反向代理 + TLS + 来源限制已配置；
- [ ] `CS_API_DOCS=0`；多 worker 已配置共享限流 Redis；
- [ ] 日志保留策略与磁盘空间已确认；
- [ ] 发布产物已通过 `python scripts/check_release_artifacts.py dist/`。

## 12. 常见问题

| 现象 | 原因 / 处理 |
| --- | --- |
| `docker compose up` 报变量未设置 | `.env` 缺少 `MYSQL_ROOT_PASSWORD` / `CS_MYSQL_PASSWORD` / 四个 `CS_*_PASSWORD` |
| `api` 一直不 healthy | 看 `docker compose logs api`；常见原因是 MySQL 未就绪、`DASHSCOPE_API_KEY` 缺失或端口冲突 |
| 页面能开但对话 503 | 检查 `/api/health?deep=true`，确认 `DASHSCOPE_API_KEY` 与 MySQL |
| 知识问答总是转人工 | 未构建索引、embedding 不可用或重排降级；检查 `logs/agent_*.log` |
| 查订单/物流返回 `NOT_FOUND` | 未执行 demo seed，或接入了不含商城表的库 |
| 登录失败 | 四个 `CS_*_PASSWORD` 为空或不匹配；仓库没有默认口令 |
| Windows 构建慢 / 拉取失败 | 配置 Docker Desktop 镜像加速；重试 `docker compose build --no-cache` |
| 端口冲突 | 修改 `.env` 中的 `CS_*_PORT` / `CS_MYSQL_HOST_PORT` |

## 13. 安全基线

- `/docs`、`/redoc`、`/openapi.json` 默认关闭（`CS_API_DOCS=0`，均返回 404）；仅内网调试时显式打开。
- API 所有响应由中间件补：`X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`、`Referrer-Policy: no-referrer`、`Permissions-Policy`、`Content-Security-Policy: default-src 'none'; frame-ancestors 'none'`。
- Streamlit 三端不经过 FastAPI 中间件，需要反向代理补同名响应头。
- MySQL 口令 fail-closed：`config/mysql.yml` 默认 `user: cs_app`、`password: ""`、`allow_empty_password: false`；未注入 `CS_MYSQL_PASSWORD` 时连接层直接报错，不会用空口令连库。
- 容器非 root：Dockerfile 创建 UID 10001 的 `appuser` 并 `USER appuser`；日志卷与 Chroma 卷首次挂载时由 Docker 复制镜像内容。
- 多 worker：`CS_API_WORKERS=1` 时使用进程内滑动窗口；`>1` 时必须配置 `CS_API_RATE_LIMIT_REDIS_URL`，否则拒绝启动，避免真实上限被放大为 `rpm × workers`。
- 日志留存：启动清理默认关闭；只有显式设置 `CS_LOG_PRUNE_ON_STARTUP=1/true/yes/on` 才会按 `LOG_RETENTION_DAYS` 清理过期 `*.log`。手动入口 `python -m utils.logger_handler --prune-logs` 始终可用。
- 发布门禁：`python scripts/check_release_artifacts.py dist/` 会拒绝 `.env`、`logs/*.sql`、`*.dump`、`*.bak`、手机号/邮箱、明文 DSN、`Bearer <token>` 与 `sk-...`。
