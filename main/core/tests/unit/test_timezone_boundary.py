"""时区与「今天」口径收口：部署机系统时区不是 Asia/Shanghai 也不差一天。

覆盖三件事：
1. ``now_shanghai()/today_shanghai()`` 是唯一「现在/今天」入口——注入「本机时区
   为 UTC」的替身时钟（不改系统时区），断言「今天」仍按 UTC+8 计算；
2. 启动期 ``ensure_shanghai_timezone()``：本机已是上海时区零改动（行为不变），
   非上海时区只告警不抛（不阻止启动）；
3. 两个边界场景：PIT 生效日默认值（index_pool_service._effective_day /
   stock_pool_service._today）、指数池覆盖率新鲜度阈值（health_snapshot）。
"""
import os
import time
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.models import Base, StockPool

#: 同一物理时刻：UTC 2026-12-24 17:30 == 上海 2026-12-25 01:30（跨日）。
_UTC_INSTANT = datetime(2026, 12, 24, 17, 30, tzinfo=timezone.utc)
_SHANGHAI_TODAY = date(2026, 12, 25)
_UTC_TODAY = date(2026, 12, 24)


class _UtcHostDatetime(datetime):
    """模拟「进程本机时区 = UTC」：now() 无 tz 时返回 UTC naive。"""

    @classmethod
    def now(cls, tz=None):
        if tz is None:
            return _UTC_INSTANT.replace(tzinfo=None)
        return _UTC_INSTANT.astimezone(tz)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    yield s
    s.close()


@pytest.fixture
def clean_tz_env():
    """恢复 TZ 环境变量与进程时区（TZ 不属 conftest 的 TQ_* 还原范围）。"""
    original = os.environ.get("TZ")
    yield
    if original is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = original
    if hasattr(time, "tzset"):
        time.tzset()


# ---------------------------------------------------------------------------
# 1. 唯一入口：本机 UTC 时「今天」仍按上海计算
# ---------------------------------------------------------------------------

def test_today_is_shanghai_even_when_host_tz_is_utc(monkeypatch):
    from core.engine.live import timing

    monkeypatch.setattr(timing, "datetime", _UtcHostDatetime)

    assert timing.now_shanghai() == datetime(2026, 12, 25, 1, 30)
    assert timing.today_shanghai() == _SHANGHAI_TODAY
    # 本机（UTC）口径此刻还是 12-24 —— 正是要消除的「差一天」
    assert _UtcHostDatetime.now().date() == _UTC_TODAY


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="Windows 无 time.tzset")
def test_today_shanghai_under_utc_tz_env(clean_tz_env):
    """POSIX：把进程 TZ 真设为 UTC，today_shanghai 仍给上海自然日。"""
    from core.engine.live import timing

    os.environ["TZ"] = "UTC"
    time.tzset()

    expected = datetime.now(timezone.utc).astimezone(
        timezone(timedelta(hours=8))).date()
    assert timing.today_shanghai() == expected


# ---------------------------------------------------------------------------
# 2. 启动期强制时区
# ---------------------------------------------------------------------------

def _snapshot(offset, tz="local"):
    return {"tz": tz, "offset_minutes": offset, "label": tz, "tzname": ("CST",)}


def test_ensure_shanghai_timezone_is_noop_on_shanghai_host(clean_tz_env, monkeypatch):
    """本机已是上海时区：零改动（不写 TZ、不告警），行为与改造前完全一致。"""
    from core import config

    monkeypatch.delenv("TZ", raising=False)
    monkeypatch.setattr(config, "_local_tz_snapshot", lambda: _snapshot(480))

    info = config.ensure_shanghai_timezone()

    assert info["applied"] == "unchanged"
    assert info["warning"] is None
    assert info["effective"]["tz"] == "Asia/Shanghai"
    assert "TZ" not in os.environ, "上海时区下不得改环境变量"


