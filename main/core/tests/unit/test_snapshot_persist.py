"""快照合成 bar 保守落库：质量闸 / 读层屏蔽 / 开关默认关 / 老库迁移。

口径（2026-12-25 只读评估）：快照 bar 无 amount、close 是最后采样价、存在源端
冻结问题 → 只能补缺口/影子对照，**不得进入 1m/5m 信号与判定**。
"""
import logging
import sqlite3
from datetime import datetime

import pytest

from core.engine.live.snapshot_bars import SnapshotBarSynthesizer
from core.services.minute_download import (
    MinuteStore, SnapshotBarPersister, StoreFirstMinuteDispatcher,
    resolve_snapshot_persist_config,
)


DAY = "2026-11-20"


def _bar(hh, mm, close=10.0, volume=100):
    """快照口径 bar：无 amount（合成器不产 amount）。"""
    return {
        "stime": "%s%02d%02d00" % (DAY.replace("-", ""), hh, mm),
        "open": close, "high": close, "low": close, "close": close,
        "volume": volume,
    }


def _rows(store):
    conn = sqlite3.connect(str(store.path))
    try:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(
            "SELECT * FROM minute_bars ORDER BY code, bar_time")]
    finally:
        conn.close()


def _touch_updated_at(store, code, value):
    conn = sqlite3.connect(str(store.path))
    try:
        conn.execute("UPDATE minute_bars SET updated_at=? WHERE code=?",
                     (value, code))
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 表结构迁移：老库补 quality 列并以 2 回填
# ---------------------------------------------------------------------------

_LEGACY_SCHEMA = """
CREATE TABLE minute_bars (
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
    updated_at TEXT NOT NULL,
    PRIMARY KEY (code, period, bar_time)
) WITHOUT ROWID;
CREATE TABLE minute_meta (k TEXT PRIMARY KEY, v TEXT);
INSERT INTO minute_bars VALUES('600000','1m','2026-11-20 09:31',
    10.0,10.0,10.0,10.0,100,1000.0,'tdx7709','2026-11-20T09:32:00');
INSERT INTO minute_meta VALUES('schema_version','3');
"""


