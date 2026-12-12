# 运行手册（Runbook）

本手册面向本机开发、联调和日常运维。快速开始见仓库根 [`README.md`](../README.md)，架构见 [`ARCHITECTURE.md`](ARCHITECTURE.md)，Docker 细节见 [`DEPLOY.md`](DEPLOY.md)。

## 1. 启动前检查

```powershell
python --version                 # 建议 3.12
python -m pip install -r requirements.txt
python -m compileall -q agent api RAG admin model mysql utils scripts
```

必需条件：

- MySQL 8 已启动，`agent_cs_shop` 库已创建；
- 已注入 `CS_MYSQL_PASSWORD` 与四个 `CS_*_PASSWORD`；
- 已注入 `DASHSCOPE_API_KEY`（知识库构建、对话与 embedding 需要）；
- 首次运行已执行 `python -m mysql.init_schema`；
- 需要知识问答时，已执行两个索引构建脚本（见第 5 节）。

## 2. 本地启动

四个终端按顺序执行：

```powershell
# 终端 1：对话 API（8000）
python run_api.py

# 终端 2：用户端（8501）
python run.py

# 终端 3：人工坐席台（8502）
python run_service.py

# 终端 4：后台管理（8503）
python run_back_stage.py
```

启动后可在另一个终端自检：

```powershell
python run_api.py --check   # 探测 /api/health/live
python run.py --check       # streamlit / DASHSCOPE_API_KEY / API 存活 / 必需路径
```

换端口或远程模式：

```powershell
python run_api.py --port 8100 --reload
python run.py --port 8601 --headless --address 0.0.0.0
python run_service.py --port 8602 --headless
python run_back_stage.py --port 8603 --headless
```

> 坐席台与后台管理包含全量会话、工单和审计，默认只监听 `127.0.0.1`。不要直接把 8502/8503 暴露公网；对外必须经过反向代理 + TLS + 来源限制。

### 2.1 初始化数据库

```powershell
python -m mysql.init_schema      # 幂等建表 + 增量迁移
python -m scripts.seed_demo      # 可选：演示数据，接真实库时不要执行
```

`init_schema` 只建表，不创建数据库；库不存在时先手工建库或由 Docker MySQL 初始化。

## 3. 健康检查

### 3.1 API

```powershell
Invoke-RestMethod http://127.0.0.1:8000/api/health/live
Invoke-RestMethod http://127.0.0.1:8000/api/health/ready
Invoke-RestMethod "http://127.0.0.1:8000/api/health?deep=true" | ConvertTo-Json -Depth 6
```

| 接口 | 含义 | 失败处理 |
| --- | --- | --- |
| `/api/health/live` | 进程存活，不探依赖 | 404/连接失败：API 未启动或端口不对 |
| `/api/health/ready` | `orchestrator` + `mysql` 关键依赖全通过才 200 | 503：看 `dependencies` 中哪项非 `ok` |
| `/api/health` | 汇总全部依赖；默认读快照缓存 | `degraded` 通常是非关键依赖失败 |
| `/api/health?deep=true` | 强制重探，绕过缓存 | 排障时使用 |

`decision_model=degraded`、`dashscope=degraded` 不一定是故障：

- 8090 未启动时路由下沉大模型，属预期；
- 缺 `DASHSCOPE_API_KEY` 会导致对话不可用或 503，需要补 key。

### 3.2 三个 Streamlit

```powershell
Invoke-WebRequest http://127.0.0.1:8501/_stcore/health -UseBasicParsing
Invoke-WebRequest http://127.0.0.1:8502/_stcore/health -UseBasicParsing
Invoke-WebRequest http://127.0.0.1:8503/_stcore/health -UseBasicParsing
```

返回 200 且内容为 `ok` 即进程存活；页面对 API 的依赖要另看 8000 的 `/api/health/live`。

## 4. 日志

日志根目录 `logs/`（已被 `.gitignore` 忽略），按 logger 名和日期分文件：

| 文件 | 来源 | 典型内容 |
| --- | --- | --- |
| `logs/api_YYMMDD.log` | `api/*` | 启动、鉴权、限流、错误码、trace |
| `logs/agent_YYMMDD.log` | `agent/*` | 路由层、工具调用、RAG 检索、自检、转人工 |
| `logs/frontend_YYMMDD.log` | 用户端 | 页面异常、API 调用失败、轮询 |
| `logs/service_YYMMDD.log` | 坐席台 | 接管、工单状态、会话消息 |
| `logs/admin_YYMMDD.log` | 后台管理 | 登录、权限、审计、数据库自检 |
| `logs/mysql_YYMMDD.log` | 建表/迁移 | 建表、增量迁移、连接失败 |

```powershell
Get-ChildItem logs | Sort-Object LastWriteTime -Descending | Select-Object -First 10
Get-Content .\logs\api_$(Get-Date -Format yyMMdd).log -Tail 100
Get-Content .\logs\agent_$(Get-Date -Format yyMMdd).log -Tail 100 -Wait
Select-String -Path .\logs\*.log -Pattern "ERROR|Traceback|handoff|bm25_fallback"
```

日志格式：`时间 - logger - 级别 - 文件:行号 - 消息`。请求排障优先用响应头 `X-Trace-Id` 或日志里的 `trace=` 串起来；组件报错会先脱敏再落盘。

日志留存：

