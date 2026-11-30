"""db.py SQLite 连接 PRAGMA：WAL + busy_timeout（#9）。"""
from core.db import engine, pool_status


def test_sqlite_pragmas_wal_and_busy_timeout():
    with engine.connect() as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode").scalar().lower() == "wal"
        assert int(conn.exec_driver_sql("PRAGMA busy_timeout").scalar()) == 5000
        assert int(conn.exec_driver_sql("PRAGMA foreign_keys").scalar()) == 1


def test_pool_sized_for_open_burst_and_reports_status():
    """2026-11-30 开盘连接池被占满后：上限放大 + 只读池状态可查。"""
    assert engine.pool.size() == 15
    assert engine.pool._max_overflow == 25

    before = pool_status()
    with engine.connect() as conn:
        conn.exec_driver_sql("SELECT 1")
        inside = pool_status()
        assert inside["in_use"] == before["in_use"] + 1
        assert inside["oldest"], "借出期间应能看到现场"
        assert inside["oldest"][0]["thread"]
        assert inside["oldest"][0]["stack"]
    after = pool_status()
    assert after["in_use"] == before["in_use"]
    assert after["checkouts_total"] > before["checkouts_total"]
    assert isinstance(after["timeout_errors"], int)


def test_db_pool_route_is_read_only():
    """GET /api/system/db-pool 只读返回池状态。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from core.api.system import router

    app = FastAPI()
    app.include_router(router)
    resp = TestClient(app).get("/api/system/db-pool?top=2")
    assert resp.status_code == 200
    body = resp.json()["data"]
    assert body["configured"]["size"] == 15
    assert body["configured"]["max_overflow"] == 25
    assert "in_use" in body and "overflow" in body
    assert "timeout_errors" in body and isinstance(body["oldest"], list)

