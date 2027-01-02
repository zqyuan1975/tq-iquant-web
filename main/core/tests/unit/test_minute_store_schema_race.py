"""分钟库读写路径的 schema 竞态：读路径守卫与串行化。

2027-01-02 对照实验（test_minute_tier_rounds × 6）：旧代码 1/6、仅加 WAL 锚 2/6
失败——**既有**并发缺陷，此前被低概率掩盖。``MinuteDownloader`` 线程池并发处理
股票时，读路径（``bars_between`` 等 11 个）在 ``_LOCK`` **外**执行，与 ``_LOCK``
内首次 ``ensure_schema()`` 建表竞争，读到 0 字节 / 未提交的库 →
``no such table`` → 该票本轮被跳过（生产日志「当日缺口检查读取失败」）。

根因有两层：
1. 读路径以 ``path.exists()`` 当「schema 已建」的守卫——文件存在 ≠ 表已提交；
2. 读路径不在锁内，无法等待正在进行的建表事务完成。

另：``delete_label_gaps`` / ``mark_label_gap_repaired`` 是**写**操作却在锁外，
与其它写并发只能靠 busy_timeout 兜底。修法：11 个函数守卫改
``_db_initialized()`` 并全部纳入 ``_LOCK``（建表事务在锁内原子完成，读进锁后
要么表已提交、要么判定未初始化返回空）。
"""
import sqlite3
import threading
import time

import pytest

from core.services.minute_download import store as st
from core.services.minute_download.store import MinuteStore

_READERS = [
    ("count", lambda s: s.count("600000")),
    ("latest_bar_time", lambda s: s.latest_bar_time("600000")),
    ("recent_bars", lambda s: s.recent_bars("600000", "1m", 5)),
    ("bars_between", lambda s: s.bars_between(
        "600000", "1m", "2027-01-02", "2027-01-02")),
    ("available_days", lambda s: s.available_days("600000")),
    ("label_gaps", lambda s: s.label_gaps("2027-01-02")),
    ("latest_gap_day", lambda s: s.latest_gap_day()),
    ("day_stats", lambda s: s.day_stats("2027-01-02")),
    ("latest_stats_day", lambda s: s.latest_stats_day()),
]


def _assert_empty(name, value):
    if name == "day_stats":
        assert value["bars"] == 0 and value["codes"] == 0
        assert value["updated_at"] is None
    else:
        assert value in (None, [], 0, {}), value


@pytest.mark.parametrize("name,call", _READERS, ids=[r[0] for r in _READERS])
def test_reader_on_zero_byte_leftover_returns_empty_not_raise(name, call, tmp_path):
    """0 字节残留库（进程被杀等）：读路径返回空/默认值，不抛 no such table。

    旧守卫 ``path.exists()`` 把「文件存在」误当「表已建」：count/latest_bar_time/
    recent_bars/bars_between/available_days 五个无表存在性检查的读路径直接抛错。
    """
    s = MinuteStore(tmp_path / "leftover.sqlite3")
    s.path.write_bytes(b"")
    _assert_empty(name, call(s))


def test_reader_waits_for_in_progress_schema_build(tmp_path):
    """另一线程正持锁建表（ensure_schema 临界区）：读必须等它完成再读。

    编排贴近真实临界区：``ensure_schema`` 在 ``_LOCK`` 内 ``_connect()`` 后，
    WAL 已建立、DDL 已写入 -wal，但主文件尚未 checkpoint（0 字节）——此刻
    ``_db_initialized`` 因 -wal 存在为真，读路径进入 ``_LOCK`` 并阻塞。
    """
    s = MinuteStore(tmp_path / "race.sqlite3")
    s.path.write_bytes(b"")
    held, release = threading.Event(), threading.Event()

    def builder():
        # 模拟 ensure_schema 的临界区：持 _LOCK 期间建表并写入一行，连接保持打开
        with st._LOCK:
            c = sqlite3.connect(str(s.path), timeout=5.0)
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(st._SCHEMA)
            c.execute(
                "INSERT INTO minute_bars(code, period, bar_time, open, high, low,"
                " close, volume, amount, source, quality, updated_at)"
                " VALUES('600000','1m','2027-01-02 09:31',1,1,1,1,10,10,'t',2,'x')")
            c.commit()
            assert (tmp_path / "race.sqlite3-wal").exists()
            held.set()
            assert release.wait(5)
            c.close()  # 临界区结束（最后连接：checkpoint、删 -wal）

    t = threading.Thread(target=builder)
    t.start()
    assert held.wait(5)
    out = {}

    def reader():
        out["v"] = s.bars_between("600000", "1m", "2027-01-02", "2027-01-02")

    r = threading.Thread(target=reader)
    r.start()
    time.sleep(0.3)
    # 旧代码：读不在锁内 → 不等待、与建表事务交错；新代码：被锁挡住直到提交
    assert r.is_alive(), "读路径未进入 _LOCK，与建表事务交错"
    release.set()
    t.join(5)
    r.join(5)
    assert len(out["v"]) == 1 and out["v"][0]["close"] == 1


def test_lock_free_writers_are_serialized(tmp_path):
    """delete_label_gaps / mark_label_gap_repaired 原在锁外：现在必须进 _LOCK。"""
    s = MinuteStore(tmp_path / "w.sqlite3")
    s.ensure_schema()
    s.upsert_label_gaps([{"source": "tdx7709", "trade_date": "2027-01-02",
                          "code": "600000", "period": "1m", "missing": ["09:31"]}])
    held, release = threading.Event(), threading.Event()

    def holder():
        with st._LOCK:
            held.set()
            assert release.wait(5)

    t = threading.Thread(target=holder)
    t.start()
    assert held.wait(5)
    done = threading.Event()

    def writer():
        s.mark_label_gap_repaired("2027-01-02", "600000")
        done.set()

    w = threading.Thread(target=writer)
    w.start()
    time.sleep(0.3)
    assert not done.is_set(), "写路径未进入 _LOCK"
    release.set()
    t.join(5)
    assert done.wait(5)
