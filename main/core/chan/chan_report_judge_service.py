"""复盘报告第 09/10 节结构化判定（平台侧唯一计算源，2026-12-02）。

背景：报告由 vendored ``main.py reconcile`` 子进程生成，子进程读不到平台库。
因此八条铁律与四个时段的判定必须在本模块（平台进程、有 DB）算好，落
``vendor/chan_v12/state/report_context_<YYYYMMDD>.json``，由 ``report_builder``
只做渲染。归档 markdown 与页面读同一份文件，不会出现两套结论。

状态硬约束（只允许四种）：
  - ``pass``            判据齐全且全部满足
  - ``violate``         有明确证据证明违反
  - ``unknown``         数据不足/口径未纳入（**绝不冒充通过**）
  - ``not_applicable``  非交易日、空仓、无成交等规则不适用

已知缺口（报告里显式列出，不静默）：
  - ``chan_order_sheet`` 无 ``filled_at``：成交时刻用 approved/submitted 近似；
  - ``volume_shadow`` 只影子留档、未纳入 entry_ok（铁律 1c/8c 不判通过）；
  - 「高位题材股」全仓库无判据；
  - 「无量股」没有随单留档的订单级证据；
  - 时区混用：created_at/submitted_at/audit=UTC，approved_at=本地 naive，
    timetable JSON=上海 ISO。
"""
from __future__ import annotations

import bisect
import json
import os
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

PASS = "pass"
VIOLATE = "violate"
UNKNOWN = "unknown"
NA = "not_applicable"

STATUS_TEXT = {
    PASS: "通过",
    VIOLATE: "违反",
    UNKNOWN: "无法判定",
    NA: "不适用",
}
STATUS_ICON = {PASS: "✅", VIOLATE: "❌", UNKNOWN: "⏳", NA: "➖"}

#: 调度器 8 个 30 分钟收线边界（chan_scheduler.BAR_CLOSES 同口径）
SCHEDULER_BOUNDARIES: Tuple[str, ...] = (
    "10:00", "10:30", "11:00", "11:30",
    "13:30", "14:00", "14:30", "15:00",
)
#: 唯一买入窗口 [14:30, 14:50)（纪律闸 vendored 铁律同口径）
BUY_WINDOW = ("14:30", "14:50")
#: 判定留档 / 时间表归档的上线日：之前的历史日只能标无法判定
JUDGE_ARCHIVE_SINCE = "2026-12-01"
TIMETABLE_SINCE = "2026-11-27"

DATA_GAPS: List[str] = [
    "成交时间：chan_order_sheet 无 filled_at，成交时刻用 approved_at/submitted_at 近似。",
    "量能：volume_shadow 只影子留档，未纳入 entry_ok；铁律 1c/8c 不判通过。",
    "高位题材：全仓库无判据，铁律 6d 固定为不可判定。",
    "无量：流动性判据只在选股/命令单闸使用，未随成交单留档，铁律 6c 为不可判定。",
    "时区：created_at/submitted_at/chan_audit_log.created_at 为 UTC；approved_at 为本地 naive；"
    "timetable JSON 为上海 ISO；判定层已按来源分别归一。",
]


# ---------------------------------------------------------------- 基础工具

def _now_shanghai() -> datetime:
    from core.engine.live.timing import now_shanghai
    return now_shanghai()


def _norm_day(day: Any) -> str:
    text = str(day or "").replace("-", "")
    if len(text) >= 8 and text[:8].isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    return str(day or "")[:10]


def _tag(day: Any) -> str:
    return _norm_day(day).replace("-", "")


def _as_dt(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M",
                "%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(text[:len(datetime.now().strftime(fmt))], fmt)
        except ValueError:
            continue
    return None


def _utc_to_shanghai(value: Any) -> Optional[datetime]:
    """UTC naive → 上海 naive（created_at / submitted_at / audit 台账口径）。"""
    dt = _as_dt(value)
    return dt + timedelta(hours=8) if dt else None


def _local(value: Any) -> Optional[datetime]:
    """本地 naive 原样（approved_at 口径，落库即上海时间）。"""
    return _as_dt(value)


def _hhmm(dt: Optional[datetime]) -> Optional[str]:
    return dt.strftime("%H:%M") if dt else None


def _fmt_dt(dt: Optional[datetime]) -> Optional[str]:
    return dt.strftime("%Y-%m-%d %H:%M") if dt else None


def _in_buy_window(dt: Optional[datetime]) -> Optional[bool]:
    if dt is None:
        return None
    lo_h, lo_m = (int(x) for x in BUY_WINDOW[0].split(":"))
    hi_h, hi_m = (int(x) for x in BUY_WINDOW[1].split(":"))
    return (lo_h, lo_m) <= (dt.hour, dt.minute) < (hi_h, hi_m)


def _snap(row: Any) -> Dict[str, Any]:
    try:
        raw = getattr(row, "snapshot", None)
        return json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}


def _risk_checks(row: Any) -> Dict[str, Any]:
    try:
        raw = getattr(row, "risk_checks", None)
        return json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}


def _evidence(code: Any = None, at: Any = None, sheet_id: Any = None,
              value: Any = None, source: Any = None) -> Dict[str, Any]:
    return {"code": str(code or ""), "at": _fmt_dt(at) if isinstance(at, datetime) else at,
            "sheet_id": sheet_id, "value": value, "source": source}


def _combine(statuses: Iterable[str]) -> str:
    """violate > unknown > pass > not_applicable。"""
    got = [s for s in statuses if s]
    if not got:
        return NA
    if VIOLATE in got:
        return VIOLATE
    if UNKNOWN in got:
        return UNKNOWN
    if PASS in got:
        return PASS
    return NA


def _sub(key: str, label: str, status: str, detail: str = "",
         evidence: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    return {"key": key, "label": label, "status": status,
            "detail": detail, "evidence": evidence or []}


def _context_path(day: Any) -> Path:
    from .adapter import vendor_path
    return Path(vendor_path()) / "state" / f"report_context_{_tag(day)}.json"


def context_path(day: Any) -> Path:
    """报告上下文文件路径（供 rebuild_review 传子进程）。"""
    return _context_path(day)


def write_context(day: Any, payload: Dict[str, Any]) -> str:
    """原子写报告判定上下文；失败抛出由调用方降级（报告会显示无法判定）。"""
    path = _context_path(day)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, default=str),
                   encoding="utf-8")
    os.replace(tmp, path)
    return str(path)


