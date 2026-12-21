"""后版口径对照（只读）与命令单妖股/暴雷闸测试。

覆盖：
1. risk_gate：命中妖股判据 → blocked 且带判据/阈值；未命中放行；计算失败 fail-open 但报错；
2. compare：同日两套口径并列 + 差异票三级原因（流动性/风险/无快照）+ 边界说明；
3. rebuild_review 回放边界：当日走实时（不传 --date），历史日期走回放。
"""
from __future__ import annotations

from datetime import datetime

import pytest


def test_risk_gate_blocks_with_judgement_and_thresholds(monkeypatch):
    from core.chan import chan_engine_runner as runner
    from core.chan import chan_caliber_service as caliber

    monkeypatch.delenv("TQ_CHAN_RISK_GATE_DISABLED", raising=False)
    monkeypatch.setattr(runner, "run_risk_check", lambda codes, day, names=None: {
        "kept": [],
        "risk_detail": {"600519": {
            "name": "贵州茅台",
            "判定": "排除:妖股:60日涨幅120%>100%;妖股:MA20乖离35%>30%"}},
        "thresholds": {"妖股判据": {"60日涨幅阈值": 1.0}},
    })
    out = caliber.risk_gate("600519", "2026-11-27")
    assert out["blocked"] is True
    assert any("60日涨幅" in r for r in out["reasons"])
    assert out["thresholds"]["妖股判据"]["60日涨幅阈值"] == 1.0

    # 同 code+day 命中进程内缓存：不再起第二次子进程
    calls = []
    monkeypatch.setattr(runner, "run_risk_check",
                        lambda *a, **k: calls.append(1))
    assert caliber.risk_gate("600519", "2026-11-27")["blocked"] is True
    assert calls == []


def test_risk_gate_passes_and_fails_open_with_error(monkeypatch):
    from core.chan import chan_engine_runner as runner
    from core.chan import chan_caliber_service as caliber

    monkeypatch.delenv("TQ_CHAN_RISK_GATE_DISABLED", raising=False)
    monkeypatch.setattr(runner, "run_risk_check", lambda codes, day, names=None: {
        "kept": ["000001"], "risk_detail": {"000001": {"判定": "通过"}},
        "thresholds": {}})
    out = caliber.risk_gate("000001", "2026-11-28")
    assert out["blocked"] is False and out["ok"] is True

    def _boom(*_a, **_k):
        raise RuntimeError("通道不可用")

    monkeypatch.setattr(runner, "run_risk_check", _boom)
    bad = caliber.risk_gate("000002", "2026-11-28")
    assert bad["blocked"] is False and bad["ok"] is False
    assert "未拦截" in bad["error"]


def test_compare_reports_both_calibers_and_diff_reasons(monkeypatch):
    from core.chan import chan_caliber_service as caliber
    from core.chan import chan_review_service as review
    from core.chan import chan_engine_runner as runner

    monkeypatch.setattr(review, "get_signals", lambda day: {"rows": [
        {"code": "600000", "name": "浦发银行", "buy_action": "买入"},
        {"code": "300750", "name": "宁德时代", "buy_action": "买入"},
        {"code": "601398", "name": "工商银行", "buy_action": "观望"},
    ]})
    monkeypatch.setattr(review, "candidates_of", lambda day, signal_runner=None: {
        "candidates": [{"code": "600000", "wyckoff_score": 3, "ma_score": 6},
                       {"code": "300750", "wyckoff_score": 2, "ma_score": 5}],
        "gate_failed": [{"code": "300750", "wyckoff_score": 1, "ma_score": 4}],
    })
    monkeypatch.setattr(caliber, "screener_rows", lambda: [
        {"sec_code": "600000"}, {"sec_code": "300750"}])
    # 快照日期须等于目标日，否则对照组被视为「无数据」（见下一个用例）
    monkeypatch.setattr(caliber, "_screener_meta",
                        lambda: {"saved_at": "2026-11-27T15:05:00"})
    monkeypatch.setattr(runner, "run_caliber_screen",
                        lambda codes, rows, day, names=None: {
                            "liquidity_kept": ["600000"],
                            "tracks": {"600000": "高换手"},
                            "liquidity_failed": {"300750": {
                                "stage": "liquidity",
                                "reason": "总市值 900.0亿 < 1500亿",
                                "amount_source": "K线20日均"}},
                            "risk_kept": ["600000"], "risk_detail": {},
                            "no_snapshot": [],
                            "market_liquidity": {"dynamic_amt_min": 20e8},
                            "thresholds": {"换手率区间": [2.0, 15.0]}})

    out = caliber.compare("2026-11-27")
    assert out["vendor_available"] is True and out["diff_available"] is True
    assert out["counts"]["buy"] == 2                       # 只看「买入」，观望票不参与
    assert [x["code"] for x in out["cache_candidates"]] == ["600000", "300750"]
    assert [x["code"] for x in out["vendor_candidates"]] == ["600000"]
    diff = out["diff"]["cache_only"]
    assert len(diff) == 1 and diff[0]["code"] == "300750"
    assert diff[0]["stage"] == "liquidity" and "市值" in diff[0]["reason"]
    # 边界必须随接口一起披露
    assert "暴雷判据目前只有行情形态代理" in out["note"]


