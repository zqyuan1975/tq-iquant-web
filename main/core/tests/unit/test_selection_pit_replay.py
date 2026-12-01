# -*- coding: utf-8 -*-
"""历史可回溯：PIT 取数 / 历史状态还原 / 快照全量留痕 / 按日期读取。

四条硬口径（对应生产库实测缺口）：
1. 财报只取 ``announce_time <= as_of`` 的期次——公告日之前不可见、之后可见；
2. 同一决策日重复调用必须复用同一快照（结果稳定，不新增行）；
3. ST 按 ``selection_wh_state <= as_of`` 还原，历史 ST 照常剔除；
4. 被剔除的票与原因必须落库，可按票/按原因查询。
"""
from __future__ import annotations

import json
import zlib
from datetime import date, datetime, timedelta

import pytest

from core.models.selection import (
    SelectionGpSnapshot,
    SelectionSnapshot,
    SelectionSnapshotStock,
    SelectionWarehouseDividend,
    SelectionWarehouseFin,
    SelectionWarehouseMeta,
    SelectionWarehouseState,
    SelectionWarehouseStock,
)
from core.selection import engine
from core.services import selection_run_service as run_svc
from core.services import selection_service as svc

ASOF = date(2026, 11, 13)
# code, name, sector, pe, pb, 总市值(亿), 流通市值(亿), 收盘价, 有一致预期, 有分红, 上市日
STOCKS = [
    ("000001.SZ", "A银行", "银行", 10.0, 1.0, 120.0, 100.0, 10.0, True, True, "20100101"),
    ("000002.SZ", "B银行", "银行", 40.0, 4.0, 60.0, 50.0, 8.0, True, True, "20100101"),
    ("000003.SZ", "C电子", "电子", 20.0, 3.0, 360.0, 300.0, 30.0, False, False, "20260301"),
]


def _payload(obj) -> bytes:
    return zlib.compress(json.dumps(obj).encode("utf-8"))


def _tags() -> list:
    out = []
    for year in range(2020, 2027):
        for md in ("0331", "0630", "0930", "1231"):
            tag = "%d%s" % (year, md)
            if tag <= "20260930":
                out.append(tag)
    return out


def _announce(tag: str) -> str:
    """公告日 = 报告期后约 25 天（Q4 按次年 3 月）。"""
    year, md = int(tag[:4]), tag[4:8]
    base = date(year, int(md[:2]), int(md[2:]))
    if md == "1231":
        return (base + timedelta(days=90)).strftime("%Y%m%d")
    return (base + timedelta(days=25)).strftime("%Y%m%d")


def _series(idx: int, extra_future: bool = False) -> dict:
    tags = _tags()
    anns = [_announce(tag) for tag in tags]
    strong = 1.0 + 0.3 * idx
    s = {"tag_time": tags, "announce_time": anns,
         "FN197": [], "FN329": [], "FN336": [], "FN337": [], "FN96": [],
         "FN319": [], "FN107": [], "FN114": [], "FN125": [], "FN232": [],
         "FN230": [], "FN184": [], "FN285": [], "FN202": [], "FN228": [],
         "FN170": [], "FN210": [], "FN327": [], "FN238": [], "FN239": []}
    for i, tag in enumerate(tags):
        annual = tag.endswith("1231")
        s["FN197"].append(10.0 + idx * 2 + i * 0.05)
        s["FN329"].append(8.0 + idx * 2 + i * 0.05)
        s["FN336"].append(1.0 if annual else 0.0)
        s["FN337"].append(30.0 + idx if annual else 0.0)
        s["FN96"].append(1e8 * strong * (1.15 ** (int(tag[:4]) - 2022)))
        s["FN319"].append(8e8 * strong)
        s["FN107"].append(1.5e8 * strong)
        s["FN114"].append(3e7 * strong)
        s["FN125"].append(3e7 * strong)
        s["FN232"].append(3e7 * strong)
        s["FN230"].append(1.2e8 * strong)
        s["FN184"].append(12.0 + idx)
        s["FN285"].append(10.0 + idx)
        s["FN202"].append(25.0 + idx * 4)
        s["FN228"].append(0.8 + idx * 0.1)
        s["FN170"].append(20.0 + idx)
        s["FN210"].append(40.0 + idx)
        s["FN327"].append(20.0 + idx)
        s["FN238"].append(1e9)
        s["FN239"].append(8e8)
    if extra_future:
        # 20261231 的报告期在 2027-03-31 才公告：as_of=2026-11-13 时必须不可见
        s["tag_time"].append("20261231")
        s["announce_time"].append("20270331")
        for key, value in s.items():
            if key in ("tag_time", "announce_time"):
                continue
            value.append(999.0 if key == "FN197" else value[-1])
    return s


