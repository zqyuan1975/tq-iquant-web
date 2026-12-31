"""QMT 8795 与掘金 7805 原生批量实验桥的协议一致性测试。

两桥均为独立自包含策略副本（DRY_RUN=True），不与生产 8790 / 7801 共用模块。
本测试验证「一次 POST /batch-orders 桥内连续下单」协议在两引擎上逐字段适配，
并在 DRY_RUN 下零真实下单副作用。
"""
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[4]
BRIDGES = ROOT / "live" / "bridge"


def _load_bridge(name):
    """以独立模块名加载桥源码，避免两桥全局态互相污染。"""
    path = BRIDGES / name
    spec = importlib.util.spec_from_file_location(
        "bridge_test_%s" % path.stem, str(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def bridges():
    """为掘金桥注入 gm SDK 替身（DRY_RUN 路径不调用任何 gm 函数）。"""
    gm = types.ModuleType("gm")
    gm_api = types.ModuleType("gm.api")
    gm_enum = types.ModuleType("gm.enum")
    for fn in ("set_token", "set_account_id", "order_volume", "order_cancel",
               "run", "get_cash", "get_position", "get_execution_reports",
               "get_orders", "get_trading_dates", "history_n", "get_instruments"):
        setattr(gm_api, fn, lambda *a, **kw: None)
    setattr(gm_api, "MODE_LIVE", 1)
    for attr in ("OrderSide_Buy", "OrderSide_Sell", "OrderType_Limit",
                 "PositionEffect_Open", "PositionEffect_Close"):
        setattr(gm_enum, attr, 1)
    saved = {k: sys.modules.get(k) for k in ("gm", "gm.api", "gm.enum")}
    sys.modules["gm"] = gm
    sys.modules["gm.api"] = gm_api
    sys.modules["gm.enum"] = gm_enum
    try:
        qmt = _load_bridge("iquant_bridge_batch.py")
        gold = _load_bridge("goldminer_bridge_batch.py")
        yield qmt, gold
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


def _qmt_ping(qmt):
    raw = qmt._handle("GET", "/ping", {}, b"")
    return json.loads(raw.split(b"\r\n\r\n", 1)[1].decode("utf-8"))


def _qmt_post(qmt, path, payload):
    raw = qmt._handle("POST", path, {},
                      json.dumps(payload).encode("utf-8"))
    return json.loads(raw.split(b"\r\n\r\n", 1)[1].decode("utf-8"))


def test_experimental_ports_and_dry_run_isolated_from_production(bridges):
    qmt, gold = bridges
    assert qmt.PORT == 8795 and gold.PORT == 7805
    assert qmt.DRY_RUN is True and gold.DRY_RUN is True
    assert qmt.MAX_BATCH_ORDERS == gold.MAX_BATCH_ORDERS == 100
    assert qmt.BATCH_TIME_BUDGET_SECONDS == gold.BATCH_TIME_BUDGET_SECONDS == 20.0
    # 生产桥常量未被本实验副本修改
    prod_qmt = _load_bridge("iquant_bridge.py")
    prod_gold = _load_bridge("goldminer_bridge.py")
    assert prod_qmt.PORT == 8790 and prod_qmt.DRY_RUN is False
    assert prod_gold.PORT == 7801 and prod_gold.DRY_RUN is False
    assert "/batch-orders" not in prod_qmt.ENDPOINTS
    assert "/batch-orders" not in prod_gold.ENDPOINTS


def test_ping_declares_same_batch_contract(bridges):
    qmt, gold = bridges
    qp = _qmt_ping(qmt)
    gp = gold.ping_payload()
    for key in ("ok", "dry_run", "batch_max", "batch_time_budget_seconds"):
        assert qp[key] == gp[key], key
    assert set(qp["endpoints"]) == set(gp["endpoints"])
    assert "/batch-orders" in qp["endpoints"]
    assert qp["batch_max"] == 100
    assert qp["batch_time_budget_seconds"] == 20.0
    assert gp["request_queue_size"] == 64


def test_batch_orders_protocol_identical_across_engines(bridges):
    qmt, gold = bridges
    orders = [{"order_id": "BATCH-TEST-%02d" % i, "code": "000001.SZ",
               "op": "sell", "volume": 100, "price": 10.5,
               "price_type": "limit"} for i in range(5)]
    body = {"orders": orders, "time_budget_seconds": 10}
    qres = _qmt_post(qmt, "/batch-orders", body)
    gres = gold.place_order_batch(body)
    assert set(qres) == set(gres)
    for k in ("ok", "total", "processed", "accepted", "rejected",
              "skipped", "truncated", "dry_run"):
        assert qres[k] == gres[k], k
    assert qres["total"] == qres["processed"] == 5
    assert qres["accepted"] == 5 and qres["rejected"] == 0
    assert qres["ok"] is True and qres["dry_run"] is True
    for qi, gi in zip(qres["results"], gres["results"]):
        assert qi["index"] == gi["index"]
        assert qi["order_id"] == gi["order_id"]
        assert qi["code"] == gi["code"]
        assert qi["ok"] == gi["ok"] is True


def test_batch_error_and_budget_semantics_identical(bridges):
    qmt, gold = bridges
    cases = [
        {"orders": []},
        {"orders": [{"order_id": "X"}] * 101},
        {"orders": [{"order_id": "BAD", "code": "000001.SZ", "op": "sell",
                     "volume": 100, "price": 10.0}, "not-an-object"]},
    ]
    for body in cases:
        q = qmt.place_order_batch(body)
        g = gold.place_order_batch(body)
        assert q["ok"] == g["ok"]
        assert q.get("error") == g.get("error")
    # 同一超短预算两桥行为逐字段一致；注入慢 place_order 强制触发截断
    orders = [{"order_id": "B-%d" % i, "code": "000001.SZ", "op": "sell",
               "volume": 100, "price": 10.0} for i in range(5)]
    body = {"orders": orders, "time_budget_seconds": 0.01}
    q = qmt.place_order_batch(body)
    g = gold.place_order_batch(body)
    assert q["truncated"] == g["truncated"]
    assert q["skipped"] == g["skipped"]
    assert q["accepted"] == g["accepted"]
    orig_q, orig_g = qmt.place_order, gold.place_order
    import time as _time
    try:
        qmt.place_order = gold.place_order = lambda o: (_time.sleep(0.3),
                                                        {"ok": True})[1]
        q = qmt.place_order_batch(body)
        g = gold.place_order_batch(body)
        assert q["truncated"] == g["truncated"] is True
        assert q["skipped"] == g["skipped"] == 1
        assert q["processed"] == g["processed"] == 4
        assert q["accepted"] == g["accepted"] == 4
    finally:
        qmt.place_order, gold.place_order = orig_q, orig_g


def test_single_order_endpoint_contract_unchanged(bridges):
    qmt, gold = bridges
    item = {"order_id": "SINGLE-TEST-1", "code": "000001.SZ",
            "op": "sell", "volume": 100, "price": 10.0,
            "price_type": "limit"}
    q = _qmt_post(qmt, "/order", item)
    g = gold.place_order(item)
    assert q["ok"] is True and g["ok"] is True
    assert q.get("dry_run") is True and g.get("dry_run") is True
