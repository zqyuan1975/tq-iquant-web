"""。"""
import logging
from datetime import datetime
from typing import Callable, Dict, List, Optional

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from core.models import LiveSignal
from core.tq.alert import WarnItem
from core.engine.live.timing import now_shanghai
from core.engine.live.order_status import (
    PROTECTED_WINDOW_MARKERS, is_protected_window_error)
from tq_iquant_shared.constants import SignalType

#: 池外已持仓标的仍放行的信号类型（减仓类）：只给仓位出口，不开新仓/不加仓。
_REDUCE_SIGNAL_TYPES = frozenset({SignalType.REDUCE, SignalType.CLOSE})

logger = logging.getLogger(__name__)

#: 保护窗暂缓：TQ 收盘保护窗（tq_gate.p0_only，14:55–15:10）内 P1 推送被闸
#: 拒绝时信号的可重试状态。**不是失败**——15:10 后由引擎自动补推，
#: 前端文案为「保护窗暂缓（15:10 后恢复）」，账号/订单状态不受影响。
BLOCKED_STATUS = "blocked_window"


class SignalMonitor:
    #: 保护窗暂缓信号在窗口结束后的补推上限（失败最多再试 2 次，限当日）。
    MAX_ALERT_RETRIES = 2
    #: 补推失败但仍有重试预算时的 alert_status（区别于普通发送失败）。
    RETRY_PENDING = "retry_pending"

    def __init__(
        self, session_id: int, db_session_factory: Callable[[], Session],
        alert, emit: Callable[[str, dict], None], execution_mode: str,
        clock: Callable[[], datetime] = now_shanghai,
    ):
        self.session_id = session_id
        self._db = db_session_factory
        self._alert = alert
        self._emit = emit
        self.execution_mode = execution_mode
        self.clock = clock
        self._last_value: Dict[tuple, int] = {}
        # 是否存在保护窗暂缓待补推的信号（引擎 tick 据此决定要不要查库）
        self.blocked_pending = False
        self._load_last_states()

    def _load_last_states(self) -> None:
        db = self._db()
        try:
            rows = (
                db.query(LiveSignal)
                .filter(LiveSignal.live_session_id == self.session_id)
                .order_by(LiveSignal.id)
                .all()
            )
            for row in rows:
                self._last_value[
                    (row.strategy_id, row.stock_code, row.signal_name)
                ] = row.trigger_value
        finally:
            db.close()

    def evaluate(
        self, portfolio, bar, signal_cache: dict, strategies: list,
        frequency: Optional[str] = None,
    ) -> None:
        effective = frequency or bar.period or "1m"
        candidates = []
        prev_values: Dict[tuple, Optional[int]] = {}
        for st in strategies:
            if (st.signal_frequency or st.period) != effective:
                continue
            for code in bar.stocks:
                # 股票池过滤（2026-12-24 修正）：池外标的默认不出信号（多组合共享
                # 行情 bar，避免跨池开仓）；但已持仓标的的减仓/清仓信号必须放行，
                # 否则持仓被调出池后连预警都没有，仓位彻底失去策略出口。
                out_of_pool = (
                    st.stock_pool is not None and code not in st.stock_pool)
                if out_of_pool:
                    position = st.positions.get(code)
                    if position is None or position.quantity <= 0:
                        continue
                outputs = signal_cache.get(
                    (st.strategy_id, code, bar.bar_time), []
                )
                values = {o["name"]: o["value"] for o in outputs}
                for cfg in st.formula_signals:
                    if out_of_pool and cfg["signal_type"] not in _REDUCE_SIGNAL_TYPES:
                        continue
                    name = cfg["signal_name"]
                    current = values.get(name)
                    key = (st.strategy_id, code, name)
                    previous = self._last_value.get(key)
                    if (current is not None
                            and current == cfg["trigger_value"]
                            and previous != current):
                        candidates.append({
                            "portfolio_id": portfolio.portfolio_id,
                            "strategy_id": st.strategy_id,
                            "formula_id": getattr(st, "formula_id", None),
                            "formula_name": getattr(st, "formula_name", "") or "",
                            "stock_code": code,
                            "period": st.period,
                            "bar_time": bar.bar_time,
                            "signal_name": name,
                            "signal_type": cfg["signal_type"].value
                            if hasattr(cfg["signal_type"], "value")
                            else str(cfg["signal_type"]),
                            "trigger_value": cfg["trigger_value"],
                            "price": bar.stocks[code].get("close"),
                        })
                        # 记录推送前的水位：send_warn 失败时回滚，下轮重试
                        prev_values[key] = previous
                    self._last_value[key] = current
        if candidates:
            if not self._persist_and_alert(candidates):
                # 推送未成功（失败或保护窗暂缓）：恢复推送前水位，让同电平信号
                # 下一轮重新进入候选重试（DB 层按 bar_time 幂等去重不变，暂缓行
                # 由 exists 分支原地重推而非新建；脉冲信号天然重触发不受影响）。
                for key, prev in prev_values.items():
                    self._last_value[key] = prev

    def _persist_and_alert(self, candidates: list) -> bool:
        db = self._db()
        rows = []
        seen_ids = set()
        try:
            for c in candidates:
                exists = db.query(LiveSignal).filter_by(
                    live_session_id=self.session_id,
                    portfolio_strategy_id=c["portfolio_id"],
                    strategy_id=c["strategy_id"],
                    stock_code=c["stock_code"],
                    signal_name=c["signal_name"],
                    bar_time=c["bar_time"],
                ).first()
                if exists is not None:
                    # 保护窗暂缓的行：本轮再试一次推送（同 bar 后续轮次/R 线重复
                    # 触发都是机会），已发送/已失败的不重复推。
                    if (exists.status == BLOCKED_STATUS
                            and exists.id not in seen_ids):
                        seen_ids.add(exists.id)
                        rows.append(exists)
                    continue
                row = LiveSignal(
                    live_session_id=self.session_id,
                    portfolio_strategy_id=c["portfolio_id"],
                    strategy_id=c["strategy_id"],
                    formula_id=c.get("formula_id"),
                    stock_code=c["stock_code"],
                    period=c["period"],
                    bar_time=c["bar_time"],
                    formula_name=c.get("formula_name", ""),
                    signal_name=c["signal_name"],
                    signal_type=c["signal_type"],
                    trigger_value=c["trigger_value"],
                    price=c.get("price"),
                    execution_mode=self.execution_mode,
                    status="new",
                )
                db.add(row)
                db.flush()
                rows.append(row)
                seen_ids.add(row.id)
            db.commit()
            if not rows:
                return True
            result = self._push_rows(rows)
            self._apply_push_result(rows, result)
            db.commit()
            self._emit_signals(rows)
            return bool(result.get("ok"))
        except Exception:
            db.rollback()
            logger.exception("persist live signals failed")
            return False
        finally:
            db.close()

    def _push_rows(self, rows) -> Dict:
        """发一轮 send_warn；保护窗拒绝单独标记（不当作发送失败）。"""
        from core.tq.gate import TdxTaskBlocked

        items = [
            WarnItem(
                stock_code=r.stock_code,
                time=r.bar_time.strftime("%Y%m%d%H%M%S"),
                price=str(r.price if r.price is not None else 0),
                close=str(r.price if r.price is not None else 0),
                bs_flag="0" if r.signal_type in ("OPEN", "ADD")
                else "1" if r.signal_type in ("REDUCE", "CLOSE") else "2",
                reason=(r.formula_name + "-" + r.signal_name)[:25],
            )
            for r in rows
        ]
        try:
            return self._alert.send_warn(items)
        except TdxTaskBlocked as exc:
            # TQ 收盘保护窗（14:55–15:10）：P1 推送被闸拒绝 = 暂缓，不是失败。
            nxt = getattr(exc, "next_available_at", None)
            when = nxt.strftime("%H:%M") if nxt else "15:10"
            return {
                "ok": False,
                "blocked": True,
                "next_at": when,
                "Error": "保护窗暂缓（%s 后自动补推）：%s" % (when, exc),
            }
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "blocked": False, "Error": str(exc)}

    def _apply_push_result(self, rows, result: Dict) -> None:
        ok = bool(result.get("ok"))
        blocked = bool(result.get("blocked"))
        error = str(result.get("Error") or result.get("ErrorId") or "send_warn failed")
        for r in rows:
            if ok:
                r.alerted_at = self.clock()
                r.status = "alerted"
                r.alert_status = "sent"
                r.alert_error = None
                r.tdx_run_id = str(result.get("run_id") or "")[:30]
            elif blocked:
                # 暂缓：状态与订单状态分开，不写 failed（不触发任何「发送失败」告警）
                r.status = BLOCKED_STATUS
                r.alert_status = BLOCKED_STATUS
                r.alert_error = error[:500]
            else:
                # 只有「保护窗暂缓 → 补推失败」才计入重试预算：普通信号推送失败
                # 保持旧行为（不计次、不进补推），避免把上午的过期信号在 15:10 重推。
                prev = str(r.alert_status or "").lower()
                if prev in (BLOCKED_STATUS, self.RETRY_PENDING):
                    count = int(getattr(r, "alert_retry_count", 0) or 0) + 1
                    r.alert_retry_count = count
                    r.alert_status = (self.RETRY_PENDING
                                      if count < self.MAX_ALERT_RETRIES
                                      else "failed")
                else:
                    r.alert_status = "failed"
                r.alerted_at = self.clock()
                r.status = "failed"
                r.alert_error = error[:500]
        if blocked:
            # 只置位不清位：清位由 retry_blocked 按实际剩余预算回写，避免一次
            # 普通推送成功就把仍在重试预算内的暂缓行清掉。
            self.blocked_pending = True

    def _emit_signals(self, rows) -> None:
        for r in rows:
            self._emit("signal", {
                "signal_id": r.id,
                "session_id": self.session_id,
                "portfolio_id": r.portfolio_strategy_id,
                "strategy_id": r.strategy_id,
                "stock_code": r.stock_code,
                "signal_name": r.signal_name,
                "signal_type": r.signal_type,
                "bar_time": r.bar_time.isoformat(),
                "price": str(r.price) if r.price is not None else None,
                "execution_mode": r.execution_mode,
                "alert_status": r.alert_status,
                "alert_error": r.alert_error,
                "tdx_run_id": r.tdx_run_id,
            })

    def retry_blocked(self, limit: int = 200) -> Dict[str, int]:
        """补推保护窗暂缓的信号（15:10 后由引擎 tick 调用；可重复调用）。

        口径覆盖三类行，**都限当日**（``bar_time`` 不早于今天零点）：
        * 新版本 ``status=blocked_window``。暂缓态**不写** ``alerted_at``（未发出），
          所以不能按 ``alerted_at`` 限当日，必须按信号 bar 所属交易日筛——否则
          进程在 15:05 保护窗内退出、次日重启后，昨天的暂缓信号会被当成今天的
          补推，把过期信号重新推进通达信「交易信号」窗口；
        * 补推失败但仍有预算的行（``status=failed`` + ``alert_status=retry_pending``
          + ``alert_retry_count < MAX_ALERT_RETRIES``）：15:10 后瞬时发送失败不再
          当天丢弃，最多再试 2 次；用尽后落 ``alert_status=failed`` 并记一条
          risk 事件（``action=alert_retry_exhausted``），需人工补发；
        * 旧版本把同一保护窗拒绝落成 ``status=failed``（错误文案含保护窗特征），
          限当日（``alerted_at`` 不早于今天零点）——只补当天的暂缓，绝不把
          往日过期信号在次日重发。跨日的旧 failed 行保持原样，仅在展示层按
          「保护窗暂缓（旧版记录）」灰字呈现（见 ``order_status.signal_status_note``）。

        日线信号的 ``bar_time`` 是当日 00:00（等于 ``day_start``），``>=`` 不会把
        当日 15:05 的日线暂缓行排除在外。

        返回 ``{"pending": n, "sent": n, "blocked": n, "failed": n}``；仍被闸
        拒绝时保持暂缓状态下一轮再试，绝不清空队列。DB 行已是权威足迹——
        进程重启后引擎首轮 tick 会重新扫出这些行，不依赖内存队列。
        """
        db = self._db()
        try:
            day_start = self.clock().replace(
                hour=0, minute=0, second=0, microsecond=0)
            legacy_text_filters = [
                LiveSignal.alert_error.like("%%%s%%" % marker)
                for marker in PROTECTED_WINDOW_MARKERS
            ]
            ids = [
                row[0] for row in
                db.query(LiveSignal.id)
                .filter(
                    LiveSignal.live_session_id == self.session_id,
                    or_(
                        and_(LiveSignal.status == BLOCKED_STATUS,
                             LiveSignal.bar_time >= day_start),
                        and_(LiveSignal.status == "failed",
                             LiveSignal.alert_status == self.RETRY_PENDING,
                             LiveSignal.bar_time >= day_start,
                             LiveSignal.alert_retry_count < self.MAX_ALERT_RETRIES),
                        and_(LiveSignal.status == "failed",
                             LiveSignal.alerted_at >= day_start,
                             or_(*legacy_text_filters)),
                    ),
                )
                .order_by(LiveSignal.id)
                .limit(limit)
                .all()
            ]
        finally:
            db.close()
        if not ids:
            self.blocked_pending = False
            return {"pending": 0, "sent": 0, "blocked": 0, "failed": 0}
        db = self._db()
        try:
            rows = (db.query(LiveSignal)
                    .filter(LiveSignal.id.in_(ids))
                    .order_by(LiveSignal.id)
                    .all())
            # 双保险：SQL 已按文案粗筛，这里按同一口径精筛（防 LIKE 误伤）。
            rows = [
                r for r in rows
                if str(r.status or "").lower() == BLOCKED_STATUS
                or (str(r.status or "").lower() == "failed"
                    and (str(r.alert_status or "").lower() == self.RETRY_PENDING
                         or is_protected_window_error(r.alert_error)))
            ]
            if not rows:
                self.blocked_pending = False
                return {"pending": 0, "sent": 0, "blocked": 0, "failed": 0}
            result = self._push_rows(rows)
            self._apply_push_result(rows, result)
            db.commit()
            self._emit_signals(rows)
            if bool(result.get("ok")):
                logger.info(
                    "保护窗暂缓信号补推完成：%d 条（session %s）",
                    len(rows), self.session_id)
                self.blocked_pending = False
                return {"pending": 0, "sent": len(rows),
                        "blocked": 0, "failed": 0}
            windows = [r for r in rows
                       if str(r.alert_status or "").lower() == BLOCKED_STATUS]
            retryable = [r for r in rows
                         if str(r.alert_status or "").lower() == self.RETRY_PENDING]
            dead = [r for r in rows
                    if str(r.alert_status or "").lower() == "failed"]
            if dead:
                logger.warning(
                    "保护窗暂缓信号补推重试用尽：%d 条（session %s，code=%s）",
                    len(dead), self.session_id,
                    ",".join(sorted({r.stock_code for r in dead}))[:200])
                self._emit("risk", {
                    "session_id": self.session_id,
                    "gate": "signal",
                    "action": "alert_retry_exhausted",
                    "rule": "signal_alert_retry_max",
                    "message": (
                        "保护窗暂缓信号补推 %d 次仍失败，已停止重试，需人工补发：%s"
                        % (self.MAX_ALERT_RETRIES,
                           "、".join(sorted({r.stock_code for r in dead}))[:200])
                    ),
                    "stock_code": None,
                    "bar_time": None,
                })
            pending = len(windows) + len(retryable)
            self.blocked_pending = pending > 0
            return {
                "pending": pending,
                "sent": 0,
                "blocked": len(windows),
                "failed": len(dead),
            }
        except Exception:
            db.rollback()
            logger.exception("retry blocked signals failed (session %s)",
                             self.session_id)
            return {"pending": len(ids), "sent": 0, "blocked": len(ids), "failed": 0}
        finally:
            db.close()

    def report_runtime_error(self, portfolio, strategy, formula_name: str,
                             message: str) -> None:
        self._emit("decision", {
            "portfolio_id": portfolio.portfolio_id,
            "strategy_id": strategy.strategy_id,
            "stock_code": None,
            "gate": "signal",
            "layer": "formula",
            "action": "error",
            "param_name": formula_name,
            "param_value": None,
            "actual_value": None,
            "requested_qty": None,
            "final_qty": None,
            # 500 字符上限（原 200）：这是 SSE-only 事件（不落库），TQ 公式异常
            # 的尾段常带具体变量/行号，200 会切掉真正可定位的信息；代码/公式名
            # 已在 param_name 里，不依赖 message。
            "message": (message or "")[:500],
            "bar_time": None,
        })
