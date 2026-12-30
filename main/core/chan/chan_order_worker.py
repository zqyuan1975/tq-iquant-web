"""缠论命令单订单生命周期守护（2026-11-27）——session 0 的轻量主链语义复用。

承接 ``execute_sheet`` 提交后的订单生命周期（此前 chan 线只有薄状态机，
提交后停在 submitted 等人工回执）：
  1. 柜台状态查询（四引擎统一 /orders 形状：order_ref/instrument/direction/
     volume/filled_volume/price/status）→ 成交自动回填（含 THS file 模式的
     execution_receipts 即时 rejected 消费）
  2. 超时撤单（chan.order_timeout_seconds，默认 180s，与主链同默认）
  3. 追价重下（±1 tick，chan.requote_max_attempts 次，与主链 requote 语义一致）

状态码与主链状态机逐字同义（core/engine/live/order_machine.py）：
  48未报 49待报 50已报 51已报待撤 52部成待撤 53部撤(终态·可带部分成交)
  54全撤(终态) 55部成(在途) 56全成(终态) 57废单(终态) 255未知

chan 线刻意简化（安全优先，宁可漏不重复）：
  - 部分成交后撤单 → 回填已成交部分止盈止损台账，**余量不自动追价**（人工核对）
  - 柜台查无此单且已超时 → 收敛 canceled 留审计（不追价，防重复报单）
  - 追价只在「零成交 + 撤单收敛」后进行，次数耗尽 → canceled 留人工

红线不变：不碰主链表；绝不调用 dispatcher.close()（保护主链 TQ 订阅）。
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Optional

from core.config import load_config
from core.db import SessionLocal
from core.engine.event import OrderEvent, SignalType, TradeType
from core.engine.market_rules import tick_size
from .chan_broker import make_dispatcher

from . import chan_audit
from .chan_execution_service import ALLOWED_ENGINES

logger = logging.getLogger("core.chan.chan_order_worker")

# 委托状态码（与主链状态机同义）
ST_FILLED = 56
ST_PARTIAL_CANCELED = 53          # 部成后撤（终态，可带部分成交）
ST_CANCELED = 54                  # 全撤（终态，零成交）
ST_REJECTED = 57                  # 废单（终态）
ST_ACTIVE = (48, 49, 50, 51, 52, 55, 255)

_DISPATCHERS: Dict[tuple, Any] = {}
_DISPATCHERS_LOCK = threading.Lock()
_START_LOCK = threading.Lock()
_thread: Optional[threading.Thread] = None
_stop = threading.Event()


def _chan_cfg() -> dict:
    try:
        return (load_config() or {}).get("chan") or {}
    except Exception:  # noqa: BLE001
        return {}


def order_timeout_seconds() -> int:
    try:
        return max(30, int(_chan_cfg().get("order_timeout_seconds") or 180))
    except (TypeError, ValueError):
        return 180


def requote_max_attempts() -> int:
    """追价次数上限：优先取成交价口径 chan.live_fill.requote_max_attempts（默认 2），
    未配置时回退旧键 chan.requote_max_attempts，保证两种写法都能生效。"""
    try:
        from .chan_fill_price import config as _fill_cfg
        if _fill_cfg().get("requote_max_attempts") is not None:
            return max(0, int(_fill_cfg()["requote_max_attempts"]))
    except Exception:  # noqa: BLE001
        pass
    try:
        return max(0, int(_chan_cfg().get("requote_max_attempts") or 2))
    except (TypeError, ValueError):
        return 2


def _hm(text, default: tuple) -> tuple:
    try:
        parts = str(text or "").split(":")
        return (int(parts[0]), int(parts[1]))
    except (ValueError, IndexError, TypeError):
        return default


def give_up_hm() -> tuple:
    """放弃时点（chan.live_fill.give_up_at，默认 14:50）——只作放弃，不作定价。"""
    try:
        from .chan_fill_price import config as _fill_cfg
        return _hm(_fill_cfg().get("give_up_at"), (14, 50))
    except Exception:  # noqa: BLE001
        return (14, 50)


def _give_up_due(now_sh: datetime, snap: Dict[str, Any], r) -> bool:
    """该单是否已到「14:50 未成交撤单」时点（仅当日单；已撤过不再重复）。"""
    if not isinstance(snap, dict) or snap.get("give_up_canceled"):
        return False
    try:
        if str(r.trade_date) != now_sh.date().isoformat():
            return False
    except Exception:  # noqa: BLE001
        return False
    return (now_sh.hour, now_sh.minute) >= give_up_hm()


def _now_sh(now: Optional[datetime] = None) -> datetime:
    """当前上海时间；传入注入时间（UTC）时按其换算，保证可测、可回放。

    process_sheet 的时间参数是 UTC（与库内 submitted_at 同口径），而 14:50
    放弃时点按上海时钟判定；若这里无视注入值直接读墙钟，单测与回放会在
    14:50 之后全部走「撤单」分支，且同一用例的结果随运行时刻漂移。
    """
    if now is not None:
        return now + timedelta(hours=8)
    from .chan_scheduler import _now as _chan_now
    return _chan_now()


def poll_seconds() -> int:
    try:
        return max(2, int(_chan_cfg().get("order_poll_seconds") or 5))
    except (TypeError, ValueError):
        return 5


def dispatcher_for(eng: str, mode: str):
    """按 (引擎, 模式) 缓存 dispatcher——构造失败抛原异常，调用方跳过本轮。"""
    key = (eng, mode)
    with _DISPATCHERS_LOCK:
        d = _DISPATCHERS.get(key)
        if d is None:
            d = make_dispatcher(eng, mode=mode, session_id=0)
            _DISPATCHERS[key] = d
        return d


def _match_row(rows: Optional[list], r, qty_expected: int = 0) -> Optional[dict]:
    """/orders 行匹配。

    精确：order_ref 相等（桥通道认领键）。
    Legacy（TDX 无备注列）：code + 方向 + 数量一致，排除 ``insert_fabricated``
    补记行（与主链同一纪律——防同形态遗留单/手工单误绑）。
    """
    code6 = str(r.code)[:6]
    want_dir = 48 if str(r.signal_type or "").upper() in ("OPEN", "ADD") else 49
    ref = str(r.order_ref or "").strip()
    if ref:
        for row in rows or []:
            if str(row.get("order_ref") or "").strip() == ref:
                return row
        # 已有桥通道认领键时，查无此单就是未匹配；不得退化为同代码/方向/
        # 数量的模糊匹配，否则会把遗留单或手工单误认为本单。
        return None
    for row in rows or []:
        if row.get("insert_fabricated"):
            continue
        if (str(row.get("instrument") or "") == code6
                and int(row.get("direction") or 0) == want_dir
                and (qty_expected <= 0
                     or int(row.get("volume") or 0) == qty_expected)):
            return row
    return None


def _deals_avg_price(dispatcher, r, fallback: float) -> float:
    """/deals 按 order_ref 聚合均价；取不到回退委托价（fail-safe，不反推 0 价）。

    **无委托号时直接回退委托价**（2026-12-10 审计）：``query_deals()`` 不带参
    返回的是**当日全账户**成交，legacy 通达信（无备注列）单子如果拿它算均价，
    会把其它标的、其它单子的成交混进本单成本价，再经 ``fill_sheet`` 写进持仓
    成本 → 止盈止损/绩效全被污染。宁可用委托价近似，也不能混算。
    """
    ref = str(r.order_ref or "").strip()
    if not ref:
        return fallback
    try:
        deals = dispatcher.query_deals(ref)
    except Exception:  # noqa: BLE001
        return fallback
    total_qty, total_amt = 0, 0.0
    for d in deals or []:
        # dispatcher 可能忽略查询参数并返回全账户成交；本地再按委托号过滤，
        # 缺少委托号的行也无法证明属于本单，一律不纳入成本价。
        deal_ref = str(d.get("order_ref") or d.get("order_id") or "").strip()
        if deal_ref != ref:
            continue
        try:
            q = int(d.get("volume") or d.get("traded_volume") or 0)
            p = float(d.get("price") or d.get("fill_price") or 0)
        except (TypeError, ValueError):
            continue
        if q > 0 and p > 0:
            total_qty += q
            total_amt += p * q
    if total_qty > 0:
        return total_amt / total_qty
    return fallback


def _append_note(r, msg: str) -> None:
    r.note = f"{msg}｜{r.note}" if r.note else msg


#: 真单守护允许动柜台的时段（09:25-11:35 / 12:55-15:05）；其余时间只留备注。
_SESSION_WINDOWS = (((9, 25), (11, 35)), ((12, 55), (15, 5)))

#: v1.2 买入窗口收口时刻（14:50）与收盘冻结时刻（15:00 之后、会话外）
_WINDOW_CLOSE = (14, 50)
_FREEZE_AFTER = (15, 0)

#: 窗口收口状态（调度脉搏/监控页读它，说明「现在是否还有跨窗口单」）
_WINDOW_STATE: Dict[str, Any] = {
    "day": None, "at": None, "state": "open",
    "n_canceled": 0, "n_frozen": 0, "n_closed_inflight": 0,
    "canceled": [], "frozen": [], "closed_inflight": [],
}


def window_state() -> Dict[str, Any]:
    """只读：14:50 窗口收口的最近一轮状态（供调度脉搏展示）。"""
    return dict(_WINDOW_STATE)


def in_live_session(now: Optional[datetime] = None) -> bool:
    """真单守护现在能否核对柜台（交易日 + 交易时段）。

    进程重启后 submitted 单靠 ``_cycle`` 重新接管（回填/撤单/追价）。非交易时段
    不建 dispatcher、不碰柜台，避免半夜抢占 TQ/终端；只留一条可读备注。
    """
    from .chan_scheduler import _is_trading_day, _now as _chan_now
    sh = now or _chan_now()
    if not _is_trading_day(sh.date()):
        return False
    hm = (sh.hour, sh.minute)
    return any(lo <= hm < hi for lo, hi in _SESSION_WINDOWS)


def _audit(db, r, action: str, reason: str, detail: Optional[Dict[str, Any]] = None) -> None:
    """窗口收口/不可成交类留痕（与业务变更同事务提交；失败不阻断守护）。"""
    try:
        from . import chan_audit
        chan_audit.record(
            db, action=action, target_type=chan_audit.TARGET_SHEET, target_id=int(r.id),
            label=f"{r.code} {r.signal_name} {r.signal_type}",
            operator="chan_order_worker", reason=reason, detail=detail)
    except Exception:  # noqa: BLE001  审计失败不得影响状态收口
        logger.warning("chan worker 审计写入失败 sheet#%s action=%s", getattr(r, "id", "?"), action)


def _tradability_of(r) -> Dict[str, Any]:
    """当日可成交性（停牌/一字涨跌停）；读缓存失败一律按「未判定」放行到其它闸。"""
    try:
        from .chan_data_service import tradability
        return tradability(str(r.code), str(r.trade_date), getattr(r, "name", None))
    except Exception:  # noqa: BLE001
        return {"known": False, "tradable": True, "kind": "unknown", "reason": ""}


def _blacklist_block_of(r) -> Optional[Dict[str, Any]]:
    """买方单的人工利空阻断（追价 / 重推 / 待发送三条自动动作前都读同一份名单）。

    卖出/减仓永不拦（止损止盈无条件执行）；名单读取失败按「未命中」放行，
    但调用方必须留 warning（不静默）。
    """
    if str(getattr(r, "signal_type", "") or "").upper() not in ("OPEN", "ADD"):
        return None
    try:
        from .chan_blacklist_service import is_blocked
        return is_blocked(str(r.code or ""), str(r.trade_date or "")[:10] or None)
    except Exception as exc:  # noqa: BLE001
        logger.warning("chan worker 读取利空名单失败 sheet#%s: %s",
                       getattr(r, "id", "?"), exc)
        return None


def sweep_buy_window(db, now: Optional[datetime] = None) -> Dict[str, Any]:
    """14:50 窗口收口 + 收盘冻结 + 当日不可成交标记（幂等，每轮守护都跑）。

    口径（2026-12-01 用户指定，安全优先）：
      - 14:50 起：当日 OPEN/ADD 的 **draft/approved → canceled**（还没出过门，
        作废零风险），note/审计写「未提交买单作废，需次日重评」；
      - 14:50 起：仍在途（submitted）的买单 → 在 snapshot 打 ``window_closed``
        标记 + note，**不再追价**（柜台事实照旧回填/超时撤单，不漏成交）；
      - 收盘后（15:00 之后且已不在交易时段）：仍在途的买单 → 状态 ``frozen``
        （「窗口外待次日处理」），不再自动动作，留给人工次日核对；
      - 当日停牌 / 一字涨跌停：在 snapshot 打 ``not_tradable`` 标记，追价分支
        据此收敛 canceled（不进追价循环），原因写 note/审计。
    """
    from core.models import ChanOrderSheet
    from .chan_scheduler import _is_trading_day, _now as _chan_now

    now = now or _chan_now()
    day = now.date()
    hm = (now.hour, now.minute)
    out: Dict[str, Any] = {"day": str(day), "at": now.isoformat(timespec="seconds"),
                           "state": "open", "n_canceled": 0, "n_frozen": 0,
                           "n_closed_inflight": 0, "canceled": [], "frozen": [],
                           "closed_inflight": []}
    try:
        trading = _is_trading_day(day)
    except Exception:  # noqa: BLE001
        trading = False
    if not trading or hm < _WINDOW_CLOSE:
        _WINDOW_STATE.update(out)
        return out
    out["state"] = "closed"
    rows = (db.query(ChanOrderSheet)
            .filter(ChanOrderSheet.trade_date == day)
            .filter(ChanOrderSheet.signal_type.in_(("OPEN", "ADD"))).all())
    closing = now >= now.replace(hour=15, minute=0, second=0, microsecond=0)
    session = in_live_session(now)
    for r in rows:
        st = str(r.status or "")
        try:
            snap = json.loads(r.snapshot) if r.snapshot else {}
        except (ValueError, TypeError):
            snap = {}
        if st in ("draft", "approved"):
            if _transition(db, r, "canceled"):
                _append_note(r, "14:50 买入窗口收口：未提交的买单作废（未挂单、无柜台影响），"
                                "需次日重评（不自动顺延）")
                _audit(db, r, "buy_window_cancel",
                       "14:50 窗口收口：未提交买单作废", {"status": st})
                db.commit()
                out["canceled"].append(r.id)
            continue
        if st != "submitted":
            continue
        changed = False
        if not snap.get("window_closed"):
            snap["window_closed"] = True
            r.snapshot = json.dumps(snap, ensure_ascii=False)
            _append_note(r, "14:50 买入窗口收口：在途买单不再追价；收盘后冻结为"
                            "「窗口外待次日处理」，柜台委托次日人工核对")
            _audit(db, r, "buy_window_freeze",
                   "14:50 窗口收口：在途买单停止追价", {"phase": "closed"})
            changed = True
            out["closed_inflight"].append(r.id)
        trad = _tradability_of(r)
        if trad.get("known") and not trad.get("tradable"):
            if snap.get("not_tradable") != trad.get("reason"):
                snap["not_tradable"] = trad.get("reason")
                r.snapshot = json.dumps(snap, ensure_ascii=False)
                _append_note(r, "当日不可成交：%s" % (trad.get("reason") or trad.get("kind")))
                _audit(db, r, "tradability_block",
                       "当日不可成交：%s" % (trad.get("reason") or ""),
                       {"kind": trad.get("kind")})
                changed = True
        elif snap.get("not_tradable"):
            snap.pop("not_tradable", None)
            r.snapshot = json.dumps(snap, ensure_ascii=False)
            changed = True
        if changed:
            db.commit()
        if closing and not session and not snap.get("window_closed_frozen"):
            if _transition(db, r, "frozen"):
                snap["window_closed_frozen"] = True
                r.snapshot = json.dumps(snap, ensure_ascii=False)
                _append_note(r, "收盘仍为在途：冻结为「窗口外待次日处理」"
                                "（不再追价、不自动顺延），次日开盘人工核对柜台委托")
                _audit(db, r, "buy_window_freeze",
                       "收盘冻结：窗口外待次日处理", {"phase": "frozen"})
                db.commit()
                out["frozen"].append(r.id)
    out["n_canceled"] = len(out["canceled"])
    out["n_frozen"] = len(out["frozen"])
    out["n_closed_inflight"] = len(out["closed_inflight"])
    _WINDOW_STATE.update(out)
    return out


def _place(dispatcher, order: OrderEvent, limit: bool):
    """仅当桥 /ping 明确声明 limit 且本单要限价时传 price_type="limit"。

    2026-12-30 双桥契约：QMT 声明 opponent/limit/market_best5，掘金仅 limit；
    两者都不支持 market，无价/追价不显式传价型，按桥缺省处理。
    tdx/ths 的 place_order(order) 不接受该参数。
    """
    st = getattr(dispatcher, "supports_price_type", None)
    supports = False
    if st is not None:
        try:
            supports = bool(st("limit"))
        except Exception:  # noqa: BLE001
            supports = False
    if supports and limit:
        return dispatcher.place_order(order, price_type="limit")
    return dispatcher.place_order(order)


def process_sheet(db, r, dispatcher, now: Optional[datetime] = None) -> str:
    """单个 submitted 单的生命周期推进，返回动作（waiting/backfill/requote/...）。

    纯函数化便于单测：dispatcher 由调用方注入（真实/桩），时间由 ``now`` 注入。
    """
    from core.models import ChanOrderSheet
    from .chan_holdings_service import fill_sheet

    now = now or datetime.utcnow()
    try:
        snap = json.loads(r.snapshot) if r.snapshot else {}
    except (ValueError, TypeError):
        snap = {}
    qty_expected = int(snap.get("quantity") or 0)
    is_buy = str(r.signal_type or "").upper() in ("OPEN", "ADD")

    # ---- THS file_builtin：执行器回执即时消费（rejected 不等超时） ----
    receipts_fn = getattr(dispatcher, "execution_receipts", None)
    if receipts_fn is not None:
        try:
            for rec in receipts_fn() or []:
                if str(rec.get("order_id") or "") != str(r.order_ref or ""):
                    continue
                if rec.get("status") == "rejected":
                    if not _transition(db, r, "rejected"):
                        break
                    _append_note(r, f"执行器拒单：{rec.get('error') or '详见执行器日志'}")
                    return "rejected"
                if rec.get("status") == "accepted" and rec.get("ref"):
                    r.broker_order_id = str(rec.get("ref"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("chan worker 读取 THS 执行回执失败 sheet#%s: %s", r.id, exc)

    # ---- 柜台委托查询 ----
    rows = dispatcher.query_orders()
    row = _match_row(rows, r, qty_expected)
    submitted_at = r.submitted_at or now
    age = (now - submitted_at).total_seconds()
    timeout = order_timeout_seconds()

    if row is None:
        if age > timeout:
            if _transition(db, r, "canceled"):
                _append_note(r, "柜台查无此单且已超时，守护收敛为 canceled（请人工核对，不自动追价）")
                return "canceled_unmatched"
        return "waiting"

    status = int(row.get("status") or 255)
    filled_vol = int(row.get("filled_volume") or row.get("traded_volume") or 0)
    order_px = float(row.get("price") or 0)

    if status == ST_FILLED:
        qty = min(filled_vol or qty_expected, qty_expected) or qty_expected
        px = _deals_avg_price(dispatcher, r, order_px)
        if px <= 0:
            px = order_px
        fr = fill_sheet(r.id, db, qty, px, r.broker_order_id)
        if fr.get("ok"):
            _append_note(r, "守护自动回填（柜台全成）")
            return "filled"
        return "waiting"

    if status in (ST_PARTIAL_CANCELED, ST_CANCELED):
        if filled_vol > 0:
            # 部成后撤：回填已成交部分；余量不自动追价（安全优先）
            px = _deals_avg_price(dispatcher, r, order_px)
            if px <= 0:
                px = order_px
            fr = fill_sheet(r.id, db, min(filled_vol, qty_expected), px, r.broker_order_id)
            if fr.get("ok"):
                _append_note(r, f"部成后撤：回填 {filled_vol} 股，余量 {qty_expected - filled_vol} 股未自动追价（人工核对）")
                return "filled_partial"
            return "waiting"
        return _requote_or_cancel(db, r, dispatcher, snap, now)

    if status == ST_REJECTED:
        if _transition(db, r, "rejected"):
            _append_note(r, "柜台废单（status=57）")
            return "rejected"
        return "waiting"

    # ---- 14:50 放弃时点：未成交撤单（不留次日）----
    # 口径（2026-12-01 定稿）：14:50 只作放弃时点、不作定价依据；当日单在此时点
    # 仍活跃就撤单，撤单受理后由下一轮 53/54 收敛为 canceled，余量不追价。
    if _give_up_due(_now_sh(now), snap, r):
        ref = str(r.order_ref or row.get("order_ref") or "")
        ok = False
        if ref:
            try:
                ok = bool(dispatcher.cancel_order(ref, str(r.code)[:6]))
            except Exception as exc:  # noqa: BLE001
                logger.warning("chan worker 14:50 撤单异常 sheet#%s: %s", r.id, exc)
                ok = False
        if ok:
            snap["give_up_canceled"] = True
            r.snapshot = json.dumps(snap, ensure_ascii=False)
            _append_note(r, "14:50 放弃时点：未成交撤单已受理（不留次日）")
            _audit(db, r, "fill_window_give_up", "14:50 未成交撤单",
                   {"order_ref": ref, "status": status})
            db.commit()
            return "give_up_cancel_sent"
        msg = "14:50 放弃时点：未成交撤单未受理（%s），下一轮重试" % (
            "缺委托号" if not ref else "柜台拒绝")
        if msg not in str(r.note or ""):
            _append_note(r, msg)
            _audit(db, r, "fill_window_give_up", msg,
                   {"order_ref": ref, "status": status})
            db.commit()
        return "give_up_cancel_retry"

    # ---- 在途（48/49/50/51/52/55）---- 超时 → 撤单，收敛后由下一轮处理
    if age > timeout:
        try:
            ok = bool(dispatcher.cancel_order(str(r.order_ref or ""), str(r.code)[:6]))
        except Exception as exc:  # noqa: BLE001
            logger.warning("chan worker 撤单异常 sheet#%s: %s", r.id, exc)
            ok = False
        if ok:
            _append_note(r, "超时撤单已受理，等待柜台收敛（53/54）")
            return "cancel_sent"
        _append_note(r, "超时撤单未受理，下一轮重试")
        return "cancel_retry"
    return "waiting"


def process_pending_send(db, r, dispatcher, now: Optional[datetime] = None) -> str:
    """「已填单、等人工点发送」单的推进（pending_send，2026-12-01）。

    - 行已消失 + 柜台有单 → 人工点过『发送』→ submitted（认领委托号）；
    - 行已消失 + 柜台无单 + 已过 14:50 → canceled（次日重评，不重推）；
    - 行仍在待发送 + 已过 14:50 → 撤掉残留行，撤成功才 canceled；撤不掉如实
      留原因并保持 pending_send（绝不静默当成功，也不留脏行）；
    - 其余时间只留一条可读备注（同因去重，不刷屏）。
    """
    now = now or _now_sh()
    try:
        snap = json.loads(r.snapshot) if r.snapshot else {}
    except (ValueError, TypeError):
        snap = {}
    popup = dict(snap.get("popup") or {})
    if not popup:
        msg = "待发送：命令单缺少弹窗明细（渠道/代码/价/量），需人工核对柜台"
        if msg not in str(r.note or ""):
            _append_note(r, msg)
            db.commit()
        return "popup_missing"
    sent_at = None
    raw = str(popup.get("sent_at") or "")
    if raw:
        try:
            sent_at = datetime.fromisoformat(raw)
        except ValueError:
            sent_at = None
    state = None
    fn = getattr(dispatcher, "pending_row_state_of", None)
    if callable(fn):
        try:
            state = fn(popup.get("code"), popup.get("direction"),
                       int(popup.get("volume") or 0),
                       float(popup.get("price") or 0), sent_at)
        except Exception as exc:  # noqa: BLE001
            logger.warning("chan worker 复核待发送行失败 sheet#%s: %s", r.id, exc)
            state = "unknown"
    give_up = _give_up_due(now, snap, r)

    # 人工利空阻断（2026-12-02）：仍在「交易信号」窗口等人工点『发送』的买单，
    # 命中名单即撤掉该行并收敛 canceled。已点过发送（柜台已有委托）不在此时拦，
    # 交给在途处置（正式报单前由 _execute_reserved 拦截，登记入口负责撤在途单）。
    hit = _blacklist_block_of(r)
    if hit is not None and state != "absent" and str(r.status) == "pending_send":
        cancel = getattr(dispatcher, "cancel_pending_popup", None)
        c_out = (cancel(popup) if callable(cancel)
                 else {"ok": False, "detail": "通道不支持撤待发送行"})
        msg = (f"人工利空阻断：撤掉待发送买单（{hit.get('reason')}；"
               f"撤行：{'成功' if c_out.get('ok') else (c_out.get('detail') or '失败')}）")
        if _transition(db, r, "canceled"):
            snap["popup_state"] = "canceled_blacklist"
            snap["blacklist_block"] = {"reason": hit.get("reason"),
                                       "until_date": hit.get("until_date")}
            r.snapshot = json.dumps(snap, ensure_ascii=False)
            _append_note(r, msg)
            _audit(db, r, chan_audit.ACTION_RISK_BLOCK, msg,
                   {"stage": "pending_send", "code": str(r.code),
                    "reason": hit.get("reason"),
                    "until_date": hit.get("until_date"),
                    "cancel_ok": bool(c_out.get("ok")),
                    "cancel_detail": c_out.get("detail")})
            db.commit()
            return "canceled_blacklist"
        return "waiting_blacklist"

    if state == "absent":
        find = getattr(dispatcher, "find_submitted_ref", None)
        ref = ""
        if callable(find):
            try:
                ref = str(find(popup) or "")
            except Exception:  # noqa: BLE001
                ref = ""
        if ref:
            if not _transition(db, r, "submitted"):
                return "waiting"
            r.order_ref = ref
            r.submitted_at = datetime.utcnow()
            snap["popup_state"] = "sent"
            r.snapshot = json.dumps(snap, ensure_ascii=False)
            _append_note(r, "人工已点『发送』，柜台委托已认领（%s）" % ref)
            _audit(db, r, "tdx_popup_sent", "人工已点发送，委托已认领",
                   {"order_ref": ref})
            db.commit()
            return "popup_sent"
        if give_up:
            if _transition(db, r, "canceled"):
                snap["popup_state"] = "canceled_row_absent"
                r.snapshot = json.dumps(snap, ensure_ascii=False)
                _append_note(r, "14:50 放弃时点：待发送行已消失且柜台无此单，"
                                "收敛 canceled（次日重评）")
                _audit(db, r, "fill_window_give_up",
                       "待发送行已消失且柜台无此单：收敛 canceled",
                       {"state": "absent"})
                db.commit()
                return "canceled_row_absent"
            return "waiting"
        msg = ("待发送：行已不在「交易信号」窗口且柜台无此单（可能在客户端被取消），"
               "14:50 前可在页面「重试发送」重新推送")
        if msg not in str(r.note or ""):
            _append_note(r, msg)
            db.commit()
        return "waiting_row_absent"

    if give_up:
        cancel = getattr(dispatcher, "cancel_pending_popup", None)
        out = (cancel(popup) if callable(cancel)
               else {"ok": False, "detail": "通道不支持撤待发送行"})
        if out.get("ok"):
            if _transition(db, r, "canceled"):
                snap["popup_state"] = "canceled_give_up"
                r.snapshot = json.dumps(snap, ensure_ascii=False)
                _append_note(r, "14:50 放弃时点：未点『发送』的待发送行已撤掉"
                                "（不留次日），次日重评")
                _audit(db, r, "tdx_popup_cancel",
                       "14:50 撤掉未发送的残留行", {"detail": out.get("detail")})
                db.commit()
                return "canceled_give_up"
            return "waiting"
        msg = ("14:50 放弃时点：撤掉待发送行失败（%s），请人工在客户端"
               "『取消』该行" % (out.get("detail") or "原因未知"))
        if msg not in str(r.note or ""):
            _append_note(r, msg)
            _audit(db, r, "tdx_popup_cancel", msg, {"detail": out.get("detail")})
            db.commit()
        return "cancel_failed_manual"

    if state == "pending":
        msg = ("待发送：行仍在「交易信号」窗口，等待人工点『发送』"
               "（14:50 前未发送会自动撤掉该行）")
        if msg not in str(r.note or ""):
            _append_note(r, msg)
            db.commit()
        return "waiting_manual_send"

    msg = "待发送：行状态不可判（窗口缺失/被遮挡/OCR 不可读），请人工核对客户端"
    if msg not in str(r.note or ""):
        _append_note(r, msg)
        db.commit()
    return "unknown"


def _transition(db, r, target: str) -> bool:
    """守护侧状态迁移（与 chan_execution_service.VALID_TRANSITIONS 同表）。"""
    from .chan_execution_service import VALID_TRANSITIONS

    if target not in VALID_TRANSITIONS.get(r.status, set()):
        return False
    r.status = target
    db.commit()
    return True


def _requote_or_cancel(db, r, dispatcher, snap: Dict[str, Any],
                       now: datetime) -> str:
    """零成交 + 撤单收敛：追价重下（±1 tick、次数上限）或收敛 canceled。"""
    from core.models import ChanOrderSheet

    is_buy = str(r.signal_type or "").upper() in ("OPEN", "ADD")

    # 人工利空阻断（2026-12-02）：追价/重下是自动链路里的「再次报单」，
    # 必须与建单/下单前读同一份名单；命中即收敛 canceled 并留痕。
    hit = _blacklist_block_of(r)
    if hit is not None:
        msg = (f"人工利空阻断：不再追价（{hit.get('reason')}；"
               f"有效期：{hit.get('until_date') or '手动解除'}）")
        if _transition(db, r, "canceled"):
            snap["blacklist_block"] = {"reason": hit.get("reason"),
                                       "until_date": hit.get("until_date")}
            r.snapshot = json.dumps(snap, ensure_ascii=False)
            _append_note(r, msg)
            _audit(db, r, chan_audit.ACTION_RISK_BLOCK, msg,
                   {"stage": "requote", "code": str(r.code),
                    "reason": hit.get("reason"),
                    "until_date": hit.get("until_date")})
            db.commit()
            return "canceled_blacklist"
        return "waiting_blacklist"

    # 14:50 窗口收口（sweep_buy_window 打的标记）：禁止跨窗口继续追价。
    if is_buy and snap.get("window_closed"):
        if _transition(db, r, "canceled"):
            _append_note(r, "14:50 买入窗口收口：不再追价，收敛 canceled（需次日重评）")
            _audit(db, r, "buy_window_cancel", "窗口外追价被拒：收敛 canceled")
            db.commit()
            return "canceled_window_closed"
        return "waiting"

    # 当日不可成交（停牌 / 一字涨跌停）：不进追价循环，收敛并留原因。
    if snap.get("not_tradable"):
        if _transition(db, r, "canceled"):
            _append_note(r, "当日不可成交（%s）：不进追价循环，收敛 canceled，"
                            "次日重评（不重复报单）" % snap.get("not_tradable"))
            _audit(db, r, "tradability_block",
                   "当日不可成交：不追价，收敛 canceled")
            db.commit()
            return "canceled_untradable"
        return "waiting"

    attempts = int(r.requote_attempts or 0)
    max_attempts = requote_max_attempts()
    if attempts >= max_attempts:
        if _transition(db, r, "canceled"):
            _append_note(r, f"追价次数耗尽（{attempts}/{max_attempts}），人工核对")
            return "canceled_exhausted"
        return "waiting"

    try:
        qty = int(snap.get("quantity") or 0)
        # 追价基准必须用「上一笔实际挂出的价」（每次 ±1 tick 递进），而不是计划
        # 入场价：判定通过后是分钟级交易，行情一旦走过入场价，按入场价重挂只会
        # 原价反复报单、永远不成交。没有历史挂价才回退入场价。
        px0 = float(snap.get("last_order_price")
                    or snap.get("execution_price")
                    or (snap.get("discipline_computed") or {}).get("entry_price")
                    or snap.get("entry_price") or 0)
    except (TypeError, ValueError):
        qty, px0 = 0, 0.0
    if qty <= 0 or px0 <= 0:
        if _transition(db, r, "canceled"):
            _append_note(r, "缺委托数量/入场价，无法追价，人工核对")
            return "canceled_no_price"
        return "waiting"

    code6 = str(r.code)[:6]
    tick = float(tick_size(code6))
    new_px = round(px0 + (tick if is_buy else -tick), 3)
    order = OrderEvent(
        strategy_id=900001, portfolio_id=0, stock_code=str(r.code),
        trade_type=TradeType.BUY if is_buy else TradeType.SELL,
        signal_type=SignalType.OPEN if is_buy else SignalType.CLOSE,
        quantity=qty, price=Decimal(str(new_px)),
        bar_time=now, signal_name=str(r.signal_name or ""),
    )
    try:
        result = _place(dispatcher, order, limit=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("chan worker 追价下单异常 sheet#%s: %s", r.id, exc)
        result = None

    # 弹窗填单（2026-12-01）：追价重下同样只推到「交易信号」窗口，等人工点
    # 『发送』——不能按「已报出」继续算在途，否则会拿一个未发送行当委托去等成交。
    if str(getattr(dispatcher, "last_submit_state", "") or "") == "pending_send":
        popup = dict(getattr(dispatcher, "last_pending_detail", {}) or {})
        snap["popup"] = popup
        snap["popup_state"] = "pending_send"
        snap["requote"] = {"attempt": attempts + 1, "price": new_px}
        r.snapshot = json.dumps(snap, ensure_ascii=False)
        r.requote_attempts = attempts + 1
        r.order_ref = ""
        r.submitted_at = None
        if _transition(db, r, "pending_send"):
            _append_note(r, f"追价第 {attempts + 1} 次已推送待发送 @ {new_px}，"
                            f"请人工点『发送』")
            _audit(db, r, "tdx_popup_push", "追价重下推送待发送",
                   {"popup": popup, "price": new_px})
            db.commit()
            return "requote_pending_send"
        db.commit()
        return "waiting"

    r.requote_attempts = attempts + 1
    r.submitted_at = now
    # 记住本次挂价：下一次追价在它基础上再 ±1 tick（分钟级递进，不回到计划价）
    snap["last_order_price"] = new_px
    r.snapshot = json.dumps(snap, ensure_ascii=False)
    if result is not None:
        r.order_ref = str(result)
        _append_note(r, f"追价第 {attempts + 1} 次 @ {new_px}")
        db.commit()
        return "requote"
    if getattr(dispatcher, "last_enqueued_order_id", None):
        r.order_ref = str(dispatcher.last_enqueued_order_id)
        _append_note(r, f"追价第 {attempts + 1} 次已入队 @ {new_px}（file 模式）")
        db.commit()
        return "requote_enqueued"
    # 受理未确认：保持 submitted + 计数已 +1 + 超时基准重置，下一轮按柜台事实收敛
    _append_note(r, f"追价第 {attempts + 1} 次受理未确认 @ {new_px}，按柜台事实收敛")
    db.commit()
    return "requote_unconfirmed"


def _cycle() -> int:
    """扫描全部 submitted 单并推进；返回本轮处理的单数。"""
    from core.models import ChanOrderSheet

    db = SessionLocal()
    try:
        # 14:50 窗口收口 / 收盘冻结 / 当日不可成交标记（幂等；只改本线 DB 状态）
        try:
            sweep_buy_window(db)
        except Exception:  # noqa: BLE001  收口失败不得阻断在途单守护
            db.rollback()
            logger.exception("chan worker 窗口收口异常")
        sheets = (db.query(ChanOrderSheet)
                  .filter(ChanOrderSheet.status.in_(("submitted", "pending_send")))
                  .all())
        for r in sheets:
            eng = str(r.engine or "")
            if eng not in ALLOWED_ENGINES:
                continue
            try:
                snap = json.loads(r.snapshot) if r.snapshot else {}
            except (ValueError, TypeError):
                snap = {}
            mode = str(snap.get("execution_mode") or "live")
            # 账户切换闸（2026-12-01）：命令单提交时绑定的账户若已不是当前生效
            # 账户，就不能再拿当前账户的委托表去认领/撤单/追价——那会把 A 账户
            # 的单认到 B 账户的持仓上（跨账户串单）。只停自动动作，状态留给人工。
            expected = str(snap.get("account_key") or "")
            if expected:
                from .chan_broker import account_key
                current = account_key(eng, mode)
                if current and current != expected:
                    _append_note(
                        r, "账户已切换，停止自动回填/追价（提交时 %s，当前 %s），"
                           "请人工核对柜台委托" % (expected, current))
                    db.commit()
                    logger.warning("chan worker 跳过 sheet#%s：账户已切换 %s → %s",
                                   r.id, expected, current)
                    continue
            # 交易互斥（2026-11-30）：在途真单的追价/撤单同样要占鼠键桌面，先确认
            # 没有同档的平台实盘会话占着——有则本轮跳过（fail-closed：不点不键）。
            if mode.lower() == "live":
                # 非交易时段不动柜台（不建 dispatcher）：重启前提交的在途单留给
                # 下一交易时段接手，这里只补一条可读原因（不重复堆备注）。
                if not in_live_session():
                    if "非交易时段：在途单守护暂不核对柜台" not in str(r.note or ""):
                        _append_note(r, "非交易时段：在途单守护暂不核对柜台/不撤单追价，"
                                        "下一交易时段自动接手")
                        db.commit()
                    continue
                from core.services import trade_mutex
                tier = trade_mutex.tier_of(eng)
                busy = trade_mutex.live_session_conflict(db, tier, eng)
                if busy:
                    _append_note(r, "交易互斥拦截：" + str(busy.get("message") or ""))
                    db.commit()
                    logger.warning("chan worker 跳过 sheet#%s：%s",
                                   r.id, busy.get("message"))
                    continue
            try:
                d = dispatcher_for(eng, mode)
            except Exception as exc:  # noqa: BLE001
                logger.warning("chan worker dispatcher(%s/%s) 不可用：sheet#%s 跳过本轮（%s）",
                               eng, mode, r.id, exc)
                continue
            try:
                if str(r.status) == "pending_send":
                    # 弹窗填单：等人工点『发送』；认领 / 14:50 撤残留行都在这里收口
                    process_pending_send(db, r, d)
                else:
                    process_sheet(db, r, d)
                db.commit()
            except Exception:  # noqa: BLE001
                db.rollback()
                logger.exception("chan worker 推进 sheet#%s 失败", r.id)
        return len(sheets)
    finally:
        db.close()


def _loop() -> None:
    while not _stop.is_set():
        try:
            _cycle()
        except Exception:  # noqa: BLE001
            logger.exception("chan order worker 轮次异常")
        _stop.wait(poll_seconds())


def ensure_started() -> None:
    """惰性启动守护线程（daemon、幂等；跟随 Core 进程存活）。"""
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    with _START_LOCK:
        if _thread is not None and _thread.is_alive():
            return
        _stop.clear()
        _thread = threading.Thread(target=_loop, name="chan-order-worker", daemon=True)
        _thread.start()
        logger.info("chan order worker 已启动（poll=%ss timeout=%ss requote<=%s）",
                    poll_seconds(), order_timeout_seconds(), requote_max_attempts())


def shutdown() -> None:
    _stop.set()
