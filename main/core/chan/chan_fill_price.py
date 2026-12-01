"""缠论实盘 14:31–14:50 自动成交价口径（2026-12-01 定稿）。

口径（用户定稿，实盘唯一出口）：
  1. **基准价** = 14:30 那根 30 分钟 bar 的收盘价（等价于 14:31 第一分钟开盘价）；
  2. **挂单价** = 买价 +1 个最小价位、卖价 −1 个；
  3. **追价** = 未成交按 ±1 tick 递进，最多 ``requote_max_attempts`` 次（默认 2）；
  4. **放弃** = 14:50 未成交撤单，不留次日；14:50 只作放弃时点，**不作定价依据**。

约束：挂单价一律受当日涨跌停与连续竞价价格笼子夹取（夹取方向与平台
``live_engine`` 同口径：买价不超过涨停/笼子上界，卖价不低于跌停/笼子下界），
股数取整百由 ``chan_execution_service`` 负责，本模块只管价。

本模块是**纯函数 + 只读取数**：不写库、不下单、不驱动 UI，方便单测。
"""
from __future__ import annotations

import logging
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Dict, Optional, Tuple

from core.config import load_config

logger = logging.getLogger("core.chan.fill_price")

#: 基准价来源（写进下单记录，事后可核）
BASIS_BAR_1430 = "bar_1430_close"
BASIS_SIGNAL = "signal_price_fallback"
BASIS_ENTRY = "entry_price_fallback"

DEFAULTS: Dict[str, Any] = {
    "basis": BASIS_BAR_1430,      # 14:30 那根 30m 收盘（= 14:31 首分钟开盘）
    "tick_offset": 1,             # 买 +N tick / 卖 −N tick 挂单
    "requote_max_attempts": 2,    # 未成交追价次数上限（0 = 不追价）
    "give_up_at": "14:50",        # 未成交撤单时点（放弃时点，不作定价依据）
    "limit_safety_ticks": 1,      # 涨跌停夹取余量（跳），与平台同口径
    "cage_enabled": True,         # 价格笼子夹取（连续竞价）
}


def config() -> Dict[str, Any]:
    """当前生效的成交价口径（config.chan.live_fill，缺省即定稿口径）。"""
    raw = {}
    try:
        raw = ((load_config() or {}).get("chan") or {}).get("live_fill") or {}
    except Exception:  # noqa: BLE001
        raw = {}
    out = dict(DEFAULTS)
    if isinstance(raw, dict):
        for key in DEFAULTS:
            if raw.get(key) is not None:
                out[key] = raw[key]
    try:
        out["tick_offset"] = max(0, int(out["tick_offset"]))
    except (TypeError, ValueError):
        out["tick_offset"] = DEFAULTS["tick_offset"]
    try:
        out["requote_max_attempts"] = max(0, int(out["requote_max_attempts"]))
    except (TypeError, ValueError):
        out["requote_max_attempts"] = DEFAULTS["requote_max_attempts"]
    try:
        out["limit_safety_ticks"] = max(0, int(out["limit_safety_ticks"]))
    except (TypeError, ValueError):
        out["limit_safety_ticks"] = DEFAULTS["limit_safety_ticks"]
    out["cage_enabled"] = bool(out.get("cage_enabled", True))
    out["basis"] = str(out.get("basis") or BASIS_BAR_1430)
    out["give_up_at"] = str(out.get("give_up_at") or "14:50")
    return out


def tick_of(code: str) -> float:
    """该标的合法最小价位（ETF/可转债等由 market_rules 提供）。"""
    try:
        from core.engine.market_rules import tick_size
        tick = float(tick_size(str(code)[:6]))
    except Exception:  # noqa: BLE001
        tick = 0.01
    return tick if tick > 0 else 0.01


def _round(price: float, tick: float) -> float:
    """按价位四舍五入到合法 tick（内部统一 Decimal，避免浮点尾差）。"""
    try:
        dec = Decimal(str(price))
        step = Decimal(str(tick))
        n = (dec / step).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        return float((n * step).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP))
    except Exception:  # noqa: BLE001
        return round(float(price), 3)


