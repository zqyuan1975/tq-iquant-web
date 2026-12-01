"""栏目互斥 + 分钟库 30 分钟聚合测试。

①平台分钟下载链借用：MinuteStore 当日 1m → 30 分钟桶聚合 → 缠论 min30 缓存
  当日根（tqcenter 分钟级盘中只到上一交易日，平台分钟下载链盘中可得）；
②栏目互斥：只允许一个栏目的实盘——主链实盘运行中挡缠论 live 执行（simulation
  不受限），缠论 submitted+live 在途挡主链会话启动。
"""
from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker


@pytest.fixture
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'mutex.db'}")
    from core.models import Base, LiveSession  # noqa: F401
    from core.models import Base as _B
    from core.models import ChanBacktestRun, ChanOrderSheet  # noqa: F401
    _B.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    yield Session()
    engine.dispose()


@pytest.fixture
def cache_dir(tmp_path, monkeypatch):
    d = tmp_path / "state" / "data_cache"
    d.mkdir(parents=True)
    from core.chan import chan_data_service as svc
    monkeypatch.setattr(svc, "_cache_dir", lambda: d)
    return d


# ---------------- ① 1m → 30 分钟桶聚合 ----------------

class FakeMinuteStore:
    def __init__(self, bars):
        self._bars = bars

    def bars_between(self, code, period, start, end):
        return self._bars


def _m1(label, o, c, h=None, l=None):
    hhmm = label.split(" ")[1]
    return {"bar_time": label, "open": o, "high": h or max(o, c),
            "low": l or min(o, c), "close": c,
            "volume": 100.0, "amount": o * 100.0}


def test_bucket_for_label_boundaries_and_lunch_twin():
    from core.chan.chan_data_service import _bucket_for_label
    d = "2026-11-30 "
    assert _bucket_for_label(d + "09:31") == "100000"
    assert _bucket_for_label(d + "10:00") == "100000"
    assert _bucket_for_label(d + "10:01") == "103000"
    assert _bucket_for_label(d + "11:30") == "113000"
    assert _bucket_for_label(d + "13:00") == "113000"   # 孪生标签 → 11:30
    assert _bucket_for_label(d + "13:01") == "133000"
    assert _bucket_for_label(d + "15:00") == "150000"
    assert _bucket_for_label(d + "09:15") is None        # 集合竞价无桶
    assert _bucket_for_label(d + "11:35") is None        # 午休无桶


def test_merge_min30_from_minutes_aggregates_and_overwrites_today(cache_dir):
    from core.chan import chan_data_service as svc

    today = "2026-11-30"
    # 种子：30 根历史 30 分钟K（昨日及以前）+ 今日 10:00 桶（TQ 旧值，分钟聚合应覆盖）
    old = []
    for i in range(32):
        old.append({"date": f"2026-11-{i + 1:02d}", "second": "150000",
                    "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.05,
                    "volume": 500.0, "amount": 500000.0, "pct_change": 0.0})
    old.append({"date": today, "second": "100000", "open": 10.0, "high": 10.2,
                "low": 9.9, "close": 10.1, "volume": 999.0, "amount": 999000.0,
                "pct_change": 0.5})
    (cache_dir / "A_000333_min30.json").write_text(
        json.dumps({"code": "000333", "period": "min30", "market": "A",
                    "saved_at": "", "rows": old}, ensure_ascii=False),
        encoding="utf-8")
    # 分钟库：今日 09:31–10:00（10:00 桶）+ 10:01–10:25（10:30 桶部分）
    bars = [
        _m1(today + " 09:31", 10.0, 10.05), _m1(today + " 09:45", 10.05, 10.1),
        _m1(today + " 09:59", 10.1, 10.08),
        _m1(today + " 10:01", 10.08, 10.15), _m1(today + " 10:20", 10.15, 10.12),
    ]
    store = FakeMinuteStore(bars)
    out = svc._merge_min30_from_minutes("000333", "A", today, store=store)
    assert out["ok"] is True and out["added"] == 1 and out["buckets"] == 2, out

    rows = json.loads((cache_dir / "A_000333_min30.json").read_text(
        encoding="utf-8"))["rows"]
    k1000 = [r for r in rows if r["date"] == today and r["second"] == "100000"][0]
    # 今日根以分钟聚合为准：O=10.0 / H=10.1 / L=9.99... / C=10.08 / V=300
    assert k1000["open"] == pytest.approx(10.0)
    assert k1000["high"] == pytest.approx(10.1)
    assert k1000["close"] == pytest.approx(10.08)
    assert k1000["volume"] == pytest.approx(300.0)
    k1030 = [r for r in rows if r["date"] == today and r["second"] == "103000"][0]
    assert k1030["open"] == pytest.approx(10.08) and k1030["close"] == pytest.approx(10.12)
    # 历史根不被触碰
    assert [r for r in rows if r["date"] == "2026-11-01"][0]["volume"] == 500.0


def test_merge_min30_empty_store_reports_miss(cache_dir):
    from core.chan import chan_data_service as svc
    store = FakeMinuteStore([])
    out = svc._merge_min30_from_minutes("000333", "A", "2026-11-30", store=store)
    assert out["ok"] is False and out["reason"] == "minute_store_empty"


# ---------------- ② 栏目互斥 ----------------

def _seed_approved_sheet(db, code="000333", qty=500):
    from core.models import ChanOrderSheet
    snap = {"quantity": qty, "entry_price": 92.99, "execution_mode": "live",
            "discipline_computed": {"entry_price": 92.99}}
    r = ChanOrderSheet(
        trade_date=date(2026, 11, 28), code=code, name="美的集团",
        signal_name="CHAN_B2", signal_type="OPEN", status="approved",
        engine="tdx_tq", snapshot=json.dumps(snap, ensure_ascii=False),
    )
    db.add(r)
    db.commit()
    return r


