"""J6：回测 K 线本地 parquet 增量缓存（默认关闭，开启后对回测透明）。

2026-12-26 重构为「按 (code, period, dividend) 存全序列、区间按需切片」：
旧版 key 含 start/end，改区间或预热窗口即全 miss，且每次按股票写 3957 个
小 parquet、_frames_to_raw 逐字段逐列 reindex，直接开启收益有限甚至反效果。
新版每个 (code, period, dividend) 只有一个全序列文件：
- 取数后按 code 增量合并（新值覆盖同 dt，区间外历史行保留）；
- 读取时按 [start, end] 切片；所有股票时间轴一致时直接构造 DataFrame，
  无需逐列 reindex，仅在停牌/上市导致时间轴不一致时走向量化 reindex；
- 改回测区间、改资金/仓位/风控参数、改预热根数不再导致全量 miss。

失效策略（与 FormulaCache / 旧版同口径）：
- 闭区间（``end < 今天``）：行情已定型，长期有效，不设过期；
- 含当日（``end >= 今天``）：当日数据仍在变化，按 ``today_ttl_seconds``
  （默认 300 秒）按文件 mtime 失效，过期即重拉并增量覆盖。

安全边界：
- 任何读写失败只记 warning 并视为未命中（回测回退 TQ 实时取数，绝不让缓存
  故障中断回测）；
- 写文件走每 key 线程锁 + 临时文件 + ``os.replace`` 原子替换；
- 值按字符串原样保存（TQ 真机 Volume/Amount 可能是 str、价格为 Decimal），
  重建后仍由既有 ``_to_decimal`` / ``_to_int`` 规整，口径与不缓存逐字一致。

配置（``config.yaml``）::

    backtest:
      kline_cache:
        enabled: false            # 读穿透（全量复用）：默认关闭，正常回测每次取新数据
        resume_enabled: true      # 断点续跑检查点：默认开启，取数每成功单元即落盘，
                                  # 通道中断后重跑只补缺失股票；不改变正常回测取数口径
        dir: data/kline_cache
        today_ttl_seconds: 300
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional

import pandas as pd
import polars as pl

from ..config import load_config

logger = logging.getLogger(__name__)

FIELDS = ("Open", "High", "Low", "Close", "Volume", "Amount")

# 临时文件后缀：同 key 并发写互不覆盖（进程内线程 + pid 隔离由调用方提供）。
_TMP_SUFFIX = ".tmp"


class KlineCache:
    """全序列 parquet 缓存：``(code, period, dividend_type)`` → 单文件。"""

    def __init__(
        self,
        base_dir: str,
        *,
        today_ttl_seconds: float = 300.0,
        clock=None,
        read_through_enabled: bool = True,
        resume_enabled: bool = True,
    ) -> None:
        self.base_dir = Path(base_dir)
        self.today_ttl_seconds = max(0.0, float(today_ttl_seconds))
        self._clock = clock or datetime.now
        self.read_through_enabled = bool(read_through_enabled)
        self.resume_enabled = bool(resume_enabled)
        self._lock = threading.Lock()
        self._key_locks: Dict[str, threading.Lock] = {}

    @classmethod
    def from_config(cls, cfg: Optional[dict] = None) -> Optional["KlineCache"]:
        """读配置构造；读穿透与续跑检查点全关/配置异常 → None。"""
        if cfg is None:
            try:
                cfg = load_config()
            except Exception:  # noqa: BLE001 — 配置读取失败按无缓存
                logger.warning("kline cache: 配置读取失败，按未启用处理", exc_info=True)
                return None
        section = ((cfg or {}).get("backtest") or {}).get("kline_cache") or {}
        if not isinstance(section, dict):
            return None
        read_through = bool(section.get("enabled", False))
        resume = bool(section.get("resume_enabled", True))
        if not (read_through or resume):
            return None
        base_dir = str(section.get("dir") or "data/kline_cache")
        # 相对目录统一锚到运行期数据目录（源码=main/data，打包=app_root/data），
        # 不再依赖进程 cwd（否则从不同目录启动会分裂出多份缓存）。
        from core.runtime import data_path
        base_dir = str(data_path(base_dir))
        try:
            ttl = float(section.get("today_ttl_seconds", 300))
        except (TypeError, ValueError):
            ttl = 300.0
        return cls(base_dir, today_ttl_seconds=ttl,
                   read_through_enabled=read_through, resume_enabled=resume)

    # ---------------- 取数入口 ----------------
    def load_period(
        self,
        stocks: list,
        period: str,
        start: str,
        end: str,
        dividend_type: str,
    ) -> Optional[dict]:
        """读一个周期的指定区间；任一股票缺失/过期/切片为空 → None（整体重拉）。"""
        raw, missing = self.load_period_partial(
            stocks, period, start, end, dividend_type)
        return None if missing else raw

    def load_period_partial(
        self,
        stocks: list,
        period: str,
        start: str,
        end: str,
        dividend_type: str,
    ) -> tuple:
        """按股票粒度读缓存，返回 ``(raw, missing_codes)``。

        ``raw`` 结构与 ``TQData.get_history_raw`` 单周期一致：
        ``{field: pandas.DataFrame(index=时间戳, columns=股票代码)}``；
        ``missing_codes`` 是未缓存/过期/切片为空的代码，供断点续跑只补这些股票。
        """
        start_dt, end_dt = _parse_day(start), _parse_day(end)
        if start_dt is None or end_dt is None or end_dt < start_dt:
            return {}, [str(c) for c in (stocks or [])]
        frames: Dict[str, pl.DataFrame] = {}
        missing: list = []
        for code in stocks:
            frame = self._read(code, period, dividend_type)
            if frame is not None and self._fresh(code, period, dividend_type, end):
                sliced = frame.filter(
                    (pl.col("dt") >= start_dt) & (pl.col("dt") <= end_dt))
                if sliced.height > 0:
                    frames[str(code)] = sliced
                    continue
            missing.append(str(code))
        return (_frames_to_raw(frames) if frames else {}), missing

    def store_period(
        self,
        raw: dict,
        stocks: list,
        period: str,
        start: str,
        end: str,
        dividend_type: str,
    ) -> None:
        """把本次取数按 (code, period, dividend) 增量合并落盘（失败只告警）。"""
        close_df = (raw or {}).get("Close")
        if close_df is None or len(getattr(close_df, "index", [])) == 0:
            return
        timestamps = list(close_df.index)
        if not timestamps:
            return
        dt_values = [_to_datetime(ts) for ts in timestamps]
        for code in stocks:
            columns = {"dt": dt_values}
            usable = True
            has_value = False
            for field in FIELDS:
                frame = raw.get(field)
                if frame is None or code not in getattr(frame, "columns", []):
                    usable = False
                    break
                cells = [_cell(v) for v in frame.loc[timestamps, code].tolist()]
                columns[field] = cells
                has_value = has_value or any(c is not None for c in cells)
            # 通道争用/停牌返回的全 NaN 空壳列不入缓存，否则续跑会误认已取到
            if not usable or not has_value:
                continue
            new_frame = pl.DataFrame(
                columns, schema_overrides={"dt": pl.Datetime("us")})
            self._merge_write(code, period, dividend_type, new_frame)

    # ---------------- 内部：路径/有效期 ----------------
    def _key(self, code: str, period: str, dividend_type: str) -> str:
        raw = "|".join([str(code), str(period), str(dividend_type)])
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()

    def _path(self, code: str, period: str, dividend_type: str) -> Path:
        return self.base_dir / (self._key(code, period, dividend_type) + ".parquet")

    def _key_lock(self, path: Path) -> threading.Lock:
        with self._lock:
            lock = self._key_locks.get(str(path))
            if lock is None:
                lock = threading.Lock()
                self._key_locks[str(path)] = lock
            return lock

    def _fresh(self, code: str, period: str, dividend_type: str, end: str) -> bool:
        try:
            mtime = self._path(code, period, dividend_type).stat().st_mtime
        except OSError:
            return False
        if not self._includes_today(end):
            return True
        return (self._clock().timestamp() - mtime) <= self.today_ttl_seconds

    def _includes_today(self, end: str) -> bool:
        """区间是否含当日；无法解析 end 时按含当日处理（保守走 TTL）。"""
        try:
            end_date = datetime.strptime(str(end), "%Y%m%d").date()
        except (TypeError, ValueError):
            return True
        return end_date >= self._clock().date()

    # ---------------- 内部：读写 ----------------
    def _read(self, code: str, period: str, dividend_type: str) -> Optional[pl.DataFrame]:
        path = self._path(code, period, dividend_type)
        if not path.is_file():
            return None
        try:
            frame = pl.read_parquet(path)
        except Exception:  # noqa: BLE001 — 损坏/版本不符按未命中
            logger.warning("kline cache: 读取失败 %s", path, exc_info=True)
            return None
        if "dt" not in frame.columns or any(f not in frame.columns for f in FIELDS):
            return None
        return frame

    def _merge_write(self, code: str, period: str, dividend_type: str,
                     new_frame: pl.DataFrame) -> None:
        """读旧全序列 → 按 dt 合并（新值覆盖旧值）→ 原子替换。"""
        path = self._path(code, period, dividend_type)
        key_lock = self._key_lock(path)
        with key_lock:
            old = self._read(code, period, dividend_type)
            if old is None or old.height == 0:
                frame = new_frame.unique(subset=["dt"], keep="last").sort("dt")
            else:
                # 纵向拼接后按 dt 去重保留最后一次（= 本次新取数），再排序。
                # 旧文件中本次未覆盖的历史 dt 完整保留 → 增量补全。
                frame = pl.concat([old, new_frame], how="vertical_relaxed")
                frame = frame.unique(subset=["dt"], keep="last", maintain_order=False)
                frame = frame.sort("dt")
            tmp = path.with_name(
                "%s.%d.%d%s" % (path.stem, os.getpid(), threading.get_ident(), _TMP_SUFFIX))
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                frame.write_parquet(tmp)
                os.replace(tmp, path)
            except Exception:  # noqa: BLE001 — 缓存写失败不影响回测
                logger.warning("kline cache: 写入失败 %s", path, exc_info=True)
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass


# 进程内缓存单例：取数层每单元增量落盘需要反复获取，避免每单元重读 YAML。
_default_cache: Optional[KlineCache] = None
_default_loaded = False


def default_cache() -> Optional[KlineCache]:
    """返回进程内默认 KlineCache（配置缓存一次，与 gate_config 同口径）。"""
    global _default_cache, _default_loaded
    if not _default_loaded:
        _default_cache = KlineCache.from_config()
        _default_loaded = True
    return _default_cache


def set_default_cache(cache: Optional[KlineCache]) -> None:
    """注入/重置进程内默认缓存（供单测与运行期切换）。"""
    global _default_cache, _default_loaded
    _default_cache = cache
    _default_loaded = True


def _parse_day(s: str) -> Optional[datetime]:
    try:
        return datetime.strptime(str(s), "%Y%m%d")
    except (TypeError, ValueError):
        return None


def _to_datetime(ts) -> datetime:
    """pandas 索引时间戳 → naive datetime（与 TQ 原始索引口径一致）。"""
    try:
        return ts.to_pydatetime().replace(tzinfo=None)
    except AttributeError:
        return ts


def _cell(value) -> Optional[str]:
    """单个行情值 → 字符串（None/NaN → None），保留 TQ 原始数值表示。"""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        return None if not text or text.lower() in ("nan", "none", "null") else value
    try:
        if value != value:  # NaN
            return None
    except Exception:  # noqa: BLE001
        pass
    return str(value)


def _frames_to_raw(frames: Dict[str, pl.DataFrame]) -> dict:
    """{code: 区间切片 frame} → TQ 原始结构 {field: DataFrame(index, columns)}。

    所有股票时间轴一致时（同批取数的常态）直接按列构造，不做逐列 reindex；
    仅当停牌/上市导致时间轴不同才走向量化 reindex 补齐缺失日。
    """
    dts_by_code = {code: frame["dt"].to_list() for code, frame in frames.items()}
    uniform = len({tuple(v) for v in dts_by_code.values()}) == 1
    if uniform:
        index = pd.to_datetime(next(iter(dts_by_code.values())))
        return {
            field: pd.DataFrame(
                {code: frame[field].to_list() for code, frame in frames.items()},
                index=index)
            for field in FIELDS
        }
    all_dt = sorted(set().union(*(set(v) for v in dts_by_code.values())))
    index = pd.to_datetime(all_dt)
    raw: dict = {}
    for field in FIELDS:
        data = {}
        for code, frame in frames.items():
            series = pd.Series(
                frame[field].to_list(), index=pd.to_datetime(frame["dt"].to_list()))
            data[code] = series.reindex(index)
        raw[field] = pd.DataFrame(data, index=index)
    return raw
