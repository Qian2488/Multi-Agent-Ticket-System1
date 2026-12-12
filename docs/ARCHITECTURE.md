# 架构说明

本文描述当前代码基线的实际结构，面向开发、测试和运维。快速开始见仓库根
[`README.md`](../README.md)，部署与备份见 [`DEPLOY.md`](DEPLOY.md) 和
[`RUNBOOK.md`](RUNBOOK.md)，HTTP 接口契约见 [`API.md`](API.md)。

## 1. 组件总览

系统由四个应用进程、一个 MySQL、一个 Chroma 向量库和若干外部模型服务组成。四个应用进程
共用同一份代码，Docker 下也共用同一个镜像，只通过 `CS_CONTAINER_ROLE` 和启动命令区分角色。

```mermaid
flowchart LR
    subgraph Browser["浏览器"]
        U["用户"]
        A["人工坐席"]
        M["后台管理员"]
    end

    subgraph Front["Streamlit 前端"]
        UI["用户端 app.py<br/>:8501"]
        SA["坐席台 service_app.py<br/>:8502"]
        BA["后台管理 back_stage_app.py<br/>:8503"]
    end

    subgraph ApiProc["FastAPI 对话服务 :8000"]
        API["api/main.py<br/>鉴权 / 会话 / 限流 / 指标"]
        SVC["ConversationService<br/>api/service.py"]
        ORCH["编排器<br/>api/orchestrator.py"]
        GRAPH["LangGraph 图<br/>agent/agent.py"]
    end

    subgraph Data["数据与检索"]
        MYSQL[("MySQL 8<br/>agent_cs_shop")]
        CHROMA[("Chroma<br/>chroma_db")]
    end

    subgraph External["外部依赖（可降级）"]
        LLM["DashScope<br/>chat + embedding"]
        RERANK["DashScope TextReRank"]
        DEC["本地决策模型<br/>127.0.0.1:8090"]
        REDIS[("Redis<br/>可选")]
        LS["LangSmith<br/>可选"]
    end

    U --> UI
    A --> SA
    M --> BA
    UI -->|"POST /api/conversation"| API
    SA -->|"直接读写队列/工单"| MYSQL
    BA -->|"直接读写后台数据"| MYSQL
    API --> SVC --> ORCH --> GRAPH
    SVC --> MYSQL
    GRAPH --> MYSQL
    GRAPH --> CHROMA
    GRAPH --> LLM
    CHROMA --> LLM
    CHROMA --> RERANK
    GRAPH --> DEC
    SVC -.-> REDIS
    API -.-> LS
    UI -.->|"轮询人工回复"| MYSQL
```

关键边界：

- **用户端只做界面**，业务判断全部走 `POST /api/conversation`，页面不直接改业务 SQL。
- **坐席台和后台管理是内部工具**，直接通过 `mysql.mysql_connector` 读写工单、交接和后台表；
  它们不经过对话 API，但审计与权限在服务层统一处理。
- **对话 API 是唯一编排入口**：会话归属、历史、限流、落库、错误码统一在 API 层完成。
- Chroma 既存知识库 `agent` collection，也存意图路由示例 `intent_examples`。

## 2. 进程与入口

| 进程 | 入口 | 实际应用 | 默认端口 | 监听地址 |
| --- | --- | --- | --- | --- |
| 对话 API | `python run_api.py` | `api/main.py`（uvicorn） | 8000 | `config/api.yml` 的 `server.host`，默认 127.0.0.1 |
| 用户端 | `python run.py` | `app.py`（Streamlit） | 8501 | `run.py --address`，默认 127.0.0.1 |
| 人工坐席台 | `python run_service.py` | `service_app.py`（Streamlit） | 8502 | `run_service.py --address`，默认 127.0.0.1 |
| 后台管理 | `python run_back_stage.py` | `back_stage_app.py`（Streamlit） | 8503 | `run_back_stage.py --address`，默认 127.0.0.1 |

三个 Streamlit 进程通过 `CS_API_BASE_URL`（默认 `http://127.0.0.1:8000`）调用 API；
Docker 内该值指向 `http://api:8000`。所有进程默认只绑本机，生产必须经反向代理、TLS 和来源限制。

## 3. 一次对话的时序

