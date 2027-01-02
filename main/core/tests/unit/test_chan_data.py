"""缠论数据连接层测试（缺口①②收口）：

1. 连接器层唯一取数通道 = 平台 TQ SDK（锚定 config tdx_path，绝不走
   vendored 工具的 127.0.0.1:17709 HTTP 端口——该端口按 TDX 实例启动顺序
   动态分配，C:\\专业版 / D:\\iTendx 等其它通达信先启动会抢占端口静默改源）。
2. 缓存写入口径与 vendored tools/incremental_update.py 一致：
   股→手(÷100)、万元→元(×10000)、pct_change 全量重算、原子落盘。
3. rebuild_review 必须子进程运行 vendored main.py（进程内 import 会因
   vendored 顶层包名 core 与平台 core 冲突而必然失败）。
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import pytest


# ---------------- fixtures ----------------

@pytest.fixture
def no_review_store(monkeypatch):
    """隔离结果库：本文件 rebuild 用例验证归档文件/子进程语义，不测库命中。

    测试库是进程级单文件（conftest 的 tq_test_<pid>.db），前序用例写入的
    chan_review_run 会让「重算失败」用例被库短路成 ok（2026-12-21 P1）。
    这里让结果库读写成为 no-op，强制这些用例走文件/子进程链路。
    """
    from core.chan import chan_review_store_service as store
    monkeypatch.setattr(store, "find_run", lambda *a, **k: None)
    monkeypatch.setattr(store, "latest_run", lambda *a, **k: None)
    monkeypatch.setattr(store, "save_run", lambda *a, **k: None)


@pytest.fixture
def cache_dir(tmp_path, monkeypatch):
    """隔离的 vendored 缓存目录，绝不读写真实 vendor 缓存。"""
    d = tmp_path / "state" / "data_cache"
    d.mkdir(parents=True)
    from core.chan import chan_data_service as svc
    monkeypatch.setattr(svc, "_cache_dir", lambda: d)
    return d


@pytest.fixture
def fake_tq(monkeypatch):
    """桩 TQData：返回两根日K + 两根30分钟K，单位与真实 tqcenter 一致
    （Volume=股 / Amount=万元；30m 索引为 bar 时刻）。"""

    class StubTQ:
        def get_history_raw(self, stocks, periods, start="", end="",
                            dividend_type="none", count=100, priority=None):
            assert periods in (["1d"], ["30m"])
            assert dividend_type == "none", "缠论缓存必须为不复权原始价"
            for s in stocks:
                assert s.endswith((".SH", ".SZ", ".BJ")), f"代码须带交易所后缀: {s}"
            if periods == ["1d"]:
                idx = pd.to_datetime(["2026-11-26", "2026-11-27"])
                fields = {
                    "Open": [10.0, 10.5], "High": [10.2, 10.8],
                    "Low": [9.9, 10.4], "Close": [10.1, 10.6],
                    "Volume": [1_000_000.0, 1_200_000.0],   # 股
                    "Amount": [10_000.0, 12_000.0],          # 万元
                }
            else:
                idx = pd.to_datetime(["2026-11-27 14:30", "2026-11-27 15:00"])
                fields = {
                    "Open": [10.5, 10.6], "High": [10.7, 10.9],
                    "Low": [10.4, 10.55], "Close": [10.6, 10.8],
                    "Volume": [200_000.0, 240_000.0],
                    "Amount": [2_000.0, 2_400.0],
                }
            return {periods[0]: {k: pd.DataFrame({s: v for s in stocks}, index=idx)
                                 for k, v in fields.items()}}

    from core.chan import chan_data_service as svc
    monkeypatch.setattr(svc, "TQData", StubTQ)
    return StubTQ


def _seed(cache_dir: Path, code: str, end_date: str, n: int = 80) -> None:
    """写入一段收盘价递增的周末跳过日K，末根日期 = end_date。"""
    dates = pd.bdate_range(end=end_date, periods=n)
    price, rows = 10.0, []
    for i, d in enumerate(dates):
        price = round(price * 1.001, 3)
        rows.append({"date": d.strftime("%Y-%m-%d"), "second": 0,
                     "open": price, "high": price, "low": price, "close": price,
                     "volume": 100.0, "amount": 100000.0, "pct_change": 0.1})
    payload = {"code": code, "period": "day", "market": "A",
               "saved_at": "2026-11-25T15:00:00", "rows": rows}
    (cache_dir / f"A_{code}_day.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _seed_min30(cache_dir: Path, code: str, last_date: str,
                last_second: str, n: int = 80) -> None:
    """写入 30 分钟K缓存，末根 (date, second) = (last_date, last_second)。"""
    rows = []
    for i in range(n - 1):
        rows.append({"date": f"2026-{(i // 16) + 1:02d}-{(i % 16) + 1:02d}",
                     "second": "100000", "open": 10.0, "high": 10.1,
                     "low": 9.9, "close": 10.05, "volume": 500.0,
                     "amount": 500000.0, "pct_change": 0.0})
    rows.append({"date": last_date, "second": last_second, "open": 10.0,
                 "high": 10.1, "low": 9.9, "close": 10.05, "volume": 500.0,
                 "amount": 500000.0, "pct_change": 0.0})
    rows.sort(key=lambda r: (r["date"], r["second"]))
    payload = {"code": code, "period": "min30", "market": "A",
               "saved_at": "2026-11-25T15:00:00", "rows": rows}
    (cache_dir / f"A_{code}_min30.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8")


# ---------------- 路由 ----------------

def test_chan_data_routes_registered():
    from core.api.chan import router
    paths = {r.path for r in router.routes}
    assert "/api/chan/data/refresh" in paths
    assert "/api/chan/data/health" in paths
    assert len(paths) == 58, ("25 个既有路由 + 引擎在线/探活 2 + 删除/隐藏归档 3 "
                              "+ 历史回读 1 + 持仓对账 3 + 利空阻断 4 + 运行监控 1 "
                              "+ approved 作废 1 + 复盘盘中30分钟复核 1 "
                              "+ 候选票池查询/重建 2 + 复盘后版口径对照 1 "
                              "+ 链路披露/手动跑链路 2 + 三套口径并列 1 "
                              "+ 账户三态查询 1 + 命令单重试 1 + 演练模式 1 "
                              "+ 入场口径档位 2 + 对照异步任务 2 + 复盘旁路重算 1 "
                              "+ 30分钟显式补数 1（2026-12-02）"
                              "+ 30分钟确认口径 1（2026-12-04）"
                              "- sheet/{sheet_id}/events 1（2026-12-08 死代码下线）"
                              "+ 冻结单核销 1（2026-12-09）")


# ---------------- refresh：平台 TQ 唯一通道 ----------------

def test_refresh_appends_with_unit_conversion(cache_dir, fake_tq):
    _seed(cache_dir, "000001", end_date="2026-11-25")
    from core.chan import chan_data_service as svc

    out = svc.refresh(codes=["000001"])
    assert out["ok"] is True, out
    row = [r for r in out["results"] if r["code"] == "000001"][0]
    assert row["ok"] is True and row["added"] == 2, row

    payload = json.loads(
        (cache_dir / "A_000001_day.json").read_text(encoding="utf-8"))
    assert payload["code"] == "000001" and payload["period"] == "day"
    last = payload["rows"][-1]
    assert last["date"] == "2026-11-27"
    # 单位换算红线：TQ 股→手(÷100)、万元→元(×10000)
    assert last["volume"] == pytest.approx(12_000.0)
    assert last["amount"] == pytest.approx(120_000_000.0)
    assert last["pct_change"] is not None
    # 全序列日期严格递增且无重复
    dates = [r["date"] for r in payload["rows"]]
    assert dates == sorted(set(dates))


def test_refresh_full_rebuild_writes_cache_and_skips_min30(cache_dir, monkeypatch):
    """full=True 必须落盘，且 minute=False 不取 30 分钟K。

    回归（2026-12-01）：旧实现 need_full 分支只给 merged/action 赋值，不落盘，
    ``day_row`` 停在 None → 下一行 ``day_row["min30_added"]`` 抛 TypeError，
    全市场补数（full=True）从未成功过一次。
    """
    import pandas as pd

    from core.chan import chan_data_service as svc

    idx = pd.to_datetime(pd.bdate_range(end="2026-11-27", periods=80))

    class StubTQ:
        def get_history_raw(self, stocks, periods, start="", end="",
                            dividend_type="none", count=100, priority=None):
            assert periods == ["1d"], "minute=False 不应取 30 分钟K"
            fields = {"Open": [10.0] * 80, "High": [10.2] * 80, "Low": [9.9] * 80,
                      "Close": [10.1] * 80, "Volume": [1_000_000.0] * 80,
                      "Amount": [10_000.0] * 80}
            return {"1d": {k: pd.DataFrame({s: v for s in stocks}, index=idx)
                           for k, v in fields.items()}}

    monkeypatch.setattr(svc, "TQData", StubTQ)
    out = svc.refresh(codes=["000021"], full=True, minute=False)

    assert out["ok"] is True
    row = out["results"][0]
    assert row["ok"] is True and row["added"] == 80
    assert "全量重建" in row["msg"]
    assert row["min30_added"] is None and row["min30_src"] is None
    payload = json.loads((cache_dir / "A_000021_day.json").read_text(encoding="utf-8"))
    assert payload["rows"][-1]["date"] == "2026-11-27"
    assert not (cache_dir / "A_000021_min30.json").exists()


def test_refresh_skips_when_already_latest(cache_dir, fake_tq):
    _seed(cache_dir, "000001", end_date="2026-11-27")
    from core.chan import chan_data_service as svc
    out = svc.refresh(codes=["000001"])
    row = [r for r in out["results"] if r["code"] == "000001"][0]
    assert row["ok"] is True and row["added"] == 0
    assert "已是最新" in row["msg"]


def test_refresh_updates_min30_cache(cache_dir, fake_tq, monkeypatch):
    """30 分钟K随「同步最新K线」一并增量补齐（替代被禁的 17709 fetch_min30 路径）。

    分钟库回退（`_merge_min30_from_minutes`）打桩为未命中：本用例只验 TQ 30 分钟
    增量合并，不读真实 MinuteStore，也不依赖「今天」是哪一天。
    """
    _seed(cache_dir, "000001", end_date="2026-11-25")
    _seed_min30(cache_dir, "000001", last_date="2026-11-27", last_second="140000")
    from core.chan import chan_data_service as svc

    monkeypatch.setattr(svc, "_merge_min30_from_minutes",
                        lambda code, market, day: {"ok": False, "added": 0,
                                                   "reason": "测试桩：分钟库不参与"})
    out = svc.refresh(codes=["000001"])
    assert out["ok"] is True, out
    payload = json.loads(
        (cache_dir / "A_000001_min30.json").read_text(encoding="utf-8"))
    last = payload["rows"][-1]
    # 追加了 14:30 与 15:00 两根
    assert last["date"] == "2026-11-27" and last["second"] == "150000"
    # 单位换算：240,000 股 ÷100 = 2400 手；2,400 万元 ×10000 = 24,000,000 元
    assert last["volume"] == pytest.approx(2_400.0)
    assert last["amount"] == pytest.approx(24_000_000.0)
    # second 为字符串 HHMMSS，全序列 (date, second) 严格递增无重复
    keys = [(r["date"], str(r["second"]).zfill(6)) for r in payload["rows"]]
    assert keys == sorted(set(keys))


def test_refresh_repairs_zero_volume_day_rows(cache_dir, fake_tq):
    """占位行修复：缓存末根成交量=0（抓取时段不完整的占位/停牌日占位），
    TQ 返回同日真实量能时必须原位替换，而不是因为「只追加 date>末日期」永远留 0。"""
    # 种子：末日 2026-11-27（与 TQ 返回的最后日期相同），但 volume=0
    dates = pd.bdate_range(end="2026-11-26", periods=79)
    price, rows = 10.0, []
    for d in dates:
        price = round(price * 1.001, 3)
        rows.append({"date": d.strftime("%Y-%m-%d"), "second": 0,
                     "open": price, "high": price, "low": price, "close": price,
                     "volume": 100.0, "amount": 100000.0, "pct_change": 0.1})
    rows.append({"date": "2026-11-27", "second": 0, "open": 12.45,
                 "high": 12.45, "low": 12.45, "close": 12.45,
                 "volume": 0.0, "amount": 0.0, "pct_change": 0.0})
    payload = {"code": "000001", "period": "day", "market": "A",
               "saved_at": "2026-11-27T10:00:00", "rows": rows}
    (cache_dir / "A_000001_day.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    from core.chan import chan_data_service as svc
    out = svc.refresh(codes=["000001"])
    row = [r for r in out["results"] if r["code"] == "000001"][0]
    assert row["ok"] is True, row
    assert row["added"] == 0
    assert row["repaired"] == 1, row
    assert "修复" in row["msg"]

    fixed = json.loads(
        (cache_dir / "A_000001_day.json").read_text(encoding="utf-8"))
    last = fixed["rows"][-1]
    assert last["date"] == "2026-11-27"
    # 占位行被 TQ 真实量能替换（1,200,000 股 ÷100 = 12000 手）
    assert last["volume"] == pytest.approx(12_000.0)
    assert last["close"] == pytest.approx(10.6)
    # 修复不得触碰真实历史行（11-26 仍是种子数据）
    prev = fixed["rows"][-2]
    assert prev["volume"] == pytest.approx(100.0)


# ---------------- refresh：30 分钟帧的伪行（2026-11-25/11-30 污染修复） ----------------

def test_refresh_drops_offgrid_min30_rows(cache_dir, monkeypatch):
    """TQ 30 分钟帧若混入非整 30 分钟刻度的行（盘中快照被标成取数时钟 14:35），
    必须丢弃且不计入合并；缓存里遗留的同形伪行在本次合并中一并剔除。"""
    import pandas as pd

    _seed(cache_dir, "000001", end_date="2026-11-27")
    _seed_min30(cache_dir, "000001", last_date="2026-11-27", last_second="150000")
    p = cache_dir / "A_000001_min30.json"
    payload = json.loads(p.read_text(encoding="utf-8"))
    payload["rows"].append({"date": "2026-11-27", "second": "143500", "open": 10.0,
                           "high": 10.1, "low": 9.9, "close": 10.05,
                           "volume": 500.0, "amount": 500000.0, "pct_change": 0.0})
    payload["rows"].sort(key=lambda r: (r["date"], str(r["second"])))
    p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    class StubTQ:
        def get_history_raw(self, stocks, periods, start="", end="",
                            dividend_type="none", count=100, priority=None):
            if periods == ["1d"]:
                idx = pd.to_datetime(["2026-11-27"])
                f = {"Open": [10.0], "High": [10.2], "Low": [9.9], "Close": [10.1],
                     "Volume": [1_000_000.0], "Amount": [10_000.0]}
            else:
                idx = pd.to_datetime(["2026-11-27 14:30", "2026-11-27 14:35",
                                      "2026-11-27 15:00"])
                f = {"Open": [10.5, 10.55, 10.6], "High": [10.7, 10.75, 10.9],
                     "Low": [10.4, 10.45, 10.55], "Close": [10.6, 10.65, 10.8],
                     "Volume": [200_000.0, 50_000.0, 240_000.0],
                     "Amount": [2_000.0, 500.0, 2_400.0]}
            return {periods[0]: {k: pd.DataFrame({s: v for s in stocks}, index=idx)
                                 for k, v in f.items()}}

    from core.chan import chan_data_service as svc
    monkeypatch.setattr(svc, "TQData", StubTQ)
    monkeypatch.setattr(svc, "_merge_min30_from_minutes",
                        lambda code, market, day: {"ok": False, "added": 0, "reason": "桩"})
    out = svc.refresh(codes=["000001"])
    row = [r for r in out["results"] if r["code"] == "000001"][0]
    assert row["min30_offgrid_dropped"] == 1, row
    rows = json.loads(p.read_text(encoding="utf-8"))["rows"]
    seconds = {str(r["second"]).zfill(6) for r in rows}
    assert "143500" not in seconds          # 存量伪行被合并剔除
    assert "143000" in seconds and "150000" in seconds


def test_refresh_does_not_rewrite_real_history(cache_dir, fake_tq):
    """已落定的真实历史行不得被重写（TQ 同日重拉只修 0 量占位行）。"""
    _seed(cache_dir, "000001", end_date="2026-11-27")   # 末行 volume=100（真实）
    from core.chan import chan_data_service as svc
    out = svc.refresh(codes=["000001"])
    row = [r for r in out["results"] if r["code"] == "000001"][0]
    assert row["repaired"] == 0
    fixed = json.loads(
        (cache_dir / "A_000001_day.json").read_text(encoding="utf-8"))
    history = [r for r in fixed["rows"] if r["date"] == "2026-11-26"][0]
    assert history["volume"] == pytest.approx(100.0)


# ---------------- refresh：当日行收盘落定（2026-11-30 修复） ----------------

def _seed_intraday_today(cache_dir: Path, day: str = "2026-11-30",
                         close: float = 13.43,
                         volume: float = 364_220.08) -> Path:
    """模拟实盘现状：盘中 10:01 的整体刷新把「当日行」写成了快照。"""
    _seed(cache_dir, "600919", end_date="2026-11-27")
    p = cache_dir / "A_600919_day.json"
    payload = json.loads(p.read_text(encoding="utf-8"))
    payload["saved_at"] = f"{day}T10:01:00"
    payload["rows"].append({"date": day, "second": 0, "open": 13.40, "high": 13.48,
                            "low": 13.36, "close": close, "volume": volume,
                            "amount": 500_000_000.0, "pct_change": 0.1})
    p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return p


def _stub_tq(close: float, volume_shares: float, day: str = "2026-11-30",
             ohlc: tuple = (13.42, 13.60, 13.38),
             amount_wan: float = 233_196.34):
    """TQ 桩：只返回两行（上一交易日 + 当日收盘后的真实行）。"""
    class StubTQ:
        def get_history_raw(self, stocks=None, periods=None, start="", end="",
                            dividend_type=None, count=0):
            if periods != ["1d"]:
                return {"30m": {}}
            idx = pd.to_datetime(["2026-11-27", day])
            fields = {
                "Open": [13.40, ohlc[0]], "High": [13.50, ohlc[1]],
                "Low": [13.30, ohlc[2]], "Close": [13.46, close],
                "Volume": [169_533_312.0, volume_shares],
                "Amount": [227_806.23, amount_wan]}
            return {"1d": {k: pd.DataFrame({s: v for s in stocks}, index=idx)
                           for k, v in fields.items()}}
    return StubTQ


def test_refresh_rewrites_intraday_snapshot_after_close(cache_dir, monkeypatch):
    """15:00 之后刷新必须把当日行的盘中快照重写成收盘数据（600919 实证场景）。"""
    from core.chan import chan_data_service as svc

    _seed_intraday_today(cache_dir)
    monkeypatch.setattr(svc, "TQData", _stub_tq(13.55, 172_203_072.0))
    monkeypatch.setattr(svc, "_merge_min30_from_minutes",
                        lambda code, market, day: {"ok": False, "added": 0,
                                                   "reason": "测试桩：分钟库不参与"})
    monkeypatch.setattr(svc, "_now_shanghai",
                        lambda: datetime(2026, 11, 30, 15, 20))
    monkeypatch.setattr(svc, "expected_latest_trading_day",
                        lambda: date(2026, 11, 30))

    out = svc.refresh(codes=["600919"])
    row = [r for r in out["results"] if r["code"] == "600919"][0]
    assert row["ok"] is True and row["repaired"] == 1, row
    assert out["ok"] is True, out

    payload = json.loads(
        (cache_dir / "A_600919_day.json").read_text(encoding="utf-8"))
    last = payload["rows"][-1]
    assert last["date"] == "2026-11-30"
    assert last["close"] == pytest.approx(13.55)
    assert last["volume"] == pytest.approx(1_722_030.72)   # 股 → 手
    assert payload["settled"] is True
    assert payload["saved_at"][:10] == "2026-11-30"


def test_refresh_alarms_when_day_bar_still_unsettled(cache_dir, monkeypatch):
    """当日行仍是盘中快照时不得静默「已是最新」：必须 ok=False + 明确原因码。"""
    from core.chan import chan_data_service as svc

    # TQ 返回与缓存完全相同的值 → 没有可重写的变化 → saved_at 仍是 10:01
    _seed_intraday_today(cache_dir)
    monkeypatch.setattr(svc, "TQData", _stub_tq(
        13.43, 36_422_008.0, ohlc=(13.40, 13.48, 13.36), amount_wan=50_000.0))
    monkeypatch.setattr(svc, "_merge_min30_from_minutes",
                        lambda code, market, day: {"ok": False, "added": 0,
                                                   "reason": "测试桩：分钟库不参与"})
    monkeypatch.setattr(svc, "_now_shanghai",
                        lambda: datetime(2026, 11, 30, 15, 20))
    monkeypatch.setattr(svc, "expected_latest_trading_day",
                        lambda: date(2026, 11, 30))

    out = svc.refresh(codes=["600919"])
    assert out["ok"] is False
    assert out["reason_code"] == "day_bar_unsettled"
    assert "600919" in out["unsettled"]
    assert "收盘" in out["message"]


def test_row_settled_marks_only_own_day_before_close():
    """落定判据：行日期当天 15:00 前写入=盘中快照；次日补写=收盘数据。"""
    from core.chan.chan_data_service import _row_settled

    assert _row_settled({"saved_at": "2026-11-30T10:01:00"}, "2026-11-30") is False
    assert _row_settled({"saved_at": "2026-11-30T15:15:00"}, "2026-11-30") is True
    assert _row_settled({"saved_at": "2026-12-01T09:00:00"}, "2026-11-30") is True
    # 新文件以 settled 标记为准
    assert _row_settled({"settled": False, "saved_at": "2026-11-30T16:00:00"},
                        "2026-11-30") is False
    assert _row_settled({"settled": True, "saved_at": "2026-11-30T10:01:00"},
                        "2026-11-30") is True


def test_intraday_route_registered():
    from core.api.chan import router
    paths = {r.path for r in router.routes}
    assert "/api/chan/intraday" in paths
    # 2026-12-08：events 下线后 57；2026-12-09：+冻结核销路由后 58
    assert len(paths) == 58


def test_intraday_runs_vendored_judgement_in_subprocess(cache_dir, monkeypatch):
    """盘中入场确认必须子进程跑 vendored min30_entry_check；UTF-8 环境红线同 refresh。"""
    from core.chan import chan_engine_runner as runner

    captured = {}

    class Proc:
        returncode, stdout, stderr = 0, "", ""

    def fake_run(argv, **kw):
        captured["argv"] = list(argv)
        captured["kw"] = kw
        # 源码态：[python, <临时脚本>, root, inp, out]；封装态在首位多一层引导脚本，
        # 但「最后两个参数固定是 inp/out」这一点两种模式一致。
        inp, out = argv[-2], argv[-1]
        cfg = json.loads(Path(inp).read_text(encoding="utf-8"))
        captured["cfg"] = cfg
        json.dump({"rows": [{"code": cfg["codes"][0], "name": "平安银行",
                             "status": "ok", "entry_ok": True,
                             "detail": "30分MACD金叉；底分型有"}],
                   "missing": []},
                  open(out, "w", encoding="utf-8"), ensure_ascii=False)
        return Proc()

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    out = runner.run_intraday(codes=["000001"], include_forming=False)
    assert out["rows"][0]["entry_ok"] is True
    assert str(captured["argv"][1]).endswith(".py")   # runner 脚本方式（干净命名空间）
    assert "-c" not in captured["argv"]               # 封装态下 -c 会被 Nuitka 拦截
    assert captured["kw"]["cwd"] == Path(runner.vendor_path()).as_posix() or \
        Path(captured["kw"]["cwd"]) == Path(runner.vendor_path())
    assert captured["kw"]["encoding"] == "utf-8"
    assert captured["kw"]["env"]["PYTHONIOENCODING"] == "utf-8"
    assert captured["kw"]["env"]["PYTHONUTF8"] == "1"
    cfg = captured["cfg"]
    assert cfg["codes"] == ["000001"]
    assert cfg["include_forming"] is False


def test_intraday_service_routes_codes_to_runner(cache_dir, monkeypatch):
    from core.chan import chan_data_service as svc
    called = {}

    def fake_run_intraday(codes, include_forming=False, expected_bar=None,
                          confirm_mode=None):
        called["codes"] = list(codes or [])
        called["forming"] = include_forming
        called["expected_bar"] = expected_bar
        called["confirm_mode"] = confirm_mode
        return {"ok": True, "rows": [], "missing": [],
                "n_checked": 0, "n_triggered": 0}

    monkeypatch.setattr(svc, "run_intraday", fake_run_intraday)
    out = svc.intraday(codes=["000001", "600011"], include_forming=True,
                       confirm_mode="any_bar")
    assert out["ok"] is True
    assert out["confirm_mode"] == "any_bar"
    assert called["codes"] == ["000001", "600011"]
    assert called["forming"] is True
    assert called["confirm_mode"] == "any_bar"


@pytest.mark.parametrize("mode", ["state_bar", "alive_bar"])
def test_intraday_service_passes_four_confirm_modes(cache_dir, monkeypatch, mode):
    """四档口径显式入参必须原样透传（2026-12-16），不再降级为两档。"""
    from core.chan import chan_data_service as svc
    called = {}

    def fake_run_intraday(codes, include_forming=False, expected_bar=None,
                          confirm_mode=None):
        called["confirm_mode"] = confirm_mode
        return {"ok": True, "rows": [], "missing": []}

    monkeypatch.setattr(svc, "run_intraday", fake_run_intraday)
    out = svc.intraday(codes=["000001"], confirm_mode=mode)
    assert out["ok"] is True
    assert called["confirm_mode"] == mode
    assert out["confirm_mode"] == mode


def test_refresh_never_touches_http_port_or_fetch_tools(cache_dir, fake_tq, monkeypatch):
    """连接器红线：可执行代码中禁 17709 端口、禁 urllib 外呼、禁 incremental_update
    工具链、禁收费版 TdxAiData（docstring 中的红线描述不算）。"""
    import ast
    import urllib.request

    from core.chan import chan_data_service as svc

    def _no_http(*a, **k):
        raise AssertionError("缠论取数禁止走 127.0.0.1:17709 HTTP 端口路径")

    monkeypatch.setattr(urllib.request, "urlopen", _no_http)
    _seed(cache_dir, "000001", end_date="2026-11-25")
    tree = ast.parse(Path(svc.__file__).read_text(encoding="utf-8"))

    doc_ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef,
                             ast.AsyncFunctionDef, ast.ClassDef)):
            body = node.body
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                doc_ids.add(id(body[0].value))
    code_strings = [n.value for n in ast.walk(tree)
                    if isinstance(n, ast.Constant) and isinstance(n.value, str)
                    and id(n) not in doc_ids]
    assert all("17709" not in s for s in code_strings), "可执行代码引用 17709 端口"
    assert all("TdxAiData" not in s for s in code_strings), "可执行代码引用收费版 API"

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = {a.name.split(".")[0] for a in node.names}
            assert "urllib" not in names and "incremental_update" not in names
        if isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".")[0]
            assert top not in ("urllib", "incremental_update")

    assert svc.refresh(codes=["000001"])["ok"] is True


def test_refresh_structured_reason_codes_on_tq_gate(cache_dir, monkeypatch):
    """TQ 通道闸/超时/断连必须带结构化原因码，不抛裸异常。"""
    from core.chan import chan_data_service as svc
    from core.tq.gate import TdxTaskBlocked, TDXLockTimeout
    from core.tq.utils import TDXConnectionError

    cases = [
        (TdxTaskBlocked("实盘优先", priority=2, reason="trading_window"),
         "gate_blocked"),
        (TDXLockTimeout("等待超时"), "timeout"),
        (TDXConnectionError("通道不可用"), "channel_unavailable"),
    ]
    for exc, reason in cases:
        class Boom:
            def get_history_raw(self, *a, **k):
                raise exc

        monkeypatch.setattr(svc, "TQData", Boom)
        out = svc.refresh(codes=["000001"])
        assert out["ok"] is False
        assert out["reason_code"] == reason
        assert out["message"]


def test_no_paid_tdx_api_reference_anywhere():
    """收费版通达信（TdxAiData）全仓红线：main/core 与 vendored 包零引用。"""
    from core.chan import chan_data_service as svc
    from core.chan.adapter import vendor_path

    roots = [
        Path(svc.__file__).resolve().parents[1],   # main/core
        Path(vendor_path()),                        # main/vendor/chan_v12
    ]
    for root in roots:
        for p in root.rglob("*.py"):
            if "tests" in p.parts:      # 守卫测试自身可以点名违禁项
                continue
            assert "TdxAiData" not in p.read_text(encoding="utf-8",
                                                 errors="ignore"), \
                f"发现收费版数据 API 引用: {p}"


# ---------------- health：cache_guard 健康闸 ----------------

def test_health_runs_cache_guard_and_reports_freshness(cache_dir, fake_tq, monkeypatch):
    _seed(cache_dir, "000001", end_date="2026-11-25")
    from core.chan import chan_data_service as svc

    svc.refresh(codes=["000001"])

    class Proc:
        returncode, stdout, stderr = 0, "OK 000001", ""

    captured = {}

    def fake_run(argv, **kw):
        captured["argv"] = argv
        captured["env"] = kw.get("env") or {}
        captured["encoding"] = kw.get("encoding")
        return Proc()

    monkeypatch.setattr(svc.subprocess, "run", fake_run)
    monkeypatch.setattr(svc, "expected_latest_trading_day",
                        lambda: date(2026, 11, 27))
    h = svc.health()
    assert h["ok"] is True
    assert h["target_date"] == "2026-11-27"
    assert h["expected_date"] == "2026-11-27"
    assert h["stale"] is False and h["stale_days"] == 0
    assert h["guard_ok"] is True
    assert "cache_guard.py" in " ".join(captured["argv"])
    assert captured["encoding"] == "utf-8"
    assert captured["env"].get("PYTHONIOENCODING") == "utf-8"
    assert captured["env"].get("PYTHONUTF8") == "1"


def test_health_flags_stale_cache(cache_dir, fake_tq, monkeypatch):
    _seed(cache_dir, "000001", end_date="2026-11-25")
    from core.chan import chan_data_service as svc

    class Proc:
        returncode, stdout, stderr = 0, "OK", ""

    monkeypatch.setattr(svc.subprocess, "run", lambda *a, **k: Proc())
    monkeypatch.setattr(svc, "expected_latest_trading_day",
                        lambda: date(2026, 11, 27))
    h = svc.health()
    assert h["target_date"] == "2026-11-25"
    assert h["stale"] is True and h["stale_days"] == 2
    assert h["ok"] is False


# ---------------- rebuild：子进程隔离 ----------------

def test_rebuild_review_runs_subprocess(monkeypatch, tmp_path, no_review_store):
    """rebuild 必须以子进程跑 vendored main.py reconcile；进程内 import 是禁区。"""
    from core.chan import chan_review_service as rs

    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "report_20261120.md").write_text(
        "# 复盘 2026-11-20\n\n样例", encoding="utf-8")
    monkeypatch.setattr(rs, "_reports_dir", lambda: reports)

    captured = {}

    class Proc:
        returncode, stdout, stderr = 0, "reconcile done", ""

    def fake_run(argv, **kw):
        captured["argv"] = list(argv)
        captured["cwd"] = kw.get("cwd")
        captured["encoding"] = kw.get("encoding")
        captured["env"] = kw.get("env") or {}
        return Proc()

    monkeypatch.setattr(rs.subprocess, "run", fake_run)
    from core.chan import chan_report_judge_service as judge
    monkeypatch.setattr(judge, "build_and_write", lambda db, day, **kw: {"ok": True})

    # 按模块文件文本定位（inspect.getsource 依赖运行时行号，整套跑时会被其他用例带偏）
    src = Path(rs.__file__).read_text(encoding="utf-8")
    src = src.split("def rebuild_review", 1)[1].split("\ndef ", 1)[0]
    assert "chan_module" not in src, "rebuild 禁止进程内 import vendored main"
    assert "subprocess.run" in src

    out = rs.rebuild_review("20261120")
    assert out["status"] == "ok", out
    assert "main.py" in captured["argv"] and "reconcile" in captured["argv"]
    assert "--date" in captured["argv"] and "20261120" in captured["argv"]
    assert captured["cwd"] == Path(rs.vendor_path())
    # Windows 控制台默认 GBK，vendored CLI 会打印 emoji —— 子进程必须强制 UTF-8，
    # 否则 UnicodeEncodeError 在任何判据运行前就把 reconcile 打死
    assert captured["encoding"] == "utf-8"
    assert captured["env"].get("PYTHONIOENCODING") == "utf-8"
    assert captured["env"].get("PYTHONUTF8") == "1"
    assert "复盘 2026-11-20" in (out.get("markdown") or "")


def test_rebuild_review_failure_keeps_error(monkeypatch, tmp_path, no_review_store):
    from core.chan import chan_review_service as rs

    reports = tmp_path / "reports"
    reports.mkdir()
    monkeypatch.setattr(rs, "_reports_dir", lambda: reports)

    class Proc:
        returncode, stdout, stderr = 1, "", "boom: cache_guard failed"

    monkeypatch.setattr(rs.subprocess, "run", lambda *a, **k: Proc())
    from core.chan import chan_report_judge_service as judge
    monkeypatch.setattr(judge, "build_and_write", lambda db, day, **kw: {"ok": True})
    out = rs.rebuild_review("20261120")
    assert out["status"] == "failed"
    assert "cache_guard" in out["error"]


def test_rebuild_review_rejects_bad_date():
    from core.chan import chan_review_service as rs
    out = rs.rebuild_review("2026-1-1x")
    assert out["status"] == "failed" and "YYYYMMDD" in out["error"]


# ---------------- W-MON 周标签修复（缺口④） ----------------

def test_week_resample_labels_friday():
    """周线标签必须落在当周周五（原 W-MON 把本周标到下周一）。"""
    from core.chan.adapter import chan_module
    tdx = chan_module("data.tdx_client")
    idx = pd.to_datetime(["2026-11-23", "2026-11-24", "2026-11-25",
                          "2026-11-26", "2026-11-27"])
    df = pd.DataFrame({"open": [1.0] * 5, "high": [1.0] * 5, "low": [1.0] * 5,
                       "close": [1.0, 2.0, 3.0, 4.0, 5.0],
                       "volume": [100.0] * 5, "amount": [1000.0] * 5}, index=idx)
    wk = tdx.resample_week(df.reset_index(drop=False).rename(columns={"index": "date"}))
    assert list(wk["date"]) == ["2026-11-27"], wk["date"].tolist()
    assert wk["close"].iloc[0] == 5.0


# ---------------- OHLCV 完整性：NaN 前缀不得进入引擎（2026-12-06） ----------------

def test_platform_kline_extract_and_load_drop_invalid_rows(cache_dir):
    from core.chan import chan_data_service as svc

    idx = pd.to_datetime(["2026-11-25", "2026-11-26", "2026-11-27"])
    values = {
        "Open": [float("nan"), 10.0, 10.5],
        "High": [float("nan"), 10.2, 10.8],
        "Low": [float("nan"), 9.9, 10.4],
        "Close": [float("nan"), 10.6, 10.6],  # 第二行 high < close，亦属非法
        "Volume": [float("nan"), 1_000_000.0, 0.0],
        "Amount": [float("nan"), 10_000.0, 0.0],
    }
    fields = {k: pd.Series(v, index=idx) for k, v in values.items()}
    bars = svc._extract_bars(fields, minute=False)
    assert [r["date"] for r in bars] == ["2026-11-27"]
    assert bars[0]["volume"] == 0 and bars[0]["amount"] == 0  # 合法停牌行保留

    nan_row = {"date": "2026-11-25", "second": 0, "open": float("nan"),
               "high": float("nan"), "low": float("nan"), "close": float("nan"),
               "volume": float("nan"), "amount": float("nan")}
    rows = [nan_row] + bars
    (cache_dir / "A_000001_day.json").write_text(
        json.dumps({"rows": rows}, ensure_ascii=False), encoding="utf-8")
    assert svc._load_rows("000001", "A") == bars
    problems = svc._validate_rows("000001", rows, "2026-11-27")
    assert any("非法 OHLCV/amount 1 行" in p for p in problems)


def test_vendored_kline_cache_filters_and_rejects_invalid_rows(tmp_path, monkeypatch):
    from core.chan.adapter import chan_module

    tdx = chan_module("data.tdx_client")
    monkeypatch.setattr(tdx, "CACHE_DIR", str(tmp_path))
    valid = {"date": "2026-12-04", "second": 0, "open": 10.0, "high": 10.8,
             "low": 9.9, "close": 10.5, "volume": 100.0, "amount": 100000.0}
    invalid = dict(valid, date="2026-12-03", close=float("nan"))
    path = tmp_path / "A_000001_day.json"
    path.write_text(json.dumps({"rows": [invalid, valid]}), encoding="utf-8")

    loaded = tdx.load_kline_cache("000001", "day")
    assert loaded["date"].tolist() == ["2026-12-04"]

    before = path.read_bytes()
    with pytest.raises(ValueError, match="非法 OHLCV/amount 1 行"):
        tdx.save_kline_cache("000001", "day", pd.DataFrame([valid, invalid]))
    assert path.read_bytes() == before, "校验失败不得覆盖旧缓存"

    tdx.save_kline_cache("000002", "day",
                         pd.DataFrame([dict(valid, pct_change=float("nan"))]))
    saved = json.loads((tmp_path / "A_000002_day.json").read_text(encoding="utf-8"))
    assert saved["rows"][0]["pct_change"] is None, "首行 pct_change 应标准化为 null"


def test_cache_guard_flags_nonfinite_ohlcv(tmp_path):
    from core.chan.adapter import chan_file_module

    _seed(tmp_path, "000001", end_date="2026-12-04")
    path = tmp_path / "A_000001_day.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["rows"][0]["close"] = float("nan")
    path.write_text(json.dumps(payload), encoding="utf-8")

    guard = chan_file_module("cache_guard.py", "test_cache_guard_nonfinite")
    guard.CACHE = str(tmp_path)
    problems = guard.check_one("000001")
    assert any("非法 OHLCV/amount 1 行" in p for p in problems)


def _stub_tq_with_counts(monkeypatch, bars_by_count):
    """按 count 返回不同长度的 1d 日K；30m 返回空（本组只测日线口径）。"""
    calls = []

    class StubTQ:
        def get_history_raw(self, stocks, periods, start="", end="",
                            dividend_type="none", count=100, priority=None):
            calls.append((tuple(stocks), periods[0], int(count)))
            n = bars_by_count.get(int(count), 0)
            idx = pd.bdate_range(end="2026-11-27", periods=n) if n else pd.DatetimeIndex([])
            fields = {
                "Open": [10.0] * n, "High": [10.2] * n,
                "Low": [9.9] * n, "Close": [10.1] * n,
                "Volume": [1_000_000.0] * n, "Amount": [10_000.0] * n,
            }
            return {periods[0]: {k: pd.DataFrame({s: v for s in stocks}, index=idx)
                                 for k, v in fields.items()}}

    from core.chan import chan_data_service as svc
    monkeypatch.setattr(svc, "TQData", StubTQ)
    monkeypatch.setattr(svc, "_merge_min30_from_minutes",
                        lambda code, market, day: {"ok": False, "added": 0, "reason": "stub"})
    return calls


def test_refresh_short_cache_refetches_400_bars_instead_of_rebuilding_from_15(cache_dir, monkeypatch):
    """缓存不足 60 行触发全量重建时，须单独补拉 400 根，不能复用 15 根增量。"""
    _seed(cache_dir, "301660", end_date="2026-11-25", n=39)
    calls = _stub_tq_with_counts(monkeypatch, {15: 15, 400: 80})

    out = _svc_refresh(monkeypatch, codes=["301660"])
    assert out["ok"] is True, out
    assert (("301660.SZ",), "1d", 400) in calls, "短缓存票必须用 400 根补拉后重建"
    row = out["results"][0]
    assert row["ok"] is True and "全量重建" in row["msg"]
    payload = json.loads((cache_dir / "A_301660_day.json").read_text(encoding="utf-8"))
    assert len(payload["rows"]) == 80
    assert payload["rows"][-1]["date"] == "2026-11-27"


def test_refresh_insufficient_new_listing_is_skipped_not_counted_as_failure(cache_dir, monkeypatch):
    """新股即使拉满 400 根仍不足 60 根时，显式跳过、不把整批标为数据错误。"""
    _seed(cache_dir, "301660", end_date="2026-11-25", n=39)
    _seed(cache_dir, "000001", end_date="2026-11-25", n=80)
    calls = _stub_tq_with_counts(monkeypatch, {15: 15, 400: 15})

    out = _svc_refresh(monkeypatch, codes=["301660", "000001"])
    assert out["ok"] is True, out
    assert out["insufficient_history"] == ["301660"]
    assert out["failed_codes"] == []
    assert "完成 1/1" in out["message"]
    assert "新股历史不足60根跳过1只（301660）" in out["message"]
    assert (("301660.SZ",), "1d", 400) in calls


def _svc_refresh(monkeypatch, **kwargs):
    from core.chan import chan_data_service as svc
    monkeypatch.setattr(svc, "_now_shanghai", lambda: datetime(2026, 11, 27, 15, 30))
    monkeypatch.setattr(svc, "expected_latest_trading_day", lambda: date(2026, 11, 27))
    return svc.refresh(**kwargs)

