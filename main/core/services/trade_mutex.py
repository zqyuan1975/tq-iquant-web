"""交易互斥闸（2026-11-30）：按「是否占用鼠键桌面」分档的跨模块互斥。

物理依据（用户决策）：通达信 TQ（tdx）与同花顺 UI（ths）两个通道的委托最终都
靠鼠标/键盘操作**同一个 Windows 桌面**，物理上不能同时下单；掘金 / QMT 走 HTTP
桥、不占键鼠，可与前者并行。所以互斥必须按**资源档**分，而不是按产品名对立：

- ``keyboard`` 档（tdx / ths）：全平台唯一。持有者既可能是「平台实盘会话」，
  也可能是「缠论命令单实盘执行」——两者共用同一个桌面，必须双向互斥。
- ``bridge`` 档（iquant / goldminer）：按引擎各自独占（同引擎=同终端同账户），
  不同引擎之间可并行，且与 ``keyboard`` 档完全并行。

竞态闭合：两个入口的「检查」与「占位」都发生在同一把进程级 ``_GATE_LOCK``
内，占位一直保留到「真实下单已发出 / 引擎已注册并落库」之后才释放，因此
「两边同时通过检查」的窗口不存在（另一入口在锁内一定能看到占位）。

红线：
- 本模块不 import live_service / chan_*（避免环），状态判定由调用方以
  ``db_check`` 注入；
- 占位是进程内的（与 UI_AUTO_LOCK 同口径）；跨进程的桌面互斥由
  ``engine.live.win_dialog_scope.UI_AUTO_LOCK`` 的命名互斥体负责。
"""
from __future__ import annotations

import itertools
import logging
import threading
import time
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

#: 资源档：键鼠桌面 / HTTP 桥 / 不占交易资源（影子等，调用方自行跳过）。
TIER_KEYBOARD = "keyboard"
TIER_BRIDGE = "bridge"
TIER_NONE = "none"

#: 引擎标识（平台 session.engine 与缠论 ALLOWED_ENGINES 的通道名都归一到这里）。
ENGINE_TIER = {
    "tdx": TIER_KEYBOARD, "tdx_tq": TIER_KEYBOARD,
    "ths": TIER_KEYBOARD, "ths_ui": TIER_KEYBOARD,
    "iquant": TIER_BRIDGE, "goldminer": TIER_BRIDGE,
}
_NORMALIZE = {
    "tdx_tq": "tdx", "ths_ui": "ths",
    "tdx": "tdx", "ths": "ths", "iquant": "iquant", "goldminer": "goldminer",
}

#: 占位兜底过期（秒）：调用方异常退出未释放时不至于永久锁死。正常路径总是
#: 显式释放——它只兜「进程内忘记释放」，进程崩溃则整块内存消失。
RESERVATION_TTL_SECONDS = 60.0


