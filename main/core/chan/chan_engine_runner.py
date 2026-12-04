"""在独立子进程中运行 vendored 回测引擎。

为什么不直接 import：vendored 使用顶层包名 ``core`` / ``data`` / ``strategy``，
与平台 ``core`` 包同名。平台进程一旦加载 ``core.chan``，sys.modules 中 ``core``
已固定为平台包，vendored 的 ``from core.indicators import ...`` 必然解析失败。
子进程以 vendored 根目录为 cwd、干净 sys.path 启动，彻底隔离命名空间。

纪律数值仍来自 vendored FROZEN_V12（单一事实源），本模块不含任何纪律数字。
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from .adapter import vendor_path
from .subproc import failure_message, inline_script, vendor_command

logger = logging.getLogger("core.chan.engine_runner")

# Windows 控制台默认 GBK，vendored CLI（main.py / cache_guard.py）会打印 emoji
# 与中文——子进程不强制 UTF-8 就会在任何判据运行前死于 UnicodeEncodeError
#（2026-11-27 实证：reconcile 在首个 print 即崩）。所有 chan 子进程统一用此环境。
# 线程数必须钉死为 1：OpenBLAS/OpenMP 默认按 CPU 核数开线程，多个 vendored
# 子进程并发时提交内存陡增，Windows 会以 0xC000012D（STATUS_COMMITMENT_LIMIT）
# 直接退出（2026-12-02 实机：错误信息里带 OpenBLAS 内存分配失败）。
SUBPROCESS_ENV = {
    **os.environ,
    "PYTHONIOENCODING": "utf-8",
    "PYTHONUTF8": "1",
    "OPENBLAS_NUM_THREADS": "1",
    "OMP_NUM_THREADS": "1",
    "MKL_NUM_THREADS": "1",
    "NUMEXPR_NUM_THREADS": "1",
}

#: 0xC000012D（STATUS_COMMITMENT_LIMIT）在 Windows 上可能以无符号/有符号两种形式出现
_RETRYABLE_EXIT_CODES = {3221225773, -1073741523}
_VENDOR_MAX_RETRIES = 2                 # 有上限：最多重试 2 次
_VENDOR_RETRY_BACKOFF_S = 0.5           # 短退避：0.5s、1.0s
_VENDOR_RETRY_MIN_MEMORY = 256 * 1024 * 1024


def _available_memory_bytes() -> Optional[int]:
    """当前可用内存（字节）：取物理内存与提交余量的较小者；读不到返回 None。"""
    try:
        if os.name == "nt":
            import ctypes

            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = _MemoryStatusEx()
            status.dwLength = ctypes.sizeof(status)
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return None
            values = [int(status.ullAvailPhys), int(status.ullAvailPageFile)]
            values = [v for v in values if v > 0]
            return min(values) if values else None
        return int(os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE"))
    except Exception:  # noqa: BLE001 — 读不到内存不影响原有失败路径
        return None


def _is_openblas_oom(proc) -> bool:
    """子进程输出是否指向 OpenBLAS/系统内存分配失败。"""
    text = f"{getattr(proc, 'stderr', '')}\n{getattr(proc, 'stdout', '')}".lower()
    if "openblas" in text:
        return any(k in text for k in ("memory", "alloc", "out of memory"))
    return any(k in text for k in ("memory allocation failed", "out of memory",
                                   "unable to allocate", "cannot allocate memory"))


def _is_retryable_failure(proc) -> bool:
    return (getattr(proc, "returncode", None) in _RETRYABLE_EXIT_CODES
            or _is_openblas_oom(proc))


def _log_vendor_failure(label: str, proc, cmd: Optional[List[str]]) -> None:
    """失败留痕：label + 退出码 + 命令前 4 段（不带完整临时路径/长参数）。"""
    logger.warning(
        "vendored %s 失败：退出码=%s，命令前 4 段=%s",
        label, getattr(proc, "returncode", "?"),
        " ".join(str(c) for c in (cmd or [])[:4]) or "（无）",
    )


def _run_vendor(label: str, code: str, argv: List[str], cwd: str,
                timeout: float) -> None:
    """以「临时脚本 + argv」执行一段 vendored 内联代码，失败抛可读异常。

    2026-12-01：封装态下 ``python_command(["-c", code, …])`` 会拼成
    ``tq-iquant.exe --py-subproc -c …``，而 Nuitka 的 self-execution 保护在进入
    我们的 Python 代码之前就拦下 ``-c`` 并 exit 2（``--py-subproc`` 没机会执行）。
    因此内联代码必须先落成临时 ``.py`` 文件，再以脚本路径 + argv 传入；参数语义
    不变（脚本内仍按 ``sys.argv[1:]`` 取值）。

    可重试失败（0xC000012D / OpenBLAS 内存分配失败）做有上限的短退避重试，
    重试前先看可用内存，避免在内存已经耗尽时把失败拖成更长的页面等待。
    """
    with inline_script(code) as script:
        cmd = vendor_command(cwd, script, argv)
        attempt = 0
        while True:
            proc = subprocess.run(
                cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout,
                env=SUBPROCESS_ENV, encoding="utf-8", errors="replace",
            )
            if proc.returncode == 0:
                return
            _log_vendor_failure(label, proc, cmd)
            if not _is_retryable_failure(proc) or attempt >= _VENDOR_MAX_RETRIES:
                raise RuntimeError(failure_message(label, proc, cmd))
            available = _available_memory_bytes()
            if available is not None and available < _VENDOR_RETRY_MIN_MEMORY:
                logger.warning(
                    "vendored %s 失败可重试，但可用内存仅 %.0f MB（阈值 %.0f MB），"
                    "不再重试", label, available / 1024 / 1024,
                    _VENDOR_RETRY_MIN_MEMORY / 1024 / 1024)
                raise RuntimeError(failure_message(label, proc, cmd))
            attempt += 1
            delay = _VENDOR_RETRY_BACKOFF_S * attempt
            logger.warning("vendored %s 可重试失败，%.1fs 后进行第 %s/%s 次重试",
                           label, delay, attempt, _VENDOR_MAX_RETRIES)
            time.sleep(delay)

_SIGNAL_RUNNER = """\
import json, math, numbers, os, sys
root = sys.argv[1]
inp = sys.argv[2]
os.chdir(root)
sys.path.insert(0, root)
cfg = json.load(open(inp, encoding="utf-8"))


def _clean(value):
    \"\"\"递归把非有限浮点（NaN/±Inf）净化为 None：NaN 进 JSON 会让 FastAPI
    序列化整页 500（2026-12-02：chg_60_pct 因日线缓存 close=NaN 变成 NaN）。\"\"\"
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, numbers.Real):
        try:
            num = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return num if math.isfinite(num) else None
    return value


def _chg_60_pct(closes):
    \"\"\"60 日涨幅：前 61 根收盘必须全部是有限正数，否则留空（不输出 NaN）。\"\"\"
    if len(closes) < 61:
        return None
    try:
        window = [float(v) for v in closes[-61:]]
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) and v > 0 for v in window):
        return None
    return round((window[-1] / window[0] - 1) * 100, 2)


from data.tdx_client import (set_asof_date, load_kline_cache, market_name_of,
                             ensure_week_from_day)
from core.indicators import calc_ma_score

# 个股真实名称来自 TQ 股票列表缓存（state/name_map.json 的 names 段）；
# market_name_of 只返回板块标签（主板/创业板/科创板），不能当个股名用。
try:
    import json as _json
    _NAME_MAP = (_json.load(open(os.path.join(root, "state", "name_map.json"),
                                  encoding="utf-8")) or {}).get("names") or {}
except Exception:
    _NAME_MAP = {}

def _stock_name(code):
    return _NAME_MAP.get(str(code).zfill(6)) or market_name_of(code)

from core.wyckoff import spring_signal, st_signal, effort_result, sos_signal
from strategy.buy_points import analyze_buy_signals

# 妖股判据的「展示用数值」（2026-12-01）：判定只认 demon_flags_of_frame 的命中结果，
# 这里额外算出的计数/幅度/涨幅/乖离仅用于页面列展示，不参与任何闸门与出池。
# 阈值同样取自 vendored config（不新增常量）；import 失败时降级为不展示，绝不影响信号。
try:
    import pandas as _pd
    from strategy.screening import demon_flags_of_frame as _demon_flags
    from strategy.screening import _screening_cfg as _screen_cfg
except Exception:
    _pd = None
    _demon_flags = None
    _screen_cfg = None

def num(x):
    try:
        return float(x) if x is not None else None
    except (TypeError, ValueError):
        return None

def _struct_low(df, btype, cur):
    \"\"\"买点结构低点（近端结构位）：与 vendored buy_points 的 clamp 入参同源。

    二买取最近向下笔低点×0.995、类二买取中枢上沿×0.99、一买取入场价−5%（与
    vendored 三处 `_clip_stop` 的结构位完全同口径）。仅供持仓端「结构低点破位」
    止损使用；取不到时返回 (None, 原因)，绝不填 0 冒充。
    \"\"\"
    try:
        from core.chan import find_bi, find_zhongshu
        bis = find_bi(df)
        downs = [b for b in bis if b.get("type") == "down"]
        t = str(btype or "")
        if "类二买" in t:
            zs = find_zhongshu(bis)
            if zs and float(zs[-1].get("zg") or 0) > 0:
                return round(float(zs[-1]["zg"]) * 0.99, 4), "zhongshu_zg*0.99"
            return None, "类二买无中枢上沿（结构低点不可得）"
        if "一买" in t:
            if cur and float(cur) > 0:
                return round(float(cur) * 0.95, 4), "entry*-5%(一买结构代理)"
            return None, "一买入场价缺失"
        if downs and float(downs[-1].get("low") or 0) > 0:
            return round(float(downs[-1]["low"]) * 0.995, 4), "down_bi_low*0.995"
        return None, "无向下笔（结构低点不可得）"
    except Exception as exc:   # noqa: BLE001 结构低点算不出不影响信号本身
        return None, "结构低点计算失败：%s" % exc

# 周线数据（优先周线缓存，缺失则由日线重采样）：入场「周线↑」必要条件用。
def _week_of(code):
    try:
        dfw = load_kline_cache(code, "week")
        if dfw is None or len(dfw) < 15:
            dfw = ensure_week_from_day(code)
        return dfw
    except Exception:
        return None

