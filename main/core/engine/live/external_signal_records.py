"""外部信号单台账读写（live_external_signal_slots + live_external_signals）。

分阶段去重口径（2026-11-30 替换「同代码同日同方向只认第一条」）：

- 槽键 = 会话 + 代码 + 交易日 + 方向 + 周期/公式；
- 执行前（尚未注入/落单）：同一槽每次触发都更新末次时间/最新价并累加次数，
  首次时间保留不动（以最新一条为准）；
- 一旦注入：槽状态置 injected，后续同槽触发只留档（superseded），累计
  superseded_count；新价与注入价偏离超过调用方给的阈值时只告警一次；
- 方向不同不合并；
- 日线及以上保留 last_time 供 15:06 收盘复核（reconfirmed/disappeared/
  unverified），复核只写台账与事件，绝不撤单。

台账是**只读观测**：任何读写失败都不得影响交易链路——调用方已用 try/except
包住，本模块自身也尽量短小、不做业务判断。
"""
import logging
from datetime import date, datetime
from decimal import Decimal
from typing import Dict, List, Optional, Sequence, Set, Tuple

from sqlalchemy import and_
from sqlalchemy.exc import SQLAlchemyError

from ...models import (
    LiveDecisionEvent, LiveExternalSignal, LiveExternalSignalSlot,
)
from ...models.live_external_signal import (
    SLOT_INJECTED, STATUS_ALERT_ONLY, STATUS_INJECTED,
)

logger = logging.getLogger(__name__)


def _as_decimal(value):
    try:
        if value is None or isinstance(value, Decimal):
            return value
        return Decimal(str(value))
    except Exception:  # noqa: BLE001 — 展示字段容错
        return None


def touch_slot(
    db_factory,
    session_id: int,
    *,
    symbol: str,
    trade_date: date,
    direction: str,
    formula_name: str,
    period: str,
    signal_time: datetime,
    price,
    count_trigger: bool = True,
    strategy_id: Optional[int] = None,
    slot_strategy_id: Optional[int] = None,
) -> Optional[Dict]:
    """获取/创建信号槽并累加本次触发；返回槽状态快照（失败返回 None）。

    执行前每次触发：trigger_count+1、last_time=本次、latest_price=本次；
    first_time 保持首次不变。已注入的槽：superseded_count+1，其余不变。
    ``count_trigger=False``（同一行被重复读取）只取快照，不改变任何计数。

    分槽第 1+2 步（2026-12-25）：
    - ``slot_strategy_id``：新槽行落库的归属策略（同组多策略共槽时为 None）。
      只写不读——判重仍按旧键（会话+代码+交易日+方向+公式/周期）。
    - ``strategy_id``：**读键**（第三步按策略分槽用）。默认 None = 只用旧键，
      查询与改动前逐字一致；第三步开关打开后才追加 ``strategy_id`` 过滤。
    """
    db = db_factory()
    try:
        q = db.query(LiveExternalSignalSlot).filter(
            LiveExternalSignalSlot.live_session_id == session_id,
            LiveExternalSignalSlot.code == symbol,
            LiveExternalSignalSlot.trade_date == trade_date,
            LiveExternalSignalSlot.direction == direction,
            LiveExternalSignalSlot.formula_name == formula_name,
            LiveExternalSignalSlot.period == period,
        )
        if strategy_id is not None:
            # 第三步启用后才走到这里（开关默认关闭 → strategy_id 恒为 None）
            q = q.filter(LiveExternalSignalSlot.strategy_id == int(strategy_id))
        slot = q.first()
        dec_price = _as_decimal(price)
        if slot is None:
            slot = LiveExternalSignalSlot(
                live_session_id=session_id, code=symbol,
                trade_date=trade_date, direction=direction,
                formula_name=formula_name, period=period,
                strategy_id=(None if slot_strategy_id is None
                             else int(slot_strategy_id)),
                first_time=signal_time, last_time=signal_time,
                trigger_count=1, latest_price=dec_price,
                status="pending", superseded_count=0, drift_alerted=False,
            )
            db.add(slot)
            db.flush()
        else:
            if count_trigger:
                if signal_time and (slot.last_time is None
                                    or signal_time > slot.last_time):
                    slot.last_time = signal_time
                slot.trigger_count = int(slot.trigger_count or 0) + 1
                if dec_price is not None:
                    slot.latest_price = dec_price
                if slot.status == SLOT_INJECTED:
                    slot.superseded_count = int(slot.superseded_count or 0) + 1
        db.commit()
        return {
            "id": slot.id, "status": slot.status,
            "reason": slot.status_reason,
            "injected_price": slot.injected_price,
            "drift_alerted": bool(slot.drift_alerted),
            "trigger_count": slot.trigger_count,
            "first_time": slot.first_time, "last_time": slot.last_time,
            "latest_price": slot.latest_price,
        }
    except SQLAlchemyError:
        db.rollback()
        logger.warning(
            "外部信号槽写入失败（不影响交易）：session=%s %s %s %s",
            session_id, symbol, direction, formula_name, exc_info=True)
        return None
    finally:
        db.close()


