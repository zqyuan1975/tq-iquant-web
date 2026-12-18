"""缠论实盘「演练模式」只读与隔离测试。

关注三件事：
1. 14:30 是唯一决策根：前面某根触发、14:30 未成立 → 不进；
2. 整条链路不写库、不创建下单通道；
3. 价格夹取（涨跌停 / 笼子）按真实口径计算。
"""
from __future__ import annotations

import ast
from pathlib import Path
from typing import Any, Dict, List

import pytest

from core.chan import chan_drill_service as drill


_SECONDS = ["100000", "103000", "110000", "113000", "133000", "140000", "143000", "150000"]
_LABELS = ["10:00", "10:30", "11:00", "11:30", "13:30", "14:00", "14:30", "15:00"]


def _bars(day: str) -> List[Dict[str, Any]]:
    out = []
    for i, (sec, label) in enumerate(zip(_SECONDS, _LABELS)):
        base = 100.0 + i
        out.append({
            "date": day, "second": sec,
            "open": base - 0.2, "high": base + 0.5, "low": base - 0.5,
            "close": base, "volume": 1000 + i * 10,
            "pct_change": 0.5 if i % 2 == 0 else -0.2,
        })
    return out


def _seq(*, early_hit: bool, hit_1430: bool) -> List[Dict[str, Any]]:
    rows = []
    for i, (bar, label) in enumerate(zip(_LABELS, _LABELS)):
        ok = (bar == "10:00" and early_hit) or (bar == "14:30" and hit_1430)
        rows.append({
            "bar": bar, "tradable": bar != "15:00", "entry_ok": ok,
            "macd_golden_cross": ok, "bottom_fractal": ok, "stale": False,
            "volume_ratio": 1.2, "volume_pass": ok, "reason": None if ok else "MACD未金叉",
            "source": "重算",
        })
    return rows


def _artifact() -> Dict[str, Any]:
    return {
        "day": "2026-12-01", "built_at": "2026-12-01T23:08:35", "ok": True,
        "pool_source": "tq_full_market", "pool_size": 100, "after_liquidity": 20,
        "after_risk": 10, "available_codes": 10, "buy_count": 2,
        "stages": [
            {"stage": "market_snapshot", "in": None, "out": 100, "elapsed_s": 1.0},
            {"stage": "liquidity+risk", "in": 100, "out": 10, "dropped": 90, "elapsed_s": 2.0},
            {"stage": "signals", "in": 10, "out": 2, "dropped": 8, "elapsed_s": 0.5},
            {"stage": "three_step", "in": 2, "out": 0, "dropped": 2, "elapsed_s": 0.1},
        ],
        "candidates": [],
        "gate_failed": [
            {"code": "000895", "name": "双汇发展", "stage": "three_step",
             "reason": "威科夫 0/4（须≥2）", "wyckoff_score": 0, "ma_score": 8},
        ],
        "failures": [], "notes": [],
    }


class _GuardDB:
    """任何写操作都直接失败；演练链路必须只读。"""

    def add(self, *a, **k):
        raise AssertionError("演练不得写库")

    def commit(self):
        raise AssertionError("演练不得提交事务")

    def flush(self):
        raise AssertionError("演练不得 flush")

    def query(self, *a, **k):
        raise AssertionError("演练不应查询业务表（reference 可缺省）")


@pytest.fixture
def patched(monkeypatch):
    monkeypatch.setattr(drill.caliber, "last_run", lambda day=None: _artifact())
    monkeypatch.setattr(drill, "_pool_exclusions", lambda day, artifact: {
        "detail_available": True,
        "counts": {"gate_failed": 1, "liquidity_dropped": 90, "risk_dropped": 0, "no_snapshot": 0},
        "liquidity": [{"code": "000002", "name": "万科A", "stage": "liquidity",
                       "reason": "近20日均额不足"}],
        "risk": [], "gate": [], "failures": [],
        "note": "测试明细", "thresholds": {}, "market_liquidity": {},
    })
    monkeypatch.setattr(drill, "_pick_hit_day",
                        lambda code, preferred, max_days=12: ("2026-11-30", True, "测试命中日"))
    monkeypatch.setattr(drill, "_bars_of_day", lambda code, day: _bars(day))
    monkeypatch.setattr(drill, "_min30_rows", lambda code: _bars("2026-11-30") + _bars("2026-12-01"))
    monkeypatch.setattr(drill, "_daily_rows", lambda code, day: [
        {"date": f"2026-11-{i:02d}", "open": 99.0, "high": 101.0, "low": 98.0, "close": 100.0}
        for i in range(1, 21)
    ])
    monkeypatch.setattr(drill, "_sequence", lambda code, day: _seq(
        early_hit=(code == "000333"), hit_1430=(code == "000596")))
    monkeypatch.setattr(drill, "_sheet_reference", lambda db: {
        "sheet_id": 1, "trade_date": "2026-11-27", "code": "000333",
        "name": "美的集团", "status": "approved", "quantity": 500,
        "position_ratio": 0.05, "tier": "①", "clipped_stop": 88.0615,
        "total_asset": 1000000.0,
    })

    def fake_evaluate(db, payload, exclude_id=None):
        return {
            "ok": True, "violations": [],
            "computed": {
                "discipline_version": "1.2", "atr_pct": 0.052,
                "tier": "②", "stop_cap": 0.08, "clipped_stop": 95.0364,
                "stop_pct": 0.078, "position_ratio": 0.04,
                "market_state": "强势", "trade_risk": 0.0031,
                "risk_per_trade": 0.006, "total_asset": payload["account"]["total_asset"],
                "entry_price": payload["entry_price"], "raw_qty": 387.97,
                "quantity": 300, "lot_size": 100,
            },
        }

    from core.chan import chan_discipline_service as discipline
    monkeypatch.setattr(discipline, "evaluate", fake_evaluate)
    monkeypatch.setattr("core.chan.chan_data_service._limit_prices",
                        lambda code, day, name=None: {
                            "prev_close": 104.66, "up": 115.13, "down": 94.19})
    yield


