# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 项目概述

面向电商业务的对话式归因分析平台。业务方用自然语言提问，Agent 自主取数、多维拆解、产出 HTML 报告。基于 deepagents + LangGraph 构建。

4 个模块：
- **insight-agent** — 核心 Agent 服务（FastAPI + WebSocket + deepagents Skill 工作区）
- **data-agent** — NL2SQL 服务，被 insight-agent 通过 SSE 调用取数
- **auth** — OAuth2 + PKCE 统一认证中心
- **dbmock** — 电商数仓 mock 数据生成器（5 层模型：维度 → 商品 → 营销 → 交易 → 行为）

## 常用命令

所有模块用 `uv` 管理依赖，`make` 封装常用操作。

### insight-agent（核心，端口 7300）

```bash
cd insight-agent
make install      # uv sync
make init_db      # 建库 + 建表 + sqlacodegen 生成 ORM
make run          # uv run -m app.main
```

热更新配置（不重启）：
```bash
curl -X POST http://127.0.0.1:7300/api/reload -H 'Authorization: Bearer <token>'
```

### data-agent（端口 8000）

```bash
cd data-agent
docker compose -f docker/compose.yml up -d   # 启动 Elasticsearch
uv sync
uv run -m app.scripts.init_db                 # 初始化元数据库
uv run -m app.scripts.build_meta_knowledge -c conf/meta_config.yaml  # 构建 ES 元数据索引
uv run main.py                                # 启动服务
```

### auth（端口 7100）

```bash
cd auth
make install    # uv sync
make run        # uv run -m app.main
```

### dbmock（离线数据生成）

```bash
cd dbmock
uv sync
uv run core/init_db.py               # 建表
uv run -m core.generators.main       # 生成数据（约 10w 订单）
```

数据量配置在 `dbmock/core/generators/settings.py`。

### 基础设施（insight-agent 依赖）

```bash
cd insight-agent/docker && docker compose up -d   # 启动 MySQL + Redis
```

### Lint

各模块均已配置 ruff + pyright：
```bash
uv run ruff check .
uv run pyright .
```

## 架构要点

### 模块依赖关系

```
dbmock ──→ data-agent ──→ insight-agent
auth ─────────────────────→ insight-agent（introspection 鉴权）
```

- insight-agent 不直接连数仓，通过 `db_query` 工具 → SSE 调 data-agent 取数
- insight-agent 的 auth 中间件调 auth 服务 `/api/introspection` 校验 Bearer Token
- WebSocket 连接用 Redis 临时令牌（GETDEL 一次性消费）代替 Bearer Token

### insight-agent 核心架构

[insight-agent/app/main.py](insight-agent/app/main.py) — FastAPI 入口，组装顺序：lifespan（日志 + 自动建表）→ 中间件（trace → auth → CORS）→ 异常处理器 → 路由

**关键分层**：
- `app/core/` — 基础设施：settings（OmegaConf）、database（SQLAlchemy async）、redis、http_client、log_setup（loguru JSONL）、中间件
- `app/services/chat_service.py` — 核心服务：`load_conversation_context()` + `run_agent_turn()`（while True 自动截断续接 + 压缩事件提取）
- `app/agent/agent.py` — Agent 单例：`create_deep_agent()` 组装 LLM + 工具 + Skill + 工作区后端
- `app/agent/tools/db_query.py` — SSE 调 data-agent，结果落 CSV/JSON 到工作区，只返回 5 行 preview 给 LLM
- `app/mappers/message_mapper.py` — Entity ↔ Schema ↔ LangChain Message 三向转换，纯函数
- `app/repositories/` — Repository 模式封装 DB/Redis 访问

**Agent 运行时组件**（`app/agent/agent.py`）：
- `CompositeBackend`：默认路由到工作区 `LocalShellBackend`，`/skills/` 前缀路由到 `FilesystemBackend`
- 工具：`db_query`、`return_file` + deepagents 内置（read_file/write_file/execute/task/todos）
- Skill：insight（归因方法论）/ docx / pdf / pptx / xlsx
- MCP：`MultiServerMCPClient`，支持 sse/stdio/ws/streamable_http 四种传输

**上下文管理（5 层）**：
- L0 系统层：每轮注入中文 business prompt + skills 元数据
- L1 短期记忆：`ctx.messages` 列表 + DB 双写
- L2 自动压缩：`SummarizationMiddleware`，按 `profile.max_input_tokens × 85%` 触发
- L3 长期记忆：`message` 表全量 + `context_compaction` 表摘要事件
- L4 工作区：大结果落盘，Agent 通过工具读，不直接进 prompt

**关键设计**：`context_seq` 单调递增——压缩后数组下标会变，但全局编号不变，前端第 N 条永远能定位 DB 同一行。

**WebSocket 流式**（`app/routers/api/chat.py`）：
- `_TurnStream` 上下文管理器：`asyncio.Event` 协作式取消 + 独立 `_listen_cancel` task
- 每 chunk 检查 `cancel.is_set()`，触发后 `generator.aclose()` 优雅退出
- 不能 kill 协程：会导致 LangGraph 内部状态半提交 + DB 事务未回滚

### data-agent 核心架构

[data-agent/main.py](data-agent/main.py) — FastAPI + SSE，自然语言 → SQL → 数仓查询。
- Elasticsearch 存储数仓元数据索引（表名、字段名、注释）
- `conf/meta_config.yaml` 配置表和字段信息
- 多 prompt 模板在 `prompts/` 目录下（generate_sql / correct_sql / filter_table_info 等）

### auth 核心架构

[auth/app/main.py](auth/app/main.py) — FastAPI，OAuth2.0 + PKCE (S256)。
- SQLite 存储（开发环境），用户/角色/权限 RBAC 模型
- 核心端点：`/api/authorize` → `/api/token` → `/api/introspection` → `/api/logout`
- 平台前端在 `auth/platform/`（React + Vite + Bun）

### dbmock 核心架构

[dbmock/core/init_db.py](dbmock/core/init_db.py) — 建表，[dbmock/core/generators/main.py](dbmock/core/generators/main.py) — 数据生成主调度。
- 5 批次生成：①静态维度（用户/店铺/类目/品牌等，从 seeds JSON 读取）→ ②商品维度（SPU/SKU）→ ③营销（活动/券）→ ④交易核心（10w 订单+支付+物流+退款）→ ⑤行为事件（PV/加购/收藏/搜索）
- 订单状态机：下单 → 85% 支付 → 95% 发货 → 98% 签收（10% 退款）
- 促销峰：618 ×8 / 双11 ×10 / 双12 ×5
- SCD Type 2 拉链表：用户/商品/店铺等维表维护 `start_date`/`end_date`/`is_current`

## 配置

所有模块用 OmegaConf 加载 YAML 配置 + `.env` 环境变量注入密钥。

- [insight-agent/configs/config.yml](insight-agent/configs/config.yml) — DB/Redis/模型/MCP/auth/data-agent 地址/端口
- [insight-agent/configs/.env.example](insight-agent/configs/.env.example) — 密钥模板
- 模型配置在 `lm_config.models` 下，当前默认 `deepseek-v4-flash`，可切换为 OpenRouter 等

## 文档

- [insight.md](insight.md) — 项目主文档（业务背景、场景演示、亮点难点、面试要点）
- [insight-agent/DOC.md](insight-agent/DOC.md) — insight-agent 详细开发文档（接口定义、Agent 组装、消息格式、接口实现）
- [insight-agent/change.md](insight-agent/change.md) — 改动记录
- [docs/diagrams/architecture.html](docs/diagrams/architecture.html) — 可缩放架构图
