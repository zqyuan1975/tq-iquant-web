from decimal import Decimal
from datetime import date, datetime
from typing import Optional

from .position import Position
from .decision import NULL_RECORDER
from .format import fmt_money, fmt_pct
from .market_rules import trading_days_between


def _midnight(d: date) -> datetime:
    """熔断事件只有日期粒度（无 intraday bar_time），转当日 0 点供聚合排序。"""
    return datetime(d.year, d.month, d.day)


# 退出模式（回测 run 级参数 + 实盘会话级 live_sessions.exit_mode，不落策略/组合表）：
#   live     = 现状三段判定（stop_loss → take_profit → trailing_stop），默认值
#   signal   = 关全部风控，固定持有 time_stop_bars 个交易日（测信号 alpha 衰减）
#   trailing = 仅移动止损（隔离回撤保护贡献）
#   hybrid   = 三段全开 + 最长持有 time_stop_bars 个交易日（指增卫星调优）
# M3「仅 5% 止损 + 45% 止盈」已离线证伪，不作为模式实现。
# 注：实盘不再是「恒为 live」——会话可显式选 signal/trailing/hybrid（NULL=live）。
EXIT_MODES = ("live", "signal", "trailing", "hybrid")
#: 依赖「最长持有交易日」（time_stop_bars）的模式：缺天数会静默退化
#: （signal → 关风控且无强制平仓，hybrid → 等同 live），因此回测校验、实盘会话
#: 校验、指增卫星配置、报告文案都只认这一处，不再各自写 ("signal", "hybrid")。
TIME_STOP_EXIT_MODES = ("signal", "hybrid")


def is_time_stop_mode(mode: Optional[str]) -> bool:
    """``exit_mode`` 是否依赖 time_stop_bars（signal / hybrid）。"""
    return mode in TIME_STOP_EXIT_MODES


class StrategyRiskManager:
    def __init__(
        self,
        stop_loss_ratio: Decimal,
        take_profit_ratio: Decimal,
        trailing_stop_ratio: Decimal,
        exit_mode: str = "live",
        time_stop_bars: Optional[int] = None,
    ):
        self.stop_loss_ratio = stop_loss_ratio
        self.take_profit_ratio = take_profit_ratio
        self.trailing_stop_ratio = trailing_stop_ratio
        # 回测退出模式：默认 live 保证所有既有调用点（含实盘）逐字不变。
        # 非法值回落 live；时间止损非正数视为关闭（None）。
        self.exit_mode = exit_mode if exit_mode in EXIT_MODES else "live"
        self.time_stop_bars = (
            int(time_stop_bars)
            if time_stop_bars is not None and int(time_stop_bars) > 0
            else None
        )

    # --- 模式分支屏蔽（供 Portfolio 三段判定读取）---
    def allows_stop_loss(self) -> bool:
        return self.exit_mode in ("live", "hybrid")

    def allows_take_profit(self) -> bool:
        return self.exit_mode in ("live", "hybrid")

    def allows_trailing_stop(self) -> bool:
        return self.exit_mode in ("live", "trailing", "hybrid")

    def allows_time_stop(self) -> bool:
        return is_time_stop_mode(self.exit_mode) and self.time_stop_bars is not None

    def check_time_stop(self, position: Position, current_date: date) -> bool:
        """最长持有时间止损：按交易日数（非自然日）判，仅 hybrid/signal 生效。

        计时基准是 ``Position.first_buy_date``（首次建仓日，只由真实成交或重启
        恢复写入），**不是 buy_time**：实盘每轮账户快照的 ``mirror_bridge`` 都会
        把 buy_time 改写成「昨日/今日」以满足 T+1，若按它计时，持有天数恒为
        0~1 天（bars>=2 永不触发、bars=1 每日全平——2026-12-24 修复）。

        用 trading_days_between(first_buy_date, current_date) 取区间 (start, end]
        的交易日数；>= time_stop_bars 触发。买入当日=0，故 N=1 时下一交易日触发。
        无 first_buy_date（外部导入仓/重启未回填/单测）→ 不触发。
        """
        if not self.allows_time_stop():
            return False
        entry_date = getattr(position, "first_buy_date", None)
        if entry_date is None or current_date is None:
            return False
        return trading_days_between(entry_date, current_date) >= self.time_stop_bars

    def check_stop_loss(self, position: Position, current_price: Decimal) -> bool:
        if position.quantity == 0 or position.avg_cost <= 0:
            # avg_cost<=0 = 成本未知（外部导入持仓桥侧未给 cost）→ 跳过而非 0 除
            return False
        loss = (position.avg_cost - current_price) / position.avg_cost
        return loss >= self.stop_loss_ratio

    def check_take_profit(self, position: Position, current_price: Decimal) -> bool:
        if position.quantity == 0 or position.avg_cost <= 0:
            # 同上：无成本基准时止盈同样无从判断（导入时已打 WARN）
            return False
        profit = (current_price - position.avg_cost) / position.avg_cost
        return profit >= self.take_profit_ratio

    def check_trailing_stop(self, position: Position, current_price: Decimal,
                            ratio: Optional[Decimal] = None) -> bool:
        """移动止损。ratio 可覆盖实例阈值（B5 市场状态闸：趋势态放宽止损）。

        与止损/止盈不同，移动止损只依赖「持仓期最高价」这条价格序列，**不需要
        成本基准**，因此成本未知（avg_cost<=0：柜台负成本=送转/分红后已回本、
        或导入仓无成本）时仍然生效（2026-11-10）：负成本持仓的止损/止盈本就
        无意义（任何价格都不是亏损），移动止损是这类持仓唯一有效的保护；
        旧行为把它整票跳过 = 负成本仓完全裸奔。
        ``highest_price<=0``（从未取到过有效价）时无从判回撤 → 不触发。
        """
        threshold = ratio if ratio is not None else self.trailing_stop_ratio
        if (position.quantity == 0 or position.highest_price <= 0
                or threshold == 0):
            return False
        if current_price > position.highest_price:
            return False
        drawdown = (position.highest_price - current_price) / position.highest_price
        return drawdown >= threshold


