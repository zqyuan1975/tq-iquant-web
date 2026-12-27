# 平台自检（platform selfcheck）

每次迭代、每次出包前的**只读门禁**：跑一遍接口层 / 数据层 / 系统层的一致性检查，
输出结构化报告与可读摘要，并与上一次结果做 diff，让问题以清单形式浮现。

## 1. 怎么跑

```powershell
# 主入口（进入 main/ 后以模块方式运行）
cd main
.\.venv\Scripts\python.exe -m core.selfcheck

# 仓库根的本地便捷包装（main/scripts/ 被 .gitignore 忽略，不随仓库分发）
main\.venv\Scripts\python.exe main\scripts\selfcheck.py
```

常用参数：

| 参数 | 作用 |
| --- | --- |
| `--strict` | 提示项也视为不通过（退出码 1），适合发布门禁 |
| `--probe` | 额外访问本地后端 `/health`、`/api/system/db-pool` 与 QMT 桥 `/ping`（默认**不发起任何网络请求**） |
| `--no-diff` | 不与上一次报告比较 |
| `--no-write` | 只输出结论，不落盘（本地快速试跑） |
| `--json` | 把完整报告 JSON 打到 stdout（脚本消费） |
| `--quiet` | 只打印一行结论 |
| `--root PATH` | 指定工作区根（默认从模块位置推导） |
| `--reports-dir PATH` | 指定报告根目录（默认 `<root>/logs/selfcheck`） |
| `--api-base URL` | `--probe` 时的后端地址（默认读 `main/data/runtime/server.json` 的实际端口） |
| `--bridge-base URL` | `--probe` 时的桥地址（默认读 `config.yaml` 的 `iquant_bridge.live.base_url`） |

**只读边界**（硬约束）：不写业务库、不写配置、不下单、不启停实盘会话、默认不打行情
探针。SQLite 一律以 `mode=ro` 打开，路径不存在时报错而**不会新建空库**。唯一写入的是
报告目录（`logs/` 已被 gitignore）。

## 2. 报告在哪

```
logs/selfcheck/<YYYYmmdd-HHMMSS>/
├── report.json    全量结构化结果（机器读）
├── summary.md     可读摘要（人工看）
└── diff.json      与上一次的差异（新增 / 已修复 / 仍在）
```

- 目录名即运行时间；同一秒重复运行会自动追加 `-2`、`-3`。
- `report.json` 的 `schema` 固定为 `tq-platform-selfcheck`，`findings[].key` 是稳定
  指纹，跨运行不变，diff 依赖它。
- `summary.md` 按三级归类分段，并在末尾列出「新增 / 已修复 / 严重级变化」。

## 3. diff 语义

`diff.json` 以 `key` 做集合比较：

- `new`：本次有、上次没有（首次运行时全部记为新增，`first_run=true`）。
- `fixed`：上次有、本次没有。
- `persisting`：两次都有（`severity_changed` 单独列出级别变化，例如 hint → risk）。

基线取 `<reports-dir>` 下目录名**早于本次**的最新一份报告；`--no-diff` 时跳过比较。
建议保留历史目录（或至少在出包机器上保留最近若干次），否则 diff 退化为首次运行。

## 4. 退出码与三级归类

| 退出码 | 含义 |
| --- | --- |
| `0` | 通过（无阻断、无风险；`--strict` 下也要求无提示项） |
| `1` | 存在「风控或资金失效」级问题（或 `--strict` 下有提示项） |
| `2` | 存在「阻断使用」级问题 |
| `3` | 工具自身异常（不是平台问题，但同样不能当成通过） |

三级归类：

- **阻断使用**：工具/平台直接不可用。后端应用无法枚举路由、前端调用后端不存在的
  接口、HTTP 方法不匹配、`/api/{path:path}` 兜底缺失、配置或模板 YAML 不可解析、
  alembic 多头或库版本无法对齐。
- **风控或资金失效**：能跑但账不清。对账差异仍 pending、账户快照 `created_at` 与
  `captured_at` 语义错乱、日线与 1m 收盘大面积偏离、近 24 小时窗口内日志出现
  `database is locked` / `QueuePool limit` / `CRITICAL`、命令单已提交长时间未回报、
  连接池占满、桥不可达、封装产物来自脏工作区或前端入口哈希与源码不一致。
