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
        """纯数值判定仓位（不依赖文字状态），返回 (state, cap)。破位线优先。"""
        if index_close < self._cfg["breakdown_line"]:
            return "破位", float(self._cfg["position_cap"]["破位"])
        if chg is not None and chg <= -0.03:
            return "空头", float(self._cfg["position_cap"]["空头"])
        if index_ma20 is not None and index_close > index_ma20:
            return "强势", float(self._cfg["position_cap"]["强势"])
        return "震荡", float(self._cfg["position_cap"]["震荡"])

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
        """仓位 = min(档位上限, 0.6% ÷ 止损幅度)，再按档位区间收敛。"""
        t = self.tier_of(atr_pct)
        if t["stop_cap"] is None or t["pos_max"] <= 0:
            return 0.0
        risk_capped = self.risk_per_trade / max(float(t["stop_cap"]), 1e-9)
        pos = min(float(t["pos_max"]), risk_capped) * max(0.0, min(1.0, capital_ratio))
        return max(float(t["pos_min"]), pos) if pos > 0 else 0.0

    def clip_stop(self, cur: float, struct_stop: float, atr: float) -> float:
        """v1.2 止损夹取：d = clamp(近端结构位距离, 1.5×ATR, 档位上限)。"""
        if not cur or not atr or atr <= 0:
            return float(struct_stop)
        d = float(cur) - float(struct_stop)
        d = max(d, float(self._cfg["stop_atr_mult"]) * atr)
        d = min(d, self.stop_cap(atr / float(cur)) * float(cur))
        return round(float(cur) - d, 4)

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
    def drawdown(self) -> Dict[str, Any]:
        return dict(self._cfg["drawdown"])


D = _Discipline()
