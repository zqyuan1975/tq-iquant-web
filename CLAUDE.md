# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 项目概况

创懿私募基金量化投资平台 — 桥接通达信(TDX)回测数据与 QMT 通道实盘交易的单用户量化系统。无鉴权，所有接口直接可访问。

**权威业务规则文档**：[AGENTS.md](AGENTS.md) 记录了完整的业务规则、API 规范、并发模型与数据库设计。当前实现状态（模型、API 路由、引擎骨架、前端视图均已落地）见下方"实现状态"。

**完整设计文档**（实现时的依据）：
- [docs/system-plan-draft.md](docs/system-plan-draft.md) — 系统总体设计（81KB，含 44 个接口定义、数据库 schema、依赖图）
- [docs/implementation-plan.md](docs/implementation-plan.md) — 实施计划

## 核心架构（4 模块，2 个 Python 环境）

```
Core (main/, Python 3.13) ──HTTP──→ QMT 桥策略 (live/bridge/, QMT 客户端内 Python 3.6)
  └─ 同进程嵌入 TQ 模块（通达信，直接函数调用 + polars DataFrame）
Web 前端 (web/, Vue 3 + Vite) ←HTTP/SSE→ Core (FastAPI)
shared/ — tq_iquant_shared 包，被 main 和 live 共同引用
```

- **`main/`** — FastAPI Core + 嵌入式 TQ 模块。事件驱动引擎（polars 核心）。用 `uv` 管理依赖。
- **`live/`** — QMT 客户端内运行的桥策略（HTTP 桥，见 [docs/plans/0009-iquant-http-bridge.md](docs/plans/0009-iquant-http-bridge.md)）。QMT 自带 Python 3.6.8，桥代码须兼容 3.6（无 f-string 等需谨慎，纯标准库实现 HTTP 层）。用 `uv` 管理依赖（仅开发/验证脚本用，桥策略本身无第三方依赖）。
- **`shared/`** — `tq_iquant_shared` 包，通过 `[tool.uv.sources]` 路径依赖 `../shared` 引入。
- **`web/`** — Vue 3 + Vite + Pinia + axios + TypeScript。白色侧边栏+顶栏布局。

> **架构变更（2026-08）**：原 NATS 网关方案已废弃，Core↔QMT 改为 HTTP 桥（形态二：QMT 客户端内策略，`init` 阻塞主循环）。详见计划 0009。原 `live/iguant_gateway/` NATS mock 网关已删除。

### ⚠️ shared/ 兼容性硬约束

`shared/` 被 main(3.13) 和 live(3.7) 共同引用，**代码必须兼容 Python 3.7**：不可用海象运算符 `:=`、`match` 语句、pydantic v2。用 dataclasses 或 pydantic v1。改 `shared/` 时务必同时考虑两个环境。

### 通信拓扑

- **Core ↔ QMT**：HTTP + JSON（`127.0.0.1:8790`，QMT 客户端内桥策略），端点 `/ping`/`/order`/`/positions`/`/account`/`/orders`/`/deals`/`/quote`，鉴权 + 白名单 + 限额 + 审计。详见 [docs/plans/0009-iquant-http-bridge.md](docs/plans/0009-iquant-http-bridge.md)
- **Core ↔ 通达信**：同进程直接调用，polars DataFrame 进程内传递
- **Web ↔ Core**：HTTP（开发期 Vite proxy `/api` → `localhost:8000`）+ SSE 实盘实时推送（`GET /api/live/sessions/{id}/stream`）

## 开发命令

所有 Python 命令在 `main/` 目录下运行（`uv` 项目）；前端命令在 `web/` 目录下运行。

| 命令 | 说明 |
|---|---|
| `uv run uvicorn core.main:app --reload` | 启动后端 dev server（在 `main/`） |
| `uv run pytest` | 后端全部测试（在 `main/`，测试位于 `core/tests/`） |
| `uv run pytest core/tests/unit/` | 仅单元测试 |
| `uv run pytest core/tests/unit/test_position.py::TestName` | 运行单个测试 |
| `uv run alembic upgrade head` | 应用数据库迁移（在 `main/`） |
| `uv run alembic revision --autogenerate -m "msg"` | 生成新迁移 |
| `npm run dev` | 启动前端 dev server（在 `web/`，端口 5173） |
| `npx vitest` | 前端测试（在 `web/`，测试位于 `src/__tests__/`） |
| `npm run build` | 构建前端到 `web/dist/`（生产期由 FastAPI 托管） |
| `./manage.ps1 start` / `stop` / `restart` / `status` | 一键管理前后端（后端 8000，前端 5173） |

