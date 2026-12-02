# 缠论 vendored 差异清单（对齐 v1.2）

解冻日期：2026-12-02。此文档记录 `main/vendor/chan_v12/**` 相对原包
`D:\project\chan-woolfolk-quant_v1.2` 的**有意差异**，供以后升级原包时逐项人工比对。
不在清单内的差异视为漂移，应先补救再升级。

同步基线：`main/core/tests/unit/test_vendor_sync.py` 的 `BASELINE_SHA256`。
本轮更新文件：

| 文件 | 新 SHA256（2026-12-02 收尾后，均按 LF 归一化） |
|---|---|
| strategy/discipline_config.py | 76605ee246f44e3069ae52c694b2d8b903351e419272940637fc263de957b842 |
| strategy/buy_points.py | f7e9c980af51a6862bea51910126b287f8a1cc17bac5dbb6fdaf17f8aee38e5f |
| strategy/holdings.py | 5fec5ecd0851ac5da4c9c22e9f03abd73f3e4e5f1524070b93097cba0c102989 |
| strategy/entry_gates.py（新增） | cc809aa2008740e52ed58d2fe30992f7808f6f44029926df7c936fd8a78cff08 |
| strategy/three_step.py | 11917d2247597be8c2df96726defa1c965febedaffd331c2358a61995dc2e4b9 |
| core/chan.py（2026-12-02 复盘中枢修复） | b32a993cd5d962ebfca3395e3e1303f480feaec9430e56d5368ab3d974f33983 |
| strategy/risk.py | e5d28123f70d24bfb83faf52268446a27d03bb1e18a45e2ec09edfa07c027585 |
| backtest/backtest_engine.py | cb3041d823a9cec0337fb24556ba64d9b345ac2e44acb99853b846af77d3ed37 |
| reports/report_builder.py | 3b1c4bbb38964fa7352a92eef8e10eb2c6a07b918e695a877b4517392e1cc94e |
| cache_guard.py | bbeb902f26c2c10946f97f002f0d50a5571f59de9275889ac4796eb890a6ea44 |
| config.yaml（本机忽略文件，不参与哈希锚定） | 940f174b1056582e0d2b13c3ff005baa944c2626f3db9d914873890cb2ce9330 |

其它指纹断言：`test_chan_scope_guard.py` 只断言 `screening.py` 里的数据下限文本
（60/30 根），本轮未改该文件，无需同步；`test_frozen_v12_matches_config_yaml`
校验 `config.yaml discipline` 与 `FROZEN_V12` 一致，本轮只改了函数实现、未动任
何阈值，故不受影响。

---

## 1. strategy/discipline_config.py（原包 `scripts/strategy/discipline_config.py`）

### 1.1 `DisciplineConfig.position_cap_by_price`

- 改前：`chg <= -0.03` 判定空头；调用方一处传比例、一处传百分点（回测传
  `(c/prev-1)*100`），导致「跌 0.03% 就触发空头 0% 仓」且非单调。
- 改后：`chg` 明确**只接受比例**；触发条件 `chg < -0.03`，语义严格为
  「上证单日跌幅 **超过** 3%」：
  - `-3.20%` → 空头（仓位 0%）
  - `-3.00%` → **不触发**（边界值按震荡）
  - `-0.50%` / `-1.50%` → 不触发
  实盘 `chan_engine_runner._market_snapshot` 与回测 `backtest_engine` 都在唯一入口
  先把百分点换算成比例，再调用本函数（单一单位、单调）。
- 影响：回测与实盘同源；历史回测中「小跌即空仓」的日期会恢复为正常仓位评估。

### 1.2 `DisciplineConfig.max_positions()`（新增）

- 改前：无统一出口；回测读 `config.yaml risk.持仓数量上限`（默认 3 的旧代码路径），
  实盘无任何持仓数约束。
- 改后：统一读 `config.yaml risk.持仓数量上限`（v1.2 文档值 6），回测
  `_portfolio_max_positions` 与实盘组合闸共用，引擎内不再另写数字。