- **仅提示不一致**：口径漂移或待办。后端有路由前端无入口、配置/模板/代码默认值三方
  差集、分钟缺口台账缺行或仍有影响判定条目、分钟库陈旧、对账报告陈旧、延迟委托滞留、
  封装版本/提交漂移。

## 5. 检查项清单与判据

### 接口层（`interface`）

| 检查项 | 判据 |
| --- | --- |
| `route_enumerate` | 模块级 import `core.main:app` 枚举路由（不启 lifespan），数量与展开结果入报告 |
| `catch_all` | 必须存在 `/api/{path:path}`（GET/POST 等），缺失为阻断 |
| `health_route` | `/health` 与 `/api/health` 存在性（`--probe` 依赖），缺失为提示 |
| `frontend_backend_contract` | `web/src/api/*.ts` 的 `api.get/post/...` 与 `EventSource(...)` 归一后与后端路由比对：调用了但后端没有 → 阻断；路径有但方法不匹配 → 阻断；后端有前端无入口 → 提示 |

路径归一：前端 `` `/stock-pools/tdx/${code}/stocks` `` 与后端
`/api/stock-pools/tdx/{code}/stocks` 都归一为 `/api/stock-pools/tdx/{}/stocks` 再比较。

### 数据层（`data`）

| 检查项 | 判据 |
| --- | --- |
| `minute_schema` | `minute_meta.schema_version` 必须等于代码口径（当前 `2`），否则风险 |
| `minute_gap_ledger` | 以台账最新交易日为基准：台账代码数少于库内该源代码数 → 提示；库内有源未登记 → 提示；`affects_judgment` 条目 → 提示；台账落后于库最新交易日 → 提示 |
| `minute_freshness` | 最新 1m 日期超过 5 天 → 提示（下载器可能未运行） |
| `daily_vs_minute` | 抽样（间隔取样，最多 120 只）比较 TDX `.day` 最后一条收盘与分钟库同一交易日末根 1m 收盘；偏离 > 0.5% 记不一致，超过 20% 为风险；有效样本不足 20 只则跳过 |
| `snapshot_time_semantics` | 近 7 天 `live_account_snapshots` 中 `created_at` 与 `captured_at` 相差 > 60s → 风险；`captured_at` 位于未来 → 风险 |
| `reconciliation` | `live_reconciliation_diffs` 中 `status='pending'` → 风险；对账报告超过 7 天 → 提示；完全没有报告 → 提示 |
| `external_signal_ledger` | `status='injected'` 但 `order_ids` 为空 → 提示；槽位 pending → 提示；槽位 injected 但 `injected_at` 为空 → 风险 |
| `order_sheet_ledger` | `chan_order_sheet` 中 `submitted` 超过 60 分钟 → 风险；`approved` 超过 1 天 → 提示；存在 rejected → 提示 |
| `deferred_orders` | `live_orders` 中 `deferred` 超过 30 分钟 → 提示 |
| `index_pool_coverage`（2026-12-25） | 按期次（`effective_from`）统计当日仍在池行数 < 名义成分数 × `pool_member_guard.min_ratio`（默认 95%）→ `index_pool_period_short`（最新一期为风险、历史期为提示）；最后一期区间全部闭合且超 `period_gap_days`（默认 30）无新期次 → `index_pool_period_gap`（风险）。守卫关闭或无名义成分数则跳过。详见 `docs/用户使用说明.md` §15.5 |

时间口径：`live_orders` / `chan_order_sheet` 的时间列是 UTC，按 SQLite
`datetime('now')` 比较；`live_account_snapshots` 是上海墙钟 naive，按本地时间比较。

### 系统层（`system`）

