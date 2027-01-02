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
     默认停留在 draft 等人工确认 + 人工执行（人工闸由状态机保证，不另设配置开关）；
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
import os
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from core.config import load_config

from .chan_engine_runner import confirm_mode_cfg, run_intraday, volume_shadow_cfg
from .chan_review_service import run_signals as _run_signals
from .chan_codes import norm_code

logger = logging.getLogger("core.chan.chan_scheduler")

# A 股 30 分钟 bar 收盘时刻（HH, MM）
BAR_CLOSES: Tuple[Tuple[int, int], ...] = (
    (10, 0), (10, 30), (11, 0), (11, 30),
    (13, 30), (14, 0), (14, 30), (15, 0),
)

#: 盘后 30 分钟补数幂等重试时点（2026-12-02）：只在未就绪时才取数，
#: 不建单、不执行、不动日线；同一时点每天只跑一次。
MIN30_RETRY_TIMES: Tuple[Tuple[int, int], ...] = ((15, 20), (20, 30))

#: 盘中 30 分钟预热时点（2026-12-04）：14:15 把候选池当日 1m 拉进分钟库并合成
#: 30m，供 14:30 的唯一建单边界使用。TQ 30m 盘中只到上一交易日，分钟库此前只
#: 覆盖实盘订阅标的，不预热 → 当日无 30m 根 → 永远「无确认」。
MIN30_PREWARM_TIMES: Tuple[Tuple[int, int], ...] = ((14, 15),)

#: 中文买点 → 命令单 signal_name（顺序即优先级：「类二买」含「二买」子串，必须排在前面）
_BUY_SIGNAL_MAP = (("类二买", "CHAN_B2C"), ("一买", "CHAN_B1"),
                   ("二买", "CHAN_B2"), ("三买", "CHAN_B3"))
_BUY_SIGNAL_CODES = frozenset({"CHAN_B1", "CHAN_B2", "CHAN_B2C", "CHAN_B3"})

_lock = threading.Lock()
_thread: Optional[threading.Thread] = None
_stop = threading.Event()
_runtime_enabled: Optional[bool] = None       # None=跟随 config
_auto_trade_runtime: Optional[bool] = None    # None=跟随 config chan.auto_trade_enabled
_last_boundary_key: Optional[str] = None      # "YYYY-MM-DD|HH:MM"
_pending_buy_key: Optional[str] = None        # 14:30 轮次未完成 → 窗口内重试的日键
_min30_retry_done: "set[str]" = set()         # "YYYY-MM-DD|HH:MM"（盘后补数幂等）
_min30_prewarm_done: "set[str]" = set()       # "YYYY-MM-DD"（盘中预热每天一次）
_min30_pull_at: Optional[datetime] = None     # 14:30 边界补拉 1m 的节流锚点

#: v1.2 铁律买入窗口 [14:30, 14:50)（与纪律闸 vendored 铁律 `lo <= t < hi` 同口径）
_BUY_WINDOW = ((14, 30), (14, 50))
#: 14:30 轮次补跑/重试的最晚**启动**时刻：留 2 分钟把判定+建单+挂单做完
_BUY_RETRY_UNTIL = (14, 48)

state: Dict[str, Any] = {
    "day": None,
    "candidates": [],
    "candidates_error": None,
    "boundaries_done": [],
    "triggers": [],            # [{boundary, codes, detail}]
    "sheets_created": [],      # [{sheet_id, code, signal_name, quantity}]
    "tp_created": [],
    "forming_alerts": [],      # 成型根告警（只提醒不执行；同标的同档次当日节流）
    "volume_shadow": [],       # 30 分钟量能影子统计（只留档，绝不参与判定）
    "auto_executed": [],       # 自动交易开关：已自动批准并提交的命令单
    "auto_errors": [],         # 自动交易开关：批准/执行失败明细
    "errors": [],
    "last_run": None,
    "blocked_candidates": [],  # 本轮被人工利空阻断剔除的候选（页面可见）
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
    """v1.2 铁律买入窗口 [14:30, 14:50)；卖出/止损不受限。

    上界与纪律闸（vendored 铁律解析出的 ``lo <= t < hi``）同一口径：14:50 整点
    已不在买入时段，这里若含 14:50 会先「自动批准→执行」再被纪律闸拒绝，留下
    误导性的失败记录。
    """
    return _BUY_WINDOW[0] <= (now.hour, now.minute) < _BUY_WINDOW[1]


def _buy_retry_allowed(now: datetime) -> bool:
    """14:30 轮次补跑/重试是否还允许**启动**（剩余时间够走完一轮）。"""
    return _in_buy_window(now) and (now.hour, now.minute) <= _BUY_RETRY_UNTIL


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
        if stype in ("OPEN", "ADD"):
            # 自动批准/执行前的利空闸（2026-12-02）：与建单端读同一份生效名单。
            # 卖出/止损不受影响（铁律：止损无条件执行），只拦自动开新仓/加仓。
            try:
                from .chan_blacklist_service import is_blocked
                hit = is_blocked(item.get("code"), now.date().isoformat())
            except Exception as exc:  # noqa: BLE001 读不到名单不阻断，但留原因
                hit = None
                state["auto_errors"].append({
                    "sheet_id": sid, "code": item.get("code"),
                    "error": f"人工利空名单读取失败：{exc}"})
            if hit is not None:
                msg = (f"人工利空阻断：{item.get('code')} 在名单内"
                       f"（{hit.get('reason')}），不自动批准/执行")
                state["blocked_candidates"] = sorted(
                    set(state.get("blocked_candidates") or [])
                    | {norm_code(item.get("code") or "")})
                state["auto_errors"].append({"sheet_id": sid,
                                             "code": item.get("code"),
                                             "error": msg})
                try:
                    from . import chan_audit
                    chan_audit.record(
                        db, chan_audit.ACTION_RISK_BLOCK,
                        chan_audit.TARGET_SHEET, int(sid),
                        label=f"{item.get('code')} {item.get('signal_name')} {stype}",
                        operator="auto_trade", reason=msg[:500],
                        detail={"stage": "auto_execute_sheets",
                                "code": norm_code(item.get("code") or ""),
                                "reason": hit.get("reason"),
                                "until_date": hit.get("until_date")})
                    db.commit()
                except Exception:  # noqa: BLE001 审计失败不回滚拦截语义
                    db.rollback()
                results.append({"sheet_id": sid, "code": item.get("code"),
                                "skipped": "blacklist_block", "reason": msg})
                continue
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
                            "mode": mode, "message": res.get("message"),
                            "popup": res.get("popup")})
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
    global _min30_pull_at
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
        state["volume_shadow"] = []
        state["auto_executed"] = []
        state["auto_errors"] = []
        state["errors"] = []
        state["blocked_candidates"] = []
        state["refresh"] = None
        state["min30_retry"] = []
        state["min30_prewarm"] = []
        state["min30_pull"] = None
        _min30_retry_done.clear()
        _min30_prewarm_done.clear()
        _min30_pull_at = None


