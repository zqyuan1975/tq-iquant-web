"""缠论候选票池（chan.universe）测试。

覆盖三件事：
1. 默认关闭时逐字不变：不取数、不写票池、缓存标的集合原样返回；
2. 开启后按原包口径重建（TQ 全市场 → vendored 筛选），来源/规模/缺失如实披露；
3. 披露只讲缠论自有口径（总市值分档/换手率/量能系数/妖股暴雷、不设次新剔除），
   不并列其他选股模块的对照项。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest


@pytest.fixture
def universe_env(tmp_path, monkeypatch):
    """隔离配置 + 隔离缓存目录 + 隔离票池落盘路径。"""
    from core import config as core_config
    from core.chan import chan_universe_service as svc

    cache = tmp_path / "state" / "data_cache"
    cache.mkdir(parents=True)
    for code in ("600000", "000001"):
        (cache / f"A_{code}_day.json").write_text(
            json.dumps({"rows": [{"date": "2026-11-27", "close": 10.0}]}),
            encoding="utf-8")
    monkeypatch.setattr(svc, "_cache_dir", lambda: cache)
    monkeypatch.setattr(core_config, "app_root", lambda: tmp_path)

    def _wire(universe_cfg):
        monkeypatch.setattr(
            core_config, "load_config",
            lambda *a, **k: {"chan": {"universe": universe_cfg}})
    _wire({})
    return svc, _wire, tmp_path


def test_disabled_keeps_cache_pool_and_does_not_fetch(universe_env):
    svc, _wire, _tmp = universe_env
    calls = []

    out = svc.rebuild(market_fetcher=lambda day: calls.append(day))

    assert out["ok"] is False and out["reason_code"] == "disabled"
    assert calls == []                               # 关闭时绝不取数
    assert svc.active_codes() == []
    assert svc.merged_codes(["600000"]) == ["600000"]
    assert not (svc._store_path()).exists()          # 不落盘


def test_enabled_rebuilds_pool_and_discloses(universe_env):
    svc, wire, _tmp = universe_env
    wire({"enabled": True, "source": "tq_full_market", "max_codes": 0,
          "fetch_kline": False})
    rows = [{"sec_code": "600519", "sec_name": "贵州茅台", "最新总市值": 2e12,
             "换手率": 1.2, "成交额": 4e9}]
    refreshed = []
    out = svc.rebuild(
        day="2026-11-27",
        market_fetcher=lambda day: (["600519"], rows,
                                    {"turnover_missing": 3, "market_cap_missing": 1,
                                     "name_missing": 2}),
        screen_runner=lambda rows_, query: {"pool_size": 1, "after_liquidity": 1,
                                            "after_risk": 1, "codes": ["600519"],
                                            "liquidity_tracks": {}, "market_liquidity": {}},
        kline_refresher=lambda codes: refreshed.append(codes) or {"ok": True, "results": []},
    )

    assert out["ok"] is True
    assert out["codes"] == ["600519"] and out["added"] == ["600519"]
    assert out["pool_size"] == 1 and out["after_risk"] == 1
    assert out["missing"]["turnover_missing"] == 3
    assert any("换手率缺失 3 只" in n for n in out["notes"])
    assert refreshed == []                           # fetch_kline=false 不补数
    assert svc.active_codes() == ["600519"]
    assert svc.merged_codes(["600000"]) == ["600000", "600519"]


def test_fetch_kline_runs_for_new_codes_only(universe_env):
    svc, wire, _tmp = universe_env
    wire({"enabled": True, "source": "tq_full_market", "fetch_kline": True})
    seen = []

    out = svc.rebuild(
        market_fetcher=lambda day: ([], [{"sec_code": "600000", "sec_name": "浦发银行"}],
                                    {}),
        screen_runner=lambda rows_, query: {"pool_size": 1, "codes": ["600000"]},
        kline_refresher=lambda codes: seen.append(list(codes)) or {"ok": True, "results": []},
    )

    assert out["ok"] is True
    assert seen == []                                # 600000 已在缓存 → 无需补
    assert out["added"] == []


def test_kline_refresh_failure_is_reported_not_silent(universe_env):
    svc, wire, _tmp = universe_env
    wire({"enabled": True, "source": "tq_full_market", "fetch_kline": True})

    out = svc.rebuild(
        market_fetcher=lambda day: ([], [{"sec_code": "300750", "sec_name": "宁德时代"}], {}),
        screen_runner=lambda rows_, query: {"pool_size": 1, "codes": ["300750"]},
        kline_refresher=lambda codes: {"ok": False, "message": "通道闸拒绝"},
    )

    assert out["ok"] is True
    assert out["kline_refresh"]["ok"] is False
    assert any("补日K失败" in n for n in out["notes"])


def test_fetch_error_and_empty_market_are_structured(universe_env):
    svc, wire, _tmp = universe_env
    wire({"enabled": True, "source": "tq_full_market"})

    def _boom(day):
        raise RuntimeError("TQ 通道不可用")

    out = svc.rebuild(market_fetcher=_boom)
    assert out["ok"] is False and out["reason_code"] == "fetch_error"

    out2 = svc.rebuild(market_fetcher=lambda day: ([], [], {"universe_missing": 1}))
    assert out2["ok"] is False and out2["reason_code"] == "empty_market"


def test_max_codes_caps_merged_pool(universe_env):
    svc, wire, _tmp = universe_env
    wire({"enabled": True, "source": "tq_full_market", "max_codes": 2,
          "fetch_kline": False})
    svc.rebuild(
        market_fetcher=lambda day: ([], [{"sec_code": "600519", "sec_name": "贵州茅台"}], {}),
        screen_runner=lambda rows_, query: {"pool_size": 1, "codes": ["600519", "601318"]},
    )

    merged = svc.merged_codes(["600000", "000001"])
    assert merged == ["600000", "000001"]            # 上限 2 只，重建票不再追加


def test_pool_status_discloses_own_caliber(universe_env):
    svc, wire, _tmp = universe_env
    wire({"enabled": True, "source": "tq_full_market"})

    status = svc.pool_status()

    assert status["cache_codes"] == 2
    assert status["chan_thresholds"]["市值口径"] == "总市值"
    assert status["chan_thresholds"]["剔除次新"] is False
    # 只披露缠论自有口径，不再并列其他选股模块的对照阈值
    assert "selection_thresholds" not in status
    note = status["note"]
    assert "总市值分档" in note and "不设次新剔除" in note
    assert "条件选股" not in note and "流通市值" not in note
