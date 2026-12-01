"""缠论投研只读服务：复盘归档 / 信号明细 / 纪律参数。

所有数值来自 vendored 单一事实源；历史查询必须 PIT 截断（set_asof_date），
禁止用后续数据倒推。数据缺失时明确返回不可得，不插值。
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .adapter import chan_module, vendor_path, D
from .chan_engine_runner import run_intraday, run_signals
from .chan_judge_archive import load_boundary as load_judge_boundary
from .chan_judge_archive import load_day as load_judge_day

# 三步法闸判定缓存（命令单层，(code, trade_date) → 结论；进程内复用防重复子进程）
_GATE_CACHE: Dict[tuple, Dict[str, Any]] = {}

# 信号明细缓存（2026-11-30）：全市场 219 只子进程约 29.5s，按 (asof, codes, 数据指纹)
# 做内存 + 磁盘双层缓存；15:30 盘后复盘也会预计算同一 key，页面再次打开秒开。
_SIGNALS_CACHE_TTL = 1800  # 秒；数据指纹变化会立即失效，TTL 只兜住同批数据
_SIGNALS_MEM: Dict[str, Dict[str, Any]] = {}
_SIGNALS_KEY_LOCKS: Dict[str, threading.Lock] = {}
_SIGNALS_MEM_LOCK = threading.Lock()


def _signals_cache_dir() -> Path:
    try:
        from core.config import app_root
        return Path(app_root()) / "data" / "chan" / "signals_cache"
    except Exception:  # noqa: BLE001
        return Path("data") / "chan" / "signals_cache"


def _cache_data_signature() -> str:
    """vendored 数据缓存指纹：文件数 + 最新 mtime + mtime 求和；刷新后自动失效。"""
    base = Path(vendor_path()) / "state" / "data_cache"
    try:
        values = []
        with os.scandir(base) as it:
            for entry in it:
                if entry.is_file():
                    values.append(entry.stat().st_mtime_ns)
    except OSError:
        return "0:0:0"
    if not values:
        return "0:0:0"
    return f"{len(values)}:{max(values)}:{sum(values)}"


def _signals_cache_key(asof: str, codes: List[str]) -> str:
    """信号缓存键。``v2`` 版本前缀（2026-12-01）：行内新增妖股判据展示字段，
    旧缓存 payload 没有这些键，换前缀让磁盘缓存自然失效，避免页面长期显示「—」。"""
    digest = hashlib.sha1(",".join(sorted(codes)).encode("utf-8")).hexdigest()[:16]
    return f"v2_{asof}_{digest}"


def _read_signals_cache(key: str, signature: str) -> Optional[Dict[str, Any]]:
    now = time.time()
    hit = _SIGNALS_MEM.get(key)
    if (hit and hit.get("signature") == signature
            and now - float(hit.get("built_at") or 0) < _SIGNALS_CACHE_TTL):
        return dict(hit.get("payload") or {})
    path = _signals_cache_dir() / f"{key}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    built_at = float(data.get("built_at") or 0)
    if data.get("signature") != signature or now - built_at >= _SIGNALS_CACHE_TTL:
        return None
    payload = data.get("payload") or {}
    _SIGNALS_MEM[key] = {"built_at": built_at, "signature": signature, "payload": payload}
    return dict(payload)


def _write_signals_cache(key: str, signature: str, payload: Dict[str, Any]) -> None:
    built_at = time.time()
    _SIGNALS_MEM[key] = {"built_at": built_at, "signature": signature, "payload": payload}
    try:
        directory = _signals_cache_dir()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{key}.json"
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps({"signature": signature, "built_at": built_at,
                                   "payload": payload}, ensure_ascii=False),
                       encoding="utf-8")
        os.replace(tmp, path)
        cutoff = built_at - 2 * 86400
        for entry in directory.iterdir():
            try:
                if entry.is_file() and entry.stat().st_mtime < cutoff:
                    entry.unlink()
            except OSError:
                continue
    except OSError:
        pass  # 缓存落盘失败不影响本次结果


def clear_signals_cache() -> None:
    """测试/数据重算用：清空进程内缓存（磁盘文件按数据指纹/TTL 自然失效）。"""
    _SIGNALS_MEM.clear()



_WY_WINDOW_CACHE: Dict[tuple, tuple] = {}
_DATES_CACHE: Dict[tuple, List[str]] = {}
_WY_WINDOW_TTL = 1800


def wyckoff_window() -> int:
    """威科夫背景验证窗口（交易日数）：config chan.wyckoff_window，默认 5。

    与回测 backtest_engine.wyckoff_window 同口径：窗口内任一交易日出现过该信号即计 1 分；
    传 1 回到严格同 bar 口径。
    """
    try:
        from core.config import load_config
        raw = ((load_config() or {}).get("chan") or {}).get("wyckoff_window", 5)
        return max(1, int(raw or 5))
    except Exception:  # noqa: BLE001
        return 5


def _trading_dates_ending(trade_date: str, n: int) -> List[str]:
    """取截至 trade_date（含）的最近 n 个交易日；来源为日线缓存，历史不足时如实返回。"""
    key = (str(trade_date)[:10], int(n))
    hit = _DATES_CACHE.get(key)
    if hit is not None:
        return list(hit)
    dates = set()
    try:
        files = list(_cache_dir().glob("A_*_day.json"))[:10]
    except OSError:
        files = []
    for p in files:
        try:
            rows = json.loads(p.read_text(encoding="utf-8")).get("rows") or []
        except (OSError, ValueError, KeyError, TypeError):
            continue
        for r in rows:
            d = str(r.get("date") or "")[:10]
            if d and d <= key[0]:
                dates.add(d)
    out = sorted(dates)[-int(n):]
    _DATES_CACHE[key] = out
    return list(out)


def wyckoff_window_scores(codes: List[str], trade_date: str,
                          window: Optional[int] = None) -> Dict[str, Dict[str, Any]]:
    """批量计算窗口内威科夫四项的「并集计分」（与回测 _wyckoff_score_at 同口径）。

    返回 {code: {score, detail, window, window_actual, dates, latest}}；
    latest 为窗口末个交易日的原始行（供均线/买点判据复用，避免重复子进程）。
    """
    w = max(1, int(window or wyckoff_window()))
    norm = [str(c).zfill(6) for c in codes]
    key = (str(trade_date)[:10], w, hash(tuple(sorted(norm))))
    hit = _WY_WINDOW_CACHE.get(key)
    if hit and time.time() - float(hit[0]) < _WY_WINDOW_TTL:
        return {k: dict(v) for k, v in (hit[1] or {}).items()}

    dates = _trading_dates_ending(trade_date, w)
    names = ("spring", "st", "effort", "sos")
    agg = {c: {k: False for k in names} for c in norm}
    latest: Dict[str, Dict[str, Any]] = {}
    for d in dates:
        result = run_signals(norm, d.replace("-", ""))
        for row in result.get("rows") or []:
            c = str(row.get("code") or "").zfill(6)
            if c not in agg:
                continue
            det = row.get("wyckoff_detail") or {}
            for k in names:
                agg[c][k] = agg[c][k] or bool(det.get(k))
            if d == dates[-1]:
                latest[c] = row
    payload: Dict[str, Dict[str, Any]] = {}
    for c, flags in agg.items():
        payload[c] = {
            "score": sum(1 for k in names if flags[k]),
            "detail": dict(flags),
            "window": w,
            "window_actual": len(dates),
            "dates": list(dates),
            "latest": latest.get(c) or {},
        }
    _WY_WINDOW_CACHE[key] = (time.time(), payload)
    # 逐票再落一份，three_step_gate 的单票查询可直接命中，避免重复子进程
    for c, v in payload.items():
        _WY_WINDOW_CACHE[(str(trade_date)[:10], w, hash((c,)))] = (time.time(), {c: dict(v)})
    return {k: dict(v) for k, v in payload.items()}


def three_step_thresholds() -> Dict[str, int]:
    """三步法闸阈值：config chan.three_step（默认 威科夫≥2 / 均线≥5）。

    默认值即 vendored 手册定义（``strategy/three_step.py``「四项 ≥2 通过」、
    ``core/indicators.py::calc_ma_score``「≥5 可操作」），配置只是把这两个
    口径从代码里搬出来，默认行为逐字不变。调高＝更严，调低＝放水。
    """
    try:
        from core.config import load_config
        raw = ((load_config() or {}).get("chan") or {}).get("three_step") or {}
        wy = int(raw.get("wyckoff_min_score", 2))
        ma = int(raw.get("ma_min_score", 5))
        return {"wyckoff_min_score": max(0, wy), "ma_min_score": max(0, ma)}
    except Exception:  # noqa: BLE001
        return {"wyckoff_min_score": 2, "ma_min_score": 5}


def three_step_gate(code: str, trade_date: str) -> Dict[str, Any]:
    """命令单层三步法闸（OPEN/ADD 强制）：威科夫评分 ≥2 且均线评分可操作（≥5）。

    研判阈值取自 ``chan.three_step``（默认 2 / 5，见 :func:`three_step_thresholds`），
    服务端按当日缓存复算（PIT 截断到 trade_date），**不采信调用方传值**——
    让「威科夫定真假」从建议变成闸。阈值语义出处（非平台自创数字）：
      - 威科夫 ≥2：vendored ``strategy/three_step.py`` 评分卡「四项 ≥2 通过」
      - 均线 ≥5：vendored ``core/indicators.py`` calc_ma_score「≥5 可操作」
    威科夫口径与回测 ``wyckoff_window`` 对齐：窗口内出现过即计分（默认 5 个交易日，
    传 1 回严格同 bar）；窗口随结论一并返回，避免与回测再次对不上。
    """
    w = wyckoff_window()
    th = three_step_thresholds()
    wy_min, ma_min = th["wyckoff_min_score"], th["ma_min_score"]
    key = (str(code).zfill(6), str(trade_date)[:10], w, wy_min, ma_min)
    hit = _GATE_CACHE.get(key)
    if hit is not None:
        return dict(hit)
    try:
        info = wyckoff_window_scores([key[0]], key[1], w).get(key[0]) or {}
    except Exception as exc:  # noqa: BLE001
        out = {"ok": False, "error": f"三步法闸判据计算失败：{exc}",
               "code": key[0], "trade_date": key[1], "wyckoff_window": w,
               "thresholds": th}
        _GATE_CACHE[key] = out
        return dict(out)
    row = info.get("latest") or {}
    if not row:
        out = {"ok": False, "code": key[0], "trade_date": key[1],
               "wyckoff_window": w, "thresholds": th,
               "error": f"{key[0]} 在 {key[1]} 无缓存判据（请先同步最新K线）"}
        _GATE_CACHE[key] = out
        return dict(out)
    wy = int(info.get("score") or 0)
    ma = int(row.get("ma_score") or 0)
    dates = info.get("dates") or []
    span = f"{dates[0]}~{dates[-1]}" if dates else "无"
    ok = wy >= wy_min and ma >= ma_min
    out = {
        "ok": ok, "code": key[0], "trade_date": key[1],
        "wyckoff_score": wy, "ma_score": ma,
        "wyckoff_window": w, "wyckoff_window_actual": int(info.get("window_actual") or 0),
        "wyckoff_window_dates": dates, "wyckoff_detail": info.get("detail") or {},
        "thresholds": th,
        "buy_action": row.get("buy_action"), "buy_signal": row.get("buy_signal"),
        "error": None if ok else (
            f"三步法闸未通过：威科夫 {wy}/4（窗口 {w} 个交易日 {span}，须≥{wy_min}）、"
            f"均线评分 {ma}（须≥{ma_min} 可操作）——"
            "缠论定位置，威科夫定真假；宁可空仓等待，不因备选降标准"),
    }
    _GATE_CACHE[key] = out
    return dict(out)


def _reports_dir() -> Path:
    return Path(vendor_path()) / "reports"


def _cache_dir() -> Path:
    return Path(vendor_path()) / "state" / "data_cache"


_CAL_CACHE: Dict[str, Any] = {"key": None, "dates": []}


def _report_dates() -> set:
    out = set()
    for p in _reports_dir().glob("report_*.md"):
        stem = p.stem.replace("report_", "")
        if len(stem) == 8 and stem.isdigit():
            out.add(f"{stem[:4]}-{stem[4:6]}-{stem[6:]}")
    return out


def _trading_calendar() -> List[str]:
    """交易日历：日线缓存里出现过的全部交易日（219 只取并集）。

    为什么不用单只票：停牌/次新会让单票日历缺日；为什么不用「首末日期」：
    那样区间中间的交易日全部丢失（旧实现正是如此，428 个交易日只给出 32 个）。
    解析成本按「文件 + mtime」做进程内缓存，缓存不变就不重复读盘。
    """
    files = sorted(_cache_dir().glob("A_*_day.json"))
    try:
        key = tuple((p.name, p.stat().st_mtime_ns) for p in files)
    except OSError:
        key = None
    if key is not None and _CAL_CACHE.get("key") == key:
        return list(_CAL_CACHE["dates"])
    dates = set()
    for p in files:
        try:
            rows = json.loads(p.read_text(encoding="utf-8")).get("rows") or []
        except (OSError, ValueError):
            continue
        for r in rows:
            d = r.get("date")
            if isinstance(d, str) and len(d) >= 10:
                dates.add(d[:10])
    out = sorted(dates)
    if key is not None:
        _CAL_CACHE["key"], _CAL_CACHE["dates"] = key, out
    return out


def list_dates() -> List[str]:
    """可查询日期＝交易日历 × 日线缓存覆盖区间（覆盖内每个交易日都给）。

    旧实现是「归档报告文件名 ∪ 每只票缓存的首/末两天」，导致 428 个交易日只列
    出 32 个（其余交易日即便有数据也选不到），且 23 个"边界日"选了必然无报告。
    现在按交易日历给全量；有没有报告由 :func:`date_items` 标状态，不在这里过滤。
    """
    return sorted(set(_trading_calendar()) | _report_dates())


def date_items() -> List[Dict[str, Any]]:
    """下拉逐日状态：``has_report`` / ``in_cache`` / ``rebuildable``。

    ``dates`` 保持纯字符串数组（前端既有逻辑不动），状态只做增补字段：
      - has_report ：该日有归档复盘（reports/report_YYYYMMDD.md）
      - in_cache   ：该日在日线缓存覆盖区间内（有数据、可判定）
      - rebuildable：可由缓存 PIT 重算（当前等价 in_cache）
    """
    cal = set(_trading_calendar())
    reports = _report_dates()
    return [{"date": d,
             "has_report": d in reports,
             "in_cache": d in cal,
             "rebuildable": d in cal} for d in sorted(cal | reports)]


_CAND_CACHE: Dict[str, Any] = {}
_SEQ_CACHE: Dict[str, Any] = {}

#: 30 分钟 bar 收盘序列（与调度器 ``BAR_CLOSES`` 同口径）。
#: 14:30 是**最后一个可用于交易的判定点**（14:30–14:50 成交窗口）；15:00 根只留档，
#: 不得作为交易依据，因此在复核里标 ``tradable=False``。
BAR_CLOSES: Tuple[str, ...] = ("10:00", "10:30", "11:00", "11:30",
                               "13:30", "14:00", "14:30", "15:00")
TRADABLE_BARS = {"10:00", "10:30", "11:00", "11:30", "13:30", "14:00", "14:30"}


def _next_trading_day(day: str) -> Optional[str]:
    """交易日历里 day 之后的下一个交易日（无则 None）。"""
    for d in _trading_calendar():
        if d > day:
            return d
    return None


def _norm_day(day: str) -> str:
    """``20261127`` / ``2026-11-27`` → ``2026-11-27``（无法识别时原样截 10 位）。"""
    text = str(day or "").replace("-", "")
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return str(day or "")[:10]


def candidates_of(day: str, signal_runner=None) -> Dict[str, Any]:
    """某日三步选股候选池（复盘与调度器共用同一函数，不各走一路）。

    链路（``chan.caliber_mode``）：
      - ``legacy``（默认）：缓存票池 → 买点 → 剔除利空 → 威科夫 ≥2 且均线 ≥5；
      - ``market_first``：当日全市场筛选（liquidity+risk）→ 补日K → 补30分钟K →
        买点 → 三步法闸（见 ``chan_caliber_service.market_first``）。

    ``market_first`` 只对**当日**生效：全市场快照只有当日口径，历史日期回放会引入
    未来函数 → 自动回落 legacy 并在 ``chain_note`` 里写明原因。
    """
    d = _norm_day(day)
    chain = "legacy"
    try:
        from .chan_caliber_service import mode as caliber_mode
        chain = caliber_mode()
    except Exception:  # noqa: BLE001 — 口径读不到按现状 legacy
        chain = "legacy"
    chain_note: Optional[str] = None
    if chain == "market_first" and d != datetime.now().strftime("%Y-%m-%d"):
        chain_note = (f"{d} 非当日：全市场快照只有当日口径，历史回放会引入未来函数，"
                      "本次改走 legacy（缓存票池）")
        chain = "legacy"
    key = f"{d}|{chain}"
    hit = _CAND_CACHE.get(key)
    if hit is not None:
        return dict(hit)
    if chain == "market_first":
        out = _candidates_market_first(d, chain_note)
    else:
        out = _candidates_legacy(d, chain_note, signal_runner)
    _CAND_CACHE[key] = out
    return dict(out)


def _candidates_legacy(day: str, chain_note: Optional[str] = None,
                       runner=None) -> Dict[str, Any]:
    """缓存票池链路（默认，逐字等于历史行为 + 链路披露字段）。"""
    timings: Dict[str, float] = {}
    out: Dict[str, Any] = {
        "date": day, "chain": "legacy", "pool_source": "cache_files",
        "pool_size": 0, "pool_stages": {}, "candidates": [], "buy_count": 0,
        "blocked": [], "blocked_buy": [], "gate_failed": [], "error": None,
        "chain_note": chain_note, "stages": [], "timings": timings, "failures": [],
    }
    codes = get_codes()
    out["pool_size"] = len(codes)
    out["pool_stages"] = {"cache_pool": len(codes)}
    run = runner or run_signals
    t0 = time.perf_counter()
    try:
        res = run(codes, day)
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"信号计算失败：{exc}"
        return out
    timings["signals"] = round(time.perf_counter() - t0, 3)
    rows = res.get("rows") or []
    out["buy_count"] = len(rows)
    out["stages"].append({"stage": "signals", "in": len(codes), "out": len(rows),
                          "elapsed_s": timings["signals"]})
    try:
        from core.chan.chan_blacklist_service import active_map
        blocked = active_map(day)
    except Exception:  # noqa: BLE001
        blocked = {}
    out["blocked"] = sorted(blocked)
    buy_all = [str(r.get("code") or "").zfill(6) for r in rows
               if str(r.get("buy_action") or "") == "买入"]
    out["blocked_buy"] = sorted(set(buy_all) & set(blocked))
    buy = [c for c in buy_all if c not in blocked]
    if buy:
        try:
            # 一次批量预热窗口分数（与调度器同做法），逐票闸直接命中缓存
            wyckoff_window_scores(buy, day)
        except Exception:  # noqa: BLE001
            pass
    t0 = time.perf_counter()
    for c in buy:
        g = three_step_gate(c, day)
        if not g.get("ok"):
            out["gate_failed"].append({"code": c,
                                       "wyckoff_score": g.get("wyckoff_score"),
                                       "ma_score": g.get("ma_score")})
            continue
        rec = next((r for r in rows if str(r.get("code") or "").zfill(6) == c), {})
        out["candidates"].append({
            "code": c, "name": rec.get("name"), "buy_signal": rec.get("buy_signal"),
            "entry_price": rec.get("entry_price"), "stop_loss": rec.get("stop_loss"),
            "close": rec.get("close"),
            "wyckoff_score": g.get("wyckoff_score"), "ma_score": g.get("ma_score"),
            "wyckoff_window": g.get("wyckoff_window"),
            "wyckoff_window_dates": g.get("wyckoff_window_dates"),
            "wyckoff_detail": g.get("wyckoff_detail"),
        })
    timings["three_step"] = round(time.perf_counter() - t0, 3)
    out["stages"].append({"stage": "three_step", "in": len(buy),
                          "out": len(out["candidates"]),
                          "dropped": max(0, len(buy) - len(out["candidates"])),
                          "elapsed_s": timings["three_step"]})
    return out


def _candidates_market_first(day: str,
                             chain_note: Optional[str] = None) -> Dict[str, Any]:
    """全市场链路：直接用 ``chan_caliber_service.market_first`` 的出池结果。"""
    out: Dict[str, Any] = {
        "date": day, "chain": "market_first", "pool_source": "tq_full_market",
        "pool_size": 0, "pool_stages": {}, "candidates": [], "buy_count": 0,
        "blocked": [], "blocked_buy": [], "gate_failed": [], "error": None,
        "chain_note": chain_note, "stages": [], "timings": {}, "failures": [],
        "minute30": {},
    }
    try:
        from . import chan_caliber_service as caliber
        cached = caliber.last_run(day) or {}
        # 当日已跑完的链路结果直接复用（盘后跑一次，页面/报告/调度读同一份）
        mf = cached if cached.get("ok") else caliber.market_first(day) or {}
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"全市场链路失败：{exc}"
        return out
    gate_failed = list(mf.get("gate_failed") or [])
    out.update({
        "pool_size": int(mf.get("available_codes") or 0),
        "pool_stages": {"market": mf.get("pool_size"),
                        "after_liquidity": mf.get("after_liquidity"),
                        "after_risk": mf.get("after_risk"),
                        "available": mf.get("available_codes")},
        "candidates": mf.get("candidates") or [],
        "buy_count": int(mf.get("buy_count") or 0),
        "blocked": mf.get("blocked") or [],
        "blocked_buy": sorted({str(x.get("code") or "").zfill(6) for x in gate_failed
                               if x.get("stage") == "blacklist"}),
        "gate_failed": gate_failed,
        "error": mf.get("error"),
        "stages": mf.get("stages") or [],
        "timings": mf.get("timings") or {},
        "failures": mf.get("failures") or [],
        "minute30": mf.get("minute30") or {},
        "built_at": mf.get("built_at"),
        "elapsed_s": mf.get("elapsed_s"),
        "notes": mf.get("notes") or [],
    })
    if not out["candidates"] and not out["error"]:
        out["note"] = "全市场链路当日无标的通过三步法闸（宁缺毋滥，不是故障）"
    return out


def _sheets_of(trade_date: str, codes: List[str]) -> Dict[str, Dict[str, Any]]:
    """该交易日的缠论命令单摘要 → {code: 记录}（建单/成交的事实来源）。"""
    if not codes:
        return {}
    try:
        from core.db import SessionLocal
        from core.models import ChanOrderSheet
    except Exception:  # noqa: BLE001
        return {}
    try:
        db = SessionLocal()
    except Exception:  # noqa: BLE001
        return {}
    try:
        q = (db.query(ChanOrderSheet)
             .filter(ChanOrderSheet.trade_date == date.fromisoformat(trade_date))
             .filter(ChanOrderSheet.code.in_(codes)))
        out: Dict[str, Dict[str, Any]] = {}
        for r in q.all():
            out[str(r.code).zfill(6)] = {
                "sheet_id": r.id, "status": r.status,
                "signal_name": r.signal_name, "signal_type": r.signal_type,
                "filled_qty": r.filled_qty,
                "filled_price": (float(r.filled_price)
                                 if r.filled_price is not None else None),
                "hidden": bool(getattr(r, "hidden_at", None)),
            }
        return out
    except Exception:  # noqa: BLE001
        return {}
    finally:
        try:
            db.close()
        except Exception:  # noqa: BLE001
            pass


def _blocked_at(j: Dict[str, Any], sheet: Dict[str, Any]) -> Optional[str]:
    """没走到成交的那一步卡在哪（人话原因，可多条并列）。"""
    if not j:
        return "无判定数据（无判定记录且 30 分钟缓存无法重算）"
    st = str(j.get("status") or "")
    if st == "insufficient":
        return "30分钟数据不足（<30 根）"
    if j.get("stale") or st == "stale_bar":
        return "该日 14:30 收线根缺失（stale，不拿上一根顶替）"
    why = []
    if not j.get("bottom_fractal"):
        why.append("底分型未成立")
    if not j.get("macd_golden_cross"):
        why.append("MACD 未金叉")
    if not j.get("entry_ok"):
        return "、".join(why) or "入场判据未成立"
    if not sheet:
        return "判定成立但未建单（自动交易关闭／不在 14:30–14:50 窗口／纪律闸拦截）"
    s = str(sheet.get("status") or "")
    return {"draft": "已建单待审批", "approved": "已审批待执行",
            "rejected": "纪律闸拒绝", "submitted": "已报未成交",
            "canceled": "已撤单", "expired": "已过期"}.get(s) or (
        "已成交" if sheet.get("filled_qty") else None)


def _bar_reason(j: Dict[str, Any]) -> Optional[str]:
    """单根 bar 的「没触发」原因（触发返回 None）。"""
    if not j:
        return "无判定数据"
    if str(j.get("status") or "") == "insufficient":
        return "30分钟数据不足"
    if j.get("stale") or str(j.get("status") or "") == "stale_bar":
        return "该根缺失（stale）"
    if j.get("entry_ok"):
        return None
    why = []
    if not j.get("bottom_fractal"):
        why.append("底分型未成立")
    if not j.get("macd_golden_cross"):
        why.append("MACD未金叉")
    return "、".join(why) or "未触发"


def _bar_sequence(day: str, codes: List[str],
                  seed: Optional[Dict[str, Dict[str, Any]]] = None
                  ) -> Dict[str, List[Dict[str, Any]]]:
    """次日**每根 30 分钟 bar**的判定序列（记录优先，缺失按同一判据重算）。

    口径与实盘逐 bar 判定完全一致：同一 ``min30_entry_check``；同一 stale 语义
    （缺该根即记 stale，不拿前一根顶替）。15:00 根 ``tradable=False``——只留档，
    不可作为交易依据（建单只发生在 14:30 根之后的 14:30–14:50 窗口）。
    """
    seed = seed or {}
    out: Dict[str, List[Dict[str, Any]]] = {c: [] for c in codes}
    for bar in BAR_CLOSES:
        recorded = load_judge_boundary(day, bar)
        rows: Dict[str, Dict[str, Any]] = {}
        source: Dict[str, str] = {}
        for c in codes:
            if bar == "14:30" and c in seed:
                rows[c], source[c] = seed[c], "记录" if c in recorded else "重算"
            elif c in recorded:
                rows[c], source[c] = recorded[c], "记录"
        miss = [c for c in codes if c not in rows]
        if miss:
            try:
                res = run_intraday(codes=miss, include_forming=False,
                                   as_of=day, bar=bar, expected_bar=bar)
                for r in res.get("rows") or []:
                    code = str(r.get("code") or "").zfill(6)
                    rows[code], source[code] = r, "重算"
            except Exception:  # noqa: BLE001
                pass
        for c in codes:
            j = rows.get(c) or {}
            sh = j.get("volume_shadow") or {}
            out[c].append({
                "bar": bar,
                "tradable": bar in TRADABLE_BARS,
                "entry_ok": bool(j.get("entry_ok")),
                "macd_golden_cross": bool(j.get("macd_golden_cross")),
                "bottom_fractal": bool(j.get("bottom_fractal")),
                "stale": bool(j.get("stale")),
                "volume_ratio": sh.get("ratio"),
                "volume_pass": sh.get("pass"),
                "reason": _bar_reason(j),
                "source": source.get(c, "无数据"),
            })
    return out


def intraday_review(day: str) -> Dict[str, Any]:
    """「盘中 30 分钟信号复核」：该日候选池在**次日 14:30 收线根**的判定结果。

    口径与实盘判定完全同一份代码：``run_intraday`` → vendored
    ``min30_entry_check``（MACD 金叉 + 底分型）＋ 同一 stale 闸（缺该日 14:30
    收线根即判 stale，不拿上一根顶替）＋ 同一量能影子口径。

    数据来源优先级：**已有判定记录**（``state/intraday_judge/<date>.json``，
    由调度器每次边界落盘）→ 缺失时用 30 分钟缓存按同一判据重算；每行标
    ``source``（记录/重算）。建单与成交来自 ``chan_order_sheet``（事实记录）。
    """
    norm = str(day).replace("-", "")
    if len(norm) != 8 or not norm.isdigit():
        return {"date": day, "rows": [], "error": "日期格式应为 YYYYMMDD"}
    d = f"{norm[:4]}-{norm[4:6]}-{norm[6:]}"
    cand = candidates_of(d)
    base: Dict[str, Any] = {
        "date": d, "trade_date": None,
        "candidates": cand.get("candidates") or [],
        "buy_count": cand.get("buy_count"), "blocked": cand.get("blocked") or [],
        "gate_failed": cand.get("gate_failed") or [], "rows": [],
        "error": cand.get("error"),
    }
    if cand.get("error"):
        return base
    if not base["candidates"]:
        base["note"] = "该日无三步选股候选（买点成立且威科夫≥2、均线≥5 的标的为 0）"
        return base
    nxt = _next_trading_day(d)
    if not nxt:
        base["note"] = "缓存未覆盖该日之后的交易日，暂无可复核的次日 14:30"
        for c in base["candidates"]:
            c.update({"judge_date": None, "judge_status": None, "entry_ok": False,
                      "bottom_fractal": False, "macd_golden_cross": False,
                      "stale": False, "volume_ratio": None, "volume_pass": None,
                      "volume_threshold": None, "judge_detail": None,
                      "ordered": False, "filled": False, "order": None,
                      "blocked_at": "缓存未覆盖次日，无法复核", "source": "无数据"})
            base["rows"].append(c)
        return base
    base["trade_date"] = nxt
    codes = [c["code"] for c in base["candidates"]]
    recorded = load_judge_day(nxt)
    judged: Dict[str, Dict[str, Any]] = {}
    src: Dict[str, str] = {}
    for c in codes:
        if c in recorded:
            judged[c], src[c] = recorded[c], "记录"
    miss = [c for c in codes if c not in judged]
    if miss:
        try:
            res = run_intraday(codes=miss, include_forming=False, as_of=nxt)
            for r in res.get("rows") or []:
                code = str(r.get("code") or "").zfill(6)
                judged[code], src[code] = r, "重算"
        except Exception as exc:  # noqa: BLE001
            base["error"] = f"次日 14:30 判定重算失败：{exc}"
    sheets = _sheets_of(nxt, codes)
    for c in base["candidates"]:
        code = c["code"]
        j = judged.get(code) or {}
        sh = sheets.get(code) or {}
        shadow = j.get("volume_shadow") or {}
        c.update({
            "judge_date": nxt,
            "judge_status": j.get("status"),
            "entry_ok": bool(j.get("entry_ok")),
            "bottom_fractal": bool(j.get("bottom_fractal")),
            "macd_golden_cross": bool(j.get("macd_golden_cross")),
            "stale": bool(j.get("stale")),
            "volume_ratio": shadow.get("ratio"),
            "volume_pass": shadow.get("pass"),
            "volume_threshold": shadow.get("threshold"),
            "judge_detail": j.get("detail"),
            "ordered": bool(sh),
            "filled": bool(sh.get("filled_qty")),
            "order": sh or None,
            "blocked_at": _blocked_at(j, sh),
            "source": src.get(code, "无数据"),
        })
        base["rows"].append(c)
    # 次日逐 bar 判定序列（10:00 → 15:00；15:00 只留档、标 tradable=False）
    seq = _bar_sequence(nxt, codes, seed={"14:30": judged})
    for c in base["rows"]:
        c["sequence"] = seq.get(c["code"], [])
        c["first_signal_bar"] = next((b["bar"] for b in c["sequence"]
                                      if b["entry_ok"]), None)
    base["bar_closes"] = list(BAR_CLOSES)
    base["tradable_bars"] = sorted(TRADABLE_BARS)
    base["sources"] = sorted({r["source"] for r in base["rows"]})
    return base


def coverage() -> Dict[str, Any]:
    """数据覆盖深度：给前端标注 full / restricted。"""
    first_dates: List[str] = []
    for p in _cache_dir().glob("A_*_day.json"):
        try:
            payload = json.loads(p.read_text(encoding="utf-8"))
            rows = payload.get("rows") or []
            if rows and isinstance(rows[0].get("date"), str):
                first_dates.append(str(rows[0]["date"])[:10])
        except (OSError, ValueError, KeyError, TypeError):
            continue
    from_d = min(first_dates) if first_dates else None
    try:
        from .chan_universe_service import pool_status
        universe = pool_status()
        universe = {"enabled": universe["enabled"], "source": universe["source"],
                    "cache_codes": universe["cache_codes"],
                    "selected_codes": universe["selected_codes"],
                    "effective_codes": universe["effective_codes"]}
    except Exception:  # noqa: BLE001
        universe = None
    return {
        "coverage_from": from_d,
        "mode": "full" if from_d and from_d <= "2024-01-01" else "restricted",
        "n_symbols": len(list(_cache_dir().glob("A_*_day.json"))),
        "universe": universe,
    }


def get_review(day: str) -> Dict[str, Any]:
    """按日期读取归档复盘报告（PIT 已在上游写入时截断）。"""
    normalized = day.replace("-", "")
    if len(normalized) != 8 or not normalized.isdigit():
        return {"date": day, "markdown": None, "error": "日期格式应为 YYYYMMDD"}
    path = _reports_dir() / f"report_{normalized}.md"
    if not path.is_file():
        return {
            "date": day, "markdown": None,
            "error": "该日无归档报告；如缓存有当日 K 线，可调用 rebuild 走 PIT 重算",
        }
    text = path.read_text(encoding="utf-8")
    return {"date": day, "markdown": text, "source": "archive",
            # 报告里带「历史回放」标记即回放；否则为实时盘后复盘（2026-12-01 起区分）
            "mode": "replay" if "历史回放" in text else "realtime"}


def get_codes() -> List[str]:
    """从缓存文件名提取可用标的（格式 A_000001_day.json）。

    ``chan.universe.enabled=true`` 且 ``source=tq_full_market`` 时并入盘后重建的
    候选票池（``chan_universe_service.merged_codes``）；默认关闭时逐字不变。
    """
    codes = []
    for p in _cache_dir().glob("A_*_day.json"):
        parts = p.stem.split("_")
        if len(parts) >= 2:
            codes.append(parts[1])
    base = sorted(set(codes))
    try:
        from .chan_universe_service import merged_codes
        return merged_codes(base)
    except Exception:  # noqa: BLE001 — 票池扩展失败不得影响原有判定
        return base


def get_signals(day: str, codes: Optional[List[str]] = None) -> Dict[str, Any]:
    """指定日期的缠论买点 / 威科夫评分 / 均线评分，全部来自 vendored 判据。

    PIT：子进程内 set_asof_date(day)，所有 vendored 数据加载自动截断到当日。
    不再截断标的数：缓存内全部标的参与计算（此前 [:200] 不构成全市场口径）。
    """
    from .chan_engine_runner import run_signals

    normalized = day.replace("-", "")
    if len(normalized) != 8 or not normalized.isdigit():
        return {"date": day, "rows": [], "error": "日期格式应为 YYYYMMDD"}

    asof = f"{normalized[:4]}-{normalized[4:6]}-{normalized[6:]}"
    selected = list(codes) if codes else get_codes()
    if not selected:
        return {"date": day, "rows": [], "coverage": coverage(), "cached": False}

    started = time.perf_counter()
    signature = _cache_data_signature()
    key = _signals_cache_key(asof, selected)
    hit = _read_signals_cache(key, signature)
    if hit is not None:
        hit["cached"] = True
        hit["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
        return hit

    with _SIGNALS_MEM_LOCK:
        lock = _SIGNALS_KEY_LOCKS.setdefault(key, threading.Lock())
    # 同 key 并发只算一次：第二个请求在这里等待，拿到第一个请求写好的缓存
    with lock:
        hit = _read_signals_cache(key, signature)
        computed = hit is None
        if hit is None:
            result = run_signals(selected, asof)
            hit = {"date": day, "rows": result.get("rows") or [], "coverage": coverage()}
            _write_signals_cache(key, signature, hit)
    payload = dict(hit)
    payload["cached"] = not computed
    payload["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
    return payload


def get_discipline() -> Dict[str, Any]:
    """返回冻结值只读快照 + 配置一致性校验状态。"""
    warnings = list(getattr(D, "warnings", []))
    return {
        "version": D.version,
        "risk_per_trade": D.risk_per_trade,
        "frozen": dict(D._cfg),
        "warnings": warnings,
        "sync_ok": len(warnings) == 0,
    }


def chart_html(code: str, day: Optional[str] = None) -> Dict[str, Any]:
    """单票缠论结构 HTML 图（K线+笔+中枢+买卖点+上证指数，PIT 截断到 day）。

    vendored ``build_html_report`` 子进程生成（与技能 ``main.py html`` 同口径）。
    """
    from .chan_engine_runner import run_chart

    normalized = str(code).replace(".SH", "").replace(".SZ", "").replace(".BJ", "")
    normalized = "".join(ch for ch in normalized if ch.isdigit())[:6]
    if len(normalized) != 6:
        return {"code": code, "error": "代码须为 6 位数字"}
    asof = None
    if day:
        n = day.replace("-", "")
        if len(n) == 8 and n.isdigit():
            asof = f"{n[:4]}-{n[4:6]}-{n[6:]}"
    try:
        result = run_chart(normalized, asof=asof)
    except RuntimeError as exc:
        return {"code": normalized, "error": str(exc)[-400:]}
    if result.get("error"):
        return {"code": normalized, "error": result["error"]}
    return {"code": normalized, "asof": asof, "html": result.get("html")}


def _realtime_today_enabled() -> bool:
    """当日盘后是否走实时模式（不带 --date）：config ``chan.reconcile.realtime_today``。

    默认 True：只有真正的历史日期才传 ``--date`` 走回放；当日盘后走实时模式，
    后版的「当日全市场选股」段（liquidity_filter 双轨/动态量能）才有内容。
    """
    try:
        from core.config import load_config
        raw = ((load_config() or {}).get("chan") or {}).get("reconcile") or {}
        return bool(raw.get("realtime_today", True))
    except Exception:  # noqa: BLE001
        return True


def rebuild_review(day: str) -> Dict[str, Any]:
    """显式 PIT 重算（同步执行，长任务由路由层决定异步化）。

    缺口②收口（2026-11-27）：必须以**子进程**运行 vendored ``main.py reconcile``
    ——vendored 顶层包名 ``core`` 与平台 ``core`` 冲突，进程内 ``import main``
    必然解析到平台包而失败（chan_engine_runner 同款约束）。    子进程 cwd=vendored
    根目录、干净命名空间，与技能 CLI 逐字同路径。

    回放边界（2026-12-01）：当日盘后默认走实时模式（不传 ``--date``），让后版的
    「当日全市场选股」链路（双轨换手率/动态量能/20日均额）真正执行；只有历史日期
    才传 ``--date`` 进入回放（回放时 vendored 会禁用选股池，防未来函数）。
    """
    normalized = day.replace("-", "")
    if len(normalized) != 8 or not normalized.isdigit():
        return {"date": day, "status": "failed", "error": "日期格式应为 YYYYMMDD"}
    root = Path(vendor_path())
    from .chan_engine_runner import SUBPROCESS_ENV
    from .subproc import failure_message, vendor_command

    formatted = f"{normalized[:4]}-{normalized[4:6]}-{normalized[6:]}"
    realtime = (formatted == datetime.now().strftime("%Y-%m-%d")
                and _realtime_today_enabled())
    mode = "realtime" if realtime else "replay"
    argv = ["reconcile"] if realtime else ["reconcile", "--date", normalized]
    cmd = vendor_command(root, "main.py", argv)
    try:
        proc = subprocess.run(
            cmd,
            cwd=root, capture_output=True, text=True, timeout=900,
            env=SUBPROCESS_ENV, encoding="utf-8", errors="replace",
        )
    except subprocess.TimeoutExpired:
        return {"date": day, "status": "failed", "mode": mode,
                "error": "reconcile 超时（>900s），请检查 vendored 缓存规模"}
    if proc.returncode != 0:
        return {"date": day, "status": "failed", "mode": mode,
                "error": failure_message("复盘报告重算（reconcile）", proc, cmd)}
    return {"date": day, "status": "ok", "mode": mode,
            "stdout_tail": (proc.stdout or "")[-500:],
            "markdown": (get_review(day) or {}).get("markdown")}
