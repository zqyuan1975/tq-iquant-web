"""投资平台 ↔ 交易引擎柜台持仓对照（TDX / QMT / 掘金三引擎同逻辑）。

设计口径（2026-12-30）：
- **只在引擎已启动、会话运行中调用**；三引擎共用同一套归一、比对与委托前排重函数：
  TDX `TdxTqDispatcher.get_positions()` → TQ `query_stock_positions`；
  QMT / 掘金 `HttpBridgeDispatcher.query_positions()` → 桥 `/positions`。
- **真实数量、可卖量、成本价一律以柜台为准**（成本价＝券商合并均价 Cbj /
  m_dOpenPrice），镜面覆盖平台虚拟账本后才做止损/止盈/回撤风控，避免平台台账
  残留幽灵仓或平台成交均价漂移导致风控失准。
- **读取失败 fail-closed**：绝不把「查询异常 / 未登录 / 桥离线」当成「真实零持仓」，
  调用方必须跳过本轮对照并标 `unavailable`。
- **委托前强制比对排重**：整批提交前拉一次真实持仓与柜台在途委托；BUY 命中
  真实持仓或同向在途即拦，SELL 不在真实持仓或可卖量不足即拦/收窄。
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

logger = logging.getLogger(__name__)


_EXCHANGE_ALIASES = {
    "SHSE": "SH", "SSE": "SH", "SH": "SH",
    "SZSE": "SZ", "SZ": "SZ",
    "BSE": "BJ", "BJSE": "BJ", "BJ": "BJ",
}


def canonical_exchange(exch: str) -> str:
    """交易所后缀归一到平台/通达信口径（SH / SZ / BJ）。

    掘金桥 /positions 返回 ``exchange="SHSE"|"SZSE"``，QMT 桥与平台股票池用
    ``"SH"|"SZ"``。不归一会让掘金全部真实持仓与池代码不匹配，被判「池外」
    导致主持仓表空、委托前排重失效（2026-12-30 实证：87 笔全部落池外）。
    """
    e = str(exch or "").strip().upper()
    return _EXCHANGE_ALIASES.get(e, e)


def canonical_code(code: str) -> str:
    """带后缀代码归一：``600339.SHSE -> 600339.SH``、``002261.SZSE -> 002261.SZ``。"""
    text = str(code or "").strip().upper()
    if "." not in text:
        return text
    inst, exch = text.rsplit(".", 1)
    return "%s.%s" % (inst, canonical_exchange(exch)) if inst else text


def normalize_code(row: dict) -> str:
    """真实持仓/委托行代码归一：symbol 优先，桥行回退 instrument + exchange。"""
    if not isinstance(row, dict):
        return ""
    code = str(row.get("symbol") or "").strip()
    if code:
        return canonical_code(code)
    inst = str(row.get("instrument") or "").strip()
    exch = canonical_exchange(row.get("exchange"))
    return "%s.%s" % (inst, exch) if inst and exch else ""


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return default


def _to_cost(value: Any) -> Optional[float]:
    """成本价归一；None / <=0 一律视作「成本未知」，绝不用现价冒充。"""
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if num <= 0 or num != num or num in (float("inf"), float("-inf")):
        return None
    return num


def fetch_counter_positions_raw(dispatcher: Any) -> Optional[List[dict]]:
    """从已在线引擎拉一次柜台原始持仓行；读取失败返回 None（fail-closed）。

    原始行供 LiveEngine 镜面覆盖/导入/清幽灵仓复用同一份读取结果（不二次读柜台）。
    """
    fn = getattr(dispatcher, "get_positions", None) or getattr(
        dispatcher, "query_positions", None)
    if not callable(fn):
        return None
    try:
        rows = fn()
    except Exception:  # noqa: BLE001 — 读失败绝不当空仓
        logger.warning("柜台持仓读取失败（fail-closed，跳过本轮对照）", exc_info=True)
        return None
    if rows is None or not isinstance(rows, (list, tuple)):
        return None
    return [r for r in rows if isinstance(r, dict)]


def normalize_positions(rows: Iterable[dict]) -> List[dict]:
    """原始柜台行 → 统一形状 ``{code, volume, available, cost, market_value}``。

    `cost` 为 None 表示券商未给成本（未知），绝不用现价冒充。
    """
    out: List[dict] = []
    for r in rows:
        code = normalize_code(r)
        if not code:
            continue
        vol = max(0, _to_int(r.get("volume")))
        avail_raw = r.get("available")
        if avail_raw is None:
            # available 列缺失时保守按持仓量；显式 0 表示 T+1 锁定，不得回退
            avail = vol
        else:
            avail = max(0, min(vol, _to_int(avail_raw)))
        out.append({
            "code": code,
            "volume": vol,
            "available": avail,
            "cost": _to_cost(r.get("cost")),
            "market_value": _to_cost(r.get("market_value")),
        })
    return out


def fetch_counter_positions(dispatcher: Any) -> Optional[List[dict]]:
    """拉一次柜台真实持仓并归一；读取失败返回 None（fail-closed）。"""
    raw = fetch_counter_positions_raw(dispatcher)
    return None if raw is None else normalize_positions(raw)


def fetch_counter_open_orders(dispatcher: Any) -> Optional[Set[Tuple[str, str]]]:
    """拉柜台未终结委托的 ``(code, direction)`` 集合；读失败返回 None。"""
    fn = getattr(dispatcher, "get_orders", None) or getattr(
        dispatcher, "query_orders", None)
    if not callable(fn):
        return set()
    try:
        rows = fn()
    except Exception:  # noqa: BLE001
        logger.warning("柜台委托读取失败（委托前排重降级）", exc_info=True)
        return None
    if rows is None or not isinstance(rows, (list, tuple)):
        return None
    out: Set[Tuple[str, str]] = set()
    terminal = {"filled", "fill", "canceled", "cancelled", "cancel",
                "rejected", "reject", "error", "failed",
                "已成交", "已撤", "废单", "拒单"}
    # QMT / 掘金桥 /orders 的 status 是整数枚举（54=已撤、56=已成、57=废单），
    # 仅按字符串匹配会把全部历史终态单误判成「未终结在途」，让委托前排重
    # 把所有已持有/曾买过的标的全拦下（2026-12-30 实证）。
    terminal_codes = {54, 56, 57}
    for r in rows:
        if not isinstance(r, dict):
            continue
        code = normalize_code(r)
        if not code:
            continue
        status = str(r.get("status_text") or r.get("status") or "").strip().lower()
        if status in terminal:
            continue
        try:
            if int(r.get("status")) in terminal_codes:
                continue
        except (TypeError, ValueError, OverflowError):
            pass
        side = str(r.get("direction") or r.get("side") or "").strip().lower()
        side = "buy" if side.startswith("buy") else (
            "sell" if side.startswith("sell") else "")
        out.add((code, side))
    return out


def summarize_positions(real_positions: Sequence[dict],
                        virtual_holdings: Optional[Dict[str, int]] = None
                        ) -> dict:
    """柜台真实持仓摘要 + 与平台虚拟台账的差异（仅统计，不改账本）。"""
    held = [r for r in real_positions if int(r.get("volume") or 0) > 0]
    real_map = {r["code"]: int(r["volume"]) for r in held}
    virt = {str(k): int(v or 0) for k, v in (virtual_holdings or {}).items()
            if int(v or 0) > 0}
    all_codes = sorted(set(real_map) | set(virt))
    diffs = [{"code": c, "real": real_map.get(c, 0),
              "virtual": virt.get(c, 0)}
             for c in all_codes if real_map.get(c, 0) != virt.get(c, 0)]
    return {
        "real_count": len(held),
        "real_quantity": sum(real_map.values()),
        "real_cost_known": sum(1 for r in held if r.get("cost") is not None),
        "virtual_count": len(virt),
        "virtual_quantity": sum(virt.values()),
        "diff_count": len(diffs),
        "diffs": diffs,
        "positions": held,
    }


def virtual_holdings_of(engine: Any) -> Dict[str, int]:
    """从 LiveEngine 内存虚拟账本按代码聚合持仓数量。"""
    out: Dict[str, int] = {}
    ctx = getattr(engine, "ctx", None)
    for port in (getattr(ctx, "portfolios", None) or []):
        for strat in (getattr(port, "strategies", None) or []):
            for code, pos in (getattr(strat, "positions", None) or {}).items():
                qty = int(getattr(pos, "quantity", 0) or 0)
                if qty > 0:
                    out[code] = out.get(code, 0) + qty
    return out


def pre_submit_filter(items: Sequence[dict],
                      real_positions: Optional[Sequence[dict]],
                      open_order_keys: Optional[Set[Tuple[str, str]]] = None
                      ) -> Tuple[List[Optional[int]], List[str]]:
    """委托前按柜台真实持仓/在途委托排重，返回 ``(quantity_override, reasons)``。

    - ``quantity_override[i]`` 为 None 表示保持原委托量；整数表示按柜台可卖收窄；
    - ``reasons[i]`` 非空即拦截该笔（不进入提交链）。
    - 真实持仓读取失败（None）→ 全部放行、原因标注不可用（由主提交链既有闸门兜底）。
    """
    n = len(items)
    reasons: List[str] = [""] * n
    overrides: List[Optional[int]] = [None] * n
    if real_positions is None:
        return overrides, reasons
    real = {r["code"]: r for r in real_positions
            if int(r.get("volume") or 0) > 0}
    opens = open_order_keys or set()
    for i, raw in enumerate(items):
        row = dict(raw or {})
        code = str(row.get("stock_code") or "").strip().upper()
        side = str(row.get("trade_type") or "").strip().lower()
        try:
            qty = int(row.get("quantity") or 0)
        except (TypeError, ValueError, OverflowError):
            qty = 0
        if not code or qty <= 0:
            continue
        if side in ("buy", "b"):
            if code in real:
                reasons[i] = ("柜台已持有 %s（%d 股，成本 %s），委托前排重跳过"
                              % (code, real[code]["volume"], real[code]["cost"]))
            elif (code, "buy") in opens:
                reasons[i] = "柜台已有 %s 未终结买入委托，委托前排重跳过" % code
        elif side in ("sell", "s"):
            r = real.get(code)
            if r is None:
                reasons[i] = "柜台无 %s 持仓，委托前比对跳过" % code
                continue
            avail = int(r.get("available") if r.get("available") is not None
                        else r["volume"])
            if avail <= 0:
                reasons[i] = "%s 柜台可卖量为 0（T+1 锁定），委托前跳过" % code
            elif qty > avail:
                overrides[i] = avail
    return overrides, reasons