def _seed_running_live_session(db):
    from core.models import LiveSession
    s = LiveSession(name="主链实盘", mode="live", status="running", engine="tdx",
                    execution_mode="auto")
    db.add(s)
    db.commit()
    return s


def test_execute_live_blocked_while_main_session_running(db):
    from core.chan.chan_execution_service import execute_sheet
    sheet = _seed_approved_sheet(db)
    _seed_running_live_session(db)
    out = execute_sheet(sheet.id, db, engine="tdx_tq", mode="live")
    assert out["ok"] is False and "交易互斥" in out["error"]
    # 拦截必须留痕在命令单 note（命令单表无 live_session_id 外键）
    db.refresh(sheet)
    assert "交易互斥拦截" in str(sheet.note or "")
    # simulation 不受限（互斥只挡真单）
    out2 = execute_sheet(sheet.id, db, engine="iquant", mode="simulation")
    assert "交易互斥" not in str(out2.get("error"))


def test_chan_live_inflight_blocks_start_session_preflight(db):
    from core.services.live_service import _chan_live_inflight_count
    assert _chan_live_inflight_count(db) == 0
    _seed_approved_sheet(db)
    from core.models import ChanOrderSheet
    row = db.query(ChanOrderSheet).first()
    row.status = "submitted"
    db.commit()
    assert _chan_live_inflight_count(db) == 1
    # simulation 在途不算真实委托
    row.snapshot = json.dumps({"execution_mode": "simulation"})
    db.commit()
    assert _chan_live_inflight_count(db) == 0


def test_cross_tier_combinations_allowed(db):
    """跨档必须放行（2026-12-01 用户口径，不做一刀切）：

    - 缠论走通达信（键鼠档）+ 平台走 QMT（桥档）→ 放行
    - 缠论走 QMT（桥档）+ 平台走通达信（键鼠档）→ 放行
    - 同档（tdx↔tdx/ths、qmt↔qmt）→ 拦
    """
    from core.models import ChanOrderSheet
    from core.services import trade_mutex

    # 场景 A：缠论 tdx_tq 在途（键鼠档）+ 平台 iquant（桥档）
    _seed_approved_sheet(db)
    row = db.query(ChanOrderSheet).first()
    row.status = "submitted"
    row.engine = "tdx_tq"
    row.snapshot = json.dumps({"execution_mode": "live"})
    db.commit()
    assert trade_mutex.chan_live_conflict(db, trade_mutex.TIER_BRIDGE, "iquant") is None
    # 同档仍要拦：平台 ths（键鼠档）
    assert trade_mutex.chan_live_conflict(db, trade_mutex.TIER_KEYBOARD, "ths") is not None

    # 场景 B：缠论 iquant 在途（桥档）+ 平台 tdx（键鼠档）
    row.engine = "iquant"
    db.commit()
    assert trade_mutex.chan_live_conflict(db, trade_mutex.TIER_KEYBOARD, "tdx") is None
    # 同引擎桥档仍要拦
    assert trade_mutex.chan_live_conflict(db, trade_mutex.TIER_BRIDGE, "iquant") is not None


def test_platform_session_conflict_respects_tier(db):
    """反向：平台会话占用对缠论入口同样按档判。

    平台 QMT 桥会话在跑 → 缠论走通达信（键鼠档）放行；缠论走同引擎 QMT 才拦。
    """
    from core.models import LiveSession
    from core.services import trade_mutex

    db.add(LiveSession(name="平台QMT会话", mode="live", status="running",
                       engine="iquant", execution_mode="auto"))
    db.commit()

    assert trade_mutex.live_session_conflict(
        db, trade_mutex.TIER_KEYBOARD, "tdx_tq") is None      # 跨档放行
    assert trade_mutex.live_session_conflict(
        db, trade_mutex.TIER_KEYBOARD, "ths_ui") is None
    assert trade_mutex.live_session_conflict(
        db, trade_mutex.TIER_BRIDGE, "iquant") is not None    # 同引擎桥档拦
    assert trade_mutex.live_session_conflict(
        db, trade_mutex.TIER_BRIDGE, "goldminer") is None


def test_chan_live_inflight_blocks_platform_by_engine_tier(db):
    """双向互斥证据（平台侧入口）：按引擎/鼠键档判，与账户无关。

    键鼠档：缠论任一键鼠通道在途 → 挡平台键鼠会话（同一个桌面）；
    桥档：只挡**同引擎**（同终端），不同引擎的桥互不阻塞。
    """
    from core.models import ChanOrderSheet
    from core.services import trade_mutex

    _seed_approved_sheet(db)
    row = db.query(ChanOrderSheet).first()
    row.status = "submitted"
    row.engine = "tdx_tq"
    row.snapshot = json.dumps({"execution_mode": "live"})
    db.commit()

    hit = trade_mutex.chan_live_conflict(db, trade_mutex.TIER_KEYBOARD, "ths")
    assert hit and "缠论实盘" in hit["message"]
    # 桥档不同引擎：不受键鼠档在途影响
    assert trade_mutex.chan_live_conflict(db, trade_mutex.TIER_BRIDGE, "iquant") is None

    # 缠论桥档在途 → 只挡同引擎的平台桥会话
    row.engine = "iquant"
    row.snapshot = json.dumps({"execution_mode": "live"})
    db.commit()
    same = trade_mutex.chan_live_conflict(db, trade_mutex.TIER_BRIDGE, "iquant")
    assert same and "桥档" in same["message"]
    assert trade_mutex.chan_live_conflict(db, trade_mutex.TIER_BRIDGE, "goldminer") is None
    assert trade_mutex.chan_live_conflict(db, trade_mutex.TIER_KEYBOARD, "tdx") is None