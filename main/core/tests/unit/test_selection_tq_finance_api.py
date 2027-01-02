# -*- coding: utf-8 -*-
"""TQ 全量财务 API 契约：目录、按需取数、通道忙/非法字段。"""
from fastapi.testclient import TestClient

import core.api.selection as selection_api
from core.main import app

client = TestClient(app)


def test_catalog_endpoint_reports_full_manual_and_matches(monkeypatch):
    r = client.get("/api/selection/tq-finance/catalog",
                   params={"keyword": "净资产收益率", "family": "fn"})
    assert r.status_code == 200
    body = r.json()["data"]
    assert body["counts"] == {"fn": 463, "go": 47, "gp": 52}
    assert body["matches"], "应能按中文名称搜索目录"
    assert all(m["family"] == "fn" for m in body["matches"])


def test_fetch_endpoint_ok_and_busy(monkeypatch):
    monkeypatch.setattr(selection_api.wide_build, "build_running", lambda: False)
    monkeypatch.setattr(selection_api.tq_finance, "fetch",
                        lambda *a, **kw: {"ok": True, "api": "get_gp_one_data",
                                          "fields": ["GO3"], "covered": 1})
    r = client.post("/api/selection/tq-finance/fetch", json={
        "source": "go", "codes": ["000001.SZ"], "fields": ["GO3"]})
    assert r.status_code == 200
    assert r.json()["data"]["covered"] == 1

    monkeypatch.setattr(selection_api.wide_build, "build_running", lambda: True)
    r2 = client.post("/api/selection/tq-finance/fetch", json={
        "source": "go", "codes": ["000001.SZ"], "fields": ["GO3"]})
    assert r2.json()["code"] == 409


def test_fetch_endpoint_rejects_unknown_field_and_source(monkeypatch):
    monkeypatch.setattr(selection_api.wide_build, "build_running", lambda: False)
    r = client.post("/api/selection/tq-finance/fetch", json={
        "source": "fn", "codes": ["000001.SZ"], "fields": ["FN999"]})
    assert r.json()["code"] == 400
    assert "FN999" in r.json()["message"]
    r2 = client.post("/api/selection/tq-finance/fetch", json={
        "source": "bad", "codes": ["000001.SZ"], "fields": ["FN1"]})
    assert r2.json()["code"] == 400
