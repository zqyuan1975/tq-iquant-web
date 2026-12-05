# -*- coding: utf-8 -*-
"""选股回放 API 契约：gp_only 字段与本次任务 job_id 轮询。

不碰生产 DB、不拉 TQ、不依赖真实回放：ensure_gp / SessionLocal 全部打桩，
后台线程用真实 threading（桩函数瞬时返回），轮询 job 状态判断完成。
"""
from __future__ import annotations

import time
from datetime import date

import pytest


def _wait_job(api, job_id: str, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = api._replay_job_view(job_id)
        if job and job["finished"]:
            return job
        time.sleep(0.01)
    raise AssertionError("job 未在 %ss 内结束" % timeout)


def test_replay_req_accepts_gp_only():
    """旧版 Pydantic 静默丢弃 gp_only，导致前端复选框无效。"""
    from core.api.selection import ReplayReq

    assert ReplayReq().gp_only is False
    assert ReplayReq(gp_only=True, as_ofs=["2024-04-30"]).gp_only is True


def test_replay_job_endpoint_missing_and_existing():
    """job 端点返回本次任务状态；不存在时返回 404 envelope（HTTP 仍 200）。"""
    from fastapi.testclient import TestClient
    from core.main import app
    from core.api import selection as api

    client = TestClient(app)
    missing = client.get("/api/selection/replay/job", params={"job_id": "no-such-job"})
    assert missing.status_code == 200
    assert missing.json()["code"] == 404

    api._REPLAY_JOBS["unit-test-job"] = {
        "job_id": "unit-test-job", "kind": "gp_only", "status": "finished",
        "finished": True, "total": 1, "done": 1, "failed": 0,
        "errors": [], "as_ofs": ["2024-04-30"],
        "started_at": "2026-12-05T00:00:00Z", "finished_at": "2026-12-05T00:00:01Z",
    }
    try:
        body = client.get("/api/selection/replay/job",
                          params={"job_id": "unit-test-job"}).json()
        assert body["code"] == 0
        assert body["data"]["kind"] == "gp_only"
        assert body["data"]["finished"] is True
    finally:
        api._REPLAY_JOBS.pop("unit-test-job", None)


def test_replay_run_gp_only_calls_ensure_gp(monkeypatch):
    """勾选「仅 GP」只补 GP 缓存，不跑 run_batch，并按 job 上报完成。"""
    from core.api import selection as api

    called = []

    def fake_ensure_gp(db, as_of, force=False):
        called.append((as_of, force))
        return {"as_of": as_of.isoformat(), "status": "fetched", "fetched": 1}

    def fake_run_batch(*args, **kwargs):
        raise AssertionError("gp_only 不应触发 run_batch")

    class FakeDb:
        def close(self):
            pass

    monkeypatch.setattr(api.replay_svc, "ensure_gp", fake_ensure_gp)
    monkeypatch.setattr(api.replay_svc, "run_batch", fake_run_batch)
    monkeypatch.setattr("core.db.SessionLocal", FakeDb)

    resp = api.replay_run(api.ReplayReq(
        as_ofs=[date(2024, 4, 30), date(2024, 6, 30)], gp_only=True))
    assert resp["code"] == 0
    data = resp["data"]
    assert data["kind"] == "gp_only"
    job_id = data["job_id"]
    assert job_id in api._REPLAY_JOBS

    job = _wait_job(api, job_id)
    assert job["status"] == "finished"
    assert job["total"] == 2 and job["done"] == 2 and job["failed"] == 0
    assert called == [(date(2024, 4, 30), False), (date(2024, 6, 30), False)]
    api._REPLAY_JOBS.pop(job_id, None)


def test_replay_run_records_failed_batch_without_aborting(monkeypatch):
    """单个 as_of 取数失败记入 job.errors，其余 as_of 继续（断点语义）。"""
    from core.api import selection as api

    def fake_ensure_gp(db, as_of, force=False):
        if as_of == date(2024, 6, 30):
            raise api.replay_svc.ReplayError("GP 取数失败（P2 抢不到锁）")
        return {"as_of": as_of.isoformat(), "status": "fetched"}

    class FakeDb:
        def close(self):
            pass

    monkeypatch.setattr(api.replay_svc, "ensure_gp", fake_ensure_gp)
    monkeypatch.setattr("core.db.SessionLocal", FakeDb)

    resp = api.replay_run(api.ReplayReq(
        as_ofs=[date(2024, 4, 30), date(2024, 6, 30)], gp_only=True))
    job = _wait_job(api, resp["data"]["job_id"])
    assert job["status"] == "failed"
    assert job["done"] == 2 and job["failed"] == 1
    assert any("GP 取数失败" in msg for msg in job["errors"])
    api._REPLAY_JOBS.pop(resp["data"]["job_id"], None)


def test_replay_run_full_mode_job(monkeypatch):
    """默认全量回放走 run_batch；job 从 results 中提取失败批次。"""
    from core.api import selection as api

    def fake_run_batch(as_ofs, **kwargs):
        return [
            {"as_of": "2024-04-30", "errors": []},
            {"as_of": "2024-06-30", "errors": ["公式报错"]},
        ]

    monkeypatch.setattr(api.replay_svc, "run_batch", fake_run_batch)

    resp = api.replay_run(api.ReplayReq(as_ofs=[date(2024, 4, 30)]))
    assert resp["data"]["kind"] == "full"
    job = _wait_job(api, resp["data"]["job_id"])
    assert job["status"] == "failed"
    assert job["done"] == 2 and job["failed"] == 1
    assert any("公式报错" in msg for msg in job["errors"])
    api._REPLAY_JOBS.pop(resp["data"]["job_id"], None)


def test_status_exposes_pit_warnings_from_payload():
    """/replay/status 把 PIT payload 里的 warnings 单独上屏（旧行兼容）。"""
    import json
    from core.selection import replay as replay_svc

    class Row:
        def __init__(self, payload, phase="2024-04-30"):
            self.phase = phase
            self.batch_key = "PIT"
            self.status = "done"
            self.error = None
            self.payload_json = json.dumps(payload)

    class Query:
        def __init__(self, rows):
            self.rows = rows

        def filter(self, *a, **k):
            return self

        def order_by(self, *a, **k):
            return self

        def all(self):
            return self.rows

    class Db:
        def __init__(self, rows):
            self.rows = rows

        def query(self, *a, **k):
            return Query(self.rows)

    out = replay_svc.status(Db([
        Row({"universe": 100, "state_codes": 0, "kline_missing": 300,
             "warnings": ["ST：历史状态未参与筛选", "K 线缺失约 300 只"]}),
        Row({"universe": 90}, phase="2024-06-30"),  # 旧行无 warnings
    ]))
    phase = out["phases"][0]
    assert phase["warnings"] == ["ST：历史状态未参与筛选", "K 线缺失约 300 只"]
    assert phase["counts"]["universe"] == 100
    assert "state_codes" in phase["counts"]
    assert "warnings" not in phase["counts"]


def test_replay_quality_endpoint_readonly(monkeypatch):
    """历史 as_of 可现场重建 PIT 质量（只读，不写快照）。"""
    from fastapi.testclient import TestClient
    from core.main import app
    from core.selection import replay as replay_svc

    monkeypatch.setattr(replay_svc, "context", lambda db, day: {
        "quality": {"counts": {"universe": 100},
                    "warnings": ["ST：历史状态未参与筛选"]}})
    body = TestClient(app).get("/api/selection/replay/quality",
                               params={"as_of": "2024-04-30"}).json()
    assert body["code"] == 0
    assert body["data"]["as_of"] == "2024-04-30"
    assert body["data"]["warnings"] == ["ST：历史状态未参与筛选"]


def test_factor_validation_recompute_is_preview_only(monkeypatch):
    """重算走当前宽库、返回预览，不覆盖导入期冻结行。"""
    from contextlib import contextmanager
    from fastapi.testclient import TestClient
    from core.main import app
    from core.api import selection as api
    from core.selection import validation, wide_db, warehouse

    @contextmanager
    def fake_conn(path):
        yield object()

    monkeypatch.setattr(api.os.path, "exists", lambda p: True)
    monkeypatch.setattr(wide_db, "resolve_wide_db_path", lambda: "/tmp/fake_wide.db")
    monkeypatch.setattr(wide_db, "open_wide_db", fake_conn)
    monkeypatch.setattr(warehouse, "_common_asof", lambda conn: "20261204")
    monkeypatch.setattr(validation, "compute", lambda conn, day: {
        "available": True, "n_periods": 12, "factors": {}})

    body = TestClient(app).post("/api/selection/factor-validation/recompute",
                                json={"as_of": None}).json()
    assert body["code"] == 0
    data = body["data"]
    assert data["as_of"] == "2026-12-04"
    assert data["persisted"] is False
    assert data["available"] is True
    assert "recomputed_at" in data