def bar_1430_close(dispatcher, code: str, day: str = "") -> Tuple[Optional[float], str]:
    """取 14:30 那根 30 分钟 bar 的收盘价（当日；取不到返回 (None, 原因)）。

    只读 dispatcher 既有行情接口（``query_quote``），不新增取数路径。
    ``day`` 为空＝今天（上海时区）；历史日可显式传 ``YYYY-MM-DD``。
    """
    fn = getattr(dispatcher, "query_quote", None)
    if not callable(fn):
        return None, "通道不支持 30 分钟行情（query_quote 缺失）"
    if not day:
        try:
            from core.engine.live.timing import now_shanghai
            day = now_shanghai().strftime("%Y-%m-%d")
        except Exception:  # noqa: BLE001
            day = ""
    want_day = str(day).replace("-", "")[:8]
    try:
        bars = fn(code, "30m", count=20) or []
    except TypeError:
        bars = fn(code) or []
    except Exception as exc:  # noqa: BLE001
        return None, "30 分钟行情取数失败：%s" % exc
    hit = None
    for bar in bars:
        stime = str((bar or {}).get("stime") or "")
        if len(stime) < 12:
            continue
        if want_day and stime[:8] != want_day:
            continue
        if stime[8:12] != "1430":
            continue
        try:
            close = float(bar.get("close") or 0)
        except (TypeError, ValueError):
            close = 0.0
        if close > 0:
            hit = close
    if hit is None:
        return None, "当日 14:30 的 30 分钟收线根缺失"
    return hit, ""


def _clamp_limits(direction: str, price: float, tick: float,
                  info: Optional[dict], safety_ticks: int) -> Tuple[float, Optional[dict]]:
    """夹进当日涨跌停（买 ≤ 涨停 − N tick；卖 ≥ 跌停 + N tick）。"""
    if not info:
        return price, None
    try:
        up = float(info.get("limit_up") or 0)
        down = float(info.get("limit_down") or 0)
    except (TypeError, ValueError):
        return price, None
    margin = tick * float(safety_ticks)
    clamped = price
    if direction == "buy" and up > 0:
        clamped = min(price, up - margin)
    elif direction == "sell" and down > 0:
        clamped = max(price, down + margin)
    clamped = _round(clamped, tick)
    if clamped <= 0 or clamped == price:
        return clamped, None
    return clamped, {
        "kind": "limit", "from": price, "to": clamped,
        "limit_up": up, "limit_down": down,
        "source": info.get("source") or "",
    }


def _clamp_cage(direction: str, price: float, tick: float,
                cage: Optional[dict]) -> Tuple[float, Optional[dict]]:
    """夹进连续竞价价格笼子（买 ≤ 基准×(1+比例)；卖 ≥ 基准×(1−比例)）。"""
    if not cage or not cage.get("supported"):
        return price, None
    base = cage.get("base")
    ratio = cage.get("ratio")
    if base is None or ratio is None:
        return price, None
    try:
        base_dec = Decimal(str(base))
        ratio_dec = Decimal(str(ratio))
        if str(direction).lower() == "sell":
            bound = base_dec * (Decimal("1") - ratio_dec)
            out = max(Decimal(str(price)), bound)
        else:
            bound = base_dec * (Decimal("1") + ratio_dec)
            out = min(Decimal(str(price)), bound)
        clamped = _round(float(out), tick)
    except Exception:  # noqa: BLE001
        return price, None
    if clamped <= 0 or clamped == price:
        return clamped, None
    return clamped, {
        "kind": "cage", "from": price, "to": clamped,
        "base": float(base_dec), "base_kind": cage.get("base_kind") or "",
        "ratio": float(ratio_dec), "bound": _round(float(bound), tick),
    }


