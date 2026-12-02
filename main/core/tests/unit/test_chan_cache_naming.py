"""缓存文件命名校验：带市场后缀的历史文件不得变成「池里有、读不到」。

背景（2026-12-01 实测）：60 个日K文件名写成 ``A_000002.SZ_day.json``，vendored
``load_kline_cache`` 只认 ``A_000002_day.json`` → 这 60 只每天被算成
``excluded_no_bar`` 稀释池子。修法是扫描侧统一归一化 + 只告警一次（不改 Loader）。
"""
import json
import logging

from core.chan import chan_review_service as rv
from core.chan import chan_universe_service as uni


def _day_file(root, name):
    (root / name).write_text(json.dumps({"rows": [
        {"date": "2026-12-01", "open": 1, "high": 2, "low": 0.5, "close": 1.5}]},
        ensure_ascii=False), encoding="utf-8")


def test_cache_codes_normalizes_suffix_and_warns_once(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(uni, "_cache_dir", lambda: tmp_path)
    monkeypatch.setattr(uni, "_SUFFIX_WARNED", False)
    _day_file(tmp_path, "A_000002.SZ_day.json")
    _day_file(tmp_path, "A_000003_day.json")

    with caplog.at_level(logging.WARNING, logger="core.chan.universe"):
        first = uni.cache_codes()
        second = uni.cache_codes()

    assert first == ["000002", "000003"] == second
    warns = [r for r in caplog.records if "市场后缀" in r.getMessage()]
    assert len(warns) == 1, "后缀名只允许告警一次"


def test_get_codes_reads_suffixed_day_file(monkeypatch, tmp_path):
    monkeypatch.setattr(uni, "_cache_dir", lambda: tmp_path)
    monkeypatch.setattr(rv, "_cache_dir", lambda: tmp_path)
    monkeypatch.setattr(uni, "_SUFFIX_WARNED", False)
    _day_file(tmp_path, "A_000002.SZ_day.json")

    codes = rv.get_codes()
    assert codes == ["000002"], "池子里必须是可被 Loader 读到的 6 位代码"
    assert (tmp_path / "A_000002_day.json").exists() is False  # 未改名也照样归一出池


def test_minute_state_reads_suffixed_min30(monkeypatch, tmp_path):
    monkeypatch.setattr(uni, "_cache_dir", lambda: tmp_path)
    monkeypatch.setattr(uni, "_SUFFIX_WARNED", False)
    rows = [{"date": "2026-12-01", "second": "100000", "close": 1.0} for _ in range(29)]
    rows.append({"date": "2026-12-01", "second": "143000", "close": 1.0})
    (tmp_path / "A_000002.SZ_min30.json").write_text(
        json.dumps({"rows": rows}, ensure_ascii=False), encoding="utf-8")

    st = uni.minute_state("000002.SZ", "2026-12-01")
    assert st["code"] == "000002"
    assert st["bars"] == 30 and st["has_1430"] is True and st["ready"] is True
