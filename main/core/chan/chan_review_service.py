"""缠论投研只读服务：复盘归档 / 信号明细 / 纪律参数。

所有数值来自 vendored 单一事实源；历史查询必须 PIT 截断（set_asof_date），
禁止用后续数据倒推。数据缺失时明确返回不可得，不插值。
"""
from __future__ import annotations

import hashlib
import bisect
import json
import logging
import math
import os
import subprocess
import threading
import time
from collections import OrderedDict
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .adapter import chan_module, vendor_path, D
from .chan_engine_runner import run_intraday, run_signals
from .chan_judge_archive import load_boundary as load_judge_boundary
from .chan_judge_archive import load_day as load_judge_day
from .chan_scope import DAILY_MIN_BARS, MIN30_MIN_BARS, SCOPE
from .chan_codes import norm_code


def sh_today() -> str:
    """上海时区的「今日」``YYYY-MM-DD``。

    本模块用它判断「是否当日」：是不是当日决定**现场重跑全市场**还是走历史留档
    （``candidates_of``）、报告走实时还是回放（``rebuild_review``）。``datetime.now()``
    取的是主机本地时区，容器（UTC）或海外机器在 00:00–08:00 之间会把「昨天」当成
    今日，直接把回放判成实时、并触发一次全市场扫描。``chan_scheduler`` 等模块早已
    统一走 ``now_shanghai()``，这里对齐同一口径。

    只取日期字符串，不参与 aware/naive 算术，故不会与模块内其余 naive 时间相减。
    """
    try:
        from core.engine.live.timing import now_shanghai
        return now_shanghai().strftime("%Y-%m-%d")
    except Exception:  # noqa: BLE001 — 时钟不可用不能拖垮复盘
        return datetime.now().strftime("%Y-%m-%d")


# 三步法闸判定缓存（命令单层，(code, trade_date) → 结论；进程内复用防重复子进程）
_GATE_CACHE: Dict[tuple, Dict[str, Any]] = {}

# 信号明细缓存（2026-11-30）：全市场 219 只子进程约 29.5s，按 (asof, codes, 数据指纹)
# 做内存 + 磁盘双层缓存；15:30 盘后复盘也会预计算同一 key，页面再次打开秒开。
_SIGNALS_CACHE_TTL = 1800  # 秒；数据指纹变化会立即失效，TTL 只兜住同批数据
_SIGNALS_MEM: Dict[str, Dict[str, Any]] = {}
_SIGNALS_KEY_LOCKS: Dict[str, threading.Lock] = {}
_SIGNALS_MEM_LOCK = threading.Lock()


def sanitize_json_floats(value: Any) -> Any:
    """递归把非有限浮点（NaN/±Inf）净化为 None。

    NaN 不是合法 JSON：一旦进入响应，FastAPI/Starlette 序列化会直接抛
    ``ValueError: Out of range float values are not JSON compliant``，整页 500
    （2026-12-02：chg_60_pct 因日线缓存 close=NaN）。子进程输出、缓存读写与
    响应返回前都做一次，任何一层漏掉都不会再打穿接口。
    """
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: sanitize_json_floats(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_json_floats(v) for v in value]
    return value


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
    """信号缓存键。``v4`` 版本前缀（2026-12-02）：v3 及更早的 payload 可能含
    NaN（chg_60_pct 等），升版本让旧缓存自然失效，无需手工删用户数据。"""
    from . import chan_entry_profile as entry_profile
    digest = hashlib.sha1(",".join(sorted(codes)).encode("utf-8")).hexdigest()[:16]
    tag = entry_profile.cache_tag().replace(":", "")
    return f"v4_{asof}_{digest}_{tag}"


def _read_signals_cache(key: str, signature: str) -> Optional[Dict[str, Any]]:
    now = time.time()
    hit = _SIGNALS_MEM.get(key)
    if (hit and hit.get("signature") == signature
            and now - float(hit.get("built_at") or 0) < _SIGNALS_CACHE_TTL):
        return sanitize_json_floats(dict(hit.get("payload") or {}))
    path = _signals_cache_dir() / f"{key}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    built_at = float(data.get("built_at") or 0)
    if data.get("signature") != signature or now - built_at >= _SIGNALS_CACHE_TTL:
        return None
    payload = sanitize_json_floats(data.get("payload") or {})
    _SIGNALS_MEM[key] = {"built_at": built_at, "signature": signature, "payload": payload}
    return dict(payload)


def _write_signals_cache(key: str, signature: str, payload: Dict[str, Any]) -> None:
    built_at = time.time()
    clean = sanitize_json_floats(payload)
    _SIGNALS_MEM[key] = {"built_at": built_at, "signature": signature, "payload": clean}
    try:
        directory = _signals_cache_dir()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{key}.json"
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps({"signature": signature, "built_at": built_at,
                                   "payload": clean}, ensure_ascii=False,
                                  allow_nan=False),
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


def _persist_signals_to_store(asof: str, rows: List[Dict[str, Any]]) -> None:
    """把一次信号结果写入结果库；库不可用时静默跳过（2026-12-19）。

    磁盘缓存与结果库是两条独立加速路径：旧缓存命中时也回填一次，
    这样升级到带库的封装版后无需等待 TTL 到期即可秒开。

    当日（realtime）不写库：实盘当日信号随盘中数据变化，写入只会产生
    很快过期的行；历史复盘日期才需要持久化。
    """
    if asof == sh_today():
        return
    try:
        from . import chan_review_store_service as store
        from core.db import SessionLocal
        db = SessionLocal()
        try:
            ctx = store.build_context(asof, "replay")
            run = store.find_run(db, ctx)
            if run is None:
                run = store.save_run(db, ctx, source="signals")
            store.save_signal_rows(db, run.id, rows or [])
        finally:
            db.close()
    except Exception:  # noqa: BLE001
        pass


def clear_signals_cache() -> None:
    """test-only：清空进程内信号缓存，仅供单测隔离用例（生产链路不调用）。

    磁盘文件按数据指纹/TTL 自然失效，生产无需主动清除。
    """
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
    norm = [norm_code(c) for c in codes]
    from . import chan_entry_profile as entry_profile
    tag = entry_profile.cache_tag()
    key = (str(trade_date)[:10], w, hash(tuple(sorted(norm))), tag)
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
            c = norm_code(row.get("code") or "")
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
        _WY_WINDOW_CACHE[(str(trade_date)[:10], w, hash((c,)), tag)] = (
            time.time(), {c: dict(v)})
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


def _growth_index_close(day: str) -> Optional[float]:
    """创业板指（399006）日线收盘（PIT ≤ day）；缓存缺失先增量补拉，再读。"""
    try:
        tdx = chan_module("data.tdx_client")
        df = tdx.load_kline_cache("399006", "day", market="INDEX")
        if df is None or len(df) == 0:
            from datetime import date, timedelta
            from .chan_index_cache import ensure_index_day
            d = date.fromisoformat(str(day)[:10])
            ensure_index_day("399006", start=str(d - timedelta(days=500)),
                             end=str(d))
            df = tdx.load_kline_cache("399006", "day", market="INDEX")
        if df is None or len(df) == 0:
            return None
        ds = df["date"].astype(str).str[:10]
        sub = df[ds <= str(day)[:10]]
        return float(sub["close"].iloc[-1]) if len(sub) else None
    except Exception:  # noqa: BLE001 缺创业板指不影响其它闸
        return None


