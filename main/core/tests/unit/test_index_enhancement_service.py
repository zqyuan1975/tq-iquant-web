# -*- coding: utf-8 -*-
"""指数增强编排服务单测（mock 行情与卫星回测，验证链路与落库）。"""
from __future__ import annotations

import json
from datetime import date, timedelta

import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.models import BacktestRecord, Base, PortfolioStrategy
from core.services import index_enhancement as svc


def _db():
    db = sessionmaker(bind=create_engine("sqlite:///:memory:"))()
    Base.metadata.create_all(db.get_bind())
    ps = PortfolioStrategy(
        name="卫星组合", stock_pool_id=1, initial_capital=10_000_000,
        benchmark_index="000905.SH",
    )
    db.add(ps)
    db.commit()
    db.refresh(ps)
    return db, ps


def _dates(n=8, start=date(2026, 1, 5)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def test_config_crud_and_validation():
    db, ps = _db()
    data, err = svc.create_config(db, {
        "name": "500指增", "portfolio_strategy_id": ps.id,
        "core_weight": 1.5,
    })
    assert err is not None
    data, err = svc.create_config(db, {
        "name": "500指增", "portfolio_strategy_id": ps.id,
        "core_weight": 0.75, "satellite_time_stop_bars": 15,
    })
    assert err is None
    assert data["core_weight"] == pytest.approx(0.75)
    assert data["satellite_exit_mode"] == "hybrid"
    assert len(svc.list_configs(db)) == 1

    updated, err = svc.update_config(db, data["id"], {"rebalance_mode": "daily"})
    assert err is None and updated["rebalance_mode"] == "daily"
    done, msg = svc.delete_config(db, data["id"])
    assert done and msg is None
    assert svc.list_configs(db) == []


def test_truncate_stale_total_return_index():
    series = {date(2026, 1, 5): 1000.0, date(2026, 1, 6): 1001.0,
              date(2026, 1, 7): 1001.0, date(2026, 1, 8): 1001.0}
    out = svc._truncate_stale_index(series)
    assert list(out.keys()) == [date(2026, 1, 5), date(2026, 1, 6)]


def _h00905_pair(n=40):
    """真实形态夹具：H00905.CSI 内部一段被冻结成常数，尾端又恢复跳动。

    价格指数 000905.SH 每日正常波动（±0.3%~0.4%），全收益在 i∈[12,22) 这 10 个
    交易日被冻结（日收益恒 0），之后恢复「价格收益 + 分红」的正常走高。旧判据
    只认「末值恒定」，期间存在跳动就认为序列一直有效 → 假数据被当基准用。
    """
    ds = _dates(n)
    px, tr = {}, {}
    px_level, tr_level = 6000.0, 7000.0
    for i, d in enumerate(ds):
        if i:
            px_ret = 0.004 if i % 2 else -0.003
            px_level *= 1.0 + px_ret
            if not 12 <= i < 22:
                tr_level *= 1.0 + px_ret + 0.0002
        px[d], tr[d] = round(px_level, 4), round(tr_level, 4)
    return ds, tr, px


def test_truncate_stale_detects_internal_freeze_block_with_tail_jump():
    """内部冻结块 + 尾端跳动：从第一个 stale 日（全收益日收益 0、价格指数在动）截断。"""
    ds, tr, px = _h00905_pair()
    out = svc._truncate_stale_index(tr, px)
    assert list(out) == ds[:12]
    # 冻结块本身确实「日收益恒 0」而同日价格指数在动（夹具形态断言）
    assert tr[ds[12]] == tr[ds[11]]
    assert abs(px[ds[12]] / px[ds[11]] - 1.0) > 0.001
    # 旧判据（无价格指数对照）识别不出该形态：尾端仍在跳动 → 整段保留
    assert len(svc._truncate_stale_index(tr)) == len(tr)


def test_truncate_stale_keeps_normal_total_return_series():
    """正常序列（全收益日收益 = 价格收益 + 分红，比值逐年递增）不被误截。"""
    ds = _dates(40)
    px, tr = {}, {}
    px_level, tr_level = 6000.0, 7000.0
    for i, d in enumerate(ds):
        if i:
            px_ret = 0.003 if i % 3 else -0.0025
            px_level *= 1.0 + px_ret
            tr_level *= 1.0 + px_ret + 0.0003  # 分红再投 → 永远比价格指数走得好
        px[d], tr[d] = round(px_level, 4), round(tr_level, 4)
    assert svc._truncate_stale_index(tr, px) == tr
    assert tr[ds[-1]] / px[ds[-1]] > tr[ds[0]] / px[ds[0]]


def test_stale_internal_freeze_truncates_benchmark_valid_until(monkeypatch):
    """编排层：主基准（全收益）内部冻结时，benchmark_valid_until 停在最后一个有效日。"""
    db, ps = _db()
    cfg, err = svc.create_config(db, {
        "name": "500指增", "portfolio_strategy_id": ps.id, "core_weight": 0.8,
    })
    assert err is None
    rec = BacktestRecord(
        portfolio_strategy_id=ps.id, name="卫星", start_date=date(2026, 1, 5),
        end_date=date(2026, 1, 14), status="completed",
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)

    ds, tr, px = _h00905_pair()
    monkeypatch.setattr(svc, "run_backtest", lambda *a, **kw: {"record_id": rec.id})
    monkeypatch.setattr(svc, "get_record_detail", lambda *a, **kw: {
        "record": {"warnings": []},
        "snapshots": [{"snap_date": d.isoformat(),
                       "total_value": 2_000_000.0 * (1 + 0.001 * i)}
                      for i, d in enumerate(ds)],
        "trades": [],
    })

    def fake_fetch(codes, start, end):
        opens = {c: {d: 10.0 + 0.01 * i for i, d in enumerate(ds)} for c in codes}
        closes = {c: {d: 10.0 + 0.02 * i for i, d in enumerate(ds)} for c in codes}
        closes["000905.SH"] = px
        closes["H00905.CSI"] = tr
        return opens, closes

    monkeypatch.setattr(svc, "_fetch_market", fake_fetch)
    result = svc.run_index_enhancement(db, cfg["id"], ds[0], ds[-1])
    assert result["status"] == "completed"
    m = result["metrics"]
    assert m["benchmark_index"] == "H00905.CSI"
    # 第一个 stale 日 = ds[12] → 有效区间截到 ds[:12]
    assert m["benchmark_valid_until"] == ds[11].isoformat()
    assert m["bars"] == 12
    assert len(result["daily_series"]) == 12


def test_run_pipeline_wires_hybrid_satellite_and_stores_metrics(monkeypatch):
    db, ps = _db()
    cfg, err = svc.create_config(db, {
        "name": "500指增", "portfolio_strategy_id": ps.id,
        "core_weight": 0.8, "satellite_exit_mode": "hybrid",
        "satellite_time_stop_bars": 20,
    })
    assert err is None
    rec = BacktestRecord(
        portfolio_strategy_id=ps.id, name="卫星", start_date=date(2026, 1, 5),
        end_date=date(2026, 1, 14), status="completed",
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)

    captured = {}

    def fake_run(db_arg, ps_arg, req):
        captured["req"] = req
        return {"record_id": rec.id, "trades_count": 0, "snapshots_count": 0}

    ds = _dates(8)
    def fake_detail(db_arg, record_id):
        return {
            "snapshots": [{"snap_date": d.isoformat(), "total_value": 2_000_000.0 * (1 + 0.001 * i)}
                          for i, d in enumerate(ds)],
            "trades": [],
        }

    def fake_fetch(codes, start, end):
        opens = {c: {d: 10.0 + 0.01 * i for i, d in enumerate(ds)} for c in codes}
        closes = {c: {d: 10.0 + 0.02 * i for i, d in enumerate(ds)} for c in codes}
        closes["000905.SH"] = {d: 1000.0 + i for i, d in enumerate(ds)}
        closes["H00905.CSI"] = {d: 1000.0 + i for i, d in enumerate(ds[:6])}
        return opens, closes

    monkeypatch.setattr(svc, "run_backtest", fake_run)
    monkeypatch.setattr(svc, "get_record_detail", fake_detail)
    monkeypatch.setattr(svc, "_fetch_market", fake_fetch)

    result = svc.run_index_enhancement(db, cfg["id"], ds[0], ds[-1])
    assert result["status"] == "completed"
    assert result["satellite_record_id"] == rec.id
    assert captured["req"].exit_mode == "hybrid"
    assert captured["req"].time_stop_bars == 20
    assert captured["req"].pool_pit_enabled is True
    assert result["config_snapshot"]["core_weight"] == pytest.approx(0.8)
    m = result["metrics"]
    # 主口径基准 = 全收益指数（H00905.CSI 只到第 6 日 → 主区间截断到该日）
    assert m["bars"] == 6
    assert m["benchmark_index"] == "H00905.CSI"
    assert m["benchmark_caliber"] == "total_return"
    assert m["benchmark_source"] == "total_return_index"
    assert m["benchmark_valid_until"] == ds[5].isoformat()
    # 价格指数 000905.SH 保留为对照口径（与主口径同一批有效交易日）
    assert m["compare_index"] == "000905.SH"
    assert m["compare_benchmark"]["bars"] == 6
    assert "total_return_benchmark" not in m
    assert m["te_annual"] is not None
    assert len(result["daily_series"]) == 6
    # 再次读取应一致（落库可复现）
    reloaded = svc.get_run(db, result["id"])
    assert reloaded["metrics"]["total_return"] == pytest.approx(m["total_return"])
    # 有历史运行的配置不可删除（外键 RESTRICT + 研究资产保护）
    done, msg = svc.delete_config(db, cfg["id"])
    assert not done and "运行记录" in msg


def test_run_failure_persists_error(monkeypatch):
    db, ps = _db()
    cfg, _ = svc.create_config(db, {"name": "x", "portfolio_strategy_id": ps.id})
    monkeypatch.setattr(svc, "run_backtest", lambda *a, **kw: {"status": "failed", "error": "行情不可用"})
    res = svc.run_index_enhancement(db, cfg["id"], date(2026, 1, 5), date(2026, 1, 14))
    assert res["status"] == "failed"
    assert "行情不可用" in res["error_message"]


def test_failed_run_exposes_unified_error_key(monkeypatch):
    """失败返回契约统一（#16）：单次 run 与批量内联失败项都读 ``error``。"""
    db, ps = _db()
    cfg, _ = svc.create_config(db, {"name": "x", "portfolio_strategy_id": ps.id})
    monkeypatch.setattr(svc, "run_backtest",
                        lambda *a, **kw: {"status": "failed", "error": "行情不可用"})
    res = svc.run_index_enhancement(db, cfg["id"], date(2026, 1, 5), date(2026, 1, 14))
    assert res["status"] == "failed"
    assert "行情不可用" in res["error"]
    assert res["error"] == res["error_message"]
    # 未落 run 的失败（如配置不存在）与批量内联项同形
    inline = svc.run_index_enhancement(db, 9999, date(2026, 1, 5), date(2026, 1, 14))
    assert inline == {"status": "failed", "error": "指增配置不存在"}
    assert svc.run_batch(db, [9999], date(2026, 1, 5), date(2026, 1, 14)) == [inline]


def test_run_lock_is_cross_process(monkeypatch, tmp_path):
    """多 worker 下运行锁必须跨进程（文件锁），不是进程内 threading.Lock。"""
    import core.runtime as rt
    from core.runtime import InstanceLock

    monkeypatch.setattr(rt, "runtime_dir", lambda: tmp_path)
    db, ps = _db()
    cfg, _ = svc.create_config(db, {"name": "x", "portfolio_strategy_id": ps.id})
    held = InstanceLock(tmp_path / svc._RUN_LOCK_FILE)
    assert held.acquire() is True
    try:
        res = svc.run_index_enhancement(db, cfg["id"], date(2026, 1, 5),
                                        date(2026, 1, 14))
    finally:
        held.release()
    assert res == {"status": "failed", "error": "已有指增编排运行中，请稍后重试"}


def test_satellite_formula_failure_rejects_run(monkeypatch):
    """卫星腿公式执行失败（如 ErrorId=19 部分结果被拒）时不得产出伪完整指增 run。"""
    db, ps = _db()
    cfg, _ = svc.create_config(db, {"name": "x", "portfolio_strategy_id": ps.id})
    rec = BacktestRecord(
        portfolio_strategy_id=ps.id, name="卫星", start_date=date(2026, 1, 5),
        end_date=date(2026, 1, 14), status="completed",
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)
    monkeypatch.setattr(svc, "run_backtest", lambda *a, **kw: {"record_id": rec.id})
    monkeypatch.setattr(svc, "get_record_detail", lambda *a, **kw: {
        "record": {
            "warnings": [
                "策略「创懿积恒中证500绝对收益」(1d) 公式执行失败："
                "ErrorId=19 公式执行返回数据过多，未能完整加载全部股票；已拒绝部分结果"
            ]
        },
        "snapshots": [],
        "trades": [],
    })
    res = svc.run_index_enhancement(db, cfg["id"], date(2026, 1, 5), date(2026, 1, 14))
    assert res["status"] == "failed"
    assert "ErrorId=19" in res["error_message"]


def test_legacy_run_backfills_relative_metrics_and_api_prefix():
    """老 run 缺相对收益字段时按日序列补齐；路由遵循全站 /api 前缀规范。"""
    from core.api.index_enhancement import router
    from core.models import IndexEnhancementRun

    assert router.prefix == "/api/index-enhancement"
    db, ps = _db()
    cfg, _ = svc.create_config(db, {"name": "legacy", "portfolio_strategy_id": ps.id})
    ds = _dates(6)
    # 首日总值 980 万 < 初始资金 1000 万（模拟首日建仓费用/滑点），
    # 用于验证累计超额以 initial_capital 而非首日总值为基期
    rows = [
        {"date": d.isoformat(), "total_value": 9_800_000.0 + 140_000.0 * i,
         "benchmark_close": 1000.0 * (1 + 0.008 * i), "core_weight_actual": 0.8}
        for i, d in enumerate(ds)
    ]
    run = IndexEnhancementRun(
        config_id=cfg["id"], status="completed", config_snapshot="{}",
        start_date=ds[0], end_date=ds[-1],
        metrics_json=json.dumps({
            "version": "idx_enh_v1", "bars": 6, "te_annual": 0.05,
            "initial_capital": 10_000_000.0, "total_return": 0.05,
            "benchmark_return": 0.04,
        }),
        daily_series_json=json.dumps(rows),
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    out = svc.get_run(db, run.id)
    m = out["metrics"]
    assert m["te_annual"] == 0.05  # 已有字段不被覆盖
    assert m["active_win_rate"] == pytest.approx(1.0)
    assert m["active_cumulative"] == pytest.approx(
        m["total_return"] - m["benchmark_return"], abs=1e-6)
    assert m["beta"] is not None
    assert len(m["yearly"]) == 1


def test_satellite_record_exposes_link_to_index_enhancement_run():
    """指增编排的卫星腿记录在回测列表/详情中暴露关联 run ID，供跳相对收益视图。"""
    from core.models import IndexEnhancementRun
    from core.services import backtest_service as bt

    db, ps = _db()
    cfg, _ = svc.create_config(db, {"name": "link", "portfolio_strategy_id": ps.id})
    rec = BacktestRecord(
        portfolio_strategy_id=ps.id, name="卫星腿", start_date=date(2026, 1, 5),
        end_date=date(2026, 1, 14), status="completed",
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)
    run = IndexEnhancementRun(
        config_id=cfg["id"], status="completed", config_snapshot="{}",
        satellite_record_id=rec.id, start_date=date(2026, 1, 5), end_date=date(2026, 1, 14),
        metrics_json="{}", daily_series_json="[]",
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    listed = {r["id"]: r for r in bt.list_records(db)}
    assert listed[rec.id]["index_enhancement_run_id"] == run.id
    detail = bt.get_record_detail(db, rec.id)
    assert detail["index_enhancement_run_id"] == run.id
    # 普通回测记录不被误关联
    other = BacktestRecord(
        portfolio_strategy_id=ps.id, name="普通", start_date=date(2026, 1, 5),
        end_date=date(2026, 1, 14), status="completed",
    )
    db.add(other)
    db.commit()
    assert {r["id"]: r for r in bt.list_records(db)}[other.id]["index_enhancement_run_id"] is None


def test_ensure_preset_configs_deploys_four_tiers_idempotently():
    """四档预设(9:1/8:2/7.5:2.5/7:3)幂等部署，并把老 buy_hold 校正为 daily。"""
    from core.models import IndexEnhancementConfig, IndexEnhancementRun

    db, ps = _db()
    old, err = svc.create_config(db, {
        "name": "中证500指增 8:2（核心:卫星）", "portfolio_strategy_id": ps.id,
        "core_weight": 0.8, "rebalance_mode": "buy_hold",
    })
    assert err is None
    db.add(IndexEnhancementRun(
        config_id=old["id"], config_snapshot="{}", status="completed",
        start_date=date(2026, 1, 5), end_date=date(2026, 1, 14),
    ))
    db.commit()

    first = svc.ensure_preset_configs(db, ps.id)
    assert [c["tier"] for c in first] == ["9:1", "8:2", "7.5:2.5", "7:3"]
    by_name = {c["name"]: c for c in first}
    assert by_name[old["name"]]["id"] == old["id"]  # 复用原配置，不破坏历史 run 外键
    assert by_name[old["name"]]["rebalance_mode"] == "daily"
    assert by_name[old["name"]]["core_weight"] == pytest.approx(0.8)
    second = svc.ensure_preset_configs(db, ps.id)
    assert [(c["id"], c["core_weight"]) for c in second] == [
        (c["id"], c["core_weight"]) for c in first]
    assert db.query(IndexEnhancementConfig).count() == 4


def test_satellite_record_reused_across_four_tiers(monkeypatch):
    """同窗口四档只跑一次卫星腿，其余档位复用真实 BacktestRecord。"""
    db, ps = _db()
    ds = _dates(8)
    rec = BacktestRecord(
        portfolio_strategy_id=ps.id, name="老配置·卫星",
        start_date=ds[0], end_date=ds[-1], status="completed",
        params_snapshot=json.dumps({
            "exit_mode": "hybrid", "time_stop_bars": 20,
            "dividend_mode": "exact", "initial_capital": 10_000_000,
            "pool_timeline": {"enabled": True}, "data": {"hash": "fixed"},
        }),
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)

    calls = {"run_backtest": 0, "detail": 0}

    def fake_run(db_arg, ps_arg, req):
        calls["run_backtest"] += 1
        return {"record_id": rec.id}

    def fake_detail(db_arg, record_id):
        calls["detail"] += 1
        return {
            "record": {"warnings": []},
            "snapshots": [{"snap_date": d.isoformat(), "total_value": 2_000_000.0 * (1 + 0.001 * i)}
                          for i, d in enumerate(ds)],
            "trades": [],
        }

    def fake_fetch(codes, start, end):
        opens = {c: {d: 10.0 + 0.01 * i for i, d in enumerate(ds)} for c in codes}
        closes = {c: {d: 10.0 + 0.02 * i for i, d in enumerate(ds)} for c in codes}
        closes["000905.SH"] = {d: 1000.0 + i for i, d in enumerate(ds)}
        closes["H00905.CSI"] = {d: 1000.0 + i for i, d in enumerate(ds)}
        return opens, closes

    monkeypatch.setattr(svc, "run_backtest", fake_run)
    monkeypatch.setattr(svc, "get_record_detail", fake_detail)
    monkeypatch.setattr(svc, "_fetch_market", fake_fetch)

    results = []
    for label, w in [("9:1", 0.9), ("8:2", 0.8), ("7.5:2.5", 0.75), ("7:3", 0.7)]:
        cfg, err = svc.create_config(db, {
            "name": "中证500指增 %s（核心:卫星）" % label,
            "portfolio_strategy_id": ps.id, "core_weight": w,
            "rebalance_mode": "daily",
        })
        assert err is None
        results.append(svc.run_index_enhancement(db, cfg["id"], ds[0], ds[-1]))

    assert calls["run_backtest"] == 0  # 已有同参数卫星记录，四档全部复用
    assert all(r["status"] == "completed" for r in results)
    assert all(r["satellite_record_id"] == rec.id for r in results)
    assert all(r["metrics"]["satellite_reused"] is True for r in results)
    assert [r["metrics"]["tier"] for r in results] == ["9:1", "8:2", "7.5:2.5", "7:3"]
    # TE 随核心权重单调变化：本用例的行情夹具里核心腿（ETF 序列）离基准更远、
    # 卫星腿更近，资金守恒修复后（不再凭空加减成交额）核心越重 TE 越高；
    # 旧实现在每次调仓日注入伪跳变，才呈现相反方向。
    assert (results[0]["metrics"]["te_annual"] > results[-1]["metrics"]["te_annual"])


def test_satellite_reuse_rejects_strategy_param_change(monkeypatch):
    """策略/公式参数在上次卫星回测后改动，不得复用旧 BacktestRecord。"""
    from core.models import Formula, Strategy, IndexEnhancementConfig
    from core.services.backtest_service import _strategy_snapshot_rows

    db, ps = _db()
    ds = _dates(6)
    formula = Formula(name="创懿动量模型", content="A:", engine="tq")
    db.add(formula)
    db.commit()
    db.refresh(formula)
    st = Strategy(portfolio_id=ps.id, name="卫星策略", formula_id=formula.id,
                  period="1d", role="independent", max_positions=50)
    db.add(st)
    db.commit()
    db.refresh(st)

    old_snap = _strategy_snapshot_rows([st])
    # 旧回测时的策略最大持仓 = 30，随后被改成 50
    old_snap[0]["max_positions"] = 30
    rec = BacktestRecord(
        portfolio_strategy_id=ps.id, name="旧参数卫星",
        start_date=ds[0], end_date=ds[-1], status="completed",
        params_snapshot=json.dumps({
            "exit_mode": "hybrid", "time_stop_bars": 20,
            "dividend_mode": "exact", "initial_capital": 10_000_000,
            "pool_timeline": {"enabled": True},
            "strategies": old_snap,
        }),
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)
    cfg = IndexEnhancementConfig(
        name="指增", portfolio_strategy_id=ps.id, core_weight=0.8,
        rebalance_mode="daily", satellite_exit_mode="hybrid",
        satellite_time_stop_bars=20,
    )
    db.add(cfg)
    db.commit()
    db.refresh(cfg)

    calls = {"run": 0}

    def fake_run(db_arg, ps_arg, req):
        calls["run"] += 1
        return {"record_id": rec.id}

    def fake_detail(db_arg, record_id):
        return {
            "record": {"warnings": []},
            "snapshots": [{"snap_date": d.isoformat(), "total_value": 2_000_000.0}
                          for d in ds],
            "trades": [],
        }

    def fake_fetch(codes, start, end):
        opens = {c: {d: 10.0 for d in ds} for c in codes}
        closes = {c: {d: 10.0 for d in ds} for c in codes}
        closes["000905.SH"] = {d: 1000.0 + i for i, d in enumerate(ds)}
        closes["H00905.CSI"] = {d: 1000.0 + i for i, d in enumerate(ds)}
        return opens, closes

    monkeypatch.setattr(svc, "run_backtest", fake_run)
    monkeypatch.setattr(svc, "get_record_detail", fake_detail)
    monkeypatch.setattr(svc, "_fetch_market", fake_fetch)
    res = svc.run_index_enhancement(db, cfg.id, ds[0], ds[-1])
    assert res["status"] == "completed"
    assert calls["run"] == 1
    assert res["metrics"]["satellite_reused"] is False


def test_satellite_reuse_rejects_formula_update(monkeypatch):
    """公式内容在卫星回测后被修改，不得复用旧记录。"""
    from core.models import Formula, Strategy, IndexEnhancementConfig
    from core.services.backtest_service import _strategy_snapshot_rows

    db, ps = _db()
    ds = _dates(6)
    formula = Formula(name="创懿动量模型", content="OLD:", engine="tq")
    db.add(formula)
    db.commit()
    db.refresh(formula)
    st = Strategy(portfolio_id=ps.id, name="卫星策略", formula_id=formula.id,
                  period="1d", role="independent")
    db.add(st)
    db.commit()
    db.refresh(st)
    snap = _strategy_snapshot_rows([st])
    rec = BacktestRecord(
        portfolio_strategy_id=ps.id, name="旧公式卫星",
        start_date=ds[0], end_date=ds[-1], status="completed",
        params_snapshot=json.dumps({
            "exit_mode": "hybrid", "time_stop_bars": 20,
            "dividend_mode": "exact", "initial_capital": 10_000_000,
            "pool_timeline": {"enabled": True}, "strategies": snap,
        }),
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)
    formula.content = "NEW:"
    db.commit()
    cfg = IndexEnhancementConfig(
        name="指增", portfolio_strategy_id=ps.id, core_weight=0.8,
        rebalance_mode="daily", satellite_exit_mode="hybrid",
        satellite_time_stop_bars=20,
    )
    db.add(cfg)
    db.commit()
    db.refresh(cfg)

    calls = {"run": 0}

    def fake_run(db_arg, ps_arg, req):
        calls["run"] += 1
        return {"record_id": rec.id}

    def fake_detail(db_arg, record_id):
        return {
            "record": {"warnings": []},
            "snapshots": [{"snap_date": d.isoformat(), "total_value": 2_000_000.0}
                          for d in ds],
            "trades": [],
        }

    def fake_fetch(codes, start, end):
        opens = {c: {d: 10.0 for d in ds} for c in codes}
        closes = {c: {d: 10.0 for d in ds} for c in codes}
        closes["000905.SH"] = {d: 1000.0 + i for i, d in enumerate(ds)}
        closes["H00905.CSI"] = {d: 1000.0 + i for i, d in enumerate(ds)}
        return opens, closes

    monkeypatch.setattr(svc, "run_backtest", fake_run)
    monkeypatch.setattr(svc, "get_record_detail", fake_detail)
    monkeypatch.setattr(svc, "_fetch_market", fake_fetch)
    res = svc.run_index_enhancement(db, cfg.id, ds[0], ds[-1])
    assert res["status"] == "completed"
    assert calls["run"] == 1
    assert res["metrics"]["satellite_reused"] is False



def test_satellite_params_wired_frozen_and_guard_default(monkeypatch):
    """自定义卫星参数透传 run_backtest、冻结在配置快照并显式告警；默认配置零覆盖。"""
    db, ps = _db()
    ds = _dates(6)
    overrides = {
        "fee_reserve_enabled": True,
        "capacity_model": "sqrt",
        "capacity_impact_k": 0.1,
        "limit_fill_enabled": True,
        "oos_gate_min_ratio": 0.3,
    }
    cfg, err = svc.create_config(db, {
        "name": "指增自定义卫星", "portfolio_strategy_id": ps.id,
        "satellite_params": overrides,
    })
    assert err is None and cfg["satellite_params"] == overrides
    captured = {}

    def fake_run(db_arg, ps_arg, req):
        captured["req"] = req
        return {"record_id": 1}

    def fake_detail(db_arg, record_id):
        return {
            "record": {"warnings": []},
            "snapshots": [{"snap_date": d.isoformat(), "total_value": 2_000_000.0}
                          for d in ds],
            "trades": [],
        }

    def fake_fetch(codes, start, end):
        opens = {c: {d: 10.0 for d in ds} for c in codes}
        closes = {c: {d: 10.0 + 0.01 * i for i, d in enumerate(ds)} for c in codes}
        closes["000905.SH"] = {d: 1000.0 + i for i, d in enumerate(ds)}
        closes["H00905.CSI"] = {d: 1000.0 + i for i, d in enumerate(ds)}
        return opens, closes

    monkeypatch.setattr(svc, "run_backtest", fake_run)
    monkeypatch.setattr(svc, "get_record_detail", fake_detail)
    monkeypatch.setattr(svc, "_fetch_market", fake_fetch)
    res = svc.run_index_enhancement(db, cfg["id"], ds[0], ds[-1])
    assert res["status"] == "completed"
    req = captured["req"]
    assert req.fee_reserve_enabled is True
    assert req.capacity_model == "sqrt"
    assert req.capacity_impact_k == pytest.approx(0.1)
    assert req.limit_fill_enabled is True
    assert req.oos_gate_min_ratio == pytest.approx(0.3)
    # 指增专属口径不被卫星覆盖篡改（防漂移）
    assert req.dividend_mode == "exact"
    assert req.pool_pit_enabled is True
    assert req.exit_mode == "hybrid"
    assert req.time_stop_bars == 20
    m = res["metrics"]
    assert m["satellite_params_customized"] is True
    assert m["satellite_params"] == overrides
    assert res["config_snapshot"]["satellite_params"] == overrides
    assert any("自定义回测参数" in str(w) for w in m["warnings"])
    # 默认配置：零覆盖、无告警
    cfg2, _ = svc.create_config(db, {"name": "默认", "portfolio_strategy_id": ps.id})
    res2 = svc.run_index_enhancement(db, cfg2["id"], ds[0], ds[-1])
    req2 = captured["req"]
    assert req2.capacity_model is None and req2.fee_reserve_enabled is False
    assert req2.limit_fill_enabled is False
    assert res2["metrics"]["satellite_params_customized"] is False
    assert not any("自定义回测参数" in str(w) for w in res2["metrics"]["warnings"])


def test_satellite_reuse_rejects_override_mismatch(monkeypatch):
    """卫星覆盖参数与旧记录快照不一致时，不得复用旧 BacktestRecord。"""
    db, ps = _db()
    ds = _dates(6)
    rec = BacktestRecord(
        portfolio_strategy_id=ps.id, name="旧默认卫星",
        start_date=ds[0], end_date=ds[-1], status="completed",
        params_snapshot=json.dumps({
            "exit_mode": "hybrid", "time_stop_bars": 20,
            "dividend_mode": "exact", "initial_capital": 10_000_000,
            "pool_timeline": {"enabled": True},
        }),
    )
    db.add(rec)
    db.commit()
    db.refresh(rec)
    cfg, _ = svc.create_config(db, {
        "name": "指增", "portfolio_strategy_id": ps.id,
        "satellite_params": {"capacity_model": "sqrt"},
    })
    calls = {"run": 0}

    def fake_run(db_arg, ps_arg, req):
        calls["run"] += 1
        return {"record_id": rec.id}

    def fake_detail(db_arg, record_id):
        return {
            "record": {"warnings": []},
            "snapshots": [{"snap_date": d.isoformat(), "total_value": 2_000_000.0}
                          for d in ds],
            "trades": [],
        }

    def fake_fetch(codes, start, end):
        opens = {c: {d: 10.0 for d in ds} for c in codes}
        closes = {c: {d: 10.0 + 0.01 * i for i, d in enumerate(ds)} for c in codes}
        closes["000905.SH"] = {d: 1000.0 + i for i, d in enumerate(ds)}
        closes["H00905.CSI"] = {d: 1000.0 + i for i, d in enumerate(ds)}
        return opens, closes

    monkeypatch.setattr(svc, "run_backtest", fake_run)
    monkeypatch.setattr(svc, "get_record_detail", fake_detail)
    monkeypatch.setattr(svc, "_fetch_market", fake_fetch)
    res = svc.run_index_enhancement(db, cfg["id"], ds[0], ds[-1])
    assert res["status"] == "completed"
    assert calls["run"] == 1
    assert res["metrics"]["satellite_reused"] is False
