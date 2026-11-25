# -*- coding: utf-8 -*-
"""1m 标签约定 / 午休折叠 / 缺口审计 / 缺根台账（高保真口径用例）。

背景（实测 2026-11-20 / 11-23 / 11-24，4 只 × 3 日）：

- 常规日：240 = 早盘 120（09:31..11:30）+ 午盘 120（13:01..15:00），11:30 真实；
- 2026-11-24 `.lc1`：240 = 早盘 **119**（09:31..11:29）+ 午盘 **121**（13:00..15:00），
  13:00 承载 11:29–11:30；
- 同日 TQ 1m：239 = 119 + 120，11:30 真缺（未落到 13:00）；
- 同日自有库：241 = 120 + 121，11:30 与 13:00 是同一根的孪生。

这些用例锁住「不得按上午 120 + 下午 120 对称假设」「13:00 不丢根、不复制」
「真缺要报缺口」「台账记录源级可解释缺口」四条口径。
"""
from datetime import date, datetime

from core.engine.live.minute_labels import (
    BRIDGE_INTERVAL, DAILY_BAR_TOTAL, audit_day, canonical_labels,
    fold_lunch_labels,
)
from core.services.minute_download.downloader import (
    DownloadConfig, MinuteDownloadService,
)
from core.services.minute_download.hosts import HostPool
from core.services.minute_download.qc import aggregate_1m_day, cross_check_day
from core.services.minute_download.store import MinuteStore

DAY = date(2026, 11, 24)


def _bar(text, close=10.0, volume=1000):
    return {
        "bar_time": text, "open": close, "high": close, "low": close,
        "close": close, "volume": volume, "amount": 0.0,
    }


def _canonical(day=DAY, close=10.0, volume=1000):
    return [_bar(t.strftime("%Y-%m-%d %H:%M"), close, volume)
            for t in canonical_labels(day)]


def _lc1_day(day=DAY):
    """`.lc1` 2026-11-24 形态：09:31..11:29 + 13:00..15:00（共 240）。"""
    canon = canonical_labels(day)
    morning = [t for t in canon if t.strftime("%H:%M") <= "11:30"]
    afternoon = [t for t in canon if t.strftime("%H:%M") >= "13:01"]
    bars = [_bar(t.strftime("%Y-%m-%d %H:%M")) for t in morning[:-1]]
    bars.append(_bar("%s 13:00" % day.isoformat(), 10.5, 1168900))
    bars.extend(_bar(t.strftime("%Y-%m-%d %H:%M")) for t in afternoon)
    return bars


def _tq_day(day=DAY):
    """TQ 1m 2026-11-24 形态：239（无 11:30，也无 13:00）。"""
    return [b for b in _lc1_day(day) if b["bar_time"] != "%s 13:00" % day.isoformat()]


# ---------------------------------------------------------------------------
# 折叠：13:00 不是有效标签，但不许丢数据
# ---------------------------------------------------------------------------

def test_fold_drops_1300_when_1130_twin_is_identical():
    bars = _canonical() + [_bar("2026-11-24 13:00")]
    assert len(bars) == 241
    out, info = fold_lunch_labels(bars)
    assert len(out) == 240
    assert "2026-11-24 13:00" not in [b["bar_time"] for b in out]
    assert info["dropped"] == [{"day": "2026-11-24",
                                "reason": "duplicate_1130"}]
    assert info["relabeled"] == []


def test_fold_relabels_lonely_1300_to_1130_and_keeps_the_bar():
    bars = _lc1_day()
    assert len(bars) == 240
    out, info = fold_lunch_labels(bars)
    assert len(out) == 240  # 不丢根
    moved = [b for b in out if b["bar_time"] == "2026-11-24 11:30"]
    assert len(moved) == 1
    assert moved[0]["close"] == 10.5
    assert moved[0]["volume"] == 1168900
    assert "2026-11-24 13:00" not in [b["bar_time"] for b in out]
    assert info["relabeled"] == [{"day": "2026-11-24",
                                  "from": "13:00", "to": "11:30"}]
    # 重排后落在 11:29 与 13:01 之间（时间顺序正确）
    texts = [b["bar_time"] for b in out]
    assert texts.index("2026-11-24 11:29") + 1 == texts.index("2026-11-24 11:30")
    assert texts.index("2026-11-24 11:30") + 1 == texts.index("2026-11-24 13:01")


