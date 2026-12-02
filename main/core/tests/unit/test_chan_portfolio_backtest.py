"""组合级 PIT 回测测试：投研结论复现 + 历史仓位/净值重建。

机制测试用合成数据（无信号 → 曲线/闸门结构）；
真实回放测试用 vendored 真实缓存跑一段区间（判据/纪律/仓位全真实）。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'pf.db'}")
    from core.models import Base, BacktestRecord, ChanBacktestRun, ChanOrderSheet  # noqa: F401
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    yield Session()
    engine.dispose()


def _make_df(closes, start_day=1):
    n = len(closes)
    return [{"date": f"2026-{(i // 28) + 7:02d}-{(i % 28) + 1:02d}",
             "open": float(c), "high": float(c) * 1.01,
             "low": float(c) * 0.99, "close": float(c),
             "volume": 100.0, "amount": float(c) * 100}
            for i, c in enumerate(closes)]


def test_portfolio_engine_mechanics_synthetic():
    """合成单调序列（无缠论买点）：曲线/快照/闸门计数结构完整，权益恒等于本金。"""
    from core.chan.chan_engine_runner import run_portfolio_engine
    dfs = {"600276": _make_df([10 + i * 0.3 for i in range(120)]),
           "002475": _make_df([20 - i * 0.1 for i in range(120)])}
    index_rows = _make_df([3000 + i * 2 for i in range(120)])
    r = run_portfolio_engine(dfs, index_rows)
    assert r["stats"]["n_trades"] == 0
    curve = r["equity_curve"]
    assert len(curve) == 120
    row0, row_last = curve[0], curve[-1]
    # 历史仓位复现字段：现金/市值/持仓明细/大盘状态与总仓
    for key in ("date", "equity", "cash", "market_value", "n_positions",
                "market_state", "cap", "positions"):
        assert key in row0, key
    assert row0["equity"] == pytest.approx(1_000_000)
    assert row_last["equity"] == pytest.approx(1_000_000)
    assert row_last["n_positions"] == 0
    # 大盘总仓随 PIT 指数变化（合成指数低于 FROZEN_V12 破位线 → 收紧）
    assert any(row["cap"] <= 0.3 for row in curve), "指数破位段总仓应收紧"
    gates = r["portfolio_stats"]["gates"]
    for key in ("entries", "max_pos", "freq_day", "market_cap", "month_dd",
                "demon", "wyckoff", "ma", "lots"):
        assert key in gates, key
    assert r["portfolio_stats"]["final_equity"] == pytest.approx(1_000_000)


@pytest.mark.external
def test_portfolio_real_replay_with_positions():
    """真实缓存回放：判据/纪律/仓位全真实；成交带卖出日期与股数；快照含持仓。"""
    from core.chan.chan_backtest_service import _load_dfs, _load_index_rows
    from core.chan.chan_engine_runner import run_portfolio_engine

    start, end = "2026-10-09", "2026-11-27"
    dfs, selected = _load_dfs(start, end, None)
    assert dfs, "真实缓存应覆盖回测区间"
    index_rows = _load_index_rows(end)
    r = run_portfolio_engine(dfs, index_rows, asof=end, start=start)

    curve = r["equity_curve"]
    assert len(curve) >= 30
    assert curve[0]["date"] >= start, "交易轴应从所选区间开始（此前历史只预热）"
    # 逐日快照：现金 + 市值 = 权益（仓位复现的账本恒等式）
    for row in curve:
        assert row["equity"] == pytest.approx(row["cash"] + row["market_value"], abs=1.0)
    # 成交记录：卖出日期非空（sell_date 断链已修复）、股数合法
    for t in r["trades"]:
        assert t.get("sell_date"), t
        assert int(t.get("shares") or 0) > 0
        assert t.get("entry_price") and t.get("sell_price")
    # 仓位约束：单票 ≤5%（铁律）——仅在入场当日复核（此后价格涨跌属市场波动）
    seen_codes = {}
    for row in curve:
        eq = row["equity"]
        for p in row.get("positions") or []:
            if p["code"] not in seen_codes and eq > 0:
                seen_codes[p["code"]] = True
                assert p["market_value"] / eq <= 0.051 + 1e-6, (row["date"], p)
    # 组合统计与闸门计数
    ps = r["portfolio_stats"]
    assert ps["n_days"] == len(curve)
    assert "gates" in ps and "entries" in ps["gates"]
    assert ps["final_equity"] > 0


@pytest.mark.external
def test_service_run_backtest_short_range(db):
    """服务层端到端（短区间回归，2026-11-28 用户实证失败场景）：
    区间 <80 根也能回测（此前缓存只作判据预热、不开仓）；组合回测落
    chan_backtest_run（含 portfolio_stats/gates），零写 backtest_records。"""
    from core.chan.chan_backtest_service import run_backtest as svc_run
    from core.models import BacktestRecord, ChanBacktestRun
    before = db.query(BacktestRecord).count()
    result = svc_run(db, "2026-11-10", "2026-11-27", None, "短区间回归")
    assert result["status"] == "completed", result
    run = db.get(ChanBacktestRun, result["run_id"])
    snap = json.loads(run.params_snapshot)
    assert snap["engine"] == "run_portfolio_backtest"
    ps = snap["portfolio_stats"]
    assert ps["n_days"] == 14, ps            # 2026-11-10~11-27 的交易日数
    assert "gates" in ps
    assert run.n_symbols and run.n_symbols > 0
    detail = json.loads(run.detail_json)
    snaps = detail["snapshots"]
    assert snaps[0]["snap_date"] == "2026-11-10"
    assert snaps[-1]["snap_date"] == "2026-11-27"
    assert "cash" in snaps[0] and "market_value" in snaps[0]
    assert db.query(BacktestRecord).count() == before
    # 零成交时必须显式标注（此前只回一条平曲线，用户无法判断是哪道闸卡住）
    warnings = [str(w) for w in detail["record"]["warnings"]]
    assert any("开仓闸漏斗" in w for w in warnings), warnings
    assert any("成交 0 笔" in w for w in warnings), warnings


@pytest.mark.external
def test_wyckoff_window_controls_pool_and_funnel_invariant():
    """威科夫口径决定「出池」样本；两段漏斗各自闭合（出池段/成交段互不串账）。

    2026-11-30 实证：2026-08-03~11-27 共 15472 个候选 code-day，同 bar 口径下
    与缠论买点同日共振 0 次 → 出池 0，回测只能得到平曲线。
    2026-11-30 起成交链改两段式（T 日盘后出池 → T+1 30 分钟确认 + 窗口成交），
    故本用例断言的是「出池」而非「成交」：成交还额外受 30 分钟底分型+MACD 金叉
    （14:30 已闭合根）约束，见 test_chan_backtest_fill_caliber.py。
    """
    from core.chan.chan_backtest_service import _load_dfs, _load_index_rows, _engine_config
    from core.chan.chan_engine_runner import run_portfolio_engine

    start, end = "2026-08-03", "2026-09-30"
    codes = ["000651", "002179", "300413", "000001", "000776", "000333"]
    dfs, _ = _load_dfs(start, end, codes)
    if not dfs:
        pytest.skip("无 vendored 日线缓存，跳过真实回放")
    index_rows = _load_index_rows(end)
    strict = run_portfolio_engine(dfs, index_rows, asof=end, start=start,
                                  config={**_engine_config(), "wyckoff_window": 1})
    relaxed = run_portfolio_engine(dfs, index_rows, asof=end, start=start,
                                   config={**_engine_config(), "wyckoff_window": 5})
    gs = strict["portfolio_stats"]["gates"]
    gr = relaxed["portfolio_stats"]["gates"]
    assert gs["pending"] == 0, gs
    assert gr["pending"] > 0, gr
    # 出池段：每个被扫描的 code-day 恰好落在一个出口上
    assert sum(gs[k] for k in ("demon", "wyckoff", "ma", "no_signal",
                               "data_mismatch", "atr_unavailable",
                               "pending")) == gs["scanned"], gs
    # 成交段：每个出池候选恰好落在一个出口上（含 30 分钟未确认）
    assert sum(gr[k] for k in ("no_confirm", "no_minute", "no_session",
                               "data_mismatch_entry", "skip_held", "max_pos", "cash",
                               "market_cap", "lots", "bad_stop", "freq_day",
                               "freq_day_pct", "entries")) == gr["pending"], gr
    assert gr["entries"] <= gr["pending"]
    # 成交必须来自 1 分钟窗口（或显式降级），不得出现无来源成交
    assert gr["fill_1m"] + gr["fill_30m"] + gr["fill_daily"] == gr["entries"], gr