set_asof_date(cfg.get("asof"))
rows = []
for code in cfg["codes"]:
    try:
        df = load_kline_cache(code, "day")
        if df is None or len(df) < 30:
            continue
        buy = analyze_buy_signals(df, _week_of(code), None,
                                  cfg.get("entry_gates")) or {}
        rec = buy.get("recommendation") or {}
        sp = bool(spring_signal(df).get("detected"))
        st = bool(st_signal(df).get("detected"))
        er = bool(effort_result(df).get("accumulate"))
        sos = bool(sos_signal(df).get("detected"))
        score = sum([sp, st, er, sos])
        ma = calc_ma_score(df["close"]) or {}
        last = df.iloc[-1]
        # 妖股判据：命中结论走 vendored 同一函数（同一份 config、同一段已 PIT 截断的 df），
        # 数值列只做展示。口径为不复权（日线缓存 dividend_type=none）。
        flags, lu_cnt, amp20, chg60, bias20 = [], 0, None, None, None
        if _demon_flags is not None:
            try:
                flags = list(_demon_flags(code, df) or [])
                _p = ((_screen_cfg() or {}).get("risk_filter") or {}).get("妖股判据") or {}
                _lu = float(_p.get("双创涨停幅度", 0.198)
                            if market_name_of(code) in ("创业板", "科创板")
                            else _p.get("主板涨停幅度", 0.098))
                _c = _pd.to_numeric(df["close"], errors="coerce")
                _pcts = _c.pct_change().tail(20).dropna()
                lu_cnt = int((_pcts >= _lu * 0.97).sum())
                _h = _pd.to_numeric(df["high"], errors="coerce")
                _l = _pd.to_numeric(df["low"], errors="coerce")
                if len(_l) >= 20:
                    _lo = float(_l.tail(20).min())
                    if _lo > 0:
                        amp20 = round((float(_h.tail(20).max()) - _lo) / _lo * 100, 2)
                if len(_c) >= 61:
                    chg60 = _chg_60_pct(_c.tail(61).tolist())
                if len(_c) >= 20:
                    _ma20 = float(_c.tail(20).mean())
                    if _ma20 > 0:
                        bias20 = round((float(_c.iloc[-1]) / _ma20 - 1) * 100, 2)
            except Exception:
                flags, lu_cnt, amp20, chg60, bias20 = [], 0, None, None, None
        _cur = num(last.get("close")) or 0.0
        _bl, _bl_src = _struct_low(df, rec.get("type"), _cur)
        rows.append({
            "code": code,
            "name": _stock_name(code),
            "date": str(last.get("date", ""))[:10],
            "close": num(last.get("close")),
            "volume": num(last.get("volume")),
            "ma_score": num(ma.get("score")),
            "ma_level": ma.get("level"),
            "wyckoff_score": score,
            "wyckoff_passed": score >= 2,
            "wyckoff_detail": {"spring": sp, "st": st, "effort": er, "sos": sos},
            "buy_action": rec.get("action"),
            "buy_signal": rec.get("type"),
            "entry_price": num(rec.get("entry_price")),
            "stop_loss": num(rec.get("stop_loss")),
            "position_pct": num(rec.get("position_pct")),
            "atr_pct": num(rec.get("atr_pct")),
            "buy_reason": rec.get("reason"),
            # 结构低点（持仓端「结构低点破位」止损的唯一输入）：取不到时明确原因
            "buy_low": _bl,
            "buy_low_source": _bl_src,
            # 文档缺口（2026-12-02）：周线↑ / 成交额 / 结构目标位 + R 门槛
            "week_trend_up": bool(((rec.get("entry_gates") or {}).get("week") or {}).get("ok")),
            "week_trend_detail": ((rec.get("entry_gates") or {}).get("week") or {}).get("detail"),
            "amount": num(last.get("amount")),
            # 市场宽度（文档五）：个股是否站上 MA20，用于按当日全样本算宽度
            "above_ma20": (None if _pd is None or len(df) < 20 else
                           (float(last.get("close") or 0)
                            > float(_pd.to_numeric(df["close"], errors="coerce")
                                    .tail(20).mean()))),
            "entry_gates": rec.get("entry_gates"),
            # 口径留痕：本次判定所用档位 + 被档位关掉、只算不拦的闸
            "entry_profile": cfg.get("entry_profile"),
            "entry_gates_skipped": rec.get("entry_gates_skipped"),
            "target1": rec.get("target1"), "target2": rec.get("target2"),
            "r1": rec.get("r1"), "r2": rec.get("r2"),
            "target_source": rec.get("target_source"),
            "target_invalid_below": rec.get("target_invalid_below"),
            # 妖股判据展示列（不复权口径）：仅展示，不参与三步法闸/出池/下单
            "limit_up_count_20": lu_cnt,
            "amplitude_20_pct": amp20,
            "chg_60_pct": chg60,
            "ma20_bias_pct": bias20,
            "demon_flags": flags,
        })
    except Exception:
        continue
set_asof_date(None)
# 输出前统一净化：NaN/Inf 一律变 null，且禁用 allow_nan，保证落盘 JSON 合法。
rows = [_clean(r) for r in rows]
json.dump({"rows": rows}, open(cfg["out"], "w", encoding="utf-8"),
          ensure_ascii=False, default=str, allow_nan=False)
"""


_DISCIPLINE_RUNNER = """\
import json, os, sys, re
root = sys.argv[1]
inp = sys.argv[2]
os.chdir(root)
sys.path.insert(0, root)
cfg = json.load(open(inp, encoding="utf-8"))

import pandas as pd
import strategy.risk as _risk
from strategy.discipline_config import D, IRON_RULES
from data.tdx_client import load_kline_cache, set_asof_date


def _market_snapshot(trade_date, payload):
    \"\"\"大盘总仓位自动取数（PIT）：上证日线缓存 → vendored D.position_cap_by_price。

    与 vendored strategy.risk.assess_market 的判定入口完全一致（该函数本身也是
    调 D.position_cap_by_price），不复制任何阈值。优先级：调用方显式数值 > 缓存
    自动取数。缓存缺失返回 ok=False，绝不用“震荡 20%”兜底放行。
    \"\"\"
    idx_close = payload.get("index_close")
    idx_ma20 = payload.get("index_ma20")
    chg_pct = payload.get("index_change_pct")   # 百分点（-3.2 = 跌 3.2%），调用方口径
    auto = idx_close is None
    if auto:
        set_asof_date(trade_date)
        try:
            idx = load_kline_cache("000001", "day", market="INDEX")
            if idx is None or len(idx) < 2:
                idx = load_kline_cache("000001", "day")
        finally:
            set_asof_date(None)
        if idx is None or len(idx) < 2:
            return {"ok": False, "error": "缺少 index_close，且 vendored 上证日线缓存不足 2 根",
                    "state": "未提供", "cap": 0.0, "source": "none"}
        from core.indicators import ma
        idx_close = float(idx["close"].iloc[-1])
        idx_ma20 = float(ma(idx["close"], 20).iloc[-1]) if len(idx) >= 20 else None
        chg_pct = (idx_close / float(idx["close"].iloc[-2]) - 1) * 100
    # 2026-12-02 口径统一：payload/自动取数一律「百分点」，这里**只**换算一次成
    # 比例交给 D（D 只认比例）。不做任何「绝对值大于 1 才归一」的分支——
    # 那个分支会让 -0.5% 触发、-1.5% 不触发（非单调），已删除。
    chg = None if chg_pct is None else float(chg_pct) / 100.0
    state, cap = D.position_cap_by_price(float(idx_close), idx_ma20, None, chg)
    return {
        "ok": True, "source": "auto" if auto else "payload",
        "index_close": float(idx_close), "index_ma20": idx_ma20,
        "index_change_pct": None if chg is None else round(chg, 6),
        "state": state, "cap": float(cap),
    }

def _buy_window():
    \"\"\"买入时段从 vendored 铁律文本解析（唯一事实源），不硬编码 14:30/14:50。\"\"\"
    for rule in IRON_RULES:
        if "买入只在" not in rule:
            continue
        m = re.search(r"(\\d{1,2}):(\\d{2})\\s*[-~至 —]\\s*(\\d{1,2}):(\\d{2})", rule)
        if m:
            return (int(m.group(1)), int(m.group(2))), (int(m.group(3)), int(m.group(4))), rule
    return None


def _check_time_window(signal_type, now_iso):
    \"\"\"买入时段闸：仅 OPEN/ADD 受限；卖出/止损是无条件铁律，不受时段限制。\"\"\"
    out = {"required": str(signal_type or "").upper() in ("OPEN", "ADD"),
           "ok": True, "rule": None, "now": now_iso}
    w = _buy_window()
    out["rule"] = w[2] if w else None
    if not out["required"] or not w:
        return out
    if not now_iso:
        out.update(ok=False, reason="买入需要下单时刻 now_iso 做时段校验，未提供")
        return out
    from datetime import datetime
    try:
        dt = datetime.fromisoformat(str(now_iso).replace("Z", "+00:00"))
        mins = dt.hour * 60 + dt.minute
        lo = w[0][0] * 60 + w[0][1]
        hi = w[1][0] * 60 + w[1][1]
    except (ValueError, TypeError):
        out.update(ok=False, reason="now_iso 格式非法，无法校验买入时段")
        return out
    in_window = lo <= mins < hi
    out.update(window=f"{w[0][0]:02d}:{w[0][1]:02d}-{w[1][0]:02d}:{w[1][1]:02d}",
               ok=in_window)
    if not in_window:
        out["reason"] = f"当前 {dt:%H:%M} 不在买入时段 {out['window']}"
    return out

# 频率闸必须按命令单交易日判定（PIT 语义），不能用系统日期。
# vendored 的 check_trade_frequency 内部 `week_start.date()` 在 date - Timedelta
# 得到的 date 对象上不可用（既有缺陷），且它硬编码 date.today()。隔离层按
# D.frequency 的同一批阈值重算，不复制任何纪律数字；其余闸仍调 vendored 原函数。
def _day(s):
    if not s:
        return None
    try:
        return pd.Timestamp(str(s).replace("/", "-")[:10]).date()
    except (ValueError, TypeError):
        return None

def _trading_days_between(start, end):
    \"\"\"两个日期之间相隔的交易日数（按周一至周五近似；无节假日日历依赖）。

    只用于「连亏后停 N 个交易日」的判定，口径比自然日严格（不含周末）。
    \"\"\"
    if start is None or end is None or end < start:
        return 0
    return max(0, len(pd.bdate_range(start, end)) - 1)