class TradeGateBusy(RuntimeError):
    """互斥闸拒绝（携带给前端/命令单的结构化原因）。"""

    def __init__(self, message: str, *, rule: str = "trade_mutex",
                 payload: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.message = message
        self.rule = rule
        self.payload = dict(payload or {})


_GATE_LOCK = threading.RLock()
_RESERVATIONS: Dict[str, Dict[str, Any]] = {}
_SEQ = itertools.count(1)


def normalize_engine(engine: Any) -> str:
    """通道名 → 标准引擎键（tdx_tq→tdx、ths_ui→ths）；未知原样小写返回。"""
    key = str(engine or "").strip().lower()
    return _NORMALIZE.get(key, key)


def tier_of(engine: Any) -> str:
    """引擎 → 资源档。

    未知 / 空引擎一律按 ``keyboard``（宁可多拦）：会话 engine 为 NULL 的历史
    数据回退到全局默认引擎（默认 tdx，键鼠档），静默当作桥档会漏拦。
    """
    key = str(engine or "").strip().lower()
    tier = ENGINE_TIER.get(key)
    if tier is None:
        return TIER_KEYBOARD
    return tier


def _purge_locked(now: Optional[float] = None) -> None:
    now = time.monotonic() if now is None else now
    for token, info in list(_RESERVATIONS.items()):
        if now - float(info.get("at") or 0) > RESERVATION_TTL_SECONDS:
            _RESERVATIONS.pop(token, None)
            logger.warning("交易互斥占位超时释放（%s，%s）", token,
                           info.get("note") or "")


def _conflicts_locked(tier: str, engine: str) -> Optional[Dict[str, Any]]:
    for token, info in _RESERVATIONS.items():
        other_tier = info.get("tier")
        if tier == TIER_KEYBOARD:
            if other_tier == TIER_KEYBOARD:
                return {"token": token, **info}
        elif tier == TIER_BRIDGE:
            if other_tier == TIER_BRIDGE and info.get("engine") == engine:
                return {"token": token, **info}
    return None


def reserve(owner: str, tier: str, engine: str,
            db_check: Optional[Callable[[], Optional[Dict[str, Any]]]] = None,
            note: str = "") -> str:
    """原子占位：锁内「查既有占位 → 查 DB 事实 → 登记」，冲突抛 TradeGateBusy。

    ``db_check`` 返回 ``{"message", "payload"}`` 表示冲突，返回 None 表示放行；
    它在锁内执行，保证不会与另一入口的「占位登记」交错。
    """
    if tier == TIER_NONE:
        return ""
    eng = normalize_engine(engine)
    with _GATE_LOCK:
        _purge_locked()
        busy = _conflicts_locked(tier, eng)
        if busy is not None:
            raise TradeGateBusy(
                _busy_message(tier, busy, eng),
                payload={"rule": "trade_mutex", "tier": tier,
                         "engine": eng, "held_by": _public(busy)},
            )
        if db_check is not None:
            conflict = db_check()
            if conflict:
                raise TradeGateBusy(
                    str(conflict.get("message") or "交易互斥拦截"),
                    payload={"rule": "trade_mutex", "tier": tier,
                             "engine": eng, **(conflict.get("payload") or {})},
                )
        token = "%s#%d" % (str(owner or "anon"), next(_SEQ))
        _RESERVATIONS[token] = {
            "owner": str(owner or ""), "tier": tier, "engine": eng,
            "at": time.monotonic(), "note": str(note or ""),
        }
        return token


def release(token: Optional[str]) -> None:
    """释放占位（幂等；未知/已过期 token 静默忽略）。"""
    if not token:
        return
    with _GATE_LOCK:
        _RESERVATIONS.pop(str(token), None)


def active_reservations() -> List[Dict[str, Any]]:
    """当前占位快照（只读，供诊断/测试）。"""
    with _GATE_LOCK:
        _purge_locked()
        return [_public(info) for info in _RESERVATIONS.values()]


def reset() -> None:
    """清空全部占位（仅测试使用）。"""
    with _GATE_LOCK:
        _RESERVATIONS.clear()


def _public(info: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "owner": info.get("owner"), "tier": info.get("tier"),
        "engine": info.get("engine"), "note": info.get("note"),
        "age_seconds": round(time.monotonic() - float(info.get("at") or 0), 3),
    }


def _busy_message(tier: str, busy: Dict[str, Any], engine: str) -> str:
    if tier == TIER_KEYBOARD:
        return (
            "交易互斥（键鼠档）：另一笔实盘正在执行（%s，引擎 %s）——通达信与"
            "同花顺都要靠鼠标键盘操作同一个桌面，同一时刻只允许一个键鼠交易入口；"
            "请等它完成或先停止它。仿真（simulation）与掘金/QMT 桥不受限"
            % (busy.get("note") or busy.get("owner") or "-",
               busy.get("engine") or "-")
        )
    return (
        "交易互斥（桥档）：%s 通道正在被另一笔实盘占用（%s）——同一终端同一账户"
        "不接受两个入口同时下单；请先停止占用方。其它桥/https 通道不受影响"
        % (engine, busy.get("note") or busy.get("owner") or "-")
    )


# ---------------------------------------------------------------------------
# 双向事实判定（供两个入口注入 reserve 的 db_check；只读，不 commit）
# ---------------------------------------------------------------------------

def _chan_sheet_tier(sheet) -> str:
    return tier_of(getattr(sheet, "engine", ""))


def chan_live_conflict(db, tier: str, engine: str) -> Optional[Dict[str, Any]]:
    """缠论实盘在途（submitted + execution_mode=live）与目标档的冲突。

    键鼠档：任何键鼠通道的在途缠论真单都算冲突（同一个桌面）；
    桥档：只有**同引擎**的在途真单算冲突（同终端同账户）。
    """
    from core.models import ChanOrderSheet

    eng = normalize_engine(engine)
    try:
        rows = (db.query(ChanOrderSheet)
                .filter(ChanOrderSheet.status == "submitted").all())
    except Exception:  # noqa: BLE001 — 表缺失/事务异常按无在途，不阻断
        return None
    hits = []
    for row in rows:
        snap = _json_or_empty(getattr(row, "snapshot", None))
        if str((snap or {}).get("execution_mode") or "").lower() != "live":
            continue
        row_tier = _chan_sheet_tier(row)
        if tier == TIER_KEYBOARD:
            if row_tier == TIER_KEYBOARD:
                hits.append(row)
        elif tier == TIER_BRIDGE:
            if normalize_engine(getattr(row, "engine", "")) == eng:
                hits.append(row)
    if not hits:
        return None
    ids = "、".join("#%s" % r.id for r in hits[:3])
    if tier == TIER_KEYBOARD:
        message = (
            "交易互斥（键鼠档）：缠论实盘有 %d 笔在途真实委托（%s）——通达信/"
            "同花顺共用同一个鼠键桌面，等订单生命周期守护收敛（成交/撤单/追价"
            "耗尽）后再启动主链实盘会话；掘金/QMT 桥会话不受此限"
            % (len(hits), ids)
        )
    else:
        message = (
            "交易互斥（桥档）：缠论实盘在 %s 通道有 %d 笔在途真实委托（%s）——"
            "同一终端同一账户不能两个入口同时下单，等其收敛后再启动该通道会话"
            % (eng, len(hits), ids)
        )
    return {"message": message,
            "payload": {"source": "chan_order_sheet", "sheet_ids": [r.id for r in hits]},
            "sheets": hits}


def live_session_conflict(db, tier: str, engine: str,
                          exclude_session_id: Optional[int] = None
                          ) -> Optional[Dict[str, Any]]:
    """平台实盘会话占用与目标档的冲突（running/stopping，影子模式除外）。"""
    from core.models import LiveSession

    eng = normalize_engine(engine)
    try:
        rows = (db.query(LiveSession)
                .filter(LiveSession.status.in_(("running", "stopping"))).all())
    except Exception:  # noqa: BLE001
        return None
    hits = []
    for row in rows:
        if exclude_session_id is not None and row.id == exclude_session_id:
            continue
        if (getattr(row, "execution_mode", None) or "auto") == "shadow":
            continue
        row_tier = tier_of(getattr(row, "engine", ""))
        if tier == TIER_KEYBOARD:
            if row_tier == TIER_KEYBOARD:
                hits.append(row)
        elif tier == TIER_BRIDGE:
            row_eng = normalize_engine(getattr(row, "engine", ""))
            # 会话 engine 为空 = 历史数据回退全局默认引擎（键鼠档），不按桥档放行
            if row_eng == eng and row_eng:
                hits.append(row)
    if not hits:
        return None
    names = "、".join("#%s「%s」(%s)" % (r.id, r.name, getattr(r, "engine", "-"))
                     for r in hits[:3])
    if tier == TIER_KEYBOARD:
        message = (
            "交易互斥（键鼠档）：平台实盘会话 %s 正在运行——通达信与同花顺都要"
            "靠鼠标键盘操作同一个桌面，同一时刻只允许一个键鼠交易入口；请先停止"
            "该会话再执行缠论实盘命令单。仿真（simulation）与掘金/QMT 桥不受限"
            % names
        )
    else:
        message = (
            "交易互斥（桥档）：平台实盘会话 %s 正在占用 %s 通道——同一终端同一"
            "账户不能两个入口同时下单，请先停止该会话或改用其它通道"
            % (names, eng)
        )
    return {"message": message,
            "payload": {"source": "live_session", "session_ids": [r.id for r in hits]},
            "sessions": hits}


def _json_or_empty(raw: Any) -> Dict[str, Any]:
    import json

    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}