def test_compare_marks_no_snapshot_without_inference(monkeypatch):
    from core.chan import chan_caliber_service as caliber
    from core.chan import chan_review_service as review
    from core.chan import chan_engine_runner as runner

    monkeypatch.setattr(review, "get_signals", lambda day: {"rows": [
        {"code": "002050", "buy_action": "买入"}]})
    monkeypatch.setattr(review, "candidates_of",
                        lambda day, signal_runner=None: {"candidates": [{"code": "002050"}],
                                                         "gate_failed": []})
    # 快照存在且是目标日的，但缺 002050 这一行 → 如实标 no_snapshot（不做推断）
    monkeypatch.setattr(caliber, "screener_rows", lambda: [{"sec_code": "600000"}])
    monkeypatch.setattr(caliber, "_screener_meta",
                        lambda: {"saved_at": "2026-11-27T15:05:00"})
    monkeypatch.setattr(runner, "run_caliber_screen",
                        lambda codes, rows, day, names=None: {
                            "liquidity_kept": [], "tracks": {},
                            "liquidity_failed": {}, "risk_kept": [],
                            "risk_detail": {}, "no_snapshot": ["002050"],
                            "market_liquidity": {}, "thresholds": {}})

    out = caliber.compare("2026-11-27")
    item = out["diff"]["cache_only"][0]
    assert item["stage"] == "no_snapshot" and "未参与" in item["reason"]
    assert "无选股池快照" in out["note"]


def test_compare_empty_snapshot_is_unavailable_not_zero_diff(monkeypatch):
    """空集是「没数据」而不是「没差异」：不得跑对照闸、不得出 0 差异结论。"""
    from core.chan import chan_caliber_service as caliber
    from core.chan import chan_review_service as review
    from core.chan import chan_engine_runner as runner

    monkeypatch.setattr(review, "get_signals", lambda day: {"rows": [
        {"code": "002050", "buy_action": "买入"}]})
    monkeypatch.setattr(review, "candidates_of",
                        lambda day, signal_runner=None: {"candidates": [{"code": "002050"}],
                                                         "gate_failed": []})
    monkeypatch.setattr(caliber, "screener_rows", lambda: [])
    called = []
    monkeypatch.setattr(runner, "run_caliber_screen", lambda *a, **k: called.append(1))

    out = caliber.compare("2026-11-27")
    assert out["vendor_available"] is False
    assert out["diff_available"] is False
    assert "对照组无数据" in out["note"] and "空集不等于无差异" in out["note"]
    assert out["counts"]["vendor_candidates"] is None
    assert out["counts"]["diff_vendor_only"] is None
    assert out["diff"] == {"cache_only": [], "vendor_only": [], "vendor_dropped": []}
    assert called == []          # 快照不可用时不空跑对照闸


def test_compare_stale_snapshot_is_unavailable(monkeypatch):
    """历史日期取不到当时的快照（只剩最近一次）→ 明确不可用，不冒充差异。"""
    from core.chan import chan_caliber_service as caliber
    from core.chan import chan_review_service as review

    monkeypatch.setattr(review, "get_signals", lambda day: {"rows": []})
    monkeypatch.setattr(review, "candidates_of",
                        lambda day, signal_runner=None: {"candidates": [], "gate_failed": []})
    monkeypatch.setattr(caliber, "screener_rows", lambda: [{"sec_code": "600000"}])
    monkeypatch.setattr(caliber, "_screener_meta",
                        lambda: {"saved_at": "2026-12-02T15:16:28"})

    out = caliber.compare("2026-11-27")
    assert out["vendor_available"] is False
    assert "2026-12-02" in out["vendor_unavailable_reason"]
    assert "2026-11-27" in out["vendor_unavailable_reason"]
    assert out["diff_available"] is False
    assert out["counts"]["liquidity_kept"] is None


def _wait_job(caliber, job_id: str, timeout: float = 5.0):
    import time as _t
    deadline = _t.time() + timeout
    while _t.time() < deadline:
        st = caliber.job_status(job_id)
        if st and st["status"] in ("done", "failed"):
            return st
        _t.sleep(0.02)
    raise AssertionError("对照任务未在超时内结束")


