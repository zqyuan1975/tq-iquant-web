"""
执行纪律 — 单一权威参数源（v1.2，2026-11-20）
================================================
本模块是仓位 / 止损 / 止盈 / 风控 / 铁律数值的唯一出口。
任何策略、回测、报告模块都必须从这里取值，禁止再在各自文件里硬编码。

设计：
  1. FROZEN_V12 为 v1.2 冻结常量（代码级兜底）——即使 config.yaml 缺失或被改旧，
     代码仍按 v1.2 执行，杜绝"改了配置却没改引擎"的漂移。
  2. config.yaml 的 discipline 段可覆盖，但覆盖值会与 FROZEN_V12 做一致性校验：
     仅当配置值 == 冻结值时生效；不一致时以冻结值为准并记 warning。
  3. 判据层（core/chan.py、core/wyckoff.py 的信号判定）不依赖本模块。

用法：
  from strategy.discipline_config import D
  D.position_cap("强势")
  D.stop_tier(atr_pct)
  D.take_profit_plan(entry, stop, cur)
  D.IRON_RULES
"""
from typing import Any, Dict, List, Optional
import os
import yaml

# ============================================================
# v1.2 冻结常量 — 唯一权威基准（与《投资纪律.md》v1.2 一一对应）
# ============================================================
FROZEN_V12: Dict[str, Any] = {
    "version": "1.2",
    "risk_per_trade": 0.006,              # 单笔最大亏损 ≤ 组合 0.6%
    "position_cap": {                     # 总仓位上限（投资纪律 4.4 / 五）
        "强势": 0.30, "震荡": 0.20, "破位": 0.10, "空头": 0.00,
    },
    "breakdown_line": 3574.27,            # 上证生命线（破位判定）
    "alert_line": 3658.03,                # 上证警戒线（禁满仓）
    "growth_line": 2494.22,               # 创业板生命线（成长零仓位）
    "stop_atr_mult": 1.5,                 # 止损下限 1.5×ATR14
    "volatility_tiers": [                 # 波动四档（投资纪律 4.2）
        {"name": "①", "atr_max": 0.035, "stop_cap": 0.053, "pos_min": 0.04, "pos_max": 0.05, "r1_min": 1.5},
        {"name": "②", "atr_max": 0.053, "stop_cap": 0.080, "pos_min": 0.03, "pos_max": 0.04, "r1_min": 1.5},
        {"name": "③", "atr_max": 0.080, "stop_cap": 0.120, "pos_min": 0.02, "pos_max": 0.02, "r1_min": 2.0},
        {"name": "④", "atr_max": None,  "stop_cap": None,  "pos_min": 0.00, "pos_max": 0.00, "r1_min": None},
    ],
    "take_profit": {                      # 分批止盈（投资纪律 二 / SKILL.md 核心参数）
        "first_r": 1.5, "first_fraction": 0.50,
        "second_r": 2.5, "second_fraction": 0.30,
        "tail_fraction": 0.20,
        "tail_trail_atr": 1.5, "tail_trail_ma": 5,
    },
    "frequency": {                        # 交易频率与熔断（投资纪律 4.4 / 七）
        "max_new_per_day": 2, "max_new_per_day_pct": 0.07,
        "max_per_week": 2, "max_per_month": 8,
        "stop_streak_pause": 3, "stop_streak_days": 3,
        "week_stop_pause": 2,
    },
    # 入场/持仓纪律补口（投资纪律 二/三/四.3/五/七；2026-12-02 文档缺口对齐）
    # 口径全部来自文档正文，不在各引擎里另写数字。
    "entry": {
        "week_trend_required": True,      # 周线↑ 为入场必要条件（文档六 校验1）
        "amount_min": 0.8e8,              # 校验环节个股当日成交额 >0.8 亿（文档六 校验1）
        "same_sector_max": 2,             # 同板块 ≤2 只（文档 4.4 / 六 校验4）
        "time_stop_days": 5,              # 买入后 5 个交易日未创新高且破 MA5 → 减半（文档七）
        "time_stop_days_tier3": 3,        # 档③ 3 日（文档 4.3-1）
        "false_breakout_vol_ratio": 1.2,  # 假突破：量比 <1.2 或额<5日均额（文档二）
        "false_breakout_amount_window": 5,
        "long_shadow_ratio": 1.5,         # 长上影：上影 > 实体 1.5 倍（文档一④）
        "tier3_ratio_cap": 0.04,          # 档③ 同档合计 ≤4%（文档 4.3-3）
        "breadth_strong": 0.60,           # 宽度 >60% 才算强势（文档五）
        "breadth_range_min": 0.30,        # 震荡 30–60%；回踩单前置 ≥30%
        "breadth_min_sample": 30,         # 宽度样本下限，低于此判「未知」
    },
    "drawdown": {"month_pause": 0.05, "year_pause": 0.10},
    "iron_rules": [                       # 铁律（投资纪律 十一，v1.2 口径）
        "无量化信号不交易，信号不共振不交易，量能不确认不交易",
        "买入只在14:30-14:50，其余时间不操作",
        "止损无条件执行，不扛单、不补仓、不抄底亏损股",
        "仓位严格按量化规则，单票不超5%，单笔风险不超组合0.6%",
        "每日每周每月必须复盘，不复盘不交易",
        "不做ST股、妖股、无量股、高位题材股",
        "连续3笔止损停3日；单周止损2次当周停新仓；月回撤5%空仓观望",
        "缠论定位置，威科夫定真假，量价共振才是真买点真卖点",
    ],
}

