"""缠论 v1.2 持仓期止盈止损监控（独立线）。

数据源只用独立线 chan_order_sheet 的已成交单（status=filled），绝不读平台主链
live_trades / LiveEngine 持仓。判据全部跑在 vendored 子进程里（holdings.py），
本服务只做持仓聚合与结果序列化，不含任何纪律数字。

成交回执：fill_sheet 把 submitted → filled 并写回 broker_order_id / filled_qty /
filled_price，同时复用平台 FileHandoff 落一条执行回执（session_id=900001，与
主链 session 隔离），使成交有可追溯的指令/回执链。
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .chan_engine_runner import run_holdings
from .adapter import D
from .chan_codes import norm_code

logger = logging.getLogger("core.chan.holdings")

# 独立线专用 session，避免与主链 FileHandoff 目录串线
_HANDOFF_SESSION = 900001

# 成型根告警节流：同一标的、同一档次（止损类别/止盈动作）当日只提醒一次。
_forming_seen_day: Optional[str] = None
_forming_seen: set = set()


def _forming_alert_is_new(day: date, code: str, level: str) -> bool:
    """成型根告警节流：同 code 同档次当日不重复刷（进程内去重）。"""
    global _forming_seen_day, _forming_seen
    key = str(day)
    if _forming_seen_day != key:
        _forming_seen_day, _forming_seen = key, set()
    sig = f"{norm_code(code)}|{level}"
    if sig in _forming_seen:
        return False
    _forming_seen.add(sig)
    return True


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return date(1900, 1, 1)


def _today() -> date:
    """「今天」按上海口径（带动边界：PIT 截断日 / T+1 / 月度回撤月份）。

    不用 ``date.today()``：UTC 部署机上 08:00 前它会退回前一天，把昨日的持仓判定
    当成新的一天（T+1 误放行、月末回撤算到上月）。
    """
    from core.engine.live.timing import today_shanghai
    return today_shanghai()


# ---------------- 移动止盈线持久化（stage>=2 余仓移动止损） ----------------

def _state_path() -> Path:
    """移动止盈线台账（code → 线价）。落盘而非进程内：重启后余仓移动止损仍生效。"""
    try:
        from core.config import app_root
        return Path(app_root()) / "data" / "chan" / "holdings_state.json"
    except Exception:  # noqa: BLE001
        return Path("data") / "chan" / "holdings_state.json"


def _load_stop_lines() -> Dict[str, Dict[str, float]]:
    """读已落盘的移动止盈线（缺失/损坏一律当无，绝不当成 0 价去触发）。"""
    try:
        payload = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    out: Dict[str, Dict[str, float]] = {}
    for code, item in (payload or {}).items():
        try:
            line = float((item or {}).get("stop_line") or 0)
            entry = float((item or {}).get("entry_price") or 0)
        except (TypeError, ValueError, AttributeError):
            continue
        if line > 0:
            out[norm_code(code)] = {"stop_line": line, "entry_price": entry}
    return out


def _persist_stop_lines(rows: List[Dict[str, Any]],
                        keep: Optional[set] = None) -> None:
    """把本轮判据算出的移动止盈线落盘；**只上不下**（与 update_stop_line 同口径）。

    ``keep`` 给定时顺带裁剪台账：只保留当前 stage>=2 的标的，避免旧持仓（已清仓
    或重新建仓）留下的高线在新持仓上立刻触发移动止损。
    """
    current = _load_stop_lines()
    changed = False
    if keep is not None:
        pruned = {c: v for c, v in current.items() if c in keep}
        if pruned != current:
            current, changed = pruned, True
    for row in rows or []:
        code = norm_code(row.get("code") or "")
        try:
            line = float(row.get("stop_line") or 0)
            entry = float(row.get("entry_price") or 0)
        except (TypeError, ValueError):
            continue
        old = current.get(code) or {}
        if line > 0 and line > float(old.get("stop_line") or 0) + 1e-9:
            current[code] = {"stop_line": round(line, 3), "entry_price": round(entry, 3)}
            changed = True
    if not changed:
        return
    try:
        path = _state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {code: {**item,
                          "updated_at": datetime.now().isoformat(timespec="seconds")}
                   for code, item in current.items()}
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:  # 落盘失败不改变本次判定结论
        logger.warning("缠论移动止盈线落盘失败：%s", exc)


def run_holdings_stateful(positions: List[Dict[str, Any]],
                          asof: Optional[str] = None,
                          expected_bar: Optional[str] = None) -> Dict[str, Any]:
    """带移动止盈线台账的持仓判定：先注入已落盘的线，再把新线落盘。

    vendored ``update_stop_line`` 只在「持有」分支算线，而线本身没有任何持久化：
    此前 ``_positions_from_filled`` 恒给 ``stop_line=0`` → stage>=2 的余仓
    （20%）移动止损（跌破 MA5 / 回撤 1.5ATR）永远不触发，只剩初始止损兜底，
    浮盈保护等于不存在。这里按 code 持久化，且只上不下。

    只对 ``tp_stage >= 2`` 的标的读写：移动止盈线只在这个阶段被消费，其它阶段
    读写它既无意义、又会把「无持仓相关状态」写进台账。台账按 code + 建仓均价
    归属：同一代码清仓后重新建仓（均价不同）时旧线作废，不会误触发。
    """
    def _code_of(pos: Dict[str, Any]) -> str:
        return norm_code(pos.get("code") or "")

    tail = [p for p in (positions or []) if int(p.get("tp_stage") or 0) >= 2]
    if tail:
        lines = _load_stop_lines()
        for pos in tail:
            saved = lines.get(_code_of(pos)) or {}
            entry = float(pos.get("entry_price") or 0)
            saved_entry = float(saved.get("entry_price") or 0)
            if entry > 0 and saved_entry > 0 and abs(entry - saved_entry) > 0.01:
                continue   # 旧持仓的线，不能套到新持仓上
            if float(saved.get("stop_line") or 0) > float(pos.get("stop_line") or 0):
                pos["stop_line"] = float(saved["stop_line"])
    result = run_holdings(positions, asof=asof, expected_bar=expected_bar)
    if tail:
        codes = {_code_of(p) for p in tail}
        _persist_stop_lines([r for r in (result.get("rows") or [])
                             if norm_code(r.get("code") or "") in codes],
                            keep=codes)
    return result


def _handoff_write_result(sheet) -> None:
    """复用平台 FileHandoff 落一条独立线执行回执（失败不阻断主流程）。"""
    try:
        from core.engine.live.file_handoff import FileHandoff
        fh = FileHandoff("data/chan", _HANDOFF_SESSION)
        fh.write_result({
            "order_id": f"chan-{sheet.id}",
            "sheet_id": sheet.id,
            "code": str(sheet.code),
            "status": "filled",
            "filled_qty": int(sheet.filled_qty or 0),
            "filled_price": float(sheet.filled_price or 0),
            "broker_order_id": sheet.broker_order_id,
            "signal_name": sheet.signal_name,
            "trade_date": str(sheet.trade_date),
        })
    except Exception:  # noqa: BLE001
        # 回执写盘失败不改变订单状态；orders/results.jsonl 仅作审计补充
        pass


def fill_sheet(sheet_id: int, db, filled_qty: int, filled_price: float,
               broker_order_id: Optional[str] = None) -> Dict[str, Any]:
    """成交回执：submitted → filled，写入成交字段并落 FileHandoff 回执。

    2026-12-09：``frozen``（收盘冻结单）经柜台核销确认有成交后也走本入口
    （由 ``chan_execution_service.reconcile_frozen_sheet`` 调用），避免持仓漏计。
    手工回执仍只允许 submitted（见 API ``/sheet/{id}/fill`` 的状态校验）。
    """
    from core.models import ChanOrderSheet
    r = db.get(ChanOrderSheet, sheet_id)
    if r is None:
        return {"ok": False, "error": "命令单不存在"}
    if r.status not in ("submitted", "frozen"):
        return {"ok": False, "error": f"状态 {r.status} 不可回执，须先执行（approved→submitted）"}
    qty, price = int(filled_qty or 0), float(filled_price or 0)
    if qty <= 0 or price <= 0:
        return {"ok": False, "error": "成交数量与成交价必须 > 0"}
    snap = json.loads(r.snapshot) if r.snapshot else {}
    expected = int(snap.get("quantity") or 0)
    if expected > 0 and qty > expected:
        return {"ok": False, "error": f"成交数量 {qty} 超出命令单数量 {expected}"}
    r.status = "filled"
    r.filled_qty = qty
    r.filled_price = price
    if broker_order_id:
        r.broker_order_id = str(broker_order_id)
    db.commit()
    db.refresh(r)
    _handoff_write_result(r)
    return {"ok": True, "status": "filled", "sheet_id": sheet_id,
            "filled_qty": qty, "filled_price": price}


#: 命令单 signal_name（CHAN_B1…）→ vendored 买点中文口径。
#: vendored holdings 的「幅度兜底」按 `"一买" in buy_type` 取慎用买点幅度，
#: 直接传 CHAN_B1 会永远走主买点档（2.5pp 差），因此这里显式映射。
_BUY_TYPE_CN = {"CHAN_B1": "一买", "CHAN_B2": "二买",
                "CHAN_B2C": "类二买", "CHAN_B3": "三买"}


def _buy_type_cn(signal_name: Any) -> str:
    """signal_name → 中文买点类型（找不到时原样返回，不猜）。"""
    raw = str(signal_name or "").strip()
    cn = _BUY_TYPE_CN.get(raw.upper())
    return f"{cn}({raw})" if cn else raw


def _refresh_risk_flags(positions: List[Dict[str, Any]], asof: date) -> None:
    """持仓期利空标记：唯一来源 = 人工利空名单当前生效条目（+ 名称 ST）。

    读不到名单时如实写原因（`risk_flags_source`），不静默当作「无利空」。
    """
    from .chan_blacklist_service import risk_flags_of
    day = str(asof)[:10]
    for pos in positions:
        try:
            pos["risk_flags"] = risk_flags_of(pos.get("code"), day, pos.get("name"))
            pos["risk_flags_source"] = ("chan_blacklist(active)｜未命中"
                                        if not pos["risk_flags"]
                                        else "chan_blacklist(active)")
        except Exception as exc:  # noqa: BLE001 名单读不到不改变止损结论，但要留原因
            pos["risk_flags"] = []
            pos["risk_flags_source"] = f"人工利空名单读取失败：{exc}"


def _positions_from_filled(db, asof: date) -> List[Dict[str, Any]]:
    """按代码聚合独立线已成交单为持仓项（净头寸 > 0 才在持）。"""
    from core.models import ChanOrderSheet
    rows = (db.query(ChanOrderSheet)
            .filter(ChanOrderSheet.status == "filled")
            .filter(ChanOrderSheet.trade_date <= asof)
            .order_by(ChanOrderSheet.trade_date, ChanOrderSheet.id).all())
    by_code: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        code = norm_code(r.code)
        snap = json.loads(r.snapshot) if r.snapshot else {}
        comp = snap.get("discipline_computed") or {}
        qty = int(r.filled_qty or 0)
        price = float(r.filled_price or 0)
        is_buy = str(r.signal_type or "").upper() in ("OPEN", "ADD")
        pos = by_code.setdefault(code, {
            "code": code, "name": r.name, "quantity": 0, "orig_quantity": 0,
            "entry_price": 0.0,
            "entry_date": str(r.trade_date), "initial_stop": 0.0,
            "buy_low": float(snap.get("buy_low") or 0),
            "buy_type": _buy_type_cn(r.signal_name), "tp_stage": 0,
            "stop_line": 0.0,
            "risk_flags": snap.get("risk_flags") or [], "stop_pct": None,
            "risk_flags_source": None,
            # 文档缺口（2026-12-02）：档位（时间止损 3/5 日、档③ 保本）与目标失效线
            "tier": str(comp.get("tier") or ""),
            "target_invalid_below": snap.get("target_invalid_below"),
            "target1": snap.get("target1"), "target2": snap.get("target2"),
            "r1": snap.get("r1"), "r2": snap.get("r2"),
            # 持仓来源：命令单成交（外部持仓由 positions_for_risk 追加）
            "source": "chan",
        })
        if is_buy:
            # 加权平均成本
            total = pos["quantity"] + qty
            pos["entry_price"] = ((pos["entry_price"] * pos["quantity"] + price * qty) / total
                                  if total > 0 else pos["entry_price"])
            pos["quantity"] = total
            pos["orig_quantity"] += qty          # 分批止盈份额基准（原建仓股数）
            pos["entry_date"] = str(r.trade_date)
            pos["initial_stop"] = float(r.stop_price or comp.get("clipped_stop") or 0)
            if pos["buy_low"] <= 0:
                pos["buy_low"] = float(snap.get("buy_low") or 0)
            # 买点类型按「最近一次买入」的命令单口径更新（加仓可能换买点）
            pos["buy_type"] = _buy_type_cn(r.signal_name)
        else:
            pos["quantity"] -= qty
            sig = str(r.signal_name or "").upper()
            if sig in ("TP1", "TP2"):
                pos["tp_stage"] = 1 if sig == "TP1" else 2
            if "TAIL" in sig:
                pos["tp_stage"] = max(pos["tp_stage"], 2)
    out = [p for p in by_code.values() if p["quantity"] > 0]
    for p in out:
        # 止损幅度闭合（P2）：实盘用「真实止损价 / 成本」算 stop_pct，交给 vendored
        # 幅度兜底（止盈止损触发）与「0.6% 单笔风险」用同一个幅度。
        if p["entry_price"] > 0 and p["initial_stop"] > 0:
            p["stop_pct"] = round(
                (p["entry_price"] - p["initial_stop"]) / p["entry_price"], 6)
    _refresh_risk_flags(out, asof)
    return out


def _acct_external_positions(db, asof: date,
                             exclude: Optional[set] = None) -> List[Dict[str, Any]]:
    """柜台账户里「非缠论买入 + 已逐票授权」的外部持仓 → 持仓判定输入。

    口径（2026-12-02）：
      - 只有 ``chan_position_scope`` 里对**当前账户**显式授权（enabled=true）的
        代码才返回；未授权的只展示，绝不执行止盈止损、绝不生成命令单；
      - 柜台读失败（ok=False）返回空并记警告——**不回落**历史留档、平台实盘快照
        （``live_account_position_snapshots``）或任何其它来源来「补」出持仓；
      - 成本取柜台成本；无初始止损价（不伪造），vendored 侧只剩幅度兜底/20日线/
        量能/结构等判据，R 倍数分批止盈会如实报「缺少有效初始止损价」。
    """
    from . import chan_engine_probe as probe
    from .chan_position_scope import active_codes
    from .chan_codes import norm_code

    engine, mode = probe.default_engine(), probe.default_mode()
    try:
        allowed = active_codes(engine, mode)
    except Exception as exc:  # noqa: BLE001 — 授权台账读不到按「未授权」处理
        logger.warning("外部持仓授权台账读取失败：%s", exc)
        return []
    if not allowed:
        return []
    try:
        snap = probe.position_snapshot(engine, mode)
    except Exception as exc:  # noqa: BLE001
        logger.warning("外部持仓账户快照读取失败（不补历史持仓）：%s", exc)
        return []
    if not snap.get("ok"):
        logger.warning("外部持仓账户快照不可用（读失败≠空仓，本次不追加外部持仓）：%s",
                       snap.get("error"))
        return []
    skip = {norm_code(x) for x in (exclude or set())}
    names: Dict[str, str] = {}
    try:
        from .chan_universe_service import _name_map
        names = _name_map()
    except Exception:  # noqa: BLE001
        names = {}
    out: List[Dict[str, Any]] = []
    for r in snap.get("rows") or []:
        code = norm_code(r.get("code") or "")
        if len(code) != 6 or code in skip or code not in allowed:
            continue
        volume = int(r.get("volume") or 0)
        if volume <= 0:
            continue
        cost = float(r.get("cost") or 0)
        out.append({
            "code": code, "name": names.get(code) or None,
            "quantity": volume, "orig_quantity": volume,
            "entry_price": cost, "entry_date": "", "initial_stop": 0.0,
            "buy_low": 0.0, "buy_type": "外部持仓", "tp_stage": 0,
            "stop_line": 0.0, "risk_flags": [], "stop_pct": None,
            "source": "external", "external": True,
            "scope_authorized": True,
        })
    return out


def positions_for_risk(db, asof: date) -> List[Dict[str, Any]]:
    """进入风控的持仓 = 缠论命令单成交 + 已授权的账户外部持仓。

    未授权外部持仓不在其中（只展示，见 ``chan_account_holdings.view``）；
    外部持仓的授权状态每次现查台账，撤回后下一轮判定即不再包含。
    """
    positions = _positions_from_filled(db, asof)
    positions.extend(_acct_external_positions(
        db, asof, exclude={norm_code(p.get("code") or "") for p in positions}))
    return positions


def evaluate(db, asof: Optional[str] = None,
             expected_bar: Optional[str] = None) -> Dict[str, Any]:
    """评估独立线当前持仓的止盈止损信号（PIT 截断到 asof）。

    ``expected_bar``（"14:30" 等）透传到 vendored 判据：给定后要求逐票最后一根
    已收线根就是本边界根，否则该票返回 ``stale`` 行、**不下结论**（与买入侧
    14:30 判定的收线根新鲜度闸对称）。
    """
    day = _as_date(asof) if asof else _today()
    positions = _positions_from_filled(db, day)
    if not positions:
        return {"asof": str(day), "rows": [], "market_drop": None,
                "note": "独立线无已成交持仓；执行回执（submitted→filled）后出现"}
    result = run_holdings_stateful(positions, asof=str(day), expected_bar=expected_bar)
    return {
        "asof": str(day),
        "rows": result.get("rows") or [],
        "market_drop": result.get("market_drop"),
        "position_count": len(positions),
    }


# ---------------- 持仓期分批止盈自动化（2026-11-27） ----------------

def _pending_tp_sheet(db, code: str, signal_name: str):
    """同 code 同止盈/止损档的**未完结**单（draft/approved/submitted），不限当日。

    此前只挡「当日」未完结单：昨日没执行的 TP1 草稿今天不再被看见，会再生成一张
    TP1 → 同一档（原建仓 50%）可以被卖两次。档位去重必须跨日，直到那张单被
    执行/撤销/拒绝为止；被撤销或被拒的单不再挡（允许按当轮信号重新建单）。
    """
    from core.models import ChanOrderSheet
    return (db.query(ChanOrderSheet)
            .filter(ChanOrderSheet.code == norm_code(code))
            .filter(ChanOrderSheet.signal_name == signal_name)
            .filter(ChanOrderSheet.signal_type.in_(("REDUCE", "CLOSE")))
            .filter(ChanOrderSheet.status.in_(("draft", "approved", "submitted")))
            .order_by(ChanOrderSheet.id.desc())
            .first())


def _lot_floor(n: int) -> int:
    return max(0, int(n) // 100 * 100)


def auto_take_profit_sheets(db, asof: Optional[str] = None,
                            now_iso: Optional[str] = None,
                            expected_bar: Optional[str] = None) -> Dict[str, Any]:
    """持仓期分批止盈自动化：监控输出止盈/止损动作 → 自动生成对应份额的
    SELL 命令单（走同一确认/执行链；人工闸由 draft→approved 状态机保证）。

    映射（vendored holdings 判据 → 命令单）：
      - 止盈 partial（stage1）→ REDUCE/TP1，份额 = 原建仓股数 × first_fraction
      - 止盈 partial_2（stage2）→ REDUCE/TP2，份额 = 原建仓股数 × second_fraction
      - 止盈 full_clear → CLOSE/TAIL（已分批过）或 CLOSE/TP2（直接清仓止盈）
      - 止损（无条件执行铁律）→ CLOSE/SL 全清（仍需人工确认，零延迟草稿）
      - 警惕（caution）不自动生成——属观察提示，人工裁量

    成型根（``row.forming``）：判定价默认只用已闭合根（config
    ``chan.holdings_closed_bar_only``），成型根穿越阈值只产「成型根告警」事件
    （同 code 同档次当日节流一次），**不生成命令单、不下单**。

    份额基准 = 原建仓股数（orig_quantity），整手向下取整、夹 ≤ 当前净持仓；
    tp_stage 推进由已成交 TP1/TP2/TAIL 回执驱动（_positions_from_filled 读取），
    未完结单去重防重。止损/减仓豁免三步法闸与买入时段闸（纪律口径一致）。
    """
    from .chan_execution_service import create_sheet
    from core.engine.live.timing import now_shanghai

    day = _as_date(asof) if asof else _today()
    positions = positions_for_risk(db, day)
    if not positions:
        return {"ok": True, "asof": str(day), "created": [], "checked": 0,
                "forming_alerts": []}
    result = run_holdings_stateful(positions, asof=str(day), expected_bar=expected_bar)
    rows = result.get("rows") or []
    tp = D._cfg.get("take_profit") or {}
    f1 = float(tp.get("first_fraction") or 0.5)
    f2 = float(tp.get("second_fraction") or 0.3)
    total_asset = _account_total_asset()
    now_str = now_iso or now_shanghai().isoformat()
    created, skipped, forming_alerts = [], [], []
    for row in rows:
        code = norm_code(row.get("code") or "")
        signal = str(row.get("signal") or "")
        action = str(row.get("action") or "")
        net = int(row.get("quantity") or 0)
        orig = int(row.get("orig_quantity") or net)
        if row.get("forming"):
            # 成型根只提醒：绝不生成命令单（同 code 同档次当日节流一次）
            level = str(row.get("level") or "成型根")
            if not _forming_alert_is_new(day, code, level):
                continue
            forming_alerts.append({
                "code": code, "name": row.get("name"), "level": level,
                "signal": signal, "action": "仅提醒（未执行）",
                "price": row.get("price"), "detail": row.get("detail"),
                "forming": True, "not_executed": True,
            })
            logger.warning("缠论持仓成型根告警（未执行）%s %s：%s",
                           code, level, row.get("detail"))
            continue
        if row.get("stale"):
            # 收线根新鲜度闸：本轮缓存里该票最后一根不是本边界根 → 不下结论、
            # 不建单（原因写进 skipped，页面可见），等下一个 30 分钟边界重判。
            skipped.append({"code": code, "stale": True,
                            "reason": str(row.get("detail") or "收线根未就绪（stale）"),
                            "plan": "跳过（不下结论）"})
            continue
        if net < 100:
            continue
        stage = int(row.get("tp_stage") or 0)
        if signal == "止盈" and action == "减仓50%":
            plan = ("REDUCE", "TP1", _lot_floor(min(orig * f1, net)))
        elif signal == "止盈" and action == "再减30%":
            plan = ("REDUCE", "TP2", _lot_floor(min(orig * f2, net)))
        elif signal == "止盈" and action == "清仓止盈":
            plan = ("CLOSE", "TAIL" if stage >= 2 else "TP2", net)
        elif signal in ("时间止损", "假突破") and action == "减半":
            # 文档缺口（2026-12-02）：时间止损/假突破 → 减半（独立批次名，避免与TP1去重冲突）
            plan = ("REDUCE", "TS" if signal == "时间止损" else "FB",
                    _lot_floor(min(orig * 0.5, net)))
        elif signal == "止损":
            plan = ("CLOSE", "SL", net)
        else:
            continue
        stype, sname, qty = plan
        if qty < 100:
            skipped.append({"code": code, "reason": f"份额 {qty} 股不足整手",
                            "plan": sname})
            continue
        pending = _pending_tp_sheet(db, code, sname)
        if pending is not None:
            skipped.append({"code": code,
                            "reason": (f"已有未完结 {sname} 单 #{pending.id}"
                                       f"（{pending.trade_date} {pending.status}），"
                                       "同一档不重复卖"),
                            "plan": sname, "pending_sheet_id": pending.id})
            continue
        # 时间止损/假突破减半是「一次性」动作：本持仓周期内已生成过（含已成交）即不再重复
        if sname in ("TS", "FB"):
            from core.models import ChanOrderSheet as _S
            q = db.query(_S).filter(_S.code == norm_code(code),
                                    _S.signal_name == sname)
            ed = str(row.get("entry_date") or "")[:10]
            if ed:
                try:
                    q = q.filter(_S.trade_date >= date.fromisoformat(ed))
                except ValueError:
                    pass
            prior = q.order_by(_S.id.desc()).first()
            if prior is not None:
                skipped.append({"code": code,
                                "reason": (f"本持仓周期已生成 {sname} 减半单 "
                                           f"#{prior.id}（{prior.trade_date} "
                                           f"{prior.status}），不重复减半"),
                                "plan": sname})
                continue
        entry = float(row.get("entry_price") or 0)
        stop = float(row.get("initial_stop") or 0)
        atr = max((entry - stop) / 1.5, entry * 0.01) if entry > 0 and stop > 0 else entry * 0.02
        payload = {
            "trade_date": str(day), "code": code,
            "name": row.get("name"), "source": "持仓监控自动化",
            "signal_name": sname, "signal_type": stype,
            "quantity": qty,
            "entry_price": entry, "stop_price": stop or entry * 0.95,
            "atr": round(atr, 3),
            "account": {"total_asset": total_asset},
            "now_iso": now_str,
            "snapshot": {"tp_stage": stage, "r_mult": row.get("r_mult"),
                         "detail": row.get("detail"),
                         "stop_type": row.get("stop_type"),
                         # 判定当时的价：执行端无显式价时据此挂限价（分钟级执行）
                         "signal_price": float(row.get("price") or 0) or None},
        }
        sheet = create_sheet(db, payload)
        if "error" in sheet:
            skipped.append({"code": code, "reason": sheet["error"], "plan": sname})
            continue
        created.append({"sheet_id": sheet["id"], "code": code,
                        "signal_name": sname, "signal_type": stype,
                        "quantity": qty, "status": sheet["status"]})
    return {"ok": True, "asof": str(day), "checked": len(rows),
            "created": created, "skipped": skipped,
            "stale": [norm_code(r.get("code") or "") for r in rows if r.get("stale")],
            "forming_alerts": forming_alerts}


def _account_total_asset() -> float:
    """独立线资金基准（config chan.account_total_asset；纪律仓位的分母）。"""
    try:
        from core.config import load_config
        ch = (load_config() or {}).get("chan") or {}
        return float(ch.get("account_total_asset") or 1_000_000)
    except Exception:  # noqa: BLE001
        return 1_000_000.0


def daily_curve(db, days: int = 60) -> Dict[str, Any]:
    """独立线持仓市值曲线（历史仓位复现小图数据源）。

    逐成交日推进：净持仓（FIFO 聚合已成交 BUY/SELL）× 当日收盘（vendored
    日线缓存，缺失回退最后已知价）→ 逐日 {date, n_positions, market_value,
    positions}。只读聚合，不参与任何记账/风控。
    """
    from core.models import ChanOrderSheet
    from .adapter import chan_module

    today = _today()
    rows = (db.query(ChanOrderSheet)
            .filter(ChanOrderSheet.status == "filled")
            .filter(ChanOrderSheet.trade_date <= today)
            .order_by(ChanOrderSheet.trade_date, ChanOrderSheet.id).all())
    if not rows:
        return {"rows": [], "note": "独立线无已成交持仓"}
    tdx = chan_module("data.tdx_client")
    close_maps: Dict[str, Dict[str, float]] = {}

    def close_of(code: str, day: str) -> float:
        if code not in close_maps:
            df = tdx.load_kline_cache(code, "day")
            close_maps[code] = ({str(d)[:10]: float(c)
                                 for d, c in zip(df["date"], df["close"])}
                                if df is not None and len(df) else {})
        m = close_maps[code]
        if day in m:
            return m[day]
        earlier = [k for k in m if k <= day]
        return m[max(earlier)] if earlier else 0.0

    net: Dict[str, int] = {}
    by_day: Dict[str, List] = {}
    for r in rows:
        by_day.setdefault(str(r.trade_date), []).append(r)
    out: List[Dict[str, Any]] = []
    for day in sorted(by_day)[-max(1, int(days or 60)):]:
        for r in by_day[day]:
            code = norm_code(r.code)
            qty = int(r.filled_qty or 0)
            if str(r.signal_type or "").upper() in ("OPEN", "ADD"):
                net[code] = net.get(code, 0) + qty
            else:
                net[code] = net.get(code, 0) - qty
        positions = [{"code": c, "quantity": q,
                      "close": close_of(c, day),
                      "market_value": round(q * close_of(c, day), 2)}
                     for c, q in sorted(net.items()) if q > 0]
        mv = round(sum(p["market_value"] for p in positions), 2)
        out.append({"date": day, "n_positions": len(positions),
                    "market_value": mv, "positions": positions})
    return {"rows": out, "asof": str(today)}


# ---------------- 独立线净值曲线 / 月度回撤（纪律闸输入） ----------------

def _close_lookup():
    """日线收盘价查表（缺失回退该票最近已知收盘）；读不到返回 0（调用方判未知）。

    优先读平台缓存文件（``chan_data_service._load_rows``，与 vendored 同一
    ``state/data_cache``）；仅在平台缓存不可用时才退回 vendored 模块。
    """
    try:
        from .chan_data_service import _load_rows as _platform_rows  # noqa: SLF001
    except Exception:  # noqa: BLE001
        _platform_rows = None
    tdx = None
    if _platform_rows is None:
        from .adapter import chan_module
        tdx = chan_module("data.tdx_client")
    cache: Dict[str, Dict[str, float]] = {}

    def close_of(code: str, day: str) -> float:
        code = norm_code(code)
        if code not in cache:
            if _platform_rows is not None:
                rows = _platform_rows(code, "A", period="day") or []
                cache[code] = {str(r.get("date"))[:10]: float(r.get("close") or 0)
                               for r in rows}
            else:
                df = tdx.load_kline_cache(code, "day")
                cache[code] = ({str(d)[:10]: float(c)
                                for d, c in zip(df["date"], df["close"])}
                               if df is not None and len(df) else {})
        m = cache[code]
        if day in m:
            return m[day]
        earlier = [k for k in m if k <= day]
        return m[max(earlier)] if earlier else 0.0

    return close_of


def _equity_series(db, asof: date) -> Dict[str, Any]:
    """独立线逐日净值（现金 + 持仓市值），口径与回测一致：

    现金 = 账户基准（chan.account_total_asset）− 累计买入金额 + 累计卖出金额；
    净值 = 现金 + Σ(净持仓 × 当日收盘)。只输出 ``asof`` 所在月的交易日。
    无成交 / 缺收盘价时返回 ``reason``（上层据此标「月度回撤未知」）。
    """
    from datetime import timedelta

    from core.models import ChanOrderSheet
    month_start = asof.replace(day=1)
    rows = (db.query(ChanOrderSheet)
            .filter(ChanOrderSheet.status == "filled")
            .filter(ChanOrderSheet.trade_date <= asof)
            .order_by(ChanOrderSheet.trade_date, ChanOrderSheet.id).all())
    if not rows:
        return {"rows": [], "reason": "独立线无已成交记录（净值曲线为空）"}

    cash = _account_total_asset()
    net: Dict[str, int] = {}
    by_day: Dict[str, List[Any]] = {}
    for r in rows:
        by_day.setdefault(str(r.trade_date), []).append(r)

    def _apply(r) -> None:
        nonlocal cash
        code = norm_code(r.code)
        qty = int(r.filled_qty or 0)
        px = float(r.filled_price or 0)
        if str(r.signal_type or "").upper() in ("OPEN", "ADD"):
            cash -= qty * px
            net[code] = net.get(code, 0) + qty
        else:
            cash += qty * px
            net[code] = net.get(code, 0) - qty

    # 月初之前的成交先并入初始状态，否则月内净值会从「空仓」起算
    for day in sorted(by_day):
        if day < month_start.isoformat():
            for r in by_day[day]:
                _apply(r)

    close_of = _close_lookup()
    out: List[Dict[str, Any]] = []
    d = month_start
    while d <= asof:
        day = d.isoformat()
        for r in by_day.get(day, []):
            _apply(r)
        if d.weekday() < 5:
            mv, missing = 0.0, []
            for code, q in net.items():
                if q <= 0:
                    continue
                px = close_of(code, day)
                if px <= 0:
                    missing.append(code)
                    continue
                mv += q * px
            if missing:
                return {"rows": out,
                        "reason": (f"{'、'.join(missing[:3])} 在 {day} 无收盘价，"
                                   "净值曲线不可用（不做 0 价假设）")}
            out.append({"date": day, "equity": round(cash + mv, 2),
                        "cash": round(cash, 2), "market_value": round(mv, 2)})
        d += timedelta(days=1)
    return {"rows": out}


def monthly_drawdown(db, asof: Optional[str] = None) -> Dict[str, Any]:
    """当月回撤（``YYYY-MM`` 月内峰值 → 最近一日），供 ``check_drawdown`` 使用。

    阈值仍由 vendored ``D.drawdown.month_pause`` 判定，本函数只给观测值；
    触发后只停新开仓、不强制清仓（由纪律闸语义决定，不在此处动持仓）。
    数据不足（无成交 / 当月样本 < 2 / 缺收盘价）时 ``monthly_dd=None`` +
    ``reason``，由隔离层标注「未知 → 按不触发处理」，绝不冒充 0。
    """
    day = _as_date(asof) if asof else _today()
    month = day.strftime("%Y-%m")
    try:
        series = _equity_series(db, day)
    except Exception as exc:  # noqa: BLE001 净值算不出不阻断建单，但要留原因
        return {"monthly_dd": None, "month": month,
                "source": "equity_curve(独立线)", "samples": 0,
                "reason": f"净值曲线计算失败：{exc}"}
    rows = series.get("rows") or []
    if series.get("reason") or len(rows) < 2:
        return {"monthly_dd": None, "month": month,
                "source": "equity_curve(独立线)", "samples": len(rows),
                "reason": series.get("reason") or (
                    f"当月净值样本不足（{len(rows)} 个交易日 < 2），月度回撤未知")}
    peak = max(float(r["equity"]) for r in rows)
    last = float(rows[-1]["equity"])
    dd = (peak - last) / peak if peak > 0 else 0.0
    return {"monthly_dd": round(dd, 6), "month": month,
            "peak": round(peak, 2), "last": round(last, 2),
            "samples": len(rows), "asof": day.isoformat(),
            "source": "equity_curve(独立线)"}


# ---------------- 组合级上下文（实盘建单闸） ----------------

def _max_positions() -> int:
    """持仓数量上限：vendored config.yaml risk.持仓数量上限（v1.2 文档值 6）。"""
    try:
        import yaml
        from .adapter import vendor_path
        p = Path(vendor_path()) / "config.yaml"
        cfg = (yaml.safe_load(p.read_text(encoding="utf-8")) or {}).get("risk") or {}
        return max(1, int(cfg.get("持仓数量上限") or 6))
    except Exception:  # noqa: BLE001 读不到按文档值（不是新阈值）
        return 6


def portfolio_context(db, asof: date, total_asset: Optional[float] = None) -> Dict[str, Any]:
    """组合级约束的输入（持仓市值占比 / 只数 / 当日新开金额占比）。

    只读独立线自己的成交与持仓，绝不碰主链持仓。市值优先用 PIT 收盘价，
    缺价时按成本兜底并在 ``market_value_source`` 标注（不静默当 0）。
    """
    from core.models import ChanOrderSheet
    total = float(total_asset or _account_total_asset() or 0)
    if total <= 0:
        return {"known": False, "reason": "账户总资产缺失或≤0", "n_positions": 0,
                "held_ratio": 0.0, "entry_cost_ratio_today": 0.0,
                "max_positions": _max_positions()}
    positions = _positions_from_filled(db, asof)
    day = str(asof)
    close_of, mv, missing, used_cost = None, 0.0, [], []
    mv3 = 0.0
    for p in positions:
        px = 0.0
        try:
            if close_of is None:
                close_of = _close_lookup()
            px = float(close_of(p["code"], day) or 0)
        except Exception:  # noqa: BLE001 读价失败按成本兜底并留痕
            px = 0.0
        val = 0.0
        if px > 0:
            val = px * int(p["quantity"])
            mv += val
        else:
            missing.append(p["code"])
            used_cost.append(p["code"])
            val = float(p["entry_price"]) * int(p["quantity"])
            mv += val
        if str(p.get("tier") or "") == "③":
            mv3 += val
    today_rows = (db.query(ChanOrderSheet)
                  .filter(ChanOrderSheet.status == "filled")
                  .filter(ChanOrderSheet.trade_date == asof)
                  .filter(ChanOrderSheet.signal_type.in_(("OPEN", "ADD")))
                  .all())
    entry_today = sum(float(r.filled_price or 0) * int(r.filled_qty or 0)
                      for r in today_rows)
    return {
        "known": True,
        "n_positions": len(positions),
        "held_ratio": round(mv / total, 6),
        "market_value": round(mv, 2),
        "market_value_source": ("close" if not used_cost else
                                ("cost_fallback:" + "、".join(used_cost[:5]))),
        "missing_close": missing[:10],
        "entry_cost_ratio_today": round(entry_today / total, 6),
        "entry_cost_today": round(entry_today, 2),
        # 档③ 同档合计 ≤4%（文档 4.3-3）：按档③持仓市值/总资产
        "tier3_ratio": round(mv3 / total, 6),
        "max_positions": _max_positions(),
        "total_asset": total,
        "asof": day,
    }


# ---------------- 月度回撤清仓（组合级动作，2026-12-02） ----------------

def _sell_authorized(code: str) -> tuple:
    """卖出授权（sell_scope）：缠论线持仓全部来自本线成交，platform_only 可卖。

    只有显式配置了未知档位（既非 full 也非 platform_only）时才视为未授权，
    逐只列出并告警；绝不静默跳过。
    """
    try:
        from .chan_scheduler import _chan_cfg
        scope = str((_chan_cfg() or {}).get("sell_scope")
                    or "platform_only").strip()
    except Exception:  # noqa: BLE001
        scope = "platform_only"
    if scope in ("full", "platform_only"):
        return True, f"sell_scope={scope}（缠论自建仓，股数来自本线成交）"
    return False, f"sell_scope={scope}：未授权代卖，需人工处置"


def monthly_liquidation(db, asof: Optional[str] = None,
                        operator: str = "month_drawdown",
                        now_iso: Optional[str] = None) -> Dict[str, Any]:
    """月度回撤 ≥5% 的组合级清仓：触发 → 逐票卖出 → 成交回填 → 剩余持仓核对。

    口径（2026-12-02）：
      * 只在**实测** ``monthly_dd >= D.drawdown.month_pause`` 时执行；未知不触发；
      * 每只持仓生成 CLOSE/SL draft（卖出豁免买入类闸），走同一执行链；
      * T+1（当日买入）、停牌/一字跌停、卖出授权不足 → **逐只列出原因 + 告警 +
        审计**，不当成「清仓完成」；
      * 返回值带 ``balanced``：已无净持仓才算闭合。
    """
    from .chan_execution_service import create_sheet
    from .chan_audit import ACTION_MONTH_LIQUIDATE
    from . import chan_audit
    from core.engine.live.timing import now_shanghai
    from .chan_data_service import tradability

    day = _as_date(asof) if asof else _today()
    md = monthly_drawdown(db, asof=str(day))
    out: Dict[str, Any] = {"asof": str(day), "monthly_drawdown": md,
                           "triggered": False, "created": [], "skipped": [],
                           "unauthorized": [], "balanced": None}
    dd_val = md.get("monthly_dd")
    if dd_val is None:
        out["note"] = f"月度回撤未知，不触发清仓：{md.get('reason')}"
        out["balanced"] = None
        return out
    from .adapter import chan_module
    try:
        D = chan_module("strategy.discipline_config").D
        threshold = float(D.drawdown["month_pause"])
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"读取月度回撤阈值失败：{exc}"
        return out
    if float(dd_val) < threshold:
        out["note"] = f"月度回撤{float(dd_val)*100:.2f}% < {threshold*100:.0f}%，不清仓"
        out["balanced"] = True
        return out
    out["triggered"] = True
    positions = _positions_from_filled(db, day)
    now_str = now_iso or now_shanghai().isoformat()
    for p in positions:
        code, net = p["code"], int(p["quantity"])
        if str(p.get("entry_date") or "")[:10] == str(day):
            out["skipped"].append({"code": code, "reason": "T+1：当日买入不得当日卖出"})
            continue
        auth, auth_reason = _sell_authorized(code)
        if not auth:
            out["unauthorized"].append({"code": code, "reason": auth_reason})
            continue
        try:
            tr = tradability(code, str(day), p.get("name"))
        except Exception as exc:  # noqa: BLE001
            tr = {"known": False, "tradable": True, "reason": f"可成交性读取失败：{exc}"}
        if tr.get("known") and not tr.get("tradable"):
            out["skipped"].append({"code": code,
                                   "reason": f"不可成交：{tr.get('reason') or tr.get('kind')}"})
            continue
        pending = _pending_tp_sheet(db, code, "MDD")
        if pending is not None:
            out["skipped"].append({"code": code,
                                   "reason": f"已有未完结 MDD 清仓单 #{pending.id}",
                                   "pending_sheet_id": pending.id})
            continue
        entry = float(p.get("entry_price") or 0)
        stop = float(p.get("initial_stop") or 0)
        atr = max((entry - stop) / 1.5, entry * 0.01) if entry > 0 and stop > 0 else 0.0
        payload = {
            "trade_date": str(day), "code": code, "name": p.get("name"),
            "source": "月度回撤清仓（组合级）",
            "signal_name": "MDD", "signal_type": "CLOSE", "quantity": net,
            "entry_price": entry, "stop_price": stop, "atr": atr,
            "account": {"total_asset": _account_total_asset()},
            "snapshot": {"monthly_dd": dd_val, "monthly_dd_source": md.get("source"),
                         "sell_scope": "platform_only"},
            "now_iso": now_str,
        }
        res = create_sheet(db, payload)
        if res.get("id") and not res.get("error"):
            out["created"].append({"code": code, "sheet_id": res.get("id"),
                                   "quantity": net, "authorization": auth_reason})
        else:
            out["skipped"].append({"code": code,
                                   "reason": f"建单失败：{res.get('error')}"})
    for item in out["unauthorized"]:
        chan_audit.record(db, ACTION_MONTH_LIQUIDATE, "chan_holdings", 0,
                          label=item["code"], operator=operator,
                          reason=f"月度回撤清仓未授权：{item['reason']}",
                          detail={"stage": "unauthorized", "code": item["code"]})
    for item in out["skipped"]:
        chan_audit.record(db, ACTION_MONTH_LIQUIDATE, "chan_holdings", 0,
                          label=item["code"], operator=operator,
                          reason=f"月度回撤清仓未执行：{item['reason']}",
                          detail={"stage": "skipped", **item})
    db.commit()
    remaining = _positions_from_filled(db, day)
    out["remaining"] = [{"code": p["code"], "quantity": int(p["quantity"])}
                        for p in remaining]
    out["balanced"] = not remaining
    chan_audit.record(db, ACTION_MONTH_LIQUIDATE, "chan_holdings", 0,
                      label=str(day), operator=operator,
                      reason=(f"月度回撤{float(dd_val)*100:.2f}%≥{threshold*100:.0f}%："
                              f"生成{len(out['created'])}张、跳过{len(out['skipped'])}只、"
                              f"未授权{len(out['unauthorized'])}只、"
                              f"剩余持仓{len(remaining)}只"),
                      detail={"monthly_dd": dd_val, "created": out["created"],
                              "skipped": out["skipped"],
                              "unauthorized": out["unauthorized"],
                              "remaining": out["remaining"]})
    db.commit()
    return out


# ---------------- 盘中止损（30 分钟已收线价，2026-12-02） ----------------

def _last_closed_min30_close(code: str, day: str,
                             expected_bar: Optional[str]) -> Optional[float]:
    """当日该边界之前最后一根**已收线** 30 分钟根的收盘价；取不到返回 None。"""
    if not expected_bar:
        return None
    try:
        from .chan_data_service import _load_rows
        rows = [r for r in (_load_rows(code, "A", period="min30") or [])
                if str(r.get("date"))[:10] == day]
    except Exception:  # noqa: BLE001
        return None
    limit = str(expected_bar).replace(":", "") + "00"
    bars = [r for r in rows if str(r.get("second") or "") <= limit]
    if not bars:
        return None
    last = max(bars, key=lambda r: str(r.get("second") or ""))
    try:
        px = float(last.get("close"))
    except (TypeError, ValueError):
        return None
    if px != px or px <= 0:       # NaN / 非正价
        return None
    return px


def intraday_stop_sheets(db, asof: Optional[str] = None,
                         now_iso: Optional[str] = None,
                         expected_bar: Optional[str] = None) -> Dict[str, Any]:
    """盘中止损建单（T+1 生效）：已持仓且非当日买入，30 分钟收线价 ≤ 止损价即建 CLOSE。

    与「收盘判据」分离：这里只做**价格**触发（初始止损 / stage≥2 移动止盈线），
    不改 vendored 的日线/收盘类判据；也绝不使用未收盘的日线价当收盘价。
    """
    from core.engine.live.timing import now_shanghai
    day = _as_date(asof) if asof else _today()
    now_str = now_iso or now_shanghai().isoformat()
    out: Dict[str, Any] = {"asof": str(day), "boundary": expected_bar,
                           "created": [], "skipped": [], "checked": 0}
    if not expected_bar:
        out["note"] = "未给 30 分钟边界，盘中价止损不判定"
        return out
    positions = _positions_from_filled(db, day)
    if not positions:
        return out
    lines = _load_stop_lines()
    from .chan_execution_service import create_sheet
    for p in positions:
        code, net = p["code"], int(p["quantity"])
        out["checked"] += 1
        if str(p.get("entry_date") or "")[:10] == str(day):
            out["skipped"].append({"code": code, "reason": "T+1：当日买入不得当日卖出"})
            continue
        px = _last_closed_min30_close(code, str(day), expected_bar)
        if px is None:
            out["skipped"].append({"code": code,
                                   "reason": f"{expected_bar} 前无已收线 30 分钟根"})
            continue
        stop = float(p.get("initial_stop") or 0)
        line = 0.0
        if int(p.get("tp_stage") or 0) >= 2:
            saved = (lines.get(code) or {}).get("stop_line") or 0.0
            line = float(saved)
        ref = max(stop, line)
        if ref <= 0:
            out["skipped"].append({"code": code, "reason": "无有效止损价（初始止损/移动线均为 0）"})
            continue
        if px > ref:
            continue
        pending = _pending_tp_sheet(db, code, "SL")
        if pending is not None:
            out["skipped"].append({"code": code,
                                   "reason": f"已有未完结 SL 单 #{pending.id}"})
            continue
        entry = float(p.get("entry_price") or 0)
        atr = max((entry - stop) / 1.5, entry * 0.01) if entry > 0 and stop > 0 else 0.0
        res = create_sheet(db, {
            "trade_date": str(day), "code": code, "name": p.get("name"),
            "source": f"盘中止损（{expected_bar} 30分钟收线）",
            "signal_name": "SL", "signal_type": "CLOSE", "quantity": net,
            "entry_price": entry, "stop_price": stop, "atr": atr,
            "account": {"total_asset": _account_total_asset()},
            "snapshot": {"intraday_price": px, "stop_ref": ref,
                         "boundary": expected_bar},
            "now_iso": now_str,
        })
        if res.get("id") and not res.get("error"):
            out["created"].append({"code": code, "sheet_id": res.get("id"),
                                   "price": px, "stop_ref": ref, "quantity": net})
        else:
            out["skipped"].append({"code": code,
                                   "reason": f"建单失败：{res.get('error')}"})
    return out
