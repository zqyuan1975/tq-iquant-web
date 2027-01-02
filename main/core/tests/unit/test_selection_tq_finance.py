# -*- coding: utf-8 -*-
"""TQ 全量财务能力：字段目录、dict 载荷兼容、按需取数与失败可见。"""
import pandas as pd
import pytest

import core.tq.data as tq_data
from core.selection import tq_field_catalog, tq_finance
from core.tq.data import TQData


class FakeTq:
    def __init__(self):
        self.calls = []
        self.payload = {}
        self.raise_error = None

    def _handle(self, api, **kwargs):
        self.calls.append({"api": api, **kwargs})
        if self.raise_error is not None:
            raise self.raise_error
        return self.payload

    def get_financial_data(self, stock_list=None, field_list=None,
                           start_time="", report_type="tag_time", priority=None):
        return self._handle("get_financial_data", stock_list=stock_list, field_list=field_list,
                            start_time=start_time, report_type=report_type,
                            priority=priority)

    def get_financial_data_by_date(self, stock_list=None, field_list=None,
                                   year=0, mmdd=0, priority=None):
        return self._handle("get_financial_data_by_date", stock_list=stock_list,
                            field_list=field_list, year=year, mmdd=mmdd,
                            priority=priority)

    def get_gp_one_data(self, stock_list=None, field_list=None, priority=None):
        return self._handle("get_gp_one_data", stock_list=stock_list, field_list=field_list,
                            priority=priority)

    def get_gpjy_value(self, stock_list=None, field_list=None,
                       start_time="", end_time="", priority=None):
        return self._handle("get_gpjy_value", stock_list=stock_list, field_list=field_list,
                            start_time=start_time, end_time=end_time,
                            priority=priority)

    def get_gpjy_value_by_date(self, stock_list=None, year=None, mmdd=None,
                               field_list=None, priority=None):
        return self._handle("get_gpjy_value_by_date", stock_list=stock_list,
                            field_list=field_list, year=year, mmdd=mmdd,
                            priority=priority)


@pytest.fixture
def fake(monkeypatch):
    tq = FakeTq()
    monkeypatch.setattr(tq_data, "get_tq", lambda: tq)
    monkeypatch.setattr(
        tq_data, "gate_config",
        lambda: {"enabled": True, "p2_chunk_size": 2})
    return tq


def test_catalog_covers_full_tq_manual_and_discloses_builtin_gap():
    s = tq_field_catalog.summary()
    assert s["counts"] == {"fn": 463, "go": 47, "gp": 52}
    assert s["total"] == 562
    assert len(s["builtin_used"]["fn"]) < 30
    assert s["builtin_used"]["go"] == []
    assert s["builtin_covered"]["fn"] < s["counts"]["fn"]
    assert s["builtin_covered"]["go"] == 0


def test_assert_fields_normalizes_and_rejects_unknown():
    assert tq_field_catalog.assert_fields("gp", ["gp1", "GP16"]) == ["GP01", "GP16"]
    assert tq_field_catalog.assert_fields("fn", ["fn1", "FN584"]) == ["FN1", "FN584"]
    with pytest.raises(tq_field_catalog.FieldCatalogError, match="FN999"):
        tq_field_catalog.assert_fields("fn", ["FN999"])
    with pytest.raises(tq_field_catalog.FieldCatalogError, match="不属于"):
        tq_field_catalog.assert_fields("fn", ["GO3"])
    with pytest.raises(tq_field_catalog.FieldCatalogError, match="不能为空"):
        tq_field_catalog.assert_fields("go", [])
    with pytest.raises(tq_field_catalog.FieldCatalogError, match="未知取数来源"):
        tq_field_catalog.assert_fields("unknown", ["FN1"])


def test_dict_frames_accepts_manual_scalar_and_list_payloads():
    # 手册样本：get_financial_data_by_date / get_gp_one_data 返回 {code: {字段: 标量}}
    out = TQData._dict_frames({"600519.SH": {"FN193": "162.47", "FN197": "25.14"}})
    assert list(out["Code"]) == ["600519.SH"]
    assert float(out.loc[0, "FN197"]) == 25.14
    # get_gpjy_value_by_date 样本：{code: {字段: [值1, 值2]}}
    out2 = TQData._dict_frames({"688318.SH": {"GP01": ["24154.00", "0.00"]}})
    assert len(out2) == 2 and float(out2.loc[0, "GP01"]) == 24154.0
    # DataFrame 载荷行为不变
    out3 = TQData._dict_frames({"000001.SZ": pd.DataFrame({"FN1": [1.0, 2.0]})})
    assert len(out3) == 2


