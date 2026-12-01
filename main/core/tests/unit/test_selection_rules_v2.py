# -*- coding: utf-8 -*-
"""规则定稿（2026-12-01）后的池判定验收：

1. 公用事业池 div_streak>=3 + 0<payout<=100 硬闸（不做 fcf_cover 硬闸）
2. 红利池 payout 缺失走替代口径（保留并标 payout_missing），不硬剔除
3. 金融池池内专用分（PB 反向 / ROE 稳定性 / 股息率），不接组合权重
4. loss_discount 只作用于成长池 forward 轨
5. 成长池 top_n_total=100 + forward:historical 6:4，轨内先截断再统一排名
6. 行业池金融成员按 is_financial 跳过 PE/PB/流通市值（L1/L2 同口径）
7. 行业池真按 top_n 截断，stats.truncated 标出
"""
from __future__ import annotations

import json
import zlib
from datetime import date, datetime

from core.models.selection import (
    SelectionWarehouseDividend,
    SelectionWarehouseFin,
    SelectionWarehouseMeta,
    SelectionWarehouseStock,
)
from core.selection import engine, sector_pools
from core.services import selection_service as svc

ASOF = date(2026, 11, 13)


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
    day = date(int(tag[:4]), int(tag[4:6]), int(tag[6:8]))
    return (day.replace(day=28) + __import__("datetime").timedelta(days=30)).strftime("%Y%m%d")


def _series(idx: int, payout_annual=(30.0, 30.0, 30.0)) -> dict:
    tags = _tags()
    s = {"tag_time": tags, "announce_time": [_announce(t) for t in tags],
         "FN197": [], "FN329": [], "FN336": [], "FN337": [], "FN96": [],
         "FN319": [], "FN107": [], "FN114": [], "FN125": [], "FN232": [],
         "FN230": [], "FN184": [], "FN285": [], "FN202": [], "FN228": [],
         "FN170": [], "FN210": [], "FN327": [], "FN238": [], "FN239": []}
    for i, tag in enumerate(tags):
        annual = tag.endswith("1231")
        s["FN197"].append(10.0 + idx * 2 + i * 0.05)
        s["FN329"].append(8.0 + idx * 2 + i * 0.05)
        s["FN336"].append(1.0 if annual else 0.0)
        s["FN337"].append(0.0)
        s["FN96"].append(1e8 * (1 + .3 * idx) * (1.15 ** (int(tag[:4]) - 2022)))
        s["FN319"].append(8e8 * (1 + .3 * idx))
        s["FN107"].append(1.5e8 * (1 + .3 * idx))
        s["FN114"].append(3e7)
        s["FN125"].append(3e7)
        s["FN232"].append(3e7 * (1 + .3 * idx))
        s["FN230"].append(1.2e8 * (1 + .3 * idx))
        s["FN184"].append(12.0 + idx)
        s["FN285"].append(10.0 + idx)
        s["FN202"].append(25.0 + idx * 4)
        s["FN228"].append(0.8 + idx * 0.1)
        s["FN170"].append(20.0 + idx)
        s["FN210"].append(40.0 + idx)
        s["FN327"].append(20.0 + idx)
        s["FN238"].append(1e9)
        s["FN239"].append(8e8)
    annual_idx = [i for i, t in enumerate(tags) if t.endswith("1231")]
    for pos, val in zip(annual_idx[-len(payout_annual):], payout_annual):
        s["FN337"][pos] = val
    return s


def _seed(db, rows) -> None:
    db.add(SelectionWarehouseMeta(
        id=1, as_of=ASOF, source_path="pytest", imported_at=datetime(2026, 11, 13, 18),
        stock_count=len(rows), fin_count=len(rows),
        dividend_count=sum(1 for r in rows if r.get("div_years"))))
    for idx, row in enumerate(rows):
        code, name, sector = row["code"], row["name"], row["sector"]
        db.add(SelectionWarehouseStock(
            code=code, name=name, exchange="SH", sector_code="S%d" % idx,
            sector_name=sector,
            is_financial=sector_pools.classify(sector)[0] == "金融地产",
            more_blob=_payload({"StaticPE_TTM": row.get("pe", 15.0),
                                "PB_MRQ": row.get("pb", 2.0),
                                "Zsz": row.get("zsz", 100.0),
                                "Ltsz": row.get("ltsz", 90.0),
                                "HqDate": 20261113}),
            info_blob=_payload({"IsSTGP": 0, "IsQuitGP": 0,
                                "J_start": row.get("start", "20100101"),
                                "J_gdrs": 400000.0, "J_zgb": 1e6,
                                "ActiveCapital": 9e5}),
            go_blob=_payload({"GO8": 1e8, "GO10": 1.2e8, "GO11": 5e8,
                             "GO13": 5.75e8}) if row.get("go") else None,
            close=row.get("close", 10.0), volatility_pct=30.0,
            max_drawdown_pct=-25.0, fin_periods=len(_tags())))
        db.add(SelectionWarehouseFin(
            code=code, n_periods=len(_tags()), last_tag_time="20260930",
            last_announce_time="20261025",
            series_blob=_payload(_series(idx, row.get("payout", (30.0, 30.0, 30.0))))))
        years = row.get("div_years") or ()
        if years:
            db.add(SelectionWarehouseDividend(
                code=code, n_events=len(years),
                last_ex_date="%d0615" % max(years),
                rows_blob=_payload([[year * 10000 + 615, year, 0.5]
                                    for year in years])))
    db.commit()


