"""入场口径档位（strict / loose / doc）测试（2026-12-02 / doc 2026-12-19）。

覆盖：
  1. 热读切换：不重启进程，改配置后下一次调用立即生效；
  2. 三档默认值：strict 六闸全开 + 两个减半开；loose 全关；
     doc 六闸+减半全开，仅关威科夫/均线两道三步法闸；
  3. 独立开关覆盖：显式写 true/false 时不再跟随档位；
  4. 快照留痕：命令单/回测写入档位与开关（含 three_step_gates）；
  5. 在途单不受影响：切档后旧快照仍按旧档位统计；
  6. 五处同源自检：复盘 / 调度 / 建单 / 回测 / 推演都经同一出口；
  7. doc 档：three_step_gate 关闭威科夫/均线后放行；strict 逐字不变。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.chan import chan_entry_profile as ep


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'ep.db'}")
    from core.models import Base, ChanOrderSheet  # noqa: F401
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    yield Session()
    engine.dispose()


def _cfg(profile: str = "strict", **hold):
    return {"chan": {"entry_profile": profile,
                     "holdings": hold if hold else {}}}


def test_hot_read_switch(monkeypatch):
    """改配置后下一次调用立即生效，不需要重启进程。"""
    from core import config as core_config

    state = {"cfg": _cfg("strict")}
    monkeypatch.setattr(core_config, "load_config", lambda *a, **k: state["cfg"])

    assert ep.profile() == "strict"
    assert ep.switches()["weekly_trend"] is True
    state["cfg"] = _cfg("loose")
    assert ep.profile() == "loose"
    assert ep.switches()["weekly_trend"] is False


def test_invalid_profile_falls_back_to_strict(monkeypatch):
    from core import config as core_config
    monkeypatch.setattr(core_config, "load_config",
                        lambda *a, **k: _cfg("whatever"))
    assert ep.profile() == "strict"
    assert ep.switches()["structure_target_r"] is True


def test_defaults_per_profile(monkeypatch):
    from core import config as core_config
    monkeypatch.setattr(core_config, "load_config",
                        lambda *a, **k: _cfg("strict"))
    strict = ep.switches()
    assert all(strict[k] for k in ep.ENTRY_GATE_KEYS)
    assert all(strict[k] for k in ep.HOLD_SWITCH_KEYS)

    monkeypatch.setattr(core_config, "load_config",
                        lambda *a, **k: _cfg("loose"))
    loose = ep.switches()
    assert not any(loose[k] for k in ep.ENTRY_GATE_KEYS)
    assert not any(loose[k] for k in ep.HOLD_SWITCH_KEYS)


def test_doc_profile_closes_only_three_step_gates(monkeypatch):
    """doc 文档口径：六道入场闸+减半沿用 strict 全开，仅关威科夫/均线两闸。"""
    from core import config as core_config
    monkeypatch.setattr(core_config, "load_config",
                        lambda *a, **k: _cfg("doc"))
    sw = ep.switches()
    assert all(sw[k] for k in ep.ENTRY_GATE_KEYS)       # 六道闸全开（同 strict）
    assert all(sw[k] for k in ep.HOLD_SWITCH_KEYS)      # 减半全开（同 strict）
    assert not any(sw[k] for k in ep.THREE_STEP_KEYS)   # 威科夫/均线闸关闭
    assert ep.profile_label() == "文档口径"
    snap = ep.snapshot()
    assert snap["three_step_gates"] == {"wyckoff_gate": False, "ma_gate": False}
    # 与 strict 的缓存标签必须不同（两闸开关进入位串）
    monkeypatch.setattr(core_config, "load_config",
                        lambda *a, **k: _cfg("strict"))
    assert ep.cache_tag() != snap["cache_tag"]
    strict_sw = ep.switches()
    assert all(strict_sw[k] for k in ep.THREE_STEP_KEYS)  # strict 恒开，逐字不变


def test_explicit_hold_override(monkeypatch):
    """独立开关显式写值时，不再跟随档位默认。"""
    from core import config as core_config
    monkeypatch.setattr(core_config, "load_config",
                        lambda *a, **k: _cfg("loose", time_stop_enabled=True))
    sw = ep.switches()
    assert sw["time_stop"] is True               # 显式覆盖
    assert sw["fake_breakdown_reduce"] is False  # 仍跟随 loose


def test_snapshot_and_cache_tag(monkeypatch):
    from core import config as core_config
    monkeypatch.setattr(core_config, "load_config",
                        lambda *a, **k: _cfg("loose"))
    snap = ep.snapshot()
    assert snap["entry_profile"] == "loose"
    assert snap["entry_gates"]["weekly_trend"] is False
    assert snap["hold_switches"]["time_stop"] is False
    # 切档后缓存标签必须变化，避免命中旧档结论
    monkeypatch.setattr(core_config, "load_config",
                        lambda *a, **k: _cfg("strict"))
    assert ep.cache_tag() != snap["cache_tag"]


def test_engine_gates_mapping(monkeypatch):
    from core import config as core_config
    monkeypatch.setattr(core_config, "load_config",
                        lambda *a, **k: _cfg("loose"))
    assert ep.engine_gates() == {"week": False, "amount": False, "targets": False}
    monkeypatch.setattr(core_config, "load_config",
                        lambda *a, **k: _cfg("strict"))
    assert ep.engine_gates() == {"week": True, "amount": True, "targets": True}


def test_in_flight_keeps_old_profile(monkeypatch, db):
    """切档后：旧快照按旧档位计；新档位单不计；缺档位字段按 strict 计。"""
    from core import config as core_config
    from core.models import ChanOrderSheet

    def _sheet(code, status, profile=None):
        snap = {"entry_profile": profile} if profile else {}
        row = ChanOrderSheet(trade_date=__import__("datetime").date(2026, 11, 20),
                             code=code, name=code, signal_name="二买+LPS",
                             signal_type="OPEN",
                             status=status, snapshot=json.dumps(snap))
        db.add(row)
        db.commit()
        return row

    _sheet("601328", "draft", "strict")
    _sheet("600380", "approved", "loose")
    _sheet("600901", "draft")          # 历史单无档位字段 → strict
    _sheet("600027", "filled", "strict")   # 已成交不提示

    monkeypatch.setattr(core_config, "load_config",
                        lambda *a, **k: _cfg("loose"))
    out = ep.in_flight(db)
    assert out["known"] is True
    assert out["count"] == 2
    assert {x["code"] for x in out["items"]} == {"601328", "600901"}
    assert all(x["entry_profile"] == "strict" for x in out["items"])

    monkeypatch.setattr(core_config, "load_config",
                        lambda *a, **k: _cfg("strict"))
    out2 = ep.in_flight(db)
    assert out2["count"] == 1 and out2["items"][0]["code"] == "600380"


def test_set_profile_rejects_unknown(db):
    with pytest.raises(ValueError):
        ep.set_profile(db, "aggressive", "tester", "bad value")


def test_set_profile_writes_only_that_line(monkeypatch, db, tmp_path):
    """切换只改 chan.entry_profile 一行，保留其它配置与注释；from→to 返回给审计。"""
    from core import config as core_config

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        "chan:\n  # 注释保留\n  entry_profile: strict\n"
        "  caliber_mode: market_first\n", encoding="utf-8")
    monkeypatch.setattr(core_config, "get_config_path", lambda: cfg_path)
    state = {"cfg": _cfg("strict")}
    monkeypatch.setattr(core_config, "load_config", lambda *a, **k: state["cfg"])

    out = ep.set_profile(db, "loose", "tester", "复现 11 月上线版口径")
    assert out["changed"] is True
    assert out["from"] == "strict" and out["to"] == "loose"
    text = cfg_path.read_text(encoding="utf-8")
    assert "entry_profile: loose" in text
    assert "caliber_mode: market_first" in text and "# 注释保留" in text


def test_loose_passes_entry_gates(monkeypatch):
    """同一只票：strict 被周线/成交额/目标位挡下，loose 放行（三步法仍必须过）。"""
    from core import config as core_config
    from core.chan import chan_review_service as review

    row = {"code": "601328", "ma_score": 6, "buy_action": "买入",
           "buy_signal": "二买+LPS", "week_trend_up": False,
           "week_trend_detail": "周线未转多", "amount": 1000.0,
           "r1": 0.9, "r2": 1.2, "target1": 10.0, "target2": 10.5,
           "target_source": "结构位:20日高", "target_invalid_below": None}
    monkeypatch.setattr(review, "wyckoff_window_scores",
                        lambda *a, **k: {"601328": {"score": 3, "detail": {},
                                                    "window_actual": 5,
                                                    "dates": ["2026-11-20"],
                                                    "latest": row}})
    monkeypatch.setattr(review, "_growth_index_close", lambda day: None)
    review._GATE_CACHE.clear()

    monkeypatch.setattr(core_config, "load_config",
                        lambda *a, **k: _cfg("strict"))
    strict = review.three_step_gate("601328", "2026-11-20")
    assert strict["ok"] is False
    assert strict["entry_profile"] == "strict"
    assert "周线" in (strict.get("error") or "")

    monkeypatch.setattr(core_config, "load_config",
                        lambda *a, **k: _cfg("loose"))
    loose = review.three_step_gate("601328", "2026-11-20")
    assert loose["ok"] is True
    assert loose["entry_profile"] == "loose"
    assert set(loose["gates_skipped"]) >= {"weekly_trend", "amount_min",
                                           "structure_target_r", "growth_line"}
    # 目标位与 R 仍然留痕（不因放行而丢数值）
    assert loose["r1"] == 0.9 and loose["target1"] == 10.0


def test_doc_passes_wyckoff_ma_gates(monkeypatch):
    """同一只票威科夫/均线均不达标：strict 被三步法闸拦下，doc 档放行。"""
    from core import config as core_config
    from core.chan import chan_review_service as review

    # 威科夫 0 分、均线 0 分，但其余入场条件全满足（周线↑/成交额/目标位/growth 放行）
    row = {"code": "601328", "ma_score": 0, "buy_action": "买入",
           "buy_signal": "二买+LPS", "week_trend_up": True,
           "week_trend_detail": "", "amount": 2e8,
           "r1": 1.8, "r2": 2.8, "target1": 10.0, "target2": 10.5,
           "target_source": "结构位:20日高", "target_invalid_below": None}
    monkeypatch.setattr(review, "wyckoff_window_scores",
                        lambda *a, **k: {"601328": {"score": 0, "detail": {},
                                                    "window_actual": 5,
                                                    "dates": ["2026-11-20"],
                                                    "latest": row}})
    monkeypatch.setattr(review, "_growth_index_close", lambda day: None)
    review._GATE_CACHE.clear()

    monkeypatch.setattr(core_config, "load_config",
                        lambda *a, **k: _cfg("strict"))
    strict = review.three_step_gate("601328", "2026-11-20")
    assert strict["ok"] is False
    assert "三步法" in (strict.get("error") or "")

    review._GATE_CACHE.clear()
    monkeypatch.setattr(core_config, "load_config",
                        lambda *a, **k: _cfg("doc"))
    doc = review.three_step_gate("601328", "2026-11-20")
    assert doc["ok"] is True
    assert doc["entry_profile"] == "doc"
    assert "wyckoff_gate" in doc["gates_skipped"]
    assert "ma_gate" in doc["gates_skipped"]
    # 分数与阈值照常留痕，不因放行而丢失
    assert doc["wyckoff_score"] == 0 and doc["ma_score"] == 0


def test_five_paths_share_one_exit():
    """口径一致性自检：五处判定都从同一模块取开关，禁止各自读配置。"""
    root = Path(__file__).resolve().parents[3]   # → main/
    files = {
        "复盘出池": root / "core" / "chan" / "chan_review_service.py",
        "14:30决策": root / "core" / "chan" / "chan_scheduler.py",
        "建单": root / "core" / "chan" / "chan_execution_service.py",
        "回测": root / "core" / "chan" / "chan_backtest_service.py",
        "推演": root / "core" / "chan" / "chan_drill_service.py",
    }
    missing = []
    for name, path in files.items():
        text = path.read_text(encoding="utf-8")
        if "chan_entry_profile" not in text:
            missing.append(f"{name}（{path.name}）")
    assert not missing, "以下判定未使用统一口径出口：" + "、".join(missing)
    # vendored 引擎由主进程传参，不得自己读平台配置
    engine = (root / "vendor" / "chan_v12" / "backtest" / "backtest_engine.py")
    text = engine.read_text(encoding="utf-8")
    assert 'cfg.get("entry_gates")' in text
    assert "core.chan.chan_entry_profile" not in text