```mermaid
sequenceDiagram
    autonumber
    participant U as 用户
    participant UI as 用户端 Streamlit
    participant API as FastAPI /api
    participant AUTH as utils.auth
    participant SVC as ConversationService
    participant G as LangGraph 编排
    participant R as 分层路由
    participant KB as RAG 检索
    participant M as 模型服务
    participant DB as MySQL
    participant H as 转人工

    U->>UI: 输入问题 / 点击快捷问题
    UI->>API: POST /api/conversation（会话短码 + 消息）
    API->>AUTH: 校验 user_sessions 会话与角色
    API->>DB: 读取业务会话、历史、确认令牌
    API->>SVC: respond(principal, payload)
    SVC->>DB: 校验会话归属 / 写入用户消息
    SVC->>G: ask_async(query, history, session)
    G->>R: router_node：规则 → 向量 → 决策模型 → 大模型
    R-->>G: primary_intent / secondary_intents / 置信度 / 缺失槽位

    alt 知识问答 KB_QA
        G->>KB: query_rewriting 后检索 search_knowledge_base
        KB->>M: embedding + rerank（失败走 BM25）
        KB-->>G: 片段 + 来源清单
        G->>M: retrieval_judge 判断依据是否充分
        alt 依据充分
            G->>M: RAG_answer_generation 生成带 [SN] 引用答复
            G->>M: answer_self_check 自检（硬错误才拦截）
            G-->>SVC: 答复 + sources
        else 依据不足 / 自检硬失败
            G->>H: handoff_node 转人工
        end
    else 订单 / 物流 / 退款 / 改期 / 投诉
        G->>DB: 通过工具查询或创建工单（参数化 SQL）
        G->>M: 槽位抽取 / 任务分解 / 确认话术
        G-->>SVC: 答复 + 工具记录（写操作需 confirm_token）
    else 闲聊 / 澄清
        G-->>SVC: 直接回复或追问缺失槽位
    end

    SVC->>DB: 写入 AI/人工消息、指标、审计字段
    SVC-->>API: answer / sources / handoff / pending_confirm
    API-->>UI: 统一响应（错误码与 trace_id）
    UI-->>U: 渲染答复、引用与转人工提示

    opt 已转人工
        H->>DB: handoff_records（status=queued）
        Note over DB,H: 坐席台读取队列并接管，状态变为 taken / closed
        UI->>DB: 轮询 session_messages 获取人工回复
    end
```

补充：

- 转人工和待确认是**业务结果**，HTTP 仍返回 200，通过响应里的 `handoff` /
  `pending_confirm` 表达；只有鉴权、限流、依赖不可用等才是 4xx/5xx。
- 每个请求带 `X-Trace-Id`（缺失时服务端生成），日志、工具记录和错误体共用同一个 trace。
- 单轮编排超时由 `config/api.yml` 的 `orchestration.timeout_s` 控制（默认 180s）；
  超时只结束 HTTP 等待，图内工具可能仍在执行。

## 4. LangGraph 编排图

`agent/agent.py::build_graph` 的实际拓扑：

```mermaid
flowchart TD
    START(["START"]) --> ROUTER["router<br/>分层路由"]
    ROUTER --> SUP["supervisor<br/>决定下一个节点"]
    SUP -->|"需转人工"| HANDOFF["handoff<br/>写 handoff_records"]
    SUP -->|"有队列任务"| DISPATCH{"dispatch"}
    DISPATCH --> RAG["rag_agent<br/>知识问答"]
    DISPATCH --> TOOL["tool_agent<br/>确定性工具"]
    DISPATCH --> QUERY["query_agent<br/>ReAct 只读查询"]
    DISPATCH --> TICKET["ticket_agent<br/>退款 / 投诉"]
    DISPATCH --> CHIT["chitchat<br/>闲聊"]
    DISPATCH --> CLARIFY["clarify<br/>补充槽位"]
    DISPATCH -->|"队列为空"| FINAL["finalize<br/>汇总答复"]
    RAG --> SUP
    TOOL --> SUP
    QUERY --> SUP
    TICKET --> SUP
    CHIT --> SUP
    CLARIFY --> SUP
    SUP -->|"子 Agent 越界回退"| ROUTER
    HANDOFF --> FINAL
    FINAL --> END(["END"])
```

- `supervisor` 只负责“下一个是谁”，条件边只做映射，便于审计和替换子 Agent。
- 子 Agent 完成后默认回 `supervisor`：多意图时继续执行剩余队列，队列为空自然进 `finalize`。
- 子 Agent 发现确定性越界（工具非法、意图不在范围、带单号却检索不到依据）时回 `router`
  重新分诊，受 `config/routing.yml` 的 `max_reroute_rounds` 限制（默认 2 轮）。