def _codes(res) -> list:
    return sorted(r["code"] for r in res["rows"] if r.get("selected"))


# ---------------------------------------------------------------- 1 + 7
def test_utility_pool_gates_and_truncation(db_session):
    _seed(db_session, [
        {"code": "600001.SH", "name": "U1", "sector": "电力",
         "payout": (30.0, 30.0, 30.0), "div_years": (2023, 2024, 2025)},
        {"code": "600002.SH", "name": "U2", "sector": "电力",
         "payout": (120.0, 120.0, 120.0), "div_years": (2023, 2024, 2025)},
        {"code": "600003.SH", "name": "U3", "sector": "电力",
         "payout": (30.0, 30.0, 30.0), "div_years": (2025,)},
        {"code": "600004.SH", "name": "U4", "sector": "电力",
         "payout": (40.0, 40.0, 40.0), "div_years": (2023, 2024, 2025)},
    ])
    spec = svc.default_spec("industry:utility")
    res = engine.compute(db_session, spec, ASOF, include_dropped=True)
    assert _codes(res) == ["600001.SH", "600004.SH"]
    reasons = {r["code"]: r["exclude_reason"] for r in res["dropped"]}
    assert reasons["600002.SH"] == "payout_out_of_range"
    assert reasons["600003.SH"] == "div_streak_short"
    assert res["stats"]["extra_gates"] == {"min_div_streak": 3, "max_payout": 100.0}
    assert "fcf_cover" not in res["stats"]["extra_gates"]

    small = dict(spec, top_n=1)
    res2 = engine.compute(db_session, small, ASOF)
    assert res2["stats"]["selected"] == 1
    assert res2["stats"]["top_n"] == 1
    assert res2["stats"]["truncated"] is True


# ---------------------------------------------------------------- 2
def test_dividend_payout_missing_uses_fallback(db_session):
    _seed(db_session, [
        {"code": "600010.SH", "name": "D1", "sector": "全国性银行",
         "payout": (30.0, 30.0, 30.0), "div_years": (2023, 2024, 2025)},
        {"code": "600011.SH", "name": "D2", "sector": "地方性银行",
         "payout": (0.0, 0.0, 0.0), "div_years": (2023, 2024, 2025)},
        {"code": "600012.SH", "name": "D3", "sector": "地方性银行",
         "payout": (0.0, 0.0, 0.0), "div_years": (2024,)},
    ])
    res = engine.compute(db_session, svc.default_spec("dividend"), ASOF,
                         include_dropped=True)
    assert _codes(res) == ["600010.SH", "600011.SH"]
    assert res["stats"]["payout_missing_eligible"] == 1
    rows = {r["code"]: r for r in res["rows"]}
    assert rows["600011.SH"].get("payout_missing") is True
    reasons = {r["code"]: r["exclude_reason"] for r in res["dropped"]}
    assert reasons["600012.SH"] == "div_streak_short"


# ---------------------------------------------------------------- 3
def test_financial_pool_scores_in_pool_only(db_session):
    _seed(db_session, [
        {"code": "600020.SH", "name": "B1", "sector": "全国性银行",
         "pe": 5.0, "pb": 0.6, "div_years": (2023, 2024, 2025)},
        {"code": "600021.SH", "name": "B2", "sector": "地方性银行",
         "pe": 8.0, "pb": 1.2, "div_years": (2023, 2024, 2025)},
    ])
    res = engine.compute(db_session, svc.default_spec("industry:financial"), ASOF)
    payload = {r["code"]: r for r in res["rows"] if r.get("selected")}
    assert set(payload) == {"600020.SH", "600021.SH"}
    assert all(r["score_status"] == "financial_score" for r in payload.values())
    assert all(r["score"] is not None for r in payload.values())
    # BP 高（PB 低）者分更高：纯池内排序，不接组合权重（权重集仍不含 bp 以外新字段）
    assert payload["600020.SH"]["rank"] == 1
    assert set(res["stats"]["financial_score"]) == {"bp", "roe_stab8", "dp_annual"}