def _check_frequency(trades, trade_date):
    out, F = {"ok": True, "violations": []}, D.frequency
    today = pd.Timestamp(trade_date).date()
    week_start = today - pd.Timedelta(days=today.weekday())
    buys = [t for t in trades if t.get("type") == "buy"]
    stops = [t for t in trades if t.get("type") == "stop"]

    week_buys = [t for t in buys if _day(t.get("date")) and _day(t.get("date")) >= week_start]
    if len(week_buys) >= F["max_per_week"]:
        out["violations"].append(f"本周买入{len(week_buys)}次≥{F['max_per_week']}次上限")
    month_buys = [t for t in buys if _day(t.get("date")) and _day(t.get("date")).month == today.month]
    if len(month_buys) >= F["max_per_month"]:
        out["violations"].append(f"本月买入{len(month_buys)}次≥{F['max_per_month']}次上限")
    today_buys = [t for t in buys if _day(t.get("date")) == today]
    if len(today_buys) >= F["max_new_per_day"]:
        out["violations"].append(
            f"今日买入{len(today_buys)}只≥{F['max_new_per_day']}只上限"
            f"（合计≤{F['max_new_per_day_pct']*100:.0f}%）")

    # 连续 N 笔止损（原包语义）：按时间正序累计，任何**止盈离场**即归零；
    # 买入不打断也不计数（买入不代表盈利）。
    streak, last_stop = 0, None
    for t in sorted(trades, key=lambda x: (str(x.get("date") or ""), str(x.get("code") or ""))):
        typ = str(t.get("type") or "")
        if typ == "stop":
            streak += 1
            last_stop = _day(t.get("date"))
        elif typ == "sell":      # 止盈/移动止盈离场 = 出现盈利 → 连亏归零
            streak = 0
    gap = _trading_days_between(last_stop, today) if last_stop else None
    out["stop_streak"] = streak
    out["stop_streak_last_date"] = last_stop.isoformat() if last_stop else None
    out["stop_streak_trading_days"] = gap
    need = F["stop_streak_pause"]
    if streak >= need and gap is not None and gap <= F["stop_streak_days"]:
        out["violations"].append(
            f"连续{streak}笔止损（最近一笔{last_stop}，距今{gap}个交易日≤"
            f"{F['stop_streak_days']}日），暂停开新仓")
    week_stops = [t for t in stops if _day(t.get("date")) and _day(t.get("date")) >= week_start]
    if len(week_stops) >= F["week_stop_pause"]:
        out["violations"].append(
            f"单周止损{len(week_stops)}次≥{F['week_stop_pause']}次，当周停止新开仓")
    out["ok"] = not out["violations"]
    return out

trades = cfg.get("trades") or []
freq = _check_frequency(trades, cfg["trade_date"])

# 月度回撤：调用方显式给值优先；未给 = 未知。未知**不再放行**（2026-12-02
# 口径：fail-closed，暂停开新仓并告警；但不得凭未知清仓，清仓只在实测 ≥5%）。
monthly_dd = cfg.get("monthly_dd")
monthly_known = bool(cfg.get("monthly_dd_known", monthly_dd is not None))
dd = _risk.check_drawdown(
    cfg.get("equity_curve") or [],
    monthly_dd=float(monthly_dd or 0),
    yearly_dd=float(cfg.get("yearly_dd") or 0),
    monthly_known=monthly_known,
)
dd["monthly_dd"] = monthly_dd
dd["monthly_dd_known"] = monthly_known
dd["monthly_dd_source"] = str(cfg.get("monthly_dd_source") or
                              ("payload" if monthly_dd is not None else "none"))
if not monthly_known:
    dd["note"] = ("月度回撤未知（独立线净值样本不足）：暂停开新仓（fail-closed），"
                  "不视为未触发；未知不触发清仓")
    dd["clear_positions"] = False
elif monthly_dd is not None and float(monthly_dd) >= float(D.drawdown["month_pause"]):
    # 实测达标 → 组合级清仓（执行端逐票落单，见 chan_holdings_service.monthly_liquidation）
    dd["clear_positions"] = True
else:
    dd["clear_positions"] = False

# 买入类纪律闸只约束开仓；REDUCE/CLOSE 属处置意图（铁律：止损无条件执行）。
enforce = bool(cfg.get("enforce_buy_gates", True))

entry = float(cfg.get("entry_price") or 0)
stop = float(cfg.get("stop_price") or 0)
atr = float(cfg.get("atr") or 0)
atr_pct = (atr / entry) if entry > 0 else 1.0
tier = D.tier_of(atr_pct)
clipped_stop = (D.clip_stop(entry, stop, atr)
                if entry > 0 and stop > 0 and atr > 0 else 0.0)
stop_pct = ((entry - clipped_stop) / entry
            if entry > 0 and clipped_stop > 0 else 0.0)
pos_ratio = D.position_by_tier(atr_pct) if entry > 0 and atr > 0 else 0.0
trade_risk = pos_ratio * max(stop_pct, 0.0)

# 大盘仓位上限：显式数值 > 上证缓存自动取数（PIT）> 文字状态；全无则拒绝。
# 自动取数失败一律 cap=0，绝不假设震荡放行。
mkt = {"ok": False, "error": "未提供大盘数据", "state": "未提供", "cap": 0.0,
       "source": "none"}
if cfg.get("index_close") is not None or not cfg.get("market_state"):
    mkt = _market_snapshot(cfg["trade_date"], cfg)
if not mkt["ok"] and cfg.get("market_state"):
    # 调用方只给文字状态时，仍走 vendored 的 D.position_cap，不本地硬编码。
    mkt = {"ok": True, "state": cfg["market_state"],
           "cap": float(D.position_cap(cfg["market_state"])), "source": "payload_text"}
market_state, cap = mkt["state"], float(mkt["cap"])

# 档③ 启用前提（文档 4.3 / 4.4）：上证站上 MA20 才启用；数据缺失一律不启用。
tier3_enabled = (tier["name"] != "③") or D.tier3_enabled(
    mkt.get("index_close"), mkt.get("index_ma20"))
tier3_ratio = float((cfg.get("portfolio") or {}).get("tier3_ratio") or 0.0)

# 买入时段闸：仅 OPEN/ADD，时段从 vendored 铁律文本解析。
time_gate = _check_time_window(cfg.get("signal_type"), cfg.get("now_iso"))

# 测试旁路（2026-12-02）：只允许跳过「买入时段」与「大盘空头仓位上限 0%」两条，
# 其余闸（频率/回撤/风险上限/单笔风险/ATR 档位/整百股）全部保留。生效条件由
# chan_execution_service 三重校验（配置 + test_bypass + confirm），本脚本只认
# cfg.test_bypass 这个已放行标记，不自行读取配置。
bypass = bool(cfg.get("test_bypass"))
skipped = []

# 组合级约束（2026-12-02）：总仓 / 持仓只数 / 单日新开金额。上下文由执行端按
# 命令单+成交聚合注入；缺失按 fail-closed 拒绝开新仓（不假设空仓放行）。
portfolio = cfg.get("portfolio") or {}
portfolio_known = bool(portfolio.get("known"))
max_positions = int(portfolio.get("max_positions") or D.max_positions())
pl = _risk.check_portfolio_limits(
    float(portfolio.get("held_ratio") or 0.0),
    pos_ratio,
    int(portfolio.get("n_positions") or 0),
    max_positions,
    float(portfolio.get("entry_cost_ratio_today") or 0.0),
    cap,
)

violations = []
if enforce:
    if not freq["ok"]:
        violations.extend(freq["violations"])
    if not dd["ok"]:
        violations.extend(dd["violations"])
    if not mkt["ok"]:
        violations.append(f"大盘数据不可用：{mkt.get('error')}，禁止开新仓")
    if not time_gate["ok"]:
        if bypass:
            skipped.append("time_window")
        else:
            violations.append(time_gate.get("reason") or "买入时段校验未通过")
    if pos_ratio <= 0:
        # ATR 缺失/为 0 时不能再说「落入①档」——档位与事实不符（2026-12-02 fail-closed）
        if atr <= 0 or atr != atr:
            violations.append("ATR 无法计算（日线不足 15 根或 ATR14 缺失），禁止开新仓")
        else:
            violations.append(f"ATR{atr_pct*100:.2f}% 落入{tier['name']}档（不做），仓位为 0")
    if tier["name"] == "③" and not tier3_enabled:
        violations.append(
            f"ATR{atr_pct*100:.2f}% 落入③档，但上证未站上 MA20（档③启用前提不满足）")
    if tier["name"] == "③" and (tier3_ratio + pos_ratio
                                > float(D.entry.get("tier3_ratio_cap", 0.04)) + 1e-9):
        violations.append(
            f"档③ 同档合计{(tier3_ratio + pos_ratio)*100:.2f}% > "
            f"{float(D.entry.get('tier3_ratio_cap', 0.04))*100:.0f}% 上限")
    if cap <= 0:
        if bypass:
            skipped.append("market_cap_zero")
        else:
            violations.append(f"大盘状态 {market_state} 仓位上限 0%，禁止开新仓")
    elif pos_ratio > cap + 1e-9:
        violations.append(f"单票仓位{pos_ratio*100:.2f}% > 大盘{market_state}上限{cap*100:.0f}%")
    if trade_risk > D.risk_per_trade + 1e-9:
        violations.append(f"单笔风险{trade_risk*100:.3f}% > {D.risk_per_trade*100:.1f}%")
    if cfg.get("account") is None or float(cfg["account"].get("total_asset") or 0) <= 0:
        violations.append("账户总资产缺失或≤0，无法计算数量")
    if not portfolio_known:
        violations.append("组合上下文缺失（持仓市值/只数/当日新开无法核对），禁止开新仓")
    else:
        violations.extend(pl["violations"])