- 澄清后也回 `supervisor`，不丢弃多意图里的剩余任务。
- `ORDER_QUERY` 可由 `create_agent` 的 `query_agent` 承载（只读工具），写操作仍走确定性节点，
  避免模型自行确认退款/改期。

## 5. 分层意图路由（四层）

`agent/routing/pipeline.py` 按 **规则 → 向量 → 决策模型 → 大模型** 逐层判定，任一层命中即返回，
未命中才下沉；`routing.mode=legacy` 时直接走单次大模型分类，便于一键回滚。

| 层 | 实现/配置 | 依赖 | 命中与降级 |
| --- | --- | --- | --- |
| 规则 | `agent/routing/rule_layer.py` + `config/rules/intent_rules.yml` | 无（纯本地匹配） | 最高优先级、确定性；命中即返回，不调模型 |
| 向量 | `agent/routing/vector_layer.py` + `data/intent_routing/examples.jsonl` | DashScope embedding + Chroma `intent_examples` | 相似度 ≥ `hit_similarity` 且领先次高 ≥ `margin` 才直出；检索异常只跳过该层 |
| 决策模型 | `agent/routing/decision_client.py` | 本地 `127.0.0.1:8090`（`POST /v1/systemone`、`GET /health`） | 受 `gate` / `hit_confidence` / `hit_margin` 约束；超时、熔断、非 200 自动下沉 |
| 大模型 | `prompts/recognition_and_routing.txt` | DashScope 对话模型 | 仅兜底；置信度低于 `route_threshold`（`config/agent.yml`，默认 0.6）或需补槽位时转澄清/人工 |

层的开关与阈值都在 `config/routing.yml`：

- `routing.layers: {rule, vector, decision_model, llm}` 可单独关闭；关闭等价于该层永远未命中。
- `compound_markers` 命中时向量/决策层不抢答，交给大模型补全 `secondary_intents`。
- 冲突澄清由 `max_conflict_clarify` 限制；`conflict.display_names` 只对用户显示业务说法，
  不暴露内部标签。
- 环境变量 `ROUTING_MODE=legacy|layered`、`ROUTING_DECISION_BASE_URL=http://...` 优先级高于配置文件。
- 8090 决策模型是项目外进程。未启动时健康检查显示 `decision_model=degraded`，路由下沉大模型，
  属于预期降级，不是服务不可用。

## 6. RAG 链路

### 6.1 离线建库

```mermaid
flowchart LR
    DOC["data/ 知识文件<br/>txt / pdf / md / docx"] --> LOAD["utils.file_handler<br/>按 md5 增量"]
    LOAD --> SPLIT["动态切分<br/>100~500 字，去重"]
    SPLIT --> EMB["DashScope text-embedding-v4"]
    EMB --> COL[("Chroma collection agent<br/>chroma_db")]
    COL --> MD5["md5.text<br/>已入库文件指纹"]
```

重建入口：
- `python -m utils.knowledge_base_builder --rebuild`（知识库）；
- `python -m utils.intent_example_builder --rebuild`（意图示例）。
增量加载时去掉 `--rebuild`。
当前 `k=5`，`score_threshold=0.3`。重排关闭时用 `max_distance=1.15`；重排开启时用
`recall_max_distance=1.35` + `distance_gate=post`（当前 `rerank.enabled: true`）。

### 6.2 在线检索与生成

```mermaid
flowchart TD
    Q["用户问题"] --> RW["query_rewriting<br/>改写 + expansions"]
    RW --> SEARCH["search_knowledge_base"]
    SEARCH --> VEC["向量召回<br/>max(k*4, 40) 候选"]
    VEC --> KW["BM25 关键词补召回<br/>keyword_recall_top=3"]
    KW --> RR{"rerank 可用？"}
    RR -->|"是"| RER["DashScope TextReRank<br/>qwen3.7-text-rerank"]
    RR -->|"否 / 403 / 超时 / 熔断"| BM["BM25 + RRF 降级"]
    RER --> GATE["min_score + 截断到 k"]
    BM --> GATE
    GATE --> HIT{"有命中？"}
    HIT -->|"否"| EXP["用 expansions 逐条重检索"]
    HIT -->|"是"| JUDGE["retrieval_judge<br/>fully_supported / insufficient"]
    EXP --> JUDGE
    JUDGE -->|"insufficient"| RETRY["原话 + expansions 重检索重判"]
    JUDGE -->|"fully_supported"| GEN["RAG_answer_generation<br/>输出带 [S1] 引用"]
    RETRY -->|"仍不足"| HAND["转人工"]
    GEN --> CHECK["answer_self_check<br/>hard_fail 才拦截"]
    CHECK -->|"硬错误"| HAND
    CHECK -->|"通过 / 软失败"| OUT["答复 + sources"]
```

