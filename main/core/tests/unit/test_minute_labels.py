# -*- coding: utf-8 -*-
"""1m 标签约定 / 午休折叠 / 缺口审计 / 缺根台账（高保真口径用例）。

背景（实测 2026-11-20 / 11-23 / 11-24，4 只 × 3 日）：

- 常规日：240 = 早盘 120（09:31..11:30）+ 午盘 120（13:01..15:00），11:30 真实；
- 2026-11-24 `.lc1`：240 = 早盘 **119**（09:31..11:29）+ 午盘 **121**（13:00..15:00），
  13:00 承载 11:29–11:30；
- 同日 TQ 1m：239 = 119 + 120，11:30 真缺（未落到 13:00）；
- 同日自有库：241 = 120 + 121，11:30 与 13:00 是同一根的孪生（修复前写入侧
  不做归一；2026-12-25 复现：当日 196 根 = 119 + 13:00 起 77 根，缺 11:30）。

这些用例锁住「不得按上午 120 + 下午 120 对称假设」「13:00 不丢根、不复制」
「写入侧唯一出口折叠」「真缺要报缺口」「台账记录源级可解释缺口」五条口径。
"""
import sqlite3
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


def _insert_raw(store, code, bars):
    """绕过写侧归一直接插行（模拟修复前的存量：含 13:00 孪生行）。"""
    store.ensure_schema()
    con = sqlite3.connect(str(store.path))
    try:
        con.executemany(
            "INSERT INTO minute_bars(code, period, bar_time, open, high, low,"
            " close, volume, amount, source, updated_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(code, period, bar_time) DO UPDATE SET"
            " close=excluded.close, volume=excluded.volume",
            [(code, "1m", b["bar_time"], b["open"], b["high"], b["low"],
              b["close"], b["volume"], b["amount"], "tdx7709",
              "2026-11-24T15:00:00") for b in bars])
        con.commit()
    finally:
        con.close()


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
# 写入侧唯一出口：任何来源落库前都把 13:00 折叠成 11:30
# ---------------------------------------------------------------------------

def _labels_1m(store, code, day=DAY):
    return [b["bar_time"][11:16] for b in
            store.bars_between(code, "1m", day.isoformat(), day.isoformat())]


def test_write_drops_1300_twin_and_keeps_1130(tmp_path):
    """同批同时有 11:30 与 13:00 孪生 → 只落 11:30，量不累加（不多算一根）。"""
    store = MinuteStore(tmp_path / "minute.sqlite3")
    written = store.upsert_bars(
        "688825", "1m", _canonical() + [_bar("2026-11-24 13:00")])
    labels = _labels_1m(store, "688825")
    assert len(labels) == 240 and written == 240
    assert "13:00" not in labels and "11:30" in labels
    assert labels.index("11:30") + 1 == labels.index("13:01")
    day = store.day_stats("2026-11-24")
    assert day["bars"] == 240          # 日统计同步（/health 读这张物化表）


def test_write_relabels_lonely_1300_and_keeps_volume(tmp_path):
    """只有 13:00（无 11:30）→ 改标为 11:30 保留，价/量原样。"""
    store = MinuteStore(tmp_path / "minute.sqlite3")
    assert store.upsert_bars("688825", "1m", _lc1_day()) == 240
    labels = _labels_1m(store, "688825")
    assert len(labels) == 240
    assert "13:00" not in labels and labels.count("11:30") == 1
    moved = [b for b in
             store.bars_between("688825", "1m", "2026-11-24", "2026-11-24")
             if b["bar_time"] == "2026-11-24 11:30"][0]
    assert moved["close"] == 10.5 and moved["volume"] == 1168900


def test_write_drops_lonely_1300_when_1130_already_stored(tmp_path):
    """库内已有 11:30，后续轮只带来 13:00 → 丢 13:00，已存的 11:30 不被覆盖。"""
    store = MinuteStore(tmp_path / "minute.sqlite3")
    store.upsert_bars("688825", "1m", _canonical())
    assert store.upsert_bars(
        "688825", "1m", [_bar("2026-11-24 13:00", 10.9, 2000)]) == 0
    rows = store.bars_between("688825", "1m", "2026-11-24", "2026-11-24")
    assert len(rows) == 240
    assert "13:00" not in [b["bar_time"][11:16] for b in rows]
    kept = [b for b in rows if b["bar_time"] == "2026-11-24 11:30"][0]
    assert kept["close"] == 10.0 and kept["volume"] == 1000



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
    # 688825：修复前的存量形态（13:00 承载 11:30），读侧/扫描必须识别为
    # 「源级可解释缺口」而不是真缺。
    _insert_raw(store, "688825", _lc1_day())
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
    """读侧对「修复前存量」仍要折叠：13:00 孪生不得让 Σvolume 多算一根。"""
    store = MinuteStore(tmp_path / "minute.sqlite3")
    _insert_raw(store, "688825", _canonical() + [_bar("2026-11-24 13:00")])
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