def test_build_drill_is_readonly_and_complete(patched):
    out = drill.build_drill(db=_GuardDB(), date="2026-12-01", total_asset=1_000_000)
    assert out["disclaimer"] == "演练模式 · 不产生真实交易"
    assert out["isolation"]["writes"] == []
    assert out["isolation"]["live_calls"] == []
    assert out["pool"]["available"] is True
    assert out["pool"]["counts"]["candidates"] == 0
    assert out["judgment"]["hit"]["hit"] is True
    assert out["judgment"]["hit"]["code"] == "000596"
    assert out["judgment"]["hit"]["bar_1430"]["entry_ok"] is True
    assert out["judgment"]["miss"]["hit"] is False
    assert out["sizing"]["computed"]["quantity"] == 300
    assert out["pricing"]["final_price"] == 106.01  # 14:30 收线 106.00 + 1 tick
    assert out["routing"]["mock"]["quantity"] == 300
    assert out["routing"]["mock"]["price"] == 106.01
    assert out["reference_sheet"]["quantity"] == 500


def test_1430_is_the_only_decision_bar(patched):
    """10:00 曾触发但 14:30 未成立 → 仍判定为「不进」。"""
    out = drill.build_drill(db=_GuardDB(), date="2026-12-01")
    miss = out["judgment"]["miss"]
    assert miss["hit"] is False
    assert miss["first_signal_bar"] == "10:00"
    assert miss["bar_1430"]["entry_ok"] is False


@pytest.mark.parametrize("mode", ["state_bar", "alive_bar"])
def test_drill_judgment_uses_four_confirm_modes(patched, monkeypatch, mode):
    """演练判定四档：label 用单一出口，hit 取该档 entry_ok 不回落 14:30 单根。"""
    from core.chan import chan_confirm_mode as cm
    monkeypatch.setattr(drill, "_judge_1430",
                        lambda code, day: {"code": code, "confirm_mode": mode,
                                           "entry_ok": True, "first_hit_bar": "10:00"})
    out = drill._judgment_example("000596", "2026-11-30", pick_hit=False,
                                  preferred="2026-11-30")
    assert out["confirm_mode"] == mode
    assert out["confirm_mode_label"] == cm.LABELS[mode]
    assert out["hit"] is True  # 不被 bar_1430 的当根上穿判据覆盖


def test_pricing_clamps_to_limit_and_cage(patched, monkeypatch):
    monkeypatch.setattr("core.chan.chan_data_service._limit_prices",
                        lambda code, day, name=None: {
                            "prev_close": 100.0, "up": 100.02, "down": 90.0})
    monkeypatch.setattr("core.config.load_config",
                        lambda: {"tq_trade": {"price_cage_ratios": {"main": 0.00001}}})
    out = drill._pricing("000596", "2026-11-30", "古井贡酒", 100, 1_000_000)
    assert out["available"] is True
    assert out["raw_price"] == 106.01
    assert out["final_price"] < out["raw_price"]
    kinds = {c["kind"] for c in out["clamps"]}
    assert "limit" in kinds or "cage" in kinds


def test_drill_module_has_no_order_channel_calls():
    """静态隔离：模块里不得出现 make_dispatcher / place_order 调用。"""
    src = Path(drill.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    bad = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in {"make_dispatcher", "place_order"}:
            bad.add(node.attr)
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if "chan_execution_service" in mod or "chan_broker" in mod:
                bad.add(mod)
    assert not bad, f"演练模块不应触碰下单通道：{bad}"