def _seed(db, with_future_period: bool = False) -> None:
    db.add(SelectionWarehouseMeta(
        id=1, as_of=ASOF, source_path="pytest", imported_at=datetime(2026, 11, 13, 18),
        stock_count=len(STOCKS), fin_count=len(STOCKS), dividend_count=2))
    for idx, (code, name, sector, pe, pb, zsz, ltsz, price, has_go,
              has_div, j_start) in enumerate(STOCKS):
        db.add(SelectionWarehouseStock(
            code=code, name=name, exchange="SZ", sector_code="S%d" % idx,
            sector_name=sector, is_financial=sector == "银行",
            more_blob=_payload({"StaticPE_TTM": pe, "PB_MRQ": pb, "Zsz": zsz,
                                "Ltsz": ltsz, "HqDate": 20261113}),
            info_blob=_payload({"IsSTGP": 0, "IsQuitGP": 0, "J_start": j_start,
                                "J_gdrs": 400000.0, "J_zgb": 1e6,
                                "ActiveCapital": 9e5}),
            go_blob=_payload({"GO8": 1e8 * (1 + 0.3 * idx),
                              "GO10": 1.2e8 * (1 + 0.3 * idx),
                              "GO11": 5e8 * (1 + 0.3 * idx),
                              "GO13": 5.75e8 * (1 + 0.3 * idx)}) if has_go else None,
            close=price, volatility_pct=30.0, max_drawdown_pct=-25.0,
            fin_periods=len(_tags())))
        db.add(SelectionWarehouseFin(
            code=code, n_periods=len(_tags()), last_tag_time="20260930",
            last_announce_time="20261025",
            series_blob=_payload(_series(idx, extra_future=with_future_period
                                         and code == "000001.SZ"))))
        if has_div:
            db.add(SelectionWarehouseDividend(
                code=code, n_events=3, last_ex_date="20250615",
                rows_blob=_payload([[20230615, 2023, 0.5],
                                    [20240615, 2024, 0.5],
                                    [20250615, 2025, 0.6]])))
    db.commit()


# ------------------------------------------------------------------ 1. PIT
def test_announce_date_gate_visible_only_after(db_session):
    """公告日之前不可见、之后可见（20261231 报告期 2027-03-31 才公告）。"""
    _seed(db_session, with_future_period=True)
    meta = engine.warehouse_meta(db_session)

    early = engine._build_records(db_session, meta, as_of=ASOF)
    later = engine._build_records(db_session, meta, as_of=date(2027, 6, 30))
    early_roe = next(r for r in early if r["code"] == "000001.SZ")["factors"]["roe_adj"]
    later_roe = next(r for r in later if r["code"] == "000001.SZ")["factors"]["roe_adj"]
    # 未来期 FN197=999 一旦入库就会把均值-标准差打崩（变负），未被截断时必不同
    assert early_roe is not None and early_roe > 0
    assert later_roe is not None and later_roe < 0

    series = engine._json_blob(
        db_session.query(SelectionWarehouseFin)
        .filter_by(code="000001.SZ").one().series_blob)
    assert "20261231" not in engine.truncate_series(series, ASOF)["tag_time"]
    assert "20261231" in engine.truncate_series(
        series, date(2027, 6, 30))["tag_time"]