def test_fold_keeps_both_when_1130_differs_and_flags_placeholder():
    """11:30 已存在但值与 13:00 不同 → 13:00 仍是占位，丢它但记录原因。"""
    bars = _canonical() + [_bar("2026-11-24 13:00", 10.9, 2000)]
    out, info = fold_lunch_labels(bars)
    assert len(out) == 240
    assert [b for b in out if b["bar_time"] == "2026-11-24 11:30"][0]["close"] == 10.0
    assert info["dropped"][0]["reason"] == "placeholder"


# ---------------------------------------------------------------------------
# 审计：源约定标签集 + 总根数 240 双条件
# ---------------------------------------------------------------------------

def test_audit_lc1_lunch_mapping_is_explainable_not_a_gap():
    audit = audit_day("tdx_lc1", DAY, _lc1_day())
    assert audit["total"] == 240 and audit["total_ok"] is True
    # 早盘 119 / 午盘 121：不是「各 120」
    assert audit["morning"] == {"count": 119, "first": "09:31", "last": "11:29"}
    assert audit["afternoon"] == {"count": 121, "first": "13:00", "last": "15:00"}
    assert audit["missing"] == ["11:30"]
    assert audit["explainable"][0]["interval"] == BRIDGE_INTERVAL
    assert audit["unexplained"] == []
    assert audit["unexpected"] == []  # 13:00 是映射载体，不算非约定标签
    assert audit["known_lunch_mapping"] is True
    assert audit["affects_judgment"] is False


def test_audit_folded_lc1_has_no_missing_and_keeps_240():
    folded, info = fold_lunch_labels(_lc1_day())
    audit = audit_day("tdx_lc1", DAY, folded, fold_info=info)
    assert audit["total"] == 240
    assert audit["missing"] == []
    assert audit["known_lunch_mapping"] is True
    assert audit["affects_judgment"] is False


def test_audit_tq_missing_1130_is_a_real_gap():
    audit = audit_day("tq_1m", DAY, _tq_day())
    assert audit["total"] == 239 and audit["total_ok"] is False
    assert audit["morning"] == {"count": 119, "first": "09:31", "last": "11:29"}
    assert audit["afternoon"] == {"count": 120, "first": "13:01", "last": "15:00"}
    assert audit["missing"] == ["11:30"]
    assert audit["explainable"] == []
    assert audit["unexplained"] == ["11:30"]
    assert audit["known_lunch_mapping"] is False
    assert audit["affects_judgment"] is True


def test_audit_normal_day_is_clean():
    day = date(2026, 11, 20)
    audit = audit_day("tq_1m", day, _canonical(day))
    assert audit["total"] == DAILY_BAR_TOTAL
    assert audit["morning"]["count"] == 120
    assert audit["afternoon"]["count"] == 120
    assert audit["missing"] == [] and audit["affects_judgment"] is False


def test_audit_total_240_does_not_hide_a_mid_session_gap():
    """总数 240 但中间缺一根、另多一根非约定标签 → 仍判影响判定。"""
    day = date(2026, 11, 20)
    bars = [b for b in _canonical(day)
            if b["bar_time"] != "2026-11-20 10:00"]
    bars.append(_bar("2026-11-20 11:31"))
    audit = audit_day("tq_1m", day, bars)
    assert audit["total"] == 240
    assert audit["unexplained"] == ["10:00"]
    assert audit["unexpected"] == ["11:31"]
    assert audit["affects_judgment"] is True


# ---------------------------------------------------------------------------
# 台账：源级可解释缺口落表 + 汇总 + 回放对齐
# ---------------------------------------------------------------------------

