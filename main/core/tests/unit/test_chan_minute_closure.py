"""缠论投研 1m 缺口闭环 + 条件选股宽库闭环的单元测试。

覆盖本轮修复的四条不闭环：
- 扩面 ``pull_minutes`` 截断不再静默（返回 truncated/cap 并告警）；
- 扩面对面只补「最新 10 根」→ 现在显式做标签级回补，并把缺口写进
  ``minute_label_gaps``（盘中不写、收盘后/历史日才写，避免误报）；
- ``backfill_minutes`` 把扩面结果（含截断）原样透传给页面/调度；
- 条件选股宽库陈旧/待重算/字段整列为空进入 data-status 与自检口径。

全部离线：不连主站、不碰真实业务库。
"""
from datetime import date, datetime

import pytest

from core.chan import chan_data_service as cds
from core.chan import chan_universe_service as cus
from core.engine.live.minute_labels import canonical_labels
from core.services import minute_download as minute_download_pkg
from core.services.minute_download import protocol
from core.services.minute_download import downloader as md
from core.services.minute_download.hosts import HostPool
from core.services.minute_download.store import MinuteStore

DAY = date(2026, 11, 20)  # 周五


# ---------------------------------------------------------------------------
# 扩面：截断可见 + 标签级回补
# ---------------------------------------------------------------------------

class _FakePullService:
    """替身下载器：记录 codes_provider 与 backfill_on_demand 入参。"""

    instances = []

    def __init__(self, codes_provider=None, section=None):
        self.codes_provider = codes_provider
        self.stopped = False
        self.backfill_calls = []
        _FakePullService.instances.append(self)

    def run_once(self):
        return {"codes": 2, "bars": 20, "failures": 0, "mode": "intraday"}

    def backfill_on_demand(self, codes, days, **kwargs):
        self.backfill_calls.append((list(codes), list(days)))
        return {"codes": len(codes), "repaired": 5, "still_missing": 1,
                "failures": 0, "requests": 3}

    def stop(self, timeout=2.0):
        self.stopped = True


@pytest.fixture
def fake_pull(monkeypatch):
    _FakePullService.instances.clear()
    monkeypatch.setattr(
        minute_download_pkg, "build_service",
        lambda codes_provider=None, section=None: _FakePullService(
            codes_provider=codes_provider, section=section))
    return _FakePullService


def test_pull_minutes_reports_cap_truncation(fake_pull, monkeypatch, caplog):
    monkeypatch.setattr(cds, "_now_shanghai", lambda: datetime(2026, 11, 20, 15, 30))
    with caplog.at_level("WARNING", logger="core.chan.data"):
        res = cds.pull_minutes(["600000", "600001", "600002"], day="2026-11-20",
                               cap=2, section={})

    assert res["ok"] is True
    assert res["requested"] == 2          # 实际下发的标的数
    assert res["truncated"] == 1          # 被截掉的标的数不再静默
    assert res["cap"] == 2
    assert any("截断" in record.message for record in caplog.records)
    service = fake_pull.instances[-1]
    assert service.codes_provider() == ["600000", "600001"]
    assert service.stopped is True


def test_pull_minutes_runs_label_backfill_after_close(fake_pull, monkeypatch):
    monkeypatch.setattr(cds, "_now_shanghai", lambda: datetime(2026, 11, 20, 15, 30))
    res = cds.pull_minutes(["600000"], day="2026-11-20", section={})

    label = res["label_backfill"]
    assert label["ok"] is True
    assert label["repaired"] == 5 and label["still_missing"] == 1
    service = fake_pull.instances[-1]
    assert service.backfill_calls == [(["600000"], [DAY])]


def test_pull_minutes_skips_label_backfill_on_non_trading_day(fake_pull, monkeypatch):
    # 2026-11-21 是周六：当日没有闭合标签，不该对着 240 个标签空转取数
    monkeypatch.setattr(cds, "_now_shanghai", lambda: datetime(2026, 11, 21, 10, 0))
    res = cds.pull_minutes(["600000"], day="2026-11-21", section={})

    assert res["label_backfill"] == {"ok": False, "reason": "not_trading_day"}
    assert fake_pull.instances[-1].backfill_calls == []


def test_pull_minutes_backfills_historical_day_outside_window(fake_pull, monkeypatch):
    # 周一 08:00 补上周五：历史日恒可补，不受「交易窗口 09:15–15:05」限制
    monkeypatch.setattr(cds, "_now_shanghai", lambda: datetime(2026, 11, 23, 8, 0))
    res = cds.pull_minutes(["600000"], day="2026-11-20", section={})

    assert res["label_backfill"]["ok"] is True
    assert fake_pull.instances[-1].backfill_calls == [(["600000"], [DAY])]


def test_label_backfill_allowed_rules():
    friday = DAY
    assert cds._label_backfill_allowed(friday, datetime(2026, 11, 20, 9, 20)) is False
    assert cds._label_backfill_allowed(friday, datetime(2026, 11, 20, 9, 31)) is True
    assert cds._label_backfill_allowed(friday, datetime(2026, 11, 21, 10, 0)) is True
    assert cds._label_backfill_allowed(
        date(2026, 11, 21), datetime(2026, 11, 21, 10, 0)) is False


