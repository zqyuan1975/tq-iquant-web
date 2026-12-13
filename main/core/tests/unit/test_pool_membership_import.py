"""成分区间导入的解析规则（纯函数，不依赖 DB）。"""

from datetime import date

from core.services.pool_membership_import import parse_membership_rows


def test_parse_open_ended_and_closed():
    rows = [
        {"index_code": "000905", "code": "600000.SH", "in_date": "2016-01-04",
         "out_date": "2099-12-31", "quality": "pit_complete"},
        {"index_code": "000905", "code": "000001.SZ", "in_date": "2018-06-11",
         "out_date": "2020-12-14", "quality": "pit_complete"},
    ]
    parsed = parse_membership_rows(rows)
    assert len(parsed["rows"]) == 2
    assert parsed["skipped"] == []
    first = parsed["rows"][0]
    assert first["from"] == date(2016, 1, 4)
    assert first["to"] is None          # 2099 哨兵 → 开放区间
    assert parsed["rows"][1]["to"] == date(2020, 12, 14)


def test_parse_skips_invalid_and_duplicate():
    rows = [
        {"index_code": "000905", "code": "", "in_date": "2016-01-04"},
        {"index_code": "000905", "code": "600000.SH", "in_date": "bad-date"},
        {"index_code": "000905", "code": "600000.SH", "in_date": "2020-01-02",
         "out_date": "2019-01-02"},
        {"index_code": "000905", "code": "600000.SH", "in_date": "2016-01-04"},
        {"index_code": "000905", "code": "600000.SH", "in_date": "2016-01-04"},
    ]
    parsed = parse_membership_rows(rows)
    assert len(parsed["rows"]) == 1
    reasons = [s["reason"] for s in parsed["skipped"]]
    assert "缺少 index_code/code/in_date" in reasons
    assert "调出日早于纳入日" in reasons
    assert "重复区间" in reasons


def test_parse_index_code_fallback():
    parsed = parse_membership_rows(
        [{"code": "600000.SH", "in_date": "2016-01-04"}], index_code="000300"
    )
    assert parsed["rows"][0]["index_code"] == "000300"


def test_parse_in_date_only_quality_kept():
    parsed = parse_membership_rows(
        [{"index_code": "399370", "code": "000001.SZ", "in_date": "2010-06-01",
          "out_date": "", "quality": "in_date_only"}]
    )
    assert parsed["rows"][0]["quality"] == "in_date_only"
    assert parsed["rows"][0]["to"] is None
