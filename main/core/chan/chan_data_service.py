"""缠论数据连接层（缺口①收口，2026-11-27）——平台 TDX 是唯一取数通道。

红线：本模块取数一律走平台 TQ SDK（``TQData.get_history_raw``，内部自带
``get_tdx_lock`` + 实盘优先闸 + 锚定 ``config.yaml tdx_path``）。**禁止**使用
vendored 工具的 ``127.0.0.1:17709`` HTTP 端口路径：该端口由各通达信实例的
tqcenter 插件按启动顺序动态分配（2026-11-27 实证 D:\\zd_zyb=17709、
D:\\iTendx=17711），C:\\专业版 等其它通达信先启动会抢占端口导致静默改源。

第二条红线：**只用本地通达信客户端自带的免费 tqcenter SDK**（随 ``tdx_path``
的 PYPlugins/sys 加载），**禁止接入收费版通达信数据 API**（平台 main/core 与
vendored 包内均零引用，测试断言守住该状态）。

缓存写入口径与 vendored ``tools/incremental_update.py`` 完全一致（2026-11-24
真机验证）：
  - TQ Volume 股 ÷ 100 → 缓存 手；TQ Amount 万元 × 10000 → 缓存 元；
  - 只追加 ``date > 缓存末日期`` 的行（增量合并，绝不全量覆盖）；
  - ``pct_change`` 对合并后全序列重算；
  - 落盘前四项校验（行数 ≥60 / 末行 = 目标 / 无重复 / 无乱序 / 近 60 行不跨年），
    校验失败不落盘（与 cache_guard 同口径，文件保持旧内容）。
  - 写入用「临时文件 + os.replace」原子替换，避免子进程（run_signals 等）
    读到半截 JSON。

取数口径：不复权原始价（``dividend_type="none"``，与平台默认一致），停牌
carry-forward 行照实落缓存（与既有 vendored 缓存约定一致，2026-11-26 平安
银行停牌行实证）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

from core.tq.data import TQData
from core.tq.gate import TdxTaskBlocked, TDXLockTimeout
from core.tq.utils import TDXConnectionError

from .adapter import vendor_path


def _cache_dir() -> Path:
    return Path(vendor_path()) / "state" / "data_cache"


def expected_latest_trading_day(now=None) -> date:
    """应已落定完整日线的最近交易日（与市场门控状态卡同口径）。"""
    from core.services.market_gate_service import expected_latest_trading_day as _exp
    return _exp(now)


def cached_codes() -> List[str]:
    """已缓存日线的 A 股代码（A_<code>_day.json）。"""
    codes = set()
    for p in _cache_dir().glob("A_*_day.json"):
        parts = p.stem.split("_")
        if len(parts) >= 2:
            codes.add(parts[1])
    return sorted(codes)


def _suffix_of(code: str) -> str:
    """A股代码 → TQ 符号（与 vendored suffix_of 同规则；已带后缀原样返回）。"""
    s = str(code).strip()
    if "." in s:
        return s
    c = s.zfill(6)
    if c[0] in ("6", "9") or c.startswith("68"):
        return c + ".SH"
    if c[0] in ("0", "2", "3"):
        return c + ".SZ"
    if c[0] in ("4", "8"):
        return c + ".BJ"
    return c + ".SH"


def _load_rows(code: str, market: str) -> List[dict]:
    path = _cache_dir() / f"{market}_{str(code).zfill(6)}_day.json"
    if not path.is_file():
        return []
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("rows") or []
    except (OSError, ValueError, KeyError, TypeError):
        return []


def _validate_rows(code: str, rows: List[dict], target: str) -> List[str]:
    """cache_guard 等价校验（落盘前内存行直检）。"""
    problems: List[str] = []
    if len(rows) < 60:
        problems.append(f"行数 {len(rows)} < 60")
    if not rows:
        return problems or ["空数据"]
    dates = [r["date"] for r in rows]
    if dates[-1] != target:
        problems.append(f"末行 {dates[-1]} ≠ 目标 {target}")
    if len(set(dates)) != len(dates):
        problems.append("存在重复日期")
    if dates != sorted(dates):
        problems.append("日期乱序")
    years = {d[:4] for d in dates[-60:]}
    if len(years) > 1:
        problems.append(f"近60行跨年 {sorted(years)}")
    return problems


def _recompute_pct(rows: List[dict]) -> List[dict]:
    prev = None
    for r in rows:
        try:
            r["pct_change"] = (None if prev is None
                               else round((float(r["close"]) / prev - 1) * 100.0, 6))
        except (TypeError, ValueError, ZeroDivisionError):
            r["pct_change"] = None
        prev = float(r["close"]) if r.get("close") else None
    return rows


def _write_cache_json(path: Path, payload: Dict[str, Any]) -> None:
    """原子写入（临时文件 + os.replace），子进程读侧不会看到半截 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def refresh(codes: Optional[List[str]] = None, count: int = 15,
            full: bool = False) -> Dict[str, Any]:
    """从平台 TDX（D:\\zd_zyb）增量更新 vendored 日线缓存。

    codes=None 时默认覆盖「全部已缓存 A 股 + 上证指数」；显式传 codes 只更新
    指定标的。``full=True``（或缓存不足 60 行）按 400 根重建，否则按 ``count``
    根增量。TQ 通道闸/超时/断连返回结构化原因码，不抛裸异常。
    """
    scope: List[tuple] = []          # (code, market, symbol)
    if codes:
        for c in codes:
            scope.append((str(c).zfill(6), "A", _suffix_of(c)))
    else:
        for c in cached_codes():
            scope.append((c, "A", _suffix_of(c)))
        scope.append(("000001", "INDEX", "000001.SH"))
    if not scope:
        return {"ok": False, "reason_code": "no_cache",
                "message": "vendored 缓存为空且未指定 codes；请先传入要补数的代码",
                "results": []}

    # 一次批量取数（TQData 内部按 p2_chunk_size 分片持闸，实盘优先可插队）
    symbols = list(dict.fromkeys(sym for _, _, sym in scope))
    by_symbol: Dict[str, Dict[str, Any]] = {}
    try:
        raw = TQData().get_history_raw(
            stocks=symbols, periods=["1d"], start="", end="",
            dividend_type="none", count=400 if full else max(int(count), 15),
        )
    except TdxTaskBlocked as exc:
        return {"ok": False, "reason_code": "gate_blocked",
                "message": f"TQ 通道闸拒绝（实盘优先时段）：{exc}", "results": []}
    except TDXLockTimeout as exc:
        return {"ok": False, "reason_code": "timeout",
                "message": f"等待 TQ 通道锁超时：{exc}", "results": []}
    except TDXConnectionError as exc:
        return {"ok": False, "reason_code": "channel_unavailable",
                "message": f"TQ 通道不可用：{exc}", "results": []}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason_code": "fetch_error",
                "message": f"TQ 取数异常：{exc}", "results": []}

    frames = (raw or {}).get("1d") or {}
    for sym in symbols:
        fields = {}
        for name in ("Open", "High", "Low", "Close", "Volume", "Amount"):
            col = frames.get(name)
            if col is not None and sym in getattr(col, "columns", []):
                fields[name] = col[sym]
        if "Close" in fields and len(getattr(fields["Close"], "index", [])):
            by_symbol[sym] = fields

    results = []
    n_ok = 0
    for code, market, sym in scope:
        if sym not in by_symbol:
            results.append({"code": code, "market": market, "ok": False,
                            "msg": "TQ 返回空", "added": 0})
            continue
        old = _load_rows(code, market)
        last_date = old[-1]["date"] if old else None
        need_full = full or len(old) < 60 or not old

        f = by_symbol[sym]
        idx = [d.strftime("%Y-%m-%d") for d in f["Close"].index]
        incoming: List[dict] = []
        for i, d in enumerate(idx):
            try:
                close = float(f["Close"].iloc[i])
                if close <= 0:
                    continue
                incoming.append({
                    "date": d, "second": 0,
                    "open": round(float(f["Open"].iloc[i]), 3),
                    "high": round(float(f["High"].iloc[i]), 3),
                    "low": round(float(f["Low"].iloc[i]), 3),
                    "close": round(close, 3),
                    "volume": round(float(f["Volume"].iloc[i]) / 100.0, 2),
                    "amount": round(float(f["Amount"].iloc[i]) * 10000.0, 2),
                })
            except (TypeError, ValueError, IndexError, KeyError):
                continue
        if not incoming:
            results.append({"code": code, "market": market, "ok": False,
                            "msg": "TQ 返回空", "added": 0})
            continue

        if need_full:
            merged, action = list(incoming), "全量重建"
        else:
            fresh = [r for r in incoming if r["date"] > (last_date or "")]
            if not fresh:
                results.append({"code": code, "market": market, "ok": True,
                                "msg": f"已是最新({last_date})，零拉取",
                                "added": 0})
                n_ok += 1
                continue
            by_date = {r["date"]: r for r in old}
            for r in fresh:
                by_date[r["date"]] = r
            merged = [by_date[d] for d in sorted(by_date)]
            action = f"增量+{len(fresh)}"

        merged = _recompute_pct(merged)
        target = merged[-1]["date"]
        problems = _validate_rows(code, merged, target)
        if problems:
            results.append({"code": code, "market": market, "ok": False,
                            "msg": f"校验失败未落盘: {'; '.join(problems)}",
                            "added": 0})
            continue

        payload = {
            "code": code, "period": "day", "market": market,
            "saved_at": pd.Timestamp.now().isoformat(),
            "rows": merged,
        }
        _write_cache_json(_cache_dir() / f"{market}_{code}_day.json", payload)
        results.append({"code": code, "market": market, "ok": True,
                        "msg": f"{action} → {len(merged)}根, 末{target}",
                        "added": len(merged) - len(old)})
        n_ok += 1

    return {"ok": n_ok == len(scope) and n_ok > 0, "reason_code": None,
            "message": f"完成 {n_ok}/{len(scope)}",
            "results": results}


