"""缠论投研只读服务：复盘归档 / 信号明细 / 纪律参数。

所有数值来自 vendored 单一事实源；历史查询必须 PIT 截断（set_asof_date），
禁止用后续数据倒推。数据缺失时明确返回不可得，不插值。
"""
from __future__ import annotations

import json
import os
import subprocess
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .adapter import chan_module, vendor_path, D
from .chan_engine_runner import run_signals

# 三步法闸判定缓存（命令单层，(code, trade_date) → 结论；进程内复用防重复子进程）
_GATE_CACHE: Dict[tuple, Dict[str, Any]] = {}


def three_step_gate(code: str, trade_date: str) -> Dict[str, Any]:
    """命令单层三步法闸（OPEN/ADD 强制）：威科夫评分 ≥2 且均线评分可操作（≥5）。

    服务端按当日缓存复算（PIT 截断到 trade_date），**不采信调用方传值**——
    让「威科夫定真假」从建议变成闸。阈值语义出处（非平台自创数字）：
      - 威科夫 ≥2：vendored ``strategy/three_step.py`` 评分卡「四项 ≥2 通过」
      - 均线 ≥5：vendored ``core/indicators.py`` calc_ma_score「≥5 可操作」
    判据计算复用 run_signals 子进程（与信号明细/核心备选同标准）。
    """
    key = (str(code).zfill(6), str(trade_date)[:10])
    hit = _GATE_CACHE.get(key)
    if hit is not None:
        return dict(hit)
    try:
        result = run_signals([key[0]], key[1].replace("-", ""))
    except Exception as exc:  # noqa: BLE001
        out = {"ok": False, "error": f"三步法闸判据计算失败：{exc}",
               "code": key[0], "trade_date": key[1]}
        _GATE_CACHE[key] = out
        return dict(out)
    rows = result.get("rows") or []
    if not rows:
        out = {"ok": False, "code": key[0], "trade_date": key[1],
               "error": f"{key[0]} 在 {key[1]} 无缓存判据（请先同步最新K线）"}
        _GATE_CACHE[key] = out
        return dict(out)
    row = rows[0]
    wy = int(row.get("wyckoff_score") or 0)
    ma = int(row.get("ma_score") or 0)
    ok = wy >= 2 and ma >= 5
    out = {
        "ok": ok, "code": key[0], "trade_date": key[1],
        "wyckoff_score": wy, "ma_score": ma,
        "buy_action": row.get("buy_action"), "buy_signal": row.get("buy_signal"),
        "error": None if ok else (
            f"三步法闸未通过：威科夫 {wy}/4（须≥2）、均线评分 {ma}（须≥5 可操作）——"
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
        return {"date": day, "rows": [], "coverage": coverage()}

    result = run_signals(selected, asof)
    return {"date": day, "rows": result.get("rows") or [], "coverage": coverage()}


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
    from .subproc import python_command

    try:
        proc = subprocess.run(
            python_command(["main.py", "reconcile", "--date", normalized]),
            cwd=root, capture_output=True, text=True, timeout=900,
            env=SUBPROCESS_ENV, encoding="utf-8", errors="replace",
        )
    except subprocess.TimeoutExpired:
        return {"date": day, "status": "failed",
                "error": "reconcile 超时（>900s），请检查 vendored 缓存规模"}
    if proc.returncode != 0:
        raw = (proc.stderr or proc.stdout or "").strip()
        tail = raw[-800:]
        if len(raw) > 800:
            tail = "…" + tail
        return {"date": day, "status": "failed",
                "error": f"reconcile 退出码 {proc.returncode}: {tail}"}
    return {"date": day, "status": "ok",
            "stdout_tail": (proc.stdout or "")[-500:],
            "markdown": (get_review(day) or {}).get("markdown")}
