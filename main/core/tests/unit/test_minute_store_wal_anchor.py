"""分钟库 WAL 锚连接：消除 Windows 上并发短连接写入的 ``SQLITE_READONLY``。

2026-01-02 实证（logs/core.log 2026-12-31 14:41:25~26）：实盘盘中 7709 下载器
与 ``_record_gap_ledger`` 并发写 ``minute_store.sqlite3``，同一秒内写入
成功/失败交替，失败一律 ``attempt to write a readonly database``。

根因：``MinuteStore._connect()`` 的 18 个调用点全是「开→用→关」短连接。SQLite
WAL 模式规定**最后一个连接关闭时 checkpoint 并删除 -wal/-shm**。高并发下线程 A
的短连接关闭（自认最后连接 → 删 -shm）与线程 B 新建连接（打开 -shm）竞争；
Windows 删除延迟生效，待删除文件不能以读写方式重新打开 → SQLite 降级只读打开
shm → 该连接标记只读 → 其后所有写操作报 ``SQLITE_READONLY``。

修法（SQLite 官方对这类问题的标准解法）：进程级 **WAL 锚连接**——首次访问某库
时建一个永不参与事务的长连接并持有到进程退出，任何短连接关闭时都不再是「最后
连接」，WAL 文件不被删除，竞争消失。
"""
import os
import sqlite3
import threading

import pytest

from core.services.minute_download import store as st


@pytest.fixture(autouse=True)
def _release_anchors():
    """本文件的锚在用例结束后释放，避免持有 tmp 文件句柄影响清理。"""
    yield
    st.close_wal_anchors()


def _sidecars(path) -> set:
    """返回当前存在的 sidecar 后缀集合，如 {'-wal', '-shm'}。"""
    s = str(path)
    return {suffix for suffix in ("-wal", "-shm") if os.path.exists(s + suffix)}


def _bar(day_minute: int, price: float = 10.0) -> dict:
    """与 test_minute_download._bar 同构：stime=YYYYMMDDHHMMSS。"""
    return {
        "stime": "20270102%04d00" % day_minute,
        "open": price, "high": price, "low": price, "close": price,
        "volume": 100, "amount": 1000.0,
    }


def test_wal_anchor_keeps_sidecar_files_after_short_connections_close(tmp_path):
    """短连接全部关闭后，-wal 仍在：证明有锚连接持有库，WAL 不被清理。

    无锚时最后连接关闭会 checkpoint 并删除 -wal（SQLite 文档确定行为），
    这正是并发下 -shm 被删/重建竞争的来源。
    """
    s = st.MinuteStore(tmp_path / "a.sqlite3")
    s.ensure_schema()
    assert s.upsert_bars("000001.SZ", "1m", [_bar(931)]) == 1
    # 此时 store 内部所有短连接均已 close；只有锚连接仍在
    assert st.wal_anchor_count() == 1
    assert "-wal" in _sidecars(s.path)


def test_anchor_is_one_per_database_path_and_reused(tmp_path):
    a = st.MinuteStore(tmp_path / "a.sqlite3")
    b = st.MinuteStore(tmp_path / "b.sqlite3")
    a.ensure_schema()
    a.ensure_schema()
    b.ensure_schema()
    assert st.wal_anchor_count() == 2  # 同路径复用一个，不同路径各一个
    b.ensure_schema()
    st.MinuteStore(tmp_path / "a.sqlite3").ensure_schema()  # 等价路径复用
    assert st.wal_anchor_count() == 2


def test_close_wal_anchors_releases_all(tmp_path):
    s = st.MinuteStore(tmp_path / "a.sqlite3")
    s.ensure_schema()
    assert st.wal_anchor_count() == 1
    assert st.close_wal_anchors() == 1
    assert st.wal_anchor_count() == 0
    assert st.close_wal_anchors() == 0  # 幂等


def test_concurrent_short_connection_writes_never_readonly(tmp_path):
    """回归保护：多线程并发「开→写→关」，不得出现 readonly/locked。

    真实故障率取决于时序，本用例不追求稳定复现旧 bug，而是锁定新行为：
    锚存在时并发短连接写零异常且行数精确。
    """
    s = st.MinuteStore(tmp_path / "c.sqlite3")
    s.ensure_schema()

    n_threads, n_per = 8, 12
    errors = []

    def worker(tid: int):
        for i in range(n_per):
            try:
                s.upsert_bars(f"{tid:06d}", "1m", [_bar(931 + i, 1.0 + i / 100)])
            except sqlite3.OperationalError as exc:  # pragma: no cover
                errors.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=worker, args=(t,))
               for t in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert sum(s.count(f"{tid:06d}") for tid in range(n_threads)) \
        == n_threads * n_per


def test_readonly_connection_does_not_take_anchor(tmp_path):
    """只读路径（各只读查询）不额外建锚：锚只在首次 _connect 时建，总数仍为 1。"""
    s = st.MinuteStore(tmp_path / "d.sqlite3")
    s.ensure_schema()
    conn = sqlite3.connect(str(s.path))  # 外部连接不影响锚计数
    conn.close()
    assert st.wal_anchor_count() == 1
