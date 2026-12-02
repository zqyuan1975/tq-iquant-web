"""复盘报告第七节「持仓信号监控」的平台侧结构化数据源（2026-12-02）。

## 为什么不再读 vendored 的 state/portfolio.json

vendored ``main.py::_load_portfolio`` 读的是手工维护的
``vendor/chan_v12/state/portfolio.json``，而写它的 ``_save_portfolio`` 全仓没有
调用点、文件也不存在 —— 归档报告的第七节因此永远输出「当前无持仓」，与真实
账户完全脱节。本模块把第七节的持仓改为**当前缠论接入账户的柜台实时持仓**
（``chan_engine_probe.position_snapshot``，只读），不在 vendored 侧打补丁。

## 数据来源（唯一两条，互不替代）

1. 柜台持仓：``chan_engine_probe`` 只读探测当前接入账户（engine/mode 同下单链）。
   **读失败 ≠ 空仓**：``ok=False`` 时页面显示「持仓状态未知 + 原因」，绝不拿
   0 行冒充空仓，也绝不回退到平台实盘快照（``live_account_position_snapshots``
   / ``seam_positions_json``）或任何旧留档来「补」出持仓。
2. 缠论命令单：``chan_holdings_service._positions_from_filled``（status=filled
   聚合），只用于判定「这只票是不是缠论买来的」以及提供建仓成本/止损/档位。

持仓来源划分：
  * ``chan``     —— 代码出现在缠论已成交命令单里 → 缠论持仓，始终进风控；
  * ``external`` —— 账户里有、但缠论没买过 → 外部持仓（账户原有）；
    授权（``chan_position_scope``）后才进风控，未授权只展示。

## 当日 / 历史

``is_current`` 为真（当日，或今天休市时的最近交易日）才返回实时账户持仓；
历史日期一律不返回持仓（``mode=archive``），由前端继续展示归档 markdown 并
显式标注「归档快照，非当前账户」——今天的持仓不会被写进历史报告。
"""
from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from .chan_codes import norm_code

logger = logging.getLogger("core.chan.account_holdings")

#: 柜台持仓快照的复用时长（秒）：缓存成功过就复用，避免每次开页面都抢 TQ 锁。
_SNAPSHOT_TTL_SECONDS = 60.0
#: 读失败后的抑制时长（秒）：失败也缓存一会，避免页面 15s 轮询把柜台打爆。
_SNAPSHOT_FAIL_TTL_SECONDS = 30.0


def _now() -> datetime:
    from core.engine.live.timing import now_shanghai
    return now_shanghai()


def _as_date(value: Any, fallback: date) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").replace("-", "").strip()
    if len(text) == 8 and text.isdigit():
        return date(int(text[:4]), int(text[4:6]), int(text[6:]))
    return fallback


def _last_trading_day(day: date) -> date:
    """最近交易日（周末 + 内置休市表；复用平台同一份日历，不另建一张）。"""
    try:
        from core.services.market_gate_service import _last_trading_day_on_or_before
        return _last_trading_day_on_or_before(day)
    except Exception:  # noqa: BLE001 — 日历不可用时只按工作日兜底
        from datetime import timedelta
        d = day
        while d.weekday() >= 5:
            d = d - timedelta(days=1)
        return d


def is_current_day(asof: date, now: Optional[datetime] = None) -> bool:
    """asof 是否属于「当前」：当日，或今天休市时的最近交易日。"""
    today = (now or _now()).date()
    if asof == today:
        return True
    last = _last_trading_day(today)
    return last != today and asof == last


# ---------------------------------------------------------------------------
# 行情（现价 / 峰值）：只读 vendored 日线缓存
# ---------------------------------------------------------------------------

def _day_rows(code: str) -> List[Dict[str, Any]]:
    try:
        from .chan_data_service import _load_rows
        return _load_rows(code, "A", period="day") or []
    except Exception:  # noqa: BLE001
        return []


