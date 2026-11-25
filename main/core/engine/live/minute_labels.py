"""1m 标签约定（按源登记）+ 午休折叠 + 缺口审计（纯函数，无 IO 依赖）。

实测口径（2026-11-20 / 11-23 / 11-24，4 只 × 3 日，另以 6 只 × 6 日复核）：

- 常规日（11-20、11-23）：**所有源** 240 根 = 早盘 120（09:31..11:30）+
  午盘 120（13:01..15:00）；11:30 是「11:29–11:30」分钟的真实根，13:00 不存在。
- 异常日（2026-11-24）：
  * 通达信本地 ``.lc1``：240 = 早盘 **119**（09:31..11:29）+ 午盘 **121**
    （**13:00**..15:00）。13:00 承载的是「11:29–11:30」这一分钟（volume 与自有库
    11:30 根完全相等，且另有独立 13:01 根），不是 13:00–13:01。
  * TQ 1m（回测取数同源）：**239** = 119 + 120；11:30 那分钟被上游直接丢弃，
    也没有落到 13:00 → 该分钟在 TQ 侧真实缺失。
  * 自有库（7709 入库）：**241** = 120 + 121；11:30 与 13:00 是同一根的孪生。

因此：
1. **全天 240 是根数恒等式，不是「上午 120 + 下午 120」**——异常日 119 + 121
   仍是 240。缺口检测必须用「该源约定标签集 + 总根数 240」双条件，不能对称假设。
2. 13:00 从来不是 A 股有效 1m 标签（下午首根是 13:01）。它只可能承载跨午休
   落盘的 11:30 数据：有 11:30 孪生 → 丢 13:00；只有 13:00 → **改标为 11:30
   保留**（对应区间 11:29–11:30），不得丢根。
3. 源本身约定不产的标签（如 TQ 在异常日缺 11:30）才算缺口；由跨午休映射
   承载的 11:30 登记为「源级可解释缺口」，回放按台账对齐判定次数。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from datetime import time as dt_time
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

MORNING_START = dt_time(9, 31)
MORNING_END = dt_time(11, 30)
AFTERNOON_START = dt_time(13, 1)
AFTERNOON_END = dt_time(15, 0)
#: 午休边界标签：不是有效交易分钟，只在异常日承载 11:29–11:30 的数据。
LUNCH_LABEL = dt_time(13, 0)
#: 正常交易日全天 1m 根数（恒等式；不是上午/下午各 120 的对称假设）。
DAILY_BAR_TOTAL = 240
#: 13:00 改标为 11:30 后所代表的真实区间。
BRIDGE_INTERVAL = "11:29-11:30"

#: 按源登记的标签映射规则。
#: ``lunch_bridge`` 取值：
#: - ``relocate_1130_to_1300``：正常日产 11:30；异常日把该分钟落到 13:00；
#: - ``drop_1130``：正常日产 11:30；异常日直接丢弃该分钟（不落 13:00）；
#: - ``duplicate_1130_at_1300``：入库层可能同时写 11:30 与 13:00 孪生；
#: - ``none``：按采样分钟产出，无 11:30/13:00 约定。
SOURCE_RULES: Dict[str, dict] = {
    "tdx_lc1": {
        "label": "通达信本地 .lc1",
        "produces_1130": True,
        "produces_1300": False,
        "lunch_bridge": "relocate_1130_to_1300",
    },
    "tq_1m": {
        "label": "TQ/7709 下载 1m（回测取数同源）",
        "produces_1130": True,
        "produces_1300": False,
        "lunch_bridge": "drop_1130",
    },
    "tdx7709": {
        "label": "自有库 7709 入库 1m",
        "produces_1130": True,
        "produces_1300": False,
        "lunch_bridge": "duplicate_1130_at_1300",
    },
    "snapshot": {
        "label": "快照合成 1m",
        "produces_1130": "sampled",
        "produces_1300": False,
        "lunch_bridge": "none",
    },
}


def rule_for(source: str) -> dict:
    """取该源的标签规则；未登记源按「与 TQ 同约定」保守处理并标注。"""
    rule = SOURCE_RULES.get(str(source or ""))
    if rule is not None:
        return dict(rule)
    return {
        "label": str(source or "unknown"),
        "produces_1130": True,
        "produces_1300": False,
        "lunch_bridge": "unknown",
    }


# ----------------------------------------------------------------------
# 标签集合
# ----------------------------------------------------------------------

def canonical_labels(day: date) -> List[datetime]:
    """该交易日全部有效 1m 标签（240 个）：09:31..11:30 ∪ 13:01..15:00。"""
    out: List[datetime] = []
    for lo, hi in ((MORNING_START, MORNING_END),
                   (AFTERNOON_START, AFTERNOON_END)):
        cursor = datetime.combine(day, lo)
        limit = datetime.combine(day, hi)
        while cursor <= limit:
            out.append(cursor)
            cursor += timedelta(minutes=1)
    return out


def labels_between(start: Optional[datetime],
                   end: Optional[datetime]) -> List[datetime]:
    """``(start, end)`` 之间应存在的 1m 标签（不含两端）；跨日/逆序 → 空。"""
    if start is None or end is None or end <= start:
        return []
    if start.date() != end.date():
        return []
    out: List[datetime] = []
    cursor = start.replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit = end.replace(second=0, microsecond=0)
    while cursor < limit:
        moment = cursor.time()
        if (MORNING_START <= moment <= MORNING_END
                or AFTERNOON_START <= moment <= AFTERNOON_END):
            out.append(cursor)
        cursor += timedelta(minutes=1)
    return out


# ----------------------------------------------------------------------
# 午休折叠（13:00 → 11:30 / 丢孪生）
# ----------------------------------------------------------------------

def label_of(bar: dict) -> Optional[datetime]:
    """bar → 标签（分钟终点）；``bar_time`` 优先，其次 14 位 ``stime``。"""
    text = str(bar.get("bar_time") or "").strip()
    if len(text) >= 16:
        try:
            return datetime.strptime(text[:16], "%Y-%m-%d %H:%M")
        except ValueError:
            return None
    stime = str(bar.get("stime") or "").strip()
    if len(stime) >= 12 and stime[:12].isdigit():
        try:
            return datetime.strptime(stime[:12], "%Y%m%d%H%M")
        except ValueError:
            return None
    return None


def _stamp(label: datetime) -> str:
    return label.strftime("%Y-%m-%d %H:%M")


def _num(bar: dict, key: str) -> float:
    try:
        return float(bar.get(key) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _same_ohlcv(a: dict, b: dict) -> bool:
    """两根 1m 是否同一根（价 4 位、量整数容差 1 股）。"""
    for key in ("open", "high", "low", "close"):
        if abs(_num(a, key) - _num(b, key)) > 1e-4:
            return False
    return abs(_num(a, "volume") - _num(b, "volume")) <= 1.0


def fold_lunch_labels(bars: Sequence[dict]) -> Tuple[List[dict], dict]:
    """按源约定折叠 13:00 行（就地不改原对象，返回重排后的新列表）。

    - 同日已有 11:30 → 丢 13:00（``duplicate_1130`` 同值 / ``placeholder`` 异值）；
    - 同日没有 11:30 → 把 13:00 改标为 11:30 保留（区间 ``11:29-11:30``）。
    """
    kept: List[dict] = []
    droppable: List[Tuple[dict, str]] = []
    relabel: List[Tuple[dict, datetime]] = []
    info: dict = {"dropped": [], "relabeled": [], "interval": BRIDGE_INTERVAL}
    # 先按 (日期, 标签) 归组定位 11:30 / 13:00。
    by_day: Dict[str, Dict[str, dict]] = {}
    for bar in bars or []:
        label = label_of(bar)
        if label is None:
            kept.append(dict(bar))
            continue
        by_day.setdefault(label.date().isoformat(), {})[
            label.strftime("%H:%M")] = bar
    for day_text, slots in by_day.items():
        lunch = slots.get("13:00")
        if lunch is None:
            continue
        morning = slots.get("11:30")
        if morning is not None:
            reason = "duplicate_1130" if _same_ohlcv(lunch, morning) else "placeholder"
            droppable.append((lunch, reason))
            info["dropped"].append({"day": day_text, "reason": reason})
        else:
            relabel.append((lunch, datetime.strptime(
                "%s 11:30" % day_text, "%Y-%m-%d %H:%M")))
            info["relabeled"].append(
                {"day": day_text, "from": "13:00", "to": "11:30"})
    drop_ids = {id(bar) for bar, _ in droppable}
    relabel_map = {id(bar): label for bar, label in relabel}
    out: List[dict] = []
    for bar in bars or []:
        if id(bar) in drop_ids:
            continue
        item = dict(bar)
        new_label = relabel_map.get(id(bar))
        if new_label is not None:
            item["bar_time"] = _stamp(new_label)
            stime = str(item.get("stime") or "")
            if len(stime) >= 12 and stime[:12].isdigit():
                item["stime"] = new_label.strftime("%Y%m%d%H%M") + stime[12:]
        out.append(item)
    out.sort(key=lambda b: (label_of(b) or datetime.min, str(b.get("bar_time") or "")))
    return out, info


# ----------------------------------------------------------------------
# 缺口审计（源约定标签集 + 总根数 240 双条件）
# ----------------------------------------------------------------------

def _hhmm(label: datetime) -> str:
    return label.strftime("%H:%M")


def audit_day(source: str, day: date, bars: Sequence[dict],
              fold_info: Optional[dict] = None) -> dict:
    """审计某源某交易日的 1m 覆盖，返回缺口台账行所需的全部字段。

    ``fold_info`` 传 :func:`fold_lunch_labels` 的结果；即使外面已折叠，
    也据此识别「已知跨午休映射」，避免把映射承载的 11:30 误报成缺口。
    """
    expected = canonical_labels(day)
    expected_set = set(expected)
    present: List[datetime] = []
    for bar in bars or []:
        label = label_of(bar)
        if label is not None and label.date() == day:
            present.append(label)
    present_set = set(present)
    missing = [t for t in expected if t not in present_set]
    unexpected = sorted({t for t in present_set if t not in expected_set})
    lunch_present = dt_time(13, 0) in {t.time() for t in present_set}
    bridged = bool(lunch_present)
    if fold_info:
        bridged = bridged or bool(fold_info.get("relabeled")
                                  or fold_info.get("dropped"))
    # 13:00 若存在（未折叠的原始行），它本身就是跨午休映射的载体，不算「非约定标签」。
    if bridged:
        unexpected = [t for t in unexpected if t.time() != LUNCH_LABEL]

    explainable: List[dict] = []
    unexplained: List[str] = []
    for label in missing:
        if label.time() == MORNING_END and bridged:
            explainable.append({
                "label": "11:30",
                "reason": "lunch_bridge",
                "interval": BRIDGE_INTERVAL,
            })
        else:
            unexplained.append(_hhmm(label))

    morning = [t for t in present if MORNING_START <= t.time() <= MORNING_END]
    # 午盘按源实际行统计：含跨午休落在 13:00 的那根（异常日 = 121 根），
    # 不能按「13:01..15:00 的 120 根」对称统计。
    afternoon = [t for t in present
                 if MORNING_END < t.time() <= AFTERNOON_END]
    total = len(present)
    rule = rule_for(source)
    return {
        "source": str(source),
        "source_label": rule["label"],
        "trade_date": day.isoformat(),
        "total": total,
        "expected_total": DAILY_BAR_TOTAL,
        "total_ok": total == DAILY_BAR_TOTAL,
        "morning": {
            "count": len(morning),
            "first": _hhmm(min(morning)) if morning else None,
            "last": _hhmm(max(morning)) if morning else None,
        },
        "afternoon": {
            "count": len(afternoon),
            "first": _hhmm(min(afternoon)) if afternoon else None,
            "last": _hhmm(max(afternoon)) if afternoon else None,
        },
        "missing": [_hhmm(t) for t in missing],
        "explainable": explainable,
        "unexplained": unexplained,
        "unexpected": [_hhmm(t) for t in unexpected],
        "known_lunch_mapping": bool(bridged),
        # 判定次数是否受影响：真缺（不可解释）或总根数不等于 240。
        "affects_judgment": bool(unexplained) or total != DAILY_BAR_TOTAL,
    }


__all__ = [
    "AFTERNOON_END", "AFTERNOON_START", "BRIDGE_INTERVAL", "DAILY_BAR_TOTAL",
    "LUNCH_LABEL", "MORNING_END", "MORNING_START", "SOURCE_RULES",
    "audit_day", "canonical_labels", "fold_lunch_labels", "label_of",
    "labels_between", "rule_for",
]