---

## 2. strategy/risk.py（原包 `scripts/strategy/risk.py`）

### 2.1 `check_trade_frequency`

- 改前：日/周/月均用 `>` 比较，实际允许单日 3、单周 3、单月 9 笔。
- 改后：一律 `>=`，达到上限即拦（单日 ≤2、单周 ≤2、单月 ≤8），文案同步
  「≥N 次上限」。

### 2.2 `check_drawdown`

- 改前：`monthly_dd` 缺失/未知按 0 处理（fail-open）。
- 改后：新增 `monthly_known` 参数。`monthly_known=False` 时输出
  「月度回撤未知：暂停开新仓（fail-closed）」并置 `monthly_unknown=True`，
  但**不**产生清仓动作；清仓只在 `monthly_dd >= D.drawdown.month_pause` 时由
  引擎/执行端逐票执行（见第 3 节与平台 `monthly_liquidation`）。

### 2.3 `check_portfolio_limits`（新增）

- 改前：无组合级约束函数；回测散落在 `_entry_plan`，实盘完全没有。
- 改后：总仓（持仓市值占比 + 本单 ≤ 大盘上限）、持仓只数（≤
  `max_positions`）、单日新开金额占比（≤ `D.frequency.max_new_per_day_pct`）
  三项统一校验，回测与实盘共用；入参全部为比例。

---

## 3. backtest/backtest_engine.py（原包 `scripts/backtest/backtest_engine.py`）

### 3.1 大盘状态（`run_backtest` 主循环）

- 改前：`chg = (c/prev - 1) * 100` 传百分点给 `position_cap_by_price`。
- 改后：传比例 `c/prev - 1`，与实盘同源。

### 3.2 `_entry_plan`

- 改前：只校验单日笔数与单日金额占比；无周/月买入计数；无统一组合级函数。
- 改后：
  - 新增 `buys_week` / `buys_month` 入参，达到 `max_per_week` / `max_per_month`
    即拒（`freq_week` / `freq_month`）；
  - 单日笔数 `>= max_new_per_day` 即拒（去掉 off-by-one）；
  - 追加 `check_portfolio_limits` 兜底（总仓 / 持仓数 / 单日金额同口径）。

### 3.3 主循环买入计数

- 改前：周/月频率只声明未计数（`gates["freq_week"]` 永不增长）。
- 改后：每个交易日开盘前按自然周（`%G-W%V`）与自然月滚动清零，成交后
  `buys_week += 1` / `buys_month += 1`。

### 3.4 月度回撤清仓

- 改前：`month_paused` 只暂停开仓，从不清仓；`gates` 无清仓计数。
- 改后：`month_paused` 为真时把全部持仓标记 `pending_exit="月度回撤清仓"`
  （`pending_kind="tp"`，不打断连亏计数），次日开盘逐票卖出；新增
  `gates["month_dd_clear"]` 与 `gates["month_dd_clear_days"]` 留档。清仓后净值
  走平，月内持续暂停开仓，次月峰值重置后恢复。

---

## 4. tests/test_backtest.py（原包 `scripts/tests/test_backtest.py`）

新增两项单元测试（非生产逻辑）：

- `test_short_threshold_ratio_semantics`：-0.5%/-1.5% 不触发、-3.2% 触发、
  -3.00% 边界不触发。
- `test_entry_plan_frequency_limits`：单日 2 / 单周 2 / 单月 8 达到上限即拒，
  上限减 1 时放行。

---

# 第二批：12 条「文档写了但引擎没做」的纪律项（2026-12-02）

新增 `strategy/entry_gates.py` 作为这 12 条的唯一判据出口；阈值全部落在
`FROZEN_V12.entry`（`config.yaml discipline.entry` 同步），不在各引擎另写数字。

## 5. strategy/discipline_config.py

### 5.1 `FROZEN_V12["entry"]`（新增）