def compute_candidates(now: datetime) -> List[Dict[str, Any]]:
    """当日候选池：三步法闸通过（威科夫≥2 + 均线可操作）且缠论买点成立。

    = 「投研结论」的机器可执行形态（与报告核心池/备选池同标准）。
    **与复盘共用同一函数** ``chan_review_service.candidates_of``（2026-12-01 收口：
    此前调度器自己再跑一遍买点/闸，容易与复盘各走一路）；链路取 ``chan.caliber_mode``
    （legacy=缓存票池 / market_first=当日全市场筛选）。
    每交易日计算一次并缓存。
    """
    from core.chan.chan_review_service import candidates_of

    if state.get("candidates"):
        return state["candidates"]
    day = now.strftime("%Y-%m-%d")
    try:
        cand = candidates_of(day, signal_runner=_run_signals)
    except Exception as exc:  # noqa: BLE001
        state["candidates_error"] = f"信号计算失败：{exc}"
        return []
    chain_date = str(cand.get("chain_date") or day)[:10]
    if cand.get("fallback") or chain_date != day:
        state["candidates"] = []
        state["candidates_chain"] = cand.get("chain")
        state["candidates_chain_date"] = chain_date
        state["candidates_fallback"] = bool(cand.get("fallback"))
        state["candidates_error"] = (
            f"候选池产出日期 {chain_date} 非当日 {day}，已阻止自动建单与执行；"
            "请先恢复当日全市场筛选。历史候选仍可在复盘页查看。")
        return []
    blocked_buy = [norm_code(c) for c in (cand.get("blocked_buy") or [])]
    if blocked_buy:
        state["blocked_candidates"] = sorted(
            set(state.get("blocked_candidates") or []) | set(blocked_buy))
    # 实盘出池容量（chan.pool.max_live_codes，默认 3，0=不限）：建单链只认截断后集合
    from core.chan.chan_review_service import truncate_live
    live = truncate_live(list(cand.get("candidates") or []))
    state["live_pool_cap"] = live["max_live_codes"]
    state["live_pool_truncated"] = live["truncated"]
    state["live_pool_dropped"] = live["dropped_codes"]
    out: List[Dict[str, Any]] = []
    for row in live["items"]:
        code = str(row.get("code") or "")
        out.append({
            "code": code, "name": row.get("name"),
            "buy_signal": row.get("buy_signal"),
            "entry_price": row.get("entry_price"),
            "stop_loss": row.get("stop_loss"),
            "close": row.get("close"),
            # 买点结构低点：建单快照的原样来源（持仓端结构破位止损的唯一输入）
            "buy_low": row.get("buy_low"),
            "buy_low_source": row.get("buy_low_source"),
            "wyckoff_score": row.get("wyckoff_score"),
            "wyckoff_window": row.get("wyckoff_window"),
            "wyckoff_window_dates": row.get("wyckoff_window_dates"),
            "wyckoff_detail": row.get("wyckoff_detail"),
            "ma_score": row.get("ma_score"),
            "minute30_ready": row.get("minute30_ready"),
        })
    state["candidates"] = out
    state["candidates_chain"] = cand.get("chain")
    state["candidates_pool"] = cand.get("pool_stages") or {}
    state["candidates_error"] = (cand.get("error")
                                 or (None if out else "今日无满足三步法闸的买入信号（宁缺毋滥）"))
    return out


def _signal_name_of(buy_signal: str) -> str:
    raw = str(buy_signal or "").strip()
    if raw.upper() in _BUY_SIGNAL_CODES:
        return raw.upper()
    for key, name in _BUY_SIGNAL_MAP:
        if key in raw:
            return name
    return "CHAN_B2"


def _has_open_sheet_today(db, code: str, day) -> bool:
    from core.models import ChanOrderSheet
    row = (db.query(ChanOrderSheet)
           .filter(ChanOrderSheet.code == norm_code(code))
           .filter(ChanOrderSheet.signal_type == "OPEN")
           .filter(ChanOrderSheet.trade_date == day)
           .filter(ChanOrderSheet.status.in_(("draft", "approved", "submitted", "filled")))
           .first())
    return row is not None


def _tradability(code: str, day: str, name=None) -> Dict[str, Any]:
    """当日可成交性（停牌/一字涨跌停）；读缓存失败按「未判定」放行到既有闸。"""
    try:
        from core.chan.chan_data_service import tradability
        return tradability(code, day, name)
    except Exception:  # noqa: BLE001
        return {"known": False, "tradable": True, "kind": "unknown", "reason": ""}


def _next_trading_day(day) -> Any:
    """下一个交易日（跳过周末与内置休市；最多前探 15 天）。"""
    from datetime import timedelta
    d = day + timedelta(days=1)
    for _ in range(15):
        if _is_trading_day(d):
            return d
        d += timedelta(days=1)
    return day + timedelta(days=1)


