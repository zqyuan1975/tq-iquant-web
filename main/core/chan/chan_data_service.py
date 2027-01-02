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
  - 增量合并：新增 ``date > 缓存末日期`` 的行；**最新一根永远允许重写**
    （TQ 是权威源，盘中抓到的当日行在 15:00 后会变成收盘数据；
    2026-11-30 修复：旧「量能>0 即绝不重写」把当日行永久冻结在 10:01 快照）；
  - 写入时按 ``15:00`` 打 ``settled`` 标（盘中 False / 盘后 True），
    盘后刷新若当日行仍未落定 → ``ok=False``+``day_bar_unsettled`` 显式报警；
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
import logging
import math
import os
import subprocess
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import pandas as pd

from core.tq.data import TQData
from core.tq.gate import TdxTaskBlocked, TDXLockTimeout
from core.tq.utils import TDXConnectionError

from .adapter import vendor_path
from .chan_engine_runner import run_intraday
from .chan_codes import cache_key, is_total_return_index, norm_code

logger = logging.getLogger("core.chan.data")


def _cache_dir() -> Path:
    return Path(vendor_path()) / "state" / "data_cache"


def _now_shanghai() -> datetime:
    from core.engine.live.timing import now_shanghai
    return now_shanghai()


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
    c = norm_code(s)
    if c[0] in ("6", "9") or c.startswith("68"):
        return c + ".SH"
    if c[0] in ("0", "2", "3"):
        return c + ".SZ"
    if c[0] in ("4", "8"):
        return c + ".BJ"
    return c + ".SH"


def _valid_ohlcv_row(row: dict) -> bool:
    """OHLC 为有限正数、量额有限且非负，且高低价包络开收盘。"""
    try:
        o, h, l, c, v, a = (float(row[k]) for k in
                            ("open", "high", "low", "close", "volume", "amount"))
    except (KeyError, TypeError, ValueError):
        return False
    if not all(math.isfinite(x) for x in (o, h, l, c, v, a)):
        return False
    if min(o, h, l, c) <= 0 or v < 0 or a < 0:
        return False
    return h >= max(o, l, c) and l <= min(o, h, c)


def _load_rows(code: str, market: str, period: str = "day") -> List[dict]:
    path = _cache_dir() / f"{market}_{cache_key(code)}_{period}.json"
    if not path.is_file():
        return []
    try:
        rows = json.loads(path.read_text(encoding="utf-8")).get("rows") or []
        return [r for r in rows if isinstance(r, dict) and _valid_ohlcv_row(r)]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def _validate_rows(code: str, rows: List[dict], target: str) -> List[str]:
    """日线落盘前校验（cache_guard 等价，内存行直检）。"""
    problems: List[str] = []
    if len(rows) < 60:
        problems.append(f"行数 {len(rows)} < 60")
    if not rows:
        return problems or ["空数据"]
    invalid = [r for r in rows if not isinstance(r, dict) or not _valid_ohlcv_row(r)]
    if invalid:
        problems.append(f"非法 OHLCV/amount {len(invalid)} 行")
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


def _is_insufficient_history(problems: List[str]) -> bool:
    """仅因总根数不足 60（新股/上市时间短）而校验不通过，与数据损坏区分。"""
    return bool(problems) and all(
        p.startswith("行数 ") and "< 60" in p for p in problems)


# A 股 30 分钟K的 8 个收线刻度（HHMMSS）。min30 缓存只允许出现这些秒键；
# 其余（如 10:05、10:35 这类取数时钟/快照时刻）属伪行，落盘前一律丢弃。
M30_SECONDS = {"100000", "103000", "110000", "113000",
               "133000", "140000", "143000", "150000"}


def _closed_m30_expected(now: Optional[datetime] = None) -> int:
    """当日**已收线**的 30 分钟根数（0..8）。

    判定用「标签时刻 ≤ 当前时刻」：10:00 的根到 10:00 即收线可得，14:30 的根
    到 14:30 即收线可得。开盘前/非交易时段返回 0；周末同样返回 0（2026-12-10
    修订：原实现只看时分，周六 20:00 会算出 8 根「已收线」，于是每只票都去
    分钟库回退一次、每次空转取数；节假日不在本判据内，由调用方的交易日门控
    负责）——调用方据此跳过分钟库回退，避免收盘后对已满 8 根的票反复空转。
    """
    now = now or _now_shanghai()
    if now.weekday() >= 5:
        return 0
    minutes = now.hour * 60 + now.minute
    n = 0
    for sec in sorted(M30_SECONDS):
        if int(sec[:2]) * 60 + int(sec[2:4]) <= minutes:
            n += 1
    return n


def _need_min30_fallback(rows: List[dict], today: str,
                         now: Optional[datetime] = None) -> bool:
    """当日 30 分钟根是否不足已收线根数（不足 → 需要借分钟库聚合一版）。

    2026-12-04 修复：原判据是「最后一行日期 != 今天」，盘中 10:00 写入首根后该
    条件永久为假，10:30–14:30 的根再也不会补，当日 30m 永远停在 1 根 —— 当日
    14:30 的确认随之恒为「无确认」，出池看不到任何可执行信号。改为按根数比对。
    """
    expected = _closed_m30_expected(now)
    if expected <= 0:
        return False
    got = sum(1 for r in rows
              if str(r.get("date"))[:10] == today
              and str(r.get("second", "")).zfill(6) in M30_SECONDS)
    return got < expected


def _should_merge_min30(rows: List[dict], today: str, force: bool = False,
                        now: Optional[datetime] = None) -> bool:
    """是否从分钟库重聚当日 30 分钟根（``force`` 优先于根数判据）。

    ``force`` 的存在原因（2026-12-05）：预热在 14:15 落盘时，14:30 那根会把
    「14:01–14:15 的部分桶」写成一个标 ``143000`` 的行，根数因此「刚好够」7 根，
    14:30 边界按根数判据再看会认为已齐 → 不再重聚，当日最后一根永远停在 14:1x
    的价。建单边界（14:30）必须无视根数、先补拉 1m 再强制重聚一次。
    """
    if force:
        return True
    return _need_min30_fallback(rows, today, now)


