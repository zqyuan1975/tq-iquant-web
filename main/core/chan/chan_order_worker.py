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
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional

from core.config import load_config
from core.db import SessionLocal
from core.engine.event import OrderEvent, SignalType, TradeType
from core.engine.market_rules import tick_size
from core.services.live_service import make_dispatcher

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
    try:
        return max(0, int(_chan_cfg().get("requote_max_attempts") or 2))
    except (TypeError, ValueError):
        return 2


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
            d = make_dispatcher(ALLOWED_ENGINES[eng], mode=mode, session_id=0)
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
    """/deals 按 order_ref 聚合均价；取不到回退委托价（fail-safe，不反推 0 价）。"""
    try:
        deals = dispatcher.query_deals(r.order_ref) if r.order_ref else dispatcher.query_deals()
    except Exception:  # noqa: BLE001
        return fallback
    total_qty, total_amt = 0, 0.0
    for d in deals or []:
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


def _place(dispatcher, order: OrderEvent, limit: bool):
    """桥通道支持 price_type 时显式传参；tdx/ths 的 place_order(order) 不接受该参数。"""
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

    attempts = int(r.requote_attempts or 0)
    max_attempts = requote_max_attempts()
    if attempts >= max_attempts:
        if _transition(db, r, "canceled"):
            _append_note(r, f"追价次数耗尽（{attempts}/{max_attempts}），人工核对")
            return "canceled_exhausted"
        return "waiting"

    try:
        qty = int(snap.get("quantity") or 0)
        px0 = float((snap.get("discipline_computed") or {}).get("entry_price")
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
    is_buy = str(r.signal_type or "").upper() in ("OPEN", "ADD")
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

    r.requote_attempts = attempts + 1
    r.submitted_at = now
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
        sheets = (db.query(ChanOrderSheet)
                  .filter(ChanOrderSheet.status == "submitted").all())
        for r in sheets:
            eng = str(r.engine or "")
            if eng not in ALLOWED_ENGINES:
                continue
            try:
                snap = json.loads(r.snapshot) if r.snapshot else {}
            except (ValueError, TypeError):
                snap = {}
            mode = str(snap.get("execution_mode") or "live")
            # 交易互斥（2026-11-30）：在途真单的追价/撤单同样要占鼠键桌面，先确认
            # 没有同档的平台实盘会话占着——有则本轮跳过（fail-closed：不点不键）。
            if mode.lower() == "live":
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
