"""缠论命令单执行服务（独立线，复用平台四引擎 dispatcher 工厂）。

红线：
- 不碰 LiveSession / LiveEngine / 主链 dispatcher 实例
- 绝不调用 TdxTqDispatcher.close()（会退订全部 TQ 订阅，打断主链行情）
- 纪律闸已在命令单生成端完成，本服务只做执行与回执
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from core.engine.event import OrderEvent, TradeType, SignalType

from . import chan_broker
from . import chan_engine_probe as probe
from .chan_broker import ENGINES as ALLOWED_ENGINES
from .chan_codes import norm_code

logger = logging.getLogger("core.chan.execution")


#: 缠论引擎键 → 平台通道名（唯一定义在 chan_broker.ENGINES，此处沿用旧名兼容）。
VALID_TRANSITIONS = {
    "draft": {"approved", "rejected", "canceled"},
    "approved": {"submitted", "canceled", "pending_send"},
    # pending_send：弹窗填单已推送、等人工点『发送』（2026-12-01 缠论实盘）。
    #   人工点了 → submitted（守护线程认领）；14:50 放弃 → 撤残留行后 canceled；
    #   行已消失且柜台无此单 → 可重建（重新推送）或 canceled。
    "pending_send": {"submitted", "canceled", "rejected"},
    # rejected：柜台废单（57）/ THS 执行器 rejected 回执（chan_order_worker 自动收敛）
    # frozen：14:50 窗口收口后仍在途的买单（收盘后冻结为「窗口外待次日处理」，
    #         不再追价；由 chan_order_worker.sweep_buy_window 收敛，人工次日处理）
    # submitted → pending_send：追价重下时旧单已撤、新单只推到「交易信号」窗口
    #   等人工点『发送』（弹窗填单口径，2026-12-01），不能继续按在途算。
    "submitted": {"filled", "canceled", "rejected", "frozen", "pending_send"},
    # frozen：收盘冻结的买单（窗口外待次日处理）。核销必须先查柜台事实再分流：
    #   柜台有成交 → filled（持仓正常纳入）；查无此单/已撤/废单 → canceled（人工确认）；
    #   柜台仍有在途 → 保持 frozen。绝不开放 frozen → submitted（柜台可能仍在途，会重复挂单）。
    "frozen": {"filled", "canceled"},
}

#: 建连入口：套用缠论专属账户绑定（execute / probe / worker 必须同一工厂）。
#: 单测 monkeypatch 本模块的 make_dispatcher 即可整体替换建连。
make_dispatcher = chan_broker.make_dispatcher

#: 可**真删**的状态：草稿（从未出过门）、柜台/执行器废单、已撤销。
#: 已提交柜台或已成交的单审计链必须保留，只允许隐藏归档（见 ARCHIVABLE_STATUSES）。
DELETABLE_STATUSES = frozenset({"draft", "rejected", "canceled"})
#: 只允许隐藏/归档的状态：已到柜台或已成交（真删会断掉指令→回执→成交的追溯链）。
ARCHIVABLE_STATUSES = frozenset({"submitted", "filled"})


def _account_binding(eng: str, mode: str) -> Dict[str, Any]:
    """账户绑定解析（失败不阻断执行：绑定信息缺失时按「未知来源」留痕）。"""
    try:
        return chan_broker.binding(eng, mode)
    except Exception:  # noqa: BLE001
        return {}


def list_sheets(db, status: Optional[str] = None,
                include_hidden: bool = False) -> List[Dict[str, Any]]:
    """命令单列表：默认隐藏「已归档」的单（hidden_at 非空），可切换查看。

    隐藏只是列表视图归档，不改 status——订单守护与持仓聚合仍按原状态消费，
    否则隐藏一张在途单会让回执/止损监控看不见它。
    """
    from core.models import ChanOrderSheet
    q = db.query(ChanOrderSheet)
    if status:
        q = q.filter(ChanOrderSheet.status == status)
    if not include_hidden:
        q = q.filter(ChanOrderSheet.hidden_at.is_(None))
    rows = q.order_by(ChanOrderSheet.id.desc()).limit(500).all()
    return [_serialize(r) for r in rows]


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
        "hidden": r.hidden_at is not None,
        "hidden_at": str(r.hidden_at) if r.hidden_at else None,
        "hidden_by": r.hidden_by,
        "hidden_reason": r.hidden_reason,
    }


def _sheet_label(r) -> str:
    return f"#{r.id} {r.code} {r.signal_name}/{r.signal_type} {r.status} {r.trade_date}"


def delete_sheet(sheet_id: int, db, operator: str = "",
                 reason: str = "") -> Dict[str, Any]:
    """真删命令单：仅草稿 / 被拒 / 已撤销；其余状态返回 409 并说明原因。

    已提交柜台或已成交的单不允许真删（指令→回执→成交的审计链会断），
    改为 :func:`set_sheet_hidden` 隐藏归档；已批准（在途）连隐藏也不行。
    """
    from core.models import ChanOrderSheet
    from . import chan_audit

    r = db.get(ChanOrderSheet, sheet_id)
    if r is None:
        return {"ok": False, "code": 404, "error": f"命令单 #{sheet_id} 不存在"}
    status = str(r.status or "")
    if status in ARCHIVABLE_STATUSES:
        return {"ok": False, "code": 409, "status": status,
                "error": (f"命令单 #{sheet_id} 状态 {status}（已提交柜台/已成交）"
                          "不允许删除：审计链必须保留，请改用「隐藏/归档」")}
    if status not in DELETABLE_STATUSES:
        return {"ok": False, "code": 409, "status": status,
                "error": (f"命令单 #{sheet_id} 状态 {status} 不允许删除：只有草稿(draft)、"
                          "被拒(rejected)、已撤销(canceled)可删除；已批准待提交属在途单，"
                          "须先撤销或等待回执")}
    detail = {
        "status": status, "code": r.code, "name": r.name,
        "signal_name": r.signal_name, "signal_type": r.signal_type,
        "engine": r.engine, "order_ref": r.order_ref,
        "broker_order_id": r.broker_order_id,
        "filled_qty": r.filled_qty,
        "filled_price": float(r.filled_price) if r.filled_price is not None else None,
        "created_at": str(r.created_at) if r.created_at else None,
        "note": r.note,
    }
    label = _sheet_label(r)
    chan_audit.record(db, chan_audit.ACTION_SHEET_DELETE, chan_audit.TARGET_SHEET,
                      sheet_id, label=label, operator=operator, reason=reason,
                      detail=detail)
    db.delete(r)
    db.commit()
    return {"ok": True, "sheet_id": sheet_id, "status": status,
            "label": label, "deleted": detail}


def void_sheet(sheet_id: int, db, operator: str = "",
               reason: str = "") -> Dict[str, Any]:
    """作废已批准但未提交的命令单：approved → canceled（补上死行出口）。

    ``approved`` 此前既不在可删集合也不在可隐藏集合，页面卡成死行。这里只放开
    **没出过门** 的 approved（无 order_ref / broker_order_id / submitted_at）：
    作废后按 ``canceled`` 规则可删。已提交/已成交一律不放开（只允许隐藏归档）。
    """
    from core.models import ChanOrderSheet
    from . import chan_audit

    r = db.get(ChanOrderSheet, sheet_id)
    if r is None:
        return {"ok": False, "code": 404, "error": f"命令单 #{sheet_id} 不存在"}
    status = str(r.status or "")
    if status != "approved":
        return {"ok": False, "code": 409, "status": status,
                "error": (f"命令单 #{sheet_id} 状态 {status} 不可作废：只有"
                          "已批准(approved)且未提交的单可作废；"
                          "已提交/已成交请改用「隐藏归档」")}
    if r.order_ref or r.broker_order_id or r.submitted_at:
        return {"ok": False, "code": 409, "status": status,
                "error": (f"命令单 #{sheet_id} 已有柜台痕迹（order_ref="
                          f"{r.order_ref or '—'}、broker_order_id="
                          f"{r.broker_order_id or '—'}），不允许作废，"
                          "请改用「隐藏归档」")}
    err = chan_audit.text_len_error(operator, "操作人", 2, 20)
    if err:
        return {"ok": False, "code": 422, "error": err}
    err = chan_audit.text_len_error(reason, "作废原因", 2, 200)
    if err:
        return {"ok": False, "code": 422, "error": err}

    detail = {
        "status": status, "code": r.code, "name": r.name,
        "signal_name": r.signal_name, "signal_type": r.signal_type,
        "engine": r.engine, "order_ref": r.order_ref,
        "broker_order_id": r.broker_order_id,
        "created_at": str(r.created_at) if r.created_at else None,
        "note_before": r.note,
    }
    label = _sheet_label(r)
    note = (f"作废（approved→canceled）：{str(reason).strip()}"
            f"｜操作人 {str(operator).strip()}")
    r.status = "canceled"
    r.note = f"{note}｜{r.note}" if r.note else note
    chan_audit.record(db, chan_audit.ACTION_SHEET_VOID, chan_audit.TARGET_SHEET,
                      sheet_id, label=label, operator=str(operator).strip(),
                      reason=str(reason).strip(), detail=detail)
    db.commit()
    return {"ok": True, "sheet_id": sheet_id, "status": "canceled",
            "label": label, "note": r.note}


def set_sheet_hidden(sheet_id: int, db, hidden: bool, operator: str = "",
                     reason: str = "") -> Dict[str, Any]:
    """隐藏/恢复命令单（仅已提交/已成交的单可隐藏；不动 status、不删数据）。

    已批准（在途）不允许隐藏：它随时会被执行，藏起来只会让回执/熔断看不见它；
    草稿/被拒/已撤销应当直接删除而不是隐藏。两种都返回 409 说明原因。
    """
    from core.models import ChanOrderSheet
    from . import chan_audit

    r = db.get(ChanOrderSheet, sheet_id)
    if r is None:
        return {"ok": False, "code": 404, "error": f"命令单 #{sheet_id} 不存在"}
    status = str(r.status or "")

    if not hidden:
        if r.hidden_at is None:
            return {"ok": False, "code": 409, "status": status,
                    "error": f"命令单 #{sheet_id} 未被隐藏，无需恢复"}
        r.hidden_at = None
        r.hidden_by = None
        r.hidden_reason = None
        chan_audit.record(db, chan_audit.ACTION_SHEET_UNHIDE, chan_audit.TARGET_SHEET,
                          sheet_id, label=_sheet_label(r), operator=operator,
                          reason=reason, detail={"status": status})
        db.commit()
        return {"ok": True, "sheet_id": sheet_id, "hidden": False,
                "status": status}

    if r.hidden_at is not None:
        return {"ok": True, "sheet_id": sheet_id, "hidden": True,
                "status": status, "already_hidden": True}
    if status not in ARCHIVABLE_STATUSES:
        if status in DELETABLE_STATUSES:
            return {"ok": False, "code": 409, "status": status,
                    "error": (f"命令单 #{sheet_id} 状态 {status} 可直接删除，无需隐藏；"
                              "隐藏只用于必须保留审计链的已提交/已成交单")}
        return {"ok": False, "code": 409, "status": status,
                "error": (f"命令单 #{sheet_id} 状态 {status}（已批准待提交，在途）"
                          "不能隐藏：请先撤销或等待成交回执")}

    r.hidden_at = datetime.now()
    r.hidden_by = (str(operator)[:40] if operator else None)
    r.hidden_reason = (str(reason)[:200] if reason else None)
    chan_audit.record(db, chan_audit.ACTION_SHEET_HIDE, chan_audit.TARGET_SHEET,
                      sheet_id, label=_sheet_label(r), operator=operator,
                      reason=reason,
                      detail={"status": status, "code": r.code,
                              "order_ref": r.order_ref,
                              "broker_order_id": r.broker_order_id})
    db.commit()
    return {"ok": True, "sheet_id": sheet_id, "hidden": True, "status": status}


def test_bypass_status(test_bypass: Any, confirm: Any) -> Tuple[bool, str]:
    """测试旁路三重校验（2026-12-02）：配置热读 + test_bypass + confirm。

    只对显式请求旁路的调用生效；未请求时返回 ``(False, "")`` 走正常纪律闸。
    缺项必须写明缺哪一项，不允许静默降级。
    """
    if not test_bypass:
        return False, ""
    try:
        from core.config import load_config
        enabled = bool((((load_config() or {}).get("chan") or {})
                        .get("test_bypass") or {}).get("enabled", False))
    except Exception:  # noqa: BLE001 — 读配置失败一律视为未开启
        enabled = False
    missing = []
    if not enabled:
        missing.append("配置 chan.test_bypass.enabled=true")
    if not confirm:
        missing.append("请求体 confirm=true")
    if missing:
        return False, "测试旁路未生效：缺少 " + "、".join(missing)
    return True, ""


def create_sheet(db, payload: Dict[str, Any]) -> Dict[str, Any]:
    """从信号 + v1.2 纪律闸生成命令单草稿（不下单）。

    纪律数值与数量一律由服务端按 vendored 计算，调用方传入的 risk_checks /
    target_ratio / stop_price / quantity 全部不采信，防止绕过风控。
    """
    from core.models import ChanOrderSheet
    from . import chan_discipline_service as discipline

    bypass_active, bypass_error = test_bypass_status(
        payload.get("test_bypass"), payload.get("confirm"))
    if payload.get("test_bypass") and not bypass_active:
        return {"ok": False, "code": 403, "error": bypass_error}

    gate = discipline.evaluate(db, payload, test_bypass=bypass_active)
    if not gate.get("ok"):
        reason = gate.get("error") or "；".join(gate.get("violations") or []) or "纪律闸未通过"
        return {"ok": False, "error": reason, "detail": discipline.risk_checks_payload(gate)}

    sig_type = str(payload.get("signal_type") or "").upper()
    is_buy = sig_type in ("OPEN", "ADD")
    # 人工利空阻断（2026-12-01）：名单内标的一律不建买入单（建单是最后一道闸）。
    # 卖出/减仓不拦：已持仓的止损止盈默认继续生效，清仓走显式二次确认入口。
    if is_buy:
        try:
            from .chan_blacklist_service import is_blocked
            hit = is_blocked(str(payload.get("code") or ""),
                             str(payload.get("trade_date") or "")[:10] or None)
        except Exception:  # noqa: BLE001  名单读取失败不阻断建单（其它闸仍在）
            hit = None
        if hit is not None:
            msg = (f"{norm_code(payload.get('code'))} 在人工利空阻断名单内："
                   f"{hit.get('reason')}（有效期：{hit.get('until_date') or '手动解除'}）")
            try:
                from . import chan_audit
                chan_audit.record(
                    db, chan_audit.ACTION_RISK_BLOCK, chan_audit.TARGET_SHEET, 0,
                    label=norm_code(payload.get("code")),
                    operator=str(payload.get("source") or "engine"),
                    reason=msg[:500],
                    detail={"stage": "create_sheet",
                            "code": norm_code(payload.get("code")),
                            "reason": hit.get("reason"),
                            "until_date": hit.get("until_date"),
                            "signal_type": sig_type})
                db.commit()
            except Exception:  # noqa: BLE001  审计失败不回滚拦截语义
                db.rollback()
            return {"ok": False, "error": msg,
                    "detail": {"blacklist": {"code": hit.get("code"),
                                             "reason": hit.get("reason"),
                                             "until_date": hit.get("until_date")}}}
    # 命令单层妖股/暴雷硬闸（2026-12-01）：复用 vendored ``filter_codes_by_risk``
    # （与后版盘后选股/核心池同一判据），OPEN/ADD 命中即拒；REDUCE/CLOSE 豁免
    # ——已持仓的止损/止盈不因判据变化被拦（沿用既有规则）。
    # 暴雷关键词判据未接入（见 chan_caliber_service 边界说明），本闸实际硬拦
    # 妖股判据 + K 线代理命中；命中写一条审计（代码/判据/阈值）。
    risk_gate = None
    if is_buy:
        from . import chan_caliber_service as caliber
        from . import chan_audit
        risk_gate = caliber.risk_gate(str(payload["code"]),
                                      str(payload.get("trade_date") or ""),
                                      name=payload.get("name"))
        if risk_gate.get("blocked"):
            try:
                chan_audit.record(
                    db, chan_audit.ACTION_RISK_BLOCK, chan_audit.TARGET_SHEET, 0,
                    label=norm_code(payload["code"]),
                    operator=str(payload.get("source") or "engine"),
                    reason="；".join(risk_gate.get("reasons") or [])[:500],
                    detail={"code": norm_code(payload["code"]),
                            "day": risk_gate.get("day"),
                            "reasons": risk_gate.get("reasons"),
                            "thresholds": risk_gate.get("thresholds"),
                            "signal_type": sig_type},
                )
                db.commit()
            except Exception:  # noqa: BLE001 审计失败不回滚拦截语义
                db.rollback()
            return {"ok": False,
                    "error": (f"{norm_code(payload['code'])} 命中妖股/暴雷判据，"
                              f"拒绝建单：{'；'.join(risk_gate.get('reasons') or [])}"),
                    "detail": {"risk_gate": {k: risk_gate.get(k) for k in
                                             ("code", "day", "reasons", "thresholds", "error")}}}
    # 命令单层三步法闸（2026-11-27）：OPEN/ADD 强制威科夫≥2 + 均线可操作，
    # 服务端按当日缓存复算（不采信调用方）；REDUCE/CLOSE 豁免（止损/止盈
    # 无条件执行铁律，不设选股闸）。
    three_step = None
    if is_buy:
        from . import chan_review_service as review
        three_step = review.three_step_gate(str(payload["code"]), str(payload["trade_date"]))
        if not three_step.get("ok"):
            return {"ok": False, "error": three_step.get("error"),
                    "detail": {"three_step": three_step, "risk_gate": risk_gate}}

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
        # 卖出豁免（P0）：REDUCE/CLOSE 不受买入类纪律闸约束（频率/回撤/大盘
        # 0% 仓/单笔风险/时段）。把「为什么没被拦」写进快照与日志，便于审计。
        exempt = dict(gate.get("sell_exempt") or {})
        exempt.setdefault("exempt", True)
        exempt.setdefault("signal_type", sig_type)
        exempt["reason"] = exempt.get("reason") or (
            "REDUCE/CLOSE 为卖出处置：铁律『止损无条件执行』优先于买入类纪律闸")
        snapshot["sell_exempt"] = exempt
        logger.info(
            "缠论卖出豁免 建单 %s %s/%s：%s（跳过 %s）",
            norm_code(payload.get("code")), payload.get("signal_name"), sig_type,
            exempt["reason"], "、".join(exempt.get("skipped_gates") or []))
    else:
        snapshot["quantity"] = computed["quantity"]
        target_ratio = computed["position_ratio"]
        # buy_low（买点结构低点）/ risk_flags（人工利空名单）写入快照（P1）：
        # 持仓端「结构低点破位」「个股突发利空」两条止损此前拿不到输入，等于摆设。
        _bl = snapshot.get("buy_low", payload.get("buy_low"))
        try:
            _bl = float(_bl) if _bl not in (None, "") else None
        except (TypeError, ValueError):
            _bl = None
        if _bl is not None and _bl > 0:
            snapshot["buy_low"] = _bl
            snapshot.setdefault("buy_low_source", "signal_runner(买点判定)")
        else:
            snapshot["buy_low"] = None
            snapshot["buy_low_source"] = (
                snapshot.get("buy_low_source")
                or "建单未提供结构低点（buy_low 不可得，持仓端结构破位止损不参与）")
        try:
            from .chan_blacklist_service import risk_flags_of
            snapshot["risk_flags"] = risk_flags_of(
                payload.get("code"), str(payload.get("trade_date") or "")[:10] or None,
                payload.get("name"))
            snapshot["risk_flags_source"] = "chan_blacklist(active)"
        except Exception as exc:  # noqa: BLE001 读取失败如实留原因，不静默当空
            snapshot["risk_flags"] = []
            snapshot["risk_flags_source"] = f"人工利空名单读取失败：{exc}"
    snapshot["three_step"] = three_step
    # 口径留痕（2026-12-02）：本次建单所用档位 + 六道入场闸生效值 + 目标位实际 R。
    # 在途单快照不再改写，因此切换档位只影响之后的新单。
    try:
        from . import chan_entry_profile as entry_profile
        _ep = entry_profile.snapshot()
    except Exception:  # noqa: BLE001 档位读不到不得阻断建单（其它闸仍在）
        _ep = {}
    snapshot["entry_profile"] = ((three_step or {}).get("entry_profile")
                                 or _ep.get("entry_profile") or "strict")
    snapshot["entry_gates"] = ((three_step or {}).get("entry_gates")
                               or _ep.get("entry_gates") or {})
    snapshot["hold_switches"] = _ep.get("hold_switches") or {}
    # 确认口径留痕（2026-12-02；2026-12-16 扩四档）：建单时 30 分钟确认用的口径
    # 与真正确认的那一根，事后不必翻判定留档反推。缺省 last_bar / 14:30（历史单
    # 语义不变）。白名单取 ``chan_confirm_mode.MODES`` 单一出口，四档全留真值，
    # 不再把 state_bar / alive_bar 降级记成 last_bar（否则审计追溯失真）。
    try:
        from .chan_engine_runner import confirm_mode_cfg
        _cm = str(payload.get("confirm_mode") or confirm_mode_cfg()).strip()
    except Exception:  # noqa: BLE001
        _cm = "last_bar"
    from .chan_confirm_mode import MODES as _CONFIRM_MODES
    if _cm not in _CONFIRM_MODES:
        _cm = "last_bar"
    snapshot["confirm_mode"] = _cm
    snapshot["confirm_bar"] = (payload.get("confirm_bar")
                               or (payload.get("first_hit_bar") if _cm == "any_bar"
                                   else None)
                               or "14:30")
    if three_step:
        snapshot["targets"] = {
            "target1": three_step.get("target1"),
            "target2": three_step.get("target2"),
            "r1": three_step.get("r1"),
            "r2": three_step.get("r2"),
            "r1_min": three_step.get("r1_min"),
            "target_ok": three_step.get("target_ok"),
            "gates_skipped": three_step.get("gates_skipped") or [],
            "target_source": three_step.get("target_source"),
        }
    snapshot["risk_gate"] = risk_gate
    snapshot["discipline_input"] = gate["input"]
    snapshot["discipline_computed"] = computed
    if bypass_active:
        snapshot["test_bypass"] = {
            "enabled": True,
            "entry": "POST /api/chan/sheet/build",
            "reason": str(payload.get("test_bypass_reason")
                          or payload.get("note") or "test_bypass"),
            "skipped": (gate.get("test_bypass") or {}).get("skipped") or [],
        }

    # 卖出单的止损价仅作展示/参考：纪律夹取结果取不到时用调用方给的止损价，
    # 绝不落 0（0 会被下游当成「无止损」）。
    stop_price_value = computed.get("clipped_stop")
    if not is_buy and not stop_price_value:
        try:
            stop_price_value = float(payload.get("stop_price") or 0) or None
        except (TypeError, ValueError):
            stop_price_value = None

    r = ChanOrderSheet(
        trade_date=datetime.strptime(payload["trade_date"], "%Y-%m-%d").date()
        if isinstance(payload.get("trade_date"), str) else payload["trade_date"],
        code=str(payload["code"]), name=payload.get("name"),
        source=payload.get("source"),
        signal_name=payload["signal_name"], signal_type=payload["signal_type"],
        target_ratio=target_ratio, stop_price=stop_price_value,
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


def _bridge_order_kwargs(dispatcher, price: Optional[float]) -> Dict[str, Any]:
    """按桥 /ping price_types 选本单 price_type；无价绝不发双桥均不支持的 market。"""
    if price is None or float(price) <= 0:
        return {}
    wanted = "limit"
    return {"price_type": wanted} if _supports_price_type(dispatcher, wanted) else {}


def _supports_price_type(dispatcher, price_type: str = "limit") -> bool:
    """桥通道是否支持**实际要下发**的 price_type；tdx/ths 的 place_order 无该参数。

    按 /ping price_types 逐价型核验（2026-12-30 双桥契约）：QMT 支持
    ``opponent/limit/market_best5``、掘金仅支持 ``limit``；两者均**不支持**
    ``market``，绝不能再像旧版那样无价时硬传 ``price_type="market"``。
    """
    st = getattr(dispatcher, "supports_price_type", None)
    if st is None:
        return False
    try:
        return bool(st(price_type))
    except Exception:  # noqa: BLE001
        return False


#: 必须显式给价的通道：TDX 下单框结构上必须有价（price<=0 直接拒单），
#: THS 的 place_order 也按委托价填单。桥通道按自身价型契约：QMT 缺省对手价
#: opponent（有显式价切 limit），掘金原生限价 limit，均不接受 market。
_PRICE_REQUIRED_ENGINES = frozenset({"tdx_tq", "ths_ui"})

#: 基准价来源 → 下单记录里的 price_source（复盘时能看出「这一单挂的是哪根价」）
_PRICE_SOURCE_OF = {
    "bar_1430_close": "bar_1430",
    "signal_price_fallback": "signal",
    "entry_price_fallback": "entry",
    "explicit": "explicit",
}


def _round_to_tick(price: float, code: str) -> float:
    """按该标的 tick 向下取整到合法价位（买单不追高、卖单更易成交，保守方向）。"""
    import math

    try:
        from core.engine.market_rules import tick_size
        tick = float(tick_size(str(code)[:6]))
    except Exception:  # noqa: BLE001
        tick = 0.01
    if tick <= 0:
        tick = 0.01
    return round(math.floor(price / tick + 1e-9) * tick, 3)


def _resolve_price(engine: str, code: str, price: Optional[float],
                   snap: Dict[str, Any]) -> tuple:
    """分钟级执行的下单价来源（返回 (价, 来源)）。

    优先级：调用方显式价 > 命令单 ``snapshot.signal_price``（判定当时的价，
    持仓止盈止损建单时写入）> 纪律计算的计划入场价 ``entry_price``。
    桥通道（iquant/goldminer）无价时不传 price_type，按各自价型契约处理
    （QMT 缺省 opponent、掘金原生 limit 且本地拒无价单），不再是 market。

    TDX/THS **不接受**无价委托（TDX 直接 ``invalid order price``），此前这里
    恒为 None → 手动/自动执行在默认引擎 tdx_tq 上必然失败，属「阻断成交」，
    因此这两个通道必须有价，取不到就明确拒绝而不是把单打到柜台再报错。
    """
    try:
        if price is not None and float(price) > 0:
            return round(float(price), 3), "explicit"
    except (TypeError, ValueError):
        pass
    if engine not in _PRICE_REQUIRED_ENGINES:
        return None, "market"
    candidates = (
        (snap.get("signal_price"), "signal"),
        ((snap.get("discipline_input") or {}).get("entry_price"), "entry"),
        ((snap.get("discipline_computed") or {}).get("entry_price"), "entry"),
    )
    for value, source in candidates:
        try:
            if value is not None and float(value) > 0:
                return _round_to_tick(float(value), code), source
        except (TypeError, ValueError):
            continue
    return None, "missing"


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
                  mode: str = "simulation", price: Optional[float] = None,
                  test_bypass: Any = False,
                  confirm: Any = False) -> Dict[str, Any]:
    """按指定引擎下单并回执。mode=simulation 默认，绝不默认实盘。

    ``test_bypass`` 仅在配置 + confirm 三重显式同时满足时生效，只跳时段与
    空头 0% 两条闸；其余纪律/风控/预检全部保留。
    """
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
    if eng in ("iquant", "goldminer", "tdx_tq", "ths_ui") and not code[:6].isdigit():
        return {"ok": False, "error": "股票代码必须是 6 位数字"}

    # 数量只认生成端按 v1.2 仓位/账户资金算出的值；不再兜底 100 股，
    # 否则任何绕过纪律闸写入的命令单都能以固定数量下单，造成仓位失控。
    try:
        snap = json.loads(r.snapshot) if r.snapshot else {}
        qty = int(snap.get("quantity") or 0)
    except (ValueError, TypeError):
        snap, qty = {}, 0
    if qty < 100 or qty % 100 != 0:
        return {"ok": False, "error": "命令单缺少合法的 v1.2 计算数量（须为 100 股整数倍且≥100 股）"}

    bypass_active, bypass_error = test_bypass_status(test_bypass, confirm)
    if test_bypass and not bypass_active:
        return {"ok": False, "error": bypass_error}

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
        # 分钟级执行的下单价：tdx/ths 的基准价（14:30 收线根）必须由真实通道取，
        # 因此这里只透传人工显式价，其余在建连后按「14:31–14:50 成交价口径」
        # 统一算出（基准价 + ±1 tick + 涨跌停/笼子夹取），并留痕到 snapshot。
        if eng in _PRICE_REQUIRED_ENGINES:
            explicit = None
            try:
                if price is not None and float(price) > 0:
                    explicit = round(float(price), 3)
            except (TypeError, ValueError):
                explicit = None
            return _execute_reserved(db, r, code, eng, mode, explicit, qty, snap,
                                     price_source="explicit" if explicit else "",
                                     test_bypass=bypass_active)
        price, price_source = _resolve_price(eng, code, price, snap)
        return _execute_reserved(db, r, code, eng, mode, price, qty, snap,
                                 price_source=price_source,
                                 test_bypass=bypass_active)
    finally:
        # 释放交易互斥占位：成功路径已把 submitted（live）落库，主链启动侧读 DB
        # 即可看到在途真单；失败路径释放，避免长时间占住键鼠档。
        mutex.release(token)


def _execute_reserved(db, r, code: str, eng: str, mode: str,
                      price, qty: int, snap: Dict[str, Any],
                      price_source: str = "explicit",
                      test_bypass: bool = False) -> Dict[str, Any]:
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
    gate = discipline.evaluate(db, gate_input, exclude_id=r.id,
                               test_bypass=test_bypass)
    if not gate.get("ok"):
        reason = gate.get("error") or "；".join(gate.get("violations") or [])
        return {"ok": False, "error": f"执行前纪律复核未通过：{reason}"}
    is_buy = str(r.signal_type or "").upper() in ("OPEN", "ADD")
    # 数量复核只对买入：卖出数量是处置意图（payload 给定），纪律闸不计算数量。
    if is_buy and int(gate["computed"]["quantity"]) != qty:
        return {"ok": False, "error": (
            f"执行前复核数量由 {qty} 变为 {gate['computed']['quantity']}，拒绝执行")}

    # 下单前利空复核（2026-12-02）：建单后名单可能已登记，此处是报单前最后一道闸。
    # 卖出/止损不拦（铁律：止损无条件执行），只拦 OPEN/ADD。
    if is_buy:
        try:
            from .chan_blacklist_service import is_blocked
            hit = is_blocked(code, str(r.trade_date))
        except Exception as exc:  # noqa: BLE001 读不到名单不阻断，但必须留原因
            hit = None
            logger.warning("缠论下单前利空复核读取名单失败 %s：%s", code, exc)
        if hit is not None:
            msg = (f"人工利空阻断：{code} 在名单内（{hit.get('reason')}；"
                   f"有效期：{hit.get('until_date') or '手动解除'}），拒绝报单")
            try:
                from . import chan_audit
                chan_audit.record(
                    db, chan_audit.ACTION_RISK_BLOCK, chan_audit.TARGET_SHEET,
                    int(r.id), label=f"{r.code} {r.signal_name} {r.signal_type}",
                    operator="chan_execution", reason=msg[:500],
                    detail={"stage": "execute_pre_order", "code": code,
                            "reason": hit.get("reason"),
                            "until_date": hit.get("until_date")})
                db.commit()
            except Exception:  # noqa: BLE001 审计失败不回滚拦截语义
                db.rollback()
            return {"ok": False, "rule": "blacklist_block", "error": msg,
                    "detail": {"stage": "execute_pre_order", "code": code,
                               "reason": hit.get("reason"),
                               "until_date": hit.get("until_date")}}

    if test_bypass:
        # 独立审计（2026-12-02）：只记录放行事实，不放宽任何其它闸。
        from . import chan_audit
        bp = gate.get("test_bypass") or {}
        detail = {
            "entry": f"POST /api/chan/sheet/{int(r.id)}/execute",
            "reason": str((snap.get("test_bypass") or {}).get("reason")
                          or r.note or "test_bypass"),
            "skipped": bp.get("skipped") or [],
            "code": code, "quantity": qty, "price": price,
            "time_window": gate.get("time_window"),
            "market": {"state": (gate.get("market") or {}).get("state"),
                       "cap": (gate.get("market") or {}).get("cap")},
            "computed": {"market_cap": gate["computed"].get("market_cap"),
                         "effective_market_cap": gate["computed"].get("effective_market_cap"),
                         "quantity": gate["computed"].get("quantity")},
        }
        chan_audit.record(
            db, action=chan_audit.ACTION_TEST_BYPASS,
            target_type=chan_audit.TARGET_SHEET, target_id=int(r.id),
            label=f"{r.code} {r.signal_name} {r.signal_type}",
            operator="chan_execution", reason=str(detail["reason"])[:500],
            detail=detail)
        snap["test_bypass"] = dict(detail, enabled=True)
        db.commit()

    try:
        # 账户绑定在构造前解析：下单、探测、守护必须落在同一个账户上
        acct = _account_binding(eng, mode)
        is_live = str(mode).lower() == "live"
        guard_on = is_live and probe.preflight_enabled()
        if guard_on:
            # 账户锁定闸先跑：未锁定在建连之前就拒绝（不占通道、不猜账号）
            gate = probe.account_gate(eng, mode, acct)
            if not gate.get("ok"):
                _note_preflight_block(db, r, gate)
                return {"ok": False, "rule": gate.get("rule"),
                        "error": gate.get("error"), "detail": gate.get("detail")}
        dispatcher = make_dispatcher(eng, mode=mode, session_id=0)
        # 执行前 fail-closed 校验（2026-12-01）：引擎在线 + 账户持仓事实。
        # 仿真不下真单，不查真账户（也不占通道）；实盘离线/状态未知一律拒绝。
        if guard_on:
            pf = probe.preflight(eng, mode, code, r.signal_type, qty,
                                 dispatcher=dispatcher, account=acct)
            if not pf.get("ok"):
                _note_preflight_block(db, r, pf)
                return {"ok": False, "rule": pf.get("rule"),
                        "error": pf.get("error") or "执行前校验未通过",
                        "detail": pf.get("detail")}
        # 当日不可成交闸（2026-12-01）：停牌 / 一字涨跌停当日没有对手盘，报出去
        # 只会挂在板上或被柜台拒；在建连之后、下单之前拦下，原因写 note + 审计。
        from . import chan_data_service as _data
        trad = _data.tradability(code, str(r.trade_date), r.name)
        if trad.get("known") and not trad.get("tradable"):
            msg = "当日不可成交拦截：%s（不下单，次日重评）" % (
                trad.get("reason") or trad.get("kind"))
            if msg not in str(r.note or ""):
                r.note = f"{msg}｜{r.note}" if r.note else msg
                try:
                    from . import chan_audit
                    chan_audit.record(
                        db, action=chan_audit.ACTION_TRADABILITY_BLOCK,
                        target_type=chan_audit.TARGET_SHEET, target_id=int(r.id),
                        label=f"{r.code} {r.signal_name} {r.signal_type}",
                        operator="chan_execution", reason=msg,
                        detail={"kind": trad.get("kind")})
                except Exception:  # noqa: BLE001  审计失败不影响拦截结论
                    pass
                db.commit()
            return {"ok": False, "rule": trad.get("kind") or "not_tradable",
                    "error": msg}

        # ---- 14:31–14:50 成交价口径（2026-12-01 定稿）----
        # 基准价 = 14:30 那根 30 分钟 bar 收盘（等价 14:31 首分钟开盘）；
        # 买 +1 tick / 卖 −1 tick；受当日涨跌停与连续竞价价格笼子夹取。
        # 取不到基准价 → fail-closed 拒单（绝不按 0 价或猜价报出去）。
        caliber = None
        direction = "buy" if str(r.signal_type or "").upper() in ("OPEN", "ADD") else "sell"
        if eng in _PRICE_REQUIRED_ENGINES:
            from . import chan_fill_price
            caliber = chan_fill_price.resolve(
                eng, code, direction, snap, explicit=price,
                dispatcher=dispatcher)   # 基准价一律取「执行当日」14:30 收线根
            if not caliber.get("ok"):
                return {"ok": False, "rule": "fill_price_unavailable",
                        "error": caliber.get("reason") or "成交价口径定价失败",
                        "detail": {"fill_caliber": caliber}}
            price = caliber["price"]
            price_source = _PRICE_SOURCE_OF.get(caliber.get("basis_source"), "caliber")

        order = OrderEvent(
            strategy_id=900001, portfolio_id=0, stock_code=code,
            trade_type=TradeType.BUY if direction == "buy" else TradeType.SELL,
            signal_type=SignalType.OPEN if direction == "buy" else SignalType.CLOSE,
            quantity=qty, price=Decimal(str(price)) if price else None,
            bar_time=datetime.now(), signal_name=r.signal_name,
        )
        # 2026-12-30 双桥价型契约：仅按**实际下发的价型**查 /ping price_types。
        # 有显式价 → limit（QMT prType=11 按审批价、掘金原生限价）；
        # 无价 → 不传 price_type，由桥缺省处理（QMT opponent / 掘金本地拒无价 limit），
        # 绝不发双桥均不支持的 price_type="market"。
        result = dispatcher.place_order(order, **_bridge_order_kwargs(dispatcher, price))
        # 弹窗填单（缠论实盘）：
        # - pending_send：auto_send=false / 自动点发送失败，委托行已在「交易信号」
        #   窗口、等人工点『发送』，不是「已提交柜台」，落 pending_send 等守护认领；
        # - batch_queued：batch_auto 已推入翻页队列、等待一次底栏『全部发送』
        #   二次确认，此刻尚未报柜台，命令单进 submitted 由守护按柜台委托回填。
        submit_state = str(getattr(dispatcher, "last_submit_state", "") or "")
        if submit_state == "pending_send":
            return _record_pending_send(
                db, r, eng, mode, code, direction, qty, price, price_source,
                snap, acct, dict(getattr(dispatcher, "last_pending_detail", {}) or {}),
                caliber)
        if not _transition(r, "submitted"):
            return {"ok": False, "error": f"状态 {r.status} 不可提交"}
        r.engine = eng
        if submit_state == "batch_queued":
            note = ("通达信批量队列已入队：待队列稳定后点一次底栏『全部发送』"
                    "二次确认（此刻尚未报柜台）")
            r.note = f"{note}｜{r.note}" if r.note else note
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
        # 下单价与来源留痕：守护追价以 last_order_price 为基准（每次 ±1 tick 递进），
        # 复盘可查「这一单挂的是判定价还是人工价」。
        snap["execution_price"] = float(price) if price else None
        snap["price_source"] = price_source
        # 成交价口径全量留痕（基准价来源/加价档位/追价上限/放弃时点/夹取明细），
        # 事后核对「这一单为什么挂这个价」只看这一个字段即可。
        if caliber:
            snap["fill_caliber"] = caliber
        if price:
            snap["last_order_price"] = float(price)
        # 账户指纹：守护据此发现「提交后账户被换掉」，杜绝跨账户串单
        if acct:
            snap["account_key"] = acct.get("key")
            snap["account_label"] = acct.get("label")
            snap["account_source"] = acct.get("source")
        r.snapshot = json.dumps(snap, ensure_ascii=False)
        r.submitted_at = datetime.utcnow()
        db.commit()
        # 成交价口径事件（2026-12-01）：基准价来源/加价档位/追价次数/放弃时点
        # 逐单落事件，事后只看事件流也能还原「为什么挂这个价」。
        if caliber:
            try:
                from . import chan_audit
                chan_audit.record(
                    db, action=chan_audit.ACTION_FILL_CALIBER,
                    target_type=chan_audit.TARGET_SHEET, target_id=int(r.id),
                    label=f"{code} {r.signal_name} {r.signal_type}",
                    operator="chan_execution", reason=chan_fill_price.describe(caliber),
                    detail={"engine": eng, "mode": mode, "price": price,
                            "price_source": price_source,
                            "fill_caliber": caliber})
            except Exception:  # noqa: BLE001  审计失败不影响执行
                pass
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
        dispatcher = locals().get("dispatcher")
        popup_detail = dict(getattr(dispatcher, "last_pending_detail", {}) or {})
        if str(getattr(dispatcher, "last_submit_state", "") or "") == "popup_unavailable":
            # 弹窗不可用（空壳拒绝 / 推后等窗口超时）：必须把原因写进 note+审计，
            # 不允许只回一句泛化错误——否则页面与事后核对都看不到真实原因。
            _note_exec_failure(
                db, r, str(getattr(dispatcher, "last_error", "") or exc))
        return {"ok": False, "error": f"执行失败：{exc}",
                "popup": popup_detail}


_MUTEX_NOTE_TAG = "交易互斥拦截"
_PREFLIGHT_NOTE_TAG = "执行前校验拦截"


def _note_exec_failure(db, r, msg: str) -> None:
    """执行失败留痕：原因写命令单 note + 审计（同因去重，不静默）。

    主要覆盖弹窗链路失败（窗口空壳拒绝 / 推送后等窗口超时）：order_stock 可能
    已被客户端受理，此时既不能当 pending_send 成功，也不能只回泛化错误。
    """
    text = str(msg or "").strip()
    if not text:
        return
    line = "执行失败：%s" % text
    try:
        if line[:120] in str(r.note or ""):
            return
        r.note = (f"{line}｜{r.note}" if r.note else line)[:1000]
        from . import chan_audit
        chan_audit.record(
            db, action=chan_audit.ACTION_POPUP_FAIL,
            target_type=chan_audit.TARGET_SHEET, target_id=int(r.id),
            label=f"{r.code} {r.signal_name} {r.signal_type}",
            operator="chan_execution", reason=line,
            detail={"error": text, "stage": "execute"})
        db.commit()
    except Exception:  # noqa: BLE001 — 留痕失败不得改变执行结论
        pass


def _record_pending_send(db, r, eng: str, mode: str, code: str, direction: str,
                         qty: int, price: Optional[float], price_source: str,
                         snap: Dict[str, Any], acct: Dict[str, Any],
                         popup: Dict[str, Any], caliber: Optional[dict]) -> Dict[str, Any]:
    """落「弹窗已填单、等人工点发送」状态（approved → pending_send）。

    **不是**成交、**不是**柜台在途：订单行仍在客户端「交易信号」窗口，只有人
    点了『发送』才真正报柜台。这里必须保留完整口径 + 窗口原因，供人工核对与
    重试；14:50 前未发送由守护撤掉残留行，绝不静默当成功。
    """
    from . import chan_audit

    if not _transition(r, "pending_send"):
        return {"ok": False, "error": f"状态 {r.status} 不可进入待发送"}
    r.engine = eng
    snap = dict(snap or {})
    snap["execution_mode"] = str(mode)
    snap["execution_price"] = float(price) if price else None
    snap["price_source"] = price_source
    if caliber:
        snap["fill_caliber"] = caliber
    if price:
        snap["last_order_price"] = float(price)
    if acct:
        snap["account_key"] = acct.get("key")
        snap["account_label"] = acct.get("label")
        snap["account_source"] = acct.get("source")
    snap["popup"] = dict(popup or {})
    snap["popup_state"] = "pending_send"
    r.snapshot = json.dumps(snap, ensure_ascii=False)
    note = "通达信弹窗已填单：等待人工点『发送』（%s）" % (
        (popup or {}).get("reason") or "代码/价格/数量已填好")
    r.note = f"{note}｜{r.note}" if r.note else note
    try:
        chan_audit.record(
            db, action=chan_audit.ACTION_POPUP_PUSH,
            target_type=chan_audit.TARGET_SHEET, target_id=int(r.id),
            label=f"{code} {r.signal_name} {r.signal_type}",
            operator="chan_execution", reason=note,
            detail={"engine": eng, "mode": mode, "direction": direction,
                    "quantity": qty, "price": price,
                    "price_source": price_source, "popup": popup,
                    "fill_caliber": caliber})
    except Exception:  # noqa: BLE001  审计失败不得改变状态
        pass
    db.commit()
    return {"ok": True, "status": "pending_send", "engine": eng,
            "price": price, "quantity": qty, "popup": popup,
            "fill_caliber": caliber,
            "message": "已在通达信「交易信号」窗口填好本单，请人工点『发送』"}


def retry_pending_send(sheet_id: int, db, dispatcher=None,
                       auto_send: Optional[bool] = None) -> Dict[str, Any]:
    """重试一张 pending_send 单：先看行在不在，再决定认领 / 补点 / 重新推送。

    口径（安全优先，宁可停下等人也不重复报单）：
      1. 行已消失 → 柜台查到本单 → submitted（人已点过『发送』）；
      2. 行已消失 → 柜台查无此单 → 仍可重试时**重新推送一次**（旧行已不在，
         不会残留两行）；已过放弃时点 → canceled；
      3. 行仍在待发送 → auto_send 打开才补点『发送』，否则如实回报「等人工」；
      4. 行状态不可判（窗口缺失/遮挡/OCR 不可读）→ 回报原因，不改状态。
    """
    from core.models import ChanOrderSheet
    from . import chan_audit, chan_fill_price

    r = db.get(ChanOrderSheet, sheet_id)
    if r is None:
        return {"ok": False, "error": f"命令单 #{sheet_id} 不存在"}
    if str(r.status or "") != "pending_send":
        return {"ok": False, "error": f"状态 {r.status} 不是待发送（pending_send），无需重试"}
    try:
        snap = json.loads(r.snapshot) if r.snapshot else {}
    except (ValueError, TypeError):
        snap = {}
    popup = dict(snap.get("popup") or {})
    if not popup:
        return {"ok": False, "error": "命令单缺少弹窗明细，无法重试（请人工核对柜台）"}

    eng = str(r.engine or "") or "tdx_tq"
    mode = str(snap.get("execution_mode") or "live")
    try:
        d = dispatcher or make_dispatcher(eng, mode=mode, session_id=0)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"通道不可用，无法重试：{exc}"}

    sent_at = None
    raw = str(popup.get("sent_at") or "")
    if raw:
        try:
            sent_at = datetime.fromisoformat(raw)
        except ValueError:
            sent_at = None
    state = None
    fn = getattr(d, "pending_row_state_of", None)
    if callable(fn):
        state = fn(popup.get("code"), popup.get("direction"),
                   int(popup.get("volume") or 0), float(popup.get("price") or 0),
                   sent_at)

    if state == "absent":
        ref = ""
        find = getattr(d, "find_submitted_ref", None)
        if callable(find):
            try:
                ref = str(find(popup) or "")
            except Exception:  # noqa: BLE001
                ref = ""
        if ref:
            if not _transition(r, "submitted"):
                return {"ok": False, "error": f"状态 {r.status} 不可提交"}
            r.order_ref = ref
            r.submitted_at = datetime.utcnow()
            snap["popup_state"] = "sent"
            r.snapshot = json.dumps(snap, ensure_ascii=False)
            db.commit()
            return {"ok": True, "status": "submitted", "order_ref": ref,
                    "message": "人工已点『发送』，柜台委托已认领"}
        cfg = chan_fill_price.config()
        hm = (datetime.now().hour, datetime.now().minute)
        give_up = _parse_hm(cfg.get("give_up_at"), (14, 50))
        if hm >= give_up:
            if _transition(r, "canceled"):
                snap["popup_state"] = "canceled_after_give_up"
                r.snapshot = json.dumps(snap, ensure_ascii=False)
                _note_pending(db, r, "待发送行已消失且柜台无此单（已过放弃时点），收敛 canceled")
                db.commit()
                return {"ok": True, "status": "canceled",
                        "message": "已过 14:50 放弃时点，本单不重推、次日重评"}
            return {"ok": False, "error": f"状态 {r.status} 不可撤销"}
        # 旧行已不在、柜台也无此单 → 重新推送一次（不会残留两行）
        return _repush_pending(db, r, d, eng, mode, snap, popup)

    if state == "pending":
        allow = bool(getattr(d, "_auto_confirm_dialog", False)) if auto_send is None \
            else bool(auto_send)
        if not allow:
            return {"ok": False, "status": "pending_send", "state": "pending",
                    "error": "行仍在「交易信号」窗口待发送：请人工点『发送』，"
                             "或显式开启自动点发送后重试"}
        click = getattr(d, "click_pending_popup", None)
        if not callable(click):
            return {"ok": False, "error": "该通道不支持自动点发送"}
        out = click(popup)
        if not out.get("ok"):
            _note_pending(db, r, "自动点『发送』未成功：%s" % out.get("detail"))
            db.commit()
            return {"ok": False, "status": "pending_send",
                    "error": out.get("detail") or "自动点『发送』未成功"}
        ref = str(out.get("ref") or "")
        if not ref:
            _note_pending(db, r, "已点『发送』但委托表未认领：%s" % out.get("detail"))
            db.commit()
            return {"ok": False, "status": "pending_send",
                    "error": "已点『发送』但委托表未出现该单，保持待发送等下一轮认领"}
        if not _transition(r, "submitted"):
            return {"ok": False, "error": f"状态 {r.status} 不可提交"}
        r.order_ref = ref
        r.submitted_at = datetime.utcnow()
        snap["popup_state"] = "sent"
        r.snapshot = json.dumps(snap, ensure_ascii=False)
        db.commit()
        from .chan_order_worker import ensure_started
        ensure_started()
        return {"ok": True, "status": "submitted", "order_ref": ref,
                "message": "已自动点『发送』并认领柜台委托"}

    reason = ("窗口缺失/被遮挡/OCR 不可读，无法判断本单行状态"
              if state == "unknown" else "无法读取「交易信号」窗口行状态")
    _note_pending(db, r, "重试未执行：%s" % reason)
    db.commit()
    return {"ok": False, "status": "pending_send", "state": state, "error": reason}


def _parse_hm(text, default) -> tuple:
    try:
        parts = str(text or "").split(":")
        return (int(parts[0]), int(parts[1]))
    except (ValueError, IndexError, TypeError):
        return default


def _note_pending(db, r, msg: str) -> None:
    """pending_send 的自有备注（同因去重，避免守护每轮刷屏）。"""
    prefix = "待发送："
    line = f"{prefix}{msg}"[:400]
    note = str(r.note or "")
    if line in note:
        return
    r.note = f"{line}｜{note}" if note else line


def _repush_pending(db, r, dispatcher, eng: str, mode: str,
                    snap: Dict[str, Any], popup: Dict[str, Any]) -> Dict[str, Any]:
    """旧行已消失且柜台无单：重新推送一次弹窗填单（同一张命令单，不新建单）。"""
    from core.engine.event import OrderEvent, SignalType, TradeType
    from . import chan_audit

    code = str(r.code)
    direction = "buy" if str(r.signal_type or "").upper() in ("OPEN", "ADD") else "sell"
    try:
        qty = int((snap.get("quantity") or 0))
        price = float(snap.get("execution_price") or 0) or None
    except (TypeError, ValueError):
        return {"ok": False, "error": "命令单缺少数量/价格，无法重新推送"}
    if qty <= 0:
        return {"ok": False, "error": "命令单缺少合法数量，无法重新推送"}
    order = OrderEvent(
        strategy_id=900001, portfolio_id=0, stock_code=code,
        trade_type=TradeType.BUY if direction == "buy" else TradeType.SELL,
        signal_type=SignalType.OPEN if direction == "buy" else SignalType.CLOSE,
        quantity=qty, price=Decimal(str(price)) if price else None,
        bar_time=datetime.now(), signal_name=r.signal_name,
    )
    try:
        dispatcher.place_order(order)
    except Exception as exc:  # noqa: BLE001
        _note_pending(db, r, "重新推送失败：%s" % exc)
        db.commit()
        return {"ok": False, "error": f"重新推送失败：{exc}"}
    if str(getattr(dispatcher, "last_submit_state", "") or "") != "pending_send":
        # 通道直接回执成功（受理即报出）：按 submitted 收口，委托号以柜台回查为准
        if _transition(r, "submitted"):
            find = getattr(dispatcher, "find_submitted_ref", None)
            ref = ""
            if callable(find):
                try:
                    ref = str(find(popup) or "")
                except Exception:  # noqa: BLE001
                    ref = ""
            r.order_ref = ref
            r.submitted_at = datetime.utcnow()
            snap["popup_state"] = "sent"
            r.snapshot = json.dumps(snap, ensure_ascii=False)
            db.commit()
            return {"ok": True, "status": "submitted",
                    "message": "重新推送后通道直接受理，已收口 submitted"}
        return {"ok": False, "error": f"状态 {r.status} 不可提交"}
    new_popup = dict(getattr(dispatcher, "last_pending_detail", {}) or {})
    snap["popup"] = new_popup
    snap["popup_state"] = "pending_send"
    snap["popup_retries"] = int(snap.get("popup_retries") or 0) + 1
    r.snapshot = json.dumps(snap, ensure_ascii=False)
    _note_pending(db, r, "已重新推送弹窗（旧行已消失，第 %s 次）"
                  % snap["popup_retries"])
    try:
        chan_audit.record(
            db, action=chan_audit.ACTION_POPUP_PUSH,
            target_type=chan_audit.TARGET_SHEET, target_id=int(r.id),
            label=f"{code} {r.signal_name} {r.signal_type}",
            operator="chan_retry", reason="重新推送弹窗填单",
            detail={"engine": eng, "mode": mode, "retry": snap["popup_retries"],
                    "popup": new_popup})
    except Exception:  # noqa: BLE001
        pass
    db.commit()
    return {"ok": True, "status": "pending_send", "popup": new_popup,
            "message": "已重新推送弹窗，请人工点『发送』"}


def _note_preflight_block(db, r, pf: Dict[str, Any]) -> None:
    """把执行前校验的可读原因写进命令单 note（可见、可审计；同因去重）。

    与交易互斥留痕同口径：命令单表无 live_session_id 外键，不能写主链决策事件。
    """
    try:
        text = f"{_PREFLIGHT_NOTE_TAG}：{pf.get('error') or '未通过'}"
        if _PREFLIGHT_NOTE_TAG in str(r.note or "") and text[:120] in str(r.note or ""):
            return
        r.note = (((str(r.note) + "；") if r.note else "") + text)[:500]
        db.commit()
    except Exception:  # noqa: BLE001 — 留痕失败不得改变拦截结论
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass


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


# ---------------------------------------------------------------------------
# frozen 核销（2026-12-09）：人工触发，先查柜台事实再分流，绝不一律撤销。
#
# 死链背景：frozen 原为终态（无出边、不可删、不可归档），收盘冻结的买单永久滞留，
# 注释写「次日人工核对柜台」但系统内没有对应操作。修复只开放两条有事实依据的出边，
# 且不开放 frozen → submitted（柜台可能仍在途，自动复活会重复报单）。
# ---------------------------------------------------------------------------

#: 冻结核销审计动作（沿用 chan_audit 的字符串常量风格，无需改审计模块）
ACTION_FROZEN_RECONCILE = "frozen_reconcile"
_FROZEN_NOTE_TAG = "冻结单核销"


def _frozen_note(db, r, msg: str) -> None:
    text = f"{_FROZEN_NOTE_TAG}：{msg}"
    if _FROZEN_NOTE_TAG in str(r.note or "") and text[:100] in str(r.note or ""):
        return
    r.note = (((str(r.note) + "｜") if r.note else "") + text)[:600]


def _frozen_audit(db, r, operator: str, outcome: str, reason: str,
                  detail: Dict[str, Any]) -> None:
    from . import chan_audit
    try:
        chan_audit.record(
            db, action=ACTION_FROZEN_RECONCILE,
            target_type=chan_audit.TARGET_SHEET, target_id=int(r.id),
            label=f"{r.code} {r.signal_name} {r.signal_type}",
            operator=operator or "chan_reconcile",
            reason=f"冻结单核销[{outcome}]：{reason}", detail=detail)
    except Exception:  # noqa: BLE001 — 审计失败不得改变核销结论
        logger.warning("冻结核销审计写入失败 sheet#%s outcome=%s",
                       getattr(r, "id", "?"), outcome)


def reconcile_frozen_sheet(sheet_id: int, db, dispatcher=None,
                           operator: str = "", confirm: bool = False,
                           now: Optional[datetime] = None) -> Dict[str, Any]:
    """冻结单核销：先查柜台事实，再按事实分流（人工触发，安全优先）。

    三条分流（绝不折叠成「一律撤销」）：
      1. 柜台有成交（全成 / 部成后撤带成交）→ 回填写 ``filled``，
         ``_positions_from_filled`` 正常纳入持仓；
      2. 柜台查无此单 / 已撤 / 废单 → 须 ``confirm=True``（前端二次确认）
         才转 ``canceled``，不补记持仓；
      3. 柜台仍有在途委托 → **保持 frozen**，只写审计+备注提示人工处理，
         不自动撤单、不改状态。

    交叉校验：委托表查不到本单时，仍查 ``/deals`` 成交明细；若有成交则走分支 1，
    防止「orders 已清但成交已发生」被误撤导致持仓漏计。

    非交易时段不建 dispatcher、不动柜台（沿用 worker ``in_live_session`` 约束），
    只返回提示；这样收市后误点不会抢占 TQ/同花顺终端。
    """
    from core.models import ChanOrderSheet
    from .chan_order_worker import (
        ST_CANCELED, ST_FILLED, ST_PARTIAL_CANCELED, ST_REJECTED,
        ST_ACTIVE, _deals_avg_price, _match_row, in_live_session,
    )
    from .chan_holdings_service import fill_sheet

    r = db.get(ChanOrderSheet, sheet_id)
    if r is None:
        return {"ok": False, "code": 404, "error": f"命令单 #{sheet_id} 不存在"}
    if str(r.status or "") != "frozen":
        return {"ok": False, "code": 409, "status": str(r.status or ""),
                "error": f"状态 {r.status} 不是冻结单（frozen），无需核销"}

    # 非交易时段不建 dispatcher、不碰柜台（避免半夜抢占 TQ/终端）
    if not in_live_session(now):
        return {"ok": False, "code": 409, "outcome": "outside_session",
                "status": "frozen",
                "error": ("非交易时段不核对柜台（避免占用 TQ/终端）："
                          "请在 09:25-11:35 或 12:55-15:05 操作")}

    try:
        snap = json.loads(r.snapshot) if r.snapshot else {}
    except (ValueError, TypeError):
        snap = {}
    qty_expected = int(snap.get("quantity") or 0)
    lock_price = float(snap.get("entry_price") or snap.get("price") or 0)
    eng = str(r.engine or "") or "tdx_tq"
    mode = str(snap.get("execution_mode") or "live")
    try:
        d = dispatcher or make_dispatcher(eng, mode=mode, session_id=0)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "code": 503, "error": f"通道不可用，无法核对柜台：{exc}"}

    try:
        rows = d.query_orders()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "code": 502, "error": f"柜台委托查询失败：{exc}"}

    row = _match_row(rows, r, qty_expected)
    status = int(row.get("status") or 255) if row else 255
    order_px = float(row.get("price") or 0) if row else 0.0
    filled_vol = int((row.get("filled_volume") or row.get("traded_volume") or 0)) if row else 0
    ref = str(r.order_ref or (row or {}).get("order_ref") or "")

    def _do_fill(qty: int, px: float, reason: str, src_status: int) -> Dict[str, Any]:
        qty = min(int(qty or 0), qty_expected) if qty_expected > 0 else int(qty or 0)
        if qty <= 0 or px <= 0:
            return {"ok": False, "code": 500, "outcome": "fill_invalid",
                    "status": "frozen",
                    "error": f"柜台成交数据不完整（qty={qty}, price={px}），需人工核对"}
        fr = fill_sheet(sheet_id, db, qty, px, ref or None)
        if not fr.get("ok"):
            return {"ok": False, "code": 409, "outcome": "fill_failed",
                    "status": "frozen", "error": fr.get("error") or "成交回填失败"}
        _frozen_note(db, r, f"{reason}，回填 {qty} 股 @ {px}（持仓按实际成交纳入）")
        _frozen_audit(db, r, operator, "filled", reason,
                      {"order_ref": ref, "status": src_status,
                       "filled_qty": qty, "filled_price": px})
        db.commit()
        return {"ok": True, "outcome": "filled", "status": "filled",
                "filled_qty": qty, "filled_price": px, "reason": reason,
                "message": (f"柜台{reason}，已回填 {qty} 股 @ {px}；"
                            f"持仓已按实际成交纳入")}

    # ---- 分流 1：委托表有成交（全成 / 部成后撤带成交）----
    if status == ST_FILLED or (status in (ST_PARTIAL_CANCELED, ST_CANCELED) and filled_vol > 0):
        px = _deals_avg_price(d, r, order_px or lock_price)
        reason = "柜台全成" if status == ST_FILLED else "柜台部成后撤（余量不追价）"
        return _do_fill(filled_vol or qty_expected, px, reason, status)

    # ---- 分流 3：柜台仍在途 → 保持冻结 ----
    if row is not None and status in ST_ACTIVE:
        _frozen_note(db, r, f"柜台仍有在途委托（status={status}），保持冻结、不自动撤单")
        _frozen_audit(db, r, operator, "still_active",
                      "柜台仍有在途委托，保持冻结",
                      {"order_ref": ref, "status": status})
        db.commit()
        return {"ok": True, "outcome": "still_active", "status": "frozen",
                "status_code": status, "reason": "柜台仍有在途委托",
                "message": ("柜台委托仍在途（status=%s），已保持冻结并留审计；"
                            "请人工到柜台处理，系统不自动撤单" % status)}

    # ---- 分流 2：委托表无单/已撤/废单 → 先交叉查成交明细，防持仓漏计 ----
    try:
        deals = (d.query_deals(ref) if ref else d.query_deals()) or []
    except Exception:  # noqa: BLE001
        deals = []
    deal_qty = 0
    for item in deals:
        try:
            deal_qty += int(item.get("volume") or item.get("traded_volume") or 0)
        except (TypeError, ValueError):
            continue
    if deal_qty > 0:
        px = _deals_avg_price(d, r, order_px or lock_price)
        return _do_fill(deal_qty, px, "委托表无单但成交明细有成交", status)

    if row is None:
        reason = "柜台查无此单（委托已失效）"
    elif status == ST_REJECTED:
        reason = "柜台废单（status=57）"
    else:
        reason = f"柜台已撤且无成交（status={status}）"

    if not confirm:
        # 未确认为正常结论（不是失败），outcome 必须随 data 回前端供二次确认
        return {"ok": True, "outcome": "needs_confirm", "status": "frozen",
                "reason": reason,
                "message": (f"{reason}；确认撤销后转 canceled、不补记持仓。"
                            "请人工核对柜台后二次确认")}

    if not _transition(r, "canceled"):
        return {"ok": False, "code": 409, "status": str(r.status or ""),
                "error": f"状态 {r.status} 不允许转 canceled"}
    _frozen_note(db, r, f"{reason}，经人工确认撤销（无成交，不补记持仓）")
    _frozen_audit(db, r, operator, "canceled", reason,
                  {"order_ref": ref, "status": status, "confirmed": True})
    db.commit()
    return {"ok": True, "outcome": "canceled", "status": "canceled",
            "reason": reason,
            "message": f"{reason}，已撤销冻结单（无成交，不补记持仓）"}