- 新增字段：`week_trend_required`、`amount_min=0.8e8`、`same_sector_max=2`、
  `time_stop_days=5`、`time_stop_days_tier3=3`、`false_breakout_vol_ratio=1.2`、
  `false_breakout_amount_window=5`、`long_shadow_ratio=1.5`、
  `tier3_ratio_cap=0.04`、`breadth_strong=0.60`、`breadth_range_min=0.30`、
  `breadth_min_sample=30`。
- 未改动任何既有阈值（仓位/止损/止盈/频率/回撤）。

### 5.2 新增方法

- `DisciplineConfig.entry`：返回 entry 段只读副本。
- `time_stop_days(tier_name)`：③档 3 日、其它 5 日。
- `r1_min(atr_pct)`：①/② 1.5R、③ 2.0R、④ 0（不做）。
- `tier3_enabled(index_close, index_ma20)`：上证 > MA20 才启用；缺数据一律 False。

## 6. strategy/entry_gates.py（新增文件，原包无对应文件）

| 函数 | 文档依据 | 行为 |
|---|---|---|
| `week_trend_gate(df_week)` | 六·校验1 | 周线↑（5周均线向上+MACD 0轴上）为入场必要条件；周线 <10 周 → `ok=False` 并写明原因（不允许默认通过） |
| `amount_gate(df)` | 六·校验1 | 当日成交额 **严格 >0.8 亿**（0.8 亿整不通过）；缺 amount 列/NaN → 拒绝并标注 |
| `sector_gate` | 4.4 | 同板块 ≤2；映射由平台 `chan_sector_service` 传入（投资看板 `board_stock_snapshots` 的 **PIT** 快照，as_of ≤ 当日）；多板块全部保留、任一相同即同板块；映射缺失/个股未映射 → `known=False` 不误拦并单独计数 |
| `structure_levels` / `structure_targets` | 二/三 | 目标位只取结构位（20日高/前高60日高/中枢上沿/250日高），禁止 +R 整数；**在满足门槛的候选里取最近的一个**（①/② ≥1.5R、③ ≥2.0R）；全不达标则取最远位并写明「结构目标不足 1.5R」+实际倍数、判不建仓；第二目标取更高下一个结构位，<2.5R 不阻断建仓（标记 `t2_ok=False`，不做第二批减仓、余仓走移动止盈） |
| `target_still_valid` | 二 | 跌破中枢上沿 → 目标作废、按止损处理 |
| `breadth_series` / `breadth_gate` | 五 | 宽度 >60% 强势、30–60% 震荡（只做回踩）、<30% 弱势（不开仓）；样本 <30 只判「未知」按保守档（禁突破、允许回踩） |
| `growth_gate` | 五 | 创业板/科创板标的需创业板指 ≥2494.22；399006 缓存缺失 → `known=False` 显式标注、不伪造指数、不静默 |

## 7. strategy/buy_points.py

### 7.1 `analyze_buy_signals` / 新增 `_apply_entry_gates`

- 改前：买点成立即 `action="买入"`，周线、成交额、目标位均不参与。
- 改后：买点成立后必须同时通过 `week_trend_gate` + `amount_gate` +
  `structure_targets`；任一失败 → `action="观望"`，`gates_failed` 与 `reason`
  写明缺口。回测与实盘 `_SIGNAL_RUNNER` 共用本函数。
- 输出新增 `target1/target2/r1/r2/target_source/target_invalid_below`。

## 8. strategy/holdings.py

新增四个函数（不改变既有 `check_stop_loss` / `check_take_profit` 口径）：

- `update_initial_stop`：止损只上不下（收盘创买点后新高才抬到近 6 日低点）；
  长上影 > 实体 1.5 倍 → 收紧（取更高者且必须低于现价）；③档浮盈 1R → 止损移成本。