def test_backfill_minutes_passes_minute_pull_through(monkeypatch):
    monkeypatch.setattr(cus, "minute_state",
                        lambda code, day=None: {"ready": True, "bars": 8,
                                                "day_bars": 8})
    monkeypatch.setattr(cds, "pull_minutes",
                        lambda codes, day=None: {"ok": True, "requested": 2,
                                                 "truncated": 3, "cap": 2})
    res = cus.backfill_minutes(day="2026-11-20", codes=["600000", "600001"],
                               retries=0)

    assert res["ok"] is True
    assert res["minute_pull"]["truncated"] == 3
    assert res["minute_pull"]["cap"] == 2


# ---------------------------------------------------------------------------
# 标签级回补只在收盘后写缺口台账
# ---------------------------------------------------------------------------

def _bar(hh, mm, close=10.0, volume=100, day=DAY):
    return {
        "stime": "%s%02d%02d00" % (day.strftime("%Y%m%d"), hh, mm),
        "open": close, "high": close, "low": close, "close": close,
        "volume": volume, "amount": 1000.0,
    }


def _canonical_records(day=DAY):
    out = []
    for moment in canonical_labels(day):
        out.append(protocol.BarRecord(
            day=day, minute=moment, open=10.0, high=10.0, low=10.0,
            close=10.0, amount=0.0, volume=10))
    return out


def _service(tmp_path, store, request_fn, now):
    return md.MinuteDownloadService(
        store=store,
        config=md.DownloadConfig(max_req_per_second=0),
        host_pool=HostPool([("127.0.0.1", 7709)]),
        codes_provider=lambda: ["600000"],
        ledger_db_path=tmp_path / "ledger.sqlite3",
        request_fn=request_fn,
        clock=lambda: now,
    )


def test_backfill_day_labels_keeps_ledger_untouched_intraday(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    store.upsert_bars("600000", "1m", [_bar(9, 31)])
    svc = _service(tmp_path, store, lambda *a: _canonical_records(),
                   now=datetime(2026, 11, 20, 10, 3, 20))
    rows, _flagged = svc.scan_label_gaps(DAY, ["600000"])
    store.upsert_label_gaps(rows)

    result = svc._backfill_day_labels("600000", DAY)

    assert result["repaired"] == 239
    # 盘中补完数据不改台账：否则「14:15 补到 15:00 之间」会被当成真缺口留存
    assert len(store.label_gaps(trade_date=DAY.isoformat())) == 1


def test_backfill_day_labels_clears_ledger_after_close(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    store.upsert_bars("600000", "1m", [_bar(9, 31)])
    svc = _service(tmp_path, store, lambda *a: _canonical_records(),
                   now=datetime(2026, 11, 20, 15, 30))
    rows, _flagged = svc.scan_label_gaps(DAY, ["600000"])
    store.upsert_label_gaps(rows)
    assert len(store.label_gaps(trade_date=DAY.isoformat())) == 1

    result = svc._backfill_day_labels("600000", DAY)

    assert result["repaired"] == 239
    assert store.label_gaps(trade_date=DAY.isoformat()) == []


# ---------------------------------------------------------------------------
# 条件选股宽库：字段级完整性 / 陈旧
# ---------------------------------------------------------------------------

def test_column_null_rates_flags_empty_column(db_session):
    from core.models.selection import SelectionWarehouseStock
    from core.services.selection_run_service import column_null_rates

    db_session.add_all([
        SelectionWarehouseStock(code="600000", name="浦发银行",
                                sector_name="银行", close=10.0,
                                volatility_pct=None),
        SelectionWarehouseStock(code="600001", name="邯郸钢铁",
                                sector_name="钢铁", close=9.0,
                                volatility_pct=None),
    ])
    db_session.commit()

    rates = column_null_rates(db_session, 2)

    assert rates["volatility_pct"] == {"null": 2, "rate": 1.0}
    assert rates["name"] == {"null": 0, "rate": 0.0}


def test_warehouse_status_flags_stale_and_null_rates(db_session):
    from datetime import date as _date

    from core.models.selection import (
        SelectionWarehouseMeta, SelectionWarehouseStock,
    )
    from core.services.selection_run_service import (
        WAREHOUSE_STALE_DAYS, warehouse_status,
    )

    db_session.add(SelectionWarehouseMeta(
        id=1, as_of=_date.today(), source_path="x.duckdb",
        stock_count=2, fin_count=0, dividend_count=0,
        counts_json='{"fin_max_tag": "20260930", "needs_recalc": true}'))
    db_session.add_all([
        SelectionWarehouseStock(code="600000", name="A", sector_name=None,
                                close=10.0),
        SelectionWarehouseStock(code="600001", name="B", sector_name=None,
                                close=9.0),
    ])
    db_session.commit()

    status = warehouse_status(db_session)

    assert status["ready"] is True
    assert status["stale_risk"] is False
    assert status["needs_recalc"] is True
    assert status["fin_max_tag"] == "20260930"
    assert status["stale_threshold_days"] == WAREHOUSE_STALE_DAYS
    assert status["column_null_rates"]["sector_name"]["rate"] == 1.0
