"""缠论实盘「演练 / 教程」数据装配（纯只读）。

红线：
- 只读：不写 ``live_orders`` / ``live_trades`` / ``chan_order_sheet``，不写任何状态文件；
- 不驱动客户端：本模块不 import 下单通道、不创建 dispatcher、不调用 ``place_order``；
- 不编造：取不到的数据一律返回 ``available=False`` 与原因，前端显示「该步无数据」。

演练用到的真实样本：
- 选票链路：最近一份 ``data/chan/market_first_<day>.json`` 全市场链路留档；
- 逐根判定：30 分钟缓存 + 已有判定记录（缺失才按同一判据重算）；
- 仓位：vendored v1.2 纪律闸（``chan_discipline_service.evaluate``，纯子进程计算）；
- 价格：14:30 收线根 + 1 tick，涨跌停夹取；价格笼子按配置比例、以 14:30 收线价
  代入（历史无盘口，前端明确标注演练口径）。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from core.chan.chan_codes import norm_code
from . import chan_caliber_service as caliber
from .chan_codes import norm_code
from . import chan_judge_archive as judge_archive
from . import chan_review_service as review

logger = logging.getLogger("core.chan.drill")

DISCLAIMER = "演练模式 · 不产生真实交易"
SAMPLE_LIMIT = 24

#: 每根 30 分钟 bar 的教程文案（不堆术语，一句话说清为什么看它）
BAR_META: Dict[str, Dict[str, str]] = {
    "10:00": {"label": "10:00", "why": "第一根收线，先看有没有底分型；没有底分型就没有入场的前提。"},
    "10:30": {"label": "10:30", "why": "第二根，继续看底分型与 MACD 是否同时转强。"},
    "11:00": {"label": "11:00", "why": "上午最后一小时，观察动能有没有延续。"},
    "11:30": {"label": "11:30", "why": "上午收盘根；仍未共振就继续等下午。"},
    "13:30": {"label": "13:30", "why": "下午第一根，重新评估底分型与金叉。"},
    "14:00": {"label": "14:00", "why": "距最后可交易根还有一根，检查是否接近触发。"},
    "14:30": {"label": "14:30（最后可交易根）", "why": "最后一个可交易判定根：last_bar 只认这一根，any_bar 是 10:00…14:30 的聚合结论；命中才进入 14:31–14:50 成交窗口。"},
    "15:00": {"label": "15:00（只留档）", "why": "收盘根只用于留档复盘，不能作为当天交易依据。"},
}

#: 链路阶段教程文案
STAGE_META: Dict[str, Dict[str, str]] = {
    "market_snapshot": {
        "label": "全市场快照",
        "why": "先拿到所有股票当日的价格、市值、换手率、成交额；没有这张底表，后面的流动性判断无从谈起。",
    },
    "liquidity+risk": {
        "label": "流动性 / 风险剔除",
        "why": "把成交太冷、市值太小、换手率异常、妖股或暴雷的票先去掉，避免选到买不进或一买就砸的票。",
    },
    "kline": {
        "label": "补日 K",
        "why": "缠论结构要日线历史；没有足够日 K 的票不参与判定，避免用半截数据算出看似正常的结论。",
    },
    "minute30": {
        "label": "补 30 分钟 K",
        "why": "次日入场只看 30 分钟级别；缺根会标 stale（缺根≠无信号），修好前不建单，绝不拿上一根顶替。",
    },
    "signals": {
        "label": "缠论买点",
        "why": "在日线上找一买 / 二买 / 类二买；没有买点结构的票不进入下一步。",
    },
    "three_step": {
        "label": "三步法出池",
        "why": ("缠论定位置，威科夫定真假：威科夫≥2、均线≥5，再按六道入场闸"
                "（周线↑ / 成交额>0.8 亿 / 结构目标 R / 市场宽度 / 成长股禁买线 / 同板块≤2）"
                "逐项拦，全部通过才进实盘池，宁缺毋滥。"),
    },
}

_SEQ_CACHE: Dict[Tuple[str, str], Dict[str, Any]] = {}
_JUDGE_CACHE: Dict[Tuple[str, str], Dict[str, Any]] = {}
_POOL_DETAIL_CACHE: Dict[str, Dict[str, Any]] = {}
_SIZING_CACHE: Dict[Tuple[str, str, float], Dict[str, Any]] = {}


def _norm_day(day: Optional[str]) -> str:
    text = str(day or "").replace("-", "")
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return str(day or datetime.now().strftime("%Y-%m-%d"))[:10]


def _next_weekday(day: str) -> str:
    """交易日历未覆盖时，用下一个工作日作为「次日」占位（只用于找样本，不参与交易）。"""
    from datetime import timedelta
    try:
        d = datetime.strptime(day, "%Y-%m-%d").date() + timedelta(days=1)
    except ValueError:
        return day
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.isoformat()


def _latest_artifact_day() -> Optional[str]:
    """最近一份全市场链路留档日（只读目录，不重跑链路）。"""
    try:
        files = sorted(caliber._runs_dir().glob("market_first_*.json"), reverse=True)  # noqa: SLF001
    except OSError:
        return None
    for path in files:
        tag = path.stem.replace("market_first_", "")
        if len(tag) == 10:
            return tag
    return None


def _names() -> Dict[str, str]:
    try:
        return caliber._name_map()  # noqa: SLF001
    except Exception:  # noqa: BLE001
        return {}


def _min30_rows(code: str) -> List[Dict[str, Any]]:
    try:
        from . import chan_data_service as data
        rows = data._load_rows(norm_code(code), "A", period="min30")  # noqa: SLF001
        return rows if isinstance(rows, list) else []
    except Exception as exc:  # noqa: BLE001
        logger.warning("演练读取 30 分钟缓存失败(%s)：%s", code, exc)
        return []


def _daily_rows(code: str, day: str) -> List[Dict[str, Any]]:
    try:
        from . import chan_data_service as data
        rows = data._load_rows(norm_code(code), "A", period="day")  # noqa: SLF001
    except Exception as exc:  # noqa: BLE001
        logger.warning("演练读取日线缓存失败(%s)：%s", code, exc)
        return []
    return sorted([r for r in rows if str(r.get("date"))[:10] <= day],
                  key=lambda r: str(r.get("date")))


def _bar_label(second: Any) -> str:
    text = str(second or "")
    if len(text) >= 4:
        return f"{text[:2]}:{text[2:4]}"
    return text


def _bars_of_day(code: str, day: str) -> List[Dict[str, Any]]:
    rows = [r for r in _min30_rows(code) if str(r.get("date"))[:10] == day]
    return sorted(rows, key=lambda r: str(r.get("second")))


def _complete_days(code: str, not_after: str) -> List[str]:
    """该票 30 分钟缓存里 ≥8 根的完整交易日（≤ not_after，倒序）。"""
    by_day: Dict[str, set] = {}
    for row in _min30_rows(code):
        d = str(row.get("date"))[:10]
        if d and d <= not_after:
            by_day.setdefault(d, set()).add(str(row.get("second")))
    return sorted((d for d, secs in by_day.items() if len(secs) >= 8), reverse=True)


def _judge_1430(code: str, day: str) -> Dict[str, Any]:
    """14:30 判定（结果缓存；只跑 vendored 判据，不写记录）。

    口径跟随 ``chan.confirm_mode``（热读）：``any_bar`` 时 entry_ok 是
    10:00…14:30 的聚合结论，``first_hit_bar`` 为首个成立根；``last_bar``
    只认 14:30 那根。演练页与实盘必须同一口径。
    """
    from .chan_engine_runner import confirm_mode_cfg
    mode = confirm_mode_cfg()
    key = (day, code, mode)
    if key in _JUDGE_CACHE:
        return dict(_JUDGE_CACHE[key])
    try:
        from .chan_engine_runner import run_intraday
        res = run_intraday(codes=[code], include_forming=False,
                           as_of=day, bar="14:30", expected_bar="14:30",
                           confirm_mode=mode)
        row = (res.get("rows") or [{}])[0]
    except Exception as exc:  # noqa: BLE001
        logger.warning("演练 14:30 判定失败(%s %s)：%s", day, code, exc)
        row = {"code": code, "status": "error", "error": str(exc), "entry_ok": False}
    row = dict(row)
    row["confirm_mode"] = mode
    # 本次真正产生确认的那一根：any_bar 取首个成立根，last_bar 固定 14:30
    if mode == "any_bar" and row.get("entry_ok"):
        row["confirm_bar"] = row.get("first_hit_bar") or "14:30"
    else:
        row["confirm_bar"] = "14:30" if row.get("entry_ok") else None
    _JUDGE_CACHE[key] = dict(row)
    return row


def _pick_hit_day(code: str, preferred: str, max_days: int = 12) -> Tuple[str, bool, str]:
    """从 preferred 往前找最近一个 14:30 真实命中的完整交易日。

    只用于「命中示例」；找不到就退回最近完整交易日并明确标注未命中。
    """
    days = _complete_days(code, preferred)
    if not days:
        return preferred, False, "30 分钟缓存没有完整交易日，无法演示 8 根判定"
    for day in days[:max_days]:
        if _judge_1430(code, day).get("entry_ok"):
            note = ""
            if day != preferred:
                note = (f"{preferred} 的 30 分钟数据未收线/无命中，改用最近一个真实命中日 "
                        f"{day}（同一判据、同一份缓存）")
            return day, True, note
    return days[0], False, "最近 12 个完整交易日均未出现 14:30 命中，按未命中演示"


def _sequence(code: str, day: str) -> List[Dict[str, Any]]:
    key = (day, code)
    if key in _SEQ_CACHE:
        return list(_SEQ_CACHE[key].get("rows") or [])
    try:
        seq = review._bar_sequence(day, [code])  # noqa: SLF001
        rows = seq.get(code) or []
        error = ""
    except Exception as exc:  # noqa: BLE001
        rows, error = [], f"逐根判定失败：{exc}"
    _SEQ_CACHE[key] = {"rows": rows, "error": error}
    return list(rows)


def _judgment_example(code: str, day: str, *, pick_hit: bool,
                      preferred: str) -> Dict[str, Any]:
    names = _names()
    actual_day = day
    hit_found = False
    note = ""
    if pick_hit:
        actual_day, hit_found, note = _pick_hit_day(code, preferred)
    bars = _bars_of_day(code, actual_day)
    seq = _sequence(code, actual_day)
    by_bar = {_bar_label(r.get("second")): r for r in bars}
    records: Dict[str, Dict[str, Any]] = {}
    for bar in review.BAR_CLOSES:
        rec = judge_archive.load_boundary(actual_day, bar).get(code)
        if rec:
            records[bar] = rec
    for item in seq:
        row = by_bar.get(str(item.get("bar"))) or {}
        item.update({
            "open": row.get("open"),
            "high": row.get("high"),
            "low": row.get("low"),
            "close": row.get("close"),
            "volume": row.get("volume"),
            "pct_change": row.get("pct_change"),
        })
        rec = records.get(str(item.get("bar"))) or {}
        item["detail"] = rec.get("detail")
        item["saved_at"] = rec.get("saved_at")
        meta = BAR_META.get(str(item.get("bar"))) or {}
        item["label"] = meta.get("label") or item.get("bar")
        item["why"] = meta.get("why") or ""
    hit_bar = next((x for x in seq if x.get("entry_ok") and x.get("tradable")), None)
    bar_1430 = next((x for x in seq if x.get("bar") == "14:30"), None)
    # 交易决策只认 14:30 这一根（last_bar）；any_bar 口径下 10:00…14:30 任一根
    # 成立即算数，首个成立根取自判定记录。演练与实盘必须同一口径。
    judged = _judge_1430(code, actual_day)
    confirm_mode = str(judged.get("confirm_mode") or "last_bar")
    if confirm_mode in ("any_bar", "state_bar", "alive_bar"):
        # 非 last_bar 口径：entry_ok 已由 run_intraday 按该档判据算出（任一根 /
        # 14:30 状态 / 盘中+尾盘），演练必须照用，不能再回落到 bar_1430 的
        # 「当根上穿」单根判据——那会让 state_bar / alive_bar 在演练页显示成
        # last_bar 的结论（2026-12-16）。
        hit = bool(judged.get("entry_ok"))
        first_signal_bar = judged.get("first_hit_bar") or ("14:30" if hit else None)
    else:
        # last_bar：只认 14:30 这根的当根上穿 + 底分型（既有语义逐字不变）
        hit = bool(bar_1430 and bar_1430.get("entry_ok") and bar_1430.get("tradable"))
        # 首个逐根成立根照实展示（用于解释「为何 14:30 没再确认」）
        first_signal_bar = (hit_bar or {}).get("bar")
    from .chan_confirm_mode import LABELS as _CM_LABELS
    available = bool(bars) and bool(seq)
    return {
        "available": available,
        "day": actual_day,
        "preferred_day": preferred,
        "fallback": actual_day != preferred,
        "fallback_note": note,
        "code": code,
        "name": names.get(code),
        "hit": hit,
        "hit_found": hit_found,
        "confirm_mode": confirm_mode,
        "confirm_mode_label": _CM_LABELS.get(confirm_mode, _CM_LABELS["last_bar"]),
        "confirm_bar": (judged.get("first_hit_bar") or ("14:30" if hit else None)
                        if confirm_mode == "any_bar" else
                        ("14:30" if hit else None)),
        "first_signal_bar": first_signal_bar,
        "bar_1430": bar_1430,
        "bars": seq,
        "bar_count": len(bars),
        "source": "30 分钟缓存 + vendored min30_entry_check（记录优先，缺失重算）",
        "error": "" if available else "该日没有 8 根 30 分钟数据，无法演示逐根判定",
    }


def _atr14(rows: List[Dict[str, Any]]) -> float:
    """与 vendored ``buy_points._atr14`` 同一算法：最近 14 根 TR 的均值。"""
    if len(rows) < 15:
        return 0.0
    trs: List[float] = []
    for i in range(1, len(rows)):
        try:
            h = float(rows[i].get("high") or 0)
            l = float(rows[i].get("low") or 0)
            pc = float(rows[i - 1].get("close") or 0)
        except (TypeError, ValueError):
            continue
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    if len(trs) < 14:
        return 0.0
    return sum(trs[-14:]) / 14.0


def _sizing(code: str, day: str, total_asset: float) -> Dict[str, Any]:
    """按 vendored v1.2 纪律算单仓仓位 / 股数 / 止损（纯只读）。"""
    key = (code, day, round(float(total_asset), 2))
    if key in _SIZING_CACHE:
        return dict(_SIZING_CACHE[key])
    bars = _bars_of_day(code, day)
    daily = _daily_rows(code, day)
    atr = _atr14(daily)
    bar_1430 = next((r for r in bars if _bar_label(r.get("second")) == "14:30"), None)
    out: Dict[str, Any] = {
        "available": False, "code": code, "day": day,
        "total_asset": float(total_asset), "atr": atr,
        "entry_price": None, "struct_stop": None, "computed": None,
        "error": "", "formula": "",
    }
    if not bar_1430:
        out["error"] = "该日 14:30 收线根缺失，无法计算入场价"
        _SIZING_CACHE[key] = dict(out)
        return out
    if atr <= 0:
        out["error"] = "日线不足 15 根，ATR14 无法计算"
        _SIZING_CACHE[key] = dict(out)
        return out
    try:
        entry = float(bar_1430.get("close") or 0)
    except (TypeError, ValueError):
        entry = 0.0
    if entry <= 0:
        out["error"] = "14:30 收线价无效"
        _SIZING_CACHE[key] = dict(out)
        return out
    # 近端结构位：最近 10 根 30 分钟（含 14:30）的最低点。真实盘由 vendored
    # 买点结构给出；演练用同一份行情取一个可复核的真实低点，前端明确标注。
    window = bars[-10:]
    struct_stop = min(float(r.get("low") or entry) for r in window)
    payload = {
        "trade_date": day,
        "code": code,
        "entry_price": entry,
        "stop_price": struct_stop,
        "atr": atr,
        "account": {"total_asset": float(total_asset), "available_cash": 0.0},
        "signal_type": "OPEN",
        "now_iso": f"{day}T14:35:00",
        "trades": [],          # 不读历史成交，纯内存回放
        "monthly_dd": 0,
        "yearly_dd": 0,
    }
    try:
        from . import chan_discipline_service as discipline
        gate = discipline.evaluate(None, payload)
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"纪律计算失败：{exc}"
        _SIZING_CACHE[key] = dict(out)
        return out
    computed = gate.get("computed") or {}
    out.update({
        "available": bool(gate.get("ok") and computed.get("quantity")),
        "entry_price": entry,
        "struct_stop": struct_stop,
        "atr": atr,
        "computed": computed,
        "violations": gate.get("violations") or [],
        "error": "" if gate.get("ok") else (gate.get("error") or "纪律闸未通过"),
        "formula": ("单票仓位 = 按 ATR 分档的比例（①5% / ②4% / ③2% / ④0）；"
                    "股数 = floor(仓位比例 × 总资产 ÷ 入场价 ÷ 100) × 100；"
                    "止损 = clamp(近端结构位, 1.5×ATR14, 档位上限)"),
        "struct_stop_source": "最近 10 根 30 分钟最低点（演练口径；实盘由 vendored 买点结构给出）",
    })
    _SIZING_CACHE[key] = dict(out)
    return out


def _round_tick(price: float, tick: float) -> float:
    try:
        dec = Decimal(str(price))
        step = Decimal(str(tick))
        n = (dec / step).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        return float((n * step).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP))
    except Exception:  # noqa: BLE001
        return round(float(price), 3)


def _pricing(code: str, day: str, name: Optional[str], quantity: Optional[int],
             total_asset: float) -> Dict[str, Any]:
    """14:30 收线根 +1 tick，并给出涨跌停与价格笼子的夹取结果。"""
    out: Dict[str, Any] = {
        "available": False, "code": code, "day": day, "bar": "14:30",
        "basis_price": None, "tick": None, "raw_price": None,
        "limit": None, "cage": None, "clamps": [], "final_price": None,
        "amount": None, "position_pct": None, "error": "",
        "note": ("历史回放没有盘口：价格笼子基准用 14:30 收线价代入演示；"
                 "实盘用对手一档（买→卖一）或最新价，并受当日涨跌停夹取。"),
    }
    bars = _bars_of_day(code, day)
    bar_1430 = next((r for r in bars if _bar_label(r.get("second")) == "14:30"), None)
    if not bar_1430:
        out["error"] = "该日 14:30 收线根缺失，无法给委托价"
        return out
    try:
        basis = float(bar_1430.get("close") or 0)
    except (TypeError, ValueError):
        basis = 0.0
    if basis <= 0:
        out["error"] = "14:30 收线价无效"
        return out
    try:
        from .chan_fill_price import config as fill_config, tick_of
        tick = tick_of(code)
        cfg = fill_config()
    except Exception:  # noqa: BLE001
        tick, cfg = 0.01, {"tick_offset": 1, "limit_safety_ticks": 1}
    raw = _round_tick(basis + tick * int(cfg.get("tick_offset") or 1), tick)
    price = raw
    clamps: List[Dict[str, Any]] = []

    # 涨跌停夹取（前一交易日收盘 × 板块幅度）
    limit = None
    try:
        from . import chan_data_service as data
        limit = data._limit_prices(norm_code(code), day, name)  # noqa: SLF001
    except Exception as exc:  # noqa: BLE001
        out["limit_error"] = f"涨跌停取数失败：{exc}"
    if limit:
        margin = tick * float(cfg.get("limit_safety_ticks") or 1)
        up = float(limit.get("up") or 0)
        if up > 0:
            clamped = _round_tick(min(price, up - margin), tick)
            if clamped != price:
                clamps.append({"kind": "limit", "from": price, "to": clamped,
                               "limit_up": up, "limit_down": limit.get("down")})
                price = clamped

    # 价格笼子：比例来自 config.tq_trade.price_cage_ratios，基准为 14:30 收线价
    cage = None
    try:
        from core.config import load_config
        from core.engine.price_limit import board_for
        raw_cfg = load_config() or {}
        ratios = ((raw_cfg.get("tq_trade") or {}).get("price_cage_ratios") or {})
        board = board_for(norm_code(code))
        ratio = ratios.get(board)
        if ratio is not None:
            cage = {"supported": True, "base": basis, "base_source": "bar_1430_close_drill",
                    "base_kind": "bar_1430_close", "ratio": float(ratio), "board": board,
                    "upper": _round_tick(basis * (1 + float(ratio)), tick)}
            clamped = _round_tick(min(price, cage["upper"]), tick)
            if clamped != price:
                clamps.append({"kind": "cage", "from": price, "to": clamped,
                               "base": basis, "ratio": float(ratio), "bound": cage["upper"]})
                price = clamped
        else:
            cage = {"supported": False, "board": board, "ratio": None,
                    "reason": f"board={board} 未配置价格笼子幅度"}
    except Exception as exc:  # noqa: BLE001
        cage = {"supported": False, "reason": f"价格笼子计算失败：{exc}"}

    amount = round(price * quantity, 2) if quantity else None
    out.update({
        "available": True, "basis_price": basis, "tick": tick,
        "raw_price": raw, "limit": limit, "cage": cage, "clamps": clamps,
        "final_price": price, "amount": amount,
        "position_pct": (amount / total_asset) if (amount and total_asset) else None,
        "basis_source": "bar_1430_close",
    })
    return out


def _pool_exclusions(day: str, artifact: Dict[str, Any]) -> Dict[str, Any]:
    """同日全市场快照只读复算流动性/风险剔除明细（不重跑取数、不写文件）。"""
    if day in _POOL_DETAIL_CACHE:
        return dict(_POOL_DETAIL_CACHE[day])
    gate_failed = list(artifact.get("gate_failed") or [])
    failures = list(artifact.get("failures") or [])
    counts = {
        "gate_failed": len(gate_failed),
        "liquidity_dropped": None,
        "risk_dropped": None,
        "no_snapshot": None,
    }
    base = {
        "detail_available": False,
        "counts": counts,
        "liquidity": [],
        "risk": [],
        "gate": gate_failed,
        "failures": failures,
        "note": "",
        "thresholds": {},
    }
    meta = {}
    try:
        meta = caliber._screener_meta()  # noqa: SLF001
    except Exception:  # noqa: BLE001
        meta = {}
    saved = str(meta.get("saved_at") or "")[:10]
    query = str(meta.get("query") or "")
    if saved != day or day not in query:
        base["note"] = (
            f"当日全市场快照已被覆盖或不属于 {day}（快照日期 {saved or '未知'}），"
            "无法逐票复算流动性/风险剔除原因；只展示链路计数与三步法剔除票。")
        _POOL_DETAIL_CACHE[day] = dict(base)
        return base
    rows = caliber.screener_rows()
    names = _names()
    codes = [c for c in (norm_code(r.get("sec_code")) for r in rows) if c]
    if not codes:
        base["note"] = "全市场快照为空，无法复算剔除明细。"
        _POOL_DETAIL_CACHE[day] = dict(base)
        return base
    try:
        from .chan_engine_runner import run_caliber_screen
        detail = run_caliber_screen(codes, rows, day, names)
    except Exception as exc:  # noqa: BLE001
        base["note"] = f"剔除明细复算失败：{exc}（只展示链路计数，不推断逐票原因）"
        _POOL_DETAIL_CACHE[day] = dict(base)
        return base
    liquidity_failed = detail.get("liquidity_failed") or {}
    risk_detail = detail.get("risk_detail") or {}
    risk_items = []
    for code, rec in risk_detail.items():
        verdict = str((rec or {}).get("判定") or "")
        if not verdict.startswith("排除"):
            continue
        risk_items.append({
            "code": norm_code(code),
            "name": (rec or {}).get("name") or names.get(norm_code(code)),
            "stage": "risk",
            "reason": verdict.replace("排除:", "", 1),
        })
    liq_items = [{
        "code": norm_code(code),
        "name": names.get(norm_code(code)),
        "stage": "liquidity",
        "reason": (rec or {}).get("reason"),
        "amount_source": (rec or {}).get("amount_source"),
    } for code, rec in liquidity_failed.items()]
    liq_items.sort(key=lambda x: x["code"])
    risk_items.sort(key=lambda x: x["code"])
    counts.update({
        "liquidity_dropped": len(liq_items),
        "risk_dropped": len(risk_items),
        "no_snapshot": len(detail.get("no_snapshot") or []),
    })
    base.update({
        "detail_available": True,
        "counts": counts,
        "liquidity": liq_items[:SAMPLE_LIMIT],
        "risk": risk_items[:SAMPLE_LIMIT],
        "note": (f"剔除明细由 {day} 的全市场快照按 vendored 流动性/风险规则只读复算；"
                 f"列表每类最多展示 {SAMPLE_LIMIT} 条，计数为全量。"),
        "thresholds": detail.get("thresholds") or {},
        "market_liquidity": detail.get("market_liquidity") or {},
    })
    _POOL_DETAIL_CACHE[day] = dict(base)
    return base


def _pool_step(day: str) -> Dict[str, Any]:
    artifact = caliber.last_run(day)
    if not artifact:
        return {
            "available": False, "day": day, "source": "",
            "stages": [], "counts": {}, "candidates": [], "excluded": {},
            "error": f"{day} 没有全市场链路留档（data/chan/market_first_{day}.json），该步无数据",
        }
    stages = []
    for st in artifact.get("stages") or []:
        key = str(st.get("stage") or "")
        meta = STAGE_META.get(key) or {}
        stages.append({
            "key": key,
            "label": meta.get("label") or key,
            "why": meta.get("why") or "",
            "in": st.get("in"),
            "out": st.get("out"),
            "dropped": st.get("dropped"),
            "failed": st.get("failed"),
            "missing": st.get("missing"),
            "elapsed_s": st.get("elapsed_s"),
            "error": st.get("error"),
        })
    counts = {
        "market": artifact.get("pool_size"),
        "after_liquidity": artifact.get("after_liquidity"),
        "after_risk": artifact.get("after_risk"),
        "available": artifact.get("available_codes"),
        "buy": artifact.get("buy_count"),
        "candidates": len(artifact.get("candidates") or []),
    }
    excluded = _pool_exclusions(day, artifact)
    note = ""
    if not (artifact.get("candidates") or []):
        note = ("当日没有票同时通过「威科夫≥2、均线≥5 + 六道入场闸」的三步法闸："
                "按纪律不出池、不建单，这是常态，不是故障。")
    return {
        "available": True,
        "day": day,
        "built_at": artifact.get("built_at"),
        "source": f"data/chan/market_first_{day}.json",
        "pool_source": artifact.get("pool_source"),
        "stages": stages,
        "counts": counts,
        "candidates": artifact.get("candidates") or [],
        "excluded": excluded,
        "notes": artifact.get("notes") or [],
        "note": note,
    }


def _sheet_reference(db) -> Optional[Dict[str, Any]]:
    """真实命令单留档（用于对照同一套纪律算出的仓位；只 SELECT）。"""
    if db is None:
        return None
    try:
        from core.models import ChanOrderSheet
        rows = (db.query(ChanOrderSheet)
                .filter(ChanOrderSheet.snapshot.isnot(None))
                .order_by(ChanOrderSheet.trade_date.desc(), ChanOrderSheet.id.desc())
                .limit(50).all())
    except Exception:  # noqa: BLE001
        return None
    for row in rows:
        try:
            snap = json.loads(row.snapshot or "{}")
        except (TypeError, ValueError):
            continue
        computed = snap.get("discipline_computed") or {}
        if computed.get("quantity"):
            return {
                "sheet_id": row.id, "trade_date": str(row.trade_date),
                "code": norm_code(row.code), "name": row.name,
                "status": row.status, "quantity": computed.get("quantity"),
                "position_ratio": computed.get("position_ratio"),
                "tier": computed.get("tier"),
                "clipped_stop": computed.get("clipped_stop"),
                "total_asset": computed.get("total_asset"),
            }
    return None


def _profile_block(db) -> Dict[str, Any]:
    """演练页第一块：当前口径档位 + 生效闸 + 在途单口径（全部只读）。"""
    try:
        from . import chan_entry_profile as entry_profile
        info = entry_profile.describe()
        info["in_flight"] = entry_profile.in_flight(db) if db is not None else {
            "known": False, "count": 0, "items": [], "current": entry_profile.profile(),
            "reason": "无数据库会话（演练页只读）"}
        return info
    except Exception as exc:  # noqa: BLE001 档位信息取不到不影响演练其余步骤
        return {"entry_profile": "strict", "entry_profile_label": "严格口径",
                "gates": [], "hold": [], "switches": {},
                "in_flight": {"known": False, "count": 0, "items": [],
                              "reason": f"档位信息读取失败：{exc}"}}


def build_drill(db=None, date: Optional[str] = None,
                total_asset: Optional[float] = None,
                hit_code: str = "000596",
                miss_code: str = "000333") -> Dict[str, Any]:
    """组装演练页数据：选票 → 逐根判定 → 仓位/价格 → 两种下单路径。"""
    selection_day = _norm_day(date) if date else (_latest_artifact_day()
                                                   or datetime.now().strftime("%Y-%m-%d"))
    try:
        preferred_trade_day = review._next_trading_day(selection_day)  # noqa: SLF001
    except Exception:  # noqa: BLE001
        preferred_trade_day = None
    # 交易日历只覆盖到缓存末日时，_next_trading_day 会返回当日/空；用下一个工作日
    # 作为「次日」占位，只为找最近一份完整 8 根样本，不参与任何交易判定。
    if not preferred_trade_day or preferred_trade_day <= selection_day:
        preferred_trade_day = _next_weekday(selection_day)
    preferred = preferred_trade_day
    asset = float(total_asset or 1_000_000.0)
    if asset <= 0:
        asset = 1_000_000.0

    pool = _pool_step(selection_day)
    names = _names()
    hit_code = norm_code(hit_code)
    miss_code = norm_code(miss_code)
    hit_example = _judgment_example(hit_code, preferred, pick_hit=True,
                                    preferred=preferred)
    # 未命中示例不扫描历史，直接用最近完整交易日，节省时间
    miss_day = (_complete_days(miss_code, preferred) or [preferred])[0]
    miss_example = _judgment_example(miss_code, miss_day, pick_hit=False,
                                     preferred=preferred)
    hit_day = hit_example.get("day") or preferred
    sizing = _sizing(hit_code, hit_day, asset)
    pricing = _pricing(hit_code, hit_day, names.get(hit_code),
                       (sizing.get("computed") or {}).get("quantity"), asset)
    reference = _sheet_reference(db)

    mock_qty = (sizing.get("computed") or {}).get("quantity")
    mock_price = pricing.get("final_price")
    mock_ref = f"WT-DRILL-{hit_day.replace('-', '')}-{hit_code}"
    return {
        "mode": "drill",
        "disclaimer": DISCLAIMER,
        "isolation": {
            "writes": [],
            "live_calls": [],
            "note": ("本接口只读链路留档 / 30 分钟缓存 / 判定记录 / 命令单快照；"
                     "不写 live_orders、live_trades、chan_order_sheet，"
                     "不创建 dispatcher、不调用 place_order，不驱动真实客户端。"),
        },
        "selection_day": selection_day,
        "preferred_trade_day": preferred,
        "samples_note": (
            "为避免编造：选票链路取最近一份真实全市场留档；逐根判定与仓位取真实 30 分钟"
            "行情与 vendored 纪律计算。命中示例票可能并未通过当日三步法（真实系统不会"
            "为它建单），页面逐步标注来源，仅用于讲清「如果命中会发生什么」。"),
        "pool": pool,
        # 口径档位（2026-12-02）：放在最前面——理解其余步骤的前提。
        "entry_profile": _profile_block(db),
        "judgment": {
            "hit": hit_example,
            "miss": miss_example,
            "bar_closes": list(review.BAR_CLOSES),
            "tradable_bars": sorted(review.TRADABLE_BARS),
        },
        "sizing": sizing,
        "pricing": pricing,
        "reference_sheet": reference,
        "routing": {
            "window": ("14:30–14:50（14:31–14:50 成交；14:50 起草稿/已批准作废、"
                       "待发送残留行撤掉、在途停止追价，15:00 后冻结为窗口外待次日处理）"),
            "manual_steps": [
                "14:30 收线根判定成立",
                "生成命令单草稿（纪律闸已通过）",
                "人工确认 → approved",
                "执行 → 通达信「交易信号」窗口填单，状态 pending_send",
                "人工点『发送』→ submitted（提交柜台）",
                "认领委托号 → order_ref",
                "成交回填 → filled",
            ],
            "auto_steps": [
                "14:30 收线根判定成立",
                "调度器生成命令单",
                "自动批准 → approved",
                "自动执行 → 弹窗填单",
                "按配置自动点『发送』→ submitted",
                "认领委托号 → order_ref",
                "成交回填 → filled",
            ],
            "difference": ("两条路走同一套纪律闸、同一 14:30–14:50 窗口；"
                           "唯一区别是『谁点发送』：人工路等人确认，自动路由调度器代点。"),
            "mock": {
                "code": hit_code,
                "name": names.get(hit_code),
                "direction": "买入",
                "price": mock_price,
                "quantity": mock_qty,
                "order_ref": mock_ref,
                "note": "模拟界面，不驱动真实客户端；发送按钮只推进前端状态机。",
            },
        },
    }