class PortfolioRiskManager:
    def __init__(self, max_drawdown: Decimal, daily_loss_limit: Decimal,
                 breaker_action: str = "halt",
                 enable_manual_recovery: bool = True):
        self.max_drawdown = max_drawdown
        self.daily_loss_limit = daily_loss_limit
        # D4（2026-11-18）：熔断/日亏触发后的处置动作（默认 halt = 仅停开仓）。
        # notify = 只通知（不自动处置仓位，仍停开仓）；half = 减半仓；liquidate = 清仓。
        # 具体卖单由 Portfolio.on_bar 在本 bar 消费 pending_disposal 生成，
        # 回测/实盘同源（回测按下一 bar open 成交，实盘当根提交）。
        self.breaker_action = breaker_action or "halt"
        if self.breaker_action not in ("notify", "halt", "half", "liquidate"):
            self.breaker_action = "halt"
        self.pending_disposal: Optional[str] = None
        # 回测模式（False）：累计 3 次不转手动永久锁，始终「触发次日恢复」。
        # 回测无人工恢复入口，一旦转手动即永久停机（真机 bug 实证 6 年空仓）。
        self.enable_manual_recovery = enable_manual_recovery
        self.consecutive_drawdown_triggers = 0
        self.circuit_breaker_active = False
        # 熔断接线新增状态（AGENTS.md §88）
        self.peak_value = Decimal("0")
        self.prev_close_value: Optional[Decimal] = None  # 上一日收盘总市值，算日内盈亏
        self.manual_recovery = False  # 累计触发 3 次后转手动
        self.breaker_trigger_date: Optional[date] = None
        self.daily_pause_active = False
        self.daily_loss_trigger_date: Optional[date] = None
        # 暂停解除门槛日（含当日在内的「最后被暂停日」，P1-1）：仅实盘 14:30 触发时
        # 由调用方显式推到**次一交易日**——让「当日尾盘触发的日亏暂停」延续到次日
        # 整日，D+2 首 bar 才恢复（对齐回测：用上一日收盘净值判日亏 → 暂停次日全天）。
        # None = 旧语义（触发日次日即恢复），回测/历史 payload 走这条，行为不变。
        self.daily_pause_resume_after: Optional[date] = None
        # 可选（默认关）：daily_loss 分母用「上一交易日收盘净值」而非初始资金。
        # 关闭 = 原口径（阈值固定为 initial_capital × limit，历史结果不变）。
        self.daily_loss_on_equity_enabled = False
        # 分钟级实盘（E5/E6）：跨日检测记录上一根 bar 的日期与 total_value
        self._last_bar_date: Optional[date] = None
        self._last_bar_total_value: Optional[Decimal] = None
        # #8: 已补算 daily_loss 的日期，防止同日重复评估（跨日补算 + finalize_last_day 不重叠）
        self._last_daily_date: Optional[date] = None
        # 决策闸门采集（调参可观测性）：默认空采集器，Portfolio.set_recorder 注入
        self.recorder = NULL_RECORDER
        self.portfolio_id: Optional[int] = None

    def _record_halt(self, gate: str, param_name: str, param_value: Decimal,
                     actual_value: Decimal, current_date: date, message: str) -> None:
        self.recorder.record(
            gate=gate, layer="portfolio_risk", action="halt",
            portfolio_id=self.portfolio_id if self.portfolio_id is not None else 0,
            bar_time=_midnight(current_date),
            param_name=param_name, param_value=float(param_value),
            actual_value=float(actual_value), message=message,
        )

    def _record_recover(self, message: str, current_date: date) -> None:
        self.recorder.record(
            gate="risk_recover", layer="portfolio_risk", action="recover",
            portfolio_id=self.portfolio_id if self.portfolio_id is not None else 0,
            bar_time=_midnight(current_date), message=message,
        )

    def check_max_drawdown(self, current_value: Decimal, peak_value: Decimal) -> bool:
        if peak_value == 0:
            return False
        drawdown = (peak_value - current_value) / peak_value
        return drawdown >= self.max_drawdown

    def check_daily_loss(self, daily_pnl: Decimal, initial_value: Decimal) -> bool:
        if initial_value == 0:
            return False
        loss = abs(daily_pnl) / initial_value if daily_pnl < 0 else 0
        return loss >= self.daily_loss_limit

    def daily_loss_base(self, initial_capital: Decimal) -> Decimal:
        """daily_loss 的分母。

        默认 = 初始资金（原口径，阈值恒定，历史结果可比）；
        daily_loss_on_equity_enabled 开启 = 上一交易日收盘净值（首日无前值回落初始资金），
        使 5% 阈值随净值滚动，等价"日内亏损 ≥ 昨日净值 5%"。
        """
        if (self.daily_loss_on_equity_enabled
                and self.prev_close_value is not None
                and self.prev_close_value > 0):
            return self.prev_close_value
        return initial_capital

    def daily_reset(self) -> None:
        """旧接口保留：清日级暂停。"""
        self.daily_pause_active = False
        self.daily_pause_resume_after = None

    def is_trading_halted(self) -> bool:
        """是否暂停新开仓（熔断或日内亏损暂停任一为真）。SELL 类不受影响。"""
        return self.circuit_breaker_active or self.daily_pause_active

    def update(self, total_value: Decimal, current_date: date, initial_capital: Decimal) -> None:
        """每根 bar 日终调用（回测）：跨日时补算上一日 daily_loss，同日仅更新峰值。

        日线回测每 bar 跨日：跨日补算上一日 = 逐日检查 daily_loss，语义与旧 update 兼容。
        分钟回测同日多 bar：只调 update_peak，不误触 daily_loss（日内亏损只在日终算）。
        循环结束后由 backtest_engine 调 finalize_last_day 补算最后一日（无后续跨日触发）。
        """
        if self._last_bar_date is not None and self._last_bar_date != current_date:
            self.enter_day(current_date, initial_capital)
        self.update_peak(total_value, current_date)

    def enter_day(self, current_date: date, initial_capital: Decimal) -> None:
        """新交易日首根 bar、on_bar 之前调用：跨日时补算上一日 daily_loss。

        回测引擎在每根 bar 的 on_bar 之前调此方法：上一日亏损在"次一交易日"首根
        即生效（暂停整日剥 BUY），恢复也在 on_bar 之前完成（恢复日首根即解除）。
        消除旧时序（update 在 on_bar 之后补算）导致的 off-by-one：暂停日在日线
        回测中整日失效、且恢复日首根误剥。recovery_date 传当日（current_date）。
        """
        if self._last_bar_date is not None and self._last_bar_date != current_date:
            self.update_daily(
                self._last_bar_total_value, self._last_bar_date, initial_capital,
                recovery_date=current_date,
            )

    def finalize_last_day(self, initial_capital: Decimal) -> None:
        """回测循环结束后补算最后一日 daily_loss。

        循环内 update 在跨日时补算上一日，最后一日因无后续跨日触发，
        需由引擎在 run 结束时显式调用此方法收尾。
        """
        if self._last_bar_date is not None:
            self.update_daily(self._last_bar_total_value, self._last_bar_date, initial_capital)

    def update_peak(
        self,
        total_value: Decimal,
        current_date: date,
        *,
        allow_peak_update: bool = True,
    ) -> None:
        """每根 bar 调用（实盘分钟级）：跨日刷新 prev_close、更新峰值、检测 max_drawdown 熔断 + 次日恢复。

        跨日检测：current_date 与上一根 bar 日期不同 → prev_close_value 刷新为
        上一根 bar 的 total_value（= 昨日最后一根 bar 总市值 = 昨日收盘基准）。
        分钟级每 bar 调：prev_close 只在跨日时刷新，不被分钟抖动覆盖（E6）。

        allow_peak_update=False：只维护跨日 prev_close / 当日末值 / 熔断次日恢复，
        不更新 peak、不检测 max_drawdown。供回测「日末 peak」可选保护使用，避免
        混合周期粗 bar 的周期末 close（未来价）污染组合峰值；默认 True 保持原行为。
        """
        # 1. 跨日刷新 prev_close（分钟级：prev_close = 昨日最后一根 bar 的 total_value）
        if self._last_bar_date is not None and self._last_bar_date != current_date:
            self.prev_close_value = self._last_bar_total_value
        self._last_bar_date = current_date
        self._last_bar_total_value = total_value

        # 2. 次日恢复：trigger 日的下一日起恢复（除非已转手动）
        if self.circuit_breaker_active and not self.manual_recovery:
            if self.breaker_trigger_date is not None and current_date > self.breaker_trigger_date:
                self.circuit_breaker_active = False
                self._record_recover(
                    "max_drawdown 熔断次日自动恢复（触发日 %s）" % self.breaker_trigger_date,
                    current_date,
                )

        if not allow_peak_update:
            return

        # 3. 更新峰值
        if total_value > self.peak_value:
            self.peak_value = total_value

        # 4. 检测 max_drawdown（未熔断且非手动时）
        if not self.circuit_breaker_active and not self.manual_recovery:
            if self.check_max_drawdown(total_value, self.peak_value):
                drawdown = (
                    (self.peak_value - total_value) / self.peak_value
                    if self.peak_value else Decimal("0")
                )
                self.circuit_breaker_active = True
                self.breaker_trigger_date = current_date
                self.consecutive_drawdown_triggers += 1
                if self.enable_manual_recovery and self.consecutive_drawdown_triggers >= 3:
                    self.manual_recovery = True
                if self.breaker_action in ("half", "liquidate"):
                    self.pending_disposal = self.breaker_action
                elif self.breaker_action == "notify":
                    self.recorder.record(
                        gate="breaker_action", layer="portfolio_risk",
                        action="notify",
                        portfolio_id=(self.portfolio_id
                                      if self.portfolio_id is not None else 0),
                        bar_time=_midnight(current_date),
                        param_name="breaker_action",
                        message="max_drawdown 触发，处置动作=notify（不自动减仓）",
                    )
                self._record_halt(
                    "max_drawdown", "max_drawdown", self.max_drawdown, drawdown,
                    current_date,
                    "峰值 %s 现值 %s 回撤 %s 触发熔断（第 %d 次%s）" % (
                        fmt_money(self.peak_value), fmt_money(total_value), fmt_pct(drawdown),
                        self.consecutive_drawdown_triggers,
                        "，累计 3 次转手动" if self.manual_recovery else "",
                    ),
                )

    def update_daily(
        self, total_value: Decimal, current_date: date, initial_capital: Decimal,
        recovery_date: Optional[date] = None,
        resume_after: Optional[date] = None,
    ) -> None:
        """日终一次调用（实盘 14:30 / 回测跨日补算）：算日内盈亏、检测 daily_loss 暂停 + 次日恢复。

        日内盈亏 daily_pnl = total_value - prev_close_value（昨日收盘基准，由 update_peak 跨日刷新）。
        recovery_date 用于次日恢复判断：回测跨日补算时传当日（current_date 是上一日），
        实盘 14:30 调用时默认 = current_date（当日）。同一日期不重复评估（_last_daily_date 守卫）。

        resume_after（P1-1）：触发时把「解除门槛」显式推到该日（含当日仍暂停），
        仅实盘 14:30 传入**次一交易日**——14:30 触发的暂停因此延续次日整日、D+2
        首 bar 才恢复（对齐回测「上一日收盘判日亏 → 暂停次日全天」）。None = 旧语义
        （触发日次日恢复），回测与历史调用逐字不变。
        """
        if recovery_date is None:
            recovery_date = current_date

        # 1. 次日恢复（用 recovery_date 判断，而非 current_date）；
        #    解除门槛优先用显式 resume_after（实盘尾盘触发），否则回落到触发日
        if self.daily_pause_active:
            gate = self.daily_pause_resume_after
            if gate is None:
                gate = self.daily_loss_trigger_date
            if gate is not None and recovery_date > gate:
                self.daily_pause_active = False
                self.daily_pause_resume_after = None
                self._record_recover(
                    "daily_loss 日内亏损暂停次日恢复（触发日 %s）" % self.daily_loss_trigger_date,
                    recovery_date,
                )

        # 2. 同日不重复评估（跨日补算与 finalize_last_day 不会对同一日二次触发）
        if self._last_daily_date == current_date:
            return
        self._last_daily_date = current_date

        # 3. 日内盈亏（首日无前值，pnl=0）
        if self.prev_close_value is None:
            daily_pnl = Decimal("0")
        else:
            daily_pnl = total_value - self.prev_close_value

        # 4. 检测 daily_loss（当日未暂停时）
        #    分母：默认初始资金（原口径）；开关开启时上一交易日收盘净值（见 daily_loss_base）
        if not self.daily_pause_active:
            base = self.daily_loss_base(initial_capital)
            if self.check_daily_loss(daily_pnl, base):
                loss = (
                    abs(daily_pnl) / base
                    if base and daily_pnl < 0 else Decimal("0")
                )
                self.daily_pause_active = True
                self.daily_loss_trigger_date = current_date
                # P1-1：实盘 14:30 传 resume_after=次一交易日 → 暂停覆盖次日整日
                self.daily_pause_resume_after = resume_after
                if self.breaker_action in ("half", "liquidate"):
                    self.pending_disposal = self.breaker_action
                elif self.breaker_action == "notify":
                    self.recorder.record(
                        gate="breaker_action", layer="portfolio_risk",
                        action="notify",
                        portfolio_id=(self.portfolio_id
                                      if self.portfolio_id is not None else 0),
                        bar_time=_midnight(current_date),
                        param_name="breaker_action",
                        message="daily_loss 触发，处置动作=notify（不自动减仓）",
                    )
                self._record_halt(
                    "daily_loss", "daily_loss_limit", self.daily_loss_limit, loss,
                    current_date,
                    "日内盈亏 %s（基准 %s%s）亏损 %s 触发暂停%s" % (
                        fmt_money(daily_pnl), fmt_money(base),
                        "，昨日收盘净值" if self.daily_loss_on_equity_enabled else "，初始资金",
                        fmt_pct(loss),
                        "，延续至次日（D+2 恢复）" if resume_after is not None else "当日暂停",
                    ),
                )