- `check_time_stop`：买入 N 日（③ 3 日 / 其它 5 日）未创新高且收盘破 MA5 → 减半。
- `check_false_breakout`：触及前高但量比 <1.2 或额 <5 日均额 → 触及即减半。
- `check_target_invalid`：跌破中枢上沿 → 目标作废（调用方按止损处理）。

另：`check_take_profit` 改为优先使用持仓快照里的**结构目标位**
（`target1` / `target2`），不再用 `entry + 1.5R/2.5R` 的整数价当目标价；
快照无结构目标时只保留清仓信号、不做分批止盈（不退回 +R 整数）。

## 9. backtest/backtest_engine.py

- 出池：`analyze_buy_signals` 已含周线/成交额/目标位闸；新增宽度闸（突破单需
  强势、回踩单需 ≥30%）、growth_line、同板块、档③启用前提（上证 > MA20）。
- 持仓：每日先 `update_initial_stop`（只上不下/长上影/③档保本）再判止损；
  新增目标失效清仓、时间止损减半、假突破减半（`pending_reduce` 次日开盘执行）。
- `_entry_plan`：新增 `tier_name/tier3_ratio`，档③ 同档合计 ≤4%。
- 新增 `gates` 计数：`gate_week/gate_amount/gate_targets/breadth_block/
  growth_block/growth_unknown/sector_block/sector_unknown/tier3_disabled/
  tier3_cap/time_stop/false_breakout/stop_raise/target_invalid`，并写入 `notes`。
- 宽度口径：本地缓存全样本（395 只）逐日 MA20 上方占比，PIT；样本不足按未知保守档。

## 10. strategy/three_step.py

- `step1_chan_screen` 对买点标的补算入场价/ATR/止损/结构目标位/R 倍数，供报告
  「R 倍数校验表」使用；缺失字段如实留 None（报告侧据此拒绝发布）。

## 11. reports/report_builder.py

- 新增「R 倍数校验表」：标的/买点区间/ATR14/档位/止损/止损幅度/第一目标/R 倍数/
  第二目标/R 倍数/仓位/单笔风险。
- `core_pool` 任一标的缺 `entry_price/atr_pct/stop_loss/target1/r1/target2/r2`
  → 抛 `ValueError`「R 倍数校验表缺项，报告不发布」，不再只出威科夫/均线表+文字策略。

## 12. 其它指纹断言

- `test_vendor_sync.py`：`CORE_FILES` 新增 `strategy/entry_gates.py`、
  `strategy/three_step.py`；`BASELINE_SHA256` 已按上表全量更新。
- `test_chan_scope_guard.py`：只断言 `screening.py` 的 60/30 根数据下限文本，
  本批未改 `screening.py`，不受影响。
- `test_frozen_v12_matches_config_yaml`：`config.yaml discipline.entry` 与
  `FROZEN_V12["entry"]` 完全一致，受校验覆盖。

---

# 第三批：行业映射改接投资看板 + 指数缓存补齐（2026-12-02）

## 13. 平台 `core/chan/chan_sector_service.py`（新增）

- 来源：`board_stock_snapshots`（period=`1d`），即投资看板刷新的 881 二级行业
  成分快照；不再读手写 `state/sector_map.json`。
- PIT：取 `as_of <= 查询日` 的最近一份；查询日早于最早快照（当前 2026-11-20）
  判「未知」，**不回填、不拿最新映射套历史**（避免未来函数）。
- 多板块：同一快照下一票多行业时全部保留，任一行业相同即视为同板块。
- 缓存：进程内，签名=(行数, min_as_of, max_as_of, max(computed_at))，变化自动重建；
  `meta` 带 `source` / `generated_at` / `used_as_of` / 覆盖数，可审计、可强制失效。
- 实盘：`chan_scheduler.auto_build_sheets` 建单前调用 `gate_for_day`；
  回测：`chan_backtest_service.run_backtest` 把 `history()` 注入引擎配置，
  引擎按日 `_sector_map_on` 取 PIT 映射 —— 两侧同一份判据。

