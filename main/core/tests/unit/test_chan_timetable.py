"""缠论说明书 1.02 时间表：盘前体检 / 每小时量能K线 / 盘后复盘。

全部依赖注入或 monkeypatch：不碰真实 TQ、不跑真实 reconcile、不写仓库文件。
"""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    from core.chan import chan_timetable_service as svc

    monkeypatch.setattr(svc, "_out_dir", lambda: Path(tmp_path) / "timetable")
    svc.state.update({
        "day": None, "premarket": None, "hourly": [], "postmarket": None,
        "postmarket_attempts": [], "postmarket_running": False,
        "core_codes": [], "missed": [], "errors": [], "last_loop": None,
    })
    yield
    svc.state.update({
        "day": None, "premarket": None, "hourly": [], "postmarket": None,
        "postmarket_attempts": [], "postmarket_running": False,
        "core_codes": [], "missed": [], "errors": [],
    })


def _row(code="000333", buy="买入", wy=3, ma=6):
    return {"code": code, "name": "美的集团", "buy_action": buy,
            "buy_signal": "类二买+SOS", "close": 92.99, "entry_price": 92.99,
            "stop_loss": 88.06, "wyckoff_score": wy, "ma_score": ma,
            "date": "2026-11-27"}


def test_settings_normalizes_slots(monkeypatch):
    from core.chan import chan_timetable_service as svc

    monkeypatch.setattr(svc, "_chan_cfg", lambda: {"timetable": {
        "premarket_at": "9:15", "hourly_watch": ["10:30", "9:45", 555],
        "postmarket_at": 915,
    }})
    cfg = svc.settings()
    assert cfg["premarket_at"] == "09:15"
    assert cfg["hourly_watch"] == ["09:15", "09:45", "10:30"]
    assert cfg["postmarket_at"] == "15:15"


def test_split_core_requires_all_three_steps():
    from core.chan.chan_timetable_service import split_core

    core, backup = split_core([
        _row("000333", wy=3, ma=6),
        _row("000063", wy=1, ma=6),
        _row("000538", wy=2, ma=3),
        _row("600011", buy="观望", wy=4, ma=8),
    ])
    assert [c["code"] for c in core] == ["000333"]
    assert [c["code"] for c in backup] == ["000063", "000538"]