def _price_and_peak(code: str, asof: date, entry_date: Optional[str]) -> Dict[str, Any]:
    """该票截至 asof 的收盘价与建仓以来峰值（最高价）。

    峰值只从建仓日算起；外部持仓没有建仓日期 → ``peak=None`` +
    ``peak_basis`` 写明原因，**不拿历史任意高点冒充当前持仓峰值**。
    """
    rows = [r for r in _day_rows(code)
            if str(r.get("date") or "")[:10] and str(r.get("date"))[:10] <= asof.isoformat()]
    price = None
    if rows:
        try:
            price = float(rows[-1].get("close") or 0) or None
        except (TypeError, ValueError):
            price = None
    entry = str(entry_date or "")[:10]
    if not entry:
        return {"price": price, "peak": None,
                "peak_basis": "不计算（外部持仓无建仓日期，不用历史任意高点代替）"}
    highs: List[float] = []
    for r in rows:
        if str(r.get("date"))[:10] < entry:
            continue
        try:
            highs.append(float(r.get("high") or 0))
        except (TypeError, ValueError):
            continue
    highs = [x for x in highs if x > 0]
    return {"price": price,
            "peak": round(max(highs), 3) if highs else None,
            "peak_basis": ("建仓日以来最高价" if highs
                           else "不计算（建仓日之后无K线缓存）")}


# ---------------------------------------------------------------------------
# 账户快照
# ---------------------------------------------------------------------------

def _default_account() -> tuple:
    try:
        from . import chan_engine_probe as probe
        return probe.default_engine(), probe.default_mode()
    except Exception:  # noqa: BLE001
        return "tdx_tq", "live"


def _binding(engine: str, mode: str) -> Dict[str, Any]:
    try:
        from .chan_broker import binding
        return binding(engine, mode)
    except Exception as exc:  # noqa: BLE001 — 解析失败照实说，不装作已隔离
        return {"engine": engine, "mode": mode, "label": "账户解析失败（%s）" % exc,
                "account_type": "", "source": "unknown", "platform_scope": None}


def _account_view(engine: str, mode: str) -> Dict[str, Any]:
    """账户摘要：**只给脱敏标签**，不把资金账号原文回给前端。"""
    b = _binding(engine, mode)
    return {
        "engine": engine, "mode": mode,
        "label": b.get("label") or "未知账户",
        "channel": b.get("channel"),
        "account_type": b.get("account_type") or "",
        "source": b.get("source") or "unknown",
        "locked": bool(b.get("locked")),
        "platform_scope": b.get("platform_scope"),
    }