def resolve(engine: str, code: str, direction: str, snap: Dict[str, Any],
            explicit: Optional[float] = None,
            dispatcher=None, day: str = "") -> Dict[str, Any]:
    """算出本次挂单价并留下完整口径证据。

    返回 ``{price, ok, reason, basis, basis_price, basis_source, tick,
    tick_offset, raw_price, clamps, requote_max_attempts, give_up_at}``。
    ``ok=False`` 时 ``price`` 为 None，调用方必须拒单（fail-closed）。

    优先级：人工显式价（仍受涨跌停/笼子约束）> 14:30 收线根 > 命令单价
    （``snapshot.signal_price``）> 纪律计划入场价。基准来源变化会写进
    ``basis_source``，事后可核对「这一单挂的是哪根价」。
    """
    cfg = config()
    tick = tick_of(code)
    snap = snap or {}
    basis_price: Optional[float] = None
    basis_source = ""
    notes = []

    try:
        if explicit is not None and float(explicit) > 0:
            basis_price, basis_source = float(explicit), "explicit"
    except (TypeError, ValueError):
        pass

    if basis_price is None and str(cfg["basis"]) == BASIS_BAR_1430:
        value, why = bar_1430_close(dispatcher, code, day)
        if value:
            basis_price, basis_source = value, BASIS_BAR_1430
        else:
            notes.append(why)
            logger.warning("缠论挂单价：%s 取不到 14:30 收线根（%s），按命令单价回退",
                           code, why)

    if basis_price is None:
        for key, source in ((snap.get("signal_price"), BASIS_SIGNAL),
                            ((snap.get("discipline_input") or {}).get("entry_price"),
                             BASIS_ENTRY),
                            ((snap.get("discipline_computed") or {}).get("entry_price"),
                             BASIS_ENTRY)):
            try:
                if key is not None and float(key) > 0:
                    basis_price, basis_source = float(key), source
                    notes.append("基准价回退为 %s（%s）" % (source, key))
                    break
            except (TypeError, ValueError):
                continue

    out: Dict[str, Any] = {
        "basis": cfg["basis"], "basis_price": basis_price,
        "basis_source": basis_source, "tick": tick,
        "tick_offset": int(cfg["tick_offset"]),
        "requote_max_attempts": int(cfg["requote_max_attempts"]),
        "give_up_at": cfg["give_up_at"], "clamps": [], "notes": notes,
        "raw_price": None, "price": None, "ok": False, "reason": "",
    }
    if basis_price is None or basis_price <= 0:
        out["reason"] = ("缺少可执行基准价（14:30 收线根 / signal_price / "
                         "计划入场价均缺失），%s 通道必须显式限价，拒绝下单" % engine)
        return out

    base = _round(basis_price, tick)
    # 人工显式价就是最终价（只做涨跌停/笼子夹取与取整），不再叠加口径偏移
    offset = 0.0 if basis_source == "explicit" else tick * int(cfg["tick_offset"])
    raw = base + offset if str(direction).lower() == "buy" else base - offset
    price = _round(raw, tick)
    out["raw_price"] = price

    clamps = []
    try:
        limit_info = None
        fn = getattr(dispatcher, "price_limit_info", None)
        if callable(fn):
            limit_info = fn(code)
    except Exception as exc:  # noqa: BLE001
        logger.warning("缠论挂单价：%s 涨跌停取价失败（%s），按未知跳过夹取", code, exc)
        notes.append("涨跌停取价失败：%s" % exc)
        limit_info = None
    price, hit = _clamp_limits(direction, price, tick, limit_info,
                               int(cfg["limit_safety_ticks"]))
    if hit:
        clamps.append(hit)

    if cfg["cage_enabled"]:
        cage = None
        try:
            fn = getattr(dispatcher, "price_cage_info", None)
            if callable(fn):
                cage = fn(code, "sell" if str(direction).lower() == "sell" else "buy")
        except Exception as exc:  # noqa: BLE001
            logger.warning("缠论挂单价：%s 价格笼子取价失败（%s），跳过笼子夹取", code, exc)
            notes.append("价格笼子取价失败：%s" % exc)
        price, hit = _clamp_cage(direction, price, tick, cage)
        if hit:
            clamps.append(hit)

    out["clamps"] = clamps
    if price <= 0:
        out["reason"] = "夹取后价格非法（%s），拒绝下单" % price
        return out
    out["price"] = price
    out["ok"] = True
    return out


def describe(caliber: Dict[str, Any]) -> str:
    """一句话口径说明（写 note / 审计 reason 用）。"""
    if not isinstance(caliber, dict) or not caliber.get("price"):
        return ""
    parts = [
        "挂单价 %s" % caliber.get("price"),
        "基准 %s（%s）" % (caliber.get("basis_price"), caliber.get("basis_source")),
        "偏移 %+d tick" % int(caliber.get("tick_offset") or 0),
        "追价上限 %s 次" % caliber.get("requote_max_attempts"),
        "放弃 %s" % caliber.get("give_up_at"),
    ]
    if caliber.get("clamps"):
        parts.append("夹取 %d 次" % len(caliber["clamps"]))
    if caliber.get("notes"):
        parts.append("；".join(str(x) for x in caliber["notes"]))
    return "，".join(parts)