def test_submit_compare_dedupes_same_day(monkeypatch):
    """同日期并发点击只触发一次计算：第二个提交复用同一任务。"""
    import threading

    from core.chan import chan_caliber_service as caliber

    started, release = threading.Event(), threading.Event()
    calls = []

    def fake_compare(day, progress=None):
        calls.append(day)
        if progress:
            progress("signals", "计算全量信号")
        started.set()
        release.wait(5)
        return {"day": day, "error": None, "counts": {"buy": 1}}

    monkeypatch.setattr(caliber, "_read_result", lambda day: None)
    monkeypatch.setattr(caliber, "_write_result", lambda day, payload: None)
    monkeypatch.setattr(caliber, "compare", fake_compare)

    with caliber._CALIBER_JOBS_LOCK:
        caliber._CALIBER_JOBS.clear()
    first = caliber.submit_compare("2026-11-27")
    assert first["status"] in ("queued", "running")
    assert started.wait(3)
    second = caliber.submit_compare("2026-11-27")
    assert second["job_id"] == first["job_id"] and second["reused"] is True
    assert calls == ["2026-11-27"]
    release.set()
    done = _wait_job(caliber, first["job_id"])
    assert done["status"] == "done"
    assert done["result"]["counts"]["buy"] == 1


def test_submit_compare_hits_result_cache(monkeypatch):
    """已有当日结果缓存：提交即完成，不重复跑全量信号。"""
    from core.chan import chan_caliber_service as caliber

    calls = []
    monkeypatch.setattr(caliber, "_read_result",
                        lambda day: {"day": day, "error": None, "counts": {"buy": 2}})
    monkeypatch.setattr(caliber, "compare", lambda *a, **k: calls.append(1))

    with caliber._CALIBER_JOBS_LOCK:
        caliber._CALIBER_JOBS.clear()
    out = caliber.submit_compare("2026-11-27")
    assert out["status"] == "done" and out["cached"] is True
    assert out["result"]["counts"]["buy"] == 2
    assert calls == []


def test_submit_compare_failure_reports_reason(monkeypatch):
    """计算失败落到任务状态（failed + 原因），页面可据此给重试入口。"""
    from core.chan import chan_caliber_service as caliber

    monkeypatch.setattr(caliber, "_read_result", lambda day: None)
    monkeypatch.setattr(caliber, "_write_result", lambda day, payload: None)
    monkeypatch.setattr(caliber, "compare",
                        lambda day, progress=None: {"day": day,
                                                    "error": "候选计算失败：boom"})
    with caliber._CALIBER_JOBS_LOCK:
        caliber._CALIBER_JOBS.clear()
    out = caliber.submit_compare("2026-11-28")
    st = _wait_job(caliber, out["job_id"])
    assert st["status"] == "failed" and "boom" in st["error"]


def test_rebuild_review_realtime_today_vs_history(monkeypatch):
    from core.chan import chan_review_service as review

    captured = {}

    class _Proc:
        returncode = 0
        stdout = "ok"

    def _run(cmd, **kw):
        captured["cmd"] = cmd
        return _Proc()

    monkeypatch.setattr(review.subprocess, "run", _run)
    monkeypatch.setattr(review, "_realtime_today_enabled", lambda: True)
    monkeypatch.setattr(review, "get_review", lambda day: {"markdown": "m"})
    from core.chan import chan_report_judge_service as judge
    monkeypatch.setattr(judge, "build_and_write", lambda db, day, **kw: {"ok": True})

    today = datetime.now().strftime("%Y%m%d")
    out = review.rebuild_review(today)
    assert out["mode"] == "realtime"
    assert "--date" not in captured["cmd"]

    captured.clear()
    out2 = review.rebuild_review("2026-11-27")
    assert out2["mode"] == "replay"
    assert "--date" in captured["cmd"]


def test_rebuild_review_switch_off_forces_replay(monkeypatch):
    from core.chan import chan_review_service as review

    captured = {}

    class _Proc:
        returncode = 0
        stdout = "ok"

    def _run(cmd, **kw):
        captured["cmd"] = cmd
        return _Proc()

    monkeypatch.setattr(review.subprocess, "run", _run)
    monkeypatch.setattr(review, "_realtime_today_enabled", lambda: False)
    monkeypatch.setattr(review, "get_review", lambda day: {"markdown": "m"})
    from core.chan import chan_report_judge_service as judge
    monkeypatch.setattr(judge, "build_and_write", lambda db, day, **kw: {"ok": True})

    out = review.rebuild_review(datetime.now().strftime("%Y%m%d"))
    assert out["mode"] == "replay" and "--date" in captured["cmd"]


def test_get_review_reports_mode(monkeypatch, tmp_path):
    from core.chan import chan_review_service as review
    from core.chan import chan_review_store_service as store

    # 该用例验证「从归档 md 文本判定 mode」，不测库命中。测试库是进程级单文件，
    # 前序用例写入的 2026-11-27 run 会让库优先读命中、mode 变 replay（2026-12-21 P1）。
    monkeypatch.setattr(store, "find_run", lambda *a, **k: None)
    monkeypatch.setattr(store, "latest_run", lambda *a, **k: None)
    monkeypatch.setattr(review, "_reports_dir", lambda: tmp_path)
    (tmp_path / "report_20261127.md").write_text("# 报告\n", encoding="utf-8")
    assert review.get_review("20261127")["mode"] == "realtime"

    (tmp_path / "report_20261128.md").write_text(
        "> 🔍 **历史回放**：数据截止 2026-11-28\n", encoding="utf-8")
    assert review.get_review("20261128")["mode"] == "replay"
