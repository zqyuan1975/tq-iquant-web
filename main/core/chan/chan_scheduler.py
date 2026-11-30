"""缠论投研自动调度器（2026-11-27）——30 分钟根收盘自动推进投研→命令单链。

职责（方案 ①+②：消除手工劳动；③④人工确认/执行保留为最后一道闸）：
  1. 每个交易日 30 分钟 bar 收盘时刻（10:00/10:30/11:00/11:30/13:30/14:00/
     14:30/15:00）自动触发一轮：
     a. 数据增量刷新（日线 + 30 分钟K，平台 TDX 唯一通道）
     b. 持仓期分批止盈自动化（监控 partial/partial_2/清仓止盈/止损 → 自动
        生成对应份额的 SELL 命令单，走同一确认/执行链）
     c. 盘中入场确认（30分MACD金叉+底分型，候选池 = 当日「三步法闸通过且
        缠论买点成立」的标的——投研结论的机器可执行形态）
  2. 14:30 bar 收盘：对当日触发过的候选自动生成 OPEN 命令单（纪律闸服务端
     算量、三步法闸复核；14:30:xx 在买入时段窗口内，生成端时段闸天然通过），
     默认停留在 draft 等人工确认 + 人工执行（require_manual_approval 铁律保留）；
     config chan.auto_trade_enabled=true 时改为自动「批准→执行」（默认关）。

安全边界：
  - 只在交易日运行（周末 + 内置休市表）；数据刷新被 TQ 通道闸拒绝时跳过
    本轮判定（陈旧数据不触发，宁可漏不误）
  - 同 code 当日已有任何 OPEN 命令单（draft/approved/submitted/filled）→ 跳过
  - 0 触发 → 不生成任何单（宁可空仓等待，不因备选降标准）
  - 线程 daemon、幂等启停；运行时开关默认读 config chan.scheduler_enabled
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from core.config import load_config

from .chan_engine_runner import run_intraday
from .chan_review_service import run_signals as _run_signals

logger = logging.getLogger("core.chan.chan_scheduler")

# A 股 30 分钟 bar 收盘时刻（HH, MM）
BAR_CLOSES: Tuple[Tuple[int, int], ...] = (
    (10, 0), (10, 30), (11, 0), (11, 30),
    (13, 30), (14, 0), (14, 30), (15, 0),
)

_BUY_SIGNAL_MAP = (("一买", "CHAN_B1"), ("二买", "CHAN_B2"),
                   ("类二买", "CHAN_B2C"), ("三买", "CHAN_B3"))

_lock = threading.Lock()
_thread: Optional[threading.Thread] = None
_stop = threading.Event()
_runtime_enabled: Optional[bool] = None       # None=跟随 config
_auto_trade_runtime: Optional[bool] = None    # None=跟随 config chan.auto_trade_enabled
_last_boundary_key: Optional[str] = None      # "YYYY-MM-DD|HH:MM"

state: Dict[str, Any] = {
    "day": None,
    "candidates": [],
    "candidates_error": None,
    "boundaries_done": [],
    "triggers": [],            # [{boundary, codes, detail}]
    "sheets_created": [],      # [{sheet_id, code, signal_name, quantity}]
    "tp_created": [],
    "forming_alerts": [],      # 成型根告警（只提醒不执行；同标的同档次当日节流）
    "auto_executed": [],       # 自动交易开关：已自动批准并提交的命令单
    "auto_errors": [],         # 自动交易开关：批准/执行失败明细
    "errors": [],
    "last_run": None,
}


def _chan_cfg() -> dict:
    try:
        return (load_config() or {}).get("chan") or {}
    except Exception:  # noqa: BLE001
        return {}


def enabled() -> bool:
    global _runtime_enabled
    if _runtime_enabled is not None:
        return bool(_runtime_enabled)
    return bool(_chan_cfg().get("scheduler_enabled"))


def account_total_asset() -> float:
    try:
        return float(_chan_cfg().get("account_total_asset") or 1_000_000)
    except (TypeError, ValueError):
        return 1_000_000.0


def set_enabled(value: bool) -> None:
    global _runtime_enabled
    with _lock:
        _runtime_enabled = bool(value)


def auto_trade_enabled() -> bool:
    """自动交易开关：运行时覆盖优先，否则读 config chan.auto_trade_enabled（默认关）。"""
    global _auto_trade_runtime
    if _auto_trade_runtime is not None:
        return bool(_auto_trade_runtime)
    return bool(_chan_cfg().get("auto_trade_enabled", False))


def set_auto_trade(value: bool) -> None:
    global _auto_trade_runtime
    with _lock:
        _auto_trade_runtime = bool(value)


def _in_buy_window(now: datetime) -> bool:
    """v1.2 铁律买入窗口 14:30-14:50（含端点）；卖出/止损不受限。"""
    return (now.hour, now.minute) >= (14, 30) and (now.hour, now.minute) <= (14, 50)


def _auto_trade_cfg() -> Tuple[str, str]:
    """自动执行使用的通道与模式：config chan.default_engine / execution_mode。"""
    cfg = _chan_cfg()
    engine = str(cfg.get("default_engine") or "tdx_tq")
    mode = str(cfg.get("execution_mode") or "live")
    return engine, mode


def auto_execute_sheets(db, created: List[dict], now: datetime) -> List[dict]:
    """自动交易：把本轮新建的 draft 单「批准 → 执行」，失败不阻断后续轮次。

    安全边界（与人工链路完全一致）：
      - 仅在 chan.auto_trade_enabled（或运行时开关）开启时生效；
      - OPEN/ADD 只在 14:30-14:50 买入窗口内自动执行，窗口外保持 draft；
      - REDUCE/CLOSE 不受时段限制（止损/止盈无条件执行铁律）；
      - 执行前 execute_sheet 会再复核纪律闸、数量与交易互斥（键鼠档/桥档）；
      - 关闭开关后不再自动批准，已生成的 draft 仍按原人工流程处理。
    """
    if not auto_trade_enabled() or not created:
        return []
    from .chan_execution_service import approve_sheet, execute_sheet

    engine, mode = _auto_trade_cfg()
    results: List[dict] = []
    for item in created:
        sid = item.get("sheet_id")
        if not sid:
            continue
        stype = str(item.get("signal_type") or "").upper()
        if stype in ("OPEN", "ADD") and not _in_buy_window(now):
            results.append({"sheet_id": sid, "code": item.get("code"),
                            "skipped": "out_of_buy_window"})
            continue
        approved = approve_sheet(int(sid), db, operator="auto_trade",
                                 note="自动交易开关：自动批准")
        if approved is None:
            state["auto_errors"].append({"sheet_id": sid, "error": "状态不可批准"})
            continue
        res = execute_sheet(int(sid), db, engine=engine, mode=mode)
        if res.get("ok"):
            results.append({"sheet_id": sid, "code": item.get("code"),
                            "status": res.get("status"), "engine": engine,
                            "mode": mode})
        else:
            state["auto_errors"].append({"sheet_id": sid, "code": item.get("code"),
                                         "error": res.get("error")})
    if results:
        state["auto_executed"].extend(results)
    return results


def _now() -> datetime:
    from core.engine.live.timing import now_shanghai
    return now_shanghai()


def _is_trading_day(day) -> bool:
    if day.weekday() >= 5:
        return False
    try:
        from core.engine.live.calendar import BUILTIN_CLOSURES
        return day not in BUILTIN_CLOSURES.get(day.year, frozenset())
    except Exception:  # noqa: BLE001
        return True


def _boundary_of(now: datetime) -> Optional[str]:
    for h, m in BAR_CLOSES:
        if (now.hour, now.minute) == (h, m):
            return f"{h:02d}:{m:02d}"
    return None


def _reset_day_if_needed(now: datetime) -> None:
    day = now.date().isoformat()
    if state.get("day") != day:
        state["day"] = day
        state["candidates"] = []
        state["candidates_error"] = None
        state["boundaries_done"] = []
        state["triggers"] = []
        state["sheets_created"] = []
        state["tp_created"] = []
        state["forming_alerts"] = []
        state["auto_executed"] = []
        state["auto_errors"] = []
        state["errors"] = []


def compute_candidates(now: datetime) -> List[Dict[str, Any]]:
    """当日候选池：三步法闸通过（威科夫≥2 + 均线可操作）且缠论买点成立。

    = 「投研结论」的机器可执行形态（与报告核心池/备选池同标准）。
    每交易日计算一次并缓存；判据来自 vendored run_signals（全缓存标的）。
    """
    from core.chan.chan_review_service import three_step_gate, get_codes

    if state.get("candidates"):
        return state["candidates"]
    try:
        result = _run_signals(get_codes(), now.strftime("%Y-%m-%d"))
    except Exception as exc:  # noqa: BLE001
        state["candidates_error"] = f"信号计算失败：{exc}"
        return []
    out = []
    buy_codes = [str(r.get("code") or "").zfill(6) for r in (result.get("rows") or [])
                 if str(r.get("buy_action") or "") == "买入"]
    # 威科夫窗口口径与回测对齐：先批量算窗口并集分数，逐票闸直接命中缓存
    try:
        from core.chan.chan_review_service import wyckoff_window_scores
        wyckoff_window_scores(buy_codes, now.strftime("%Y-%m-%d"))
    except Exception:  # noqa: BLE001  窗口预计算失败不阻断，逐票闸会自行重算/报错
        pass
    for row in result.get("rows") or []:
        code = str(row.get("code") or "")
        if str(row.get("buy_action") or "") != "买入":
            continue
        gate = three_step_gate(code, now.strftime("%Y-%m-%d"))
        if not gate.get("ok"):
            continue
        out.append({
            "code": code, "name": row.get("name"),
            "buy_signal": row.get("buy_signal"),
            "entry_price": row.get("entry_price"),
            "stop_loss": row.get("stop_loss"),
            "close": row.get("close"),
            "wyckoff_score": gate.get("wyckoff_score", row.get("wyckoff_score")),
            "wyckoff_window": gate.get("wyckoff_window"),
            "wyckoff_window_dates": gate.get("wyckoff_window_dates"),
            "wyckoff_detail": gate.get("wyckoff_detail"),
            "ma_score": row.get("ma_score"),
        })
    state["candidates"] = out
    state["candidates_error"] = None if out else "今日无满足三步法闸的买入信号（宁缺毋滥）"
    return out


def _signal_name_of(buy_signal: str) -> str:
    for key, name in _BUY_SIGNAL_MAP:
        if key in str(buy_signal or ""):
            return name
    return "CHAN_B2"


def _has_open_sheet_today(db, code: str, day) -> bool:
    from core.models import ChanOrderSheet
    row = (db.query(ChanOrderSheet)
           .filter(ChanOrderSheet.code == str(code).zfill(6))
           .filter(ChanOrderSheet.signal_type == "OPEN")
           .filter(ChanOrderSheet.trade_date == day)
           .filter(ChanOrderSheet.status.in_(("draft", "approved", "submitted", "filled")))
           .first())
    return row is not None


def auto_build_sheets(db, triggered: List[Dict[str, Any]], now: datetime) -> List[dict]:
    """14:30 bar：触发候选自动生成 OPEN 命令单（draft，待人工确认/执行）。"""
    from core.chan.chan_execution_service import create_sheet
    from core.models import ChanOrderSheet

    day = now.date().isoformat()
    created = []
    for t in triggered:
        code = str(t.get("code") or "").zfill(6)
        if _has_open_sheet_today(db, code, day):
            continue
        entry = float(t.get("entry_price") or t.get("close") or 0)
        stop = float(t.get("stop_loss") or 0)
        if entry <= 0:
            continue
        if stop <= 0 or stop >= entry:
            stop = round(entry * 0.97, 3)
        atr = max((entry - stop) / 1.5, entry * 0.01)
        payload = {
            "trade_date": day, "code": code, "name": t.get("name"),
            "source": "调度器自动生成（盘中触发）",
            "signal_name": _signal_name_of(t.get("buy_signal")),
            "signal_type": "OPEN",
            "entry_price": round(entry, 3), "stop_price": stop,
            "atr": round(atr, 3),
            "account": {"total_asset": account_total_asset()},
            "snapshot": {"wyckoff": {"window": t.get("wyckoff_window"),
                                     "score": t.get("wyckoff_score"),
                                     "dates": t.get("wyckoff_window_dates"),
                                     "detail": t.get("wyckoff_detail")}},
            "now_iso": now.isoformat(timespec="seconds"),
        }
        sheet = create_sheet(db, payload)
        if "error" in sheet:
            state["errors"].append({"boundary": "14:30", "code": code,
                                    "error": sheet["error"]})
            continue
        created.append({"sheet_id": sheet["id"], "code": code,
                        "signal_name": sheet["signal_name"],
                        "signal_type": "OPEN",
                        "quantity": sheet["snapshot"].get("quantity"),
                        "status": sheet["status"]})
    if created:
        state["sheets_created"].extend(created)
        db.commit()
    return created


def run_boundary(now: Optional[datetime] = None,
                 session_factory=None) -> Dict[str, Any]:
    """一个 30 分钟 bar 收盘轮次：刷新 → 止盈自动化 → 入场确认 →（14:30）自动建单。"""
    from core.db import SessionLocal as _default_factory
    from core.chan.chan_data_service import refresh
    from core.chan.chan_holdings_service import auto_take_profit_sheets

    session_factory = session_factory or _default_factory
    now = now or _now()
    _reset_day_if_needed(now)
    boundary = _boundary_of(now) or now.strftime("%H:%M")
    day = now.date().isoformat()
    out: Dict[str, Any] = {"day": day, "boundary": boundary, "refresh": None,
                           "tp": None, "triggers": [], "sheets": []}

    candidates = compute_candidates(now)
    codes = [c["code"] for c in candidates]

    # a) 数据增量刷新（候选 + 全市场日线；被闸拒绝时跳过本轮判定——陈旧数据不触发）
    refresh_out = refresh(count=15)
    out["refresh"] = {"ok": refresh_out.get("ok"),
                      "message": refresh_out.get("message"),
                      "reason_code": refresh_out.get("reason_code")}
    if not refresh_out.get("ok"):
        state["errors"].append({**out["refresh"], "boundary": boundary})
        state["last_run"] = now.isoformat(timespec="seconds")
        return out

    # b) 持仓期分批止盈自动化（生成 draft SELL 单，人工确认/执行）
    db = session_factory()
    try:
        tp = auto_take_profit_sheets(db, asof=day)
        out["tp"] = {"created": tp.get("created") or [], "checked": tp.get("checked"),
                     "forming_alerts": tp.get("forming_alerts") or []}
        if tp.get("created"):
            state["tp_created"].extend(tp["created"])
            # 自动交易开关：卖单不受买入时段限制，生成即可自动批准+执行
            out["tp"]["auto"] = auto_execute_sheets(db, tp["created"], now)
        if tp.get("forming_alerts"):
            # 成型根告警：只进状态/日志，永不进入 auto_execute_sheets（不建单不下单）
            state["forming_alerts"].extend(tp["forming_alerts"])
    finally:
        db.close()

    # c) 盘中入场确认（候选池）
    if codes:
        intra = run_intraday(codes=codes, include_forming=False)
        hit = [r for r in intra.get("rows") or [] if r.get("entry_ok")]
        if hit:
            tri = {"boundary": boundary, "codes": [r["code"] for r in hit],
                   "detail": {r["code"]: r.get("detail") for r in hit}}
            state["triggers"].append(tri)
            out["triggers"] = hit
            by_code = {c["code"]: c for c in candidates}
            triggered = [{**r, **(by_code.get(r["code"]) or {})} for r in hit]
            # d) 仅 14:30 bar 收盘自动生成 OPEN 单（窗口内、当日去重）
            if boundary == "14:30":
                db2 = session_factory()
                try:
                    out["sheets"] = auto_build_sheets(db2, triggered, now)
                    out["sheets_auto"] = auto_execute_sheets(db2, out["sheets"], now)
                finally:
                    db2.close()
    state["boundaries_done"].append(boundary)
    state["last_run"] = now.isoformat(timespec="seconds")
    return out


def _loop() -> None:
    global _last_boundary_key
    while not _stop.is_set():
        try:
            if enabled():
                now = _now()
                _reset_day_if_needed(now)
                if _is_trading_day(now.date()):
                    b = _boundary_of(now)
                    key = f"{now.date().isoformat()}|{b}" if b else None
                    if b and key != _last_boundary_key:
                        _last_boundary_key = key
                        try:
                            run_boundary(now)
                        except Exception:  # noqa: BLE001
                            logger.exception("chan scheduler 轮次异常 %s", key)
        except Exception:  # noqa: BLE001
            logger.exception("chan scheduler 循环异常")
        _stop.wait(20)


def ensure_started() -> None:
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    with _lock:
        if _thread is not None and _thread.is_alive():
            return
        _stop.clear()
        _thread = threading.Thread(target=_loop, name="chan-scheduler", daemon=True)
        _thread.start()
        logger.info("chan scheduler 已启动（enabled=%s，30 分钟根收盘自动推进）", enabled())


def shutdown() -> None:
    _stop.set()


def status() -> Dict[str, Any]:
    now = _now()
    _reset_day_if_needed(now)
    return {
        "enabled": enabled(),
        "auto_trade_enabled": auto_trade_enabled(),
        "running": bool(_thread is not None and _thread.is_alive()),
        "config": {"scheduler_enabled": bool(_chan_cfg().get("scheduler_enabled")),
                   "auto_trade_enabled": bool(_chan_cfg().get("auto_trade_enabled", False)),
                   "holdings_closed_bar_only": bool(
                       _chan_cfg().get("holdings_closed_bar_only", True)),
                   "account_total_asset": account_total_asset(),
                   "bar_closes": [f"{h:02d}:{m:02d}" for h, m in BAR_CLOSES]},
        "today": {k: state.get(k) for k in
                  ("candidates", "candidates_error", "boundaries_done",
                   "triggers", "sheets_created", "tp_created", "forming_alerts",
                   "auto_executed", "auto_errors", "errors", "last_run")},
        "next_bar_close": next(
            (f"{h:02d}:{m:02d}" for h, m in BAR_CLOSES
             if (now.hour, now.minute) < (h, m)),
            None),
    }