def _defer_sheets_to_next_day(db, created: List[dict], reason: str) -> List[dict]:
    """15:00 收盘边界新建的单：改 trade_date 到次日开盘处理，避免变成废单。

    只动还没出过门的 draft/approved；已提交/已成交的性质不同（另由守护处理）。
    状态保持 draft（次日开盘人工确认或自动交易再执行），note + 审计写清原因。
    """
    from core.models import ChanOrderSheet
    from core.chan import chan_audit
    deferred: List[dict] = []
    for item in created or []:
        sid = item.get("sheet_id")
        if not sid:
            continue
        row = db.get(ChanOrderSheet, int(sid))
        if row is None or str(row.status) not in ("draft", "approved"):
            continue
        before = str(row.trade_date)
        nxt = _next_trading_day(row.trade_date)
        row.trade_date = nxt
        note = f"{reason}（trade_date {before} → {nxt}，次日开盘处理）"
        row.note = f"{note}｜{row.note}" if row.note else note
        try:
            chan_audit.record(
                db, action=chan_audit.ACTION_DEFER_NEXT_DAY,
                target_type=chan_audit.TARGET_SHEET, target_id=int(row.id),
                label=f"{row.code} {row.signal_name} {row.signal_type}",
                operator="chan_scheduler", reason=note,
                detail={"from": before, "to": str(nxt)})
        except Exception:  # noqa: BLE001  审计失败不影响顺延
            logger.warning("15:00 顺延审计写入失败 sheet#%s", row.id)
        deferred.append({"sheet_id": row.id, "code": row.code,
                         "signal_name": row.signal_name, "trade_date": str(nxt)})
    if deferred:
        db.commit()
    return deferred


def auto_build_sheets(db, triggered: List[Dict[str, Any]], now: datetime) -> List[dict]:
    """14:30 bar：触发候选自动生成 OPEN 命令单（draft，待人工确认/执行）。

    最后一道容量闸（``chan.pool.max_live_codes``，默认 3，0=不限）：只按
    「威科夫×2+均线」给 `triggered` 排序后截断，**不允许绕过 compute_candidates
    的实盘出池上限**——多传的候选会被记录并丢弃，不建单。
    """
    from core.chan.chan_execution_service import create_sheet
    from core.chan.chan_review_service import truncate_live
    from core.chan import chan_entry_profile as entry_profile
    from core.models import ChanOrderSheet

    _ep = entry_profile.snapshot()
    _ep_sw = _ep["entry_gates"]

    live = truncate_live(list(triggered or []))
    if live["dropped_count"]:
        logger.warning(
            "chan 建单链截断：上限 %s，传入 %s，丢弃 %s：%s",
            live["max_live_codes"], live["pool_size"], live["dropped_count"],
            "、".join(live["dropped_codes"][:10]))
    day = now.date().isoformat()
    created = []
    from core.chan import chan_audit
    from core.chan.chan_blacklist_service import is_blocked, risk_flags_of
    for t in live["items"]:
        code = norm_code(t.get("code") or "")
        if _has_open_sheet_today(db, code, day):
            continue
        # 自动建单的利空闸（2026-12-02）：调度器侧先读同一份生效名单，命中即拒，
        # 不依赖 create_sheet 单点拦截（自动链路同样要留 reason + 审计）。
        try:
            hit = is_blocked(code, day)
        except Exception as exc:  # noqa: BLE001 名单读不到不阻断，但必须留原因
            hit = None
            state["errors"].append({"boundary": "14:30", "code": code,
                                    "error": f"人工利空名单读取失败：{exc}"})
        if hit is not None:
            msg = (f"人工利空阻断：{code} 在名单内（{hit.get('reason')}；"
                   f"有效期：{hit.get('until_date') or '手动解除'}），不自动建单")
            state["blocked_candidates"] = sorted(
                set(state.get("blocked_candidates") or []) | {code})
            state["errors"].append({"boundary": "14:30", "code": code, "error": msg})
            try:
                chan_audit.record(
                    db, chan_audit.ACTION_RISK_BLOCK, chan_audit.TARGET_SHEET, 0,
                    label=code, operator="chan_scheduler", reason=msg[:500],
                    detail={"stage": "auto_build_sheets", "code": code,
                            "reason": hit.get("reason"),
                            "until_date": hit.get("until_date")})
                db.commit()
            except Exception:  # noqa: BLE001 审计失败不回滚拦截语义
                db.rollback()
            continue
        # 同板块 ≤2（文档 4.4）：行业映射取投资看板 board_stock_snapshots（PIT），
        # 早于最早快照或无映射 → 单独计数，不误拦也不静默放行。
        # 口径档位 loose 时该闸关闭（只对新信号生效，在途单按建单时口径）。
        if _ep_sw["same_sector"]:
            try:
                from . import chan_holdings_service as _hs
                from .chan_sector_service import gate_for_day
                _held = [norm_code(p.get("code") or "")
                         for p in _hs.positions_for_risk(db, now.date())]
                _sg = gate_for_day(db, code, _held, now.date())
            except Exception as exc:  # noqa: BLE001 判据失败不改拦截语义（其它闸仍在）
                _sg = {"ok": True, "known": False, "detail": f"同板块判据计算失败：{exc}"}
            if not _sg.get("known"):
                state["sector_unknown"] = int(state.get("sector_unknown") or 0) + 1
            elif not _sg.get("ok"):
                msg = f"同板块上限拦截：{_sg.get('detail')}，不自动建单"
                state["errors"].append({"boundary": "14:30", "code": code, "error": msg})
                try:
                    chan_audit.record(
                        db, chan_audit.ACTION_RISK_BLOCK, chan_audit.TARGET_SHEET, 0,
                        label=code, operator="chan_scheduler", reason=msg[:500],
                        detail={"stage": "auto_build_sheets:sector", "code": code,
                                "sector": _sg.get("sector"),
                                "held_same": _sg.get("held_same"),
                                "mapping": _sg.get("mapping")})
                    db.commit()
                except Exception:  # noqa: BLE001
                    db.rollback()
                continue
        entry = float(t.get("entry_price") or t.get("close") or 0)
        stop = float(t.get("stop_loss") or 0)
        if entry <= 0:
            state["errors"].append({"boundary": "14:30", "code": code,
                                    "error": "候选缺入场价（entry_price/close 均不可用），不建单"})
            continue
        # fail-closed（2026-12-10 审计）：止损缺失/方向不对时**不建单**。
        # 旧实现会兜底 `entry×0.97`（固定 3%）并要求 atr=(entry-stop)/1.5，
        # 等于用编造的止损与 ATR 去算仓位——纪律闸拿到的单笔风险是假数，
        # 与「ATR 缺失 → 禁止开新仓」的既有口径自相矛盾。
        if stop <= 0 or stop >= entry:
            msg = (f"买点止损位缺失/异常（entry={entry:.3f} stop={stop:.3f}）："
                   "不建单（拒绝用固定 3% 止损兜底，仓位与风险口径会失真）")
            state["errors"].append({"boundary": "14:30", "code": code, "error": msg})
            state.setdefault("auto_errors", []).append(
                {"boundary": "14:30", "code": code, "error": msg})
            continue
        # ATR 由买点止损距离反推（vendored 纪律口径止损 ≈ 1.5 ATR）；
        # 这是「由真实止损距离换算」，与上面的兜底止损不是一回事。
        atr = max((entry - stop) / 1.5, entry * 0.01)
        try:
            buy_low = float(t.get("buy_low") or 0) or None
        except (TypeError, ValueError):
            buy_low = None
        try:
            risk_flags = risk_flags_of(code, day, t.get("name"))
        except Exception as exc:  # noqa: BLE001 如实留原因，不静默当空
            risk_flags = []
            risk_flags_source = f"人工利空名单读取失败：{exc}"
        else:
            risk_flags_source = "chan_blacklist(active)"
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
                                     "detail": t.get("wyckoff_detail")},
                         # 口径留痕：本次建单所用档位与六道入场闸的生效值
                         "entry_profile": _ep["entry_profile"],
                         "entry_profile_label": _ep["entry_profile_label"],
                         "entry_gates": _ep_sw,
                         "hold_switches": _ep["hold_switches"],
                         # 结构低点 + 利空标记：持仓端两条止损判据的真实输入
                         "buy_low": buy_low,
                         "buy_low_source": (t.get("buy_low_source")
                                            or ("候选 signal_runner 未给出结构低点"
                                                if buy_low is None else "signal_runner")),
                         "risk_flags": risk_flags,
                         "risk_flags_source": risk_flags_source},
            "now_iso": now.isoformat(timespec="seconds"),
        }
        sheet = create_sheet(db, payload)
        if "error" in sheet:
            state["errors"].append({"boundary": "14:30", "code": code,
                                    "error": sheet["error"]})
            continue
        # 当日不可成交（停牌 / 一字涨跌停）：建单即置 rejected 并写原因，
        # 不进自动执行/追价循环（否则会挂在板上或被柜台拒，留下误导性失败记录）。
        trad = _tradability(code, day, t.get("name"))
        if trad.get("known") and not trad.get("tradable"):
            row = db.get(ChanOrderSheet, int(sheet["id"]))
            msg = "当日不可成交：%s（建单即拒，不进追价循环，次日重评）" % (
                trad.get("reason") or trad.get("kind"))
            if row is not None:
                row.status = "rejected"
                row.note = f"{msg}｜{row.note}" if row.note else msg
                try:
                    from core.chan import chan_audit
                    chan_audit.record(
                        db, action=chan_audit.ACTION_TRADABILITY_BLOCK,
                        target_type=chan_audit.TARGET_SHEET, target_id=int(row.id),
                        label=f"{row.code} {row.signal_name} {row.signal_type}",
                        operator="chan_scheduler", reason=msg,
                        detail={"kind": trad.get("kind")})
                except Exception:  # noqa: BLE001
                    logger.warning("不可成交审计写入失败 code=%s", code)
                db.commit()
            state["auto_errors"].append({"boundary": "14:30", "code": code, "error": msg})
            state["errors"].append({"boundary": "14:30", "code": code, "error": msg})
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


