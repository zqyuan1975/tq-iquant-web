"""分钟数据自有存储（SQLite，WAL）。

口径（设计稿 §4）：
- 主键 ``(code, period, bar_time)``，``bar_time`` 为 ``YYYY-MM-DD HH:MM``；
- 价格为**不复权原始价**；``volume`` 单位为**股**；
- 只写本库，绝不触碰通达信 ``vipdoc``；
- 5m 一律由 1m 聚合（``aggregate_5m``），不双写，避免两套真值；
- 13:00 不是 A 股有效 1m 标签：``upsert_bars`` 写入前统一折叠成 11:30
  （见 :func:`_fold_lunch_items`），任何来源都不应把 13:00 落库。

路径解析优先级：``TQ_MINUTE_STORE_PATH`` 环境变量 > 配置
``live.minute_download.store_path`` > ``<app_base>/data/minute_store.sqlite3``。
相对路径锚定应用根目录，规则与 ``kline_coverage_ledger.ledger_path`` 一致。
"""
from __future__ import annotations

import atexit
import json
import logging
import os
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence

logger = logging.getLogger(__name__)

STORE_FILE_NAME = "minute_store.sqlite3"
#: 3 = 增加 ``minute_day_stats``（按票×日计数，供 /health 低成本读「今天几行」）；
#: 4 = ``minute_bars`` 增列 ``quality``（bar 质量档，低质量永不覆盖高质量）。
SCHEMA_VERSION = "4"

#: bar 质量档（数值越大越可信）：0=快照合成 / 1=通达信本地 .lc1 / 2=tdx7709。
#: 快照 bar 无 amount、close 是该分钟最后采样价，且存在源端冻结问题 → 只做
#: 缺口填补/影子对照，不得承担 1m/5m 信号。
QUALITY_SNAPSHOT = 0
QUALITY_NATIVE_LC1 = 1
QUALITY_TDX7709 = 2
#: 既有写入路径（7709 下载器/回补）缺省质量；老库迁移回填同值。
DEFAULT_QUALITY = QUALITY_TDX7709
#: 读层最低可判定质量：低于该值的行不得当作定型 bar 参与判定。
MIN_JUDGEABLE_QUALITY = QUALITY_NATIVE_LC1
#: 快照落库行 ``source`` 标注（与 quality=0 同口径，便于库内区分来源）。
SNAPSHOT_SOURCE = "snapshot_synth"