def _validate_min30_rows(rows: List[dict]) -> List[str]:
    """30 分钟K落盘前校验：≥30 根（min30_entry_check 门槛）、(date,second) 唯一且有序。"""
    problems: List[str] = []
    if len(rows) < 30:
        problems.append(f"行数 {len(rows)} < 30")
    keys = [(r.get("date", ""), str(r.get("second", "")).zfill(6)) for r in rows]
    if len(set(keys)) != len(keys):
        problems.append("存在重复 (date,second)")
    if keys != sorted(keys):
        problems.append("(date,second) 乱序")
    offgrid = [k[1] for k in keys if k[1] not in M30_SECONDS]
    if offgrid:
        problems.append(f"非30分钟刻度 {len(offgrid)} 行（如 {sorted(set(offgrid))[:5]}）")
    return problems


#: 30 分钟「占位行」判据（等价日线 ``no_trade_bar_mask``）：fill_data 会把同一
#: 交易日写成 8 根完全相同的 (open, high, low, close, volume)。真一字板 8 根 OHLC
#: 相同但 volume 各不相同 → 五元组不同，不误杀。
MIN30_PLACEHOLDER_TOL = 0.005
_MIN30_OHLCV = ("open", "high", "low", "close", "volume")


def min30_five_tuple(row: dict) -> Optional[tuple]:
    """行 → (open, high, low, close, volume) 五元组；字段缺失返回 None（无法判定）。"""
    vals = []
    for key in _MIN30_OHLCV:
        v = row.get(key)
        if v in (None, ""):
            return None
        try:
            vals.append(round(float(v), 6))
        except (TypeError, ValueError):
            return None
    return tuple(vals)


def is_placeholder_group(rows: List[dict]) -> bool:
    """同一交易日的行是否全为同一五元组（≥8 根且五元组全同 = 占位行）。"""
    if len(rows) < 8:
        return False
    tuples = [min30_five_tuple(r) for r in rows[-8:]]
    if any(t is None for t in tuples):
        return False
    return len(set(tuples)) == 1


def placeholder_dates(rows: List[dict]) -> List[str]:
    """按 date 分组返回被判为占位行的日期（写入侧拒写 / 合并剔除用）。"""
    by_date: Dict[str, List[dict]] = {}
    for r in rows or []:
        d = str(r.get("date") or "")[:10]
        if d:
            by_date.setdefault(d, []).append(r)
    return sorted(d for d, grp in by_date.items() if is_placeholder_group(grp))


def _bucket_for_label(label: str) -> Optional[str]:
    """1m 分钟标签（bar_time ``YYYY-MM-DD HH:MM``）→ 30 分钟桶结束时刻 HHMMSS。

    A 股 30 分钟桶：10:00/10:30/11:00/11:30/13:30/14:00/14:30/15:00；
    13:00 孪生标签按源约定（fold_lunch_labels）改标 11:30（区间 11:29–11:30）。
    """
    try:
        t = str(label).split(" ")[1][:5]
    except IndexError:
        return None
    if t == "13:00":
        return "113000"
    try:
        minutes = int(t[:2]) * 60 + int(t[3:5])
    except (ValueError, IndexError):
        return None
    for bh, bm in ((10, 0), (10, 30), (11, 0), (11, 30),
                   (13, 30), (14, 0), (14, 30), (15, 0)):
        b = bh * 60 + bm
        if b - 30 < minutes <= b:
            return f"{bh:02d}{bm:02d}00"
    return None


def _merge_min30_from_minutes(code: str, market: str, today: str,
                              store=None) -> Dict[str, Any]:
    """①盘中数据下载借用：平台 MinuteStore（盘中循环下载入库的 1m）→
    30 分钟桶聚合 → 合入缠论 min30 缓存的**当日根**。

    背景：tqcenter 分钟级数据盘中只到上一交易日（TQ 1.3.1 手册口径），
    平台分钟下载链（通达信 7709 直连 → 自有存储）盘中可得当日 1m——
    借用即可，不重造取数。聚合桶含「形成中」桶，同键以分钟聚合为准，
    后续刷新自然定型。store 可注入（测试桩）。
    """
    try:
        if store is None:
            from core.config import load_config
            from core.services.minute_download import MinuteStore
            sec = ((load_config() or {}).get("live") or {}).get("minute_download") or {}
            store = MinuteStore(sec.get("store_path") or None)
        bars = store.bars_between(norm_code(code), "1m",
                                  f"{today} 09:30", f"{today} 15:00")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"分钟库读取失败: {exc}"}
    if not bars:
        return {"ok": False, "reason": "minute_store_empty"}
    agg: Dict[tuple, dict] = {}
    for b in bars:
        sec_key = _bucket_for_label(str(b.get("bar_time") or ""))
        if not sec_key:
            continue
        k = (today, sec_key)
        row = agg.setdefault(k, {
            "date": today, "second": sec_key,
            "open": round(float(b.get("open") or 0), 3),
            "high": round(float(b.get("high") or 0), 3),
            "low": round(float(b.get("low") or 0), 3),
            "close": round(float(b.get("close") or 0), 3),
            "volume": 0.0, "amount": 0.0,
        })
        row["high"] = max(row["high"], float(b.get("high") or 0))
        row["low"] = min(row["low"], float(b.get("low") or 0))
        row["close"] = round(float(b.get("close") or 0), 3)
        row["volume"] = round(row["volume"] + float(b.get("volume") or 0), 2)
        row["amount"] = round(row["amount"] + float(b.get("amount") or 0), 2)
    if not agg:
        return {"ok": False, "reason": "no_valid_buckets"}
    old30 = _load_rows(code, market, period="min30")
    by_key = {(r.get("date", ""), str(r.get("second", "")).zfill(6)): r
              for r in old30}
    added = sum(1 for k in agg if k not in by_key)
    for k, r in agg.items():
        by_key[k] = r          # 当日根以分钟聚合为准（同键覆盖）
    merged = _recompute_pct([by_key[k] for k in sorted(by_key)])
    # 占位行拒写：fill_data 产物（同日 8 根 OHLCV 全同）绝不能冒充「已覆盖」
    ph_days = set(placeholder_dates(merged))
    if ph_days:
        merged = [r for r in merged if str(r.get("date"))[:10] not in ph_days]
    problems = _validate_min30_rows(merged)
    if problems:
        return {"ok": False, "reason": f"校验未落盘: {'; '.join(problems)}"}
    payload = {
        "code": code, "period": "min30", "market": market,
        "saved_at": _now_shanghai().isoformat(),
        "rows": merged,
    }
    _write_cache_json(_cache_dir() / f"{market}_{norm_code(code)}_min30.json", payload)
    return {"ok": True, "added": added, "buckets": len(agg),
            "placeholder_dropped": len(ph_days)}