# ---------------------------------------------------------------- 4 + 5 + 6
def test_growth_quota_track_pe_mode_and_financial_exempt(db_session):
    rows = [
        {"code": "600030.SH", "name": "G1", "sector": "电子化学品", "go": True, "idx": 0},
        {"code": "600031.SH", "name": "G2", "sector": "电子化学品", "go": True, "idx": 1},
        {"code": "600032.SH", "name": "G3", "sector": "电子化学品", "go": True, "idx": 2},
        # 亏损的 forward 轨票：loss_discount 下放行并打折
        {"code": "600033.SH", "name": "G4", "sector": "电子化学品", "go": True,
         "pe": -30.0, "idx": 3},
        {"code": "600034.SH", "name": "H1", "sector": "电子化学品", "go": False, "idx": 4},
        {"code": "600035.SH", "name": "H2", "sector": "电子化学品", "go": False, "idx": 5},
        {"code": "600037.SH", "name": "H3", "sector": "电子化学品", "go": False, "idx": 6},
        # 金融成员：PE 为负，行业池必须按 is_financial 豁免 PE/PB/流通市值
        {"code": "600036.SH", "name": "F1", "sector": "全国性银行",
         "pe": -5.0, "pb": 0.5, "div_years": (2023, 2024, 2025), "idx": 7},
        # 同 L2（高股息防御）里的非金融成员：保证跨池因子列有数据
        {"code": "600040.SH", "name": "T1", "sector": "电力", "go": True,
         "div_years": (2023, 2024, 2025), "idx": 8},
    ]
    _seed(db_session, rows)
    spec = svc.default_spec("growth")
    spec["top_n_total"] = 6
    spec["track_quota"] = {"forward": 0.5, "historical": 0.5}
    res = engine.compute(db_session, spec, ASOF, include_dropped=True)
    stats = res["stats"]
    assert stats["selected"] == 6
    assert stats["tracks"]["forward"]["selected"] == 3
    assert stats["tracks"]["historical"]["selected"] == 3
    # 轨道级 PE 口径：forward 亏损票放行（并记折扣），historical 仍 strict
    assert stats["pe_mode"] == "strict"
    assert stats["pe_mode_by_track"] == {"forward": "loss_discount"}
    assert stats["loss_candidates"] >= 1

    # 行业池：金融成员跳过 PE/PB/流通市值，原因记 financial_exempt
    l2_key = next(k for k, v in sector_pools.POOL_DEFS.items()
                  if v.get("l2_tag") == "高股息防御")
    res2 = engine.compute(db_session, svc.default_spec(l2_key), ASOF)
    assert res2["stats"]["financial_exempt"] >= 1
    assert not res2["stats"]["gate_drops"].get("pe_out_of_range")
    assert any(r["code"] == "600036.SH" for r in res2["rows"])


def test_growth_quota_redistributes_when_one_track_empty(db_session):
    """历史 as_of 没有 GO 一致预期 → forward 轨恒空，余额必须让给历史轨。

    否则成长池在回放里会从 100 只缩水到 40 只（把配额当硬上限的 bug）。
    用 PIT 记录构造（当期路径下 forward 因子整列为空会被「暂不计算」挡住）。
    """
    _seed(db_session, [
        {"code": "600050.SH", "name": "H1", "sector": "电子化学品", "go": False, "idx": 0},
        {"code": "600051.SH", "name": "H2", "sector": "电子化学品", "go": False, "idx": 1},
        {"code": "600052.SH", "name": "H3", "sector": "电子化学品", "go": False, "idx": 2},
    ])
    from core.selection import replay as replay_svc

    meta = engine.warehouse_meta(db_session)
    series = replay_svc._load_series(db_session, ASOF)
    gp = {code: {"GP16": 1e5} for code in ("600050.SH", "600051.SH", "600052.SH")}
    recs = engine._build_records(db_session, meta, pit={
        "series": series, "dividends": {}, "metrics": {}, "gp": gp,
        "state": {}})
    ctx = {"as_of": ASOF, "records": recs,
           "quality": {"counts": {}, "warnings": [], "pit_unavailable": []}}
    spec = svc.default_spec("growth")
    spec["top_n_total"] = 3
    spec["track_quota"] = {"forward": 0.6, "historical": 0.4}
    res = engine.compute(db_session, spec, ASOF, replay_ctx=ctx)
    assert res["stats"]["tracks"]["forward"]["selected"] == 0
    assert res["stats"]["tracks"]["historical"]["selected"] == 3
    assert res["stats"]["selected"] == 3