# ------------------------------------------------------- 2. 同一日重复计算稳定
def test_same_day_recompute_is_stable(db_session):
    _seed(db_session)
    svc.seed_default_schemes(db_session)

    first = run_svc.run_schemes(db_session, as_of=ASOF)
    snap_ids = {r["snapshot_id"] for r in first["runs"]}
    codes = {r["snapshot_id"]: sorted(
        c for (c,) in db_session.query(SelectionSnapshotStock.code)
        .filter_by(snapshot_id=r["snapshot_id"], selected=True).all())
        for r in first["runs"]}
    assert snap_ids and all(snap_ids)

    second = run_svc.run_schemes(db_session, as_of=ASOF)
    assert all(r.get("reused") for r in second["runs"])
    assert {r["snapshot_id"] for r in second["runs"]} == snap_ids
    # 快照数不因重复调用而增长
    assert db_session.query(SelectionSnapshot).count() == len(snap_ids)
    for run in second["runs"]:
        again = sorted(c for (c,) in db_session.query(SelectionSnapshotStock.code)
                       .filter_by(snapshot_id=run["snapshot_id"],
                                  selected=True).all())
        assert again == codes[run["snapshot_id"]]


# ------------------------------------------------------ 3. 历史 ST 状态正确
def test_historical_st_state_restored(db_session):
    """6-30 时 A 是 ST、11-13 摘帽：9-30 回放必须仍按 ST 剔除。"""
    _seed(db_session)
    db_session.add(SelectionWarehouseState(
        as_of=date(2026, 6, 30), code="000001.SZ", is_st=True, is_quit=False,
        j_start="20100101", sector_name="银行", l1="金融地产"))
    db_session.add(SelectionWarehouseState(
        as_of=date(2026, 6, 30), code="000002.SZ", is_st=False, is_quit=False,
        j_start="20100101", sector_name="电力", l1="公用事业"))
    for code, _name, sector, *_rest in STOCKS:
        db_session.add(SelectionWarehouseState(
            as_of=ASOF, code=code, is_st=False, is_quit=False,
            j_start="20100101", sector_name=sector, l1="金融地产"))
    db_session.commit()

    from core.selection import replay as replay_svc
    states = replay_svc.load_states(db_session, date(2026, 9, 30))
    assert states["000001.SZ"]["is_st"] is True
    # 行业归属也按历史快照：B 在 6-30 归"公用事业"（当前行业名义是"银行"）
    assert states["000002.SZ"]["l1"] == "公用事业"

    # 按 9-30 的状态重建记录：A 被标记 ST，B 不受影响
    meta = engine.warehouse_meta(db_session)
    series = replay_svc._load_series(db_session, date(2026, 9, 30))
    gp = {code: {"GP16": row[5] * 1e4} for row, code in
          zip(STOCKS, [s[0] for s in STOCKS])}
    recs = engine._build_records(db_session, meta, pit={
        "series": series, "dividends": {}, "metrics": {}, "gp": gp,
        "state": states})
    a = next(r for r in recs if r["code"] == "000001.SZ")
    assert a["is_st"] is True and a["state_known"] is True
    assert a["state_as_of"] == "2026-06-30"
    # 行业分组按历史状态快照走，不用今日行业名
    b = next(r for r in recs if r["code"] == "000002.SZ")
    assert b["l1"] == "公用事业"

    ctx = {"as_of": date(2026, 9, 30), "records": recs,
           "quality": {"counts": {}, "warnings": [], "pit_unavailable": []}}
    result = engine.compute(db_session, svc.default_spec("value"),
                            date(2026, 9, 30), replay_ctx=ctx)
    assert result["stats"]["gate_drops"].get("st") == 1
    # A、B 在 9-30 有状态快照；C 没有 → 必须显式计数，不能当成「确认非 ST」
    assert result["quality"]["state_restore"]["known"] == 2
    assert result["quality"]["state_restore"]["unknown"] == len(recs) - 2
    assert engine.compute(db_session, svc.default_spec("value"),
                          date(2026, 9, 30), replay_ctx=ctx)[
        "stats"]["gate_drops"].get("st") == 1