def _pull_pool_minutes(now: datetime) -> Dict[str, Any]:
    """14:30 建单边界前，把票池当日 1m 补拉进平台分钟库（只动分钟库）。

    为什么必须在这里再拉一次（2026-12-05）：14:15 预热的 ``pull_minutes`` 只能
    把 1m 拉到 14:15，写下的 ``143000`` 是「14:01–14:15 的部分桶」；到 14:30
    根数判据认为 7 根已齐 → 不会重聚，当日最后一根确认价停在 14:1x。建单边界
    必须用 14:30 的收盘价，所以这里补拉、随后 ``refresh(force_min30=True)``。

    失败只返回原因，不打断本轮（调仓判定另有 stale 闸，不会拿旧价冒充）。
    """
    day = now.date().isoformat()
    # 测试进程禁止联网：与 conftest 的其余「真实副作用开关」同一直觉
    # （TQ_LIVE_AUTOSTART_DISABLED / TQ_NOTIFY_DISABLED ...）。
    if str(os.environ.get("TQ_CHAN_MIN30_PULL_DISABLED") or "") == "1":
        return {"ok": False, "reason": "disabled_by_env", "day": day}
    try:
        from .chan_review_service import get_codes as _pool_codes
        codes = [norm_code(c) for c in (_pool_codes() or [])]
        codes = [c for c in dict.fromkeys(codes) if c]
    except Exception as exc:  # noqa: BLE001 — 票池读不到不打断边界
        return {"ok": False, "reason": f"票池不可读: {exc}", "day": day}
    if not codes:
        return {"ok": False, "reason": "no_codes", "day": day}
    try:
        from .chan_data_service import pull_minutes
        return pull_minutes(codes, day) or {"ok": False, "reason": "empty", "day": day}
    except Exception as exc:  # noqa: BLE001 — 补拉失败不打断边界
        return {"ok": False, "reason": f"补拉异常: {exc}", "day": day}


def _maybe_pull_pool_minutes(now: datetime, min_interval: float = 60.0) -> Dict[str, Any]:
    """``_pull_pool_minutes`` 的节流包装：同一 60 秒内不重复拉数。

    14:30 判定未就绪时调度会每轮重试（间隔数十秒），不带节流会变成「每轮全池
    重拉 442 只 1m」，把 14:30–14:48 的窗口预算耗在拉数上。
    """
    global _min30_pull_at
    if _min30_pull_at is not None:
        try:
            gap = (now - _min30_pull_at).total_seconds()
        except TypeError:
            gap = None
        if gap is not None and 0 <= gap < min_interval:
            return {"ok": False, "reason": "throttled",
                    "day": now.date().isoformat(), "since_s": round(gap, 1)}
    res = _pull_pool_minutes(now)
    # 失败也记锚点：通道抖动时不能每轮重试都全池重拉（14:30–14:48 的预算有限）
    _min30_pull_at = now
    return res


