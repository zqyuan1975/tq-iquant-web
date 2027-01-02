# -*- coding: utf-8 -*-
"""宽库分红增量刷新判据（2027-01-02 缺口修复）。

缺陷背景：增量构建 phase_dividend 的判据是「宽库无分红行的票才拉」
（``c not in have``）。corporate_actions 由公司行为同步持续更新，但**已有分红行
的老票新公告分红后永远不会重拉**——红利池的 div_streak/dp3/dp_annual 长期滞后，
闸门（no_dividend / payout_missing_no_div）按过期分红判定。

修复：判据升级为「CA 侧年度合计 != 宽库侧年度合计」（与
``fetch_dividends_from_actions`` 完全同口径：event_type=dividend、
``ex_date<=as_of``、cash>0、按年聚合、round(6)）。CA 无变化的票零取数开销。
"""
from __future__ import annotations

from datetime import date

import pytest

from core.models import CorporateAction
from core.models.selection import SelectionWarehouseDividend
from core.selection import wide_build, wide_sources, wide_store


def _add_ca(db, code, ex_date, cash, event_type="dividend"):
    db.add(CorporateAction(code=code, event_type=event_type, ex_date=ex_date,
                           cash_per_share=cash))


def _add_wh_dividend(db, code, rows, n_events=None):
    db.add(SelectionWarehouseDividend(
        code=code, n_events=n_events if n_events is not None else len(rows),
        last_ex_date=rows[-1][0] if rows else None,
        rows_blob=wide_store.encode_json(rows)))


# ------------------------------------------------------- CA 侧年度合计聚合
def test_ca_year_sums_filters_and_aggregates(db_session):
    """只聚合 dividend 事件、ex_date<=as_of、cash>0；split 等其它事件忽略。"""
    _add_ca(db_session, "600000.SH", date(2024, 6, 16), "0.30")
    _add_ca(db_session, "600000.SH", date(2024, 12, 20), "0.50")
    _add_ca(db_session, "600000.SH", date(2025, 6, 15), "0.60")
    _add_ca(db_session, "600000.SH", date(2026, 12, 31), "0.99")  # 未来除权日
    _add_ca(db_session, "600000.SH", date(2024, 6, 16), None, event_type="split")
    _add_ca(db_session, "600000.SH", date(2024, 7, 1), "0.0")     # 0 值忽略
    db_session.commit()

    sums = wide_sources.dividend_year_sums_from_actions(db_session, date(2026, 6, 30))
    assert sums["600000.SH"] == {2024: pytest.approx(0.8), 2025: pytest.approx(0.6)}


def test_ca_year_sums_round6_matches_fetch(db_session):
    """聚合按 round(.,6) 舍入，与 fetch_dividends_from_actions 行口径位级一致。"""
    _add_ca(db_session, "000001.SZ", date(2025, 5, 1), "0.1234567")
    db_session.commit()
    sums = wide_sources.dividend_year_sums_from_actions(db_session, date(2025, 12, 31))
    rows = wide_sources.fetch_dividends_from_actions(
        db_session, ["000001.SZ"], date(2025, 12, 31))
    assert sums["000001.SZ"][2025] == rows[0]["rows"][0][2]


# ------------------------------------------------------- 宽库侧年度合计解码
def test_wh_year_sums_decodes_rows_blob(db_session):
    rows = [["20241231", 2024, 0.8], ["20251231", 2025, 0.6]]
    _add_wh_dividend(db_session, "600000.SH", rows)
    db_session.add(SelectionWarehouseDividend(
        code="000002.SZ", n_events=0, last_ex_date=None,
        rows_blob=wide_store.encode_json([])))
    db_session.commit()

    sums = wide_store.dividend_year_sums(db_session, ["600000.SH", "000002.SZ"])
    assert sums == {"600000.SH": {2024: pytest.approx(0.8),
                                  2025: pytest.approx(0.6)}}


# ------------------------------------------------------- 增量判据（核心回归）
def test_need_full_mode_always_true():
    assert wide_build.dividend_needs_refresh(
        "600000.SH", mode="full", have={"600000.SH"},
        ca_year_sums={"600000.SH": {2024: 0.8}}, wh_year_sums={}) is True


def test_need_missing_row_pulls():
    assert wide_build.dividend_needs_refresh(
        "600000.SH", mode="incremental", have=set(),
        ca_year_sums={"600000.SH": {2024: 0.8}}, wh_year_sums={}) is True


def test_need_unchanged_skips():
    """老票 CA 与宽库年度合计一致 → 不重拉（零取数开销）。"""
    sums = {2024: 0.8, 2025: 0.6}
    assert wide_build.dividend_needs_refresh(
        "600000.SH", mode="incremental", have={"600000.SH"},
        ca_year_sums={"600000.SH": sums},
        wh_year_sums={"600000.SH": sums}) is False


def test_need_new_dividend_year_pulls():
    """老票新公告分红（CA 多出一年）→ 必须重拉（缺陷回归断言）。"""
    assert wide_build.dividend_needs_refresh(
        "600000.SH", mode="incremental", have={"600000.SH"},
        ca_year_sums={"600000.SH": {2024: 0.8, 2025: 0.6}},
        wh_year_sums={"600000.SH": {2024: 0.8}}) is True


def test_need_same_year_amount_change_pulls():
    """同年金额修正（如税后口径更正）→ 重拉。"""
    assert wide_build.dividend_needs_refresh(
        "600000.SH", mode="incremental", have={"600000.SH"},
        ca_year_sums={"600000.SH": {2024: 0.9}},
        wh_year_sums={"600000.SH": {2024: 0.8}}) is True


def test_need_ca_no_events_skips():
    """CA 侧无分红事件的票（宽库行来自外部导入仓）不重拉。"""
    assert wide_build.dividend_needs_refresh(
        "600000.SH", mode="incremental", have={"600000.SH"},
        ca_year_sums={}, wh_year_sums={"600000.SH": {2024: 0.8}}) is False


def test_need_without_event_uses_legacy_path(db_session):
    """ca_year_sums/wh_year_sums 缺省（None）时退回旧判据「无行才拉」——
    保持向后兼容，run_build 不传新参数时行为不劣化。"""
    assert wide_build.dividend_needs_refresh(
        "600000.SH", mode="incremental", have={"600000.SH"}) is False
    assert wide_build.dividend_needs_refresh(
        "000003.SZ", mode="incremental", have={"600000.SH"}) is True
