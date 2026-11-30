"""缠论命令单执行服务（独立线，复用平台四引擎 dispatcher 工厂）。

红线：
- 不碰 LiveSession / LiveEngine / 主链 dispatcher 实例
- 绝不调用 TdxTqDispatcher.close()（会退订全部 TQ 订阅，打断主链行情）
- 纪律闸已在命令单生成端完成，本服务只做执行与回执
"""
from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional

from core.engine.event import OrderEvent, TradeType, SignalType
from core.services.live_service import make_dispatcher


ALLOWED_ENGINES = {"iquant": "iquant", "goldminer": "goldminer", "tdx_tq": "tdx", "ths_ui": "ths"}
VALID_TRANSITIONS = {
    "draft": {"approved", "rejected", "canceled"},
    "approved": {"submitted", "canceled"},
    # rejected：柜台废单（57）/ THS 执行器 rejected 回执（chan_order_worker 自动收敛）
    "submitted": {"filled", "canceled", "rejected"},
}


def list_sheets(db, status: Optional[str] = None) -> List[Dict[str, Any]]:
    from core.models import ChanOrderSheet
    q = db.query(ChanOrderSheet)
    if status:
        q = q.filter(ChanOrderSheet.status == status)
    rows = q.order_by(ChanOrderSheet.id.desc()).limit(500).all()
    return [_serialize(r) for r in rows]


def get_sheet(sheet_id: int, db) -> Optional[Dict[str, Any]]:
    from core.models import ChanOrderSheet
    r = db.get(ChanOrderSheet, sheet_id)
    return _serialize(r) if r else None


def _serialize(r) -> Dict[str, Any]:
    return {
        "id": r.id, "trade_date": str(r.trade_date), "created_at": str(r.created_at),
        "code": r.code, "name": r.name, "source": r.source,
        "signal_name": r.signal_name, "signal_type": r.signal_type,
        "target_ratio": float(r.target_ratio) if r.target_ratio is not None else None,
        "stop_price": float(r.stop_price) if r.stop_price is not None else None,
        "tier": r.tier,
        "risk_checks": json.loads(r.risk_checks) if r.risk_checks else None,
        "snapshot": json.loads(r.snapshot) if r.snapshot else None,
        "status": r.status, "engine": r.engine,
        "order_ref": r.order_ref, "broker_order_id": r.broker_order_id,
        "filled_qty": r.filled_qty,
        "filled_price": float(r.filled_price) if r.filled_price is not None else None,
        "submitted_at": str(r.submitted_at) if r.submitted_at else None,
        "requote_attempts": int(r.requote_attempts or 0),
        "operator": r.operator, "approved_at": str(r.approved_at) if r.approved_at else None,
        "note": r.note,
    }