def run_boundary(now: Optional[datetime] = None,
                 session_factory=None,
                 boundary: Optional[str] = None) -> Dict[str, Any]:
    """一个 30 分钟 bar 收盘轮次：刷新 → 止盈自动化 → 入场确认 →（14:30）自动建单。

    ``boundary`` 显式传入时以它为准：14:30 轮次在窗口内重试/补跑时，真实时刻已是
    14:3x-14:4x，按 ``now`` 推断会得出 "14:35" 之类非建单边界，导致「补跑跑了但
    不建单」。
    """
    from core.db import SessionLocal as _default_factory
    from core.chan.chan_data_service import refresh
    from core.chan.chan_holdings_service import auto_take_profit_sheets

    session_factory = session_factory or _default_factory
    now = now or _now()
    _reset_day_if_needed(now)
    boundary = str(boundary or _boundary_of(now) or now.strftime("%H:%M"))
    day = now.date().isoformat()
    out: Dict[str, Any] = {"day": day, "boundary": boundary, "refresh": None,
                           "tp": None, "triggers": [], "sheets": []}

    candidates = compute_candidates(now)
    codes = [c["code"] for c in candidates]

    # a) 数据增量刷新（候选 + 全市场日线；被闸拒绝时跳过本轮判定——陈旧数据不触发）
    # 14:30 是唯一建单边界：先把票池当日 1m 补拉到分钟库（14:15 预热后已停滞
    # 15 分钟），再强制重聚当日 30 分钟根，确认价才是 14:30 的收盘价。
    if boundary == "14:30":
        out["min30_pull"] = _maybe_pull_pool_minutes(now)
        state["min30_pull"] = out["min30_pull"]
        if not out["min30_pull"].get("ok"):
            logger.warning("chan scheduler 14:30 补拉 1m 未成功：%s",
                           out["min30_pull"].get("reason"))
    refresh_out = refresh(count=15, force_min30=(boundary == "14:30"))
    out["refresh"] = {"ok": refresh_out.get("ok"),
                      # 30 分钟结果显性化（2026-12-02）：整批失败不能只藏进 message
                      "min30_ok": refresh_out.get("min30_ok"),
                      "min30_error": refresh_out.get("min30_error"),
                      "min30_src": refresh_out.get("min30_src"),
                      "min30_written": refresh_out.get("min30_written"),
                      "min30_offgrid_dropped": refresh_out.get("min30_offgrid_dropped"),
                      "min30_placeholder_dropped": refresh_out.get(
                          "min30_placeholder_dropped"),
                      "message": refresh_out.get("message"),
                      "reason_code": refresh_out.get("reason_code")}
    state["refresh"] = out["refresh"]
    if refresh_out.get("min30_ok") is False:
        msg = ("30分钟K整批取数失败：%s（本边界 30 分钟根不可用，"
               "入场判定会逐票标 stale，不建单）"
               % (refresh_out.get("min30_error") or refresh_out.get("message") or "-"))
        logger.error("chan scheduler %s %s", boundary, msg)
        _error_once({"boundary": boundary, "error": msg,
                     "reason_code": "min30_unavailable"})
    if not refresh_out.get("ok"):
        state["errors"].append({**out["refresh"], "boundary": boundary})
        state["last_run"] = now.isoformat(timespec="seconds")
        return out

    # b) 持仓期分批止盈自动化（生成 draft SELL 单，人工确认/执行）
    db = session_factory()
    try:
        # b0) 月度回撤 ≥5%：组合级清仓（2026-12-02）。未知只暂停开仓、不触发清仓；
        # 实测达标逐票生成 CLOSE 并走同一执行链，未授权/不可成交逐只留痕告警。
        liq = None
        try:
            from core.chan.chan_holdings_service import monthly_liquidation
            liq = monthly_liquidation(
                db, asof=day, now_iso=now.isoformat(timespec="seconds"))
        except Exception as exc:  # noqa: BLE001 清仓异常不能打断整轮
            logger.exception("月度回撤清仓失败")
            state["errors"].append({"boundary": boundary,
                                    "error": f"月度回撤清仓异常：{exc}"})
        if liq:
            md = (liq.get("monthly_drawdown") or {}).get("monthly_dd")
            out["monthly_liquidation"] = {
                "triggered": liq.get("triggered"), "monthly_dd": md,
                "created": liq.get("created") or [],
                "skipped": liq.get("skipped") or [],
                "unauthorized": liq.get("unauthorized") or [],
                "remaining": liq.get("remaining") or [],
                "balanced": liq.get("balanced"),
                "note": liq.get("note"),
            }
            if liq.get("unauthorized") or liq.get("skipped"):
                for item in (liq.get("unauthorized") or []) + (liq.get("skipped") or []):
                    _error_once({"boundary": boundary,
                                 "error": f"月度回撤清仓未完成 {item.get('code')}："
                                          f"{item.get('reason')}"})
            if liq.get("created"):
                state["tp_created"].extend(liq["created"])
                if boundary == "15:00":
                    out["monthly_liquidation"]["deferred"] = _defer_sheets_to_next_day(
                        db, liq["created"], "15:00 收盘边界月度清仓单：顺延次日开盘")
                else:
                    out["monthly_liquidation"]["auto"] = auto_execute_sheets(
                        db, liq["created"], now)

        # 持仓侧收线根新鲜度闸：要求该票最后一根已收线根就是本边界的根，
        # 否则逐票 stale、不下结论（与买入侧 expected_bar 对称）。
        # 月度回撤已触发清仓时，本轮不再叠加 TP/盘中止损，避免同一票被重复卖两次。
        mdd_triggered = bool(liq and liq.get("triggered"))
        tp = {} if mdd_triggered else auto_take_profit_sheets(
            db, asof=day, expected_bar=boundary)
        out["tp"] = {"created": tp.get("created") or [], "checked": tp.get("checked"),
                     "forming_alerts": tp.get("forming_alerts") or [],
                     "stale": tp.get("stale") or [],
                     "skipped": tp.get("skipped") or []}
        if tp.get("stale"):
            out["tp_stale"] = tp.get("stale")
            _error_once({"boundary": boundary,
                         "error": "持仓判定收线根未就绪（stale）：%s，本轮不下结论"
                                  % "、".join(tp.get("stale") or [])})
        if tp.get("created"):
            state["tp_created"].extend(tp["created"])
            if boundary == "15:00":
                # 15:00 边界已收盘：当日不可能成交，直接顺延到次日开盘处理，
                # 不自动执行（否则会生成一张当天必废的单）。
                out["tp"]["deferred"] = _defer_sheets_to_next_day(
                    db, tp["created"], "15:00 收盘边界建单：当日已不可成交")
            else:
                # 自动交易开关：卖单不受买入时段限制，生成即可自动批准+执行
                out["tp"]["auto"] = auto_execute_sheets(db, tp["created"], now)
        if tp.get("forming_alerts"):
            # 成型根告警：只进状态/日志，永不进入 auto_execute_sheets（不建单不下单）
            state["forming_alerts"].extend(tp["forming_alerts"])

        # b2) 盘中止损（T+1 生效，2026-12-02）：已持仓（非当日买入）在 30 分钟已收线
        # 根上跌破止损价即建 CLOSE，不再等 15:00 之后。收盘类判据仍只看已收线日线根
        #（上面 auto_take_profit_sheets），绝不拿未收盘的日线价当收盘价。
        if boundary != "15:00" and not mdd_triggered:
            try:
                from core.chan.chan_holdings_service import intraday_stop_sheets
                ist = intraday_stop_sheets(
                    db, asof=day, now_iso=now.isoformat(timespec="seconds"),
                    expected_bar=boundary)
            except Exception as exc:  # noqa: BLE001 盘中判定异常不打断整轮
                logger.exception("盘中止损判定失败")
                state["errors"].append({"boundary": boundary,
                                        "error": f"盘中止损判定异常：{exc}"})
            else:
                out["intraday_stop"] = {"created": ist.get("created") or [],
                                        "skipped": ist.get("skipped") or [],
                                        "checked": ist.get("checked")}
                if ist.get("created"):
                    state["tp_created"].extend(ist["created"])
                    out["intraday_stop"]["auto"] = auto_execute_sheets(
                        db, ist["created"], now)
    finally:
        db.close()

    # c) 盘中入场确认（候选池）
    # 14:30 边界要求最后一根已收线根就是 14:30（判定落在收线那一刻的根上）；
    # 数据没到 → 逐票 stale_bar 不下结论，由 _tick 在窗口内重试。
    # 人工利空阻断（2026-12-01）：命中名单的标的不做 30 分钟确认（跳过并记轮次）。
    blocked: Dict[str, Dict[str, Any]] = {}
    try:
        from core.chan.chan_blacklist_service import active_map, note_skipped
        blocked = active_map(now.date().isoformat())
    except Exception:  # noqa: BLE001
        note_skipped = None  # type: ignore[assignment]
    if blocked:
        kept, skipped_codes = [], []
        for c in candidates:
            code = norm_code(c.get("code") or "")
            if code in blocked:
                skipped_codes.append(code)
                if note_skipped:
                    try:
                        note_skipped(code, boundary)
                    except Exception:  # noqa: BLE001
                        logger.warning("记录阻断跳过轮次失败：%s", code)
                continue
            kept.append(c)
        if skipped_codes:
            state["blocked_candidates"] = sorted(
                set(state.get("blocked_candidates") or []) | set(skipped_codes))
            out["blacklist_skipped"] = sorted(set(skipped_codes))
            candidates = kept
            codes = [norm_code(c.get("code") or "") for c in candidates]
    if codes:
        # 逐 bar 判定（2026-12-01）：**每个** 30 分钟边界都判，且判定必须落在本边界
        # 那一根收线根上（expected_bar=boundary）。数据没到就记 stale、不拿上一根顶替。
        # 14:30 是最后一个可用于交易的判定点；15:00 根只留档，绝不据此建单（见下方
        # `if boundary == "14:30"` 的建单分支）。
        intra = run_intraday(codes=codes, include_forming=False,
                             expected_bar=boundary)
        rows = intra.get("rows") or []
        if boundary == "14:30":
            # 确认口径回显：last_bar（默认，只认 14:30 那根）| any_bar（10:00…14:30
            # 任一根成立即算数）。两口径成交都在 14:31–14:50；15:00 根不参与。
            out["confirm_mode"] = confirm_mode_cfg()
        out["bar_ready"] = not any(r.get("stale") for r in rows)
        if not out["bar_ready"]:
            out["stale_codes"] = [r["code"] for r in rows if r.get("stale")][:20]
            _error_once({"boundary": boundary,
                         "error": "收线根未就绪（缓存最后一根不是本边界），"
                                  "本轮不判定，窗口内重试"})
        hit = [r for r in rows if r.get("entry_ok")
               and norm_code(r.get("code") or "") not in blocked]
        # 30 分钟量能影子统计（2026-12-01）：逐票把「若加量能条件是否通过」写入判定
        # 记录（与 stale/底分型/金叉并列），仅留档——不参与 entry_ok、不建单、不下单。
        _record_volume_shadow(rows, boundary)
        # 判定记录留档（2026-12-01）：供复盘「盘中信号复核」优先读取，缺失再重算。
        # 只写 state/intraday_judge/<date>.json，不参与判定/建单；写失败只记 warning。
        try:
            from .chan_judge_archive import append as _archive_judgment
            _archive_judgment(day, boundary, rows)
        except Exception as exc:  # noqa: BLE001
            logger.warning("判定记录留档失败(%s %s)：%s", day, boundary, exc)
        if hit:
            tri = {"boundary": boundary, "codes": [r["code"] for r in hit],
                   "detail": {r["code"]: _detail_with_shadow(r) for r in hit},
                   "volume_shadow": {r["code"]: r.get("volume_shadow")
                                     for r in hit if r.get("volume_shadow")}}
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
    else:
        # 空池日也写边界标记（2026-12-02）：复盘要能区分「调度器没跑」与
        # 「跑了但核心池为空」，否则空池日会被误判成未执行流程。
        try:
            from .chan_judge_archive import append as _archive_judgment
            _archive_judgment(day, boundary, [])
        except Exception as exc:  # noqa: BLE001
            logger.warning("判定记录留档失败(%s %s)：%s", day, boundary, exc)
    if boundary not in state["boundaries_done"]:
        state["boundaries_done"].append(boundary)
    state["last_run"] = now.isoformat(timespec="seconds")
    return out