#: 条件覆盖：低质量永不覆盖高质量（幂等键不变，重放安全）。
_QUALITY_GUARDED_UPDATE = (
    "ON CONFLICT(code, period, bar_time) DO UPDATE SET "
    "open=excluded.open, high=excluded.high, low=excluded.low, "
    "close=excluded.close, volume=excluded.volume, "
    "amount=excluded.amount, source=excluded.source, "
    "quality=excluded.quality, updated_at=excluded.updated_at "
    "WHERE excluded.quality >= minute_bars.quality"
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS minute_bars (
    code       TEXT NOT NULL,
    period     TEXT NOT NULL,
    bar_time   TEXT NOT NULL,
    open       REAL,
    high       REAL,
    low        REAL,
    close      REAL,
    volume     INTEGER,
    amount     REAL,
    source     TEXT NOT NULL,
    quality    INTEGER NOT NULL DEFAULT 2,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (code, period, bar_time)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS minute_meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS minute_label_gaps (
    source             TEXT NOT NULL,
    trade_date         TEXT NOT NULL,
    code               TEXT NOT NULL,
    period             TEXT NOT NULL,
    missing_labels     TEXT NOT NULL,
    expected_total     INTEGER NOT NULL,
    actual_total       INTEGER NOT NULL,
    morning_count      INTEGER NOT NULL,
    afternoon_count    INTEGER NOT NULL,
    known_lunch_mapping INTEGER NOT NULL,
    affects_judgment   INTEGER NOT NULL,
    detail             TEXT,
    updated_at         TEXT NOT NULL,
    PRIMARY KEY (source, trade_date, code, period)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS minute_day_stats (
    code       TEXT NOT NULL,
    period     TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    bars       INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (code, period, trade_date)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_minute_day_stats_day
    ON minute_day_stats(trade_date);
"""

_LOCK = threading.Lock()


# ----------------------------------------------------------------------
# WAL 锚连接
# ----------------------------------------------------------------------
# 2026-01-02 实证（logs/core.log 2026-12-31 14:41:25~26）：实盘盘中 7709 下载器与
# ``_record_gap_ledger`` 并发写本库，同一秒内写入成功/失败交替，失败一律
# ``attempt to write a readonly database``（下载器 6 只票回补失败 + 缺根台账写入失败）。
#
# 根因：``MinuteStore`` 的 18 处 ``_connect()`` 全是「开→用→关」短连接。SQLite WAL
# 模式规定**最后一个连接关闭时 checkpoint 并删除 -wal/-shm**（本机实测：短连接
# 关闭后 sidecar 立即消失）。高并发下线程 A 的短连接关闭（自认最后连接 → 删 -shm）
# 与线程 B 新建连接（打开 -shm）竞争；Windows 删除延迟生效，待删除文件不能以读写
# 方式重新打开 → SQLite 降级只读打开 shm → 该连接标记只读 → 其后所有写报
# ``SQLITE_READONLY``。只读探测进程（selfcheck ``mode=ro``、外部核查）的开关
# 同样会触发「最后连接」清理，放大竞争窗口。
#
# 修法（SQLite 对这类问题的标准解法）：进程级 **WAL 锚连接**——首次访问某库时建
# 一个永不参与事务的空闲长连接并持有到进程退出。任何短连接关闭时都不再是「最后
# 连接」，WAL 文件不被删除/重建，竞争源头消失。空闲连接不持有任何读/写锁，不阻塞
# 他人；WAL 增长由 SQLite 自动 checkpoint（默认 1000 页/commit）约束，不会无限涨。
# 进程退出由 ``atexit`` 关锚 → 正常 checkpoint 清理；被强杀未执行时 WAL 残留，
# 下次首连接自动恢复，这是 SQLite 标准行为。
_ANCHOR_LOCK = threading.Lock()
_WAL_ANCHORS: Dict[str, sqlite3.Connection] = {}


def _anchor_key(path: Path) -> str:
    return os.path.normcase(str(Path(path).resolve()))


def _ensure_wal_anchor(path: Path) -> None:
    """保证本进程对 ``path`` 始终持有一个空闲长连接（幂等、线程安全）。"""
    key = _anchor_key(path)
    if key in _WAL_ANCHORS:
        return
    with _ANCHOR_LOCK:
        if key in _WAL_ANCHORS:  # 双检：并发首次访问只建一个
            return
        anchor = sqlite3.connect(str(path), timeout=5.0, check_same_thread=False)
        anchor.execute("PRAGMA journal_mode=WAL")
        anchor.execute("PRAGMA busy_timeout=5000")
        _WAL_ANCHORS[key] = anchor
        logger.debug("分钟库 WAL 锚连接已建立：%s", path)
        _touch_anchor_locked(anchor)


def _touch_anchor_locked(anchor: sqlite3.Connection) -> None:
    """让锚连接实际打开 -wal/-shm 句柄（调用方须已持 ``_ANCHOR_LOCK``）。

    关键细节（本机实证）：只有**持有 -wal 文件句柄**才能阻止其它连接关闭时
    checkpoint 并删除 WAL；空闲连接不持读锁，本身挡不住。而对**空库**执行
    ``PRAGMA journal_mode=WAL`` 只设内存标志、不创建 -wal，锚此时没有句柄。
    因此锚建立后读一次；库为 WAL 时这次读会打开并一直持有 -wal/-shm 句柄。
    读语句跑完即释放读标记，锚回到空闲态，不阻塞他人 checkpoint。
    """
    try:
        cur = anchor.execute("SELECT count(*) FROM sqlite_master")
        cur.fetchall()
        cur.close()
    except sqlite3.Error:  # pragma: no cover - 库损坏/句柄异常时降级为普通锚
        logger.debug("WAL 锚 touch 失败（忽略）", exc_info=True)


def _touch_wal_anchor(path: Path) -> None:
    """库刚完成首次写入（此时才持久化为 WAL）后，让锚补开 -wal 句柄。"""
    key = _anchor_key(path)
    if key not in _WAL_ANCHORS:
        return
    with _ANCHOR_LOCK:
        anchor = _WAL_ANCHORS.get(key)
        if anchor is not None:
            _touch_anchor_locked(anchor)


def _db_initialized(path: Path) -> bool:
    """库是否已有内容（主文件非空，或尚有未 checkpoint 的 -wal）。

    只对**已初始化**的库建锚：未建 schema 时读路径 ``_connect()`` 创建的 0 字节
    空库，会在短连接关闭时被 SQLite 自动删除——多条读路径以 ``path.exists()``
    作为「schema 已建」的守卫。若此时就建锚，空文件被锚持久化，后续读会误判
    为已初始化去读空表（``no such table``）。WAL 模式下刚建库、未 checkpoint 时
    主文件仍为 0 字节而数据全在 -wal，故 -wal 存在亦视为已初始化。
    """
    try:
        if path.stat().st_size > 0:
            return True
    except OSError:
        return False
    return Path(str(path) + "-wal").exists()


def wal_anchor_count() -> int:
    """当前持有的 WAL 锚数量（测试/诊断用）。"""
    return len(_WAL_ANCHORS)


def close_wal_anchors() -> int:
    """关闭全部 WAL 锚并返回关闭数量（幂等）。进程退出 / 测试清理时调用。"""
    with _ANCHOR_LOCK:
        n = len(_WAL_ANCHORS)
        for conn in _WAL_ANCHORS.values():
            try:
                conn.close()
            except sqlite3.Error:  # pragma: no cover - 已关闭/解释器收尾
                pass
        _WAL_ANCHORS.clear()
        return n


atexit.register(close_wal_anchors)


def _app_base_dir() -> Path:
    """相对路径锚定目录，规则与 ``kline_coverage_ledger._app_base_dir`` 一致。"""
    try:
        from core.db import _MAIN_DIR, app_root, use_app_root

        return app_root() if use_app_root() else Path(_MAIN_DIR)
    except Exception:  # pragma: no cover - 仅在异常环境降级
        return Path(__file__).resolve().parent.parent.parent


def default_store_path() -> Path:
    env = os.environ.get("TQ_MINUTE_STORE_PATH")
    base = _app_base_dir()
    if env:
        p = Path(env)
        return p if p.is_absolute() else base / p
    configured = None
    try:
        from core.config import load_config

        cfg = load_config()
        configured = (
            ((cfg.get("live") or {}).get("minute_download") or {})
            .get("store_path")
        )
    except Exception:  # pragma: no cover - 配置加载失败用默认路径
        configured = None
    if configured:
        p = Path(configured)
        return p if p.is_absolute() else base / p
    return base / "data" / STORE_FILE_NAME


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def normalize_bar_time(bar: dict) -> Optional[str]:
    """bar dict → ``YYYY-MM-DD HH:MM``（stime 或 bar_time 两种输入）。"""
    stime = str(bar.get("stime") or "")
    if len(stime) >= 12 and stime[:12].isdigit():
        return "%s-%s-%s %s:%s" % (
            stime[0:4], stime[4:6], stime[6:8], stime[8:10], stime[10:12])
    text = str(bar.get("bar_time") or "")
    if len(text) >= 16:
        return text[:16]
    return None


class MinuteStore:
    """分钟 K 线读写（线程安全：写串行、读各自连接）。"""

    def __init__(self, path: Optional[str | Path] = None,
                 source: str = "tdx7709") -> None:
        self.path = Path(path) if path else default_store_path()
        self.source = str(source or "tdx7709")
        self._schema_ready = False

    # ------------------------------------------------------------------
    # 连接 / schema
    # ------------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # 已初始化的库先保证 WAL 锚在位，再开短连接：短连接关闭时不再是「最后连接」，
        # 不会触发 checkpoint + 删除 -wal/-shm，消除并发重建 sidecar 的 readonly 竞争。
        # 未初始化（首次建库前）不建锚，保持读路径「空库自删」的既有语义。
        if _db_initialized(self.path):
            _ensure_wal_anchor(self.path)
        conn = sqlite3.connect(str(self.path), timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.row_factory = sqlite3.Row
        return conn

    def ensure_schema(self) -> None:
        if self._schema_ready:
            return
        with _LOCK:
            conn = self._connect()
            try:
                conn.executescript(_SCHEMA)
                self._migrate_quality_column(conn)
                conn.execute(
                    "INSERT INTO minute_meta(k, v) VALUES('schema_version', ?) "
                    "ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                    (SCHEMA_VERSION,),
                )
                self._bootstrap_day_stats(conn)
                conn.commit()
            finally:
                conn.close()
        # schema 首写刚把库持久化为 WAL 模式：此刻建锚（无条件）并 touch，让锚真正
        # 打开 -wal/-shm 句柄；之后所有短连接关闭都不再是「最后连接」。
        _ensure_wal_anchor(self.path)
        _touch_wal_anchor(self.path)
        self._schema_ready = True

    @staticmethod
    def _migrate_quality_column(conn: sqlite3.Connection) -> None:
        """老库（schema 3）补 ``quality`` 列，既有行回填 ``2``（tdx7709）。

        主键 ``(code, period, bar_time)`` 不变；``ALTER TABLE ADD COLUMN`` 带
        常量默认值，SQLite 直接给既有行填 2，不需要额外全表 UPDATE（该表量级
        数百万行，回填写一遍代价不小）。
        """
        cols = {row[1] for row in conn.execute("PRAGMA table_info(minute_bars)")}
        if "quality" in cols:
            return
        conn.execute(
            "ALTER TABLE minute_bars ADD COLUMN quality INTEGER NOT NULL "
            "DEFAULT %d" % DEFAULT_QUALITY)
        logger.info("分钟库已迁移：minute_bars 增列 quality（既有行回填 %d）",
                    DEFAULT_QUALITY)

    def _bootstrap_day_stats(self, conn: sqlite3.Connection) -> None:
        """一次性把历史数据聚合成「票×日」计数（升级后只做一次）。

        ``minute_bars`` 有 700 万行量级，按 ``bar_time`` 过滤属全索引扫描，
        不能让高频读路径（/health）承担；因此把日粒度计数物化到
        ``minute_day_stats``，写入时增量维护。聚合本身按主键顺序流式分组，
        不建临时 B 树，实测数秒级，仅在表为空且库内已有数据时执行。
        """
        try:
            if conn.execute(
                    "SELECT 1 FROM minute_day_stats LIMIT 1").fetchone():
                return
            if conn.execute(
                    "SELECT 1 FROM minute_meta WHERE k='day_stats_bootstrapped'"
            ).fetchone():
                return
            if not conn.execute("SELECT 1 FROM minute_bars LIMIT 1").fetchone():
                return
            started = time.monotonic()
            now = _now_iso()
            conn.execute(
                "INSERT OR REPLACE INTO minute_day_stats"
                "(code, period, trade_date, bars, updated_at) "
                "SELECT code, period, substr(bar_time, 1, 10), COUNT(*), ? "
                "FROM minute_bars GROUP BY code, period, substr(bar_time, 1, 10)",
                (now,),
            )
            conn.execute(
                "INSERT INTO minute_meta(k, v) "
                "VALUES('day_stats_bootstrapped', ?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v", (now,))
            logger.info("分钟库日统计已建立（用时 %.1fs）",
                        time.monotonic() - started)
        except Exception:  # noqa: BLE001 — 统计失败不影响读写主链路
            logger.warning("分钟库日统计初始化失败（下次再试）", exc_info=True)

    @staticmethod
    def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
        """表是否存在（读路径不做 ensure_schema，避免每次读都写库）。"""
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,)).fetchone()
        return row is not None

    @staticmethod
    def _has_column(conn: sqlite3.Connection, table: str,
                    column: str) -> bool:
        """列是否存在（老库未迁移时读路径据此降级，不抛「no such column」）。"""
        try:
            return any(row[1] == column
                       for row in conn.execute("PRAGMA table_info(%s)" % table))
        except sqlite3.Error:
            return False

    def _refresh_day_stats(self, conn: sqlite3.Connection, code: str,
                           period: str, days: Sequence[str],
                           now: str) -> None:
        """按票×日重算行数（写入路径，走 ``(code, period, bar_time)`` 索引）。"""
        for day in days:
            try:
                nxt = (date.fromisoformat(day) + timedelta(days=1)).isoformat()
            except ValueError:
                continue
            try:
                row = conn.execute(
                    "SELECT COUNT(1) FROM minute_bars WHERE code=? AND period=? "
                    "AND bar_time>=? AND bar_time<?",
                    (code, period, day + " 00:00", nxt + " 00:00"),
                ).fetchone()
            except sqlite3.Error:
                continue
            conn.execute(
                "INSERT INTO minute_day_stats(code, period, trade_date, bars, "
                "updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(code, period, trade_date) DO UPDATE SET "
                "bars=excluded.bars, updated_at=excluded.updated_at",
                (code, period, day, int(row[0] if row else 0), now),
            )

    # ------------------------------------------------------------------
    # 写
    # ------------------------------------------------------------------

    def upsert_bars(self, code: str, period: str,
                    bars: Iterable[dict], *,
                    quality: Optional[int] = None,
                    only_when_gap: bool = False,
                    source: Optional[str] = None) -> int:
        """幂等写入；返回实际变更的行数。单次调用一个事务。

        午休折叠在此统一出口完成（:func:`_fold_lunch_items`）：调用方（7709
        解析、快照合成、缺日/缺根回补）只管把拿到的 bar 交进来，不需要各自
        处理 11:30 / 13:00 两种标签。

        质量闸（2026-12-25）：``quality`` 缺省取 :data:`DEFAULT_QUALITY`
        （tdx7709=2），冲突更新带 ``WHERE excluded.quality >= minute_bars.quality``
        —— 低质量永不覆盖高质量（快照合成行抹不掉真 bar），同质量重放幂等。
        ``only_when_gap=True`` 时冲突直接 ``DO NOTHING``（只填缺口、不刷新已有行）。
        """
        q = DEFAULT_QUALITY if quality is None else int(quality)
        src = str(source or self.source)
        items = _prepare_items(bars)
        if not items:
            return 0
        conflict = ("ON CONFLICT(code, period, bar_time) DO NOTHING"
                    if only_when_gap else _QUALITY_GUARDED_UPDATE)
        sql = ("INSERT INTO minute_bars"
               "(code, period, bar_time, open, high, low, close, volume,"
               " amount, source, quality, updated_at) "
               "VALUES(?,?,?,?,?,?,?,?,?,?,?,?) " + conflict)
        now = _now_iso()
        code6 = str(code or "").strip()[:6]
        period = str(period or "1m")
        self.ensure_schema()
        with _LOCK:
            conn = self._connect()
            try:
                items, folded = _fold_lunch_items(conn, code6, period, items)
                _log_lunch_fold(code6, folded)
                rows = [
                    (code6, period, it["bar_time"],
                     it["open"], it["high"], it["low"], it["close"],
                     it["volume"], it["amount"], src, q, now)
                    for it in items
                ]
                before = conn.total_changes
                conn.executemany(sql, rows)
                written = conn.total_changes - before
                self._refresh_day_stats(
                    conn, code6, period, sorted({row[2][:10] for row in rows}),
                    now)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return int(written)

    def upsert_snapshot_bars(self, bars_by_code: Dict[str, Iterable[dict]], *,
                             period: str = "1m",
                             only_when_gap: bool = True) -> dict:
        """快照合成 bar 批量落库（单事务、多票，质量恒为 ``QUALITY_SNAPSHOT``）。

        与 :meth:`upsert_bars` 同一套校验与午休折叠（13:00 → 11:30，不加量），
        差异只有三点：跨多票共用一个事务（合成器每批一次提交）；``source`` 固定
        标 ``snapshot_synth``；``only_when_gap=True``（默认）时冲突 DO NOTHING，
        只补缺口、不动任何已有行（已有行可能是质量更高的真 bar）。

        返回 ``{"written": 实际写入行数, "skipped_existing": 已存在跳过行数,
        "codes": 涉及票数}``。
        """
        stats = {"written": 0, "skipped_existing": 0, "codes": 0}
        prepared: Dict[str, List[dict]] = {}
        for code, bars in (bars_by_code or {}).items():
            code6 = str(code or "").strip()[:6]
            if not code6:
                continue
            items = _prepare_items(bars)
            if items:
                prepared.setdefault(code6, []).extend(items)
        if not prepared:
            return stats
        conflict = ("ON CONFLICT(code, period, bar_time) DO NOTHING"
                    if only_when_gap else _QUALITY_GUARDED_UPDATE)
        sql = ("INSERT INTO minute_bars"
               "(code, period, bar_time, open, high, low, close, volume,"
               " amount, source, quality, updated_at) "
               "VALUES(?,?,?,?,?,?,?,?,?,?,?,?) " + conflict)
        now = _now_iso()
        period = str(period or "1m")
        self.ensure_schema()
        with _LOCK:
            conn = self._connect()
            try:
                before = conn.total_changes
                submitted = 0
                days: Dict[str, List[str]] = {}
                for code6, items in prepared.items():
                    items, folded = _fold_lunch_items(conn, code6, period, items)
                    _log_lunch_fold(code6, folded)
                    submitted += len(items)
                    rows = [
                        (code6, period, it["bar_time"],
                         it["open"], it["high"], it["low"], it["close"],
                         it["volume"], it["amount"], SNAPSHOT_SOURCE,
                         QUALITY_SNAPSHOT, now)
                        for it in items
                    ]
                    conn.executemany(sql, rows)
                    days[code6] = sorted({row[2][:10] for row in rows})
                stats["written"] = conn.total_changes - before
                stats["skipped_existing"] = max(0, submitted - stats["written"])
                stats["codes"] = len(prepared)
                for code6, day_list in days.items():
                    self._refresh_day_stats(conn, code6, period, day_list, now)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return stats

    # ------------------------------------------------------------------
    # 读
    # ------------------------------------------------------------------

    def count(self, code: str, period: str = "1m") -> int:
        if not _db_initialized(self.path):
            return 0
        # 守卫只判「库已初始化」；进 _LOCK 等待可能正在进行的 ensure_schema
        # 建表事务完成，杜绝读到 0 字节 / 未提交库（no such table）。
        with _LOCK:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT COUNT(1) AS n FROM minute_bars WHERE code=? AND period=?",
                    (str(code)[:6], str(period)),
                ).fetchone()
                return int(row["n"]) if row else 0
            finally:
                conn.close()

    def latest_bar_time(self, code: str, period: str = "1m") -> Optional[str]:
        if not _db_initialized(self.path):
            return None
        # 守卫只判「库已初始化」；进 _LOCK 等待可能正在进行的 ensure_schema
        # 建表事务完成，杜绝读到 0 字节 / 未提交库（no such table）。
        with _LOCK:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT MAX(bar_time) AS t FROM minute_bars "
                    "WHERE code=? AND period=?",
                    (str(code)[:6], str(period)),
                ).fetchone()
                return row["t"] if row and row["t"] else None
            finally:
                conn.close()

    def recent_bars(self, code: str, period: str = "1m",
                    count: int = 10, *,
                    with_meta: bool = False) -> List[dict]:
        """最近 ``count`` 根（升序）。

        ``with_meta=True`` 时额外带 ``updated_at``（该行最后一次落库时刻）与
        ``quality``（bar 质量档）——实盘优先读层据前者判断「标签 <= 墙钟」的最后
        一根是否已定型（写入发生在分钟结束前说明可能只含前半段数据），据后者把
        快照合成行（0）挡在判定之外。老库没迁移出 ``quality`` 列时按 ``2`` 兜底，
        读路径不因未迁移而失败。
        """
        if not _db_initialized(self.path):
            return []
        n = max(int(count or 0), 1)
        # 守卫只判「库已初始化」；进 _LOCK 等待可能正在进行的 ensure_schema
        # 建表事务完成，杜绝读到 0 字节 / 未提交库（no such table）。
        with _LOCK:
            conn = self._connect()
            try:
                has_quality = self._has_column(conn, "minute_bars", "quality")
                cols = "bar_time, open, high, low, close, volume, amount"
                if with_meta:
                    cols += ", updated_at" + (", quality" if has_quality else "")
                rows = conn.execute(
                    "SELECT " + cols + " FROM minute_bars WHERE code=? AND period=? "
                    "ORDER BY bar_time DESC LIMIT ?",
                    (str(code)[:6], str(period), n),
                ).fetchall()
            finally:
                conn.close()
        bars = [_row_to_bar(r) for r in reversed(rows)]
        if with_meta:
            for bar, row in zip(bars, reversed(rows)):
                bar["updated_at"] = row["updated_at"]
                bar["quality"] = (
                    int(row["quality"]) if "quality" in row.keys()
                    else DEFAULT_QUALITY)
        return bars

    def bars_between(self, code: str, period: str, start: str,
                     end: str) -> List[dict]:
        """区间读取（含端点，``YYYY-MM-DD HH:MM`` 或 ``YYYY-MM-DD``）。"""
        if not _db_initialized(self.path):
            return []
        lo = _range_bound(start, upper=False)
        hi = _range_bound(end, upper=True)
        # 守卫只判「库已初始化」；进 _LOCK 等待可能正在进行的 ensure_schema
        # 建表事务完成，杜绝读到 0 字节 / 未提交库（no such table）。
        with _LOCK:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT bar_time, open, high, low, close, volume, amount "
                    "FROM minute_bars WHERE code=? AND period=? "
                    "AND bar_time>=? AND bar_time<=? ORDER BY bar_time ASC",
                    (str(code)[:6], str(period), lo, hi),
                ).fetchall()
            finally:
                conn.close()
        return [_row_to_bar(r) for r in rows]

    def available_days(self, code: str, period: str = "1m") -> List[date]:
        """已落库的交易日（去重升序）。"""
        if not _db_initialized(self.path):
            return []
        # 守卫只判「库已初始化」；进 _LOCK 等待可能正在进行的 ensure_schema
        # 建表事务完成，杜绝读到 0 字节 / 未提交库（no such table）。
        with _LOCK:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT DISTINCT substr(bar_time, 1, 10) AS d FROM minute_bars "
                    "WHERE code=? AND period=? ORDER BY d ASC",
                    (str(code)[:6], str(period)),
                ).fetchall()
            finally:
                conn.close()
        out: List[date] = []
        for row in rows:
            try:
                out.append(date.fromisoformat(row["d"]))
            except (TypeError, ValueError):
                continue
        return out

    # ------------------------------------------------------------------
    # 源级可解释缺口台账（1m 标签缺失留档，回放按台账对齐判定次数）
    # ------------------------------------------------------------------

    def upsert_label_gaps(self, rows: Iterable[dict]) -> int:
        """写入/覆盖缺口台账行（``source+trade_date+code+period`` 唯一）。

        行字段来自 ``core.engine.live.minute_labels.audit_day``：
        ``source``/``trade_date``/``code``/``period``/``missing_labels``（列表）/
        ``expected_total``/``actual_total``（=``total``）/``morning``/``afternoon``
        （``{"count",..}``）/``known_lunch_mapping``/``affects_judgment``。
        """
        payload = []
        now = _now_iso()
        for row in rows or []:
            source = str(row.get("source") or "")
            day = str(row.get("trade_date") or "")
            code = str(row.get("code") or "")[:6]
            period = str(row.get("period") or "1m")
            if not source or not day or not code:
                continue
            morning = row.get("morning") or {}
            afternoon = row.get("afternoon") or {}
            detail = {
                "explainable": row.get("explainable") or [],
                "unexplained": row.get("unexplained") or [],
                "unexpected": row.get("unexpected") or [],
                "morning": morning,
                "afternoon": afternoon,
                "source_label": row.get("source_label"),
                "total_ok": row.get("total_ok"),
                "judgment_delta": int(row.get("total", 0)) - int(
                    row.get("expected_total", 240) or 240),
            }
            payload.append((
                source, day, code, period,
                json.dumps(row.get("missing") or [], ensure_ascii=False),
                int(row.get("expected_total") or 240),
                int(row.get("total") or row.get("actual_total") or 0),
                int(morning.get("count") or 0),
                int(afternoon.get("count") or 0),
                1 if row.get("known_lunch_mapping") else 0,
                1 if row.get("affects_judgment") else 0,
                json.dumps(detail, ensure_ascii=False),
                now,
            ))
        if not payload:
            return 0
        self.ensure_schema()
        with _LOCK:
            conn = self._connect()
            try:
                conn.executemany(
                    "INSERT INTO minute_label_gaps"
                    "(source, trade_date, code, period, missing_labels,"
                    " expected_total, actual_total, morning_count,"
                    " afternoon_count, known_lunch_mapping, affects_judgment,"
                    " detail, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(source, trade_date, code, period) DO UPDATE SET "
                    "missing_labels=excluded.missing_labels, "
                    "expected_total=excluded.expected_total, "
                    "actual_total=excluded.actual_total, "
                    "morning_count=excluded.morning_count, "
                    "afternoon_count=excluded.afternoon_count, "
                    "known_lunch_mapping=excluded.known_lunch_mapping, "
                    "affects_judgment=excluded.affects_judgment, "
                    "detail=excluded.detail, updated_at=excluded.updated_at",
                    payload,
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        return len(payload)

    def label_gaps(self, trade_date: Optional[str] = None,
                   source: Optional[str] = None, code: Optional[str] = None,
                   period: Optional[str] = None,
                   since: Optional[str] = None,
                   until: Optional[str] = None) -> List[dict]:
        """读缺口台账（可按交易日/源/代码/区间过滤，按日期与代码升序）。

        读路径不做 ``ensure_schema``：/health 与会话详情会高频读，建表/写 meta
        属于写操作，只在写入时做。
        """
        if not _db_initialized(self.path):
            return []
        clauses = []
        params: List[object] = []
        if trade_date:
            clauses.append("trade_date=?")
            params.append(str(trade_date)[:10])
        if since:
            clauses.append("trade_date>=?")
            params.append(str(since)[:10])
        if until:
            clauses.append("trade_date<=?")
            params.append(str(until)[:10])
        if source:
            clauses.append("source=?")
            params.append(str(source))
        if code:
            clauses.append("code=?")
            params.append(str(code)[:6])
        if period:
            clauses.append("period=?")
            params.append(str(period))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        # 守卫只判「库已初始化」；进 _LOCK 等待可能正在进行的 ensure_schema
        # 建表事务完成，杜绝读到 0 字节 / 未提交库（no such table）。
        with _LOCK:
            conn = self._connect()
            try:
                if not self._table_exists(conn, "minute_label_gaps"):
                    return []
                rows = conn.execute(
                    "SELECT source, trade_date, code, period, missing_labels,"
                    " expected_total, actual_total, morning_count,"
                    " afternoon_count, known_lunch_mapping, affects_judgment,"
                    " detail, updated_at FROM minute_label_gaps" + where +
                    " ORDER BY trade_date ASC, code ASC", params,
                ).fetchall()
            finally:
                conn.close()
        out: List[dict] = []
        for row in rows:
            try:
                missing = json.loads(row["missing_labels"] or "[]")
            except ValueError:
                missing = []
            try:
                detail = json.loads(row["detail"] or "{}")
            except ValueError:
                detail = {}
            out.append({
                "source": row["source"],
                "trade_date": row["trade_date"],
                "code": row["code"],
                "period": row["period"],
                "missing": missing,
                "expected_total": int(row["expected_total"]),
                "actual_total": int(row["actual_total"]),
                "morning_count": int(row["morning_count"]),
                "afternoon_count": int(row["afternoon_count"]),
                "known_lunch_mapping": bool(row["known_lunch_mapping"]),
                "affects_judgment": bool(row["affects_judgment"]),
                "detail": detail,
                "updated_at": row["updated_at"],
            })
        return out

    def label_gap_summary(self, trade_date: Optional[str] = None) -> dict:
        """台账汇总：票数、真缺口票数、影响判定票数、判定次数净差。"""
        rows = self.label_gaps(trade_date=trade_date)
        days = sorted({r["trade_date"] for r in rows})
        return {
            "rows": len(rows),
            "days": days,
            "flagged": sum(1 for r in rows if r["missing"]),
            "affects_judgment": sum(1 for r in rows if r["affects_judgment"]),
            "judgment_delta": sum(
                int(r["actual_total"]) - int(r["expected_total"]) for r in rows),
        }

    def delete_label_gaps(self, trade_date: str, *, code: Optional[str] = None,
                          source: Optional[str] = None,
                          period: Optional[str] = None) -> int:
        """删除已修好的缺口行（回补闭环：干净日不留噪声行）。"""
        if not _db_initialized(self.path):
            return 0
        clauses = ["trade_date=?"]
        params: List[object] = [str(trade_date)[:10]]
        if code:
            clauses.append("code=?")
            params.append(str(code)[:6])
        if source:
            clauses.append("source=?")
            params.append(str(source))
        if period:
            clauses.append("period=?")
            params.append(str(period))
        # 守卫只判「库已初始化」；进 _LOCK 等待可能正在进行的 ensure_schema
        # 建表事务完成，杜绝读到 0 字节 / 未提交库（no such table）。
        with _LOCK:
            conn = self._connect()
            try:
                if not self._table_exists(conn, "minute_label_gaps"):
                    return 0
                cur = conn.execute(
                    "DELETE FROM minute_label_gaps WHERE " + " AND ".join(clauses),
                    params)
                conn.commit()
                return int(cur.rowcount or 0)
            except sqlite3.Error:
                conn.rollback()
                raise
            finally:
                conn.close()

    def mark_label_gap_repaired(self, trade_date: str, code: str, *,
                                source: Optional[str] = None,
                                period: Optional[str] = None,
                                labels: Optional[Sequence[str]] = None,
                                at: Optional[str] = None) -> bool:
        """在缺口行的 ``detail`` 里记 ``repaired_at`` / ``repaired_labels``。

        不新增列、不做迁移：detail 本来就是 JSON 扩展位（设计如此）。
        """
        if not _db_initialized(self.path):
            return False
        clauses = ["trade_date=?", "code=?"]
        params: List[object] = [str(trade_date)[:10], str(code)[:6]]
        if source:
            clauses.append("source=?")
            params.append(str(source))
        if period:
            clauses.append("period=?")
            params.append(str(period))
        # 守卫只判「库已初始化」；进 _LOCK 等待可能正在进行的 ensure_schema
        # 建表事务完成，杜绝读到 0 字节 / 未提交库（no such table）。
        with _LOCK:
            conn = self._connect()
            try:
                if not self._table_exists(conn, "minute_label_gaps"):
                    return False
                row = conn.execute(
                    "SELECT detail FROM minute_label_gaps WHERE "
                    + " AND ".join(clauses), params).fetchone()
                if row is None:
                    return False
                try:
                    detail = json.loads(row["detail"] or "{}")
                except ValueError:
                    detail = {}
                if not isinstance(detail, dict):
                    detail = {}
                detail["repaired_at"] = at or _now_iso()
                detail["repaired_labels"] = list(labels or [])
                conn.execute(
                    "UPDATE minute_label_gaps SET detail=?, updated_at=? WHERE "
                    + " AND ".join(clauses),
                    [json.dumps(detail, ensure_ascii=False), _now_iso()] + params)
                conn.commit()
                return True
            except sqlite3.Error:
                conn.rollback()
                raise
            finally:
                conn.close()

    def latest_gap_day(self, source: Optional[str] = None) -> Optional[str]:
        """缺口台账里最近一个交易日（无行 → None）。"""
        if not _db_initialized(self.path):
            return None
        # 守卫只判「库已初始化」；进 _LOCK 等待可能正在进行的 ensure_schema
        # 建表事务完成，杜绝读到 0 字节 / 未提交库（no such table）。
        with _LOCK:
            conn = self._connect()
            try:
                if not self._table_exists(conn, "minute_label_gaps"):
                    return None
                if source:
                    row = conn.execute(
                        "SELECT MAX(trade_date) FROM minute_label_gaps WHERE source=?",
                        (str(source),)).fetchone()
                else:
                    row = conn.execute(
                        "SELECT MAX(trade_date) FROM minute_label_gaps").fetchone()
                return str(row[0]) if row and row[0] else None
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # 日统计（票×日行数，供 /health 低成本读「今天几行」）
    # ------------------------------------------------------------------

    def day_stats(self, trade_date: Optional[str] = None) -> dict:
        """某日汇总：``bars`` 行数 / ``codes`` 票数 / ``updated_at``。

        走物化表（``minute_day_stats``），不扫 ``minute_bars``：
        ``bar_time`` 不是主键首列，按日过滤等于全表扫描（700 万行）。
        """
        day = str(trade_date or "")[:10] or datetime.now().strftime("%Y-%m-%d")
        empty = {"trade_date": day, "bars": 0, "codes": 0, "updated_at": None}
        if not _db_initialized(self.path):
            return empty
        # 守卫只判「库已初始化」；进 _LOCK 等待可能正在进行的 ensure_schema
        # 建表事务完成，杜绝读到 0 字节 / 未提交库（no such table）。
        with _LOCK:
            conn = self._connect()
            try:
                if not self._table_exists(conn, "minute_day_stats"):
                    return empty
                row = conn.execute(
                    "SELECT COALESCE(SUM(bars), 0), COUNT(1), MAX(updated_at) "
                    "FROM minute_day_stats WHERE trade_date=?", (day,)).fetchone()
            finally:
                conn.close()
        if row is None:
            return empty
        return {
            "trade_date": day,
            "bars": int(row[0] or 0),
            "codes": int(row[1] or 0),
            "updated_at": row[2],
        }

    def latest_stats_day(self) -> Optional[Dict[str, object]]:
        """最近一个「有日统计」的交易日（库内最新数据日的低成本代理）。"""
        if not _db_initialized(self.path):
            return None
        # 守卫只判「库已初始化」；进 _LOCK 等待可能正在进行的 ensure_schema
        # 建表事务完成，杜绝读到 0 字节 / 未提交库（no such table）。
        with _LOCK:
            conn = self._connect()
            try:
                if not self._table_exists(conn, "minute_day_stats"):
                    return None
                row = conn.execute(
                    "SELECT trade_date, COALESCE(SUM(bars), 0), COUNT(1), "
                    "MAX(updated_at) FROM minute_day_stats "
                    "GROUP BY trade_date ORDER BY trade_date DESC LIMIT 1",
                ).fetchone()
            finally:
                conn.close()
        if row is None or not row[0]:
            return None
        return {
            "trade_date": str(row[0]),
            "bars": int(row[1] or 0),
            "codes": int(row[2] or 0),
            "updated_at": row[3],
        }

    def aggregate_5m(self, code: str, start: str, end: str,
                     min_bars: int = 5) -> List[dict]:
        """由 1m 聚合 5m；只输出完整桶（桶内 1m 根数 >= ``min_bars``）。

        桶锚点按整 5 分钟向下取整；标签为桶内最后一根 1m 的结束时刻。
        """
        bars = self.bars_between(code, "1m", start, end)
        buckets: dict = {}
        for bar in bars:
            try:
                t = datetime.strptime(bar["stime"][:12], "%Y%m%d%H%M")
            except (KeyError, TypeError, ValueError):
                continue
            buckets.setdefault(_bucket_start(t), []).append((t, bar))
        out = []
        for key in sorted(buckets):
            items = sorted(buckets[key], key=lambda x: x[0])
            if len(items) < max(int(min_bars), 1):
                continue
            rows = [b for _, b in items]
            label = key + timedelta(minutes=5)
            out.append({
                "stime": label.strftime("%Y%m%d%H%M%S"),
                "open": rows[0]["open"],
                "high": max(r["high"] for r in rows),
                "low": min(r["low"] for r in rows),
                "close": rows[-1]["close"],
                "volume": sum(int(r["volume"] or 0) for r in rows),
                "amount": sum(float(r["amount"] or 0.0) for r in rows),
            })
        return out


def _bucket_start(t: datetime) -> datetime:
    """1m 标签 → 所属 5m 桶的起点（上午锚 09:30、下午锚 13:00）。

    1m 标签是区间终点：09:35 的 bar 属于 [09:30, 09:35) 桶，故用
    ``(elapsed - 1) // 5`` 而非 ``elapsed // 5``。
    """
    if t.time() <= dt_time(11, 30):
        anchor = t.replace(hour=9, minute=30, second=0, microsecond=0)
    else:
        anchor = t.replace(hour=13, minute=0, second=0, microsecond=0)
    elapsed = int((t - anchor).total_seconds() // 60)
    idx = max((elapsed - 1) // 5, 0)
    return anchor + timedelta(minutes=idx * 5)


#: 午休边界：13:00 不是有效 1m 标签（下午首根是 13:01），只可能承载
#: 「11:29–11:30」这一分钟；11:30 才是该分钟的标准标签。
LUNCH_BOUNDARY_HHMM = "13:00"
MORNING_END_HHMM = "11:30"


def _fold_lunch_items(conn: sqlite3.Connection, code6: str, period: str,
                      items: List[dict]) -> tuple[List[dict], dict]:
    """把 13:00 行折叠成 11:30 —— 写入侧的唯一归一出口。

    规则（与读取侧 ``minute_labels.fold_lunch_labels`` 同口径）::

    1. 13:00 从来不是 A 股有效 1m 标签，它只承载「11:29–11:30」这一分钟；
    2. 同日已有 11:30（本批或库内）→ **丢弃 13:00，成交量不累加**：两者是同一
       根的孪生，相加会多算一根（历史事故：2026-11-24 实测 Σvolume 多算
       1,168,900 股，见 ``qc.py`` 模块注释）；
    3. 同日没有 11:30 → 把 13:00 **改标为 11:30 保留**（价/量就是该分钟的），
       不能丢根。

    返回 ``(折叠后的 items, {"dropped": [...], "relabeled": [...]})``。
    """
    slots: Dict[str, Dict[str, int]] = {}
    for idx, item in enumerate(items):
        hhmm = item["bar_time"][11:16]
        if hhmm in (MORNING_END_HHMM, LUNCH_BOUNDARY_HHMM):
            slots.setdefault(item["bar_time"][:10], {})[hhmm] = idx
    out = list(items)
    skip: set = set()
    dropped: List[dict] = []
    relabeled: List[dict] = []
    for day in sorted(slots):
        day_slots = slots[day]
        lunch_idx = day_slots.get(LUNCH_BOUNDARY_HHMM)
        if lunch_idx is None:
            continue
        lunch = items[lunch_idx]
        morning_idx = day_slots.get(MORNING_END_HHMM)
        if morning_idx is not None:
            reason = ("duplicate_1130"
                      if _same_ohlcv(items[morning_idx], lunch) else "placeholder")
        elif _bar_exists(conn, code6, period,
                         "%s %s" % (day, MORNING_END_HHMM)):
            reason = "existing_1130"
        else:
            out[lunch_idx] = dict(
                lunch, bar_time="%s %s" % (day, MORNING_END_HHMM))
            relabeled.append({"day": day, "from": LUNCH_BOUNDARY_HHMM,
                              "to": MORNING_END_HHMM})
            continue
        skip.add(lunch_idx)
        dropped.append({"day": day, "reason": reason,
                        "volume": lunch["volume"]})
    return ([it for idx, it in enumerate(out) if idx not in skip],
            {"dropped": dropped, "relabeled": relabeled})


def _log_lunch_fold(code6: str, info: dict) -> None:
    """折叠结果落日志：改标是补回真根（info），丢行只在异常值时告警。"""
    for item in info.get("relabeled") or []:
        logger.info("分钟 13:00 改标为 11:30：code=%s day=%s",
                    code6, item["day"])
    for item in info.get("dropped") or []:
        if item["reason"] == "placeholder":
            logger.warning(
                "分钟 13:00 与 11:30 并存但值不同，按口径丢 13:00："
                "code=%s day=%s 丢弃量=%s", code6, item["day"], item["volume"])
        else:
            logger.debug("分钟 13:00 已按口径丢弃：code=%s %s",
                         code6, item)


def _bar_exists(conn: sqlite3.Connection, code6: str, period: str,
                bar_time: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM minute_bars WHERE code=? AND period=? AND bar_time=? "
        "LIMIT 1", (code6, period, bar_time)).fetchone()
    return row is not None


def _same_ohlcv(a: dict, b: dict) -> bool:
    """两根 1m 是否同一根（价 4 位、量整数容差 1 股）。"""
    for key in ("open", "high", "low", "close"):
        left = a.get(key) or 0.0
        right = b.get(key) or 0.0
        if abs(float(left) - float(right)) > 1e-4:
            return False
    return abs(float(a.get("volume") or 0) - float(b.get("volume") or 0)) <= 1.0


def _num(value) -> Optional[float]:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def _prepare_items(bars: Iterable[dict]) -> List[dict]:
    """bar dict → 可写行（校验 stime/close；缺字段留 None / 0）。"""
    items: List[dict] = []
    for bar in bars or []:
        bt = normalize_bar_time(bar)
        if not bt:
            continue
        try:
            close = float(bar.get("close"))
        except (TypeError, ValueError):
            continue
        if close <= 0:
            continue
        items.append({
            "bar_time": bt,
            "open": _num(bar.get("open")),
            "high": _num(bar.get("high")),
            "low": _num(bar.get("low")),
            "close": close,
            "volume": int(_num(bar.get("volume")) or 0),
            "amount": _num(bar.get("amount")),
        })
    return items


def _row_to_bar(row: sqlite3.Row) -> dict:
    bt = str(row["bar_time"])
    stime = bt.replace("-", "").replace(" ", "").replace(":", "") + "00"
    return {
        "stime": stime,
        "bar_time": bt,
        "open": row["open"],
        "high": row["high"],
        "low": row["low"],
        "close": row["close"],
        "volume": row["volume"],
        "amount": row["amount"],
    }


def _range_bound(value: str, *, upper: bool) -> str:
    text = str(value or "").strip()
    if len(text) <= 10:
        return text[:10] + (" 23:59" if upper else " 00:00")
    return text[:16]


__all__ = [
    "DEFAULT_QUALITY", "MIN_JUDGEABLE_QUALITY", "MinuteStore",
    "QUALITY_NATIVE_LC1", "QUALITY_SNAPSHOT", "QUALITY_TDX7709",
    "SNAPSHOT_SOURCE", "STORE_FILE_NAME", "close_wal_anchors",
    "default_store_path", "normalize_bar_time", "wal_anchor_count",
]