| 检查项 | 判据 |
| --- | --- |
| `alembic_heads` | 解析 `main/alembic/versions/*.py` 的 `revision` / `down_revision` 构图；head 数 ≠ 1 → 阻断；库内 `alembic_version` 不在脚本集合 → 阻断；落后于 head → 风险；无 `alembic_version` 表 → 阻断 |
| `config_drift` | `config.yaml` / `packaging/config.template.yaml` / 代码 `_defaults()` 三方键集比较（缺失/多余/漂移均为提示）；`iquant_bridge.live|simulation.base_url` 端口不是 8790 → 提示 |
| `log_scan` | `logs/core.log` 与 `core.log.1` 尾部 512KB，按行首时间戳分窗口：近 24 小时内 `database is locked` / `QueuePool limit` / `CRITICAL` → 风险；`Traceback` 近 24 小时内 ≥ 20 次 → 提示，≥ 100 次 → 风险。**窗口外的历史命中降为提示**，detail 保留「共命中 N 次 + 最近一次时间」，不删日志 |
| `db_pool` | 仅 `--probe`：`/api/system/db-pool` 的 `in_use >= pool_size` → 风险；有 overflow → 提示 |
| `liveness` | 仅 `--probe`：后端 `/health` 不可达 → 提示；桥 `/ping` 不可达 → 风险 |
| `build_parity` | `dist/tq-iquant` 存在时：缺 `build-info.json` → 风险；`git_dirty != false` → 风险；包内 `_internal/web/dist/index.html` 与 `web/dist/index.html` 哈希不同 → 风险；`app_version` 与 `packaging/app-version.iss` 不一致、`git_commit` 与当前 HEAD 不同 → 提示。产物目录不存在则跳过 |

`log_scan` 的窗口长度由 `config.yaml` 的 `selfcheck.log_scan_window_hours` 控制（默认
`24`，单位小时；非法值或 `<=0` 回落 24）。行首没有时间戳的行无法排除，按窗口内处理。

## 6. 接进出包流程

在出包脚本（或 CI）里把自检放在构建之前，非零即中止：

```powershell
# 出包前门禁（不探网络）
cd main
.\.venv\Scripts\python.exe -m core.selfcheck --strict
if ($LASTEXITCODE -ne 0) {
    Write-Host "平台自检未通过（退出码 $LASTEXITCODE），已中止出包。"
    exit $LASTEXITCODE
}
```

```powershell
# 打包后复检（含本地探针，确认后端与桥在线、连接池健康）
cd main
.\.venv\Scripts\python.exe -m core.selfcheck --probe
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
```

要点：

- **先自检、再打前端/出包**：`build_parity` 校验的是「现有产物与源码是否同源」，
  重新出包后哈希自然一致；把 `--strict` 放在 `npm run build` 与 `build_package.py`
  之前，可以在动手前发现配置/迁移/接口问题。
- 出包后建议保留报告目录，下一次运行才能给出「已修复 / 仍在」的 diff。
- 只想看结论不落盘：`--no-write --quiet`；机器消费：`--json`。

## 7. 误报与边界

- 自检**不判断业务正确性**：它只保证「接口对得上、账对得上、口径没漂」。
- `daily_vs_minute` 用 TDX 本地日线文件；盘中运行时日线尚未收盘，比较基准取日线文件
  的最后一个交易日，不会拿当天未完成的分钟数据比。
- 分钟缺口台账是「已知缺口的登记簿」：有影响判定的条目只作提示，不阻断——修复它需要
  重新下载/重标，不应阻塞出包。
- `build_parity` 依赖 `git` 可执行文件；取不到 HEAD 时只跳过提交漂移一项。
- 并行会话正在改代码时，接口层可能读到中间态（例如前端已调用、后端尚未合入）。此时
  以工具可用与自测通过为准，不要据此对平台下结论。
- 工具自身异常（退出码 3）与平台问题（1/2）严格区分：前者说明自检没跑完，不能当作
  通过，也不代表平台有故障。

## 8. 测试

```powershell
cd main
.\.venv\Scripts\python.exe -m pytest core/tests/unit/test_selfcheck_*.py -q
```

测试全部使用 `tmp_path` 合成库与目录：不读写真实 `dev.db`、分钟库、日志与 `dist/`；
并断言只读性（不存在的库不会被创建）与真实路由枚举（兜底路由存在、路由数 > 100、
include_router 的子路由不会出现重复前缀）。