def _detail_with_shadow(row: Dict[str, Any]) -> str:
    """判定依据文案 + 影子量能结论（只展示/留档，不参与判定）。"""
    base = str(row.get("detail") or "")
    sh = row.get("volume_shadow") or {}
    if not sh.get("detail"):
        return base
    return f"{base}；{sh['detail']}" if base else str(sh["detail"])


def _record_volume_shadow(rows: List[Dict[str, Any]], boundary: str) -> None:
    """把本轮逐票影子量能结论并入当日留档（同 boundary+code 覆盖，幂等）。

    只写 state/log，不返回、不参与任何判定或建单决策。
    """
    index = {(x.get("boundary"), x.get("code")): i
             for i, x in enumerate(state.get("volume_shadow") or [])}
    for r in rows or []:
        sh = r.get("volume_shadow") or {}
        code = norm_code(r.get("code") or "")
        if not sh or not code:
            continue
        item = {"boundary": boundary, "code": code, "name": r.get("name"),
                "entry_ok": bool(r.get("entry_ok")),
                "pass": bool(sh.get("pass")), "ratio": sh.get("ratio"),
                "chg": sh.get("chg"), "threshold": sh.get("threshold"),
                "detail": sh.get("detail")}
        key = (boundary, code)
        if key in index:
            state["volume_shadow"][index[key]] = item
        else:
            index[key] = len(state["volume_shadow"])
            state["volume_shadow"].append(item)