- 默认保留天数 `LOG_RETENTION_DAYS=14`；
- 启动清理默认关闭，只有 `CS_LOG_PRUNE_ON_STARTUP=1/true/yes/on` 才在启动时清理过期 `*.log`；
- 手动清理：`python -m utils.logger_handler --prune-logs`。

## 5. 知识库与意图示例索引

仓库不附带 `chroma_db/`。首次运行、知识文件更新或切分策略变化后执行：

```powershell
python -m utils.knowledge_base_builder --rebuild       # agent collection
python -m utils.intent_example_builder --rebuild       # intent_examples collection
```

- 构建会调用 DashScope embedding，需要 `DASHSCOPE_API_KEY`；
- 生成 `chroma_db/` 与 `md5.text`，两者均已被 `.gitignore` 忽略；
- 只校验意图示例：`python -m utils.intent_example_builder --validate`；
- 没有索引时 API 仍可启动，但知识问答会降级或转人工。

Docker 环境下的重建方式见 [`DEPLOY.md`](DEPLOY.md) 第 3.3 节。

## 6. 备份与恢复

### 6.1 MySQL

```powershell
# 备份
mysqldump -h 127.0.0.1 -P 3306 -u root -p `
  --single-transaction --routines --triggers `
  agent_cs_shop > backup_agent_cs_shop.sql

# 恢复（先停四个应用进程，避免连接池写入）
mysql -h 127.0.0.1 -P 3306 -u root -p agent_cs_shop < backup_agent_cs_shop.sql
```

### 6.2 Chroma 目录

Chroma 是 SQLite + 二进制段文件。复制前先停 API：

```powershell
Copy-Item -Recurse chroma_db chroma_db_backup_YYYYmmdd
```

恢复时先停 API，再用备份目录覆盖 `chroma_db/`。如果知识文件有更新，优先重新执行索引构建，而不是手工拼文件。

### 6.3 Docker 卷

```powershell
docker compose exec -T mysql sh -c `
  'mysqldump -uroot -p"$MYSQL_ROOT_PASSWORD" --single-transaction --routines --triggers agent_cs_shop' `
  > backup_agent_cs_shop.sql

docker compose stop api
docker run --rm -v <project>_chroma_data:/data -v ${PWD}:/backup alpine `
  tar czf /backup/chroma_data_$(date +%Y%m%d_%H%M%S).tgz -C /data .
docker compose start api
```

恢复前先停 `api`，清空卷内容再解包；详细步骤见 [`DEPLOY.md`](DEPLOY.md) 第 9 节。

## 7. 常见故障处理

| 现象 | 首查 | 处理 |
| --- | --- | --- |
| 8000 启动失败/端口占用 | `Get-NetTCPConnection -LocalPort 8000` | 换 `--port` 或结束占用进程 |
| 用户端白屏/`BOOT-xxxx` | `python run_api.py --check` | 先启动 API，再启动 `run.py` |
| `/api/health/ready` 503 | `Invoke-RestMethod /api/health?deep=true` | 检查 `orchestrator` / `mysql`；缺 key 或库未连上最常见 |
| `decision_model=degraded` | 8090 `/health` | 预期降级，可忽略；需要路由全层验证时再启动 8090 |
| MySQL 建表失败 | `config/mysql.yml`、`CS_MYSQL_*` | 确认库存在、账号权限、字符集 utf8mb4 |
| 退款/订单返回 `NOT_FOUND` | 商城侧表与 seed | 本机跑 `python -m scripts.seed_demo`；真实库按 `DEPLOY.md` 接入 |
| RAG 检索一直转人工 | `logs/agent_*.log` 的 `bm25_fallback` / `search_error` | 检查索引是否构建、embedding 是否可用、`max_distance` 与重排状态 |
| 登录失败 | `config/auth.yml`、环境变量 | 四个 `CS_*_PASSWORD` 必须非空；无内置默认口令 |
| 报告中文乱码 | 终端编码 | 设 `PYTHONUTF8=1`、`PYTHONIOENCODING=utf-8` 后重跑 |
| 坐席台看不到会话 | `handoff_records` | 确认编排已产生 `queued` 记录；检查 `session_messages` 与坐席工号 |

## 8. 升级与回滚

```powershell
# 拉取新代码后
python -m pip install -r requirements.txt
python -m mysql.init_schema
python -m compileall -q agent api RAG admin model mysql utils scripts

# Docker
docker compose build
docker compose up -d
docker compose ps
```

回滚原则：

- 应用回滚：切回上一个镜像 tag 或 git tag，保留数据库卷；
- 数据库迁移：`mysql.init_schema` 只做增量迁移；回滚前先备份；
- 配置回滚：保留上一版 `.env` 与 `config/*.yml` 的副本，但不要把真实口令提交到仓库。

## 9. 上线检查清单

- [ ] 四个进程能在干净环境按 README 启动，端口与入口文件一致；
- [ ] `/api/health/live`、`/api/health/ready`、三个 `/_stcore/health` 均符合预期；
- [ ] 知识库与意图示例索引已构建，检索/路由冒烟通过；
- [ ] 没有提交 `.env`、日志、密钥、`__pycache__`、`chroma_db/`；
- [ ] 反向代理 + TLS + 来源限制已配置，8502/8503 未直接暴露公网；
- [ ] `CS_API_DOCS=0`，多 worker 已配置共享限流 Redis；
- [ ] MySQL 与 Chroma 至少完成一次备份/恢复演练；
- [ ] 已运行 `python scripts/verify_repo_content.py` 且结果为 `PASS`。