def _label_backfill_allowed(day_dt: date, now: datetime) -> bool:
    """该日是否值得做「标签级 1m 回补」。

    历史日恒可补；当日只在**交易日 09:31 之后**（已有闭合标签）才做，非交易日
    直接跳过——否则周末/节假日会对着「当天」把 240 个标签全当缺口去拉，纯空转。
    """
    if day_dt < now.date():
        return True
    if day_dt > now.date():
        return False
    if now.weekday() >= 5:
        return False
    if (now.hour, now.minute) < (9, 31):
        return False
    try:
        from core.tq.gate import is_trading_day

        return bool(is_trading_day(day_dt))
    except Exception:  # noqa: BLE001 — 日历不可用按工作日放行
        return True


def _label_backfill(service, codes: List[str], day: str) -> Dict[str, Any]:
    """标签级回补 + 缺口台账同步（收盘后/历史日才写台账）。

    ``run_once`` 只负责「拉最新一页」，它不会把缠论视角的缺口写进
    ``minute_label_gaps``（下载器只在自身常驻线程的收盘清扫里做）。这里显式
    调 ``backfill_on_demand``：只补已闭合且缺失的标签，并把审计结果同步进缺口
    台账（``record_gaps=None`` → 盘中不写、收盘后/历史日才写），让缠论的 1m
    缺口第一次进入平台台账。
    """
    now = _now_shanghai()
    try:
        day_dt = date.fromisoformat(str(day)[:10])
    except ValueError:
        return {"ok": False, "reason": "bad_day"}
    if not _label_backfill_allowed(day_dt, now):
        return {"ok": False, "reason": "not_trading_day"}
    backfill = getattr(service, "backfill_on_demand", None)
    if not callable(backfill):
        return {"ok": False, "reason": "unsupported"}
    try:
        res = backfill(codes, [day_dt]) or {}
    except Exception as exc:  # noqa: BLE001 — 标签回补失败不影响扩面结果
        return {"ok": False, "reason": f"标签回补失败: {exc}"}
    return {
        "ok": True,
        "codes": res.get("codes"),
        "repaired": res.get("repaired"),
        "still_missing": res.get("still_missing"),
        "failures": res.get("failures"),
        "requests": res.get("requests"),
    }


def pull_minutes(codes: Iterable[str], day: Optional[str] = None,
                 section: Optional[dict] = None, cap: int = 600) -> Dict[str, Any]:
    """把指定标的的当日 1 分钟数据拉进平台分钟库（补 30 分钟前的「扩面」一步）。

    背景（2026-12-04 体检）：缠论当日 14:30 确认依赖「分钟库聚合」这一条路
    （TQ 30m 盘中只到上一交易日），而分钟库此前只覆盖实盘会话订阅的标的
    （实测当日 496 只），与缠论候选池 435 只只有 127 只交集 —— 另外 300 多只
    在物理上造不出当日 30m 根。

    这里复用平台既有的 7709 直连下载器（``minute_download.build_service``），
    以「本次补数清单」作为 codes_provider 跑**一轮**，不做常驻订阅：
    - 交易时段外由下载器自身门控（``run_once`` 返回空轮），不会偷跑联网；
    - 再调 ``backfill_on_demand`` 做标签级回补并同步 ``minute_label_gaps``
      （缠论视角的缺口从此进台账；盘后 15:20/20:30 的定时补数在窗口外也能
      真正取到数，不再只是空轮）；
    - 超过 ``cap`` 的部分显式记录 ``truncated`` 并告警，不再静默丢弃；
    - 失败只返回原因，不影响既有回退链（缺就还是缺，行为不比现状差）。
    """
    day = str(day or _now_shanghai().strftime("%Y-%m-%d"))[:10]
    norm: List[str] = []
    for c in codes or []:
        c6 = norm_code(c)
        if c6 and c6 not in norm:
            norm.append(c6)
    if not norm:
        return {"ok": False, "reason": "no_codes", "day": day, "requested": 0,
                "truncated": 0}
    truncated = 0
    if cap and len(norm) > int(cap):
        truncated = len(norm) - int(cap)
        norm = norm[:int(cap)]
        logger.warning(
            "缠论扩面按 cap=%s 截断：候选 %d 只，本轮只拉前 %d 只，"
            "其余 %d 只本轮未拉（调大 cap 或分批补）",
            cap, len(norm) + truncated, len(norm), truncated)
    result: Dict[str, Any] = {
        "ok": False, "day": day, "requested": len(norm),
        "truncated": truncated, "cap": int(cap or 0),
    }
    try:
        from core.config import load_config
        from core.services.minute_download import build_service
        sec = section if isinstance(section, dict) else (
            ((load_config() or {}).get("live") or {}).get("minute_download") or {})
        service = build_service(codes_provider=lambda: list(norm), section=sec)
        try:
            summary = service.run_once() or {}
            result.update({
                "codes": summary.get("codes"), "bars": summary.get("bars"),
                "failures": summary.get("failures"), "mode": summary.get("mode"),
            })
            result["label_backfill"] = _label_backfill(service, norm, day)
        finally:
            try:
                service.stop(timeout=2.0)
            except Exception:  # noqa: BLE001 — 停止失败不影响本轮结果
                pass
        result["ok"] = True
        return result
    except Exception as exc:  # noqa: BLE001 — 扩面失败不得打断补数主链
        result["reason"] = f"分钟库下载失败: {exc}"
        return result