def _error_once(entry: Dict[str, Any]) -> None:
    """状态里的错误去重（同 boundary 同原因只留一条，避免重试把状态刷爆）。"""
    key = (entry.get("boundary"), entry.get("error"))
    for old in state["errors"]:
        if (old.get("boundary"), old.get("error")) == key:
            return
    state["errors"].append(entry)


def _min30_retry_slot(now: datetime) -> Optional[str]:
    """当前时刻是否命中盘后补数时点（15:20 / 20:30）。"""
    for h, m in MIN30_RETRY_TIMES:
        if (now.hour, now.minute) == (h, m):
            return f"{h:02d}:{m:02d}"
    return None


def run_min30_retry(now: Optional[datetime] = None,
                    backfiller=None) -> Optional[Dict[str, Any]]:
    """盘后 30 分钟幂等补数（15:20 / 20:30）：**只在未就绪时才取数**。

    只补 30 分钟缓存，不建单、不执行、不动日线；同一时点每天只跑一次。
    结果写 ``state["min30_retry"]`` 并进日志；仍有未就绪 → 进 ``state["errors"]``。
    """
    now = now or _now()
    slot = _min30_retry_slot(now)
    if not slot:
        return None
    key = f"{now.date().isoformat()}|{slot}"
    if key in _min30_retry_done:
        return None
    _min30_retry_done.add(key)
    if backfiller is None:
        from .chan_universe_service import backfill_minutes as backfiller
    try:
        res = backfiller(day=now.date().isoformat(), retries=1) or {}
    except Exception as exc:  # noqa: BLE001 — 补数异常不能打死调度线程
        logger.exception("盘后30分钟补数异常 %s", slot)
        res = {"ok": False, "failed_count": 0, "error": str(exc), "attempts": []}
    item = {"at": now.isoformat(timespec="seconds"), "slot": slot,
            "day": res.get("day"), "ok": res.get("ok"),
            "requested": res.get("requested"), "already_ready": res.get("already_ready"),
            "done": res.get("done"), "failed_count": res.get("failed_count"),
            "by_reason_count": res.get("by_reason_count") or {},
            # 每次重试的尝试记录（批次/耗时/结果/原因），直接读、不靠推断
            "attempts": res.get("attempts") or [],
            "error": res.get("error")}
    state.setdefault("min30_retry", []).append(item)
    if not res.get("ok"):
        codes = [str(x.get("code")) for x in (res.get("failed") or [])][:5]
        msg = (f"盘后30分钟补数（{slot}）仍有 {res.get('failed_count') or 0} 只未就绪"
               + (f"：{'、'.join(codes)}…" if codes else "")
               + (f"（{res.get('error')}）" if res.get("error") else ""))
        logger.warning("chan scheduler %s", msg)
        _error_once({"boundary": slot, "error": msg, "reason_code": "min30_unready"})
    return item


def _min30_prewarm_slot(now: datetime) -> Optional[str]:
    """当前时刻是否命中盘中预热时点（14:15）。"""
    for h, m in MIN30_PREWARM_TIMES:
        if (now.hour, now.minute) == (h, m):
            return f"{h:02d}:{m:02d}"
    return None


def run_min30_prewarm(now: Optional[datetime] = None,
                      backfiller=None) -> Optional[Dict[str, Any]]:
    """盘中 14:15 预热：把候选池当日 1m 拉进分钟库并合成 30m。

    为什么要预热：14:30 是唯一建单边界，而 TQ 30m 盘中只到上一交易日，当日 30m
    只能靠「分钟库 1m 聚合」；分钟库此前只覆盖实盘会话订阅的标的，与缠论候选池
    交集很小 → 当日无根 → 无确认 → 一封单都出不来（2026-12-04 体检实证）。

    只补 30 分钟缓存与分钟库，不建单、不执行、不动日线；每天只跑一次。
    """
    now = now or _now()
    slot = _min30_prewarm_slot(now)
    if not slot:
        return None
    key = now.date().isoformat()
    if key in _min30_prewarm_done:
        return None
    _min30_prewarm_done.add(key)
    if backfiller is None:
        from .chan_universe_service import backfill_minutes as backfiller
    try:
        res = backfiller(day=key, retries=0) or {}
    except Exception as exc:  # noqa: BLE001 — 预热异常不能打死调度线程
        logger.exception("盘中30分钟预热异常 %s", slot)
        res = {"ok": False, "error": str(exc)}
    item = {"at": now.isoformat(timespec="seconds"), "slot": slot, "day": key,
            "ok": res.get("ok"), "requested": res.get("requested"),
            "already_ready": res.get("already_ready"), "done": res.get("done"),
            "failed_count": res.get("failed_count"),
            # 扩面结果：本批从 7709 直连拉进分钟库的标的数/根数
            "minute_pull": res.get("minute_pull"),
            "by_reason_count": res.get("by_reason_count") or {},
            "error": res.get("error")}
    state.setdefault("min30_prewarm", []).append(item)
    if not res.get("ok") and res.get("failed_count"):
        logger.warning("chan scheduler 盘中预热（%s）仍有 %s 只 30 分钟未就绪",
                       slot, res.get("failed_count"))
    return item