> 数据库：纯单用户本地工具，统一用 SQLite（`main/data/dev.db`），零配置，不切 PostgreSQL。

> 测试路径注意：AGENTS.md 写的是 `tests/`，实际位于 `main/core/tests/`。

## 实现状态（更新：2026-11-27）

**已实现（较完整）**：
- 51 个 SQLAlchemy 模型文件（79 张表，[main/core/models/](main/core/models/)）+ Alembic 迁移 114 个（head = `k5f6a7b8c9d0`，含缠论独立线 `chan_order_sheet`/`chan_backtest_run`）
- 21 个 API 路由模块 + `response.py` 注册到 [main/core/main.py](main/core/main.py)：stock-pools/formulas/strategies/backtest/live/system/status/tdx/incremental/market-gate/corporate-actions/investment-board/selection/capital/pairing/kline-coverage/chan 等，约 270 条路由
- **缠论投研/实盘独立线（2026-11-27，详见 AGENTS.md 同名小节）**：vendored `main/vendor/chan_v12/`（与 workbuddy 技能源 SHA256 双源同步守卫）+ `core/chan/` 8 服务文件（判据全部子进程隔离运行；纪律数值唯一出口 FROZEN_V12）+ `/api/chan` 19 路由 + `/chan-review`、`/chan-live` 两页；数据连接唯一通道＝平台 TQ SDK（免费本地 tqcenter，锚定 `tdx_path`），禁 17709 端口路径与收费版 API
- QMT 通道 `HttpBridgeDispatcher`（[main/core/engine/http_bridge_dispatcher.py](main/core/engine/http_bridge_dispatcher.py)）+ 行情通道 `BarPoller`（[main/core/engine/bar_poller.py](main/core/engine/bar_poller.py)）+ 桥策略 `live/bridge/iquant_bridge.py`（真机验证过，订单匹配键 `m_strOrderRef` 等已定案）；掘金桥 `goldminer_bridge.py` 同构协议
- 同花顺 UI 执行通道 `ThsUiDispatcher`（可选，`ths_ui.enabled`；UIA 切「资金股票/当日委托」+ 剪贴板取数，Windows 内置 OCR 自动过复制验证码；`query_quote/query_calendar` 复用 TQ；无备注列，Core 走 legacy 模糊匹配）。双模式 `execute_mode`：`file_builtin`（默认，文件交接层 `core/engine/live/file_handoff.py`——signal/decision/risk 落 JSONL、place_order 入 `orders.jsonl` 秒回 None、内置执行线程按 `execute_interval_seconds` 消费指令、回执落 `results.jsonl`）/ `direct`（同步直呼原行为）
- 通达信 TQ 交易通道 `TdxTqDispatcher`（[main/core/engine/tdx_tq_dispatcher.py](main/core/engine/tdx_tq_dispatcher.py)）：`tq.stock_account` / `query_stock_asset` / `query_stock_positions` / `query_stock_orders` / `order_stock`，与回测取数共用同一条 TQ 连接；委托表无备注列且无时间列 → `supports_remark=False`，下单后回查 `Wtbh` 认领并在进程内记录提交时间供 legacy 模糊匹配；半自动「下单确认」模式显式拒单告警
- 实盘引擎按会话可选：`live_sessions.engine`（iquant/goldminer/tdx/ths，NULL=历史会话按全局默认解析：`tq_trade.default_engine` 优先（SystemConfig 可配，默认 tdx），未配置回退旧行为 `ths_ui.enabled` 判定；miniQMT 通道已移除，历史 qmt 会话经 `session_engine` 白名单回退到默认引擎），`/api/live/channel` 返回引擎清单与配置状态，`/api/live/sessions/{id}/start` 按会话引擎装配 dispatcher
- 引擎层全 TDD 实现：`BacktestEngine.run` 完整逐 bar 回测；`LiveEngine` 实盘主链路（订单状态机 + /deals 回填 + 三段式周期 1m 边界/1d 14:30/1w·1mon 通达信 + B5 SSE 五类事件流 + E5/E6 熔断 + D3 对账告警）已接线。`SignalEngine` 为未接线的冗余壳（信号走 `strategy_context` + `Portfolio.on_bar` 直接求值）
- TQ 模块（[main/core/tq/](main/core/tq/)）data/formula/utils 已对接通达信真机可用；`tdx_path` 从 config.yaml 读取
- 前端 11 个视图 + 路由 + API 客户端 + 布局（Backtest/Formulas/LiveSessions/Portfolios/StockPools/SystemConfig/ForwardTest/...；市场门控状态卡在备选股池页）

