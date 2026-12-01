# -*- coding: utf-8 -*-
"""条件选股财务链路：口径修正与增量刷新（2026-12-01 核查后补齐）。

覆盖三件事：
1. 手册口径对齐——累计口径年化、审计意见只认年报点、payout 只认年报、
   fcf_cover 分母是「分配股利/利润/偿付利息支付的现金」而非净利；
2. TQ 缺失语义——0 视为缺失（ROIC 为 0 时回退 ROE）；
3. 增量刷新——按法定披露期限推算应有报告期、profile 请求全量 info 字段、
   财报跳过 nan 报告期、刷新 profile 不覆盖既有金融标记。
"""
from __future__ import annotations

import json
import zlib
from datetime import date, datetime

import pandas as pd
import pytest

from core.models.selection import (
    SelectionWarehouseFin,
    SelectionWarehouseMeta,
    SelectionWarehouseStock,
)
from core.selection import engine, wide_build, wide_sources, wide_store


def _blob(obj) -> bytes:
    return zlib.compress(json.dumps(obj).encode("utf-8"))


TAGS = ["%d%s" % (year, md) for year in (2023, 2024, 2025)
        for md in ("0331", "0630", "0930", "1231")]


def _series(**override):
    series = {"tag_time": list(TAGS), "announce_time": list(TAGS)}
    for key in ("FN197", "FN329", "FN202", "FN228", "FN170", "FN210", "FN327",
                "FN337", "FN336", "FN107", "FN114", "FN125", "FN96", "FN232",
                "FN230", "FN184", "FN285", "FN319", "FN238", "FN239", "FN307"):
        series[key] = [0.0] * len(TAGS)
    series.update(override)
    return series


@pytest.fixture
def recs(db_session):
    """一只票的最小导入仓 → 引擎记录（非 PIT 当期口径）。"""
    def _make(series):
        # 同一用例可能连续构造多份序列：先清空最小仓库
        db_session.query(SelectionWarehouseFin).delete()
        db_session.query(SelectionWarehouseStock).delete()
        db_session.query(SelectionWarehouseMeta).delete()
        db_session.commit()
        stock = SelectionWarehouseStock(
            code="600000.SH", name="测试", sector_name="银行", tags="金融单列",
            is_financial=True, close=10.0, fin_periods=len(series["tag_time"]))
        db_session.add(stock)
        db_session.add(SelectionWarehouseFin(
            code="600000.SH", n_periods=len(series["tag_time"]),
            last_tag_time=series["tag_time"][-1],
            last_announce_time=series["announce_time"][-1],
            series_blob=_blob(series)))
        meta = SelectionWarehouseMeta(
            id=1, as_of=date(2026, 11, 30), source_path="test",
            imported_at=datetime(2026, 11, 30, 16, 0, 0), stock_count=1)
        db_session.add(meta)
        db_session.commit()
        return engine._build_records(db_session, meta)

    return _make


# ---------------------------------------------------------------- 口径：年化
def test_annualize_uses_report_period_factor():
    series = _series(FN197=[10.0, 20.0, 30.0, 40.0])
    assert engine._annualized_tail(series, "FN197", 4) == [40.0, 40.0, 40.0, 40.0]


def test_roe_adj_annualizes_cumulative_series(recs):
    """Q1/H1/9M/年报 的累计值先年化，再取 均值-标准差。

    未年化时同一个「35% 年报」序列会算出巨大标准差，等于按「披露到第几季」
    打分；年化后四期一致，标准差为 0。
    """
    series = _series(FN197=[10.0, 20.0, 30.0, 40.0] * 3)
    factors = recs(series)[0]["factors"]
    assert factors["roe_adj"] == pytest.approx(40.0)


def test_roic_zero_is_missing_and_falls_back_to_roe(recs):
    """金融股 FN329 恒 0：不能当真实 ROIC=0，必须回退 ROE。"""
    series = _series(FN197=[10.0, 20.0, 30.0, 40.0] * 3,
                     FN329=[0.0] * len(TAGS))
    factors = recs(series)[0]["factors"]
    assert factors["roic_adj"] == pytest.approx(factors["roe_adj"])


def test_solvency_skips_zero_components(recs):
    series = _series(FN170=[120.0] * len(TAGS), FN210=[50.0] * len(TAGS),
                     FN327=[0.0] * len(TAGS))
    factors = recs(series)[0]["factors"]
    # FN327 为 0 视为缺失 → 只剩 120 与 -50
    assert factors["solvency"] == pytest.approx((120.0 - 50.0) / 2)


# ---------------------------------------------------------------- 口径：年报点
def test_audit_opinion_ignores_quarterly_zero(recs):
    """季报 FN336 恒 0（未审计），只认最近年报点；否则 quality 的治理权重失效。"""
    quarter_zero = [0.0] * len(TAGS)
    series = _series(FN336=quarter_zero)
    assert recs(series)[0]["audit"] is None

    series = _series(FN336=[0.0, 0.0, 0.0, 3.0] * 3)
    rec = recs(series)[0]
    assert rec["audit"] == pytest.approx(3.0)
    assert rec["factors"]["govern"] == pytest.approx(-3.0)


def test_payout_uses_latest_annual_not_latest_quarter(recs):
    """FN337 季报为 0 属未披露，直取最近一期会把正常分红股按 0 误杀。"""
    fn337 = [0.0] * len(TAGS)
    for idx, tag in enumerate(TAGS):
        if tag.endswith("1231"):
            fn337[idx] = 45.0
    factors = recs(_series(FN337=fn337))[0]["factors"]
    assert factors["payout"] == pytest.approx(45.0)