total_asset = float((cfg.get("account") or {}).get("total_asset") or 0)
# 旁路只把「空头 0%」还原为正常单票上限（pos_ratio=5%），不放大仓位；
# 若大盘 cap>0 但低于 pos_ratio，仍按原规则拒绝（不属被跳过的两条）。
eff_cap = pos_ratio if (bypass and cap <= 0) else cap
raw_qty = total_asset * min(pos_ratio, eff_cap) / entry if entry > 0 else 0
# A 股 100 股整数倍；不足 100 股直接拒绝，绝不兜底成 100 股造成超仓。
qty = int(raw_qty // 100 * 100) if enforce else 0
if enforce and qty < 100:
    violations.append(
        f"按 v1.2 仓位计算可买 {raw_qty:.1f} 股，不足 100 股最小单位（拒绝兜底下单）")

caps_check = _risk.risk_caps_check([{
    "code": cfg["code"],
    "position_pct": pos_ratio,
    "stop_pct": stop_pct,
}])

# 卖出豁免（P0）：REDUCE/CLOSE 是处置意图，只受执行端风控约束，不受买入类闸限制。
# 这里把被跳过的闸与它们的观测值一起输出，便于审计「为什么这单没被拦」。
sell_exempt = None
if not enforce:
    sig_label = str(cfg.get("signal_type") or "").upper()
    sell_exempt = {
        "exempt": True,
        "signal_type": sig_label,
        "skipped_gates": ["frequency", "drawdown", "market_cap", "position_cap",
                          "trade_risk", "lot_size", "account", "portfolio"],
        "reason": ("REDUCE/CLOSE 为卖出处置：铁律『止损无条件执行』优先于买入类"
                   "纪律闸；卖出不设时段/频率/仓位/单笔风险/组合级闸"),
        "observations": {
            "frequency_ok": freq["ok"],
            "frequency_violations": freq["violations"],
            "drawdown_ok": dd["ok"],
            "drawdown_violations": dd["violations"],
            "market_cap": round(cap, 6),
            "position_ratio": round(pos_ratio, 6),
            "trade_risk": round(trade_risk, 6),
        },
    }

out = {
    "ok": not violations,
    "violations": violations,
    "frequency": freq,
    "drawdown": dd,
    "risk_caps": caps_check,
    "portfolio": {**pl, "known": portfolio_known},
    "time_window": time_gate,
    "market": mkt,
    "sell_exempt": sell_exempt,
    "test_bypass": ({"enabled": True, "skipped": skipped,
                     "reason": str(cfg.get("test_bypass_reason") or "")}
                    if bypass else None),
    "computed": {
        "discipline_version": D.version,
        "atr_pct": round(atr_pct, 6),
        "tier": tier["name"],
        "stop_cap": tier["stop_cap"],
        "clipped_stop": clipped_stop,
        "stop_pct": round(stop_pct, 6),
        "position_ratio": round(pos_ratio, 6),
        "market_state": market_state,
        "market_source": mkt.get("source"),
        "market_cap": round(cap, 6),
        "effective_market_cap": round(eff_cap, 6),
        "trade_risk": round(trade_risk, 6),
        "risk_per_trade": D.risk_per_trade,
        "max_positions": max_positions,
        "tier3_enabled": bool(tier3_enabled),
        "tier3_ratio": round(tier3_ratio, 6),
        "tier3_ratio_cap": float(D.entry.get("tier3_ratio_cap", 0.04)),
        "total_asset": total_asset,
        "entry_price": entry,
        "raw_qty": round(raw_qty, 2),
        "quantity": qty,
        "lot_size": 100,
    },
    "iron_rules": _risk.iron_rules_check().get("items", []),
}
json.dump(out, open(cfg["out"], "w", encoding="utf-8"), ensure_ascii=False, default=str)
"""


_HOLDINGS_RUNNER = """\
import json, os, sys
from datetime import datetime
root = sys.argv[1]
inp = sys.argv[2]
os.chdir(root)
sys.path.insert(0, root)
cfg = json.load(open(inp, encoding="utf-8"))

import pandas as pd
from data.tdx_client import load_kline_cache, set_asof_date, ensure_week_from_day
from strategy.holdings import (
    check_stop_loss, check_take_profit, check_hold, check_caution, update_stop_line,
    update_initial_stop, check_time_stop, check_false_breakout, check_target_invalid,
)

set_asof_date(cfg.get("asof"))
# 判定价口径：True（默认）＝只用已闭合根（含成型根只告警不执行）；
# False＝旧行为（判定价含当日成型日线/未收盘 30 分钟根）。
CLOSED_ONLY = bool(cfg.get("closed_bar_only", True))
EXPECTED = str(cfg.get("expected_bar") or "").strip()   # 例如 "14:30"（收线根新鲜度闸）
# 持仓期两个减半开关（2026-12-02 口径档位）：缺省 true = 历史行为；
# loose 档由主进程热读后传 false。止损/止盈/目标失效等铁律不在此开关内。
TIME_STOP_ON = bool(cfg.get("time_stop_enabled", True))
FAKE_BREAKOUT_ON = bool(cfg.get("fake_breakdown_reduce_enabled", True))

def _now():
    # 判定时刻由主进程注入（PIT 可复现、可测）；缺省回退本机当前时间
    raw = str(cfg.get("now_iso") or "")
    if raw:
        try:
            return datetime.strptime(raw[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            pass
    return datetime.now()

NOW = _now()

def _bar_is_forming(last_row):
    # 与 vendored main.py:630 逐字同口径：判断最后一根 30 分钟K是否尚未收盘
    try:
        d = str(last_row.get("date", ""))
        today = NOW.strftime("%Y-%m-%d")
        if d < today:
            return False
        t = str(last_row.get("second", "000000")).strip().zfill(6)
        if t == "000000":
            return False
        bar_end = datetime.strptime(f"{d} {t}", "%Y-%m-%d %H%M%S")
        return NOW < bar_end
    except (ValueError, KeyError, AttributeError):
        return False

def _day_bar_forming(df):
    # 当日日线在 15:00 前仍是成型根（盘中缓存可能已带今日行）
    if df is None or len(df) == 0:
        return False
    try:
        d = str(df.iloc[-1].get("date", ""))[:10]
    except (ValueError, KeyError, AttributeError):
        return False
    return d == NOW.strftime("%Y-%m-%d") and (NOW.hour, NOW.minute) < (15, 0)

def _drop_forming_day(df, min_keep):
    if CLOSED_ONLY and df is not None and len(df) > min_keep and _day_bar_forming(df):
        return df.iloc[:-1].copy()
    return df

def _drop_forming_30(df):
    if CLOSED_ONLY and df is not None and len(df) > 1 and \\
            _bar_is_forming(df.iloc[-1].to_dict()):
        return df.iloc[:-1].copy()
    return df

def _index_day():
    df = load_kline_cache("000001", "day", market="INDEX")
    if df is None or len(df) < 2:
        df = load_kline_cache("000001", "day")
    return df

def _drop_of(idx):
    if idx is None or len(idx) < 2:
        return 0.0
    return -(float(idx["close"].iloc[-1]) / float(idx["close"].iloc[-2]) - 1)

idx_raw = _index_day()
idx = _drop_forming_day(idx_raw, 2)
market_drop = _drop_of(idx)
market_drop_raw = _drop_of(idx_raw)

TP_ACTIONS = {"partial": "减仓50%", "partial_2": "再减30%", "full_clear": "清仓止盈"}

rows = []
for pos in cfg["positions"]:
    code = str(pos.get("code", "")).zfill(6)
    dfd_raw = load_kline_cache(code, "day")
    if dfd_raw is None or len(dfd_raw) < 30:
        rows.append({**pos, "signal": "数据不足", "action": "检查数据", "detail": ""})
        continue
    dfw = load_kline_cache(code, "week")
    if dfw is None or len(dfw) < 15:
        dfw = ensure_week_from_day(code)
    df30_raw = load_kline_cache(code, "min30")

    # 判定价只用闭合根：成型日线（15:00 前）与未收盘 30 分钟根一律丢弃
    dfd = _drop_forming_day(dfd_raw, 30)
    df30 = _drop_forming_30(df30_raw)
    forming_parts = []
    if dfd is not dfd_raw:
        forming_parts.append("日线")
    if df30 is not df30_raw:
        forming_parts.append("30分钟")
    forming_txt = "、".join(forming_parts)

    # 持仓侧收线根新鲜度闸（2026-12-01，与买入侧 expected_bar 完全对称）：
    # 判定必须落在「本边界那一根已收线根」上。缓存最后一根还停在上一根时
    # （14:30:0x 刷新、TQ/分钟库还没落 14:30 根）**逐票标 stale、不下结论**，
    # 否则会拿 13:30/14:00 的旧根悄悄判出一个止损/止盈并建单。
    if EXPECTED:
        if df30 is None or len(df30) == 0:
            rows.append({**pos, "signal": "数据未就绪", "action": "不下结论（stale）",
                         "stale": True, "judge_bar": "",
                         "detail": ("期望 %s 收线根，但该票无 30 分钟数据；"
                                    "本轮不判定（不拿日线顶替 30 分钟止损）" % EXPECTED)})
            continue
        _exp_key = EXPECTED.replace(":", "").zfill(4) + "00"
        _last30 = df30.iloc[-1]
        _lb_date = str(_last30.get("date", ""))[:10]
        _lb_key = str(_last30.get("second", "000000")).strip().zfill(6)
        if _lb_date != NOW.strftime("%Y-%m-%d") or _lb_key != _exp_key:
            rows.append({**pos, "signal": "数据未就绪", "action": "不下结论（stale）",
                         "stale": True, "judge_bar": _lb_date,
                         "detail": ("期望 %s 收线根，缓存最后一根是 %s %s:%s；"
                                    "本轮不判定（不拿上一根出结论），等下一边界"
                                    % (EXPECTED, _lb_date, _lb_key[:2], _lb_key[2:4]))})
            continue

    item = {
        "code": code,
        "entry_price": float(pos.get("entry_price") or 0),
        "entry_date": str(pos.get("entry_date") or "")[:10],
        "initial_stop": float(pos.get("initial_stop") or 0),
        "buy_low": float(pos.get("buy_low") or 0),
        "buy_type": pos.get("buy_type") or "",
        "tp_stage": int(pos.get("tp_stage") or 0),
        "stop_line": float(pos.get("stop_line") or 0),
        "risk_flags": pos.get("risk_flags") or [],
        "stop_pct": pos.get("stop_pct"),
        # 文档缺口（2026-12-02）：档位/目标失效线/买入日，供时间止损与目标失效判定
        "tier": pos.get("tier") or "",
        "target_invalid_below": pos.get("target_invalid_below"),
        "target1": pos.get("target1"), "target2": pos.get("target2"),
    }
    # 止损「只上不下」+ 长上影收紧 + 档③ 浮盈1R移成本（文档一③④/4.3-2）
    _raised = update_initial_stop(item, dfd)
    stop_raised = _raised > float(item["initial_stop"] or 0)
    if stop_raised:
        item["initial_stop"] = _raised
    cur = float(dfd["close"].iloc[-1])
    pnl = (cur / item["entry_price"] - 1) if item["entry_price"] > 0 else 0.0
    judge_bar = str(dfd["date"].iloc[-1])[:10]

    # 顺序与 vendored main.py::monitor_holdings 完全一致：止损 → 止盈 → 警惕 → 持有
    sl = check_stop_loss(item, dfd, dfw, market_drop=market_drop, df30=df30, index_df=idx)
    if sl.get("stop"):
        if sl.get("executable", True):
            action, detail = "立即清仓", sl["reason"]
        else:
            action = "次日开盘清仓（%s）" % sl.get("block", "")
            detail = sl["reason"] + "；" + str(sl.get("block", ""))
        rows.append({**pos, "price": cur, "pnl": pnl, "signal": "止损", "action": action,
                     "detail": detail, "stop_type": sl.get("type", ""),
                     "executable": sl.get("executable", True),
                     "judge_bar": judge_bar,
                     "checks": sl.get("checks") or []})
        continue

    # 目标失效：跌破中枢上沿 → 目标作废、按止损处理（文档二）
    _ti = check_target_invalid(item, dfd)
    if _ti.get("invalid"):
        rows.append({**pos, "price": cur, "pnl": pnl, "signal": "止损",
                     "action": "立即清仓", "stop_type": "目标失效",
                     "detail": _ti["detail"] + "（目标作废，按止损处理）",
                     "judge_bar": judge_bar})
        continue

    tp = check_take_profit(item, dfd)
    if tp.get("executed"):
        rows.append({**pos, "price": cur, "pnl": pnl, "signal": "止盈",
                     "action": TP_ACTIONS.get(tp["action"], "操作"), "detail": tp["detail"],
                     "tp_stage": tp.get("stage", item["tp_stage"]),
                     "judge_bar": judge_bar,
                     "r_mult": tp.get("r_mult")})
        continue

    # 时间止损（文档七 / 4.3-1）：买入 N 日未创新高且破 MA5 → 减半
    _ts = check_time_stop(item, dfd) if TIME_STOP_ON else {"executed": False}
    if _ts.get("executed"):
        rows.append({**pos, "price": cur, "pnl": pnl, "signal": "时间止损",
                     "action": "减半", "detail": _ts["detail"],
                     "judge_bar": judge_bar})
        continue
    # 假突破减半（文档二）：触及前高但未放量 → 触及即减半
    _fb = check_false_breakout(item, dfd) if FAKE_BREAKOUT_ON else {"executed": False}
    if _fb.get("executed"):
        rows.append({**pos, "price": cur, "pnl": pnl, "signal": "假突破",
                     "action": "减半", "detail": _fb["detail"],
                     "judge_bar": judge_bar})
        continue

    # 成型根告警：闭合根未触发，但含成型根的口径会穿越阈值 → 只提醒，不建单/不下单
    if forming_txt:
        fs = check_stop_loss(item, dfd_raw, dfw, market_drop=market_drop_raw,
                             df30=df30_raw, index_df=idx_raw)
        ftp = None if fs.get("stop") else check_take_profit(item, dfd_raw)
        if fs.get("stop") or (ftp is not None and ftp.get("executed")):
            raw_close = float(dfd_raw["close"].iloc[-1])
            if fs.get("stop"):
                level = "止损-" + str(fs.get("type") or "")
                why = str(fs.get("reason") or "")
            else:
                level = "止盈-" + str(ftp.get("action") or "")
                why = str(ftp.get("detail") or "")
            rows.append({**pos, "price": raw_close,
                         "pnl": (raw_close / item["entry_price"] - 1)
                                if item["entry_price"] > 0 else 0.0,
                         "signal": "成型根告警", "action": "仅提醒（未执行）",
                         "forming": True, "level": level, "judge_bar": judge_bar,
                         "detail": (
                             "未闭合%s根穿越阈值：%s；闭合根（截至%s）未触发 → "
                             "不生成命令单、不下单，待收盘后由下一轮判定"
                             % (forming_txt, why, judge_bar))})
            continue

    ca = check_caution(dfd)
    if ca.get("caution"):
        rows.append({**pos, "price": cur, "pnl": pnl, "signal": "警惕",
                     "action": "减仓50%", "detail": ca["detail"]})
        continue

    hd = check_hold(dfd, dfw)
    if hd.get("hold"):
        line = update_stop_line(item, dfd)
        rows.append({**pos, "price": cur, "pnl": pnl, "signal": "持有",
                     "action": "继续持有",
                     "detail": "; ".join(hd.get("warnings", [])) or "趋势与量能健康",
                     "stop_line": line})
    else:
        rows.append({**pos, "price": cur, "pnl": pnl, "signal": "持有条件破坏",
                     "action": "关注",
                     "detail": "; ".join(hd.get("warnings", []))})

set_asof_date(None)
json.dump({"rows": rows, "asof": cfg.get("asof"),
           "market_drop": market_drop, "closed_bar_only": CLOSED_ONLY},
          open(cfg["out"], "w", encoding="utf-8"),
          ensure_ascii=False, default=str)
"""


def holdings_closed_bar_only() -> bool:
    """判定价口径：True（默认）＝只用已闭合根；False＝旧行为（含成型根）。"""
    try:
        from core.config import load_config
        ch = (load_config() or {}).get("chan") or {}
        return bool(ch.get("holdings_closed_bar_only", True))
    except Exception:  # noqa: BLE001
        return True


#: 入场确认可用的 30 分钟收线标签（日内升序；与 A 股 8 个桶去掉 15:00 一致）。
#: ``confirm_mode="any_bar"`` 时按这个顺序逐根判，任一根成立即算数；
#: 15:00 根永不参与确认与成交。与回测 ``backtest.minute_provider.CONFIRM_BARS``
#: 逐项相同（那边读 .lc1 聚合，这边读 30 分钟缓存，判据同一份）。
CONFIRM_BARS = ("10:00", "10:30", "11:00", "11:30", "13:30", "14:00", "14:30")


def valid_confirm_mode(value) -> Optional[str]:
    """把外部传入的口径规范化：合法返回原值，非法/空返回 None（＝跟随全局）。"""
    try:
        from core.chan.chan_confirm_mode import MODES
    except Exception:  # noqa: BLE001
        MODES = ("last_bar", "any_bar", "state_bar", "alive_bar")
    v = str(value or "").strip()
    return v if v in MODES else None


def confirm_mode_cfg() -> str:
    """30 分钟确认口径（config ``chan.confirm_mode``）：

    ``last_bar``（默认）| ``any_bar`` | ``state_bar`` | ``alive_bar``。

    实盘（调度器 14:30 轮次）与回测（``chan_backtest_service`` → 引擎
    ``confirm_mode``）**都经** ``core.chan.chan_confirm_mode`` 取值 → 只有一个
    开关，不存在各配一份（复盘切换即实盘继承）。非法/缺失一律回落
    ``last_bar``（现状），保证不改默认语义。
    """
    try:
        from core.chan import chan_confirm_mode
        return chan_confirm_mode.mode()
    except Exception:  # noqa: BLE001
        return "last_bar"


def run_holdings(positions: List[Dict[str, Any]], asof: Optional[str] = None,
                 closed_bar_only: Optional[bool] = None,
                 now_iso: Optional[str] = None,
                 expected_bar: Optional[str] = None) -> Dict[str, Any]:
    """在干净子进程中按 vendored 持仓判据评估独立线持仓。

    ``closed_bar_only``：判定价口径——True（默认读 config
    ``chan.holdings_closed_bar_only``）只用已闭合的 30 分钟根/日线，成型根若
    穿越阈值只产「成型根告警」行（不建单、不下单）；False 回旧行为。
    ``now_iso``：判定时刻（成型根判定基准）；缺省取本机当前时间。
    ``expected_bar``（"14:30" 等）：收线根新鲜度闸。给定后要求该票最后一根
    **已收线** 30 分钟根就是本边界的根，否则逐票标 ``stale`` 不下结论——与
    买入侧 ``run_intraday(expected_bar=...)`` 完全对称，避免持仓判定拿
    13:30/14:00 的旧根悄悄判出止损/止盈。
    """
    root = vendor_path()
    only_closed = (holdings_closed_bar_only() if closed_bar_only is None
                   else bool(closed_bar_only))
    now_iso = now_iso or datetime.now().isoformat(timespec="seconds")
    with tempfile.TemporaryDirectory() as td:
        inp = os.path.join(td, "input.json")
        out = os.path.join(td, "output.json")
        payload = {"positions": positions, "asof": asof, "now_iso": now_iso,
                   "closed_bar_only": only_closed, "out": out,
                   "expected_bar": expected_bar}
        # 口径档位热读（每次判定都读；切档不重启）
        try:
            from . import chan_entry_profile as entry_profile
            sw = entry_profile.switches()
            payload["time_stop_enabled"] = sw["time_stop"]
            payload["fake_breakdown_reduce_enabled"] = sw["fake_breakdown_reduce"]
            payload["entry_profile"] = entry_profile.profile()
        except Exception:  # noqa: BLE001 读不到按历史全开，不改变止损/止盈铁律
            payload["time_stop_enabled"] = True
            payload["fake_breakdown_reduce_enabled"] = True
        Path(inp).write_text(
            json.dumps(payload, ensure_ascii=False, default=str), encoding="utf-8")
        _run_vendor("持仓判定", _HOLDINGS_RUNNER, [root, inp], root, 600)
        return json.loads(Path(out).read_text(encoding="utf-8"))


def run_discipline(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """在干净子进程中按 vendored v1.2 纪律计算闸结果与命令单数量。"""
    root = vendor_path()
    with tempfile.TemporaryDirectory() as td:
        inp = os.path.join(td, "input.json")
        out = os.path.join(td, "output.json")
        payload = dict(cfg)
        payload["out"] = out
        Path(inp).write_text(
            json.dumps(payload, ensure_ascii=False, default=str), encoding="utf-8")
        _run_vendor("纪律计算", _DISCIPLINE_RUNNER, [root, inp], root, 120)
        return json.loads(Path(out).read_text(encoding="utf-8"))


def run_signals(codes: List[str], asof: str) -> Dict[str, Any]:
    """在干净子进程中跑 vendored 的买点 / 威科夫 / 均线三套判据。

    口径与技能三步法一致：买点取 ``analyze_buy_signals`` 的 recommendation，
    威科夫四项（Spring/ST/努力无结果/SOS）各 1 分、≥2 通过，均线取 8 条斐波那契评分。
    """
    root = vendor_path()
    # 口径档位热读（每次调用都读配置；不在进程启动时缓存）
    from . import chan_entry_profile as entry_profile
    gates = entry_profile.engine_gates()
    profile_name = entry_profile.profile()
    with tempfile.TemporaryDirectory() as td:
        inp = os.path.join(td, "input.json")
        out = os.path.join(td, "output.json")
        Path(inp).write_text(
            json.dumps({"codes": codes, "asof": asof, "out": out,
                        "entry_gates": gates, "entry_profile": profile_name},
                       ensure_ascii=False),
            encoding="utf-8",
        )
        _run_vendor("信号计算", _SIGNAL_RUNNER, [root, inp], root, 600)
        return json.loads(Path(out).read_text(encoding="utf-8"))


_UNIVERSE_RUNNER = """\
import json, os, sys
root = sys.argv[1]
inp = sys.argv[2]
os.chdir(root)
sys.path.insert(0, root)
cfg = json.load(open(inp, encoding="utf-8"))

import pandas as pd
from data.tdx_client import save_screener_cache
from strategy.screening import liquidity_filter, risk_filter

df = pd.DataFrame(cfg["rows"])
# 与技能「条件选股→落盘」同一条链路：先写 screener_{tag}.json，再跑同一套闸门
save_screener_cache(cfg.get("query") or "chan.universe", df,
                    tag=cfg.get("tag") or "default")
diag = {}
df1 = liquidity_filter(df, diag)
df2 = risk_filter(df1, diag)

reasons = {}
for code, item in (diag.get("risk_detail") or {}).items():
    verdict = str(item.get("判定") or "")
    if verdict.startswith("排除"):
        for part in verdict.replace("排除:", "").split(";"):
            key = part.split(":")[0] or part
            reasons[key] = reasons.get(key, 0) + 1
out = {
    "pool_size": int(len(df)),
    "after_liquidity": int(len(df1)),
    "after_risk": int(len(df2)),
    "codes": [str(c).zfill(6) for c in df2.get("sec_code", [])],
    "liquidity_tracks": diag.get("liquidity_tracks") or {},
    "market_liquidity": diag.get("market_liquidity") or {},
    "risk_reasons": reasons,
}
json.dump(out, open(cfg["out"], "w", encoding="utf-8"), ensure_ascii=False, default=str)
"""


def run_universe_screen(rows: List[Dict[str, Any]], query: str) -> Dict[str, Any]:
    """在干净子进程里跑 vendored 的选股闸门（流动性 + 风险），返回达标票。

    与技能 ``main.py screen`` 同一实现（``strategy/screening.py``），阈值唯一出口
    仍是 vendored ``config.yaml`` 的 screening 段——本函数不复制任何阈值。
    """
    root = vendor_path()
    with tempfile.TemporaryDirectory() as td:
        inp = os.path.join(td, "input.json")
        out = os.path.join(td, "output.json")
        Path(inp).write_text(
            json.dumps({"rows": rows, "query": query, "out": out}, ensure_ascii=False),
            encoding="utf-8",
        )
        _run_vendor("全市场筛选", _UNIVERSE_RUNNER, [root, inp], root, 600)
        return json.loads(Path(out).read_text(encoding="utf-8"))


_CALIBER_RUNNER = """\
import json, os, sys
root = sys.argv[1]
inp = sys.argv[2]
os.chdir(root)
sys.path.insert(0, root)
cfg = json.load(open(inp, encoding="utf-8"))

import pandas as pd
from data.tdx_client import set_asof_date, market_name_of
from strategy import screening as S

day = str(cfg.get("day") or "")
set_asof_date(day)

codes = [str(c).zfill(6) for c in (cfg.get("codes") or [])]
rows = pd.DataFrame(cfg.get("rows") or [])
sc = S._screening_cfg()
liq = sc.get("liquidity") or {}
blue = liq.get("低换手蓝筹轨") or {}
mf = S.market_liquidity_factor(sc)
amt_min = mf.get("dynamic_amt_min") or float(liq.get("日均成交额", 30e8))
hsl_lo = float(liq.get("换手率下限", 0.02)) * 100
hsl_hi = float(liq.get("换手率上限", 0.15)) * 100
blue_on = bool(blue.get("enabled", False))
blue_lo = float(blue.get("换手率下限", 0.005)) * 100
blue_hi = float(blue.get("换手率上限", 0.02)) * 100
blue_amt = float(blue.get("日均成交额下限", 3e8))
blue_mv = float(blue.get("市值下限", 500e8))

# 只对有选股池快照行的票跑流动性闸；无快照的票如实计入 no_snapshot，不做静默兜底
have = set(str(c).zfill(6) for c in rows["sec_code"].tolist()) if len(rows) else set()
no_snapshot = [c for c in codes if c not in have]
kept_df = S.liquidity_filter(rows) if len(rows) else rows
kept = [str(c).zfill(6) for c in kept_df["sec_code"].tolist()] if len(rows) else []
tracks = ({str(r["sec_code"]).zfill(6): r.get("_track")
           for _, r in kept_df.iterrows()} if len(rows) else {})

liquidity_failed = {}
for _, r in rows.iterrows():
    code = str(r.get("sec_code")).zfill(6)
    if code in kept:
        continue
    try:
        mv = float(r.get("最新总市值") or 0)
    except (TypeError, ValueError):
        mv = 0.0
    try:
        hsl = float(r.get("换手率") or 0)
    except (TypeError, ValueError):
        hsl = 0.0
    board = market_name_of(code)
    if board == "创业板":
        mv_lim = float(liq.get("市值下限_创业板", 100e8))
    elif board == "科创板":
        mv_lim = float(liq.get("市值下限_科创板", 150e8))
    else:
        mv_lim = float(liq.get("市值下限_主板", 200e8))
    amt = S._stock_20d_avg_amount(code)
    amt_src = "K线20日均"
    if amt is None:
        try:
            amt = float(r.get("成交额") or 0) or None
        except (TypeError, ValueError):
            amt = None
        amt_src = "快照成交额(降级)"
    reasons = []
    if mv < mv_lim:
        reasons.append("总市值 %.1f亿 < %.0f亿" % (mv / 1e8, mv_lim / 1e8))
    if amt is None:
        reasons.append("无日K缓存且无快照成交额，20日均额无法计算")
    if not (hsl_lo <= hsl <= hsl_hi) and not (blue_on and blue_lo <= hsl < blue_hi):
        reasons.append("换手率 %.2f%% 不在轨道区间 [%.2f%%, %.2f%%]%s"
                       % (hsl, hsl_lo, hsl_hi,
                          ("，蓝筹轨 [%.2f%%, %.2f%%]" % (blue_lo, blue_hi)) if blue_on else ""))
    elif hsl >= hsl_lo:
        if amt is not None and amt < amt_min:
            reasons.append("近20日均额 %.1f亿 < 动态门槛 %.1f亿"
                           % (amt / 1e8, amt_min / 1e8))
    else:
        if amt is not None and amt < blue_amt:
            reasons.append("蓝筹轨日均额 %.1f亿 < %.1f亿" % (amt / 1e8, blue_amt / 1e8))
        if mv < blue_mv:
            reasons.append("蓝筹轨总市值 %.1f亿 < %.0f亿" % (mv / 1e8, blue_mv / 1e8))
    liquidity_failed[code] = {"stage": "liquidity",
                              "reason": "；".join(reasons) or "后版流动性闸未通过",
                              "amount_source": amt_src}

names = cfg.get("names") or {}
risk_kept, rdiag = S.filter_codes_by_risk(kept, name_map=names)
risk_detail = rdiag.get("risk_detail") or {}

out = {
    "day": day,
    "codes": codes,
    "no_snapshot": no_snapshot,
    "liquidity_kept": kept,
    "tracks": tracks,
    "liquidity_failed": liquidity_failed,
    "risk_kept": [str(c).zfill(6) for c in risk_kept],
    "risk_detail": risk_detail,
    "market_liquidity": mf,
    "thresholds": {
        "市值下限_主板亿": round(float(liq.get("市值下限_主板", 200e8)) / 1e8, 0),
        "市值下限_创业板亿": round(float(liq.get("市值下限_创业板", 100e8)) / 1e8, 0),
        "市值下限_科创板亿": round(float(liq.get("市值下限_科创板", 150e8)) / 1e8, 0),
        "换手率区间": [hsl_lo, hsl_hi],
        "低换手蓝筹轨": bool(blue_on),
        "动态门槛亿": round(float(amt_min) / 1e8, 1),
        "蓝筹轨额下限亿": round(blue_amt / 1e8, 1),
        "蓝筹轨市值下限亿": round(blue_mv / 1e8, 0),
    },
}
json.dump(out, open(cfg["out"], "w", encoding="utf-8"), ensure_ascii=False, default=str)
"""


def run_caliber_screen(codes: List[str], rows: List[Dict[str, Any]], day: str,
                       names: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """后版口径对照（只读）：对给定候选跑 vendored ``liquidity_filter`` +
    ``filter_codes_by_risk``，返回逐只剔除原因。阈值/判据全部来自 vendored 实现，
    本函数不复制阈值；``day`` 会 ``set_asof_date`` 以保证 PIT 截断。
    """
    root = vendor_path()
    with tempfile.TemporaryDirectory() as td:
        inp = os.path.join(td, "input.json")
        out = os.path.join(td, "output.json")
        Path(inp).write_text(
            json.dumps({"codes": codes, "rows": rows, "day": day, "names": names or {},
                        "out": out}, ensure_ascii=False),
            encoding="utf-8",
        )
        _run_vendor("后版口径对照", _CALIBER_RUNNER, [root, inp], root, 600)
        return json.loads(Path(out).read_text(encoding="utf-8"))


_RISK_RUNNER = """\
import json, os, sys
root = sys.argv[1]
inp = sys.argv[2]
os.chdir(root)
sys.path.insert(0, root)
cfg = json.load(open(inp, encoding="utf-8"))

from data.tdx_client import set_asof_date
from strategy.screening import filter_codes_by_risk, _screening_cfg

set_asof_date(str(cfg.get("day") or ""))
kept, diag = filter_codes_by_risk(cfg.get("codes") or [],
                                  name_map=cfg.get("names") or {})
rf = (_screening_cfg().get("risk_filter") or {})
out = {"kept": [str(c).zfill(6) for c in kept],
       "risk_detail": diag.get("risk_detail") or {},
       "thresholds": rf}
json.dump(out, open(cfg["out"], "w", encoding="utf-8"), ensure_ascii=False, default=str)
"""


def run_risk_check(codes: List[str], day: str,
                   names: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """单/多票妖股+暴雷闸（vendored ``filter_codes_by_risk``，PIT 截断到 day）。

    返回 ``risk_detail`` 含逐只命中判据，供命令单硬拦与审计留痕使用。
    """
    root = vendor_path()
    with tempfile.TemporaryDirectory() as td:
        inp = os.path.join(td, "input.json")
        out = os.path.join(td, "output.json")
        Path(inp).write_text(
            json.dumps({"codes": codes, "day": day, "names": names or {},
                        "out": out}, ensure_ascii=False),
            encoding="utf-8",
        )
        _run_vendor("妖股/暴雷闸", _RISK_RUNNER, [root, inp], root, 300)
        return json.loads(Path(out).read_text(encoding="utf-8"))


_INTRADAY_RUNNER = """\
import json, os, sys
from datetime import datetime
root = sys.argv[1]
inp = sys.argv[2]
out = sys.argv[3]
os.chdir(root)
sys.path.insert(0, root)
cfg = json.load(open(inp, encoding="utf-8"))

from data.tdx_client import load_kline_cache
from core.chan import min30_entry_check


def _state_check(df):
    # 延迟导入：state_bar / alive_bar 才用；其它口径不需要该函数存在
    # （测试用桩 vendored 根只提供 min30_entry_check）。
    from core.chan import min30_state_check
    return min30_state_check(df)


# 个股名称来自 TQ 股票列表缓存（state/name_map.json）
try:
    _NAME_MAP = (json.load(open(os.path.join(root, "state", "name_map.json"),
                                encoding="utf-8")) or {}).get("names") or {}
except Exception:
    _NAME_MAP = {}


def _bar_is_forming(last_row):
    # 与 vendored main.py:630 逐字同口径：判断最后一根 30 分钟K是否尚未收盘
    try:
        d = str(last_row.get("date", ""))
        today = datetime.now().strftime("%Y-%m-%d")
        if d < today:
            return False
        t = str(last_row.get("second", "000000")).strip().zfill(6)
        if t == "000000":
            return False
        bar_end = datetime.strptime(f"{d} {t}", "%Y-%m-%d %H%M%S")
        return datetime.now() < bar_end
    except (ValueError, KeyError, AttributeError):
        return False


rows, missing = [], []
expected = str(cfg.get("expected_bar") or "").strip()   # 例如 "14:30"
as_of = str(cfg.get("as_of") or "").strip()             # 历史复核：截断到该日指定 bar
bar = str(cfg.get("bar") or "").strip() or expected or "14:30"
bar_key = bar.replace(":", "").zfill(4) + "00"          # "14:30" → "143000"
# 确认口径（chan.confirm_mode）：仅 14:30 建单轮次可能为 any_bar；其余边界逐根判。
mode = str(cfg.get("confirm_mode") or "last_bar")
confirm_bars = [str(b) for b in (cfg.get("confirm_bars") or [])]
_VCONF = cfg.get("volume_shadow") or {}


def _volume_shadow(frame):
    # 量能影子统计（只留档、不参与判定）；失败返回 None。
    if not _VCONF.get("enabled", True):
        return None
    try:
        from core.indicators import vol_ma, volume_ratio_vs
        v = frame["volume"]
        vr = float(volume_ratio_vs(v, vol_ma(v, 5), -1))
        chg_v = ((float(frame["close"].iloc[-1]) / float(frame["close"].iloc[-2]) - 1)
                 if len(frame) >= 2 else 0.0)
        thr = float(_VCONF.get("min_ratio", 1.0))
        need_up = bool(_VCONF.get("require_up_bar", True))
        vol_ok = vr >= thr
        up_ok = (chg_v > 0) if need_up else True
        passed = bool(vol_ok and up_ok)
        return {
            "ratio": round(vr, 3), "chg": round(chg_v, 5), "threshold": thr,
            "require_up_bar": need_up, "pass": passed,
            "detail": ("30分量能%s（量比%.2f%s%.2f，涨跌%+.2f%%%s）·影子口径未参与判定"
                       % ("配合" if passed else "不配合", vr,
                          "≥" if vol_ok else "<", thr, chg_v * 100,
                          "" if up_ok else "，非阳线")),
        }
    except Exception:  # noqa: BLE001 — 影子统计失败绝不影响主判定
        return None


def _scan_any_bars(use, ref_date):
    # any_bar：当日 10:00…expected 逐根判，返回首个成立根与逐根结论。
    # 与回测 minute_provider.CodeMinute._confirm_any 同一规则：同一
    # min30_entry_check、同一 stale 语义（该根缺失就跳过，不拿上一根顶替），
    # 15:00 根永不进入（confirm_bars 上界就是 expected）。
    dts = use["date"].astype(str).str[:10]
    secs = use["second"].astype(str).str.zfill(6)
    checked, hits, first = [], [], None
    for b in confirm_bars:
        if expected and b > expected:
            break
        bk = b.replace(":", "").zfill(4) + "00"
        sub = use[(dts < ref_date) | ((dts == ref_date) & (secs <= bk))]
        if len(sub) == 0:
            continue
        if (str(sub["date"].iloc[-1])[:10] != ref_date
                or str(sub["second"].iloc[-1]).zfill(6) != bk):
            continue                 # 该根缺失（停牌/半天/数据未到）：不判，不顶替
        if len(sub) < 30:
            continue
        e_b = min30_entry_check(sub)
        checked.append(b)
        if e_b.get("entry_ok"):
            hits.append(b)
            if first is None:
                first = {"bar": b, "detail": str(e_b.get("detail", "")),
                         "macd_golden_cross": bool(e_b.get("macd_golden_cross")),
                         "bottom_fractal": bool(e_b.get("bottom_fractal")),
                         "frame": sub}
    return {"checked": checked, "hits": hits, "first": first}


for raw_code in cfg["codes"]:
    code = str(raw_code).strip().zfill(6)
    name = _NAME_MAP.get(code, code)
    df = load_kline_cache(code, "min30")
    if df is not None and as_of:
        # 历史复核只看到 as_of 当日该 bar 的收线根：与实盘同一份判据、同一份缓存，
        # 只是把「现在」换成那一根，避免用未来数据。
        secs = df["second"].astype(str).str.zfill(6)
        dts = df["date"].astype(str).str[:10]
        df = df[(dts < as_of) | ((dts == as_of) & (secs <= bar_key))].copy()
    if df is None or len(df) < 30:
        rows.append({"code": code, "name": name, "status": "insufficient",
                     "entry_ok": False, "bars": int(0 if df is None else len(df)),
                     "detail": "30分钟数据不足，先同步最新K线"})
        missing.append(code)
        continue
    use = df if cfg.get("include_forming") else (
        df.iloc[:-1].copy() if _bar_is_forming(df.iloc[-1].to_dict()) else df)
    # 收线根新鲜度：判定必须落在「本边界那一根」上。缓存最后一根还停在上一根时
    # （14:30:0x 刷新、TQ/分钟库还没落 14:30 根）**不做判定**，交给调度器重试，
    # 否则会拿 30 分钟前的价悄悄判出一个「成立/不成立」。
    # 历史复核时「当日」＝as_of，其余语义不变。
    ref_date = as_of or datetime.now().strftime("%Y-%m-%d")
    if expected:
        exp_key = expected.replace(":", "").zfill(4) + "00"
        last = use.iloc[-1]
        last_date = str(last.get("date", ""))[:10]
        last_key = str(last.get("second", "000000")).strip().zfill(6)
        if last_date != ref_date or last_key != exp_key:
            rows.append({
                "code": code, "name": name, "status": "stale_bar",
                "entry_ok": False, "stale": True, "bars": int(len(use)),
                "last_bar": f"{last_date} {last_key[:2]}:{last_key[2:4]}",
                "detail": (f"期望 {ref_date} {expected} 收线根，缓存最后一根是 "
                           f"{last_date} {last_key[:2]}:{last_key[2:4]}，"
                           + ("该日收线根缺失，无法判定（不拿上一根顶替）" if as_of
                              else "本轮数据未就绪，等待重试（不拿上一根判定）")),
            })
            continue
    e = min30_entry_check(use)
    # 单根结论（2026-12-02）：本边界那一根自身的判定。any_bar 会把 entry_ok
    # 改成「10:00…14:30 任一根成立」的聚合结论，逐 bar 序列若要画 14:30 那一格
    # 必须用这里，不能把聚合结论画在 14:30 上。
    bar_e = dict(e or {})
    bar_entry_ok = bool(bar_e.get("entry_ok"))
    bar_detail = str(bar_e.get("detail", ""))
    # 30 分钟量能「影子统计」（2026-12-01）：只算「若加量能条件是否通过」并入档，
    # **不参与 entry_ok / 不建单 / 不下单**。口径＝日线端 holdings.check_hold 的
    # 「上涨放量（量比≥1.0）」：确认根量比（成交量÷VOL5，含自身）≥ 阈值，且
    # （可关）确认根为阳线。阈值来自平台 config chan.intraday_volume_shadow。
    shadow = _volume_shadow(use)
    extra = {}
    if mode == "state_bar" and expected:
        # state_bar（2026-12-04）：只认 14:30 那一根，金叉按「状态」判
        # （DIF>DEA 未死叉即算，不要求当根上穿）。成交窗口仍是 14:31–14:50。
        st = _state_check(use)
        e = {"entry_ok": bool(st.get("entry_ok")),
             "macd_golden_cross": bool(st.get("golden_state")),
             "bottom_fractal": bool(st.get("bottom_fractal")),
             "detail": "state_bar：%s 收线 %s" % (expected, st.get("detail", ""))}
        extra = {"confirm_mode": "state_bar",
                 "golden_state": bool(st.get("golden_state")),
                 "just_crossed": bool(st.get("just_crossed")),
                 "checked_bars": [expected],
                 "hit_bars": [expected] if st.get("entry_ok") else [],
                 "first_hit_bar": expected if st.get("entry_ok") else None}
    elif mode == "alive_bar" and expected:
        # alive_bar（2026-12-04）：盘中 10:00…14:30 出现过「金叉当根+底分型」，
        # 且 14:30 收线仍是 DIF>DEA + 底分型。允许「成立→消失→又成立」。
        scan = _scan_any_bars(use, ref_date)
        st = _state_check(use)
        alive = bool(scan["hits"]) and bool(st.get("entry_ok"))
        e = {"entry_ok": alive,
             "macd_golden_cross": bool(st.get("golden_state")),
             "bottom_fractal": bool(st.get("bottom_fractal")),
             "detail": ""}
        if alive:
            e["detail"] = "alive_bar：盘中 %s 曾成立，%s 收线仍成立（%s）" % (
                "/".join(scan["hits"]), expected, st.get("detail", ""))
        elif not scan["hits"]:
            e["detail"] = "alive_bar：%s 盘中均无「金叉当根+底分型」（共 %d 根）" % (
                "/".join(scan["checked"]) or "—", len(scan["checked"]))
        else:
            e["detail"] = "alive_bar：盘中 %s 曾成立，但 %s 收线已不成立（%s）" % (
                "/".join(scan["hits"]), expected, st.get("detail", ""))
        extra = {"confirm_mode": "alive_bar",
                 "first_hit_bar": scan["hits"][0] if scan["hits"] else None,
                 "hit_bars": scan["hits"], "checked_bars": scan["checked"],
                 "end_state_ok": bool(st.get("entry_ok")),
                 "end_golden_state": bool(st.get("golden_state")),
                 "end_bottom_fractal": bool(st.get("bottom_fractal"))}
    if mode == "any_bar" and expected:
        # any_bar（2026-12-01，可选口径）：当日 10:00…14:30 任一根成立即算数；
        # 成交窗口仍是 14:31–14:50，15:00 根不参与。首个成立的根留档 first_hit_bar。
        scan = _scan_any_bars(use, ref_date)
        if scan["first"]:
            first = scan["first"]
            e = {"entry_ok": True,
                 "macd_golden_cross": first["macd_golden_cross"],
                 "bottom_fractal": first["bottom_fractal"],
                 "detail": "any_bar：首个成立 bar %s（%s）" % (first["bar"], first["detail"])}
            shadow = _volume_shadow(first["frame"]) or shadow
        else:
            e = {"entry_ok": False,
                 "macd_golden_cross": bool(e.get("macd_golden_cross")),
                 "bottom_fractal": bool(e.get("bottom_fractal")),
                 "detail": "any_bar：%s 共 %d 根均未成立（末根 %s：%s）" % (
                     "/".join(scan["checked"]) or "—", len(scan["checked"]),
                     expected, e.get("detail", ""))}
        extra = {"confirm_mode": "any_bar",
                 "first_hit_bar": (scan["first"] or {}).get("bar"),
                 "hit_bars": scan["hits"], "checked_bars": scan["checked"]}
    rows.append({
        "code": code, "name": name, "status": "ok",
        "entry_ok": bool(e.get("entry_ok")),
        "macd_golden_cross": bool(e.get("macd_golden_cross")),
        "bottom_fractal": bool(e.get("bottom_fractal")),
        "detail": str(e.get("detail", "")),
        # 单根结论：逐 bar 展示/复盘只看这个，不受 any_bar 聚合影响
        "bar_entry_ok": bar_entry_ok,
        "bar_detail": bar_detail,
        "volume_shadow": shadow,
        "bars": int(len(use)),
        **extra,
    })

json.dump({"rows": rows, "missing": missing},
          open(out, "w", encoding="utf-8"), ensure_ascii=False, default=str)
"""


def run_intraday(codes: List[str], include_forming: bool = False,
                 expected_bar: Optional[str] = None,
                 as_of: str = "", bar: str = "",
                 confirm_mode: Optional[str] = None) -> Dict[str, Any]:
    """盘中 30 分钟入场确认：子进程跑 vendored ``min30_entry_check``。

    与 vendored ``main.py intraday_cmd`` 同口径（逐字复制其 ``_bar_is_forming``
    排除逻辑，见 main.py:630）：默认排除未收盘的当前 30 分钟根。

    ``expected_bar``（"14:30"）传入时要求最后一根已收线根就是它，否则逐票返回
    ``status=stale_bar`` 且不下结论——14:30 是唯一买入建单边界，判定必须落在
    这一根上；数据没到就由调度器在窗口内重试，而不是拿上一根蒙一个结论。

    ``as_of``（"YYYY-MM-DD"）用于**历史复核**：只喂到该日 14:30 收线根为止的
    30 分钟缓存，判定口径与实盘完全同一份 ``min30_entry_check``；stale 语义
    同样成立（缓存缺该日 14:30 根则该票记 stale，不拿前一根顶替）。

    每行另带 ``volume_shadow``：30 分钟量能「影子统计」（只留档、不参与判定），
    阈值取 config ``chan.intraday_volume_shadow``。

    确认口径（``chan.confirm_mode``，与回测同一开关）**只在 14:30 建单轮次生效**：
    ``any_bar`` 时逐根判 10:00…14:30、任一根成立即算数（行内 ``first_hit_bar``）；
    其余边界逐根判当前那一根，判定记录逐根可核。

    2026-12-02 起 ``confirm_mode`` 可显式传入（复盘重算/演练用它指定口径，
    缺省 None = 读配置）。**判定口径只由 expected_bar 决定**：``expected_bar``
    为 14:30（含 ``as_of`` 历史复核）即跟随配置的口径，不再因为 ``as_of`` 非空
    就静默退回 ``last_bar``——否则会出现「实盘按 any_bar 判、复盘按 last_bar 记」。
    """
    root = vendor_path()
    exp = str(expected_bar or ("14:30" if as_of else "")).strip()
    if str(confirm_mode or "").strip() in ("last_bar", "any_bar", "state_bar", "alive_bar"):
        mode = str(confirm_mode).strip()
    elif exp == "14:30":
        mode = confirm_mode_cfg()
    else:
        mode = "last_bar"
    with tempfile.TemporaryDirectory() as td:
        inp = os.path.join(td, "input.json")
        out = os.path.join(td, "output.json")
        Path(inp).write_text(
            json.dumps({"codes": codes, "include_forming": include_forming,
                        "expected_bar": expected_bar or ("14:30" if as_of else None),
                        "as_of": as_of, "bar": bar or expected_bar or "",
                        "confirm_mode": mode,
                        "confirm_bars": list(CONFIRM_BARS),
                        "out": out,
                        "volume_shadow": volume_shadow_cfg()},
                       ensure_ascii=False),
            encoding="utf-8",
        )
        _run_vendor("盘中判定", _INTRADAY_RUNNER, [root, inp, out], root, 300)
        return json.loads(Path(out).read_text(encoding="utf-8"))


def volume_shadow_cfg() -> Dict[str, Any]:
    """30 分钟量能影子统计配置（config chan.intraday_volume_shadow）。

    默认 min_ratio=1.0 与日线端 ``holdings.check_hold`` 的「上涨放量（量比≥1.0）」
    同一口径；require_up_bar=True 要求确认根为阳线。**只用于留档统计**，
    不参与 ``min30_entry_check`` 判定、不影响建单。
    """
    try:
        from core.config import load_config
        raw = ((load_config() or {}).get("chan") or {}).get("intraday_volume_shadow") or {}
        return {"enabled": bool(raw.get("enabled", True)),
                "min_ratio": float(raw.get("min_ratio", 1.0)),
                "require_up_bar": bool(raw.get("require_up_bar", True))}
    except Exception:  # noqa: BLE001
        return {"enabled": True, "min_ratio": 1.0, "require_up_bar": True}


_PORTFOLIO_RUNNER = """\
import json, os, sys
root = sys.argv[1]
inp = sys.argv[2]
os.chdir(root)
sys.path.insert(0, root)
cfg = json.load(open(inp, encoding="utf-8"))
import pandas as pd
from data.tdx_client import set_asof_date
from backtest.backtest_engine import run_portfolio_backtest
set_asof_date(cfg.get("asof"))
dfs = {code: pd.DataFrame(rows) for code, rows in cfg["dfs"].items()}
idx = pd.DataFrame(cfg["index_rows"]) if cfg.get("index_rows") else None
config = dict(cfg.get("config") or {})
if cfg.get("start"):
    config["start"] = cfg.get("start")
result = run_portfolio_backtest(dfs, index_df=idx, config=config or None)
set_asof_date(None)
json.dump(result, open(cfg["out"], "w", encoding="utf-8"),
          ensure_ascii=False, default=str)
"""


def run_portfolio_engine(dfs: Dict[str, Any], index_rows: List[Dict[str, Any]],
                         asof: Optional[str] = None,
                         start: Optional[str] = None,
                         config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """在干净子进程中跑 vendored run_portfolio_backtest（组合级 PIT 回测）。

    ``start``：交易区间起点——此前缓存只作判据预热（区间短于 80 根也可回测）。
    ``config``：引擎口径覆盖（如 ``wyckoff_window`` / ``wyckoff_min`` / ``ma_min``），
    不传则用 vendored PORTFOLIO_DEFAULTS。
    """
    root = vendor_path()
    with tempfile.TemporaryDirectory() as td:
        inp = os.path.join(td, "input.json")
        out = os.path.join(td, "output.json")
        payload = {
            "asof": asof,
            "start": start,
            "config": config or {},
            # 兼容 DataFrame 与行字典列表两种入参（测试/服务两条路径）
            "dfs": {code: (df.to_dict(orient="records")
                           if hasattr(df, "to_dict") else df)
                    for code, df in dfs.items()},
            "index_rows": index_rows or [],
            "out": out,
        }
        Path(inp).write_text(
            json.dumps(payload, ensure_ascii=False, default=str), encoding="utf-8")
        _run_vendor("组合回测", _PORTFOLIO_RUNNER, [root, inp], root, 1800)
        return json.loads(Path(out).read_text(encoding="utf-8"))


_CHART_RUNNER = """\
import json, os, sys
root = sys.argv[1]
inp = sys.argv[2]
os.chdir(root)
sys.path.insert(0, root)
cfg = json.load(open(inp, encoding="utf-8"))
from data.tdx_client import load_kline_cache, load_quote_cache, set_asof_date
from main import analyze_single
from core.chan import find_bi, find_zhongshu
from core.indicators import macd
from reports.html_report import build_html_report
code = str(cfg["code"]).zfill(6)
set_asof_date(cfg.get("asof"))
out = {"html": None, "error": None}
try:
    dfd = load_kline_cache(code, "day")
    if dfd is None or len(dfd) < 60:
        out["error"] = f"日线数据不足（{0 if dfd is None else len(dfd)} 根），先同步最新K线"
    else:
        r = analyze_single(code)
        chan_result = {
            "bi_count": r.get("chan", {}).get("bi_count", 0),
            "zhongshu_count": r.get("chan", {}).get("zhongshu_count", 0),
            "chan_status": r.get("chan", {}).get("status", ""),
            "buy_points": r.get("chan", {}).get("buy_points", {}),
            "sell_points": r.get("chan", {}).get("sell_points", {}),
        }
        m = macd(dfd["close"])
        bi_list = find_bi(dfd)
        chan_result["bi_list"] = bi_list
        chan_result["zhongshu_list"] = find_zhongshu(bi_list)
        quote = load_quote_cache(code)
        index_df = load_kline_cache("000001", "day", market="INDEX")
        path = build_html_report(code, dfd, chan_result, quote=quote, index_df=index_df)
        with open(path, encoding="utf-8") as f:
            out["html"] = f.read()
        out["path"] = path
except Exception as e:
    import traceback
    out["error"] = f"{type(e).__name__}: {e}; {traceback.format_exc()[-600:]}"
set_asof_date(None)
json.dump(out, open(cfg["out"], "w", encoding="utf-8"), ensure_ascii=False)
"""


def run_chart(code: str, asof: Optional[str] = None) -> Dict[str, Any]:
    """在干净子进程中生成单票缠论结构 HTML 图（K线+笔+中枢+买卖点+指数）。"""
    root = vendor_path()
    with tempfile.TemporaryDirectory() as td:
        inp = os.path.join(td, "input.json")
        out = os.path.join(td, "output.json")
        Path(inp).write_text(
            json.dumps({"code": code, "asof": asof, "out": out}, ensure_ascii=False),
            encoding="utf-8")
        _run_vendor("图表生成", _CHART_RUNNER, [root, inp], root, 300)
        return json.loads(Path(out).read_text(encoding="utf-8"))


def run_engine(dfs: Dict[str, Any], asof: Optional[str] = None) -> Dict[str, Any]:
    """【已停用｜历史口径】vendored ``run_backtest``（逐票独立回放）。

    该口径**不含**频率闸 / 月度回撤闸 / 单笔风险 0.6% 反推，且分批止盈只推进
    阶段不真实卖出，与 v1.2 及实盘口径不一致（平台已统一走
    :func:`run_portfolio_engine`）。保留函数名只为显式拒绝旧调用，不再提供回退。
    """
    raise RuntimeError(
        "run_engine 已停用：单票历史口径缺少频率/月回撤/0.6% 风险闸，且分批止盈"
        "不真实卖出。请改用组合级 PIT 回测 run_portfolio_engine（与实盘同口径）。")