def test_legacy_db_gains_quality_column_backfilled_2(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(path)
    try:
        conn.executescript(_LEGACY_SCHEMA)
        conn.commit()
    finally:
        conn.close()

    store = MinuteStore(path)
    store.ensure_schema()

    bars = store.recent_bars("600000", "1m", 5, with_meta=True)
    assert [b["quality"] for b in bars] == [2]      # 既有行回填 tdx7709
    assert bars[0]["close"] == pytest.approx(10.0)  # 主键语义未变、数据未动
    conn = sqlite3.connect(path)
    try:
        version, = conn.execute(
            "SELECT v FROM minute_meta WHERE k='schema_version'").fetchone()
    finally:
        conn.close()
    assert version == "4"


def test_new_store_writes_default_quality_tdx7709(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    store.upsert_bars("600000", "1m", [_bar(9, 31)])
    assert _rows(store)[0]["quality"] == 2


# ---------------------------------------------------------------------------
# 条件覆盖：低质量永不覆盖高质量
# ---------------------------------------------------------------------------

def test_snapshot_never_overwrites_real_bar(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    store.upsert_bars("600000", "1m", [_bar(9, 31, 10.0, 1000)], quality=2)
    # 即便显式允许刷新（only_when_gap=False），质量 0 也盖不掉质量 2
    res = store.upsert_snapshot_bars({"600000": [_bar(9, 31, 9.0, 500)]},
                                     only_when_gap=False)
    assert res["written"] == 0
    row = _rows(store)[0]
    assert row["close"] == pytest.approx(10.0)
    assert row["volume"] == 1000
    assert row["quality"] == 2 and row["source"] == "tdx7709"


def test_real_bar_overwrites_snapshot_row(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    store.upsert_snapshot_bars({"600000": [_bar(9, 31, 9.0, 500)]},
                               only_when_gap=False)
    assert _rows(store)[0]["quality"] == 0
    assert store.upsert_bars("600000", "1m",
                             [_bar(9, 31, 10.0, 1000)], quality=2) == 1
    row = _rows(store)[0]
    assert row["close"] == pytest.approx(10.0)
    assert row["quality"] == 2 and row["source"] == "tdx7709"


def test_snapshot_same_quality_replay_is_idempotent(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    first = store.upsert_snapshot_bars({"600000": [_bar(9, 31)]})
    assert first == {"written": 1, "skipped_existing": 0, "codes": 1}
    second = store.upsert_snapshot_bars({"600000": [_bar(9, 31)]})
    assert second == {"written": 0, "skipped_existing": 1, "codes": 1}
    assert store.count("600000") == 1

    # 同质量覆盖刷新（only_when_gap=False）也不产生新行
    store.upsert_snapshot_bars({"600000": [_bar(9, 31, 9.5)]},
                               only_when_gap=False)
    assert store.count("600000") == 1
    assert _rows(store)[0]["close"] == pytest.approx(9.5)


def test_snapshot_rows_have_no_amount_and_snapshot_source(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    store.upsert_snapshot_bars({"600000": [_bar(9, 31)]})
    row = _rows(store)[0]
    assert row["amount"] is None
    assert row["source"] == "snapshot_synth"
    assert row["quality"] == 0


# ---------------------------------------------------------------------------
# 读层屏蔽：quality < 1 的行不得进入判定
# ---------------------------------------------------------------------------

class _Inner:
    minute_health = None

    def __init__(self):
        self.calls = []

    def query_quotes_batch(self, codes, period="1m", count=10):
        self.calls.append(list(codes))
        return {c: [{
            "stime": "20261120101000", "open": 1.0, "high": 1.0,
            "low": 1.0, "close": 1.0, "volume": 0, "amount": 0,
        }] for c in codes}


def test_read_layer_ignores_snapshot_quality_rows(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    # 600000：只有快照行（quality=0），标签与「定型」条件都满足
    store.upsert_snapshot_bars(
        {"600000": [_bar(10, 8), _bar(10, 9), _bar(10, 10)]})
    _touch_updated_at(store, "600000", "2026-11-20T10:10:05")
    # 000001：真 bar（quality=2）作正对照
    store.upsert_bars("000001", "1m", [_bar(10, 10, 10.5)], quality=2)
    _touch_updated_at(store, "000001", "2026-11-20T10:10:05")

    inner = _Inner()
    dispatcher = StoreFirstMinuteDispatcher(
        inner, store, clock=lambda: datetime(2026, 11, 20, 10, 10, 20))

    out = dispatcher.query_quotes_batch(["600000"], "1m", 3)
    assert inner.calls == [["600000"]]          # 委托内层，不吃快照行
    assert out["600000"][0]["close"] == pytest.approx(1.0)

    out = dispatcher.query_quotes_batch(["000001"], "1m", 3)
    assert inner.calls == [["600000"]]          # 真 bar 命中，不再委托
    assert out["000001"][-1]["close"] == pytest.approx(10.5)
    assert "quality" not in out["000001"][-1]


# ---------------------------------------------------------------------------
# 开关：默认全关 → 零写入
# ---------------------------------------------------------------------------

def test_switch_defaults_are_all_off():
    cfg = resolve_snapshot_persist_config({})
    assert cfg["enabled"] is False
    assert cfg["shadow_only"] is True
    assert cfg["only_when_gap"] is True
    # 缺段/脏值同样安全侧
    assert resolve_snapshot_persist_config(None)["enabled"] is False
    assert resolve_snapshot_persist_config(
        {"snapshot_persist": {"enabled": "false"}})["enabled"] is False
    assert resolve_snapshot_persist_config(
        {"snapshot_persist": {"enabled": "true"}})["enabled"] is True


def test_disabled_persister_writes_nothing(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    persister = SnapshotBarPersister(store, enabled=False)
    persister.on_bars_completed({"600000": [_bar(9, 31)]},
                                datetime(2026, 11, 20, 9, 32))
    persister.note_dropped({"bars": 5})
    assert persister.flush(datetime(2026, 11, 20, 9, 33)) == {
        "written": 0, "skipped_existing": 0, "frozen": 0}
    assert not store.path.exists()               # 连库文件都没建 → 零 INSERT/UPDATE


# ---------------------------------------------------------------------------
# 落库：quality=0 / 单事务多票 / 13:00 归一 / 审计日志
# ---------------------------------------------------------------------------

def test_flush_writes_batch_once_with_audit_log(tmp_path, caplog):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    persister = SnapshotBarPersister(
        store, enabled=True,
        clock=lambda: datetime(2026, 11, 20, 10, 0))
    persister.note_dropped({"bars": 3})

    caplog.set_level(logging.INFO,
                    logger="core.services.minute_download.snapshot_persist")
    at = datetime(2026, 11, 20, 10, 1, 5)
    persister.on_bars_completed(
        {"600000": [_bar(10, 1), _bar(10, 2)],
         "000001": [_bar(10, 1, 20.0)]}, at)

    assert store.count("600000") == 2 and store.count("000001") == 1
    rows = _rows(store)
    assert {r["quality"] for r in rows} == {0}
    assert {r["source"] for r in rows} == {"snapshot_synth"}
    msg = [r.getMessage() for r in caplog.records if "[snapshot-persist]" in r.getMessage()]
    assert msg and "written=3" in msg[-1]
    assert "skipped_existing=0" in msg[-1] and "frozen=3" in msg[-1]


def test_flush_folds_1300_without_adding_volume(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    persister = SnapshotBarPersister(store, enabled=True)
    persister.on_bars_completed({
        # 11:30 与 13:00 孪生：只落 11:30，量不累加
        "600000": [_bar(11, 30, 10.2, 1000), _bar(13, 0, 10.2, 1000)],
        # 只有 13:00：改标为 11:30 保留（区间 11:29–11:30），量原样
        "000001": [_bar(13, 0, 20.5, 888)],
    }, datetime(2026, 11, 20, 13, 1, 5))

    rows_600000 = [r for r in _rows(store) if r["code"] == "600000"]
    assert [r["bar_time"][11:16] for r in rows_600000] == ["11:30"]
    assert rows_600000[0]["volume"] == 1000        # 不累加
    rows_000001 = [r for r in _rows(store) if r["code"] == "000001"]
    assert [r["bar_time"][11:16] for r in rows_000001] == ["11:30"]
    assert rows_000001[0]["volume"] == 888 and rows_000001[0]["close"] == pytest.approx(20.5)
    assert "13:00" not in [r["bar_time"][11:16] for r in _rows(store)]


def test_flush_keeps_gap_only_and_reports_skipped(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    store.upsert_bars("600000", "1m", [_bar(10, 1, 10.0, 1000)], quality=2)
    persister = SnapshotBarPersister(store, enabled=True, only_when_gap=True)
    res = persister.flush(datetime(2026, 11, 20, 10, 2))
    assert res["written"] == 0                     # 空缓冲不写
    persister.on_bars_completed(
        {"600000": [_bar(10, 1, 9.0), _bar(10, 2, 9.1)]},
        datetime(2026, 11, 20, 10, 3))
    # 已存在 10:01 真 bar → 跳过；10:02 是缺口 → 写入
    assert store.count("600000") == 2
    kept = [r for r in _rows(store) if r["bar_time"] == "2026-11-20 10:01"][0]
    assert kept["quality"] == 2 and kept["close"] == pytest.approx(10.0)


# ---------------------------------------------------------------------------
# 合成器回调：分钟完成交付一次 / 冻结丢弃计数
# ---------------------------------------------------------------------------

def _synth(snaps, freeze_min_bars=6):
    codes = list(snaps)
    return SnapshotBarSynthesizer(
        codes,
        fetch_snapshot=lambda want: {
            c: dict(snaps[c]) for c in want if c in snaps},
        in_session=lambda dt: True,
        freeze_min_bars=freeze_min_bars,
    )


def test_synth_emits_completed_bars_once_with_share_volume():
    snaps = {"000001.SZ": {"Now": "10.0", "Volume": "1000"}}
    synth = _synth(snaps)
    got = []
    synth.on_bars_completed = lambda bars, now: got.append((bars, now))

    synth.sample(datetime(2026, 11, 3, 10, 50, 30))
    assert got == []                               # forming 未完成不交付
    snaps["000001.SZ"] = {"Now": "10.5", "Volume": "1600"}
    synth.sample(datetime(2026, 11, 3, 10, 50, 40))
    synth.sample(datetime(2026, 11, 3, 10, 51, 10))   # 跨分钟 → 10:50 完成

    assert len(got) == 1
    bars, now = got[0]
    assert now == datetime(2026, 11, 3, 10, 51, 10)
    bar = bars["000001.SZ"][0]
    assert bar["stime"] == "20261103105100"
    assert bar["volume"] == 60000                  # 600 手 → 股（出口已换算）


def test_synth_reports_frozen_drops():
    synth = _synth({"000001.SZ": {"Now": "10.0", "Volume": "1000"}},
                   freeze_min_bars=2)
    drops = []
    synth.on_bars_dropped = drops.append

    synth.sample(datetime(2026, 11, 3, 10, 50, 30))
    synth.sample(datetime(2026, 11, 3, 10, 51, 10))   # 10:50 平价零量 → run=1
    synth.sample(datetime(2026, 11, 3, 10, 52, 10))   # 10:51 平价零量 → 冻结

    assert drops and drops[0]["bars"] == 2
    assert drops[0]["code"] == "000001.SZ"
    assert synth.completed_bars(["000001.SZ"])["000001.SZ"] == []