要点：

- 引用契约为大写 `[SN]`；生成漏标时只补检索返回的真实来源清单，不编造行内引用。
- 自检只有四类硬错误（事实冲突、无依据、安全越界、引用不可核验）才转人工；引用编号/格式
  类软失败放行，避免把 `fully_supported` 的答案误杀。
- 重排默认取 `config/rag.yml` 的 `rerank.enabled`；当前为 `true`，`CS_RAG_RERANK=0` 只影响当前进程。
  重排关闭且 `fallback.trigger_on_disabled=false` 时回到纯向量 + `max_distance` 旧口径。
  外部重排 403/超时会按 `bm25_fallback` 降级，发布说明必须写明这一点。
- 重排失败按 `bm25_fallback` 降级；降级也失败时保留 `vector_only` 顺序，不把异常抛给图。
- 单条候选送重排前按 `max_doc_chars` 截断；单次重排超时、熔断和最小保留条数都在
  `config/rag.yml` 的 `rerank` 段。


## 7. 人工接管

### 7.1 触发条件

- 路由置信度低于阈值，或需要补充关键槽位但用户无法提供。
- RAG 无命中、`retrieval_judge=insufficient`、答案自检 `hard_fail=true`。
- 工具连续失败、工具返回业务拒绝（如不满足退款条件）、参数非法且无法重试。
- 投诉类工单创建后固定转人工跟进；ESCALATE 意图直接进入人工队列。
- 子 Agent 越界重新分诊达到上限仍未解决。

### 7.2 数据流

```mermaid
sequenceDiagram
    participant G as 编排图 handoff_node
    participant T as escalate_to_human 工具
    participant DB as MySQL handoff_records
    participant SA as 坐席台 service_app
    participant MSG as session_messages
    participant UI as 用户端 app.py

    G->>T: reason / confidence / context_json
    T->>DB: INSERT status=queued, queue=human_cs
    DB-->>G: handoff_id
    SA->>DB: 读取待接管队列（含历史、路由、工具记录、引用）
    SA->>DB: 接管：status=taken, assigned_agent=工号
    SA->>MSG: 写入 sender_type=human 的回复
    UI->>DB: 轮询 session_messages
    UI-->>UI: 展示人工回复
    SA->>DB: 结束会话：status=closed
```

坐席台还负责工单流转（`tickets` / `ticket_events`）和数据看板；后台管理负责账号、角色、
审计（`agents` / `admin_audit_logs`）。写操作在事务内落审计，审计文本先脱敏再入库。
在线口径为 15 分钟内有服务端会话活动，坐席台与后台交互时节流刷新心跳。

## 8. 数据表清单

### 8.1 客服侧表（`mysql/schema_agent_tables.sql`，10 张）

| 表 | 作用 | 关键字段/约束 |
| --- | --- | --- |
| `tickets` | 工单主表 | `ticket_no` 唯一，状态 `new/processing/resolved/closed`，可关联订单 |
| `ticket_events` | 工单流转事件 | 记录 from/to 状态、操作人、明细，外键到 `tickets` |
| `refunds` | 退款申请 | `refund_no` 唯一；`open_flag` 保证同单只有一笔未结退款；`idempotency_key` 幂等 |
| `handoff_records` | 转人工记录 | `handoff_id` 唯一，`status=queued/taken/closed`，`context_json` 存完整上下文 |
| `appointments` | 预约 | `appointment_id` 主键，状态 `pending/booked/cancelled/done` |
| `appointment_events` | 预约变更事件 | 记录改期前后值，外键到 `appointments` |
| `session_messages` | 会话消息 | 用户/AI/人工共用；`(session_id, client_msg_id)` 唯一防重 |
| `conversation_sessions` | 业务会话登记 | 24h 可续期容器，状态 `active/closed/expired`，与登录态分离 |
| `user_sessions` | 登录会话 | 32 位随机短码，12h 有效；用户端与坐席台共用身份源 |
| `confirm_tokens` | 一次性确认令牌 | 退款/改期确认；Redis 可用时优先走 Redis，MySQL 兜底 |