def mark_slot_injected(
    db_factory, slot_id: int, price, injected_at: datetime,
    reason: Optional[str] = None,
) -> None:
    """槽注入成功后置 injected 并记注入价/时间（后续同槽只留档）。"""
    if not slot_id:
        return
    db = db_factory()
    try:
        slot = db.get(LiveExternalSignalSlot, int(slot_id))
        if slot is None:
            return
        slot.status = SLOT_INJECTED
        slot.status_reason = (reason or "")[:500] or None
        slot.injected_at = injected_at
        slot.injected_price = _as_decimal(price)
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        logger.warning("外部信号槽状态写入失败（不影响交易）", exc_info=True)
    finally:
        db.close()


def mark_slot_status(
    db_factory, slot_id: int, status: str, reason: Optional[str] = None
) -> None:
    """未注入槽的状态/原因更新（pending / alert_only 等）。"""
    if not slot_id:
        return
    db = db_factory()
    try:
        slot = db.get(LiveExternalSignalSlot, int(slot_id))
        if slot is None:
            return
        slot.status = status
        slot.status_reason = (reason or "")[:500] or None
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        logger.warning("外部信号槽状态写入失败（不影响交易）", exc_info=True)
    finally:
        db.close()


def claim_drift_alert(db_factory, slot_id: int, new_price) -> bool:
    """已注入槽的价格漂移告警「只发一次」：返回 True 表示本次应发告警。

    用 conditional UPDATE 抢占（drift_alerted 0→1），并发/重复轮次只会有一次
    返回 True；写失败返回 False（宁可不发，也不重复刷屏）。
    """
    if not slot_id:
        return False
    db = db_factory()
    try:
        updated = (
            db.query(LiveExternalSignalSlot)
            .filter(
                LiveExternalSignalSlot.id == int(slot_id),
                LiveExternalSignalSlot.drift_alerted.is_(False),
            )
            .update(
                {LiveExternalSignalSlot.drift_alerted: True,
                 LiveExternalSignalSlot.drift_last_price: _as_decimal(new_price)},
                synchronize_session=False,
            )
        )
        db.commit()
        return bool(updated)
    except SQLAlchemyError:
        db.rollback()
        logger.warning("外部信号漂移告警标记失败（忽略）", exc_info=True)
        return False
    finally:
        db.close()


def record_dropped(
    db_factory, session_id: int, row: Dict, *, status: str, reason: str,
    source: str = "file",
) -> None:
    """P1-5（2026-12-24）：被丢弃的预警行留台账（只读观测）。

    - ``status="stale"``：晚到行被 lookback 新鲜度窗口挡掉（此前零痕迹）；
    - ``status="not_read"``：整行不可解析（编码/列数/时间格式），本轮未读取。
    写 live_external_signals（与正常触发同表，只是新状态值，无需迁移）；
    同一行（会话+状态+代码+公式+信号时间+原文）只留一条，失败只告警。
    """
    code = str(row.get("code") or "")
    formula = str(row.get("formula_name") or "")
    signal_time = row.get("time")
    if not isinstance(signal_time, datetime):
        signal_time = datetime.now()
    raw_line = str(row.get("raw") or "")[:1000] or None
    db = db_factory()
    try:
        q = (
            db.query(LiveExternalSignal.id)
            .filter(
                LiveExternalSignal.live_session_id == session_id,
                LiveExternalSignal.status == status,
                LiveExternalSignal.code == code,
                LiveExternalSignal.formula_name == formula,
                LiveExternalSignal.signal_time == signal_time,
            )
        )
        if raw_line is not None:
            q = q.filter(LiveExternalSignal.raw_line == raw_line)
        if q.first() is not None:
            return
        db.add(LiveExternalSignal(
            live_session_id=session_id,
            slot_id=None,
            source=source,
            raw_line=raw_line,
            code=code,
            name=(str(row.get("name") or "")[:50] or None),
            formula_name=formula,
            period=str(row.get("period") or "") or None,
            signal_time=signal_time,
            price=_as_decimal(row.get("price")),
            direction="unknown",
            status=status,
            reason=(reason or "")[:500] or None,
            order_ids=None,
        ))
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        logger.warning(
            "外部信号丢弃留档失败（不影响交易）：session=%s %s %s %s",
            session_id, code, formula, status, exc_info=True)
    finally:
        db.close()