def load_context(day: Any) -> Dict[str, Any]:
    try:
        return json.loads(_context_path(day).read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        return {}


# ---------------------------------------------------------------- 数据读取

def _calendar() -> List[str]:
    """交易日历（日线缓存并集）；读不到返回空 → 上层判 unknown。"""
    try:
        from .chan_review_service import _trading_calendar
        return list(_trading_calendar() or [])
    except Exception:  # noqa: BLE001
        return []


def _reports() -> set:
    try:
        from .chan_review_service import _report_dates
        return set(_report_dates() or set())
    except Exception:  # noqa: BLE001
        return set()


def _timetable_dir() -> Path:
    from .chan_timetable_service import _out_dir
    return Path(_out_dir())


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError, TypeError):
        return {}


def _report_path(day: str) -> Path:
    from .adapter import vendor_path
    return Path(vendor_path()) / "reports" / f"report_{_tag(day)}.md"


def _sheet_time(row: Any) -> Tuple[Optional[datetime], str]:
    """命令单时刻（上海口径）。优先建单快照里的 now_iso，其次 created_at(UTC+8)，
    最后 approved_at(本地)。三者都没有 → (None, 原因)。"""
    now_iso = str(((_snap(row).get("discipline_input") or {}).get("now_iso")) or "")
    dt = _as_dt(now_iso)
    if dt:
        return dt, "snapshot.discipline_input.now_iso（建单时刻·上海）"
    dt = _utc_to_shanghai(getattr(row, "created_at", None))
    if dt:
        return dt, "chan_order_sheet.created_at（UTC→+8）"
    dt = _local(getattr(row, "approved_at", None))
    if dt:
        return dt, "chan_order_sheet.approved_at（本地）"
    return None, "无可用时间戳（created_at/approved_at 均空）"


def _positions(db, day: str) -> List[Dict[str, Any]]:
    from .chan_holdings_service import _positions_from_filled
    try:
        return list(_positions_from_filled(db, date.fromisoformat(day)) or [])
    except Exception:  # noqa: BLE001
        return []


def _position_weights(db, day: str) -> Dict[str, Any]:
    """逐票市值占比（PIT 收盘价；缺价标 unknown，不按 0 处理）。"""
    positions = _positions(db, day)
    if not positions:
        return {"known": True, "items": [], "reason": None}
    try:
        from .chan_holdings_service import _account_total_asset, _close_lookup
        total = float(_account_total_asset() or 0)
        close_of = _close_lookup()
    except Exception as exc:  # noqa: BLE001
        return {"known": False, "items": [],
                "reason": f"持仓权重计算失败：{exc}"}
    if total <= 0:
        return {"known": False, "items": [], "reason": "账户总资产缺失或≤0"}
    items, missing = [], []
    for p in positions:
        code = str(p.get("code") or "")
        try:
            px = float(close_of(code, day) or 0)
        except Exception:  # noqa: BLE001
            px = 0.0
        if px <= 0:
            missing.append(code)
            continue
        items.append({"code": code, "name": p.get("name"),
                      "weight": round(float(p.get("quantity") or 0) * px / total, 6),
                      "price": round(px, 3)})
    return {"known": not missing, "items": items,
            "reason": ("缺收盘价：" + "、".join(missing[:5])) if missing else None}


def _week_key(day: str) -> Tuple[int, int]:
    y, w, _ = datetime.strptime(day, "%Y-%m-%d").isocalendar()
    return int(y), int(w)


# ---------------------------------------------------------------- 八条铁律