def _extract_bars(fields: Dict[str, Any], minute: bool,
                  expected_seconds: Optional[set] = None) -> List[dict]:
    """TQ 字段 DataFrame → 缓存行（单位换算：股→手、万元→元）。

    minute=True 时秒键取 bar 时刻字符串 ``HHMMSS``（与 vendored fetch_min30
    缓存同形），minute=False 时秒键固定 0（日线）。

    ``expected_seconds``（30 分钟刻度集合）传入时，**非整 30 分钟刻度的行直接丢弃**：
    TQ 30 分钟帧在盘中会把「形成中/快照」行的时刻标成取数时钟（如 10:05、10:35），
    这类行一旦按 (date, second) 并集落盘，就会在 min30 序列里掺入伪行，污染
    MACD/VOL5/分型，且永远匹配不上 ``expected_bar="14:30"``（2026-11-25/11-30 实证）。
    """
    out: List[dict] = []
    idx = fields["Close"].index
    for i, ts in enumerate(idx):
        try:
            close = float(fields["Close"].iloc[i])
            sec = ts.strftime("%H%M%S") if minute else 0
            if expected_seconds is not None and sec not in expected_seconds:
                continue
            row = {
                "date": ts.strftime("%Y-%m-%d"),
                "second": sec,
                "open": round(float(fields["Open"].iloc[i]), 3),
                "high": round(float(fields["High"].iloc[i]), 3),
                "low": round(float(fields["Low"].iloc[i]), 3),
                "close": round(close, 3),
                "volume": round(float(fields["Volume"].iloc[i]) / 100.0, 2),
                "amount": round(float(fields["Amount"].iloc[i]) * 10000.0, 2),
            }
            if _valid_ohlcv_row(row):
                out.append(row)
        except (TypeError, ValueError, IndexError, KeyError):
            continue
    return out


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


def _load_meta(code: str, market: str, period: str = "day") -> Dict[str, Any]:
    """读缓存文件的完整 payload（含 saved_at/settled 元信息，rows 保留）。"""
    p = _cache_dir() / f"{market}_{cache_key(code)}_{period}.json"
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _row_changed(old: Dict[str, Any], new: Dict[str, Any]) -> bool:
    """日线行是否真的变了（价格/量能任一超出容差才算，避免无谓重写）。"""
    for key, eps in (("open", 1e-6), ("high", 1e-6), ("low", 1e-6),
                     ("close", 1e-6), ("volume", 1e-2), ("amount", 1e-2)):
        try:
            a, b = float(old.get(key) or 0), float(new.get(key) or 0)
        except (TypeError, ValueError):
            return True
        if abs(a - b) > max(eps, abs(b) * 1e-6):
            return True
    return False


def _row_settled(meta: Dict[str, Any], bar_date: str) -> bool:
    """缓存里的某根行是否已「收盘落定」。

    优先用新写入的 ``settled`` 标记；老文件（无该字段）用 ``saved_at`` 推断：
    只有「在行日期当天、15:00 前写入」的行才是盘中快照（11-30 实证
    saved_at=10:01），其余（次日及以后补写）都视为收盘数据。
    """
    flag = meta.get("settled")
    if isinstance(flag, bool):
        return flag
    saved = str(meta.get("saved_at") or "")
    d = str(bar_date)[:10]
    if saved[:10] != d:
        return True
    return saved[11:16] >= "15:00"


def _day_bar_settled(bar_date: str, now: Optional[datetime] = None) -> bool:
    """该日线根是否已收盘落定：行日期早于今天，或今天且本地时间 ≥ 15:00。

    盘中（如 10:01 的整体刷新）写入的「当日行」量能与收盘价都还只是快照，
    必须标 False，否则盘后复盘会把 10:00 的价当收盘价用（2026-11-30 实证：
    600919 缓存 13.43 vs 真实收盘 13.55、量只有前 30 分钟）。
    """
    now = now or _now_shanghai()
    d = str(bar_date)[:10]
    if d < now.strftime("%Y-%m-%d"):
        return True
    return d == now.strftime("%Y-%m-%d") and now.strftime("%H:%M") >= "15:00"