def trigger_status(
    db_factory, session_id: int, sig: dict, period: Optional[str],
    direction: str, strategy_id: Optional[int] = None,
) -> Optional[str]:
    """同一行（同槽+同信号分钟）已入库的处置状态；未入库/失败返回 None。

    用于区分「重复读取同一行」（不重复处理、不重复计数）与「同槽新一次触发」。

    ``strategy_id`` 是分槽第三步的读键（默认 None = 只用旧键，查询口径与改动前
    逐字一致；含 strategy_id 为 NULL 的存量行也能正常命中）。
    """
    code = str(sig.get("code") or "")
    formula = str(sig.get("formula_name") or "")
    signal_time = sig.get("time")
    if not code or not formula or not isinstance(signal_time, datetime):
        return None
    db = db_factory()
    try:
        q = db.query(LiveExternalSignal.status).filter(
            LiveExternalSignal.live_session_id == session_id,
            LiveExternalSignal.code == code,
            LiveExternalSignal.formula_name == formula,
            LiveExternalSignal.period == period,
            LiveExternalSignal.signal_time == signal_time,
            LiveExternalSignal.direction == direction,
        )
        if strategy_id is not None:
            # 第三步启用后才走到这里（开关默认关闭 → strategy_id 恒为 None）
            q = q.filter(LiveExternalSignal.strategy_id == int(strategy_id))
        row = q.first()
        return row[0] if row else None
    except SQLAlchemyError:
        logger.warning("外部信号重复行查询失败（按新行处理）", exc_info=True)
        return None
    finally:
        db.close()


def record_trigger(
    db_factory,
    session_id: int,
    sig: dict,
    *,
    source: str,
    direction: str,
    period: Optional[str],
    status: str,
    reason: Optional[str] = None,
    order_ids: Optional[Sequence[int]] = None,
    slot_id: Optional[int] = None,
    strategy_id: Optional[int] = None,
    row_strategy_id: Optional[int] = None,
) -> None:
    """写入/更新一次触发的原始行与处置结果（同槽同分钟重复读取覆盖）。

    分槽第 1+2 步（2026-12-25）：``row_strategy_id`` 只是**新增行**的归属策略
    （存量行与多策略共槽保持 NULL）；``strategy_id`` 是第三步的读键，默认 None
    → 查询只用旧键，口径与改动前逐字一致。
    """
    code = str(sig.get("code") or "")
    formula = str(sig.get("formula_name") or "")
    signal_time = sig.get("time")
    if not code or not formula or not isinstance(signal_time, datetime):
        return
    ids = ",".join(str(i) for i in (order_ids or []) if i) or None
    db = db_factory()
    try:
        q = db.query(LiveExternalSignal).filter(
            LiveExternalSignal.live_session_id == session_id,
            LiveExternalSignal.code == code,
            LiveExternalSignal.formula_name == formula,
            LiveExternalSignal.period == period,
            LiveExternalSignal.signal_time == signal_time,
            LiveExternalSignal.direction == direction,
        )
        if strategy_id is not None:
            # 第三步启用后才走到这里（开关默认关闭 → strategy_id 恒为 None）
            q = q.filter(LiveExternalSignal.strategy_id == int(strategy_id))
        row = q.first()
        raw = str(sig.get("raw") or "")[:1000] or None
        price = _as_decimal(sig.get("price"))
        name = str(sig.get("name") or "")[:50] or None
        if row is None:
            row = LiveExternalSignal(
                live_session_id=session_id, slot_id=slot_id,
                source=source or "file", raw_line=raw, code=code, name=name,
                formula_name=formula, period=period, signal_time=signal_time,
                price=price, direction=direction, status=status,
                reason=(reason or None), order_ids=ids,
                strategy_id=(None if row_strategy_id is None
                             else int(row_strategy_id)),
            )
            db.add(row)
        else:
            row.status = status
            row.reason = (reason or None)
            row.slot_id = slot_id or row.slot_id
            if ids:
                row.order_ids = ids
            if raw:
                row.raw_line = raw
            if price is not None:
                row.price = price
            if name:
                row.name = name
            row.source = source or row.source
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        logger.warning(
            "外部信号触发行写入失败（不影响交易）：session=%s %s %s",
            session_id, code, formula, exc_info=True)
    finally:
        db.close()


