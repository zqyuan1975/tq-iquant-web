# -*- coding: utf-8 -*-
"""独立批量报单（平台全自动算量）：代码清单 → 自动取现价 → 按计划使用资金算股数。

设计边界（2026-12-31 用户确认）：
- 用户只提供股票代码清单与「计划使用资金」（如账户 97 万、计划用 50 万），
  **不填股数、不填价格、不碰信号源本** ``D:\\tq_test\\batch_signal.txt``。
- 计划使用资金是**会话级算量基数**：``Portfolio._strategy_fund`` 与
  ``LiveEngine.preview_external_sizing`` 共用同一上限，保证预览股数 == 真实下单股数；
  未设置时（None）两处行为与改动前逐字一致。
- 生成的信号文本在内存中交给既有 ``preview_external_signals`` /
  ``import_external_signals``，走完全相同的公式绑定、新鲜度、资金、槽位、审批、
  在途、T+1 与 batch_auto「全部发送」链路，零新增下单旁路。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Tuple

from core.config import app_root

logger = logging.getLogger(__name__)

#: 会话级计划使用资金（算量基数），零数据库迁移的运行态文件；key = session_id。
BUDGET_FILE = app_root() / "data" / "runtime" / "batch_order_budgets.json"
_MAX_CODES = 200
_SNAPSHOT_CHUNK = 50
_BUDGET_LOCK = threading.Lock()
_MAX_BUDGET = Decimal("1000000000000")  # 1 万亿，仅防误输入
#: 预览时效（与 lsvc._EXTERNAL_SIGNAL_LOOKBACK_SECONDS 同源）：超 300s 导入即 stale。
PREVIEW_TTL_SECONDS = 300

_CODE_RE = re.compile(r"(\d{6})(?:\.(?:SH|SZ|BJ))?", re.IGNORECASE)


def preview_signature(codes: List[str], formula: str,
                      budget: Optional[Decimal], rows: List[Dict[str, Any]]) -> str:
    """预览内容指纹：代码、公式、计划资金与取价任一变化即变，供前端判断需重算。"""
    payload = {
        "codes": codes,
        "formula": formula,
        "budget": str(budget) if budget is not None else None,
        "prices": {r["code"]: str(r.get("price")) for r in rows},
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]


def _read_budgets() -> Dict[str, float]:
    try:
        raw = json.loads(BUDGET_FILE.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_budgets(data: Dict[str, float]) -> None:
    BUDGET_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = BUDGET_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, BUDGET_FILE)


def get_planned_capital(session_id: int) -> Optional[Decimal]:
    """读取会话计划使用资金；None = 未设置（按组合净值全额自动算量）。"""
    with _BUDGET_LOCK:
        v = _read_budgets().get(str(int(session_id)))
    if v is None:
        return None
    try:
        d = Decimal(str(v))
        return d if d > 0 else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def set_planned_capital(
    session_id: int,
    value: Optional[Decimal | float | int | str],
    engines: Optional[Dict[int, Any]] = None,
) -> Optional[Decimal]:
    """设置/清除会话计划使用资金，并同步运行中引擎（立即生效，无需重启）。"""
    if value is None or str(value).strip() == "":
        d = None
    else:
        try:
            d = Decimal(str(value).strip())
        except (InvalidOperation, TypeError, ValueError):
            raise ValueError("计划使用资金格式无效")
        if d <= 0 or d > _MAX_BUDGET:
            raise ValueError("计划使用资金须大于 0 且不超过 1 万亿元")
        d = d.quantize(Decimal("0.01"))
    with _BUDGET_LOCK:
        data = _read_budgets()
        key = str(int(session_id))
        if d is None:
            data.pop(key, None)
        else:
            data[key] = float(d)
        _write_budgets(data)
    eng = (engines or {}).get(int(session_id))
    if eng is not None and hasattr(eng, "set_planned_capital"):
        eng.set_planned_capital(d)
    return d


def parse_codes(text: str) -> List[str]:
    """从粘贴文本提取 6 位 A 股代码，去重保序，上限 200 只。

    支持：纯 6 位代码、``000009.SZ``、逗号/分号/空格/换行分隔、
    整行通达信预警文本（取首列代码）。
    """
    if not isinstance(text, str):
        return []
    out: List[str] = []
    seen = set()
    for line in text.splitlines():
        for token in re.split(r"[,;，；\s]+", line.strip()):
            if not token:
                continue
            m = _CODE_RE.search(token)
            if m is None:
                continue
            code = m.group(1)
            if code not in seen:
                seen.add(code)
                out.append(code)
                if len(out) >= _MAX_CODES:
                    return out
    return out


def _code_to_symbol(code: str) -> str:
    return code + (".SH" if code.startswith(("5", "6", "9"))
                   else ".SZ" if code.startswith(("0", "2", "3"))
                   else ".BJ")


def _dec_field(row: dict, *names: str) -> Optional[Decimal]:
    for name in names:
        v = row.get(name)
        if isinstance(v, (list, tuple)):
            v = v[0] if v else None
        if v is None or v == "":
            continue
        try:
            d = Decimal(str(v))
            if d > 0:
                return d
        except (InvalidOperation, TypeError, ValueError):
            continue
    return None


def fetch_prices(codes: List[str]) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    """按现价优先批量取价（TQ 快照），失败代码显式列出，不静默补价。"""
    from core.tq.data import TQData

    tq = TQData()
    prices: Dict[str, Dict[str, Any]] = {}
    failed: List[str] = []
    for i in range(0, len(codes), _SNAPSHOT_CHUNK):
        chunk = codes[i:i + _SNAPSHOT_CHUNK]
        symbols = [_code_to_symbol(c) for c in chunk]
        raw: Dict[str, Any] = {}
        try:
            raw = tq.get_market_snapshot_batch(symbols, []) or {}
        except Exception as exc:  # noqa: BLE001 — 行情不可用要明确报错
            logger.warning("[批量报单] 行情快照取数失败：%s", exc)
            failed.extend(chunk)
            continue
        for code, sym in zip(chunk, symbols):
            row = raw.get(sym)
            if not isinstance(row, dict):
                failed.append(code)
                continue
            price = _dec_field(row, "Now", "LastClose", "Open", "Close")
            if price is None:
                failed.append(code)
                continue
            name = str(row.get("Name") or "").strip()
            if isinstance(name, list):
                name = str(name[0] or "").strip() if name else ""
            prices[code] = {"symbol": sym, "price": price, "name": name}
    return prices, failed


def build_signal_content(
    rows: List[Dict[str, Any]], formula_name: str, stamp=None,
) -> str:
    """生成与通达信条件预警 7 列完全一致的信号文本（内存态，不落盘）。

    第 6 列为展示用近似手数，与 ``three_engine_batch_test.py`` 同口径，不参与交易；
    股数完全由平台按策略资金规则自动计算。
    """
    from core.engine.live.timing import now_shanghai

    ts = stamp or now_shanghai()
    stamp_s = ts.strftime("%Y-%m-%d %H:%M")
    lines = []
    for r in rows:
        price = Decimal(str(r["price"]))
        vol = int(price * 100 * 10)
        lines.append("\t".join([
            r["code"], str(r.get("name") or ""), stamp_s, "%.2f" % price,
            "+0.00%", str(vol), formula_name,
        ]) + "\t")
    return "\r\n".join(lines) + "\r\n"


def _estimate_amount(row: dict) -> float:
    """从 preview_external_signals 的行取预计买入金额（策略自动算量结果）。"""
    sizing = row.get("sizing") or []
    if not sizing:
        return 0.0
    first = sizing[0]
    qty = int(first.get("buy_quantity") or 0)
    price = row.get("price")
    if qty <= 0 or price is None:
        return 0.0
    return float(Decimal(str(qty)) * Decimal(str(price)))


def generate_batch_preview(
    db, session_id: int, engines: Dict[int, Any], body: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """生成信号文本并复用现有算量预览；返回 None 表示会话不存在。

    业务校验失败抛 ValueError（API 转 400）。
    """
    from core.services import live_service as lsvc
    from core.engine.live.timing import now_shanghai

    session = db.query(lsvc.LiveSession).filter(
        lsvc.LiveSession.id == session_id).first()
    if session is None:
        return None
    bindings = lsvc.session_external_bindings(db, session_id)
    available = [str(b.get("formula_name") or "") for b in bindings
                 if b.get("formula_name")]
    if not available:
        raise ValueError("会话未绑定「来源=外部文件」的公式，无法生成批量报单信号")
    formula = str(body.get("formula_name") or "").strip() or available[0]
    if formula not in available:
        raise ValueError("公式 %s 未在本会话外部信号绑定中（可用：%s）"
                         % (formula, "、".join(available)))

    codes = parse_codes(str(body.get("codes") or ""))
    if not codes:
        raise ValueError("未识别到有效股票代码（每行一个 6 位代码即可）")
    if len(codes) > _MAX_CODES:
        raise ValueError("单次最多 %d 只" % _MAX_CODES)

    prices, failed = fetch_prices(codes)
    if not prices:
        raise ValueError("全部标的行情不可得（%s），请确认通达信已登录"
                         % "、".join(failed[:8]))
    rows_in = [{"code": c, **prices[c]} for c in codes if c in prices]
    stamp = now_shanghai()
    content = build_signal_content(rows_in, formula, stamp=stamp)

    preview = lsvc.preview_external_signals(
        db, session_id, engines, content=content)
    if preview is None:
        return None

    budget = get_planned_capital(session_id)
    budget_skipped: List[str] = []
    if budget is not None:
        # 计划使用资金兜底：按策略自动算量后累计，超预算行不生成信号
        kept: List[Dict[str, Any]] = []
        total = Decimal("0")
        for r in rows_in:
            prow = next((p for p in preview["rows"]
                         if p.get("code") == r["code"]), None)
            amt = _estimate_amount(prow) if prow else 0.0
            if total + Decimal(str(amt)) > budget:
                budget_skipped.append(r["code"])
                continue
            total += Decimal(str(amt))
            kept.append(r)
        if budget_skipped:
            rows_in = kept
            content = build_signal_content(rows_in, formula, stamp=stamp)
            preview = lsvc.preview_external_signals(
                db, session_id, engines, content=content)

    amounts = [_estimate_amount(r) for r in preview["rows"]
               if r.get("status") == "ok"]
    generated_at = datetime.now()
    preview.update({
        "content": content,
        "formula_name": formula,
        "planned_capital": float(budget) if budget is not None else None,
        "price_source": "tq_snapshot_now",
        "price_failed": failed,
        "budget_skipped": budget_skipped,
        "generated_at": generated_at.isoformat(timespec="seconds"),
        "generated_epoch": time.time(),
        "expires_at": (generated_at + timedelta(
            seconds=PREVIEW_TTL_SECONDS)).isoformat(timespec="seconds"),
        "freshness_seconds": PREVIEW_TTL_SECONDS,
        "signature": preview_signature(codes, formula, budget, rows_in),
        "summary": {
            **preview["summary"],
            "code_count": len(codes),
            "priced": len(rows_in),
            "estimated_amount": round(sum(amounts), 2),
            "max_single_amount": round(max(amounts), 2) if amounts else 0.0,
        },
    })
    return preview


def submit_batch_order(
    db, session_id: int, engines: Dict[int, Any], body: Dict[str, Any],
) -> Tuple[bool, Any]:
    """G2 提交前重算：按提交瞬间的现价与预算重新算量，再走原导入链。

    避免用户拿着超过 300s 时效（或预算/股价已变）的旧预览直接报单，保证
    「看到的股数 == 实际提交股数」。返回 ``(True, {preview, import,
    recalculated, price_changes})``；业务校验失败返回 ``(False, (code, msg))``。
    """
    from core.services import live_service as lsvc

    engine = (engines or {}).get(int(session_id))
    if engine is None:
        return False, (409, "会话未运行：批量报单要求运行中会话")
    if getattr(engine, "_clear_buy_halt", False):
        return False, (409, "一键清仓联动停买中：请先在「批量报单」页解除停买后再报单")
    preview = generate_batch_preview(db, session_id, engines, body)
    if preview is None:
        return False, (404, "资源不存在")
    if preview["summary"]["ok"] <= 0:
        reasons = [r.get("reason") for r in preview["rows"]
                   if r.get("status") not in ("ok", "blank", "header")
                   and r.get("reason")]
        return False, (400, "提交前重算后无可导入行：%s"
                       % ("；".join(dict.fromkeys(reasons))[:200] or "请检查资金/名额/时段"))
    # 与用户点击时的预览价格对比，显式回报变动（不静默按新价下单）。
    previous = (body or {}).get("previous_prices") or {}
    changes = []
    if isinstance(previous, dict):
        for r in preview["rows"]:
            code = r.get("code")
            old = previous.get(code)
            new = r.get("price")
            if code and old is not None and new is not None:
                try:
                    old_d, new_d = Decimal(str(old)), Decimal(str(new))
                    if old_d > 0 and new_d != old_d:
                        changes.append({
                            "code": code,
                            "old_price": float(old_d),
                            "new_price": float(new_d),
                            "change_pct": round(
                                float((new_d - old_d) / old_d * 100), 3),
                        })
                except (InvalidOperation, ZeroDivisionError):
                    continue
    ok_flag, result = lsvc.import_external_signals(
        db, session_id, engines, content=preview["content"])
    if not ok_flag:
        return False, result
    return True, {
        "preview": preview,
        "import": result,
        "recalculated": True,
        "price_changes": changes,
    }