def health() -> Dict[str, Any]:
    """缓存健康闸：cache_guard 校验 + 数据新鲜度（相对应落定交易日）。

    复用 vendored ``cache_guard.py`` 子进程（四项硬约束：行数 ≥60 / 末行日期 /
    无重复乱序 / 近 60 行不跨年），不复制其判据。
    """
    root = Path(vendor_path())
    expected = expected_latest_trading_day()
    last_dates: List[str] = []
    n_files = 0
    for p in _cache_dir().glob("*_day.json"):
        rows = _load_rows(p.stem.split("_")[1] if p.stem.startswith("A_") else "000001",
                          p.stem.split("_")[0])
        if rows:
            last_dates.append(rows[-1]["date"])
            n_files += 1
    target = max(last_dates) if last_dates else None
    if target is None:
        return {"ok": False, "reason_code": "no_cache",
                "message": "vendored 缓存为空：请先调用 POST /api/chan/data/refresh 补数",
                "target_date": None, "expected_date": expected.isoformat(),
                "stale": True, "stale_days": None, "n_files": 0,
                "guard_ok": False, "guard_output": ""}

    try:
        from .chan_engine_runner import SUBPROCESS_ENV

        proc = subprocess.run(
            [sys.executable, "cache_guard.py", target],
            cwd=root, capture_output=True, text=True, timeout=120,
            env=SUBPROCESS_ENV, encoding="utf-8", errors="replace",
        )
        guard_ok = proc.returncode == 0
        guard_output = (proc.stdout or "")[-2000:]
        if proc.returncode != 0:
            guard_output += (proc.stderr or "")[-1000:]
    except (OSError, subprocess.SubprocessError) as exc:
        guard_ok = False
        guard_output = f"cache_guard 执行失败: {exc}"

    from core.engine.market_rules import trading_days_between
    stale_days = trading_days_between(date.fromisoformat(target), expected)
    if expected <= date.fromisoformat(target):
        stale_days = 0
    stale = stale_days >= 1
    return {
        "ok": bool(guard_ok and not stale),
        "reason_code": None if (guard_ok and not stale) else (
            "stale" if stale else "guard_failed"),
        "message": ("缓存健康" if guard_ok and not stale else
                    f"缓存{'陈旧' if stale else '校验未过'}（截至 {target}，"
                    f"应落定 {expected.isoformat()}）"),
        "target_date": target,
        "expected_date": expected.isoformat(),
        "stale": stale,
        "stale_days": stale_days,
        "n_files": n_files,
        "guard_ok": guard_ok,
        "guard_output": guard_output,
    }