def test_new_tqdata_financial_wrappers_pass_params_and_chunk(fake):
    fake.payload = pd.DataFrame({"Code": ["a"], "FN1": ["1.0"]})
    TQData().get_financial_data_by_date(
        ["a", "b", "c"], ["FN1"], year=2026, mmdd=0, priority="P2")
    assert [len(c["stock_list"]) for c in fake.calls] == [2, 1]
    assert fake.calls[0]["api"] == "get_financial_data_by_date"
    assert fake.calls[0]["year"] == 2026 and fake.calls[0]["mmdd"] == 0

    fake.calls.clear()
    TQData().get_gpjy_value(
        ["a", "b", "c"], ["GP16"], start_time="20260101", end_time="20260131",
        priority="P2")
    assert [len(c["stock_list"]) for c in fake.calls] == [2, 1]
    assert fake.calls[0]["api"] == "get_gpjy_value"
    assert fake.calls[0]["start_time"] == "20260101"


def test_fetch_go_reports_coverage_and_missing_codes(fake):
    fake.payload = pd.DataFrame({
        "Code": ["000001.SZ", "000002.SZ"],
        "GO3": ["12.5", "0.0"],
    })
    out = tq_finance.fetch("go", ["000001.SZ", "000002.SZ", "600519.SH"], ["GO3"], tq=fake)
    assert out["ok"] is True and out["api"] == "get_gp_one_data"
    assert out["requested"] == 3 and out["covered"] == 2
    assert out["missing_codes"] == ["600519.SH"]
    assert out["fields"] == ["GO3"]
    assert fake.calls[0]["field_list"] == ["GO3"]


def test_fetch_all_five_sources_route_to_correct_api(fake):
    fake.payload = pd.DataFrame({
        "Code": ["000001.SZ"], "FN1": ["1.0"],
        "GP16": ["100.0"], "GO3": ["12.0"],
    })
    expected = {
        "fn": ("get_financial_data", {"start_time": "20200101", "report_type": "announce_time"}),
        "fn_by_date": ("get_financial_data_by_date", {"year": 2026, "mmdd": 1231}),
        "go": ("get_gp_one_data", {}),
        "gp": ("get_gpjy_value", {"start_time": "20260101", "end_time": "20260131"}),
        "gp_by_date": ("get_gpjy_value_by_date", {"year": 2026, "mmdd": 1231}),
    }
    for source, (api, extra) in expected.items():
        fake.calls.clear()
        field = {"fn": "FN1", "fn_by_date": "FN1", "go": "GO3",
                 "gp": "GP16", "gp_by_date": "GP16"}[source]
        out = tq_finance.fetch(source, ["000001.SZ"], [field], tq=fake, **extra)
        assert out["ok"] is True and out["api"] == api, source
        assert fake.calls[0]["api"] == api
        for k, v in extra.items():
            if k == "mmdd" and source == "gp_by_date":
                assert int(fake.calls[0]["mmdd"]) == 1231
            elif k == "mmdd":
                assert fake.calls[0]["mmdd"] == 1231
            else:
                assert fake.calls[0][k] == v


def test_fetch_failure_is_visible_not_silent_empty(fake):
    fake.raise_error = RuntimeError("SDK boom")
    out = tq_finance.fetch("fn", ["000001.SZ"], ["FN1"], tq=fake)
    assert out["ok"] is False and "SDK boom" in out["error"]


def test_fetch_rejects_invalid_fields_and_report_type(fake):
    with pytest.raises(tq_field_catalog.FieldCatalogError):
        tq_finance.fetch("fn", ["000001.SZ"], ["FN999"], tq=fake)
    with pytest.raises(tq_finance.TQFinanceError, match="report_type"):
        tq_finance.fetch("fn", ["000001.SZ"], ["FN1"], report_type="bad", tq=fake)
    assert fake.calls == []


def test_end_to_end_manual_dict_payload_via_real_tqdata(monkeypatch):
    """手册样本 {code: {字段: 标量}} 经真实 TQData → tq_finance 不应丢成空表。"""
    class SdkDict:
        def get_gp_one_data(self, stock_list=None, field_list=None):
            return {"000001.SZ": {"GO3": "12.5"}}

        def get_gpjy_value_by_date(self, stock_list=None, field_list=None,
                                   year=0, mmdd=0):
            return {"688318.SH": {"GP01": ["24154.00", "0.00"]}}

    monkeypatch.setattr(tq_data, "get_tq", lambda: SdkDict())
    monkeypatch.setattr(tq_data, "gate_config",
                        lambda: {"enabled": True, "p2_chunk_size": 0})
    out = tq_finance.fetch("go", ["000001.SZ"], ["GO3"])
    assert out["ok"] is True and out["covered"] == 1
    assert out["rows"][0]["GO3"] == 12.5
    out2 = tq_finance.fetch("gp_by_date", ["688318.SH"], ["GP01"], year=2026, mmdd=0)
    assert out2["ok"] is True and out2["row_count"] == 2