## 14. 平台 `core/chan/chan_index_cache.py`（新增）

- 用现有 TQ 通道 `TQData.get_history_raw` 拉 399006（及按需 000001/000300 等）
  日线，落 `vendor/chan_v12/state/data_cache/INDEX_<code>_day.json`，结构与
  vendored `save_kline_cache` 一致，另带 `source` / `updated_at` / `first_date` /
  `last_date`；已有缓存时从最后日期前推 5 天增量重取、按日期去重合并。
- 指数隔离：文件名固定 `INDEX_` 前缀，池构建/`cache_guard`/`main.py` 只 glob
  `A_*_day.json`，因此 399006 不会进候选池、不参与信号、不会成为可交易标的。
- 回测启动前 `ensure_index_range(("399006","000001"), start, end)`；实盘
  `_growth_index_close` 在缓存缺失时先补拉再读。`growth_unknown` 归零。

## 15. 运维：行业快照「个股缺行」复核（2026-12-02）

- 下次看板日线快照重跑后，查 `board_stock_snapshots`（period='1d'，最新 `as_of`）
  是否有 `stock_code IN ('688783.SH','688808.SH')`：有行即已闭合（此前缺行属快照
  时点/个股取数差异）；仍无行而对应行业（881319/881294）有快照行 → 记看板侧待查，
  不改缠论映射代码。

## 16. ATR 不可用：三层一致 fail-closed（2026-12-02）

- 改前：`clip_stop` 在 `atr<=0` 时返回**未夹取**的结构止损（fail-open）；
  `position_by_tier(0)` 落①档给 5% 仓位；实盘闸却说「ATR 0.00% 落入①档（不做）」，
  档位与文案矛盾。
- 改后（ATR 缺失/0/NaN 一律不可用）：
  - `clip_stop` → `None`（调用方拒单/不出池，不 fallback 结构止损）；
  - `position_by_tier` → `0.0`（不落①档给仓位）；
  - 回测 `_atr_available(rec)` 在出池前判定，不可用计 `gates["atr_unavailable"]`
    并 `continue`（不静默跳过）；池内不再出现 ATR 缺失的 pending；
  - 实盘闸文案改为「ATR 无法计算（日线不足 15 根或 ATR14 缺失），禁止开新仓」。
- 边界：ATR 正常时公式与返回值逐字不变（回归用例断言同一夹取价、仓位 >0）。

## 17. core/chan.py `find_bi` + strategy/three_step.py `analyze_index_dual`（2026-12-02）

复盘报告出现「日线最近一笔为向上笔（3610→3585）；最近中枢[4068-4113]」而
上证收 3651.68。实测根因两处：

- **算法（笔）**：`find_bi` 仅在「分型类型相反且间隔 ≥min_k」时建笔，未校验
  价格方向。上证 2026-11-24 的顶分型（3585.22）低于 11-06 底分型（3610.20），
  仍被建成「向上笔 3610→3585」；全市场 411 只缓存票在 2026-12-01 共 1676 笔
  方向倒挂（402 只命中）。改后：向上笔终点必须 >起点、向下笔必须 <起点；
  反向分型不成立时保留 prev，同向更极端分型替换 prev 并**延长上一笔**终点，
  保证笔链连续（`end_idx == 下一笔 start_idx`）。
- **标注（中枢）**：`analyze_index_dual` 直接取 `zs_list[-1]` 当「最近中枢」，
  未标注区间日期与现价相对位置；报告又把它当成「有效跌破」防线。因上证自
  2026-06 后长期低于该中枢，报告连续把 5 个月前的 `[4068-4113]` 当成当前防线。
  改后：中枢文案带 `start_date~end_date` 与「现价位于中枢内/已跌破下沿/已站上
  上沿」；现价已跌破下沿时不再把中枢上下沿放进 `key_levels`（该位是压力而非
  跌破线），避免「上证已跌破 4068 点」这类误报。