**当前缺口**（实时状态见 [docs/live-flow-checklist.md](docs/live-flow-checklist.md) 与 [docs/implementation-plan.md](docs/implementation-plan.md)）：
- 实盘印花税：卖出侧按组合费率补算（`OrderMachine._stamp_duty_for`，默认 0.05%，与佣金补算同口径）；`/deals` 自带印花税字段仍不采信（待真机核对），不是「恒 0」。D3 对账自动校准待真机跑顺放开
- 首页仪表盘前端页、监控/告警骨架、conftest `dependency_overrides` 字符串 key、`data_feed.py`（功能由 backtest.py 直接调 `TQData`/`TQFormula` 覆盖）

**配置链（已修复）**：[main/core/db.py](main/core/db.py) 与 [main/alembic/env.py](main/alembic/env.py) 均从 [core.config.load_config()](main/core/config.py) 读 `database.sqlite_path`（默认 `data/dev.db`，相对 `main/` 解析为 `main/data/dev.db`），与 `config.yaml` 一致。db.py 逐连接开启 `PRAGMA foreign_keys=ON` 让 ondelete 生效。纯单用户本地工具，数据库就 SQLite 一条路，不切 PostgreSQL。

## 关键约定（非显而易见，易遗漏）

- **统一响应格式**：`{ "code": 0, "message": "ok", "data": {...} }`，code=0 成功，非 0 错误。前端 `ApiResponse<T>` 已定义于 [web/src/api/index.ts](web/src/api/index.ts)。
- **股票代码**：统一带后缀（如 `000001.SZ`），通达信规范；校验见 [shared/tq_iquant_shared/stock_utils.py](shared/tq_iquant_shared/stock_utils.py)
- **复权**：回测默认 `exact`（不复权取数 + 不复权真实执行价 + 公司行为强制入账，与实盘同口径）；`front/back/dual` 仅历史兼容，`dual`＝信号不复权 + 后复权记账
- **时区**：所有时间按 Asia/Shanghai 处理
- **T+1**：回测强制 T+1，实盘实时查可用股数
- **信号优先级**：风控信号（止损/止盈/移动止损）> 公式信号（OPEN/ADD/REDUCE/CLOSE）
- **资金模型**：策略资金占比是持仓上限（非预分），多策略上限之和可超 100%
- **熔断**：max_drawdown 触发次日恢复（累计 3 次转手动）；daily_loss_limit 当日暂停次日恢复。熔断期间不清仓，仅暂停新开仓
- **主从策略**：从策略只能买入主策略当前持有的同一只股票；主策略清仓（含该股）后从策略不可新开仓但存量可自行卖出
- **数据库迁移**：用 Alembic，禁止手动改表结构。
- **并发**：回测同步内联执行 + 全局锁 `_BACKTEST_LOCK`，同一时刻最多 1 个（并发启动返回 HTTP 409）；实盘最多 4 个会话（`MAX_ACTIVE_LIVE_SESSIONS=4`），并发约束为「同引擎类型同时仅 1 个（C1）+ 同资金账户键独占（C2）」，start/stop 经 `_START_LOCK` 串行化防双引擎。实盘主池（bar/approve/submit/收割）与 deals 池（5s 回填）为独立单 worker 线程池，跨池记账由引擎级 `_book_lock`（RLock）串行化（锁序 `_book_lock` → `get_tdx_lock`）。回测与实盘互不互斥，共享的通达信 TQ（C 扩展非线程安全）由 `core/tq/utils.py` 全局锁串行化；实盘 TQ 回调线程方案已废弃，实际为 HTTP 拉取轮询

## 开发范式

**TDD**：先写测试再写实现（pytest 后端 + vitest 前端）。引擎单元测试用 Mock 数据，无需连接通达信。

**开发顺序**（设计文档第 10 章有依赖图）：基础设施 → 数据层 → TQ 模块 → 核心引擎 → 回测 → 实盘 → 收尾。