def refresh(codes: Optional[List[str]] = None, count: int = 15,
            full: bool = False, minute: bool = True,
            force_min30: bool = False) -> Dict[str, Any]:
    """从平台 TDX（D:\\zd_zyb）增量更新 vendored 日线缓存。

    codes=None 时默认覆盖「全部已缓存 A 股 + 上证指数」；显式传 codes 只更新
    指定标的。``full=True``（或缓存不足 60 行）按 400 根重建，否则按 ``count``
    根增量。TQ 通道闸/超时/断连返回结构化原因码，不抛裸异常。

    30 分钟K（盘中入场确认数据源）随同一调用增量补齐（120 根，按
    ``(date, second)`` 并集合并、同键以 TQ 新数据为准——既修复占位行，也让
    「形成中」的 30 分钟根随抓取更新）。

    ``minute=False``：只补日线，跳过 30 分钟取数与分钟库回退。供「全市场日K
    补齐」（``chan_universe_service.fill_daily``）批量使用——几十只一批时再拉
    120 根 30 分钟K会把首轮重建拖慢数倍，而选股/买点判定只用日线。

    ``force_min30=True``：无视「当日根数是否已够」判据，一律从分钟库重聚当日
    30 分钟根。仅供 14:30 建单边界使用（此前必须先 ``pull_minutes`` 补拉 1m，
    否则重聚到的还是旧数据）：14:15 预热写下的 ``143000`` 只是 14:0x–14:15 的
    部分桶，根数上「算齐」，按判据不会再重聚，当日最后一根会一直停在 14:1x。
    """
    scope: List[tuple] = []          # (缓存键, market, symbol)
    if codes:
        for c in codes:
            # 全收益指数（H00905.CSI）与价格指数（000905）归一后同为 000905，
            # 必须落到各自命名空间：全收益进 INDEX 市场 + H 前缀键（H000905），
            # 否则全收益序列会覆盖价格指数的 A_000905_day.json。
            tr = is_total_return_index(c)
            scope.append((
                cache_key(c) or norm_code(c),
                "INDEX" if tr else "A",
                str(c).strip() if tr else _suffix_of(c),
            ))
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

    # 缓存不足 60 行会触发全量重建（_validate_rows 要求 ≥60 根），但默认
    # count=15 只拉 15 根增量——旧实现用 15 根重建必然「行数 15 < 60」，
    # 让新股/短缓存票永久卡在旧日期并把整批刷新标成失败（2027-01-02
    # 301660 粤芯半导-U 实证）。按文档口径对这类标的单独补拉 400 根；
    # 补拉失败不阻断原 15 根结果，后续仍按「历史不足 60 根」显式跳过。
    short_syms: List[str] = []
    if not full and int(count) < 60:
        for code, market, sym in scope:
            if market == "A" and len(_load_rows(code, market)) < 60:
                short_syms.append(sym)
        short_syms = list(dict.fromkeys(short_syms))
    if short_syms:
        try:
            raw_short = TQData().get_history_raw(
                stocks=short_syms, periods=["1d"], start="", end="",
                dividend_type="none", count=400,
            )
            frames_short = (raw_short or {}).get("1d") or {}
            for sym in short_syms:
                fields = {}
                for name in ("Open", "High", "Low", "Close", "Volume", "Amount"):
                    col = frames_short.get(name)
                    if col is not None and sym in getattr(col, "columns", []):
                        fields[name] = col[sym]
                if "Close" in fields and len(getattr(fields["Close"], "index", [])):
                    by_symbol[sym] = fields
        except Exception:  # noqa: BLE001 — 保留首轮结果，无法补足时按不足 60 根显式跳过
            pass

    # 30 分钟K（盘中入场确认的数据源）：A 股标的随同一次「同步最新K线」增量补齐，
    # 替代 vendored fetch_min30.py 的 127.0.0.1:17709 端口路径（连接器红线）。
    min30_by_symbol: Dict[str, Dict[str, Any]] = {}
    min30_error: Optional[str] = None
    a_symbols = ([sym for _c, market, sym in scope if market == "A" and sym in by_symbol]
                 if minute else [])
    if a_symbols:
        try:
            raw30 = TQData().get_history_raw(
                stocks=a_symbols, periods=["30m"], start="", end="",
                dividend_type="none", count=120,
            )
            f30 = (raw30 or {}).get("30m") or {}
            for sym in a_symbols:
                fields = {}
                for name in ("Open", "High", "Low", "Close", "Volume", "Amount"):
                    col = f30.get(name)
                    if col is not None and sym in getattr(col, "columns", []):
                        fields[name] = col[sym]
                if "Close" in fields and len(getattr(fields["Close"], "index", [])):
                    min30_by_symbol[sym] = fields
        except (TdxTaskBlocked, TDXLockTimeout, TDXConnectionError) as exc:
            min30_error = f"TQ 通道拒绝 30 分钟取数：{exc}"
        except Exception as exc:  # noqa: BLE001
            min30_error = f"30 分钟K取数异常：{exc}"

    results = []
    n_ok = 0
    insufficient_codes: List[str] = []   # 上市/缓存历史 <60 根：不落盘，也不计入刷新失败
    failed_codes: List[str] = []         # 真实失败：计入刷新失败并上屏
    for code, market, sym in scope:
        if sym not in by_symbol:
            failed_codes.append(code)
            results.append({"code": code, "market": market, "ok": False,
                            "msg": "TQ 返回空", "added": 0, "repaired": 0})
            continue
        old = _load_rows(code, market)
        last_date = old[-1]["date"] if old else None
        need_full = full or len(old) < 60 or not old

        incoming = _extract_bars(by_symbol[sym], minute=False)
        if not incoming:
            failed_codes.append(code)
            results.append({"code": code, "market": market, "ok": False,
                            "msg": "TQ 返回空", "added": 0, "repaired": 0})
            continue

        repaired = 0
        day_row = None
        latest_in = max((r["date"] for r in incoming), default=None)
        meta_old = _load_meta(code, market)
        if need_full:
            # 全量重建（2026-12-01 修复）：旧实现只给 merged/action 赋值就往下走，
            # 既不落盘又让 day_row 停为 None → 下一行 `day_row["min30_added"]`
            # 直接 TypeError。全市场补数（full=True）因此从未成功过一次。
            action = "全量重建"
            merged = _recompute_pct(list(incoming))
            target = merged[-1]["date"]
            problems = _validate_rows(code, merged, target)
            if problems:
                if _is_insufficient_history(problems):
                    insufficient_codes.append(code)
                    msg = f"历史不足60根({len(merged)}根)，新股暂不落盘"
                else:
                    failed_codes.append(code)
                    msg = f"校验失败未落盘: {'; '.join(problems)}"
                day_row = {"code": code, "market": market, "ok": False,
                           "msg": msg, "added": 0, "repaired": 0}
            else:
                payload = {
                    "code": code, "period": "day", "market": market,
                    "saved_at": _now_shanghai().isoformat(),
                    "bar_date": target,
                    "settled": _day_bar_settled(target),
                    "rows": merged,
                }
                _write_cache_json(_cache_dir() / f"{market}_{code}_day.json", payload)
                day_row = {"code": code, "market": market, "ok": True,
                           "msg": f"{action} → {len(merged)}根, 末{target}",
                           "added": len(merged) - len(old), "repaired": 0,
                           "settled": payload["settled"]}
        else:
            fresh = [r for r in incoming if r["date"] > (last_date or "")]
            by_date = {r["date"]: r for r in old}
            # 占位行原位修复：缓存里同日成交量为 0（抓取时段不完整的占位行/停牌
            # 占位被真实行情取代）且 TQ 返回了真实量能 → 原位替换。
            # 最新一根「未落定」时允许重写（2026-11-30 修复）：盘中抓到的当日行
            # 量能＞0 但不是收盘值（实证 11-30 行 saved_at=10:01、量只有前 30 分钟、
            # close 13.43 而非 13.55），旧逻辑「量能>0 即真实历史行，绝不重写」把它
            # 永久冻结在 10:00 快照，盘后复盘与回测全用错价。已落定的真实历史行
            # 仍然绝不重写（守 test_refresh_does_not_rewrite_real_history）。
            for r in incoming:
                old_r = by_date.get(r["date"])
                if old_r is None:
                    continue
                placeholder = (float(old_r.get("volume") or 0) == 0.0
                               and float(r.get("volume") or 0) > 0.0)
                latest = (latest_in is not None and r["date"] == latest_in
                          and r["date"] >= (last_date or ""))
                if placeholder or (latest
                                   and not _row_settled(meta_old, r["date"])
                                   and _row_changed(old_r, r)):
                    by_date[r["date"]] = r
                    repaired += 1
            for r in fresh:
                by_date[r["date"]] = r
            if not fresh and repaired == 0:
                # 日线已最新：不写日线，但 30 分钟K仍要合并（盘中「形成中」根
                # 随抓取更新——早退会冻结盘中 30 分钟数据，2026-11-28 实证修复）
                day_row = {"code": code, "market": market, "ok": True,
                           "msg": f"已是最新({last_date})，零拉取",
                           "added": 0, "repaired": 0}
            else:
                action = f"增量+{len(fresh)}" + (f"，修复占位{repaired}行" if repaired else "")
                merged = [by_date[d] for d in sorted(by_date)]
                merged = _recompute_pct(merged)
                target = merged[-1]["date"]
                problems = _validate_rows(code, merged, target)
                if problems:
                    if _is_insufficient_history(problems):
                        insufficient_codes.append(code)
                        msg = f"历史不足60根({len(merged)}根)，新股暂不落盘"
                    else:
                        failed_codes.append(code)
                        msg = f"校验失败未落盘: {'; '.join(problems)}"
                    day_row = {"code": code, "market": market, "ok": False,
                               "msg": msg, "added": 0, "repaired": 0}
                else:
                    payload = {
                        "code": code, "period": "day", "market": market,
                        "saved_at": _now_shanghai().isoformat(),
                        "bar_date": target,
                        # 收盘落定标记：盘中刷新写入的行 settled=False，只有
                        # 15:00 之后写入才算收盘数据（盘后复盘/回测据此判定可信）
                        "settled": _day_bar_settled(target),
                        "rows": merged,
                    }
                    _write_cache_json(_cache_dir() / f"{market}_{code}_day.json", payload)
                    day_row = {"code": code, "market": market, "ok": True,
                               "msg": f"{action} → {len(merged)}根, 末{target}",
                               "added": len(merged) - len(old), "repaired": repaired,
                               "settled": payload["settled"]}

        # 30 分钟K：按 (date, second) 并集合并，同键以 TQ 新数据为准——既修复
        # 占位行，也让「形成中」的 30 分钟根随抓取更新（收盘后即定型）。
        # 无论日线是否「已是最新」都执行（盘中日线恒最新，早退冻结过 30 分钟根）。
        # TQ 30 分钟无当日根时（tqcenter 分钟级盘中只到上一交易日，TQ 1.3.1
        # 手册口径）→ 借平台分钟下载链（MinuteStore 当日 1m → 30 分钟桶聚合）。
        day_row["min30_added"] = None
        day_row["min30_src"] = None
        _today = _now_shanghai().strftime("%Y-%m-%d")
        if not minute:
            pass  # 全市场日K补齐：只补日线，不做 30 分钟合并（见 refresh 文档）
        elif market == "A" and sym in min30_by_symbol:
            old30 = _load_rows(code, market, period="min30")
            fields30 = min30_by_symbol[sym]
            inc30 = _extract_bars(fields30, minute=True,
                                  expected_seconds=M30_SECONDS)
            # 丢弃的伪行数（非 30 分钟刻度：TQ 盘中快照/取数时钟行）随结果回传，便于体检
            dropped30 = max(0, len(getattr(fields30["Close"], "index", [])) - len(inc30))
            if dropped30:
                day_row["min30_offgrid_dropped"] = dropped30
            # 占位行拒写（fill_data 产物：同日 8 根 OHLCV 全同 → 不能写成已覆盖）
            new_ph = set(placeholder_dates(inc30))
            if new_ph:
                inc30 = [r for r in inc30
                         if str(r.get("date"))[:10] not in new_ph]
            # 存量占位行一并剔除（历史已落盘的占位行不能继续冒充「已覆盖」）
            old_ph = set(placeholder_dates(old30))
            ph_days = new_ph | old_ph
            if ph_days:
                day_row["min30_placeholder_dropped"] = len(ph_days)
            merged30 = [r for r in old30
                        if str(r.get("date"))[:10] not in old_ph
                        and str(r.get("second", "")).zfill(6) in M30_SECONDS]
            if inc30:
                by_key = {(r.get("date", ""),
                           str(r.get("second", "")).zfill(6)): r for r in merged30}
                added30 = sum(1 for r in inc30
                              if (r["date"], str(r["second"]).zfill(6)) not in by_key)
                for r in inc30:
                    by_key[(r["date"], str(r["second"]).zfill(6))] = r
                merged30 = [by_key[k] for k in sorted(by_key)]
            if inc30 or old_ph:
                merged30 = _recompute_pct(merged30)
                problems30 = _validate_min30_rows(merged30)
                if problems30:
                    day_row["min30_added"] = None
                    day_row["min30_msg"] = f"30分钟K校验未落盘: {'; '.join(problems30)}"
                else:
                    payload30 = {
                        "code": code, "period": "min30", "market": market,
                        "saved_at": _now_shanghai().isoformat(),
                        "rows": merged30,
                    }
                    _write_cache_json(_cache_dir() / f"{market}_{code}_min30.json",
                                      payload30)
                    if inc30:
                        day_row["min30_added"] = added30
                        day_row["min30_src"] = "tq"
                    else:
                        # 仅清洗存量占位行：没有新增根，但缓存内容已变（覆盖被撤销）
                        day_row["min30_added"] = 0
            # TQ 30 分钟无当日根（tqcenter 分钟级盘中只到上一交易日）→ 分钟库回退。
            # 判据见 ``_need_min30_fallback``：按「当日已收线根数」比对，缺就往
            # 分钟库借一版，不再只看「最后一行是不是今天」。
            if _should_merge_min30(merged30, _today, force=force_min30):
                m30 = _merge_min30_from_minutes(code, market, _today)
                if m30.get("ok"):
                    day_row["min30_added"] = (day_row["min30_added"] or 0) + m30.get("added", 0)
                    day_row["min30_src"] = f"{day_row['min30_src']}+minutes"
                elif not day_row.get("min30_msg"):
                    day_row["min30_msg"] = f"当日30分钟根缺失，分钟库回退未命中: {m30.get('reason')}"
                if m30.get("placeholder_dropped"):
                    day_row["min30_placeholder_dropped"] = (
                        int(day_row.get("min30_placeholder_dropped") or 0)
                        + int(m30["placeholder_dropped"]))
        elif market == "A":
            m30 = _merge_min30_from_minutes(code, market, _today)
            if m30.get("ok"):
                day_row["min30_added"] = m30.get("added")
                day_row["min30_src"] = "minutes"
            else:
                day_row["min30_msg"] = f"30分钟K分钟库回退未命中: {m30.get('reason')}"
            if m30.get("placeholder_dropped"):
                day_row["min30_placeholder_dropped"] = int(m30["placeholder_dropped"])
        results.append(day_row)
        if day_row["ok"]:
            n_ok += 1

    # 30 分钟结果汇总（2026-12-02）：整批失败/伪行丢弃/占位丢弃不能只散落在
    # 逐票 results 里——调度与复盘要能在一个字段上判定，并写进日志与留档。
    min30_src_count: Dict[str, int] = {}
    offgrid_total = 0
    placeholder_total = 0
    min30_written = 0
    for row in results:
        if row.get("market") != "A":
            continue
        src = row.get("min30_src")
        min30_src_count[str(src)] = min30_src_count.get(str(src), 0) + 1
        offgrid_total += int(row.get("min30_offgrid_dropped") or 0)
        placeholder_total += int(row.get("min30_placeholder_dropped") or 0)
        if src:
            min30_written += 1

    # 历史不足 60 根的新股属「不适用 60 根门槛」，不计入刷新失败分母；
    # 由此整批 ok 只取决于可判定标的，清洗计数与真实失败分开表述，避免误报数据错误。
    eligible = len(scope) - len(insufficient_codes)
    parts = [f"完成 {n_ok}/{eligible}"]
    if insufficient_codes:
        parts.append(f"新股历史不足60根跳过{len(insufficient_codes)}只"
                     f"（{','.join(insufficient_codes[:5])}）")
    if failed_codes:
        parts.append(f"失败{len(failed_codes)}只（{','.join(failed_codes[:5])}）")
    if min30_error:
        parts.append(f"30分钟K失败：{min30_error}")
    out = {"ok": n_ok == eligible and n_ok > 0, "reason_code": None,
           "message": "；".join(parts),
           "insufficient_history": insufficient_codes,
           "failed_codes": failed_codes,
           "minute": bool(minute),
           "min30_ok": (min30_error is None) if minute else None,
           "results": results}
    if minute:
        out.update({
            "min30_src": min30_src_count,
            "min30_written": min30_written,
            "min30_offgrid_dropped": offgrid_total,
            "min30_placeholder_dropped": placeholder_total,
        })
        detail = [f"30分钟K写入{min30_written}只"]
        if offgrid_total:
            detail.append(f"清洗非整刻度{offgrid_total}行")
        if placeholder_total:
            detail.append(f"清洗占位{placeholder_total}日")
        out["message"] += "；" + "，".join(detail)
    if min30_error:
        out["min30_error"] = min30_error

    # 盘后落定校验（2026-11-30）：15:00 之后本轮刷新必须让「当日行」成为收盘数据。
    # 旧逻辑对同日行「量能>0 即真实历史，绝不重写」，盘后刷新会静默返回「已是最新」，
    # 缓存冻结在盘中快照（11-30: saved_at=10:01、close 13.43 而非 13.55）。
    # 这里显式复核：若当日行仍未落定 → ok=False + reason_code=day_bar_unsettled，
    # 调用方（盘后复盘/调度）据此告警并进重试槽，而不是拿盘中价算评分。
    if _now_shanghai().strftime("%H:%M") >= "15:00":
        expected = expected_latest_trading_day().isoformat()
        unsettled: List[str] = []
        for row in results:
            if not row.get("ok"):
                continue
            meta = _load_meta(row["code"], row["market"])
            rows_ = meta.get("rows") or []
            if not rows_ or str(rows_[-1].get("date"))[:10] != expected:
                continue      # 该票当日无行（停牌/未上市），不参与落定校验
            if not _row_settled(meta, expected):
                unsettled.append(str(row["code"]))
        if unsettled:
            out.update({
                "ok": False, "reason_code": "day_bar_unsettled",
                "message": (f"当日日线未按收盘落定：{len(unsettled)} 只（如 "
                            f"{','.join(unsettled[:5])}）缓存 saved_at 早于 15:00 或"
                            f"TQ 未返回收盘数据，请重试刷新后再复盘"),
                "unsettled": unsettled,
            })
    return out