def test_fcf_cover_divides_by_dividend_cash(recs):
    """FN125 = 分配股利/利润/偿付利息支付的现金，不是归母净利（FN232）。"""
    series = _series(FN107=[300.0] * len(TAGS), FN114=[100.0] * len(TAGS),
                     FN125=[50.0] * len(TAGS), FN232=[9_000.0] * len(TAGS))
    factors = recs(series)[0]["factors"]
    assert factors["fcf_cover"] == pytest.approx((300.0 - 100.0) / 50.0)


# ---------------------------------------------------------------- 披露节奏
@pytest.mark.parametrize("day,expected", [
    (date(2027, 1, 10), "20260930"),
    (date(2027, 2, 10), "20261231"),
    (date(2027, 4, 30), "20261231"),
    (date(2027, 5, 1), "20270331"),
    (date(2027, 7, 1), "20270630"),
    (date(2027, 10, 2), "20270930"),
    (date(2027, 12, 31), "20270930"),
])
def test_expected_fin_tag_follows_disclosure_calendar(day, expected):
    assert wide_build.expected_fin_tag(day) == expected


@pytest.mark.parametrize("tag,announce,expected,needed", [
    ("20260930", "20261031", "20260930", False),   # 已是最新报告期
    ("20260630", "20260815", "20260930", True),    # 落后一个季度
    ("nan", "nan", "20260930", True),              # TQ 缺报告期
    (None, None, "20260930", True),                # 无记录
    ("20260930", "", "20260930", True),            # 缺公告日无法做 PIT
])
def test_fin_needs_refresh(tag, announce, expected, needed):
    assert wide_build.fin_needs_refresh(tag, announce, expected) is needed


def test_build_settings_refresh_switches():
    defaults = wide_build.build_settings({"selection_wide_build": {}})
    assert defaults["refresh_profiles_daily"] is True
    assert defaults["fin_refresh_enabled"] is True
    assert defaults["fin_refresh_weekdays"] == [0, 3]

    off = wide_build.build_settings({"selection_wide_build": {
        "refresh_profiles_daily": False, "fin_refresh_enabled": False,
        "fin_refresh_weekdays": [5]}})
    assert off["refresh_profiles_daily"] is False
    assert off["fin_refresh_enabled"] is False
    assert off["fin_refresh_weekdays"] == [5]


# ---------------------------------------------------------------- 取数
class FakeTq:
    def __init__(self, fin_frame=None, more=None, info=None):
        self.fin_frame = fin_frame if fin_frame is not None else pd.DataFrame()
        self.more = more or {}
        self.info = info or {}
        self.info_fields = None

    def get_more_info_batch(self, stocks=None, field_list=None):
        return {code: dict(self.more.get(code, {})) for code in stocks}

    def get_stock_info_batch(self, stocks=None, field_list=None):
        self.info_fields = list(field_list)
        return {code: dict(self.info.get(code, {})) for code in stocks}

    def get_financial_data(self, stocks=None, table_list=None,
                           start_time="", report_type="tag_time", priority=None):
        return self.fin_frame


def test_profiles_request_st_and_listing_fields():
    """ST/退市/上市日三闸依赖 stock_info；只取 Name 会让新票闸门全失效。"""
    tq = FakeTq(more={"000001.SZ": {"StaticPE_TTM": 8.0, "HqDate": "20261201"}},
                info={"000001.SZ": {"Name": "平安银行", "IsSTGP": "1",
                                    "IsQuitGP": "0", "J_start": "19910403",
                                    "J_gdrs": "406492"}})
    rows = wide_sources.fetch_profiles(tq, ["000001.SZ"])
    assert {"Name", "IsSTGP", "IsQuitGP", "J_start", "J_gdrs"} <= set(tq.info_fields)
    assert rows[0]["info"]["IsSTGP"] == "1"
    assert rows[0]["info"]["J_start"] == "19910403"
    assert rows[0]["more"]["StaticPE_TTM"] == 8.0


def test_financials_skip_nan_report_period():
    """TQ 缺报告期返回 NaN，str(nan) == 'nan' 会污染 last_tag_time。"""
    frame = pd.DataFrame({
        "Code": ["000001.SZ", "000001.SZ", "000001.SZ"],
        "tag_time": ["20260630", float("nan"), "20260930"],
        "announce_time": ["20260815", float("nan"), "20261024"],
        "FN197": [7.0, 0.0, 7.5],
    })
    rows = wide_sources.fetch_financials(FakeTq(fin_frame=frame), ["000001.SZ"])
    assert len(rows) == 1
    assert rows[0]["n_periods"] == 2
    assert rows[0]["last_tag_time"] == "20260930"
    assert "nan" not in (rows[0]["last_tag_time"] or "")


# ---------------------------------------------------------------- 刷新安全
def test_profile_refresh_keeps_financial_flag(db_session):
    """每日刷新 profile 时若不带回 is_financial，387 只金融股会被重置为 False。"""
    db_session.add(SelectionWarehouseStock(code="600000.SH", name="测试",
                                           is_financial=True))
    db_session.commit()
    flags = wide_store.financial_map(db_session)
    wide_store.upsert_stocks(db_session, [
        {"code": "600000.SH", "name": "测试",
         "more": {"StaticPE_TTM": 5.0}, "is_financial": flags["600000.SH"]}])
    db_session.commit()
    row = db_session.query(SelectionWarehouseStock).filter_by(code="600000.SH").one()
    assert row.is_financial is True
    assert wide_store.financial_map(db_session)["600000.SH"] is True
