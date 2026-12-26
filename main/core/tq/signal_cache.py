"""回测 signal_cache 磁盘复用缓存（2026-12-26）。

背景：``FormulaCache`` 只缓存 TQ 原始返回（全历史 3957 只 × 3 线 × 7218 日 ≈
8467 万条 dict，压缩 118MB），命中后仍需 30~55s 反序列化，再由
``_convert_formula_output`` 逐条解析日期、数值并重建千万级 signal_cache 字典
（实测 930s，占数据准备 60%）。本模块缓存``转换完成后的 signal_cache 与诊断``，
同池同区间重跑直接跳过原始返回解码、日期解析、数值转换与字典重建。

缓存维度（全量入键，任一变化即 miss）：
``(公式名/参数/内容指纹, 周期, 股票并集, 区间, 复权方式, 对齐档位,
[(strategy_id, 该策略股票集)])``。公式内容指纹确保同名公式改写后不误命中。

失效策略与 ``FormulaCache`` 同口径：
- 闭区间（end < 今天）：历史已定型，长期有效；
- 含当日（end >= 今天）：按 ``today_ttl_seconds`` 依写入时钟失效。

安全边界：
- 仅缓存 ``diagnostics.errors`` 为空的成功转换结果；
- 任何读写/反序列化失败只记 warning 并视作未命中（回退完整链路，绝不中断回测）；
- 原子写 + 按 mtime LRU 淘汰；pickle + zlib(level=1) 保真保留 datetime/int。

配置（``config.yaml``；未配置该节默认关闭，避免测试间 mock 公式互相污染；
生产启用设 ``enabled: true``，或设 ``TQ_SIGNAL_CACHE_ENABLED=1`` 强制开启）::

    backtest:
      signal_cache:
        enabled: true
        dir: data/signal_cache
        today_ttl_seconds: 300
        max_entries: 60
        max_size_mb: 4096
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


class SignalCache:
    """信号字典缓存：影响转换的全部参数指纹 → 单个压缩 pickle 文件。"""

    def __init__(
        self,
        base_dir: str,
        *,
        today_ttl_seconds: float = 300.0,
        max_entries: int = 60,
        max_size_mb: float = 4096.0,
        clock=None,
    ) -> None:
        self.base_dir = Path(base_dir)
        self.today_ttl_seconds = max(0.0, float(today_ttl_seconds))
        self.max_entries = max(1, int(max_entries))
        self.max_size_mb = max(1.0, float(max_size_mb))
        self._clock = clock or datetime.now
        self._lock = threading.Lock()

    @classmethod
    def from_config(cls, cfg: Optional[dict] = None) -> Optional["SignalCache"]:
        """读配置构造；未启用/配置异常 → None（调用方按无缓存处理）。"""
        env = os.environ.get("TQ_SIGNAL_CACHE_ENABLED")
        if env is not None and str(env).strip().lower() in ("0", "false", "no", "off"):
            return None
        force_on = env is not None and str(env).strip().lower() in ("1", "true", "yes", "on")
        if cfg is None:
            try:
                from ..config import load_config
                cfg = load_config()
            except Exception:  # noqa: BLE001 — 配置读取失败按未启用
                logger.warning("signal cache: 配置读取失败，按未启用处理", exc_info=True)
                return None
        section = ((cfg or {}).get("backtest") or {}).get("signal_cache") or {}
        if not isinstance(section, dict) or not (bool(section.get("enabled", False)) or force_on):
            return None
        base_dir = str(section.get("dir") or "data/signal_cache")
        try:
            from core.runtime import data_path
            base_dir = str(data_path(base_dir))
        except Exception:  # noqa: BLE001 — 兜底原路径
            pass
        try:
            ttl = float(section.get("today_ttl_seconds", 300))
            max_entries = int(section.get("max_entries", 60))
            max_size_mb = float(section.get("max_size_mb", 4096))
        except (TypeError, ValueError):
            ttl, max_entries, max_size_mb = 300.0, 60, 4096.0
        return cls(base_dir, today_ttl_seconds=ttl,
                   max_entries=max_entries, max_size_mb=max_size_mb)

    def load(self, key_payload: dict, end_time: str) -> Optional[dict]:
        """命中返回 {'entries': {...}, 'diag': {...}, 'align_sink': [...]}；否则 None。"""
        path = self._path(key_payload)
        if not path.is_file():
            return None
        try:
            payload = pickle.loads(zlib.decompress(path.read_bytes()))
            if not isinstance(payload, dict) or payload.get("v") != _SCHEMA:
                return None
            if self._includes_today(end_time):
                ts = payload.get("ts")
                if not isinstance(ts, (int, float)):
                    ts = path.stat().st_mtime
                if self._clock().timestamp() - ts > self.today_ttl_seconds:
                    return None
            entries = payload.get("entries")
            if not isinstance(entries, dict):
                return None
            return {
                "entries": entries,
                "diag": payload.get("diag") or {},
                "align_sink": payload.get("align_sink") or [],
            }
        except Exception:  # noqa: BLE001 — 损坏缓存按未命中
            logger.warning("signal cache: 读取失败 %s", path, exc_info=True)
            return None

    def store(
        self, key_payload: dict, end_time: str,
        entries_by_strat: Dict[int, dict], diag_by_strat: dict,
        align_sink: Optional[list] = None,
    ) -> bool:
        """成功转换结果落盘；任何异常只告警并返回 False。"""
        path = self._path(key_payload)
        tmp = path.with_name(
            "%s.%d.%d%s" % (path.stem, os.getpid(), threading.get_ident(), _TMP_SUFFIX))
        try:
            blob = zlib.compress(
                pickle.dumps(
                    {
                        "v": _SCHEMA,
                        "ts": self._clock().timestamp(),
                        "end": str(end_time),
                        "entries": entries_by_strat,
                        "diag": diag_by_strat,
                        "align_sink": align_sink or [],
                    },
                    protocol=pickle.HIGHEST_PROTOCOL),
                level=1)
            with self._lock:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp.write_bytes(blob)
                os.replace(tmp, path)
                self._prune_locked()
            return True
        except Exception:  # noqa: BLE001 — 缓存故障绝不中断回测
            logger.warning("signal cache: 写入失败 %s", path, exc_info=True)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return False

    # ---------------- 内部：键 / 有效期 / 淘汰 ----------------
    @staticmethod
    def _key(key_payload: dict) -> str:
        canonical = json.dumps(
            key_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha1(canonical.encode("utf-8")).hexdigest()

    def _path(self, key_payload: dict) -> Path:
        return self.base_dir / (self._key(key_payload) + _EXT)

    def _includes_today(self, end: str) -> bool:
        try:
            end_date = datetime.strptime(str(end), "%Y%m%d").date()
        except (TypeError, ValueError):
            return True
        return end_date >= self._clock().date()

    def _prune_locked(self) -> None:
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


_default_cache: Optional[SignalCache] = None


def default_signal_cache() -> Optional[SignalCache]:
    """惰性单例，配置读取失败/未启用返回 None。"""
    global _default_cache
    if _default_cache is None:
        _default_cache = SignalCache.from_config()
    return _default_cache


def set_default_cache(cache: Optional[SignalCache]) -> None:
    """测试注入点：置 None 时下次惰性重建。"""
    global _default_cache
    _default_cache = cache
