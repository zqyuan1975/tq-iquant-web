"""日线 vs 当日 1m 汇总交叉校验（只观测：不一致只告警，不阻断、不改判）。

实测口径（2026-11-24 688825，自有库 vs TQ 1d，均不复权）：
- 1d close 36.26 == 当日最后一根 1m（15:00）close 36.26；
- 1d volume 321,238,944 vs Σ1m volume 321,238,900，差 44 股 = 逐根「手→股」
  取整漂移（相对误差 1.4e-7）；
- 量纲一致（都是股），不做任何系数换算；
- 2026-11-24 自有库有 241 行：11:30 与 13:00 是同一根的孪生（13:00 承载
  11:29–11:30）。汇总必须按源约定折叠（丢孪生 / 改标保留），否则 volume
  会多算一根（实测 688825 多算 1,168,900 股）。
"""
from __future__ import annotations

from datetime import date
from typing import Dict, List, Optional

from core.engine.live.minute_labels import fold_lunch_labels, label_of

# 默认阈值：收盘价 0.1%（常见 tick 占比的十分之一量级）；成交量 0.5%
# （覆盖逐根取整与尾盘集合竞价口径差）。超出即告警，不做任何修正。
DEFAULT_MAX_CLOSE_DEV_PCT = 0.1
DEFAULT_MAX_VOLUME_DEV_PCT = 0.5


def aggregate_1m_day(store, code: str, day: date,
                     period: str = "1m") -> Optional[dict]:
    """自有库某票当日的 1m 汇总（close=最后一根、volume=Σ、bars=根数）。

    先按源约定折叠 13:00（与读取层同规则：有 11:30 孪生则丢，只有 13:00 则
    改标为 11:30 保留），再汇总。无数据 → None。
    """
    rows = store.bars_between(code, period, day.isoformat(), day.isoformat())
    if not rows:
        return None
    kept, _info = fold_lunch_labels(rows)
    kept = [r for r in kept
            if (label_of(r) is not None and label_of(r).date() == day)]
    if not kept:
        return None
    return {
        "bars": len(kept),
        "close": float(kept[-1].get("close") or 0.0),
        "volume": int(sum(float(r.get("volume") or 0.0) for r in kept)),
        "first": str(kept[0].get("bar_time", ""))[11:16],
        "last": str(kept[-1].get("bar_time", ""))[11:16],
        "folded": len(rows) - len(kept),
    }


def cross_check_day(
    store,
    day: date,
    daily: Dict[str, dict],
    max_close_dev_pct: float = DEFAULT_MAX_CLOSE_DEV_PCT,
    max_volume_dev_pct: float = DEFAULT_MAX_VOLUME_DEV_PCT,
) -> dict:
    """逐票比较「日线 close/volume」与「当日 1m 汇总」，返回差异报告。

    ``daily`` 形如 ``{code: {"close": .., "volume": ..}}``（引擎 16:00 终审的
    日线 bar）。只统计、不修改任何数据；``missing`` 是库内缺当日 1m 的票。
    """
    checked = 0
    missing: List[str] = []
    mismatches: List[dict] = []
    for code, bar in (daily or {}).items():
        agg = aggregate_1m_day(store, code, day)
        if agg is None:
            missing.append(str(code))
            continue
        checked += 1
        close = float(bar.get("close") or 0.0)
        volume = float(bar.get("volume") or 0.0)
        close_dev = (abs(close - agg["close"]) / agg["close"] * 100.0
                     if agg["close"] else None)
        volume_dev = (abs(volume - agg["volume"]) / agg["volume"] * 100.0
                      if agg["volume"] else None)
        bad_close = close_dev is not None and close_dev > max_close_dev_pct
        bad_volume = volume_dev is not None and volume_dev > max_volume_dev_pct
        if not (bad_close or bad_volume):
            continue
        mismatches.append({
            "code": str(code),
            "daily_close": round(close, 4),
            "m1_close": round(agg["close"], 4),
            "close_dev_pct": None if close_dev is None else round(close_dev, 4),
            "daily_volume": int(volume),
            "m1_volume": agg["volume"],
            "volume_dev_pct": None if volume_dev is None else round(volume_dev, 4),
            "bars_1m": agg["bars"],
            "window": [agg["first"], agg["last"]],
        })
    return {
        "checked": checked,
        "missing": missing,
        "mismatches": mismatches,
        "max_close_dev_pct": float(max_close_dev_pct),
        "max_volume_dev_pct": float(max_volume_dev_pct),
    }


def format_report(report: dict, trade_date: date) -> str:
    """一行摘要（日志/事件 message 用）。"""
    if not report["mismatches"]:
        return ("日线/1m 交叉校验通过：%d 只（库缺 1m %d 只，容差 close %.2f%% / "
                "volume %.2f%%）" % (
                    report["checked"], len(report["missing"]),
                    report["max_close_dev_pct"], report["max_volume_dev_pct"]))
    parts = []
    for item in report["mismatches"][:5]:
        parts.append("%s close %s/%s(%s%%) vol %s/%s(%s%%)" % (
            item["code"], item["daily_close"], item["m1_close"],
            "-" if item["close_dev_pct"] is None else item["close_dev_pct"],
            item["daily_volume"], item["m1_volume"],
            "-" if item["volume_dev_pct"] is None else item["volume_dev_pct"]))
    return "日线/1m 不一致 %d 只（校验 %d 只，%s）：%s" % (
        len(report["mismatches"]), report["checked"], trade_date, "；".join(parts))