# --------------------------------------------------- 4. 排除原因可按票查询
def test_excluded_rows_and_reasons_persisted(db_session):
    _seed(db_session)
    svc.seed_default_schemes(db_session)
    out = run_svc.run_schemes(db_session, as_of=ASOF)
    run = next(r for r in out["runs"] if r["pool_key"] == "dividend")
    snap_id = run["snapshot_id"]

    detail = run_svc.snapshot_detail(db_session, snap_id, include_stocks=True,
                                     selected_only=False)
    reasons = {row["code"]: row["exclude_reason"] for row in detail["stocks"]}
    # C 电子 2026-03-01 上市，as_of 2026-11-13 不足一年 → new_listing
    assert reasons["000003.SZ"] == "new_listing"
    # 全量留痕：三只票都有一行（选中的 + 被剔除的）
    assert detail["rows_total"] == len(STOCKS)
    assert detail["exclude_summary"].get("new_listing", 0) >= 1
    assert detail["selected_count"] == detail["exclude_summary"].get("none", 0)

    # 按日期读取（回测入口）：命中集 + 排除原因计数都在
    day = run_svc.day_selection(db_session, ASOF)
    assert day["available"] is True
    item = next(i for i in day["items"] if i["pool_key"] == "dividend")
    assert set(item["codes"]) == {i for i, r in reasons.items()
                                  if r is None}
    assert item["exclude_summary"].get("new_listing", 0) >= 1

    # 没有快照的日期必须显式 available=False，不回落今日成分
    empty = run_svc.day_selection(db_session, date(2025, 1, 2))
    assert empty["available"] is False and empty["items"] == []


# ------------------------------------------- 5. 已登记未接的因子：接上但不动权重
def test_registered_fields_computed_without_weighting(db_session):
    _seed(db_session)
    for day, value in ((date(2024, 6, 30), 1.0), (date(2024, 9, 30), 2.0),
                       (date(2024, 12, 31), 3.0), (date(2025, 6, 30), 4.0),
                       (ASOF, 5.0)):
        for code, *_rest in STOCKS:
            db_session.add(SelectionGpSnapshot(
                as_of=day, code=code, total_mv_wan=1e5,
                div_yield_pct=value, pledge_ratio=6.0))
    db_session.commit()

    meta = engine.warehouse_meta(db_session)
    recs = engine._build_records(db_session, meta, as_of=ASOF)
    rec = next(r for r in recs if r["code"] == "000001.SZ")
    # 当前股息率 5.0 是自身 5 期历史的最大值 → 分位 1.0
    assert rec["factors"]["dp_5y_pct"] == 1.0
    assert rec["factors"]["g_hist_4y"] is not None
    assert rec["factors"]["g_hist_5y"] is not None
    # 已取未用的辅助量随记录留存（质押/股东户数/股本校验）
    assert rec["aux"]["pledge_ratio"] == 6.0
    assert rec["aux"]["shareholders"] == 400000.0
    assert rec["aux"]["total_shares"] and rec["aux"]["shares_check_pct"] is not None
    # 语义不变：默认方案没有任何权重引用这些字段
    for pool in ("value", "dividend", "quality", "growth"):
        spec = svc.default_spec(pool)
        for key in ("g_hist_4y", "g_hist_5y", "dp_5y_pct"):
            assert key not in (spec.get("weights") or {})
            assert key not in (spec.get("weights_hist") or {})