def list_signal_keys(
    db_factory, session_id: int, day: datetime
) -> Set[Tuple[str, str, datetime, str]]:
    """当日已入库唯一键集合（供预览提示「已导入过」）；失败返回空集。"""
    db = db_factory()
    try:
        start = datetime(day.year, day.month, day.day)
        end = start.replace(hour=23, minute=59, second=59, microsecond=999999)
        rows = (
            db.query(
                LiveExternalSignal.code,
                LiveExternalSignal.formula_name,
                LiveExternalSignal.signal_time,
                LiveExternalSignal.direction,
            )
            .filter(
                LiveExternalSignal.live_session_id == session_id,
                LiveExternalSignal.signal_time >= start,
                LiveExternalSignal.signal_time <= end,
            )
            .all()
        )
        keys = {(r[0], r[1], r[2], r[3]) for r in rows}
        # 预览不知道方向：同时提供「方向未知」占位键
        keys |= {(r[0], r[1], r[2], "") for r in rows}
        return keys
    except SQLAlchemyError:
        logger.warning("外部信号台账查询失败（按空集处理）", exc_info=True)
        return set()
    finally:
        db.close()


def load_verifiable_slots(
    db_factory, session_id: int, day: date
) -> List[Dict]:
    """当日已注入且周期为日线及以上的信号槽（收盘复核对象）。"""
    db = db_factory()
    try:
        rows = (
            db.query(LiveExternalSignalSlot)
            .filter(
                LiveExternalSignalSlot.live_session_id == session_id,
                LiveExternalSignalSlot.trade_date == day,
                LiveExternalSignalSlot.status == SLOT_INJECTED,
                LiveExternalSignalSlot.period.in_(("1d", "1w", "1mon")),
            )
            .order_by(LiveExternalSignalSlot.last_time,
                      LiveExternalSignalSlot.id)
            .all()
        )
        return [
            {
                "id": r.id, "code": r.code, "direction": r.direction,
                "formula_name": r.formula_name, "period": r.period,
                "first_time": r.first_time, "last_time": r.last_time,
                "trigger_count": r.trigger_count,
                "injected_price": r.injected_price,
                "verify_status": r.verify_status,
            }
            for r in rows
        ]
    except SQLAlchemyError:
        logger.warning("外部信号复核查询失败（本次跳过）", exc_info=True)
        return []
    finally:
        db.close()


def mark_slot_verified(
    db_factory, slot_id: int, status: str, reason: Optional[str],
    verified_at: Optional[datetime] = None,
) -> None:
    """收盘复核结论回写（reconfirmed / disappeared / unverified）。"""
    db = db_factory()
    try:
        slot = db.get(LiveExternalSignalSlot, int(slot_id))
        if slot is None:
            return
        slot.verify_status = status
        slot.verify_reason = (reason or "")[:500] or None
        slot.verify_at = verified_at or datetime.now()
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        logger.warning("外部信号复核回写失败（不影响交易）", exc_info=True)
    finally:
        db.close()


def query_orders_for_signal(
    db_factory, session_id: int, symbol: str, bar_time: datetime
) -> List[int]:
    """取本会话该代码在该信号分钟落下的委托 id（台账「关联委托」列）。"""
    from ...models import LiveOrder
    db = db_factory()
    try:
        rows = (
            db.query(LiveOrder.id)
            .filter(and_(
                LiveOrder.live_session_id == session_id,
                LiveOrder.stock_code == symbol,
                LiveOrder.bar_time == bar_time,
            ))
            .order_by(LiveOrder.id)
            .all()
        )
        return [r[0] for r in rows]
    except SQLAlchemyError:
        logger.warning("外部信号关联委托查询失败（忽略）", exc_info=True)
        return []
    finally:
        db.close()


def latest_block_reasons(
    db_factory, session_id: int, symbol: str, bar_time: datetime, limit: int = 3,
) -> List[str]:
    """本 bar 该代码的拦截类决策事件 message（最新在前），供台账写「真实原因」。

    注入后没有委托时，真正原因只躺在 ``live_decision_events``（资金不足跳过 /
    审批不过 / 在途闸 / T+1 …）。此处只读聚合最近 ``limit`` 条拦截/跳过事件，
    查询失败按空处理（调用方退化为通用原因，不影响交易）。
    """
    if bar_time is None:
        return []
    db = db_factory()
    try:
        rows = (
            db.query(LiveDecisionEvent.message)
            .filter(and_(
                LiveDecisionEvent.live_session_id == session_id,
                LiveDecisionEvent.stock_code == symbol,
                LiveDecisionEvent.bar_time == bar_time,
                LiveDecisionEvent.action.in_(("skip", "block", "reject", "clamp")),
            ))
            .order_by(LiveDecisionEvent.id.desc())
            .limit(max(1, int(limit)))
            .all()
        )
        out: List[str] = []
        for (msg,) in rows:
            text = (msg or "").strip()
            if text and text not in out:
                out.append(text)
        return out
    except SQLAlchemyError:
        logger.warning("外部信号拦截原因查询失败（忽略）", exc_info=True)
        return []
    finally:
        db.close()