def _run_once(now: datetime, boundary: Optional[str] = None,
              session_factory=None) -> Tuple[Dict[str, Any], bool]:
    """跑一轮并返回 (输出, 判定数据是否就绪)。异常不抛出（调度线程不能死）。"""
    try:
        out = run_boundary(now, session_factory=session_factory, boundary=boundary)
    except Exception as exc:  # noqa: BLE001
        logger.exception("chan scheduler 轮次异常 %s", now.isoformat(timespec="seconds"))
        return {"ok": False, "error": str(exc)}, False
    return out, bool((out.get("refresh") or {}).get("ok")) and bool(out.get("bar_ready", True))


def _tick(now: Optional[datetime] = None, session_factory=None) -> Optional[Dict[str, Any]]:
    """单次轮询决策：30 分钟根收盘 → 14:30 补跑（整点被跳过）→ 窗口内重试。

    「不漏窗口」的三条路径（14:30 是唯一买入建单边界，错过就没有下一次）：
      1. 整点命中：正常跑一轮；若刷新失败/异常 → 记为待重试；
      2. 整点轮次被跳过（线程忙、进程 14:3x 才启动）→ 窗口内补跑一次；
      3. 待重试且仍在窗口内 → 每轮轮询重试，直到成功或用尽窗口预算。
    最晚启动时刻 ``_BUY_RETRY_UNTIL``(14:48)，之后不再启动并显式记一条「当日放弃」。
    """
    global _last_boundary_key, _pending_buy_key
    now = now or _now()
    _reset_day_if_needed(now)
    if not _is_trading_day(now.date()):
        return None

    day = now.date().isoformat()
    buy_key = f"{day}|14:30"

    # 盘后 15:20 / 20:30 幂等补 30 分钟（只在未就绪时取数；不参与建单判定）
    if _min30_retry_slot(now):
        run_min30_retry(now)
    # 盘中 14:15 预热（扩面 + 合成当日 30m），必须在 14:30 建单边界之前完成
    if _min30_prewarm_slot(now):
        run_min30_prewarm(now)

    b = _boundary_of(now)
    key = f"{day}|{b}" if b else None

    if b and key != _last_boundary_key:
        _last_boundary_key = key
        out, ready = _run_once(now, session_factory=session_factory)
        if b == "14:30" and not ready:
            if _buy_retry_allowed(now):
                _pending_buy_key = buy_key
                _error_once({"boundary": "14:30",
                             "error": "14:30 轮次数据/判定未完成（刷新失败或异常），"
                                      "窗口内自动重试"})
            else:
                _error_once({"boundary": "14:30",
                             "error": "14:30 轮次失败且已过补跑时限（14:48），"
                                      "当日不再自动建单，需人工处理"})
        return out

    # 窗口外：不再补跑/重试；若还挂着待重试 → 显式收敛为「当日放弃」
    if not _in_buy_window(now):
        if _pending_buy_key == buy_key:
            _pending_buy_key = None
            _error_once({"boundary": "14:30",
                         "error": "14:30-14:50 买入窗口已过，本次未完成建单/挂单，"
                                  "当日放弃（不自动顺延次日）"})
        return None

    # 14:30 待重试（上一轮刷新失败/异常）
    if _pending_buy_key == buy_key:
        if not _buy_retry_allowed(now):
            _pending_buy_key = None
            _error_once({"boundary": "14:30",
                         "error": "已到补跑时限（14:48），14:30 轮次仍未完成，"
                                  "当日放弃，需人工处理"})
            return None
        out, ready = _run_once(now, boundary="14:30", session_factory=session_factory)
        if ready:
            _pending_buy_key = None
        return out

    # 整点轮次被跳过（线程忙 / 进程 14:3x 才启动）→ 窗口内补跑一次
    if (_last_boundary_key != buy_key
            and "14:30" not in (state.get("boundaries_done") or [])
            and _buy_retry_allowed(now)):
        _last_boundary_key = buy_key
        out, ready = _run_once(now, boundary="14:30", session_factory=session_factory)
        if not ready:
            _pending_buy_key = buy_key
        return out
    return None


def _loop() -> None:
    while not _stop.is_set():
        try:
            if enabled():
                _tick()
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


def _buy_window_status(now: datetime) -> Dict[str, Any]:
    """14:50 窗口收口的对外可见状态（数据源在 chan_order_worker.sweep_buy_window）。"""
    try:
        from .chan_order_worker import window_state
        st = window_state() or {}
    except Exception:  # noqa: BLE001  守护未启动也要能展示
        st = {}
    if st.get("state") == "closed":
        state = "closed"
    elif _in_buy_window(now):
        state = "open"
    else:
        state = "outside"
    return {
        "window": "14:30-14:50", "state": state,
        "state_text": {"open": "窗口内（可建单/执行）",
                       "closed": "已收口（14:50 后不再建单/追价）",
                       "outside": "窗口外"}.get(state, state),
        "at": st.get("at"), "day": st.get("day"),
        "n_canceled": st.get("n_canceled") or 0,
        "n_frozen": st.get("n_frozen") or 0,
        "n_closed_inflight": st.get("n_closed_inflight") or 0,
        "rule": "14:50 起未提交买单作废、在途不再追价、收盘冻结为「窗口外待次日处理」",
    }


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
                   "intraday_volume_shadow": volume_shadow_cfg(),
                   "confirm_mode": confirm_mode_cfg(),
                   "bar_closes": [f"{h:02d}:{m:02d}" for h, m in BAR_CLOSES],
                   "min30_retry_times": [f"{h:02d}:{m:02d}"
                                         for h, m in MIN30_RETRY_TIMES]},
        "today": {k: state.get(k) for k in
                  ("candidates", "candidates_error", "boundaries_done",
                   "triggers", "sheets_created", "tp_created", "forming_alerts",
                   "auto_executed", "auto_errors", "errors", "last_run",
                   "blocked_candidates", "volume_shadow",
                   "refresh", "min30_retry", "min30_prewarm", "min30_pull")},
        # 14:30 轮次是否还挂在窗口内重试（"YYYY-MM-DD|14:30"）；None=无待重试
        "pending_buy_retry": _pending_buy_key,
        # 14:50 窗口收口可见状态（未提交作废 / 在途冻结 / 收盘冻结）
        "buy_window": _buy_window_status(now),
        "next_bar_close": next(
            (f"{h:02d}:{m:02d}" for h, m in BAR_CLOSES
             if (now.hour, now.minute) < (h, m)),
            None),
    }
