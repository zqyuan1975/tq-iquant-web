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
from typing import Any, Dict, List, Optional

from .adapter import chan_module, vendor_path, D
from .chan_engine_runner import run_signals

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
    digest = hashlib.sha1(",".join(sorted(codes)).encode("utf-8")).hexdigest()[:16]
    return f"{asof}_{digest}"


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


def list_dates() -> List[str]:
    """列出所有可查询日期（归档报告 + K 线缓存覆盖）。"""
    dates = set()
    for p in _reports_dir().glob("report_*.md"):
        stem = p.stem.replace("report_", "")
        if len(stem) == 8 and stem.isdigit():
            dates.add(f"{stem[:4]}-{stem[4:6]}-{stem[6:]}")
    # 缓存覆盖起点：从日线缓存里取每票首末日期
    for p in _cache_dir().glob("A_*_day.json"):
        try:
            payload = json.loads(p.read_text(encoding="utf-8"))
            rows = payload.get("rows") or []
            if not rows:
                continue
            first, last = rows[0].get("date"), rows[-1].get("date")
            for d in (first, last):
                if d and isinstance(d, str):
                    dates.add(str(d)[:10])
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(dates)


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
    return {
        "coverage_from": from_d,
        "mode": "full" if from_d and from_d <= "2024-01-01" else "restricted",
        "n_symbols": len(list(_cache_dir().glob("A_*_day.json"))),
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
    return {"date": day, "markdown": path.read_text(encoding="utf-8"), "source": "archive"}


def get_codes() -> List[str]:
    """从缓存文件名提取可用标的（格式 A_000001_day.json）。"""
    codes = []
    for p in _cache_dir().glob("A_*_day.json"):
        parts = p.stem.split("_")
        if len(parts) >= 2:
            codes.append(parts[1])
    return sorted(set(codes))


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


def rebuild_review(day: str) -> Dict[str, Any]:
    """显式 PIT 重算（同步执行，长任务由路由层决定异步化）。

    缺口②收口（2026-11-27）：必须以**子进程**运行 vendored ``main.py reconcile``
    ——vendored 顶层包名 ``core`` 与平台 ``core`` 冲突，进程内 ``import main``
    必然解析到平台包而失败（chan_engine_runner 同款约束）。    子进程 cwd=vendored
    根目录、干净命名空间，与技能 CLI 逐字同路径。
    """
    normalized = day.replace("-", "")
    if len(normalized) != 8 or not normalized.isdigit():
        return {"date": day, "status": "failed", "error": "日期格式应为 YYYYMMDD"}
    root = Path(vendor_path())
    from .chan_engine_runner import SUBPROCESS_ENV
    from .subproc import failure_message, vendor_command

    cmd = vendor_command(root, "main.py", ["reconcile", "--date", normalized])
    try:
        proc = subprocess.run(
            cmd,
            cwd=root, capture_output=True, text=True, timeout=900,
            env=SUBPROCESS_ENV, encoding="utf-8", errors="replace",
        )
    except subprocess.TimeoutExpired:
        return {"date": day, "status": "failed",
                "error": "reconcile 超时（>900s），请检查 vendored 缓存规模"}
    if proc.returncode != 0:
        return {"date": day, "status": "failed",
                "error": failure_message("复盘报告重算（reconcile）", proc, cmd)}
    return {"date": day, "status": "ok",
            "stdout_tail": (proc.stdout or "")[-500:],
            "markdown": (get_review(day) or {}).get("markdown")}