def _account_snapshot(engine: str, mode: str, refresh: bool,
                      snapshot: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """只读账户持仓：显式 refresh→真读柜台；否则先用缓存，从未成功过才真读。

    失败后 ``_SNAPSHOT_FAIL_TTL_SECONDS`` 内复用失败结果，避免页面轮询反复
    抢 TQ 锁；成功后 ``_SNAPSHOT_TTL_SECONDS`` 内复用。
    """
    if snapshot is not None:
        return snapshot
    from . import chan_engine_probe as probe
    if not refresh:
        cached = probe.cached_positions(engine, mode)
        age = cached.get("age_seconds")
        if cached.get("ok"):
            if age is None or age <= _SNAPSHOT_TTL_SECONDS:
                return dict(cached, from_cache=True)
        elif age is not None and age <= _SNAPSHOT_FAIL_TTL_SECONDS:
            return dict(cached, from_cache=True)
    out = probe.position_snapshot(engine, mode)
    return dict(out, from_cache=False)


# ---------------------------------------------------------------------------
# 持仓组装
# ---------------------------------------------------------------------------

def _chan_positions(db, asof: date) -> List[Dict[str, Any]]:
    from .chan_holdings_service import _positions_from_filled
    return _positions_from_filled(db, asof)


def _external_eval_item(code: str, row: Dict[str, Any], name: Optional[str]) -> Dict[str, Any]:
    """柜台外部持仓 → 持仓判定输入（成本取柜台成本，无止损价/建仓日）。

    没有初始止损价意味着 vendored 的 R 倍数分批止盈不可算（会如实报「缺少有效
    初始止损价」），只剩幅度兜底 8% / 20日线 / 量能 / 结构等止损判据——这是
    外部持仓的客观限制，不伪造止损价。
    """
    cost = float(row.get("cost") or 0)
    return {
        "code": code, "name": name, "quantity": int(row.get("volume") or 0),
        "orig_quantity": int(row.get("volume") or 0),
        "entry_price": cost, "entry_date": "", "initial_stop": 0.0,
        "buy_low": 0.0, "buy_type": "外部持仓", "tp_stage": 0,
        "stop_line": 0.0, "risk_flags": [], "stop_pct": None,
        "source": "external", "external": True,
    }


def _names(codes: List[str]) -> Dict[str, str]:
    try:
        from .chan_universe_service import _name_map
        m = _name_map()
        return {c: m.get(c, "") for c in codes}
    except Exception:  # noqa: BLE001
        return {}


def _row_view(code: str, name: Optional[str], source: str,
              quantity: int, available: Optional[int], cost: float,
              position: Optional[Dict[str, Any]],
              judged: Optional[Dict[str, Any]],
              scope: Optional[Dict[str, Any]],
              asof: date) -> Dict[str, Any]:
    """单行展示视图：数量/可用/成本取柜台；判定字段来自 vendored 判据。"""
    entry_date = str((position or {}).get("entry_date") or "")[:10] or None
    quote = _price_and_peak(code, asof, entry_date if source == "chan" else None)
    j = judged or {}
    price = j.get("price")
    if price in (None, ""):
        price = quote["price"]
    try:
        price = float(price) if price is not None else None
    except (TypeError, ValueError):
        price = None
    entry_price = float((position or {}).get("entry_price") or 0) or cost
    pnl = j.get("pnl")
    if pnl is None and price and entry_price > 0:
        pnl = price / entry_price - 1
    if source == "external":
        s = scope or {}
        authorized = bool(s.get("authorized", s.get("enabled", False)))
    else:
        authorized = True
    row: Dict[str, Any] = {
        "code": code, "name": name or (position or {}).get("name") or "",
        "source": source,
        "source_text": ("缠论命令单成交" if source == "chan"
                        else "外部持仓（账户原有，非缠论买入）"),
        "quantity": int(quantity or 0),
        "available": available,
        "cost": round(float(cost or 0), 4) if cost else None,
        "price": round(price, 3) if price else None,
        "market_value": (round(float(price) * int(quantity or 0), 2)
                         if price and quantity else None),
        "pnl_pct": round(float(pnl), 6) if pnl is not None else None,
        "entry_price": round(entry_price, 4) if entry_price else None,
        "entry_date": entry_date,
        "initial_stop": (round(float((position or {}).get("initial_stop") or 0), 3)
                         or None),
        "peak": quote["peak"],
        "peak_basis": quote["peak_basis"],
        "tp_stage": int((position or {}).get("tp_stage") or j.get("tp_stage") or 0),
        "stop_line": (round(float((position or {}).get("stop_line")
                                  or j.get("stop_line") or 0), 3) or None),
        "r_mult": j.get("r_mult"),
        "judged": bool(j),
        "signal": j.get("signal"),
        "action": j.get("action"),
        "detail": j.get("detail"),
        "stop_type": j.get("stop_type"),
        "forming": bool(j.get("forming")),
        "stale": bool(j.get("stale")),
        "scope": (None if source == "chan" else {
            "authorized": authorized,
            "required": True,
            "updated_at": (scope or {}).get("updated_at"),
            "updated_by": (scope or {}).get("updated_by"),
            "reason": (scope or {}).get("reason"),
        }),
        "risk": "in" if authorized else "display_only",
    }
    if not authorized:
        row["judge_note"] = "未授权：只展示，不执行止盈止损（不生成任何命令单）"
    elif not j:
        row["judge_note"] = "未判定（判据不可用或数据不足）"
    else:
        row["judge_note"] = None
    return row


def view(db, day: Any = None, refresh: bool = False,
         snapshot: Optional[Dict[str, Any]] = None,
         now: Optional[datetime] = None) -> Dict[str, Any]:
    """第七节结构化数据（只读）。

    ``day``       查询日期（YYYYMMDD / YYYY-MM-DD），缺省今天；
    ``refresh``   显式刷新柜台持仓（页面「刷新」按钮）；缺省先吃缓存；
    ``snapshot``  测试注入的柜台快照（``{ok, rows, at, age_seconds, error}``）。
    """
    now = now or _now()
    asof = _as_date(day, now.date())
    engine, mode = _default_account()
    account = _account_view(engine, mode)
    current = is_current_day(asof, now)
    payload: Dict[str, Any] = {
        "date": asof.isoformat(),
        "today": now.date().isoformat(),
        "is_current": current,
        "mode": "live" if current else "archive",
        "source": "柜台持仓只读探测（chan_engine_probe）",
        "account": account,
        "snapshot": None,
        "positions": [],
        "summary": {"n_positions": 0, "n_chan": 0, "n_external": 0,
                    "n_authorized": 0, "n_unauthorized": 0, "market_value": None},
        "note": None,
        "warnings": [],
    }
    if not current:
        payload["note"] = ("历史日期：第七节保持归档快照（非当前账户），"
                           "当日持仓不写入历史报告")
        return payload

    snap = _account_snapshot(engine, mode, refresh, snapshot)
    payload["snapshot"] = {
        "ok": bool(snap.get("ok")),
        "at": snap.get("at") or snap.get("last_ok_at"),
        "age_seconds": snap.get("age_seconds"),
        "count": snap.get("count"),
        "error": snap.get("error"),
        "from_cache": snap.get("from_cache"),
    }
    snap_ok = bool(snap.get("ok"))
    acct_rows: Dict[str, Dict[str, Any]] = {}
    if snap_ok:
        for r in snap.get("rows") or []:
            code = norm_code(r.get("code") or "")
            if len(code) == 6:
                acct_rows[code] = r

    chan = {norm_code(p.get("code") or ""): p for p in _chan_positions(db, asof)}
    chan = {k: v for k, v in chan.items() if len(k) == 6}

    from .chan_position_scope import entries as scope_entries
    scope = {x["code"]: x for x in scope_entries(engine, mode)}

    codes = list(dict.fromkeys(list(chan) + list(acct_rows)))
    names = _names(codes)

    eval_positions: List[Dict[str, Any]] = [dict(p) for p in chan.values()]
    judged_map: Dict[str, Dict[str, Any]] = {}
    external_eval: List[str] = []
    for code, row in acct_rows.items():
        if code in chan:
            continue
        if (scope.get(code) or {}).get("enabled"):
            eval_positions.append(_external_eval_item(code, row, names.get(code)))
            external_eval.append(code)

    eval_error = None
    if eval_positions:
        try:
            from .chan_holdings_service import run_holdings_stateful
            result = run_holdings_stateful(eval_positions, asof=asof.isoformat())
            for r in result.get("rows") or []:
                judged_map[norm_code(r.get("code") or "")] = r
        except Exception as exc:  # noqa: BLE001 — 判据失败照实说，不给假信号
            eval_error = str(exc)
            payload["warnings"].append(f"止盈止损判据计算失败：{exc}")

    positions: List[Dict[str, Any]] = []
    for code in codes:
        chan_pos = chan.get(code)
        acct = acct_rows.get(code)
        if chan_pos is not None:
            # 数量/可用/成本以柜台为准（与真实账户一致）；柜台没返回该票时
            # 回落到命令单聚合并显式标注，绝不静默当成满仓。
            qty = int((acct or {}).get("volume") or 0) or int(chan_pos.get("quantity") or 0)
            avail = (int(acct["available"]) if acct and acct.get("available") is not None
                     else None)
            cost = float((acct or {}).get("cost") or 0) or float(
                chan_pos.get("entry_price") or 0)
            positions.append(_row_view(
                code, chan_pos.get("name") or names.get(code), "chan",
                qty, avail, cost, chan_pos, judged_map.get(code), None, asof))
        elif acct is not None:
            positions.append(_row_view(
                code, names.get(code), "external",
                int(acct.get("volume") or 0),
                (int(acct["available"]) if acct.get("available") is not None else None),
                float(acct.get("cost") or 0), None, judged_map.get(code),
                scope.get(code) or {"authorized": False}, asof))

    positions.sort(key=lambda x: (x["source"] != "chan", x["code"]))
    payload["positions"] = positions
    n_chan = sum(1 for x in positions if x["source"] == "chan")
    n_ext = sum(1 for x in positions if x["source"] == "external")
    n_auth = sum(1 for x in positions
                 if x["source"] == "external" and x["scope"]["authorized"])
    mv = [x["market_value"] for x in positions if x["market_value"] is not None]
    payload["summary"] = {
        "n_positions": len(positions), "n_chan": n_chan, "n_external": n_ext,
        "n_authorized": n_auth, "n_unauthorized": n_ext - n_auth,
        "market_value": round(sum(mv), 2) if mv else None,
    }

    label = account.get("label") or "未知账户"
    if not snap_ok:
        payload["note"] = ("账户 %s 持仓读取失败：%s（读失败≠空仓；"
                           "未用任何旧留档/平台实盘快照补齐）"
                           % (label, snap.get("error") or "未知原因"))
        if chan:
            payload["warnings"].append(
                "以下缠论持仓来自命令单聚合（柜台未回读）：%s"
                % "、".join(sorted(chan)))
    elif not positions:
        payload["note"] = "当前账户（%s）无持仓" % label
    else:
        payload["note"] = None
        missing = sorted(set(chan) - set(acct_rows))
        if missing:
            payload["warnings"].append(
                "缠论命令单聚合有 %d 只（%s）在柜台未返回：可能已卖出但回执未回填，"
                "请到对账页核对" % (len(missing), "、".join(missing)))
    if eval_error:
        payload["eval_error"] = eval_error
    return payload