def breadth_from_rows(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """从信号行（每只票 above_ma20）算当日市场宽度（文档五）。

    样本=当日有日线的全市场/缓存标的；样本不足由 vendored ``breadth_gate``
    判「未知」并按保守档（禁突破、允许回踩）处理，不默认强势。
    """
    vals = [r.get("above_ma20") for r in (rows or [])
            if r.get("above_ma20") is not None]
    try:
        eg = chan_module("strategy.entry_gates")
        out = eg.breadth_gate(sum(1 for v in vals if v), len(vals))
    except Exception as exc:  # noqa: BLE001
        out = {"known": False, "state": "未知(保守=震荡)", "value": None,
               "allow_breakout": False, "allow_pullback": True,
               "above": 0, "total": len(vals),
               "detail": f"宽度判据计算失败：{exc}（按保守档处理）"}
    out["sample"] = len(vals)
    return out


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
    # 口径档位热读（2026-12-02）：六道入场闸是否参与拦截；三步法本身永不放宽。
    from . import chan_entry_profile as entry_profile
    sw = entry_profile.switches()
    tag = entry_profile.cache_tag()
    key = (norm_code(code), str(trade_date)[:10], w, wy_min, ma_min, tag)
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
    # ---- 文档缺口（2026-12-02）：周线↑ / 0.8亿 / 结构目标位+1.5R / growth_line ----
    week_ok = row.get("week_trend_up") is True
    week_detail = row.get("week_trend_detail") or "周线↑ 未通过（入场必要条件）"
    amt = row.get("amount")
    try:
        amt_ok = amt is not None and float(amt) > float(D.entry.get("amount_min", 0.8e8))
        amt_detail = ("成交额 %s 亿%s门槛 %.1f 亿" %
                      (f"{float(amt)/1e8:.2f}" if amt is not None else "—",
                       ">" if amt_ok else "≤",
                       float(D.entry.get("amount_min", 0.8e8)) / 1e8))
    except (TypeError, ValueError):
        amt_ok, amt_detail = False, "成交额不可得"
    buy_action = str(row.get("buy_action") or "")
    need1 = 1.5
    try:
        need1 = float(D.r1_min(float(row.get("atr_pct") or 0)))
    except (TypeError, ValueError):
        need1 = 1.5
    if buy_action == "买入":
        try:
            target_ok = (row.get("r1") is not None and float(row["r1"]) >= need1
                         and row.get("r2") is not None and float(row["r2"]) >= 2.5)
        except (TypeError, ValueError):
            target_ok = False
        target_detail = (f"结构目标位 R：第一目标 {row.get('r1')}R（须≥{need1:.1f}R）、"
                         f"第二目标 {row.get('r2')}R（须≥2.5R）")
    else:
        target_ok, target_detail = True, "买点未成立，结构目标门槛不适用"
    try:
        eg = chan_module("strategy.entry_gates")
        growth = eg.growth_gate(key[0], _growth_index_close(key[1]))
    except Exception as exc:  # noqa: BLE001
        growth = {"ok": True, "known": False, "applicable": True,
                  "detail": f"growth_line 判据计算失败：{exc}"}
    fails = []
    skipped = []
    # 三步法前置闸（2026-12-19）：doc 档可关威科夫/均线两闸；strict/loose 恒开。
    # 关闭的闸记入 gates_skipped 并在 tail 留痕，分数照常展示不丢。
    wy_on = bool(sw.get("wyckoff_gate", True))
    ma_on = bool(sw.get("ma_gate", True))
    three_step_fail = (wy_on and wy < wy_min) or (ma_on and ma < ma_min)
    if three_step_fail:
        fails.append(f"三步法：威科夫 {wy}/4（窗口 {w} 个交易日 {span}，须≥{wy_min}）、"
                     f"均线评分 {ma}（须≥{ma_min} 可操作）")
    if not wy_on:
        skipped.append("wyckoff_gate")
    if not ma_on:
        skipped.append("ma_gate")
    if not sw["weekly_trend"]:
        skipped.append("weekly_trend")
    elif not week_ok:
        fails.append(week_detail)
    if not sw["amount_min"]:
        skipped.append("amount_min")
    elif not amt_ok:
        fails.append(amt_detail)
    if not sw["structure_target_r"]:
        skipped.append("structure_target_r")
    elif not target_ok:
        fails.append(target_detail)
    if not sw["growth_line"]:
        skipped.append("growth_line")
    elif growth.get("applicable") and growth.get("known") and not growth.get("ok"):
        fails.append(str(growth.get("detail")))
    ok = not fails
    out = {
        "ok": ok, "code": key[0], "trade_date": key[1],
        "entry_profile": entry_profile.profile(),
        "entry_profile_label": entry_profile.profile_label(),
        "entry_gates": sw,
        "gates_skipped": skipped,
        "wyckoff_score": wy, "ma_score": ma,
        "wyckoff_window": w, "wyckoff_window_actual": int(info.get("window_actual") or 0),
        "wyckoff_window_dates": dates, "wyckoff_detail": info.get("detail") or {},
        "thresholds": th,
        "buy_action": row.get("buy_action"), "buy_signal": row.get("buy_signal"),
        "week_trend_up": week_ok, "week_trend_detail": week_detail,
        "amount": amt, "amount_ok": amt_ok,
        "target1": row.get("target1"), "target2": row.get("target2"),
        "r1": row.get("r1"), "r2": row.get("r2"),
        "r1_min": need1, "target_ok": target_ok,
        "target_source": row.get("target_source"),
        "target_invalid_below": row.get("target_invalid_below"),
        "growth": growth,
        "error": None if ok else ("入场校验未通过：" + "；".join(fails)
                                  + ("——缠论定位置，威科夫定真假；宁可空仓等待"
                                     if wy_on and ma_on else
                                     "——文档口径档：威科夫/均线闸已关闭，按其余入场闸判定")),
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


def _calendar_data() -> Tuple[List[str], Dict[str, List[str]]]:
    """交易日历 + 逐票日期序列（同一趟解析，按「文件 + mtime」缓存）。

    为什么不用单只票：停牌/次新会让单票日历缺日；为什么不用「首末日期」：
    那样区间中间的交易日全部丢失（旧实现正是如此，428 个交易日只给出 32 个）。
    逐票序列用于「数据下限」统计（某日往前该票有多少根日线）。
    """
    files = sorted(_cache_dir().glob("A_*_day.json"))
    try:
        key = tuple((p.name, p.stat().st_mtime_ns) for p in files)
    except OSError:
        key = None
    if key is not None and _CAL_CACHE.get("key") == key:
        return list(_CAL_CACHE["dates"]), _CAL_CACHE.get("by_code") or {}
    dates, by_code = set(), {}
    for p in files:
        parts = p.stem.split("_")
        code = parts[1] if len(parts) >= 2 else p.stem
        try:
            rows = json.loads(p.read_text(encoding="utf-8")).get("rows") or []
        except (OSError, ValueError):
            continue
        ds = []
        for r in rows:
            d = r.get("date")
            if isinstance(d, str) and len(d) >= 10:
                ds.append(d[:10])
                dates.add(d[:10])
        by_code[code] = sorted(ds)
    out = sorted(dates)
    if key is not None:
        _CAL_CACHE["key"], _CAL_CACHE["dates"] = key, out
        _CAL_CACHE["by_code"] = by_code
    return out, by_code


def _trading_calendar() -> List[str]:
    """交易日历：日线缓存里出现过的全部交易日（219 只取并集）。"""
    return _calendar_data()[0]


def _data_limit_report(day: str, cand: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """显式数据下限：日线 <60 根不判买点，并**逐票列出**当日被排除的票。

    根数口径：该票日线缓存里 ``date <= day`` 的行数（= 截至该日可用日线根数）。
    停牌日无 K 线，因此长期停牌票也可能落进 <60；这同样属于"数据不足以判买点"。

    只统计**当日链路实际触及**的票（screened_pool / 买点 / 闸未过 / 日K失败
    / 候选），而不是缓存目录里所有历史票。否则一只旧次新股即使当天根本没进
    筛选，也会被列进"当日因日线根数不足被排除"，误导使用者以为链路漏了它。
    ``cand=None`` 时保留旧的全缓存口径（供直接调用/兼容旧测试）。
    """
    _, by_code = _calendar_data()
    relevant: Optional[set] = None
    if cand is not None:
        relevant = set()

        def _add(raw: Any) -> None:
            code = norm_code(raw if isinstance(raw, str) else (raw or {}).get("code"))
            if code:
                relevant.add(code)  # type: ignore[union-attr]

        for key in ("candidates", "gate_failed", "buy_codes", "screened_pool",
                    "daily_insufficient", "daily_stale"):
            for item in cand.get(key) or []:
                _add(item)
        for f in cand.get("failures") or []:
            reason = str(f.get("reason") or "")
            if (str(f.get("stage") or "") == "kline"
                    and (f.get("reason_key") == "day_bars_lt_60"
                         or "行数" in reason or "日线数据不足" in reason)):
                _add(f)

    excluded = []
    scope_codes = sorted(relevant) if relevant is not None else sorted(by_code)
    for code in scope_codes:
        ds = by_code.get(code) or []
        n = bisect.bisect_right(ds, day)
        if n < DAILY_MIN_BARS:
            excluded.append({
                "code": code, "bars": n, "required": DAILY_MIN_BARS,
                "first_bar": ds[0] if ds else None,
            })
    excluded.sort(key=lambda x: (x["bars"], x["code"]))
    return {
        "daily_min_bars": DAILY_MIN_BARS,
        "min30_min_bars": MIN30_MIN_BARS,
        "excluded_count": len(excluded),
        "excluded": excluded,
        "scope": dict(SCOPE),
    }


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

    链路（``chan.caliber_mode``，**默认 market_first**）：
      - ``market_first``（主线）：当日全市场筛选（liquidity+risk）→ 补日K →
        补30分钟K → 买点 → 三步法闸（见 ``chan_caliber_service.market_first``）；
      - ``legacy``（仅历史回放）：缓存票池 → 买点 → 剔除利空 → 威科夫 ≥2 且均线 ≥5，
        返回必带 ``chain=legacy`` + ``chain_note`` 明示「缓存池口径，非当日全市场筛选」。

    当日口径 **fail-closed**：全市场链路失败时不回落 legacy——优先沿用上一份成功
    留档并在 ``chain_date`` 标出其日期，无可用留档则不出池（``candidates=[]`` +
    ``error`` 说明）。历史日期优先用该日留档；无留档才走 legacy 并写明原因。
    """
    d = _norm_day(day)
    today = sh_today()
    chain = "market_first"
    chain_note: Optional[str] = None
    try:
        from . import chan_caliber_service as caliber
        mode = caliber.mode()
    except Exception:  # noqa: BLE001 — 口径读不到按主线走（不静默退回 legacy）
        caliber, mode = None, "market_first"  # type: ignore[assignment]
    if mode == "legacy":
        chain = "legacy"
        chain_note = ("chan.caliber_mode=legacy：缓存池口径（冻结池，非当日全市场筛选），"
                      "仅保留给历史回放/应急，不得当作当日全市场筛选结果")
    elif d == today:
        chain = "market_first"
    else:
        art = caliber.last_run(d) if caliber is not None else None
        if art and art.get("ok"):
            chain = "market_first"
            chain_note = (f"历史回放使用 {d} 当日链路留档（全市场快照为该日口径，"
                          "未用今日数据倒推）")
        else:
            chain = "legacy"
            chain_note = (f"历史回放无当日全市场快照（{d} 无链路留档）：本次走缓存池口径，"
                          "非当日全市场筛选")
    from . import chan_entry_profile as entry_profile
    key = f"{d}|{chain}|{entry_profile.cache_tag()}"
    hit = _CAND_CACHE.get(key)
    if hit is not None and not hit.get("running"):
        return dict(hit)
    if chain == "market_first":
        out = _candidates_market_first(d, chain_note)
    else:
        out = _candidates_legacy(d, chain_note, signal_runner)
    # 只缓存"当日真结果"（2026-12-10 审计）：缓存里没有任何失效机制，把失败结果
    # 或"沿用上一份历史留档"也存进去，会让当天剩下的所有调用（复盘页、14:30 建单
    # 链）都拿到同一条错误/隔日候选，直到进程重启——早盘一次快照未就绪就能把
    # 一整天锁死成"无候选"。错误与 fallback 一律不缓存，下次调用重新计算。
    if not out.get("error") and not out.get("fallback") and not out.get("running"):
        _CAND_CACHE[key] = out
    return dict(out)


def _candidates_legacy(day: str, chain_note: Optional[str] = None,
                       runner=None) -> Dict[str, Any]:
    """缓存票池链路（默认，逐字等于历史行为 + 链路披露字段）。"""
    timings: Dict[str, float] = {}
    from . import chan_entry_profile as entry_profile
    sw = entry_profile.switches()
    out: Dict[str, Any] = {
        "date": day, "chain": "legacy", "pool_source": "cache_files",
        "pool_size": 0, "pool_stages": {}, "candidates": [], "buy_count": 0,
        "blocked": [], "blocked_buy": [], "gate_failed": [], "error": None,
        "chain_note": chain_note, "stages": [], "timings": timings, "failures": [],
        "screened_pool": [], "daily_insufficient": [], "daily_stale": [],
        "entry_profile": entry_profile.profile(),
        "entry_profile_label": entry_profile.profile_label(),
        "entry_gates": sw,
    }
    codes = get_codes()
    out["pool_size"] = len(codes)
    out["screened_pool"] = list(codes)
    out["pool_stages"] = {"cache_pool": len(codes)}
    run = runner or run_signals

    # legacy 仅降低票池来源口径，不能降低数据有效性门槛。与 market_first
    # 使用同一 PIT 覆盖函数，日线不足 60 根的票不进入买点与三步法判定。
    from .chan_caliber_service import daily_coverage_asof
    available: List[str] = []
    for code in codes:
        cov = daily_coverage_asof(code, day)
        bars, first = cov["bars"], cov["first"]
        if bars < DAILY_MIN_BARS:
            item = {"code": code, "stage": "kline", "reason_key": "day_bars_lt_60",
                    "reason": f"日线数据不足（{bars} 根 < {DAILY_MIN_BARS} 根，"
                              f"首根 {first or '—'}），不判买点",
                    "bars": bars, "first_bar": first}
            out["daily_insufficient"].append(item)
            out["failures"].append(item)
            continue
        available.append(code)
    out["pool_stages"]["after_daily_gate"] = len(available)
    out["stages"].append({"stage": "daily_gate", "in": len(codes),
                          "out": len(available),
                          "dropped": len(codes) - len(available)})
    t0 = time.perf_counter()
    rows: List[Dict[str, Any]] = []
    if available:
        try:
            res = run(available, day)
        except Exception as exc:  # noqa: BLE001
            out["error"] = f"信号计算失败：{exc}"
            return out
        rows = res.get("rows") or []
    timings["signals"] = round(time.perf_counter() - t0, 3)
    # 市场宽度（文档五）：按当日全样本 MA20 上方占比；未知按保守档（禁突破）
    bg = breadth_from_rows(rows)
    out["breadth"] = bg
    out["buy_count"] = len(rows)
    out["stages"].append({"stage": "signals", "in": len(available), "out": len(rows),
                          "elapsed_s": timings["signals"]})
    try:
        from core.chan.chan_blacklist_service import active_map
        blocked = active_map(day)
    except Exception:  # noqa: BLE001
        blocked = {}
    out["blocked"] = sorted(blocked)
    buy_all = [norm_code(r.get("code") or "") for r in rows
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
        rec = next((r for r in rows if norm_code(r.get("code") or "") == c), {})
        g = three_step_gate(c, day)
        if not g.get("ok"):
            out["gate_failed"].append({"code": c, "name": rec.get("name"),
                                       "wyckoff_score": g.get("wyckoff_score"),
                                       "ma_score": g.get("ma_score"),
                                       "stage": "three_step",
                                       "reason": g.get("error")})
            continue
        is_breakout = "类二买" in str(rec.get("buy_signal") or "")
        if sw["market_breadth"] and (
                (is_breakout and not bg.get("allow_breakout"))
                or (not is_breakout and not bg.get("allow_pullback"))):
            out["gate_failed"].append({"code": c, "name": rec.get("name"),
                                       "stage": "breadth", "reason": bg.get("detail")})
            continue
        out["candidates"].append({
            "code": c, "name": rec.get("name"), "buy_signal": rec.get("buy_signal"),
            "entry_price": rec.get("entry_price"), "stop_loss": rec.get("stop_loss"),
            "close": rec.get("close"),
            # 买点结构低点（信号 runner 同源输出）：建单快照 → 持仓端结构破位止损
            "buy_low": rec.get("buy_low"),
            "buy_low_source": rec.get("buy_low_source"),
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
        "screened_pool": [], "daily_insufficient": [], "daily_stale": [],
        "minute30": {},
    }
    try:
        from . import chan_caliber_service as caliber
        today = sh_today()
        cached = caliber.last_run(day) or {}
        if cached.get("ok"):
            # 当日已跑完的链路结果直接复用（盘后跑一次，页面/报告/调度读同一份）
            mf = cached
        elif day != today:
            # 历史回放绝不回退到今日快照（防未来函数），也不现场重跑
            mf = {"ok": False,
                  "error": f"{day} 非当日且无链路留档：历史回放不重跑全市场快照"}
        else:
            mf = caliber.market_first(day) or {}
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"全市场链路失败：{exc}"
        return out
    if not mf.get("ok"):
        reason = mf.get("error") or "当日链路未产出"
        prev = None
        try:
            from . import chan_caliber_service as caliber
            prev = caliber.last_success(day) if day == sh_today() \
                else None
        except Exception:  # noqa: BLE001
            prev = None
        if prev:
            mf = dict(prev)
            out["fallback"] = True
            out["chain_date"] = prev.get("day")
            out["chain_note"] = (
                f"当日全市场筛选失败（{reason}）：沿用 {prev.get('day')} 的成功留档，"
                "未回落缓存票池（候选为历史日期结果，需人工确认时效）")
        else:
            out["error"] = (f"当日全市场筛选失败：{reason}；无可用历史留档 → 本次不出池"
                            "（不回落缓存票池冒充当日结果）")
            out["chain_note"] = "当日全市场筛选失败且无留档，候选为空"
            # 继续走统一汇总，保留失败链路已经产出的筛选池、日线不足/过期
            # 与 failures 诊断；提前 return 会把这些字段静默丢成空列表。
            mf = dict(mf)
            mf["error"] = out["error"]
    out["chain_date"] = out.get("chain_date") or day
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
        "blocked_buy": sorted({norm_code(x.get("code") or "") for x in gate_failed
                               if x.get("stage") == "blacklist"}),
        "gate_failed": gate_failed,
        "error": mf.get("error"),
        "stages": mf.get("stages") or [],
        "timings": mf.get("timings") or {},
        "failures": mf.get("failures") or [],
        "screened_pool": mf.get("screened_pool") or [],
        # 数据下限/新鲜度明细：复盘「数据不足」面板与口径核对直接读它们
        "daily_insufficient": mf.get("daily_insufficient") or [],
        "daily_stale": mf.get("daily_stale") or [],
        "minute30": mf.get("minute30") or {},
        "built_at": mf.get("built_at"),
        "elapsed_s": mf.get("elapsed_s"),
        # ``market_first`` 拿不到运行锁时返回同日留档 + running=True（不排队、不重跑）。
        # 沿用结果本身是设计，但**不标注**会让 14:30 建单/复盘看着像刚刚算出来的：
        # 这里的 built_at 才是真实产出时刻，running 表示「此刻另有链路在执行」。
        "running": bool(mf.get("running")),
        "notes": mf.get("notes") or [],
    })
    if not out["candidates"] and not out["error"]:
        out["note"] = "全市场链路当日无标的通过三步法闸（宁缺毋滥，不是故障）"
    return out


def live_cap() -> int:
    """实盘出池上限：``chan.pool.max_live_codes``（默认 3，0 = 不限）。

    原包口径：核心池 top_n=3（3 只 × 单仓 5% 压在大盘仓位上限内）。本项只约束
    **实盘出池**（参与建单），报告核心池/补充池仍按 ``three_step.py`` 的 top_n=3
    各算各的，互不影响。设 0 = 多给候选、人工筛。
    """
    try:
        from core.config import load_config
        raw = ((load_config() or {}).get("chan") or {}).get("pool") or {}
        return max(0, int(raw.get("max_live_codes", 3) or 0))
    except Exception:  # noqa: BLE001 — 配置读不到按收敛默认 3
        return 3


def _live_key(item: Dict[str, Any]) -> Tuple[int, int]:
    """实盘出池排序：威科夫×2 + 均线 降序，同分再看威科夫（报告核心池同口径）。"""
    wy = int(item.get("wyckoff_score") or 0)
    ma = int(item.get("ma_score") or 0)
    return (wy * 2 + ma, wy)


def truncate_live(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """按实盘上限截断并返回审计字段（``max_live_codes``/``truncated``/…）。"""
    cap = live_cap()
    ranked = sorted(items, key=_live_key, reverse=True)
    kept = ranked[:cap] if cap else ranked
    dropped = ranked[cap:] if cap else []
    if dropped:
        logging.getLogger("core.chan.review").warning(
            "chan live_pool 截断：chan.pool.max_live_codes=%s，出池 %s 只，"
            "截掉 %s 只：%s", cap, len(ranked), len(dropped),
            "、".join(str(x.get("code")) for x in dropped[:10]))
    return {
        "items": kept,
        "max_live_codes": cap,
        "truncated": bool(dropped),
        "dropped_count": len(dropped),
        "dropped_codes": [str(x.get("code")) for x in dropped],
        "pool_size": len(ranked),
    }


def pool_views(day: str) -> Dict[str, Any]:
    """三套口径**并列展示**（纯只读：不改变出池/建单/确认的任何输入）。

    - ``report_core``   报告核心池：_v1.2 ``three_step.py`` 规则（双达标，按
      ``威科夫×2+均线`` 降序，``top_n=3``）——仅观察，**不建单**
    - ``report_backup`` 报告补充自选池：达标溢出 ``passed[3:]``，或核心池不足 3 只时
      的「威科夫≥2 或 均线≥5」半达标补位（不限量）——仅观察，**不建单**
    - ``live_pool``     实盘出池：``candidates_of`` 逐票过闸（威科夫≥2 且均线≥5），
      再按 ``chan.pool.max_live_codes``（默认 3，0=不限）截断——参与 14:30 建单

    三者都来自**同一次** ``candidates_of`` 计算（同 PIT 数据、同阈值），因此数字可
    直接并列比较；本函数只做排序/切分/标注，不参与任何交易判定。
    """
    norm = str(day).replace("-", "")
    if len(norm) != 8 or not norm.isdigit():
        return {"date": day, "error": "日期格式应为 YYYYMMDD"}
    d = f"{norm[:4]}-{norm[4:6]}-{norm[6:]}"
    cand = candidates_of(d)
    th = three_step_thresholds()
    wy_min, ma_min = th["wyckoff_min_score"], th["ma_min_score"]

    def _total(r: Dict[str, Any]) -> int:
        return int(r.get("wyckoff_score") or 0) * 2 + int(r.get("ma_score") or 0)

    def _key(r: Dict[str, Any]) -> Tuple[int, int]:
        return (_total(r), int(r.get("wyckoff_score") or 0))

    passed = [dict(r, total_score=_total(r)) for r in (cand.get("candidates") or [])]
    passed.sort(key=_key, reverse=True)
    core = passed[:3]                      # _v1.2: core_pool = passed[:top_n]
    if len(passed) > 3:                    # _v1.2: backup_pool = passed[top_n:]
        backup, kind = passed[3:], "达标溢出"
    elif len(core) < 3:                    # _v1.2: 核心不足 → 半达标补位
        half = [dict(g, total_score=_total(g)) for g in (cand.get("gate_failed") or [])
                if int(g.get("wyckoff_score") or 0) >= wy_min
                or int(g.get("ma_score") or 0) >= ma_min]
        half.sort(key=_key, reverse=True)
        backup, kind = half, ("半达标补位" if half else "无")
    else:
        backup, kind = [], "无"

    def _view(label: str, source: str, rule: str, trades: bool,
              items: List[Dict[str, Any]], **extra: Any) -> Dict[str, Any]:
        return {"label": label, "source": source, "rule": rule, "trades": trades,
                "count": len(items), "codes": [x["code"] for x in items],
                "items": items, **extra}

    live = truncate_live(passed)
    return {
        "date": d,
        "thresholds": th,
        "max_live_codes": live["max_live_codes"],
        "truncated": live["truncated"],
        "dropped_count": live["dropped_count"],
        "dropped_codes": live["dropped_codes"],
        "live_pool": _view(
            "实盘出池",
            "缠论实盘出池（逐票过闸 + 实盘出池上限截断）",
            (f"威科夫≥{wy_min} 且 均线≥{ma_min}；按「威科夫×2+均线」降序，"
             f"上限 {live['max_live_codes']}（0=不限）；参与 14:30 建单"),
            True, live["items"],
            max_live_codes=live["max_live_codes"], truncated=live["truncated"],
            dropped_count=live["dropped_count"], dropped_codes=live["dropped_codes"],
            pool_size=live["pool_size"]),
        "report_core": _view(
            "报告核心池", "三步法（缠论核心规则）",
            "双达标（威科夫≥2 且 均线≥5）＋ 核心池上限 3 只，按「威科夫×2＋均线」降序；仅观察、不建单",
            False, core),
        "report_backup": _view(
            "报告补充自选池", "三步法（缠论核心规则）",
            "达标溢出（超出核心池 3 只的部分）或核心池不足 3 只时的半达标补位"
            "（威科夫≥2 或 均线≥5）；不限量；仅观察、不建单",
            False, backup, kind=kind),
        "note": "报告两池仅观察、不建单；实盘只认实盘出池。三者由同一次信号计算得出；"
                "归档报告由独立进程生成，候选集可能不同，数字以本页同一次计算为准。",
        "candidates_error": cand.get("error"),
    }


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
            out[norm_code(r.code)] = {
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
                  seed: Optional[Dict[str, Dict[str, Any]]] = None,
                  errors_out: Optional[List[Dict[str, Any]]] = None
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
        # 逐 bar 序列的 14:30 格必须是**单根**结论：历史记录若来自 any_bar，
        # 其 entry_ok 是 10:00…14:30 的聚合值，这里改用同一条记录里的
        # bar_entry_ok（2026-12-02 起落盘），不把聚合结论画在 14:30 上。
        if bar == "14:30":
            for c, r in rows.items():
                if r.get("bar_entry_ok") is not None:
                    rows[c] = {**r, "entry_ok": bool(r.get("bar_entry_ok")),
                               "detail": r.get("bar_detail") or r.get("detail")}
        miss = [c for c in codes if c not in rows]
        if miss:
            try:
                # 逐根序列固定按「那一根本身」判，显式 last_bar（与配置无关）
                res = run_intraday(codes=miss, include_forming=False,
                                   as_of=day, bar=bar, expected_bar=bar,
                                   confirm_mode="last_bar")
                for r in res.get("rows") or []:
                    code = norm_code(r.get("code") or "")
                    rows[code], source[code] = r, "重算"
            except Exception as exc:  # noqa: BLE001
                # 单根重算失败（子进程崩溃/缓存缺根/通道被占）不再静默：吞掉后前端只会
                # 看到「无数据」，与「该根确实不成立」无法区分。错误往 errors_out 归集，
                # 由 intraday_review 透出到页面（errors_out 为 None = 调用方不要诊断）。
                if errors_out is not None:
                    errors_out.append({
                        "bar": bar, "day": day,
                        "codes": list(miss), "count": len(miss),
                        "error": f"{type(exc).__name__}: {exc}",
                    })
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


def intraday_review(day: str, mode: Optional[str] = None) -> Dict[str, Any]:
    """「盘中 30 分钟信号复核」：该日候选池在**次日 14:30 收线根**的判定结果。

    口径与实盘判定完全同一份代码：``run_intraday`` → vendored
    ``min30_entry_check`` / ``min30_state_check`` ＋ 同一 stale 闸（缺该日 14:30
    收线根即判 stale，不拿上一根顶替）＋ 同一量能影子口径。

    ``mode``（2026-12-04）＝**只读对照预览**：传 ``last_bar/any_bar/state_bar/
    alive_bar`` 时按该口径重算（忽略已落盘的判定记录，因为记录是当时全局口径下
    的结论），不写配置、不影响实盘；不传＝跟随全局（与实盘同源）。
    返回值里 ``confirm_mode_from`` 标明来源：``config``（跟随全局）或 ``preview``。

    数据来源优先级：**已有判定记录**（``state/intraday_judge/<date>.json``，
    由调度器每次边界落盘）→ 缺失时用 30 分钟缓存按同一判据重算；每行标
    ``source``（记录/重算）。建单与成交来自 ``chan_order_sheet``（事实记录）。
    """
    from .chan_engine_runner import valid_confirm_mode

    preview = valid_confirm_mode(mode)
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
        # 候选池溯源：这批候选是哪条链路、哪一天产出、是否在为「沿用留档/计时中」。
        # 复盘页只展示 rows，不展示来源时，看的人无法判断候选是否当日口径。
        "chain": cand.get("chain"),
        "chain_date": cand.get("chain_date") or d,
        "fallback": bool(cand.get("fallback")),
        "running": bool(cand.get("running")),
        "built_at": cand.get("built_at"),
        "chain_note": cand.get("chain_note"),
        "error": cand.get("error"),
        # 当日日线未更新到目标日（补数中断/TQ 通道被占）被排除的票：与「根数不足」
        # 分开展示，避免把"没补上"看成"次新股数据不足"。
        "daily_stale": cand.get("daily_stale") or [],
        # 显式数据下限：日线 <60 根不判买点，只列当日链路实际触及且被排除的票
        "data_limit": _data_limit_report(d, cand),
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
    base["confirm_mode_from"] = "preview" if preview else "config"
    try:
        from .chan_engine_runner import confirm_mode_cfg
        base["confirm_mode"] = preview or confirm_mode_cfg()
    except Exception:  # noqa: BLE001 配置读不到不影响复核
        base["confirm_mode"] = preview or "last_bar"
    codes = [c["code"] for c in base["candidates"]]
    # 对照预览时不能沿用已落盘记录：那是当时全局口径下的结论，口径不同不可比。
    recorded = {} if preview else load_judge_day(nxt)
    judged: Dict[str, Dict[str, Any]] = {}
    src: Dict[str, str] = {}
    for c in codes:
        if c in recorded:
            judged[c], src[c] = recorded[c], "记录"
    miss = [c for c in codes if c not in judged]
    if miss:
        try:
            # 复盘 14:30 重算与实盘同一口径：默认读当前全局配置（last_bar/any_bar/
            # state_bar/alive_bar），不因为 as_of 非空就静默退回 last_bar（2026-12-02）；
            # 传了 mode 则为只读对照预览（2026-12-04），同样走同一份判据代码。
            from .chan_engine_runner import confirm_mode_cfg
            _cm = preview or confirm_mode_cfg()
            base["confirm_mode"] = _cm
            res = run_intraday(codes=miss, include_forming=False, as_of=nxt,
                               expected_bar="14:30", confirm_mode=_cm)
            for r in res.get("rows") or []:
                code = norm_code(r.get("code") or "")
                judged[code], src[code] = r, ("预览重算" if preview else "重算")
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
            # 口径留痕（2026-12-04）：该行判定所用口径 + 状态/事件附加字段
            "confirm_mode": j.get("confirm_mode") or base.get("confirm_mode"),
            "golden_state": j.get("golden_state"),
            "just_crossed": j.get("just_crossed"),
            "end_state_ok": j.get("end_state_ok"),
            "hit_bars": j.get("hit_bars"),
            "checked_bars": j.get("checked_bars"),
            "ordered": bool(sh),
            "filled": bool(sh.get("filled_qty")),
            "order": sh or None,
            "blocked_at": _blocked_at(j, sh),
            "source": src.get(code, "无数据"),
        })
        base["rows"].append(c)
    # 次日逐 bar 判定序列（10:00 → 15:00；15:00 只留档、标 tradable=False）
    seq_errors: List[Dict[str, Any]] = []
    seq = _bar_sequence(nxt, codes, seed={"14:30": judged}, errors_out=seq_errors)
    for c in base["rows"]:
        c["sequence"] = seq.get(c["code"], [])
        c["first_signal_bar"] = next((b["bar"] for b in c["sequence"]
                                      if b["entry_ok"]), None)
    base["bar_closes"] = list(BAR_CLOSES)
    base["tradable_bars"] = sorted(TRADABLE_BARS)
    base["sources"] = sorted({r["source"] for r in base["rows"]})
    # 逐根重算失败：页面据此提示「哪几根没算出来」，而不是把失败当「该根不成立」
    base["sequence_errors"] = seq_errors
    base["sequence_error_bars"] = sorted({e["bar"] for e in seq_errors})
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
    """按日期读取复盘报告：先查结果库，未命中才读按日期归档的 markdown。

    2026-12-19 阶段 1+2：库按「日期 + 档位 + 口径 + 指纹」精确命中，三档
    结果并存；库不可用时完全回落原文件链路（单用户本地工具不允许因为一次
    库故障就让页面打不开）。
    """
    normalized = day.replace("-", "")
    if len(normalized) != 8 or not normalized.isdigit():
        return {"date": day, "markdown": None, "error": "日期格式应为 YYYYMMDD"}
    formatted = f"{normalized[:4]}-{normalized[4:6]}-{normalized[6:]}"
    try:
        from . import chan_review_store_service as store
        from core.db import SessionLocal
        db = SessionLocal()
        try:
            run = store.find_run(db, store.build_context(formatted, "replay"))
            if run and run.report_markdown:
                return store.as_review(run)
        finally:
            db.close()
    except Exception:  # noqa: BLE001 — 库不可用一律回落文件
        pass

    path = _reports_dir() / f"report_{normalized}.md"
    if not path.is_file():
        return {
            "date": day, "markdown": None,
            "error": "该日无归档报告；如缓存有当日 K 线，可点「重算该日」生成",
        }
    text = path.read_text(encoding="utf-8")
    result = {"date": day, "markdown": text, "source": "archive",
              # 报告里带「历史回放」标记即回放；否则为实时盘后复盘（2026-12-01 起区分）
              "mode": "replay" if "历史回放" in text else "realtime"}
    try:
        from . import chan_review_store_service as store
        from core.db import SessionLocal
        db = SessionLocal()
        try:
            other = store.latest_run(db, formatted)
            if other and other.entry_profile != store._load_config_snapshot()["entry_profile"]:
                result["note"] = (
                    "当前显示的是文件归档，可能属于其它档位；"
                    "请点「重算该日」生成当前档位结果")
        finally:
            db.close()
    except Exception:  # noqa: BLE001
        pass
    return result


def get_codes() -> List[str]:
    """从缓存文件名提取可用标的（格式 A_000001_day.json）。

    ``chan.universe.enabled=true`` 且 ``source=tq_full_market`` 时并入盘后重建的
    候选票池（``chan_universe_service.merged_codes``）；默认关闭时逐字不变。
    """
    codes = []
    try:
        from .chan_universe_service import stem_code
    except Exception:  # noqa: BLE001 — 极端情况下退回原解析
        stem_code = None
    for p in _cache_dir().glob("A_*_day.json"):
        parts = p.stem.split("_")
        if len(parts) < 2:
            continue
        codes.append(stem_code(p.stem) if stem_code else parts[1])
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
    pool_source = "explicit" if codes else "cache_files"
    selected = list(codes) if codes else get_codes()
    if not codes:
        # 主线口径下当日信号明细应覆盖全市场达标票，而不是冻结缓存池：
        # 有当日链路留档就直接用其 screened_pool（只读，不重跑），否则如实标 pool_source。
        try:
            from . import chan_caliber_service as caliber
            if caliber.mode() == "market_first" and asof == sh_today():
                run = caliber.last_run(asof) or {}
                pool = [norm_code(c) for c in (run.get("screened_pool") or [])]
                if run.get("ok") and pool:
                    selected, pool_source = pool, "tq_full_market"
                else:
                    pool_source = "cache_files(no_market_first_pool)"
        except Exception:  # noqa: BLE001 — 口径读不到仍按缓存池并如实标注
            pool_source = "cache_files"
    if not selected:
        return {"date": day, "rows": [], "coverage": coverage(), "cached": False,
                "pool_source": pool_source}

    started = time.perf_counter()
    # 结果库优先（2026-12-19 阶段 2）：同指纹算过就不再跑全市场子进程。
    # explicit codes 是按需子集，不能拿全量结果冒充，故只在全量请求时命中。
    # 当日（realtime）不命中：实盘 market_first 链路的 selected 来自当日全市场
    # screened_pool，与库里历史 rows 的票池可能不同，命中会返回不完整信号。
    # 当日仍走原磁盘缓存/子进程，实盘行为逐字不变。
    if not codes and asof != sh_today():
        try:
            from . import chan_review_store_service as store
            from core.db import SessionLocal
            db = SessionLocal()
            try:
                run = store.find_run(db, store.build_context(asof, "replay"))
                if run is not None:
                    rows = store.load_signal_rows(db, run.id)
                    if rows:
                        payload = store.as_signals(run, rows, pool_source)
                        have = {str(r.get("code") or "") for r in rows}
                        missing = [c for c in selected if c not in have]
                        payload["excluded_no_bar"] = {
                            "count": len(missing), "codes": missing}
                        payload["elapsed_ms"] = int(
                            (time.perf_counter() - started) * 1000)
                        return sanitize_json_floats(payload)
            finally:
                db.close()
        except Exception:  # noqa: BLE001 — 库不可用回落磁盘缓存/子进程
            pass
    signature = _cache_data_signature()
    key = _signals_cache_key(asof, selected)
    hit = _read_signals_cache(key, signature)
    if hit is not None:
        if not codes:
            _persist_signals_to_store(asof, hit.get("rows") or [])
        hit["cached"] = True
        hit["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
        # pool_source 是本次请求的口径标签，不能沿用缓存里写死的那份：
        # 同一批 codes 可能先被 explicit 调用写入、再被不带 codes 的请求命中，
        # 沿用旧标签会把缓存池/全市场池误报成 explicit（2026-12-02 实测）。
        hit["pool_source"] = pool_source
        have = {str(r.get("code") or "") for r in (hit.get("rows") or [])}
        missing = [c for c in selected if c not in have]
        hit["excluded_no_bar"] = {"count": len(missing), "codes": missing}
        return sanitize_json_floats(hit)

    with _SIGNALS_MEM_LOCK:
        lock = _SIGNALS_KEY_LOCKS.setdefault(key, threading.Lock())
    # 同 key 并发只算一次：第二个请求在这里等待，拿到第一个请求写好的缓存
    with lock:
        hit = _read_signals_cache(key, signature)
        computed = hit is None
        if hit is None:
            result = run_signals(selected, asof)
            hit = {"date": day, "rows": result.get("rows") or [], "coverage": coverage(),
                   "pool_source": pool_source}
            # 指纹用**计算结束之后**的：run_signals 会写周线/指数等缓存，用调用前的
            # 指纹落盘会让下一次读必然不一致 → 每次打开页面都全量重算（2026-12-02
            # 实测 394 只约 103 秒、历史日 200 秒以上，页面长期停在「对照计算中」）。
            _write_signals_cache(key, _cache_data_signature(), hit)
            # 同一次计算顺手写库：之后换档/重开页面都直接命中，不再跑子进程。
            if not codes:
                _persist_signals_to_store(asof, hit.get("rows") or [])
    payload = dict(hit)
    payload.setdefault("pool_source", pool_source)
    # 显式数据下限：池里有票但当日无 K 线（缓存未刷新/次新/长期停牌）不静默丢弃，
    # 逐票列出，前端与自检可按 excluded_no_bar 核对「池 - 行」的差额来源
    have = {str(r.get("code") or "") for r in (payload.get("rows") or [])}
    missing = [c for c in selected if c not in have]
    payload["excluded_no_bar"] = {"count": len(missing), "codes": missing}
    payload["cached"] = not computed
    payload["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
    # 响应序列化前最后一道净化：任何来源（缓存/子进程/后续拼装）的 NaN 都变 null。
    return sanitize_json_floats(payload)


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

    历史日期（PIT 固定）加进程内 LRU 缓存：报告表格里连续点「图」不必每次
    重跑子进程（2026-12-02）。当日（``day`` 为空或当天）不缓存，避免盘中陈旧。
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
    cache_key = (normalized, asof)
    if asof:
        cached = _chart_cache_get(cache_key)
        if cached is not None:
            return dict(cached)
    try:
        result = run_chart(normalized, asof=asof)
    except RuntimeError as exc:
        return {"code": normalized, "error": str(exc)[-400:]}
    if result.get("error"):
        return {"code": normalized, "error": result["error"]}
    payload = {"code": normalized, "asof": asof, "html": result.get("html")}
    if asof:
        _chart_cache_put(cache_key, payload)
    return payload


_CHART_CACHE: "OrderedDict[tuple, Dict[str, Any]]" = OrderedDict()
_CHART_CACHE_LOCK = threading.Lock()
_CHART_CACHE_MAX = 8


def _chart_cache_get(key: tuple) -> Optional[Dict[str, Any]]:
    with _CHART_CACHE_LOCK:
        if key not in _CHART_CACHE:
            return None
        _CHART_CACHE.move_to_end(key)
        return _CHART_CACHE[key]


def _chart_cache_put(key: tuple, value: Dict[str, Any]) -> None:
    with _CHART_CACHE_LOCK:
        _CHART_CACHE[key] = value
        _CHART_CACHE.move_to_end(key)
        while len(_CHART_CACHE) > _CHART_CACHE_MAX:
            _CHART_CACHE.popitem(last=False)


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


def rebuild_review(day: str,
                   postmarket: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """显式 PIT 重算（同步执行，长任务由路由层决定异步化）。

    缺口②收口（2026-11-27）：必须以**子进程**运行 vendored ``main.py reconcile``
    ——vendored 顶层包名 ``core`` 与平台 ``core`` 冲突，进程内 ``import main``
    必然解析到平台包而失败（chan_engine_runner 同款约束）。    子进程 cwd=vendored
    根目录、干净命名空间，与技能 CLI 逐字同路径。

    回放边界（2026-12-01）：当日盘后默认走实时模式（不传 ``--date``），让后版的
    「当日全市场选股」链路（双轨换手率/动态量能/20日均额）真正执行；只有历史日期
    才传 ``--date`` 进入回放（回放时 vendored 会禁用选股池，防未来函数）。

    报告 09/10 节（2026-12-02）：子进程读不到平台库，因此先在平台进程算好
    ``state/report_context_<YYYYMMDD>.json``，再通过 ``CHAN_REPORT_CONTEXT``
    传给子进程；``report_builder`` 只渲染。算不出来也写 ``ok=False`` 的上下文，
    报告显示「无法判定」，绝不退回静态「待检」。
    """
    normalized = day.replace("-", "")
    if len(normalized) != 8 or not normalized.isdigit():
        return {"date": day, "status": "failed", "error": "日期格式应为 YYYYMMDD"}
    root = Path(vendor_path())
    from .chan_engine_runner import SUBPROCESS_ENV
    from . import chan_report_judge_service as judge
    from .subproc import failure_message, vendor_command

    formatted = f"{normalized[:4]}-{normalized[4:6]}-{normalized[6:]}"
    realtime = (formatted == sh_today()
                and _realtime_today_enabled())
    mode = "realtime" if realtime else "replay"

    # 阶段 2（2026-12-19）：指纹未变则直接复用已算结果，跳过 reconcile 子进程。
    # 同一天三档口径各自独立指纹，互不覆盖；库不可用则完全走原链路。
    # 带 postmarket 的调用来自盘后调度：其报告 09/10 节依赖当次持仓/操作快照，
    # 每次内容不同且不在指纹里，必须真算，禁止短路（否则显示过期快照）。
    # 当日 realtime 同理（2026-12-21 P2）：报告 09/10 节依赖当次持仓/操作快照，
    # 而快照不在指纹内；同日重复点「重算该日」若命中库会返回旧持仓结论。
    # 因此 postmarket 非空 或 realtime 为真时都禁短路。
    started = time.perf_counter()
    store_ctx = None
    if postmarket is None and not realtime:
        try:
            from . import chan_review_store_service as store
            from core.db import SessionLocal
            store_ctx = store.build_context(formatted, mode)
            db = SessionLocal()
            try:
                hit = store.find_run(db, store_ctx)
                if hit and hit.report_markdown:
                    return {
                        "date": day, "status": "ok", "mode": mode,
                        "cached": True, "source": "db",
                        "elapsed_ms": int((time.perf_counter() - started) * 1000),
                        "stdout_tail": hit.stdout_tail or "",
                        "markdown": hit.report_markdown,
                    }
            finally:
                db.close()
        except Exception:  # noqa: BLE001 — 结果库不可用不影响原重算链路
            store_ctx = None

    # 平台侧判定上下文（DB 只在父进程可见）
    try:
        from core.db import SessionLocal
        db = SessionLocal()
        try:
            judge.build_and_write(db, formatted,
                                  in_postmarket=postmarket is not None,
                                  postmarket=postmarket)
        finally:
            db.close()
    except Exception as exc:  # noqa: BLE001 — 上下文失败不阻断报告生成
        judge.write_context(formatted, {
            "ok": False, "version": 1, "day": formatted,
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "error": f"平台判定上下文生成失败：{exc}",
            "rules": [], "sessions": [], "data_gaps": [],
        })

    argv = ["reconcile"] if realtime else ["reconcile", "--date", normalized]
    cmd = vendor_command(root, "main.py", argv)
    env = dict(SUBPROCESS_ENV)
    env["CHAN_REPORT_CONTEXT"] = str(judge.context_path(formatted))
    try:
        proc = subprocess.run(
            cmd,
            cwd=root, capture_output=True, text=True, timeout=900,
            env=env, encoding="utf-8", errors="replace",
        )
    except subprocess.TimeoutExpired:
        return {"date": day, "status": "failed", "mode": mode,
                "error": "reconcile 超时（>900s），请检查 vendored 缓存规模"}
    if proc.returncode != 0:
        return {"date": day, "status": "failed", "mode": mode,
                "error": failure_message("复盘报告重算（reconcile）", proc, cmd)}
    # 直接读子进程刚写的文件：不能走 get_review（它会先查库，可能命中
    # 上一次 replay 的旧指纹结果，把 realtime 重算的报告显示成旧报告）。
    report_path = _reports_dir() / f"report_{normalized}.md"
    markdown = report_path.read_text(encoding="utf-8") if report_path.is_file() else None
    result = {"date": day, "status": "ok", "mode": mode,
              "stdout_tail": (proc.stdout or "")[-500:], "markdown": markdown}
    # 写库只在父进程做（vendored 子进程读不到平台库）。失败不阻断重算返回。
    if store_ctx is not None:
        try:
            from . import chan_review_store_service as store
            context_text = None
            context_path = judge.context_path(formatted)
            if context_path.is_file():
                context_text = context_path.read_text(encoding="utf-8")
            db = SessionLocal()
            try:
                store.save_run(
                    db, store_ctx, report_markdown=markdown,
                    context_json=context_text,
                    elapsed_ms=int((time.perf_counter() - started) * 1000),
                    stdout_tail=result["stdout_tail"],
                )
            finally:
                db.close()
        except Exception:  # noqa: BLE001
            pass
    return result
