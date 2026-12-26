"""TQFormula.compute 原始输出磁盘复用缓存（2026-12-26）。

背景：历史回测中 TQ 公式计算占总耗时约 87%（#4：1791s / 2057s），且改资金、
仓位、风控、退出参数重跑时同一 (公式, 周期, 股票集合, 时间区间) 每次都被
全量重算。这里只缓存 ``formula_process_mul_zb`` 的**原始返回**，信号转换、
诊断、对齐与引擎链路零改动。

缓存键：``(formula_name, formula_arg, sorted(set(stocks)), period, count,
dividend_type, start_time, end_time, return_count, return_date)`` 的 SHA1。
仅对显式给出 ``start_time`` 与 ``end_time`` 的请求启用——实盘收盘复核 /
API 试算不传时间，自动绕过缓存，绝不读到旧行情。

失效策略（与 ``KlineCache`` 同口径）：
- 闭区间（``end < 今天``）：历史数据已定型，长期有效；
- 含当日（``end >= 今天``）：当日仍在变化，按 ``today_ttl_seconds`` 依写入时
  记录的时钟时间戳失效，过期重算覆盖（文件 mtime 仅用于 LRU 淘汰）。

安全边界：
- 只缓存 ``ErrorId == 0`` 的成功结果，错误/部分结果不落盘；
- 任何读写/反序列化失败只记 warning 并视作未命中（回退 TQ 实时计算，
  绝不中断回测或实盘）；
- 写文件走临时文件 + ``os.replace`` 原子替换，并发写同 key 不读半截文件；
- 按 mtime 淘汰最旧条目（``max_entries`` / ``max_size_mb``），防磁盘膨胀；
- 使用 pickle + zlib(level=1) 保真压缩，保留 TQ 原始数值类型（Decimal/NaN 等）。

配置（``config.yaml``，缺省启用；关掉设 ``enabled: false`` 或环境变量
``TQ_FORMULA_CACHE_ENABLED=0``）::

    backtest:
      formula_cache:
        enabled: true
        dir: data/formula_cache
        today_ttl_seconds: 300
        max_entries: 120
        max_size_mb: 2048
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import pickle
import threading
import zlib
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_SCHEMA = 1
_TMP_SUFFIX = ".tmp"
_EXT = ".pklz"


class FormulaCache:
    """公式原始输出缓存：计算参数全量指纹 → 单个压缩 pickle 文件。"""

    def __init__(
        self,
        base_dir: str,
        *,
        today_ttl_seconds: float = 300.0,
        max_entries: int = 120,
        max_size_mb: float = 2048.0,
        clock=None,
    ) -> None:
        self.base_dir = Path(base_dir)
        self.today_ttl_seconds = max(0.0, float(today_ttl_seconds))
        self.max_entries = max(1, int(max_entries))
        self.max_size_mb = max(1.0, float(max_size_mb))
        self._clock = clock or datetime.now
        self._lock = threading.Lock()

    @classmethod
    def from_config(cls, cfg: Optional[dict] = None) -> Optional["FormulaCache"]:
        """读配置构造；未启用/配置异常 → None（调用方按无缓存处理）。"""
        env = os.environ.get("TQ_FORMULA_CACHE_ENABLED")
        if env is not None and str(env).strip().lower() in ("0", "false", "no", "off"):
            return None
        if cfg is None:
            try:
                from ..config import load_config
                cfg = load_config()
            except Exception:  # noqa: BLE001 — 配置读取失败按无缓存
                logger.warning("formula cache: 配置读取失败，按未启用处理", exc_info=True)
                return None
        section = ((cfg or {}).get("backtest") or {}).get("formula_cache") or {}
        if not isinstance(section, dict) or not bool(section.get("enabled", True)):
            return None
        base_dir = str(section.get("dir") or "data/formula_cache")
        # 相对目录统一锚到运行期数据目录（源码=main/data，打包=app_root/data），
        # 与 KlineCache.from_config 同口径，不依赖进程 cwd。
        try:
            from core.runtime import data_path
            base_dir = str(data_path(base_dir))
        except Exception:  # noqa: BLE001 — 兜底原路径
            pass
        try:
            ttl = float(section.get("today_ttl_seconds", 300))
            max_entries = int(section.get("max_entries", 120))
            max_size_mb = float(section.get("max_size_mb", 2048))
        except (TypeError, ValueError):
            ttl, max_entries, max_size_mb = 300.0, 120, 2048.0
        return cls(base_dir, today_ttl_seconds=ttl,
                   max_entries=max_entries, max_size_mb=max_size_mb)

    # ---------------- 对外入口 ----------------
    def load(
        self, formula_name: str, formula_arg: str, stocks: list, period: str,
        count: int, dividend_type: int, start_time: str, end_time: str,
        return_count: int, return_date: bool,
    ) -> Optional[dict]:
        """命中返回原始 raw dict；未命中/过期/损坏均返回 None。"""
        path = self._path(formula_name, formula_arg, stocks, period, count,
                          dividend_type, start_time, end_time,
                          return_count, return_date)
        if not path.is_file():
            return None
        try:
            payload = pickle.loads(zlib.decompress(path.read_bytes()))
            if not isinstance(payload, dict) or payload.get("v") != _SCHEMA:
                return None
            raw = payload.get("raw")
            if not isinstance(raw, dict):
                return None
            err = raw.get("ErrorId")
            if err is not None and str(err) != "0":
                return None
            if self._includes_today(end_time):
                ts = payload.get("ts")
                if not isinstance(ts, (int, float)):
                    ts = path.stat().st_mtime
                if self._clock().timestamp() - ts > self.today_ttl_seconds:
                    return None
            return raw
        except Exception:  # noqa: BLE001 — 损坏缓存按未命中
            logger.warning("formula cache: 读取失败 %s", path, exc_info=True)
            return None

    def store(
        self, raw: dict, formula_name: str, formula_arg: str, stocks: list,
        period: str, count: int, dividend_type: int, start_time: str,
        end_time: str, return_count: int, return_date: bool,
    ) -> bool:
        """仅成功结果落盘；写失败只告警并返回 False。"""
        if not isinstance(raw, dict):
            return False
        err = raw.get("ErrorId")
        if err is not None and str(err) != "0":
            return False
        path = self._path(formula_name, formula_arg, stocks, period, count,
                          dividend_type, start_time, end_time,
                          return_count, return_date)
        tmp = path.with_name(
            "%s.%d.%d%s" % (path.stem, os.getpid(), threading.get_ident(), _TMP_SUFFIX))
        try:
            blob = zlib.compress(
                pickle.dumps(
                    {"v": _SCHEMA, "ts": self._clock().timestamp(), "raw": raw},
                    protocol=pickle.HIGHEST_PROTOCOL),
                level=1)
            with self._lock:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp.write_bytes(blob)
                os.replace(tmp, path)
                self._prune_locked()
            return True
        except Exception:  # noqa: BLE001 — 缓存故障绝不中断回测
            logger.warning("formula cache: 写入失败 %s", path, exc_info=True)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return False

    # ---------------- 内部：键 / 有效期 / 淘汰 ----------------
    def _key(
        self, formula_name: str, formula_arg: str, stocks: list, period: str,
        count: int, dividend_type: int, start_time: str, end_time: str,
        return_count: int, return_date: bool,
    ) -> str:
        payload = [
            str(formula_name), str(formula_arg), sorted({str(c) for c in stocks}),
            str(period), int(count), int(dividend_type),
            str(start_time), str(end_time), int(return_count), bool(return_date),
        ]
        digest = hashlib.sha1(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return digest

    def _path(self, *args) -> Path:
        return self.base_dir / (self._key(*args) + _EXT)

    def _includes_today(self, end: str) -> bool:
        """区间是否含当日；无法解析 end 时按含当日处理（保守走 TTL）。"""
        try:
            end_date = datetime.strptime(str(end), "%Y%m%d").date()
        except (TypeError, ValueError):
            return True
        return end_date >= self._clock().date()

    def _prune_locked(self) -> None:
        """按 mtime 淘汰最旧条目，控制条目数与总字节数（调用方已持 self._lock）。"""
        try:
            entries = sorted(
                self.base_dir.glob("*" + _EXT), key=lambda p: p.stat().st_mtime)
        except OSError:
            return
        limit_bytes = self.max_size_mb * 1024 * 1024
        total = sum(p.stat().st_size for p in entries)
        remove = set()
        while len(entries) - len(remove) > self.max_entries or total > limit_bytes:
            if not entries or len(remove) >= len(entries):
                break
            victim = entries[len(remove)]
            remove.add(victim)
            total -= victim.stat().st_size
        for victim in remove:
            try:
                victim.unlink(missing_ok=True)
            except OSError:
                pass