IRON_RULES: List[str] = FROZEN_V12["iron_rules"]


def _load_config() -> Dict[str, Any]:
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.yaml")
    try:
        with open(p, "r", encoding="utf-8") as f:
            return (yaml.safe_load(f) or {}).get("discipline") or {}
    except Exception:
        return {}


class _Discipline:
    """不可变快照；所有取值方法返回副本，防止调用方改脏全局。"""

    def __init__(self):
        self._cfg = dict(FROZEN_V12)
        self._warnings: List[str] = []
        self._merge_checked(_load_config())

    def _merge_checked(self, cfg: Dict[str, Any]) -> None:
        """配置只允许与冻结值一致；不一致一律以冻结值为准并记录。"""
        for k, v in cfg.items():
            if k not in FROZEN_V12:
                self._warnings.append(f"discipline.{k} 不在 v1.2 冻结清单，已忽略")
                continue
            if isinstance(v, dict) and isinstance(FROZEN_V12[k], dict):
                for sk, sv in v.items():
                    if sk not in FROZEN_V12[k]:
                        self._warnings.append(f"discipline.{k}.{sk} 未知，已忽略")
                    elif FROZEN_V12[k][sk] != sv:
                        self._warnings.append(
                            f"discipline.{k}.{sk}={sv} 与 v1.2={FROZEN_V12[k][sk]} 不符，以 v1.2 为准")
            elif FROZEN_V12[k] != v:
                self._warnings.append(f"discipline.{k}={v} 与 v1.2={FROZEN_V12[k]} 不符，以 v1.2 为准")

    @property
    def warnings(self) -> List[str]:
        return list(self._warnings)

    @property
    def version(self) -> str:
        return self._cfg["version"]

    @property
    def risk_per_trade(self) -> float:
        return float(self._cfg["risk_per_trade"])

    def position_cap(self, state: str) -> float:
        """市场状态 → 总仓位上限。兼容旧状态名映射，绝不再出现 70/80/60/50%。"""
        caps = self._cfg["position_cap"]
        s = str(state or "")
        if any(k in s for k in ("破位", "空头", "强空头", "弱势空头", "下跌")):
            return float(caps["破位"] if "破位" in s else caps["空头"])
        if any(k in s for k in ("强势", "强多头")):
            return float(caps["强势"])
        return float(caps["震荡"])  # 震荡/盘整/平稳偏多/弱多头/未知 → 一律 20%

    def position_cap_by_price(self, index_close: float, index_ma20: Optional[float] = None,
                              week_up: Optional[bool] = None, chg: Optional[float] = None) -> tuple:
        """纯数值判定仓位（不依赖文字状态），返回 (state, cap)。破位线优先。

        ``chg`` 口径（2026-12-02 统一）：**比例**（-0.032 = 跌 3.2%），
        不再接受百分点，调用方必须自行换算后再传入。
        触发语义严格为「上证单日跌幅 > 3%」：
          * -3.20% → 触发（chg=-0.032 < -0.03）
          * -3.00% → **不触发**（边界值不算「超过」，按震荡处理）
          * -0.50% / -1.50% → 不触发（单调：跌幅越大越容易触发）
        """
        if index_close < self._cfg["breakdown_line"]:
            return "破位", float(self._cfg["position_cap"]["破位"])
        if chg is not None and chg < -0.03:
            return "空头", float(self._cfg["position_cap"]["空头"])
        if index_ma20 is not None and index_close > index_ma20:
            return "强势", float(self._cfg["position_cap"]["强势"])
        return "震荡", float(self._cfg["position_cap"]["震荡"])

    def max_positions(self) -> int:
        """持仓数量上限（config.yaml risk.持仓数量上限，v1.2 文档值 6）。

        只作组合级约束的唯一出口：回测 ``_portfolio_max_positions`` 与实盘
        组合闸共用，不在引擎里另写数字。
        """
        try:
            import os
            import yaml
            p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             "config.yaml")
            with open(p, encoding="utf-8") as f:
                cfg = (yaml.safe_load(f) or {}).get("risk") or {}
            return max(1, int(cfg.get("持仓数量上限") or 6))
        except Exception:
            return 6

    def tier_of(self, atr_pct: float) -> Dict[str, Any]:
        """按 ATR14/价格 判档，返回该档参数副本。>8% 为④不做。"""
        for t in self._cfg["volatility_tiers"]:
            if t["atr_max"] is not None and atr_pct <= t["atr_max"]:
                return dict(t)
        return dict(self._cfg["volatility_tiers"][-1])

    def stop_cap(self, atr_pct: float) -> float:
        t = self.tier_of(atr_pct)
        return float(t["stop_cap"]) if t["stop_cap"] is not None else 0.0

    def position_by_tier(self, atr_pct: float, capital_ratio: float = 1.0) -> float:
        """仓位 = min(档位上限, 0.6% ÷ 止损幅度)，再按档位区间收敛。

        ATR 缺失/为 0/NaN → 返回 0（fail-closed）：不再落到①档给 5% 仓位。
        """
        try:
            v = float(atr_pct)
        except (TypeError, ValueError):
            return 0.0
        if not (v > 0) or v != v:      # NaN / 0 / 负数一律不可用
            return 0.0
        t = self.tier_of(v)
        if t["stop_cap"] is None or t["pos_max"] <= 0:
            return 0.0
        risk_capped = self.risk_per_trade / max(float(t["stop_cap"]), 1e-9)
        pos = min(float(t["pos_max"]), risk_capped) * max(0.0, min(1.0, capital_ratio))
        return max(float(t["pos_min"]), pos) if pos > 0 else 0.0

    def clip_stop(self, cur: float, struct_stop: float, atr: float) -> Optional[float]:
        """v1.2 止损夹取：d = clamp(近端结构位距离, 1.5×ATR, 档位上限)。

        ATR 缺失/为 0/NaN（或价格无效）→ 返回 ``None``（不可用标记），
        由调用方拒单/不出池；**不再**返回未夹取的结构止损（fail-closed）。
        """
        try:
            c, s, a = float(cur or 0), float(struct_stop or 0), float(atr or 0)
        except (TypeError, ValueError):
            return None
        if not (c > 0) or not (s > 0) or not (a > 0):
            return None
        if c != c or s != s or a != a:     # NaN
            return None
        d = c - s
        d = max(d, float(self._cfg["stop_atr_mult"]) * a)
        d = min(d, self.stop_cap(a / c) * c)
        return round(c - d, 4)

    def take_profit_plan(self, entry: float, stop: float, cur: float) -> Dict[str, Any]:
        """返回 R 倍数止盈计划：目标价、减仓比例、是否已触发。R = 入场 − 止损。"""
        tp = self._cfg["take_profit"]
        R = float(entry) - float(stop)
        valid = (float(stop) > 0 and float(entry) > 0 and R > 0)
        out: Dict[str, Any] = {
            "entry": float(entry), "stop": float(stop), "R": round(R, 4),
            "valid": valid,
            "t1_price": round(float(entry) + tp["first_r"] * R, 4) if R > 0 else None,
            "t2_price": round(float(entry) + tp["second_r"] * R, 4) if R > 0 else None,
            "t1_fraction": tp["first_fraction"], "t2_fraction": tp["second_fraction"],
            "tail_fraction": tp["tail_fraction"],
            "tail_trail_atr": tp["tail_trail_atr"], "tail_trail_ma": tp["tail_trail_ma"],
        }
        if valid:
            r_mult = (float(cur) - float(entry)) / R
            out["r_mult"] = round(r_mult, 3)
            out["stage"] = ("t1" if r_mult < tp["first_r"] else
                            "t2" if r_mult < tp["second_r"] else "tail")
        else:
            out["r_mult"] = None
            out["stage"] = "invalid"
        return out

    @property
    def frequency(self) -> Dict[str, Any]:
        return dict(self._cfg["frequency"])

    @property
    def entry(self) -> Dict[str, Any]:
        """入场补口参数（周线↑/0.8亿/同板块/时间止损/假突破/长上影/宽度）。"""
        return dict(self._cfg.get("entry") or {})

    def time_stop_days(self, tier_name: Optional[str] = None) -> int:
        """时间止损天数：档③ 3 日，其余档 5 日（文档 4.3-1 / 七）。"""
        e = self.entry
        return int(e.get("time_stop_days_tier3", 3) if str(tier_name or "") == "③"
                   else e.get("time_stop_days", 5))

    def r1_min(self, atr_pct: float) -> float:
        """第一目标 R 门槛（①/② 1.5R，③ 2.0R，④ None）。"""
        t = self.tier_of(atr_pct)
        return float(t["r1_min"]) if t.get("r1_min") is not None else 0.0

    def tier3_enabled(self, index_close: Optional[float],
                      index_ma20: Optional[float]) -> bool:
        """档③ 启用前提：上证站上 MA20（数据缺失一律不启用，保守）。"""
        try:
            if index_close is None or index_ma20 is None:
                return False
            return float(index_close) > float(index_ma20)
        except (TypeError, ValueError):
            return False

    @property
    def drawdown(self) -> Dict[str, Any]:
        return dict(self._cfg["drawdown"])


D = _Discipline()
