"""持仓对账（2026-12-01）：缠论「已成交命令单聚合」 ⇄ 柜台真实持仓。

两条线必须日常对齐：
  1. 缠论持仓 = ``_positions_from_filled``（只由 filled 命令单聚合，见
     ``chan_holdings_service``）；
  2. 柜台持仓 = ``chan_engine_probe.position_snapshot``（只读真实账户）。

差异口径（用户口径）：数量差 ``>= 100`` 股，或单边缺失（缠论有柜台无 /
柜台有缠论无）。命中即记一条 ``chan_reconcile`` 审计 + 页面标红 + 相关命令单
note，**只告警不自动改账**；同日同 code 同类型不重复刷。同一差异连续两日（含）
以上才允许人工「以柜台为准」修正，修正必须留痕（谁/何时/改前改后/原因）。

对账时点：交易日 09:20（盘前）与 15:10-15:30（盘后），由时间表线程
``maybe_run`` 驱动；也可从接口手动触发。
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import chan_audit
from .chan_codes import norm_code

logger = logging.getLogger("core.chan.chan_reconcile")

ACTION_RECONCILE = "chan_reconcile"
ACTION_RECONCILE_RESOLVED = "chan_reconcile_resolved"
ACTION_RECONCILE_FIX = "chan_reconcile_fix"
TARGET_RECONCILE = "chan_holding"

#: 触发差异的最小数量差（股）
DIFF_QTY_THRESHOLD = 100

#: 对账时点：(slot 名, 窗口起, 窗口止)；窗口内失败会在下一轮重试，窗口外等次日。
SLOTS: Tuple[Tuple[str, Tuple[int, int], Tuple[int, int]], ...] = (
    ("premarket", (9, 20), (9, 40)),
    ("postmarket", (15, 10), (15, 30)),
)

#: 同一差异允许人工修正所需的最少出现日数（连续两日）
FIX_MIN_DAYS = 2

_KIND_TEXT = {
    "qty_diff": "数量差",
    "chan_only": "缠论有/柜台无",
    "broker_only": "柜台有/缠论无",
}

_lock = threading.Lock()
_running = False


def _now() -> datetime:
    """上海时间（与调度器/执行链同一时区口径）。"""
    from core.engine.live.timing import now_shanghai
    return now_shanghai()


# --------------------------------------------------------------------------
# 状态落盘（最近一次对账 / 未处理差异）
# --------------------------------------------------------------------------

def _state_path() -> Path:
    try:
        from core.config import app_root
        return Path(app_root()) / "data" / "chan" / "reconcile_state.json"
    except Exception:  # noqa: BLE001
        return Path("data") / "chan" / "reconcile_state.json"


def _load_state() -> Dict[str, Any]:
    try:
        payload = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    payload.setdefault("last_run_at", None)
    payload.setdefault("last_ok_at", None)
    payload.setdefault("last_result", None)
    payload.setdefault("open", [])
    payload.setdefault("slots", {})
    return payload


def _save_state(payload: Dict[str, Any]) -> None:
    try:
        path = _state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:  # 落盘失败不影响本次告警（审计已在库）
        logger.warning("缠论对账状态落盘失败：%s", exc)


# --------------------------------------------------------------------------
# 比对
# --------------------------------------------------------------------------

def _diff_kind(chan_qty: int, broker_qty: int) -> Optional[str]:
    if chan_qty <= 0 and broker_qty <= 0:
        return None
    if chan_qty > 0 and broker_qty <= 0:
        return "chan_only"
    if broker_qty > 0 and chan_qty <= 0:
        return "broker_only"
    if abs(chan_qty - broker_qty) >= DIFF_QTY_THRESHOLD:
        return "qty_diff"
    return None


def _chan_positions(db, day: date) -> Dict[str, Dict[str, Any]]:
    from .chan_holdings_service import _positions_from_filled
    return {norm_code(p.get("code") or ""): p
            for p in _positions_from_filled(db, day)}


def _broker_positions(snap: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for row in snap.get("rows") or []:
        code = norm_code(row.get("code") or "")
        if len(code) != 6:
            continue
        out[code] = {"qty": int(row.get("volume") or 0),
                     "available": int(row.get("available") or 0),
                     "cost": float(row.get("cost") or 0)}
    return out


def _audited_today(db, day: str, code: str, kind: str) -> bool:
    """同日同 code 同类型是否已记过审计（DB 为准，重启/换进程也不会重复刷）。"""
    try:
        rows = chan_audit.list_recent(db, limit=300, action=ACTION_RECONCILE)
    except Exception:  # noqa: BLE001
        return False
    for r in rows:
        detail = r.get("detail") or {}
        if (str(detail.get("date")) == day and str(detail.get("code")) == code
                and str(detail.get("kind")) == kind):
            return True
    return False


def _note_on_sheet(db, code: str, day: str, msg: str) -> None:
    """在相关命令单上留一条可读 note（同日同 code 只写一次）。"""
    from core.models import ChanOrderSheet
    marker = f"【对账 {day}】"
    rows = (db.query(ChanOrderSheet)
            .filter(ChanOrderSheet.code == norm_code(code))
            .order_by(ChanOrderSheet.id.desc()).limit(5).all())
    for r in rows:
        if marker in str(r.note or ""):
            return
        if str(r.status or "") in ("filled", "submitted", "approved", "draft"):
            r.note = f"{marker}{msg}｜{r.note}" if r.note else f"{marker}{msg}"
            return


def run(db, engine: Optional[str] = None, mode: Optional[str] = None,
        asof: Optional[str] = None, source: str = "manual") -> Dict[str, Any]:
    """执行一次对账：读柜台 → 聚合缠论 → 逐 code 比对 → 审计/告警。

    柜台读取失败（``ok=False``）视为**未知**：不产生差异、不覆盖未处理清单，
    只更新「最近一次对账失败 + 原因」——绝不把「读不到」当成「空仓一致」。
    """
    from . import chan_engine_probe as probe

    now = _now()
    day = str(asof or now.date().isoformat())[:10]
    eng = str(engine or probe.default_engine())
    md = str(mode or probe.default_mode())

    snap = probe.position_snapshot(eng, md)
    st = _load_state()
    st["last_run_at"] = now.isoformat(timespec="seconds")
    st["last_source"] = source

    if not snap.get("ok"):
        st["last_result"] = {
            "ok": False, "at": st["last_run_at"], "engine": eng, "mode": md,
            "n_chan": None, "n_broker": None, "n_diff": len(st["open"]),
            "error": str(snap.get("error") or "柜台持仓读取失败"),
        }
        _save_state(st)
        logger.warning("缠论对账跳过：柜台持仓读取失败（%s/%s）：%s",
                       eng, md, snap.get("error"))
        return {"ok": False, "at": st["last_run_at"],
                "error": st["last_result"]["error"],
                "open": _open_view(st["open"]), "n_diff": len(st["open"])}

    day_date = date.fromisoformat(day)
    chan = _chan_positions(db, day_date)
    broker = _broker_positions(snap)

    hits: List[Dict[str, Any]] = []
    for code in sorted(set(chan) | set(broker)):
        c_pos = chan.get(code) or {}
        b_pos = broker.get(code) or {}
        chan_qty = int(c_pos.get("quantity") or 0)
        broker_qty = int(b_pos.get("qty") or 0)
        kind = _diff_kind(chan_qty, broker_qty)
        if not kind:
            continue
        hits.append({
            "code": code,
            "name": c_pos.get("name") or code,
            "kind": kind, "kind_text": _KIND_TEXT[kind],
            "chan_qty": chan_qty, "broker_qty": broker_qty,
            "broker_available": int(b_pos.get("available") or 0),
            "broker_cost": float(b_pos.get("cost") or 0),
            "diff": chan_qty - broker_qty,
        })

    # ---- 合并未处理清单：连续出现累计日期；本次未复现的转为已消除 ----
    prev = {str(x.get("code")): x for x in st["open"]}
    hit_codes = {h["code"] for h in hits}
    resolved = [c for c in prev if c not in hit_codes]
    merged: List[Dict[str, Any]] = []
    for h in hits:
        old = prev.get(h["code"]) or {}
        dates = list(old.get("dates") or [])
        if day not in dates:
            dates.append(day)
        merged.append({
            **h,
            "first_seen": old.get("first_seen") or day,
            "last_seen": day,
            "dates": dates,
            "days": len(dates),
            "allow_fix": len(dates) >= FIX_MIN_DAYS,
        })
    st["open"] = merged

    # ---- 告警：审计 + 命令单 note（同日同 code 同类型只写一次）----
    audited = 0
    for h in hits:
        if not _audited_today(db, day, h["code"], h["kind"]):
            detail = {"date": day, "code": h["code"], "name": h["name"],
                      "kind": h["kind"], "kind_text": h["kind_text"],
                      "chan_qty": h["chan_qty"], "broker_qty": h["broker_qty"],
                      "broker_available": h["broker_available"],
                      "diff": h["diff"], "engine": eng, "mode": md,
                      "rule": (f"|差| >= {DIFF_QTY_THRESHOLD} 股或单边缺失"),
                      "auto_fix": False}
            chan_audit.record(
                db, ACTION_RECONCILE, TARGET_RECONCILE, 0,
                label=f"{h['code']} {h['name']}",
                operator="reconcile", reason="持仓对账差异（只告警不自动改账）",
                detail=detail)
            audited += 1
        _note_on_sheet(
            db, h["code"], day,
            f"{h['kind_text']}：缠论台账 {h['chan_qty']} 股 / 柜台 {h['broker_qty']} 股"
            f"（差 {h['diff']:+d}），只告警不改账，请人工核对")
    for code in resolved:
        old = prev[code]
        chan_audit.record(
            db, ACTION_RECONCILE_RESOLVED, TARGET_RECONCILE, 0,
            label=f"{code} {old.get('name') or ''}".strip(),
            operator="reconcile", reason="对账差异已消除",
            detail={"date": day, "code": code, "kind": old.get("kind"),
                    "chan_qty": old.get("chan_qty"),
                    "broker_qty": old.get("broker_qty")})
    try:
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.exception("缠论对账审计写入失败")

    st["last_ok_at"] = st["last_run_at"]
    st["last_result"] = {
        "ok": True, "at": st["last_run_at"], "engine": eng, "mode": md,
        "n_chan": len(chan), "n_broker": len(broker),
        "n_diff": len(hits), "n_new_alert": audited,
        "n_resolved": len(resolved), "error": None,
    }
    _save_state(st)
    logger.info("缠论对账完成：缠论 %d / 柜台 %d / 差异 %d（新增告警 %d，消除 %d）",
                len(chan), len(broker), len(hits), audited, len(resolved))
    return {"ok": True, "at": st["last_run_at"], "engine": eng, "mode": md,
            "n_chan": len(chan), "n_broker": len(broker),
            "n_diff": len(hits), "n_new_alert": audited,
            "n_resolved": len(resolved), "open": _open_view(merged)}


# --------------------------------------------------------------------------
# 查询视图 / 人工修正
# --------------------------------------------------------------------------

def _open_view(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for x in items or []:
        item = dict(x)
        item["kind_text"] = item.get("kind_text") or _KIND_TEXT.get(
            str(item.get("kind")), str(item.get("kind")))
        item["days"] = len(item.get("dates") or [])
        item["allow_fix"] = item["days"] >= FIX_MIN_DAYS
        out.append(item)
    return out


def status() -> Dict[str, Any]:
    """对账状态（页面/接口只读视图）：最近一次时间、结果、差异条数、未处理清单。"""
    st = _load_state()
    open_items = _open_view(st.get("open") or [])
    return {
        "last_run_at": st.get("last_run_at"),
        "last_ok_at": st.get("last_ok_at"),
        "last_result": st.get("last_result"),
        "n_open": len(open_items),
        "open": open_items,
        "rule": (f"数量差 >= {DIFF_QTY_THRESHOLD} 股或单边缺失即算差异；"
                 "只告警不自动改账；同一差异连续两日以上才允许人工以柜台为准修正"),
        "slots": dict(st.get("slots") or {}),
        "fix_min_days": FIX_MIN_DAYS,
        "threshold": DIFF_QTY_THRESHOLD,
    }


def _latest_price(db, code: str) -> float:
    from core.models import ChanOrderSheet
    row = (db.query(ChanOrderSheet)
           .filter(ChanOrderSheet.code == norm_code(code))
           .filter(ChanOrderSheet.filled_price.isnot(None))
           .order_by(ChanOrderSheet.id.desc()).first())
    try:
        return float(row.filled_price or 0) if row is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def apply_broker_truth(db, code: str, operator: str, reason: str,
                       price: Optional[float] = None,
                       engine: Optional[str] = None,
                       mode: Optional[str] = None) -> Dict[str, Any]:
    """人工「以柜台为准」修正缠论台账（必须连续两日差异 + 留痕）。

    做法：写一张 ``status=filled`` 的调整命令单（source=对账人工修正），让
    ``_positions_from_filled`` 的聚合结果与柜台对齐；**绝不下真实委托**。
    """
    code6 = norm_code(code or "")
    if len(code6) != 6:
        return {"ok": False, "error": "股票代码必须是 6 位"}
    if not str(operator or "").strip():
        return {"ok": False, "error": "人工修正必须填写操作人"}
    if not str(reason or "").strip():
        return {"ok": False, "error": "人工修正必须填写原因"}

    from . import chan_engine_probe as probe
    from core.models import ChanOrderSheet

    st = _load_state()
    item = next((x for x in st.get("open") or []
                 if str(x.get("code")) == code6), None)
    if item is None:
        return {"ok": False, "error": f"{code6} 当前无未处理对账差异"}
    days = len(item.get("dates") or [])
    if days < FIX_MIN_DAYS:
        return {"ok": False,
                "error": (f"{code6} 的差异只出现 {days} 日，需连续 {FIX_MIN_DAYS} 日"
                          "以上才允许以柜台为准修正（避免把临时性差异改账）")}

    # 修正前先复读柜台，保证修的是「此刻的真实数量」，不用陈旧快照改账
    snap = probe.position_snapshot(str(engine or probe.default_engine()),
                                  str(mode or probe.default_mode()))
    if not snap.get("ok"):
        return {"ok": False,
                "error": "柜台持仓读取失败，无法以柜台为准修正：" +
                         str(snap.get("error") or "未知原因")}
    broker = _broker_positions(snap).get(code6) or {"qty": 0, "available": 0, "cost": 0.0}
    chan = _chan_positions(db, date.today()).get(code6) or {}
    chan_qty = int(chan.get("quantity") or 0)
    broker_qty = int(broker.get("qty") or 0)
    delta = broker_qty - chan_qty
    if delta == 0:
        # 复读后已一致：不放修正单，只清掉未处理项并留痕
        st["open"] = [x for x in st["open"] if str(x.get("code")) != code6]
        _save_state(st)
        chan_audit.record(
            db, ACTION_RECONCILE_RESOLVED, TARGET_RECONCILE, 0,
            label=f"{code6} {item.get('name') or ''}".strip(),
            operator=str(operator), reason=f"复读柜台后已一致（{reason}）",
            detail={"code": code6, "chan_qty": chan_qty, "broker_qty": broker_qty})
        db.commit()
        return {"ok": True, "applied": False, "code": code6,
                "message": "复读柜台后两边已一致，无需修正"}

    px = float(price or 0) or float(broker.get("cost") or 0) or _latest_price(db, code6)
    if px <= 0:
        return {"ok": False, "error": "无法确定修正价（柜台无成本价、历史无可成交价），请显式传入 price"}

    qty = abs(int(delta))
    sheet = ChanOrderSheet(
        trade_date=date.today(), code=code6, name=item.get("name"),
        source="对账人工修正", signal_name="RECONCILE_ADJ",
        signal_type="OPEN" if delta > 0 else "CLOSE",
        status="filled", filled_qty=qty, filled_price=round(px, 3),
        operator=str(operator),
        note=(f"以柜台为准修正：缠论 {chan_qty} → 柜台 {broker_qty}（{delta:+d}）"
              f"｜原因：{reason}"),
        snapshot=json.dumps({"reconcile": True,
                             "chan_before": chan_qty, "broker_after": broker_qty,
                             "kind": item.get("kind"), "days": days,
                             "broker_available": int(broker.get("available") or 0)},
                            ensure_ascii=False),
    )
    db.add(sheet)
    db.flush()
    chan_audit.record(
        db, ACTION_RECONCILE_FIX, TARGET_RECONCILE, int(sheet.id),
        label=f"{code6} {item.get('name') or ''}".strip(),
        operator=str(operator),
        reason=f"以柜台为准修正：{reason}",
        detail={"code": code6, "kind": item.get("kind"), "days": days,
                "chan_before": chan_qty, "broker_qty": broker_qty,
                "delta": delta, "chan_after": broker_qty,
                "broker_available": int(broker.get("available") or 0),
                "price": round(px, 3), "sheet_id": int(sheet.id),
                "at": _now().isoformat(timespec="seconds")})
    db.commit()

    st["open"] = [x for x in st["open"] if str(x.get("code")) != code6]
    _save_state(st)
    return {"ok": True, "applied": True, "code": code6,
            "sheet_id": int(sheet.id), "chan_before": chan_qty,
            "broker_after": broker_qty, "delta": delta}


# --------------------------------------------------------------------------
# 时点调度（时间表线程调用）
# --------------------------------------------------------------------------

def _slot_done(st: Dict[str, Any], day: str, slot: str) -> bool:
    return bool((st.get("slots") or {}).get(f"{day}|{slot}"))


def _mark_slot(day: str, slot: str) -> None:
    st = _load_state()
    slots = dict(st.get("slots") or {})
    slots[f"{day}|{slot}"] = _now().isoformat(timespec="seconds")
    # 只留最近 30 条，避免状态文件无限增长
    if len(slots) > 30:
        for key in sorted(slots)[:-30]:
            slots.pop(key, None)
    st["slots"] = slots
    _save_state(st)


def _run_async(engine: Optional[str], mode: Optional[str],
               source: str, slot: Optional[str]) -> None:
    global _running
    try:
        from core.db import SessionLocal
        db = SessionLocal()
        try:
            out = run(db, engine=engine, mode=mode, source=source)
        finally:
            db.close()
        if slot and out.get("ok"):
            _mark_slot(date.today().isoformat(), slot)
    except Exception:  # noqa: BLE001
        logger.exception("缠论对账线程异常（source=%s）", source)
    finally:
        with _lock:
            _running = False


def _spawn(slot: str) -> None:
    """起一个短生命周期线程跑对账（不阻塞时间表 20s 轮询）。"""
    threading.Thread(target=_run_async,
                     args=(None, None, f"timetable:{slot}", slot),
                     name=f"chan-reconcile-{slot}", daemon=True).start()


def maybe_run(now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """时间表线程调用：命中 09:20 / 15:10-15:30 窗口且当日未成功 → 后台跑一次。

    返回未命中窗口的 None；命中且已派发返回 ``{"slot": ..., "dispatched": True}``。
    """
    global _running
    from .chan_scheduler import _is_trading_day

    now = now or _now()
    if not _is_trading_day(now.date()):
        return None
    day = now.date().isoformat()
    hm = (now.hour, now.minute)
    st = _load_state()
    for slot, lo, hi in SLOTS:
        if not (lo <= hm <= hi) or _slot_done(st, day, slot):
            continue
        with _lock:
            if _running:
                return {"slot": slot, "dispatched": False,
                        "reason": "上一轮对账仍在执行"}
            _running = True
        _spawn(slot)
        return {"slot": slot, "dispatched": True}
    return None