### 8.2 后台管理表（`mysql/schema_admin.py`，2 张）

| 表 | 作用 | 关键字段/约束 |
| --- | --- | --- |
| `agents` | 坐席账号档案 | `agent_id` 主键、`account` 唯一；角色 `agent/supervisor/admin`，状态 `active/disabled` |
| `admin_audit_logs` | 后台关键操作审计 | 记录操作人、角色、动作、目标、结果与脱敏摘要 |

### 8.3 商城侧外部表（复用既有库，不在本仓库 DDL 内）

`user`、`sku`、`user_address`、`orders`、`order_item`、`payment`、`logistics`。
查订单、查物流、退款资格校验依赖这些表；`orders.id` 为 `BIGINT UNSIGNED`，`refunds` 外键
要求严格同类型。干净机器由 `docker/mysql-init/00_schema_shop.sql` + `scripts/seed_demo.py`
提供最小演示数据，接入真实商城库时不要执行 seed。

### 8.4 向量集合

| 集合 | 位置 | 用途 |
| --- | --- | --- |
| `agent` | `chroma_db/` | 知识库分片，RAG 检索 |
| `intent_examples` | `chroma_db/` | 路由向量层示例，`utils.intent_example_builder` 维护 |


> `chroma_db/` 不在仓库中；首次运行需要按 [`README.md`](../README.md) 或
> [`RUNBOOK.md`](RUNBOOK.md) 的说明构建两个集合。
## 9. 依赖分级与降级

| 依赖 | 级别 | 失败表现 | 处理 |
| --- | --- | --- | --- |
| 编排图 `orchestrator` | 关键 | `/api/health/ready` 503，对话接口依赖不可用 | 查看启动日志与 `/api/health?deep=true`；常见原因是模型 key/依赖缺失 |
| MySQL | 关键 | `ready` 503；工具、会话、落库失败 | 检查 `config/mysql.yml` 或 `CS_MYSQL_*`，确认库与账号 |
| Chroma | 非关键 | `/api/health` 显示 `degraded` | 知识问答可能转人工；可重建向量库 |
| DashScope chat/embedding | 非关键（但影响主链路） | 健康显示 `degraded`；对话可能 503 或降级 | 检查 `DASHSCOPE_API_KEY`、额度与网络 |
| 8090 决策模型 | 非关键 | `decision_model=degraded` | 路由下沉大模型，属预期 |
| Redis | 可选 | 确认令牌回退 MySQL `confirm_tokens` | 不配置 `CONFIRM_TOKEN_REDIS_URL` 即走兜底 |
| LangSmith | 可选 | 自动 no-op | 不影响对话与评测 |
| DashScope 重排 | 可选 | `bm25_fallback` | BM25 + RRF 降级继续检索 |

健康检查分三档：`/api/health/live` 只看进程存活，`/api/health/ready` 要求关键依赖全通过，
`/api/health` 汇总所有依赖并缓存 `health.cache_seconds`（`?deep=true` 强制重探）。

## 10. 运行边界与已知限制

1. **知识库需要自行构建**：仓库不附带 `chroma_db/`，首次运行必须执行
   `python -m utils.knowledge_base_builder --rebuild` 与
   `python -m utils.intent_example_builder --rebuild`；没有向量库时 API 可启动，
   但知识问答会降级或转人工。
2. **商城业务表不在本仓库 DDL 内**：订单、物流、支付、用户、SKU 等表来自既有商城库；
   干净环境请使用 `docker/mysql-init/` 与 `scripts/seed_demo.py` 的最小演示数据。
3. **8090 决策模型是项目外依赖**：未启动时分层路由自动下沉到 LLM，健康检查显示
   `decision_model=degraded`，不影响服务启动。
4. **重排服务可能不可用**：DashScope 重排返回 403 或超时时，检索自动降级到 BM25 +
   向量融合；日志会记录 `bm25_fallback`。
5. **本仓库不包含测试与评测资产**：如需扩展，请基于公开接口与模块自行补充测试；
   `scripts/verify_repo_content.py` 提供公开内容自检。
