"""进程内 SQLite 写事务串行化闸门（2026-12-30 并发批量报单锁冲突修复）。

背景：QMT(#1) 与掘金(#2) 两个独立账户会话并发批量报单，同一 dev.db 上
`INSERT INTO live_orders` 在 busy_timeout=5s 内互撞，导致 QMT 3/100 笔报
`database is locked` 被安全拦下。修复只串行化毫秒级 DB 写临界区，
不串行化网络下单，也不做跨会话/跨账户/同标的去重。
"""
import threading

import pytest
from sqlalchemy import text

from core.db import (
    SQLITE_WRITE_GATE,
    _GATE_HELD_DBAPI_IDS,
    _GATE_LOCK,
    _is_sqlite_write_sql,
    engine,
)


def _gate_idle() -> bool:
    with _GATE_LOCK:
        held = set(_GATE_HELD_DBAPI_IDS)
    if held:
        return False
    got = SQLITE_WRITE_GATE.acquire(blocking=False)
    if got:
        SQLITE_WRITE_GATE.release()
    return got


def test_is_sqlite_write_sql():
    assert _is_sqlite_write_sql("INSERT INTO live_orders VALUES (1)") is True
    assert _is_sqlite_write_sql("  update live_orders set status='x'") is True
    assert _is_sqlite_write_sql("DELETE FROM live_orders WHERE id=1") is True
    assert _is_sqlite_write_sql("REPLACE INTO t VALUES (1)") is True
    assert _is_sqlite_write_sql("WITH x AS (SELECT 1) INSERT INTO t SELECT * FROM x") is True
    assert _is_sqlite_write_sql("PRAGMA wal_checkpoint(TRUNCATE)") is True
    assert _is_sqlite_write_sql("-- note\n/* c */ SELECT * FROM live_orders") is False
    assert _is_sqlite_write_sql("PRAGMA journal_mode=WAL") is False
    assert _is_sqlite_write_sql("PRAGMA busy_timeout=30000") is False


def test_concurrent_writes_no_database_is_locked():
    """模拟两会话并发写：40+40 笔短写事务零锁冲突、零丢行。"""
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS _test_sqlite_write_gate "
            "(id INTEGER PRIMARY KEY AUTOINCREMENT, session_id INT, code TEXT)"
        ))
        conn.execute(text("DELETE FROM _test_sqlite_write_gate"))
    try:
        errors = []

        def writer(session_id: int, count: int):
            for i in range(count):
                try:
                    with engine.begin() as conn:
                        # 不同账户会话报同一只股票：不做跨会话去重
                        conn.execute(text(
                            "INSERT INTO _test_sqlite_write_gate (session_id, code) "
                            "VALUES (:sid, :code)"
                        ), {"sid": session_id, "code": "000001.SZ"})
                except Exception as exc:  # noqa: BLE001
                    errors.append("%s: %s" % (type(exc).__name__, exc))
                    return

        threads = [
            threading.Thread(target=writer, args=(1, 40)),
            threading.Thread(target=writer, args=(2, 40)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert not errors, errors
        assert all(not t.is_alive() for t in threads)
        with engine.connect() as conn:
            rows = conn.execute(text(
                "SELECT session_id, code, count(*) FROM _test_sqlite_write_gate "
                "GROUP BY 1, 2 ORDER BY 1"
            )).all()
        assert [(r[0], r[1], r[2]) for r in rows] == [
            (1, "000001.SZ", 40), (2, "000001.SZ", 40)]
    finally:
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE IF EXISTS _test_sqlite_write_gate"))
        assert _gate_idle()


def test_write_gate_released_on_commit_and_rollback():
    assert _gate_idle()
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS _test_gate_rollback (v INTEGER)"
        ))
    assert _gate_idle()
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO _test_gate_rollback (v) VALUES (1)"))
    assert _gate_idle()
    with engine.connect() as conn:
        trans = conn.begin()
        conn.execute(text("INSERT INTO _test_gate_rollback (v) VALUES (2)"))
        trans.rollback()
    assert _gate_idle()
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS _test_gate_rollback"))


def test_write_gate_timeout_never_hangs_forever(monkeypatch):
    """闸门泄漏时超时抛 OperationalError，绝不把主循环/批量提交永久卡死。"""
    import core.db as db_mod
    from sqlalchemy.exc import OperationalError

    monkeypatch.setattr(db_mod, "_GATE_ACQUIRE_TIMEOUT", 0.2)
    assert _gate_idle()
    acquired = threading.Event()
    release = threading.Event()

    def owner():
        assert db_mod.SQLITE_WRITE_GATE.acquire(timeout=2)
        db_mod._GATE_LOCAL.held = True
        acquired.set()
        release.wait(timeout=5)
        db_mod._release_sqlite_write_gate()

    t = threading.Thread(target=owner)
    t.start()
    try:
        assert acquired.wait(timeout=3)
        with pytest.raises(OperationalError, match="write gate timeout"):
            with engine.begin() as conn:
                conn.execute(text("SELECT 1"))
                conn.execute(text(
                    "CREATE TABLE IF NOT EXISTS _test_gate_timeout (v INT)"))
                conn.execute(text("DROP TABLE IF EXISTS _test_gate_timeout"))
    finally:
        release.set()
        t.join(timeout=3)
    assert _gate_idle()
