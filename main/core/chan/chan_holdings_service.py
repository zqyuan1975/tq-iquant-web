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
    """成交回执：submitted → filled，写入成交字段并落 FileHandoff 回执。"""
    from core.models import ChanOrderSheet
    r = db.get(ChanOrderSheet, sheet_id)
    if r is None:
        return {"ok": False, "error": "命令单不存在"}
    if r.status != "submitted":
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
            "buy_type": str(r.signal_name or ""), "tp_stage": 0, "stop_line": 0.0,
            "risk_flags": snap.get("risk_flags") or [], "stop_pct": None,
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
        else:
            pos["quantity"] -= qty
            sig = str(r.signal_name or "").upper()
            if sig in ("TP1", "TP2"):
                pos["tp_stage"] = 1 if sig == "TP1" else 2
            if "TAIL" in sig:
                pos["tp_stage"] = max(pos["tp_stage"], 2)
    return [p for p in by_code.values() if p["quantity"] > 0]


def evaluate(db, asof: Optional[str] = None,
             expected_bar: Optional[str] = None) -> Dict[str, Any]:
    """评估独立线当前持仓的止盈止损信号（PIT 截断到 asof）。

    ``expected_bar``（"14:30" 等）透传到 vendored 判据：给定后要求逐票最后一根
    已收线根就是本边界根，否则该票返回 ``stale`` 行、**不下结论**（与买入侧
    14:30 判定的收线根新鲜度闸对称）。
    """
    day = _as_date(asof) if asof else date.today()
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
    SELL 命令单（走同一确认/执行链，require_manual_approval 人工闸保留）。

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

    day = _as_date(asof) if asof else date.today()
    positions = _positions_from_filled(db, day)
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

    today = date.today()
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
