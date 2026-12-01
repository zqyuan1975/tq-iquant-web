"""缠论实盘「运行监控」聚合（2026-12-01）：一个只读接口，前端 15s 轮询。

适配缠论自己的节奏，不照抄投资平台列表：
  * 30 分钟边界驱动（调度脉搏 / 下次边界 / 待重试）
  * 数据靠 TQ 30m（最后一根标签、是否收线、滞后、日线 settled、覆盖只数、stale）
  * 持仓来自命令单聚合（逐只档位 / 移动止损线 / 距止损与下一档 / T+1 可卖）
  * 纪律闸与窗口闸（拦截原因计数 + 最近原文）

降级纪律：**读不到一律 null**，绝不用 0 冒充（0 会让人误以为「真的没有」）。
只读：不触发 TQ 探测、不下单、不写库（除只读查询）。
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime
from typing import Any, Dict, List, Optional, Tuple
from .chan_codes import norm_code

logger = logging.getLogger("core.chan.chan_monitor")

#: 数据滞后超过该分钟数记为异常（30 分钟根 + 1 根容差）
STALE_MINUTES = 35
#: 监控页认为「持仓快照足够新」的时长（超过则 T+1 可卖返回 null）
POSITION_SNAPSHOT_MAX_AGE = 1800


def _now() -> datetime:
    from core.engine.live.timing import now_shanghai
    return now_shanghai()


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat(timespec="seconds") if dt else None


def _last_min30_bar(code: str) -> Optional[Dict[str, Any]]:
    """读缓存里该标的最后一根 30 分钟根（不触发 TQ）。"""
    try:
        from .chan_data_service import _load_rows
        rows = _load_rows(norm_code(code), "A", period="min30")
    except Exception:  # noqa: BLE001
        return None
    if not rows:
        return None
    last = rows[-1]
    try:
        d = str(last.get("date"))[:10]
        sec = str(last.get("second") or "").zfill(6)
        bar_end = datetime.strptime(f"{d} {sec[:2]}:{sec[2:4]}:00", "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None
    return {"code": norm_code(code), "date": d, "second": sec,
            "label": f"{d} {sec[:2]}:{sec[2:4]}", "close": last.get("close"),
            "bar_end": bar_end}


def _watched_codes(hints: List[str]) -> List[str]:
    """关注集：候选 + 持仓（去重，最多 60 只，够看新鲜度又不拖慢轮询）。"""
    out: List[str] = []
    for c in hints:
        c6 = norm_code(c or "")
        if len(c6) == 6 and c6 not in out:
            out.append(c6)
    return out[:60]


def _data_block(hints: List[str]) -> Dict[str, Any]:
    from . import chan_data_service as data
    try:
        h = data.health()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"缓存健康检查失败：{exc}", "last_bar": None,
                "stale_codes": None, "n_files": None, "day_settled": None,
                "lag_minutes": None, "severity": "warn"}
    now = _now()
    codes = _watched_codes(hints)
    bars = [b for b in (_last_min30_bar(c) for c in codes) if b]
    stale_codes: List[str] = []
    lag_minutes = None
    last_bar = None
    if bars:
        freshest = max(bars, key=lambda b: b["bar_end"])
        last_bar = {"code": freshest["code"], "label": freshest["label"],
                    "closed": freshest["bar_end"] <= now}
        lag_minutes = round(max((now - freshest["bar_end"]).total_seconds() / 60, 0), 1)
        for b in bars:
            if b["date"] != now.date().isoformat():
                stale_codes.append(b["code"])
            elif (now - b["bar_end"]).total_seconds() / 60 > STALE_MINUTES:
                stale_codes.append(b["code"])
    elif codes:
        stale_codes = list(codes)
    day_settled = None
    if h.get("target_date") and h.get("expected_date"):
        day_settled = str(h["target_date"]) >= str(h["expected_date"])
    severity = "ok"
    if not h.get("ok") or (lag_minutes is not None and lag_minutes > STALE_MINUTES):
        severity = "error"
    elif stale_codes or day_settled is False:
        severity = "warn"
    return {
        "ok": bool(h.get("ok")), "reason_code": h.get("reason_code"),
        "message": h.get("message"),
        "target_date": h.get("target_date"), "expected_date": h.get("expected_date"),
        "day_settled": day_settled, "stale_days": h.get("stale_days"),
        "n_files": h.get("n_files"), "guard_ok": h.get("guard_ok"),
        "last_bar": last_bar, "lag_minutes": lag_minutes,
        "stale_codes": stale_codes or None,
        "n_watched": len(codes), "severity": severity,
    }


def _pulse_block(sched: Dict[str, Any]) -> Dict[str, Any]:
    today = sched.get("today") or {}
    errors = today.get("errors") or []
    pending = sched.get("pending_buy_retry")
    abandoned = any("当日放弃" in str(e.get("error")) for e in errors)
    if pending:
        state = "retrying"
    elif abandoned:
        state = "abandoned"
    else:
        state = "idle"
    severity = "warn" if pending else ("error" if abandoned else "ok")
    return {
        "next_bar_close": sched.get("next_bar_close"),
        "rounds_done": list(today.get("boundaries_done") or []),
        "n_rounds": len(today.get("boundaries_done") or []),
        "last_run": today.get("last_run"),
        "last_error": (errors[-1] if errors else None),
        "n_errors": len(errors),
        "pending_buy_retry": pending,
        # 14:50 窗口收口：未提交作废数 / 在途停追价数 / 收盘冻结数（原样透传）
        "buy_window": sched.get("buy_window"),
        "state": state,
        "scheduler_running": sched.get("running"),
        "auto_trade_enabled": sched.get("auto_trade_enabled"),
        "severity": severity,
    }


def _sheets_today(db, day: date) -> List[Any]:
    from core.models import ChanOrderSheet
    return (db.query(ChanOrderSheet)
            .filter(ChanOrderSheet.trade_date == day)
            .order_by(ChanOrderSheet.id).all())


def _funnel_block(sched: Dict[str, Any], rows: List[Any],
                  candidates: List[Dict[str, Any]]) -> Dict[str, Any]:
    today = sched.get("today") or {}
    triggers = today.get("triggers") or []
    created = today.get("sheets_created") or []
    st = [str(r.status or "") for r in rows]
    executed = sum(1 for s in st if s in ("submitted", "filled"))
    filled = sum(1 for s in st if s == "filled")
    rejects: Dict[str, int] = {}
    for r in rows:
        if str(r.status or "") in ("canceled", "rejected"):
            reason = str(r.note or "").split("｜")[0][:60] or "未记录原因"
            rejects[reason] = rejects.get(reason, 0) + 1
    for e in (today.get("auto_errors") or []) + (today.get("errors") or []):
        key = str(e.get("error") or "")[:60]
        if key:
            rejects[f"闸门：{key}"] = rejects.get(f"闸门：{key}", 0) + 1
    top = sorted(rejects.items(), key=lambda kv: kv[1], reverse=True)[:5]
    return {
        "pool": len(candidates) or None,
        "three_step_pass": len(candidates) or None,
        "confirm_hit": len(triggers) or None,
        "sheets_created": len(created) or None,
        "executed": executed if rows else None,
        "filled": filled if rows else None,
        "rejects_top": [{"reason": k, "count": v} for k, v in top] or None,
        "severity": "warn" if top else "ok",
    }


def _sheets_block(db, day: date, rows: List[Any]) -> Dict[str, Any]:
    from core.models import ChanOrderSheet
    all_open = (db.query(ChanOrderSheet)
                .filter(ChanOrderSheet.status.in_(("draft", "approved",
                                                  "pending_send", "submitted")))
                .all())
    counts: Dict[str, int] = {}
    for r in all_open:
        counts[str(r.status)] = counts.get(str(r.status), 0) + 1
    submitted = [r for r in all_open if str(r.status) == "submitted"]
    now = _now()
    oldest_age = None
    if submitted:
        ages = []
        for r in submitted:
            ts = r.submitted_at
            if ts is None:
                continue
            ages.append(max((datetime.utcnow() - ts).total_seconds(), 0.0))
        oldest_age = round(max(ages), 1) if ages else None
    requote_total = sum(int(r.requote_attempts or 0) for r in all_open)
    timeout_cancels = sum(
        1 for r in db.query(ChanOrderSheet)
        .filter(ChanOrderSheet.status == "canceled").all()
        if "超时" in str(r.note or ""))
    slips = []
    for r in rows:
        if str(r.status) != "filled":
            continue
        try:
            snap = json.loads(r.snapshot) if r.snapshot else {}
            ref = float(snap.get("execution_price") or 0)
            got = float(r.filled_price or 0)
        except (TypeError, ValueError):
            continue
        if ref > 0 and got > 0:
            slips.append((got - ref) / ref * 100)
    slippage = round(sum(slips) / len(slips), 3) if slips else None
    severity = "warn" if (oldest_age or 0) > 300 else "ok"
    return {
        "counts": counts or None,
        "n_inflight": len(submitted) or None,
        "oldest_inflight_seconds": oldest_age,
        "requote_attempts": requote_total or None,
        "timeout_cancels": timeout_cancels or None,
        "avg_slippage_pct": slippage,
        "severity": severity,
    }


def _stop_lines() -> Dict[str, Dict[str, float]]:
    try:
        from .chan_holdings_service import _load_stop_lines
        return _load_stop_lines()
    except Exception:  # noqa: BLE001
        return {}


def _holdings_block(db, day: date) -> Dict[str, Any]:
    from . import chan_engine_probe as probe
    from .chan_holdings_service import _positions_from_filled
    from .chan_scheduler import BAR_CLOSES
    positions = _positions_from_filled(db, day)
    if not positions:
        return {"rows": None, "n": None, "next_judge_bar": None, "severity": "ok"}
    snap = probe.cached_positions(probe.default_engine(), probe.default_mode())
    avail: Dict[str, Tuple[int, Optional[float]]] = {}
    if snap.get("ok") and (snap.get("age_seconds") or 0) <= POSITION_SNAPSHOT_MAX_AGE:
        for r in snap.get("rows") or []:
            avail[str(r.get("code"))] = (int(r.get("available") or 0),
                                         float(r.get("cost") or 0))
    lines = _stop_lines()
    rows = []
    for p in positions:
        code = norm_code(p.get("code") or "")
        bar = _last_min30_bar(code)
        price = float((bar or {}).get("close") or 0) or None
        stage = int(p.get("tp_stage") or 0)
        entry = float(p.get("entry_price") or 0)
        stop = max(float((lines.get(code) or {}).get("stop_line") or 0),
                   float(p.get("initial_stop") or 0))
        initial_stop = float(p.get("initial_stop") or 0)
        r_unit = entry - initial_stop
        target = None
        if entry > 0 and 0 < initial_stop < entry:
            if stage <= 0:
                target = round(entry + 1.5 * r_unit, 2)
            elif stage == 1:
                target = round(entry + 2.5 * r_unit, 2)
        rows.append({
            "code": code, "name": p.get("name"),
            "quantity": int(p.get("quantity") or 0),
            "available": (avail.get(code) or (None, None))[0],
            "tp_stage": stage, "entry_price": entry or None,
            "price": price,
            "initial_stop": initial_stop or None,
            "stop_line": round(stop, 3) if stop else None,
            "distance_to_stop_pct": (round((price - stop) / price * 100, 2)
                                     if price and stop else None),
            "next_tp_price": target,
            "distance_to_tp_pct": (round((target - price) / price * 100, 2)
                                   if price and target else None),
            "stop_broken": bool(price and stop and price <= stop),
        })
    broken = [r["code"] for r in rows if r["stop_broken"]]
    now = _now()
    next_bar = next((f"{h:02d}:{m:02d}" for h, m in BAR_CLOSES
                     if (now.hour, now.minute) < (h, m)), None)
    return {"rows": rows, "n": len(rows), "next_judge_bar": next_bar,
            "stops_broken": broken or None,
            "position_snapshot_at": snap.get("at"),
            "severity": "error" if broken else "ok"}


_GATE_HINTS = (
    ("preflight", "preflight 未通过"),
    ("互斥", "交易互斥"),
    ("未锁定", "账户未锁定"),
    ("纪律", "纪律闸"),
    ("窗口", "窗口外"),
    ("阻断", "利空阻断"),
    ("刷新", "数据刷新失败"),
)


def _gates_block(db, sched: Dict[str, Any], rows: List[Any]) -> Dict[str, Any]:
    from . import chan_audit
    today = sched.get("today") or {}
    msgs: List[str] = []
    for e in (today.get("errors") or []) + (today.get("auto_errors") or []):
        txt = str(e.get("error") or "")
        if txt:
            msgs.append(txt)
    try:
        for a in chan_audit.list_recent(db, limit=100):
            if str(a.get("action") or "").startswith(("chan_sheet_execute",
                                                      "chan_sheet_approve")):
                msgs.append(f"{a.get('reason') or ''} {a.get('label') or ''}".strip())
    except Exception:  # noqa: BLE001
        pass
    for r in rows:
        if str(r.status or "") in ("rejected", "canceled"):
            msgs.append(str(r.note or ""))
    counts: Dict[str, int] = {}
    for txt in msgs:
        for key, label in _GATE_HINTS:
            if key in txt:
                counts[label] = counts.get(label, 0) + 1
                break
    recent = [m for m in msgs if m][-5:]
    return {
        "counts": counts or None,
        "recent": recent or None,
        "n_total": len(msgs) or None,
        "severity": "warn" if counts else "ok",
    }


def _realized_pnl(db, day: date) -> Tuple[Optional[float], Optional[int], str]:
    """按移动加权成本估算当日已实现盈亏（卖出成交 vs 当时成本）。"""
    from core.models import ChanOrderSheet
    rows = (db.query(ChanOrderSheet)
            .filter(ChanOrderSheet.status == "filled")
            .order_by(ChanOrderSheet.trade_date, ChanOrderSheet.id).all())
    if not rows:
        return None, None, "无成交"
    avg: Dict[str, Tuple[float, int]] = {}
    pnl = 0.0
    n_sell = 0
    for r in rows:
        code = str(r.code or "")
        qty = int(r.filled_qty or 0)
        price = float(r.filled_price or 0)
        if qty <= 0 or price <= 0:
            continue
        st = str(r.signal_type or "")
        cost, held = avg.get(code, (0.0, 0))
        if st in ("OPEN", "ADD"):
            total = cost * held + price * qty
            avg[code] = (total / (held + qty), held + qty)
        elif held > 0:
            sell_qty = min(qty, held)
            if r.trade_date == day:
                pnl += (price - cost) * sell_qty
                n_sell += 1
            avg[code] = (cost, held - sell_qty)
    if n_sell == 0:
        return None, None, "当日无卖出成交"
    return round(pnl, 2), n_sell, "移动加权成本估算（未计费用）"


def _summary_block(db, sched, rows, funnel, blacklist_n) -> Dict[str, Any]:
    day = _now().date()
    pnl, n_sell, method = _realized_pnl(db, day)
    filled = [r for r in rows if str(r.status or "") == "filled"]
    today = sched.get("today") or {}
    return {
        "signals": len(today.get("triggers") or []) or None,
        "sheets": len(today.get("sheets_created") or []) or None,
        "filled": len(filled) or None,
        "realized_pnl": pnl,
        "realized_pnl_method": method,
        "fees": None,
        "fees_note": "未接入券商费用明细；盈亏为毛额估算",
        "blocked_active": blacklist_n if blacklist_n is not None else None,
        "alerts": len(today.get("errors") or []) or None,
    }


def snapshot(db) -> Dict[str, Any]:
    """运行监控聚合（只读；失败的分块给 ok=False + 原因，不抛出）。"""
    from . import chan_scheduler as sched_mod
    from .chan_reconcile_service import status as reconcile_status
    try:
        from .chan_blacklist_service import status as blacklist_status
        bl = blacklist_status()
        blacklist_n = int(bl.get("n_active") or 0)
    except Exception:  # noqa: BLE001
        blacklist_n = None

    now = _now()
    day = now.date()
    out: Dict[str, Any] = {"at": _iso(now), "trading_day": None,
                           "pulse": None, "data": None, "funnel": None,
                           "sheets": None, "holdings": None, "gates": None,
                           "summary": None, "reconcile": None,
                           "severity": {"level": "ok", "reasons": []}}
    try:
        from .chan_scheduler import _is_trading_day
        out["trading_day"] = bool(_is_trading_day(day))
    except Exception:  # noqa: BLE001
        pass

    try:
        sched = sched_mod.status()
    except Exception as exc:  # noqa: BLE001
        sched = {"today": {}, "errors": [{"error": f"调度状态读取失败：{exc}"}]}
    try:
        rows = _sheets_today(db, day)
    except Exception as exc:  # noqa: BLE001
        logger.warning("监控：命令单查询失败 %s", exc)
        rows = []
    candidates = (sched.get("today") or {}).get("candidates") or []

    out["pulse"] = _pulse_block(sched)
    out["data"] = _data_block([str(c.get("code") or "") for c in candidates]
                              + [str(p.get("code") or "") for p in
                                 _positions_codes(db, day)])
    out["funnel"] = _funnel_block(sched, rows, candidates)
    out["sheets"] = _sheets_block(db, day, rows)
    out["holdings"] = _holdings_block(db, day)
    out["gates"] = _gates_block(db, sched, rows)
    out["summary"] = _summary_block(db, sched, rows, out["funnel"], blacklist_n)
    try:
        r = reconcile_status()
        out["reconcile"] = {"last_run_at": r.get("last_run_at"),
                            "n_open": r.get("n_open"),
                            "last_ok": bool((r.get("last_result") or {}).get("ok"))
                            if r.get("last_result") else None}
    except Exception:  # noqa: BLE001
        out["reconcile"] = None

    reasons = []
    level = "ok"
    for name in ("pulse", "data", "funnel", "sheets", "holdings", "gates"):
        sev = (out.get(name) or {}).get("severity")
        if sev == "error":
            level = "error"
            reasons.append(f"{name}:error")
        elif sev == "warn" and level == "ok":
            level = "warn"
            reasons.append(f"{name}:warn")
    if out["reconcile"] and (out["reconcile"].get("n_open") or 0) > 0:
        if level == "ok":
            level = "warn"
        reasons.append(f"reconcile:{out['reconcile']['n_open']}")
    out["severity"] = {"level": level, "reasons": reasons}
    return out


def _positions_codes(db, day: date) -> List[Dict[str, Any]]:
    try:
        from .chan_holdings_service import _positions_from_filled
        return _positions_from_filled(db, day)
    except Exception:  # noqa: BLE001
        return []
