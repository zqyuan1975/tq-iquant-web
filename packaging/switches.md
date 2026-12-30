# 开关对照表（封装版）

> 口径：封装版与源码版**逐项一致**。本表与 `packaging/config.template.yaml` 同口径，
> 出包时由 `main/tools/check_config_parity.py` 强制校验（不一致直接中止出包）。
> 生效值口径 = 代码默认值（`main/core/config.py::_defaults()`）⊕ 配置文件。

## 1. 总览

| 项 | 数量 | 说明 |
|---|---|---|
| 布尔开关总数 | 89 | `_defaults() ⊕ packaging/config.template.yaml` 生效值中的全部布尔键（2026-12-27 实测） |
| 已开启 | 61 | 与源码版相同，无需干预（含 2026-12-30 放开的 `chan.tdx_popup.auto_send`） |
| 已关闭 | 28 | 6 项**故意留关**（见第 2 节）+ 13 项源码本已关闭（见第 3 节）+ 其余运行/业务布尔 |
| 凭据/路径留空 | 6 | 见第 4 节，不填等于该通道不可用 |

## 2. 故意留关的 6 项（封装版与源码版都为 false）

这 6 项不是封装改的，源码版运行配置里同样是关闭。封装版不替使用者做有实盘后果的决定。

| # | 开关（config.yaml 路径） | 默认 | 怎么开 | 开了会怎样 |
|---|---|---|---|---|
| 1 | `backup.restore_enabled` | false | 改 `true` 后重启；或在「系统设置 → 数据备份」里用恢复入口 | **破坏性**：用备份覆盖当前库，误触即丢当日数据。开启后仍需前端二次确认、无运行中会话、备份校验通过，并在替换前自动备份当前库 |
| 2 | `chan.auto_trade_enabled` | false | 改 `true` 后重启 | 缠论调度器生成的 draft 单**自动批准并执行**（纪律闸/时段/互斥仍生效）。装机即自报单不可接受，必须由使用者显式开启；建议先在影子盘跑通再开 |
| 3 | `chan.universe.enabled` | false | 改 `true` 并把 `chan.universe.source` 设为 `tq_full_market` | 票池从「冻结缓存」改为「盘后按原包口径全市场重建」，出池结果与缓存池不一致、历史回测不可复现；需本机 TQ 在线且盘后窗口充足 |
| 4 | `live.quote_fallback.enabled` | false | 改 `true` 后重启 | 实盘 1m 行情改走降级链（tq → iquant → goldminer），切源会改变行情来源与新鲜度，必须按装机环境逐台确认；默认单源失败即告警，不静默换源 |
| 5 | `live.baseline_auto_reset.enabled` | false | 改 `true` 后重启 | 交易日 15:05 把实盘基准/昨收/末值**自动对齐到当日真实总资产**（峰值不回撤）。属资金口径动作，会每天归零真实-虚拟偏差；仅在账户快照存在且日期=今天时执行 |
| 6 | `chan.account.allow_shared_platform` | false | 改 `true` 后重启 | 缠论未锁定专用账户时**静默共用平台账户**下单。默认要求显式锁定（`chan.account.tdx` 等），未锁定会被 preflight 以 `account_unlocked` 拦下 |

> 2026-12-30 变更：`chan.tdx_popup.auto_send` 从「故意留关」移出，源码与封装模板统一 `true` / `confirm_timeout=30.0`。
> 通达信弹窗已升级 `batch_auto`（推送前清窗 → 连续两帧稳定 → 一次点底栏『全部发送』，预检失败 fail-closed，不回退逐行坐标点击），
> 与平台 `tq_trade.tdx_push_mode=batch_auto` 同口径；改 `false` 仍可退回只填单、人工逐行点『发送』。

安全前提（开 2/6 之前必须满足）：`chan.execution_mode` 与账户已核对、`chan.preflight_enabled=true`（默认）、
`chan.preflight_position_check=true`（默认）、通达信/同花顺客户端已登录正确账号。

## 3. 源码本已关闭的 13 项（封装版保持关闭，不是封装改的）

| 开关 | 说明 / 为什么保持关闭 |
|---|---|
| `backtest.kline_cache.enabled` | 回测 K 线 parquet 缓存（读穿透；`resume_enabled=true` 仅落检查点，默认关） |
| `backtest.kline_ledger.enabled` | K 线覆盖台账（只旁路登记，默认关） |
| `capital_pool.pairing_enabled` | 资金池配对模型未上线 |
| `capital_pool.loan_model_enabled` | 资金池贷款模型未上线 |
| `capital_pool.a4_budget_shadow_enabled` | A4 实盘预算影子（默认 `false`，配置未列即关闭；只落决策事件不拦单，见 `docs/用户使用说明.md` §8.17） |
| `health.business_probe_enabled` | 业务心跳探针（/health 附加 business）；默认关避免误判 kill |
| `live.cross_check.enabled` | 收盘后抽样交叉校验（只观测，默认关） |
| `logging.daily_rotate` | 日志按日切割；默认走 10MB×5 轮转 |
| `notify.sound.enabled` | 本地提示音（默认关，路径留空=系统提示音） |
| `tq_trade.deferred_release_ensure_fill` | 顺延单「保证成交」口径（默认关，可复现优先） |
| `tq_trade.intraday_mismatched_risk_enabled` | 错周期 bar 跑风控的全局键（**自 2026-11-20 起已废弃、不参与会话判定**，仅兼容保留；只认会话级设置，`NULL`＝关） |
| `tq_trade.params_drift_block` | 参数漂移从告警升级为 409 阻断（默认只告警） |
| `upgrade.enabled` | 升级校验（默认关；`require_backup=true` 保留） |