def intraday(codes: Optional[List[str]] = None,
             include_forming: bool = False,
             expected_bar: Optional[str] = None,
             confirm_mode: Optional[str] = None) -> Dict[str, Any]:
    """盘中 30 分钟入场确认（30分MACD金叉 + 底分型，vendored min30_entry_check）。

    与 vendored ``main.py intraday`` 同口径：默认排除未收盘的当前 30 分钟根
    （防盘中假信号）；判据在干净子进程运行（core 包名隔离）。报告中的
    「python tools/fetch_min30.py / python main.py intraday」工作流由此端点
    承接——数据走平台 TQ（refresh 的 30 分钟增量），判定走本函数。

    ``expected_bar``（"14:30"）时要求最后一根已收线根就是它，否则逐票标
    ``stale_bar`` 不下结论（14:30 收线那一刻的判定不能用上一根顶替）。

    ``confirm_mode``（2026-12-02；2026-12-16 扩四档）：显式指定四档之一
    （``last_bar`` / ``any_bar`` / ``state_bar`` / ``alive_bar``，白名单取
    ``chan_confirm_mode.MODES`` 单一出口）；不传时由 ``run_intraday`` 按
    ``chan.confirm_mode`` 热读，并在返回体 ``confirm_mode`` 回显本次实际口径，
    避免「接口按一套、页面以为另一套」。
    """
    code_list = [norm_code(c) for c in (codes or []) if str(c).strip()]
    if not code_list:
        return {"ok": False, "rows": [], "missing": [],
                "error": "未指定 codes（当日命令单代码或候选池代码）"}
    mode = str(confirm_mode or "").strip()
    from .chan_confirm_mode import MODES as _CONFIRM_MODES
    if mode not in _CONFIRM_MODES:
        mode = None
    try:
        result = run_intraday(codes=code_list, include_forming=include_forming,
                              expected_bar=expected_bar,
                              confirm_mode=mode)
    except RuntimeError as exc:
        return {"ok": False, "rows": [], "missing": [], "error": str(exc)[-400:]}
    rows = result.get("rows") or []
    stale = [r["code"] for r in rows if r.get("stale")]
    triggered = [r["code"] for r in rows if r.get("entry_ok")]
    result.setdefault("missing", [])
    result["confirm_mode"] = (mode
                              or next((r.get("confirm_mode") for r in rows
                                       if r.get("confirm_mode")), None)
                              or "last_bar")
    result["n_checked"] = len(rows)
    result["n_triggered"] = len(triggered)
    result["triggered"] = triggered
    result["stale"] = stale
    result["ok"] = True
    return result