def test_ensure_shanghai_timezone_warns_but_starts_on_utc_host(
        clean_tz_env, monkeypatch):
    """非上海时区且无 tzset：只写 TZ 并 WARNING，绝不阻止启动。"""
    from core import config

    monkeypatch.setattr(config, "_local_tz_snapshot", lambda: _snapshot(0))
    monkeypatch.setattr(config._time, "tzset", None, raising=False)

    info = config.ensure_shanghai_timezone()

    assert info["ok"] is True
    assert info["applied"] == "env_only"
    assert info["effective"]["offset_minutes"] == 480
    assert info["warning"] and "Asia/Shanghai" in info["warning"]


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="Windows 无 time.tzset")
def test_ensure_shanghai_timezone_applies_tzset_on_posix(clean_tz_env, monkeypatch):
    """POSIX：tzset 可用时进程时区真正切到上海（第三方 naive 时间也回到 +8）。"""
    from core import config

    monkeypatch.setattr(config, "_local_tz_snapshot", lambda: _snapshot(0))

    info = config.ensure_shanghai_timezone()

    assert info["applied"] == "tzset"
    assert datetime.now().astimezone().utcoffset() == timedelta(hours=8)


# ---------------------------------------------------------------------------
# 3a. 边界场景：PIT 区间生效日 / 落库默认日
# ---------------------------------------------------------------------------

def test_pit_effective_day_defaults_to_shanghai_today(monkeypatch):
    from core.services import index_pool_service as ips
    from core.services import stock_pool_service as sps

    monkeypatch.setattr(
        "core.engine.live.timing.today_shanghai", lambda: _SHANGHAI_TODAY)

    # 指数池成分区间生效日：UTC 部署机上 date.today() 会写成 12-24（早一天生效）
    assert ips._effective_day(None) == _SHANGHAI_TODAY
    assert ips._effective_day("") == _SHANGHAI_TODAY
    # 股票池同步日
    assert sps._today() == _SHANGHAI_TODAY


def test_backtest_future_date_check_uses_shanghai_today(monkeypatch):
    """回测未来日期校验按上海自然日，UTC 部署机跨年零点不差一年。"""
    from core.api import backtest as api_bt

    monkeypatch.setattr(api_bt, "today_shanghai", lambda: _SHANGHAI_TODAY, raising=False)
    req = api_bt.BacktestRequest(
        portfolio_strategy_id=1, name="tz", start_date=date(2026, 12, 20),
        end_date=_SHANGHAI_TODAY,
    )
    assert api_bt._validate_backtest_request(req) is None
    req_future = api_bt.BacktestRequest(
        portfolio_strategy_id=1, name="tz", start_date=date(2026, 12, 20),
        end_date=_SHANGHAI_TODAY + timedelta(days=1),
    )
    assert "结束日期不可在未来" in (api_bt._validate_backtest_request(req_future) or "")


def test_chan_holdings_evaluate_defaults_to_shanghai_today(db, monkeypatch):
    from core.chan import chan_holdings_service as chs

    monkeypatch.setattr(chs, "_today", lambda: _SHANGHAI_TODAY)

    out = chs.evaluate(db, asof=None)

    assert out["asof"] == _SHANGHAI_TODAY.isoformat()


# ---------------------------------------------------------------------------
# 3b. 边界场景：覆盖率新鲜度阈值（以「上海今天」为基准，阈值边界左闭右开）
# ---------------------------------------------------------------------------

def test_index_pool_freshness_threshold_uses_shanghai_today(db, monkeypatch):
    from core.services import index_pool_service as svc

    # 上海 12-25 00:30；UTC 部署机本地此刻是 12-24 16:30（若用本机日期，整段差一天）
    monkeypatch.setattr(
        "core.engine.live.timing.now_shanghai",
        lambda: datetime(2026, 12, 25, 0, 30))
    from core import db as core_db
    monkeypatch.setattr(
        core_db, "SessionLocal", sessionmaker(bind=db.get_bind()))

    svc.ensure_index_pools(db)
    pool = db.query(StockPool).filter_by(index_code="000300").one()
    threshold = svc.health_snapshot(use_cache=False)["stale_threshold_days"]

    # 恰好等于阈值 → 不算过期（判定是 > threshold）
    pool.synced_at = datetime(2026, 12, 25, 10, 0) - timedelta(days=threshold)
    db.commit()
    assert svc.health_snapshot(use_cache=False)["stale"] == 0

    # 再多一天 → 过期。若「今天」取自 UTC 本机（12-24），这里仍是 0（差一天漏报）
    pool.synced_at = pool.synced_at - timedelta(days=1)
    db.commit()
    payload = svc.health_snapshot(use_cache=False)
    assert payload["stale"] == 1
    assert "index_pool_stale" in payload["warnings"]
    assert payload["max_synced_days"] == threshold + 1