## 3.1 默认开启、但口径需知晓的项（不是封装擅自打开）

| 项 | 默认 | 口径 |
|---|---|---|
| `live.native_minute.enabled` | `true`（代码默认 / 源码 `config.yaml` / 封装模板三处一致） | 实盘盘中读通达信本地 `.lc1/.lc5`，只取已闭合 bar；历史数据超过 `stall_timeout_seconds` 未前进自动回落快照合成并留痕。只在实盘会话运行期间取数 |
| `live.minute_download.enabled` / `store_first` | `true` / `true`（三处一致） | 7709 直连下载「会话组合 + 备选池」1m 入库，`store_first` 让自有库作为实盘 1m 的最外层优先读层。**默认开启 ≠ 进程启动就联网**：下载线程只在实盘会话启动（注册并置 `running`）后创建，会话停止即停止；纯净源码实例（不带 `config.yaml`）空跑不会拉数写库。两个都置 `false` 才回到接入前行为（只快照合成） |
| `tq_trade.price_cage_ratios` | `main/chinext/star` 各 `0.02` | **键名归属 `tq_trade`**，引擎（`live_engine` 放行价闸 + `tdx_tq_dispatcher`）只读这一处；写 `live.price_cage_ratios` 之类**不会生效**，启动日志会告警，`check_config_parity.py` 出包前也会失败。生效时段 **09:25–14:57**，**没有总开关**（比例表非空即夹价）；确需关闭只能把各板块比例显式置 `0`（删键/空表会被代码默认值填回）——注意这会让超出交易所有效申报范围的挂价被**拒单**。缠论执行侧的 `chan.live_fill.cage_enabled` 是另一个开关，不要混用 |

## 4. 凭据与路径（随包一律留空，装机后填写）

| 配置项 | 不填的后果 | 在哪里填 |
|---|---|---|
| `tdx_path` | 通达信 TQ 通道不可用（日线/分钟/条件选股取数全失败） | 「系统设置」选择通达信安装目录（如 `D:\zd_zyb`） |
| `ths_ui.client_exe_path` | 同花顺下单通道不可用（选不到 `xiadan.exe`） | 「系统设置 → 同花顺通道」 |
| `notify.webhook_url` / `notify.secret` | 告警不外发（`notify.enabled=true` 但地址为空 → 整条链路空转） | 「系统设置 → 告警通知」 |
| `goldminer.token` / `goldminer.account_id` | 掘金桥不可用 | 「系统设置 → 掘金通道」 |

> 说明：`notify.enabled` 与 `ths_ui.enabled` 均为 true（与源码一致）。`notify` 的可用判定是
> `enabled and webhook_url`，地址留空即空转；`ths_ui` 找不到下单程序时失败关闭，不会误下单。

## 5. 怎么改、怎么核对

1. 改 `<安装目录>\config.yaml`（模板同目录的 `config.template.yaml` 只作参考，不会被覆盖）；
   部分开关也可在「系统设置」页面里改。
2. 改完**重启**程序生效（配置项均在启动时读取）。
3. 核对当前生效值：界面「系统设置」或 `GET /api/system/configs`；也可对照本表逐项确认。
4. 开发侧核对：`python main/tools/check_config_parity.py`（出包断言阶段自动执行，含对
   `dist/tq-iquant/config.template.yaml` 的复跑）。

## 6. 口径修订记录（2026-12-02，与源码对齐）

| 项 | 旧封装 | 现在 | 原因 |
|---|---|---|---|
| `notify.enabled` / `selection_wide_build.enabled` / `ths_ui.enabled` | 被封装擅自关成 false | **true**（与源码一致） | 封装不得改变源码已开启的能力；webhook/下单程序路径留空即空转或失败关闭 |
| `capital_pool.enabled` / `capital_pool.cash_outlet_enabled` | 模板 false、出包渲染 true（两处口径不一） | 模板显式 **true** | 消除「模板与真产物不一致」 |
| `tq_trade.reconciliation_ledger_enabled` | 模板 false、代码默认 true（矛盾） | 统一 **true** | 对账差异台账始终落库；关闭时才退化为只发告警 |
| `backtest.kline_cache.enabled`、`backtest.kline_ledger.enabled`、`capital_pool.pairing_enabled`、`capital_pool.loan_model_enabled`、`live.cross_check.enabled`、`health.business_probe_enabled`、`logging.daily_rotate` | 被封装擅自开成 true | 退回源码值 **false** | 源码本就没开，封装不得替用户打开 |
| `tdx_path` | 出包时注入构建机路径 `D:\zd_zyb` | 留空 | 不得把构建机环境带进安装包；装机后在界面选择 |

> 校验命令：`python main/tools/check_config_parity.py --template <模板路径>`；
> 差异集合必须恰好是「7 项必须关闭 + 6 项必须为空」，否则退出码 1。