def _limit_prices(code: str, day: str, name: Optional[str] = None) -> Optional[Dict[str, float]]:
    """当日涨停/跌停价（按前一交易日收盘 × 板块幅度；取不到返回 None）。

    幅度复用实盘同一份 ``limit_ratio_for``（ST 5% / 创业板科创板 20% / 北交所
    30% 与主链一致），这里只做「是否一字封板」的识别，不参与任何下单定价。
    """
    prev = 0.0
    try:
        daily = [r for r in _load_rows(code, "A", period="day")
                 if str(r.get("date"))[:10] < str(day)[:10]]
        if daily:
            prev = float(daily[-1].get("close") or 0)
    except (TypeError, ValueError, OSError):
        prev = 0.0
    if prev <= 0:
        return None
    try:
        from core.engine.market_rules import limit_ratio_for
        ratio = float(limit_ratio_for(norm_code(code), name=name))
    except Exception:  # noqa: BLE001  幅度取不到按主板 10% 估（只影响识别，不影响下单）
        ratio = 0.10
    return {"prev_close": round(prev, 3),
            "up": round(prev * (1 + ratio), 2),
            "down": round(prev * (1 - ratio), 2)}


def tradability(code: str, day: Optional[str] = None,
                name: Optional[str] = None) -> Dict[str, Any]:
    """当日可成交性识别（停牌 / 一字涨跌停）：只读缓存，绝不触发 TQ。

    判据（数据来自当日 30 分钟根，与 14:30 判定同一份缓存）：

    - **停牌**：当日 30 分钟根全无，或全部 ``volume`` 为 0；
    - **一字涨停/跌停**：当日每根都无振幅（``high == low``）且收盘贴在涨停价 /
      跌停价上——开盘即封板，当天买不到（涨停）/ 卖不出（跌停）。

    三态返回，避免「数据没到」被当成「停牌」误杀：
    ``known=False`` = 当日数据未落库，未判定（调用方按原流程继续，由收线根
    新鲜度闸负责）；``known=True, tradable=False`` = 已确认当日不可成交。
    """
    c6 = norm_code(code or "")
    d = str(day or _now_shanghai().date().isoformat())[:10]
    bars: List[dict] = []
    try:
        bars = [r for r in _load_rows(c6, "A", period="min30")
                if str(r.get("date"))[:10] == d]
    except (OSError, ValueError, TypeError):
        bars = []
    if not bars:
        return {"code": c6, "day": d, "known": False, "tradable": True,
                "kind": "unknown",
                "reason": "当日无 30 分钟数据（未落库或非交易日），未判定停牌/一字板"}
    total_vol = 0.0
    for r in bars:
        try:
            total_vol += float(r.get("volume") or 0)
        except (TypeError, ValueError):
            continue
    if total_vol <= 0:
        return {"code": c6, "day": d, "known": True, "tradable": False,
                "kind": "suspend",
                "reason": "当日成交量为 0（停牌），当日不可成交，不下单、不追价"}
    try:
        highs = [float(r.get("high") or 0) for r in bars]
        lows = [float(r.get("low") or 0) for r in bars]
        last_close = float(bars[-1].get("close") or 0)
    except (TypeError, ValueError):
        return {"code": c6, "day": d, "known": False, "tradable": True,
                "kind": "unknown", "reason": "当日 30 分钟根缺少开高低收，未判定"}
    sealed = all(h > 0 and abs(h - l) < 0.005 for h, l in zip(highs, lows))
    limit = _limit_prices(c6, d, name)
    if sealed and limit and last_close > 0:
        if last_close >= limit["up"] - 0.005:
            return {"code": c6, "day": d, "known": True, "tradable": False,
                    "kind": "limit_up_sealed", "limit": limit,
                    "reason": ("一字涨停封板（当日无振幅、收在涨停价 %.2f），"
                               "开盘即封板买不到，当日不可成交" % limit["up"])}
        if last_close <= limit["down"] + 0.005:
            return {"code": c6, "day": d, "known": True, "tradable": False,
                    "kind": "limit_down_sealed", "limit": limit,
                    "reason": ("一字跌停封板（当日无振幅、收在跌停价 %.2f），"
                               "卖不出，当日不可成交" % limit["down"])}
    return {"code": c6, "day": d, "known": True, "tradable": True,
            "kind": None, "reason": "", "limit": limit}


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
    # 末行分布（2026-12-10）：`target` 取**最新**一份文件，因此只要有 1 只票补到目标日，
    # 全局就会显示"不陈旧"——而其余票可能整批没补上。停牌/退市票天然滞后，不能据此
    # 让健康闸失败，但必须把"多少只没到 target / 差在哪"报出来，避免被单只新文件掩盖。
    at_target = sum(1 for x in last_dates if x == target)
    behind = sorted((d for d in last_dates if d != target), reverse=True)
    stale_files = len(behind)

    try:
        from .chan_engine_runner import SUBPROCESS_ENV
        from .subproc import vendor_command

        proc = subprocess.run(
            vendor_command(root, "cache_guard.py", [target]),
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
    # 当日「收盘落定」复核（2026-11-30）：末行日期对得上不代表是收盘数据——
    # 盘中刷新写下的行 saved_at 早于 15:00，量能与收盘价都还是快照。
    # 这里统计目标日仍未落定的文件数，盘后复盘据此拒绝用盘中价算评分。
    settled = True
    unsettled = 0
    if target == expected.isoformat():
        for p in _cache_dir().glob("*_day.json"):
            meta = _load_meta(p.stem.split("_")[1] if p.stem.startswith("A_") else "000001",
                              p.stem.split("_")[0])
            rows_ = meta.get("rows") or []
            if not rows_ or str(rows_[-1].get("date"))[:10] != target:
                continue
            if not _row_settled(meta, target):
                unsettled += 1
        settled = unsettled == 0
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
        "files_at_target": at_target,
        "files_stale": stale_files,
        "files_stale_sample": behind[:5],
        "guard_ok": guard_ok,
        "guard_output": guard_output,
        "settled": settled,
        "unsettled_files": unsettled,
    }
