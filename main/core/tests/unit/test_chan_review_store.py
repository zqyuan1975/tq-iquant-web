"""缠论复盘结果库回归测试（2026-12-19 阶段 1+2）。

覆盖：指纹稳定性/失效、三档并存、读取命中、重算短路、行级信号落库。
不跑真实子进程、不写仓库文件、不碰生产库（conftest 强制临时库）。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest


DAY = "20261218"
FORMATTED = "2026-12-18"


def _patch_env(monkeypatch, profile="strict", signature="sig-1"):
    """让被测代码与测试断言走同一份稳定配置，避免 monkeypatch build_context 递归。"""
    from core.chan import chan_review_store_service as store
    monkeypatch.setattr(store, "stable_data_signature", lambda: signature)
    monkeypatch.setattr(store, "_load_config_snapshot", lambda: {
        "entry_profile": profile,
        "profile_tag": f"{profile}:1111111111",
        "caliber_mode": "market_first",
        "confirm_mode": "", "wyckoff_window": 5,
    })


def _ctx(profile="strict", mode="replay"):
    from core.chan import chan_review_store_service as store
    return store.build_context(FORMATTED, mode)


def _db():
    from core.db import SessionLocal
    return SessionLocal()


def test_fingerprint_changes_with_profile_and_data(monkeypatch):
    from core.chan import chan_review_store_service as store
    monkeypatch.setattr(store, "stable_data_signature", lambda: "sig-1")
    monkeypatch.setattr(store, "_load_config_snapshot", lambda: {
        "entry_profile": "strict", "profile_tag": "strict:1111111111",
        "caliber_mode": "market_first", "confirm_mode": "", "wyckoff_window": 5,
    })
    a = store.build_context(DAY, "replay")
    monkeypatch.setattr(store, "_load_config_snapshot", lambda: {
        "entry_profile": "doc", "profile_tag": "doc:1100000000",
        "caliber_mode": "market_first", "confirm_mode": "", "wyckoff_window": 5,
    })
    b = store.build_context(DAY, "replay")
    monkeypatch.setattr(store, "stable_data_signature", lambda: "sig-2")
    c = store.build_context(DAY, "replay")
    assert a["fingerprint"] != b["fingerprint"] != c["fingerprint"]
    assert a["fingerprint"] != c["fingerprint"]


def test_three_profiles_coexist(monkeypatch):
    from core.chan import chan_review_store_service as store
    db = _db()
    try:
        for profile in ("strict", "loose", "doc"):
            _patch_env(monkeypatch, profile)
            ctx = _ctx()
            run = store.save_run(db, ctx, report_markdown=f"# {profile} 报告")
            store.save_signal_rows(db, run.id, [
                {"code": "000001", "name": "平安银行", "wyckoff_score": 2,
                 "ma_score": 7, "ma_level": "偏强", "atr_pct": 0.02,
                 "entry_price": 10.5, "stop_loss": 9.8, "buy_action": "买入"},
            ])
        hits = []
        for profile in ("strict", "loose", "doc"):
            _patch_env(monkeypatch, profile)
            hits.append(store.find_run(db, _ctx()))
        assert all(h is not None for h in hits)
        assert len({h.id for h in hits}) == 3
        assert [h.report_markdown for h in hits] == [
            "# strict 报告", "# loose 报告", "# doc 报告"]
    finally:
        db.close()


def test_get_review_prefers_db(monkeypatch, tmp_path):
    from core.chan import chan_review_service as review
    from core.chan import chan_review_store_service as store
    _patch_env(monkeypatch)
    db = _db()
    try:
        store.save_run(db, _ctx(), report_markdown="# 来自库")
    finally:
        db.close()
    monkeypatch.setattr(review, "_reports_dir", lambda: tmp_path)
    result = review.get_review(DAY)
    assert result["source"] == "db"
    assert result["markdown"] == "# 来自库"


def test_get_signals_hit_db_without_subprocess(monkeypatch):
    from core.chan import chan_review_service as review
    from core.chan import chan_review_store_service as store
    from core.chan import chan_engine_runner

    def _boom(*args, **kwargs):
        raise AssertionError("库命中时不应调用子进程")

    monkeypatch.setattr(chan_engine_runner, "run_signals", _boom)
    monkeypatch.setattr(review, "get_codes", lambda: ["000001"])
    monkeypatch.setattr(review, "coverage", lambda: {"mode": "restricted"})
    _patch_env(monkeypatch)
    db = _db()
    try:
        run = store.save_run(db, _ctx(), source="backfill")
        store.save_signal_rows(db, run.id, [
            {"code": "000001", "name": "平安银行", "ma_score": 7, "ma_level": "偏强"},
        ])
    finally:
        db.close()
    result = review.get_signals(DAY)
    assert result["source"] == "db"
    assert result["rows"][0]["code"] == "000001"
    assert result["cached"] is True


def test_rebuild_skips_subprocess_on_fingerprint_hit(monkeypatch):
    from core.chan import chan_review_service as review
    from core.chan import chan_review_store_service as store

    def _boom(*args, **kwargs):
        raise AssertionError("指纹命中时不应重跑 reconcile")

    monkeypatch.setattr(review.subprocess, "run", _boom)
    _patch_env(monkeypatch)
    db = _db()
    try:
        store.save_run(db, _ctx(), report_markdown="# 缓存报告",
                       stdout_tail="上次完成")
    finally:
        db.close()
    result = review.rebuild_review(DAY)
    assert result["status"] == "ok"
    assert result["cached"] is True
    assert result["markdown"] == "# 缓存报告"


def test_get_signals_today_never_hits_store(monkeypatch):
    """实盘当日链路不得命中库（当日 selected 来自全市场筛选，票池会变）。"""
    from core.chan import chan_review_service as review
    from core.chan import chan_engine_runner

    calls = []

    def _run(codes, asof):
        calls.append((tuple(codes), asof))
        return {"rows": [{"code": codes[0], "date": asof}]}

    monkeypatch.setattr(chan_engine_runner, "run_signals", _run)
    monkeypatch.setattr(review, "get_codes", lambda: ["000001"])
    monkeypatch.setattr(review, "coverage", lambda: {"mode": "restricted"})
    monkeypatch.setattr(review, "sh_today", lambda: FORMATTED)
    monkeypatch.setattr(review, "_signals_cache_dir", lambda: Path(__import__("tempfile").mkdtemp()))
    monkeypatch.setattr(review, "_cache_data_signature", lambda: "sig-today")
    review.clear_signals_cache()
    result = review.get_signals(DAY)
    assert result.get("source") != "db"
    assert len(calls) == 1
    review.clear_signals_cache()


def test_rebuild_with_postmarket_never_shortcuts(monkeypatch):
    """盘后调度带 postmarket 时必须真算，报告 09/10 节依赖当次快照。"""
    from core.chan import chan_review_service as review
    from core.chan import chan_review_store_service as store

    ran = []

    def _fake_run(*args, **kwargs):
        ran.append(1)
        class P:
            returncode = 1
            stdout = ""
            stderr = "forced-fail"
        return P()

    monkeypatch.setattr(review.subprocess, "run", _fake_run)
    _patch_env(monkeypatch)
    db = _db()
    try:
        store.save_run(db, _ctx(), report_markdown="# 缓存报告")
    finally:
        db.close()
    result = review.rebuild_review(DAY, postmarket={"ok_so_far": True})
    assert ran, "带 postmarket 不得短路"
    assert result.get("cached") is not True


def test_rebuild_realtime_never_shortcuts(monkeypatch):
    """当日 realtime 重算必须真跑子进程，不得命中库（2026-12-21 P2 回归）。

    报告 09/10 节依赖当次持仓/操作快照，快照不在指纹内；同日重复点「重算该日」
    若命中库会显示过期持仓结论。与 postmarket 一样禁止短路。
    """
    from core.chan import chan_review_service as review
    from core.chan import chan_review_store_service as store

    find_calls = []
    orig_find = store.find_run

    def _spy_find(db, ctx):
        find_calls.append(1)
        return orig_find(db, ctx)

    monkeypatch.setattr(store, "find_run", _spy_find)
    monkeypatch.setattr(review, "sh_today", lambda: FORMATTED)
    monkeypatch.setattr(review, "_realtime_today_enabled", lambda: True)
    ran = []

    def _fake_run(*args, **kwargs):
        ran.append(1)
        class P:
            returncode = 1
            stdout = ""
            stderr = "forced-fail"
        return P()

    monkeypatch.setattr(review.subprocess, "run", _fake_run)
    _patch_env(monkeypatch)
    result = review.rebuild_review(DAY)
    assert not find_calls, "realtime 重算不得查库短路"
    assert ran, "realtime 重算必须真跑子进程"
    assert result.get("cached") is not True


def test_signal_rows_roundtrip_keeps_full_row(monkeypatch):
    from core.chan import chan_review_store_service as store
    db = _db()
    try:
        run = store.save_run(db, _ctx())
        row = {"code": "600519", "name": "贵州茅台", "atr_pct": 0.017,
               "entry_price": 1800.0, "target1": 1900.0, "r1": 2.1,
               "chg_60_pct": -0.5, "demon_flags": ["xx"]}
        store.save_signal_rows(db, run.id, [row])
        loaded = store.load_signal_rows(db, run.id)
        assert loaded[0]["r1"] == 2.1
        assert loaded[0]["demon_flags"] == ["xx"]
        assert loaded[0]["code"] == "600519"
    finally:
        db.close()