def test_ledger_roundtrip_and_judgment_alignment(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    lc1 = audit_day("tdx_lc1", DAY, _lc1_day())
    lc1.update({"code": "688825", "period": "1m"})
    tq = audit_day("tq_1m", DAY, _tq_day())
    tq.update({"code": "688825", "period": "1m"})
    assert store.upsert_label_gaps([lc1, tq]) == 2

    rows = store.label_gaps(trade_date="2026-11-24")
    by_source = {r["source"]: r for r in rows}
    assert by_source["tdx_lc1"]["known_lunch_mapping"] is True
    assert by_source["tdx_lc1"]["affects_judgment"] is False
    assert by_source["tdx_lc1"]["detail"]["judgment_delta"] == 0
    assert by_source["tq_1m"]["missing"] == ["11:30"]
    assert by_source["tq_1m"]["affects_judgment"] is True
    assert by_source["tq_1m"]["detail"]["judgment_delta"] == -1
    assert by_source["tq_1m"]["morning_count"] == 119
    assert by_source["tq_1m"]["afternoon_count"] == 120

    summary = store.label_gap_summary("2026-11-24")
    assert summary["rows"] == 2
    assert summary["flagged"] == 2
    assert summary["affects_judgment"] == 1
    assert summary["judgment_delta"] == -1


def test_downloader_scan_records_lunch_mapping_and_true_gap(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    store.upsert_bars("688825", "1m", _lc1_day())
    store.upsert_bars("600000", "1m", _tq_day())
    svc = MinuteDownloadService(
        store=store,
        config=DownloadConfig(max_req_per_second=0),
        host_pool=HostPool([("127.0.0.1", 7709)]),
        codes_provider=lambda: ["688825", "600000"],
        ledger_db_path=tmp_path / "ledger.sqlite3",
        request_fn=lambda *a: [],
        clock=lambda: datetime(2026, 11, 24, 15, 6),
    )
    svc._codes = ["688825", "600000"]
    rows, flagged = svc.scan_label_gaps(DAY)
    by_code = {r["code"]: r for r in rows}
    assert by_code["688825"]["known_lunch_mapping"] is True
    assert by_code["688825"]["affects_judgment"] is False
    assert by_code["600000"]["missing"] == ["11:30"]
    assert by_code["600000"]["affects_judgment"] is True
    assert [r["code"] for r in flagged] == ["600000"]

    svc._maybe_scan_label_gaps(datetime(2026, 11, 24, 15, 6))
    ledger_rows = store.label_gaps(trade_date="2026-11-24")
    assert {r["code"] for r in ledger_rows} == {"688825", "600000"}
    # 幂等：同一交易日只扫一次
    assert svc._gap_scan_day == DAY


# ---------------------------------------------------------------------------
# 16:00 终审交叉校验：日线 close/volume vs 当日 1m 汇总
# ---------------------------------------------------------------------------

def test_qc_aggregate_folds_twin_before_summing(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    store.upsert_bars("688825", "1m",
                      _canonical() + [_bar("2026-11-24 13:00")])
    agg = aggregate_1m_day(store, "688825", DAY)
    assert agg["bars"] == 240
    assert agg["volume"] == 240_000  # 孪生只算一次
    assert agg["folded"] == 1
    assert agg["last"] == "15:00"


def test_qc_matches_daily_and_reports_both_sides_on_mismatch(tmp_path):
    store = MinuteStore(tmp_path / "minute.sqlite3")
    store.upsert_bars("688825", "1m", _canonical())
    ok = cross_check_day(store, DAY, {"688825": {"close": 10.0,
                                                 "volume": 240_040}})
    assert ok["checked"] == 1 and ok["mismatches"] == []

    bad = cross_check_day(store, DAY, {"688825": {"close": 10.5,
                                                  "volume": 300_000}})
    assert bad["checked"] == 1
    item = bad["mismatches"][0]
    assert item["daily_close"] == 10.5 and item["m1_close"] == 10.0
    assert item["daily_volume"] == 300_000 and item["m1_volume"] == 240_000
    assert item["close_dev_pct"] == 5.0
    assert item["volume_dev_pct"] == 25.0
    assert item["bars_1m"] == 240