- 数据/截断无关：`set_asof_date` + `_apply_asof` 截断正确（12-01 回放 405 根，
  末根 12-01；笔/中枢末日期 ≤12-01），不存在未来数据或跨日期拼接。
- 影响：`find_bi` 是 vendored 单一事实源，改动会改变个股买点/持仓结构低点等
  信号（2026-12-01 抽样 411 只，47 只 `chan_status` 变化）；已归档 `.md`
  报告是静态文件不受影响，重算历史会得到修正后的笔/中枢。上线需重启后重新
  验证信号，不在本次只读核查内执行。

## 18. 基线同步判定（2026-12-02 收尾）

`test_vendor_sync.py` 的 `BASELINE_SHA256` 本轮按「逐文件确认来源」更新，并把
哈希改为 **LF 归一化**后计算（Windows CRLF 与 Linux LF 视为同一内容，避免把
换行符误判为漂移）。

| 文件 | 判定 | 来源 |
|---|---|---|
| core/chan.py | 更新 | 本轮修复 `find_bi` 方向校验（未提交前生成） |
| strategy/three_step.py | 更新 | 本轮修复中枢标注与 `key_levels` |
| strategy/buy_points.py | 更新 | 并行已完成提交 `05a2190`（strict/loose 入场档）改过；HEAD 与工作区一致 |
| backtest/backtest_engine.py | 更新 | 同上 `05a2190`；HEAD 与工作区一致 |
| strategy/holdings.py | 更新 | 已提交 `ffcad22`（vendored v1.2 对齐）后基线未同步；HEAD 与工作区一致 |
| cache_guard.py | 更新 | 已提交 `0c33a84` 后基线未同步；HEAD 与工作区一致 |
| config.yaml | 不更新，改为不参与哈希锚定 | `.gitignore` 第 75 行忽略的本机运行时配置，内容随机器变化；其 `discipline` 段仍由 `test_frozen_v12_matches_config_yaml` 校验 |
| reports/report_builder.py | 更新（2026-12-02 收尾） | 09/10 节改渲染平台判定上下文，见第 19 节 |

因此本机 `test_vendor_sync.py` 现已全量对齐（第 19 节的 `report_builder.py`
改动提交时同步更新了基线）。`LOCAL_ONLY` 中的 `config.yaml` 只是跳过哈希锚定，
不影响 `FROZEN_V12` 阈值校验。

## 19. reports/report_builder.py 09/10 节改渲染平台判定（2026-12-02 收尾）

- 背景：报告由 vendored `main.py reconcile` 子进程生成，子进程读不到平台库，
  第九/十节过去只能写死「待检」与通用流程表，等于没有判定。
- 改后：新增 `_load_report_context(tag)`，读 `CHAN_REPORT_CONTEXT` 环境变量，
  缺省读 `state/report_context_<YYYYMMDD>.json`（平台侧
  `core/chan/chan_report_judge_service.py` 原子写）；`report_builder` 只渲染，
  不自己算结论。
- 第九节：八条铁律结构化输出（状态图标 + 说明 + 细项 + 证据表，证据首列保持
  6 位代码、单号以 `#id` 展示）。读不到上下文或 `ok=false` 时**八条统一显示
  「⏳ 无法判定」**并写明原因，绝不回退静态「待检」或默认通过。
- 第十节：由「明日操盘流程」改为「当日操盘流程执行核对（报告日 YYYY-MM-DD）」，
  四个时段（09:15-09:30 / 09:30-14:30 / 14:30-14:50 / 15:00-15:30）逐段给
  状态、实际时间戳/指标与证据表；无上下文时四段统一「无法判定」。
- `tag` 提前到函数前部计算（原先在写文件处），供上下文读取与报告命名共用，
  避免两处口径不一致。
- 状态口径与 `chan_report_judge_service` 保持一致：只允许
  `pass/violate/unknown/not_applicable` 四态，`unknown` 不冒充通过。