def _rule_signal(db, day: str, sheets: List[Any],
                 judge_day: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    buys = [r for r in sheets
            if str(r.status) == "filled"
            and str(r.signal_type or "").upper() in ("OPEN", "ADD")]

    # 1a 无量化信号不交易
    bad_signal = [r for r in buys
                  if not str(r.signal_name or "").upper().startswith("CHAN_")]
    ev_1a = [_evidence(r.code, _sheet_time(r)[0], r.id,
                       f"{r.signal_name}/{r.signal_type}", "chan_order_sheet.signal_name")
             for r in bad_signal]
    sub_1a = _sub("1a", "无量化信号不交易",
                  VIOLATE if bad_signal else (PASS if buys else NA),
                  (f"{len(bad_signal)} 笔成交买入无 CHAN_ 信号名" if bad_signal
                   else ("成交买入均带缠论信号名" if buys else "当日无成交买入")), ev_1a)

    # 1b 信号不共振不交易（威科夫/均线快照）
    ev_1b, unknown_1b, violate_1b = [], [], []
    for r in buys:
        ts = _snap(r).get("three_step") or {}
        if not ts:
            unknown_1b.append(str(r.code))
            continue
        try:
            wy = int(ts.get("wyckoff_score") or 0)
            ma = int(ts.get("ma_score") or 0)
        except (TypeError, ValueError):
            unknown_1b.append(str(r.code))
            continue
        if not ts.get("ok") or wy < 2 or ma < 5:
            violate_1b.append(r)
            ev_1b.append(_evidence(r.code, _sheet_time(r)[0], r.id,
                                   f"three_step.ok={ts.get('ok')}, 威科夫{wy}/4, 均线{ma}",
                                   "chan_order_sheet.snapshot.three_step"))
    if violate_1b:
        st_1b = VIOLATE
    elif unknown_1b:
        st_1b = UNKNOWN
    elif buys:
        st_1b = PASS
    else:
        st_1b = NA
    sub_1b = _sub("1b", "信号不共振不交易", st_1b,
                  (f"{len(violate_1b)} 笔成交买入未过共振快照" if violate_1b else
                   (("缺共振快照：" + "、".join(unknown_1b[:5])) if unknown_1b else
                    ("成交买入均通过威科夫≥2/均线≥5" if buys else "当日无成交买入"))),
                  ev_1b)

    # 1c 量能不确认不交易（只有影子记录 → 永不判通过）
    ev_1c, unknown_1c, violate_1c = [], [], []
    for r in buys:
        rec = judge_day.get(str(r.code))
        shadow = (rec or {}).get("volume_shadow") or {}
        if not shadow:
            unknown_1c.append(str(r.code))
            continue
        if shadow.get("pass") is False:
            violate_1c.append(r)
            ev_1c.append(_evidence(r.code, _sheet_time(r)[0], r.id,
                                   f"volume_shadow.pass=False, ratio={shadow.get('ratio')}, "
                                   f"阈值={shadow.get('threshold')}",
                                   "state/intraday_judge/<date>.json"))
    if violate_1c:
        st_1c = VIOLATE
        detail_1c = f"{len(violate_1c)} 笔成交买入的量能影子不通过"
    elif buys:
        st_1c = UNKNOWN
        detail_1c = ("量能仅影子留档、未纳入 entry_ok：口径缺口，不判通过"
                     + (("；缺留档：" + "、".join(unknown_1c[:5])) if unknown_1c else ""))
    else:
        st_1c = NA
        detail_1c = "当日无成交买入"
    sub_1c = _sub("1c", "量能不确认不交易", st_1c, detail_1c, ev_1c)

    status = _combine([sub_1a["status"], sub_1b["status"], sub_1c["status"]])
    return {"idx": 1, "rule": "无量化信号不交易，信号不共振不交易，量能不确认不交易",
            "status": status, "label": STATUS_TEXT[status],
            "summary": f"成交买入 {len(buys)} 笔；"
                       f"{'量能口径未纳入拦截' if buys else '无成交买入'}",
            "subchecks": [sub_1a, sub_1b, sub_1c],
            "evidence": ev_1a + ev_1b + ev_1c,
            "unknown_reason": (None if status != UNKNOWN else sub_1c["detail"])}


def _rule_window(day: str, sheets: List[Any]) -> Dict[str, Any]:
    executed = [r for r in sheets
                if str(r.signal_type or "").upper() in ("OPEN", "ADD")
                and str(r.status) in ("submitted", "filled")]
    ev, outside, unknown = [], [], []
    for r in executed:
        dt, src = _sheet_time(r)
        inside = _in_buy_window(dt)
        if inside is None:
            unknown.append(str(r.code))
            continue
        if not inside:
            outside.append(r)
            ev.append(_evidence(r.code, dt, r.id,
                                f"{_hhmm(dt)} 在 {BUY_WINDOW[0]}-{BUY_WINDOW[1]} 之外"
                                f"（{r.status}）", src))
    if outside:
        status = VIOLATE
        summary = f"{len(outside)} 笔已执行买入在窗口外"
    elif unknown:
        status = UNKNOWN
        summary = f"{len(unknown)} 笔买入无可用时间戳"
    elif executed:
        status = PASS
        summary = f"{len(executed)} 笔已执行买入均在 14:30-14:50"
    else:
        status = NA
        summary = "当日无已执行买入（draft/approved 不计入「买入」）"
    return {"idx": 2, "rule": "买入只在14:30-14:50，其余时间不操作",
            "status": status, "label": STATUS_TEXT[status], "summary": summary,
            "subchecks": [_sub("2a", "已执行买入时段", status, summary, ev)],
            "evidence": ev,
            "unknown_reason": (f"无时间戳：{'、'.join(unknown[:5])}"
                               if status == UNKNOWN else None)}


def _holdings_rows(day: str, postmarket: Optional[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], str]:
    if postmarket is not None:
        rows = ((postmarket.get("holdings") or {}).get("rows")) or []
        return list(rows), "本次盘后流程持仓判定"
    payload = _read_json(_timetable_dir() / f"postmarket_{day}.json")
    rows = ((payload.get("holdings") or {}).get("rows")) or []
    return list(rows), f"data/chan/timetable/postmarket_{day}.json"


def _rule_stop(db, day: str, sheets: List[Any],
               holdings_rows: List[Dict[str, Any]], holdings_src: str) -> Dict[str, Any]:
    positions = _positions(db, day)
    if not positions and not holdings_rows:
        return {"idx": 3, "rule": "止损无条件执行，不扛单、不补仓、不抄底亏损股",
                "status": NA, "label": STATUS_TEXT[NA],
                "summary": "空仓且无持仓判定记录，止损类规则不适用",
                "subchecks": [
                    _sub("3a", "止损无条件执行/不扛单", NA, "空仓"),
                    _sub("3b", "不补仓/不抄底亏损股", NA, "空仓且无 ADD 单")],
                "evidence": [], "unknown_reason": None}

    ev, missing_sheet, pending, unknown = [], [], [], []
    stop_rows = [r for r in holdings_rows if str(r.get("signal") or "") == "止损"]
    sells = [r for r in sheets
             if str(r.signal_type or "").upper() in ("CLOSE", "REDUCE")]
    for row in stop_rows:
        code = str(row.get("code") or "")
        hit = [s for s in sells if str(s.code) == code]
        if not hit:
            missing_sheet.append(code)
            ev.append(_evidence(code, None, None,
                                f"持仓判定 signal=止损（{row.get('stop_type') or '止损'}），"
                                "当日无 CLOSE/SL 单", holdings_src))
            continue
        if not any(str(s.status) == "filled" for s in hit):
            pending.append(code)
            ev.append(_evidence(code, None, hit[0].id,
                                f"止损单状态 {hit[0].status}（未成交）", "chan_order_sheet"))
    if not holdings_rows and positions:
        unknown.append("无当日持仓判定归档")
    if missing_sheet:
        st_3a, detail_3a = VIOLATE, f"{len(missing_sheet)} 只触发止损但无 CLOSE/SL 单"
    elif unknown:
        st_3a, detail_3a = UNKNOWN, "无当日持仓判定归档，无法核对止损执行"
    elif pending:
        st_3a, detail_3a = UNKNOWN, f"止损单未成交：{'、'.join(pending[:5])}"
    elif stop_rows:
        st_3a, detail_3a = PASS, f"{len(stop_rows)} 只触发止损均已建单"
    else:
        st_3a, detail_3a = PASS, "当日持仓判定未触发止损"
    sub_3a = _sub("3a", "止损无条件执行/不扛单", st_3a, detail_3a, ev)

    adds = [r for r in sheets
            if str(signal_type_of(r)) in ("OPEN", "ADD")
            and str(r.status) == "filled"]
    ev_3b, unknown_3b, violate_3b = [], [], []
    if not adds:
        st_3b, detail_3b = NA, "当日无成交买入，无补仓/抄底行为"
    else:
        by_code = {str(r.get("code") or ""): r for r in holdings_rows}
        for r in adds:
            row = by_code.get(str(r.code))
            if row is None:
                unknown_3b.append(str(r.code))
                continue
            try:
                pnl = float(row.get("pnl") or 0)
            except (TypeError, ValueError):
                unknown_3b.append(str(r.code))
                continue
            if pnl < 0:
                violate_3b.append(r)
                ev_3b.append(_evidence(r.code, _sheet_time(r)[0], r.id,
                                       f"浮亏 {pnl:.2%} 仍买入（{r.signal_type}）",
                                       "chan_order_sheet + postmarket.holdings"))
        if violate_3b:
            st_3b, detail_3b = VIOLATE, f"{len(violate_3b)} 笔在浮亏时买入"
        elif unknown_3b:
            st_3b, detail_3b = UNKNOWN, f"缺浮亏判据：{'、'.join(unknown_3b[:5])}"
        else:
            st_3b, detail_3b = PASS, "当日买入均发生在浮盈/持平标的"
    sub_3b = _sub("3b", "不补仓/不抄底亏损股", st_3b, detail_3b, ev_3b)

    status = _combine([st_3a, st_3b])
    return {"idx": 3, "rule": "止损无条件执行，不扛单、不补仓、不抄底亏损股",
            "status": status, "label": STATUS_TEXT[status],
            "summary": detail_3a,
            "subchecks": [sub_3a, sub_3b],
            "evidence": ev + ev_3b,
            "unknown_reason": (None if status != UNKNOWN else
                               "；".join(x for x in (detail_3a, detail_3b)
                                        if "无法" in x or "缺" in x) or detail_3a)}


def signal_type_of(row: Any) -> Any:
    return getattr(row, "signal_type", None)


def _rule_position(db, day: str, sheets: List[Any]) -> Dict[str, Any]:
    from .adapter import D
    risk_cap = float(getattr(D, "risk_per_trade", 0.006) or 0.006)
    buys = [r for r in sheets
            if str(r.signal_type or "").upper() in ("OPEN", "ADD")
            and str(r.status) == "filled"]
    ev, pos_bad, risk_bad, unknown = [], [], [], []
    for r in buys:
        comp = (_risk_checks(r).get("computed") or {}) if _risk_checks(r) else {}
        if not comp:
            comp = _snap(r).get("discipline_computed") or {}
        try:
            ratio = float(comp.get("position_ratio"))
            risk = float(comp.get("trade_risk"))
        except (TypeError, ValueError):
            unknown.append(str(r.code))
            continue
        if ratio > 0.05 + 1e-9:
            pos_bad.append(r)
            ev.append(_evidence(r.code, _sheet_time(r)[0], r.id,
                                f"单票仓位 {ratio:.2%} > 5%",
                                "chan_order_sheet.risk_checks.computed"))
        elif risk > risk_cap + 1e-9:
            risk_bad.append(r)
            ev.append(_evidence(r.code, _sheet_time(r)[0], r.id,
                                f"单笔风险 {risk:.2%} > {risk_cap:.1%}",
                                "chan_order_sheet.risk_checks.computed"))

    weights = _position_weights(db, day)
    for item in weights.get("items") or []:
        if float(item.get("weight") or 0) > 0.05 + 1e-9:
            pos_bad.append(item)
            ev.append(_evidence(item.get("code"), None, None,
                                f"当前持仓权重 {float(item['weight']):.2%} > 5%",
                                "持仓市值/chan.account_total_asset"))
    has_exposure = bool(buys or (weights.get("items") or []))
    if pos_bad:
        st_4a = VIOLATE
    elif unknown or not weights.get("known"):
        st_4a = UNKNOWN
    else:
        st_4a = PASS if has_exposure else NA
    if risk_bad:
        st_4b = VIOLATE
    elif unknown:
        st_4b = UNKNOWN
    else:
        st_4b = PASS if buys else NA
    status = _combine([st_4a, st_4b])
    if status == VIOLATE:
        summary = f"{len(pos_bad)} 项超单票5%、{len(risk_bad)} 项超单笔0.6%"
    elif status == UNKNOWN:
        summary = "存在无法核对的仓位/风险输入"
    elif status == PASS:
        summary = f"成交买入 {len(buys)} 笔、持仓 {len(weights.get('items') or [])} 只均在限额内"
    else:
        summary = "当日无成交买入且空仓，仓位规则不适用"
    return {"idx": 4, "rule": "仓位严格按量化规则，单票不超5%，单笔风险不超组合0.6%",
            "status": status, "label": STATUS_TEXT[status], "summary": summary,
            "subchecks": [
                _sub("4a", "单票仓位 ≤5%", st_4a,
                     f"建单仓位与当前持仓权重（{len(weights.get('items') or [])} 只）", ev),
                _sub("4b", "单笔风险 ≤0.6%", st_4b,
                     f"risk_per_trade={risk_cap:.1%}", []),
            ],
            "evidence": ev,
            "unknown_reason": (weights.get("reason") or
                               (f"缺纪律计算：{'、'.join(unknown[:5])}" if unknown else None))}


def _rule_review(day: str, calendar: List[str], reports: set,
                 buys_all: List[Any]) -> Dict[str, Any]:
    if not calendar:
        return {"idx": 5, "rule": "每日每周每月必须复盘，不复盘不交易",
                "status": UNKNOWN, "label": STATUS_TEXT[UNKNOWN],
                "summary": "交易日历为空，无法核对复盘覆盖",
                "subchecks": [], "evidence": [],
                "unknown_reason": "日线缓存无任何交易日"}
    if day not in calendar:
        return {"idx": 5, "rule": "每日每周每月必须复盘，不复盘不交易",
                "status": NA, "label": STATUS_TEXT[NA],
                "summary": "非交易日，无复盘要求", "subchecks": [], "evidence": [],
                "unknown_reason": None}

    idx = calendar.index(day)
    trailing = calendar[max(0, idx - 19): idx + 1]
    current_pending = day not in reports
    daily = [d for d in trailing if d not in reports and d != day]

    weeks: Dict[Tuple[int, int], str] = {}
    for d in calendar[: idx + 1]:
        weeks[_week_key(d)] = d
    week_ends = [weeks[k] for k in sorted(weeks)[-4:]]
    weekly = [d for d in week_ends if d not in reports and d != day]

    # 只核对「已完成月份」：报告日若不是月末最后交易日，当月复盘尚未到期。
    full_months: Dict[str, str] = {}
    for d in calendar:
        full_months[d[:7]] = d
    later = [d for d in calendar if d > day]
    month_end_today = bool(later and later[0][:7] != day[:7]
                           and full_months.get(day[:7]) == day)
    completed_months = [m for m in sorted(full_months) if m < day[:7]]
    if month_end_today:
        targets = completed_months[-1:] + [day[:7]]
    else:
        targets = completed_months[-2:]
    month_ends = [full_months[m] for m in targets]
    monthly = [d for d in month_ends if d not in reports and d != day]

    prior_missing = []
    for r in buys_all:
        d = str(getattr(r, "trade_date", "") or "")[:10]
        if d not in trailing:
            continue
        if d not in calendar:
            continue
        i = calendar.index(d)
        if i == 0:
            continue
        prev = calendar[i - 1]
        if prev not in reports:
            prior_missing.append({"code": str(r.code), "trade_date": d, "prev": prev})

    missing_any = daily or weekly or monthly or prior_missing
    status = VIOLATE if missing_any else PASS
    ev = []
    for d in sorted(set(daily + weekly + monthly))[:12]:
        ev.append(_evidence(None, None, None, f"缺复盘：{d}", "vendor/chan_v12/reports"))
    for item in prior_missing[:10]:
        ev.append(_evidence(item["code"], None, None,
                            f"{item['trade_date']} 买入，前一交易日 {item['prev']} 无复盘",
                            "chan_order_sheet + reports"))
    summary = ("复盘覆盖完整" if not missing_any else
               f"近20交易日缺{len(daily)}份/近4周缺{len(weekly)}份/近2月缺{len(monthly)}份"
               + (f"/买入前缺复盘{len(prior_missing)}笔" if prior_missing else ""))
    if current_pending and not missing_any:
        summary += "（报告日当日报告本次生成中，不计入缺失）"
    return {"idx": 5, "rule": "每日每周每月必须复盘，不复盘不交易",
            "status": status, "label": STATUS_TEXT[status], "summary": summary,
            "subchecks": [
                _sub("5a", "每日复盘", VIOLATE if daily else PASS,
                     f"近20个交易日缺 {len(daily)} 份", []),
                _sub("5b", "每周复盘（周内最后交易日）", VIOLATE if weekly else PASS,
                     f"近4周缺 {len(weekly)} 份", []),
                _sub("5c", "每月复盘（月内最后交易日）", VIOLATE if monthly else PASS,
                     f"近2月缺 {len(monthly)} 份", []),
                _sub("5d", "不复盘不交易（买入前一交易日须有报告）",
                     VIOLATE if prior_missing else (PASS if buys_all else NA),
                     f"缺 {len(prior_missing)} 笔", []),
            ],
            "evidence": ev, "unknown_reason": None}


def _rule_bad_stock(db, day: str, sheets: List[Any],
                    positions: List[Dict[str, Any]]) -> Dict[str, Any]:
    buys = [r for r in sheets
            if str(r.signal_type or "").upper() in ("OPEN", "ADD")
            and str(r.status) == "filled"]
    if not buys and not positions:
        return {"idx": 6, "rule": "不做ST股、妖股、无量股、高位题材股",
                "status": NA, "label": STATUS_TEXT[NA],
                "summary": "当日无买入且空仓，标的类型规则不适用",
                "subchecks": [], "evidence": [], "unknown_reason": None}

    ev, st_hits = [], []
    for r in buys:
        if "ST" in str(r.name or "").upper():
            st_hits.append(r)
            ev.append(_evidence(r.code, _sheet_time(r)[0], r.id,
                                f"名称含 ST：{r.name}", "chan_order_sheet.name"))
    for p in positions:
        if "ST" in str(p.get("name") or "").upper():
            st_hits.append(p)
            ev.append(_evidence(p.get("code"), None, None,
                                f"持仓名称含 ST：{p.get('name')}",
                                "chan_holdings_service._positions_from_filled"))
    st_status = VIOLATE if st_hits else (PASS if (buys or positions) else NA)

    demon_ev, demon_bad, demon_unknown = [], [], []
    for r in buys:
        gate = _snap(r).get("risk_gate")
        if not isinstance(gate, dict):
            demon_unknown.append(str(r.code))
            continue
        if gate.get("blocked"):
            demon_bad.append(r)
            demon_ev.append(_evidence(r.code, _sheet_time(r)[0], r.id,
                                      "risk_gate.blocked=True",
                                      "chan_order_sheet.snapshot.risk_gate"))
    demon_status = (VIOLATE if demon_bad else
                    UNKNOWN if demon_unknown else (PASS if buys else NA))

    vol_status = UNKNOWN if (buys or positions) else NA
    high_status = UNKNOWN if (buys or positions) else NA
    status = _combine([st_status, demon_status, vol_status, high_status])
    return {"idx": 6, "rule": "不做ST股、妖股、无量股、高位题材股",
            "status": status, "label": STATUS_TEXT[status],
            "summary": ("命中 ST/妖股" if st_hits or demon_bad
                        else "无量/高位题材缺订单级判据"),
            "subchecks": [
                _sub("6a", "不做 ST 股", st_status, f"命中 {len(st_hits)} 只", ev),
                _sub("6b", "不做妖股", demon_status,
                     (f"命中 {len(demon_bad)} 只" if demon_bad else
                      ("旧单无 risk_gate 快照：" + "、".join(demon_unknown[:5])
                       if demon_unknown else "成交买入均未命中妖股判据")), demon_ev),
                _sub("6c", "不做无量股", vol_status,
                     "流动性判据未随订单留档，无法核对", []),
                _sub("6d", "不做高位题材股", high_status, "全仓库无判据", []),
            ],
            "evidence": ev + demon_ev,
            "unknown_reason": "无量股/高位题材股无订单级判据"}


def _rule_breaker(db, day: str, calendar: List[str],
                  all_filled: List[Any], sheets: List[Any]) -> Dict[str, Any]:
    from .adapter import D
    frozen = getattr(D, "_cfg", {}) if D is not None else {}
    month_pause = float((frozen.get("drawdown") or {}).get("month_pause", 0.05))
    exits = [r for r in all_filled
             if str(r.signal_type or "").upper() in ("CLOSE", "REDUCE")]
    stops = [r for r in exits if str(r.signal_name or "").upper() == "SL"]
    buys = [r for r in all_filled
            if str(r.signal_type or "").upper() in ("OPEN", "ADD")]
    if not all_filled:
        return {"idx": 7, "rule": "连续3笔止损停3日；单周止损2次当周停新仓；月回撤5%空仓观望",
                "status": NA, "label": STATUS_TEXT[NA],
                "summary": "无任何已成交记录，熔断规则不适用",
                "subchecks": [], "evidence": [], "unknown_reason": None}

    ev, violations, unknowns = [], [], []

    # 7a 连续 3 笔止损 → 停 3 日
    last3 = exits[-3:]
    if len(last3) == 3 and all(str(r.signal_name or "").upper() == "SL" for r in last3):
        third = str(last3[-1].trade_date)[:10]
        if third in calendar:
            i = calendar.index(third)
            pause_days = calendar[i + 1: i + 4]
            hit = [r for r in buys if str(r.trade_date)[:10] in pause_days]
            if hit:
                violations.append("consecutive3")
                for r in hit:
                    ev.append(_evidence(r.code, _sheet_time(r)[0], r.id,
                                        f"连续3笔止损后停牌期 {pause_days[0]}~{pause_days[-1]} 内开新仓",
                                        "chan_order_sheet"))
        else:
            unknowns.append("连续止损日期不在交易日历")
    st_7a = VIOLATE if "consecutive3" in violations else (PASS if stops else NA)

    # 7b 单周 2 次止损 → 当周停新仓
    by_week: Dict[Tuple[int, int], List[Any]] = {}
    for r in stops:
        d = str(r.trade_date)[:10]
        if d in calendar:
            by_week.setdefault(_week_key(d), []).append(r)
    week_bad = []
    for key, rows in by_week.items():
        if len(rows) < 2:
            continue
        rows = sorted(rows, key=lambda x: (str(x.trade_date), x.id))
        second = str(rows[1].trade_date)[:10]
        for r in buys:
            d = str(r.trade_date)[:10]
            if _week_key(d) == key and d > second:
                week_bad.append(r)
                ev.append(_evidence(r.code, _sheet_time(r)[0], r.id,
                                    f"同周第2次止损（{second}）后仍开新仓",
                                    "chan_order_sheet"))
    st_7b = VIOLATE if week_bad else (PASS if stops else NA)

    # 7c 月回撤 5% → 空仓观望（复用既有 monthly_drawdown / monthly_liquidation）
    try:
        from .chan_holdings_service import monthly_drawdown
        md = monthly_drawdown(db, asof=day)
    except Exception as exc:  # noqa: BLE001
        md = {"monthly_dd": None, "reason": f"月度回撤计算失败：{exc}"}
    dd = md.get("monthly_dd")
    if dd is None:
        st_7c = UNKNOWN
        unknowns.append(md.get("reason") or "月度回撤未知")
    elif float(dd) >= month_pause - 1e-9:
        positions = _positions(db, day)
        if not positions:
            st_7c = PASS
        else:
            pending = [r for r in sheets
                       if str(r.signal_type or "").upper() == "CLOSE"
                       and str(r.status) != "filled"]
            if pending:
                st_7c = UNKNOWN
                unknowns.append("月回撤触发后清仓单未成交")
            else:
                st_7c = VIOLATE
                for p in positions:
                    ev.append(_evidence(p.get("code"), None, None,
                                        f"月回撤 {float(dd):.2%} ≥ {month_pause:.0%} 仍持仓",
                                        "monthly_drawdown(独立线)"))
    else:
        st_7c = PASS
    status = _combine([st_7a, st_7b, st_7c])
    return {"idx": 7, "rule": "连续3笔止损停3日；单周止损2次当周停新仓；月回撤5%空仓观望",
            "status": status, "label": STATUS_TEXT[status],
            "summary": (f"止损 {len(stops)} 笔；月回撤 "
                        f"{'未知' if dd is None else f'{float(dd):.2%}'}"),
            "subchecks": [
                _sub("7a", "连续3笔止损停3日", st_7a, f"止损笔数 {len(stops)}", []),
                _sub("7b", "单周止损2次当周停新仓", st_7b,
                     f"周内止损组 {len(by_week)} 个", []),
                _sub("7c", "月回撤5%空仓观望", st_7c,
                     ("月度回撤未知（净值样本不足，fail-closed 停开仓）" if dd is None
                      else f"月回撤 {float(dd):.2%}"), []),
            ],
            "evidence": ev,
            "unknown_reason": ("；".join(unknowns) if unknowns else None)}


def _rule_resonance(sheets: List[Any]) -> Dict[str, Any]:
    buys = [r for r in sheets
            if str(r.signal_type or "").upper() in ("OPEN", "ADD")
            and str(r.status) == "filled"]
    if not buys:
        return {"idx": 8, "rule": "缠论定位置，威科夫定真假，量价共振才是真买点真卖点",
                "status": NA, "label": STATUS_TEXT[NA],
                "summary": "当日无成交买入，不适用",
                "subchecks": [], "evidence": [], "unknown_reason": None}
    ev, bad, unknown = [], [], []
    for r in buys:
        ts = _snap(r).get("three_step") or {}
        if not ts:
            unknown.append(str(r.code))
            continue
        try:
            wy = int(ts.get("wyckoff_score") or 0)
            ma = int(ts.get("ma_score") or 0)
        except (TypeError, ValueError):
            unknown.append(str(r.code))
            continue
        if wy < 2 or ma < 5 or not ts.get("buy_signal"):
            bad.append(r)
            ev.append(_evidence(r.code, _sheet_time(r)[0], r.id,
                                f"buy_signal={ts.get('buy_signal')}, 威科夫{wy}/4, 均线{ma}",
                                "chan_order_sheet.snapshot.three_step"))
    if bad:
        st_pos, detail = VIOLATE, f"{len(bad)} 笔缺位置/威科夫确认"
    elif unknown:
        st_pos, detail = UNKNOWN, "缺共振快照：" + "、".join(unknown[:5])
    else:
        st_pos, detail = PASS, "缠论位置与威科夫评分均达标"
    status = _combine([st_pos, UNKNOWN])
    return {"idx": 8, "rule": "缠论定位置，威科夫定真假，量价共振才是真买点真卖点",
            "status": status, "label": STATUS_TEXT[status],
            "summary": "量价共振未纳入拦截（口径缺口），不判通过",
            "subchecks": [
                _sub("8a", "缠论定位置", st_pos, detail, ev),
                _sub("8b", "威科夫定真假", st_pos, detail, ev),
                _sub("8c", "量价共振", UNKNOWN,
                     "volume_shadow 仅影子留档，未纳入 entry_ok", []),
            ],
            "evidence": ev,
            "unknown_reason": "量价共振未纳入拦截（口径缺口）"}


# ---------------------------------------------------------------- 四个时段

def _session_premarket(day: str, trading: Optional[bool]) -> Dict[str, Any]:
    path = _timetable_dir() / f"premarket_{day}.json"
    payload = _read_json(path)
    if not payload:
        if trading is False:
            status, summary = NA, "非交易日，无盘前体检要求"
        elif trading is None:
            status, summary = UNKNOWN, "交易日历未覆盖该日，无法判断是否应跑盘前体检"
        elif day < TIMETABLE_SINCE:
            status, summary = UNKNOWN, "时间表归档上线前（2026-11-27），无留档"
        else:
            status, summary = VIOLATE, "交易日盘前体检未运行（无 premarket 文件）"
        return {"key": "premarket", "window": "09:15-09:30",
                "title": "查大盘系统性风险、核心池隔夜消息、确认结构",
                "status": status, "label": STATUS_TEXT[status],
                "at": None, "summary": summary,
                "metrics": {"runs": None, "market_ok": None, "core_pool": None},
                "evidence": [], "unknown_reason": summary if status == UNKNOWN else None}
    ok = payload.get("ok")
    market = payload.get("market") or {}
    runs = payload.get("n_runs") or len(payload.get("runs") or []) or None
    status = PASS if ok else UNKNOWN
    run_text = (f"已运行 {runs} 次" if runs is not None
                else "已运行（历史文件未记录次数）")
    summary = (f"{run_text}；"
               f"大盘风险{'正常' if market.get('ok') else '计算失败'}；"
               f"核心池 {len(payload.get('core_pool') or [])} 只")
    ev = []
    for item in (payload.get("errors") or [])[:5]:
        ev.append(_evidence(None, payload.get("at"), None, str(item)[:160],
                            f"data/chan/timetable/premarket_{day}.json"))
    return {"key": "premarket", "window": "09:15-09:30",
            "title": "查大盘系统性风险、核心池隔夜消息、确认结构",
            "status": status, "label": STATUS_TEXT[status],
            "at": payload.get("at"), "summary": summary,
            "metrics": {"runs": runs, "market_ok": market.get("ok"),
                        "core_pool": len(payload.get("core_pool") or []),
                        "systemic_risk": bool(market.get("systemic_risk"))},
            "evidence": ev,
            "unknown_reason": (None if status == PASS
                               else "盘前体检有未完成项，见 errors")}


def _session_boundaries(day: str, trading: Optional[bool]) -> Dict[str, Any]:
    from . import chan_judge_archive as archive
    recorded = archive.boundaries_of(day)
    marks = archive.boundary_marks(day)
    expected = list(SCHEDULER_BOUNDARIES)
    missing = [b for b in expected if b not in recorded]
    empty = [b for b, m in marks.items() if m.get("empty_pool")]
    hourly = _read_json(_timetable_dir() / f"hourly_{day}.json")
    records = hourly.get("records") or []
    hourly_done = sorted({str(r.get("boundary") or "") for r in records})
    try:
        from .chan_timetable_service import settings
        hourly_slots = list(settings().get("hourly_watch") or [])
    except Exception:  # noqa: BLE001
        hourly_slots = []
    hourly_missing = [s for s in hourly_slots if s not in hourly_done]

    if trading is False:
        status, summary = NA, "非交易日，无盘中边界要求"
    elif trading is None:
        status, summary = UNKNOWN, "交易日历未覆盖该日，无法核对盘中边界"
    elif day < JUDGE_ARCHIVE_SINCE:
        status, summary = UNKNOWN, "判定留档 2026-12-01 才上线，历史日无法核对"
    elif not recorded:
        status, summary = VIOLATE, "8 个边界均无留档（调度器未运行或无记录）"
    elif missing:
        status, summary = VIOLATE, f"边界留档 {len(recorded)}/8，缺 {'、'.join(missing)}"
    else:
        status, summary = PASS, f"8/8 边界均已留档（空池 {len(empty)} 个）"
    ev = []
    for b in missing[:8]:
        ev.append(_evidence(None, None, None, f"缺边界留档 {b}",
                            f"state/intraday_judge/{_tag(day)}.json"))
    return {"key": "boundaries", "window": "09:30-14:30",
            "title": "不操作、不盯盘，每小时查看量能/K线，等待 30 分钟入场信号",
            "status": status, "label": STATUS_TEXT[status], "at": None,
            "summary": (summary + f"；时间表口径（参考）{len(hourly_done)}/"
                        f"{len(hourly_slots)}"
                        + (f"，缺 {'、'.join(hourly_missing)}" if hourly_missing else "")),
            "metrics": {"n_recorded": len(recorded), "expected": len(expected),
                        "missing": missing, "empty_pool": empty,
                        "hourly_done": hourly_done, "hourly_slots": hourly_slots,
                        "hourly_missing": hourly_missing},
            "evidence": ev,
            "unknown_reason": (summary if status == UNKNOWN else None)}


def _session_buy_window(day: str, sheets: List[Any], trading: Optional[bool]) -> Dict[str, Any]:
    created = [r for r in sheets
               if str(r.signal_type or "").upper() in ("OPEN", "ADD")]
    executed = [r for r in created if str(r.status) in ("submitted", "filled")]
    filled = [r for r in executed if str(r.status) == "filled"]
    rows, outside, unknown = [], [], []
    for r in created:
        dt, src = _sheet_time(r)
        inside = _in_buy_window(dt)
        rows.append((r, dt, src, inside))
        if str(r.status) in ("submitted", "filled"):
            if inside is False:
                outside.append(r)
            elif inside is None:
                unknown.append(r)
    if trading is False:
        status, summary = NA, "非交易日，无操作窗口"
    elif outside:
        status = VIOLATE
        summary = f"{len(outside)} 笔已执行买入在窗口外"
    elif unknown:
        status = UNKNOWN
        summary = f"{len(unknown)} 笔买入缺时间戳"
    elif executed:
        status = PASS
        summary = f"窗口内已执行 {len(executed)} 笔（成交 {len(filled)} 笔）"
    else:
        status = NA
        summary = (f"窗口内无已执行买入（当日建单 {len(created)} 张，"
                   f"成交 0）" if created else "当日无买入建单（空仓/无信号）")
    ev = []
    for r, dt, src, inside in rows[:15]:
        ev.append(_evidence(r.code, dt, r.id,
                            f"{r.status}/{r.signal_name}；窗口内={inside}",
                            src))
    inside_times = [dt for _r, dt, _src, inside in rows if inside and dt]
    return {"key": "buy_window", "window": "14:30-14:50",
            "title": "唯一操作窗口：核对买入条件→现价买入；核对止盈/止损/警惕信号",
            "status": status, "label": STATUS_TEXT[status],
            "at": _fmt_dt(min(inside_times)) if inside_times else None,
            "summary": (summary + "；成交时间不可得（无 filled_at），"
                        "以建单/批准时间近似"),
            "metrics": {"n_created": len(created), "n_executed": len(executed),
                        "n_filled": len(filled), "n_outside": len(outside)},
            "evidence": ev,
            "unknown_reason": (summary if status == UNKNOWN else None)}


def _session_postmarket(day: str, trading: Optional[bool],
                        postmarket: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    payload = postmarket or _read_json(_timetable_dir() / f"postmarket_{day}.json")
    report = _report_path(day)
    mtime = (datetime.fromtimestamp(report.stat().st_mtime)
             if report.is_file() else None)
    if not payload:
        if trading is False:
            status, summary = NA, "非交易日，无盘后复盘要求"
        elif trading is None:
            status, summary = UNKNOWN, "交易日历未覆盖该日，无法判断是否应跑盘后复盘"
        elif day < TIMETABLE_SINCE:
            status, summary = UNKNOWN, "时间表归档上线前（2026-11-27），无留档"
        else:
            status, summary = VIOLATE, "交易日盘后复盘未运行（无 postmarket 文件）"
        return {"key": "postmarket", "window": "15:00-15:30",
                "title": "盘后复盘：记录操作、更新三步法选股、复盘持仓结构",
                "status": status, "label": STATUS_TEXT[status], "at": None,
                "summary": summary,
                "metrics": {"operations": None, "holdings": None,
                            "report_mtime": _fmt_dt(mtime)},
                "evidence": [], "unknown_reason": summary if status == UNKNOWN else None}
    ok = payload.get("ok")
    if "ok_so_far" in payload:
        ok = bool(payload.get("ok_so_far"))
    data_ready = payload.get("data_ready")
    ops = payload.get("operations") or {}
    holdings = payload.get("holdings") or {}
    n_ops = ops.get("count")
    n_hold = len(holdings.get("rows") or [])
    status = PASS if (ok and data_ready is not False) else UNKNOWN
    summary = (f"盘后复盘 {'完成' if status == PASS else '未完成'}；"
               f"操作 {n_ops if n_ops is not None else '—'} 笔、持仓 {n_hold} 只；"
               f"报告归档 {_fmt_dt(mtime) or '未生成'}"
               + ("；本次报告由该流程生成" if payload.get("report_pending") else ""))
    ev = []
    for item in (payload.get("errors") or [])[:5]:
        ev.append(_evidence(None, payload.get("at"), None, str(item)[:160],
                            f"data/chan/timetable/postmarket_{day}.json"))
    return {"key": "postmarket", "window": "15:00-15:30",
            "title": "盘后复盘：记录操作、更新三步法选股、复盘持仓结构",
            "status": status, "label": STATUS_TEXT[status],
            "at": payload.get("at"), "summary": summary,
            "metrics": {"data_ready": data_ready, "operations": n_ops,
                        "holdings": n_hold, "rebuild": payload.get("rebuild"),
                        "report_mtime": _fmt_dt(mtime),
                        "runs": payload.get("n_runs") or len(payload.get("runs") or []) or None},
            "evidence": ev,
            "unknown_reason": (None if status == PASS else
                               "盘后复盘存在未完成项（数据未落定/复盘失败）")}


# ---------------------------------------------------------------- 对外入口

def build_context(db, day: Any, *, in_postmarket: bool = False,
                  postmarket: Optional[Dict[str, Any]] = None,
                  include_current_report: bool = False) -> Dict[str, Any]:
    """计算报告 09/10 节的结构化结论（平台进程内，读 DB + 归档文件）。

    ``postmarket`` 是盘后流程已算好的 ``operations/holdings``（2026-12-02 起
    前移到报告生成之前），用于让 10 节「盘后复盘」带真实时间戳与笔数。
    """
    day = _norm_day(day)
    calendar = _calendar()
    reports = _reports()

    if calendar:
        last = calendar[-1]
        if day in calendar:
            trading: Optional[bool] = True
        elif day <= last:
            trading = False
        else:
            # 日历尚未覆盖到该日：周末可直接判非交易日；工作日无法区分
            # 「节假日」与「缓存未刷新」，取 unknown，避免误判。
            weekend = datetime.strptime(day, "%Y-%m-%d").weekday() >= 5
            trading = False if weekend else None
    else:
        trading = None

    from core.models import ChanOrderSheet
    sheets_today = (db.query(ChanOrderSheet)
                    .filter(ChanOrderSheet.trade_date == date.fromisoformat(day))
                    .order_by(ChanOrderSheet.id).all())
    all_filled = (db.query(ChanOrderSheet)
                  .filter(ChanOrderSheet.status == "filled")
                  .filter(ChanOrderSheet.trade_date <= date.fromisoformat(day))
                  .order_by(ChanOrderSheet.trade_date, ChanOrderSheet.id).all())
    buys_all = [r for r in all_filled
                if str(r.signal_type or "").upper() in ("OPEN", "ADD")]

    from . import chan_judge_archive as archive
    judge_day = archive.load_day(day) if trading else {}
    holdings_rows, holdings_src = _holdings_rows(day, postmarket)

    rules = [
        _rule_signal(db, day, sheets_today, judge_day),
        _rule_window(day, sheets_today),
        _rule_stop(db, day, sheets_today, holdings_rows, holdings_src),
        _rule_position(db, day, sheets_today),
        _rule_review(day, calendar, reports, buys_all),
        _rule_bad_stock(db, day, sheets_today, _positions(db, day)),
        _rule_breaker(db, day, calendar, all_filled, sheets_today),
        _rule_resonance(sheets_today),
    ]
    for r in rules:
        if trading is False and r["idx"] in (1, 2, 3, 4, 6, 7, 8):
            r["status"] = NA
            r["label"] = STATUS_TEXT[NA]
            r["summary"] = "非交易日，交易类铁律不适用"
            r["unknown_reason"] = None

    sessions = [
        _session_premarket(day, trading),
        _session_boundaries(day, trading),
        _session_buy_window(day, sheets_today, trading),
        _session_postmarket(day, trading, postmarket),
    ]
    if trading is False:
        for s in sessions:
            s["status"] = NA
            s["label"] = STATUS_TEXT[NA]

    return {
        "ok": True,
        "version": 1,
        "day": day,
        "generated_at": _now_shanghai().isoformat(timespec="seconds"),
        "in_postmarket": bool(in_postmarket),
        "trading_day": trading,
        "statistics": {
            "n_sheets_today": len(sheets_today),
            "n_filled_buys": len([r for r in sheets_today
                                  if str(r.status) == "filled"
                                  and str(r.signal_type or "").upper() in ("OPEN", "ADD")]),
            "n_positions": len(_positions(db, day)),
            "n_reports": len(reports),
            "calendar_from": calendar[0] if calendar else None,
            "calendar_to": calendar[-1] if calendar else None,
        },
        "rules": rules,
        "sessions": sessions,
        "data_gaps": list(DATA_GAPS),
    }


def build_and_write(db, day: Any, *, in_postmarket: bool = False,
                    postmarket: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """算好并落盘；失败返回 ``{"ok": False}``（报告会显示无法判定）。"""
    try:
        ctx = build_context(db, day, in_postmarket=in_postmarket,
                            postmarket=postmarket)
        write_context(day, ctx)
        return ctx
    except Exception as exc:  # noqa: BLE001 — 判定失败不阻断报告生成
        payload = {"ok": False, "version": 1, "day": _norm_day(day),
                   "generated_at": _now_shanghai().isoformat(timespec="seconds"),
                   "error": f"平台判定上下文生成失败：{exc}",
                   "rules": [], "sessions": [], "data_gaps": list(DATA_GAPS)}
        try:
            write_context(day, payload)
        except Exception:  # noqa: BLE001
            pass
        return payload
