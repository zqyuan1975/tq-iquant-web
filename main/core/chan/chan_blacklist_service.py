"""人工利空阻断名单（2026-12-01）：纯人工复核，不接任何外部数据源。

产品口径（与用户确认过的红线）：
  * 阻断**只禁止新建/加仓**；已持仓的止损止盈**默认继续生效**（利空时更需要保护），
    页面单独列出「已阻断但仍持仓」提醒人工处置；清仓必须是显式二次确认才生成单。
  * 拦截落在每个环节：三步法出池（候选池剔除）、30 分钟确认（跳过）、建单
    （OPEN/ADD 直接拒绝）、存量未提交买单（作废并写明原因）、在途买单（能撤则撤，
    撤不掉标出来）、调度器轮次（记录被跳过的轮次）。
  * 有效期：当日 / 到指定日期（含当日）/ 一直有效（手动解除）。到期自动失效。
  * 全程留痕：阻断、解除、作废单、清仓各一条审计（操作人/原因/时间/影响范围）。

存储用 ``data/chan/blacklist.json``（不改库、不加迁移）；审计走 ``chan_audit``。
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import chan_audit
from .chan_codes import norm_code

logger = logging.getLogger("core.chan.chan_blacklist")

ACTION_BLOCK = "chan_blacklist_block"
ACTION_RELEASE = "chan_blacklist_release"
ACTION_VOID = "chan_blacklist_void_sheet"
ACTION_LIQUIDATE = "chan_blacklist_liquidate"
TARGET_BLACKLIST = "chan_blacklist"

UNTIL_TODAY = "today"
UNTIL_DATE = "date"
UNTIL_FOREVER = "forever"

ST_ACTIVE = "active"
ST_RELEASED = "released"
ST_EXPIRED = "expired"

#: 被阻断的买方信号类型（卖出/减仓永不阻断，否则等于默认停止损）
BUY_SIGNAL_TYPES = ("OPEN", "ADD")

_MAX_SKIPPED = 30


def _now() -> datetime:
    from core.engine.live.timing import now_shanghai
    return now_shanghai()


def _path() -> Path:
    try:
        from core.config import app_root
        return Path(app_root()) / "data" / "chan" / "blacklist.json"
    except Exception:  # noqa: BLE001
        return Path("data") / "chan" / "blacklist.json"


def _load() -> Dict[str, Any]:
    try:
        payload = json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    payload.setdefault("entries", [])
    return payload


def _save(payload: Dict[str, Any]) -> None:
    try:
        path = _path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        logger.warning("利空阻断名单落盘失败：%s", exc)


def _code(code: Any) -> str:
    return norm_code(code or "")


def _normalize_code(code: Any) -> Optional[str]:
    """把常见写法规范化成 6 位代码；无法识别返回 None。

    接受：``000001`` / ``000001.SZ`` / ``000001.SH`` / ``sz000001`` / ``sh600000``
    （大小写、前后缀、中间空格均可）。**不做 zfill 补位**：5 位补成 6 位会把
    用户输错的代码当成合法代码。
    """
    raw = str(code or "").strip().upper().replace(" ", "")
    if not raw:
        return None
    for suffix in (".SZ", ".SH", ".BJ", ".SS"):
        if raw.endswith(suffix):
            raw = raw[: -len(suffix)]
            break
    for prefix in ("SZ", "SH", "BJ"):
        if raw.startswith(prefix):
            raw = raw[len(prefix):]
            break
    return raw if (raw.isdigit() and len(raw) == 6) else None


def _valid_code(code: Any) -> bool:
    """原始输入可否规范化成 6 位代码（防 5 位代码被 zfill 成合法 6 位）。"""
    return _normalize_code(code) is not None


def _entry_status(entry: Dict[str, Any], day: str) -> str:
    if entry.get("released_at"):
        return ST_RELEASED
    until = entry.get("until_date")
    if until and str(until) < day:
        return ST_EXPIRED
    return ST_ACTIVE


def _until_text(entry: Dict[str, Any]) -> str:
    mode = str(entry.get("until_mode") or UNTIL_FOREVER)
    if mode == UNTIL_TODAY:
        return "当日有效"
    if mode == UNTIL_DATE:
        return f"至 {entry.get('until_date')}"
    return "长期有效（手动解除）"


def active_map(day: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """当前生效的阻断（code → entry）。每轮判定前读一次，避免逐票读文件。"""
    d = str(day or _now().date().isoformat())[:10]
    out: Dict[str, Dict[str, Any]] = {}
    for e in _load().get("entries") or []:
        code = _code(e.get("code"))
        if len(code) == 6 and _entry_status(e, d) == ST_ACTIVE:
            out[code] = e
    return out


def is_blocked(code: Any, day: Optional[str] = None) -> Optional[Dict[str, Any]]:
    code6 = _normalize_code(code)
    if code6 is None:
        return None
    return active_map(day).get(code6)


def risk_flags_of(code: Any, day: Optional[str] = None,
                  name: Any = None) -> List[str]:
    """持仓期「个股突发利空」判据输入（供 vendored ``check_stop_loss`` 使用）。

    vendored 该条按关键词命中（暴雷/退市/立案/违规/造假/诉讼/失联/ST），因此这里
    只做两件事：①名称带 ST 直接标记；②人工利空名单命中时把**原文原因**作为标记
    （原因本身含上述关键词才会触发该条——这是规则本来的判据，不在此另造类别）。
    """
    flags: List[str] = []
    nm = str(name or "")
    if "ST" in nm.upper():
        flags.append(f"ST/退市风险：{nm}")
    hit = is_blocked(code, day)
    if hit:
        reason = str(hit.get("reason") or "").strip()
        flags.append(reason or "人工利空名单")
    return flags


def _expires_at(entry: Dict[str, Any]) -> Optional[str]:
    """到期日（today=当日收盘、date=指定日、forever=None 长期手动解除）。

    与 ``until_date`` 同值，单独给一个语义明确的字段名，接口/页面都用它。
    """
    mode = str(entry.get("until_mode") or UNTIL_FOREVER)
    if mode == UNTIL_FOREVER:
        return None
    return entry.get("until_date") or None


def status(day: Optional[str] = None) -> Dict[str, Any]:
    d = str(day or _now().date().isoformat())[:10]
    items = []
    for e in _load().get("entries") or []:
        items.append({
            **e,
            "code": _code(e.get("code")),
            "status": _entry_status(e, d),
            "until_text": _until_text(e),
            "expires_at": _expires_at(e),
            "skipped_rounds": list(e.get("skipped_rounds") or []),
        })
    items.sort(key=lambda x: (x.get("status") != ST_ACTIVE,
                              str(x.get("created_at") or "")), reverse=False)
    return {
        "entries": items,
        "n_active": sum(1 for x in items if x["status"] == ST_ACTIVE),
        "today": d,
        "rule": ("只禁止新建/加仓；已持仓的止损止盈继续生效；"
                 "清仓需二次确认；到期自动失效，解除手动并留痕"),
    }


def _write_entry(entry: Dict[str, Any]) -> None:
    payload = _load()
    entries = [e for e in payload["entries"] if _code(e.get("code")) != _code(entry["code"])]
    entries.append(entry)
    payload["entries"] = entries
    _save(payload)


def block(db, code: Any, reason: str, operator: str,
          until_mode: str = UNTIL_FOREVER,
          until_date: Optional[str] = None,
          name: Optional[str] = None,
          cancel_inflight: bool = True) -> Dict[str, Any]:
    """加入利空阻断名单：立即生效，并作废存量未提交买单 / 尝试撤在途买单。

    只处理 OPEN/ADD（买方）。卖出单（止损/止盈/清仓）**不动**——利空时更需要
    风控继续跑，作废卖单等于默认停止损。
    """
    from core.models import ChanOrderSheet

    code6 = _normalize_code(code)
    if code6 is None:
        return {"ok": False,
                "error": "股票代码无法识别：请填 6 位数字，可带 .SZ/.SH"
                         "（如 000001、000001.SZ、sh600000）"}
    err = chan_audit.text_len_error(reason, "利空原因", 2, 200)
    if err:
        return {"ok": False, "error": err}
    err = chan_audit.text_len_error(operator, "操作人", 2, 20)
    if err:
        return {"ok": False, "error": err}
    mode = str(until_mode or UNTIL_FOREVER).strip().lower()
    if mode not in (UNTIL_TODAY, UNTIL_DATE, UNTIL_FOREVER):
        return {"ok": False, "error": f"有效期类型非法：{until_mode}"}
    today = _now().date()
    until = None
    if mode == UNTIL_TODAY:
        until = today.isoformat()
    elif mode == UNTIL_DATE:
        try:
            d = date.fromisoformat(str(until_date or "")[:10])
        except (TypeError, ValueError):
            return {"ok": False, "error": "指定到期日必须是 YYYY-MM-DD"}
        if d < today:
            return {"ok": False, "error": "到期日不能早于今天"}
        until = d.isoformat()

    existing = is_blocked(code6, today.isoformat())
    if existing is not None:
        return {"ok": False,
                "error": f"{code6} 已在阻断名单内（{_until_text(existing)}），"
                         "如需变更请先解除再重新阻断"}

    now_iso = _now().isoformat(timespec="seconds")
    entry = {
        "code": code6, "name": name, "reason": str(reason).strip(),
        "until_mode": mode, "until_date": until,
        "created_at": now_iso, "operator": str(operator).strip(),
        "released_at": None, "released_by": None, "release_reason": None,
        "skipped_rounds": [],
    }

    # ---- 存量未提交买单作废（draft/approved；卖出单保留）----
    voided: List[int] = []
    rows = (db.query(ChanOrderSheet)
            .filter(ChanOrderSheet.code == code6)
            .filter(ChanOrderSheet.signal_type.in_(BUY_SIGNAL_TYPES))
            .filter(ChanOrderSheet.status.in_(("draft", "approved")))
            .all())
    for r in rows:
        r.status = "canceled"
        r.note = (f"【利空阻断 {today.isoformat()}】阻断生效，未提交买单作废"
                  f"（原因：{entry['reason']}；操作人：{entry['operator']}）｜"
                  f"{r.note or ''}")
        voided.append(int(r.id))

    # ---- 在途买单：能撤则撤，撤不掉标出来 ----
    canceled: List[int] = []
    unable: List[int] = []
    inflight = (db.query(ChanOrderSheet)
                .filter(ChanOrderSheet.code == code6)
                .filter(ChanOrderSheet.signal_type.in_(BUY_SIGNAL_TYPES))
                .filter(ChanOrderSheet.status == "submitted")
                .all())
    if inflight and cancel_inflight:
        from .chan_order_worker import in_live_session
        if not in_live_session():
            for r in inflight:
                r.note = (f"【利空阻断 {today.isoformat()}】非交易时段未尝试撤单，"
                          f"下一交易时段由在途单守护处理｜{r.note or ''}")
            unable = [int(r.id) for r in inflight]
        else:
            from .chan_execution_service import make_dispatcher
            by_engine: Dict[str, Any] = {}
            for r in inflight:
                eng = str(r.engine or "tdx_tq")
                try:
                    if eng not in by_engine:
                        by_engine[eng] = make_dispatcher(eng, "live")
                    ok = bool(by_engine[eng].cancel_order(str(r.order_ref or ""), code6))
                except Exception as exc:  # noqa: BLE001
                    logger.warning("利空阻断撤单异常 sheet#%s: %s", r.id, exc)
                    ok = False
                if ok:
                    canceled.append(int(r.id))
                    r.note = (f"【利空阻断 {today.isoformat()}】已撤在途买单"
                              f"（原因：{entry['reason']}）｜{r.note or ''}")
                else:
                    unable.append(int(r.id))
                    r.note = (f"【利空阻断 {today.isoformat()}】在途买单撤单失败，"
                              f"请人工核对柜台｜{r.note or ''}")

    _write_entry(entry)
    chan_audit.record(
        db, ACTION_BLOCK, TARGET_BLACKLIST, 0,
        label=f"{code6} {entry.get('name') or ''}".strip(),
        operator=entry["operator"], reason=entry["reason"],
        detail={"code": code6, "until_mode": mode, "until_date": until,
                "until_text": _until_text(entry), "at": now_iso,
                "expires_at": until,
                "operator": entry["operator"], "reason": entry["reason"],
                "voided_sheet_ids": voided,
                "canceled_sheet_ids": canceled,
                "unable_cancel_sheet_ids": unable,
                "scope": ("只禁止新建/加仓；已作废未提交买单；"
                          "卖出单与止损止盈不受影响")})
    if voided:
        chan_audit.record(
            db, ACTION_VOID, TARGET_BLACKLIST, 0,
            label=f"{code6} {entry.get('name') or ''}".strip(),
            operator=entry["operator"],
            reason=f"利空阻断作废未提交买单（{entry['reason']}）",
            detail={"code": code6, "sheet_ids": voided,
                    "canceled_sheet_ids": canceled,
                    "unable_cancel_sheet_ids": unable})
    db.commit()
    return {"ok": True, "code": code6, "entry": entry,
            "voided_sheet_ids": voided,
            "canceled_sheet_ids": canceled,
            "unable_cancel_sheet_ids": unable}


def release(db, code: Any, operator: str, reason: str = "") -> Dict[str, Any]:
    """解除阻断（手动）。留痕：操作人/时间/原因/期间被跳过的轮次。"""
    code6 = _normalize_code(code)
    if code6 is None:
        return {"ok": False,
                "error": "股票代码无法识别：请填 6 位数字，可带 .SZ/.SH"}
    err = chan_audit.text_len_error(operator, "操作人", 2, 20)
    if err:
        return {"ok": False, "error": err}
    if str(reason or "").strip():
        err = chan_audit.text_len_error(reason, "原因", 2, 200)
        if err:
            return {"ok": False, "error": err}
    payload = _load()
    entry = None
    for e in payload.get("entries") or []:
        if _code(e.get("code")) == code6 and _entry_status(
                e, _now().date().isoformat()) == ST_ACTIVE:
            entry = e
            break
    if entry is None:
        return {"ok": False, "error": f"{code6} 当前无生效中的阻断"}
    entry["released_at"] = _now().isoformat(timespec="seconds")
    entry["released_by"] = str(operator).strip()
    entry["release_reason"] = str(reason or "").strip()
    entry["released_from_snapshot"] = dict(entry)
    _save(payload)
    chan_audit.record(
        db, ACTION_RELEASE, TARGET_BLACKLIST, 0,
        label=f"{code6} {entry.get('name') or ''}".strip(),
        operator=entry["released_by"], reason=entry["release_reason"],
        detail={"code": code6, "until_text": _until_text(entry),
                "until_mode": entry.get("until_mode"),
                "until_date": entry.get("until_date"),
                "expires_at": _expires_at(entry),
                "blocked_at": entry.get("created_at"),
                "blocked_by": entry.get("operator"),
                "block_reason": entry.get("reason"),
                "released_at": entry["released_at"],
                "released_by": entry["released_by"],
                "release_reason": entry["release_reason"],
                "operator": entry["released_by"],
                "reason": entry["release_reason"],
                "skipped_rounds": list(entry.get("skipped_rounds") or [])})
    db.commit()
    return {"ok": True, "code": code6, "entry": entry,
            "skipped_rounds": list(entry.get("skipped_rounds") or [])}


def note_skipped(code: Any, boundary: str, day: Optional[str] = None) -> None:
    """记录被跳过的调度轮次（同一轮不重复记）。"""
    code6 = _code(code)
    payload = _load()
    changed = False
    for e in payload.get("entries") or []:
        if _code(e.get("code")) != code6:
            continue
        if _entry_status(e, str(day or _now().date().isoformat())[:10]) != ST_ACTIVE:
            continue
        rounds = list(e.get("skipped_rounds") or [])
        tag = f"{day or _now().date().isoformat()} {boundary}"
        if tag in rounds:
            return
        rounds.append(tag)
        e["skipped_rounds"] = rounds[-_MAX_SKIPPED:]
        changed = True
        break
    if changed:
        _save(payload)


def liquidate(db, code: Any, operator: str, reason: str,
              confirm: bool = False) -> Dict[str, Any]:
    """「连同清仓」二次确认入口：生成清仓草稿单（不自动提交/执行）。

    默认口径是**继续持仓 + 止损止盈继续生效**；只有显式调用本接口（前端二次
    确认）才生成清仓草稿，执行仍走正常 preflight / 纪律链。
    """
    from core.models import ChanOrderSheet
    from .chan_holdings_service import _positions_from_filled

    code6 = _normalize_code(code)
    if code6 is None:
        return {"ok": False,
                "error": "股票代码无法识别：请填 6 位数字，可带 .SZ/.SH"}
    if not confirm:
        return {"ok": False, "error": "清仓需要二次确认（confirm=true）"}
    err = chan_audit.text_len_error(operator, "操作人", 2, 20)
    if err:
        return {"ok": False, "error": err}
    err = chan_audit.text_len_error(reason, "清仓原因", 2, 200)
    if err:
        return {"ok": False, "error": err}
    entry = is_blocked(code6)
    if entry is None:
        return {"ok": False, "error": f"{code6} 当前不在阻断名单，清仓走常规持仓处置"}
    today = _now().date()
    pos = {str(p.get("code")): p for p in _positions_from_filled(db, today)}.get(code6)
    qty = int((pos or {}).get("quantity") or 0)
    if qty < 100:
        return {"ok": False, "error": f"{code6} 无可清仓持仓（当前 {qty} 股）"}
    existing = (db.query(ChanOrderSheet)
                .filter(ChanOrderSheet.code == code6)
                .filter(ChanOrderSheet.signal_name == "BLACKLIST_CLEAR")
                .filter(ChanOrderSheet.trade_date == today)
                .filter(ChanOrderSheet.status.in_(("draft", "approved", "submitted")))
                .first())
    if existing is not None:
        return {"ok": False, "error": f"今日已有未完结的利空清仓单 #{existing.id}"}
    sheet = ChanOrderSheet(
        trade_date=today, code=code6, name=(pos or {}).get("name"),
        source="利空阻断清仓", signal_name="BLACKLIST_CLEAR", signal_type="CLOSE",
        status="draft", stop_price=(pos or {}).get("initial_stop"),
        operator=str(operator).strip(),
        note=(f"利空阻断人工清仓（二次确认）：{entry.get('reason')}｜原因：{reason}"),
        snapshot=json.dumps({"quantity": qty, "blacklist": True,
                             "signal_price": (pos or {}).get("price")},
                            ensure_ascii=False),
    )
    db.add(sheet)
    db.flush()
    chan_audit.record(
        db, ACTION_LIQUIDATE, TARGET_BLACKLIST, int(sheet.id),
        label=f"{code6} {sheet.name or ''}".strip(),
        operator=str(operator).strip(), reason=str(reason).strip(),
        detail={"code": code6, "quantity": qty, "sheet_id": int(sheet.id),
                "block_reason": entry.get("reason"), "status": "draft",
                "note": "只生成草稿；执行仍走 preflight/纪律链"})
    db.commit()
    return {"ok": True, "sheet_id": int(sheet.id), "quantity": qty,
            "status": "draft", "code": code6}