def create_sheet(db, payload: Dict[str, Any]) -> Dict[str, Any]:
    """从信号 + v1.2 纪律闸生成命令单草稿（不下单）。

    纪律数值与数量一律由服务端按 vendored 计算，调用方传入的 risk_checks /
    target_ratio / stop_price / quantity 全部不采信，防止绕过风控。
    """
    from core.models import ChanOrderSheet
    from . import chan_discipline_service as discipline

    gate = discipline.evaluate(db, payload)
    if not gate.get("ok"):
        reason = gate.get("error") or "；".join(gate.get("violations") or []) or "纪律闸未通过"
        return {"ok": False, "error": reason, "detail": discipline.risk_checks_payload(gate)}

    sig_type = str(payload.get("signal_type") or "").upper()
    # 命令单层三步法闸（2026-11-27）：OPEN/ADD 强制威科夫≥2 + 均线可操作，
    # 服务端按当日缓存复算（不采信调用方）；REDUCE/CLOSE 豁免（止损/止盈
    # 无条件执行铁律，不设选股闸）。
    three_step = None
    if sig_type in ("OPEN", "ADD"):
        from . import chan_review_service as review
        three_step = review.three_step_gate(str(payload["code"]), str(payload["trade_date"]))
        if not three_step.get("ok"):
            return {"ok": False, "error": three_step.get("error"),
                    "detail": {"three_step": three_step}}

    computed = gate["computed"]
    snapshot = dict(payload.get("snapshot") or {})
    if sig_type in ("REDUCE", "CLOSE"):
        # 卖出/减仓数量 = 处置意图本身（持仓期止盈止损/人工复核的份额），
        # 不得套用买入仓位公式；整手向下取整、≥100。
        try:
            sell_qty = int(payload.get("quantity") or 0)
        except (TypeError, ValueError):
            sell_qty = 0
        sell_qty = max(0, sell_qty // 100 * 100)
        if sell_qty < 100:
            return {"ok": False, "error": "卖出/减仓数量须为 ≥100 的整手股数",
                    "detail": {"three_step": three_step}}
        snapshot["quantity"] = sell_qty
        snapshot["sell_amount_source"] = "payload"
        target_ratio = None
    else:
        snapshot["quantity"] = computed["quantity"]
        target_ratio = computed["position_ratio"]
    snapshot["three_step"] = three_step
    snapshot["discipline_input"] = gate["input"]
    snapshot["discipline_computed"] = computed

    r = ChanOrderSheet(
        trade_date=datetime.strptime(payload["trade_date"], "%Y-%m-%d").date()
        if isinstance(payload.get("trade_date"), str) else payload["trade_date"],
        code=str(payload["code"]), name=payload.get("name"),
        source=payload.get("source"),
        signal_name=payload["signal_name"], signal_type=payload["signal_type"],
        target_ratio=target_ratio, stop_price=computed["clipped_stop"],
        tier=computed["tier"],
        risk_checks=json.dumps(discipline.risk_checks_payload(gate),
                              ensure_ascii=False, default=str),
        snapshot=json.dumps(snapshot, ensure_ascii=False, default=str),
        status="draft", engine=payload.get("engine"), note=payload.get("note"),
    )
    db.add(r)
    db.commit()
    db.refresh(r)
    return _serialize(r)


def _transition(r, target: str) -> bool:
    if target not in VALID_TRANSITIONS.get(r.status, set()):
        return False
    r.status = target
    return True


def _supports_price_type(dispatcher) -> bool:
    """桥通道支持显式 price_type；tdx/ths 的 place_order(order) 无该参数。"""
    st = getattr(dispatcher, "supports_price_type", None)
    if st is None:
        return False
    try:
        return bool(st("limit"))
    except Exception:  # noqa: BLE001
        return False


def approve_sheet(sheet_id: int, db, operator: str = "", approved: bool = True,
                  note: str = "") -> Optional[Dict[str, Any]]:
    from core.models import ChanOrderSheet
    r = db.get(ChanOrderSheet, sheet_id)
    if r is None:
        return None
    if not approved:
        if not _transition(r, "rejected"):
            return None
        r.note = note or r.note
    else:
        if not _transition(r, "approved"):
            return None
        r.operator = operator or r.operator
        r.approved_at = datetime.now()
        r.note = note or r.note
    db.commit()
    return _serialize(r)


def execute_sheet(sheet_id: int, db, engine: Optional[str] = None,
                  mode: str = "simulation", price: Optional[float] = None) -> Dict[str, Any]:
    """按指定引擎下单并回执。mode=simulation 默认，绝不默认实盘。"""
    from core.models import ChanOrderSheet

    r = db.get(ChanOrderSheet, sheet_id)
    if r is None:
        return {"ok": False, "error": "命令单不存在"}
    if r.status != "approved":
        return {"ok": False, "error": f"状态 {r.status} 不可执行，须先人工确认（draft→approved）"}

    eng = engine or r.engine
    if eng not in ALLOWED_ENGINES:
        return {"ok": False, "error": f"不支持的引擎 {eng}（可选 {sorted(ALLOWED_ENGINES)}）"}

    # 通道字段校验
    code = str(r.code)
    if eng in ("iquant", "goldminer", "tdx_tq") and not code[:6].isdigit():
        return {"ok": False, "error": "股票代码必须是 6 位数字"}
    if eng == "ths_ui" and (not code[:6].isdigit() or price is None or price <= 0):
        return {"ok": False, "error": "同花顺通道要求 6 位代码且 price > 0"}

    # 数量只认生成端按 v1.2 仓位/账户资金算出的值；不再兜底 100 股，
    # 否则任何绕过纪律闸写入的命令单都能以固定数量下单，造成仓位失控。
    try:
        snap = json.loads(r.snapshot) if r.snapshot else {}
        qty = int(snap.get("quantity") or 0)
    except (ValueError, TypeError):
        snap, qty = {}, 0
    if qty < 100 or qty % 100 != 0:
        return {"ok": False, "error": "命令单缺少合法的 v1.2 计算数量（须为 100 股整数倍且≥100 股）"}

    # 交易互斥（2026-11-30，用户决策：按「是否占用鼠键桌面」分档，双向闭环）：
    # 键鼠档（tdx_tq/ths_ui）与任何正在运行的键鼠实盘会话互斥；桥档
    # （iquant/goldminer）只与**同引擎**占用互斥（同终端同账户）。两者可并行。
    # simulation 不下真单，不受限。占位在锁内登记并保留到「submitted 已落库」
    # 之后释放，闭合两个入口同时通过检查的竞态窗口。
    from core.services import trade_mutex as mutex
    tier = mutex.tier_of(ALLOWED_ENGINES[eng])
    token = ""
    if str(mode).lower() == "live":
        try:
            token = mutex.reserve(
                owner="chan:%s" % r.id, tier=tier,
                engine=ALLOWED_ENGINES[eng],
                db_check=lambda: mutex.live_session_conflict(
                    db, tier, ALLOWED_ENGINES[eng]),
                note="缠论命令单 #%s %s" % (r.id, code),
            )
        except mutex.TradeGateBusy as busy:
            _note_mutex_block(db, r, busy.message)
            return {"ok": False, "error": busy.message, "rule": busy.rule,
                    "detail": busy.payload}
    try:
        return _execute_reserved(db, r, code, eng, mode, price, qty, snap)
    finally:
        # 释放交易互斥占位：成功路径已把 submitted（live）落库，主链启动侧读 DB
        # 即可看到在途真单；失败路径释放，避免长时间占住键鼠档。
        mutex.release(token)


def _execute_reserved(db, r, code: str, eng: str, mode: str,
                      price, qty: int, snap: Dict[str, Any]) -> Dict[str, Any]:
    """互斥占位已登记后的执行体（纪律复核 → 下单 → 落 submitted 回执）。"""
    # 执行前按当前独立线历史复核一次纪律闸，防止审批期间新增成交导致超频/超仓。
    from . import chan_discipline_service as discipline
    gate_input = snap.get("discipline_input")
    if not gate_input:
        return {"ok": False, "error": "命令单缺少纪律计算输入，拒绝执行"}
    gate_input = dict(gate_input)
    gate_input["trade_date"] = str(r.trade_date)
    gate_input["code"] = code
    # 买入时段闸在执行时刻复核（审批期间可能已跨出 vendored 铁律买入窗口）；
    # 卖出/止损单不受时段限制，保留原值即可。now_iso 由服务端取上海时间，不接受调用方覆盖。
    if str(r.signal_type or "").upper() in ("OPEN", "ADD"):
        from core.engine.live.timing import now_shanghai
        gate_input["now_iso"] = now_shanghai().isoformat()
    gate = discipline.evaluate(db, gate_input, exclude_id=r.id)
    if not gate.get("ok"):
        reason = gate.get("error") or "；".join(gate.get("violations") or [])
        return {"ok": False, "error": f"执行前纪律复核未通过：{reason}"}
    if int(gate["computed"]["quantity"]) != qty:
        return {"ok": False, "error": (
            f"执行前复核数量由 {qty} 变为 {gate['computed']['quantity']}，拒绝执行")}

    try:
        dispatcher = make_dispatcher(ALLOWED_ENGINES[eng], mode=mode, session_id=0)
        order = OrderEvent(
            strategy_id=900001, portfolio_id=0, stock_code=code,
            trade_type=TradeType.BUY if r.signal_type in ("OPEN", "ADD") else TradeType.SELL,
            signal_type=SignalType.OPEN if r.signal_type in ("OPEN", "ADD") else SignalType.CLOSE,
            quantity=qty, price=Decimal(str(price)) if price else None,
            bar_time=datetime.now(), signal_name=r.signal_name,
        )
        result = dispatcher.place_order(order, price_type="limit" if price else "market") \
            if _supports_price_type(dispatcher) else dispatcher.place_order(order)
        if not _transition(r, "submitted"):
            return {"ok": False, "error": f"状态 {r.status} 不可提交"}
        r.engine = eng
        if isinstance(result, str) and result:
            # 桥通道：place_order 返回认领键字符串 → 存 order_ref 供守护精确匹配。
            # TDX 通道返回 TradeEvent（即时成交）或 None——order_ref 留空，由
            # 守护的 legacy 匹配（code+方向+数量，排除补记行）认领柜台 Wtbh。
            r.order_ref = result
        elif result is not None and getattr(dispatcher, "last_enqueued_order_id", None):
            # THS file_builtin：place_order 秒回 None 但已入队——认领键取入队 id，
            # 生命周期守护据此匹配执行器回执（rejected / 合同编号）
            r.order_ref = str(dispatcher.last_enqueued_order_id)
        # 订单生命周期守护需要：模式（决定桥 URL 与回执匹配）+ 提交时刻（超时基准）
        try:
            snap = json.loads(r.snapshot) if r.snapshot else {}
        except (ValueError, TypeError):
            snap = {}
        snap["execution_mode"] = str(mode)
        r.snapshot = json.dumps(snap, ensure_ascii=False)
        r.submitted_at = datetime.utcnow()
        db.commit()
        # 启动生命周期守护（成交回填 / 超时撤单 / 追价重下；daemon、幂等）
        from .chan_order_worker import ensure_started
        ensure_started()
        # 桥返回 TradeEvent（已确认成交）时自动落成交回执，供持仓期止盈止损监控消费；
        # 返回 None（在途/桥离线）保持 submitted，由守护线程/人工显式回执。
        filled = False
        if result is not None and hasattr(result, "quantity") and hasattr(result, "price"):
            try:
                from .chan_holdings_service import fill_sheet
                fr = fill_sheet(r.id, db, int(result.quantity), float(result.price),
                                getattr(dispatcher, "last_broker_order_id", None))
                filled = bool(fr.get("ok"))
            except Exception:  # noqa: BLE001
                filled = False
        return {"ok": True, "status": "filled" if filled else "submitted",
                "engine": eng, "result": str(result)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"执行失败：{exc}"}


_MUTEX_NOTE_TAG = "交易互斥拦截"


def _note_mutex_block(db, r, message: str) -> None:
    """把互斥拦截原因写进命令单 note（可见、可审计；同因去重避免刷屏）。

    命令单表无 live_session_id 外键，写 LiveDecisionEvent 会污染主链统计，
    所以拦截留痕落在命令单自身。
    """
    try:
        text = f"{_MUTEX_NOTE_TAG}：{message}"
        if _MUTEX_NOTE_TAG in str(r.note or "") and text[:120] in str(r.note or ""):
            return
        r.note = (((str(r.note) + "；") if r.note else "") + text)[:500]
        db.commit()
    except Exception:  # noqa: BLE001 — 留痕失败不得改变拦截结论
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