def test_load_events_filters_core_and_pit(monkeypatch, tmp_path):
    from core.chan import chan_timetable_service as svc
    from core.chan import adapter

    vendor = tmp_path / "vendor"
    (vendor / "state").mkdir(parents=True)
    (vendor / "state" / "event_flags.json").write_text(json.dumps({
        "000333": [{"type": "业绩预亏", "announce_date": "2026-11-29",
                    "source": "f10", "detail": "x"}],
        "600011": [{"type": "立案调查", "announce_date": "2026-11-30",
                    "source": "notice", "detail": "y"}],
        "_说明": "非代码键忽略",
    }, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(adapter, "vendor_path", lambda: str(vendor))

    out = svc.load_events(["000333"], "2026-11-30")
    assert out["count"] == 1 and out["events"][0]["code"] == "000333"
    # PIT：公告日 11-30 晚于 asof 11-29 → 不得提前出现
    assert svc.load_events(["600011"], "2026-11-29")["count"] == 0
    # 核心池为空 → 不把全表事件当隔夜消息
    empty = svc.load_events([], "2026-11-30")
    assert empty["count"] == 0 and "核心池为空" in empty["note"]


def test_premarket_collects_market_events_structure(monkeypatch):
    from core.chan import chan_timetable_service as svc
    from core.chan import chan_engine_runner

    monkeypatch.setattr(svc, "market_risk", lambda asof=None: {
        "ok": True, "asof": "2026-11-27", "close": 3606.49, "change_pct": 0.04,
        "state": "强势", "position_cap": 0.3, "risk_flags": [], "systemic_risk": False})
    monkeypatch.setattr(svc, "_signals", lambda day: {"rows": [_row()],
                                                      "coverage": {"mode": "restricted"}})
    monkeypatch.setattr(svc, "load_events", lambda codes, asof: {
        "ok": True, "count": 0, "events": [], "note": "无事件"})
    monkeypatch.setattr(chan_engine_runner, "run_intraday",
                        lambda codes, include_forming=False, expected_bar=None,
                        confirm_mode=None: {
        "rows": [{"code": "000333", "entry_ok": False,
                  "detail": "30分MACD未金叉"}]})

    out = svc.premarket(now=datetime(2026, 11, 30, 9, 16))
    assert out["ok"] is True
    assert [c["code"] for c in out["core_pool"]] == ["000333"]
    assert out["structure"]["rows"][0]["entry_ok"] is False
    assert svc.state["core_codes"] == ["000333"]
    saved = Path(svc._out_dir()) / "premarket_2026-11-30.json"
    assert json.loads(saved.read_text(encoding="utf-8"))["core_pool"][0]["code"] == "000333"


def test_hourly_reads_last_closed_bar_and_volume_ratio(monkeypatch, tmp_path):
    from core.chan import chan_timetable_service as svc

    cache = tmp_path / "cache"
    cache.mkdir()
    rows = [
        {"date": "2026-11-30", "second": "100000", "open": 10.0, "close": 10.1,
         "high": 10.2, "low": 9.9, "volume": 100},
        {"date": "2026-11-30", "second": "103000", "open": 10.1, "close": 10.2,
         "high": 10.3, "low": 10.0, "volume": 100},
        {"date": "2026-11-30", "second": "110000", "open": 10.2, "close": 10.4,
         "high": 10.5, "low": 10.1, "volume": 300},
    ]
    (cache / "A_000333_min30.json").write_text(
        json.dumps({"rows": rows}), encoding="utf-8")
    monkeypatch.setattr(svc, "_cache_dir", lambda: cache)
    svc.state["day"] = "2026-11-30"
    svc.state["core_codes"] = ["000333"]

    out = svc.hourly(now=datetime(2026, 11, 30, 11, 0), boundary="11:00")
    row = out["rows"][0]
    assert row["status"] == "ok" and row["data_src"] == "cache"
    assert row["bar"] == "110000" and row["vol_ratio"] == 3.0
    assert row["volume_state"] == "放量" and row["bar_direction"] == "阳"
    assert out["summary"]["n_checked"] == 1


def test_hourly_missing_today_bar_is_explicit(monkeypatch, tmp_path):
    """当日 30 分钟根缺失必须显式标 no_today_bar（不静默、不拿旧根顶替）。"""
    from core.chan import chan_timetable_service as svc
    from core.services import minute_download as md

    class _EmptyStore:
        """桩分钟库：恒返回空——不读真实 store_path，用例与运行日/环境无关。"""

        def __init__(self, *args, **kwargs):
            pass

        def bars_between(self, *args, **kwargs):
            return []

    monkeypatch.setattr(md, "MinuteStore", _EmptyStore)
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setattr(svc, "_cache_dir", lambda: cache)
    monkeypatch.setattr(svc, "_signals", lambda day: {"rows": [_row()]})
    svc.state["core_codes"] = ["000333"]

    out = svc.hourly(now=datetime(2026, 11, 30, 10, 30), boundary="10:30")
    assert out["rows"][0]["status"] == "no_today_bar"
    assert out["summary"]["n_checked"] == 0 and out["summary"]["n_missing"] == 1


def _db_factory(tmp_path):
    engine = create_engine(f"sqlite:///{Path(tmp_path) / 'tt.db'}")
    from core.models import Base, ChanOrderSheet  # noqa: F401
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine), engine


def test_postmarket_data_not_ready_skips_rebuild(monkeypatch):
    from core.chan import chan_timetable_service as svc
    from core.chan import chan_data_service, chan_review_service

    monkeypatch.setattr(svc, "settings", lambda: {
        **svc.DEFAULT_SETTINGS, "enabled": True,
        "postmarket_refresh": True, "postmarket_rebuild": True})
    monkeypatch.setattr(chan_data_service, "health", lambda: {
        "target_date": "2026-11-27", "expected_date": "2026-11-30"})
    monkeypatch.setattr(chan_data_service, "refresh", lambda count=15: {
        "ok": False, "message": "TQ 通道闸拒绝", "reason_code": "gate_blocked"})
    called = {"n": 0}

    def _rebuild(day):
        called["n"] += 1
        return {"status": "ok"}

    monkeypatch.setattr(chan_review_service, "rebuild_review", _rebuild)

    out = svc.postmarket(now=datetime(2026, 11, 30, 15, 16))
    assert out["ok"] is False and out["data_ready"] is False
    assert "未落定" in out["skipped"]
    assert called["n"] == 0


def test_postmarket_rejects_intraday_snapshot_day_bar(monkeypatch):
    """末行日期对得上但当日行是盘中快照（settled=False）→ 不得算复盘、显式告警。

    2026-11-30 实证：缓存当日行 saved_at=10:01、close 13.43（真实收盘 13.55），
    旧逻辑只看 target_date 就判定 data_ready，复盘/评分全用 10:00 的价。
    """
    from core.chan import chan_timetable_service as svc
    from core.chan import chan_data_service, chan_review_service

    monkeypatch.setattr(svc, "settings", lambda: {
        **svc.DEFAULT_SETTINGS, "enabled": True,
        "postmarket_refresh": True, "postmarket_rebuild": True})
    monkeypatch.setattr(chan_data_service, "refresh", lambda count=15: {
        "ok": True, "message": "完成 219/219", "reason_code": None})
    monkeypatch.setattr(chan_data_service, "health", lambda: {
        "target_date": "2026-11-30", "expected_date": "2026-11-30",
        "settled": False, "unsettled_files": 219})
    called = {"n": 0}

    def _rebuild(day):
        called["n"] += 1
        return {"status": "ok"}

    monkeypatch.setattr(chan_review_service, "rebuild_review", _rebuild)

    out = svc.postmarket(now=datetime(2026, 11, 30, 15, 16))
    assert out["ok"] is False
    assert out["data_ready"] is False and out["data_settled"] is False
    assert called["n"] == 0
    assert any("未按收盘落定" in e for e in out["errors"]), out["errors"]


def test_postmarket_records_operations_and_three_step(monkeypatch, tmp_path):
    from core.chan import chan_timetable_service as svc
    from core.chan import chan_data_service, chan_holdings_service, chan_review_service
    import core.db as core_db

    factory, engine = _db_factory(tmp_path)
    monkeypatch.setattr(core_db, "SessionLocal", factory)
    from core.models import ChanOrderSheet

    db = factory()
    db.add(ChanOrderSheet(
        trade_date=date(2026, 11, 30), code="000333", name="美的集团",
        signal_name="CHAN_B2", signal_type="OPEN", status="filled",
        filled_qty=500, filled_price=92.99))
    db.commit()
    db.close()

    monkeypatch.setattr(svc, "settings", lambda: {
        **svc.DEFAULT_SETTINGS, "enabled": True,
        "postmarket_refresh": False, "postmarket_rebuild": True})
    monkeypatch.setattr(chan_data_service, "health", lambda: {
        "target_date": "2026-11-30", "expected_date": "2026-11-30"})
    monkeypatch.setattr(chan_review_service, "rebuild_review",
                        lambda day, postmarket=None: {"date": day, "status": "ok"})
    monkeypatch.setattr(chan_holdings_service, "evaluate",
                        lambda db, asof=None: {"asof": asof, "rows": [{"code": "000333",
                                                                     "signal": "持有"}]})
    monkeypatch.setattr(svc, "_signals", lambda day: {"rows": [_row()]})

    out = svc.postmarket(now=datetime(2026, 11, 30, 15, 16))
    assert out["ok"] is True
    assert out["operations"]["count"] == 1
    assert out["operations"]["by_status"] == {"filled": 1}
    assert out["holdings"]["rows"][0]["signal"] == "持有"
    assert out["three_step"]["core_pool"][0]["code"] == "000333"
    assert svc.state["core_codes"] == ["000333"]
    engine.dispose()


def test_task_status_windows():
    from core.chan import chan_timetable_service as svc

    cfg = dict(svc.DEFAULT_SETTINGS)
    tasks = svc._task_status(datetime(2026, 11, 30, 9, 20), cfg)
    by_key = {t["key"]: t for t in tasks}
    assert by_key["premarket"]["status"] == "due"
    assert by_key["hourly:10:30"]["status"] == "pending"
    assert by_key["postmarket"]["status"] == "pending"

    svc.state["premarket"] = {"ok": True}
    svc.state["hourly"] = [{"boundary": "10:30"}]
    tasks = svc._task_status(datetime(2026, 11, 30, 12, 0), cfg)
    by_key = {t["key"]: t for t in tasks}
    assert by_key["premarket"]["status"] == "done"
    assert by_key["hourly:10:30"]["status"] == "done"
    assert by_key["hourly:11:30"]["status"] == "missed"
    assert by_key["hourly:13:30"]["status"] == "pending"
    assert by_key["postmarket"]["status"] == "pending"


def test_postmarket_retry_slot_only_after_first_failure():
    from core.chan import chan_timetable_service as svc

    cfg = dict(svc.DEFAULT_SETTINGS)
    assert svc._should_run_postmarket(datetime(2026, 11, 30, 15, 16), cfg) is True
    svc.state["postmarket_attempts"] = ["15:15"]
    assert svc._should_run_postmarket(datetime(2026, 11, 30, 15, 20), cfg) is False
    assert svc._should_run_postmarket(datetime(2026, 11, 30, 15, 28), cfg) is True
    svc.state["postmarket"] = {"ok": True}
    assert svc._should_run_postmarket(datetime(2026, 11, 30, 15, 29), cfg) is False
