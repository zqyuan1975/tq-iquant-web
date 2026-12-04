# -*- coding: utf-8 -*-
"""缠论指数日线缓存（399006 等）：TQ 取数 → vendored K 线缓存格式。

用途
----
``growth_line``（创业板禁买线）与大盘判据只读指数收盘，不参与选股/信号/交易。
缓存命名 ``INDEX_<code>_day.json``，与 vendored ``save_kline_cache`` 完全同结构
（code/period/market/saved_at/rows），额外记录 ``source`` / ``updated_at`` /
``first_date`` / ``last_date``，便于审计与增量判断。

指数隔离
--------
vendored 池构建、cache_guard、main.py 扫描均只匹配 ``A_*_day.json``；
本模块固定写 ``INDEX_`` 前缀 + ``market="INDEX"``，因此指数永远不会进入
候选池、不会参与信号计算、也不会成为可交易标的。

增量
----
已有缓存时从最后日期前推 5 个自然日重取（防除权/补数），按日期去重合并；
无缓存时从 ``start``（默认 end-500 天）取起。
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional

from core.chan.chan_codes import norm_code

CACHE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "vendor", "chan_v12", "state", "data_cache")
_SOURCE = "TQData.get_history_raw"

#: TQ 指数代码后缀（默认深市；上证/深证成指等按需扩展）
_INDEX_SYMBOL = {
    "399006": "399006.SZ",
    "399001": "399001.SZ",
    "000001": "000001.SH",
    "000300": "000300.SH",
    "000905": "000905.SH",
}


def _path(code: str, market: str = "INDEX") -> str:
    return os.path.join(CACHE_DIR, f"{market}_{norm_code(code) or '000000'}_day.json")


def _read(code: str, market: str = "INDEX") -> Dict[str, Any]:
    p = _path(code, market)
    if not os.path.exists(p):
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f) or {}
    except (OSError, json.JSONDecodeError, TypeError):
        return {}


def _symbol(code: str) -> str:
    c = norm_code(code) or "000000"
    return _INDEX_SYMBOL.get(c, f"{c}.SZ")


def ensure_index_day(code: str = "399006", start: Optional[str] = None,
                     end: Optional[str] = None, market: str = "INDEX",
                     force: bool = False) -> Dict[str, Any]:
    """拉取/增量刷新指数日线并落 vendored 缓存，返回统计。

    ``force=True`` 时忽略已有缓存，从 ``start`` 全量重取。
    """
    from core.tq.data import TQData

    code = norm_code(code) or "000000"
    end_d = date.fromisoformat(end) if end else date.today()
    payload = {} if force else _read(code, market)
    rows_old: List[Dict[str, Any]] = list(payload.get("rows") or [])
    max_old = max((str(r.get("date"))[:10] for r in rows_old), default=None)
    if start:
        start_d = date.fromisoformat(start)
    elif max_old:
        start_d = date.fromisoformat(max_old) - timedelta(days=5)
    else:
        start_d = end_d - timedelta(days=500)
    if max_old and date.fromisoformat(max_old) - timedelta(days=5) > start_d:
        start_d = date.fromisoformat(max_old) - timedelta(days=5)
    if start_d > end_d:
        start_d = end_d - timedelta(days=5)

    sym = _symbol(code)
    raw = TQData().get_history_raw(
        stocks=[sym], periods=["1d"], start=start_d.strftime("%Y%m%d"),
        end=end_d.strftime("%Y%m%d"), dividend_type="front", count=-1)
    frame = (raw or {}).get("1d") or {}
    close = frame.get("Close")
    if close is None or getattr(close, "empty", True):
        return {"ok": False, "code": code, "reason": "TQ 返回空（检查 TQ 连接/代码）",
                "cached_rows": len(rows_old), "path": _path(code, market)}

    def _col(name: str) -> List[Any]:
        c = frame.get(name)
        cols_idx = getattr(c, "columns", None)
        cols_list = list(cols_idx) if cols_idx is not None else []
        if c is None or not cols_list:
            return [None] * len(close)
        key = sym if sym in cols_list else (code if code in cols_list else None)
        if key is None:
            return [None] * len(close)
        return c[key].to_list()

    cols = {n: _col(n) for n in ("Open", "High", "Low", "Close", "Volume", "Amount")}
    merged: Dict[str, Dict[str, Any]] = {str(r.get("date"))[:10]: r for r in rows_old}
    fetched = 0
    for i, ts in enumerate(close.index):
        d = str(ts)[:10]
        c = cols["Close"][i]
        if c is None or c != c:  # NaN
            continue
        row = {"date": d, "open": float(cols["Open"][i] or c),
               "high": float(cols["High"][i] or c),
               "low": float(cols["Low"][i] or c), "close": float(c),
               "volume": float(cols["Volume"][i] or 0),
               "amount": float(cols["Amount"][i] or 0)}
        merged[d] = row
        fetched += 1
    rows = [merged[d] for d in sorted(merged)]
    now_iso = datetime.now().isoformat(timespec="seconds")
    out = {
        "code": code, "period": "day", "market": market,
        "saved_at": now_iso, "updated_at": now_iso, "source": _SOURCE,
        "symbol": sym, "first_date": rows[0]["date"] if rows else None,
        "last_date": rows[-1]["date"] if rows else None,
        "rows_count": len(rows), "rows": rows,
    }
    os.makedirs(CACHE_DIR, exist_ok=True)
    path = _path(code, market)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)
    os.replace(tmp, path)
    return {"ok": True, "code": code, "path": path, "rows": len(rows),
            "fetched": fetched, "first_date": out["first_date"],
            "last_date": out["last_date"], "incremental": bool(rows_old),
            "source": _SOURCE, "updated_at": now_iso}


def ensure_index_range(codes: Iterable[str], start: str, end: str,
                       market: str = "INDEX") -> Dict[str, Dict[str, Any]]:
    """批量确保指数覆盖（回测/实盘启动前调用，失败逐只返回原因）。"""
    out: Dict[str, Dict[str, Any]] = {}
    for c in codes:
        try:
            out[str(c)] = ensure_index_day(c, start=start, end=end, market=market)
        except Exception as exc:  # noqa: BLE001 单只失败不影响其它指数
            out[str(c)] = {"ok": False, "code": str(c), "reason": str(exc)}
    return out
